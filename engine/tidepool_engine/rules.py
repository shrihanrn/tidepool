"""SPEC.md §5.1 Tier 1: domain rules and learned rules from corrections.

Two distinct things live here, and they work differently on purpose:

- **Corrections become durable state immediately** (`record_correction`).
  A moved tab and a recolored group take effect right away and are
  protected from being auto-changed again (the `manually_*` flags) --
  this is "it works from the first correction," not something that
  needs to be seen twice. A reordered group is the one exception --
  see `_freeze_threshold` below.
- **Domain rules are read-only gap-fillers** (`apply_domain_rule_if_gap`).
  Per the content-is-a-gap-filler decision recorded in CLAUDE.md (a
  deliberate reading *against* SPEC.md §5.1's literal tier-authority
  ordering), a domain rule only ever applies to a target with no real
  co-occurrence signal yet. The moment real behavioral signal exists for
  that target, this is never consulted again -- behavior always wins.

**Closure preference (`domain_closure`) is the same "corrections become
rules" idea, extended to `maintenance.py`'s dead-weight/quick-lookup
recommendations rather than grouping.** Two different users can have the
identical behavioral signature -- a tab used in a short burst every few
weeks (a recurring grocery order, say) -- and genuinely want opposite
treatment: one wants it left alone/organized, the other wants it flagged
for closure between uses the moment it goes quiet. No global heuristic
can resolve that correctly for both people; there's no way to guess it
right on the first try. What's actually achievable is remembering what
a *specific* user says once a recommendation was wrong (or once they've
told the app their preference for a domain) and applying it from then
on -- `set_closure_preference` persists that as a `domain_closure` rule
(`"suggest"` forces quick-lookup/dead-weight eligibility regardless of
visit count; `"protect"` exempts the domain from both entirely, the
same shape as pinned but per-domain and per-user rather than per-tab
and universal), and `maintenance.py` consults it before falling back to
the shared default thresholds. Like every other correction type here,
nothing in the extension sends this yet -- there's no rundown UI to
express the preference from.

**UI-exposure decision: only `"protect"` should ever become a
user-facing action.** It fits this file's existing pattern -- a
one-tap reaction to something already on screen, no configuration --
the same way `moved_tab`/`recolored_group`/`reordered_group` all
piggyback on an action the user was already taking rather than asking
for upfront setup. `"suggest"` has no equivalent natural trigger, and
exposing it would mean a dedicated preferences toggle -- real
configuration work that cuts against "the user should do as little as
possible." `"suggest"` stays real and callable (useful to set
programmatically later), just not something a person ever sees a
button for; if a case for it turns out to matter broadly, retune the
shared default thresholds instead (see CLAUDE.md).
"""

from __future__ import annotations

import sqlite3
from typing import Any, Optional

from . import db, graph

# SPEC.md §5.6 literally says a group's position freezes into a
# permanent (Tier 0) rule after the user drags it "twice" -- one fixed
# number for every user. That doesn't distinguish someone who almost
# never touches group order (for whom a single drag is a strong,
# deliberate signal) from someone who's constantly reorganizing (for
# whom any one drag is weaker evidence of a lasting preference, more
# likely mid-exploration). Instead the threshold is sized per profile,
# from that profile's own reorder_correction_total: a user who reorders
# more than FREQUENT_REORGANIZER_THRESHOLD times total is treated as a
# "frequent reorganizer" and needs FREQUENT_FREEZE_DRAGS on a given
# group before it freezes; everyone else gets INFREQUENT_FREEZE_DRAGS.
# Two buckets, not a continuous model -- a starting guess in the same
# spirit as every other constant in this engine (SWITCH_WINDOW_MS,
# DEFAULT_HALF_LIFE_DAYS, ...), picked to be simple and testable rather
# than tuned against real usage, which doesn't exist yet.
FREQUENT_REORGANIZER_THRESHOLD = 5
INFREQUENT_FREEZE_DRAGS = 1
FREQUENT_FREEZE_DRAGS = 2


def _freeze_threshold(profile_reorder_total: int) -> int:
    if profile_reorder_total > FREQUENT_REORGANIZER_THRESHOLD:
        return FREQUENT_FREEZE_DRAGS
    return INFREQUENT_FREEZE_DRAGS


CLOSURE_PREFERENCES = {"suggest", "protect"}


def record_correction(conn: sqlite3.Connection, profile_id: str, message: dict[str, Any]) -> dict[str, Any]:
    action = message.get("action")

    if action == "moved_tab":
        return _record_moved_tab(conn, profile_id, message)
    if action == "recolored_group":
        return _record_recolored_group(conn, profile_id, message)
    if action == "reordered_group":
        return _record_reordered_group(conn, profile_id, message)
    if action == "set_closure_preference":
        return _record_set_closure_preference(conn, profile_id, message)

    return {"type": "error", "message": f"unknown correction action: {action}"}


