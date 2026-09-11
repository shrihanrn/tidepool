//! Debug CLI for the storage layer. Not part of the shipped product --
//! this exists so the schema and rollup job can be exercised by hand
//! (`cargo run -- init`, `cargo run -- rollup`) without the full Tauri
//! app or a browser attached.

use tidepool_engine::storage;

fn main() {
    let command = std::env::args().nth(1).unwrap_or_default();
    let profile_id = storage::default_profile_id().expect("failed to resolve default profile id");

    match command.as_str() {
        "init" => {
            let conn = storage::open(&profile_id).expect("failed to open/migrate db");
            println!("profile:  {profile_id}");
            println!("db path:  {}", storage::db_path(&profile_id).display());
            drop(conn);
        }
        "rollup" => {
            let mut conn = storage::open(&profile_id).expect("failed to open/migrate db");
            let stats = storage::run_rollup(&mut conn, &profile_id, storage::now_ms())
                .expect("rollup failed");
            println!("profile:            {profile_id}");
            println!("day buckets touched: {}", stats.day_buckets_touched);
            println!("raw events deleted:  {}", stats.events_deleted);
        }
        _ => {
            eprintln!("usage: tidepool-engine <init|rollup>");
            std::process::exit(1);
        }
    }
}
