"""A JobRunner subprocess ends by itself once the main process is gone. A forked one shares the main process's open files,
so a left-over one kept the single-instance lock: Squid refused to start again after a crash."""

import multiprocessing
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock

import psutil
import pytest

from control.core.job_processing import JobRunner
from control.single_instance import acquire_single_instance_lock

SOFTWARE_DIR = Path(__file__).resolve().parents[3]

pytestmark = pytest.mark.skipif(not hasattr(signal, "SIGKILL"), reason="kills the main process with SIGKILL")

# Takes the lock, starts a JobRunner, then dies as in a crash
MAIN_PROCESS = textwrap.dedent(
    """
    import multiprocessing, os, signal, struct, sys
    from control.core.job_processing import JobRunner
    from control.single_instance import acquire_single_instance_lock

    if __name__ == "__main__":
        start_method, lock_path, sending = sys.argv[1:]
        multiprocessing.set_start_method(start_method)
        result = acquire_single_instance_lock(lock_path)
        assert result.lock is not None
        runner = JobRunner()
        runner.start()
        assert runner.wait_ready(60)
        if sending == "half a job":
            os.write(runner._input_queue._writer.fileno(), struct.pack("!i", 1000) + b"x")
        print("runner", runner.pid, flush=True)
        os.kill(os.getpid(), signal.SIGKILL)
    """
)


def _start_methods():
    # fork is what Linux uses; macOS cannot fork a process that has used its GUI libraries
    return ["fork", "spawn"] if sys.platform.startswith("linux") else ["spawn"]


def _is_running(process):
    try:
        return process is not None and process.is_running() and process.status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


@pytest.mark.parametrize("sending", ["nothing", "half a job"])
@pytest.mark.parametrize("start_method", _start_methods())
def test_the_runner_ends_and_the_lock_is_free_after_a_crash(tmp_path, start_method, sending):
    assert start_method in multiprocessing.get_all_start_methods()
    script = tmp_path / "main_process.py"
    script.write_text(MAIN_PROCESS)
    lock_path = str(tmp_path / "squid-test.lock")
    out = tmp_path / "out.txt"  # not a pipe: the runner inherits it, and reading a pipe would wait for the runner
    with open(out, "w") as f:
        process = subprocess.Popen(
            [sys.executable, str(script), start_method, lock_path, sending],
            cwd=SOFTWARE_DIR,
            env={**os.environ, "PYTHONPATH": str(SOFTWARE_DIR)},
            stdout=f,
            stderr=subprocess.STDOUT,
        )
        process.wait(timeout=120)
    pids = [int(line.split()[1]) for line in out.read_text().splitlines() if line.startswith("runner ")]
    assert len(pids) == 1, out.read_text()

    runner = psutil.Process(pids[0]) if psutil.pid_exists(pids[0]) else None
    try:
        # What the relaunched Squid does: it waits for the runner, then gets the lock
        result = acquire_single_instance_lock(lock_path)
        assert result.lock is not None
        result.lock.unlock()

        deadline = time.monotonic() + 30
        while _is_running(runner):
            assert time.monotonic() < deadline, "the runner outlived the main process"
            time.sleep(0.1)
    finally:
        if _is_running(runner):
            runner.kill()


def test_only_one_thread_closes_the_zarr_files(monkeypatch):
    """The last job ends just as the watching thread's grace period does: run() has claimed the clean-up."""
    exits = []
    monkeypatch.setattr(os, "_exit", exits.append)
    runner = MagicMock(MAIN_PROCESS_GONE_GRACE_S=0.01, _running_job=False)
    runner._loop_ended = threading.Event()
    runner._cleanup_claim = threading.Lock()
    runner._cleanup_claim.acquire()
    JobRunner._end_with_main_process(runner, MagicMock())
    runner._finalize_zarr_writers.assert_not_called()
    assert exits == []
