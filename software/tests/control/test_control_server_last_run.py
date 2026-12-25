"""The control server says how the last acquisition ended.

Before, get_acquisition_status had only the acquisition that runs. Once it was over, a client saw "idle" and could
not tell an acquisition that completed from one that was aborted, failed, or never started.
"""

import dataclasses

import pytest

from tests.control.test_stage_motion_exclusion import (  # noqa: F401
    LOADING_MOVE,
    _acquisition,
    _server,
    _wait_until_done,
    scope,
)


def _server_and_run(scope):
    mpc, finished = _acquisition(scope)
    return _server(scope, multipoint_controller=mpc, scan_coordinates=mpc.scanCoordinates), mpc, finished


def _status(server):
    return server._execute("get_acquisition_status", {})["result"]


def _ended(server):
    """(end_reason, images_acquired) of last_run, or None."""
    last_run = _status(server)["last_run"]
    return last_run and (last_run["end_reason"], last_run["images_acquired"])


def _look_before(mpc, method, server, seen):
    """Ask for the status each time the controller reaches mpc.<method>, just before it runs."""
    original = getattr(mpc, method)

    def look_then_go_on(*args, **kwargs):
        seen.append((_status(server)["status"], _ended(server)))
        return original(*args, **kwargs)

    setattr(mpc, method, look_then_go_on)


def _fail(*_args, **_kwargs):
    raise RuntimeError("the start fails here")


def _run_to_its_end(mpc, finished):
    finished.clear()
    assert mpc.run_acquisition() is True
    _wait_until_done(mpc, finished)


def test_before_any_acquisition_there_is_no_last_run(scope):
    server, _, _ = _server_and_run(scope)

    status = _status(server)

    assert (status["in_progress"], status["status"]) == (False, "idle")
    assert status["last_run"] is None


def test_a_completed_acquisition_is_reported_with_its_images(scope):
    server, mpc, finished = _server_and_run(scope)

    _run_to_its_end(mpc, finished)

    status = _status(server)
    assert (status["in_progress"], status["status"]) == (False, "idle")
    assert _ended(server) == ("completed", 1)


def test_an_aborted_acquisition_is_reported_as_aborted(scope):
    server, mpc, finished = _server_and_run(scope)
    # The abort comes from inside the start, before the worker thread exists: the run ends before its first image.
    mpc.callbacks = dataclasses.replace(
        mpc.callbacks, signal_acquisition_preparing=lambda: server._execute("abort_acquisition", {})
    )

    _run_to_its_end(mpc, finished)

    assert _ended(server) == ("user_abort", 0)


def test_while_an_acquisition_starts_or_runs_the_one_before_is_not_reported(scope):
    """last_run is the acquisition that ended last. While one is in progress, the end of the one before it would
    be read as this one's."""
    server, mpc, finished = _server_and_run(scope)
    _run_to_its_end(mpc, finished)
    assert _status(server)["last_run"]["end_reason"] == "completed"
    seen = []

    def look(*_args, **_kwargs):
        status = _status(server)
        seen.append((status["status"], status["last_run"]))

    mpc.callbacks = dataclasses.replace(
        mpc.callbacks, signal_acquisition_preparing=look, signal_new_image=look  # the start, then the worker
    )

    _run_to_its_end(mpc, finished)

    assert ("starting", None) in seen and ("running", None) in seen, seen
    assert all(last_run is None for _, last_run in seen), seen
    assert _ended(server) == ("completed", 1)


def test_a_start_that_was_refused_is_reported_with_no_images(scope):
    """The count is the refused start's (none), not the count of the acquisition before it."""
    server, mpc, finished = _server_and_run(scope)
    _run_to_its_end(mpc, finished)
    assert _status(server)["last_run"]["images_acquired"] == 1

    loading = scope.stage_motion.take(LOADING_MOVE)
    try:
        assert mpc.run_acquisition() is False
    finally:
        loading.release()

    assert _ended(server) == ("failed_to_start", 0)


def test_the_last_run_names_its_experiment(scope):
    """A client compares it with the experiment_id that run_acquisition answered. An outcome that a Snap or
    someone else's run left afterwards is then not taken for the end of the client's own run."""
    server, mpc, finished = _server_and_run(scope)
    mpc.start_new_experiment("first")
    first = mpc.experiment_ID
    _run_to_its_end(mpc, finished)
    assert _status(server)["last_run"]["experiment_id"] == first

    mpc.start_new_experiment("second")
    second = mpc.experiment_ID
    _run_to_its_end(mpc, finished)

    assert second != first
    assert _status(server)["last_run"]["experiment_id"] == second


def test_an_experiment_begun_during_a_run_does_not_rename_that_run(scope):
    """Snap Images begins an experiment of its own before its start is refused: the controller's experiment is then
    the snap's, while the run that ends is still the one that was started."""
    server, mpc, finished = _server_and_run(scope)
    mpc.start_new_experiment("the run")
    the_run = mpc.experiment_ID
    mpc.callbacks = dataclasses.replace(
        mpc.callbacks, signal_new_image=lambda *_args, **_kwargs: mpc.start_new_experiment("a snap")
    )

    _run_to_its_end(mpc, finished)

    assert mpc.experiment_ID != the_run
    assert _status(server)["last_run"]["experiment_id"] == the_run


