"""Tests for the simulated hardware sequencer behind SimSerial and FirmwareSimSerial.

Everything here goes through a real Microcontroller, so the same code path the microscope
uses is exercised: stage with SEQ_WRITE, seal with SEQ_COMMIT, SEQ_RUN, and watch the run
through the status bytes of the 10 ms packet.
"""

import threading
import time

import pytest

import control.sequencer_program as sp
import control.sequencer_sim as seq_sim
from control._def import CMD_EXECUTION_STATUS, CMD_SET, STARTUP_VERDICT_STATUS_BASE
from control.firmware_sim_serial import FirmwareSimSerial
from control.microcontroller import CommandAborted, Microcontroller, SimSerial

from tests.control.test_sequencer_program import minimal_program

# Every frame of these programs is milliseconds of simulated dwell; run the timeline far
# faster than real time so the suite stays quick.
TEST_SPEED_UP = 500.0

RUN_TIMEOUT_S = 20.0


@pytest.fixture(autouse=True)
def fast_timeline(monkeypatch):
    monkeypatch.setattr(seq_sim, "SPEED_UP_FACTOR", TEST_SPEED_UP)


@pytest.fixture(params=["SimSerial", "FirmwareSimSerial"])
def mcu(request):
    serial = SimSerial() if request.param == "SimSerial" else FirmwareSimSerial(strict=True)
    controller = Microcontroller(serial, reset_and_initialize=False)
    yield controller
    controller.close()


def sequencer_of(mcu):
    return mcu._serial.sequencer


class TriggerRecorder:
    """Stands in for the simulated camera: records every hardware trigger the MCU emits."""

    def __init__(self):
        self.lock = threading.Lock()
        self.camera_ids = []

    def __call__(self, camera_id):
        with self.lock:
            self.camera_ids.append(camera_id)

    @property
    def count(self):
        with self.lock:
            return len(self.camera_ids)


class BlockingTrigger(TriggerRecorder):
    """Holds the run thread inside its `hold_at`-th trigger callback (1-based) until `gate` is set.

    At the test speed-up a whole program runs in milliseconds, so a command meant to reach a run
    in flight would otherwise race the run's end. Holding the thread in the camera hook models a
    camera that is slow to take the trigger, without changing the sequencer's own timing.
    """

    def __init__(self, hold_at: int = 1):
        super().__init__()
        self.gate = threading.Event()
        self._hold_at = hold_at

    def __call__(self, camera_id):
        super().__call__(camera_id)
        with self.lock:
            hold = len(self.camera_ids) == self._hold_at
        if hold:
            self.gate.wait(RUN_TIMEOUT_S)


def two_camera_program(n_layers=4):
    """A one-channel piezo stack that triggers cameras 0 and 1 together."""
    loop = minimal_program().loop.replace(
        stack_axis_type=sp.StackAxisType.PIEZO, stack_axis_id=0, dz=100, n_layers=n_layers
    )
    camera = sp.SeqCameraSpec(trigger_mode=sp.TriggerMode.LEVEL, strobe_delay_us=300, readout_time_us=10000)
    return minimal_program(
        loop=loop,
        channels=(sp.SeqChannelSpec(exposure_us=5000, camera_mask=0b11, illum_ttl_mask=1),),
        cameras=(camera, camera),
    )


def stack_program(n_channels=2, n_layers=3, **loop_overrides):
    """A piezo stack with `n_channels` channels, all on camera 0."""
    loop = minimal_program().loop.replace(
        stack_axis_type=sp.StackAxisType.PIEZO,
        stack_axis_id=0,
        dz=100,
        n_layers=n_layers,
        **loop_overrides,
    )
    return minimal_program(
        loop=loop,
        channels=tuple(
            sp.SeqChannelSpec(exposure_us=5000, camera_mask=1, illum_ttl_mask=1 << i) for i in range(n_channels)
        ),
        cameras=(sp.SeqCameraSpec(trigger_mode=sp.TriggerMode.LEVEL, strobe_delay_us=300, readout_time_us=10000),),
    )


