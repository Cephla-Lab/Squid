"""FocusTrace on a fake clock: the reading grid, skipped slots, and the file."""

import csv

import pytest

from control.core.fluidics_protocol.focus_trace import COLUMNS, FocusTrace
from tests.control.core.fluidics_protocol.fakes import FakeImagingPort


class Clock:
    def __init__(self):
        self.t = 0.0

    def monotonic(self):
        return self.t

    def wall(self):
        return 1_800_000_000.0 + self.t


def _trace(tmp_path, imaging, hz=5.0, should_stop=lambda: False):
    clock = Clock()
    trace = FocusTrace(
        tmp_path / "focus_trace.csv",
        imaging,
        hz,
        started_at=clock.wall(),
        should_stop=should_stop,
        clock=clock.wall,
        monotonic=clock.monotonic,
    )
    return trace, clock


def _rows(tmp_path):
    with open(tmp_path / "focus_trace.csv", newline="") as f:
        return list(csv.DictReader(f))


def _poll(trace, clock, seconds, step=0.01):
    for _ in range(round(seconds / step)):
        trace.sample()
        clock.t = round(clock.t + step, 6)


def test_five_readings_a_second_on_a_fixed_grid(tmp_path):
    imaging = FakeImagingPort(focus=lambda: 1.25, position={"x_mm": 1.0, "y_mm": 2.0, "z_um": 3000.0})
    trace, clock = _trace(tmp_path, imaging)
    trace.begin({"step": 4, "round": "R02", "attempt": 1})
    trace.set_sequence("1/3")
    _poll(trace, clock, 2.0)
    trace.close()
    rows = _rows(tmp_path)
    assert list(rows[0]) == list(COLUMNS)
    # within one 10 ms poll of the 0.2 s grid, and no drift: the 10th reading is at 1.8 s
    assert [float(r["elapsed_s"]) for r in rows] == pytest.approx([0.2 * i for i in range(10)], abs=0.011)
    assert all((r["step"], r["round"], r["attempt"], r["sequence"]) == ("4", "R02", "1", "1/3") for r in rows)
    assert all(r["displacement_um"] == "1.250" and r["ok"] == "true" and r["z_um"] == "3000.00" for r in rows)
    assert rows[0]["piezo_um"] == ""  # no piezo on this stage
    assert imaging.live_holds == 1 and imaging.live_releases == 1


def test_slots_missed_while_the_thread_was_busy_are_skipped_not_made_up(tmp_path):
    imaging = FakeImagingPort(focus=lambda: 0.0)
    trace, clock = _trace(tmp_path, imaging)
    trace.begin({"step": 0, "round": "setup", "attempt": 1})
    _poll(trace, clock, 0.5)  # 0.0, 0.2, 0.4
    clock.t = 1.47  # the focus log's own readings, or a slow reading, held the runner thread
    _poll(trace, clock, 0.5)
    trace.close()
    times = [float(r["elapsed_s"]) for r in _rows(tmp_path)]
    assert times == pytest.approx([0.0, 0.2, 0.4, 1.47, 1.6, 1.8], abs=0.011)  # back on the grid after the gap


def test_due_in_tells_the_poll_loop_how_long_it_may_wait(tmp_path):
    imaging = FakeImagingPort(focus=lambda: 0.0)
    trace, clock = _trace(tmp_path, imaging)
    assert trace.due_in() > 60  # no step in progress
    trace.begin({"step": 0})
    assert trace.due_in() == 0.0
    trace.sample()
    clock.t = 0.05
    assert abs(trace.due_in() - 0.15) < 1e-9
    trace.end()
    assert trace.due_in() > 60
    trace.sample()  # nothing between steps
    assert imaging.focus_reads == 1


def test_rows_are_on_disk_while_the_step_runs_and_steps_append(tmp_path):
    imaging = FakeImagingPort(focus=lambda: 0.0)
    trace, clock = _trace(tmp_path, imaging)
    trace.begin({"step": 0})
    _poll(trace, clock, 2.5)
    assert len(_rows(tmp_path)) >= 6  # flushed about once a second: a crash keeps what was read
    trace.end()
    trace.begin({"step": 2})
    _poll(trace, clock, 1.0)
    trace.close()
    rows = _rows(tmp_path)
    assert [r["step"] for r in rows].count("0") == 13 and [r["step"] for r in rows].count("2") == 5


def test_a_file_that_cannot_be_written_does_not_raise(tmp_path):
    imaging = FakeImagingPort(focus=lambda: 0.0)
    clock = Clock()
    trace = FocusTrace(tmp_path / "missing" / "focus_trace.csv", imaging, 5, 0.0, monotonic=clock.monotonic)
    trace.begin({"step": 0})
    _poll(trace, clock, 1.0)
    trace.close()
    assert imaging.focus_reads == 5
