import shutil
import threading
import time
from types import SimpleNamespace

import pytest
from qtpy.QtCore import QTimer
from qtpy.QtWidgets import QDialog

import control.widgets_fluidics.protocol_widget as protocol_widget_module
from control.core.fluidics_protocol import manifest as manifest_io
from control.core.fluidics_protocol.events import RunnerState
from control.core.fluidics_protocol.ports import ImagingResult
from control.models.fluidics_protocol import ProtocolFile
from control.widgets_fluidics.protocol_tab import ProtocolTab
from control.widgets_fluidics.protocol_widget import FluidicsProtocolWidget
from tests.control.core.fluidics_protocol.fakes import FakeFluidicsPort, FakeImagingPort, wait_until

SETTINGS = {"channels": ["A"], "z_stack": {"nz": 1}}
COORDS = {"regions": [{"name": "A1", "fovs": [[1.0, 2.0, 3.0]]}]}


def _protocol():
    return ProtocolFile(
        name="demo",
        imaging={"settings": {"cur": SETTINGS}, "coordinates": {"cur": COORDS}},
        sequences=[
            {
                "type": "flow_reagent",
                "round": "R01",
                "name": "probe",
                "fluidic_port": 1,
                "flow_rate": 500,
                "volume": 500,
            },
            {
                "type": "imaging",
                "round": "R01",
                "name": "image",
                "folder": "image",
                "settings": "cur",
                "coordinates": "cur",
            },
            {
                "type": "flow_reagent",
                "round": "R01",
                "name": "rinse",
                "fluidic_port": 2,
                "flow_rate": 500,
                "volume": 300,
            },
        ],
    )


@pytest.fixture
def quiet_dialogs(monkeypatch):
    monkeypatch.setattr(protocol_widget_module.PreflightDialog, "exec_", lambda self: QDialog.Accepted)
    monkeypatch.setattr(protocol_widget_module.RecoveryDialog, "exec_", lambda self: QDialog.Accepted)
    monkeypatch.setattr(
        protocol_widget_module.QMessageBox,
        "question",
        staticmethod(lambda *a, **k: protocol_widget_module.QMessageBox.Yes),
    )
    warnings = []
    monkeypatch.setattr(
        protocol_widget_module.QMessageBox,
        "warning",
        staticmethod(lambda _p, title, text: warnings.append((title, text))),
    )
    monkeypatch.setattr(protocol_widget_module.QMessageBox, "information", staticmethod(lambda *a, **k: None))
    return warnings


@pytest.fixture
def widget(qtbot, tmp_path, monkeypatch, quiet_dialogs, fluidics_config_path):
    monkeypatch.chdir(tmp_path)
    service = SimpleNamespace(initialized=True)
    tab = ProtocolTab(SimpleNamespace(initialized=False, default_config_path=fluidics_config_path))
    qtbot.addWidget(tab)
    tab.set_protocol(_protocol())
    imaging = FakeImagingPort()
    fluidics = FakeFluidicsPort()
    w = FluidicsProtocolWidget(service, tab, imaging_port=imaging)
    qtbot.addWidget(w)
    w.set_fluidics_port(fluidics)
    save_to = tmp_path / "runs"
    save_to.mkdir()
    w.save_to_edit.setText(str(save_to))
    w.run_name_edit.setText("liver")
    return w, fluidics, imaging, save_to


def test_start_runs_a_protocol_to_completion(qtbot, widget):
    w, fluidics, imaging, save_to = widget
    started = []
    w.signal_acquisition_started.connect(started.append)

    w.start_run()
    assert w.runner is not None
    assert started == [True]
    assert wait_until(lambda: w.runner.outcome is not None, timeout=15)
    assert w.runner.outcome == "finished"
    qtbot.waitUntil(lambda: started == [True, False], timeout=5000)

    run_dir = next(save_to.glob("liver_*"))
    manifest = manifest_io.read_manifest(run_dir)
    assert manifest.status == "finished"
    assert [s.kind for s in manifest.steps] == ["fluidics", "imaging", "fluidics"]
    assert len(imaging.requests) == 1 and imaging.requests[0].folder == "R01_image"
    assert w.protocol_tab.add_step_button.isEnabled()  # unlocked again
    assert w.running_box.isHidden() and not w.idle_box.isHidden()  # the stale status card leaves


