"""Scripted engines for runner tests: deterministic, instant unless told to hold."""

import os
import threading
import time
from typing import List, Optional

from control.core.fluidics_protocol.ports import FluidicsOutcome, ImagingRequest, ImagingResult, ImagingStartError
from control.models.fluidics_run import TecState


class FakePlanEntry:
    def __init__(self, row: int):
        self.row = row
        self.duration_seconds = 1.0

    def __repr__(self):
        return f"FakePlanEntry({self.row})"


class FakeTicket:
    """Completes on the first wait() with the scripted outcome, unless `hold` is set: then it blocks until
    resume()/abort(), reporting at_rest() while paused (like a run parked at a gate)."""

    def __init__(
        self,
        outcome: FluidicsOutcome,
        hold: bool = False,
        run_id: str = "run-fake",
        position: Optional[int] = None,
        pause_ok: bool = True,
        explode: bool = False,
    ):
        self.explode = explode
        self.run_id = run_id
        self.position = position  # a held ticket reports the sequence it is parked in
        self._outcome = outcome
        self._hold = hold
        self._pause_ok = pause_ok
        self._paused = False
        self._aborted = False
        self._released = threading.Event()
        if not hold:
            self._released.set()

    def wait(self, timeout: float) -> Optional[FluidicsOutcome]:
        if self.explode:
            raise RuntimeError("device fell off the bus")
        if not self._released.wait(timeout):
            return None
        if self._aborted:
            return FluidicsOutcome("stopped", None, 0.1, self.position or 0, self.run_id, {})
        return self._outcome

    def release(self) -> None:
        self._released.set()

    def pause(self) -> bool:
        if not self._pause_ok:
            return False
        self._paused = True
        return True

    def resume(self) -> bool:
        self._paused = False
        self._released.set()
        return True

    def abort(self) -> bool:
        self._aborted = True
        self._released.set()
        return True

    def at_rest(self) -> bool:
        return self._paused


class FakeFluidicsPort:
    """`script` is consumed one entry per start(): ("finished",) | ("stopped", position) | ("failed", position, message)
    | ("hold",) - a ticket parked in its 2nd sequence that blocks until resumed/aborted/released, then finishes
    | ("nopause",) - like hold but refuses pause() | ("raise",) - start() raises (the library refused the run)
    | ("explode",) - the ticket's wait() raises (a device failure while polling)."""

    def __init__(self, script: Optional[List[tuple]] = None, tec: Optional[TecState] = None):
        self.script = list(script or [])
        self.starts: List[dict] = []
        self.tickets: List[Optional["FakeTicket"]] = []
        self.validated: List[List[dict]] = []
        self.make_safe_calls = 0
        self.restored: List[TecState] = []
        self._tec = tec
        # imaging.focus_log_flow: a flow sensor and a pump that are only listened to. `flow_script(self, position)`
        # runs on the engine's thread while sequence `position` is "running" (use draw_through_sensor()).
        self.has_flow_sensor = False
        self.flow_script = None
        self.flow_callbacks: List = []
        self.draw_callbacks: List = []
        self.moving = False
        self.flow_clock = 1000.0

    def subscribe_flow(self, callback):
        if not self.has_flow_sensor:
            return None
        self.flow_callbacks.append(callback)
        return lambda: self.flow_callbacks.remove(callback)

    def subscribe_draws(self, callback):
        self.draw_callbacks.append(callback)
        return lambda: self.draw_callbacks.remove(callback)

    def pump_moving(self):
        return self.moving

    def publish_flow(self, flow_ul_min, seconds, moving=False, dt=0.1):
        """The sensor reads `flow_ul_min` for `seconds` (its own clock: nothing sleeps)."""
        self.moving = moving
        for _ in range(round(seconds / dt)):
            self.flow_clock += dt
            for callback in list(self.flow_callbacks):
                callback(flow_ul_min, self.flow_clock)
        self.moving = False

    def draw_through_sensor(self, commanded_ul, rate_ul_min, reads=0.58, held_ul=0.0, rest_s=40.0):
        """A draw as a rig shows it: the pump reports it, moves for volume/rate while the sensor reads
        `reads` x the rate, then `held_ul` still comes in over 10 s and the line rests."""
        for callback in list(self.draw_callbacks):
            callback(commanded_ul)
        self.publish_flow(0.0, 0.2)
        self.publish_flow(reads * rate_ul_min, commanded_ul / rate_ul_min * 60.0, moving=True)
        self.publish_flow(held_ul * 6.0, 10.0)
        self.publish_flow(0.0, rest_s - 10.0)

    def validate(self, rows):
        self.validated.append(rows)

    def plan(self, rows):
        return tuple(FakePlanEntry(i) for i in range(len(rows)))

    def start(self, rows, plan=None, after_sequence=None):
        entry = self.script.pop(0) if self.script else ("finished",)
        plan = plan if plan is not None else self.plan(rows)
        self.starts.append({"rows": rows, "plan": plan, "outcome": entry, "after_sequence": after_sequence})
        run_id = f"run-{len(self.starts)}"
        if entry[0] == "raise":
            raise RuntimeError("the rig is busy: a run is in progress")
        self.tickets.append(None)
        if after_sequence is not None and entry[0] in ("finished", "stopped", "failed"):
            # Like the library: the hook runs on the engine's thread after each completed sequence, and the run
            # ends only after the last one returned.
            ticket = self._ticket(entry, plan, run_id, hold=True)
            completed = len(plan) if entry[0] == "finished" else entry[1]

            def engine():
                for position in range(completed):
                    if self.flow_script is not None:
                        self.flow_script(self, position)
                    after_sequence(position)
                ticket.release()

            threading.Thread(target=engine, name="fake-fluidics-engine", daemon=True).start()
            return ticket
        return self._ticket(entry, plan, run_id)

    def _ticket(self, entry, plan, run_id, hold=False):
        if entry[0] == "explode":
            ticket = FakeTicket(FluidicsOutcome("failed", "boom", 0.0, 0, run_id, {}), run_id=run_id, explode=True)
            self.tickets[-1] = ticket
            return ticket
        if entry[0] == "finished":
            return FakeTicket(
                FluidicsOutcome("finished", None, 1.0, None, run_id, {1: 500.0}), run_id=run_id, hold=hold
            )
        if entry[0] == "stopped":
            return FakeTicket(
                FluidicsOutcome("stopped", None, 0.5, entry[1], run_id, {1: 100.0}), run_id=run_id, hold=hold
            )
        if entry[0] == "failed":
            return FakeTicket(FluidicsOutcome("failed", entry[2], 0.5, entry[1], run_id, {}), run_id=run_id, hold=hold)
        if entry[0] in ("hold", "nopause"):
            ticket = FakeTicket(
                FluidicsOutcome("finished", None, 1.0, None, run_id, {}),
                hold=True,
                run_id=run_id,
                position=min(1, len(plan) - 1),
                pause_ok=entry[0] == "hold",
            )
            self.tickets[-1] = ticket
            return ticket
        raise AssertionError(f"unknown script entry {entry}")

    def make_safe(self):
        self.make_safe_calls += 1
        return []

    def tec_state(self):
        return self._tec

    def restore_tec(self, state):
        self.restored.append(state)


