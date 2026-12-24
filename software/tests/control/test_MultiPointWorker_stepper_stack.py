"""Hardware-sequenced z-stacks on the Z stepper: what the worker does around the bursts.

A bare MultiPointWorker (no __init__) on a fake stage and a fake controller that share one Z counter. The
burst runner is replaced by a recorder that leaves the counter where the controller would (on the top
plane after a good burst, part-way after a failed one), so the tests are about the worker's own part: the
reference and the preparation, the compensated return to the stack bottom after every burst, what an
autofocus does to the bottom it holds, and what stops the acquisition.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import control._def
import squid.abc
from control._def import AXIS
from control.core.job_processing import AcquisitionInfo, ZarrWriterInfo
from control.core.multi_point_worker import MultiPointWorker
from control.core.sequenced_acquisition import (
    ChannelPlan,
    ControllerDidNotStop,
    StackPlan,
    StackReturnFailed,
    StepperStack,
    burst_plans,
)
from control.sequencer_program import StackAxisType
from squid.config import AxisConfig, DirectionSign

NZ = 5
DZ_UM = 1.5
DZ_USTEPS = 16  # 1.5 um on a 0.3 mm screw, 200 full steps, 16 microsteps
HALF_STACK_USTEPS = 2 * DZ_USTEPS  # From Center starts round((NZ - 1) / 2) = 2 steps below the centre
Z_MIN_MM = 0.05


def _z_axis():
    return AxisConfig(
        MOVEMENT_SIGN=DirectionSign.DIRECTION_SIGN_POSITIVE,
        USE_ENCODER=False,
        ENCODER_SIGN=DirectionSign.DIRECTION_SIGN_POSITIVE,
        ENCODER_STEP_SIZE=0.0001,
        FULL_STEPS_PER_REV=200,
        SCREW_PITCH=0.3,
        MICROSTEPS_PER_STEP=16,
        MAX_SPEED=3.8,
        MAX_ACCELERATION=100,
        MIN_POSITION=Z_MIN_MM,
        MAX_POSITION=6.0,
        PID=None,
    )


Z_AXIS = _z_axis()
START = Z_AXIS.convert_real_units_to_ustep(1.0)  # where Z is when the first FOV begins (its focus)


def _mm(usteps: int) -> float:
    return Z_AXIS.convert_to_real_units(usteps)


class _Controller:
    """The controller's Z counter, and nothing else of it."""

    def __init__(self, z: int):
        self.z = z
        self.seq_upload = MagicMock()
        self.next_wait_raises = None

    def get_pos(self):
        return (0, 0, self.z, 0)

    def wait_till_operation_is_completed(self, *args, **kwargs):
        if self.next_wait_raises is not None:
            error, self.next_wait_raises = self.next_wait_raises, None
            raise error


class _Stage:
    """Z moves land on the fake controller's counter; every one the worker sends is recorded."""

    def __init__(self, controller: _Controller):
        self.controller = controller
        self.calls = []  # ("move_z", rel_mm) / ("move_z_to", abs_mm), in order
        self.next_move_to_raises = None
        self.next_move_to_lands_off = 0  # usteps
        self.moves_to_land_off = []  # usteps per move_z_to call, in order (then next_move_to_lands_off)

    def get_config(self):
        return SimpleNamespace(Z_AXIS=Z_AXIS)

    def controller_z_axis(self):
        return AXIS.Z

    def get_pos(self):
        return squid.abc.Pos(x_mm=10.0, y_mm=20.0, z_mm=_mm(self.controller.z), theta_rad=None)

    def move_z(self, rel_mm):
        self.calls.append(("move_z", rel_mm))
        self.controller.z += Z_AXIS.convert_real_units_to_ustep(rel_mm)

    def move_z_to(self, abs_mm):
        self.calls.append(("move_z_to", abs_mm))
        if self.next_move_to_raises is not None:
            error, self.next_move_to_raises = self.next_move_to_raises, None
            raise error
        off = self.moves_to_land_off.pop(0) if self.moves_to_land_off else self.next_move_to_lands_off
        self.controller.z = Z_AXIS.convert_real_units_to_ustep(abs_mm) + off
        self.next_move_to_lands_off = 0

    def z_moves(self):
        return [name for name, _ in self.calls]


