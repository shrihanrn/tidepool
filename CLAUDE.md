# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Tidepool is a desktop app (macOS + Windows) that watches how a person
works — browser tabs and running applications — and organizes their
machine around behavior rather than page content. It's a native
application, not a browser extension: the extension is a thin
sensor/actuator with no UI of its own, analogous to a printer driver. All
storage, scoring, and decision-making live in the native app.

**Read `docs/SPEC.md` in full before making any product or architecture
decision.** It is the authoritative build spec — schema, tiering rules,
panel behavior, notification guardrails, and build order — and many
decisions in it are marked final ("do not revisit without discussion").
Don't casually override something the spec settled; ask first if a task
seems to require it. Items marked **OPEN** in the spec are genuinely
undecided and fair game.

`docs/tidepool-cofounder-brief.pdf` is the earlier, narrative-form
positioning document `SPEC.md` was derived from — useful for the "why"
behind a decision, but `SPEC.md` wins on anything the two disagree on.

## Repo layout

```
tidepool/
  engine/          # Rust library — SQLite schema, storage, scoring/clustering logic
  extension/       # Manifest V3 browser extension (Chromium-family), plain JS
  app/src-tauri/   # Tauri v2 shell — owns the GUI, the native messaging bridge binary, OS integrations
  app/src/         # Tauri frontend (currently the default Tauri template — no real UI yet)
  docs/            # SPEC.md, the cofounder brief, and setup/bridge docs
```

Three independently ownable pieces, matching a 3-person split if the team
grows. Keep the extension thin — all real logic lives in `engine/`,
called from `app/`. This is what lets a second browser or a second OS
surface later mean "write a new sensor," not "build a second product."

`engine` is a path dependency of `app/src-tauri` (see
`app/src-tauri/Cargo.toml`), not a separate service — both the GUI app
and the native messaging host binary link it directly and share the same
storage code.

## Commands

```bash
# engine (Rust library + debug CLI)
cd engine
cargo build
cargo test                 # storage/rollup/hash unit tests live here
cargo run -- init          # opens/migrates the local SQLite db, prints its path
cargo run -- rollup        # runs the 30-day rollup job by hand, prints stats

# app (Tauri shell — GUI + native messaging host binary)
cd app
npm install
npm run tauri dev          # launches the GUI app

cd app/src-tauri
cargo build                                    # builds both the app lib and the native host bin
cargo build --bin tidepool-native-host         # just the bridge binary
cargo test

# extension (no build step — load unpacked)
# chrome://extensions → Developer mode → Load unpacked → select extension/
```

To run a single Rust test: `cargo test <test_name>` from within `engine/`
or `app/src-tauri/` (e.g. `cargo test rollup_is_idempotent_on_repeated_calls`).

There is no lint/format command configured yet in any of the three
pieces — none has been set up (no `rustfmt.toml`, no eslint config).

## Local data

One SQLite file per profile, at:
- macOS: `~/Library/Application Support/Tidepool/<profile_id>.sqlite3`
- Windows: `%APPDATA%\Tidepool\<profile_id>.sqlite3`

There's no accounts/login system (and none is planned for v1 — see
`SPEC.md` §11–12). "Profile" is pure local namespacing: a UUID cached in
a `default_profile_id` marker file next to the database directory, read
by `engine::storage::default_profile_id()`. The GUI app and the native
messaging host binary are **separate OS processes** that must agree on
which profile they're writing into — they do, because both call the same
`default_profile_id()` function, which is why that function lives in
`engine`, not duplicated in each binary.

Schema, rollup job, and target-identity hashing are in
`engine/src/storage.rs` and `engine/src/hash.rs`. The schema matches
`SPEC.md` §4.1, with one addition not in the spec verbatim:
`event_daily_rollups`, the aggregate table the spec's §4.2 rollup
requirement describes in prose ("daily aggregates per target_id") without
pinning down an exact shape — that decision was made here, not in the
spec.

Raw `events` rows are retained for 30 days; anything older gets collapsed
into `event_daily_rollups` and deleted. This job must stay idempotent
(safe to run repeatedly without double-counting) — see the tests in
`engine/src/storage.rs` for the behavior it's held to. It runs once at
app startup and then hourly in a background thread (`spawn_rollup_loop`
in `app/src-tauri/src/lib.rs`).

## The native messaging bridge

`app/src-tauri/src/bin/native_host.rs` is a **separate binary** from the
GUI app (see the `[[bin]]` section in `app/src-tauri/Cargo.toml`). Chrome
spawns it as a subprocess when the extension calls
`chrome.runtime.connectNative(...)` and talks to it over stdin/stdout.

**Important deviation from `SPEC.md` §7's literal text:** the spec
sketches "newline-delimited JSON over stdio" as a starting proposal and
explicitly marks the exact framing as open pending real Chrome API
constraints. Chrome's actual native messaging protocol requires each
message prefixed with a 4-byte length header in native byte order, not
newline delimiting — `native_host.rs` implements that real protocol. The
principle §7 does hold firm: the extension only ever reports events and
executes plans, it never makes grouping/scoring decisions itself. That
part of the message contract is unchanged.

On the extension side (`extension/background.js`), none of this framing
is visible — `chrome.runtime.connectNative` handles it, so the extension
just posts plain JS objects.

Registering the bridge with Chrome locally is a manual, per-machine step
right now (needs your extension's assigned ID and your binary's absolute
path) — see `docs/NATIVE_MESSAGING.md` for the exact steps and how to
verify it's working by querying the SQLite file directly. `SPEC.md` calls
for the real installer to do this automatically; that installer doesn't
exist yet (`app/src-tauri/native-messaging/com.tidepool.bridge.json` is
the checked-in template for it).

## Build order

`SPEC.md` §14 gives a deliberate dependency ordering, not a schedule —
some early pieces (behavioral logging) lose value permanently for every
day they're not running, so they're built first regardless of total
project timeline:

1. **Schema + rollup job + native messaging bridge skeleton** — done (see
   Status below).
2. **App-side sensor** (application focus/idle observation) — not started.
   No dependency on the extension; can be built independently.
3. **Engine proper**: co-occurrence graph, decay scoring, clustering, the
   Tier 0–3 pipeline, group maintenance — not started. Must be built and
   tested against real data logged by steps 1–2, not synthetic fixtures.
4. **Actions**: grouping execution, consented closing, dock reordering,
   allowlisted graceful quit, session capture/restore — not started.
5. **UI**: three panels, layouts, onboarding, observation queue, the
   learned-about-you ledger — not started, deliberately last. `app/src/`
   is still the unmodified default Tauri template.
6. **Install flow**: code signing, notarization, permission sequencing —
   not started.

Don't jump ahead to UI or engine scoring work without checking whether
the data it would depend on is actually being logged yet.

## Current status

Step 1 of the build order above is implemented: real schema, a tested
rollup job, and a working native messaging bridge (verified end-to-end
with a simulated Chrome message producing a real row in SQLite). Steps
2–6 have not been started. `app/src/` (the actual UI) is still Tauri's
default template — do not assume any panel, onboarding flow, or visual
design from `SPEC.md` §6 exists in code yet.