class FakeHandle:
    def __init__(self, result: ImagingResult, hold: bool = False):
        self._result = result
        self._released = threading.Event()
        self._aborted = False
        if not hold:
            self._released.set()

    def wait(self, timeout: float) -> Optional[ImagingResult]:
        if not self._released.wait(timeout):
            return None
        if self._aborted:
            return ImagingResult("user_abort", 3, self._result.folder)
        return self._result

    def abort(self) -> None:
        self._aborted = True
        self._released.set()

    def release(self) -> None:
        self._released.set()


class FakeImagingPort:
    """Creates the session folder like start_new_experiment(add_timestamp=False) would (FileExistsError ->
    ImagingStartError). `script`: one entry per start(): "completed" | "completed_with_errors" | "user_abort" |
    "error" | "raise" (start fails) | "hold" (blocks until release()/abort()). `focus`: the laser AF reading.
    `pause`: runs where the real port pauses the focus-camera live view, before `should_stop` is checked again."""

    def __init__(self, script: Optional[List[str]] = None, focus=None, position=None, pause=None):
        self.script = list(script or [])
        self.requests: List[ImagingRequest] = []
        self.handles: List[FakeHandle] = []
        self.focus = focus  # () -> um | nan; None: no laser AF
        self.focus_reads = 0
        self.focus_threads: List[str] = []
        self.position = position  # stage_position(); a callable raises/returns
        self.pause = pause

    def measure_focus_um(self, should_stop=None):
        if self.focus is None:
            return None
        if self.pause is not None:
            self.pause()
        if should_stop is not None and should_stop():
            return float("nan")
        self.focus_reads += 1
        self.focus_threads.append(threading.current_thread().name)
        return float(self.focus())

    def stage_position(self):
        return self.position() if callable(self.position) else self.position

    def hold_focus_live(self):
        self.live_holds = getattr(self, "live_holds", 0) + 1

        def release():
            self.live_releases = getattr(self, "live_releases", 0) + 1

        return release

    def start(self, request: ImagingRequest) -> FakeHandle:
        entry = self.script.pop(0) if self.script else "completed"
        if entry == "raise":
            self.requests.append(request)
            raise ImagingStartError("Laser AF reference not set")
        folder = os.path.join(request.run_dir, request.folder)
        if os.path.exists(folder):
            self.requests.append(request)
            raise ImagingStartError(f"folder exists: {folder}")
        os.makedirs(folder)
        hold = entry == "hold"
        handle = FakeHandle(ImagingResult("completed" if hold else entry, 7, request.folder), hold=hold)
        # Publish the handle before the request: a test that waits on requests then drives
        # handles[0] must never see the request recorded ahead of its handle.
        self.handles.append(handle)
        self.requests.append(request)
        return handle


def wait_until(predicate, timeout=5.0, step=0.01) -> bool:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            return False
        time.sleep(step)
    return True
