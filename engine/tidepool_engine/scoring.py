"""SPEC.md §5.3: decay and reinforcement scoring.

Design decision, explicitly OPEN in SPEC.md ("pick something simple to
start... don't over-engineer this before there's data to tune against"):
a target's score is computed *purely* from its events history at query
time -- sum, over every focus event ever logged for it (raw + rolled-up),
of that event's reinforcement contribution decayed from when it happened
to now. There's no separate mutable "current score" column anywhere.

This was chosen over an incrementally-updated stored score for a
concrete reason: decay composes correctly and for free this way (each
event's contribution just decays independently), it can't drift out of
sync with the events it's derived from, and it needs no migration to the
schema. The tradeoff is summing over history on every read rather than
O(1) lookup -- acceptable per the migration doc's own framing of this
workload ("graph traversal and score arithmetic over rows already in
SQLite, not numerically heavy computation"), and the 30-day rollup job
(§4.2) already bounds how much raw history exists to sum over.
"""

from __future__ import annotations

import math
import sqlite3
from typing import Optional

from .db import DAY_MS

# A week of no activity roughly halves a target's score. Explicitly a
# starting guess per SPEC.md §5.3, not a measured value -- easy to
# re-tune later since it's a single constant, not baked into stored data.
DEFAULT_HALF_LIFE_DAYS = 7.0


def _lambda_per_ms(half_life_days: float) -> float:
    return math.log(2) / (half_life_days * DAY_MS)


def decay_factor(elapsed_ms: float, half_life_days: float = DEFAULT_HALF_LIFE_DAYS) -> float:
    """SPEC.md §5.3: "interest score falls off exponentially with time
    since last focus." elapsed_ms is time since the event being decayed;
    a negative value (an event timestamped in the future, e.g. clock
    skew) is clamped to 0 elapsed rather than producing a >1 factor.
    """
    elapsed_ms = max(elapsed_ms, 0)
    return math.exp(-_lambda_per_ms(half_life_days) * elapsed_ms)


def reinforcement_increment(duration_ms: float) -> float:
    """SPEC.md §5.3: "revisits push score back up, weighted by focus
    duration (a 4-hour focus session reinforces more than a 3-second
    glance)." Log-scaled so a single very long session doesn't
    permanently dominate a target's score relative to many shorter,
    genuine revisits -- diminishing returns on duration, not zero
    returns.
    """
    seconds = max(duration_ms, 0) / 1000.0
    return math.log1p(seconds)


def target_score(
    conn: sqlite3.Connection,
    profile_id: str,
    target_id: str,
    now_ms: int,
    half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
) -> float:
    """Current decay-and-reinforcement score for one target, per
    SPEC.md §5.3. Sums contributions from both raw `events` (last 30
    days, per the §4.2 retention window) and `event_daily_rollups`
    (older, aggregated) -- a target with a long history doesn't lose its
    accumulated score just because the raw rows behind it got rolled up.
    """
    total = 0.0

    raw_rows = conn.execute(
        "SELECT ts, duration_ms FROM events WHERE profile_id = ? AND target_id = ? AND kind = 'focus'",
        (profile_id, target_id),
    ).fetchall()
    for ts, duration_ms in raw_rows:
        total += reinforcement_increment(duration_ms or 0) * decay_factor(now_ms - ts, half_life_days)

    rollup_rows = conn.execute(
        "SELECT day, focus_ms FROM event_daily_rollups WHERE profile_id = ? AND target_id = ?",
        (profile_id, target_id),
    ).fetchall()
    for day, focus_ms in rollup_rows:
        # Positioned at day's end -- individual visit timestamps within
        # the day were lost when it was rolled up (§4.2), so this is a
        # deliberate approximation, not a precise per-visit sum.
        day_end_ms = (day + 1) * DAY_MS
        total += reinforcement_increment(focus_ms or 0) * decay_factor(now_ms - day_end_ms, half_life_days)

    return total


def total_focus_ms(conn: sqlite3.Connection, profile_id: str, target_id: str) -> int:
    """Real, undecayed total focus duration for one target -- the same
    two data sources `target_score` reads (raw `events` + already-rolled-
    up `event_daily_rollups`), just summed as literal milliseconds
    instead of log-scaled and decayed. This is a real clock-time total,
    not an engagement score -- `time_share` below needs literal time to
    make a literal "percent of your time" claim honest.
    """
    raw = conn.execute(
        "SELECT COALESCE(SUM(duration_ms), 0) FROM events WHERE profile_id = ? AND target_id = ? AND kind = 'focus'",
        (profile_id, target_id),
    ).fetchone()[0]
    rolled_up = conn.execute(
        "SELECT COALESCE(SUM(focus_ms), 0) FROM event_daily_rollups WHERE profile_id = ? AND target_id = ?",
        (profile_id, target_id),
    ).fetchone()[0]
    return raw + rolled_up


def time_share(conn: sqlite3.Connection, profile_id: str, target_id: str) -> Optional[float]:
    """This target's share (0.0-1.0) of the profile's total recorded
    focus time across *every* target it has ever tracked -- tabs, apps,
    and files together, not just other tabs -- "what percent of your
    time was spent here versus everything else," meant for a per-tab
    hover popup (a product idea from this session, not from SPEC.md).
    Deliberately a literal ratio of real clock-time totals, not a
    decayed engagement score like `target_score` -- decaying a "percent
    of your time" claim would make it stop being literally true.

    Returns `None`, not `0.0`, if the profile has no recorded focus time
    at all yet (would otherwise divide by zero) -- honest "no data" for
    a brand-new profile rather than a fabricated 0%.
    """
    target_total = total_focus_ms(conn, profile_id, target_id)
    profile_total = conn.execute(
        """
        SELECT
            (SELECT COALESCE(SUM(duration_ms), 0) FROM events WHERE profile_id = ? AND kind = 'focus')
            + (SELECT COALESCE(SUM(focus_ms), 0) FROM event_daily_rollups WHERE profile_id = ?)
        """,
        (profile_id, profile_id),
    ).fetchone()[0]
    if profile_total == 0:
        return None
    return target_total / profile_total


def explain_last_focus(conn: sqlite3.Connection, profile_id: str, target_id: str, now_ms: int) -> str:
    """SPEC.md §5.3: "Every recommendation must be explainable in one
    sentence from these numbers." This is the simplest true statement
    derivable from data already on hand -- `rundown.py`/`observations.py`
    (§8) are both built now and this is exactly what `maintenance.py`'s
    dead-weight entries use as their explanation, but the fuller "no
    co-occurrence with your active cluster" style detail was never added
    to this specific function. That enrichment (reading
    `graph.edges_for_target` to name the missing cluster) is still a
    real, separate gap, independent of whether the calling modules exist.
    """
    row = conn.execute(
        "SELECT last_seen FROM targets WHERE profile_id = ? AND id = ?",
        (profile_id, target_id),
    ).fetchone()
    if row is None:
        return "no record of this target"

    (last_seen,) = row
    days = (now_ms - last_seen) / DAY_MS
    if days < 1:
        return "focused within the last day"
    return f"no focus in {days:.0f} days"
