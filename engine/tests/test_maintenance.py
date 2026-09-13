"""Tests for SPEC.md §5.4 group maintenance."""

import sqlite3

import pytest

from tidepool_engine.db import (
    DAY_MS,
    GroupInput,
    TargetInput,
    create_group,
    insert_event,
    migrate,
    set_target_group,
    upsert_target,
)
from tidepool_engine.graph import reinforce_edge
from tidepool_engine.maintenance import (
    DEAD_WEIGHT_MIN_DAYS,
    HEAVILY_USED_DEAD_WEIGHT_MIN_DAYS,
    HEAVILY_USED_VISIT_THRESHOLD,
    HOME_WEIGHT_THRESHOLD,
    MODE_DEEP_CLEAN,
    QUICK_LOOKUP_MAX_VISITS,
    RELOCATION_WEIGHT_THRESHOLD,
    maintain_groups,
)
from tidepool_engine.rules import record_correction


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.isolation_level = None
    c.execute("PRAGMA foreign_keys = ON")
    migrate(c, "test-profile")
    yield c


def _target(conn, url_hash, title="Example", domain="example.com"):
    return upsert_target(conn, "test-profile", TargetInput(kind="tab", title=title, url_hash=url_hash, domain=domain))


def test_well_homed_recent_tab_is_left_alone(conn):
    group_id = create_group(conn, "test-profile", GroupInput(name="Work"))
    a = _target(conn, "hash-a")
    b = _target(conn, "hash-b")
    set_target_group(conn, "test-profile", a, group_id, manually_grouped=False)
    set_target_group(conn, "test-profile", b, group_id, manually_grouped=False)
    reinforce_edge(conn, "test-profile", a, b, ts=1000, weight_delta=RELOCATION_WEIGHT_THRESHOLD)
    insert_event(conn, "test-profile", a, "focus", ts=1000, duration_ms=30_000)

    result = maintain_groups(conn, "test-profile", now_ms=2000)
    assert result == {"relocations": [], "refiled": [], "dead_weight": [], "quick_lookup": []}

    stored_group_id = conn.execute("SELECT group_id FROM targets WHERE id = ?", (a,)).fetchone()[0]
    assert stored_group_id == group_id


def test_well_homed_but_stale_tab_is_flagged_dead_weight(conn):
    group_id = create_group(conn, "test-profile", GroupInput(name="Work"))
    a = _target(conn, "hash-a")
    b = _target(conn, "hash-b")
    set_target_group(conn, "test-profile", a, group_id, manually_grouped=False)
    set_target_group(conn, "test-profile", b, group_id, manually_grouped=False)
    # A large raw weight, not just barely above threshold -- it needs to
    # survive DEAD_WEIGHT_MIN_DAYS of decay and still clear
    # HOME_WEIGHT_THRESHOLD, otherwise the edge itself going weak would
    # trigger the eviction path before dead-weight is ever considered.
    # This is realistic, not contrived: heavy historical usage between A
    # and B, followed by A going stale, is exactly the scenario being
    # tested.
    reinforce_edge(conn, "test-profile", a, b, ts=1000, weight_delta=20.0)

    now = int(DEAD_WEIGHT_MIN_DAYS * DAY_MS) + 10_000
    conn.execute("UPDATE targets SET last_seen = ? WHERE id = ?", (1000, a))

    result = maintain_groups(conn, "test-profile", now_ms=now)
    assert len(result["dead_weight"]) == 1
    assert result["dead_weight"][0]["target_id"] == a
    assert result["relocations"] == []

    # Still in its group -- dead-weight is a recommendation, not a move.
    stored_group_id = conn.execute("SELECT group_id FROM targets WHERE id = ?", (a,)).fetchone()[0]
    assert stored_group_id == group_id


