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
from tidepool_engine.ordering import compute_group_order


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
