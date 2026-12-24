"""A failed hardware-sequenced burst must not leak a frame into the retry.

A burst fails, among other ways, when a frame the controller fired is late. That frame can still
arrive during the retry; paired with the retry's first capture it is saved under the wrong z, and
the retry's count and consecutive-id checks still pass. The worker restarts the camera stream before
giving up on a burst: what is still in the camera or its SDK is lost with the stream, and a frame the
driver had already read (the Hamamatsu read thread publishes a batch AFTER its DCAM read, outside the
capture lock) is delivered afterwards stamped with the run of the stream it was read in, which the
worker refuses.

An ordinary capture is the opposite case: its batch follows the camera, because the trigger itself
may restart the stream under it (a confocal unit re-arming the camera after a stalled scan).

Worker-level: a bare MultiPointWorker with the camera, controller and timing faked.
"""

import contextlib
import dataclasses
import gc
import threading
import weakref
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from control.core.multi_point_utils import CaptureInfo
from control.core.multi_point_worker import MultiPointWorker
from control.core.pending_captures import PendingCaptures
from control.core.sequenced_acquisition import ControllerDidNotStop
from control.microcontroller import CommandAborted
from control.sequencer_program import SeqError, SeqState, SequencerStatus


class _Frame(SimpleNamespace):
    """A camera frame. A subclass, so that a test can watch one being released (SimpleNamespace itself takes no
    weak references)."""


class FakeCamera:
    """Delivers frames to the worker's callback, each stamped with the run of the stream it was read in.

    A frame can be left IN FLIGHT: already read by the driver, not yet delivered (a frame callback ahead
    of the worker's is slow). Restarting the stream does NOT drop it - it is already in Python - so it is
    delivered during the next burst, carrying the number of the run before."""

    def __init__(self, callback):
        self._callback = callback
        self.generation = 1
        self.in_flight = []
        self.stream_restarts = 0

    def stream_generation(self) -> int:
        return self.generation

    def emit(self, frame_id: int, origin: str, *, in_flight: bool = False) -> None:
        frame = _Frame(frame_id=frame_id, frame=origin, stream_generation=self.generation)
        if in_flight:
            self.in_flight.append(frame)
        else:
            self._callback(frame)

    def deliver_in_flight(self) -> None:
        for frame in self.in_flight:
            self._callback(frame)
        self.in_flight = []

    def stop_streaming(self) -> None:
        pass  # what the driver had already read stays in Python

    def start_streaming(self) -> None:
        self.generation += 1
        self.stream_restarts += 1


def _bare_worker():
    w = MultiPointWorker.__new__(MultiPointWorker)
    w._ready_for_next_trigger = threading.Event()
    w._ready_for_next_trigger.set()
    w._image_callback_idle = threading.Event()
    w._image_callback_idle.set()
    w._pending_captures = PendingCaptures()
    w._log = MagicMock()
    w._timing = MagicMock()
    w._timing.get_timer.side_effect = lambda *_: contextlib.nullcontext()
    w._dispatch_frame = MagicMock()
    w._abort_due_to_error = MagicMock()
    w._frame_wait_timeout_s = lambda: 0.001  # a frame still in flight after this is "late"
    w._sequenced_burst_timeout_s = lambda *_: 1.0
    w._wait_for_sequence = lambda timeout: None
    w._sleep = lambda seconds: None
    w.abort_requested_fn = lambda: False
    w._sequence_unresolved = False
    w.microcontroller = MagicMock()
    w.camera = FakeCamera(w._image_callback)
    return w


def _captures(n):
    base = CaptureInfo(
        position=None,
        z_index=0,
        capture_time=0,
        z_piezo_um=20,
        configuration=None,
        save_directory="/tmp",
        file_id="test",
        region_id="r",
        fov=0,
        configuration_idx=0,
        time_point=0,
    )
    return [dataclasses.replace(base, z_index=z) for z in range(n)]


