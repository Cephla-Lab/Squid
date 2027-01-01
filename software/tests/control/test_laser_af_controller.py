"""LaserAutofocusController, driving hardware fakes that record what they are told to do."""

import itertools
import math
import sys
import time
import types
from unittest.mock import MagicMock

import numpy as np
import pytest

import control._def
from control._def import SpotDetectionMode
from control.core.laser_auto_focus_controller import (
    FAILURE_NO_SPOT,
    FAILURE_SPOT_NOT_ACCEPTED,
    LaserAutofocusController,
)
from control.models import LaserAFConfig
from control.piezo import PiezoStage
from control.widgets import LaserAutofocusSettingWidget
from tests.control.test_laser_af_laser_off import spot_frame as spot_frame_of_shape

REFERENCE_X_PX = 760.0
PIXEL_TO_UM = 0.2
START_Z_UM = 150.0
PIEZO_RANGE_UM = 300.0
BLANK = np.zeros((256, 1536), dtype=np.uint8)
SETTLE = ("sleep", control._def.MULTIPOINT_PIEZO_DELAY_MS / 1000)
LONG_SETTLE = ("sleep", 0.2)  # after a move of a search longer than 30 um


def spot_frame(x_px):
    """A spot on the centre row of an otherwise black frame."""
    return spot_frame_of_shape(BLANK.shape, x_px, BLANK.shape[0] / 2)


AT_REFERENCE = spot_frame(REFERENCE_X_PX)
VIEW_UM = 20.0  # a surface further than this from where z is gives no spot


def wide_spot_frame(x_px):
    """A spot that is found where a spot of the reference's shape would be, and fails the shape check."""
    x = np.arange(BLANK.shape[1])
    y = np.arange(BLANK.shape[0])
    across = np.exp(-((x - x_px) ** 2) / (2 * 25.0**2))
    return np.round(255 * np.outer(np.exp(-((y - BLANK.shape[0] / 2) ** 2) / (2 * 25.0**2)), across)).astype(np.uint8)


def surfaces(good_um=(), wrong_shape_um=()):
    """Frames by where z is: a surface in focus at a height shows its spot (z - height) from the reference, while
    it is in view. The surfaces of a test are far enough apart that one is in view at a time."""

    def frame_at(z_um):
        for heights_um, frame_of in ((good_um, spot_frame), (wrong_shape_um, wide_spot_frame)):
            for height_um in heights_um:
                if abs(z_um - height_um) <= VIEW_UM:
                    return frame_of(REFERENCE_X_PX + (z_um - height_um) / PIXEL_TO_UM)
        return BLANK

    return frame_at


class Hardware:
    """The microcontroller, focus camera and stage of one controller, and the record of what they did.

    z is moved by a PiezoStage on this microcontroller, or by this stage in a controller made without a piezo.
    """

    def __init__(self, frames, start_z_um=START_Z_UM, stage_travel_um=None):
        self.events = []
        # the events, and the switching of the AF laser between them
        self.log = []
        self.laser_is_on = False
        self.position = start_z_um
        self.move_error = None
        # a stage that stops at the ends of its travel, as the PI stage does, instead of raising
        self.stage_travel_um = stage_travel_um
        # the next move stops after this much and raises, as a stage that times out on the way does
        self.fail_next_move_after_um = None
        # a relative move of the stage lands this far off: the PI stage counts it from its last target, not from
        # where it is
        self.relative_move_error_um = 0.0
        # the last frame repeats
        self._frames = itertools.chain(frames, itertools.repeat(frames[-1]))
        # frames by where z is (see surfaces) in place of the list, once set; a frame read with the AF laser off is
        # then dark, and counted
        self.frame_at = None
        self.dark_frames = 0
        self.highest_um = start_z_um  # the highest z of any move
        # what the stage adds to its position each time it is read, in um: a stage that reads a hair differently
        self.readback_noise_um = itertools.repeat(0.0)
        self.callbacks_enabled = True

    @property
    def moves_um(self):
        return [event[1] for event in self.events if event[0] == "move"]

    @property
    def saved_profiles(self):
        """What the controller saved to the profile of its objective, oldest first."""
        return [call.args[2] for call in self.profile_repo.save_laser_af_config.call_args_list]

    @property
    def frame_positions_um(self):
        """Where z was at each frame."""
        return [event[1] for event in self.events if event[0] == "frame"]

    def record(self, event):
        self.events.append(event)
        self.log.append(event)

    def turn_on_AF_laser(self):
        self.laser_is_on = True
        self.log.append(("laser", True))

    def turn_off_AF_laser(self):
        self.laser_is_on = False
        self.log.append(("laser", False))

    def wait_till_operation_is_completed(self):
        pass

    def set_piezo_um(self, position_um):
        self._move_z_to(position_um)

    def _move_z_to(self, position_um):
        if self.move_error is not None:
            raise self.move_error
        if self.fail_next_move_after_um is not None:
            self.position += self.fail_next_move_after_um
            self.fail_next_move_after_um = None
            raise TimeoutError("the stage did not finish its move")
        self.record(("move", round(position_um - self.position, 6)))
        self.position = round(position_um, 6)
        self.highest_um = max(self.highest_um, self.position)

    def enable_callbacks(self, enabled):
        self.callbacks_enabled = enabled

    def get_callbacks_enabled(self):
        return self.callbacks_enabled

    def set_region_of_interest(self, x, y, width, height):
        pass

    def get_resolution(self):
        return BLANK.shape[1], BLANK.shape[0]

    def set_exposure_time(self, exposure_time_ms):
        pass

    def set_analog_gain(self, analog_gain):
        pass

    def next_frame(self):
        self.record(("frame", self.position))
        if self.frame_at is None:
            return next(self._frames)
        if not self.laser_is_on:
            self.dark_frames += 1
            return BLANK
        return self.frame_at(self.position)

    # the stage of a controller without a piezo
    def get_pos(self):
        return types.SimpleNamespace(z_mm=(self.position + next(self.readback_noise_um)) / 1000)

    def move_z(self, mm):
        self.move_z_to((self.position + self.relative_move_error_um) / 1000 + mm)

    def move_z_to(self, mm):
        position_um = mm * 1000
        if self.stage_travel_um is not None:
            position_um = min(max(position_um, self.stage_travel_um[0]), self.stage_travel_um[1])
        self._move_z_to(position_um)


