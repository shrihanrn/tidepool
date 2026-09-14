"""Entrypoint spawned by the Rust shell (migration doc §2.1: the Tauri
GUI app owns spawning and supervising this process). Opens the single
SQLite connection this whole process shares, runs the §4.2 rollup job
and §8 observation detection on startup and hourly thereafter, and
serves the bridge-2 socket (§2.3) for both Rust processes to connect to.

Dev-mode invocation for now: `python3 -m tidepool_engine.main`. Freezing
this into a standalone executable (PyInstaller/Nuitka, migration doc
§2.2) is an explicitly OPEN packaging step, not done here.
"""

from __future__ import annotations

import asyncio
import sys

from . import bridge, db, embeddings, observations, rollup

# Shorter than the hourly rollup/observations cadence -- clustering
# benefits from fresher embeddings, and the pending queue is normally
# small (bounded by how many tabs got real focus time since the last
# pass), so a more frequent check is cheap. Starting guess, same spirit
# as every other interval constant in this engine.
EMBEDDINGS_LOOP_INTERVAL_S = 5 * 60


async def _rollup_loop(conn, profile_id: str) -> None:
    while True:
        try:
            stats = rollup.run_rollup(conn, profile_id, db.now_ms())
            if stats.events_deleted:
                print(
                    f"tidepool-engine: rollup collapsed {stats.events_deleted} old events "
                    f"into {stats.day_buckets_touched} day-buckets",
                    file=sys.stderr,
                )
        except Exception as e:  # noqa: BLE001 -- must not kill the loop
            print(f"tidepool-engine: rollup failed: {e}", file=sys.stderr)
        await asyncio.sleep(60 * 60)


async def _observations_loop(conn, profile_id: str) -> None:
    """SPEC.md §8: observation detection is a periodic scan, not
    triggered by any single request -- same hourly cadence as the
    rollup job, run as its own loop rather than folded into
    _rollup_loop since the two are conceptually unrelated jobs that
    just happen to share a cadence.
    """
    while True:
        try:
            now_ms = db.now_ms()
            created_count = len(observations.create_pending_observations(conn, profile_id, now_ms))
            if observations.create_context_split_observation(conn, profile_id, now_ms):
                created_count += 1
            if observations.create_dead_weight_digest_observation(conn, profile_id, now_ms):
                created_count += 1
            if created_count:
                print(f"tidepool-engine: queued {created_count} new observation(s)", file=sys.stderr)
        except Exception as e:  # noqa: BLE001 -- must not kill the loop
            print(f"tidepool-engine: observation detection failed: {e}", file=sys.stderr)
        await asyncio.sleep(60 * 60)


async def _embeddings_loop(conn, profile_id: str) -> None:
    """SPEC.md §5.1 Tier 2 v1 scope: the actual model-inference half of
    real embeddings-based content analysis. `bridge.py`'s handle_event
    only ever stages raw page text (cheap); this loop is what turns
    staged text into a real vector, via `embeddings.default_embed_text`
    run through `loop.run_in_executor` so the (possibly slow) model call
    never blocks this single-threaded event loop from serving other
    concurrent client messages while it runs -- see embeddings.py's
    module doc comment for the full reasoning.
    """
    loop = asyncio.get_running_loop()
    while True:
        try:
            processed = 0
            for target_id, content_hash, page_text in embeddings.pending_targets(conn, profile_id):
                vector = await loop.run_in_executor(None, embeddings.default_embed_text, page_text)
                embeddings.store_embedding(conn, profile_id, target_id, content_hash, vector)
                processed += 1
            if processed:
                print(f"tidepool-engine: embedded {processed} pending target(s)", file=sys.stderr)
        except Exception as e:  # noqa: BLE001 -- must not kill the loop
            print(f"tidepool-engine: embeddings loop failed: {e}", file=sys.stderr)
        await asyncio.sleep(EMBEDDINGS_LOOP_INTERVAL_S)


async def _main() -> None:
    profile_id = db.default_profile_id()
    conn = db.open_db(profile_id)
    print(f"tidepool-engine: profile {profile_id}, db at {db.db_path(profile_id)}", file=sys.stderr)

    await asyncio.gather(
        _rollup_loop(conn, profile_id),
        _observations_loop(conn, profile_id),
        _embeddings_loop(conn, profile_id),
        bridge.serve(conn, profile_id),
    )


def main() -> None:
    try:
        asyncio.run(_main())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
