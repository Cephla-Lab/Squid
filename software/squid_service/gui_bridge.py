"""Qt-thread bridge for GUI side effects. Headless-safe: no-ops without a GUI."""

from typing import Optional

import squid.logging

try:
    from qtpy.QtCore import Q_ARG, QMetaObject, Qt, QTimer

    QT_AVAILABLE = True
except ImportError:
    QT_AVAILABLE = False


class GuiBridge:
    def __init__(self, gui=None):
        self._log = squid.logging.get_logger(self.__class__.__name__)
        self._gui = gui

    @property
    def has_gui(self) -> bool:
        return self._gui is not None

    def _widget_for_type(self, widget_type: str):
        if self._gui is None:
            return None
        if widget_type == "wellplate":
            return self._gui.wellplateMultiPointWidget
        if widget_type == "flexible":
            return self._gui.flexibleMultiPointWidget
        return None

    def sync_yaml_to_widgets(self, yaml_data, yaml_path: str) -> None:
        """Refresh the acquisition tab's controls from the YAML and wait for it, as the control server does.

        MUST complete before the regions are built from the file: loading the file into the tab rebuilds the shared
        ScanCoordinates from the tab's controls, so a queued call would race the rebuild (and QTimer.singleShot from
        a thread without a Qt event loop never fires at all). The slot's dialogs are unreachable from here: the
        caller parsed the file and checked its widget type and the hardware before this call.
        """
        if not QT_AVAILABLE or self._gui is None:
            return
        widget = self._widget_for_type(yaml_data.widget_type)
        if widget is None:
            return
        # PyQt's invokeMethod raises if it cannot make the call, and otherwise returns what the slot returned (None
        # for these slots), so the return value says nothing about success.
        try:
            QMetaObject.invokeMethod(
                widget, "load_acquisition_yaml_slot", Qt.BlockingQueuedConnection, Q_ARG(str, yaml_path)
            )
        except Exception as e:
            self._log.error(f"GUI YAML sync failed: {e}")

    def set_acquisition_state(self, yaml_data, running: bool) -> None:
        """MUST complete before run_acquisition() (napari layer scale race, PR #463)."""
        if not QT_AVAILABLE or self._gui is None:
            return
        widget = self._widget_for_type(yaml_data.widget_type)
        if widget is None:
            return
        # As in sync_yaml_to_widgets: a failed call raises, and the return value is the slot's (None).
        try:
            QMetaObject.invokeMethod(
                widget,
                "set_acquisition_running_state",
                Qt.BlockingQueuedConnection,
                Q_ARG(bool, running),
                Q_ARG(int, yaml_data.nz),
                Q_ARG(float, yaml_data.delta_z_um),
            )
        except Exception as e:
            self._log.error(f"GUI acquisition-state update failed: {e}")

    def get_performance_mode(self) -> Optional[bool]:
        """None when headless (no GUI attached) -- callers surface this as null."""
        if self._gui is None:
            return None
        return bool(getattr(self._gui, "performance_mode", False))

    def set_performance_mode(self, enabled: bool) -> None:
        """Mirrors the legacy TCP `_cmd_set_performance_mode`. Fire-and-forget
        (CLAUDE.md-approved pattern here: no caller needs to wait for completion) --
        schedules the toggle on the Qt main thread and returns immediately."""
        if not QT_AVAILABLE or self._gui is None:
            return
        if not hasattr(self._gui, "performanceModeToggle"):
            self._log.error("performanceModeToggle not available on GUI")
            return

        def update():
            try:
                self._gui.performanceModeToggle.setChecked(enabled)
            except Exception as e:
                self._log.error(f"GUI performance-mode toggle failed: {e}")

        QTimer.singleShot(0, update)
