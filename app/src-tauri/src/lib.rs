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
        .invoke_handler(tauri::generate_handler![greet])
        .run(tauri::generate_context!())
        .expect("error while running tauri application");
}
