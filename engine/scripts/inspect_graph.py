"""Manual check: do the co-occurrence graph and decay/reinforcement
scores (SPEC.md §5.2, §5.3) look sane against whatever's actually in the
local database right now?

Run from inside engine/ with its venv active:
    python scripts/inspect_graph.py

Unlike check_db.py (which just confirms events are landing at all), this
looks at the *derived* layer built on top of them -- useful whenever
graph.py/scoring.py change, or just to sanity-check real behavioral data
looks like what you'd expect before building more on top of it.
"""

import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tidepool_engine import db, scoring  # noqa: E402


def main() -> None:
    data_dir = db.data_dir()
    dbs = sorted(data_dir.glob("*.sqlite3"), key=lambda p: p.stat().st_mtime, reverse=True) if data_dir.exists() else []
    if not dbs:
        print(f"No database found at {data_dir}. Nothing to inspect yet.")
        return

    db_path = dbs[0]
    conn = sqlite3.connect(str(db_path))
    now = db.now_ms()
    profile_id = db.default_profile_id()

    print(f"Using database: {db_path}")
    print(f"Profile: {profile_id}\n")

    targets = conn.execute(
        "SELECT id, domain, app_bundle_id, title FROM targets WHERE profile_id = ? ORDER BY last_seen DESC LIMIT 15",
        (profile_id,),
    ).fetchall()

    if not targets:
        print("No targets yet -- nothing to score.")
        return

    print("=== Target scores (SPEC.md §5.3) ===")
    print(f"{'label':<35} {'score':>10}  explanation")
    print("-" * 75)
    scored = []
    for target_id, domain, app_bundle_id, title in targets:
        label = domain or app_bundle_id or title
        score = scoring.target_score(conn, profile_id, target_id, now)
        explanation = scoring.explain_last_focus(conn, profile_id, target_id, now)
        scored.append((score, label, target_id))
        print(f"{(label or '')[:35]:<35} {score:>10.3f}  {explanation}")

    print("\n=== Edges (SPEC.md §5.2), strongest first ===")
    edges = conn.execute(
        "SELECT a_id, b_id, weight, last_reinforced FROM edges WHERE profile_id = ? ORDER BY weight DESC LIMIT 15",
        (profile_id,),
    ).fetchall()

    if not edges:
        print("No edges yet -- either no two targets have been switched between")
        print("within SWITCH_WINDOW_MS of each other, or only one target has ever been focused.")
        return

    id_to_label = {}
    for target_id, domain, app_bundle_id, title in conn.execute(
        "SELECT id, domain, app_bundle_id, title FROM targets WHERE profile_id = ?", (profile_id,)
    ).fetchall():
        id_to_label[target_id] = domain or app_bundle_id or title

    print(f"{'target A':<30} {'target B':<30} {'raw weight':>10}  decayed")
    print("-" * 85)
    for a_id, b_id, weight, last_reinforced in edges:
        decayed = weight * scoring.decay_factor(now - last_reinforced)
        label_a = (id_to_label.get(a_id, a_id))[:30]
        label_b = (id_to_label.get(b_id, b_id))[:30]
        print(f"{label_a:<30} {label_b:<30} {weight:>10.3f}  {decayed:.3f}")


if __name__ == "__main__":
    main()
