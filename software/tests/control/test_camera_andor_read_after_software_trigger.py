"""AndorCamera.read_camera_frame() after send_trigger(), when the reader gets there after the frame.

The read waited for the frame id to change from the value it had when the read began. A caller that is held up
between send_trigger() and read_frame() until its frame is in found the id already changed, waited for another
frame, which never comes in software trigger mode, and reported a timeout a second later: the frame it had asked
for was there all along. The first read after a software trigger now takes that frame, within the time it would have
waited for it. The same rule as DefaultCamera's (tests/squid/test_camera_read_after_software_trigger.py).

Time is a fake clock, so the timeouts cost nothing and the lateness is exact. Only the SDK boundary is faked, and
the read thread is not started: the tests run its loop themselves, for one frame at a time.
"""

import importlib
import os
import sys
import threading
import types
from unittest.mock import MagicMock

import pytest

import squid.logging
from squid.abc import CameraAcquisitionMode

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
    """The driver module's `time`: the computer's clock (time(), which can be set back) and the clock that only runs
    forward (perf_counter()). sleep() moves both on."""

    def __init__(self):
        self.now = 1000.0
        self.forward_only = 50.0

    def time(self):
        return self.now

    def perf_counter(self):
        return self.forward_only

    def sleep(self, seconds):
        self.now += seconds
        self.forward_only += seconds

    def set_back(self, seconds):
        self.now -= seconds


class _FakeSdkCamera:
    """The SDK3 features and calls a trigger, a read, a stream restart and a change of acquisition mode use."""

    AOIHeight = AOIWidth = 4
    AOIStride = 8
    ImageSizeBytes = 32

    def __init__(self, mode: CameraAcquisitionMode):
        self.TriggerMode = _TRIGGER_MODE[mode]
        self.CycleMode = "Continuous"
        self.ExposureTime = EXPOSURE_MS / 1000.0
        self.PixelEncoding = "Mono16"
        self.during_software_trigger = None  # what happens before SoftwareTrigger() returns

    def SoftwareTrigger(self):
        if self.during_software_trigger is not None:
            self.during_software_trigger()

    def _done(self, *args):
        pass

    AcquisitionStart = AcquisitionStop = flush = queue = _done


class _TriggerSent(threading.Event):
    """The driver's "a trigger is out" flag, with a hook for what another thread does the moment it is cleared."""

    when_next_cleared = None  # one shot

    def clear(self):
        super().clear()
        other_thread, self.when_next_cleared = self.when_next_cleared, None
        if other_thread is not None:
            other_thread()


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
    with cam._capture_lock:
        cam._allocate_read_buffers()
    cam._acquisition_started = True
    cam._frame_lock = threading.Lock()
    cam._current_frame = None
    cam._current_frame_received = None
    cam._frame_callbacks = []
    cam._frame_callbacks_enabled = True
    cam._process_raw_frame = lambda image: image
    cam._exposure_time_ms = EXPOSURE_MS
    cam._strobe_delay_us = READOUT_US
    cam._last_trigger_timestamp = 0
    cam._unread_software_trigger_time = None
    cam._trigger_sent = _TriggerSent()
    cam._is_streaming = threading.Event()
    cam._is_streaming.set()
    cam._read_thread_keep_running = threading.Event()
    cam._read_thread_wait_period_s = 1.0
    cam._read_thread_running = threading.Event()
    cam._read_thread_running.set()
    cam._ensure_read_thread_running = lambda: None  # no thread: the tests deliver the frames themselves
    cam._hw_trigger_fn = MagicMock()
    cam._hw_set_strobe_delay_ms_fn = None
    return cam


def _deliver_frame(cam, clock, frame_id, while_the_driver_has_it=None):
    """One frame through the driver's own read loop, run here for that one frame: the SDK hands over a buffer, the
    driver does the rest. `while_the_driver_has_it` is what another thread does from the moment the driver takes the
    camera as ready for the next trigger, the frame still to be processed and published."""

    def frame_from_the_sdk(timeout_ms):
        cam._read_thread_keep_running.clear()  # this frame, then the loop ends
        cam._trigger_sent.when_next_cleared = while_the_driver_has_it
        buffer = cam._buffer_queue[0]
        buffer[:] = frame_id
        return types.SimpleNamespace(_np_data=buffer)

    cam._camera.wait_buffer = frame_from_the_sdk
    cam._read_thread_keep_running.set()
    cam._read_frames_when_available()
    cam._read_thread_running.set()  # the loop marks its thread as ended on its way out; the camera's goes on
    frame = cam._current_frame
    assert frame is not None and frame.frame_id == frame_id, "the read loop did not publish this frame"
    return frame


