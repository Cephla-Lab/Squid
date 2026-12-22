"""Tests for ObjectiveTurret4PosControllerSimulation (no hardware required)."""

from __future__ import annotations

import pytest

import control._def
import control.objective_turret_controller as otc
from control.modbus_rtu import ModbusError
from control._def import OBJECTIVE_TURRET_POSITIONS, OBJECTIVE_RETRACTED_POS_MM
from control.objective_turret_controller import (
    ObjectiveTurret4PosController,
    ObjectiveTurret4PosControllerSimulation,
    CW_DISABLE,
    CW_ENABLE,
    CW_STARTUP,
    CW_RUN_ABSOLUTE,
    DI1_FUNCTION_ORIGIN_SWITCH,
    EXPECTED_CURRENT_OVERLOAD,
    EXPECTED_CURRENT_RUN,
    EXPECTED_MAX_SPEED,
    EXPECTED_MIN_SPEED,
    HOMING_FINE_ACCEL,
    HOMING_SWEEP_SPEED,
    MICROSTEP_REG_VALUE,
    MODE_SPEED,
    REG_ACCEL,
    REG_CONTROL_WORD,
    REG_CURRENT_OVERLOAD,
    REG_CURRENT_POSITION,
    REG_CURRENT_RUN,
    REG_DIRECTION,
    REG_DI_FUNCTION,
    REG_MAX_SPEED,
    REG_MICROSTEP,
    REG_MIN_SPEED,
    REG_RUN_MODE,
    REG_SAVE_PARAMS,
    REG_SET_ZERO,
    REG_TARGET_POSITION,
    REG_TARGET_SPEED,
    SAVE_PARAMS_MAGIC,
    SET_ZERO_MAGIC,
    STATUS_BIT_RUNNING,
    CW_TRIGGER_ABSOLUTE,
    CW_TRIGGER_RELATIVE,
)


class FakeStage:
    """Records move_z_to calls and reports a preset Z position."""

    def __init__(self, z_mm: float = 3.5):
        self._z_mm = z_mm
        self.z_moves: list[float] = []

    def move_z_to(self, abs_mm: float, blocking: bool = True):
        self.z_moves.append(abs_mm)
        self._z_mm = abs_mm

    def get_pos(self):
        class _Pos:
            pass

        p = _Pos()
        p.z_mm = self._z_mm
        return p


def _make_sim(stage=None):
    return ObjectiveTurret4PosControllerSimulation(
        serial_number="SIM-001",
        positions=OBJECTIVE_TURRET_POSITIONS,
        stage=stage,
    )


def test_init_opens_controller():
    sim = _make_sim()
    assert sim.is_open
    assert sim.current_objective is None
    sim.close()


def test_home_clears_current_objective():
    sim = _make_sim()
    sim.move_to_objective("10x")
    sim.home()
    assert sim.current_objective is None
    sim.close()


@pytest.mark.parametrize("name", list(OBJECTIVE_TURRET_POSITIONS))
def test_move_to_each_known_objective(name):
    sim = _make_sim()
    sim.move_to_objective(name)
    assert sim.current_objective == name
    sim.close()


def test_move_unknown_objective_raises_key_error():
    sim = _make_sim()
    with pytest.raises(KeyError):
        sim.move_to_objective("1000x")
    sim.close()


def test_clear_alarm_is_callable():
    sim = _make_sim()
    sim.clear_alarm()
    assert sim.is_open
    sim.close()


def test_enable_is_callable():
    sim = _make_sim()
    sim.enable()
    assert sim.is_open
    sim.close()


def test_operations_after_close_raise():
    sim = _make_sim()
    sim.close()
    with pytest.raises(RuntimeError):
        sim.home()
    with pytest.raises(RuntimeError):
        sim.move_to_objective("10x")
    with pytest.raises(RuntimeError):
        sim.clear_alarm()
    with pytest.raises(RuntimeError):
        sim.enable()


def test_close_is_idempotent():
    sim = _make_sim()
    sim.close()
    sim.close()
    assert not sim.is_open


def test_context_manager_closes_on_exit():
    with _make_sim() as sim:
        sim.move_to_objective("20x")
        assert sim.is_open
    assert not sim.is_open


def test_move_to_objective_retracts_and_restores_z(monkeypatch):
    monkeypatch.setattr(control._def, "HOMING_ENABLED_Z", True)
    stage = FakeStage(z_mm=3.5)
    sim = _make_sim(stage=stage)

    sim.move_to_objective("40x")

    # First switch: retract to OBJECTIVE_RETRACTED_POS_MM, then restore captured z.
    assert stage.z_moves == [OBJECTIVE_RETRACTED_POS_MM, 3.5]
    assert sim.current_objective == "40x"

    # Second call with same objective: no-op (early exit), no new z motion.
    stage.z_moves.clear()
    sim.move_to_objective("40x")
    assert stage.z_moves == []

    sim.close()


def test_move_to_objective_skips_z_retract_when_no_stage(monkeypatch):
    monkeypatch.setattr(control._def, "HOMING_ENABLED_Z", True)
    sim = _make_sim(stage=None)
    sim.move_to_objective("10x")  # must not raise even without a stage
    assert sim.current_objective == "10x"
    sim.close()


def test_move_to_objective_skips_z_retract_when_homing_z_disabled(monkeypatch):
    monkeypatch.setattr(control._def, "HOMING_ENABLED_Z", False)
    stage = FakeStage(z_mm=3.5)
    sim = _make_sim(stage=stage)
    sim.move_to_objective("10x")
    assert stage.z_moves == []  # retract is gated on HOMING_ENABLED_Z
    assert sim.current_objective == "10x"
    sim.close()


