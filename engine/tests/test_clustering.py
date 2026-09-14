"""Tests for SPEC.md §5.1 Tier 2/3: clustering ungrouped tabs into new,
named groups.
"""

import sqlite3

import pytest

from tidepool_engine import bridge
from tidepool_engine.clustering import (
    DOCK_CLUSTER_EDGE_WEIGHT,
    MIN_CLUSTER_EDGE_WEIGHT,
    RELATED_DOMAIN_CONTENT_WEIGHT,
    SAME_DOMAIN_CONTENT_WEIGHT,
    TITLE_KEYWORD_CONTENT_WEIGHT,
    _content_similarity_weight,
    apply_clusters,
    cluster_apps,
    cluster_ungrouped_targets,
    suggest_cluster_name,
    suggest_dock_cluster_name,
)
from tidepool_engine.db import TargetInput, migrate, upsert_target
from tidepool_engine.embeddings import store_embedding
from tidepool_engine.graph import reinforce_edge


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.isolation_level = None
    c.execute("PRAGMA foreign_keys = ON")
    migrate(c, "test-profile")
    yield c


# --- naming --------------------------------------------------------------


def test_dominant_domain_wins_naming():
    name = suggest_cluster_name(
        titles=["A", "B", "C"],
        domains=["github.com", "github.com", "docs.rs"],
    )
    assert name == "Github"


def test_common_word_fallback_when_no_dominant_domain():
    name = suggest_cluster_name(
        titles=["Data 100 Lecture Notes", "Data 100 Homework 3"],
        domains=["a.example.com", "b.example.com"],
    )
    assert name == "Data"


def test_falls_back_to_generic_name_when_nothing_shared():
    name = suggest_cluster_name(titles=["Completely unrelated"], domains=[None])
    assert name == "New Group"


def test_subdomain_prefix_is_stripped_in_domain_naming():
    name = suggest_cluster_name(titles=["A", "B"], domains=["docs.google.com", "docs.google.com"])
    assert name == "Google"


# --- suggest_dock_cluster_name (dock clustering's naming, a product idea ---
# from this session -- must always describe real cluster contents, never
# fall back to a generic placeholder) ----------------------------------------


def test_dominant_category_wins_dock_naming():
    name = suggest_dock_cluster_name(
        titles=["Slack", "Zoom", "Notion"],
        app_bundle_ids=["com.tinyspeck.slackmacgap", "us.zoom.xos", "notion.id"],
    )
    assert name == "Communication"


def test_a_tied_category_split_is_not_dominant():
    """Strictly more than half, same rule as dominant-domain naming --
    a 50/50 split between two categories must not falsely claim either
    one as dominant."""
    name = suggest_dock_cluster_name(
        titles=["Slack", "Figma"],
        app_bundle_ids=["com.tinyspeck.slackmacgap", "com.figma.Desktop"],
    )
    assert name not in ("Communication", "Design")


def test_windows_exe_names_are_recognized_for_dock_categories():
    name = suggest_dock_cluster_name(titles=["Slack", "Zoom"], app_bundle_ids=[r"C:\...\slack.exe", r"C:\...\zoom.exe"])
    assert name == "Communication"


def test_unrecognized_apps_fall_back_to_their_real_names():
    name = suggest_dock_cluster_name(titles=["Widget Manager", "Gadget Tracker"], app_bundle_ids=[None, None])
    assert name == "Widget Manager & Gadget Tracker"


def test_dock_naming_fallback_truncates_large_clusters():
    name = suggest_dock_cluster_name(
        titles=["App A", "App B", "App C", "App D"], app_bundle_ids=[None, None, None, None]
    )
    assert name == "App A, App B + 2 more"


def test_dock_naming_fallback_handles_a_single_app():
    assert suggest_dock_cluster_name(titles=["Slack"], app_bundle_ids=[None]) == "Slack"


# --- clustering ------------------------------------------------------------


def _make_ungrouped(conn, url_hash, title="Example", domain="example.com"):
    return upsert_target(
        conn, "test-profile", TargetInput(kind="tab", title=title, url_hash=url_hash, domain=domain)
    )


