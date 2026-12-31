"""A save that fails is made again, and held for as long as the disk refuses it; a job that never reached the
runner's process does not count as saved."""

import errno
import struct
import threading
import time

import pytest

from control.core.job_processing import (
    DestinationMissing,
    FailsThenSavesJob,
    JobCannotSucceed,
    JobRunner,
    SaveSettings,
    ThrowImmediatelyJob,
    ThrowImmediatelyJobException,
    check_destination,
    is_retried,
    run_with_retry,
)

FAST = SaveSettings(retry_waits_s=(0.01, 0.01), hold_retry_interval_s=0.05)


def _wait(condition, seconds=30.0):
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.01)
    return condition()


class _Calls:
    """run() fails with ``errors`` in turn, then returns "saved"."""

    def __init__(self, errors):
        self.errors = list(errors)
        self.attempts = 0
        self.failed = []
        self.waits = []
        self.stop_after = None  # number of waits after which the retries are stopped

    def run(self):
        self.attempts += 1
        if self.errors:
            raise self.errors.pop(0)
        return "saved"

    def on_attempt_failed(self, attempt, held, error):
        self.failed.append((attempt, held))

    def stop_wait(self, seconds):
        self.waits.append(seconds)
        return self.stop_after is not None and len(self.waits) >= self.stop_after


def _retry(calls, waits=(0.5, 2.0), interval=10.0):
    return run_with_retry(calls.run, waits, interval, calls.stop_wait, calls.on_attempt_failed)


def test_a_save_that_fails_is_made_again_until_it_succeeds():
    calls = _Calls([OSError(errno.ENOSPC, "full")] * 5)
    assert _retry(calls) == "saved"
    assert calls.attempts == 6
    # The waits given first, then the same interval for as long as it fails: the save is held.
    assert calls.waits == [0.5, 2.0, 10.0, 10.0, 10.0]
    assert calls.failed == [(1, False), (2, False), (3, True), (4, True), (5, True)]


def test_a_held_save_is_never_given_up_by_itself():
    calls = _Calls([OSError(errno.ENOSPC, "full")] * 500)
    assert _retry(calls) == "saved"
    assert calls.attempts == 501


def test_a_save_that_cannot_succeed_is_not_made_again():
    for error in (JobCannotSucceed("bad index"), TypeError("x"), KeyError("x"), ThrowImmediatelyJobException("x")):
        calls = _Calls([error])
        with pytest.raises(type(error)):
            _retry(calls)
        assert calls.attempts == 1 and calls.waits == [] and calls.failed == []


def test_the_retries_stop_when_the_runner_is_shut_down_and_the_save_has_failed():
    calls = _Calls([OSError(errno.ENOSPC, f"full {n}") for n in range(10)])
    calls.stop_after = 4
    with pytest.raises(OSError, match="full 3"):  # the last error, of the fourth attempt
        _retry(calls)
    assert calls.attempts == 4


@pytest.mark.parametrize(
    "error, retried",
    [
        (OSError(errno.ENOSPC, "No space left on device"), True),
        (FileNotFoundError(2, "The directory does not exist"), True),
        (PermissionError(13, "Permission denied"), True),
        (TimeoutError("lock"), True),
        (MemoryError(), True),
        # TensorStore reports a file that it cannot write as a ValueError, so a ValueError is the disk's
        (ValueError("NOT_FOUND: Error writing local file \"x\": [os_error_code='3']"), True),
        (RuntimeError("Failed to write zarr metadata: [Errno 28]"), True),
        (DestinationMissing(errno.ENOENT, "gone", "x"), True),
        (JobCannotSucceed("Time point index out of range"), False),
        (TypeError("x"), False),
        (AttributeError("x"), False),
        (KeyError("x"), False),
        (IndexError("x"), False),
        (NotImplementedError("x"), False),
        (AssertionError("x"), False),
        (ImportError("x"), False),
        # A name that a TIFF tag cannot hold, a value that does not fit the file's format
        (UnicodeEncodeError("ascii", "µ", 0, 1, "ordinal not in range"), False),
        (struct.error("'I' format requires 0 <= number <= 4294967295"), False),
        (ZeroDivisionError("x"), False),
    ],
)
def test_which_errors_are_taken_for_the_disk(error, retried):
    assert is_retried(error) is retried


