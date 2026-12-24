"""Hardware-sequenced acquisition — the pure host-side logic.

In a software-sequenced acquisition the host commands every z move, illumination switch and
camera trigger one by one. In a hardware-sequenced one the microcontroller runs the whole
multichannel z-stack at an XY position from ONE program: the host uploads the program once per
acquisition, sends SEQ_RUN once per FOV, and only receives frames.

So everything the per-frame host loop used to do has to be resolved UP FRONT, with exactly the
arithmetic the per-frame commands use today — otherwise a sequenced and a software-sequenced
acquisition of the same sample would differ. This module holds that arithmetic, the decision
whether an acquisition may be sequenced at all (and why not), and the check that decides whether
a finished burst may be saved. Nothing here touches hardware, Qt or the worker.

Design: AI-docs Squid/to-do/2026-09-20-firmware-v2-hardware-sequencer-v1-shim-design.md.
"""

import dataclasses
import enum
from typing import List, Optional, Sequence, Tuple

import numpy as np

from squid.config import AxisConfig

from control.sequencer_program import (
    MAX_CHANNELS,
    MAX_FRAMES,
    NONE_ID,
    Order,
    SeqCameraSpec,
    SeqChannelSpec,
    SeqError,
    SeqLoopSpec,
    SeqState,
    SequencerProgram,
    SequencerStatus,
    StackAxisType,
    TriggerMode,
)

# Illumination source code -> TTL port index. The port index is also the TTL mask bit and the
# DAC80508 channel that carries that port's intensity. NOT sequential: D3 is 14 and D4 is 13
# (firmware/controller/src/utils/illumination_mapping.h).
SOURCE_CODE_TO_PORT = {11: 0, 12: 1, 14: 2, 13: 3, 15: 4}

PIEZO_DAC_ID = 7  # DAC80508 channel wired to the objective piezo (Microcontroller.set_piezo_um)

# O1 (Hongquan, 2026-09-20): "Retry the FOV once, sequenced." - then, the same day: "after a
# failed retry, retry again. if it still failed, pause or fail the acquisition (depending on
# what's supported now) and ask the user to intervene". So: three attempts per FOV, and after the
# third the acquisition cannot decide on its own. Three failures on one FOV look systematic (USB,
# disk, camera, trigger cable); carrying on would produce more suspect data.
MAX_ATTEMPTS_PER_FOV = 3


class BurstOutcome(enum.Enum):
    RETRY = "retry"
    ASK_USER = "ask_user"  # stop and hand the decision to the user (pause when supported, else fail)


class ControllerDidNotStop(RuntimeError):
    """The controller never reported a cancelled run over. Nothing may restart the camera, send another
    SEQ_RUN, move the piezo or the stage, or set the microscope mode under a run that may still be firing
    (MultiPointWorker.hardware_sequence_unresolved); the user has to look at the controller first."""


def outcome_after_failed_burst(attempt: int) -> BurstOutcome:
    """What to do after sequenced attempt number `attempt` (1-based) of a FOV failed."""
    return BurstOutcome.RETRY if attempt < MAX_ATTEMPTS_PER_FOV else BurstOutcome.ASK_USER


def intervention_message(*, region_id, fov, attempts: int, last_reason: str) -> str:
    """What the user is told when a FOV failed every attempt. Pausing an acquisition is not
    supported yet, so the run is stopped and has to be restarted once the cause is fixed."""
    return (
        f"Hardware-sequenced acquisition stopped at region {region_id}, FOV {fov}: the image burst failed "
        f"{attempts} times in a row. Last reason: {last_reason}. Nothing from the failed bursts was saved. "
        "Check the camera connection and its trigger / ready cables, the controller, and free disk space, "
        "then restart the acquisition."
    )


def stack_return_message(*, region_id, fov, why: str) -> str:
    """What the user is told when the Z stage did not come back to a stepper stack's bottom: where Z is, is
    not known, so nothing more is acquired and the worker sends Z no further move."""
    return (
        f"Hardware-sequenced acquisition stopped at region {region_id}, FOV {fov}: the Z stage did not return to "
        f"the stack bottom ({why}). Nothing more was acquired. Check the Z stage, then restart the acquisition."
    )


