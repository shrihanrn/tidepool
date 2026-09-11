//! SQLite schema and access layer. One file per profile, per SPEC.md §4.
//!
//! `event_daily_rollups` is not in SPEC.md §4.1 verbatim — the spec (§4.2)
//! describes rolling old events into "daily aggregates per target_id
//! (focus seconds, visit count)" without pinning down the exact shape.
//! This is that shape, kept as narrow as the spec's own description.

use rusqlite::{params, Connection, OptionalExtension};
use std::path::{Path, PathBuf};
use std::time::{SystemTime, UNIX_EPOCH};

const DAY_MS: i64 = 24 * 60 * 60 * 1000;
const RETENTION_DAYS: i64 = 30;

pub fn now_ms() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .expect("system clock is before the unix epoch")
        .as_millis() as i64
}

/// Platform data directory per SPEC.md §4:
/// macOS: ~/Library/Application Support/Tidepool/
/// Windows: %APPDATA%\Tidepool\
pub fn data_dir() -> PathBuf {
    dirs::data_dir()
        .expect("could not resolve platform data directory")
        .join("Tidepool")
}

pub fn db_path(profile_id: &str) -> PathBuf {
    data_dir().join(format!("{profile_id}.sqlite3"))
}

/// The default profile is a UUID cached on disk the first time anything
/// runs, so the GUI app and the native messaging host (two separate
/// processes) agree on which profile they're both writing into, with no
/// account/login system involved.
pub fn default_profile_id() -> std::io::Result<String> {
    let dir = data_dir();
    std::fs::create_dir_all(&dir)?;
    let marker = dir.join("default_profile_id");
    if let Ok(existing) = std::fs::read_to_string(&marker) {
        let trimmed = existing.trim().to_string();
        if !trimmed.is_empty() {
            return Ok(trimmed);
        }
    }
    let id = uuid::Uuid::new_v4().to_string();
    std::fs::write(&marker, &id)?;
    Ok(id)
}

/// Open (creating if needed) the SQLite file for a profile and run
/// migrations. Safe to call every time a process starts — all statements
/// are idempotent.
pub fn open(profile_id: &str) -> rusqlite::Result<Connection> {
    let path = db_path(profile_id);
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent).map_err(|e| {
            rusqlite::Error::SqliteFailure(
                rusqlite::ffi::Error::new(rusqlite::ffi::SQLITE_CANTOPEN),
                Some(e.to_string()),
            )
        })?;
    }
    let conn = open_at(&path)?;
    migrate(&conn, profile_id)?;
    Ok(conn)
}

/// Same as `open`, but at an explicit path — used by tests (in-memory /
/// tempdir) so they don't touch the real platform data directory.
pub fn open_at(path: &Path) -> rusqlite::Result<Connection> {
    let conn = Connection::open(path)?;
    conn.pragma_update(None, "journal_mode", "WAL")?;
    conn.pragma_update(None, "foreign_keys", "ON")?;
    Ok(conn)
}

pub fn migrate(conn: &Connection, profile_id: &str) -> rusqlite::Result<()> {
    conn.execute_batch(
        "
        CREATE TABLE IF NOT EXISTS profiles (
            id TEXT PRIMARY KEY,
            created_at INTEGER NOT NULL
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
            window_id TEXT
        );
        CREATE TABLE IF NOT EXISTS session_members (
            session_id TEXT NOT NULL REFERENCES sessions(id),
            target_id TEXT NOT NULL REFERENCES targets(id),
            focus_ms INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (session_id, target_id)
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
        ",
    )?;

    conn.execute(
        "INSERT OR IGNORE INTO profiles (id, created_at) VALUES (?1, ?2)",
        params![profile_id, now_ms()],
    )?;

    Ok(())
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TargetKind {
    Tab,
    App,
    File,
}

impl TargetKind {
    fn as_str(self) -> &'static str {
        match self {
            TargetKind::Tab => "tab",
            TargetKind::App => "app",
            TargetKind::File => "file",
        }
    }
}

/// Fields needed to identify/create a target. Which of url_hash /
/// app_bundle_id / file_path_hash is set depends on `kind` — see the
/// partial unique indexes in the schema.
pub struct TargetInput<'a> {
    pub kind: TargetKind,
    pub url_hash: Option<&'a str>,
    pub domain: Option<&'a str>,
    pub app_bundle_id: Option<&'a str>,
    pub file_path_hash: Option<&'a str>,
    pub owning_app_bundle_id: Option<&'a str>,
    pub title: &'a str,
    pub pinned: bool,
}

