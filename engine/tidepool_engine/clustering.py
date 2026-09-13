"""SPEC.md §5.1 Tier 2/3: turning a pile of ungrouped tabs into new,
named groups.

**Clustering**: ungrouped targets connected by a strong enough
co-occurrence edge form a candidate new group -- plain connected
components over the subgraph restricted to ungrouped targets and edges
above MIN_CLUSTER_EDGE_WEIGHT, nothing more elaborate. A cluster of one
target isn't a group; MIN_CLUSTER_SIZE requires at least two.

**Naming**: SPEC.md's Tier 3 envisioned an on-device LLM call (Chrome's
Prompt API) for this. That API is JavaScript-only, reachable from the
extension, not from this Python process -- routing a naming request
through native_host.rs to the extension and back would need a new
engine-initiated message flow that bridge 1/2's current simple
synchronous relay design doesn't support without a real rewrite of a
working, tested component. Pragmatic substitute used here instead: a
deterministic, fully local heuristic (dominant domain, or a shared
significant word across titles) that runs entirely inside the engine --
zero new dependencies, zero cross-process round trip. Revisit if naming
quality genuinely needs an LLM once there's real usage to judge it
against -- this is a starting point, not a final answer, same spirit as
SWITCH_WINDOW_MS or DEFAULT_HALF_LIFE_DAYS.
"""

from __future__ import annotations

import re
import sqlite3
from collections import Counter, defaultdict, deque
from typing import Any, Optional

from . import db, scoring

# Starting guesses, not measured values -- tune once there's real usage
# to check them against, consistent with every other constant like this
# in the engine.
MIN_CLUSTER_EDGE_WEIGHT = 1.0
MIN_CLUSTER_SIZE = 2
DOMINANT_DOMAIN_RATIO = 0.5

_STOPWORDS = {
    "the", "a", "an", "and", "or", "of", "to", "in", "on", "for", "with",
    "is", "are", "at", "by", "home", "new", "tab",
}
_SUBDOMAIN_PREFIXES = {"www", "docs", "mail", "app", "us", "web", "my"}


def _clean_domain_name(domain: str) -> str:
    parts = domain.split(".")
    if len(parts) > 1 and parts[0] in _SUBDOMAIN_PREFIXES:
        parts = parts[1:]
    core = parts[0] if parts else domain
    return core.replace("-", " ").title()


def suggest_cluster_name(titles: list[str], domains: list[Optional[str]]) -> str:
    """Pure function, no DB access -- deliberately separate from the
    clustering query so naming logic is trivially testable on its own.
    """
    real_domains = [d for d in domains if d]
    if real_domains:
        top_domain, count = Counter(real_domains).most_common(1)[0]
        # Strictly greater than, not >= -- a 50/50 split between exactly
        # two distinct domains must not count as "dominant" for whichever
        # one happens to sort first when tied.
        if count / len(domains) > DOMINANT_DOMAIN_RATIO:
            return _clean_domain_name(top_domain)

    word_counts: Counter[str] = Counter()
    for title in titles:
        words = {
            w
            for w in re.findall(r"[a-z0-9]+", title.lower())
            if len(w) > 2 and w not in _STOPWORDS and not w.isdigit()
        }
        word_counts.update(words)
    # Sorted explicitly (count desc, then alphabetical) rather than
    # relying on Counter.most_common()'s tie order -- that order follows
    # first-insertion order, and each title's words were deduplicated
    # through a set() above, whose iteration order is affected by
    # Python's per-process string hash randomization. Without this, the
    # same input could name a cluster differently across separate runs.
    for word, count in sorted(word_counts.items(), key=lambda kv: (-kv[1], kv[0])):
        if count >= 2:
            return word.capitalize()

    return "New Group"


def cluster_ungrouped_targets(
    conn: sqlite3.Connection,
    profile_id: str,
    now_ms: int,
    min_edge_weight: float = MIN_CLUSTER_EDGE_WEIGHT,
    min_cluster_size: int = MIN_CLUSTER_SIZE,
) -> list[dict[str, Any]]:
    """Returns proposed new groups as [{"target_ids": [...], "suggested_name": ...}, ...].
    Does not create anything -- see apply_clusters for that. Kept as a
    pure read so the clustering decision itself is testable independent
    of whether/how it gets applied.
    """
    # pinned = 0 excludes pinned tabs from ever being auto-assigned to a
    # cluster -- SPEC.md §5.1's Tier 0 table lists pinned first and says
    # "never overridden by anything, ever," and the concrete motivating
    # incident it cites is a competitor moving a *pinned* tab into a
    # group automatically. Grouping a pinned tab for the first time is
    # the same failure, not just moving one already placed -- so pinned
    # targets stay out of the clustering pool entirely, not just
    # protected once grouped.
    ungrouped_rows = conn.execute(
        "SELECT id, title, domain FROM targets WHERE profile_id = ? AND group_id IS NULL AND pinned = 0",
        (profile_id,),
    ).fetchall()
    ungrouped_ids = {row[0] for row in ungrouped_rows}
    if len(ungrouped_ids) < min_cluster_size:
        return []

    adjacency: dict[str, set[str]] = defaultdict(set)
    edge_rows = conn.execute(
        "SELECT a_id, b_id, weight, last_reinforced FROM edges WHERE profile_id = ?", (profile_id,)
    ).fetchall()
    for a_id, b_id, weight, last_reinforced in edge_rows:
        if a_id not in ungrouped_ids or b_id not in ungrouped_ids:
            continue
        decayed = weight * scoring.decay_factor(now_ms - last_reinforced)
        if decayed >= min_edge_weight:
            adjacency[a_id].add(b_id)
            adjacency[b_id].add(a_id)

    visited: set[str] = set()
    components: list[set[str]] = []
    for target_id in ungrouped_ids:
        if target_id in visited or target_id not in adjacency:
            continue
        component: set[str] = set()
        queue = deque([target_id])
        while queue:
            node = queue.popleft()
            if node in visited:
                continue
            visited.add(node)
            component.add(node)
            queue.extend(adjacency[node] - visited)
        if len(component) >= min_cluster_size:
            components.append(component)

    id_to_row = {row[0]: row for row in ungrouped_rows}
    proposals = []
    for component in components:
        titles = [id_to_row[tid][1] for tid in component]
        domains = [id_to_row[tid][2] for tid in component]
        proposals.append({"target_ids": sorted(component), "suggested_name": suggest_cluster_name(titles, domains)})
    return proposals


def apply_clusters(conn: sqlite3.Connection, profile_id: str, clusters: list[dict[str, Any]]) -> list[str]:
    """Actually creates a group per proposed cluster and assigns members.
    manually_grouped stays False -- this is the engine deciding, not the
    user, so it's not Tier 0 and can still be relocated/evicted later by
    group maintenance if the cluster turns out wrong.
    """
    existing_count = len(db.list_groups(conn, profile_id))
    created_group_ids = []
    for i, cluster in enumerate(clusters):
        group_id = db.create_group(
            conn,
            profile_id,
            db.GroupInput(name=cluster["suggested_name"], position=existing_count + i, source="engine"),
        )
        for target_id in cluster["target_ids"]:
            db.set_target_group(conn, profile_id, target_id, group_id, manually_grouped=False)
        created_group_ids.append(group_id)
    return created_group_ids
