"""LaserAutofocusController, driving hardware fakes that record what they are told to do."""

import itertools
import math
import time
import types
from unittest.mock import MagicMock

import numpy as np
import pytest

import control._def
from control._def import SpotDetectionMode
from control.core.laser_auto_focus_controller import LaserAutofocusController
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


def spot_frame(x_px):
    """A spot on the centre row of an otherwise black frame."""
    return spot_frame_of_shape(BLANK.shape, x_px, BLANK.shape[0] / 2)


AT_REFERENCE = spot_frame(REFERENCE_X_PX)


class Hardware:
    """The microcontroller, focus camera and stage of one controller, and the record of what they did.

    z is moved by a PiezoStage on this microcontroller, or by this stage in a controller made without a piezo.
    """

    def __init__(self, frames, start_z_um=START_Z_UM, stage_travel_um=None):
        self.events = []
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
        self.callbacks_enabled = True
        # this many laser-off commands do not reach the controller: the laser stays on and no answer comes
        self.laser_off_commands_to_lose = 0
        self.laser_off_commands = 0
        self._answer_is_missing = False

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

    def turn_on_AF_laser(self):
        self.laser_is_on = True

    def turn_off_AF_laser(self):
        self.laser_off_commands += 1
        if self.laser_off_commands_to_lose:
            self.laser_off_commands_to_lose -= 1
            self._answer_is_missing = True
            return
        self.laser_is_on = False

    def wait_till_operation_is_completed(self):
        if self._answer_is_missing:
            self._answer_is_missing = False
            raise TimeoutError("no answer from the controller")

    def set_piezo_um(self, position_um):
        self._move_z_to(position_um)

    def _move_z_to(self, position_um):
        if self.move_error is not None:
            raise self.move_error
        if self.fail_next_move_after_um is not None:
            self.position += self.fail_next_move_after_um
            self.fail_next_move_after_um = None
            raise TimeoutError("the stage did not finish its move")
        self.events.append(("move", round(position_um - self.position, 6)))
        self.position = round(position_um, 6)

    def enable_callbacks(self, enabled):
        self.callbacks_enabled = enabled

    def get_callbacks_enabled(self):
        return self.callbacks_enabled

    def set_region_of_interest(self, x, y, width, height):
        pass

    def next_frame(self):
        self.events.append(("frame", self.position))
        return next(self._frames)

    # the stage of a controller without a piezo
    def get_pos(self):
        return types.SimpleNamespace(z_mm=self.position / 1000)

    def move_z(self, mm):
        self.move_z_to((self.position + self.relative_move_error_um) / 1000 + mm)

    def move_z_to(self, mm):
        position_um = mm * 1000
        if self.stage_travel_um is not None:
            position_um = min(max(position_um, self.stage_travel_um[0]), self.stage_travel_um[1])
        self._move_z_to(position_um)


