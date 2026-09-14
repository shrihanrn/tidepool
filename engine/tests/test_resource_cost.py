"""Tests for SPEC.md §8.1, resource cost (memory/CPU/battery)."""

import sqlite3

import pytest

from tidepool_engine import bridge
from tidepool_engine.db import TargetInput, migrate, upsert_target
from tidepool_engine.resource_cost import (
    SAMPLE_STALENESS_MS,
    all_current_resource_costs,
    browser_resource_costs,
    is_browser_app_bundle_id,
    record_sample,
    resource_cost_for_target,
)


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.isolation_level = None
    c.execute("PRAGMA foreign_keys = ON")
    migrate(c, "test-profile")
    yield c


def _app(conn, bundle_id, title="App"):
    return upsert_target(conn, "test-profile", TargetInput(kind="app", title=title, app_bundle_id=bundle_id))


def _tab(conn, url_hash, title="Tab"):
    return upsert_target(conn, "test-profile", TargetInput(kind="tab", title=title, url_hash=url_hash))


# --- record_sample / resource_cost_for_target -------------------------------


def test_no_sample_reports_no_cost(conn):
    app = _app(conn, "com.example.app")
    assert resource_cost_for_target(conn, "test-profile", app, now_ms=1000) is None


def test_fresh_sample_is_reported(conn):
    app = _app(conn, "com.example.app")
    record_sample(conn, "test-profile", app, ts=1000, memory_bytes=2_100_000_000, cpu_percent=12.0)

    cost = resource_cost_for_target(conn, "test-profile", app, now_ms=1000 + 60_000)
    assert cost == {"target_id": app, "memory_bytes": 2_100_000_000, "cpu_percent": 12.0, "sampled_at": 1000}


def test_stale_sample_reports_no_cost_rather_than_a_stale_number(conn):
    """A number from before SAMPLE_STALENESS_MS ago must never be
    presented as current -- SPEC.md's "do not fake precision" principle,
    applied to staleness rather than per-tab granularity."""
    app = _app(conn, "com.example.app")
    record_sample(conn, "test-profile", app, ts=1000, memory_bytes=2_100_000_000, cpu_percent=12.0)

    now = 1000 + SAMPLE_STALENESS_MS + 1
    assert resource_cost_for_target(conn, "test-profile", app, now_ms=now) is None


def test_sample_exactly_at_the_staleness_boundary_still_counts(conn):
    app = _app(conn, "com.example.app")
    record_sample(conn, "test-profile", app, ts=1000, memory_bytes=1, cpu_percent=1.0)

    now = 1000 + SAMPLE_STALENESS_MS
    assert resource_cost_for_target(conn, "test-profile", app, now_ms=now) is not None


def test_the_most_recent_of_multiple_samples_is_used(conn):
    app = _app(conn, "com.example.app")
    record_sample(conn, "test-profile", app, ts=1000, memory_bytes=1_000_000_000, cpu_percent=5.0)
    record_sample(conn, "test-profile", app, ts=2000, memory_bytes=2_000_000_000, cpu_percent=10.0)

    cost = resource_cost_for_target(conn, "test-profile", app, now_ms=2000)
    assert cost["memory_bytes"] == 2_000_000_000
    assert cost["sampled_at"] == 2000


# --- all_current_resource_costs ----------------------------------------------


def test_all_current_resource_costs_includes_only_apps_with_fresh_samples(conn):
    fresh_app = _app(conn, "com.example.fresh")
    stale_app = _app(conn, "com.example.stale")
    no_sample_app = _app(conn, "com.example.nosample")
    tab = _tab(conn, "hash-a")

    record_sample(conn, "test-profile", fresh_app, ts=1000, memory_bytes=100, cpu_percent=1.0)
    record_sample(conn, "test-profile", stale_app, ts=0, memory_bytes=200, cpu_percent=2.0)
    # A tab is never included even if it somehow has a sample row --
    # all_current_resource_costs only ever queries kind = 'app' targets.
    record_sample(conn, "test-profile", tab, ts=1000, memory_bytes=300, cpu_percent=3.0)

    now = SAMPLE_STALENESS_MS + 500
    costs = all_current_resource_costs(conn, "test-profile", now_ms=now)

    assert {c["target_id"] for c in costs} == {fresh_app}


# --- bridge wiring: resource_sample -------------------------------------------


