"""Tests for SPEC.md §8.2, the reopen -> bookmark offer."""

import sqlite3

import pytest

from tidepool_engine import bridge
from tidepool_engine.db import (
    DAY_MS,
    TargetInput,
    migrate,
    reopen_bookmark_decline_count,
    set_bookmarked,
    upsert_target,
)
from tidepool_engine.graph import reinforce_edge
from tidepool_engine.observations import (
    DECLINE_THRESHOLD_STEP,
    REOPEN_BOOKMARK_KIND,
    REOPEN_COUNT_THRESHOLD,
    create_pending_observations,
    find_reopen_bookmark_candidates,
    list_observations,
    resolve_observation,
)


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.isolation_level = None
    c.execute("PRAGMA foreign_keys = ON")
    migrate(c, "test-profile")
    yield c


def _target(conn, url_hash, title="Example", domain="example.com", pinned=False):
    return upsert_target(
        conn, "test-profile", TargetInput(kind="tab", title=title, url_hash=url_hash, domain=domain, pinned=pinned)
    )


def _insert_focus_events(conn, target_id, gap_days):
    """Inserts one focus event per timestamp derived from cumulative
    gaps (in days), starting at ts=0."""
    from tidepool_engine.db import insert_event

    ts = 0
    insert_event(conn, "test-profile", target_id, "focus", ts=ts, duration_ms=10_000)
    for gap in gap_days:
        ts += int(gap * DAY_MS)
        insert_event(conn, "test-profile", target_id, "focus", ts=ts, duration_ms=10_000)
    return ts  # last event's ts


# Irregular spacing (high coefficient of variation), spanning well over
# a week, six total visits -- satisfies conditions 1 and 3 on its own.
_IRREGULAR_GAPS_DAYS = [1, 10, 2, 8, 1]
# Perfectly regular daily habit -- same visit count, same span, but a
# CV of 0 (a real daily-routine tool, per SPEC.md's own inbox example).
_REGULAR_GAPS_DAYS = [1, 1, 1, 1, 1]


# --- find_reopen_bookmark_candidates ----------------------------------------


def test_all_four_conditions_together_produce_a_candidate(conn):
    a = _target(conn, "hash-a")
    last_ts = _insert_focus_events(conn, a, _IRREGULAR_GAPS_DAYS)

    candidates = find_reopen_bookmark_candidates(conn, "test-profile", now_ms=last_ts)
    assert len(candidates) == 1
    assert candidates[0]["target_id"] == a
    assert candidates[0]["visits"] == len(_IRREGULAR_GAPS_DAYS) + 1
    assert "irregularly" in candidates[0]["explanation"]


def test_below_reopen_count_threshold_does_not_trigger(conn):
    a = _target(conn, "hash-a")
    # Same irregular pattern, but too few visits.
    last_ts = _insert_focus_events(conn, a, _IRREGULAR_GAPS_DAYS[: REOPEN_COUNT_THRESHOLD - 2])

    candidates = find_reopen_bookmark_candidates(conn, "test-profile", now_ms=last_ts)
    assert candidates == []


def test_regular_daily_habit_does_not_trigger(conn):
    """SPEC.md's own example: a naive reopen-count-only trigger fires
    wrongly on things like an inbox -- a daily-rhythm tool must not
    qualify just because it's reopened often."""
    a = _target(conn, "hash-a")
    last_ts = _insert_focus_events(conn, a, _REGULAR_GAPS_DAYS)

    candidates = find_reopen_bookmark_candidates(conn, "test-profile", now_ms=last_ts)
    assert candidates == []


def test_short_span_does_not_trigger(conn):
    """High reopen count and irregular-looking gaps, but all crammed
    into less than MIN_SPAN_MS -- not "over a meaningful span," more
    likely a single continuous task than genuine return-later behavior."""
    a = _target(conn, "hash-a")
    tight_gaps = [g / 20 for g in _IRREGULAR_GAPS_DAYS]  # same shape, ~1 day total span
    last_ts = _insert_focus_events(conn, a, tight_gaps)

    candidates = find_reopen_bookmark_candidates(conn, "test-profile", now_ms=last_ts)
    assert candidates == []


def test_bursty_pattern_triggers_within_three_days_not_a_week(conn):
    """Regression guard for the MIN_SPAN_MS retuning (7 -> 3 days): a
    genuinely bursty "hunting" pattern -- quick, then a few days, then
    quick again -- should trigger once it spans just over 3 days, not
    require a full week, per SPEC.md's "prove itself within days of
    install" framing for this specific observation type."""
    a = _target(conn, "hash-a")
    bursty_gaps_days = [0.2, 1.5, 0.2, 1.5]  # span ~3.4 days, genuinely irregular
    last_ts = _insert_focus_events(conn, a, bursty_gaps_days)

    candidates = find_reopen_bookmark_candidates(conn, "test-profile", now_ms=last_ts)
    assert len(candidates) == 1
    assert candidates[0]["target_id"] == a


def test_high_cooccurrence_does_not_trigger(conn):
    """Otherwise-qualifying, but strongly tied to another target -- this
    is what actually filters out something like an inbox or calendar
    that sits inside a dense daily-routine cluster."""
    a = _target(conn, "hash-a")
    b = _target(conn, "hash-b")
    last_ts = _insert_focus_events(conn, a, _IRREGULAR_GAPS_DAYS)
    reinforce_edge(conn, "test-profile", a, b, ts=last_ts, weight_delta=5.0)

    candidates = find_reopen_bookmark_candidates(conn, "test-profile", now_ms=last_ts)
    assert candidates == []