@pytest.fixture
def make_controller(monkeypatch):
    def make(
        frames,
        with_piezo=True,
        with_profile=False,
        start_z_um=START_Z_UM,
        stage_travel_um=None,
        objective_na=0.8,
        new_profile=False,
        **settings,
    ):
        hardware = Hardware(frames, start_z_um, stage_travel_um)
        monkeypatch.setattr(time, "sleep", lambda seconds: hardware.record(("sleep", seconds)))
        # a profile that has nothing saved for the objective yet, or no profile at all
        hardware.profile_repo = MagicMock(current_profile="default" if with_profile else None)
        hardware.profile_repo.get_laser_af_config.return_value = None
        live_controller = types.SimpleNamespace(microscope=types.SimpleNamespace(config_repo=hardware.profile_repo))
        piezo = None
        if with_piezo:
            # the real piezo, so that a move out of its travel raises here as it does on an instrument
            piezo = PiezoStage(hardware, {"OBJECTIVE_PIEZO_RANGE_UM": PIEZO_RANGE_UM})
            piezo.adopt_position(start_z_um)
        objective_store = types.SimpleNamespace(
            current_objective="the objective",
            get_current_objective_info=lambda: {"magnification": 20.0, "NA": objective_na, "tube_lens_f_mm": 180.0},
        )
        controller = LaserAutofocusController(
            microcontroller=hardware,
            camera=hardware,
            liveController=live_controller,
            stage=hardware,
            piezo=piezo,
            objectiveStore=objective_store if with_profile else None,
        )
        controller.get_new_frame = hardware.next_frame
        if new_profile:
            # the settings the controller made itself, for an objective that has none saved
            assert not settings
            return controller, hardware
        controller.is_initialized = True
        controller.laser_af_properties = LaserAFConfig(
            **{
                "x_reference": REFERENCE_X_PX,
                "pixel_to_um": PIXEL_TO_UM,
                "has_reference": True,
                "spot_detection_mode": SpotDetectionMode.SINGLE,
                "laser_af_averaging_n": 1,
                "laser_af_range": 30.0,
                "search_step_um": 10.0,  # not the machine's default, which its .ini may change
                "search_range_down_um": 30.0,
                "search_range_up_um": 20.0,
                **settings,
            }
        )
        return controller, hardware

    return make


# --- the z search of an autofocus move ---


def test_reading_the_displacement_leaves_z_alone_when_there_is_no_spot(make_controller):
    controller, hardware = make_controller([BLANK], search_for_spot=True)

    assert math.isnan(controller.measure_displacement())
    assert hardware.moves_um == []


def test_move_to_target_does_not_search_with_the_setting_off(make_controller):
    controller, hardware = make_controller([BLANK], search_for_spot=False)

    assert not controller.move_to_target(0.0)
    assert hardware.moves_um == []


def test_a_search_with_a_lower_limit_within_the_near_distance_goes_down_then_up(make_controller):
    controller, hardware = make_controller(
        [BLANK], search_for_spot=True, search_range_down_um=30.0, search_range_up_um=20.0
    )

    assert not controller.move_to_target(0.0)

    # the frame where the move starts, then 10 um steps: 30 um down, 20 um up
    assert hardware.frame_positions_um == [150.0, 140.0, 130.0, 120.0, 160.0, 170.0]
    assert hardware.position == pytest.approx(START_Z_UM)


def test_the_search_looks_near_below_then_above_then_far_below(make_controller):
    """A surface just above is found before one far below: 50 um down, then up to the upper limit, then the rest
    of the way down."""
    controller, hardware = make_controller(
        [BLANK], search_for_spot=True, search_range_down_um=200.0, search_range_up_um=50.0
    )

    assert not controller.move_to_target(0.0)

    near_below = [140.0, 130.0, 120.0, 110.0, 100.0]
    above = [160.0, 170.0, 180.0, 190.0, 200.0]
    far_below = [90.0, 80.0, 70.0, 60.0, 50.0, 40.0, 30.0, 20.0, 10.0, 0.0]  # the piezo's travel ends at 0
    assert hardware.frame_positions_um == [150.0] + near_below + above + far_below
    assert hardware.position == pytest.approx(START_Z_UM)


def test_the_search_steps_by_the_step_of_the_profile(make_controller):
    """With a step of 20 um the positions are 20 um apart: two of them within the 50 um near below, two up to the
    upper limit, then the rest of the way down."""
    controller, hardware = make_controller(
        [BLANK], search_for_spot=True, search_step_um=20.0, search_range_down_um=200.0, search_range_up_um=50.0
    )

    assert not controller.move_to_target(0.0)

    near_below = [130.0, 110.0]
    above = [170.0, 190.0]
    far_below = [90.0, 70.0, 50.0, 30.0, 10.0]  # the piezo's travel ends at 0
    assert hardware.frame_positions_um == [150.0] + near_below + above + far_below
    assert hardware.position == pytest.approx(START_Z_UM)


def test_a_smaller_step_gives_more_positions_within_the_same_limits(make_controller):
    controller, hardware = make_controller(
        [BLANK], search_for_spot=True, search_step_um=5.0, search_range_down_um=20.0, search_range_up_um=10.0
    )

    assert not controller.move_to_target(0.0)

    assert hardware.frame_positions_um == [150.0, 145.0, 140.0, 135.0, 130.0, 155.0, 160.0]


def test_a_step_that_is_not_a_whole_number_of_um_is_stepped_as_it_is(make_controller):
    controller, hardware = make_controller(
        [BLANK], search_for_spot=True, search_step_um=2.5, search_range_down_um=5.0, search_range_up_um=5.0
    )

    assert not controller.move_to_target(0.0)

    assert hardware.frame_positions_um == [150.0, 147.5, 145.0, 152.5, 155.0]


def test_a_stage_stopped_at_the_end_of_its_travel_is_not_sent_there_again(make_controller):
    """The stage stops at 970 in the sweep near below. The sweep far below is the same way: it is not run."""
    controller, hardware = make_controller(
        [BLANK],
        with_piezo=False,
        start_z_um=1000.0,
        stage_travel_um=(970.0, 5000.0),
        search_for_spot=True,
        search_range_down_um=200.0,
        search_range_up_um=50.0,
    )

    assert not controller.move_to_target(0.0)

    assert hardware.frame_positions_um.count(970.0) == 1
    assert hardware.frame_positions_um[-1] == 1050.0
    last_frame = max(index for index, event in enumerate(hardware.events) if event[0] == "frame")
    # after the last position above, the only move is the return to where the call started
    assert [event[1] for event in hardware.events[last_frame + 1 :] if event[0] == "move"] == [-50.0]
    assert hardware.position == pytest.approx(1000.0)


def test_the_search_stays_within_the_travel_of_the_piezo(make_controller):
    controller, hardware = make_controller(
        [BLANK], search_for_spot=True, search_range_down_um=200.0, search_range_up_um=500.0
    )

    assert not controller.move_to_target(0.0)

    assert min(hardware.frame_positions_um) == 0.0
    assert max(hardware.frame_positions_um) == PIEZO_RANGE_UM


def test_the_search_of_a_stage_covers_its_limits_and_does_not_wait_for_a_piezo(make_controller):
    controller, hardware = make_controller(
        [BLANK],
        with_piezo=False,
        start_z_um=1000.0,
        search_for_spot=True,
        search_range_down_um=200.0,
        search_range_up_um=50.0,
    )

    assert not controller.move_to_target(0.0)

    assert (min(hardware.frame_positions_um), max(hardware.frame_positions_um)) == (800.0, 1050.0)
    assert hardware.position == pytest.approx(1000.0)
    assert not [event for event in hardware.events if event[0] == "sleep"]


