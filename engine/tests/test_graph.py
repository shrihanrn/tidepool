"""Tests for SPEC.md §5.2 co-occurrence graph."""

import sqlite3

import pytest

from tidepool_engine.db import TargetInput, insert_event, migrate, upsert_target
from tidepool_engine.graph import SWITCH_WINDOW_MS, edges_for_target, reinforce_edge, record_transition


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.isolation_level = None
    c.execute("PRAGMA foreign_keys = ON")
    migrate(c, "test-profile")
    yield c


def _make_target(conn, url_hash, title="Example"):
    return upsert_target(
        conn, "test-profile", TargetInput(kind="tab", title=title, url_hash=url_hash, domain="example.com")
    )


def test_reinforce_edge_accumulates_weight(conn):
    a = _make_target(conn, "hash-a")
    b = _make_target(conn, "hash-b")

    reinforce_edge(conn, "test-profile", a, b, 1000, 1.0)
    reinforce_edge(conn, "test-profile", a, b, 2000, 1.5)

    weight, last_reinforced = conn.execute(
        "SELECT weight, last_reinforced FROM edges WHERE profile_id = ?", ("test-profile",)
    ).fetchone()
    assert weight == pytest.approx(2.5)
    assert last_reinforced == 2000


def test_reinforce_edge_is_a_noop_for_self_loops(conn):
    a = _make_target(conn, "hash-a")
    reinforce_edge(conn, "test-profile", a, a, 1000, 1.0)

    count = conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0]
    assert count == 0


def test_reinforce_edge_canonical_ordering_is_direction_independent(conn):
    a = _make_target(conn, "hash-a")
    b = _make_target(conn, "hash-b")

    reinforce_edge(conn, "test-profile", a, b, 1000, 1.0)
    reinforce_edge(conn, "test-profile", b, a, 2000, 1.0)  # reversed direction

    count = conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0]
    assert count == 1, "A->B and B->A must land on the same row, not two"

    weight = conn.execute("SELECT weight FROM edges").fetchone()[0]
    assert weight == pytest.approx(2.0)


def test_record_transition_creates_edge_for_a_real_switch(conn):
    a = _make_target(conn, "hash-a")
    b = _make_target(conn, "hash-b")

    id_a = insert_event(conn, "test-profile", a, "focus", 1000, 5000)
    result = record_transition(conn, "test-profile", a, 1000, id_a, 1.0)
    assert result is None, "the very first focus event for a profile has nothing to transition from"

    id_b = insert_event(conn, "test-profile", b, "focus", 6000, 3000)
    result = record_transition(conn, "test-profile", b, 6000, id_b, 1.0)
    assert result == tuple(sorted((a, b)))

    count = conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0]
    assert count == 1


def test_record_transition_ignores_same_target_refocus(conn):
    a = _make_target(conn, "hash-a")

    id1 = insert_event(conn, "test-profile", a, "focus", 1000, 5000)
    record_transition(conn, "test-profile", a, 1000, id1, 1.0)

    id2 = insert_event(conn, "test-profile", a, "focus", 6000, 3000)
    result = record_transition(conn, "test-profile", a, 6000, id2, 1.0)

    assert result is None
    count = conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0]
    assert count == 0


def test_record_transition_ignores_switches_outside_the_window(conn):
    a = _make_target(conn, "hash-a")
    b = _make_target(conn, "hash-b")

    id_a = insert_event(conn, "test-profile", a, "focus", 1000, 5000)
    record_transition(conn, "test-profile", a, 1000, id_a, 1.0)

    far_later = 1000 + SWITCH_WINDOW_MS + 1
    id_b = insert_event(conn, "test-profile", b, "focus", far_later, 3000)
    result = record_transition(conn, "test-profile", b, far_later, id_b, 1.0)

    assert result is None
    count = conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0]
    assert count == 0


def test_edges_for_target_returns_decayed_weights_sorted_descending(conn):
    a = _make_target(conn, "hash-a")
    b = _make_target(conn, "hash-b")
    c = _make_target(conn, "hash-c")

    now = 1_000_000
    reinforce_edge(conn, "test-profile", a, b, now - 1000, 5.0)  # recent, strong
    reinforce_edge(conn, "test-profile", a, c, now - 1000, 1.0)  # recent, weak

    results = edges_for_target(conn, "test-profile", a, now)
    assert [other for other, _ in results] == [b, c]


def test_edges_for_target_resolves_other_id_regardless_of_which_side_target_is_on(conn):
    a = _make_target(conn, "hash-a")
    b = _make_target(conn, "hash-b")

    # Canonical ordering may put `a` as either a_id or b_id depending on
    # the hash comparison -- edges_for_target must resolve "the other
    # one" correctly either way, not just when the target happens to be
    # stored as a_id.
    reinforce_edge(conn, "test-profile", a, b, 1000, 1.0)

    results_from_a = edges_for_target(conn, "test-profile", a, 1000)
    results_from_b = edges_for_target(conn, "test-profile", b, 1000)

    assert results_from_a == [(b, pytest.approx(1.0))]
    assert results_from_b == [(a, pytest.approx(1.0))]