def test_a_start_refused_while_a_run_restores_leaves_that_runs_outcome(scope):
    """The run has recorded its end and still holds the stage for the way back. A second start is refused then (Snap
    Images, another client): it is not the last run, and the outcome stays the run's."""
    server, mpc, finished = _server_and_run(scope)
    restore = mpc._restore_hardware_after_acquisition
    second_start = []

    def a_second_start_then_restore():
        second_start.append(mpc.run_acquisition())
        restore()

    mpc._restore_hardware_after_acquisition = a_second_start_then_restore

    _run_to_its_end(mpc, finished)

    assert second_start == [False]
    assert _ended(server) == ("completed", 1)


def test_a_start_that_fails_is_not_idle_without_an_outcome(scope):
    """Between the moment a failed start stops counting as starting and the end of its clean-up, a client that
    asks must not read "idle" with no outcome: it would take the acquisition for never asked."""
    server, mpc, _ = _server_and_run(scope)
    mpc.callbacks = dataclasses.replace(mpc.callbacks, signal_acquisition_preparing=_fail)
    seen = []
    _look_before(mpc, "_stop_per_acquisition_log", server, seen)

    with pytest.raises(RuntimeError, match="the start fails here"):
        mpc.run_acquisition()

    assert seen and ("idle", None) not in seen, seen
    assert _ended(server) == ("failed_to_start", 0)


def test_a_new_start_keeps_the_last_outcome_until_it_counts_as_starting(scope):
    """A start drops the outcome of the run before it. Dropped earlier than the start counts as starting, a client
    reads "idle" with no outcome in between, as if no acquisition had ever ended."""
    server, mpc, finished = _server_and_run(scope)
    _run_to_its_end(mpc, finished)
    seen = []
    _look_before(mpc, "_start_per_acquisition_log", server, seen)

    _run_to_its_end(mpc, finished)

    assert seen == [("idle", ("completed", 1))], seen


def test_a_start_that_raises_before_it_counts_as_starting_is_reported_as_failed(scope):
    server, mpc, finished = _server_and_run(scope)
    _run_to_its_end(mpc, finished)
    mpc._start_per_acquisition_log = _fail

    with pytest.raises(RuntimeError, match="the start fails here"):
        mpc.run_acquisition()

    assert _ended(server) == ("failed_to_start", 0)
    assert scope.stage_motion.holder is None


@pytest.mark.parametrize("check", ["validate_acquisition_settings", "start_blocker"])
def test_a_start_whose_checks_raise_is_reported_as_failed(scope, check):
    """The checks at the top of a start can raise (the start blocker is another part's code). That start failed
    too: the outcome of the run before must not stand as if nothing had been asked."""
    server, mpc, finished = _server_and_run(scope)
    _run_to_its_end(mpc, finished)
    setattr(mpc, check, _fail)

    with pytest.raises(RuntimeError, match="the start fails here"):
        mpc.run_acquisition()

    assert _ended(server) == ("failed_to_start", 0)
    assert scope.stage_motion.holder is None


def test_a_failed_start_is_reported_under_the_experiment_it_was_started_for(scope):
    """A start can take seconds to fail, and Snap Images begins an experiment of its own meanwhile: the controller's
    experiment is the snap's by the time the failure is recorded."""
    server, mpc, _ = _server_and_run(scope)
    mpc.start_new_experiment("the run")
    the_run = mpc.experiment_ID

    def a_snap_begins_then_the_start_fails():
        mpc.start_new_experiment("a snap")
        _fail()

    mpc.callbacks = dataclasses.replace(mpc.callbacks, signal_acquisition_preparing=a_snap_begins_then_the_start_fails)

    with pytest.raises(RuntimeError, match="the start fails here"):
        mpc.run_acquisition()

    assert mpc.experiment_ID != the_run
    assert _status(server)["last_run"]["experiment_id"] == the_run


@pytest.mark.parametrize(
    "check, refusal", [("validate_acquisition_settings", False), ("_hold_stage_for_run", "something holds the stage")]
)
def test_a_refused_start_is_reported_under_the_experiment_it_was_started_for(scope, check, refusal):
    server, mpc, _ = _server_and_run(scope)
    mpc.start_new_experiment("the run")
    the_run = mpc.experiment_ID

    def a_snap_begins_then_the_start_is_refused():
        mpc.start_new_experiment("a snap")
        return refusal

    setattr(mpc, check, a_snap_begins_then_the_start_is_refused)

    assert mpc.run_acquisition() is False

    assert mpc.experiment_ID != the_run
    assert _status(server)["last_run"]["experiment_id"] == the_run


