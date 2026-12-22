"""Controller for a motorized 4-position objective turret (NiMotion RS-485 stepper).

The real controller talks Modbus-RTU to the motor. A simulation twin mirrors
the public API for CI and offline development.
"""

from __future__ import annotations

import functools
import threading
import time
from typing import Optional, Tuple

from serial.tools import list_ports
from control.modbus_rtu import ModbusRTUClient
from control.objective_changer_constants import NIMOTION_TURRET_SLOTS

import squid.abc
import squid.logging

logger = squid.logging.get_logger(__name__)

# Turret mechanics
GEAR_RATIO = 132 / 48
MOTOR_STEPS_PER_REV = 200
POSITIONS_PER_REV = NIMOTION_TURRET_SLOTS  # 90 degrees per objective
MICROSTEP_REG_VALUE = 4  # 2^4 = 16 microsteps; register takes effect after power cycle
# 90 degrees of turret travel in motor pulses (2200); drives with a different microstep are rejected in __init__.
PULSES_PER_SLOT = int(MOTOR_STEPS_PER_REV * 2**MICROSTEP_REG_VALUE * GEAR_RATIO / POSITIONS_PER_REV)
PULSES_PER_REV = PULSES_PER_SLOT * POSITIONS_PER_REV  # 8800 at microstep 16
POSITION_TOLERANCE_PULSES = 50
# Upper bound for backlash compensation, in turret degrees. Real gear backlash is a
# small fraction of a degree; anything larger indicates a misconfigured .ini.
BACKLASH_MAX_DEG = 1.0

# NiMotion Modbus register map
REG_SAVE_PARAMS = 0x0008
REG_CURRENT_DECEL = 0x0015  # unused: the SDM42 drive has no decel current (writes silently dropped, reads 0)
REG_CURRENT_IDLE = 0x0016  # 0x16..0x18: % of the 3 A rating, see EXPECTED_CURRENT_*; writable only while disabled
REG_CURRENT_ACCEL = 0x0017
REG_CURRENT_RUN = 0x0018
REG_CURRENT_OVERLOAD = 0x0019  # x100mA — unit differs from 0x16..0x18!
REG_MICROSTEP = 0x001A
REG_STATUS_WORD = 0x001F  # input-register side; holding side at this address is unrelated
REG_CURRENT_POSITION = 0x0021
REG_DI_FUNCTION = 0x002C
REG_DI_POLARITY = 0x002E  # bit n inverts input DI(n+1); bit 0 = DI1
REG_RUN_MODE = 0x0039
REG_SET_ZERO = 0x0047
REG_CONTROL_WORD = 0x0051
REG_DIRECTION = 0x0052  # 0=reverse, 1=forward
REG_TARGET_POSITION = 0x0053
REG_MAX_SPEED = 0x005B
REG_MIN_SPEED = 0x005D  # the drive's start speed: every move and every homing phase begins here
REG_ACCEL = 0x005F
REG_DECEL = 0x0061
REG_HOMING_OFFSET = 0x0069  # pulses; mechanical origin = zero + offset
REG_HOMING_METHOD = 0x006B  # CiA 402 methods 17..30 (switch based), 31 = internal
REG_HOMING_SEARCH_SPEED = 0x006C  # Step/s, the fast approach to the switch
REG_HOMING_ZERO_SPEED = 0x006E  # Step/s, the slow creep that finds the switch edge
REG_HOMING_ACCEL = 0x0070  # Step/s^2
REG_ZERO_RETURN = 0x0072  # 1: after the edge is found, run back to it and stop there
REG_CLEAR_ERROR_STORAGE = 0x0073

# Batch status snapshot (FC 0x04 input registers 0x17..0x26, same block SingleMotor
# polls): value offsets within the 16-register read.
STATUS_BLOCK_START = 0x0017
STATUS_BLOCK_COUNT = 16
_OFS_STATUS_WORD = 8  # 0x1F
_OFS_POSITION = 10  # 0x21..0x22, INT32
_OFS_ALARM = 15  # 0x26

# Control word values
CW_DISABLE = 0x0000
CW_STARTUP = 0x0006
CW_ENABLE = 0x0007
CW_RUN_ABSOLUTE = 0x000F
CW_TRIGGER_ABSOLUTE = 0x001F
CW_CLEAR_FAULT = 0x0080

# Magic values
SAVE_PARAMS_MAGIC = 0x7376
CLEAR_ERROR_STORAGE_MAGIC = 0x6C64
SET_ZERO_MAGIC = 0x535A

# Run modes
MODE_POSITION = 1
MODE_HOMING = 3

# Status word bits
STATUS_BIT_FAULT = 1 << 3
STATUS_BIT_RUNNING = 1 << 12

# Factory parameter set, ported from SingleMotor MotorService.INIT_PARAMS
# (2026-07-24 acceptance values, max speed revised 2026-07-25). Speed registers are
# in Step/s (full steps); pulses/s = Step/s x microstep.
EXPECTED_ACCEL = 1000  # Step/s^2 (hardware limit ~2000; >=3000 is rejected)
EXPECTED_DECEL = 1000
EXPECTED_MIN_SPEED = 16  # manual default start/stop speed
# 200 -> 150 (2026-07-28): the loaded turret lost steps at 200. With run current already
# at the 3 A cap this is torque fall-off at speed, not a current shortfall (SingleMotor
# 2026-07-31); 150 x16 = 2400 pulses/s ~= 98 deg/s at the turret.
EXPECTED_MAX_SPEED = 150
# Currents (SingleMotor acceptance values). 0x16..0x18 count in % of the drive's 3 A rating
# (~31.6 mA/unit; SingleMotor's 2026-07-31 oscilloscope measurement superseded the earlier
# x10mA reading). With 2 objectives loaded, run current 63 (~2 A) still loses steps; 95
# (~3 A, the firmware cap) does not. That is over-current for the 1.2 A-rated motor
# (~2.1 A RMS) and was kept on purpose — moves are short and the motor idles de-energized —
# but watch motor temperature in stress tests.
EXPECTED_CURRENT_OVERLOAD = 13  # x100mA = 1.3 A
EXPECTED_CURRENT_IDLE = 21  # ~0.66 A: within the motor's rating, so the home clamp can hold indefinitely
EXPECTED_CURRENT_ACCEL = 95  # ~3 A (see above)
EXPECTED_CURRENT_RUN = 95  # ~3 A (see above)
# Decel current (0x15) is deliberately NOT calibrated: the SDM42 drive has no such
# parameter — the firmware silently drops writes and always reads back 0.
# DI1 is permanently "origin switch" (3). The homing sensor must NEVER be configured
# as a limit switch: the turret is a disc with no travel limits, and a limit-mapped
# sensor faults FF0E whenever a normal move passes it (the pre-2026-07-24 scheme).
DI1_FUNCTION_ORIGIN_SWITCH = 3
DI_POLARITY_DI1_MASK = 0x0001  # REG_DI_POLARITY bit 0

