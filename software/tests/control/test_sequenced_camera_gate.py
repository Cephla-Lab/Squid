"""A hardware-sequenced acquisition needs a camera that has confirmed LEVEL trigger + global reset. The settings ask
for it; the gate asks the camera."""

from unittest.mock import MagicMock

import squid.camera.utils
import squid.config
from squid.abc import CameraAcquisitionMode
from squid.camera.utils import SimulatedCamera
from tests.control.test_sequenced_acquisition_e2e import (  # noqa: F401 (sequencing_setup is a fixture)
    FLUORESCENCE,
    NZ,
    run_acquisition,
    sequencing_setup,
)


def test_a_camera_says_whether_it_has_confirmed_level_trigger_with_global_reset(monkeypatch):
    camera = squid.camera.utils.get_camera(
        squid.config.get_camera_config(),
        simulated=True,
        hw_trigger_fn=MagicMock(),
        hw_set_strobe_delay_ms_fn=MagicMock(),
    )
    try:
        assert not camera.level_trigger_global_reset_active()  # software trigger

        camera.set_acquisition_mode(CameraAcquisitionMode.HARDWARE_TRIGGER)
        assert camera.level_trigger_global_reset_active()  # the simulated camera takes whatever pulse triggers it

        monkeypatch.delattr(SimulatedCamera, "_global_reset_active")  # a driver that does not implement the model
        assert not camera.level_trigger_global_reset_active()
    finally:
        camera.close()


def test_a_camera_that_has_not_confirmed_it_is_not_sequenced(sequencing_setup, monkeypatch):  # noqa: F811
    """With every other condition met, the settings included: the acquisition runs software-sequenced. (Through
    the end-to-end harness, which builds what the eligibility decision reads on every branch of the stack.)"""
    monkeypatch.delattr(SimulatedCamera, "_global_reset_active")  # a driver that does not implement the model

    tracker, status, _ = run_acquisition(FLUORESCENCE, sequenced=True, monkeypatch=monkeypatch, binning=(4, 4))

    assert [(z, name) for z, name, _, _ in tracker.images] == [(z, name) for z in range(NZ) for name in FLUORESCENCE]
    assert status.frames_fired == 0  # the controller's sequencer was never used
