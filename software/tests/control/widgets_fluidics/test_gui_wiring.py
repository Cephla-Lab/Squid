"""Light wiring checks for the Fluidics tabs in the HCS GUI.

The full-GUI test (test_HighContentScreeningGui.py) stays out of CI, so these assert the
integration points at the source level instead of instantiating the window.
"""

import inspect

import control.gui_hcs as gui_hcs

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
    # the record tab is height-fitted to its page: a HELD panel shown later must refit it, not be squeezed
    assert "signal_size_changed.connect(lambda: self.resizeCurrentTab(self.recordTabWidget))" in src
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
    assert "return False" in helper_src.split("end_run_for_exit(15)")[1]
    assert "offer_recovery" not in _source("showEvent")  # deferred to system_ready
    assert "fluidicsDisplayTab.shutdown()" in _source("_cleanup_common")
    from control.widgets_fluidics.display_tab import FluidicsDisplayTab

    shutdown_src = inspect.getsource(FluidicsDisplayTab.shutdown)
    assert "disconnect_logging" in shutdown_src and "close_recordings" in shutdown_src


def test_the_start_preflight_warns_when_no_slack_notifier_is_configured_or_no_watchdog_runs():
    # warnings, not blocking problems: a held run would otherwise go unreported
    setup_src = _source("_setup_fluidics_widgets")
    assert "notify_check=fluidics_notify_check" in setup_src and "notifier.enabled" in setup_src
    assert "squid.acquisition_state.watchdog_problem()" in setup_src


def test_the_start_preflight_warns_when_watchdog_alerts_are_turned_off():
    # the watchdog keeps its heartbeat with "Enable watchdog alerts" unchecked, but drops every alert
    assert gui_hcs.fluidics_notification_warnings(True, True, None) == []
    (warning,) = gui_hcs.fluidics_notification_warnings(True, False, None)
    assert "watchdog alerts are off" in warning.lower() and "Enable watchdog alerts" in warning
    assert len(gui_hcs.fluidics_notification_warnings(False, True, None)) == 1  # Slack off
    assert len(gui_hcs.fluidics_notification_warnings(True, True, "the acquisition watchdog is not running")) == 1
    assert "control._def.SlackNotifications.WATCHDOG_ENABLED" in _source("_setup_fluidics_widgets")
