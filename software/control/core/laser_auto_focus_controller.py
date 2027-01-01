import contextlib
import time
from typing import Iterator, List, Optional, Tuple

import cv2
from datetime import datetime
import math
import numpy as np
from qtpy.QtCore import QObject, Signal

from control import utils
import control._def
from control.core.config import ConfigRepository
from control.core.live_controller import LiveController
from control.core.objective_store import ObjectiveStore
from control.microcontroller import Microcontroller
from control.piezo import PiezoStage
from control.models import LaserAFConfig
from squid.abc import AbstractCamera, AbstractStage
import squid.logging


# The two kinds of failure of move_to_target(), for its caller to tell apart (last_failure). With no spot, focus is
# lost by more than the spot's view; a spot that is not accepted is near focus.
FAILURE_NO_SPOT = "no spot"
FAILURE_SPOT_NOT_ACCEPTED = "spot not accepted"

# The z search of an autofocus move takes a spot within a step (a laser AF setting) and this margin of the reference.
_SEARCH_ACCEPT_MARGIN_UM = 4
# The search looks this far below where it starts, then above, then further below.
_SEARCH_NEAR_UM = 50
# A spot of a surface this close to one that failed the alignment check is that surface again: not gone to.
_SEARCH_SAME_SURFACE_UM = 5
# After a move of a search longer than this, the piezo is given this long before the next frame, when that is longer
# than its delay after a step: the jumps between the three parts of the search, and the return from where it ended.
_SEARCH_LONG_MOVE_UM = 30
_SEARCH_LONG_MOVE_SETTLE_S = 0.2
# An objective that has no settings saved starts with the z search on when its NA is above this: an immersion
# objective (the objectives have no immersion medium to read). Its spot is lost within tens of um of focus.
_SEARCH_ON_ABOVE_NA = 1.0
# z has reached a position when it reads this close to it. A stage that stops at the end of its travel does not.
_Z_REACHED_TOLERANCE_UM = 1.0
# Rows that the crop region has beyond the y window, above and below. Spot detection refuses a spot closer than
# the y window to the top or the bottom of its frame, and the spot is not exactly on the centre row of the crop
# region, which starts on an even row.
_CROP_ROWS_BEYOND_Y_WINDOW = 16


class _AFLaserOnTimeout(TimeoutError):
    """The laser-on command's acknowledgement timed out; laser-off has already been attempted."""