def test_move_between_aliased_objectives_skips_z_retract(monkeypatch):
    monkeypatch.setattr(control._def, "HOMING_ENABLED_Z", True)
    stage = FakeStage(z_mm=3.5)
    sim = ObjectiveTurret4PosControllerSimulation(
        serial_number="SIM-001",
        positions={"4x_A": 1, "4x_B": 1, "10x": 2},
        stage=stage,
    )

    sim.move_to_objective("4x_A")
    assert stage.z_moves == [OBJECTIVE_RETRACTED_POS_MM, 3.5]
    stage.z_moves.clear()

    # Switching to a different name that maps to the same physical
    # position updates the tracked objective but skips the Z dance.
    sim.move_to_objective("4x_B")
    assert stage.z_moves == []
    assert sim.current_objective == "4x_B"

    sim.close()


def test_move_to_objective_skips_restore_when_restore_z_false(monkeypatch):
    # At startup Z was just homed to 0 (below the working floor), so the turret
    # retracts and rotates but must NOT restore Z; the cached-Z restore handles it.
    monkeypatch.setattr(control._def, "HOMING_ENABLED_Z", True)
    stage = FakeStage(z_mm=3.5)
    sim = _make_sim(stage=stage)

    sim.move_to_objective("40x", restore_z=False)

    # Retract happened; the restore back to the captured Z did not.
    assert stage.z_moves == [OBJECTIVE_RETRACTED_POS_MM]
    assert sim.current_objective == "40x"
    sim.close()


class _FakeModbus:
    """Minimal ModbusRTUClient stand-in that records register writes.

    Reads return values that drive the controller's wait loops straight to a
    completed/idle state; writes are recorded so tests can assert the control-word
    sequence (in particular, that the motor ends de-energized).
    """

    def __init__(self):
        self.connected = False
        self.writes = []  # (address, value) in order
        self._position = 0
        self.microstep_raw = MICROSTEP_REG_VALUE  # register value 4 -> 16 microsteps
        # Scripted values consumed one per status-snapshot read; the last value repeats.
        self.di_script = []
        self._di = 0
        self.status_script = []
        self._status = None  # None until a status_script value has been consumed
        # Unscripted status behaves like the drive: RUNNING for one read after a move trigger.
        self._running_reads = 0
        # Optional deterministic clock (any object with a `now` attribute) advanced by
        # `snapshot_read_s` on every status-snapshot read.
        self.clock = None
        self.snapshot_read_s = 0.0

    def connect(self, port=None, baudrate=None):
        self.connected = True

    def disconnect(self):
        self.connected = False

    @property
    def is_connected(self):
        return self.connected

    def read_register(self, slave_id, address):
        return self.microstep_raw if address == REG_MICROSTEP else 0

    def read_register_32bit(self, slave_id, address, signed=False):
        return 0

    def read_input_register_32bit(self, slave_id, address, signed=False):
        return self._position if address == REG_CURRENT_POSITION else 0

    def _next_status_word(self):
        if self.status_script:
            self._status = self.status_script.pop(0)
        if self._status is not None:
            return self._status
        if self._running_reads > 0:
            self._running_reads -= 1
            return STATUS_BIT_RUNNING
        return 0  # idle, no fault

    def read_input_registers(self, slave_id, address, count):
        # Status snapshot (homing loops and the move wait): DI level at offset 1, status
        # word at offset 8, and the commanded target as the live position at offsets 10..11
        # so the move-complete tolerance check passes as soon as RUNNING clears.
        if self.clock is not None:
            self.clock.now += self.snapshot_read_s
        if self.di_script:
            self._di = self.di_script.pop(0)
        vals = [0] * count
        vals[1] = self._di
        vals[8] = self._next_status_word()
        pos = self._position & 0xFFFFFFFF
        vals[10] = (pos >> 16) & 0xFFFF
        vals[11] = pos & 0xFFFF
        return vals

    def write_register(self, slave_id, address, value):
        self.writes.append((address, value))
        if address == REG_CONTROL_WORD and value in (CW_TRIGGER_ABSOLUTE, CW_TRIGGER_RELATIVE):
            self._running_reads = 1

    def write_register_32bit(self, slave_id, address, value, signed=False):
        self.writes.append((address, value))
        if address == REG_TARGET_POSITION:
            self._position = value

    def control_word_writes(self):
        return [value for (address, value) in self.writes if address == REG_CONTROL_WORD]

    def target_position_writes(self):
        return [value for (address, value) in self.writes if address == REG_TARGET_POSITION]


def _make_real_controller(monkeypatch, fake=None, stage=None, **controller_kwargs):
    fake = fake or _FakeModbus()
    monkeypatch.setattr(otc, "find_port", lambda serial_number: "FAKE_PORT")
    monkeypatch.setattr(otc, "ModbusRTUClient", lambda **kwargs: fake)
    controller = ObjectiveTurret4PosController(serial_number="SIM", stage=stage, **controller_kwargs)
    return controller, fake


def test_init_leaves_motor_deenergized(monkeypatch):
    controller, fake = _make_real_controller(monkeypatch)
    assert fake.control_word_writes()[-1] == CW_DISABLE
    controller.close()


def test_move_to_objective_deenergizes_when_idle(monkeypatch):
    controller, fake = _make_real_controller(monkeypatch)
    fake.writes.clear()
    controller.move_to_objective("40x")
    # The motor energizes to rotate but is de-energized once the move completes.
    assert fake.control_word_writes()[-1] == CW_DISABLE
    assert CW_ENABLE in fake.control_word_writes()  # it did energize to move
    controller.close()


def _fast_homing(monkeypatch):
    """Zero out the real-time settle/poll sleeps so homing tests run instantly."""
    monkeypatch.setattr(otc, "HOMING_SETTLE_MARGIN_S", 0.0)
    monkeypatch.setattr(otc, "HOMING_STOP_SETTLE_S", 0.0)
    monkeypatch.setattr(otc, "HOMING_POLL_S", 0.0)


