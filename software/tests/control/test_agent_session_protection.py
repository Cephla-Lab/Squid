"""The protection of the microscope while the agent drives: shield, panel lock, banner and stop sequence follow
the session, and the agent gets the control only after the protection is in place."""

import threading
from types import SimpleNamespace

import pytest
from qtpy.QtCore import QEventLoop, QMetaObject, QObject, Qt, QThread, QTimer, Slot
from qtpy.QtWidgets import QApplication, QDialog, QInputDialog, QMainWindow, QMessageBox, QPushButton

import control.agent_session_stop as stop_module
from control.agent_session_protection import AgentSessionProtection
from control.agent_session_stop import WAIT_STAGE, AgentSessionStopSequence
from control.agent_session_widgets import AgentSessionBanner, InputShield
from control.core.agent_session import AgentSession, AgentSessionRefused, SessionState

AGENT_HAS_CONTROL = (SessionState.AGENT, SessionState.STOPPING)


class FakeController:
    def __init__(self):
        self.running = False

    def acquisition_in_progress(self):
        return self.running

    def request_abort_aquisition(self):
        self.running = False


class FakeStage:
    def __init__(self):
        self.stopped = True

    def reports_stopped(self):
        return self.stopped


class Panel:
    """The control panel of the test: lock() and unlock() as the window gives them to the protection."""

    def __init__(self):
        self.locked = False
        self.fail = False
        self.calls = []
        self.lock_threads = []

    def lock(self):
        self.lock_threads.append(QThread.currentThread())
        if self.fail:
            raise RuntimeError("no answer from the controller")
        if not self.locked:
            self.calls.append("lock")
        self.locked = True

    def unlock(self):
        if self.locked:
            self.calls.append("unlock")
        self.locked = False


@pytest.fixture
def rig(qtbot, monkeypatch):
    monkeypatch.setattr(stop_module, "AGENT_SESSION_STOP_POLL_MS", 5)
    window = QMainWindow()
    window.outside = QPushButton("outside")
    window.setCentralWidget(window.outside)
    banner = AgentSessionBanner()
    window.addToolBar(banner)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)

    session = AgentSession()
    r = SimpleNamespace(
        window=window, banner=banner, session=session, mpc=FakeController(), stage=FakeStage(), panel=Panel(),
        blocker_reason=None, snapshots=[], snapshot_fails=False, now=0.0, stage_moves=False, stage_answers=[],
        asked=[],
    )  # fmt: skip

    def snapshot(with_position):
        if r.snapshot_fails:
            raise RuntimeError("the camera does not answer")
        r.snapshots.append(with_position)
        r.asked.append("snapshot")
        return {"x_mm": 1.0 if with_position else None}

    def stage_stopped():  # the answers of r.stage_answers first, then what r.stage_moves says
        r.asked.append("stage")
        return r.stage_answers.pop(0) if r.stage_answers else not r.stage_moves

    r.shield = InputShield(banner)
    r.stop = AgentSessionStopSequence(session, r.mpc, r.stage, snapshot, clock=lambda: r.now)
    r.protection = AgentSessionProtection(
        session=session,
        banner=banner,
        shield=r.shield,
        stop_sequence=r.stop,
        lock_panel=r.panel.lock,
        unlock_panel=r.panel.unlock,
        blocker=lambda: r.blocker_reason,
        snapshot=snapshot,
        stage_stopped=stage_stopped,
        settle_s=0.05,
        parent=window,
    )
    yield r
    r.protection.shut_down()


def protected(r) -> bool:
    return r.shield.is_active() and r.panel.locked


def begin(r) -> None:
    assert r.protection.transition("begin") is None


def take_over_and_wait(r, qtbot) -> None:
    r.session.request_stop(SessionState.HUMAN, "take over")
    qtbot.waitUntil(lambda: r.session.state is SessionState.HUMAN and not r.shield.is_active(), timeout=2000)


def test_begin_puts_the_protection_on_before_the_agent_gets_the_control(rig):
    seen = []
    rig.session.add_listener(lambda old, new: seen.append((new, rig.shield.is_active(), rig.panel.locked)))
    begin(rig)
    assert seen == [(SessionState.AGENT, True, True)]
    assert rig.session.state is SessionState.AGENT and protected(rig)
    assert rig.banner.label.text() == "The agent is driving." and not rig.banner.isHidden()


def test_begin_that_a_blocker_refuses_touches_nothing(rig):
    rig.blocker_reason = "the stage is homing"
    assert rig.protection.transition("begin") == "the stage is homing"
    assert rig.session.state is SessionState.NONE and not rig.shield.is_active()
    assert rig.panel.calls == [] and rig.panel.lock_threads == []


