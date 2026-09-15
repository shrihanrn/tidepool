use std::io::{BufRead, BufReader, Write};
use std::net::TcpStream;
use std::path::PathBuf;
use std::process::{Command, Stdio};

// Two independent, platform-specific sensor implementations (see
// CLAUDE.md's "Who's building what") -- Windows keeps its existing
// `app_sensor.rs` unchanged; macOS lives in its own file so neither
// cofounder's track has to touch the other's code.
#[cfg(windows)]
mod app_sensor;
#[cfg(target_os = "macos")]
#[path = "app_sensor_macos.rs"]
mod app_sensor;

// Learn more about Tauri commands at https://tauri.app/develop/calling-rust/
#[tauri::command]
fn greet(name: &str) -> String {
    format!("Hello, {}! You've been greeted from Rust!", name)
}

// ----------------------------------------------------------------------------
// The session-restore overlay (SPEC.md §10 + the "restore as a cluster"
// idea from this session -- see CLAUDE.md). Real OS docks/taskbars have no
// concept of one icon representing a bundle of unrelated windows/apps, so
// this is a Tidepool-drawn overlay panel instead of an actual native dock
// fusion -- these are the Tauri commands it calls into.
//
// A third deliberate duplicate of the small TCP EngineClient pattern
// already in app_sensor.rs/app_sensor_macos.rs, same reasoning as those
// two: no shared module between any of these files, and this is the only
// piece of this crate that needs to be a peer *GUI* client of the engine
// (the other two are the sensor threads). This runs directly on the Tauri
// command-invocation thread -- each call is one request/response over a
// fresh connection, no long-lived state to manage across invocations.
// ----------------------------------------------------------------------------

const ENGINE_HOST: &str = "127.0.0.1";
const ENGINE_PORT: u16 = 47823;

fn engine_request(value: &serde_json::Value) -> Result<serde_json::Value, String> {
    let stream = TcpStream::connect((ENGINE_HOST, ENGINE_PORT))
        .map_err(|e| format!("tidepool engine not running: {e}"))?;
    let mut write_stream = stream.try_clone().map_err(|e| e.to_string())?;
    let mut reader = BufReader::new(stream);

    let mut line = serde_json::to_string(value).map_err(|e| e.to_string())?;
    line.push('\n');
    write_stream.write_all(line.as_bytes()).map_err(|e| e.to_string())?;
    write_stream.flush().map_err(|e| e.to_string())?;

    let mut response_line = String::new();
    let n = reader.read_line(&mut response_line).map_err(|e| e.to_string())?;
    if n == 0 {
        return Err("engine closed the connection".to_string());
    }
    serde_json::from_str(&response_line).map_err(|e| e.to_string())
}

/// One name across both platforms for what `app_sensor.rs`'s
/// `relaunch_app_by_identity` (Windows) and `app_sensor_macos.rs`'s
/// `relaunch_app_by_bundle_id` (macOS) each do -- the two kept their own
/// names since each was built independently against its own platform's
/// identity convention (see those functions' doc comments), so this is
/// just a thin cfg-dispatch, not a reimplementation.
fn relaunch_app(identity: &str) -> Result<(), String> {
    #[cfg(windows)]
    {
        app_sensor::relaunch_app_by_identity(identity)
    }
    #[cfg(target_os = "macos")]
    {
        app_sensor::relaunch_app_by_bundle_id(identity)
    }
    #[cfg(not(any(windows, target_os = "macos")))]
    {
        let _ = identity;
        Err("app relaunch is not implemented on this platform".to_string())
    }
}

/// Same cfg-dispatch for graceful quit -- unlike relaunch, both
/// platforms happened to name this function identically
/// (`request_graceful_quit(identity) -> Result<usize, String>`), so this
/// wrapper only exists to give delete_session_cluster one call site that
/// compiles on a platform that has neither sensor module built (the
/// `#[cfg(any(windows, target_os = "macos"))]` case covered above).
fn graceful_quit(identity: &str) -> Result<usize, String> {
    #[cfg(any(windows, target_os = "macos"))]
    {
        app_sensor::request_graceful_quit(identity)
    }
    #[cfg(not(any(windows, target_os = "macos")))]
    {
        let _ = identity;
        Err("app quit is not implemented on this platform".to_string())
    }
}

#[tauri::command]
fn list_session_clusters() -> Result<serde_json::Value, String> {
    engine_request(&serde_json::json!({"type": "request_sessions"}))
}

