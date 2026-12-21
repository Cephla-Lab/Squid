"""TucsenCamera.read_camera_frame() after send_trigger(), when the reader gets there after the frame.

The read waited for the frame id to change from the value it had when the read began. A caller that is held up
between send_trigger() and read_frame() until its frame is in found the id already changed, waited for another
frame, which never comes in software trigger mode, and reported a timeout a second later: the frame it had asked
for was there all along. The first read after a software trigger now takes that frame, within the time it would have
waited for it. The same rule as DefaultCamera's (tests/squid/test_camera_read_after_software_trigger.py).

Time is a fake clock, so the timeouts cost nothing and the lateness is exact. Only the SDK boundary is faked.
"""

import ctypes
import sys
import threading
from unittest import mock

import numpy as np
import pytest

import squid.logging
from squid.abc import CameraAcquisitionMode, CameraFrame, CameraFrameFormat
from squid.config import CameraPixelFormat, TucsenCameraModel

# control/TUCam.py loads the vendor library (libTUCam.so.1 / TUCam.dll) at import time. Only that load is patched,
# and only while importing, so the driver module is the real one. Where the library is not installed the two
# modules are taken out of sys.modules again: tests/control/test_camera_tucsen.py skips itself on a failed import
# and must go on doing so, whichever file is imported first.
_not_yet_imported = [name for name in ("control.TUCam", "control.camera_tucsen") if name not in sys.modules]
with mock.patch.object(ctypes.cdll, "LoadLibrary", return_value=mock.MagicMock()):
    import control.camera_tucsen as camera_tucsen
for _name in _not_yet_imported:
    sys.modules.pop(_name, None)

EXPOSURE_MS = 10.0
READOUT_MS = 22.94  # a full 400BSI V3 frame; the read timeout of this camera is then 1.034 s
FRAME_ARRIVES_AFTER_S = 0.035

_CAPTURE_MODE = {
    CameraAcquisitionMode.CONTINUOUS: camera_tucsen.TUCAM_CAPTURE_MODES.TUCCM_SEQUENCE.value,
    CameraAcquisitionMode.SOFTWARE_TRIGGER: camera_tucsen.TUCAM_CAPTURE_MODES.TUCCM_TRIGGER_SOFTWARE.value,
    CameraAcquisitionMode.HARDWARE_TRIGGER: camera_tucsen.TUCAM_CAPTURE_MODES.TUCCM_TRIGGER_STANDARD.value,
}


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


class _FakeSdk:
    """The TUCam calls a trigger, a read, a stream restart and a change of acquisition mode make."""

    def __init__(self):
        self.capture_mode = None
        self.during_software_trigger = None  # what happens before TUCAM_Cap_DoSoftwareTrigger returns

    def _success(self, *args):
        return camera_tucsen.TUCAMRET.TUCAMRET_SUCCESS

    TUCAM_Buf_AbortWait = TUCAM_Buf_DataCallBack = TUCAM_Cap_Start = TUCAM_Cap_Stop = _success

    def TUCAM_Cap_GetTrigger(self, handle, trigger_attr):
        trigger_attr.contents.nTgrMode = self.capture_mode
        return camera_tucsen.TUCAMRET.TUCAMRET_SUCCESS

    def TUCAM_Cap_SetTrigger(self, handle, trigger_attr):
        self.capture_mode = trigger_attr.nTgrMode
        return camera_tucsen.TUCAMRET.TUCAMRET_SUCCESS

    def TUCAM_Cap_DoSoftwareTrigger(self, handle):
        if self.during_software_trigger is not None:
            self.during_software_trigger()
        return camera_tucsen.TUCAMRET.TUCAMRET_SUCCESS