class LaserAutofocusController(QObject):
    image_to_display = Signal(np.ndarray)
    signal_displacement_um = Signal(float)
    signal_cross_correlation = Signal(float)
    signal_piezo_position_update = Signal()  # Signal to emit piezo position updates
    signal_reference_changed = Signal(bool)  # emitted with new has_reference state
    signal_full_sensor_view_changed = Signal(bool)  # the focus camera streams its whole sensor (True) / the crop region

    def __init__(
        self,
        microcontroller: Microcontroller,
        camera: AbstractCamera,
        liveController: LiveController,
        stage: AbstractStage,
        piezo: Optional[PiezoStage] = None,
        objectiveStore: Optional[ObjectiveStore] = None,
    ):
        QObject.__init__(self)
        self._log = squid.logging.get_logger(__class__.__name__)
        self.microcontroller = microcontroller
        self.camera: AbstractCamera = camera
        self.liveController: LiveController = liveController
        self.stage = stage
        self.piezo = piezo
        self.objectiveStore = objectiveStore
        self.characterization_mode = control._def.LASER_AF_CHARACTERIZATION_MODE

        self.is_initialized = False
        self._full_sensor_view = False

        self.laser_af_properties = self._new_profile_settings()
        self.reference_crop = None

        self.spot_spacing_pixels = None  # spacing between the spots from the two interfaces (unit: pixel)

        # The last focus-camera frame read, kept for the failed-AF diagnostic image. move_to_target clears it first,
        # so after a call it is a frame of that call or None.
        self.image = None
        # For records. The first measurement of the last measure_displacement() / move_to_target(), where z was
        # when it began (nan: no spot there, even when a z search then found one), and the last alignment check
        # (nan: none).
        self.last_displacement_um = float("nan")
        self.last_correlation = float("nan")
        # The z search of the last move_to_target(): "" (none ran), "found", "not found" or "rejected" (every
        # surface it went to failed the alignment check), and the z (um, as _z_um) where it saw the spot of the last
        # surface it went to (nan: it went to none, or none ran).
        self.last_search = ""
        self.last_search_found_z_um = float("nan")
        # The kind of failure of the last move_to_target(), "" when it passed (or none ran). FAILURE_NO_SPOT: no spot
        # where the move started, and no search that ended on one; also a call without a reference, and one that
        # raised. FAILURE_SPOT_NOT_ACCEPTED: a spot where the move started, out of the laser AF range or failing
        # the alignment check.
        self.last_failure = ""
        # The last focus-camera frame read since the last move_to_target() began (None: that call read none), for
        # records. Only move_to_target clears it; self.image is also cleared there.
        self.last_frame = None

        # Load configurations if available
        self.load_cached_configuration()

    @property
    def _config_repo(self) -> ConfigRepository:
        """Access ConfigRepository via LiveController's microscope."""
        return self.liveController.microscope.config_repo

    @property
    def _current_profile(self) -> Optional[str]:
        """Get current profile from ConfigRepository."""
        return self._config_repo.current_profile

    @contextlib.contextmanager
    def _af_laser_on(self) -> Iterator[None]:
        """Turn the AF laser on for the body of the with-block, and turn it off on every way out.

        Laser-off is attempted even when the laser-on acknowledgement times out, because the microcontroller may
        still have executed the command; that case raises _AFLaserOnTimeout (a TimeoutError) and the body does not
        run. After an error, a failure to turn the laser off is logged and the original error is raised.
        """
        try:
            self.microcontroller.turn_on_AF_laser()
            try:
                self.microcontroller.wait_till_operation_is_completed()
            except TimeoutError as e:
                raise _AFLaserOnTimeout(str(e)) from e
            yield
        except BaseException:
            try:
                self._turn_off_af_laser()
            except Exception:
                self._log.exception("Failed to turn off AF laser after an error, laser may still be on!")
            raise
        else:
            self._turn_off_af_laser()

    def _turn_off_af_laser(self) -> None:
        try:
            self.microcontroller.turn_off_AF_laser()
            self.microcontroller.wait_till_operation_is_completed()
        except TimeoutError:
            # Continue: the reading (if any) is good, but the laser is in an unknown state.
            self._log.exception("Turning off AF laser timed out, laser may still be on!")

    def initialize_manual(self, config: LaserAFConfig) -> None:
        """Take saved settings: their crop region goes on the camera, with their calibration and their reference.

        Nothing is written to the profile here. It is written when settings are saved (Initialize, Set Reference,
        Apply without Re-initialization), not when it is read.
        """
        self._place_crop_region(config)
        self.is_initialized = True

        # Re-emit has_reference so listeners stay in sync after config reloads
        # (load_cached_configuration / on_settings_changed). Duplicate emits are fine —
        # the signal is idempotent.
        self.signal_reference_changed.emit(self.laser_af_properties.has_reference)

    def _place_crop_region(self, config: LaserAFConfig) -> None:
        """Take the settings of config, and put its crop region on the camera."""
        # x_reference needs adjustment only if set
        x_ref_adjusted = config.x_reference - config.x_offset if config.x_reference is not None else None
        adjusted_config = config.model_copy(
            update={
                "x_reference": x_ref_adjusted,  # self.x_reference is relative to the cropped region
                "x_offset": int((config.x_offset // 8) * 8),
                "y_offset": int((config.y_offset // 2) * 2),
                "width": int((config.width // 8) * 8),
                "height": int((config.height // 2) * 2),
            }
        )

        self.laser_af_properties = adjusted_config

        if self.laser_af_properties.has_reference:
            self.reference_crop = self.laser_af_properties.reference_image_cropped
            if self.reference_crop is None:
                # Without the image the alignment check of every autofocus move would fail.
                self._log.warning(
                    "The laser AF profile has a reference but no reference image. Set the reference again."
                )
                self.laser_af_properties = self.laser_af_properties.model_copy(update={"has_reference": False})

        self._use_crop_region()

    def _new_profile_settings(self) -> LaserAFConfig:
        """The settings of an objective that has none saved: the defaults of the machine configuration, with the z
        search on for an immersion objective. Saved settings are taken as they are (load_cached_configuration)."""
        settings = LaserAFConfig()
        if self.objectiveStore is None:
            return settings
        if self.objectiveStore.get_current_objective_info()["NA"] > _SEARCH_ON_ABOVE_NA:
            settings = settings.model_copy(update={"search_for_spot": True})
        return settings

    def load_cached_configuration(self):
        """Take the saved settings of the current objective, if the profile has any."""
        if not self._current_profile:
            return

        current_objective = self.objectiveStore.current_objective if self.objectiveStore else None
        if not current_objective:
            return

        config = self._config_repo.get_laser_af_config(current_objective)
        if config is None:
            return

        # Update camera settings
        self.camera.set_exposure_time(config.focus_camera_exposure_time_ms)
        try:
            self.camera.set_analog_gain(config.focus_camera_analog_gain)
        except NotImplementedError:
            # Some camera drivers don't support analog gain; continue with existing gain
            self._log.debug(
                f"Focus camera does not support setting analog gain; "
                f"continuing with existing gain (requested: {config.focus_camera_analog_gain})"
            )

        # Initialize with loaded config
        self.initialize_manual(config)

    def initialize_auto(self, centre: Optional[Tuple[float, float]] = None) -> bool:
        """Automatically initialize laser autofocus by finding the spot and calibrating.

        This method:
        1. Finds the laser spot on the sensor, in the area of initialize_region
        2. Sets up ROI around the spot
        3. Calibrates pixel-to-um conversion using two z positions

        Args:
            centre: The point of the sensor, (x, y), to look for the spot around. Without one, see initialize_region.

        Returns:
            bool: True if initialization successful, False if any step fails
        """
        # Initialized only once the calibration has succeeded: a failure on the way leaves the controller, and the
        # saved profile, without a crop region that nothing can be measured on.
        self.is_initialized = False
        self._use_full_sensor()

        # The reference x is on the crop region that this Initialize replaces: a spot found on the whole sensor is not
        # to be held against it.
        self.laser_af_properties = self.laser_af_properties.model_copy(update={"has_reference": False})
        # The reference is gone from here on, also when no spot is found below: its image, and its listeners' view
        self.laser_af_properties.set_reference_image(None)
        self.reference_crop = None
        self.signal_reference_changed.emit(False)

        # update camera settings
        self.camera.set_exposure_time(self.laser_af_properties.focus_camera_exposure_time_ms)
        try:
            self.camera.set_analog_gain(self.laser_af_properties.focus_camera_analog_gain)
        except NotImplementedError:
            pass

        # Find initial spot position
        with self._af_laser_on():
            result = self._get_laser_spot_centroid(remove_background=True, search_region=self.initialize_region(centre))
        if result is None:
            self._log.error("Failed to find laser spot during initialization")
            return False
        x, y = result

        self._log.info(f"Laser spot location on the full sensor is ({int(x)}, {int(y)})")

        self._place_crop_region(self.laser_af_properties.model_copy(update=self._crop_region_around(x, y)))

        # Calibrate pixel-to-um conversion; it saves the profile when it succeeds
        calibrated = False
        try:
            calibrated = self._calibrate_pixel_to_um()
        finally:
            if not calibrated:
                # Like an Initialize that finds no spot, one whose calibration fails, or raises, leaves the camera on
                # the whole sensor.
                self._use_full_sensor()
        if not calibrated:
            self._log.error("Failed to calibrate pixel-to-um conversion")
            return False

        self.is_initialized = True
        return True

    def initialize_region(
        self, centre: Optional[Tuple[float, float]] = None, size: Optional[Tuple[int, int]] = None
    ) -> Tuple[int, int, int, int]:
        """The area of the sensor that Initialize looks for the spot in, as (x, y, width, height).

        - Without a centre: the initialize crop of the settings (initialize_crop_width x initialize_crop_height),
          around the centre of the sensor.
        - Around `centre`, a point selected on the frame: an area of the size of the crop region, so the point
          chooses one reflection among those on the sensor.

        It lies on the sensor.

        Args:
            centre: The point of the sensor, (x, y), to look around.
            size: (width, height) of a crop region that is not in the settings yet, as in the boxes of the panel.
        """
        sensor_width, sensor_height = self.camera.get_resolution()
        settings = self.laser_af_properties
        if centre is None:
            centre = (sensor_width / 2, sensor_height / 2)
            width, height = settings.initialize_crop_width, settings.initialize_crop_height
        else:
            width, height = size if size is not None else (settings.width, settings.height)
        width, height = min(int(width), sensor_width), min(int(height), sensor_height)
        x = int(min(max(centre[0] - width / 2, 0), sensor_width - width))
        y = int(min(max(centre[1] - height / 2, 0), sensor_height - height))
        return x, y, width, height

    def _crop_region_around(self, x: float, y: float) -> dict:
        """The crop region for a spot at (x, y) of the sensor: of the size in the settings and centred on the spot,
        as far as the camera and spot detection can use it.

        - It lies on the sensor. A camera refuses a region that does not, and stays on the one it had.
        - It is tall enough for the y window (see _CROP_ROWS_BEYOND_Y_WINDOW).
        - It is no taller than fits around the row of the spot, down to that least height. The reference image and
          the alignment check read the rows around the centre row of the crop region, so a tall one that is moved
          onto the sensor would leave the spot out of them.
        """
        sensor_width, sensor_height = self.camera.get_resolution()
        settings = self.laser_af_properties
        width = min(settings.width, sensor_width)
        least_height = 2 * (settings.y_window + _CROP_ROWS_BEYOND_Y_WINDOW)
        height_around_the_spot = 2 * int(min(y, sensor_height - y))
        height = min(max(min(settings.height, height_around_the_spot), least_height), sensor_height)
        if (width, height) != (settings.width, settings.height):
            self._log.warning(
                f"A laser AF crop of {settings.width} x {settings.height} px cannot be used around a spot at "
                f"({x:.0f}, {y:.0f}) on a sensor of {sensor_width} x {sensor_height} px with a y window of "
                f"{settings.y_window} px: placing one of {width} x {height} px."
            )
        return {
            "width": width,
            "height": height,
            "x_offset": min(max(x - width / 2, 0), sensor_width - width),
            "y_offset": min(max(y - height / 2, 0), sensor_height - height),
        }

    def set_full_sensor_view(self, enabled: bool) -> None:
        """Stream the whole focus-camera sensor (to see where the reflections fall), or the crop region again.

        Measurements always run on the crop region, because x_reference is relative to it: measuring the displacement,
        setting the reference and initialization switch back on their own. Every change, including those, is
        announced on signal_full_sensor_view_changed so the GUI stays in step.
        """
        if enabled == self._full_sensor_view:
            return
        if enabled:
            self._use_full_sensor()
        elif self.is_initialized:
            self._use_crop_region()
        else:
            # There is no crop region to return to: the camera stays on the whole sensor, and whoever asked is told.
            self.signal_full_sensor_view_changed.emit(True)

    def _use_full_sensor(self) -> None:
        """The camera streams its whole sensor. Announced also when it did already: by then the crop region that the
        view's listeners outline may be gone, as when Initialize starts or the objective changes."""
        width, height = self.camera.get_resolution()
        self.camera.set_region_of_interest(0, 0, width, height)
        self._full_sensor_view = True
        self.signal_full_sensor_view_changed.emit(True)

    def _use_crop_region(self) -> None:
        self.camera.set_region_of_interest(
            self.laser_af_properties.x_offset,
            self.laser_af_properties.y_offset,
            self.laser_af_properties.width,
            self.laser_af_properties.height,
        )
        if self._full_sensor_view:
            self._full_sensor_view = False
            self.signal_full_sensor_view_changed.emit(False)

    def _calibrate_pixel_to_um(self) -> bool:
        """Calibrate pixel-to-um conversion.

        Returns:
            bool: True if calibration successful, False otherwise
        """
        # Calibrate pixel-to-um conversion: the spot at half the distance below where z is, then at half above
        distance_um = self.laser_af_properties.pixel_to_um_calibration_distance
        start_z_um = self._z_um()
        first = second = None
        separation_um = 0.0
        try:
            with self._af_laser_on():
                self._move_z_and_settle(-distance_um / 2)
                first_z_um = self._z_um()
                first = self._get_laser_spot_centroid()

                if first is not None:
                    self._move_z_and_settle(distance_um)
                    separation_um = self._z_um() - first_z_um
                    second = self._get_laser_spot_centroid()
        except _AFLaserOnTimeout:
            self._log.exception("Failed to turn on AF laser before pixel to um calibration, cannot continue!")
            return False
        except Exception:
            self._return_z_after_an_error(start_z_um)
            raise

        # move back to initial position, also when the calibration fails
        self._move_z_to(start_z_um)

        if first is None or second is None:
            self._log.error(f"Failed to find laser spot during calibration (position {1 if first is None else 2})")
            return False
        if abs(separation_um - distance_um) > _Z_REACHED_TOLERANCE_UM:
            self._log.error(
                f"z moved {separation_um:.1f} um between the two calibration positions, not {distance_um:.1f} um "
                "(the end of its travel?), cannot calibrate"
            )
            return False
        x0, x1 = first[0], second[0]

        # Calculate conversion factor
        if x1 - x0 == 0:
            pixel_to_um = 0.4  # Simulation value
            self._log.warning("Using simulation value for pixel_to_um conversion")
        else:
            pixel_to_um = self.laser_af_properties.pixel_to_um_calibration_distance / (x1 - x0)
        self._log.info(f"Pixel to um conversion factor is {pixel_to_um:.3f} um/pixel")
        calibration_timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        # Update config with new calibration values
        self.laser_af_properties = self.laser_af_properties.model_copy(
            update={"pixel_to_um": pixel_to_um, "calibration_timestamp": calibration_timestamp}
        )

        self._save_profile()

        return True

    def set_laser_af_properties(self, updates: dict) -> None:
        """Update laser autofocus properties. Used for updating settings from GUI."""
        self.laser_af_properties = self.laser_af_properties.model_copy(update=updates)
        self.is_initialized = False

    def update_threshold_properties(self, updates: dict) -> None:
        """Update threshold properties. Save settings without re-initializing."""
        self.laser_af_properties = self.laser_af_properties.model_copy(update=updates)
        self._save_profile()
        self._log.info("Updated threshold properties")

    def _save_profile(self) -> None:
        """Save the settings to the profile of the current objective, if a profile is open.

        The profile has the reference x on the full sensor, and the reference image. Here the reference x is on the
        crop region, and the image is reference_crop.
        """
        if not (self._current_profile and self.objectiveStore):
            return
        properties = self.laser_af_properties
        saved = properties.model_copy(
            update={
                "x_reference": None if properties.x_reference is None else properties.x_reference + properties.x_offset
            }
        )
        if saved.has_reference:
            saved.set_reference_image(self.reference_crop)
        self._config_repo.save_laser_af_config(self._current_profile, self.objectiveStore.current_objective, saved)

    def measure_displacement(self) -> float:
        """Measure the displacement of the laser spot from the reference position. z does not move.

        Returns:
            float: Displacement in micrometers, or float('nan') if measurement fails
        """
        return self._measure_displacement()

    def _measure_displacement(self, search_target_um: Optional[float] = None) -> float:
        """Measure the displacement. With search_target_um, when no spot is in view, look for it in z and go to that
        displacement from the reference (see _search_and_move_to_target).

        A search moves z and leaves it where it ends: only move_to_target searches, and it returns z when the move
        fails. last_displacement_um keeps the measurement where z was before any search (nan: no spot there).
        """
        self.set_full_sensor_view(False)

        displacement_um = self.last_displacement_um = float("nan")
        if self._full_sensor_view:
            # There is no crop region to go back to, and the reference x is on a crop region: a spot on the whole
            # sensor is not to be compared with it.
            self._log.error("Laser autofocus is not initialized, cannot measure the displacement")
            self.signal_displacement_um.emit(displacement_um)
            return displacement_um
        try:
            with self._af_laser_on():
                # get laser spot location
                result = self._get_laser_spot_centroid()
                if result is not None:
                    displacement_um = self.last_displacement_um = self._displacement_um(result)
                else:
                    self._log.error("Failed to detect laser spot during displacement measurement")
                    if search_target_um is not None:
                        displacement_um = self._search_and_move_to_target(search_target_um)
        except _AFLaserOnTimeout:
            self._log.exception("Turning on AF laser timed out, failed to measure displacement.")

        self.signal_displacement_um.emit(displacement_um)
        return displacement_um

    def _displacement_um(self, centroid: Tuple[float, float]) -> float:
        if self.laser_af_properties.x_reference is None:
            self._log.warning("Cannot calculate displacement - reference position not set")
            return float("nan")
        x, _ = centroid
        return (x - self.laser_af_properties.x_reference) * self.laser_af_properties.pixel_to_um

    def _search_limits_um(self, start_um: float) -> Tuple[float, float]:
        """The lowest and the highest z of a search that starts at start_um. A piezo cannot leave its travel, so its
        limits end there."""
        lowest_um = start_um - self.laser_af_properties.search_range_down_um
        highest_um = start_um + self.laser_af_properties.search_range_up_um
        if self.piezo is not None:
            lowest_um = max(lowest_um, 0.0)
            highest_um = min(highest_um, self.piezo.range_um)
        return lowest_um, highest_um

    def _search_sweeps_um(self, start_um: float, lowest_um: float, highest_um: float) -> List[Tuple[int, List[float]]]:
        """Where a search that starts at start_um looks, as (direction, positions) in the order they are visited:
        near below the start, then above up to the upper limit, then the rest of the way down to the lower limit.
        The positions are a step apart, nearest first. A surface just above is so found before one far below."""

        step_um = self.laser_af_properties.search_step_um

        def positions(direction: int, limit_um: float) -> List[float]:
            # a step that ends within rounding of the limit ends on the limit, and none ends past it
            steps = int((abs(limit_um - start_um) + 1e-6) // step_um)
            stepped = (start_um + direction * step_um * i for i in range(1, steps + 1))
            return [
                max(position_um, limit_um) if direction < 0 else min(position_um, limit_um) for position_um in stepped
            ]

        below_um = positions(-1, lowest_um)
        near_steps = int(_SEARCH_NEAR_UM // step_um)  # exact: the step has one decimal (LaserAFConfig)
        return [(-1, below_um[:near_steps]), (1, positions(1, highest_um)), (-1, below_um[near_steps:])]

    def _search_and_move_to_target(self, target_um: float) -> float:
        """Look for the spot at the positions of _search_sweeps_um, counted from where z is, and go to the target displacement from the first
        one whose spot passes the alignment check. The AF laser must already be on, and it stays on.

        A spot within a step and a margin of the reference, and within the laser AF range, is gone to: the move of
        the autofocus is finished from there, and the alignment check run. A surface that fails the check is not
        the one the reference was set on: the search goes on, and does not go to that surface again from a later
        position. A spot whose move would end outside the limits of the search is not gone to, so z never ends
        above the upper limit.

        last_search says how the search ended: "found" (z is at the target), "rejected" (every surface it went to
        failed the check) or "not found" (it went to none).

        Returns:
            float: the displacement in um of the spot that passed the check, measured where the search found it, or
                float('nan'). z stays where the search ended.
        """
        # One reading of where z is, for the positions and for the limits: a stage does not read the same twice, and
        # the step that ends on a limit must not fall outside it.
        start_um = self._z_um()
        lowest_um, highest_um = self._search_limits_um(start_um)
        sweeps_um = self._search_sweeps_um(start_um, lowest_um, highest_um)
        nearest_um = min(
            self.laser_af_properties.search_step_um + _SEARCH_ACCEPT_MARGIN_UM, self.laser_af_properties.laser_af_range
        )
        rejected_um: List[float] = []  # where the reference plane of each surface that failed the check is, in z
        not_reached_um: List[float] = []  # and of each surface z stopped short of: the end of the stage's travel
        self._log.info(f"Starting the z search for the laser spot, at {[positions for _, positions in sweeps_um]} um")
        self.last_search = "not found"  # also when a move of the search raises

        stopped = set()  # the directions in which z stopped short of a position: the end of the stage's travel
        for direction, positions_um in sweeps_um:
            if direction in stopped:
                continue
            for position_um in positions_um:
                self._move_z_to(position_um, searching=True)
                if abs(self._z_um() - position_um) > _Z_REACHED_TOLERANCE_UM:
                    self._log.warning(
                        f"Z search: z stopped at {self._z_um():.1f} um on the way to {position_um:.1f} um, "
                        "not searching further that way"
                    )
                    stopped.add(direction)
                    break

                result = self._get_laser_spot_centroid()
                if result is None:
                    self._log.info(f"Z search: no spot at {position_um:.1f} um")
                    continue

                displacement_um = self._displacement_um(result)
                if not abs(displacement_um) <= nearest_um:
                    self._log.info(
                        f"Z search: the spot at {position_um:.1f} um is {displacement_um:.1f} um from the reference, "
                        "not taken"
                    )
                    continue
                surface_um = self._z_um() - displacement_um
                if not self._search_may_end_at(surface_um + target_um, lowest_um, highest_um):
                    self._log.info(
                        f"Z search: the spot at {position_um:.1f} um is of a surface at {surface_um:.1f} um, outside "
                        "the limits of the search, not taken"
                    )
                    continue
                if any(
                    abs(surface_um - seen_um) <= _SEARCH_SAME_SURFACE_UM for seen_um in rejected_um + not_reached_um
                ):
                    self._log.info(
                        f"Z search: the spot at {position_um:.1f} um is of the surface at {surface_um:.1f} um, "
                        "which failed the alignment check or was not reached, not taken"
                    )
                    continue

                self._log.info(f"Z search: spot found at {position_um:.1f} um, displacement {displacement_um:.1f} um")
                seen_from_um = self._z_um()
                # to the position that was held against the limits, not by the distance to it
                self._move_z_to(surface_um + target_um, searching=True)
                if abs(self._z_um() - (surface_um + target_um)) > _Z_REACHED_TOLERANCE_UM:
                    # as after a step of the search: the spot here can pass the check with z short of the surface
                    self._log.warning(
                        f"Z search: z stopped at {self._z_um():.1f} um on the way to the surface at "
                        f"{surface_um:.1f} um, not taken"
                    )
                    not_reached_um.append(surface_um)
                    continue
                # what the record keeps is of a surface the search reached, also when a later move raises
                self.last_search_found_z_um = seen_from_um
                aligned, correlation = self._alignment_of(*self._read_alignment_frame())
                self.last_correlation = correlation
                self.signal_cross_correlation.emit(correlation)
                if aligned:
                    self.last_search = "found"
                    return displacement_um
                self._log.warning(
                    f"Z search: the surface at {surface_um:.1f} um failed the alignment check, searching further"
                )
                self.last_search = "rejected"
                rejected_um.append(surface_um)

        if rejected_um:
            self._log.warning(f"Z search: every surface found failed the alignment check (at {rejected_um} um)")
        else:
            self._log.warning("Spot not found during z search")
        return float("nan")

    def _search_may_end_at(self, z_um: float, lowest_um: float, highest_um: float) -> bool:
        """Whether a search may end its move at z_um: within its limits, to the tolerance with which z reaches a
        position, and within the travel of the piezo, which takes no move out of it."""
        if self.piezo is not None and not 0.0 <= z_um <= self.piezo.range_um:
            return False
        return lowest_um - _Z_REACHED_TOLERANCE_UM <= z_um <= highest_um + _Z_REACHED_TOLERANCE_UM

    def move_to_target(self, target_um: float) -> bool:
        """Move the stage to reach a target displacement from reference position.

        A move that fails, or raises, returns z to where it started: the search and the move to the target may
        both have moved it. It goes by where z is, not by the moves that were asked for, so a stage that stopped at
        the end of its travel, or part way through a move that failed, returns too.

        Args:
            target_um: Target displacement in micrometers

        Returns:
            bool: True if move was successful, False if measurement failed or displacement was out of range
        """
        # A call that fails before it reads a frame must not leave an earlier call's frame as its diagnostic image,
        # nor an earlier call's results in its record.
        self.image = self.last_frame = None
        self.last_displacement_um = self.last_correlation = self.last_search_found_z_um = float("nan")
        self.last_search = ""
        # What a call that raises leaves, also when its return of z raises: the kind is set once z is back.
        self.last_failure = FAILURE_NO_SPOT
        if not self.laser_af_properties.has_reference:
            self._log.warning("Cannot move to target - reference not set")
            return False

        start_z_um = self._z_um()
        try:
            failure = self._measure_and_move_to_target(target_um)
        except Exception:
            self._return_z_after_an_error(start_z_um)
            raise
        if failure:
            # The acquisition goes on from here when autofocus fails.
            self._move_z_to(start_z_um, searching=bool(self.last_search))
        self.last_failure = failure
        return not failure

    def _measure_and_move_to_target(self, target_um: float) -> str:
        """Returns "" when z is at the target and the alignment check passed there, else the kind of failure."""
        search_target_um = target_um if self.laser_af_properties.search_for_spot else None
        current_displacement_um = self._measure_displacement(search_target_um)
        self._log.info(f"Current laser AF displacement: {current_displacement_um:.1f} μm")

        if self.last_search:
            # A search ran: it has gone to the target and checked the alignment there, or it found no spot that
            # passes the check.
            return "" if self.last_search == "found" else FAILURE_NO_SPOT

        if math.isnan(current_displacement_um):
            self._log.error("Cannot move to target: failed to measure current displacement")
            return FAILURE_NO_SPOT

        if abs(current_displacement_um) > self.laser_af_properties.laser_af_range:
            self._log.warning(
                f"Measured displacement ({current_displacement_um:.1f} μm) is unreasonably large, using previous z position"
            )
            return FAILURE_SPOT_NOT_ACCEPTED

        self._move_z_and_settle(target_um - current_displacement_um)

        # Verify using cross-correlation that spot is in same location as reference
        cc_result, correlation = self._verify_spot_alignment()
        self.last_correlation = correlation
        self.signal_cross_correlation.emit(correlation)
        if not cc_result:
            self._log.warning("Cross correlation check failed - spots not well aligned")
            return FAILURE_SPOT_NOT_ACCEPTED
        self._log.info("Cross correlation check passed - spots are well aligned")
        return ""

    def _move_z(self, um_to_move: float) -> None:
        if self.piezo is not None:
            # TODO: check if um_to_move is in the range of the piezo
            self.piezo.move_relative(um_to_move)
            self.signal_piezo_position_update.emit()
        else:
            self.stage.move_z(um_to_move / 1000)

    def _z_um(self) -> float:
        """Where z is, in um: the position of the piezo if there is one, else of the stage."""
        if self.piezo is not None:
            return self.piezo.position
        return self.stage.get_pos().z_mm * 1000

    def _move_z_to(self, z_um: float, searching: bool = False) -> None:
        """Move z to a position, and wait for the piezo to settle. No move when z reads that position.

        This is a move to a position, not by the distance to it: a relative move of some stages counts from their
        last target, not from where they are.

        With searching, the move is one of a z search, or the return of a call that searched: a long one gives the
        piezo longer to settle. Every other move waits as it did before there was a search.
        """
        distance_um = abs(z_um - self._z_um())
        if distance_um == 0:
            return
        if self.piezo is not None:
            self.piezo.move_to(z_um)
            self.signal_piezo_position_update.emit()
            settle_s = control._def.MULTIPOINT_PIEZO_DELAY_MS / 1000
            if searching and distance_um > _SEARCH_LONG_MOVE_UM:
                settle_s = max(settle_s, _SEARCH_LONG_MOVE_SETTLE_S)
            time.sleep(settle_s)
        else:
            self.stage.move_z_to(z_um / 1000)

    def _return_z_after_an_error(self, z_um: float) -> None:
        """Move z back to a position while an error is being raised: a failure of this move is logged, so that it
        does not replace that error."""
        try:
            self._move_z_to(z_um, searching=bool(self.last_search))
        except Exception:
            self._log.exception("Failed to return z to where it was")

    def _move_z_and_settle(self, um_to_move: float) -> None:
        """Move z, then wait for the piezo to settle before the next frame. No move for 0."""
        if um_to_move == 0:
            return
        self._move_z(um_to_move)
        if self.piezo is not None:
            time.sleep(control._def.MULTIPOINT_PIEZO_DELAY_MS / 1000)

    def apply_relative_offset_um(self, offset_um: float) -> None:
        """Open-loop relative Z move of ``offset_um`` (displacement µm, 1:1 with Z), with NO
        spot re-verification.

        Intended to run right after ``move_to_target(0.0)`` has anchored — and verified — the
        spot at the reference plane, to then place the sample at a target displacement from
        that reference. Spot-alignment verification (``_verify_spot_alignment``) always crops
        at ``x_reference`` and would fail for a deliberately-displaced spot, so it must NOT be
        used to reach a nonzero target; this method deliberately skips it. No-op for offset 0.

        The piezo settles after the move, like after every other move of this controller: the next frame is
        the acquisition's first exposure of the FOV.
        """
        self._move_z_and_settle(offset_um)

    def set_reference(self) -> bool:
        """Set the current spot position as the reference position.

        Captures and stores both the spot position and a cropped reference image
        around the spot for later alignment verification.

        Returns:
            bool: True if reference was set successfully, False if spot detection failed
        """
        if not self.is_initialized:
            self._log.error("Laser autofocus is not initialized, cannot set reference")
            return False

        self.set_full_sensor_view(False)

        try:
            with self._af_laser_on():
                # get laser spot location and image
                result = self._get_laser_spot_centroid()
                reference_image = self.image
        except _AFLaserOnTimeout:
            self._log.exception("Failed to turn on AF laser for reference setting!")
            return False

        if result is None or reference_image is None:
            self._log.error("Failed to detect laser spot while setting reference")
            return False

        x, y = result

        # Store cropped and normalized reference image
        center_y = int(reference_image.shape[0] / 2)
        x_start = max(0, int(x) - self.laser_af_properties.spot_crop_size // 2)
        x_end = min(reference_image.shape[1], int(x) + self.laser_af_properties.spot_crop_size // 2)
        y_start = max(0, center_y - self.laser_af_properties.spot_crop_size // 2)
        y_end = min(reference_image.shape[0], center_y + self.laser_af_properties.spot_crop_size // 2)

        reference_crop = reference_image[y_start:y_end, x_start:x_end].astype(np.float32)
        self.reference_crop = (reference_crop - np.mean(reference_crop)) / np.max(reference_crop)

        self.signal_displacement_um.emit(0)
        self._log.info(f"Set reference position to ({x:.1f}, {y:.1f})")

        self.laser_af_properties = self.laser_af_properties.model_copy(
            update={"x_reference": x, "has_reference": True}
        )  # We don't keep reference_crop here to avoid serializing it

        self._save_profile()

        self._log.info("Reference spot position set")

        self.signal_reference_changed.emit(True)
        return True

    def on_settings_changed(self) -> None:
        """The objective or the profile changed: take the saved settings of the new one.

        One that has no settings yet starts from the defaults of the machine configuration, with no crop region and
        no reference: the settings of the one that was left are not its own.
        """
        self.is_initialized = False
        self.laser_af_properties = self._new_profile_settings()
        self.reference_crop = None
        self.load_cached_configuration()
        if not self.is_initialized:
            self.signal_reference_changed.emit(False)
            self._use_full_sensor()

    def _verify_spot_alignment(self) -> Tuple[bool, np.array]:
        """Verify laser spot alignment using cross-correlation with reference image.

        Captures current laser spot image and compares it with the reference image
        using normalized cross-correlation. Images are cropped around the expected
        spot location and normalized by maximum intensity before comparison.

        Returns:
            bool: True if spots are well aligned (correlation > CORRELATION_THRESHOLD), False otherwise
        """
        try:
            with self._af_laser_on():
                spot, current_image = self._read_alignment_frame()
        except _AFLaserOnTimeout:
            self._log.exception("Failed to turn on AF laser for verifying spot alignment.")
            return False, float("nan")
        return self._alignment_of(spot, current_image)

    def _read_alignment_frame(self) -> Tuple[Optional[Tuple[float, float]], Optional[np.ndarray]]:
        """A new frame for the alignment check: the spot found in it (None: no spot), and the frame. The AF laser
        must already be on."""
        spot = self._get_laser_spot_centroid()
        return spot, self.image

    def _alignment_of(
        self, spot: Optional[Tuple[float, float]], current_image: Optional[np.ndarray]
    ) -> Tuple[bool, float]:
        """Whether the frame of _read_alignment_frame has the spot where the reference image has it, and the
        correlation of the two (nan: none could be worked out)."""
        failure_return_value = False, float("nan")

        if spot is None:
            # A blank or spotless frame cannot confirm the alignment, whatever its crop correlates to.
            self._log.error("No laser spot detected in the alignment verification frame")
            return failure_return_value

        if self.reference_crop is None:
            self._log.warning("No reference crop stored")
            return failure_return_value

        if current_image is None:
            self._log.error("Failed to get images for cross-correlation check")
            return failure_return_value

        if self.laser_af_properties.x_reference is None:
            self._log.error("Cannot verify spot alignment - reference position not set")
            return failure_return_value

        # Crop and normalize current image
        center_x = int(self.laser_af_properties.x_reference)
        center_y = int(current_image.shape[0] / 2)

        x_start = max(0, center_x - self.laser_af_properties.spot_crop_size // 2)
        x_end = min(current_image.shape[1], center_x + self.laser_af_properties.spot_crop_size // 2)
        y_start = max(0, center_y - self.laser_af_properties.spot_crop_size // 2)
        y_end = min(current_image.shape[0], center_y + self.laser_af_properties.spot_crop_size // 2)

        current_crop = current_image[y_start:y_end, x_start:x_end].astype(np.float32)
        # A uniform crop has no defined correlation: the normalisation (0/0 for an all-zero crop) and np.corrcoef
        # (zero variance) give NaN, which is rejected below.
        with np.errstate(divide="ignore", invalid="ignore"):
            current_norm = (current_crop - np.mean(current_crop)) / np.max(current_crop)

            # Calculate normalized cross correlation
            correlation = np.corrcoef(current_norm.ravel(), self.reference_crop.ravel())[0, 1]

        self._log.info(f"Cross correlation with reference: {correlation:.3f}")

        if not np.isfinite(correlation):
            # NaN compares False with the threshold, so it must be rejected explicitly.
            self._log.warning("Cross correlation check failed - correlation is undefined (uniform crop)")
            return False, correlation

        # Check if correlation exceeds threshold
        if correlation < self.laser_af_properties.correlation_threshold:
            self._log.warning("Cross correlation check failed - spots not well aligned")
            return False, correlation

        return True, correlation

    def get_new_frame(self):
        # IMPORTANT: This assumes that the autofocus laser is already on!
        self.camera.send_trigger(self.camera.get_exposure_time())
        return self.camera.read_frame()

    def _get_laser_spot_centroid(
        self, remove_background: bool = False, search_region: Optional[Tuple[int, int, int, int]] = None
    ) -> Optional[Tuple[float, float]]:
        """Get the centroid location of the laser spot.

        Averages multiple measurements to improve accuracy. The number of measurements
        is controlled by LASER_AF_AVERAGING_N.

        Args:
            remove_background: Remove the background with a top-hat filter before detection
            search_region: (x, y, width, height) of the part of the frame to look for the spot in. The spot is
                returned where it is on the whole frame.

        Returns:
            Optional[Tuple[float, float]]: (x,y) coordinates of spot centroid, or None if detection fails
        """
        # The frames of a measurement are read here, not by the callbacks of the camera: they are off while it
        # reads, and then as they were, so a live view that was on goes on.
        callbacks_were_enabled = self.camera.get_callbacks_enabled()
        self.camera.enable_callbacks(False)

        successful_detections = 0
        tmp_x = 0
        tmp_y = 0

        image = None
        for i in range(self.laser_af_properties.laser_af_averaging_n):
            try:
                image = self.get_new_frame()
                if image is None:
                    self._log.warning(f"Failed to read frame {i + 1}/{self.laser_af_properties.laser_af_averaging_n}")
                    continue

                self.image = self.last_frame = image  # store for debugging # TODO: add to return instead of storing

                left, top = 0, 0
                if search_region is not None:
                    left, top, region_width, region_height = search_region
                    image = image[top : top + region_height, left : left + region_width]

                if remove_background:
                    # remove background using top hat filter
                    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (50, 50))  # TODO: tmp hard coded value
                    image = cv2.morphologyEx(image, cv2.MORPH_TOPHAT, kernel)

                # calculate centroid
                spot_detection_params = {
                    "y_window": self.laser_af_properties.y_window,
                    "x_window": self.laser_af_properties.x_window,
                    "min_peak_width": self.laser_af_properties.min_peak_width,
                    "min_peak_distance": self.laser_af_properties.min_peak_distance,
                    "min_peak_prominence": self.laser_af_properties.min_peak_prominence,
                    "spot_spacing": self.laser_af_properties.spot_spacing,
                }
                result = utils.find_spot_location(
                    image,
                    mode=self.laser_af_properties.get_spot_detection_mode(),
                    params=spot_detection_params,
                    filter_sigma=self.laser_af_properties.filter_sigma,
                )
                if result is None:
                    self._log.warning(
                        f"No spot detected in frame {i + 1}/{self.laser_af_properties.laser_af_averaging_n}"
                    )
                    continue

                x, y = result[0] + left, result[1] + top  # on the frame as it was read

                if (
                    self.laser_af_properties.has_reference
                    and self.laser_af_properties.x_reference is not None
                    and abs(x - self.laser_af_properties.x_reference)
                    > self.laser_af_properties.displacement_success_window_pixels
                ):
                    self._log.warning(
                        f"Spot detected at ({x:.1f}, {y:.1f}) is outside the success window "
                        f"({self.laser_af_properties.displacement_success_window_pixels:.0f} pixels from the reference), "
                        f"skipping it."
                    )
                    continue

                tmp_x += x
                tmp_y += y
                successful_detections += 1

            except Exception as e:
                self._log.error(
                    f"Error processing frame {i + 1}/{self.laser_af_properties.laser_af_averaging_n}: {str(e)}"
                )
                continue

        self.camera.enable_callbacks(callbacks_were_enabled)

        # optionally display the image; there is none when the last frame could not be read. The frame as it was
        # read, not the part of it that was searched: the display of the whole sensor takes the clicks for the place
        # to search.
        if control._def.LASER_AF_DISPLAY_SPOT_IMAGE and image is not None:
            self.image_to_display.emit(self.image)

        # Check if we got enough successful detections
        if successful_detections <= 0:
            self._log.error(f"No successful detections")
            return None

        # Calculate average position from successful detections
        x = tmp_x / successful_detections
        y = tmp_y / successful_detections

        self._log.debug(f"Spot centroid found at ({x:.1f}, {y:.1f}) from {successful_detections} detections")
        return (x, y)

    def get_image(self) -> Optional[np.ndarray]:
        """Capture and display a single image from the laser autofocus camera.

        Turns the laser on, captures an image, displays it, then turns the laser off.

        Returns:
            Optional[np.ndarray]: The captured image, or None if capture failed
        """
        self.set_full_sensor_view(False)

        try:
            with self._af_laser_on():
                # send trigger, grab image and display image
                self.camera.send_trigger()
                image = self.camera.read_frame()

                if image is None:
                    self._log.error("Failed to read frame in get_image")
                    return None

                self.image_to_display.emit(image)
                return image

        except _AFLaserOnTimeout:
            self._log.exception("Failed to turn on laser AF laser before get_image, cannot get image.")
            return None

        except Exception as e:
            self._log.error(f"Error capturing image: {str(e)}")
            return None