def test_two_strongly_connected_ungrouped_targets_form_a_cluster(conn):
    a = _make_ungrouped(conn, "hash-a", title="GitHub A", domain="github.com")
    b = _make_ungrouped(conn, "hash-b", title="GitHub B", domain="github.com")
    reinforce_edge(conn, "test-profile", a, b, ts=1000, weight_delta=MIN_CLUSTER_EDGE_WEIGHT)

    proposals = cluster_ungrouped_targets(conn, "test-profile", now_ms=1000)
    assert len(proposals) == 1
    assert set(proposals[0]["target_ids"]) == {a, b}
    assert proposals[0]["suggested_name"] == "Github"


def test_edge_below_threshold_does_not_cluster(conn):
    # Distinct titles/domains -- default matching ones would add
    # same-domain content weight on top and confound this with the
    # content-similarity tests below.
    a = _make_ungrouped(conn, "hash-a", title="Weather Forecast", domain="alpha.com")
    b = _make_ungrouped(conn, "hash-b", title="Recipe Collection", domain="zephyr.org")
    reinforce_edge(conn, "test-profile", a, b, ts=1000, weight_delta=MIN_CLUSTER_EDGE_WEIGHT - 0.5)

    proposals = cluster_ungrouped_targets(conn, "test-profile", now_ms=1000)
    assert proposals == []


def test_isolated_ungrouped_target_does_not_form_a_cluster(conn):
    _make_ungrouped(conn, "hash-a")  # no edges at all

    proposals = cluster_ungrouped_targets(conn, "test-profile", now_ms=1000)
    assert proposals == []


def test_app_target_is_never_swept_into_a_cluster(conn):
    """Chrome has no concept of putting a native app in a tab group --
    even a strong co-occurrence edge to real tabs must not propose
    clustering an app into a group the extension has no way to create."""
    app = upsert_target(
        conn, "test-profile", TargetInput(kind="app", title="Slack", app_bundle_id="com.slack.app")
    )
    a = _make_ungrouped(conn, "hash-a", title="GitHub A", domain="github.com")
    b = _make_ungrouped(conn, "hash-b", title="GitHub B", domain="github.com")
    reinforce_edge(conn, "test-profile", app, a, ts=1000, weight_delta=MIN_CLUSTER_EDGE_WEIGHT * 3)
    reinforce_edge(conn, "test-profile", a, b, ts=1000, weight_delta=MIN_CLUSTER_EDGE_WEIGHT)

    proposals = cluster_ungrouped_targets(conn, "test-profile", now_ms=1000)

    assert len(proposals) == 1
    assert app not in proposals[0]["target_ids"]
    assert set(proposals[0]["target_ids"]) == {a, b}


def test_pinned_target_is_never_swept_into_a_cluster(conn):
    """SPEC.md §5.1: pinned is Tier 0 with no carve-out -- the concrete
    motivating incident is a competitor auto-assigning a pinned tab to a
    group, which is exactly what clustering would otherwise do here."""
    pinned = upsert_target(
        conn,
        "test-profile",
        TargetInput(kind="tab", title="Pinned A", url_hash="hash-pinned", domain="github.com", pinned=True),
    )
    b = _make_ungrouped(conn, "hash-b", title="GitHub B", domain="github.com")
    reinforce_edge(conn, "test-profile", pinned, b, ts=1000, weight_delta=MIN_CLUSTER_EDGE_WEIGHT)

    proposals = cluster_ungrouped_targets(conn, "test-profile", now_ms=1000)
    assert proposals == [], "a pinned target has no eligible ungrouped partner once excluded, so no cluster forms"


def test_transitive_chain_forms_one_cluster_via_connected_components(conn):
    a = _make_ungrouped(conn, "hash-a")
    b = _make_ungrouped(conn, "hash-b")
    c = _make_ungrouped(conn, "hash-c")
    # A-B and B-C are strongly connected, A-C has no direct edge -- should
    # still all land in one cluster via transitivity through B.
    reinforce_edge(conn, "test-profile", a, b, ts=1000, weight_delta=MIN_CLUSTER_EDGE_WEIGHT)
    reinforce_edge(conn, "test-profile", b, c, ts=1000, weight_delta=MIN_CLUSTER_EDGE_WEIGHT)

    proposals = cluster_ungrouped_targets(conn, "test-profile", now_ms=1000)
    assert len(proposals) == 1
    assert set(proposals[0]["target_ids"]) == {a, b, c}


