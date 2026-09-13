"""SPEC.md §4.2: keep raw `events` for 30 days, roll anything older into
daily aggregates per target_id (focus seconds, visit count), then delete
the raw rows. Safe to call repeatedly (e.g. hourly) -- rows already
rolled up are gone, so nothing double-counts.

Port of the original Rust engine/src/storage.rs::run_rollup.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from .db import DAY_MS, RETENTION_DAYS


@dataclass
class RollupStats:
    day_buckets_touched: int = 0
    events_deleted: int = 0


def run_rollup(conn: sqlite3.Connection, profile_id: str, now_ms: int) -> RollupStats:
    cutoff = now_ms - RETENTION_DAYS * DAY_MS
    stats = RollupStats()

    conn.execute("BEGIN")
    try:
        # kind = 'focus' matters here, not just as a filter of
        # convenience: db.visit_count() sums this table's visit_count
        # against a raw-events COUNT that's explicitly kind='focus'-only,
        # and every visit-count-based heuristic (REOPEN_COUNT_THRESHOLD,
        # HEAVILY_USED_VISIT_THRESHOLD, QUICK_LOOKUP_MAX_VISITS) assumes
        # that count means real focus visits. Without this filter, every
        # close/idle event -- which exists for essentially every tab --
        # silently inflated the rolled-up visit_count by 1 once a
        # target's history aged past the 30-day window, corrupting those
        # thresholds only for targets old enough to have been rolled up.
        # Found during a full review pass, not caught by existing tests
        # (which only ever inserted focus events).
        rows = conn.execute(
            """
            SELECT target_id, ts / ? AS day, SUM(COALESCE(duration_ms, 0)) AS focus_ms, COUNT(*) AS visit_count
            FROM events
            WHERE profile_id = ? AND ts < ? AND kind = 'focus'
            GROUP BY target_id, day
            """,
            (DAY_MS, profile_id, cutoff),
        ).fetchall()

        for target_id, day, focus_ms, visit_count in rows:
            conn.execute(
                """
                INSERT INTO event_daily_rollups (profile_id, target_id, day, focus_ms, visit_count)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(profile_id, target_id, day)
                DO UPDATE SET
                    focus_ms = focus_ms + excluded.focus_ms,
                    visit_count = visit_count + excluded.visit_count
                """,
                (profile_id, target_id, day, focus_ms, visit_count),
            )
            stats.day_buckets_touched += 1

        # Deliberately not kind-filtered, unlike the SELECT above: old
        # close/idle events have no aggregate destination of their own
        # (there's no "close count" rollup) and carry no value once
        # they're past retention, so all kinds get deleted here even
        # though only 'focus' ones were rolled up first.
        cursor = conn.execute(
            "DELETE FROM events WHERE profile_id = ? AND ts < ?",
            (profile_id, cutoff),
        )
        stats.events_deleted = cursor.rowcount

        conn.commit()
    except Exception:
        conn.rollback()
        raise

    return stats
