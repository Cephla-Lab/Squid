from datetime import datetime, timezone

import pytest

from squid import windows_update

# Taken at import, before the autouse fixture in tests/conftest.py replaces it.
restart_risks = windows_update.restart_risks

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def registry(monkeypatch):
    """A fake HKLM: put (key, value name) -> data in `values`, and existing keys in `keys`."""
    values, keys = {}, set()
    monkeypatch.setattr(windows_update.sys, "platform", "win32")
    monkeypatch.setattr(windows_update, "_read_value", lambda path, name: values.get((path, name)))
    monkeypatch.setattr(windows_update, "_key_exists", lambda path: path in keys)
    return values, keys


def pause_until(values, text):
    values[(windows_update._UX_SETTINGS_KEY, "PauseUpdatesExpiryTime")] = text


def test_updates_not_paused(registry):
    assert ["not paused" in risk for risk in restart_risks(now=NOW)] == [True]


@pytest.mark.parametrize("expiry", ["2026-12-01T00:00:00Z", "garbage"])
def test_expired_or_unreadable_pause(registry, expiry):
    pause_until(registry[0], expiry)
    assert ["not paused" in risk for risk in restart_risks(now=NOW)] == [True]


def test_pause_ending_within_14_days(registry):
    pause_until(registry[0], "2027-01-02T12:00:00Z")
    assert ["pause on Windows updates ends" in risk for risk in restart_risks(now=NOW)] == [True]


def test_pause_lasting_beyond_14_days(registry):
    pause_until(registry[0], "2027-01-24T19:47:20Z")
    assert restart_risks(now=NOW) == []


@pytest.mark.parametrize("key", windows_update._PENDING_RESTART_KEYS)
def test_pending_restart_is_reported_even_while_paused(registry, key):
    values, keys = registry
    pause_until(values, "2027-01-24T19:47:20Z")
    keys.add(key)
    assert ["waiting to restart" in risk for risk in restart_risks(now=NOW)] == [True]


@pytest.mark.parametrize("name, data", [("NoAutoUpdate", 1), ("AUOptions", 2), ("AUOptions", 3)])
def test_policy_that_stops_unattended_installs(registry, name, data):
    registry[0][(windows_update._AU_POLICY_KEY, name)] = data
    assert restart_risks(now=NOW) == []


def test_other_systems_have_nothing_to_report(registry, monkeypatch):
    monkeypatch.setattr(windows_update.sys, "platform", "linux")
    assert restart_risks(now=NOW) == []