def test_already_grouped_targets_are_excluded(conn):
    from tidepool_engine.db import GroupInput, create_group, set_target_group

    a = _make_ungrouped(conn, "hash-a")
    b = _make_ungrouped(conn, "hash-b")
    reinforce_edge(conn, "test-profile", a, b, ts=1000, weight_delta=MIN_CLUSTER_EDGE_WEIGHT)

    group_id = create_group(conn, "test-profile", GroupInput(name="Existing"))
    set_target_group(conn, "test-profile", a, group_id)

    # `a` is now grouped -- only `b` remains ungrouped, which alone can't
    # meet MIN_CLUSTER_SIZE, so no proposal should come out.
    proposals = cluster_ungrouped_targets(conn, "test-profile", now_ms=1000)
    assert proposals == []


def test_decayed_edge_weight_is_used_not_raw_weight(conn):
    # Distinct titles/domains -- see test_edge_below_threshold_does_not_cluster.
    a = _make_ungrouped(conn, "hash-a", title="Weather Forecast", domain="alpha.com")
    b = _make_ungrouped(conn, "hash-b", title="Recipe Collection", domain="zephyr.org")
    # Reinforce well above threshold, but check far enough in the future
    # that decay should have brought it below threshold.
    reinforce_edge(conn, "test-profile", a, b, ts=0, weight_delta=MIN_CLUSTER_EDGE_WEIGHT * 1.01)

    from tidepool_engine.scoring import DEFAULT_HALF_LIFE_DAYS
    from tidepool_engine.db import DAY_MS

    far_future = int(DEFAULT_HALF_LIFE_DAYS * 10 * DAY_MS)  # ~10 half-lives later
    proposals = cluster_ungrouped_targets(conn, "test-profile", now_ms=far_future)
    assert proposals == [], "a heavily decayed edge should no longer justify clustering"


# --- content similarity -----------------------------------------------------


def test_same_domain_scores_the_strong_weight():
    weight = _content_similarity_weight("Weather Forecast", "example.com", "Recipe Collection", "example.com")
    assert weight == SAME_DOMAIN_CONTENT_WEIGHT


def test_related_subdomain_scores_the_weaker_weight():
    weight = _content_similarity_weight("Docs", "docs.google.com", "Mail", "mail.google.com")
    assert weight == RELATED_DOMAIN_CONTENT_WEIGHT


def test_shared_title_keyword_scores_its_own_weight():
    weight = _content_similarity_weight("Season 2 Episode Guide", "alpha.com", "Episode Rankings", "zephyr.org")
    assert weight == TITLE_KEYWORD_CONTENT_WEIGHT


def test_unrelated_titles_and_domains_score_zero():
    weight = _content_similarity_weight("Weather Forecast", "alpha.com", "Recipe Collection", "zephyr.org")
    assert weight == 0.0


def test_signals_stack_when_both_match():
    weight = _content_similarity_weight(
        "Season 2 Episode Guide", "docs.google.com", "Episode Rankings", "mail.google.com"
    )
    assert weight == RELATED_DOMAIN_CONTENT_WEIGHT + TITLE_KEYWORD_CONTENT_WEIGHT


def test_same_domain_alone_clusters_two_targets_with_zero_behavioral_signal(conn):
    """The concrete case content similarity was added for: two tabs that
    have never co-occurred (no edge at all) but are obviously related by
    content still get suggested as a group."""
    a = _make_ungrouped(conn, "hash-a", title="Document One", domain="example.com")
    b = _make_ungrouped(conn, "hash-b", title="Document Two", domain="example.com")

    proposals = cluster_ungrouped_targets(conn, "test-profile", now_ms=1000)
    assert len(proposals) == 1
    assert set(proposals[0]["target_ids"]) == {a, b}