def _at_the_next_call_of(cam, method_name, other_thread):
    """What another thread does while a read is at one of its steps: `other_thread` runs at the camera's next call of
    `method_name`, before the driver's own method. Set on this camera object only."""
    drivers_own = getattr(cam, method_name)
    waiting = [other_thread]

    def method(*args, **kwargs):
        if waiting:
            waiting.pop()()
        return drivers_own(*args, **kwargs)

    setattr(cam, method_name, method)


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
    # inside the read, after it has taken note of the first trigger
    _at_the_next_call_of(cam, "_current_frame_and_its_received_time", cam.send_trigger)

    assert cam.read_camera_frame() is None


def test_a_reader_never_gets_a_frame_from_before_its_software_trigger(clock):
    cam = _camera(CameraAcquisitionMode.SOFTWARE_TRIGGER)
    _deliver_frame(cam, clock, frame_id=1)
    clock.sleep(0.001)

    cam.send_trigger()
    clock.sleep(0.030)

    assert cam.read_camera_frame() is None, "the frame of this trigger never came: a timeout, not the old frame"


def test_a_frame_with_the_time_of_the_trigger_is_not_taken_for_the_frame_of_that_trigger(clock):
    """The frame must have come in later than the trigger was sent. One that came in at the trigger's own time, to
    the last digit of the clock, is not later: it is taken for a frame from before the trigger."""
    cam = _camera(CameraAcquisitionMode.SOFTWARE_TRIGGER)
    _deliver_frame(cam, clock, frame_id=1)

    cam.send_trigger()  # at the same reading of the clock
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


def test_a_frame_that_a_waiting_read_returned_is_not_handed_to_the_next_read_as_well(clock):
    """A read is already waiting when another thread sends the trigger, and returns that trigger's frame. The claim
    of the trigger on its frame ends there: left in place, it would give the same image to the next read too."""
    cam = _camera(CameraAcquisitionMode.SOFTWARE_TRIGGER)
    delivered = []

    def another_thread_triggers_and_the_frame_arrives():
        cam.send_trigger()
        clock.sleep(FRAME_ARRIVES_AFTER_S)
        delivered.append(_deliver_frame(cam, clock, frame_id=1))

    # inside the read, as its wait begins
    _at_the_next_call_of(cam, "get_frame_id", another_thread_triggers_and_the_frame_arrives)
    assert cam.read_camera_frame() is delivered[0]
    clock.sleep(0.030)

    assert cam.read_camera_frame() is None, "no new trigger: the frame already read is not handed out again"


def test_a_frame_the_driver_had_in_hand_when_the_trigger_was_sent_is_not_the_frame_of_that_trigger(clock):
    """The driver takes the camera as ready for the next trigger as soon as a frame has come in, before that frame is
    processed and published. A trigger sent in between is earlier than the time the frame carries, and the frame is
    not its frame: it came in before. A late reader of the new trigger must not be given it."""
    cam = _camera(CameraAcquisitionMode.SOFTWARE_TRIGGER)
    sent_at = []

    def another_thread_sends_the_next_trigger():
        clock.sleep(0.001)
        cam.send_trigger()
        sent_at.append(clock.now)
        clock.sleep(0.002)  # the rest of the processing

    cam.send_trigger()
    clock.sleep(FRAME_ARRIVES_AFTER_S)
    frame_before = _deliver_frame(cam, clock, frame_id=1, while_the_driver_has_it=another_thread_sends_the_next_trigger)
    assert frame_before.timestamp > sent_at[0], "the case under test: published after the next trigger was sent"
    clock.sleep(0.030)  # the reader of the new trigger is held up; its frame has not come

    assert cam.read_camera_frame() is None, "a timeout, not the frame of the trigger before"


