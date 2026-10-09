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

**`docs/PIVOT-context-sessions.md` is ACCEPTED (founder, 2026-10-09)
and is a change order against `SPEC.md`**, the same way the migration doc
is. Tidepool moves from a passive organizer to intent-driven "context
sessions" (say what you're doing, and the machine sets up around it, with
a side-panel overlay, a cloud LLM, and sliding retention windows). Where
it disagrees with `SPEC.md` (§3 local-only/no server, §4.2 sessions kept
indefinitely, §14 UI last), the pivot doc wins; its "What this
supersedes" section lists exactly what changed. Items marked OPEN in it are still
undecided: ask the founder before building
anything that depends on one. It has not been reviewed by Saarang or
Mukil yet, so check lane changes with them. Read it before any work on
the overlay/UI, session lifecycle, storage retention, or anything that
sends data off the machine.

`docs/tidepool-cofounder-brief.pdf` is the earlier, narrative-form
positioning document `SPEC.md` was derived from — useful for the "why"
behind a decision, but `SPEC.md` wins on anything the two disagree on.

## Who's building what

**Phase 1 (schema/rollup/bridge, both app-side sensors) is done.**
Three people, three independent tracks that didn't block each other:

- **The engine (Python, `engine/tidepool_engine/`)** — the founder plus
  Claude. Everything under "Engine proper" in the build order below,
  plus content-based grouping (title/domain similarity feeding the
  co-occurrence graph as another edge-weight source — see the design
  decision below). The track with the most done so far.
- **Windows app-side sensor (`app/src-tauri/src/app_sensor.rs`)** —
  Saarang. Done, verified end-to-end — see "The Windows app sensor"
  below.
- **macOS app-side sensor (`app/src-tauri/src/app_sensor_macos.rs`)** —
  Mukil. Done, verified end-to-end — see "The macOS app sensor" below.
  Deliberately its own file rather than a `#[cfg]` split inside
  `app_sensor.rs`, so this track and the Windows one never touch the
  same file; `lib.rs` picks between them per-platform.

**Phase 2 (build order steps 4-6: Actions, UI, Install) is the current
division, below.** Same principle as phase 1 — independent lanes,
minimal cross-track coordination — but the lanes themselves changed
shape, since "observe behavior" (phase 1) and "act on it" (phase 2) are
different jobs. See "Remaining v1 work division" further down for the
full breakdown, ownership, sequencing, and the one real cross-track
dependency phase 2 has that phase 1 didn't (dock/taskbar reordering and
allowlisted quit need new engine-side decision logic before their
execution side has anything real to consume — flagged explicitly there,
not glossed over).

- **UI (`app/src/`, currently the default Tauri template)** — the
  founder plus Claude, same pairing as the engine track (corrected here
  after an earlier pass through this file wrongly described this as a
  founder-solo build — it was always meant to be a Claude-paired track,
  just a separate one from engine work, not "no Claude involvement at
  all"). Three panels, onboarding/permissions flow, observation queue,
  the learned-about-you ledger, plus SPEC.md §6.3's own dedicated design
  pass.
- **The engine (Python + the extension-side JS execution work
  described below)** — the founder plus Claude, continuing the same
  track as phase 1.
- **Windows Actions execution (`app/src-tauri/src/app_sensor.rs` /
  `lib.rs`)** — Saarang. Taskbar reordering, allowlisted graceful quit,
  app relaunch for session restore — all native Rust/Win32, no
  extension dependency, same file/lane as his sensor work.
- **macOS Actions execution (`app/src-tauri/src/app_sensor_macos.rs` /
  `lib.rs`) plus extension-side (JS) execution** — Mukil. Dock
  reordering and allowlisted quit mirror Saarang's Windows work exactly,
  same no-extension-dependency lane. The extension-side piece
  (`organize_plan` execution, correction-message triggers, session-tab
  restore in `extension/background.js`) is different: it's genuinely
  OS-agnostic JS, so it doesn't have to be "the Mac person's" job for
  platform reasons — it's assigned to Mukil specifically because his
  machine is the one that can actually test it end-to-end (Saarang's
  extension is blocked, per the unresolved native-messaging registration
  issue from earlier in this project). If Mukil's extension turns out to
  be blocked too, this becomes a shared blocker to solve, not a task to
  quietly stall on.

All tracks report into the same schema and the same bridge-2 protocol,
so day-to-day coordination stays minimal — but read "Remaining v1 work
division" before starting phase 2 work, since (unlike phase 1) a couple
of these tasks have a real ordering dependency on new engine work.

## Remaining v1 work division

Full breakdown of everything left before v1 is complete (SPEC.md §3:
"build v1 to the full spec below — do not trim" — nothing here is
optional scope). Both sensor cofounders have current, already-dispatched
work in flight (Saarang: constant calibration; Mukil: extension
connectivity check, sleep/lock detection, calibration) — everything
below is sequenced **after** that, not a replacement for it.

**Engine (founder + Claude) — continuing, no change in ownership.**
Everything originally listed here as pending is now **done**: §8.3
context-split detection, §8.4 the learned-about-you ledger, and
`dock_order`/quit-candidate identification (§9.1, the item that unblocks
Saarang's and Mukil's dock/taskbar execution work below — it's landed,
so "once that lands" in their task lists below now means "now") — see
Current status/Next steps for details. What's actually still remaining
on this track:
- §8.1 resource cost — the engine's own half (storage, the
  `resource_sample` message contract, quit-candidate/rundown wiring) is
  now done; still blocked end-to-end on the sensor side, since neither
  sensor sends real process data yet and that capability isn't in
  either cofounder's current task list. See Current status for the
  concrete message shape a sensor would send against, if either track
  picks this up.

Real embeddings-based content analysis (`SPEC.md` §5.1 Tier 2 v1
scope) — tabled earlier in this file, not deferred — is now **done**
too; see Current status.

(Deep clean mode, per-kind/rate-limited notification delivery for the
two observation-queue types, dock-clustering decision logic and naming,
per-tab time-share, and the dead-group/dead-tab weekly digest are also
done now, since this section was last written — see Current
status/Next steps for the implementation. Notification delivery turned
out not to need the architecture change once assumed necessary here —
see Current status for why.)

**UI (founder plus Claude — corrected here, an earlier pass through
this file wrongly described this as founder-solo):** three panels,
onboarding/permissions flow (this is also where the §9.1 quit-allowlist
picker lives — "user explicitly picks, once during setup, which
applications are quittable"), observation queue, the learned-about-you
ledger, and SPEC.md §6.3's dedicated design pass.

**Saarang (Windows), after current calibration work — Rust/Win32,
`app_sensor.rs`/`lib.rs`, no extension dependency:**

**Updated 2026-09-16, from Shrihan's own machine — pull `main` to get
this.** Recap of what's actually still open on this track, so you don't
have to read the whole numbered list to find it:
- Taskbar reordering doesn't yet match a plain Win32 exe-path identity
  to a real taskbar button (UWP/`aumid:` only today), and nothing calls
  it yet either — needs a real trigger, most likely once the Now panel's
  organize action exists (item 1).
- Resource sampling never fires for an app that's been continuously
  focused the whole time (item 4) — real gap, but it's engine-track's to
  fix, not yours; flagged here so you know it's not forgotten, not
  asking you to build it.
- Windows code signing, deliberately still deferred (item 6).
- **New since your last pull**: `relaunch_app_by_identity` and
  `request_graceful_quit` both got real live callers (items 2-3) from a
  new feature — session-restore clusters — built and tested on macOS
  only. Worth a real check on your machine that `restore_session_cluster`/
  `delete_session_cluster` (Tauri commands in `lib.rs`) actually work
  against real Windows apps; nothing about them has been run outside
  macOS yet.

1. **Taskbar reordering execution (§9.1) — done, verified live, with a
   stated identity-coverage gap.** See "Taskbar reordering (SPEC.md
   §9.1)" below for the full writeup: built on UI Automation +
   synthesized mouse drags (the registry-edit approach macOS's
   `reorder_dock` uses has no safe Windows equivalent — investigated and
   abandoned, see below) with per-drag verify-and-retry; only
   `"aumid:..."` (UWP) identities can be matched against a real taskbar
   button today, an ordinary Win32 app's exe-path identity cannot yet.
   Still not wired to a live caller — unlike items 2-3 below, nothing in
   the session-restore-clusters feature needed dock/taskbar ordering, so
   this one's status is unchanged: built and manually verified against
   synthetic/hardcoded input only, same place `reorder_dock` started at.
