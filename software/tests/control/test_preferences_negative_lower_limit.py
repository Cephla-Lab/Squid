"""A lower position limit below zero is shown in Preferences as it is, and a save leaves it alone.

Two shipped configurations have a Z lower limit of -0.05 mm. The boxes of the lower limits began at 0, so Preferences
showed 0 for such a limit, listed "-0.05 mm -> 0.0 mm" as a change that nobody made, and a save of any other setting
wrote 0 into the file and made it the running Squid's limit.

Zero is the home position, so a box goes only a little below it: far enough for every value that Squid ships, and
as far as the value that the configuration file already holds.
"""

import configparser

import pytest

import control._def
import control.widgets
import squid.config
from tests.control.test_preferences_dialog import (  # noqa: F401
    sample_config,
    sync_def_with_config,
    temp_config_file,
)

# the row in the list of changes: (spin box, the limit's name in the ini, the limit's name in control._def)
LOWER_LIMITS = {
    "X Negative Limit": ("limit_x_neg", "x_negative", "X_NEGATIVE"),
    "Y Negative Limit": ("limit_y_neg", "y_negative", "Y_NEGATIVE"),
    "Z Negative Limit": ("limit_z_neg", "z_negative", "Z_NEGATIVE"),
}
# the lowest value that Squid ships for the axis: its built-in X and Y, and the Z of two H117 configurations
LOWEST_SHIPPED_MM = {"X Negative Limit": -0.5, "Y Negative Limit": -0.5, "Z Negative Limit": -0.05}
# how far below zero a lower limit can be typed: twice that
LOWEST_TYPED_MM = {"X Negative Limit": -1.0, "Y Negative Limit": -1.0, "Z Negative Limit": -0.1}
# a value further below zero that a configuration file can hold (Z with the three decimals of its box)
HELD_BELOW_WHAT_CAN_BE_TYPED_MM = {"X Negative Limit": -2.5, "Y Negative Limit": -2.5, "Z Negative Limit": -0.123}


@pytest.fixture
def dialog_with(qtbot, sample_config, temp_config_file, sync_def_with_config, monkeypatch):  # noqa: F811
    """Preferences opened on a configuration in which one limit has this value, as the running Squid has it and
    as the stage was given it when Squid started."""

    def build(row, limit_mm):
        _, ini_name, name = LOWER_LIMITS[row]
        sample_config.set("SOFTWARE_POS_LIMIT", ini_name, str(limit_mm))
        with open(temp_config_file, "w") as file:
            sample_config.write(file)
        monkeypatch.setattr(control._def.SOFTWARE_POS_LIMIT, name, limit_mm)
        monkeypatch.setattr(getattr(squid.config.get_stage_config(), f"{row[0]}_AXIS"), "MIN_POSITION", limit_mm)
        dialog = control.widgets.PreferencesDialog(sample_config, temp_config_file)
        qtbot.addWidget(dialog)
        return dialog

    return build


@pytest.mark.parametrize("row", list(LOWER_LIMITS))
def test_a_lower_limit_below_zero_is_shown_as_it_is(dialog_with, row):
    dialog = dialog_with(row, LOWEST_SHIPPED_MM[row])

    assert getattr(dialog, LOWER_LIMITS[row][0]).value() == pytest.approx(LOWEST_SHIPPED_MM[row])


@pytest.mark.parametrize("row", list(LOWER_LIMITS))
def test_a_lower_limit_below_zero_is_not_listed_as_a_change(dialog_with, row):
    dialog = dialog_with(row, LOWEST_SHIPPED_MM[row])

    assert [change for change in dialog._get_changes() if change[0] == row] == []


@pytest.mark.parametrize("row", list(LOWER_LIMITS))
def test_a_save_of_another_setting_leaves_a_lower_limit_below_zero_alone(
    dialog_with, temp_config_file, row
):  # noqa: F811
    _, ini_name, name = LOWER_LIMITS[row]
    dialog = dialog_with(row, LOWEST_SHIPPED_MM[row])
    dialog.max_vel_x.setValue(dialog.max_vel_x.value() + 1)

    assert dialog._apply_settings()

    saved = configparser.ConfigParser()
    saved.read(temp_config_file)
    assert saved.getfloat("SOFTWARE_POS_LIMIT", ini_name) == pytest.approx(LOWEST_SHIPPED_MM[row])
    assert getattr(control._def.SOFTWARE_POS_LIMIT, name) == pytest.approx(LOWEST_SHIPPED_MM[row])


@pytest.mark.parametrize("row", list(LOWER_LIMITS))
def test_a_lower_limit_above_zero_is_shown_and_kept_as_before(dialog_with, row):
    dialog = dialog_with(row, 3.5)

    assert getattr(dialog, LOWER_LIMITS[row][0]).value() == pytest.approx(3.5)
    assert [change for change in dialog._get_changes() if change[0] == row] == []


@pytest.mark.parametrize("row", list(LOWER_LIMITS))
def test_a_lower_limit_cannot_be_typed_far_below_zero(dialog_with, row):
    dialog = dialog_with(row, LOWEST_SHIPPED_MM[row])
    box = getattr(dialog, LOWER_LIMITS[row][0])

    box.setValue(-25.0)

    assert box.value() == pytest.approx(LOWEST_TYPED_MM[row])


@pytest.mark.parametrize("row", list(LOWER_LIMITS))
def test_a_lower_limit_that_the_file_holds_further_below_zero_is_shown_and_kept(
    dialog_with, temp_config_file, row  # noqa: F811
):
    """Preferences never puts another value in place of one that the configuration file holds."""
    box, ini_name, _ = LOWER_LIMITS[row]
    held_mm = HELD_BELOW_WHAT_CAN_BE_TYPED_MM[row]
    assert held_mm < LOWEST_TYPED_MM[row]
    dialog = dialog_with(row, held_mm)

    assert getattr(dialog, box).value() == pytest.approx(held_mm)
    assert [change for change in dialog._get_changes() if change[0] == row] == []

    dialog.max_vel_x.setValue(dialog.max_vel_x.value() + 1)
    assert dialog._apply_settings()

    saved = configparser.ConfigParser()
    saved.read(temp_config_file)
    assert saved.getfloat("SOFTWARE_POS_LIMIT", ini_name) == pytest.approx(held_mm)


@pytest.mark.parametrize("row", list(LOWER_LIMITS))
def test_with_a_value_further_below_zero_in_the_file_nothing_below_it_can_be_typed(dialog_with, row):
    held_mm = HELD_BELOW_WHAT_CAN_BE_TYPED_MM[row]
    dialog = dialog_with(row, held_mm)
    box = getattr(dialog, LOWER_LIMITS[row][0])

    box.setValue(held_mm - 10.0)

    assert box.value() == pytest.approx(held_mm)