def test_a_waiting_read_that_returns_the_frame_of_the_trigger_before_leaves_the_new_trigger_its_claim(clock):
    """As above, with a read already waiting for the earlier frame. That read returns it, and it is not the frame of
    the new trigger: the new trigger keeps its claim, so that its own reader, held up, still gets its frame."""
    cam = _camera(CameraAcquisitionMode.SOFTWARE_TRIGGER)
    delivered = []

    def another_thread_sends_the_next_trigger():
        clock.sleep(0.001)
        cam.send_trigger()
        clock.sleep(0.002)  # the rest of the processing

    def another_thread_triggers_and_the_frame_arrives():
        cam.send_trigger()
        clock.sleep(FRAME_ARRIVES_AFTER_S)
        delivered.append(
            _deliver_frame(cam, clock, frame_id=1, while_the_driver_has_it=another_thread_sends_the_next_trigger)
        )

    # inside the read, as its wait begins
    _at_the_next_call_of(cam, "get_frame_id", another_thread_triggers_and_the_frame_arrives)
    assert cam.read_camera_frame() is delivered[0]
    clock.sleep(FRAME_ARRIVES_AFTER_S)
    frame_of_the_new_trigger = _deliver_frame(cam, clock, frame_id=2)
    clock.sleep(0.030)  # the reader of the new trigger is held up until after its frame is in

    assert cam.read_camera_frame() is frame_of_the_new_trigger


def test_a_time_of_receipt_kept_for_another_frame_says_nothing_about_the_frame_in_hand(clock):
    """The driver keeps the time a frame came in together with the id of that frame, and writes both with the frame.
    Should the record ever name another frame, the frame in hand is not known to be later than the trigger: the read
    waits for the next frame, as it always did."""
    cam = _camera(CameraAcquisitionMode.SOFTWARE_TRIGGER)
    frame = _deliver_frame(cam, clock, frame_id=1)
    clock.sleep(0.001)

    cam.send_trigger()
    clock.sleep(FRAME_ARRIVES_AFTER_S)
    cam._current_frame_received = (frame.frame_id + 1, clock.forward_only)  # of the next frame, after the trigger
    clock.sleep(0.030)

    assert cam.read_camera_frame() is None


def test_a_clock_set_back_does_not_make_the_frame_before_count_as_later_than_the_trigger(clock):
    """The computer's clock can be set back at any moment (a time sync). On that clock the frame from before a trigger
    would then count as later than the trigger, and a read right after the trigger would return it at once instead
    of waiting for its own frame. Trigger and frame are compared on a clock that only runs forward."""
    cam = _camera(CameraAcquisitionMode.SOFTWARE_TRIGGER)
    cam.send_trigger()
    clock.sleep(FRAME_ARRIVES_AFTER_S)
    _deliver_frame(cam, clock, frame_id=1)
    clock.sleep(0.5)
    clock.set_back(2.0)

    cam.send_trigger()
    clock.sleep(0.005)  # the reader is not even late; the frame of this trigger has not come

    assert cam.read_camera_frame() is None, "a timeout, not the frame of the trigger before"


def test_a_frame_that_came_in_as_a_late_read_began_is_not_handed_to_the_next_read_as_well(clock):
    """A late read has taken note of its trigger, and before it looks at the frame in hand another thread sends the
    next trigger and that trigger's frame comes in. The read returns that frame: the newest, and the only one left.
    The claim of the new trigger on it ends there: left in place, it would give the same image to the next read too."""
    cam = _camera(CameraAcquisitionMode.SOFTWARE_TRIGGER)
    cam.send_trigger()
    clock.sleep(FRAME_ARRIVES_AFTER_S)
    _deliver_frame(cam, clock, frame_id=1)
    clock.sleep(0.030)  # the reader is held up until after its frame is in
    delivered = []

    def another_thread_triggers_and_the_frame_arrives():
        cam.send_trigger()
        clock.sleep(FRAME_ARRIVES_AFTER_S)
        delivered.append(_deliver_frame(cam, clock, frame_id=2))

    # inside the read, between its look at the last trigger and its look at the frame
    _at_the_next_call_of(cam, "_current_frame_and_its_received_time", another_thread_triggers_and_the_frame_arrives)
    assert cam.read_camera_frame() is delivered[0]
    clock.sleep(0.030)

    assert cam.read_camera_frame() is None, "no new trigger: the frame already read is not handed out again"


