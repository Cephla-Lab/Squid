"""GuiBridge: the core service's calls into the window, made from the REST server's thread.

Both calls a start makes must have ended when they return: loading the file into the tab rebuilds the shared regions
from the tab's controls (the service builds them from the file right after), and the tab's running state must be set
before run_acquisition(). The tabs here are stand-ins with the two slots of the real ones (control/widgets).
"""

import threading
from types import SimpleNamespace

from qtpy.QtCore import QObject, QThread, Slot

from squid_service.gui_bridge import GuiBridge


class _Tab(QObject):
    def __init__(self):
        super().__init__()
        self.calls = []

    def _on_own_thread(self) -> bool:
        return QThread.currentThread() is self.thread()

    @Slot(str)
    def load_acquisition_yaml_slot(self, file_path):
        self.calls.append(("load", file_path, self._on_own_thread()))

    @Slot(bool, int, float)
    def set_acquisition_running_state(self, is_running, nz, delta_z_um):
        self.calls.append(("running", is_running, nz, delta_z_um, self._on_own_thread()))

    @Slot(bool)
    def hold_scan_regions_for_a_start(self, held):
        self.calls.append(("held", held, self._on_own_thread()))


class _Window(QObject):
    """A window with the one slot the bridge calls on the window itself."""

    def __init__(self):
        super().__init__()
        self.wellplateMultiPointWidget = _Tab()
        self.flexibleMultiPointWidget = _Tab()
        self.calls = []

    @Slot(bool)
    def set_performance_mode(self, enabled):
        self.calls.append(("performance mode", enabled, QThread.currentThread() is self.thread()))

    @Slot(bool)
    def set_reserved_over_the_api(self, reserved):
        self.calls.append(("reserved", reserved, QThread.currentThread() is self.thread()))


def _from_another_thread(qtbot, call):
    """Run call() on a thread without a Qt event loop, as the REST server does; returns what it returned."""
    result = []
    thread = threading.Thread(target=lambda: result.append(call()), name="rest-server")
    thread.start()
    qtbot.waitUntil(lambda: not thread.is_alive(), timeout=10000)
    thread.join()
    return result[0]


def test_the_file_is_loaded_into_its_tab_before_the_call_returns(qtbot):
    wellplate, flexible = _Tab(), _Tab()
    bridge = GuiBridge(SimpleNamespace(wellplateMultiPointWidget=wellplate, flexibleMultiPointWidget=flexible))
    yaml_data = SimpleNamespace(widget_type="wellplate", nz=3, delta_z_um=1.5)

    def load_then_look():
        bridge.sync_yaml_to_widgets(yaml_data, "/runs/acquisition.yaml")
        return list(wellplate.calls)

    seen_on_return = _from_another_thread(qtbot, load_then_look)

    assert seen_on_return == [("load", "/runs/acquisition.yaml", True)]  # done, and on the window's thread
    assert flexible.calls == []


def test_the_tab_s_running_state_is_set_before_the_call_returns(qtbot):
    wellplate, flexible = _Tab(), _Tab()
    bridge = GuiBridge(SimpleNamespace(wellplateMultiPointWidget=wellplate, flexibleMultiPointWidget=flexible))
    yaml_data = SimpleNamespace(widget_type="wellplate", nz=3, delta_z_um=1.5)

    def set_then_look():
        bridge.set_acquisition_state(yaml_data, running=True)
        return list(wellplate.calls)

    seen_on_return = _from_another_thread(qtbot, set_then_look)

    assert seen_on_return == [("running", True, 3, 1.5, True)]
    assert flexible.calls == []


def test_the_tab_leaves_the_regions_alone_from_the_first_line_of_the_block_to_its_end(qtbot):
    """The tab that follows the stage rewrites the shared regions on the window's thread. The hold is made there and
    waited for, so no rewrite can be under way, or come later, while the service builds a run's regions."""
    wellplate, flexible = _Tab(), _Tab()
    bridge = GuiBridge(SimpleNamespace(wellplateMultiPointWidget=wellplate, flexibleMultiPointWidget=flexible))

    def hold_and_look():
        with bridge.scan_regions_held():
            inside = list(wellplate.calls)
        return inside, list(wellplate.calls)

    inside, after = _from_another_thread(qtbot, hold_and_look)

    assert inside == [("held", True, True)]
    assert after == [("held", True, True), ("held", False, True)]
    assert flexible.calls == []  # only the wellplate tab follows the stage


def test_the_regions_are_let_go_when_the_block_raises(qtbot):
    wellplate = _Tab()
    bridge = GuiBridge(SimpleNamespace(wellplateMultiPointWidget=wellplate, flexibleMultiPointWidget=_Tab()))

    def hold_and_fail():
        try:
            with bridge.scan_regions_held():
                raise RuntimeError("the start failed")
        except RuntimeError as e:
            return str(e)

    assert _from_another_thread(qtbot, hold_and_fail) == "the start failed"
    assert wellplate.calls == [("held", True, True), ("held", False, True)]


def test_performance_mode_is_switched_on_the_window_s_thread_before_the_call_returns(qtbot):
    """It was handed to QTimer.singleShot from the REST server's thread, which has no Qt event loop: never run.
    Seen in the simulated window: the request answered 200 and performance mode stayed as it was."""
    window = _Window()
    bridge = GuiBridge(window)

    def switch_then_look():
        bridge.set_performance_mode(True)
        return list(window.calls)

    assert _from_another_thread(qtbot, switch_then_look) == [("performance mode", True, True)]


def test_the_window_shows_the_reservation_before_the_call_returns(qtbot):
    window = _Window()
    bridge = GuiBridge(window)

    def reserve_then_look():
        bridge.show_reserved(True)
        return list(window.calls)

    assert _from_another_thread(qtbot, reserve_then_look) == [("reserved", True, True)]


def test_the_window_s_own_thread_ends_the_reservation_without_waiting_for_itself(qtbot):
    """The "Take back" button is clicked on the window's thread. A blocking call from a thread to itself never
    returns: the bridge must call the slot as it is."""
    window = _Window()
    bridge = GuiBridge(window)

    bridge.show_reserved(False)  # this thread is the window's

    assert window.calls == [("reserved", False, True)]


def test_the_window_gets_what_its_take_back_button_calls():
    window = _Window()

    def take_back():
        return None

    GuiBridge(window).offer_take_back(take_back)

    assert window.take_back_from_the_api is take_back


def test_without_a_window_nobody_is_shown_or_offered_anything():
    bridge = GuiBridge()

    bridge.show_reserved(True)
    bridge.offer_take_back(lambda: None)


def test_without_a_window_the_regions_need_no_hold():
    ran = []
    with GuiBridge().scan_regions_held():
        ran.append(True)
    assert ran == [True]


def test_without_a_window_both_calls_do_nothing():
    bridge = GuiBridge()
    yaml_data = SimpleNamespace(widget_type="wellplate", nz=1, delta_z_um=1.0)

    bridge.sync_yaml_to_widgets(yaml_data, "/runs/acquisition.yaml")
    bridge.set_acquisition_state(yaml_data, running=True)

    assert bridge.has_gui is False