def test_a_typical_lightly_used_tab_flags_within_a_week_not_three(conn):
    """Regression guard for the time-to-first-result fix: a single
    modest-length visit (not a zero-event target, which always scored 0
    and was never affected by this) used to need ~16-21 days to decay
    under the old DEAD_WEIGHT_SCORE_THRESHOLD=0.5 regardless of
    DEAD_WEIGHT_MIN_DAYS. It should now cross well inside 10 days."""
    group_id = create_group(conn, "test-profile", GroupInput(name="Work"))
    a = _target(conn, "hash-a")
    b = _target(conn, "hash-b")
    set_target_group(conn, "test-profile", a, group_id, manually_grouped=False)
    set_target_group(conn, "test-profile", b, group_id, manually_grouped=False)
    reinforce_edge(conn, "test-profile", a, b, ts=1000, weight_delta=500.0)
    insert_event(conn, "test-profile", a, "focus", ts=1000, duration_ms=30_000)  # one typical 30s visit
    conn.execute("UPDATE targets SET last_seen = ? WHERE id = ?", (1000, a))

    now = 1000 + int(10 * DAY_MS)
    result = maintain_groups(conn, "test-profile", now_ms=now)

    assert len(result["dead_weight"]) == 1
    assert result["dead_weight"][0]["target_id"] == a


def test_a_recurring_errand_tab_flags_within_two_weeks_not_eighteen_days(conn):
    """Regression guard for the second time-to-first-result retuning: a
    standalone tab used in a short burst on consecutive days (e.g. a
    grocery order placed two days in a row, then not touched again for
    weeks) used to take ~18 days to cross DEAD_WEIGHT_SCORE_THRESHOLD=1.5.
    Raised to 2.25 specifically to bring this pattern to ~14 days."""
    a = _target(conn, "hash-a")
    insert_event(conn, "test-profile", a, "focus", ts=1000, duration_ms=90_000)
    insert_event(conn, "test-profile", a, "focus", ts=2000, duration_ms=90_000)
    conn.execute("UPDATE targets SET last_seen = ? WHERE id = ?", (2000, a))

    # Not yet flagged partway through the old ~18-day window.
    still_quiet = 2000 + int(12 * DAY_MS)
    result = maintain_groups(conn, "test-profile", now_ms=still_quiet)
    assert result["dead_weight"] == []

    now = 2000 + int(15 * DAY_MS)
    result = maintain_groups(conn, "test-profile", now_ms=now)
    assert len(result["dead_weight"]) == 1
    assert result["dead_weight"][0]["target_id"] == a


def test_heavily_used_tab_gets_a_longer_grace_period_before_dead_weight(conn):
    """A tab with a long track record of real visits shouldn't be flagged
    dead-weight the moment it goes quiet for the normal 14 days -- it's
    earned more benefit of the doubt than a tab visited once or twice."""
    group_id = create_group(conn, "test-profile", GroupInput(name="Work"))
    a = _target(conn, "hash-a")
    b = _target(conn, "hash-b")
    set_target_group(conn, "test-profile", a, group_id, manually_grouped=False)
    set_target_group(conn, "test-profile", b, group_id, manually_grouped=False)
    # A very large edge weight so home_weight survives well past 45 days
    # of decay and stays above HOME_WEIGHT_THRESHOLD -- otherwise the
    # eviction/refile branch would fire before dead-weight is ever
    # checked (the same pitfall documented on the sibling stale-tab test).
    reinforce_edge(conn, "test-profile", a, b, ts=1000, weight_delta=500.0)
    # Negligible per-event reinforcement so score is already near zero
    # regardless of days elapsed -- isolates the days-threshold itself as
    # the reason dead-weight doesn't fire yet, not a side effect of more
    # visits also raising the score.
    for i in range(HEAVILY_USED_VISIT_THRESHOLD):
        insert_event(conn, "test-profile", a, "focus", ts=1000 + i, duration_ms=1)
    conn.execute("UPDATE targets SET last_seen = ? WHERE id = ?", (1000, a))

    at_normal_threshold = int(DEAD_WEIGHT_MIN_DAYS * DAY_MS) + 10_000
    result = maintain_groups(conn, "test-profile", now_ms=at_normal_threshold)
    assert result["dead_weight"] == [], "a heavily-used tab shouldn't be flagged yet at the normal threshold"
    assert result["relocations"] == [], "home edge must still be strong enough to not trigger eviction instead"

    at_heavy_threshold = int(HEAVILY_USED_DEAD_WEIGHT_MIN_DAYS * DAY_MS) + 10_000
    result = maintain_groups(conn, "test-profile", now_ms=at_heavy_threshold)
    assert len(result["dead_weight"]) == 1
    assert result["dead_weight"][0]["target_id"] == a
    assert result["dead_weight"][0]["visits"] == HEAVILY_USED_VISIT_THRESHOLD