def test_a_failed_fluidics_step_shows_the_held_panel_and_restart_recovers(qtbot, widget):
    w, _fluidics, imaging, save_to = widget
    fluidics = FakeFluidicsPort(script=[("failed", 0, "Flow fault on syringe_draw"), ("finished",), ("finished",)])
    w.set_fluidics_port(fluidics)
    notes = []
    w.signal_run_notification.connect(notes.append)

    w.start_run()
    qtbot.waitUntil(lambda: not w.held_box.isHidden() or w.runner.outcome is not None, timeout=15000)
    assert w.runner.state == RunnerState.HELD
    assert any("Flow fault" in n for n in notes)

    w.runner.hold_action(protocol_widget_module.HoldAction.RESTART)
    assert wait_until(lambda: w.runner.outcome == "finished", timeout=15)
    qtbot.waitUntil(lambda: w.held_box.isHidden(), timeout=5000)


def test_abort_run_button_stops_the_run(qtbot, widget):
    w, _fluidics, imaging, save_to = widget
    fluidics = FakeFluidicsPort(script=[("hold",)])
    w.set_fluidics_port(fluidics)

    w.start_run()
    assert wait_until(lambda: len(fluidics.starts) == 1, timeout=10)
    w._abort_run_clicked()
    assert wait_until(lambda: w.runner.outcome == "stopped", timeout=15)


def test_guard_refuses_without_a_port_or_names(qtbot, widget, quiet_dialogs):
    w, fluidics, imaging, save_to = widget
    w.run_name_edit.setText("")
    w.start_run()
    assert w.runner is None
    assert quiet_dialogs and "run a name" in quiet_dialogs[-1][1]


def test_recovery_reopens_a_crashed_run_held(qtbot, widget):
    w, fluidics, imaging, save_to = widget
    w.start_run()
    assert wait_until(lambda: w.runner.outcome is not None, timeout=15)
    assert w.runner.wait(15)  # its last write is on disk: it cannot land on the record written below
    run_dir = next(save_to.glob("liver_*"))
    crashed = manifest_io.read_manifest(run_dir)
    crashed.status = "running"
    crashed.pid = 2**22 - 7
    crashed.cursor.step, crashed.cursor.attempt, crashed.cursor.sequence = 0, 1, 0
    crashed.steps[0].attempts[0].outcome = None
    manifest_io.write_manifest(run_dir, crashed)
    first_runner = w.runner

    from control.models.fluidics_protocol import ProtocolFile as _PF

    w.protocol_tab.set_protocol(_PF(name="unrelated"))
    w.offer_recovery()
    assert w.runner is not first_runner
    assert w.protocol_tab.protocol.name == "demo"  # the run's protocol, not the open one
    qtbot.waitUntil(lambda: w.runner.state == RunnerState.HELD, timeout=15000)
    assert w.runner.hold.reason == "recovered"
    w.runner.hold_action(protocol_widget_module.HoldAction.END)
    assert wait_until(lambda: w.runner.outcome == "stopped", timeout=15)


def _a_run_that_stopped_after_its_last_step(w, save_to):
    """Run the protocol to its end, then put its record back to what the last step's own write leaves on disk
    before the end of the run is written."""
    w.start_run()
    assert w.runner.wait(15)  # the end is on disk: a later write of this runner cannot replace the record below
    run_dir = next(save_to.glob("liver_*"))
    crashed = manifest_io.read_manifest(run_dir)
    crashed.status = "running"
    crashed.ended_at = None
    crashed.pid = 2**22 - 7
    crashed.cursor.step, crashed.cursor.attempt, crashed.cursor.sequence = None, 0, None
    manifest_io.write_manifest(run_dir, crashed)
    return run_dir, crashed


def test_recovery_of_a_run_past_its_last_step_closes_it_and_starts_nothing(qtbot, widget):
    # The GUI stopped after the last step was passed and before the run's end was written. Accepting the offer
    # must not start the protocol from its first step: the end is written, and nothing else happens.
    w, fluidics, imaging, save_to = widget
    run_dir, crashed = _a_run_that_stopped_after_its_last_step(w, save_to)
    first_runner = w.runner
    fluidics_starts, imaging_requests = len(fluidics.starts), len(imaging.requests)
    used_before = dict(w._since_init_ul)
    w.protocol_tab.set_protocol(ProtocolFile(name="being edited"))
    w.protocol_tab._dirty = True
    ends, runner_ends = [], []
    w.signal_run_closed.connect(lambda folder, outcome, ended_at: ends.append((folder, outcome, ended_at)))
    w.signal_run_finished.connect(lambda folder, outcome: runner_ends.append((folder, outcome)))

    w.offer_recovery()

    assert w.runner is first_runner and not w.is_run_active()  # no runner was made for it
    assert len(fluidics.starts) == fluidics_starts and len(imaging.requests) == imaging_requests
    closed = manifest_io.read_manifest(run_dir)
    assert closed.status == "finished" and closed.ended_at == crashed.heartbeat_at
    assert manifest_io.find_unfinished_runs(save_to) == []
    # The acquisition history learns the end, dated when the run ended and not when it was closed.
    assert ends == [(str(run_dir), "finished", crashed.heartbeat_at)] and runner_ends == []
    # What a person was doing is left alone: the protocol in the editor with its unsaved changes, and the
    # reagent count since Initialize (the run used its reagents before this start of Squid).
    assert w.protocol_tab.protocol.name == "being edited" and w.protocol_tab._dirty
    assert w._since_init_ul == used_before


