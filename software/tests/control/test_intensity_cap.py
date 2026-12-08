"""Tests for per-channel max_output intensity capping.

The cap comes from the illumination channel's max_output (fraction of full
scale) and limits intensity to max_output*100 percent: in the GUI controls
and when illumination is actually applied.
"""

import threading
import time
from unittest.mock import MagicMock

import pytest

import tests.control.gui_test_stubs  # noqa: F401 - ensures GUI modules import cleanly
import control._def
import control.microscope
import control.widgets
from control._def import LED_MATRIX_R_FACTOR
from control.core.config import ConfigRepository
from control.core.live_controller import LiveController
from control.models.acquisition_config import AcquisitionChannel, CameraSettings, IlluminationSettings
from squid.intensity_calibration import write_calibration
from tests.squid.calibration_fixtures import make_calibration

ILLUMINATION_YAML = """\
version: 1
controller_port_mapping:
  D1: 11
  D2: 12
  USB1: 0
channels:
  - name: BF LED matrix full
    type: transillumination
    controller_port: USB1
    wavelength_nm: null
    max_output: 0.2
  - name: Fluorescence 405 nm Ex
    type: epi_illumination
    controller_port: D1
    wavelength_nm: 405
  - name: Fluorescence 488 nm Ex
    type: epi_illumination
    controller_port: D2
    wavelength_nm: 488
    max_output: 0.5
"""


def _acquisition_channel(illumination_channel, intensity=100.0):
    return AcquisitionChannel(
        name=illumination_channel,
        display_color="#FFFFFF",
        camera=1,
        illumination_settings=IlluminationSettings(
            illumination_channel=illumination_channel,
            intensity=intensity,
        ),
        camera_settings=CameraSettings(exposure_time_ms=10.0, gain_mode=0.0),
    )


@pytest.fixture
def scope(tmp_path):
    (tmp_path / "machine_configs").mkdir()
    (tmp_path / "machine_configs" / "illumination_channel_config.yaml").write_text(ILLUMINATION_YAML)
    microscope = control.microscope.Microscope.build_from_global_config(True)
    microscope.config_repo = ConfigRepository(base_path=tmp_path)
    yield microscope
    microscope.close()


@pytest.fixture
def live(scope):
    return LiveController(microscope=scope, camera=scope.camera)


@pytest.mark.parametrize(
    "channel, expected_cap",
    [
        ("BF LED matrix full", 20.0),
        ("Fluorescence 405 nm Ex", 100.0),
        ("No Such Channel", 100.0),
    ],
)
def test_intensity_cap_percent(live, channel, expected_cap):
    """Cap comes from max_output; missing field or unknown channel falls back to 100%."""
    assert live.get_intensity_cap_percent(_acquisition_channel(channel)) == pytest.approx(expected_cap)


def test_update_illumination_clamps_led_matrix_intensity_to_cap(scope, live):
    live.currentConfiguration = _acquisition_channel("BF LED matrix full", intensity=100.0)
    scope.low_level_drivers.microcontroller.set_illumination_led_matrix = MagicMock()

    live.update_illumination()

    call = scope.low_level_drivers.microcontroller.set_illumination_led_matrix.call_args
    assert call.kwargs["r"] == pytest.approx((20.0 / 100) * LED_MATRIX_R_FACTOR)


@pytest.mark.parametrize("intensity, expected", [(80.0, 50.0), (30.0, 30.0)])
def test_update_illumination_clamps_laser_intensity_to_cap(scope, live, intensity, expected):
    live.currentConfiguration = _acquisition_channel("Fluorescence 488 nm Ex", intensity=intensity)
    scope.illumination_controller.set_intensity = MagicMock()

    live.update_illumination()

    scope.illumination_controller.set_intensity.assert_called_once_with(488, expected)


def _channel_switch_stub(cap_percent, qtbot):
    """LiveControlWidget-shaped stub with real intensity controls."""
    stub = MagicMock()
    stub.is_switching_mode = False
    stub.liveController.get_intensity_cap_percent.return_value = cap_percent
    stub.liveController.is_confocal_mode.return_value = False
    stub.liveController.get_intensity_description.return_value = {"intensity_unit": "dac_percent"}

    slider = control.widgets.CappedSlider(control.widgets.Qt.Horizontal)
    slider.setRange(0, 100)
    qtbot.addWidget(slider)
    stub.slider_illuminationIntensity = slider

    spin = control.widgets.GappedSpinBox()
    spin.setRange(0, 100)
    qtbot.addWidget(spin)
    stub.entry_illuminationIntensity = spin

    config = MagicMock()
    config.exposure_time = 10.0
    config.analog_gain = 0.0
    config.illumination_intensity = 100.0
    config.z_offset_um = 0.0
    config.name = "ch"
    return stub, config