def test_the_search_ends_at_the_end_of_the_travel_of_a_piezo_a_hair_less_than_a_step_from_it(make_controller):
    controller, hardware = make_controller([BLANK], start_z_um=9.9999995, search_for_spot=True)

    assert not controller.move_to_target(0.0)

    assert min(hardware.frame_positions_um) == 0.0
    assert hardware.position == pytest.approx(9.9999995)


def test_the_search_of_a_stage_that_stops_at_the_end_of_its_travel_keeps_its_limits_and_returns(make_controller):
    """The stage takes a move past its travel and stops at the end of it. The search goes by where z is, not by the
    moves it asked for: it does not go on below, the upper limit is counted from where the move started, and z
    returns there."""
    controller, hardware = make_controller(
        [BLANK],
        with_piezo=False,
        start_z_um=1000.0,
        stage_travel_um=(900.0, 5000.0),
        search_for_spot=True,
        search_range_down_um=200.0,
        search_range_up_um=50.0,
    )

    assert not controller.move_to_target(0.0)

    assert (min(hardware.frame_positions_um), max(hardware.frame_positions_um)) == (900.0, 1050.0)
    assert hardware.frame_positions_um.count(900.0) == 1
    assert hardware.position == pytest.approx(1000.0)


def test_the_search_of_a_stage_whose_reading_varies_keeps_all_its_steps(make_controller):
    """The stage reads its position a hair differently each time. The positions and the limits of the search are
    counted from one reading: from two, the step that ends on a limit can fall just outside it."""
    controller, hardware = make_controller(
        [BLANK],
        with_piezo=False,
        start_z_um=1000.0,
        search_for_spot=True,
        search_range_down_um=200.0,
        search_range_up_um=50.0,
    )
    hardware.readback_noise_um = itertools.cycle([0.0, 0.001])

    assert not controller.move_to_target(0.0)

    assert min(hardware.frame_positions_um) == pytest.approx(800.0, abs=0.01)
    assert max(hardware.frame_positions_um) == pytest.approx(1050.0, abs=0.01)


def test_z_returns_to_where_the_move_started_when_a_move_of_the_stage_fails_part_way(make_controller):
    controller, hardware = make_controller([BLANK], with_piezo=False, start_z_um=1000.0, search_for_spot=True)
    hardware.fail_next_move_after_um = -4.0

    with pytest.raises(TimeoutError):
        controller.move_to_target(0.0)

    assert hardware.position == pytest.approx(1000.0)


def test_the_search_of_a_stage_whose_relative_moves_land_off_returns_to_where_the_move_started(make_controller):
    """The search and the return go to positions, so the error of a relative move does not add up."""
    controller, hardware = make_controller([BLANK], with_piezo=False, start_z_um=1000.0, search_for_spot=True)
    hardware.relative_move_error_um = 0.4

    assert not controller.move_to_target(0.0)

    assert hardware.frame_positions_um == [1000.0, 990.0, 980.0, 970.0, 1010.0, 1020.0]
    assert hardware.position == pytest.approx(1000.0, abs=1e-6)


def test_move_to_target_reaches_the_target_from_where_the_search_found_the_spot(make_controller):
    found_2_um_from_the_reference = spot_frame(REFERENCE_X_PX + 2 / PIXEL_TO_UM)
    # reference, then nothing where the move starts and at the first search position, the spot at the second
    frames = [AT_REFERENCE, BLANK, BLANK, found_2_um_from_the_reference, AT_REFERENCE]
    controller, hardware = make_controller(frames, search_for_spot=True)
    assert controller.set_reference()

    assert controller.move_to_target(0.0)
    assert hardware.moves_um == [-10.0, -10.0, -2.0]


def test_the_search_passes_over_a_spot_that_is_not_near_the_reference(make_controller):
    """A spot more than a step and 4 um from the reference is not the surface the reference was set on."""
    twenty_um_from_the_reference = spot_frame(REFERENCE_X_PX + 20 / PIXEL_TO_UM)
    frames = [AT_REFERENCE, BLANK, twenty_um_from_the_reference, BLANK]
    controller, hardware = make_controller(frames, search_for_spot=True)
    assert controller.set_reference()

    assert not controller.move_to_target(0.0)

    assert len(hardware.frame_positions_um) == 1 + 1 + 5  # the reference, the start of the move, every position
    assert hardware.position == pytest.approx(START_Z_UM)


def test_the_controller_keeps_what_the_search_did_for_the_record(make_controller):
    found_2_um_from_the_reference = spot_frame(REFERENCE_X_PX + 2 / PIXEL_TO_UM)
    frames = [AT_REFERENCE, BLANK, BLANK, found_2_um_from_the_reference, AT_REFERENCE]
    controller, hardware = make_controller(frames, search_for_spot=True)
    assert controller.set_reference()

    assert controller.move_to_target(0.0)
    assert (controller.last_search, controller.last_search_found_z_um) == ("found", 130.0)
    assert math.isnan(controller.last_displacement_um)  # the first measurement, where the move started: no spot
    assert controller.last_correlation > 0.9

    # the next call: in view, no search; its results replace the last call's
    assert controller.move_to_target(0.0)
    assert (controller.last_search, controller.last_displacement_um) == ("", 0.0)
    assert math.isnan(controller.last_search_found_z_um)


def test_the_controller_keeps_a_search_that_found_nothing_for_the_record(make_controller):
    controller, hardware = make_controller([BLANK], search_for_spot=True)

    assert not controller.move_to_target(0.0)
    assert controller.last_search == "not found"
    assert math.isnan(controller.last_search_found_z_um) and math.isnan(controller.last_displacement_um)
    assert controller.last_frame is not None  # the frame of the last position searched


def test_z_returns_to_where_the_move_started_when_the_alignment_check_fails_after_a_search(make_controller):
    found_2_um_from_the_reference = spot_frame(REFERENCE_X_PX + 2 / PIXEL_TO_UM)
    # a spot 15 px from the reference correlates with the reference crop, but poorly
    not_aligned = spot_frame(REFERENCE_X_PX + 15)
    frames = [AT_REFERENCE, BLANK, found_2_um_from_the_reference, not_aligned]
    controller, hardware = make_controller(frames, search_for_spot=True)
    assert controller.set_reference()

    assert not controller.move_to_target(0.0)

    # the first moves: to the first position, and on to the spot it found there
    assert hardware.moves_um[:2] == [-10.0, -2.0]
    assert controller.last_search == "rejected"
    assert hardware.position == pytest.approx(START_Z_UM)


def test_z_returns_to_where_the_move_started_when_the_displacement_found_by_the_search_is_out_of_range(
    make_controller,
):
    ten_um_from_the_reference = spot_frame(REFERENCE_X_PX + 10 / PIXEL_TO_UM)
    frames = [AT_REFERENCE, BLANK, ten_um_from_the_reference]
    controller, hardware = make_controller(frames, search_for_spot=True, laser_af_range=5.0)
    assert controller.set_reference()

    assert not controller.move_to_target(0.0)

    assert hardware.position == pytest.approx(START_Z_UM)


