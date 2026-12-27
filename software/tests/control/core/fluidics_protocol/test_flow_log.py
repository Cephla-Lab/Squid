"""Per-sequence flow for the focus log: what the sensor saw of each sequence's draws, on the sensor's own clock."""

import pytest

from control.core.fluidics_protocol.flow_log import COLUMNS, FlowWatch, SequenceFlow
from tests.control.core.fluidics_protocol.fakes import FakeFluidicsPort


class Rig:
    """Feeds a SequenceFlow like the sensor (10 Hz) and the pump would."""

    def __init__(self):
        self.flow = SequenceFlow()
        self.t = 1000.0

    def read(self, flow_ul_min, seconds, moving=False):
        for _ in range(round(seconds * 10)):
            self.t += 0.1
            self.flow.sample(flow_ul_min, self.t, moving)

    def draw(self, commanded_ul, rate_ul_min, reads=0.58):
        self.flow.draw(commanded_ul)
        self.read(reads * rate_ul_min, commanded_ul / rate_ul_min * 60.0, moving=True)


def test_a_draw_gives_volume_mean_rate_ratio_and_the_inflow_after_it():
    rig = Rig()
    rig.read(0.0, 1.0)
    rig.draw(500.0, 2000.0)  # 15 s at 2000 uL/min; the sensor reads 0.58 x (calibrated for water, SSC flows)
    rig.read(24.0, 10.0)  # the line still lets in 24 uL/min for 10 s: 4 uL
    rig.read(0.0, 60.0)  # incubation
    row = rig.flow.take()
    assert list(row) == list(COLUMNS)
    assert row["flow_draws"] == "1" and row["flow_commanded_ul"] == "500.0"
    assert float(row["flow_measured_ul"]) == pytest.approx(290.0, abs=3.0)
    assert float(row["flow_mean_ul_min"]) == pytest.approx(1160.0, rel=0.02)
    assert float(row["flow_ratio"]) == pytest.approx(0.58, abs=0.01)
    assert row["flow_post_window_s"] == "30.0"  # watched for 30 s, not for the whole incubation
    assert float(row["flow_post_inflow_ul"]) == pytest.approx(4.0, abs=0.3)


def test_take_starts_the_next_sequence_from_nothing():
    rig = Rig()
    rig.draw(500.0, 2000.0)
    rig.read(0.0, 5.0)
    assert rig.flow.take()["flow_draws"] == "1"
    rig.read(0.0, 5.0)  # a sequence without a draw (set_temperature, an incubation only)
    row = rig.flow.take()
    assert row["flow_draws"] == "0"
    assert all(row[column] == "" for column in COLUMNS if column != "flow_draws")


def test_a_sequence_that_ends_before_the_window_says_how_long_it_watched():
    rig = Rig()
    rig.draw(500.0, 2000.0)
    rig.read(30.0, 4.0)
    row = rig.flow.take()
    # one sample interval (0.1 s) at the stroke's end belongs to the stroke
    assert float(row["flow_post_window_s"]) == pytest.approx(4.0, abs=0.15)
    assert float(row["flow_post_inflow_ul"]) == pytest.approx(2.0, abs=0.1)


def test_two_draws_in_a_sequence_add_up_and_the_window_follows_the_last():
    rig = Rig()
    rig.draw(500.0, 2000.0)  # the reagent
    rig.read(60.0, 2.0)  # the valve turns to the buffer port: this inflow belongs to the first draw
    rig.draw(100.0, 2000.0)  # fill the tubing
    rig.read(0.0, 40.0)
    row = rig.flow.take()
    assert row["flow_draws"] == "2" and row["flow_commanded_ul"] == "600.0"
    assert float(row["flow_ratio"]) == pytest.approx(0.58, abs=0.01)
    assert row["flow_post_window_s"] == "30.0" and float(row["flow_post_inflow_ul"]) == pytest.approx(0.0, abs=0.01)


def test_a_dispense_to_waste_is_not_a_draw_and_does_not_restart_the_window():
    rig = Rig()
    rig.draw(500.0, 2000.0)
    rig.read(12.0, 5.0)  # 1 uL comes in
    rig.read(0.0, 8.0, moving=True)  # the pump empties to waste: nothing through the sensor
    rig.read(12.0, 5.0)  # 1 uL more
    row = rig.flow.take()
    assert row["flow_draws"] == "1" and float(row["flow_mean_ul_min"]) == pytest.approx(1160.0, rel=0.02)
    assert float(row["flow_post_window_s"]) == pytest.approx(10.0, abs=0.3)  # the dispense is not in the window
    assert float(row["flow_post_inflow_ul"]) == pytest.approx(2.0, abs=0.2)


def test_backflow_after_a_draw_is_not_counted_as_inflow():
    rig = Rig()
    rig.draw(500.0, 2000.0)
    rig.read(-30.0, 4.0)
    assert float(rig.flow.take()["flow_post_inflow_ul"]) == pytest.approx(0.0, abs=0.06)


def test_a_blocked_draw_is_logged_with_what_was_commanded_and_no_ratio():
    rig = Rig()
    rig.draw(500.0, 2000.0, reads=0.0)  # the pump moved, nothing passed the sensor
    rig.read(0.0, 5.0)
    row = rig.flow.take()
    assert row["flow_draws"] == "0" and row["flow_commanded_ul"] == "500.0"
    assert row["flow_measured_ul"] == "" and row["flow_ratio"] == ""


def test_invalid_readings_are_skipped():
    rig = Rig()
    rig.flow.draw(500.0)
    rig.read(1160.0, 7.0, moving=True)
    rig.read(None, 1.0, moving=True)  # the sensor reports an invalid reading for a second
    rig.read(1160.0, 7.0, moving=True)
    rig.read(0.0, 5.0)
    row = rig.flow.take()
    assert row["flow_draws"] == "1" and float(row["flow_measured_ul"]) == pytest.approx(290.0, abs=3.0)


def test_the_watch_listens_and_lets_go_and_is_blank_without_a_sensor():
    fluidics = FakeFluidicsPort()
    watch = FlowWatch(fluidics)
    assert watch.available is False and fluidics.draw_callbacks == []
    assert watch.take() == {column: "" for column in COLUMNS}

    fluidics.has_flow_sensor = True
    watch = FlowWatch(fluidics)
    assert watch.available and len(fluidics.flow_callbacks) == 1 and len(fluidics.draw_callbacks) == 1
    fluidics.draw_through_sensor(500.0, 2000.0, held_ul=4.0)
    row = watch.take()
    assert float(row["flow_ratio"]) == pytest.approx(0.58, abs=0.01)
    assert float(row["flow_post_inflow_ul"]) == pytest.approx(4.0, abs=0.3)
    watch.close()
    watch.close()
    assert fluidics.flow_callbacks == [] and fluidics.draw_callbacks == []
