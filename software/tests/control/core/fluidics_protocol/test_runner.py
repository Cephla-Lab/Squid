import json
import os
import time
from types import SimpleNamespace

import pytest

from control.core.fluidics_protocol import manifest as manifest_io
from control.core.fluidics_protocol.events import HoldAction, RunnerState
from control.core.fluidics_protocol.resolve import resolve_protocol
from control.core.fluidics_protocol.runner import ProtocolRunner
from control.models.fluidics_protocol import ProtocolFile, expand_rounds
from control.models.fluidics_run import TecState
from tests.control.core.fluidics_protocol.fakes import FakeFluidicsPort, FakeImagingPort, wait_until

SETTINGS = {"channels": ["A"], "z_stack": {"nz": 1}}
COORDS = {"regions": [{"name": "A1", "fovs": [[1.0, 2.0, 3.0]]}]}


def _protocol(rounds=1):
    p = ProtocolFile(
        name="demo",
        imaging={"settings": {"cur": SETTINGS}, "coordinates": {"cur": COORDS}},
        sequences=[
            {
                "type": "priming",
                "round": "setup",
                "name": "prime",
                "fluidic_port": 25,
                "flow_rate": 5000,
                "volume": 800,
            },
            {
                "type": "flow_reagent",
                "round": "R01",
                "name": "probe",
                "fluidic_port": 1,
                "flow_rate": 2000,
                "volume": 500,
            },
            {
                "type": "flow_reagent",
                "round": "R01",
                "name": "wash",
                "fluidic_port": 25,
                "flow_rate": 5000,
                "volume": 1000,
            },
            {
                "type": "imaging",
                "round": "R01",
                "name": "image",
                "folder": "image",
                "settings": "cur",
                "coordinates": "cur",
            },
            {
                "type": "flow_reagent",
                "round": "R01",
                "name": "cleave",
                "fluidic_port": 26,
                "flow_rate": 5000,
                "volume": 2000,
            },
        ],
    )
    if rounds > 1:
        p = expand_rounds(p, "R01", rounds - 1, port_row_name="probe", ports=list(range(2, rounds + 1)))
    return p


def _runner(tmp_path, fluidics=None, imaging=None, rounds=1, events=None):
    fluidics = fluidics or FakeFluidicsPort()
    imaging = imaging or FakeImagingPort()
    resolved = resolve_protocol(_protocol(rounds), tmp_path, fluidics=fluidics)
    run_dir = manifest_io.create_run_dir(tmp_path, "liver")
    listener = events.append if events is not None else None
    runner = ProtocolRunner(resolved, run_dir, imaging, fluidics, run_name="liver", listener=listener, poll_s=0.01)
    return runner, fluidics, imaging, run_dir


def _held(runner, attempt=None):
    def held():
        # Read the hold once, and before the state: after a hold is acted on the runner clears it while the
        # state is still HELD, until the manifest is written.
        hold = runner.hold
        return runner.state == RunnerState.HELD and hold is not None and attempt in (None, hold.attempt)

    return wait_until(held)


def test_happy_path_runs_every_step_and_leaves_the_documented_run_folder(tmp_path):
    events = []
    runner, fluidics, imaging, run_dir = _runner(tmp_path, events=events)

    runner.start()
    assert runner.wait(10)

    assert runner.state == RunnerState.ENDED and runner.outcome == "finished"
    assert (run_dir / "protocol.yaml").exists() and (run_dir / "run_manifest.json").exists()
    assert (run_dir / "run.log").exists()
    assert (run_dir / "R01_image" / "protocol_step.json").exists()
    man = manifest_io.read_manifest(run_dir)
    assert man.status == "finished" and man.protocol_sha256 == manifest_io.sha256_of_file(run_dir / "protocol.yaml")
    assert [s.kind for s in man.steps] == ["fluidics", "fluidics", "imaging", "fluidics"]
    assert [s.attempts[0].outcome for s in man.steps] == ["finished", "finished", "completed", "finished"]
    assert man.steps[0].attempts[0].reagent_used_ul == {"1": 500.0} and man.steps[2].attempts[0].images == 7
    assert len(fluidics.starts) == 3 and imaging.requests[0].protocol["round"] == "R01"
    assert imaging.requests[0].settings.channels == ["A"] and imaging.requests[0].coordinates.fov_count == 1
    kinds = [type(e).__name__ for e in events]
    assert kinds[0] == "StateChanged" and kinds[-1] == "RunFinished" and kinds.count("StepStarted") == 4