def test_z_returns_to_where_the_move_started_when_the_move_to_the_target_raises_after_a_search(make_controller):
    """Here the move from the position where the search found the spot stops part way, and raises."""
    two_um_from_the_reference = spot_frame(REFERENCE_X_PX + 2 / PIXEL_TO_UM)
    frames = [AT_REFERENCE, BLANK, two_um_from_the_reference]
    controller, hardware = make_controller(frames, search_for_spot=True)
    assert controller.set_reference()

    def frame_and_then_a_move_that_fails():
        frame = hardware.next_frame()
        if frame is two_um_from_the_reference:
            hardware.fail_next_move_after_um = -1.0
        return frame

    controller.get_new_frame = frame_and_then_a_move_that_fails

    with pytest.raises(TimeoutError):
        controller.move_to_target(0.0)

    assert hardware.position == pytest.approx(START_Z_UM)


# --- the z search goes on after a surface that fails the shape check ---


@pytest.fixture
def make_searching_controller(make_controller):
    """A controller with the reference set, the search on with its default limits (200 um down, 50 um up), and
    frames that depend on where z is."""

    def make(good_um=(), wrong_shape_um=(), **settings):
        settings = {"search_for_spot": True, "search_range_down_um": 200.0, "search_range_up_um": 50.0, **settings}
        controller, hardware = make_controller([AT_REFERENCE], **settings)
        assert controller.set_reference()
        hardware.events.clear()
        hardware.frame_at = surfaces(good_um, wrong_shape_um)
        return controller, hardware

    return make


def test_the_search_ends_on_a_surface_just_above_before_one_far_below(make_searching_controller):
    controller, hardware = make_searching_controller(good_um=[200.0, 0.0])

    assert controller.move_to_target(0.0)

    assert hardware.position == pytest.approx(200.0)
    assert (controller.last_search, controller.last_search_found_z_um) == ("found", 190.0)
    assert min(hardware.frame_positions_um) == 100.0  # the sweep far below was not run


def test_a_rejected_surface_does_not_end_the_search(make_searching_controller):
    controller, hardware = make_searching_controller(wrong_shape_um=[128.0], good_um=[190.0])

    assert controller.move_to_target(0.0)

    assert hardware.position == pytest.approx(190.0)
    assert controller.last_search == "found"
    # the rejected surface is seen from 140, 130 and 120, and gone to once
    assert sum(abs(position_um - 128.0) < 0.5 for position_um in hardware.frame_positions_um) == 1
    # what the call leaves is of the surface it ended on, seen from 180, not of the one it rejected
    assert controller.last_search_found_z_um == 180.0
    assert controller.last_correlation > 0.95
    assert controller.last_failure == ""
    assert not hardware.laser_is_on


def test_the_search_keeps_a_rejected_surface_for_the_record(make_searching_controller):
    controller, hardware = make_searching_controller(wrong_shape_um=[128.0])

    assert not controller.move_to_target(0.0)

    assert (controller.last_search, controller.last_search_found_z_um) == ("rejected", 140.0)
    assert controller.last_correlation < controller.laser_af_properties.correlation_threshold
    assert min(hardware.frame_positions_um) == 0.0  # it went on to its lower limit
    assert hardware.position == pytest.approx(START_Z_UM)


def test_the_af_laser_is_on_at_every_frame_of_a_search_after_a_rejected_surface(make_searching_controller):
    controller, hardware = make_searching_controller(wrong_shape_um=[128.0])

    assert not controller.move_to_target(0.0)

    assert hardware.dark_frames == 0
    assert not hardware.laser_is_on


@pytest.mark.parametrize("surface_um", [212.0, 205.0])
def test_the_search_does_not_go_to_a_surface_above_its_upper_limit(make_searching_controller, surface_um):
    """From the top position, 200, the surface is 12 or 5 um away: near enough to take, and above the limit."""
    controller, hardware = make_searching_controller(good_um=[surface_um])

    assert not controller.move_to_target(0.0)

    assert hardware.highest_um == 200.0
    assert controller.last_search == "not found"
    assert hardware.position == pytest.approx(START_Z_UM)


def test_the_search_does_not_go_to_a_surface_below_its_lower_limit(make_searching_controller):
    """From the lowest position, 120, the surface at 110 is 10 um away: near enough to take, and below the limit."""
    controller, hardware = make_searching_controller(good_um=[110.0], search_range_down_um=30.0)

    assert not controller.move_to_target(0.0)

    assert min(hardware.frame_positions_um) == 120.0
    assert controller.last_search == "not found"


def test_the_search_does_not_go_to_a_surface_a_hair_out_of_the_travel_of_the_piezo(make_searching_controller):
    """The surface reads 0.5 um below the end of the piezo's travel: within the 1 um of a limit, and still a
    position the piezo does not take."""
    controller, hardware = make_searching_controller(good_um=[-0.5], start_z_um=25.0)

    assert not controller.move_to_target(0.0)

    assert min(hardware.frame_positions_um) == 5.0
    assert controller.last_search == "not found"
    assert hardware.position == pytest.approx(25.0)


def test_the_search_holds_the_target_not_the_surface_against_its_limits(make_searching_controller):
    """The surface at 199.5 is within the upper limit, 200; the target 5 um above it is not."""
    controller, hardware = make_searching_controller(good_um=[199.5])

    assert not controller.move_to_target(5.0)

    assert hardware.highest_um == 200.0


def test_a_surface_8_um_from_a_rejected_one_is_another_surface(make_searching_controller):
    """From 140 the search goes to the surface at 136, which fails the check. The one at 128, seen from 130, is
    more than 5 um from it: gone to."""
    controller, hardware = make_searching_controller()

    def frame_at(z_um):
        if 132.0 < z_um < 145.0:
            return wide_spot_frame(REFERENCE_X_PX + (z_um - 136.0) / PIXEL_TO_UM)
        if 108.0 <= z_um <= 132.0:
            return spot_frame(REFERENCE_X_PX + (z_um - 128.0) / PIXEL_TO_UM)
        return BLANK

    hardware.frame_at = frame_at

    assert controller.move_to_target(0.0)

    assert hardware.position == pytest.approx(128.0)


def test_a_rejected_surface_that_reads_3_um_off_from_the_next_position_is_not_gone_to_again(
    make_searching_controller,
):
    """The surface that failed the check at 128 reads as at 125 from the positions below 135, as a spot far from
    the reference does: within 5 um, the same surface."""
    controller, hardware = make_searching_controller()

    def frame_at(z_um):
        surface_um = 128.0 if z_um >= 135.0 else 125.0
        return wide_spot_frame(REFERENCE_X_PX + (z_um - surface_um) / PIXEL_TO_UM) if 105.0 < z_um < 145.0 else BLANK

    hardware.frame_at = frame_at

    assert not controller.move_to_target(0.0)

    assert controller.last_search == "rejected"
    # the only frame off the 10 um positions is the one of the alignment check at the surface
    assert [z_um for z_um in hardware.frame_positions_um if z_um % 10] == [pytest.approx(128.0, abs=0.5)]


