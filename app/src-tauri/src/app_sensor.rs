//! Windows application focus/idle observation (SPEC.md §9.1; CLAUDE.md
//! "Build order" step 2). Watches which application currently has
//! OS-level foreground focus and how long the user has gone without
//! keyboard/mouse input, and reports focus/idle events to the engine over
//! bridge 2 -- the same event shape and flush-on-switch pattern
//! `extension/background.js` already uses for browser tabs.
//!
//! Focus changes are detected via `SetWinEventHook`
//! (`EVENT_SYSTEM_FOREGROUND`), not by polling `GetForegroundWindow` on a
//! timer. Windows delivers this callback the instant the foreground
//! window actually changes, so a dwell duration is bounded only by real
//! event timestamps on both ends -- no up-to-N-second error from
//! guessing when a switch happened between two poll ticks (an earlier
//! version of this file polled every 2s, which is why early test data
//! showed suspiciously round 2.0s/4.0s durations: that was polling
//! granularity, not real dwell time). Idle detection has no equivalent
//! "event" to hook -- there's no OS notification for "nothing has
//! happened in N minutes" -- so that part is still a lightweight timer,
//! just on a much shorter interval than the old focus-polling loop,
//! decoupled from focus-change accuracy entirely.
//!
//! Per MIGRATION-python-engine.md §2.1, this code never opens SQLite
//! itself -- it only ever sends events over the bridge-2 TCP socket, same
//! rule `native_host.rs` already follows. `EngineClient` here is a
//! deliberate duplicate of the one in `native_host.rs` rather than a
//! shared module: that file is off limits to change for this task.
//!
//! Windows-only for now (SPEC.md's v1 scope covers macOS too, but that's
//! a separate sensor using a different OS API, not built here).

use std::cell::RefCell;
use std::io::{self, BufRead, BufReader, Write};
use std::net::TcpStream;

use windows::Win32::Foundation::{CloseHandle, HWND};
use windows::Win32::System::SystemInformation::GetTickCount;
use windows::Win32::System::Threading::{
    OpenProcess, QueryFullProcessImageNameW, PROCESS_NAME_WIN32, PROCESS_QUERY_LIMITED_INFORMATION,
};
use windows::Win32::UI::Accessibility::{SetWinEventHook, UnhookWinEvent, HWINEVENTHOOK};
use windows::Win32::UI::Input::KeyboardAndMouse::{GetLastInputInfo, LASTINPUTINFO};
use windows::Win32::UI::WindowsAndMessaging::{
    DispatchMessageW, GetForegroundWindow, GetMessageW, GetWindowTextW, GetWindowThreadProcessId, SetTimer,
    TranslateMessage, EVENT_SYSTEM_FOREGROUND, MSG, WINEVENT_OUTOFCONTEXT,
};
use windows::core::PWSTR;

// Must match tidepool_engine.bridge.HOST/PORT exactly -- same duplication
// native_host.rs already carries, for the same reason (no shared config
// source between the two binaries/languages).
const ENGINE_HOST: &str = "127.0.0.1";
const ENGINE_PORT: u16 = 47823;

// How often to check accumulated idle time. This no longer affects
// focus-switch timing precision at all (that's event-driven now) -- it
// only bounds how quickly an idle transition is noticed, so it can be
// much shorter than the old focus-polling interval was. Untuned starting
// point, same spirit as background.js's MIN_FOCUS_DURATION_MS.
const IDLE_POLL_INTERVAL_MS: u32 = 1000;

// Below this, a focus period is alt-tab noise rather than real attention
// -- mirrors extension/background.js's MIN_FOCUS_DURATION_MS for the
// same reason (SPEC.md §5.3 reinforcement shouldn't be inflated by
// blips).
const MIN_FOCUS_DURATION_MS: i64 = 750;

// How long with no keyboard/mouse input before the user counts as idle.
// Untuned starting point, not a measured threshold.
const IDLE_THRESHOLD_MS: u32 = 3 * 60 * 1000;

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
    /// request/response protocol (bridge.py), same as native_host.rs.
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
    // Windows has no real "bundle ID" the way macOS does -- the engine's
    // `app_bundle_id` field is really just a natural-key string per
    // SPEC.md §4.1, so the process's absolute executable path fills that
    // role here (stable per-install, unlike a bare process name which
    // could collide across unrelated apps).
    exe_path: String,
    title: String,
}