2. **Allowlisted graceful-quit execution (§9.1) — done, verified live
   twice.** See "Allowlisted graceful quit (SPEC.md §9.1)" below for the
   full writeup: always `WM_CLOSE`, never `TerminateProcess`, gated by a
   placeholder allowlist (real onboarding-driven allowlist doesn't exist
   yet, same status as Mukil's macOS placeholder). Two real bugs caught
   and fixed during live testing — a stale exe-path assumption for
   Notepad (it's actually Store-packaged on current Windows) and a
   pid-reuse race in the test's own verification logic, not in the
   execution mechanism itself. **Correction, now has a real live caller**:
   the session-restore-clusters feature (see its own dedicated section
   below) added `lib.rs::graceful_quit`, a thin `#[cfg]` wrapper that
   calls this function from the new `delete_session_cluster` Tauri
   command — this item's "no live caller wired in" status (previously
   shared with items 1 and 3) no longer applies to it specifically.
   **Not yet verified on real Windows hardware** — that work was built
   and tested on macOS only; the Windows `#[cfg]` branch compiles
   logically but has never actually run. Worth a real check next time
   you're building on Windows: does `delete_session_cluster` actually
   quit a real allowlisted app via this path.
3. **Windows app-relaunch-by-identity — done, verified live.** See
   "Windows app-relaunch-by-identity (SPEC.md §10)" below: plain exe
   paths launch via `Command::spawn`, `"aumid:..."` packaged-app
   identities go through `IApplicationActivationManager` instead (no
   direct `CreateProcess` equivalent exists for those). **Correction,
   same as item 2 above**: now has a real live caller
   (`lib.rs::relaunch_app` → `restore_session_cluster`), added by the
   session-restore-clusters feature — no longer waiting on
   `sessions.py`'s restore plan being consumed by anything, that part
   happened. Same caveat as item 2: **built/tested on macOS only, never
   run on real Windows hardware** — worth verifying for real.
4. **Real per-app resource sampling (§8.1) — done, verified live.** See
   "Real per-app resource sampling (SPEC.md §8.1)" below for the full
   writeup: a second windowless timer samples memory
   (`GetProcessMemoryInfo`) and CPU% (`GetProcessTimes` deltas) for the
   currently-focused app every `RESOURCE_SAMPLE_INTERVAL_MS` (3 min) and
   sends a real `resource_sample` message. No battery/energy number
   attempted, per the original scoping. **One real, still-open gap found
   during this work, and it's not a Windows-sensor problem**: a
   `target_id` is only ever learned from a *completed* dwell's ack, so
   an app that stays continuously focused with no switch/idle/lock in
   between never gets sampled at all, no matter how long it runs — a
   genuinely common case (e.g. leaving Chrome focused for hours is
   exactly when memory data matters most). The clean fix is engine-side
   (something like a lightweight "resolve this target" message that
   doesn't record activity) — flagged for whoever's on the engine track
   to pick up, not something to attempt from this file.
5. **Hover-detection feasibility spike (Windows) — done. Verdict:
   viable for both Chrome's tab strip and the taskbar.** See
   "Hover-detection feasibility spike (Windows)" below for the full
   writeup — UI Automation (`IUIAutomation` via the `windows` crate)
   reliably enumerated real taskbar buttons and Chrome tab-strip
   elements with usable bounds/names. **Not done, correctly out of
   scope for this item**: the overlay window itself — that's separate,
   later, UI-track work (no native code needed for the window, only the
   hover-detection this spike covered was genuinely native).
6. Later, not now: Windows code signing (§14 step 6) — real time budget
   needed, don't start until the above is stable.

**Mukil (macOS), after current extension-check/sleep-lock/calibration
work — two lanes:**

*Lane 1 — Rust/Cocoa, `app_sensor_macos.rs`/`lib.rs`, no extension
dependency, mirrors Saarang's Windows lane exactly:*
1. Dock reordering execution (§9.1) — same decay-based sort, same Tier
   0 exemption, same "build against synthetic input, wire to the real
   `dock_order` field later" sequencing as Saarang's taskbar item.
2. Allowlisted graceful-quit execution (§9.1) — same placeholder-
   allowlist approach as Saarang's item 2, same hard graceful-only
   requirement.
3. macOS app-relaunch-by-bundle-id, for session restore.
4. **New: real per-app resource sampling (§8.1) — done, verified live**,
   see "macOS resource sampling" below for full detail. Used
   `proc_pid_rusage`/`RUSAGE_INFO_V4` as suggested, via the dedicated
   `libproc` crate rather than a hand-declared `extern "C"` (unlike
   `CGEventSourceSecondsSinceLastEventType`'s single-function case, the
   36-field `RUsageInfoV4` struct carried real risk of a silently-wrong
   hand-rolled layout). **No battery/energy number was attempted**, per
   the instruction — see CLAUDE.md's Current status entry for §8.1 for
   why.
5. **New: hover-detection feasibility spike — done, verdict: viable.**
   See "Hover-detection feasibility spike (macOS)" below for full
   findings. Short version: both Chrome's tab strip and the Dock's icons
   are reliably enumerable via the Accessibility API, with real bounds
   and identifying info, and the overlay-window part is confirmed
   separate, later, likely-UI-track work as expected.
6. Later, not now: macOS notarization (§14 step 6).

*Lane 2 — extension-side JS, `extension/background.js`, genuinely
OS-agnostic (assigned here because your machine is the one that can
test it end-to-end, not because it's Mac-specific work) — done, with
caveats, see "Extension-side execution" below for full detail:*
7. `organize_plan` execution — done (`executeOrganizePlan`). Three
   passes (membership/naming/color, ungrouping, ordering), plus a
   self-suppression mechanism so executing the engine's own plan doesn't
   get reported back as a user correction.
8. Correction-message triggers — done for three of the four:
   `moved_tab`/`recolored_group`/`reordered_group` all have real Chrome
   event listeners now. `set_closure_preference` still has no trigger and
   structurally can't from this file alone — it needs a rundown UI action
   that doesn't exist yet (same gap the Tier 1 entry above already
   documents), not a Chrome tab/group event.
9. Session-tab restore — done (`executeSessionRestore`), with a known
   data-model limitation (`domain`-only, no full URL stored anywhere —
   see below).

**Not actually the same native-messaging block Saarang hit, but hit a
real blocker anyway and reported it per the instruction above rather than
routing around it**: this Mac's Chrome (153.x) doesn't support
`--load-extension` from the command line at all (confirmed with and
without the manifest's `key` field), and there's no Accessibility
permission to script the native "Load Unpacked" file picker either. No
way found to load *any* extension into real Chrome without one manual
click. Verified everything short of that via a mock-Chrome-API Node
harness instead (see below) — real confidence in the logic, not a
substitute for the real thing.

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
pip install -e ".[dev]"                                # first time only; runtime dep: fastembed (local embeddings); pytest+pytest-asyncio for tests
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

### Verifying changes while building

Claude should run whatever build/test command is needed to verify a
change itself — engine tests (`cd engine && source .venv/bin/activate
&& python -m pytest -v`), `cargo build`/`cargo test` in
`app/src-tauri`, etc. — rather than telling the user to run it. Report
the actual output, and if it fails, fix it (don't just report the
failure and stop) unless the fix requires a product/architecture
decision this file says to ask about first. The common mistake to avoid:
running a Python test file directly, or via an editor's "run" button,
without the `engine/.venv` virtualenv active first — this fails with
`ModuleNotFoundError: No module named 'tidepool_engine'` even though
the code and the install are both fine; always `cd engine && source
.venv/bin/activate` (or the equivalent one-liner) before any `pytest`/
`python -m tidepool_engine...` invocation.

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
2. **App-side sensor** (application focus/idle observation) — **done for
   both Windows** (`app/src-tauri/src/app_sensor.rs`) **and macOS**
   (`app/src-tauri/src/app_sensor_macos.rs`). Per the migration's
   ownership rule, both report events to the engine over bridge 2 rather
   than writing to SQLite themselves, the same pattern `native_host.rs`
   already follows for the extension — see "The Windows app sensor" and
   "The macOS app sensor" below for specifics.
3. **Engine proper**: co-occurrence graph and decay/reinforcement scoring
   (§5.2, §5.3), Tier 0 bootstrap, Tier 1 (corrections-become-rules and
   the domain-rule gap-filler), clustering ungrouped tabs into new named
   groups (Tier 2/3), group maintenance (§5.4 — eviction, relocation,
   dead-weight), group/dock ordering (§5.6, §9.1), observations (§8.2
   reopen-bookmark, §8.3 context-split), and the basic/deep-clean organize
   mode split, and real embeddings-based content analysis (§5.1 Tier
   2's v1 scope) are all **done** — `engine/tidepool_engine/graph.py`,
   `scoring.py`, `rules.py`, `clustering.py`, `maintenance.py`,
   `ordering.py`, `observations.py`, `embeddings.py`. See Current
   status for specifics.
4. **Actions**: grouping/ungrouping execution and correction-message
   triggers are **done**, on the extension side (`extension/background.js`,
   Mukil's Lane 2 — see "Extension-side execution" below). Dock reordering
   and allowlisted graceful quit are **done on macOS**
   (`app_sensor_macos.rs`) and **not yet built on Windows**
   (`app_sensor.rs`). Session capture/restore is **done on the engine
   side** (`sessions.py`) with tab-restore and app-relaunch execution also
   done (Lane 2 / Lane 1 respectively) — restoring files/window layout
   (§10.1/§10.2) is still blocked on accessibility-API work neither
   sensor has yet. **Consented closing is still not started**: nothing
   executes an actual tab close or app quit from a rundown recommendation
   yet, because no rundown UI exists to get that consent from — the
   engine only ever reports `dead_weight`/`quick_lookup`/`quit_candidates`
   as recommendations (`rundown.py`), it never closes anything itself.
5. **UI**: three panels, layouts, onboarding, observation queue, the
   learned-about-you ledger — not started, deliberately last. `app/src/`
   is still the unmodified default Tauri template.
6. **Install flow**: code signing, notarization, permission sequencing,
   *and now also* freezing the Python engine into a bundled sidecar
   (migration doc §2.2, marked OPEN) — not started.

Don't jump ahead to UI or engine scoring work without checking whether
the data it would depend on is actually being logged yet.

### Design decisions made ahead of building them (step 3 continuation)

Recorded here so they don't get lost between when they were decided and
when the corresponding code actually gets written. Two are now done:

- **`groups` table — done.** Added to the schema (`db.py`): name, color,
  position, `manually_positioned`/`manually_colored` Tier 0 flags,
  `source` ('user' | 'engine'). Not in `SPEC.md` §4.1 verbatim, same
  category of departure as `event_daily_rollups` (§4.2) — the spec has
  `targets.group_id` but never defined a table for it to reference.
- **Tier 0 bootstrap — done.** A new `sync_groups` bridge message,
  triggered from `extension/background.js` on every fresh connection
  (`connect()`) and explicitly on install (`chrome.runtime.onInstalled`).
  Reads Chrome's *existing* tab groups via `chrome.tabGroups`/`chrome.tabs`
  (needs the `tabGroups` permission, added to `manifest.json`) and
  persists them via `bridge.py`'s `handle_sync_groups` — before any
  behavioral data exists. Matching a group across sessions is by name
  (`db.find_user_group_by_name`) since Chrome's own group ids are
  session-local and don't survive a browser restart — an honest, stated
  limitation (renaming a group in Chrome creates a new one rather than
  renaming the old), not a hidden one. **Verified against real data**:
  captured a real user's 7 actual Chrome tab groups and every member tab
  correctly on the first live attempt — see Current status.
- **Content signal is a gap-filler, never an override — done for the
  domain-rule case (`rules.apply_domain_rule_if_gap`); a second,
  complementary content mechanism is a recorded decision, not built
  yet.** `apply_domain_rule_if_gap` only returns a suggestion if the
  target has zero co-occurrence edges; the moment real behavioral signal
  exists, it's never consulted. This is a deliberate reading *against*
  `SPEC.md` §5.1's literal tier-authority ordering (which states Tier 1
  outranks Tier 2 unconditionally) — decided explicitly to preserve the
  "behavior beats content" positioning that's the actual point of the
  product, and this specific mechanism (existing domain rules from
  corrections) is unaffected by the entry below.
- **Content similarity as another source of graph edge weight — done for
  title/domain.** A real, motivating gap in pure behavioral clustering:
  `SWITCH_WINDOW_MS` (5 minutes) means two tabs about the same thing,
  visited more than 5 minutes apart (e.g. three articles on one topic
  read across a day, with lunch or a meeting between them), never
  co-occur no matter how related they actually are — behavior
  structurally can't catch this. Rather than a second, competing
  clustering system, `clustering.py`'s `_content_similarity_weight`
  scores every pair of ungrouped targets (not just ones with an existing
  edge row — a content-only match, like two same-domain tabs that never
  co-occurred, has no edge row to find otherwise) and adds that to
  whatever decayed behavioral weight already exists for the pair, before
  checking `MIN_CLUSTER_EDGE_WEIGHT` — one threshold check, two
  contributing sources, not two competing systems. Three tiers, deliberately
  imbalanced: exact domain match (`SAME_DOMAIN_CONTENT_WEIGHT = 1.2`) is
  strong enough to cross the clustering threshold *alone*, with zero
  behavioral signal — two docs on the same site with no co-occurrence is
  still reasonable to group. A related domain (naive last-two-labels
  heuristic, `_registrable_domain` — "docs.google.com"/"mail.google.com"
  → both "google.com"; explicitly doesn't handle multi-part TLDs like
  "example.co.uk" correctly, a stated limitation, not a hidden one) and a
  shared significant title word (reusing the same word-extraction logic
  `suggest_cluster_name` already used, now factored into
  `_significant_words`) are each kept *below* the threshold alone
  (`RELATED_DOMAIN_CONTENT_WEIGHT = 0.6`, `TITLE_KEYWORD_CONTENT_WEIGHT =
  0.4`) — signals stack, so two weak ones (or one weak content signal
  plus a weak residual behavioral edge) can combine to cross it, but
  neither alone creates a group out of two otherwise-unrelated tabs. This
  is what keeps "behavior beats content" true in spirit even though
  content can now genuinely contribute, not just fill a zero-signal gap.
  Computed fresh on every `cluster_ungrouped_targets` call, never stored
  or run through `graph.reinforce_edge` — a content match isn't a fact
  that decays with elapsed time the way a behavioral edge legitimately
  does, so it shouldn't be treated like one. Two existing clustering
  tests had a latent confound found while building this (both used the
  same default title/domain for every target in the fixture, which
  started scoring as a same-domain content match once this landed) —
  fixed by giving them genuinely unrelated domains/titles, not by
  weakening the new behavior; see `engine/tests/test_clustering.py`.
  **Correction: real embeddings-based content analysis is `SPEC.md`
  v1 scope, not something deferred to later.** `SPEC.md` §5.1's own Tier
  table lists Tier 2 as "Co-occurrence graph **+ on-device embeddings**"
  (`~50ms/tab warm (measured)`, `cached per URL, pay once`) — that
  `(measured)` reads like it came from real prior testing, worth asking
  about directly rather than assuming. §3 says "build v1 to the full
  spec below — do not trim," and §12 ("Explicitly deferred — v1.1/v2/
  later, do not build now") never mentions embeddings or content
  analysis at all. So this genuinely is committed v1 work sitting
  undone, not an optional nice-to-have — an earlier pass through this
  conversation mischaracterized it as "future scope" and that was
  wrong; corrected here.

  The title/domain matching above is a deliberate, lightweight
  **interim substitute**, same spirit as the local heuristic standing
  in for Tier 3's LLM naming call — but unlike that one, this
  substitution isn't forced by a hard technical wall. The naming
  workaround exists because the JS-only Prompt API is genuinely
  unreachable from this Python process; there's no equivalent wall
  here; an on-device embedding model can run directly in Python. So
  deferring the real version is a sequencing choice, not a permanent
  technical necessity, and shouldn't be treated with the same
  "revisit only if it turns out to matter" framing as the naming
  substitute. Building it for real needs: a new extension capability to
  extract and send page text over bridge 1/2 (nothing like this exists
  today), a real embedding mechanism (either an external API call,
  which breaks the "entirely local" positioning used elsewhere in this
  engine, or a local model bundled into the Python package, which today
  has zero runtime dependencies by design — this would be its first
  real one), and materially more sensitive stored data than a title
  ever carries. **Deliberately tabled for now, by explicit choice, to
  move on to other build-order items** — not shipped, not abandoned.
  Owned by the founder/engine track, not handed to a sensor cofounder —
  it's OS-agnostic engine+extension work, not something that needs Mac
  or Windows specifically.
- **Corrections become durable rules — done, on the engine side.**
  `rules.record_correction` handles three actions: `moved_tab` (sets
  `group_id`/`manually_grouped` on the target directly, and — since a
  single correction should generalize, not just protect the one tab —
  also upserts a `domain_group` rule if the target has a domain, so
  future tabs from that domain get the gap-filler suggestion above),
  `recolored_group` (updates the `groups` row directly plus
  `manually_colored` — no separate rule row needed, since a group is
  already a persistent row of its own, unlike a domain pattern which
  needs to generalize to tabs that don't exist yet) and `reordered_group`
  (see the adaptive-freeze-threshold decision immediately below — it's
  the one correction that does *not* always freeze on the first hit).
  **Not done: nothing sends these messages yet.** `extension/background.js`
  has no listener for "user moved a tab between groups" or "user
  recolored/reordered a group" (would need `chrome.tabGroups.onUpdated`,
  `chrome.tabGroups.onMoved`, and watching `chrome.tabs.onUpdated`'s
  `groupId` field for membership changes). The engine-side handling is
  real and tested; the trigger for it doesn't exist yet.
- **A group's reorder-freeze threshold is per-user, not a fixed number —
  done.** `SPEC.md` §5.6 literally says a group's position becomes a
  permanent (Tier 0) rule after the user drags it "twice," one number
  for everyone. Explicitly overridden during this session: someone who
  almost never reorders groups shows clear, deliberate intent on a
  single drag; someone who reorders constantly is more likely
  mid-exploration, so any one of their drags is weaker evidence of a
  lasting preference. `rules._freeze_threshold` sizes the threshold from
  that profile's own `reorder_correction_total` (a new counter,
  incremented on every `reordered_group` correction regardless of which
  group) — over `FREQUENT_REORGANIZER_THRESHOLD` (5, a starting guess)
  total reorders, a given group needs `FREQUENT_FREEZE_DRAGS` (2) drags
  to freeze instead of `INFREQUENT_FREEZE_DRAGS` (1). A new counter,
  `groups.reorder_count`, tracks drags per-group so the threshold can
  actually be checked. The position itself always takes effect
  immediately regardless of freezing — only whether `manually_positioned`
  flips (permanently exempting the group from `ordering.py`'s recency
  reordering) depends on the threshold. This required the first real
  schema backfill this project has needed (`db._add_column_if_missing`,
  since `CREATE TABLE IF NOT EXISTS` alone can't add a column to a table
  that already exists on a cofounder's local dev database) — safe and
  idempotent, tested in `engine/tests/test_migration_backfill.py`.
- **A tab with no real signal shouldn't be forced into a group at all.**
  This refines §5.4's "weak everywhere → refile from scratch" case: if a
  target is *also* low-scoring and effectively single-visit (the "opened
  it for a quick lookup and forgot to close it" pattern), it should skip
  grouping entirely and go straight to the rundown as a closure
  candidate — not get relocated into some new or default group, which
  just moves the clutter rather than resolving it. Exact thresholds for
  "low-scoring/single-visit" are intentionally undecided — pick something
  simple when this gets built, tune later, same as `SWITCH_WINDOW_MS` and
  `DEFAULT_HALF_LIFE_DAYS`.
- **Two organize modes — basic (default) and an opt-in "deep clean" —
  are done.** In basic mode, Tier 0 is what every table/module already
  treated it as before this — absolute, never overridden by anything.
  **In deep clean specifically, that boundary narrows: only pinned tabs
  stay untouchable.** Every other Tier 0 signal (`manually_grouped`,
  `manually_positioned`, `dock_manually_positioned` — groups and
  placements the user made by hand, previously described everywhere in
  this file as "never overridden by anything, ever") becomes fair game
  for reorganizing and reordering once the user has explicitly opted
  into deep clean. This is a real, deliberate narrowing of a rule stated
  as absolute earlier in this document and in `SPEC.md` §5.1 — it only
  applies to deep clean, never to basic/default organize, and it only
  takes effect through an explicit opt-in (a `mode` field on
  `request_organize`/`request_rundown`, defaulting to `"basic"` — there's
  no UI toggle for it yet, same as everything else waiting on the UI
  track), not silently. Closing anything still stays consent-gated via
  the rundown in both modes; deep clean is about more thorough
  placement/ordering, not more autonomous deletion — the two-button
  trust model (`SPEC.md`'s organize=reversible / clear=only-destructive
  split) is unaffected by any of this. See Current status below for the
  implementation and its one deliberately-scoped-down piece
  ("renaming"/recoloring).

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
rollup, and target/event capture ported faithfully (67 tests, ported
1:1 from the original Rust test names/assertions, all passing); the
bridge-2 socket server built and tested with genuinely concurrent client
connections (not just one); `native_host.rs` reworked into a thin relay
with no direct storage access; the GUI app reworked to spawn/supervise
the engine instead of touching SQLite or running its own rollup loop. The
old Rust `engine/` crate (`Cargo.toml`, `src/*.rs`) has been deleted from
the repo — this is not a parallel implementation, the Python version is
the only one.

**Step 4 of the migration checklist ("implement the engine logic fresh in
Python") is partially done.** The co-occurrence graph and decay/
reinforcement scoring exist and are tested:

- `graph.py`: `record_transition()` is called from `bridge.py`'s
  `handle_event` on every real `focus` event, and reinforces an edge
  between the previous and current target if they're different and
  within `SWITCH_WINDOW_MS` (5 minutes, a starting guess per §5.3's own
  "pick something simple" instruction — not measured). `edges` is one row
  per *unordered* pair (canonical `(a_id, b_id)` via sorting), matching
  the schema comment in `SPEC.md` §4.1. This updates incrementally, one
  edge per real transition — it does not periodically recompute the
  whole graph.
- `scoring.py`: `target_score()` is a **pure function** of a target's
  `events` + `event_daily_rollups` history — there is no stored/mutable
  score column anywhere. Each historical focus event contributes
  `reinforcement_increment(duration_ms)` (log-scaled, so one very long
  session doesn't permanently dominate) decayed by
  `decay_factor(elapsed_ms)` (exponential, half-life
  `DEFAULT_HALF_LIFE_DAYS = 7.0`, also a starting guess) from when it
  happened to now. This was a deliberate choice over an incrementally-
  updated score column: decay composes correctly for free this way, and
  a score can never drift out of sync with the events behind it.
- Both were validated against real accumulated session data, not just
  synthetic fixtures — e.g. `github.com` (heaviest real usage this
  session) scored highest of all targets, and a 17-year-old synthetic
  test event correctly decayed to ~0.

**Tier 0 bootstrap, Tier 1, and clustering (Tier 2/3) are also done now**,
past what the migration checklist itself called for:

- Tier 0 bootstrap (`bridge.py`'s `handle_sync_groups`, triggered from
  `extension/background.js`'s `syncExistingGroups()`): captured a real
  user's 7 actual Chrome tab groups correctly on the first live attempt
  — see `docs/MIGRATION-python-engine.md`-adjacent commit history for
  details, not repeated here.
- Tier 1 (`rules.py`): `record_correction` persists tab-move/recolor/
  reorder corrections immediately, and generalizes a tab-move into a
  `domain_group` rule. `apply_domain_rule_if_gap` enforces the
  content-is-a-gap-filler decision above as real code — any existing
  co-occurrence edge at all disqualifies the suggestion. **Known gap**:
  nothing in the extension sends correction messages yet (would need
  `chrome.tabGroups.onUpdated`/`onMoved` listeners) — the engine-side
  handling is real and tested, the trigger isn't built.
- Clustering (`clustering.py`): `cluster_ungrouped_targets` finds
  connected components among ungrouped targets, using edges above
  `MIN_CLUSTER_EDGE_WEIGHT` (1.0, a starting guess) with decay applied at
  query time, requiring at least `MIN_CLUSTER_SIZE = 2` members.
  `suggest_cluster_name` names a proposed cluster locally (dominant
  domain, or the most common non-numeric significant word shared across
  titles) — **not** an LLM call. `SPEC.md` §5.1's Tier 3 envisioned
  Chrome's on-device Prompt API for this, which is JavaScript-only and
  unreachable from this Python process without a real rewrite of bridge
  1/2's synchronous relay design to support engine-initiated messages.
  This heuristic is a deliberate, stated substitute — efficient, zero new
  dependencies, entirely local — not a claim that it matches LLM naming
  quality. Both the dominant-domain ratio check and the word-tiebreak
  were fixed during testing to be strictly deterministic (no reliance on
  Python's per-process string hash randomization affecting tie order) —
  verified passing across multiple explicit `PYTHONHASHSEED` values, not
  just the default. `apply_clusters` creates the group and assigns
  members with `manually_grouped=False` (engine-decided, not Tier 0, so
  group maintenance can still correct it later). Validated against real
  session data: correctly found a real cluster among genuinely
  co-occurring ungrouped targets — the result itself was an honest
  demonstration of a real limitation (it clustered together several
  unrelated real sites visited in rapid dev-testing succession, not
  because they're behaviorally related for actual personal use), which
  is exactly why `MIN_CLUSTER_EDGE_WEIGHT`/`SWITCH_WINDOW_MS` stay
  explicitly tunable rather than treated as finished.

**Bug found and fixed while wiring `request_rundown`: pinned tabs were
never actually protected.** `cluster_ungrouped_targets`'s query now
excludes `pinned = 1` outright — before this fix, a pinned-but-ungrouped
tab could be swept into a brand new engine-created cluster, which is
*exactly* the failure `SPEC.md` §5.1's Tier 0 table exists to prevent
(its own cited motivating incident: "Tab Manager AI moved a pinned tab
into a group during testing"). `rules.apply_domain_rule_if_gap` got the
same exclusion (`db.is_pinned`) for the same reason, even though nothing
calls it live yet. Unlike `manually_grouped`, pinned gets **no**
decay-visibility carve-out in `SPEC.md`'s literal text — "never
overridden by anything, ever," no exception — so this is a stronger
rule than the one already in place for Tier-0-by-correction groups, not
the same one extended.

**Group maintenance (`maintenance.py`) is also done** — re-examines every
currently-grouped, non-Tier-0 target on each run:

- Pinned targets are skipped entirely, first thing in the loop — no
  eviction/relocation/refiling *and* no dead-weight flagging (see above;
  this is stricter than the Tier-0/`manually_grouped` handling below).
- Weak at home + strong elsewhere (both against explicit thresholds,
  `HOME_WEIGHT_THRESHOLD`/`RELOCATION_WEIGHT_THRESHOLD`) → relocates.
- Weak everywhere → always ungrouped (it doesn't belong where it is
  either); categorized as `quick_lookup` (low score, ≤1 visit — surfaces
  as a rundown closure candidate, per the quick-lookup-tab decision
  above) or `refiled` (real usage, just not homed yet — left for
  `clustering.py` to reconsider next run) depending on
  `QUICK_LOOKUP_SCORE_THRESHOLD`/`QUICK_LOOKUP_MAX_VISITS`.
- Well-homed (or Tier 0, which skips straight here) → still checked for
  dead weight (`DEAD_WEIGHT_MIN_DAYS`/`DEAD_WEIGHT_SCORE_THRESHOLD`) —
  applies even to `manually_grouped` targets, since Tier 0 protects
  placement, not decay visibility (see the Tier-0-vs-decay-visibility
  distinction discussed in this session) — but never to pinned targets,
  per above. `maintenance.find_dead_groups` (added for `request_rundown`)
  extends this: a group containing *any* pinned target is excluded from
  the dead-groups check entirely, not just the pinned target within it —
  recommending the group itself for cleanup is still a form of
  overriding the pinned tab's presence there.

**The dead-weight staleness bar itself scales with a target's visit
history — not just pinning.** Raised directly from a user concern: a
tab genuinely needed but opened infrequently (checked every couple
months, always for a reason) shouldn't get flagged the same way a true
one-off does, just because both happen to be quiet right now — and the
answer shouldn't be "the two-button trust model catches it anyway,"
it should be the engine itself telling the two apart. `target_score`'s
exponential decay can't do this on its own: with a 7-day half-life,
*any* target's cumulative score is negligible within a couple months
regardless of how many times it was ever visited — decay only
remembers recency, not depth of history. So `_dead_weight_min_days`
widens the required quiet period once a target crosses
`HEAVILY_USED_VISIT_THRESHOLD` (10, a starting guess) total visits, to
`HEAVILY_USED_DEAD_WEIGHT_MIN_DAYS` (14, vs. the normal 5 — see the
retuning below for why these moved from 45/14) — a target with a long
track record earns a longer grace period before a quiet stretch counts
as abandonment. Same "adaptive to this target's own history, not one
fixed number for everyone" pattern as `rules.py`'s per-user
reorder-freeze threshold. Deliberately scoped to per-target dead-weight
only (the concrete "specific tab(s) inside a group" case raised) —
`find_dead_groups`' whole-group check doesn't have this adaptive grace
period yet; extend it the same way if group-level false positives turn
out to matter too.

**Retuned immediately after, for time-to-first-result: a consumer
shouldn't need to run the app for over a month before the rundown ever
shows them anything.** The first attempt at this (`DEAD_WEIGHT_MIN_DAYS
= 14`, `HEAVILY_USED_DEAD_WEIGHT_MIN_DAYS = 45`) turned out not to
control that at all for any target with real recorded usage —
`DEAD_WEIGHT_SCORE_THRESHOLD` (0.5) was the actual bottleneck, and the
two only *looked* independent. With `DEFAULT_HALF_LIFE_DAYS = 7.0`
(`scoring.py`) and log-scaled reinforcement, a single typical 10-60
second visit didn't decay under a 0.5 threshold until **~16-21 days**
had passed, no matter what `DEAD_WEIGHT_MIN_DAYS` said (a target with
*zero* recorded events scores exactly 0 and was never affected by this
— only real, visited-at-least-once tabs were stuck waiting on decay).
Fixed by raising `DEAD_WEIGHT_SCORE_THRESHOLD` to 1.5 alongside lowering
the day thresholds — `DEAD_WEIGHT_MIN_DAYS` 14→5,
`HEAVILY_USED_DEAD_WEIGHT_MIN_DAYS` 45→14 (keeping roughly the same
~3x ratio between them), `GROUP_DEAD_MIN_DAYS` 14→5 to match. Net
effect, verified in
`test_a_typical_lightly_used_tab_flags_within_a_week_not_three`: a
typical light visit now flags within ~5-10 days: a genuine multi-minute
single session still proportionally takes longer (~13.5 days) rather
than being flatly overridden, which is the intended, more honest
behavior, not a bug to fix later — deeper single engagements should
take longer to call abandoned than shallow ones. Lesson worth keeping
in mind for any future retuning here: a day-count threshold and a
score threshold that both gate the same outcome can silently make one
of them decorative — check which one actually binds before assuming a
single number change will move the needle.

**Bigger fix found right after, from a concrete user example (a
recurring grocery-order tab, used in a short burst every few weeks,
never correlating with anything else): dead-weight detection only ever
looked at grouped targets.** `maintain_groups`'s query was `WHERE
group_id IS NOT NULL` — a genuinely standalone tab that never gets
clustered (because it never co-occurs strongly with anything, which is
the normal case for a task-oriented tab like this) was **entirely
invisible to the rundown**, no matter how stale it got. This is a more
fundamental gap than any threshold value: even a perfectly-tuned
`DEAD_WEIGHT_MIN_DAYS` couldn't help a target the code never looked at.
Fixed by adding a pass over `WHERE group_id IS NULL` targets, evaluated
first (from a snapshot taken before the same call's own grouped-loop
mutations, so a target refiled mid-run doesn't get evaluated twice) and
run through the same staleness check as grouped ones — being stale is a
property of the tab, not of whether it currently sits in a group. The
shared check is now `_dead_weight_entry`, factored out of what used to
be duplicated inline logic; `find_dead_groups`-style pinned exclusion
carries over unchanged (pinned/ungrouped is still fully exempt).

**Second piece from the same conversation, addressing "two users with
identical behavior may genuinely want opposite treatment" — not
something any single global heuristic can resolve.** The honest, buildable
version of "the model should read each person's mind individually" isn't
guessing right on the first try (impossible without a signal to guess
from) — it's remembering what a *specific* user says once and applying
it going forward, same "corrections become durable rules" philosophy
`rules.py` already uses for tab grouping, just extended to closure
recommendations. New mechanism: `rules.py`'s `set_closure_preference`
correction persists a `domain_closure` rule (`kind="domain_closure"`,
reusing the existing generic `rules` table, no schema change) with
action `"suggest"` or `"protect"` for a domain; `closure_preference_for_domain`
reads it back. `maintenance.py` consults it (via the same
`_dead_weight_entry` helper, plus the weak-everywhere quick-lookup-vs-
refiled decision) *before* falling back to the shared default
thresholds: `"protect"` exempts the domain from dead-weight/quick-lookup
entirely (same shape as pinned, but per-domain-per-user rather than
per-tab-universal); `"suggest"` forces eligibility regardless of visit
count/score, but still respects the base `DEAD_WEIGHT_MIN_DAYS` floor so
nothing gets flagged mid-use. Same honest gap as every other correction
type here: **nothing in the extension sends this yet** — there's no
rundown UI to express the preference from. This is real, tested
engine-side infrastructure waiting for that trigger, not a finished
feature; deliberately left out of `clustering.py` for now (a `"suggest"`
domain isn't excluded from being clustered) since the user's own example
was already naturally excluded from clustering by lacking co-occurrence
signal — extend `clustering.py` the same way if that turns out to matter
for a domain that *does* co-occur with something.

**UI-exposure decision (settled, relevant when the rundown UI gets
built): only `"protect"` should ever be a user-facing action; `"suggest"`
stays engine-internal, not a UI toggle.** Every other Tier 1 mechanism
in this engine (`moved_tab`, `recolored_group`, `reordered_group`) never
asks the user to configure anything upfront — the user does something
already natural (drag a tab, recolor a group) and the system interprets
it as a teaching signal, no settings screen involved. `"protect"` fits
that pattern: it's a one-tap reaction to a rundown card already on
screen ("don't suggest this again"), zero setup. `"suggest"` doesn't
have an equivalent natural moment — there's no existing action to
piggyback on, so exposing it would mean a dedicated preferences toggle,
which is real configuration work and cuts against the product's core
premise (the user should do as little as possible; the machine should
get it right passively). If a case like "this domain should be flagged
more eagerly" turns out to matter for real users, the more consistent
fix is retuning the *shared* default thresholds (as already done twice
for `DEAD_WEIGHT_SCORE_THRESHOLD`/`MIN_SPAN_MS`) so it's better for
everyone passively, not handing out a knob per user. Net effect for the
eventual UI: one small, low-friction affordance (a dismiss action on an
existing rundown card) is all `set_closure_preference` needs, not a
whole preferences surface — `"suggest"` stays real, tested, and
callable (useful for us to set programmatically later), just not
something a person ever sees a button for.

**Retuned `DEAD_WEIGHT_SCORE_THRESHOLD` a second time, same lever as
the first retuning, tighter target: 1.5 → 2.25.** Walking through the
exact standalone-tab scenario above (a recurring errand tab, e.g. two
~90-second visits placing a grocery order on consecutive days, then
quiet for weeks) against the first retuning's numbers showed it took
**~18 days** to cross the bar — asked to bring that closer to two
weeks specifically. 2.25 lands that exact pattern at ~14 days without
moving `DEAD_WEIGHT_MIN_DAYS` (still 5) or disturbing shorter/shallower
visits, which were already gated by the day floor rather than the
score threshold. Verified in
`test_a_recurring_errand_tab_flags_within_two_weeks_not_eighteen_days`.

**`QUICK_LOOKUP_SCORE_THRESHOLD` was caught and fixed during testing, not
after**: an initial value of 0.5 was structurally unreachable, since the
extension's own `MIN_FOCUS_DURATION_MS` floor (750ms) means no real event
ever reaches the engine below `reinforcement_increment(750ms) ≈ 0.56` —
quick-lookup detection would never have fired on real data. Raised to
2.0. Two test-construction bugs were also found the same way: a
"Tier 0 never evicted" test failed because a *different*, legitimately
relocatable target's symmetric edge pull was mistaken for the Tier 0
target being moved, and a dead-weight test's edge weight decayed below
the eviction threshold before 14 days were up, misrouting the tab into
the eviction branch before dead-weight was ever checked — both were
test-setup issues, not bugs in `maintenance.py` itself, and both are
fixed in `engine/tests/test_maintenance.py`. Validated against real data
too: zero false positives against the real Tier 0 groups (nothing's over
14 days stale yet, and nothing not-Tier-0 exists yet to evict).

**Two organize modes (basic vs. an opt-in "deep clean" that can touch
Tier 0 except pinned tabs) were a recorded decision at this point in
the project, not yet built** — see the design-decision entry above.
Everything described in this section was basic-mode behavior only;
deep clean didn't exist in any form yet. (It's since been built — see
the dedicated "Deep clean mode" entry further down in Current status.)

**Group ordering (§5.6) is also done now.** `ordering.py`'s
`compute_group_order` ranks non-Tier-0 groups by `last_focused_at`
descending (never-focused groups sort last, tie-broken by
`created_at`) and packs them into position values starting right after
the highest Tier 0 position — Tier 0 groups' own `position` is never
touched. `db.touch_group_last_focused` (called from `bridge.py`'s
`handle_event` on every real `focus` event whose target currently has
a `group_id`) is what feeds it real data, with a `ts <` guard so an
out-of-order/delayed event can never move a group's recency backwards.
**Documented design call** (§5.6 doesn't itself resolve this): since a
frozen Tier 0 position and a live recency ranking can conflict, Tier 0
groups always sit ahead of every non-Tier-0 group as a block, rather
than a recently-focused engine group ever being allowed to outrank an
old, stale Tier 0 group visually — a simple, stated reading of "never
auto-reordered," not a claim it's the only valid one. Revisit once
there's real usage to judge it against. No separate shuffle-suppression
logic was needed to satisfy "stable/inactive groups don't shuffle
position on every run": because `last_focused_at` only ever moves
forward, the relative order between any two groups whose
`last_focused_at` hasn't changed since the last run is time-invariant,
so calling `compute_group_order` on every run is naturally a no-op for
anything that hasn't had new activity — verified explicitly in
`engine/tests/test_ordering.py`.

**`request_organize` is wired now — done.** `organize.py`'s
`build_organize_plan` is the entry point: runs `maintenance.py` first
(evictions/relocations applied directly, "weak everywhere" targets
ungrouped into `refiled`/`quick_lookup`), then `clustering.py` on
whatever's ungrouped at that point — including targets `maintenance.py`
just refiled, so a target freed up mid-run is eligible for a new
cluster in the *same* organize call rather than needing a second one —
then `ordering.py` last, once membership has fully settled. Returns
`{"type": "organize_plan", "groups": [...], "evictions": [...]}`;
`groups` entries use `target_ids`, not SPEC.md §7's literal `tab_ids`
proposal, since a group can hold app/file targets too and SPEC.md marks
these field names explicitly open. `dead_weight`/`quick_lookup` are
deliberately excluded from the plan — SPEC.md §5.4 calls dead weight "a
closure recommendation... needs consent," not an organize action, so
those stay for `request_rundown` to surface instead.

**Open question surfaced while building this, not yet decided:**
`build_organize_plan` never deletes a group, so a group that
`maintenance.py` empties out (or that a quick-lookup target was the
last member of) still appears in the plan with `target_ids: []` rather
than disappearing. Whether an emptied group should be auto-removed
(and if so, whether that applies to Tier 0/user-named groups the same
as engine-created ones) is genuinely unresolved — SPEC.md doesn't
address it, and it sits close to the two-button trust model's
reversible/destructive line without being clearly on either side.
Revisit before the extension actually starts executing `organize_plan`
responses, since an empty Chrome tab group lingering forever is a real
UX question, not just an engine one.

**`request_rundown` is wired now — done.** `rundown.py`'s
`build_rundown` is **read-only**, unlike `organize.py`: it calls
`maintenance.maintain_groups(..., dry_run=True)` (a new parameter added
for exactly this) so viewing the Now panel's decay report can never
itself relocate or ungroup a target — only pressing Organize is allowed
to change placement. Same detection logic either way (one code path, so
the two can't disagree about what counts as weak/dead). Adds
`maintenance.find_dead_groups` for SPEC.md §5.5's *other* decay level —
a whole group gone stale, not just one tab inside an active
group — using `groups.last_focused_at` directly (the same recency
signal `ordering.py` already reads) rather than an aggregate of member
scores, and applying even to Tier 0 groups (dead-visibility, not
placement). Returns `{"type": "rundown", "dead_groups": [...],
"dead_tabs": [...], "quick_lookup": [...], "evictions": [...],
"resource_cost": []}`. Two honest gaps, not silently papered over:
`evictions` here means "would be recommended right now," not "already
happened" — there's no persisted log of past organize runs to report
instead (that's `observations`, §8, not started); and `resource_cost`
is hardcoded to `[]` because SPEC.md §8.1 requires real OS-level
memory/CPU/battery numbers that only an app-side sensor can produce,
and nothing in the bridge-2 protocol carries that data yet — SPEC.md
itself says faking a number here is worse than omitting it. (Both
`observations` and a real `resource_sample` message have since shipped
— see their own "Current status" entries further down; `resource_cost`
is no longer hardcoded, it's just still usually empty in practice,
honestly, since no sensor calls it yet.)

**Session detection and persistence (§10) are also done now** —
`sessions.py`'s `record_session_activity`, wired into `bridge.py`'s
`handle_event` on every real `focus` event, is the priority piece per
SPEC.md's own explicit urgency: "log at session-level granularity from
the first commit... this data cannot be backfilled." A session
continues if the gap since its `last_activity_at` (a new column,
backfilled the same way `groups.reorder_count` was) is within
`SESSION_GAP_MS` (30 minutes, a starting guess); otherwise the old
session closes — named from its actual members via
`clustering.suggest_cluster_name`, reusing the exact same Tier-3-LLM
substitute already used for group naming, per SPEC.md's own "same call
used for group naming" instruction — and a fresh one starts. Closing is
lazy (only happens when the *next* event arrives after the gap, not by
a background timer), same "no user ever presses save, and nothing
proactively scans for staleness" spirit as everywhere else in this
engine; the stored `ended_at` is still accurate once written, just
possibly written late. `request_sessions`/`request_session_restore` are
wired too — `list_sessions` reads stored sessions directly (no
placement logic to speak of), and `build_session_restore_plan` returns
`{tabs, apps, files: [], window_bounds: []}`. **`files`/`window_bounds`
are always empty, not a bug** — §10.1/§10.2 need accessibility-API work
in the app-side sensors (which document is open in an app, its window
placement) that doesn't exist in either `app_sensor.rs` or a macOS
equivalent yet; reporting empty lists honestly rather than a plan that
silently can't do what it implies, same "report what's real" principle
as `rundown.py`'s `resource_cost`.

**§8.2 (reopen → bookmark offer) is done — the first observation type
built, matching SPEC.md's own explicit sequencing** ("the first
observation type most likely to prove itself within days of install").
`observations.py`'s `find_reopen_bookmark_candidates` requires all four
of SPEC.md's conditions, not just a high reopen count — SPEC is
explicit that a reopen-count-only trigger "fires constantly and wrongly
on things like an inbox": high reopen count over a meaningful span
(`REOPEN_COUNT_THRESHOLD`, `MIN_SPAN_MS`), low co-occurrence with the
user's regular clusters (`LOW_COOCCURRENCE_WEIGHT_MAX`, via
`graph.edges_for_target` — this is specifically what excludes an inbox,
which usually sits inside a dense daily-routine cluster), irregular
spacing between opens (`IRREGULAR_GAP_MIN_CV`, the coefficient of
variation of inter-visit gaps — a daily habit's gaps cluster tightly,
a "keep hunting for it" pattern doesn't), and not already
pinned/bookmarked. Detection runs hourly (`main.py`'s new
`_observations_loop`, alongside the existing rollup loop) and persists
candidates to the `observations` queue, deduplicated against anything
already pending for the same target. `request_observations`/
`resolve_observation` are wired (new message names, not in the
migration doc's original literal list — message shapes are explicitly
marked OPEN there).

**Retuned immediately after: `MIN_SPAN_MS` 7 → 3 days.** Checked
whether any of the four thresholds were secretly unreachable the same
way `maintenance.py`'s dead-weight thresholds once were — they weren't;
a realistic bursty "hunting" pattern (quick, then a few days, then
quick again) clears `IRREGULAR_GAP_MIN_CV` comfortably even right at
the old 7-day span floor, so there was no hidden bug this time. But 7
days undercut SPEC.md's own framing of this specific observation type
as the one that should "prove itself within days of install" (as
opposed to "weeks" for every other type) — a same-session flurry (5
quick reopens in one sitting) has a span of minutes regardless, so a
long span floor was mostly buying latency, not real protection against
false positives. Verified the shorter floor still isn't trivially easy
to satisfy: the same bursty pattern still clears the CV bar comfortably
compressed into 3 days, not just barely. Verified in
`test_bursty_pattern_triggers_within_three_days_not_a_week`.
`MIN_GAPS_FOR_IRREGULARITY` was checked too and is *not* redundant with
`REOPEN_COUNT_THRESHOLD` the way it might look — `visits`
(`db.visit_count`) includes rolled-up history older than
`rollup.RETENTION_DAYS` (30 days), but gap computation only ever reads
raw `events`, which the rollup job deletes past that same window; this
guard is what catches a target whose total count is inflated by old,
rolled-up visits but has too few *recent* raw ones to say anything
about irregularity.

**Correction: `targets.bookmarked` already existed in the schema** —
earlier in this project it was described as never implemented, which
was wrong; the column has been there from the start, just completely
unwired until now. It's set here only by this module's own accept
action, though — there's no real Chrome-bookmarks sync (`chrome.bookmarks`
API integration on the extension side, mirroring `sync_groups`'s Tier 0
bootstrap pattern) built, so it can't yet detect a page the user
bookmarked independently in Chrome. Stated limitation, not a hidden one.

**Decline feeds back into the threshold, per SPEC.md's own words**
("this is a correction — feed it back into the rule system so the
threshold adjusts for similar future cases") — implemented as a
per-profile adaptive threshold (`profiles.reopen_bookmark_decline_count`,
`DECLINE_THRESHOLD_STEP`), same "adaptive to this profile's own
history, not one fixed number for everyone" pattern as `rules.py`'s
reorder-freeze threshold. Accept marks `targets.bookmarked = 1` as the
durable record; actually filing a real Chrome bookmark into the
matching cluster's folder is extension-side execution, same
"engine decides, client executes, nothing sends the trigger yet" gap
as `organize_plan`.

**`dock_order` and quit-candidate identification (SPEC.md §9.1) are
done — the first engine-track work this project has built specifically
to unblock the sensor cofounders' next tasks, not just our own.**
`ordering.py`'s `compute_dock_order`/`dock_order` mirror
`compute_group_order` exactly (Tier 0 apps — `dock_manually_positioned`
— keep their position and sit ahead of everything else as a block; the
rest are recency-ranked and packed in after), with one real
simplification: an app IS the target being positioned, not a container
of other targets the way a group is, so `targets.last_seen` (already
maintained by every `upsert_target` call) is a direct recency signal on
its own — no `last_focused_at`-style derived tracking column was
needed the way group ordering required one. `dock_order` now rides
along in `organize_plan`'s response, a field the bridge-2 protocol
sketch anticipated early on but never implemented.
`maintenance.find_quit_candidates` is simpler than tab dead-weight on
purpose: SPEC's own framing for apps is "quitting *idle* applications,"
not "apps you've stopped needing entirely," so it's pure idle-time
(`QUIT_CANDIDATE_MIN_IDLE_MS`, 2 hours — SPEC's own example is "idle
4h," hours not days, since a running app costs real RAM/battery in a
way an inert tab mostly doesn't) against `targets.quit_allowed`, now
surfaced in `rundown.py`'s response. Both new `targets` columns
(`dock_position`/`dock_manually_positioned`/`quit_allowed`) default to
0 for every existing app — `quit_allowed` in particular means
`find_quit_candidates` honestly returns `[]` in practice today, since
the allowlist picker is UI/onboarding work that doesn't exist yet.
9 new tests (155 total, all passing).

**§8.4 the learned-about-you ledger is done.** `ledger.py`'s
`build_ledger`/`delete_ledger_entry`, wired as `request_ledger`/
`delete_ledger_entry`. Deliberately scoped to *generalizable* rules and
profile-level adaptive behavior, not every individual Tier 0
correction — a pinned or manually-grouped tab is already visible to the
user directly (it's just sitting there, correctly placed), so listing
every one would turn "provable in three seconds" into an unreadable
dump. What actually needs surfacing is the *invisible* stuff that
shapes future, not-yet-seen behavior: `domain_group` rules, `domain_closure`
`"protect"` entries (`"suggest"` never appears — `rules.py`'s
UI-exposure decision), corrections to an *engine-created* group's
position/color (`groups.source = 'engine'`, deliberately excluding
Tier 0 bootstrap groups — capturing a group the user already built in
Chrome isn't the engine inferring anything, it's just recording what
was already true), and the two adaptive thresholds (`rules.py`'s
reorder-freeze, `observations.py`'s reopen-bookmark threshold), shown
only once they've actually diverged from the shared default. Deletion
is real, not cosmetic: a rule is actually removed; a group's Tier 0
flag is cleared without touching its current position/color (routed
around `db.update_group_position`/`update_group_color`, which always
overwrite the value itself — a raw flag-only `UPDATE` was needed
instead); a threshold resets its underlying counter to 0, handing the
profile back the default behavior. 14 new tests (169 total, all
passing).

**§8.3 context-split detection is done — the second observation type in
`observations.py`.** Deliberately reuses connected components (the same
BFS primitive `clustering.py` uses) rather than a separate
community-detection algorithm: two clusters found as *separate*
connected components are "near-disconnected" from each other by
construction (no qualifying edge between them, or they'd be one
component). "Dense" is `MIN_CONTEXT_SIZE` (5) members; "sustained over
roughly a week" is checked via the *oldest* reinforcement among a
component's internal edges (`MIN_SUSTAINED_SPAN_MS`, 7 days) — a
pattern from one busy afternoon can't qualify no matter how tightly
connected. "Suggest once; if declined, don't re-suggest" is read
literally, not "once per specific pair of clusters" (membership drifts
over time, making a per-pair identity fragile to key on): at most one
`context_split` observation ever exists per profile, full stop, checked
before detection even runs. `resolve_observation` needed no new
special-cased accept/decline handling — v1 execution ("separate browser
windows") is entirely extension-side, so accepting just means the
client executes it; nothing here changes engine state either way,
unlike the reopen-bookmark flow's `bookmarked` flag. Runs in the same
hourly `_observations_loop` as the reopen-bookmark detection. 9 new
tests (178 total, all passing).

**Deep clean mode is done.** `maintenance.MODE_BASIC`/`MODE_DEEP_CLEAN`
(plain strings, since `mode` crosses the bridge-2 wire as JSON) thread
through `maintain_groups`, `ordering.compute_group_order`, and
`ordering.compute_dock_order`. In `maintain_groups`, the `if not
manually_grouped:` gate that protects Tier 0 tabs from
eviction/relocation/refiling becomes `if mode == MODE_DEEP_CLEAN or not
manually_grouped:` — the pinned check above it is untouched and runs
unconditionally, since SPEC.md gives pinned no decay-visibility-style
carve-out in either mode. Both `ordering.py` functions get the same
treatment: in deep clean, `tier0 = []` and every group/app goes through
the ordinary recency-sort path, instead of being split out and kept
permanently ahead of everything else. `organize.build_organize_plan`
and `rundown.build_rundown` both take `mode` (validated against
`maintenance.VALID_MODES`, raising `ValueError` on anything else — this
surfaces as a real `{"type": "error"}` response once it crosses
`bridge.py`'s `request_organize`/`request_rundown` handling, which reads
an optional `"mode"` field off the message and defaults to `"basic"`
when absent) and both echo `mode` back in their response so a client can
confirm what actually ran. `rundown.py`'s pass-through matters
specifically because it's the read-only preview: a client can show "if
you ran deep clean right now, here's what would move" without ever
applying it, same `dry_run=True` guarantee basic mode already had.

**Retuned immediately after, from explicit product direction, before
this was ever used for real**: lifting the Tier 0 gate alone under-
delivers on what deep clean is actually *for* — a user who feels like
*nothing* about their current organization is right, opting in
expecting a visibly bigger reorganization, not just "the handful of
locked things are now unlocked." An ordinary, never-Tier-0 tab already
goes through eviction/relocation in *both* modes, so if its weights sit
just short of `HOME_WEIGHT_THRESHOLD`/`RELOCATION_WEIGHT_THRESHOLD`,
basic mode already leaves it alone regardless of the Tier 0 question —
deep clean needed to be more willing to act on that same borderline
signal too, not just on Tier 0 overrides. `maintenance._weight_thresholds`
does this: `DEEP_CLEAN_WEIGHT_SCALE` (0.5, a deliberate middle setting,
not the most aggressive value that would still work — "a medium amount
further... not too too far," per the exact framing given) is applied in
*opposite* directions to the two comparisons, since they're opposite
comparisons — `HOME_WEIGHT_THRESHOLD` is **divided** by the scale
(raising the "well-homed enough to leave alone" bar makes weak-at-home
trigger more readily), `RELOCATION_WEIGHT_THRESHOLD` is **multiplied**
by it (lowering the "strong enough elsewhere" bar makes relocation
trigger more readily). Getting the direction backwards (scaling both
down uniformly, the first attempt) would have made deep clean *less*
aggressive than basic, not more — caught before it shipped, by working
through what each comparison actually needs to become easier to
satisfy, not just applying one constant symmetrically because it looked
consistent. `organize.build_organize_plan` applies the matching
lower-the-bar treatment to `clustering.py`'s `MIN_CLUSTER_EDGE_WEIGHT`
(multiplied by the same scale) so clustering is also more willing to
form a brand-new group out of weakly-connected ungrouped targets, not
just relocate/evict existing placements — `clustering.py` itself needed
no code changes, since `cluster_ungrouped_targets` already accepted an
overridable `min_edge_weight` parameter. Closing/dead-weight visibility
is completely untouched by any of this — only placement/ordering/
clustering aggressiveness, consistent with the original recorded
decision that deep clean never becomes more autonomous about deletion.

**Deliberately narrower than the original recorded decision's literal
wording, and worth flagging rather than quietly shipping a partial
version:** that decision described `manually_colored` becoming fair
game for "renaming" in deep clean, alongside `manually_grouped`/
`manually_positioned`. Nothing in this engine, in either mode, actively
renames or recolors an existing group — `clustering.py`'s naming/coloring
only ever fires when creating a brand-new group, never as an edit to
one that already exists. So "renaming becomes fair game" is only true
as an *emergent* effect here: if deep clean empties out a hand-named
Tier 0 group by relocating/evicting all of its members, and clustering
later re-forms some of those same targets into a new cluster, that new
group gets an engine-chosen name/color — the user's original group
name isn't preserved, but nothing here reaches into the old group row
and edits it directly either. Revisit if a real "rename/recolor an
existing group in place" mechanism ever gets built for another reason;
it wasn't invented from scratch just to satisfy this one clause. 12 new
tests (197 total, all passing) — including two that specifically prove
the "more aggressive on ordinary, non-Tier-0 signal" behavior above:
a plain (never-manually-grouped) tab whose weights sit between the two
modes' now-different thresholds gets left alone in basic mode and
relocated in deep clean, and an ungrouped pair whose combined edge
weight sits between the two modes' clustering thresholds gets left
ungrouped in basic mode and clustered in deep clean.

**Notification delivery (§8's guardrails) is done for the two
observation-queue-based types — reopen-bookmark and context-split —
with one honest, explicitly-scoped-out piece: the rundown's
dead-group/dead-tab weekly digest.**

**Re-scoped from how this was previously described here, worth stating
plainly rather than quietly correcting: the "real, unsolved architecture
gap" (bridge 2 having no mechanism for the engine to push an unprompted
message onto an already-open connection) turned out not to be a
blocker at all, once worked through.** `_observations_loop`
(`main.py`) only ever generates new observations hourly — a client that
periodically calls `request_observations` and fires a real OS
notification for any unresolved `channel == "push"` entry it hasn't
already shown gets an outcome indistinguishable from true engine-push,
at a small fraction of the complexity (no persistent bidirectional
connection, no client-registry on the engine side, no new Rust-side
listener loop). "Real OS notification" in SPEC.md's own wording is
about which API the *client* calls to display it, not about how the
client learns an observation exists. So the actual gap was never the
transport — it was that nothing decided *which* observations should be
push-worthy in the first place, which is the part that's genuinely
engine-track work and is what's built now:

- `observations.py`'s `_should_push` combines two independent,
  fully-tested checks: **per-kind setting** (`notification_settings`,
  via new `db.get_notification_setting`/`set_notification_setting`) —
  an explicit stored value wins, and absent one, SPEC.md's own
  "conservative default at launch" applies (`DEFAULT_PUSH_ENABLED_KINDS
  = {REOPEN_BOOKMARK_KIND, CONTEXT_SPLIT_KIND}`, everything else
  defaults to queue-only); and **the hard global daily rate limit**
  (`notification_rate_limit`, via new
  `db.get_notification_rate_limit`/`set_notification_rate_limit`,
  defaulting to `DEFAULT_MAX_PUSH_PER_DAY = 2` matching the schema's own
  `DEFAULT 2`) — counted across *all* kinds together, per SPEC's "the
  failure mode is cumulative noise, not any single type," using the
  same day-bucketing convention (`ts // DAY_MS`) as every other
  day-scoped check in this engine.
- Both `create_pending_observations` and `create_context_split_observation`
  call `_should_push` at creation time and persist the decision directly
  — `channel` is `"push"` or `"queue"`, and `pushed_at` is set the
  moment the engine *decided* to push, not a delivery confirmation from
  a client (there is no round-trip for that, by design — see above).
  `list_observations` now also returns `pushed_at`.
- New bridge messages, both real upserts against the two schema tables:
  `set_notification_setting` (`{"kind", "push_enabled"}`, already
  sketched in the migration doc's protocol list) and
  `set_notification_rate_limit` (`{"max_per_day"}`, not in that sketch
  but the same "extend message types as implementation surfaces gaps"
  allowance) — this is the actual mechanism behind SPEC's "every type
  individually toggleable off, permanently, in one action" and "a hard
  global rate limit... user-adjustable" guardrails. Both validate their
  input and return a real `{"type": "error"}` rather than silently
  accepting garbage (`set_notification_rate_limit` explicitly rejects a
  bool for `max_per_day`, since `bool` is a subtype of `int` in Python
  and `True` would otherwise silently become `1`).
- **Client-side responsibility, stated rather than glossed over**: since
  this is polling, not push, a client is responsible for its own
  display-dedup (tracking the newest `created_at` it's already shown a
  notification for) so re-polling the same still-unresolved observation
  doesn't fire the OS notification a second time. Nothing here can solve
  that from the engine side — it's inherent to any polling design, same
  as the "nothing sends this trigger from the extension yet" gap noted
  for several other engine-decided/client-executed mechanisms in this
  file.

**Deliberately out of scope, flagged rather than silently left
unbuilt**: SPEC.md §8's separate rundown guardrail — "the dead-group/
dead-tab rundown does not push daily... if pushed at all, batches into
at most one digest per week" — is not covered by any of this.
`rundown.py`'s findings are computed live on every `request_rundown`
call and never persisted, so there's no row to attach a
`channel`/`pushed_at` to and no existing weekly-cadence job (unlike
`_observations_loop`'s hourly one) to track "has a digest already gone
out this week." Building that needs its own persistence + batching
mechanism; this pass only closes the gap for the two types that already
flow through the `observations` table. 10 new tests (207 total, all
passing).

**§8.1 resource cost's engine-side half is done now — `resource_cost.py`
(new file), storage/decision logic only, still honestly returning `[]`
in practice today.** Same pattern as `dock_order`/quit-candidates before
any sensor executed against them: build the real mechanism and a
concrete message contract now, so whichever track picks up the sensor
capability has something to build against, rather than leaving it
theoretical.

- A new `resource_samples` table (one row per profile/target/timestamp,
  `memory_bytes`/`cpu_percent`, either nullable) — deliberately not
  folded into the existing `events` table, since a resource reading is
  a periodic gauge sample, not a focus/idle/close transition tied to a
  dwell duration, and doesn't fit `events`' column shape.
- A new bridge message, `resource_sample` (`{"target_id", "ts",
  "memory_bytes", "cpu_percent"}`, either numeric field optional but not
  both), handled by `resource_cost.handle_resource_sample` — the actual
  contract SPEC.md §8.1 gestures at ("both platforms have APIs for
  this — implementation detail for `app/`") for a sensor to eventually
  send real per-process numbers against, mirroring how `dock_order`
  gave Saarang's/Mukil's execution work a concrete field to consume.
- `resource_cost_for_target`/`all_current_resource_costs` report a
  target's most recent sample **only if it's fresh enough**
  (`SAMPLE_STALENESS_MS`, 15 minutes, a starting guess) — a stale
  reading from an app that's since quit or gone quiet is reported as
  "no current data," never shown as if it were live. `kind = 'app'`
  only, per SPEC.md's explicit "do not fake per-tab memory precision" —
  tabs get nothing from this module at all.
- **No battery-specific field exists, and that's deliberate, not an
  oversight worth revisiting casually.** SPEC.md's own worked example
  for this section ("idle 4h, 2.1GB, 12% CPU") is memory and CPU only,
  no battery number — its "battery: relative language only" guidance is
  about how to *word* a real battery claim once one exists, not license
  to approximate battery drain from CPU%. Real battery attribution needs
  OS power APIs (IOKit-style stats on macOS, an equivalent on Windows)
  neither sensor calls, a distinct and harder capability than reading
  process memory/CPU — fabricating one from CPU% would be exactly the
  kind of dishonest precision SPEC.md warns against, just relocated to
  a different field. Left unbuilt and stated as such, not quietly
  faked.
- **Browser-aggregate memory (the other half of SPEC.md's tab guidance
  — "report browser-aggregate memory + cheap flags instead") turned out
  to be buildable immediately, not blocked, once actually worked
  through** — an earlier pass through this file overstated the gap as
  needing "a way to identify which app target is the browser" as if no
  such mechanism existed; `app_sensor.rs` already has exactly that
  mechanism, `BROWSER_EXE_NAMES`/`is_browser_exe`, just built for an
  unrelated purpose (its own title-tracking fallback). `resource_cost.py`'s
  `is_browser_app_bundle_id` reuses that same recognition (bundle-id
  exact match on macOS, lowercase exe-filename-suffix match on Windows,
  since a Windows `app_bundle_id` is a full path, not a bare name) and
  `browser_resource_costs` reports a recognized browser's own
  whole-process cost as its own list — `rundown.py`'s new
  `browser_resource_cost` field — separate from `resource_cost` so a
  client can show it beside tab rows without ever attributing a number
  to an individual tab. No new sensor capability needed: once a browser
  sends the exact same `resource_sample` message any other app would,
  this just works.
- `maintenance.find_quit_candidates` now attaches each candidate's
  `resource_cost` and sorts by it — SPEC.md §8.1's own requirement,
  "resource cost... factors into sort order: idle+expensive outranks
  idle+free." A candidate with no current sample (the realistic case
  until a sensor sends one) sorts *after* every candidate with a real
  number, never before — unknown cost must never look cheaper than a
  known one. `rundown.py`'s `resource_cost` field now calls
  `all_current_resource_costs` instead of returning a hardcoded `[]`.
- **Still genuinely blocked on the sensor side** — this is the engine
  track's own §8.1 work being done, not §8.1 itself being done. Neither
  `app_sensor.rs` nor `app_sensor_macos.rs` calls any OS process-info
  API yet, and that capability isn't in either cofounder's current task
  list, same honest framing as `dock_order`'s "the decision is ready,
  the execution isn't" gap before Saarang/Mukil picked it up. 29 new
  tests across both passes (236 total, all passing).

**Still not started**: real per-process sampling on either sensor (the
remaining half of §8.1, now that the engine side is done — see
immediately above). The dead-group/dead-tab weekly digest is done now
too — see further down.

**A tab's time-share ("what percent of your time was spent here versus
everything else") is done — a product idea from this session, not
something SPEC.md specifies, built for the hover-popup UI idea raised
alongside the dock-clustering idea below.** `scoring.total_focus_ms`
sums real, undecayed focus duration for one target across both data
sources `target_score` already reads (raw `events` + rolled-up
`event_daily_rollups`) — deliberately *not* decayed or log-scaled like
`target_score`, since a literal "percent of your time" claim needs
literal clock-time totals, not an engagement score. `scoring.time_share`
divides a target's total by the profile's total across *every* tracked
target (tabs, apps, and files together, not just other tabs — "versus
everything else" read literally) and returns `None` rather than a
fabricated `0%` when the profile has no recorded focus time at all yet.
Wired as a new bridge message, `request_time_share`
(`{"target_id"}` → `{"type": "time_share", "target_id", "share"}`) —
a dedicated on-demand lookup rather than something batched into
`rundown.py`, matching the hover interaction it's for: computed exactly
when the user hovers, not pre-fetched for every target up front. 6 new
tests (242 total, all passing).

**Dock clustering's engine half is done — `clustering.cluster_apps`,
the decision logic for the "press a button, group dock apps into named
clusters" idea raised this session (not in SPEC.md).** Same connected-
components-over-decayed-co-occurrence-weight algorithm as
`cluster_ungrouped_targets`, restricted to `kind = 'app'` targets, but
deliberately simpler in two ways: no content-similarity signal (apps
have no `domain`, and distinct app titles essentially never share a
significant word the way two tabs about the same topic might, so
behavioral co-occurrence is the only signal that makes sense), and no
"ungrouped" filter (apps have no membership concept to be ungrouped
from — every eligible app is always a candidate). New, separate
constants (`DOCK_CLUSTER_EDGE_WEIGHT`/`MIN_DOCK_CLUSTER_SIZE`, same
starting value as the tab-clustering ones but independently tunable,
same reasoning as `CONTEXT_SPLIT_EDGE_WEIGHT` being its own constant).
`dock_manually_positioned = 1` apps are excluded, mirroring pinned-tab
exclusion — an app the user has manually fixed in the dock shouldn't be
swept into a computed cluster without consent. Wired as a new bridge
message, `request_dock_clusters` → `{"type": "dock_clusters",
"clusters": [...]}`.

**Naming was retuned immediately after, from explicit product
feedback: a "New Group" fallback (what reusing `suggest_cluster_name`
as-is would produce for most real app clusters, since distinct app
names essentially never share a significant word) was explicitly
rejected — a cluster's name must accurately account for what's actually
inside it, always, not read as a placeholder.** `suggest_dock_cluster_name`
is its own function, not a reuse: a dominant category wins if one
clearly does (`_APP_CATEGORIES`, a curated, deliberately incomplete map
of well-known apps to a category like "Communication"/"Development"/
"Design" — same "starting point, extend as needed" spirit as
`app_sensor.rs`'s `BROWSER_EXE_NAMES`, matched the same way on both
macOS bundle ids and Windows exe-file-name suffixes as
`resource_cost.is_browser_app_bundle_id` already does for browsers);
otherwise the cluster is named after its actual members
(`_join_app_names` — `"Slack & Zoom"`, or `"Slack, Zoom + 2 more"` past
three apps) — always accurate by construction, since it isn't inferring
anything, just describing real contents. A miss in `_APP_CATEGORIES`
(an app it doesn't recognize) is silent and harmless: it just falls
through to the name-join fallback, never a wrong category or a crash.

**Deliberately does not persist anything — a pure read, same as
`cluster_ungrouped_targets` before `apply_clusters`.** There's no
dock-cluster equivalent of the `groups` table, and inventing one now
risks guessing at a data model the not-yet-built overlay UI might not
even want (it may only ever want a freshly computed clustering on each
button press, never a saved one) — revisit once that UI exists and
actually needs one. The overlay window itself is separate, likely
UI-track work (Tauri can create an always-on-top window cross-platform
with no native code); Saarang's and Mukil's new hover-detection
feasibility spikes (see their task lists above) are about the *other*
idea from this session (a hover popup anchored to real Chrome tabs/OS
dock icons) and are independent of this — dock clustering doesn't need
either spike to land. 15 new tests across both passes (256 total, all
passing).

**The dead-group/dead-tab weekly digest is done — SPEC.md §8's own
separate rundown guardrail** ("does not push daily... if pushed at all,
batches into at most one digest per week"), previously flagged in this
file as the one remaining piece of notification delivery.
`observations.find_dead_weight_digest_candidate`/
`create_dead_weight_digest_observation` add a new `DEAD_WEIGHT_DIGEST_KIND`
observation, persisted through the same `observations` table (and so
automatically getting the same per-kind-setting/global-rate-limit
mechanism as reopen-bookmark/context-split) — but gated by its own
dedicated `DEAD_WEIGHT_DIGEST_MIN_INTERVAL_MS` (7 days) check first,
independent of and stricter than the shared daily rate limit, since
that limit alone would happily let a fresh digest through once a day.
Not in `DEFAULT_PUSH_ENABLED_KINDS`, so it defaults to queue-only like
every kind SPEC.md doesn't explicitly name as a launch default —
correct per spec, which only carves out reopen-bookmark and
context-split. Detection reuses the exact same functions `rundown.py`
already calls (`maintenance.maintain_groups(dry_run=True)` +
`maintenance.find_dead_groups`), so the digest can never disagree with
what the Now panel itself shows, and skips creating anything if there's
genuinely nothing dead to report — an empty "0 stale things" digest
would be noise, not a summary. Wired into `main.py`'s existing hourly
`_observations_loop` alongside the other two detection calls; the
7-day gate is checked inside the detection function itself, not by the
loop's cadence. 7 new tests (263 total, all passing).

### Full review pass (2026-09-13) — five real bugs found and fixed

Requested explicitly, not incremental feature work: a line-by-line pass
over the whole engine codebase looking for anything that needed fixing
before continuing. Scoped to the engine track (Python) specifically —
the Rust/JS sensor and extension code is under active, live-verified
development by Saarang/Mukil's own sessions with real hardware/browser
access this pass didn't have. Five real issues found, all fixed and
covered by new regression tests (185 total passing, up from 178):

1. **`rollup.py` silently inflated rolled-up `visit_count` with
   `close`/`idle` events** — the aggregation query had no `kind` filter,
   while `db.visit_count`'s raw-events side is explicitly
   `kind = 'focus'`-only. Since a `close` event exists for essentially
   every real tab, any target whose history aged past the 30-day
   retention window got its visit count silently inflated by however
   many close/idle events it had — corrupting `REOPEN_COUNT_THRESHOLD`,
   `HEAVILY_USED_VISIT_THRESHOLD`, and `QUICK_LOOKUP_MAX_VISITS` for
   targets old enough to have been rolled up. Not caught by existing
   tests, which only ever inserted focus events. Fixed by adding
   `AND kind = 'focus'` to the SELECT (the DELETE deliberately stays
   unfiltered — old close/idle events still need cleaning up, they just
   were never meant to count as visits).
2. **`clustering.py` could propose clustering an `app` into a Chrome tab
   group** — a strongly-co-occurring app (e.g. Slack open throughout a
   work session) had no `kind` filter keeping it out of the clustering
   candidate pool, but Chrome has no API to put a native app "in" a tab
   group at all. Fixed by restricting the pool to `kind = 'tab'`.
3. **`maintenance.py`'s standalone dead-weight loop double-covered
   apps** — the same missing `kind = 'tab'` filter meant an idle,
   ungrouped app could get flagged via the generic tab dead-weight
   heuristic (no corresponding UI action for an app) in addition to, or
   instead of, `find_quit_candidates`' dedicated allowlist+idle-time
   mechanism. Fixed the same way.
4. **`observations.py`'s context-split detection could include apps in
   a suggested split** — SPEC.md's v1 execution ("separate browser
   windows") is a tab/window concept an app can't participate in.
   Fixed by restricting the edge query to `kind = 'tab'` targets.
5. **`bridge.py`: an unguarded exception anywhere in `handle_message`
   silently killed the client's whole connection**, with no error
   response sent — every other error path in this bridge responds with
   a real `{"type": "error"}` message instead of dropping the
   connection; this was the one gap that didn't. Fixed with a broad
   `try/except` around the per-message dispatch in `_handle_client`'s
   loop.

Also corrected three doc comments that had gone stale as later work
landed (`rundown.py` still said observations "not started" after §8.2/
§8.3 shipped; `graph.py` and `scoring.py` still described
clustering/rundown/observations as unbuilt) — no behavior change, just
comments that no longer matched reality.

### Review pass #2 (2026-09-13) — the rest of the codebase

Follow-on to the pass above, explicitly scoped to what that one
skipped: the Rust code (`native_host.rs`, `lib.rs`, `app_sensor_macos.rs`,
`app_sensor.rs`), the JS extension (`background.js`, `manifest.json`),
and the docs (`CLAUDE.md` itself, `docs/COFOUNDER_SETUP*.md`,
`docs/NATIVE_MESSAGING.md`, `docs/MIGRATION-python-engine.md`). Same
honest caveat as before: this can check logic and cross-file
consistency, not runtime-verify against real Chrome/OS APIs the way
Saarang's and Mukil's own sessions did with real hardware in front of
them.

Found and fixed:

1. **`extension/manifest.json` declared a popup the extension has no
   business having.** `"action": { "default_popup": "popup.html" }`
   pointed at a trivial, never-built-out placeholder (`<h1>Tidepool</h1>`,
   dated to the repo's very first commit) that directly contradicted this
   file's own stated architecture — "the extension is a thin
   sensor/actuator with no UI of its own, analogous to a printer driver."
   Removed the `action` key from the manifest and deleted the orphaned
   `popup.html`. The extension keeps its `nativeMessaging`/`tabs`/
   `tabGroups` permissions and service worker untouched — this only
   removes a toolbar-click surface nothing was using.
2. **`docs/COFOUNDER_SETUP.md` and `docs/COFOUNDER_SETUP_WINDOWS.md`
   both cited a stale test count** ("75, as of this writing") left over
   from an early point in the project; the suite is at 185 now. Both
   updated to say 185.
3. **This file's own "Build order" section (step 3/step 4) had gone
   stale** in the same way `rundown.py`'s docstring had before pass #1:
   it still said group ordering and observations were "not started"
   (both shipped since), and listed grouping execution, dock reordering,
   allowlisted quit, and session capture/restore under Actions as
   uniformly "not started" when each is now done on at least one
   platform (some, like Lane 2's extension execution, fully). Rewritten
   to reflect what's actually done vs. still open — notably, "consented
   closing" (executing an actual tab close/app quit from a rundown
   recommendation) is confirmed still genuinely unbuilt, since no
   rundown UI exists yet to get that consent from.
4. **"Remaining v1 work division"'s engine bullet list had the same
   problem** — it still listed §8.3 context-split, §8.4 the ledger, and
   `dock_order`/quit-candidate identification as pending engine work
   that Saarang's and Mukil's execution tasks were waiting on, when all
   three shipped in the work documented earlier in "Current status."
   Rewritten to state plainly that this dependency is cleared and list
   only what's genuinely still open (resource cost, notification
   delivery, deep clean, embeddings).

Checked and found clean, no changes made: `native_host.rs` (pure relay,
correct length-prefix framing, correct engine-not-running fallback),
`lib.rs` (`#[cfg]` platform dispatch to the two sensor modules is
correct), `app_sensor_macos.rs`'s Lane 1 additions (`reorder_dock`'s
slot-preservation algorithm hand-traced and confirmed correct;
`request_graceful_quit` correctly never force-terminates),
`app_sensor.rs` (confirmed Saarang hasn't started Lane 1 Actions work
yet, consistent with his current calibration task, not a bug), and
`background.js` (thorough read, well-documented, no fix-worthy issues —
one already-considered tradeoff noted: the correction-suppression `Set`s
in `executeOrganizePlan` could theoretically leak an entry if an expected
Chrome event never fires, silently swallowing one future real correction;
assessed as low-probability, bounded to a single missed correction, and
already a deliberate design choice in that file, not something to
override unilaterally). `docs/NATIVE_MESSAGING.md` and
`docs/MIGRATION-python-engine.md` were read in full and are both still
accurate — no edits needed.

### Review pass #3 (2026-09-13) — one real bug found in `background.js`, missed by pass #2

Requested explicitly (the founder, this session): a full line-by-line
pass across the whole codebase, not scoped to the engine track this
time. The Python engine (all 24 files under `tidepool_engine/` and
`tests/`) was re-read in full and is clean — no new issues beyond what
prior passes already documented; 263 tests still pass. `native_host.rs`,
`lib.rs`, and `app_sensor_macos.rs` were also re-read and remain clean,
consistent with pass #2's findings. `app_sensor.rs` was read in full for
the first time (pass #2 had only confirmed Saarang hadn't started Lane 1
Actions work yet, not read the sensor logic itself) — also clean, the
title-debounce/UWP-identity/sleep-lock logic all hand-traced correctly
against their own doc comments.

**One real bug found in `background.js`, in code pass #2 explicitly
called out as "no fix-worthy issues" — worth flagging that correction
plainly, not just the fix itself.** `pendingAckTabIds` (now
`pendingTargetAcks`) is a FIFO meant to match each outstanding `focus`
event send to its ack, so the ack handler can learn `tabId ->
target_id`. But `bridge.py`'s `handle_event` returns `{"type": "ack",
"target_id": ...}` for *every* event kind, not just `focus` — a `close`
event (sent from `chrome.tabs.onRemoved`) gets the same
target_id-bearing ack shape. The old code shifted the FIFO on *any* ack
carrying a `target_id`, but only ever pushed onto it from a `focus`
send, never a `close` send. Concretely, this breaks under a realistic
interleaving: focus event for tab A sent (pushed), close event for
an already-known tab B sent (not pushed), a second focus event for tab
C sent (pushed) — the close event's ack, arriving between the two focus
acks, would shift the queue and steal the slot meant for tab C, setting
`tabTargetIds.set(C, targetOfB)` and silently dropping C's real
`target_id` when its own ack arrived next to an now-empty queue. This
plausibly happens during fast tab switching/closing (well within the
async native-messaging round trip), and corrupts `tabTargetIds` for the
misattributed tab — which every correction trigger and
`executeOrganizePlan` call reads to resolve a target's live `tabId`.

Fixed by queuing both `focus` and `close` sends in the same FIFO
(`pendingTargetAcks`, entries `{kind: "focus", tabId}` or `{kind:
"close"}`), so the ack handler always pops the *actual* corresponding
send regardless of interleaving, and only learns a `tabId ->
target_id` mapping from a `kind: "focus"` entry. Verified with
`node --check` (syntax only — this machine still can't load the
extension into real Chrome, same blocker pass #2 already documented in
"Extension-side execution" below); the mock-Chrome-API Node harness
mentioned there was not part of the repo and wasn't reconstructed for
this fix. Engine-side: re-ran the full Python suite (263 passed,
unaffected by this change, which touches only extension code).

No other issues found this pass.

### Real embeddings-based content analysis is done (2026-09-13) — SPEC.md §5.1 Tier 2 v1 scope

The one remaining engine-track item that wasn't blocked on a sensor
cofounder (see the "Next steps" entry this replaces). Shrihan chose a
**local embedding model over an external API call**, explicitly to
preserve the "entirely local" positioning for page text — the most
sensitive data type this product would ever touch.

- **`embeddings.py` (new)** — `fastembed` (Qdrant's ONNX-runtime-based
  library, no `torch` dependency), default model
  `BAAI/bge-small-en-v1.5` (384-dim), used as-is: a starting choice,
  not a measured one. This is the engine's first real runtime
  dependency (`pyproject.toml`, previously `dependencies = []`).
  Verified live (not just against tests): the exact motivating example
  from this file's own content-similarity entry above ("Best cast iron
  skillets" vs. "How to season carbon steel pans") scores 0.68 cosine;
  an unrelated pair ("...quarterly earnings report...") scores 0.39 —
  comfortably validates `EMBEDDING_SIMILARITY_MIN_COSINE = 0.6` against
  the case it was chosen for, not just asserted.
- **Raw page text is never stored durably.** A new
  `pending_embedding_text` table (db.py) stages it only until the next
  periodic embeddings pass computes a vector and deletes the row —
  bounded to a few minutes, never persisted long-term. Only the
  embedding itself lands in `target_embeddings`, a fixed 384-dim vector
  not practically reversible to the original text. Directly answers
  this file's own earlier-flagged concern ("materially more sensitive
  stored data than a title ever carries").
- **Content-hash caching**: `target_embeddings.content_hash` (sha256 of
  the page text) lets the staging step no-op when a tab's extracted
  text hasn't changed since it was last embedded — "cached per URL, pay
  once" per SPEC.md, done per-exact-content rather than per-URL.
- **Computed off the asyncio event loop thread, on purpose.**
  `bridge.py`'s `handle_event` only ever does the cheap part (hash +
  stage, synchronous, same as every other handler) when a tab focus
  event carries `target.page_text`. The actual model call — real CPU
  work, not the "fast local disk I/O" this bridge's existing
  blocking-is-fine reasoning covers — happens in a new
  `main.py._embeddings_loop` (every 5 minutes, shorter than the hourly
  rollup/observations cadence since clustering benefits from fresher
  embeddings) via `loop.run_in_executor`, so one slow embed call never
  stalls this single-threaded server's other concurrent client
  messages. `embeddings.process_pending` is a synchronous convenience
  wrapper around the same read/embed/store primitives, used by tests
  (with an injected deterministic fake `embed_fn`, never the real
  model) but deliberately not called by the real loop, which needs an
  `await` per item the synchronous signature can't express.
- **Injectable embedder, real model import deferred inside
  `default_embed_text`**, not at module top level — so importing
  `tidepool_engine.embeddings` (and this whole test suite's collection
  step) never depends on `fastembed` actually being installed. Every
  test injects a fake embedder; the suite stays offline-safe and fast
  (282 tests, ~0.5s, up from 263 — this work added no meaningful
  runtime, since no test ever touches the real model).
- **`clustering.py`**: `cluster_ungrouped_targets` now has three
  additive signals, not two — behavior, the existing title/domain
  heuristic (kept as a fallback for a target with no embedding yet, not
  replaced), and real embedding cosine similarity
  (`_embedding_similarity_weight`, threshold-gated at
  `EMBEDDING_SIMILARITY_MIN_COSINE = 0.6`, contributing
  `EMBEDDING_SIMILARITY_WEIGHT = 1.2` past that bar — same
  "strong enough to cross `MIN_CLUSTER_EDGE_WEIGHT` alone" tier as
  `SAME_DOMAIN_CONTENT_WEIGHT`, since a confident semantic match is at
  least as strong evidence as an exact domain match). One batch fetch
  (`embeddings.get_embeddings_for_targets`) prefetches the whole
  ungrouped pool's embeddings before the O(n²) pairwise loop, same
  pattern the existing `edge_rows` batch fetch already uses.
- **Extension side (`background.js`/`manifest.json`)**: new
  `extractPageText(tabId)` via `chrome.scripting.executeScript`
  (`document.body.innerText`, capped at `MAX_PAGE_TEXT_CHARS = 4000`),
  fails soft (returns `null`) on chrome://, extension pages, the PDF
  viewer, or any injection-blocked site — falls back to the existing
  title/domain signal for that tab, never blocks or errors the focus
  event. `flushCurrentFocus` is now `async` and `await`s extraction
  before sending, so `page_text` rides along as just another field on
  the same focus event rather than needing a second message/ack
  correlation — verified this doesn't reintroduce the ack-ordering bug
  fixed earlier this session, since extraction only adds latency before
  a send, never reorders sends relative to each other. **A real,
  visible permission scope-up**: `"scripting"` permission plus
  `"host_permissions": ["http://*/*", "https://*/*"]` — `activeTab`
  isn't sufficient here since extraction needs to run on ordinary
  programmatic tab switches, not just after a user gesture on the
  extension icon. Flagged plainly, not slipped in quietly, since this
  is the real cost of the local-model choice Shrihan made explicitly.
- **Now verified live end-to-end, against Shrihan's own real, everyday
  Chrome session — the blocker documented elsewhere in this file
  (`--load-extension` failing on Chrome 153.x) is specific to Mukil's
  machine, not universal.** Shrihan's machine (Chrome 152.0.7977.83)
  already had the extension loaded and the pipeline running live from
  before this session — the founder's own long-running engine process
  (up since the previous day, real browsing data already in it) was
  found still active mid-session. Verification: rebuilt
  `tidepool-native-host`, restarted the engine to pick up this
  session's code (self-healing — the native host and extension
  reconnect automatically, confirmed live), Shrihan reloaded the
  extension in `chrome://extensions` to pick up the new
  `scripting`/`host_permissions` grant, then switched a few real tabs.
  Confirmed at every stage against the live database, not just tests:
  `extractPageText` pulled real page text from real tabs (a
  `github.com` CLAUDE.md view, a YouTube video, a Google search, a
  GitHub OAuth redirect page — each correctly truncated at
  `MAX_PAGE_TEXT_CHARS`), staged it in `pending_embedding_text`, and
  (via a manual trigger of `embeddings.process_pending` against the
  real model, rather than waiting out the 5-minute loop) produced real
  384-dim embeddings, correctly cleared from the pending table after.
  Real cosine similarities looked sane on inspection — the two
  GitHub-related tabs (a repo file view, a GitHub OAuth page) scored
  highest of the six real pairs (0.57), just under
  `EMBEDDING_SIMILARITY_MIN_COSINE` — and `cluster_ungrouped_targets`
  ran clean against the real accumulated data with no errors. One
  honest gap left: this verified the pipeline mechanically works, not
  that its output is *good* — the real clustering run mostly surfaced
  a same-domain YouTube cluster (dozens of tabs), which is the existing
  domain-matching signal doing its job on genuinely YouTube-heavy real
  history, not evidence the new embedding signal is tuned well; that
  needs real usage over time to judge, same as every other threshold in
  this engine.
- **Known, stated limitation, not solved here**: swapping the
  embedding model later would silently mix incompatible-dimension
  vectors between old and new `target_embeddings` rows, since
  `content_hash` isn't keyed to a model version. No `model_version`
  guard column for v1 — clearing `target_embeddings` by hand is the fix
  if the model ever changes, not something handled automatically yet
  with only one model ever in play.

### Next steps (engine track), in order

`dock_order`/quit-candidate work, the learned-about-you ledger,
context-split detection, deep clean mode, per-kind/rate-limited
notification delivery for the two observation-queue types, §8.1
resource cost's engine-side half, dock-clustering decision logic and
naming, per-tab time-share, the dead-group/dead-tab weekly digest, and
real embeddings-based content analysis (previously top of this list)
are all done — see above.

1. **A new, small bridge message to fix a confirmed, systemic gap in
   §8.1 resource sampling — genuinely engine-track work, not sensor
   work, and worth prioritizing.** §8.1's sensor-side half is done now
   on both platforms (Saarang's `app_sensor.rs`, Mukil's
   `app_sensor_macos.rs`, both verified live) — but both independently
   hit, and documented, the identical structural gap: a target's
   `target_id` is only ever learned from a *completed* dwell's ack
   (`handle_event`'s response to a real `focus`/`idle` event), so an app
   that's been continuously focused since the sensor started — no
   switch, no idle, no lock in between — never gets its `target_id`
   learned, and can never be resource-sampled no matter how long it
   stays focused. This is exactly the case someone would most want
   memory data for (leaving one app, e.g. an IDE or a browser, focused
   for hours), not an edge case. The same root cause almost certainly
   affects `extension/background.js`'s `tabTargetIds` too, for the same
   reason — a tab focused continuously since a service-worker restart
   never gets re-acked either. Two independent sensor implementations
   hitting and documenting the same gap is a real signal this belongs
   here, not as a third independent per-sensor workaround (which would
   be duplicative and could drift inconsistent across three codebases).
   **Concrete proposed shape, not prescriptive**: a lightweight
   `resolve_target` message — takes a bare `target` descriptor (same
   shape `handle_event`'s `target` field already takes), calls the
   existing `_resolve_target`/`db.upsert_target` path to find-or-create
   the target row and return its id, but — unlike `handle_event` —
   inserts no `events` row and touches no scoring/graph/session state at
   all. Purely "give me this identity's id if it exists, or create it,"
   decoupled from "a dwell happened." Each sensor would call this once
   per currently-tracked-but-unresolved identity per sample tick (cheap
   and infrequent, same cadence as the sampling tick itself), not on
   every observation.
2. **The empty-group question, downgraded but not fully closed** — Lane
   2's `organize_plan` execution (see "Extension-side execution" below)
   resolved the user-facing half: Chrome has no concept of an empty tab
   group, so a plan group with no members just has nothing to create or
   update, visually. The engine's own `groups` row for it still isn't
   deleted, though — a real, still-open data-hygiene question (does a
   long-empty engine-side row ever get cleaned up), just no longer
   blocking anything visible.
3. **File tracking (§10.1) and window layout (§10.2)** — both in-scope
   for v1 per SPEC.md, both blocked on accessibility-API work in the
   app-side sensors (not the engine track itself) that doesn't exist
   yet on either platform. Once that lands, `sessions.py`'s restore
   plan needs to actually populate `files`/`window_bounds` instead of
   always returning them empty.

Two things adjacent to this track but NOT in it, worth knowing about --
**both now done, on the extension side, as of Mukil's Lane 2 work (see
"Extension-side execution" below), not by this track**: `organize_plan`
execution and correction-message triggers. `native_host.rs` was always
just a dumb relay for the former; the engine-side correction handling
(see the Tier 1 entry above) was always real and tested, just missing a
trigger. Both gaps are closed now, with one honest caveat each -- see the
dedicated section below for specifics.

Windows: bridge 2 is a loopback TCP socket (§2.4), which needs no
platform-specific code — the earlier Unix-socket/named-pipe design (§2.3)
would have needed a real Windows implementation that was never built, but
that whole problem no longer exists. Not yet verified on an actual
Windows machine, but nothing in bridge 2 is platform-conditional anymore,
unlike the code it replaced.

`app/src/` (the actual UI) is still Tauri's default template — do not
assume any panel, onboarding flow, or visual design from `SPEC.md` §6
exists in code yet.

## The Windows app sensor

`app/src-tauri/src/app_sensor.rs` (Windows-only, `#[cfg(windows)]`,
spawned from `run()` in `lib.rs` alongside `spawn_engine()`) uses the
`windows` crate (Microsoft's own maintained bindings, already pulled in
transitively by Tauri/wry, so no new unmaintained dependency) to watch
`EVENT_SYSTEM_FOREGROUND` via `SetWinEventHook` — Windows calls back the
instant the foreground window actually changes, so dwell durations are
bounded by real event timestamps, not by polling granularity (an earlier
version of this file polled `GetForegroundWindow` every 2s; that's why
early test data showed suspiciously round 2.0s/4.0s durations). Process
identity comes from `GetWindowThreadProcessId` +
`QueryFullProcessImageNameW`; idle detection has no equivalent OS event,
so `GetLastInputInfo` is still polled on a short timer (`IDLE_POLL_INTERVAL_MS`)
purely to notice idle transitions, decoupled from focus-switch accuracy.
On every foreground change it flushes the previous app's dwell time as a
`focus` event (mirroring `extension/background.js`'s flush-on-switch
pattern for tabs exactly); after 3 minutes with no input it flushes the
current app and sends an `idle` event, then starts a fresh focus period
whenever input resumes. Sleep and session lock/unlock are handled as
their own, more immediate transitions on top of this no-input timer —
see "Sleep and lock are real transitions, not an idle-timer guess" below.

**Thresholds calibrated against a real day of usage, not left as
first-guess numbers.** `IDLE_THRESHOLD_MS` (3 min), `MIN_FOCUS_DURATION_MS`/
`MIN_TITLE_CHANGE_INTERVAL_MS` (750ms), and `IDLE_POLL_INTERVAL_MS` (1s)
started as untuned guesses, same spirit as `background.js`'s
`MIN_FOCUS_DURATION_MS`. Checked against ~10 hours of real, continuous
usage (not synthetic tests) and kept unchanged — the data gave no reason
to move them:

- Every one of the 5 idle transitions that fired that day was preceded
  by a genuinely long real absence before the next resume (297s, ~4.6h,
  ~3h, ~1.7h, 167s) — no instance of idle firing while still plausibly
  reading/engaged, so 3 minutes isn't too eager.
- 29 of ~99 focus events landed under 2s, but 26 of those (90%) were
  `chrome.exe` — almost certainly Gmail's tab, whose title flickers
  between states, which is `MIN_TITLE_CHANGE_INTERVAL_MS`'s debounce
  mechanism correctly chunking a real, sustained session into ~750-970ms
  slices rather than losing that time (see the debounce section above).
  Only 3 short events all day belonged to a non-browser app — isolated
  single blips, not a pattern suggesting the noise floor is too
  permissive.

Confirmed against the day's actual subjective experience too, not just
the numbers — nothing felt off. Revisit if a future day of real use
shows a different pattern; this isn't a claim these are the permanently
correct values, only that a real day of data didn't contradict the
original guesses.

It contains its own small `EngineClient` (TCP, newline-delimited JSON,
one request per response) — a deliberate duplicate of the one in
`native_host.rs` rather than a shared module, since that file wasn't
touched for this. Windows has no real "bundle ID" concept, so the
target's `app_bundle_id` field (SPEC.md §4.1 — really just a natural-key
string per §4.1, not literally an Apple bundle ID) holds either the
process's absolute exe path or, for packaged apps, `"aumid:<AppUserModelId>"`
— see the UWP identity section right below for why it's not always the
plain exe path.

**UWP apps get their own real identity, not the shared host's.** Modern
UWP apps (Calculator, Mail, some Settings pages) don't run as their own
top-level window — Windows hosts them inside a shared
`ApplicationFrameHost.exe` wrapper process, so naively resolving the
foreground window's owning process gives every hosted app the *same*
`app_bundle_id` (`ApplicationFrameHost.exe`), making them
indistinguishable from each other in the data. Fixed by
`resolve_hosted_pid` + `app_user_model_id` in `app_sensor.rs`: when the
foreground window belongs to the frame host, `EnumChildWindows` finds
the real hosted app's window (a direct child, owned by a different
process — normally exactly one per frame), and `GetApplicationUserModelId`
on *that* process gets its AppUserModelId, a stable per-package identity
Windows itself assigns (e.g. `Microsoft.WindowsCalculator_8wekyb3d8bbwe!App`)
— used in preference to the exe path even for a non-hosted packaged
process, since it's more durable than an exe path that embeds a version
number under `WindowsApps` and changes on every app update. An ordinary
Win32 process (Notepad, Chrome, Explorer, Tidepool itself) has no AUMID
at all, so this path is a no-op for them — falls straight back to the
plain exe path exactly as before.

Verified live: Calculator now logs as
`aumid:Microsoft.WindowsCalculator_8wekyb3d8bbwe!App` and Settings as
`aumid:windows.immersivecontrolpanel_cw5n1h2txyewy!microsoft.windows.immersivecontrolpanel`
— genuinely distinct identities where both used to collapse into
`ApplicationFrameHost.exe`.

**Cold-launch race, mitigated with a retry, not eliminated.** Right after
a UWP app launches, there's a brief window where the frame host already
has foreground focus but the real hosted child window doesn't exist yet
— a one-shot `EnumChildWindows` check would find nothing to swap in, so
that sliver of time would log under the shared `ApplicationFrameHost.exe`
identity, with no later correction (there's no further foreground event
to trigger a re-check if the top-level frame hwnd never actually
changes). `resolve_hosted_pid` handles this by retrying
`HOSTED_CHILD_RETRY_ATTEMPTS × HOSTED_CHILD_RETRY_INTERVAL_MS` (currently
40×50ms, 2s total) before giving up — raised from an initial 300ms guess
after live testing showed that wasn't nearly enough for a genuinely cold
Calculator launch (package activation, first JIT), which still resolved
to the frame host's identity past 300ms. With the 2s budget, the same
cold-launch scenario resolved correctly to the real AUMID on the very
first switch. This blocks the sensor thread for that long only on this
rare cold-launch path, never on a normal foreground change — still a
retry budget, not a guarantee, so tune further if a slower machine still
misses it.

**Sleep and lock are real transitions, not an idle-timer guess.** Before
this, the sensor had no idea a suspend or a session lock (Win+L) had
happened — it just kept counting whatever was focused as still being
focused, relying on the no-input idle timer to eventually notice (up to
3 minutes late for a lock, and potentially much worse for a real
suspend/resume, where the whole asleep duration could log as one bogus
dwell block against whatever app happened to be open when the lid
closed). Fixed with a hidden, message-only window
(`create_notification_window` in `app_sensor.rs` — `HWND_MESSAGE`
parent, never shown, running on the same thread as everything else in
this file) registered for `WM_POWERBROADCAST`
(`RegisterSuspendResumeNotification`) and `WM_WTSSESSION_CHANGE`
(`WTSRegisterSessionNotification`) — the two Windows notifications that
are only ever delivered to a real window's message queue, unlike every
other signal in this file (`SetWinEventHook` and `SetTimer` both need no
window). `enter_locked_or_suspended`/`exit_locked_or_suspended` treat a
suspend or lock exactly like the existing no-input idle transition
(flush the current dwell, mark idle, then re-sync to whatever's
foreground on resume/unlock) but at the exact moment the OS reports it,
not after a timeout infers it. A separate `locked_or_suspended` flag
(distinct from plain `idle`) stops the no-input timer from fighting with
this — without it, `timer_proc`'s own idle check could see a low
`idle_ms` while still genuinely locked/asleep and think the user was
back; only the matching resume/unlock notification is allowed to clear
it.

Verified live: locking the screen produced an immediate `idle` event
(not a several-minutes-late one), and unlocking correctly resumed
tracking — confirmed across a real lock/unlock cycle followed by normal
app switching (VS Code → Tidepool → Chrome), each producing correctly
attributed dwell time with no stuck-idle state.

**Tab-like signal from title changes, without the extension.** Real
per-tab tracking (URL, distinct target identity, per SPEC.md §4.1) needs
the browser extension talking through bridge 1/`native_host.rs` — not
available on a machine where that path is blocked. As a partial
substitute, the sensor also hooks `EVENT_OBJECT_NAMECHANGE` (filtered to
`OBJID_WINDOW`/`CHILDID_SELF`, i.e. "this window's own title text
changed") for whichever browser process (`BROWSER_EXE_NAMES` in
`app_sensor.rs`: Chrome, Edge, Brave, Vivaldi) currently holds foreground
focus, since Chrome's window title always reflects the active tab. A
title change is treated exactly like a foreground-window change —
`handle_title_change` flushes the old title's dwell time and starts a
fresh period under the new one — but it's still the same `app` target
(`app_bundle_id` alone is the identity key, per `bridge.py`'s
`_resolve_target`), so this doesn't create per-tab targets or feed the
co-occurrence graph any differently than one long Chrome session would.
It only turns "Chrome was focused for 3 hours" into a sequence of
shorter, individually-titled dwell slices — useful for a human reading
`events` (see `engine/scripts/check_events.py`), not a stand-in for real
tab-level scoring.

**Debounced against title-flapping pages.** A page that rewrites its own
title on a timer (a live unread count, a countdown) would otherwise fire
`handle_title_change` just as often as a real tab switch — and every
firing resets `focus_started_at`, so a title flapping faster than
`MIN_FOCUS_DURATION_MS` indefinitely would never accumulate enough dwell
time to clear that floor and log at all, silently losing the time rather
than just rounding it away (this was a known, undemonstrated caveat
until it was actually built and tested). Fixed with a second,
independent threshold, `MIN_TITLE_CHANGE_INTERVAL_MS` (750ms, same value
as `MIN_FOCUS_DURATION_MS` by default, kept as a separate constant since
the two are conceptually distinct — one gates whether a switch is
registered at all, the other whether a registered switch's slice is
worth sending): a title change sooner than that after the last
*accepted* one is ignored outright rather than resetting the clock, so a
flapping title can't prevent real elapsed time from ever accumulating —
it just gets chunked into slices at least that long, with a coarser
(sometimes stale) title label during the flapping stretch instead of
matching every micro-change.

Verified live with a real flapping page (a local test page rewriting its
title every 150ms): 15+ seconds of continuous foreground time on that
page produced a back-to-back sequence of ~0.9s slices covering the whole
span with no gaps — exactly the fix working (before it, this same
scenario would have logged zero events for the entire span, since every
150ms reset would restart the clock before it ever reached 750ms).

**Real per-app resource sampling (SPEC.md §8.1).** The engine side
(`engine/tidepool_engine/resource_cost.py`) was already done and tested;
this is the Windows sensor's side of the contract — every
`RESOURCE_SAMPLE_INTERVAL_MS` (3 minutes, comfortably under
`resource_cost.py`'s `SAMPLE_STALENESS_MS` 15-minute tolerance), a second
windowless timer (`resource_sample_timer_proc`, its own distinct timer
id, separate from the 1s idle-poll timer) samples memory and CPU% for
*only* the currently-focused app and sends one `resource_sample` message
`{"type": "resource_sample", "target_id", "ts", "memory_bytes",
"cpu_percent"}`. Deliberately scoped to just the current focus, not every
app ever seen this session: sampling needs a live pid, and the only pid
this sensor ever has on hand is whatever's currently (or was most
recently) foreground — there's no process enumeration here, matching the
explicit intent that this sensor never needs to look past what its own
focus-tracking already knows about.

Two new pieces of state make this possible:
- `target_ids: HashMap<String, String>`, mapping an app identity to the
  engine's own target id — the same idea as `background.js`'s
  `tabTargetIds` map for tabs. `send_event` didn't previously look at its
  own response at all (every prior call site only checked for `Err`);
  it now reads `target_id` out of every ack (`focus` and `idle` alike)
  and keeps this map current. `resource_sample_timer_proc` looks a
  target up here before sampling — if a fresh app hasn't had its first
  ack yet, that tick is skipped rather than sent without a target
  reference. **`target_id` is a string (`targets.id` is `TEXT PRIMARY KEY`
  in the schema, not an integer)** — the first implementation assumed
  `i64` and parsed every ack with `as_i64()`, which silently returned
  `None` every time since the field is actually a JSON string. This
  produced no errors anywhere (a bad parse just looks like "no target_id
  in the response yet"), so it went unnoticed until live testing showed
  `target_ids` stayed permanently empty (`known: []`) no matter how many
  real focus/idle events had already succeeded. Caught by temporarily
  adding diagnostic logging at each of `resource_sample_timer_proc`'s
  early-exit points rather than continuing to guess from the outside.
- `prev_cpu_sample: HashMap<u32, (u64, u64, i64)>` (pid → kernel/user CPU
  time in 100ns units, wall-clock ms), since `GetProcessTimes` only ever
  reports cumulative time since process start — an actual CPU% needs two
  readings and the wall-clock gap between them, so the first sample for
  any given pid reports memory only (no `cpu_percent` yet) and the
  second one onward reports both.

Win32 specifics: `GetProcessMemoryInfo`'s `WorkingSetSize` for memory
(matching what Task Manager shows as an app's "Memory", not a
commit/page-file figure) needs `OpenProcess` with `PROCESS_VM_READ`
added to the usual `PROCESS_QUERY_LIMITED_INFORMATION` — the only place
in this file that needs more than query-only access. CPU% is normalized
by `GetSystemInfo`'s `dwNumberOfProcessors` to a 0-100 range representing
share of *total* system capacity (modern Task Manager's convention), not
0-100 per core. Per the original task brief, no attempt is made at a
battery/energy number — Windows' real per-process energy estimate goes
through niche, undocumented-adjacent ETW power-estimation APIs, a
meaningfully bigger and separate task, not in scope here.

**A real, structural gap surfaced during verification, still open.** A
target's id is only ever learned from a *completed* dwell's ack — so an
app that stays continuously focused with no switch/idle/lock in between
never gets its `target_id` learned, and can never be resource-sampled no
matter how long it stays focused (a genuinely common case: leaving
Chrome focused for a long stretch is exactly when you'd most want memory
data on it). Not fixed here — the clean fix likely needs something
engine-side (e.g. a lightweight "resolve this target" message that
doesn't record activity), which wasn't attempted given the engine side
of this contract is meant to be frozen/tested territory for this task.
Worth raising with whoever owns the engine side.

Verified live end-to-end (temporarily dropping `RESOURCE_SAMPLE_INTERVAL_MS`
to 20s during testing, restored to 3 minutes afterward): real samples
landed for VS Code with sensible values — memory climbing naturally
(38.4MB → 38.9MB → 39.4MB across three ticks) and CPU% computing
correctly from the second sample onward (0.11%, then 0.04%), with the
first sample correctly reporting memory only.

`AppIdentity` gained a `pid` field to carry the resolved real process
(for a UWP app, the hosted app's pid from `resolve_hosted_pid`, never the
shared frame host's) through to the sampling timer. This required
switching `AppIdentity` from `#[derive(PartialEq)]` to a manual impl that
deliberately excludes `pid` from equality — `pid` is bookkeeping for
resource sampling, not part of what makes an app a *different* app for
flush-on-switch purposes, and including it would have made a bare pid
change (same identity, same title) spuriously register as a switch.

## Windows app-relaunch-by-identity (SPEC.md §10) — done, verified live

`app_sensor.rs`'s `relaunch_app_by_identity(identity: &str)` is the
Windows execution side of session restore's `session_restore_plan.apps`
(`sessions.py`'s `build_session_restore_plan`) — same "no translation
needed, the plan's identity is this file's own `AppIdentity.identity`
convention" relationship macOS's `relaunch_app_by_bundle_id` has to its
own plan entries. Not wired to a live caller yet, same status as every
other Actions-section function in this file — `session_restore_plan`
itself has nothing consuming it on either platform today.

**Two genuinely different launch mechanisms behind one identity space,
unlike macOS's single `openApplicationAtURL` call for both cases.** A
plain exe-path identity launches directly via
`std::process::Command::spawn` — running the exe *is* launching the app,
no different from a user double-clicking it. A `"aumid:..."` identity
(packaged/UWP apps) goes through
`IApplicationActivationManager::ActivateApplication` instead — the
documented, supported way to launch a package by AppUserModelID; there's
no reliable direct `CreateProcess` equivalent for these, since
activation involves the package manifest, not just running a binary.
Reused this file's own `AppIdentity` convention as the dispatch key
(`"aumid:"` prefix present or not) rather than inventing a new one.

**Verified live, both paths** (`cargo test --lib
relaunch_app_by_identity_manual_verification -- --ignored --nocapture`,
`#[ignore]`d — launches real processes): relaunching
`"aumid:Microsoft.WindowsCalculator_8wekyb3d8bbwe!App"` produced a real
Calculator window within the poll window, confirmed via the same
`EnumWindows`-based identity match `request_graceful_quit` uses (and
cleaned up by calling `request_graceful_quit` on it directly — a real
integration check that the two mechanisms agree on Calculator's
identity, not just that each works in isolation); relaunching
`"C:\Windows\System32\charmap.exe"` (Character Map, a genuine ordinary
Win32 binary — unlike Notepad/Calculator on this machine, which both
turned out to be Store-packaged, see "Allowlisted graceful quit" below)
produced a real window the same way. Both attempts succeeded on the
first try, with no live bugs surfacing this time (contrast with
graceful-quit's two live-caught bugs) — a genuinely clean spike, still
reported plainly rather than assumed. Clean build and
`cargo clippy -- -W clippy::all`; no leftover processes after either
test.

## Allowlisted graceful quit (SPEC.md §9.1) — done, verified live twice

`app_sensor.rs`'s `request_graceful_quit(identity: &str)` mirrors
Mukil's macOS `request_graceful_quit` exactly in contract: refuses
anything not on `PLACEHOLDER_QUIT_ALLOWLIST` outright (same
placeholder-until-onboarding-ships status as his), and when allowed,
**always sends `WM_CLOSE`, never `TerminateProcess`** — the literal
Win32 equivalent of clicking a window's own close button, so an app with
unsaved work gets its normal save-changes prompt and can refuse the
close itself, satisfying §9.1's hard "always graceful, never force"
requirement the same way `NSRunningApplication.terminate()` does on
macOS.

**Identity resolution was already half-built and just needed
factoring out.** `foreground_app()` already computed exactly the right
identity (AUMID-preferred, exe-path-fallback, UWP-frame-host-aware) for
whatever's currently focused — pulled that logic out into
`identity_for_hwnd(hwnd) -> Option<(String, u32)>` so
`request_graceful_quit` can resolve identity for *any* top-level window
found via `EnumWindows`, not just the foreground one. `foreground_app`
itself is now a two-line wrapper around it — pure refactor, no behavior
change, confirmed by the full existing test suite still passing
unchanged.

**A real, live-caught bug in the placeholder allowlist itself, not in
the execution mechanism**: the allowlist's Notepad entry was originally
the classic `C:\Windows\System32\notepad.exe` path, mirroring
TextEdit/Calculator's plain-bundle-id form on macOS. A live test
(spawn real Notepad, request its quit, assert it exited) failed
immediately with "not currently running" — not because the mechanism
was broken, but because **on a real Windows 11 build, launching
`notepad.exe` actually starts the modern, Store-packaged Notepad app**
(`Microsoft.WindowsNotepad`), which this file's own identity resolution
correctly reports as `aumid:Microsoft.WindowsNotepad_8wekyb3d8bbwe!App`
— the classic exe path is a stale assumption on current Windows, not
something a static read of the code would have caught. Fixed by
correcting the allowlist entry to the AUMID form; re-ran the same live
test clean afterward (spawned real Notepad, closed it gracefully,
confirmed exit code 0).

**A second real bug, this time in the test's own verification, not in
`request_graceful_quit`.** The Calculator counterpart test (also
exercises `resolve_hosted_pid`'s UWP path, unlike Notepad's simpler
directly-packaged case) initially checked "is it still running" by
re-opening a fresh handle via `OpenProcess(pid)` a fixed delay after
requesting the quit. This produced a real, live false failure:
Calculator had genuinely exited (independently confirmed via `tasklist`
at the same moment), but Windows had already recycled its pid number for
an unrelated process by the time the fresh `OpenProcess` call ran, so
the check succeeded against the wrong process entirely and reported
"still running." Fixed by opening one handle to the real pid *before*
requesting the quit and calling `WaitForSingleObject` on that same
held-open handle afterward — a kernel handle keeps referring to the
same process object regardless of pid reuse, unlike re-opening by pid
number after the fact. (`request_graceful_quit` itself was never at
risk of this specific race, since it only ever reads a pid within one
single live `EnumWindows` pass and acts on it immediately — this was
purely a test-verification hazard, worth remembering given resource
sampling's own pid-reuse caveat elsewhere in this file describes a
related but distinct risk.) Re-ran clean afterward: Calculator's real
hosted pid (behind `ApplicationFrameHost.exe`, exercising
`resolve_hosted_pid`) closed and was confirmed exited via the
race-free check.

**Verified live, both allowlist entries, both passing (`cargo test --lib
request_graceful_quit_manual_verification -- --ignored --nocapture`,
`#[ignore]`d — spawns and closes real processes, not run by normal
`cargo test`)**: a freshly spawned Notepad closed gracefully (exit code
0), and a freshly spawned Calculator (through its UWP host) closed and
was confirmed exited via a held process handle. A third, non-ignored
test confirms the hard allowlist gate itself: an arbitrary identity not
on the list is refused outright, nothing touched. Full build and
`cargo clippy -- -W clippy::all` both clean; no leftover processes after
either live test.

## Taskbar reordering (SPEC.md §9.1) — real, with a stated identity-coverage gap

`app_sensor.rs`'s `reorder_taskbar(desired_order: &[String])` is the
Windows execution side of §9.1's "fully reversible, same decay-based
sort as tab groups" requirement — the engine's own `dock_order` (already
done, see "Current status") is ready to feed it, but nothing calls this
function yet, same "built and manually verified against
synthetic/hardcoded input, no live caller wired in" status Mukil's
`reorder_dock` started at.

**The macOS approach (edit `com.apple.dock.plist` directly) does not
have a safe Windows equivalent, investigated and abandoned before
writing any production code.** The closest analog, the registry value at
`HKCU\...\Explorer\Taskband\Favorites`, was probed with a throwaway spike
(not part of the codebase): it's an undocumented binary blob, and unlike
the mac plist (a decade of precedent from tools like `dockutil`), the
first bytes here don't parse as a valid shell-item-list size header the
way a naive port of the mac approach assumes — the buffer's raw bytes
show embedded strings/markers consistent with a materially more complex,
Windows-version-dependent structure. Reverse-engineering it correctly
enough to safely rewrite would be a real, open-ended task, and guessing
wrong means writing a corrupted value back to the user's actual live
pinned taskbar — a meaningfully worse failure mode than the mac case
(recoverable there, not obviously here). Decided not to pursue this
further rather than gamble on it; reported the finding plainly rather
than quietly forcing a guess into place.

**What's built instead: UI Automation to locate real taskbar buttons
(the same mechanism already proven in the hover-detection spike below)
plus `SendInput` to synthesize the same mouse drag a real user performs
to reorder an icon by hand** — there's no reorder API either, but this
never touches an undocumented data format. A second live spike (also
throwaway) surfaced a real, load-bearing problem before any production
code was written: **the first synthesized drag attempt silently failed
to register as a drag at all** — no error, order unchanged — and a
naive fire-and-forget implementation's own "verify, then restore"
logic mistook that non-event for success, then performed what it
thought was a restore drag but was actually the *first real* silent
swap, leaving the real taskbar changed. Caught immediately from the
printed diagnostic output and manually corrected with one more drag,
confirmed via a fresh UI Automation read. This is why `reorder_taskbar`
verifies every single drag against a fresh UI Automation read and
retries up to `MAX_DRAG_RETRIES` (3) before giving up, rather than
trusting a drag "must have" worked — the fully-reversible guarantee is
only real if the function actually knows what state it's in after every
step, not just what it expects.

**Algorithm: bubble-sort via adjacent swaps within the matched
subsequence, never a multi-slot drag.** Only an adjacent-icon drag has
ever been verified live; a drag spanning several intervening icons in
one motion is a different, untested physical action (unclear whether
Windows would insert-and-shift the same way tab reordering does, or
behave some other way), so `reorder_taskbar` deliberately only ever
performs the one primitive confirmed to work, repeated as many times as
needed, with a bounded total-swap ceiling so an unexpectedly
inconsistent state can't spin forever. Verified live end-to-end: a real
test (`reorder_taskbar_manual_verification`, `#[ignore]`d — manipulates
the real taskbar, not run by normal `cargo test`) captured this
machine's actual pinned order for two real UWP apps (Store, myHP),
swapped them, confirmed the swap via a fresh read, then restored the
original captured order — `cargo test --lib
reorder_taskbar_manual_verification -- --ignored --nocapture` passed
clean, both the swap and the restore individually confirmed by
`reorder_taskbar`'s own drag-verify-retry loop, not assumed.

**A real, reproducible bug found later, from running the full live test
suite in sequence rather than each test in isolation — not caught by
any single test passing on its own.** Running every `#[ignore]`d live
test back-to-back (as a "make sure nothing regressed across all three
Windows Actions tasks" sweep, after app-relaunch-by-identity shipped)
reliably failed `swaps_two_adjacent_pinned_uwp_apps_and_restores_them`
with "did not visibly take effect after 3 attempts" — reproducible
twice in a row in that exact sequence, but passing clean every time when
run alone. The trigger: immediately preceding it in the sequence,
`relaunches_calculator_by_aumid` opens and then closes a real Calculator
window, whose taskbar icon appearing and disappearing shifts every
button to its right — real, ordinary taskbar layout churn, exactly the
kind of thing `reorder_taskbar` needs to tolerate happening around it in
real use, not a test-harness artifact. First checked whether the failed
test had corrupted anything: it hadn't (a fresh read confirmed Store and
myHP were still in their original, pre-test order) — the failure was an
honest "couldn't do it" report, not silent damage.

**Root cause: the retry loop reused the same screen coordinates across
all `MAX_DRAG_RETRIES` attempts instead of re-reading them fresh each
time.** `from`/`to` were computed once per swap, before the retry loop,
from a single `enumerate_taskbar_buttons` call — if the taskbar's layout
shifted between that read and a later retry (exactly what Calculator's
icon churn does), every retry dragged to the same now-stale coordinates
and failed identically, all three times, since nothing about a "retry"
was actually different from the attempt that had already failed. Fixed
by re-resolving both endpoints' current positions immediately before
every individual drag, not just re-checking the *result* fresh
afterward (the result-checking half was already correct — this was
purely an input-staleness bug on the other side of the same loop).
Verified: reran the exact failing sequence twice in a row afterward,
both times all 6 live tests (this one plus graceful-quit's two and
app-relaunch's two) passed clean — the fix held under the same real
interference that broke it before, not just in isolation. Worth keeping
in mind for any future testing here: a function whose live tests each
pass individually can still have a real bug that only shows up under
back-to-back, sequential live runs — run the whole suite together
occasionally, not just one test at a time.

**A real, honest difference from `reorder_dock`'s guarantee, stated
rather than silently assumed away**: because this drags real icons past
each other on a real, physical timeline instead of rewriting a data
structure atomically, an untouched icon sitting *between* two reordered
icons gets bumped by one slot as a side effect of the drag passing over
it — its position relative to *other* untouched icons is preserved, but
its exact absolute slot isn't guaranteed. Not expected to matter in
practice since `ordering.compute_dock_order` already keeps Tier 0 apps
as a contiguous block ahead of everything reorderable (so the
interspersed case this describes shouldn't arise from real `dock_order`
output) — but it's a real property of this mechanism, not present in the
mac version, and worth knowing if it ever does show up.

**A real, stated identity-coverage gap: only `"aumid:..."`-style
identities (UWP apps) can be matched against a real taskbar button
today — an ordinary Win32 app's exe-path identity cannot, yet.** Each
taskbar button's UI Automation `AutomationId` takes the literal form
`"Appid: <value>"` on this Windows 11 build, where `<value>` is the same
AppUserModelID Windows uses for taskbar grouping — confirmed live
(Calculator's button showed `Microsoft.WindowsCalculator_8wekyb3d8bbwe!App`,
matching `AppIdentity.identity`'s own `"aumid:"` value for the same app
exactly). For an ordinary Win32 app this `<value>` is a *different*
string than the exe path `AppIdentity.identity` stores for it — Chrome's
button showed `"Chrome"`, Edge's showed `"MSEdge"`, neither resembling a
path. Tried bridging this with the public, documented
`SHGetPropertyStoreForWindow`/`PKEY_AppUserModel_ID` API against a live
window directly (a third throwaway spike): it correctly reproduced
`"Chrome"`/`"MSEdge"`/Calculator's AUMID, but **came back empty for
Visual Studio Code**, even though VS Code's own taskbar button plainly
showed `"Microsoft.VisualStudioCode"` via UI Automation — so a live
window's own property store is not a reliable stand-in for what the
taskbar actually displays, for every app. Bridging exe-path identities
to this function's `app_id` space is a real, still-open task, not solved
here and not safe to assume solved by that one API call alone; until
it's built, a `dock_order` entry for an ordinary Win32 app simply won't
be found among real buttons and is silently skipped, the same
permissive "not currently present" handling `reorder_dock` already uses
for a bundle id that isn't pinned.

## Hover-detection feasibility spike (Windows)

Same question as Mukil's macOS spike above: can UI Automation reliably
enumerate Chrome's tab strip and the taskbar's buttons for a hover-stats
popup, with real bounds + identifying info? **Verdict: viable for both.**
Investigated with a throwaway `src/bin/uia_spike.rs` (COM `IUIAutomation`
via the `windows` crate's existing `Win32_UI_Accessibility` bindings, no
new dependency beyond a temporary `Win32_System_Com` feature flag for
`CoCreateInstance`) — written, run against this machine's real Chrome and
taskbar, then deleted; not part of the codebase.

**The taskbar worked immediately, no surprises.** `FindWindowW`'s
`Shell_TrayWnd` class → `IUIAutomation::ElementFromHandle` →
`FindAll(TreeScope_Descendants, TrueCondition)`, filtered to
`ControlType == UIA_ButtonControlTypeId`, returned every real pinned and
running app's taskbar button with a usable `Name` (e.g. `"Visual Studio
Code - 1 running window"`, `"Google Chrome - 1 running window pinned"`)
and a real `BoundingRectangle`, in ~50-180ms for 39 real descendants.

**Chrome's tab strip also works, and works well — once you're looking at
the right window.** `ControlType == UIA_TabItemControlTypeId` returns one
element per real open tab, each with a real title as `Name` and a real
per-tab `BoundingRectangle` — no lazy-accessibility-tree activation step
was needed (unlike a documented concern for some other automation tools
against Chrome). Bonus, unplanned discovery: Chrome's own accessible tab
name already appends `"- Memory usage - N MB"` for tabs it's flagged as
using significant memory, and `"Discarded"`/`"Sleeping"` for backgrounded
ones — Chrome is already surfacing something adjacent to a hover-stats
idea itself, for free, in the same call.

**A real complication, caught during testing, not by inspection**: a
first pass returned *zero* tabs and looked like a genuine dead end —
`FindWindowW(Chrome_WidgetWin_1)` only ever returns the *first* window of
that class in Z-order, and Chrome creates several (popups, bubbles,
every real browser window), so the one grabbed wasn't necessarily a real
browser window with real tabs. Fixed by enumerating *all* visible,
titled `Chrome_WidgetWin_1` windows via `EnumWindows` and trying each —
real tabs then appeared correctly. **A second, more durable complication
surfaced by that fix**: `Chrome_WidgetWin_1` is not unique to Chrome at
all — Edge (also Chromium) and several Electron-based apps already
running on this machine (VS Code, Spotify, Claude's desktop app) *also*
register top-level windows under this exact class name, since it's
Chromium's own internal default widget class, not something specific to
the Chrome browser. Walking one of those non-browser windows for
`TabItem` elements just harmlessly returns zero matches (verified — VS
Code, Spotify, and Claude all correctly returned nothing), so this isn't
a correctness bug, but a real implementation must still gate on the
window's owning process (`is_browser_exe`/`BROWSER_EXE_NAMES`,
already built for the tab-title signal, see above) *before* attempting a
tab-strip walk — both to avoid wasted work (Spotify's full tree was 1680
descendants, 484ms, for a window that was never going to have tabs) and
because class name alone provably cannot distinguish "real Chrome
window" from "some other Chromium-based app's window."

**Permission reality: none needed, no story to build here at all.**
Unlike the macOS spike's `AXIsProcessTrusted()` requirement (a real,
user-facing Accessibility grant tied to the exact calling binary), this
ran as a completely ordinary, unelevated process — no manifest change,
no consent dialog, no per-binary trust list. UI Automation on Windows is
available to any process by default for reading another app's UI (the
same reason screen readers need no special install-time permission
either).

**Brittleness across a future Chrome update** can't be tested directly
from a single installed version — but `UIA_TabItemControlTypeId` is a
documented core UIA control pattern real assistive technology has relied
on for years, and the search here matches by control type + owning
process, not a fixed tree path or index, which is the same resilience
approach the macOS spike converged on independently.

**Verified live against real, currently-running windows** — not a
synthetic test: a real multi-tab Chrome window (20 real tabs, several
showing Chrome's own live memory annotations), a second real Chrome
window, a real Edge window (confirming Edge shares this same approach),
and three real non-browser Chromium-based apps correctly returning zero
false positives.

**Not done here, correctly out of scope, same as the macOS spike**: the
overlay window itself — separate, later, likely the founder's own UI
track (Tauri can build an always-on-top borderless window cross-platform
with no native code; only the hover-detection this spike covers needed
native calls).

## The macOS app sensor

`app/src-tauri/src/app_sensor_macos.rs` (macOS-only,
`#[cfg(target_os = "macos")]`, spawned from `run()` in `lib.rs` alongside
`spawn_engine()`, exactly like the Windows sensor) uses
`NSWorkspace`'s `didActivateApplicationNotification` instead of polling
the frontmost application on a timer — same reasoning, and the same early
mistake being deliberately avoided, as the Windows sensor's
`SetWinEventHook` vs. its original 2-second-poll first draft: macOS posts
this the instant the active application actually changes, so dwell
durations are bounded by real event timestamps. Idle detection has no
equivalent OS event on macOS either, so — same as Windows —
`CGEventSourceSecondsSinceLastEventType` (HIDSystemState, matching Win32
`GetLastInputInfo`'s "any physical input" semantics) is polled on a short
timer (`IDLE_POLL_INTERVAL_MS`), decoupled from focus-switch accuracy.
That function has no binding in the `core-graphics` wrapper crate at all,
so it's declared directly against the CoreGraphics framework instead of
adding a dependency for one call. On every activation change it flushes
the previous app's dwell time as a `focus` event and, after
`IDLE_THRESHOLD_MS` (3 minutes, untuned, same as Windows) with no input,
flushes the current app and sends an `idle` event, then starts a fresh
focus period once input resumes — same flush-on-switch pattern as
`extension/background.js` and the Windows sensor.

It contains its own small `EngineClient` (TCP, newline-delimited JSON,
one request per response) — a third deliberate duplicate alongside the
ones in `native_host.rs` and the Windows sensor, same reasoning: no
shared module between any of these, and none of the other files were
touched for this track. macOS has a real bundle-identifier concept, so
unlike Windows (which has to fall back to an exe path or a synthesized
`"aumid:..."` string for `app_bundle_id`), this sensor's target identity
is almost always a genuine bundle ID (`"com.google.Chrome"`) straight
from `NSRunningApplication.bundleIdentifier`, falling back to the
executable path only for the rare bundle-less process.

**The macOS shape of the Windows sensor's UWP/`ApplicationFrameHost`
problem — and why it mostly doesn't exist here.** Windows needed
`resolve_hosted_pid`/AUMID handling because Win32 identity is
fundamentally window/pid-based, and several logically distinct UWP apps
share one host *process*. `NSRunningApplication` already identifies the
whole application rather than a window or a pid, so a multi-process app
(Chrome's renderer/GPU helpers, Electron apps, anything with background
helper processes) never presents as more than one running application —
helper processes have no foreground/activation identity of their own to
collide with anything. The failure mode that does exist here runs the
opposite direction: `activationPolicy() == .prohibited` marks a process
that has deliberately opted out of ever being a real, user-facing
foreground app (a background agent/daemon with no UI); if one of these is
ever momentarily reported as `frontmostApplication` (a real, if rare,
edge condition around login/logout and Spotlight-triggered helper
launches), attributing focus dwell time to it would be spurious, so
`foreground_app()` filters it out and the tick is skipped, the same way
the Windows sensor skips a tick it can't resolve a real identity for.

**Threading, and why this looks structurally different from the Windows
file despite doing the same job.** `NSWorkspace` delivers its
notification through whichever operation queue is registered for it, and
the natural choice — the main queue — runs on the app's actual main
thread, which Tauri's own AppKit run loop is already pumping. Unlike
Windows (which dedicates an entire OS thread, with its own message loop,
to this sensor so it never shares a thread with anything else), doing the
engine socket I/O for every focus switch directly on *this* app's main
thread would risk stalling the UI on network I/O. So the notification
handler and the idle-poll timer both do only trivial work — read the
frontmost app, timestamp it — and hand off over an `mpsc` channel to one
dedicated background thread that owns all mutable sensor state and every
`EngineClient` call. Same "confined to one thread" property the Windows
file gets from thread-local state on its own dedicated thread, just
arrived at differently because the event source here isn't a thread this
sensor spawned itself.

Verified live against a real running engine (a throwaway test harness
driving real `NSWorkspace` activation via AppleScript, deleted after
use, not part of this file): correct bundle IDs and accurate durations
landed in SQLite for real app switches (Finder, Safari, VS Code), and a
real idle event fired and sent correctly end-to-end once actual system
idle time crossed the threshold.

**Known gap, not built: no equivalent of the Windows sensor's
`EVENT_OBJECT_NAMECHANGE` browser-tab-title partial substitute — and,
unlike Windows, it turns out this machine doesn't need one.** Saarang's
title-tracking trick exists specifically because his machine has native
messaging blocked, so real per-tab data was unavailable to him. Checked
whether the same is true here per `docs/NATIVE_MESSAGING.md` before
assuming the same workaround was needed: this machine had no
Chromium-family browser installed at all (Safari only), so Chrome was
installed first (`brew install --cask google-chrome`), then steps 1-2 of
the doc were completed and verified — `tidepool-native-host` built,
tested directly with `scripts/test_native_host.py` against a real running
engine, and it returned a real `ack`. The native messaging host manifest
is registered (`~/Library/Application Support/Google/Chrome/NativeMessagingHosts/com.tidepool.bridge.json`,
pointing at this machine's absolute binary path). **Not yet finished**:
actually loading the extension into a real, everyday Chrome profile
(`chrome://extensions` → Developer mode → Load unpacked) is the one step
left — Chrome's `--load-extension` CLI flag was tried first to avoid the
manual click, but silently failed to load an extension whose manifest
pins its ID via a `key` field the way this one does (no error anywhere —
`chrome://extensions` just shows no such extension — most likely newer
Chrome security hardening around CLI-loaded unpacked extensions
impersonating a known ID, though not confirmed against Chrome's own
release notes). Once that manual step happens and step 7 of the doc is
run, if real per-tab data lands in SQLite the way it should, this
sensor's browser-tab situation is **strictly better than Windows's, not
equal to it** — real per-tab identity and URLs from the extension beat
any title-based dwell-slicing approximation, so the macOS equivalent of
`EVENT_OBJECT_NAMECHANGE` should NOT be built at all in that case. Only
worth revisiting if the extension turns out to be genuinely blocked here
too (an enterprise policy, `chrome://policy` → search "NativeMessaging",
per the doc's troubleshooting section) the same way it is on Saarang's
machine — in which case the Accessibility-API version described in the
Windows sensor's section above would need building, with the added
complication (unlike Windows) of `AXIsProcessTrusted` being a real,
user-facing permission grant rather than a free API call.

## Sleep and screen lock are real transitions on macOS too

Mirrors Saarang's Windows fix (commit "Handle sleep/lock as real
transitions") — read that commit before touching this, not rediscovered
from scratch. Before this, `app_sensor_macos.rs` had no idea a suspend or
screen lock had happened; it just kept counting whatever was focused as
still focused, relying on the no-input idle tick to notice
`IDLE_THRESHOLD_MS` late (or, for a real suspend, potentially logging the
entire asleep duration as one bogus dwell block against whatever was open
when the lid closed) — the exact same bug Saarang's fix addressed on
Windows, since neither sensor had anything better than the no-input timer
originally.

**Two genuinely different macOS notification mechanisms are both needed,
where Windows only needed one.** System sleep/wake
(`NSWorkspaceWillSleepNotification`/`NSWorkspaceDidWakeNotification`) are
posted to the same `NSWorkspace` notification center the activation
handling already uses — same registration pattern, same main-queue
delivery, no new plumbing. Screen lock is a genuinely separate macOS
concept from sleep (the machine can be locked while fully awake), and has
no `NSWorkspace`-level notification at all — it's covered instead by two
undocumented-by-Apple but decade-stable string notifications
(`"com.apple.screenIsLocked"`/`"com.apple.screenIsUnlocked"`,
`SCREEN_IS_LOCKED_NOTIFICATION`/`SCREEN_IS_UNLOCKED_NOTIFICATION` in
`app_sensor_macos.rs`) posted to the *distributed* notification center
(`NSDistributedNotificationCenter`), not the regular one. Windows didn't
need this split — `WM_WTSSESSION_CHANGE` covers lock/unlock and
`WM_POWERBROADCAST` covers suspend/resume, but both arrive at the same
hidden message-only window Saarang's fix creates for exactly that
purpose. macOS has no equivalent of that hidden-window trick to unify
delivery, so this sensor registers with two separate notification
centers instead — the Objective-C runtime detail is different, but both
still route into the same `EnterLockedOrSuspended`/
`ExitLockedOrSuspended` messages and the same
`enter_locked_or_suspended`/`exit_locked_or_suspended` worker-thread
functions, so the actual state-machine logic (flush at the exact
notification moment, not inferred; a separate `locked_or_suspended` flag
so the no-input idle tick can't fight with it; resume re-syncs to
whatever's foreground) is a direct port of Saarang's Windows design, not
a reinvention.

Verified live, but only the lock/unlock half, not sleep/wake: rather than
force an actual system sleep (disruptive to a live, active machine
session for no real gain, since the underlying state-machine code is
identical either way), the distributed screen-lock/unlock notifications
were injected directly from a separate process via
`osascript -l JavaScript` calling
`NSDistributedNotificationCenter.defaultCenter.postNotificationNameObjectUserInfoDeliverImmediately`
— genuinely cross-process, exactly like the real OS would deliver them,
unlike `NSWorkspace`'s own notifications which are re-posted per-process
and can't be simulated this way from outside. Confirmed end-to-end
against a real running engine: activating Finder then injecting a lock
notification correctly flushed Finder's dwell and emitted a real `idle`
event; injecting the matching unlock notification correctly resumed
tracking, confirmed by every subsequent real app switch (FaceTime, VS
Code, Safari) logging correctly afterward — proving `locked_or_suspended`
gets cleared and doesn't get stuck. Sleep/wake share the identical
downstream logic and use the same well-established `NSWorkspace` API
pattern already proven for activation tracking, but the notification
*registration* itself for those two specifically has not been exercised
against a real sleep/wake cycle — worth a real test when convenient
rather than forcing one mid-session.

## Extension-side execution (Mukil's Lane 2)

`extension/background.js` now executes what the engine decides, closing
both gaps the "Remaining v1 work division" section above used to list as
adjacent-but-not-done. All three functions/listener groups below only
ever translate an already-made decision into Chrome API calls — no
placement/naming/ordering logic of any kind lives in this file, same
"engine decides, client executes" principle as everywhere else in this
project.

**`organize_plan` execution (`executeOrganizePlan`).** Three passes, run
in order because each depends on the previous having settled: (1)
membership + naming/color per group — resolves `target_ids` to live
`tabId`s via the existing `tabTargetIds` map (learned from focus-event
acks), creates a Chrome group via `chrome.tabs.group()` if none exists
yet for that name or reuses the matching one otherwise (same
match-by-name convention `sync_groups`/`find_user_group_by_name` already
established, since Chrome's own group id is session-local), then
`chrome.tabGroups.update()`s title/color unconditionally; (2) ungroups
any tab whose target_id isn't in *any* group in the new plan anymore —
`organize.py`'s `evictions` field only covers relocations (already fully
expressed by pass 1 placing the target in its new group), so this pass
is what actually reflects a target the engine ungrouped entirely
(`refiled`/`quick_lookup`) back into Chrome, since neither shows up in
`evictions` or any group's `target_ids`; (3) orders groups left-to-right
by ascending `position`, moving each group to `index: -1` (end of
window) in that order — moving group N to the end after 0..N-1 are
already placed reproduces the right relative order without computing an
exact tab index up front. Single-window only for now, no multi-window
layout concept exists anywhere in this plan's shape yet.

**Resolves the "should an emptied group be deleted" open question from
the execution side** (the design-decision list above still calls this
genuinely unresolved at the data-model level): Chrome has no concept of
an empty tab group at all — the last tab leaving one removes it
automatically — so a plan group with `target_ids: []` simply has nothing
for this code to create or update. There's no Chrome-side group left to
explicitly delete, regardless of what the engine's own `groups` row
still says.

**Correction-message triggers.** `chrome.tabs.onUpdated` (watching its
`groupId` field) sends `moved_tab`; `chrome.tabGroups.onUpdated` (only
when `color` actually changed, since a title-only change has no
correction kind at all — `rules.py` has no "renamed_group" action) sends
`recolored_group`; `chrome.tabGroups.onMoved` sends `reordered_group`,
reading position back the same lowest-tab-index approximation
`syncExistingGroups()` already uses. `set_closure_preference` (the fourth
correction kind `rules.record_correction` handles) has no trigger here
and can't: it's not a Chrome tab/group event at all, it's a user
expressing "always suggest"/"always protect" a domain from a rundown UI
action, and no rundown UI exists yet (the exact gap the Tier 1 entry
above already documents) — not something to fake a stand-in UI for in
this file.

**The feedback-loop problem, and how it's handled.** Calling
`chrome.tabs.group()`/`chrome.tabGroups.update()`/`chrome.tabGroups.move()`
to execute a plan fires the *exact same* Chrome events a real user drag
does. Without a guard, `executeOrganizePlan` would immediately report the
engine's own decision back to itself as a user "correction," corrupting
Tier 0/domain-rule state with phantom overrides. Fixed with two `Set`s
(`suppressGroupChangeForTabIds`/`suppressGroupEventForGroupIds`) —
populated right before each self-caused API call, and consumed (deleted)
the first time the matching event arrives, so exactly one self-caused
event is swallowed per action, never more. Verified directly (see
Testing below): executing an organize_plan produces zero correction
messages, and a subsequent *real* simulated user action on the same
group correctly produces exactly one.

**The shared limitation across all three correction triggers**: each
needs the engine's own `group_id`, which this extension only ever learns
from a real `organize_plan` response (`engineGroupIdByChromeGroupId`,
populated in pass 1 above) — `sync_groups`'s ack deliberately doesn't
return ids (see `handle_sync_groups`), so a group this session has only
ever synced but never organized has no known engine `group_id` yet. A
correction on such a group is skipped with a `console.warn` rather than
sent with a guessed id. Resolves itself in practice once
`executeOrganizePlan` has run at least once this session — which,
combined with the fact that nothing yet triggers `request_organize` in
the first place (no UI exists to call it — same gap as before this Lane
2 work), means this is a real bootstrapping order dependency worth
knowing about, not a bug.

**Session-tab restore (`executeSessionRestore`).** Opens each
`session_restore_plan.tabs` entry via `chrome.tabs.create()`.
`plan.apps` (relaunching applications) is handled entirely separately, on
the Tauri app side (`relaunch_app_by_bundle_id` in
`app_sensor_macos.rs`/Saarang's Windows equivalent) — there is no channel
today for this extension and the Tauri app to coordinate on one shared
restore action (both only ever talk to the engine, never to each other),
so a real "restore this whole session" user action would need to trigger
`request_session_restore` from *both* clients today, or a new
orchestration mechanism neither side has yet. Not solved here, since it's
a genuinely separate architecture question from "can this extension open
the tabs it's told about," which is what this item asked for.

**Known, structural limitation, not an extension-side bug**: `plan.tabs`
entries carry `domain`, never a full URL — `targets.url_hash` is the only
thing the schema stores for a tab's address (`engine/tidepool_engine/db.py`),
a deliberate privacy/dedup choice, not an oversight. Restoring to
`https://<domain>` is the best available approximation with today's
data — it reopens the right site, not necessarily the exact original
page/path. Worth flagging to whoever owns the schema if higher-fidelity
restore ends up mattering; storing a real URL alongside the hash is a
schema/privacy tradeoff this file has no business deciding on its own.

**Testing, and the real blocker hit along the way.** Chrome only exposes
`chrome.tabGroups`/`chrome.tabs` inside a loaded extension's own service
worker context — there is no way to exercise any of the above from a
plain page or devtools console. Loading the unpacked extension into a
real Chrome profile needs one manual click
(`chrome://extensions` → Developer mode → Load unpacked), the same step
flagged as still-open in "the macOS app sensor"'s native-messaging
investigation above. **This is a different, more mundane blocker than
the one Saarang hit, not the same one** — his is (likely) a Chrome
enterprise policy refusing native messaging specifically; this is
`--load-extension`'s CLI flag not working at all on this Chrome version
(153.x), confirmed with *and* without the manifest's `key` field, so
it's not the key-pinning either. No CLI/scripted path was found around
it. Reported rather than routed around, per the explicit instruction for
this lane.

In the meantime, verified as much as is possible without a loaded
extension: a throwaway Node harness (`vm`-loads the real
`background.js` source against a hand-written mock of
`chrome.tabs`/`chrome.tabGroups`/`chrome.runtime`, not part of the repo)
exercised `executeOrganizePlan`, `executeSessionRestore`, and all three
correction-trigger listeners directly. Confirms: group creation,
naming/color, the ungrouping pass, and position ordering all produce the
right mock API calls; the suppression mechanism produces zero
corrections from the extension's own execution and exactly one from a
simulated real user action, with the right engine `group_id` attached;
an unknown group is skipped with a warning rather than guessed; session
restore opens the right `https://<domain>` URL. This is real confidence
in the logic, but not a substitute for a real loaded extension against
real Chrome tab-group behavior — that verification is still open,
pending the one manual click above.

## macOS resource sampling (SPEC.md §8.1)

`app_sensor_macos.rs` now samples real per-app memory/CPU and reports it
with the exact `resource_sample` contract `resource_cost.py` already
defined (`{"type": "resource_sample", "target_id", "ts", "memory_bytes",
"cpu_percent"}`) — the sensor-side half of §8.1 that was "genuinely
blocked" per the engine track's own framing.

**A new local map this sensor didn't have before, mirroring
`background.js`'s `tabTargetIds`.** Until now, `send_event`'s successful
response was discarded outright — this sensor never learned the real
`target_id` the engine resolved for a given app. `send_event` now reads
the ack and records `bundle_id -> target_id` in
`SensorState.bundle_id_to_target_id`; refactored the connect/send/
error-handling boilerplate into a shared `send_to_engine` helper first
(`send_event` and the new `send_resource_sample` both call it) rather
than duplicating it. A resource sample can only ever be reported for a
bundle id this map already has an entry for — an app never focused this
session has nothing to attach a sample to, same "only act on what's
actually known" principle as `flushCurrentFocus`/`onRemoved` in
`background.js`.

**Sampling runs on its own independent timer** (`RESOURCE_SAMPLE_INTERVAL_MS`,
3 minutes, a starting guess in the same spirit as the engine's own
`SAMPLE_STALENESS_MS`), deliberately decoupled from focus-switch/idle-poll
cadence — resource cost matters most for apps sitting idle in the
background, not just whatever's currently focused, so every tracked
bundle id gets sampled every tick regardless of focus state. Routed
through the same `SensorMsg`/worker-thread architecture as everything
else in this file (a new `SampleTick` message from a third lightweight
ticker thread), not a separate thread with its own state — keeps
`bundle_id_to_target_id` and the CPU-delta bookkeeping below confined to
the one thread that already owns all mutable sensor state, same
reasoning as the existing idle-poll thread.

**Memory is instantaneous (`ri_resident_size`); CPU% needs two samples.**
`ri_user_time`/`ri_system_time` are cumulative nanosecond counters since
process start, not a rate — a single reading says nothing about *recent*
usage. `SensorState.resource_tracking` keeps the last `(pid, cpu_time_ns,
sampled_at)` per bundle id; CPU% is `Δcpu_time / Δwall_time × 100` against
the previous sample for the *same* pid. A pid mismatch (the app quit and
relaunched since the last sample) resets the baseline instead of
computing a nonsensical delta across two unrelated processes' histories —
the first sample after a relaunch always reports memory only, with a real
CPU% following on the next tick. Deliberately **not** clamped to 100%: a
multi-threaded process can legitimately exceed one core's worth of CPU
(Activity Monitor shows exactly this, e.g. "150%"), and clamping would
misrepresent a genuinely CPU-heavy app as merely fully loaded.

**Chose the `libproc` crate over a hand-declared `extern "C"`**, unlike
this file's existing `CGEventSourceSecondsSinceLastEventType` precedent.
That precedent is a single trivial function with no struct involved;
`RUSAGE_INFO_V4` is a 36-field C struct, where a hand-rolled layout
carries real risk of silently misreading a field at the wrong byte
offset rather than erroring loudly — exactly the kind of correctness risk
worth a real, actively-maintained, purpose-built dependency for, not the
"avoid a dependency for four function calls" case that justified going
straight to the framework elsewhere in this file. Brings in `bindgen`/
`clang-sys` as build-time-only dependencies (needs a working `clang` at
build time, already satisfied by Xcode Command Line Tools, which Rust on
macOS requires anyway) — no runtime cost, no shipped-binary size impact.

**Verified live against a real running engine and cross-checked against
`ps`**: real memory readings for Finder (~46MB), Safari (~190-210MB), and
FaceTime (~130MB) matched `ps aux`'s RSS column closely (FaceTime matched
to within 1MB); the first sample for each app correctly reported
`cpu_percent: null` with only `memory_bytes` set, and every sample after
that reported a real, small (0.01-0.2%) CPU% consistent with mostly-idle
apps; sampling correctly continued for a backgrounded app (FaceTime, not
part of any deliberate test action) that had a target_id from an earlier
real focus event, confirming "sample everything tracked, not just the
focused app" actually behaves that way.

## Hover-detection feasibility spike (macOS)

Mirrors Saarang's Windows spike (UI Automation): can the Accessibility
API reliably enumerate Chrome's tab strip and the Dock's icons for a
hover-stats popup, with real bounds + identifying info? **Verdict:
viable for both, with a documented performance characteristic worth
knowing before building on it — not a "this doesn't work," but also not
zero-cost.**

**Chrome's tab strip is real, and reachable — once you look deep
enough.** Each open tab is an `AXRadioButton` with `AXSubrole ==
"AXTabButton"`, grouped under an `AXTabGroup`, with a real `AXTitle`
(the page title — sometimes suffixed with Chrome's own "- Memory usage -
N MB" text, apparently for tabs Chrome itself has flagged as inactive/
memory-heavy, an incidental but relevant discovery for a hover-stats
idea since Chrome is already surfacing something similar itself),
`AXValue` (selected/not), and real `AXPosition`/`AXSize` in global screen
coordinates via `AXValueGetValue` — the same coordinate frame
`CGEventGetLocation` reports the cursor in, so a straight rectangle-
containment check is all hit-testing needs, no coordinate translation.
**Correction to an initial wrong hypothesis, recorded so it isn't
repeated**: an early shallow (depth-3/5) tree walk found nothing but
window-chrome buttons and briefly looked like Chrome needed some
explicit "enable full accessibility" trick (`AXEnhancedUserInterface`,
which in fact failed with `kAXErrorNotImplemented` when tried) — the
real explanation, confirmed by going deeper, is far more mundane: the
toolbar and tab strip simply sit ~6-8 plain `AXGroup` levels deep under
the window (Chrome's Views framework nests containers heavily), not that
any special activation call was required. A real implementation should
search recursively for `AXSubrole == "AXTabButton"` rather than assume
any fixed depth.

**The Dock is simpler and cleaner than Chrome**: `AXUIElementCreateApplication(dockPid)`
→ one `AXChildren` → one `AXList` → each icon is an `AXDockItem` (subrole
`AXApplicationDockItem`/`AXSeparatorDockItem`/`AXTrashDockItem`), with
`AXTitle`, real `AXPosition`/`AXSize`, and — better than expected —
`AXURL` giving the actual `.app` bundle file URL directly (e.g.
`file:///System/Applications/Mail.app/`), from which a real bundle
identifier is resolvable even for an app that *isn't currently running*
(a pinned-but-quit Dock icon has no `NSRunningApplication` to match
against by pid, but does still have this). `AXIsApplicationRunning` is
also directly available per item, no separate cross-reference needed. No
lazy-tree/depth surprise here at all — the full list is immediately
present two levels down.

**Performance: a real, reusable-cache pattern, not a per-mouse-move
scan.** A cold recursive tab-strip walk took ~95-160ms; every call after
that against the same window dropped to 5-12ms regardless of tab count
(measured at both 3 and 23 real open tabs) — consistent with Chrome
caching parts of its own accessibility tree internally after first
access, not something this investigation's code did itself. The Dock
scan was fast from the start (~1-16ms for 32 real icons). **The real
implication for a hover feature: cache each tab/icon's bounds once (or
refresh on a relevant event/short timer), and do the actual per-mouse-
move hit-test as a cheap in-memory rectangle check against that cache —
never re-walk the live accessibility tree on every mouse movement.** This
is a design constraint to build around, not a viability blocker.

**Permission reality, worth knowing before anyone else hits this**:
`AXIsProcessTrusted()` requires the *exact calling binary* to be granted
Accessibility access in System Settings — granting a parent/wrapper
process (in this investigation's case, "Claude Code," the terminal
session's ultimate parent) did **not** extend trust to a `python3`
child process it spawned; the actual interpreter binary
(`/Library/.../bin/python3.14`) had to be added to the Accessibility
list directly, by its real resolved path, before `AXIsProcessTrusted()`
flipped to true and real cross-process AX calls stopped failing with
`kAXErrorCannotComplete` (-25204 — notably *not* the more obviously-named
`kAXErrorAPIDisabled`, a real, documented Apple API quirk worth
recognizing on sight rather than debugging from scratch). Whatever
process ends up making these calls for real (the Tauri GUI app itself,
presumably) will need its own real, signed identity added the same way
during onboarding — this is exactly the permission flow SPEC.md's own
onboarding step already anticipates asking for, not new friction this
feature invents.

**Verified live against real running Chrome (23 real tabs) and the real
Dock (32 real icons)**, including a genuine positive hit-test: the
user's real mouse, hovering a real Dock/Chrome element, correctly
matched against that element's live `AXPosition`/`AXSize` bounds via a
plain rectangle-containment check.

**Not done here, correctly out of scope**: the overlay window itself.
Per the spike's own framing, that's separate, later, and likely the
founder's own UI track — Tauri can create an always-on-top borderless
window cross-platform with no native code; only the hover-detection
this spike covers is genuinely native. **Brittleness across a real
future Chrome update** is inherently something this pass can't test
directly (there's only one Chrome version installed right now) — the
specific subrole names (`AXTabButton`, `AXTabGroup`) and the Dock's
`AXDockItem` structure are informed by community precedent (accessibility
tools and screen-reader compatibility work have relied on this exact
Chrome hierarchy for years, and `AXDockItem` has been stable since early
Mac OS X accessibility APIs), not a guarantee — treat the recursive-
subrole-search approach (not a fixed depth or fixed child index) as the
resilience measure that already follows from this pass's own findings,
not something still to design.

## Session-restore clusters (2026-09-15) — a new idea from this session, not in SPEC.md

The product idea: clicking "restore" on a past session shouldn't just
reopen a pile of individual tabs — it should bring back that session's
tabs and apps together as one thing (a "cluster"), and deleting a
cluster should tear the whole thing down again, tabs and apps both, in
one action. Worked through explicitly with Shrihan before building
anything: the literal ask ("minimize into a cluster that sits on the
real Dock/taskbar") isn't buildable — no desktop OS has any concept of
one dock/taskbar icon representing a bundle of unrelated
windows/processes, a dock icon is always per-application. The agreed
substitute is a **Tidepool-drawn overlay**, the same "we draw our own
UI, not the OS's" answer already recorded for the hover-stats idea
above — not literal native dock fusion.

**Built now, spanning all four pieces of the stack:**

- **Engine (`sessions.py`/`db.py`/`bridge.py`)** — a new
  `session_commands` table and three bridge messages:
  `queue_session_command` (the overlay says "restore"/"delete" for a
  session_id), `poll_session_commands` (extension polls, gets
  not-yet-consumed commands, they're marked consumed in the same call —
  at-most-once delivery, same shape as observations.py's `pushed_at`),
  and `record_session_window` (extension reports back which Chrome
  window it opened for a session). That last one finally gives
  `sessions.window_id` — present in the schema since early in this
  project, never populated — a real writer. `build_session_restore_plan`
  now also returns `session_id`/`label`/`window_id` so a caller doesn't
  need a second lookup. 8 new tests, 288 passing overall (up from 282).
  This is why the overlay doesn't need a live push channel from the
  engine: same polling substitute already used for notification
  delivery, not a new architecture gap.
- **Tauri app (`app/src-tauri/src/lib.rs`, new)** — three commands the
  overlay calls: `list_session_clusters`, `restore_session_cluster`
  (fetches the plan, relaunches every app **in-process** via the
  existing `relaunch_app_by_identity`/`relaunch_app_by_bundle_id`
  functions — no bridge round trip needed for that half, since this
  binary already owns the native relaunch mechanism — then queues a
  `restore` command for the extension to pick up the tab half),
  `delete_session_cluster` (same shape, gracefully quits every app via
  `request_graceful_quit`, then queues `delete`). A third,
  deliberate duplicate of the small TCP `EngineClient` pattern already
  in both sensor files, same reasoning as those two. `relaunch_app`/
  `graceful_quit` are thin `#[cfg]` wrappers giving one call site a name
  that works on both platforms, since Saarang's and Mukil's relaunch
  functions kept their own platform-specific names. Gave
  `relaunch_app_by_identity`/`relaunch_app_by_bundle_id`/
  `request_graceful_quit` (macOS) their first real callers, so their
  `#[allow(dead_code)]` markers are gone on macOS (Windows' Lane-1
  functions still carry theirs — this machine can't compile that `#[cfg]`
  branch to know whether they'd still be needed there too). Compiles
  clean, `cargo build` verified.
- **Extension (`extension/background.js`, `manifest.json`)** — new
  `alarms` permission, `chrome.alarms` (not `setInterval`, which dies
  with an MV3 service worker) polling `poll_session_commands` every
  minute. `executeSessionRestore` now opens a session's tabs into a
  **new dedicated window** (the actual "cluster" as far as Chrome is
  concerned — there's no in-window tab-group wrapper, the window itself
  is the grouping) instead of the current window, and reports the new
  window's id back via `record_session_window`; if the plan already
  carries a live `window_id` from an earlier restore, it focuses that
  window instead of duplicating tabs. A new `executeSessionDelete`
  closes a session's window via `chrome.windows.remove`. **Deliberately
  edited by this session despite `background.js` being Mukil's Lane 2
  file** — same justification CLAUDE.md already gives for why Lane 2 is
  "OS-agnostic, not inherently his" (assigned to him only because his
  machine can test it, not because it's structurally his alone); flagged
  here explicitly rather than silently crossing a lane boundary.
  **The cold-restart delete gap is now closed**: a new
  `request_session_window` bridge message (deliberately a distinct
  response type from `session_restore_plan`, so a lookup can never be
  mistaken for a request to open tabs) lets `executeSessionDelete` fall
  back to the engine's persisted `window_id` when `sessionWindowIds`
  doesn't have it locally, instead of giving up with a warning. `node
  --check` clean, 2 new engine tests (290 total). **Correction to this
  entry's first draft**: it claimed "no real Chrome load, same blocker
  as Mukil's machine" — wrong, conflated the two. This machine is
  Shrihan's own, which already has the extension loaded and a real
  native-messaging host registered (confirmed:
  `~/Library/Application Support/Google/Chrome/NativeMessagingHosts/
  com.tidepool.bridge.json` present, pointing at this repo's
  `tidepool-native-host` binary) — the Chrome-153.x `--load-extension`
  blocker belongs to Mukil's machine specifically (see the real
  embeddings verification entry above). Now actually run live — see the
  end-to-end verification entry below.
- **UI (`app/src/`, first real panel — SPEC.md §6.3's own dedicated
  design pass has not happened yet, this is a functional first pass
  scoped to just this feature, not that pass)** — replaced the default
  Tauri template with a Sessions panel: one card per session (label,
  item count, started/ended time), Restore/Delete buttons calling the
  three commands above, inline error display if some apps failed to
  relaunch/quit. Light/dark aware, matching the template's existing
  `prefers-color-scheme` handling.

**Now verified live end-to-end, against Shrihan's real running engine
and real Chrome — asked first, per the gap above, then run with his
explicit go-ahead.** The engine's long-running process (up since before
this session) was restarted to pick up this feature's code — self-
healing, same as the embeddings verification: the already-running
native host and the already-loaded extension reconnected automatically,
no manual re-registration needed. Sequence, driven by a throwaway script
talking directly to the real bridge-2 socket (not committed to the
repo): sent one synthetic focus event (`example.com/tidepool-live-test`,
clearly labeled, harmless) → found the resulting session via
`request_sessions` → `queue_session_command` with `action: "restore"` →
polled `request_session_window` and watched a real `window_id`
(`519012054`) appear within one `chrome.alarms` cycle → **Shrihan
confirmed a real new Chrome window actually opened** with the test tab →
`queue_session_command` with `action: "delete"` → **Shrihan confirmed
the window actually closed** on the next poll. Every hop worked on the
first real attempt: the command queue, the alarm-driven poll, opening a
dedicated cluster window, recording its id back to the engine, and
tearing it down again. This is real confidence the feature works, not
just that its pieces pass in isolation — the one thing 290 passing tests
alone couldn't have shown.
- **App quitting still only works against the placeholder allowlist**
  (`PLACEHOLDER_QUIT_ALLOWLIST` in each sensor file) — an app not on it
  fails gracefully (shows up in `delete_session_cluster`'s
  `quit_errors`, the tab/window side still closes) rather than crashing,
  but real allowlist-driven quitting is still blocked on the onboarding
  UI that doesn't exist yet, same gap §9.1 already documents.
- **The "cluster" is a Chrome window, not a visually fused unit with the
  relaunched apps.** The overlay's card is what ties a session's tabs
  and apps together conceptually; there's no on-screen arrangement
  (tiling, positioning) connecting the actual restored window and the
  actual relaunched app windows once they're open — window
  layout/positioning is the same §10.2 gap already blocked on
  accessibility-API work neither sensor has built.
