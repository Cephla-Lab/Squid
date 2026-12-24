"""Shared by the laser autofocus tests: frames of the focus camera with spots on them, and the controller of a
simulated microscope with the settings panel on it."""

import numpy as np
import pytest

import control.microscope
import tests.control.test_stubs as ts
from control.core.core import QtStreamHandler
from control.models import LaserAFConfig
from control.widgets import LaserAutofocusSettingWidget

# The region that the simulated focus camera reports on its whole sensor
WHOLE_SENSOR = (0, 0, 1920, 1080)
# A crop region away from the corner of the sensor: as the camera reports it, and settings that have it
CROP_REGION = (800, 900, 1536, 256)
SETTINGS = LaserAFConfig(x_offset=800, y_offset=900, width=1536, height=256)


def spots_image(spots, shape=(256, 1024), y_px=128):
    """spots: (x_px, amplitude, sigma_x_px) for each spot on one row, like the AF laser's reflections."""
    x = np.arange(shape[1])
    profile = sum(amplitude * np.exp(-((x - x_px) ** 2) / (2 * sigma_px**2)) for x_px, amplitude, sigma_px in spots)
    gy = np.exp(-((np.arange(shape[0]) - y_px) ** 2) / (2 * 5.0**2))
    return np.round(255 * np.outer(gy, profile) / profile.max()).astype(np.uint8)


def roi_frame(camera, sensor):
    """The sensor image cut to the camera's region of interest, as the real focus camera returns it."""
    x, y, width, height = camera.get_region_of_interest()
    return sensor[y : y + height, x : x + width]


# Images of the whole sensor: with one spot at its centre, and with none. Read-only, as every test shares them.
SPOT_AT_THE_CENTRE = spots_image([(960.0, 1.0, 5.0)], shape=(1080, 1920), y_px=540)
NO_SPOT = np.zeros((1080, 1920), dtype=np.uint8)
for _image in (SPOT_AT_THE_CENTRE, NO_SPOT):
    _image.setflags(write=False)


def out_of_travel(*args):
    """In place of a step that moves z: it raises, as a piezo move out of its travel does."""
    raise ValueError("the move is out of the travel")


@pytest.fixture(scope="module")
def scope():
    microscope = control.microscope.Microscope.build_from_global_config(True, skip_init=True)
    yield microscope
    microscope.close()


@pytest.fixture
def controller(scope, monkeypatch):
    controller = ts.get_test_laser_autofocus_controller(scope)
    # keep the test's settings out of the checkout's user profile
    monkeypatch.setattr(controller._config_repo, "save_laser_af_config", lambda *args: None)
    return controller


@pytest.fixture
def settings_panel(controller, qtbot):
    """The settings panel on a controller that shares its live controller, as in the GUI."""
    panel = LaserAutofocusSettingWidget(QtStreamHandler(), controller.liveController, controller)
    qtbot.addWidget(panel)
    yield panel
    controller.liveController.stop_live()  # a test may have started live