def _wait_until(predicate, what, timeout_s=RUN_TIMEOUT_S):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if predicate():
            return
        time.sleep(0.001)
    raise AssertionError(f"timed out waiting for {what}")


def _write_word(mcu, index, data):
    """A raw SEQ_WRITE, for staging bytes SequencerProgram.pack() would never produce."""
    cmd = bytearray(mcu.tx_buffer_length)
    cmd[1] = CMD_SET.SEQ_WRITE
    cmd[2] = index
    cmd[3:7] = data
    mcu.send_command(cmd)
    mcu.wait_till_operation_is_completed()


def _commit(mcu, length, crc):
    cmd = bytearray(mcu.tx_buffer_length)
    cmd[1] = CMD_SET.SEQ_COMMIT
    cmd[2] = (length >> 8) & 0xFF
    cmd[3] = length & 0xFF
    cmd[4] = (crc >> 8) & 0xFF
    cmd[5] = crc & 0xFF
    mcu.send_command(cmd)


def _stage_raw(mcu, staged: bytes):
    for index, data in sp.split_words(staged):
        _write_word(mcu, index, data)


class TestSequencerSupport:
    def test_the_simulator_answers_the_probe_like_sequencer_firmware(self, mcu):
        assert mcu.supports_hardware_sequencer()

    def test_status_is_hidden_until_the_sequencer_speaks(self, mcu):
        # Bytes 14..17 are theta until a sequencer command: the host must not decode a position.
        assert mcu.seq_status is None

    def test_status_shows_the_refused_probe_until_a_program_commits(self, mcu):
        mcu.supports_hardware_sequencer()
        assert mcu.seq_status.state == sp.SeqState.IDLE
        assert mcu.seq_status.error == sp.SeqError.BAD_PROGRAM
        assert mcu.seq_status.detail == sp.BAD_PROGRAM_LENGTH
        assert mcu.seq_status.frames_fired == 0

        mcu.seq_upload(stack_program())
        assert mcu.seq_status.state == sp.SeqState.IDLE
        assert mcu.seq_status.error == sp.SeqError.NONE

    def test_the_field_goes_back_to_theta_after_the_hold(self, mcu, monkeypatch):
        monkeypatch.setattr(seq_sim, "STATUS_HOLD_S", 0.05)
        mcu.supports_hardware_sequencer()
        _wait_until(lambda: not sequencer_of(mcu).owns_status_field(), "the status-field hold to expire")

        mcu._serial.theta = -4321
        mcu.turn_off_all_ports()
        mcu.wait_till_operation_is_completed()

        assert mcu.theta_pos == -4321
        assert mcu.seq_status.error == sp.SeqError.BAD_PROGRAM  # the last report is kept