class _LaserAF:
    """A laser autofocus whose outcome each test sets: (succeeded, usteps it leaves Z moved by) per call."""

    piezo = None  # it corrects with the stage

    def __init__(self, controller: _Controller):
        self.controller = controller
        self.outcomes = []
        self.started_at = []  # the Z counter each attempt started from

    def move_to_target(self, target_um):
        self.started_at.append(self.controller.z)
        succeeded, moved_usteps = self.outcomes.pop(0)
        self.controller.z += moved_usteps
        return succeeded

    def apply_relative_offset_um(self, offset_um):
        raise AssertionError("no region offset in these tests")


def _channel(name):
    ch = MagicMock()
    ch.name = name
    ch.exposure_time = 20.0
    ch.analog_gain = 10.0
    ch.filter_position = None
    ch.z_offset_um = 0.0
    return ch


A = _channel("A")
B = _channel("B")


def _worker(
    channels=(A,),
    *,
    z_stacking_config="FROM CENTER",
    z_stack_order="CHANNEL FIRST",
    laser_af=False,
    laser_af_per_stack=False,
    outcomes=(),
    start=START,
):
    """outcomes: what each burst does, in order ("ok" when the list has run out): "ok", "fail" (the controller
    stopped one step up), "abort" (the user aborted during the burst), "did not stop"."""
    channels = list(channels)
    w = MultiPointWorker.__new__(MultiPointWorker)
    w.selected_configurations = channels
    w.z_stack_order = z_stack_order
    w.z_stacking_config = z_stacking_config
    w.NZ = NZ
    w.deltaZ = DZ_UM / 1000
    w.Nt = 2
    w.time_point = 0
    w.do_reflection_af = laser_af
    w.do_autofocus = False
    w.laser_af_per_stack = laser_af_per_stack
    w.use_piezo = False
    w.piezo = None
    w.microcontroller = _Controller(start)
    w.stage = _Stage(w.microcontroller)
    w.laser_auto_focus_controller = _LaserAF(w.microcontroller)
    w.region_laser_af_offsets = {}
    w.camera = MagicMock()
    w.camera.get_strobe_time.return_value = 0.0
    w.liveController = MagicMock()
    w._log = MagicMock()
    w._sleep = MagicMock()
    w.callbacks = MagicMock()
    w._last_time_point_z_pos = {}
    w.af_fov_count = 0
    w._timepoint_fov_count = 0
    w._laser_af_successes = w._laser_af_failures = 0
    w._laser_af_per_stack_successes = w._laser_af_per_stack_failures = 0
    w._current_z_offset_um = 0.0
    w._applied_config = None
    w._burst_configs = None
    w._sequenced_program = None
    w._sequence_unresolved = False
    w._stepper_stack = None
    w._stepper_floor_warned = False
    plans = [
        ChannelPlan(name=ch.name, exposure_ms=ch.exposure_time, source_code=11 + i, dac_percent=50.0, z_offset_um=0.0)
        for i, ch in enumerate(channels)
    ]
    w._burst_channel_plans = plans
    w._stack_plan = StackPlan.for_acquisition(
        nz=NZ,
        stack_axis=StackAxisType.STEPPER,
        piezo_range_um=None,
        piezo_flip=False,
        z_axis=Z_AXIS,
        stepper_axis_id=AXIS.Z,
    )
    w._program_kwargs = dict(
        n_layers=NZ,
        dz_um=DZ_UM,
        stack=w._stack_plan,
        z_settle_ms=20,
        intensity_factor=1.0,
        wait_timeout_s=5.0,
        illum_lead_us=0,
    )
    w._sequenced_bursts = burst_plans(z_stack_order, len(plans))
    w._burst_dispatcher = MagicMock()
    w.update_coordinates_dataframe = MagicMock()
    w.aborted = False
    w.abort_requested_fn = lambda: w.aborted
    w.handle_acquisition_abort = MagicMock()
    # The real one fails the run, which is an abort the loops around a burst see.
    w._ask_user_to_intervene = MagicMock(side_effect=lambda message: setattr(w, "aborted", True))
    w.runs = []  # one record per burst the controller was asked to run
    pending = list(outcomes)

    def run(captures, stack_start, channel):
        w.runs.append(
            dict(
                stack_start=stack_start,
                channel=channel,
                z_when_started=w.microcontroller.z,
                z_moves_before=len(w.stage.calls),
                name=captures[0].configuration.name,
                z_mm=[c.position.z_mm for c in captures],
                z_piezo_um=[c.z_piezo_um for c in captures],
            )
        )
        outcome = pending.pop(0) if pending else "ok"
        if outcome == "did not stop":
            w.microcontroller.z = stack_start + 2 * DZ_USTEPS
            raise ControllerDidNotStop("injected: the controller did not report the run over")
        if outcome == "fail":
            w.microcontroller.z = stack_start + DZ_USTEPS
            return None, "injected failure"
        if outcome == "abort":
            w.microcontroller.z = stack_start + 2 * DZ_USTEPS
            w.aborted = True
            return None, "the hardware sequence was cancelled"
        w.microcontroller.z = stack_start + (NZ - 1) * DZ_USTEPS  # a stepper program ends on the top plane
        return [(MagicMock(), c) for c in captures], None

    w._run_sequenced_burst = run
    return w


