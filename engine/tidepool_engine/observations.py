"""SPEC.md §8: the proactive observation layer. Starting with §8.2 (the
reopen -> bookmark offer) specifically because SPEC.md calls it out as
the one to build first: "the first observation type most likely to
prove itself within days of install... everything else needs weeks of
accumulated history."

**Trigger requires all four SPEC.md §8.2 conditions, not just a high
reopen count** -- SPEC.md is explicit that a naive reopen-count-only
trigger "fires constantly and wrongly on things like an inbox." The
other three conditions are what filter an inbox (frequently reopened,
but *regularly* and *as part of your daily routine*) out from a
genuine "I keep hunting for this" pattern:

1. High reopen count over a meaningful span (`REOPEN_COUNT_THRESHOLD`,
   `MIN_SPAN_MS`).
2. Low co-occurrence with the user's regular clusters
   (`LOW_COOCCURRENCE_WEIGHT_MAX`, via `graph.edges_for_target`) --
   this is what actually excludes an inbox or calendar, which usually
   sits inside a dense daily-routine cluster.
3. Irregular spacing between opens (`IRREGULAR_GAP_MIN_CV`) -- measured
   as the coefficient of variation of inter-visit gaps. A daily habit
   has a low CV (gaps cluster around ~24h); something you keep
   re-finding by chance doesn't.
4. Not already bookmarked (`targets.bookmarked`) and not pinned (pinned
   is already Tier 0 with no decay-visibility carve-out, same reasoning
   as everywhere else pinned is excluded).

**`targets.bookmarked` only ever reflects our own accept action here,
not real Chrome bookmark state.** SPEC.md's schema has this column
from the start, but nothing syncs actual Chrome bookmarks into it (that
would need a new `chrome.bookmarks` API integration on the extension
side, mirroring `sync_groups`'s Tier 0 bootstrap pattern -- not built).
So condition 4 currently only prevents re-suggesting something the user
already accepted through this exact flow, not a genuinely
already-bookmarked page the user bookmarked independently. Stated
limitation, not a hidden one.

**On accept**: this function marks `targets.bookmarked = 1` as the
durable record. SPEC.md also says to "file it into the browser bookmark
folder matching the cluster it co-occurs with most" -- that's a real
Chrome action (`chrome.bookmarks.create`) the extension would have to
execute, same "engine decides, client executes" gap as `organize_plan`
never being executed yet. Nothing sends this trigger from the extension
either way (no observation-queue UI exists), so this is real, tested
engine-side state, waiting on that UI same as everything else here.

**On decline**: SPEC.md says "this is a correction -- feed it back into
the rule system so the threshold adjusts for similar future cases."
Implemented as a per-profile adaptive reopen-count threshold
(`profiles.reopen_bookmark_decline_count`), same "adaptive to this
profile's own history, not one fixed number for everyone" pattern as
`rules.py`'s per-user reorder-freeze threshold -- each decline raises
the bar for future candidates on this profile by
`DECLINE_THRESHOLD_STEP`.

**§8.3 context-split detection is the second observation type here.**
"Detects two dense, near-disconnected clusters in the graph... fire
conservatively... suggest once; if declined, don't re-suggest."
Deliberately reuses connected components (the same BFS primitive
`clustering.py` uses) rather than a separate community-detection
algorithm: two clusters found as *separate* connected components are
"near-disconnected" from each other by construction -- there is, by
definition, no edge between them above `CONTEXT_SPLIT_EDGE_WEIGHT`, or
they'd be the same component. "Dense" is approximated as
`MIN_CONTEXT_SIZE` members (a real cluster of daily activity, not an
incidental pair); "sustained over roughly a week" is checked by
requiring the *oldest* reinforcement among a component's internal
edges to be at least `MIN_SUSTAINED_SPAN_MS` old, so a pattern from one
busy afternoon can't qualify. "Suggest once" is read literally, not
"once per specific pair of clusters" (cluster membership drifts over
time, which would make a per-pair identity fragile to key on): at most
one `context_split` observation ever exists per profile, checked before
detection even runs, regardless of how it's resolved.
`resolve_observation` needs no special-cased accept/decline handling
for this kind -- v1 execution ("separate browser windows") is entirely
extension-side (`chrome.windows` + moving tab groups), so accepting
just means the client executes it; nothing here needs to change engine
state either way, unlike the reopen-bookmark flow's `bookmarked` flag.
"""

from __future__ import annotations

import json
import math
import sqlite3
import uuid
from collections import defaultdict, deque
from typing import Any, Optional

