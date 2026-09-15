//! macOS application observation and execution (SPEC.md §9.1/§10;
//! CLAUDE.md "Build order" step 2 and "Remaining v1 work division" ->
//! Mukil's Lane 1). Two halves, both macOS/Cocoa, both living here rather
//! than split into more files, mirroring Saarang's Windows
//! `app_sensor.rs` being home to both halves on that platform too:
//!
//! - **Observation** (below): watches which application has OS-level
//!   foreground focus and how long the user has gone without
//!   keyboard/mouse input, and reports focus/idle events to the engine
//!   over bridge 2 -- the same event shape and flush-on-switch pattern
//!   `extension/background.js` and the Windows `app_sensor.rs` (see
//!   CLAUDE.md's "The Windows app sensor") already use.
//! - **Actions** (bottom of this file): Dock reordering, allowlisted
//!   graceful quit, and app relaunch-by-bundle-id -- the OS-mechanical
//!   execution side of §9.1/§10, built against synthetic/hardcoded input
//!   for now since the engine fields that will drive them for real
//!   (`dock_order`, quit-candidate identification) don't exist yet. See
//!   that section's own doc comment for specifics.
//!
//! Focus changes are detected via `NSWorkspace`'s
//! `didActivateApplicationNotification`, not by polling the frontmost
//! application on a timer -- macOS posts this the instant the active
//! application actually changes, so a dwell duration is bounded only by
//! real event timestamps, same reasoning (and same early mistake to
//! avoid) as the Windows sensor's `SetWinEventHook` vs. its original
//! 2-second `GetForegroundWindow` poll. Idle detection has no equivalent
//! OS event -- there's no notification for "nothing has happened in N
//! minutes" on macOS either -- so, exactly like the Windows sensor, that
//! part is still a lightweight timer.
//!
//! Per MIGRATION-python-engine.md §2.1, this code never opens SQLite
//! itself -- it only ever sends events over the bridge-2 TCP socket, same
//! rule `native_host.rs` and the Windows sensor already follow.
//! `EngineClient` here is a deliberate duplicate of the ones in
//! `native_host.rs` and the Windows `app_sensor.rs`, same reasoning: no
//! shared module, and neither of those files was touched for this task.
//!
//! **Threading, and why this looks different from the Windows file**:
//! `NSWorkspace` delivers its notification through the operation queue we
//! register with, and the natural choice -- the main queue -- runs on the
//! app's actual main thread, which Tauri's own AppKit run loop is already
//! pumping. Unlike Windows (which dedicates an entire OS thread, with its
//! own message loop, to this sensor so it never shares a thread with
//! anything else), doing the engine socket I/O for every focus switch
//! directly on *this* app's main thread would risk stalling the UI on
//! network I/O -- even loopback I/O can stall if the engine is slow to
//! accept/respond. So the notification handler and the idle-poll timer
//! (see below) both do only trivial work -- read the frontmost app,
//! timestamp it -- and hand off to one dedicated background thread (via
//! an `mpsc` channel) that owns all mutable sensor state and every
//! `EngineClient` call, the same "confined to one thread" property the
//! Windows file gets from thread-local state, just arrived at
//! differently because the event source itself isn't a thread we spawned.
//!
//! Lives in its own file rather than sharing `app_sensor.rs` behind a
//! `#[cfg]` split within one file, so this and the Windows sensor are two
//! independent tracks that never touch the same file (see `lib.rs`'s
//! module declarations and CLAUDE.md's "Who's building what").

use std::collections::HashMap;
use std::io::{self, BufRead, BufReader, Write};
use std::net::TcpStream;
use std::ptr::NonNull;
use std::sync::mpsc;

use block2::RcBlock;
use libproc::pid_rusage::{pidrusage, RUsageInfoV4};
use objc2::rc::Retained;
use objc2_app_kit::{
    NSApplicationActivationPolicy, NSRunningApplication, NSWorkspace, NSWorkspaceDidActivateApplicationNotification,
    NSWorkspaceDidWakeNotification, NSWorkspaceOpenConfiguration, NSWorkspaceWillSleepNotification,
};
use objc2_foundation::{ns_string, NSDistributedNotificationCenter, NSNotification, NSOperationQueue, NSString};

// Must match tidepool_engine.bridge.HOST/PORT exactly -- same duplication
// the Windows sensor and native_host.rs already carry, for the same
// reason (no shared config source between these binaries/languages).
const ENGINE_HOST: &str = "127.0.0.1";
const ENGINE_PORT: u16 = 47823;

// How often to check accumulated idle time. Doesn't affect focus-switch
// timing precision at all (that's event-driven, via the NSWorkspace
// notification) -- it only bounds how quickly an idle transition is
// noticed. Same untuned-starting-point spirit as the Windows sensor's
// identical constant and background.js's MIN_FOCUS_DURATION_MS.
const IDLE_POLL_INTERVAL_MS: u64 = 1000;

// Below this, a focus period is switcher/Spotlight noise rather than real
// attention -- mirrors the Windows sensor's identical constant and
// extension/background.js's MIN_FOCUS_DURATION_MS, same SPEC.md §5.3
// reasoning (reinforcement shouldn't be inflated by blips).
const MIN_FOCUS_DURATION_MS: i64 = 750;

