"""Controller-only check of the hardware sequencer's serial transport.

Needs ONLY a controller on USB — no camera, no scope, no light, no motors. It drives the real
firmware through every transport path and prints PASS / FAIL per check:

    upload + commit, run, run again with a new stack start, a corrupted upload (CRC), run without
    a committed program, a stack that leaves the DAC range, recovery after a failure, cancel
    mid-run, a command refused mid-run, TURN_OFF_ALL_PORTS mid-run, heartbeats during a run.

Why it exists: the firmware's transport callbacks (commands/sequence_commands.cpp) are Arduino-side
code. They are compiled in CI and mirrored by the Python simulator, but before this script ran
against a controller they had never been EXECUTED.

What it touches on the controller:
  - one DAC80508 channel, stepped as the "stack axis". YOU choose it with --stack-dac; there is no
    default, because channel 7 is the real objective piezo on a microscope (it WOULD move) and the
    script will not guess which output is safe on your bench;
  - camera trigger output 0 (pin 19 on the new controller, pin 29 on previous ones) pulses —
    harmless with no camera attached;
  - NO illumination port (the programs use TTL mask 0) and no laser intensity DAC, so the laser
    interlock state does not matter; no stepper moves.

USAGE (from software/, with the Squid GUI closed — only one process can hold the serial port):

    python -m tools.sequencer_transport_check --stack-dac 6
    python -m tools.sequencer_transport_check --stack-dac 6 --simulated     # dry run, no hardware
    python -m tools.sequencer_transport_check --stack-dac 6 --soak 200      # + 200 runs back to back
    python -m tools.sequencer_transport_check --stack-dac 6 --ready-line-unconnected
        # new controller, NOTHING on the camera-ready input (pin 18): measures the level the input
        # idles at, checks the gate in both polarities, and checks that an unplugged cable would
        # read NOT READY. Reads the pin only; it drives nothing.

Flash the sequencer branch's firmware first, from firmware/controller:
    pio run -e teensy41_newctrl -t upload      (new controller: trigger pin 19, ready pin 18)
    pio run -e teensy41 -t upload              (previous controllers)

THE Z STEPPER AS THE STACK AXIS (--stack-axis z)
------------------------------------------------
A second list of checks, for a controller whose firmware runs a stack on the Z stepper. THIS MOVES Z.

    python -m tools.sequencer_transport_check --stack-axis z --simulated          # dry run, no hardware
    python -m tools.sequencer_transport_check --stack-axis z                      # a real controller
    python -m tools.sequencer_transport_check --stack-axis z --wheel              # + the focus wheel checks
    python -m tools.sequencer_transport_check --stack-axis z --z-step-usteps -16  # step downward

What moves: the Z stepper, in steps of --z-step-usteps (16 by default, 8 to 64; the sign is the direction),
by at most 11 steps from where it stands when the tool starts (176 usteps: about 17 um at 10 667
usteps/mm). Check where that leads before you start - the objective must have that much room. On a real
controller the tool says the travel and waits for you to type "move" (--yes skips the question). With
--wheel, Z also moves by whatever you turn the wheel in the one check that asks you to; the tool then moves
Z back. Every check ends with Z back on the counter the tool found it at.

What it needs: Z configured since power-up (microstepping, currents, limits) by a GUI session. The tool does
not reset or initialize the controller, and it changes no limit. Like every connection, opening the port
sends TURN_OFF_ALL_PORTS (the version handshake), this computer's limit-switch configuration and focus
wheel power-up mode, and a panel unlock; the first check turns encoder reporting for Z off, so that the
status packet's Z field is the motor counter.

How it protects the stage:
  - the limit check asks for a stack no Z can travel (65 535 planes: about 98 mm at 16 usteps) and expects
    the controller to refuse it before anything moves. If the controller starts it instead, the tool
    aborts the run within a fraction of a second and stops;
  - it stops at the first check that leaves Z anywhere but where that check should leave it, or that
    fails in a way it did not expect: no later check runs, and it prints where Z is;
  - firmware that refuses a stepper stack on Z (sequencer firmware from before this binding) stops the
    list at the upload, before any run;
  - Ctrl-C aborts a running sequence (TURN_OFF_ALL_PORTS) before the tool leaves.

What the stop checks look at: after a failure Z has to be where the run was - the plane of the last frame,
or between it and the next - and still there a second later. Standing still inside the stack is not
enough: firmware without the run-end hand-over drives a stopped Z straight back to where it stood before
the run, and Z then sits still on its start. On a real controller one more check makes a run fail while
Z is travelling between two planes (a wait timeout shorter than one step's move) and expects Z to stay
where that stopped it; the simulators cannot answer it, because a simulated move takes no time.

--wheel adds two checks that need a person at the control panel: the wheel moves Z outside a run (if it
does not, the next check would prove nothing and is not run), and the wheel during a run moves nothing.
The tool says when to turn and when to stop; a wheel still turning after "STOP" moves Z once the run is
over, which the tool cannot tell from a fault and reports as one.
"""

import argparse
import logging
import sys
import time
from typing import Callable, List, Optional, Sequence, Tuple

import control.microcontroller as microcontroller
from control._def import AXIS, ENCODER_REPORTING
from control.core.sequenced_acquisition import camera_record
from control.firmware_sim_serial import FirmwareSimSerial
import squid.logging
from control.microcontroller import CommandAborted
from control.sequencer_program import (
    NONE_ID,
    Order,
    SeqCameraSpec,
    SeqChannelSpec,
    SeqError,
    SeqLoopSpec,
    SeqState,
    SequencerProgram,
    StackAxisType,
    TriggerMode,
    crc16_ccitt_false,
    split_words,
)

MID_RANGE = 32768
DZ_LSB = 218  # ~1 um on a 300 um piezo
EXPOSURES_US = (20_000, 50_000)
WAIT_TIMEOUT_US = 2_000_000
# What a real acquisition puts in the camera record - asked of the code that builds it, not restated.
ACQUISITION_READY_ACTIVE_HIGH = camera_record(
    use_ready_line=True, strobe_delay_ms=0.0, readout_ms=0.0
).ready_active_high


def make_program(
    stack_dac: int, n_layers: int, ready_line: int = NONE_ID, ready_active_high: bool = True
) -> SequencerProgram:
    return SequencerProgram(
        loop=SeqLoopSpec(
            stack_axis_type=StackAxisType.PIEZO,
            stack_axis_id=stack_dac,
            dz=DZ_LSB,
            n_layers=n_layers,
            order=Order.CHANNELS_INNER,
            z_settle_us=20_000,
            return_to_start=True,
        ),
        channels=[SeqChannelSpec(exposure_us=exposure, camera_mask=1, illum_ttl_mask=0) for exposure in EXPOSURES_US],
        cameras=[
            SeqCameraSpec(
                trigger_mode=TriggerMode.LEVEL,
                ready_line=ready_line,  # NONE_ID = timing model: no camera is attached
                ready_active_high=ready_active_high,
                readout_overlap_safe=True,
                strobe_delay_us=300,
                readout_time_us=25_000,
            )
        ],
        wait_timeout_us=WAIT_TIMEOUT_US,
    )


