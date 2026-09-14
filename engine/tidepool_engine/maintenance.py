"""SPEC.md §5.4: group maintenance -- eviction, relocation, and dead
weight, run against groups and tabs that already exist. (Clustering,
`clustering.py`, is what creates groups in the first place; this module
only ever re-examines placements that already exist.)

Tier 0 (`manually_grouped=1`) tabs are never evicted or relocated,
regardless of what the graph says -- SPEC.md §5.1's "never overridden by
anything, ever." They ARE still eligible for dead-weight flagging,
though: that's a closure recommendation, not a placement decision, and
the two are deliberately separate mechanisms (see CLAUDE.md's
Tier-0-vs-decay-visibility distinction, from this session's product
conversation about wanting decluttering even inside manually-organized
groups).

**Two organize modes: `MODE_BASIC` (default) and `MODE_DEEP_CLEAN`
(opt-in), per the recorded CLAUDE.md decision.** In basic mode, Tier 0
is what's described above -- absolute. In deep clean, that boundary
narrows to pinned tabs only: `manually_grouped` no longer exempts a
target from eviction/relocation/refiling here, and `ordering.py` lifts
the matching exemption for `manually_positioned`/
`dock_manually_positioned`. Pinned tabs are unaffected by mode -- SPEC.md
gives `pinned` no decay-visibility-style carve-out in either mode, so
the pinned check below runs unconditionally. Closing stays
consent-gated via the rundown in both modes; only placement/ordering
widens.

**Deep clean is also more willing to act on ordinary, non-Tier-0
signal, not just Tier 0 overrides** -- explicit product direction: it's
aimed at a user who feels like *nothing* about their current
organization is right and wants a visibly bigger reorganization on
opt-in, not just "the handful of locked things are now unlocked."
`_weight_thresholds`/`DEEP_CLEAN_WEIGHT_SCALE` below make both weight
comparisons easier to satisfy for the whole run in deep clean mode (the
"well-homed" bar goes up, the "strong elsewhere" bar goes down), so a
borderline eviction/relocation that basic mode would leave alone gets
acted on -- "a medium amount further," per explicit guidance, not the
most aggressive setting that would still technically work.
`clustering.py`'s `MIN_CLUSTER_EDGE_WEIGHT` gets the same
lower-the-bar treatment (see `organize.py`), so clustering is also more
willing to form a new group out of weakly-connected ungrouped targets.

**Dead-weight staleness scales with how much history a target has
proven, not just how quiet it's been lately.** A rarely-opened but
genuinely important tab (checked every couple months, always for a
reason) shouldn't get flagged the same way a truly one-off tab does
just because both happen to be quiet right now -- `target_score`'s
exponential decay can't distinguish these on its own at realistic time
horizons (a 7-day half-life makes cumulative score negligible for
*any* target within a couple months, regardless of how many times it
was visited historically). `_dead_weight_min_days` widens the required
quiet period once a target has crossed `HEAVILY_USED_VISIT_THRESHOLD`
total visits, so a target with a long track record earns a longer
grace period before a quiet stretch counts as abandonment.

**Pinned tabs get the stronger treatment, not the same carve-out.**
Unlike `manually_grouped`, SPEC.md's Tier 0 table lists `pinned` with no
decay-visibility exception at all -- "never overridden by anything,
ever" -- and its motivating incident (a competitor moving a pinned tab
into a group during testing) is exactly the kind of thing dead-weight
flagging would otherwise invite: recommending closure of a tab the user
pinned specifically because they need it despite infrequent use. So a
pinned target skips eviction/relocation *and* dead-weight flagging
here, and `find_dead_groups` below skips any group containing one.

A "weak everywhere" tab (SPEC.md's own phrase for the refile-from-scratch
case) gets a further split not in the spec's literal text: if it also
looks like a one-off quick lookup (low score, effectively single-visit),
it goes straight to the rundown as a closure candidate instead of being
refiled into the clustering pool -- see CLAUDE.md's quick-lookup-tab
decision. Otherwise it's ungrouped and left for clustering to reconsider
next run, matching "refiled from scratch" literally.

**`find_quit_candidates` (SPEC.md §9.1) is the same "flag for a
consent-gated action" shape as dead-weight, applied to `app`-kind
targets instead of tabs.** Simpler than tab dead-weight, though: SPEC's
own framing for apps is "quitting *idle* applications," not "apps
you've stopped needing entirely," so this is pure idle-time against
the allowlist, no behavioral-score requirement. The allowlist itself
("user explicitly picks, once during setup, which applications are
quittable") is a UI/onboarding concept that doesn't exist yet --
`targets.quit_allowed` defaults to 0 for every app until that ships, so
this honestly returns `[]` in practice today. Same "build the real
mechanism, wait for its trigger" pattern as `rules.py`'s closure
preferences before any correction ever set one.
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from typing import Any, Optional

from . import db, graph, resource_cost, rules, scoring

# All starting guesses, consistent with every other constant in the
# engine -- pick something simple, document it, tune once there's real
# usage data to check against.
HOME_WEIGHT_THRESHOLD = 1.0
RELOCATION_WEIGHT_THRESHOLD = 2.0
# Time-to-first-result matters for a consumer product: someone shouldn't
# need to run the app for over a month before the rundown ever shows
# them anything. DEAD_WEIGHT_MIN_DAYS alone doesn't control that,
# though -- DEAD_WEIGHT_SCORE_THRESHOLD does, and the two only look
# independent. With DEFAULT_HALF_LIFE_DAYS=7.0 (scoring.py) and
# log-scaled reinforcement, a single typical 10-60 second visit doesn't
# decay under the *old* threshold (0.5) until ~16-21 days have passed,
# regardless of what DEAD_WEIGHT_MIN_DAYS says -- the score check was
# the actual bottleneck, not the day count. (A target with zero
# recorded events scores exactly 0 and was never affected by this --
# only real, visited-at-least-once tabs were stuck waiting on decay.)
# Raising the threshold brings that down substantially for typical
# light usage, with longer single engagements still proportionally
# taking longer -- not a flat override, just a less punishing bar. Both
# this and DEAD_WEIGHT_MIN_DAYS had to move together; changing one
# without the other wouldn't have delivered faster real-world results.
# Retuned a second time (1.5 -> 2.25) against a concrete example: two
# ~90-second visits (a recurring errand tab, like placing a grocery
# order on consecutive days) took ~18 days to cross a 1.5 threshold --
# too slow for "closer to two weeks." 2.25 lands that exact pattern at
# ~14 days without disturbing the DEAD_WEIGHT_MIN_DAYS floor that
# already bounds shallow single visits (a 10-second visit is gated by
# the day floor either way, long before its score would cross either
# threshold value).
DEAD_WEIGHT_MIN_DAYS = 5.0
DEAD_WEIGHT_SCORE_THRESHOLD = 2.25
# A target that's proven itself repeatedly over time deserves more
# benefit of the doubt during a quiet stretch than one that was only
# ever opened once or twice, so the staleness bar itself scales with
# visit count instead of using score alone -- `score` can't tell
# "visited once, ages ago" apart from "visited 50 times over two years,
# just quiet the last few weeks," since with a 7-day half-life any
# target's cumulative decayed score is negligible well before either
# day threshold below is reached, regardless of total visit count.
# Same "adaptive to this target's own history, not one fixed number for
# everyone" pattern as rules.py's per-user reorder freeze threshold --
# two buckets, starting-guess constants, tune once there's real usage.
# 14 days (not 45) for the same reason DEAD_WEIGHT_MIN_DAYS moved: a
# heavily-used tab still gets meaningfully more grace than a
# lightly-used one (roughly the same ~3x ratio as before), just without
# making a consumer wait a month and a half to see it.
HEAVILY_USED_VISIT_THRESHOLD = 10
HEAVILY_USED_DEAD_WEIGHT_MIN_DAYS = 14.0
# SPEC.md §5.5 distinguishes two decay levels: a dead tab inside a group
# that's still active (DEAD_WEIGHT_* above, per-target) vs. a group
# that's stopped being used entirely. GROUP_DEAD_MIN_DAYS is the latter
# -- deliberately just a recency check against groups.last_focused_at
# (the same signal ordering.py already reads for position) rather than
# an aggregate of member scores, since that's simpler and there's no
# existing per-group score to reuse. Matches the new DEAD_WEIGHT_MIN_DAYS
# for the same time-to-first-result reasoning; still a starting-guess
# constant, not a measured one.
GROUP_DEAD_MIN_DAYS = 5.0
# Not 0.5 -- the extension's own MIN_FOCUS_DURATION_MS floor (750ms)
# means no real event ever reaches the engine below
# reinforcement_increment(750ms) =~ 0.56, so a 0.5 threshold would make
# "quick lookup" detection structurally unreachable for any real single
# visit. 2.0 roughly corresponds to "under ~6 seconds of undecayed
# engagement" -- still a starting guess, just not a dead one.
QUICK_LOOKUP_SCORE_THRESHOLD = 2.0
QUICK_LOOKUP_MAX_VISITS = 1
# SPEC.md §8.1's own example ("IntelliJ idle 4h") is hours, not days --
# apps accrue real resource cost (RAM, battery) while sitting open in a
# way an inert browser tab mostly doesn't, so this is deliberately much
# shorter than any of the tab-side day-scale thresholds above. Starting
# guess, same as everything else here.
QUIT_CANDIDATE_MIN_IDLE_MS = 2 * 60 * 60 * 1000  # 2 hours

# The two organize modes (CLAUDE.md's recorded decision). String
# constants rather than an enum -- these cross the bridge-2 wire as
# plain JSON, so a bare string is what a client actually sends.
MODE_BASIC = "basic"
MODE_DEEP_CLEAN = "deep_clean"
VALID_MODES = {MODE_BASIC, MODE_DEEP_CLEAN}

# Product direction (explicit, this session): deep clean is aimed at a
# user who feels like *nothing* about their current organization is
# right and wants a genuinely noticeable reorganization when they opt
# in -- not just "the few things that were locked are now unlocked."
# Lifting the Tier 0 exemption alone (see MODE_DEEP_CLEAN's use below)
# doesn't accomplish that by itself for a target that was never Tier 0
# to begin with: an ordinary engine-owned tab already goes through
# eviction/relocation in *both* modes, so if its weights sit just short
# of HOME_WEIGHT_THRESHOLD/RELOCATION_WEIGHT_THRESHOLD, basic mode
# already leaves it alone -- deep clean should be visibly more willing to
# act on that same borderline signal.
#
# DEEP_CLEAN_WEIGHT_SCALE (0.5 -- a deliberate middle setting, not the
# most aggressive value that would still work, per "a medium amount
# further... not too too far") does that, applied in *opposite*
# directions to the two thresholds it touches, since "weak at home" and
# "strong elsewhere" are opposite comparisons: HOME_WEIGHT_THRESHOLD is
# divided by this scale (raising the bar for "well-homed enough to
# leave alone" makes weak_at_home trigger more readily on the same raw
# weight), while RELOCATION_WEIGHT_THRESHOLD and clustering.py's
# MIN_CLUSTER_EDGE_WEIGHT (see organize.py) are *multiplied* by it
# (lowering the bar makes "strong enough elsewhere to relocate to" and
# "strong enough to form a new cluster" both trigger more readily on the
# same raw weight). Pinned tabs stay untouchable regardless of mode (see
# below), and closing/dead-weight visibility is completely unaffected by
# this constant -- only placement/clustering aggressiveness. Starting
# guess, same as every other threshold in this engine -- tune once
# there's real usage to judge "medium" against.
DEEP_CLEAN_WEIGHT_SCALE = 0.5


def _dead_weight_min_days(visits: int) -> float:
    if visits >= HEAVILY_USED_VISIT_THRESHOLD:
        return HEAVILY_USED_DEAD_WEIGHT_MIN_DAYS
    return DEAD_WEIGHT_MIN_DAYS


def _weight_thresholds(mode: str) -> tuple[float, float]:
    """(home_weight_threshold, relocation_weight_threshold) for this
    mode -- see DEEP_CLEAN_WEIGHT_SCALE above for why deep clean scales
    these in *opposite* directions (raising the "well-homed" bar,
    lowering the "strong elsewhere" bar) rather than only lifting the
    Tier 0 gate.
    """
    if mode == MODE_DEEP_CLEAN:
        return HOME_WEIGHT_THRESHOLD / DEEP_CLEAN_WEIGHT_SCALE, RELOCATION_WEIGHT_THRESHOLD * DEEP_CLEAN_WEIGHT_SCALE
    return HOME_WEIGHT_THRESHOLD, RELOCATION_WEIGHT_THRESHOLD


def _group_weights(conn: sqlite3.Connection, profile_id: str, target_id: str, now_ms: int) -> dict[str, float]:
    """Sums decayed edge weight from target_id to every group its
    neighbors belong to. A neighbor with no group doesn't contribute --
    only actual group membership counts toward "home" or "elsewhere."
    """
    edges = graph.edges_for_target(conn, profile_id, target_id, now_ms)
    if not edges:
        return {}

    other_ids = [other_id for other_id, _ in edges]
    placeholders = ",".join("?" * len(other_ids))
    rows = conn.execute(
        f"SELECT id, group_id FROM targets WHERE profile_id = ? AND id IN ({placeholders})",
        (profile_id, *other_ids),
    ).fetchall()
    id_to_group = {row[0]: row[1] for row in rows}

    weights: dict[str, float] = defaultdict(float)
    for other_id, weight in edges:
        group_id = id_to_group.get(other_id)
        if group_id:
            weights[group_id] += weight
    return dict(weights)


def _dead_weight_entry(
    conn: sqlite3.Connection, profile_id: str, target_id: str, domain: Optional[str], now_ms: int
) -> Optional[dict[str, Any]]:
    """Shared staleness check for both a well-homed grouped target and a
    standalone ungrouped one -- being stale is a property of the tab
    itself, not of whether it happens to currently sit in a group (see
    maintain_groups's module-level extension of this to ungrouped
    targets). Returns a dead_weight entry (without `group_id`, which the
    two callers fill in differently) or None.

    Consults rules.closure_preference_for_domain first: `"protect"`
    exempts the domain entirely (same shape as pinned, but per-domain
    and per-user); `"suggest"` bypasses the score/visit-count heuristic
    -- a user who's told the app "always flag tabs like this" shouldn't
    have that overridden just because the tab has more than one
    historical visit -- but still respects the base quiet-period floor
    so nothing gets flagged mid-use.
    """
    preference = rules.closure_preference_for_domain(conn, profile_id, domain)
    if preference == "protect":
        return None

    last_seen = conn.execute(
        "SELECT last_seen FROM targets WHERE profile_id = ? AND id = ?", (profile_id, target_id)
    ).fetchone()[0]
    days_since = (now_ms - last_seen) / db.DAY_MS
    visits = db.visit_count(conn, profile_id, target_id)

    if preference == "suggest":
        qualifies = days_since >= DEAD_WEIGHT_MIN_DAYS
    else:
        score = scoring.target_score(conn, profile_id, target_id, now_ms)
        qualifies = score < DEAD_WEIGHT_SCORE_THRESHOLD and days_since >= _dead_weight_min_days(visits)

    if not qualifies:
        return None
    return {
        "target_id": target_id,
        "visits": visits,
        "explanation": scoring.explain_last_focus(conn, profile_id, target_id, now_ms),
    }


def find_quit_candidates(conn: sqlite3.Connection, profile_id: str, now_ms: int) -> list[dict[str, Any]]:
    """SPEC.md §9.1 -- see the module docstring above for the reasoning.
    Read-only, like dead-weight/quick-lookup: a closure-shaped
    recommendation for the rundown, never something this function acts
    on automatically -- SPEC.md's own hard requirement is that a quit
    is always graceful and always something the client executes on
    request, never silently.

    **Carries `resource_cost` (SPEC.md §8.1) when a fresh sample exists,
    and sorts by it** -- "resource cost... factors into sort order:
    idle+expensive outranks idle+free." Every candidate here already
    passed the idle-time bar above, so memory is what actually
    differentiates them; a candidate with no current sample (the
    realistic case until a sensor actually sends one -- see
    resource_cost.py) sorts after every candidate that has one, not
    before, since "unknown cost" must never look cheaper than a real
    number. Ties (including "no data" vs "no data") preserve the
    original idle-time order, achieved via a stable sort on `last_seen`
    ascending (longer-idle first) before the cost-based sort is applied.
    """
    rows = conn.execute(
        "SELECT id, last_seen FROM targets WHERE profile_id = ? AND kind = 'app' AND quit_allowed = 1",
        (profile_id,),
    ).fetchall()

    candidates = []
    for target_id, last_seen in sorted(rows, key=lambda r: r[1]):
        idle_ms = now_ms - last_seen
        if idle_ms >= QUIT_CANDIDATE_MIN_IDLE_MS:
            candidates.append(
                {
                    "target_id": target_id,
                    "idle_ms": idle_ms,
                    "resource_cost": resource_cost.resource_cost_for_target(conn, profile_id, target_id, now_ms),
                }
            )

    def _sort_key(candidate: dict[str, Any]) -> tuple[int, int]:
        cost = candidate["resource_cost"]
        if cost is None or cost["memory_bytes"] is None:
            return (0, 0)
        return (1, cost["memory_bytes"])

    candidates.sort(key=_sort_key, reverse=True)
    return candidates


def find_dead_groups(conn: sqlite3.Connection, profile_id: str, now_ms: int) -> list[dict[str, Any]]:
    """SPEC.md §5.5 point 1: "groups you've stopped using entirely" --
    read-only, like dead-weight/quick-lookup; always a closure
    recommendation for the rundown, never something this function (or
    any caller) acts on automatically. Applies even to Tier 0 groups --
    same "Tier 0 protects placement, not decay visibility" rule as
    per-target dead-weight.

    A group containing any pinned target is excluded entirely, not just
    the pinned target within it: recommending a group for cleanup is
    itself a form of "overriding" a pinned tab's presence there, and
    pinned gets no decay-visibility carve-out (see the module docstring).
    """
    pinned_group_ids = {
        row[0]
        for row in conn.execute(
            "SELECT DISTINCT group_id FROM targets WHERE profile_id = ? AND group_id IS NOT NULL AND pinned = 1",
            (profile_id,),
        ).fetchall()
    }

    rows = conn.execute(
        "SELECT id, last_focused_at, created_at FROM groups WHERE profile_id = ?", (profile_id,)
    ).fetchall()

    dead = []
    for group_id, last_focused_at, created_at in rows:
        if group_id in pinned_group_ids:
            continue
        reference_ts = last_focused_at if last_focused_at is not None else created_at
        days_since = (now_ms - reference_ts) / db.DAY_MS
        if days_since >= GROUP_DEAD_MIN_DAYS:
            dead.append({"group_id": group_id, "days_since_focus": days_since})
    return dead


def maintain_groups(
    conn: sqlite3.Connection, profile_id: str, now_ms: int, dry_run: bool = False, mode: str = MODE_BASIC
) -> dict[str, list[dict[str, Any]]]:
    """Re-examines every currently-grouped target. Returns what happened,
    categorized -- callers (`organize.py`/`rundown.py`) decide what to
    report to the user; this function just makes the placement decisions
    and, unless `dry_run`, applies the reversible ones (relocation,
    refiling) directly. Dead-weight and quick-lookup are never applied
    automatically regardless of `dry_run` -- both are always consent-gated
    closure recommendations, never a placement action.

    `dry_run=True` is what `rundown.py` uses: viewing the Now panel's
    decay report must not itself relocate or ungroup anything -- only the
    Organize action (`organize.py`, `dry_run=False`) is allowed to change
    placement. Same detection logic either way, so the two callers can
    never disagree about what counts as weak-at-home/strong-elsewhere.

    `mode=MODE_DEEP_CLEAN` narrows Tier 0 to pinned-only for this call --
    see the module docstring. Callers are responsible for validating
    `mode` against `VALID_MODES` before this is reached (bridge.py/
    organize.py/rundown.py all do); this function trusts its caller.
    """
    result: dict[str, list[dict[str, Any]]] = {
        "relocations": [], "refiled": [], "dead_weight": [], "quick_lookup": [],
    }
    home_weight_threshold, relocation_weight_threshold = _weight_thresholds(mode)

    # Standalone (never-grouped, or already-ungrouped) targets, evaluated
    # first and from a snapshot taken before this call's own grouped-loop
    # mutations below -- a target this same call refiles mid-run doesn't
    # get double-evaluated here. Dead-weight was originally scoped to
    # grouped targets only, which meant a genuinely standalone,
    # task-oriented tab (used in a short burst every few weeks, say --
    # never co-occurring with anything else, so clustering never groups
    # it) was invisible to the rundown no matter how stale it got. Being
    # stale is a property of the tab, not of whether it currently sits in
    # a group -- see _dead_weight_entry, shared with the well-homed case
    # below.
    #
    # kind = 'tab' here too (found alongside clustering.py's same gap,
    # during a full review pass): an idle app has its own dedicated
    # closure mechanism (find_quit_candidates, allowlist + idle-time),
    # not this score/visit-count heuristic built for tabs -- without the
    # filter, an ungrouped app could get flagged as "dead weight" (a
    # recommendation with no corresponding UI action for an app) in
    # addition to, or instead of, a proper quit-candidate flag.
    ungrouped_targets = conn.execute(
        "SELECT id, domain, pinned FROM targets WHERE profile_id = ? AND kind = 'tab' AND group_id IS NULL",
        (profile_id,),
    ).fetchall()
    for target_id, domain, pinned in ungrouped_targets:
        if pinned:
            continue
        entry = _dead_weight_entry(conn, profile_id, target_id, domain, now_ms)
        if entry:
            entry["group_id"] = None
            result["dead_weight"].append(entry)

    grouped_targets = conn.execute(
        "SELECT id, group_id, manually_grouped, pinned, domain FROM targets WHERE profile_id = ? AND group_id IS NOT NULL",
        (profile_id,),
    ).fetchall()

    for target_id, current_group_id, manually_grouped, pinned, domain in grouped_targets:
        if pinned:
            # SPEC.md §5.1: pinned has no decay-visibility carve-out like
            # manually_grouped's -- skip eviction/relocation/refiling
            # (same as Tier 0 below) *and* dead-weight flagging.
            continue

        weights = _group_weights(conn, profile_id, target_id, now_ms)
        home_weight = weights.get(current_group_id, 0.0)

        if mode == MODE_DEEP_CLEAN or not manually_grouped:
            best_other_group_id = None
            best_other_weight = 0.0
            for group_id, weight in weights.items():
                if group_id == current_group_id:
                    continue
                if weight > best_other_weight:
                    best_other_group_id, best_other_weight = group_id, weight

            weak_at_home = home_weight < home_weight_threshold
            strong_elsewhere = (
                best_other_group_id is not None
                and best_other_weight >= relocation_weight_threshold
                and best_other_weight > home_weight
            )

            if weak_at_home and strong_elsewhere:
                if not dry_run:
                    db.set_target_group(conn, profile_id, target_id, best_other_group_id, manually_grouped=False)
                result["relocations"].append(
                    {"target_id": target_id, "from_group": current_group_id, "to_group": best_other_group_id}
                )
                continue

            if weak_at_home:
                # "Weak everywhere" (SPEC.md §5.4). Always ungrouped here
                # -- it doesn't belong where it is either -- but whether
                # it goes to the clustering pool or straight to the
                # rundown depends on whether it looks like a genuine
                # one-off lookup, unless the user has set an explicit
                # per-domain closure preference (rules.py) that overrides
                # the default visit-count heuristic either way.
                score = scoring.target_score(conn, profile_id, target_id, now_ms)
                visits = db.visit_count(conn, profile_id, target_id)
                if not dry_run:
                    conn.execute(
                        "UPDATE targets SET group_id = NULL WHERE profile_id = ? AND id = ?",
                        (profile_id, target_id),
                    )
                    conn.commit()
                preference = rules.closure_preference_for_domain(conn, profile_id, domain)
                if preference == "protect":
                    result["refiled"].append({"target_id": target_id, "from_group": current_group_id})
                elif preference == "suggest" or (
                    score < QUICK_LOOKUP_SCORE_THRESHOLD and visits <= QUICK_LOOKUP_MAX_VISITS
                ):
                    result["quick_lookup"].append({"target_id": target_id, "from_group": current_group_id})
                else:
                    result["refiled"].append({"target_id": target_id, "from_group": current_group_id})
                continue

        # Well-homed (or, in basic mode only, Tier 0/manually_grouped,
        # which skips eviction/relocation entirely) -- still eligible for
        # dead-weight flagging; Tier 0 protects placement, not decay
        # visibility. (Pinned targets never reach here -- excluded above
        # entirely, regardless of mode.)
        entry = _dead_weight_entry(conn, profile_id, target_id, domain, now_ms)
        if entry:
            entry["group_id"] = current_group_id
            result["dead_weight"].append(entry)

    return result