// How long with no keyboard/mouse input before the user counts as idle.
// Untuned starting point, matches the Windows sensor's identical value.
const IDLE_THRESHOLD_MS: i64 = 3 * 60 * 1000;

// How often to sample per-app resource usage (SPEC.md §8.1) -- "every
// few minutes," deliberately decoupled from focus-switch/idle-poll
// cadence entirely, since resource cost matters most for apps sitting
// idle in the background, not just the currently-focused one. Starting
// guess, same spirit as the engine's own SAMPLE_STALENESS_MS
// (`resource_cost.py`, 15 minutes) -- frequent enough that a sample is
// very unlikely to go stale between ticks under normal operation.
const RESOURCE_SAMPLE_INTERVAL_MS: u64 = 3 * 60 * 1000;

// Screen lock/unlock has no AppKit-level notification (NSWorkspace only
// covers whole-system sleep/wake, not session lock, which is a separate
// concept on macOS -- a machine can be locked while fully awake). These
// two are undocumented by Apple but have been the stable, widely-used
// mechanism for this for over a decade (used by e.g. Hammerspoon and
// countless menu bar utilities); posted to the *distributed* notification
// center, not the regular one NSWorkspace uses.
const SCREEN_IS_LOCKED_NOTIFICATION: &str = "com.apple.screenIsLocked";
const SCREEN_IS_UNLOCKED_NOTIFICATION: &str = "com.apple.screenIsUnlocked";

// CGEventSourceStateID / CGEventType constants from
// <CoreGraphics/CGEventSource.h> and <CoreGraphics/CGEventTypes.h> --
// stable since Mac OS X 10.4, not exposed by the `core-graphics` crate
// (it only wraps CGEventSourceStateID's *type*, not this function), so
// declared directly against the framework instead of adding a dependency
// for one call. HIDSystemState (raw physical input, regardless of which
// process would receive it) is the closest match to Win32
// GetLastInputInfo's semantics, which is what the Windows sensor uses.
const K_CG_EVENT_SOURCE_STATE_HID_SYSTEM_STATE: i32 = 1;
const K_CG_ANY_INPUT_EVENT_TYPE: u32 = u32::MAX;

#[link(name = "CoreGraphics", kind = "framework")]
extern "C" {
    fn CGEventSourceSecondsSinceLastEventType(state_id: i32, event_type: u32) -> f64;
}

/// Milliseconds since the last keyboard/mouse input, system-wide. Returns
/// 0 on an implausible negative reading rather than erroring the whole
/// sensor over it -- worst case that reads as "not idle", same
/// fail-open choice the Windows sensor's `idle_duration_ms` makes.
fn idle_duration_ms() -> i64 {
    let seconds = unsafe {
        CGEventSourceSecondsSinceLastEventType(K_CG_EVENT_SOURCE_STATE_HID_SYSTEM_STATE, K_CG_ANY_INPUT_EVENT_TYPE)
    };
    if seconds.is_finite() && seconds >= 0.0 {
        (seconds * 1000.0) as i64
    } else {
        0
    }
}

struct EngineClient {
    reader: BufReader<TcpStream>,
    write_stream: TcpStream,
}

impl EngineClient {
    fn connect() -> io::Result<Self> {
        let stream = TcpStream::connect((ENGINE_HOST, ENGINE_PORT))?;
        let read_stream = stream.try_clone()?;
        Ok(Self { reader: BufReader::new(read_stream), write_stream: stream })
    }

    /// One request, one response -- matches the engine's per-line
    /// request/response protocol (bridge.py), same as native_host.rs and
    /// the Windows sensor.
    fn send(&mut self, value: &serde_json::Value) -> io::Result<serde_json::Value> {
        let mut line = serde_json::to_string(value)?;
        line.push('\n');
        self.write_stream.write_all(line.as_bytes())?;
        self.write_stream.flush()?;

        let mut response_line = String::new();
        let n = self.reader.read_line(&mut response_line)?;
        if n == 0 {
            return Err(io::Error::new(io::ErrorKind::UnexpectedEof, "engine closed the connection"));
        }
        serde_json::from_str(&response_line)
            .map_err(|e| io::Error::new(io::ErrorKind::InvalidData, e.to_string()))
    }
}

#[derive(Clone, PartialEq, Eq)]
struct AppIdentity {
    // macOS has a real bundle identifier concept, unlike Windows -- so
    // unlike the Windows sensor's `app_bundle_id` (which has to fall back
    // to an exe path, or a synthesized "aumid:..." string, because Win32
    // has nothing like this), this is almost always a genuine bundle ID
    // (e.g. "com.google.Chrome"), naturally stable across relaunches and
    // updates. Falls back to the running app's executable path only for
    // the rare bundle-less process (a bare Unix binary launched in a way
    // that gives it a Dock presence) that has no bundle identifier at
    // all.
    identity: String,
    title: String,
}

fn now_ms() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_millis() as i64)
        .unwrap_or(0)
}