def test_a_frame_still_in_flight_from_a_failed_burst_is_not_paired_with_the_retry():
    w = _bare_worker()
    camera = w.camera
    # Both attempts fire all three frames; the first attempt's last frame is late.
    w.microcontroller.seq_status = SequencerStatus(SeqState.DONE, SeqError.NONE, 0, 3)
    attempts = []

    def run(*args):
        attempts.append(args)
        if len(attempts) == 1:
            camera.emit(100, "attempt1-z0")
            camera.emit(101, "attempt1-z1")
            camera.emit(102, "attempt1-z2", in_flight=True)  # still on its way past the frame timeout
        else:
            camera.deliver_in_flight()  # the first attempt's late frame, read before the restart, arrives first
            camera.emit(103, "attempt2-z0")
            camera.emit(104, "attempt2-z1")
            camera.emit(105, "attempt2-z2")

    w.microcontroller.seq_run.side_effect = run

    frames, reason = w._run_sequenced_burst(_captures(3), 1000, None)
    assert frames is None and "2 of 3" in reason
    assert camera.stream_restarts == 1, "the camera is resynchronized before the burst can be retried"

    frames, reason = w._run_sequenced_burst(_captures(3), 1000, None)
    assert reason is None
    assert [(frame.frame, info.z_index) for frame, info in frames] == [
        ("attempt2-z0", 0),
        ("attempt2-z1", 1),
        ("attempt2-z2", 2),
    ]
    assert any("Ignoring frame 102" in str(call) for call in w._log.warning.call_args_list)
    w._abort_due_to_error.assert_not_called()


def test_a_burst_the_controller_refused_also_resynchronizes_the_camera():
    """Every failed burst goes through the same resynchronization, not only the late-frame one."""
    w = _bare_worker()
    w.microcontroller.seq_status = SequencerStatus(SeqState.FAILED, SeqError.INTERLOCK_OPEN, 0, 0)

    frames, reason = w._run_sequenced_burst(_captures(3), 1000, None)

    assert frames is None and "interlock" in reason
    assert w.camera.stream_restarts == 1


def test_an_ordinary_capture_pairs_its_frame_after_the_trigger_restarted_the_stream():
    """AION/NL5: a stalled confocal scan is aborted inside send_trigger(), the camera re-armed (stream
    restart) and the scan retried. The retried scan's frame is this capture's, whatever run it is from."""
    w = _bare_worker()
    camera = w.camera
    w._ready_for_next_trigger.clear()
    w._pending_captures.expect(_captures(1), stream_generation=None, deliver=w._dispatch_frame)
    camera.start_streaming()  # the re-arm, inside the trigger
    camera.emit(7, "retried-scan")
    w._dispatch_frame.assert_called_once()
    assert w._dispatch_frame.call_args.args[0].frame == "retried-scan"
    assert w._ready_for_next_trigger.is_set()
    w._log.warning.assert_not_called()


def test_a_stream_restart_under_a_queued_burst_is_named_when_its_frame_is_refused():
    """The camera (or its driver) restarted its own stream under a queued burst. The burst's frames
    are suspect, so a frame of the new run is refused - the burst times out and is retried - and
    the log says what happened rather than that the capture was given up."""
    w = _bare_worker()
    camera = w.camera
    w._ready_for_next_trigger.clear()
    w._pending_captures.expect(_captures(3), stream_generation=camera.generation, deliver=w._dispatch_frame)
    camera.start_streaming()  # not the worker's doing
    camera.emit(7, "run2-z0")
    w._dispatch_frame.assert_not_called()
    assert not w._ready_for_next_trigger.is_set()
    assert len(w._pending_captures) == 3
    assert any(
        "frame 7" in str(call) and "for run 1" in str(call) for call in w._log.warning.call_args_list
    ), w._log.warning.call_args_list


def test_a_burst_is_not_started_after_an_abort_was_requested():
    """The software path checks the abort flag before every capture; the burst is one SEQ_RUN, so the check
    comes before it. Cancelling after sending would still let the controller fire the first exposure."""
    w = _bare_worker()
    w.abort_requested_fn = lambda: True
    frames, reason = w._run_sequenced_burst(_captures(3), 1000, None)
    assert frames is None and "aborted" in reason
    w.microcontroller.seq_run.assert_not_called()
    assert w.camera.stream_restarts == 0


def _abort_while_the_burst_runs(w, status):
    """The user aborts during the burst: the flag is clear when the burst starts and set once it runs."""
    aborted = []
    w.abort_requested_fn = lambda: bool(aborted)

    def run(*args):
        w.camera.emit(100, "z0")
        aborted.append(True)

    w.microcontroller.seq_run.side_effect = run
    w.microcontroller.seq_status = status


def test_a_burst_cancelled_by_the_users_abort_is_not_logged_as_a_failure():
    """An abort cancels the running burst and nothing of it is saved - as designed, and what the user asked
    for. Bench 2026-11-24: every abort left "burst failed and was discarded" in the log as a warning."""
    w = _bare_worker()
    _abort_while_the_burst_runs(w, SequencerStatus(SeqState.DONE, SeqError.CANCELED, 0, 1))

    frames, reason = w._run_sequenced_burst(_captures(3), 1000, None)

    assert frames is None and "CANCELED" in reason
    assert w.camera.stream_restarts == 1, "the camera is resynchronized after an abort as after a failure"
    assert not [call for call in w._log.warning.call_args_list if "failed" in str(call)]
    assert [call for call in w._log.info.call_args_list if "abort" in str(call) and "nothing saved" in str(call)]


