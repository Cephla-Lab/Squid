"""Light wiring checks for the Fluidics tabs in the HCS GUI.

The full-GUI test (test_HighContentScreeningGui.py) stays out of CI, so these assert the
integration points at the source level instead of instantiating the window.
"""

import inspect
from types import SimpleNamespace

from qtpy.QtWidgets import QMessageBox

import control.gui_hcs as gui_hcs
from control.core.fluidics_protocol.runner import RunControlRefused

GUI = gui_hcs.HighContentScreeningGui


def _source(name):
    return inspect.getsource(getattr(GUI, name))


def test_the_fluidics_tab_name_and_hooks_exist():
    assert GUI.FLUIDICS_TAB_NAME == "Fluidics"
    for hook in (
        "_setup_fluidics_widgets",
        "_set_fluidics_protocol_active",
        "_handle_fluidics_notification",
        "_confirm_end_fluidics_run",
    ):
        assert callable(getattr(GUI, hook))


def test_load_widgets_builds_the_fluidics_widgets_when_fluidics_is_present():
    src = _source("loadWidgets" if hasattr(GUI, "loadWidgets") else "load_widgets")
    assert "self._setup_fluidics_widgets()" in src
    assert src.index("_setup_fluidics_widgets") < src.index("setupRecordTabWidget")


def test_the_display_and_record_tabs_are_added():
    assert "self.imageDisplayTabs.addTab(self.fluidicsDisplayTab, self.FLUIDICS_TAB_NAME)" in _source(
        "_setup_fluidics_widgets"
    )
    assert 'self.recordTabWidget.addTab(self.fluidicsProtocolWidget, "Fluidics Protocol")' in _source(
        "setupRecordTabWidget"
    )


def test_napari_toggle_exempts_the_fluidics_tab():
    assert "self.FLUIDICS_TAB_NAME" in _source("_set_napari_tabs_enabled")


def test_signals_are_connected_and_the_imaging_port_feeds_napari():
    src = _source("make_connections")
    assert "signal_acquisition_started.connect(self.toggleAcquisitionStart)" in src
    assert "signal_acquisition_started.connect(self._set_fluidics_protocol_active)" in src
    assert "signal_run_notification.connect(self._handle_fluidics_notification)" in src
    assert "setCurrentWidget(self.fluidicsDisplayTab)" in _source("_set_fluidics_protocol_active")
    # widget-to-widget wiring lives in the fluidics package, not in gui_hcs
    assert "wire_fluidics(self.fluidicsDisplayTab, self.fluidicsProtocolWidget)" in _source("_setup_fluidics_widgets")
    import control.widgets_fluidics as widgets_fluidics

    wire_src = inspect.getsource(widgets_fluidics.wire_fluidics)
    assert "signal_reagent_rows.connect(display_tab.reagents_table.set_rows)" in wire_src
    assert "system_ready.connect" in wire_src  # startup recovery waits for Initialize
    assert "refresh_validation" in wire_src  # Initialize re-judges the open protocol
    assert "run_line_provider = protocol_widget.run_line" in wire_src
    napari_src = _source("makeNapariConnections")
    assert "self.qtImagingPort.signal_acquisition_channels" in napari_src
    assert "self.qtImagingPort.signal_acquisition_shape" in napari_src


def test_a_running_protocol_freezes_tab_and_region_behavior():
    assert "_fluidics_protocol_active" in _source("setAcquisitionDisplayTabs").split("performance_mode")[0]
    tab_src = _source("onTabChanged")
    assert "self.recordTabWidget.indexOf(" in tab_src
    assert tab_src.index("fluidicsProtocolWidget") < tab_src.index("is_flexible_acquisition")


def test_close_and_show_events_cover_the_protocol_lifecycle():
    close_src = _source("closeEvent")
    assert "_confirm_end_fluidics_run" in close_src and "Confirm Exit" in close_src
    assert "_confirm_end_fluidics_run" in _source("restart_application")
    helper_src = _source("_confirm_end_fluidics_run")
    # Ending the run is irreversible: it must come only after the user consents.
    assert helper_src.index("question") < helper_src.index("end_run_for_exit(15)")
    # A run that will not unwind cancels the exit rather than racing hardware teardown.
    assert "return False" in helper_src.split("if not ended:")[1]
    assert "offer_recovery" not in _source("showEvent")  # deferred to system_ready
    assert "fluidicsDisplayTab.shutdown()" in _source("_cleanup_common")
    from control.widgets_fluidics.display_tab import FluidicsDisplayTab

    shutdown_src = inspect.getsource(FluidicsDisplayTab.shutdown)
    assert "disconnect_logging" in shutdown_src and "close_recordings" in shutdown_src


def _confirm_end_with(monkeypatch, end_run_for_exit, action="exit"):
    """_confirm_end_fluidics_run with an active run that the user agrees to end: (its answer, the warnings shown)."""
    warnings = []
    monkeypatch.setattr(QMessageBox, "question", lambda *args, **kwargs: QMessageBox.Yes)
    monkeypatch.setattr(QMessageBox, "warning", lambda parent, title, text, *args, **kwargs: warnings.append(text))
    window = SimpleNamespace(
        fluidicsProtocolWidget=SimpleNamespace(is_run_active=lambda: True, end_run_for_exit=end_run_for_exit)
    )
    return GUI._confirm_end_fluidics_run(window, action), warnings


def test_a_run_that_ends_in_time_lets_squid_close(monkeypatch):
    assert _confirm_end_with(monkeypatch, lambda timeout: True) == (True, [])


def test_a_run_that_does_not_end_in_time_cancels_the_exit(monkeypatch):
    confirmed, warnings = _confirm_end_with(monkeypatch, lambda timeout: False)
    assert confirmed is False
    assert len(warnings) == 1 and "did not end within 15 s" in warnings[0]


def test_a_run_whose_controls_are_refused_cancels_the_exit_and_says_what_to_do(monkeypatch):
    """An agent session: the run cannot be ended while a stop is in progress. The question could only be answered
    after the stop ran past its time limit, so "try again" alone would lead to the same refusal."""

    def refused(timeout):
        raise RunControlRefused("cannot abort the protocol run: a stop is in progress")

    confirmed, warnings = _confirm_end_with(monkeypatch, refused, action="restart")
    assert confirmed is False
    assert len(warnings) == 1
    assert "cannot abort the protocol run: a stop is in progress" in warnings[0]
    assert "Not restarting yet" in warnings[0]
    assert "you are driving" in warnings[0] and "Unlock anyway" in warnings[0]