def test_progress_fraction_prices_elapsed_over_the_estimate(tmp_path):
    # the snapshot owns "how far through the run" so it's testable without the GUI: elapsed over
    # the rough total estimate, held just under full until the run ends, None when there's no estimate.
    runner, *_ = _runner(tmp_path)
    runner._resolved = SimpleNamespace(total_estimate_s=200.0)
    runner._state = RunnerState.RUNNING
    assert runner._progress_fraction(0.0) == 0.0
    assert runner._progress_fraction(100.0) == 0.5
    assert runner._progress_fraction(1000.0) == 0.99  # capped until the run actually ends
    runner._state = RunnerState.ENDED
    assert runner._progress_fraction(0.0) == 1.0
    runner._resolved = SimpleNamespace(total_estimate_s=None)  # an unpriced plan
    runner._state = RunnerState.RUNNING
    assert runner._progress_fraction(50.0) is None


def test_24_rounds_complete_in_seconds(tmp_path):
    runner, fluidics, imaging, run_dir = _runner(tmp_path, rounds=24)
    runner.start()
    assert runner.wait(20)
    assert runner.outcome == "finished"
    folders = sorted(p.name for p in run_dir.iterdir() if p.name.endswith("_image"))
    assert folders == [f"R{n:02d}_image" for n in range(1, 25)]
    assert fluidics.starts[3]["rows"][0]["fluidic_port"] == 2  # R02's probe port
    assert all(row["round"] == "R02" for row in fluidics.starts[3]["rows"])  # round passes through


def test_abort_step_during_fluidics_holds_and_resume_runs_the_plan_tail(tmp_path):
    fluidics = FakeFluidicsPort(script=[("finished",), ("hold",), ("finished",)])
    runner, fluidics, imaging, run_dir = _runner(tmp_path, fluidics=fluidics)
    runner.start()
    assert wait_until(lambda: len(fluidics.starts) == 2)

    assert wait_until(lambda: manifest_io.read_manifest(run_dir).cursor.sequence == 1)  # 2nd sequence in flight

    runner.abort_step()
    assert _held(runner)
    hold = runner.hold
    assert hold.kind == "fluidics" and hold.reason == "stopped" and hold.resume_position == 1 and hold.can_resume
    assert manifest_io.read_manifest(run_dir).status == "held"

    runner.hold_action(HoldAction.RESUME)
    assert runner.wait(10) and runner.outcome == "finished"
    assert len(fluidics.starts[2]["plan"]) == 1  # tail from position 1 of the 2-row step
    man = manifest_io.read_manifest(run_dir)
    assert [a.outcome for a in man.steps[1].attempts] == ["stopped", "finished"]


def test_fluidics_failure_offers_restart_skip_and_end(tmp_path):
    fluidics = FakeFluidicsPort(
        script=[("failed", 0, "Flow fault on syringe_draw"), ("failed", 0, "again"), ("finished",)]
    )
    runner, fluidics, imaging, run_dir = _runner(tmp_path, fluidics=fluidics)
    runner.start()
    assert _held(runner)
    assert runner.hold.reason == "failed" and "Flow fault" in runner.hold.message

    runner.hold_action(HoldAction.RESTART)
    assert _held(runner, attempt=2)
    assert len(fluidics.starts[1]["plan"]) == 1  # full plan again

    runner.hold_action(HoldAction.SKIP)
    assert runner.wait(10) and runner.outcome == "finished"
    man = manifest_io.read_manifest(run_dir)
    assert man.steps[0].skipped is True and len(man.steps[0].attempts) == 2
    assert len(fluidics.starts) == 4  # setup x2 (failed twice), R01, cleave