class TestRun:
    def test_a_two_channel_three_layer_run_fires_six_frames(self, mcu):
        recorder = TriggerRecorder()
        sequencer_of(mcu).on_hardware_trigger = recorder

        mcu.seq_upload(stack_program(n_channels=2, n_layers=3))
        mcu.seq_run(0)
        mcu.wait_till_operation_is_completed(RUN_TIMEOUT_S)

        assert recorder.count == 6
        assert recorder.camera_ids == [0] * 6
        assert mcu.seq_status.frames_fired == 6
        assert mcu.seq_status.state == sp.SeqState.DONE
        assert mcu.seq_status.error == sp.SeqError.NONE

    def test_a_run_can_be_repeated_without_re_uploading(self, mcu):
        recorder = TriggerRecorder()
        sequencer_of(mcu).on_hardware_trigger = recorder

        mcu.seq_upload(stack_program(n_channels=1, n_layers=2))
        for _ in range(3):
            mcu.seq_run(0)
            mcu.wait_till_operation_is_completed(RUN_TIMEOUT_S)

        assert recorder.count == 6
        assert mcu.seq_status.frames_fired == 2  # per run, not cumulative

    def test_a_run_of_one_channel_fires_that_channels_layers_only(self, mcu):
        # SEQ_RUN channel selector: a Z FIRST stack is one such run per channel of the one uploaded program.
        recorder = TriggerRecorder()
        sequencer_of(mcu).on_hardware_trigger = recorder

        mcu.seq_upload(stack_program(n_channels=2, n_layers=3))
        mcu.seq_run(0, channel=1)
        mcu.wait_till_operation_is_completed(RUN_TIMEOUT_S)

        assert recorder.count == 3
        assert mcu.seq_status.frames_fired == 3
        assert mcu.seq_status.state == sp.SeqState.DONE
        assert mcu.seq_status.error == sp.SeqError.NONE

    def test_triggers_every_camera_in_the_mask(self, mcu):
        recorder = TriggerRecorder()
        sequencer_of(mcu).on_hardware_trigger = recorder
        program = minimal_program(
            channels=(sp.SeqChannelSpec(exposure_us=2000, camera_mask=0b11),),
            cameras=(
                sp.SeqCameraSpec(trigger_mode=sp.TriggerMode.LEVEL, readout_time_us=1000),
                sp.SeqCameraSpec(trigger_mode=sp.TriggerMode.LEVEL, readout_time_us=1000),
            ),
        )

        mcu.seq_upload(program)
        mcu.seq_run(0)
        mcu.wait_till_operation_is_completed(RUN_TIMEOUT_S)

        assert sorted(recorder.camera_ids) == [0, 1]
        # frames_fired counts exposure steps, not triggers (SeqEngine::schedule_exposures)
        assert mcu.seq_status.frames_fired == 1

    def test_the_run_stays_in_progress_until_it_finishes(self, mcu):
        recorder = BlockingTrigger()  # holds the run in flight while the host is asked
        sequencer_of(mcu).on_hardware_trigger = recorder
        mcu.seq_upload(stack_program(n_channels=2, n_layers=8))
        mcu.seq_run(0)
        _wait_until(lambda: recorder.count >= 1, "the run to start")
        assert mcu.is_busy()
        recorder.gate.set()
        mcu.wait_till_operation_is_completed(RUN_TIMEOUT_S)
        assert not mcu.is_busy()

    def test_a_flat_program_runs_its_channels_once_from_any_stack_start(self, mcu):
        recorder = TriggerRecorder()
        sequencer_of(mcu).on_hardware_trigger = recorder
        flat = stack_program(n_channels=2, n_layers=1)
        flat = flat.replace(
            loop=flat.loop.replace(
                stack_axis_type=sp.StackAxisType.NONE, stack_axis_id=sp.NONE_ID, dz=0, return_to_start=False
            )
        )

        mcu.seq_upload(flat)
        mcu.seq_run(70000)  # outside any piezo range: ignored for a flat program, not refused
        mcu.wait_till_operation_is_completed(RUN_TIMEOUT_S)

        assert recorder.count == 2 and recorder.camera_ids == [0, 0]
        assert mcu.seq_status.frames_fired == 2
        assert mcu.seq_status.state == sp.SeqState.DONE and mcu.seq_status.error == sp.SeqError.NONE


