"""Tests for SPEC.md §10 session capture and restore."""

import sqlite3

import pytest

from tidepool_engine import bridge
from tidepool_engine.db import TargetInput, migrate, upsert_target
from tidepool_engine.sessions import (
    SESSION_GAP_MS,
    build_session_restore_plan,
    list_sessions,
    record_session_activity,
)


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.isolation_level = None
    c.execute("PRAGMA foreign_keys = ON")
    migrate(c, "test-profile")
    yield c


def _target(conn, url_hash, title="Example", domain="example.com", kind="tab", app_bundle_id=None):
    return upsert_target(
        conn,
        "test-profile",
        TargetInput(kind=kind, title=title, url_hash=url_hash if kind == "tab" else None, domain=domain, app_bundle_id=app_bundle_id),
    )


def _session_row(conn, session_id):
    return conn.execute(
        "SELECT started_at, ended_at, label, last_activity_at FROM sessions WHERE id = ?", (session_id,)
    ).fetchone()


# --- record_session_activity -----------------------------------------------


def test_first_event_starts_a_new_open_session(conn):
    a = _target(conn, "hash-a")
    session_id = record_session_activity(conn, "test-profile", a, ts=1000, duration_ms=30_000)

    started_at, ended_at, label, last_activity_at = _session_row(conn, session_id)
    assert started_at == 1000
    assert ended_at is None
    assert last_activity_at == 1000

    focus_ms = conn.execute(
        "SELECT focus_ms FROM session_members WHERE session_id = ? AND target_id = ?", (session_id, a)
    ).fetchone()[0]
    assert focus_ms == 30_000


def test_event_within_gap_continues_the_same_session(conn):
    a = _target(conn, "hash-a")
    b = _target(conn, "hash-b")
    first = record_session_activity(conn, "test-profile", a, ts=1000, duration_ms=30_000)
    second = record_session_activity(conn, "test-profile", b, ts=1000 + (SESSION_GAP_MS // 2), duration_ms=10_000)

    assert first == second
    _, ended_at, _, last_activity_at = _session_row(conn, first)
    assert ended_at is None
    assert last_activity_at == 1000 + (SESSION_GAP_MS // 2)


def test_repeated_focus_on_same_target_accumulates_focus_ms(conn):
    a = _target(conn, "hash-a")
    session_id = record_session_activity(conn, "test-profile", a, ts=1000, duration_ms=30_000)
    record_session_activity(conn, "test-profile", a, ts=2000, duration_ms=15_000)

    focus_ms = conn.execute(
        "SELECT focus_ms FROM session_members WHERE session_id = ? AND target_id = ?", (session_id, a)
    ).fetchone()[0]
    assert focus_ms == 45_000


def test_event_after_gap_closes_old_session_and_starts_a_new_one(conn):
    a = _target(conn, "hash-a", title="GitHub Issue", domain="github.com")
    b = _target(conn, "hash-b", title="GitHub PR", domain="github.com")
    first = record_session_activity(conn, "test-profile", a, ts=1000, duration_ms=30_000)
    second = record_session_activity(conn, "test-profile", b, ts=1000 + SESSION_GAP_MS + 1, duration_ms=30_000)

    assert first != second

    started_at, ended_at, label, last_activity_at = _session_row(conn, first)
    assert ended_at == 1000  # closed at its own last real activity, not the new event's ts
    assert label == "Github"  # named from its actual members via suggest_cluster_name

    _, second_ended_at, _, _ = _session_row(conn, second)
    assert second_ended_at is None


def test_out_of_order_event_does_not_rewind_last_activity(conn):
    a = _target(conn, "hash-a")
    session_id = record_session_activity(conn, "test-profile", a, ts=5000, duration_ms=1000)
    record_session_activity(conn, "test-profile", a, ts=1000, duration_ms=1000)  # delayed/out-of-order

    _, _, _, last_activity_at = _session_row(conn, session_id)
    assert last_activity_at == 5000


# --- list_sessions -----------------------------------------------------------


def test_list_sessions_returns_most_recent_first_with_member_counts(conn):
    a = _target(conn, "hash-a")
    b = _target(conn, "hash-b")
    record_session_activity(conn, "test-profile", a, ts=1000, duration_ms=1000)
    record_session_activity(conn, "test-profile", b, ts=1000 + SESSION_GAP_MS + 1, duration_ms=1000)

    result = list_sessions(conn, "test-profile")
    assert len(result) == 2
    assert result[0]["started_at"] > result[1]["started_at"]
    assert result[0]["member_count"] == 1
    assert result[0]["ended_at"] is None
    assert result[1]["ended_at"] is not None


# --- build_session_restore_plan ----------------------------------------------


def test_restore_plan_splits_tabs_and_apps_and_leaves_files_and_layout_empty(conn):
    tab = _target(conn, "hash-a", title="Docs", domain="docs.example.com", kind="tab")
    app = _target(conn, "hash-b", title="Editor", kind="app", app_bundle_id="com.example.editor")
    session_id = record_session_activity(conn, "test-profile", tab, ts=1000, duration_ms=1000)
    record_session_activity(conn, "test-profile", app, ts=2000, duration_ms=1000)

    plan = build_session_restore_plan(conn, "test-profile", session_id)

    assert plan["type"] == "session_restore_plan"
    assert len(plan["tabs"]) == 1
    assert plan["tabs"][0]["target_id"] == tab
    assert len(plan["apps"]) == 1
    assert plan["apps"][0]["target_id"] == app
    assert plan["files"] == []
    assert plan["window_bounds"] == []


def test_restore_plan_for_unknown_session_is_empty_not_an_error(conn):
    plan = build_session_restore_plan(conn, "test-profile", "does-not-exist")
    assert plan == {"type": "session_restore_plan", "tabs": [], "apps": [], "files": [], "window_bounds": []}


# --- bridge wiring ------------------------------------------------------------


def test_real_focus_event_through_handle_event_creates_a_session(conn):
    """End-to-end check that bridge.handle_event's wiring actually folds
    a real event into session tracking, not just record_session_activity
    called directly like every other test in this file."""
    ack = bridge.handle_event(
        conn,
        "test-profile",
        {
            "type": "event",
            "kind": "focus",
            "target": {"kind": "tab", "url": "https://example.com/page", "title": "Example"},
            "ts": 1000,
            "duration_ms": 5000,
        },
    )
    assert ack["type"] == "ack"

    sessions = list_sessions(conn, "test-profile")
    assert len(sessions) == 1
    assert sessions[0]["member_count"] == 1
    assert sessions[0]["started_at"] == 1000


def test_request_sessions_and_request_session_restore_through_handle_message(conn):
    bridge.handle_event(
        conn,
        "test-profile",
        {
            "type": "event",
            "kind": "focus",
            "target": {"kind": "tab", "url": "https://example.com/page", "title": "Example"},
            "ts": 1000,
            "duration_ms": 5000,
        },
    )

    session_list = bridge.handle_message(conn, "test-profile", {"type": "request_sessions"})
    assert session_list["type"] == "session_list"
    assert len(session_list["sessions"]) == 1
    session_id = session_list["sessions"][0]["id"]

    plan = bridge.handle_message(
        conn, "test-profile", {"type": "request_session_restore", "session_id": session_id}
    )
    assert plan["type"] == "session_restore_plan"
    assert len(plan["tabs"]) == 1

    missing_id_error = bridge.handle_message(conn, "test-profile", {"type": "request_session_restore"})
    assert missing_id_error["type"] == "error"
