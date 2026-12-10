"""A camera can need a microcontroller hardware trigger mode other than the configured one.

A Tucsen Aries in hardware trigger mode exposes for as long as the trigger pulse is high (TriggerExposureType Width).
With the default EDGE trigger that pulse is 50 us, over long before the strobe-delayed illumination, so every frame
was dark with no error. The microscope now uses the trigger mode the camera needs, and says so.
"""

import contextlib
import ctypes
import logging
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import control._def
import control.microscope
from control._def import HardwareTriggerMode, TriggerMode
from control.core.live_controller import LiveController, hardware_trigger_mode_for
from squid.abc import AbstractCamera, CameraAcquisitionMode
from squid.config import TucsenCameraModel


class _Camera:
    def __init__(self, required=None):
        self.required = required
        self.acquisition_modes = []
        self.exposures_ms = []

    def get_required_hardware_trigger_mode(self):
        return self.required

    def set_acquisition_mode(self, mode):
        self.acquisition_modes.append(mode)

    def set_exposure_time(self, exposure_ms):
        self.exposures_ms.append(exposure_ms)


class _Microcontroller:
    def __init__(self):
        self.trigger_modes = []

    def set_trigger_mode(self, mode):
        self.trigger_modes.append(mode)


def test_a_camera_needs_no_particular_trigger_mode_by_default():
    assert AbstractCamera.get_required_hardware_trigger_mode(object()) is None


@pytest.mark.parametrize("configured", [HardwareTriggerMode.EDGE, HardwareTriggerMode.LEVEL])
def test_the_configured_mode_is_used_when_the_camera_needs_none(monkeypatch, caplog, configured):
    monkeypatch.setattr(control._def, "HARDWARE_TRIGGER_MODE", configured)

    with caplog.at_level(logging.WARNING):
        assert hardware_trigger_mode_for(_Camera()) == configured

    assert not caplog.records


def test_a_camera_that_needs_level_gets_it_over_a_configured_edge_and_the_log_says_so(monkeypatch, caplog):
    monkeypatch.setattr(control._def, "HARDWARE_TRIGGER_MODE", HardwareTriggerMode.EDGE)

    with caplog.at_level(logging.WARNING):
        assert hardware_trigger_mode_for(_Camera(HardwareTriggerMode.LEVEL)) == HardwareTriggerMode.LEVEL

    [record] = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert "hardware_trigger_mode = level" in record.getMessage()


def test_no_warning_when_the_ini_already_asks_for_the_mode_the_camera_needs(monkeypatch, caplog):
    monkeypatch.setattr(control._def, "HARDWARE_TRIGGER_MODE", HardwareTriggerMode.LEVEL)

    with caplog.at_level(logging.WARNING):
        assert hardware_trigger_mode_for(_Camera(HardwareTriggerMode.LEVEL)) == HardwareTriggerMode.LEVEL

    assert not caplog.records


def _live_controller(camera, microcontroller, is_live=False):
    events = []
    live = SimpleNamespace(
        _confocal_scan_failed=False,
        is_live=is_live,
        trigger_mode=TriggerMode.SOFTWARE,
        use_internal_timer_for_hardware_trigger=True,
        camera=camera,
        currentConfiguration=SimpleNamespace(exposure_time=20.0),
        microscope=SimpleNamespace(low_level_drivers=SimpleNamespace(microcontroller=microcontroller)),
        _stop_triggerred_acquisition=lambda: events.append("stop live triggers"),
        _start_triggerred_acquisition=lambda: events.append(
            ("start live triggers", list(microcontroller.trigger_modes))
        ),
    )
    return live, events


@pytest.mark.parametrize(
    "required, expected",
    [(None, HardwareTriggerMode.EDGE), (HardwareTriggerMode.LEVEL, HardwareTriggerMode.LEVEL)],
)
def test_switching_to_hardware_trigger_sends_the_mode_the_camera_needs(monkeypatch, required, expected):
    monkeypatch.setattr(control._def, "HARDWARE_TRIGGER_MODE", HardwareTriggerMode.EDGE)
    microcontroller = _Microcontroller()
    live, _ = _live_controller(_Camera(required), microcontroller)

    LiveController.set_trigger_mode(live, TriggerMode.HARDWARE)

    assert microcontroller.trigger_modes == [expected]
    assert live.trigger_mode == TriggerMode.HARDWARE


def test_live_triggers_resume_only_after_the_trigger_mode_is_sent(monkeypatch):
    """From software (edge) trigger, a live trigger sent before the level mode would give the Aries a dark frame."""
    monkeypatch.setattr(control._def, "HARDWARE_TRIGGER_MODE", HardwareTriggerMode.EDGE)
    microcontroller = _Microcontroller()
    live, events = _live_controller(_Camera(HardwareTriggerMode.LEVEL), microcontroller, is_live=True)

    LiveController.set_trigger_mode(live, TriggerMode.HARDWARE)

    assert ("start live triggers", [HardwareTriggerMode.LEVEL]) in events


def test_switching_back_to_software_trigger_still_sends_edge():
    microcontroller = _Microcontroller()
    live, _ = _live_controller(_Camera(HardwareTriggerMode.LEVEL), microcontroller)
    live.trigger_mode = TriggerMode.HARDWARE

    LiveController.set_trigger_mode(live, TriggerMode.SOFTWARE)

    assert microcontroller.trigger_modes == [0]