/// Insert a target if it's new (by the natural key for its kind), or
/// touch `last_seen`/`title` if it already exists. Returns the target id.
///
/// This intentionally does not implement the Tier 0/eviction rules from
/// SPEC.md §5 -- that's engine scoring logic that reads this data, not
/// data capture. Step 1 is proving events land in a row.
pub fn upsert_target(conn: &Connection, profile_id: &str, input: &TargetInput) -> rusqlite::Result<String> {
    let natural_key: Option<&str> = match input.kind {
        TargetKind::Tab => input.url_hash,
        TargetKind::App => input.app_bundle_id,
        TargetKind::File => input.file_path_hash,
    };

    let existing_id: Option<String> = match input.kind {
        TargetKind::Tab => conn
            .query_row(
                "SELECT id FROM targets WHERE profile_id = ?1 AND kind = 'tab' AND url_hash = ?2",
                params![profile_id, natural_key],
                |row| row.get(0),
            )
            .optional()?,
        TargetKind::App => conn
            .query_row(
                "SELECT id FROM targets WHERE profile_id = ?1 AND kind = 'app' AND app_bundle_id = ?2",
                params![profile_id, natural_key],
                |row| row.get(0),
            )
            .optional()?,
        TargetKind::File => conn
            .query_row(
                "SELECT id FROM targets WHERE profile_id = ?1 AND kind = 'file' AND file_path_hash = ?2",
                params![profile_id, natural_key],
                |row| row.get(0),
            )
            .optional()?,
    };

    let now = now_ms();

    if let Some(id) = existing_id {
        conn.execute(
            "UPDATE targets SET title = ?1, last_seen = ?2, pinned = ?3 WHERE id = ?4",
            params![input.title, now, input.pinned as i64, id],
        )?;
        return Ok(id);
    }

    let id = uuid::Uuid::new_v4().to_string();
    conn.execute(
        "INSERT INTO targets (
            id, profile_id, kind, url_hash, domain, app_bundle_id,
            file_path_hash, owning_app_bundle_id, title, pinned,
            first_seen, last_seen
        ) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?11)",
        params![
            id,
            profile_id,
            input.kind.as_str(),
            input.url_hash,
            input.domain,
            input.app_bundle_id,
            input.file_path_hash,
            input.owning_app_bundle_id,
            input.title,
            input.pinned as i64,
            now,
        ],
    )?;
    Ok(id)
}

pub fn insert_event(
    conn: &Connection,
    profile_id: &str,
    target_id: &str,
    kind: &str,
    ts: i64,
    duration_ms: Option<i64>,
) -> rusqlite::Result<()> {
    conn.execute(
        "INSERT INTO events (profile_id, target_id, kind, ts, duration_ms) VALUES (?1, ?2, ?3, ?4, ?5)",
        params![profile_id, target_id, kind, ts, duration_ms],
    )?;
    Ok(())
}

#[derive(Debug, Default, PartialEq, Eq)]
pub struct RollupStats {
    pub day_buckets_touched: usize,
    pub events_deleted: usize,
}

