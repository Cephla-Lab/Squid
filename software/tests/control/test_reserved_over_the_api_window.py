"""The window while the microscope is reserved over the API (the Core Service's reserve).

It shows a bar that says so, with a button that takes the microscope back, and every place in the window that starts
a run refuses before it changes anything. The acquisition controller refuses such a start too
(tests/control/test_start_reservation.py): what is tested here is that the window does not first replace the
channels, the regions and the experiment of the API client's run, and that each of them holds the controller's claim
for as long as it prepares its start (a reservation is refused for that span).

The real methods, with stand-ins for the window and the tabs (building the whole window in a test leaves threads
behind).
"""

import threading
import types
from contextlib import contextmanager
from unittest.mock import MagicMock

import pytest
from qtpy.QtWidgets import QMessageBox, QWidget

import control._def  # noqa: F401 - loads the configuration (the import of the window needs it)
import control.gui_hcs
import control.widgets as widgets
from control.core.multi_point_controller import StartClaim

RESERVED = "the microscope is reserved over the API"
Window = control.gui_hcs.HighContentScreeningGui


def _window(qtbot):
    bar = QWidget()
    qtbot.addWidget(bar)
    bar.setVisible(False)
    status_bar = MagicMock()
    window = types.SimpleNamespace(
        apiReservationWidget=bar,
        _reserved_over_the_api=False,
        take_back_from_the_api=None,
        statusBar=lambda: status_bar,
        _ram_monitor_should_show=False,
        _bp_monitor_should_show=False,
        warningErrorWidget=None,
        log=MagicMock(),
    )
    window._update_status_bar_visibility = lambda: Window._update_status_bar_visibility(window)
    status_bar.currentMessage.return_value = ""
    return window, bar, status_bar


def test_the_bar_is_shown_while_reserved_and_the_status_bar_with_it(qtbot):
    window, bar, status_bar = _window(qtbot)

    Window.set_reserved_over_the_api(window, True)
    assert not bar.isHidden()
    status_bar.setVisible.assert_called_with(True)  # the status bar is hidden while nothing is in it

    Window.set_reserved_over_the_api(window, False)
    assert bar.isHidden()
    status_bar.setVisible.assert_called_with(False)


def test_take_back_asks_the_service_and_says_nothing_when_it_is_done(qtbot, monkeypatch):
    window, _, _ = _window(qtbot)
    asked = []
    window.take_back_from_the_api = lambda: asked.append(True)  # returns None: the window has the microscope again
    told = []
    monkeypatch.setattr(QMessageBox, "information", lambda *args: told.append(args))

    Window._take_back_from_the_api(window)

    assert asked == [True] and told == []


def test_take_back_tells_the_person_why_the_reservation_stays(qtbot, monkeypatch):
    window, _, _ = _window(qtbot)
    window.take_back_from_the_api = lambda: "A run that was started over the API is in progress."
    told = []
    monkeypatch.setattr(QMessageBox, "information", lambda *args: told.append(args[-1]))

    Window._take_back_from_the_api(window)

    assert told == ["A run that was started over the API is in progress."]


# ---- the tabs -----------------------------------------------------------------------------------------------------


def _controller(refusal=None):
    """A stand-in acquisition controller whose claim answers `refusal`, and the order of what happened on it."""
    controller = MagicMock()
    timeline = []

    @contextmanager
    def preparing_a_start(starter=None):
        timeline.append("claimed")
        try:
            yield StartClaim(refusal)
        finally:
            timeline.append("claim ended")

    controller.preparing_a_start.side_effect = preparing_a_start
    controller.run_acquisition.side_effect = lambda *args, **kwargs: timeline.append("run_acquisition")
    return controller, timeline


def _tab(refusal=None):
    controller, timeline = _controller(refusal)
    tab = MagicMock()
    tab.multipointController = controller
    tab.base_path_is_set = True
    return tab, controller, timeline


def _only_claimed(controller) -> bool:
    return [call[0] for call in controller.method_calls] == ["preparing_a_start"]


TABS = pytest.mark.parametrize("tab_class", [widgets.WellplateMultiPointWidget, widgets.FlexibleMultiPointWidget])


