"""Tests for SPEC.md §5.1 Tier 1: corrections-become-rules and the
domain-rule gap-filler.
"""

import sqlite3

import pytest

from tidepool_engine.db import GroupInput, TargetInput, create_group, insert_event, migrate, upsert_target
from tidepool_engine.rules import apply_domain_rule_if_gap, closure_preference_for_domain, record_correction


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.isolation_level = None
    c.execute("PRAGMA foreign_keys = ON")
    migrate(c, "test-profile")
    yield c


# --- moved_tab ---------------------------------------------------------


def test_moved_tab_sets_group_and_manually_grouped(conn):
    group_id = create_group(conn, "test-profile", GroupInput(name="Work"))
    target_id = upsert_target(
        conn, "test-profile", TargetInput(kind="tab", title="Example", url_hash="hash-a", domain="github.com")
    )

    response = record_correction(
        conn, "test-profile", {"action": "moved_tab", "target_id": target_id, "to_group": group_id}
    )
    assert response == {"type": "ack"}

    stored_group_id, manually_grouped = conn.execute(
        "SELECT group_id, manually_grouped FROM targets WHERE id = ?", (target_id,)
    ).fetchone()
    assert stored_group_id == group_id
    assert manually_grouped == 1


def test_moved_tab_with_a_domain_creates_a_generalizable_rule(conn):
    group_id = create_group(conn, "test-profile", GroupInput(name="Work"))
    target_id = upsert_target(
        conn, "test-profile", TargetInput(kind="tab", title="Example", url_hash="hash-a", domain="github.com")
    )

    record_correction(conn, "test-profile", {"action": "moved_tab", "target_id": target_id, "to_group": group_id})

    action = conn.execute(
        "SELECT action FROM rules WHERE profile_id = 'test-profile' AND kind = 'domain_group' AND pattern = 'github.com'"
    ).fetchone()
    assert action == (group_id,)


def test_moved_tab_without_a_domain_creates_no_rule(conn):
    group_id = create_group(conn, "test-profile", GroupInput(name="Work"))
    target_id = upsert_target(
        conn, "test-profile", TargetInput(kind="app", title="Some App", app_bundle_id="com.example.app")
    )

    record_correction(conn, "test-profile", {"action": "moved_tab", "target_id": target_id, "to_group": group_id})

    count = conn.execute("SELECT COUNT(*) FROM rules").fetchone()[0]
    assert count == 0


def test_moved_tab_missing_fields_errors(conn):
    response = record_correction(conn, "test-profile", {"action": "moved_tab", "target_id": "x"})
    assert response["type"] == "error"


# --- recolored_group / reordered_group ----------------------------------


def test_recolored_group_updates_color_and_flag(conn):
    group_id = create_group(conn, "test-profile", GroupInput(name="Work", color="grey"))

    response = record_correction(
        conn, "test-profile", {"action": "recolored_group", "group_id": group_id, "color": "blue"}
    )
    assert response == {"type": "ack"}

    color, manually_colored = conn.execute(
        "SELECT color, manually_colored FROM groups WHERE id = ?", (group_id,)
    ).fetchone()
    assert color == "blue"
    assert manually_colored == 1


def test_reordered_group_freezes_immediately_for_an_infrequent_reorganizer(conn):
    """A profile with no reorder history yet is treated as infrequent
    (INFREQUENT_FREEZE_DRAGS=1) -- one drag is enough to freeze."""
    group_id = create_group(conn, "test-profile", GroupInput(name="Work", position=0))

    response = record_correction(
        conn, "test-profile", {"action": "reordered_group", "group_id": group_id, "position": 4}
    )
    assert response == {"type": "ack", "frozen": True}

    position, manually_positioned = conn.execute(
        "SELECT position, manually_positioned FROM groups WHERE id = ?", (group_id,)
    ).fetchone()
    assert position == 4
    assert manually_positioned == 1


def test_reordered_group_needs_two_drags_for_a_frequent_reorganizer(conn):
    """Once a profile has reordered more than FREQUENT_REORGANIZER_THRESHOLD
    times total, a single drag on a *new* group is treated as weaker
    evidence of a lasting preference -- it takes a second drag on that
    same group to freeze it."""
    from tidepool_engine.rules import FREQUENT_REORGANIZER_THRESHOLD

    filler_group = create_group(conn, "test-profile", GroupInput(name="Filler"))
    for i in range(FREQUENT_REORGANIZER_THRESHOLD + 1):
        record_correction(
            conn, "test-profile", {"action": "reordered_group", "group_id": filler_group, "position": i}
        )

    new_group = create_group(conn, "test-profile", GroupInput(name="New", position=0))

    first = record_correction(
        conn, "test-profile", {"action": "reordered_group", "group_id": new_group, "position": 3}
    )
    assert first == {"type": "ack", "frozen": False}
    manually_positioned = conn.execute(
        "SELECT manually_positioned FROM groups WHERE id = ?", (new_group,)
    ).fetchone()[0]
    assert manually_positioned == 0

    second = record_correction(
        conn, "test-profile", {"action": "reordered_group", "group_id": new_group, "position": 5}
    )
    assert second == {"type": "ack", "frozen": True}
    position, manually_positioned = conn.execute(
        "SELECT position, manually_positioned FROM groups WHERE id = ?", (new_group,)
    ).fetchone()
    assert position == 5
    assert manually_positioned == 1


