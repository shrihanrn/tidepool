"""Tests for SPEC.md §8.4, the learned-about-you ledger."""

import sqlite3

import pytest

from tidepool_engine import bridge
from tidepool_engine.db import (
    GroupInput,
    TargetInput,
    create_group,
    migrate,
    update_group_color,
    update_group_position,
    upsert_target,
)
from tidepool_engine.ledger import build_ledger, delete_ledger_entry
from tidepool_engine.rules import (
    FREQUENT_FREEZE_DRAGS,
    FREQUENT_REORGANIZER_THRESHOLD,
    INFREQUENT_FREEZE_DRAGS,
    record_correction,
)


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.isolation_level = None
    c.execute("PRAGMA foreign_keys = ON")
    migrate(c, "test-profile")
    yield c


def _entry_ids(entries):
    return {e["id"] for e in entries}


# --- domain_group -------------------------------------------------------


def test_domain_group_rule_appears_with_group_name(conn):
    group_id = create_group(conn, "test-profile", GroupInput(name="Work"))
    target_id = upsert_target(
        conn, "test-profile", TargetInput(kind="tab", title="Issue", url_hash="hash-a", domain="github.com")
    )
    record_correction(conn, "test-profile", {"action": "moved_tab", "target_id": target_id, "to_group": group_id})

    entries = build_ledger(conn, "test-profile")

    entry = next(e for e in entries if e["kind"] == "domain_group")
    assert entry["id"] == "domain_group:github.com"
    assert "github.com" in entry["description"]
    assert "Work" in entry["description"]


def test_deleting_domain_group_entry_removes_the_rule(conn):
    group_id = create_group(conn, "test-profile", GroupInput(name="Work"))
    target_id = upsert_target(
        conn, "test-profile", TargetInput(kind="tab", title="Issue", url_hash="hash-a", domain="github.com")
    )
    record_correction(conn, "test-profile", {"action": "moved_tab", "target_id": target_id, "to_group": group_id})

    response = delete_ledger_entry(conn, "test-profile", "domain_group:github.com")
    assert response == {"type": "ack"}

    entries = build_ledger(conn, "test-profile")
    assert "domain_group" not in {e["kind"] for e in entries}
    # The tab's own placement is untouched -- deleting a generalizable
    # rule doesn't undo an already-applied correction.
    stored_group_id = conn.execute("SELECT group_id FROM targets WHERE id = ?", (target_id,)).fetchone()[0]
    assert stored_group_id == group_id


# --- domain_closure -------------------------------------------------------


def test_protect_closure_preference_appears(conn):
    record_correction(
        conn, "test-profile", {"action": "set_closure_preference", "domain": "instacart.com", "preference": "protect"}
    )

    entries = build_ledger(conn, "test-profile")
    entry = next(e for e in entries if e["kind"] == "domain_closure")
    assert entry["id"] == "domain_closure:instacart.com"
    assert "instacart.com" in entry["description"]


def test_suggest_closure_preference_never_appears(conn):
    """"suggest" is deliberately not user-facing (rules.py's UI-exposure
    decision) -- it must never show up in the ledger even if it exists,
    e.g. set programmatically rather than through any UI action."""
    record_correction(
        conn, "test-profile", {"action": "set_closure_preference", "domain": "example.com", "preference": "suggest"}
    )

    entries = build_ledger(conn, "test-profile")
    assert "domain_closure" not in {e["kind"] for e in entries}


def test_deleting_domain_closure_entry_removes_the_rule(conn):
    record_correction(
        conn, "test-profile", {"action": "set_closure_preference", "domain": "instacart.com", "preference": "protect"}
    )

    response = delete_ledger_entry(conn, "test-profile", "domain_closure:instacart.com")
    assert response == {"type": "ack"}

    entries = build_ledger(conn, "test-profile")
    assert "domain_closure" not in {e["kind"] for e in entries}


# --- group position/color --------------------------------------------------


def test_engine_group_correction_appears_for_position_and_color(conn):
    group_id = create_group(conn, "test-profile", GroupInput(name="Auto Group", source="engine"))
    update_group_position(conn, "test-profile", group_id, position=3, manually_positioned=True)
    update_group_color(conn, "test-profile", group_id, color="blue", manually_colored=True)

    entries = build_ledger(conn, "test-profile")
    kinds = {e["kind"] for e in entries}
    assert "group_position" in kinds
    assert "group_color" in kinds
    assert all("Auto Group" in e["description"] for e in entries if e["kind"] in ("group_position", "group_color"))


def test_bootstrap_group_never_appears_even_though_tier0(conn):
    """A user's own pre-existing Chrome group (source='user') is captured
    as-is, not inferred -- it must never show up as something the system
    'learned,' even though it's fully Tier 0 (manually_positioned/
    manually_colored both true from bootstrap)."""
    create_group(
        conn,
        "test-profile",
        GroupInput(name="My Chrome Group", source="user", manually_positioned=True, manually_colored=True),
    )

    entries = build_ledger(conn, "test-profile")
    assert entries == []


