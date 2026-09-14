"""Tests for SPEC.md §5.6 group ordering."""

import sqlite3

import pytest

from tidepool_engine import bridge
from tidepool_engine.db import (
    GroupInput,
    TargetInput,
    create_group,
    list_groups,
    migrate,
    set_target_group,
    touch_group_last_focused,
    upsert_target,
)
from tidepool_engine.maintenance import MODE_DEEP_CLEAN
from tidepool_engine.ordering import compute_dock_order, compute_group_order, dock_order


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.isolation_level = None
    c.execute("PRAGMA foreign_keys = ON")
    migrate(c, "test-profile")
    yield c


def _positions(conn, profile_id="test-profile"):
    return {g["name"]: g["position"] for g in list_groups(conn, profile_id)}


def test_most_recently_focused_non_tier0_group_goes_leftmost(conn):
    old = create_group(conn, "test-profile", GroupInput(name="Old"))
    recent = create_group(conn, "test-profile", GroupInput(name="Recent"))
    touch_group_last_focused(conn, "test-profile", old, ts=1000)
    touch_group_last_focused(conn, "test-profile", recent, ts=5000)

    compute_group_order(conn, "test-profile")

    positions = _positions(conn)
    assert positions["Recent"] < positions["Old"]


def test_never_focused_group_sorts_last(conn):
    focused = create_group(conn, "test-profile", GroupInput(name="Focused"))
    never = create_group(conn, "test-profile", GroupInput(name="Never"))
    touch_group_last_focused(conn, "test-profile", focused, ts=1000)

    compute_group_order(conn, "test-profile")

    positions = _positions(conn)
    assert positions["Focused"] < positions["Never"]


def test_tier0_group_position_is_never_touched(conn):
    tier0 = create_group(
        conn, "test-profile", GroupInput(name="Pinned", position=0, manually_positioned=True)
    )
    engine_group = create_group(conn, "test-profile", GroupInput(name="Engine"))
    touch_group_last_focused(conn, "test-profile", engine_group, ts=9999)

    compute_group_order(conn, "test-profile")

    row = conn.execute("SELECT position FROM groups WHERE id = ?", (tier0,)).fetchone()
    assert row[0] == 0, "Tier 0 position must never be touched, regardless of recency signal elsewhere"


def test_non_tier0_groups_are_packed_after_tier0_groups(conn):
    create_group(conn, "test-profile", GroupInput(name="Pinned A", position=0, manually_positioned=True))
    create_group(conn, "test-profile", GroupInput(name="Pinned B", position=1, manually_positioned=True))
    engine_group = create_group(conn, "test-profile", GroupInput(name="Engine"))
    touch_group_last_focused(conn, "test-profile", engine_group, ts=1000)

    compute_group_order(conn, "test-profile")

    positions = _positions(conn)
    assert positions["Pinned A"] == 0
    assert positions["Pinned B"] == 1
    assert positions["Engine"] == 2


def test_reordering_is_idempotent_and_stable_when_nothing_changed(conn):
    a = create_group(conn, "test-profile", GroupInput(name="A"))
    b = create_group(conn, "test-profile", GroupInput(name="B"))
    touch_group_last_focused(conn, "test-profile", a, ts=2000)
    touch_group_last_focused(conn, "test-profile", b, ts=1000)

    compute_group_order(conn, "test-profile")
    first_run = _positions(conn)

    # No new focus events happened -- running again must not reshuffle
    # anything (SPEC.md §5.6's "stable/inactive groups don't shuffle
    # position on every run").
    compute_group_order(conn, "test-profile")
    second_run = _positions(conn)

    assert first_run == second_run


def test_out_of_order_focus_event_never_moves_last_focused_at_backwards(conn):
    a = create_group(conn, "test-profile", GroupInput(name="A"))
    b = create_group(conn, "test-profile", GroupInput(name="B"))
    touch_group_last_focused(conn, "test-profile", a, ts=5000)
    touch_group_last_focused(conn, "test-profile", a, ts=1000)  # a delayed, older event
    touch_group_last_focused(conn, "test-profile", b, ts=2000)

    compute_group_order(conn, "test-profile")

    positions = _positions(conn)
    assert positions["A"] < positions["B"], "A's real last_focused_at (5000) must win over the stale, out-of-order event"


