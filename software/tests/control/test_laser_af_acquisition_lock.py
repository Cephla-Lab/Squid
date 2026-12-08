"""The laser autofocus panels while an acquisition runs: it reads their settings and owns the focus camera and z, so
nothing in them can be changed, and nothing started from them, until it finishes."""

import pytest
from qtpy.QtWidgets import QAbstractButton, QAbstractSpinBox, QComboBox

from control.widgets import LaserAutofocusControlWidget
from tests.control.laser_af_fixtures import (  # noqa: F401  (scope, controller and settings_panel are fixtures)
    CROP_REGION,
    SETTINGS,
    WHOLE_SENSOR,
    controller,
    scope,
    settings_panel,
)


@pytest.fixture
def control_panel(controller, qtbot):
    panel = LaserAutofocusControlWidget(controller, controller.liveController)
    qtbot.addWidget(panel)
    return panel


def controls(panel) -> dict:
    """Every box, button and list of the panel, with whether it can be used."""
    return {
        control: control.isEnabled() for control in panel.findChildren((QAbstractSpinBox, QAbstractButton, QComboBox))
    }


def test_nothing_in_the_settings_panel_can_be_changed_while_an_acquisition_runs(settings_panel, controller):
    controller.initialize_manual(SETTINGS)
    settings_panel.update_values()
    assert settings_panel.full_sensor_checkbox.isEnabled()
    assert settings_panel.update_threshold_button.isEnabled()

    settings_panel.set_acquisition_running(True)

    usable = [control for control, enabled in controls(settings_panel).items() if enabled]
    assert [
        control.text() if isinstance(control, QAbstractButton) else type(control).__name__ for control in usable
    ] == []
    assert not settings_panel.full_sensor_checkbox.isEnabled()
    assert not settings_panel.spinboxes["width"].isEnabled()
    assert not settings_panel.initialize_button.isEnabled()


@pytest.mark.parametrize("initialized", [True, False])
def test_the_settings_panel_is_as_it_was_when_the_acquisition_finishes(settings_panel, controller, initialized):
    """What was disabled for a reason of its own, like Apply before an Initialize, stays disabled."""
    if initialized:
        controller.initialize_manual(SETTINGS)
    settings_panel.update_values()
    settings_panel.stop_live()  # as the main window does on every change of tab
    before = controls(settings_panel)
    assert before[settings_panel.initialize_button]
    assert before[settings_panel.update_threshold_button] is initialized

    settings_panel.set_acquisition_running(True)
    settings_panel.set_acquisition_running(False)

    assert controls(settings_panel) == before


def test_an_acquisition_takes_the_camera_back_to_the_crop_region(settings_panel, controller):
    controller.initialize_manual(SETTINGS)
    settings_panel.full_sensor_checkbox.setChecked(True)
    assert controller.camera.get_region_of_interest() == WHOLE_SENSOR

    settings_panel.set_acquisition_running(True)

    assert controller.camera.get_region_of_interest() == CROP_REGION
    assert not settings_panel.full_sensor_checkbox.isChecked()


def test_an_acquisition_ends_the_selection_of_the_initialize_region(settings_panel, controller):
    """Without a crop region the camera stays on the whole sensor, where a click would go on moving the area."""
    areas = []
    settings_panel.signal_initialize_region.connect(areas.append)
    settings_panel.select_region_checkbox.setChecked(True)
    settings_panel.set_initialize_region_centre(700.0, 300.0)

    settings_panel.set_acquisition_running(True)

    assert not settings_panel.select_region_checkbox.isChecked()
    assert areas[-1] is None


def test_an_acquisition_stops_the_live_view_of_the_focus_camera(settings_panel, controller):
    settings_panel.btn_live.click()
    assert controller.liveController.is_live

    settings_panel.set_acquisition_running(True)

    assert not controller.liveController.is_live
    assert not settings_panel.btn_live.isChecked()
    assert settings_panel.btn_live.text() == "Start Live"


def test_the_results_in_the_settings_panel_stay_readable_while_an_acquisition_runs(settings_panel):
    """The calibration and the correlation of the last autofocus move, which the acquisition goes on showing."""
    settings_panel.show_cross_correlation_result(0.9)

    settings_panel.set_acquisition_running(True)

    assert settings_panel.calibration_label.isEnabled()
    assert settings_panel.correlation_label.isEnabled()


def test_a_lock_of_the_main_window_outlasts_the_acquisition(settings_panel):
    """The main window disables the panel for an objective swap and at the loading position."""
    settings_panel.setEnabled(False)

    settings_panel.set_acquisition_running(True)
    settings_panel.set_acquisition_running(False)

    assert not settings_panel.initialize_button.isEnabled()
    settings_panel.setEnabled(True)
    assert settings_panel.initialize_button.isEnabled()


def test_the_acquisition_outlasts_a_lock_of_the_main_window(settings_panel):
    settings_panel.set_acquisition_running(True)

    settings_panel.setEnabled(False)
    settings_panel.setEnabled(True)

    assert not settings_panel.initialize_button.isEnabled()
    settings_panel.set_acquisition_running(False)
    assert settings_panel.initialize_button.isEnabled()


def with_a_reference(controller, control_panel):
    controller.initialize_manual(SETTINGS)
    controller.laser_af_properties = controller.laser_af_properties.model_copy(update={"has_reference": True})
    control_panel.update_init_state()


def test_no_reference_is_set_and_nothing_is_measured_while_an_acquisition_runs(control_panel, controller):
    with_a_reference(controller, control_panel)
    assert all(controls(control_panel).values())

    control_panel.set_acquisition_running(True)

    assert not control_panel.btn_set_reference.isEnabled()
    assert not control_panel.btn_measure_displacement.isEnabled()
    assert not control_panel.btn_move_to_target.isEnabled()
    assert not control_panel.entry_target.isEnabled()


def test_the_control_panel_stays_locked_when_its_state_is_updated_during_the_acquisition(control_panel, controller):
    """The settings panel and a change of objective update it."""
    with_a_reference(controller, control_panel)
    control_panel.set_acquisition_running(True)

    control_panel.update_init_state()

    assert not any(controls(control_panel).values())


@pytest.mark.parametrize("has_reference", [True, False])
def test_the_control_panel_follows_the_controller_when_the_acquisition_finishes(
    control_panel, controller, has_reference
):
    if has_reference:
        with_a_reference(controller, control_panel)
    before = controls(control_panel)
    assert before[control_panel.entry_target]
    assert before[control_panel.btn_move_to_target] is has_reference

    control_panel.set_acquisition_running(True)
    control_panel.set_acquisition_running(False)

    assert controls(control_panel) == before