class TestRunRejections:
    def test_run_without_a_committed_program(self, mcu):
        mcu.seq_run(0)
        with pytest.raises(CommandAborted) as exc:
            mcu.wait_till_operation_is_completed(RUN_TIMEOUT_S)

        assert exc.value.seq_status.error == sp.SeqError.NOT_COMMITTED

    def test_run_with_a_piezo_stack_out_of_range(self, mcu):
        mcu.seq_upload(stack_program(n_channels=1, n_layers=10))  # dz=100 -> spans start..start+900
        mcu.seq_run(65000)
        with pytest.raises(CommandAborted) as exc:
            mcu.wait_till_operation_is_completed(RUN_TIMEOUT_S)

        assert exc.value.seq_status.error == sp.SeqError.STACK_OUT_OF_RANGE
        assert exc.value.seq_status.state == sp.SeqState.FAILED

    def test_a_negative_piezo_start_is_out_of_range(self, mcu):
        mcu.seq_upload(stack_program(n_channels=1, n_layers=2))
        mcu.seq_run(-1)
        with pytest.raises(CommandAborted) as exc:
            mcu.wait_till_operation_is_completed(RUN_TIMEOUT_S)

        assert exc.value.seq_status.error == sp.SeqError.STACK_OUT_OF_RANGE
        assert exc.value.seq_status.detail == 0xFF

    def test_nothing_is_triggered_when_the_run_is_refused(self, mcu):
        recorder = TriggerRecorder()
        sequencer_of(mcu).on_hardware_trigger = recorder

        mcu.seq_upload(stack_program(n_channels=1, n_layers=10))
        mcu.seq_run(65000)
        with pytest.raises(CommandAborted):
            mcu.wait_till_operation_is_completed(RUN_TIMEOUT_S)

        assert recorder.count == 0

    def test_a_channel_past_the_program_is_refused_before_anything_moves(self, mcu):
        recorder = TriggerRecorder()
        sequencer_of(mcu).on_hardware_trigger = recorder

        mcu.seq_upload(stack_program(n_channels=2, n_layers=3))
        mcu.seq_run(0, channel=2)
        with pytest.raises(CommandAborted) as exc:
            mcu.wait_till_operation_is_completed(RUN_TIMEOUT_S)

        assert exc.value.seq_status.error == sp.SeqError.BAD_CHANNEL
        assert exc.value.seq_status.detail == 2
        assert exc.value.seq_status.state == sp.SeqState.FAILED
        assert recorder.count == 0


class TestCommit:
    def test_a_corrupt_crc_is_refused(self, mcu):
        staged = stack_program(n_channels=1, n_layers=1).pack()
        _stage_raw(mcu, staged)
        _commit(mcu, len(staged), sp.crc16_ccitt_false(staged) ^ 0x0001)

        with pytest.raises(CommandAborted) as exc:
            mcu.wait_till_operation_is_completed()
        assert exc.value.seq_status.error == sp.SeqError.BAD_PROGRAM
        assert exc.value.seq_status.detail == sp.BAD_PROGRAM_CRC

    def test_a_wrong_length_is_refused(self, mcu):
        staged = stack_program(n_channels=1, n_layers=1).pack()
        _stage_raw(mcu, staged)
        short = staged[:-4]
        _commit(mcu, len(short), sp.crc16_ccitt_false(short))

        with pytest.raises(CommandAborted) as exc:
            mcu.wait_till_operation_is_completed()
        assert exc.value.seq_status.error == sp.SeqError.BAD_PROGRAM
        assert exc.value.seq_status.detail == sp.BAD_PROGRAM_MISMATCH

    def test_a_program_that_fails_validation_is_refused_with_its_own_error(self, mcu):
        # Stage a valid program, then corrupt channel 0's exposure to zero -- something
        # pack() would never emit, so it has to be written by hand.
        staged = bytearray(stack_program(n_channels=1, n_layers=1).pack())
        staged[sp.CHANNELS_OFFSET + 10 : sp.CHANNELS_OFFSET + 14] = b"\x00\x00\x00\x00"  # exposure_us
        _stage_raw(mcu, bytes(staged))
        _commit(mcu, len(staged), sp.crc16_ccitt_false(bytes(staged)))

        with pytest.raises(CommandAborted) as exc:
            mcu.wait_till_operation_is_completed()
        assert exc.value.seq_status.error == sp.SeqError.BAD_EXPOSURE

    def test_a_stepper_stack_is_refused_by_the_binding(self, mcu):
        # seq_load() (seq_bind.cpp): the stepper binding never updates focusPosition, so stepper stacks
        # are refused until it is bound properly. validate() itself accepts the program: the refusal is
        # the binding's, so it carries the axis id, and the host never builds one (piezo stacks only).
        loop = minimal_program().loop.replace(stack_axis_type=sp.StackAxisType.STEPPER, stack_axis_id=2, dz=100)
        program = minimal_program(loop=loop)
        program.validate()
        with pytest.raises(CommandAborted) as exc:
            mcu.seq_upload(program)
        assert exc.value.seq_status.error == sp.SeqError.BAD_STACK_AXIS
        assert exc.value.seq_status.detail == 2

    def test_a_resent_word_is_idempotent(self, mcu):
        program = stack_program(n_channels=1, n_layers=2)
        staged = program.pack()
        for index, data in sp.split_words(staged):
            _write_word(mcu, index, data)
            _write_word(mcu, index, data)  # the v1 blind resend
        _commit(mcu, len(staged), sp.crc16_ccitt_false(staged))
        mcu.wait_till_operation_is_completed()

        assert sequencer_of(mcu).committed_program == program

    def test_any_write_unseals_the_committed_program(self, mcu):
        """callback_seq_write() sets committed = false: a half-written program must never
        be runnable, so SEQ_RUN after a bare SEQ_WRITE answers NotCommitted."""
        mcu.seq_upload(stack_program(n_channels=1, n_layers=2))
        assert sequencer_of(mcu).committed_program is not None

        _stage_raw(mcu, stack_program(n_channels=2, n_layers=5).pack())
        assert sequencer_of(mcu).committed_program is None

        mcu.seq_run(0)
        with pytest.raises(CommandAborted) as exc:
            mcu.wait_till_operation_is_completed(RUN_TIMEOUT_S)
        assert exc.value.seq_status.error == sp.SeqError.NOT_COMMITTED