def test_home_zeroes_at_edge_and_clamps(monkeypatch):
    controller, fake = _make_real_controller(monkeypatch)
    _fast_homing(monkeypatch)
    fake.writes.clear()
    # Snapshot sequence: already in the window (1) -> the unconditional backoff jog
    # carries it clear (0) -> first fine jog lands on the trigger edge (1).
    fake.di_script = [1, 0, 1]
    controller.home()
    # SET_ZERO twice: once at start (travel bound) and once at the trigger edge.
    assert [v for (a, v) in fake.writes if a == REG_SET_ZERO] == [SET_ZERO_MAGIC, SET_ZERO_MAGIC]
    # Ends clamped at home (position-mode 0x06/0x07/0x0F, no trigger), not de-energized.
    assert fake.control_word_writes()[-3:] == [CW_STARTUP, CW_ENABLE, CW_RUN_ABSOLUTE]
    assert controller.current_objective is None
    controller.close()


def test_home_sweeps_in_velocity_mode_when_off_sensor(monkeypatch):
    controller, fake = _make_real_controller(monkeypatch)
    _fast_homing(monkeypatch)
    fake.writes.clear()
    # Off the window (0) -> sweep polls miss then hit (0, 1) -> the backoff jog
    # carries it clear on the near side (0) -> fine jog hits the edge (1).
    fake.di_script = [0, 0, 1, 0, 1]
    controller.home()
    assert (REG_RUN_MODE, MODE_SPEED) in fake.writes
    assert (REG_DIRECTION, 0) in fake.writes  # sweep runs negative, toward the sensor
    assert (REG_TARGET_SPEED, HOMING_SWEEP_SPEED) in fake.writes
    controller.close()


def test_home_lowers_accel_for_fine_search_and_restores(monkeypatch):
    # The fine search runs at HOMING_FINE_ACCEL to soften the microstep approach to
    # the trigger edge; the original acceleration (fake reads 0) is restored after.
    controller, fake = _make_real_controller(monkeypatch)
    _fast_homing(monkeypatch)
    fake.writes.clear()
    fake.di_script = [1, 0, 1]
    controller.home()
    accel_writes = [v for (a, v) in fake.writes if a == REG_ACCEL]
    assert accel_writes == [HOMING_FINE_ACCEL, 0]
    controller.close()


def test_home_timeout_leaves_motor_deenergized(monkeypatch):
    controller, fake = _make_real_controller(monkeypatch)
    _fast_homing(monkeypatch)
    fake.di_script = [0]  # sensor never triggers; fake position never exceeds travel
    with pytest.raises(TimeoutError):
        controller.home(timeout_s=0.2)
    # Failure cleanup: stopped and de-energized, NOT left clamped.
    assert fake.control_word_writes()[-1] == CW_DISABLE
    controller.close()


# --- a turret only homes with Z retracted ---


def test_sim_home_retracts_z_and_leaves_it_there(monkeypatch):
    # Homing ends at the sensor reference, where no slot is in position: the focus height
    # of the objective that was selected must not be restored there.
    monkeypatch.setattr(control._def, "HOMING_ENABLED_Z", True)
    stage = FakeStage(z_mm=3.5)
    sim = _make_sim(stage=stage)
    sim.home()
    assert stage.z_moves == [OBJECTIVE_RETRACTED_POS_MM]
    sim.close()


def test_sim_reset_restores_z_only_after_the_rotation_back(monkeypatch):
    monkeypatch.setattr(control._def, "HOMING_ENABLED_Z", True)
    stage = FakeStage(z_mm=3.5)
    sim = _make_sim(stage=stage)
    sim.move_to_objective("10x")
    stage.z_moves.clear()
    sim.reset("10x")
    # One round trip: retract once, home, rotate (no restore of its own), restore once.
    assert stage.z_moves == [OBJECTIVE_RETRACTED_POS_MM, 3.5]
    assert sim.current_objective == "10x"
    stage.z_moves.clear()
    sim.reset(None)  # nothing selected: Z stays retracted
    assert stage.z_moves == [OBJECTIVE_RETRACTED_POS_MM]
    assert sim.current_objective is None
    sim.close()


@pytest.mark.parametrize("z_mm", [OBJECTIVE_RETRACTED_POS_MM, OBJECTIVE_RETRACTED_POS_MM + 0.00003, 0.0])
def test_home_sends_no_z_move_when_z_is_already_retracted(monkeypatch, z_mm):
    # Already at the retract position (within the microstep rounding of a position
    # readback) or below it (Z just homed to 0.0 at startup): no Z move at all. A move
    # from just above the retract position back onto it would be a move toward the Z
    # home switch, which the controller refuses right after a Z homing.
    monkeypatch.setattr(control._def, "HOMING_ENABLED_Z", True)
    stage = FakeStage(z_mm=z_mm)
    sim = _make_sim(stage=stage)
    sim.home()
    sim.move_to_objective("40x")
    assert stage.z_moves == []
    sim.close()


def test_sim_home_skips_z_without_a_stage_or_with_z_homing_disabled(monkeypatch):
    monkeypatch.setattr(control._def, "HOMING_ENABLED_Z", True)
    _make_sim(stage=None).home()  # must not raise
    monkeypatch.setattr(control._def, "HOMING_ENABLED_Z", False)
    stage = FakeStage(z_mm=3.5)
    sim = _make_sim(stage=stage)
    sim.home()
    assert stage.z_moves == []
    sim.close()


class _StageOnTheWire(FakeStage):
    """A FakeStage whose Z moves are also logged into the fake Modbus write list, so the
    order of Z moves and drive writes can be asserted."""

    def __init__(self, fake, z_mm):
        super().__init__(z_mm)
        self._fake = fake

    def move_z_to(self, abs_mm: float, blocking: bool = True):
        super().move_z_to(abs_mm, blocking)
        self._fake.writes.append(("Z", abs_mm))