/// The frontmost application right now, and its display name. None if
/// there's no frontmost application (briefly possible during
/// login/logout) or its identity can't be resolved at all.
///
/// **The macOS analogue of the Windows sensor's UWP/`ApplicationFrameHost`
/// problem**: Windows needed `resolve_hosted_pid`/AUMID handling because
/// Win32 identity is fundamentally window/pid-based, and several
/// logically distinct UWP apps share one host *process*. macOS sidesteps
/// that category of bug by design -- `NSRunningApplication` already
/// identifies the whole application, not a window or a pid, so a
/// multi-process app (Chrome's many renderer/GPU helpers, Electron apps,
/// etc.) never presents as more than one `NSRunningApplication`; helper
/// processes don't get their own foreground/activation identity to
/// collide with anything. The failure mode that *does* exist here runs
/// the other direction: `activationPolicy() == .prohibited` marks a
/// process that has deliberately opted out of ever being a real,
/// user-facing foreground app (background agents/daemons with no UI) --
/// if one of these is ever momentarily reported as `frontmostApplication`
/// (observed in the wild around login/logout and Spotlight-triggered
/// helper launches), attributing focus dwell time to it would be
/// spurious, so it's filtered out here the same way the Windows sensor
/// skips a tick it can't resolve a real identity for.
fn foreground_app() -> Option<AppIdentity> {
    let app: Retained<NSRunningApplication> = NSWorkspace::sharedWorkspace().frontmostApplication()?;
    if app.activationPolicy() == NSApplicationActivationPolicy::Prohibited {
        return None;
    }

    let identity = app
        .bundleIdentifier()
        .map(|s| s.to_string())
        .or_else(|| app.executableURL().and_then(|url| url.path()).map(|s| s.to_string()))?;
    let title = app.localizedName().map(|s| s.to_string()).unwrap_or_else(|| identity.clone());

    Some(AppIdentity { identity, title })
}

/// (Re)connects to the engine first if needed, sends `value`, and
/// returns the parsed response if the round trip succeeded. Per
/// migration doc §2.3/native_host.rs, "engine not running" is a real,
/// expected state -- drop the message rather than buffering it (the
/// next call will simply try to reconnect); `context` is only for the
/// error log, describing what was being sent. Shared plumbing between
/// `send_event` (which needs the response to learn a target_id) and
/// `send_resource_sample` (which doesn't need anything back). Only ever
/// called from the dedicated worker thread in `spawn()`, never from the
/// main thread.
fn send_to_engine(state: &mut SensorState, value: &serde_json::Value, context: &str) -> Option<serde_json::Value> {
    if state.client.is_none() {
        state.client = EngineClient::connect().ok();
    }
    let c = state.client.as_mut()?;
    match c.send(value) {
        Ok(response) => Some(response),
        Err(e) => {
            eprintln!("tidepool: app sensor failed to send {context}: {e}");
            state.client = None; // force a fresh connection attempt next time
            None
        }
    }
}

/// Sends one focus/idle event and, from a successful ack, learns
/// `app.identity`'s real engine `target_id` -- the only place this
/// sensor ever learns one, mirroring `extension/background.js`'s
/// `tabTargetIds` (populated from its own focus-event acks). Needed for
/// `sample_resource_usage` below, which can only ever report a resource
/// sample against a target_id the engine has already resolved.
fn send_event(state: &mut SensorState, kind: &str, app: &AppIdentity, ts: i64, duration_ms: Option<i64>) {
    let mut event = serde_json::json!({
        "type": "event",
        "kind": kind,
        "target": {
            "kind": "app",
            "app_bundle_id": app.identity,
            "title": app.title,
        },
        "ts": ts,
    });
    if let Some(d) = duration_ms {
        event["duration_ms"] = serde_json::json!(d);
    }

    if let Some(response) = send_to_engine(state, &event, &format!("{kind} event")) {
        if let Some(target_id) = response.get("target_id").and_then(|v| v.as_str()) {
            state.bundle_id_to_target_id.insert(app.identity.clone(), target_id.to_string());
        }
    }
}

/// SPEC.md §8.1: reports one app's current memory/CPU to the engine.
/// `target_id` must already be known (see `send_event` above) -- a
/// resource sample can only ever describe a target the engine has
/// already created from a real focus event, same rule
/// `resource_cost.py`'s `handle_resource_sample` enforces on the
/// receiving end.
fn send_resource_sample(
    state: &mut SensorState,
    target_id: &str,
    ts: i64,
    memory_bytes: Option<u64>,
    cpu_percent: Option<f64>,
) {
    let mut sample = serde_json::json!({
        "type": "resource_sample",
        "target_id": target_id,
        "ts": ts,
    });
    if let Some(m) = memory_bytes {
        sample["memory_bytes"] = serde_json::json!(m);
    }
    if let Some(cpu) = cpu_percent {
        sample["cpu_percent"] = serde_json::json!(cpu);
    }
    send_to_engine(state, &sample, "resource_sample");
}

/// The live pid of the (first, if somehow more than one) running
/// instance of `bundle_id`, or None if it isn't running at all right
/// now -- an app this sensor has a target_id for but that's since quit
/// has nothing to sample.
fn live_pid_for_bundle_id(bundle_id: &str) -> Option<i32> {
    let running = NSRunningApplication::runningApplicationsWithBundleIdentifier(&NSString::from_str(bundle_id));
    running.iter().next().map(|app| app.processIdentifier())
}

/// Per-bundle-id bookkeeping for turning `proc_pid_rusage`'s cumulative
/// CPU-time counters into a CPU% *rate* -- see `sample_resource_usage`.
struct ResourceTracking {
    pid: i32,
    cpu_time_ns: u64,
    sampled_at: i64,
}

