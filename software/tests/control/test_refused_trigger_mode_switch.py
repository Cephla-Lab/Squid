"""A camera that refuses a trigger-mode switch is not taken to have switched.

Two drivers (Hamamatsu, Andor) answer False from the switch where the others raise, and nobody read the answer:
LiveController recorded the new mode. With the camera still in software trigger and the controller believing
HARDWARE, an acquisition skipped "light on" (the controller's pulse was to do it) while the driver fired the camera
itself: frames without light, and nothing in the result said so.
"""

import contextlib
import ctypes
import threading
from unittest import mock

import pytest

import control._def
import squid.logging
from control.core.live_controller import LiveController
from squid.abc import CameraAcquisitionMode, CameraError
from tests.control.spinning_disk_test_utils import build_simulated_microscope, make_channel

# control/dcamapi4.py loads the vendor library at import time. Only that load is patched, and only while importing,
# so the driver module is the real one.
with contextlib.ExitStack() as _stack:
    _stack.enter_context(mock.patch.object(ctypes.cdll, "LoadLibrary", return_value=mock.MagicMock()))
    if hasattr(ctypes, "windll"):
        _stack.enter_context(mock.patch.object(ctypes.windll, "LoadLibrary", return_value=mock.MagicMock()))
    import control.camera_hamamatsu as camera_hamamatsu
    from control.dcamapi4 import DCAM_IDPROP

TriggerMode = control._def.TriggerMode


@pytest.fixture
def scope(tmp_path):
    microscope = build_simulated_microscope(tmp_path)
    yield microscope
    microscope.close()


def _refuse_the_switch(camera):
    """The driver's own switch reports failure, as the Hamamatsu and Andor drivers do."""
    camera._set_acquisition_mode_imp = lambda acquisition_mode: False


def test_a_switch_the_driver_reports_failed_raises(scope):
    _refuse_the_switch(scope.camera)

    with pytest.raises(CameraError, match="HARDWARE_TRIGGER"):
        scope.camera.set_acquisition_mode(CameraAcquisitionMode.HARDWARE_TRIGGER)


def test_the_live_controller_keeps_its_mode_when_the_camera_refuses_the_switch(scope):
    live = LiveController(microscope=scope, camera=scope.camera)
    live.currentConfiguration = make_channel()
    live.set_trigger_mode(TriggerMode.SOFTWARE)
    mcu = scope.low_level_drivers.microcontroller
    mcu.set_trigger_mode = mock.MagicMock()
    _refuse_the_switch(scope.camera)

    with pytest.raises(CameraError):
        live.set_trigger_mode(TriggerMode.HARDWARE)

    assert live.trigger_mode == TriggerMode.SOFTWARE
    mcu.set_trigger_mode.assert_not_called()


def test_live_view_goes_on_in_the_old_mode_after_a_refused_switch(scope):
    """The switch stops the software trigger timer before it asks the camera. A refusal must start it again: the
    mode did not change, and a live view left without triggers looks like a hang."""
    live = LiveController(microscope=scope, camera=scope.camera)
    live.currentConfiguration = make_channel()
    live.set_trigger_mode(TriggerMode.SOFTWARE)
    live.is_live = True
    calls = []
    live._stop_triggerred_acquisition = lambda: calls.append("stop")
    live._start_triggerred_acquisition = lambda: calls.append("start")
    _refuse_the_switch(scope.camera)

    with pytest.raises(CameraError):
        live.set_trigger_mode(TriggerMode.HARDWARE)

    assert calls == ["stop", "start"]


class _DcamThatRefuses:
    """A DCAM handle that takes every property write but the ones named."""

    def __init__(self, *refused):
        self.refused = refused

    def prop_setvalue(self, prop, value):
        return prop not in self.refused

    def lasterr(self):
        return "DCAMERR.INVALIDPROPERTYID"


@pytest.mark.parametrize("refused", [DCAM_IDPROP.TRIGGERSOURCE, DCAM_IDPROP.TRIGGERPOLARITY])
def test_a_hamamatsu_that_refuses_hardware_trigger_raises(refused):
    cam = object.__new__(camera_hamamatsu.HamamatsuCamera)
    cam._camera = _DcamThatRefuses(refused)
    cam._log = squid.logging.get_logger("test_refused_trigger_mode_switch")
    cam._trigger_lock = threading.RLock()
    cam._hw_trigger_fn = lambda illumination_time: True
    cam._hw_set_strobe_delay_ms_fn = lambda delay_ms: True
    cam._exposure_time_ms = 10.0
    cam.get_is_streaming = lambda: False
    cam.set_exposure_time = mock.MagicMock()

    with pytest.raises(CameraError, match="HARDWARE_TRIGGER"):
        cam.set_acquisition_mode(CameraAcquisitionMode.HARDWARE_TRIGGER)