def test_weak_at_home_strong_elsewhere_relocates(conn):
    home_group = create_group(conn, "test-profile", GroupInput(name="Home"))
    other_group = create_group(conn, "test-profile", GroupInput(name="Other"))

    a = _target(conn, "hash-a")
    stale_homemate = _target(conn, "hash-home")
    strong_neighbor = _target(conn, "hash-other")

    set_target_group(conn, "test-profile", a, home_group, manually_grouped=False)
    set_target_group(conn, "test-profile", stale_homemate, home_group, manually_grouped=False)
    set_target_group(conn, "test-profile", strong_neighbor, other_group, manually_grouped=False)

    reinforce_edge(conn, "test-profile", a, stale_homemate, ts=1000, weight_delta=HOME_WEIGHT_THRESHOLD - 0.5)
    reinforce_edge(conn, "test-profile", a, strong_neighbor, ts=1000, weight_delta=RELOCATION_WEIGHT_THRESHOLD + 1.0)

    result = maintain_groups(conn, "test-profile", now_ms=1000)
    assert len(result["relocations"]) == 1
    assert result["relocations"][0] == {"target_id": a, "from_group": home_group, "to_group": other_group}

    stored_group_id, manually_grouped = conn.execute(
        "SELECT group_id, manually_grouped FROM targets WHERE id = ?", (a,)
    ).fetchone()
    assert stored_group_id == other_group
    assert manually_grouped == 0


def test_deep_clean_mode_relocates_an_ordinary_tab_on_borderline_signal_basic_would_leave_alone(conn):
    """Explicit product direction: deep clean should feel like a bigger
    reorganization even for targets that were never Tier 0 to begin with
    -- not just "the locked things are now unlocked." home_weight (1.5)
    sits between the two modes' home thresholds (basic 1.0, deep clean
    2.0) and best_other_weight (1.8) sits between the two modes'
    relocation thresholds (basic 2.0, deep clean 1.0), so basic mode
    must leave `a` alone while deep clean relocates it."""
    home_group = create_group(conn, "test-profile", GroupInput(name="Home"))
    other_group = create_group(conn, "test-profile", GroupInput(name="Other"))

    a = _target(conn, "hash-a")
    home_buddy = _target(conn, "hash-home-buddy")
    strong_neighbor = _target(conn, "hash-other")
    set_target_group(conn, "test-profile", a, home_group, manually_grouped=False)
    set_target_group(conn, "test-profile", home_buddy, home_group, manually_grouped=False)
    set_target_group(conn, "test-profile", strong_neighbor, other_group, manually_grouped=False)
    reinforce_edge(conn, "test-profile", a, home_buddy, ts=1000, weight_delta=1.5)
    reinforce_edge(conn, "test-profile", a, strong_neighbor, ts=1000, weight_delta=1.8)

    basic_result = maintain_groups(conn, "test-profile", now_ms=1000, dry_run=True)
    assert all(r["target_id"] != a for r in basic_result["relocations"]), "basic mode must leave this borderline case alone"

    deep_clean_result = maintain_groups(conn, "test-profile", now_ms=1000, mode=MODE_DEEP_CLEAN)
    assert any(r["target_id"] == a and r["to_group"] == other_group for r in deep_clean_result["relocations"])


def test_tier0_tab_is_never_evicted_even_with_strong_signal_elsewhere(conn):
    home_group = create_group(conn, "test-profile", GroupInput(name="Home"))
    other_group = create_group(conn, "test-profile", GroupInput(name="Other"))

    a = _target(conn, "hash-a")
    strong_neighbor = _target(conn, "hash-other")
    set_target_group(conn, "test-profile", a, home_group, manually_grouped=True)  # Tier 0
    set_target_group(conn, "test-profile", strong_neighbor, other_group, manually_grouped=False)
    reinforce_edge(conn, "test-profile", a, strong_neighbor, ts=1000, weight_delta=RELOCATION_WEIGHT_THRESHOLD + 5.0)
    insert_event(conn, "test-profile", a, "focus", ts=1000, duration_ms=30_000)

    result = maintain_groups(conn, "test-profile", now_ms=2000)
    # strong_neighbor itself legitimately relocates toward a's group --
    # edges are symmetric, so the same signal pulls both ways. What
    # matters here is specifically that `a` (the Tier 0 tab) was not
    # the one moved.
    assert all(r["target_id"] != a for r in result["relocations"])

    stored_group_id = conn.execute("SELECT group_id FROM targets WHERE id = ?", (a,)).fetchone()[0]
    assert stored_group_id == home_group, "Tier 0 placement must never be overridden, regardless of graph signal"


