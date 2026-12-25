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


def _stage_given(monkeypatch, row, limit_mm):
    """The stage was given this limit when Squid started."""
    axis = row[0] + "_AXIS"
    end = "MAX_POSITION" if "Positive" in row else "MIN_POSITION"
    given = GIVEN.model_copy(update={axis: getattr(GIVEN, axis).model_copy(update={end: limit_mm})})
    monkeypatch.setattr("control.widgets.get_stage_config", lambda: given)


# A limit with more decimals than its box shows (two; the lower Z limit's box three). 8.125 and the like are half a
# step from both neighbours: compared as numbers, half of them were "more than half a step" from what the box shows.
ROUNDED_IN_THE_BOX = [
    ("X Positive Limit", 112.346),
    ("X Positive Limit", 8.125),
    ("X Positive Limit", 63.945),
    ("X Positive Limit", 0.065),
    ("X Negative Limit", 8.045),
    ("X Negative Limit", 8.295),
    ("Y Positive Limit", 70.004),
    ("Z Positive Limit", 5.125),
    ("Z Negative Limit", 0.0155),
]


def _show(dialog, row, limit_mm):
    """Put a limit in its box, as the dialog does with the limit it finds; returns the box and what it shows."""
    box = getattr(dialog, ENDS[row][0])
    box.setValue(limit_mm)
    return box, box.value()


@pytest.mark.parametrize("row, limit_mm", ROUNDED_IN_THE_BOX)
def test_a_limit_that_its_box_shows_rounded_is_not_a_wider_limit(
    preferences_dialog, limits, monkeypatch, row, limit_mm
):
    """A limit of 112.346 mm in the configuration is 112.35 in a box with two decimals: the limit the stage has, as
    near as the box can show it, and not one that somebody made wider."""
    _stage_given(monkeypatch, row, limit_mm)

    _, shown = _show(preferences_dialog, row, limit_mm)

    assert shown != limit_mm
    assert _change(preferences_dialog, row)[3] is False


@pytest.mark.parametrize("row, limit_mm", ROUNDED_IN_THE_BOX)
def test_one_step_of_the_box_past_what_it_shows_for_the_stages_limit_is_a_wider_limit(
    preferences_dialog, limits, monkeypatch, row, limit_mm
):
    _stage_given(monkeypatch, row, limit_mm)
    box, shown = _show(preferences_dialog, row, limit_mm)

    box.setValue(shown + ENDS[row][3] * 10 ** -box.decimals())

    assert box.value() != shown
    assert _change(preferences_dialog, row)[3] is True


@pytest.mark.parametrize("row, limit_mm", ROUNDED_IN_THE_BOX)
def test_one_step_of_the_box_inside_what_it_shows_for_the_stages_limit_needs_no_restart(
    preferences_dialog, limits, monkeypatch, row, limit_mm
):
    _stage_given(monkeypatch, row, limit_mm)
    box, shown = _show(preferences_dialog, row, limit_mm)

    box.setValue(shown - ENDS[row][3] * 10 ** -box.decimals())

    assert box.value() != shown
    assert _change(preferences_dialog, row)[3] is False


@pytest.mark.parametrize("row", list(ENDS))
def test_one_step_of_its_box_past_the_stages_limit_is_a_wider_limit(preferences_dialog, limits, row):
    """With the stage's limit a value the box shows exactly: the smallest change a person can make."""
    box = getattr(preferences_dialog, ENDS[row][0])

    _set(preferences_dialog, row, 10 ** -box.decimals())

    assert _change(preferences_dialog, row)[3] is True


# A limit of the stage that its box cannot hold (X and Y: 0 to 500 mm, Z: 0 to 50 mm). The box holds its own
# nearest end for it, and no value of the box is wider than that limit.
OUTSIDE_ITS_BOX = [
    ("X Positive Limit", 600.0),
    ("Y Positive Limit", 500.01),
    ("Z Positive Limit", 75.0),
    ("X Negative Limit", -0.05),
    ("Z Negative Limit", -0.05),
]


@pytest.mark.parametrize("inwards_mm", [0.0, 1.0])
@pytest.mark.parametrize("row, limit_mm", OUTSIDE_ITS_BOX)
def test_no_value_of_its_box_is_wider_than_a_stage_limit_that_the_box_cannot_hold(
    preferences_dialog, limits, monkeypatch, row, limit_mm, inwards_mm
):
    _stage_given(monkeypatch, row, limit_mm)
    box, outwards = getattr(preferences_dialog, ENDS[row][0]), ENDS[row][3]
    end_of_the_box = box.maximum() if outwards > 0 else box.minimum()
    assert outwards * (limit_mm - end_of_the_box) > 0

    box.setValue(end_of_the_box - outwards * inwards_mm)

    assert box.value() == pytest.approx(end_of_the_box - outwards * inwards_mm)
    assert _change(preferences_dialog, row)[3] is False


def test_a_limit_that_its_box_shows_rounded_is_never_used_wider_than_the_stage_has_it(
    preferences_dialog, limits, monkeypatch
):
    _stage_given(monkeypatch, "X Positive Limit", 112.346)
    preferences_dialog.limit_x_pos.setValue(112.35)

    assert preferences_dialog._apply_settings()

    assert limits.X_POSITIVE == 112.346