# Homing is run by the drive on the origin switch (CiA 402 "home switch" methods, 2026-10).
# Method 21: fast search in the physical negative direction until the switch goes active,
# decelerate, reverse, creep positive at the zero speed until it releases, then (zero
# return) run back to that edge and stop on it. Method 19 is the mirror image, used when
# the motor is wired the other way round so that the logical-negative search stays
# physical-positive.
#
# Method 19 does NOT mirror method 21 on the drive (field traces, 2026-12-21, inverted unit):
# the search stops just past the switch window and the drive re-bases its counter there (the
# window then reads +6..+80 in the new frame on every homing, at search speeds from ~1300 to
# 2400 pulses/s), with no creep; with zero return on it then runs back to the zero of the
# counter it STARTED with, not to the switch. From a counter that was already zeroed at the
# switch that is the reference again (stops at -12..-14 from the 10x and 20x slots, searches of
# 3869 and 6069), but a counter that no longer matches the turret - turned by hand while
# de-energized, or zeroed where it stood - sends it back by the mismatch (stops at 129 / 579 /
# 578 / 6046 after searches of ~120 / 548 / 578 / 6031 from a counter of zero; -269 and 372
# after a hand turn from the 10x slot), and zeroing there kept the mismatch. With zero return
# off it stays on the re-base point (counter 0). So method 19 runs with zero return off
# (zero_return_for), and home() moves back to the re-base point if the drive stops a little off
# it. Method 21 is unchanged: on the bench unit its zero return ends on the edge (+62) from a
# counter that matched the turret. Its return after a hand turn has NOT been measured, and the
# wrapped search (8848, HOMING_EDGE_COUNTER_MAX) says it too returns in the frame it started
# in: an offset inside the band below would be zeroed in.
#
# Method 19 has TWO re-base points, and which one it lands on depends on where the search
# started (counter traces, 2026-12-21). A search that reaches the window at speed runs through
# it and stops dead where the switch releases on the far side: that is the reference (0). A
# homing that starts inside the window (+10, +40), or so close before it that the search is
# still slow when it gets there (+75, +90: it stops inside the window), creeps back out of the
# near side and re-bases THERE, about 60 pulses from the reference - further than the turret's
# detent pulls a slot in (+-30 pulses seat on the same image, +-45 do not), so every slot was
# off after it. home() therefore homes twice on method 19: the first pass finds the switch from
# wherever the turret stands, the second starts HOMING_APPROACH_STANDOFF_PULSES before it and
# always arrives at full speed.
#
# The drive samples the switch in firmware, so the search can run at
# the full move speed: the ~50-pulse sensor window takes 21 ms to cross at 150 Step/s and
# the host is not in the loop. (The 2026-07..09 host-driven sweep/backoff/fine-search was
# paced by Modbus round trips, which capped the sweep at 60 Step/s, and it de-energized
# and re-energized the motor on every 2-pulse jog of the fine search.)
HOMING_METHOD_SEARCH_NEGATIVE = 21
HOMING_METHOD_SEARCH_POSITIVE = 19
# Search speed and acceleration are a tuned pair (bench 2026-10-09, six start positions): the
# search overshoots the ~50-pulse window by v^2/2a = 2400^2 / (2 x 16000) ~= 180 pulses and the
# creep re-enters it on the way back. They equal the move set's values on purpose (150 Step/s is
# the speed slot moves run at without losing steps) but are deliberately not aliased to them:
# a move-speed change must not silently change the bench-verified homing profile. The drive
# caps the search at REG_MAX_SPEED: with 250 written here and max speed 150, homing time and
# edge counter were identical to 150 (bench 2026-10-10), so a faster search needs the move max
# speed raised with it, which is a step-loss question for the slot moves first.
HOMING_SEARCH_SPEED = 150  # Step/s
HOMING_ZERO_SPEED = 20  # Step/s; the creep that finds the edge (320 pulses/s at microstep 16)
HOMING_ACCEL = 1000  # Step/s^2
HOMING_OFFSET_PULSES = 0  # the slot-1 correction lives in OBJECTIVE_TURRET_OFFSET_PULSES, not here
ZERO_RETURN_ENABLED = 1  # method 21: the drive returns to the switch edge and stops on it
ZERO_RETURN_DISABLED = 0  # method 19: the drive's return runs back toward the start, see above
# Every homing phase starts at the drive's start speed (REG_MIN_SPEED), so the creep cannot be
# slower than it: a higher EXPECTED_MIN_SPEED needs a new HOMING_ZERO_SPEED, not a silent change.
assert HOMING_ZERO_SPEED >= EXPECTED_MIN_SPEED
# A switch the drive never sees (polarity, wiring, a dead sensor) must not spin the turret for the
# whole timeout: the homing wait raises once a leg of the homing has travelled more than one
# revolution, added up poll by poll. The drive's homing has at most two legs, each under a
# revolution plus the switch window: the search to the switch and, when the search wrapped through
# the switch, the return to the edge after the re-base at the crossing (a whole revolution the
# drive travels for real, bench 2026-10-11: 8168 + 8839 pulses from a start just past the switch).
# A re-base smaller than HOMING_REBASE_JUMP_PULSES is not told apart from travel, so a leg can
# read up to two such jumps longer than it was (the jump, and method 21's return by as much).
HOMING_MAX_TRAVEL = 11000  # pulses per leg
# A counter change beyond this between two polls is the drive re-basing its counter at the switch,
# not travel: the search moves about 160 pulses per poll at full speed (2400 pulses/s, a poll every
# ~66 ms), the re-base jumps by wherever the counter stood at the switch - any amount when the
# counter did not match the turret (turned by hand: a 3600-pulse jump after an 8000-pulse search
# used to be added to the travel and refused). It starts the second leg.
HOMING_REBASE_JUMP_PULSES = 1000
# ... unless the time since the last good read explains it as travel: a status read that timed
# out and was retried arrives 0.5 s late, 1200 pulses further on at search speed. A change within
# this factor of what the search speed covers in that time is counted as travel, so a late read
# cannot reset a runaway search's count.
HOMING_TRAVEL_SPEED_MARGIN = 1.5
# At the end of a homing the drive has re-based its counter at the switch: method 21 stops on the
# edge, 62-63 pulses from a slot and about -10 from inside the switch window (bench 2026-10-10),
# a revolution more when the search wrapped through the switch (8848, bench 2026-10-11); method 19
# stops on the re-base point (0, or 8800 wrapped) with zero return off. The check therefore
# compares the counter modulo a revolution (_wrap_to_revolution) and must stay wide enough for
# both signs. A counter further out was not left by a homing that ended at the switch: the drive
# did not run its homing (still at a slot position: run mode / homing registers), or it ran back
# by a counter mismatch (the field readings with method 19 and zero return on, up to 1713,
# 2026-12-21). Zeroing there would plant a wrong zero.
HOMING_EDGE_COUNTER_MAX = 500  # pulses
# Method 19's second pass starts this far before the switch (see HOMING_METHOD_SEARCH_NEGATIVE):
# the search needs 180 pulses to reach full speed (2400^2 / (2 x 16000)) and the first pass can
# be 60 pulses off, so 1000 leaves it at full speed for most of the approach.
HOMING_APPROACH_STANDOFF_PULSES = 1000
# Method 19's reference is a point of the counter, so the move back to it (when the second pass
# stopped off it) must end ON it: the slot-move tolerance (POSITION_TOLERANCE_PULSES) is wider
# than what the turret's detent pulls in.
HOMING_REFERENCE_TOLERANCE_PULSES = 2
# How long the counter may take to read zero after an acknowledged SET_ZERO.
SET_ZERO_CONFIRM_S = 0.5