/// SPEC.md §8.1: periodic per-app resource sampling, triggered by
/// `SensorMsg::SampleTick`. Only ever samples apps this sensor already
/// has a real engine `target_id` for (`state.bundle_id_to_target_id`,
/// learned from a prior focus-event ack) -- an app never focused this
/// session, or one the engine hasn't acked yet, has nothing to attach a
/// sample to. Memory (`ri_resident_size`) is instantaneous; CPU%
/// requires two samples, since `ri_user_time`/`ri_system_time` are
/// cumulative nanosecond counters since process start, not a rate --
/// one reading alone says nothing about *recent* usage. A pid mismatch
/// against the last tracked sample (the app quit and relaunched since)
/// resets the baseline instead of computing a nonsensical delta across
/// two unrelated processes' histories; the first sample for a given pid
/// therefore always reports memory only, with a real CPU% following on
/// the next tick.
///
/// Deliberately not clamped to 100%: a multi-threaded process can
/// legitimately use more than one CPU core at once (Activity Monitor
/// shows exactly this, e.g. "150%"), and clamping would misrepresent a
/// genuinely CPU-heavy app as merely fully-loaded on one core.
fn sample_resource_usage(state: &mut SensorState, ts: i64) {
    let bundle_ids: Vec<String> = state.bundle_id_to_target_id.keys().cloned().collect();
    for bundle_id in bundle_ids {
        let Some(pid) = live_pid_for_bundle_id(&bundle_id) else {
            continue;
        };
        let Ok(usage) = pidrusage::<RUsageInfoV4>(pid) else {
            continue;
        };

        let memory_bytes = usage.ri_resident_size;
        let cpu_time_ns = usage.ri_user_time + usage.ri_system_time;

        let cpu_percent = match state.resource_tracking.get(&bundle_id) {
            Some(prev) if prev.pid == pid && ts > prev.sampled_at => {
                let elapsed_ns = (ts - prev.sampled_at) as f64 * 1_000_000.0;
                let cpu_delta_ns = cpu_time_ns.saturating_sub(prev.cpu_time_ns) as f64;
                Some((cpu_delta_ns / elapsed_ns * 100.0).max(0.0))
            }
            _ => None,
        };

        state.resource_tracking.insert(bundle_id.clone(), ResourceTracking { pid, cpu_time_ns, sampled_at: ts });

        // Cloned out rather than borrowed: the immediately following
        // call needs `&mut state` itself (to reconnect/send), which
        // would conflict with a borrow of one of its own fields held
        // across the call.
        let Some(target_id) = state.bundle_id_to_target_id.get(&bundle_id).cloned() else {
            continue;
        };
        send_resource_sample(state, &target_id, ts, Some(memory_bytes), cpu_percent);
    }
}

/// What the lightweight producers (the main-thread notification handlers
/// and the idle-poll thread) hand off to the one worker thread that owns
/// all real state and engine I/O.
enum SensorMsg {
    ForegroundChanged { app: Option<AppIdentity>, ts: i64 },
    IdleTick { idle_ms: i64, ts: i64 },
    // System sleep/wake (NSWorkspaceWillSleepNotification/DidWake) and
    // screen lock/unlock (the distributed "com.apple.screenIs{Un,}Locked"
    // notifications) are treated identically, same as the Windows
    // sensor's WM_POWERBROADCAST/WM_WTSSESSION_CHANGE handling -- both
    // are "attention has definitely stopped/resumed" signals, just from
    // two different OS subsystems.
    EnterLockedOrSuspended { ts: i64 },
    ExitLockedOrSuspended { ts: i64 },
    // SPEC.md §8.1, fired on its own independent timer
    // (RESOURCE_SAMPLE_INTERVAL_MS) -- see `sample_resource_usage`.
    SampleTick { ts: i64 },
}

/// All mutable sensor state, confined to the worker thread spawned in
/// `spawn()` -- the message producers never touch this directly, only
/// send `SensorMsg`s to it, so no locking is needed here despite the
/// state being fed from multiple threads.
struct SensorState {
    client: Option<EngineClient>,
    current_app: Option<AppIdentity>,
    focus_started_at: Option<i64>,
    idle: bool,
    // Set by a real sleep/lock notification (see
    // `enter_locked_or_suspended`), distinct from plain no-input `idle`
    // so the periodic no-input idle check (`SensorMsg::IdleTick`) can't
    // mistake "asleep/locked but idle_ms happens to read low" (e.g.
    // synthetic input right at wake, before the unlock notification
    // lands) for "user is back" -- only the matching resume/unlock
    // notification clears this. Same split, same reasoning, as the
    // Windows sensor's `locked_or_suspended` field.
    locked_or_suspended: bool,
    // SPEC.md §8.1 bookkeeping -- see `send_event`/`sample_resource_usage`.
    bundle_id_to_target_id: HashMap<String, String>,
    resource_tracking: HashMap<String, ResourceTracking>,
}

