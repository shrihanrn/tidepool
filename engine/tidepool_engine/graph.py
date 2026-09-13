"""SPEC.md §5.2: the co-occurrence graph. This is the core differentiator
called out in the spec -- nodes are targets (tabs, apps, files, one graph
not separate ones merged later), edges are how often you switch between
two of them within a short time window, reinforced on each occurrence,
decayed over time.

This module owns writing to the `edges` table. Nothing else should.

Design note on incremental vs. batch: this updates one edge per real
focus transition, as it happens (called from bridge.py's handle_event),
rather than periodically recomputing the whole graph from scratch. The
original brief's stack notes describe the co-occurrence graph exactly
this way ("cached per URL, pay once" / never recompute the whole graph)
-- this mirrors that intent for the Python port.
"""

from __future__ import annotations

import sqlite3
from typing import Optional

from .scoring import DEFAULT_HALF_LIFE_DAYS, decay_factor

# "Within a short time window" (SPEC.md §5.2) -- how close together two
# focus events have to be to count as "switching between them" rather
# than two unrelated things that happened to occur on the same profile
# hours apart. SPEC.md §5.3 explicitly says to pick something simple to
# start and tune empirically once real usage data exists -- this is
# that starting guess, not a measured value.
SWITCH_WINDOW_MS = 5 * 60 * 1000  # 5 minutes


def _canonical_pair(a_id: str, b_id: str) -> tuple[str, str]:
    """`edges` is one row per *unordered* pair (see the schema comment in
    SPEC.md §4.1) -- switching A->B and B->A must land on the same row,
    not create two. Sorting the ids gives a stable, order-independent key.
    """
    return (a_id, b_id) if a_id <= b_id else (b_id, a_id)


def reinforce_edge(
    conn: sqlite3.Connection, profile_id: str, a_id: str, b_id: str, ts: int, weight_delta: float
) -> None:
    """Bumps the edge between two targets. A target never gets an edge to
    itself -- callers should already guard against a_id == b_id, but this
    is a no-op in that case regardless, as a second line of defense.
    """
    if a_id == b_id:
        return

    canonical_a, canonical_b = _canonical_pair(a_id, b_id)
    conn.execute(
        """
        INSERT INTO edges (profile_id, a_id, b_id, weight, last_reinforced)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(profile_id, a_id, b_id)
        DO UPDATE SET
            weight = weight + excluded.weight,
            last_reinforced = excluded.last_reinforced
        """,
        (profile_id, canonical_a, canonical_b, weight_delta, ts),
    )
    conn.commit()


def record_transition(
    conn: sqlite3.Connection,
    profile_id: str,
    target_id: str,
    ts: int,
    event_id: int,
    reinforcement: float,
) -> Optional[tuple[str, str]]:
    """Call this after inserting a `focus` event. Looks up the focus event
    immediately before this one (by insertion order, not just timestamp --
    see the docstring on db.insert_event for why) for the same profile,
    and if it's within SWITCH_WINDOW_MS and a different target, reinforces
    the edge between them.

    Returns the (a_id, b_id) canonical pair that was reinforced, or None
    if nothing was (too far apart in time, same target, or no prior focus
    event exists yet for this profile).
    """
    row = conn.execute(
        """
        SELECT target_id, ts FROM events
        WHERE profile_id = ? AND kind = 'focus' AND id < ?
        ORDER BY id DESC LIMIT 1
        """,
        (profile_id, event_id),
    ).fetchone()

    if row is None:
        return None

    prev_target_id, prev_ts = row
    if prev_target_id == target_id:
        return None
    if ts - prev_ts > SWITCH_WINDOW_MS:
        return None

    reinforce_edge(conn, profile_id, prev_target_id, target_id, ts, reinforcement)
    return _canonical_pair(prev_target_id, target_id)


def edges_for_target(
    conn: sqlite3.Connection,
    profile_id: str,
    target_id: str,
    now_ms: int,
    half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
) -> list[tuple[str, float]]:
    """The given target's neighbors and their current (decayed) edge
    weights, strongest first. The primitive `clustering.py`,
    `maintenance.py`, `rules.py`'s gap-filler, and `observations.py`'s
    context-split detection all read from (SPEC.md §5.1, §5.3) --
    spreading activation specifically (boosting a whole active
    cluster's scores together) is the one piece of §5.3 still not built
    on top of this.
    """
    rows = conn.execute(
        """
        SELECT a_id, b_id, weight, last_reinforced FROM edges
        WHERE profile_id = ? AND (a_id = ? OR b_id = ?)
        """,
        (profile_id, target_id, target_id),
    ).fetchall()

    results = []
    for a_id, b_id, weight, last_reinforced in rows:
        other = b_id if a_id == target_id else a_id
        effective = weight * decay_factor(now_ms - last_reinforced, half_life_days)
        results.append((other, effective))

    results.sort(key=lambda pair: pair[1], reverse=True)
    return results
