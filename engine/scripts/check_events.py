"""Quick manual check: what raw events has the engine actually recorded?

check_db.py shows the current state of each target (one row per tab/app/
file). This shows the event history behind that -- every individual
focus/idle/close, with its real duration -- which is what you actually
want while tuning app_sensor.rs's POLL_INTERVAL/MIN_FOCUS_DURATION_MS/
IDLE_THRESHOLD_MS or background.js's MIN_FOCUS_DURATION_MS: you need to
see the actual measured durations, not just the latest state.

Run from inside engine/ with its venv active:
    python scripts/check_events.py                  # last 20 events, any kind
    python scripts/check_events.py 50                # last 50 events
    python scripts/check_events.py 50 app            # last 50, target kind 'app' only
    python scripts/check_events.py 50 tab            # ...or 'tab' / 'file'

Reuses tidepool_engine.db.data_dir() for the platform-specific path, same
as check_db.py, so this always checks the same file the engine actually
writes to.
"""

import sqlite3
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tidepool_engine import db  # noqa: E402


def format_ts(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000).strftime("%H:%M:%S")


def format_duration(duration_ms: int | None) -> str:
    if duration_ms is None:
        return "-"
    return f"{duration_ms / 1000:.1f}s"


def main() -> None:
    limit = int(sys.argv[1]) if len(sys.argv) > 1 else 20
    target_kind_filter = sys.argv[2] if len(sys.argv) > 2 else None

    data_dir = db.data_dir()
    if not data_dir.exists():
        print(f"No Tidepool data directory yet at {data_dir}")
        print("This means the engine has never been run on this machine. Start it first.")
        return

    dbs = sorted(data_dir.glob("*.sqlite3"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not dbs:
        print(f"Data directory exists ({data_dir}) but no .sqlite3 file in it yet.")
        print("This means the engine hasn't started successfully -- check its terminal output.")
        return

    db_path = dbs[0]
    print(f"Using database: {db_path}\n")

    conn = sqlite3.connect(str(db_path))

    query = """
        SELECT e.kind, e.ts, e.duration_ms, t.kind, t.title,
               COALESCE(t.domain, t.app_bundle_id, t.file_path_hash) AS identity
        FROM events e
        JOIN targets t ON e.target_id = t.id
    """
    params: list = []
    if target_kind_filter:
        query += " WHERE t.kind = ?"
        params.append(target_kind_filter)
    query += " ORDER BY e.id DESC LIMIT ?"
    params.append(limit)

    rows = conn.execute(query, params).fetchall()

    if not rows:
        print("No events match. Either nothing has been captured yet, or the filter excluded everything.")
        return

    print(f"{'time':<9} {'event':<6} {'dur':<7} {'kind':<5} {'identity':<45} title")
    print("-" * 110)
    for event_kind, ts, duration_ms, target_kind, title, identity in rows:
        identity = (identity or "")[:45]
        print(
            f"{format_ts(ts):<9} {event_kind:<6} {format_duration(duration_ms):<7} "
            f"{target_kind:<5} {identity:<45} {title}"
        )

    print(f"\n{len(rows)} most recent event(s) shown, newest first.")


if __name__ == "__main__":
    main()