def test_home_retracts_z_before_touching_the_drive_and_leaves_it_retracted(monkeypatch):
    monkeypatch.setattr(control._def, "HOMING_ENABLED_Z", True)
    fake = _FakeModbus()
    stage = _StageOnTheWire(fake, z_mm=3.5)
    controller, fake = _make_real_controller(monkeypatch, fake=fake, stage=stage)
    _fast_homing(monkeypatch)
    fake.writes.clear()
    fake.di_script = [1, 0, 1]
    controller.home()
    assert fake.writes[0] == ("Z", OBJECTIVE_RETRACTED_POS_MM)  # before the first register write
    assert fake.control_word_writes()[-3:] == [CW_STARTUP, CW_ENABLE, CW_RUN_ABSOLUTE]  # ends clamped at home
    assert stage.z_moves == [OBJECTIVE_RETRACTED_POS_MM]  # and Z is still retracted there
    controller.close()


def test_reset_restores_z_only_after_the_rotation_back(monkeypatch):
    # The operator's reset: Z comes back once, after the selected objective is back in
    # position - never at the sensor reference, where a longer objective may stand.
    monkeypatch.setattr(control._def, "HOMING_ENABLED_Z", True)
    fake = _FakeModbus()
    stage = _StageOnTheWire(fake, z_mm=3.5)
    controller, fake = _make_real_controller(monkeypatch, fake=fake, stage=stage)
    _fast_homing(monkeypatch)
    controller.move_to_objective("10x")
    fake.writes.clear()
    stage.z_moves.clear()
    fake.di_script = [1, 0, 1]
    controller.reset("10x")
    assert fake.writes[0] == ("Z", OBJECTIVE_RETRACTED_POS_MM)
    assert fake.writes[-1] == ("Z", 3.5)
    # The restore comes after the rotation's target write, which comes after the homing's SET_ZERO.
    i_zero = max(i for i, w in enumerate(fake.writes) if w == (REG_SET_ZERO, SET_ZERO_MAGIC))
    i_rotate = max(i for i, w in enumerate(fake.writes) if w[0] == REG_TARGET_POSITION)
    assert i_zero < i_rotate < len(fake.writes) - 1
    assert stage.z_moves == [OBJECTIVE_RETRACTED_POS_MM, 3.5]
    assert controller.current_objective == "10x"
    controller.close()


def test_home_failure_leaves_z_retracted(monkeypatch):
    # The turret's position is unknown after a failed homing: Z must not come back to the sample.
    monkeypatch.setattr(control._def, "HOMING_ENABLED_Z", True)
    stage = FakeStage(z_mm=3.5)
    controller, fake = _make_real_controller(monkeypatch, stage=stage)
    _fast_homing(monkeypatch)
    fake.di_script = [0]
    with pytest.raises(TimeoutError):
        controller.home(timeout_s=0.2)
    assert stage.z_moves == [OBJECTIVE_RETRACTED_POS_MM]
    controller.close()


def test_a_failed_rotation_leaves_z_retracted_and_no_objective_current(monkeypatch):
    # A rotation that times out or faults can leave the turret between slots, or with another
    # objective under the axis: Z must not come back to the focus height, and the objective that
    # was selected before is no longer where the turret is.
    monkeypatch.setattr(control._def, "HOMING_ENABLED_Z", True)
    stage = FakeStage(z_mm=3.5)
    controller, fake = _make_real_controller(monkeypatch, stage=stage)
    controller.move_to_objective("10x")
    assert stage.z_moves == [OBJECTIVE_RETRACTED_POS_MM, 3.5]
    stage.z_moves.clear()

    def failing_rotation(objective_name, timeout_s):
        raise TimeoutError("turret did not reach the slot")

    monkeypatch.setattr(controller, "_rotate_to", failing_rotation)
    with pytest.raises(TimeoutError):
        controller.move_to_objective("20x")
    assert stage.z_moves == [OBJECTIVE_RETRACTED_POS_MM]  # retracted, not restored
    assert controller.current_objective is None

    # Selecting the objective it came from must rotate, not return as "already there".
    monkeypatch.undo()
    monkeypatch.setattr(control._def, "HOMING_ENABLED_Z", True)
    fake.writes.clear()
    controller.move_to_objective("10x")
    assert any(address == REG_TARGET_POSITION for (address, _) in fake.writes)
    assert controller.current_objective == "10x"
    controller.close()


def test_an_unknown_objective_name_moves_nothing(monkeypatch):
    # The name is resolved before Z retracts or the selection clears: the turret has not turned,
    # so Z stays at the focus height and the current objective stays current.
    monkeypatch.setattr(control._def, "HOMING_ENABLED_Z", True)
    stage = FakeStage(z_mm=3.5)
    controller, fake = _make_real_controller(monkeypatch, stage=stage)
    controller.move_to_objective("10x")
    stage.z_moves.clear()
    fake.writes.clear()
    with pytest.raises(KeyError):
        controller.move_to_objective("no such objective")
    assert stage.z_moves == []
    assert fake.writes == []
    assert controller.current_objective == "10x"
    controller.close()


@pytest.mark.parametrize("second", ["reset", "home", "move_to_objective"])
def test_a_second_turret_operation_is_refused_while_one_runs(monkeypatch, second):
    # The GUI runs an objective change on a worker thread and stays live, so a reset can arrive
    # mid-rotation. Two operations would interleave drive commands and both move Z.
    import threading

    controller, fake = _make_real_controller(monkeypatch)
    in_rotation, release = threading.Event(), threading.Event()
    real_rotate = controller._rotate_to

    def slow_rotation(objective_name, timeout_s):
        in_rotation.set()
        assert release.wait(5)
        real_rotate(objective_name, timeout_s)

    monkeypatch.setattr(controller, "_rotate_to", slow_rotation)
    worker = threading.Thread(target=controller.move_to_objective, args=("10x",))
    worker.start()
    assert in_rotation.wait(5)
    writes_before = list(fake.writes)
    args = {"reset": ("10x",), "home": (), "move_to_objective": ("20x",)}[second]
    with pytest.raises(otc.TurretBusyError):
        getattr(controller, second)(*args)
    assert fake.writes == writes_before  # the refused call sent nothing to the drive
    release.set()
    worker.join(5)
    assert controller.current_objective == "10x"
    controller.close()