def test_live_control_widget_caps_intensity_controls_on_channel_switch(qtbot):
    stub, config = _channel_switch_stub(cap_percent=20.0, qtbot=qtbot)
    control.widgets.LiveControlWidget.update_ui_for_mode(stub, config)

    assert stub.entry_illuminationIntensity.maximum() == pytest.approx(20.0)
    assert stub.entry_illuminationIntensity.value() == pytest.approx(20.0)
    stub.slider_illuminationIntensity.setValue(50)
    assert stub.slider_illuminationIntensity.value() == 20


def test_capped_slider_clamps_values_above_cap(qtbot):
    slider = control.widgets.CappedSlider(control.widgets.Qt.Horizontal)
    qtbot.addWidget(slider)
    slider.setRange(0, 100)
    slider.set_cap(20)

    slider.setValue(50)
    assert slider.value() == 20

    slider.setValue(15)
    assert slider.value() == 15


def test_capped_slider_raising_cap_restores_full_range(qtbot):
    slider = control.widgets.CappedSlider(control.widgets.Qt.Horizontal)
    qtbot.addWidget(slider)
    slider.setRange(0, 100)
    slider.set_cap(20)
    slider.setValue(50)
    assert slider.value() == 20

    slider.set_cap(100)
    slider.setValue(50)
    assert slider.value() == 50


def _write_488_calibration(scope, tmp_path):
    calibrations = tmp_path / "machine_configs" / "intensity_calibrations"
    calibrations.mkdir(parents=True, exist_ok=True)
    factor = scope.low_level_drivers.microcontroller.illumination_intensity_factor
    calibration = make_calibration(
        wavelength_nm=488, port="D2", channel="Fluorescence 488 nm Ex", max_output=0.5, factor=factor
    )
    write_calibration(calibration, calibrations / "488.csv")


def test_calibrated_channel_is_not_capped_before_the_lut(scope, live, tmp_path):
    _write_488_calibration(scope, tmp_path)
    assert live.get_intensity_cap_percent(_acquisition_channel("Fluorescence 488 nm Ex")) == pytest.approx(100.0)
    live.currentConfiguration = _acquisition_channel("Fluorescence 488 nm Ex", intensity=80.0)
    scope.illumination_controller.set_intensity = MagicMock()
    live.update_illumination()
    scope.illumination_controller.set_intensity.assert_called_once_with(488, 80.0)


def test_intensity_description_names_the_unit(scope, live, tmp_path):
    assert live.get_intensity_description(_acquisition_channel("BF LED matrix full")) == {
        "intensity_unit": "dac_percent"
    }
    assert (
        live.get_intensity_description(_acquisition_channel("Fluorescence 405 nm Ex"))["intensity_unit"]
        == "dac_percent"
    )
    _write_488_calibration(scope, tmp_path)
    assert (
        live.get_intensity_description(_acquisition_channel("Fluorescence 488 nm Ex"))["intensity_unit"]
        == "power_percent"
    )


def test_live_control_widget_says_what_the_percent_means_in_its_tooltip(qtbot):
    # the box keeps a plain "%" (Hongquan, 2026-10-09: no power/DAC label on it); the tooltip says which it is
    stub, config = _channel_switch_stub(cap_percent=100.0, qtbot=qtbot)
    stub.entry_illuminationIntensity.setSuffix("%")
    control.widgets.LiveControlWidget.update_ui_for_mode(stub, config)
    assert stub.entry_illuminationIntensity.suffix() == "%"
    assert "not linear in optical power" in stub.entry_illuminationIntensity.toolTip()

    stub.liveController.get_intensity_description.return_value = make_calibration().describe()
    control.widgets.LiveControlWidget.update_ui_for_mode(stub, config)
    assert stub.entry_illuminationIntensity.suffix() == "%"
    assert "Linear in power" in stub.entry_illuminationIntensity.toolTip()