def test_a_record_that_changed_under_the_recovery_dialog_starts_nothing(qtbot, widget, quiet_dialogs, monkeypatch):
    # The dialog said "nothing is left to run". While it was open the record became that of a run that has not
    # begun (an older copy put back). What is done must be what the dialog said: nothing is started.
    w, fluidics, imaging, save_to = widget
    run_dir, crashed = _a_run_that_stopped_after_its_last_step(w, save_to)
    first_runner = w.runner
    fluidics_starts, imaging_requests = len(fluidics.starts), len(imaging.requests)

    def accept_after_the_record_changed(dialog):
        not_begun = crashed.model_copy(deep=True)
        for step in not_begun.steps:
            step.attempts, step.skipped = [], False
        assert not not_begun.passed_last_step
        manifest_io.write_manifest(run_dir, not_begun)
        return QDialog.Accepted

    monkeypatch.setattr(protocol_widget_module.RecoveryDialog, "exec_", accept_after_the_record_changed)
    w.offer_recovery()

    assert w.runner is first_runner and not w.is_run_active()
    assert len(fluidics.starts) == fluidics_starts and len(imaging.requests) == imaging_requests
    assert quiet_dialogs and "changed while this dialog was open" in quiet_dialogs[-1][1]
    assert manifest_io.read_manifest(run_dir).status == "running"  # and nothing was written


def _a_run_that_stopped_in_its_first_step(w, save_to):
    w.start_run()
    assert w.runner.wait(15)
    run_dir = next(save_to.glob("liver_*"))
    crashed = manifest_io.read_manifest(run_dir)
    crashed.status = "running"
    crashed.ended_at = None
    crashed.pid = 2**22 - 7
    crashed.cursor.step, crashed.cursor.attempt, crashed.cursor.sequence = 0, 1, 0
    crashed.steps[0].attempts[0].outcome = None
    manifest_io.write_manifest(run_dir, crashed)
    return run_dir, crashed


def _not_begun(crashed):
    """The same run before its first step: a runner handed this record starts at the first step, with no hold."""
    not_begun = crashed.model_copy(deep=True)
    not_begun.cursor.step, not_begun.cursor.attempt, not_begun.cursor.sequence = None, 0, None
    for step in not_begun.steps:
        step.attempts, step.skipped = [], False
    assert not not_begun.passed_last_step
    return not_begun


@pytest.mark.parametrize("changes_during", ["the recovery dialog", "the restart warning"])
def test_a_resume_starts_nothing_when_the_record_is_no_longer_the_one_shown(
    qtbot, widget, quiet_dialogs, monkeypatch, changes_during
):
    # The dialog said "held at step 1". Before the start, the record became that of a run that has not begun.
    # Neither record has passed its last step, so a check of that alone sees no change; and the runner would
    # write the record it was given over the newer one. The last look is after the last dialog.
    w, fluidics, imaging, save_to = widget
    run_dir, crashed = _a_run_that_stopped_in_its_first_step(w, save_to)
    first_runner = w.runner
    fluidics_starts, imaging_requests = len(fluidics.starts), len(imaging.requests)
    w.protocol_tab.set_protocol(ProtocolFile(name="being edited"))
    replacement = _not_begun(crashed)

    def replace_the_record(answer):
        def answered(*_args):
            manifest_io.write_manifest(run_dir, replacement)
            return answer

        return answered

    if changes_during == "the recovery dialog":
        monkeypatch.setattr(protocol_widget_module.RecoveryDialog, "exec_", replace_the_record(QDialog.Accepted))
    else:
        monkeypatch.setattr(protocol_widget_module, "confirm_despite_windows_restart", replace_the_record(True))
    w.offer_recovery()

    assert w.runner is first_runner and not w.is_run_active()
    assert len(fluidics.starts) == fluidics_starts and len(imaging.requests) == imaging_requests
    assert quiet_dialogs and "changed while this dialog was open" in quiet_dialogs[-1][1]
    assert w.protocol_tab.protocol.name == "being edited"  # the editor is replaced only for a run that starts
    assert manifest_io.read_manifest(run_dir) == replacement  # and the newer record was not written over