/// Flushes the previous app's dwell time (if it clears the noise floor)
/// and starts tracking whatever is newly in front. Shared by real
/// foreground-change handling and by idle-resume, which also needs to
/// (re)start a focus period against whatever's actually foreground once
/// input comes back -- identical role to the Windows sensor's function of
/// the same name.
fn flush_and_switch(state: &mut SensorState, new_app: Option<AppIdentity>, now: i64) {
    if let (Some(old_app), Some(started)) = (state.current_app.clone(), state.focus_started_at) {
        let duration = now - started;
        if duration >= MIN_FOCUS_DURATION_MS {
            send_event(state, "focus", &old_app, started, Some(duration));
        }
    }
    state.current_app = new_app;
    state.focus_started_at = Some(now);
}

/// Flushes the current app's dwell time up to `boundary_ts` (if it clears
/// the noise floor) and transitions into the "not attributing focus"
/// state, leaving `current_app` itself untouched. Shared by two callers
/// with different ideas of when the boundary actually was: the no-input
/// idle tick (which backdates it to the moment input actually stopped)
/// and `enter_locked_or_suspended` (where the notification itself arrives
/// exactly when the boundary happened, no backdating needed) -- same
/// split as the Windows sensor's function of the same name.
fn flush_to_idle(state: &mut SensorState, boundary_ts: i64) {
    if let (Some(app), Some(started)) = (state.current_app.clone(), state.focus_started_at) {
        let duration = boundary_ts - started;
        if duration >= MIN_FOCUS_DURATION_MS {
            send_event(state, "focus", &app, started, Some(duration));
        }
        send_event(state, "idle", &app, boundary_ts, None);
    }
    state.idle = true;
    state.focus_started_at = None;
}

/// Leaves the "not attributing focus" state and starts a fresh focus
/// period against whatever's actually foreground right now. Shared by the
/// no-input idle tick's resume branch and by `exit_locked_or_suspended`.
fn resume_from_idle(state: &mut SensorState, now: i64) {
    state.idle = false;
    flush_and_switch(state, foreground_app(), now);
}

/// System sleep or screen lock: closes out whatever was being attended to
/// right now -- unlike the no-input idle tick, the notification tells us
/// exactly when this happened, no need to infer it after the fact -- and
/// suppresses foreground churn (via the existing `state.idle` check on
/// `ForegroundChanged`) until the matching resume/unlock arrives. Also
/// sets `locked_or_suspended`, since a plain `idle` flag alone would leave
/// the no-input idle tick free to "resume" us the moment `idle_ms`
/// happens to dip below threshold -- which can happen while still
/// genuinely locked/asleep (e.g. a Bluetooth accessory momentarily
/// registering input right at wake). Same reasoning as the Windows
/// sensor's identical function.
fn enter_locked_or_suspended(state: &mut SensorState, now: i64) {
    flush_to_idle(state, now);
    state.locked_or_suspended = true;
}

/// System wake or screen unlock. Guarded on `locked_or_suspended`
/// actually being set, so a stray resume/unlock notification with no
/// matching suspend/lock doesn't spuriously reset `focus_started_at`.
fn exit_locked_or_suspended(state: &mut SensorState, now: i64) {
    if !state.locked_or_suspended {
        return;
    }
    state.locked_or_suspended = false;
    resume_from_idle(state, now);
}

/// The worker thread's main loop: owns `SensorState` outright and applies
/// each incoming message exactly the way the Windows sensor's
/// `win_event_proc`/`timer_proc` apply theirs, just driven by channel
/// messages instead of being callbacks on a shared message-loop thread.
fn run_worker(rx: mpsc::Receiver<SensorMsg>, initial_app: Option<AppIdentity>) {
    let mut state = SensorState {
        client: None,
        current_app: initial_app,
        focus_started_at: Some(now_ms()),
        idle: false,
        locked_or_suspended: false,
        bundle_id_to_target_id: HashMap::new(),
        resource_tracking: HashMap::new(),
    };

    for msg in rx {
        match msg {
            SensorMsg::ForegroundChanged { app, ts } => {
                // While idle (including locked/suspended, which also sets
                // this flag -- see enter_locked_or_suspended), foreground
                // churn is ignored -- idle-resume is what re-syncs to
                // reality, matching the Windows sensor's identical guard
                // in `win_event_proc`.
                if state.idle {
                    continue;
                }
                if app == state.current_app {
                    continue;
                }
                flush_and_switch(&mut state, app, ts);
            }
            SensorMsg::IdleTick { idle_ms, ts } => {
                // The system is asleep or the screen is locked --
                // idle_duration_ms is meaningless in that state (no real
                // input is possible while locked/asleep), and only a
                // matching resume/unlock (`exit_locked_or_suspended`) is
                // allowed to clear this, same guard as the Windows
                // sensor's `timer_proc`.
                if state.locked_or_suspended {
                    continue;
                }

                let currently_idle = idle_ms >= IDLE_THRESHOLD_MS;
                if currently_idle && !state.idle {
                    // Just crossed into idle: back-date the boundary to
                    // the moment input actually stopped (not "now"), so
                    // the logged dwell time excludes the idle gap itself.
                    let idle_since = ts - idle_ms;
                    flush_to_idle(&mut state, idle_since);
                } else if !currently_idle && state.idle {
                    // Coming back from idle: foreground-change messages
                    // were ignored for the whole idle stretch above, so
                    // this is also the point `current_app` gets re-synced
                    // to reality.
                    resume_from_idle(&mut state, ts);
                }
            }
            SensorMsg::EnterLockedOrSuspended { ts } => enter_locked_or_suspended(&mut state, ts),
            SensorMsg::ExitLockedOrSuspended { ts } => exit_locked_or_suspended(&mut state, ts),
            SensorMsg::SampleTick { ts } => sample_resource_usage(&mut state, ts),
        }
    }
}

