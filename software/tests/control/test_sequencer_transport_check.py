"""tools/sequencer_transport_check.py: the soak verdict (what spread of run times is healthy), and the check
lists themselves run against the simulated controllers."""

import threading

import pytest

import control.sequencer_program as sp
from tools.sequencer_transport_check import soak_verdict


def runs(n, typical=385.0):
    return [typical + (i % 9) for i in range(n)]  # the ~10 ms spread the status-packet cadence gives


def test_a_tight_spread_is_healthy():
    assert soak_verdict(runs(200)) == ""


def test_one_slow_run_in_a_long_soak_is_the_host_not_the_controller():
    # Bench 2026-09-20, Windows, 24,000 runs: 379 / 385 / 597 ms. One ~200 ms hiccup in three hours
    # is OS scheduling or USB; failing the whole overnight soak on it would be noise.
    assert soak_verdict(runs(24_000) + [597.4]) == ""


def test_a_run_that_hangs_for_a_second_fails_even_once():
    problem = soak_verdict(runs(24_000) + [1600.0])
    assert "1600" in problem and "stalled" in problem


def test_frequent_slow_runs_fail():
    # 1 % of the runs 150 ms late is a pattern, not a hiccup
    problem = soak_verdict(runs(10_000) + [540.0] * 100)
    assert "100 of 10100" in problem


def test_a_short_soak_tolerates_a_single_slow_run():
    assert soak_verdict(runs(50) + [520.0]) == ""


# --- the check lists themselves, against the simulated controllers ------------------------------------
# These run the tool's real timeline (it sleeps to land a command mid-run), so they take seconds.

import control.microcontroller as microcontroller
import tools.sequencer_transport_check as tool


@pytest.fixture
def dac_checker():
    """The DAC (piezo) list against SimSerial, as `--stack-dac 6 --simulated` runs it."""
    mcu = microcontroller.Microcontroller(microcontroller.SimSerial(), reset_and_initialize=False)
    yield tool.Checker(mcu, 6, 0, False, tool.CorruptionCounter())
    mcu.close()


def test_the_dac_check_passes_against_the_simulator(dac_checker):
    assert dac_checker.run_all(), dac_checker.results
    assert [name for name, ok, _ in dac_checker.results if not ok] == []
    assert len(dac_checker.results) == 20


Z_START = 1000  # where the simulated stage stands when the tool finds it


@pytest.fixture
def fast_bench(monkeypatch):
    """The Z list's waits, shortened. The checks keep their order and what they assert."""
    monkeypatch.setattr(tool, "HOLD_S", 0.1)
    monkeypatch.setattr(tool, "LONG_EXPOSURE_US", 60_000)  # the long run: 24 frames, about 2 s
    monkeypatch.setattr(tool, "MID_RUN_S", 0.4)
    monkeypatch.setattr(tool, "WHEEL_WAIT_S", 0.5)
    monkeypatch.setattr(tool, "STILL_S", 0.05)


def _z_checker(z_step):
    serial = tool.simulated_z_controller()
    mcu = microcontroller.Microcontroller(serial, reset_and_initialize=False)
    mcu.move_z_to_usteps(Z_START)
    mcu.wait_till_operation_is_completed(5)
    checker = tool.Checker(
        mcu,
        None,
        0,
        False,
        tool.CorruptionCounter(),
        stack_axis="z",
        z_step=z_step,
        wheel=tool.SimulatedWheelOperator(serial, z_step),
    )
    return checker, serial, mcu


@pytest.fixture
def z_checker(fast_bench):
    """The Z list against the firmware simulator, as `--stack-axis z --simulated` runs it."""
    checker, serial, mcu = _z_checker(16)
    yield checker, serial, mcu
    mcu.close()


def failed(checker):
    return [name for name, ok, _ in checker.results if not ok]


def codes_after_last(serial, code):
    """The command codes the simulated controller received after the last `code`."""
    log = list(serial.command_log)
    return log[len(log) - log[::-1].index(code) :]


def sim_z(serial):
    with serial._update_lock:
        return serial.z


def test_the_z_check_passes_against_the_simulator(z_checker):
    checker, serial, mcu = z_checker
    assert checker.run_all(), checker.results
    assert failed(checker) == []
    assert not checker.stopped
    assert not any("READY_LINE_STUCK" in name for name, _, _ in checker.results)  # a real-controller check
    assert len(checker.results) == 17
    assert sim_z(serial) == Z_START  # left where it was found
    assert microcontroller.CMD_SET.SET_LIM not in serial.command_log  # the tool changes no limit