# --- the Z stepper as the stack axis (--stack-axis z) ---
Z_STEP_DEFAULT_USTEPS = 16
# The step the tool accepts. Not below 8: 65 534 steps must be a stack no Z can travel (49 mm at 8), or the
# refusal check would ask for something the limits allow. Not above 64: Z moves 11 steps, and a typing slip
# (1600 for 16) would be millimetres under an objective.
Z_STEP_MIN_USTEPS = 8
Z_STEP_MAX_USTEPS = 64
Z_SETTLE_US = 20_000
Z_LONG_SETTLE_US = 120_000  # the settle check: this much per plane must show in the run's duration
LONG_LAYERS = 12  # the long program: 12 planes x 2 channels, so 11 steps of travel
LONG_EXPOSURE_US = 250_000  # ... about 6.6 s, time to turn the wheel or to send an abort mid-run
UNREACHABLE_LAYERS = 65_535  # x one channel: the stack no Z can travel (the most planes a program holds)
HOLD_S = 1.0  # how long Z must stay put after a run before "left where the run ended" counts
# An abort or a cancel is sent when the long run reports this many frames fired: the first frame of its
# third plane (about 1.1 s in). Counted in frames, not in seconds: where the run is after a set time
# depends on the host's clock, and before Z has left the first plane the abort check can tell nothing.
MID_RUN_FRAMES = 5
WHEEL_WAIT_S = 15.0  # how long the operator has to turn the wheel outside a run
STILL_S = 0.5  # two Z readings this far apart that agree: the wheel has been let go
REFUSAL_WINDOW_S = 0.15  # a stack the controller must refuse is aborted if it has not answered by then
# The settle check: the longer settle must add between these fractions of what it adds on paper.
SETTLE_BAND = (0.7, 1.5)
# Wait timeouts for the failure-while-moving check, longest first: the run times out this long after it
# commanded the step to the second plane. The first one that catches Z between the two planes is enough.
MID_MOVE_TIMEOUTS_US = (8000, 4000, 2000, 1000, 500)
# The firmware's power-up Z limits (+/-20 mm at 10 667 usteps/mm): what the simulated controller is given,
# standing in for a controller a GUI session has configured.
SIMULATED_Z_LIMIT_USTEPS = 213_333


def make_z_program(
    dz: int,
    n_layers: int,
    *,
    return_to_start: bool,
    z_settle_us: int = Z_SETTLE_US,
    exposures_us: Sequence[int] = EXPOSURES_US,
    ready_line: int = NONE_ID,
    ready_active_high: bool = True,
    stack_axis_id: int = AXIS.Z,
    wait_timeout_us: int = WAIT_TIMEOUT_US,
) -> SequencerProgram:
    """A stack on a stepper axis (Z unless told otherwise), one channel per exposure, no light."""
    return SequencerProgram(
        loop=SeqLoopSpec(
            stack_axis_type=StackAxisType.STEPPER,
            stack_axis_id=stack_axis_id,
            dz=dz,
            n_layers=n_layers,
            order=Order.CHANNELS_INNER,
            z_settle_us=z_settle_us,
            return_to_start=return_to_start,
        ),
        channels=[SeqChannelSpec(exposure_us=exposure, camera_mask=1, illum_ttl_mask=0) for exposure in exposures_us],
        cameras=[
            SeqCameraSpec(
                trigger_mode=TriggerMode.LEVEL,
                ready_line=ready_line,
                ready_active_high=ready_active_high,
                readout_overlap_safe=True,
                strobe_delay_us=300,
                readout_time_us=25_000,
            )
        ],
        wait_timeout_us=wait_timeout_us,
    )


def simulated_z_controller() -> FirmwareSimSerial:
    """The simulated controller of `--stack-axis z --simulated`: the firmware simulator (it models the focus
    wheel), firmware 2.0, with the Z limits a configured controller has."""
    serial = FirmwareSimSerial(strict=True, firmware_version=(2, 0))
    serial.z_neg_limit, serial.z_pos_limit = -SIMULATED_Z_LIMIT_USTEPS, SIMULATED_Z_LIMIT_USTEPS
    return serial


def confirm_z_travel(z_step: int, ask: Optional[Callable[[str], str]] = None) -> bool:
    """Before a real Z moves: say how far, and go on only when the operator types "move"."""
    travel = (LONG_LAYERS - 1) * abs(z_step)
    answer = (ask or input)(
        f"\n  Z will move in steps of {z_step:+d} usteps, by at most {travel} usteps from where it stands now, and "
        "back.\n  Check which way that moves the objective and that it has that much room.\n"
        '  Type "move" to start, anything else to leave: '
    )
    return answer.strip().lower() == "move"


class StatusWatch:
    """Every status packet's sequencer state and Z counter, in arrival order, from construction to stop().

    Taken in the driver's per-packet callback, so no packet is missed (the controller sends one every 10 ms).
    """

    def __init__(self, mcu: microcontroller.Microcontroller):
        self._mcu = mcu
        self.samples: List[Tuple[Optional[SeqState], int]] = []
        self._previous = mcu.new_packet_callback_external
        mcu.new_packet_callback_external = self._on_packet

    def _on_packet(self, mcu) -> None:
        status = mcu.seq_status
        self.samples.append((None if status is None else status.state, mcu.get_pos()[2]))
        if self._previous is not None:
            self._previous(mcu)

    def stop(self) -> "StatusWatch":
        self._mcu.new_packet_callback_external = self._previous
        return self

    def states(self) -> List[SeqState]:
        """The distinct states, in the order they were first reported one after the other."""
        seen: List[SeqState] = []
        for state, _ in self.samples:
            if state is not None and (not seen or seen[-1] != state):
                seen.append(state)
        return seen

    def z_while_stepping(self) -> List[int]:
        """Z in every packet that reported the run stepping through its planes (not its return move)."""
        return [z for state, z in self.samples if state in (SeqState.WAIT_HW, SeqState.EXPOSING)]


class WheelOperator:
    """Who turns the control panel's focus wheel when a check asks for it."""

    def turn_now(self, prompt: str) -> None:
        raise NotImplementedError

    def stop_now(self, prompt: str) -> None:
        raise NotImplementedError

    def confirm(self, question: str) -> bool:
        raise NotImplementedError


class ConsoleWheelOperator(WheelOperator):
    """A person at the panel of a real controller."""

    def turn_now(self, prompt: str) -> None:
        print(f"\n  >>> {prompt}", flush=True)

    def stop_now(self, prompt: str) -> None:
        print(f"  >>> {prompt}", flush=True)

    def confirm(self, question: str) -> bool:
        return input(f"  >>> {question} [y/N] ").strip().lower() == "y"


class SimulatedWheelOperator(WheelOperator):
    """The firmware simulator's wheel: one nudge against the stack's direction. 7 ticks: not a multiple of
    the plane spacing, so a nudge that got through cannot be mistaken for a plane.

    Outside a run the nudge is made at once. During a run the run makes it itself, as its next frame
    fires: the run's next Z move is then a whole exposure away, so a wheel that does move Z shows in that
    exposure's status packets, and the nudge is inside the run whatever the host's clock does."""

    def __init__(self, serial: FirmwareSimSerial, z_step: int):
        self._serial = serial
        self._ticks = -7 if z_step > 0 else 7
        self._turned_in_run = False
        self._waiting: Optional[Callable[[int], None]] = None  # the hook of a nudge that waits for a frame
        self._trigger_before: Optional[Callable[[int], None]] = None

    def turn_now(self, prompt: str) -> None:
        sequencer = self._serial.sequencer
        self._turned_in_run = False
        if not sequencer.running():
            self._serial.turn_focus_wheel(self._ticks)
            return
        camera_trigger = sequencer.on_hardware_trigger

        def nudge_as_the_frame_fires(camera_id: int) -> None:
            sequencer.on_hardware_trigger = camera_trigger
            self._waiting = None
            self._turned_in_run = True
            self._serial.turn_focus_wheel(self._ticks)
            if camera_trigger is not None:
                camera_trigger(camera_id)

        self._waiting, self._trigger_before = nudge_as_the_frame_fires, camera_trigger
        sequencer.on_hardware_trigger = nudge_as_the_frame_fires

    def stop_now(self, prompt: str) -> None:
        """Hands off: a nudge that found no frame to land on is not made later, outside the run."""
        sequencer = self._serial.sequencer
        if self._waiting is not None and sequencer.on_hardware_trigger is self._waiting:
            sequencer.on_hardware_trigger = self._trigger_before
        self._waiting = None

    def confirm(self, question: str) -> bool:
        return self._turned_in_run


