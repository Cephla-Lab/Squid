"""Host mirror of the firmware hardware-sequencer wire contract.

The authority for everything in this module is, in order:

  firmware/controller/src/sequencer/seq_wire.h    staging layout, opcodes, status bytes
  firmware/controller/src/sequencer/seq_types.h   SeqLoop / SeqChannel, limits, SeqError
  firmware/controller/src/sequencer/seq_engine.h  SeqState
  firmware/controller/src/constants_protocol.h    the v1 opcode numbers

tests/control/test_sequencer_program.py parses those headers and fails if this file drifts
from them.  Change both or neither.

This module is deliberately pure: no Qt, no hardware imports, no control._def.  It is
imported by the microcontroller driver, by the serial simulators and by tests.

Wire notes
----------
The host stages a program with SEQ_WRITE (one 4-byte word per command, at an absolute word
offset, so a blind v1 resend is idempotent), seals it with SEQ_COMMIT (unpadded byte length
+ CRC-16/CCITT-FALSE), then sends SEQ_RUN once per FOV.  All staged structs are packed
little-endian; every multi-byte field *inside a command or response packet* is big-endian,
because that is what the v1 protocol does everywhere else.
"""

import dataclasses
import struct
from enum import IntEnum
from typing import List, Optional, Sequence, Tuple, Union

# --- opcodes (seq_wire.h kOpSeq*, constants_protocol.h SEQ_*) ------------------------------

OP_SEQ_WRITE = 60
OP_SEQ_COMMIT = 61
OP_SEQ_RUN = 62
OP_SEQ_CANCEL = 63

#: Opcodes the host may send while a sequence is running.  Anything else is rejected by the
#: firmware's dispatcher allow-table (design S8) -- the host must not send it in the first
#: place, because v1 tracks exactly one pending command.
SEQ_OPCODES = frozenset({OP_SEQ_WRITE, OP_SEQ_COMMIT, OP_SEQ_RUN, OP_SEQ_CANCEL})

# --- response status bytes (seq_wire.h kStatusByte*) ---------------------------------------
# A multiplexed field: the sequencer owns it only while byte 19 has control._def.SEQ_FLAG_STATUS
# set (a run, and about a second after any sequencer command or terminal state); otherwise the
# bytes are the encoder position, the focus wheel count or an unused theta position.

STATUS_BYTE_STATE = 14  # SeqState (3 b) << 5 | SeqError (5 b)
STATUS_BYTE_DETAIL = 15  # channel index / axis id the error refers to
STATUS_BYTE_FRAMES_HI = 16  # frames_fired, big-endian like the positions
STATUS_BYTE_FRAMES_LO = 17

# --- limits (seq_types.h) ------------------------------------------------------------------

WIRE_VERSION = 3  # v3: SEQ_RUN carries a channel selector (byte 6); layout unchanged since v2 (SeqChannel 24 bytes); v3 also admits StackAxisType.NONE (same layout; firmware from before NONE answers BadStackAxis)
WORD_BYTES = 4
MAX_CHANNELS = 16
MAX_CAMERAS = 8
NONE_ID = 0xFF
EDGE_PULSE_US = 50
#: Upper bound for every duration the engine handles (~17.9 min).  Keeps any two engine
#: timestamps within 2^31 us of each other, which its wrap-safe comparisons require.
MAX_DURATION_US = 0x3FFFFFFF

#: SeqEngine::load() calls seq::validate() with n_axes = n_dacs = 8 (seq_engine.cpp).
N_AXES = 8
N_DACS = 8
#: A piezo stack target is a u16 DAC code; SeqEngine::stack_range_ok() refuses the run
#: outright if any layer of any channel would leave 0..65535.
PIEZO_DAC_MIN = 0
PIEZO_DAC_MAX = 65535

#: frames_fired travels as a u16 in the status packet.
MAX_FRAMES = 65535

# ValidationResult.detail for SeqError.BAD_PROGRAM (seq_wire.h kBadProgram*)
BAD_PROGRAM_LENGTH = 0  # length outside the staging buffer / fixed part
BAD_PROGRAM_VERSION = 1  # WireHeader.version
BAD_PROGRAM_MISMATCH = 2  # length != program_bytes(n_channels, n_cameras)
BAD_PROGRAM_CRC = 3  # CRC-16 of the staged bytes

# --- staging layout (seq_wire.h) -----------------------------------------------------------