def test_related_domain_alone_does_not_cluster_two_targets(conn):
    """A weaker content signal shouldn't single-handedly create a group
    out of two tabs with no other relationship -- it needs to combine
    with something else."""
    a = _make_ungrouped(conn, "hash-a", title="Docs Home", domain="docs.google.com")
    b = _make_ungrouped(conn, "hash-b", title="Mail Inbox", domain="mail.google.com")

    proposals = cluster_ungrouped_targets(conn, "test-profile", now_ms=1000)
    assert proposals == []


def test_related_domain_plus_shared_keyword_together_cross_the_threshold(conn):
    """Two weak content signals combining is exactly the "complement, not
    override" behavior -- neither alone reaches MIN_CLUSTER_EDGE_WEIGHT,
    together they do."""
    a = _make_ungrouped(conn, "hash-a", title="Quarterly Budget Report", domain="docs.google.com")
    b = _make_ungrouped(conn, "hash-b", title="Budget Planning Notes", domain="mail.google.com")
    assert RELATED_DOMAIN_CONTENT_WEIGHT + TITLE_KEYWORD_CONTENT_WEIGHT >= MIN_CLUSTER_EDGE_WEIGHT

    proposals = cluster_ungrouped_targets(conn, "test-profile", now_ms=1000)
    assert len(proposals) == 1
    assert set(proposals[0]["target_ids"]) == {a, b}


def test_weak_content_signal_combines_with_weak_behavioral_signal(conn):
    """A pair that's individually too weak on either axis alone (a small
    residual edge plus a single shared title keyword) should still
    cluster once combined -- this is the actual motivating gap: tabs
    on the same topic visited too far apart for a strong behavioral edge
    to form, but with *some* prior interaction between them."""
    a = _make_ungrouped(conn, "hash-a", title="Season 2 Episode Guide", domain="alpha.com")
    b = _make_ungrouped(conn, "hash-b", title="Episode Rankings", domain="zephyr.org")
    residual_behavioral = MIN_CLUSTER_EDGE_WEIGHT - TITLE_KEYWORD_CONTENT_WEIGHT + 0.01
    assert residual_behavioral < MIN_CLUSTER_EDGE_WEIGHT, "must be too weak alone, to prove combination is doing the work"
    reinforce_edge(conn, "test-profile", a, b, ts=1000, weight_delta=residual_behavioral)

    proposals = cluster_ungrouped_targets(conn, "test-profile", now_ms=1000)
    assert len(proposals) == 1
    assert set(proposals[0]["target_ids"]) == {a, b}


# --- real embedding similarity (SPEC.md §5.1 Tier 2 v1 scope) --------------
# Embeddings are written directly via embeddings.store_embedding -- these
# tests never touch the real fastembed model, same offline-safe pattern
# as test_embeddings.py.


def test_similar_embeddings_alone_cluster_two_targets_with_no_other_signal(conn):
    """The concrete case real embeddings were added for: two tabs that
    share no domain, no title word, and have never co-occurred, but are
    semantically related (e.g. "Best cast iron skillets" vs. "How to
    season carbon steel pans") -- title/domain matching is structurally
    blind to this; embedding similarity alone should still cluster them.
    """
    a = _make_ungrouped(conn, "hash-a", title="Best cast iron skillets", domain="alpha.com")
    b = _make_ungrouped(conn, "hash-b", title="How to season carbon steel", domain="zephyr.org")
    store_embedding(conn, "test-profile", a, "hash-a-content", [1.0, 0.0, 0.0])
    store_embedding(conn, "test-profile", b, "hash-b-content", [0.99, 0.01, 0.0])

    proposals = cluster_ungrouped_targets(conn, "test-profile", now_ms=1000)
    assert len(proposals) == 1
    assert set(proposals[0]["target_ids"]) == {a, b}


