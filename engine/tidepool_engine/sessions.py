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

from . import clustering, db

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
        "SELECT id, started_at, ended_at, label, window_id FROM sessions WHERE profile_id = ? ORDER BY started_at DESC",
        (profile_id,),
    ).fetchall()

    sessions = []
    for session_id, started_at, ended_at, label, window_id in rows:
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
                "window_id": window_id,
            }
        )
    return sessions


# Valid `action` values for a queued session command -- the overlay's
# two buttons, restore the cluster or tear it down for good.
VALID_SESSION_COMMAND_ACTIONS = {"restore", "delete"}


def queue_session_command(conn: sqlite3.Connection, profile_id: str, session_id: str, action: str) -> str:
    """Called from the Tauri overlay (via bridge.py) when the user clicks
    restore or delete on a session cluster. Just persists intent --
    nothing here touches a browser tab or an OS process; only
    extension/background.js's poll loop can do that part.
    """
    if action not in VALID_SESSION_COMMAND_ACTIONS:
        raise ValueError(f"unknown session command action: {action!r}")
    command_id = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO session_commands (id, profile_id, session_id, action, created_at, consumed_at) "
        "VALUES (?, ?, ?, ?, ?, NULL)",
        (command_id, profile_id, session_id, action, db.now_ms()),
    )
    conn.commit()
    return command_id


def poll_session_commands(conn: sqlite3.Connection, profile_id: str) -> list[dict[str, Any]]:
    """Called from extension/background.js on an interval. Returns every
    not-yet-consumed command and marks them consumed in the same call --
    at-most-once delivery, same spirit as observations.py's `pushed_at`
    (a decision recorded the moment it's handed out, not a delivery
    receipt waited on afterward, since there's no round trip for that).
    """
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT id, session_id, action, created_at FROM session_commands "
        "WHERE profile_id = ? AND consumed_at IS NULL ORDER BY created_at ASC",
        (profile_id,),
    ).fetchall()
    conn.row_factory = None

    if rows:
        now = db.now_ms()
        conn.executemany(
            "UPDATE session_commands SET consumed_at = ? WHERE id = ?",
            [(now, r["id"]) for r in rows],
        )
        conn.commit()

    return [
        {"id": r["id"], "session_id": r["session_id"], "action": r["action"], "created_at": r["created_at"]}
        for r in rows
    ]


def get_session_window(conn: sqlite3.Connection, profile_id: str, session_id: str) -> Optional[str]:
    """A lookup deliberately kept separate from `build_session_restore_plan`,
    even though that function already returns the same `window_id` field.
    A client asking "what window is this session in, so I can close it"
    (the `delete` half of a session command, once a local/in-memory map
    has been lost to a service-worker restart) must never come back as a
    `session_restore_plan` response -- that's the one message shape
    `extension/background.js` treats as "please open this session's
    tabs," which would re-open a session the user is actively trying to
    close. A distinct response type keeps the two intents from colliding.
    """
    row = conn.execute(
        "SELECT window_id FROM sessions WHERE id = ? AND profile_id = ?", (session_id, profile_id)
    ).fetchone()
    return row[0] if row else None


def record_session_window(conn: sqlite3.Connection, profile_id: str, session_id: str, window_id: str) -> None:
    """Called from extension/background.js right after it opens a
    session's tabs into a new Chrome window, so a later `delete` command
    (possibly polled by a different extension instance/after a restart)
    can close that exact window instead of needing to remember it
    locally. Finally gives the `sessions.window_id` column -- present in
    the schema since early on, never populated -- a real writer.
    """
    conn.execute(
        "UPDATE sessions SET window_id = ? WHERE profile_id = ? AND id = ?",
        (window_id, profile_id, session_id),
    )
    conn.commit()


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

    label_row = conn.execute(
        "SELECT label, window_id FROM sessions WHERE id = ? AND profile_id = ?", (session_id, profile_id)
    ).fetchone()

    return {
        "type": "session_restore_plan",
        "session_id": session_id,
        "label": label_row[0] if label_row else None,
        # The Chrome window a prior restore already opened for this
        # session, if any -- lets the overlay/extension avoid opening a
        # second duplicate cluster window on a repeat restore click, and
        # lets a delete command find the right window to close even from
        # a fresh extension instance. NULL until a real restore happens.
        "window_id": label_row[1] if label_row else None,
        "tabs": tabs,
        "apps": apps,
        # Always empty -- see module docstring. Reported explicitly
        # rather than omitted, matching organize_plan's shape-stability
        # precedent (a consumer can rely on the key always being there).
        "files": [],
        "window_bounds": [],
    }
