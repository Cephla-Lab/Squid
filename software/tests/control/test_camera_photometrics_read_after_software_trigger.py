"""PhotometricsCamera.read_camera_frame() after send_trigger(), when the reader gets there after the frame.

The read waited for the frame id to change from the value it had when the read began. A caller that is held up
between send_trigger() and read_frame() until its frame is in found the id already changed, waited for another
frame, which never comes in software trigger mode, and reported a timeout a second later: the frame it had asked
for was there all along. The first read after a software trigger now takes that frame, within the time it would have
waited for it. The same rule as DefaultCamera's (tests/squid/test_camera_read_after_software_trigger.py).

Time is a fake clock, so the timeouts cost nothing and the lateness is exact. Only the SDK boundary is faked, and
the read thread is not started: the tests put a frame where that thread leaves it.
"""

import importlib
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
READOUT_MS = 15.0  # the rolling shutter's sweep; the read timeout of this camera is then 1.026 s
FRAME_ARRIVES_AFTER_S = 0.030

# pyvcam takes exp_mode as a name and gives it back as PVCAM's number for it.
_EXP_MODE_NAME = {
    CameraAcquisitionMode.CONTINUOUS: "Internal Trigger",
    CameraAcquisitionMode.SOFTWARE_TRIGGER: "Software Trigger Edge",
    CameraAcquisitionMode.HARDWARE_TRIGGER: "Edge Trigger",
}
_EXP_MODE_CODE = {"Internal Trigger": 1792, "Edge Trigger": 2304, "Software Trigger Edge": 3072}

camera_photometrics = None  # the driver module, imported against a fake pyvcam by the fixture below


@pytest.fixture(scope="module", autouse=True)
def _driver_against_a_fake_sdk():
    """pyvcam needs Photometrics' PVCAM and is not installed in CI: import control.camera_photometrics with a
    stand-in module in place, and undo both afterwards (as tests/control/test_camera_andor.py does for Andor)."""
    global camera_photometrics
    saved = {name: sys.modules.get(name) for name in ("pyvcam", "pyvcam.camera", "control.camera_photometrics")}

    module = types.ModuleType("pyvcam")
    module.pvc = MagicMock()
    camera = types.ModuleType("pyvcam.camera")
    camera.Camera = MagicMock()
    module.camera = camera
    sys.modules["pyvcam"] = module
    sys.modules["pyvcam.camera"] = camera
    sys.modules.pop("control.camera_photometrics", None)
    camera_photometrics = importlib.import_module("control.camera_photometrics")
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


class _FakePvcam:
    """The pyvcam calls a trigger, a read, a stream restart and a change of acquisition mode make."""

    def __init__(self, mode: CameraAcquisitionMode):
        self._exp_mode_code = _EXP_MODE_CODE[_EXP_MODE_NAME[mode]]
        self.exp_time = int(EXPOSURE_MS)
        self.during_software_trigger = None  # what happens before sw_trigger() returns
        self.during_finish = None  # what another thread does while the SDK stops the stream

    @property
    def exp_mode(self):
        return self._exp_mode_code

    @exp_mode.setter
    def exp_mode(self, name: str):
        self._exp_mode_code = _EXP_MODE_CODE[name]

    def sw_trigger(self):
        if self.during_software_trigger is not None:
            self.during_software_trigger()

    def finish(self):
        if self.during_finish is not None:
            self.during_finish()

    def start_live(self):
        pass

    def abort(self):
        pass