BOTTOM = START - HALF_STACK_USTEPS  # of a From Center stack around START


# --- the reference and the preparation ------------------------------------------------------------


def test_the_reference_is_taken_before_the_preparation_and_the_start_after_it():
    w = _worker()

    w.acquire_at_position("A1", "/tmp", 0)

    assert w.stage.calls[0] == ("move_z", pytest.approx(-0.003))  # From Center: half a stack down, compensated
    assert w.runs[0]["z_moves_before"] == 1 and w.runs[0]["z_when_started"] == BOTTOM
    assert w.runs[0]["stack_start"] == BOTTOM  # the counter, read after the preparation
    assert w._stepper_stack == StepperStack(z_ref_mm=pytest.approx(_mm(START)), stack_start=BOTTOM)


def test_a_from_bottom_stack_starts_where_z_is():
    w = _worker(z_stacking_config="FROM BOTTOM")

    w.acquire_at_position("A1", "/tmp", 0)

    assert w.runs[0]["stack_start"] == START and w.runs[0]["z_moves_before"] == 0
    assert w._stepper_stack == StepperStack(z_ref_mm=pytest.approx(_mm(START)), stack_start=START)


def test_a_held_bottom_is_reused_without_a_move():
    w = _worker()

    w.acquire_at_position("A1", "/tmp", 0)
    moves_after_first_fov = len(w.stage.calls)
    w.acquire_at_position("A1", "/tmp", 1)

    assert w.runs[1]["z_moves_before"] == moves_after_first_fov  # nothing moved Z before the second SEQ_RUN
    assert [run["stack_start"] for run in w.runs] == [BOTTOM, BOTTOM]
    # One preparation for both FOVs, and one compensated return per burst.
    assert w.stage.z_moves() == ["move_z", "move_z_to", "move_z_to"]


def test_an_explicit_z_move_takes_a_new_reference():
    w = _worker()
    w.acquire_at_position("A1", "/tmp", 0)

    w.move_to_z_level(1.01)
    w.acquire_at_position("A1", "/tmp", 1)

    new_reference = Z_AXIS.convert_real_units_to_ustep(1.01)
    assert w.runs[1]["stack_start"] == new_reference - HALF_STACK_USTEPS
    assert w._stepper_stack.z_ref_mm == pytest.approx(_mm(new_reference))


def test_an_explicit_z_move_onto_the_counter_the_stage_rests_at_is_still_a_new_reference():
    """A focus-map z that happens to be the bottom of the stack before: the stack asked for is centred on it."""
    w = _worker()
    w.acquire_at_position("A1", "/tmp", 0)

    w.move_to_z_level(_mm(BOTTOM))
    w.acquire_at_position("A1", "/tmp", 1)

    assert w.runs[1]["stack_start"] == BOTTOM - HALF_STACK_USTEPS


@pytest.mark.parametrize("config, bottom", [("FROM CENTER", BOTTOM), ("FROM BOTTOM", START)])
@pytest.mark.parametrize("nudge", [5, -5])
def test_z_moved_from_outside_while_resting_on_the_bottom_shifts_the_stack_by_that_much(config, bottom, nudge):
    """The focus wheel between two FOVs (the controller locks it only during a move or a sequence): the user
    moved the focus, so the next stack is the one before, shifted - not a new stack centred on the bottom."""
    w = _worker(z_stacking_config=config)
    w.acquire_at_position("A1", "/tmp", 0)
    assert w.microcontroller.z == bottom

    w.microcontroller.z += nudge
    w.acquire_at_position("A1", "/tmp", 1)

    assert w.runs[1]["stack_start"] == w.runs[1]["z_when_started"] == bottom + nudge
    assert w._stepper_stack.z_ref_mm == pytest.approx(_mm(START + nudge))
    w._climb_to_stack_reference()
    assert w.microcontroller.z == START + nudge