# Polling
POLL_INTERVAL_S = 0.05
# After a move trigger, an "idle" status word is not accepted as move-complete until the
# RUNNING bit has been seen or this much time has passed (SingleMotor's 800 ms start
# blackout). Without it a move that starts inside POSITION_TOLERANCE_PULSES of its target
# (the backlash final leg) could be declared done, and then de-energized, before the drive
# raises RUNNING.
MOVE_START_GRACE_S = 0.8
# At accel=1000/max_speed=150, a worst-case 3-slot move stays well inside 30s.
DEFAULT_MOVE_TIMEOUT_S = 30.0
# Drive homing worst case: a full revolution at the search speed (8800 pulses at 2400
# pulses/s = 3.7 s) plus the creep and the zero return.
DEFAULT_HOME_TIMEOUT_S = 30.0

# Settle time after a control-word transition before the next write.
CONTROL_WORD_SETTLE_S = 0.1

# Factory parameter table: (register, expected value, label, kwargs-for-calibrate_register).
# Applied at every controller start and by tools/turret_setup.py. Order matters: min_speed
# must be written before max_speed (the firmware rejects a max-speed write below the
# current min speed). The microstep register is deliberately absent: see POWER_CYCLE_PARAMS.
INIT_PARAMS = [
    (REG_ACCEL, EXPECTED_ACCEL, "accel", {"is_32bit": True}),
    (REG_DECEL, EXPECTED_DECEL, "decel", {"is_32bit": True}),
    (REG_MIN_SPEED, EXPECTED_MIN_SPEED, "min_speed", {"is_32bit": True}),
    (REG_MAX_SPEED, EXPECTED_MAX_SPEED, "max_speed", {"is_32bit": True}),
    (REG_CURRENT_OVERLOAD, EXPECTED_CURRENT_OVERLOAD, "overload_current", {}),
    (REG_CURRENT_IDLE, EXPECTED_CURRENT_IDLE, "idle_current", {}),
    (REG_CURRENT_ACCEL, EXPECTED_CURRENT_ACCEL, "accel_current", {}),
    (REG_CURRENT_RUN, EXPECTED_CURRENT_RUN, "run_current", {}),
    (REG_DI_FUNCTION, DI1_FUNCTION_ORIGIN_SWITCH, "DI1_function", {"is_32bit": True, "mask": 0xF}),
]
# Registers that only take effect after a power cycle. The controller verifies them at start
# and never writes them: 0x1A reads back the *pending* value (vendor-confirmed), so a
# corrective write would let the next start pass the check while the drive still runs the
# old scale. tools/turret_setup.py writes them, saves to EEPROM and asks for the power cycle.
POWER_CYCLE_PARAMS = [(REG_MICROSTEP, MICROSTEP_REG_VALUE, "microstep", {})]


def zero_return_for(*, direction_inverted: bool) -> int:
    """The drive's zero-return setting for the homing method this machine uses: on for method 21
    (returns to the edge), off for method 19 (would run back toward the start; see
    HOMING_METHOD_SEARCH_NEGATIVE)."""
    return ZERO_RETURN_DISABLED if direction_inverted else ZERO_RETURN_ENABLED


def homing_params(*, direction_inverted: bool, di_invert: bool) -> list:
    """The per-machine rows of the factory table: the drive's homing setup and the DI1
    polarity. Same shape as INIT_PARAMS; applied and persisted together with it."""
    method = HOMING_METHOD_SEARCH_POSITIVE if direction_inverted else HOMING_METHOD_SEARCH_NEGATIVE
    return [
        (REG_HOMING_METHOD, method, "homing_method", {}),
        (REG_HOMING_SEARCH_SPEED, HOMING_SEARCH_SPEED, "homing_search_speed", {"is_32bit": True}),
        (REG_HOMING_ZERO_SPEED, HOMING_ZERO_SPEED, "homing_zero_speed", {"is_32bit": True}),
        (REG_HOMING_ACCEL, HOMING_ACCEL, "homing_accel", {"is_32bit": True}),
        (REG_HOMING_OFFSET, HOMING_OFFSET_PULSES, "homing_offset", {"is_32bit": True, "signed": True}),
        (REG_ZERO_RETURN, zero_return_for(direction_inverted=direction_inverted), "zero_return", {}),
        (
            REG_DI_POLARITY,
            DI_POLARITY_DI1_MASK if di_invert else 0,
            "DI1_polarity",
            {"mask": DI_POLARITY_DI1_MASK},
        ),
    ]


def read_register_value(
    modbus: ModbusRTUClient, slave_id: int, addr: int, *, is_32bit: bool = False, signed: bool = False
) -> int:
    if is_32bit:
        return modbus.read_register_32bit(slave_id, addr, signed=signed)
    return modbus.read_register(slave_id, addr)


def write_register_value(
    modbus: ModbusRTUClient, slave_id: int, addr: int, value: int, *, is_32bit: bool = False, signed: bool = False
) -> None:
    if is_32bit:
        modbus.write_register_32bit(slave_id, addr, value, signed=signed)
    else:
        modbus.write_register(slave_id, addr, value)


def format_register_value(value: int, mask: Optional[int]) -> str:
    """Bit-packed (masked) registers print as hex, plain values as decimal."""
    return "0x%08X" % value if mask is not None else str(value)


def calibrate_register(
    modbus: ModbusRTUClient,
    slave_id: int,
    addr: int,
    expected: int,
    label: str,
    *,
    is_32bit: bool = False,
    signed: bool = False,
    mask: Optional[int] = None,
    write: bool = True,
) -> Tuple[int, int, bool]:
    """Read `addr`, derive the desired value and, when `write` is set and it differs, write it.

    With `mask`, only the masked bits are compared/replaced and the rest of the current
    value is preserved (used for the DI function register, which packs DI1..DI4).
    Returns (current, desired, wrote)."""
    current = read_register_value(modbus, slave_id, addr, is_32bit=is_32bit, signed=signed)
    desired = (current & ~mask) | (expected & mask) if mask is not None else expected
    current_str, desired_str = format_register_value(current, mask), format_register_value(desired, mask)
    if current == desired:
        logger.debug("%s @ 0x%04X: device=%s matches desired (no write)", label, addr, current_str)
        return current, desired, False
    if not write:
        logger.info("%s @ 0x%04X: %s differs from desired %s (read-only)", label, addr, current_str, desired_str)
        return current, desired, False
    write_register_value(modbus, slave_id, addr, desired, is_32bit=is_32bit, signed=signed)
    logger.info("%s @ 0x%04X: %s -> %s (wrote)", label, addr, current_str, desired_str)
    return current, desired, True


def clear_drive_alarm(modbus: ModbusRTUClient, slave_id: int) -> None:
    modbus.write_register(slave_id, REG_CONTROL_WORD, CW_CLEAR_FAULT)
    modbus.write_register(slave_id, REG_CLEAR_ERROR_STORAGE, CLEAR_ERROR_STORAGE_MAGIC)


def _wrap_to_revolution(pulses: int) -> int:
    """The counter modulo one turret revolution, in (-half, half]: where the drive stands on
    the turret, whichever revolution its counter is in."""
    half = PULSES_PER_REV // 2
    return (pulses + half) % PULSES_PER_REV - half


