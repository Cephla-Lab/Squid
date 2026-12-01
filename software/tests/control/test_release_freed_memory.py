"""Freed memory goes back to the operating system after an acquisition.

glibc keeps freed blocks of up to 32 MB for reuse instead of returning them, wherever a block still in use
lies above them in the heap. A hardware-sequenced burst is hundreds of frame-sized blocks: once it is freed
the process stays as large as its peak, and the save subprocess forked for the next acquisition ends up with
its own copy of all of it (bench 2026-12-01, 200-frame bursts at 2x2, two saved runs: 8.4 GB held between the
GUI and that subprocess, where software-sequenced runs of the same frames hold 4.6 GB).
"""

import gc
import platform
import sys
from unittest.mock import MagicMock

import numpy as np
import pytest

import control.core.multi_point_controller as multi_point_controller
from control.core.multi_point_controller import MultiPointController
from control.utils import release_freed_memory

_BLOCK = 12 * 1024 * 1024  # about one 2x2-binned frame of the 26 MP camera
_BLOCKS = 24


def _resident_bytes() -> int:
    with open("/proc/self/statm") as f:
        return int(f.read().split()[1]) * 4096


@pytest.mark.skipif(
    not sys.platform.startswith("linux") or platform.libc_ver()[0] != "glibc", reason="glibc keeps freed blocks"
)
def test_freed_blocks_below_one_still_in_use_are_given_back():
    np.ones(
        _BLOCK, dtype=np.uint8
    )  # the first block of a size is mapped on its own; freed, later ones come from the heap
    blocks = [np.ones(_BLOCK, dtype=np.uint8) for _ in range(_BLOCKS)]
    in_use = blocks.pop()  # the last one allocated stays, above the others
    del blocks
    gc.collect()
    held = _resident_bytes()
    freed = (_BLOCKS - 1) * _BLOCK

    released = release_freed_memory()
    after = _resident_bytes()

    if held - after < freed // 2 and not released:
        pytest.skip("this allocator had already returned the freed blocks")
    assert released
    assert held - after > 0.8 * freed
    assert in_use[0] == 1 and in_use[-1] == 1  # what is in use is untouched


def test_release_freed_memory_is_harmless_where_there_is_no_glibc(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    assert release_freed_memory() is False


def test_the_acquisition_thread_gives_freed_memory_back_once_the_worker_is_done(monkeypatch):
    events = []
    worker = MagicMock()
    worker.run.side_effect = lambda: events.append("worker ran")
    monkeypatch.setattr(multi_point_controller, "release_freed_memory", lambda: events.append("memory released"))
    controller = MultiPointController.__new__(MultiPointController)
    controller._stage_motion_hold = None  # the run reported its end: nothing left to give back

    controller._run_worker(worker, hold=object())

    assert events == ["worker ran", "memory released"]


def test_freed_memory_is_given_back_before_the_spare_save_subprocess_is_forked(monkeypatch):
    """The fork is where kept memory costs twice: the child shares the parent's pages, and keeps the old
    copy of every one the parent rewrites afterwards. By the time the next acquisition starts the GUI has
    long freed the last frames of the one before, which it was still showing when that one's thread ended."""
    import control.core.backpressure
    import control.core.job_processing

    events = []

    class FakeJobRunner:
        def __init__(self, **kwargs):
            pass

        def start(self):
            events.append("spare forked")

    monkeypatch.setattr(control.core.job_processing, "JobRunner", FakeJobRunner)
    monkeypatch.setattr(control.core.backpressure, "create_backpressure_values", lambda: (None, None, None))
    monkeypatch.setattr(multi_point_controller, "release_freed_memory", lambda: events.append("memory released"))
    controller = MultiPointController.__new__(MultiPointController)
    controller._log = MagicMock()

    controller._start_prewarmed_job_runner()

    assert events == ["memory released", "spare forked"]
