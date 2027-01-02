import pytest

import squid.logging

pytest.importorskip("fluidics")

from control.widgets_fluidics.log_view import FluidicsLogView, ReagentsTable


def test_log_view_receives_fluidics_records_and_autoscrolls(qtbot):
    import logging

    view = FluidicsLogView()
    qtbot.addWidget(view)
    view.connect_logging()
    try:
        log = logging.getLogger("fluidics.test_tab")  # a library-style logger
        log.setLevel(logging.INFO)
        for i in range(60):
            log.info(f"line {i}")
        qtbot.waitUntil(lambda: "line 59" in view.text_edit.toPlainText(), timeout=3000)
        bar = view.text_edit.verticalScrollBar()
        assert bar.value() == bar.maximum()
    finally:
        view.disconnect_logging()


def test_log_view_save_writes_the_visible_text(qtbot, tmp_path, monkeypatch):
    import control.widgets_fluidics.log_view as log_view_module

    view = FluidicsLogView()
    qtbot.addWidget(view)
    view.text_edit.appendPlainText("hello log")
    target = tmp_path / "out.log"
    monkeypatch.setattr(log_view_module.QFileDialog, "getSaveFileName", staticmethod(lambda *a, **k: (str(target), "")))
    view._save_log()
    assert target.read_text() == "hello log"


def test_reagents_table_renders_rows(qtbot):
    table = ReagentsTable()
    qtbot.addWidget(table)
    table.set_rows([(1, "probe 1", 500.0, 1500.0, 4500.0), (25, None, 0.0, 2000.0, 9000.0)])
    assert table.table.rowCount() == 2
    assert table.table.item(0, 1).text() == "probe 1"
    assert table.table.item(1, 1).text() == "—"
    assert table.table.item(1, 4).text() == "9000"


def test_reagent_export_quotes_awkward_names(qtbot, tmp_path, monkeypatch):
    import csv as csv_module

    import control.widgets_fluidics.log_view as log_view_module
    from control.widgets_fluidics.log_view import ReagentsTable

    table = ReagentsTable()
    qtbot.addWidget(table)
    table.set_rows([(1, 'probe, "red"', 10.0, 20.0, 30.0)])
    target = tmp_path / "reagents.csv"
    monkeypatch.setattr(log_view_module.QFileDialog, "getSaveFileName", staticmethod(lambda *a, **k: (str(target), "")))
    table._export()
    rows = list(csv_module.reader(target.open()))
    assert rows[1][1] == 'probe, "red"' and rows[1][0] == "1"


def test_log_view_catches_fluidics_loggers_only(qtbot):
    import logging

    from control.fluidics_system import install_logging_bridge

    install_logging_bridge()  # sets the library loggers to DEBUG, as in a live session
    view = FluidicsLogView()
    qtbot.addWidget(view)
    view.connect_logging()
    try:
        logging.getLogger("fluidics.control.syringe_pump").info("library record")
        logging.getLogger("XCaliburD").info("xcalibur record")
        squid.logging.get_logger("control.widgets_fluidics.system_panel").info("squid fluidics record")
        # not fluidics — must never reach the pane
        squid.logging.get_logger("Microcontroller").info("microcontroller noise")
        squid.logging.get_logger("control.core.multi_point_worker").info("acquisition noise")
        qtbot.waitUntil(lambda: "squid fluidics record" in view.text_edit.toPlainText(), timeout=3000)
        qtbot.wait(50)
        text = view.text_edit.toPlainText()
        assert "library record" in text and "xcalibur record" in text
        assert "microcontroller noise" not in text and "acquisition noise" not in text
    finally:
        view.disconnect_logging()


def _config_text(application="Flow Cell", tec=False, flow_sensors=True, monitor="off"):
    import yaml

    from tests.control.fluidics_test_config import CONFIG_YAML, TEC_CONFIG_YAML

    config = yaml.safe_load(TEC_CONFIG_YAML if tec else CONFIG_YAML)
    config["application"] = application
    if application == "Open Chamber":
        # the sections that application requires, as in the library's open_chamber_config.yaml fixture
        config["sample_selection_inlet"] = {"common_tubing_fluid_amount_ul": 900}
        config["samples"] = {"chamber_volume_ul": 1300}
    if flow_sensors:
        for sensor in config["flow_sensors"]:
            sensor["monitor"] = monitor
    else:
        del config["flow_sensors"]
    return yaml.safe_dump(config)