def test_the_search_does_not_end_on_a_surface_the_stage_stopped_short_of(make_searching_controller, monkeypatch):
    """The stage's travel ends 1.6 um below the surface at 1040. The spot there is 4 pixels from the reference and
    passes the alignment check, but z is not at the surface: the search does not end there, and records no surface
    as gone to."""
    monkeypatch.setattr(sys.modules[__name__], "PIXEL_TO_UM", 0.4)
    controller, hardware = make_searching_controller(
        good_um=[1040.0], with_piezo=False, start_z_um=1000.0, stage_travel_um=(0.0, 1038.4)
    )

    assert not controller.move_to_target(0.0)

    assert controller.last_search == "not found"
    assert math.isnan(controller.last_search_found_z_um)
    assert hardware.position == pytest.approx(1000.0)


def test_z_returns_with_the_long_wait_when_a_move_of_a_search_raises_far_from_the_start(make_controller):
    """The jump from the last position near below, 100, fails 2 um on: the return to 150 is a long move."""
    controller, hardware = make_controller(
        [BLANK], search_for_spot=True, search_range_down_um=200.0, search_range_up_um=50.0
    )

    def frame_at(z_um):
        if z_um == 100.0:
            hardware.fail_next_move_after_um = 2.0
        return BLANK

    hardware.frame_at = frame_at

    with pytest.raises(TimeoutError):
        controller.move_to_target(0.0)

    assert hardware.position == pytest.approx(START_Z_UM)
    assert hardware.events[-2:] == [("move", 48.0), LONG_SETTLE]


@pytest.mark.parametrize("step_um, wait", [(30.0, SETTLE), (31.0, LONG_SETTLE)])
def test_the_long_wait_is_for_a_move_of_a_search_of_more_than_30_um(make_controller, step_um, wait):
    controller, hardware = make_controller(
        [BLANK], search_for_spot=True, search_step_um=step_um, search_range_down_um=2 * step_um, search_range_up_um=0.0
    )

    controller.move_to_target(0.0)

    moves = [index for index, event in enumerate(hardware.events) if event[0] == "move"]
    assert [hardware.events[index][1] for index in moves] == [-step_um, -step_um, 2 * step_um]
    assert [hardware.events[index + 1] for index in moves] == [wait, wait, LONG_SETTLE]


def test_a_piezo_delay_of_the_machine_longer_than_the_long_wait_is_kept(make_controller, monkeypatch):
    monkeypatch.setattr(control._def, "MULTIPOINT_PIEZO_DELAY_MS", 300)
    controller, hardware = make_controller(
        [BLANK], search_for_spot=True, search_range_down_um=200.0, search_range_up_um=50.0
    )

    controller.move_to_target(0.0)

    assert {event for event in hardware.events if event[0] == "sleep"} == {("sleep", 0.3)}


def test_the_search_of_a_stage_goes_to_a_surface_by_its_position(make_searching_controller):
    """The search goes to the position it held against its limits, not by the distance to it: a relative move of
    this stage lands off."""
    controller, hardware = make_searching_controller(good_um=[1040.0], with_piezo=False, start_z_um=1000.0)
    hardware.relative_move_error_um = 0.4

    assert controller.move_to_target(0.0)

    assert hardware.position == pytest.approx(1040.0, abs=1e-6)


def test_the_search_takes_a_spot_within_its_own_step_and_the_margin(make_searching_controller):
    """With a step of 20 um, the spot seen 18 um off at 110 is the surface between two positions: gone to from there.
    A search that took only what a 10 um step takes would pass over it, and find it from 90."""
    controller, hardware = make_searching_controller(good_um=[92.0], search_step_um=20.0)

    assert controller.move_to_target(0.0)

    assert hardware.position == pytest.approx(92.0)
    assert controller.last_search_found_z_um == 110.0


@pytest.mark.parametrize("surface_um, found_from_um", [(126.5, 140.0), (125.5, 130.0)])
def test_the_margin_of_a_spot_the_search_takes_is_4_um(make_searching_controller, surface_um, found_from_um):
    """With the 10 um step: 13.5 um off at 140 is taken there, 14.5 um off is not, and is taken from 130."""
    controller, hardware = make_searching_controller(good_um=[surface_um])

    assert controller.move_to_target(0.0)

    assert controller.last_search_found_z_um == found_from_um


def test_a_smaller_step_takes_a_spot_within_less(make_searching_controller):
    """With a step of 5 um, the spot seen 13 um off at 135 is not taken, though the 10 um step would take it: the
    surface is gone to from 130, 8 um off."""
    controller, hardware = make_searching_controller(good_um=[122.0], search_step_um=5.0)

    assert controller.move_to_target(0.0)

    assert controller.last_search_found_z_um == 130.0


def test_the_search_goes_to_the_target_from_the_surface_it_found(make_searching_controller):
    """The frame of the alignment check is read at the target, 2 um above the surface at 190. (That check compares
    with the reference at its own place, as without a search, so it fails away from it: what the call returns is
    not looked at here.)"""
    controller, hardware = make_searching_controller(good_um=[190.0])

    controller.move_to_target(2.0)

    assert any(z_um == pytest.approx(192.0) for z_um in hardware.frame_positions_um)


def test_the_piezo_waits_longer_after_a_long_move_to_the_surface_the_search_found(
    make_searching_controller, monkeypatch
):
    """With a step of 40 um the spot seen at 110 is 35 um off, within this profile's laser AF range: the move to
    its surface is a long one."""
    monkeypatch.setattr(sys.modules[__name__], "VIEW_UM", 40.0)
    controller, hardware = make_searching_controller(good_um=[75.0], search_step_um=40.0, laser_af_range=100.0)

    assert controller.move_to_target(0.0)

    assert controller.last_search_found_z_um == 110.0
    to_the_surface = hardware.events.index(("move", pytest.approx(-35.0)))
    assert hardware.events[to_the_surface + 1] == LONG_SETTLE


def test_the_step_is_saved_with_the_profile(make_controller):
    controller, hardware = make_controller([AT_REFERENCE], with_profile=True, search_step_um=5.0)

    assert controller.set_reference()

    assert hardware.saved_profiles[-1].search_step_um == 5.0


def test_the_search_passes_over_a_spot_out_of_the_laser_af_range(make_searching_controller):
    """13 um off at 140 is more than this profile's laser AF range: not gone to, and not counted as rejected, so
    the next position, 3 um off, takes it."""
    controller, hardware = make_searching_controller(good_um=[127.0], laser_af_range=5.0)

    assert controller.move_to_target(0.0)

    assert hardware.position == pytest.approx(127.0)
    assert controller.last_search_found_z_um == 130.0