def test_begin_is_refused_while_a_dialog_is_open(rig, qtbot):
    dialog = QDialog(rig.window)
    dialog.setModal(True)
    dialog.show()
    qtbot.waitExposed(dialog)
    assert rig.protection.transition("begin") == "a dialog or a menu is open in Squid"
    assert rig.session.state is SessionState.NONE and rig.panel.calls == []
    dialog.close()
    begin(rig)


def test_a_panel_lock_that_fails_refuses_begin_and_leaves_no_shield(rig):
    rig.panel.fail = True
    assert rig.protection.transition("begin") == "could not lock the control panel"
    assert rig.session.state is SessionState.NONE and not rig.shield.is_active() and not rig.panel.locked


def test_a_refusal_after_the_protection_takes_the_protection_off_again(rig):
    answers = iter([None, "an acquisition is running"])  # free at the first question, not at the change itself
    rig.protection.shut_down()
    rig.protection = AgentSessionProtection(
        session=rig.session, banner=rig.banner, shield=rig.shield, stop_sequence=rig.stop,
        lock_panel=rig.panel.lock, unlock_panel=rig.panel.unlock, blocker=lambda: next(answers),
        snapshot=lambda with_position: {}, stage_stopped=lambda: True, parent=rig.window,
    )  # fmt: skip
    assert rig.protection.transition("begin") == "an acquisition is running"
    assert rig.session.state is SessionState.NONE and not rig.shield.is_active()
    assert rig.panel.calls == ["lock", "unlock"]


def test_the_agent_gets_no_control_while_a_move_of_the_human_still_runs(rig):
    """A Z scroll in the window does not wait for the end of its move. With the shield and the panel lock on, no new
    move of the human can start; the agent gets the control when the stage stopped, and not before."""
    rig.stage_moves = True
    assert rig.protection.transition("begin") == "the stage is still moving"
    assert rig.session.state is SessionState.NONE and not rig.shield.is_active()
    assert rig.panel.calls == ["lock", "unlock"]
    rig.stage_moves = False
    begin(rig)
    assert protected(rig)


def test_a_move_that_ends_during_the_short_wait_does_not_refuse_the_agent(rig):
    rig.stage_answers = [False, False, True]
    begin(rig)
    assert rig.asked == ["stage", "stage", "stage"] and protected(rig)


def test_a_hand_back_reads_its_snapshot_after_the_stage_stopped(rig, qtbot):
    begin(rig)
    take_over_and_wait(rig, qtbot)
    rig.asked.clear()
    rig.stage_answers = [False, True]
    assert rig.protection.transition("hand_back", "one organism") is None
    assert rig.asked == ["stage", "stage", "snapshot"]


def test_begin_two_times_keeps_the_protection_of_the_first(rig):
    begin(rig)
    assert rig.protection.transition("begin") == "a session exists"
    assert rig.session.state is SessionState.AGENT and protected(rig) and rig.panel.calls == ["lock"]


def test_an_unknown_kind_is_refused(rig):
    assert "kind" in rig.protection.transition("end")
    assert rig.session.state is SessionState.NONE and rig.panel.calls == []


def test_take_over_from_the_banner_gives_the_control_to_the_human(rig, qtbot):
    begin(rig)
    qtbot.mouseClick(rig.banner.take_over_button, Qt.LeftButton)
    qtbot.waitUntil(lambda: rig.session.state is SessionState.HUMAN and not rig.shield.is_active(), timeout=2000)
    assert not rig.panel.locked and rig.banner.label.text() == "You are driving. The agent is waiting."
    assert rig.session.status()["stop_cause"] == "take over"
    with qtbot.waitSignal(rig.window.outside.clicked, timeout=1000):
        qtbot.mouseClick(rig.window.outside, Qt.LeftButton)


def test_hand_back_from_the_banner_gives_the_control_to_the_agent_with_the_line(rig, qtbot):
    begin(rig)
    take_over_and_wait(rig, qtbot)
    rig.banner.signal_hand_back.emit("looked at one organism")
    status = rig.session.status()
    assert status["state"] == "agent" and protected(rig)
    assert status["handover"]["note"] == "looked at one organism" and status["handover"]["after"] == {"x_mm": 1.0}
    assert rig.banner.label.text() == "The agent is driving."