@pytest.fixture
def initialized_display_tab(qtbot, tmp_path, monkeypatch):
    """Build a FluidicsDisplayTab over a simulated system initialized from the given config text."""
    from control.fluidics_system import FluidicsService
    from control.widgets_fluidics.display_tab import FluidicsDisplayTab
    import control.widgets_fluidics.system_panel as system_panel_module
    from control.widgets_fluidics.system_panel import SystemPanel

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(SystemPanel, "_INITIALIZE_KWARGS", {"instant": True})
    # a failed Initialize raises a modal, which would hang the offscreen run; fail the test instead
    monkeypatch.setattr(system_panel_module.QMessageBox, "warning", staticmethod(lambda *a, **k: None))
    built = []

    def build(config_text, shown_at=None):
        config = tmp_path / "fluidics_config.yaml"
        config.write_text(config_text)
        service = FluidicsService(default_config_path=str(config), simulated=True)
        tab = FluidicsDisplayTab(service)
        qtbot.addWidget(tab)
        built.append((tab, service))
        if shown_at is not None:  # the application's order: on screen first, Initialize later
            tab.resize(*shown_at)
            tab.show()
            qtbot.waitExposed(tab)
        outcome = []
        tab.system_ready.connect(lambda: outcome.append(None))
        tab.system_panel.initialize_failed.connect(outcome.append)
        tab.system_panel.initialize_button.click()
        qtbot.waitUntil(lambda: bool(outcome), timeout=15000)
        assert outcome == [None], f"Initialize failed: {outcome[0]}"
        return tab

    yield build
    for tab, service in built:
        tab.shutdown()
        assert service.close() == []


def _tab_titles(tab):
    return [tab.tabs.tabText(i) for i in range(tab.tabs.count())]


def test_flow_tab_sits_between_temperature_and_reagents(initialized_display_tab):
    tab = initialized_display_tab(_config_text(tec=True))
    assert _tab_titles(tab) == ["Log", "Temperature", "Flow", "Reagents"]
    sensors = tab.service.system.devices.flow_sensors
    assert [w.sensor for w in tab.flow_tab.plot_widgets] == list(sensors)


def test_flow_tab_without_a_temperature_controller(initialized_display_tab):
    tab = initialized_display_tab(_config_text(tec=False))
    assert _tab_titles(tab) == ["Log", "Flow", "Reagents"]


def test_no_flow_tab_without_flow_sensors(initialized_display_tab):
    tab = initialized_display_tab(_config_text(flow_sensors=False))
    assert tab.flow_tab is None
    assert "Flow" not in _tab_titles(tab)


def test_draw_protection_is_switchable_on_a_flow_cell(initialized_display_tab):
    tab = initialized_display_tab(_config_text(monitor="warn"))
    (panel,) = tab.flow_tab.plot_widgets
    assert panel.monitor_combo.isEnabled() and panel.monitor_combo.currentText() == "warn"
    panel.monitor_combo.setCurrentText("stop")
    assert panel.sensor.monitor == "stop"


def test_inert_draw_protection_is_switched_off_and_said_so(initialized_display_tab, qtbot):
    # Only Flow Cell arms the sensors; the library's bring-up switches an inert mode off and
    # reports it as an issue. What is Squid's: the issue is shown, and the combo greys out.
    from fluidics.devices import ISSUE_DRAW_PROTECTION

    tab = initialized_display_tab(_config_text(application="Open Chamber", monitor="stop"))
    (panel,) = tab.flow_tab.plot_widgets
    assert not panel.monitor_combo.isEnabled() and panel.monitor_combo.currentText() == "off"
    ((kind, message),) = tab.service.issues
    assert kind == ISSUE_DRAW_PROTECTION and "syringe_draw" in message
    assert "bring-up issue" in tab.system_panel.status_label.text()