def prepare_for_parameter_writes(modbus: ModbusRTUClient, slave_id: int) -> None:
    """Clear any latched fault and force SWITCH_ON_DISABLED.

    Parameter registers (currents, DI function, homing config) reject writes while the
    motor is OPERATION_ENABLED, a state that survives crashed sessions where close()
    never ran."""
    clear_drive_alarm(modbus, slave_id)
    modbus.write_register(slave_id, REG_CONTROL_WORD, CW_DISABLE)
    time.sleep(CONTROL_WORD_SETTLE_S)


def save_to_eeprom(modbus: ModbusRTUClient, slave_id: int) -> None:
    """Persist the drive's current RAM parameters (the save snapshots everything)."""
    modbus.write_register(slave_id, REG_SAVE_PARAMS, SAVE_PARAMS_MAGIC)
    logger.info("Saved parameters to EEPROM")


def _validate_backlash_deg(backlash_deg) -> float:
    if isinstance(backlash_deg, bool) or not isinstance(backlash_deg, (int, float)):
        raise ValueError(f"OBJECTIVE_TURRET_BACKLASH_DEG must be a number of degrees, got {backlash_deg!r}")
    deg = float(backlash_deg)
    if not 0.0 <= deg <= BACKLASH_MAX_DEG:
        raise ValueError(
            f"OBJECTIVE_TURRET_BACKLASH_DEG={deg} out of range 0..{BACKLASH_MAX_DEG} degrees; check the machine .ini"
        )
    return deg


def _resolve_position(objective_name: str, positions: dict) -> int:
    try:
        return positions[objective_name]
    except KeyError:
        raise KeyError(f"Unknown objective '{objective_name}'. Valid names: {sorted(positions)}") from None


def _is_alias_for_current(current: Optional[str], target_name: str, positions: dict) -> bool:
    """True if `target_name` maps to the same physical slot as `current` under a different name."""
    if current is None:
        return False
    return _resolve_position(current, positions) == _resolve_position(target_name, positions)


def find_port(serial_number: str) -> str:
    matches = [p.device for p in list_ports.comports() if p.serial_number == serial_number]
    if not matches:
        raise ValueError(f"No serial device found with serial number: {serial_number}")
    if len(matches) > 1:
        logger.warning(
            "Multiple devices match serial number %s: %s. Using %s.",
            serial_number,
            matches,
            matches[0],
        )
    return matches[0]


class TurretBusyError(RuntimeError):
    """A homing, reset or objective change is already running on another thread."""


def _exclusive(method):
    """One turret operation at a time. An objective change runs on a worker thread while the GUI
    stays live, so Utils > Reset Objective Turret (or another caller) can arrive mid-rotation:
    two operations would interleave their drive commands (mode, target, enable) and both move Z.
    The second caller is refused rather than queued, since what it would do next depends on how
    the first ended. Re-entrant, because reset() calls home() and move_to_objective()."""

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        if not self._busy.acquire(blocking=False):
            raise TurretBusyError(
                "The objective turret is busy (homing, resetting or changing objective): try again when it has finished"
            )
        try:
            return method(self, *args, **kwargs)
        finally:
            self._busy.release()

    return wrapper


class ObjectiveTurret4PosControllerSimulation:
    """In-memory stand-in for ObjectiveTurret4PosController.

    Mirrors the real controller's public API for tests and offline use.
    Implements the Z retract/restore dance when a stage reference is provided.
    """

    def __init__(
        self,
        serial_number: Optional[str] = None,
        slave_id: int = 1,
        baudrate: int = 115200,
        timeout: float = 0.5,
        positions: Optional[dict] = None,
        stage: Optional[squid.abc.AbstractStage] = None,
        # Accepted for constructor parity with the real controller; the simulation
        # tracks objectives by name and never computes pulses, so they are all unused.
        offset_pulses: Optional[int] = None,
        backlash_deg: Optional[float] = None,
        direction_inverted: Optional[bool] = None,
        di_invert: Optional[bool] = None,
    ):
        from control._def import OBJECTIVE_TURRET_POSITIONS

        self._is_open = True
        self._busy = threading.RLock()
        self._current_objective: Optional[str] = None
        self._positions = dict(positions) if positions is not None else dict(OBJECTIVE_TURRET_POSITIONS)
        self._stage = stage
        logger.info("Simulated turret opened (sn=%s)", serial_number)

    @_exclusive
    def home(self, timeout_s: float = DEFAULT_HOME_TIMEOUT_S) -> None:
        self._require_open()
        self._retract_z_if_possible()  # a turret only homes with Z retracted; Z stays there (see the real twin)
        self._current_objective = None
        logger.info("Simulated turret homed")

    @_exclusive
    def reset(self, objective_name: Optional[str] = None, timeout_s: float = DEFAULT_HOME_TIMEOUT_S) -> None:
        """Mirror of the real twin's reset: clear, enable, home, rotate back, restore Z last."""
        self._require_open()
        captured_z = self._retract_z_if_possible()
        self.clear_alarm()
        self.enable()
        self.home(timeout_s)
        if objective_name is not None:
            self.move_to_objective(objective_name, restore_z=False)
            self._restore_z_if_captured(captured_z)

    def enable(self) -> None:
        """Mirror of the real controller's disable -> startup -> enable state-machine cycle."""
        self._require_open()
        logger.info("Simulated turret enabled")

    @_exclusive
    def move_to_objective(
        self, objective_name: str, timeout_s: float = DEFAULT_MOVE_TIMEOUT_S, restore_z: bool = True
    ) -> None:
        self._require_open()
        if _is_alias_for_current(self._current_objective, objective_name, self._positions):
            self._current_objective = objective_name
            return
        target_position = _resolve_position(objective_name, self._positions)

        captured_z = self._retract_z_if_possible()
        self._current_objective = objective_name
        if restore_z:
            self._restore_z_if_captured(captured_z)

        logger.info(
            "Simulated turret moved to %s (position %d)",
            objective_name,
            target_position,
        )

    def clear_alarm(self) -> None:
        self._require_open()
        logger.info("Simulated turret alarm cleared")

    def close(self) -> None:
        if self._is_open:
            self._is_open = False
            logger.info("Simulated turret closed")

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    @property
    def current_objective(self) -> Optional[str]:
        return self._current_objective

    @property
    def is_open(self) -> bool:
        return self._is_open

    @property
    def homing_unfinished(self) -> bool:
        return False  # a simulated drive never leaves a homing hanging (see the real twin)

    def _require_open(self) -> None:
        if not self._is_open:
            raise RuntimeError("Turret controller is closed")

    def _retract_z_if_possible(self) -> Optional[float]:
        """If stage + Z homing are usable, capture Z and move to safe retract. Return captured z, else None."""
        return _retract_z_if_possible(self._stage)

    def _restore_z_if_captured(self, captured_z: Optional[float]) -> None:
        _restore_z_if_captured(self._stage, captured_z)


# Z is "already retracted" within this band: no move is sent then. Besides being pointless, a
# move from just above OBJECTIVE_RETRACTED_POS_MM back onto it is a move toward the Z home
# switch (the stage's backlash pre-move goes 5 um below the target), and right after a Z
# homing the Squid+ home sensor is still asserted there, so the controller would refuse it.
_Z_RETRACTED_TOLERANCE_MM = 0.002