def test_end_run_from_hold_stops_the_run(tmp_path):
    fluidics = FakeFluidicsPort(script=[("failed", 0, "boom")])
    runner, fluidics, imaging, run_dir = _runner(tmp_path, fluidics=fluidics)
    runner.start()
    assert _held(runner)
    runner.hold_action(HoldAction.END)
    assert runner.wait(10)
    assert runner.outcome == "stopped" and manifest_io.read_manifest(run_dir).status == "stopped"
    assert imaging.requests == []


def test_imaging_abort_writes_the_marker_and_restart_uses_attempt2(tmp_path):
    imaging = FakeImagingPort(script=["hold", "completed"])
    runner, fluidics, imaging, run_dir = _runner(tmp_path, imaging=imaging)
    runner.start()
    assert wait_until(lambda: len(imaging.requests) == 1)

    runner.abort_step()
    assert _held(runner)
    assert runner.hold.kind == "imaging" and runner.hold.reason == "user_abort" and not runner.hold.can_resume
    assert json.loads((run_dir / "R01_image" / "aborted.json").read_text())["reason"] == "user_abort"
    assert fluidics.make_safe_calls == 1

    runner.hold_action(HoldAction.RESTART)
    assert runner.wait(10) and runner.outcome == "finished"
    assert imaging.requests[1].folder == "R01_image_attempt2" and (run_dir / "R01_image_attempt2").is_dir()
    man = manifest_io.read_manifest(run_dir)
    assert [a.folder for a in man.steps[2].attempts] == ["R01_image", "R01_image_attempt2"]
    assert [a.outcome for a in man.steps[2].attempts] == ["user_abort", "completed"]


def test_imaging_failed_to_start_holds(tmp_path):
    imaging = FakeImagingPort(script=["raise", "completed"])
    runner, fluidics, imaging, run_dir = _runner(tmp_path, imaging=imaging)
    runner.start()
    assert _held(runner)
    assert runner.hold.reason == "failed_to_start" and "Laser AF" in runner.hold.message
    runner.hold_action(HoldAction.RESTART)
    assert runner.wait(10) and runner.outcome == "finished"
    assert imaging.requests[1].folder == "R01_image_attempt2"  # every attempt gets its own folder name


def test_completed_with_errors_holds_and_accept_continues(tmp_path):
    imaging = FakeImagingPort(script=["completed_with_errors"])
    runner, fluidics, imaging, run_dir = _runner(tmp_path, imaging=imaging)
    runner.start()
    assert _held(runner)
    assert runner.hold.reason == "completed_with_errors" and runner.hold.can_accept
    runner.hold_action(HoldAction.ACCEPT)
    assert runner.wait(10) and runner.outcome == "finished"
    assert len(imaging.requests) == 1


def test_pause_during_fluidics_reaches_paused_and_resume_continues(tmp_path):
    fluidics = FakeFluidicsPort(script=[("hold",)])
    runner, fluidics, imaging, run_dir = _runner(tmp_path, fluidics=fluidics)
    runner.start()
    assert wait_until(lambda: len(fluidics.starts) == 1)

    runner.pause()
    assert wait_until(lambda: runner.state == RunnerState.PAUSED)
    assert manifest_io.read_manifest(run_dir).status == "paused"

    runner.resume()
    assert runner.wait(10) and runner.outcome == "finished"


def test_pause_during_imaging_parks_at_the_boundary(tmp_path):
    imaging = FakeImagingPort(script=["hold"])
    runner, fluidics, imaging, run_dir = _runner(tmp_path, imaging=imaging)
    runner.start()
    assert wait_until(lambda: len(imaging.requests) == 1)

    runner.pause()
    assert runner.state == RunnerState.RUNNING  # no engine pause during imaging
    imaging.handles[0].release()
    assert wait_until(lambda: runner.state == RunnerState.PAUSED)
    assert len(fluidics.starts) == 2  # the cleave step has not started
    boundary = manifest_io.read_manifest(run_dir)
    assert boundary.cursor.step == 3 and boundary.cursor.attempt == 0  # the finished step is not offered for resume

    runner.resume()
    assert runner.wait(10) and runner.outcome == "finished" and len(fluidics.starts) == 3


