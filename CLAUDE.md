# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Tidepool is a desktop app (macOS + Windows) that watches how a person
works — browser tabs and running applications — and organizes their
machine around behavior rather than page content. It's a native
application, not a browser extension: the extension is a thin
sensor/actuator with no UI of its own, analogous to a printer driver.

**Read `docs/SPEC.md` in full before making any product or architecture
decision.** It is the authoritative build spec — schema, tiering rules,
panel behavior, notification guardrails, and build order — and many
decisions in it are marked final ("do not revisit without discussion").
Don't casually override something the spec settled; ask first if a task
seems to require it. Items marked **OPEN** in the spec are genuinely
undecided and fair game.

**Read `docs/MIGRATION-python-engine.md` before touching `engine/` or
`app/src-tauri/src/bin/native_host.rs`.** It's a change order against
`SPEC.md`: the engine moved from an in-process Rust crate to a standalone
Python process, reached over a local socket. This migration is **done and
verified live** (real browser data flowing through it, see Current status
below) — the sections below describe the current, post-migration
architecture, not the original Rust design `SPEC.md` §2/§7 was written
around. Where the two disagree on implementation details (language,
process boundaries, transport), the migration doc wins; `SPEC.md`'s
product/schema/behavior decisions are untouched by it.

`docs/tidepool-cofounder-brief.pdf` is the earlier, narrative-form
positioning document `SPEC.md` was derived from — useful for the "why"
behind a decision, but `SPEC.md` wins on anything the two disagree on.

## Repo layout

```
tidepool/
  engine/          # Python — SQLite schema/storage, rollup job, the bridge-2 socket server
  extension/       # Manifest V3 browser extension (Chromium-family), plain JS
  app/src-tauri/   # Tauri v2 shell — GUI process + native_host.rs (bridge-1 relay binary)
  app/src/         # Tauri frontend (currently the default Tauri template — no real UI yet)
  docs/            # SPEC.md, the Python migration doc, the cofounder brief, setup/bridge docs
```

Three processes at runtime, not three linked libraries:

```
extension (TS) ──bridge 1, length-prefixed stdio──▶ native_host.rs (Rust)
                                                              │
                                                  bridge 2, TCP 127.0.0.1:47823
                                                              │
                                                              ▼
Tauri GUI app (Rust) ──bridge 2, same port──▶          engine (Python)
                                                              │
                                                              ▼
                                                    SQLite (sole owner)
```

`native_host.rs` and the Tauri GUI app are independent OS processes with
no parent-child relationship to each other or to the engine — that's
exactly why bridge 2 is a socket rather than stdio (stdio only connects a
process to its direct parent). See `docs/MIGRATION-python-engine.md` §2.3
for the full reasoning.

