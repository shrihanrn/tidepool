"""SPEC.md §5.6: group ordering, learned rather than manually dragged.

- Most recently focused group -> leftmost.
- Stable/inactive groups don't shuffle position on every run (preserves
  spatial muscle memory).
- Manually repositioned groups are Tier 0 -- never auto-reordered again.
- Decaying groups drift toward the end/right over time.

Design decision, since §5.6 doesn't spell out how a frozen Tier 0
position and a live recency ranking coexist: Tier 0 groups keep their
existing relative order among themselves and always sit ahead of every
non-Tier-0 group -- their `position` values are never touched by this
module, full stop. Non-Tier-0 groups are recency-ranked among
themselves (`last_focused_at` descending; never-focused groups sort
last, tie-broken by `created_at` for determinism) and packed into
position values starting right after the highest Tier 0 position. This
is a simple, defensible reading of "manually positioned groups are
never auto-reordered" -- not a claim that a freshly-relevant
engine-created group should be able to outrank an old, stale Tier 0
group visually. Revisit once there's real usage to judge it against,
same spirit as every other "starting guess" constant in this engine
(SWITCH_WINDOW_MS, DEFAULT_HALF_LIFE_DAYS, etc).

No separate shuffle-suppression logic is needed beyond this:
`last_focused_at` only ever moves forward (db.touch_group_last_focused
guards against it moving backwards), so the relative order between any
two non-Tier-0 groups whose `last_focused_at` hasn't changed since the
last run is time-invariant -- calling this on every organize run does
not reshuffle groups that haven't actually had new activity.
"""

from __future__ import annotations

import sqlite3

from . import db


def compute_group_order(conn: sqlite3.Connection, profile_id: str) -> None:
    """Recomputes and persists `position` for every non-Tier-0 group.
    Idempotent and safe to call on every organize run -- see the module
    docstring for why this doesn't move anything that hasn't changed.
    """
    groups = db.list_groups(conn, profile_id)

    tier0 = [g for g in groups if g["manually_positioned"]]
    rest = [g for g in groups if not g["manually_positioned"]]

    max_tier0_position = max((g["position"] for g in tier0), default=-1)

    rest_sorted = sorted(rest, key=lambda g: (-(g["last_focused_at"] or 0), g["created_at"]))

    for offset, group in enumerate(rest_sorted):
        new_position = max_tier0_position + 1 + offset
        if group["position"] != new_position:
            db.update_group_position(conn, profile_id, group["id"], new_position)