from . import db, graph, scoring

REOPEN_BOOKMARK_KIND = "reopen_bookmark_offer"

# All starting guesses, consistent with every other constant in this
# engine -- pick something simple, document it, tune once there's real
# usage to check against.
REOPEN_COUNT_THRESHOLD = 5
DECLINE_THRESHOLD_STEP = 2
# "Over a meaningful span, not just a handful of reopens on the same
# afternoon" -- a same-session flurry (5 quick reopens in one sitting)
# has a span of minutes, so this doesn't need to be long to exclude
# that case; it mostly just adds latency. Retuned 7 -> 3 days: SPEC.md
# calls this observation type out specifically as the one that should
# "prove itself within days of install," as opposed to "weeks" for
# every other type -- 7 days undercut that framing more than it needed
# to. Checked against a realistic bursty "hunting" pattern (quick,
# then a few days, then quick again) rather than assumed: it still
# clears IRREGULAR_GAP_MIN_CV comfortably even compressed into 3 days,
# so this isn't trading away the signal that actually matters.
MIN_SPAN_MS = 3 * db.DAY_MS
# Same scale as maintenance.py's HOME_WEIGHT_THRESHOLD -- "low"
# co-occurrence means this target isn't meaningfully tied to any
# existing cluster.
LOW_COOCCURRENCE_WEIGHT_MAX = 1.0
# Coefficient of variation (stddev / mean) of inter-visit gaps. A daily
# habit's gaps cluster tightly around ~24h (low CV); irregular
# "hunting" behavior has gaps all over the place (high CV). Checked
# this isn't secretly unreachable at realistic gap counts the same way
# maintenance.py's dead-weight thresholds once were -- a genuinely
# bursty 4-gap pattern clears 0.5 with room to spare, not just barely.
IRREGULAR_GAP_MIN_CV = 0.5
# Need at least this many gaps (one more visit) to compute a CV that
# means anything at all. Not just a formality: `visits` (db.visit_count)
# includes rolled-up history older than rollup.RETENTION_DAYS (30 days),
# but this function only ever reads raw `events` rows, which the
# rollup job deletes past that same window. A target with plenty of
# old, rolled-up visits and only 1-2 recent raw ones could clear
# REOPEN_COUNT_THRESHOLD on total count while having too few *raw*
# gaps to say anything about irregularity -- this guard is what catches
# that case, not a redundant restatement of the count threshold above.
MIN_GAPS_FOR_IRREGULARITY = 2

CONTEXT_SPLIT_KIND = "context_split"
# Same scale as clustering.py's MIN_CLUSTER_EDGE_WEIGHT -- "connected
# enough to be the same context." A separate constant, not a shared
# import, since the two thresholds answer different questions (is this
# pair related enough to group vs. is this pair related enough to be
# part of the same broad context) and may need to diverge once there's
# real usage to tune either against.
CONTEXT_SPLIT_EDGE_WEIGHT = 1.0
# "Two dense clusters" -- a real context of daily activity, not an
# incidental pair of co-occurring tabs. Starting guess.
MIN_CONTEXT_SIZE = 5
# "Sustained over roughly a week, not a one-off pattern" -- the oldest
# reinforcement among a component's internal edges must be at least
# this old.
MIN_SUSTAINED_SPAN_MS = 7 * db.DAY_MS


def _inter_visit_gaps_ms(conn: sqlite3.Connection, profile_id: str, target_id: str) -> list[int]:
    rows = conn.execute(
        "SELECT ts FROM events WHERE profile_id = ? AND target_id = ? AND kind = 'focus' ORDER BY ts",
        (profile_id, target_id),
    ).fetchall()
    timestamps = [r[0] for r in rows]
    return [b - a for a, b in zip(timestamps, timestamps[1:])]


def _coefficient_of_variation(values: list[int]) -> float:
    mean = sum(values) / len(values)
    if mean == 0:
        return 0.0
    variance = sum((v - mean) ** 2 for v in values) / len(values)
    return math.sqrt(variance) / mean


def _reopen_count_threshold(conn: sqlite3.Connection, profile_id: str) -> int:
    declines = db.reopen_bookmark_decline_count(conn, profile_id)
    return REOPEN_COUNT_THRESHOLD + declines * DECLINE_THRESHOLD_STEP