def test_laser_is_off_after_a_move_fails_during_the_search(make_controller):
    controller, hardware = make_controller([BLANK], search_for_spot=True)
    hardware.move_error = TimeoutError("piezo did not respond")

    with pytest.raises(TimeoutError):
        controller.move_to_target(0.0)

    assert not hardware.laser_is_on


# --- the search is on for a new profile of an immersion objective ---


@pytest.mark.parametrize("objective_na, searches", [(1.2, True), (1.0, False), (0.8, False)])
def test_a_new_profile_has_the_search_on_for_an_objective_with_an_na_above_1(make_controller, objective_na, searches):
    controller, hardware = make_controller([BLANK], with_profile=True, objective_na=objective_na, new_profile=True)
    assert controller.laser_af_properties.search_for_spot is searches

    controller.on_settings_changed()  # as when the objective changes to one with nothing saved
    assert controller.laser_af_properties.search_for_spot is searches

    controller.update_threshold_properties({})  # and it is saved as it is shown
    assert hardware.saved_profiles[-1].search_for_spot is searches


def test_the_default_of_the_machine_turns_the_search_on_for_every_objective(make_controller, monkeypatch):
    monkeypatch.setattr(control._def, "LASER_AF_SEARCH_FOR_SPOT", True)
    controller, _ = make_controller([BLANK], with_profile=True, objective_na=0.8, new_profile=True)

    assert controller.laser_af_properties.search_for_spot is True


def test_a_saved_profile_keeps_its_search_setting_on_an_objective_with_an_na_above_1(make_controller):
    controller, hardware = make_controller([BLANK], with_profile=True, objective_na=1.2, new_profile=True)
    hardware.profile_repo.get_laser_af_config.return_value = LaserAFConfig(search_for_spot=False)

    controller.on_settings_changed()

    assert controller.is_initialized  # the saved profile was taken
    assert controller.laser_af_properties.search_for_spot is False


def test_a_controller_without_an_objective_store_has_the_default_of_the_machine(make_controller):
    controller, _ = make_controller([BLANK], new_profile=True)

    assert controller.laser_af_properties.search_for_spot is control._def.LASER_AF_SEARCH_FOR_SPOT


# --- which kind of failure a call ended in ---


def test_a_call_that_passes_has_no_failure(make_controller):
    controller, _ = make_controller([AT_REFERENCE])
    assert controller.last_failure == ""
    assert controller.set_reference()

    assert controller.move_to_target(0.0)
    assert controller.last_failure == ""


@pytest.mark.parametrize("search_for_spot", [False, True])
def test_a_call_that_sees_no_spot_fails_with_no_spot(make_controller, search_for_spot):
    controller, _ = make_controller([BLANK], search_for_spot=search_for_spot)

    assert not controller.move_to_target(0.0)
    assert controller.last_failure == FAILURE_NO_SPOT


def test_a_search_that_ends_on_no_surface_fails_with_no_spot_though_it_saw_one(make_searching_controller):
    controller, _ = make_searching_controller(wrong_shape_um=[128.0])

    assert not controller.move_to_target(0.0)
    assert (controller.last_search, controller.last_failure) == ("rejected", FAILURE_NO_SPOT)


def test_a_spot_out_of_the_laser_af_range_fails_with_spot_not_accepted(make_controller):
    forty_um_from_the_reference = spot_frame(REFERENCE_X_PX + 40 / PIXEL_TO_UM)
    controller, _ = make_controller([AT_REFERENCE, forty_um_from_the_reference], laser_af_range=30.0)
    assert controller.set_reference()

    assert not controller.move_to_target(0.0)
    assert controller.last_failure == FAILURE_SPOT_NOT_ACCEPTED


def test_a_spot_that_fails_the_alignment_check_fails_with_spot_not_accepted(make_controller):
    five_um_from_the_reference = spot_frame(REFERENCE_X_PX + 5 / PIXEL_TO_UM)
    not_aligned = spot_frame(REFERENCE_X_PX + 15)
    controller, _ = make_controller([AT_REFERENCE, five_um_from_the_reference, not_aligned])
    assert controller.set_reference()

    assert not controller.move_to_target(0.0)
    assert controller.last_failure == FAILURE_SPOT_NOT_ACCEPTED


def test_a_call_that_raises_fails_with_no_spot_though_it_saw_one(make_controller):
    five_um_from_the_reference = spot_frame(REFERENCE_X_PX + 5 / PIXEL_TO_UM)
    controller, hardware = make_controller([AT_REFERENCE, five_um_from_the_reference])
    assert controller.set_reference()
    hardware.move_error = TimeoutError("piezo did not respond")

    with pytest.raises(TimeoutError):
        controller.move_to_target(0.0)
    assert controller.last_failure == FAILURE_NO_SPOT


def test_a_call_whose_return_to_the_start_raises_fails_with_no_spot(make_controller):
    """The spot was not accepted, and then z could not be returned: where z is, is not known."""
    five_um_from_the_reference = spot_frame(REFERENCE_X_PX + 5 / PIXEL_TO_UM)
    not_aligned = spot_frame(REFERENCE_X_PX + 15)
    controller, hardware = make_controller([AT_REFERENCE, five_um_from_the_reference, not_aligned])
    assert controller.set_reference()

    def frame_and_then_moves_that_fail():
        frame = hardware.next_frame()
        if frame is not_aligned:
            hardware.move_error = TimeoutError("piezo did not respond")
        return frame

    controller.get_new_frame = frame_and_then_moves_that_fail

    with pytest.raises(TimeoutError):
        controller.move_to_target(0.0)
    assert controller.last_failure == FAILURE_NO_SPOT


def test_a_call_without_a_reference_fails_with_no_spot(make_controller):
    controller, _ = make_controller([AT_REFERENCE], has_reference=False)

    assert not controller.move_to_target(0.0)
    assert controller.last_failure == FAILURE_NO_SPOT


def test_a_call_that_passes_clears_the_failure_of_the_call_before(make_controller):
    controller, _ = make_controller([AT_REFERENCE, BLANK, AT_REFERENCE])
    assert controller.set_reference()
    assert not controller.move_to_target(0.0)
    assert controller.last_failure == FAILURE_NO_SPOT

    assert controller.move_to_target(0.0)
    assert controller.last_failure == ""


# --- the piezo settles before a frame is read ---


def test_piezo_settles_after_every_move_of_a_search_and_after_it_returns(make_controller):
    controller, hardware = make_controller([BLANK], search_for_spot=True)

    controller.move_to_target(0.0)

    moves = [index for index, event in enumerate(hardware.events) if event[0] == "move"]
    assert moves
    waits = [hardware.events[index + 1] for index in moves]
    assert all(event == "sleep" and seconds >= SETTLE[1] for event, seconds in waits)


