"""python_exec kept on across restarts: [GENERAL] keep_mcp_python_exec_enabled, --enable-python-exec, and the
Settings menu items that set them. No server is started here (nothing binds a port)."""

import os
import re
import subprocess
import sys
import textwrap
from configparser import ConfigParser
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from qtpy.QtWidgets import QMenu, QMessageBox, QWidget

import control._def
from control.microscope_control_server import (
    MicroscopeControlServer,
    python_exec_enabled_at_startup,
    save_keep_python_exec_enabled,
)


def _saved_keep(ini):
    parser = ConfigParser()
    parser.read(ini)  # a duplicate key or section would raise here, as it would at start-up
    if not parser.has_option("GENERAL", "keep_mcp_python_exec_enabled"):
        return None
    # Read back the way control._def reads the machine ini at start-up
    return control._def.conf_attribute_reader(parser.get("GENERAL", "keep_mcp_python_exec_enabled"))


# --- start-up decision ---------------------------------------------------------------------------------------------


def test_python_exec_is_off_at_startup_by_default():
    assert python_exec_enabled_at_startup(False, False) is None
    source = Path(control._def.__file__).read_text(encoding="utf-8")
    assert re.search(r"^KEEP_MCP_PYTHON_EXEC_ENABLED = False", source, re.MULTILINE)


def test_the_cli_flag_turns_python_exec_on_at_startup():
    assert python_exec_enabled_at_startup(True, False) == "--enable-python-exec"


def test_the_saved_setting_turns_python_exec_on_at_startup():
    assert "keep_mcp_python_exec_enabled = True" in python_exec_enabled_at_startup(False, True)


@pytest.mark.parametrize("value", ["yes", "True ", 1, "1", None, "on"])
def test_only_a_real_true_counts_for_the_saved_setting(value):
    assert python_exec_enabled_at_startup(False, value) is None


# --- saving the setting --------------------------------------------------------------------------------------------


def test_save_keep_round_trips_through_the_startup_reader(tmp_path):
    ini = tmp_path / "configuration_test.ini"
    ini.write_text("[GENERAL]\ncamera_type = Default\n")
    assert save_keep_python_exec_enabled(str(ini), True) is True
    assert _saved_keep(ini) is True
    assert "camera_type = Default" in ini.read_text()
    assert save_keep_python_exec_enabled(str(ini), False) is True
    assert _saved_keep(ini) is False
    assert ini.read_text().count("keep_mcp_python_exec_enabled") == 1


def test_save_keep_without_an_ini_returns_false(tmp_path):
    assert save_keep_python_exec_enabled(None, True) is False
    assert save_keep_python_exec_enabled(str(tmp_path / "missing.ini"), True) is False


def test_save_keep_refuses_an_unreadable_ini(tmp_path):
    ini = tmp_path / "configuration_test.ini"
    ini.write_text("no section header\n")
    assert save_keep_python_exec_enabled(str(ini), True) is False
    assert ini.read_text() == "no section header\n"


@pytest.mark.parametrize(
    "text",
    [
        '[GENERAL]\nsome_list =\n    ["4x", "10x"]\nkeep_mcp_python_exec_enabled = False\n',  # would add a second key
        "[GENERAL]\nkeep_mcp_python_exec_enabled =\n    False\n",  # would read back as "True\\nFalse"
        "[GENERAL]\nnotes = see\n    keep_mcp_python_exec_enabled = x\nkeep_mcp_python_exec_enabled = False\n",
    ],
)
def test_save_keep_refuses_a_layout_it_would_break(tmp_path, text):
    ini = tmp_path / "configuration_test.ini"
    ini.write_text(text)
    assert save_keep_python_exec_enabled(str(ini), True) is False
    assert ini.read_text() == text


def test_save_keep_leaves_other_continued_values_and_defaults_alone(tmp_path):
    ini = tmp_path / "configuration_test.ini"
    ini.write_text("[DEFAULT]\nd = 50%\n[GENERAL]\nnotes = a\n    b\n[OTHER]\nX = 1\n")
    assert save_keep_python_exec_enabled(str(ini), True) is True
    assert _saved_keep(ini) is True
    assert "notes = a\n    b\n" in ini.read_text()


# --- the server ----------------------------------------------------------------------------------------------------


def _server():
    return MicroscopeControlServer(microscope=MagicMock())


