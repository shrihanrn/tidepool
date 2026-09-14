"""Tests for SPEC.md §8.3, context-split detection."""

import sqlite3

import pytest

from tidepool_engine import bridge
from tidepool_engine.db import DAY_MS, TargetInput, migrate, upsert_target
from tidepool_engine.graph import reinforce_edge
from tidepool_engine.observations import (
    CONTEXT_SPLIT_EDGE_WEIGHT,
    CONTEXT_SPLIT_KIND,
    MIN_CONTEXT_SIZE,
    MIN_SUSTAINED_SPAN_MS,
    create_context_split_observation,
    find_context_split_candidate,
    list_observations,
)


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.isolation_level = None
    c.execute("PRAGMA foreign_keys = ON")
    migrate(c, "test-profile")
    yield c


def _cluster(conn, prefix, size, edge_ts, edge_weight=CONTEXT_SPLIT_EDGE_WEIGHT * 3):
    """A path graph a0-a1-a2-...-a(size-1) -- one connected component of
    `size` members, all internal edges reinforced at `edge_ts`."""
    ids = [
        upsert_target(conn, "test-profile", TargetInput(kind="tab", title=f"{prefix}{i}", url_hash=f"{prefix}-{i}"))
        for i in range(size)
    ]
    for a, b in zip(ids, ids[1:]):
        reinforce_edge(conn, "test-profile", a, b, ts=edge_ts, weight_delta=edge_weight)
    return ids


# --- find_context_split_candidate -------------------------------------------


def test_two_sustained_dense_clusters_are_found(conn):
    old_ts = 0
    now = MIN_SUSTAINED_SPAN_MS + 10_000
    work = _cluster(conn, "work", MIN_CONTEXT_SIZE, edge_ts=old_ts)
    personal = _cluster(conn, "personal", MIN_CONTEXT_SIZE, edge_ts=old_ts)

    candidate = find_context_split_candidate(conn, "test-profile", now_ms=now)

    assert candidate is not None
    found = {frozenset(candidate["cluster_a"]), frozenset(candidate["cluster_b"])}
    assert found == {frozenset(work), frozenset(personal)}


def test_only_one_large_cluster_does_not_qualify(conn):
    old_ts = 0
    now = MIN_SUSTAINED_SPAN_MS + 10_000
    _cluster(conn, "work", MIN_CONTEXT_SIZE, edge_ts=old_ts)
    _cluster(conn, "small", MIN_CONTEXT_SIZE - 1, edge_ts=old_ts)  # below MIN_CONTEXT_SIZE

    candidate = find_context_split_candidate(conn, "test-profile", now_ms=now)
    assert candidate is None


def test_recent_clusters_are_not_sustained_long_enough(conn):
    """SPEC.md: "fire conservatively... sustained over roughly a week,
    not a one-off pattern" -- two clusters formed all in the same
    afternoon must not qualify, no matter how dense."""
    recent_ts = MIN_SUSTAINED_SPAN_MS  # not old enough relative to `now` below
    now = MIN_SUSTAINED_SPAN_MS + 10_000
    _cluster(conn, "work", MIN_CONTEXT_SIZE, edge_ts=recent_ts)
    _cluster(conn, "personal", MIN_CONTEXT_SIZE, edge_ts=recent_ts)

    candidate = find_context_split_candidate(conn, "test-profile", now_ms=now)
    assert candidate is None


def test_weak_edges_do_not_form_a_qualifying_cluster(conn):
    old_ts = 0
    now = MIN_SUSTAINED_SPAN_MS + 10_000
    _cluster(conn, "work", MIN_CONTEXT_SIZE, edge_ts=old_ts, edge_weight=CONTEXT_SPLIT_EDGE_WEIGHT - 0.5)
    _cluster(conn, "personal", MIN_CONTEXT_SIZE, edge_ts=old_ts, edge_weight=CONTEXT_SPLIT_EDGE_WEIGHT - 0.5)

    candidate = find_context_split_candidate(conn, "test-profile", now_ms=now)
    assert candidate is None


def test_a_single_connected_graph_does_not_qualify(conn):
    """Bridging the two clusters with one strong edge merges them into a
    single component -- no split to suggest."""
    old_ts = 0
    now = MIN_SUSTAINED_SPAN_MS + 10_000
    work = _cluster(conn, "work", MIN_CONTEXT_SIZE, edge_ts=old_ts)
    personal = _cluster(conn, "personal", MIN_CONTEXT_SIZE, edge_ts=old_ts)
    reinforce_edge(conn, "test-profile", work[0], personal[0], ts=old_ts, weight_delta=CONTEXT_SPLIT_EDGE_WEIGHT * 3)

    candidate = find_context_split_candidate(conn, "test-profile", now_ms=now)
    assert candidate is None