class TestCancel:
    def test_cancel_mid_run_stops_after_the_current_frame(self, mcu):
        recorder = BlockingTrigger(hold_at=2)  # the run waits in its second frame while the cancel goes out
        sequencer_of(mcu).on_hardware_trigger = recorder
        program = stack_program(n_channels=2, n_layers=16)  # 32 frames

        mcu.seq_upload(program)
        mcu.seq_run(0)
        _wait_until(lambda: recorder.count >= 2, "the run to fire a couple of frames")
        mcu.seq_cancel()
        recorder.gate.set()
        # The run's own waiter returns: SEQ_CANCEL completes when the engine is terminal.
        mcu.wait_till_operation_is_completed(RUN_TIMEOUT_S)

        assert 0 < mcu.seq_status.frames_fired < program.n_frames
        assert recorder.count == mcu.seq_status.frames_fired
        assert mcu.seq_status.state == sp.SeqState.DONE
        assert mcu.seq_status.error == sp.SeqError.CANCELED

    def test_cancel_is_a_completed_command_not_an_error(self, mcu):
        mcu.seq_upload(stack_program(n_channels=1, n_layers=16))
        mcu.seq_run(0)
        mcu.seq_cancel()
        mcu.wait_till_operation_is_completed(RUN_TIMEOUT_S)  # must not raise

    def test_cancel_when_nothing_runs_is_harmless(self, mcu):
        mcu.seq_cancel()
        mcu.wait_till_operation_is_completed()
        assert mcu.seq_status.state == sp.SeqState.IDLE

    def test_a_cancelled_program_can_be_run_again(self, mcu):
        mcu.seq_upload(stack_program(n_channels=1, n_layers=16))
        mcu.seq_run(0)
        mcu.seq_cancel()
        mcu.wait_till_operation_is_completed(RUN_TIMEOUT_S)

        recorder = TriggerRecorder()
        sequencer_of(mcu).on_hardware_trigger = recorder
        mcu.seq_run(0)
        mcu.wait_till_operation_is_completed(RUN_TIMEOUT_S)

        assert recorder.count == 16
        assert mcu.seq_status.error == sp.SeqError.NONE