@dataclasses.dataclass(frozen=True)
class EmissionFilterUnit:
    """The emission filter unit a channel switch moves in the software path
    (LiveController.emission_filter_unit()). Nothing moves it inside a burst."""

    name: str  # "XLight", "Dragonfly", "<type> emission filter wheel" - for the reason given to the user
    applies_iris: bool  # the X-Light also sets its iris values per channel


@dataclasses.dataclass(frozen=True)
class ChannelPlan:
    """One channel of a burst, already resolved by the caller through the SAME path the
    per-frame loop uses (intensity cap, calibration LUT, wavelength -> source code)."""

    name: str
    exposure_ms: float
    source_code: int  # what Microcontroller.set_illumination() would be given
    dac_percent: float  # 0-100, AFTER the calibration LUT
    z_offset_um: float = 0.0
    # What the emission filter unit would be given for this channel (LiveController.apply_emission_filter):
    # the wheel position (None: the channel leaves the wheel where it is) and the X-Light's
    # (illumination, emission) iris values (None: the unit's default).
    filter_position: Optional[int] = None
    iris: Tuple[Optional[float], Optional[float]] = (None, None)


def intensity_percent_to_dac(dac_percent: float, intensity_factor: float) -> int:
    """The DAC code that set_illumination(source, dac_percent) ends up writing.

    Host (Microcontroller.set_illumination) sends int(percent / 100 * 65535); the firmware
    multiplies by illumination_intensity_factor, which the host sent as a whole-percent byte
    (set_dac80508_scaling_factor_for_illumination) and the firmware holds as a float32.
    """
    u16 = int((dac_percent / 100) * 65535)
    if intensity_factor > 1:
        intensity_factor = 1
    if intensity_factor < 0:
        intensity_factor = 0.01
    factor_byte = min(int(round(intensity_factor, 2) * 100), 100)
    return int(np.float32(u16) * (np.float32(factor_byte) / np.float32(100)))


def piezo_um_to_dac(z_um: float, range_um: float, flip: bool) -> int:
    """Microcontroller.set_piezo_um(), as a pure function."""
    dac = int(65535 * (z_um / range_um))
    return 65535 - dac if flip else dac


def piezo_step_lsb(delta_um: float, range_um: float, flip: bool) -> int:
    """A relative piezo move in DAC LSB; the sign follows OBJECTIVE_PIEZO_FLIP_DIR.

    Truncated toward zero like piezo_um_to_dac(), never rounded up: the controller repeats this
    one step per layer, and a step rounded up can put the last layer of a stack that fills the
    piezo's range past DAC 65535 (0, 150, 300 um on a 300 um piezo: 2 x 32768 = 65536), which the
    controller refuses as STACK_OUT_OF_RANGE. Truncating keeps every layer between the stack's
    start and the software path's own truncated target for it - at or below the target on the way
    up, at or above it on the way down (from 20 um, two steps of -1.5 um on a 300 um piezo end at
    DAC 3715, the software target is 3713) - so a stack the range check accepts always runs.
    """
    step = int(65535 * delta_um / range_um)
    return -step if flip else step