def test_the_piezo_waits_longer_after_the_long_moves_of_a_search(make_controller):
    """The jumps between the sweeps, and the return from where the search ended: the piezo needs longer than
    after a step."""
    controller, hardware = make_controller(
        [BLANK], search_for_spot=True, search_range_down_um=200.0, search_range_up_um=50.0
    )

    controller.move_to_target(0.0)

    moves = [index for index, event in enumerate(hardware.events) if event[0] == "move"]
    waits = [(hardware.events[index][1], hardware.events[index + 1]) for index in moves]
    # near below to above, above to far below, the lower limit back to where the call started
    assert [wait for wait in waits if abs(wait[0]) > 30] == [
        (60.0, LONG_SETTLE),
        (-110.0, LONG_SETTLE),
        (150.0, LONG_SETTLE),
    ]
    assert all(wait == SETTLE for moved_um, wait in waits if abs(moved_um) <= 30)


@pytest.mark.parametrize("search_for_spot", [False, True])
def test_a_call_that_does_not_search_switches_the_af_laser_and_moves_as_before(make_controller, search_for_spot):
    """The AF laser is on for the frame of the measurement and for the frame of the alignment check, and off for
    the move between them."""
    five_um_from_the_reference = spot_frame(REFERENCE_X_PX + 5 / PIXEL_TO_UM)
    frames = [AT_REFERENCE, five_um_from_the_reference, AT_REFERENCE]
    controller, hardware = make_controller(frames, search_for_spot=search_for_spot)
    assert controller.set_reference()
    hardware.log.clear()

    assert controller.move_to_target(0.0)

    assert hardware.log == [
        ("laser", True),
        ("frame", START_Z_UM),
        ("laser", False),
        ("move", -5.0),
        SETTLE,
        ("laser", True),
        ("frame", START_Z_UM - 5.0),
        ("laser", False),
    ]


@pytest.mark.parametrize("search_for_spot", [False, True])
def test_a_call_that_did_not_search_waits_as_before(make_controller, search_for_spot):
    """A spot in view 40 um from the reference, and an alignment check that fails: two moves of 40 um, neither of
    a search."""
    forty_um_from_the_reference = spot_frame(REFERENCE_X_PX + 40 / PIXEL_TO_UM)
    not_aligned = spot_frame(REFERENCE_X_PX + 15)
    frames = [AT_REFERENCE, forty_um_from_the_reference, not_aligned]
    controller, hardware = make_controller(frames, search_for_spot=search_for_spot, laser_af_range=100.0)
    assert controller.set_reference()

    assert not controller.move_to_target(0.0)

    assert hardware.moves_um == [-40.0, 40.0]
    assert [event for event in hardware.events if event[0] == "sleep"] == [SETTLE, SETTLE]


def test_piezo_settles_between_the_move_to_the_target_and_the_frame_of_the_alignment_check(make_controller):
    five_um_from_the_reference = spot_frame(REFERENCE_X_PX + 5 / PIXEL_TO_UM)
    controller, hardware = make_controller([AT_REFERENCE, five_um_from_the_reference, AT_REFERENCE])
    assert controller.set_reference()

    assert controller.move_to_target(0.0)

    assert hardware.events[-3:] == [("move", -5.0), SETTLE, ("frame", START_Z_UM - 5.0)]


def test_piezo_settles_after_the_open_loop_region_offset(make_controller):
    """The acquisition's region offset is the last move before a FOV's first exposure."""
    controller, hardware = make_controller([AT_REFERENCE])

    controller.apply_relative_offset_um(3.0)

    assert hardware.events == [("move", 3.0), SETTLE]


def test_a_region_offset_of_zero_moves_nothing_and_waits_for_nothing(make_controller):
    controller, hardware = make_controller([AT_REFERENCE])

    controller.apply_relative_offset_um(0.0)

    assert hardware.events == []


def test_the_region_offset_of_a_stage_does_not_wait_for_a_piezo(make_controller):
    controller, hardware = make_controller([AT_REFERENCE], with_piezo=False)

    controller.apply_relative_offset_um(3.0)

    assert hardware.events == [("move", 3.0)]


def test_calibration_of_a_stage_does_not_wait_for_a_piezo(make_controller):
    two_px_per_um = [spot_frame(REFERENCE_X_PX - 6), spot_frame(REFERENCE_X_PX + 6)]
    controller, hardware = make_controller(two_px_per_um, with_piezo=False, pixel_to_um_calibration_distance=6.0)

    assert controller._calibrate_pixel_to_um()

    assert hardware.moves_um == [-3.0, 6.0, -3.0]
    assert SETTLE not in hardware.events


@pytest.mark.parametrize(
    "frames",
    [[BLANK], [spot_frame(REFERENCE_X_PX - 6), BLANK]],
    ids=["no spot at the first position", "no spot at the second position"],
)
def test_z_returns_to_where_the_calibration_started_when_it_loses_the_spot(make_controller, frames):
    controller, hardware = make_controller(frames, pixel_to_um_calibration_distance=6.0)

    assert not controller._calibrate_pixel_to_um()

    assert hardware.position == pytest.approx(START_Z_UM)
    assert not hardware.laser_is_on


def test_a_calibration_that_the_end_of_the_travel_cuts_short_fails_and_returns_z(make_controller):
    """The stage stops at the end of its travel, 15 um from the first position and not 20: the spots are not
    the calibration distance apart."""
    frames = [spot_frame(REFERENCE_X_PX - 6), spot_frame(REFERENCE_X_PX + 6)]
    controller, hardware = make_controller(
        frames,
        with_piezo=False,
        start_z_um=4995.0,
        stage_travel_um=(0.0, 5000.0),
        pixel_to_um_calibration_distance=20.0,
    )

    assert not controller._calibrate_pixel_to_um()

    assert hardware.position == pytest.approx(4995.0)
    assert controller.laser_af_properties.pixel_to_um == PIXEL_TO_UM


def test_z_stays_when_a_calibration_at_the_end_of_the_travel_finds_no_spot(make_controller):
    """The first calibration move is past the end of the travel, so z does not move, and is not moved back."""
    controller, hardware = make_controller(
        [BLANK], with_piezo=False, start_z_um=1000.0, stage_travel_um=(1000.0, 5000.0)
    )

    assert not controller._calibrate_pixel_to_um()

    assert hardware.position == pytest.approx(1000.0)


def test_z_returns_to_where_the_calibration_started_when_its_second_move_raises(make_controller):
    """295 um of a 300 um piezo: the first position is in its travel, the second is past it."""
    controller, hardware = make_controller(
        [spot_frame(REFERENCE_X_PX - 6)], start_z_um=295.0, pixel_to_um_calibration_distance=20.0
    )

    with pytest.raises(ValueError, match="outside valid range"):
        controller._calibrate_pixel_to_um()

    assert hardware.position == pytest.approx(295.0)
    assert not hardware.laser_is_on


# --- frames that cannot be read ---


def test_displacement_comes_from_the_frames_that_were_read_when_the_last_read_fails(make_controller):
    ten_px_from_the_reference = spot_frame(REFERENCE_X_PX + 10)
    frames = [ten_px_from_the_reference, ten_px_from_the_reference, None]
    controller, _ = make_controller(frames, laser_af_averaging_n=3)

    assert controller.measure_displacement() == pytest.approx(10 * PIXEL_TO_UM, abs=0.05)