def _gapped(qtbot, lowest):
    spin = control.widgets.GappedSpinBox()
    spin.setRange(0, 100)
    spin.setSingleStep(1)
    qtbot.addWidget(spin)
    spin.set_lowest(lowest)
    return spin


def test_the_intensity_box_has_no_values_between_off_and_the_lowest_power(qtbot):
    # the bench 488 nm LED gives nothing, then 6.7 % of its maximum: there is no 1-6 %
    spin = _gapped(qtbot, 6.7)
    spin.setValue(0.0)
    spin.stepBy(1)
    assert spin.value() == pytest.approx(6.7)  # up from off: the lowest power
    spin.stepBy(1)
    assert spin.value() == pytest.approx(7.7)
    spin.stepBy(-1)
    spin.stepBy(-1)
    assert spin.value() == 0.0  # down from the lowest power: off
    spin.setValue(3.0)
    assert spin.value() == pytest.approx(6.7)  # a slider or a saved 3 % shows what it gives
    assert spin.valueFromText("2") == pytest.approx(6.7)  # typed
    spin.setValue(50.0)
    assert spin.value() == pytest.approx(50.0)


def test_without_a_lowest_power_the_intensity_box_is_continuous(qtbot):
    spin = _gapped(qtbot, 0.0)
    spin.setValue(3.0)
    assert spin.value() == pytest.approx(3.0)
    spin.stepBy(-1)
    assert spin.value() == pytest.approx(2.0)


def test_live_control_widget_takes_the_lowest_power_from_the_calibration(qtbot):
    stub, config = _channel_switch_stub(cap_percent=100.0, qtbot=qtbot)
    config.illumination_intensity = 3.0  # a setting saved before the calibration
    stub.liveController.get_intensity_description.return_value = {
        **make_calibration().describe(),
        "lowest_percent": 6.7,
    }
    control.widgets.LiveControlWidget.update_ui_for_mode(stub, config)
    assert stub.entry_illuminationIntensity.value() == pytest.approx(6.7)
    assert "Lowest non-zero: 6.7 %" in stub.entry_illuminationIntensity.toolTip()

    stub.liveController.get_intensity_description.return_value = {"intensity_unit": "dac_percent"}
    control.widgets.LiveControlWidget.update_ui_for_mode(stub, config)
    assert stub.entry_illuminationIntensity.value() == pytest.approx(3.0)  # another channel: no gap


# ---- the widefield limit (spinning disk microscopes) ---------------------------------------------------------------


@pytest.fixture
def disk_live(live, monkeypatch):
    """A live controller on a spinning disk microscope with a 10 % widefield limit; sent = the laser intensities set."""
    monkeypatch.setattr(control._def, "ENABLE_SPINNING_DISK_CONFOCAL", True)
    monkeypatch.setattr(control._def, "WIDEFIELD_MAX_INTENSITY_PERCENT", 10.0)
    live.sent = []
    monkeypatch.setattr(
        live.microscope.illumination_controller, "set_intensity", lambda w, percent: live.sent.append((w, percent))
    )
    return live


def test_lasers_are_limited_in_widefield_only(disk_live):
    laser = _acquisition_channel("Fluorescence 405 nm Ex")
    assert disk_live.get_intensity_cap_percent(laser) == 10.0
    disk_live.toggle_confocal_widefield(True)
    assert disk_live.get_intensity_cap_percent(laser) == 100.0


def test_the_led_matrix_is_not_limited_in_widefield(disk_live):
    assert disk_live.get_intensity_cap_percent(_acquisition_channel("BF LED matrix full")) == pytest.approx(20.0)


def test_no_limit_without_a_spinning_disk(disk_live, monkeypatch):
    monkeypatch.setattr(control._def, "ENABLE_SPINNING_DISK_CONFOCAL", False)
    assert disk_live.get_intensity_cap_percent(_acquisition_channel("Fluorescence 405 nm Ex")) == 100.0


def test_widefield_sends_the_limit_and_keeps_the_channels_own_setting(disk_live):
    channel = _acquisition_channel("Fluorescence 405 nm Ex", intensity=60.0)
    disk_live.currentConfiguration = channel
    disk_live.update_illumination()
    assert disk_live.sent[-1] == (405, 10.0) and channel.illumination_intensity == 60.0
    channel.illumination_intensity = 4.0
    disk_live.update_illumination()
    assert disk_live.sent[-1] == (405, 4.0)  # a limit, not a scale