class StopChecks(Exception):
    """A Z check found the controller in a state the following checks must not run in."""


def settle_verdict(slow_s: float, fast_s: float) -> str:
    """'' when a run with the long settle took about as much longer as its settles add, else what is wrong.

    Six planes and the return move each wait the settle. Host wall time, so a smoke check of the duration
    only: the order (move, settle, trigger) is the firmware's native tests' business."""
    expected = 7 * (Z_LONG_SETTLE_US - Z_SETTLE_US) / 1e6
    extra = slow_s - fast_s
    if not SETTLE_BAND[0] * expected <= extra <= SETTLE_BAND[1] * expected:
        return f"the longer settle added {extra * 1000:.0f} ms, expected about {expected * 1000:.0f} ms"
    return ""


SOAK_LATE_MS = 100  # a run this much slower than the median counts as late
SOAK_STALL_MS = 1000  # a run this much slower than the median fails the soak on its own
SOAK_LATE_FRACTION = 0.001  # more late runs than this (and more than one) is a pattern, not a hiccup


def soak_verdict(durations_ms: List[float]) -> str:
    """'' when the spread of run times is healthy, else what is wrong with it.

    The times are HOST wall times: a run the controller finished on time is still reported late when
    the OS schedules the reader late or USB hiccups. Over a three-hour soak that happens now and then
    (bench 2026-09-20, Windows: one 597 ms run among 24,000 at a 385 ms median). One of those is not
    the controller stalling; a run that is a whole second late is, and so is a steady trickle of
    late runs.
    """
    ordered = sorted(durations_ms)
    median = ordered[len(ordered) // 2]
    if ordered[-1] > median + SOAK_STALL_MS:
        return f"slowest run took {ordered[-1]:.0f} ms against a median of {median:.0f} ms: something stalled"
    late = sum(1 for d in ordered if d > median + SOAK_LATE_MS)
    if late > max(1, int(len(ordered) * SOAK_LATE_FRACTION)):
        return (
            f"{late} of {len(ordered)} runs were more than {SOAK_LATE_MS} ms slower than the median ({median:.0f} ms)"
        )
    return ""


class CorruptionCounter(logging.Handler):
    """Counts the driver's "Bad checksum" warnings: bytes on the protocol port that are not a packet.

    The port carries a binary protocol and nothing else. The first run of this script on a real
    controller found a library printing text on it (FastLED's debug log, after FastLED.show());
    the checks only saw the consequences - a lost ack, a bogus status - so count the cause.
    """

    def __init__(self):
        super().__init__(level=logging.WARNING)
        self.count = 0

    def emit(self, record: logging.LogRecord) -> None:
        if "Bad checksum" in record.getMessage():
            self.count += 1


class Checker:
    def __init__(
        self,
        mcu: microcontroller.Microcontroller,
        stack_dac: int,
        soak_runs: int,
        ready_line_unconnected: bool,
        corruption: CorruptionCounter,
        *,
        stack_axis: str = "dac",
        z_step: int = Z_STEP_DEFAULT_USTEPS,
        long_layers: int = LONG_LAYERS,
        wheel: Optional[WheelOperator] = None,
        real_controller: bool = False,
    ):
        self.mcu = mcu
        self.stack_dac = stack_dac
        self.soak_runs = soak_runs
        self.ready_line_unconnected = ready_line_unconnected
        self.ready_idle_high: Optional[bool] = None  # measured by probe_ready_line
        self.corruption = corruption
        self.results: List[Tuple[str, bool, str]] = []
        # --stack-axis z
        self.stack_axis = stack_axis
        self.z_step = z_step
        self.long_layers = long_layers
        self.wheel = wheel
        self.real_controller = real_controller  # adds the checks no simulator can answer
        self.z_start: Optional[int] = None  # the counter Z was found at; every check leaves Z there
        self.wheel_moves_z: Optional[bool] = None  # the positive control of the wheel checks
        self.stopped = ""  # why the Z list stopped early, '' when it ran to its end

    # --- helpers ---------------------------------------------------------------------------

    def status(self):
        time.sleep(0.05)  # let one more 10 ms status packet arrive after the command completed
        return self.mcu.seq_status

    def expect_status(self, state: SeqState, error: SeqError, frames=None) -> str:
        status = self.status()
        problems = []
        if status is None:
            return "no sequencer status received"
        if status.state != state:
            problems.append(f"state {status.state!r}, expected {state!r}")
        if status.error != error:
            problems.append(f"error {status.error!r} (detail {status.detail}), expected {error!r}")
        if frames is not None and not frames(status.frames_fired):
            problems.append(f"frames_fired {status.frames_fired}")
        return "; ".join(problems)

    def wait_until_frames_fired(self, frames: int, timeout_s: float) -> bool:
        """Whether the run that is on now reported at least `frames` frames fired within the timeout. Only
        a packet from a run in progress counts: until the new run's first packet, the status is the one
        the run before it ended with."""
        in_progress = (SeqState.PREP, SeqState.WAIT_HW, SeqState.EXPOSING)
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            status = self.mcu.seq_status
            if status is not None and status.state in in_progress and status.frames_fired >= frames:
                return True
            time.sleep(0.005)
        return False

    def run_and_wait(self, stack_start: int, timeout_s: float, channel: Optional[int] = None) -> float:
        started = time.time()
        self.mcu.seq_run(stack_start, channel)
        self.mcu.wait_till_operation_is_completed(timeout_s)
        return time.time() - started

    def check(self, name: str, fn: Callable[[], str]) -> None:
        """fn returns '' on success or a description of what was wrong."""
        try:
            problem = fn()
        except Exception as e:  # a check must never stop the ones after it
            problem = f"unexpected {type(e).__name__}: {e}"
        ok = not problem
        self.results.append((name, ok, problem))
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + ("" if ok else f"\n         -> {problem}"))

    # --- the checks ------------------------------------------------------------------------

    def has_sequencer(self) -> str:
        # Asked, not read off the version number: master firmware is numbered independently of this
        # feature, and firmware without the sequencer completes every SEQ_* opcode (callback_default).
        if not self.mcu.supports_hardware_sequencer():
            version = self.mcu.firmware_version
            return (
                f"the controller (firmware {version[0]}.{version[1]}) completed an empty SEQ_COMMIT instead of "
                "refusing it: it has no hardware sequencer and would silently ignore a sequence. Flash the "
                "sequencer branch first."
            )
        return ""

    def upload(self, n_layers: int) -> Callable[[], str]:
        def fn() -> str:
            self.mcu.seq_upload(make_program(self.stack_dac, n_layers))
            return ""

        return fn

    def normal_run(self) -> str:
        elapsed = self.run_and_wait(MID_RANGE, 10)
        problem = self.expect_status(SeqState.DONE, SeqError.NONE, lambda n: n == 6)
        # 3 layers x (20.3 + 50.3 ms exposure, each followed by ~25 ms readout / 20 ms settle)
        print(f"         3 layers x 2 channels took {elapsed * 1000:.0f} ms (expect roughly 350-500 ms)")
        if not problem and not 0.25 < elapsed < 1.5:
            problem = f"run took {elapsed:.2f} s, outside 0.25-1.5 s"
        return problem

    def run_again_new_start(self) -> str:
        self.run_and_wait(MID_RANGE + 1000, 10)
        return self.expect_status(SeqState.DONE, SeqError.NONE, lambda n: n == 6)

    def run_one_channel(self) -> str:
        # SEQ_RUN channel selector (wire v3): channel 1 of the 2-channel program alone - 3 frames.
        elapsed = self.run_and_wait(MID_RANGE, 10, channel=1)
        problem = self.expect_status(SeqState.DONE, SeqError.NONE, lambda n: n == 3)
        print(f"         3 layers x 1 selected channel took {elapsed * 1000:.0f} ms")
        return problem

    def run_bad_channel(self) -> str:
        try:
            self.run_and_wait(MID_RANGE, 5, channel=2)  # the program has channels 0 and 1
        except CommandAborted:
            return self.expect_status(SeqState.FAILED, SeqError.BAD_CHANNEL, lambda n: n == 0)
        return "a channel past the program was accepted"

    def corrupted_upload(self) -> str:
        staged = make_program(self.stack_dac, 3).pack()
        for index, data in split_words(staged):
            cmd = bytearray(self.mcu.tx_buffer_length)
            cmd[1] = microcontroller.CMD_SET.SEQ_WRITE
            cmd[2] = index
            cmd[3:7] = data
            self.mcu.send_command(cmd)
            self.mcu.wait_till_operation_is_completed(2)
        bad_crc = crc16_ccitt_false(staged) ^ 0x5555
        cmd = bytearray(self.mcu.tx_buffer_length)
        cmd[1] = microcontroller.CMD_SET.SEQ_COMMIT
        cmd[2], cmd[3] = (len(staged) >> 8) & 0xFF, len(staged) & 0xFF
        cmd[4], cmd[5] = (bad_crc >> 8) & 0xFF, bad_crc & 0xFF
        self.mcu.send_command(cmd)
        try:
            self.mcu.wait_till_operation_is_completed(2)
        except CommandAborted:
            status = self.status()
            if status is None or status.error != SeqError.BAD_PROGRAM or status.detail != 3:
                return f"commit was refused, but the status says {status!r} (expected BAD_PROGRAM, detail 3 = CRC)"
            return ""
        return "a commit with a WRONG CRC was accepted"

    def run_without_commit(self) -> str:
        try:
            self.run_and_wait(MID_RANGE, 5)
        except CommandAborted:
            status = self.status()
            return "" if status is not None and status.error == SeqError.NOT_COMMITTED else f"status {status!r}"
        return "SEQ_RUN was accepted although the last commit failed"

    def stack_out_of_range(self) -> str:
        try:
            self.run_and_wait(65535, 5)  # dz > 0: the second layer would pass 65535
        except CommandAborted:
            return self.expect_status(SeqState.FAILED, SeqError.STACK_OUT_OF_RANGE, lambda n: n == 0)
        return "a stack leaving the DAC range was accepted"

    def refused_command_mid_run(self) -> str:
        self.mcu.seq_run(MID_RANGE)
        time.sleep(0.05)
        # Refused by the dispatcher's allow-table. If the firmware failed to refuse it, all it
        # does is write the same spare DAC the run is already stepping.
        self.mcu.analog_write_onboard_DAC(self.stack_dac, MID_RANGE)
        try:
            self.mcu.wait_till_operation_is_completed(10)
        except CommandAborted:
            return self.expect_status(SeqState.DONE, SeqError.NONE, lambda n: n == 6)
        return "a DAC write during a run was NOT refused"

    def heartbeats_mid_run(self) -> str:
        self.mcu.seq_run(MID_RANGE)
        for _ in range(5):
            time.sleep(0.05)
            self.mcu.send_heartbeat()
        self.mcu.wait_till_operation_is_completed(10)
        return self.expect_status(SeqState.DONE, SeqError.NONE, lambda n: n == 6)

    def cancel_mid_run(self) -> str:
        self.mcu.seq_run(MID_RANGE)
        time.sleep(0.5)
        self.mcu.seq_cancel()
        self.mcu.wait_till_operation_is_completed(10)
        return self.expect_status(SeqState.DONE, SeqError.CANCELED, lambda n: 0 < n < 120)

    def turn_off_all_ports_mid_run(self) -> str:
        self.mcu.seq_run(MID_RANGE)
        time.sleep(0.5)
        self.mcu.turn_off_all_ports()  # a safety command must itself SUCCEED...
        self.mcu.wait_till_operation_is_completed(10)
        # ...while the status says the run did not.
        return self.expect_status(SeqState.FAILED, SeqError.HOST_ABORT, lambda n: 0 < n < 120)

    def probe_ready_line(self) -> str:
        """With nothing connected the ready input sits at ONE level and never changes.

        Gated on the OTHER level, the line never reads ready: the run must fire nothing, give up
        after wait_timeout_us and say WAIT_TIMEOUT. Gated on the level it idles at, the line reads
        ready but never goes BUSY after the first trigger - a stuck line - so the run must fire
        exactly one frame and stop with READY_LINE_STUCK naming camera 0 (the stuck ready-line check). A run
        that completes means the firmware predates that check, or something IS driving the input.
        """
        timeout_s = WAIT_TIMEOUT_US / 1e6
        stuck_at = []  # the polarity (active_high) under which the line read ready-and-stuck
        for active_high in (True, False):
            level = "HIGH" if active_high else "LOW"
            self.mcu.seq_upload(make_program(self.stack_dac, 3, ready_line=0, ready_active_high=active_high))
            started = time.time()
            try:
                self.run_and_wait(MID_RANGE, 10)
            except CommandAborted:
                elapsed = time.time() - started
                status = self.status()
                if status is not None and status.error == SeqError.READY_LINE_STUCK:
                    problem = self.expect_status(SeqState.FAILED, SeqError.READY_LINE_STUCK, lambda n: n == 1)
                    if not problem and status.detail != 0:
                        problem = f"READY_LINE_STUCK names camera {status.detail}, expected camera 0"
                    if problem:
                        return f"gated on {level}: {problem}"
                    stuck_at.append(active_high)
                    continue
                problem = self.expect_status(SeqState.FAILED, SeqError.WAIT_TIMEOUT, lambda n: n == 0)
                if not problem and not timeout_s - 0.2 < elapsed < timeout_s + 0.5:
                    problem = f"gave up after {elapsed:.2f} s, expected about {timeout_s:.0f} s"
                if problem:
                    return f"gated on {level}: {problem}"
                continue
            return (
                f"gated on {level} the run COMPLETED: either this firmware has no stuck ready-line check "
                "(rebuild and flash the current branch), or something is driving the ready input - unplug it"
            )
        if len(stuck_at) == 2:
            return "READY_LINE_STUCK gated on HIGH and gated on LOW: the ready input is not at a steady level"
        if not stuck_at:
            return "WAIT_TIMEOUT gated on HIGH and gated on LOW: the ready input is not at a steady level"
        self.ready_idle_high = stuck_at[0]
        idle = "HIGH" if self.ready_idle_high else "LOW"
        print(
            f"         the unconnected ready input idles {idle}; gated on {idle} the run fired one frame and stopped "
            f"with READY_LINE_STUCK, gated on the other level it fired nothing and gave up after {timeout_s:.0f} s"
        )
        return ""

    def unconnected_ready_line_fails_safe(self) -> str:
        if self.ready_idle_high is None:
            return "not determined: the ready-line probe above did not pass"
        if self.ready_idle_high == ACQUISITION_READY_ACTIVE_HIGH:
            return (
                "an unplugged or broken ready cable reads READY on this controller: the acquisition treats "
                f"{'HIGH' if ACQUISITION_READY_ACTIVE_HIGH else 'LOW'} as ready and the input idles there. A gated run "
                "would not time out; it would trigger without waiting for the camera. FIRST make sure the input "
                "really is unconnected: a camera output wired to it drives the line (an unconfigured Hamamatsu "
                "output sits LOW) and this check then measures the camera, not the board - unplug it and rerun"
            )
        return ""

    def soak(self) -> str:
        """Many runs back to back, as an acquisition sends them: one SEQ_RUN per FOV, no re-upload."""
        durations_ms = []
        for index in range(self.soak_runs):
            durations_ms.append(self.run_and_wait(MID_RANGE + (index % 50) * 100, 10) * 1000)
            problem = self.expect_status(SeqState.DONE, SeqError.NONE, lambda n: n == 6)
            if problem:
                return f"run {index + 1} of {self.soak_runs}: {problem}"
        durations_ms.sort()
        median = durations_ms[len(durations_ms) // 2]
        late = sum(1 for d in durations_ms if d > median + SOAK_LATE_MS)
        print(
            f"         {self.soak_runs} runs: min {durations_ms[0]:.0f} / median {median:.0f} / "
            f"max {durations_ms[-1]:.0f} ms, {late} more than {SOAK_LATE_MS} ms late "
            "(host wall time; status packets arrive every 10 ms)"
        )
        return soak_verdict(durations_ms)

    def no_corrupted_packets(self) -> str:
        if self.corruption.count:
            return (
                f"{self.corruption.count} corrupted packets: something other than the protocol wrote to the serial "
                "port (rerun with --verbose to see the bytes; text decodes as ASCII)"
            )
        return ""

    # --- the Z stepper as the stack axis ---------------------------------------------------

    def z(self) -> int:
        """The Z counter now, from a packet that answers a command sent now: the simulators send a packet only
        when asked, and a real controller's stream is then at least as fresh. The command changes nothing
        (encoder reporting for Z off, which the first check set). Not a heartbeat: its answer keeps the status
        of the command before it, so after a refusal the list checks it would read as a failure."""
        self.mcu.set_encoder_reporting(AXIS.Z, ENCODER_REPORTING.OFF)
        self.mcu.wait_till_operation_is_completed(2)
        time.sleep(0.05)  # the driver marks a command complete just before it stores that packet's position
        return self.mcu.get_pos()[2]

    def z_plane(self, layer: int) -> int:
        return self.z_start + layer * self.z_step

    def move_z_back(self) -> None:
        """A plain host move to the counter Z was found at."""
        self.mcu.move_z_to_usteps(self.z_start)
        self.mcu.wait_till_operation_is_completed(10)

    def z_standard(self, return_to_start: bool = True, z_settle_us: int = Z_SETTLE_US) -> SequencerProgram:
        return make_z_program(self.z_step, 3, return_to_start=return_to_start, z_settle_us=z_settle_us)

    def z_long(self) -> SequencerProgram:
        return make_z_program(
            self.z_step, self.long_layers, return_to_start=True, exposures_us=(LONG_EXPOSURE_US, LONG_EXPOSURE_US)
        )

    def long_run_s(self) -> float:
        return 2 * self.long_layers * (LONG_EXPOSURE_US + 25_300) / 1e6

    def check_z(self, name: str, fn: Callable[[], str]) -> bool:
        """A check of the Z list: as check(), and afterwards Z must be back on the counter it was found at.
        False = stop: this check lost Z, or failed in a way the list cannot go on from."""
        stop = ""
        try:
            problem = fn()
        except StopChecks as e:
            problem = stop = str(e)
        except Exception as e:  # with a motor involved, an error nobody expected ends the list
            problem = stop = f"unexpected {type(e).__name__}: {e}"
        try:
            z = self.z()
        except Exception as e:
            z = None
            stop = stop or f"the Z counter could not be read ({type(e).__name__}: {e})"
            problem = problem or stop
        if z is not None and self.z_start is not None and z != self.z_start:
            lost = f"Z is on {z}, not on {self.z_start} where this check should have left it"
            problem = f"{problem}; {lost}" if problem else lost
            stop = stop or lost
        ok = not problem
        self.results.append((name, ok, problem))
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + ("" if ok else f"\n         -> {problem}"))
        if stop:
            self.stopped = stop
            return False
        return True

    def z_reports_counter(self) -> str:
        # ENC_AS_POSITION would put the encoder into the Z field; OFF is the shipping packet. z() sends it.
        self.z_start = self.z()
        print(f"         Z stands on {self.z_start} usteps; a step is {self.z_step:+d} usteps")
        return ""

    def z_has_sequencer(self) -> str:
        problem = self.has_sequencer()
        if problem:
            raise StopChecks(problem)
        return ""

    def z_upload(self, program_of: Callable[[], SequencerProgram]) -> Callable[[], str]:
        def fn() -> str:
            try:
                self.mcu.seq_upload(program_of())
            except CommandAborted as e:
                # Nothing may be run on a controller that did not take the program.
                raise StopChecks(
                    f"the controller refused a stepper stack on Z ({e.seq_status!r}): its firmware does not have "
                    "the Z stepper binding. Flash this branch's firmware first"
                ) from e
            return ""

        return fn

    def z_run_with_return(self) -> str:
        watch = StatusWatch(self.mcu)
        try:
            elapsed = self.run_and_wait(self.z_start, 10)
        finally:
            watch.stop()
        problem = self.expect_status(SeqState.DONE, SeqError.NONE, lambda n: n == 6)
        states = watch.states()
        if not problem and SeqState.RETURNING not in states:
            problem = f"RETURNING was never reported before DONE (states seen: {[state.name for state in states]})"
        print(f"         3 planes x 2 channels and the return took {elapsed * 1000:.0f} ms")
        return problem

    def z_run_without_return(self) -> str:
        self.mcu.seq_upload(self.z_standard(return_to_start=False))
        self.run_and_wait(self.z_start, 10)
        problem = self.expect_status(SeqState.DONE, SeqError.NONE, lambda n: n == 6)
        last = self.z_plane(2)
        at_done = self.z()
        time.sleep(HOLD_S)
        later = self.z()
        if not problem and at_done != last:
            problem = f"at Done Z is on {at_done}, not on the last plane {last}"
        if not problem and later != last:
            problem = f"Z moved after the run ended: on {at_done} at Done, on {later} {HOLD_S:g} s later"
        self.move_z_back()
        return problem

    def z_settle_is_waited(self) -> str:
        self.mcu.seq_upload(self.z_standard(z_settle_us=Z_LONG_SETTLE_US))
        slow = self.run_and_wait(self.z_start, 10)
        problem = self.expect_status(SeqState.DONE, SeqError.NONE, lambda n: n == 6)
        self.mcu.seq_upload(self.z_standard())
        fast = self.run_and_wait(self.z_start, 10)
        problem = problem or self.expect_status(SeqState.DONE, SeqError.NONE, lambda n: n == 6)
        print(
            f"         {Z_LONG_SETTLE_US // 1000} ms settle: {slow * 1000:.0f} ms; {Z_SETTLE_US // 1000} ms: {fast * 1000:.0f} ms"
        )
        return problem or settle_verdict(slow, fast)

    def z_run_one_channel(self) -> str:
        self.run_and_wait(self.z_start, 10, channel=1)
        return self.expect_status(SeqState.DONE, SeqError.NONE, lambda n: n == 3)

    def z_unreachable_stack_is_refused(self) -> str:
        travel = (UNREACHABLE_LAYERS - 1) * abs(self.z_step)
        self.mcu.seq_upload(
            make_z_program(self.z_step, UNREACHABLE_LAYERS, return_to_start=False, exposures_us=EXPOSURES_US[:1])
        )
        self.mcu.seq_run(self.z_start)
        try:
            self.mcu.wait_till_operation_is_completed(REFUSAL_WINDOW_S)
        except CommandAborted:
            return self.expect_status(SeqState.FAILED, SeqError.STACK_OUT_OF_RANGE, lambda n: n == 0)
        except TimeoutError:
            pass
        # No answer within the window. If the controller is stepping Z through a stack of `travel` usteps,
        # it has to stop now; so stop it first, and let its status say afterwards what it was doing. A
        # refusal that was only slow to arrive still reads STACK_OUT_OF_RANGE with no frame fired (the stop
        # does nothing to a run that is not on); a stack that had started reads HOST_ABORT.
        self.mcu.turn_off_all_ports()
        self.mcu.wait_till_operation_is_completed(10)
        if not self.expect_status(SeqState.FAILED, SeqError.STACK_OUT_OF_RANGE, lambda n: n == 0):
            print(f"         refused, but the answer took longer than {REFUSAL_WINDOW_S * 1000:.0f} ms to arrive")
            return ""
        raise StopChecks(
            f"the controller STARTED a stack of {travel} usteps instead of refusing it (no range check against "
            f"the Z limits, or no Z limits set); aborted after {REFUSAL_WINDOW_S * 1000:.0f} ms"
        )

    def z_recovers(self) -> str:
        self.mcu.seq_upload(self.z_standard())
        self.run_and_wait(self.z_start, 10)
        return self.expect_status(SeqState.DONE, SeqError.NONE, lambda n: n == 6)

    def z_stack_on_x_is_refused(self) -> str:
        problem = "a stepper stack on X was ACCEPTED (it was not run)"
        try:
            self.mcu.seq_upload(make_z_program(self.z_step, 3, return_to_start=True, stack_axis_id=AXIS.X))
        except CommandAborted as e:
            status = e.seq_status
            ok = status is not None and status.error == SeqError.BAD_STACK_AXIS and status.detail == AXIS.X
            problem = (
                "" if ok else f"refused, but the status says {status!r} (expected BAD_STACK_AXIS, detail {AXIS.X})"
            )
        self.mcu.seq_upload(self.z_standard())  # X's program must not stay committed, whatever happened
        return problem

    def wheel_moves_z_outside_a_run(self) -> str:
        before = self.z()
        self.wheel.turn_now(f"Turn the focus wheel a little, now (within {WHEEL_WAIT_S:g} s).")
        deadline = time.time() + WHEEL_WAIT_S
        after = before
        while after == before and time.time() < deadline:
            time.sleep(0.1)
            after = self.z()
        self.wheel_moves_z = after != before
        if not self.wheel_moves_z:
            return (
                f"the Z counter did not change within {WHEEL_WAIT_S:g} s: the wheel does not move Z here (routed "
                "to the host, panel locked, or not connected), so the next check cannot tell anything"
            )
        self.wheel.stop_now("Z moved. STOP: take your hand off the wheel.")
        self.wait_until_z_is_still()
        print(f"         the wheel moved Z by {self.z() - before:+d} usteps; moving it back")
        self.move_z_back()
        return ""

    def wait_until_z_is_still(self, timeout_s: float = 10.0) -> None:
        previous = self.z()
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            time.sleep(STILL_S)
            now = self.z()
            if now == previous:
                return
            previous = now
        raise StopChecks(f"Z was still moving {timeout_s:g} s after the wheel should have been let go")

    def wheel_during_run_moves_nothing(self) -> str:
        if not self.wheel_moves_z:
            return "not run: the wheel did not move Z outside a run, so nothing moving here would prove nothing"
        watch = StatusWatch(self.mcu)
        try:
            self.mcu.seq_run(self.z_start)
            self.wheel.turn_now("TURN THE FOCUS WHEEL NOW, back and forth, until this says STOP.")
            time.sleep(self.long_run_s() / 2)
            # Hands off well before the run ends: once it has, the wheel moves Z again, as it should.
            self.wheel.stop_now("STOP: take your hand off the wheel now.")
            self.mcu.wait_till_operation_is_completed(self.long_run_s() + 10)
        finally:
            watch.stop()
        problem = self.expect_status(SeqState.DONE, SeqError.NONE, lambda n: n == 2 * self.long_layers)
        at_done = self.z()
        time.sleep(HOLD_S)
        later = self.z()
        # While the run steps, the counter only ever goes from one plane towards the next: a sample outside
        # the stack, or one that goes back, is something else moving Z.
        direction = 1 if self.z_step > 0 else -1
        low, high = sorted((self.z_start, self.z_plane(self.long_layers - 1)))
        stepping = watch.z_while_stepping()
        outside = [z for z in stepping if not low <= z <= high]
        back = [(a, b) for a, b in zip(stepping, stepping[1:]) if (b - a) * direction < 0]
        if not problem and outside:
            problem = f"during the run Z was on {outside[0]}, outside the stack {low}..{high}: something else moved it"
        if not problem and back:
            problem = f"during the run Z went back from {back[0][0]} to {back[0][1]}: something else moved it"
        if not problem and (at_done != self.z_start or later != self.z_start):
            problem = (
                f"after the run Z is on {at_done}, then {later} ({HOLD_S:g} s later), not on its start {self.z_start}"
            )
        if not problem and not self.wheel.confirm("Did you turn the wheel while the run was on?"):
            problem = "inconclusive: the wheel was not turned during the run"
        return problem

    def z_turn_off_all_ports_mid_run(self) -> str:
        self.mcu.seq_run(self.z_start)
        reached = self.wait_until_frames_fired(MID_RUN_FRAMES, self.long_run_s() + 10)
        self.mcu.turn_off_all_ports()
        self.mcu.wait_till_operation_is_completed(10)
        problem = self.expect_status(SeqState.FAILED, SeqError.HOST_ABORT, lambda n: 0 < n < 2 * self.long_layers)
        if not reached:
            problem = f"the long run never reported {MID_RUN_FRAMES} frames fired" + (
                f" ({problem})" if problem else ""
            )
        status = self.mcu.seq_status
        stopped = self.z()
        time.sleep(HOLD_S)
        later = self.z()
        print(f"         Z stopped on {stopped} ({stopped - self.z_start:+d} usteps from its start); moving it back")
        self.move_z_back()
        if problem:
            return problem
        # Where Z must be: on the plane of the last frame, or on its way to (or on) the next frame's plane.
        # "Inside the stack and not moving" is not enough: a controller that drives a stopped Z back to the
        # target it held before the run does so within one loop pass, and Z then sits still on its start.
        fired = status.frames_fired
        low, high = sorted((self.z_plane((fired - 1) // 2), self.z_plane(min(fired // 2, self.long_layers - 1))))
        if (fired - 1) // 2 == 0:
            return (
                f"inconclusive: the abort landed after {fired} frames, before Z left the first plane, where a stop "
                "that holds and a Z driven back to its start look the same"
            )
        if stopped == self.z_start:
            return (
                f"Z is on its start {self.z_start} after the abort, although {fired} frames had fired and it should "
                f"have stopped on {low}..{high}: it was driven back to the position it held before the run"
            )
        if not low <= stopped <= high:
            return f"Z stopped on {stopped}; with {fired} frames fired it should be on {low}..{high}"
        if later != stopped:
            return f"Z moved after the stop: on {stopped} when the run failed, on {later} {HOLD_S:g} s later"
        return ""

    def z_cancel_mid_run(self) -> str:
        self.mcu.seq_run(self.z_start)
        reached = self.wait_until_frames_fired(MID_RUN_FRAMES, self.long_run_s() + 10)
        self.mcu.seq_cancel()
        self.mcu.wait_till_operation_is_completed(10)
        problem = self.expect_status(SeqState.DONE, SeqError.CANCELED, lambda n: 0 < n < 2 * self.long_layers)
        if not reached:
            problem = f"the long run never reported {MID_RUN_FRAMES} frames fired" + (
                f" ({problem})" if problem else ""
            )
        return problem

    def z_ready_line_stuck_stops_z(self) -> str:
        """A failure in the middle of a stack, on a plane that is not the first. Gated on the level the
        unconnected ready input idles at, the run fires one frame, steps to the second plane, and fails
        READY_LINE_STUCK there (the engine looks at the camera only once Z has arrived and settled). Z must
        stay on that plane. Real controller only: the simulators have no ready line."""
        plane_1 = self.z_plane(1)
        for active_high in (True, False):
            self.mcu.seq_upload(
                make_z_program(
                    self.z_step,
                    3,
                    return_to_start=False,
                    exposures_us=EXPOSURES_US[:1],
                    ready_line=0,
                    ready_active_high=active_high,
                )
            )
            try:
                self.run_and_wait(self.z_start, 10)
            except CommandAborted:
                status = self.status()
                if status is None or status.error != SeqError.READY_LINE_STUCK:
                    self.move_z_back()  # WAIT_TIMEOUT: gated on the other level, nothing but the first plane
                    continue
                stopped = self.z()
                time.sleep(HOLD_S)
                later = self.z()
                self.move_z_back()
                if status.frames_fired != 1:
                    return f"READY_LINE_STUCK after {status.frames_fired} frames, expected 1"
                if stopped == self.z_start:
                    return (
                        f"Z is on its start {self.z_start} after the failure, not on the second plane {plane_1} where "
                        "the run failed: it was driven back to the position it held before the run"
                    )
                if stopped != plane_1:
                    return f"Z is on {stopped} after the failure, not on the second plane {plane_1}"
                if later != stopped:
                    return f"Z moved after the failure: on {stopped} when the run failed, on {later} {HOLD_S:g} s later"
                print(
                    f"         Z stayed on the second plane {stopped} ({stopped - self.z_start:+d} usteps from its start)"
                )
                return ""
            self.move_z_back()
            return "the gated run COMPLETED: something is driving the ready input - unplug it"
        return "READY_LINE_STUCK on neither level: the ready input is not at a steady level"

    def z_failure_mid_move_stops_z(self) -> str:
        """A failure while Z is travelling between two planes: the stop has to hold where it lands.

        A one-channel run with no settle and a wait timeout shorter than one step's move: the first frame
        fires on the start plane, the step to the second plane is commanded, and the run times out
        (WAIT_TIMEOUT) that long afterwards, which stops the motor. Shorter timeouts are tried until Z is
        caught strictly between the two planes. Real controller only: a simulated move takes no time."""
        plane_1 = self.z_plane(1)
        low, high = sorted((self.z_start, plane_1))
        inconclusive = ""
        for index, timeout_us in enumerate(MID_MOVE_TIMEOUTS_US):
            time.sleep(0.2)  # the previous run's camera timing has passed: nothing holds the first frame up
            self.mcu.seq_upload(
                make_z_program(
                    self.z_step,
                    3,
                    return_to_start=False,
                    z_settle_us=0,
                    exposures_us=EXPOSURES_US[:1],
                    wait_timeout_us=timeout_us,
                )
            )
            try:
                self.run_and_wait(self.z_start, 10)
            except CommandAborted:
                status = self.status()
                stopped = self.z()
                time.sleep(HOLD_S)
                later = self.z()
                self.move_z_back()
                if status is None or status.error != SeqError.WAIT_TIMEOUT:
                    return f"with a {timeout_us} us wait timeout the run failed with {status!r}, expected WAIT_TIMEOUT"
                if later != stopped:
                    return f"Z moved after the failure: on {stopped} when the run failed, on {later} {HOLD_S:g} s later"
                if not low <= stopped <= high:
                    return f"Z is on {stopped} after the failure, outside {low}..{high}"
                if status.frames_fired != 1:
                    inconclusive = (
                        f"with a {timeout_us} us wait timeout the run failed after {status.frames_fired} frames, not 1"
                    )
                elif stopped == plane_1:
                    inconclusive = (
                        "Z had reached the second plane within the shortest timeout that let it leave the first"
                    )
                elif stopped == self.z_start and index == 0:
                    return (
                        f"Z is on its start {self.z_start} after a failure {timeout_us} us into its move to {plane_1}: it "
                        "was driven back to the position it held before the run (or the move never started)"
                    )
                elif stopped == self.z_start:
                    inconclusive = f"Z had not left the first plane {timeout_us} us after the step was commanded"
                else:
                    print(
                        f"         Z stopped on {stopped}, {stopped - self.z_start:+d} usteps into a {self.z_step:+d} ustep "
                        f"move ({timeout_us} us wait timeout), and stayed"
                    )
                    return ""
                continue
            self.move_z_back()
            return f"a run with a {timeout_us} us wait timeout COMPLETED: the timeout did not stop it"
        return f"inconclusive: Z was never caught between two planes ({inconclusive})"

    def z_is_where_it_was_found(self) -> str:
        return ""  # check_z() compares Z with the counter it was found at after every check, this one too

    def z_checks(self) -> List[Tuple[str, Callable[[], str]]]:
        checks: List[Tuple[str, Callable[[], str]]] = [
            ("the status packet's Z field is the motor counter (encoder reporting off)", self.z_reports_counter),
            ("firmware has the sequencer (an empty SEQ_COMMIT is refused)", self.z_has_sequencer),
            ("upload + commit a 3-plane x 2-channel program on the Z stepper", self.z_upload(self.z_standard)),
            ("run with the return move: RETURNING before Done, 6 frames, Z back on its start", self.z_run_with_return),
            (
                f"run without the return move: Z on the last plane at Done and still there {HOLD_S:g} s later",
                self.z_run_without_return,
            ),
            ("the settle is part of each plane's time (duration only)", self.z_settle_is_waited),
            ("run channel 1 alone (SEQ_RUN channel selector): Done, 3 frames fired", self.z_run_one_channel),
            (
                "a stack no Z can travel is refused before anything moves (STACK_OUT_OF_RANGE)",
                self.z_unreachable_stack_is_refused,
            ),
            ("the controller recovers: the next run is Done", self.z_recovers),
            ("a stepper stack on X is refused at upload (BAD_STACK_AXIS)", self.z_stack_on_x_is_refused),
            (
                f"upload the long program ({self.long_layers} planes x 2 channels, ~{self.long_run_s():.0f} s)",
                self.z_upload(self.z_long),
            ),
        ]
        if self.wheel is not None:
            checks += [
                (
                    "the focus wheel moves Z outside a run (the control for the next check)",
                    self.wheel_moves_z_outside_a_run,
                ),
                (
                    "the focus wheel during the long run moves nothing, then or afterwards",
                    self.wheel_during_run_moves_nothing,
                ),
            ]
        checks += [
            (
                "TURN_OFF_ALL_PORTS mid-run: Failed / HOST_ABORT, Z stops inside the stack and stays there",
                self.z_turn_off_all_ports_mid_run,
            ),
            ("cancel mid-run: Done / CANCELED, Z back on its start", self.z_cancel_mid_run),
        ]
        if self.real_controller:
            checks.append(
                (
                    "a failure while Z is moving (a wait timeout mid-step) leaves Z where it stopped",
                    self.z_failure_mid_move_stops_z,
                )
            )
        if self.ready_line_unconnected:
            checks.append(
                (
                    "a run that fails on the second plane (READY_LINE_STUCK) leaves Z there",
                    self.z_ready_line_stuck_stops_z,
                )
            )
        checks += [
            ("Z is on the counter it was found at", self.z_is_where_it_was_found),
            ("nothing but protocol packets on the serial port during all of the above", self.no_corrupted_packets),
        ]
        return checks

    def run_z_checks(self) -> bool:
        try:
            for name, fn in self.z_checks():
                if not self.check_z(name, fn):
                    self.make_idle()
                    print(f"\n  STOPPED after this check, nothing further was run: {self.stopped}")
                    print(
                        f"  Z started on {self.z_start}. Move it by hand or from the GUI before running anything else."
                    )
                    return False
        except BaseException:
            # Ctrl-C, or anything else check_z() does not catch: whoever interrupts a tool that is stepping Z
            # expects Z to stop. TURN_OFF_ALL_PORTS aborts a running sequence and is a no-op otherwise.
            self.stop_the_controller()
            raise
        return all(ok for _, ok, _ in self.results)

    def stop_the_controller(self) -> None:
        try:
            self.mcu.turn_off_all_ports()
            self.mcu.wait_till_operation_is_completed(5)
            print(
                f"\n  INTERRUPTED: any running sequence was aborted. Z started on {self.z_start}; it may not be there now."
            )
        except BaseException as e:
            print(f"\n  INTERRUPTED, and the abort could not be confirmed ({type(e).__name__}: {e}). Check Z.")

    def make_idle(self) -> None:
        """The list is being abandoned: a sequence must not be left running behind it."""
        try:
            status = self.mcu.seq_status
            if status is not None and status.state in (SeqState.WAIT_HW, SeqState.EXPOSING, SeqState.RETURNING):
                self.mcu.turn_off_all_ports()
                self.mcu.wait_till_operation_is_completed(10)
        except Exception as e:
            print(f"  could not confirm the controller is idle ({type(e).__name__}: {e})")

    def run_all(self) -> bool:
        if self.stack_axis == "z":
            return self.run_z_checks()
        self.check("firmware has the sequencer (an empty SEQ_COMMIT is refused)", self.has_sequencer)
        if not self.results[-1][1]:
            return False
        self.check("upload + commit a 3-layer x 2-channel program", self.upload(3))
        self.check("run: Done, 6 frames fired, plausible duration", self.normal_run)
        self.check("run again with a new stack start, no re-upload", self.run_again_new_start)
        self.check("run channel 1 alone (SEQ_RUN channel selector): Done, 3 frames fired", self.run_one_channel)
        self.check("a channel past the program is refused before anything moves (BAD_CHANNEL)", self.run_bad_channel)
        self.check("the controller recovers: a run of every channel is Done again", self.run_again_new_start)
        self.check("a commit with a wrong CRC is refused (BAD_PROGRAM, detail 3)", self.corrupted_upload)
        self.check("SEQ_RUN after a failed commit is refused (NOT_COMMITTED)", self.run_without_commit)
        self.check("re-upload after the failed commit", self.upload(3))
        self.check("a stack leaving the DAC range is refused before anything moves", self.stack_out_of_range)
        self.check("the controller recovers: the next run is Done", self.run_again_new_start)
        self.check("a command sent mid-run is refused; the run itself still completes", self.refused_command_mid_run)
        self.check("heartbeats during a run do not disturb it", self.heartbeats_mid_run)
        self.check("upload a long program (60 layers, ~7 s)", self.upload(60))
        self.check("cancel mid-run: Done / CANCELED, partial frame count", self.cancel_mid_run)
        self.check(
            "TURN_OFF_ALL_PORTS mid-run: command succeeds, status Failed / HOST_ABORT", self.turn_off_all_ports_mid_run
        )
        if self.ready_line_unconnected:
            self.check(
                "ready-line gate: WAIT_TIMEOUT on one level, READY_LINE_STUCK on the other",
                self.probe_ready_line,
            )
            self.check(
                "an unconnected ready input reads NOT READY to the acquisition", self.unconnected_ready_line_fails_safe
            )
        self.check("re-upload the short program", self.upload(3))
        self.check("the controller recovers after the aborts", self.run_again_new_start)
        if self.soak_runs:
            self.check(f"soak: {self.soak_runs} runs back to back, every one Done with 6 frames", self.soak)
        self.check("nothing but protocol packets on the serial port during all of the above", self.no_corrupted_packets)
        return all(ok for _, ok, _ in self.results)


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--stack-axis",
        choices=("dac", "z"),
        default="dac",
        help="what the programs step: a DAC80508 channel (--stack-dac; moves no motor), or the Z STEPPER (z; "
        "this MOVES Z - read the module's Z section first)",
    )
    parser.add_argument(
        "--stack-dac",
        type=int,
        default=None,
        choices=range(8),
        help="DAC80508 channel stepped as the stack axis. 7 is the real objective piezo on a microscope.",
    )
    parser.add_argument(
        "--z-step-usteps",
        type=int,
        default=Z_STEP_DEFAULT_USTEPS,
        metavar="N",
        help=f"--stack-axis z: the plane spacing in usteps; the sign is the direction (default {Z_STEP_DEFAULT_USTEPS}, "
        f"{Z_STEP_MIN_USTEPS}..{Z_STEP_MAX_USTEPS} either way). Z moves by at most {LONG_LAYERS - 1} steps from where it stands.",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="--stack-axis z, real controller: do not ask before Z moves (for a scripted bench run)",
    )
    parser.add_argument(
        "--wheel",
        action="store_true",
        help="--stack-axis z, real controller: add the two focus wheel checks, which ask you to turn the wheel",
    )
    parser.add_argument("--simulated", action="store_true", help="dry run against the firmware simulator")
    parser.add_argument("--sn", default=None, help="controller serial number, when several are connected")
    parser.add_argument(
        "--soak",
        type=int,
        default=0,
        metavar="N",
        help="also run the short program N times back to back (~0.45 s each)",
    )
    parser.add_argument(
        "--ready-line-unconnected",
        action="store_true",
        help="new controller only, and ONLY with nothing connected to the camera-ready input (pin 18): "
        "measure the level it idles at, check the gate in both polarities, and check that the idle level "
        "means NOT READY to the acquisition",
    )
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)
    if args.simulated and args.ready_line_unconnected:
        parser.error("--ready-line-unconnected needs a real controller: the simulator does not model ready lines")
    if args.stack_axis == "dac":
        if args.stack_dac is None:
            parser.error("--stack-dac is required (there is no default: see the module text), unless --stack-axis z")
        if args.wheel:
            parser.error("--wheel belongs to --stack-axis z")
    else:
        if args.stack_dac is not None:
            parser.error("--stack-dac does not apply to --stack-axis z")
        if not Z_STEP_MIN_USTEPS <= abs(args.z_step_usteps) <= Z_STEP_MAX_USTEPS:
            parser.error(
                f"--z-step-usteps must be {Z_STEP_MIN_USTEPS}..{Z_STEP_MAX_USTEPS} usteps, up or down: Z moves "
                f"{LONG_LAYERS - 1} steps, and the refusal check needs a stack no Z can travel"
            )
        if args.soak:
            parser.error("--soak runs the DAC list only")
    return args


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.WARNING)
    corruption = CorruptionCounter()
    squid.logging.get_logger().addHandler(corruption)  # before the port opens

    z_mode = args.stack_axis == "z"
    if z_mode and not args.simulated and not args.yes and not confirm_z_travel(args.z_step_usteps):
        print("Nothing was sent to the controller.")
        return 1
    wheel: Optional[WheelOperator] = None
    if z_mode and args.simulated:
        serial_device = simulated_z_controller()
        wheel = SimulatedWheelOperator(serial_device, args.z_step_usteps)  # always, in simulation
    else:
        serial_device = microcontroller.get_microcontroller_serial_device(sn=args.sn, simulated=args.simulated)
        if z_mode and args.wheel:
            wheel = ConsoleWheelOperator()
    mcu = microcontroller.Microcontroller(serial_device, reset_and_initialize=False)
    try:
        where = "SIMULATED" if args.simulated else "real controller"
        if z_mode:
            travel = (LONG_LAYERS - 1) * abs(args.z_step_usteps)
            print(f"Sequencer transport check ({where}), stack axis: the Z STEPPER")
            print(
                f"  Z will move in steps of {args.z_step_usteps:+d} usteps, by at most {travel} usteps from where it "
                "stands, and is left where it was found."
            )
        else:
            print(f"Sequencer transport check ({where}), stack DAC {args.stack_dac}")
        time.sleep(0.2)
        if corruption.count:  # the port can open in the middle of a packet; that is not the controller's doing
            print(f"  note: {corruption.count} corrupted packets while connecting - reported here, not counted below")
            corruption.count = 0
        ok = Checker(
            mcu,
            args.stack_dac,
            args.soak,
            args.ready_line_unconnected,
            corruption,
            stack_axis=args.stack_axis,
            z_step=args.z_step_usteps,
            wheel=wheel,
            real_controller=not args.simulated,
        ).run_all()
    finally:
        mcu.close()
    print("\nRESULT: " + ("all checks passed" if ok else "FAILURES - see above"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