def test_a_resume_starts_nothing_when_only_the_place_inside_the_step_changed(qtbot, widget, quiet_dialogs, monkeypatch):
    # The same step, one fluidics sequence further: a comparison of the step alone sees no change, and the runner
    # would resume from the earlier sequence. The whole record is compared.
    w, fluidics, imaging, save_to = widget
    run_dir, crashed = _a_run_that_stopped_in_its_first_step(w, save_to)
    first_runner = w.runner
    fluidics_starts = len(fluidics.starts)
    replacement = crashed.model_copy(deep=True)
    replacement.cursor.sequence = 1
    assert (replacement.cursor.step, replacement.passed_last_step) == (crashed.cursor.step, crashed.passed_last_step)

    def accept_after_the_record_changed(dialog):
        manifest_io.write_manifest(run_dir, replacement)
        return QDialog.Accepted

    monkeypatch.setattr(protocol_widget_module.RecoveryDialog, "exec_", accept_after_the_record_changed)
    w.offer_recovery()

    assert w.runner is first_runner and not w.is_run_active() and len(fluidics.starts) == fluidics_starts
    assert quiet_dialogs and "changed while this dialog was open" in quiet_dialogs[-1][1]
    assert manifest_io.read_manifest(run_dir) == replacement


@pytest.mark.parametrize("save_to_is_the_link", [False, True], ids=["Save to the folder", "Save to the link"])
@pytest.mark.parametrize("past_the_end", [True, False], ids=["a close", "a resume"])
def test_nothing_is_done_when_the_recorded_folder_has_become_another_folder(
    qtbot, widget, quiet_dialogs, monkeypatch, tmp_path, past_the_end, save_to_is_the_link
):
    # The run was started through a link to the Save to directory, so its record names the folder by the link.
    # While the dialog is open the link is pointed at a backup with an identical copy of the run. The record read
    # through the recorded path is then the same as before, and acting on that path would close or resume the
    # backup's run. With Save to at the folder itself, the record there now names another folder. With Save to
    # at the link, everything read through it is the backup's and agrees with itself: only which folder on the
    # disk the run was found in tells the two apart.
    w, fluidics, imaging, save_to = widget
    link = tmp_path / "current"
    link.symlink_to(save_to, target_is_directory=True)
    w.save_to_edit.setText(str(link))
    make = _a_run_that_stopped_after_its_last_step if past_the_end else _a_run_that_stopped_in_its_first_step
    run_dir, crashed = make(w, save_to)
    assert crashed.run_dir == str(link / run_dir.name)
    if not save_to_is_the_link:
        w.save_to_edit.setText(str(save_to))
    first_runner = w.runner
    fluidics_starts = len(fluidics.starts)
    backup = tmp_path / "backup"

    def accept_after_the_link_moved(dialog):
        shutil.copytree(save_to, backup)
        link.unlink()
        link.symlink_to(backup, target_is_directory=True)
        return QDialog.Accepted

    monkeypatch.setattr(protocol_widget_module.RecoveryDialog, "exec_", accept_after_the_link_moved)
    w.offer_recovery()

    assert w.runner is first_runner and not w.is_run_active() and len(fluidics.starts) == fluidics_starts
    assert quiet_dialogs and "changed while this dialog was open" in quiet_dialogs[-1][1]
    as_it_was = crashed.model_dump()
    assert manifest_io.read_manifest(run_dir).model_dump() == as_it_was
    assert manifest_io.read_manifest(backup / run_dir.name).model_dump() == as_it_was


@pytest.mark.parametrize("past_the_end", [True, False], ids=["a close", "a resume"])
def test_a_run_found_through_a_link_with_another_name_is_recovered(
    qtbot, widget, quiet_dialogs, monkeypatch, tmp_path, past_the_end
):
    # A folder of links to runs, each under a name of the lab's own: the run is found under a name that is not
    # the last part of the path its record names. It is the same folder, and it is recovered as on master.
    w, fluidics, imaging, save_to = widget
    make = _a_run_that_stopped_after_its_last_step if past_the_end else _a_run_that_stopped_in_its_first_step
    run_dir, crashed = make(w, save_to)
    by_slide = tmp_path / "by slide"
    by_slide.mkdir()
    (by_slide / "slide 42").symlink_to(run_dir, target_is_directory=True)
    w.save_to_edit.setText(str(by_slide))
    first_runner = w.runner

    w.offer_recovery()

    assert not [text for _, text in quiet_dialogs if "changed while this dialog was open" in text]
    if past_the_end:
        assert manifest_io.read_manifest(run_dir).status == "finished"
    else:
        assert w.runner is not first_runner and w.runner.manifest.run_name == crashed.run_name
        assert wait_until(lambda: w.runner.state == protocol_widget_module.RunnerState.HELD, timeout=15)
        w.runner.hold_action(protocol_widget_module.HoldAction.END)
        assert w.runner.wait(15)