def test_server_python_exec_is_off_until_enabled():
    server = _server()
    assert server.host == "127.0.0.1"
    assert server.is_python_exec_enabled() is False
    assert server._cmd_get_python_exec_status() == {"enabled": False}
    assert server._cmd_python_exec(code="result = 1")["enabled"] is False
    server.set_python_exec_enabled(True, source="--enable-python-exec")
    assert server.is_python_exec_enabled() is True
    assert server._cmd_get_python_exec_status() == {"enabled": True}
    assert server._cmd_python_exec(code="result = 1 + 1")["result"] == 2


# --- the Settings menu items ---------------------------------------------------------------------------------------


@pytest.fixture
def menu(qtbot, monkeypatch, tmp_path):
    from control.widgets_claude import add_python_exec_menu_actions

    ini = tmp_path / "configuration_test.ini"
    ini.write_text("[GENERAL]\ncamera_type = Default\n")
    monkeypatch.setattr(control._def, "CACHED_CONFIG_FILE_PATH", str(ini))
    monkeypatch.setattr(control._def, "KEEP_MCP_PYTHON_EXEC_ENABLED", False)
    asked = []
    answer = {"reply": QMessageBox.Yes}

    def warning(parent, title, *args, **kwargs):
        asked.append(title)
        return answer["reply"]

    monkeypatch.setattr(QMessageBox, "warning", warning)
    parent = QWidget()
    qtbot.add_widget(parent)
    server = _server()

    def build():
        qmenu = QMenu(parent)
        exec_action, keep_action = add_python_exec_menu_actions(qmenu, parent, server)
        return exec_action, keep_action

    return build, server, ini, asked, answer


def test_menu_starts_from_the_server_and_the_saved_setting(menu, monkeypatch):
    build, server, _, asked, _ = menu
    exec_action, keep_action = build()
    assert not exec_action.isChecked() and not keep_action.isChecked()
    # As main_hcs.py leaves things when python_exec was turned on at start-up from the saved setting
    monkeypatch.setattr(control._def, "KEEP_MCP_PYTHON_EXEC_ENABLED", True)
    server.set_python_exec_enabled(True, source="test")
    exec_action, keep_action = build()
    assert exec_action.isChecked() and keep_action.isChecked()
    assert asked == []  # building the menu never asks


def test_enabling_python_exec_asks_first(menu):
    build, server, ini, asked, answer = menu
    exec_action, keep_action = build()
    answer["reply"] = QMessageBox.No
    exec_action.setChecked(True)
    assert asked == ["Security Warning"]
    assert not exec_action.isChecked() and not server.is_python_exec_enabled()
    answer["reply"] = QMessageBox.Yes
    exec_action.setChecked(True)
    assert exec_action.isChecked() and server.is_python_exec_enabled()
    assert not keep_action.isChecked() and _saved_keep(ini) is None  # this session only


def test_keep_turns_python_exec_on_after_asking_and_saves(menu):
    build, server, ini, asked, _ = menu
    exec_action, keep_action = build()
    keep_action.setChecked(True)
    assert asked == ["Security Warning"]
    assert exec_action.isChecked() and server.is_python_exec_enabled()
    assert keep_action.isChecked() and _saved_keep(ini) is True
    assert control._def.KEEP_MCP_PYTHON_EXEC_ENABLED is True


def test_declining_the_warning_leaves_keep_off_and_unsaved(menu):
    build, server, ini, asked, answer = menu
    exec_action, keep_action = build()
    answer["reply"] = QMessageBox.No
    keep_action.setChecked(True)
    assert asked == ["Security Warning"]
    assert not exec_action.isChecked() and not server.is_python_exec_enabled()
    assert not keep_action.isChecked() and _saved_keep(ini) is None


def test_keep_does_not_ask_again_when_python_exec_is_already_on(menu):
    build, server, ini, asked, _ = menu
    server.set_python_exec_enabled(True, source="--enable-python-exec")
    exec_action, keep_action = build()
    keep_action.setChecked(True)
    assert asked == []
    assert _saved_keep(ini) is True


def test_turning_python_exec_off_also_turns_keep_off(menu):
    build, server, ini, _, _ = menu
    exec_action, keep_action = build()
    keep_action.setChecked(True)
    exec_action.setChecked(False)
    assert not server.is_python_exec_enabled()
    assert not keep_action.isChecked() and _saved_keep(ini) is False
    assert control._def.KEEP_MCP_PYTHON_EXEC_ENABLED is False


def test_turning_keep_off_leaves_this_session_on(menu):
    build, server, ini, _, _ = menu
    exec_action, keep_action = build()
    keep_action.setChecked(True)
    keep_action.setChecked(False)
    assert exec_action.isChecked() and server.is_python_exec_enabled()
    assert _saved_keep(ini) is False