class TestAllowTableWhileRunning:
    def test_heartbeat_is_allowed_and_does_not_disturb_the_run(self, mcu):
        recorder = TriggerRecorder()
        sequencer_of(mcu).on_hardware_trigger = recorder
        program = stack_program(n_channels=2, n_layers=16)

        mcu.seq_upload(program)
        mcu.seq_run(0)
        _wait_until(lambda: recorder.count >= 1, "the run to start")
        mcu.send_heartbeat()
        mcu.wait_till_operation_is_completed(RUN_TIMEOUT_S)

        assert recorder.count == program.n_frames
        assert mcu.seq_status.frames_fired == program.n_frames
        assert mcu.seq_status.error == sp.SeqError.NONE

    def test_a_disallowed_command_is_refused_while_running(self, mcu):
        """The refusal is latched, not answered at once.

        send_position_update() reports IN_PROGRESS while a run holds the pending command,
        so the CMD_EXECUTION_ERROR the dispatcher latched only reaches the host when the
        run goes terminal (serial_communication.cpp + seq_transport_tick()).
        """
        recorder = BlockingTrigger()  # holds the run in flight while the disallowed command goes out
        sequencer_of(mcu).on_hardware_trigger = recorder
        program = stack_program(n_channels=2, n_layers=16)
        mcu.seq_upload(program)
        mcu.seq_run(0)
        _wait_until(lambda: recorder.count >= 1, "the run to start")

        mcu.move_x_usteps(100)
        recorder.gate.set()
        with pytest.raises(CommandAborted):
            mcu.wait_till_operation_is_completed(RUN_TIMEOUT_S)
        # the run itself was not disturbed
        assert mcu.seq_status.state == sp.SeqState.DONE
        assert mcu.seq_status.frames_fired == program.n_frames

    def test_reset_is_allowed_while_running(self, mcu):
        """seq::wire::allowed_while_running() lets RESET through: a host that restarted
        mid-run must be able to recover the controller.  seq_transport_reset() then aborts
        the run through the engine and drops the committed program.

        Not waited on with wait_till_operation_is_completed(): callback_reset() forces the
        firmware's cmd_id back to 0 (and Microcontroller.reset() mirrors that), which the
        serial simulators have never modelled -- they echo the command's own id.  That gap
        predates the sequencer and is orthogonal to it.
        """
        recorder = BlockingTrigger()  # holds the run in flight while RESET goes out
        sequencer_of(mcu).on_hardware_trigger = recorder
        mcu.seq_upload(stack_program(n_channels=2, n_layers=16))
        mcu.seq_run(0)
        _wait_until(lambda: recorder.count >= 1, "the run to start")

        mcu.reset()
        # Wait on the HOST's view: the simulator flips state before the read thread has
        # consumed the packet that carries it.
        _wait_until(lambda: mcu.seq_status.state == sp.SeqState.FAILED, "the host to see the aborted run")
        recorder.gate.set()

        assert mcu.seq_status.error == sp.SeqError.HOST_ABORT
        assert not sequencer_of(mcu).running()
        assert sequencer_of(mcu).committed_program is None

    def test_turn_off_all_ports_aborts_the_run(self, mcu):
        """The safety command itself SUCCEEDS; the run fails behind it.

        sequence_commands.cpp marks this a quiet_abort, so
        wait_till_operation_is_completed() returning is NOT enough to conclude the run
        succeeded -- the caller has to read seq_status.
        """
        # The run is held inside its first trigger callback while the safety command goes out: at
        # the test's speed-up the whole program would otherwise finish before the command arrives.
        recorder = BlockingTrigger()
        sequencer_of(mcu).on_hardware_trigger = recorder
        program = stack_program(n_channels=2, n_layers=16)

        mcu.seq_upload(program)
        mcu.seq_run(0)
        _wait_until(lambda: recorder.count >= 1, "the run to start")
        mcu.turn_off_all_ports()
        mcu.wait_till_operation_is_completed(RUN_TIMEOUT_S)  # must NOT raise
        recorder.gate.set()

        assert mcu.seq_status.error == sp.SeqError.HOST_ABORT
        assert mcu.seq_status.state == sp.SeqState.FAILED
        assert recorder.count < program.n_frames

    def test_a_run_started_after_a_host_abort_is_not_revived_by_the_old_timeline(self, mcu):
        """TURN_OFF_ALL_PORTS marks the run terminal while its thread may still sit in a trigger
        callback or a dwell. The next SEQ_RUN must not wake that thread into the new program: it
        would fire the old frames into the new run and complete the new command early."""
        recorder = BlockingTrigger()
        sequencer_of(mcu).on_hardware_trigger = recorder
        program = stack_program(n_channels=1, n_layers=4)
        mcu.seq_upload(program)
        mcu.seq_run(0)
        _wait_until(lambda: recorder.count >= 1, "the old run's first trigger")  # its thread waits in the callback
        old_thread = sequencer_of(mcu)._thread
        mcu.turn_off_all_ports()
        mcu.wait_till_operation_is_completed(RUN_TIMEOUT_S)
        assert mcu.seq_status.error == sp.SeqError.HOST_ABORT

        mcu.seq_run(0)
        recorder.gate.set()  # the old thread wakes while the new run is under way
        mcu.wait_till_operation_is_completed(RUN_TIMEOUT_S)
        _wait_until(lambda: not old_thread.is_alive(), "the old timeline thread to exit")
        assert mcu.seq_status.state == sp.SeqState.DONE
        assert mcu.seq_status.frames_fired == program.n_frames
        assert recorder.count == 1 + program.n_frames

    def test_a_second_run_while_running_is_refused(self, mcu):
        """The dispatcher refuses the second SEQ_RUN, but the one status byte reports IN_PROGRESS for as long
        as the first run is in flight, so the refusal surfaces when that run ends: a clean Done plus
        CMD_EXECUTION_ERROR. The run is held inside its first trigger until the second command is in; at the
        test speed-up a free-running program could otherwise finish before it, and the second run would go."""
        recorder = BlockingTrigger()
        sequencer_of(mcu).on_hardware_trigger = recorder
        program = stack_program(n_channels=2, n_layers=16)
        mcu.seq_upload(program)
        mcu.seq_run(0)
        _wait_until(lambda: recorder.count >= 1, "the run to start")

        mcu.seq_run(0)  # refused: latched behind the run in flight
        recorder.gate.set()
        with pytest.raises(CommandAborted) as exc:
            mcu.wait_till_operation_is_completed(RUN_TIMEOUT_S)

        assert exc.value.seq_status.state == sp.SeqState.DONE  # the first run ran to its end, untouched
        assert exc.value.seq_status.error == sp.SeqError.NONE
        assert exc.value.seq_status.frames_fired == program.n_frames
        assert recorder.count == program.n_frames
        assert exc.value.recoverable  # the refused command never acted

    def test_an_aborted_run_does_not_trigger_its_remaining_cameras_into_the_next_run(self, mcu):
        """Two cameras per frame. The old thread is held inside camera 0's trigger while the host aborts the
        run and starts another: on waking it must not go on to trigger camera 1 for the old run."""
        recorder = BlockingTrigger()
        sequencer_of(mcu).on_hardware_trigger = recorder
        program = two_camera_program(n_layers=4)
        mcu.seq_upload(program)
        mcu.seq_run(0)
        _wait_until(lambda: recorder.count >= 1, "the old run's first trigger")
        old_thread = sequencer_of(mcu)._thread
        mcu.turn_off_all_ports()
        mcu.wait_till_operation_is_completed(RUN_TIMEOUT_S)
        assert mcu.seq_status.error == sp.SeqError.HOST_ABORT

        mcu.seq_run(0)
        recorder.gate.set()  # the old thread wakes inside the first step of its camera loop
        mcu.wait_till_operation_is_completed(RUN_TIMEOUT_S)
        _wait_until(lambda: not old_thread.is_alive(), "the old timeline thread to exit")
        assert mcu.seq_status.state == sp.SeqState.DONE
        assert mcu.seq_status.frames_fired == program.n_frames
        # The one held trigger of the old run (camera 0), then only the new run's two per frame.
        assert recorder.count == 1 + 2 * program.n_frames


