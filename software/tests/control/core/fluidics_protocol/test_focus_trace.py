"""FocusTrace on a fake clock: the reading grid, skipped slots, and the file."""

import csv

import pytest

from control.core.fluidics_protocol.focus_trace import COLUMNS, FlowSampler, FocusTrace
from tests.control.core.fluidics_protocol.fakes import FakeFluidicsPort, FakeImagingPort


class Clock:
    def __init__(self):
        self.t = 0.0

    def monotonic(self):
        return self.t

    def wall(self):
        return 1_800_000_000.0 + self.t


def _trace(tmp_path, imaging, hz=5.0, should_stop=lambda: False, flow=None):
    clock = Clock()
    trace = FocusTrace(
        tmp_path / "focus_trace.csv",
        imaging,
        hz,
        started_at=clock.wall(),
        should_stop=should_stop,
        clock=clock.wall,
        monotonic=clock.monotonic,
        flow=flow,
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


# ---- imaging.focus_trace_flow: the flow sensor on the same rows ----


def _sensor():
    fluidics = FakeFluidicsPort()
    fluidics.has_flow_sensor = True
    return fluidics


def test_without_the_flow_option_the_flow_columns_are_blank(tmp_path):
    trace, clock = _trace(tmp_path, FakeImagingPort(focus=lambda: 0.0))
    trace.begin({"step": 0})
    _poll(trace, clock, 0.5)
    trace.close()
    assert all(r["flow_ul_min"] == "" and r["pump_moving"] == "" for r in _rows(tmp_path))


def test_each_row_has_the_flow_since_the_previous_row_and_whether_the_pump_moved(tmp_path):
    fluidics = _sensor()
    sampler = FlowSampler(fluidics)
    assert sampler.available and len(fluidics.flow_callbacks) == 1
    fluidics.publish_flow(999.0, 1.0)  # before the step: not the first row's
    trace, clock = _trace(tmp_path, FakeImagingPort(focus=lambda: 1.0), flow=sampler)
    trace.begin({"step": 1, "round": "R01", "attempt": 1})
    for flow_ul_min, moving in [(0.0, False), (1160.0, True), (1160.0, True), (24.0, False), (None, False)]:
        trace.sample()
        fluidics.publish_flow(flow_ul_min, 0.2, moving=moving)  # what the sensor reads until the next row
        clock.t = round(clock.t + 0.2, 6)
    trace.sample()
    trace.close()
    sampler.close()
    rows = _rows(tmp_path)
    assert [(r["flow_ul_min"], r["pump_moving"]) for r in rows] == [
        ("", ""),  # nothing read yet in this step
        ("0.0", "false"),
        ("1160.0", "true"),
        ("1160.0", "true"),
        ("24.0", "false"),
        ("", "false"),  # the sensor's readings were invalid: no flow, the pump still known
    ]
    assert all(r["displacement_um"] == "1.000" and r["ok"] == "true" for r in rows)
    assert fluidics.flow_callbacks == []


def test_the_flow_is_traced_also_when_laser_af_cannot_be_used(tmp_path):
    fluidics = _sensor()
    sampler = FlowSampler(fluidics)
    imaging = FakeImagingPort(focus=None)
    trace, clock = _trace(tmp_path, imaging, flow=sampler)
    trace.begin({"step": 0})
    for _ in range(4):
        trace.sample()
        fluidics.publish_flow(600.0, 0.2, moving=True)
        clock.t = round(clock.t + 0.2, 6)
    trace.close()
    rows = _rows(tmp_path)
    assert len(rows) == 4 and all(r["displacement_um"] == "" and r["ok"] == "false" for r in rows)
    assert [r["flow_ul_min"] for r in rows[1:]] == ["600.0"] * 3
    assert imaging.focus_reads == 0  # laser AF was asked once, found unusable, and not asked again


def test_without_a_flow_sensor_the_sampler_says_so(tmp_path):
    sampler = FlowSampler(FakeFluidicsPort())
    assert sampler.available is False and sampler.take() == (None, None)
    sampler.close()
