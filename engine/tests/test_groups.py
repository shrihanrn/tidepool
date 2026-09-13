"""Tests for the `groups` table and its accessor functions.

Not in SPEC.md §4.1 verbatim -- see the module docstring in db.py and
CLAUDE.md's "design decisions made ahead of building them" for why this
table exists.
"""

import sqlite3

import pytest

from tidepool_engine.db import GroupInput, create_group, list_groups, migrate, update_group_color, update_group_position


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.isolation_level = None
    c.execute("PRAGMA foreign_keys = ON")
    migrate(c, "test-profile")
    yield c


def test_create_group_defaults(conn):
    group_id = create_group(conn, "test-profile", GroupInput(name="Research"))

    row = conn.execute("SELECT name, color, position, manually_positioned, manually_colored, source FROM groups WHERE id = ?", (group_id,)).fetchone()
    assert row == ("Research", None, 0, 0, 0, "engine")


def test_create_group_from_bootstrap(conn):
    group_id = create_group(
        conn,
        "test-profile",
        GroupInput(name="Work", color="blue", position=2, manually_positioned=True, manually_colored=True, source="user"),
    )

    row = conn.execute(
        "SELECT name, color, position, manually_positioned, manually_colored, source FROM groups WHERE id = ?",
        (group_id,),
    ).fetchone()
    assert row == ("Work", "blue", 2, 1, 1, "user")


def test_update_group_position_without_flag_leaves_manually_positioned_untouched(conn):
    group_id = create_group(conn, "test-profile", GroupInput(name="Research", manually_positioned=True))

    update_group_position(conn, "test-profile", group_id, position=5)

    position, manually_positioned = conn.execute(
        "SELECT position, manually_positioned FROM groups WHERE id = ?", (group_id,)
    ).fetchone()
    assert position == 5
    assert manually_positioned == 1, "an engine-driven reorder must not clear a prior Tier 0 flag"


def test_update_group_position_can_set_the_flag_explicitly(conn):
    group_id = create_group(conn, "test-profile", GroupInput(name="Research"))

    update_group_position(conn, "test-profile", group_id, position=3, manually_positioned=True)

    position, manually_positioned = conn.execute(
        "SELECT position, manually_positioned FROM groups WHERE id = ?", (group_id,)
    ).fetchone()
    assert position == 3
    assert manually_positioned == 1


def test_update_group_color_without_flag_leaves_manually_colored_untouched(conn):
    group_id = create_group(conn, "test-profile", GroupInput(name="Research", color="grey", manually_colored=True))

    update_group_color(conn, "test-profile", group_id, color="red")

    color, manually_colored = conn.execute(
        "SELECT color, manually_colored FROM groups WHERE id = ?", (group_id,)
    ).fetchone()
    assert color == "red"
    assert manually_colored == 1


def test_list_groups_orders_by_position(conn):
    create_group(conn, "test-profile", GroupInput(name="Third", position=2))
    create_group(conn, "test-profile", GroupInput(name="First", position=0))
    create_group(conn, "test-profile", GroupInput(name="Second", position=1))

    names = [row["name"] for row in list_groups(conn, "test-profile")]
    assert names == ["First", "Second", "Third"]