@pytest.fixture
def clock(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(camera_tucsen, "time", clock)
    return clock


@pytest.fixture
def sdk(monkeypatch):
    sdk = _FakeSdk()
    for name in dir(sdk):
        if name.startswith("TUCAM_"):
            monkeypatch.setattr(camera_tucsen, name, getattr(sdk, name))
    return sdk


def _camera(mode: CameraAcquisitionMode, sdk: _FakeSdk):
    """A TucsenCamera (400BSI V3) with __init__ skipped, streaming in `mode`."""
    sdk.capture_mode = _CAPTURE_MODE[mode]
    cam = object.__new__(camera_tucsen.TucsenCamera)
    cam._log = squid.logging.get_logger("test_tucsen_read")
    cam._trigger_lock = threading.RLock()
    cam._frame_lock = threading.Lock()
    cam._current_frame = None
    cam._exposure_time_ms = EXPOSURE_MS
    cam._strobe_delay_ms = READOUT_MS
    cam._last_trigger_timestamp = 0
    cam._unread_software_trigger_time = None
    cam._trigger_sent = threading.Event()
    cam._is_streaming = threading.Event()
    cam._is_streaming.set()
    cam._hw_trigger_fn = mock.MagicMock()
    cam._camera = None  # the SDK handle: every call that takes it is faked
    cam._model_properties = camera_tucsen.TucsenCamera._get_model_properties(TucsenCameraModel.DHYANA_400BSI_V3)
    cam._trigger_attr = camera_tucsen.TUCAM_TRIGGER_ATTR()
    cam._m_frame = object()  # the image buffer is allocated
    cam._frame_callback_fn = None
    return cam


def _deliver_frame(cam, clock, frame_id):
    """What the SDK's frame callback leaves behind."""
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


def test_a_reader_that_is_late_still_gets_the_frame_of_its_software_trigger(clock, sdk):
    cam = _camera(CameraAcquisitionMode.SOFTWARE_TRIGGER, sdk)
    _deliver_frame(cam, clock, frame_id=1)  # an earlier capture
    clock.sleep(1.0)

    cam.send_trigger()
    clock.sleep(FRAME_ARRIVES_AFTER_S)
    triggered_frame = _deliver_frame(cam, clock, frame_id=2)
    clock.sleep(0.030)  # the caller is held up until after its frame is in

    assert cam.read_camera_frame() is triggered_frame


def test_a_frame_that_arrives_before_send_trigger_returns_is_still_the_frame_of_that_trigger(clock, sdk):
    """The frame callback runs on the SDK's thread: a caller held up inside send_trigger(), after the camera has
    taken the trigger, finds a frame that is older than the moment send_trigger() returned."""
    cam = _camera(CameraAcquisitionMode.SOFTWARE_TRIGGER, sdk)
    delivered = []

    def trigger_taken_then_caller_held_up():
        clock.sleep(FRAME_ARRIVES_AFTER_S)
        delivered.append(_deliver_frame(cam, clock, frame_id=1))
        clock.sleep(0.030)

    sdk.during_software_trigger = trigger_taken_then_caller_held_up

    cam.send_trigger()

    assert cam.read_camera_frame() is delivered[0]


def test_only_the_first_read_after_the_trigger_takes_its_frame_late(clock, sdk):
    cam = _camera(CameraAcquisitionMode.SOFTWARE_TRIGGER, sdk)
    cam.send_trigger()
    clock.sleep(FRAME_ARRIVES_AFTER_S)
    triggered_frame = _deliver_frame(cam, clock, frame_id=1)
    clock.sleep(0.030)
    assert cam.read_camera_frame() is triggered_frame
    clock.sleep(0.030)

    assert cam.read_camera_frame() is None, "no new trigger: the frame already read is not handed out again"


def test_a_reader_later_than_the_time_it_would_have_waited_gets_a_timeout(clock, sdk):
    cam = _camera(CameraAcquisitionMode.SOFTWARE_TRIGGER, sdk)
    cam.send_trigger()
    clock.sleep(FRAME_ARRIVES_AFTER_S)
    _deliver_frame(cam, clock, frame_id=1)
    clock.sleep(2.0)  # the read timeout of this camera is 1.034 s

    assert cam.read_camera_frame() is None


def test_a_trigger_sent_during_a_read_does_not_bring_an_earlier_frame_back_within_reach(clock, sdk):
    """Another thread sends a second trigger while a read that came too late for the first trigger's frame is under
    way. The read judges that frame by the trigger it had seen: the second trigger's later time must not make the
    frame count as just triggered."""
    cam = _camera(CameraAcquisitionMode.SOFTWARE_TRIGGER, sdk)
    cam.send_trigger()
    clock.sleep(FRAME_ARRIVES_AFTER_S)
    _deliver_frame(cam, clock, frame_id=1)
    clock.sleep(2.0)  # too late for this frame: the read timeout of this camera is 1.034 s
    clock.during_next_time_call = cam.send_trigger  # inside the read, after it has compared frame and trigger times

    assert cam.read_camera_frame() is None


def test_a_reader_never_gets_a_frame_from_before_its_software_trigger(clock, sdk):
    cam = _camera(CameraAcquisitionMode.SOFTWARE_TRIGGER, sdk)
    _deliver_frame(cam, clock, frame_id=1)
    clock.sleep(0.001)

    cam.send_trigger()
    clock.sleep(0.030)

    assert cam.read_camera_frame() is None, "the frame of this trigger never came: a timeout, not the old frame"


def test_a_frame_with_the_time_of_the_trigger_is_not_taken_for_the_frame_of_that_trigger(clock, sdk):
    """Where time.time() counts in coarse steps (Windows before Python 3.13), the frame that came just before a
    trigger carries the trigger's own time. It is a frame from before the trigger all the same."""
    cam = _camera(CameraAcquisitionMode.SOFTWARE_TRIGGER, sdk)
    _deliver_frame(cam, clock, frame_id=1)

    cam.send_trigger()  # within the same step of the clock
    clock.sleep(0.030)

    assert cam.read_camera_frame() is None


@pytest.mark.parametrize("mode", [CameraAcquisitionMode.HARDWARE_TRIGGER, CameraAcquisitionMode.CONTINUOUS])
def test_a_read_in_another_mode_still_waits_for_the_next_frame(clock, sdk, mode):
    """Hardware triggers also reach the camera straight from the microcontroller (contrast AF does this), which the
    camera object does not see, and a continuous stream needs no trigger at all. So there, a frame newer than the
    last send_trigger() is not known to be the frame this read is after, and the read waits for the next one."""
    cam = _camera(mode, sdk)

    cam.send_trigger(EXPOSURE_MS)
    clock.sleep(FRAME_ARRIVES_AFTER_S)
    _deliver_frame(cam, clock, frame_id=1)
    clock.sleep(0.030)  # the next frame has not arrived

    assert cam.read_camera_frame() is None


def test_a_change_of_acquisition_mode_ends_the_claim_on_the_last_software_triggered_frame(clock, sdk, monkeypatch):
    cam = _camera(CameraAcquisitionMode.SOFTWARE_TRIGGER, sdk)
    monkeypatch.setattr(cam, "_update_internal_settings", lambda: None)
    monkeypatch.setattr(cam, "set_exposure_time", lambda exposure_time_ms: None)
    cam.send_trigger()
    clock.sleep(FRAME_ARRIVES_AFTER_S)
    _deliver_frame(cam, clock, frame_id=1)

    cam._set_acquisition_mode_imp(CameraAcquisitionMode.CONTINUOUS)
    clock.sleep(0.030)  # the stream is free-running now; the next frame has not arrived

    assert cam.get_acquisition_mode() == CameraAcquisitionMode.CONTINUOUS
    assert cam.read_camera_frame() is None


def test_a_restart_of_the_stream_ends_the_claim_on_the_last_software_triggered_frame(clock, sdk):
    """A settings change that pauses the stream (region, binning) comes between the trigger and the read: the frame
    in hand was taken with the settings of before."""
    cam = _camera(CameraAcquisitionMode.SOFTWARE_TRIGGER, sdk)
    cam.send_trigger()
    clock.sleep(FRAME_ARRIVES_AFTER_S)
    _deliver_frame(cam, clock, frame_id=1)

    with cam._pause_streaming():
        pass
    clock.sleep(0.030)

    assert cam.read_camera_frame() is None