def test_a_close_that_cannot_be_written_is_said_and_the_run_stays_unfinished(qtbot, widget, quiet_dialogs, monkeypatch):
    w, fluidics, imaging, save_to = widget
    run_dir, crashed = _a_run_that_stopped_after_its_last_step(w, save_to)
    ends = []
    w.signal_run_closed.connect(lambda folder, outcome, ended_at: ends.append((folder, outcome, ended_at)))

    def full_disk(path, data):
        raise OSError("No space left on device")

    monkeypatch.setattr(manifest_io, "atomic_write_json", full_disk)
    w.offer_recovery()

    assert quiet_dialogs and quiet_dialogs[-1][0] == "Cannot close the run"
    assert "No space left on device" in quiet_dialogs[-1][1] and "offered again" in quiet_dialogs[-1][1]
    assert ends == []
    monkeypatch.undo()
    assert [m.run_dir for m in manifest_io.find_unfinished_runs(save_to)] == [str(run_dir)]


def test_display_tab_initializes_and_builds_the_port(qtbot, tmp_path, monkeypatch):
    pytest.importorskip("fluidics")
    from control.fluidics_system import FluidicsService
    from control.widgets_fluidics.display_tab import FluidicsDisplayTab
    from control.widgets_fluidics.system_panel import SystemPanel

    monkeypatch.chdir(tmp_path)
    from tests.control.fluidics_test_config import TEC_CONFIG_YAML

    text = TEC_CONFIG_YAML
    config = tmp_path / "with_tec.yaml"
    config.write_text(text)
    monkeypatch.setattr(SystemPanel, "_INITIALIZE_KWARGS", {"instant": True})
    service = FluidicsService(default_config_path=str(config), simulated=True)
    tab = FluidicsDisplayTab(service)
    qtbot.addWidget(tab)
    try:
        with qtbot.waitSignal(tab.system_ready, timeout=15000):
            tab.system_panel.initialize_button.click()
        assert tab.fluidics_port is not None
        assert tab.temperature_tab is not None
        assert tab.tabs.tabText(1) == "Temperature"
        assert hasattr(tab, "manual_widget")  # the upstream fluidics.qt widget mounted
        tab.set_run_active(True)
        assert not tab.manual_group.isEnabled()
        tab.set_run_active(False)

        # one-off prime from the inline fields (no pop-ups), through the same library path
        # as any sequence; priming is minutes long even simulated, so the operator's Stop
        # button is what ends it.
        tab.ports_edit.setText("1-2")
        tab.wash_port_spin.setValue(1)
        tab.volume_spin.setValue(50)
        tab._quick_op("priming")
        assert tab.quick_op_active()
        assert not tab.prime_button.isEnabled() and not tab.ports_edit.isEnabled()
        assert not tab.stop_quick_button.isHidden()
        tab._stop_quick_op()
        qtbot.waitUntil(lambda: (tab._poll_quick_op() or not tab.quick_op_active()), timeout=30000)
        assert tab.prime_button.isEnabled() and tab.stop_quick_button.isHidden()
    finally:
        tab.shutdown()
        assert service.close() == []


class _GuiGatedImaging:
    """Completes only once a GUI-thread event fires - like the real QtImagingPort,
    whose acquisition_finished is a queued signal on the GUI thread."""

    def __init__(self):
        self.done = threading.Event()
        self.starts = []

    def start(self, request):
        self.starts.append(request)
        done = self.done

        class Handle:
            def wait(self, timeout):
                if done.wait(timeout):
                    return ImagingResult(end_reason="user_abort", image_count=0, folder=request.folder)
                return None

            def abort(self):
                pass

        return Handle()


