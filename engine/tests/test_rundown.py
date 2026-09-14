"""Tests for request_rundown (SPEC.md §5.4/§5.5/§8.1) and the
maintenance.py additions it needed: dry_run and find_dead_groups.
"""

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
    touch_group_last_focused,
    upsert_target,
)
from tidepool_engine.graph import reinforce_edge
from tidepool_engine.maintenance import (
    GROUP_DEAD_MIN_DAYS,
    MODE_DEEP_CLEAN,
    RELOCATION_WEIGHT_THRESHOLD,
    find_dead_groups,
    maintain_groups,
)
from tidepool_engine.rundown import build_rundown


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.isolation_level = None
    c.execute("PRAGMA foreign_keys = ON")
    migrate(c, "test-profile")
    yield c


def _target(conn, url_hash, title="Example", domain="example.com"):
    return upsert_target(conn, "test-profile", TargetInput(kind="tab", title=title, url_hash=url_hash, domain=domain))


# --- maintain_groups(dry_run=True) --------------------------------------


def test_dry_run_reports_relocation_without_applying_it(conn):
    home_group = create_group(conn, "test-profile", GroupInput(name="Home"))
    other_group = create_group(conn, "test-profile", GroupInput(name="Other"))
    a = _target(conn, "hash-a")
    strong_neighbor = _target(conn, "hash-other")
    set_target_group(conn, "test-profile", a, home_group, manually_grouped=False)
    set_target_group(conn, "test-profile", strong_neighbor, other_group, manually_grouped=False)
    reinforce_edge(conn, "test-profile", a, strong_neighbor, ts=1000, weight_delta=RELOCATION_WEIGHT_THRESHOLD + 5.0)

    result = maintain_groups(conn, "test-profile", now_ms=1000, dry_run=True)

    # Edges are symmetric, so strong_neighbor legitimately relocates
    # toward `a`'s group too in this same pass -- what matters is that
    # `a`'s own relocation is reported but not applied.
    assert any(r["target_id"] == a for r in result["relocations"])
    stored_group_id = conn.execute("SELECT group_id FROM targets WHERE id = ?", (a,)).fetchone()[0]
    assert stored_group_id == home_group, "dry_run must not actually move the target"


def test_dry_run_reports_refile_without_ungrouping(conn):
    group_id = create_group(conn, "test-profile", GroupInput(name="Misc"))
    a = _target(conn, "hash-a")
    set_target_group(conn, "test-profile", a, group_id, manually_grouped=False)
    insert_event(conn, "test-profile", a, "focus", ts=1000, duration_ms=60_000)
    insert_event(conn, "test-profile", a, "focus", ts=2000, duration_ms=60_000)
    insert_event(conn, "test-profile", a, "focus", ts=3000, duration_ms=60_000)

    result = maintain_groups(conn, "test-profile", now_ms=3000, dry_run=True)

    assert len(result["refiled"]) == 1
    stored_group_id = conn.execute("SELECT group_id FROM targets WHERE id = ?", (a,)).fetchone()[0]
    assert stored_group_id == group_id, "dry_run must not actually ungroup the target"


def test_dry_run_still_reports_dead_weight_and_quick_lookup(conn):
    """Dead-weight/quick-lookup never mutate anything even outside dry_run
    -- dry_run must not change what gets reported for either."""
    group_id = create_group(conn, "test-profile", GroupInput(name="Misc"))
    a = _target(conn, "hash-a")
    set_target_group(conn, "test-profile", a, group_id, manually_grouped=False)
    insert_event(conn, "test-profile", a, "focus", ts=1000, duration_ms=800)

    result = maintain_groups(conn, "test-profile", now_ms=1000, dry_run=True)
    assert len(result["quick_lookup"]) == 1


# --- find_dead_groups -----------------------------------------------------


def test_stale_group_is_flagged_dead(conn):
    group_id = create_group(conn, "test-profile", GroupInput(name="Old Project"))
    touch_group_last_focused(conn, "test-profile", group_id, ts=1000)

    now = 1000 + int(GROUP_DEAD_MIN_DAYS * DAY_MS) + 10_000
    result = find_dead_groups(conn, "test-profile", now)

    assert len(result) == 1
    assert result[0]["group_id"] == group_id


