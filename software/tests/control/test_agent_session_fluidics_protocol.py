"""An agent session while a fluidics protocol run is paused between two steps: the agent can get the control then,
and while it has it (agent, stopping) nothing resumes, aborts or otherwise advances the run."""

import threading
from types import SimpleNamespace

import pytest

from control.core.agent_session import REFUSAL_AGENT_DRIVES, REFUSAL_STOPPING, AgentSession, SessionState
from control.core.fluidics_protocol.events import HoldAction, RunnerState
from control.core.fluidics_protocol.runner import RunControlRefused
from tests.control.core.fluidics_protocol.fakes import FakeFluidicsPort, wait_until
from tests.control.core.fluidics_protocol.test_runner import _held, _runner
from tests.control.test_agent_session_protection import begin, protected, rig, take_over_and_wait  # noqa: F401
from tests.control.widgets_fluidics.test_protocol_widget import quiet_dialogs, widget  # noqa: F401

RUN_CONTROLS = {
    "resume": lambda runner: runner.resume(),
    "pause": lambda runner: runner.pause(),
    "abort_step": lambda runner: runner.abort_step(),
    "abort_run": lambda runner: runner.abort_run(),
    "hold_action": lambda runner: runner.hold_action(HoldAction.SKIP),
}


def _pause_after_imaging(runner, imaging):
    """Pause the run during its imaging step: it parks at the boundary after it, before the next fluidics step."""
    imaging.script.append("hold")
    runner.start()
    assert wait_until(lambda: len(imaging.handles) == 1)
    runner.pause()
    imaging.handles[0].release()
    assert wait_until(lambda: runner.paused_between_steps)


# --- the session ---


def test_the_controls_that_the_shield_does_not_cover_are_refused_while_the_agent_has_the_control():
    session = AgentSession()
    assert session.control_refusal() is None
    session.begin()
    assert session.control_refusal() == REFUSAL_AGENT_DRIVES
    session.request_stop(SessionState.HUMAN, "take over")
    assert session.control_refusal() == REFUSAL_STOPPING
    session.finish_stop(snapshot=None)
    assert session.control_refusal() is None  # the human drives
    session.end()
    assert session.control_refusal() is None


# --- the runner ---


def test_paused_between_steps_only_at_a_step_boundary(tmp_path):
    runner, fluidics, imaging, _ = _runner(tmp_path)
    imaging.script.append("hold")
    runner.start()
    assert wait_until(lambda: len(imaging.handles) == 1)
    assert not runner.paused_between_steps  # running: imaging
    runner.pause()
    assert runner.state is RunnerState.RUNNING and not runner.paused_between_steps  # parks after the imaging step
    imaging.handles[0].release()
    assert wait_until(lambda: runner.paused_between_steps)
    assert runner.state is RunnerState.PAUSED

    runner.resume()
    assert not runner.paused_between_steps  # a resume is asked: it is on its way
    assert runner.wait(10) and runner.outcome == "finished"
    assert not runner.paused_between_steps


def test_a_pause_part_way_through_a_fluidics_step_is_not_between_steps(tmp_path):
    runner, fluidics, imaging, _ = _runner(tmp_path, fluidics=FakeFluidicsPort(script=[("hold",)]))
    runner.start()
    assert wait_until(lambda: len(fluidics.starts) == 1)
    runner.pause()
    assert wait_until(lambda: runner.state is RunnerState.PAUSED)
    assert not runner.paused_between_steps  # the fluidics sequence is paused at one of its own gates
    runner.abort_run()
    assert runner.wait(10)


def test_a_held_run_is_not_paused_between_steps(tmp_path):
    runner, *_ = _runner(tmp_path, fluidics=FakeFluidicsPort(script=[("failed", 0, "boom")]))
    runner.start()
    assert _held(runner)
    assert not runner.paused_between_steps
    runner.abort_run()
    assert runner.wait(10)


