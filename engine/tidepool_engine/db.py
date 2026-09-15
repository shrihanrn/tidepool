"""SQLite schema and access layer. One file per profile, per SPEC.md §4.

Port of the original Rust engine/src/storage.rs, preserved deliberately
close to the original structure and naming so the two can be compared
line-for-line if anyone needs to check the port was faithful.

``event_daily_rollups`` is not in SPEC.md §4.1 verbatim -- the spec (§4.2)
describes rolling old events into "daily aggregates per target_id
(focus seconds, visit count)" without pinning down the exact shape. This
is that shape, unchanged from the original Rust decision.

``groups`` is also not in SPEC.md §4.1 verbatim -- the spec has
`targets.group_id` but never defines a table for it to reference. Added
here (see CLAUDE.md's "design decisions made ahead of building them" for
the reasoning) to hold a group's name, color, and position, since none of
that has anywhere to live otherwise.
"""

from __future__ import annotations

import sqlite3
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

DAY_MS = 24 * 60 * 60 * 1000
RETENTION_DAYS = 30

VALID_TARGET_KINDS = ("tab", "app", "file")
MAX_TITLE_LENGTH = 200


def now_ms() -> int:
    return int(time.time() * 1000)


def data_dir() -> Path:
    """Platform data directory per SPEC.md §4:
    macOS: ~/Library/Application Support/Tidepool/
    Windows: %APPDATA%\\Tidepool\\
    """
    import os
    import sys

    if sys.platform == "win32":
        base = os.environ.get("APPDATA")
        if not base:
            raise RuntimeError("APPDATA is not set")
        return Path(base) / "Tidepool"
    # macOS (and a reasonable fallback for other POSIX systems in dev)
    return Path.home() / "Library" / "Application Support" / "Tidepool"


def db_path(profile_id: str) -> Path:
    return data_dir() / f"{profile_id}.sqlite3"


def default_profile_id() -> str:
    """The default profile is a UUID cached on disk the first time
    anything runs, so every process that talks to the engine agrees on
    which profile they mean, with no account/login system involved.
    """
    d = data_dir()
    d.mkdir(parents=True, exist_ok=True)
    marker = d / "default_profile_id"
    if marker.exists():
        existing = marker.read_text().strip()
        if existing:
            return existing
    new_id = str(uuid.uuid4())
    marker.write_text(new_id)
    return new_id


