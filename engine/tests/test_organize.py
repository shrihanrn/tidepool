"""Tests for request_organize (SPEC.md §5.4/§5.6), the entry point
tying together maintenance, clustering, and ordering into one plan.
"""

import sqlite3

import pytest

from tidepool_engine.clustering import MIN_CLUSTER_EDGE_WEIGHT
from tidepool_engine.db import (
    GroupInput,
    TargetInput,
    create_group,
    insert_event,
    migrate,
    set_target_group,
    upsert_target,
)
from tidepool_engine.graph import reinforce_edge
from tidepool_engine.maintenance import MODE_DEEP_CLEAN, RELOCATION_WEIGHT_THRESHOLD
from tidepool_engine.organize import build_organize_plan


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.isolation_level = None
    c.execute("PRAGMA foreign_keys = ON")
    migrate(c, "test-profile")
    yield c


def _target(conn, url_hash, title="Example", domain="example.com"):
    return upsert_target(conn, "test-profile", TargetInput(kind="tab", title=title, url_hash=url_hash, domain=domain))


def test_plan_has_the_expected_top_level_shape(conn):
    plan = build_organize_plan(conn, "test-profile", now_ms=1000)
    assert plan["type"] == "organize_plan"
    assert plan["mode"] == "basic"
    assert plan["groups"] == []
    assert plan["evictions"] == []
    assert plan["dock_order"] == []


def test_invalid_mode_is_rejected(conn):
    with pytest.raises(ValueError):
        build_organize_plan(conn, "test-profile", now_ms=1000, mode="nonsense")


def test_dock_order_reflects_recency(conn):
    old = upsert_target(conn, "test-profile", TargetInput(kind="app", title="Old", app_bundle_id="com.example.old"))
    conn.execute("UPDATE targets SET last_seen = ? WHERE id = ?", (1000, old))
    recent = upsert_target(
        conn, "test-profile", TargetInput(kind="app", title="Recent", app_bundle_id="com.example.recent")
    )
    conn.execute("UPDATE targets SET last_seen = ? WHERE id = ?", (5000, recent))

    plan = build_organize_plan(conn, "test-profile", now_ms=5000)

    assert plan["dock_order"].index(recent) < plan["dock_order"].index(old)


def test_relocation_from_maintenance_is_applied_and_reported_as_an_eviction(conn):
    home_group = create_group(conn, "test-profile", GroupInput(name="Home"))
    other_group = create_group(conn, "test-profile", GroupInput(name="Other"))
    a = _target(conn, "hash-a")
    strong_neighbor = _target(conn, "hash-other")
    set_target_group(conn, "test-profile", a, home_group, manually_grouped=False)
    set_target_group(conn, "test-profile", strong_neighbor, other_group, manually_grouped=False)
    reinforce_edge(conn, "test-profile", a, strong_neighbor, ts=1000, weight_delta=RELOCATION_WEIGHT_THRESHOLD + 5.0)

    plan = build_organize_plan(conn, "test-profile", now_ms=1000)

    assert any(e["target_id"] == a and e["to_group"] == other_group for e in plan["evictions"])
    stored_group_id = conn.execute("SELECT group_id FROM targets WHERE id = ?", (a,)).fetchone()[0]
    assert stored_group_id == other_group


def test_ungrouped_cluster_becomes_a_new_group_in_the_plan(conn):
    a = _target(conn, "hash-a", title="Cluster Home")
    b = _target(conn, "hash-b", title="Cluster Home")
    reinforce_edge(conn, "test-profile", a, b, ts=1000, weight_delta=MIN_CLUSTER_EDGE_WEIGHT + 1.0)

    plan = build_organize_plan(conn, "test-profile", now_ms=1000)

    assert len(plan["groups"]) == 1
    new_group = plan["groups"][0]
    assert set(new_group["target_ids"]) == {a, b}


def test_deep_clean_mode_clusters_a_weaker_signal_basic_mode_would_leave_ungrouped(conn):
    """Explicit product direction: deep clean should also be more
    willing to form brand-new groups out of weakly-connected ungrouped
    targets, not just relocate existing placements. An edge weight of
    0.7 sits between the two modes' clustering thresholds (basic 1.0,
    deep clean 0.5, per DEEP_CLEAN_WEIGHT_SCALE)."""
    a = _target(conn, "hash-a", title="Weak Signal", domain="alpha.com")
    b = _target(conn, "hash-b", title="Different Words", domain="zephyr.org")
    reinforce_edge(conn, "test-profile", a, b, ts=1000, weight_delta=0.7)

    basic_plan = build_organize_plan(conn, "test-profile", now_ms=1000)
    assert basic_plan["groups"] == [], "basic mode must not cluster this sub-threshold pair"

    deep_clean_plan = build_organize_plan(conn, "test-profile", now_ms=1000, mode=MODE_DEEP_CLEAN)
    assert len(deep_clean_plan["groups"]) == 1
    assert set(deep_clean_plan["groups"][0]["target_ids"]) == {a, b}