def test_dissimilar_embeddings_do_not_cluster(conn):
    a = _make_ungrouped(conn, "hash-a", title="Recipe Collection", domain="alpha.com")
    b = _make_ungrouped(conn, "hash-b", title="Tax Forms Archive", domain="zephyr.org")
    store_embedding(conn, "test-profile", a, "hash-a-content", [1.0, 0.0, 0.0])
    store_embedding(conn, "test-profile", b, "hash-b-content", [0.0, 1.0, 0.0])

    proposals = cluster_ungrouped_targets(conn, "test-profile", now_ms=1000)
    assert proposals == []


def test_a_target_with_no_embedding_yet_still_falls_back_to_title_domain_signal(conn):
    """A missing embedding (extraction failed, or the periodic pass
    hasn't caught up) must not suppress the existing title/domain
    fallback -- graceful degradation, not an all-or-nothing switch."""
    a = _make_ungrouped(conn, "hash-a", title="Doc One", domain="example.com")
    b = _make_ungrouped(conn, "hash-b", title="Doc Two", domain="example.com")
    # No embeddings stored for either -- same-domain alone must still work.

    proposals = cluster_ungrouped_targets(conn, "test-profile", now_ms=1000)
    assert len(proposals) == 1
    assert set(proposals[0]["target_ids"]) == {a, b}


# --- apply_clusters ---------------------------------------------------------


def test_apply_clusters_creates_groups_and_assigns_members_not_tier_0(conn):
    a = _make_ungrouped(conn, "hash-a", title="GitHub A", domain="github.com")
    b = _make_ungrouped(conn, "hash-b", title="GitHub B", domain="github.com")

    group_ids = apply_clusters(
        conn, "test-profile", [{"target_ids": [a, b], "suggested_name": "Github"}]
    )
    assert len(group_ids) == 1
    group_id = group_ids[0]

    name, source = conn.execute("SELECT name, source FROM groups WHERE id = ?", (group_id,)).fetchone()
    assert name == "Github"
    assert source == "engine"

    for target_id in (a, b):
        stored_group_id, manually_grouped = conn.execute(
            "SELECT group_id, manually_grouped FROM targets WHERE id = ?", (target_id,)
        ).fetchone()
        assert stored_group_id == group_id
        assert manually_grouped == 0, "engine-created placement is not Tier 0 -- it can still be relocated later"


# --- cluster_apps (dock clustering, a product idea from this session, --------
# not in SPEC.md) --------------------------------------------------------------


def _app(conn, bundle_id, title="App"):
    return upsert_target(conn, "test-profile", TargetInput(kind="app", title=title, app_bundle_id=bundle_id))


def test_two_strongly_connected_apps_form_a_cluster(conn):
    a = _app(conn, "com.example.a", title="Slack")
    b = _app(conn, "com.example.b", title="Zoom")
    reinforce_edge(conn, "test-profile", a, b, ts=1000, weight_delta=DOCK_CLUSTER_EDGE_WEIGHT + 1.0)

    proposals = cluster_apps(conn, "test-profile", now_ms=1000)

    assert len(proposals) == 1
    assert set(proposals[0]["target_ids"]) == {a, b}


def test_edge_below_threshold_does_not_cluster_apps(conn):
    a = _app(conn, "com.example.a", title="Slack")
    b = _app(conn, "com.example.b", title="Zoom")
    reinforce_edge(conn, "test-profile", a, b, ts=1000, weight_delta=DOCK_CLUSTER_EDGE_WEIGHT - 0.5)

    assert cluster_apps(conn, "test-profile", now_ms=1000) == []


def test_manually_positioned_app_is_never_swept_into_a_dock_cluster(conn):
    """Same Tier 0 reasoning as pinned tabs being excluded from
    cluster_ungrouped_targets -- an app the user has manually fixed in
    the dock shouldn't be auto-assigned to a cluster without consent."""
    fixed = _app(conn, "com.example.fixed", title="Slack")
    conn.execute("UPDATE targets SET dock_manually_positioned = 1 WHERE id = ?", (fixed,))
    other = _app(conn, "com.example.other", title="Zoom")
    reinforce_edge(conn, "test-profile", fixed, other, ts=1000, weight_delta=DOCK_CLUSTER_EDGE_WEIGHT + 1.0)

    assert cluster_apps(conn, "test-profile", now_ms=1000) == [], "no eligible partner remains once the fixed app is excluded"