@pytest.mark.parametrize("control", sorted(RUN_CONTROLS))
def test_every_control_of_a_paused_run_is_refused_while_the_blocker_says_so(tmp_path, control):
    runner, fluidics, imaging, run_dir = _runner(tmp_path)
    reason = [REFUSAL_AGENT_DRIVES]
    runner.set_control_blocker(lambda: reason[0])
    reason[0] = None
    _pause_after_imaging(runner, imaging)
    cursor, starts = runner.manifest.cursor, len(fluidics.starts)
    reason[0] = REFUSAL_AGENT_DRIVES

    with pytest.raises(RunControlRefused, match=f"protocol run: {REFUSAL_AGENT_DRIVES}"):
        RUN_CONTROLS[control](runner)
    assert not wait_until(lambda: not runner.paused_between_steps, timeout=0.3)
    assert runner.manifest.cursor == cursor and len(fluidics.starts) == starts  # nothing advanced

    reason[0] = None  # the session ended: the run is as it was, and resumes as usual
    assert runner.paused_between_steps
    runner.resume()
    assert runner.wait(10) and runner.outcome == "finished" and len(fluidics.starts) == starts + 1


def test_a_resume_that_goes_around_resume_leaves_the_run_paused(tmp_path):
    """A request set some other way (or just before the blocker began) is dropped at the pause gate: after the
    session the run is still paused, as it was."""
    runner, fluidics, imaging, _ = _runner(tmp_path)
    reason = [None]
    runner.set_control_blocker(lambda: reason[0])
    _pause_after_imaging(runner, imaging)
    starts = len(fluidics.starts)
    reason[0] = REFUSAL_STOPPING

    runner._resume_requested.set()
    runner._abort_run_requested.set()
    assert wait_until(lambda: runner.paused_between_steps)
    reason[0] = None
    assert not wait_until(lambda: runner.state is not RunnerState.PAUSED, timeout=0.3)
    assert len(fluidics.starts) == starts
    runner.resume()
    assert runner.wait(10) and runner.outcome == "finished"


# --- the protocol widget and the session ---


def _session_rig(rig, widget):  # noqa: F811
    """The protection rig, with the protocol widget's refusal as the session blocker and the session's refusal as
    the run's control blocker, as the GUI wires them."""
    w, fluidics, imaging, _ = widget
    rig.session.set_blocker(w.agent_session_refusal)
    w.run_control_blocker = rig.session.control_refusal
    return w, fluidics, imaging


def _start_paused_after_imaging(w, imaging):
    imaging.script.append("hold")
    w.start_run()
    assert wait_until(lambda: len(imaging.handles) == 1)
    w.runner.pause()
    imaging.handles[0].release()
    assert wait_until(lambda: w.runner.paused_between_steps)


def test_the_widget_says_why_a_run_keeps_the_agent_out(qtbot, widget):  # noqa: F811
    w, fluidics, imaging, _ = widget
    assert w.agent_session_refusal() is None  # no run
    w.set_fluidics_port(FakeFluidicsPort(script=[("hold",)]))
    w.start_run()
    assert wait_until(lambda: len(w.fluidics_port.starts) == 1)
    assert w.agent_session_refusal() == "a fluidics protocol is running"
    w.runner.pause()
    assert wait_until(lambda: w.runner.state is RunnerState.PAUSED)
    assert w.agent_session_refusal() == "a fluidics protocol run is paused part way through a fluidics step"
    w.runner.abort_run()
    assert wait_until(lambda: w.runner.state is RunnerState.ENDED)
    assert w.agent_session_refusal() is None


def test_a_resume_on_its_way_at_a_step_boundary_is_not_called_a_pause_part_way_through_a_step(
    qtbot, widget
):  # noqa: F811
    w, fluidics, imaging, _ = widget
    seen_by_runner, go_on = threading.Event(), threading.Event()

    def blocker():  # holds the runner thread at the moment it has seen the resume and has not yet acted on it
        if threading.current_thread() is not threading.main_thread():
            seen_by_runner.set()
            go_on.wait(5)
        return None

    w.run_control_blocker = blocker
    _start_paused_after_imaging(w, imaging)
    w.runner.resume()
    assert seen_by_runner.wait(5)
    assert w.runner.state is RunnerState.PAUSED and not w.runner.paused_between_steps
    assert w.agent_session_refusal() == "a fluidics protocol is running"
    go_on.set()
    assert wait_until(lambda: w.runner.outcome == "finished", timeout=15)


def test_a_launched_run_that_still_opens_its_folder_keeps_the_agent_out(qtbot, widget):  # noqa: F811
    w, *_ = widget
    w.runner = SimpleNamespace(state=RunnerState.IDLE, outcome=None, paused_between_steps=False)
    assert w.agent_session_refusal() == "a fluidics protocol is running"


