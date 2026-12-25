"""Qt-thread bridge for GUI side effects. Headless-safe: no-ops without a GUI."""

from contextlib import contextmanager
from typing import Callable, Optional

import squid.logging

try:
    from qtpy.QtCore import Q_ARG, QMetaObject, Qt, QThread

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

    @property
    def gui(self):
        """The window, None when there is none (headless)."""
        return self._gui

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

    @contextmanager
    def scan_regions_held(self):
        """The shared regions are the caller's for the length of the block: a run's regions are built and started.

        The window's wellplate tab follows the stage and replaces the shared regions with its own grid whenever the
        stage comes to rest and no run is in progress, which a run is only once its thread is alive. The hold is
        made on the window's thread and waited for: when the block begins no replacement is under way, and none
        follows before the block ends. A hold that cannot be made raises: the run would image whatever the tab
        put there. Without a window nothing follows the stage.
        """
        if not QT_AVAILABLE or self._gui is None:
            yield
            return
        tab = self._gui.wellplateMultiPointWidget
        QMetaObject.invokeMethod(tab, "hold_scan_regions_for_a_start", Qt.BlockingQueuedConnection, Q_ARG(bool, True))
        try:
            yield
        finally:
            # The run may have started by now: a failure here must not turn it into a failed start
            try:
                QMetaObject.invokeMethod(
                    tab, "hold_scan_regions_for_a_start", Qt.BlockingQueuedConnection, Q_ARG(bool, False)
                )
            except Exception as e:
                self._log.error(f"The window's tab was not told that the start is over: {e}")

    def show_reserved(self, reserved: bool) -> None:
        """Show in the window whether the microscope is reserved over the API, and wait for it.

        Also called on the window's own thread (its "Take back" button ends the reservation): a blocking call from a
        thread to itself never returns, so there the slot is called as it is."""
        if not QT_AVAILABLE or self._gui is None:
            return
        try:
            if QThread.currentThread() == self._gui.thread():
                self._gui.set_reserved_over_the_api(reserved)
            else:
                QMetaObject.invokeMethod(
                    self._gui, "set_reserved_over_the_api", Qt.BlockingQueuedConnection, Q_ARG(bool, reserved)
                )
        except Exception as e:
            self._log.error(f"The window was not told that the microscope is {'' if reserved else 'not '}reserved: {e}")

    def offer_take_back(self, take_back: Callable[[], Optional[str]]) -> None:
        """Give the window what its "Take back" button calls: it ends the reservation, and returns None, or the
        sentence that says why the reservation stays. Without a window there is no button."""
        if self._gui is not None:
            self._gui.take_back_from_the_api = take_back

    def get_performance_mode(self) -> Optional[bool]:
        """None when headless (no GUI attached) -- callers surface this as null."""
        if self._gui is None:
            return None
        return bool(getattr(self._gui, "performance_mode", False))

    def set_performance_mode(self, enabled: bool) -> None:
        """Switch the window's performance mode, and wait for it: the window's own slot does what a click on the
        button does, on the window's thread. (QTimer.singleShot from this thread, which has no Qt event loop, never
        fires; and the button's setChecked() alone does not switch the mode.)"""
        if not QT_AVAILABLE or self._gui is None:
            return
        try:
            QMetaObject.invokeMethod(
                self._gui, "set_performance_mode", Qt.BlockingQueuedConnection, Q_ARG(bool, enabled)
            )
        except Exception as e:
            self._log.error(f"GUI performance-mode switch failed: {e}")
