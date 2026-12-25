"""The control server says how the last acquisition ended.

Before, get_acquisition_status had only the acquisition that runs. Once it was over, a client saw "idle" and could
not tell an acquisition that completed from one that was aborted, failed, or never started.
"""

import dataclasses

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
    assert status["last_run"] == {"end_reason": "completed", "images_acquired": 1}


def test_an_aborted_acquisition_is_reported_as_aborted(scope):
    server, mpc, finished = _server_and_run(scope)
    # The abort comes from inside the start, before the worker thread exists: the run ends before its first image.
    mpc.callbacks = dataclasses.replace(
        mpc.callbacks, signal_acquisition_preparing=lambda: server._execute("abort_acquisition", {})
    )

    _run_to_its_end(mpc, finished)

    assert _status(server)["last_run"] == {"end_reason": "user_abort", "images_acquired": 0}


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
    assert _status(server)["last_run"] == {"end_reason": "completed", "images_acquired": 1}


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

    assert _status(server)["last_run"] == {"end_reason": "failed_to_start", "images_acquired": 0}


def test_a_client_reads_a_whole_sentence_as_the_commands_description():
    """get_schemas gives the first line of the docstring: it has to stand alone."""
    from control.microscope_control_server import MicroscopeControlServer

    description = MicroscopeControlServer._cmd_get_acquisition_status._schema["description"]

    assert description.endswith("."), description
    assert "how the last one ended" in description, description
