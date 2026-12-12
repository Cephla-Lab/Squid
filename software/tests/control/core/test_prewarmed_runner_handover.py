"""Which acquisition takes the spare (pre-warmed) save subprocess.

The controller keeps one save subprocess warmed up ahead of time. When an acquisition starts it hands that
spare to the worker and forks the next one. An acquisition that saves nothing runs no save jobs: handed the
spare it neither uses it nor shuts it down, so every such acquisition left one more process behind, each
owning a copy of what the GUI held when it was forked (bench 2026-11-28: one more per unsaved run).
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

import control._def
from control.core.multi_point_controller import MultiPointController


def _bare_controller():
    controller = MultiPointController.__new__(MultiPointController)
    controller._prewarmed_job_runner = "the spare"
    controller._prewarmed_bp_values = "its backpressure values"
    controller._start_prewarmed_job_runner = MagicMock()
    return controller


def test_an_acquisition_that_saves_nothing_leaves_the_spare_for_the_next_one():
    controller = _bare_controller()

    assert controller._job_runner_for_acquisition(SimpleNamespace(skip_saving=True)) == (None, None)

    assert controller._prewarmed_job_runner == "the spare"
    assert controller._prewarmed_bp_values == "its backpressure values"
    controller._start_prewarmed_job_runner.assert_not_called()


def test_an_acquisition_that_saves_takes_the_spare_and_the_next_one_is_started(monkeypatch):
    monkeypatch.setattr(control._def.Acquisition, "USE_MULTIPROCESSING", True)
    controller = _bare_controller()

    assert controller._job_runner_for_acquisition(SimpleNamespace(skip_saving=False)) == (
        "the spare",
        "its backpressure values",
    )

    assert controller._prewarmed_job_runner is None and controller._prewarmed_bp_values is None
    controller._start_prewarmed_job_runner.assert_called_once()