def test_leaving_confocal_lowers_the_laser_before_the_disk_moves(disk_live, monkeypatch):
    microscope = disk_live.microscope
    monkeypatch.setattr(microscope, "live_controller", disk_live)
    disk = MagicMock()
    disk.set_disk_position.side_effect = lambda position: disk_live.sent.append(("disk", position))
    monkeypatch.setattr(microscope.addons, "dragonfly", None)
    monkeypatch.setattr(microscope.addons, "xlight", disk)
    disk_live.toggle_confocal_widefield(True)
    disk_live.currentConfiguration = _acquisition_channel("Fluorescence 405 nm Ex", intensity=60.0)
    microscope.set_confocal_mode(False)
    assert disk_live.sent == [(405, 10.0), ("disk", 0)]


def test_a_failed_disk_move_keeps_the_limit(disk_live):
    laser = _acquisition_channel("Fluorescence 405 nm Ex")
    disk_live.toggle_confocal_widefield(True)
    disk_live.prepare_for_widefield()
    assert disk_live.get_intensity_cap_percent(laser) == 10.0
    disk_live.toggle_confocal_widefield(True)  # the disk is known to be in again
    assert disk_live.get_intensity_cap_percent(laser) == 100.0


def test_a_laser_that_cannot_be_lowered_is_turned_off(disk_live, monkeypatch):
    disk_live.toggle_confocal_widefield(True)
    disk_live.currentConfiguration = _acquisition_channel("Fluorescence 405 nm Ex", intensity=60.0)
    monkeypatch.setattr(disk_live.microscope.illumination_controller, "set_intensity", MagicMock(side_effect=OSError))
    off = MagicMock()
    monkeypatch.setattr(disk_live, "turn_off_illumination", off)
    disk_live.prepare_for_widefield()
    off.assert_called_once_with()


def test_the_x_light_button_announces_widefield_before_it_moves_the_disk(qtbot, monkeypatch):
    order = []
    stub = MagicMock(disk_position_state=1)
    stub.prepare_for_widefield.side_effect = lambda: order.append("limit") or True
    monkeypatch.setattr(
        control.widgets.utils, "threaded_operation_helper", lambda *a, **kw: order.append(kw["position"])
    )
    control.widgets.SpinningDiskConfocalWidget.toggle_disk_position(stub)
    stub.disk_position_state = 0
    control.widgets.SpinningDiskConfocalWidget.toggle_disk_position(stub)
    assert order == ["limit", 0, 1]


def test_the_x_light_disk_stays_in_when_the_laser_cannot_be_lowered(monkeypatch):
    stub = MagicMock(disk_position_state=1)
    stub.prepare_for_widefield.return_value = False
    move = MagicMock()
    monkeypatch.setattr(control.widgets.utils, "threaded_operation_helper", move)
    control.widgets.SpinningDiskConfocalWidget.toggle_disk_position(stub)
    move.assert_not_called()
    stub.enable_all_buttons.assert_called_with(True)


def test_the_dragonfly_disk_stays_in_when_the_laser_cannot_be_lowered():
    stub = MagicMock(confocal_mode=True)
    stub.prepare_for_widefield.return_value = False
    control.widgets.DragonflyConfocalWidget.toggle_confocal_mode(stub)
    stub.dragonfly.set_modality.assert_not_called()
    stub.signal_toggle_confocal_widefield.emit.assert_not_called()
    assert stub.confocal_mode is True


def test_the_disk_cannot_be_switched_during_an_acquisition(qtbot):
    from control.serial_peripherals import XLight_Simulation

    widget = control.widgets.SpinningDiskConfocalWidget(XLight_Simulation())
    qtbot.addWidget(widget)
    widget.set_acquisition_running(True)
    widget.enable_all_buttons(True)  # another control's move ended during the run
    assert not widget.btn_toggle_widefield.isEnabled() and widget.btn_toggle_motor.isEnabled()
    widget.set_acquisition_running(False)
    assert widget.btn_toggle_widefield.isEnabled()


