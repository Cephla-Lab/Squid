"""Laser engine v2 despecklers: on while anything images with the engine, off 15 min after the last use."""

import time

import pytest

from control.laser_engine_v2 import EngineLine, LaserEngineV2, LaserEngineV2Error
from control.laser_engine_v2_link import EngineLink
from control.laser_engine_v2_sim import FakeEngine

WAVELENGTH = {1: 405, 2: 488}


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setattr(EngineLink, "RESYNC_WAIT_S", 0.0)
    monkeypatch.setattr(LaserEngineV2, "DESPECKLER_SPINUP_S", 0.0)


@pytest.fixture
def opened():
    fake = FakeEngine(tok_delay_polls=0)
    fake.tok = [True] * 5
    engine = LaserEngineV2(link_factory=lambda: EngineLink(fake), query_interval_s=0.01)
    engine.open()
    return engine, fake


def _idle(engine, seconds):
    """As if the last use was `seconds` ago."""
    engine._despeckler_last_use = time.monotonic() - seconds


def test_connect_switches_off_despecklers_left_on():
    fake = FakeEngine(tok_delay_polls=0)
    fake.despecklers = [True, True]
    LaserEngineV2(link_factory=lambda: EngineLink(fake)).open()
    assert fake.despecklers == [False, False]


def test_startup_bring_up_does_not_start_them(opened):
    engine, fake = opened
    engine.on_startup()
    for _ in range(4):
        engine.poll_once()
    assert fake.armed and fake.despecklers == [False, False]


def test_a_use_switches_both_on_before_its_line_is_enabled(opened):
    engine, fake = opened
    engine.use("live", [EngineLine(2, WAVELENGTH[2])])
    assert fake.despecklers == [True, True]
    assert fake.sent.index("DSPK2 1") < fake.sent.index("LINE2:EN 1")


def test_a_use_without_an_engine_line_leaves_them_off(opened):
    engine, fake = opened
    engine.use("live", [None])  # e.g. an LED channel
    assert fake.despecklers == [False, False]


def test_off_after_15_min_without_use_not_before(opened):
    engine, fake = opened
    engine.use("live", [EngineLine(1, WAVELENGTH[1])]).release()
    _idle(engine, 14.9 * 60)
    engine.poll_once()
    assert fake.despecklers == [True, True]
    _idle(engine, 15 * 60)
    engine.poll_once()
    assert fake.despecklers == [False, False]
    engine.use("live", [EngineLine(1, WAVELENGTH[1])])
    assert fake.despecklers == [True, True]


def test_the_idle_time_counts_from_the_end_of_a_long_use(opened):
    engine, fake = opened
    hold = engine.use("acquisition", [EngineLine(1, WAVELENGTH[1])])
    _idle(engine, 3600)
    engine.poll_once()
    assert fake.despecklers == [True, True]  # still in use
    hold.release()
    engine.poll_once()
    assert fake.despecklers == [True, True]


def test_a_second_use_keeps_them_on(opened):
    engine, fake = opened
    engine.use("live", [EngineLine(1, WAVELENGTH[1])])
    engine.use("autofocus", [EngineLine(2, WAVELENGTH[2])]).release()
    _idle(engine, 3600)
    engine.poll_once()
    assert fake.despecklers == [True, True]


def test_a_new_use_switches_them_on_again_after_the_board_lost_power(opened):
    engine, fake = opened
    engine.use("acquisition", [EngineLine(1, WAVELENGTH[1])]).release()
    fake.despecklers = [False, False]
    engine.use("acquisition", [EngineLine(1, WAVELENGTH[1])])
    assert fake.despecklers == [True, True]


