"""Handing validated bursts to the save jobs, when the save jobs are slow and when they have stopped.

The save jobs' backpressure paces the hand-over. A frame they made no room for within the backpressure timeout is
handed over anyway, as in the software path. When they have made no room for the frame timeout + 60 s the save has
stopped: the hand-over ends there, the user is told what was not handed over, and the run ends as an error. The wait
for validated bursts at the end of a time point and of the run has no limit of its own.
"""

import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from control.core.burst_dispatcher import BurstDispatcher
from control.core.multi_point_worker import MultiPointWorker
from tests.control.test_MultiPointWorker_sequenced_waits_and_counts import _told

STALLED_AFTER_S = 0.12
BACKPRESSURE_TIMEOUT_S = 0.05  # one refused wait for room: three of them in a row pass the stall time


@pytest.fixture
def saving_worker():
    made = []

    def make(*, room) -> MultiPointWorker:
        """A worker whose save jobs are at their limit; `room` says, for each wait, whether they made room."""
        w = MultiPointWorker.__new__(MultiPointWorker)
        w._log = MagicMock()
        w.callbacks = MagicMock()
        w.total_scans = 10
        w.time_point = 0
        w._slack_notifier = None
        w._abort_due_to_error = MagicMock()
        w._frame_wait_timeout_s = lambda: STALLED_AFTER_S - 60  # the save has stopped after this + 60 s without room
        w.saved = []  # (fov, z)
        w._dispatch_frame = lambda camera_frame, info: w.saved.append((info.fov, info.z_index))
        answers = iter(room)

        def wait_for_capacity():
            time.sleep(BACKPRESSURE_TIMEOUT_S)
            return next(answers)

        w._backpressure = MagicMock()
        w._backpressure.should_throttle.return_value = True
        w._backpressure.wait_for_capacity.side_effect = wait_for_capacity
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

    began = time.monotonic()
    w._drain_validated_bursts()

    assert time.monotonic() - began < 1.0  # it ends at the third wait without room, not after ten
    assert w.saved == [(3, 0), (3, 1)]  # handed over before the stall time had passed; nothing after it
    assert "region A1 FOV 3" in _told(w) and "2 of 5 frames" in _told(w)
    assert w._abort_due_to_error.called  # the run ends, as an error


def test_a_run_that_was_not_hardware_sequenced_has_nothing_to_wait_for():
    w = MultiPointWorker.__new__(MultiPointWorker)
    w._burst_dispatcher = None

    w._drain_validated_bursts()