/// Spawns the focus/idle sensor: registers the `NSWorkspace` activation
/// notification (delivered on the main queue, i.e. this app's main
/// thread) and starts the idle-poll and worker threads. Must be called
/// from the main thread, before Tauri's own `.run()` starts pumping it,
/// so no early activation notification is missed. Fire-and-forget, same
/// pattern as `spawn_engine()` in lib.rs and the Windows sensor's
/// `spawn()` -- if the engine isn't up yet, `send_event` just drops
/// events and the next one retries the connection.
pub fn spawn() {
    let (tx, rx) = mpsc::channel::<SensorMsg>();

    // Prime state with whatever's frontmost right now, so the first real
    // switch has a valid `started_at` to measure from -- same idea as the
    // Windows sensor priming `STATE` before installing its hook.
    let initial_app = foreground_app();

    std::thread::spawn(move || run_worker(rx, initial_app));

    let idle_tx = tx.clone();
    std::thread::spawn(move || loop {
        std::thread::sleep(std::time::Duration::from_millis(IDLE_POLL_INTERVAL_MS));
        let idle_ms = idle_duration_ms();
        let _ = idle_tx.send(SensorMsg::IdleTick { idle_ms, ts: now_ms() });
    });

    // SPEC.md §8.1, its own independent cadence -- see
    // RESOURCE_SAMPLE_INTERVAL_MS/sample_resource_usage.
    let sample_tx = tx.clone();
    std::thread::spawn(move || loop {
        std::thread::sleep(std::time::Duration::from_millis(RESOURCE_SAMPLE_INTERVAL_MS));
        let _ = sample_tx.send(SensorMsg::SampleTick { ts: now_ms() });
    });

    // Registered on the main queue so the notification handler runs on
    // the app's actual main thread (see the module doc comment for why
    // that's deliberately kept trivial -- read + timestamp + hand off,
    // nothing that can block). Never unregistered: this sensor is meant
    // to run for the app's whole lifetime, same as the Windows sensor
    // never calls `UnhookWinEvent` except on an exit path that in
    // practice never runs either.
    let center = NSWorkspace::sharedWorkspace().notificationCenter();
    let activation_tx = tx.clone();
    let block = RcBlock::new(move |_notification: NonNull<NSNotification>| {
        // Re-queries the frontmost application fresh rather than reading
        // it out of the notification's userInfo -- exactly mirroring the
        // Windows sensor's `win_event_proc`, which also calls
        // `foreground_app()` fresh instead of trusting the callback's own
        // hwnd parameter.
        let app = foreground_app();
        let _ = activation_tx.send(SensorMsg::ForegroundChanged { app, ts: now_ms() });
    });
    unsafe {
        center.addObserverForName_object_queue_usingBlock(
            Some(NSWorkspaceDidActivateApplicationNotification),
            None,
            Some(&NSOperationQueue::mainQueue()),
            &block,
        );
    }

    // System sleep/wake -- same NSWorkspace notification center as
    // above, registered the same way. Without this, a suspend just gets
    // logged as continued focus on whatever was foreground until the
    // no-input idle tick notices, up to IDLE_THRESHOLD_MS late, and for a
    // real suspend (not just a lock) the entire asleep duration could log
    // as one bogus dwell block against whatever was open when the lid
    // closed -- same bug the Windows sensor's WM_POWERBROADCAST handling
    // fixes there.
    let sleep_tx = tx.clone();
    let sleep_block = RcBlock::new(move |_notification: NonNull<NSNotification>| {
        let _ = sleep_tx.send(SensorMsg::EnterLockedOrSuspended { ts: now_ms() });
    });
    unsafe {
        center.addObserverForName_object_queue_usingBlock(
            Some(NSWorkspaceWillSleepNotification),
            None,
            Some(&NSOperationQueue::mainQueue()),
            &sleep_block,
        );
    }
    let wake_tx = tx.clone();
    let wake_block = RcBlock::new(move |_notification: NonNull<NSNotification>| {
        let _ = wake_tx.send(SensorMsg::ExitLockedOrSuspended { ts: now_ms() });
    });
    unsafe {
        center.addObserverForName_object_queue_usingBlock(
            Some(NSWorkspaceDidWakeNotification),
            None,
            Some(&NSOperationQueue::mainQueue()),
            &wake_block,
        );
    }

    // Screen lock/unlock: a separate concept from sleep on macOS (the
    // machine can be locked while fully awake), so it needs its own
    // notifications -- posted to the *distributed* notification center,
    // not the one NSWorkspace uses above. `NSDistributedNotificationCenter`
    // derefs to `NSNotificationCenter`, so the same block-based API
    // applies unchanged. Treated identically to sleep/wake (see
    // `SensorMsg::EnterLockedOrSuspended`'s doc comment).
    let distributed_center = NSDistributedNotificationCenter::defaultCenter();
    let lock_tx = tx.clone();
    let lock_block = RcBlock::new(move |_notification: NonNull<NSNotification>| {
        let _ = lock_tx.send(SensorMsg::EnterLockedOrSuspended { ts: now_ms() });
    });
    unsafe {
        distributed_center.addObserverForName_object_queue_usingBlock(
            Some(ns_string!(SCREEN_IS_LOCKED_NOTIFICATION)),
            None,
            Some(&NSOperationQueue::mainQueue()),
            &lock_block,
        );
    }
    let unlock_tx = tx.clone();
    let unlock_block = RcBlock::new(move |_notification: NonNull<NSNotification>| {
        let _ = unlock_tx.send(SensorMsg::ExitLockedOrSuspended { ts: now_ms() });
    });
    unsafe {
        distributed_center.addObserverForName_object_queue_usingBlock(
            Some(ns_string!(SCREEN_IS_UNLOCKED_NOTIFICATION)),
            None,
            Some(&NSOperationQueue::mainQueue()),
            &unlock_block,
        );
    }

    // AppKit's notification centers retain each block internally for as
    // long as the observer stays registered (i.e. for the app's
    // lifetime), so it's safe to let these local `RcBlock` handles drop
    // here without deregistering anything.
}

