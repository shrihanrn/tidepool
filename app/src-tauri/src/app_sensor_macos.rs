//! macOS application focus/idle observation (SPEC.md §9.1; CLAUDE.md
//! "Build order" step 2). Watches which application currently has
//! OS-level foreground focus and how long the user has gone without
//! keyboard/mouse input, and reports focus/idle events to the engine over
//! bridge 2 -- the same event shape and flush-on-switch pattern
//! `extension/background.js` and the Windows `app_sensor.rs` (see
//! CLAUDE.md's "The Windows app sensor") already use.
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

use std::io::{self, BufRead, BufReader, Write};
use std::net::TcpStream;
use std::ptr::NonNull;
use std::sync::mpsc;

use block2::RcBlock;
use objc2::rc::Retained;
use objc2_app_kit::{
    NSApplicationActivationPolicy, NSRunningApplication, NSWorkspace, NSWorkspaceDidActivateApplicationNotification,
};
use objc2_foundation::{NSNotification, NSOperationQueue};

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

/// Sends one event, (re)connecting to the engine first if needed. Per
/// migration doc §2.3/native_host.rs, "engine not running" is a real,
/// expected state -- drop the event rather than buffering it; the next
/// send will simply try again. Only ever called from the dedicated
/// background thread in `spawn()`, never from the main thread.
fn send_event(client: &mut Option<EngineClient>, kind: &str, app: &AppIdentity, ts: i64, duration_ms: Option<i64>) {
    if client.is_none() {
        *client = EngineClient::connect().ok();
    }
    let Some(c) = client.as_mut() else {
        return;
    };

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

    if let Err(e) = c.send(&event) {
        eprintln!("tidepool: app sensor failed to send {kind} event: {e}");
        *client = None; // force a fresh connection attempt next time
    }
}

/// What the two lightweight producers (the main-thread notification
/// handler and the idle-poll thread) hand off to the one worker thread
/// that owns all real state and engine I/O.
enum SensorMsg {
    ForegroundChanged { app: Option<AppIdentity>, ts: i64 },
    IdleTick { idle_ms: i64, ts: i64 },
}

/// All mutable sensor state, confined to the worker thread spawned in
/// `spawn()` -- the two message producers never touch this directly, only
/// send `SensorMsg`s to it, so no locking is needed here despite the
/// state being fed from two different threads.
struct SensorState {
    client: Option<EngineClient>,
    current_app: Option<AppIdentity>,
    focus_started_at: Option<i64>,
    idle: bool,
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
            send_event(&mut state.client, "focus", &old_app, started, Some(duration));
        }
    }
    state.current_app = new_app;
    state.focus_started_at = Some(now);
}

/// The worker thread's main loop: owns `SensorState` outright and applies
/// each incoming message exactly the way the Windows sensor's
/// `win_event_proc`/`timer_proc` apply theirs, just driven by channel
/// messages instead of being callbacks on a shared message-loop thread.
fn run_worker(rx: mpsc::Receiver<SensorMsg>, initial_app: Option<AppIdentity>) {
    let mut state = SensorState { client: None, current_app: initial_app, focus_started_at: Some(now_ms()), idle: false };

    for msg in rx {
        match msg {
            SensorMsg::ForegroundChanged { app, ts } => {
                // While idle, foreground churn (e.g. a launch notification
                // firing with no user input at all) is ignored --
                // idle-resume below is what re-syncs to reality, matching
                // the Windows sensor's identical guard in `win_event_proc`.
                if state.idle {
                    continue;
                }
                if app == state.current_app {
                    continue;
                }
                flush_and_switch(&mut state, app, ts);
            }
            SensorMsg::IdleTick { idle_ms, ts } => {
                let currently_idle = idle_ms >= IDLE_THRESHOLD_MS;

                if currently_idle && !state.idle {
                    // Just crossed into idle: close out whatever was being
                    // attended to, using the moment input actually
                    // stopped (not "now") as the boundary, so the logged
                    // dwell time excludes the idle gap itself -- same
                    // approach as the Windows sensor's `timer_proc`.
                    if let (Some(app), Some(started)) = (state.current_app.clone(), state.focus_started_at) {
                        let idle_since = ts - idle_ms;
                        let duration = idle_since - started;
                        if duration >= MIN_FOCUS_DURATION_MS {
                            send_event(&mut state.client, "focus", &app, started, Some(duration));
                        }
                        send_event(&mut state.client, "idle", &app, idle_since, None);
                    }
                    state.idle = true;
                    state.focus_started_at = None;
                } else if !currently_idle && state.idle {
                    // Coming back from idle: whatever's foreground now
                    // starts a fresh focus period. Foreground-change
                    // messages were ignored for the whole idle stretch
                    // above, so this is also the point `current_app` gets
                    // re-synced to reality.
                    state.idle = false;
                    flush_and_switch(&mut state, foreground_app(), ts);
                }
            }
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

    // Registered on the main queue so the notification handler runs on
    // the app's actual main thread (see the module doc comment for why
    // that's deliberately kept trivial -- read + timestamp + hand off,
    // nothing that can block). Never unregistered: this sensor is meant
    // to run for the app's whole lifetime, same as the Windows sensor
    // never calls `UnhookWinEvent` except on an exit path that in
    // practice never runs either.
    let center = NSWorkspace::sharedWorkspace().notificationCenter();
    let block = RcBlock::new(move |_notification: NonNull<NSNotification>| {
        // Re-queries the frontmost application fresh rather than reading
        // it out of the notification's userInfo -- exactly mirroring the
        // Windows sensor's `win_event_proc`, which also calls
        // `foreground_app()` fresh instead of trusting the callback's own
        // hwnd parameter.
        let app = foreground_app();
        let _ = tx.send(SensorMsg::ForegroundChanged { app, ts: now_ms() });
    });
    unsafe {
        center.addObserverForName_object_queue_usingBlock(
            Some(NSWorkspaceDidActivateApplicationNotification),
            None,
            Some(&NSOperationQueue::mainQueue()),
            &block,
        );
    }
    // AppKit's notification center retains the block internally for as
    // long as the observer stays registered (i.e. for the app's
    // lifetime), so it's safe to let this local `RcBlock` handle drop
    // here without deregistering anything.
}