def test_abort_run_during_fluidics_ends_without_a_hold(tmp_path):
    fluidics = FakeFluidicsPort(script=[("hold",)])
    runner, fluidics, imaging, run_dir = _runner(tmp_path, fluidics=fluidics)
    runner.start()
    assert wait_until(lambda: len(fluidics.starts) == 1)
    runner.abort_run()
    assert runner.wait(10)
    assert runner.outcome == "stopped" and runner.hold is None
    assert manifest_io.read_manifest(run_dir).steps[0].attempts[0].outcome == "stopped"


def test_restore_tec_on_resume(tmp_path):
    tec = TecState(targets=[37.0, 37.0], output_enabled=[True, True])
    fluidics = FakeFluidicsPort(script=[("failed", 0, "temperature timeout")], tec=tec)
    runner, fluidics, imaging, run_dir = _runner(tmp_path, fluidics=fluidics)
    runner.start()
    assert _held(runner)
    assert runner.hold.tec_before == tec
    runner.hold_action(HoldAction.RESTART, restore_tec=True)
    assert runner.wait(10) and fluidics.restored == [tec]


def test_crash_recovery_starts_held_at_the_cursor_and_resumes_the_tail(tmp_path):
    # A first run "crashes" mid-R01 fluidics: reproduce its manifest with a dead pid.
    runner, fluidics, imaging, run_dir = _runner(tmp_path)
    runner.start()
    assert runner.wait(10)
    crashed = manifest_io.read_manifest(run_dir)
    crashed.status = "running"
    crashed.pid = 2**22 - 7
    crashed.cursor.step, crashed.cursor.attempt, crashed.cursor.sequence = 1, 1, 1
    crashed.steps[1].attempts[0].outcome = None
    manifest_io.write_manifest(run_dir, crashed)
    assert [os.path.basename(x.run_dir) for x in manifest_io.find_unfinished_runs(tmp_path)] == [run_dir.name]

    fluidics2, imaging2 = FakeFluidicsPort(), FakeImagingPort()
    resolved = resolve_protocol(_protocol(), tmp_path, fluidics=fluidics2)
    os.rename(run_dir / "R01_image", run_dir / "R01_image_old")  # the imaging step re-runs into R01_image
    recovered = ProtocolRunner(resolved, run_dir, imaging2, fluidics2, run_name="liver", manifest=crashed, poll_s=0.01)
    reopened_at = time.time()
    recovered.start()
    assert _held(recovered)
    assert recovered.hold.reason == "recovered" and recovered.hold.step_index == 1
    assert recovered.snapshot().held_at >= reopened_at  # it was running when it crashed: held from the reopening
    assert recovered.hold.resume_position == 1 and recovered.hold.can_resume
    assert fluidics2.make_safe_calls == 1

    recovered.hold_action(HoldAction.RESUME)
    assert recovered.wait(10) and recovered.outcome == "finished"
    assert len(fluidics2.starts[0]["plan"]) == 1  # tail from sequence 1 of the 2-row R01 step
    man = manifest_io.read_manifest(run_dir)
    assert man.status == "finished" and man.steps[0].attempts[0].outcome == "finished"  # untouched history
    assert man.steps[1].attempts[0].outcome == "error" and man.steps[1].attempts[1].outcome == "finished"
    assert len(imaging2.requests) == 1 and len(fluidics2.starts) == 2


def _crashed_after_a_full_run(tmp_path):
    """A run that finished every step, its manifest rewritten as an unfinished one (dead pid, status running)."""
    runner, fluidics, imaging, run_dir = _runner(tmp_path)
    runner.start()
    assert runner.wait(10) and runner.outcome == "finished"
    crashed = manifest_io.read_manifest(run_dir)
    crashed.status, crashed.ended_at, crashed.pid = "running", None, 2**22 - 7
    return crashed, run_dir