def test_readiness_waits_for_the_spin_up_only_after_a_switch_on(opened, monkeypatch):
    monkeypatch.setattr(LaserEngineV2, "DESPECKLER_SPINUP_S", 60.0)  # far longer than a slow CI machine pauses
    engine, fake = opened
    hold = engine.use("acquisition", [EngineLine(1, WAVELENGTH[1])])
    engine.poll_once()
    assert engine.get_latest_status().is_ready_for(["L1"]) and not engine.is_ready_to_image(["L1"])
    engine._despecklers_on_at -= 59.8
    ready_at = engine._despecklers_on_at + 60.0
    assert hold.wait_until_ready(timeout_s=5)
    assert time.monotonic() >= ready_at
    hold.release()
    engine.use("acquisition", [EngineLine(1, WAVELENGTH[1])])  # the next time point: already running
    assert engine.is_ready_to_image(["L1"])


def test_a_refusal_does_not_stop_imaging(opened):
    engine, fake = opened
    fake.despeckler_refusal = "I2C write failed"
    assert engine.use("acquisition", [EngineLine(1, WAVELENGTH[1])]).wait_until_ready(timeout_s=5)


def test_a_refused_idle_off_is_not_retried_every_poll(opened):
    engine, fake = opened
    engine.use("live", [EngineLine(1, WAVELENGTH[1])]).release()
    fake.despeckler_refusal = "I2C write failed"
    _idle(engine, 3600)
    sent = fake.sent.count("DSPK1 0")
    for _ in range(3):
        engine.poll_once()
    assert fake.sent.count("DSPK1 0") == sent + 1
    fake.despeckler_refusal = ""
    _idle(engine, 3600)
    engine.poll_once()
    assert fake.despecklers == [False, False]


def test_close_switches_them_off(opened):
    engine, fake = opened
    engine.use("live", [EngineLine(1, WAVELENGTH[1])])
    engine.close()
    assert fake.despecklers == [False, False]


def test_a_use_after_the_link_is_lost_never_raises(opened):
    engine, fake = opened
    fake.unplug()
    engine.poll_once()
    engine.use("live", [EngineLine(1, WAVELENGTH[1])]).release()
    engine.close()


def test_one_refused_despeckler_does_not_stop_the_other(opened, monkeypatch):
    engine, fake = opened
    reply = fake._reply
    monkeypatch.setattr(fake, "_reply", lambda cmd: "ERR I2C write failed" if cmd.startswith("DSPK1") else reply(cmd))
    hold = engine.use("live", [EngineLine(1, 405)])
    assert fake.despecklers == [False, True]
    hold.release()
    _idle(engine, 3600)
    engine.poll_once()
    assert fake.despecklers == [False, False]


def test_a_board_power_cut_during_a_use_switches_them_on_again_with_a_new_spin_up(opened, monkeypatch):
    engine, fake = opened
    engine.use("live", [EngineLine(1, 405)])
    monkeypatch.setattr(LaserEngineV2, "DESPECKLER_SPINUP_S", 60.0)
    engine._despecklers_on_at -= 3600  # long up to speed
    fake.straps_delay_replies, fake.despecklers = 2, [False, False]  # the board comes back: expanders not up yet
    engine.poll_once()
    for _ in range(3):
        engine.poll_once()
    assert fake.despecklers == [True, True]
    assert not engine.is_ready_to_image(["L1"])


@pytest.mark.parametrize("name", ["live", "snap", "autofocus", "acquire_image"])
def test_switched_off_by_hand_they_stay_off_for_everything_but_an_acquisition(opened, monkeypatch, name):
    engine, fake = opened
    with engine.use("live", [EngineLine(1, 405)]):
        engine.set_despecklers(False)
        engine.poll_once()
        assert fake.despecklers == [False, False]
    monkeypatch.setattr(LaserEngineV2, "DESPECKLER_SPINUP_S", 60.0)  # nothing to wait for
    hold = engine.use(name, [EngineLine(1, 405)])
    assert hold.wait_until_ready(timeout_s=5) and fake.despecklers == [False, False]
    assert engine.despeckler_control().off_by_operator