def open_db(profile_id: str) -> sqlite3.Connection:
    """Open (creating if needed) the SQLite file for a profile and run
    migrations. Safe to call every time a process starts -- all
    statements are idempotent.
    """
    path = db_path(profile_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    return open_at(path, profile_id)


def open_at(path: Path, profile_id: str) -> sqlite3.Connection:
    """Same as open_db, but at an explicit path -- used by tests
    (in-memory) so they don't touch the real platform data directory.
    """
    conn = sqlite3.connect(str(path))
    # Explicit transaction control throughout this module (BEGIN/commit/
    # rollback issued directly) rather than relying on Python sqlite3's
    # implicit-transaction default -- avoids "cannot start a transaction
    # within a transaction" if a caller (e.g. rollup.py) opens its own.
    conn.isolation_level = None
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    migrate(conn, profile_id)
    return conn


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS profiles (
    id TEXT PRIMARY KEY,
    created_at INTEGER NOT NULL,
    -- Total reordered_group corrections this profile has ever made,
    -- across all groups. rules.py reads this to size a per-user freeze
    -- threshold (SPEC.md §5.6's "drags it twice" is a fixed number for
    -- everyone; this makes it adaptive to how often a given user
    -- actually reorganizes) -- see rules.py's module doc for the
    -- reasoning.
    reorder_correction_total INTEGER NOT NULL DEFAULT 0,
    -- SPEC.md §8.2: declining a reopen->bookmark offer "feeds back into
    -- the rule system so the threshold adjusts for similar future
    -- cases." observations.py reads this to raise the reopen-count bar
    -- for this profile specifically after repeated declines -- same
    -- per-profile-adaptive pattern as reorder_correction_total above.
    reopen_bookmark_decline_count INTEGER NOT NULL DEFAULT 0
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
    -- SPEC.md §9.1: dock (macOS) / taskbar (Windows) reordering, only
    -- meaningful for kind='app' targets. Mirrors groups.position/
    -- manually_positioned's shape exactly, but lives directly on
    -- targets rather than a separate table -- an app IS the thing
    -- being positioned, not a container of other targets the way a
    -- group is, so there's no separate entity here to justify its own
    -- table. See ordering.py's compute_dock_order.
    dock_position INTEGER NOT NULL DEFAULT 0,
    dock_manually_positioned INTEGER NOT NULL DEFAULT 0,
    -- SPEC.md §9.1: "quitting idle applications -- allowlisted... user
    -- explicitly picks, once during setup, which applications are
    -- quittable." The picker is a UI/onboarding concept that doesn't
    -- exist yet, so this defaults to 0 (never quittable) for every app
    -- until that ships -- see maintenance.py's find_quit_candidates.
    quit_allowed INTEGER NOT NULL DEFAULT 0,
    first_seen INTEGER NOT NULL,
    last_seen INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_targets_profile ON targets(profile_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_targets_url ON targets(profile_id, url_hash) WHERE kind = 'tab';
CREATE UNIQUE INDEX IF NOT EXISTS idx_targets_app ON targets(profile_id, app_bundle_id) WHERE kind = 'app';
CREATE UNIQUE INDEX IF NOT EXISTS idx_targets_file ON targets(profile_id, file_path_hash) WHERE kind = 'file';

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    profile_id TEXT NOT NULL REFERENCES profiles(id),
    target_id TEXT NOT NULL REFERENCES targets(id),
    kind TEXT NOT NULL,
    ts INTEGER NOT NULL,
    duration_ms INTEGER
);
CREATE INDEX IF NOT EXISTS idx_events_profile_ts ON events(profile_id, ts);

CREATE TABLE IF NOT EXISTS edges (
    profile_id TEXT NOT NULL,
    a_id TEXT NOT NULL,
    b_id TEXT NOT NULL,
    weight REAL NOT NULL DEFAULT 0,
    last_reinforced INTEGER NOT NULL,
    PRIMARY KEY (profile_id, a_id, b_id)
);

CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    profile_id TEXT NOT NULL REFERENCES profiles(id),
    started_at INTEGER NOT NULL,
    ended_at INTEGER,
    label TEXT,
    window_id TEXT,
    -- Not in SPEC.md §4.1 verbatim -- needed to detect "gap in activity"
    -- (§10) without an expensive join over events/session_members on
    -- every incoming focus event. Only ever moves forward (see
    -- sessions.record_session_activity's guard, same pattern as
    -- groups.last_focused_at).
    last_activity_at INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS session_members (
    session_id TEXT NOT NULL REFERENCES sessions(id),
    target_id TEXT NOT NULL REFERENCES targets(id),
    focus_ms INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (session_id, target_id)
);

-- A one-way command queue, not a live push channel -- same "extension
-- polls, engine never pushes onto an open connection" pattern already
-- used for notification delivery (see observations.py). The Tidepool
-- overlay (a Tauri window, same process as app_sensor's native
-- relaunch/quit calls) queues a row here when the user clicks
-- restore/delete on a session cluster; extension/background.js polls
-- it on an interval and does the one thing only it can do -- open or
-- close the actual Chrome tabs/window -- since the overlay has no
-- direct channel to the browser.
CREATE TABLE IF NOT EXISTS session_commands (
    id TEXT PRIMARY KEY,
    profile_id TEXT NOT NULL REFERENCES profiles(id),
    session_id TEXT NOT NULL REFERENCES sessions(id),
    action TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    consumed_at INTEGER
);

CREATE TABLE IF NOT EXISTS rules (
    id TEXT PRIMARY KEY,
    profile_id TEXT NOT NULL REFERENCES profiles(id),
    kind TEXT NOT NULL,
    pattern TEXT NOT NULL,
    action TEXT NOT NULL,
    source TEXT NOT NULL,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS observations (
    id TEXT PRIMARY KEY,
    profile_id TEXT NOT NULL REFERENCES profiles(id),
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    resolved_at INTEGER,
    resolution TEXT,
    channel TEXT NOT NULL DEFAULT 'queue',
    pushed_at INTEGER
);

CREATE TABLE IF NOT EXISTS notification_settings (
    profile_id TEXT NOT NULL REFERENCES profiles(id),
    kind TEXT NOT NULL,
    push_enabled INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (profile_id, kind)
);
CREATE TABLE IF NOT EXISTS notification_rate_limit (
    profile_id TEXT PRIMARY KEY REFERENCES profiles(id),
    max_per_day INTEGER NOT NULL DEFAULT 2
);

-- Not in SPEC.md §4.1 verbatim -- see module doc comment above.
CREATE TABLE IF NOT EXISTS event_daily_rollups (
    profile_id TEXT NOT NULL REFERENCES profiles(id),
    target_id TEXT NOT NULL REFERENCES targets(id),
    day INTEGER NOT NULL,
    focus_ms INTEGER NOT NULL DEFAULT 0,
    visit_count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (profile_id, target_id, day)
);

-- Not in SPEC.md §4.1 verbatim -- see module doc comment above.
CREATE TABLE IF NOT EXISTS groups (
    id TEXT PRIMARY KEY,
    profile_id TEXT NOT NULL REFERENCES profiles(id),
    name TEXT NOT NULL,
    color TEXT,
    position INTEGER NOT NULL DEFAULT 0,
    -- Tier 0 (SPEC.md §5.1): a manually positioned/colored group is
    -- never auto-reordered or auto-recolored again, same rule already
    -- applied to manually-grouped tabs.
    manually_positioned INTEGER NOT NULL DEFAULT 0,
    manually_colored INTEGER NOT NULL DEFAULT 0,
    -- How many times this specific group has been manually reordered.
    -- Compared against a per-user threshold (rules.py) rather than a
    -- fixed "twice for everyone" -- see profiles.reorder_correction_total.
    reorder_count INTEGER NOT NULL DEFAULT 0,
    -- 'user' = captured via the Tier 0 bootstrap (a group the user made
    -- in Chrome before Tidepool ever touched anything); 'engine' = this
    -- process created it. Distinct from the manually_* flags: a user
    -- group is always Tier 0, but an engine-created group only becomes
    -- Tier 0 for a given attribute once the user corrects it once.
    source TEXT NOT NULL DEFAULT 'engine',
    created_at INTEGER NOT NULL,
    last_focused_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_groups_profile ON groups(profile_id);

-- Not in SPEC.md §4.1 verbatim -- see resource_cost.py's module doc
-- comment. A periodic gauge reading (memory/CPU at a point in time),
-- structurally different from `events` (a focus/idle/close transition
-- tied to a dwell duration), so it gets its own table rather than
-- overloading `events.kind` with a value the schema's own comment
-- never listed and the column shapes don't fit.
CREATE TABLE IF NOT EXISTS resource_samples (
    profile_id TEXT NOT NULL REFERENCES profiles(id),
    target_id TEXT NOT NULL REFERENCES targets(id),
    ts INTEGER NOT NULL,
    memory_bytes INTEGER,
    cpu_percent REAL,
    PRIMARY KEY (profile_id, target_id, ts)
);
CREATE INDEX IF NOT EXISTS idx_resource_samples_target ON resource_samples(profile_id, target_id, ts);

-- Not in SPEC.md §4.1 verbatim -- see embeddings.py's module doc comment.
-- The durable half of real embeddings-based content analysis (SPEC.md
-- §5.1 Tier 2 v1 scope): one embedding vector per tab target, keyed to
-- the exact page-text content it was computed from (content_hash) so a
-- tab whose extracted text hasn't changed since it was last embedded
-- never needs re-computing -- "cached per URL, pay once" per SPEC.md,
-- done per-exact-content rather than per-URL. `embedding` is a packed
-- float32 array (array.array('f', vector).tobytes()); its dimension is
-- self-describing (len(blob) // 4), not stored separately, since only
-- one embedding model is ever in play at a time -- see embeddings.py's
-- module doc comment for the known limitation this implies if the model
-- is ever swapped.
CREATE TABLE IF NOT EXISTS target_embeddings (
    profile_id TEXT NOT NULL REFERENCES profiles(id),
    target_id TEXT NOT NULL REFERENCES targets(id),
    content_hash TEXT NOT NULL,
    embedding BLOB NOT NULL,
    computed_at INTEGER NOT NULL,
    PRIMARY KEY (profile_id, target_id)
);

-- Not in SPEC.md §4.1 verbatim -- see embeddings.py's module doc comment.
-- Raw extracted page text, staged here only until the next periodic
-- embeddings pass computes a vector from it and deletes the row --
-- never stored durably. This bounded-lifetime staging is deliberate:
-- page text is materially more sensitive than anything else this schema
-- stores (a title, a domain), so nothing here should linger longer than
-- the few minutes it takes the next pass to consume it.
CREATE TABLE IF NOT EXISTS pending_embedding_text (
    profile_id TEXT NOT NULL REFERENCES profiles(id),
    target_id TEXT NOT NULL REFERENCES targets(id),
    content_hash TEXT NOT NULL,
    page_text TEXT NOT NULL,
    received_at INTEGER NOT NULL,
    PRIMARY KEY (profile_id, target_id)
);
"""


def _add_column_if_missing(conn: sqlite3.Connection, table: str, column_def: str) -> None:
    """`CREATE TABLE IF NOT EXISTS` (what the rest of this schema relies
    on) is a no-op against a table that already exists -- fine for every
    prior schema change so far, since each one either added a whole new
    table (`groups`, `event_daily_rollups`) or was present from the
    start. reorder_correction_total/reorder_count are the first columns
    added to tables that already existed on cofounders' local dev
    databases, so this is the first real backfill this project has
    needed. There's no accounts/versioning system to key a real
    migration off of (SPEC.md §11-12), and this is pre-launch dev data
    with no users to preserve compatibility for -- so a plain, idempotent
    `ALTER TABLE ... ADD COLUMN`, gated on PRAGMA table_info actually
    reporting the column missing, is deliberately as simple as this gets.
    """
    existing_columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    column_name = column_def.split()[0]
    if column_name not in existing_columns:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column_def}")


def migrate(conn: sqlite3.Connection, profile_id: str) -> None:
    conn.executescript(SCHEMA_SQL)
    _add_column_if_missing(conn, "profiles", "reorder_correction_total INTEGER NOT NULL DEFAULT 0")
    _add_column_if_missing(conn, "groups", "reorder_count INTEGER NOT NULL DEFAULT 0")
    _add_column_if_missing(conn, "sessions", "last_activity_at INTEGER NOT NULL DEFAULT 0")
    _add_column_if_missing(conn, "profiles", "reopen_bookmark_decline_count INTEGER NOT NULL DEFAULT 0")
    _add_column_if_missing(conn, "targets", "dock_position INTEGER NOT NULL DEFAULT 0")
    _add_column_if_missing(conn, "targets", "dock_manually_positioned INTEGER NOT NULL DEFAULT 0")
    _add_column_if_missing(conn, "targets", "quit_allowed INTEGER NOT NULL DEFAULT 0")
    conn.execute(
        "INSERT OR IGNORE INTO profiles (id, created_at) VALUES (?, ?)",
        (profile_id, now_ms()),
    )
    conn.commit()


@dataclass
class TargetInput:
    kind: str  # "tab" | "app" | "file"
    title: str
    url_hash: Optional[str] = None
    domain: Optional[str] = None
    app_bundle_id: Optional[str] = None
    file_path_hash: Optional[str] = None
    owning_app_bundle_id: Optional[str] = None
    pinned: bool = False

    def __post_init__(self) -> None:
        if self.kind not in VALID_TARGET_KINDS:
            raise ValueError(f"unknown target kind: {self.kind}")
        # Some pages' full <title> (e.g. a repo name plus its whole
        # description) run well past what's useful to display or worth
        # storing -- cap it rather than let one page's title balloon a row.
        if len(self.title) > MAX_TITLE_LENGTH:
            self.title = self.title[:MAX_TITLE_LENGTH]


def upsert_target(conn: sqlite3.Connection, profile_id: str, target: TargetInput) -> str:
    """Insert a target if it's new (by the natural key for its kind), or
    touch last_seen/title if it already exists. Returns the target id.

    This intentionally does not implement the Tier 0/eviction rules from
    SPEC.md §5 -- that's engine scoring logic layered on top of this data,
    not data capture.
    """
    natural_key_column = {"tab": "url_hash", "app": "app_bundle_id", "file": "file_path_hash"}[target.kind]
    natural_key_value = {
        "tab": target.url_hash,
        "app": target.app_bundle_id,
        "file": target.file_path_hash,
    }[target.kind]

    row = conn.execute(
        f"SELECT id FROM targets WHERE profile_id = ? AND kind = ? AND {natural_key_column} = ?",
        (profile_id, target.kind, natural_key_value),
    ).fetchone()

    now = now_ms()

    if row is not None:
        target_id = row[0]
        conn.execute(
            "UPDATE targets SET title = ?, last_seen = ?, pinned = ? WHERE id = ?",
            (target.title, now, int(target.pinned), target_id),
        )
        conn.commit()
        return target_id

    target_id = str(uuid.uuid4())
    conn.execute(
        """
        INSERT INTO targets (
            id, profile_id, kind, url_hash, domain, app_bundle_id,
            file_path_hash, owning_app_bundle_id, title, pinned,
            first_seen, last_seen
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            target_id,
            profile_id,
            target.kind,
            target.url_hash,
            target.domain,
            target.app_bundle_id,
            target.file_path_hash,
            target.owning_app_bundle_id,
            target.title,
            int(target.pinned),
            now,
            now,
        ),
    )
    conn.commit()
    return target_id


def insert_event(
    conn: sqlite3.Connection,
    profile_id: str,
    target_id: str,
    kind: str,
    ts: int,
    duration_ms: Optional[int] = None,
) -> int:
    """Returns the new row's id -- used by graph.record_transition to find
    "the focus event immediately before this one" unambiguously. Ordering
    by ts alone isn't quite safe: two different clients (browser + a
    future app-focus sensor) could in principle log the same millisecond,
    and AUTOINCREMENT id reflects true insertion order regardless.
    """
    cursor = conn.execute(
        "INSERT INTO events (profile_id, target_id, kind, ts, duration_ms) VALUES (?, ?, ?, ?, ?)",
        (profile_id, target_id, kind, ts, duration_ms),
    )
    conn.commit()
    return cursor.lastrowid


@dataclass
class GroupInput:
    name: str
    color: Optional[str] = None
    position: int = 0
    manually_positioned: bool = False
    manually_colored: bool = False
    source: str = "engine"  # 'user' (Tier 0 bootstrap) | 'engine'


def create_group(conn: sqlite3.Connection, profile_id: str, group: GroupInput) -> str:
    """Always creates a new row -- unlike upsert_target, there's no
    natural key to dedupe on here. Matching "is this the same group I
    saw last time" (e.g. across a browser restart, where Chrome's own
    group ids are only stable for the session) is Tier 0 bootstrap logic
    that lives above this function, not something create_group decides.
    """
    group_id = str(uuid.uuid4())
    now = now_ms()
    conn.execute(
        """
        INSERT INTO groups (
            id, profile_id, name, color, position,
            manually_positioned, manually_colored, source, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            group_id,
            profile_id,
            group.name,
            group.color,
            group.position,
            int(group.manually_positioned),
            int(group.manually_colored),
            group.source,
            now,
        ),
    )
    conn.commit()
    return group_id


def update_group_position(
    conn: sqlite3.Connection, profile_id: str, group_id: str, position: int, manually_positioned: Optional[bool] = None
) -> None:
    """manually_positioned=None leaves the existing flag untouched -- an
    engine-driven reorder (e.g. recency-based, §5.6) must not accidentally
    clear a Tier 0 flag a prior user correction already set. Pass
    manually_positioned=True explicitly when this call *is* the user's
    correction.
    """
    if manually_positioned is None:
        conn.execute(
            "UPDATE groups SET position = ? WHERE profile_id = ? AND id = ?",
            (position, profile_id, group_id),
        )
    else:
        conn.execute(
            "UPDATE groups SET position = ?, manually_positioned = ? WHERE profile_id = ? AND id = ?",
            (position, int(manually_positioned), profile_id, group_id),
        )
    conn.commit()


def update_group_color(
    conn: sqlite3.Connection, profile_id: str, group_id: str, color: str, manually_colored: Optional[bool] = None
) -> None:
    """Same manually_colored=None convention as update_group_position."""
    if manually_colored is None:
        conn.execute(
            "UPDATE groups SET color = ? WHERE profile_id = ? AND id = ?",
            (color, profile_id, group_id),
        )
    else:
        conn.execute(
            "UPDATE groups SET color = ?, manually_colored = ? WHERE profile_id = ? AND id = ?",
            (color, int(manually_colored), profile_id, group_id),
        )
    conn.commit()


def touch_group_last_focused(conn: sqlite3.Connection, profile_id: str, group_id: str, ts: int) -> None:
    """Bumps last_focused_at forward on a real focus event against one of
    the group's targets -- ordering.py's recency ranking (SPEC.md §5.6)
    reads this. The `ts <` guard means an event that arrives out of order
    (e.g. a delayed/retried send) can never move the timestamp backwards.
    """
    conn.execute(
        """
        UPDATE groups SET last_focused_at = ?
        WHERE profile_id = ? AND id = ? AND (last_focused_at IS NULL OR last_focused_at < ?)
        """,
        (ts, profile_id, group_id, ts),
    )
    conn.commit()


def is_pinned(conn: sqlite3.Connection, profile_id: str, target_id: str) -> bool:
    row = conn.execute(
        "SELECT pinned FROM targets WHERE profile_id = ? AND id = ?", (profile_id, target_id)
    ).fetchone()
    return bool(row and row[0])


def increment_group_reorder_count(conn: sqlite3.Connection, profile_id: str, group_id: str) -> int:
    """Returns the group's reorder_count *after* incrementing -- rules.py
    compares this against a per-user threshold to decide whether this
    particular correction is the one that should freeze the group's
    position (manually_positioned=True), rather than always freezing on
    the first drag.
    """
    conn.execute(
        "UPDATE groups SET reorder_count = reorder_count + 1 WHERE profile_id = ? AND id = ?",
        (profile_id, group_id),
    )
    conn.commit()
    row = conn.execute(
        "SELECT reorder_count FROM groups WHERE profile_id = ? AND id = ?", (profile_id, group_id)
    ).fetchone()
    return row[0] if row else 0


def increment_profile_reorder_total(conn: sqlite3.Connection, profile_id: str) -> int:
    """Returns the profile's total reorder-correction count *after*
    incrementing -- the per-user signal rules.py uses to size how many
    drags a given user needs before a reorder becomes a permanent rule.
    """
    conn.execute(
        "UPDATE profiles SET reorder_correction_total = reorder_correction_total + 1 WHERE id = ?",
        (profile_id,),
    )
    conn.commit()
    row = conn.execute("SELECT reorder_correction_total FROM profiles WHERE id = ?", (profile_id,)).fetchone()
    return row[0] if row else 0


def increment_reopen_bookmark_decline_count(conn: sqlite3.Connection, profile_id: str) -> int:
    """Returns the profile's total reopen->bookmark decline count
    *after* incrementing -- observations.py uses this to raise the
    reopen-count bar for future candidates, per SPEC.md §8.2's "feed it
    back into the rule system so the threshold adjusts."
    """
    conn.execute(
        "UPDATE profiles SET reopen_bookmark_decline_count = reopen_bookmark_decline_count + 1 WHERE id = ?",
        (profile_id,),
    )
    conn.commit()
    row = conn.execute(
        "SELECT reopen_bookmark_decline_count FROM profiles WHERE id = ?", (profile_id,)
    ).fetchone()
    return row[0] if row else 0


def reopen_bookmark_decline_count(conn: sqlite3.Connection, profile_id: str) -> int:
    row = conn.execute("SELECT reopen_bookmark_decline_count FROM profiles WHERE id = ?", (profile_id,)).fetchone()
    return row[0] if row else 0


def set_bookmarked(conn: sqlite3.Connection, profile_id: str, target_id: str, bookmarked: bool) -> None:
    conn.execute(
        "UPDATE targets SET bookmarked = ? WHERE profile_id = ? AND id = ?",
        (int(bookmarked), profile_id, target_id),
    )
    conn.commit()


def visit_count(conn: sqlite3.Connection, profile_id: str, target_id: str) -> int:
    """Total real-focus visit count, raw events plus whatever's already
    been rolled up by rollup.py. Shared by maintenance.py and
    observations.py -- promoted here from maintenance.py's original
    private helper once a second module needed the same query.
    """
    raw = conn.execute(
        "SELECT COUNT(*) FROM events WHERE profile_id = ? AND target_id = ? AND kind = 'focus'",
        (profile_id, target_id),
    ).fetchone()[0]
    rolled_up = conn.execute(
        "SELECT COALESCE(SUM(visit_count), 0) FROM event_daily_rollups WHERE profile_id = ? AND target_id = ?",
        (profile_id, target_id),
    ).fetchone()[0]
    return raw + rolled_up


def get_notification_setting(conn: sqlite3.Connection, profile_id: str, kind: str) -> Optional[bool]:
    """None means "no explicit setting stored" -- observations.py applies
    SPEC.md §8's conservative default (push-enabled only for the two
    named types) rather than this function guessing at a default itself.
    """
    row = conn.execute(
        "SELECT push_enabled FROM notification_settings WHERE profile_id = ? AND kind = ?", (profile_id, kind)
    ).fetchone()
    return bool(row[0]) if row is not None else None


def set_notification_setting(conn: sqlite3.Connection, profile_id: str, kind: str, push_enabled: bool) -> None:
    """SPEC.md §8's "every type individually toggleable off, permanently,
    in one action" -- this is that one action's persistence."""
    conn.execute(
        """
        INSERT INTO notification_settings (profile_id, kind, push_enabled)
        VALUES (?, ?, ?)
        ON CONFLICT(profile_id, kind) DO UPDATE SET push_enabled = excluded.push_enabled
        """,
        (profile_id, kind, int(push_enabled)),
    )
    conn.commit()


def get_notification_rate_limit(conn: sqlite3.Connection, profile_id: str) -> Optional[int]:
    """None means "no explicit limit stored" -- observations.py applies
    its own default rather than this function guessing at one, same
    convention as get_notification_setting above."""
    row = conn.execute(
        "SELECT max_per_day FROM notification_rate_limit WHERE profile_id = ?", (profile_id,)
    ).fetchone()
    return row[0] if row is not None else None


def set_notification_rate_limit(conn: sqlite3.Connection, profile_id: str, max_per_day: int) -> None:
    """SPEC.md §8's "hard global rate limit... user-adjustable.\""""
    conn.execute(
        """
        INSERT INTO notification_rate_limit (profile_id, max_per_day)
        VALUES (?, ?)
        ON CONFLICT(profile_id) DO UPDATE SET max_per_day = excluded.max_per_day
        """,
        (profile_id, max_per_day),
    )
    conn.commit()


def list_groups(conn: sqlite3.Connection, profile_id: str) -> list[sqlite3.Row]:
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT * FROM groups WHERE profile_id = ? ORDER BY position ASC", (profile_id,)
    ).fetchall()
    conn.row_factory = None
    return rows


def find_user_group_by_name(conn: sqlite3.Connection, profile_id: str, name: str) -> Optional[str]:
    """Matches a Tier 0 bootstrap group to a previously-seen one by name.

    Honest limitation: Chrome's own tab group ids are session-local and
    reset on every browser restart, so there is no stable identity to
    match against across sessions -- name is the best available proxy.
    Renaming a group in Chrome will be treated as a new group rather than
    a rename of the old one. Acceptable for a first pass; revisit if this
    proves wrong in practice.
    """
    row = conn.execute(
        "SELECT id FROM groups WHERE profile_id = ? AND source = 'user' AND name = ?",
        (profile_id, name),
    ).fetchone()
    return row[0] if row else None


def set_target_group(
    conn: sqlite3.Connection, profile_id: str, target_id: str, group_id: str, manually_grouped: bool = True
) -> None:
    conn.execute(
        "UPDATE targets SET group_id = ?, manually_grouped = ? WHERE profile_id = ? AND id = ?",
        (group_id, int(manually_grouped), profile_id, target_id),
    )
    conn.commit()


def find_rule(conn: sqlite3.Connection, profile_id: str, kind: str, pattern: str) -> Optional[str]:
    row = conn.execute(
        "SELECT action FROM rules WHERE profile_id = ? AND kind = ? AND pattern = ?",
        (profile_id, kind, pattern),
    ).fetchone()
    return row[0] if row else None


def upsert_rule(conn: sqlite3.Connection, profile_id: str, kind: str, pattern: str, action: str, source: str) -> str:
    """Most recent correction wins for a given (kind, pattern) -- e.g. if
    a domain gets corrected to a different group later, that replaces the
    old rule rather than leaving two conflicting ones. No unique index
    backs this; the check-then-write is done in application code since
    `rules` has no natural uniqueness constraint in the schema.
    """
    existing_id = conn.execute(
        "SELECT id FROM rules WHERE profile_id = ? AND kind = ? AND pattern = ?",
        (profile_id, kind, pattern),
    ).fetchone()

    if existing_id:
        rule_id = existing_id[0]
        conn.execute("UPDATE rules SET action = ?, source = ? WHERE id = ?", (action, source, rule_id))
    else:
        rule_id = str(uuid.uuid4())
        conn.execute(
            "INSERT INTO rules (id, profile_id, kind, pattern, action, source, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (rule_id, profile_id, kind, pattern, action, source, now_ms()),
        )
    conn.commit()
    return rule_id


def list_rules(conn: sqlite3.Connection, profile_id: str, kind: str) -> list[sqlite3.Row]:
    """All rules of one kind for a profile -- unlike find_rule (one
    exact pattern lookup), this is for enumerating every learned rule
    of a kind, e.g. ledger.py listing every domain_group rule that
    exists, not just checking one specific domain.
    """
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT * FROM rules WHERE profile_id = ? AND kind = ? ORDER BY created_at ASC", (profile_id, kind)
    ).fetchall()
    conn.row_factory = None
    return rows


def delete_rule(conn: sqlite3.Connection, profile_id: str, kind: str, pattern: str) -> None:
    conn.execute(
        "DELETE FROM rules WHERE profile_id = ? AND kind = ? AND pattern = ?", (profile_id, kind, pattern)
    )
    conn.commit()
