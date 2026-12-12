"""tools/sequencer_transport_check.py: the soak verdict (what spread of run times is healthy), and the check
lists themselves run against the simulated controllers."""

import time
import types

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
    """The Z list's waits, shortened. The checks keep their order and what they assert, with one exception:
    how much longer the long settle makes a run is host wall time, so the band it has to fall in is not
    asserted in a simulated list (test_the_settle_verdict tests it with numbers)."""
    monkeypatch.setattr(tool, "HOLD_S", 0.1)
    monkeypatch.setattr(tool, "LONG_EXPOSURE_US", 60_000)  # the long run: 24 frames, about 2 s
    monkeypatch.setattr(tool, "WHEEL_WAIT_S", 0.5)
    monkeypatch.setattr(tool, "STILL_S", 0.05)
    monkeypatch.setattr(tool, "SETTLE_BAND", (float("-inf"), float("inf")))


def _z_checker(z_step, real_controller=False, ready_line_unconnected=False):
    serial = tool.simulated_z_controller()
    mcu = microcontroller.Microcontroller(serial, reset_and_initialize=False)
    mcu.move_z_to_usteps(Z_START)
    mcu.wait_till_operation_is_completed(5)
    checker = tool.Checker(
        mcu,
        None,
        0,
        ready_line_unconnected,
        tool.CorruptionCounter(),
        stack_axis="z",
        z_step=z_step,
        wheel=tool.SimulatedWheelOperator(serial, z_step),
        real_controller=real_controller,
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
    # Stopped in the stack's first planes, not at its end 65 534 planes away. The bound is wide on purpose:
    # how many planes a simulated stack steps before the abort lands is the host's speed, not the tool's doing.
    assert 0 < abs(sim_z(serial) - Z_START) <= 16 * 400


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


def test_the_abort_check_fails_when_z_is_driven_straight_back_to_its_start(z_checker):
    """What firmware without the run-end hand-over does: the focus control drives a stopped Z back to the
    target it held before the run, in the same loop pass - long before the tool can read Z. Z is then on its
    start, at rest, and stays there: only where it SHOULD have stopped tells this from a clean stop."""
    checker, serial, mcu = z_checker
    real_abort = serial.sequencer.host_abort

    def abort_and_drive_z_back():
        real_abort()
        serial.z = Z_START  # host_abort() runs inside the simulator's command handling, which holds its lock

    serial.sequencer.host_abort = abort_and_drive_z_back

    assert not checker.run_all()
    names = failed(checker)
    assert len(names) == 1 and "TURN_OFF_ALL_PORTS" in names[0]
    assert "driven back" in [problem for name, ok, problem in checker.results if name == names[0]][0]


def test_the_abort_check_fails_when_z_moves_after_the_stop(z_checker):
    """A stopped Z that moves again later: back to its pre-run target, between the tool's reading of where
    the abort stopped it and its second reading."""
    checker, serial, mcu = z_checker
    real_abort, real_z = serial.sequencer.host_abort, checker.z
    readings_since_the_abort = []

    def abort():
        real_abort()
        readings_since_the_abort.append("aborted")

    def z_then_drive_back():
        value = real_z()
        if readings_since_the_abort == ["aborted"]:  # this is the tool's first reading of the stopped Z
            with serial._update_lock:
                serial.z = Z_START
        if readings_since_the_abort:
            readings_since_the_abort.append(value)
        return value

    serial.sequencer.host_abort = abort
    checker.z = z_then_drive_back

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


# --- checks that need a real controller: the simulator has no ready line, no wait timeout and no ramp ---
# Their verdicts are tested against a scripted run that ends the way such a controller would.


def script_failing_runs(serial, behave):
    """Every run of the simulated controller ends as `behave(program, stack_start, fail)` says, where
    fail(error, frames, z, then_z=None) ends it Failed with `frames` fired and Z on `z`, and on `then_z`
    straight after: a Z driven back once the run is over."""
    sequencer = serial.sequencer

    def timeline(program, stack_start, selected, run_id, cancel, abort):
        def fail(error, frames, z, then_z=None):
            with sequencer._lock:
                sequencer._frames_fired = frames
            with serial._update_lock:
                serial.z = z
            sequencer._fail(error, 0)
            if then_z is not None:
                with serial._update_lock:
                    serial.z = then_z
            sequencer._emit()

        behave(program, stack_start, fail)

    sequencer._run_timeline = timeline


@pytest.fixture
def real_checker(fast_bench):
    """A checker that believes it drives a real controller with nothing on the ready input, Z found."""
    checker, serial, mcu = _z_checker(16, real_controller=True, ready_line_unconnected=True)
    checker.z_start = Z_START
    yield checker, serial, mcu
    mcu.close()


def test_the_real_controller_checks_are_listed_only_for_a_real_controller(real_checker, z_checker):
    def names(checker):
        return [name for name, _ in checker.z_checks()]

    simulated, real = names(z_checker[0]), names(real_checker[0])
    assert not any("while Z is moving" in name or "READY_LINE_STUCK" in name for name in simulated)
    assert any("while Z is moving" in name for name in real)
    assert any("READY_LINE_STUCK" in name for name in real)


def test_a_stop_between_two_planes_that_holds_passes(real_checker):
    checker, serial, mcu = real_checker
    script_failing_runs(serial, lambda program, start, fail: fail(sp.SeqError.WAIT_TIMEOUT, 1, start + 7))
    assert checker.z_failure_mid_move_stops_z() == ""
    assert sim_z(serial) == Z_START  # moved back afterwards


def test_a_shorter_wait_timeout_is_tried_until_the_stop_lands_between_planes(real_checker):
    checker, serial, mcu = real_checker
    tried = []

    def arrives_within_2_ms(program, start, fail):
        tried.append(program.wait_timeout_us)
        arrived = program.wait_timeout_us >= 2000
        fail(sp.SeqError.WAIT_TIMEOUT, 1, start + (16 if arrived else 9))

    script_failing_runs(serial, arrives_within_2_ms)
    assert checker.z_failure_mid_move_stops_z() == ""
    assert tried == [8000, 4000, 2000, 1000]


def test_a_stop_mid_move_that_is_driven_back_fails(real_checker):
    checker, serial, mcu = real_checker
    script_failing_runs(serial, lambda program, start, fail: fail(sp.SeqError.WAIT_TIMEOUT, 1, start + 7, then_z=start))
    assert "driven back" in checker.z_failure_mid_move_stops_z()


def test_a_move_never_caught_between_planes_is_inconclusive_not_a_pass(real_checker):
    checker, serial, mcu = real_checker
    script_failing_runs(serial, lambda program, start, fail: fail(sp.SeqError.WAIT_TIMEOUT, 1, start + 16))
    assert "inconclusive" in checker.z_failure_mid_move_stops_z()


def _stuck_ready_line(idles_ready_when_active_high, then_z_of=None):
    """Nothing on the ready input: gated on the level it idles at the run fires one frame, steps to the
    second plane and fails READY_LINE_STUCK there; gated on the other level it fires nothing and times out."""

    def behave(program, start, fail):
        if program.cameras[0].ready_active_high == idles_ready_when_active_high:
            plane_1 = start + program.loop.dz
            fail(sp.SeqError.READY_LINE_STUCK, 1, plane_1, then_z=None if then_z_of is None else then_z_of(start))
        else:
            fail(sp.SeqError.WAIT_TIMEOUT, 0, start)

    return behave


@pytest.mark.parametrize("idles_ready_when_active_high", [True, False])
def test_a_stuck_ready_line_that_leaves_z_on_the_second_plane_passes(real_checker, idles_ready_when_active_high):
    checker, serial, mcu = real_checker
    script_failing_runs(serial, _stuck_ready_line(idles_ready_when_active_high))
    assert checker.z_ready_line_stuck_stops_z() == ""
    assert sim_z(serial) == Z_START


def test_a_stuck_ready_line_followed_by_a_drive_back_fails_and_says_so(real_checker):
    checker, serial, mcu = real_checker
    script_failing_runs(serial, _stuck_ready_line(True, then_z_of=lambda start: start))
    problem = checker.z_ready_line_stuck_stops_z()
    assert "driven back" in problem and "inconclusive" not in problem


def test_ctrl_c_during_a_run_stops_the_run(z_checker):
    """Someone who presses Ctrl-C while Z is stepping expects Z to stop."""
    checker, serial, mcu = z_checker
    real_run = mcu.seq_run
    runs = []

    def run_then_interrupt(stack_start, channel=None):
        real_run(stack_start, channel)
        runs.append(stack_start)
        if len(runs) == 8:  # the first run of the long program is on its way
            raise KeyboardInterrupt

    mcu.seq_run = run_then_interrupt
    with pytest.raises(KeyboardInterrupt):
        checker.run_all()

    assert not serial.sequencer.running()
    assert microcontroller.CMD_SET.TURN_OFF_ALL_PORTS in codes_after_last(serial, microcontroller.CMD_SET.SEQ_RUN)


def test_the_step_is_bounded_and_a_real_z_is_confirmed_first():
    # 8..64 usteps: below 8 the "stack no Z can travel" could fit inside +/-20 mm; above 64 a typing slip
    # (1600 for 16) would be millimetres of travel.
    for step in ("8", "-8", "64", "-64"):
        assert tool.parse_args(["--stack-axis", "z", "--z-step-usteps", step, "--simulated"]).z_step_usteps == int(step)
    for step in ("7", "-7", "65", "1600", "-1600"):
        with pytest.raises(SystemExit):
            tool.parse_args(["--stack-axis", "z", "--z-step-usteps", step, "--simulated"])
    assert tool.parse_args(["--stack-axis", "z"]).yes is False
    assert tool.parse_args(["--stack-axis", "z", "--yes"]).yes is True

    asked = []
    assert tool.confirm_z_travel(16, ask=lambda prompt: asked.append(prompt) or "move")
    assert "176" in asked[0]  # 11 steps of 16 usteps
    assert not tool.confirm_z_travel(16, ask=lambda prompt: "y")
    assert not tool.confirm_z_travel(16, ask=lambda prompt: "")


def test_a_real_z_run_that_is_not_confirmed_opens_no_port(monkeypatch, capsys):
    monkeypatch.setattr("builtins.input", lambda prompt: "no")
    monkeypatch.setattr(
        microcontroller, "get_microcontroller_serial_device", lambda **kwargs: pytest.fail("the port was opened")
    )
    assert tool.main(["--stack-axis", "z"]) == 1
    assert "Nothing was sent" in capsys.readouterr().out


# --- nothing in the list may hang on the host's clock --------------------------------------------------
# A check that waits a set time and then assumes where the run is fails on a slow host (a loaded CI runner,
# a busy bench PC) with a verdict that blames the controller.


def a_host_ten_times_slower(monkeypatch):
    """The tool's own waits take ten times as long; the simulated controller keeps its pace."""
    monkeypatch.setattr(tool, "time", types.SimpleNamespace(time=time.time, sleep=lambda s: time.sleep(10 * s)))


def test_the_simulated_wheel_turns_inside_the_run_however_slow_the_host_is(z_checker, monkeypatch):
    """The nudge that tests the lock-out has to land while the run is on. After the run the wheel moves Z
    again, as it should, and the check would blame the controller."""
    checker, serial, mcu = z_checker
    run_was_on = []
    real_wheel = type(serial).turn_focus_wheel

    def recording_wheel(self, ticks):
        run_was_on.append(self.sequencer.running())
        real_wheel(self, ticks)

    monkeypatch.setattr(type(serial), "turn_focus_wheel", recording_wheel)
    a_host_ten_times_slower(monkeypatch)
    mcu.seq_upload(checker.z_long())

    mcu.seq_run(Z_START)
    checker.wheel.turn_now("")
    mcu.wait_till_operation_is_completed(30)
    checker.wheel.stop_now("")

    assert run_was_on == [True]
    assert checker.wheel.confirm("")
    assert sim_z(serial) == Z_START  # dropped by the controller, and the run's return move ended on the start


def test_a_simulated_wheel_that_found_no_frame_to_turn_at_does_not_say_it_turned(z_checker, monkeypatch):
    checker, serial, mcu = z_checker
    monkeypatch.setattr(serial.sequencer, "running", lambda: True)  # a run in its last moments: no frame comes

    checker.wheel.turn_now("")
    checker.wheel.stop_now("")

    assert not checker.wheel.confirm("")  # the check then reports "inconclusive", not a pass
    assert serial.sequencer.on_hardware_trigger is None
    assert sim_z(serial) == Z_START


@pytest.fixture
def slow_frames(fast_bench, monkeypatch):
    """A long run whose frames come slowly, about 325 ms each: 0.4 s into it Z is still on the first plane."""
    monkeypatch.setattr(tool, "LONG_EXPOSURE_US", 300_000)
    checker, serial, mcu = _z_checker(16)
    checker.z_start = Z_START
    mcu.seq_upload(checker.z_long())
    yield checker, serial, mcu
    mcu.close()


THIRD_PLANE_FRAME = 5  # the long run's fifth frame is the first one on its third plane


def test_the_abort_is_sent_past_the_first_plane_however_slow_the_frames_are(slow_frames):
    """An abort sent a set time into the run can land before Z left the first plane, where a stop that holds
    and a Z driven back look the same ("inconclusive"). It is sent after a set number of frames instead."""
    checker, serial, mcu = slow_frames
    assert checker.z_turn_off_all_ports_mid_run() == ""
    assert THIRD_PLANE_FRAME <= mcu.seq_status.frames_fired < 24


def test_the_cancel_is_sent_after_the_same_number_of_frames(slow_frames):
    checker, serial, mcu = slow_frames
    assert checker.z_cancel_mid_run() == ""
    assert THIRD_PLANE_FRAME <= mcu.seq_status.frames_fired < 24


def test_a_refusal_that_arrives_after_the_window_is_still_a_refusal(z_checker):
    """The window bounds how long a stack that DID start may step before it is aborted. A refusal that was
    only slow to arrive is told from that by what the controller reports once it has been told to stop."""
    checker, serial, mcu = z_checker
    checker.z_start = Z_START
    real_wait = mcu.wait_till_operation_is_completed

    def the_answer_comes_late(timeout_s=5):
        if timeout_s == tool.REFUSAL_WINDOW_S:
            raise TimeoutError("no answer within the window")
        return real_wait(timeout_s)

    mcu.wait_till_operation_is_completed = the_answer_comes_late

    assert checker.check_z("the stack is refused", checker.z_unreachable_stack_is_refused), checker.results
    assert not checker.stopped
    assert sim_z(serial) == Z_START


def test_the_settle_verdict():
    # Six planes and the return move each wait 100 ms longer: 700 ms.
    assert tool.settle_verdict(slow_s=1.95, fast_s=1.25) == ""
    assert tool.settle_verdict(slow_s=1.80, fast_s=1.25) == ""  # 550 ms: the host's timing noise
    assert tool.settle_verdict(slow_s=2.20, fast_s=1.25) == ""  # 950 ms
    assert "added 50 ms" in tool.settle_verdict(slow_s=1.30, fast_s=1.25)  # the settle is not waited
    assert "added 1400 ms" in tool.settle_verdict(slow_s=2.65, fast_s=1.25)  # waited twice per plane