def test_unknown_correction_action_errors(conn):
    response = record_correction(conn, "test-profile", {"action": "some_future_action"})
    assert response["type"] == "error"


# --- closure preference ----------------------------------------------------


def test_set_closure_preference_persists_and_is_readable(conn):
    response = record_correction(
        conn, "test-profile", {"action": "set_closure_preference", "domain": "instacart.com", "preference": "suggest"}
    )
    assert response == {"type": "ack"}
    assert closure_preference_for_domain(conn, "test-profile", "instacart.com") == "suggest"


def test_set_closure_preference_most_recent_wins(conn):
    record_correction(
        conn, "test-profile", {"action": "set_closure_preference", "domain": "instacart.com", "preference": "suggest"}
    )
    record_correction(
        conn, "test-profile", {"action": "set_closure_preference", "domain": "instacart.com", "preference": "protect"}
    )
    assert closure_preference_for_domain(conn, "test-profile", "instacart.com") == "protect"


def test_set_closure_preference_rejects_invalid_preference(conn):
    response = record_correction(
        conn, "test-profile", {"action": "set_closure_preference", "domain": "instacart.com", "preference": "delete"}
    )
    assert response["type"] == "error"


def test_set_closure_preference_missing_fields_errors(conn):
    response = record_correction(conn, "test-profile", {"action": "set_closure_preference", "domain": "instacart.com"})
    assert response["type"] == "error"


def test_closure_preference_returns_none_when_unset(conn):
    assert closure_preference_for_domain(conn, "test-profile", "unknown.com") is None


def test_closure_preference_returns_none_for_no_domain(conn):
    assert closure_preference_for_domain(conn, "test-profile", None) is None


# --- domain rule gap-filler ----------------------------------------------


def test_domain_rule_applies_when_no_signal_exists(conn):
    group_id = create_group(conn, "test-profile", GroupInput(name="Work"))
    # Teach the rule via a correction on one tab...
    taught_target = upsert_target(
        conn, "test-profile", TargetInput(kind="tab", title="A", url_hash="hash-a", domain="github.com")
    )
    record_correction(conn, "test-profile", {"action": "moved_tab", "target_id": taught_target, "to_group": group_id})

    # ...and a brand new tab from the same domain, with zero behavioral
    # history, should get the gap-filler suggestion.
    new_target = upsert_target(
        conn, "test-profile", TargetInput(kind="tab", title="B", url_hash="hash-b", domain="github.com")
    )
    suggestion = apply_domain_rule_if_gap(conn, "test-profile", new_target, "github.com", now_ms=10_000_000)
    assert suggestion == group_id


def test_domain_rule_does_not_apply_once_real_signal_exists(conn):
    group_id = create_group(conn, "test-profile", GroupInput(name="Work"))
    taught_target = upsert_target(
        conn, "test-profile", TargetInput(kind="tab", title="A", url_hash="hash-a", domain="github.com")
    )
    record_correction(conn, "test-profile", {"action": "moved_tab", "target_id": taught_target, "to_group": group_id})

    # This target has a real edge (behavioral signal) -- the gap-filler
    # must not override that, per the content-is-a-gap-filler decision.
    other_target = upsert_target(
        conn, "test-profile", TargetInput(kind="tab", title="Other", url_hash="hash-other")
    )
    from tidepool_engine.graph import reinforce_edge

    new_target = upsert_target(
        conn, "test-profile", TargetInput(kind="tab", title="B", url_hash="hash-b", domain="github.com")
    )
    reinforce_edge(conn, "test-profile", new_target, other_target, ts=1000, weight_delta=1.0)

    suggestion = apply_domain_rule_if_gap(conn, "test-profile", new_target, "github.com", now_ms=10_000_000)
    assert suggestion is None


def test_domain_rule_returns_none_when_no_rule_exists(conn):
    target_id = upsert_target(
        conn, "test-profile", TargetInput(kind="tab", title="A", url_hash="hash-a", domain="unknown-domain.com")
    )
    assert apply_domain_rule_if_gap(conn, "test-profile", target_id, "unknown-domain.com", now_ms=10_000_000) is None


def test_domain_rule_does_not_apply_to_a_pinned_target(conn):
    """SPEC.md §5.1: pinned is never overridden by anything, including a
    gap-filler suggestion the user never asked for."""
    group_id = create_group(conn, "test-profile", GroupInput(name="Work"))
    taught_target = upsert_target(
        conn, "test-profile", TargetInput(kind="tab", title="A", url_hash="hash-a", domain="github.com")
    )
    record_correction(conn, "test-profile", {"action": "moved_tab", "target_id": taught_target, "to_group": group_id})

    pinned_target = upsert_target(
        conn,
        "test-profile",
        TargetInput(kind="tab", title="B", url_hash="hash-b", domain="github.com", pinned=True),
    )
    suggestion = apply_domain_rule_if_gap(conn, "test-profile", pinned_target, "github.com", now_ms=10_000_000)
    assert suggestion is None


def test_domain_rule_returns_none_for_no_domain(conn):
    target_id = upsert_target(
        conn, "test-profile", TargetInput(kind="app", title="App", app_bundle_id="com.example.app")
    )
    assert apply_domain_rule_if_gap(conn, "test-profile", target_id, None, now_ms=10_000_000) is None
