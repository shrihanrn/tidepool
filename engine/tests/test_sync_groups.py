"""Tests for the Tier 0 bootstrap (sync_groups), SPEC.md §5.1.

Verifies groups and their member tabs get persisted correctly, that
re-syncing an existing group by name updates rather than duplicates it,
and that a malformed entry doesn't take down the whole sync.
"""

import sqlite3

import pytest

from tidepool_engine.bridge import handle_message
from tidepool_engine.db import migrate


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.isolation_level = None
    c.execute("PRAGMA foreign_keys = ON")
    migrate(c, "test-profile")
    yield c


def _sync_message(groups):
    return {"type": "sync_groups", "groups": groups}


def test_sync_creates_group_and_assigns_targets(conn):
    response = handle_message(
        conn,
        "test-profile",
        _sync_message(
            [
                {
                    "name": "Work",
                    "color": "blue",
                    "position": 0,
                    "tabs": [
                        {"kind": "tab", "url": "https://github.com/a", "title": "A"},
                        {"kind": "tab", "url": "https://github.com/b", "title": "B"},
                    ],
                }
            ]
        ),
    )
    assert response == {"type": "ack", "groups_synced": 1, "tabs_synced": 2}

    group_row = conn.execute(
        "SELECT name, color, position, manually_positioned, manually_colored, source FROM groups"
    ).fetchone()
    assert group_row == ("Work", "blue", 0, 1, 1, "user")

    targets = conn.execute(
        "SELECT group_id, manually_grouped FROM targets WHERE profile_id = 'test-profile'"
    ).fetchall()
    assert len(targets) == 2
    for group_id, manually_grouped in targets:
        assert group_id is not None
        assert manually_grouped == 1


def test_resyncing_same_group_name_updates_rather_than_duplicates(conn):
    handle_message(
        conn,
        "test-profile",
        _sync_message([{"name": "Work", "color": "blue", "position": 0, "tabs": []}]),
    )
    handle_message(
        conn,
        "test-profile",
        _sync_message([{"name": "Work", "color": "red", "position": 3, "tabs": []}]),
    )

    count = conn.execute("SELECT COUNT(*) FROM groups").fetchone()[0]
    assert count == 1, "the same group name should update the existing row, not create a second one"

    color, position = conn.execute("SELECT color, position FROM groups").fetchone()
    assert color == "red"
    assert position == 3


def test_different_group_names_create_separate_rows(conn):
    handle_message(
        conn, "test-profile", _sync_message([{"name": "Work", "position": 0, "tabs": []}])
    )
    handle_message(
        conn, "test-profile", _sync_message([{"name": "Personal", "position": 1, "tabs": []}])
    )

    names = {row[0] for row in conn.execute("SELECT name FROM groups").fetchall()}
    assert names == {"Work", "Personal"}


def test_malformed_group_entry_is_skipped_not_fatal(conn):
    response = handle_message(
        conn,
        "test-profile",
        _sync_message(
            [
                "not a dict",
                {"name": "Work", "position": 0, "tabs": [{"kind": "tab", "url": "https://a.example.com", "title": "A"}]},
            ]
        ),
    )
    assert response == {"type": "ack", "groups_synced": 1, "tabs_synced": 1}


def test_malformed_tab_entry_is_skipped_not_fatal(conn):
    response = handle_message(
        conn,
        "test-profile",
        _sync_message(
            [
                {
                    "name": "Work",
                    "position": 0,
                    "tabs": [
                        {"kind": "tab", "title": "missing url"},  # invalid: no url
                        {"kind": "tab", "url": "https://a.example.com", "title": "Valid"},
                    ],
                }
            ]
        ),
    )
    assert response == {"type": "ack", "groups_synced": 1, "tabs_synced": 1}


def test_sync_groups_requires_a_list(conn):
    response = handle_message(conn, "test-profile", {"type": "sync_groups", "groups": "not a list"})
    assert response["type"] == "error"