def test_deep_clean_mode_relocates_a_tier0_tab_with_strong_signal_elsewhere(conn):
    """CLAUDE.md's recorded deep-clean decision: manually_grouped is fair
    game once the user opts into deep clean, unlike basic mode (the
    preceding test, which this mirrors)."""
    home_group = create_group(conn, "test-profile", GroupInput(name="Home"))
    other_group = create_group(conn, "test-profile", GroupInput(name="Other"))

    a = _target(conn, "hash-a")
    strong_neighbor = _target(conn, "hash-other")
    set_target_group(conn, "test-profile", a, home_group, manually_grouped=True)  # Tier 0
    set_target_group(conn, "test-profile", strong_neighbor, other_group, manually_grouped=False)
    reinforce_edge(conn, "test-profile", a, strong_neighbor, ts=1000, weight_delta=RELOCATION_WEIGHT_THRESHOLD + 5.0)
    insert_event(conn, "test-profile", a, "focus", ts=1000, duration_ms=30_000)

    result = maintain_groups(conn, "test-profile", now_ms=2000, mode=MODE_DEEP_CLEAN)
    assert any(r["target_id"] == a and r["to_group"] == other_group for r in result["relocations"])

    stored_group_id = conn.execute("SELECT group_id FROM targets WHERE id = ?", (a,)).fetchone()[0]
    assert stored_group_id == other_group, "deep clean must let a Tier 0 tab relocate on strong graph signal"


def test_pinned_tab_is_never_evicted_and_never_flagged_dead_weight(conn):
    """SPEC.md §5.1: pinned gets no decay-visibility carve-out at all,
    unlike manually_grouped -- it's fully exempt from both placement
    changes and dead-weight flagging."""
    home_group = create_group(conn, "test-profile", GroupInput(name="Home"))
    other_group = create_group(conn, "test-profile", GroupInput(name="Other"))

    pinned = upsert_target(
        conn, "test-profile", TargetInput(kind="tab", title="Pinned", url_hash="hash-pinned", pinned=True)
    )
    strong_neighbor = _target(conn, "hash-other")
    set_target_group(conn, "test-profile", pinned, home_group, manually_grouped=False)
    set_target_group(conn, "test-profile", strong_neighbor, other_group, manually_grouped=False)
    reinforce_edge(
        conn, "test-profile", pinned, strong_neighbor, ts=1000, weight_delta=RELOCATION_WEIGHT_THRESHOLD + 5.0
    )
    # Also stale enough to otherwise qualify for dead-weight.
    conn.execute("UPDATE targets SET last_seen = ? WHERE id = ?", (1000, pinned))

    now = int(DEAD_WEIGHT_MIN_DAYS * DAY_MS) + 10_000
    result = maintain_groups(conn, "test-profile", now_ms=now)

    assert all(r["target_id"] != pinned for r in result["relocations"])
    assert all(d["target_id"] != pinned for d in result["dead_weight"])
    stored_group_id = conn.execute("SELECT group_id FROM targets WHERE id = ?", (pinned,)).fetchone()[0]
    assert stored_group_id == home_group


def test_pinned_tab_is_still_exempt_even_in_deep_clean_mode(conn):
    """Deep clean narrows Tier 0 to pinned-only -- it must never widen
    the pinned exemption itself. Same setup as the test above, just run
    with mode=MODE_DEEP_CLEAN."""
    home_group = create_group(conn, "test-profile", GroupInput(name="Home"))
    other_group = create_group(conn, "test-profile", GroupInput(name="Other"))

    pinned = upsert_target(
        conn, "test-profile", TargetInput(kind="tab", title="Pinned", url_hash="hash-pinned", pinned=True)
    )
    strong_neighbor = _target(conn, "hash-other")
    set_target_group(conn, "test-profile", pinned, home_group, manually_grouped=False)
    set_target_group(conn, "test-profile", strong_neighbor, other_group, manually_grouped=False)
    reinforce_edge(
        conn, "test-profile", pinned, strong_neighbor, ts=1000, weight_delta=RELOCATION_WEIGHT_THRESHOLD + 5.0
    )
    conn.execute("UPDATE targets SET last_seen = ? WHERE id = ?", (1000, pinned))

    now = int(DEAD_WEIGHT_MIN_DAYS * DAY_MS) + 10_000
    result = maintain_groups(conn, "test-profile", now_ms=now, mode=MODE_DEEP_CLEAN)

    assert all(r["target_id"] != pinned for r in result["relocations"])
    assert all(d["target_id"] != pinned for d in result["dead_weight"])
    stored_group_id = conn.execute("SELECT group_id FROM targets WHERE id = ?", (pinned,)).fetchone()[0]
    assert stored_group_id == home_group


