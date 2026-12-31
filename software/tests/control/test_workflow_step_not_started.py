"""The window tells the workflow runner that an acquisition step could not start (and not that a run has finished).

The real methods, with a stand-in for the window (building the whole window in a test leaves threads behind).
"""

import types
from unittest.mock import MagicMock

import pytest

import control._def  # noqa: F401 - loads the configuration (the import of the window needs it)
import control.gui_hcs

Window = control.gui_hcs.HighContentScreeningGui


@pytest.mark.parametrize(
    "report",
    [
        lambda window: Window._fail_workflow_acquisition(window, "Failed to load settings from 'plan.yaml'"),
        Window._handle_acquisition_tab_error,  # the tab on screen runs no acquisition
    ],
)
def test_a_step_that_could_not_start_is_reported_as_not_started(report):
    runner = MagicMock()
    window = types.SimpleNamespace(log=MagicMock(), workflowRunner=runner)

    report(window)

    runner.signal_error.emit.assert_called_once()  # the person is told why
    runner.on_acquisition_not_started.assert_called_once_with()
    runner.on_acquisition_finished.assert_not_called()  # that one says a run was made and has ended
