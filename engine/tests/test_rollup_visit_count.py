"""Regression test for a bug found during a full review pass: rollup.py's
aggregation query had no `kind` filter, so close/idle events (which exist
for essentially every real tab) silently inflated the rolled-up
visit_count once a target's history aged past the 30-day retention
window -- corrupting every visit-count-based heuristic
(REOPEN_COUNT_THRESHOLD, HEAVILY_USED_VISIT_THRESHOLD,
QUICK_LOOKUP_MAX_VISITS) for targets old enough to have been rolled up.
Not part of test_db.py's ported-from-Rust set (see that file's docstring)
-- this is a new test for a bug this Python port introduced on its own.
"""

import sqlite3

import pytest

from tidepool_engine.db import DAY_MS, TargetInput, insert_event, migrate, upsert_target, visit_count
from tidepool_engine.rollup import run_rollup


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.isolation_level = None
    c.execute("PRAGMA foreign_keys = ON")
    migrate(c, "test-profile")
    yield c


def test_rollup_does_not_count_close_or_idle_events_as_visits(conn):
    target_id = upsert_target(
        conn, "test-profile", TargetInput(kind="tab", title="Example", url_hash="hash-a", domain="example.com")
    )
    old_ts = 0
    insert_event(conn, "test-profile", target_id, "focus", old_ts, 5_000)
    insert_event(conn, "test-profile", target_id, "close", old_ts + 100, None)
    insert_event(conn, "test-profile", target_id, "idle", old_ts + 200, None)

    now = 40 * DAY_MS  # well past the 30-day retention window
    run_rollup(conn, "test-profile", now)

    rolled_up_visit_count = conn.execute(
        "SELECT visit_count FROM event_daily_rollups WHERE target_id = ?", (target_id,)
    ).fetchone()[0]
    assert rolled_up_visit_count == 1, "only the one real focus event should count as a visit"
    assert visit_count(conn, "test-profile", target_id) == 1


def test_rollup_still_aggregates_multiple_real_focus_visits_correctly(conn):
    target_id = upsert_target(
        conn, "test-profile", TargetInput(kind="tab", title="Example", url_hash="hash-a", domain="example.com")
    )
    old_ts = 0
    insert_event(conn, "test-profile", target_id, "focus", old_ts, 5_000)
    insert_event(conn, "test-profile", target_id, "close", old_ts + 100, None)
    insert_event(conn, "test-profile", target_id, "focus", old_ts + 200, 3_000)
    insert_event(conn, "test-profile", target_id, "idle", old_ts + 300, None)

    now = 40 * DAY_MS
    run_rollup(conn, "test-profile", now)

    focus_ms, rolled_up_visit_count = conn.execute(
        "SELECT focus_ms, visit_count FROM event_daily_rollups WHERE target_id = ?", (target_id,)
    ).fetchone()
    assert rolled_up_visit_count == 2
    assert focus_ms == 8_000


def test_rollup_still_deletes_old_close_and_idle_events(conn):
    """The DELETE is deliberately not kind-filtered -- old close/idle
    events have no rollup destination of their own and carry no value
    past retention, so they still get cleaned up even though they were
    never counted as visits above."""
    target_id = upsert_target(
        conn, "test-profile", TargetInput(kind="tab", title="Example", url_hash="hash-a", domain="example.com")
    )
    old_ts = 0
    insert_event(conn, "test-profile", target_id, "focus", old_ts, 5_000)
    insert_event(conn, "test-profile", target_id, "close", old_ts + 100, None)

    now = 40 * DAY_MS
    run_rollup(conn, "test-profile", now)

    remaining = conn.execute("SELECT COUNT(*) FROM events WHERE target_id = ?", (target_id,)).fetchone()[0]
    assert remaining == 0
