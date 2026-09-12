"""Quick manual check: is real data landing in the local database?

Run from inside engine/ with its venv active:
    python scripts/check_db.py

Reuses tidepool_engine.db.data_dir() for the platform-specific path
instead of reimplementing it -- that function is what the engine itself
uses, so this checks the same place the engine actually writes to,
on macOS or Windows, without hand-rolling path logic that could
disagree with it.
"""

import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tidepool_engine import db  # noqa: E402


def main() -> None:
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
    rows = conn.execute(
        "SELECT kind, domain, title, last_seen FROM targets ORDER BY last_seen DESC LIMIT 10"
    ).fetchall()

    if not rows:
        print("Database exists but has no targets yet.")
        print("This usually means: the engine is running, but no event has reached it yet.")
        print("Switch a few tabs in Chrome (each focused for at least ~1 second), then run this again.")
        return

    print(f"{'kind':<6} {'domain':<30} title")
    print("-" * 70)
    for kind, domain, title, _last_seen in rows:
        print(f"{kind:<6} {(domain or ''):<30} {title}")

    print(f"\n{len(rows)} most recent target(s) shown. If these are real tab titles/domains")
    print("from your own browsing, the full pipeline is working end to end.")


if __name__ == "__main__":
    main()
