"""AndorCamera.read_camera_frame() after send_trigger(), when the reader gets there after the frame.

The read waited for the frame id to change from the value it had when the read began. A caller that is held up
between send_trigger() and read_frame() until its frame is in found the id already changed, waited for another
frame, which never comes in software trigger mode, and reported a timeout a second later: the frame it had asked
for was there all along. The first read after a software trigger now takes that frame, within the time it would have
waited for it. The same rule as DefaultCamera's (tests/squid/test_camera_read_after_software_trigger.py).

Time is a fake clock, so the timeouts cost nothing and the lateness is exact. Only the SDK boundary is faked, and
the read thread is not started: the tests put a frame where that thread leaves it.
"""

import importlib
import os
import sys
import threading
import types
from unittest.mock import MagicMock

import numpy as np
import pytest

import squid.logging
from squid.abc import CameraAcquisitionMode, CameraFrame, CameraFrameFormat
from squid.config import CameraPixelFormat

EXPOSURE_MS = 10.0
READOUT_US = 10000.0  # the rolling shutter's sweep; the read timeout of this camera is then 1.021 s
FRAME_ARRIVES_AFTER_S = 0.025

_TRIGGER_MODE = {
    CameraAcquisitionMode.CONTINUOUS: "Internal",
    CameraAcquisitionMode.SOFTWARE_TRIGGER: "Software",
    CameraAcquisitionMode.HARDWARE_TRIGGER: "External",
}

camera_andor = None  # the driver module, imported against a fake pyAndorSDK3 by the fixture below


@pytest.fixture(scope="module", autouse=True)
def _driver_against_a_fake_sdk():
    """pyAndorSDK3 ships with Andor's licensed SDK and is not installed in CI: import control.camera_andor with a
    stand-in module in place, and undo both afterwards (as tests/control/test_camera_andor.py does)."""
    global camera_andor
    saved = {name: sys.modules.get(name) for name in ("pyAndorSDK3", "pyAndorSDK3.utils", "control.camera_andor")}

    module = types.ModuleType("pyAndorSDK3")
    module.__file__ = os.path.join(os.sep, "nonexistent", "pyAndorSDK3", "__init__.py")
    utils = types.ModuleType("pyAndorSDK3.utils")
    utils.add_library_path = lambda path: None
    module.utils = utils
    module.AndorSDK3 = object
    sys.modules["pyAndorSDK3"] = module
    sys.modules["pyAndorSDK3.utils"] = utils
    sys.modules.pop("control.camera_andor", None)
    camera_andor = importlib.import_module("control.camera_andor")
    yield
    for name, original in saved.items():
        if original is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = original


class _Clock:
    def __init__(self):
        self.now = 1000.0
        self.during_next_time_call = None  # one shot: what another thread does while the caller reads the clock

    def time(self):
        other_thread, self.during_next_time_call = self.during_next_time_call, None
        if other_thread is not None:
            other_thread()
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class _FakeSdkCamera:
    """The SDK3 features and calls a trigger, a read, a stream restart and a change of acquisition mode use."""

    AOIHeight = AOIWidth = 4
    AOIStride = 8
    ImageSizeBytes = 32

    def __init__(self, mode: CameraAcquisitionMode):
        self.TriggerMode = _TRIGGER_MODE[mode]
        self.CycleMode = "Continuous"
        self.ExposureTime = EXPOSURE_MS / 1000.0
        self.during_software_trigger = None  # what happens before SoftwareTrigger() returns

    def SoftwareTrigger(self):
        if self.during_software_trigger is not None:
            self.during_software_trigger()

    def _done(self, *args):
        pass

    AcquisitionStart = AcquisitionStop = flush = queue = _done


