"""The piezo's settle after a move is owed in every trigger mode, net of what the trigger path provides.

Every piezo move in the worker used to sleep MULTIPOINT_PIEZO_DELAY_MS only in software trigger mode, on the
assumption that in hardware trigger mode the strobe delay before the light comes on (a rolling shutter's
readout) covers the settle. Global reset removes that delay and a short-readout camera covers only part of
it, so the wait is now `max(0, MULTIPOINT_PIEZO_DELAY_MS - light-on delay)` in both modes, and the laser-AF
region offset move, which nothing waited for in any mode, gets the same wait.
"""

from unittest.mock import MagicMock

import pytest

import control._def
import control.piezo
from control._def import TriggerMode
from control.core.multi_point_worker import MultiPointWorker

PIEZO_DELAY_MS = 20.0


@pytest.fixture(autouse=True)
def piezo_delay(monkeypatch):
    monkeypatch.setattr(control._def, "MULTIPOINT_PIEZO_DELAY_MS", PIEZO_DELAY_MS)


class _Stub:
    """Bare MultiPointWorker-ish object with just the attributes the piezo move helpers read."""

    def __init__(self, *, trigger_mode: TriggerMode, strobe_time_ms: float):
        self.use_piezo = True
        self.piezo = MagicMock()
        self.piezo.range_um = 300.0
        self.piezo.position = 150.0
        self.z_piezo_um = 150.0
        self.deltaZ = 0.0015  # mm
        self.NZ = 3
        self.z_stacking_config = "FROM CENTER"
        self.stage = MagicMock()
        self.stage.get_pos.return_value.z_mm = 3.2
        self.camera = MagicMock()
        self.camera.get_strobe_time.return_value = strobe_time_ms
        self.microscope = MagicMock()
        self.microscope.addons.nl5 = None  # no confocal scan unit: the controller strobes hardware-triggered exposures
        self.liveController = MagicMock()
        self.liveController.trigger_mode = trigger_mode
        self._log = MagicMock()
        self._sleep = MagicMock()

    _piezo_settle_s = MultiPointWorker._piezo_settle_s
    _scan_unit_triggers_camera = MultiPointWorker._scan_unit_triggers_camera
    move_z_for_stack = MultiPointWorker.move_z_for_stack
    _move_z_to_stack_start = MultiPointWorker._move_z_to_stack_start
    move_z_back_after_stack = MultiPointWorker.move_z_back_after_stack
    _move_down_half_stack = MultiPointWorker._move_down_half_stack
    _move_z_for_offset = MultiPointWorker._move_z_for_offset


def _sleeps(stub) -> list:
    return [c.args[0] for c in stub._sleep.call_args_list]


# --- the rule ---------------------------------------------------------------------------------------


def test_settle_time_is_the_piezo_delay_minus_the_light_on_delay():
    assert control.piezo.settle_time_s(light_on_delay_ms=0.0) == pytest.approx(0.020)
    assert control.piezo.settle_time_s(light_on_delay_ms=10.0) == pytest.approx(0.010)
    assert control.piezo.settle_time_s(light_on_delay_ms=62.0) == 0.0  # a long readout covers it all


def test_software_trigger_waits_the_whole_delay_because_the_light_is_on_before_the_trigger():
    w = _Stub(trigger_mode=TriggerMode.SOFTWARE, strobe_time_ms=62.0)  # the strobe time does not matter here
    assert w._piezo_settle_s() == pytest.approx(0.020)


def test_hardware_trigger_with_a_long_readout_waits_nothing():
    w = _Stub(trigger_mode=TriggerMode.HARDWARE, strobe_time_ms=62.0)
    assert w._piezo_settle_s() == 0.0


def test_hardware_trigger_under_global_reset_waits_almost_the_whole_delay():
    w = _Stub(trigger_mode=TriggerMode.HARDWARE, strobe_time_ms=0.05)  # the camera's trigger latency only
    assert w._piezo_settle_s() == pytest.approx(0.01995)


def test_hardware_trigger_with_a_short_readout_waits_the_remainder():
    w = _Stub(trigger_mode=TriggerMode.HARDWARE, strobe_time_ms=10.0)
    assert w._piezo_settle_s() == pytest.approx(0.010)


def test_a_confocal_scan_unit_that_triggers_the_camera_gets_the_whole_delay(monkeypatch):
    """With an NL5/AION on its DOUT the scan is the light and the unit triggers the camera: the controller's
    strobe is not in the path, so there is nothing to net out, however long the camera's readout."""
    monkeypatch.setattr(control._def, "NL5_USE_DOUT", True)
    w = _Stub(trigger_mode=TriggerMode.HARDWARE, strobe_time_ms=62.0)
    w.microscope.addons.nl5 = MagicMock()
    assert w._piezo_settle_s() == pytest.approx(0.020)


def test_continuous_illumination_gets_the_whole_delay():
    w = _Stub(trigger_mode=TriggerMode.CONTINUOUS, strobe_time_ms=62.0)
    assert w._piezo_settle_s() == pytest.approx(0.020)


