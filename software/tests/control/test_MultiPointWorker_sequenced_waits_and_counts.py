"""Four small rules of the hardware-sequenced worker, from the review of the worker PR (#656):

- a FOV whose burst was given up is not counted as finished;
- the sequencer's waits are for an elapsed time, whatever happens to the wall clock meanwhile;
- a burst's batch is closed before it is asked whether it had a gap;
- a failed burst leaves the piezo at the stack start, also when the camera does not restart after it.

The workers are the fixtures of the retry and the Z FIRST tests.
"""

import time
from unittest.mock import MagicMock

import pytest

import control.core.multi_point_worker
from control.core.multi_point_worker import MultiPointWorker
from control.core.pending_captures import PendingCaptures
from control.core.sequenced_acquisition import ControllerDidNotStop
from control.sequencer_program import SeqError, SeqState, SequencerStatus
from tests.control.test_MultiPointWorker_sequenced_retry import _bare_worker, _captures
from tests.control.test_MultiPointWorker_sequenced_z_first import A, B, START_UM, _worker


def _fov_worker(**kwargs):
    """The Z FIRST fixture's worker on acquire_at_position's way in. An intervention aborts the run as it does in
    the acquisition: through the worker's own abort, which the abort flag then reports."""
    w = _worker([A, B], "CHANNEL FIRST", **kwargs)
    del w._ask_user_to_intervene  # the worker's own: it ends in _abort_due_to_error()
    w._abort_due_to_error = MagicMock()
    w.abort_requested_fn = lambda: w._abort_due_to_error.called
    w._slack_notifier = None
    w.use_piezo = True
    w.z_stacking_config = "FROM BOTTOM"
    w._timepoint_fov_count = 0
    w.perform_autofocus = MagicMock(return_value=True)
    w.prepare_z_stack = MagicMock()
    return w


def _told(w) -> str:
    """What the user was told when the run was handed to them."""
    return w.callbacks.signal_user_intervention_needed.call_args.args[0]


def test_a_fov_whose_burst_was_handed_over_is_counted_as_finished():
    w = _fov_worker()

    w.acquire_at_position("A1", "/tmp", 0)

    assert w._burst_dispatcher.submit.called
    assert w._timepoint_fov_count == 1


def test_a_fov_whose_burst_was_given_up_is_not_counted_as_finished():
    """Three failed attempts end in the intervention and nothing of the FOV is saved. Progress and the Slack time
    point stats count finished FOVs, as the software path does: a FOV the run was aborted in is not one."""
    w = _fov_worker(failing={("A", 1), ("A", 2), ("A", 3)})

    w.acquire_at_position("A1", "/tmp", 0)

    assert len(w.runs) == 3 and not w._burst_dispatcher.submit.called
    assert w._timepoint_fov_count == 0


def test_a_fov_the_controller_did_not_stop_under_is_not_counted_as_finished():
    w = _fov_worker()
    w._run_sequenced_burst = MagicMock(side_effect=ControllerDidNotStop("the controller did not report it over"))

    w.acquire_at_position("A1", "/tmp", 0)

    assert w._timepoint_fov_count == 0


class _WallClockSetBack:
    """The time module as the worker sees it, with a wall clock that is set back an hour at every reading (a
    clock correction while a wait runs). A wait that keeps reading it never ends, so the readings are limited."""

    def __init__(self):
        self._wall = time.time()
        self._readings = 0

    def time(self):
        self._readings += 1
        assert self._readings < 50, "the wait is measured on the wall clock and did not end"
        self._wall -= 3600
        return self._wall

    def __getattr__(self, name):
        return getattr(time, name)


def _wait_for_the_run(w):
    w.microcontroller.is_busy.return_value = True  # the run never ends
    with pytest.raises(TimeoutError):
        MultiPointWorker._wait_for_sequence(w, 0.02)


def _wait_for_the_cancel(w):
    w._overdue_cancel_wait_s = lambda: 0.02
    w.microcontroller.reported_idle_since_last_command.return_value = False  # no word from the controller
    assert MultiPointWorker._stop_unresolved_sequence(w, "The hardware sequence overran") is False