def test_weak_everywhere_quick_lookup_ungroups_and_flags_for_rundown(conn):
    group_id = create_group(conn, "test-profile", GroupInput(name="Misc"))
    a = _target(conn, "hash-a")
    set_target_group(conn, "test-profile", a, group_id, manually_grouped=False)
    # No edges at all, exactly one brief visit -- the quick-lookup signature.
    insert_event(conn, "test-profile", a, "focus", ts=1000, duration_ms=800)

    result = maintain_groups(conn, "test-profile", now_ms=1000)
    assert len(result["quick_lookup"]) == 1
    assert result["quick_lookup"][0] == {"target_id": a, "from_group": group_id}
    assert result["refiled"] == []

    stored_group_id = conn.execute("SELECT group_id FROM targets WHERE id = ?", (a,)).fetchone()[0]
    assert stored_group_id is None, "should be ungrouped either way, not left in a group it doesn't belong to"


def test_weak_everywhere_with_real_usage_is_refiled_not_quick_lookup(conn):
    group_id = create_group(conn, "test-profile", GroupInput(name="Misc"))
    a = _target(conn, "hash-a")
    set_target_group(conn, "test-profile", a, group_id, manually_grouped=False)
    # No edges, but several substantial visits -- not a one-off lookup,
    # just genuinely not homed anywhere yet.
    insert_event(conn, "test-profile", a, "focus", ts=1000, duration_ms=60_000)
    insert_event(conn, "test-profile", a, "focus", ts=2000, duration_ms=60_000)
    insert_event(conn, "test-profile", a, "focus", ts=3000, duration_ms=60_000)

    result = maintain_groups(conn, "test-profile", now_ms=3000)
    assert result["quick_lookup"] == []
    assert len(result["refiled"]) == 1
    assert result["refiled"][0] == {"target_id": a, "from_group": group_id}

    stored_group_id = conn.execute("SELECT group_id FROM targets WHERE id = ?", (a,)).fetchone()[0]
    assert stored_group_id is None


# --- standalone (never-grouped) targets ------------------------------------


def test_standalone_ungrouped_stale_target_is_flagged_dead_weight(conn):
    """The concrete gap this closes: a genuinely standalone tab (e.g. a
    recurring grocery-order tab used in a short burst every few weeks)
    never co-occurs with anything else, so clustering never groups it --
    and dead-weight used to only ever look at grouped targets, making a
    tab like this invisible to the rundown no matter how stale it got."""
    a = _target(conn, "hash-a")
    insert_event(conn, "test-profile", a, "focus", ts=1000, duration_ms=60_000)
    insert_event(conn, "test-profile", a, "focus", ts=2000, duration_ms=60_000)
    conn.execute("UPDATE targets SET last_seen = ? WHERE id = ?", (2000, a))

    now = 2000 + int(20 * DAY_MS)
    result = maintain_groups(conn, "test-profile", now_ms=now)

    assert len(result["dead_weight"]) == 1
    assert result["dead_weight"][0]["target_id"] == a
    assert result["dead_weight"][0]["group_id"] is None


def test_pinned_standalone_target_is_never_flagged_dead_weight(conn):
    a = upsert_target(
        conn, "test-profile", TargetInput(kind="tab", title="Pinned", url_hash="hash-pinned", pinned=True)
    )
    insert_event(conn, "test-profile", a, "focus", ts=1000, duration_ms=60_000)
    conn.execute("UPDATE targets SET last_seen = ? WHERE id = ?", (1000, a))

    now = 1000 + int(60 * DAY_MS)
    result = maintain_groups(conn, "test-profile", now_ms=now)

    assert result["dead_weight"] == []


