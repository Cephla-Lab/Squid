"""The job runner process that MultiPointController starts ahead of a run: who has it once the run was started."""

import multiprocessing
import threading
import time

import pytest

import control._def
from control.core.job_processing import JobRunner
from control.core.multi_point_controller import MultiPointController
from control.core.multi_point_worker import MultiPointWorker
from tests.control.test_MultiPointController import _controller_with_tracker


def _job_runner_pids():
    return {process.pid for process in multiprocessing.active_children() if process.name.startswith("JobRunner")}


def _wait_until(condition, timeout_s=20):
    """A worker shuts its runners down in the background, so the processes take a moment to go."""
    deadline = time.time() + timeout_s
    while not condition() and time.time() < deadline:
        time.sleep(0.05)
    return condition()


@pytest.fixture
def warm_controller(monkeypatch):
    """A controller whose pre-warmed job runner is ready, as it is when a user starts a run.

    The tests compare with the job runners that were alive before theirs (`before`) only to find the ones they
    started: a runner of an earlier test may still be shutting down, and when it goes is not their business.
    """
    # The job runner is a subprocess only with multiprocessing on; make the test say so itself.
    monkeypatch.setattr(control._def.Acquisition, "USE_MULTIPROCESSING", True)
    monkeypatch.setattr(control._def, "MERGE_CHANNELS", control._def.MERGE_CHANNELS)  # the helper below sets it
    earlier = _job_runner_pids()
    scope, tt, mpc = _controller_with_tracker()
    prewarmed = mpc._prewarmed_job_runner
    assert prewarmed is not None and prewarmed.is_alive()
    # A worker offered a runner that is not ready yet shuts it down and starts its own, which is another path
    # than the one these tests are about.
    assert _wait_until(prewarmed.is_ready, 30)

    yield tt, mpc, prewarmed, _job_runner_pids()

    # A test that fails half way may hold a runner that no controller has: end every one started here.
    mpc.close()
    for process in multiprocessing.active_children():
        if process.name.startswith("JobRunner") and process.pid not in earlier:
            process.join(10)
            if process.is_alive():
                process.kill()
                process.join(5)


def _run_to_the_end(mpc, tt):
    tt.finished_event.clear()
    assert mpc.run_acquisition() is True
    assert tt.finished_event.wait(30)
    thread = mpc.thread
    if thread is not None:
        thread.join(30)
        assert not thread.is_alive()


def test_a_run_that_saves_nothing_leaves_the_prewarmed_job_runner_with_the_controller(warm_controller):
    # With "Skip Saving" a run has no saving job, so nothing needs the process the controller started ahead.
    tt, mpc, prewarmed, before = warm_controller
    mpc.set_skip_saving(True)

    _run_to_the_end(mpc, tt)
    _run_to_the_end(mpc, tt)

    assert mpc._prewarmed_job_runner is prewarmed and prewarmed.is_alive()
    assert _job_runner_pids() - before == set()  # none started, so none left behind


def test_a_run_that_saves_takes_the_prewarmed_job_runner_and_a_new_one_is_started(warm_controller):
    # The test controller saves unless told not to, into a folder that the suite deletes after the test.
    tt, mpc, prewarmed, before = warm_controller

    _run_to_the_end(mpc, tt)

    replacement = mpc._prewarmed_job_runner
    assert replacement is not None and replacement is not prewarmed and replacement.is_alive()
    # At the end of the run the worker shuts down the runner it took, and any it started for a further kind of job.
    assert _wait_until(lambda: not prewarmed.is_alive() and _job_runner_pids() - before == {replacement.pid})


def test_a_worker_that_cannot_be_built_ends_the_offered_job_runner_and_another_is_warmed(warm_controller, monkeypatch):
    tt, mpc, prewarmed, before = warm_controller

    def cannot_be_built(worker, *args, **kwargs):
        raise RuntimeError("the worker cannot be built")

    monkeypatch.setattr(MultiPointWorker, "__init__", cannot_be_built)

    with pytest.raises(RuntimeError, match="the worker cannot be built"):
        mpc.run_acquisition()

    # The worker may have set the offered runner up for its run before it failed, so that one is not kept.
    replacement = mpc._prewarmed_job_runner
    assert replacement is not None and replacement is not prewarmed and replacement.is_alive()
    assert _wait_until(lambda: not prewarmed.is_alive() and _job_runner_pids() - before == {replacement.pid})


def test_a_job_runner_given_back_when_another_is_warm_is_shut_down(warm_controller):
    tt, mpc, prewarmed, before = warm_controller

    taken = mpc._take_prewarmed_job_runner()
    assert taken[0] is prewarmed and mpc._prewarmed_job_runner is None
    mpc._warm_next_job_runner()
    other = mpc._prewarmed_job_runner
    mpc._keep_prewarmed_job_runner(*taken)

    assert mpc._prewarmed_job_runner is other and other.is_alive()  # the controller keeps the one it has
    assert _wait_until(lambda: not prewarmed.is_alive() and _job_runner_pids() - before == {other.pid})