class TestTimeline:
    def test_the_run_takes_about_the_programmed_time_scaled_down(self, mcu):
        exposure_us, readout_us, strobe_us = 500000, 100000, 300
        program = minimal_program(
            loop=minimal_program().loop.replace(n_layers=10, z_settle_us=0, return_to_start=False),
            channels=(sp.SeqChannelSpec(exposure_us=exposure_us, camera_mask=1),),
            cameras=(
                sp.SeqCameraSpec(
                    trigger_mode=sp.TriggerMode.LEVEL, strobe_delay_us=strobe_us, readout_time_us=readout_us
                ),
            ),
        )
        programmed_s = program.n_frames * (exposure_us + readout_us + strobe_us) / 1e6

        mcu.seq_upload(program)
        start = time.time()
        mcu.seq_run(0)
        mcu.wait_till_operation_is_completed(RUN_TIMEOUT_S)
        elapsed = time.time() - start

        # Lower bound only: CI runners are slow, but the timeline must not be free.
        assert elapsed >= 0.5 * programmed_s / TEST_SPEED_UP

    def test_close_stops_a_running_sequence(self, mcu):
        mcu.seq_upload(stack_program(n_channels=2, n_layers=200))
        mcu.seq_run(0)
        _wait_until(lambda: mcu.seq_status.frames_fired >= 1, "the run to start")

        sequencer_of(mcu).close()
        assert not sequencer_of(mcu).running()


