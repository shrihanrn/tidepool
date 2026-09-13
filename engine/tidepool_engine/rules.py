"""SPEC.md §5.1 Tier 1: domain rules and learned rules from corrections.

Two distinct things live here, and they work differently on purpose:

- **Corrections become durable state immediately** (`record_correction`).
  A moved tab, a recolored group, a reordered group all take effect right
  away and are protected from being auto-changed again (the
  `manually_*` flags) -- this is "it works from the first correction,"
  not something that needs to be seen twice.
- **Domain rules are read-only gap-fillers** (`apply_domain_rule_if_gap`).
  Per the content-is-a-gap-filler decision recorded in CLAUDE.md (a
  deliberate reading *against* SPEC.md §5.1's literal tier-authority
  ordering), a domain rule only ever applies to a target with no real
  co-occurrence signal yet. The moment real behavioral signal exists for
  that target, this is never consulted again -- behavior always wins.
"""

from __future__ import annotations

import sqlite3
from typing import Any, Optional

from . import db, graph


def record_correction(conn: sqlite3.Connection, profile_id: str, message: dict[str, Any]) -> dict[str, Any]:
    action = message.get("action")

    if action == "moved_tab":
        return _record_moved_tab(conn, profile_id, message)
    if action == "recolored_group":
        return _record_recolored_group(conn, profile_id, message)
    if action == "reordered_group":
        return _record_reordered_group(conn, profile_id, message)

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
    group_id = message.get("group_id")
    position = message.get("position")
    if not group_id or position is None:
        return {"type": "error", "message": "reordered_group correction needs group_id and position"}

    db.update_group_position(conn, profile_id, group_id, position, manually_positioned=True)
    return {"type": "ack"}


def apply_domain_rule_if_gap(
    conn: sqlite3.Connection, profile_id: str, target_id: str, domain: Optional[str], now_ms: int
) -> Optional[str]:
    """Returns a suggested group_id from a learned domain rule -- but only
    if this target has no real co-occurrence signal yet. Any edge at all,
    regardless of how weak, counts as "real behavioral signal exists" and
    disqualifies the gap-filler; this is a starting rule, not a tuned
    threshold, consistent with how SWITCH_WINDOW_MS and
    DEFAULT_HALF_LIFE_DAYS were also picked simple-first.
    """
    if domain is None:
        return None
    if graph.edges_for_target(conn, profile_id, target_id, now_ms):
        return None
    return db.find_rule(conn, profile_id, kind="domain_group", pattern=domain)