def test_after_z_moved_from_outside_the_stage_comes_to_the_new_bottom_from_above_the_way_every_stack_does():
    w = _worker()
    w.acquire_at_position("A1", "/tmp", 0)
    moves = len(w.stage.calls)

    w.microcontroller.z -= 5  # downward: the screw was reversed
    w.acquire_at_position("A1", "/tmp", 1)

    to_the_reference, preparation = w.stage.calls[moves : w.runs[1]["z_moves_before"]]
    assert to_the_reference == ("move_z_to", pytest.approx(_mm(START - 5)))
    assert preparation == ("move_z", pytest.approx(-_mm(HALF_STACK_USTEPS)))  # the compensated move down


def test_a_per_fov_laser_autofocus_starts_from_the_focus_of_the_fov_before_not_from_the_bottom():
    """As in a software-sequenced run, which is back on the focus after every stack: from the bottom, half a
    stack below, the focus can be out of the autofocus's reach."""
    w = _worker(laser_af=True)
    w.laser_auto_focus_controller.outcomes = [(True, 0), (True, 0)]

    w.acquire_at_position("A1", "/tmp", 0)
    moves_after_first_fov = len(w.stage.calls)
    w.acquire_at_position("A1", "/tmp", 1)

    assert w.laser_auto_focus_controller.started_at == [START, START]
    assert w.stage.calls[moves_after_first_fov] == ("move_z_to", pytest.approx(_mm(START)))  # up: a plain move
    assert w.runs[1]["stack_start"] == w.runs[1]["z_when_started"] == BOTTOM
    assert w._stepper_stack.z_ref_mm == pytest.approx(_mm(START))


def test_a_successful_autofocus_that_ends_on_the_counter_the_stage_rested_at_still_takes_a_new_reference():
    """The focus really is where the bottom of the stack before was: the stack is prepared from it (a reused
    bottom would image half a stack too high)."""
    w = _worker(laser_af=True)
    w.laser_auto_focus_controller.outcomes = [(True, 0), (True, -HALF_STACK_USTEPS)]

    w.acquire_at_position("A1", "/tmp", 0)
    w.acquire_at_position("A1", "/tmp", 1)

    assert w.runs[0]["stack_start"] == BOTTOM
    assert w.runs[1]["stack_start"] == BOTTOM - HALF_STACK_USTEPS
    assert w._stepper_stack.z_ref_mm == pytest.approx(_mm(BOTTOM))


def test_a_from_bottom_stack_needs_no_move_before_the_autofocus():
    w = _worker(laser_af=True, z_stacking_config="FROM BOTTOM")
    w.laser_auto_focus_controller.outcomes = [(True, 0), (True, 0)]

    w.acquire_at_position("A1", "/tmp", 0)
    moves_after_first_fov = len(w.stage.calls)
    w.acquire_at_position("A1", "/tmp", 1)

    assert w.laser_auto_focus_controller.started_at == [START, START]  # the reference is the bottom
    assert w.runs[1]["z_moves_before"] == moves_after_first_fov


@pytest.mark.parametrize("succeeds", [True, False])
def test_an_autofocus_after_z_was_moved_from_outside_starts_from_the_shifted_focus(succeeds):
    w = _worker(laser_af=True)
    w.laser_auto_focus_controller.outcomes = [(True, 0), (succeeds, 0)]
    w.acquire_at_position("A1", "/tmp", 0)

    w.microcontroller.z += 5  # the focus wheel, while the stage rests on the bottom
    w.acquire_at_position("A1", "/tmp", 1)

    assert w.laser_auto_focus_controller.started_at[1] == START + 5
    assert w.runs[1]["stack_start"] == w.runs[1]["z_when_started"] == BOTTOM + 5


def _contrast_af_worker(monkeypatch, fovs_per_af, focus_moves=()):
    """A worker whose contrast autofocus, when it runs, moves Z by the next of focus_moves (usteps; 0 when the
    list has run out). w.af_started_at: the Z counter each autofocus started from."""
    monkeypatch.setattr(control._def.Acquisition, "NUMBER_OF_FOVS_PER_AF", fovs_per_af)
    w = _worker()
    w.do_autofocus = True
    w._autofocus_channel_name = "BF LED matrix full"
    w.objectiveStore = MagicMock()
    w.autofocusController = MagicMock()
    w.af_started_at = []
    pending = list(focus_moves)

    def autofocus():
        w.af_started_at.append(w.microcontroller.z)
        w.microcontroller.z += pending.pop(0) if pending else 0

    w.autofocusController.autofocus.side_effect = autofocus
    return w


