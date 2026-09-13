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


@pytest.mark.asyncio
async def test_two_sequential_focus_events_populate_the_graph():
    """End-to-end check that handle_event's wiring to graph.record_transition
    (SPEC.md §5.2) actually fires for real events arriving over the socket
    -- not just when the graph functions are called directly in
    test_graph.py.
    """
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
            first = await _send_and_receive(
                port,
                {
                    "type": "event",
                    "kind": "focus",
                    "target": {"kind": "tab", "url": "https://graph-a.example.com", "title": "Graph A"},
                    "ts": 1000,
                    "duration_ms": 2000,
                },
            )
            # Sequential, not concurrent -- so this is unambiguously "the
            # next focus event after the first one," matching how a real
            # client naturally behaves (one focus period ends before the
            # next begins).
            second = await _send_and_receive(
                port,
                {
                    "type": "event",
                    "kind": "focus",
                    "target": {"kind": "tab", "url": "https://graph-b.example.com", "title": "Graph B"},
                    "ts": 5000,
                    "duration_ms": 2000,
                },
            )

            edge = conn.execute(
                "SELECT a_id, b_id, weight FROM edges WHERE profile_id = 'test-profile'"
            ).fetchone()
            assert edge is not None, "a real focus-to-focus transition over the socket should create an edge"
            a_id, b_id, weight = edge
            assert {a_id, b_id} == {first["target_id"], second["target_id"]}
            assert weight > 0
        finally:
            serve_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await serve_task


@pytest.mark.asyncio
async def test_request_organize_rejects_an_unknown_mode():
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
            response = await _send_and_receive(port, {"type": "request_organize", "mode": "nonsense"})
            assert response["type"] == "error"
            response = await _send_and_receive(port, {"type": "request_rundown", "mode": "nonsense"})
            assert response["type"] == "error"
        finally:
            serve_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await serve_task


@pytest.mark.asyncio
async def test_request_organize_honors_an_explicit_deep_clean_mode():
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
            default_mode = await _send_and_receive(port, {"type": "request_organize"})
            assert default_mode["mode"] == "basic"

            deep_clean = await _send_and_receive(port, {"type": "request_organize", "mode": "deep_clean"})
            assert deep_clean["mode"] == "deep_clean"
        finally:
            serve_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await serve_task


@pytest.mark.asyncio
async def test_an_unexpected_handler_exception_returns_an_error_not_a_dead_connection(monkeypatch):
    """Regression guard from a full review pass: an unguarded exception
    anywhere inside handle_message used to propagate out of
    _handle_client's loop uncaught, silently killing the client's whole
    connection with no error response sent at all. Every other error
    path in this bridge responds with a real error message instead of
    just dropping the connection -- this closes that one gap.
    """
    conn = sqlite3.connect(":memory:")
    conn.isolation_level = None
    conn.execute("PRAGMA foreign_keys = ON")
    migrate(conn, "test-profile")

    def _boom(conn, profile_id, message):
        raise RuntimeError("simulated handler bug")

    monkeypatch.setattr(bridge, "handle_message", _boom)

    server = await asyncio.start_server(
        lambda r, w: bridge._handle_client(conn, "test-profile", r, w), host="127.0.0.1", port=0
    )
    port = server.sockets[0].getsockname()[1]

    async with server:
        serve_task = asyncio.create_task(server.serve_forever())
        try:
            response = await _send_and_receive(port, {"type": "request_organize"})
            assert response["type"] == "error"
            assert "simulated handler bug" in response["message"]
        finally:
            serve_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await serve_task