@dataclasses.dataclass(frozen=True)
class StackPlan:
    """How one burst drives its z axis: the piezo through the program (PIEZO), the Z stepper through the
    program (STEPPER), or nothing at all (NONE).

    Decided once per acquisition; the worker's burst path asks it instead of touching the piezo, so a
    single plane runs as a flat burst on a system with or without a piezo.
    """

    axis: StackAxisType
    piezo_range_um: Optional[float]  # None: no piezo on the system
    piezo_flip: bool
    z_axis: Optional[AxisConfig] = None  # STEPPER: the stage's Z axis (microsteps <-> mm)
    stepper_axis_id: Optional[int] = None  # STEPPER: the controller axis the stack steps along (AXIS.Z)

    def __post_init__(self) -> None:
        if self.axis is StackAxisType.PIEZO and self.piezo_range_um is None:
            raise ValueError("a piezo stack plan needs the piezo range")
        if self.axis is StackAxisType.STEPPER and (self.z_axis is None or self.stepper_axis_id is None):
            raise ValueError("a stepper stack plan needs the Z axis's configuration and its controller axis id")

    @classmethod
    def for_acquisition(
        cls,
        *,
        nz: int,
        stack_axis: Optional[StackAxisType],
        piezo_range_um: Optional[float],
        piezo_flip: bool,
        z_axis: Optional[AxisConfig] = None,
        stepper_axis_id: Optional[int] = None,
    ) -> "StackPlan":
        """NONE when nz == 1, whatever the system has; otherwise the axis the controller steps the stack
        along (ineligibility_reason()'s stack_axis): PIEZO needs the piezo range, STEPPER its Z axis."""
        if nz == 1:
            return cls(StackAxisType.NONE, piezo_range_um, piezo_flip)
        if stack_axis is None:
            raise ValueError("a z-stack whose axis is not driven by the controller has no stack plan")
        return cls(stack_axis, piezo_range_um, piezo_flip, z_axis, stepper_axis_id)

    @property
    def drives_piezo(self) -> bool:
        """True when the program moves the piezo, so the host's piezo record follows the program and a failed
        burst puts the piezo back. A flat program never touches it, with or without a piezo on the system."""
        return self.axis is StackAxisType.PIEZO

    @property
    def drives_stepper(self) -> bool:
        """True when the program steps the Z motor: the worker prepares the stack bottom before the burst and
        brings the stage back to it afterwards (the program does not return a stepper)."""
        return self.axis is StackAxisType.STEPPER

    def start_dac(self, start_um: Optional[float]) -> int:
        """SEQ_RUN's stack start: 0 for NONE (the firmware ignores it), the piezo DAC code for PIEZO. A
        stepper stack starts at the Z counter the worker reads, which is not a position to convert."""
        if self.axis is StackAxisType.NONE:
            return 0
        if self.axis is StackAxisType.STEPPER:
            raise ValueError("a stepper stack starts at the Z counter the worker reads, not at a DAC code")
        if start_um is None:
            raise ValueError("a piezo stack needs its start position")
        return piezo_um_to_dac(start_um, self.piezo_range_um, self.piezo_flip)

    def settle_us(self, z_settle_ms: float) -> int:
        """The program's settle for the moves the program makes: the piezo settle before every layer for PIEZO,
        0 for NONE, which moves nothing. A piezo moved before the burst is its mover's to settle: the laser AF
        controller settles its own moves (the region offset included), the worker its own (_piezo_settle_s)."""
        if self.axis is StackAxisType.NONE:
            return 0
        return round(z_settle_ms * 1000)

    def dz_lsb(self, dz_um: float) -> int:
        """The program's layer step: 0 for NONE, DAC counts for PIEZO, microsteps for STEPPER (rounded to the
        nearest one, with the axis's movement sign)."""
        if self.axis is StackAxisType.NONE:
            return 0
        if self.axis is StackAxisType.STEPPER:
            return self.z_axis.convert_real_units_to_ustep(dz_um / 1000)
        return piezo_step_lsb(dz_um, self.piezo_range_um, self.piezo_flip)

    def z_offset_lsb(self, z_offset_um: float) -> int:
        """A channel's z offset in the program: DAC counts for PIEZO; NONE has no axis to offset along, and a
        STEPPER would step down and up again inside every layer, which the controller cannot backlash-compensate."""
        if self.axis is StackAxisType.NONE:
            if z_offset_um != 0:
                raise ValueError(f"a channel z offset ({z_offset_um} um) needs a stack axis; a flat program has none")
            return 0
        if self.axis is StackAxisType.STEPPER:
            if z_offset_um != 0:
                raise ValueError(f"a channel z offset ({z_offset_um} um) is not sequenced on a stepper stack")
            return 0
        return piezo_step_lsb(z_offset_um, self.piezo_range_um, self.piezo_flip)

    def _piezo_dz_um(self, dz_um: float) -> float:
        """The step a PIEZO stack takes per layer, signed: dz_lsb() back in um, whichever way the DAC counts.
        0 for any other plan: its program does not move the piezo, and a flat one may have no piezo range."""
        if not self.drives_piezo:
            return 0.0
        counts = -self.dz_lsb(dz_um) if self.piezo_flip else self.dz_lsb(dz_um)
        return counts * self.piezo_range_um / 65535

    def piezo_step_um(self, dz_um: float) -> float:
        """The spacing a PIEZO stack really has: the requested step, truncated to whole DAC counts."""
        return abs(self._piezo_dz_um(dz_um))

    def piezo_plane_z_um(self, start_um: float, layer: int, dz_um: float) -> float:
        """Where the controller puts the piezo for a layer of a stack that started with it at start_um: whole
        DAC counts from there. It repeats the one truncated step per layer, so the truncation adds up: at
        0.1 um on a 300 um piezo the 100th plane is 0.38 um short of the request."""
        return start_um + layer * self._piezo_dz_um(dz_um)

    def stepper_step_um(self, dz_um: float) -> float:
        """The spacing a STEPPER stack really has: the requested step, quantized to whole microsteps."""
        return abs(self.z_axis.convert_to_real_units(self.dz_lsb(dz_um))) * 1000

    def stepper_plane_z_mm(self, stack_start: int, layer: int, dz_um: float) -> float:
        """Where the controller puts a layer of a STEPPER stack that starts at the Z counter stack_start: its
        own target (SeqEngine::stack_target_for), in mm."""
        return self.z_axis.convert_to_real_units(stack_start + layer * self.dz_lsb(dz_um))


