"""Simulated hardware sequencer, shared by SimSerial and FirmwareSimSerial.

This is the MCU side of the contract in control/sequencer_program.py.  It mirrors the
firmware transport in firmware/controller/src/commands/sequence_commands.cpp and
sequencer/seq_staging.cpp: a staging buffer, SEQ_COMMIT validated the way
Staging::commit() + parse_staging() + seq::validate() do, the dispatcher allow-table, and
the two status globals (mcu_cmd_execution_in_progress / mcu_cmd_execution_status) that a
run owns while it is in flight.

It is also the missing link between a simulated microcontroller and a simulated camera:
every frame calls `on_hardware_trigger(camera_id)`, which the simulation Microscope wires
to SimulatedCamera.emit_hardware_triggered_frame().

Timeline fidelity is deliberately coarse.  Per frame it dwells
(strobe_delay + exposure + readout) of the camera(s) in the channel's mask, divided by
SPEED_UP_FACTOR.  It does not model ready lines, min trigger period, readout overlap or a
piezo's settling; the firmware's own native tests cover the engine's timing.

A stack on the Z stepper is modelled one step further, because the host reads Z back: each step
moves the serial simulator's Z counter to the step's plane (at once: no ramp), dwells the longer
of z_settle and what is left of the previous frame's readout, and only then triggers - the
engine's PREP / WAIT order.  Z is left where the run ended, or back on the start after a return
move, and an aborted run moves nothing more.  The binding's rules are the firmware's
(seq_bind.cpp): Z is the only stepper stack axis, a run is checked against Z's limits, and
SEQ_RUN is refused while the host has a move or a homing in progress.

Threading contract
------------------
`dispatch()` is called by the serial simulator while it holds ITS lock, and takes this
object's lock briefly.  The run thread takes this object's lock for state changes and then
calls `emit_status_packet()` WITHOUT holding it, so the lock order is always
serial lock -> sequencer lock.  `on_hardware_trigger` is called with no lock held at all,
because it reaches into camera code.  `close()` joins the run thread, so the serial
simulator must call it before taking its own lock.

The serial simulator's Z stepper is reached through `SimStepperAxes`, under the same rule:
`limits()` and `host_busy()` are called from `dispatch()`, so under the serial lock, and must not
take it; `move_to()` is called from the run thread with no lock held, takes the serial lock
itself and asks back (sequencer lock inside it) whether the run is still the current one.
"""

import dataclasses
import struct
import threading
import time
from typing import Callable, List, Optional, Tuple

import squid.logging
import control.sequencer_program as sp
from control._def import AXIS, CMD_EXECUTION_STATUS, CMD_SET

#: Divisor for the simulated frame timeline.  1.0 runs the programmed frame times in real
#: time, which is what `--simulation` wants; tests raise it so a 32-frame stack takes
#: milliseconds.  Read at call time, so monkeypatching the module attribute works.
SPEED_UP_FACTOR = 1.0

#: How often a running sequence emits a status packet.  The firmware broadcasts every 10 ms.
STATUS_INTERVAL_S = 0.01

#: seq::kStatusHoldMs -- how long after its last activity (a command, a terminal state) the
#: sequencer keeps status bytes 14-17 when no sequence is running.  Read at call time.
STATUS_HOLD_S = 1.0

#: seq::wire::allowed_while_running() -- the ONLY opcodes the dispatcher accepts while a
#: sequence runs (design S8).  The MCU owns the stage, the light and the camera trigger for
#: the duration, so everything else is refused at this one choke point.
ALLOWED_WHILE_RUNNING = frozenset(
    {
        CMD_SET.HEARTBEAT,  # keeps the serial watchdog fed during a long run
        CMD_SET.SEQ_CANCEL,  # finish the current exposure, then wind down
        CMD_SET.TURN_OFF_ALL_PORTS,  # safety shutdown -- aborts the run through the engine
        CMD_SET.RESET,  # a host that restarted mid-run must be able to recover
    }
)