// ============================================================================
// Actions (SPEC.md §9.1/§10) -- Dock reordering, allowlisted graceful
// quit, and app relaunch-by-bundle-id.
//
// Per this project's "engine decides, client executes" principle (see
// CLAUDE.md), none of these three functions decide *what* to reorder,
// quit, or relaunch -- that's the engine's job (`dock_order`, a
// quit-candidate check, and `session_restore_plan.apps` respectively).
// `dock_order` and quit-candidate identification don't exist engine-side
// yet, so the first two are built and manually verified against
// synthetic/hardcoded input, exactly like Saarang's identical Windows
// items -- there is deliberately no caller anywhere in this codebase yet
// wiring real engine output into them. Nothing here is spawned from
// `spawn()`/called from `lib.rs` yet for the same reason: there's nothing
// real to react to until the engine side lands.
// ============================================================================

/// Placeholder-only: the real allowlist is a UI/onboarding concept
/// (SPEC.md §9.1 -- "user explicitly picks, once during setup, which
/// applications are quittable") that doesn't exist yet. This exists so
/// `request_graceful_quit` has *something* to check against in the
/// meantime, same as Saarang's identical placeholder on Windows -- swap
/// for the real onboarding-driven allowlist once the UI track ships it.
#[allow(dead_code)] // no caller yet -- see the "Actions" section doc comment above
const PLACEHOLDER_QUIT_ALLOWLIST: &[&str] = &["com.apple.TextEdit", "com.apple.calculator"];

/// Requests a graceful quit of every running instance of `bundle_id`, if
/// and only if it's on `PLACEHOLDER_QUIT_ALLOWLIST`. Uses
/// `NSRunningApplication.terminate()`, never `forceTerminate()` -- per
/// SPEC.md §9.1, "always request a graceful quit, never force-quit...
/// this is a hard requirement, not a nice-to-have," since a graceful quit
/// lets the application itself prompt to save unsaved work, exactly the
/// way choosing Quit from the Dock/menu bar would. `terminate()` returns
/// whether the *request* was sent, not whether the app actually quit (it
/// may still show a save-changes dialog and the user can cancel) --
/// that's real, intended behavior of a graceful quit, not something to
/// paper over.
///
/// Returns `Err` if `bundle_id` isn't on the allowlist (nothing is
/// touched) or if it isn't currently running; `Ok(count)` with how many
/// running instances were sent a terminate request otherwise (almost
/// always 0 or 1 in practice, but `NSRunningApplication` doesn't rule out
/// more).
#[allow(dead_code)] // no caller yet -- see the "Actions" section doc comment above
pub fn request_graceful_quit(bundle_id: &str) -> Result<usize, String> {
    if !PLACEHOLDER_QUIT_ALLOWLIST.contains(&bundle_id) {
        return Err(format!("{bundle_id} is not on the (placeholder) quit allowlist"));
    }

    let running = NSRunningApplication::runningApplicationsWithBundleIdentifier(&NSString::from_str(bundle_id));
    if running.is_empty() {
        return Err(format!("{bundle_id} is not currently running"));
    }

    let mut requested = 0;
    for app in running.iter() {
        if app.terminate() {
            requested += 1;
        }
    }
    Ok(requested)
}