def test_hand_back_from_the_banner_with_the_real_dialog(rig, qtbot):
    """The dialog for the line of the human is modal. It must be closed for Qt when the change is asked, or the
    change would be refused with "a dialog or a menu is open in Squid"."""
    begin(rig)
    take_over_and_wait(rig, qtbot)
    answers = QTimer()

    def answer():
        dialog = QApplication.activeModalWidget()
        if isinstance(dialog, QInputDialog):
            answers.stop()
            dialog.setTextValue("moved the stage")
            dialog.accept()

    answers.timeout.connect(answer)
    answers.start(50)
    try:
        qtbot.mouseClick(rig.banner.hand_back_button, Qt.LeftButton)  # returns when the dialog is closed
    finally:
        answers.stop()
    status = rig.session.status()
    assert status["state"] == "agent" and protected(rig) and status["handover"]["note"] == "moved the stage"


def test_hand_back_that_is_refused_tells_the_human_why(rig, qtbot, monkeypatch):
    begin(rig)
    take_over_and_wait(rig, qtbot)
    shown = []
    monkeypatch.setattr(QMessageBox, "warning", lambda parent, title, text: shown.append(text))
    rig.blocker_reason = "an acquisition is running"
    rig.banner.signal_hand_back.emit("")
    assert rig.session.state is SessionState.HUMAN and not rig.shield.is_active() and not rig.panel.locked
    assert len(shown) == 1 and "an acquisition is running" in shown[0]


def test_a_failure_inside_the_change_is_a_refusal_and_not_a_silent_success(rig, qtbot):
    begin(rig)
    take_over_and_wait(rig, qtbot)
    rig.snapshot_fails = True
    answers = []
    thread = threading.Thread(target=lambda: answers.append(rig.protection.transition("hand_back", "")))
    thread.start()
    qtbot.waitUntil(lambda: bool(answers), timeout=2000)
    thread.join()
    assert answers[0] and "RuntimeError" in answers[0]
    assert rig.session.state is SessionState.HUMAN and not rig.shield.is_active() and not rig.panel.locked


def test_end_from_the_banner_while_a_human_drives(rig, qtbot):
    begin(rig)
    take_over_and_wait(rig, qtbot)
    qtbot.mouseClick(rig.banner.end_button, Qt.LeftButton)
    qtbot.waitUntil(lambda: rig.banner.isHidden(), timeout=2000)
    assert rig.session.state is SessionState.NONE and not rig.shield.is_active() and not rig.panel.locked


def test_an_end_while_the_agent_drives_goes_through_the_stop_sequence(rig, qtbot):
    begin(rig)
    rig.stage.stopped = False
    threading.Thread(target=rig.session.end).start()
    qtbot.waitUntil(lambda: rig.banner.label.text() == f"Stopping. Waiting: {WAIT_STAGE}", timeout=2000)
    assert rig.session.state is SessionState.STOPPING and protected(rig)
    rig.stage.stopped = True
    qtbot.waitUntil(lambda: rig.banner.isHidden(), timeout=2000)
    assert rig.session.state is SessionState.NONE and not rig.shield.is_active() and not rig.panel.locked


def test_the_change_from_a_server_thread_runs_on_the_gui_thread(rig, qtbot):
    answers = []
    thread = threading.Thread(target=lambda: answers.append(rig.protection.transition("begin")))
    thread.start()
    qtbot.waitUntil(lambda: bool(answers), timeout=2000)
    thread.join()
    assert answers == [None] and rig.session.state is SessionState.AGENT and protected(rig)
    gui_thread = QApplication.instance().thread()
    assert rig.panel.lock_threads and all(thread == gui_thread for thread in rig.panel.lock_threads)
    assert rig.panel.calls == ["lock"]  # more calls of the lock function change nothing


def test_a_state_that_changed_with_no_transition_gets_the_protection_at_the_next_sync(rig, qtbot):
    thread = threading.Thread(target=rig.session.begin)  # not the path of the server, but nothing forbids it
    thread.start()
    thread.join()
    qtbot.waitUntil(lambda: protected(rig), timeout=2000)
    assert not rig.banner.isHidden()