@pytest.mark.parametrize("skip_saving", [True, False])
def test_a_controller_without_a_warm_job_runner_warms_one_at_the_next_start(warm_controller, monkeypatch, skip_saving):
    # How a controller comes to have none: a worker could not be built, and then no new runner could be started.
    tt, mpc, prewarmed, before = warm_controller

    def cannot_be_built(worker, *args, **kwargs):
        raise RuntimeError("the worker cannot be built")

    def cannot_be_started(controller):
        raise OSError("no process can be started now")

    with monkeypatch.context() as broken:
        broken.setattr(MultiPointWorker, "__init__", cannot_be_built)
        broken.setattr(MultiPointController, "_start_prewarmed_job_runner", cannot_be_started)
        with pytest.raises(RuntimeError, match="the worker cannot be built"):
            mpc.run_acquisition()
    assert mpc._prewarmed_job_runner is None

    # The next run is offered no runner, so its worker takes none. One is warmed all the same.
    mpc.set_skip_saving(skip_saving)
    _run_to_the_end(mpc, tt)

    warm = mpc._prewarmed_job_runner
    assert warm is not None and warm.is_alive()
    assert _wait_until(lambda: not prewarmed.is_alive() and _job_runner_pids() - before == {warm.pid})


def test_a_job_runner_whose_process_cannot_be_started_is_not_kept_and_the_next_run_warms_one(
    warm_controller, monkeypatch
):
    # A runner kept although its process never started would fill the controller's place for one: every later
    # run with Skip Saving would be offered it, give it back, and no working runner would be started again.
    tt, mpc, prewarmed, before = warm_controller
    start_attempts = []

    def cannot_be_started(runner):
        start_attempts.append(runner)
        raise OSError("no process can be started now")

    with monkeypatch.context() as broken:
        broken.setattr(JobRunner, "start", cannot_be_started)
        # The worker takes the warm runner, which is ready, so the only start is the one of the next runner.
        _run_to_the_end(mpc, tt)  # a warm runner for the next run only saves time: this run goes on

    assert len(start_attempts) == 1
    assert mpc._prewarmed_job_runner is None and mpc._prewarmed_bp_values is None

    mpc.set_skip_saving(True)  # starts work again: the context above has ended
    _run_to_the_end(mpc, tt)

    warm = mpc._prewarmed_job_runner
    assert warm is not None and warm.is_alive() and _wait_until(warm.is_ready, 30)
    assert _wait_until(lambda: not prewarmed.is_alive() and _job_runner_pids() - before == {warm.pid})


def test_closing_while_the_next_job_runner_is_started_leaves_no_job_runner(warm_controller, monkeypatch):
    # The next runner is started on the thread of a run (the control server's, for one) while close() can come
    # on the GUI thread. close() has to wait for that start and then shut the new runner down: a runner stored
    # after close() had looked would be kept by a closed controller, and nothing would ever end it.
    tt, mpc, prewarmed, before = warm_controller
    taken, _ = mpc._take_prewarmed_job_runner()  # as a worker that took it would: the controller has none
    taken.shutdown()
    real_start = JobRunner.start
    start_entered = threading.Event()
    start_may_go_on = threading.Event()

    def held_start(runner):
        start_entered.set()
        start_may_go_on.wait(30)
        real_start(runner)

    monkeypatch.setattr(JobRunner, "start", held_start)

    warming = threading.Thread(target=mpc._warm_next_job_runner, name="warms the next job runner")
    warming.start()
    assert start_entered.wait(30)
    closing = threading.Thread(target=mpc.close, name="closes the controller")
    closing.start()
    # close() is given the time to end before the start goes on, so that a close() that does not wait for the
    # start has looked for a runner before the new one is stored.
    closing.join(1)
    start_may_go_on.set()
    warming.join(30)
    closing.join(30)
    assert not warming.is_alive() and not closing.is_alive()

    assert mpc._prewarmed_job_runner is None and mpc._prewarmed_bp_values is None
    assert _wait_until(lambda: _job_runner_pids() - before == set())


def test_a_closed_controller_warms_no_job_runner(warm_controller):
    tt, mpc, prewarmed, before = warm_controller

    mpc.close()
    mpc._warm_next_job_runner()

    assert mpc._prewarmed_job_runner is None
    assert _wait_until(lambda: not prewarmed.is_alive()) and _job_runner_pids() - before == set()


def test_a_job_runner_given_back_to_a_closed_controller_is_shut_down(warm_controller):
    tt, mpc, prewarmed, before = warm_controller

    taken = mpc._take_prewarmed_job_runner()
    mpc.close()
    mpc._keep_prewarmed_job_runner(*taken)

    assert mpc._prewarmed_job_runner is None  # nothing would shut it down there: close() has been and gone
    assert _wait_until(lambda: not prewarmed.is_alive()) and _job_runner_pids() - before == set()


@pytest.mark.parametrize("skip_saving", [True, False])
def test_closing_while_a_worker_is_built_leaves_no_job_runner(warm_controller, monkeypatch, skip_saving):
    # The control server starts a run on its own thread; the GUI thread can close the controller meanwhile.
    tt, mpc, prewarmed, before = warm_controller
    mpc.set_skip_saving(skip_saving)
    build_worker = MultiPointWorker.__init__

    def closed_while_built(worker, *args, **kwargs):
        build_worker(worker, *args, **kwargs)
        closing = threading.Thread(target=mpc.close, name="closes the controller")
        closing.start()
        closing.join(30)
        assert not closing.is_alive()

    monkeypatch.setattr(MultiPointWorker, "__init__", closed_while_built)

    _run_to_the_end(mpc, tt)  # close() has ended already: the run goes on, as it does on master

    assert mpc._prewarmed_job_runner is None
    assert _wait_until(lambda: not prewarmed.is_alive() and _job_runner_pids() - before == set())
