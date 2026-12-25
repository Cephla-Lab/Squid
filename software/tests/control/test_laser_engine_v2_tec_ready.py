"""Laser engine v2: a line is READY only with its TEC on and within 3 C of its set-point (TOK is not enough)."""

import json
import threading
import time

import pytest

from control.laser_engine_v2 import EngineLine, LaserEngineV2
from control.laser_engine_v2_link import EngineLink
from control.laser_engine_v2_sim import FakeEngine
from control.laser_engine_v2_status import LineState, parse_status


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setattr(EngineLink, "RESYNC_WAIT_S", 0.0)
    monkeypatch.setattr(LaserEngineV2, "DESPECKLER_SPINUP_S", 0.0)
    monkeypatch.setattr(LaserEngineV2, "TEC_RETRY_S", 0.0)


def _tec(t=25.0, target=25.0, out=1, present=1):
    return {"t": t, "set": target, "out": out, "present": present}


def _hp_stat(line_state="ON", **tecs):
    """A 400HP STAT? reply, armed, TOK OK on every line; tecs: t1..t6 replace that entry."""
    fake = FakeEngine()
    fake.latch_ok, fake.armed, fake.tok = True, True, [True] * 5
    fake.tec = [_tec(), _tec(), _tec(25.0, 25.0), _tec(), _tec(), _tec(60.0, 60.0)]
    for name, tec in tecs.items():
        fake.tec[int(name[1:]) - 1] = tec
    for ln in fake.lines:
        ln["st"], ln["tok_req"] = line_state, True
    return dict(json.loads(fake._stat()), var="400HP")


def _state(stat, key):
    info = parse_status(stat).channels[key]
    return info.state, info.reason


def test_every_line_ready_at_temperature():
    status = parse_status(_hp_stat())
    assert all(info.state == LineState.READY for info in status.channels.values())


@pytest.mark.parametrize(
    "t, state",
    [(22.0, LineState.READY), (28.0, LineState.READY), (21.9, LineState.WARMING_UP), (28.1, LineState.WARMING_UP)],
)
def test_within_3_c_of_the_set_point(t, state):
    assert _state(_hp_stat(t1=_tec(t)), "L1")[0] == state


def test_a_tec_that_is_off_is_not_ready_even_at_room_temperature():
    assert _state(_hp_stat(t2=_tec(23.0, out=0)), "L2") == (LineState.WARMING_UP, "L2 TEC is off")


def test_line_3_waits_for_its_heater():
    stat = _hp_stat(t6=_tec(40.0, 60.0))
    assert _state(stat, "L3") == (LineState.WARMING_UP, "L3 heater at 40.0 C, set-point 60.0 C")
    assert _state(stat, "L4")[0] == LineState.READY


@pytest.mark.parametrize(
    "t, state",
    [(59.5, LineState.READY), (60.5, LineState.READY), (59.4, LineState.WARMING_UP), (60.6, LineState.WARMING_UP)],
)
def test_the_heater_is_held_to_half_a_degree(t, state):
    assert _state(_hp_stat(t6=_tec(t, 60.0)), "L3")[0] == state


@pytest.mark.parametrize("tec", [_tec(present=0), _tec(t=None), _tec(target=None)])
def test_a_tec_without_a_reading_is_not_ready(tec):
    assert _state(_hp_stat(t5=tec), "L5") == (LineState.WARMING_UP, "L5 TEC not answering")


def test_an_unknown_output_switch_does_not_block():
    assert _state(_hp_stat(t1=_tec(out=None)), "L1")[0] == LineState.READY


def test_a_line_that_is_off_is_not_offered_for_enabling_while_cold():
    assert _state(_hp_stat("OFF", t6=_tec(40.0, 60.0)), "L3")[0] == LineState.WARMING_UP
    assert _state(_hp_stat("OFF"), "L3")[0] == LineState.OFF


def test_a_line_that_needs_no_tec_ignores_it():
    stat = _hp_stat(t3=_tec(-89.0, 25.0))
    stat["lines"][2]["tok_req"] = False  # as on DF line 3
    assert _state(stat, "L3")[0] == LineState.READY