def test_end_run_for_exit_pumps_the_event_loop_during_imaging(qtbot, widget):
    w, fluidics, _imaging, save_to = widget
    gated = _GuiGatedImaging()
    w.imaging_port = gated
    w.start_run()
    qtbot.waitUntil(lambda: len(gated.starts) == 1, timeout=15000)

    # The imaging step can only finish via this GUI-thread timer; a blocking
    # runner.wait() on the GUI thread would deadlock until the timeout.
    QTimer.singleShot(300, gated.done.set)
    assert w.end_run_for_exit(10)
    assert w.runner.outcome == "stopped"


def test_recovery_is_refused_while_the_controller_is_busy(qtbot, widget):
    w, fluidics, imaging, save_to = widget
    w.busy_check = lambda: "an acquisition is already in progress"
    w.offer_recovery()
    assert w.runner is None


def test_startup_recovery_waits_for_initialize(qtbot, widget, monkeypatch, quiet_dialogs):
    w, fluidics, imaging, save_to = widget
    w.fluidics_port = None
    dialogs = []
    monkeypatch.setattr(
        protocol_widget_module,
        "RecoveryDialog",
        lambda *a, **k: dialogs.append(a) or SimpleNamespace(exec_=lambda: QDialog.Rejected),
    )
    monkeypatch.setattr(
        protocol_widget_module.manifest_io, "find_unfinished_runs", lambda _d: [SimpleNamespace(run_dir="x")]
    )
    w.offer_recovery(startup=True)
    assert not dialogs and w.runner is None  # quiet: nothing actionable before Initialize
    w.offer_recovery()
    assert quiet_dialogs and "Initialize" in quiet_dialogs[-1][1]

    w.set_fluidics_port(fluidics)
    w.offer_recovery(startup=True)
    assert dialogs  # now the offer fires


def test_changing_the_save_to_directory_offers_recovery(qtbot, widget, monkeypatch, tmp_path):
    w, fluidics, imaging, save_to = widget
    offers = []
    monkeypatch.setattr(w, "offer_recovery", lambda startup=False: offers.append(startup))
    other = tmp_path / "other_runs"
    other.mkdir()
    w.save_to_edit.setText(str(other))
    w.save_to_edit.editingFinished.emit()
    assert offers == [True]


def test_running_shows_round_and_advances_the_sequence_highlight(qtbot, widget):
    from control.core.fluidics_protocol.events import SequenceProgress, StepStarted

    w, _fluidics, _imaging, _save_to = widget
    fstep = SimpleNamespace(
        kind="fluidics", round="R01", rows=[{"name": "probe"}, {"name": "rinse"}], row_indices=[0, 2]
    )
    w._resolved = SimpleNamespace(steps=[fstep])
    highlights = []
    w.protocol_tab.highlight_row = highlights.append

    w._on_runner_event(StepStarted(step_index=0, attempt=1, kind="fluidics", label="R01"))
    assert w._current_round == "R01"
    assert "R01" in w.round_label.text() and "probe" in w.sequence_label.text()
    assert highlights[-1] == 0  # first row of the step

    w._on_runner_event(SequenceProgress(step_index=0, position=1, total=2, label="R01"))
    assert "rinse" in w.sequence_label.text()
    assert highlights[-1] == 2  # advanced to the actual row flowing (row_indices[1]), not stuck on the first


def test_running_card_shows_elapsed_and_estimate(qtbot, widget):
    w, *_ = widget
    snap = SimpleNamespace(
        state=RunnerState.RUNNING, step_index=0, total_steps=2, elapsed_s=65, outcome=None, progress_fraction=None
    )
    w.runner = SimpleNamespace(snapshot=lambda: snap, run_dir="/tmp/run")
    # imaging priced at a rough 1 s/FOV, so the running card shows the fluidics+imaging total
    w._resolved = SimpleNamespace(fluidics_estimate_s=3600, imaging_estimate_s=123, total_estimate_s=3723)
    w._refresh()
    assert "elapsed 00:01:05" in w.elapsed_label.text()
    assert "est. 01:02:03" in w.elapsed_label.text()


def test_progress_bar_follows_the_run_progress_fraction(qtbot, widget):
    # the reported bug: during a long imaging step (step_index stuck at 0) the bar sat at 0%.
    # the bar now maps the snapshot's progress fraction, which advances with elapsed time.
    w, *_ = widget

    def snap(fraction, state=RunnerState.RUNNING):
        return SimpleNamespace(
            state=state, step_index=0, total_steps=5, elapsed_s=0.0, outcome=None, progress_fraction=fraction
        )

    w.runner = SimpleNamespace(snapshot=lambda: snap(0.0), run_dir="/tmp/run")
    w._refresh()
    assert w.progress_bar.value() == 0
    w.runner.snapshot = lambda: snap(0.5)  # halfway, still on step 0
    w._refresh()
    assert w.progress_bar.value() == 50  # moved even though the step index did not
    w.runner.snapshot = lambda: snap(1.0, RunnerState.ENDED)
    w._refresh()
    assert w.progress_bar.value() == 100  # the finished run reads full