def test_a_burst_that_fails_for_another_reason_during_an_abort_is_still_logged_as_a_failure():
    w = _bare_worker()
    _abort_while_the_burst_runs(w, SequencerStatus(SeqState.FAILED, SeqError.WAIT_TIMEOUT, 0, 1))

    frames, reason = w._run_sequenced_burst(_captures(3), 1000, None)

    assert frames is None
    assert [call for call in w._log.warning.call_args_list if "failed and was discarded" in str(call)]


def test_a_burst_the_host_gave_up_on_is_logged_as_a_failure_also_during_an_abort():
    """The cancel that ends an overrun (or a failed link) is the recovery's, not the abort's: with the abort flag
    set as well, the burst is still logged as the failure it is."""
    w = _bare_worker()
    _abort_while_the_burst_runs(w, SequencerStatus(SeqState.DONE, SeqError.CANCELED, 0, 1))

    def overrun(timeout):
        raise TimeoutError("no word from the controller")

    w._wait_for_sequence = overrun
    w._stop_unresolved_sequence = lambda why: True  # the controller reported the run over after the cancel

    frames, reason = w._run_sequenced_burst(_captures(3), 1000, None)

    assert frames is None
    assert [call for call in w._log.warning.call_args_list if "failed and was discarded" in str(call)]
    assert not [call for call in w._log.info.call_args_list if "cancelled by the abort" in str(call)]


def test_a_finished_burst_is_held_by_its_caller_alone():
    """A burst is hundreds of full frames. Once _run_sequenced_burst has returned it, nothing in the worker may
    still hold it: the caller hands it to the dispatcher and drops it, and that has to free the frames.
    Bench 2026-11-28: the last burst of an acquisition stayed alive in the idle GUI (2.4 GB at 200 frames)."""
    w = _bare_worker()
    w.microcontroller.seq_status = SequencerStatus(SeqState.DONE, SeqError.NONE, 0, 3)

    w.microcontroller.seq_run.side_effect = lambda *args: [w.camera.emit(100 + i, f"z{i}") for i in range(3)]

    frames, reason = w._run_sequenced_burst(_captures(3), 1000, None)
    assert reason is None and len(frames) == 3
    released = [weakref.ref(frame) for frame, _ in frames]
    del frames
    gc.collect()
    assert [ref() for ref in released] == [None, None, None]


def test_an_overrun_sequence_is_cancelled_before_the_camera_is_restarted():
    """The host's deadline passed with the controller still running: the run is cancelled and waited out
    before the camera stream is restarted, so no run keeps firing under the resynchronized camera."""
    w = _bare_worker()
    events = []

    def overrun(timeout):
        raise TimeoutError("the hardware sequence did not finish")

    w._wait_for_sequence = overrun
    w._overdue_cancel_wait_s = lambda: 1.0
    w.microcontroller.seq_cancel.side_effect = lambda: events.append("cancel")
    # Only the controller's own word that the run is over counts, not the host's busy flag.
    w.microcontroller.reported_idle_since_last_command.side_effect = [False, True]
    w.microcontroller.seq_status = SequencerStatus(SeqState.DONE, SeqError.CANCELED, 0, 1)
    start_streaming = w.camera.start_streaming

    def restart():
        events.append("camera restart")
        start_streaming()

    w.camera.start_streaming = restart
    frames, reason = w._run_sequenced_burst(_captures(3), 1000, None)
    assert frames is None
    assert events == ["cancel", "camera restart"]


def test_an_overrun_the_controller_never_reports_over_is_not_retried():
    """The cancel wait expires with no word from the controller (a wedged run, or a dead link: is_busy() would
    have been cleared by the read loop's abort without anything stopping). The camera is not restarted under
    a run that may still be firing, and the burst is handed to the user instead of retried."""
    w = _bare_worker()
    events = []

    def overrun(timeout):
        raise TimeoutError("the hardware sequence did not finish")

    w._wait_for_sequence = overrun
    w._overdue_cancel_wait_s = lambda: 0.0
    w.microcontroller.seq_cancel.side_effect = lambda: events.append("cancel")
    w.microcontroller.reported_idle_since_last_command.return_value = False
    w.microcontroller.is_busy.return_value = False  # the host's flag says idle; it is not evidence
    w.camera.start_streaming = lambda: events.append("camera restart")

    with pytest.raises(ControllerDidNotStop, match="did not report it over"):
        w._run_sequenced_burst(_captures(3), 1000, None)

    assert events == ["cancel"]
    assert w._ready_for_next_trigger.is_set()  # the worker is left consistent for whoever runs next