def test_a_contrast_autofocus_starts_from_the_focus_of_the_fov_before_not_from_the_bottom(monkeypatch):
    """Its search reaches a few um around where it starts: from the bottom of a tall From Center stack the
    focus would be outside it, and the edge of the search would become the next reference."""
    w = _contrast_af_worker(monkeypatch, fovs_per_af=1)

    w.acquire_at_position("A1", "/tmp", 0)
    w.acquire_at_position("A1", "/tmp", 1)

    assert w.af_started_at == [START, START]
    assert [run["stack_start"] for run in w.runs] == [BOTTOM, BOTTOM]
    assert all(run["z_when_started"] == BOTTOM for run in w.runs)


def test_a_contrast_autofocus_that_ends_on_the_counter_the_stage_rested_at_still_takes_a_new_reference(monkeypatch):
    w = _contrast_af_worker(monkeypatch, fovs_per_af=1, focus_moves=[0, -HALF_STACK_USTEPS])

    w.acquire_at_position("A1", "/tmp", 0)
    w.acquire_at_position("A1", "/tmp", 1)

    assert [run["stack_start"] for run in w.runs] == [BOTTOM, BOTTOM - HALF_STACK_USTEPS]


def test_a_fov_whose_contrast_autofocus_is_not_due_stays_on_the_bottom(monkeypatch):
    w = _contrast_af_worker(monkeypatch, fovs_per_af=1000)  # it runs at the first FOV only

    w.acquire_at_position("A1", "/tmp", 0)
    moves_after_first_fov = len(w.stage.calls)
    w.acquire_at_position("A1", "/tmp", 1)

    assert w.af_started_at == [START]
    assert w.runs[1]["z_moves_before"] == moves_after_first_fov  # no move up, no preparation
    assert w.runs[1]["stack_start"] == BOTTOM


def test_a_failed_laser_autofocus_that_moved_nothing_keeps_the_stack():
    w = _worker(laser_af=True)
    w.laser_auto_focus_controller.outcomes = [(True, 0), (False, 0)]

    w.acquire_at_position("A1", "/tmp", 0)
    moves_after_first_fov = len(w.stage.calls)
    w.acquire_at_position("A1", "/tmp", 1)

    # Up to the focus for the attempt, and back down onto the bottom held (compensated): no new preparation.
    assert w.stage.calls[moves_after_first_fov:][:2] == [
        ("move_z_to", pytest.approx(_mm(START))),
        ("move_z_to", pytest.approx(_mm(BOTTOM))),
    ]
    assert w.runs[1]["z_moves_before"] == moves_after_first_fov + 2
    assert w.runs[1]["stack_start"] == w.runs[1]["z_when_started"] == w.runs[0]["stack_start"]


def test_a_failed_laser_autofocus_after_a_partial_move_goes_back_to_the_bottom():
    w = _worker(laser_af=True)
    w.laser_auto_focus_controller.outcomes = [(True, 0), (False, 32)]  # the failed attempt leaves Z 3 um up

    w.acquire_at_position("A1", "/tmp", 0)
    moves_after_first_fov = len(w.stage.calls)
    w.acquire_at_position("A1", "/tmp", 1)

    # From the focus the attempt started at, one compensated move back to the held bottom, and the burst
    # starts there: no new reference 3 um up.
    assert w.laser_auto_focus_controller.started_at[1] == START
    assert w.stage.calls[moves_after_first_fov + 1] == ("move_z_to", pytest.approx(_mm(BOTTOM)))
    assert w.runs[1]["z_moves_before"] == moves_after_first_fov + 2
    assert w.runs[1]["stack_start"] == w.runs[1]["z_when_started"] == BOTTOM


def test_a_failed_per_stack_autofocus_in_z_first_keeps_the_bottom():
    w = _worker([A, B], z_stack_order="Z FIRST", laser_af=True, laser_af_per_stack=True)
    # Per FOV it anchors; before the second channel's stack it fails, 3 um up.
    w.laser_auto_focus_controller.outcomes = [(True, 0), (False, 32)]

    w.acquire_at_position("A1", "/tmp", 0)

    assert [run["name"] for run in w.runs] == ["A", "B"]
    assert w.runs[1]["stack_start"] == w.runs[0]["stack_start"] == BOTTOM
    assert w.runs[1]["z_when_started"] == BOTTOM


def test_a_successful_per_stack_autofocus_prepares_the_stack_once_from_the_new_anchor():
    w = _worker([A, B], z_stack_order="Z FIRST", laser_af=True, laser_af_per_stack=True)
    # Before the second channel's stack the autofocus puts Z on a focus 1.5 um above the first one.
    w.laser_auto_focus_controller.outcomes = [(True, 0), (True, HALF_STACK_USTEPS + DZ_USTEPS)]

    w.acquire_at_position("A1", "/tmp", 0)

    assert w.runs[1]["stack_start"] == BOTTOM + DZ_USTEPS  # half a stack below the new anchor, not a whole one
    assert w.stage.z_moves() == ["move_z", "move_z_to", "move_z", "move_z_to"]  # prepare, return, prepare, return