def test_recently_focused_group_is_not_flagged_dead(conn):
    group_id = create_group(conn, "test-profile", GroupInput(name="Active"))
    touch_group_last_focused(conn, "test-profile", group_id, ts=1000)

    now = 1000 + int(GROUP_DEAD_MIN_DAYS * DAY_MS) - 10_000
    result = find_dead_groups(conn, "test-profile", now)

    assert result == []


def test_never_focused_group_falls_back_to_created_at(conn):
    group_id = create_group(conn, "test-profile", GroupInput(name="Never Used"))
    created_at = conn.execute("SELECT created_at FROM groups WHERE id = ?", (group_id,)).fetchone()[0]

    now = created_at + int(GROUP_DEAD_MIN_DAYS * DAY_MS) + 10_000
    result = find_dead_groups(conn, "test-profile", now)

    assert len(result) == 1
    assert result[0]["group_id"] == group_id


def test_group_containing_a_pinned_target_is_never_flagged_dead(conn):
    """Recommending a group for cleanup is itself a form of overriding a
    pinned tab's presence there -- excluded entirely, not just the
    pinned target within it."""
    group_id = create_group(conn, "test-profile", GroupInput(name="Reference"))
    touch_group_last_focused(conn, "test-profile", group_id, ts=1000)
    pinned = upsert_target(
        conn, "test-profile", TargetInput(kind="tab", title="Pinned", url_hash="hash-pinned", pinned=True)
    )
    set_target_group(conn, "test-profile", pinned, group_id, manually_grouped=False)

    now = 1000 + int(GROUP_DEAD_MIN_DAYS * DAY_MS) + 10_000
    result = find_dead_groups(conn, "test-profile", now)

    assert result == []


def test_tier0_group_is_still_flagged_dead(conn):
    """Tier 0 protects placement, not decay visibility -- same rule as
    per-target dead-weight."""
    group_id = create_group(
        conn, "test-profile", GroupInput(name="Pinned", manually_positioned=True)
    )
    touch_group_last_focused(conn, "test-profile", group_id, ts=1000)

    now = 1000 + int(GROUP_DEAD_MIN_DAYS * DAY_MS) + 10_000
    result = find_dead_groups(conn, "test-profile", now)

    assert len(result) == 1


# --- build_rundown ---------------------------------------------------------


def test_rundown_has_expected_shape_and_is_read_only(conn):
    home_group = create_group(conn, "test-profile", GroupInput(name="Home"))
    other_group = create_group(conn, "test-profile", GroupInput(name="Other"))
    a = _target(conn, "hash-a")
    strong_neighbor = _target(conn, "hash-other")
    set_target_group(conn, "test-profile", a, home_group, manually_grouped=False)
    set_target_group(conn, "test-profile", strong_neighbor, other_group, manually_grouped=False)
    reinforce_edge(conn, "test-profile", a, strong_neighbor, ts=1000, weight_delta=RELOCATION_WEIGHT_THRESHOLD + 5.0)

    rundown = build_rundown(conn, "test-profile", now_ms=1000)

    assert rundown["type"] == "rundown"
    assert rundown["resource_cost"] == []
    # Edges are symmetric, so strong_neighbor is also reported as a
    # recommended relocation -- what matters is that `a`'s shows up too.
    assert any(e["target_id"] == a for e in rundown["evictions"])

    stored_group_id = conn.execute("SELECT group_id FROM targets WHERE id = ?", (a,)).fetchone()[0]
    assert stored_group_id == home_group, "viewing the rundown must never itself relocate a target"


def test_rundown_includes_dead_groups_and_dead_tabs(conn):
    dead_group = create_group(conn, "test-profile", GroupInput(name="Old"))
    touch_group_last_focused(conn, "test-profile", dead_group, ts=1000)

    stale_target_group = create_group(conn, "test-profile", GroupInput(name="Work"))
    a = _target(conn, "hash-a")
    b = _target(conn, "hash-b")
    set_target_group(conn, "test-profile", a, stale_target_group, manually_grouped=False)
    set_target_group(conn, "test-profile", b, stale_target_group, manually_grouped=False)
    reinforce_edge(conn, "test-profile", a, b, ts=1000, weight_delta=20.0)
    conn.execute("UPDATE targets SET last_seen = ? WHERE id = ?", (1000, a))

    now = 1000 + int(GROUP_DEAD_MIN_DAYS * DAY_MS) + 10_000
    rundown = build_rundown(conn, "test-profile", now_ms=now)

    assert any(g["group_id"] == dead_group for g in rundown["dead_groups"])
    assert any(t["target_id"] == a for t in rundown["dead_tabs"])