def test_pinned_target_is_excluded(conn):
    a = _target(conn, "hash-a", pinned=True)
    last_ts = _insert_focus_events(conn, a, _IRREGULAR_GAPS_DAYS)

    candidates = find_reopen_bookmark_candidates(conn, "test-profile", now_ms=last_ts)
    assert candidates == []


def test_already_bookmarked_target_is_excluded(conn):
    a = _target(conn, "hash-a")
    last_ts = _insert_focus_events(conn, a, _IRREGULAR_GAPS_DAYS)
    set_bookmarked(conn, "test-profile", a, True)

    candidates = find_reopen_bookmark_candidates(conn, "test-profile", now_ms=last_ts)
    assert candidates == []


# --- create_pending_observations / list_observations ------------------------


def test_create_pending_observations_persists_and_does_not_duplicate(conn):
    a = _target(conn, "hash-a")
    last_ts = _insert_focus_events(conn, a, _IRREGULAR_GAPS_DAYS)

    first_run = create_pending_observations(conn, "test-profile", now_ms=last_ts)
    assert len(first_run) == 1

    second_run = create_pending_observations(conn, "test-profile", now_ms=last_ts)
    assert second_run == [], "an already-pending observation for the same target must not be duplicated"

    pending = list_observations(conn, "test-profile")
    assert len(pending) == 1
    assert pending[0]["kind"] == REOPEN_BOOKMARK_KIND
    assert pending[0]["payload"]["target_id"] == a
    assert pending[0]["resolved_at"] is None


# --- resolve_observation ------------------------------------------------------


def test_accepting_marks_the_target_bookmarked(conn):
    a = _target(conn, "hash-a")
    last_ts = _insert_focus_events(conn, a, _IRREGULAR_GAPS_DAYS)
    [observation_id] = create_pending_observations(conn, "test-profile", now_ms=last_ts)

    response = resolve_observation(conn, "test-profile", observation_id, "accepted", now_ms=last_ts)
    assert response == {"type": "ack"}

    bookmarked = conn.execute("SELECT bookmarked FROM targets WHERE id = ?", (a,)).fetchone()[0]
    assert bookmarked == 1

    # Resolved observations no longer show up in the default pending list.
    assert list_observations(conn, "test-profile") == []
    assert len(list_observations(conn, "test-profile", include_resolved=True)) == 1


def test_declining_raises_the_threshold_for_future_candidates(conn):
    a = _target(conn, "hash-a")
    last_ts = _insert_focus_events(conn, a, _IRREGULAR_GAPS_DAYS)
    [observation_id] = create_pending_observations(conn, "test-profile", now_ms=last_ts)

    response = resolve_observation(conn, "test-profile", observation_id, "declined", now_ms=last_ts)
    assert response == {"type": "ack"}
    assert reopen_bookmark_decline_count(conn, "test-profile") == 1

    # `a` had exactly REOPEN_COUNT_THRESHOLD + 1 visits -- enough for the
    # original threshold, not enough once one decline raises the bar.
    b = _target(conn, "hash-b")
    _insert_focus_events(conn, b, _IRREGULAR_GAPS_DAYS)
    assert len(_IRREGULAR_GAPS_DAYS) + 1 < REOPEN_COUNT_THRESHOLD + DECLINE_THRESHOLD_STEP

    candidates = find_reopen_bookmark_candidates(conn, "test-profile", now_ms=last_ts)
    assert all(c["target_id"] != b for c in candidates)


def test_resolve_rejects_invalid_resolution(conn):
    a = _target(conn, "hash-a")
    last_ts = _insert_focus_events(conn, a, _IRREGULAR_GAPS_DAYS)
    [observation_id] = create_pending_observations(conn, "test-profile", now_ms=last_ts)

    response = resolve_observation(conn, "test-profile", observation_id, "maybe", now_ms=last_ts)
    assert response["type"] == "error"


def test_resolve_unknown_observation_errors(conn):
    response = resolve_observation(conn, "test-profile", "does-not-exist", "accepted", now_ms=1000)
    assert response["type"] == "error"


# --- bridge wiring ------------------------------------------------------------


def test_request_observations_and_resolve_observation_through_handle_message(conn):
    a = _target(conn, "hash-a")
    last_ts = _insert_focus_events(conn, a, _IRREGULAR_GAPS_DAYS)
    create_pending_observations(conn, "test-profile", now_ms=last_ts)

    listing = bridge.handle_message(conn, "test-profile", {"type": "request_observations"})
    assert listing["type"] == "observation_list"
    assert len(listing["observations"]) == 1
    observation_id = listing["observations"][0]["id"]

    ack = bridge.handle_message(
        conn,
        "test-profile",
        {"type": "resolve_observation", "observation_id": observation_id, "resolution": "accepted"},
    )
    assert ack == {"type": "ack"}

    missing_fields_error = bridge.handle_message(conn, "test-profile", {"type": "resolve_observation"})
    assert missing_fields_error["type"] == "error"
