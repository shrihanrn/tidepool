"""SPEC.md §8.1: resource cost (memory/CPU/battery). "Turns a judgment
call... into a fact" -- this module is the storage and summarization
half of that; producing the actual numbers is app-side sensor work that
doesn't exist on either platform yet (see the module docstring's honest
gaps below).

**Applications get real numbers; tabs deliberately do not.** SPEC.md is
explicit: "do not fake per-tab memory precision... report browser-
aggregate memory + cheap flags instead." This module only ever reports
per-target cost for `app`-kind targets. Cheap per-tab flags (playing
media, an active websocket) are still a real, separate gap this doesn't
cover -- that needs new extension-side reporting (`chrome.tabs`'s
`audible` field, at minimum) that nothing sends yet.

**Browser-aggregate memory, the other half of that same guidance, is
built:** `browser_resource_costs` recognizes a browser's `app_bundle_id`
(`is_browser_app_bundle_id`, the same file-name/bundle-id matching
`app_sensor.rs`'s `BROWSER_EXE_NAMES`/`is_browser_exe` already does for
its own, unrelated title-tracking fallback -- reused here as precedent,
not copied code, since Rust and Python share nothing) and reports that
app's own resource cost -- the browser's *whole-process* memory/CPU,
exactly like any other app, just called out separately so a client can
show "Chrome: 4.2GB across 12 tabs" beside tab rows without ever
attributing a fabricated number to any individual tab. This only needed
recognizing which app *is* the browser; no new sensor capability was
required beyond the same `resource_sample` message every other app
already sends.

**No battery-specific number is reported at all, and that's deliberate,
not an oversight.** SPEC.md's own worked example for this section is
"idle 4h, 2.1GB, 12% CPU" -- memory and CPU, no battery figure -- and
its "battery: relative language only" guidance describes how to *word*
a battery claim once a real one exists, not a license to approximate
battery drain from CPU% today. Real battery attribution needs OS power
APIs neither sensor currently calls (IOKit-style power stats on macOS,
an equivalent on Windows) -- a distinct, harder sensor capability, not
naturally implied by "read process memory and CPU." Reporting a
"battery" number backed by nothing but CPU% would be exactly the kind
of fabricated precision SPEC.md warns against for tabs, applied to a
different field.

**A sample must be fresh to count as "current."** A sensor's last known
memory/CPU reading for a now-closed app, or one from hours ago, being
presented as live would be dishonest precision, not a
graceful-degradation nicety -- `SAMPLE_STALENESS_MS` is the cutoff
past which `resource_cost_for_target` reports "no current data" instead
of a stale number. Starting guess, same "pick something simple, tune
once there's real usage" spirit as every other constant in this engine.

**Message contract for the sensor side, defined now so there's a
concrete target to build against once app-side process introspection
gets picked up** (SPEC.md §8.1: "both platforms have APIs for this --
implementation detail for `app/`"): `{"type": "resource_sample",
"target_id": "...", "ts": ..., "memory_bytes": 123456789, "cpu_percent":
12.5}`. Either numeric field may be omitted if a sensor can't produce
it, but not both -- an empty sample is never worth storing. `target_id`
must already exist (same "close references an id a prior focus already
created" convention as `handle_event`), since a resource sample can
only ever describe a target the engine already knows about from a real
focus event.
"""

from __future__ import annotations

import sqlite3
from typing import Any, Optional

from . import db

# How stale a sample can be and still count as "current." Starting
# guess: long enough that a sensor sampling every few minutes (the
# realistic cadence for a process-info poll) never falls outside it
# during normal operation, short enough that a stale reading from a
# since-closed or since-quiet app never gets presented as live.
SAMPLE_STALENESS_MS = 15 * 60 * 1000  # 15 minutes

# Same browser set as `app_sensor.rs`'s BROWSER_EXE_NAMES, split by how
# each platform actually names an app_bundle_id (see CLAUDE.md's "The
# Windows app sensor": a plain Win32 process's app_bundle_id is its exe
# path, not a bundle id at all). Matched by exact bundle id on macOS,
# by lowercase file-name suffix on Windows -- same "file name only"
# matching `is_browser_exe` already uses, since a Windows app_bundle_id
# is a full path (e.g. "C:\...\chrome.exe"), not a bare exe name.
_BROWSER_BUNDLE_IDS = {
    "com.google.Chrome",
    "com.microsoft.edgemac",
    "com.brave.Browser",
    "com.vivaldi.Vivaldi",
}
_BROWSER_EXE_NAMES = {"chrome.exe", "msedge.exe", "brave.exe", "vivaldi.exe"}


