"""Where the save subprocess (JobRunner) logs, and how a failed job is reported.

The subprocess for the NEXT acquisition is started while the current one runs (pre-warming). On Linux it is forked,
so it used to inherit the log files open at that moment (the acquisition's acquisition.log, a protocol run's
run.log) and to write its lines for the next acquisition into them: one run's save failures, with their tracebacks,
ended up in the log of the run before it.

The subprocess now leaves those files alone, and the traceback of a failed job comes back with its result, so the
main process logs it into the files of the acquisition the job belongs to.
"""

import multiprocessing
from unittest.mock import MagicMock

import pytest

import squid.logging
from control.core.job_processing import JobImage, JobResult, JobRunner, ThrowImmediatelyJob
from control.core.multi_point_worker import MultiPointWorker


def _failing_job() -> ThrowImmediatelyJob:
    return ThrowImmediatelyJob(capture_info=None, capture_image=JobImage(image_array=None))


@pytest.fixture
def runner():
    runner = JobRunner()
    yield runner
    if runner.is_alive():
        runner.shutdown(timeout_s=3)


@pytest.mark.skipif(multiprocessing.get_start_method() != "fork", reason="only a forked subprocess inherits log files")
def test_a_save_subprocess_started_during_one_run_writes_nothing_into_that_runs_log(tmp_path, runner):
    earlier_run_log = tmp_path / "run_A" / "run.log"
    handler = squid.logging.add_file_handler(str(earlier_run_log))
    try:
        runner.start()  # as pre-warming does, while the earlier run is under way
        assert runner.wait_ready(20)
    finally:
        squid.logging.remove_handler(handler)  # the earlier run ends

    job = _failing_job()
    runner.dispatch(job)  # a later run uses the subprocess; its job fails
    result = runner.output_queue().get(timeout=20)
    assert result.job_id == job.job_id and result.exception is not None
    runner.shutdown(timeout_s=3)  # the subprocess has ended: whatever it wrote is in the file

    written = earlier_run_log.read_text(encoding="utf-8")
    assert job.job_id not in written, "the later run's failed job is in the earlier run's log"
    assert "JobRunner subprocess started" not in written


def test_a_failed_job_comes_back_with_the_traceback_from_the_subprocess(runner):
    runner.start()
    job = _failing_job()
    runner.dispatch(job)

    result = runner.output_queue().get(timeout=20)

    assert result.exception_traceback.startswith("Traceback (most recent call last):")
    assert "ThrowImmediatelyJobException: ThrowImmediatelyJob threw" in result.exception_traceback


def _worker() -> MultiPointWorker:
    w = MultiPointWorker.__new__(MultiPointWorker)
    w._log = MagicMock()
    w._acquisition_error_count = 0
    w._slack_notifier = None
    return w


def test_the_main_process_logs_a_failed_jobs_traceback_with_the_failure():
    w = _worker()
    traceback_text = 'Traceback (most recent call last):\n  File "job_processing.py", line 1, in run\nOSError: disk\n'

    ok = w._summarize_job_result(
        JobResult(job_id="job-7", result=None, exception=OSError("disk"), exception_traceback=traceback_text)
    )

    assert ok is False and w._acquisition_error_count == 1
    (logged,) = [str(c.args[0]) for c in w._log.error.call_args_list]
    assert "job-7" in logged and "disk" in logged
    assert traceback_text.rstrip() in logged, "the acquisition's own log gets the traceback"


def test_a_failed_job_without_a_traceback_is_still_reported():
    w = _worker()

    ok = w._summarize_job_result(JobResult(job_id="job-8", result=None, exception=OSError("disk")))

    assert ok is False and w._acquisition_error_count == 1
    (logged,) = [str(c.args[0]) for c in w._log.error.call_args_list]
    assert logged == "Error while running job job-8: disk"


def test_removing_the_added_file_handlers_leaves_the_session_log_attached(tmp_path):
    root = squid.logging.get_logger()
    before = list(root.handlers)
    assert squid.logging.add_file_logging(str(tmp_path / "session" / "main.log"))
    session_handlers = [h for h in root.handlers if h not in before]
    try:
        squid.logging.add_file_handler(str(tmp_path / "run_A" / "run.log"))
        squid.logging.add_file_handler(str(tmp_path / "run_A" / "acquisition.log"))

        squid.logging.remove_added_file_handlers()

        assert [h for h in root.handlers if h not in before] == session_handlers
    finally:
        for h in [h for h in root.handlers if h not in before]:
            squid.logging.remove_handler(h)