def test_the_destination_must_still_hold_the_file_it_held_at_the_start(tmp_path):
    marker = tmp_path / "acquisition parameters.json"
    check_destination(None)  # nothing to check
    with pytest.raises(DestinationMissing):
        check_destination(str(marker))
    marker.write_text("{}")
    check_destination(str(marker))


@pytest.fixture
def runner():
    runner = JobRunner()
    runner.start()
    assert runner.wait_ready(30)
    yield runner
    if runner._shutdown_event is not None:
        runner.shutdown(timeout_s=5.0)


def _job(**kwargs):
    return FailsThenSavesJob(capture_info=None, capture_image=None, save_settings=FAST, **kwargs)


def test_a_job_that_the_disk_refused_twice_is_saved_and_counts_as_saved(runner, tmp_path):
    wrote = tmp_path / "wrote"
    runner.dispatch(_job(failures=2, wrote=str(wrote)))
    assert _wait(lambda: runner.finished_up_to(1))
    assert runner.saved_up_to(1), "it failed twice and was saved: nothing is missing"
    assert wrote.exists()
    result = runner.output_queue().get(timeout=10)
    assert result.exception is None and result.result is True, "one result, of the attempt that saved"
    assert runner.save_status().state == "idle"


def test_a_held_save_stays_pending_until_the_disk_takes_it(runner, tmp_path):
    full = tmp_path / "disk_full"
    full.write_text("")
    runner.dispatch(_job(while_exists=str(full), wrote=str(tmp_path / "first")))
    runner.dispatch(_job(failures=0, wrote=str(tmp_path / "second")))
    assert _wait(lambda: runner.save_status().state == "held")
    status = runner.save_status()
    assert status.attempts > 2 and status.failing_since is not None and status.pending == 2
    assert "No space left on device" in status.error and "OSError" in status.error
    time.sleep(0.5)  # many more attempts
    assert runner.save_status().attempts > status.attempts
    # Nothing is finished, nothing counts as saved, and the job behind it has not been saved before it.
    assert not runner.finished_up_to(1) and not runner.saved_up_to(1) and runner.has_pending()
    assert not (tmp_path / "second").exists()
    assert runner.output_queue().empty(), "no result while it is held"

    full.unlink()  # room on the disk again
    assert _wait(lambda: runner.finished_up_to(2))
    assert runner.saved_up_to(2)
    assert (tmp_path / "first").exists() and (tmp_path / "second").exists()
    status = runner.save_status()
    assert status.state == "idle" and status.pending == 0 and status.failing_since is None


def test_a_save_still_held_when_the_runner_is_shut_down_has_failed(runner, tmp_path):
    full = tmp_path / "disk_full"
    full.write_text("")
    slow = SaveSettings(retry_waits_s=(), hold_retry_interval_s=60.0)
    runner.dispatch(
        FailsThenSavesJob(capture_info=None, capture_image=None, save_settings=slow, while_exists=str(full))
    )
    assert _wait(lambda: runner.save_status().state == "held")
    started = time.monotonic()
    runner.shutdown(timeout_s=10.0)
    assert time.monotonic() - started < 5, "the wait for the next attempt ends with the shutdown"
    assert runner.exitcode == 0, "it left by itself"
    assert runner.finished_up_to(1) and not runner.saved_up_to(1)


def test_a_job_that_cannot_succeed_fails_at_once(runner):
    slow = SaveSettings(retry_waits_s=(30.0,), hold_retry_interval_s=30.0)
    runner.dispatch(ThrowImmediatelyJob(capture_info=None, capture_image=None, save_settings=slow))
    assert _wait(lambda: runner.finished_up_to(1), 10), "not made again, so not waited for"
    assert not runner.saved_up_to(1)
    assert isinstance(runner.output_queue().get(timeout=10).exception, ThrowImmediatelyJobException)


