"""Tests db._add_column_if_missing, the backfill helper `migrate()` uses
to add columns to already-existing local dev databases (see db.py's
docstring on _add_column_if_missing for why this is the first time this
project has needed one).
"""

import sqlite3

from tidepool_engine.db import migrate, now_ms

# A frozen snapshot of what profiles/groups/sessions looked like before
# reorder_correction_total/reorder_count/last_activity_at existed --
# deliberately hand-written rather than derived from the current
# SCHEMA_SQL by string surgery, so this test stays a faithful
# "pre-existing database" fixture even as SCHEMA_SQL's surrounding
# comments/formatting change later.
_OLD_SCHEMA = """
CREATE TABLE IF NOT EXISTS profiles (
    id TEXT PRIMARY KEY,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS groups (
    id TEXT PRIMARY KEY,
    profile_id TEXT NOT NULL REFERENCES profiles(id),
    name TEXT NOT NULL,
    color TEXT,
    position INTEGER NOT NULL DEFAULT 0,
    manually_positioned INTEGER NOT NULL DEFAULT 0,
    manually_colored INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT 'engine',
    created_at INTEGER NOT NULL,
    last_focused_at INTEGER
);

CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    profile_id TEXT NOT NULL REFERENCES profiles(id),
    started_at INTEGER NOT NULL,
    ended_at INTEGER,
    label TEXT,
    window_id TEXT
);

CREATE TABLE IF NOT EXISTS targets (
    id TEXT PRIMARY KEY,
    profile_id TEXT NOT NULL REFERENCES profiles(id),
    kind TEXT NOT NULL,
    url_hash TEXT,
    domain TEXT,
    app_bundle_id TEXT,
    file_path_hash TEXT,
    owning_app_bundle_id TEXT,
    title TEXT NOT NULL,
    pinned INTEGER NOT NULL DEFAULT 0,
    manually_grouped INTEGER NOT NULL DEFAULT 0,
    bookmarked INTEGER NOT NULL DEFAULT 0,
    group_id TEXT,
    window_bounds TEXT,
    first_seen INTEGER NOT NULL,
    last_seen INTEGER NOT NULL
);
"""


def test_migrate_backfills_missing_columns_on_a_pre_existing_database():
    conn = sqlite3.connect(":memory:")
    conn.isolation_level = None
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(_OLD_SCHEMA)
    conn.execute("INSERT INTO profiles (id, created_at) VALUES (?, ?)", ("test-profile", now_ms()))
    conn.commit()

    # migrate() must not blow up against this pre-existing database, and
    # must add the missing columns rather than silently no-op'ing the
    # way CREATE TABLE IF NOT EXISTS alone would.
    migrate(conn, "test-profile")

    profile_columns = {row[1] for row in conn.execute("PRAGMA table_info(profiles)").fetchall()}
    group_columns = {row[1] for row in conn.execute("PRAGMA table_info(groups)").fetchall()}
    session_columns = {row[1] for row in conn.execute("PRAGMA table_info(sessions)").fetchall()}
    target_columns = {row[1] for row in conn.execute("PRAGMA table_info(targets)").fetchall()}
    assert "reorder_correction_total" in profile_columns
    assert "reorder_count" in group_columns
    assert "last_activity_at" in session_columns
    assert {"dock_position", "dock_manually_positioned", "quit_allowed"} <= target_columns

    # Existing row survives the backfill with the column defaulted, not
    # dropped or reset.
    total = conn.execute(
        "SELECT reorder_correction_total FROM profiles WHERE id = ?", ("test-profile",)
    ).fetchone()[0]
    assert total == 0


def test_migrate_is_idempotent_against_an_already_backfilled_database():
    conn = sqlite3.connect(":memory:")
    conn.isolation_level = None
    conn.execute("PRAGMA foreign_keys = ON")
    migrate(conn, "test-profile")

    # Calling migrate() again (e.g. every engine startup) must not try to
    # re-add columns that are already there.
    migrate(conn, "test-profile")

    profile_columns = [row[1] for row in conn.execute("PRAGMA table_info(profiles)").fetchall()]
    assert profile_columns.count("reorder_correction_total") == 1