def test_progress_bar_falls_back_to_steps_without_an_estimate(qtbot, widget):
    # progress_fraction is None (an unpriced plan), so the bar counts completed steps instead
    w, *_ = widget
    w.runner = SimpleNamespace(
        snapshot=lambda: SimpleNamespace(
            state=RunnerState.RUNNING, step_index=2, total_steps=4, elapsed_s=9.0, outcome=None, progress_fraction=None
        ),
        run_dir="/tmp/run",
    )
    w._refresh()
    assert w.progress_bar.maximum() == 4 and w.progress_bar.value() == 2


def test_run_lifecycle_signals(qtbot, widget):
    w, _fluidics, _imaging, save_to = widget
    fluidics = FakeFluidicsPort(script=[("hold",)])
    w.set_fluidics_port(fluidics)
    started, finished = [], []
    w.signal_run_started.connect(lambda run_dir, run_name: started.append((run_dir, run_name)))
    w.signal_run_finished.connect(lambda run_dir, outcome: finished.append((run_dir, outcome)))

    w.start_run()
    run_dir = str(next(save_to.glob("liver_*")))
    assert started == [(run_dir, "liver")]
    assert finished == []

    assert wait_until(lambda: len(fluidics.starts) == 1, timeout=10)
    w._abort_run_clicked()
    assert wait_until(lambda: w.runner.outcome == "stopped", timeout=15)
    qtbot.waitUntil(lambda: finished == [(run_dir, "stopped")], timeout=5000)
    assert started == [(run_dir, "liver")]


def test_held_for_text_counts_hours_and_minutes():
    assert protocol_widget_module.held_for_text(20) == "Held for less than a minute"
    assert protocol_widget_module.held_for_text(59 * 60 + 59) == "Held for 59 min"
    assert protocol_widget_module.held_for_text(7 * 3600 + 32 * 60 + 10) == "Held for 7 h 32 min"


@pytest.fixture
def record_tabs(qtbot, widget):
    """The widget as the GUI holds it: one page of a record QTabWidget whose height is fitted to its
    current page whenever the current tab changes (gui_hcs.resizeCurrentTab), next to another tab."""
    from qtpy.QtCore import Qt
    from qtpy.QtWidgets import QLabel, QSplitter, QTabWidget

    w = widget[0]
    tabs = QTabWidget()

    def fit_current_tab():
        height = tabs.currentWidget().sizeHint().height() + tabs.tabBar().height()
        tabs.resize(tabs.width(), height)
        tabs.setMaximumHeight(height)

    tabs.addTab(QLabel("acquisition settings"), "Wellplate Multipoint")
    tabs.addTab(w, "Fluidics Protocol")
    tabs.currentChanged.connect(fit_current_tab)
    splitter = QSplitter(Qt.Vertical)
    splitter.addWidget(tabs)
    splitter.addWidget(QLabel("navigation"))
    qtbot.addWidget(splitter)
    splitter.resize(500, 1200)
    splitter.show()
    yield tabs, fit_current_tab
    tabs.currentChanged.disconnect(fit_current_tab)
    w.setParent(None)  # the widget fixture owns and closes it


def _hold_on_a_flow_fault(qtbot, w):
    w.set_fluidics_port(
        FakeFluidicsPort(script=[("failed", 0, "Flow fault on syringe_draw"), ("finished",), ("finished",)])
    )
    w.start_run()
    qtbot.waitUntil(lambda: not w.held_box.isHidden() or w.runner.outcome is not None, timeout=15000)
    assert w.runner.state == RunnerState.HELD


def test_a_hold_brings_the_record_tab_to_the_front_and_alerts_the_window(qtbot, widget, record_tabs, monkeypatch):
    w = widget[0]
    tabs, _fit = record_tabs
    tabs.setCurrentIndex(0)
    tabs.setTabEnabled(1, False)
    alerts = []
    monkeypatch.setattr(protocol_widget_module.QApplication, "alert", staticmethod(lambda *a: alerts.append(a)))

    _hold_on_a_flow_fault(qtbot, w)
    assert tabs.currentWidget() is w and tabs.isTabEnabled(1)
    assert alerts and alerts[0][0] is w.window()
    w.runner.hold_action(protocol_widget_module.HoldAction.END)
    assert wait_until(lambda: w.runner.outcome == "stopped", timeout=15)


