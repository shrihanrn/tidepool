"""Tests for SPEC.md §5.3 decay and reinforcement scoring."""

import math
import sqlite3

import pytest

from tidepool_engine import bridge
from tidepool_engine.db import DAY_MS, TargetInput, insert_event, migrate, upsert_target
from tidepool_engine.scoring import (
    DEFAULT_HALF_LIFE_DAYS,
    decay_factor,
    explain_last_focus,
    reinforcement_increment,
    target_score,
    time_share,
    total_focus_ms,
)


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.isolation_level = None
    c.execute("PRAGMA foreign_keys = ON")
    migrate(c, "test-profile")
    yield c


def test_decay_factor_no_elapsed_time_is_undecayed():
    assert decay_factor(0) == 1.0


def test_decay_factor_at_half_life_is_roughly_half():
    half_life_ms = DEFAULT_HALF_LIFE_DAYS * DAY_MS
    assert decay_factor(half_life_ms) == pytest.approx(0.5, rel=1e-6)


def test_decay_factor_clamps_future_timestamps_instead_of_exceeding_one():
    # Negative elapsed (e.g. clock skew) must not produce a factor > 1.
    assert decay_factor(-1000) == 1.0


def test_reinforcement_increment_zero_duration_is_zero():
    assert reinforcement_increment(0) == 0.0


def test_reinforcement_increment_has_diminishing_returns():
    one_hour = reinforcement_increment(60 * 60 * 1000)
    two_hours = reinforcement_increment(2 * 60 * 60 * 1000)
    # Longer sessions score higher, but not proportionally -- doubling
    # duration must not double the increment (log growth, not linear).
    assert one_hour < two_hours < 2 * one_hour


def test_target_score_matches_hand_computed_value_for_one_event(conn):
    target_id = upsert_target(
        conn, "test-profile", TargetInput(kind="tab", title="Example", url_hash="hash-a", domain="example.com")
    )
    now = 10_000_000_000
    ts = now - DAY_MS  # one day ago
    duration_ms = 60_000
    insert_event(conn, "test-profile", target_id, "focus", ts, duration_ms)

    expected = reinforcement_increment(duration_ms) * decay_factor(now - ts)
    assert target_score(conn, "test-profile", target_id, now) == pytest.approx(expected)


def test_target_score_sums_multiple_events(conn):
    target_id = upsert_target(
        conn, "test-profile", TargetInput(kind="tab", title="Example", url_hash="hash-b", domain="example.com")
    )
    now = 10_000_000_000
    insert_event(conn, "test-profile", target_id, "focus", now - DAY_MS, 30_000)
    insert_event(conn, "test-profile", target_id, "focus", now - 2 * DAY_MS, 30_000)

    score = target_score(conn, "test-profile", target_id, now)
    single_event_score = reinforcement_increment(30_000) * decay_factor(DAY_MS)
    # Two events should score higher than either alone, but the older one
    # contributes less than the newer one (more decayed).
    assert score > single_event_score