def test_a_job_that_never_reached_the_runner_does_not_count_as_saved(runner, tmp_path):
    """The queue pickles a job on a thread of its own and drops one that it cannot pickle. The job after it
    arrives; without the jobs' numbers the count would say that both had run."""
    runner.dispatch(_job(failures=0))
    lost = _job(failures=0)
    lost.capture_info = lambda: None  # cannot be pickled
    runner.dispatch(lost)
    runner.dispatch(_job(failures=0, wrote=str(tmp_path / "third")))
    assert _wait(lambda: (tmp_path / "third").exists())
    assert _wait(lambda: runner.finished_up_to(3)), "the lost job is not waited for"
    assert runner.saved_up_to(1)
    assert not runner.saved_up_to(2) and not runner.saved_up_to(3), "its image is missing"
    assert not runner.has_pending()


def test_a_job_checks_its_destination_before_each_attempt(runner, tmp_path):
    marker = tmp_path / "acquisition parameters.json"
    marker.write_text("{}")
    runner.set_destination_marker(str(marker))
    runner.dispatch(_job(failures=0, wrote=str(tmp_path / "first")))
    assert _wait(lambda: runner.saved_up_to(1))
    marker.unlink()  # the share dropped and left an empty mount point
    runner.dispatch(_job(failures=0, wrote=str(tmp_path / "second")))
    assert _wait(lambda: runner.save_status().state == "held")
    assert not (tmp_path / "second").exists(), "nothing is written into a folder that is not the acquisition's"
    assert "acquisition's folder is not there" in runner.save_status().error
    marker.write_text("{}")  # the share is back
    assert _wait(lambda: runner.saved_up_to(2))
    assert (tmp_path / "second").exists()


def test_a_held_runner_that_was_killed_can_still_be_shut_down(runner, tmp_path):
    """The acquisition kills a runner that still holds a save when it is stopped, then shuts it down. While held
    the runner waits between two attempts: were that a wait on the shutdown event, setting the event after the
    kill would block for ever (a multiprocessing Event waits for its waiters, and this one is dead)."""
    full = tmp_path / "disk_full"
    full.write_text("")
    runner.dispatch(_job(while_exists=str(full)))
    assert _wait(lambda: runner.save_status().state == "held")
    for _ in range(5):  # at several moments of its wait
        time.sleep(0.03)
    runner.kill()
    shutdown = threading.Thread(target=runner.shutdown, kwargs={"timeout_s": 5.0}, daemon=True)
    shutdown.start()
    shutdown.join(15)
    if shutdown.is_alive():
        runner._shutdown_event = None  # or the fixture's own shutdown would block as well
        pytest.fail("shutdown() does not return after the runner was killed")
    assert runner.finished_up_to(1) and not runner.saved_up_to(1)


def test_a_job_that_never_reached_the_runner_gives_back_its_room_in_the_queue(tmp_path):
    """The room is counted in jobs and in image bytes. With the bytes not given back, the acquisition waits for
    room that never comes."""
    import numpy as np

    from control.core.backpressure import BackpressureController
    from control.core.job_processing import JobImage

    controller = BackpressureController(max_jobs=100, max_mb=1000.0)
    runner = JobRunner(
        bp_pending_jobs=controller.pending_jobs_value,
        bp_pending_bytes=controller.pending_bytes_value,
        bp_capacity_event=controller.capacity_event,
    )
    runner.start()
    try:
        assert runner.wait_ready(30)

        def job(megabytes, **kwargs):
            image = JobImage(image_array=np.zeros(megabytes * 1024 * 1024, np.uint8))
            return FailsThenSavesJob(capture_info=None, capture_image=image, save_settings=FAST, failures=0, **kwargs)

        runner.dispatch(job(1))
        lost = job(3)
        lost.capture_info = lambda: None  # cannot be pickled
        runner.dispatch(lost)
        runner.dispatch(job(2, wrote=str(tmp_path / "third")))
        assert _wait(lambda: (tmp_path / "third").exists())
        assert _wait(lambda: not runner.has_pending())
        assert controller.get_pending_jobs() == 0
        assert controller.get_pending_mb() == 0.0
    finally:
        runner.shutdown(timeout_s=5.0)