@dataclasses.dataclass(frozen=True)
class StepperStack:
    """A stepper stack the stage is prepared for: the reference it was prepared from, and the raw Z counter
    at its bottom (SEQ_RUN's stack start, and where the stage rests between bursts)."""

    z_ref_mm: float
    stack_start: int


class StackReturnFailed(RuntimeError):
    """The Z stage did not come back to the stack bottom after a burst: the next burst's planes would be
    somewhere else, so the acquisition stops."""


def camera_record(*, use_ready_line: bool, strobe_delay_ms: float, readout_ms: float) -> SeqCameraSpec:
    """The camera record of a burst: LEVEL trigger, exposure = pulse width.

    Without the ready line the controller models readiness as exposure end + readout_ms. With it,
    the line is ACTIVE LOW: the controller's ready input is pulled up on the board (new controller:
    about 4.7 k to 3.3 V, measured), so an unplugged or broken cable reads HIGH. HIGH therefore has
    to mean NOT ready - the run then times out before its first frame instead of triggering without
    waiting for the camera. The camera drivers configure their ready outputs to match
    (CAMERA_TRIGGER_READY_OUTPUT).
    """
    return SeqCameraSpec(
        trigger_mode=TriggerMode.LEVEL,
        ready_line=0 if use_ready_line else NONE_ID,
        ready_active_high=False,
        readout_overlap_safe=True,  # global reset + strobed light: nothing is lit during readout
        strobe_delay_us=round(strobe_delay_ms * 1000),
        readout_time_us=round(readout_ms * 1000),
    )


@dataclasses.dataclass(frozen=True)
class BurstPlan:
    """One SEQ_RUN: which of the selected channels it images, in program order (indices into the
    selected channels, so the frames can carry their configuration index)."""

    channel_indices: Tuple[int, ...]


def burst_plans(z_stack_order: str, n_channels: int) -> List[BurstPlan]:
    """How one FOV's stack is split into bursts.

    CHANNEL FIRST: one burst, every channel at each z level (the engine's channels-inner order).
    Z FIRST: one single-channel burst per channel, in channel order; the host does between the
    bursts what the software Z FIRST loop does between channels (that channel's exposure, gain and
    emission filter, laser AF per stack). The engine's z-inner order is not used: nothing can move
    a serial filter wheel inside a burst, and on a stepper the jump back to the first plane at a
    channel boundary would be an uncompensated reversal (Hongquan, 2026-11-01: one burst per channel).
    """
    if z_stack_order == "Z FIRST":
        return [BurstPlan((index,)) for index in range(n_channels)]
    return [BurstPlan(tuple(range(n_channels)))]


