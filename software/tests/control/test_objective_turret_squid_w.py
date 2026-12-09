"""The objective turret on the Squid controller's W axis (OBJECTIVE_TURRET_DRIVER = squid_w), no hardware."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

import control._def
import control.microcontroller
import control.objective_turret_squid_w as tw
from control._def import AXIS, OBJECTIVE_RETRACTED_POS_MM
from control.objective_turret_squid_w import ObjectiveTurretSquidW

POSITIONS = {"4x": 1, "10x": 2, "20x": 3, "40x": 4}


class FakeStage:
    def __init__(self, z_mm: float = 3.5):
        self._z_mm = z_mm
        self.z_moves: list[float] = []

    def move_z_to(self, abs_mm: float, blocking: bool = True):
        self.z_moves.append(abs_mm)
        self._z_mm = abs_mm

    def get_pos(self):
        return MagicMock(z_mm=self._z_mm)


@pytest.fixture(autouse=True)
def _w_settings(monkeypatch):
    monkeypatch.setattr(control._def, "FULLSTEPS_PER_REV_W", 200)
    monkeypatch.setattr(control._def, "MICROSTEPPING_DEFAULT_W", 16)
    monkeypatch.setattr(control._def, "HOMING_ENABLED_Z", True)
    monkeypatch.setattr(tw.time, "sleep", lambda s: None)


def _mcu(firmware=(1, 9)):
    mcu = MagicMock()
    mcu.firmware_version = firmware
    return mcu


def _turret(mcu=None, **kwargs):
    kwargs.setdefault("positions", POSITIONS)
    kwargs.setdefault("offset_usteps", 0)
    kwargs.setdefault("backlash_deg", 0.0)
    kwargs.setdefault("direction_inverted", False)
    return ObjectiveTurretSquidW(mcu or _mcu(), **kwargs)


def _w_targets(mcu):
    return [c.args[0] for c in mcu.move_w_to_usteps.call_args_list]


def test_usteps_per_slot_matches_the_nimotion_turret_at_16_microsteps():
    # 200 full steps x 16 x 132/48 / 4 slots: the NiMotion controller's PULSES_PER_SLOT.
    assert tw.usteps_per_slot() == 2200


def test_usteps_per_slot_scales_with_w_microstepping(monkeypatch):
    monkeypatch.setattr(control._def, "MICROSTEPPING_DEFAULT_W", 64)
    assert tw.usteps_per_slot() == 8800


def test_usteps_per_slot_refuses_a_microstepping_that_leaves_a_fraction(monkeypatch):
    monkeypatch.setattr(control._def, "MICROSTEPPING_DEFAULT_W", 1)  # 137.5 usteps per slot
    with pytest.raises(ValueError, match="whole"):
        tw.usteps_per_slot()


def test_construction_puts_w_in_rotary_mode_and_sends_its_driver_settings():
    mcu = _mcu()
    _turret(mcu)
    mcu.init_filter_wheel.assert_called_once_with(AXIS.W)
    mcu.configure_squidfilter.assert_called_once_with(AXIS.W)


def test_construction_refuses_old_firmware():
    with pytest.raises(RuntimeError, match="firmware"):
        _turret(_mcu(firmware=(1, 3)))


@pytest.mark.parametrize("offset", [2201, -2201, 1.5, True])
def test_construction_refuses_a_bad_offset(offset):
    with pytest.raises(ValueError):
        _turret(offset_usteps=offset)


def test_move_before_home_is_refused_and_sends_nothing():
    mcu = _mcu()
    t = _turret(mcu)
    with pytest.raises(RuntimeError, match="not homed"):
        t.move_to_objective("10x")
    mcu.move_w_to_usteps.assert_not_called()


def test_home_uses_firmware_w_homing_and_clears_the_objective():
    mcu = _mcu()
    t = _turret(mcu)
    t.home()
    mcu.home_w.assert_called_once()
    assert t.is_homed and t.current_objective is None


@pytest.mark.parametrize("name, target", [("4x", 0), ("10x", 2200), ("20x", 4400), ("40x", 6600)])
def test_slots_are_absolute_w_targets_from_the_home_reference(name, target):
    mcu = _mcu()
    t = _turret(mcu)
    t.home()
    t.move_to_objective(name)
    assert _w_targets(mcu) == [target]
    assert t.current_objective == name


def test_offset_and_inverted_direction():
    mcu = _mcu()
    t = _turret(mcu, offset_usteps=-30, direction_inverted=True)
    t.home()
    t.move_to_objective("20x")
    assert _w_targets(mcu) == [-(2 * 2200 - 30)]


def test_backlash_approaches_every_slot_from_below():
    mcu = _mcu()
    t = _turret(mcu, backlash_deg=0.5)  # 0.5 deg = 0.5/360 * 8800 usteps per turn = 12.2 -> 12
    t.home()
    t.move_to_objective("10x")
    assert _w_targets(mcu) == [2200 - 12, 2200]


def test_alias_of_the_current_slot_does_not_move():
    mcu = _mcu()
    t = _turret(mcu, positions={"10x": 2, "10x air": 2, "4x": 1})
    t.home()
    t.move_to_objective("10x")
    t.move_to_objective("10x air")
    assert _w_targets(mcu) == [2200]
    assert t.current_objective == "10x air"


def test_z_is_retracted_for_the_rotation_and_restored_after():
    stage = FakeStage(z_mm=3.5)
    t = _turret(stage=stage)
    t.home()  # retracts Z and leaves it there
    assert stage.z_moves == [OBJECTIVE_RETRACTED_POS_MM]
    stage.move_z_to(3.5)
    stage.z_moves.clear()
    t.move_to_objective("10x")
    assert stage.z_moves == [OBJECTIVE_RETRACTED_POS_MM, 3.5]


def test_a_failed_rotation_leaves_z_retracted_and_the_turret_unhomed():
    stage = FakeStage(z_mm=3.5)
    mcu = _mcu()
    t = _turret(mcu, stage=stage)
    t.home()
    stage.move_z_to(3.5)
    stage.z_moves.clear()
    mcu.wait_till_operation_is_completed.side_effect = TimeoutError("stalled")
    with pytest.raises(TimeoutError):
        t.move_to_objective("10x")
    assert stage.z_moves == [OBJECTIVE_RETRACTED_POS_MM]  # not brought back under an unknown slot
    assert t.current_objective is None and not t.is_homed


def test_reset_rehomes_rotates_back_then_restores_z():
    stage = FakeStage(z_mm=3.5)
    mcu = _mcu()
    t = _turret(mcu, stage=stage)
    t.home()
    t.move_to_objective("20x")
    stage.move_z_to(3.5)
    stage.z_moves.clear()
    mcu.reset_mock()
    t.reset("20x")
    mcu.init_filter_wheel.assert_called_once_with(AXIS.W)
    mcu.home_w.assert_called_once()
    assert _w_targets(mcu) == [4400]
    assert stage.z_moves == [OBJECTIVE_RETRACTED_POS_MM, 3.5]
    assert t.current_objective == "20x"


def test_closed_turret_refuses():
    t = _turret()
    t.close()
    with pytest.raises(RuntimeError, match="closed"):
        t.home()


def test_with_the_firmware_simulator():
    """End to end through FirmwareSimSerial (strict: every command checked against the firmware source)."""
    from control.firmware_sim_serial import FirmwareSimSerial

    micro = control.microcontroller.Microcontroller(
        serial_device=FirmwareSimSerial(strict=True, firmware_version=(1, 9))
    )
    try:
        t = ObjectiveTurretSquidW(
            micro, positions=POSITIONS, offset_usteps=0, backlash_deg=0.0, direction_inverted=False
        )
        t.home()
        t.move_to_objective("40x")
        assert t.current_objective == "40x"
    finally:
        micro.close()


@pytest.mark.parametrize(
    "driver, slots, ok",
    [
        ("nimotion", {3}, True),
        ("squid_w", set(), True),
        ("squid_w", {4}, True),
        ("squid_w", {3}, False),
        ("bogus", set(), False),
    ],
)
def test_driver_validation(driver, slots, ok):
    if ok:
        assert control._def._validate_objective_turret_driver(driver, True, slots) == driver
    else:
        with pytest.raises(ValueError):
            control._def._validate_objective_turret_driver(driver, True, slots)