def test_an_intensity_chosen_in_confocal_mode_is_not_sent_after_the_laser_was_lowered(disk_live, monkeypatch):
    """The acquisition worker is between choosing 60 % and sending it when the disk is switched."""
    disk_live.toggle_confocal_widefield(True)
    disk_live.currentConfiguration = _acquisition_channel("Fluorescence 405 nm Ex", intensity=60.0)
    chosen, real_cap = threading.Event(), disk_live.get_intensity_cap_percent

    def cap(config):
        value = real_cap(config)
        if threading.current_thread() is worker:
            chosen.set()
            time.sleep(0.3)
        return value

    monkeypatch.setattr(disk_live, "get_intensity_cap_percent", cap)
    worker = threading.Thread(target=disk_live.update_illumination)
    worker.start()
    assert chosen.wait(5)
    assert disk_live.prepare_for_widefield()
    worker.join(5)
    assert disk_live.sent == [(405, 60.0), (405, 10.0)]


def test_the_limit_stays_after_a_failed_disk_move_when_the_next_try_cannot_lower_the_laser(disk_live, monkeypatch):
    disk_live.toggle_confocal_widefield(True)
    disk_live.currentConfiguration = _acquisition_channel("Fluorescence 405 nm Ex", intensity=60.0)
    assert disk_live.prepare_for_widefield()  # the disk move then fails: the disk may be out
    with monkeypatch.context() as m:
        m.setattr(
            disk_live.microscope.illumination_controller, "set_intensity", MagicMock(side_effect=RuntimeError("serial"))
        )
        assert not disk_live.prepare_for_widefield()
    disk_live.update_illumination()
    assert disk_live.sent == [(405, 10.0), (405, 10.0)]


def test_a_channel_change_waits_for_an_intensity_being_sent(disk_live, monkeypatch):
    """Another client selects 488 nm while the 405 nm intensity is being sent: 405 nm must not get 488's intensity."""
    disk_live.toggle_confocal_widefield(True)
    disk_live.currentConfiguration = _acquisition_channel("Fluorescence 405 nm Ex", intensity=4.0)
    chosen, real_wavelength = threading.Event(), disk_live._get_illumination_wavelength

    def wavelength():
        value = real_wavelength()
        if threading.current_thread() is worker and not chosen.is_set():
            chosen.set()
            time.sleep(0.3)
        return value

    monkeypatch.setattr(disk_live, "_get_illumination_wavelength", wavelength)
    worker = threading.Thread(target=disk_live.update_illumination)
    worker.start()
    assert chosen.wait(5)
    disk_live.set_microscope_mode(_acquisition_channel("Fluorescence 488 nm Ex", intensity=60.0))
    worker.join(5)
    assert disk_live.sent[0] == (405, 4.0) and (405, 60.0) not in disk_live.sent


def test_a_limit_below_the_lowest_power_keeps_the_laser_off_in_widefield(disk_live, monkeypatch):
    # a calibrated source that jumps on at 12 %: asked for 10 % it would give 12 %
    monkeypatch.setattr(
        disk_live.microscope.illumination_controller, "describe_intensity", lambda w: {"lowest_percent": 12.0}
    )
    disk_live.currentConfiguration = _acquisition_channel("Fluorescence 405 nm Ex", intensity=60.0)
    disk_live.update_illumination()
    disk_live.toggle_confocal_widefield(True)
    disk_live.update_illumination()
    assert disk_live.sent == [(405, 0.0), (405, 60.0)]


def test_a_script_going_back_to_confocal_gets_the_channels_own_intensity(disk_live, monkeypatch):
    microscope = disk_live.microscope
    monkeypatch.setattr(microscope, "live_controller", disk_live)
    monkeypatch.setattr(microscope.addons, "dragonfly", None)
    monkeypatch.setattr(microscope.addons, "xlight", MagicMock())
    disk_live.currentConfiguration = _acquisition_channel("Fluorescence 405 nm Ex", intensity=60.0)
    microscope.set_confocal_mode(False)
    microscope.set_confocal_mode(True)
    assert disk_live.sent[-1] == (405, 60.0) and disk_live.sent[0] == (405, 10.0)


@pytest.mark.parametrize("value", [0, -1, 101, "10 %", None, True])
def test_a_widefield_limit_that_cannot_be_read_is_an_error(value):
    with pytest.raises(ValueError, match="widefield_max_intensity_percent"):
        control._def._validate_widefield_limit(value)
