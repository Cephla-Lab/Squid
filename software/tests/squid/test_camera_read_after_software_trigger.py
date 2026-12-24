"""DefaultCamera.read_camera_frame() after send_trigger(), when the reader gets there after the frame.

The frame of a 1 ms exposure is back within a few ms. A caller that is held up between send_trigger() and
read_frame() for longer than one exposure (plus strobe delay) found a frame that was no longer "fresh", waited for
another one, which never comes in software trigger mode, and reported "Timed out waiting for frame": the frame it
had asked for was there all along. The first read after a software trigger now takes that frame, within the time
it would have waited for it.

Time is a fake clock, so the timeouts cost nothing and the lateness is exact.
"""

import logging
import threading
import types
from unittest.mock import MagicMock

import numpy as np
import pytest

import control.camera as camera_module
import squid.logging
from squid.abc import CameraAcquisitionMode, CameraFrame, CameraFrameFormat
from squid.config import CameraPixelFormat

EXPOSURE_MS = 1.0
STROBE_DELAY_US = 22_780  # the laser AF camera of the report: frames stay "fresh" for 23.78 ms

_GX = types.SimpleNamespace(
    GxSwitchEntry=types.SimpleNamespace(ON=1, OFF=0),
    GxTriggerSourceEntry=types.SimpleNamespace(SOFTWARE=0, LINE2=3),
)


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