def test_a_failed_autofocus_with_no_bottom_held_uses_the_current_z_as_the_reference():
    w = _worker(laser_af=True)
    w.laser_auto_focus_controller.outcomes = [(False, 32)]  # the first FOV: nothing is held yet

    w.acquire_at_position("A1", "/tmp", 0)

    assert w._stepper_stack.z_ref_mm == pytest.approx(_mm(START + 32))  # as the software path: where Z is now
    assert w.runs[0]["stack_start"] == START + 32 - HALF_STACK_USTEPS


# --- the return to the bottom after every burst ---------------------------------------------------


def test_the_stage_is_returned_after_a_good_burst():
    w = _worker()

    w.acquire_at_position("A1", "/tmp", 0)

    assert w.stage.calls[-1] == ("move_z_to", pytest.approx(_mm(BOTTOM)))  # absolute: the stage compensates it
    assert w.microcontroller.z == BOTTOM
    assert w._burst_dispatcher.submit.call_count == 1


def test_the_stage_is_returned_after_a_failed_burst_before_the_retry():
    w = _worker(outcomes=["fail"])

    w.acquire_at_position("A1", "/tmp", 0)

    assert len(w.runs) == 2
    assert w.runs[1]["z_when_started"] == w.runs[1]["stack_start"] == BOTTOM  # back on the bottom for the retry
    assert w.stage.z_moves() == ["move_z", "move_z_to", "move_z_to"]


def test_the_stage_is_returned_after_an_abort_during_the_burst():
    w = _worker(outcomes=["abort"])

    w.acquire_at_position("A1", "/tmp", 0)

    assert len(w.runs) == 1
    assert w.stage.calls[-1] == ("move_z_to", pytest.approx(_mm(BOTTOM)))
    assert w.microcontroller.z == BOTTOM
    w.handle_acquisition_abort.assert_called_once()
    w._burst_dispatcher.submit.assert_not_called()


def test_z_first_is_back_on_the_bottom_before_the_next_channels_filter_move():
    w = _worker([A, B], z_stack_order="Z FIRST")
    z_at_filter_move = []
    w.liveController.apply_emission_filter.side_effect = lambda config: z_at_filter_move.append(
        (config.name, w.microcontroller.z)
    )

    w.acquire_at_position("A1", "/tmp", 0)

    assert z_at_filter_move == [("A", BOTTOM), ("B", BOTTOM)]
    assert [(run["channel"], run["stack_start"]) for run in w.runs] == [(0, BOTTOM), (1, BOTTOM)]


def test_no_return_is_sent_when_the_controller_did_not_stop():
    """The controller may still be stepping Z: the worker sends it nothing, and holds no bottom to climb from."""
    w = _worker(outcomes=["did not stop"])

    w.acquire_at_position("A1", "/tmp", 0)

    w._ask_user_to_intervene.assert_called_once()
    assert w._stepper_stack is None
    w._climb_to_stack_reference()
    assert w.stage.z_moves() == ["move_z"]  # the preparation only


def _assert_stopped_after_the_first_burst(w):
    assert len(w.runs) == 1  # the second channel's burst never ran
    assert w._burst_dispatcher.submit.call_count == 1  # the good burst's frames are saved
    w._ask_user_to_intervene.assert_called_once()
    message = w._ask_user_to_intervene.call_args[0][0]
    assert "region A1, FOV 0" in message and "did not return to the stack bottom" in message
    assert "restart the acquisition" in message
    assert w._stepper_stack is None
    moves = len(w.stage.calls)
    w._climb_to_stack_reference()
    assert len(w.stage.calls) == moves  # where Z is, is not known: no further move from the worker
    return message


def test_a_return_that_raises_stops_the_acquisition():
    w = _worker([A, B], z_stack_order="Z FIRST")
    w.stage.next_move_to_raises = TimeoutError("Z did not reach its target")

    w.acquire_at_position("A1", "/tmp", 0)

    assert "Z did not reach its target" in _assert_stopped_after_the_first_burst(w)


