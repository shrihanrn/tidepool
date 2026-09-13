"""SPEC.md §5.4/§5.6: `request_organize`, the entry point that ties
together everything the engine track has built so far into one plan the
extension can actually execute.

Order matters and is deliberate:

1. **Maintenance first** (`maintenance.maintain_groups`) -- SPEC.md §5.4
   is explicit that organize must re-examine *existing* group placements
   every run, not just handle new tabs: eviction/relocation of
   weak-at-home-strong-elsewhere targets, and ungrouping anything weak
   everywhere (split into `refiled`, left for step 2 to reconsider, and
   `quick_lookup`, a rundown closure candidate this plan does not act on
   -- see below). This runs before clustering specifically so a target
   maintenance just freed up is eligible to be picked up by clustering
   in the *same* organize call, rather than needing a second run.
2. **Clustering second** (`clustering.cluster_ungrouped_targets` +
   `apply_clusters`) -- forms new groups out of whatever is ungrouped at
   this point, including targets step 1 just refiled.
3. **Ordering last** (`ordering.compute_group_order` /
   `compute_dock_order`) -- positions are only meaningful once
   membership/activity has fully settled for this run.

`quick_lookup`, `dead_weight`, and `quit_candidates` are consent-gated
closure recommendations (SPEC.md §5.4/§9.1: both say "needs consent"),
not organize actions -- this plan does not include or act on them.
`rundown.py` is what surfaces those.

`dock_order` (SPEC.md §9.1) rides along in this same response --
`migration-python-engine.md`'s original bridge-2 sketch already
anticipated this field on `organize_plan`, just never implemented it.

**`mode`** (`maintenance.MODE_BASIC` default, or `maintenance.MODE_DEEP_CLEAN`)
threads through to `maintenance.maintain_groups` and both `ordering.py`
calls, per CLAUDE.md's recorded deep-clean decision -- narrowing Tier 0
to pinned-only for this one organize run, and (per later, explicit
product direction: deep clean should feel like a genuinely bigger
reorganization, not just "the locked things are now unlocked") scaling
`maintenance.py`'s weight thresholds down for the whole run too.
`clustering.py` needs no *mode* awareness of its own -- it only ever
operates on already-ungrouped targets, so most of deep clean's effect on
it is indirect (a target `maintain_groups` frees from a manually-grouped
placement becomes ordinary clustering input) -- but this function does
pass it a correspondingly scaled-down `min_edge_weight` in deep clean
mode, same reasoning as the maintenance thresholds: a weaker signal
should be more willing to form a new group, not just relocate an
existing one.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from . import clustering, db, maintenance, ordering


def _groups_with_members(conn: sqlite3.Connection, profile_id: str) -> list[dict[str, Any]]:
    """One query for group metadata (already position-ordered) plus one
    query for all grouped targets, joined in Python -- avoids an N+1
    per-group members query.

    Field is `target_ids`, not SPEC.md §7's literal `tab_ids` proposal --
    a group can hold app/file targets too (per the `targets` table's own
    `kind` column), and SPEC.md marks these exact field names as an
    explicitly open starting proposal to refine during implementation.
    """
    group_rows = db.list_groups(conn, profile_id)
    member_rows = conn.execute(
        "SELECT id, group_id FROM targets WHERE profile_id = ? AND group_id IS NOT NULL", (profile_id,)
    ).fetchall()

    members_by_group: dict[str, list[str]] = {}
    for target_id, group_id in member_rows:
        members_by_group.setdefault(group_id, []).append(target_id)

    return [
        {
            "id": row["id"],
            "name": row["name"],
            "color": row["color"],
            "position": row["position"],
            "target_ids": members_by_group.get(row["id"], []),
        }
        for row in group_rows
    ]


def build_organize_plan(
    conn: sqlite3.Connection, profile_id: str, now_ms: int, mode: str = maintenance.MODE_BASIC
) -> dict[str, Any]:
    if mode not in maintenance.VALID_MODES:
        raise ValueError(f"unknown organize mode: {mode!r}")

    maintenance_result = maintenance.maintain_groups(conn, profile_id, now_ms, mode=mode)

    # Deep clean scales the clustering threshold down the same way it
    # scales maintenance's weight thresholds down (maintenance.py's
    # module docstring) -- a weaker signal should also be more willing
    # to form a brand-new group out of ungrouped targets, not just
    # relocate/evict existing placements.
    min_edge_weight = clustering.MIN_CLUSTER_EDGE_WEIGHT
    if mode == maintenance.MODE_DEEP_CLEAN:
        min_edge_weight *= maintenance.DEEP_CLEAN_WEIGHT_SCALE
    cluster_proposals = clustering.cluster_ungrouped_targets(conn, profile_id, now_ms, min_edge_weight=min_edge_weight)
    clustering.apply_clusters(conn, profile_id, cluster_proposals)

    ordering.compute_group_order(conn, profile_id, mode=mode)
    ordering.compute_dock_order(conn, profile_id, mode=mode)

    return {
        "type": "organize_plan",
        "mode": mode,
        "groups": _groups_with_members(conn, profile_id),
        # SPEC.md §5.4: "every move made during organize gets reported as
        # a line in the rundown -- nothing happens invisibly." This is
        # that report for the current run; relocations are already
        # applied (maintain_groups is not a dry run).
        "evictions": maintenance_result["relocations"],
        "dock_order": ordering.dock_order(conn, profile_id),
    }
