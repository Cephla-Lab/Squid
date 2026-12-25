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


def test_without_a_window_both_calls_do_nothing():
    bridge = GuiBridge()
    yaml_data = SimpleNamespace(widget_type="wellplate", nz=1, delta_z_um=1.0)

    bridge.sync_yaml_to_widgets(yaml_data, "/runs/acquisition.yaml")
    bridge.set_acquisition_state(yaml_data, running=True)

    assert bridge.has_gui is False