fn now_ms() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_millis() as i64)
        .unwrap_or(0)
}

/// Milliseconds since the last keyboard/mouse input, for this session.
/// Returns 0 on API failure rather than erroring the whole sensor loop
/// over a transient failure -- worst case that reads as "not idle".
fn idle_duration_ms() -> u32 {
    let mut info = LASTINPUTINFO { cbSize: std::mem::size_of::<LASTINPUTINFO>() as u32, dwTime: 0 };
    let ok = unsafe { GetLastInputInfo(&mut info) };
    if ok.as_bool() {
        // GetTickCount wraps every ~49.7 days; wrapping_sub is correct
        // regardless, since the actual elapsed gap we ever compute here
        // is minutes, never anywhere near the wrap period.
        let tick_count = unsafe { GetTickCount() };
        tick_count.wrapping_sub(info.dwTime)
    } else {
        0
    }
}

/// The process behind the OS-level foreground window right now, and its
/// window title. None if there's no foreground window or the process
/// couldn't be queried (e.g. a protected system process) -- skip that
/// tick rather than guessing at an identity.
fn foreground_app() -> Option<AppIdentity> {
    unsafe {
        let hwnd: HWND = GetForegroundWindow();
        if hwnd.is_invalid() {
            return None;
        }

        let mut pid: u32 = 0;
        GetWindowThreadProcessId(hwnd, Some(&mut pid as *mut u32));
        if pid == 0 {
            return None;
        }

        let process = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, false, pid).ok()?;
        let mut path_buf = [0u16; 1024];
        let mut size = path_buf.len() as u32;
        let queried =
            QueryFullProcessImageNameW(process, PROCESS_NAME_WIN32, PWSTR(path_buf.as_mut_ptr()), &mut size);
        let _ = CloseHandle(process);
        queried.ok()?;
        let exe_path = String::from_utf16_lossy(&path_buf[..size as usize]);

        let mut title_buf = [0u16; 512];
        let title_len = GetWindowTextW(hwnd, &mut title_buf);
        let title = if title_len > 0 {
            String::from_utf16_lossy(&title_buf[..title_len as usize])
        } else {
            exe_path.clone()
        };

        Some(AppIdentity { exe_path, title })
    }
}

/// Sends one event, (re)connecting to the engine first if needed. Per
/// migration doc §2.3/native_host.rs, "engine not running" is a real,
/// expected state (the app may have just started, or the engine hasn't
/// come up yet) -- drop the event rather than buffering it; the next
/// poll tick will simply try again.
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
            "app_bundle_id": app.exe_path,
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

/// All mutable sensor state, confined to the one thread that runs the
/// message loop below. The `SetWinEventHook`/`SetTimer` callbacks are
/// plain `extern "system" fn` pointers -- they can't capture a closure's
/// environment -- and Windows guarantees both are only ever invoked on
/// the thread that registered them (WINEVENT_OUTOFCONTEXT delivers via
/// that thread's message queue, same as the windowless timer), so a
/// thread-local `RefCell` is sufficient here: there is never a second
/// thread that could contend for it.
struct SensorState {
    client: Option<EngineClient>,
    current_app: Option<AppIdentity>,
    focus_started_at: Option<i64>,
    idle: bool,
}

thread_local! {
    static STATE: RefCell<SensorState> = RefCell::new(SensorState {
        client: None,
        current_app: None,
        focus_started_at: None,
        idle: false,
    });
}

/// Flushes the previous app's dwell time (if it clears the noise floor)
/// and starts tracking whatever is newly in front. Shared by the real
/// foreground-change hook and by idle-resume, which also needs to
/// (re)start a focus period against whatever's actually foreground once
/// input comes back.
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

