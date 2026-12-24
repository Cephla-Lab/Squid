"""An acquisition that is starting counts as one that runs: the control server says so, and takes its abort.

A start takes time before its worker thread runs: live is stopped, and a busy controller is waited for (up to 15 s).
Before, the control server answered "idle" for that time and refused an abort with "No acquisition in progress", and
the acquisition then ran. An abort requested before the start had cleared the flag of the run before was lost too.
"""

import dataclasses

from tests.control.test_stage_motion_exclusion import _acquisition, _server, _wait_until_done, scope  # noqa: F401


def _server_and_run(scope):
    mpc, finished = _acquisition(scope)
    return _server(scope, multipoint_controller=mpc, scan_coordinates=mpc.scanCoordinates), mpc, finished


def _while_starting(mpc, do):
    """do() is called from inside the start, before its worker thread exists."""
    mpc.callbacks = dataclasses.replace(mpc.callbacks, signal_acquisition_preparing=do)


def test_the_status_says_that_an_acquisition_is_starting(scope):
    server, mpc, finished = _server_and_run(scope)
    seen = []
    _while_starting(mpc, lambda: seen.append(server._execute("get_acquisition_status", {})["result"]))

    assert mpc.run_acquisition() is True
    _wait_until_done(mpc, finished)

    assert [(status["in_progress"], status["status"]) for status in seen] == [(True, "starting")]
    after = server._execute("get_acquisition_status", {})["result"]
    assert (after["in_progress"], after["status"]) == (False, "idle")


def test_an_abort_sent_while_an_acquisition_starts_is_taken_and_ends_it(scope):
    server, mpc, finished = _server_and_run(scope)
    replies = []
    _while_starting(mpc, lambda: replies.append(server._execute("abort_acquisition", {})))

    assert mpc.run_acquisition() is True
    _wait_until_done(mpc, finished)

    assert [reply["success"] for reply in replies] == [True], replies
    assert mpc.last_end_reason == "user_abort"
    assert mpc.last_image_count == 0


def test_an_abort_of_one_run_does_not_end_the_next(scope):
    server, mpc, finished = _server_and_run(scope)
    _while_starting(mpc, lambda: server._execute("abort_acquisition", {}))
    assert mpc.run_acquisition() is True
    _wait_until_done(mpc, finished)

    finished.clear()
    _while_starting(mpc, lambda: None)
    assert mpc.run_acquisition() is True
    _wait_until_done(mpc, finished)

    assert mpc.last_end_reason == "completed"
    assert mpc.last_image_count == 1


def test_an_abort_with_no_acquisition_is_refused_as_before(scope):
    server, mpc, _ = _server_and_run(scope)

    reply = server._execute("abort_acquisition", {})

    assert reply["success"] is False
    assert "No acquisition in progress" in reply["error"]
