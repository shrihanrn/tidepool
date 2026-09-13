"""Recency-based positioning, learned rather than manually dragged --
two applications of the same idea: SPEC.md §5.6 (browser tab groups)
and §9.1 (dock/taskbar app icons, `compute_dock_order` below).

## Group ordering (§5.6)

- Most recently focused group -> leftmost.
- Stable/inactive groups don't shuffle position on every run (preserves
  spatial muscle memory).
- Manually repositioned groups are Tier 0 -- never auto-reordered again.
- Decaying groups drift toward the end/right over time.

Design decision, since §5.6 doesn't spell out how a frozen Tier 0
position and a live recency ranking coexist: Tier 0 groups keep their
existing relative order among themselves and always sit ahead of every
non-Tier-0 group -- their `position` values are never touched by this
module, full stop, **in basic mode**. Non-Tier-0 groups are
recency-ranked among themselves (`last_focused_at` descending;
never-focused groups sort last, tie-broken by `created_at` for
determinism) and packed into position values starting right after the
highest Tier 0 position. This is a simple, defensible reading of
"manually positioned groups are never auto-reordered" -- not a claim
that a freshly-relevant engine-created group should be able to outrank
an old, stale Tier 0 group visually. Revisit once there's real usage to
judge it against, same spirit as every other "starting guess" constant
in this engine (SWITCH_WINDOW_MS, DEFAULT_HALF_LIFE_DAYS, etc).

**`mode=maintenance.MODE_DEEP_CLEAN` lifts the Tier 0 exemption
entirely** (CLAUDE.md's recorded deep-clean decision): every group (or,
below, every app) is treated as reorderable, `manually_positioned`/
`dock_manually_positioned` included -- "reordering" is explicitly one
of the things deep clean's opt-in makes fair game.

No separate shuffle-suppression logic is needed beyond this:
`last_focused_at` only ever moves forward (db.touch_group_last_focused
guards against it moving backwards), so the relative order between any
two non-Tier-0 groups whose `last_focused_at` hasn't changed since the
last run is time-invariant -- calling this on every organize run does
not reshuffle groups that haven't actually had new activity.

## Dock/taskbar ordering (§9.1)

Same algorithm, applied to `app`-kind targets instead of groups: "fully
reversible, same decay-based sort as tab groups. Manually-positioned
items are Tier 0 and never auto-moved." One simplification versus group
ordering -- an app IS the target being positioned, not a container of
other targets the way a group is, so `targets.last_seen` (already
maintained by every `upsert_target` call) is a real, direct recency
signal on its own; no derived `last_focused_at`-style tracking column
was needed the way groups required one.
"""

from __future__ import annotations

import sqlite3

from . import db, maintenance


def compute_group_order(conn: sqlite3.Connection, profile_id: str, mode: str = maintenance.MODE_BASIC) -> None:
    """Recomputes and persists `position` for every non-Tier-0 group (or,
    in deep clean mode, every group -- see the module docstring).
    Idempotent and safe to call on every organize run -- see the module
    docstring for why this doesn't move anything that hasn't changed.
    """
    groups = db.list_groups(conn, profile_id)

    if mode == maintenance.MODE_DEEP_CLEAN:
        tier0 = []
        rest = groups
    else:
        tier0 = [g for g in groups if g["manually_positioned"]]
        rest = [g for g in groups if not g["manually_positioned"]]

    max_tier0_position = max((g["position"] for g in tier0), default=-1)

    rest_sorted = sorted(rest, key=lambda g: (-(g["last_focused_at"] or 0), g["created_at"]))

    for offset, group in enumerate(rest_sorted):
        new_position = max_tier0_position + 1 + offset
        if group["position"] != new_position:
            db.update_group_position(conn, profile_id, group["id"], new_position)


def compute_dock_order(conn: sqlite3.Connection, profile_id: str, mode: str = maintenance.MODE_BASIC) -> None:
    """SPEC.md §9.1 -- see the module docstring's "Dock/taskbar
    ordering" section for the reasoning. Recomputes and persists
    `dock_position` for every non-Tier-0 `app` target (or, in deep clean
    mode, every app target).
    """
    rows = conn.execute(
        "SELECT id, dock_position, dock_manually_positioned, last_seen FROM targets "
        "WHERE profile_id = ? AND kind = 'app'",
        (profile_id,),
    ).fetchall()

    if mode == maintenance.MODE_DEEP_CLEAN:
        tier0 = []
        rest = rows
    else:
        tier0 = [r for r in rows if r[2]]
        rest = [r for r in rows if not r[2]]

    max_tier0_position = max((r[1] for r in tier0), default=-1)
    # last_seen descending, id as a deterministic tiebreak.
    rest_sorted = sorted(rest, key=lambda r: (-r[3], r[0]))

    for offset, row in enumerate(rest_sorted):
        target_id, current_position = row[0], row[1]
        new_position = max_tier0_position + 1 + offset
        if current_position != new_position:
            conn.execute(
                "UPDATE targets SET dock_position = ? WHERE profile_id = ? AND id = ?",
                (new_position, profile_id, target_id),
            )
    conn.commit()


def dock_order(conn: sqlite3.Connection, profile_id: str) -> list[str]:
    """The current computed order -- call compute_dock_order first if
    the caller needs this to reflect the latest activity."""
    rows = conn.execute(
        "SELECT id FROM targets WHERE profile_id = ? AND kind = 'app' ORDER BY dock_position ASC, id ASC",
        (profile_id,),
    ).fetchall()
    return [r[0] for r in rows]