/// Launches (or, per `openApplicationAtURL_configuration_completionHandler`'s
/// own semantics, activates if already running) the application
/// identified by `bundle_id`. Used for §10 session restore --
/// `session_restore_plan.apps` entries carry `app_bundle_id` directly
/// (see `engine/tidepool_engine/sessions.py`'s `build_session_restore_plan`),
/// which is exactly this sensor's own target-identity field for `app`-kind
/// targets (see `AppIdentity` above), so no translation is needed between
/// what the engine stored and what this function takes.
///
/// Uses the modern, non-deprecated `openApplicationAtURL:configuration:
/// completionHandler:` rather than the older bundle-id-direct
/// `launchAppWithBundleIdentifier:...` (deprecated in current AppKit) --
/// resolving the bundle id to a URL first via
/// `URLForApplicationWithBundleIdentifier` is one extra step for code
/// that isn't on any hot path.
///
/// Fire-and-forget: passes no completion handler, so this returns as soon
/// as the launch request is sent, not once the app has actually finished
/// launching -- matches every other "request, don't wait" action in this
/// file (`request_graceful_quit` above behaves the same way).
#[allow(dead_code)] // no caller yet -- see the "Actions" section doc comment above
pub fn relaunch_app_by_bundle_id(bundle_id: &str) -> Result<(), String> {
    let workspace = NSWorkspace::sharedWorkspace();
    let url = workspace
        .URLForApplicationWithBundleIdentifier(&NSString::from_str(bundle_id))
        .ok_or_else(|| format!("no installed application found for bundle id {bundle_id}"))?;
    let configuration = NSWorkspaceOpenConfiguration::new();
    workspace.openApplicationAtURL_configuration_completionHandler(&url, &configuration, None);
    Ok(())
}

/// Absolute path to the current user's Dock preferences plist -- the
/// backing store for Dock icon order, read/written directly since there
/// is no public API for reordering Dock icons at all (this is the same
/// mechanism long-standing community tools like `dockutil` use, not a
/// private-framework workaround). `killall Dock` after writing makes the
/// running Dock process re-read this file immediately; without it, the
/// change would only take effect on next login. Restarting the Dock
/// process is a cosmetic, momentary flicker of the Dock itself (a system
/// process that always immediately relaunches) -- no user application is
/// touched by this.
fn dock_plist_path() -> Result<String, String> {
    let home = std::env::var("HOME").map_err(|_| "HOME environment variable not set".to_string())?;
    Ok(format!("{home}/Library/Preferences/com.apple.dock.plist"))
}

/// Reorders the Dock's pinned/running app icons so that every bundle id
/// in `desired_order` appears, in that relative order, using exactly the
/// index slots those same bundle ids already occupy in the Dock today.
/// Every other icon -- anything not named in `desired_order` -- keeps its
/// exact current slot untouched. This *is* the mechanical form of SPEC.md
/// §9.1's "manually-positioned items are Tier 0 and never auto-moved":
/// the engine's real `dock_order` (once it exists) is expected to simply
/// omit Tier 0 items from its list, and this function's job is only to
/// never touch anything it wasn't told about -- it has no Tier 0 concept
/// of its own, same "engine decides, client executes" split as
/// `request_graceful_quit`'s allowlist check happening inside this file
/// rather than the decision of who's *eligible* to quit.
///
/// Fully reversible (SPEC.md §9.1: "fully reversible, same decay-based
/// sort as tab groups") -- calling this again with the previous order
/// (or the inverse permutation) undoes it exactly, since it's a pure
/// reordering of existing icons, never an add or a remove.
///
/// Bundle ids in `desired_order` that aren't currently pinned in the Dock
/// are silently ignored (there's no slot for them to occupy); this is
/// deliberately permissive rather than an error, since the caller
/// (eventually the engine's `dock_order`) has no reliable way to know
/// exactly what's pinned on this machine right now.
#[allow(dead_code)] // no caller yet -- see the "Actions" section doc comment above
pub fn reorder_dock(desired_order: &[String]) -> Result<(), String> {
    let path = dock_plist_path()?;
    let mut root = plist::Value::from_file(&path).map_err(|e| format!("failed to read {path}: {e}"))?;

    let apps = root
        .as_dictionary_mut()
        .ok_or_else(|| "Dock plist root is not a dictionary".to_string())?
        .get_mut("persistent-apps")
        .and_then(|v| v.as_array_mut())
        .ok_or_else(|| "Dock plist has no persistent-apps array".to_string())?;

    let bundle_id_of = |entry: &plist::Value| -> Option<String> {
        entry.as_dictionary()?.get("tile-data")?.as_dictionary()?.get("bundle-identifier")?.as_string().map(String::from)
    };

    // The index slots (in current Dock order) that hold a bundle id we
    // were asked to reorder -- everything else is left exactly alone.
    let matching_slots: Vec<usize> =
        (0..apps.len()).filter(|&i| bundle_id_of(&apps[i]).is_some_and(|id| desired_order.contains(&id))).collect();

    // The actual entries at those slots, re-sorted to match
    // `desired_order`'s relative order (entries for a bundle id not
    // currently pinned are simply absent from `matching_slots`, per the
    // "silently ignored" behavior documented above).
    let mut reordered_entries: Vec<plist::Value> = matching_slots.iter().map(|&i| apps[i].clone()).collect();
    reordered_entries.sort_by_key(|entry| {
        let id = bundle_id_of(entry).unwrap_or_default();
        desired_order.iter().position(|d| *d == id).unwrap_or(usize::MAX)
    });

    for (&slot, entry) in matching_slots.iter().zip(reordered_entries.into_iter()) {
        apps[slot] = entry;
    }

    root.to_file_binary(&path).map_err(|e| format!("failed to write {path}: {e}"))?;

    // The Dock relaunches itself automatically and near-instantly; this
    // is the standard way every Dock-editing tool applies a change
    // without requiring the user to log out and back in.
    std::process::Command::new("killall")
        .arg("Dock")
        .status()
        .map_err(|e| format!("failed to restart Dock: {e}"))?;

    Ok(())
}
