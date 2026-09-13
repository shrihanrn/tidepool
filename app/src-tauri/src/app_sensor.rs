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

use windows::Win32::Foundation::{CloseHandle, ERROR_INSUFFICIENT_BUFFER, ERROR_SUCCESS, HWND, LPARAM};
use windows::Win32::Storage::Packaging::Appx::GetApplicationUserModelId;
use windows::Win32::System::SystemInformation::GetTickCount;
use windows::Win32::System::Threading::{
    OpenProcess, QueryFullProcessImageNameW, PROCESS_NAME_WIN32, PROCESS_QUERY_LIMITED_INFORMATION,
};
use windows::Win32::UI::Accessibility::{SetWinEventHook, UnhookWinEvent, HWINEVENTHOOK};
use windows::Win32::UI::Input::KeyboardAndMouse::{GetLastInputInfo, LASTINPUTINFO};
use windows::Win32::UI::WindowsAndMessaging::{
    DispatchMessageW, EnumChildWindows, GetForegroundWindow, GetMessageW, GetWindowTextW, GetWindowThreadProcessId,
    SetTimer, TranslateMessage, CHILDID_SELF, EVENT_OBJECT_NAMECHANGE, EVENT_SYSTEM_FOREGROUND, MSG, OBJID_WINDOW,
    WINEVENT_OUTOFCONTEXT,
};
use windows::core::{BOOL, PWSTR};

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

// Chrome-family processes whose window title reflects the active tab
// (see "Tab-like signal from title changes" below). Lowercase, matched
// against the process exe's file name only.
const BROWSER_EXE_NAMES: &[&str] = &["chrome.exe", "msedge.exe", "brave.exe", "vivaldi.exe"];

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
    // SPEC.md §4.1. For an ordinary Win32 app this is its absolute
    // executable path (stable per-install, unlike a bare process name,
    // which could collide across unrelated apps). For a packaged
    // UWP/MSIX app it's `"aumid:<AppUserModelId>"` instead -- see
    // `app_user_model_id`/`resolve_hosted_pid` below for why plain exe
    // paths don't work for this class of app.
    identity: String,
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

/// A window's current title text, or None if it has none (some windows
/// legitimately don't).
fn window_title(hwnd: HWND) -> Option<String> {
    unsafe {
        let mut title_buf = [0u16; 512];
        let title_len = GetWindowTextW(hwnd, &mut title_buf);
        if title_len > 0 {
            Some(String::from_utf16_lossy(&title_buf[..title_len as usize]))
        } else {
            None
        }
    }
}

/// Whether `exe_path` looks like one of the Chrome-family browsers whose
/// window title reflects the active tab (see "Tab-like signal from
/// title changes" below) -- matched on the exe's file name only, case
/// insensitive, since the rest of the path varies by install location.
fn is_browser_exe(exe_path: &str) -> bool {
    exe_path
        .rsplit(['\\', '/'])
        .next()
        .map(|file_name| BROWSER_EXE_NAMES.contains(&file_name.to_ascii_lowercase().as_str()))
        .unwrap_or(false)
}

/// Whether `exe_path` is the shared UWP host process (see
/// `resolve_hosted_pid` below) -- matched the same way `is_browser_exe`
/// matches browsers, on file name only.
fn is_frame_host_exe(exe_path: &str) -> bool {
    exe_path
        .rsplit(['\\', '/'])
        .next()
        .map(|file_name| file_name.eq_ignore_ascii_case("ApplicationFrameHost.exe"))
        .unwrap_or(false)
}

/// The absolute executable path for a running process, or None if it
/// can't be queried (e.g. a protected system process, or the process
/// exited between `GetWindowThreadProcessId` and here) -- skip that tick
/// rather than guessing at an identity.
fn process_exe_path(pid: u32) -> Option<String> {
    unsafe {
        let process = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, false, pid).ok()?;
        let mut path_buf = [0u16; 1024];
        let mut size = path_buf.len() as u32;
        let queried =
            QueryFullProcessImageNameW(process, PROCESS_NAME_WIN32, PWSTR(path_buf.as_mut_ptr()), &mut size);
        let _ = CloseHandle(process);
        queried.ok()?;
        Some(String::from_utf16_lossy(&path_buf[..size as usize]))
    }
}

