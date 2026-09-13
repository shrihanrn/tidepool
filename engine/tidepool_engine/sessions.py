"""SPEC.md §10: session capture and restore.

A session = a dense, bounded cluster of focus activity, auto-detected
by a gap in activity -- the user never presses "save." SPEC.md is
explicit that logging this matters more than shipping restore first:
"this data cannot be backfilled -- if it's not logged from day one, a
year from now there's no way to reconstruct it." So detection and
persistence (`record_session_activity`, wired into `bridge.py`'s
`handle_event` on every real `focus` event) is the priority here,
ahead of `request_sessions`/`request_session_restore`, which are just
read-only consumers of whatever's already been captured.

**Not captured yet, so restore plans are honestly incomplete.** File
targets (§10.1) and window bounds (§10.2) both need accessibility-API
work in the app-side sensors that doesn't exist yet -- neither
Windows's `app_sensor.rs` nor a macOS equivalent currently detects
which document is open in an app, or window placement. A restore plan
today can only ever contain tab/app targets, with `files`/
`window_bounds` always empty -- same "report what's real, never fake
it" principle as `rundown.py`'s `resource_cost`.

**Naming reuses `clustering.suggest_cluster_name`.** SPEC.md says
session naming should use "the same Tier 3 LLM call used for group
naming" -- group naming already substitutes a local heuristic for that
call because the JS-only Prompt API is unreachable from this Python
process. Same substitute, same justification, not a separate decision.
"""

from __future__ import annotations

import sqlite3
import uuid
from typing import Any, Optional

from . import clustering

# A gap this long since the last real focus event ends the current
# session -- the next focus event starts a fresh one instead of
# continuing it. Starting guess, same spirit as SWITCH_WINDOW_MS: picked
# to be simple and testable, not tuned against real usage yet.
SESSION_GAP_MS = 30 * 60 * 1000  # 30 minutes


def _open_session(conn: sqlite3.Connection, profile_id: str) -> Optional[sqlite3.Row]:
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT * FROM sessions WHERE profile_id = ? AND ended_at IS NULL ORDER BY started_at DESC LIMIT 1",
        (profile_id,),
    ).fetchone()
    conn.row_factory = None
    return row


def _close_session(conn: sqlite3.Connection, profile_id: str, session_id: str, ended_at: int) -> None:
    members = conn.execute(
        """
        SELECT t.title, t.domain FROM session_members sm
        JOIN targets t ON t.id = sm.target_id
        WHERE sm.session_id = ?
        """,
        (session_id,),
    ).fetchall()
    label = clustering.suggest_cluster_name([m[0] for m in members], [m[1] for m in members]) if members else None
    conn.execute(
        "UPDATE sessions SET ended_at = ?, label = ? WHERE profile_id = ? AND id = ?",
        (ended_at, label, profile_id, session_id),
    )
    conn.commit()


def _add_member(conn: sqlite3.Connection, session_id: str, target_id: str, duration_ms: int) -> None:
    conn.execute(
        """
        INSERT INTO session_members (session_id, target_id, focus_ms) VALUES (?, ?, ?)
        ON CONFLICT(session_id, target_id) DO UPDATE SET focus_ms = focus_ms + excluded.focus_ms
        """,
        (session_id, target_id, duration_ms),
    )
    conn.commit()


def record_session_activity(
    conn: sqlite3.Connection, profile_id: str, target_id: str, ts: int, duration_ms: Optional[int]
) -> str:
    """Called on every real `focus` event. Returns the session_id the
    event was folded into: continues the currently open session if the
    gap since its last activity is within SESSION_GAP_MS, otherwise
    closes that session out (naming it from its actual members) and
    starts a fresh one.
    """
    duration_ms = duration_ms or 0
    open_session = _open_session(conn, profile_id)

    if open_session is not None and (ts - open_session["last_activity_at"]) <= SESSION_GAP_MS:
        session_id = open_session["id"]
        # Only ever moves forward -- same guard as
        # db.touch_group_last_focused, so a delayed/out-of-order event
        # can't rewind a session's recency.
        if ts > open_session["last_activity_at"]:
            conn.execute(
                "UPDATE sessions SET last_activity_at = ? WHERE profile_id = ? AND id = ?",
                (ts, profile_id, session_id),
            )
            conn.commit()
    else:
        if open_session is not None:
            _close_session(conn, profile_id, open_session["id"], open_session["last_activity_at"])
        session_id = str(uuid.uuid4())
        conn.execute(
            "INSERT INTO sessions (id, profile_id, started_at, ended_at, label, window_id, last_activity_at) "
            "VALUES (?, ?, ?, NULL, NULL, NULL, ?)",
            (session_id, profile_id, ts, ts),
        )
        conn.commit()

    _add_member(conn, session_id, target_id, duration_ms)
    return session_id


def list_sessions(conn: sqlite3.Connection, profile_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, started_at, ended_at, label FROM sessions WHERE profile_id = ? ORDER BY started_at DESC",
        (profile_id,),
    ).fetchall()

    sessions = []
    for session_id, started_at, ended_at, label in rows:
        member_count = conn.execute(
            "SELECT COUNT(*) FROM session_members WHERE session_id = ?", (session_id,)
        ).fetchone()[0]
        sessions.append(
            {
                "id": session_id,
                "started_at": started_at,
                "ended_at": ended_at,
                "label": label,
                "member_count": member_count,
            }
        )
    return sessions


def build_session_restore_plan(conn: sqlite3.Connection, profile_id: str, session_id: str) -> dict[str, Any]:
    rows = conn.execute(
        """
        SELECT t.id, t.kind, t.title, t.domain, t.app_bundle_id
        FROM session_members sm
        JOIN targets t ON t.id = sm.target_id
        WHERE sm.session_id = ? AND t.profile_id = ?
        """,
        (session_id, profile_id),
    ).fetchall()

    tabs = [{"target_id": r[0], "title": r[2], "domain": r[3]} for r in rows if r[1] == "tab"]
    apps = [{"target_id": r[0], "title": r[2], "app_bundle_id": r[4]} for r in rows if r[1] == "app"]

    return {
        "type": "session_restore_plan",
        "tabs": tabs,
        "apps": apps,
        # Always empty -- see module docstring. Reported explicitly
        # rather than omitted, matching organize_plan's shape-stability
        # precedent (a consumer can rely on the key always being there).
        "files": [],
        "window_bounds": [],
    }
