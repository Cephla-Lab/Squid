"""4-position objective turret driven by the Squid controller's 4th stepper channel (W).

The same turret mechanics as the NiMotion unit (control/objective_turret_controller.py: 200-step motor, 132:48
gearing, 90 degrees per slot), but the motor runs on the controller's W driver and the turret's origin sensor is
wired to W's home input, so there is no separate RS-485 drive. Selected with OBJECTIVE_TURRET_DRIVER = "squid_w".

Homing is the firmware's W homing (HOME_OR_ZERO on W, the filter-wheel routine): it finds the sensor edge, latches
it in the TMC4361A and anchors W's position counter to 0 there. Slots are then absolute W targets, slot n at
(n - 1) * usteps_per_slot + OBJECTIVE_TURRET_OFFSET_PULSES (W microsteps), so every slot change is one MOVETO_W and
the turret never needs the host to track turns.

The W motor settings are the controller's W settings in the machine .ini: MICROSTEPPING_DEFAULT_W,
W_MOTOR_RMS_CURRENT_mA, W_MOTOR_I_HOLD, MAX_VELOCITY_W_mm / MAX_ACCELERATION_W_mm (in SCREW_PITCH_W_MM units per
second: with the default pitch of 1, motor revolutions per second). The public API mirrors
ObjectiveTurret4PosController, including the Z retract before every rotation and the restore after it, so the
microscope and the GUI treat both drives the same way.
"""

from __future__ import annotations

import time
from typing import Optional

import control._def
from control._def import AXIS
from control.objective_turret_controller import (
    GEAR_RATIO,
    POSITIONS_PER_REV,
    _is_alias_for_current,
    _resolve_position,
    _restore_z_if_captured,
    _retract_z_if_possible,
    _validate_backlash_deg,
)

import squid.abc
import squid.logging

logger = squid.logging.get_logger(__name__)

# Firmware homing runs at 0.15 motor revolutions/s (HOMING_VELOCITY_W): a whole turret turn is 132/48 / 0.15 =
# 18.3 s, and a start on the sensor first backs off it. 45 s covers both with margin.
DEFAULT_HOME_TIMEOUT_S = 45.0
DEFAULT_MOVE_TIMEOUT_S = 30.0
# MOVETO_W with negative targets (a negative offset or a backlash leg below slot 1) needs firmware >= 1.4.
MIN_FIRMWARE = (1, 4)


def usteps_per_slot() -> int:
    """W microsteps per 90-degree slot, from the W driver settings read at call time."""
    exact = (
        control._def.FULLSTEPS_PER_REV_W * int(control._def.MICROSTEPPING_DEFAULT_W) * GEAR_RATIO / POSITIONS_PER_REV
    )
    usteps = round(exact)
    if abs(exact - usteps) > 1e-6:
        raise ValueError(
            f"MICROSTEPPING_DEFAULT_W={control._def.MICROSTEPPING_DEFAULT_W} gives {exact:.3f} microsteps per turret "
            "slot; use a microstepping that makes it whole (8, 16, 32, 64, ...)"
        )
    return usteps