def test_the_limit_check_fails_and_aborts_when_the_controller_starts_the_stack(z_checker, monkeypatch):
    """A controller without the range check would start a ~98 mm stack. The tool must see that within a
    fraction of a second, abort it and run nothing more."""
    checker, serial, mcu = z_checker
    monkeypatch.setattr(sp.SequencerProgram, "check_stack_range", lambda self, *args, **kwargs: None)

    assert not checker.run_all()

    name, ok, problem = checker.results[-1]
    assert "no Z can travel" in name and not ok and "STARTED" in problem
    assert checker.stopped
    after_run = codes_after_last(serial, microcontroller.CMD_SET.SEQ_RUN)
    assert microcontroller.CMD_SET.TURN_OFF_ALL_PORTS in after_run
    assert microcontroller.CMD_SET.SEQ_RUN not in codes_after_last(serial, microcontroller.CMD_SET.TURN_OFF_ALL_PORTS)
    assert abs(sim_z(serial) - Z_START) <= 16 * 10  # stopped within the first planes


def test_the_wheel_check_fails_when_the_wheel_moves_z_during_a_run(z_checker, monkeypatch):
    checker, serial, mcu = z_checker

    def wheel_that_ignores_the_run(self, ticks):
        with self._update_lock:
            self.z += ticks

    monkeypatch.setattr(type(serial), "turn_focus_wheel", wheel_that_ignores_the_run)

    assert not checker.run_all()
    names = failed(checker)
    assert len(names) == 1 and "during the long run" in names[0]
    assert not checker.stopped  # the run's return move put Z back: the list went on


def test_the_wheel_check_fails_when_the_wheel_moves_nothing_outside_a_run(z_checker):
    """A wheel that moves nothing outside a run (locked, routed to the host, unplugged) proves nothing by
    moving nothing during one: the positive control fails and the check it guards is not run."""
    checker, serial, mcu = z_checker
    serial.panel_locked = True

    assert not checker.run_all()
    names = failed(checker)
    assert len(names) == 2
    assert "outside a run" in names[0] and "during the long run" in names[1]
    assert "not run" in [problem for name, ok, problem in checker.results if name == names[1]][0]
    assert not checker.stopped


def test_the_abort_check_fails_when_z_moves_after_the_stop(z_checker, monkeypatch):
    """What the firmware did before the run-end hand-over: a stopped Z driven back to its pre-run target."""
    checker, serial, mcu = z_checker
    monkeypatch.setattr(tool, "HOLD_S", 0.6)
    real_abort = serial.sequencer.host_abort

    def abort_then_drive_z_back():
        real_abort()

        def back():
            with serial._update_lock:
                serial.z = Z_START

        threading.Timer(0.3, back).start()  # after the tool's first reading, before its second

    serial.sequencer.host_abort = abort_then_drive_z_back

    assert not checker.run_all()
    names = failed(checker)
    assert len(names) == 1 and "TURN_OFF_ALL_PORTS" in names[0]
    assert "moved after the stop" in [problem for name, ok, problem in checker.results if name == names[0]][0]


def test_no_run_follows_a_check_that_lost_z(z_checker, monkeypatch):
    checker, serial, mcu = z_checker
    real_move = mcu.move_z_to_usteps
    monkeypatch.setattr(mcu, "move_z_to_usteps", lambda usteps: real_move(usteps + 3))  # the move back misses

    assert not checker.run_all()

    assert checker.stopped
    assert str(Z_START + 3) in checker.results[-1][2]
    assert microcontroller.CMD_SET.SEQ_RUN not in codes_after_last(serial, microcontroller.CMD_SET.MOVETO_Z)
    assert len(checker.results) == 5


def test_a_controller_that_refuses_a_stepper_stack_on_z_stops_the_list(z_checker, monkeypatch):
    """Sequencer firmware from before the Z binding refuses the upload: nothing may be run on it."""
    checker, serial, mcu = z_checker
    sequencer = serial.sequencer
    monkeypatch.setattr(
        sequencer, "_seq_commit", lambda length, crc: sequencer._refuse(sp.SeqError.BAD_STACK_AXIS, 2, "old firmware")
    )

    assert not checker.run_all()
    assert checker.stopped
    assert microcontroller.CMD_SET.SEQ_RUN not in serial.command_log
    assert sim_z(serial) == Z_START


def test_a_negative_step_runs_the_same_list_downward(fast_bench):
    checker, serial, mcu = _z_checker(-16)
    serial.sequencer.events = events = []
    try:
        assert checker.run_all(), checker.results
    finally:
        mcu.close()
    targets = [value for what, value in events if what == "move"]
    assert max(targets) == Z_START  # no plane above where the stage stood
    assert min(targets) == Z_START - 16 * 11  # the long program's last plane
    assert sim_z(serial) == Z_START


def test_z_mode_does_not_ask_for_a_stack_dac():
    args = tool.parse_args(["--stack-axis", "z", "--simulated"])
    assert (args.stack_axis, args.stack_dac, args.z_step_usteps, args.wheel) == ("z", None, 16, False)
    assert tool.parse_args(["--stack-axis", "z", "--z-step-usteps", "-16", "--wheel"]).z_step_usteps == -16
    assert tool.parse_args(["--stack-dac", "6", "--simulated"]).stack_axis == "dac"  # as before
    for bad in (
        ["--simulated"],
        ["--stack-axis", "z", "--stack-dac", "6"],
        ["--stack-axis", "z", "--z-step-usteps", "0"],
    ):
        with pytest.raises(SystemExit):
            tool.parse_args(bad)
