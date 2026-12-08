"""python_exec kept on across restarts: [GENERAL] keep_mcp_python_exec_enabled, --enable-python-exec, and the
Settings menu items that set them. No server is started here (nothing binds a port)."""

import re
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


def test_save_keep_does_not_take_a_continuation_line_for_a_section(tmp_path):
    # "    [not_a_section]" continues the value of notes; it is not a section boundary, so the key after it is found
    # and replaced rather than a second one added (which would stop Squid starting with DuplicateOptionError)
    ini = tmp_path / "configuration_test.ini"
    ini.write_text("[GENERAL]\nnotes = example\n    [not_a_section]\nkeep_mcp_python_exec_enabled = True\n")
    assert save_keep_python_exec_enabled(str(ini), False) is True
    assert _saved_keep(ini) is False
    assert ini.read_text().count("keep_mcp_python_exec_enabled") == 1
    parser = ConfigParser()
    parser.read(ini)
    assert parser.get("GENERAL", "notes") == "example\n[not_a_section]"  # left as it was


@pytest.mark.parametrize(
    "old",
    [
        "keep_mcp_python_exec_enabled =\n    False\n",
        "keep_mcp_python_exec_enabled = False\n    and more\n",
        "keep_mcp_python_exec_enabled = False\n    [looks_like_a_section]\n",
        "keep_mcp_python_exec_enabled = False\n\n# a comment\n    still the value\n",
    ],
)
def test_save_keep_replaces_a_value_with_continuation_lines(tmp_path, old):
    ini = tmp_path / "configuration_test.ini"
    ini.write_text(f"[GENERAL]\ncamera_type = Default\n{old}other_key = 1\n\n[OTHER]\nx = 2\n")
    assert save_keep_python_exec_enabled(str(ini), True) is True
    assert _saved_keep(ini) is True  # not "True\nFalse", which start-up would not take as True
    parser = ConfigParser()
    parser.read(ini)
    assert parser.get("GENERAL", "camera_type") == "Default" and parser.get("GENERAL", "other_key") == "1"
    assert parser.get("OTHER", "x") == "2"


def test_save_keep_writes_nothing_that_would_not_read_back(tmp_path, monkeypatch):
    # Whatever the edit gets wrong, the ini is parsed before it is written and left as it was
    import control.utils

    ini = tmp_path / "configuration_test.ini"
    original = "[GENERAL]\ncamera_type = Default\nkeep_mcp_python_exec_enabled = False\n"
    ini.write_text(original)
    edits = {
        "duplicate key": lambda text, updates, comment: (text + "keep_mcp_python_exec_enabled = True\n", {}),
        "wrong value": lambda text, updates, comment: (
            text.replace("= False", "= True\n    False"),
            {},
        ),
        "key missing": lambda text, updates, comment: ("[GENERAL]\ncamera_type = Default\n", {}),
    }
    for name, edit in edits.items():
        monkeypatch.setattr(control.utils, "update_ini_text", edit)
        assert save_keep_python_exec_enabled(str(ini), True) is False, name
        assert ini.read_text() == original, name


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
