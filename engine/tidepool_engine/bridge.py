"""Bridge 2: the engine's local socket server (MIGRATION-python-engine.md
§2.3, §3). Both the Tauri GUI app and every `native_host.rs` instance
connect to this as independent peer clients -- neither is a child process
of the engine or of each other, which is why this is a socket rather than
stdio (stdio only connects a process to its direct parent).

Transport: a plain TCP socket on 127.0.0.1, not a Unix domain socket /
Windows named pipe. §2.3's original text chose the latter and explicitly
left the exact Windows implementation as OPEN; this revises that choice
before the Windows side was ever built, once it became clear the whole
Windows-specific code path is unnecessary -- a loopback TCP socket is
identical code on every OS, needs no `#[cfg(unix)]`/`#[cfg(windows)]`
split in native_host.rs, and has the same effective exposure as a Unix
socket for this use case (both are reachable only from this machine;
Tidepool's whole threat model is already "local, single-user machine").

Framing: newline-delimited JSON. One JSON object per line. This is a
transport we fully control on both ends (unlike bridge 1, which has to
match Chrome's own native-messaging wire format), so plain newline
delimiting is sufficient -- no length-prefixing needed here.

Ownership rule (§2.1): this process is the *only* thing that opens the
SQLite file. Every event either Rust process observes -- browser tabs via
native_host.rs, or application/dock state via the GUI app -- arrives here
as a message and gets persisted here, never by the Rust side directly.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from typing import Any, Optional

from . import (
    clustering,
    db,
    embeddings,
    graph,
    hashing,
    ledger,
    maintenance,
    observations,
    organize,
    resource_cost,
    rules,
    rundown,
    scoring,
    sessions,
)

# Arbitrary, fixed, chosen once -- native_host.rs has this same number
# hardcoded independently, since the two sides have no shared code to
# read it from. If this ever needs to change, change it in both places.
HOST = "127.0.0.1"
PORT = 47823


def _resolve_target(target: dict[str, Any]) -> tuple[db.TargetInput, Optional[str]]:
    """Mirrors native_host.rs's resolve_target: builds the identity
    fields for upsert_target, hashing url/file_path per SPEC.md §4.1
    rather than storing them raw. Returns (input, error_message).
    """
    kind = target.get("kind")
    title = target.get("title", "")
    pinned = bool(target.get("pinned", False))

    if kind == "tab":
        url = target.get("url")
        if not url:
            return None, "tab target missing url"
        return (
            db.TargetInput(
                kind="tab",
                title=title,
                pinned=pinned,
                url_hash=hashing.sha256_hex(hashing.normalize_url(url)),
                domain=hashing.url_domain(url),
            ),
            None,
        )
    if kind == "app":
        app_bundle_id = target.get("app_bundle_id")
        if not app_bundle_id:
            return None, "app target missing app_bundle_id"
        return db.TargetInput(kind="app", title=title, pinned=pinned, app_bundle_id=app_bundle_id), None
    if kind == "file":
        file_path = target.get("file_path")
        if not file_path:
            return None, "file target missing file_path"
        return (
            db.TargetInput(kind="file", title=title, pinned=pinned, file_path_hash=hashing.sha256_hex(file_path)),
            None,
        )
    return None, f"unknown target kind: {kind}"


def handle_event(conn: sqlite3.Connection, profile_id: str, message: dict[str, Any]) -> dict[str, Any]:
    """Mirrors native_host.rs's handle_event. Prefers an explicit
    target_id (a `close` referencing a target a prior `focus` already
    created) over resolving a full `target` descriptor (a `focus`, which
    may be creating that target for the first time). Exactly one should
    be present per SPEC.md §7 / the bridge-2 protocol in the migration
    doc §3.
    """
    kind = message.get("kind")
    ts = message.get("ts")
    duration_ms = message.get("duration_ms")
    target_id = message.get("target_id")
    target = message.get("target")

    if kind is None or ts is None:
        return {"type": "error", "message": "event needs kind and ts"}

    if target_id:
        resolved_target_id = target_id
    elif target:
        target_input, err = _resolve_target(target)
        if err:
            return {"type": "error", "message": err}
        resolved_target_id = db.upsert_target(conn, profile_id, target_input)

        # SPEC.md §5.1 Tier 2 v1 scope: real embeddings-based content
        # analysis. Only ever attached to a fresh `target` descriptor (a
        # `close`, which references target_id alone, never carries page
        # text) and only for tabs -- apps/files have no page text.
        # Cheap and synchronous (hash + stage) -- see embeddings.py's
        # module doc comment for why the actual model call happens
        # elsewhere, off the event loop thread.
        page_text = target.get("page_text")
        if target.get("kind") == "tab" and page_text:
            embeddings.queue_pending_text(conn, profile_id, resolved_target_id, page_text)
    else:
        return {"type": "error", "message": "event needs either target or target_id"}

    try:
        event_id = db.insert_event(conn, profile_id, resolved_target_id, kind, ts, duration_ms)
    except sqlite3.Error as e:
        return {"type": "error", "message": str(e)}

    if kind == "focus":
        # SPEC.md §5.2: the co-occurrence graph is built from real
        # focus transitions as they happen, not recomputed in batch.
        # close/idle events don't represent "switching to" anything, so
        # they never create or reinforce an edge.
        reinforcement = scoring.reinforcement_increment(duration_ms or 0)
        graph.record_transition(conn, profile_id, resolved_target_id, ts, event_id, reinforcement)

        # SPEC.md §5.6: group ordering reads last_focused_at to rank
        # groups by recency. Only relevant if this target is currently
        # homed in a group -- an ungrouped target's focus doesn't affect
        # ordering.
        group_row = conn.execute(
            "SELECT group_id FROM targets WHERE profile_id = ? AND id = ?", (profile_id, resolved_target_id)
        ).fetchone()
        if group_row and group_row[0]:
            db.touch_group_last_focused(conn, profile_id, group_row[0], ts)

        # SPEC.md §10: "log at session-level granularity from the first
        # commit... this data cannot be backfilled." Every real focus
        # event folds into the current session or starts a new one.
        sessions.record_session_activity(conn, profile_id, resolved_target_id, ts, duration_ms)

    return {"type": "ack", "target_id": resolved_target_id}


def handle_sync_groups(conn: sqlite3.Connection, profile_id: str, message: dict[str, Any]) -> dict[str, Any]:
    """Tier 0 bootstrap (SPEC.md §5.1): persists Chrome's *existing* tab
    groups the moment the extension connects -- name, color, order, and
    membership -- with zero behavioral history required, since the user
    already expressed these preferences by making the groups themselves.
    Never overridden by anything downstream (manually_positioned/
    manually_colored/manually_grouped are all set here).

    Malformed individual group/tab entries are skipped rather than
    failing the whole sync -- one bad entry from a Chrome API edge case
    shouldn't lose everything else the user already organized.
    """
    incoming_groups = message.get("groups")
    if not isinstance(incoming_groups, list):
        return {"type": "error", "message": "sync_groups needs a groups list"}

    groups_synced = 0
    tabs_synced = 0

    for incoming in incoming_groups:
        if not isinstance(incoming, dict):
            continue
        name = incoming.get("name", "")
        color = incoming.get("color")
        position = incoming.get("position", 0)
        tabs = incoming.get("tabs", [])
        if not isinstance(tabs, list):
            tabs = []

        group_id = db.find_user_group_by_name(conn, profile_id, name)
        if group_id is None:
            group_id = db.create_group(
                conn,
                profile_id,
                db.GroupInput(
                    name=name,
                    color=color,
                    position=position,
                    manually_positioned=True,
                    manually_colored=True,
                    source="user",
                ),
            )
        else:
            db.update_group_position(conn, profile_id, group_id, position, manually_positioned=True)
            if color:
                db.update_group_color(conn, profile_id, group_id, color, manually_colored=True)
        groups_synced += 1

        for tab in tabs:
            if not isinstance(tab, dict):
                continue
            target_input, err = _resolve_target(tab)
            if err:
                continue
            target_id = db.upsert_target(conn, profile_id, target_input)
            db.set_target_group(conn, profile_id, target_id, group_id, manually_grouped=True)
            tabs_synced += 1

    return {"type": "ack", "groups_synced": groups_synced, "tabs_synced": tabs_synced}


# Message types that exist in the protocol (migration doc §3) but whose
# underlying engine logic hasn't been built yet -- this migration ports
# what already existed (schema, rollup, event capture), it doesn't
# invent the engine logic that was never there in either language. Each
# responds honestly rather than silently no-opping.
# request_organize/request_rundown/request_sessions/
# request_session_restore used to be here too; all four are wired now,
# alongside request_observations/resolve_observation (§8.2),
# request_ledger/delete_ledger_entry (§8.4), and
# set_notification_setting/set_notification_rate_limit (§8's push
# guardrails) -- all new message names not in the migration doc's
# original literal list -- message shapes are explicitly marked OPEN
# there, refine during implementation).
_NOT_YET_IMPLEMENTED = {
    "set_preference": "preferences not implemented yet",
}


def handle_message(conn: sqlite3.Connection, profile_id: str, message: dict[str, Any]) -> dict[str, Any]:
    msg_type = message.get("type")

    if msg_type == "event":
        return handle_event(conn, profile_id, message)

    if msg_type == "sync_groups":
        return handle_sync_groups(conn, profile_id, message)

    if msg_type == "correction":
        return rules.record_correction(conn, profile_id, message)

    if msg_type == "resource_sample":
        return resource_cost.handle_resource_sample(conn, profile_id, message)

    if msg_type == "request_organize":
        mode = message.get("mode", maintenance.MODE_BASIC)
        if mode not in maintenance.VALID_MODES:
            return {"type": "error", "message": f"unknown organize mode: {mode!r}"}
        return organize.build_organize_plan(conn, profile_id, db.now_ms(), mode=mode)

    if msg_type == "request_rundown":
        mode = message.get("mode", maintenance.MODE_BASIC)
        if mode not in maintenance.VALID_MODES:
            return {"type": "error", "message": f"unknown organize mode: {mode!r}"}
        return rundown.build_rundown(conn, profile_id, db.now_ms(), mode=mode)

    if msg_type == "request_sessions":
        return {"type": "session_list", "sessions": sessions.list_sessions(conn, profile_id)}

    if msg_type == "request_session_restore":
        session_id = message.get("session_id")
        if not session_id:
            return {"type": "error", "message": "request_session_restore needs session_id"}
        return sessions.build_session_restore_plan(conn, profile_id, session_id)

    if msg_type == "queue_session_command":
        session_id = message.get("session_id")
        action = message.get("action")
        if not session_id or action not in sessions.VALID_SESSION_COMMAND_ACTIONS:
            return {
                "type": "error",
                "message": "queue_session_command needs session_id and action ('restore' or 'delete')",
            }
        command_id = sessions.queue_session_command(conn, profile_id, session_id, action)
        return {"type": "session_command_queued", "id": command_id}

    if msg_type == "poll_session_commands":
        return {"type": "session_commands", "commands": sessions.poll_session_commands(conn, profile_id)}

    if msg_type == "request_session_window":
        session_id = message.get("session_id")
        if not session_id:
            return {"type": "error", "message": "request_session_window needs session_id"}
        window_id = sessions.get_session_window(conn, profile_id, session_id)
        return {"type": "session_window", "session_id": session_id, "window_id": window_id}

    if msg_type == "record_session_window":
        session_id = message.get("session_id")
        window_id = message.get("window_id")
        if not session_id or not window_id:
            return {"type": "error", "message": "record_session_window needs session_id and window_id"}
        sessions.record_session_window(conn, profile_id, session_id, str(window_id))
        return {"type": "ack"}

    if msg_type == "request_observations":
        return {"type": "observation_list", "observations": observations.list_observations(conn, profile_id)}

    if msg_type == "resolve_observation":
        observation_id = message.get("observation_id")
        resolution = message.get("resolution")
        if not observation_id or not resolution:
            return {"type": "error", "message": "resolve_observation needs observation_id and resolution"}
        return observations.resolve_observation(conn, profile_id, observation_id, resolution, db.now_ms())

    if msg_type == "request_dock_clusters":
        return {"type": "dock_clusters", "clusters": clustering.cluster_apps(conn, profile_id, db.now_ms())}

    if msg_type == "request_time_share":
        target_id = message.get("target_id")
        if not target_id:
            return {"type": "error", "message": "request_time_share needs target_id"}
        return {"type": "time_share", "target_id": target_id, "share": scoring.time_share(conn, profile_id, target_id)}

    if msg_type == "request_ledger":
        return {"type": "ledger", "entries": ledger.build_ledger(conn, profile_id)}

    if msg_type == "delete_ledger_entry":
        entry_id = message.get("entry_id")
        if not entry_id:
            return {"type": "error", "message": "delete_ledger_entry needs entry_id"}
        return ledger.delete_ledger_entry(conn, profile_id, entry_id)

    if msg_type == "set_notification_setting":
        kind = message.get("kind")
        push_enabled = message.get("push_enabled")
        if not kind or not isinstance(push_enabled, bool):
            return {"type": "error", "message": "set_notification_setting needs kind and push_enabled (bool)"}
        db.set_notification_setting(conn, profile_id, kind, push_enabled)
        return {"type": "ack"}

    if msg_type == "set_notification_rate_limit":
        max_per_day = message.get("max_per_day")
        if not isinstance(max_per_day, int) or isinstance(max_per_day, bool) or max_per_day < 0:
            return {"type": "error", "message": "set_notification_rate_limit needs a non-negative integer max_per_day"}
        db.set_notification_rate_limit(conn, profile_id, max_per_day)
        return {"type": "ack"}

    if msg_type in _NOT_YET_IMPLEMENTED:
        return {"type": "error", "message": _NOT_YET_IMPLEMENTED[msg_type]}

    return {"type": "error", "message": f"unknown message type: {msg_type}"}


async def _handle_client(
    conn: sqlite3.Connection, profile_id: str, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    peer = writer.get_extra_info("peername") or "unknown-client"
    print(f"tidepool-engine: client connected ({peer})", file=sys.stderr)
    try:
        while True:
            line = await reader.readline()
            if not line:
                break  # client closed the connection
            line = line.strip()
            if not line:
                continue

            try:
                message = json.loads(line)
            except json.JSONDecodeError as e:
                response = {"type": "error", "message": f"bad message: {e}"}
            else:
                # Synchronous/blocking by design: sqlite3 access here is
                # fast local disk I/O on rows already in SQLite, and this
                # server is single-threaded cooperative asyncio, not
                # multi-threaded -- there is never a concurrent write
                # interleaved mid-statement, which is what the ownership
                # rule in §2.1 is actually protecting against (two
                # *processes* writing at once), not concurrent *requests*
                # within this one process.
                try:
                    response = handle_message(conn, profile_id, message)
                except Exception as e:  # noqa: BLE001 -- one bad message must
                    # not silently kill this client's whole connection.
                    # Found during a full review pass: an unguarded
                    # exception in any handler previously propagated out
                    # of this loop uncaught, disconnecting the client
                    # with no error response sent at all -- every other
                    # error path in this bridge responds with a real
                    # {"type": "error"} message instead of just dropping
                    # the connection, and this closes that one gap.
                    print(f"tidepool-engine: handler error for {message.get('type')}: {e}", file=sys.stderr)
                    response = {"type": "error", "message": f"internal error: {e}"}

            writer.write((json.dumps(response) + "\n").encode("utf-8"))
            await writer.drain()
    except (ConnectionResetError, BrokenPipeError):
        pass
    finally:
        writer.close()
        print(f"tidepool-engine: client disconnected ({peer})", file=sys.stderr)


async def serve(conn: sqlite3.Connection, profile_id: str, port: Optional[int] = None) -> None:
    bind_port = port if port is not None else PORT

    server = await asyncio.start_server(
        lambda r, w: _handle_client(conn, profile_id, r, w), host=HOST, port=bind_port
    )
    actual_port = server.sockets[0].getsockname()[1]
    print(f"tidepool-engine: listening on {HOST}:{actual_port}", file=sys.stderr)
    async with server:
        await server.serve_forever()
