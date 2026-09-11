//! The native messaging bridge from SPEC.md §7.
//!
//! Chrome spawns this binary as a subprocess when the extension calls
//! `chrome.runtime.connectNative(...)`, and talks to it over stdin/stdout
//! using Chrome's native messaging protocol: each message is a 4-byte
//! length header (native byte order) followed by that many bytes of
//! UTF-8 JSON. This is a real Chrome API constraint, not a style choice --
//! SPEC.md §7 describes "newline-delimited JSON" as a starting proposal
//! and explicitly marks the exact framing as OPEN pending real API
//! constraints, so this implements what Chrome actually requires instead.
//!
//! Per SPEC.md §7's non-negotiable principle: this process never decides
//! anything. It reports events into storage and acks. Grouping decisions,
//! scoring, and clustering are engine logic that runs elsewhere, later.

use serde::Deserialize;
use std::io::{self, Read, Write};
use tidepool_engine::{hash, storage};

#[derive(Deserialize)]
#[serde(tag = "type", rename_all = "snake_case")]
enum IncomingMessage {
    Event {
        kind: String,
        target: IncomingTarget,
        ts: i64,
        duration_ms: Option<i64>,
    },
    RequestOrganize,
    Correction {
        action: String,
        target_id: String,
        // Not read yet -- corrections don't become rules (SPEC.md §5.1
        // Tier 1) until that engine logic exists. Kept in the message
        // shape now so the extension side doesn't need to change later.
        #[allow(dead_code)]
        from_group: Option<String>,
        #[allow(dead_code)]
        to_group: Option<String>,
    },
}

#[derive(Deserialize)]
struct IncomingTarget {
    kind: String, // "tab" | "app" | "file"
    url: Option<String>,
    title: String,
    pinned: Option<bool>,
    app_bundle_id: Option<String>,
    file_path: Option<String>,
}

fn read_message(stdin: &mut impl Read) -> io::Result<Option<Vec<u8>>> {
    let mut len_buf = [0u8; 4];
    match stdin.read_exact(&mut len_buf) {
        Ok(()) => {}
        // Chrome closes stdin when the extension disconnects the port --
        // that's a normal shutdown, not an error.
        Err(e) if e.kind() == io::ErrorKind::UnexpectedEof => return Ok(None),
        Err(e) => return Err(e),
    }
    let len = u32::from_ne_bytes(len_buf) as usize;
    let mut buf = vec![0u8; len];
    stdin.read_exact(&mut buf)?;
    Ok(Some(buf))
}

fn write_message(stdout: &mut impl Write, value: &serde_json::Value) -> io::Result<()> {
    let bytes = serde_json::to_vec(value)?;
    stdout.write_all(&(bytes.len() as u32).to_ne_bytes())?;
    stdout.write_all(&bytes)?;
    stdout.flush()
}

/// Builds the target-identity fields for `upsert_target`, hashing
/// url/file_path per SPEC.md §4.1 rather than storing them raw.
fn resolve_target<'a>(
    incoming: &'a IncomingTarget,
    url_hash: &'a mut Option<String>,
    domain: &'a mut Option<String>,
    file_path_hash: &'a mut Option<String>,
) -> Result<storage::TargetKind, String> {
    match incoming.kind.as_str() {
        "tab" => {
            let url = incoming
                .url
                .as_deref()
                .ok_or("tab target missing url")?;
            *url_hash = Some(hash::sha256_hex(&hash::normalize_url(url)));
            *domain = hash::url_domain(url);
            Ok(storage::TargetKind::Tab)
        }
        "app" => {
            if incoming.app_bundle_id.is_none() {
                return Err("app target missing app_bundle_id".to_string());
            }
            Ok(storage::TargetKind::App)
        }
        "file" => {
            let path = incoming
                .file_path
                .as_deref()
                .ok_or("file target missing file_path")?;
            *file_path_hash = Some(hash::sha256_hex(path));
            Ok(storage::TargetKind::File)
        }
        other => Err(format!("unknown target kind: {other}")),
    }
}

fn handle_event(
    conn: &rusqlite::Connection,
    profile_id: &str,
    kind: &str,
    target: &IncomingTarget,
    ts: i64,
    duration_ms: Option<i64>,
) -> serde_json::Value {
    let mut url_hash = None;
    let mut domain = None;
    let mut file_path_hash = None;

    let target_kind = match resolve_target(target, &mut url_hash, &mut domain, &mut file_path_hash) {
        Ok(k) => k,
        Err(msg) => return serde_json::json!({ "type": "error", "message": msg }),
    };

    let input = storage::TargetInput {
        kind: target_kind,
        url_hash: url_hash.as_deref(),
        domain: domain.as_deref(),
        app_bundle_id: target.app_bundle_id.as_deref(),
        file_path_hash: file_path_hash.as_deref(),
        owning_app_bundle_id: None,
        title: &target.title,
        pinned: target.pinned.unwrap_or(false),
    };

    let target_id = match storage::upsert_target(conn, profile_id, &input) {
        Ok(id) => id,
        Err(e) => return serde_json::json!({ "type": "error", "message": e.to_string() }),
    };

    if let Err(e) = storage::insert_event(conn, profile_id, &target_id, kind, ts, duration_ms) {
        return serde_json::json!({ "type": "error", "message": e.to_string() });
    }

    serde_json::json!({ "type": "ack", "target_id": target_id })
}

fn main() {
    let profile_id = storage::default_profile_id().expect("failed to resolve default profile id");
    let conn = storage::open(&profile_id).expect("failed to open/migrate db");

    let stdin = io::stdin();
    let mut stdin_lock = stdin.lock();
    let stdout = io::stdout();
    let mut stdout_lock = stdout.lock();

    eprintln!("tidepool-native-host: connected, profile {profile_id}");

    loop {
        let raw = match read_message(&mut stdin_lock) {
            Ok(Some(bytes)) => bytes,
            Ok(None) => {
                eprintln!("tidepool-native-host: stdin closed, exiting");
                break;
            }
            Err(e) => {
                eprintln!("tidepool-native-host: read error: {e}");
                break;
            }
        };

        let parsed: Result<IncomingMessage, _> = serde_json::from_slice(&raw);
        let response = match parsed {
            Ok(IncomingMessage::Event { kind, target, ts, duration_ms }) => {
                handle_event(&conn, &profile_id, &kind, &target, ts, duration_ms)
            }
            Ok(IncomingMessage::RequestOrganize) => {
                // Organize logic (SPEC.md §5) doesn't exist yet -- Step 1
                // is proving events land in storage, not grouping them.
                serde_json::json!({ "type": "error", "message": "organize not implemented yet" })
            }
            Ok(IncomingMessage::Correction { action, target_id, .. }) => {
                // Corrections-as-rules (SPEC.md §5.1 Tier 1) is engine
                // logic that doesn't exist yet either -- ack so the
                // extension knows the message was received.
                eprintln!("tidepool-native-host: received correction '{action}' for {target_id}, not yet persisted as a rule");
                serde_json::json!({ "type": "ack" })
            }
            Err(e) => serde_json::json!({ "type": "error", "message": format!("bad message: {e}") }),
        };

        if let Err(e) = write_message(&mut stdout_lock, &response) {
            eprintln!("tidepool-native-host: write error: {e}");
            break;
        }
    }
}
