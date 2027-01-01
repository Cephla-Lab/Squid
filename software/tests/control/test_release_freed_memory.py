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
import threading
from unittest.mock import MagicMock

import numpy as np
import pytest
from qtpy.QtCore import QObject

import control.microscope
import control.utils
import tests.control.gui_test_stubs as gts
from control.core.memory_profiler import get_process_memory_mb
from control.core.multi_point_controller import MultiPointController
from control.utils import release_freed_memory

_BLOCK_MB = 12  # about one 2x2-binned frame of the 26 MP camera
_BLOCKS = 24


@pytest.mark.skipif(
    not sys.platform.startswith("linux") or platform.libc_ver()[0] != "glibc", reason="glibc keeps freed blocks"
)
def test_freed_blocks_below_one_still_in_use_are_given_back():
    block = _BLOCK_MB * 1024 * 1024
    np.ones(
        block, dtype=np.uint8
    )  # the first block of a size is mapped on its own; freed, later ones come from the heap
    blocks = [np.ones(block, dtype=np.uint8) for _ in range(_BLOCKS)]
    in_use = blocks.pop()  # the last one allocated stays, above the others
    allocated = get_process_memory_mb()
    del blocks
    gc.collect()
    held = get_process_memory_mb()
    freed_mb = (_BLOCKS - 1) * _BLOCK_MB
    returned_on_free = max(allocated - held, 0)
    if returned_on_free > freed_mb / 2:
        pytest.skip("this allocator returned the freed blocks on its own")

    assert release_freed_memory()

    # Measured against what the allocator still kept: one that returns part of the blocks on free leaves less.
    assert held - get_process_memory_mb() > 0.8 * (freed_mb - returned_on_free)
    assert in_use[0] == 1 and in_use[-1] == 1  # what is in use is untouched


def test_release_freed_memory_is_harmless_where_there_is_no_glibc(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    assert release_freed_memory() is False


def test_the_acquisition_thread_gives_freed_memory_back_once_the_worker_is_done(monkeypatch):
    events = []
    worker = MagicMock()
    worker.run.side_effect = lambda: events.append("worker ran")
    monkeypatch.setattr(control.utils, "release_freed_memory", lambda: events.append("memory released"))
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
    monkeypatch.setattr(control.utils, "release_freed_memory", lambda: events.append("memory released"))
    controller = MultiPointController.__new__(MultiPointController)
    controller._log = MagicMock()

    controller._start_prewarmed_job_runner()

    assert events == ["memory released", "spare forked"]


class _FrameViewer(QObject):
    """Stands for the GUI widgets that show a frame: a slot on the GUI thread."""

    def __init__(self, events):
        super().__init__()
        self._events = events

    def show(self, image):
        self._events.append("frame shown")


def test_the_gui_gives_freed_memory_back_once_it_has_shown_the_runs_last_frames(qtbot, monkeypatch):
    """The last frames of a run are still queued for the GUI thread when the acquisition thread ends (each one
    held by its queued signal), so a release on that thread comes too early for them. Bench 2026-12-01, one
    unsaved run of 200-frame bursts: 4.65 GB still held afterwards, where 2.47 GB is in use."""
    scope = control.microscope.Microscope.build_from_global_config(True)
    controller = gts.get_test_qt_multi_point_controller(scope)
    events = []  # from here on: building the controller already released once, before forking its spare job runner
    monkeypatch.setattr(
        control.utils,
        "release_freed_memory",
        lambda: events.append(("memory released", threading.current_thread() is threading.main_thread())),
    )
    viewer = _FrameViewer(events)
    controller.image_to_display.connect(viewer.show)
    worker = MagicMock()
    # A frame of the run's last burst, emitted from the acquisition thread as the worker does.
    worker.run.side_effect = lambda: controller.image_to_display.emit(np.zeros((4, 4), dtype=np.uint16))

    thread = threading.Thread(target=controller._run_worker, args=(worker, object()))
    thread.start()
    thread.join()
    assert events == []  # the frame and the release are both queued for the GUI thread; nothing has run yet

    qtbot.waitUntil(lambda: len(events) >= 2, timeout=5000)
    assert events == ["frame shown", ("memory released", True)]