def test_standalone_app_is_never_flagged_dead_weight(conn):
    """Apps have their own dedicated closure mechanism
    (find_quit_candidates, allowlist + idle-time) -- an idle app must
    never also get flagged via the generic tab dead-weight heuristic,
    which has no corresponding UI action for an app and would double up
    with (or contradict) a real quit-candidate flag."""
    app = upsert_target(
        conn, "test-profile", TargetInput(kind="app", title="Idle App", app_bundle_id="com.example.idle")
    )
    insert_event(conn, "test-profile", app, "focus", ts=1000, duration_ms=60_000)
    conn.execute("UPDATE targets SET last_seen = ? WHERE id = ?", (1000, app))

    now = 1000 + int(60 * DAY_MS)
    result = maintain_groups(conn, "test-profile", now_ms=now)

    assert result["dead_weight"] == []


# --- closure preference (domain_closure rules) -----------------------------


def test_closure_preference_protect_exempts_standalone_target(conn):
    a = _target(conn, "hash-a", domain="instacart.com")
    insert_event(conn, "test-profile", a, "focus", ts=1000, duration_ms=60_000)
    conn.execute("UPDATE targets SET last_seen = ? WHERE id = ?", (1000, a))
    record_correction(
        conn, "test-profile", {"action": "set_closure_preference", "domain": "instacart.com", "preference": "protect"}
    )

    now = 1000 + int(60 * DAY_MS)
    result = maintain_groups(conn, "test-profile", now_ms=now)

    assert result["dead_weight"] == []


def test_closure_preference_suggest_forces_dead_weight_past_the_base_floor(conn):
    """"suggest" bypasses the score/visit-count heuristic (these visits
    are substantial enough that the default heuristic wouldn't flag this
    for a long time) but still respects the base quiet-period floor --
    it must not fire the moment the tab is still in active use."""
    a = _target(conn, "hash-a", domain="instacart.com")
    for i in range(5):
        insert_event(conn, "test-profile", a, "focus", ts=1000 + i, duration_ms=300_000)
    conn.execute("UPDATE targets SET last_seen = ? WHERE id = ?", (1000, a))
    record_correction(
        conn, "test-profile", {"action": "set_closure_preference", "domain": "instacart.com", "preference": "suggest"}
    )

    before_floor = 1000 + int((DEAD_WEIGHT_MIN_DAYS - 1) * DAY_MS)
    result = maintain_groups(conn, "test-profile", now_ms=before_floor)
    assert result["dead_weight"] == [], "must still respect the base quiet-period floor, not flag mid-use"

    after_floor = 1000 + int(DEAD_WEIGHT_MIN_DAYS * DAY_MS) + 10_000
    result = maintain_groups(conn, "test-profile", now_ms=after_floor)
    assert len(result["dead_weight"]) == 1
    assert result["dead_weight"][0]["target_id"] == a


def test_closure_preference_suggest_forces_quick_lookup_despite_multiple_visits(conn):
    group_id = create_group(conn, "test-profile", GroupInput(name="Misc"))
    a = _target(conn, "hash-a", domain="instacart.com")
    set_target_group(conn, "test-profile", a, group_id, manually_grouped=False)
    # Multiple visits would normally disqualify this from quick_lookup
    # (QUICK_LOOKUP_MAX_VISITS=1) and land it in "refiled" instead.
    insert_event(conn, "test-profile", a, "focus", ts=1000, duration_ms=60_000)
    insert_event(conn, "test-profile", a, "focus", ts=2000, duration_ms=60_000)
    assert 2 > QUICK_LOOKUP_MAX_VISITS
    record_correction(
        conn, "test-profile", {"action": "set_closure_preference", "domain": "instacart.com", "preference": "suggest"}
    )

    result = maintain_groups(conn, "test-profile", now_ms=2000)

    assert len(result["quick_lookup"]) == 1
    assert result["quick_lookup"][0]["target_id"] == a
    assert result["refiled"] == []


def test_closure_preference_protect_forces_refiled_instead_of_quick_lookup(conn):
    group_id = create_group(conn, "test-profile", GroupInput(name="Misc"))
    a = _target(conn, "hash-a", domain="instacart.com")
    set_target_group(conn, "test-profile", a, group_id, manually_grouped=False)
    insert_event(conn, "test-profile", a, "focus", ts=1000, duration_ms=800)  # normally quick_lookup material
    record_correction(
        conn, "test-profile", {"action": "set_closure_preference", "domain": "instacart.com", "preference": "protect"}
    )

    result = maintain_groups(conn, "test-profile", now_ms=1000)

    assert result["quick_lookup"] == []
    assert len(result["refiled"]) == 1
    assert result["refiled"][0]["target_id"] == a