def test_a_controller_that_does_not_answer_before_the_return_stops_the_acquisition_with_the_message():
    w = _worker([A, B], z_stack_order="Z FIRST")
    w.acquire_at_position("A1", "/tmp", 0)
    w._ask_user_to_intervene.assert_not_called()
    stack = w._stepper_stack
    w.microcontroller.z = stack.stack_start + DZ_USTEPS
    w.microcontroller.next_wait_raises = TimeoutError("no answer from the controller")

    with pytest.raises(StackReturnFailed, match="no answer from the controller"):
        w._return_to_stepper_stack_bottom(stack)


def test_a_return_that_lands_one_ustep_off_stops_the_acquisition():
    w = _worker([A, B], z_stack_order="Z FIRST")
    w.stage.next_move_to_lands_off = 1

    w.acquire_at_position("A1", "/tmp", 0)

    message = _assert_stopped_after_the_first_burst(w)
    assert str(BOTTOM + 1) in message and str(BOTTOM) in message  # where it is, and where it should be


def test_a_failed_return_after_a_failed_autofocus_stops_the_acquisition():
    w = _worker(laser_af=True)
    w.laser_auto_focus_controller.outcomes = [(True, 0), (False, 32)]
    w.acquire_at_position("A1", "/tmp", 0)
    w.stage.moves_to_land_off = [0, 1]  # the move up to the focus is fine; the return lands one microstep off

    w.acquire_at_position("A1", "/tmp", 1)

    assert len(w.runs) == 1  # no burst at the second FOV
    assert "did not return to the stack bottom" in w._ask_user_to_intervene.call_args[0][0]
    assert w._stepper_stack is None


def test_an_unexpected_error_out_of_the_stack_ends_the_run_and_the_worker_moves_nothing_more():
    """An error on its way out of a stack (here the frames cannot be handed over) is the one that ends the run.
    A stepper stack has no piezo to put back, and the worker sends the stage nothing either: the acquisition's
    end moves it to its start position, as after every run (MultiPointController)."""
    w = _worker()
    w._burst_dispatcher.submit.side_effect = RuntimeError("the save pipeline is gone")

    with pytest.raises(RuntimeError, match="the save pipeline is gone"):
        w.acquire_at_position("A1", "/tmp", 0)

    assert w.stage.z_moves() == ["move_z"]  # the preparation; nothing after the burst
    assert w.microcontroller.z == BOTTOM + (NZ - 1) * DZ_USTEPS  # where the program ended
    w._log.error.assert_not_called()  # nothing was tried on a piezo that is not there


def test_a_bottom_within_5_um_of_the_z_floor_is_warned_about_once():
    """The stage cannot overshoot below the floor, so the return there is not backlash-compensated, as in the
    software path. Said once per acquisition, with the bottom and the limit."""
    start = Z_AXIS.convert_real_units_to_ustep(Z_MIN_MM + 0.002) + HALF_STACK_USTEPS  # bottom 2 um above the floor
    w = _worker(start=start)

    w.acquire_at_position("A1", "/tmp", 0)
    w.move_to_z_level(_mm(start))
    w.acquire_at_position("A1", "/tmp", 1)

    warnings = [call.args[0] for call in w._log.warning.call_args_list if "backlash" in call.args[0]]
    assert len(warnings) == 1
    assert "0.0520 mm" in warnings[0] and "0.0500 mm" in warnings[0]


def test_a_bottom_clear_of_the_z_floor_is_not_warned_about():
    w = _worker()

    w.acquire_at_position("A1", "/tmp", 0)

    assert not [call for call in w._log.warning.call_args_list if "backlash" in call.args[0]]


# --- the reference: across time points, and at the end ------------------------------------------------


def test_the_time_point_anchor_is_the_reference():
    w = _worker(laser_af=True)
    w.laser_auto_focus_controller.outcomes = [(True, 0)]

    w.acquire_at_position("A1", "/tmp", 0)

    assert w._last_time_point_z_pos == {("A1", 0): pytest.approx(_mm(START))}  # not the bottom the stage rests on


def test_the_climb_at_the_end_goes_to_the_last_reference():
    w = _worker()
    w.acquire_at_position("A1", "/tmp", 0)

    w._climb_to_stack_reference()

    assert w.stage.calls[-1] == ("move_z_to", pytest.approx(_mm(START)))  # upward: nothing to compensate
    assert w.microcontroller.z == START
    w._climb_to_stack_reference()  # once: the stage is not on a bottom any more
    assert w.stage.z_moves().count("move_z_to") == 2  # the return and the one climb


