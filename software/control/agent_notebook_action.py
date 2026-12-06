"""The menu entry Utils > Agent Notebook (see control/agent_notebook_launcher.py for what it starts)."""

import threading
import webbrowser
from typing import Callable, Optional

from qtpy.QtCore import QObject, Qt, Signal, Slot
from qtpy.QtWidgets import QAction, QMessageBox

import control._def
import squid.logging
from control.agent_notebook_launcher import AgentNotebook

_log = squid.logging.get_logger(__name__)


class AgentNotebookAction(QObject):
    """Utils > Agent Notebook. The start of the notebook program can take some seconds, so it runs on a thread;
    its result comes back to the GUI thread by a signal (a thread of Python has no Qt event loop of its own)."""

    control_server_started = Signal()  # on the GUI thread: the window can show its control server as on
    _finished = Signal(object)  # the reason of a failure, or None
    _control_server_wanted = Signal()  # from the thread of the start; it waits until the GUI thread has run it

    def __init__(
        self,
        window,
        setting: str,
        url: str,
        start_control_server: Callable[[], object],
        notebook_class=None,
    ):
        super().__init__(window)
        notebook_class = notebook_class or AgentNotebook
        self._window = window
        self._start_control_server = start_control_server
        self._control_server_error: Optional[Exception] = None
        # The GUI thread starts the control server, as the Settings entry does. The start of the server checks
        # whether it runs and then starts it, with no lock: two threads that start it at once can start it twice.
        self._control_server_wanted.connect(self._start_control_server_here, Qt.BlockingQueuedConnection)
        self.notebook = notebook_class(setting, url, self._start_control_server_on_gui_thread, webbrowser.open)
        self.action = QAction("Agent Notebook", window)
        self.action.setToolTip("Open the lab notebook of an agent session; Squid starts it if it does not run")
        self.action.triggered.connect(self._start)
        self._finished.connect(self._show_result)

    def _start_control_server_on_gui_thread(self) -> None:
        """The notebook calls this on the thread of the start, before the program starts: its agent session needs
        the server at once. It returns when the GUI thread has started the server, and raises what that raised."""
        self._control_server_wanted.emit()
        error, self._control_server_error = self._control_server_error, None
        if error is not None:
            raise error

    @Slot()
    def _start_control_server_here(self) -> None:
        # Qt does not give an exception of this slot to the thread that waits for it: the error goes back by an
        # attribute (one start at a time: the entry is disabled while it runs).
        try:
            self._start_control_server()
        except Exception as e:
            self._control_server_error = e
            return
        self.control_server_started.emit()

    def _start(self) -> None:
        self.action.setEnabled(False)  # one start at a time
        threading.Thread(target=self._open, daemon=True).start()

    def _open(self) -> None:
        # The entry must get its result in each case, or it stays disabled until a restart.
        try:
            reason = self.notebook.open()
        except Exception as e:
            _log.exception("The start of the Agent Notebook failed")
            reason = f"The start of the notebook failed: {e}"
        self._finished.emit(reason)

    def _show_result(self, reason) -> None:
        self.action.setEnabled(True)
        if reason:
            QMessageBox.warning(self._window, "Agent Notebook", reason)

    def close(self) -> None:
        """The application closes: end the notebook program if this Squid started it. With the setting
        agent_notebook_end_at_close off, the program goes on: a notebook that has its own sessions can be read
        while Squid is closed."""
        if control._def.AGENT_NOTEBOOK_END_AT_CLOSE:
            self.notebook.close()


def add_agent_notebook_to_utils_menu(
    window, menu_bar, app, start_control_server: Callable[[], object], control_server_action: QAction
) -> Optional[AgentNotebookAction]:
    """Add Utils > Agent Notebook when the settings have a command for it (agent_notebook_command). The window's
    control server entry is shown as on when the notebook started the server, and the notebook program that this
    Squid started ends with the application. Returns the entry, or None when there is none."""
    utils_menu = next((action.menu() for action in menu_bar.actions() if action.text() == "Utils"), None)
    if not control._def.AGENT_NOTEBOOK_COMMAND or utils_menu is None:
        return None
    entry = AgentNotebookAction(
        window, control._def.AGENT_NOTEBOOK_COMMAND, control._def.AGENT_NOTEBOOK_URL, start_control_server
    )
    entry.control_server_started.connect(lambda: control_server_action.setChecked(True))
    utils_menu.addAction(entry.action)
    app.aboutToQuit.connect(entry.close)
    return entry
