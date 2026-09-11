use tidepool_engine::storage;

// Learn more about Tauri commands at https://tauri.app/develop/calling-rust/
#[tauri::command]
fn greet(name: &str) -> String {
    format!("Hello, {}! You've been greeted from Rust!", name)
}

/// Runs the SPEC.md §4.2 rollup job once at startup, then on a repeating
/// interval. Rollup is idempotent (see engine::storage tests) so an
/// hourly cadence is just "don't let raw events pile up for days," not a
/// precision requirement.
fn spawn_rollup_loop(profile_id: String) {
    std::thread::spawn(move || loop {
        match storage::open(&profile_id) {
            Ok(mut conn) => match storage::run_rollup(&mut conn, &profile_id, storage::now_ms()) {
                Ok(stats) => {
                    if stats.events_deleted > 0 {
                        println!(
                            "tidepool: rollup collapsed {} old events into {} day-buckets",
                            stats.events_deleted, stats.day_buckets_touched
                        );
                    }
                }
                Err(e) => eprintln!("tidepool: rollup failed: {e}"),
            },
            Err(e) => eprintln!("tidepool: could not open db for rollup: {e}"),
        }
        std::thread::sleep(std::time::Duration::from_secs(60 * 60));
    });
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    let profile_id = storage::default_profile_id().expect("failed to resolve default profile id");
    storage::open(&profile_id).expect("failed to open/migrate db on startup");
    spawn_rollup_loop(profile_id);

    tauri::Builder::default()
        .plugin(tauri_plugin_opener::init())
        .invoke_handler(tauri::generate_handler![greet])
        .run(tauri::generate_context!())
        .expect("error while running tauri application");
}