def test_reset_may_home_and_rotate_within_its_own_claim(monkeypatch):
    # reset() calls home() and move_to_objective() on the same thread: the claim is re-entrant.
    sim = _make_sim()
    sim.reset("10x")
    assert sim.current_objective == "10x"
    sim.home()  # and it is released afterwards
    sim.close()


class _RestoreRejectingModbus(_FakeModbus):
    """Once armed, accepts the temporary homing max-speed write (60) but rejects restoring the original (0)."""

    reject_restore = False

    def write_register_32bit(self, slave_id, address, value, signed=False):
        if self.reject_restore and address == REG_MAX_SPEED and value != otc.HOMING_JOG_SPEED:
            raise ModbusError("write rejected")
        super().write_register_32bit(slave_id, address, value, signed)


def test_home_raises_when_parameter_restore_fails_after_a_successful_run(monkeypatch):
    # Silently returning would leave every later move at homing speed / acceleration.
    controller, fake = _make_real_controller(monkeypatch, fake=_RestoreRejectingModbus())
    fake.reject_restore = True
    fake.writes.clear()
    _fast_homing(monkeypatch)
    fake.di_script = [1, 0, 1]
    with pytest.raises(RuntimeError, match="restore"):
        controller.home()
    assert fake.control_word_writes()[-1] == CW_DISABLE  # not clamped
    assert [v for (a, v) in fake.writes if a == REG_ACCEL] == [HOMING_FINE_ACCEL, 0]  # accel restore still attempted
    controller.close()


def test_home_failure_is_not_masked_by_a_failing_restore(monkeypatch):
    controller, fake = _make_real_controller(monkeypatch, fake=_RestoreRejectingModbus())
    fake.reject_restore = True
    _fast_homing(monkeypatch)
    fake.di_script = [0]  # sensor never triggers
    with pytest.raises(TimeoutError):
        controller.home(timeout_s=0.2)
    assert fake.control_word_writes()[-1] == CW_DISABLE
    controller.close()


class _FakeTime:
    """Deterministic stand-in for the controller module's `time`: sleep advances the clock."""

    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        assert seconds >= 0, f"negative sleep {seconds}"
        self.sleeps.append(seconds)
        self.now += seconds


def _deterministic_clock(monkeypatch):
    """Install a fake clock on the controller module; call before constructing the controller."""
    clock = _FakeTime()
    monkeypatch.setattr(otc, "time", clock)
    return clock


def test_sweep_polls_on_a_fixed_period_with_the_read_inside_it(monkeypatch):
    # A full HOMING_POLL_S gap *after* each read would double the detection lag (see HOMING_POLL_S).
    clock = _deterministic_clock(monkeypatch)
    controller, fake = _make_real_controller(monkeypatch)
    monkeypatch.setattr(otc, "HOMING_SETTLE_MARGIN_S", 0.0)
    fake.clock = clock
    fake.snapshot_read_s = 0.015  # each snapshot read eats 15 ms of the 20 ms period
    # off sensor -> three sweep misses -> hit -> backoff jog clears -> fine jog hits the edge
    fake.di_script = [0, 0, 0, 0, 1, 0, 1]
    controller.home()
    remainder = otc.HOMING_POLL_S - fake.snapshot_read_s
    assert len([s for s in clock.sleeps if abs(s - remainder) < 1e-9]) == 3  # one per missed poll
    assert not [s for s in clock.sleeps if abs(s - otc.HOMING_POLL_S) < 1e-9]  # never a full-period gap
    controller.close()


def test_sweep_polls_back_to_back_when_the_read_outlasts_the_period(monkeypatch):
    clock = _deterministic_clock(monkeypatch)
    controller, fake = _make_real_controller(monkeypatch)
    monkeypatch.setattr(otc, "HOMING_SETTLE_MARGIN_S", 0.0)
    fake.clock = clock
    fake.snapshot_read_s = 0.03  # slower than the period: poll again immediately
    fake.di_script = [0, 0, 0, 0, 1, 0, 1]
    controller.home()
    assert clock.sleeps.count(0.0) == 3  # the three misses; _FakeTime rejects negative sleeps
    assert not [s for s in clock.sleeps if abs(s - otc.HOMING_POLL_S) < 1e-9]
    controller.close()


def test_move_wait_holds_the_idle_verdict_until_running_seen_or_grace(monkeypatch):
    # Idle-at-target before RUNNING was ever seen must not end the move early (see MOVE_START_GRACE_S).
    clock = _deterministic_clock(monkeypatch)
    controller, fake = _make_real_controller(monkeypatch)
    fake.status_script = [0]  # never reports RUNNING; position tracks the target
    controller.move_to_objective("10x")
    assert clock.now >= otc.MOVE_START_GRACE_S
    assert fake.control_word_writes()[-1] == CW_DISABLE
    controller.close()


def test_move_wait_returns_as_soon_as_running_clears(monkeypatch):
    clock = _deterministic_clock(monkeypatch)
    controller, fake = _make_real_controller(monkeypatch)
    fake.status_script = [STATUS_BIT_RUNNING, 0]
    controller.move_to_objective("10x")
    assert clock.now < otc.MOVE_START_GRACE_S
    controller.close()


def test_move_wait_raises_when_the_motor_stops_short(monkeypatch):
    class _StalledModbus(_FakeModbus):
        def write_register_32bit(self, slave_id, address, value, signed=False):
            self.writes.append((address, value))  # the position counter never follows the target

    _deterministic_clock(monkeypatch)
    controller, fake = _make_real_controller(monkeypatch, fake=_StalledModbus())
    fake.status_script = [STATUS_BIT_RUNNING, 0]
    with pytest.raises(RuntimeError, match="stopped at"):
        controller.move_to_objective("10x")
    assert fake.control_word_writes()[-1] == CW_DISABLE
    controller.close()


