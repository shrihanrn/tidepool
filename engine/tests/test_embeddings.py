"""Tests for SPEC.md §5.1 Tier 2 v1 scope: real embeddings-based content
analysis. Never touches the real fastembed model -- every test that
needs an "embed function" passes a small deterministic fake, so this
suite stays fast and offline-safe like the rest of the engine's tests.
"""

import sqlite3

import pytest

from tidepool_engine import bridge
from tidepool_engine.db import TargetInput, migrate, upsert_target
from tidepool_engine.embeddings import (
    cosine_similarity,
    get_embeddings_for_targets,
    pending_targets,
    process_pending,
    queue_pending_text,
    store_embedding,
)


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.isolation_level = None
    c.execute("PRAGMA foreign_keys = ON")
    migrate(c, "test-profile")
    yield c


def _tab(conn, url_hash, title="Tab"):
    return upsert_target(conn, "test-profile", TargetInput(kind="tab", title=title, url_hash=url_hash))


def _fake_embed(text: str) -> list[float]:
    """Deterministic, dependency-free stand-in for the real model: maps
    a string to a fixed small vector via a simple, reproducible scheme
    (not remotely semantic -- just enough structure for tests to assert
    "same text -> same vector" and "different text -> different vector").
    """
    return [float((hash((text, i)) % 1000)) for i in range(4)]


# --- cosine_similarity (pure function) --------------------------------------


def test_identical_vectors_have_similarity_one():
    assert cosine_similarity([1.0, 2.0, 3.0], [1.0, 2.0, 3.0]) == pytest.approx(1.0)


def test_orthogonal_vectors_have_similarity_zero():
    assert cosine_similarity([1.0, 0.0], [0.0, 1.0]) == pytest.approx(0.0)


def test_opposite_vectors_have_similarity_negative_one():
    assert cosine_similarity([1.0, 0.0], [-1.0, 0.0]) == pytest.approx(-1.0)


def test_mismatched_lengths_return_zero_not_an_error():
    assert cosine_similarity([1.0, 2.0], [1.0, 2.0, 3.0]) == 0.0


def test_zero_vector_returns_zero_not_a_divide_by_zero_error():
    assert cosine_similarity([0.0, 0.0], [1.0, 1.0]) == 0.0


# --- queue_pending_text: content-hash dedup ---------------------------------


def test_new_text_is_queued(conn):
    tab = _tab(conn, "url-a")

    queue_pending_text(conn, "test-profile", tab, "hello world")

    pending = pending_targets(conn, "test-profile")
    assert len(pending) == 1
    assert pending[0][0] == tab
    assert pending[0][2] == "hello world"


def test_same_content_is_not_requeued_once_already_embedded(conn):
    tab = _tab(conn, "url-a")
    queue_pending_text(conn, "test-profile", tab, "hello world")
    (target_id, content_hash, page_text) = pending_targets(conn, "test-profile")[0]
    store_embedding(conn, "test-profile", target_id, content_hash, [1.0, 2.0, 3.0])

    # Same exact text again -- already embedded, nothing to do.
    queue_pending_text(conn, "test-profile", tab, "hello world")

    assert pending_targets(conn, "test-profile") == []


def test_changed_content_is_requeued_even_if_already_embedded(conn):
    tab = _tab(conn, "url-a")
    queue_pending_text(conn, "test-profile", tab, "hello world")
    (target_id, content_hash, _) = pending_targets(conn, "test-profile")[0]
    store_embedding(conn, "test-profile", target_id, content_hash, [1.0, 2.0, 3.0])

    # Genuinely different text (e.g. the page re-rendered) -- must be
    # re-queued, not silently skipped.
    queue_pending_text(conn, "test-profile", tab, "goodbye world")

    pending = pending_targets(conn, "test-profile")
    assert len(pending) == 1
    assert pending[0][2] == "goodbye world"