@dataclasses.dataclass(frozen=True)
class CommandOutcome:
    """What the serial simulator should do with a command it just handed to the sequencer.

    `handled` True means the sequencer owns the command and the simulator must not run its
    own handler for it.  `status` is the CMD_EXECUTION_STATUS to answer with either way --
    the MCU has exactly one such byte, and a run in flight owns it.
    """

    status: int
    handled: bool


@dataclasses.dataclass(frozen=True)
class SimStepperAxes:
    """How the simulated sequencer reaches its serial simulator's Z stepper."""

    #: Z's inclusive travel limits in usteps.  Called from dispatch(), UNDER the serial simulator's
    #: lock: must not take it.
    limits: Callable[[], Tuple[int, int]]
    #: Whether the host has a move or a homing in progress.  Called from dispatch(), same rule.
    host_busy: Callable[[], bool]
    #: move_to(target, still_current): called from the run thread with no lock held.  The serial
    #: simulator takes ITS lock, then calls still_current() (which takes the sequencer's lock: serial
    #: -> sequencer, the existing order) and writes the counter only when it answers True.  A run that
    #: was aborted or replaced can therefore never move Z, however late its thread gets there.
    #: Returns whether the counter was written.
    move_to: Callable[[int, Callable[[], bool]], bool]


def cameras_in_mask(camera_mask: int) -> List[int]:
    return [i for i in range(sp.MAX_CAMERAS) if camera_mask & (1 << i)]


