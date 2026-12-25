"""GUI tab for the Cephla laser engine v2 (Squid's "Laser Engine" tab; the bench app embeds it too).

Top: the engine state as a coloured pill, the engine buttons, the startup state and the last notices. Then one row per
fitted line, and on DF the 560 nm laser box: the operator sets the laser power and the idle-off here (saved in
cache/laser_engine_v2.yaml); Squid's 560 intensity drives the AOM; the shutter is safety only.
Compact, and inside a scroll area: Squid's side panel can be shorter than the tab (it caps the panel at the tab's size
hint, and the column may have no room left), and a short panel must scroll, never squash the rows.
"""

from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

from qtpy.QtCore import QSize, Qt
from qtpy.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

import control.theme as theme
import squid.logging
from control import laser_engine_v2_settings
from control.laser_engine_v2_status import SOURCE_560_LINE, EngineV2Status, LineInfo, LineState, SourceStatus

GREEN, AMBER, RED, GREY = "#1e8449", "#b9770e", "#c0392b", "#707b7c"

_STATE_COLOURS = {
    LineState.READY: GREEN,
    LineState.STARTING: AMBER,
    LineState.WARMING_UP: AMBER,
    LineState.PAUSED: AMBER,
    LineState.NEEDS_KEY: AMBER,
    LineState.OFF: GREY,
    LineState.NOT_ARMED: GREY,
    LineState.SOURCE_OFF: GREY,
    LineState.NOT_CONFIGURED: GREY,
    LineState.BLOCKED: RED,
    LineState.FAULT: RED,
}
_UNITS = {"WLD": "A", "CHASSIS": "A", "VOLT": "V"}  # set-point unit per line kind (VOLT = DF line 3, the AOM input)
SHUTTER_MODE_LABELS = {  # the 560 mechanical shutter's modes, as the tab shows them
    laser_engine_v2_settings.SHUTTER_ON_USE: "On use",
    laser_engine_v2_settings.SHUTTER_ALWAYS_OPEN: "Always open",
}
SHUTTER_MODE_HINTS = {
    laser_engine_v2_settings.SHUTTER_ON_USE: "open while the 560 is used",
    laser_engine_v2_settings.SHUTTER_ALWAYS_OPEN: "open whenever the 560 is ready",
}


def engine_state(status: Optional[EngineV2Status], lost: bool) -> Tuple[str, str]:
    """(pill text, colour) for the engine as a whole."""
    if lost:
        return "Connection lost", RED
    if status is None:
        return "Waiting…", GREY
    if status.any_error():
        return "Fault", RED
    if not status.interlock_ok:
        return "Paused (cover open)", AMBER
    if not status.armed:
        return "Disarmed", GREY
    return "Armed", GREEN


def state_text(state: LineState) -> str:
    return state.name.replace("_", " ")


def source_state(status: Optional[SourceStatus]) -> Tuple[str, str, str]:
    """(state, detail, colour) of the 560 nm laser: OFF / STARTING / READY / NEEDS KEY / FAULT / LINK LOST."""
    if status is None:
        return "—", "no status yet", GREY
    if not status.link_ok:
        return "LINK LOST", status.detail or "not responding", RED
    if status.needs_key:
        return "NEEDS KEY", "turn the 560 key OFF then ON", AMBER
    if status.fault:
        return "FAULT", status.detail, RED
    if status.ready:
        return ("READY", "", GREEN) if status.settled else ("STARTING", "settling to the set power", AMBER)
    if status.off:
        return "OFF", "", GREY
    return "STARTING", status.detail, AMBER


def _coloured(label: QLabel, text: str, colour: str) -> None:
    label.setText(text)
    label.setStyleSheet(f"color: {colour}; font-weight: bold;")


class _NoWheelDoubleSpinBox(QDoubleSpinBox):
    """Never takes the mouse wheel: scrolling the tab must not change the laser power."""

    def wheelEvent(self, event) -> None:
        event.ignore()