def _reopen(tmp_path, run_dir, crashed):
    manifest_io.write_manifest(run_dir, crashed)
    fluidics2, imaging2 = FakeFluidicsPort(), FakeImagingPort()
    resolved = resolve_protocol(_protocol(), tmp_path, fluidics=fluidics2)
    recovered = ProtocolRunner(resolved, run_dir, imaging2, fluidics2, run_name="liver", manifest=crashed, poll_s=0.01)
    recovered.start()
    return recovered, fluidics2, imaging2


def test_recovery_after_the_last_step_ends_the_run_without_running_a_step_again(tmp_path):
    # The GUI stops after the last step moved the cursor past the end (step None) and before the run's end was
    # saved. Reopening it must not run the protocol again from step 1.
    crashed, run_dir = _crashed_after_a_full_run(tmp_path)
    crashed.cursor.step, crashed.cursor.attempt, crashed.cursor.sequence = None, 0, None
    recovered, fluidics2, imaging2 = _reopen(tmp_path, run_dir, crashed)

    assert recovered.wait(10) and recovered.outcome == "finished"
    assert fluidics2.starts == [] and imaging2.requests == []
    man = manifest_io.read_manifest(run_dir)
    assert man.status == "finished" and [len(s.attempts) for s in man.steps] == [1, 1, 1, 1]


def test_recovery_after_a_step_ended_but_before_the_cursor_moved_holds_at_the_next_step(tmp_path):
    # The GUI stops between saving the end of step 2 (finished) and moving the cursor on: the cursor still names
    # step 2. Step 2 is done; the run is held at step 3, which had not started, and Restart runs step 3 onwards.
    crashed, run_dir = _crashed_after_a_full_run(tmp_path)
    crashed.cursor.step, crashed.cursor.attempt, crashed.cursor.sequence = 1, 1, 1
    for record in crashed.steps[2:]:
        record.attempts = []
    os.rename(run_dir / "R01_image", run_dir / "R01_image_old")
    recovered, fluidics2, imaging2 = _reopen(tmp_path, run_dir, crashed)

    assert _held(recovered)
    assert recovered.hold.reason == "recovered" and recovered.hold.step_index == 2 and recovered.hold.attempt == 0
    assert "had not started" in recovered.hold.message and not recovered.hold.can_resume
    cursor = manifest_io.read_manifest(run_dir).cursor
    assert (cursor.step, cursor.attempt) == (2, 0)

    recovered.hold_action(HoldAction.RESTART)
    assert recovered.wait(10) and recovered.outcome == "finished"
    assert len(imaging2.requests) == 1 and len(fluidics2.starts) == 1  # step 3 (imaging) and step 4, not step 2
    man = manifest_io.read_manifest(run_dir)
    assert [len(s.attempts) for s in man.steps] == [1, 1, 1, 1]
    assert man.steps[1].attempts[0].outcome == "finished"


def test_recovery_after_the_last_step_ended_but_before_the_cursor_moved_ends_the_run(tmp_path):
    crashed, run_dir = _crashed_after_a_full_run(tmp_path)
    crashed.cursor.step, crashed.cursor.attempt, crashed.cursor.sequence = 3, 1, None
    recovered, fluidics2, imaging2 = _reopen(tmp_path, run_dir, crashed)

    assert recovered.wait(10) and recovered.outcome == "finished"
    assert fluidics2.starts == [] and imaging2.requests == []


def _every_manifest_written(monkeypatch):
    """Each manifest the runner writes, in order (deep copies): the states a GUI that stops at any moment leaves."""
    written = []
    real = manifest_io.write_manifest

    def spy(run_dir, manifest):
        written.append(manifest.model_copy(deep=True))
        return real(run_dir, manifest)

    monkeypatch.setattr(manifest_io, "write_manifest", spy)
    return written