def test_deep_clean_mode_reorders_a_tier0_group(conn):
    """CLAUDE.md's recorded deep-clean decision: manually_positioned is
    fair game once the user opts into deep clean, unlike basic mode
    (test_tier0_group_position_is_never_touched above)."""
    tier0 = create_group(
        conn, "test-profile", GroupInput(name="Pinned", position=0, manually_positioned=True)
    )
    engine_group = create_group(conn, "test-profile", GroupInput(name="Engine"))
    touch_group_last_focused(conn, "test-profile", engine_group, ts=9999)

    compute_group_order(conn, "test-profile", mode=MODE_DEEP_CLEAN)

    positions = _positions(conn)
    assert positions["Engine"] < positions["Pinned"], "deep clean must let a more-recent group outrank a Tier 0 one"


def test_real_focus_event_through_handle_event_bumps_group_last_focused_at(conn):
    """End-to-end check that bridge.handle_event's wiring (added alongside
    ordering.py) actually populates last_focused_at from a real event,
    not just from touch_group_last_focused called directly like every
    other test in this file.
    """
    group_id = create_group(conn, "test-profile", GroupInput(name="Work"))
    target_id = upsert_target(conn, "test-profile", TargetInput(kind="tab", title="Example", url_hash="hash-a", domain="example.com"))
    set_target_group(conn, "test-profile", target_id, group_id, manually_grouped=False)

    ack = bridge.handle_event(
        conn, "test-profile", {"type": "event", "kind": "focus", "target_id": target_id, "ts": 4242, "duration_ms": 1000}
    )
    assert ack["type"] == "ack"

    last_focused_at = conn.execute("SELECT last_focused_at FROM groups WHERE id = ?", (group_id,)).fetchone()[0]
    assert last_focused_at == 4242


def test_focus_event_on_ungrouped_target_does_not_error(conn):
    target_id = upsert_target(conn, "test-profile", TargetInput(kind="tab", title="Loner", url_hash="hash-b", domain="example.com"))

    ack = bridge.handle_event(
        conn, "test-profile", {"type": "event", "kind": "focus", "target_id": target_id, "ts": 1000, "duration_ms": 1000}
    )
    assert ack["type"] == "ack"


# --- dock ordering (§9.1) ---------------------------------------------------


def _app(conn, bundle_id, title="App", last_seen=None):
    target_id = upsert_target(conn, "test-profile", TargetInput(kind="app", title=title, app_bundle_id=bundle_id))
    if last_seen is not None:
        conn.execute("UPDATE targets SET last_seen = ? WHERE id = ?", (last_seen, target_id))
    return target_id


def test_most_recently_used_app_goes_first(conn):
    old = _app(conn, "com.example.old", last_seen=1000)
    recent = _app(conn, "com.example.recent", last_seen=5000)

    compute_dock_order(conn, "test-profile")

    order = dock_order(conn, "test-profile")
    assert order.index(recent) < order.index(old)


def test_tier0_app_position_is_never_touched(conn):
    tier0 = _app(conn, "com.example.pinned", last_seen=1000)
    conn.execute(
        "UPDATE targets SET dock_position = 0, dock_manually_positioned = 1 WHERE id = ?", (tier0,)
    )
    recent = _app(conn, "com.example.recent", last_seen=9999)

    compute_dock_order(conn, "test-profile")

    position = conn.execute("SELECT dock_position FROM targets WHERE id = ?", (tier0,)).fetchone()[0]
    assert position == 0
    order = dock_order(conn, "test-profile")
    assert order[0] == tier0, "Tier 0 app must stay ahead of everything else, regardless of recency"


def test_non_tier0_apps_are_packed_after_tier0_apps(conn):
    conn.execute(
        "UPDATE targets SET dock_position = 0, dock_manually_positioned = 1 WHERE id = ?",
        (_app(conn, "com.example.pinned", last_seen=1000),),
    )
    recent = _app(conn, "com.example.recent", last_seen=5000)

    compute_dock_order(conn, "test-profile")

    order = dock_order(conn, "test-profile")
    assert order[1] == recent


def test_deep_clean_mode_reorders_a_tier0_app(conn):
    tier0 = _app(conn, "com.example.pinned", last_seen=1000)
    conn.execute(
        "UPDATE targets SET dock_position = 0, dock_manually_positioned = 1 WHERE id = ?", (tier0,)
    )
    recent = _app(conn, "com.example.recent", last_seen=9999)

    compute_dock_order(conn, "test-profile", mode=MODE_DEEP_CLEAN)

    order = dock_order(conn, "test-profile")
    assert order[0] == recent, "deep clean must let a more-recently-used app outrank a Tier 0 one"


def test_only_app_targets_are_ordered_not_tabs_or_files(conn):
    app = _app(conn, "com.example.app", last_seen=1000)
    tab = upsert_target(conn, "test-profile", TargetInput(kind="tab", title="Tab", url_hash="hash-a"))

    compute_dock_order(conn, "test-profile")

    order = dock_order(conn, "test-profile")
    assert order == [app]
    assert tab not in order