def test_a_start_that_fails_at_its_log_is_reported_under_the_experiment_it_was_started_for(scope):
    server, mpc, _ = _server_and_run(scope)
    mpc.start_new_experiment("the run")
    the_run = mpc.experiment_ID

    def a_snap_begins_then_the_log_fails():
        mpc.start_new_experiment("a snap")
        _fail()

    mpc._start_per_acquisition_log = a_snap_begins_then_the_log_fails

    with pytest.raises(RuntimeError, match="the start fails here"):
        mpc.run_acquisition()

    assert mpc.experiment_ID != the_run
    assert _status(server)["last_run"]["experiment_id"] == the_run
    assert scope.stage_motion.holder is None


def test_a_start_whose_check_raises_while_a_run_restores_leaves_that_runs_outcome(scope):
    server, mpc, finished = _server_and_run(scope)
    restore = mpc._restore_hardware_after_acquisition
    validate = mpc.validate_acquisition_settings
    raised = []

    def a_second_start_then_restore():
        mpc.validate_acquisition_settings = _fail
        with pytest.raises(RuntimeError, match="the start fails here"):
            mpc.run_acquisition()
        mpc.validate_acquisition_settings = validate
        raised.append(True)
        restore()

    mpc._restore_hardware_after_acquisition = a_second_start_then_restore

    _run_to_its_end(mpc, finished)

    assert raised == [True]
    assert _ended(server) == ("completed", 1)


def test_a_start_that_fails_between_the_servers_questions_is_the_one_reported(scope):
    """The outcome can also change to another one while the server asks: a start that failed meanwhile. The answer
    must not pair "idle" with the outcome of the run before it."""
    server, mpc, finished = _server_and_run(scope)
    _run_to_its_end(mpc, finished)
    in_progress = mpc.acquisition_in_progress
    failed = []

    def a_start_fails_and_then_the_answer():
        if not failed:
            failed.append(True)
            mpc._record_outcome("failed_to_start", 0, "the start that failed meanwhile")
        return in_progress()

    mpc.acquisition_in_progress = a_start_fails_and_then_the_answer

    status = _status(server)

    assert failed
    assert status["status"] == "idle"
    assert status["last_run"]["experiment_id"] == "the start that failed meanwhile"
    assert status["last_run"]["end_reason"] == "failed_to_start"


def test_a_start_that_fails_its_check_while_a_run_restores_leaves_that_runs_outcome(scope):
    """As the start that finds the stage held: any start refused under another run is not the last run."""
    server, mpc, finished = _server_and_run(scope)
    restore = mpc._restore_hardware_after_acquisition
    validate = mpc.validate_acquisition_settings
    second_start = []

    def a_second_start_then_restore():
        mpc.validate_acquisition_settings = lambda: False
        second_start.append(mpc.run_acquisition())
        mpc.validate_acquisition_settings = validate
        restore()

    mpc._restore_hardware_after_acquisition = a_second_start_then_restore

    _run_to_its_end(mpc, finished)

    assert second_start == [False]
    assert _ended(server) == ("completed", 1)


def test_a_start_that_begins_between_the_servers_questions_is_not_read_as_idle(scope):
    """The server asks "starting?", "running?" and then for the outcome. A start that begins to count after the
    first two drops the outcome of the run before: the three answers together said "idle, no last run"."""
    server, mpc, finished = _server_and_run(scope)
    _run_to_its_end(mpc, finished)
    in_progress = mpc.acquisition_in_progress
    begun = []

    def a_start_begins_and_then_the_answer():
        if not begun:
            begun.append(True)
            mpc._starting = True  # as run_acquisition does where a start begins to count
            mpc._forget_outcome()
        return in_progress()

    mpc.acquisition_in_progress = a_start_begins_and_then_the_answer
    try:
        status = _status(server)
    finally:
        mpc._starting = False

    assert begun
    assert (status["status"], status["in_progress"], status["last_run"]) == ("starting", True, None)


def test_a_start_that_the_server_refuses_itself_leaves_the_last_run(scope):
    """run_acquisition is refused by the server before the acquisition is asked (here: the stage is held). The
    caller has the refusal as its answer; last_run stays the run before, under that run's experiment."""
    server, mpc, finished = _server_and_run(scope)
    mpc.start_new_experiment("the run before")
    before = mpc.experiment_ID
    _run_to_its_end(mpc, finished)

    loading = scope.stage_motion.take(LOADING_MOVE)
    try:
        answer = server._execute("run_acquisition", {"wells": "A1", "channels": ["any"]})
    finally:
        loading.release()

    assert not answer["success"] and answer["error"].startswith("Refused: "), answer
    assert _ended(server) == ("completed", 1)
    assert _status(server)["last_run"]["experiment_id"] == before


def test_a_client_reads_what_last_run_counts(scope):
    from control.microscope_control_server import MicroscopeControlServer

    text = " ".join(MicroscopeControlServer._cmd_get_acquisition_status.__doc__.split())

    assert "experiment_id" in text
    assert "refused before" in text and "not counted" in text, text
    assert "while another acquisition is in progress" in text, text


def test_a_client_reads_a_whole_sentence_as_the_commands_description():
    """get_schemas gives the first line of the docstring: it has to stand alone."""
    from control.microscope_control_server import MicroscopeControlServer

    description = MicroscopeControlServer._cmd_get_acquisition_status._schema["description"]

    assert description.endswith("."), description
    assert "how the last one ended" in description, description