def test_deleting_group_position_entry_clears_flag_without_moving_the_group(conn):
    group_id = create_group(conn, "test-profile", GroupInput(name="Auto Group", source="engine"))
    update_group_position(conn, "test-profile", group_id, position=3, manually_positioned=True)

    response = delete_ledger_entry(conn, "test-profile", f"group_position:{group_id}")
    assert response == {"type": "ack"}

    position, manually_positioned = conn.execute(
        "SELECT position, manually_positioned FROM groups WHERE id = ?", (group_id,)
    ).fetchone()
    assert position == 3, "must not silently move the group -- only the Tier 0 flag is cleared"
    assert manually_positioned == 0


def test_deleting_group_color_entry_clears_flag_without_changing_the_color(conn):
    group_id = create_group(conn, "test-profile", GroupInput(name="Auto Group", source="engine"))
    update_group_color(conn, "test-profile", group_id, color="blue", manually_colored=True)

    response = delete_ledger_entry(conn, "test-profile", f"group_color:{group_id}")
    assert response == {"type": "ack"}

    color, manually_colored = conn.execute(
        "SELECT color, manually_colored FROM groups WHERE id = ?", (group_id,)
    ).fetchone()
    assert color == "blue", "must not blank the actual color -- only the Tier 0 flag is cleared"
    assert manually_colored == 0


# --- adaptive thresholds -----------------------------------------------------


def test_reorder_threshold_entry_only_appears_once_elevated(conn):
    group_id = create_group(conn, "test-profile", GroupInput(name="Work", position=0))

    entries = build_ledger(conn, "test-profile")
    assert "reorder_threshold" not in {e["kind"] for e in entries}

    for i in range(FREQUENT_REORGANIZER_THRESHOLD + 1):
        record_correction(conn, "test-profile", {"action": "reordered_group", "group_id": group_id, "position": i})

    entries = build_ledger(conn, "test-profile")
    entry = next(e for e in entries if e["kind"] == "reorder_threshold")
    assert str(FREQUENT_FREEZE_DRAGS) in entry["description"]
    assert str(INFREQUENT_FREEZE_DRAGS) in entry["description"]


def test_deleting_reorder_threshold_resets_the_counter(conn):
    group_id = create_group(conn, "test-profile", GroupInput(name="Work", position=0))
    for i in range(FREQUENT_REORGANIZER_THRESHOLD + 1):
        record_correction(conn, "test-profile", {"action": "reordered_group", "group_id": group_id, "position": i})

    response = delete_ledger_entry(conn, "test-profile", "reorder_threshold")
    assert response == {"type": "ack"}

    total = conn.execute(
        "SELECT reorder_correction_total FROM profiles WHERE id = ?", ("test-profile",)
    ).fetchone()[0]
    assert total == 0
    assert "reorder_threshold" not in {e["kind"] for e in build_ledger(conn, "test-profile")}


def test_reopen_bookmark_threshold_entry_only_appears_after_a_decline(conn):
    from tidepool_engine.observations import (
        DECLINE_THRESHOLD_STEP,
        REOPEN_COUNT_THRESHOLD,
        create_pending_observations,
        resolve_observation,
    )
    from tidepool_engine.db import DAY_MS, insert_event

    a = upsert_target(conn, "test-profile", TargetInput(kind="tab", title="Errand", url_hash="hash-a"))
    ts = 0
    insert_event(conn, "test-profile", a, "focus", ts=ts, duration_ms=10_000)
    for gap in [0.2, 1.5, 0.2, 1.5]:
        ts += int(gap * DAY_MS)
        insert_event(conn, "test-profile", a, "focus", ts=ts, duration_ms=10_000)
    [observation_id] = create_pending_observations(conn, "test-profile", now_ms=ts)
    resolve_observation(conn, "test-profile", observation_id, "declined", now_ms=ts)

    entries = build_ledger(conn, "test-profile")
    entry = next(e for e in entries if e["kind"] == "reopen_bookmark_threshold")
    assert str(REOPEN_COUNT_THRESHOLD + DECLINE_THRESHOLD_STEP) in entry["description"]


# --- errors / bridge wiring ---------------------------------------------------


def test_delete_unknown_entry_errors(conn):
    response = delete_ledger_entry(conn, "test-profile", "not_a_real_kind:whatever")
    assert response["type"] == "error"


def test_request_ledger_and_delete_ledger_entry_through_handle_message(conn):
    record_correction(
        conn, "test-profile", {"action": "set_closure_preference", "domain": "instacart.com", "preference": "protect"}
    )

    listing = bridge.handle_message(conn, "test-profile", {"type": "request_ledger"})
    assert listing["type"] == "ledger"
    assert len(listing["entries"]) == 1
    entry_id = listing["entries"][0]["id"]

    ack = bridge.handle_message(conn, "test-profile", {"type": "delete_ledger_entry", "entry_id": entry_id})
    assert ack == {"type": "ack"}

    missing_field_error = bridge.handle_message(conn, "test-profile", {"type": "delete_ledger_entry"})
    assert missing_field_error["type"] == "error"
