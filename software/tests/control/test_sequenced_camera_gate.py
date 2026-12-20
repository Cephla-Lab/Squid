"""A hardware-sequenced acquisition needs a camera in LEVEL trigger + global reset.

The two settings (hardware_trigger_mode = LEVEL, HARDWARE_TRIGGER_GLOBAL_RESET) ask for that, but only a driver that
implements them puts the camera there; every other driver ignores them. So the gate asks the camera's driver too,
not the settings alone.
"""

import pytest

from squid.abc import AbstractCamera
from squid.camera.utils import SimulatedCamera
from tests.control.test_camera_global_reset import camera_hamamatsu, camera_toupcam
from tests.control.test_sequenced_acquisition_e2e import (  # noqa: F401 (sequencing_setup is a fixture)
    FLUORESCENCE,
    NZ,
    run_acquisition,
    sequencing_setup,
)


def test_a_driver_does_not_implement_level_trigger_with_global_reset_unless_it_says_so():
    assert AbstractCamera.supports_level_trigger_global_reset(None) is False


@pytest.mark.parametrize("driver", [camera_toupcam.ToupcamCamera, camera_hamamatsu.HamamatsuCamera, SimulatedCamera])
def test_the_drivers_that_implement_it_say_so(driver):
    assert driver.supports_level_trigger_global_reset(None) is True


def test_a_camera_whose_driver_does_not_implement_it_is_not_sequenced(sequencing_setup, monkeypatch):  # noqa: F811
    """With both settings on, as before: the acquisition runs software-sequenced."""
    monkeypatch.setattr(SimulatedCamera, "supports_level_trigger_global_reset", lambda self: False)

    tracker, status, _ = run_acquisition(FLUORESCENCE, sequenced=True, monkeypatch=monkeypatch, binning=(4, 4))

    assert [(z, name) for z, name, _, _ in tracker.images] == [(z, name) for z in range(NZ) for name in FLUORESCENCE]
    assert status.frames_fired == 0  # the controller's sequencer was never used