@pytest.mark.parametrize(
    "required, expected",
    [(None, HardwareTriggerMode.EDGE), (HardwareTriggerMode.LEVEL, HardwareTriggerMode.LEVEL)],
)
def test_startup_in_hardware_trigger_sends_the_mode_the_camera_needs(monkeypatch, required, expected):
    monkeypatch.setattr(control._def, "DEFAULT_TRIGGER_MODE", TriggerMode.HARDWARE)
    monkeypatch.setattr(control._def, "HARDWARE_TRIGGER_MODE", HardwareTriggerMode.EDGE)
    camera = _Camera(required)
    microcontroller = _Microcontroller()
    scope = SimpleNamespace(
        camera=camera,
        low_level_drivers=SimpleNamespace(microcontroller=microcontroller),
        live_controller=SimpleNamespace(trigger_mode=TriggerMode.SOFTWARE),
        _log=MagicMock(),
    )

    control.microscope.Microscope._apply_default_trigger_mode(scope)

    assert camera.acquisition_modes == [CameraAcquisitionMode.HARDWARE_TRIGGER]
    assert microcontroller.trigger_modes == [expected]
    assert scope.live_controller.trigger_mode == TriggerMode.HARDWARE


def test_startup_in_software_trigger_sends_no_trigger_mode(monkeypatch):
    monkeypatch.setattr(control._def, "DEFAULT_TRIGGER_MODE", TriggerMode.SOFTWARE)
    camera = _Camera(HardwareTriggerMode.LEVEL)
    microcontroller = _Microcontroller()
    scope = SimpleNamespace(
        camera=camera,
        low_level_drivers=SimpleNamespace(microcontroller=microcontroller),
        live_controller=SimpleNamespace(trigger_mode=None),
        _log=MagicMock(),
    )

    control.microscope.Microscope._apply_default_trigger_mode(scope)

    assert camera.acquisition_modes == [CameraAcquisitionMode.SOFTWARE_TRIGGER]
    assert microcontroller.trigger_modes == []
    assert scope.live_controller.trigger_mode == TriggerMode.SOFTWARE


@pytest.fixture(scope="module")
def tucsen():
    """control.camera_tucsen, imported without loading the TUCam SDK (its functions are mocks).

    Nothing here opens a camera. If the real module is already imported (the SDK is installed and another test
    loaded it), that one is used; otherwise the stand-in is removed again afterwards, so no other test gets it."""
    if "control.camera_tucsen" in sys.modules:
        yield sys.modules["control.camera_tucsen"]
        return
    import control

    names = ("control.TUCam", "control.camera_tucsen")
    saved_modules = {name: sys.modules.get(name) for name in names}
    saved_attributes = {name: getattr(control, name, None) for name in ("TUCam", "camera_tucsen")}
    load_library = ctypes.cdll.LoadLibrary
    ctypes.cdll.LoadLibrary = lambda name: MagicMock(name=f"SDK {name}")
    try:
        import control.camera_tucsen as module
    finally:
        ctypes.cdll.LoadLibrary = load_library
    try:
        yield module
    finally:
        for name, saved in saved_modules.items():
            if saved is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = saved
        for name, saved in saved_attributes.items():
            if saved is None:
                if hasattr(control, name):
                    delattr(control, name)
            else:
                setattr(control, name, saved)


_GENICAM_MODELS = [TucsenCameraModel.ARIES_6506, TucsenCameraModel.ARIES_6510]
_OTHER_MODELS = [
    TucsenCameraModel.DHYANA_400BSI_V3,
    TucsenCameraModel.FL26_BW,
    TucsenCameraModel.LIBRA_25,
    TucsenCameraModel.LIBRA_22,
]


def _fake_tucsen(tucsen, model):
    writes = []
    camera = SimpleNamespace(
        _model_properties=tucsen.TucsenCamera._get_model_properties(model),
        _log=logging.getLogger("test"),
        _pause_streaming=contextlib.nullcontext,
        _set_genicam_parameter=lambda name, value, kind: writes.append((name, value)) or True,
        _update_internal_settings=lambda: None,
        set_exposure_time=lambda exposure_ms: None,
        _exposure_time_ms=20.0,
    )
    camera._exposure_follows_trigger_width = lambda: tucsen.TucsenCamera._exposure_follows_trigger_width(camera)
    return camera, writes


@pytest.mark.parametrize("model", _GENICAM_MODELS)
def test_an_aries_exposes_for_the_trigger_width_and_needs_the_level_trigger(tucsen, model):
    camera, writes = _fake_tucsen(tucsen, model)

    tucsen.TucsenCamera._set_acquisition_mode_imp(camera, CameraAcquisitionMode.HARDWARE_TRIGGER)

    assert ("TriggerExposureType", 1) in writes  # 1: Width
    assert tucsen.TucsenCamera.get_required_hardware_trigger_mode(camera) == HardwareTriggerMode.LEVEL


@pytest.mark.parametrize("model", _OTHER_MODELS)
def test_the_other_tucsen_cameras_keep_the_configured_trigger_mode(tucsen, model):
    camera, _ = _fake_tucsen(tucsen, model)

    assert tucsen.TucsenCamera.get_required_hardware_trigger_mode(camera) is None
