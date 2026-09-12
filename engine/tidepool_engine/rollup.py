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
        rows = conn.execute(
            """
            SELECT target_id, ts / ? AS day, SUM(COALESCE(duration_ms, 0)) AS focus_ms, COUNT(*) AS visit_count
            FROM events
            WHERE profile_id = ? AND ts < ?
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
