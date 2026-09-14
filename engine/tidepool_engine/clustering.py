"""SPEC.md §5.1 Tier 2/3: turning a pile of ungrouped tabs into new,
named groups.

**Clustering**: ungrouped targets connected by a strong enough combined
edge weight form a candidate new group -- plain connected components
over the subgraph restricted to ungrouped targets and edges above
MIN_CLUSTER_EDGE_WEIGHT, nothing more elaborate. A cluster of one
target isn't a group; MIN_CLUSTER_SIZE requires at least two.

**That combined weight has two sources, added together: behavior (the
co-occurrence graph, `edges` table, decayed same as everywhere else) and
content (title/domain similarity, computed fresh at query time below,
never persisted or decayed).** Content was added specifically because
behavior has a real, structural blind spot: `graph.SWITCH_WINDOW_MS`
(5 minutes) means two tabs about the same thing, visited further apart
than that, never build a co-occurrence edge no matter how related they
actually are -- three articles on one topic read across a day, with a
meeting in between, for instance. Content similarity closes that gap
without becoming a second, competing clustering system: it's just
another number added into the same threshold check `cluster_ungrouped_targets`
already does. A content match doesn't decay the way a behavioral edge
does -- two pages being about the same topic isn't a fact that weakens
with elapsed time -- so it's computed fresh on every call
(`_content_similarity_weight`) rather than stored in `edges` or run
through `graph.reinforce_edge`. Scoped to title/domain only for now
(already available on every target) as a deliberate interim stand-in --
real embeddings-based content analysis is `SPEC.md` §5.1 Tier 2 v1
scope ("co-occurrence graph + on-device embeddings"), not a deferred
nice-to-have; it's sequenced after other build-order items by explicit
choice, not because the spec treats it as lower priority. See CLAUDE.md.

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

from . import db, graph, scoring

# Starting guesses, not measured values -- tune once there's real usage
# to check them against, consistent with every other constant like this
# in the engine.
MIN_CLUSTER_EDGE_WEIGHT = 1.0
MIN_CLUSTER_SIZE = 2
DOMINANT_DOMAIN_RATIO = 0.5
# Content-similarity weights (see module docstring). Same domain is
# treated as strong enough to cross MIN_CLUSTER_EDGE_WEIGHT entirely on
# its own -- two tabs on the exact same site with zero behavioral
# co-occurrence is still a reasonable thing to group. A related domain
# (subdomain variants of the same product, e.g. docs.google.com and
# mail.google.com) and a shared significant title word are each
# deliberately kept *below* the clustering threshold alone -- content
# should be able to tip an already-somewhat-connected pair over the
# line, or combine with another weak content signal, but a single weak
# content match shouldn't single-handedly create a group out of two
# tabs with no other relationship. This is what keeps "behavior beats
# content" true in spirit even though content can now contribute.
SAME_DOMAIN_CONTENT_WEIGHT = 1.2
RELATED_DOMAIN_CONTENT_WEIGHT = 0.6
TITLE_KEYWORD_CONTENT_WEIGHT = 0.4

# Dock clustering (see cluster_apps below) -- separate constants from
# the tab-clustering ones above even though they start at the same
# value, same "these answer different questions and may need to
# diverge" reasoning already used for CONTEXT_SPLIT_EDGE_WEIGHT vs.
# MIN_CLUSTER_EDGE_WEIGHT in observations.py.
DOCK_CLUSTER_EDGE_WEIGHT = 1.0
MIN_DOCK_CLUSTER_SIZE = 2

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


def _registrable_domain(domain: str) -> str:
    """Naive last-two-labels heuristic (e.g. "docs.google.com" ->
    "google.com") used only to detect likely subdomain variants of the
    same product for content similarity -- not a real public-suffix-list
    implementation, so a multi-part TLD (e.g. "example.co.uk") naively
    reduces to "co.uk", not "example.co.uk". A stated limitation, not a
    hidden one: good enough to catch the common case (docs/mail/drive.
    google.com) without a new dependency, wrong at the margins.
    """
    parts = domain.split(".")
    if len(parts) <= 2:
        return domain
    return ".".join(parts[-2:])


def _significant_words(title: str) -> set[str]:
    """Shared with `suggest_cluster_name`'s naming heuristic and
    `_content_similarity_weight` below -- same notion of "a word worth
    matching on" in both places.
    """
    return {
        w
        for w in re.findall(r"[a-z0-9]+", title.lower())
        if len(w) > 2 and w not in _STOPWORDS and not w.isdigit()
    }


def _content_similarity_weight(
    title_a: str, domain_a: Optional[str], title_b: str, domain_b: Optional[str]
) -> float:
    """Pure function, no DB access -- see the module docstring for why
    this exists and why it's computed fresh rather than stored/decayed.
    Signals stack (a pair can match on both domain and a title word),
    since each is individually capped well below anything that would
    make the combination behave like an override rather than a
    complement.
    """
    weight = 0.0
    if domain_a and domain_b:
        if domain_a == domain_b:
            weight += SAME_DOMAIN_CONTENT_WEIGHT
        elif _registrable_domain(domain_a) == _registrable_domain(domain_b):
            weight += RELATED_DOMAIN_CONTENT_WEIGHT

    if _significant_words(title_a) & _significant_words(title_b):
        weight += TITLE_KEYWORD_CONTENT_WEIGHT

    return weight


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
        word_counts.update(_significant_words(title))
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
    # kind = 'tab' matters here, not just as a scoping convenience:
    # `groups` models a Chrome tab group specifically, and Chrome has no
    # concept of putting a native app or a tracked file "in" a tab
    # group. SPEC.md's co-occurrence graph is deliberately unified
    # across tabs/apps/files for scoring (§5.2), but that doesn't mean
    # every downstream consumer of the graph should be -- an app that
    # happens to co-occur strongly with a set of tabs (e.g. Slack always
    # open alongside a work cluster) would otherwise get proposed into a
    # group the extension has no Chrome API to actually create. Found
    # during a full review pass; apps have their own dedicated closure
    # mechanism (maintenance.find_quit_candidates) that this doesn't
    # touch.
    ungrouped_rows = conn.execute(
        "SELECT id, title, domain FROM targets WHERE profile_id = ? AND kind = 'tab' AND group_id IS NULL AND pinned = 0",
        (profile_id,),
    ).fetchall()
    ungrouped_ids = {row[0] for row in ungrouped_rows}
    if len(ungrouped_ids) < min_cluster_size:
        return []

    id_to_row = {row[0]: row for row in ungrouped_rows}

    # Decayed behavioral weight, restricted to pairs where both ends are
    # ungrouped -- same as before content existed. Keyed by graph's own
    # canonical (sorted) pair ordering so it lines up with the iteration
    # order below without needing a second lookup direction.
    behavioral_weight: dict[tuple[str, str], float] = {}
    edge_rows = conn.execute(
        "SELECT a_id, b_id, weight, last_reinforced FROM edges WHERE profile_id = ?", (profile_id,)
    ).fetchall()
    for a_id, b_id, weight, last_reinforced in edge_rows:
        if a_id not in ungrouped_ids or b_id not in ungrouped_ids:
            continue
        decayed = weight * scoring.decay_factor(now_ms - last_reinforced)
        behavioral_weight[graph._canonical_pair(a_id, b_id)] = decayed

    # Every pair of ungrouped targets is considered here, not just ones
    # with an existing edge row -- a content-only match (e.g. two tabs on
    # the same domain that have never co-occurred) has no edge row to
    # find otherwise. O(n^2) over ungrouped targets, which is fine at
    # realistic tab counts (tens, occasionally low hundreds) and keeps
    # this simple; revisit if that ever stops being true.
    adjacency: dict[str, set[str]] = defaultdict(set)
    sorted_ids = sorted(ungrouped_ids)
    for i, a_id in enumerate(sorted_ids):
        for b_id in sorted_ids[i + 1 :]:
            pair = graph._canonical_pair(a_id, b_id)
            combined = behavioral_weight.get(pair, 0.0) + _content_similarity_weight(
                id_to_row[a_id][1], id_to_row[a_id][2], id_to_row[b_id][1], id_to_row[b_id][2]
            )
            if combined >= min_edge_weight:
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

    proposals = []
    for component in components:
        titles = [id_to_row[tid][1] for tid in component]
        domains = [id_to_row[tid][2] for tid in component]
        proposals.append({"target_ids": sorted(component), "suggested_name": suggest_cluster_name(titles, domains)})
    return proposals


def cluster_apps(
    conn: sqlite3.Connection,
    profile_id: str,
    now_ms: int,
    min_edge_weight: float = DOCK_CLUSTER_EDGE_WEIGHT,
    min_cluster_size: int = MIN_DOCK_CLUSTER_SIZE,
) -> list[dict[str, Any]]:
    """The dock-clustering idea raised this session (not in SPEC.md):
    "press a button, group dock apps into named clusters." Same
    connected-components-over-decayed-co-occurrence-weight algorithm as
    `cluster_ungrouped_targets`, restricted to `kind = 'app'` targets --
    but deliberately simpler in two ways:

    - **No content-similarity signal.** `_content_similarity_weight`'s
      same-domain/related-domain/shared-title-word signals were built
      for browser tabs, where `domain` is a real, populated column. Apps
      never have a `domain` (schema: "tabs only"), and app titles are
      typically single distinct product names ("Slack", "Zoom") that
      essentially never share a significant word the way two tabs about
      the same topic might -- so behavioral co-occurrence is the only
      signal that makes sense here, not a smaller version of the tab
      logic with the domain half silently doing nothing.
    - **No "ungrouped" filter.** Tabs have a `group_id` to be "ungrouped"
      from; apps have no equivalent membership concept at all before
      this function existed, so every eligible app is always a
      candidate, not just ones lacking some prior assignment.

    **`dock_manually_positioned = 1` apps are excluded**, mirroring
    pinned-tab exclusion from `cluster_ungrouped_targets` -- an app the
    user has manually fixed in the dock shouldn't be swept into an
    automatically-computed cluster without consent, same Tier 0
    reasoning applied everywhere else in this engine.

    **Naming reuses `suggest_cluster_name` as-is, domains always `None`**
    -- and will frequently fall back to "New Group" for apps, since the
    word-overlap heuristic needs titles to share a significant word,
    which distinct app names rarely do. An honest, known limitation
    (same spirit as the domain heuristic's multi-part-TLD gap), not a
    new problem invented by reusing this function -- revisit if naming
    quality for dock clusters specifically turns out to matter before a
    real naming mechanism exists.

    Returns proposed clusters as `[{"target_ids": [...],
    "suggested_name": ...}, ...]` -- a pure read, same as
    `cluster_ungrouped_targets`. Deliberately does not persist anything:
    there is no dock-cluster equivalent of `groups` yet, and inventing
    one before the overlay UI that would consume it exists risks
    guessing at a data model the UI doesn't actually want (e.g. maybe it
    only ever wants a freshly computed clustering on each button press,
    never a saved one). Revisit once that UI is real.
    """
    rows = conn.execute(
        "SELECT id, title FROM targets WHERE profile_id = ? AND kind = 'app' AND dock_manually_positioned = 0",
        (profile_id,),
    ).fetchall()
    app_ids = {row[0] for row in rows}
    if len(app_ids) < min_cluster_size:
        return []

    id_to_title = {row[0]: row[1] for row in rows}

    edge_rows = conn.execute(
        "SELECT a_id, b_id, weight, last_reinforced FROM edges WHERE profile_id = ?", (profile_id,)
    ).fetchall()

    adjacency: dict[str, set[str]] = defaultdict(set)
    for a_id, b_id, weight, last_reinforced in edge_rows:
        if a_id not in app_ids or b_id not in app_ids:
            continue
        decayed = weight * scoring.decay_factor(now_ms - last_reinforced)
        if decayed >= min_edge_weight:
            adjacency[a_id].add(b_id)
            adjacency[b_id].add(a_id)

    visited: set[str] = set()
    components: list[set[str]] = []
    for app_id in app_ids:
        if app_id in visited or app_id not in adjacency:
            continue
        component: set[str] = set()
        queue = deque([app_id])
        while queue:
            node = queue.popleft()
            if node in visited:
                continue
            visited.add(node)
            component.add(node)
            queue.extend(adjacency[node] - visited)
        if len(component) >= min_cluster_size:
            components.append(component)

    proposals = []
    for component in components:
        titles = [id_to_title[tid] for tid in component]
        proposals.append(
            {"target_ids": sorted(component), "suggested_name": suggest_cluster_name(titles, [None] * len(titles))}
        )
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