@pytest.fixture
def make_controller(monkeypatch):
    def make(frames, with_piezo=True, with_profile=False, start_z_um=START_Z_UM, stage_travel_um=None, **settings):
        hardware = Hardware(frames, start_z_um, stage_travel_um)
        monkeypatch.setattr(time, "sleep", lambda seconds: hardware.events.append(("sleep", seconds)))
        # a profile that has nothing saved for the objective yet, or no profile at all
        hardware.profile_repo = MagicMock(current_profile="default" if with_profile else None)
        hardware.profile_repo.get_laser_af_config.return_value = None
        live_controller = types.SimpleNamespace(microscope=types.SimpleNamespace(config_repo=hardware.profile_repo))
        piezo = None
        if with_piezo:
            # the real piezo, so that a move out of its travel raises here as it does on an instrument
            piezo = PiezoStage(hardware, {"OBJECTIVE_PIEZO_RANGE_UM": PIEZO_RANGE_UM})
            piezo.adopt_position(start_z_um)
        controller = LaserAutofocusController(
            microcontroller=hardware,
            camera=hardware,
            liveController=live_controller,
            stage=hardware,
            piezo=piezo,
            objectiveStore=types.SimpleNamespace(current_objective="20x") if with_profile else None,
        )
        controller.is_initialized = True
        controller.get_new_frame = hardware.next_frame
        controller.laser_af_properties = LaserAFConfig(
            **{
                "x_reference": REFERENCE_X_PX,
                "pixel_to_um": PIXEL_TO_UM,
                "has_reference": True,
                "spot_detection_mode": SpotDetectionMode.SINGLE,
                "laser_af_averaging_n": 1,
                "laser_af_range": 30.0,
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


def test_the_search_goes_down_to_its_lower_limit_then_up_to_its_upper_limit(make_controller):
    controller, hardware = make_controller(
        [BLANK], search_for_spot=True, search_range_down_um=30.0, search_range_up_um=20.0
    )

    assert not controller.move_to_target(0.0)

    # the frame where the move starts, then 10 um steps: 30 um down, 20 um up
    assert hardware.frame_positions_um == [150.0, 140.0, 130.0, 120.0, 160.0, 170.0]
    assert hardware.position == pytest.approx(START_Z_UM)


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
    assert SETTLE not in hardware.events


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

    assert hardware.moves_um == [-10.0, -2.0, 12.0]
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
    """Here the search has taken the piezo to the end of its travel, and the move to the target is past it."""
    two_um_from_the_reference = spot_frame(REFERENCE_X_PX + 2 / PIXEL_TO_UM)
    frames = [AT_REFERENCE, BLANK, two_um_from_the_reference]
    controller, hardware = make_controller(frames, start_z_um=10.0, search_for_spot=True)
    assert controller.set_reference()

    with pytest.raises(ValueError, match="outside valid range"):
        controller.move_to_target(0.0)

    assert hardware.position == pytest.approx(10.0)


def test_laser_is_off_after_a_move_fails_during_the_search(make_controller):
    controller, hardware = make_controller([BLANK], search_for_spot=True)
    hardware.move_error = TimeoutError("piezo did not respond")

    with pytest.raises(TimeoutError):
        controller.move_to_target(0.0)

    assert not hardware.laser_is_on


# --- faults of the hardware that a call must not leave behind ---


def test_a_laser_off_command_that_gets_no_answer_is_sent_once_more(make_controller):
    controller, hardware = make_controller([AT_REFERENCE])
    hardware.laser_off_commands_to_lose = 1

    assert controller.measure_displacement() == pytest.approx(0.0, abs=0.05)

    assert not hardware.laser_is_on
    assert hardware.laser_off_commands == 2


def test_a_reading_is_kept_when_the_laser_off_command_gets_no_answer_twice(make_controller):
    """It is sent twice, not for ever: the log says that the laser may still be on."""
    controller, hardware = make_controller([AT_REFERENCE])
    hardware.laser_off_commands_to_lose = 2

    assert controller.measure_displacement() == pytest.approx(0.0, abs=0.05)

    assert hardware.laser_off_commands == 2
    assert hardware.laser_is_on


def test_a_piezo_is_sent_back_when_the_move_that_raised_had_gone_out(make_controller):
    """The command reached the piezo and the call raised: the piezo is 5 um down and is still remembered at the
    start. The return does not go by what is remembered."""
    five_um_from_the_reference = spot_frame(REFERENCE_X_PX + 5 / PIXEL_TO_UM)
    controller, hardware = make_controller([five_um_from_the_reference])
    hardware.fail_next_move_after_um = -5.0

    with pytest.raises(TimeoutError):
        controller.move_to_target(0.0)

    assert hardware.position == pytest.approx(START_Z_UM)
    assert hardware.events[-2:] == [("move", 5.0), SETTLE]


@pytest.mark.parametrize("last_frame", [BLANK, spot_frame(REFERENCE_X_PX + 400)], ids=["no spot", "spot far off"])
def test_the_alignment_check_is_of_a_frame_in_which_the_spot_was_found(make_controller, last_frame):
    """Of the three frames of the check, the spot is found in two. The last one read has none at the reference."""
    controller, hardware = make_controller([AT_REFERENCE] * 8 + [last_frame], laser_af_averaging_n=3)
    assert controller.set_reference()  # frames 1 to 3; the reading of the move is 4 to 6, its check 7 to 9

    assert controller.move_to_target(0.0)

    assert controller.last_correlation > 0.95
    # what the record keeps as the last frame is still the last one read
    assert controller.last_frame is last_frame


def test_the_reference_image_is_of_a_frame_in_which_the_spot_was_found(make_controller):
    controller, hardware = make_controller([AT_REFERENCE, AT_REFERENCE, BLANK] + [AT_REFERENCE], laser_af_averaging_n=3)

    assert controller.set_reference()

    assert np.isfinite(controller.reference_crop).all()
    assert controller.move_to_target(0.0)


# --- the piezo settles before a frame is read ---


def test_piezo_settles_after_every_move_of_a_search_and_after_it_returns(make_controller):
    controller, hardware = make_controller([BLANK], search_for_spot=True)

    controller.move_to_target(0.0)

    moves = [index for index, event in enumerate(hardware.events) if event[0] == "move"]
    assert moves
    assert all(hardware.events[index + 1] == SETTLE for index in moves)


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
    controller, _ = make_controller([BLANK], search_for_spot=True, search_range_down_um=120.0, search_range_up_um=40.0)
    widget = LaserAutofocusSettingWidget(MagicMock(), MagicMock(), controller)
    qtbot.addWidget(widget)
    return widget, controller


def test_search_settings_show_the_saved_values(settings_widget):
    widget, controller = settings_widget
    assert widget.search_for_spot_checkbox.isChecked()
    assert widget.spinboxes["search_range_down_um"].value() == 120.0
    assert widget.spinboxes["search_range_up_um"].value() == 40.0

    controller.laser_af_properties = controller.laser_af_properties.model_copy(
        update={"search_for_spot": False, "search_range_down_um": 80.0, "search_range_up_um": 10.0}
    )
    widget.update_values()

    assert not widget.search_for_spot_checkbox.isChecked()
    assert widget.spinboxes["search_range_down_um"].value() == 80.0
    assert widget.spinboxes["search_range_up_um"].value() == 10.0


def _change_the_search_settings_and_the_success_window(widget):
    widget.search_for_spot_checkbox.setChecked(False)
    widget.spinboxes["search_range_down_um"].setValue(90.0)
    widget.spinboxes["search_range_up_um"].setValue(15.0)
    widget.spinboxes["displacement_success_window_pixels"].setValue(250.0)


def _search_settings_and_success_window(controller):
    properties = controller.laser_af_properties
    return (
        properties.search_for_spot,
        properties.search_range_down_um,
        properties.search_range_up_um,
        properties.displacement_success_window_pixels,
    )


def test_search_settings_and_success_window_are_applied_without_reinitialization(settings_widget):
    widget, controller = settings_widget

    _change_the_search_settings_and_the_success_window(widget)
    widget.update_threshold_settings()

    assert _search_settings_and_success_window(controller) == (False, 90.0, 15.0, 250.0)
    assert controller.is_initialized


def test_search_settings_and_success_window_are_applied_on_initialize(settings_widget, monkeypatch):
    widget, controller = settings_widget
    monkeypatch.setattr(controller, "initialize_auto", lambda centre=None: True)

    _change_the_search_settings_and_the_success_window(widget)
    widget.apply_and_initialize()

    assert _search_settings_and_success_window(controller) == (False, 90.0, 15.0, 250.0)