/// The AppUserModelId Windows assigns a packaged (UWP/MSIX) process --
/// its own stable per-package identity, distinct from (and more durable
/// than) the process's exe path, which embeds a version number under
/// `WindowsApps` and so changes on every app update. None for an
/// ordinary Win32 process, which simply has no AUMID to query.
fn app_user_model_id(pid: u32) -> Option<String> {
    unsafe {
        let process = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, false, pid).ok()?;

        // First call with no buffer: a packaged process reports
        // ERROR_INSUFFICIENT_BUFFER and fills in the length actually
        // needed; an ordinary Win32 process reports some other error
        // (APPMODEL_ERROR_NO_APPLICATION, chiefly) since it has no AUMID
        // at all -- that's the real "not packaged" signal, not a buffer
        // issue to retry past.
        let mut len: u32 = 0;
        let probe = GetApplicationUserModelId(process, &mut len, None);
        if probe != ERROR_INSUFFICIENT_BUFFER || len == 0 {
            let _ = CloseHandle(process);
            return None;
        }

        let mut buf = vec![0u16; len as usize];
        let result = GetApplicationUserModelId(process, &mut len, Some(PWSTR(buf.as_mut_ptr())));
        let _ = CloseHandle(process);
        if result != ERROR_SUCCESS {
            return None;
        }
        let end = buf.iter().position(|&c| c == 0).unwrap_or(buf.len());
        Some(String::from_utf16_lossy(&buf[..end]))
    }
}

/// `EnumChildWindows` callback state for `resolve_hosted_pid`: the frame
/// host's own pid (to recognize and skip), and whatever different pid
/// we find among its children.
struct ChildProcessSearch {
    frame_pid: u32,
    found_pid: Option<u32>,
}

/// `EnumChildWindows` callback. Stops enumerating (returns `FALSE`) the
/// moment a child owned by a different process turns up -- that's the
/// real hosted app, and there's normally exactly one such child per
/// frame window.
unsafe extern "system" fn enum_child_proc(hwnd: HWND, lparam: LPARAM) -> BOOL {
    let search = &mut *(lparam.0 as *mut ChildProcessSearch);
    let mut pid: u32 = 0;
    GetWindowThreadProcessId(hwnd, Some(&mut pid as *mut u32));
    if pid != 0 && pid != search.frame_pid {
        search.found_pid = Some(pid);
        return BOOL(0);
    }
    BOOL(1)
}

/// Modern UWP apps (Calculator, Mail, some Settings pages) don't run as
/// their own top-level window -- Windows hosts them inside a shared
/// `ApplicationFrameHost.exe` wrapper process, so naively resolving the
/// foreground window's owning process gives the *same* identity
/// (`ApplicationFrameHost.exe`) for every hosted app, making them
/// indistinguishable from each other. The actual app's window is a
/// direct child of the frame window, owned by a different (the real)
/// process -- this finds that child's pid, so the caller can resolve
/// identity against the real app instead of the shared host.
fn resolve_hosted_pid(hwnd: HWND, frame_pid: u32) -> Option<u32> {
    let mut search = ChildProcessSearch { frame_pid, found_pid: None };
    unsafe {
        let _ = EnumChildWindows(Some(hwnd), Some(enum_child_proc), LPARAM(&mut search as *mut _ as isize));
    }
    search.found_pid
}