def _link_fault(timeout):
    """What wait_till_operation_is_completed() raises when the host gave up on the link: no word from the firmware."""
    raise CommandAborted(command_id=7, reason="Command timed out without an ack after 0.5 [s], and 6 retries")


def test_a_link_fault_during_the_burst_cancels_the_run_before_the_camera_is_restarted():
    """The host gave up on the link (no acknowledgement, or the checksum retries ran out): that abort carries no
    word from the firmware, so nothing says the run is over, and a run still firing under a restarted camera would
    pair its late frames into the retry. The run is cancelled and waited out, as an overrun is, before the stream
    restart; the burst is given up either way."""
    w = _bare_worker()
    events = []
    w._wait_for_sequence = _link_fault
    w._overdue_cancel_wait_s = lambda: 1.0
    w.microcontroller.seq_cancel.side_effect = lambda: events.append("cancel")
    w.microcontroller.reported_idle_since_last_command.side_effect = [False, True]
    w.microcontroller.seq_status = SequencerStatus(SeqState.DONE, SeqError.CANCELED, 0, 1)
    start_streaming = w.camera.start_streaming

    def restart():
        events.append("camera restart")
        start_streaming()

    w.camera.start_streaming = restart

    frames, reason = w._run_sequenced_burst(_captures(3), 1000, None)

    assert frames is None
    assert events == ["cancel", "camera restart"]
    w.microcontroller.acknowledge_aborted_command.assert_called_once()  # before the cancel is sent


def test_a_link_fault_the_controller_never_resolves_is_handed_to_the_user():
    """No word after the cancel either (the link is dead, or the controller is wedged): no camera restart, no retry."""
    w = _bare_worker()
    events = []
    w._wait_for_sequence = _link_fault
    w._overdue_cancel_wait_s = lambda: 0.0
    w.microcontroller.seq_cancel.side_effect = lambda: events.append("cancel")
    w.microcontroller.reported_idle_since_last_command.return_value = False
    w.microcontroller.is_busy.return_value = False  # the read loop's abort cleared the host's flag; not evidence
    w.microcontroller.seq_status = SequencerStatus(SeqState.EXPOSING, SeqError.NONE, 0, 1)  # still firing
    w.camera.start_streaming = lambda: events.append("camera restart")

    with pytest.raises(ControllerDidNotStop, match="did not report it over"):
        w._run_sequenced_burst(_captures(3), 1000, None)

    assert events == ["cancel"]
    assert w._ready_for_next_trigger.is_set()


def test_an_error_the_firmware_reported_is_its_own_word_and_needs_no_cancel():
    """The third kind of CommandAborted: the firmware itself failed the run (CMD_EXECUTION_ERROR with the sequencer
    status). The engine is terminal, so the camera is resynchronized straight away."""
    w = _bare_worker()
    status = SequencerStatus(SeqState.FAILED, SeqError.READY_LINE_STUCK, 0, 2)

    def failed_run(timeout):
        raise CommandAborted(command_id=7, reason="firmware reported CMD_EXECUTION_ERROR", seq_status=status)

    w._wait_for_sequence = failed_run
    w.microcontroller.seq_status = status

    frames, reason = w._run_sequenced_burst(_captures(3), 1000, None)

    assert frames is None and "READY_LINE_STUCK" in reason
    w.microcontroller.seq_cancel.assert_not_called()
    assert w.camera.stream_restarts == 1


def _overrun(timeout):
    raise TimeoutError("the hardware sequence did not finish")


def test_the_controllers_late_word_gives_the_hardware_back():
    """After ControllerDidNotStop the worker treats the piezo and the stage as the controller's. The controller's
    word can still come later (a COMPLETED for the cancel, or for a heartbeat since); once it has, the hardware is
    the worker's again, and the word is not asked for twice."""
    w = _bare_worker()
    w._wait_for_sequence = _overrun
    w._overdue_cancel_wait_s = lambda: 0.0
    w.microcontroller.reported_idle_since_last_command.return_value = False

    with pytest.raises(ControllerDidNotStop):
        w._run_sequenced_burst(_captures(3), 1000, None)
    assert w.hardware_sequence_unresolved()

    w.microcontroller.reported_idle_since_last_command.return_value = True
    assert not w.hardware_sequence_unresolved()
    w.microcontroller.reported_idle_since_last_command.return_value = False
    assert not w.hardware_sequence_unresolved()