def test_init_calibrates_factory_params(monkeypatch):
    # Fake reads return 0 for every parameter, so init must write the full factory
    # set (SingleMotor 2026-07-24/25 acceptance values) and persist it.
    controller, fake = _make_real_controller(monkeypatch)
    writes = fake.writes
    # min_speed must be written before max_speed: the firmware rejects a max-speed
    # write below the current min speed.
    assert writes.index((REG_MIN_SPEED, EXPECTED_MIN_SPEED)) < writes.index((REG_MAX_SPEED, EXPECTED_MAX_SPEED))
    assert (REG_CURRENT_RUN, EXPECTED_CURRENT_RUN) in writes
    assert (REG_CURRENT_OVERLOAD, EXPECTED_CURRENT_OVERLOAD) in writes
    # DI1 must be "origin switch" — a limit-mapped homing sensor faults FF0E.
    assert (REG_DI_FUNCTION, DI1_FUNCTION_ORIGIN_SWITCH) in writes
    # Direction is RAM-only: written after the EEPROM save so it is not persisted.
    assert writes.index((REG_SAVE_PARAMS, SAVE_PARAMS_MAGIC)) < writes.index((REG_DIRECTION, 1))
    controller.close()


def test_init_microstep_mismatch_raises_without_writing(monkeypatch):
    # The register reads back the pending value, so a corrective write would let
    # the next start pass this check on the wrong active scale: raise, never write.
    fake = _FakeModbus()
    fake.microstep_raw = 7
    monkeypatch.setattr(otc, "find_port", lambda serial_number: "FAKE_PORT")
    monkeypatch.setattr(otc, "ModbusRTUClient", lambda **kwargs: fake)
    with pytest.raises(RuntimeError, match="[Pp]ower-cycle"):
        ObjectiveTurret4PosController(serial_number="SIM", stage=None)
    assert not any(addr == REG_MICROSTEP for (addr, _) in fake.writes)
    assert not any(addr == REG_SAVE_PARAMS for (addr, _) in fake.writes)


def test_deenergize_is_best_effort(monkeypatch):
    # _deenergize() runs from finally blocks after a move/home, so a failed disable
    # write must not raise and mask the real timeout/fault that triggered the cleanup.
    controller, fake = _make_real_controller(monkeypatch)

    def failing_write(slave_id, address, value):
        if address == REG_CONTROL_WORD:
            raise IOError("modbus link down")
        fake.writes.append((address, value))

    monkeypatch.setattr(fake, "write_register", failing_write)
    controller._deenergize()  # must not raise despite the failing control-word write
    controller.close()


@pytest.mark.parametrize("offset", [0, 37, -30], ids=["default", "positive", "negative"])
def test_move_targets_apply_offset(monkeypatch, offset):
    # Every slot N targets (N-1)*pulses_per_position + offset. offset=0 proves default
    # behavior is unchanged; the negative case drives slot 1 to a negative absolute
    # target, exercising the signed 32-bit write and the tolerance check.
    controller, fake = _make_real_controller(monkeypatch, offset_pulses=offset)
    pp = controller.pulses_per_position
    for name, index in OBJECTIVE_TURRET_POSITIONS.items():
        fake.writes.clear()
        controller.move_to_objective(name)
        assert fake.target_position_writes()[-1] == (index - 1) * pp + offset
    controller.close()


def test_offset_falls_back_to_def_when_not_passed(monkeypatch):
    # With no explicit kwarg, the controller picks up the per-machine _def value.
    monkeypatch.setattr(control._def, "OBJECTIVE_TURRET_OFFSET_PULSES", 25)
    controller, fake = _make_real_controller(monkeypatch)
    pp = controller.pulses_per_position
    fake.writes.clear()
    controller.move_to_objective("40x")  # slot index 4
    assert fake.target_position_writes()[-1] == 3 * pp + 25
    controller.close()


@pytest.mark.parametrize("bad_offset", [37.5, "30", True])
def test_non_int_offset_raises(monkeypatch, bad_offset):
    # .ini parsing can yield a float/str/bool; a non-int offset must fail fast at init
    # rather than deep in the signed Modbus write.
    monkeypatch.setattr(otc, "find_port", lambda serial_number: "FAKE_PORT")
    monkeypatch.setattr(otc, "ModbusRTUClient", lambda **kwargs: _FakeModbus())
    with pytest.raises(ValueError):
        ObjectiveTurret4PosController(serial_number="SIM", stage=None, offset_pulses=bad_offset)


def test_out_of_range_offset_raises(monkeypatch):
    # An offset beyond one slot (the 90-degree spacing) is a misconfiguration and must be
    # rejected. With the fake's microstep 4 -> 16 microsteps, pulses/position = 2200, so
    # 5000 is over one slot (but under a full rev) — it must still be rejected.
    monkeypatch.setattr(otc, "find_port", lambda serial_number: "FAKE_PORT")
    monkeypatch.setattr(otc, "ModbusRTUClient", lambda **kwargs: _FakeModbus())
    with pytest.raises(ValueError):
        ObjectiveTurret4PosController(serial_number="SIM", stage=None, offset_pulses=5_000)


# --- slot targets ---


def test_pulses_per_slot_is_2200():
    # Pin the derived value so an accidental edit to a mechanics constant fails
    # loudly. Slot targets are covered by test_move_targets_apply_offset.
    assert otc.PULSES_PER_SLOT == 2200


# --- backlash compensation ---


def test_backlash_moves_via_undershoot_then_target(monkeypatch):
    # comp > 0: pre-move to target-comp, then final approach from below.
    controller, fake = _make_real_controller(monkeypatch, backlash_deg=0.5)
    pp = controller.pulses_per_position
    comp = round(0.5 / 360 * 4 * pp)
    assert comp > 0
    fake.writes.clear()
    controller.move_to_objective("40x")  # slot 4 -> target 3*pp
    assert fake.target_position_writes() == [3 * pp - comp, 3 * pp]
    controller.close()