def find_reopen_bookmark_candidates(conn: sqlite3.Connection, profile_id: str, now_ms: int) -> list[dict[str, Any]]:
    """Pure read -- see module docstring for the four conditions. Returns
    candidates with a one-sentence explanation, per SPEC.md's own
    explainability constraint (§5.3: "every recommendation must be
    explainable in one sentence").
    """
    threshold = _reopen_count_threshold(conn, profile_id)

    rows = conn.execute(
        "SELECT id FROM targets WHERE profile_id = ? AND kind = 'tab' AND pinned = 0 AND bookmarked = 0",
        (profile_id,),
    ).fetchall()

    candidates = []
    for (target_id,) in rows:
        visits = db.visit_count(conn, profile_id, target_id)
        if visits < threshold:
            continue

        gaps = _inter_visit_gaps_ms(conn, profile_id, target_id)
        if len(gaps) < MIN_GAPS_FOR_IRREGULARITY:
            continue
        if sum(gaps) < MIN_SPAN_MS:
            continue

        cv = _coefficient_of_variation(gaps)
        if cv < IRREGULAR_GAP_MIN_CV:
            continue

        cooccurrence_total = sum(weight for _, weight in graph.edges_for_target(conn, profile_id, target_id, now_ms))
        if cooccurrence_total >= LOW_COOCCURRENCE_WEIGHT_MAX:
            continue

        candidates.append(
            {
                "target_id": target_id,
                "visits": visits,
                "explanation": f"reopened {visits} times, irregularly, and not part of your regular clusters",
            }
        )
    return candidates


def create_pending_observations(conn: sqlite3.Connection, profile_id: str, now_ms: int) -> list[str]:
    """Detects new candidates and persists them to the observations
    queue, skipping any target that already has an unresolved
    reopen_bookmark_offer observation so re-running this doesn't spam
    duplicate queue entries every time it's called.
    """
    pending_rows = conn.execute(
        "SELECT payload FROM observations WHERE profile_id = ? AND kind = ? AND resolved_at IS NULL",
        (profile_id, REOPEN_BOOKMARK_KIND),
    ).fetchall()
    already_pending = {json.loads(row[0])["target_id"] for row in pending_rows}

    created = []
    for candidate in find_reopen_bookmark_candidates(conn, profile_id, now_ms):
        if candidate["target_id"] in already_pending:
            continue
        observation_id = str(uuid.uuid4())
        payload = json.dumps({"target_id": candidate["target_id"], "explanation": candidate["explanation"]})
        conn.execute(
            "INSERT INTO observations (id, profile_id, kind, payload, created_at, channel) "
            "VALUES (?, ?, ?, ?, ?, 'queue')",
            (observation_id, profile_id, REOPEN_BOOKMARK_KIND, payload, now_ms),
        )
        conn.commit()
        created.append(observation_id)
    return created


def find_context_split_candidate(conn: sqlite3.Connection, profile_id: str, now_ms: int) -> Optional[dict[str, Any]]:
    """Pure read. Returns a single candidate split (SPEC.md's own
    framing is one suggestion, not a list) or None. See the module
    docstring for the connected-components/sustained-span reasoning.

    Restricted to `kind = 'tab'` targets, found during a full review
    pass alongside the same gap in clustering.py: SPEC.md's v1 execution
    for this is "separate browser windows," a tab/window concept an app
    can't participate in -- an app can't be "moved into a browser
    window" any more than it can be added to a tab group. Without the
    filter, a strongly-co-occurring app (e.g. Slack open throughout a
    work cluster) could end up inside a suggested cluster the client has
    no way to act on for that member.
    """
    tab_ids = {
        row[0] for row in conn.execute("SELECT id FROM targets WHERE profile_id = ? AND kind = 'tab'", (profile_id,)).fetchall()
    }

    edge_rows = conn.execute(
        "SELECT a_id, b_id, weight, last_reinforced FROM edges WHERE profile_id = ?", (profile_id,)
    ).fetchall()

    adjacency: dict[str, set[str]] = defaultdict(set)
    qualifying_edges: list[tuple[str, str, int]] = []
    for a_id, b_id, weight, last_reinforced in edge_rows:
        if a_id not in tab_ids or b_id not in tab_ids:
            continue
        decayed = weight * scoring.decay_factor(now_ms - last_reinforced)
        if decayed >= CONTEXT_SPLIT_EDGE_WEIGHT:
            adjacency[a_id].add(b_id)
            adjacency[b_id].add(a_id)
            qualifying_edges.append((a_id, b_id, last_reinforced))

    visited: set[str] = set()
    components: list[set[str]] = []
    for node in list(adjacency):
        if node in visited:
            continue
        component: set[str] = set()
        queue = deque([node])
        while queue:
            current = queue.popleft()
            if current in visited:
                continue
            visited.add(current)
            component.add(current)
            queue.extend(adjacency[current] - visited)
        components.append(component)

    # Largest first, so the two components picked at the end (if any
    # qualify) are the two biggest sustained ones, not just the first
    # two found.
    large_components = sorted((c for c in components if len(c) >= MIN_CONTEXT_SIZE), key=len, reverse=True)
    if len(large_components) < 2:
        return None

    node_to_component: dict[str, int] = {}
    for index, component in enumerate(large_components):
        for node in component:
            node_to_component[node] = index

    oldest_reinforced_by_component: dict[int, int] = {}
    for a_id, b_id, last_reinforced in qualifying_edges:
        index_a = node_to_component.get(a_id)
        if index_a is not None and index_a == node_to_component.get(b_id):
            oldest_reinforced_by_component[index_a] = min(
                oldest_reinforced_by_component.get(index_a, last_reinforced), last_reinforced
            )

    sustained_indices = [
        i
        for i in range(len(large_components))
        if now_ms - oldest_reinforced_by_component.get(i, now_ms) >= MIN_SUSTAINED_SPAN_MS
    ]
    if len(sustained_indices) < 2:
        return None

    cluster_a, cluster_b = sustained_indices[0], sustained_indices[1]
    return {
        "cluster_a": sorted(large_components[cluster_a]),
        "cluster_b": sorted(large_components[cluster_b]),
    }