def test_recovery_after_a_temperature_step_offers_the_temperature_it_set(tmp_path, monkeypatch):
    # Step 2 sets the TEC to 37 C. The GUI stops after its end was saved and before the cursor moved on: the hold at
    # step 3 must offer 37 C (the state after step 2), not 20 C (from before it).
    tec20 = TecState(targets=[20.0], output_enabled=[True])
    tec37 = TecState(targets=[37.0], output_enabled=[True])
    fluidics = FakeFluidicsPort(tec=tec20)
    real_start = fluidics.start

    def start(rows, plan=None):
        ticket = real_start(rows, plan=plan)
        if len(fluidics.starts) == 2:
            fluidics._tec = tec37
        return ticket

    fluidics.start = start
    written = _every_manifest_written(monkeypatch)
    runner, fluidics, imaging, run_dir = _runner(tmp_path, fluidics=fluidics)
    runner.start()
    assert runner.wait(10) and runner.outcome == "finished"
    crashed = next(
        m
        for m in written
        if m.cursor.step == 1 and m.steps[1].attempts and m.steps[1].attempts[-1].outcome == "finished"
    )
    crashed = crashed.model_copy(deep=True)
    crashed.pid = 2**22 - 7
    os.rename(run_dir / "R01_image", run_dir / "R01_image_old")
    recovered, fluidics2, imaging2 = _reopen(tmp_path, run_dir, crashed)
    assert _held(recovered)
    assert recovered.hold.step_index == 2 and recovered.hold.tec_before == tec37
    recovered.hold_action(HoldAction.END)
    assert recovered.wait(10)


def test_an_attempt_that_was_running_decides_over_an_older_skip(tmp_path):
    # A step skipped at its hold, then run again (an older Squid reopened the run from step 1) and stopped mid-attempt:
    # the running attempt decides; the run is held there, not closed as finished.
    crashed, run_dir = _crashed_after_a_full_run(tmp_path)
    crashed.steps[0].skipped = True
    crashed.steps[0].attempts.append(crashed.steps[0].attempts[0].model_copy(update={"attempt": 2, "outcome": None}))
    crashed.cursor.step, crashed.cursor.attempt, crashed.cursor.sequence = 0, 2, 0
    for record in crashed.steps[1:]:
        record.attempts = []
    os.rename(run_dir / "R01_image", run_dir / "R01_image_old")
    recovered, fluidics2, imaging2 = _reopen(tmp_path, run_dir, crashed)
    assert _held(recovered)
    assert recovered.hold.step_index == 0 and fluidics2.make_safe_calls == 1
    recovered.hold_action(HoldAction.END)
    assert recovered.wait(10)


def test_accept_is_saved_with_the_cursor_move_and_reoffered_when_not_saved(tmp_path, monkeypatch):
    imaging = FakeImagingPort(script=["completed_with_errors"])
    written = _every_manifest_written(monkeypatch)
    runner, fluidics, imaging, run_dir = _runner(tmp_path, imaging=imaging)
    runner.start()
    assert _held(runner)
    runner.hold_action(HoldAction.ACCEPT)
    assert runner.wait(10) and runner.outcome == "finished"
    moved = [m for m in written if m.cursor.step == 3]
    assert moved and moved[0].steps[2].accepted  # the acceptance and the cursor move are one write
    # the GUI stopped while held for the errors (accepted not saved): the hold offers Accept again
    held = next(m for m in written if m.status == "held").model_copy(deep=True)
    held.pid = 2**22 - 7
    os.rename(run_dir / "R01_image", run_dir / "R01_image_old")
    recovered, fluidics2, imaging2 = _reopen(tmp_path, run_dir, held)
    assert _held(recovered)
    assert recovered.hold.step_index == 2 and recovered.hold.can_accept and "was held" in recovered.hold.message
    recovered.hold_action(HoldAction.ACCEPT)
    assert recovered.wait(10) and recovered.outcome == "finished" and imaging2.requests == []