def test_begin_and_take_over_at_the_same_moment_never_leave_the_wrong_protection(rig, qtbot):
    for _ in range(200):
        barrier = threading.Barrier(2)

        def do_begin():
            barrier.wait()
            rig.protection.transition("begin")

        def do_take_over():
            barrier.wait()
            try:
                rig.session.request_stop(SessionState.HUMAN, "take over")
            except AgentSessionRefused:
                pass  # the take over came before the begin

        threads = [threading.Thread(target=do_begin), threading.Thread(target=do_take_over)]
        for thread in threads:
            thread.start()
        qtbot.waitUntil(lambda: not any(thread.is_alive() for thread in threads), timeout=5000)
        qtbot.waitUntil(lambda: rig.session.state is not SessionState.STOPPING, timeout=5000)
        QApplication.processEvents()
        state = rig.session.state
        assert state in (SessionState.AGENT, SessionState.HUMAN)
        assert rig.shield.is_active() == (state in AGENT_HAS_CONTROL)
        assert rig.panel.locked == (state in AGENT_HAS_CONTROL)
        # back to no session for the next round
        if state is SessionState.AGENT:
            take_over_and_wait(rig, qtbot)
        rig.session.end()
        QApplication.processEvents()
        assert rig.session.state is SessionState.NONE and not rig.shield.is_active() and not rig.panel.locked


def test_a_take_over_that_comes_inside_begin_leaves_the_right_protection(rig, qtbot):
    """The take over lands after the session said "agent" and before the transition made its own sync."""

    def take_over_at_once(old, new):
        if new is SessionState.AGENT:
            rig.session.request_stop(SessionState.HUMAN, "take over")

    rig.session.add_listener(take_over_at_once)
    assert rig.protection.transition("begin") is None  # the begin itself was not refused
    assert rig.session.state is SessionState.STOPPING and protected(rig)
    qtbot.waitUntil(lambda: rig.session.state is SessionState.HUMAN and not rig.shield.is_active(), timeout=2000)
    assert not rig.panel.locked
    rig.session.remove_listener(take_over_at_once)


class _GuiWork(QObject):
    """A slot on the GUI thread that a command of the agent calls and waits for, as the control server does."""

    def __init__(self, work):
        super().__init__()
        self._work = work

    @Slot()
    def run(self):
        self._work()


def _command_that_waits_for_the_gui_thread(rig, work):
    target = _GuiWork(work)
    done = []

    def command():
        with rig.session.admit("run_acquisition_from_yaml"):
            QMetaObject.invokeMethod(target, "run", Qt.BlockingQueuedConnection)
        done.append(True)

    thread = threading.Thread(target=command)
    thread.start()
    return target, thread, done


def test_take_over_from_the_banner_while_a_command_waits_for_the_gui_thread(rig, qtbot):
    """The GUI thread works for a command of the agent and keeps its event loop turning (as with a dialog). The
    human clicks Take over: the click returns, the window shows the wait, the command ends, the human drives."""
    begin(rig)
    seen = {}

    def click_take_over():
        qtbot.mouseClick(rig.banner.take_over_button, Qt.LeftButton)
        seen["after_click"] = (rig.session.state, rig.session.in_flight)

    def look_at_the_banner():
        seen["banner"] = rig.banner.label.text()

    def work():
        loop = QEventLoop()
        QTimer.singleShot(50, click_take_over)
        QTimer.singleShot(300, look_at_the_banner)
        QTimer.singleShot(400, loop.quit)
        loop.exec_()

    target, thread, done = _command_that_waits_for_the_gui_thread(rig, work)
    qtbot.waitUntil(lambda: bool(done), timeout=5000)
    thread.join()
    assert seen["after_click"] == (SessionState.STOPPING, 1)
    assert seen["banner"] == "Stopping. Waiting: a command is in progress"
    qtbot.waitUntil(lambda: rig.session.state is SessionState.HUMAN and not rig.shield.is_active(), timeout=2000)
    assert not rig.panel.locked


def test_take_over_from_the_server_while_the_gui_thread_is_busy_for_a_command(rig, qtbot):
    """The GUI thread is busy inside a slot for a command of the agent and handles no event. A take over from
    another thread returns at once (it waits for nothing on the GUI thread), and all ends when the slot ends."""
    begin(rig)
    in_slot = threading.Event()
    release = threading.Event()
    answers = []

    def work():
        in_slot.set()
        release.wait(5)

    def take_over_while_busy():
        in_slot.wait(5)
        answers.append(rig.session.request_stop(SessionState.HUMAN, "take over"))
        release.set()

    taker = threading.Thread(target=take_over_while_busy)
    taker.start()
    target, thread, done = _command_that_waits_for_the_gui_thread(rig, work)
    qtbot.waitUntil(lambda: bool(done), timeout=10000)
    thread.join()
    taker.join()
    assert answers == [SessionState.STOPPING]
    qtbot.waitUntil(lambda: rig.session.state is SessionState.HUMAN and not rig.shield.is_active(), timeout=2000)
    assert not rig.panel.locked


