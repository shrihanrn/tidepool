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
use std::collections::HashMap;
use std::io::{self, BufRead, BufReader, Write};
use std::net::TcpStream;

use windows::Win32::Foundation::{
    CloseHandle, FILETIME, ERROR_INSUFFICIENT_BUFFER, ERROR_SUCCESS, HANDLE, HWND, LPARAM, LRESULT, WPARAM,
};
use windows::Win32::Storage::Packaging::Appx::GetApplicationUserModelId;
use windows::Win32::System::Com::{
    CoCreateInstance, CoInitializeEx, CLSCTX_INPROC_SERVER, CLSCTX_LOCAL_SERVER, COINIT_APARTMENTTHREADED,
};
use windows::Win32::System::LibraryLoader::GetModuleHandleW;
use windows::Win32::System::Power::RegisterSuspendResumeNotification;
use windows::Win32::System::ProcessStatus::{GetProcessMemoryInfo, PROCESS_MEMORY_COUNTERS};
use windows::Win32::System::RemoteDesktop::{WTSRegisterSessionNotification, NOTIFY_FOR_THIS_SESSION};
use windows::Win32::System::SystemInformation::{GetSystemInfo, GetTickCount, SYSTEM_INFO};
use windows::Win32::System::Threading::{
    GetProcessTimes, OpenProcess, QueryFullProcessImageNameW, PROCESS_NAME_WIN32, PROCESS_QUERY_LIMITED_INFORMATION,
    PROCESS_VM_READ,
};
use windows::Win32::System::Variant::VARIANT;
use windows::Win32::UI::Accessibility::{
    CUIAutomation, IUIAutomation, IUIAutomationElement, SetWinEventHook, TreeScope_Descendants, UnhookWinEvent,
    HWINEVENTHOOK, UIA_ButtonControlTypeId, UIA_ControlTypePropertyId,
};
use windows::Win32::UI::Input::KeyboardAndMouse::{
    GetLastInputInfo, SendInput, INPUT, INPUT_0, INPUT_MOUSE, LASTINPUTINFO, MOUSEEVENTF_ABSOLUTE,
    MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP, MOUSEEVENTF_MOVE, MOUSEINPUT,
};
use windows::Win32::UI::WindowsAndMessaging::{
    CreateWindowExW, DefWindowProcW, DispatchMessageW, EnumChildWindows, EnumWindows, FindWindowW,
    GetForegroundWindow, GetMessageW, GetSystemMetrics, GetWindow, GetWindowTextW, GetWindowThreadProcessId,
    IsWindowVisible, PostMessageW, RegisterClassW, SetTimer, TranslateMessage, CHILDID_SELF,
    DEVICE_NOTIFY_WINDOW_HANDLE, EVENT_OBJECT_NAMECHANGE, EVENT_SYSTEM_FOREGROUND, GW_OWNER, HWND_MESSAGE, MSG,
    OBJID_WINDOW, PBT_APMRESUMEAUTOMATIC, PBT_APMRESUMESUSPEND, PBT_APMSUSPEND, SM_CXSCREEN, SM_CYSCREEN,
    WINDOW_EX_STYLE, WINDOW_STYLE, WM_CLOSE, WM_POWERBROADCAST, WM_WTSSESSION_CHANGE, WNDCLASSW, WTS_SESSION_LOCK,
    WTS_SESSION_UNLOCK, WINEVENT_OUTOFCONTEXT,
};
use windows::Win32::UI::Shell::{ApplicationActivationManager, IApplicationActivationManager, AO_NONE};
use windows::core::{BOOL, HSTRING, PCWSTR, PWSTR};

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

// How long to keep retrying for a UWP app's real hosted window to appear
// under the frame host before giving up (see `resolve_hosted_pid`).
// Raised from an initial 10x30ms (300ms) guess after live testing showed
// that wasn't nearly enough for a genuinely cold-launched app (package
// activation, first JIT, etc.) -- a real Calculator cold start was still
// unresolved past 300ms. There is no OS signal to wait on instead (no
// further foreground event arrives once the child appears if the
// top-level frame hwnd never changed), so this only has "poll for
// longer" as a lever. 2s is a generous starting budget given this path
// only blocks the calling thread on a rare cold-launch, not on every
// foreground change -- tune down if real usage shows it's overkill, up
// if a slower machine still misses it.
const HOSTED_CHILD_RETRY_ATTEMPTS: u32 = 40;
const HOSTED_CHILD_RETRY_INTERVAL_MS: u64 = 50;

// A title change sooner than this after the last *accepted* one is
// treated as noise (a page rewriting its own title on a timer -- a live
// unread count, a countdown) rather than a real tab switch, and is
// ignored outright instead of resetting `focus_started_at` (see
// `handle_title_change`). Same value as `MIN_FOCUS_DURATION_MS` by
// default -- both are "how short is too short to matter" -- kept as a
// separate constant since they're conceptually independent (one gates
// whether a switch is even registered, the other whether a registered
// switch's flushed slice is worth sending) and may want to diverge once
// there's real data to tune against.
const MIN_TITLE_CHANGE_INTERVAL_MS: i64 = MIN_FOCUS_DURATION_MS;

// How often to sample memory/CPU for the currently-focused app (SPEC.md
// §8.1). The engine tolerates samples up to 15 minutes old
// (resource_cost.py's SAMPLE_STALENESS_MS) before treating a target as
// having no current data, so this has generous slack -- 3 minutes is a
// starting guess that keeps data reasonably fresh without sampling (and
// opening a process handle) constantly. Verified live at a temporarily
// shortened 20s interval (see CLAUDE.md), then restored to this value.
const RESOURCE_SAMPLE_INTERVAL_MS: u32 = 3 * 60 * 1000;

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

#[derive(Clone)]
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
    // The real, currently-live process to query for resource sampling
    // (SPEC.md §8.1) -- for a UWP app this is the resolved hosted app's
    // pid (`resolve_hosted_pid`), never the shared frame host's, since
    // that's the process whose memory/CPU actually means something.
    pid: u32,
}

// Deliberately excludes `pid` -- this is used to decide "is the
// foreground app actually different" for flush-on-switch purposes, and
// `pid` is an implementation detail for resource sampling, not part of
// what makes an app a different app. A pid change alone (same identity,
// same title) shouldn't register as a switch.
impl PartialEq for AppIdentity {
    fn eq(&self, other: &Self) -> bool {
        self.identity == other.identity && self.title == other.title
    }
}
impl Eq for AppIdentity {}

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

/// A process's current working-set size in bytes (SPEC.md §8.1's
/// `memory_bytes`) -- `WorkingSetSize` rather than a page-file/commit
/// figure, matching what Task Manager shows as an app's "Memory" usage.
/// None if the process can't be opened (e.g. it exited, or it's a
/// protected process this user account can't read) -- resource sampling
/// just omits the field rather than guessing.
fn process_memory_bytes(pid: u32) -> Option<u64> {
    unsafe {
        let process = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_VM_READ, false, pid).ok()?;
        let mut counters = PROCESS_MEMORY_COUNTERS { cb: std::mem::size_of::<PROCESS_MEMORY_COUNTERS>() as u32, ..Default::default() };
        let ok = GetProcessMemoryInfo(process, &mut counters, counters.cb);
        let _ = CloseHandle(process);
        ok.ok()?;
        Some(counters.WorkingSetSize as u64)
    }
}

/// A process's cumulative kernel + user CPU time, each in 100-nanosecond
/// units (`GetProcessTimes`'s native unit -- matches `FILETIME`). This is
/// time accumulated since the process started, not a rate; computing an
/// actual CPU% needs two readings and the wall-clock gap between them,
/// done by `resource_sample_timer_proc` via `state.prev_cpu_sample`. None
/// if the process can't be opened, same reasoning as
/// `process_memory_bytes`.
fn process_cpu_time_100ns(pid: u32) -> Option<(u64, u64)> {
    unsafe {
        let process = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, false, pid).ok()?;
        let mut creation = FILETIME::default();
        let mut exit = FILETIME::default();
        let mut kernel = FILETIME::default();
        let mut user = FILETIME::default();
        let ok = GetProcessTimes(process, &mut creation, &mut exit, &mut kernel, &mut user);
        let _ = CloseHandle(process);
        ok.ok()?;
        let to_u64 = |ft: FILETIME| ((ft.dwHighDateTime as u64) << 32) | ft.dwLowDateTime as u64;
        Some((to_u64(kernel), to_u64(user)))
    }
}