WIRE_HEADER_FORMAT = "<BBHI"  # version, n_cameras, reserved, wait_timeout_us
SEQ_LOOP_FORMAT = "<BBiHBIBB"  # axis type, axis id, dz, n_layers, order, z_settle, ret, n_ch
SEQ_CHANNEL_FORMAT = "<BiBBBHIBiBHH"  # see SeqChannelSpec.pack
WIRE_CAMERA_FORMAT = "<BBBBIII"  # see SeqCameraSpec.pack

WIRE_HEADER_BYTES = struct.calcsize(WIRE_HEADER_FORMAT)  # 8
SEQ_LOOP_BYTES = struct.calcsize(SEQ_LOOP_FORMAT)  # 15
SEQ_CHANNEL_BYTES = struct.calcsize(SEQ_CHANNEL_FORMAT)  # 24
WIRE_CAMERA_BYTES = struct.calcsize(WIRE_CAMERA_FORMAT)  # 16

LOOP_OFFSET = 8  # SeqLoop is 15 B here, followed by 1 pad byte
CHANNELS_OFFSET = 24
STAGING_BYTES = CHANNELS_OFFSET + MAX_CHANNELS * SEQ_CHANNEL_BYTES + MAX_CAMERAS * WIRE_CAMERA_BYTES  # 536


def program_bytes(n_channels: int, n_cameras: int) -> int:
    """The unpadded staged length a program of this shape occupies (seq_wire.h)."""
    return CHANNELS_OFFSET + n_channels * SEQ_CHANNEL_BYTES + n_cameras * WIRE_CAMERA_BYTES


# --- enums (mirrored BY NUMBER -- see seq_types.h / seq_engine.h) --------------------------


class StackAxisType(IntEnum):
    STEPPER = 0
    PIEZO = 1
    NONE = 2  # a flat program: n_layers 1, dz 0, no return, stack_axis_id ignored (NONE_ID)


class Order(IntEnum):
    CHANNELS_INNER = 0
    Z_INNER = 1


class TriggerMode(IntEnum):
    EDGE = 0
    LEVEL = 1


class SeqError(IntEnum):
    """seq_types.h SeqError.  Values are wire format -- append only, never renumber."""

    NONE = 0
    BAD_LAYER_COUNT = 1
    BAD_CHANNEL_COUNT = 2
    BAD_STACK_AXIS = 3
    BAD_CHANNEL = 4
    BAD_CAMERA = 5
    BAD_EXPOSURE = 6
    WAIT_TIMEOUT = 7
    MOVE_FAILED = 8
    READY_LINE_STUCK = 9  # firmware SeqError::ReadyLineStuck (was READY_TIMEOUT; the wire value is unchanged)
    CANCELED = 10
    STACK_OUT_OF_RANGE = 11
    INTERLOCK_OPEN = 12
    HOST_ABORT = 13
    BAD_DURATION = 14
    BUSY = 15
    BAD_PROGRAM = 16
    NOT_COMMITTED = 17
    EDGE_QUEUE_FULL = 18


# The errors with which the engine turns a command down BEFORE acting on it: nothing moved and no
# frame was fired for it, so a plain resend is safe. Every other error fails a run under way. The
# frames_fired that rides along in the status is the running (or last) sequence's count, which is
# why the class of the error decides and not that count. NONE belongs here too: the dispatcher
# refuses every opcode but the keepalive, cancel and the safety commands while a run is in flight,
# records no sequencer error for it, and the CMD_EXECUTION_ERROR surfaces once the run is over, with
# the run's own clean status (seq_command_refused() in serial_communication.cpp).
REFUSED_BEFORE_ACTING = frozenset(
    {
        SeqError.NONE,
        SeqError.BAD_LAYER_COUNT,
        SeqError.BAD_CHANNEL_COUNT,
        SeqError.BAD_STACK_AXIS,
        SeqError.BAD_CHANNEL,
        SeqError.BAD_CAMERA,
        SeqError.BAD_EXPOSURE,
        SeqError.BAD_DURATION,
        SeqError.STACK_OUT_OF_RANGE,  # SeqEngine::start() checks the whole stack before the first move
        SeqError.BUSY,
        SeqError.BAD_PROGRAM,
        SeqError.NOT_COMMITTED,
    }
)


class SeqState(IntEnum):
    """seq_engine.h SeqState.  Three bits of the status byte -- append only."""

    IDLE = 0
    PREP = 1
    WAIT_HW = 2
    EXPOSING = 3
    ABORTING = 4
    DONE = 5
    FAILED = 6
    RETURNING = 7


