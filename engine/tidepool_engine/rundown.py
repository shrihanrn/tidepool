"""SPEC.md §5.4/§5.5/§8.1: `request_rundown`, the Now panel's decay
report -- "you have N dead groups, M dead tabs, here's what they cost."

**Read-only by design.** Unlike `organize.py`, which is allowed to
relocate/ungroup targets because the user pressed the Organize button,
opening the rundown must not itself change anything -- it's a report,
not an action. `maintenance.maintain_groups` is called with
`dry_run=True` for exactly this reason: same detection logic
`organize.py` uses (so the two can never disagree about what counts as
dead/weak), but with the mutating side effects skipped.

**`evictions` here means "would be recommended if you organized right
now," not "already happened."** There's no persisted log of past
*organize runs specifically* to read instead -- `observations.py`
(SPEC.md §8) is built now (§8.2, §8.3), but it's a queue of detected
patterns (reopen-bookmark offers, context splits), not a log of what
`organize_plan` executions actually did. Inventing that log wasn't in
scope for wiring the rundown message itself, so this reports live,
re-derived recommendations rather than history. Revisit if an
organize-run log ever gets built.

**`resource_cost` is `resource_cost.all_current_resource_costs`** --
real per-app memory/CPU numbers, when a fresh-enough sample exists (see
`resource_cost.py`'s module docstring for `SAMPLE_STALENESS_MS` and why
a stale reading is reported as absent rather than shown as live). **In
practice this still returns `[]` today**, honestly: the bridge-2
message contract for a sensor to *send* a sample (`resource_sample`) is
built and tested, but neither `app_sensor.rs` nor `app_sensor_macos.rs`
calls any OS process-info API yet to actually produce one -- SPEC.md
§8.1's "a browser extension cannot produce this sentence" framing is
exactly right, and now there's a concrete message shape for whichever
sensor track picks this up to send. Per-tab entries are deliberately
never included here, same "do not fake per-tab memory precision"
requirement as always.

**`browser_resource_cost` is `resource_cost.browser_resource_costs`** --
the other half of SPEC.md's tab guidance ("report browser-aggregate
memory... instead"): a recognized browser's own whole-process cost,
listed separately from `resource_cost` so a client can show it beside
tab rows without attributing a number to any individual tab. Same
"empty until a sensor sends real samples" caveat as everything else
here -- the recognition logic (`is_browser_app_bundle_id`) is real and
tested today, it just has nothing to report until a sample exists.

**`quit_candidates` (SPEC.md §9.1)** is `maintenance.find_quit_candidates`
-- idle, allowlisted apps, each carrying its own `resource_cost` entry
and sorted so idle+expensive outranks idle+free (SPEC.md §8.1's own
sort-order requirement), same honest "usually `None` until a sensor
sends real samples" caveat as above. Read-only, same as everything else
here; in practice this returns `[]` until the allowlist picker (UI, not
built) lets a user actually mark an app quittable.

**`mode`** (`maintenance.MODE_BASIC` default, or `maintenance.MODE_DEEP_CLEAN`)
passes straight through to the `dry_run=True` `maintain_groups` call, so
this previews what deep clean *would* do without ever applying it --
same "one detection path, two callers" guarantee as basic mode, just
with Tier 0 narrowed to pinned-only for the preview. `find_dead_groups`/
`find_quit_candidates` are unaffected by mode: closure visibility is a
decay-tracking concern, not a placement one, and CLAUDE.md's recorded
decision is explicit that deep clean only widens placement/naming/
ordering, never closure.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from . import maintenance, resource_cost


def build_rundown(conn: sqlite3.Connection, profile_id: str, now_ms: int, mode: str = maintenance.MODE_BASIC) -> dict[str, Any]:
    if mode not in maintenance.VALID_MODES:
        raise ValueError(f"unknown organize mode: {mode!r}")

    maintenance_result = maintenance.maintain_groups(conn, profile_id, now_ms, dry_run=True, mode=mode)
    dead_groups = maintenance.find_dead_groups(conn, profile_id, now_ms)
    quit_candidates = maintenance.find_quit_candidates(conn, profile_id, now_ms)

    return {
        "type": "rundown",
        "mode": mode,
        "dead_groups": dead_groups,
        "dead_tabs": maintenance_result["dead_weight"],
        "quick_lookup": maintenance_result["quick_lookup"],
        "evictions": maintenance_result["relocations"],
        "resource_cost": resource_cost.all_current_resource_costs(conn, profile_id, now_ms),
        "browser_resource_cost": resource_cost.browser_resource_costs(conn, profile_id, now_ms),
        "quit_candidates": quit_candidates,
    }