class ObjectiveTurretSquidW:
    """Objective turret on the Squid controller's W axis. Same public API as ObjectiveTurret4PosController."""

    def __init__(
        self,
        microcontroller,
        positions: Optional[dict] = None,
        stage: Optional[squid.abc.AbstractStage] = None,
        offset_usteps: Optional[int] = None,
        backlash_deg: Optional[float] = None,
        direction_inverted: Optional[bool] = None,
    ) -> None:
        self._mcu = microcontroller
        self._positions = dict(positions) if positions is not None else dict(control._def.OBJECTIVE_TURRET_POSITIONS)
        self._stage = stage

        offset = offset_usteps if offset_usteps is not None else control._def.OBJECTIVE_TURRET_OFFSET_PULSES
        if isinstance(offset, bool) or not isinstance(offset, int):
            raise ValueError(
                f"OBJECTIVE_TURRET_OFFSET_PULSES must be an integer number of W microsteps, got {offset!r}"
            )
        self._usteps_per_slot = usteps_per_slot()
        # A real slot-1 misalignment is smaller than the slot spacing; a larger value means the slot map is wrong.
        if abs(offset) > self._usteps_per_slot:
            raise ValueError(
                f"OBJECTIVE_TURRET_OFFSET_PULSES={offset} exceeds one slot (±{self._usteps_per_slot} W microsteps "
                "≈ 90°); check the machine .ini"
            )
        self._offset_usteps = offset

        backlash = _validate_backlash_deg(
            backlash_deg if backlash_deg is not None else control._def.OBJECTIVE_TURRET_BACKLASH_DEG
        )
        self._backlash_usteps = round(backlash / 360.0 * POSITIONS_PER_REV * self._usteps_per_slot)

        inverted = (
            direction_inverted if direction_inverted is not None else control._def.OBJECTIVE_TURRET_DIRECTION_INVERTED
        )
        if not isinstance(inverted, bool):
            raise ValueError(f"OBJECTIVE_TURRET_DIRECTION_INVERTED must be a boolean, got {inverted!r}")
        self._sign = -1 if inverted else 1

        firmware = tuple(self._mcu.firmware_version)
        if firmware < MIN_FIRMWARE:
            raise RuntimeError(
                f"The objective turret on W needs controller firmware >= {MIN_FIRMWARE[0]}.{MIN_FIRMWARE[1]} "
                f"(this controller reports {firmware[0]}.{firmware[1]}); update the firmware"
            )

        self._current_objective: Optional[str] = None
        self._homed = False
        self._configure_axis()
        self._is_open = True
        logger.info(
            "Turret on W ready: %d usteps/slot, offset %d, backlash %d usteps, direction %s",
            self._usteps_per_slot,
            self._offset_usteps,
            self._backlash_usteps,
            "inverted" if inverted else "normal",
        )

    # --- public API (mirrors ObjectiveTurret4PosController) ---

    def home(self, timeout_s: float = DEFAULT_HOME_TIMEOUT_S) -> None:
        """Firmware homing on W. Z is retracted first (the sweep can carry every objective past the sample) and stays
        retracted: at the home reference no slot is in position. The caller restores Z once an objective is selected
        (see reset())."""
        self._require_open()
        self._retract_z_if_possible()
        self._homed = False
        self._current_objective = None
        self._mcu.home_w()
        self._mcu.wait_till_operation_is_completed(timeout_s)
        self._homed = True
        logger.info("Turret on W homed")

    def reset(self, objective_name: Optional[str] = None, timeout_s: float = DEFAULT_HOME_TIMEOUT_S) -> None:
        """The operator's reset: re-initialise W, re-home, rotate back to `objective_name`, then restore Z."""
        self._require_open()
        captured_z = self._retract_z_if_possible()
        self.clear_alarm()
        self.enable()
        self.home(timeout_s)
        if objective_name is not None:
            self.move_to_objective(objective_name, restore_z=False)
            self._restore_z_if_captured(captured_z)

    def enable(self) -> None:
        """Re-send W's driver configuration (the controller forgets it on a power cycle). The position is then
        unknown until the next home."""
        self._require_open()
        self._homed = False
        self._current_objective = None
        self._configure_axis()

    def move_to_objective(
        self, objective_name: str, timeout_s: float = DEFAULT_MOVE_TIMEOUT_S, restore_z: bool = True
    ) -> None:
        self._require_open()
        if _is_alias_for_current(self._current_objective, objective_name, self._positions):
            self._current_objective = objective_name
            return
        slot = _resolve_position(objective_name, self._positions)
        if not self._homed:
            raise RuntimeError("Turret on W is not homed; home it (Utils -> Reset Objective Turret) before moving")

        captured_z = self._retract_z_if_possible()
        try:
            target = self.slot_target_usteps(slot)
            logger.info("Rotating to %s (slot %d): W target %d usteps", objective_name, slot, target)
            # Backlash compensation: undershoot first, then approach every slot from the same side.
            if self._backlash_usteps > 0:
                self._move_to(target - self._sign * self._backlash_usteps, timeout_s)
            self._move_to(target, timeout_s)
            self._current_objective = objective_name
        except Exception:
            # Where the turret stopped is not known: no slot is claimed, and the next move refuses until a home.
            self._current_objective = None
            self._homed = False
            raise
        finally:
            if restore_z and self._current_objective == objective_name:
                self._restore_z_if_captured(captured_z)

    def clear_alarm(self) -> None:
        """No drive alarm to clear on W: a refused or aborted controller command is acknowledged by the
        Microcontroller itself. Kept for API parity."""
        self._require_open()

    def close(self) -> None:
        # The Microcontroller belongs to the microscope, which closes it; nothing of the turret's own to release.
        self._is_open = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    @property
    def pulses_per_position(self) -> int:
        return self._usteps_per_slot

    @property
    def current_objective(self) -> Optional[str]:
        return self._current_objective

    @property
    def is_open(self) -> bool:
        return self._is_open

    @property
    def is_homed(self) -> bool:
        return self._homed

    def slot_target_usteps(self, slot: int) -> int:
        """Absolute W target for turret slot `slot` (1-based) relative to the home reference."""
        if not 1 <= slot <= POSITIONS_PER_REV:
            raise ValueError(f"Turret slot {slot} out of range 1..{POSITIONS_PER_REV}")
        return self._sign * ((slot - 1) * self._usteps_per_slot + self._offset_usteps)

    # --- internals ---

    def _configure_axis(self) -> None:
        """INITFILTERWHEEL puts W in rotary mode (homing anchors 0 at the sensor, no linear travel range); then
        pitch, driver (microstepping, current) and velocity/acceleration from the machine .ini."""
        self._mcu.init_filter_wheel(AXIS.W)
        self._mcu.wait_till_operation_is_completed()
        time.sleep(0.5)  # the filter wheel path waits the same after INITFILTERWHEEL
        self._mcu.configure_squidfilter(AXIS.W)

    def _move_to(self, usteps: int, timeout_s: float) -> None:
        self._mcu.move_w_to_usteps(usteps)
        self._mcu.wait_till_operation_is_completed(timeout_s)

    def _require_open(self) -> None:
        if not self._is_open:
            raise RuntimeError("Turret controller is closed")

    def _retract_z_if_possible(self) -> Optional[float]:
        return _retract_z_if_possible(self._stage)

    def _restore_z_if_captured(self, captured_z: Optional[float]) -> None:
        _restore_z_if_captured(self._stage, captured_z)