def test_zero_backlash_moves_directly(monkeypatch):
    controller, fake = _make_real_controller(monkeypatch, backlash_deg=0.0)
    pp = controller.pulses_per_position
    fake.writes.clear()
    controller.move_to_objective("10x")  # slot 2
    assert fake.target_position_writes() == [1 * pp]
    controller.close()


def test_backlash_falls_back_to_def_when_not_passed(monkeypatch):
    monkeypatch.setattr(control._def, "OBJECTIVE_TURRET_BACKLASH_DEG", 0.5)
    controller, fake = _make_real_controller(monkeypatch)
    pp = controller.pulses_per_position
    comp = round(0.5 / 360 * 4 * pp)
    fake.writes.clear()
    controller.move_to_objective("4x")  # slot 1 -> target 0
    assert fake.target_position_writes() == [-comp, 0]
    controller.close()


@pytest.mark.parametrize("bad_deg", [-0.1, 1.5, True, "0.5"], ids=["negative", "too-large", "bool", "str"])
def test_invalid_backlash_raises(monkeypatch, bad_deg):
    monkeypatch.setattr(otc, "find_port", lambda serial_number: "FAKE_PORT")
    monkeypatch.setattr(otc, "ModbusRTUClient", lambda **kwargs: _FakeModbus())
    with pytest.raises(ValueError):
        ObjectiveTurret4PosController(serial_number="SIM", stage=None, backlash_deg=bad_deg)


def test_sim_accepts_offset_and_backlash_kwargs():
    # Constructor parity: microscope.py builds one turret_kwargs dict for both twins.
    sim = ObjectiveTurret4PosControllerSimulation(
        serial_number="SIM-001",
        positions=OBJECTIVE_TURRET_POSITIONS,
        offset_pulses=42,
        backlash_deg=0.5,
    )
    assert sim.is_open
    sim.move_to_objective("20x")
    assert sim.current_objective == "20x"
    sim.close()


# --- direction inversion (opposite-phase motor models) ---


def test_inverted_move_writes_negated_target(monkeypatch):
    # Slot targets stay logical; only the register write is negated. The move still
    # completes because the position readback is flipped back symmetrically.
    # An explicit offset keeps the theoretical targets independent of any machine
    # .ini values loaded into _def.
    controller, fake = _make_real_controller(monkeypatch, direction_inverted=True, offset_pulses=0)
    pp = controller.pulses_per_position
    fake.writes.clear()
    controller.move_to_objective("20x")  # slot 3 -> logical target 2*pp
    assert fake.target_position_writes() == [-2 * pp]
    controller.close()


def test_inverted_backlash_order_preserved_logically(monkeypatch):
    # Undershoot-then-target stays expressed in logical coordinates; both writes
    # come out negated but the logical approach-from-below order is unchanged.
    controller, fake = _make_real_controller(monkeypatch, backlash_deg=0.5, direction_inverted=True, offset_pulses=0)
    pp = controller.pulses_per_position
    comp = round(0.5 / 360 * 4 * pp)
    fake.writes.clear()
    controller.move_to_objective("10x")  # slot 2 -> logical target 1*pp
    assert fake.target_position_writes() == [-(pp - comp), -pp]
    controller.close()


def test_inverted_position_readback_returns_logical(monkeypatch):
    controller, fake = _make_real_controller(monkeypatch, direction_inverted=True)
    fake._position = -1234  # physical counter
    assert controller.current_position_pulses == 1234
    controller.close()


def test_inverted_home_flips_sweep_and_fine_jog_direction_bits(monkeypatch):
    controller, fake = _make_real_controller(monkeypatch, direction_inverted=True)
    _fast_homing(monkeypatch)
    fake.writes.clear()
    # Off the window (0) -> sweep polls miss then hit (0, 1) -> the backoff jog
    # carries it clear on the near side (0) -> fine jog hits the edge (1).
    fake.di_script = [0, 0, 1, 0, 1]
    controller.home()
    assert (REG_RUN_MODE, MODE_SPEED) in fake.writes
    # Sweep is logical-negative -> physical bit 1; backoff +60 -> bit 0; fine jog
    # -2 -> bit 1.
    assert [v for (a, v) in fake.writes if a == REG_DIRECTION] == [1, 0, 1]
    controller.close()


def test_inverted_backoff_jog_flips_direction_keeps_magnitude(monkeypatch):
    controller, fake = _make_real_controller(monkeypatch, direction_inverted=True)
    _fast_homing(monkeypatch)
    fake.writes.clear()
    # In the window (1) -> the unconditional backoff jog releases it (0) -> fine jog
    # hits (1).
    fake.di_script = [1, 0, 1]
    controller.home()
    # Backoff +60 -> physical bit 0; fine -2 -> physical bit 1. The relative-move
    # register still only ever receives the positive magnitude.
    assert [v for (a, v) in fake.writes if a == REG_DIRECTION] == [0, 1]
    assert (otc.REG_TARGET_POSITION, otc.HOMING_BACKOFF_STEP) in fake.writes
    controller.close()


def test_inverted_init_expects_direction_zero(monkeypatch):
    # The fake reads 0 from the direction register; inverted expects 0, so init must
    # NOT issue the non-inverted corrective write of 1.
    controller, fake = _make_real_controller(monkeypatch, direction_inverted=True)
    assert (REG_DIRECTION, 1) not in fake.writes
    controller.close()


def test_direction_inverted_falls_back_to_def_when_not_passed(monkeypatch):
    monkeypatch.setattr(control._def, "OBJECTIVE_TURRET_DIRECTION_INVERTED", True)
    controller, fake = _make_real_controller(monkeypatch, offset_pulses=0)
    fake.writes.clear()
    controller.move_to_objective("40x")  # slot 4 -> logical target 3*pp
    assert fake.target_position_writes() == [-3 * controller.pulses_per_position]
    controller.close()