@TABS
def test_start_is_refused_before_the_tab_changes_anything(tab_class, monkeypatch):
    tab, controller, _ = _tab(RESERVED)
    boxes = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: boxes.append(args))

    tab_class.toggle_acquisition(tab, True)

    assert _only_claimed(controller)  # no channels, no regions, no experiment, no start
    tab.btn_startAcquisition.setChecked.assert_called_once_with(False)  # the button comes back up
    assert RESERVED in tab._log.warning.call_args[0][0]  # the window's status bar shows warnings
    assert boxes == []  # and never a message box: a workflow's start has nobody there to close one


@TABS
def test_snap_images_is_refused_before_the_tab_changes_anything(tab_class):
    tab, controller, _ = _tab(RESERVED)

    tab_class.on_snap_images(tab)

    assert _only_claimed(controller)
    assert RESERVED in tab._log.warning.call_args[0][0]
    tab.btn_startAcquisition.setChecked.assert_not_called()  # it may read Stop, for a run that the API started


@TABS
def test_stop_still_works_while_reserved(tab_class):
    """A run started over the API from a file shows in its tab, whose button reads Stop: the person at the microscope
    must be able to stop it."""
    tab, controller, _ = _tab(RESERVED)

    tab_class.toggle_acquisition(tab, False)

    controller.request_abort_aquisition.assert_called_once_with()


@TABS
def test_start_holds_the_claim_from_before_its_question_until_it_is_done(tab_class, monkeypatch):
    """The question about a pending Windows restart can stay open for minutes. A reservation made in that time, and a
    run started over the API, would have its channels and its experiment replaced when the person answers: the claim
    is held across the question, so no reservation can be made."""
    tab, controller, timeline = _tab()
    monkeypatch.setattr(widgets, "confirm_despite_windows_restart", lambda parent: timeline.append("question") or True)

    def in_progress():  # the first thing the start asks of the controller after the question
        timeline.append("controller asked")
        raise RuntimeError("far enough")

    controller.acquisition_in_progress.side_effect = in_progress

    with pytest.raises(RuntimeError, match="far enough"):
        tab_class.toggle_acquisition(tab, True)

    assert timeline == ["claimed", "question", "controller asked", "claim ended"]


@TABS
def test_snap_images_holds_the_claim_until_its_run_is_started(tab_class):
    tab, controller, timeline = _tab()

    tab_class.on_snap_images(tab)

    assert timeline == ["claimed", "run_acquisition", "claim ended"]
    controller.run_acquisition.assert_called_once_with(acquire_current_fov=True)


def test_a_stand_in_controller_that_knows_nothing_of_reservations_starts():
    """Tests all over the suite hand the tabs a MagicMock for the controller: it must read as "nothing reserved"."""
    tab = MagicMock()
    tab.base_path_is_set = True

    widgets.WellplateMultiPointWidget.on_snap_images(tab)

    tab.multipointController.run_acquisition.assert_called_once_with(acquire_current_fov=True)


# ---- a workflow ---------------------------------------------------------------------------------------------------


def _workflow_window(tab, refusal=None):
    controller, timeline = _controller(refusal)
    failed = []
    window = types.SimpleNamespace(
        log=MagicMock(),
        multipointController=controller,
        recordTabWidget=types.SimpleNamespace(currentWidget=lambda: tab),
        _fail_workflow_acquisition=failed.append,
    )
    window._load_and_start_for_workflow = lambda path: Window._load_and_start_for_workflow(window, path)
    return window, timeline, failed


def test_a_workflow_s_acquisition_step_that_is_refused_fails_at_once(qtbot):
    """A step that is refused without a word leaves the workflow waiting for the end of a run that never began."""
    tab = MagicMock()
    window, _, failed = _workflow_window(tab, RESERVED)

    Window._run_acquisition_for_workflow(window, "/plans/acquisition.yaml")

    assert failed == [f"Acquisition not started: {RESERVED}"]
    assert tab.method_calls == []  # the file was not loaded into the tab, and nothing was started


def test_a_workflow_s_acquisition_step_holds_the_claim_from_the_file_to_the_start(qtbot):
    """Loading the file into the tab replaces the tab's wells and channels: no reservation from before that until the
    tab's Start has run."""
    tab = MagicMock()
    window, timeline, failed = _workflow_window(tab)
    tab._load_acquisition_yaml.side_effect = lambda path: timeline.append("file loaded") or True
    tab.btn_startAcquisition.isChecked.return_value = False
    tab.toggle_acquisition.side_effect = lambda *args, **kwargs: timeline.append("tab's Start")

    Window._run_acquisition_for_workflow(window, "/plans/acquisition.yaml")

    assert failed == []
    assert timeline == ["claimed", "file loaded", "tab's Start", "claim ended"]