@pytest.fixture
def cold():
    """An open, armed-on-use engine with TEC1 off at 20 C, as after an engine power cycle."""
    fake = FakeEngine(tok_delay_polls=0)
    fake.tok = [True] * 5
    fake.tec = [_tec() for _ in range(5)]
    fake.tec[0] = _tec(20.0, out=0)
    engine = LaserEngineV2(link_factory=lambda: EngineLink(fake), query_interval_s=0.01)
    engine.open()
    return engine, fake


def test_live_view_switches_the_tec_on_and_the_line_comes_on_once_warm(cold):
    engine, fake = cold
    engine.use("live", [EngineLine(1, 405)])
    assert fake.tec[0]["out"] == 1 and "LINE1:EN 1" not in fake.sent
    engine.poll_once()
    assert "LINE1:EN 1" not in fake.sent  # still cold
    fake.tec[0]["t"] = 24.0
    engine.poll_once()
    engine.poll_once()
    assert engine.get_latest_status().channels["L1"].is_ready
    assert fake.sent.count("TEC1:OUT 1") == 1


def test_a_use_that_ended_while_warming_up_does_not_enable_the_line(cold):
    engine, fake = cold
    engine.use("live", [EngineLine(1, 405)]).release()
    fake.tec[0]["t"] = 25.0
    engine.poll_once()
    assert "LINE1:EN 1" not in fake.sent


def test_sleep_while_warming_up_is_respected(cold):
    engine, fake = cold
    engine.use("live", [EngineLine(1, 405)])
    engine.put_to_sleep("L1")
    fake.tec[0]["t"] = 25.0
    engine.poll_once()
    assert "LINE1:EN 1" not in fake.sent


def test_an_acquisition_waits_for_the_temperature(cold):
    engine, fake = cold
    hold = engine.use("acquisition", [EngineLine(1, 405)])
    assert not hold.wait_until_ready(timeout_s=0.05)
    fake.tec[0]["t"] = 25.0
    assert hold.wait_until_ready(timeout_s=5)


def test_the_startup_bring_up_waits_for_the_temperature(cold):
    engine, fake = cold
    engine.on_startup()
    for _ in range(4):
        engine.poll_once()
    assert "LINE2:EN 1" in fake.sent and "LINE1:EN 1" not in fake.sent
    fake.tec[0]["t"] = 25.0
    for _ in range(3):
        engine.poll_once()
    assert engine.get_latest_status().channels["L1"].is_ready


def test_live_view_comes_on_after_the_cover_was_open_while_warming_up(cold):
    engine, fake = cold
    engine.use("live", [EngineLine(1, 405)])
    fake.open_cover()
    engine.poll_once()
    assert engine.get_latest_status().channels["L1"].state == LineState.PAUSED
    fake.close_cover()
    fake.tec[0]["t"] = 25.0
    for _ in range(3):
        engine.poll_once()
    assert engine.get_latest_status().channels["L1"].is_ready


def test_wake_all_brings_a_cold_line_up_without_a_use(cold):
    engine, fake = cold
    engine.wake_up_all()
    assert "LINE2:EN 1" in fake.sent and "LINE1:EN 1" not in fake.sent
    fake.tec[0]["t"] = 25.0
    for _ in range(3):
        engine.poll_once()
    assert engine.get_latest_status().channels["L1"].is_ready


def test_disarm_while_warming_up_is_respected(cold):
    engine, fake = cold
    engine.wake_up_all()
    engine.disarm()
    fake.tec[0]["t"] = 25.0
    armed = fake.sent.count("ARM")
    for _ in range(3):
        engine.poll_once()
    assert fake.sent.count("ARM") == armed and "LINE1:EN 1" not in fake.sent


def test_sleep_waits_for_a_poll_step_that_is_enabling_the_line(cold, monkeypatch):
    """Sleep during the step: its LINE1:EN 0 goes out after the step's LINE1:EN 1, so the line ends up off."""
    engine, fake = cold
    engine.use("live", [EngineLine(1, 405)])
    fake.tec[0]["t"] = 25.0
    sleeper = threading.Thread(target=engine.put_to_sleep, args=("L1",))
    step = engine._ensure_ready_step

    def slow_step(*args, **kwargs):
        sleeper.start()
        time.sleep(0.1)
        step(*args, **kwargs)

    monkeypatch.setattr(engine, "_ensure_ready_step", slow_step)
    engine.poll_once()
    sleeper.join(timeout=5)
    assert [c for c in fake.sent if c.startswith("LINE1:EN")] == ["LINE1:EN 1", "LINE1:EN 0"]


