"""laser_engine_line_max: a lower maximum for a v2 line than the engine firmware's."""

import pytest

from control._def import conf_attribute_reader
from control.laser_engine_v2 import LaserEngineV2, parse_line_max
from control.laser_engine_v2_link import EngineLink
from control.laser_engine_v2_sim import FakeEngine, FakeSource


@pytest.fixture(autouse=True)
def _fast_resync(monkeypatch):
    monkeypatch.setattr(EngineLink, "RESYNC_WAIT_S", 0.0)


def _engine(line_max):
    fake = FakeEngine(tok_delay_polls=0)
    engine = LaserEngineV2(link_factory=lambda: EngineLink(fake), serial_number="SN", line_max=line_max)
    engine.open()
    engine.poll_once()
    return engine, fake


def _last_set(fake, line):
    return [float(c.split()[1]) for c in fake.sent if c.startswith(f"LINE{line}:SET")][-1]


def test_100_percent_is_the_lowered_maximum():
    engine, fake = _engine({2: 1.5})
    engine.set_line_intensity(2, 100.0)
    assert _last_set(fake, 2) == 1.5
    engine.set_line_intensity(2, 50.0)
    assert _last_set(fake, 2) == 0.75
    assert engine.get_line_intensity(2) == pytest.approx(50.0)


def test_status_and_calibration_identity_use_it_so_an_older_calibration_no_longer_matches():
    engine, _ = _engine({2: 1.5})
    assert engine.get_latest_status().channels["L2"].max == 1.5
    assert engine.line_identity(2).ceiling == 1.5
    assert engine.line_identity(1).ceiling == 0.541  # other lines keep the firmware's


def test_it_never_raises_the_firmware_maximum():
    engine, _ = _engine({2: 10.0})
    assert engine.get_latest_status().channels["L2"].max == 2.045


def test_the_ini_value():
    assert parse_line_max(conf_attribute_reader('{"4": 1.5}')) == {4: 1.5}
    assert parse_line_max(None) == {}


@pytest.mark.parametrize("value", ["{4: 1.5}", 1.5, {"6": 1.0}, {"3": 0}, {"3": -1}, {"L3": 1.5}, {"3": "x"}])
def test_a_limit_that_cannot_be_read_is_an_error(value):
    with pytest.raises(ValueError, match="laser_engine_line_max"):
        parse_line_max(value)


def test_a_set_point_left_in_the_engine_is_zeroed_before_any_line_is_enabled():
    fake = FakeEngine(tok_delay_polls=0)
    fake.tok = [True] * 5
    fake.lines[1]["target"] = 2.045  # an earlier session, or another program
    engine = LaserEngineV2(link_factory=lambda: EngineLink(fake), line_max={2: 1.5})
    engine.open()
    assert fake.lines[1]["target"] == 0.0
    engine.on_startup()
    for _ in range(3):
        engine.poll_once()
    assert fake.lines[1]["st"] == "ON" and fake.lines[1]["now"] == 0.0


def test_df_line_3_is_limited_in_volts():
    fake = FakeEngine(tok_delay_polls=0)
    engine = LaserEngineV2(link_factory=lambda: EngineLink(fake), source_factory=FakeSource, line_max={3: 2.5})
    engine.open()
    engine.set_line_intensity(3, 100.0)
    assert _last_set(fake, 3) == 2.5
    assert engine.aom_percent_for_volts(2.5) == 100.0


def test_the_simulated_engine_takes_the_limit_too():
    from control.laser_engine_v2_sim import build_simulated_engine

    engine = build_simulated_engine(line_max={2: 1.5})
    engine.open()
    try:
        assert engine.poll_once().channels["L2"].max == 1.5
    finally:
        engine.close()
