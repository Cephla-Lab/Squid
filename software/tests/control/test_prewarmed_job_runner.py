"""The job runner process that MultiPointController starts ahead of a run: who has it once the run was started."""

import multiprocessing
import time

import pytest

import control._def
from control.core.multi_point_worker import MultiPointWorker
from tests.control.test_MultiPointController import _controller_with_tracker


def _job_runner_pids():
    return {process.pid for process in multiprocessing.active_children() if process.name.startswith("JobRunner")}


def _controller_with_a_prewarmed_job_runner(monkeypatch):
    # The job runner is a subprocess only with multiprocessing on; make the test say so itself.
    monkeypatch.setattr(control._def.Acquisition, "USE_MULTIPROCESSING", True)
    scope, tt, mpc = _controller_with_tracker()
    prewarmed = mpc._prewarmed_job_runner
    assert prewarmed is not None and prewarmed.pid in _job_runner_pids()
    # Warmed up, as it is when a user starts a run. A worker offered a runner that is not ready yet shuts it
    # down and starts its own, which is another path than the one these tests are about.
    deadline = time.time() + 30
    while not prewarmed.is_ready() and time.time() < deadline:
        time.sleep(0.05)
    assert prewarmed.is_ready()
    return tt, mpc, prewarmed


def _wait_for_job_runner_pids(expected):
    """A worker shuts its runners down in the background, so the processes take a moment to go."""
    deadline = time.time() + 20
    while _job_runner_pids() != expected and time.time() < deadline:
        time.sleep(0.1)
    return _job_runner_pids()


def _run_to_the_end(mpc, tt):
    tt.finished_event.clear()
    mpc.run_acquisition()
    assert tt.finished_event.wait(30)
    mpc.thread.join(10)


def test_a_run_that_saves_nothing_leaves_the_prewarmed_job_runner_with_the_controller(monkeypatch):
    # With "Skip Saving" a run has no saving job, so nothing needs the process the controller started ahead.
    tt, mpc, prewarmed = _controller_with_a_prewarmed_job_runner(monkeypatch)
    mpc.set_skip_saving(True)
    before = _job_runner_pids()

    _run_to_the_end(mpc, tt)
    _run_to_the_end(mpc, tt)

    assert mpc._prewarmed_job_runner is prewarmed and prewarmed.is_alive()
    assert _job_runner_pids() == before  # the same processes: none started, none left behind


def test_a_run_that_saves_takes_the_prewarmed_job_runner_and_a_new_one_is_started(monkeypatch, tmp_path):
    tt, mpc, prewarmed = _controller_with_a_prewarmed_job_runner(monkeypatch)
    mpc.set_base_path(str(tmp_path))
    mpc.start_new_experiment("acquisition", add_timestamp=False)
    before = _job_runner_pids()

    _run_to_the_end(mpc, tt)

    replacement = mpc._prewarmed_job_runner
    assert replacement is not None and replacement is not prewarmed
    # At the end of the run the worker shuts down the runner it took, and any it started for a further kind of job.
    expected = (before - {prewarmed.pid}) | {replacement.pid}
    assert _wait_for_job_runner_pids(expected) == expected


def test_a_worker_that_cannot_be_built_ends_the_offered_job_runner_and_another_is_warmed(monkeypatch):
    tt, mpc, prewarmed = _controller_with_a_prewarmed_job_runner(monkeypatch)
    before = _job_runner_pids()

    def cannot_be_built(worker, *args, **kwargs):
        raise RuntimeError("the worker cannot be built")

    monkeypatch.setattr(MultiPointWorker, "__init__", cannot_be_built)

    with pytest.raises(RuntimeError, match="the worker cannot be built"):
        mpc.run_acquisition()

    # The worker may have set the offered runner up for its run before it failed, so that one is not kept.
    replacement = mpc._prewarmed_job_runner
    assert replacement is not None and replacement is not prewarmed
    expected = (before - {prewarmed.pid}) | {replacement.pid}
    assert _wait_for_job_runner_pids(expected) == expected


def test_a_job_runner_given_back_when_another_is_warm_is_shut_down(monkeypatch):
    tt, mpc, prewarmed = _controller_with_a_prewarmed_job_runner(monkeypatch)
    before = _job_runner_pids()

    taken = mpc._take_prewarmed_job_runner()
    assert taken[0] is prewarmed and mpc._prewarmed_job_runner is None
    mpc._warm_next_job_runner()
    other = mpc._prewarmed_job_runner
    mpc._keep_prewarmed_job_runner(*taken)

    assert mpc._prewarmed_job_runner is other  # the controller keeps the one it has: no runner is forgotten
    expected = (before - {prewarmed.pid}) | {other.pid}
    assert _wait_for_job_runner_pids(expected) == expected