class TestSimulatedSequencerUnit:
    """Direct tests of the shared sequencer, without a serial simulator around it."""

    def sequencer(self):
        return seq_sim.SimulatedSequencer(emit_status_packet=lambda: None)

    def test_a_write_past_the_staging_area_is_refused(self):
        sequencer = self.sequencer()
        command = bytearray(8)
        command[1] = CMD_SET.SEQ_WRITE
        command[2] = sp.STAGING_BYTES // sp.WORD_BYTES  # one word too far
        outcome = sequencer.dispatch(bytes(command))

        assert outcome.status == CMD_EXECUTION_STATUS.CMD_EXECUTION_ERROR
        assert outcome.handled
        assert sequencer.status().error == sp.SeqError.BAD_PROGRAM

    def test_a_commit_longer_than_the_staging_area_is_refused(self):
        sequencer = self.sequencer()
        length = sp.STAGING_BYTES + 4
        command = bytearray(8)
        command[1] = CMD_SET.SEQ_COMMIT
        command[2] = length >> 8
        command[3] = length & 0xFF
        outcome = sequencer.dispatch(bytes(command))

        assert outcome.status == CMD_EXECUTION_STATUS.CMD_EXECUTION_ERROR
        assert sequencer.status().error == sp.SeqError.BAD_PROGRAM

    def test_a_non_sequencer_command_is_not_handled_here(self):
        sequencer = self.sequencer()
        command = bytearray(8)
        command[1] = CMD_SET.MOVE_X
        outcome = sequencer.dispatch(bytes(command))

        assert not outcome.handled
        assert outcome.status == CMD_EXECUTION_STATUS.COMPLETED_WITHOUT_ERRORS

    def test_turn_off_all_ports_is_not_handled_here_so_the_ports_still_turn_off(self):
        sequencer = self.sequencer()
        command = bytearray(8)
        command[1] = CMD_SET.TURN_OFF_ALL_PORTS
        outcome = sequencer.dispatch(bytes(command))

        assert not outcome.handled


class TestStatusBroadcasts:
    """The sequencer's 10 ms broadcast obeys the same packet policy as a command response."""

    @pytest.mark.parametrize("send", ["_emit_status_packet", "send_status_packet"])
    def test_sim_serial_drops_the_broadcast_on_a_lost_link(self, send):
        # send_status_packet() is the tests' hook for the same periodic packet: it must not acknowledge a
        # command the test's lost link was meant to drop.
        serial = SimSerial()
        try:
            serial.reset_input_buffer()
            serial.drop_responses = True
            getattr(serial, send)()
            assert serial.bytes_available() == 0
            serial.drop_responses = False
            getattr(serial, send)()
            assert serial.bytes_available() > 0
        finally:
            serial.close()

    def test_firmware_sim_serial_broadcast_carries_a_pending_startup_verdict(self):
        # hv_packet_status() applies to every packet the firmware sends, the broadcasts included.
        serial = FirmwareSimSerial(strict=True)
        try:
            serial.reset_input_buffer()
            serial._startup_verdict_pending = True
            serial._startup_verdict = 3
            serial._emit_status_packet()
            packet = serial.read(serial.bytes_available())
            assert packet[1] == STARTUP_VERDICT_STATUS_BASE + 3
        finally:
            serial.close()
