"""Focus trace: the laser AF reading through each fluidics step, several times a second
(`imaging.focus_trace_hz: 5` in the protocol header).

The focus log (focus_log.py) has one row per sequence boundary; it says which sequence moved the coverslip, not
how. With the trace on, the runner also takes one laser AF displacement reading every 1/hz seconds for as long
as a fluidics step runs - draws, valve moves, incubations, a pause - and appends each to focus_trace.csv in
the run folder. Nothing is read during imaging.

Measurement only: z, the stage and the valves are not moved. The readings are taken on the runner thread, from
its poll loop, like the focus log's: the rate is what the readings allow (a reading turns the AF laser on,
takes the laser AF's frames and turns it off), so `hz` is an upper limit and the rows carry their own times;
a slot missed while something else had the thread is skipped, not made up. A reading that fails is a row with
ok = false; it never changes the run. The focus-camera live view is paused once for the step, not per reading.
Qt-free."""

import csv
import math
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

import squid.logging

FLUSH_S = 1.0  # rows reach the disk at least this often

COLUMNS = (
    "time",  # local, to the millisecond
    "elapsed_s",  # since the run started
    "step",
    "round",
    "attempt",
    "sequence",  # the sequence in progress: 1-based position in the step's plan / its length
    "x_mm",  # where the stage was when the step started (it does not move during fluidics)
    "y_mm",
    "z_um",
    "piezo_um",
    "displacement_um",  # one reading; blank: no spot, or no reading
    "ok",
)


def _fmt(value, digits: int) -> str:
    return "" if value is None else f"{value:.{digits}f}"


class FocusTrace:
    """focus_trace.csv for one run. Everything runs on the runner thread. Never raises."""

    def __init__(
        self,
        path,
        imaging,
        hz: float,
        started_at: float,
        should_stop: Callable[[], bool] = lambda: False,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        self._log = squid.logging.get_logger(__name__)
        self.path = Path(path)
        self._imaging = imaging
        self._interval = 1.0 / float(hz)
        self._started_at = started_at
        self._should_stop = should_stop
        self._clock = clock
        self._monotonic = monotonic
        self._file = None
        self._writer = None
        self._context: Optional[dict] = None  # None: no step in progress
        self._release_live: Optional[Callable[[], None]] = None
        self._available = True  # laser AF usable; found out at the first reading of a step
        self._next_due = 0.0
        self._last_flush = 0.0
        self._begun_at = 0.0
        self._rows = self._found = 0
        self._write_failed = False

    # ---- a fluidics step ----

    def begin(self, context: dict) -> None:
        """A fluidics step is about to start: `context` has step, round, attempt."""
        try:
            position = self._imaging.stage_position() or {}
        except Exception as e:
            self._log.warning(f"Focus trace: could not read the stage position: {e}")
            position = {}
        self._context = {
            **{k: v for k, v in context.items() if k in COLUMNS},
            "sequence": "",
            "x_mm": _fmt(position.get("x_mm"), 4),
            "y_mm": _fmt(position.get("y_mm"), 4),
            "z_um": _fmt(position.get("z_um"), 2),
            "piezo_um": _fmt(position.get("piezo_um"), 2),
        }
        self._available = True
        self._rows = self._found = 0
        self._begun_at = self._next_due = self._monotonic()
        try:
            self._release_live = self._imaging.hold_focus_live()
        except Exception as e:
            self._log.warning(f"Focus trace: could not pause the focus-camera live view for the step: {e}")
            self._release_live = None

    def set_sequence(self, label: str) -> None:
        if self._context is not None:
            self._context["sequence"] = label

    def due_in(self) -> float:
        """Seconds until the next reading is due (0: now); a long time when nothing is to be read."""
        if self._context is None or not self._available:
            return 3600.0
        return max(0.0, self._next_due - self._monotonic())

    def sample(self) -> None:
        """One reading if one is due. Call from the poll loop."""
        if self._context is None or not self._available or self._should_stop():
            return
        now = self._monotonic()
        if now < self._next_due:
            return
        # the next slot on the same grid; slots that passed meanwhile are skipped
        self._next_due += self._interval * (math.floor((now - self._next_due) / self._interval) + 1)
        t = self._clock()
        try:
            value = self._imaging.measure_focus_um(should_stop=self._should_stop)
        except Exception as e:
            self._log.warning(f"Focus trace: reading failed: {e}")
            value = float("nan")
        if value is None:  # laser AF not initialized, no reference, or an acquisition is running
            self._available = False
            self._log.warning("Focus trace: laser AF not available, no readings during this fluidics step")
            return
        found = not math.isnan(value)
        row = {
            **self._context,
            "time": datetime.fromtimestamp(t).isoformat(timespec="milliseconds"),
            "elapsed_s": f"{t - self._started_at:.3f}",
            "displacement_um": _fmt(float(value), 3) if found else "",
            "ok": "true" if found else "false",
        }
        self._rows += 1
        self._found += int(found)
        self._write(row)

    def end(self) -> None:
        """The step has ended (finished, failed or aborted): let the live view go, and say what was traced."""
        if self._context is None:
            return
        context, self._context = self._context, None
        release, self._release_live = self._release_live, None
        if release is not None:
            try:
                release()
            except Exception as e:
                self._log.warning(f"Focus trace: could not restore the focus-camera live view: {e}")
        self._flush(force=True)
        seconds = self._monotonic() - self._begun_at
        rate = self._rows / seconds if seconds > 0 else 0.0
        self._log.info(
            f"Focus trace: step {context.get('step')} ({context.get('round') or ''}): {self._rows} readings in "
            f"{seconds:.0f} s ({rate:.1f}/s, asked {1.0 / self._interval:g}/s), spot found in {self._found}"
        )

    def close(self) -> None:
        self.end()
        file, self._file, self._writer = self._file, None, None
        if file is not None:
            try:
                file.close()
            except Exception:
                pass

    # ---- the file ----

    def _write(self, row: dict) -> None:
        try:
            if self._file is None:
                new = not self.path.exists()
                self._file = open(self.path, "a", newline="", encoding="utf-8")
                self._writer = csv.DictWriter(self._file, fieldnames=COLUMNS)
                if new:
                    self._writer.writeheader()
            self._writer.writerow({column: row.get(column, "") for column in COLUMNS})
            self._flush()
        except Exception as e:
            if not self._write_failed:  # once: at several rows a second the log would fill
                self._write_failed = True
                self._log.warning(f"Focus trace: could not write {self.path}: {e}")

    def _flush(self, force: bool = False) -> None:
        if self._file is None:
            return
        now = self._monotonic()
        if force or now - self._last_flush >= FLUSH_S:
            self._last_flush = now
            try:
                self._file.flush()
            except Exception:
                pass