**The Python engine is the sole owner of the SQLite file.** Neither Rust
process opens it directly, ever — not even for things the GUI app would
observe itself (app focus/idle, dock state, once that's built). Everything
becomes a bridge-2 message instead.

## Commands

```bash
# engine (Python — schema, rollup, bridge-2 socket server)
cd engine
python3 -m venv .venv && source .venv/bin/activate    # first time only
pip install -e ".[dev]"                                # first time only; zero runtime deps, pytest+pytest-asyncio for tests
python -m pytest -v                                    # all tests
python -m pytest -v tests/test_db.py::test_rollup_is_idempotent_on_repeated_calls   # a single test
python -m tidepool_engine.main                         # run it standalone (prints its socket path, profile, db path)

# app (Tauri shell — GUI spawns the engine itself; native_host.rs relays bridge 1 -> bridge 2)
cd app
npm install
npm run tauri dev          # launches the GUI app, which spawns `python3 -m tidepool_engine.main` itself

cd app/src-tauri
cargo build                                    # builds both the app lib and native_host.rs
cargo build --bin tidepool-native-host         # just the bridge-1 relay binary
cargo test

# extension (no build step — load unpacked)
# chrome://extensions → Developer mode → Load unpacked → select extension/
```

`app/src-tauri`'s GUI process spawns the engine as `python3 -m
tidepool_engine.main` with `cwd` set to `../../engine` (see
`spawn_engine()` in `app/src-tauri/src/lib.rs`) — this is a **dev-mode
assumption**, not a shipping mechanism. It requires `python3` on `PATH`
and assumes the working directory Cargo sets by default when run via
`cargo run`/`tauri dev` from `app/src-tauri`. Freezing the engine into a
bundled sidecar binary (PyInstaller/Nuitka) is explicitly marked **OPEN**
in the migration doc §2.2 — not solved here.

There is no lint/format command configured yet in any of the pieces (no
`rustfmt.toml`, no eslint config, no `ruff`/`black` config for the
Python).

## Local data

One SQLite file per profile, at:
- macOS: `~/Library/Application Support/Tidepool/<profile_id>.sqlite3`
- Windows: `%APPDATA%\Tidepool\<profile_id>.sqlite3`

There's no accounts/login system (and none is planned for v1 — see
`SPEC.md` §11–12). "Profile" is pure local namespacing: a UUID cached in
a `default_profile_id` marker file next to the database directory, read
by `tidepool_engine.db.default_profile_id()`. Only the engine process
ever needs this now — the two Rust processes don't open the database at
all, so they don't need to agree on a profile id the way they used to
pre-migration.

Schema, rollup job, and target-identity hashing live in `engine/tidepool_engine/db.py`,
`rollup.py`, and `hashing.py` — a direct, deliberately close port of the
original Rust `storage.rs`/`hash.rs` (same function names/shapes where
possible, so the two can be compared if anyone needs to check the port
was faithful; the original Rust files no longer exist in the repo). The
schema matches `SPEC.md` §4.1, with one addition not in the spec
verbatim: `event_daily_rollups`, the aggregate table the spec's §4.2
rollup requirement describes in prose ("daily aggregates per target_id")
without pinning down an exact shape.

Raw `events` rows are retained for 30 days; anything older gets collapsed
into `event_daily_rollups` and deleted. This job must stay idempotent
(safe to run repeatedly without double-counting) — see
`engine/tests/test_db.py` for the behavior it's held to. It runs once at
engine startup and then hourly, inside the engine process itself
(`_rollup_loop` in `engine/tidepool_engine/main.py`) — not triggered by
either Rust process anymore.

## The two bridges

**Bridge 1** (`extension/background.js` ↔ `native_host.rs`, `SPEC.md`
§7): unchanged by the Python migration, still Chrome's real native
messaging protocol — each message is a 4-byte length header (native byte
order) followed by UTF-8 JSON, **not** the newline-delimited framing
`SPEC.md` §7 originally sketched as a placeholder. `chrome.runtime.connectNative`
handles this framing on the extension side automatically; only
`native_host.rs` has to implement it by hand.

**Bridge 2** (`native_host.rs` ↔ engine, and separately GUI app ↔
engine; `docs/MIGRATION-python-engine.md` §2.3/§2.4/§3): a loopback TCP
socket, `127.0.0.1:47823` (the port is a fixed constant hardcoded
identically on both sides — `PORT` in `engine/tidepool_engine/bridge.py`,
`ENGINE_PORT` in `native_host.rs` — since the two languages share no code
to read it from a common place). §2.3 originally specced this as a Unix
domain socket / Windows named pipe; §2.4 revised that to plain TCP before
the Windows side was ever built, specifically because it needs zero
platform-specific code on either end — no `#[cfg(unix)]`/`#[cfg(windows)]`
split in Rust, no separate asyncio code path in Python. Framing is
newline-delimited JSON, one object per line — safe to keep simple because
this is a transport both ends fully control, unlike bridge 1's
Chrome-imposed format.

**What `native_host.rs` actually does now**: almost pure translation.
Unwrap Chrome's length-prefixed frame → parse just enough to confirm it's
valid JSON → forward that JSON (mostly as-is, since bridge 1 and bridge 2
message shapes are deliberately near-identical) over the bridge-2 socket
→ read the engine's line-delimited JSON response → re-frame it as
length-prefixed for Chrome. It holds no storage logic and no
`serde_json` enum tied to specific message shapes anymore — that all
moved into the engine's `handle_message`/`handle_event` in
`engine/tidepool_engine/bridge.py`.

**Engine-not-running is a real, expected state, not a bug**: if the
Tidepool app isn't running, the engine isn't running, and nothing is
listening on port 47823. `native_host.rs` detects this (a failed/refused
connection) and responds to the extension with `{"type": "error",
"message": "tidepool engine not running"}` rather than crashing or
hanging Chrome. This didn't exist as a failure mode before the migration,
because the app and the engine used to be one binary.

Registering the bridge with Chrome locally is still a manual, per-machine
step (needs your `native_host.rs` binary's absolute path) — see
`docs/NATIVE_MESSAGING.md`. This part is unaffected by the Python
migration; only what happens after Chrome successfully connects changed.

**The extension ID is fixed, not per-machine.** `extension/manifest.json`
carries a `key` field (the public half of `extension/extension-key.pem`),
pinning the extension to one deterministic ID
(`ghdpohjnhfdbpodiniohfnnfjmlemldg`) regardless of which machine or
filesystem path it's loaded from. Without this, Chrome derives an
extension's ID from the absolute unpacked-load path, meaning every person
testing this would get a different ID. `extension-key.pem` (the private
half) is checked into the repo alongside it — it isn't used for anything
security-sensitive (no signing, no auto-update flow), only ID stability,
so keeping it in git is what lets every cofounder's unpacked load resolve
to the same ID with zero extra steps. Revisit if the extension is ever
distributed via a signed `.crx` or the Chrome Web Store, where key
handling has real security weight.

## Build order

`SPEC.md` §14 gives a deliberate dependency ordering, not a schedule —
some early pieces (behavioral logging) lose value permanently for every
day they're not running, so they're built first regardless of total
project timeline. The Python migration changed *how* step 1 is
implemented, not this ordering:

1. **Schema + rollup job + native messaging bridge** — done, and now
   confirmed working end-to-end on the post-migration Python
   architecture (see Current status below).
2. **App-side sensor** (application focus/idle observation) — not
   started. Per the migration's ownership rule, this will report events
   to the engine over bridge 2 rather than writing to SQLite itself, the
   same pattern the extension already follows via `native_host.rs`.
3. **Engine proper**: co-occurrence graph, decay scoring, clustering, the
   Tier 0–3 pipeline, group maintenance — not started, and now Python
   work (`engine/tidepool_engine/graph.py`, `scoring.py`, `tiers.py`,
   `maintenance.py`, `ordering.py`, `rules.py`, `observations.py` per the
   migration doc §5 — none of these files exist yet). Must be built and
   tested against real data already logged by steps 1–2, not synthetic
   fixtures.
4. **Actions**: grouping execution, consented closing, dock reordering,
   allowlisted graceful quit, session capture/restore — not started.
5. **UI**: three panels, layouts, onboarding, observation queue, the
   learned-about-you ledger — not started, deliberately last. `app/src/`
   is still the unmodified default Tauri template.
6. **Install flow**: code signing, notarization, permission sequencing,
   *and now also* freezing the Python engine into a bundled sidecar
   (migration doc §2.2, marked OPEN) — not started.

Don't jump ahead to UI or engine scoring work without checking whether
the data it would depend on is actually being logged yet.

## Current status

Step 1 is implemented and verified live on the **current, post-migration
architecture**: real schema, a tested rollup job, and both bridges
working end-to-end — confirmed against a real Chrome browser, with real
tab titles/domains/dwell-times landing in SQLite via extension →
`native_host.rs` → engine socket → SQLite, and separately confirmed that
the Tauri GUI app itself successfully spawns and connects to the engine
as an independent peer client.

The Rust-to-Python migration described in `docs/MIGRATION-python-engine.md`
is **complete for its own porting checklist (§4, steps 1–6)**: schema,
rollup, and target/event capture ported faithfully (8 tests, ported
1:1 from the original Rust test names/assertions, all passing); the
bridge-2 socket server built and tested with genuinely concurrent client
connections (not just one); `native_host.rs` reworked into a thin relay
with no direct storage access; the GUI app reworked to spawn/supervise
the engine instead of touching SQLite or running its own rollup loop. The
old Rust `engine/` crate (`Cargo.toml`, `src/*.rs`) has been deleted from
the repo — this is not a parallel implementation, the Python version is
the only one.

**Step 4 of the migration checklist (§4.7 in the doc numbering — "implement
the engine logic fresh in Python") is explicitly NOT done.** No
co-occurrence graph, decay scoring, tiers, clustering, group maintenance,
or session detection exists in any language. That's step 3 of the overall
build order above, unstarted, same as it was before the migration — the
migration ported what existed, it didn't invent what was never built.

Windows: bridge 2 is a loopback TCP socket (§2.4), which needs no
platform-specific code — the earlier Unix-socket/named-pipe design (§2.3)
would have needed a real Windows implementation that was never built, but
that whole problem no longer exists. Not yet verified on an actual
Windows machine, but nothing in bridge 2 is platform-conditional anymore,
unlike the code it replaced.

`app/src/` (the actual UI) is still Tauri's default template — do not
assume any panel, onboarding flow, or visual design from `SPEC.md` §6
exists in code yet.