def is_browser_app_bundle_id(app_bundle_id: Optional[str]) -> bool:
    if not app_bundle_id:
        return False
    if app_bundle_id in _BROWSER_BUNDLE_IDS:
        return True
    file_name = app_bundle_id.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return file_name in _BROWSER_EXE_NAMES


def record_sample(
    conn: sqlite3.Connection,
    profile_id: str,
    target_id: str,
    ts: int,
    memory_bytes: Optional[int],
    cpu_percent: Optional[float],
) -> None:
    conn.execute(
        "INSERT INTO resource_samples (profile_id, target_id, ts, memory_bytes, cpu_percent) VALUES (?, ?, ?, ?, ?)",
        (profile_id, target_id, ts, memory_bytes, cpu_percent),
    )
    conn.commit()


def handle_resource_sample(conn: sqlite3.Connection, profile_id: str, message: dict[str, Any]) -> dict[str, Any]:
    """Bridge-2 handler for the `resource_sample` message type -- see the
    module docstring for the full contract. Returns a real
    `{"type": "error"}` for anything malformed, same convention as every
    other handler in this engine, rather than silently dropping it.
    """
    target_id = message.get("target_id")
    ts = message.get("ts")
    memory_bytes = message.get("memory_bytes")
    cpu_percent = message.get("cpu_percent")

    if not target_id or ts is None:
        return {"type": "error", "message": "resource_sample needs target_id and ts"}
    if memory_bytes is None and cpu_percent is None:
        return {"type": "error", "message": "resource_sample needs at least one of memory_bytes or cpu_percent"}

    try:
        record_sample(conn, profile_id, target_id, ts, memory_bytes, cpu_percent)
    except sqlite3.Error as e:
        return {"type": "error", "message": str(e)}

    return {"type": "ack", "target_id": target_id}


def _latest_sample(conn: sqlite3.Connection, profile_id: str, target_id: str) -> Optional[tuple[int, Optional[int], Optional[float]]]:
    return conn.execute(
        "SELECT ts, memory_bytes, cpu_percent FROM resource_samples "
        "WHERE profile_id = ? AND target_id = ? ORDER BY ts DESC LIMIT 1",
        (profile_id, target_id),
    ).fetchone()


def resource_cost_for_target(
    conn: sqlite3.Connection, profile_id: str, target_id: str, now_ms: int
) -> Optional[dict[str, Any]]:
    """The target's most recent resource sample, or None if it has no
    sample at all or its only sample is too stale to call current (see
    SAMPLE_STALENESS_MS above) -- callers get an honest "no data" rather
    than a number that looks live but isn't.
    """
    row = _latest_sample(conn, profile_id, target_id)
    if row is None:
        return None
    ts, memory_bytes, cpu_percent = row
    if now_ms - ts > SAMPLE_STALENESS_MS:
        return None
    return {"target_id": target_id, "memory_bytes": memory_bytes, "cpu_percent": cpu_percent, "sampled_at": ts}


def all_current_resource_costs(conn: sqlite3.Connection, profile_id: str, now_ms: int) -> list[dict[str, Any]]:
    """Every `app` target with a still-fresh sample -- what
    `rundown.py`'s `resource_cost` field reports. `kind = 'app'` only,
    per the module docstring's tab exclusion."""
    rows = conn.execute("SELECT id FROM targets WHERE profile_id = ? AND kind = 'app'", (profile_id,)).fetchall()
    costs = []
    for (target_id,) in rows:
        cost = resource_cost_for_target(conn, profile_id, target_id, now_ms)
        if cost:
            costs.append(cost)
    return costs


def browser_resource_costs(conn: sqlite3.Connection, profile_id: str, now_ms: int) -> list[dict[str, Any]]:
    """The browser(s)' own whole-process resource cost -- SPEC.md's
    "browser-aggregate memory" for tabs, surfaced as its own list (not
    attributed to any individual tab) so a client can show it beside tab
    rows. A list, not a single value, since more than one browser
    (Chrome and Edge, say) can realistically be open and tracked at
    once; each entry is exactly `resource_cost_for_target`'s shape.
    """
    rows = conn.execute(
        "SELECT id, app_bundle_id FROM targets WHERE profile_id = ? AND kind = 'app'", (profile_id,)
    ).fetchall()
    costs = []
    for target_id, app_bundle_id in rows:
        if not is_browser_app_bundle_id(app_bundle_id):
            continue
        cost = resource_cost_for_target(conn, profile_id, target_id, now_ms)
        if cost:
            costs.append(cost)
    return costs
