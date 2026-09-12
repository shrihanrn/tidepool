"""Port of engine/src/storage.rs's #[cfg(test)] module -- same three
cases, same assertions, against an in-memory SQLite database so tests
never touch the real platform data directory.
"""

import sqlite3

import pytest

from tidepool_engine.db import DAY_MS, MAX_TITLE_LENGTH, TargetInput, insert_event, migrate, now_ms, upsert_target
from tidepool_engine.rollup import run_rollup


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.isolation_level = None
    c.execute("PRAGMA foreign_keys = ON")
    migrate(c, "test-profile")
    yield c
    c.close()


def test_upsert_target_reuses_row_for_same_url(conn):
    target = TargetInput(kind="tab", title="Example", url_hash="hash-a", domain="example.com")

    id1 = upsert_target(conn, "test-profile", target)
    id2 = upsert_target(conn, "test-profile", target)
    assert id1 == id2

    count = conn.execute("SELECT COUNT(*) FROM targets").fetchone()[0]
    assert count == 1


def test_target_title_is_capped(conn):
    long_title = "A" * (MAX_TITLE_LENGTH + 50)
    target = TargetInput(kind="tab", title=long_title, url_hash="hash-long-title", domain="example.com")

    target_id = upsert_target(conn, "test-profile", target)

    stored_title = conn.execute("SELECT title FROM targets WHERE id = ?", (target_id,)).fetchone()[0]
    assert len(stored_title) == MAX_TITLE_LENGTH


def test_rollup_aggregates_old_events_and_deletes_raw_rows(conn):
    target_id = upsert_target(
        conn, "test-profile", TargetInput(kind="tab", title="Example", url_hash="hash-b", domain="example.com")
    )

    now = now_ms()
    old_ts = now - 40 * DAY_MS  # outside the 30-day window
    recent_ts = now - 1 * DAY_MS  # inside the window

    # Two old events on the same day bucket -> should collapse into one aggregate row.
    insert_event(conn, "test-profile", target_id, "focus", old_ts, 5_000)
    insert_event(conn, "test-profile", target_id, "focus", old_ts + 1_000, 2_000)
    # One recent event -> should survive untouched.
    insert_event(conn, "test-profile", target_id, "focus", recent_ts, 1_000)

    stats = run_rollup(conn, "test-profile", now)
    assert stats.day_buckets_touched == 1
    assert stats.events_deleted == 2

    remaining = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    assert remaining == 1, "the recent event should not be deleted"

    focus_ms, visit_count = conn.execute(
        "SELECT focus_ms, visit_count FROM event_daily_rollups WHERE target_id = ?", (target_id,)
    ).fetchone()
    assert focus_ms == 7_000
    assert visit_count == 2


def test_rollup_is_idempotent_on_repeated_calls(conn):
    target_id = upsert_target(
        conn, "test-profile", TargetInput(kind="app", title="Example App", app_bundle_id="com.example.app")
    )

    now = now_ms()
    old_ts = now - 40 * DAY_MS
    insert_event(conn, "test-profile", target_id, "focus", old_ts, 3_000)

    first = run_rollup(conn, "test-profile", now)
    assert first.events_deleted == 1

    # Nothing left to roll up -- a second call should be a no-op, not double-count.
    second = run_rollup(conn, "test-profile", now)
    assert second.events_deleted == 0
    assert second.day_buckets_touched == 0

    focus_ms, visit_count = conn.execute(
        "SELECT focus_ms, visit_count FROM event_daily_rollups WHERE target_id = ?", (target_id,)
    ).fetchone()
    assert focus_ms == 3_000
    assert visit_count == 1