def test_keep_that_cannot_be_saved_says_so_and_stays_off(menu, monkeypatch):
    build, server, _, asked, _ = menu
    monkeypatch.setattr(control._def, "CACHED_CONFIG_FILE_PATH", None)  # e.g. a legacy .txt configuration
    exec_action, keep_action = build()
    keep_action.setChecked(True)
    assert asked == ["Security Warning", "MCP Python Exec"]
    assert not keep_action.isChecked()
    assert control._def.KEEP_MCP_PYTHON_EXEC_ENABLED is False
    assert exec_action.isChecked() and server.is_python_exec_enabled()  # accepted for this session


def test_python_exec_off_with_an_unsaveable_keep_warns_it_comes_back(menu, monkeypatch):
    build, server, ini, asked, _ = menu
    exec_action, keep_action = build()
    keep_action.setChecked(True)
    ini.chmod(0o444)  # read-only: write_ini_atomically refuses it
    try:
        asked.clear()
        exec_action.setChecked(False)
    finally:
        ini.chmod(0o644)
    assert not server.is_python_exec_enabled()
    assert asked == ["MCP Python Exec"]
    assert keep_action.isChecked() and _saved_keep(ini) is True  # still saved on, and the checkbox says so


# --- the in-app restart ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("option", ["--enable-python-exec", "--enable"])
@pytest.mark.parametrize("enabled", [True, False])
def test_an_in_app_restart_keeps_the_flag_only_while_python_exec_is_on(monkeypatch, enabled, option):
    import control.gui_hcs

    monkeypatch.setattr(sys, "argv", ["main_hcs.py", "--start-server", option])
    window = MagicMock()
    window.control_server = _server()
    window.control_server.set_python_exec_enabled(enabled, source="test")
    args = control.gui_hcs.HighContentScreeningGui._restart_args(window)
    kept = [option] if enabled else []
    assert args == [sys.executable, "main_hcs.py", "--start-server", *kept, "--skip-init"]


# --- main_hcs.py -----------------------------------------------------------------------------------------------------

# main_hcs.py with a bare window and a server that records instead of listening
RUN_MAIN = textwrap.dedent(
    """
    import runpy, sys
    from unittest.mock import MagicMock
    from qtpy.QtWidgets import QApplication, QMainWindow
    import control._def, control.gui_hcs, control.microscope, control.microscope_control_server as mcs
    import control.single_instance, squid.logging, tools.migrate_acquisition_configs

    class Window(QMainWindow):
        multipointController = scanCoordinates = microscope = None
        def __init__(self, **kwargs):
            super().__init__()
            self.menuBar().addMenu("Settings")

    class Server(mcs.MicroscopeControlServer):
        def start(self):
            print("server started, python_exec", self.is_python_exec_enabled(), flush=True)
            self._running = True

    control._def.KEEP_MCP_PYTHON_EXEC_ENABLED = sys.argv[1] == "keep"
    control._def.ENABLE_MCP_SERVER_SUPPORT = sys.argv[1] != "no mcp"
    control._def.SIMULATED_DISK_IO_ENABLED = False
    control.gui_hcs.HighContentScreeningGui = Window
    control.microscope.Microscope.build_from_global_config = MagicMock()
    control.single_instance.acquire_single_instance_lock = lambda *a, **k: MagicMock()
    mcs.MicroscopeControlServer = Server
    squid.logging.add_file_logging = lambda *a, **k: True
    tools.migrate_acquisition_configs.run_auto_migration = lambda: None
    QApplication.exec_ = lambda *a: 0
    sys.argv = ["main_hcs.py", *sys.argv[2:]]
    runpy.run_path("main_hcs.py", run_name="__main__")
    """
)


@pytest.mark.parametrize(
    "setting, flags, expected",
    [
        ("off", ["--start-server"], "server started, python_exec False"),
        ("off", ["--start-server", "--enable-python-exec"], "server started, python_exec True"),
        ("keep", ["--start-server"], "server started, python_exec True"),
        ("off", ["--enable-python-exec"], "needs --start-server"),
        ("no mcp", ["--start-server", "--enable-python-exec"], "MCP support is off"),
    ],
)
def test_main_enables_python_exec_before_the_server_starts(setting, flags, expected):
    software_dir = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [sys.executable, "-c", RUN_MAIN, setting, *flags],
        cwd=software_dir,
        env={**os.environ, "QT_API": "pyqt6", "QT_QPA_PLATFORM": "offscreen", "PYTHONPATH": str(software_dir)},
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert expected in result.stdout + result.stderr, result.stdout + result.stderr