# --- quit candidates (§9.1) --------------------------------------------------


def test_quit_candidate_requires_allowlisting(conn):
    from tidepool_engine.maintenance import QUIT_CANDIDATE_MIN_IDLE_MS, find_quit_candidates

    not_allowed = _app(conn, "com.example.notallowed", last_seen=0)
    now = QUIT_CANDIDATE_MIN_IDLE_MS + 10_000

    candidates = find_quit_candidates(conn, "test-profile", now_ms=now)
    assert all(c["target_id"] != not_allowed for c in candidates)


def test_allowlisted_idle_app_is_a_quit_candidate(conn):
    from tidepool_engine.maintenance import QUIT_CANDIDATE_MIN_IDLE_MS, find_quit_candidates

    allowed = _app(conn, "com.example.allowed", last_seen=0)
    conn.execute("UPDATE targets SET quit_allowed = 1 WHERE id = ?", (allowed,))
    now = QUIT_CANDIDATE_MIN_IDLE_MS + 10_000

    candidates = find_quit_candidates(conn, "test-profile", now_ms=now)
    assert len(candidates) == 1
    assert candidates[0]["target_id"] == allowed


def test_allowlisted_but_recently_used_app_is_not_a_quit_candidate(conn):
    from tidepool_engine.maintenance import find_quit_candidates

    allowed = _app(conn, "com.example.allowed", last_seen=900)
    conn.execute("UPDATE targets SET quit_allowed = 1 WHERE id = ?", (allowed,))

    candidates = find_quit_candidates(conn, "test-profile", now_ms=1000)
    assert candidates == []


def test_quit_candidate_with_no_resource_sample_reports_none(conn):
    """Honest "no data" rather than treating an unsampled app as free --
    SPEC.md §8.1 requires never fabricating a number."""
    from tidepool_engine.maintenance import QUIT_CANDIDATE_MIN_IDLE_MS, find_quit_candidates

    allowed = _app(conn, "com.example.allowed", last_seen=0)
    conn.execute("UPDATE targets SET quit_allowed = 1 WHERE id = ?", (allowed,))
    now = QUIT_CANDIDATE_MIN_IDLE_MS + 10_000

    [candidate] = find_quit_candidates(conn, "test-profile", now_ms=now)
    assert candidate["resource_cost"] is None


def test_quit_candidates_sort_expensive_before_free(conn):
    """SPEC.md §8.1: "resource cost... factors into sort order --
    idle+expensive outranks idle+free." Both apps are equally idle; only
    memory should decide the order."""
    from tidepool_engine.maintenance import QUIT_CANDIDATE_MIN_IDLE_MS, find_quit_candidates
    from tidepool_engine.resource_cost import record_sample

    cheap = _app(conn, "com.example.cheap", last_seen=0)
    expensive = _app(conn, "com.example.expensive", last_seen=0)
    conn.execute("UPDATE targets SET quit_allowed = 1 WHERE id IN (?, ?)", (cheap, expensive))
    now = QUIT_CANDIDATE_MIN_IDLE_MS + 10_000
    record_sample(conn, "test-profile", cheap, ts=now, memory_bytes=1_000_000, cpu_percent=1.0)
    record_sample(conn, "test-profile", expensive, ts=now, memory_bytes=2_000_000_000, cpu_percent=40.0)

    candidates = find_quit_candidates(conn, "test-profile", now_ms=now)
    assert [c["target_id"] for c in candidates] == [expensive, cheap]


def test_quit_candidates_with_data_outrank_candidates_without_it(conn):
    """A candidate with an unknown cost must never sort ahead of one
    with a real, known cost, regardless of relative idle time."""
    from tidepool_engine.maintenance import QUIT_CANDIDATE_MIN_IDLE_MS, find_quit_candidates
    from tidepool_engine.resource_cost import record_sample

    unknown_cost = _app(conn, "com.example.unknown", last_seen=0)
    known_cost = _app(conn, "com.example.known", last_seen=100)
    conn.execute("UPDATE targets SET quit_allowed = 1 WHERE id IN (?, ?)", (unknown_cost, known_cost))
    now = QUIT_CANDIDATE_MIN_IDLE_MS + 10_000
    record_sample(conn, "test-profile", known_cost, ts=now, memory_bytes=1, cpu_percent=1.0)

    candidates = find_quit_candidates(conn, "test-profile", now_ms=now)
    assert [c["target_id"] for c in candidates] == [known_cost, unknown_cost]
