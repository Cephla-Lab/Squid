import argparse
import math

import pytest

import control.Xeryon as xeryon
import tools.xeryon_tuner as tuner_module
from tools.xeryon_tuner import Setting, SwitcherTuner, analyse_move, elapsed_ms, parse_setting, summarise

T_MS = [i * 2.0 for i in range(1000)]


def step_response(damping, rate=60.0, size_um=1000.0):
    w = rate * math.sqrt(1 - damping**2)
    return [size_um * (1 - math.exp(-damping * rate * t / 1000) * math.cos(w * t / 1000)) for t in T_MS]


def test_damped_move_settles_without_swinging():
    result = analyse_move(T_MS, step_response(0.9), 1000)
    assert result["overshoot_um"] < 50 and result["swings"] <= 1 and result["settle_ms"] is not None


def test_ringing_move_is_told_apart_and_is_the_same_in_both_directions():
    forward = analyse_move(T_MS, step_response(0.05), 1000)
    backward = analyse_move(T_MS, [1000 - p for p in step_response(0.05)], 0)
    assert forward["overshoot_um"] > 500 and forward["swings"] > 5 and forward["settle_ms"] > 500
    assert backward == forward


def test_endless_oscillation_is_not_settled():
    result = analyse_move(T_MS, [0] + [1000 + 200 * math.sin(t / 20) for t in T_MS[1:]], 1000)
    assert result["settle_ms"] is None and result["tail_pp_um"] > 300


def test_target_never_reached_is_not_settled():
    assert analyse_move(T_MS, [0.5 * t / T_MS[-1] for t in T_MS], 1000)["settle_ms"] is None


def test_summary_keeps_a_perfect_zero_and_an_unsettled_move():
    move = {"overshoot_um": 0.0, "swings": 0, "tail_pp_um": 0.0}
    assert summarise([{**move, "settle_ms": 0}, {**move, "settle_ms": 115}])["settle_ms"] == 115
    assert summarise([{**move, "settle_ms": 0}])["settle_ms"] == 0
    assert summarise([{**move, "settle_ms": 0}, {**move, "settle_ms": None}])["settle_ms"] is None


def test_controller_time_wraps():
    assert elapsed_ms([65530, 65535, 4]) == pytest.approx([0, 0.5, 1.0])


def test_parse_setting():
    assert parse_setting("300:75:45") == Setting(300, 75, 45)
    for bad in ("300:75", "a:b:c", "-1:75:45", "300:0:45"):
        with pytest.raises(argparse.ArgumentTypeError):
            parse_setting(bad)


class FakeAxis(xeryon.Axis):
    """The real Axis with the controller replaced: every move goes straight to its target."""

    def __init__(self, status=1 << 8):
        controller = xeryon.Xeryon("none")
        super().__init__(controller, "Z", xeryon.Stage.XLA_1250_3N)
        self.sent = []
        self.axis_data.update(EPOS=0, STAT=status)

    def sendCommand(self, command):
        self.sent.append(command)
        if command.startswith("DPOS="):
            self.target = int(command.split("=")[1])

    def setSetting(self, tag, value, fromSettingsFile=False, doNotSendThrough=False):
        super().setSetting(tag, value, fromSettingsFile, doNotSendThrough=True)
        if fromSettingsFile:
            value = self.applySettingMultipliers(tag, value)
            tag = "CFRQ" if tag == "MASS" else tag
        self.sent.append(f"{tag}={value}")

    def startLogging(self, increase_poli=True):
        pass

    def endLogging(self, convertTimeAndEpos=False):
        start, self.axis_data["EPOS"] = self.axis_data["EPOS"], self.target
        return {"EPOS": [start] + [self.target] * 9, "TIME": list(range(0, 100, 10))}


@pytest.fixture
def no_sleep(monkeypatch):
    monkeypatch.setattr(tuner_module.time, "sleep", lambda _s: None)


def test_run_tries_every_setting_and_stops_the_stage(no_sleep):
    axis = FakeAxis()
    results = SwitcherTuner(axis, 1.25).run([Setting(300, 75, 45), Setting(600, 150, 90)], 19, 80)
    assert [r["setting"] for r in results] == ["MASS=300 PROP=75 PRO2=45", "MASS=600 PROP=150 PRO2=90"]
    assert all(r["settle_ms"] == 0 and not r["faults"] for r in results)
    assert "CFRQ=10000" in axis.sent and "CFRQ=5000" in axis.sent  # MASS goes out as the control frequency
    assert {"DPOS=-15200", "DPOS=15200"} <= set(axis.sent)
    assert axis.sent[-4:] == ["CFRQ=10000", "PROP=75", "PRO2=45", "STOP=0"]


def test_a_fault_ends_the_run_and_stops_the_stage(no_sleep):
    axis = FakeAxis(status=1 << 8 | 1 << 16)
    results = SwitcherTuner(axis, 1.25).run([Setting(300, 75, 45), Setting(600, 150, 90)], 19, 80)
    assert len(results) == 1 and results[0]["faults"] == ["error limit"]
    assert axis.sent[-1] == "STOP=0"


def test_index_not_found_stops_the_stage(no_sleep, monkeypatch):
    monkeypatch.setattr(tuner_module, "INDEX_TIMEOUT_S", -1)
    axis = FakeAxis(status=0)
    with pytest.raises(RuntimeError, match="index not found"):
        SwitcherTuner(axis, 1.25).run([Setting(300, 75, 45)], 19, 80)
    assert axis.sent[-1] == "STOP=0" and not any(c.startswith("DPOS") for c in axis.sent)