def _window_that_starts_workflows(refusal=None):
    controller, timeline = _controller(refusal)
    runner = MagicMock()
    runner.start.side_effect = lambda: timeline.append("workflow started")
    window = types.SimpleNamespace(
        log=MagicMock(),
        multipointController=controller,
        workflowRunner=runner,
        workflowRunnerDialog=MagicMock(),
        _set_workflow_controls_enabled=MagicMock(),
        _get_actual_acquisition_path=None,
    )
    window._begin_workflow = lambda workflow: Window._begin_workflow(window, workflow)
    window._tell_workflow_not_started = lambda refusal: Window._tell_workflow_not_started(window, refusal)
    workflow = MagicMock()
    workflow.get_included_sequences.return_value = []
    return window, workflow, runner, timeline


def test_a_workflow_is_not_started_while_reserved(qtbot, monkeypatch):
    """Its acquisition steps would each be refused, and its scripts (fluidics) would run all the same."""
    window, workflow, runner, _ = _window_that_starts_workflows(RESERVED)
    told = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: told.append(args[-1]))

    Window._start_workflow(window, workflow)

    runner.start.assert_not_called()
    runner.set_workflow.assert_not_called()
    window.workflowRunnerDialog.set_running_state.assert_not_called()  # the dialog still offers Run
    assert len(told) == 1 and RESERVED in told[0]


def test_a_workflow_s_start_holds_the_claim_until_the_workflow_counts_as_running(qtbot):
    window, workflow, runner, timeline = _window_that_starts_workflows()

    Window._start_workflow(window, workflow)

    assert timeline == ["claimed", "workflow started", "claim ended"]


def test_a_workflow_counts_as_running_from_its_start_call():
    """The window says "a workflow is running" to someone who wants to reserve. Before, the runner said so only once
    its thread had begun: a reservation made in between took the workflow's runs away."""
    from control.workflow_runner import WorkflowRunner

    runner = WorkflowRunner()
    began, go_on = [], threading.Event()

    def run():
        began.append(runner.is_running())
        go_on.wait(10)
        runner._running = False

    runner._run = run
    runner.start()
    try:
        assert runner.is_running() is True
    finally:
        go_on.set()
        runner._thread.join(10)
    assert began == [True]


def test_no_workflow_set_leaves_the_runner_not_running(qtbot):
    from control.workflow_runner import WorkflowRunner

    runner = WorkflowRunner()
    with qtbot.waitSignal(runner.signal_workflow_finished, timeout=5000):
        runner.start()
    runner._thread.join(10)

    assert runner.is_running() is False


# ---- what the window answers to someone who wants to reserve ------------------------------------------------------


def _window_in_a_series(workflow_running=False, protocol_active=False, no_runner=False, no_protocol_tab=False):
    return types.SimpleNamespace(
        workflowRunner=None if no_runner else types.SimpleNamespace(is_running=lambda: workflow_running),
        fluidicsProtocolWidget=(
            None if no_protocol_tab else types.SimpleNamespace(is_run_active=lambda: protocol_active)
        ),
    )


def test_no_reservation_while_a_workflow_runs():
    assert Window._reservation_blocker(_window_in_a_series(workflow_running=True)) == (
        "a workflow is running in Squid's window"
    )


def test_no_reservation_while_a_fluidics_protocol_runs():
    """Running, pausing, paused or held for a person: its next imaging step starts a run."""
    assert Window._reservation_blocker(_window_in_a_series(protocol_active=True)) == (
        "a fluidics protocol is running in Squid's window"
    )


def test_a_reservation_is_not_blocked_by_an_idle_window():
    assert Window._reservation_blocker(_window_in_a_series()) is None
    assert Window._reservation_blocker(_window_in_a_series(no_runner=True, no_protocol_tab=True)) is None


def test_a_fluidics_protocol_is_not_started_while_reserved():
    """Its fluidics steps would run, and its first imaging step would be refused."""
    controller = MagicMock()
    controller.acquisition_in_progress.return_value = False
    controller.start_reservation_refusal.return_value = RESERVED
    window = types.SimpleNamespace(multipointController=controller, workflowRunner=None, fluidicsDisplayTab=None)

    assert Window._fluidics_busy_check(window) == RESERVED

    controller.start_reservation_refusal.return_value = None
    assert Window._fluidics_busy_check(window) is None