def _retract_z_if_possible(stage) -> Optional[float]:
    """If stage + Z homing are usable, capture Z and move to the safe retract. Return the
    captured Z (also when no move was needed), else None."""
    from control._def import HOMING_ENABLED_Z, OBJECTIVE_RETRACTED_POS_MM

    if stage is None or not HOMING_ENABLED_Z:
        return None
    z_mm = stage.get_pos().z_mm
    if z_mm > OBJECTIVE_RETRACTED_POS_MM + _Z_RETRACTED_TOLERANCE_MM:
        stage.move_z_to(OBJECTIVE_RETRACTED_POS_MM)
    return z_mm


def _restore_z_if_captured(stage, captured_z: Optional[float]) -> None:
    if captured_z is None or stage is None:
        return
    if abs(stage.get_pos().z_mm - captured_z) <= _Z_RETRACTED_TOLERANCE_MM:
        return  # never moved away (already retracted): nothing to restore
    stage.move_z_to(captured_z)


class ObjectiveTurret4PosController:
    """Synchronous controller for a 4-position objective turret over Modbus-RTU."""

    def __init__(
        self,
        serial_number: str,
        slave_id: int = 1,
        baudrate: int = 115200,
        timeout: float = 0.5,
        positions: Optional[dict] = None,
        stage: Optional[squid.abc.AbstractStage] = None,
        offset_pulses: Optional[int] = None,
        backlash_deg: Optional[float] = None,
        direction_inverted: Optional[bool] = None,
        di_invert: Optional[bool] = None,
    ) -> None:
        from control._def import (
            OBJECTIVE_TURRET_POSITIONS,
            OBJECTIVE_TURRET_OFFSET_PULSES,
            OBJECTIVE_TURRET_BACKLASH_DEG,
            OBJECTIVE_TURRET_DIRECTION_INVERTED,
            OBJECTIVE_TURRET_DI_INVERT,
        )

        self._slave_id = slave_id
        self._positions = dict(positions) if positions is not None else dict(OBJECTIVE_TURRET_POSITIONS)
        offset = offset_pulses if offset_pulses is not None else OBJECTIVE_TURRET_OFFSET_PULSES
        # Comes from per-machine .ini parsing; reject non-int so misconfiguration fails
        # fast here instead of deep in the signed Modbus write (bool is an int subclass).
        if isinstance(offset, bool) or not isinstance(offset, int):
            raise ValueError(f"OBJECTIVE_TURRET_OFFSET_PULSES must be an integer number of pulses, got {offset!r}")
        self._offset_pulses = offset
        self._backlash_deg = _validate_backlash_deg(
            backlash_deg if backlash_deg is not None else OBJECTIVE_TURRET_BACKLASH_DEG
        )
        # Direction inversion for motor models wired with the opposite phase order.
        # Applied only at the register boundary (move targets, position readbacks,
        # the choice of the mirror-image drive homing method); everything above works
        # in logical coordinates, so calibration/backlash logic is inversion-agnostic.
        inverted = direction_inverted if direction_inverted is not None else OBJECTIVE_TURRET_DIRECTION_INVERTED
        if not isinstance(inverted, bool):
            raise ValueError(f"OBJECTIVE_TURRET_DIRECTION_INVERTED must be a boolean, got {inverted!r}")
        self._direction_inverted = inverted
        # Origin-switch (DI1) polarity inversion for changers whose sensor triggers
        # on the opposite logic level (SingleMotor 2026-08-12). Written to the drive's
        # DI polarity register with the factory set: the drive runs the homing, so it
        # has to see the switch with the right logic. Nothing is flipped host-side.
        di_inv = di_invert if di_invert is not None else OBJECTIVE_TURRET_DI_INVERT
        if not isinstance(di_inv, bool):
            raise ValueError(f"OBJECTIVE_TURRET_DI_INVERT must be a boolean, got {di_inv!r}")
        self._di_invert = di_inv
        self._stage = stage
        self._current_objective: Optional[str] = None
        # Set while a homing is under way and left set when it fails: the counter is then not the
        # turret's position, and slot moves are refused until a homing succeeds.
        self._homing_failed = False
        # Set when this connection rewrote the drive's homing setup (method, polarity, zero
        # return): the counter was planted under the old setup. Cleared by the next homing.
        self._homing_setup_rewritten = False
        self._busy = threading.RLock()
        self._is_open = False

        port = find_port(serial_number)
        self._modbus = ModbusRTUClient(port=port, baudrate=baudrate, timeout=timeout)
        self._modbus.connect()
        try:
            prepare_for_parameter_writes(self._modbus, self._slave_id)

            microstep_raw = self._modbus.read_register(self._slave_id, REG_MICROSTEP)
            if not 0 <= microstep_raw <= 7:
                raise ValueError(f"Invalid microstep register value {microstep_raw} (expected 0..7)")
            if microstep_raw != MICROSTEP_REG_VALUE:
                # Verify only, never write: see POWER_CYCLE_PARAMS.
                raise RuntimeError(
                    f"Turret microstep register reads {microstep_raw} (2^{microstep_raw} microsteps) but "
                    f"{MICROSTEP_REG_VALUE} (16 microsteps) is required. Run `python3 tools/turret_setup.py` "
                    "(writes it and saves to EEPROM), power-cycle the turret, run it again with --check, "
                    "then restart."
                )
            self._microstep = 2**microstep_raw

            # A real slot-1 misalignment is always smaller than the 90-degree slot spacing;
            # a larger value means the slot mapping itself is wrong, not that slot 1 is off.
            # Bounding it also keeps every target inside the signed 32-bit register (no wrap).
            if abs(self._offset_pulses) > PULSES_PER_SLOT:
                raise ValueError(
                    f"OBJECTIVE_TURRET_OFFSET_PULSES={self._offset_pulses} exceeds one slot "
                    f"(±{PULSES_PER_SLOT} pulses ≈ 90°); check the machine .ini"
                )

            # Backlash compensation in motor pulses (one turret revolution = POSITIONS_PER_REV slots).
            self._backlash_pulses = round(self._backlash_deg / 360.0 * POSITIONS_PER_REV * PULSES_PER_SLOT)

            changed = self._calibrate_init_params()
            if changed:
                save_to_eeprom(self._modbus, self._slave_id)
            # RAM-only runtime parameter, written AFTER the EEPROM save so it is not
            # persisted (the save command snapshots current RAM; the manual forbids
            # persisting the direction register, which moves rewrite dynamically).
            self._calibrate_one(REG_DIRECTION, self._physical_direction(1), "direction")

            logger.info(
                "Turret controller ready: port=%s microstep=%d pulses/position=%d calibrated=%s",
                port,
                self._microstep,
                PULSES_PER_SLOT,
                changed,
            )

            # Leave the motor de-energized; home()/move_to_objective() energize on demand.
            self._deenergize()
            self._is_open = True
        except Exception:
            self._modbus.disconnect()
            raise

    @_exclusive
    def home(self, timeout_s: float = DEFAULT_HOME_TIMEOUT_S) -> None:
        """Home on the origin switch with the drive's own homing mode, zero the counter at
        the switch reference, and clamp there with holding torque.

        The drive runs the search (and, for method 21, the creep and the return to the edge)
        from the registers set up by homing_params(); the host starts it and waits for it to
        stop (see HOMING_METHOD_SEARCH_NEGATIVE). Method 19 (inverted machines) runs with zero
        return off and stops on the drive's re-base point. It homes twice: the first pass finds
        the switch from wherever the turret stands, the second starts a fixed distance before it,
        so the reference never depends on where the homing started (see
        HOMING_METHOD_SEARCH_NEGATIVE). If the second pass stopped a little off the re-base
        point, the host moves back to it (the nearest whole revolution of the counter) before
        zeroing. A stop further than HOMING_EDGE_COUNTER_MAX from the reference raises and
        nothing is zeroed.

        A turret only homes with Z retracted: the search can be a full revolution, which
        carries every objective past the sample, so Z goes to OBJECTIVE_RETRACTED_POS_MM
        first (as for a slot move) and STAYS there. Homing ends at the sensor reference,
        where no slot is in position and a longer objective can stand under the axis, so
        restoring another objective's focus height here could drive it into the sample;
        the caller restores Z once the selected objective is back in position (see
        reset()). After a failed homing the turret's position is unknown and nothing
        should approach the sample either.
        """
        self._require_open()
        # From here until the homing succeeds the turret's position is unknown: no objective is
        # "current" (a failed reset must not leave the old one selectable without a move), and
        # slot moves are refused.
        self._current_objective = None
        self._homing_failed = True
        self._retract_z_if_possible()
        started = time.monotonic()
        deadline = started + timeout_s  # one deadline for the whole homing, however many steps

        def left() -> float:
            # Asked before every step: a step must not send its trigger once the time is up.
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Timed out after {timeout_s:.1f}s before the turret homing finished")
            return remaining

        # The start sequence is inside the try: a lost reply to the trigger write may still have
        # started the homing, and a failed start must end with the motor disabled like a move.
        try:
            edge_counter = self._run_drive_homing(left())
            if self._direction_inverted:
                # Method 19: that pass may have re-based on the near side of the window (a start
                # inside it or just before it). Back off and home again, at full speed this time.
                rebase = edge_counter - _wrap_to_revolution(edge_counter)
                try:
                    self._run_absolute_move(rebase + HOMING_APPROACH_STANDOFF_PULSES, left())
                    edge_counter = self._run_drive_homing(left())
                    # The reference is the drive's re-base point, a whole revolution of the counter.
                    edge = _wrap_to_revolution(edge_counter)
                    if edge != 0:
                        rebase = edge_counter - edge
                        logger.warning(
                            "Turret homing stopped at %d, not on the drive's re-base point %d (zero return "
                            "on?): moving back to it before zeroing",
                            edge_counter,
                            rebase,
                        )
                        self._run_absolute_move(rebase, left())
                        stopped = self.current_position_pulses
                        if abs(stopped - rebase) > HOMING_REFERENCE_TOLERANCE_PULSES:
                            raise RuntimeError(
                                f"The move back to the turret's homing reference stopped at {stopped} pulses, not "
                                f"at {rebase} (within {HOMING_REFERENCE_TOLERANCE_PULSES}): not zeroing there"
                            )
                except Exception:
                    # The moves put the drive in position mode, but the counter is not a finished
                    # homing's (after the standoff it is the first pass's, possibly on the wrong
                    # side of the window): a restart must home.
                    self._mark_homing_unfinished()
                    raise
            # The drive is on the switch reference: make that the counter's zero. A write that
            # fails is marked like a zero that does not read back: after a correction move the
            # drive is in position mode, and a restart must not trust the counter.
            try:
                self._write_holding(REG_SET_ZERO, SET_ZERO_MAGIC)
                self._confirm_zeroed()
            except Exception:
                self._mark_homing_unfinished()
                raise
        finally:
            self._deenergize()
        # Success: hold the turret at home with torque until the next move.
        self._hold_position_clamp()
        self._homing_failed = False
        self._homing_setup_rewritten = False
        logger.info(
            "Homed by the drive in %.1f s (drive stopped at counter %d before SET_ZERO)",
            time.monotonic() - started,
            edge_counter,
        )

    def _run_drive_homing(self, timeout_s: float) -> int:
        """Start the drive's homing, wait for it to stop and return the counter it stopped at.
        Raises when that is not at the switch reference (see HOMING_EDGE_COUNTER_MAX)."""
        counter_before = self.current_position_pulses
        self._write_control(CW_DISABLE)
        self._write_holding(REG_RUN_MODE, MODE_HOMING)
        self._write_control(CW_STARTUP)
        self._write_control(CW_ENABLE)
        self._write_control(CW_RUN_ABSOLUTE)
        self._write_control(CW_TRIGGER_ABSOLUTE)
        edge_counter = self._wait_until_stopped(
            timeout_s, "homing", max_travel_pulses=HOMING_MAX_TRAVEL, idle_from_pulses=counter_before
        )
        # The drive stops at the switch reference; its counter reads the distance from the
        # re-base point, plus a whole revolution when the search wrapped through the switch.
        edge = _wrap_to_revolution(edge_counter)
        if abs(edge) > HOMING_EDGE_COUNTER_MAX:
            raise RuntimeError(
                f"Homing ended with the counter at {edge_counter} pulses ({edge} modulo a revolution), not "
                f"at the switch reference (within {HOMING_EDGE_COUNTER_MAX}): the drive did not run its "
                "homing, or ran back from the switch (run mode / homing registers / zero return?)"
            )
        return edge_counter

    def _confirm_zeroed(self) -> None:
        """Read the counter back after SET_ZERO. The write is acknowledged before it is applied,
        so an acknowledged write is not yet a zeroed counter: a drive that kept its counter (63
        at a method-21 stop) would put every slot that far off, beyond what the detent absorbs.

        Enforced on method 19 only, where it was run on hardware (2026-12-22; that drive already
        stops at counter 0, a whole revolution more after a wrapped search). On method 21 a
        counter that does not read zero in time is logged and the homing goes on as it did
        before this check existed: how long that drive takes to apply SET_ZERO has not been
        measured, and a check that is too impatient would fail every homing on those machines.
        Make it an error there once a non-inverted unit has shown the counter at zero in time."""
        deadline = time.monotonic() + SET_ZERO_CONFIRM_S
        while True:
            time.sleep(0.05)
            counter = self.current_position_pulses
            if abs(counter) <= HOMING_REFERENCE_TOLERANCE_PULSES:
                return
            if time.monotonic() >= deadline:
                message = (
                    f"The turret drive's counter reads {counter} pulses {SET_ZERO_CONFIRM_S} s after SET_ZERO, not 0"
                )
                if self._direction_inverted:
                    raise RuntimeError(f"{message}: the zero was not set")
                logger.warning("%s (not enforced on a non-inverted turret: homing continues)", message)
                return

    def _mark_homing_unfinished(self) -> None:
        """Leave the drive in homing mode with the motor off, so that homing_unfinished says the
        counter is not to be trusted. Best-effort, like _deenergize: it runs while another error
        is on its way out."""
        self._deenergize()
        try:
            self._write_holding(REG_RUN_MODE, MODE_HOMING)
        except Exception as exc:
            logger.warning("Failed to mark the turret homing as unfinished: %s", exc)

    @_exclusive
    def reset(self, objective_name: Optional[str] = None, timeout_s: float = DEFAULT_HOME_TIMEOUT_S) -> None:
        """The operator's reset (GUI Utils -> Reset Objective Turret): clear a fault, re-enable,
        re-home so the position tracker matches the physical slot, rotate back to
        `objective_name`, and only then bring Z back to where it was - one Z round trip, and
        the focus height is restored under the objective it belongs to. Without an objective
        (none selected yet) Z stays retracted."""
        self._require_open()
        captured_z = self._retract_z_if_possible()
        self.clear_alarm()
        self.enable()
        self.home(timeout_s)
        if objective_name is not None:
            self.move_to_objective(objective_name, restore_z=False)
            self._restore_z_if_captured(captured_z)

    def enable(self) -> None:
        """Run the disable -> startup -> enable state-machine cycle."""
        self._write_control(CW_DISABLE)
        self._write_control(CW_STARTUP)
        self._write_control(CW_ENABLE)

    @_exclusive
    def move_to_objective(
        self, objective_name: str, timeout_s: float = DEFAULT_MOVE_TIMEOUT_S, restore_z: bool = True
    ) -> None:
        self._require_open()
        if self._homing_failed:
            raise RuntimeError(
                "The turret's last homing did not finish, so its position is unknown: reset it "
                "(Utils > Reset Objective Turret) before selecting an objective"
            )
        if _is_alias_for_current(self._current_objective, objective_name, self._positions):
            self._current_objective = objective_name
            return

        # An unknown name fails here, before Z moves or the selection clears: nothing has turned.
        _resolve_position(objective_name, self._positions)
        captured_z = self._retract_z_if_possible()
        # Until the rotation ends the slot is unknown: a failed rotation must not leave the old
        # objective as current (selecting it again would return without moving).
        self._current_objective = None
        try:
            self._rotate_to(objective_name, timeout_s)
        except Exception:
            # The turret may stand between slots, or with another objective under the axis: Z
            # does not go back to the focus height. The next successful change or reset moves Z
            # from where it is now, so the height is logged for the operator.
            if restore_z and captured_z is not None:
                logger.warning(
                    "Rotation to %s failed: Z stays retracted (it was at %.4f mm)", objective_name, captured_z
                )
            raise
        self._current_objective = objective_name
        if restore_z:
            self._restore_z_if_captured(captured_z)

    def clear_alarm(self) -> None:
        clear_drive_alarm(self._modbus, self._slave_id)

    def close(self) -> None:
        if not self._is_open and not self._modbus.is_connected:
            return
        if self._modbus.is_connected:
            try:
                self._write_control(CW_DISABLE)
            except Exception as exc:
                logger.warning("Failed to disable motor during close: %s", exc)
            self._modbus.disconnect()
        self._is_open = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    @property
    def pulses_per_position(self) -> int:
        return PULSES_PER_SLOT

    @property
    def current_position_pulses(self) -> int:
        raw = self._modbus.read_input_register_32bit(self._slave_id, REG_CURRENT_POSITION, signed=True)
        return -raw if self._direction_inverted else raw

    @property
    def homing_unfinished(self) -> bool:
        """Whether the drive is still in its homing mode, i.e. the last homing never completed
        through the host: home() switches the drive back to position mode (the clamp) only
        after SET_ZERO. A host that died or timed out mid-homing leaves the drive to finish the
        search alone, with the counter re-based at the switch in the drive's own frame (45-66
        pulses from the host's zero on the bench, 2026-10-10), or stops it part-way; either way
        the counter is not the host's, and a software restart must home before trusting it.
        Between method 19's two passes the standoff move runs in position mode: a failed move
        is put back in homing mode (_mark_homing_unfinished). Accepted gap: a host that dies
        during that move (about half a second), a second pass whose first writes fail, or a mark
        that cannot be written leaves position mode with the first pass's counter, and a
        --skip-init restart then trusts it. It is wrong (by about 60 pulses) only if that first
        pass started inside the switch window or within ~110 pulses before it; a normal start
        or Utils > Reset Objective Turret homes again. Homing every inverted machine on every
        restart would close it, at several seconds per settings restart.

        Also true when this connection rewrote the drive's homing setup from the machine .ini
        (an inversion flag changed, or the drive came from another setup): the counter was
        planted by a homing under the old setup - mirrored, if the direction flag changed."""
        if self._homing_setup_rewritten:
            return True
        return self._modbus.read_register(self._slave_id, REG_RUN_MODE) == MODE_HOMING

    @property
    def current_objective(self) -> Optional[str]:
        return self._current_objective

    @property
    def is_open(self) -> bool:
        return self._is_open

    # --- internal helpers ---

    def _require_open(self) -> None:
        if not self._is_open:
            raise RuntimeError("Turret controller is closed")

    def _physical_direction(self, logical_direction: int) -> int:
        """Map a logical direction bit (1=positive) to the physical register value."""
        return logical_direction ^ 1 if self._direction_inverted else logical_direction

    def _rotate_to(self, objective_name: str, timeout_s: float) -> None:
        position_index = _resolve_position(objective_name, self._positions)
        target_pulses = (position_index - 1) * PULSES_PER_SLOT + self._offset_pulses

        logger.info(
            "Rotating to %s: start=%d, target=%d, backlash_comp=%d",
            objective_name,
            self.current_position_pulses,
            target_pulses,
            self._backlash_pulses,
        )

        try:
            # Backlash compensation: overshoot below the target first, then approach it
            # from below, so the final approach direction is the same for every slot
            # change and gear backlash cancels out. comp=0 moves directly.
            if self._backlash_pulses > 0:
                self._run_absolute_move(target_pulses - self._backlash_pulses, timeout_s)
            self._run_absolute_move(target_pulses, timeout_s)
        finally:
            self._deenergize()
        logger.info(
            "Rotated to %s: target=%d, actual=%d",
            objective_name,
            target_pulses,
            self.current_position_pulses,
        )

    def _run_absolute_move(self, target_pulses: int, timeout_s: float) -> None:
        self._write_control(CW_DISABLE)
        self._write_holding(REG_RUN_MODE, MODE_POSITION)
        # The register takes physical coordinates; the wait below compares logical
        # target against the logical position readback, so it stays un-negated.
        physical_target = -target_pulses if self._direction_inverted else target_pulses
        self._modbus.write_register_32bit(self._slave_id, REG_TARGET_POSITION, physical_target, signed=True)
        self._write_control(CW_STARTUP)
        self._write_control(CW_ENABLE)
        self._write_control(CW_RUN_ABSOLUTE)
        self._write_control(CW_TRIGGER_ABSOLUTE)
        self._wait_until_stopped(timeout_s, f"move to {target_pulses} pulses", target_pulses=target_pulses)

    # --- status polling ---

    def _read_status_snapshot(self) -> tuple:
        """One batched input-register read -> (status_word, position, alarm).

        A single FC 0x04 frame keeps the poll loop tight and the values consistent with
        each other (same block SingleMotor polls)."""
        vals = self._modbus.read_input_registers(self._slave_id, STATUS_BLOCK_START, STATUS_BLOCK_COUNT)
        position = (vals[_OFS_POSITION] << 16) | vals[_OFS_POSITION + 1]
        if position >= 0x80000000:
            position -= 0x100000000
        if self._direction_inverted:
            position = -position
        return vals[_OFS_STATUS_WORD], position, vals[_OFS_ALARM]

    @staticmethod
    def _check_alarm(alarm: int, what: str) -> None:
        # Fail fast: an alarm (undervoltage etc.) interrupts motion, so waiting for
        # the timeout would only hide the cause.
        if alarm != 0:
            raise RuntimeError(f"Drive alarm 0x{alarm:04X} during {what}")

    def _hold_position_clamp(self) -> None:
        """Re-enable to OPERATION_ENABLED in position mode without a trigger bit: no
        motion results, but only 0x0F applies holding current — this clamps the
        turret at home against external disturbance."""
        self._write_holding(REG_RUN_MODE, MODE_POSITION)
        self._write_control(CW_STARTUP)
        self._write_control(CW_ENABLE)
        self._write_control(CW_RUN_ABSOLUTE)

    def _retract_z_if_possible(self) -> Optional[float]:
        return _retract_z_if_possible(self._stage)

    def _restore_z_if_captured(self, captured_z: Optional[float]) -> None:
        _restore_z_if_captured(self._stage, captured_z)

    def _calibrate_one(self, addr: int, expected: int, label: str, **kwargs) -> bool:
        return calibrate_register(self._modbus, self._slave_id, addr, expected, label, **kwargs)[2]

    def _calibrate_init_params(self) -> bool:
        """Bring every factory parameter (INIT_PARAMS plus this machine's homing rows) in
        line; return whether a write happened (i.e. whether the set should be persisted
        to EEPROM)."""
        changed = False
        for addr, expected, label, kwargs in INIT_PARAMS:
            changed = self._calibrate_one(addr, expected, label, **kwargs) or changed
        # The per-machine rows come from the .ini and win over whatever the drive carried (a
        # polarity or method set on the drive by another tool is overwritten and persisted),
        # so a rewrite is said out loud rather than buried in the per-register INFO lines.
        rows = homing_params(direction_inverted=self._direction_inverted, di_invert=self._di_invert)
        stale = False
        for addr, expected, label, kwargs in rows:
            current, desired, _ = calibrate_register(
                self._modbus, self._slave_id, addr, expected, label, write=False, **kwargs
            )
            stale = stale or current != desired
        if stale:
            # The counter was planted under the setup about to be replaced. The mark goes on the
            # drive first, and not best-effort: a process that exits between the rewrite and the
            # homing leaves a drive whose registers match, so only the mark tells the next
            # --skip-init start to home.
            self._write_control(CW_DISABLE)
            self._write_holding(REG_RUN_MODE, MODE_HOMING)
        rewritten = []
        for addr, expected, label, kwargs in rows:
            if self._calibrate_one(addr, expected, label, **kwargs):
                rewritten.append(label)
        if rewritten:
            changed = True
            self._homing_setup_rewritten = True
            logger.warning(
                "Turret drive homing setup rewritten from the machine .ini and persisted: %s "
                "(OBJECTIVE_TURRET_DIRECTION_INVERTED / OBJECTIVE_TURRET_DI_INVERT decide the method and polarity)",
                ", ".join(rewritten),
            )
        return changed

    def _write_control(self, value: int) -> None:
        self._modbus.write_register(self._slave_id, REG_CONTROL_WORD, value)

    def _deenergize(self) -> None:
        """Remove holding current so the motor idles cold. The turret holds its slot
        mechanically and the controller retains its position counter while powered.

        Best-effort: this runs from finally blocks after a move/home, so a failed disable
        must not replace the real timeout/fault that triggered the cleanup.
        """
        try:
            self._write_control(CW_DISABLE)
        except Exception as exc:
            logger.warning("Failed to de-energize turret motor: %s", exc)

    def _write_holding(self, address: int, value: int) -> None:
        self._modbus.write_register(self._slave_id, address, value)

    @staticmethod
    def _check_fault(status_word: int) -> None:
        if status_word & STATUS_BIT_FAULT:
            raise RuntimeError(f"Motor reported fault (status word=0x{status_word:04X})")

    def _wait_until_stopped(
        self,
        timeout_s: float,
        what: str,
        target_pulses: Optional[int] = None,
        max_travel_pulses: Optional[int] = None,
        idle_from_pulses: Optional[int] = None,
    ) -> int:
        """Poll the status snapshot until the drive is idle; return the position read then.

        No leading sleep: seen_running gates the stall check and, with MOVE_START_GRACE_S,
        the completion verdict, so polling can begin before the motor asserts RUNNING. A
        fault bit or an alarm code raises at once. With `target_pulses`, idle only counts
        inside POSITION_TOLERANCE_PULSES of it, and an idle drive that was seen running
        but is not there has stopped short. With `max_travel_pulses`, a leg of the motion
        that has travelled further than that, added up poll by poll, raises (a homing search
        that never finds the switch; see HOMING_MAX_TRAVEL for the legs). With `idle_from_pulses`
        (a homing, which has no target to be at; the counter read before the trigger), a drive
        that stayed idle through the start grace without ever showing RUNNING and with its
        counter still there did not start: that raises instead of counting as done. A creep too
        short to be seen running still re-bases the counter, so it is not taken for that."""
        started = time.monotonic()
        deadline = started + timeout_s
        seen_running = False
        last_pos: Optional[int] = None
        last_read = started
        travelled = 0
        search_speed_pps = HOMING_SEARCH_SPEED * self._microstep
        while time.monotonic() < deadline:
            status, pos, alarm = self._read_status_snapshot()
            self._check_fault(status)
            self._check_alarm(alarm, what)
            # The drive re-bases its counter at the switch once the search reaches it (see
            # HOMING_EDGE_COUNTER_MAX): a jump between two polls is that re-base, not travel, and
            # what follows is the return leg, bounded on its own. A runaway search never re-bases
            # and adds up past a revolution.
            # Only a change larger than the search could have travelled since the last good read
            # is one (see HOMING_TRAVEL_SPEED_MARGIN: a late read looks like a jump too).
            now = time.monotonic()
            if last_pos is not None:
                delta = abs(pos - last_pos)
                reachable = search_speed_pps * (now - last_read) * HOMING_TRAVEL_SPEED_MARGIN
                rebased = delta >= HOMING_REBASE_JUMP_PULSES and delta > reachable
                travelled = 0 if rebased else travelled + delta
            last_pos = pos
            last_read = now
            if max_travel_pulses is not None and travelled > max_travel_pulses:
                raise RuntimeError(
                    f"The {what} found no sensor within one revolution ({travelled} pulses travelled): "
                    "direction, wiring or switch polarity?"
                )
            at_target = target_pulses is None or abs(last_pos - target_pulses) <= POSITION_TOLERANCE_PULSES

            if status & STATUS_BIT_RUNNING:
                seen_running = True
            elif at_target and (seen_running or time.monotonic() - started >= MOVE_START_GRACE_S):
                if idle_from_pulses is not None and not seen_running and last_pos == idle_from_pulses:
                    raise RuntimeError(
                        f"The drive did not start the {what}: idle for {MOVE_START_GRACE_S} s with the counter "
                        f"unchanged at {last_pos} pulses (run mode / homing registers?)"
                    )
                return last_pos  # idle at the target, and not just a pre-RUNNING idle frame
            elif seen_running and not at_target:
                raise RuntimeError(
                    f"Motor stopped at {last_pos} pulses, target {target_pulses} "
                    f"(tolerance ±{POSITION_TOLERANCE_PULSES})"
                )
            time.sleep(POLL_INTERVAL_S)
        raise TimeoutError(
            f"Timed out after {timeout_s:.1f}s waiting for the {what} to finish (last position={last_pos})"
        )