def test_target_score_includes_rolled_up_history(conn):
    target_id = upsert_target(
        conn, "test-profile", TargetInput(kind="app", title="Example App", app_bundle_id="com.example.app")
    )
    now = 10_000_000_000
    day_bucket = (now // DAY_MS) - 5
    conn.execute(
        "INSERT INTO event_daily_rollups (profile_id, target_id, day, focus_ms, visit_count) VALUES (?, ?, ?, ?, ?)",
        ("test-profile", target_id, day_bucket, 120_000, 4),
    )

    score = target_score(conn, "test-profile", target_id, now)
    assert score > 0, "a target with only rolled-up history (no raw events) should still score above zero"


def test_target_score_with_no_history_is_zero(conn):
    target_id = upsert_target(
        conn, "test-profile", TargetInput(kind="tab", title="Never focused", url_hash="hash-c")
    )
    assert target_score(conn, "test-profile", target_id, 10_000_000_000) == 0.0


def test_explain_last_focus_recent_vs_old(conn):
    target_id = upsert_target(
        conn, "test-profile", TargetInput(kind="tab", title="Example", url_hash="hash-d")
    )
    now = 10_000_000_000

    # upsert_target sets last_seen to "now" internally (real wall-clock
    # time at insert), so to test the "old" branch deterministically,
    # override last_seen directly rather than relying on real time.
    conn.execute("UPDATE targets SET last_seen = ? WHERE id = ?", (now - 5 * DAY_MS, target_id))
    assert explain_last_focus(conn, "test-profile", target_id, now) == "no focus in 5 days"

    conn.execute("UPDATE targets SET last_seen = ? WHERE id = ?", (now - 1000, target_id))
    assert explain_last_focus(conn, "test-profile", target_id, now) == "focused within the last day"


# --- total_focus_ms / time_share (hover-popup "percent of your time") -------


def test_total_focus_ms_sums_raw_events(conn):
    target_id = upsert_target(conn, "test-profile", TargetInput(kind="tab", title="A", url_hash="hash-e"))
    insert_event(conn, "test-profile", target_id, "focus", ts=1000, duration_ms=30_000)
    insert_event(conn, "test-profile", target_id, "focus", ts=2000, duration_ms=10_000)
    # close/idle events must never contribute -- only real focus duration is "time spent."
    insert_event(conn, "test-profile", target_id, "close", ts=3000, duration_ms=999_999)

    assert total_focus_ms(conn, "test-profile", target_id) == 40_000


def test_total_focus_ms_includes_rolled_up_history(conn):
    target_id = upsert_target(conn, "test-profile", TargetInput(kind="tab", title="A", url_hash="hash-f"))
    insert_event(conn, "test-profile", target_id, "focus", ts=1000, duration_ms=10_000)
    conn.execute(
        "INSERT INTO event_daily_rollups (profile_id, target_id, day, focus_ms, visit_count) VALUES (?, ?, ?, ?, ?)",
        ("test-profile", target_id, 5, 50_000, 3),
    )

    assert total_focus_ms(conn, "test-profile", target_id) == 60_000


def test_time_share_is_none_with_no_recorded_focus_time(conn):
    target_id = upsert_target(conn, "test-profile", TargetInput(kind="tab", title="A", url_hash="hash-g"))
    assert time_share(conn, "test-profile", target_id) is None


def test_time_share_reflects_real_proportion_across_all_targets(conn):
    a = upsert_target(conn, "test-profile", TargetInput(kind="tab", title="A", url_hash="hash-h"))
    b = upsert_target(conn, "test-profile", TargetInput(kind="tab", title="B", url_hash="hash-i"))
    insert_event(conn, "test-profile", a, "focus", ts=1000, duration_ms=30_000)
    insert_event(conn, "test-profile", b, "focus", ts=2000, duration_ms=70_000)

    assert time_share(conn, "test-profile", a) == pytest.approx(0.3)
    assert time_share(conn, "test-profile", b) == pytest.approx(0.7)


def test_time_share_counts_apps_toward_the_total_not_just_other_tabs(conn):
    """"Versus everything else" means everything Tidepool tracks -- apps
    and files included, not just other browser tabs."""
    tab = upsert_target(conn, "test-profile", TargetInput(kind="tab", title="Tab", url_hash="hash-j"))
    app = upsert_target(conn, "test-profile", TargetInput(kind="app", title="App", app_bundle_id="com.example.app"))
    insert_event(conn, "test-profile", tab, "focus", ts=1000, duration_ms=25_000)
    insert_event(conn, "test-profile", app, "focus", ts=2000, duration_ms=75_000)

    assert time_share(conn, "test-profile", tab) == pytest.approx(0.25)


def test_bridge_request_time_share(conn):
    a = upsert_target(conn, "test-profile", TargetInput(kind="tab", title="A", url_hash="hash-k"))
    b = upsert_target(conn, "test-profile", TargetInput(kind="tab", title="B", url_hash="hash-l"))
    insert_event(conn, "test-profile", a, "focus", ts=1000, duration_ms=10_000)
    insert_event(conn, "test-profile", b, "focus", ts=2000, duration_ms=30_000)

    response = bridge.handle_message(conn, "test-profile", {"type": "request_time_share", "target_id": a})
    assert response == {"type": "time_share", "target_id": a, "share": pytest.approx(0.25)}

    missing = bridge.handle_message(conn, "test-profile", {"type": "request_time_share"})
    assert missing["type"] == "error"