@pytest.mark.parametrize("name", ["acquisition", "tracking", "calibration"])
def test_an_acquisition_switches_them_on_again_and_locks_the_switch(opened, monkeypatch, name):
    engine, fake = opened
    engine.set_despecklers(False)
    monkeypatch.setattr(LaserEngineV2, "DESPECKLER_SPINUP_S", 60.0)
    hold = engine.use(name, [EngineLine(1, 405)])
    assert fake.despecklers == [True, True] and not engine.is_ready_to_image(["L1"])  # with the spin-up wait
    with pytest.raises(LaserEngineV2Error, match=name):
        engine.set_despecklers(False)
    assert fake.despecklers == [True, True]
    hold.release()
    engine.use("live", [EngineLine(1, 405)]).release()  # and they stay on afterwards
    assert fake.despecklers == [True, True] and not engine.despeckler_control().off_by_operator


def test_switched_on_by_hand_they_still_go_off_when_idle(opened):
    engine, fake = opened
    engine.set_despecklers(False)
    engine.set_despecklers(True)
    engine.poll_once()
    assert fake.despecklers == [True, True]
    _idle(engine, 15 * 60)
    engine.poll_once()
    assert fake.despecklers == [False, False]
    engine.use("live", [EngineLine(1, 405)])  # off by itself, not by hand
    assert fake.despecklers == [True, True]


def test_a_refused_switch_raises_and_is_not_taken_for_off(opened):
    engine, fake = opened
    engine.set_despecklers(True)
    fake.despeckler_refusal = "I2C write failed"
    with pytest.raises(LaserEngineV2Error, match="not switched off"):
        engine.set_despecklers(False)
    assert engine.despeckler_control().on and not engine.despeckler_control().off_by_operator
    with pytest.raises(LaserEngineV2Error, match="not switched on"):
        engine.set_despecklers(True)
    fake.unplug()
    engine.poll_once()
    with pytest.raises(LaserEngineV2Error, match="connection lost"):
        engine.set_despecklers(True)


def test_a_refused_switch_on_leaves_them_off_as_before(opened):
    engine, fake = opened
    engine.set_despecklers(False)
    fake.despeckler_refusal = "I2C write failed"
    with pytest.raises(LaserEngineV2Error, match="despecklers not switched on"):
        engine.set_despecklers(True)
    assert not engine.despeckler_control().on and engine.despeckler_control().off_by_operator
    fake.despeckler_refusal = ""
    engine.use("live", [EngineLine(1, 405)])
    assert fake.despecklers == [False, False]


def test_switched_on_by_hand_with_one_refused_the_other_runs_and_counts_as_on(opened, monkeypatch):
    engine, fake = opened
    reply = fake._reply
    monkeypatch.setattr(fake, "_reply", lambda cmd: "ERR I2C write failed" if cmd.startswith("DSPK1") else reply(cmd))
    with pytest.raises(LaserEngineV2Error, match="only one despeckler switched on"):
        engine.set_despecklers(True)
    assert fake.despecklers == [False, True] and engine.despeckler_control().on  # so the idle-off still applies


def test_refused_at_the_start_of_a_use_they_do_not_count_as_on(opened):
    engine, fake = opened
    fake.despeckler_refusal = "I2C write failed"
    engine.use("live", [EngineLine(1, 405)]).release()
    assert not engine.despeckler_control().on and engine.despeckler_control().failed
    fake.despeckler_refusal = ""
    engine.use("live", [EngineLine(1, 405)])
    assert engine.despeckler_control().on and not engine.despeckler_control().failed


def test_a_use_that_starts_while_the_board_has_no_power_gets_them_once_it_is_back(opened):
    engine, fake = opened
    fake.straps_delay_replies, fake.despeckler_refusal = 100, "I2C write failed"
    engine.use("live", [EngineLine(1, 405)])
    engine.poll_once()
    assert engine.despeckler_control().failed
    fake.straps_delay_replies, fake.despeckler_refusal = 0, ""
    engine.poll_once()
    assert fake.despecklers == [True, True] and engine.despeckler_control().on