def test_recovery_resumes_from_where_the_failed_attempt_ended(tmp_path, monkeypatch):
    # A fault at the 2nd sequence of R01's 2-row step, saved with the attempt's end (ended_position=1) before any poll
    # moved the cursor's last started position past 0. Reopened while held: Resume offers sequence 2, not 1.
    written = _every_manifest_written(monkeypatch)
    runner, fluidics, imaging, run_dir = _runner(
        tmp_path, fluidics=FakeFluidicsPort(script=[("finished",), ("failed", 1, "boom")])
    )
    runner.start()
    assert _held(runner)
    held = next(m for m in written if m.status == "held").model_copy(deep=True)
    runner.hold_action(HoldAction.END)
    assert runner.wait(10)
    held.cursor.sequence = 0  # the last started position the cursor saw
    held.pid, held.status = 2**22 - 7, "held"
    recovered, fluidics2, imaging2 = _reopen(tmp_path, run_dir, held)
    assert _held(recovered)
    assert recovered.hold.step_index == 1 and recovered.hold.can_resume and recovered.hold.resume_position == 1
    recovered.hold_action(HoldAction.END)
    assert recovered.wait(10)


def test_a_resumed_attempt_saves_its_resume_position_with_the_attempt(tmp_path, monkeypatch):
    written = _every_manifest_written(monkeypatch)
    runner, fluidics, imaging, run_dir = _runner(
        tmp_path, fluidics=FakeFluidicsPort(script=[("finished",), ("failed", 1, "boom")])
    )
    runner.start()
    assert _held(runner)
    runner.hold_action(HoldAction.RESUME)
    assert runner.wait(10) and runner.outcome == "finished"
    begun = next(m for m in written if len(m.steps[1].attempts) == 2)  # the write that added the resumed attempt
    assert (begun.cursor.step, begun.cursor.attempt, begun.cursor.sequence) == (1, 2, 1)


def test_held_at_is_recorded_once_in_the_manifest_and_survives_a_crash_while_held(tmp_path):
    # When the run went HELD is kept in run_manifest.json: the HELD panel, the control server and the watchdog
    # all read that one value, and a GUI restart (crash recovery) keeps it.
    runner, fluidics, imaging, run_dir = _runner(tmp_path, fluidics=FakeFluidicsPort(script=[("failed", 0, "boom")]))
    assert runner.snapshot().held_at is None
    before = time.time()
    runner.start()
    assert _held(runner)
    held_at = runner.snapshot().held_at
    assert before <= held_at <= time.time()
    crashed = manifest_io.read_manifest(run_dir)
    assert crashed.status == "held" and crashed.held_at == held_at

    # the GUI stops while the run waits; a new one reopens the run from its manifest
    runner.abort_run()
    assert runner.wait(10)
    crashed.pid = 2**22 - 7
    manifest_io.write_manifest(run_dir, crashed)
    fluidics2 = FakeFluidicsPort()
    resolved = resolve_protocol(_protocol(), tmp_path, fluidics=fluidics2)
    recovered = ProtocolRunner(
        resolved, run_dir, FakeImagingPort(), fluidics2, run_name="liver", manifest=crashed, poll_s=0.01
    )
    recovered.start()
    assert _held(recovered)
    assert recovered.hold.reason == "recovered"
    assert recovered.snapshot().held_at == held_at
    assert manifest_io.read_manifest(run_dir).held_at == held_at

    recovered.hold_action(HoldAction.END)
    assert recovered.wait(10)
    assert recovered.snapshot().held_at is None and manifest_io.read_manifest(run_dir).held_at is None


def test_abort_run_while_held_ends_the_run(tmp_path):
    fluidics = FakeFluidicsPort(script=[("failed", 0, "boom")])
    runner, fluidics, imaging, run_dir = _runner(tmp_path, fluidics=fluidics)
    runner.start()
    assert _held(runner)
    runner.abort_run()
    assert runner.wait(10) and runner.outcome == "stopped"