def test_shutdown_closes_an_open_flow_recording(initialized_display_tab, tmp_path, monkeypatch):
    import fluidics.qt.sensor_plots as sensor_plots

    tab = initialized_display_tab(_config_text())
    (panel,) = tab.flow_tab.plot_widgets
    target = tmp_path / "flow.csv"
    monkeypatch.setattr(sensor_plots.QFileDialog, "getSaveFileName", staticmethod(lambda *a, **k: (str(target), "")))
    panel.record_btn.click()
    recording = panel.file
    assert recording is not None and not recording.closed
    tab.shutdown()
    assert recording.closed and panel.file is None


def _scrolled_out(column):
    """Pixels of the instrument block that do not fit its pane."""
    return column.instrument_scroll.verticalScrollBar().maximum()


def _make_window_too_short(tab, qtbot):
    """Open the folded sections and give the window less height than both panes want (how much that is
    depends on the platform's widget sizes). Settled, the tabs are left exactly their minimum and the
    block scrolls for the rest."""
    from control.widgets import CollapsibleGroupBox

    column = tab.instrument_column
    for section in tab.manual_widget.findChildren(CollapsibleGroupBox):
        section.setCollapsed(False)
    tabs = column.widget(1)
    block = column.instrument_scroll.widget()
    qtbot.wait(50)  # the opened sections reach the size hints
    tab.resize(1500, block.sizeHint().height() + tabs.minimumSizeHint().height() - 100)
    qtbot.waitUntil(
        lambda: column.sizes()[1] == tabs.minimumSizeHint().height() and _scrolled_out(column) > 0, timeout=2000
    )


def test_a_short_window_scrolls_the_instrument_block_instead_of_flattening_the_plots(initialized_display_tab, qtbot):
    # A matplotlib canvas accepts any height down to nothing: a plain column squeezed the plots to a sliver.
    tab = initialized_display_tab(_config_text(tec=True), shown_at=(1500, 900))
    _make_window_too_short(tab, qtbot)
    for sensor_tab in (tab.temperature_tab, tab.flow_tab):
        tab.tabs.setCurrentWidget(sensor_tab)
        canvas = sensor_tab.plot_widgets[0].canvas
        # the plot's declared height is what keeps the tabs from being squeezed
        qtbot.waitUntil(lambda: canvas.height() >= canvas.minimumSizeHint().height() > 0, timeout=2000)


def test_the_instrument_block_is_never_clipped_sideways(initialized_display_tab, qtbot):
    tab = initialized_display_tab(_config_text(), shown_at=(1500, 900))
    scroll = tab.instrument_column.instrument_scroll
    _make_window_too_short(tab, qtbot)
    assert scroll.viewport().width() >= scroll.widget().minimumSizeHint().width()


def test_a_tall_window_shows_the_whole_instrument_block(initialized_display_tab, qtbot):
    # ~1300 px is where both panes fit. With the Flow page shown its plot's height counts, so a
    # floor of the column's own over the tabs' minimum would scroll the block here.
    tab = initialized_display_tab(_config_text(), shown_at=(1500, 1300))
    column = tab.instrument_column
    tab.tabs.setCurrentWidget(tab.flow_tab)
    qtbot.waitUntil(lambda: column.sizes()[0] >= column.instrument_scroll.widget().sizeHint().height(), timeout=2000)
    assert _scrolled_out(column) == 0


def test_a_dragged_divider_is_left_to_the_operator(initialized_display_tab, qtbot):
    tab = initialized_display_tab(_config_text(), shown_at=(1500, 900))
    column = tab.instrument_column
    _make_window_too_short(tab, qtbot)
    column.moveSplitter(250, 1)  # what dragging the handle does
    assert column.sizes()[0] == 250
    height = sum(column.sizes())
    tab.resize(1500, tab.height() + 100)
    qtbot.waitUntil(lambda: sum(column.sizes()) > height, timeout=2000)
    # the window scales both panes, as any splitter does; the rule no longer puts the block back
    block, tabs_height = column.sizes()
    assert block == round(250 * (block + tabs_height) / height)


def _folded(tab):
    from control.widgets import CollapsibleGroupBox

    return {s._title: s._collapsed for s in tab.manual_widget.findChildren(CollapsibleGroupBox)}


def _run_flow(tab, qtbot, monkeypatch, volume, rate, port):
    """Press Flow and return the draws the operation was asked for."""
    draws = []
    monkeypatch.setattr(tab.service.system.operations, "flow_reagent", lambda *args: draws.append(args))
    tab.reagent_combo.setCurrentIndex(tab.reagent_combo.findData(port))
    tab.flow_volume_spin.setValue(volume)
    tab.flow_rate_spin.setValue(rate)
    tab.flow_button.click()
    qtbot.waitUntil(lambda: not tab.quick_op_active(), timeout=5000)
    return draws


