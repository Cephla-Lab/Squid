"""A frame can arrive, and its callback run to the end, before the SDK's Trigger call returns to Python.

_send_trigger_imp used to set _trigger_sent only after that call, so it marked the finished frame as still in progress.
The next image then waited out the 4 s trigger timeout, with its illumination already on in software trigger mode.
"""

import contextlib
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from control._def import TriggerMode
from control.core.multi_point_worker import MultiPointWorker
from squid.abc import CameraAcquisitionMode, CameraPixelFormat
from tests.control.toupcam_test_utils import make_callback_camera


def _camera(mode, during_trigger):
    """A camera whose trigger, software or hardware, runs ``during_trigger(cam)`` before it returns."""
    cam, captured = make_callback_camera(CameraPixelFormat.MONO16, bytes([7]) * 64, 8, 4)
    cam._trigger_lock = threading.RLock()
    cam._exposure_time = 20.0
    cam._trigger_sent = False
    cam._last_trigger_timestamp = 0
    cam.get_acquisition_mode = lambda: mode
    cam._camera.Trigger = lambda n: during_trigger(cam)
    cam._hw_trigger_fn = lambda illumination_time: during_trigger(cam)
    return cam, captured


MODES = [CameraAcquisitionMode.SOFTWARE_TRIGGER, CameraAcquisitionMode.HARDWARE_TRIGGER]


@pytest.mark.parametrize("mode", MODES)
def test_frame_that_arrives_before_the_trigger_call_returns_leaves_the_camera_ready(mode):
    def frame_arrives(cam):
        callback = threading.Thread(target=cam._on_frame_callback)  # the SDK calls back on its own thread
        callback.start()
        callback.join(5)

    cam, captured = _camera(mode, frame_arrives)

    cam.send_trigger()

    assert "frame" in captured
    assert cam.get_ready_for_trigger()


@pytest.mark.parametrize("mode", MODES)
def test_camera_is_busy_until_the_frame_arrives(mode):
    cam, _ = _camera(mode, lambda cam: None)

    cam.send_trigger()
    assert not cam.get_ready_for_trigger()

    cam._on_frame_callback()
    assert cam.get_ready_for_trigger()


@pytest.mark.parametrize("mode", MODES)
def test_failed_trigger_leaves_the_camera_ready(mode):
    def fail(cam):
        raise RuntimeError("no trigger")

    cam, _ = _camera(mode, fail)

    with pytest.raises(RuntimeError, match="no trigger"):
        cam.send_trigger()

    assert cam.get_ready_for_trigger()


def test_the_timeout_counts_from_the_end_of_the_trigger_call():
    """A hardware trigger function can block through a whole confocal scan, longer than the timeout."""

    def long_scan(cam):
        cam._last_trigger_timestamp -= 60  # the call began a minute ago

    cam, _ = _camera(CameraAcquisitionMode.HARDWARE_TRIGGER, long_scan)

    cam.send_trigger()

    assert time.time() - cam._last_trigger_timestamp < 30
    assert not cam.get_ready_for_trigger()


@pytest.mark.parametrize("trigger_mode", [TriggerMode.SOFTWARE, TriggerMode.HARDWARE])
def test_the_light_goes_on_only_once_the_camera_is_ready(trigger_mode):
    events = []
    ready = iter([False, False, True])

    def get_ready():
        answer = next(ready)
        events.append("ready" if answer else "busy")
        return answer

    w = MultiPointWorker.__new__(MultiPointWorker)
    w._log = MagicMock()
    w._config_already_applied = lambda config: True
    w._timing = SimpleNamespace(get_timer=lambda name: contextlib.nullcontext())
    w._backpressure = SimpleNamespace(should_throttle=lambda: False)
    w._ready_for_next_trigger = threading.Event()
    w._ready_for_next_trigger.set()
    w._sleep = lambda s: None
    w._scan_unit_triggers_camera = lambda: False
    w._frame_wait_timeout_s = lambda: 1
    w.wait_till_operation_is_completed = lambda: events.append("light settled")
    w.use_piezo = False
    w.time_point = 0
    w.stage = MagicMock()
    w.liveController = SimpleNamespace(
        trigger_mode=trigger_mode,
        turn_on_illumination=lambda: events.append("light on"),
        turn_off_illumination=lambda: events.append("light off"),
    )

    def send_trigger(illumination_time=None):
        events.append(("trigger", illumination_time))
        w._ready_for_next_trigger.set()

    w.camera = SimpleNamespace(
        get_exposure_time=lambda: 20.0,
        get_total_frame_time=lambda: 25.0,
        get_ready_for_trigger=get_ready,
        send_trigger=send_trigger,
    )

    w.acquire_camera_image(MagicMock(), "A1_0_0", "", 0, "A1", 0, 0)

    waited = ["busy", "busy", "ready"]
    if trigger_mode == TriggerMode.SOFTWARE:
        assert events == waited + ["light on", "light settled", ("trigger", None), "light off"]
    else:  # the controller switches the light with the trigger
        assert events == waited + [("trigger", 20.0)]
