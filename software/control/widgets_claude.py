"""Anthropic API key dialog and MCP Python Exec menu items for Claude Code integration.

Provides a dialog for entering the Anthropic API key used when launching
Claude Code from the GUI. The key is cached locally in cache/claude_api_key.yaml.
Also adds the "Enable MCP Python Exec" and "Keep MCP Python Exec Enabled Across Restarts"
Settings menu items.
"""

import os

import yaml

from qtpy.QtCore import Qt
from qtpy.QtGui import QAction
from qtpy.QtWidgets import (
    QDialog,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
)

import control.theme as theme
import control._def
from control.microscope_control_server import save_keep_python_exec_enabled
import squid.logging

log = squid.logging.get_logger(__name__)

CACHE_FILE = "cache/claude_api_key.yaml"

_MASK_CHAR = "\u2022"  # bullet character for masking


def load_claude_api_key_from_cache():
    """Load Anthropic API key from cache file into runtime config.

    This should be called during application startup to restore
    the API key from the cache file.
    """
    if not os.path.exists(CACHE_FILE):
        return
    try:
        with open(CACHE_FILE, "r") as f:
            data = yaml.safe_load(f)
        if data is None:
            return
        if not isinstance(data, dict):
            log.error("Anthropic API key cache file has unexpected format (expected YAML dict)")
            return
        key = data.get("api_key")
        if key:
            if not isinstance(key, str):
                log.error("Anthropic API key cache has invalid type " f"(expected str, got {type(key).__name__})")
                return
            control._def.ANTHROPIC_API_KEY = key
            log.info("Loaded Anthropic API key from cache")
    except (yaml.YAMLError, OSError) as e:
        log.error(f"Failed to load Anthropic API key from cache: {e}")