@pytest.fixture
def clock(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(camera_module, "time", clock)
    monkeypatch.setattr(camera_module, "gx", _GX, raising=False)
    return clock


def _camera(mode: CameraAcquisitionMode):
    cam = object.__new__(camera_module.DefaultCamera)
    cam._log = squid.logging.get_logger("test_default_camera_read")
    cam._trigger_lock = threading.RLock()
    cam._frame_lock = threading.Lock()
    cam._current_frame = None
    cam._exposure_time_ms = EXPOSURE_MS
    cam._strobe_delay_us = STROBE_DELAY_US
    cam._last_trigger_timestamp = 0
    cam._software_trigger_unread = False
    cam._hw_trigger_fn = MagicMock()
    cam._camera = MagicMock()
    cam._camera.data_stream = [types.SimpleNamespace(acquisition_flag=True)]
    cam._camera.TriggerMode.get.return_value = (
        _GX.GxSwitchEntry.OFF if mode == CameraAcquisitionMode.CONTINUOUS else _GX.GxSwitchEntry.ON,
        "",
    )
    cam._camera.TriggerSource.get.return_value = (
        (
            _GX.GxTriggerSourceEntry.SOFTWARE
            if mode == CameraAcquisitionMode.SOFTWARE_TRIGGER
            else _GX.GxTriggerSourceEntry.LINE2
        ),
        "",
    )
    return cam


def _deliver_frame(cam, clock, frame_id):
    """What the SDK's capture callback leaves behind."""
    cam._current_frame = CameraFrame(
        frame_id=frame_id,
        timestamp=clock.time(),
        frame=np.full((2, 2), frame_id, dtype=np.uint8),
        frame_format=CameraFrameFormat.RAW,
        frame_pixel_format=CameraPixelFormat.MONO8,
    )
    return cam._current_frame


def test_a_reader_that_is_late_still_gets_the_frame_of_its_software_trigger(clock):
    cam = _camera(CameraAcquisitionMode.SOFTWARE_TRIGGER)
    _deliver_frame(cam, clock, frame_id=1)  # an earlier capture
    clock.sleep(1.0)

    cam.send_trigger()
    clock.sleep(0.003)
    triggered_frame = _deliver_frame(cam, clock, frame_id=2)
    clock.sleep(0.030)  # the caller is held up for longer than the 23.78 ms a frame stays fresh

    assert cam.read_camera_frame() is triggered_frame


def test_only_the_first_read_after_the_trigger_takes_its_frame_late(clock):
    cam = _camera(CameraAcquisitionMode.SOFTWARE_TRIGGER)
    cam.send_trigger()
    clock.sleep(0.003)
    triggered_frame = _deliver_frame(cam, clock, frame_id=1)
    clock.sleep(0.030)
    assert cam.read_camera_frame() is triggered_frame
    clock.sleep(0.030)

    assert cam.read_camera_frame() is None, "no new trigger: the frame already read is not handed out again"


def test_a_reader_later_than_the_time_it_would_have_waited_gets_a_timeout(clock):
    cam = _camera(CameraAcquisitionMode.SOFTWARE_TRIGGER)
    cam.send_trigger()
    clock.sleep(0.003)
    _deliver_frame(cam, clock, frame_id=1)
    clock.sleep(0.300)  # the read timeout of this camera is 195 ms

    assert cam.read_camera_frame() is None


def _late_read_lines(caplog):
    return [record.getMessage() for record in caplog.records if "Late read" in record.getMessage()]


def test_a_late_read_that_takes_its_frame_writes_how_late_it_was_to_the_log(clock, caplog):
    """A read that takes its frame late returns like any other, so the log is the only place where late reads can be
    counted and sized: one line each, with the time since the trigger and the age of the frame."""
    cam = _camera(CameraAcquisitionMode.SOFTWARE_TRIGGER)
    cam.send_trigger()
    clock.sleep(0.003)
    triggered_frame = _deliver_frame(cam, clock, frame_id=1)
    clock.sleep(0.030)

    with caplog.at_level(logging.DEBUG, logger="squid"):
        assert cam.read_camera_frame() is triggered_frame

    lines = _late_read_lines(caplog)
    assert len(lines) == 1
    assert "33.0 ms" in lines[0], "the read began 3 ms + 30 ms after the trigger"
    assert "30.0 ms" in lines[0], "the frame came in 30 ms before the read"


def test_a_read_that_finds_its_frame_still_fresh_writes_no_late_read_line(clock, caplog):
    cam = _camera(CameraAcquisitionMode.SOFTWARE_TRIGGER)
    cam.send_trigger()
    clock.sleep(0.003)
    triggered_frame = _deliver_frame(cam, clock, frame_id=1)
    clock.sleep(0.005)

    with caplog.at_level(logging.DEBUG, logger="squid"):
        assert cam.read_camera_frame() is triggered_frame

    assert _late_read_lines(caplog) == []


def test_a_read_that_waits_for_its_frame_writes_no_late_read_line(clock, caplog):
    cam = _camera(CameraAcquisitionMode.SOFTWARE_TRIGGER)
    cam.send_trigger()
    clock.sleep(0.001)
    clock.during_next_time_call = lambda: _deliver_frame(cam, clock, frame_id=1)  # while the read waits

    with caplog.at_level(logging.DEBUG, logger="squid"):
        frame = cam.read_camera_frame()

    assert frame is not None and frame.frame_id == 1
    assert _late_read_lines(caplog) == []


def test_a_read_that_times_out_writes_no_late_read_line(clock, caplog):
    cam = _camera(CameraAcquisitionMode.SOFTWARE_TRIGGER)
    cam.send_trigger()
    clock.sleep(0.003)
    _deliver_frame(cam, clock, frame_id=1)
    clock.sleep(0.300)  # the read timeout of this camera is 195 ms

    with caplog.at_level(logging.DEBUG, logger="squid"):
        assert cam.read_camera_frame() is None

    assert _late_read_lines(caplog) == []


def test_a_trigger_sent_during_a_read_does_not_bring_an_earlier_frame_back_within_reach(clock):
    """Another thread sends a second trigger while a read that came too late for the first trigger's frame is under
    way. The read judges that frame by the trigger it had seen: the second trigger's later time must not make the
    frame count as just triggered."""
    cam = _camera(CameraAcquisitionMode.SOFTWARE_TRIGGER)
    cam.send_trigger()
    clock.sleep(0.003)
    _deliver_frame(cam, clock, frame_id=1)
    clock.sleep(0.300)  # too late for this frame: the read timeout of this camera is 195 ms
    clock.during_next_time_call = cam.send_trigger  # inside the read, after it has compared frame and trigger times

    assert cam.read_camera_frame() is None


def test_a_reader_never_gets_a_frame_from_before_its_software_trigger(clock):
    cam = _camera(CameraAcquisitionMode.SOFTWARE_TRIGGER)
    _deliver_frame(cam, clock, frame_id=1)
    clock.sleep(0.001)  # still fresh: only the trigger time rules it out

    cam.send_trigger()

    assert cam.read_camera_frame() is None, "the frame of this trigger never came: a timeout, not the old frame"


def test_a_hardware_triggered_read_does_not_take_a_frame_that_is_no_longer_fresh(clock):
    """Hardware triggers also reach the camera straight from the microcontroller (contrast AF does this), which the
    camera object does not see. So there, a frame newer than the last send_trigger() is not known to be the frame of
    the trigger this read follows, and only a fresh one is reused."""
    cam = _camera(CameraAcquisitionMode.HARDWARE_TRIGGER)

    cam.send_trigger(EXPOSURE_MS)
    clock.sleep(0.003)
    _deliver_frame(cam, clock, frame_id=1)
    clock.sleep(0.030)  # a trigger from the microcontroller follows, not seen here; its frame has not arrived

    assert cam.read_camera_frame() is None


def test_a_change_of_acquisition_mode_ends_the_claim_on_the_last_software_triggered_frame(clock, monkeypatch):
    cam = _camera(CameraAcquisitionMode.SOFTWARE_TRIGGER)
    monkeypatch.setattr(cam, "set_exposure_time", lambda exposure_time_ms: None)
    cam.send_trigger()
    clock.sleep(0.003)
    _deliver_frame(cam, clock, frame_id=1)

    cam._set_acquisition_mode_imp(CameraAcquisitionMode.CONTINUOUS)
    clock.sleep(0.030)  # the stream is free-running now; the next frame has not arrived

    assert cam.read_camera_frame() is None