/// The process behind the OS-level foreground window right now, and its
/// window title. None if there's no foreground window or no process
/// identity could be resolved at all (e.g. a protected system process)
/// -- skip that tick rather than guessing.
///
/// Identity resolution order: if the foreground window belongs to the
/// UWP host process, first swap in the real hosted app's pid
/// (`resolve_hosted_pid`); then prefer that process's AppUserModelId
/// (`app_user_model_id`) over its exe path, since packaged apps are
/// exactly the case a plain exe path fails to distinguish.
fn foreground_app() -> Option<AppIdentity> {
    let hwnd: HWND = unsafe { GetForegroundWindow() };
    if hwnd.is_invalid() {
        return None;
    }

    let mut pid: u32 = 0;
    unsafe { GetWindowThreadProcessId(hwnd, Some(&mut pid as *mut u32)) };
    if pid == 0 {
        return None;
    }

    let effective_pid = process_exe_path(pid)
        .filter(|exe| is_frame_host_exe(exe))
        .and_then(|_| resolve_hosted_pid(hwnd, pid))
        .unwrap_or(pid);

    let identity = app_user_model_id(effective_pid)
        .map(|aumid| format!("aumid:{aumid}"))
        .or_else(|| process_exe_path(effective_pid))
        .or_else(|| process_exe_path(pid))?;

    let title = window_title(hwnd).unwrap_or_else(|| identity.clone());

    Some(AppIdentity { identity, title })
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

/// Tab-like signal from title changes: real per-tab tracking needs the
/// extension (URL, real target identity), which this machine can't run
/// (see the Sept 2026 discussion this was scoped from). But Chrome's
/// window title always reflects whichever tab is active, and the sensor
/// already watches title text (`AppIdentity.title`) -- so a title change
/// on the browser's own foreground window, while it stays foreground, is
/// treated as a switch the same way a real foreground-window change is:
/// flush the dwell time accumulated under the old title, start a fresh
/// period under the new one. `target_id` for `app` kind is keyed on
/// `app_bundle_id` alone (see bridge.py's `_resolve_target`), so this
/// never creates a distinct target per tab -- it's a finer slice of
/// dwell time *within* the one Chrome target, not real tab identity.
///
/// Known noise source, not yet mitigated: pages that rewrite their own
/// title on a timer (a live unread count, a countdown) fire this just as
/// often as a real tab switch, and each one resets `focus_started_at`.
/// `MIN_FOCUS_DURATION_MS` already drops any slice under the noise floor
/// with no event sent (same as a real alt-tab blip) -- but unlike a real
/// blip, a title that flaps faster than that threshold indefinitely
/// would never accumulate enough to log at all, silently losing that
/// dwell time rather than just rounding it away. Worth revisiting if
/// real data shows this happening.
fn handle_title_change(state: &mut SensorState, hwnd: HWND, idobject: i32, idchild: i32) {
    // EVENT_OBJECT_NAMECHANGE fires for lots of UI that isn't a window's
    // own title (menu items, list entries, etc.) -- OBJID_WINDOW +
    // CHILDID_SELF is what narrows it to "this window's title text
    // changed", the same filter MSAA consumers use for this purpose.
    if idobject != OBJID_WINDOW.0 || idchild as u32 != CHILDID_SELF {
        return;
    }
    let Some(current) = state.current_app.clone() else {
        return;
    };
    if !is_browser_exe(&current.identity) {
        return;
    }
    // Ignore title changes on windows that aren't actually in front right
    // now (e.g. a background browser window updating its own title).
    if unsafe { GetForegroundWindow() } != hwnd {
        return;
    }
    let Some(new_title) = window_title(hwnd) else {
        return;
    };
    if new_title == current.title {
        return;
    }
    let new_app = AppIdentity { identity: current.identity.clone(), title: new_title };
    flush_and_switch(state, Some(new_app), now_ms());
}

/// `SetWinEventHook` callback, registered for both `EVENT_SYSTEM_FOREGROUND`
/// and `EVENT_OBJECT_NAMECHANGE` (see `spawn()`). The former is called by
/// Windows the instant the foreground window changes -- this is what
/// gives durations real second/sub-second precision instead of being
/// rounded to a poll interval. The latter feeds `handle_title_change`
/// above.
unsafe extern "system" fn win_event_proc(
    _hwineventhook: HWINEVENTHOOK,
    event: u32,
    hwnd: HWND,
    idobject: i32,
    idchild: i32,
    _ideventthread: u32,
    _dwmseventtime: u32,
) {
    STATE.with(|state| {
        let mut state = state.borrow_mut();
        // While idle, foreground/title churn (e.g. another app raising
        // itself, or a background tab's title updating, with no user
        // input at all) is ignored -- idle-resume below is what re-syncs
        // to reality, so this doesn't attribute anything to a
        // nobody-was-attending gap.
        if state.idle {
            return;
        }

        if event == EVENT_OBJECT_NAMECHANGE {
            handle_title_change(&mut state, hwnd, idobject, idchild);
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

        // Feeds handle_title_change's tab-like signal (see there). Best
        // effort: if this fails to install, the sensor still runs fine
        // without it -- app-level focus tracking doesn't depend on it.
        let name_change_hook = unsafe {
            SetWinEventHook(
                EVENT_OBJECT_NAMECHANGE,
                EVENT_OBJECT_NAMECHANGE,
                None,
                Some(win_event_proc),
                0,
                0,
                WINEVENT_OUTOFCONTEXT,
            )
        };
        if name_change_hook.is_invalid() {
            eprintln!(
                "tidepool: app sensor failed to install the title-change hook; browser tab-switch signal disabled"
            );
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
        if !name_change_hook.is_invalid() {
            let _ = unsafe { UnhookWinEvent(name_change_hook) };
        }
    });
}