def test_a_dialog_that_opens_while_the_agent_drives_takes_over(rig, qtbot):
    begin(rig)
    dialog = QDialog(rig.window)
    button = QPushButton("OK", dialog)
    button.clicked.connect(dialog.accept)
    dialog.setModal(True)
    dialog.show()
    qtbot.waitExposed(dialog)
    qtbot.waitUntil(lambda: rig.session.state is SessionState.HUMAN and not rig.shield.is_active(), timeout=2000)
    assert rig.session.status()["stop_cause"] == "a dialog opened in Squid"
    qtbot.mouseClick(button, Qt.LeftButton)
    qtbot.waitUntil(lambda: not dialog.isVisible(), timeout=1000)


def test_a_dialog_under_a_command_in_progress_can_be_answered_after_the_time_limit(rig, qtbot):
    begin(rig)
    with rig.session.admit("run_acquisition_from_yaml"):  # the command waits for the dialog
        dialog = QDialog(rig.window)
        button = QPushButton("OK", dialog)
        button.clicked.connect(dialog.accept)
        dialog.setModal(True)
        dialog.show()
        qtbot.waitExposed(dialog)
        qtbot.waitUntil(lambda: "a command is in progress" in rig.banner.label.text(), timeout=2000)
        qtbot.mouseClick(button, Qt.LeftButton)
        assert dialog.isVisible() and rig.session.state is SessionState.STOPPING
        assert not rig.banner.unlock_anyway_button.isVisibleTo(rig.banner)
        rig.now = 1000.0  # the time limit passes
        qtbot.waitUntil(lambda: rig.banner.unlock_anyway_button.isVisibleTo(rig.banner), timeout=2000)
        qtbot.mouseClick(button, Qt.LeftButton)
        qtbot.waitUntil(lambda: not dialog.isVisible(), timeout=1000)
        assert rig.session.state is SessionState.STOPPING and protected(rig)  # the command did not end yet
    qtbot.waitUntil(lambda: rig.session.state is SessionState.HUMAN and not rig.shield.is_active(), timeout=2000)


def test_unlock_anyway_from_the_banner(rig, qtbot):
    begin(rig)
    rig.stage.stopped = False
    rig.session.request_stop(SessionState.HUMAN, "take over")
    qtbot.waitUntil(lambda: WAIT_STAGE in rig.banner.label.text(), timeout=2000)
    rig.now = 1000.0
    qtbot.waitUntil(lambda: rig.banner.unlock_anyway_button.isVisibleTo(rig.banner), timeout=2000)
    qtbot.mouseClick(rig.banner.unlock_anyway_button, Qt.LeftButton)
    qtbot.waitUntil(lambda: rig.session.state is SessionState.HUMAN and not rig.shield.is_active(), timeout=2000)
    assert rig.session.status()["unlocked_anyway"] is True and not rig.panel.locked


def test_after_shut_down_nothing_follows_the_session(rig, qtbot):
    begin(rig)
    rig.session.request_stop(SessionState.HUMAN, "take over")
    rig.protection.shut_down()
    assert not rig.shield.is_active() and not rig.stop.is_running()
    qtbot.wait(100)  # the notification of the stop that was on its way does nothing
    assert not rig.shield.is_active() and rig.session.state is SessionState.STOPPING
    assert rig.protection.transition("begin") == "Squid is closing"


def hand_back_from_a_server_thread(r, qtbot, session_id):
    """transition("hand_back") from a thread that is not the GUI thread, as the control server calls it: the id
    goes with the request. The wait is for the end of the thread, with a long limit for a loaded test computer;
    the thread is a daemon, so a thread that a failed test leaves behind does not keep the tests from ending."""
    answers = []
    thread = threading.Thread(
        target=lambda: answers.append(r.protection.transition("hand_back", "", session_id)), daemon=True
    )
    thread.start()
    qtbot.waitUntil(lambda: not thread.is_alive(), timeout=10000)
    thread.join()
    return answers


def test_a_hand_back_for_a_session_that_is_not_the_session_of_now_touches_nothing(rig, qtbot):
    begin(rig)
    take_over_and_wait(rig, qtbot)
    assert hand_back_from_a_server_thread(rig, qtbot, "an-earlier-one") == ["this is not the agent session of now"]
    assert rig.session.state is SessionState.HUMAN and not rig.shield.is_active() and not rig.panel.locked
    assert hand_back_from_a_server_thread(rig, qtbot, rig.session.session_id) == [None]
    assert rig.session.state is SessionState.AGENT and protected(rig)