def create_context_split_observation(conn: sqlite3.Connection, profile_id: str, now_ms: int) -> Optional[str]:
    """"Suggest once; if declined, don't re-suggest" (SPEC.md §8.3),
    read literally: at most one `context_split` observation ever exists
    for a profile, regardless of how (or whether) it's been resolved --
    checked before detection even runs. Returns the new observation's
    id, or None if one already exists or no qualifying split was found.
    """
    already_exists = conn.execute(
        "SELECT 1 FROM observations WHERE profile_id = ? AND kind = ? LIMIT 1", (profile_id, CONTEXT_SPLIT_KIND)
    ).fetchone()
    if already_exists:
        return None

    candidate = find_context_split_candidate(conn, profile_id, now_ms)
    if candidate is None:
        return None

    observation_id = str(uuid.uuid4())
    payload = json.dumps(candidate)
    conn.execute(
        "INSERT INTO observations (id, profile_id, kind, payload, created_at, channel) VALUES (?, ?, ?, ?, ?, 'queue')",
        (observation_id, profile_id, CONTEXT_SPLIT_KIND, payload, now_ms),
    )
    conn.commit()
    return observation_id


def list_observations(conn: sqlite3.Connection, profile_id: str, include_resolved: bool = False) -> list[dict[str, Any]]:
    query = (
        "SELECT id, kind, payload, created_at, resolved_at, resolution, channel "
        "FROM observations WHERE profile_id = ?"
    )
    if not include_resolved:
        query += " AND resolved_at IS NULL"
    query += " ORDER BY created_at DESC"

    rows = conn.execute(query, (profile_id,)).fetchall()
    return [
        {
            "id": r[0],
            "kind": r[1],
            "payload": json.loads(r[2]),
            "created_at": r[3],
            "resolved_at": r[4],
            "resolution": r[5],
            "channel": r[6],
        }
        for r in rows
    ]


def resolve_observation(
    conn: sqlite3.Connection, profile_id: str, observation_id: str, resolution: str, now_ms: int
) -> dict[str, Any]:
    if resolution not in ("accepted", "declined"):
        return {"type": "error", "message": f"resolution must be 'accepted' or 'declined', got {resolution!r}"}

    row = conn.execute(
        "SELECT kind, payload FROM observations WHERE profile_id = ? AND id = ?", (profile_id, observation_id)
    ).fetchone()
    if row is None:
        return {"type": "error", "message": "observation not found"}
    kind, payload_json = row
    payload = json.loads(payload_json)

    conn.execute(
        "UPDATE observations SET resolved_at = ?, resolution = ? WHERE profile_id = ? AND id = ?",
        (now_ms, resolution, profile_id, observation_id),
    )
    conn.commit()

    if kind == REOPEN_BOOKMARK_KIND:
        if resolution == "accepted":
            db.set_bookmarked(conn, profile_id, payload["target_id"], True)
        else:
            db.increment_reopen_bookmark_decline_count(conn, profile_id)

    return {"type": "ack"}