def _record_moved_tab(conn: sqlite3.Connection, profile_id: str, message: dict[str, Any]) -> dict[str, Any]:
    target_id = message.get("target_id")
    to_group = message.get("to_group")
    if not target_id or not to_group:
        return {"type": "error", "message": "moved_tab correction needs target_id and to_group"}

    db.set_target_group(conn, profile_id, target_id, to_group, manually_grouped=True)

    # Generalizes this one correction into a gap-filler default for
    # *future* tabs from the same domain -- see apply_domain_rule_if_gap.
    # Not every target has a domain (apps/files don't), in which case
    # there's nothing generalizable and only the direct effect applies.
    row = conn.execute(
        "SELECT domain FROM targets WHERE profile_id = ? AND id = ?", (profile_id, target_id)
    ).fetchone()
    domain = row[0] if row else None
    if domain:
        db.upsert_rule(conn, profile_id, kind="domain_group", pattern=domain, action=to_group, source="correction")

    return {"type": "ack"}


def _record_recolored_group(conn: sqlite3.Connection, profile_id: str, message: dict[str, Any]) -> dict[str, Any]:
    group_id = message.get("group_id")
    color = message.get("color")
    if not group_id or not color:
        return {"type": "error", "message": "recolored_group correction needs group_id and color"}

    # No separate `rules` row needed here -- unlike a domain pattern,
    # which needs to generalize to tabs that don't exist yet, a group is
    # already a persistent row of its own. The correction just updates it
    # directly and flips manually_colored so it's never auto-changed again.
    db.update_group_color(conn, profile_id, group_id, color, manually_colored=True)
    return {"type": "ack"}


def _record_reordered_group(conn: sqlite3.Connection, profile_id: str, message: dict[str, Any]) -> dict[str, Any]:
    """The position itself always takes effect immediately -- Chrome
    already shows it there, the engine has no reason to fight that.
    Whether it also *freezes* (manually_positioned=True, never touched
    by ordering.py again) depends on this specific group's drag count
    against this user's own adaptive threshold -- see _freeze_threshold.
    Below threshold, manually_positioned is passed as None (db.py's
    "leave the existing flag untouched" convention), so a still-learning
    group stays eligible for ordering.py's recency-based reordering
    until the user has shown enough intent to lock it.
    """
    group_id = message.get("group_id")
    position = message.get("position")
    if not group_id or position is None:
        return {"type": "error", "message": "reordered_group correction needs group_id and position"}

    group_drag_count = db.increment_group_reorder_count(conn, profile_id, group_id)
    profile_drag_total = db.increment_profile_reorder_total(conn, profile_id)
    should_freeze = group_drag_count >= _freeze_threshold(profile_drag_total)

    db.update_group_position(
        conn, profile_id, group_id, position, manually_positioned=True if should_freeze else None
    )
    return {"type": "ack", "frozen": should_freeze}


def _record_set_closure_preference(conn: sqlite3.Connection, profile_id: str, message: dict[str, Any]) -> dict[str, Any]:
    domain = message.get("domain")
    preference = message.get("preference")
    if not domain or preference not in CLOSURE_PREFERENCES:
        return {
            "type": "error",
            "message": f"set_closure_preference correction needs domain and preference in {sorted(CLOSURE_PREFERENCES)}",
        }
    db.upsert_rule(conn, profile_id, kind="domain_closure", pattern=domain, action=preference, source="correction")
    return {"type": "ack"}


def closure_preference_for_domain(conn: sqlite3.Connection, profile_id: str, domain: Optional[str]) -> Optional[str]:
    """Returns `"suggest"`, `"protect"`, or `None` (no preference set,
    caller falls back to the shared default thresholds in
    `maintenance.py`). Unlike `apply_domain_rule_if_gap`, this is never
    disqualified by existing co-occurrence signal -- a closure preference
    is about whether to *recommend closing*, not about placement, so
    behavioral signal elsewhere doesn't make it stale the way it does for
    the grouping gap-filler.
    """
    if domain is None:
        return None
    return db.find_rule(conn, profile_id, kind="domain_closure", pattern=domain)


def apply_domain_rule_if_gap(
    conn: sqlite3.Connection, profile_id: str, target_id: str, domain: Optional[str], now_ms: int
) -> Optional[str]:
    """Returns a suggested group_id from a learned domain rule -- but only
    if this target has no real co-occurrence signal yet. Any edge at all,
    regardless of how weak, counts as "real behavioral signal exists" and
    disqualifies the gap-filler; this is a starting rule, not a tuned
    threshold, consistent with how SWITCH_WINDOW_MS and
    DEFAULT_HALF_LIFE_DAYS were also picked simple-first.

    A pinned target is excluded outright, same reasoning as
    clustering.py's pinned exclusion: SPEC.md §5.1 says pinned is never
    overridden by anything, and its motivating incident is specifically
    an engine auto-assigning a pinned tab to a group.
    """
    if domain is None:
        return None
    if db.is_pinned(conn, profile_id, target_id):
        return None
    if graph.edges_for_target(conn, profile_id, target_id, now_ms):
        return None
    return db.find_rule(conn, profile_id, kind="domain_group", pattern=domain)
