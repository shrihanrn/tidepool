"""Bridge 2: the engine's local socket server (MIGRATION-python-engine.md
§2.3, §3). Both the Tauri GUI app and every `native_host.rs` instance
connect to this as independent peer clients -- neither is a child process
of the engine or of each other, which is why this is a socket rather than
stdio (stdio only connects a process to its direct parent).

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
from pathlib import Path
from typing import Any, Optional

from . import db, hashing

SOCKET_NAME = "engine.sock"


def socket_path() -> Path:
    return db.data_dir() / SOCKET_NAME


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
    else:
        return {"type": "error", "message": "event needs either target or target_id"}

    try:
        db.insert_event(conn, profile_id, resolved_target_id, kind, ts, duration_ms)
    except sqlite3.Error as e:
        return {"type": "error", "message": str(e)}

    return {"type": "ack", "target_id": resolved_target_id}


# Message types that exist in the protocol (migration doc §3) but whose
# underlying engine logic (SPEC.md §5 organize/tiers, §10 sessions, §5.1
# rule persistence, §8 observations) hasn't been built yet -- this
# migration ports what already existed (schema, rollup, event capture),
# it doesn't invent the engine logic that was never there in either
# language. Each responds honestly rather than silently no-opping.
_NOT_YET_IMPLEMENTED = {
    "request_organize": "organize not implemented yet",
    "request_rundown": "rundown not implemented yet",
    "request_sessions": "sessions not implemented yet",
    "request_session_restore": "session restore not implemented yet",
    "set_notification_setting": "notification settings not implemented yet",
    "set_preference": "preferences not implemented yet",
}


def handle_message(conn: sqlite3.Connection, profile_id: str, message: dict[str, Any]) -> dict[str, Any]:
    msg_type = message.get("type")

    if msg_type == "event":
        return handle_event(conn, profile_id, message)

    if msg_type == "correction":
        action = message.get("action")
        target_id = message.get("target_id")
        print(
            f"tidepool-engine: received correction '{action}' for {target_id}, not yet persisted as a rule",
            file=sys.stderr,
        )
        return {"type": "ack"}

    if msg_type in _NOT_YET_IMPLEMENTED:
        return {"type": "error", "message": _NOT_YET_IMPLEMENTED[msg_type]}

    return {"type": "error", "message": f"unknown message type: {msg_type}"}


async def _handle_client(
    conn: sqlite3.Connection, profile_id: str, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    peer = writer.get_extra_info("peername") or "unix-client"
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
                response = handle_message(conn, profile_id, message)

            writer.write((json.dumps(response) + "\n").encode("utf-8"))
            await writer.drain()
    except (ConnectionResetError, BrokenPipeError):
        pass
    finally:
        writer.close()
        print(f"tidepool-engine: client disconnected ({peer})", file=sys.stderr)


async def serve(conn: sqlite3.Connection, profile_id: str, path: Optional[Path] = None) -> None:
    if sys.platform == "win32":
        # SPEC.md's migration doc marks the Windows named-pipe transport
        # as OPEN, to be resolved during implementation of this step --
        # not silently skipped, just not yet built. asyncio's Unix
        # socket support (used below) doesn't exist on Windows.
        raise NotImplementedError(
            "bridge 2 on Windows needs a named-pipe transport -- see "
            "MIGRATION-python-engine.md §2.3's OPEN item. Not implemented yet."
        )

    path = path or socket_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        # Stale socket file from a previous run that didn't shut down
        # cleanly -- asyncio's bind fails with "address already in use"
        # otherwise.
        path.unlink()

    server = await asyncio.start_unix_server(
        lambda r, w: _handle_client(conn, profile_id, r, w), path=str(path)
    )
    print(f"tidepool-engine: listening on {path}", file=sys.stderr)
    async with server:
        await server.serve_forever()