def test_the_record_tab_refits_so_the_held_panel_is_not_squeezed(qtbot, widget, record_tabs):
    # the tab's height was fitted to the idle panel when the tab was chosen; the HELD panel came later
    # and got 26 px of the ~200 it needs, its message and buttons cut off
    w = widget[0]
    tabs, fit_current_tab = record_tabs
    tabs.setCurrentWidget(w)
    fit_current_tab()
    w.signal_size_changed.connect(fit_current_tab)  # as gui_hcs connects it to resizeCurrentTab

    _hold_on_a_flow_fault(qtbot, w)
    qtbot.wait(50)
    from qtpy.QtWidgets import QPushButton

    parts = w.held_box.findChildren(QPushButton) + [w.held_for_label]
    assert len(parts) >= 4  # restart, skip, end + the held-for line
    for part in parts:
        # resizeCurrentTab's fit leaves out the tab pane's frame, a couple of px the layout takes from the panel
        assert part.height() >= part.sizeHint().height() - 4, part.text()
        assert part.visibleRegion().boundingRect().height() == part.height(), part.text()
    w.runner.hold_action(protocol_widget_module.HoldAction.END)
    assert wait_until(lambda: w.runner.outcome == "stopped", timeout=15)


def test_the_held_panel_shows_how_long_the_run_has_been_held_and_why(qtbot, widget):
    from qtpy.QtWidgets import QLabel

    w = widget[0]
    _hold_on_a_flow_fault(qtbot, w)
    labels = [label.text() for label in w.held_box.findChildren(QLabel)]
    assert any("Flow fault on syringe_draw" in text for text in labels)
    held_at = w.runner.snapshot().held_at
    assert (
        w.held_for_label.text()
        == f"Held for less than a minute (since {time.strftime('%H:%M', time.localtime(held_at))})"
    )

    w.runner.hold_action(protocol_widget_module.HoldAction.RESTART)
    qtbot.waitUntil(lambda: w.held_box.isHidden(), timeout=5000)
    assert wait_until(lambda: w.runner.outcome is not None, timeout=15)


def test_after_a_gui_restart_the_held_panel_counts_from_when_the_run_went_held(qtbot, widget):
    # The run went HELD at 01:55 and the GUI was restarted at 09:27: the panel reads the manifest's held_at,
    # not the time the reopened run's panel appeared.
    w, _fluidics, _imaging, save_to = widget
    _hold_on_a_flow_fault(qtbot, w)
    run_dir = w.runner.run_dir
    crashed = manifest_io.read_manifest(run_dir)
    w.runner.hold_action(protocol_widget_module.HoldAction.END)
    assert wait_until(lambda: w.runner.outcome == "stopped", timeout=15)
    assert w.runner.wait(15)  # its last write is on disk: it cannot land on the record written below
    crashed.held_at = time.time() - (7 * 3600 + 32 * 60 + 10)
    crashed.pid = 2**22 - 7
    manifest_io.write_manifest(run_dir, crashed)

    # The first run's RunFinished is still queued here (nothing has run the event loop since the run ended): the
    # reopened run takes the card before that event is handled, and the event must not hide the card again.
    first_run = w.runner
    ended = []
    w.signal_run_finished.connect(lambda run_dir, outcome: ended.append((run_dir, outcome)))
    w.offer_recovery()
    assert w.runner is not first_run
    qtbot.waitUntil(lambda: w.runner.state == RunnerState.HELD and not w.held_box.isHidden(), timeout=15000)
    qtbot.waitUntil(lambda: ended == [(str(run_dir), "stopped")], timeout=5000)
    # held_box is inside running_box: it is on screen only while the run card is.
    assert not w.running_box.isHidden() and not w.held_box.isHidden()
    assert w.state_label.text() != "Run stopped"
    assert w.runner.hold.reason == "recovered"
    assert w.runner.snapshot().held_at == crashed.held_at == manifest_io.read_manifest(run_dir).held_at
    since = time.strftime("%H:%M", time.localtime(crashed.held_at))
    if time.localtime(crashed.held_at)[:3] != time.localtime()[:3]:
        since = time.strftime("%d %b %H:%M", time.localtime(crashed.held_at))
    assert w.held_for_label.text() == f"Held for 7 h 32 min (since {since})"
    w.runner.hold_action(protocol_widget_module.HoldAction.END)
    assert wait_until(lambda: w.runner.outcome == "stopped", timeout=15)