def test_single_device_sections_start_folded_and_open(initialized_display_tab, qtbot):
    from control.widgets import CollapsibleGroupBox

    tab = initialized_display_tab(_config_text(), shown_at=(1500, 900))
    assert _folded(tab) == {"Selector Valve Control": True, "Syringe Pump Control": True}
    qtbot.waitUntil(tab.manual_widget.isVisible, timeout=2000)  # Qt shows a newly added widget from the event loop
    assert not tab.manual_widget.pushButton.isVisible()
    for section in tab.manual_widget.findChildren(CollapsibleGroupBox):
        section._header.click()
    assert tab.manual_widget.pushButton.isVisible() and tab.manual_widget.valveCombo.isVisible()


def test_flow_lists_the_rig_s_reagents_and_follows_a_rename(initialized_display_tab):
    tab = initialized_display_tab(_config_text())
    names = tab.service.system.manual.port_names()
    combo = tab.reagent_combo
    assert [(combo.itemData(i), combo.itemText(i)) for i in range(combo.count())] == names
    port = names[-1][0]
    combo.setCurrentIndex(combo.count() - 1)
    tab.service.config.reagent_selection.selector_valves.name_mapping = {f"port_{port}": "renamed"}
    tab._refresh_reagents()
    assert combo.currentData() == port and "renamed" in combo.currentText()


def test_flow_draws_the_set_volume_from_the_selected_port(initialized_display_tab, qtbot, monkeypatch):
    tab = initialized_display_tab(_config_text())
    port = tab.service.system.manual.port_names()[-1][0]
    rate = tab.flow_rate_spin.maximum()
    assert _run_flow(tab, qtbot, monkeypatch, 300, rate, port) == [(port, rate, 300, None)]
    assert "finished" in tab.quick_status.text() and tab.flow_button.isEnabled()


def test_flow_splits_a_volume_over_one_syringe(initialized_display_tab, qtbot, monkeypatch):
    tab = initialized_display_tab(_config_text())
    stroke = int(0.95 * tab.service.config.syringe_pump.volume_ul)
    port = tab.reagent_combo.itemData(0)
    draws = _run_flow(tab, qtbot, monkeypatch, 2 * stroke + 10, tab.flow_rate_spin.maximum(), port)
    assert [d[2] for d in draws] == [stroke, stroke, 10]


def test_flow_runs_the_real_operation_and_shows_the_valve_position(initialized_display_tab, qtbot):
    tab = initialized_display_tab(_config_text())
    drawn = []
    pump = tab.service.system.devices.syringe_pump
    pump.draws.subscribe(lambda *draw: drawn.append(draw))
    port = tab.service.system.manual.port_names()[-1][0]
    tab.reagent_combo.setCurrentIndex(tab.reagent_combo.findData(port))
    tab.flow_volume_spin.setValue(200)
    tab.flow_button.click()
    assert tab.quick_op_active() and not tab.flow_button.isEnabled()
    qtbot.waitUntil(lambda: not tab.quick_op_active(), timeout=10000)
    assert drawn == [(tab.service.config.syringe_pump.extract_port, 200)]
    assert tab.service.system.manual.current_port() == port == tab.manual_widget.valveCombo.currentData()


def test_a_failed_flow_says_so_and_frees_the_row(initialized_display_tab, qtbot, monkeypatch):
    tab = initialized_display_tab(_config_text())

    def fail(*_args):
        raise RuntimeError("valve stuck")

    monkeypatch.setattr(tab.service.system.operations, "flow_reagent", fail)
    tab.flow_button.click()
    qtbot.waitUntil(lambda: not tab.quick_op_active(), timeout=5000)
    assert "failed: valve stuck" in tab.quick_status.text() and tab.flow_button.isEnabled()


def test_no_flow_row_on_an_open_chamber(initialized_display_tab):
    tab = initialized_display_tab(_config_text(application="Open Chamber"))
    assert tab.flow_row.isHidden() and tab.flow_note.isHidden()
