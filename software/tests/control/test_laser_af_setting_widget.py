"""LaserAutofocusSettingWidget: the full-sensor live view, and the Apply button after Initialize."""

import pytest

import control.microscope
import tests.control.test_stubs as ts
from control.core.core import QtStreamHandler
from control.models import LaserAFConfig
from control.widgets import LaserAutofocusSettingWidget
from tests.control.test_laser_af_settings import STRIP as STRIP_REGION

STRIP = LaserAFConfig(**STRIP_REGION)


@pytest.fixture(scope="module")
def scope():
    microscope = control.microscope.Microscope.build_from_global_config(True, skip_init=True)
    yield microscope
    microscope.close()


@pytest.fixture
def rig(scope, qtbot, monkeypatch):
    """The settings widget on a controller that shares its live controller, as in the GUI."""
    controller = ts.get_test_laser_autofocus_controller(scope)
    # keep the test's settings out of the checkout's user profile
    monkeypatch.setattr(controller._config_repo, "save_laser_af_config", lambda *args: None)
    widget = LaserAutofocusSettingWidget(QtStreamHandler(), controller.liveController, controller)
    qtbot.addWidget(widget)
    return widget, controller


def test_failed_initialize_leaves_the_apply_button_disabled(rig, monkeypatch):
    """Apply-without-re-initialization only makes sense once Initialize has succeeded."""
    widget, controller = rig
    monkeypatch.setattr(controller, "initialize_auto", lambda: False)

    widget.initialize_button.click()

    assert not controller.is_initialized
    assert not widget.update_threshold_button.isEnabled()


def test_full_sensor_checkbox_drives_the_camera(rig):
    widget, controller = rig
    controller.initialize_manual(STRIP)

    widget.full_sensor_checkbox.setChecked(True)
    assert controller.camera.get_region_of_interest() == (0, 0, 1920, 1080)  # the simulated focus camera

    widget.full_sensor_checkbox.setChecked(False)
    assert controller.camera.get_region_of_interest() == (800, 900, 1536, 256)


def test_stopping_live_leaves_the_full_sensor_view(rig):
    widget, controller = rig
    controller.initialize_manual(STRIP)
    widget.full_sensor_checkbox.setChecked(True)

    widget.stop_live()

    assert not widget.full_sensor_checkbox.isChecked()
    assert controller.camera.get_region_of_interest() == (800, 900, 1536, 256)


def test_checkbox_follows_the_controller(rig):
    """Measurements and initialization put the strip back on their own; the box must show that."""
    widget, controller = rig
    controller.initialize_manual(STRIP)
    widget.full_sensor_checkbox.setChecked(True)

    controller.initialize_manual(STRIP)

    assert not widget.full_sensor_checkbox.isChecked()


def test_box_stays_ticked_while_the_controller_has_no_strip_to_return_to(rig):
    """After an Initialize that failed, the camera is on the whole sensor and stays there."""
    widget, controller = rig
    controller.is_initialized = False
    widget.full_sensor_checkbox.setChecked(True)

    widget.full_sensor_checkbox.setChecked(False)

    assert widget.full_sensor_checkbox.isChecked()
    assert controller.camera.get_region_of_interest() == (0, 0, 1920, 1080)