def build_program(
    channels: Sequence[ChannelPlan],
    *,
    n_layers: int,
    dz_um: float,
    stack: StackPlan,
    z_settle_ms: float,
    intensity_factor: float,
    camera: SeqCameraSpec,
    wait_timeout_s: float,
    illum_lead_us: int = 0,
) -> SequencerProgram:
    """The MCU program for one position: z outer, channels inner (the worker's nesting), where the
    z axis is what `stack` says: the piezo or the Z stepper for a z-stack, nothing for a single plane.

    illum_lead_us: every channel's light goes on this long before its exposure starts (the source's
    rise time; SEQUENCER_ILLUMINATION_LEAD_US).
    """
    if stack.axis is StackAxisType.NONE and n_layers != 1:
        raise ValueError("a flat (NONE) program has exactly one layer")
    channel_specs = []
    for channel in channels:
        if channel.source_code not in SOURCE_CODE_TO_PORT:
            raise ValueError(
                f"Channel '{channel.name}' uses illumination source code {channel.source_code}, which is not an "
                f"MCU TTL port ({sorted(SOURCE_CODE_TO_PORT)}); it cannot be strobed by the hardware sequencer."
            )
        port = SOURCE_CODE_TO_PORT[channel.source_code]
        channel_specs.append(
            SeqChannelSpec(
                exposure_us=round(channel.exposure_ms * 1000),
                camera_mask=1,
                illum_ttl_mask=1 << port,
                intensity_dac=port,
                intensity=intensity_percent_to_dac(channel.dac_percent, intensity_factor),
                z_offset=stack.z_offset_lsb(channel.z_offset_um),
                illum_lead_us=illum_lead_us,
            )
        )
    program = SequencerProgram(
        loop=SeqLoopSpec(
            stack_axis_type=stack.axis,
            stack_axis_id={StackAxisType.PIEZO: PIEZO_DAC_ID, StackAxisType.STEPPER: stack.stepper_axis_id}.get(
                stack.axis, NONE_ID
            ),
            dz=stack.dz_lsb(dz_um),
            n_layers=n_layers,
            order=Order.CHANNELS_INNER,
            z_settle_us=stack.settle_us(z_settle_ms),
            # A piezo comes back inside the program. A stepper's way back is a reversal, which only the host
            # can backlash-compensate (CephlaStage's overshoot), so its program ends on the top plane.
            return_to_start=stack.axis is StackAxisType.PIEZO,
        ),
        channels=channel_specs,
        cameras=[camera],
        wait_timeout_us=round(wait_timeout_s * 1e6),
    )
    program.validate()
    return program


