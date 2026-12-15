"""Three small rules of the hardware-sequenced worker, from the review of the worker PR (#656):

- a FOV whose burst was given up is not counted as finished;
- the sequencer's waits are for an elapsed time, whatever happens to the wall clock meanwhile;
- a burst's batch is closed before it is asked whether it had a gap.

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
from tests.control.test_MultiPointWorker_sequenced_z_first import A, B, _worker


def _fov_worker(**kwargs):
    """The Z FIRST fixture's worker on acquire_at_position's way in. An intervention aborts the run as it does in
    the acquisition: through the worker's own abort, which the abort flag then reports."""
    w = _worker([A, B], "CHANNEL FIRST", **kwargs)
    del w._ask_user_to_intervene  # the worker's own: it ends in _abort_due_to_error()
    aborted = []
    w._abort_due_to_error = lambda: aborted.append("error")
    w.abort_requested_fn = lambda: bool(aborted)
    w._slack_notifier = None
    w.use_piezo = True
    w.z_stacking_config = "FROM BOTTOM"
    w._timepoint_fov_count = 0
    w.perform_autofocus = MagicMock(return_value=True)
    w.prepare_z_stack = MagicMock()
    w.move_z_back_after_stack = MagicMock()
    return w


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

    def run(captures, stack_start, channel):
        raise ControllerDidNotStop("the controller did not report it over")

    w._run_sequenced_burst = run

    w.acquire_at_position("A1", "/tmp", 0)

    assert w._timepoint_fov_count == 0


class _WallClockSetBack:
    """The time module as the worker sees it, with a wall clock that is set back an hour at every reading (a
    clock correction while a wait runs). Its sleep() is real, and it stops a wait that never ends."""

    def __init__(self):
        self._wall = time.time()
        self._sleeps = 0

    def time(self):
        self._wall -= 3600
        return self._wall

    def sleep(self, seconds):
        self._sleeps += 1
        assert self._sleeps < 400, "the wait did not end"
        time.sleep(0.001)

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
    clock = _WallClockSetBack()
    monkeypatch.setattr(control.core.multi_point_worker, "time", clock)
    w = _bare_worker()
    w._sleep = clock.sleep

    wait(w)


class _AFrameLandsRightAfterTheGapWasRead(PendingCaptures):
    """A late frame is paired in the instant after the worker asked whether the burst had a gap."""

    late_frame = None

    @property
    def first_gap(self):
        gap = super().first_gap
        if self.late_frame is not None:
            late_frame, self.late_frame = self.late_frame, None
            late_frame()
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

    frames, reason = w._run_sequenced_burst(_captures(2), 1000, None)

    assert frames is None