def test_refused_pause_parks_at_the_step_boundary(tmp_path):
    fluidics = FakeFluidicsPort(script=[("nopause",)])
    runner, fluidics, imaging, run_dir = _runner(tmp_path, fluidics=fluidics)
    runner.start()
    assert wait_until(lambda: len(fluidics.starts) == 1)

    runner.pause()  # the library has no gate left: pause() returns False
    assert wait_until(lambda: len(fluidics.starts) == 1 and runner.state == RunnerState.RUNNING)
    fluidics.tickets[0].release()
    assert wait_until(lambda: runner.state == RunnerState.PAUSED)
    assert len(fluidics.starts) == 1  # the next step waits for Resume

    runner.resume()
    assert runner.wait(10) and runner.outcome == "finished"


def test_fluidics_start_refusal_holds_as_failed_to_start(tmp_path):
    fluidics = FakeFluidicsPort(script=[("raise",), ("finished",)])
    runner, fluidics, imaging, run_dir = _runner(tmp_path, fluidics=fluidics)
    runner.start()
    assert _held(runner)
    assert runner.hold.reason == "failed_to_start" and "busy" in runner.hold.message
    man = manifest_io.read_manifest(run_dir)
    assert man.steps[0].attempts[0].outcome == "failed_to_start"

    runner.hold_action(HoldAction.RESTART)
    assert runner.wait(10) and runner.outcome == "finished"


def test_recovery_refuses_a_manifest_that_does_not_match_the_protocol(tmp_path):
    runner, fluidics, imaging, run_dir = _runner(tmp_path)
    runner.start()
    assert runner.wait(10)
    crashed = manifest_io.read_manifest(run_dir)
    crashed.status = "running"
    crashed.cursor.step = 1

    other = resolve_protocol(_protocol(rounds=2), tmp_path, fluidics=FakeFluidicsPort())
    with pytest.raises(ValueError, match="steps"):
        ProtocolRunner(other, run_dir, FakeImagingPort(), FakeFluidicsPort(), run_name="liver", manifest=crashed)

    (run_dir / "protocol.yaml").write_text("version: 1\nsequences: []\n")
    same = resolve_protocol(_protocol(), tmp_path, fluidics=FakeFluidicsPort())
    with pytest.raises(ValueError, match="protocol.yaml"):
        ProtocolRunner(same, run_dir, FakeImagingPort(), FakeFluidicsPort(), run_name="liver", manifest=crashed)


def test_a_crash_while_polling_aborts_the_step_and_makes_the_system_safe(tmp_path):
    fluidics = FakeFluidicsPort(script=[("explode",)])
    runner, fluidics, imaging, run_dir = _runner(tmp_path, fluidics=fluidics)
    runner.start()
    assert runner.wait(10)

    assert runner.outcome == "failed"
    assert fluidics.tickets[0]._aborted is True
    assert fluidics.make_safe_calls == 1
    man = manifest_io.read_manifest(run_dir)
    assert man.status == "failed" and "device fell off the bus" in man.hold_message


def test_recovery_refuses_a_missing_or_different_protocol_copy(tmp_path):
    runner, fluidics, imaging, run_dir = _runner(tmp_path)
    runner.start()
    assert runner.wait(10)
    crashed = manifest_io.read_manifest(run_dir)
    crashed.status = "running"
    crashed.cursor.step = 1
    crashed.protocol_sha256 = None  # get past the hash check to the content check

    from control.models.fluidics_protocol import save_protocol

    changed = _protocol()
    changed.sequences[1]["volume"] = 9999  # same steps, different instructions
    save_protocol(changed, str(run_dir / "protocol.yaml"))
    same = resolve_protocol(_protocol(), tmp_path, fluidics=FakeFluidicsPort())
    with pytest.raises(ValueError, match="differs from protocol.yaml"):
        ProtocolRunner(same, run_dir, FakeImagingPort(), FakeFluidicsPort(), run_name="liver", manifest=crashed)

    (run_dir / "protocol.yaml").unlink()
    with pytest.raises(ValueError, match="missing"):
        ProtocolRunner(same, run_dir, FakeImagingPort(), FakeFluidicsPort(), run_name="liver", manifest=crashed)