def test_a_late_read_leaves_its_claim_to_a_trigger_sent_after_the_frame_it_returns_came_in(clock):
    """As above, but the frame of the new trigger has not come when the read looks: the read returns the frame of its
    own trigger, which came in before the new trigger was sent. The new trigger keeps its claim, so that its own
    reader, held up, still gets its frame."""
    cam = _camera(CameraAcquisitionMode.SOFTWARE_TRIGGER)
    cam.send_trigger()
    clock.sleep(FRAME_ARRIVES_AFTER_S)
    triggered_frame = _deliver_frame(cam, clock, frame_id=1)
    clock.sleep(0.030)  # the reader is held up until after its frame is in

    # inside the read, between its look at the last trigger and its look at the frame
    _at_the_next_call_of(cam, "_current_frame_and_its_received_time", cam.send_trigger)
    assert cam.read_camera_frame() is triggered_frame
    clock.sleep(FRAME_ARRIVES_AFTER_S)
    frame_of_the_new_trigger = _deliver_frame(cam, clock, frame_id=2)
    clock.sleep(0.030)  # the reader of the new trigger is held up until after its frame is in

    assert cam.read_camera_frame() is frame_of_the_new_trigger


@pytest.mark.parametrize("slow_step", ["_current_frame_and_its_received_time", "get_total_frame_time"])
def test_a_read_that_began_within_its_time_limit_gets_its_frame_however_long_its_first_steps_take(clock, slow_step):
    """How late a read is, is counted to the moment it began. Its first steps (it takes the frame in hand, and works
    out how long it would wait) can take a while when the frame thread is busy: a read that began in time is not
    refused its frame for that."""
    cam = _camera(CameraAcquisitionMode.SOFTWARE_TRIGGER)
    cam.send_trigger()
    clock.sleep(FRAME_ARRIVES_AFTER_S)
    triggered_frame = _deliver_frame(cam, clock, frame_id=1)
    clock.sleep(1.000 - FRAME_ARRIVES_AFTER_S)  # held up for a little under the read timeout of this camera, 1.021 s

    _at_the_next_call_of(cam, slow_step, lambda: clock.sleep(0.050))  # and past it before the read compares
    assert cam.read_camera_frame() is triggered_frame


def test_a_read_that_began_just_past_its_time_limit_gets_a_timeout(clock):
    cam = _camera(CameraAcquisitionMode.SOFTWARE_TRIGGER)
    cam.send_trigger()
    clock.sleep(FRAME_ARRIVES_AFTER_S)
    _deliver_frame(cam, clock, frame_id=1)
    clock.sleep(1.040 - FRAME_ARRIVES_AFTER_S)  # held up for a little over the read timeout of this camera, 1.021 s

    assert cam.read_camera_frame() is None


def test_two_reads_under_way_at_once_are_not_both_given_the_frame_of_one_trigger(clock):
    """Two threads read the camera. The first read has taken note of the trigger when the second begins: the second
    is not the first read after the trigger, and waits for the next frame. A read takes the claim away at its start
    for this, not only when it returns the frame."""
    cam = _camera(CameraAcquisitionMode.SOFTWARE_TRIGGER)
    cam.send_trigger()
    clock.sleep(FRAME_ARRIVES_AFTER_S)
    triggered_frame = _deliver_frame(cam, clock, frame_id=1)
    clock.sleep(0.030)  # the reader is held up until after its frame is in
    given_to_the_second_read = []

    def another_thread_reads():
        given_to_the_second_read.append(cam.read_camera_frame())

    # inside the first read, after it has taken note of the trigger
    _at_the_next_call_of(cam, "_current_frame_and_its_received_time", another_thread_reads)
    assert cam.read_camera_frame() is triggered_frame

    assert given_to_the_second_read == [None], "one image, one read: the second read waited for the next frame"