def test_rundown_resource_cost_reflects_a_real_sample(conn):
    from tidepool_engine.resource_cost import record_sample

    app = upsert_target(conn, "test-profile", TargetInput(kind="app", title="App", app_bundle_id="com.example.app"))
    record_sample(conn, "test-profile", app, ts=1000, memory_bytes=2_100_000_000, cpu_percent=12.0)

    rundown = build_rundown(conn, "test-profile", now_ms=1000)

    assert len(rundown["resource_cost"]) == 1
    assert rundown["resource_cost"][0]["target_id"] == app
    assert rundown["resource_cost"][0]["memory_bytes"] == 2_100_000_000


def test_rundown_browser_resource_cost_is_separate_from_resource_cost(conn):
    from tidepool_engine.resource_cost import record_sample

    chrome = upsert_target(conn, "test-profile", TargetInput(kind="app", title="Chrome", app_bundle_id="com.google.Chrome"))
    other_app = upsert_target(conn, "test-profile", TargetInput(kind="app", title="Notes", app_bundle_id="com.example.notes"))
    record_sample(conn, "test-profile", chrome, ts=1000, memory_bytes=4_200_000_000, cpu_percent=8.0)
    record_sample(conn, "test-profile", other_app, ts=1000, memory_bytes=100, cpu_percent=1.0)

    rundown = build_rundown(conn, "test-profile", now_ms=1000)

    # Both apps' whole-process cost is in the general resource_cost list...
    assert {c["target_id"] for c in rundown["resource_cost"]} == {chrome, other_app}
    # ...but only the recognized browser also appears in browser_resource_cost,
    # which is what a client would show beside tab rows per SPEC.md's
    # "browser-aggregate memory, not per-tab" guidance.
    assert {c["target_id"] for c in rundown["browser_resource_cost"]} == {chrome}


def test_rundown_previews_deep_clean_without_applying_it(conn):
    """mode=MODE_DEEP_CLEAN must preview a Tier 0 relocation the rundown
    would otherwise never report (basic mode never evicts manually_grouped
    targets), while still never actually moving anything -- dry_run=True
    is passed through regardless of mode."""
    home_group = create_group(conn, "test-profile", GroupInput(name="Home", position=0, manually_positioned=True))
    other_group = create_group(conn, "test-profile", GroupInput(name="Other"))
    a = _target(conn, "hash-a")
    strong_neighbor = _target(conn, "hash-other")
    set_target_group(conn, "test-profile", a, home_group, manually_grouped=True)  # Tier 0
    set_target_group(conn, "test-profile", strong_neighbor, other_group, manually_grouped=False)
    reinforce_edge(conn, "test-profile", a, strong_neighbor, ts=1000, weight_delta=RELOCATION_WEIGHT_THRESHOLD + 5.0)

    basic = build_rundown(conn, "test-profile", now_ms=1000)
    assert basic["mode"] == "basic"
    assert all(e["target_id"] != a for e in basic["evictions"])

    deep_clean = build_rundown(conn, "test-profile", now_ms=1000, mode=MODE_DEEP_CLEAN)
    assert deep_clean["mode"] == "deep_clean"
    assert any(e["target_id"] == a for e in deep_clean["evictions"])

    stored_group_id = conn.execute("SELECT group_id FROM targets WHERE id = ?", (a,)).fetchone()[0]
    assert stored_group_id == home_group, "previewing deep clean must never actually apply it"


def test_invalid_mode_is_rejected(conn):
    with pytest.raises(ValueError):
        build_rundown(conn, "test-profile", now_ms=1000, mode="nonsense")


def test_rundown_includes_quit_candidates(conn):
    from tidepool_engine.maintenance import QUIT_CANDIDATE_MIN_IDLE_MS

    app = upsert_target(
        conn, "test-profile", TargetInput(kind="app", title="Idle App", app_bundle_id="com.example.idle")
    )
    conn.execute("UPDATE targets SET last_seen = 0, quit_allowed = 1 WHERE id = ?", (app,))

    rundown = build_rundown(conn, "test-profile", now_ms=QUIT_CANDIDATE_MIN_IDLE_MS + 10_000)

    assert any(c["target_id"] == app for c in rundown["quit_candidates"])
