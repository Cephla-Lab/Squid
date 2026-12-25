"""A position limit made wider in Preferences is used after a restart, and Preferences says so.

The stage controller is given its limits once, when Squid starts. Preferences changed the limits of the running Squid
(control._def.SOFTWARE_POS_LIMIT) at Save and listed the change as one that needs no restart. A limit made narrower
is indeed in use at once: Squid checks its own targets against it. One made wider was not: Squid then planned
positions beyond the limit the stage still had, and the stage stopped short of them without a word.
"""

import configparser

import pytest

import control._def
import squid.config
from tests.control.test_preferences_dialog import (  # noqa: F401
    preferences_dialog,
    sample_config,
    sync_def_with_config,
    temp_config_file,
)

GIVEN = squid.config.get_stage_config()  # what the stage is given when Squid starts
STEP_MM = 0.02
# the row in the list of changes: (spin box, the limit's name, what the stage was given, the direction outwards)
ENDS = {
    "X Positive Limit": ("limit_x_pos", "X_POSITIVE", GIVEN.X_AXIS.MAX_POSITION, +1),
    "X Negative Limit": ("limit_x_neg", "X_NEGATIVE", GIVEN.X_AXIS.MIN_POSITION, -1),
    "Y Positive Limit": ("limit_y_pos", "Y_POSITIVE", GIVEN.Y_AXIS.MAX_POSITION, +1),
    "Y Negative Limit": ("limit_y_neg", "Y_NEGATIVE", GIVEN.Y_AXIS.MIN_POSITION, -1),
    "Z Positive Limit": ("limit_z_pos", "Z_POSITIVE", GIVEN.Z_AXIS.MAX_POSITION, +1),
    "Z Negative Limit": ("limit_z_neg", "Z_NEGATIVE", GIVEN.Z_AXIS.MIN_POSITION, -1),
}


@pytest.fixture
def limits(monkeypatch):
    """The running Squid's limits as the stage was given them; put back after the test."""
    for _, name, given, _ in ENDS.values():
        monkeypatch.setattr(control._def.SOFTWARE_POS_LIMIT, name, given)
    return control._def.SOFTWARE_POS_LIMIT


def _set(dialog, row, outwards_mm):
    """Move one limit by outwards_mm (negative: inwards) from what the stage was given; returns the new value."""
    box, _, given, outwards = ENDS[row]
    value = given + outwards * outwards_mm
    getattr(dialog, box).setValue(value)
    assert getattr(dialog, box).value() == pytest.approx(value)  # the box took it: inside its range and its decimals
    return value


def _change(dialog, row):
    changes = [change for change in dialog._get_changes() if change[0] == row]
    assert len(changes) == 1, dialog._get_changes()
    return changes[0]


def _saved(config_file, name):
    saved = configparser.ConfigParser()
    saved.read(config_file)
    return saved.getfloat("SOFTWARE_POS_LIMIT", name.lower())


@pytest.mark.parametrize("row", list(ENDS))
def test_a_limit_made_wider_than_the_stage_has_is_listed_as_restart_required(preferences_dialog, limits, row):
    _set(preferences_dialog, row, +STEP_MM)

    assert _change(preferences_dialog, row)[3] is True


@pytest.mark.parametrize("row", list(ENDS))
def test_a_limit_made_narrower_needs_no_restart(preferences_dialog, limits, row):
    _set(preferences_dialog, row, -STEP_MM)

    assert _change(preferences_dialog, row)[3] is False


@pytest.mark.parametrize("row", list(ENDS))
def test_a_wider_limit_is_saved_and_not_used_before_the_restart(preferences_dialog, limits, temp_config_file, row):
    _, name, given, _ = ENDS[row]
    wider = _set(preferences_dialog, row, +STEP_MM)

    assert preferences_dialog._apply_settings()

    assert _saved(temp_config_file, name) == pytest.approx(wider)
    assert getattr(limits, name) == given


@pytest.mark.parametrize("row", list(ENDS))
def test_a_narrower_limit_is_used_at_once(preferences_dialog, limits, temp_config_file, row):
    _, name, _, _ = ENDS[row]
    narrower = _set(preferences_dialog, row, -STEP_MM)

    assert preferences_dialog._apply_settings()

    assert _saved(temp_config_file, name) == pytest.approx(narrower)
    assert getattr(limits, name) == pytest.approx(narrower)


def test_a_limit_put_back_to_what_the_stage_has_is_used_at_once(preferences_dialog, limits):
    """Made narrower, then set back: the stage has had that limit all along, so no restart is needed for it."""
    _, name, given, _ = ENDS["X Positive Limit"]
    _set(preferences_dialog, "X Positive Limit", -10)
    assert preferences_dialog._apply_settings()
    assert getattr(limits, name) == pytest.approx(given - 10)

    _set(preferences_dialog, "X Positive Limit", 0)

    assert _change(preferences_dialog, "X Positive Limit")[3] is False
    assert preferences_dialog._apply_settings()
    assert getattr(limits, name) == given