/// The number of logical processors on this machine, for normalizing a
/// CPU-time delta into a 0-100 percentage of *total* system capacity
/// (matching modern Task Manager's convention) rather than 0-100 per
/// core. Queried fresh each time rather than cached -- `GetSystemInfo`
/// is cheap, and processor count changing at runtime (hot-plug CPUs) is
/// not a case worth optimizing for over correctness.
fn processor_count() -> u32 {
    unsafe {
        let mut info = SYSTEM_INFO::default();
        GetSystemInfo(&mut info);
        info.dwNumberOfProcessors.max(1)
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
///
/// Retries for up to `HOSTED_CHILD_RETRY_ATTEMPTS` x
/// `HOSTED_CHILD_RETRY_INTERVAL_MS` before giving up: right after a UWP
/// app launches, the frame host can receive foreground focus a moment
/// before its real child window actually exists, and without this a
/// one-shot check would misattribute that whole session to the shared
/// frame-host identity instead of just its opening sliver (previously
/// observed live: a ~20s Calculator session logged entirely under
/// `ApplicationFrameHost.exe` because the child never showed up in a
/// single `EnumChildWindows` pass). This blocks the calling thread
/// briefly (worst case ~`HOSTED_CHILD_RETRY_ATTEMPTS *
/// HOSTED_CHILD_RETRY_INTERVAL_MS`), but only on this rare cold-launch
/// path, not on every foreground change.
fn resolve_hosted_pid(hwnd: HWND, frame_pid: u32) -> Option<u32> {
    for attempt in 0..HOSTED_CHILD_RETRY_ATTEMPTS {
        let mut search = ChildProcessSearch { frame_pid, found_pid: None };
        unsafe {
            let _ = EnumChildWindows(Some(hwnd), Some(enum_child_proc), LPARAM(&mut search as *mut _ as isize));
        }
        if search.found_pid.is_some() {
            return search.found_pid;
        }
        if attempt + 1 < HOSTED_CHILD_RETRY_ATTEMPTS {
            std::thread::sleep(std::time::Duration::from_millis(HOSTED_CHILD_RETRY_INTERVAL_MS));
        }
    }
    None
}

/// The same identity a real focus event for this window would be
/// reported under -- factored out of `foreground_app` (which calls this
/// with `GetForegroundWindow()`'s hwnd) so `request_graceful_quit` can
/// resolve identity for an arbitrary top-level window found via
/// `EnumWindows`, not just whatever's currently focused. Returns the
/// effective pid alongside the identity string, since a UWP window's
/// effective pid (the real hosted app, not the frame host) is also what
/// a caller needs to act on that specific process.
///
/// Identity resolution order: if the window belongs to the UWP host
/// process, first swap in the real hosted app's pid
/// (`resolve_hosted_pid`); then prefer that process's AppUserModelId
/// (`app_user_model_id`) over its exe path, since packaged apps are
/// exactly the case a plain exe path fails to distinguish.
fn identity_for_hwnd(hwnd: HWND) -> Option<(String, u32)> {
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

    Some((identity, effective_pid))
}

/// The process behind the OS-level foreground window right now, and its
/// window title. None if there's no foreground window or no process
/// identity could be resolved at all (e.g. a protected system process)
/// -- skip that tick rather than guessing.
fn foreground_app() -> Option<AppIdentity> {
    let hwnd: HWND = unsafe { GetForegroundWindow() };
    if hwnd.is_invalid() {
        return None;
    }

    let (identity, effective_pid) = identity_for_hwnd(hwnd)?;
    let title = window_title(hwnd).unwrap_or_else(|| identity.clone());

    Some(AppIdentity { identity, title, pid: effective_pid })
}

/// Sends one event, (re)connecting to the engine first if needed. Per
/// migration doc §2.3/native_host.rs, "engine not running" is a real,
/// expected state (the app may have just started, or the engine hasn't
/// come up yet) -- drop the event rather than buffering it; the next
/// poll tick will simply try again.
///
/// Also learns `app`'s engine-side `target_id` from the ack, into
/// `state.target_ids` -- every ack (for `focus` and `idle` alike) always
/// resolves one, since this always sends a full `target` descriptor
/// rather than a bare `target_id` (`bridge.py`'s `_resolve_target` is
/// idempotent, so re-resolving on every event costs nothing but a
/// redundant upsert). Resource sampling (SPEC.md §8.1) needs this map,
/// since a `resource_sample` message references a target by id alone.
fn send_event(state: &mut SensorState, kind: &str, app: &AppIdentity, ts: i64, duration_ms: Option<i64>) {
    if state.client.is_none() {
        state.client = EngineClient::connect().ok();
    }
    let Some(c) = state.client.as_mut() else {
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

    match c.send(&event) {
        Ok(response) => {
            if let Some(target_id) = response.get("target_id").and_then(serde_json::Value::as_str) {
                state.target_ids.insert(app.identity.clone(), target_id.to_string());
            }
        }
        Err(e) => {
            eprintln!("tidepool: app sensor failed to send {kind} event: {e}");
            state.client = None; // force a fresh connection attempt next time
        }
    }
}

/// Sends one `resource_sample` message (SPEC.md §8.1) -- same
/// (re)connect-on-demand handling as `send_event`, but no target-id
/// learning to do here: this is only ever called with a `target_id`
/// already in hand (`resource_sample_timer_proc` looks it up in
/// `state.target_ids` before calling this at all).
fn send_resource_sample(state: &mut SensorState, target_id: &str, ts: i64, memory_bytes: Option<u64>, cpu_percent: Option<f64>) {
    if state.client.is_none() {
        state.client = EngineClient::connect().ok();
    }
    let Some(c) = state.client.as_mut() else {
        return;
    };

    let mut sample = serde_json::json!({
        "type": "resource_sample",
        "target_id": target_id,
        "ts": ts,
    });
    if let Some(m) = memory_bytes {
        sample["memory_bytes"] = serde_json::json!(m);
    }
    if let Some(c) = cpu_percent {
        sample["cpu_percent"] = serde_json::json!(c);
    }

    if let Err(e) = c.send(&sample) {
        eprintln!("tidepool: app sensor failed to send resource_sample: {e}");
        state.client = None;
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
    // Set by a real suspend/lock notification (see `enter_locked_or_suspended`),
    // distinct from plain no-input `idle` so the periodic no-input idle
    // check in `timer_proc` can't mistake "screen is locked but idle_ms
    // happens to be low" for "user is back" -- only the matching
    // resume/unlock notification clears this.
    locked_or_suspended: bool,
    // When the last *accepted* title-triggered switch happened (see
    // `handle_title_change`/`MIN_TITLE_CHANGE_INTERVAL_MS`). None means
    // no title-triggered switch has happened yet this session.
    last_title_change_at: Option<i64>,
    // The engine's own id for each app identity this sensor has ever
    // reported, learned from the `target_id` every event ack carries
    // (see `send_event`) -- the same idea as `background.js`'s
    // `tabTargetIds` map for tabs. Resource samples (SPEC.md §8.1) need
    // this, since a `resource_sample` message references a target by id
    // alone, not a full target descriptor.
    target_ids: HashMap<String, String>,
    // The kernel/user CPU time (100ns units, from `GetProcessTimes`) and
    // wall-clock time of the *previous* resource-sampling tick for a
    // given pid, so `resource_sample_timer_proc` can compute a CPU%
    // delta -- a single point-in-time `GetProcessTimes` reading is only
    // cumulative time since process start, not a rate.
    prev_cpu_sample: HashMap<u32, (u64, u64, i64)>,
}

thread_local! {
    static STATE: RefCell<SensorState> = RefCell::new(SensorState {
        client: None,
        current_app: None,
        focus_started_at: None,
        idle: false,
        locked_or_suspended: false,
        last_title_change_at: None,
        target_ids: HashMap::new(),
        prev_cpu_sample: HashMap::new(),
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
            send_event(state, "focus", &old_app, started, Some(duration));
        }
    }
    state.current_app = new_app;
    state.focus_started_at = Some(now);
}

/// Flushes the current app's dwell time up to `boundary_ts` (if it
/// clears the noise floor) and transitions into the "not attributing
/// focus" state. Shared by two callers with different ideas of when the
/// boundary actually was: the no-input idle timer (`timer_proc`), which
/// backdates it to the moment input actually stopped, and
/// `enter_locked_or_suspended`, where the notification itself arrives
/// exactly when the boundary happened -- no backdating needed.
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
/// period against whatever's actually foreground right now. Shared by
/// the no-input idle timer's resume branch and by
/// `exit_locked_or_suspended`.
fn resume_from_idle(state: &mut SensorState, now: i64) {
    state.idle = false;
    let now_foreground = foreground_app();
    flush_and_switch(state, now_foreground, now);
}

/// System suspend or session lock: closes out whatever was being
/// attended to right now -- unlike the no-input idle timer, the
/// notification tells us exactly when this happened, no need to infer
/// it after the fact -- and suppresses foreground/title churn (via the
/// existing `state.idle` check in `win_event_proc`) until the matching
/// resume/unlock arrives. Also sets `locked_or_suspended`, since a plain
/// `idle` flag alone would leave `timer_proc`'s own no-input check free
/// to "resume" us the moment idle_ms happens to dip below threshold --
/// which can happen while still genuinely locked/asleep.
fn enter_locked_or_suspended(state: &mut SensorState, now: i64) {
    flush_to_idle(state, now);
    state.locked_or_suspended = true;
}

/// System resume or session unlock. Guarded on `locked_or_suspended`
/// actually being set, so a stray resume/unlock notification with no
/// matching suspend/lock (or one that arrives after the no-input idle
/// timer already independently handled the same gap) doesn't spuriously
/// reset `focus_started_at`.
fn exit_locked_or_suspended(state: &mut SensorState, now: i64) {
    if !state.locked_or_suspended {
        return;
    }
    state.locked_or_suspended = false;
    resume_from_idle(state, now);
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
/// Debounced against pages that rewrite their own title on a timer (a
/// live unread count, a countdown), which would otherwise fire this just
/// as often as a real tab switch: a title change sooner than
/// `MIN_TITLE_CHANGE_INTERVAL_MS` after the last *accepted* one is
/// ignored outright rather than resetting `focus_started_at`. Without
/// this, a title that flaps faster than that threshold indefinitely
/// would never accumulate enough dwell time to clear
/// `MIN_FOCUS_DURATION_MS` and log at all -- each reset restarts the
/// clock before it gets there, silently losing that time rather than
/// just rounding it away. With the debounce, the real elapsed time still
/// gets captured, just chunked into slices at least
/// `MIN_TITLE_CHANGE_INTERVAL_MS` long instead of matching every
/// micro-change in the title -- a coarser title label during a flapping
/// stretch, not lost time.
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

    let now = now_ms();
    if let Some(last_change) = state.last_title_change_at {
        if now - last_change < MIN_TITLE_CHANGE_INTERVAL_MS {
            return;
        }
    }
    state.last_title_change_at = Some(now);

    let new_app = AppIdentity { identity: current.identity.clone(), title: new_title, pid: current.pid };
    flush_and_switch(state, Some(new_app), now);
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
        if state.locked_or_suspended {
            // The system is asleep or the session is locked -- GetLastInputInfo
            // is meaningless in that state (no real input is possible),
            // and only the matching resume/unlock notification
            // (`exit_locked_or_suspended`) is allowed to clear this.
            return;
        }

        let now = now_ms();
        let idle_ms = idle_duration_ms();
        let currently_idle = idle_ms >= IDLE_THRESHOLD_MS;

        if currently_idle && !state.idle {
            // Just crossed into idle: back-date the boundary to the
            // moment input actually stopped (not "now"), so the logged
            // dwell time excludes the idle gap itself.
            let idle_since = now - idle_ms as i64;
            flush_to_idle(&mut state, idle_since);
        } else if !currently_idle && state.idle {
            // Coming back from idle: foreground-change events were
            // ignored for the whole idle stretch (see win_event_proc),
            // so this is also the point where current_app is re-synced
            // to reality.
            resume_from_idle(&mut state, now);
        }
    });
}

/// Windowless-timer callback, fired every `RESOURCE_SAMPLE_INTERVAL_MS`
/// (see `spawn()`) to sample memory/CPU for the currently-focused app
/// (SPEC.md §8.1). Deliberately scoped to just the current focus, not
/// every app this sensor has ever seen: sampling needs a live pid, and
/// the only pid this sensor ever has on hand is whatever's currently (or
/// was most recently) in the foreground -- there's no need to (and this
/// deliberately does not) enumerate every process on the system.
unsafe extern "system" fn resource_sample_timer_proc(_hwnd: HWND, _msg: u32, _id_event: usize, _dwtime: u32) {
    STATE.with(|state| {
        let mut state = state.borrow_mut();

        // Nothing meaningful to sample while nobody's actually attending
        // to anything (idle, locked, or asleep) -- same guard win_event_proc
        // uses for churn, applied here for the same reason.
        if state.idle {
            return;
        }
        let Some(app) = state.current_app.clone() else {
            return;
        };
        // Can't reference a target by id without having learned one --
        // this fills in on the very next real focus event's ack if it's
        // still missing (e.g. the engine wasn't reachable yet when this
        // app was first focused).
        let Some(target_id) = state.target_ids.get(&app.identity).cloned() else {
            return;
        };

        let memory_bytes = process_memory_bytes(app.pid);

        let now = now_ms();
        let cpu_percent = process_cpu_time_100ns(app.pid).and_then(|(kernel, user)| {
            let prev = state.prev_cpu_sample.insert(app.pid, (kernel, user, now));
            let (prev_kernel, prev_user, prev_ts) = prev?;
            let wall_delta_ms = now - prev_ts;
            if wall_delta_ms <= 0 {
                return None;
            }
            // GetProcessTimes is 100ns units; wall_delta_ms -> the same
            // units is *10_000. Dividing by processor_count() normalizes
            // to "% of total system capacity" (0-100 max), matching
            // modern Task Manager rather than the older "0-100 per core"
            // convention.
            let cpu_delta_100ns = (kernel.saturating_sub(prev_kernel) + user.saturating_sub(prev_user)) as f64;
            let wall_delta_100ns = wall_delta_ms as f64 * 10_000.0;
            Some(100.0 * cpu_delta_100ns / wall_delta_100ns / processor_count() as f64)
        });

        if memory_bytes.is_none() && cpu_percent.is_none() {
            return; // resource_sample needs at least one of the two fields
        }
        send_resource_sample(&mut state, &target_id, now, memory_bytes, cpu_percent);
    });
}

/// A hidden, message-only window (`HWND_MESSAGE` parent, never shown) --
/// its sole purpose is to receive `WM_POWERBROADCAST` (system
/// suspend/resume) and `WM_WTSSESSION_CHANGE` (session lock/unlock).
/// Both are only ever delivered to a real window's message queue, unlike
/// every other signal in this file, which rides `SetWinEventHook`
/// (no window needed) or a windowless `SetTimer`. Runs on the same
/// thread as `spawn()`'s message loop, which already dispatches to it
/// via the standard `DispatchMessageW` -> window-procedure path -- no
/// separate pump needed.
fn create_notification_window() -> Option<HWND> {
    unsafe {
        let hinstance = GetModuleHandleW(None).ok()?;
        let mut class_name: Vec<u16> = "TidepoolSensorNotificationWindow\0".encode_utf16().collect();
        let class_name_ptr = PCWSTR(class_name.as_mut_ptr());

        let class = WNDCLASSW {
            lpfnWndProc: Some(notification_wndproc),
            hInstance: hinstance.into(),
            lpszClassName: class_name_ptr,
            ..Default::default()
        };
        if RegisterClassW(&class) == 0 {
            return None;
        }

        let hwnd = CreateWindowExW(
            WINDOW_EX_STYLE(0),
            class_name_ptr,
            PCWSTR::null(),
            WINDOW_STYLE(0),
            0,
            0,
            0,
            0,
            Some(HWND_MESSAGE),
            None,
            Some(hinstance.into()),
            None,
        )
        .ok()?;

        // Best effort past this point: if either registration fails, the
        // window still exists and harmlessly receives nothing useful --
        // worse than working, but never worse than not having this fix
        // at all (falls back to the old no-input-only idle detection).
        let _ = RegisterSuspendResumeNotification(HANDLE(hwnd.0), DEVICE_NOTIFY_WINDOW_HANDLE);
        let _ = WTSRegisterSessionNotification(hwnd, NOTIFY_FOR_THIS_SESSION);

        Some(hwnd)
    }
}

/// Window procedure for `create_notification_window`'s hidden window.
/// Handles exactly the two messages it exists for and defers everything
/// else to `DefWindowProcW`.
unsafe extern "system" fn notification_wndproc(hwnd: HWND, msg: u32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    match msg {
        WM_POWERBROADCAST => {
            match wparam.0 as u32 {
                PBT_APMSUSPEND => STATE.with(|state| enter_locked_or_suspended(&mut state.borrow_mut(), now_ms())),
                // Both resume variants are treated the same: if
                // PBT_APMRESUMEAUTOMATIC fires before the user is really
                // present (e.g. a scheduled wake), the no-input idle
                // timer will simply re-flush it back to idle moments
                // later -- a small, harmless imprecision rather than a
                // reason to special-case it.
                PBT_APMRESUMESUSPEND | PBT_APMRESUMEAUTOMATIC => {
                    STATE.with(|state| exit_locked_or_suspended(&mut state.borrow_mut(), now_ms()))
                }
                _ => {}
            }
            // Standard acknowledgement for WM_POWERBROADCAST: TRUE grants
            // permission for the suspend to proceed. We never veto it.
            LRESULT(1)
        }
        WM_WTSSESSION_CHANGE => {
            match wparam.0 as u32 {
                WTS_SESSION_LOCK => STATE.with(|state| enter_locked_or_suspended(&mut state.borrow_mut(), now_ms())),
                WTS_SESSION_UNLOCK => STATE.with(|state| exit_locked_or_suspended(&mut state.borrow_mut(), now_ms())),
                _ => {}
            }
            LRESULT(0)
        }
        _ => DefWindowProcW(hwnd, msg, wparam, lparam),
    }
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

        // Feeds enter_locked_or_suspended/exit_locked_or_suspended (see
        // there). Best effort, same as name_change_hook above: without
        // it, sleep/lock transitions just fall back to being inferred
        // (slowly, and sometimes wrongly) from the no-input idle timer
        // alone, same as before this existed.
        if create_notification_window().is_none() {
            eprintln!(
                "tidepool: app sensor failed to create its notification window; \
                 sleep/lock transitions won't be detected directly"
            );
        }

        // A NULL-hwnd timer with a TimerProc: WM_TIMER still lands on
        // this thread's message queue with no window attached, and
        // DispatchMessage calls the TimerProc directly for it instead of
        // routing through a window procedure that doesn't exist here.
        unsafe {
            SetTimer(None, 1, IDLE_POLL_INTERVAL_MS, Some(timer_proc));
        }

        // A second, separate windowless timer (distinct id) for resource
        // sampling (SPEC.md §8.1) -- deliberately its own timer rather
        // than piggybacking on the idle-poll one above, since the two
        // run on very different cadences (1s vs. minutes) for unrelated
        // reasons.
        unsafe {
            SetTimer(None, 2, RESOURCE_SAMPLE_INTERVAL_MS, Some(resource_sample_timer_proc));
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

// ============================================================================
// Actions (SPEC.md §9.1) -- taskbar reordering.
//
// Per this project's "engine decides, client executes" principle (see
// CLAUDE.md), this function doesn't decide *what* order to reorder into --
// that's `ordering.compute_dock_order`'s job, engine-side, already done
// and riding along in `organize_plan`'s `dock_order` field. This is only
// the execution mechanism, built and manually verified against
// synthetic/hardcoded input, exactly like Mukil's identical macOS
// `reorder_dock` -- there is deliberately no caller anywhere in this
// codebase yet wiring real engine output in, since nothing on this
// platform calls `request_organize` today either.
//
// Mirrors `reorder_dock`'s *contract* (reorder only the icons named,
// leave everything else alone, fully reversible) but not its
// *mechanism*: macOS edits `com.apple.dock.plist` directly -- a simple,
// human-readable, decade-battle-tested-by-precedent (dockutil et al.)
// data structure with the bundle id sitting right in each entry. Windows'
// closest equivalent, the registry value at
// `HKCU\Software\Microsoft\Windows\CurrentVersion\Explorer\Taskband\Favorites`,
// was investigated first (a throwaway spike, not part of this codebase)
// and abandoned: it's an undocumented, non-trivial binary structure --
// the first bytes don't parse as a valid shell-item-list size header the
// way a naive port of the macOS approach assumes, and the raw bytes show
// embedded strings/markers consistent with a materially more complex
// format than "a list of pinned paths." Guessing at that format and
// writing a wrong reconstruction back risks corrupting the user's real,
// live pinned taskbar -- a meaningfully worse failure mode than the
// macOS case, so that path was not pursued further.
//
// Built instead on UI Automation (already proven reliable for reading
// real taskbar buttons in the hover-detection spike above) plus
// `SendInput` to synthesize the same mouse drag a real user performs to
// reorder a taskbar icon -- there is no public reorder API either, but
// this at least never touches an undocumented data format directly.
// ============================================================================

/// How many times to retry a single drag before giving up on it. A real,
/// live spike (not part of this codebase) found the very first drag
/// attempt can silently fail to register as a drag at all -- the
/// taskbar's own drag-detection apparently needs the synthesized
/// mouse-down to have already been sitting still for a beat, which a
/// cold first attempt doesn't reliably produce -- with no error, no
/// signal, just an unchanged order. A naive fire-and-forget
/// implementation that assumed success after one attempt corrupted the
/// intended "fully reversible" guarantee during that same spike (a
/// "restore" drag that was actually the first real, silent swap).
/// Verifying via a fresh UI Automation read after every drag and retrying
/// on mismatch, rather than trusting that a drag "must have" worked, is
/// the fix.
const MAX_DRAG_RETRIES: u32 = 3;

/// Milliseconds to hold the mouse down before starting to move, and to
/// wait after arriving at the drop point before releasing -- Windows'
/// drag-vs-click detection needs real elapsed time, not just movement,
/// to recognize a drag. Untuned starting point (a live spike confirmed
/// this magnitude works at least most of the time; not calibrated to a
/// minimum).
const DRAG_SETTLE_MS: u64 = 150;

/// How many intermediate positions to move through during a drag, and
/// the pause between each -- a single instantaneous jump from source to
/// destination is indistinguishable from a click-release-elsewhere to
/// the taskbar's drag handling; real incremental movement is what makes
/// it register as an actual drag.
const DRAG_STEPS: i32 = 15;
const DRAG_STEP_INTERVAL_MS: u64 = 30;

/// One taskbar button UI Automation found, with enough to both identify
/// it (`app_id`, see `reorder_taskbar`'s doc comment for exactly what
/// identity space this is) and physically drag it (`center`, the point
/// `SendInput` targets).
struct TaskbarButton {
    app_id: String,
    center: (i32, i32),
}

fn rect_center(rect: &windows::Win32::Foundation::RECT) -> (i32, i32) {
    ((rect.left + rect.right) / 2, (rect.top + rect.bottom) / 2)
}

/// Every real, currently pinned/running taskbar app button, left-to-right
/// in their current on-screen order -- the taskbar's own visual order
/// *is* the data this function both reads and writes, there is no
/// separate backing list to query the way the abandoned registry
/// approach would have offered.
///
/// `app_id` comes from each button's UI Automation `AutomationId`, which
/// a live investigation (not part of this codebase) found takes the
/// literal form `"Appid: <value>"` on this Windows 11 build, where
/// `<value>` is the same AppUserModelID Windows itself uses for taskbar
/// grouping. This is a real, first-class Windows identity concept
/// (`PKEY_AppUserModel_ID`), not something reverse-engineered -- but it
/// is **not always the same string as `AppIdentity.identity`** elsewhere
/// in this file. For a UWP app the two coincide exactly (this function's
/// `app_id` strips the `"Appid: "` prefix the same way `AppIdentity`
/// strips nothing extra beyond its own `"aumid:"` prefix -- e.g. both
/// resolve to `Microsoft.WindowsCalculator_8wekyb3d8bbwe!App`, confirmed
/// against real Calculator/Copilot/Store buttons live). For an ordinary
/// Win32 app, they do not: Chrome's button showed `"Chrome"`, Edge's
/// showed `"MSEdge"`, neither resembling an exe path at all. A follow-up
/// check (also a throwaway spike) tried resolving a live window's own
/// taskbar AppUserModelID directly via the public
/// `SHGetPropertyStoreForWindow`/`PKEY_AppUserModel_ID` API, hoping to
/// build a clean bridge -- it matched for Chrome/Edge/Calculator, but
/// **came back empty for Visual Studio Code**, even though VS Code's own
/// taskbar button plainly showed `"Microsoft.VisualStudioCode"` via UI
/// Automation. So a live window's own property store is not a reliable
/// stand-in for what the taskbar actually displays for every app --
/// bridging `AppIdentity.identity`'s exe-path convention to this
/// function's `app_id` space for ordinary Win32 apps is a real, still-
/// open gap, not solved here, and not safe to assume solved by that one
/// API alone. Until it's built, `desired_order` entries only actually
/// match for `"aumid:..."`-style identities (stripped to their bare
/// AUMID) -- an ordinary exe-path identity in `desired_order` is simply
/// never found among real buttons and silently ignored, same permissive
/// "not currently present" handling `reorder_dock` already uses for a
/// bundle id that isn't pinned.
fn enumerate_taskbar_buttons(automation: &IUIAutomation) -> Result<Vec<TaskbarButton>, String> {
    unsafe {
        let tray_hwnd = FindWindowW(windows::core::w!("Shell_TrayWnd"), None)
            .map_err(|e| format!("could not find the taskbar window: {e}"))?;
        let element = automation
            .ElementFromHandle(tray_hwnd)
            .map_err(|e| format!("could not access the taskbar's UI Automation element: {e}"))?;
        let condition = automation
            .CreatePropertyCondition(UIA_ControlTypePropertyId, &VARIANT::from(UIA_ButtonControlTypeId.0))
            .map_err(|e| format!("could not build the taskbar button search condition: {e}"))?;
        let found = element
            .FindAll(TreeScope_Descendants, &condition)
            .map_err(|e| format!("could not enumerate taskbar buttons: {e}"))?;
        let count = found.Length().unwrap_or(0);

        let mut buttons = Vec::new();
        for i in 0..count {
            let Ok(item) = found.GetElement(i) else { continue };
            let name = item.CurrentName().map(|s| s.to_string()).unwrap_or_default();
            // System-tray buttons (chevron, clock, network/volume icons)
            // are also `Button` control type but aren't reorderable app
            // icons -- real app buttons' names always end in this
            // suffix, added by the taskbar itself.
            if !(name.contains("running window") || name.contains("pinned")) {
                continue;
            }
            let automation_id: IUIAutomationElement = item; // keep binding name meaningful below
            let raw_id = automation_id.CurrentAutomationId().map(|s| s.to_string()).unwrap_or_default();
            let Some(app_id) = raw_id.strip_prefix("Appid: ") else { continue };
            let rect = automation_id.CurrentBoundingRectangle().unwrap_or_default();
            if rect.right <= rect.left {
                continue;
            }
            buttons.push(TaskbarButton { app_id: app_id.to_string(), center: rect_center(&rect) });
        }
        buttons.sort_by_key(|b| b.center.0);
        Ok(buttons)
    }
}

fn send_mouse_input(x: i32, y: i32, flags: windows::Win32::UI::Input::KeyboardAndMouse::MOUSE_EVENT_FLAGS) {
    unsafe {
        let screen_w = GetSystemMetrics(SM_CXSCREEN).max(1);
        let screen_h = GetSystemMetrics(SM_CYSCREEN).max(1);
        let input = INPUT {
            r#type: INPUT_MOUSE,
            Anonymous: INPUT_0 {
                mi: MOUSEINPUT {
                    dx: x * 65535 / screen_w,
                    dy: y * 65535 / screen_h,
                    mouseData: 0,
                    dwFlags: flags | MOUSEEVENTF_ABSOLUTE,
                    time: 0,
                    dwExtraInfo: 0,
                },
            },
        };
        SendInput(&[input], std::mem::size_of::<INPUT>() as i32);
    }
}

/// Synthesizes a real mouse drag from `from` to `to`, in real screen
/// coordinates -- the same physical action a user performs to reorder a
/// taskbar icon by hand, since there is no reorder API to call instead.
/// Real, incremental movement and real elapsed time
/// (`DRAG_STEPS`/`DRAG_SETTLE_MS`) are both necessary for the taskbar to
/// recognize this as a drag rather than a click; see those constants'
/// doc comments for why. This visibly moves the user's actual on-screen
/// cursor -- an inherent, disruptive cost of this mechanism (unlike the
/// abandoned registry-edit approach, which would have been invisible),
/// worth the caller keeping in mind before invoking this outside of a
/// deliberate, user-visible reorganize action.
fn drag(from: (i32, i32), to: (i32, i32)) {
    send_mouse_input(from.0, from.1, MOUSEEVENTF_MOVE);
    std::thread::sleep(std::time::Duration::from_millis(DRAG_SETTLE_MS));
    send_mouse_input(from.0, from.1, MOUSEEVENTF_LEFTDOWN);
    std::thread::sleep(std::time::Duration::from_millis(DRAG_SETTLE_MS));

    for i in 1..=DRAG_STEPS {
        let x = from.0 + (to.0 - from.0) * i / DRAG_STEPS;
        let y = from.1 + (to.1 - from.1) * i / DRAG_STEPS;
        send_mouse_input(x, y, MOUSEEVENTF_MOVE);
        std::thread::sleep(std::time::Duration::from_millis(DRAG_STEP_INTERVAL_MS));
    }

    std::thread::sleep(std::time::Duration::from_millis(DRAG_SETTLE_MS));
    send_mouse_input(to.0, to.1, MOUSEEVENTF_LEFTUP);
    std::thread::sleep(std::time::Duration::from_millis(DRAG_SETTLE_MS * 2));
}

/// Reorders the taskbar's pinned/running app icons so that every
/// identity in `desired_order` (see `enumerate_taskbar_buttons`'s doc
/// comment for exactly which identity space this is -- today, in
/// practice, only `"aumid:..."`-style identities actually match a real
/// button) appears, among themselves, in that relative order. Every icon
/// not named in `desired_order` is never dragged directly -- this *is*
/// the mechanical form of "manually-positioned items are Tier 0 and
/// never auto-moved," the same principle `reorder_dock` implements by
/// only touching plist slots it was told about.
///
/// **A real, honest difference from `reorder_dock`'s guarantee, not
/// present there**: because this works by dragging real icons past each
/// other on a real, shared timeline (there is no atomic "rewrite the
/// whole array" the way a plist edit gets for free), an untouched icon
/// that happens to sit *between* two icons this function reorders will
/// get physically bumped by one slot as a side effect of the drag
/// passing over it -- its position relative to *other* untouched icons
/// is preserved, but its absolute slot isn't guaranteed identical to
/// before. `reorder_dock` has no equivalent caveat, since it edits array
/// slots directly rather than simulating physical movement. Not expected
/// to matter in practice given the engine's own `compute_dock_order`
/// keeps Tier 0 apps as a contiguous block ahead of everything
/// reorderable (see `ordering.py`), so the interspersed case this
/// caveat describes shouldn't arise from real `dock_order` output -- but
/// it's a real property of this mechanism, stated plainly rather than
/// silently assumed away.
///
/// Verifies every drag against a fresh UI Automation read and retries up
/// to `MAX_DRAG_RETRIES` times before giving up -- see `MAX_DRAG_RETRIES`'s
/// doc comment for why this isn't optional. Returns `Err` (touching
/// nothing further) the moment a drag can't be confirmed after retrying,
/// rather than continuing to reorder from a state that might not be what
/// this function thinks it is.
///
/// Fully reversible in the same sense `reorder_dock` is: calling this
/// again with the previous relative order restores it exactly, since
/// every step is a pure reordering of existing icons, never an add,
/// remove, pin, or unpin.
#[allow(dead_code)] // no caller yet -- see the "Actions" section doc comment above
pub fn reorder_taskbar(desired_order: &[String]) -> Result<(), String> {
    unsafe { CoInitializeEx(None, COINIT_APARTMENTTHREADED) }
        .ok()
        .map_err(|e| format!("CoInitializeEx failed: {e}"))?;
    let automation: IUIAutomation = unsafe { CoCreateInstance(&CUIAutomation, None, CLSCTX_INPROC_SERVER) }
        .map_err(|e| format!("could not create the UI Automation client: {e}"))?;

    // Bubble-sort via adjacent (within the matched subsequence, not
    // necessarily physically adjacent on screen) swaps -- the only drag
    // shape actually verified live. A multi-slot drag (dragging an icon
    // several positions in one motion) was never tested and may not
    // behave the same way the taskbar's own insert-at-drop-point
    // semantics would suggest, so this deliberately only ever performs
    // the one primitive that's confirmed to work, repeated as many times
    // as needed. Bounded by a worst-case swap count so an unexpected,
    // persistently-inconsistent state can't spin forever.
    let max_total_swaps = desired_order.len().saturating_mul(desired_order.len());
    let mut swaps_performed = 0usize;

    // Where a matched button's app_id sits in desired_order -- the
    // target relative order to sort the matched subsequence into.
    let target_index_of = |app_id: &str| -> usize {
        desired_order.iter().position(|d| taskbar_identity_matches(d, app_id)).unwrap_or(usize::MAX)
    };

    // Finds the first out-of-order adjacent pair in the *current live*
    // matched subsequence, by identity only -- deliberately re-read from
    // scratch every time this is called (on the first attempt of each
    // swap, and again before every retry), never reused across a retry.
    // A first version of this function computed `from`/`to` screen
    // coordinates once per swap and reused them across all
    // `MAX_DRAG_RETRIES` attempts -- a real, live, reproducible bug: if
    // the taskbar's layout shifts mid-operation (confirmed live by
    // running this immediately after a test that opens and closes
    // Calculator, whose icon appearing/disappearing shifts every
    // button to its right), every retry dragged to the same now-stale
    // coordinates and failed identically, all three times, since
    // nothing about the retry was actually different from the attempt
    // that already failed. Re-resolving positions fresh before each
    // individual drag (not just checking the *result* fresh) is the fix.
    let find_out_of_order_pair = |automation: &IUIAutomation| -> Result<Option<(String, String)>, String> {
        let current = enumerate_taskbar_buttons(automation)?;
        let matched: Vec<&TaskbarButton> =
            current.iter().filter(|b| desired_order.iter().any(|d| taskbar_identity_matches(d, &b.app_id))).collect();
        for w in matched.windows(2) {
            if target_index_of(&w[0].app_id) > target_index_of(&w[1].app_id) {
                return Ok(Some((w[0].app_id.clone(), w[1].app_id.clone())));
            }
        }
        Ok(None)
    };

    loop {
        let Some((id_a, id_b)) = find_out_of_order_pair(&automation)? else {
            return Ok(()); // already in the desired relative order
        };

        if swaps_performed >= max_total_swaps {
            return Err(format!(
                "gave up after {swaps_performed} swaps without reaching the desired order -- \
                 taskbar state may be inconsistent with what this function expected"
            ));
        }

        // Dragging id_a (currently left of id_b, but wanting to end up
        // after it) to id_b's position should leave id_a to the right of
        // id_b once it lands -- that's the one, specific outcome that
        // counts as this particular drag having actually taken effect.
        // Both endpoints are re-resolved fresh on every attempt (see
        // `find_out_of_order_pair`'s doc comment above for why that
        // matters), not just the pass/fail check.
        let mut confirmed = false;
        for _ in 0..MAX_DRAG_RETRIES {
            let current = enumerate_taskbar_buttons(&automation)?;
            let (Some(a_btn), Some(b_btn)) =
                (current.iter().find(|b| b.app_id == id_a), current.iter().find(|b| b.app_id == id_b))
            else {
                // One of the two vanished from the taskbar entirely
                // between attempts (app closed) -- nothing left to drag.
                break;
            };
            drag(a_btn.center, b_btn.center);
            swaps_performed += 1;
            let after = enumerate_taskbar_buttons(&automation)?;
            let index_of = |id: &str| after.iter().position(|b| b.app_id == id);
            if let (Some(a_idx), Some(b_idx)) = (index_of(&id_a), index_of(&id_b)) {
                if a_idx > b_idx {
                    confirmed = true;
                    break;
                }
            }
        }

        if !confirmed {
            return Err(format!(
                "a drag intended to move '{id_a}' past '{id_b}' did not visibly take effect after \
                 {MAX_DRAG_RETRIES} attempts"
            ));
        }
    }
}

/// `desired_order` entries use `AppIdentity.identity`'s convention
/// (`"aumid:<AUMID>"` or an exe path); a real taskbar button's `app_id`
/// (see `enumerate_taskbar_buttons`) is the bare AppUserModelID with no
/// prefix. The only identity space where these are known to coincide
/// today is UWP apps -- strip `desired`'s `"aumid:"` prefix and compare
/// directly. An exe-path `desired` entry has no known equivalent in the
/// taskbar's own id space yet (see `enumerate_taskbar_buttons`'s doc
/// comment) and never matches here -- silently, same permissive handling
/// as a bundle id that isn't currently pinned in `reorder_dock`.
fn taskbar_identity_matches(desired: &str, taskbar_app_id: &str) -> bool {
    desired.strip_prefix("aumid:").is_some_and(|aumid| aumid == taskbar_app_id)
}

// ----------------------------------------------------------------------------
// Allowlisted graceful quit (SPEC.md §9.1).
// ----------------------------------------------------------------------------

/// Placeholder-only, same status as Mukil's `PLACEHOLDER_QUIT_ALLOWLIST`
/// on macOS: the real allowlist is a UI/onboarding concept ("user
/// explicitly picks, once during setup, which applications are
/// quittable") that doesn't exist yet. Notepad and Calculator are picked
/// for the same reason TextEdit/Calculator were picked there -- harmless,
/// trivially relaunchable apps to exercise this against, not a
/// meaningful default allowlist. Identities use this file's own
/// `AppIdentity.identity` convention (exe path or `"aumid:..."`), unlike
/// macOS's plain bundle ids, since that's the identity space every other
/// function in this file already works in.
///
/// **Notepad's entry is an AUMID, not the classic `System32\notepad.exe`
/// path** -- caught live, not assumed: on a real Windows 11 build,
/// launching `notepad.exe` actually starts the modern, Store-packaged
/// Notepad app (`Microsoft.WindowsNotepad`), which this file's own
/// identity resolution correctly reports as
/// `aumid:Microsoft.WindowsNotepad_8wekyb3d8bbwe!App` -- the classic exe
/// path is a stale assumption on current Windows, confirmed by a live
/// test that initially failed with "not currently running" against the
/// exe-path form before this was corrected.
#[allow(dead_code)] // no caller yet -- see the "Actions" section doc comment above
const PLACEHOLDER_QUIT_ALLOWLIST: &[&str] = &[
    "aumid:Microsoft.WindowsNotepad_8wekyb3d8bbwe!App",
    "aumid:Microsoft.WindowsCalculator_8wekyb3d8bbwe!App",
];

struct QuitWindowSearch {
    target_identity: String,
    matched_hwnds: Vec<HWND>,
}

/// `EnumWindows` callback: collects every real, visible, unowned
/// top-level window whose resolved identity (`identity_for_hwnd`)
/// matches the target. "Unowned" (`GetWindow(hwnd, GW_OWNER)` returns
/// null) filters out tooltips/dialogs/owned popups that share their
/// owner's process but aren't a real top-level app window in their own
/// right -- sending `WM_CLOSE` to a stray owned popup wouldn't quit
/// anything, just dismiss it.
unsafe extern "system" fn enum_windows_for_quit_proc(hwnd: HWND, lparam: LPARAM) -> BOOL {
    let search = &mut *(lparam.0 as *mut QuitWindowSearch);
    if !IsWindowVisible(hwnd).as_bool() {
        return true.into();
    }
    if GetWindow(hwnd, GW_OWNER).is_ok() {
        return true.into(); // has an owner -- not a real top-level window
    }
    if let Some((identity, _)) = identity_for_hwnd(hwnd) {
        if identity == search.target_identity {
            search.matched_hwnds.push(hwnd);
        }
    }
    true.into()
}

/// Requests a graceful quit of every currently running top-level window
/// whose identity matches `identity`, if and only if `identity` is on
/// `PLACEHOLDER_QUIT_ALLOWLIST` -- anything not on the allowlist is
/// never touched, full stop, no partial/best-effort attempt.
///
/// **Always sends `WM_CLOSE`, never `TerminateProcess`.** This is SPEC.md
/// §9.1's hard requirement ("always request a graceful quit, never
/// force-quit... this is a hard requirement, not a nice-to-have") --
/// `WM_CLOSE` is the exact same message a real click on a window's own
/// close button sends, so an app with unsaved work gets its own normal
/// save-changes prompt exactly as if the user had closed it by hand, and
/// can refuse/cancel the close by handling the message itself. This
/// function only ever requests the close; it does not wait to see
/// whether the app actually exits, same "request, don't wait" behavior
/// as macOS's `request_graceful_quit` (`NSRunningApplication.terminate()`
/// there is equally just a request, not a guarantee).
///
/// Returns `Err` if `identity` isn't on the allowlist (nothing is
/// touched) or if no matching window is currently running; `Ok(count)`
/// with how many top-level windows were sent a close request otherwise
/// (almost always 0 or 1, but nothing rules out more -- e.g. two Notepad
/// windows open at once share the same exe-path identity).
#[allow(dead_code)] // no caller yet -- see the "Actions" section doc comment above
pub fn request_graceful_quit(identity: &str) -> Result<usize, String> {
    if !PLACEHOLDER_QUIT_ALLOWLIST.contains(&identity) {
        return Err(format!("{identity} is not on the (placeholder) quit allowlist"));
    }

    let mut search = QuitWindowSearch { target_identity: identity.to_string(), matched_hwnds: Vec::new() };
    unsafe {
        let _ = EnumWindows(Some(enum_windows_for_quit_proc), LPARAM(&mut search as *mut _ as isize));
    }

    if search.matched_hwnds.is_empty() {
        return Err(format!("{identity} is not currently running"));
    }

    let mut requested = 0;
    for hwnd in search.matched_hwnds {
        if unsafe { PostMessageW(Some(hwnd), WM_CLOSE, WPARAM(0), LPARAM(0)) }.is_ok() {
            requested += 1;
        }
    }
    Ok(requested)
}

// ----------------------------------------------------------------------------
// App relaunch-by-identity (SPEC.md §10, session restore).
// ----------------------------------------------------------------------------

/// Launches (or, for a packaged app, activates if already running --
/// `ActivateApplication`'s own semantics, same "activates rather than
/// double-launches" behavior `NSWorkspace.openApplicationAtURL` has on
/// macOS) the application identified by `identity`. Used for §10 session
/// restore -- `session_restore_plan.apps` entries carry `app_bundle_id`
/// directly (see `engine/tidepool_engine/sessions.py`'s
/// `build_session_restore_plan`), which is exactly this sensor's own
/// `AppIdentity.identity` convention for `app`-kind targets, so no
/// translation is needed between what the engine stored and what this
/// function takes.
///
/// Fire-and-forget, same as `request_graceful_quit`/macOS's
/// `relaunch_app_by_bundle_id`: returns once the launch/activation
/// request has been made, not once the app has actually finished
/// starting.
///
/// Two genuinely different mechanisms behind one identity space, unlike
/// macOS (where `openApplicationAtURL` handles both a plain app and a
/// sandboxed one uniformly):
/// - `"aumid:..."` identities (packaged/UWP apps) go through
///   `IApplicationActivationManager::ActivateApplication` -- the
///   documented, supported way to launch a packaged app by
///   AppUserModelID. There is no reliable direct
///   `CreateProcess`-equivalent for these: a UWP package's actual
///   executable isn't meant to be launched directly the way a plain
///   Win32 exe is (activation involves the package's manifest, not just
///   running a binary).
/// - A plain exe-path identity is launched directly via
///   `std::process::Command::spawn` -- there's no packaged-app-style
///   "activation" concept for an ordinary Win32 binary; running the exe
///   *is* launching the app.
#[allow(dead_code)] // no caller yet -- see the "Actions" section doc comment above
pub fn relaunch_app_by_identity(identity: &str) -> Result<(), String> {
    if let Some(aumid) = identity.strip_prefix("aumid:") {
        unsafe { CoInitializeEx(None, COINIT_APARTMENTTHREADED) }
            .ok()
            .map_err(|e| format!("CoInitializeEx failed: {e}"))?;
        let manager: IApplicationActivationManager =
            unsafe { CoCreateInstance(&ApplicationActivationManager, None, CLSCTX_LOCAL_SERVER) }
                .map_err(|e| format!("could not create the application activation manager: {e}"))?;
        unsafe { manager.ActivateApplication(&HSTRING::from(aumid), &HSTRING::new(), AO_NONE) }
            .map_err(|e| format!("could not activate {aumid}: {e}"))?;
        Ok(())
    } else {
        std::process::Command::new(identity)
            .spawn()
            .map(|_| ())
            .map_err(|e| format!("could not launch {identity}: {e}"))
    }
}

#[cfg(test)]
mod relaunch_app_by_identity_manual_verification {
    use super::*;

    // Not run by `cargo test` normally (`#[ignore]`) -- launches a real
    // process. Run explicitly with:
    //   cargo test --lib relaunch_app_by_identity_manual_verification -- --ignored --nocapture
    //
    // Exercises the `"aumid:..."` path (IApplicationActivationManager)
    // and reuses task #2's `request_graceful_quit` for cleanup -- a real
    // integration check that the two mechanisms agree on what identity
    // Calculator resolves to, not just that each works in isolation.
    #[test]
    #[ignore]
    fn relaunches_calculator_by_aumid() {
        let identity = "aumid:Microsoft.WindowsCalculator_8wekyb3d8bbwe!App";
        relaunch_app_by_identity(identity).expect("relaunch failed");

        let mut found = false;
        for _ in 0..20 {
            std::thread::sleep(std::time::Duration::from_millis(250));
            let mut search = QuitWindowSearch { target_identity: identity.to_string(), matched_hwnds: Vec::new() };
            unsafe {
                let _ = EnumWindows(Some(enum_windows_for_quit_proc), LPARAM(&mut search as *mut _ as isize));
            }
            if !search.matched_hwnds.is_empty() {
                found = true;
                break;
            }
        }
        assert!(found, "no Calculator window appeared within 5s of relaunch_app_by_identity");
        println!("Calculator window found after relaunch");

        // Clean up via the already-verified graceful-quit path.
        let _ = request_graceful_quit(identity);
    }

    // Exercises the plain-exe-path branch (`std::process::Command::spawn`)
    // -- Character Map is a genuine, ordinary Win32 binary on every real
    // Windows install (unlike Notepad/Calculator on this machine, which
    // both turned out to be Store-packaged), harmless and trivial to
    // close, not on PLACEHOLDER_QUIT_ALLOWLIST so cleanup here uses
    // `taskkill` directly rather than `request_graceful_quit`.
    #[test]
    #[ignore]
    fn relaunches_an_ordinary_exe_by_path() {
        let identity = "C:\\Windows\\System32\\charmap.exe";
        relaunch_app_by_identity(identity).expect("relaunch failed");

        let mut found = false;
        for _ in 0..20 {
            std::thread::sleep(std::time::Duration::from_millis(250));
            let mut search = QuitWindowSearch { target_identity: identity.to_string(), matched_hwnds: Vec::new() };
            unsafe {
                let _ = EnumWindows(Some(enum_windows_for_quit_proc), LPARAM(&mut search as *mut _ as isize));
            }
            if !search.matched_hwnds.is_empty() {
                found = true;
                break;
            }
        }
        assert!(found, "no Character Map window appeared within 5s of relaunch_app_by_identity");
        println!("Character Map window found after relaunch");

        let _ = std::process::Command::new("taskkill").args(["/F", "/IM", "charmap.exe"]).status();
    }
}

#[cfg(test)]
mod request_graceful_quit_manual_verification {
    use super::*;
    use windows::Win32::Foundation::WAIT_OBJECT_0;
    use windows::Win32::System::Threading::WaitForSingleObject;

    // Not run by `cargo test` normally (`#[ignore]`) -- spawns and closes
    // a real Notepad process. Run explicitly with:
    //   cargo test --lib gracefully_quits_a_real_notepad -- --ignored --nocapture
    #[test]
    #[ignore]
    fn gracefully_quits_a_real_notepad() {
        let mut child = std::process::Command::new("notepad.exe").spawn().expect("failed to launch notepad");
        // Give it a moment to actually create its top-level window before
        // EnumWindows looks for it.
        std::thread::sleep(std::time::Duration::from_millis(800));

        let identity = PLACEHOLDER_QUIT_ALLOWLIST[0];
        let closed = request_graceful_quit(identity).expect("request_graceful_quit failed");
        println!("requested close on {closed} window(s)");
        assert!(closed >= 1, "expected at least one Notepad window to be found and closed");

        std::thread::sleep(std::time::Duration::from_millis(500));
        match child.try_wait() {
            Ok(Some(status)) => println!("notepad exited: {status}"),
            Ok(None) => panic!("notepad is still running after a graceful-close request"),
            Err(e) => panic!("failed to check notepad's exit status: {e}"),
        }
    }

    // Same live confirmation as gracefully_quits_a_real_notepad but for
    // the allowlist's second (UWP-hosted) entry -- Calculator runs
    // inside ApplicationFrameHost.exe, so this also exercises
    // identity_for_hwnd's resolve_hosted_pid path on a real window, not
    // just Notepad's simpler directly-packaged case. `calc.exe` is only
    // a launcher stub for the real packaged app and exits immediately
    // regardless of whether the real app closes later, so this checks
    // the real hosted pid's liveness directly.
    //
    // Opens one handle to the real pid *before* requesting the quit and
    // waits on that same handle afterward, rather than re-opening by pid
    // number after the fact -- a first version of this test did the
    // latter and got a real, live false failure: Calculator had
    // genuinely exited (confirmed separately via `tasklist` at the same
    // moment), but Windows had already recycled its pid number for an
    // unrelated process by the time a fresh `OpenProcess(pid)` ran,
    // making the check succeed against the wrong process entirely. A
    // held-open handle keeps referring to the *same* kernel process
    // object regardless of pid reuse, which is what `request_graceful_quit`
    // itself doesn't need to worry about (it only ever reads a pid within
    // one single `EnumWindows` pass, never re-opens by a pid captured
    // earlier) but this test's own after-the-fact liveness check does.
    #[test]
    #[ignore]
    fn gracefully_quits_a_real_calculator() {
        let _ = std::process::Command::new("calc.exe").spawn().expect("failed to launch calculator");
        std::thread::sleep(std::time::Duration::from_millis(1500));

        let identity = PLACEHOLDER_QUIT_ALLOWLIST[1];
        let mut search = QuitWindowSearch { target_identity: identity.to_string(), matched_hwnds: Vec::new() };
        unsafe {
            let _ = EnumWindows(Some(enum_windows_for_quit_proc), LPARAM(&mut search as *mut _ as isize));
        }
        let (_, real_pid) =
            identity_for_hwnd(search.matched_hwnds[0]).expect("could not resolve identity for the found window");
        // SYNCHRONIZE isn't exposed under Threading (it's a generic
        // access right defined oddly under Storage::FileSystem in this
        // crate) -- easier to name the raw bit than pull in that whole
        // feature/module for one constant in test-only code.
        const SYNCHRONIZE: windows::Win32::System::Threading::PROCESS_ACCESS_RIGHTS =
            windows::Win32::System::Threading::PROCESS_ACCESS_RIGHTS(0x0010_0000);
        let handle = unsafe { OpenProcess(SYNCHRONIZE, false, real_pid) }.expect("could not open a handle to it");

        let closed = request_graceful_quit(identity).expect("request_graceful_quit failed");
        println!("requested close on {closed} window(s), real pid={real_pid}");
        assert!(closed >= 1, "expected at least one Calculator window to be found and closed");

        let wait_result = unsafe { WaitForSingleObject(handle, 5000) };
        let _ = unsafe { CloseHandle(handle) };
        assert_eq!(
            wait_result,
            WAIT_OBJECT_0,
            "calculator (pid {real_pid}) did not signal exit within 5s of a graceful-close request"
        );
        println!("calculator (pid {real_pid}) confirmed exited");
    }

    // Confirms the hard allowlist requirement: an identity not on
    // PLACEHOLDER_QUIT_ALLOWLIST is refused outright, nothing is touched
    // -- doesn't need `#[ignore]` since it never spawns/enumerates
    // anything, just checks the allowlist gate itself.
    #[test]
    fn refuses_an_identity_not_on_the_allowlist() {
        let result = request_graceful_quit("C:\\Windows\\System32\\cmd.exe");
        assert!(result.is_err(), "expected a non-allowlisted identity to be refused");
    }
}

#[cfg(test)]
mod reorder_taskbar_manual_verification {
    use super::*;

    // Not run by `cargo test` normally (`#[ignore]`) -- this manipulates
    // the real, live taskbar on whatever machine runs it, same
    // synthetic/hardcoded-input verification `reorder_dock` got on
    // macOS. Run explicitly with:
    //   cargo test --lib reorder_taskbar_manual_verification -- --ignored --nocapture
    // Requires two real, currently pinned UWP apps physically adjacent on
    // the taskbar (edit the identities below to match whatever's
    // actually pinned on the machine running this) -- deliberately not
    // run against two far-apart icons, since only an adjacent drag has
    // ever been verified live; see `reorder_taskbar`'s doc comment.
    #[test]
    #[ignore]
    fn swaps_two_adjacent_pinned_uwp_apps_and_restores_them() {
        let a = "AD2F1837.myHP_v10z8vjag6ke6!App";
        let b = "Microsoft.WindowsStore_8wekyb3d8bbwe!App";
        let aumid_a = format!("aumid:{a}");
        let aumid_b = format!("aumid:{b}");

        unsafe { CoInitializeEx(None, COINIT_APARTMENTTHREADED) }.ok().expect("CoInitializeEx failed");
        let automation: IUIAutomation =
            unsafe { CoCreateInstance(&CUIAutomation, None, CLSCTX_INPROC_SERVER) }.expect("CoCreateInstance failed");
        let before = enumerate_taskbar_buttons(&automation).expect("enumerate failed");
        let index_of = |id: &str| before.iter().position(|btn| btn.app_id == id);
        let (a_idx, b_idx) = (index_of(a).expect("app 'a' not pinned"), index_of(b).expect("app 'b' not pinned"));
        // Capture the real starting relative order so this test restores
        // it exactly, regardless of which order was live going in.
        let original_order =
            if a_idx < b_idx { vec![aumid_a.clone(), aumid_b.clone()] } else { vec![aumid_b.clone(), aumid_a.clone()] };
        let swapped_order =
            if a_idx < b_idx { vec![aumid_b.clone(), aumid_a.clone()] } else { vec![aumid_a.clone(), aumid_b.clone()] };

        reorder_taskbar(&swapped_order).expect("swap failed");
        reorder_taskbar(&original_order).expect("restore failed");
    }

    // A repeated call with an already-satisfied order must be a fast,
    // zero-drag no-op -- the engine can plausibly call this on every
    // `request_organize`, most of which change nothing, and a version
    // that re-drags icons that are already correctly ordered would be
    // both needlessly disruptive (hijacking the mouse for no reason) and
    // a sign the "already in order" check isn't actually working.
    // Doesn't touch the real taskbar at all if the check is correct, but
    // still `#[ignore]`d since it reads real live state.
    #[test]
    #[ignore]
    fn already_correct_order_is_a_fast_no_op() {
        let a = "aumid:AD2F1837.myHP_v10z8vjag6ke6!App".to_string();
        let b = "aumid:Microsoft.WindowsStore_8wekyb3d8bbwe!App".to_string();

        unsafe { CoInitializeEx(None, COINIT_APARTMENTTHREADED) }.ok().expect("CoInitializeEx failed");
        let automation: IUIAutomation =
            unsafe { CoCreateInstance(&CUIAutomation, None, CLSCTX_INPROC_SERVER) }.expect("CoCreateInstance failed");
        let before = enumerate_taskbar_buttons(&automation).expect("enumerate failed");
        let index_of = |id: &str| before.iter().position(|btn| btn.app_id.as_str() == id);
        let a_id = a.strip_prefix("aumid:").unwrap();
        let b_id = b.strip_prefix("aumid:").unwrap();
        let (a_idx, b_idx) = (index_of(a_id).expect("app 'a' not pinned"), index_of(b_id).expect("app 'b' not pinned"));
        let already_correct_order =
            if a_idx < b_idx { vec![a.clone(), b.clone()] } else { vec![b.clone(), a.clone()] };

        let started = std::time::Instant::now();
        reorder_taskbar(&already_correct_order).expect("no-op reorder failed");
        let elapsed = started.elapsed();

        // A single real drag alone takes >1s given DRAG_SETTLE_MS/DRAG_STEPS
        // above; a true no-op should return in well under that, bounded
        // only by one UI Automation enumeration.
        assert!(elapsed.as_millis() < 500, "expected a fast no-op, took {elapsed:?} -- did it drag anyway?");
    }
}