def test_a_move_followed_by_a_laser_af_measurement_gets_the_whole_delay():
    """Z FIRST with AF per stack: after the move back to the stack start the next light is the AF laser on the
    focus camera, which comes on at once; the main camera's strobe has nothing to do with it."""
    w = _Stub(trigger_mode=TriggerMode.HARDWARE, strobe_time_ms=62.0)
    assert w._piezo_settle_s(before_laser_af=True) == pytest.approx(0.020)
    w._move_z_to_stack_start(120.0, before_laser_af=True)
    assert _sleeps(w) == [pytest.approx(0.020)]


# --- every piezo move in the stack path waits that settle --------------------------------------------


@pytest.mark.parametrize(
    "move",
    [
        lambda w: w.move_z_for_stack(),
        lambda w: w._move_z_to_stack_start(120.0),
        lambda w: w.move_z_back_after_stack(2),
        lambda w: w._move_down_half_stack(),
        lambda w: w._move_z_for_offset(2.0),
    ],
    ids=["stack step", "back to the stack start", "back after the stack", "From Center half stack", "channel z offset"],
)
def test_every_piezo_move_in_the_stack_path_waits_the_settle(move):
    w = _Stub(trigger_mode=TriggerMode.HARDWARE, strobe_time_ms=10.0)
    move(w)
    w.piezo.move_to.assert_called_once()
    assert _sleeps(w) == [pytest.approx(0.010)]


def test_a_stack_step_in_software_trigger_mode_still_waits_the_whole_delay():
    w = _Stub(trigger_mode=TriggerMode.SOFTWARE, strobe_time_ms=10.0)
    w.move_z_for_stack()
    assert _sleeps(w) == [pytest.approx(0.020)]


# --- the laser-AF region offset move is settled too ----------------------------------------------------


class _AfStub(_Stub):
    _laser_af_anchor = MultiPointWorker._laser_af_anchor
    _save_laser_af_diagnostic = MagicMock()

    def __init__(self, *, offsets: dict, af_drives_piezo: bool = True, af_succeeds: bool = True):
        super().__init__(trigger_mode=TriggerMode.HARDWARE, strobe_time_ms=0.05)  # global reset: nothing else waits
        self.region_laser_af_offsets = offsets
        self.laser_auto_focus_controller = MagicMock()
        self.laser_auto_focus_controller.piezo = MagicMock() if af_drives_piezo else None
        self.laser_auto_focus_controller.move_to_target.return_value = af_succeeds


def test_the_laser_af_region_offset_move_is_settled_once_before_anything_else_happens():
    """The open-loop offset is the last piezo move before a FOV's first exposure; nothing waited for it."""
    w = _AfStub(offsets={"A1": 3.0})
    assert w._laser_af_anchor("A1", 0, restore_on_failure=False) is True
    w.laser_auto_focus_controller.apply_relative_offset_um.assert_called_once_with(3.0)
    assert _sleeps(w) == [pytest.approx(0.01995)]


def test_the_closed_loop_correction_alone_is_settled_too():
    """move_to_target moves the piezo and then verifies with a focus-camera image, which is not a settle."""
    w = _AfStub(offsets={})
    assert w._laser_af_anchor("A1", 0, restore_on_failure=False) is True
    w.laser_auto_focus_controller.apply_relative_offset_um.assert_not_called()
    assert _sleeps(w) == [pytest.approx(0.01995)]


def test_a_failed_verification_reverts_the_piezo_and_that_move_is_settled_before_the_exposure():
    """move_to_target moves, fails its verification, moves back and returns False; per FOV nothing restores
    and the next thing is the exposure."""
    w = _AfStub(offsets={"A1": 3.0}, af_succeeds=False)
    assert w._laser_af_anchor("A1", 0, restore_on_failure=False) is False
    w.laser_auto_focus_controller.apply_relative_offset_um.assert_not_called()
    assert _sleeps(w) == [pytest.approx(0.01995)]


def test_a_laser_af_controller_that_drives_the_stage_leaves_nothing_for_the_piezo_to_settle():
    w = _AfStub(offsets={"A1": 3.0}, af_drives_piezo=False)
    assert w._laser_af_anchor("A1", 0, restore_on_failure=False) is True
    assert _sleeps(w) == []


def test_a_per_stack_re_anchor_with_an_offset_is_settled_once_and_re_reads_the_piezo():
    w = _AfStub(offsets={"A1": 3.0})
    w.piezo.position = 123.0
    assert w._laser_af_anchor("A1", 0, restore_on_failure=True) is True
    assert _sleeps(w) == [pytest.approx(0.01995)]
    assert w.z_piezo_um == 123.0  # laser AF moves the piezo behind the worker's cache


def test_a_failed_af_with_restore_settles_the_piezo_it_put_back(monkeypatch):
    monkeypatch.setattr("squid.stage.utils.z_stabilization_time_s", lambda: 0.123)
    w = _AfStub(offsets={"A1": 3.0}, af_succeeds=False)
    assert w._laser_af_anchor("A1", 0, restore_on_failure=True) is False
    w.piezo.move_to.assert_called_once_with(150.0)  # back to where it was before the AF
    assert _sleeps(w) == [pytest.approx(0.01995), pytest.approx(0.123)]  # the piezo settle, then the stage's