@pytest.fixture
def clock(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(camera_andor, "time", clock)
    return clock


def _camera(mode: CameraAcquisitionMode):
    """An AndorCamera with __init__ skipped, streaming in `mode`, its read thread taken as running."""
    cam = object.__new__(camera_andor.AndorCamera)
    cam._log = squid.logging.get_logger("test_andor_read")
    cam._camera = _FakeSdkCamera(mode)
    cam._trigger_lock = threading.RLock()
    cam._capture_lock = threading.Lock()
    cam._buffer_ids = set()
    cam._buffer_queue = []
    cam._aoi_layout = None
    cam._acquisition_started = True
    cam._frame_lock = threading.Lock()
    cam._current_frame = None
    cam._exposure_time_ms = EXPOSURE_MS
    cam._strobe_delay_us = READOUT_US
    cam._last_trigger_timestamp = 0
    cam._unread_software_trigger_time = None
    cam._trigger_sent = threading.Event()
    cam._is_streaming = threading.Event()
    cam._is_streaming.set()
    cam._read_thread_running = threading.Event()
    cam._read_thread_running.set()
    cam._ensure_read_thread_running = lambda: None  # no thread: the tests deliver the frames themselves
    cam._hw_trigger_fn = MagicMock()
    cam._hw_set_strobe_delay_ms_fn = None
    return cam


def _deliver_frame(cam, clock, frame_id):
    """What the read thread leaves behind for a frame."""
    cam._trigger_sent.clear()
    with cam._frame_lock:
        cam._current_frame = CameraFrame(
            frame_id=frame_id,
            timestamp=clock.time(),
            frame=np.full((2, 2), frame_id, dtype=np.uint16),
            frame_format=CameraFrameFormat.RAW,
            frame_pixel_format=CameraPixelFormat.MONO16,
        )
    return cam._current_frame


def test_a_reader_that_is_late_still_gets_the_frame_of_its_software_trigger(clock):
    cam = _camera(CameraAcquisitionMode.SOFTWARE_TRIGGER)
    _deliver_frame(cam, clock, frame_id=1)  # an earlier capture
    clock.sleep(1.0)

    cam.send_trigger()
    clock.sleep(FRAME_ARRIVES_AFTER_S)
    triggered_frame = _deliver_frame(cam, clock, frame_id=2)
    clock.sleep(0.030)  # the caller is held up until after its frame is in

    assert cam.read_camera_frame() is triggered_frame


def test_a_frame_that_arrives_before_send_trigger_returns_is_still_the_frame_of_that_trigger(clock):
    """The read thread runs beside the caller: a caller held up inside send_trigger(), after the camera has taken
    the trigger, finds a frame that is older than the moment send_trigger() returned."""
    cam = _camera(CameraAcquisitionMode.SOFTWARE_TRIGGER)
    delivered = []

    def trigger_taken_then_caller_held_up():
        clock.sleep(FRAME_ARRIVES_AFTER_S)
        delivered.append(_deliver_frame(cam, clock, frame_id=1))
        clock.sleep(0.030)

    cam._camera.during_software_trigger = trigger_taken_then_caller_held_up

    cam.send_trigger()

    assert cam.read_camera_frame() is delivered[0]


def test_only_the_first_read_after_the_trigger_takes_its_frame_late(clock):
    cam = _camera(CameraAcquisitionMode.SOFTWARE_TRIGGER)
    cam.send_trigger()
    clock.sleep(FRAME_ARRIVES_AFTER_S)
    triggered_frame = _deliver_frame(cam, clock, frame_id=1)
    clock.sleep(0.030)
    assert cam.read_camera_frame() is triggered_frame
    clock.sleep(0.030)

    assert cam.read_camera_frame() is None, "no new trigger: the frame already read is not handed out again"


def test_a_reader_later_than_the_time_it_would_have_waited_gets_a_timeout(clock):
    cam = _camera(CameraAcquisitionMode.SOFTWARE_TRIGGER)
    cam.send_trigger()
    clock.sleep(FRAME_ARRIVES_AFTER_S)
    _deliver_frame(cam, clock, frame_id=1)
    clock.sleep(2.0)  # the read timeout of this camera is 1.021 s

    assert cam.read_camera_frame() is None


def test_a_trigger_sent_during_a_read_does_not_bring_an_earlier_frame_back_within_reach(clock):
    """Another thread sends a second trigger while a read that came too late for the first trigger's frame is under
    way. The read judges that frame by the trigger it had seen: the second trigger's later time must not make the
    frame count as just triggered."""
    cam = _camera(CameraAcquisitionMode.SOFTWARE_TRIGGER)
    cam.send_trigger()
    clock.sleep(FRAME_ARRIVES_AFTER_S)
    _deliver_frame(cam, clock, frame_id=1)
    clock.sleep(2.0)  # too late for this frame: the read timeout of this camera is 1.021 s
    clock.during_next_time_call = cam.send_trigger  # inside the read, after it has compared frame and trigger times

    assert cam.read_camera_frame() is None


def test_a_reader_never_gets_a_frame_from_before_its_software_trigger(clock):
    cam = _camera(CameraAcquisitionMode.SOFTWARE_TRIGGER)
    _deliver_frame(cam, clock, frame_id=1)
    clock.sleep(0.001)

    cam.send_trigger()
    clock.sleep(0.030)

    assert cam.read_camera_frame() is None, "the frame of this trigger never came: a timeout, not the old frame"


def test_a_frame_with_the_time_of_the_trigger_is_not_taken_for_the_frame_of_that_trigger(clock):
    """Where time.time() counts in coarse steps (Windows before Python 3.13), the frame that came just before a
    trigger carries the trigger's own time. It is a frame from before the trigger all the same."""
    cam = _camera(CameraAcquisitionMode.SOFTWARE_TRIGGER)
    _deliver_frame(cam, clock, frame_id=1)

    cam.send_trigger()  # within the same step of the clock
    clock.sleep(0.030)

    assert cam.read_camera_frame() is None


@pytest.mark.parametrize("mode", [CameraAcquisitionMode.HARDWARE_TRIGGER, CameraAcquisitionMode.CONTINUOUS])
def test_a_read_in_another_mode_still_waits_for_the_next_frame(clock, mode):
    """Hardware triggers also reach the camera straight from the microcontroller (contrast AF does this), which the
    camera object does not see, and a continuous stream needs no trigger at all. So there, a frame newer than the
    last send_trigger() is not known to be the frame this read is after, and the read waits for the next one."""
    cam = _camera(mode)

    cam.send_trigger(EXPOSURE_MS)
    clock.sleep(FRAME_ARRIVES_AFTER_S)
    _deliver_frame(cam, clock, frame_id=1)
    clock.sleep(0.030)  # the next frame has not arrived

    assert cam.read_camera_frame() is None


def test_a_change_of_acquisition_mode_ends_the_claim_on_the_last_software_triggered_frame(clock):
    cam = _camera(CameraAcquisitionMode.SOFTWARE_TRIGGER)
    cam.send_trigger()
    clock.sleep(FRAME_ARRIVES_AFTER_S)
    _deliver_frame(cam, clock, frame_id=1)

    assert cam._set_acquisition_mode_imp(CameraAcquisitionMode.CONTINUOUS)
    clock.sleep(0.030)  # the stream is free-running now; the next frame has not arrived

    assert cam.get_acquisition_mode() == CameraAcquisitionMode.CONTINUOUS
    assert cam.read_camera_frame() is None


def test_a_restart_of_the_stream_ends_the_claim_on_the_last_software_triggered_frame(clock):
    """A settings change that pauses the stream (region, binning) comes between the trigger and the read: the frame
    in hand was taken with the settings of before."""
    cam = _camera(CameraAcquisitionMode.SOFTWARE_TRIGGER)
    cam.send_trigger()
    clock.sleep(FRAME_ARRIVES_AFTER_S)
    _deliver_frame(cam, clock, frame_id=1)

    with cam._pause_streaming():
        pass
    clock.sleep(0.030)

    assert cam.get_is_streaming()
    assert cam.read_camera_frame() is None