def test_a_cancel_that_cannot_be_sent_still_leaves_the_hardware_the_controllers():
    """The link is down when the cancel goes out (the serial write raises): that is no word that the run is over
    either. The burst ends in ControllerDidNotStop like a cancel that got no answer, the camera is not restarted,
    and the hardware stays the controller's until its word comes."""
    w = _bare_worker()
    events = []
    w._wait_for_sequence = _link_fault
    w._overdue_cancel_wait_s = lambda: 0.0
    w.microcontroller.seq_cancel.side_effect = OSError("write failed: the device is gone")
    w.microcontroller.reported_idle_since_last_command.return_value = False
    w.microcontroller.seq_status = SequencerStatus(SeqState.EXPOSING, SeqError.NONE, 0, 1)
    w.camera.start_streaming = lambda: events.append("camera restart")

    with pytest.raises(ControllerDidNotStop, match="did not report it over"):
        w._run_sequenced_burst(_captures(3), 1000, None)

    assert events == []
    assert w.hardware_sequence_unresolved()
    assert w._ready_for_next_trigger.is_set()


def test_a_burst_that_ends_cleanly_leaves_the_hardware_the_workers():
    w = _bare_worker()
    w.microcontroller.seq_status = SequencerStatus(SeqState.DONE, SeqError.NONE, 0, 3)
    w.microcontroller.seq_run.side_effect = lambda *_: [w.camera.emit(100 + z, f"z{z}") for z in range(3)]

    frames, reason = w._run_sequenced_burst(_captures(3), 1000, None)

    assert reason is None
    assert not w.hardware_sequence_unresolved()
    w.microcontroller.reported_idle_since_last_command.assert_not_called()


def _serial_fault(*_):
    raise OSError("write failed: the device is gone")


def test_an_aborts_cancel_that_cannot_be_sent_leaves_the_hardware_the_controllers():
    """The user aborts under a running burst and the cancel's serial write raises. That is no word that the run is
    over: the burst ends like a link fault the controller never resolves, with the hardware left the controller's -
    not with the serial error on its way up past the latch, the piezo and the stage about to be moved under a run."""
    w = _bare_worker()
    w._wait_for_sequence = MultiPointWorker._wait_for_sequence.__get__(w)
    w._overdue_cancel_wait_s = lambda: 0.0
    w.abort_requested_fn = MagicMock(side_effect=[False] + [True] * 20)  # clear at the burst's start, set under it
    w.microcontroller.is_busy.return_value = True
    w.microcontroller.seq_cancel.side_effect = _serial_fault
    w.microcontroller.reported_idle_since_last_command.return_value = False
    w.microcontroller.seq_status = SequencerStatus(SeqState.EXPOSING, SeqError.NONE, 0, 1)

    with pytest.raises(ControllerDidNotStop, match="did not report it over"):
        w._run_sequenced_burst(_captures(3), 1000, None)

    assert w.hardware_sequence_unresolved()
    assert w.camera.stream_restarts == 0, "the camera is left alone under a run that may still fire"
    assert w._ready_for_next_trigger.is_set()


def test_a_run_command_that_fails_on_its_way_leaves_the_hardware_the_controllers():
    """SEQ_RUN's own write raises: whether the controller took it is not known. Without the controller's word the
    run may be firing, as after any other link fault."""
    w = _bare_worker()
    w._overdue_cancel_wait_s = lambda: 0.0
    w.microcontroller.seq_run.side_effect = _serial_fault
    w.microcontroller.reported_idle_since_last_command.return_value = False
    w.microcontroller.seq_status = None

    with pytest.raises(ControllerDidNotStop, match="did not report it over"):
        w._run_sequenced_burst(_captures(3), 1000, None)

    assert w.hardware_sequence_unresolved()
    assert w.camera.stream_restarts == 0


def test_a_command_that_fails_on_its_way_is_a_failed_burst_once_the_controller_reports_the_run_over():
    """The link came back for the cancel and the controller says no run is on: the burst is given up like any
    failed one (camera resynchronized, nothing saved), with the error that ended it in the reason."""
    w = _bare_worker()
    w._overdue_cancel_wait_s = lambda: 1.0
    w.microcontroller.seq_run.side_effect = _serial_fault
    w.microcontroller.reported_idle_since_last_command.return_value = True
    w.microcontroller.seq_status = SequencerStatus(SeqState.DONE, SeqError.CANCELED, 0, 0)

    frames, reason = w._run_sequenced_burst(_captures(3), 1000, None)

    assert frames is None and "the device is gone" in reason
    assert not w.hardware_sequence_unresolved()
    assert w.camera.stream_restarts == 1
