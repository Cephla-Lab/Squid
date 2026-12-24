"""Handing validated bursts to the save jobs, when the save jobs are slow and when they have stopped.

The save jobs' backpressure paces the hand-over. A frame they made no room for within the backpressure timeout is
handed over anyway, as in the software path. When for the frame timeout + 60 s they have neither made room nor
once kept up with a frame (finished as many jobs as it gave them), the save has stopped or falls further behind with
every frame: the hand-over ends there, the user is told what was not handed over, and the run ends as an error. The
wait for validated bursts at the end of a time point and of the run has no limit of its own.
"""

import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import control.core.multi_point_worker
from control.core.burst_dispatcher import BurstDispatcher
from control.core.multi_point_worker import MultiPointWorker
from tests.control.test_MultiPointWorker_sequenced_waits_and_counts import _told

STALLED_AFTER_S = 70.0
BACKPRESSURE_TIMEOUT_S = 30.0  # one refused wait for room: three of them in a row pass the stall time


class _Clock:
    """The worker module's clock. No test waits in real time: a wait for room moves it on by the backpressure
    timeout, so which wait passes the stall time does not depend on how the threads are scheduled."""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def __getattr__(self, name):
        return getattr(time, name)


@pytest.fixture
def saving_worker(monkeypatch):
    made = []
    clock = _Clock()
    monkeypatch.setattr(control.core.multi_point_worker, "time", clock)

    def make(*, room, jobs_per_frame=1, jobs_finished_per_wait=0, jobs_finished_per_hand_over=0) -> MultiPointWorker:
        """A worker whose save jobs are at their limit. `room` says, for each wait, whether they made room; the
        rest, how many jobs a frame gives them and how many they finish in a wait and while a frame is handed over."""
        w = MultiPointWorker.__new__(MultiPointWorker)
        w._log = MagicMock()
        w.callbacks = MagicMock()
        w.total_scans = 10
        w.time_point = 0
        w._slack_notifier = None
        w._abort_due_to_error = MagicMock()
        w._frame_wait_timeout_s = lambda: STALLED_AFTER_S - 60  # the save has stopped after this + 60 s without room
        w.saved = []  # (fov, z)
        w.pending_jobs = 10

        def dispatch_frame(camera_frame, info):
            w.saved.append((info.fov, info.z_index))
            w.pending_jobs += jobs_per_frame - jobs_finished_per_hand_over

        w._dispatch_frame = dispatch_frame
        answers = iter(room)

        def wait_for_capacity():
            clock.now += BACKPRESSURE_TIMEOUT_S
            w.pending_jobs -= jobs_finished_per_wait
            return next(answers)

        w._backpressure = MagicMock()
        w._backpressure.should_throttle.return_value = True
        w._backpressure.wait_for_capacity.side_effect = wait_for_capacity
        w._backpressure.get_pending_jobs.side_effect = lambda: w.pending_jobs
        w._burst_dispatcher = BurstDispatcher(w._dispatch_burst, on_error=lambda e: w._abort_due_to_error())
        w._burst_dispatcher.start()
        made.append(w)
        return w

    yield make
    for w in made:
        w._burst_dispatcher.stop()


def _burst(fov: int, n_frames: int):
    frames = [(MagicMock(), SimpleNamespace(region_id="A1", fov=fov, z_index=z)) for z in range(n_frames)]
    return frames, fov * n_frames


def test_a_slow_save_is_waited_for_until_every_frame_was_handed_over(saving_worker):
    w = saving_worker(room=[True] * 8)  # room every time, after a wait: 8 waits are 3 x the stall time in all
    w._burst_dispatcher.submit(_burst(3, 4))
    w._burst_dispatcher.submit(_burst(4, 4))

    w._drain_validated_bursts()

    assert w.saved == [(fov, z) for fov in (3, 4) for z in range(4)]
    w._abort_due_to_error.assert_not_called()


def test_a_frame_the_save_jobs_made_no_room_for_in_time_is_handed_over_anyway(saving_worker):
    w = saving_worker(room=[False, True, False, True])  # never without room for the stall time
    w._burst_dispatcher.submit(_burst(3, 4))

    w._drain_validated_bursts()

    assert w.saved == [(3, z) for z in range(4)]
    w._abort_due_to_error.assert_not_called()


def test_a_save_that_stopped_ends_the_hand_over_and_the_user_is_told_what_was_not_handed_over(saving_worker):
    w = saving_worker(room=[False] * 10)
    w._burst_dispatcher.submit(_burst(3, 5))
    w._burst_dispatcher.submit(_burst(4, 5))

    w._drain_validated_bursts()

    assert w._backpressure.wait_for_capacity.call_count == 3  # it ends at the third wait without room, not after ten
    assert w.saved == [(3, 0), (3, 1)]  # handed over before the stall time had passed; nothing after it
    assert "region A1 FOV 3" in _told(w) and "2 of 5 frames" in _told(w)
    assert w._abort_due_to_error.called  # the run ends, as an error


def test_a_save_that_stopped_is_noticed_over_bursts_of_one_frame(saving_worker):
    """The time without room runs on from one burst to the next. Counted per burst, a burst of one or two frames
    would end before the stall time had passed, and the next would start it over."""
    w = saving_worker(room=[False] * 10)
    for fov in range(3, 8):
        w._burst_dispatcher.submit(_burst(fov, 1))

    w._drain_validated_bursts()

    assert w.saved == [(3, 0), (4, 0)]
    assert "region A1 FOV 5" in _told(w) and "0 of 1 frames" in _told(w)
    assert w._abort_due_to_error.called


def test_a_save_that_still_finishes_jobs_is_waited_for_also_when_it_makes_no_room(saving_worker):
    """Every frame handed over without room adds to the save jobs' backlog, so a save slower than the hand-over
    never makes room again while it still finishes jobs. It has not stopped: nothing validated is given up."""
    w = saving_worker(room=[False] * 8, jobs_finished_per_wait=1)
    w._burst_dispatcher.submit(_burst(3, 4))
    w._burst_dispatcher.submit(_burst(4, 4))

    w._drain_validated_bursts()

    assert w.saved == [(fov, z) for fov in (3, 4) for z in range(4)]
    w._abort_due_to_error.assert_not_called()


def test_a_job_finished_while_a_frame_was_handed_over_counts_too(saving_worker):
    """Not only what the save jobs finish during the wait for room: the backlog is compared over the hand-over as
    well, so a job that ends just then is not missed."""
    w = saving_worker(room=[False] * 8, jobs_finished_per_hand_over=1)
    w._burst_dispatcher.submit(_burst(3, 4))
    w._burst_dispatcher.submit(_burst(4, 4))

    w._drain_validated_bursts()

    assert w.saved == [(fov, z) for fov in (3, 4) for z in range(4)]
    w._abort_due_to_error.assert_not_called()


def test_a_save_that_stopped_is_not_hidden_by_other_jobs_that_still_finish(saving_worker):
    """Every job runner counts into the one backlog. With two jobs per frame and only one kind still finishing,
    the backlog grows with every frame: the save has not kept up, whatever else finished."""
    w = saving_worker(room=[False] * 10, jobs_per_frame=2, jobs_finished_per_wait=1)
    w._burst_dispatcher.submit(_burst(3, 5))

    w._drain_validated_bursts()

    assert w.saved == [(3, 0), (3, 1)]
    assert w._abort_due_to_error.called


def test_a_run_that_was_not_hardware_sequenced_has_nothing_to_wait_for():
    w = MultiPointWorker.__new__(MultiPointWorker)
    w._burst_dispatcher = None

    w._drain_validated_bursts()