TERMINAL_STATES = frozenset({SeqState.DONE, SeqState.FAILED})


class ProgramValidationError(ValueError):
    """A program the firmware would reject, caught before anything is put on the wire.

    Carries the SeqError/detail pair the firmware would have reported, so the simulator can
    answer with exactly those status bytes.
    """

    def __init__(self, error: SeqError, detail: int, message: str):
        super().__init__(f"{SeqError(error).name}(detail={detail}): {message}")
        self.error = SeqError(error)
        self.detail = detail


# --- CRC-16/CCITT-FALSE --------------------------------------------------------------------


def crc16_ccitt_false(data: bytes) -> int:
    """CRC-16/CCITT-FALSE: poly 0x1021, init 0xFFFF, no reflection, xorout 0.

    Check value: crc16_ccitt_false(b"123456789") == 0x29B1.
    """
    crc = 0xFFFF
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return crc


def split_words(data: bytes) -> List[Tuple[int, bytes]]:
    """Split staged bytes into the (word index, 4 bytes) pairs SEQ_WRITE carries.

    The tail is zero padded to a word.  Real programs are always word aligned (every part of
    the layout is a multiple of 4), but nothing in the wire contract promises that.
    """
    padding = (-len(data)) % WORD_BYTES
    padded = bytes(data) + bytes(padding)
    return [(i // WORD_BYTES, padded[i : i + WORD_BYTES]) for i in range(0, len(padded), WORD_BYTES)]


def _coerce(enum_cls, value: int):
    """The enum member for this wire value, or the raw int when the firmware knows a value
    we do not.  Range rejection is validate()'s job, not the parser's."""
    try:
        return enum_cls(value)
    except ValueError:
        return value


def _error_name(value: Union[SeqError, int]) -> str:
    try:
        return SeqError(value).name
    except ValueError:
        return f"UNKNOWN({int(value)})"


class _Replaceable:
    def replace(self, **changes):
        """dataclasses.replace, as a method -- these specs are frozen."""
        return dataclasses.replace(self, **changes)


# --- program pieces ------------------------------------------------------------------------
# Field order here is readability order (required first).  The WIRE order is fixed by the
# struct format strings above and by pack()/unpack(); do not infer it from the dataclass.


@dataclasses.dataclass(frozen=True)
class SeqLoopSpec(_Replaceable):
    """seq_types.h SeqLoop, minus n_channels (derived from SequencerProgram.channels)."""

    stack_axis_type: StackAxisType
    stack_axis_id: int  # stepper axis id, DAC id when PIEZO, NONE_ID when NONE
    dz: int  # usteps (stepper) or DAC LSB (piezo) per layer, signed
    n_layers: int  # >= 1
    order: Order
    z_settle_us: int  # wait after the stack move reports done
    return_to_start: bool

    def pack(self, n_channels: int) -> bytes:
        return struct.pack(
            SEQ_LOOP_FORMAT,
            int(self.stack_axis_type),
            self.stack_axis_id,
            self.dz,
            self.n_layers,
            int(self.order),
            self.z_settle_us,
            int(bool(self.return_to_start)),
            n_channels,
        )

    @staticmethod
    def unpack_with_n_channels(data: bytes) -> Tuple["SeqLoopSpec", int]:
        (axis_type, axis_id, dz, n_layers, order, z_settle_us, return_to_start, n_channels) = struct.unpack(
            SEQ_LOOP_FORMAT, data
        )
        loop = SeqLoopSpec(
            stack_axis_type=_coerce(StackAxisType, axis_type),
            stack_axis_id=axis_id,
            dz=dz,
            n_layers=n_layers,
            order=_coerce(Order, order),
            z_settle_us=z_settle_us,
            return_to_start=bool(return_to_start),
        )
        return loop, n_channels


@dataclasses.dataclass(frozen=True)
class SeqChannelSpec(_Replaceable):
    """seq_types.h SeqChannel."""

    exposure_us: int  # > 0
    camera_mask: int = 1  # != 0; bit i = camera i
    illum_ttl_mask: int = 0  # TTL ports ON during exposure (0 = LED-matrix only)
    intensity_dac: int = NONE_ID  # NONE_ID, or DAC id (pre-armed during previous readout)
    intensity: int = 0  # DAC value
    led_pattern: int = NONE_ID  # NONE_ID, or LED-matrix pattern id
    filter_wheel: int = NONE_ID  # NONE_ID, or wheel axis id
    filter_target: int = 0  # absolute microsteps (host owns slot -> ustep mapping)
    z_offset: int = 0  # per-channel stack-axis offset
    flags: int = 0  # reserved, 0
    #: Illumination on this long BEFORE the exposure starts (the source's rise time); the controller
    #: delays the trigger by it, so the exposure is unchanged.  u16: at most 65535 us.
    illum_lead_us: int = 0

    def pack(self) -> bytes:
        return struct.pack(
            SEQ_CHANNEL_FORMAT,
            self.filter_wheel,
            self.filter_target,
            self.illum_ttl_mask,
            self.led_pattern,
            self.intensity_dac,
            self.intensity,
            self.exposure_us,
            self.camera_mask,
            self.z_offset,
            self.flags,
            self.illum_lead_us,
            0,  # reserved
        )

    @staticmethod
    def unpack(data: bytes) -> "SeqChannelSpec":
        (
            filter_wheel,
            filter_target,
            illum_ttl_mask,
            led_pattern,
            intensity_dac,
            intensity,
            exposure_us,
            camera_mask,
            z_offset,
            flags,
            illum_lead_us,
            _reserved,
        ) = struct.unpack(SEQ_CHANNEL_FORMAT, data)
        return SeqChannelSpec(
            exposure_us=exposure_us,
            camera_mask=camera_mask,
            illum_ttl_mask=illum_ttl_mask,
            intensity_dac=intensity_dac,
            intensity=intensity,
            led_pattern=led_pattern,
            filter_wheel=filter_wheel,
            filter_target=filter_target,
            z_offset=z_offset,
            flags=flags,
            illum_lead_us=illum_lead_us,
        )


@dataclasses.dataclass(frozen=True)
class SeqCameraSpec(_Replaceable):
    """seq_wire.h WireCamera (the wire form of seq_types.h SeqCameraConfig)."""

    trigger_mode: TriggerMode
    ready_line: int = NONE_ID  # NONE_ID = timing model, else ready input index
    ready_active_high: bool = False
    readout_overlap_safe: bool = True  # False = no motion during this camera's readout
    strobe_delay_us: int = 0  # trigger assert -> illumination on
    readout_time_us: int = 0  # model-based readiness after exposure end
    min_trigger_period_us: int = 0  # 0 = no constraint

    def pack(self) -> bytes:
        return struct.pack(
            WIRE_CAMERA_FORMAT,
            int(self.trigger_mode),
            self.ready_line,
            int(bool(self.ready_active_high)),
            int(bool(self.readout_overlap_safe)),
            self.strobe_delay_us,
            self.readout_time_us,
            self.min_trigger_period_us,
        )

    @staticmethod
    def unpack(data: bytes) -> "SeqCameraSpec":
        (
            trigger_mode,
            ready_line,
            ready_active_high,
            readout_overlap_safe,
            strobe_delay_us,
            readout_time_us,
            min_trigger_period_us,
        ) = struct.unpack(WIRE_CAMERA_FORMAT, data)
        return SeqCameraSpec(
            trigger_mode=_coerce(TriggerMode, trigger_mode),
            ready_line=ready_line,
            ready_active_high=bool(ready_active_high),
            readout_overlap_safe=bool(readout_overlap_safe),
            strobe_delay_us=strobe_delay_us,
            readout_time_us=readout_time_us,
            min_trigger_period_us=min_trigger_period_us,
        )


@dataclasses.dataclass(frozen=True)
class SequencerProgram(_Replaceable):
    """One staged sequencer program: what SEQ_WRITE uploads and SEQ_COMMIT seals."""

    loop: SeqLoopSpec
    channels: Sequence[SeqChannelSpec]
    cameras: Sequence[SeqCameraSpec]
    wait_timeout_us: int

    def __post_init__(self):
        # Tuples so the frozen dataclass is really immutable and comparable after unpack().
        object.__setattr__(self, "channels", tuple(self.channels))
        object.__setattr__(self, "cameras", tuple(self.cameras))

    @property
    def n_channels(self) -> int:
        return len(self.channels)

    @property
    def n_cameras(self) -> int:
        return len(self.cameras)

    @property
    def n_frames(self) -> int:
        """Exposure steps in the run.  SeqEngine bumps frames_fired once per step, whatever
        the channel's camera_mask holds."""
        return self.loop.n_layers * self.n_channels

    def n_frames_for(self, channel: Optional[int]) -> int:
        """Exposure steps of a run of one channel (SEQ_RUN's channel selector), or of every channel."""
        return self.loop.n_layers if channel is not None else self.n_frames

    def nbytes(self) -> int:
        return program_bytes(self.n_channels, self.n_cameras)

    def step_to_layer_channel(self, step: int, channel: Optional[int] = None) -> Tuple[int, int]:
        """The (layer, channel index) of acquisition step k, of a run of every channel or of
        `channel` alone (SEQ_RUN's channel selector: one step per layer).

        Mirrors SeqEngine::step_to_layer_channel(); the host needs the same mapping to line
        up the frames it receives with the z positions it asked for.
        """
        if channel is not None:
            return step, channel
        if self.loop.order == Order.CHANNELS_INNER:
            return step // self.n_channels, step % self.n_channels
        return step % self.loop.n_layers, step // self.loop.n_layers

    def stack_target(self, layer: int, channel_index: int, stack_start: int) -> int:
        """Mirrors SeqEngine::stack_target_for()."""
        return stack_start + layer * self.loop.dz + self.channels[channel_index].z_offset

    def check_stack_range(
        self, stack_start: int, channel: Optional[int] = None, *, stepper_limits: Optional[Tuple[int, int]] = None
    ) -> None:
        """Raise if any target of the run - of every channel, or of `channel` alone - would
        leave the stack axis range.

        Mirrors SeqEngine::stack_range_ok(), which refuses the whole run before the first
        move rather than discovering the problem part-way through.  detail is the offending
        channel index, or 0xFF for the start position (which is also the return target).

        A piezo stack's range is the DAC's.  A stepper stack's is the axis's travel limits, which the
        firmware asks its binding for (SeqHal::axis_limits): pass them as `stepper_limits` (inclusive
        usteps).  Without them only the int32 range of the counter is checked.
        """
        if self.loop.stack_axis_type == StackAxisType.NONE:
            return  # nothing moves: there is no range the start could leave, and SEQ_RUN's start is ignored
        if self.loop.stack_axis_type == StackAxisType.PIEZO:
            low, high = PIEZO_DAC_MIN, PIEZO_DAC_MAX  # a piezo target is a u16 DAC code
        elif stepper_limits is not None:
            low, high = stepper_limits
        else:
            low, high = -(2**31), 2**31 - 1
        if not low <= stack_start <= high:
            raise ProgramValidationError(
                SeqError.STACK_OUT_OF_RANGE, 0xFF, f"stack start {stack_start} outside the axis range {low}..{high}"
            )
        # Targets are linear in the layer index, so checking both ends covers every layer.
        span = (self.loop.n_layers - 1) * self.loop.dz
        for i, spec in enumerate(self.channels):
            if channel is not None and i != channel:
                continue  # only the selected channel's planes are visited
            first = stack_start + spec.z_offset
            last = first + span
            if not (low <= first <= high and low <= last <= high):
                raise ProgramValidationError(
                    SeqError.STACK_OUT_OF_RANGE,
                    i,
                    f"channel {i} spans {min(first, last)}..{max(first, last)}, outside the axis range {low}..{high}",
                )

    def validate(self) -> None:
        """Raise ProgramValidationError if the firmware would reject this program.

        Mirrors the structural checks of seq::wire::parse_staging() and the semantic checks
        of seq::validate(), so the user gets a readable error before ~20 serial round trips.
        """
        if not 1 <= self.n_channels <= MAX_CHANNELS:
            raise ProgramValidationError(
                SeqError.BAD_CHANNEL_COUNT, 0, f"{self.n_channels} channels, must be 1..{MAX_CHANNELS}"
            )
        if not 1 <= self.n_cameras <= MAX_CAMERAS:
            raise ProgramValidationError(SeqError.BAD_CAMERA, 0, f"{self.n_cameras} cameras, must be 1..{MAX_CAMERAS}")
        if self.loop.n_layers < 1:
            raise ProgramValidationError(SeqError.BAD_LAYER_COUNT, 0, "n_layers must be >= 1")
        if self.loop.n_layers > MAX_FRAMES:
            raise ProgramValidationError(
                SeqError.BAD_LAYER_COUNT, 0, f"n_layers {self.loop.n_layers} does not fit the u16 wire field"
            )
        if self.n_frames > MAX_FRAMES:
            raise ProgramValidationError(
                SeqError.BAD_LAYER_COUNT,
                0,
                f"{self.loop.n_layers} layers x {self.n_channels} channels = {self.n_frames} frames, "
                f"but frames_fired is a u16 (max {MAX_FRAMES})",
            )

        if self.loop.stack_axis_type == StackAxisType.NONE:
            # A flat program: nothing moves, so exactly one layer, no step and no return move; the axis id
            # is ignored (seq::validate() applies the same three rules).
            if self.loop.n_layers != 1:
                raise ProgramValidationError(SeqError.BAD_STACK_AXIS, 0, "a NONE stack axis needs n_layers == 1")
            if self.loop.dz != 0:
                raise ProgramValidationError(SeqError.BAD_STACK_AXIS, 0, "a NONE stack axis needs dz == 0")
            if self.loop.return_to_start:
                raise ProgramValidationError(
                    SeqError.BAD_STACK_AXIS, 0, "a NONE stack axis needs return_to_start == False"
                )
        else:
            axis_limit = {StackAxisType.STEPPER: N_AXES, StackAxisType.PIEZO: N_DACS}.get(self.loop.stack_axis_type)
            if axis_limit is None:
                raise ProgramValidationError(
                    SeqError.BAD_STACK_AXIS, 0, f"unknown stack_axis_type {self.loop.stack_axis_type!r}"
                )
            if not 0 <= self.loop.stack_axis_id < axis_limit:
                raise ProgramValidationError(
                    SeqError.BAD_STACK_AXIS, 0, f"stack_axis_id {self.loop.stack_axis_id} must be 0..{axis_limit - 1}"
                )

        self._check_duration("wait_timeout_us", self.wait_timeout_us, 0)
        self._check_duration("z_settle_us", self.loop.z_settle_us, 0)
        for i, camera in enumerate(self.cameras):
            for name in ("strobe_delay_us", "readout_time_us", "min_trigger_period_us"):
                self._check_duration(f"camera {i} {name}", getattr(camera, name), i)

        for i, channel in enumerate(self.channels):
            if not 0 < channel.exposure_us <= MAX_DURATION_US:
                raise ProgramValidationError(
                    SeqError.BAD_EXPOSURE, i, f"exposure_us {channel.exposure_us} must be 1..{MAX_DURATION_US}"
                )
            if not 0 <= channel.illum_lead_us <= 0xFFFF:
                raise ProgramValidationError(
                    SeqError.BAD_DURATION,
                    i,
                    f"illum_lead_us {channel.illum_lead_us} must be 0..65535 (a u16 on the wire)",
                )
            if channel.camera_mask == 0:
                raise ProgramValidationError(SeqError.BAD_CAMERA, i, "camera_mask must select at least one camera")
            if channel.camera_mask >> self.n_cameras:
                raise ProgramValidationError(
                    SeqError.BAD_CAMERA,
                    i,
                    f"camera_mask 0b{channel.camera_mask:b} selects a camera the program does not configure "
                    f"({self.n_cameras} cameras)",
                )
            if channel.filter_wheel != NONE_ID and not 0 <= channel.filter_wheel < N_AXES:
                raise ProgramValidationError(
                    SeqError.BAD_CHANNEL, i, f"filter_wheel {channel.filter_wheel} must be 0..{N_AXES - 1} or NONE_ID"
                )
            # A stepper stack axis is a motor axis like a filter wheel, and the firmware's PREP commands the
            # stack move and then the filter move: on the same axis the filter target would replace the
            # layer's position.
            if (
                self.loop.stack_axis_type == StackAxisType.STEPPER
                and channel.filter_wheel != NONE_ID
                and channel.filter_wheel == self.loop.stack_axis_id
            ):
                raise ProgramValidationError(
                    SeqError.BAD_CHANNEL,
                    i,
                    f"filter_wheel {channel.filter_wheel} is the stepper stack axis: the filter move would "
                    "replace the layer's stack target",
                )
            if channel.intensity_dac != NONE_ID and not 0 <= channel.intensity_dac < N_DACS:
                raise ProgramValidationError(
                    SeqError.BAD_CHANNEL, i, f"intensity_dac {channel.intensity_dac} must be 0..{N_DACS - 1} or NONE_ID"
                )
            if self.loop.stack_axis_type == StackAxisType.NONE and channel.z_offset != 0:
                raise ProgramValidationError(SeqError.BAD_CHANNEL, i, "channel z_offset needs a stack axis")
            # A piezo stack lives on a DAC too, and the firmware's PREP writes the stack target before the
            # intensity pre-arm: on the same DAC the intensity would replace the layer's position.
            if (
                self.loop.stack_axis_type == StackAxisType.PIEZO
                and channel.intensity_dac != NONE_ID
                and channel.intensity_dac == self.loop.stack_axis_id
            ):
                raise ProgramValidationError(
                    SeqError.BAD_CHANNEL,
                    i,
                    f"intensity_dac {channel.intensity_dac} is the piezo stack DAC: the intensity pre-arm would "
                    "overwrite the layer's stack target",
                )
            # After the channel's own fields, as in seq::validate(), so both sides name the same first fault.
            # Every deadline the engine derives from one exposure lies lead + strobe + exposure + readout
            # past the trigger (seq_engine.cpp schedule_exposures): the SUM has to respect the bound as
            # well as each term, or the wrap-safe comparisons break for that frame. And a TTL channel
            # lights one shared mask with one OFF edge per camera, so its cameras' strobe delays have to
            # agree: the earliest OFF would darken the other cameras' exposures.
            strobe_delays = set()
            for cam_index, camera in enumerate(self.cameras):
                if not (channel.camera_mask >> cam_index) & 1:
                    continue
                deadline = channel.illum_lead_us + camera.strobe_delay_us + channel.exposure_us + camera.readout_time_us
                if deadline > MAX_DURATION_US:
                    raise ProgramValidationError(
                        SeqError.BAD_DURATION,
                        i,
                        f"channel {i}: illum_lead + camera {cam_index} strobe delay + exposure + readout = {deadline} "
                        f"exceeds the engine bound {MAX_DURATION_US}",
                    )
                if channel.illum_ttl_mask:
                    strobe_delays.add(camera.strobe_delay_us)
            if len(strobe_delays) > 1:
                raise ProgramValidationError(
                    SeqError.BAD_CAMERA,
                    i,
                    f"channel {i} lights a TTL port for cameras with different strobe delays {sorted(strobe_delays)}: "
                    "one shared illumination needs one strobe delay",
                )

        # Anything still out of range is a field that does not fit its wire type.
        try:
            self._pack_raw()
        except struct.error as e:
            raise ProgramValidationError(
                SeqError.BAD_PROGRAM, BAD_PROGRAM_LENGTH, f"a field does not fit the wire format: {e}"
            ) from e

    @staticmethod
    def _check_duration(name: str, value: int, detail: int) -> None:
        if not 0 <= value <= MAX_DURATION_US:
            raise ProgramValidationError(
                SeqError.BAD_DURATION, detail, f"{name} = {value} exceeds the engine bound {MAX_DURATION_US}"
            )

    def _pack_raw(self) -> bytes:
        out = bytearray(self.nbytes())
        out[0:WIRE_HEADER_BYTES] = struct.pack(
            WIRE_HEADER_FORMAT, WIRE_VERSION, self.n_cameras, 0, self.wait_timeout_us
        )
        out[LOOP_OFFSET : LOOP_OFFSET + SEQ_LOOP_BYTES] = self.loop.pack(self.n_channels)
        # out[LOOP_OFFSET + SEQ_LOOP_BYTES] is the pad byte -- already zero.
        offset = CHANNELS_OFFSET
        for channel in self.channels:
            out[offset : offset + SEQ_CHANNEL_BYTES] = channel.pack()
            offset += SEQ_CHANNEL_BYTES
        for camera in self.cameras:
            out[offset : offset + WIRE_CAMERA_BYTES] = camera.pack()
            offset += WIRE_CAMERA_BYTES
        return bytes(out)

    def pack(self) -> bytes:
        """The staged bytes, unpadded.  This length is what SEQ_COMMIT carries."""
        self.validate()
        return self._pack_raw()

    def words(self) -> List[Tuple[int, bytes]]:
        """(word index, 4 bytes) pairs, one SEQ_WRITE each, at absolute offsets."""
        return split_words(self.pack())

    def crc16(self) -> int:
        """CRC-16/CCITT-FALSE over exactly the bytes SEQ_COMMIT declares."""
        return crc16_ccitt_false(self.pack())


def unpack(data: bytes) -> SequencerProgram:
    """Parse staged bytes back into a program.

    Mirrors seq::wire::parse_staging(), including its SeqError/detail pairs, so the
    simulator's SEQ_COMMIT answers what the firmware would answer.
    """
    length = len(data)
    if length < CHANNELS_OFFSET or length > STAGING_BYTES:
        raise ProgramValidationError(
            SeqError.BAD_PROGRAM,
            BAD_PROGRAM_LENGTH,
            f"staged length {length} outside {CHANNELS_OFFSET}..{STAGING_BYTES}",
        )
    version, n_cameras, _reserved, wait_timeout_us = struct.unpack(WIRE_HEADER_FORMAT, data[:WIRE_HEADER_BYTES])
    if version != WIRE_VERSION:
        raise ProgramValidationError(
            SeqError.BAD_PROGRAM, BAD_PROGRAM_VERSION, f"wire version {version}, expected {WIRE_VERSION}"
        )
    if not 1 <= n_cameras <= MAX_CAMERAS:
        raise ProgramValidationError(SeqError.BAD_CAMERA, 0, f"n_cameras {n_cameras} must be 1..{MAX_CAMERAS}")

    loop, n_channels = SeqLoopSpec.unpack_with_n_channels(data[LOOP_OFFSET : LOOP_OFFSET + SEQ_LOOP_BYTES])
    if not 1 <= n_channels <= MAX_CHANNELS:
        raise ProgramValidationError(
            SeqError.BAD_CHANNEL_COUNT, 0, f"n_channels {n_channels} must be 1..{MAX_CHANNELS}"
        )
    expected = program_bytes(n_channels, n_cameras)
    if length != expected:
        raise ProgramValidationError(
            SeqError.BAD_PROGRAM,
            BAD_PROGRAM_MISMATCH,
            f"staged length {length} != {expected} for {n_channels} channels and {n_cameras} cameras",
        )
    if loop.n_layers * n_channels > MAX_FRAMES:
        raise ProgramValidationError(
            SeqError.BAD_LAYER_COUNT,
            0,
            f"{loop.n_layers} layers x {n_channels} channels exceeds the u16 frame counter",
        )

    offset = CHANNELS_OFFSET
    channels = []
    for _ in range(n_channels):
        channels.append(SeqChannelSpec.unpack(data[offset : offset + SEQ_CHANNEL_BYTES]))
        offset += SEQ_CHANNEL_BYTES
    cameras = []
    for _ in range(n_cameras):
        cameras.append(SeqCameraSpec.unpack(data[offset : offset + WIRE_CAMERA_BYTES]))
        offset += WIRE_CAMERA_BYTES

    return SequencerProgram(loop=loop, channels=channels, cameras=cameras, wait_timeout_us=wait_timeout_us)


@dataclasses.dataclass(frozen=True)
class SequencerStatus:
    """Sequencer progress as it rides bytes 14..17 of every 10 ms status packet."""

    state: SeqState
    error: Union[SeqError, int]
    detail: int
    frames_fired: int

    @classmethod
    def from_response_bytes(cls, state_byte: int, detail: int, frames_hi: int, frames_lo: int) -> "SequencerStatus":
        return cls(
            # 3 bits -> every value is a defined SeqState; 5 bits -> SeqError may not be.
            state=SeqState(state_byte >> 5),
            error=_coerce(SeqError, state_byte & 0x1F),
            detail=detail,
            frames_fired=(frames_hi << 8) | frames_lo,
        )

    def to_response_bytes(self) -> Tuple[int, int, int, int]:
        return (
            (int(self.state) << 5) | (int(self.error) & 0x1F),
            self.detail & 0xFF,
            (self.frames_fired >> 8) & 0xFF,
            self.frames_fired & 0xFF,
        )

    @property
    def error_name(self) -> str:
        return _error_name(self.error)

    @property
    def refused(self) -> bool:
        """The engine refused the command before acting on it, so a plain resend is safe. False for a run
        that failed under way: frames were fired and the stack axis moved, so the caller re-syncs first."""
        return self.error in REFUSED_BEFORE_ACTING

    @property
    def is_terminal(self) -> bool:
        return self.state in TERMINAL_STATES

    def __str__(self) -> str:
        return f"{self.state.name}/{self.error_name} detail={self.detail} frames_fired={self.frames_fired}"


def refusal_hint(program: SequencerProgram, status: Optional[SequencerStatus]) -> Optional[str]:
    """The remedy for a refusal the program itself cannot explain, or None.

    BAD_STACK_AXIS against a flat (NONE) program: the host's validate() admitted it, so the controller runs
    sequencer firmware from before StackAxisType.NONE (added within wire version 2, so the version check
    cannot catch it). Every other refusal names its own cause in the status.
    """
    if (
        status is not None
        and status.error == SeqError.BAD_STACK_AXIS
        and program.loop.stack_axis_type == StackAxisType.NONE
    ):
        return (
            "the controller's sequencer firmware predates the flat (NONE) stack axis; flash the firmware from "
            "this tree to run a single plane hardware-sequenced"
        )
    return None