def test_a_tec_that_does_not_stay_on_is_left_off_until_the_operator_wakes_the_line(cold, monkeypatch):
    engine, fake = cold
    stat = fake._stat

    def tripped():
        fake.tec[0]["out"] = 0
        return stat()

    monkeypatch.setattr(fake, "_stat", tripped)
    hold = engine.use("acquisition", [EngineLine(1, 405)])
    assert not hold.wait_until_ready(timeout_s=0.3)
    assert not hold.wait_until_ready(timeout_s=0.1)
    assert fake.sent.count("TEC1:OUT 1") == engine.TEC_ON_TRIES
    assert sum("does not stay on" in n for n in engine.notices) == 1
    monkeypatch.setattr(LaserEngineV2, "TEC_RETRY_S", 60.0)
    engine.wake_up("L1", by_operator=True)
    assert fake.sent.count("TEC1:OUT 1") == engine.TEC_ON_TRIES + 1


@pytest.mark.parametrize("tecs", [None, [_tec()] * 5])
def test_line_3_is_not_ready_without_heater_data(tecs):
    stat = dict(_hp_stat(), tec=tecs)
    assert _state(stat, "L3")[0] == LineState.WARMING_UP
    assert _state(stat, "L1")[0] == (LineState.WARMING_UP if tecs is None else LineState.READY)
    assert _state(dict(stat, var="400R"), "L3")[0] == LineState.WARMING_UP


@pytest.mark.parametrize("cancel", [lambda e: e.put_to_sleep("L1"), lambda e: e.disarm()])
def test_sleep_or_disarm_during_a_wake_in_flight_is_respected(cold, monkeypatch, cancel):
    """The wake has read WARMING_UP and not yet queued itself."""
    engine, fake = cold
    engine._try_arm()
    real_poll, cancelled = engine.poll_once, []

    def poll():
        status = real_poll()
        if not cancelled and status.channels["L1"].state == LineState.WARMING_UP:
            cancelled.append(True)
            cancel(engine)
        return status

    monkeypatch.setattr(engine, "poll_once", poll)
    engine.use("live", [EngineLine(1, 405)])
    assert cancelled
    fake.tec[0].update(t=25.0, out=1)
    engine._try_arm()
    for _ in range(3):
        engine.poll_once()
    assert "LINE1:EN 1" not in fake.sent


def test_a_tec_that_goes_off_again_while_live_view_waits_is_retried(cold):
    engine, fake = cold
    engine.use("live", [EngineLine(1, 405)])
    before = fake.sent.count("TEC1:OUT 1")
    fake.tec[0]["out"] = 0
    engine.poll_once()
    assert fake.sent.count("TEC1:OUT 1") == before + 1
    for _ in range(10):
        fake.tec[0]["out"] = 0
        engine.poll_once()
    assert fake.sent.count("TEC1:OUT 1") == LaserEngineV2.TEC_ON_TRIES


def test_a_tec_that_is_slow_to_report_on_does_not_use_up_its_tries(cold, monkeypatch):
    monkeypatch.setattr(LaserEngineV2, "TEC_RETRY_S", 60.0)
    engine, fake = cold
    engine.use("live", [EngineLine(1, 405)])
    for _ in range(10):
        fake.tec[0]["out"] = 0
        engine.poll_once()
    assert fake.sent.count("TEC1:OUT 1") == 1
    assert not any("does not stay on" in n for n in engine.notices)


def test_waits_for_a_tec_that_is_on_and_warming_up_are_not_tries(cold):
    """Three acquisition starts during the warm-up used to give "does not stay on"."""
    engine, fake = cold
    fake.tec[0]["out"] = 1
    engine.on_startup()
    for _ in range(5):
        assert not engine.wait_until_ready(["L1"], timeout_s=0.05)
    assert not any("does not stay on" in n for n in engine.notices)