def _wait_for_the_fired_frames(w):
    w._frame_wait_timeout_s = lambda: 0.02
    w.microcontroller.seq_status = SequencerStatus(SeqState.FAILED, SeqError.READY_LINE_STUCK, 0, 1)
    MultiPointWorker._wait_for_fired_frames(w, [], expected=2)  # the one frame that fired never arrives


@pytest.mark.parametrize("wait", [_wait_for_the_run, _wait_for_the_cancel, _wait_for_the_fired_frames])
def test_a_wall_clock_set_back_does_not_lengthen_a_sequencer_wait(monkeypatch, wait):
    """The waits are for an elapsed time. Measured on the wall clock, a clock set back during one lengthens it by
    the size of the correction: an hour here, under a controller that is not answering."""
    monkeypatch.setattr(control.core.multi_point_worker, "time", _WallClockSetBack())

    wait(_bare_worker())


class _AFrameLandsRightAfterTheGapWasRead(PendingCaptures):
    """A late frame is paired in the instant after the worker asked whether the burst had a gap."""

    @property
    def first_gap(self):
        gap = super().first_gap
        self.late_frame()
        return gap


def test_a_frame_that_lands_while_the_burst_is_judged_cannot_hide_a_gap():
    """Both waits expired with one frame of two missing. A later frame (not the next id: one was lost) that is
    paired between the worker reading the gap and dropping the batch would complete the count with the gap
    unseen, and the burst would be saved with a frame under the wrong plane. The batch is closed first."""
    w = _bare_worker()
    w._pending_captures = _AFrameLandsRightAfterTheGapWasRead()
    w.microcontroller.seq_status = SequencerStatus(SeqState.DONE, SeqError.NONE, 0, 2)
    w.microcontroller.seq_run.side_effect = lambda *_: w.camera.emit(100, "z0")
    w._pending_captures.late_frame = lambda: w.camera.emit(102, "the frame after a lost one")

    frames, _ = w._run_sequenced_burst(_captures(2), 1000, None)

    assert frames is None


def test_a_camera_that_does_not_restart_after_a_failed_burst_ends_the_run_with_the_piezo_at_the_stack_start():
    """A failed run leaves the piezo where the controller stopped it, while the cache (and the GUI) say the stack
    start. The camera restart that discards the burst can raise (the camera is gone). The controller's run is over
    by then, so the burst is given up as any failed one - the piezo is put back - and, with a camera that may still
    deliver a frame of it, not retried: the user is told and the run ends."""
    w = _fov_worker()
    w.camera.start_streaming.side_effect = RuntimeError("the camera is gone")
    w._run_sequenced_burst = lambda captures, stack_start, channel: MultiPointWorker._discard_failed_burst(
        w, "the sequence ended FAILED/WAIT_TIMEOUT"
    )
    moves_before = w.piezo._mc.set_piezo_um.call_count  # the fixture's own move to START_UM

    w._acquire_sequenced_stack("A1", "/tmp", 0, af_succeeded=True)

    assert [m.args[0] for m in w.piezo._mc.set_piezo_um.call_args_list[moves_before:]] == [START_UM]
    w._abort_due_to_error.assert_called_once()
    assert "the camera is gone" in _told(w) and "FAILED/WAIT_TIMEOUT" in _told(w)
    assert not w._burst_dispatcher.submit.called


@pytest.mark.parametrize("refused", ["stop_streaming", "start_streaming"])
def test_a_camera_whose_driver_answers_false_to_the_restart_ends_the_run_too(refused):
    """The Hamamatsu driver reports a stream it could not stop or start by answering False (its error is in the
    log) where the others raise."""
    w = _fov_worker()
    getattr(w.camera, refused).return_value = False
    w._run_sequenced_burst = lambda captures, stack_start, channel: MultiPointWorker._discard_failed_burst(
        w, "the sequence ended FAILED/WAIT_TIMEOUT"
    )

    w._acquire_sequenced_stack("A1", "/tmp", 0, af_succeeded=True)

    w._abort_due_to_error.assert_called_once()
    assert refused in _told(w) and "FAILED/WAIT_TIMEOUT" in _told(w)
    assert not w._burst_dispatcher.submit.called
