import pytest
from qtpy.QtWidgets import QMessageBox, QWidget

from control.widgets_windows_update import confirm_despite_windows_restart


def test_no_risk_asks_nothing(qtbot, monkeypatch):
    monkeypatch.setattr(QMessageBox, "exec_", lambda box: pytest.fail("no dialog expected"))
    assert confirm_despite_windows_restart(None)


@pytest.mark.parametrize("button, expected", [("Start Anyway", True), ("Cancel", False)])
def test_the_user_decides(qtbot, monkeypatch, button, expected):
    monkeypatch.setattr("squid.windows_update.restart_risks", lambda: ["Windows is waiting to restart."])

    def click(box):
        next(b for b in box.buttons() if button in b.text().replace("&", "")).click()

    monkeypatch.setattr(QMessageBox, "exec_", click)
    parent = QWidget()
    qtbot.addWidget(parent)
    assert confirm_despite_windows_restart(parent) is expected


@pytest.mark.parametrize("widget_class_name", ["FlexibleMultiPointWidget", "WellplateMultiPointWidget"])
@pytest.mark.parametrize("answer, ask, runs", [(False, True, False), (True, True, True), (False, False, True)])
def test_start_button_runs_only_if_the_user_agrees(monkeypatch, widget_class_name, answer, ask, runs):
    from unittest.mock import MagicMock

    import control.widgets as widgets

    questions = []
    monkeypatch.setattr(widgets, "confirm_despite_windows_restart", lambda parent: questions.append(1) or answer)
    stop_after_the_question = RuntimeError("past the question")
    widget = MagicMock()
    widget.base_path_is_set = True
    widget.multipointController.acquisition_in_progress.side_effect = stop_after_the_question

    toggle = getattr(widgets, widget_class_name).toggle_acquisition
    if runs:
        with pytest.raises(RuntimeError, match="past the question"):
            toggle(widget, True, ask_about_restart=ask)
    else:
        toggle(widget, True, ask_about_restart=ask)
        widget.btn_startAcquisition.setChecked.assert_called_once_with(False)
        widget.multipointController.acquisition_in_progress.assert_not_called()
    assert bool(questions) is ask