/// `SetWinEventHook` callback for `EVENT_SYSTEM_FOREGROUND`. Called by
/// Windows the instant the foreground window changes -- this is what
/// gives durations real second/sub-second precision instead of being
/// rounded to a poll interval.
unsafe extern "system" fn win_event_proc(
    _hwineventhook: HWINEVENTHOOK,
    _event: u32,
    _hwnd: HWND,
    _idobject: i32,
    _idchild: i32,
    _ideventthread: u32,
    _dwmseventtime: u32,
) {
    STATE.with(|state| {
        let mut state = state.borrow_mut();
        // While idle, foreground churn (e.g. another app raising itself
        // with no user input at all) is ignored -- idle-resume below is
        // what re-syncs to reality, so this doesn't attribute anything
        // to a nobody-was-attending gap.
        if state.idle {
            return;
        }
        let now = now_ms();
        let new_app = foreground_app();
        if new_app == state.current_app {
            return;
        }
        flush_and_switch(&mut state, new_app, now);
    });
}

/// Windowless-timer callback (see `spawn()`), fired every
/// `IDLE_POLL_INTERVAL_MS` purely to check accumulated idle time --
/// there's no OS event to hook for "no input for N minutes" the way
/// there is for a foreground change.
unsafe extern "system" fn timer_proc(_hwnd: HWND, _msg: u32, _id_event: usize, _dwtime: u32) {
    STATE.with(|state| {
        let mut state = state.borrow_mut();
        let now = now_ms();
        let idle_ms = idle_duration_ms();
        let currently_idle = idle_ms >= IDLE_THRESHOLD_MS;

        if currently_idle && !state.idle {
            // Just crossed into idle: close out whatever was being
            // attended to, using the moment input actually stopped (not
            // "now") as the boundary, so the logged dwell time excludes
            // the idle gap itself.
            if let (Some(app), Some(started)) = (state.current_app.clone(), state.focus_started_at) {
                let idle_since = now - idle_ms as i64;
                let duration = idle_since - started;
                if duration >= MIN_FOCUS_DURATION_MS {
                    send_event(&mut state.client, "focus", &app, started, Some(duration));
                }
                send_event(&mut state.client, "idle", &app, idle_since, None);
            }
            state.idle = true;
            state.focus_started_at = None;
        } else if !currently_idle && state.idle {
            // Coming back from idle: whatever's foreground now starts a
            // fresh focus period. Foreground-change events were ignored
            // for the whole idle stretch (see win_event_proc), so this is
            // also the point where current_app is re-synced to reality.
            state.idle = false;
            let now_foreground = foreground_app();
            flush_and_switch(&mut state, now_foreground, now);
        }
    });
}

/// Spawns the focus/idle sensor as a background thread running its own
/// Win32 message loop. Fire-and-forget, same pattern as `spawn_engine()`
/// in lib.rs -- if the engine isn't up yet, `send_event` just drops
/// events and the next one retries the connection, rather than taking
/// the app down.
pub fn spawn() {
    std::thread::spawn(|| {
        // Prime state with whatever's foreground right now, so the first
        // real switch has a valid `started_at` to measure from.
        STATE.with(|state| {
            let mut state = state.borrow_mut();
            state.current_app = foreground_app();
            state.focus_started_at = Some(now_ms());
        });

        let hook = unsafe {
            SetWinEventHook(
                EVENT_SYSTEM_FOREGROUND,
                EVENT_SYSTEM_FOREGROUND,
                None,
                Some(win_event_proc),
                0,
                0,
                WINEVENT_OUTOFCONTEXT,
            )
        };
        if hook.is_invalid() {
            eprintln!("tidepool: app sensor failed to install the foreground-change hook, sensor not running");
            return;
        }

        // A NULL-hwnd timer with a TimerProc: WM_TIMER still lands on
        // this thread's message queue with no window attached, and
        // DispatchMessage calls the TimerProc directly for it instead of
        // routing through a window procedure that doesn't exist here.
        unsafe {
            SetTimer(None, 1, IDLE_POLL_INTERVAL_MS, Some(timer_proc));
        }

        let mut msg = MSG::default();
        unsafe {
            while GetMessageW(&mut msg, None, 0, 0).as_bool() {
                let _ = TranslateMessage(&msg);
                DispatchMessageW(&msg);
            }
        }

        let _ = unsafe { UnhookWinEvent(hook) };
    });
}