def test_tabs_are_never_included_in_dock_clusters(conn):
    """The inverse of cluster_ungrouped_targets excluding apps -- Chrome
    tabs have no place in a dock-icon clustering, and there's no
    "content" signal here that could accidentally pull one in anyway."""
    app_a = _app(conn, "com.example.a", title="Slack")
    app_b = _app(conn, "com.example.b", title="Zoom")
    tab = upsert_target(conn, "test-profile", TargetInput(kind="tab", title="A Tab", url_hash="hash-tab"))
    reinforce_edge(conn, "test-profile", app_a, app_b, ts=1000, weight_delta=DOCK_CLUSTER_EDGE_WEIGHT + 1.0)
    reinforce_edge(conn, "test-profile", app_a, tab, ts=1000, weight_delta=DOCK_CLUSTER_EDGE_WEIGHT + 1.0)

    [proposal] = cluster_apps(conn, "test-profile", now_ms=1000)
    assert tab not in proposal["target_ids"]
    assert set(proposal["target_ids"]) == {app_a, app_b}


def test_decayed_edge_weight_is_used_for_dock_clustering_too(conn):
    a = _app(conn, "com.example.a", title="Slack")
    b = _app(conn, "com.example.b", title="Zoom")
    # A large raw weight, reinforced long enough ago that it must have
    # decayed below threshold by `now` -- same decay-at-query-time
    # requirement as every other clustering/scoring path in this engine.
    reinforce_edge(conn, "test-profile", a, b, ts=0, weight_delta=1000.0)

    seventeen_years_ms = 17 * 365 * 24 * 60 * 60 * 1000
    assert cluster_apps(conn, "test-profile", now_ms=seventeen_years_ms) == []


def test_dock_cluster_name_reflects_a_dominant_category(conn):
    """Explicit product requirement: the name must accurately account
    for what's inside -- both known-communication apps get named after
    their shared category, not a generic placeholder."""
    a = _app(conn, "com.tinyspeck.slackmacgap", title="Slack")
    b = _app(conn, "us.zoom.xos", title="Zoom")
    reinforce_edge(conn, "test-profile", a, b, ts=1000, weight_delta=DOCK_CLUSTER_EDGE_WEIGHT + 1.0)

    [proposal] = cluster_apps(conn, "test-profile", now_ms=1000)
    assert proposal["suggested_name"] == "Communication"


def test_dock_cluster_name_falls_back_to_real_app_names_not_a_placeholder(conn):
    """No recognized category for either app -- the name must still
    accurately describe the cluster's real contents, never a generic
    placeholder like "New Group"."""
    a = _app(conn, "com.example.unknown-a", title="Widget Manager")
    b = _app(conn, "com.example.unknown-b", title="Gadget Tracker")
    reinforce_edge(conn, "test-profile", a, b, ts=1000, weight_delta=DOCK_CLUSTER_EDGE_WEIGHT + 1.0)

    [proposal] = cluster_apps(conn, "test-profile", now_ms=1000)
    assert proposal["suggested_name"] in ("Widget Manager & Gadget Tracker", "Gadget Tracker & Widget Manager")
    assert proposal["suggested_name"] != "New Group"


def test_bridge_request_dock_clusters(conn):
    from tidepool_engine.db import now_ms

    a = _app(conn, "com.example.a", title="Slack")
    b = _app(conn, "com.example.b", title="Zoom")
    # request_dock_clusters reads real wall-clock time internally (it
    # takes no now_ms parameter, unlike the pure cluster_apps function
    # tested above), so the edge needs a recent timestamp -- an old one
    # like the other tests in this file use would decay away by the
    # time this handler actually runs.
    reinforce_edge(conn, "test-profile", a, b, ts=now_ms(), weight_delta=DOCK_CLUSTER_EDGE_WEIGHT + 1.0)

    response = bridge.handle_message(conn, "test-profile", {"type": "request_dock_clusters"})
    assert response["type"] == "dock_clusters"
    assert len(response["clusters"]) == 1
    assert set(response["clusters"][0]["target_ids"]) == {a, b}
