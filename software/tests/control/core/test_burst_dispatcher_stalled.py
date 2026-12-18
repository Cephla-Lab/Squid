"""BurstDispatcher: a hand-over that has stopped is given up, one that is only slow is not.

Validated bursts are waited for at the end of a time point and of the run. That wait has no limit while frames
keep reaching the save jobs, and ends - with what was not handed over - when none has for a set time.
"""

import threading
import time

import pytest

import control.core.burst_dispatcher
from control.core.burst_dispatcher import BurstDispatcher

STALLED_AFTER_S = 0.2


class SteppedHandOver:
    """Dispatches a burst of n frames one frame at a time, reporting each; `stuck_at` (burst, frame) never returns
    until the test releases it."""

    def __init__(self, frame_s=0.0, stuck_at=None):
        self.dispatcher = None
        self.frame_s = frame_s
        self.stuck_at = stuck_at
        self.release = threading.Event()
        self.handed_over = []  # (burst name, frame)

    def dispatch(self, burst):
        name, frames = burst
        for frame in range(frames):
            if self.dispatcher.given_up:
                return
            if (name, frame) == self.stuck_at:
                assert self.release.wait(10), "the test never released the stuck hand-over"
                if self.dispatcher.given_up:
                    return
            time.sleep(self.frame_s)
            self.handed_over.append((name, frame))
            self.dispatcher.progressed()


@pytest.fixture
def started():
    made = []

    def start(hand_over: SteppedHandOver) -> BurstDispatcher:
        dispatcher = BurstDispatcher(hand_over.dispatch, on_error=lambda e: None)
        hand_over.dispatcher = dispatcher
        dispatcher.start()
        made.append((hand_over, dispatcher))
        return dispatcher

    yield start
    for hand_over, dispatcher in made:
        hand_over.release.set()
        dispatcher.stop()


def test_a_slow_hand_over_that_keeps_taking_frames_is_waited_for(started):
    hand_over = SteppedHandOver(frame_s=STALLED_AFTER_S / 4)  # two bursts: 4 x the stall time in all
    dispatcher = started(hand_over)
    dispatcher.submit(("fov0", 8))
    dispatcher.submit(("fov1", 8))

    assert dispatcher.drain_or_give_up(STALLED_AFTER_S) == []

    assert len(hand_over.handed_over) == 16 and not dispatcher.given_up


def test_a_hand_over_that_stopped_is_given_up_with_what_was_not_dispatched(started):
    hand_over = SteppedHandOver(stuck_at=("fov0", 2))
    dispatcher = started(hand_over)
    dispatcher.submit(("fov0", 5))
    dispatcher.submit(("fov1", 5))

    began = time.monotonic()
    not_dispatched = dispatcher.drain_or_give_up(STALLED_AFTER_S)

    assert STALLED_AFTER_S <= time.monotonic() - began < STALLED_AFTER_S + 1.0
    assert not_dispatched == [(("fov0", 5), 2), (("fov1", 5), 0)]  # each burst, and how far its hand-over got
    assert dispatcher.given_up


def test_time_with_nothing_to_hand_over_is_not_a_stall(started):
    hand_over = SteppedHandOver(frame_s=STALLED_AFTER_S / 4)
    dispatcher = started(hand_over)
    time.sleep(1.5 * STALLED_AFTER_S)  # the worker was busy elsewhere (a stage move, autofocus)
    dispatcher.submit(("fov0", 2))

    assert dispatcher.drain_or_give_up(STALLED_AFTER_S) == []


def test_after_giving_up_nothing_more_is_dispatched(started):
    hand_over = SteppedHandOver(stuck_at=("fov0", 1))
    dispatcher = started(hand_over)
    dispatcher.submit(("fov0", 3))
    dispatcher.submit(("fov1", 3))
    dispatcher.drain_or_give_up(STALLED_AFTER_S)

    hand_over.release.set()  # the stuck call returns after all
    dispatcher.submit(("fov2", 3))  # and a submit after the give-up does not block
    assert dispatcher.drain(2)

    assert hand_over.handed_over == [("fov0", 0)]


def test_stop_after_giving_up_does_not_wait_for_a_hand_over_that_never_returns(started, monkeypatch):
    monkeypatch.setattr(control.core.burst_dispatcher, "STOP_AFTER_GIVE_UP_S", 0.1)
    hand_over = SteppedHandOver(stuck_at=("fov0", 0))
    dispatcher = started(hand_over)
    dispatcher.submit(("fov0", 3))
    dispatcher.submit(("fov1", 3))  # waits in the queue behind the stuck one: the stop marker has no room
    dispatcher.drain_or_give_up(STALLED_AFTER_S)

    began = time.monotonic()
    dispatcher.stop()

    assert time.monotonic() - began < 1.0