class _NoWheelSpinBox(QSpinBox):
    """Never takes the mouse wheel: scrolling the tab must not change (and save) the 560 idle-off."""

    def wheelEvent(self, event) -> None:
        event.ignore()


class _NoWheelComboBox(QComboBox):
    """Never takes the mouse wheel: scrolling the tab must not change (and save) the 560 shutter mode."""

    def wheelEvent(self, event) -> None:
        event.ignore()


def _not_saved_in_simulation(setting: str) -> Callable[[object], bool]:
    """A simulated engine keeps its settings to itself: the fake source's limits are not the machine's."""

    def not_saved(value) -> bool:
        shown = f"{value:g}" if isinstance(value, (int, float)) else value
        squid.logging.get_logger(__name__).info(f"simulation: {setting} {shown} not saved")
        return False

    return not_saved


@dataclass
class _LineRow:
    line: QLabel
    wavelength: QLabel
    state: QLabel
    setpoint: QLabel
    max: QLabel
    reason: QLabel

    def widgets(self) -> List[QLabel]:
        return [self.line, self.wavelength, self.state, self.setpoint, self.max, self.reason]


class LaserEngineV2Widget(QWidget):
    NOTICES_SHOWN = 2  # the latest; NOTICES_KEPT of them in the tooltip
    NOTICES_KEPT = 10
    PANE_ALLOWANCE_PX = 12  # Squid caps the panel at this hint + the tab bar, without the tab pane's frame
    COLUMNS = ("Line", "Wavelength", "State", "Set-point", "Max", "Reason")

    def __init__(
        self,
        engine,
        parent: Optional[QWidget] = None,
        save_power: Optional[Callable[[float], bool]] = None,
        save_idle_off: Optional[Callable[[float], bool]] = None,
        save_shutter_mode: Optional[Callable[[str], bool]] = None,
    ):
        super().__init__(parent)
        self._engine = engine
        simulated = getattr(engine, "simulated", False) is True
        if save_power is None:
            save_power = (
                _not_saved_in_simulation("560 nm laser power (mW)")
                if simulated
                else laser_engine_v2_settings.save_power_560_mw
            )
        if save_idle_off is None:
            save_idle_off = (
                _not_saved_in_simulation("560 nm idle-off (min)")
                if simulated
                else laser_engine_v2_settings.save_idle_off_560_min
            )
        if save_shutter_mode is None:
            save_shutter_mode = (
                _not_saved_in_simulation("560 nm shutter mode")
                if simulated
                else laser_engine_v2_settings.save_shutter_mode_560
            )
        self._save_power = save_power  # these three remember the 560 settings across sessions (the cache)
        self._save_idle_off = save_idle_off
        self._save_shutter_mode = save_shutter_mode
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self._content = QWidget()
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setWidget(self._content)
        outer.addWidget(self.scroll)
        layout = QVBoxLayout(self._content)
        layout.setContentsMargins(6, 4, 6, 4)
        layout.setSpacing(6)

        top = QHBoxLayout()
        self.state_pill = QLabel()
        self._show_engine_state(None, False)
        top.addWidget(self.state_pill)
        top.addStretch(1)
        self.arm_btn = QPushButton("Arm")
        self.disarm_btn = QPushButton("Disarm")
        self.reset_btn = QPushButton("Reset faults")
        self.wake_btn = QPushButton("Wake all")
        self.sleep_btn = QPushButton("Sleep all")
        for btn, fn in (
            (self.arm_btn, engine.arm),
            (self.disarm_btn, engine.disarm),
            (self.reset_btn, engine.fault_reset),
            (self.wake_btn, engine.wake_up_all),
            (self.sleep_btn, engine.sleep_all),
        ):
            btn.clicked.connect(lambda _=False, f=fn: self._run(f))
            top.addWidget(btn)
        layout.addLayout(top)

        self.startup_label = QLabel("")
        self.event_label = QLabel("")
        for label in (self.startup_label, self.event_label):
            theme.set_role(label, "note-engine")
            layout.addWidget(label)
        self._set_line(self.startup_label, self._startup_text(engine.bringup_state))  # the bring-up may be running
        self._set_line(self.event_label, "")
        self.notice_label = QLabel("")  # the last few operator notices: connect-time reset, bring-up, 560 power
        self.notice_label.setWordWrap(True)
        layout.addWidget(self.notice_label)

        despeckler_row = QHBoxLayout()  # [x] Despecklers   On: goes off 15 min after the last use
        self.despeckler_checkbox = QCheckBox("Despecklers")  # not an On / Off button: that reads as state or as action
        self.despeckler_checkbox.setToolTip("An acquisition, tracking or a power calibration always switches them on")
        self.despeckler_checkbox.clicked.connect(lambda on: self.switch_despecklers(on))
        despeckler_row.addWidget(self.despeckler_checkbox)
        self.despeckler_note = QLabel("")
        theme.set_role(self.despeckler_note, "note-engine")
        despeckler_row.addWidget(self.despeckler_note, 1)
        layout.addLayout(despeckler_row)
        self._update_despeckler_switch()

        lines_box = QFrame()  # the header row names it; a group-box title would cost a row
        lines_box.setFrameShape(QFrame.StyledPanel)
        grid = QGridLayout(lines_box)
        grid.setContentsMargins(8, 4, 8, 4)
        grid.setVerticalSpacing(1)
        grid.setHorizontalSpacing(14)
        for col, text in enumerate(self.COLUMNS):
            grid.addWidget(QLabel(f"<b>{text}</b>"), 0, col)
        self.rows: Dict[str, _LineRow] = {}
        for n in range(1, 6):
            row = _LineRow(*(QLabel("—") for _ in self.COLUMNS))
            row.line.setText(f"L{n}")
            row.reason.setWordWrap(True)
            theme.set_role(row.reason, "note-engine")
            self.rows[f"L{n}"] = row
            for col, widget in enumerate(row.widgets()):
                grid.addWidget(widget, n, col)
        grid.setColumnStretch(len(self.COLUMNS) - 1, 1)
        layout.addWidget(lines_box)

        self.source_box: Optional[QGroupBox] = None
        limits = engine.source_limits_mw
        if engine.variant == "DF" and limits is not None:
            layout.addWidget(self._build_source_box(limits))
        layout.addStretch(1)

        self._notices = list(engine.notices[-self.NOTICES_KEPT :])  # e.g. the connect-time reset, before this tab
        self._show_notices()
        engine.status_updated.connect(self._on_status)
        engine.connection_lost.connect(self._on_lost)
        engine.notice_added.connect(self._on_notice)
        latest = engine.get_latest_status()
        if latest is not None:
            self._on_status(latest)
        else:
            self._update_source_box()

    def _build_source_box(self, limits: Tuple[float, float]) -> QGroupBox:
        engine = self._engine
        self.source_box = QGroupBox("560 nm laser")
        self.source_state_label = QLabel("—")
        self.source_detail_label = QLabel("")
        self.source_detail_label.setWordWrap(True)
        self.source_power_label = QLabel("—")  # measured vs set
        self.source_limits_label = QLabel(f"{limits[0]:.0f} – {limits[1]:.0f} mW")
        self.power_spin = _NoWheelDoubleSpinBox()
        self.power_spin.setDecimals(0)
        self.power_spin.setSingleStep(10.0)
        self.power_spin.setSuffix(" mW")
        self.power_spin.setRange(limits[0], limits[1])
        self.power_spin.setKeyboardTracking(False)
        self.power_spin.setFocusPolicy(Qt.StrongFocus)
        self.power_spin.setValue(engine.source_power_setpoint_mw or limits[0])
        self.power_set_btn = QPushButton("Set")
        self.power_set_btn.clicked.connect(lambda _=False: self.set_source_power())
        self.idle_off_spin = _NoWheelSpinBox()
        self.idle_off_spin.setFocusPolicy(Qt.StrongFocus)
        self.idle_off_spin.setKeyboardTracking(False)  # typing "120" applies (and saves) 120 on Enter, not 1, 12, 120
        self.idle_off_spin.setRange(0, 24 * 60)
        self.idle_off_spin.setSuffix(" min")
        self.idle_off_spin.setSpecialValueText("24 h")  # shown at 0: there is no "never off"
        self.idle_off_spin.setValue(round(engine.source_idle_off_s / 60) % (24 * 60))
        self.idle_off_spin.valueChanged.connect(self.set_source_idle_off)
        self.shutter_combo = _NoWheelComboBox()
        self.shutter_combo.setFocusPolicy(Qt.StrongFocus)
        for mode, label in SHUTTER_MODE_LABELS.items():
            self.shutter_combo.addItem(label, mode)
        self.shutter_combo.setCurrentIndex(self.shutter_combo.findData(engine.shutter_mode))
        self.shutter_combo.currentIndexChanged.connect(
            lambda _i: self.set_shutter_mode(self.shutter_combo.currentData())
        )
        self.shutter_btn = QPushButton("Open shutter")  # by hand, in On use while nothing uses the 560
        self.shutter_btn.clicked.connect(lambda _=False: self.toggle_shutter())
        self.shutter_note = QLabel(SHUTTER_MODE_HINTS[engine.shutter_mode])
        self.shutter_note.setWordWrap(True)
        theme.set_role(self.shutter_note, "note-engine")
        theme.set_role(self.source_limits_label, "note-engine")

        rows = QVBoxLayout(self.source_box)
        rows.setContentsMargins(8, 4, 8, 4)
        rows.setSpacing(4)
        state_row = QHBoxLayout()  # READY  <detail>  measured 200 mW · set 200 mW
        state_row.addWidget(self.source_state_label)
        state_row.addWidget(self.source_detail_label, 1)
        state_row.addWidget(self.source_power_label)
        set_row = QHBoxLayout()  # Laser power [200 mW] [Set] 200 – 1000 mW    Idle-off [60 min]
        set_row.addWidget(QLabel("Laser power"))
        set_row.addWidget(self.power_spin)
        set_row.addWidget(self.power_set_btn)
        set_row.addWidget(self.source_limits_label)
        set_row.addSpacing(16)
        set_row.addWidget(QLabel("Idle-off"))
        set_row.addWidget(self.idle_off_spin)
        set_row.addStretch(1)
        self.shutter_row = QWidget()  # Shutter [On use]  open while live, a snap, ... images with the 560
        shutter_layout = QHBoxLayout(self.shutter_row)
        shutter_layout.setContentsMargins(0, 0, 0, 0)
        shutter_layout.addWidget(QLabel("Shutter"))
        shutter_layout.addWidget(self.shutter_combo)
        shutter_layout.addWidget(self.shutter_btn)
        shutter_layout.addWidget(self.shutter_note, 1)
        self.shutter_row.setVisible(engine.mechanical_shutter is not None)
        rows.addLayout(state_row)
        rows.addLayout(set_row)
        rows.addWidget(self.shutter_row)
        return self.source_box

    @staticmethod
    def _startup_text(state: str) -> str:
        """Shown while the bring-up runs or when it did not finish; "done" says nothing the pill and the lines do not."""
        return f"Startup: {state}" if state and state != "done" else ""

    @staticmethod
    def _set_line(label: QLabel, text: str) -> None:
        """An info line shown only when it has something to say (no empty gaps in the tab)."""
        label.setText(text)
        label.setVisible(bool(text))

    def _run(self, fn) -> bool:
        try:
            fn()
        except Exception as e:  # the engine's refusal reason is the useful message
            QMessageBox.warning(self, "Laser engine", str(e))
            return False
        return True

    # ---- despecklers -------------------------------------------------------------------------------------------------
    def switch_despecklers(self, on: bool) -> None:
        self._run(lambda: self._engine.set_despecklers(on))
        self._update_despeckler_switch()  # also after a refusal: the click has already flipped the checkbox

    def _update_despeckler_switch(self) -> None:
        """Locked while an acquisition, tracking or a calibration images: those always run the despecklers."""
        control = self._engine.despeckler_control()
        if control.failed:
            note = "Off: the engine did not switch them on"
        elif control.locked_by:
            note = f"On: in use ({', '.join(control.locked_by)})"
        elif control.on:
            note = f"On: goes off {self._engine.DESPECKLER_IDLE_OFF_S / 60:.0f} min after the last use"
        elif control.off_by_operator:
            note = "Off: until you tick it, or the next acquisition"
        else:
            note = "Off: comes on with the next live view or acquisition"
        self.despeckler_checkbox.setChecked(control.on)
        self.despeckler_checkbox.setEnabled(not control.locked_by and not self._engine.is_connection_lost())
        self.despeckler_note.setText(note)

    # ---- 560 nm laser power, idle-off and shutter mode ---------------------------------------------------------------
    def set_source_power(self) -> None:
        """Set: the power goes to the engine (clamped to the laser's limits), then into the cache."""
        self.power_spin.interpretText()  # a typed value not yet committed (Enter / focus-out; a Mac button takes no focus)
        applied: List[float] = []
        if not self._run(lambda: applied.append(self._engine.set_source_power_mw(self.power_spin.value()))):
            return
        self.power_spin.setValue(applied[0])
        if not self._save_power(applied[0]):
            self._on_notice("560 nm laser power not saved (see the log): this session only")
        self._update_source_box()

    def set_source_idle_off(self, minutes: int) -> None:
        """The idle-off spinbox changed: the time goes to the engine, then into the cache."""
        if not self._run(lambda: self._engine.set_source_idle_off_min(minutes)):
            return
        if not self._save_idle_off(minutes):
            self._on_notice("560 nm idle-off not saved (see the log): this session only")

    def set_shutter_mode(self, mode: str) -> None:
        """The shutter mode changed: the mode goes to the engine, then into the cache."""
        if not self._run(lambda: self._engine.set_shutter_mode(mode)):
            self.shutter_combo.blockSignals(True)  # back to the engine's mode, without setting it again
            self.shutter_combo.setCurrentIndex(self.shutter_combo.findData(self._engine.shutter_mode))
            self.shutter_combo.blockSignals(False)
            return
        self.shutter_note.setText(SHUTTER_MODE_HINTS[mode])
        self._update_shutter_button()
        if not self._save_shutter_mode(mode):
            self._on_notice("560 nm shutter mode not saved (see the log): this session only")

    def toggle_shutter(self) -> None:
        """The shutter button: open the shutter by hand, or close it again."""
        opening = not self._engine.shutter_control().manual_open
        self._run(lambda: self._engine.set_manual_shutter(opening))
        self._update_shutter_button()

    def _update_shutter_button(self) -> None:
        """Open / Close by hand in On use while nothing uses the 560 and it is ready; "Shutter in use" (disabled) while
        something uses it; hidden in Always open, where the mode keeps the shutter open."""
        control = self._engine.shutter_control()
        self.shutter_btn.setVisible(self._engine.shutter_mode != laser_engine_v2_settings.SHUTTER_ALWAYS_OPEN)
        if control.manual_open:
            text, enabled, tip = "Close shutter", True, "Opened by hand: Close it, or a use of the 560 takes it over"
        elif control.users:
            text, enabled, tip = "Shutter in use", False, f"The shutter follows the use of the 560: {control.reason}"
        else:
            text, enabled = "Open shutter", control.can_open
            tip = (
                "Open the shutter by hand (the idle-off still applies)" if enabled else f"Cannot open: {control.reason}"
            )
        self.shutter_btn.setText(text)
        self.shutter_btn.setEnabled(enabled)
        self.shutter_btn.setToolTip(tip)

    def _update_source_box(self) -> None:
        if self.source_box is None:
            return
        self._update_shutter_button()
        status = self._engine.source_status
        setpoint = self._engine.source_power_setpoint_mw
        if setpoint is None:  # the engine has closed its source
            _coloured(self.source_state_label, "CLOSED", GREY)
            self.source_detail_label.setText("")
            self.source_power_label.setText("—")
            return
        state, detail, colour = source_state(status)
        _coloured(self.source_state_label, state, colour)
        self.source_detail_label.setText(detail)
        measured = f"{status.power_mw:.0f} mW" if status is not None and status.ready else "—"
        self.source_power_label.setText(f"measured {measured} · set {setpoint:.0f} mW")

    # ---- status ------------------------------------------------------------------------------------------------------
    def _on_notice(self, text: str) -> None:
        self._notices = (self._notices + [text])[-self.NOTICES_KEPT :]
        self._show_notices()

    def _show_notices(self) -> None:
        self.notice_label.setText("\n".join(self._notices[-self.NOTICES_SHOWN :]))
        self.notice_label.setToolTip("\n".join(self._notices))

    def sizeHint(self) -> QSize:
        """What the content needs at the tab's width (wrapped notices and reasons add lines; a QScrollArea would cap its own
        hint at 24 text lines) + the allowance for Squid's tab pane. Squid asks on every tab switch, the tab shown."""
        hint = self._content.sizeHint()
        width = self.width() if self.isVisible() else hint.width()
        height = max(hint.height(), self._content.heightForWidth(width))
        return QSize(hint.width(), height + self.PANE_ALLOWANCE_PX)

    def _show_engine_state(self, status: Optional[EngineV2Status], lost: bool) -> None:
        text, colour = engine_state(status, lost)
        self.state_pill.setText(text)
        self.state_pill.setStyleSheet(
            f"background-color: {colour}; color: white; font-weight: bold; border-radius: 9px; padding: 2px 12px;"
        )

    def _wavelength_text(self, info: LineInfo) -> str:
        wavelengths = self._engine.wavelengths_for_line(info.line)
        text = " / ".join(str(w) for w in wavelengths) + " nm" if wavelengths else "—"
        if self._engine.variant == "DF" and info.line == SOURCE_560_LINE:
            text += " (AOM)"
        return text

    def _setpoint_texts(self, info: LineInfo) -> Tuple[str, str]:
        unit = _UNITS.get(info.kind, "")
        digits = 2 if unit == "V" else 3
        setpoint = f"{info.target:.{digits}f} {unit}".strip()
        if self._engine.variant == "DF" and info.line == SOURCE_560_LINE:
            setpoint += f" ({self._engine.aom_percent_for_volts(info.target):.0f} %)"
        return setpoint, f"{info.max:.{digits}f} {unit}".strip()

    def _on_status(self, status: EngineV2Status) -> None:
        self._show_engine_state(status, self._engine.is_connection_lost())
        self._set_line(self.startup_label, self._startup_text(self._engine.bringup_state))
        self._set_line(self.event_label, f"Last engine event: {status.last_event}" if status.last_event else "")
        for key, row in self.rows.items():
            info = status.channels.get(key)
            visible = info is not None and info.state != LineState.UNUSED  # UNUSED: nothing on this line
            for widget in row.widgets():
                widget.setVisible(visible)
            if not visible:
                continue
            row.wavelength.setText(self._wavelength_text(info))
            _coloured(row.state, state_text(info.state), _STATE_COLOURS.get(info.state, GREY))
            setpoint, maximum = self._setpoint_texts(info)
            row.setpoint.setText(setpoint)
            row.max.setText(maximum)
            row.reason.setText(info.reason)
        self._update_despeckler_switch()
        self._update_source_box()

    def _on_lost(self, message: str) -> None:
        self._show_engine_state(None, True)
        self._update_despeckler_switch()
        self.state_pill.setToolTip(message)
        self._on_notice(f"Connection lost: {message}")