def test_displacement_is_nan_when_no_frame_can_be_read(make_controller):
    controller, hardware = make_controller([None])

    assert math.isnan(controller.measure_displacement())
    assert not hardware.laser_is_on


# --- a detection is accepted within the success window of the reference, in pixels ---


@pytest.mark.parametrize("window_px, accepted", [(300.0, False), (500.0, True)])
def test_a_spot_is_accepted_within_the_success_window_of_the_reference(make_controller, window_px, accepted):
    four_hundred_px_from_the_reference = spot_frame(REFERENCE_X_PX + 400)
    controller, _ = make_controller(
        [four_hundred_px_from_the_reference], displacement_success_window_pixels=window_px, laser_af_range=1000.0
    )

    displacement_um = controller.measure_displacement()

    if accepted:
        assert displacement_um == pytest.approx(400 * PIXEL_TO_UM, abs=0.05)
    else:
        assert math.isnan(displacement_um)


def test_the_laser_af_range_does_not_decide_whether_a_spot_is_accepted(make_controller):
    """It is the limit of an autofocus move. A reading of the displacement reports a spot beyond it."""
    forty_um_from_the_reference = spot_frame(REFERENCE_X_PX + 40 / PIXEL_TO_UM)
    controller, hardware = make_controller([forty_um_from_the_reference], laser_af_range=30.0)

    assert controller.measure_displacement() == pytest.approx(40.0, abs=0.05)
    assert not controller.move_to_target(0.0)
    assert hardware.moves_um == []


# --- a profile that says it has a reference, without the image of it ---


def test_a_profile_with_a_reference_but_no_reference_image_has_no_reference(make_controller):
    controller, hardware = make_controller([AT_REFERENCE])
    profile = LaserAFConfig(x_reference=REFERENCE_X_PX, has_reference=True)
    assert profile.reference_image is None

    controller.initialize_manual(profile)

    assert not controller.laser_af_properties.has_reference
    assert not controller.move_to_target(0.0)
    assert hardware.events == []


# --- what is saved to the profile ---


def test_settings_applied_without_reinitialization_keep_the_reference_of_the_profile(make_controller):
    """The profile has the reference x on the full sensor and the reference image. The controller has the x on its
    crop region, and the image apart."""
    controller, hardware = make_controller([AT_REFERENCE], with_profile=True, x_offset=800.0)
    assert controller.set_reference()
    saved_with_the_reference = hardware.saved_profiles[-1]

    controller.update_threshold_properties({"search_for_spot": True})

    saved = hardware.saved_profiles[-1]
    assert saved.search_for_spot
    assert saved.has_reference
    assert saved.x_reference == pytest.approx(800.0 + REFERENCE_X_PX, abs=0.5)
    assert saved.reference_image is not None
    assert saved.reference_image == saved_with_the_reference.reference_image
    # and the controller goes on measuring from its own x
    assert controller.laser_af_properties.x_reference == pytest.approx(REFERENCE_X_PX, abs=0.5)


# --- the settings panel ---


@pytest.fixture
def settings_widget(make_controller, qtbot):
    controller, _ = make_controller(
        [BLANK], search_for_spot=True, search_step_um=5.0, search_range_down_um=120.0, search_range_up_um=40.0
    )
    widget = LaserAutofocusSettingWidget(MagicMock(), MagicMock(), controller)
    qtbot.addWidget(widget)
    return widget, controller


def test_search_settings_show_the_saved_values(settings_widget):
    widget, controller = settings_widget
    assert widget.search_for_spot_checkbox.isChecked()
    assert widget.spinboxes["search_step_um"].value() == 5.0
    assert widget.spinboxes["search_range_down_um"].value() == 120.0
    assert widget.spinboxes["search_range_up_um"].value() == 40.0

    controller.laser_af_properties = controller.laser_af_properties.model_copy(
        update={
            "search_for_spot": False,
            "search_step_um": 20.0,
            "search_range_down_um": 80.0,
            "search_range_up_um": 10.0,
        }
    )
    widget.update_values()

    assert not widget.search_for_spot_checkbox.isChecked()
    assert widget.spinboxes["search_step_um"].value() == 20.0
    assert widget.spinboxes["search_range_down_um"].value() == 80.0
    assert widget.spinboxes["search_range_up_um"].value() == 10.0


def test_the_panel_shows_a_search_step_of_a_tenth_of_a_um_as_it_is(settings_widget):
    """Apply saves what the box shows: a step of 2.5 um shown as 3 would be saved as 3."""
    widget, controller = settings_widget
    controller.laser_af_properties = controller.laser_af_properties.model_copy(update={"search_step_um": 2.5})

    widget.update_values()

    assert widget.spinboxes["search_step_um"].value() == 2.5


def test_apply_saves_the_search_step_of_the_panel_to_the_profile(make_controller, qtbot):
    controller, hardware = make_controller([BLANK], with_profile=True, search_step_um=5.0)
    widget = LaserAutofocusSettingWidget(MagicMock(), MagicMock(), controller)
    qtbot.addWidget(widget)

    widget.spinboxes["search_step_um"].setValue(7.5)
    widget.update_threshold_settings()

    assert hardware.saved_profiles[-1].search_step_um == 7.5


def test_the_search_step_of_the_panel_is_1_to_50_um(settings_widget):
    """A step of 0 would never end, and the search looks 50 um below first: one position there at the least."""
    widget, _ = settings_widget
    step = widget.spinboxes["search_step_um"]

    assert (step.minimum(), step.maximum()) == (1.0, 50.0)


def _change_the_search_settings_and_the_success_window(widget):
    widget.search_for_spot_checkbox.setChecked(False)
    widget.spinboxes["search_step_um"].setValue(4.5)
    widget.spinboxes["search_range_down_um"].setValue(90.0)
    widget.spinboxes["search_range_up_um"].setValue(15.0)
    widget.spinboxes["displacement_success_window_pixels"].setValue(250.0)


def _search_settings_and_success_window(controller):
    properties = controller.laser_af_properties
    return (
        properties.search_for_spot,
        properties.search_step_um,
        properties.search_range_down_um,
        properties.search_range_up_um,
        properties.displacement_success_window_pixels,
    )


def test_search_settings_and_success_window_are_applied_without_reinitialization(settings_widget):
    widget, controller = settings_widget

    _change_the_search_settings_and_the_success_window(widget)
    widget.update_threshold_settings()

    assert _search_settings_and_success_window(controller) == (False, 4.5, 90.0, 15.0, 250.0)
    assert controller.is_initialized


def test_search_settings_and_success_window_are_applied_on_initialize(settings_widget, monkeypatch):
    widget, controller = settings_widget
    monkeypatch.setattr(controller, "initialize_auto", lambda centre=None: True)

    _change_the_search_settings_and_the_success_window(widget)
    widget.apply_and_initialize()

    assert _search_settings_and_success_window(controller) == (False, 4.5, 90.0, 15.0, 250.0)