def test_tier0_group_is_never_relocated_or_reordered_out_of_place(conn):
    tier0_group = create_group(conn, "test-profile", GroupInput(name="Pinned", position=0, manually_positioned=True))
    a = _target(conn, "hash-a")
    strong_neighbor = _target(conn, "hash-other")
    other_group = create_group(conn, "test-profile", GroupInput(name="Other"))
    set_target_group(conn, "test-profile", a, tier0_group, manually_grouped=True)
    set_target_group(conn, "test-profile", strong_neighbor, other_group, manually_grouped=False)
    reinforce_edge(conn, "test-profile", a, strong_neighbor, ts=1000, weight_delta=RELOCATION_WEIGHT_THRESHOLD + 5.0)

    plan = build_organize_plan(conn, "test-profile", now_ms=1000)

    pinned_plan_group = next(g for g in plan["groups"] if g["id"] == tier0_group)
    assert pinned_plan_group["position"] == 0
    assert a in pinned_plan_group["target_ids"]
    assert all(e["target_id"] != a for e in plan["evictions"])


def test_deep_clean_mode_relocates_a_tier0_group_member(conn):
    """End-to-end counterpart to test_tier0_group_is_never_relocated_out_of_place
    above -- with mode=MODE_DEEP_CLEAN, the same Tier 0 tab must relocate."""
    tier0_group = create_group(conn, "test-profile", GroupInput(name="Pinned", position=0, manually_positioned=True))
    a = _target(conn, "hash-a")
    strong_neighbor = _target(conn, "hash-other")
    other_group = create_group(conn, "test-profile", GroupInput(name="Other"))
    set_target_group(conn, "test-profile", a, tier0_group, manually_grouped=True)
    set_target_group(conn, "test-profile", strong_neighbor, other_group, manually_grouped=False)
    reinforce_edge(conn, "test-profile", a, strong_neighbor, ts=1000, weight_delta=RELOCATION_WEIGHT_THRESHOLD + 5.0)

    plan = build_organize_plan(conn, "test-profile", now_ms=1000, mode=MODE_DEEP_CLEAN)

    assert plan["mode"] == "deep_clean"
    assert any(e["target_id"] == a and e["to_group"] == other_group for e in plan["evictions"])


def test_refiled_target_from_maintenance_is_picked_up_by_clustering_in_the_same_run(conn):
    """A target that's weak-everywhere-but-real-usage gets ungrouped by
    maintenance ('refiled') and should be eligible for clustering in the
    *same* organize call, not require a second run."""
    stale_group = create_group(conn, "test-profile", GroupInput(name="Stale Home"))
    a = _target(conn, "hash-a", title="Shared Interest")
    b = _target(conn, "hash-b", title="Shared Interest")
    set_target_group(conn, "test-profile", a, stale_group, manually_grouped=False)
    # Real usage (several substantial visits) but no edges -> "refiled,"
    # not "quick_lookup", per maintenance.py's split.
    insert_event(conn, "test-profile", a, "focus", ts=1000, duration_ms=60_000)
    insert_event(conn, "test-profile", a, "focus", ts=2000, duration_ms=60_000)
    insert_event(conn, "test-profile", a, "focus", ts=3000, duration_ms=60_000)
    reinforce_edge(conn, "test-profile", a, b, ts=3000, weight_delta=MIN_CLUSTER_EDGE_WEIGHT + 1.0)

    plan = build_organize_plan(conn, "test-profile", now_ms=3000)

    # The old group still exists as a row (organize doesn't delete empty
    # groups -- see CLAUDE.md's note on this being an open question) but
    # is now empty; the real assertion is that a new cluster containing
    # both `a` and `b` was formed in this same run.
    new_cluster = next(g for g in plan["groups"] if g["id"] != stale_group)
    assert set(new_cluster["target_ids"]) == {a, b}
    stale_home = next(g for g in plan["groups"] if g["id"] == stale_group)
    assert stale_home["target_ids"] == []


def test_quick_lookup_target_is_not_included_in_the_organize_plan(conn):
    """Quick-lookup closure candidates are rundown material (consent-gated),
    not something organize acts on or reports as a group/eviction."""
    group_id = create_group(conn, "test-profile", GroupInput(name="Misc"))
    a = _target(conn, "hash-a")
    set_target_group(conn, "test-profile", a, group_id, manually_grouped=False)
    insert_event(conn, "test-profile", a, "focus", ts=1000, duration_ms=800)

    plan = build_organize_plan(conn, "test-profile", now_ms=1000)

    # `a` is ungrouped as quick_lookup (single-visit, low score) but there's
    # no second ungrouped target to cluster it with, and it's a closure
    # candidate, not an eviction -- it must not appear in any group's
    # membership or in the evictions list. The old "Misc" group still
    # exists as a now-empty row (see the sibling refiled-target test).
    assert all(a not in g["target_ids"] for g in plan["groups"])
    assert plan["evictions"] == []


def test_ordering_reflects_recency_after_organize_runs(conn):
    stale = create_group(conn, "test-profile", GroupInput(name="Stale"))
    a = _target(conn, "hash-a")
    b = _target(conn, "hash-b")
    set_target_group(conn, "test-profile", a, stale, manually_grouped=False)
    set_target_group(conn, "test-profile", b, stale, manually_grouped=False)
    reinforce_edge(conn, "test-profile", a, b, ts=1000, weight_delta=RELOCATION_WEIGHT_THRESHOLD + 1.0)
    insert_event(conn, "test-profile", a, "focus", ts=5000, duration_ms=10_000)

    from tidepool_engine.db import touch_group_last_focused

    fresh = create_group(conn, "test-profile", GroupInput(name="Fresh"))
    touch_group_last_focused(conn, "test-profile", fresh, ts=9000)

    plan = build_organize_plan(conn, "test-profile", now_ms=9000)

    positions = {g["name"]: g["position"] for g in plan["groups"]}
    assert positions["Fresh"] < positions["Stale"]
