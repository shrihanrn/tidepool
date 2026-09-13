"""Tests for SPEC.md §5.1 Tier 2/3: clustering ungrouped tabs into new,
named groups.
"""

import sqlite3

import pytest

from tidepool_engine.clustering import (
    MIN_CLUSTER_EDGE_WEIGHT,
    RELATED_DOMAIN_CONTENT_WEIGHT,
    SAME_DOMAIN_CONTENT_WEIGHT,
    TITLE_KEYWORD_CONTENT_WEIGHT,
    _content_similarity_weight,
    apply_clusters,
    cluster_ungrouped_targets,
    suggest_cluster_name,
)
from tidepool_engine.db import TargetInput, migrate, upsert_target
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
