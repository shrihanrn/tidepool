"""Tests for SPEC.md §8's separate rundown guardrail: the dead-group/
dead-tab digest, batched to at most once a week.
"""

import sqlite3

import pytest

from tidepool_engine import bridge
from tidepool_engine.db import (
    DAY_MS,
    GroupInput,
    TargetInput,
    create_group,
    get_notification_setting,
    migrate,
    set_target_group,
    touch_group_last_focused,
    upsert_target,
)
from tidepool_engine.graph import reinforce_edge
from tidepool_engine.maintenance import GROUP_DEAD_MIN_DAYS
from tidepool_engine.observations import (
    DEAD_WEIGHT_DIGEST_KIND,
    DEAD_WEIGHT_DIGEST_MIN_INTERVAL_MS,
    create_dead_weight_digest_observation,
    find_dead_weight_digest_candidate,
    list_observations,
)


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.isolation_level = None
    c.execute("PRAGMA foreign_keys = ON")
    migrate(c, "test-profile")
    yield c


def _make_dead_group(conn, now_ms: int) -> str:
    group_id = create_group(conn, "test-profile", GroupInput(name="Old Project"))
    touch_group_last_focused(conn, "test-profile", group_id, ts=now_ms - int(GROUP_DEAD_MIN_DAYS * DAY_MS) - 10_000)
    return group_id


def test_no_digest_when_nothing_is_dead(conn):
    assert find_dead_weight_digest_candidate(conn, "test-profile", now_ms=1000) is None
    assert create_dead_weight_digest_observation(conn, "test-profile", now_ms=1000) is None
    assert list_observations(conn, "test-profile") == []


def test_digest_created_when_a_dead_group_exists(conn):
    now = 100_000_000
    dead_group = _make_dead_group(conn, now)

    observation_id = create_dead_weight_digest_observation(conn, "test-profile", now_ms=now)
    assert observation_id is not None

    [observation] = list_observations(conn, "test-profile")
    assert observation["kind"] == DEAD_WEIGHT_DIGEST_KIND
    assert observation["payload"]["dead_group_ids"] == [dead_group]
    assert "1 dead groups" in observation["payload"]["explanation"]


def test_second_call_within_a_week_does_not_create_another(conn):
    now = 100_000_000
    _make_dead_group(conn, now)
    first = create_dead_weight_digest_observation(conn, "test-profile", now_ms=now)
    assert first is not None

    later_same_week = now + DAY_MS
    second = create_dead_weight_digest_observation(conn, "test-profile", now_ms=later_same_week)
    assert second is None
    assert len(list_observations(conn, "test-profile", include_resolved=True)) == 1


def test_a_new_digest_is_allowed_after_a_week(conn):
    now = 100_000_000
    _make_dead_group(conn, now)
    first = create_dead_weight_digest_observation(conn, "test-profile", now_ms=now)
    assert first is not None

    a_week_later = now + DEAD_WEIGHT_DIGEST_MIN_INTERVAL_MS
    # Still dead (the group's last_focused_at hasn't changed), and the
    # weekly gate has now cleared.
    second = create_dead_weight_digest_observation(conn, "test-profile", now_ms=a_week_later)
    assert second is not None
    assert second != first
    assert len(list_observations(conn, "test-profile", include_resolved=True)) == 2


def test_digest_counts_dead_tabs_and_quick_lookup_alongside_dead_groups(conn):
    now = 100_000_000
    dead_group = _make_dead_group(conn, now)

    # A well-homed but stale tab, per the same setup pattern used
    # throughout test_maintenance.py/test_rundown.py.
    home_group = create_group(conn, "test-profile", GroupInput(name="Work"))
    a = upsert_target(conn, "test-profile", TargetInput(kind="tab", title="A", url_hash="hash-a"))
    b = upsert_target(conn, "test-profile", TargetInput(kind="tab", title="B", url_hash="hash-b"))
    set_target_group(conn, "test-profile", a, home_group, manually_grouped=False)
    set_target_group(conn, "test-profile", b, home_group, manually_grouped=False)
    reinforce_edge(conn, "test-profile", a, b, ts=now, weight_delta=20.0)
    conn.execute("UPDATE targets SET last_seen = ? WHERE id = ?", (now - int(GROUP_DEAD_MIN_DAYS * DAY_MS) - 10_000, a))

    observation_id = create_dead_weight_digest_observation(conn, "test-profile", now_ms=now)
    assert observation_id is not None

    [observation] = list_observations(conn, "test-profile")
    assert observation["payload"]["dead_group_ids"] == [dead_group]
    assert a in observation["payload"]["dead_tab_ids"]


def test_digest_defaults_to_queue_not_push(conn):
    """Not one of the two SPEC.md-named launch-default push kinds --
    must default to queue-only like everything else not explicitly
    named, same as a hypothetical unrecognized future kind would."""
    now = 100_000_000
    _make_dead_group(conn, now)

    create_dead_weight_digest_observation(conn, "test-profile", now_ms=now)

    [observation] = list_observations(conn, "test-profile")
    assert observation["channel"] == "queue"
    assert observation["pushed_at"] is None
    assert get_notification_setting(conn, "test-profile", DEAD_WEIGHT_DIGEST_KIND) is None


def test_bridge_request_observations_includes_the_digest(conn):
    now = 100_000_000
    _make_dead_group(conn, now)
    create_dead_weight_digest_observation(conn, "test-profile", now_ms=now)

    listing = bridge.handle_message(conn, "test-profile", {"type": "request_observations"})
    assert any(o["kind"] == DEAD_WEIGHT_DIGEST_KIND for o in listing["observations"])