def test_app_targets_are_excluded_from_clusters(conn):
    """SPEC.md's v1 execution ("separate browser windows") is a
    tab/window concept an app can't participate in -- a strongly
    co-occurring app (e.g. Slack open throughout a work cluster) must
    never end up inside a suggested cluster."""
    old_ts = 0
    now = MIN_SUSTAINED_SPAN_MS + 10_000
    work = _cluster(conn, "work", MIN_CONTEXT_SIZE, edge_ts=old_ts)
    personal = _cluster(conn, "personal", MIN_CONTEXT_SIZE, edge_ts=old_ts)
    app = upsert_target(conn, "test-profile", TargetInput(kind="app", title="Slack", app_bundle_id="com.slack.app"))
    reinforce_edge(conn, "test-profile", app, work[0], ts=old_ts, weight_delta=CONTEXT_SPLIT_EDGE_WEIGHT * 3)

    candidate = find_context_split_candidate(conn, "test-profile", now_ms=now)

    assert candidate is not None
    assert app not in candidate["cluster_a"]
    assert app not in candidate["cluster_b"]


# --- create_context_split_observation ---------------------------------------


def test_create_context_split_observation_persists_once(conn):
    old_ts = 0
    now = MIN_SUSTAINED_SPAN_MS + 10_000
    _cluster(conn, "work", MIN_CONTEXT_SIZE, edge_ts=old_ts)
    _cluster(conn, "personal", MIN_CONTEXT_SIZE, edge_ts=old_ts)

    observation_id = create_context_split_observation(conn, "test-profile", now_ms=now)
    assert observation_id is not None

    kind, resolved_at = conn.execute(
        "SELECT kind, resolved_at FROM observations WHERE id = ?", (observation_id,)
    ).fetchone()
    assert kind == CONTEXT_SPLIT_KIND
    assert resolved_at is None


def test_second_call_never_creates_another_even_if_still_qualifying(conn):
    """SPEC.md: "suggest once; if declined, don't re-suggest" -- read
    literally as at most one, ever, regardless of resolution state."""
    old_ts = 0
    now = MIN_SUSTAINED_SPAN_MS + 10_000
    _cluster(conn, "work", MIN_CONTEXT_SIZE, edge_ts=old_ts)
    _cluster(conn, "personal", MIN_CONTEXT_SIZE, edge_ts=old_ts)

    first = create_context_split_observation(conn, "test-profile", now_ms=now)
    assert first is not None

    second = create_context_split_observation(conn, "test-profile", now_ms=now + 1000)
    assert second is None

    count = conn.execute(
        "SELECT COUNT(*) FROM observations WHERE profile_id = ? AND kind = ?", ("test-profile", CONTEXT_SPLIT_KIND)
    ).fetchone()[0]
    assert count == 1


def test_no_observation_created_when_nothing_qualifies(conn):
    observation_id = create_context_split_observation(conn, "test-profile", now_ms=1000)
    assert observation_id is None


def test_context_split_defaults_to_push(conn):
    """SPEC.md §8's conservative default: context-split is the other of
    the two kinds that push by default, per its own "rare -- realistically
    fires once every week or two at most, so no fatigue risk from
    frequency alone" reasoning."""
    old_ts = 0
    now = MIN_SUSTAINED_SPAN_MS + 10_000
    _cluster(conn, "work", MIN_CONTEXT_SIZE, edge_ts=old_ts)
    _cluster(conn, "personal", MIN_CONTEXT_SIZE, edge_ts=old_ts)
    create_context_split_observation(conn, "test-profile", now_ms=now)

    [observation] = list_observations(conn, "test-profile")
    assert observation["channel"] == "push"
    assert observation["pushed_at"] == now


# --- bridge wiring ------------------------------------------------------------


def test_request_observations_and_resolve_for_context_split_through_handle_message(conn):
    old_ts = 0
    now = MIN_SUSTAINED_SPAN_MS + 10_000
    _cluster(conn, "work", MIN_CONTEXT_SIZE, edge_ts=old_ts)
    _cluster(conn, "personal", MIN_CONTEXT_SIZE, edge_ts=old_ts)
    create_context_split_observation(conn, "test-profile", now_ms=now)

    listing = bridge.handle_message(conn, "test-profile", {"type": "request_observations"})
    assert listing["type"] == "observation_list"
    context_split_entries = [o for o in listing["observations"] if o["kind"] == CONTEXT_SPLIT_KIND]
    assert len(context_split_entries) == 1
    assert "cluster_a" in context_split_entries[0]["payload"]

    observation_id = context_split_entries[0]["id"]
    ack = bridge.handle_message(
        conn, "test-profile", {"type": "resolve_observation", "observation_id": observation_id, "resolution": "declined"}
    )
    assert ack == {"type": "ack"}
