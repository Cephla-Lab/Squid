"""main_hcs.py keeps the core service's python_exec in step with the control server's.

One switch for both: Settings > Enable MCP Python Exec, the saved keep_mcp_python_exec_enabled and
--enable-python-exec turn python_exec on for the TCP control server; the REST API's /v1/debug/python_exec must be on
exactly then, and never while the confirmation was declined.
"""

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from tests.control.test_mcp_python_exec_persistence import RUN_MAIN

# Added to RUN_MAIN (main_hcs.py with a bare window and a control server that records instead of listening): the REST
# server records too, and the "event loop" clicks through the Settings menu.
_RUN_LINE = 'sys.argv = ["main_hcs.py", *sys.argv[2:]]'
_CORE_SERVICE = textwrap.dedent(
    """
    import squid_service.rest.server
    from qtpy.QtWidgets import QMessageBox

    class RestServer:
        service = None
        def __init__(self, app, host, port):
            RestServer.service = app.state.service
            self._running = False
        def start(self):
            print("core service started, python_exec", RestServer.service.python_exec_status()["enabled"], flush=True)
            self._running = True
        def stop(self):
            self._running = False
        def is_running(self):
            return self._running

    def click_through_the_menu(*_):
        window = next(w for w in QApplication.topLevelWidgets() if isinstance(w, Window))
        settings = window.menuBar().actions()[0].menu()
        enable = next(a for a in settings.actions() if a.text() == "Enable MCP Python Exec")
        for answer, checked in (("No", True), ("Yes", True), ("Yes", False)):
            QMessageBox.warning = lambda *a, _answer=answer, **k: getattr(QMessageBox, _answer)
            enable.setChecked(checked)
            print(
                "asked", answer, "set", checked, "->",
                "control server", window.control_server.is_python_exec_enabled(),
                "core service", RestServer.service.python_exec_status()["enabled"],
                flush=True,
            )
        return 0

    squid_service.rest.server.CoreServiceServer = RestServer
    if "--click" in sys.argv:
        sys.argv.remove("--click")
        QApplication.exec_ = click_through_the_menu
    """
)
RUN_MAIN_WITH_CORE_SERVICE = RUN_MAIN.replace(_RUN_LINE, _CORE_SERVICE + _RUN_LINE)
assert RUN_MAIN_WITH_CORE_SERVICE != RUN_MAIN, "RUN_MAIN no longer has the line the core service part goes before"


def _run_main(setting: str, *flags: str) -> str:
    software_dir = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [sys.executable, "-c", RUN_MAIN_WITH_CORE_SERVICE, setting, *flags],
        cwd=software_dir,
        env={**os.environ, "QT_API": "pyqt6", "QT_QPA_PLATFORM": "offscreen", "PYTHONPATH": str(software_dir)},
        capture_output=True,
        text=True,
        timeout=180,
    )
    output = result.stdout + result.stderr
    # A program that printed its line and then failed is a failed program
    assert result.returncode == 0, f"main_hcs ended with {result.returncode}:\n{output[-3000:]}"
    return output


@pytest.mark.parametrize(
    "setting, flags, expected",
    [
        ("off", ["--start-server"], "core service started, python_exec False"),
        ("off", ["--start-server", "--enable-python-exec"], "core service started, python_exec True"),
        ("keep", ["--start-server"], "core service started, python_exec True"),
    ],
)
def test_the_core_service_starts_with_the_control_server_s_python_exec(setting, flags, expected):
    output = _run_main(setting, *flags)

    assert expected in output, output


def test_the_menu_switch_turns_python_exec_on_and_off_for_both():
    output = _run_main("off", "--start-server", "--click")

    # Declined at the warning: off for both. Confirmed: on for both. Unchecked: off for both.
    assert "asked No set True -> control server False core service False" in output, output
    assert "asked Yes set True -> control server True core service True" in output, output
    assert "asked Yes set False -> control server False core service False" in output, output
