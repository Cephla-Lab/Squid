"""The worker's wait for validated bursts, at the end of a time point and of the run.

Frames that keep reaching the save jobs are waited for, however slowly. A hand-over that has stopped is given up
after the frame timeout + 60 s without a frame: nothing more of it is handed over, the user is told which bursts
were not saved, and the run ends as an error.
"""

import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from control.core.burst_dispatcher import BurstDispatcher
from control.core.multi_point_worker import MultiPointWorker

STALLED_AFTER_S = 0.2


@pytest.fixture
def saving_worker():
    made = []

    def make(*, stuck_at=None, frame_s=0.0) -> MultiPointWorker:
        """A worker whose save pipeline takes frame_s per frame and never takes the frame `stuck_at` (fov, z)
        until the test releases it."""
        w = MultiPointWorker.__new__(MultiPointWorker)
        w._log = MagicMock()
        w.callbacks = MagicMock()
        w.total_scans = 10
        w.time_point = 0
        w._slack_notifier = None
        w._abort_due_to_error = MagicMock()
        w._backpressure = MagicMock()
        w._backpressure.should_throttle.return_value = False
        w._frame_wait_timeout_s = lambda: STALLED_AFTER_S - 60  # the hand-over is stalled after this + 60 s
        w.saved = []  # (fov, z)
        w.release = threading.Event()

        def dispatch_frame(camera_frame, info):
            if (info.fov, info.z_index) == stuck_at:
                assert w.release.wait(10), "the test never released the stuck frame"
            time.sleep(frame_s)
            w.saved.append((info.fov, info.z_index))

        w._dispatch_frame = dispatch_frame
        w._burst_dispatcher = BurstDispatcher(w._dispatch_burst, on_error=lambda e: None)
        w._burst_dispatcher.start()
        made.append(w)
        return w

    yield make
    for w in made:
        w.release.set()
        w._burst_dispatcher.stop()


def _burst(fov: int, n_frames: int):
    frames = [(MagicMock(), SimpleNamespace(region_id="A1", fov=fov, z_index=z)) for z in range(n_frames)]
    return frames, fov * n_frames


def _told(w) -> str:
    return w.callbacks.signal_user_intervention_needed.call_args.args[0]


def test_a_slow_save_is_waited_for_until_every_frame_was_handed_over(saving_worker):
    w = saving_worker(frame_s=STALLED_AFTER_S / 4)  # two bursts: 2 x the stall time in all
    w._burst_dispatcher.submit(_burst(3, 4))
    w._burst_dispatcher.submit(_burst(4, 4))

    w._drain_validated_bursts()

    assert w.saved == [(fov, z) for fov in (3, 4) for z in range(4)]
    w._abort_due_to_error.assert_not_called()


def test_a_save_that_stopped_ends_the_wait_and_the_user_is_told_what_was_not_saved(saving_worker):
    w = saving_worker(stuck_at=(3, 2))
    w._burst_dispatcher.submit(_burst(3, 5))
    w._burst_dispatcher.submit(_burst(4, 5))

    began = time.monotonic()
    w._drain_validated_bursts()

    assert time.monotonic() - began < STALLED_AFTER_S + 1.0
    w._abort_due_to_error.assert_called_once()  # the run ends, as an error
    assert "region A1 FOV 3: 2 of 5 frames" in _told(w) and "region A1 FOV 4: 0 of 5 frames" in _told(w)


def test_the_rest_of_a_burst_whose_hand_over_was_given_up_is_not_handed_over(saving_worker):
    w = saving_worker(stuck_at=(3, 2))
    w._burst_dispatcher.submit(_burst(3, 5))
    w._burst_dispatcher.submit(_burst(4, 5))
    w._drain_validated_bursts()

    w.release.set()  # the stuck frame is taken after all
    assert w._burst_dispatcher.drain(2)

    assert w.saved == [(3, 0), (3, 1), (3, 2)]  # the call in flight ends; nothing after it starts


def test_the_wait_is_not_repeated_once_the_hand_over_was_given_up(saving_worker):
    """The end of the run waits for outstanding frames twice (once more in its finally)."""
    w = saving_worker(stuck_at=(3, 0))
    w._burst_dispatcher.submit(_burst(3, 5))
    w._drain_validated_bursts()

    began = time.monotonic()
    w._drain_validated_bursts()

    assert time.monotonic() - began < STALLED_AFTER_S / 2
    w._abort_due_to_error.assert_called_once()


def test_a_run_that_was_not_hardware_sequenced_has_nothing_to_wait_for():
    w = MultiPointWorker.__new__(MultiPointWorker)
    w._burst_dispatcher = None

    w._drain_validated_bursts()