class ClaudeApiKeyDialog(QDialog):
    """Dialog for entering the Anthropic API key used by Claude Code."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Set Anthropic API Key")
        self.setWindowFlags(self.windowFlags() | Qt.WindowStaysOnTopHint)
        self.setModal(True)
        self.setMinimumWidth(500)

        self._stored_key = ""
        self._is_visible = False

        self._setup_ui()
        self._load_key()
        self._connect_signals()

    def _setup_ui(self):
        layout = QVBoxLayout(self)

        # API key input — multi-line for long keys
        layout.addWidget(QLabel("API Key:"))
        self.textedit_api_key = QPlainTextEdit()
        self.textedit_api_key.setPlaceholderText("sk-ant-...")
        self.textedit_api_key.setMaximumHeight(60)
        self.textedit_api_key.setTabChangesFocus(True)
        layout.addWidget(self.textedit_api_key)

        # Show/hide toggle
        toggle_layout = QHBoxLayout()
        self.btn_show = QPushButton("Show")
        self.btn_show.setCheckable(True)
        self.btn_show.setMaximumWidth(60)
        toggle_layout.addWidget(self.btn_show)
        toggle_layout.addStretch()
        layout.addLayout(toggle_layout)

        # Help text
        help_label = QLabel(
            "<small>Get your API key from "
            '<a href="https://console.anthropic.com/settings/keys">console.anthropic.com</a>.<br>'
            "The key is stored locally and passed to Claude Code on launch.</small>"
        )
        help_label.setWordWrap(True)
        help_label.setOpenExternalLinks(True)
        theme.set_role(help_label, "note-gray")
        layout.addWidget(help_label)

        # Status label
        self.label_status = QLabel("")
        theme.set_role(self.label_status, "note-gray")
        layout.addWidget(self.label_status)

        # Buttons
        button_layout = QHBoxLayout()
        self.btn_clear = QPushButton("Clear")
        self.btn_save = QPushButton("Save")
        self.btn_close = QPushButton("Close")
        button_layout.addWidget(self.btn_clear)
        button_layout.addStretch()
        button_layout.addWidget(self.btn_save)
        button_layout.addWidget(self.btn_close)
        layout.addLayout(button_layout)

    def _connect_signals(self):
        self.btn_show.toggled.connect(self._toggle_visibility)
        self.btn_clear.clicked.connect(self._clear_key)
        self.btn_save.clicked.connect(self._save_key)
        self.btn_close.clicked.connect(self.close)
        self.textedit_api_key.textChanged.connect(self._on_text_changed)

    def _on_text_changed(self):
        if self._is_visible:
            self._stored_key = self.textedit_api_key.toPlainText().replace("\n", "").strip()

    def _toggle_visibility(self, show: bool):
        self._is_visible = show
        if show:
            self.textedit_api_key.setReadOnly(False)
            self.textedit_api_key.setPlainText(self._stored_key)
            self.btn_show.setText("Hide")
        else:
            self._stored_key = self.textedit_api_key.toPlainText().replace("\n", "").strip()
            self.textedit_api_key.setPlainText(_MASK_CHAR * len(self._stored_key))
            self.textedit_api_key.setReadOnly(True)
            self.btn_show.setText("Show")

    def _load_key(self):
        key = control._def.ANTHROPIC_API_KEY or ""
        self._stored_key = key
        # Start masked and read-only
        self.textedit_api_key.setPlainText(_MASK_CHAR * len(key))
        self.textedit_api_key.setReadOnly(True)

    def _save_key(self):
        """Save the API key to runtime config and cache file."""
        if self._is_visible:
            self._stored_key = self.textedit_api_key.toPlainText().replace("\n", "").strip()
        key = self._stored_key or None

        data = {"api_key": key}
        try:
            os.makedirs(os.path.dirname(CACHE_FILE), exist_ok=True)
            fd = os.open(CACHE_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                yaml.dump(data, f, default_flow_style=False)
            control._def.ANTHROPIC_API_KEY = key
            self.label_status.setText("Saved" if key else "Cleared")
            theme.set_role(self.label_status, "status-ok")
            log.info("Anthropic API key %s in cache", "saved" if key else "cleared")
        except (OSError, yaml.YAMLError) as e:
            self.label_status.setText(f"Failed to save: {e}")
            theme.set_role(self.label_status, "status-bad")
            log.error(f"Failed to save Anthropic API key: {e}")

    def _clear_key(self):
        self._stored_key = ""
        self.textedit_api_key.clear()
        self._save_key()


PYTHON_EXEC_WARNING = (
    "Enabling MCP Python Exec allows AI agents to execute arbitrary Python code "
    "with full access to microscope hardware and system resources.\n\n"
    "Only enable this if you trust the connected MCP client.\n\n"
    "Warning: Even trusted clients can execute code that may cause unintended "
    "damage to hardware or samples due to bugs or mistakes.\n\n"
    "Do you want to continue?"
)


def add_python_exec_menu_actions(menu, parent, control_server):
    """Add "Enable MCP Python Exec" and "Keep MCP Python Exec Enabled Across Restarts" to menu; returns both actions.

    Enable: checking it asks for confirmation, then turns python_exec on for this session. Unchecking it turns
    python_exec off and also unchecks Keep, so it stays off after a restart too.
    Keep: saved as [GENERAL] keep_mcp_python_exec_enabled in the machine ini; while it is on, Squid starts with
    python_exec on and no confirmation dialog (for unattended relaunches). Checking it turns python_exec on now as
    well, asking for confirmation if it is off. Unchecking it leaves this session as it is and only stops python_exec
    coming back on at the next start.
    Both start from the actual state, so python_exec turned on at start-up shows as checked.
    """
    exec_action = QAction("Enable MCP Python Exec", parent)
    exec_action.setCheckable(True)
    exec_action.setChecked(control_server.is_python_exec_enabled())
    exec_action.setToolTip("Allow MCP clients (e.g., Claude Code) to execute arbitrary Python code")

    keep_action = QAction("Keep MCP Python Exec Enabled Across Restarts", parent)
    keep_action.setCheckable(True)
    keep_action.setChecked(control._def.KEEP_MCP_PYTHON_EXEC_ENABLED is True)
    keep_action.setToolTip(
        "Start Squid with MCP Python Exec already enabled, without asking, e.g. for unattended relaunches.\n"
        "Saved in the machine configuration file. Turning off Enable MCP Python Exec turns this off too."
    )

    def set_checked_quietly(action, checked):
        blocked = action.blockSignals(True)
        action.setChecked(checked)
        action.blockSignals(blocked)

    def on_exec_toggled(checked):
        if checked:
            reply = QMessageBox.warning(
                parent, "Security Warning", PYTHON_EXEC_WARNING, QMessageBox.Yes | QMessageBox.No, QMessageBox.No
            )
            if reply == QMessageBox.Yes:
                control_server.set_python_exec_enabled(True)
            else:
                set_checked_quietly(exec_action, False)
        else:
            control_server.set_python_exec_enabled(False)
            if keep_action.isChecked():
                keep_action.setChecked(False)  # on_keep_toggled saves it

    def on_keep_toggled(checked):
        if checked and not exec_action.isChecked():
            exec_action.setChecked(True)  # asks for confirmation
            if not exec_action.isChecked():  # declined
                set_checked_quietly(keep_action, False)
                return
        if save_keep_python_exec_enabled(control._def.CACHED_CONFIG_FILE_PATH, checked):
            control._def.KEEP_MCP_PYTHON_EXEC_ENABLED = checked
            log.info(f"keep_mcp_python_exec_enabled = {checked} saved to {control._def.CACHED_CONFIG_FILE_PATH}")
            return
        set_checked_quietly(keep_action, not checked)
        log.error("Could not save keep_mcp_python_exec_enabled to the machine configuration file")
        # Only the saved setting is known here: a restart from the app keeps the command line, so a start with
        # --enable-python-exec still has python_exec on whatever the checkbox says.
        QMessageBox.warning(
            parent,
            "MCP Python Exec",
            "The setting could not be saved to the machine configuration file, so the saved "
            '"Keep MCP Python Exec Enabled Across Restarts" setting was not changed.\n\n'
            "If Squid was started with --enable-python-exec, a restart from within Squid keeps that option.",
        )

    exec_action.toggled.connect(on_exec_toggled)
    keep_action.toggled.connect(on_keep_toggled)
    menu.addAction(exec_action)
    menu.addAction(keep_action)
    return exec_action, keep_action