@pytest.mark.parametrize("bad_inverted", [1, "true", 0.0], ids=["int", "str", "float"])
def test_non_bool_direction_inverted_raises(monkeypatch, bad_inverted):
    # .ini parsing can yield an int/str; only a real boolean is accepted.
    monkeypatch.setattr(otc, "find_port", lambda serial_number: "FAKE_PORT")
    monkeypatch.setattr(otc, "ModbusRTUClient", lambda **kwargs: _FakeModbus())
    with pytest.raises(ValueError):
        ObjectiveTurret4PosController(serial_number="SIM", stage=None, direction_inverted=bad_inverted)


def test_default_not_inverted_keeps_current_behavior(monkeypatch):
    # Regression guard: with the default (False), targets, direction writes and
    # position readback are exactly the pre-inversion behavior.
    controller, fake = _make_real_controller(monkeypatch, offset_pulses=0)
    assert (REG_DIRECTION, 1) in fake.writes  # init still calibrates direction to 1
    pp = controller.pulses_per_position
    fake.writes.clear()
    controller.move_to_objective("20x")
    assert fake.target_position_writes() == [2 * pp]
    assert controller.current_position_pulses == fake._position
    controller.close()


def test_sim_accepts_direction_inverted_kwarg():
    sim = ObjectiveTurret4PosControllerSimulation(
        serial_number="SIM-001",
        positions=OBJECTIVE_TURRET_POSITIONS,
        direction_inverted=True,
    )
    assert sim.is_open
    sim.move_to_objective("10x")
    assert sim.current_objective == "10x"
    sim.close()


# --- DI polarity inversion (opposite-logic origin switches) ---
#
# With di_invert the raw DI level flips meaning: 1 = released, 0 = inside the
# sensor window (the exact inverse of the default logic). The scripts below are
# raw levels; the flipped verdicts drive the same state machine as the
# non-inverted homing tests.


def test_di_invert_home_from_inside_window_uses_inverted_levels(monkeypatch):
    # Raw [0, 1, 0] -> verdicts [1, 0, 1]: inside -> the backoff jog releases it ->
    # fine jog hits the edge. Same flow as the default-polarity case: no velocity
    # sweep, SET_ZERO at start and at the trigger edge, clamped at home.
    controller, fake = _make_real_controller(monkeypatch, di_invert=True, direction_inverted=False)
    _fast_homing(monkeypatch)
    fake.writes.clear()
    fake.di_script = [0, 1, 0]
    controller.home()
    assert (REG_RUN_MODE, MODE_SPEED) not in fake.writes
    assert [v for (a, v) in fake.writes if a == REG_SET_ZERO] == [SET_ZERO_MAGIC, SET_ZERO_MAGIC]
    assert fake.control_word_writes()[-3:] == [CW_STARTUP, CW_ENABLE, CW_RUN_ABSOLUTE]
    controller.close()


def test_di_invert_home_sweeps_when_released_level_high(monkeypatch):
    # Raw level 1 = released -> the sweep starts; the sweep direction bit stays the
    # same (logical negative, toward the sensor) — only the trigger verdict flips.
    controller, fake = _make_real_controller(monkeypatch, di_invert=True, direction_inverted=False)
    _fast_homing(monkeypatch)
    fake.writes.clear()
    # released -> sweep polls miss then trigger (0) -> the backoff jog releases it
    # (1) -> fine jog hits the edge (0).
    fake.di_script = [1, 1, 0, 1, 0]
    controller.home()
    assert (REG_RUN_MODE, MODE_SPEED) in fake.writes
    assert (REG_DIRECTION, 0) in fake.writes
    assert (REG_TARGET_SPEED, HOMING_SWEEP_SPEED) in fake.writes
    controller.close()


def test_di_invert_backoff_jog_direction_unchanged(monkeypatch):
    # Backoff still jogs positive (away from the sensor); the inversion applies to
    # the trigger verdict only, never to the jog direction.
    controller, fake = _make_real_controller(monkeypatch, di_invert=True, direction_inverted=False)
    _fast_homing(monkeypatch)
    fake.writes.clear()
    fake.di_script = [0, 1, 0]
    controller.home()
    assert (otc.REG_TARGET_POSITION, otc.HOMING_BACKOFF_STEP) in fake.writes
    controller.close()


def test_di_invert_falls_back_to_def_when_not_passed(monkeypatch):
    monkeypatch.setattr(control._def, "OBJECTIVE_TURRET_DI_INVERT", True)
    controller, fake = _make_real_controller(monkeypatch, direction_inverted=False)
    _fast_homing(monkeypatch)
    fake.writes.clear()
    fake.di_script = [0, 0, 1, 0]  # raw 0 = inside the window under inverted logic
    controller.home()
    assert (REG_RUN_MODE, MODE_SPEED) not in fake.writes  # inside-window path taken
    controller.close()


@pytest.mark.parametrize("bad_invert", [1, "true", 0.0], ids=["int", "str", "float"])
def test_non_bool_di_invert_raises(monkeypatch, bad_invert):
    # .ini parsing can yield an int/str; only a real boolean is accepted.
    monkeypatch.setattr(otc, "find_port", lambda serial_number: "FAKE_PORT")
    monkeypatch.setattr(otc, "ModbusRTUClient", lambda **kwargs: _FakeModbus())
    with pytest.raises(ValueError):
        ObjectiveTurret4PosController(serial_number="SIM", stage=None, direction_inverted=False, di_invert=bad_invert)


def test_sim_accepts_di_invert_kwarg():
    sim = ObjectiveTurret4PosControllerSimulation(
        serial_number="SIM-001",
        positions=OBJECTIVE_TURRET_POSITIONS,
        di_invert=True,
    )
    assert sim.is_open
    sim.move_to_objective("10x")
    assert sim.current_objective == "10x"
    sim.close()