class SimulatedSequencer:
    """The MCU-side sequencer, as far as the host can tell."""

    def __init__(self, emit_status_packet: Callable[[], None], steppers: SimStepperAxes):
        self._log = squid.logging.get_logger(self.__class__.__name__)
        self._emit_status_packet = emit_status_packet
        self._steppers = steppers

        self._lock = threading.Lock()
        self._staging = bytearray(sp.STAGING_BYTES)
        self._program: Optional[sp.SequencerProgram] = None
        self._committed = False

        # Engine state (SeqEngine::state_ / progress_).
        self._state = sp.SeqState.IDLE
        self._engine_error = sp.SeqError.NONE
        self._engine_detail = 0
        self._frames_fired = 0

        # Transport refusals (bad upload, RUN without a program). The engine reports
        # run-time errors, the transport reports refusals; whichever happened last is what
        # the status bytes show -- sequence_commands.cpp show_transport_error.
        self._show_transport_error = False
        self._transport_error = sp.SeqError.NONE
        self._transport_detail = 0

        # The firmware's two status globals.
        self._cmd_in_progress = False
        self._cmd_status = CMD_EXECUTION_STATUS.COMPLETED_WITHOUT_ERRORS

        # seq::StatusField: the sequencer owns status bytes 14-17 while running and for
        # STATUS_HOLD_S after its last activity; None before any activity.
        self._last_activity_s: Optional[float] = None

        # The current run's events; every SEQ_RUN makes new ones (see _seq_run) and bumps _run_id.
        self._cancel = threading.Event()
        self._abort = threading.Event()
        self._run_id = 0
        # The run was ended by a host safety command that must itself succeed
        # (sequence_commands.cpp quiet_abort).
        self._quiet_abort = False
        self._thread: Optional[threading.Thread] = None

        #: Called once per triggered camera, per frame, from the run thread with no lock
        #: held.  The simulation Microscope points this at the simulated camera.
        self.on_hardware_trigger: Optional[Callable[[int], None]] = None

        #: For tests: None, or a list the run thread appends what it does to, in order -
        #: ("move", z target) for a Z move that was applied, ("settle_us", the dwell asked for, before
        #: SPEED_UP_FACTOR), ("trigger", camera id), ("state", SeqState).  A state is appended in the
        #: critical section that sets it, so a test that saw the run end finds DONE here.  Assert on
        #: these rather than on timing.
        self.events: Optional[List[Tuple[str, int]]] = None

    # --- state the serial simulator and tests read ----------------------------------------

    def running(self) -> bool:
        with self._lock:
            return self._cmd_in_progress

    def status(self) -> sp.SequencerStatus:
        """seq_fill_status(): state from the engine, error/detail from whichever of the
        transport and the engine spoke last."""
        with self._lock:
            if self._show_transport_error:
                error, detail = self._transport_error, self._transport_detail
            else:
                error, detail = self._engine_error, self._engine_detail
            return sp.SequencerStatus(state=self._state, error=error, detail=detail, frames_fired=self._frames_fired)

    def status_bytes(self) -> Tuple[int, int, int, int]:
        """Response bytes 14..17."""
        return self.status().to_response_bytes()

    def owns_status_field(self) -> bool:
        """seq_status_owned(): True while response bytes 14..17 are the sequencer's (the serial
        simulator then flags them with SEQ_FLAG_STATUS), else they belong to the encoder /
        focus wheel / theta as on master."""
        with self._lock:
            if self._cmd_in_progress:
                return True
            if self._last_activity_s is None:
                return False
            return time.monotonic() - self._last_activity_s < STATUS_HOLD_S

    def report_execution_error(self) -> None:
        """The serial simulator's own handler refused a command (mcu_cmd_execution_status =
        CMD_EXECUTION_ERROR): the MCU has one status byte, and this object holds it."""
        with self._lock:
            self._cmd_status = CMD_EXECUTION_STATUS.CMD_EXECUTION_ERROR

    def execution_status(self) -> int:
        """The CMD_EXECUTION_STATUS byte the MCU reports right now.

        send_position_update() checks mcu_cmd_execution_in_progress FIRST, so a run in
        flight masks everything else -- including a command refused by the allow-table,
        whose error surfaces only once the run is terminal.
        """
        with self._lock:
            if self._cmd_in_progress:
                return CMD_EXECUTION_STATUS.IN_PROGRESS
            return self._cmd_status

    @property
    def committed_program(self) -> Optional[sp.SequencerProgram]:
        """The sealed program, or None when nothing is committed (any SEQ_WRITE unseals)."""
        with self._lock:
            return self._program if self._committed else None

    # --- command entry point --------------------------------------------------------------

    def dispatch(self, command: bytes) -> CommandOutcome:
        """Let the sequencer see a command before the serial simulator handles it."""
        code = command[1]

        # process_serial_message() defaults the status to success on every command except
        # HEARTBEAT, whose ack must not clobber a pending failure.
        if code != CMD_SET.HEARTBEAT:
            with self._lock:
                self._cmd_status = CMD_EXECUTION_STATUS.COMPLETED_WITHOUT_ERRORS

        if self.running() and code not in ALLOWED_WHILE_RUNNING:
            self._log.warning(f"command {code} refused: a sequence is running")
            with self._lock:
                self._cmd_status = CMD_EXECUTION_STATUS.CMD_EXECUTION_ERROR
            return CommandOutcome(status=self.execution_status(), handled=True)

        if code in sp.SEQ_OPCODES:
            self._handle_seq(code, command)
            return CommandOutcome(status=self.execution_status(), handled=True)

        if code == CMD_SET.TURN_OFF_ALL_PORTS and self.running():
            # Cutting the lasers behind the engine's back would let the run complete
            # "successfully" with dark frames, so it aborts through the engine instead --
            # but the safety command itself still succeeds.
            self.host_abort()
        elif code == CMD_SET.RESET:
            self.reset()

        # Not ours: the simulator handles it, but the status byte is still the MCU's one
        # global, so a run in flight keeps reporting IN_PROGRESS.
        return CommandOutcome(status=self.execution_status(), handled=False)

    def host_abort(self) -> None:
        """seq_transport_host_shutdown(): TURN_OFF_ALL_PORTS aborts the run through the
        engine, but the shutdown command itself reports success."""
        self._quiet_abort = True
        self._abort.set()
        self._fail(sp.SeqError.HOST_ABORT, 0, quiet=True)

    def reset(self) -> None:
        """seq_transport_reset(): RESET aborts a run and drops the committed program."""
        self._quiet_abort = True
        self._abort.set()
        if self.running():
            self._fail(sp.SeqError.HOST_ABORT, 0, quiet=True)
        with self._lock:
            self._committed = False
            self._program = None
            self._show_transport_error = False

    def close(self) -> None:
        """Stop a run in flight and join its thread.  Must not be called under the serial
        simulator's lock: the run thread calls back into it to emit packets."""
        self._abort.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
            if thread.is_alive():
                self._log.warning("simulated sequencer run thread did not stop within 2s")
        with self._lock:
            self._cmd_in_progress = False

    # --- opcode handling ------------------------------------------------------------------

    def _note_activity(self) -> None:
        with self._lock:
            self._last_activity_s = time.monotonic()

    def _handle_seq(self, code: int, command: bytes) -> None:
        self._note_activity()
        if code == CMD_SET.SEQ_WRITE:
            self._seq_write(command[2], command[3:7])
        elif code == CMD_SET.SEQ_COMMIT:
            length = struct.unpack(">H", command[2:4])[0]
            crc = struct.unpack(">H", command[4:6])[0]
            self._seq_commit(length, crc)
        elif code == CMD_SET.SEQ_RUN:
            selector = command[6]  # 0 = every channel, n = channel n-1 alone (sequence_commands.cpp)
            self._seq_run(struct.unpack(">i", command[2:6])[0], None if selector == 0 else selector - 1)
        elif code == CMD_SET.SEQ_CANCEL:
            self._seq_cancel()

    def _seq_write(self, word_index: int, data: bytes) -> None:
        with self._lock:
            self._committed = False  # any write invalidates the sealed program
        offset = word_index * sp.WORD_BYTES
        if offset + sp.WORD_BYTES > sp.STAGING_BYTES:
            self._refuse(
                sp.SeqError.BAD_PROGRAM, sp.BAD_PROGRAM_LENGTH, f"SEQ_WRITE word {word_index} past the staging area"
            )
            return
        with self._lock:
            self._staging[offset : offset + sp.WORD_BYTES] = data

    def _seq_commit(self, length: int, crc: int) -> None:
        with self._lock:
            self._committed = False
            staged = bytes(self._staging[: min(length, sp.STAGING_BYTES)])
        # Staging::commit() order: length, then CRC, then parse_staging + validate.
        if length < sp.CHANNELS_OFFSET or length > sp.STAGING_BYTES:
            self._refuse(
                sp.SeqError.BAD_PROGRAM,
                sp.BAD_PROGRAM_LENGTH,
                f"commit length {length} outside {sp.CHANNELS_OFFSET}..{sp.STAGING_BYTES}",
            )
            return
        actual_crc = sp.crc16_ccitt_false(staged)
        if actual_crc != crc:
            self._refuse(
                sp.SeqError.BAD_PROGRAM, sp.BAD_PROGRAM_CRC, f"CRC 0x{actual_crc:04X} != committed 0x{crc:04X}"
            )
            return
        try:
            program = sp.unpack(staged)  # parse_staging(): the structural checks
        except sp.ProgramValidationError as e:
            self._refuse(e.error, e.detail, str(e))
            return
        if program.loop.stack_axis_type == sp.StackAxisType.STEPPER and program.loop.stack_axis_id != AXIS.Z:
            # seq_load() (seq_bind.cpp), BEFORE it hands the program to the engine: a stepper stack runs
            # on Z only - the limits a run is checked against and the hand-over of the Z target when it
            # ends are Z's.  (seq_load()'s two other checks, the controller profile's camera count and
            # TTL ports, are not modelled: this simulator has no profile.)
            self._refuse(
                sp.SeqError.BAD_STACK_AXIS,
                program.loop.stack_axis_id,
                f"a stepper stack runs on Z only, not on axis {program.loop.stack_axis_id}",
            )
            return
        try:
            program.validate()  # what SeqEngine::load() runs
        except sp.ProgramValidationError as e:
            self._refuse(e.error, e.detail, str(e))
            return
        with self._lock:
            self._program = program
            self._committed = True
            self._show_transport_error = False
        self._log.debug(f"committed a {program.n_channels}-channel program, {program.n_frames} frames")

    def _seq_run(self, stack_start: int, channel: Optional[int]) -> None:
        with self._lock:
            program = self._program if self._committed else None
        if program is None:
            self._refuse(sp.SeqError.NOT_COMMITTED, 0, "SEQ_RUN without a committed program")
            return
        if self._steppers.host_busy():
            # seq_start() (seq_bind.cpp): a host move or a homing owns its axis until it is done.
            self._refuse(sp.SeqError.BUSY, 0, "SEQ_RUN while a host move or a homing is in progress")
            return

        # SeqEngine::start() resets progress before anything else, then refuses the whole
        # run if any stack target would leave the axis range.
        with self._lock:
            self._frames_fired = 0
            self._engine_error = sp.SeqError.NONE
            self._engine_detail = 0
            self._show_transport_error = False
            self._state = sp.SeqState.WAIT_HW
        self._quiet_abort = False
        if channel is not None and channel >= program.n_channels:
            self._fail(sp.SeqError.BAD_CHANNEL, channel)  # SeqEngine::start(): refused before anything moves
            return
        try:
            # A stepper stack (Z: the only axis _seq_commit lets through) is held to Z's travel limits.
            program.check_stack_range(stack_start, channel, stepper_limits=self._steppers.limits())
        except sp.ProgramValidationError as e:
            self._fail(e.error, e.detail)  # nothing is triggered
            return

        # Each run gets its own events and id. The previous run's thread may still be inside its
        # last dwell or trigger callback after host_abort() marked it terminal; clearing a shared
        # event here would wake it into THIS run's program (extra frames, an early Done). It keeps
        # its own, set, events and exits at its next check, and _owns_run() drops its late writes.
        cancel, abort = threading.Event(), threading.Event()
        with self._lock:
            self._cancel, self._abort = cancel, abort
            self._run_id += 1
            run_id = self._run_id
            self._cmd_in_progress = True
        self._thread = threading.Thread(
            target=self._run_timeline,
            args=(program, stack_start, channel, run_id, cancel, abort),
            name="SimulatedSequencer",
            daemon=True,
        )
        self._thread.start()

    def _seq_cancel(self) -> None:
        # Nothing to cancel completes at once, successfully.
        if self.running():
            self._cancel.set()

    # --- failure paths --------------------------------------------------------------------

    def _refuse(self, error: sp.SeqError, detail: int, reason: str) -> None:
        """refuse(): a transport-level rejection.  The engine state is untouched, but the
        status bytes carry the SeqError until the next successful commit or run."""
        self._log.warning(f"sequencer command refused: {reason}")
        with self._lock:
            self._transport_error = sp.SeqError(error)
            self._transport_detail = detail
            self._show_transport_error = True
            self._cmd_status = CMD_EXECUTION_STATUS.CMD_EXECUTION_ERROR

    def _fail(self, error: sp.SeqError, detail: int, quiet: bool = False) -> None:
        """SeqEngine::fail(): terminal, light off, motion stopped.

        `quiet` is the host-safety-command case: the run ends Failed and the status bytes
        say so, but the pending command still completes successfully.
        """
        with self._lock:
            if quiet and not self._cmd_in_progress:
                return  # nothing was running
            self._log.warning(f"sequencer failed: {sp.SeqError(error).name} detail={detail}")
            self._state = sp.SeqState.FAILED
            self._engine_error = sp.SeqError(error)
            self._engine_detail = detail
            self._show_transport_error = False
            self._cmd_in_progress = False
            self._last_activity_s = time.monotonic()  # the terminal status stays readable
            if not quiet:
                self._cmd_status = CMD_EXECUTION_STATUS.CMD_EXECUTION_ERROR

    # --- the run thread -------------------------------------------------------------------

    def _owns_run(self, run_id: int) -> bool:
        """Whether the timeline thread with this id is still the current run's (else its writes are stale)."""
        return self._run_id == run_id

    def _run_is_live(self, run_id: int) -> bool:
        """Whether this run is the current one AND still running: what a Z move asks, under the serial
        simulator's lock, before it writes the counter (SimStepperAxes.move_to)."""
        with self._lock:
            return self._run_id == run_id and self._cmd_in_progress

    def _record(self, what: str, value: int) -> None:
        if self.events is not None:
            self.events.append((what, value))

    def _move_z(self, target: int, run_id: int) -> None:
        """Step the Z stepper.  Never called with self._lock held."""
        if self._steppers.move_to(target, lambda: self._run_is_live(run_id)):
            self._record("move", target)

    def _run_timeline(
        self,
        program: sp.SequencerProgram,
        stack_start: int,
        selected: Optional[int],
        run_id: int,
        cancel: threading.Event,
        abort: threading.Event,
    ) -> None:
        total_steps = program.n_frames_for(selected)
        stepper = program.loop.stack_axis_type == sp.StackAxisType.STEPPER
        readout_left_us = 0  # what the previous frame's camera still needs when this step's move starts
        try:
            for step in range(total_steps):
                if abort.is_set():
                    return  # host_abort()/reset()/close() already set the terminal state
                if cancel.is_set():
                    break  # cancel never truncates an exposure, so it stops between frames
                layer, channel_index = program.step_to_layer_channel(step, selected)
                channel = program.channels[channel_index]

                if stepper:
                    # SeqEngine PREP, then WAIT: the move starts as the previous exposure ends, behind its
                    # readout, and the trigger waits for the axis to settle AND for that readout.
                    with self._lock:
                        if not self._owns_run(run_id):
                            return
                        self._state = sp.SeqState.WAIT_HW
                        self._record("state", sp.SeqState.WAIT_HW)
                    self._move_z(program.stack_target(layer, channel_index, stack_start), run_id)
                    # SeqEngine::tick(), WaitHw: a cancel that arrives while the axis steps to this plane or
                    # settles on it ends the run with the axis in position, without this plane's frame
                    # (and, if it came during the move, without the settle).
                    if cancel.is_set():
                        break
                    settle_us = max(program.loop.z_settle_us, readout_left_us)
                    self._record("settle_us", settle_us)
                    self._dwell(settle_us / 1e6, abort)
                    if abort.is_set():
                        return
                    if cancel.is_set():
                        break

                with self._lock:
                    if not self._owns_run(run_id):
                        return
                    self._state = sp.SeqState.EXPOSING
                    self._frames_fired += 1
                    self._record("state", sp.SeqState.EXPOSING)
                for camera_id in cameras_in_mask(channel.camera_mask):
                    # A callback can block (a camera slow to take its trigger) while the host aborts this run
                    # and starts another: the step's remaining cameras must not be triggered into the new run.
                    # A thread descheduled between this check and the call can still deliver one late trigger;
                    # closing that window would mean holding the lock across a callback the tests deliberately
                    # block. Accepted for the simulator (Codex round 2).
                    if abort.is_set():
                        return
                    with self._lock:
                        if not self._owns_run(run_id):
                            return
                    self._record("trigger", camera_id)
                    trigger = self.on_hardware_trigger
                    if trigger is not None:
                        trigger(camera_id)
                self._emit()
                if stepper:
                    exposure_us, readout_left_us = _exposure_and_readout_us(program, channel)
                    self._dwell(exposure_us / 1e6, abort)  # the readout is waited out with the next settle
                else:
                    self._dwell(_frame_time_s(program, channel), abort)

            if abort.is_set():
                return
            self._finish(program, stack_start, total_steps, run_id, cancel, abort)
        except Exception:
            # An exception out of the trigger hook is a simulation bug, not a modelled
            # hardware fault.  Fail the run loudly rather than quietly produce no frames;
            # the traceback above is the real diagnosis.
            self._log.exception("simulated sequencer run failed")
            with self._lock:
                owns = self._owns_run(run_id)
            if owns:
                self._fail(sp.SeqError.MOVE_FAILED, 0)
        finally:
            self._emit()

    def _finish(
        self,
        program: sp.SequencerProgram,
        stack_start: int,
        total_steps: int,
        run_id: int,
        cancel: threading.Event,
        abort: threading.Event,
    ) -> None:
        """SeqEngine::finish(): optional return move, then Done.

        Note what it does NOT do: touch the execution status.  A clean run leaves whatever
        SEQ_RUN set at dispatch (COMPLETED), so an error latched meanwhile -- a command the
        allow-table refused -- still reaches the host when the run ends.
        """
        with self._lock:
            canceled = cancel.is_set() and self._frames_fired < total_steps
        if program.loop.return_to_start:
            with self._lock:
                if not self._owns_run(run_id):
                    return
                self._state = sp.SeqState.RETURNING
                self._record("state", sp.SeqState.RETURNING)
            self._emit()
            if program.loop.stack_axis_type == sp.StackAxisType.STEPPER:
                self._move_z(stack_start, run_id)
                self._record("settle_us", program.loop.z_settle_us)
            self._dwell(program.loop.z_settle_us / 1e6, abort)
        if abort.is_set():
            return
        with self._lock:
            if not self._owns_run(run_id):
                return
            self._state = sp.SeqState.DONE
            if canceled:
                # A cancelled run still reached Done, not Failed, so the command COMPLETED.
                self._engine_error = sp.SeqError.CANCELED
            self._record("state", sp.SeqState.DONE)  # before the run reads as over
            self._cmd_in_progress = False
            self._last_activity_s = time.monotonic()  # the terminal status stays readable

    def _dwell(self, seconds: float, abort: threading.Event) -> None:
        """Sleep, emitting status packets meanwhile and returning early on abort."""
        deadline = time.time() + seconds / SPEED_UP_FACTOR
        while not abort.is_set():
            remaining = deadline - time.time()
            if remaining <= 0:
                return
            time.sleep(min(remaining, STATUS_INTERVAL_S))
            self._emit()

    def _emit(self) -> None:
        # Never called with self._lock held: the serial simulator takes its own lock here
        # and then reads our status back.
        self._emit_status_packet()


def _exposure_and_readout_us(program: sp.SequencerProgram, channel: sp.SeqChannelSpec) -> Tuple[int, int]:
    """(trigger to exposure end, readout after it) of the slowest camera in this channel's mask, in us."""
    exposure_us, readout_us = 0, 0
    for camera_id in cameras_in_mask(channel.camera_mask):
        camera = program.cameras[camera_id]
        exposure_us = max(exposure_us, channel.illum_lead_us + camera.strobe_delay_us + channel.exposure_us)
        readout_us = max(readout_us, camera.readout_time_us)
    return exposure_us, readout_us


def _frame_time_s(program: sp.SequencerProgram, channel: sp.SeqChannelSpec) -> float:
    """Coarse per-frame dwell: the slowest camera in this channel's mask."""
    worst_us = 0
    for camera_id in cameras_in_mask(channel.camera_mask):
        camera = program.cameras[camera_id]
        worst_us = max(
            worst_us, channel.illum_lead_us + camera.strobe_delay_us + channel.exposure_us + camera.readout_time_us
        )
    return worst_us / 1e6