def test_store_embedding_clears_the_pending_row(conn):
    tab = _tab(conn, "url-a")
    queue_pending_text(conn, "test-profile", tab, "hello world")
    (target_id, content_hash, _) = pending_targets(conn, "test-profile")[0]

    store_embedding(conn, "test-profile", target_id, content_hash, [1.0, 2.0, 3.0])

    assert pending_targets(conn, "test-profile") == []


# --- process_pending (synchronous convenience path, tests only) ------------


def test_process_pending_embeds_and_clears_everything_queued(conn):
    tab_a = _tab(conn, "url-a")
    tab_b = _tab(conn, "url-b")
    queue_pending_text(conn, "test-profile", tab_a, "content a")
    queue_pending_text(conn, "test-profile", tab_b, "content b")

    processed = process_pending(conn, "test-profile", embed_fn=_fake_embed)

    assert processed == 2
    assert pending_targets(conn, "test-profile") == []
    stored = get_embeddings_for_targets(conn, "test-profile", [tab_a, tab_b])
    assert set(stored.keys()) == {tab_a, tab_b}
    assert stored[tab_a] == _fake_embed("content a")


def test_process_pending_is_a_no_op_with_nothing_queued(conn):
    assert process_pending(conn, "test-profile", embed_fn=_fake_embed) == 0


# --- get_embeddings_for_targets ---------------------------------------------


def test_get_embeddings_for_targets_omits_targets_with_no_embedding_yet(conn):
    tab_with = _tab(conn, "url-a")
    tab_without = _tab(conn, "url-b")
    store_embedding(conn, "test-profile", tab_with, "hash", [1.0, 2.0])

    result = get_embeddings_for_targets(conn, "test-profile", [tab_with, tab_without])

    assert set(result.keys()) == {tab_with}


def test_get_embeddings_for_targets_empty_list_returns_empty_dict(conn):
    assert get_embeddings_for_targets(conn, "test-profile", []) == {}


# --- bridge wiring (handle_event) -------------------------------------------


def test_focus_event_with_page_text_queues_a_pending_embedding(conn):
    """End-to-end check that bridge.handle_event's wiring actually stages
    page text for embedding, not just queue_pending_text called directly
    like every other test in this file. Never touches the real model --
    handle_event only ever hashes/stages, the real embed call happens in
    main.py's periodic loop, which this test doesn't exercise."""
    ack = bridge.handle_event(
        conn,
        "test-profile",
        {
            "type": "event",
            "kind": "focus",
            "target": {
                "kind": "tab",
                "url": "https://example.com/article",
                "title": "Example Article",
                "page_text": "Some real page content here.",
            },
            "ts": 1000,
            "duration_ms": 5000,
        },
    )
    assert ack["type"] == "ack"
    target_id = ack["target_id"]

    pending = pending_targets(conn, "test-profile")
    assert len(pending) == 1
    assert pending[0][0] == target_id
    assert pending[0][2] == "Some real page content here."


def test_focus_event_without_page_text_queues_nothing(conn):
    ack = bridge.handle_event(
        conn,
        "test-profile",
        {
            "type": "event",
            "kind": "focus",
            "target": {"kind": "tab", "url": "https://example.com/no-text", "title": "No Text"},
            "ts": 1000,
            "duration_ms": 5000,
        },
    )
    assert ack["type"] == "ack"
    assert pending_targets(conn, "test-profile") == []


def test_app_focus_event_with_page_text_is_ignored(conn):
    """page_text only ever applies to tabs -- apps have no page-text
    concept. An app target carrying the field anyway (shouldn't happen
    in practice, but handle_event must not misbehave) is simply ignored."""
    ack = bridge.handle_event(
        conn,
        "test-profile",
        {
            "type": "event",
            "kind": "focus",
            "target": {"kind": "app", "app_bundle_id": "com.example.app", "title": "App", "page_text": "irrelevant"},
            "ts": 1000,
            "duration_ms": 5000,
        },
    )
    assert ack["type"] == "ack"
    assert pending_targets(conn, "test-profile") == []
