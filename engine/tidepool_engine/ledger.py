"""SPEC.md §8.4: the learned-about-you ledger -- "a first-class screen
listing everything the system has inferred/learned about the user's
preferences in plain language, each line individually deletable... the
single most persuasive artifact in the product... it also solves the
trust problem of silent learning."

**Scope: generalizable rules and profile-level adaptive behavior, not
every individual Tier 0 correction.** A tab the user pinned or dragged
into a group is already visible to them directly (it's just sitting
there, correctly placed) -- the genuinely *invisible* effects worth
surfacing are the ones that silently shape *future, not-yet-seen*
behavior: a domain rule that will auto-group a tab that doesn't exist
yet, a closure preference that will suppress a suggestion that hasn't
happened yet, or a threshold that's quietly different for this profile
than the shared default. Those are what "solves the trust problem of
silent learning" is actually about. Listing every individually pinned
or manually-grouped tab would turn "provable in three seconds" into an
unreadable dump instead -- a deliberate exclusion, not an oversight;
revisit if it turns out users want that level of detail too.

Four entry kinds, each independently deletable via `delete_ledger_entry`:

- `domain_group` -- a `rules.py` domain-group rule (from a `moved_tab`
  correction that generalized). Deleting it removes the rule; it does
  not touch any tab already placed by it.
- `domain_closure` -- a `rules.py` closure preference. Only `"protect"`
  entries are ever shown -- `"suggest"` is deliberately not user-facing
  at all (see rules.py's UI-exposure decision), so it never appears
  here regardless of whether one exists.
- `group_position` / `group_color` -- a *correction* to an engine-created
  group's position or color (`groups.source = 'engine'` and the
  corresponding `manually_*` flag set). Deliberately excludes Tier 0
  bootstrap groups (`source = 'user'`) -- capturing a group the user
  already built in Chrome isn't the engine *inferring* anything, it's
  just recording what was already true, so it doesn't belong in a
  ledger of things the system learned.
- `reorder_threshold` / `reopen_bookmark_threshold` -- only shown once
  a profile's adaptive threshold (`rules.py`'s reorder-freeze,
  `observations.py`'s reopen-bookmark threshold) has actually diverged
  from the shared default. Deleting one resets the underlying counter
  to 0, handing the profile back the default behavior.
"""

from __future__ import annotations

from typing import Any

import sqlite3

from . import db, observations, rules


def build_ledger(conn: sqlite3.Connection, profile_id: str) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []

    groups_by_id = {g["id"]: g for g in db.list_groups(conn, profile_id)}

    for rule in db.list_rules(conn, profile_id, kind="domain_group"):
        group = groups_by_id.get(rule["action"])
        group_name = group["name"] if group else rule["action"]
        entries.append(
            {
                "id": f"domain_group:{rule['pattern']}",
                "kind": "domain_group",
                "description": f'Tabs from {rule["pattern"]} go into your "{group_name}" group.',
            }
        )

    for rule in db.list_rules(conn, profile_id, kind="domain_closure"):
        # "suggest" is deliberately never user-facing (rules.py's
        # UI-exposure decision) -- skip it even if one exists, e.g. set
        # programmatically rather than through any UI action.
        if rule["action"] != "protect":
            continue
        entries.append(
            {
                "id": f"domain_closure:{rule['pattern']}",
                "kind": "domain_closure",
                "description": f"Tabs from {rule['pattern']} won't be suggested for closure.",
            }
        )

    for group in groups_by_id.values():
        if group["source"] != "engine":
            continue
        if group["manually_positioned"]:
            entries.append(
                {
                    "id": f"group_position:{group['id']}",
                    "kind": "group_position",
                    "description": f'You moved "{group["name"]}" -- its position won\'t be auto-adjusted anymore.',
                }
            )
        if group["manually_colored"]:
            entries.append(
                {
                    "id": f"group_color:{group['id']}",
                    "kind": "group_color",
                    "description": f'You recolored "{group["name"]}" -- its color won\'t be auto-changed anymore.',
                }
            )

    profile_row = conn.execute(
        "SELECT reorder_correction_total, reopen_bookmark_decline_count FROM profiles WHERE id = ?", (profile_id,)
    ).fetchone()
    if profile_row:
        reorder_total, decline_count = profile_row
        if reorder_total > rules.FREQUENT_REORGANIZER_THRESHOLD:
            entries.append(
                {
                    "id": "reorder_threshold",
                    "kind": "reorder_threshold",
                    "description": (
                        f"Because you've reordered groups {reorder_total} times, a new position now needs "
                        f"{rules.FREQUENT_FREEZE_DRAGS} drags to stick instead of {rules.INFREQUENT_FREEZE_DRAGS}."
                    ),
                }
            )
        if decline_count > 0:
            threshold = observations.REOPEN_COUNT_THRESHOLD + decline_count * observations.DECLINE_THRESHOLD_STEP
            entries.append(
                {
                    "id": "reopen_bookmark_threshold",
                    "kind": "reopen_bookmark_threshold",
                    "description": (
                        f"Because you've dismissed {decline_count} reopen suggestion(s), tabs now need to be "
                        f"reopened {threshold} times before being suggested again, instead of the default "
                        f"{observations.REOPEN_COUNT_THRESHOLD}."
                    ),
                }
            )

    return entries


def delete_ledger_entry(conn: sqlite3.Connection, profile_id: str, entry_id: str) -> dict[str, Any]:
    if ":" in entry_id:
        kind, _, value = entry_id.partition(":")
    else:
        kind, value = entry_id, None

    if kind == "domain_group":
        db.delete_rule(conn, profile_id, "domain_group", value)
    elif kind == "domain_closure":
        db.delete_rule(conn, profile_id, "domain_closure", value)
    elif kind == "group_position":
        # Clears only the Tier 0 flag -- deliberately not routed through
        # db.update_group_position, which always overwrites `position`
        # itself; this must leave the group exactly where it currently
        # sits; ordering.py's next run decides where it goes from here.
        conn.execute(
            "UPDATE groups SET manually_positioned = 0 WHERE profile_id = ? AND id = ?", (profile_id, value)
        )
        conn.commit()
    elif kind == "group_color":
        # Same reasoning as group_position -- clears only the Tier 0
        # flag, leaves the actual current color untouched (not routed
        # through db.update_group_color, which would blank it to NULL).
        conn.execute(
            "UPDATE groups SET manually_colored = 0 WHERE profile_id = ? AND id = ?", (profile_id, value)
        )
        conn.commit()
    elif kind == "reorder_threshold":
        conn.execute("UPDATE profiles SET reorder_correction_total = 0 WHERE id = ?", (profile_id,))
        conn.commit()
    elif kind == "reopen_bookmark_threshold":
        conn.execute("UPDATE profiles SET reopen_bookmark_decline_count = 0 WHERE id = ?", (profile_id,))
        conn.commit()
    else:
        return {"type": "error", "message": f"unknown ledger entry: {entry_id}"}

    return {"type": "ack"}