def ineligibility_reason(
    *,
    firmware_supports_sequencer: bool,
    trigger_is_hardware: bool,
    stack_axis: Optional[StackAxisType],
    global_reset_active: bool,
    intensity_is_mcu_dac: bool,
    shutter_is_mcu_ttl: bool,
    channels: Sequence[ChannelPlan],
    camera_gains: Sequence[float],
    burst_bytes: int,
    byte_budget: Optional[int],
    use_ready_line: bool,
    camera_drives_ready_line: bool,
    z_stack_order: str,
    nz: int,
    dz_um: float = 0.0,
    piezo_range_um: Optional[float] = None,
    emission_filter_unit: Optional[EmissionFilterUnit],
    nl5_configured: bool,
    z_stacking_config: str = "FROM BOTTOM",
    z_axis_uses_encoder: bool = False,
    z_reports_counter: bool = True,
    dz_usteps: int = 0,
    ustep_um: float = 0.0,
    laser_af_moves_piezo: bool = False,
) -> Optional[str]:
    """Why this acquisition cannot be hardware-sequenced, or None when it can.

    stack_axis is what the controller would step a z-stack along: PIEZO, STEPPER (the Z motor), or None when
    Z is not driven by the controller. A single plane needs no axis. dz_um is the resolved step (negative
    for a stack that steps downward); the last six arguments describe a STEPPER axis and are read for one only
    (laser_af_moves_piezo: this acquisition runs a laser autofocus that corrects with the piezo, not with Z).

    Decided once per acquisition. An ineligible acquisition runs software-sequenced exactly as
    it does today, and the reason is logged. Two things are NOT ineligibilities but errors, because
    falling back would hide that the setup cannot deliver what was asked for: old firmware (it
    answers the sequencer opcodes with success and does nothing), and gating on a camera-ready line
    the camera was never configured to drive.
    """
    if not firmware_supports_sequencer:
        raise RuntimeError(
            "Hardware-sequenced acquisition is enabled, but the controller firmware is older than 1.7 and "
            "would silently ignore the sequencer commands. Update the firmware or turn the setting off."
        )
    if use_ready_line and not camera_drives_ready_line:
        raise RuntimeError(
            "SEQUENCER_USE_CAMERA_READY_LINE is on, but CAMERA_TRIGGER_READY_OUTPUT is off: the camera's "
            "trigger-ready output is not configured (active low), so the controller would gate its triggers on a "
            "line nobody drives. Turn CAMERA_TRIGGER_READY_OUTPUT on, or the ready-line setting off."
        )
    if not trigger_is_hardware:
        return "the camera is not in hardware trigger mode"
    # A single plane needs no z axis at all (a flat program); a stack needs one the controller drives.
    if nz > 1 and stack_axis is None:
        return "the z-stack axis is not driven by the controller (PI focus stage / Prior stage)"
    stepper_stack = nz > 1 and stack_axis is StackAxisType.STEPPER
    if stepper_stack:
        # The burst's start is the Z field of the status packet, and its targets are motor microsteps.
        if z_axis_uses_encoder:
            return (
                "the Z axis is configured to report encoder position; a sequenced stepper stack needs the motor counter"
            )
        if not z_reports_counter:
            return (
                "the controller is reporting the Z encoder as position; a sequenced stepper stack needs the motor "
                "counter"
            )
        # The host takes out the backlash by approaching the first plane from below; every step of the burst
        # then has to go up, because the controller cannot compensate a reversal.
        if z_stacking_config == "FROM TOP":
            return "a FROM TOP stepper stack steps downward; the sequencer cannot backlash-compensate it"
        if dz_um < 0:
            return (
                f"the z step is negative ({dz_um:.4f} um): a stepper stack that steps downward cannot be "
                "backlash-compensated by the sequencer"
            )
        if dz_usteps == 0:
            return (
                f"the z step of {dz_um:.4f} um is below one microstep of the Z stepper ({ustep_um:.4f} um): the "
                "controller would image every layer at the same z"
            )
        # Between FOVs the stage rests on the stack bottom and takes its next reference from where an autofocus
        # leaves Z. One that moves the piezo leaves the stage on the bottom: every From Center FOV would start
        # half a stack below the one before, with the piezo climbing to make up for it.
        if laser_af_moves_piezo:
            return (
                "laser autofocus corrects focus with the piezo while the stack steps the Z stepper: the stage would "
                "not follow the focus"
            )
    piezo_stack = nz > 1 and stack_axis is StackAxisType.PIEZO
    if piezo_stack and dz_um and piezo_range_um and piezo_step_lsb(dz_um, piezo_range_um, False) == 0:
        # The program carries the step in DAC counts, truncated toward zero (piezo_step_lsb): a step below one
        # count would image every layer at the same z while the metadata says otherwise.
        return (
            f"the z step of {dz_um:.4f} um is below one DAC count of the {piezo_range_um:.0f} um piezo "
            f"({piezo_range_um / 65535:.4f} um): the controller would image every layer at the same z"
        )
    # Z FIRST runs one single-channel burst per channel (burst_plans): the host applies each channel's
    # own gain, emission filter and iris values before its burst, so those need not agree between
    # channels. In CHANNEL FIRST every channel shares one burst, and a burst cannot change them.
    one_burst_for_all_channels = z_stack_order != "Z FIRST"
    if emission_filter_unit is not None and one_burst_for_all_channels:
        # The software path moves the unit at every channel switch. A burst cannot, so every channel
        # has to image through the same filter: the one position the channels share is set before the
        # burst. A channel without a position leaves the wheel where it is in the software path too.
        positions = {channel.filter_position for channel in channels if channel.filter_position}
        if len(positions) > 1:
            return (
                f"the channels need {len(positions)} emission filter positions and the sequencer cannot move "
                f"the {emission_filter_unit.name} inside a burst"
            )
        if emission_filter_unit.applies_iris and len({channel.iris for channel in channels}) > 1:
            return (
                f"the channels use different {emission_filter_unit.name} iris values and the sequencer cannot "
                "change them inside a burst"
            )
    # One program holds the whole block, with the limits of its wire format (sequencer_program.py).
    if len(channels) > MAX_CHANNELS:
        return f"{len(channels)} channels are selected and one sequencer program holds at most {MAX_CHANNELS}"
    if nz * len(channels) > MAX_FRAMES:
        return (
            f"{nz} z levels x {len(channels)} channels = {nz * len(channels)} frames per position, and a run "
            f"counts at most {MAX_FRAMES}"
        )
    if not global_reset_active:
        return (
            "LEVEL trigger + global reset is not active (hardware_trigger_mode = LEVEL and "
            "HARDWARE_TRIGGER_GLOBAL_RESET): per-channel exposure cannot change without a host command"
        )
    if not intensity_is_mcu_dac:
        return "the light source's intensity is not set through the controller's DACs"
    if nl5_configured:
        # With an NL5 the confocal unit scans and triggers the camera (microscope.py's
        # acquisition_camera_hw_trigger_fn), and the channel switch gives it the channel and laser power.
        # A burst triggers the camera from the controller and switches nothing on the unit.
        return "an NL5 confocal scan unit is configured (it triggers the camera and takes its channel at every channel switch)"
    if not shutter_is_mcu_ttl:
        # The burst switches light with TTL pulses only. A source shuttered by software would stay
        # dark - or stay lit, which under global reset integrates into every row until it is read.
        return "the light source is not switched by the controller's TTL outputs (its shutter is software-controlled)"
    if not channels:
        return "no channels are selected"
    for channel in channels:
        if "RGB" in channel.name:
            return f"channel '{channel.name}' is an RGB composite"
        if channel.z_offset_um != 0:
            # The per-channel offset is anchored to the autofocus result per FOV today; until that is
            # modelled in the program, such acquisitions stay software-sequenced.
            return f"channel '{channel.name}' has a z offset ({channel.z_offset_um} um), which is not sequenced yet"
        if channel.source_code not in SOURCE_CODE_TO_PORT:
            return f"channel '{channel.name}' is not strobed from an MCU TTL port (source code {channel.source_code})"
    if one_burst_for_all_channels and len(set(camera_gains)) > 1:
        return f"the channels use different camera gain values ({sorted(set(camera_gains))}); gain is a camera register write"
    if byte_budget is not None and 3 * burst_bytes > byte_budget:
        # The burst dispatcher holds one burst in flight and queues one behind it (submit() blocks beyond
        # that), and the worker collects the next one meanwhile: three bursts can be resident at once.
        return (
            f"one burst needs {burst_bytes / 1e6:.0f} MB of memory and three can be held at once (one being handed "
            f"to the save jobs, one waiting behind it, and the one being acquired), but the acquisition's image "
            f"budget is {byte_budget / 1e6:.0f} MB"
        )
    return None