/// SPEC.md §4.2: keep raw `events` for 30 days, roll anything older into
/// daily aggregates per target_id (focus seconds, visit count), then
/// delete the raw rows. Safe to call repeatedly (e.g. hourly) -- rows
/// already rolled up are gone, so nothing double-counts.
pub fn run_rollup(conn: &mut Connection, profile_id: &str, now_ms: i64) -> rusqlite::Result<RollupStats> {
    let cutoff = now_ms - RETENTION_DAYS * DAY_MS;

    let tx = conn.transaction()?;
    let mut stats = RollupStats::default();

    {
        let mut stmt = tx.prepare(
            "SELECT target_id, ts / ?1 AS day, SUM(COALESCE(duration_ms, 0)) AS focus_ms, COUNT(*) AS visit_count
             FROM events
             WHERE profile_id = ?2 AND ts < ?3
             GROUP BY target_id, day",
        )?;
        let mut rows = stmt.query(params![DAY_MS, profile_id, cutoff])?;

        while let Some(row) = rows.next()? {
            let target_id: String = row.get(0)?;
            let day: i64 = row.get(1)?;
            let focus_ms: i64 = row.get(2)?;
            let visit_count: i64 = row.get(3)?;

            tx.execute(
                "INSERT INTO event_daily_rollups (profile_id, target_id, day, focus_ms, visit_count)
                 VALUES (?1, ?2, ?3, ?4, ?5)
                 ON CONFLICT(profile_id, target_id, day)
                 DO UPDATE SET
                    focus_ms = focus_ms + excluded.focus_ms,
                    visit_count = visit_count + excluded.visit_count",
                params![profile_id, target_id, day, focus_ms, visit_count],
            )?;
            stats.day_buckets_touched += 1;
        }
    }

    stats.events_deleted = tx.execute(
        "DELETE FROM events WHERE profile_id = ?1 AND ts < ?2",
        params![profile_id, cutoff],
    )?;

    tx.commit()?;
    Ok(stats)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn test_db() -> Connection {
        let conn = Connection::open_in_memory().unwrap();
        migrate(&conn, "test-profile").unwrap();
        conn
    }

    #[test]
    fn upsert_target_reuses_row_for_same_url() {
        let conn = test_db();
        let input = TargetInput {
            kind: TargetKind::Tab,
            url_hash: Some("hash-a"),
            domain: Some("example.com"),
            app_bundle_id: None,
            file_path_hash: None,
            owning_app_bundle_id: None,
            title: "Example",
            pinned: false,
        };
        let id1 = upsert_target(&conn, "test-profile", &input).unwrap();
        let id2 = upsert_target(&conn, "test-profile", &input).unwrap();
        assert_eq!(id1, id2);

        let count: i64 = conn
            .query_row("SELECT COUNT(*) FROM targets", [], |r| r.get(0))
            .unwrap();
        assert_eq!(count, 1);
    }

    #[test]
    fn rollup_aggregates_old_events_and_deletes_raw_rows() {
        let mut conn = test_db();
        let target = upsert_target(
            &conn,
            "test-profile",
            &TargetInput {
                kind: TargetKind::Tab,
                url_hash: Some("hash-b"),
                domain: Some("example.com"),
                app_bundle_id: None,
                file_path_hash: None,
                owning_app_bundle_id: None,
                title: "Example",
                pinned: false,
            },
        )
        .unwrap();

        let now = now_ms();
        let old_ts = now - 40 * DAY_MS; // outside the 30-day window
        let recent_ts = now - 1 * DAY_MS; // inside the window

        // Two old events on the same day bucket -> should collapse into one aggregate row.
        insert_event(&conn, "test-profile", &target, "focus", old_ts, Some(5_000)).unwrap();
        insert_event(&conn, "test-profile", &target, "focus", old_ts + 1_000, Some(2_000)).unwrap();
        // One recent event -> should survive untouched.
        insert_event(&conn, "test-profile", &target, "focus", recent_ts, Some(1_000)).unwrap();

        let stats = run_rollup(&mut conn, "test-profile", now).unwrap();
        assert_eq!(stats.day_buckets_touched, 1);
        assert_eq!(stats.events_deleted, 2);

        let remaining: i64 = conn
            .query_row("SELECT COUNT(*) FROM events", [], |r| r.get(0))
            .unwrap();
        assert_eq!(remaining, 1, "the recent event should not be deleted");

        let (focus_ms, visit_count): (i64, i64) = conn
            .query_row(
                "SELECT focus_ms, visit_count FROM event_daily_rollups WHERE target_id = ?1",
                params![target],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .unwrap();
        assert_eq!(focus_ms, 7_000);
        assert_eq!(visit_count, 2);
    }

    #[test]
    fn rollup_is_idempotent_on_repeated_calls() {
        let mut conn = test_db();
        let target = upsert_target(
            &conn,
            "test-profile",
            &TargetInput {
                kind: TargetKind::App,
                url_hash: None,
                domain: None,
                app_bundle_id: Some("com.example.app"),
                file_path_hash: None,
                owning_app_bundle_id: None,
                title: "Example App",
                pinned: false,
            },
        )
        .unwrap();

        let now = now_ms();
        let old_ts = now - 40 * DAY_MS;
        insert_event(&conn, "test-profile", &target, "focus", old_ts, Some(3_000)).unwrap();

        let first = run_rollup(&mut conn, "test-profile", now).unwrap();
        assert_eq!(first.events_deleted, 1);

        // Nothing left to roll up -- a second call should be a no-op, not double-count.
        let second = run_rollup(&mut conn, "test-profile", now).unwrap();
        assert_eq!(second.events_deleted, 0);
        assert_eq!(second.day_buckets_touched, 0);

        let (focus_ms, visit_count): (i64, i64) = conn
            .query_row(
                "SELECT focus_ms, visit_count FROM event_daily_rollups WHERE target_id = ?1",
                params![target],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .unwrap();
        assert_eq!(focus_ms, 3_000);
        assert_eq!(visit_count, 1);
    }
}