@pytest.fixture
def clock(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(camera_photometrics, "time", clock)
    return clock


def _camera(mode: CameraAcquisitionMode):
    """A PhotometricsCamera with __init__ skipped, streaming in `mode`, its read thread taken as running."""
    cam = object.__new__(camera_photometrics.PhotometricsCamera)
    cam._log = squid.logging.get_logger("test_photometrics_read")
    cam._camera = _FakePvcam(mode)
    cam._trigger_lock = threading.RLock()
    cam._read_thread_lock = threading.Lock()
    cam._read_thread = None  # no thread: the tests deliver the frames themselves
    cam._read_thread_keep_running = threading.Event()
    cam._read_thread_running = threading.Event()
    cam._read_thread_running.set()
    cam._ensure_read_thread_running = lambda: None
    cam._frame_lock = threading.Lock()
    cam._current_frame = None
    cam._exposure_time_ms = EXPOSURE_MS
    cam._strobe_delay_ms = READOUT_MS
    cam._last_trigger_timestamp = 0
    cam._unread_software_trigger_time = None
    cam._trigger_sent = threading.Event()
    cam._is_streaming = threading.Event()
    cam._is_streaming.set()
    cam._hw_trigger_fn = MagicMock()
    cam._hw_set_strobe_delay_ms_fn = None
    return cam


def _deliver_frame(cam, clock, frame_id):
    """What the read thread leaves behind for a frame."""
    with cam._frame_lock:
        cam._current_frame = CameraFrame(
            frame_id=frame_id,
            timestamp=clock.time(),
            frame=np.full((2, 2), frame_id, dtype=np.uint16),
            frame_format=CameraFrameFormat.RAW,
            frame_pixel_format=CameraPixelFormat.MONO16,
        )
    cam._trigger_sent.clear()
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
    clock.sleep(2.0)  # the read timeout of this camera is 1.026 s

    assert cam.read_camera_frame() is None


def test_a_trigger_sent_during_a_read_does_not_bring_an_earlier_frame_back_within_reach(clock):
    """Another thread sends a second trigger while a read that came too late for the first trigger's frame is under
    way. The read judges that frame by the trigger it had seen: the second trigger's later time must not make the
    frame count as just triggered."""
    cam = _camera(CameraAcquisitionMode.SOFTWARE_TRIGGER)
    cam.send_trigger()
    clock.sleep(FRAME_ARRIVES_AFTER_S)
    _deliver_frame(cam, clock, frame_id=1)
    clock.sleep(2.0)  # too late for this frame: the read timeout of this camera is 1.026 s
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

    cam._set_acquisition_mode_imp(CameraAcquisitionMode.CONTINUOUS)
    clock.sleep(0.030)  # the stream is free-running now; the next frame has not arrived

    assert cam.get_acquisition_mode() == CameraAcquisitionMode.CONTINUOUS
    assert cam.get_is_streaming()
    assert cam.read_camera_frame() is None


def test_a_restart_of_the_stream_ends_the_claim_on_the_last_software_triggered_frame(clock):
    """A settings change that pauses the stream (exposure time, region, pixel format) comes between the trigger and
    the read: the frame in hand was taken with the settings of before."""
    cam = _camera(CameraAcquisitionMode.SOFTWARE_TRIGGER)
    cam.send_trigger()
    clock.sleep(FRAME_ARRIVES_AFTER_S)
    _deliver_frame(cam, clock, frame_id=1)

    with cam._pause_streaming():
        pass
    clock.sleep(0.030)

    assert cam.get_is_streaming()
    assert cam.read_camera_frame() is None


def test_a_trigger_dropped_during_a_settings_change_is_not_given_the_frame_of_the_trigger_before(clock):
    """send_trigger() drops a trigger, without a word to its caller, while a settings change on another thread holds
    the stream stopped, and this driver reports that it is streaming until the stop is done. That caller's read then
    follows no trigger of its own, and must not be handed the frame of the trigger before, which went to the
    callbacks (a live view, an acquisition) and was never read."""
    cam = _camera(CameraAcquisitionMode.SOFTWARE_TRIGGER)
    cam.send_trigger()
    clock.sleep(FRAME_ARRIVES_AFTER_S)
    _deliver_frame(cam, clock, frame_id=1)
    clock.sleep(0.5)
    reads = []
    fired = []
    cam._camera.during_software_trigger = lambda: fired.append(clock.now)

    def trigger_then_read():
        cam.send_trigger()  # dropped: the settings change holds the trigger lock
        reads.append(cam.read_camera_frame())

    def while_the_sdk_stops_the_stream():
        caller = threading.Thread(target=trigger_then_read)
        caller.start()
        caller.join(10)

    cam._camera.during_finish = while_the_sdk_stops_the_stream

    with cam._pause_streaming():
        pass

    assert fired == [], "the second trigger never reached the camera"
    assert reads == [None]
