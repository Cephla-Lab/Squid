"""The wide Fluidics display tab: instrument on the left (Initialize, manual control, device status,
Log | Temperature | Flow | Reagents), the Protocol editor on the right."""

import time
from typing import Callable, Optional, Tuple

from qtpy.QtCore import QEvent, QSignalBlocker, Qt, QTimer, Signal
from qtpy.QtWidgets import (
    QComboBox,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

import control.theme as theme
import squid.logging
from control.widgets_fluidics.log_view import FluidicsLogView, ReagentsTable
from control.widgets_fluidics.protocol_tab import ProtocolTab
from control.widgets_fluidics.system_panel import DeviceStatusGroup, SystemPanel


class InstrumentColumn(QSplitter):
    """The display tab's left column: the instrument block over the Log / sensor tabs.

    The block gets the height it asks for and scrolls when the window is short; the splitter holds
    the tabs at their minimum, which the plots' canvases set from the height their labels need. A
    hidden page's layouts are not activated, so on a short screen the divider moves up the first
    time a plot tab is opened, then stays. Once the operator drags it the split is theirs (a window
    resize then scales both panes, as any splitter does)."""

    def __init__(self, instrument: QWidget, tabs: QWidget, parent=None):
        super().__init__(Qt.Vertical, parent)
        self._instrument = instrument
        self.instrument_scroll = QScrollArea()
        self.instrument_scroll.setWidgetResizable(True)
        self.instrument_scroll.setFrameShape(QFrame.NoFrame)
        self.instrument_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.instrument_scroll.setWidget(instrument)
        self.addWidget(self.instrument_scroll)
        self.addWidget(tabs)
        self.setChildrenCollapsible(False)
        self._dragged = False
        self.splitterMoved.connect(self._on_dragged)
        for pane in (instrument, tabs):
            pane.installEventFilter(self)
        self._content_changed()

    def eventFilter(self, watched, event) -> bool:
        # Installed on the two panes only. A pane's size hints are fresh once its own LayoutRequest
        # arrives (Qt propagates them up one posted event at a time), so that is when to look, not
        # when a widget is added.
        if event.type() == QEvent.LayoutRequest:
            self._content_changed()
        return super().eventFilter(watched, event)

    def _content_changed(self) -> None:
        """A pane gained or lost widgets (Initialize mounts manual control and the sensor tabs):
        never clip the block sideways, scroll bar included, and share the height again."""
        scroll_bar_width = self.instrument_scroll.verticalScrollBar().sizeHint().width()
        self.instrument_scroll.setMinimumWidth(self._instrument.minimumSizeHint().width() + scroll_bar_width)
        self._balance()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._balance()

    def _on_dragged(self, _pos: int, _index: int) -> None:
        self._dragged = True

    def _balance(self) -> None:
        height = sum(self.sizes())
        if self._dragged or height == 0:  # 0: not laid out yet
            return
        # setSizes clamps: a negative or too-small size becomes that pane's minimum.
        wanted = self._instrument.sizeHint().height()
        self.setSizes([wanted, height - wanted])


class FluidicsDisplayTab(QWidget):
    system_ready = Signal()

    # The library widget's sections that start folded, by title.
    FOLDED_SECTIONS = ("Selector Valve Control", "Syringe Pump Control")

    def __init__(
        self,
        service,
        current_source: Optional[Callable[[], Tuple[Optional[str], dict, dict]]] = None,
        parent=None,
    ):
        super().__init__(parent)
        self._log = squid.logging.get_logger(__name__)
        self.service = service
        self.fluidics_port = None
        self.temperature_tab = None
        self.flow_tab = None
        self.run_line_provider: Callable[[], str] = lambda: "—"

        self.system_panel = SystemPanel(service)
        self.system_panel.initialized.connect(self._on_initialized)

        self.manual_group = QGroupBox("Manual control")
        manual_layout = QVBoxLayout()
        self._manual_placeholder = QLabel("Initialize the fluidics system to enable manual control.")
        theme.set_role(self._manual_placeholder, "note-gray")
        manual_layout.addWidget(self._manual_placeholder)

        # Draw a set volume of one reagent at a set rate. Ports and rates come from the config at Initialize.
        self.reagent_combo = QComboBox()
        self.reagent_combo.setToolTip("The reagent (selector-valve port) to draw from")
        self.flow_volume_spin = QSpinBox()
        self.flow_volume_spin.setRange(1, 100000)
        self.flow_volume_spin.setValue(500)
        self.flow_volume_spin.setSuffix(" µL")
        self.flow_rate_spin = QSpinBox()
        self.flow_rate_spin.setRange(1, 100000)
        self.flow_rate_spin.setValue(2000)
        self.flow_rate_spin.setSuffix(" µL/min")
        self.flow_button = QPushButton("Flow")
        self.flow_button.clicked.connect(self._flow_reagent)
        self.flow_note = QLabel()
        theme.set_role(self.flow_note, "note-gray")
        self.flow_volume_spin.valueChanged.connect(self._update_flow_note)
        self.flow_rate_spin.valueChanged.connect(self._update_flow_note)

        self.flow_row = QWidget()
        flow_layout = QHBoxLayout()
        flow_layout.setContentsMargins(0, 0, 0, 0)
        flow_layout.addWidget(QLabel("Flow reagent:"))
        flow_layout.addWidget(self.reagent_combo, 1)
        flow_layout.addWidget(self.flow_volume_spin)
        flow_layout.addWidget(self.flow_rate_spin)
        flow_layout.addWidget(self.flow_button)
        self.flow_row.setLayout(flow_layout)
        manual_layout.addWidget(self.flow_row)
        manual_layout.addWidget(self.flow_note)

        # One-off priming/cleaning as an inline row (no pop-ups), the old widget's fields:
        # which ports to prime (their tubing filled with the config's per-port amounts), the
        # wash port the final volume is drawn from, that volume, the flow rate, and a repeat.
        self.ports_edit = QLineEdit()
        self.ports_edit.setPlaceholderText("ports to prime, e.g. 1-4, 25")
        self.wash_port_spin = QSpinBox()
        self.wash_port_spin.setRange(1, 100000)
        self.wash_port_spin.setValue(1)
        self.wash_port_spin.setPrefix("wash ")
        self.wash_port_spin.setToolTip("The port the final volume is drawn from, once every listed port is primed")
        self.volume_spin = QSpinBox()
        self.volume_spin.setRange(1, 100000)
        self.volume_spin.setValue(200)
        self.volume_spin.setSuffix(" µL")
        self.volume_spin.setToolTip("The final volume, drawn from the wash port")
        self.flow_spin = QSpinBox()
        self.flow_spin.setRange(1, 100000)
        self.flow_spin.setValue(2000)
        self.flow_spin.setSuffix(" µL/min")
        self.repeat_spin = QSpinBox()
        self.repeat_spin.setRange(1, 99)
        self.repeat_spin.setValue(1)
        self.repeat_spin.setPrefix("×")
        self.prime_button = QPushButton("Prime")
        self.prime_button.clicked.connect(lambda: self._quick_op("priming"))
        self.clean_button = QPushButton("Clean")
        self.clean_button.clicked.connect(lambda: self._quick_op("clean_up"))
        self._quick_widgets = [
            self.reagent_combo,
            self.flow_volume_spin,
            self.flow_rate_spin,
            self.flow_button,
            self.ports_edit,
            self.wash_port_spin,
            self.volume_spin,
            self.flow_spin,
            self.repeat_spin,
            self.prime_button,
            self.clean_button,
        ]
        for widget in self._quick_widgets:
            widget.setEnabled(False)  # need the initialized system

        quick_row = QHBoxLayout()
        quick_row.addWidget(QLabel("Prime / Clean:"))
        quick_row.addWidget(self.ports_edit, 1)
        quick_row.addWidget(self.wash_port_spin)
        quick_row.addWidget(self.volume_spin)
        quick_row.addWidget(self.flow_spin)
        quick_row.addWidget(self.repeat_spin)
        quick_row.addWidget(self.prime_button)
        quick_row.addWidget(self.clean_button)
        manual_layout.addLayout(quick_row)

        # What the rows above are doing, and how the last one ended.
        self.quick_status = QLabel()
        self.quick_progress = QProgressBar()
        self.quick_progress.hide()
        self.stop_quick_button = QPushButton("Stop")
        self.stop_quick_button.clicked.connect(self._stop_quick_op)
        self.stop_quick_button.hide()
        status_row = QHBoxLayout()
        status_row.addWidget(self.quick_status)
        status_row.addWidget(self.quick_progress, 1)
        status_row.addWidget(self.stop_quick_button)
        manual_layout.addLayout(status_row)
        self.manual_group.setLayout(manual_layout)
        self.manual_widget = None
        self._quick_running = False
        self._quick_name = ""
        self._quick_outcome = ""  # written by the job's thread, shown by the poll
        self._quick_started_at = 0.0
        self._quick_expected_s = None

        self.device_status = DeviceStatusGroup()

        self.log_view = FluidicsLogView()
        self.log_view.connect_logging()
        self.reagents_table = ReagentsTable()
        self.tabs = QTabWidget()
        self.tabs.addTab(self.log_view, "Log")
        self.tabs.addTab(self.reagents_table, "Reagents")

        instrument = QWidget()
        instrument_layout = QVBoxLayout()
        instrument_layout.addWidget(self.system_panel)
        instrument_layout.addWidget(self.manual_group)
        instrument_layout.addWidget(self.device_status)
        instrument.setLayout(instrument_layout)
        self.instrument_column = InstrumentColumn(instrument, self.tabs)

        self.protocol_tab = ProtocolTab(service, current_source=current_source)

        splitter = QSplitter(Qt.Horizontal)
        splitter.addWidget(self.instrument_column)
        splitter.addWidget(self.protocol_tab)
        # Content-driven so the instrument column (the temperature plots need real width)
        # is never clipped; the divider is draggable and both panes share resize space.
        splitter.setStretchFactor(0, 2)
        splitter.setStretchFactor(1, 3)
        layout = QVBoxLayout()
        layout.addWidget(splitter)
        self.setLayout(layout)

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._refresh_status)
        self._timer.start(1000)

    def _on_initialized(self) -> None:
        try:
            from control.core.fluidics_protocol.library_port import LibraryFluidicsPort

            self.fluidics_port = LibraryFluidicsPort(self.service.system)
        except Exception:
            self._log.exception("Could not build the fluidics port")
        self.device_status.attach(self.service)

        try:
            from fluidics.qt.manual_control import ManualControlWidget

            manual = ManualControlWidget(self.service.config, self.service.system)
            self._manual_placeholder.hide()
            self._fold_sections(manual)
            self.manual_group.layout().addWidget(manual)
            self.manual_widget = manual
        except ImportError:
            self._manual_placeholder.setText("Manual control needs the updated fluidics library (fluidics.qt).")
        except Exception:
            self._log.exception("Could not build the manual-control widget")

        tc = self.service.system.devices.temperature_controller
        if tc is not None:
            try:
                from fluidics.qt.sensor_plots import TemperatureControlWidget

                self.temperature_tab = TemperatureControlWidget(tc)
                self.tabs.insertTab(self.tabs.indexOf(self.reagents_table), self.temperature_tab, "Temperature")
            except Exception:
                self._log.exception("Could not build the Temperature tab")

        sensors = self.service.system.devices.flow_sensors
        if sensors:
            try:
                from fluidics.devices import draw_protection_available
                from fluidics.qt.sensor_plots import FlowSensorControlWidget

                # a mode nothing acts on was already switched off and reported at bring-up (service.issues)
                self.flow_tab = FlowSensorControlWidget(
                    sensors, draw_protection=draw_protection_available(self.service.config)
                )
                self.tabs.insertTab(self.tabs.indexOf(self.reagents_table), self.flow_tab, "Flow")
            except Exception:
                self._log.exception("Could not build the Flow tab")
        self._setup_flow_row()
        for widget in self._quick_widgets:
            widget.setEnabled(True)
        self.system_ready.emit()

    def _fold_sections(self, manual: QWidget) -> None:
        """Put the library widget's single-device sections behind a header that opens them."""
        from control.widgets import CollapsibleGroupBox

        for group in manual.findChildren(QGroupBox):
            if group.title() in self.FOLDED_SECTIONS:
                section = CollapsibleGroupBox(group.title(), collapsed=True)
                manual.layout().replaceWidget(group, section)
                group.setTitle("")
                section.content.addWidget(group)

    def _setup_flow_row(self) -> None:
        # flow_reagent is the Flow Cell operation; an Open Chamber adds to and drains a chamber instead.
        available = hasattr(self.service.system.operations, "flow_reagent")
        self.flow_row.setVisible(available)
        self.flow_note.setVisible(available)
        if not available:
            return
        self._refresh_reagents()
        rates = self.service.system.manual.flow_rates()
        self.flow_rate_spin.setRange(max(1, round(min(rates))), round(max(rates)))
        self._update_flow_note()

    def _refresh_reagents(self) -> None:
        """Keep the reagent list in step with the config's port names, which can be edited at any time."""
        if self.service.system is None or self.flow_row.isHidden():
            return
        ports = self.service.system.manual.port_names()
        if ports == [
            (self.reagent_combo.itemData(i), self.reagent_combo.itemText(i)) for i in range(len(self.reagent_combo))
        ]:
            return
        selected = self.reagent_combo.currentData()
        self.reagent_combo.clear()
        for port, label in ports:
            self.reagent_combo.addItem(label, port)
        self.reagent_combo.setCurrentIndex(max(0, self.reagent_combo.findData(selected)))

    def _actual_flow_rate(self) -> float:
        """The pump has a fixed set of speeds: the one it will use for the rate asked for."""
        pump = self.service.system.devices.syringe_pump
        return pump.get_flow_rate(pump.flow_rate_to_speed_code(self.flow_rate_spin.value()))

    def _flow_seconds(self) -> float:
        return self.flow_volume_spin.value() / self._actual_flow_rate() * 60

    def _update_flow_note(self, *_args) -> None:
        if self.service.system is None:
            return
        minutes, seconds = divmod(round(self._flow_seconds()), 60)
        self.flow_note.setText(
            f"Nearest pump speed: {self._actual_flow_rate():,.0f} µL/min, about {minutes}:{seconds:02d} (min:s)"
        )

    def shutdown(self) -> None:
        """Exit/restart path: detach logging and close the plot widgets' open CSV
        recordings (an embedded tab gets no closeEvent, so the host must ask; see
        SensorTabWidget.close_recordings)."""
        self.log_view.disconnect_logging()
        for sensor_tab in (self.temperature_tab, self.flow_tab):
            if sensor_tab is not None:
                sensor_tab.close_recordings()

    def set_run_active(self, active: bool) -> None:
        """A running protocol owns the instrument: manual control and TEC setpoints go
        dead (the plots and their recording stay live)."""
        self.manual_group.setEnabled(not active)
        if self.temperature_tab is not None:
            self.temperature_tab.setControlsEnabled(not active)

    def quick_op_active(self) -> bool:
        return self._quick_running

    def _flow_reagent(self) -> None:
        if self.fluidics_port is None or self._quick_running or self.reagent_combo.currentData() is None:
            return
        port = self.reagent_combo.currentData()
        volume = self.flow_volume_spin.value()
        flow_rate = self.flow_rate_spin.value()
        # One draw can take what the library fills the syringe to; it empties to waste between draws.
        stroke = int(0.95 * self.service.config.syringe_pump.volume_ul)
        operations = self.service.system.operations

        def verb():
            for drawn in range(0, volume, stroke):
                operations.flow_reagent(port, flow_rate, min(stroke, volume - drawn), None)

        name = f"Flow {volume} µL from {self.reagent_combo.currentText().rstrip(': ')}"
        self._start_quick_op(name, verb, expected_s=self._flow_seconds())

    def _quick_op(self, op: str) -> None:
        # The old widget's behavior: prime the tubing for use_ports (config per-port amounts),
        # then draw `volume` from the wash port. Driven as a manual verb so use_ports survives
        # (the sequence model dropped it); Clean just repeats.
        if self.fluidics_port is None or self._quick_running:
            return
        from control.models.fluidics_protocol import parse_port_list

        use_ports = parse_port_list(self.ports_edit.text())
        if not use_ports:
            self._log.error("Prime/Clean: name at least one port to prime (e.g. 1-4, 25)")
            return
        verb_name = "prime" if op == "priming" else "clean"
        wash_port = int(self.wash_port_spin.value())
        flow_rate = int(self.flow_spin.value())
        volume = int(self.volume_spin.value())
        repeat = int(self.repeat_spin.value()) if op == "clean_up" else 1
        operations = self.service.system.operations

        def verb():
            for _ in range(repeat):
                operations.priming_or_clean_up(wash_port, flow_rate, volume, use_ports=use_ports)

        self._start_quick_op(f"{verb_name.capitalize()} {len(use_ports)} port(s)", verb)

    def _start_quick_op(self, name: str, verb: Callable[[], None], expected_s: Optional[float] = None) -> None:
        """Run `verb` on the library's job thread; expected_s, when known, drives the progress bar."""
        from fluidics.errors import Cancelled

        def job():
            # Recorded before the session reads free, which is when the poll picks it up.
            try:
                verb()
                self._quick_outcome = "finished"
            except Cancelled:
                self._quick_outcome = "stopped"
                raise
            except Exception as e:
                self._quick_outcome = f"failed: {e}"
                raise

        self._quick_outcome = ""
        try:
            self.service.system.run_manual(job)
        except Exception as e:  # RuntimeError while another job holds the session
            self._log.error(f"{name} could not start: {e}")
            self.quick_status.setText(f"{name} could not start: {e}")
            return
        self._quick_name = name
        self._quick_started_at = time.monotonic()
        self._quick_expected_s = expected_s
        self._set_quick_running(True)
        self._log.info(f"{name}: started")

    def _stop_quick_op(self) -> None:
        if self._quick_running:
            self.service.system.abort()

    def _set_quick_running(self, running: bool) -> None:
        """Flip the inline rows between running (fields locked, progress and Stop shown) and idle."""
        self._quick_running = running
        for widget in self._quick_widgets:
            widget.setEnabled(not running)
        self.stop_quick_button.setVisible(running)
        self.quick_progress.setVisible(running)
        if running:
            self.quick_status.setText(self._quick_name)
            self.quick_progress.setRange(0, 0 if self._quick_expected_s is None else 100)  # 0, 0: no estimate
            self.quick_progress.setValue(0)

    def _poll_quick_op(self) -> None:
        # The manual verb runs on the library's job thread; when the session reads free the
        # inline rows come back with how it ended.
        if not self._quick_running:
            return
        if self.service.system.busy:
            if self._quick_expected_s:
                elapsed = time.monotonic() - self._quick_started_at
                self.quick_progress.setValue(min(99, int(100 * elapsed / self._quick_expected_s)))
            return
        self._set_quick_running(False)
        message = f"{self._quick_name}: {self._quick_outcome}"
        self.quick_status.setText(message)
        (self._log.error if self._quick_outcome.startswith("failed") else self._log.info)(message)
        self._show_current_port()

    def _show_current_port(self) -> None:
        """The library widget reads the valve position only when shown; these rows turn the valves too."""
        if self.manual_widget is None:
            return
        combo = self.manual_widget.valveCombo
        with QSignalBlocker(combo):  # its change signal moves the valves
            combo.setCurrentIndex(combo.findData(self.service.system.manual.current_port()))

    def _refresh_status(self) -> None:
        try:
            self._poll_quick_op()
            self._refresh_reagents()
            self.device_status.refresh(self.run_line_provider())
        except Exception as e:  # Qt swallows timer-slot exceptions: log explicitly
            self._log.error(f"Device status refresh failed: {e}")