def test_the_widget_keeps_the_agent_out_of_a_held_run(qtbot, widget):  # noqa: F811
    w, fluidics, imaging, _ = widget
    w.set_fluidics_port(FakeFluidicsPort(script=[("failed", 0, "boom")]))
    w.start_run()
    assert _held(w.runner)
    assert w.agent_session_refusal() == "a fluidics protocol run is held"
    w.runner.abort_run()
    assert wait_until(lambda: w.runner.outcome is not None)


def test_begin_while_paused_between_steps_and_not_while_running(qtbot, rig, widget):  # noqa: F811
    w, fluidics, imaging = _session_rig(rig, widget)
    imaging.script.append("hold")
    w.start_run()
    assert wait_until(lambda: len(imaging.handles) == 1)
    assert rig.protection.transition("begin") == "a fluidics protocol is running"
    assert rig.session.state is SessionState.NONE and not protected(rig)

    w._pause_clicked()  # "Pause after imaging"
    imaging.handles[0].release()
    assert wait_until(lambda: w.runner.paused_between_steps)
    begin(rig)
    assert protected(rig)

    # While the agent drives: no path advances the run, the buttons neither
    for control in RUN_CONTROLS.values():
        with pytest.raises(RunControlRefused):
            control(w.runner)
    w._pause_clicked()  # "Resume"
    w._abort_step_clicked()
    w._abort_run_clicked()
    assert not wait_until(lambda: not w.runner.paused_between_steps, timeout=0.3)

    # The end of the session leaves the run paused, as it was; then it resumes as usual
    rig.session.end()
    qtbot.waitUntil(lambda: rig.session.state is SessionState.NONE, timeout=2000)
    assert w.runner.paused_between_steps and len(fluidics.starts) == 1
    w._pause_clicked()  # "Resume"
    assert wait_until(lambda: w.runner.outcome == "finished", timeout=15)


def test_a_take_over_aborts_the_agents_acquisition_and_the_run_stays_paused(qtbot, rig, widget):  # noqa: F811
    w, fluidics, imaging = _session_rig(rig, widget)
    _start_paused_after_imaging(w, imaging)
    begin(rig)
    rig.mpc.running = True  # the agent's acquisition (a retake into its own folder)

    take_over_and_wait(rig, qtbot)
    assert not rig.mpc.running  # the stop sequence asked it to abort
    assert w.runner.paused_between_steps and w.runner.state is RunnerState.PAUSED and len(fluidics.starts) == 1
    rig.session.end()
    qtbot.waitUntil(lambda: rig.session.state is SessionState.NONE, timeout=2000)
    w.runner.resume()
    assert wait_until(lambda: w.runner.outcome == "finished", timeout=15)


def test_hand_back_needs_the_run_still_paused_between_steps(qtbot, rig, widget):  # noqa: F811
    w, fluidics, imaging = _session_rig(rig, widget)
    fluidics = FakeFluidicsPort(script=[("finished",), ("hold",)])
    w.set_fluidics_port(fluidics)
    _start_paused_after_imaging(w, imaging)
    begin(rig)
    take_over_and_wait(rig, qtbot)

    w.runner.resume()  # the human drives: the run's controls work as usual
    assert wait_until(lambda: len(fluidics.starts) == 2)  # the next fluidics step runs
    assert rig.protection.transition("hand_back") == "a fluidics protocol is running"
    assert rig.session.state is SessionState.HUMAN and not protected(rig)

    fluidics.tickets[1].release()
    assert wait_until(lambda: w.runner.state is RunnerState.ENDED, timeout=15) and w.runner.outcome == "finished"
    assert rig.protection.transition("hand_back") is None  # no active run any more
    assert rig.session.state is SessionState.AGENT
    rig.session.end()


def test_hand_back_while_the_run_is_paused_between_steps(qtbot, rig, widget):  # noqa: F811
    w, fluidics, imaging = _session_rig(rig, widget)
    _start_paused_after_imaging(w, imaging)
    begin(rig)
    take_over_and_wait(rig, qtbot)
    assert rig.protection.transition("hand_back") is None
    assert rig.session.state is SessionState.AGENT and w.runner.paused_between_steps
    with pytest.raises(RunControlRefused):
        w.runner.resume()
    rig.session.end()
    qtbot.waitUntil(lambda: rig.session.state is SessionState.NONE, timeout=2000)
    w.runner.resume()
    assert wait_until(lambda: w.runner.outcome == "finished", timeout=15)