def test_bridge_resource_sample_is_stored_and_acked(conn):
    app = _app(conn, "com.example.app")
    ack = bridge.handle_message(
        conn,
        "test-profile",
        {"type": "resource_sample", "target_id": app, "ts": 1000, "memory_bytes": 500, "cpu_percent": 7.5},
    )
    assert ack == {"type": "ack", "target_id": app}

    cost = resource_cost_for_target(conn, "test-profile", app, now_ms=1000)
    assert cost["memory_bytes"] == 500
    assert cost["cpu_percent"] == 7.5


def test_bridge_resource_sample_accepts_a_single_field(conn):
    """Either numeric field may be omitted if a sensor can't produce it
    -- only both missing is rejected."""
    app = _app(conn, "com.example.app")
    ack = bridge.handle_message(
        conn, "test-profile", {"type": "resource_sample", "target_id": app, "ts": 1000, "cpu_percent": 7.5}
    )
    assert ack["type"] == "ack"

    cost = resource_cost_for_target(conn, "test-profile", app, now_ms=1000)
    assert cost["memory_bytes"] is None
    assert cost["cpu_percent"] == 7.5


def test_bridge_resource_sample_rejects_missing_fields(conn):
    missing_target = bridge.handle_message(conn, "test-profile", {"type": "resource_sample", "ts": 1000, "cpu_percent": 1.0})
    assert missing_target["type"] == "error"

    app = _app(conn, "com.example.app")
    no_numbers = bridge.handle_message(conn, "test-profile", {"type": "resource_sample", "target_id": app, "ts": 1000})
    assert no_numbers["type"] == "error"


def test_bridge_resource_sample_for_unknown_target_errors_not_crashes(conn):
    response = bridge.handle_message(
        conn, "test-profile", {"type": "resource_sample", "target_id": "does-not-exist", "ts": 1000, "cpu_percent": 1.0}
    )
    assert response["type"] == "error"


# --- browser-aggregate memory (the tab side of SPEC.md's "do not fake --------
# per-tab memory... report browser-aggregate memory instead" guidance) -------


@pytest.mark.parametrize(
    "app_bundle_id",
    [
        "com.google.Chrome",
        "com.brave.Browser",
        "com.vivaldi.Vivaldi",
        "com.microsoft.edgemac",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        "/Applications/Chrome.app/chrome.exe",  # forward slashes, still matches by file name
    ],
)
def test_known_browsers_are_recognized(app_bundle_id):
    assert is_browser_app_bundle_id(app_bundle_id) is True


@pytest.mark.parametrize(
    "app_bundle_id", ["com.jetbrains.intellij", r"C:\Windows\System32\notepad.exe", None, ""]
)
def test_non_browsers_are_not_recognized(app_bundle_id):
    assert is_browser_app_bundle_id(app_bundle_id) is False


def test_browser_resource_costs_includes_only_recognized_browsers_with_fresh_samples(conn):
    chrome = _app(conn, "com.google.Chrome", title="Chrome")
    intellij = _app(conn, "com.jetbrains.intellij", title="IntelliJ")
    record_sample(conn, "test-profile", chrome, ts=1000, memory_bytes=4_200_000_000, cpu_percent=8.0)
    record_sample(conn, "test-profile", intellij, ts=1000, memory_bytes=1_000_000_000, cpu_percent=5.0)

    costs = browser_resource_costs(conn, "test-profile", now_ms=1000)

    assert len(costs) == 1
    assert costs[0]["target_id"] == chrome
    assert costs[0]["memory_bytes"] == 4_200_000_000


def test_browser_resource_costs_excludes_a_browser_with_no_fresh_sample(conn):
    _app(conn, "com.google.Chrome", title="Chrome")
    assert browser_resource_costs(conn, "test-profile", now_ms=1000) == []


def test_browser_resource_costs_can_include_more_than_one_browser(conn):
    chrome = _app(conn, "com.google.Chrome", title="Chrome")
    edge = _app(conn, "com.microsoft.edgemac", title="Edge")
    record_sample(conn, "test-profile", chrome, ts=1000, memory_bytes=1, cpu_percent=1.0)
    record_sample(conn, "test-profile", edge, ts=1000, memory_bytes=2, cpu_percent=2.0)

    costs = browser_resource_costs(conn, "test-profile", now_ms=1000)
    assert {c["target_id"] for c in costs} == {chrome, edge}
