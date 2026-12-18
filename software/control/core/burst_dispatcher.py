"""Hands validated bursts to the save pipeline on its own thread.

A hardware-sequenced burst reaches the save jobs only after it has been validated (count, order,
controller status). Doing that hand-over on the worker thread serialises it with everything the
worker owns - the stage move, autofocus, the next burst - and the hand-over is mostly WAITING: the
pending-jobs cap is smaller than a burst, so after the first few frames the caller blocks until the
save subprocess has worked the queue down (bench 2026-09-20: 0.36 s of a 1.47 s FOV).

In software-sequenced acquisitions that wait never lands on the worker: frames are dispatched from
the camera callback thread while the worker moves on. This gives a sequenced acquisition the same
shape without giving up validate-before-save - a burst is submitted only once it is valid.

Guarantees:
- ORDER: one thread, one FIFO. Bursts are dispatched in the order they were submitted, so the save
  jobs see frames in the same order as today, across FOVs and time points.
- MEMORY: at most one burst waits behind the one in flight. submit() blocks beyond that, which is how
  a disk that cannot keep up slows the acquisition down instead of filling memory.
- NO DEADLOCK: if dispatch raises, on_error is called once (the acquisition aborts) and later bursts
  are consumed and discarded, so a worker that is still handing over can never block forever.
- A BOUNDED END: a hand-over that is slow is waited for, however long it takes; one that has stopped
  (progressed() not called for a set time) is given up by drain_or_give_up(), and stop() then does not
  wait for a dispatch call that never returns.
"""

import queue
import threading
import time
from typing import Any, Callable, List, Optional, Tuple

import squid.logging

_STOP = object()

#: How long stop() waits for the thread after the hand-over was given up: the dispatch call in flight may never return.
STOP_AFTER_GIVE_UP_S = 5.0


class BurstDispatcher:
    def __init__(self, dispatch: Callable[[Any], None], on_error: Callable[[Exception], None]):
        self._dispatch = dispatch
        self._on_error = on_error
        self._log = squid.logging.get_logger(self.__class__.__name__)
        self._queue: "queue.Queue[Any]" = queue.Queue(maxsize=1)
        self._lock = threading.Condition()
        self._pending: List[Any] = []  # submitted and not yet dispatched (or discarded), oldest first
        self._dispatching = False  # the oldest pending burst is inside the dispatch call
        self._progress = 0  # progressed() calls for the burst inside the dispatch call
        self._progress_at = time.monotonic()  # the hand-over last moved: a burst started, or progressed()
        self._failed = False
        self._given_up = False
        self._stopping = False
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="burst-dispatcher", daemon=True)
        self._thread.start()

    def is_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def submit(self, burst: Any) -> None:
        """Queue a VALIDATED burst. Returns at once unless a burst is already waiting. For one submitting
        thread (the worker): the bursts are told apart by the order they were submitted in."""
        with self._lock:
            if not self._pending:
                self._progress_at = time.monotonic()  # the time with nothing to hand over is not a stall
            self._pending.append(burst)
        self._queue.put(burst)

    def progressed(self) -> None:
        """For the dispatch function: it has handed part of its burst over (one frame, say). A hand-over is
        stalled when this has not been called, and no burst has started, for drain_or_give_up()'s time."""
        with self._lock:
            self._progress += 1
            self._progress_at = time.monotonic()

    @property
    def given_up(self) -> bool:
        """True once drain_or_give_up() gave the hand-over up: nothing more is dispatched. The dispatch
        function checks it between the parts of a burst, since a dispatch call in flight is not interrupted."""
        return self._given_up

    def drain(self, timeout_s: Optional[float] = None) -> bool:
        """Wait until everything submitted so far has been dispatched. False on timeout."""
        with self._lock:
            return self._lock.wait_for(lambda: not self._pending, timeout=timeout_s)

    def drain_or_give_up(self, stalled_after_s: float) -> List[Tuple[Any, int]]:
        """Wait until everything submitted so far has been dispatched - as long as that takes while the
        hand-over moves. When it has not moved for stalled_after_s it is given up: nothing more is dispatched,
        and what was not (completely) dispatched is returned, oldest first, each burst with the number of
        progressed() calls its dispatch got to. Empty when everything was dispatched.
        """
        with self._lock:
            while self._pending:
                stalled_for_s = time.monotonic() - self._progress_at
                if stalled_for_s >= stalled_after_s:
                    self._given_up = True
                    return [
                        (burst, self._progress if index == 0 and self._dispatching else 0)
                        for index, burst in enumerate(self._pending)
                    ]
                self._lock.wait(timeout=stalled_after_s - stalled_for_s)
            return []

    def stop(self) -> None:
        """Dispatch what was submitted, then end the thread. After the hand-over was given up there is
        nothing left to dispatch, and the dispatch call in flight is waited for STOP_AFTER_GIVE_UP_S only."""
        if self._thread is None:
            return
        if not self._given_up:
            self._queue.put(_STOP)
            self._thread.join()
        else:
            self._stopping = True  # the thread ends at its next look, with or without the marker below
            try:
                self._queue.put_nowait(_STOP)
            except queue.Full:  # a burst waits behind a dispatch call that has not returned
                pass
            self._thread.join(STOP_AFTER_GIVE_UP_S)
            if self._thread.is_alive():
                self._log.error(
                    "The hand-over of a validated burst has still not returned after it was given up; its thread "
                    "is left behind and ends when the call returns."
                )
        self._thread = None

    def _run(self) -> None:
        while True:
            burst = self._queue.get()
            if burst is _STOP:
                return
            try:
                with self._lock:
                    discard = self._failed or self._given_up
                    self._dispatching = not discard
                    self._progress = 0
                    self._progress_at = time.monotonic()
                if self._failed:
                    self._log.error("A validated burst was discarded: the save pipeline failed earlier.")
                elif discard:
                    self._log.error("A validated burst was discarded: its hand-over to the save pipeline was given up.")
                else:
                    self._dispatch(burst)
            except Exception as e:  # the thread must survive: a dead consumer would block submit() forever
                self._failed = True
                self._log.exception("Dispatching a validated burst failed; aborting the acquisition.")
                self._on_error(e)
            finally:
                with self._lock:
                    self._dispatching = False
                    self._pending.pop(0)
                    self._lock.notify_all()
            if self._stopping:
                return