/// Fetches the session's restore plan, relaunches every app in it
/// in-process (this binary already owns the native relaunch
/// mechanism -- no bridge round trip needed for that half), then queues
/// a `restore` session command for `extension/background.js` to pick up
/// on its next poll and open the tabs into a new Chrome window -- the
/// only thing this process *can't* do itself, since it has no direct
/// channel to the browser (see CLAUDE.md's architecture diagram: the
/// extension and this GUI app only ever talk to each other through the
/// engine, never directly).
#[tauri::command]
fn restore_session_cluster(session_id: String) -> Result<serde_json::Value, String> {
    let plan = engine_request(&serde_json::json!({
        "type": "request_session_restore",
        "session_id": session_id,
    }))?;

    let mut relaunch_errors: Vec<String> = Vec::new();
    if let Some(apps) = plan.get("apps").and_then(|a| a.as_array()) {
        for app in apps {
            if let Some(identity) = app.get("app_bundle_id").and_then(|v| v.as_str()) {
                if let Err(e) = relaunch_app(identity) {
                    relaunch_errors.push(format!("{identity}: {e}"));
                }
            }
        }
    }

    engine_request(&serde_json::json!({
        "type": "queue_session_command",
        "session_id": session_id,
        "action": "restore",
    }))?;

    Ok(serde_json::json!({"plan": plan, "relaunch_errors": relaunch_errors}))
}

/// The overlay's "delete cluster" action -- tears the whole session
/// down: gracefully quits every app in it (never a force-quit, same
/// hard requirement as every other quit path in this project) and
/// queues a `delete` session command for the extension to close the
/// matching Chrome window (`sessions.window_id`, set by the extension
/// the first time it restores this session).
#[tauri::command]
fn delete_session_cluster(session_id: String) -> Result<serde_json::Value, String> {
    let plan = engine_request(&serde_json::json!({
        "type": "request_session_restore",
        "session_id": session_id,
    }))?;

    let mut quit_errors: Vec<String> = Vec::new();
    if let Some(apps) = plan.get("apps").and_then(|a| a.as_array()) {
        for app in apps {
            if let Some(identity) = app.get("app_bundle_id").and_then(|v| v.as_str()) {
                if let Err(e) = graceful_quit(identity) {
                    quit_errors.push(format!("{identity}: {e}"));
                }
            }
        }
    }

    engine_request(&serde_json::json!({
        "type": "queue_session_command",
        "session_id": session_id,
        "action": "delete",
    }))?;

    Ok(serde_json::json!({"quit_errors": quit_errors}))
}

/// Per MIGRATION-python-engine.md §2.1, the Tauri GUI app owns spawning
/// and supervising the engine process -- it no longer touches SQLite or
/// the rollup job directly itself (both moved into the Python engine,
/// which is the sole owner of storage now).
///
/// Dev-mode only: this assumes `engine/` sits at `../../engine` relative
/// to this crate (true when run via `cargo run`/`tauri dev` from
/// `app/src-tauri`, which is where cargo sets the working directory by
/// default) and that a `python3` capable of running the engine's
/// stdlib-only code is on PATH. Freezing the engine into a bundled
/// sidecar binary (§2.2) is explicitly an OPEN packaging step, not
/// resolved here -- this is the simplest thing that actually runs it
/// today, not the final shipping mechanism.
fn spawn_engine() {
    let engine_dir: PathBuf = PathBuf::from("../../engine");

    std::thread::spawn(move || {
        let mut child = match Command::new("python3")
            .arg("-m")
            .arg("tidepool_engine.main")
            .current_dir(&engine_dir)
            .stdout(Stdio::inherit())
            .stderr(Stdio::inherit())
            .spawn()
        {
            Ok(child) => child,
            Err(e) => {
                eprintln!(
                    "tidepool: failed to spawn the engine process (python3 -m tidepool_engine.main in {}): {e}. \
                     The app will still open, but nothing will be observed or persisted until the engine is running.",
                    engine_dir.display()
                );
                return;
            }
        };

        match child.wait() {
            Ok(status) => eprintln!("tidepool: engine process exited with {status}"),
            Err(e) => eprintln!("tidepool: failed to wait on engine process: {e}"),
        }
    });
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    spawn_engine();
    #[cfg(any(windows, target_os = "macos"))]
    app_sensor::spawn();

    tauri::Builder::default()
        .plugin(tauri_plugin_opener::init())
        .invoke_handler(tauri::generate_handler![
            greet,
            list_session_clusters,
            restore_session_cluster,
            delete_session_cluster
        ])
        .run(tauri::generate_context!())
        .expect("error while running tauri application");
}