# The controller's error names say WHAT happened. For the errors a user can act on, say what to check.
_WHAT_TO_CHECK = {
    SeqError.READY_LINE_STUCK: (
        "camera {detail}'s ready line read READY but never went busy after a trigger, which a working camera "
        "always does: a stuck line. Check the ready cable, and that the camera's ready output is configured "
        "(CAMERA_TRIGGER_READY_OUTPUT)"
    ),
    SeqError.WAIT_TIMEOUT: (
        "the hardware never became ready for the next frame. With the camera-ready line in use, an unplugged "
        "ready cable reads 'not ready'"
    ),
    SeqError.INTERLOCK_OPEN: "the laser interlock is open, so the controller refused to switch a laser port",
}


def burst_failure_reason(
    status: Optional[SequencerStatus], *, expected: int, received: int, first_gap: Optional[Tuple[int, int]]
) -> Optional[str]:
    """Why a finished burst must NOT be saved, or None when it is complete and in order.

    wait_till_operation_is_completed() returning is not enough: a TURN_OFF_ALL_PORTS shutdown
    lets the pending SEQ_RUN complete successfully while the status says Failed / HostAbort.
    A pairing mistake saves the right pixels under the wrong channel or z and nothing crashes,
    so every condition here is required before a single frame of the burst reaches a save job.
    """
    if status is None:
        return "no sequencer status was received from the controller"
    if status.state != SeqState.DONE or status.error != SeqError.NONE:
        error = status.error.name if isinstance(status.error, SeqError) else str(status.error)
        state = status.state.name if isinstance(status.state, SeqState) else str(status.state)
        reason = f"the sequence ended {state}/{error} (detail {status.detail}) after {status.frames_fired} frames"
        hint = _WHAT_TO_CHECK.get(status.error)
        return f"{reason} - {hint.format(detail=status.detail)}" if hint else reason
    if status.frames_fired != expected:
        return f"the controller fired {status.frames_fired} of {expected} frames"
    if received != expected:
        return f"the camera delivered only {received} of {expected} frames (received {received})"
    if first_gap is not None:
        return f"a frame was dropped inside the burst (expected frame id {first_gap[0]}, got {first_gap[1]})"
    return None
