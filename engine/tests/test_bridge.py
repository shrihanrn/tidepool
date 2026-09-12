"""Integration test for the bridge-2 socket server (§2.3, §4 step 4).

The migration doc is explicit that this needs testing with two
simultaneous client connections, not just one -- handling both the GUI
app and native_host.rs concurrently is the actual reason a socket was
chosen over stdio in the first place. A single-client test wouldn't prove
that.

Uses port 0 (OS picks a free ephemeral port) rather than the real fixed
PORT from bridge.py, so tests never collide with an actual running engine
on the same machine.
"""

import asyncio
import json
import sqlite3

import pytest

from tidepool_engine import bridge
from tidepool_engine.db import migrate


async def _send_and_receive(port: int, message: dict) -> dict:
    reader, writer = await asyncio.open_connection(host="127.0.0.1", port=port)
    writer.write((json.dumps(message) + "\n").encode("utf-8"))
    await writer.drain()
    line = await reader.readline()
    writer.close()
    await writer.wait_closed()
    return json.loads(line)


@pytest.mark.asyncio
async def test_two_concurrent_clients_both_get_served():
    conn = sqlite3.connect(":memory:")
    conn.isolation_level = None
    conn.execute("PRAGMA foreign_keys = ON")
    migrate(conn, "test-profile")

    server = await asyncio.start_server(
        lambda r, w: bridge._handle_client(conn, "test-profile", r, w), host="127.0.0.1", port=0
    )
    port = server.sockets[0].getsockname()[1]

    async with server:
        serve_task = asyncio.create_task(server.serve_forever())
        try:
            # Two independent clients, sending focus events for two different
            # tabs, concurrently -- simulating native_host.rs and the GUI app
            # both talking to the engine at the same time.
            client_a = _send_and_receive(
                port,
                {
                    "type": "event",
                    "kind": "focus",
                    "target": {"kind": "tab", "url": "https://a.example.com", "title": "A"},
                    "ts": 1000,
                    "duration_ms": 2000,
                },
            )
            client_b = _send_and_receive(
                port,
                {
                    "type": "event",
                    "kind": "focus",
                    "target": {"kind": "tab", "url": "https://b.example.com", "title": "B"},
                    "ts": 1000,
                    "duration_ms": 3000,
                },
            )

            response_a, response_b = await asyncio.gather(client_a, client_b)

            assert response_a["type"] == "ack"
            assert response_b["type"] == "ack"
            assert response_a["target_id"] != response_b["target_id"]

            rows = conn.execute("SELECT domain, title FROM targets ORDER BY domain").fetchall()
            assert rows == [("a.example.com", "A"), ("b.example.com", "B")]
        finally:
            serve_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await serve_task


@pytest.mark.asyncio
async def test_close_event_references_target_by_id():
    conn = sqlite3.connect(":memory:")
    conn.isolation_level = None
    conn.execute("PRAGMA foreign_keys = ON")
    migrate(conn, "test-profile")

    server = await asyncio.start_server(
        lambda r, w: bridge._handle_client(conn, "test-profile", r, w), host="127.0.0.1", port=0
    )
    port = server.sockets[0].getsockname()[1]

    async with server:
        serve_task = asyncio.create_task(server.serve_forever())
        try:
            focus_ack = await _send_and_receive(
                port,
                {
                    "type": "event",
                    "kind": "focus",
                    "target": {"kind": "tab", "url": "https://close.example.com", "title": "Close me"},
                    "ts": 1000,
                    "duration_ms": 5000,
                },
            )
            target_id = focus_ack["target_id"]

            close_ack = await _send_and_receive(
                port, {"type": "event", "kind": "close", "target_id": target_id, "ts": 2000}
            )
            assert close_ack == {"type": "ack", "target_id": target_id}

            malformed = await _send_and_receive(port, {"type": "event", "kind": "focus", "ts": 3000})
            assert malformed["type"] == "error"

            kinds = [
                row[0]
                for row in conn.execute(
                    "SELECT kind FROM events WHERE target_id = ? ORDER BY ts", (target_id,)
                ).fetchall()
            ]
            assert kinds == ["focus", "close"]
        finally:
            serve_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await serve_task