def test_the_climb_at_the_end_is_only_made_from_the_bottom():
    w = _worker()
    w.acquire_at_position("A1", "/tmp", 0)
    w.microcontroller.z += 100  # something else moved Z since
    moves = len(w.stage.calls)

    w._climb_to_stack_reference()

    assert len(w.stage.calls) == moves


def test_a_from_bottom_stack_needs_no_climb():
    w = _worker(z_stacking_config="FROM BOTTOM")
    w.acquire_at_position("A1", "/tmp", 0)
    moves = len(w.stage.calls)

    w._climb_to_stack_reference()

    assert len(w.stage.calls) == moves  # the reference is the bottom


def test_only_a_stepper_plan_says_its_sequence_steps_the_stage():
    """What keeps the stage reserved after a sequence the controller did not stop (the acquisition's end)."""
    w = _worker()
    assert w.hardware_sequence_steps_the_stage() is True

    w._stack_plan = StackPlan.for_acquisition(
        nz=NZ, stack_axis=StackAxisType.PIEZO, piezo_range_um=300.0, piezo_flip=False
    )
    assert w.hardware_sequence_steps_the_stage() is False
    w._stack_plan = None  # a software-sequenced acquisition
    assert w.hardware_sequence_steps_the_stage() is False


def test_the_floor_warning_uses_the_stages_own_overshoot():
    from control.core import multi_point_worker
    from squid.stage.cephla import CephlaStage

    assert multi_point_worker._Z_BACKLASH_OVERSHOOT_MM == CephlaStage._BACKLASH_COMPENSATION_DISTANCE_MM


# --- metadata -----------------------------------------------------------------------------------------


def test_the_quantized_spacing_is_handed_to_every_saving_process_for_ome_tiff_and_zarr():
    """The job runners were given the requested spacing when they were made, before it was known that the run
    is stepper-sequenced."""
    w = _worker()
    w._physical_size_z_um = 1.4
    w.acquisition_info = AcquisitionInfo(
        total_time_points=1,
        total_z_levels=NZ,
        total_channels=1,
        channel_names=["A"],
        experiment_path="/tmp",
        time_increment_s=0.0,
        physical_size_z_um=1.4,
        physical_size_x_um=0.3,
        physical_size_y_um=0.3,
    )
    w._zarr_writer_info = ZarrWriterInfo(base_path="/tmp", t_size=1, c_size=1, z_size=NZ, z_step_um=1.4)
    runner, other_runner = MagicMock(), MagicMock()
    w._job_runners = [("save", runner), ("no process", None), ("view", other_runner)]

    w._record_sequenced_z_spacing(1.40625)

    assert w._physical_size_z_um == 1.40625
    for each in (runner, other_runner):
        (info,), _ = each.set_acquisition_info.call_args
        (zarr_info,), _ = each.set_zarr_writer_info.call_args
        assert (info.physical_size_z_um, zarr_info.z_step_um) == (1.40625, 1.40625)
        assert (info.total_z_levels, info.physical_size_x_um, zarr_info.z_size) == (NZ, 0.3, NZ)  # the rest is kept


def test_the_quantized_spacing_without_zarr_saving_touches_only_the_ome_info():
    w = _worker()
    w.acquisition_info = AcquisitionInfo(
        total_time_points=1,
        total_z_levels=NZ,
        total_channels=1,
        channel_names=["A"],
        experiment_path="/tmp",
        time_increment_s=0.0,
        physical_size_z_um=1.4,
        physical_size_x_um=0.3,
        physical_size_y_um=0.3,
    )
    w._zarr_writer_info = None
    runner = MagicMock()
    w._job_runners = [("save", runner)]

    w._record_sequenced_z_spacing(1.40625)

    assert runner.set_acquisition_info.call_args[0][0].physical_size_z_um == 1.40625
    runner.set_zarr_writer_info.assert_not_called()


def test_each_plane_is_recorded_at_the_controllers_own_target_and_without_a_piezo_z():
    w = _worker([A, B])

    w.acquire_at_position("A1", "/tmp", 0)

    planes_mm = [_mm(BOTTOM + z * DZ_USTEPS) for z in range(NZ)]
    assert w.runs[0]["z_mm"] == pytest.approx([z for z in planes_mm for _ in "AB"])
    assert w.runs[0]["z_piezo_um"] == [None] * (NZ * 2)
    rows = w.update_coordinates_dataframe.call_args_list
    assert [call.args[1] for call in rows] == list(range(NZ))
    assert [call.args[2].z_mm for call in rows] == pytest.approx(planes_mm)
    assert {(call.args[2].x_mm, call.args[2].y_mm) for call in rows} == {(10.0, 20.0)}
