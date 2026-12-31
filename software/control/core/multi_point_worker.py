import dataclasses
import math
import os
import queue
import threading
import time
from concurrent.futures import Future
from typing import Callable, Dict, List, NamedTuple, Optional, Tuple, Type
from datetime import datetime

import imageio as iio
import numpy as np
import pandas as pd

from control._def import *
import control._def
import control.piezo
from control import utils
from control.slack_notifier import TimepointStats, AcquisitionStats
from control.core.auto_focus_controller import AutoFocusController
from control.core.laser_auto_focus_controller import LaserAutofocusController
from control.core.live_controller import LiveController
from control.core.multi_point_utils import (
    AcquisitionParameters,
    MultiPointControllerFunctions,
    OverallProgressUpdate,
    RegionProgressUpdate,
    PlateViewInit,
    SavingHeld,
    format_duration,
    saving_held_message,
    write_done_file_when,
)
from control.core.objective_store import ObjectiveStore
from control.microcontroller import Microcontroller
from control.microscope import Microscope
from control.piezo import PiezoStage
from control.models import AcquisitionChannel
from squid.abc import AbstractCamera, CameraFrame, CameraFrameFormat
import squid.acquisition_state
import squid.stage.utils
from squid.exceptions import SquidReplyTimeout
from control.rcm_scan_trigger import ConfocalScanFailedError
import squid.logging
import control.core.job_processing
from control.core.job_processing import ZarrWriteResult
from control.core.job_processing import (
    CaptureInfo,
    SaveImageJob,
    SaveOMETiffJob,
    SaveSettings,
    SaveZarrJob,
    ZarrWriterInfo,
    AcquisitionInfo,
    Job,
    JobImage,
    JobRunner,
    JobResult,
    SaveStatus,
    check_destination,
)
from control.core.mosaic_utils import (
    calculate_overlap_pixels,
    parse_well_id,
)
from control.core.backpressure import BackpressureController, BackpressureValues
from control.core.laser_af_record import LaserAFRecord
from squid.config import CameraPixelFormat

# Module-level logger for static methods
_log = squid.logging.get_logger(__name__)


def save_job_classes_for_format(file_saving_option: FileSavingOption) -> List[Type[Job]]:
    """The saving job classes that implement the given file saving format."""
    if file_saving_option == FileSavingOption.OME_TIFF:
        return [SaveOMETiffJob]
    if file_saving_option == FileSavingOption.ZARR_V3:
        return [SaveZarrJob]
    return [SaveImageJob]


class SummarizeResult(NamedTuple):
    """Result from processing job output queues."""

    none_failed: bool  # True if no jobs failed (or no results to process)
    had_results: bool  # True if any results were pulled from queue


def _z_steps_below_center(nz: int) -> int:
    """Number of z steps a From Center stack starts below its centre (and climbs back afterwards)."""
    return round((nz - 1) / 2.0)


class MultiPointWorker:
    _laser_af_record: Optional[LaserAFRecord] = None  # laser_af.csv; None: not recorded

    # How long a job runner gets to exit at the end of a run, see _finish_jobs.
    RUNNER_SHUTDOWN_TIMEOUT_S = 30.0

    # Set in __init__; here for a worker that is made without it (the tests make some so).
    _output_incomplete = False
    _saving_held: Optional[SavingHeld] = None
    _saving_held_began = 0.0
    _illumination_hold = None
    _illumination_released_for_saving = False
    _destination_marker: Optional[str] = None
    _slack_notifier = None

    def __init__(
        self,
        scope: Microscope,
        live_controller: LiveController,
        auto_focus_controller: Optional[AutoFocusController],
        laser_auto_focus_controller: Optional[LaserAutofocusController],
        objective_store: ObjectiveStore,
        acquisition_parameters: AcquisitionParameters,
        callbacks: MultiPointControllerFunctions,
        abort_requested_fn: Callable[[], bool],
        request_abort_fn: Callable[[], None],
        extra_job_classes: list[type[Job]] | None = None,
        abort_on_failed_jobs: bool = True,
        alignment_widget=None,
        slack_notifier=None,
        prewarmed_job_runner: Optional[JobRunner] = None,
        prewarmed_bp_values: Optional["BackpressureValues"] = None,
        destination_marker: Optional[str] = None,
        run_state_writer=None,
    ):
        self._log = squid.logging.get_logger(__class__.__name__)
        self._timing = utils.TimingManager("MultiPointWorker Timer Manager")
        self._alignment_widget = alignment_widget  # Optional AlignmentWidget for coordinate offset
        self._slack_notifier = slack_notifier  # Optional SlackNotifier for notifications

        # Slack notification tracking counters
        self._timepoint_image_count = 0
        self._timepoint_fov_count = 0
        self._timepoint_number = 0  # no time point started yet
        self._timepoint_start_time = 0.0
        self._acquisition_error_count = 0
        self._laser_af_successes = 0
        self._laser_af_failures = 0
        # Laser AF re-runs before later channels' stacks (Z First "AF per stack"), counted apart from the per-FOV AF.
        self._laser_af_per_stack_successes = 0
        self._laser_af_per_stack_failures = 0
        self._current_z_offset_um: float = 0.0
        self.microscope: Microscope = scope
        self.camera: AbstractCamera = scope.camera
        self.microcontroller: Microcontroller = scope.low_level_drivers.microcontroller
        self.stage: squid.abc.AbstractStage = scope.stage
        self.piezo: Optional[PiezoStage] = scope.addons.piezo_stage
        self.liveController = live_controller
        self.autofocusController: Optional[AutoFocusController] = auto_focus_controller
        self.laser_auto_focus_controller: Optional[LaserAutofocusController] = laser_auto_focus_controller
        self.objectiveStore: ObjectiveStore = objective_store

        self.callbacks: MultiPointControllerFunctions = callbacks
        self.abort_requested_fn: Callable[[], bool] = abort_requested_fn
        self.request_abort_fn: Callable[[], None] = request_abort_fn
        self._run_state = run_state_writer or squid.acquisition_state.NullRunStateWriter()
        self._abort_cause = None  # set to "error" by auto-abort paths (timeout / failed jobs)
        self.end_reason: Optional[str] = None  # set in run()'s finally; read by the controller
        self.NZ = acquisition_parameters.NZ
        self.deltaZ = acquisition_parameters.deltaZ

        self.Nt = acquisition_parameters.Nt
        self.dt = acquisition_parameters.deltat

        self.do_autofocus = acquisition_parameters.do_autofocus
        # The contrast autofocus channel, taken when the run starts. Preferences can change the setting while
        # a run is in progress; that change is for the next run, not for this one.
        self._autofocus_channel_name = control._def.MULTIPOINT_AUTOFOCUS_CHANNEL
        self.do_reflection_af = acquisition_parameters.do_reflection_autofocus
        self.use_piezo = acquisition_parameters.use_piezo
        self.apply_channel_offset = acquisition_parameters.apply_channel_offset
        self.region_laser_af_offsets = acquisition_parameters.region_laser_af_offsets
        self.display_resolution_scaling = acquisition_parameters.display_resolution_scaling

        self.experiment_ID = acquisition_parameters.experiment_ID
        self.base_path = acquisition_parameters.base_path
        self.experiment_path = os.path.join(self.base_path or "", self.experiment_ID or "")
        if self.do_reflection_af and control._def.LASER_AF_SAVE_RECORD and self.experiment_ID:
            self._laser_af_record = LaserAFRecord(
                self.experiment_path, save_frames=bool(control._def.LASER_AF_SAVE_FRAMES)
            )
        self.selected_configurations = acquisition_parameters.selected_configurations

        # Pre-compute acquisition metadata that remains constant throughout the run.
        try:
            pixel_factor = self.objectiveStore.get_pixel_size_factor()
            sensor_pixel_um = self.camera.get_pixel_size_binned_um()
            if pixel_factor is not None and sensor_pixel_um is not None:
                self._pixel_size_um = float(pixel_factor) * float(sensor_pixel_um)
            else:
                self._pixel_size_um = None
        except Exception:
            self._pixel_size_um = None
        self._time_increment_s = self.dt if self.Nt > 1 and self.dt > 0 else None
        self._physical_size_z_um = abs(self.deltaZ) * 1000 if self.NZ > 1 else None
        self.timestamp_acquisition_started = acquisition_parameters.acquisition_start_time

        self.acquisition_info = AcquisitionInfo(
            total_time_points=self.Nt,
            total_z_levels=self.NZ,
            total_channels=len(self.selected_configurations),
            channel_names=[cfg.name for cfg in self.selected_configurations],
            experiment_path=self.experiment_path,
            time_increment_s=self._time_increment_s,
            physical_size_z_um=self._physical_size_z_um,
            physical_size_x_um=self._pixel_size_um,
            physical_size_y_um=self._pixel_size_um,
        )

        self.time_point = 0
        self.af_fov_count = 0
        self.num_fovs = 0
        self.total_scans = 0
        self._last_time_point_z_pos = {}
        self.scan_region_fov_coords_mm = (
            acquisition_parameters.scan_position_information.scan_region_fov_coords_mm.copy()
        )
        self.scan_region_coords_mm = acquisition_parameters.scan_position_information.scan_region_coords_mm
        self.scan_region_names = acquisition_parameters.scan_position_information.scan_region_names
        self.z_stacking_config = acquisition_parameters.z_stacking_config  # default 'from bottom'
        self.z_stack_order = acquisition_parameters.z_stack_order  # 'CHANNEL FIRST' or 'Z FIRST'
        # Z First only: laser AF before each later channel's stack (the first channel keeps the per-FOV AF).
        self.laser_af_per_stack = acquisition_parameters.laser_af_per_stack
        self.z_range = acquisition_parameters.z_range
        self.piezo_z_range_um = acquisition_parameters.piezo_z_range_um

        self.crop = SEGMENTATION_CROP

        self.t_dpc = []
        self.t_inf = []
        self.t_over = []

        self.count = 0

        self.merged_image = None
        self.image_count = 0

        # This is for keeping track of whether or not we have the last image we tried to capture.
        # NOTE(imo): Once we do overlapping triggering, we'll want to keep a queue of images we are expecting.
        # For now, this is an improvement over blocking immediately while waiting for the next image!
        self._ready_for_next_trigger = threading.Event()
        # Set this to true so that the first frame capture can proceed.
        self._ready_for_next_trigger.set()
        # This is cleared when the image callback is no longer processing an image.  If true, an image is still
        # in flux and we need to make sure the object doesn't disappear.
        self._image_callback_idle = threading.Event()
        self._image_callback_idle.set()
        # This is protected by the threading event above (aka set after clear, take copy before set)
        self._current_capture_info: Optional[CaptureInfo] = None
        # This is only touched via the image callback path.  Don't touch it outside of there!
        self._current_round_images = {}
        # A copy of the channel last applied with set_microscope_mode. Within one position, an image whose channel
        # is unchanged skips re-applying it (camera, MCU, illumination and filter wheel commands on every z level).
        # Cleared at every position, so whatever runs between positions (autofocus, laser AF) can't leave it stale.
        self._applied_config: Optional[AcquisitionChannel] = None

        self.skip_saving = acquisition_parameters.skip_saving
        # The settings in effect now, for the whole acquisition.
        self._save_settings = SaveSettings()
        file_saving_option = self._save_settings.file_saving_option
        use_ome_tiff = file_saving_option == FileSavingOption.OME_TIFF
        use_zarr_v3 = file_saving_option == FileSavingOption.ZARR_V3
        job_classes = [] if self.skip_saving else save_job_classes_for_format(file_saving_option)

        if extra_job_classes:
            job_classes.extend(extra_job_classes)

        # Plate-based scan detection — drives whether we emit plate_view_init so
        # the unified mosaic widget can offer Plate Mode. Per-tile downsampled
        # generation and per-well TIFF saving were retired in the unified
        # mosaic/plate refactor (see plan 2026-03-14-unified-mosaic-plate-view.md
        # R2/R7); the scan-mode detection survives because the widget still
        # needs the plate layout.
        is_select_wells = acquisition_parameters.xy_mode == "Select Wells"
        is_loaded_wells = acquisition_parameters.xy_mode == "Load Coordinates" and self._is_well_based_acquisition()
        self._is_plate_based_scan = is_select_wells or is_loaded_wells
        self._plate_num_rows = acquisition_parameters.plate_num_rows
        self._plate_num_cols = acquisition_parameters.plate_num_cols
        self._plate_well_spacing_mm = getattr(acquisition_parameters, "plate_well_spacing_mm", None)
        self._overlap_pixels: Optional[Tuple[int, int, int, int]] = None
        self._plate_layout_emitted = False
        self._region_fov_counts: Dict[str, int] = {}  # Track total FOVs per region

        if self._is_plate_based_scan:
            for region_id, coords in self.scan_region_fov_coords_mm.items():
                self._region_fov_counts[region_id] = len(coords)
            mode = "Select Wells" if is_select_wells else "Load Coordinates (auto-detected)"
            self._log.info(f"Plate-based scan detected ({mode}); plate layout will be emitted on first image.")

        # Initialize backpressure controller for throttling acquisition when queue fills up.
        # If pre-warmed values are provided, use them for consistent tracking with the
        # pre-warmed job runner. Otherwise, BackpressureController creates its own values.
        bp_kwargs = {
            "max_jobs": control._def.ACQUISITION_MAX_PENDING_JOBS,
            "max_mb": control._def.ACQUISITION_MAX_PENDING_MB,
            "timeout_s": control._def.ACQUISITION_THROTTLE_TIMEOUT_S,
            "enabled": control._def.ACQUISITION_THROTTLING_ENABLED,
        }
        if prewarmed_bp_values is not None:
            bp_kwargs["bp_values"] = prewarmed_bp_values
        self._backpressure = BackpressureController(**bp_kwargs)

        # For now, use 1 runner per job class.  There's no real reason/rationale behind this, though.  The runners
        # can all run any job type.  But 1 per is a reasonable arbitrary arrangement while we don't have a lot
        # of job types.  If we have a lot of custom jobs, this could cause problems via resource hogging.
        self._job_runners: List[Tuple[Type[Job], JobRunner]] = []
        # For the folders' .done files, which wait for the images to be saved (see _images_saved).
        self._jobs_over = threading.Event()  # the job runners have ended: nothing more is saved
        self._image_save_waits: List[threading.Thread] = []
        self._all_images_saved: Future = Future()
        self._inline_job_failed = False  # a save job that ran in the camera callback raised
        # Something the acquisition was to write is not there, and no job runner knows of it: an image that
        # was never handed to its save jobs, a time point's coordinates. No .done from then on.
        self._output_incomplete = False
        self._image_saving_concluding = False
        # The acquisition waits for a save that does not go through (_show_saving_held)
        self._saving_held: Optional[SavingHeld] = None
        self._saving_held_began = 0.0
        # The acquisition's claim on its light sources while a time point runs; given up for such a wait.
        self._illumination_hold = None
        self._illumination_released_for_saving = False
        self._destination_marker: Optional[str] = None
        self._log.info(f"Acquisition.USE_MULTIPROCESSING = {Acquisition.USE_MULTIPROCESSING}")

        # Get the current log file path to share with subprocess workers
        log_file_path = squid.logging.get_current_log_file_path()

        # Build ZarrWriterInfo if using ZARR_V3 format
        # Output structure depends on acquisition type and settings:
        # - HCS (wells): {experiment_path}/plate.ome.zarr/{row}/{col}/{fov}/0  (5D per FOV, OME-NGFF compliant)
        # - Non-HCS default: {experiment_path}/zarr/{region}/fov_{n}.ome.zarr  (5D per FOV, OME-NGFF compliant)
        # - Non-HCS 6D: {experiment_path}/zarr/{region}/acquisition.zarr  (6D, non-standard)
        zarr_writer_info = None
        if use_zarr_v3:
            # Detect HCS mode using well-based acquisition state.
            # is_loaded_wells already reflects the result of _is_well_based_acquisition(),
            # so we only need to combine it with is_select_wells here.
            is_hcs = is_select_wells or is_loaded_wells

            # Pre-compute FOV counts per region (needed for 6D shape calculation in non-HCS mode)
            region_fov_counts = {}
            for region_id, coords in self.scan_region_fov_coords_mm.items():
                region_fov_counts[str(region_id)] = len(coords)

            # Extract channel metadata for zarr output
            channel_names = [cfg.name for cfg in self.selected_configurations]
            channel_colors = [cfg.display_color for cfg in self.selected_configurations]

            # Get wavelengths from illumination config
            channel_wavelengths = []
            illumination_config = self.microscope.config_repo.get_illumination_config()
            for cfg in self.selected_configurations:
                wavelength = cfg.get_illumination_wavelength(illumination_config) if illumination_config else None
                channel_wavelengths.append(wavelength)

            zarr_writer_info = ZarrWriterInfo(
                base_path=self.experiment_path,
                t_size=self.Nt,
                c_size=len(self.selected_configurations),
                z_size=self.NZ,
                is_hcs=is_hcs,
                use_6d_fov=control._def.ZARR_USE_6D_FOV_DIMENSION,
                region_fov_counts=region_fov_counts,
                pixel_size_um=self._pixel_size_um,
                z_step_um=self._physical_size_z_um,
                time_increment_s=self._time_increment_s,
                channel_names=channel_names,
                channel_colors=channel_colors,
                channel_wavelengths=channel_wavelengths,
            )
            if is_hcs:
                mode_str = "HCS plate hierarchy"
            elif control._def.ZARR_USE_6D_FOV_DIMENSION:
                mode_str = "per-region 6D (non-standard)"
            else:
                mode_str = "per-FOV 5D (OME-NGFF compliant)"
            self._log.info(f"ZARR_V3 output: {mode_str}, base path: {self.experiment_path}")

        # Use pre-warmed job runner if available, otherwise create new ones.
        # IMPORTANT: Only use pre-warmed runner if BOTH runner AND backpressure values
        # are available. Using a runner without matching backpressure values would cause
        # the BackpressureController to track different counters than the JobRunner.
        can_use_prewarmed = prewarmed_job_runner is not None and prewarmed_bp_values is not None
        used_prewarmed = False
        for job_class in job_classes:
            job_runner = None
            if Acquisition.USE_MULTIPROCESSING:
                # Try to use pre-warmed runner for the first job class
                if can_use_prewarmed and not used_prewarmed:
                    if prewarmed_job_runner.is_ready():
                        self._log.info(f"Using pre-warmed job runner for {job_class.__name__} jobs")
                        job_runner = prewarmed_job_runner
                        # Configure it with current acquisition settings
                        job_runner.set_acquisition_info(self.acquisition_info)
                        if zarr_writer_info:
                            job_runner.set_zarr_writer_info(zarr_writer_info)
                        used_prewarmed = True
                    else:
                        self._log.warning(
                            f"Pre-warmed job runner not ready (possibly hung during warmup), "
                            f"shutting it down and creating new one for {job_class.__name__}"
                        )
                        # Shutdown the hung pre-warmed runner to avoid resource leak
                        try:
                            prewarmed_job_runner.shutdown(timeout_s=1.0)
                        except Exception as e:
                            self._log.error(f"Error shutting down hung pre-warmed runner: {e}")
                        # Don't try to use pre-warmed runner again for subsequent job classes
                        can_use_prewarmed = False

                if job_runner is None:
                    self._log.info(f"Creating job runner for {job_class.__name__} jobs")
                    job_runner = control.core.job_processing.JobRunner(
                        self.acquisition_info,
                        cleanup_stale_ome_files=use_ome_tiff,
                        log_file_path=log_file_path,
                        # Pass backpressure shared values for cross-process tracking
                        bp_pending_jobs=self._backpressure.pending_jobs_value,
                        bp_pending_bytes=self._backpressure.pending_bytes_value,
                        bp_capacity_event=self._backpressure.capacity_event,
                        # Pass zarr writer info for ZARR_V3 format
                        zarr_writer_info=zarr_writer_info,
                    )
                    job_runner.start()
                    # Subprocess starts warming up in background - don't block here

            self._job_runners.append((job_class, job_runner))
        # A file that the acquisition's folder holds from its start. Before anything is written, it must still
        # be there: a network drive that dropped can leave an empty folder in its place, and what is written
        # there is not in the acquisition.
        # ``destination_marker``: whoever made the folder says which file it put there. It is then expected even
        # if it cannot be seen right now (the drive is gone already: the acquisition waits for it). Without
        # that word the usual file counts, if it is there.
        marker = os.path.join(str(self.experiment_path), "acquisition parameters.json") if self.experiment_path else ""
        if destination_marker:
            self._destination_marker = destination_marker
        elif marker and os.path.isfile(marker):
            self._destination_marker = marker
        for _, job_runner in self._job_runners:
            if job_runner is not None:
                job_runner.set_destination_marker(self._destination_marker)
        self._abort_on_failed_job = abort_on_failed_jobs
        self._first_job_dispatched = False  # Track if we've waited for subprocess warmup

    def update_use_piezo(self, value):
        self.use_piezo = value
        self._log.info(f"MultiPointWorker: updated use_piezo to {value}")

    def _is_well_based_acquisition(self) -> bool:
        """Check if regions represent a valid well-based acquisition.

        Returns True if:
        - All region names are valid well IDs (A1, B2, etc.)
        - All regions have the same FOV grid pattern (same distinct X and Y counts)
        """
        if not self.scan_region_names:
            self._log.debug(
                "_is_well_based_acquisition: no scan_region_names defined; treating as non well-based acquisition"
            )
            return False

        # Check all region names are valid well IDs using parse_well_id
        for region_id in self.scan_region_names:
            if not region_id:
                self._log.debug(
                    "_is_well_based_acquisition: encountered empty region_id in scan_region_names; "
                    "treating as invalid well-based acquisition"
                )
                return False
            try:
                parse_well_id(region_id)
            except ValueError as exc:
                self._log.debug(
                    "_is_well_based_acquisition: region_id '%s' is not a valid well ID: %s; "
                    "treating as invalid well-based acquisition",
                    region_id,
                    exc,
                )
                return False

        # Check all wells have same grid size
        grid_sizes = set()
        for region_id, coords in self.scan_region_fov_coords_mm.items():
            if not coords:
                self._log.debug(
                    "_is_well_based_acquisition: region '%s' has no FOV coordinates; skipping in grid-size check",
                    region_id,
                )
                continue
            x_positions = set(round(c[0], 4) for c in coords)  # Round to avoid float precision issues
            y_positions = set(round(c[1], 4) for c in coords)
            grid_sizes.add((len(x_positions), len(y_positions)))

        # All wells should have the same grid pattern
        if not grid_sizes:
            self._log.debug(
                "_is_well_based_acquisition: no valid FOV coordinates found for any region; "
                "treating as non well-based acquisition"
            )
            return False

        if len(grid_sizes) > 1:
            self._log.debug(
                "_is_well_based_acquisition: inconsistent FOV grid sizes detected across wells: %s; "
                "treating as non well-based acquisition",
                grid_sizes,
            )
            return False

        self._log.debug(
            "_is_well_based_acquisition: valid well-based acquisition detected with grid size %s",
            next(iter(grid_sizes)),
        )
        return True

    def _abort_due_to_error(self) -> None:
        """Abort the run due to an internal error (vs a user abort).

        The worker only ever aborts itself on error conditions; user aborts arrive
        via the external abort flag. Tagging the cause here lets _compute_end_reason
        classify the end as "error" instead of "user_abort".
        """
        self._abort_cause = "error"
        self.request_abort_fn()

    def progress(self) -> Dict[str, int]:
        """Where the run is, for a caller on another thread (the control server). Plain counts, read without
        a lock; each is written by this worker's thread only."""
        return {
            # The time point last started, counted from 1; 0 before the first one starts. Between two time
            # points this is the one just finished, with all its FOVs done.
            "current_timepoint": self._timepoint_number,
            "total_timepoints": self.Nt,
            "fovs_done": self._timepoint_fov_count,  # finished in that time point
            "total_fovs": sum(len(fovs) for fovs in self.scan_region_fov_coords_mm.values()),  # per time point
            "images_acquired": self.image_count,  # in the whole run
        }

    def _run_state_beat(self) -> None:
        self._run_state.beat(
            {
                "timepoint": self.time_point,
                "fov": self._timepoint_fov_count,
                "images": self.image_count,
            }
        )

    def _compute_end_reason(self) -> str:
        if self._run_state_fatal:
            return "error"
        if self.abort_requested_fn():
            return "error" if self._abort_cause == "error" else "user_abort"
        if self._acquisition_error_count > 0:
            return "completed_with_errors"
        # Asked of the count of what is saved, not only of the results that came back: the result of a last
        # save that failed may not have arrived yet.
        try:
            runners = [runner for _, runner in getattr(self, "_job_runners", []) if runner is not None]
            if not self._all_saved([(runner, runner.jobs_dispatched()) for runner in runners]):
                return "completed_with_errors"
        except Exception:
            self._log.exception("Could not tell whether every image is saved.")
            return "completed_with_errors"
        return "completed"

    def run(self):
        this_image_callback_id = None
        self._run_state_fatal = False
        try:
            start_time = time.perf_counter_ns()
            self.camera.start_streaming()
            this_image_callback_id = self.camera.add_frame_callback(self._image_callback)
            sleep_time = min(self.dt / 20.0, 0.5)

            # Send Slack acquisition start notification
            if self._slack_notifier is not None:
                try:
                    self._slack_notifier.notify_acquisition_start(
                        experiment_id=self.experiment_ID or "unknown",
                        num_regions=len(self.scan_region_names) if self.scan_region_names else 0,
                        num_timepoints=self.Nt,
                        num_channels=len(self.selected_configurations) if self.selected_configurations else 0,
                        num_z_levels=self.NZ,
                    )
                except Exception as e:
                    self._log.warning(f"Failed to send Slack acquisition start notification: {e}")

            # Cache laser-engine refs for the gate (None when flag is off).
            self._laser_engine = getattr(self.microscope.addons, "squid_laser_engine", None)
            self._illumination_wavelengths = self._compute_illumination_wavelengths()
            self._laser_channels_needed = self._compute_laser_channels_needed()

            # Warn once if non-zero channel offsets won't be applied this run.
            self._log_ignored_offsets()

            # Reset backpressure counters once, before any camera trigger. Not at each time point: images of the
            # previous one may still be waiting to be saved, and a reset forgets them, so the queue could grow by
            # its limit at every time point.
            self._backpressure.reset()

            while self.time_point < self.Nt:
                # check if abort acquisition has been requested
                if self.abort_requested_fn():
                    self._log.debug("In run, abort_acquisition_requested=True")
                    break
                self._run_state_beat()

                # The time point uses its channels (wakes the lines, keeps the 560 on, opens its mechanical shutter),
                # released for the wait to the next one. The gate runs inside it, so it sees the shutter open.
                # A wait for a save that does not go through gives it up meanwhile (_saving_wait_round).
                self._take_illumination()
                try:
                    # Gate on laser engine readiness for the channels this acquisition will fire.
                    # Re-checked every timepoint so dt-induced sleep gaps are handled.
                    if self._laser_engine is not None and self._laser_channels_needed:
                        self._wait_for_laser_engine()
                        if self.abort_requested_fn():
                            break

                    with self._timing.get_timer("run_single_time_point"):
                        self.run_single_time_point()
                finally:
                    self._release_illumination()

                self.time_point = self.time_point + 1
                if self.dt == 0:  # continous acquisition
                    pass
                else:  # timed acquisition

                    # check if the aquisition has taken longer than dt or integer multiples of dt, if so skip the next time point(s)
                    while time.time() > self.timestamp_acquisition_started + self.time_point * self.dt:
                        self._log.info("skip time point " + str(self.time_point + 1))
                        self.time_point = self.time_point + 1

                    # check if it has reached Nt
                    if self.time_point == self.Nt:
                        break  # no waiting after taking the last time point

                    # wait until it's time to do the next acquisition
                    while time.time() < self.timestamp_acquisition_started + self.time_point * self.dt:
                        if self.abort_requested_fn():
                            self._log.debug("In run wait loop, abort_acquisition_requested=True")
                            break
                        self._run_state_beat()
                        self._sleep(sleep_time)

            elapsed_time = time.perf_counter_ns() - start_time
            self._log.info("Time taken for acquisition: " + str(elapsed_time / 10**9))

            # Since we use callback based acquisition, make sure to wait for any final images to come in
            self._wait_for_outstanding_callback_images()
            self._log.info(f"Time taken for acquisition/processing: {(time.perf_counter_ns() - start_time) / 1e9} [s]")
        except TimeoutError as te:
            self._log.error(f"Operation timed out during acquisition, aborting acquisition!")
            self._log.error(te)
            self._abort_due_to_error()
        except Exception as e:
            self._log.exception(e)
            self._run_state_fatal = True
            raise
        finally:
            try:
                # We do this above, but there are some paths that skip the proper end of the acquisition so make
                # sure to always wait for final images here before removing our callback.
                self._wait_for_outstanding_callback_images()
                self._log.debug(self._timing.get_report())
                if this_image_callback_id:
                    self.camera.remove_frame_callback(this_image_callback_id)

                self._finish_jobs()
            finally:
                # Even when the teardown above raises: the record's rows are on disk, its summary should be too.
                self._close_laser_af_record()

            # Determine why the acquisition ended (drives the watchdog + the in-process finish msg).
            reason = self.end_reason = self._compute_end_reason()
            total_duration = time.time() - self.timestamp_acquisition_started
            self._run_state.end(
                reason,
                {
                    "total_images": self.image_count,
                    "total_timepoints": self.time_point,
                    "total_duration_seconds": total_duration,
                    "errors_encountered": self._acquisition_error_count,
                },
            )

            # Send Slack acquisition finished notification via callback (ensures ordering with timepoint notifications)
            if self._slack_notifier is not None:
                try:
                    stats = AcquisitionStats(
                        total_images=self.image_count,
                        total_timepoints=self.time_point,
                        total_duration_seconds=total_duration,
                        errors_encountered=self._acquisition_error_count,
                        experiment_id=self.experiment_ID or "unknown",
                        reason=reason,
                    )
                    self.callbacks.signal_slack_acquisition_finished(stats)
                except Exception as e:
                    self._log.warning(f"Failed to send Slack acquisition finished notification: {e}")

            self.callbacks.signal_acquisition_finished()

    def _compute_illumination_wavelengths(self) -> List[int]:
        """The wavelengths this acquisition images with: its channels, and the contrast autofocus channel when it runs."""
        ill_config = self.microscope.config_repo.get_illumination_config()
        if ill_config is None:
            return []
        configs = list(self.selected_configurations)
        if self.do_autofocus and not self.do_reflection_af:
            config_af = self.liveController.get_channel_by_name(
                self.objectiveStore.current_objective, self._autofocus_channel_name
            )
            if config_af is not None:
                configs.append(config_af)
        wavelengths = []
        for cfg in configs:
            try:
                w = cfg.get_illumination_wavelength(ill_config)
            except Exception:
                w = None
            if w is not None and w not in wavelengths:
                wavelengths.append(w)
        return wavelengths

    def _compute_laser_channels_needed(self) -> List[str]:
        if self._laser_engine is None:
            return []
        return self._laser_engine.channel_keys_for_wavelengths(self._illumination_wavelengths)

    def _wait_for_laser_engine(self) -> None:
        """Block until needed channels are ACTIVE. Raises on timeout / disconnect / ERROR.

        Returns silently when abort_requested_fn fires — caller handles abort.
        """
        if self._laser_engine.is_ready_to_image(self._laser_channels_needed):
            return
        self.callbacks.signal_laser_engine_waiting(list(self._laser_channels_needed))
        try:
            ok = self._laser_engine.wait_until_ready(
                self._laser_channels_needed,
                timeout_s=self._laser_engine.READY_TIMEOUT_S,
                cancel_fn=self.abort_requested_fn,
            )
        finally:
            self.callbacks.signal_laser_engine_ready()
        if not ok:
            if self.abort_requested_fn():
                return
            channels = ", ".join(self._laser_channels_needed)
            if self._laser_engine.is_connection_lost():
                raise RuntimeError(
                    f"Laser engine connection lost while waiting on channel(s) {channels}; aborting acquisition"
                )
            raise RuntimeError(
                f"Laser engine did not reach ready state within timeout "
                f"while waiting on channel(s) {channels}; aborting acquisition"
            )

    def _take_illumination(self) -> None:
        self._illumination_hold = self.microscope.illumination_controller.use(
            "acquisition", self._illumination_wavelengths
        )

    def _release_illumination(self) -> None:
        hold, self._illumination_hold = self._illumination_hold, None
        if hold is not None:
            hold.release()

    # --- Waiting for a save. A save that the disk or the network drive refuses is made again by its job runner
    # until it goes through (job_processing.run_with_retry): its image is not lost, but it and the images
    # behind it stay in memory. So the acquisition takes no more images meanwhile. It waits before the next
    # FOV, with its lights given up, tells the user, and goes on by itself when the save is through. Giving up
    # on the save is stopping the acquisition. ---

    SAVE_WAIT_POLL_S = 0.2

    def _job_runner_statuses(self) -> List[SaveStatus]:
        statuses = []
        for _, job_runner in getattr(self, "_job_runners", []):
            if job_runner is None:
                continue
            try:
                status = job_runner.save_status()
            except Exception:
                continue  # shut down already
            if isinstance(status, SaveStatus):
                statuses.append(status)
        return statuses

    def _saving_held_now(self, where: str) -> Optional[SavingHeld]:
        """The save that the acquisition has to wait for, if there is one."""
        statuses = self._job_runner_statuses()
        waiting = sum(status.pending for status in statuses)
        for status in statuses:
            if not status.alive:
                continue
            # An attempt that does not return (a drive that hangs): nothing has happened for long. Between two
            # attempts of a held save the wait itself is that long at most, so it is added.
            no_progress_after = control._def.SAVE_NO_PROGRESS_AFTER_S
            if status.state != "saving":
                no_progress_after += control._def.SAVE_HOLD_RETRY_INTERVAL_S + max(
                    control._def.SAVE_RETRY_WAITS_S, default=0
                )
            if status.state != "idle" and status.no_progress_s > no_progress_after:
                since = time.time() - status.no_progress_s
                return SavingHeld("no_progress", since, status.error, status.path, waiting, where)
            if status.state == "held":
                since = status.failing_since or time.time()
                return SavingHeld("failing", since, status.error, status.path, waiting, where)
        return None

    def saving_status(self) -> Dict[str, object]:
        """How saving stands, for a caller on another thread (the control server)."""
        held = self._saving_held
        statuses = self._job_runner_statuses()
        if held is not None:
            state = "held" if held.reason == "failing" else "no_progress"
        elif any(status.state in ("retrying", "held") for status in statuses):
            state = "retrying"
        else:
            state = "ok"
        return {
            "state": state,
            "since": held.since if held is not None else None,
            "error": held.error if held is not None else "",
            "images_waiting": sum(status.pending for status in statuses),
        }

    def _show_saving_held(self, held: Optional[SavingHeld], stopped: bool = False) -> None:
        """Tell that the acquisition waits for a save, or (None) that it no longer does. Every wait calls this
        each time round; something is told only when it changes."""
        current = self._saving_held
        if held is None:
            if current is None:
                return
            self._saving_held = None
            waited = format_duration(time.time() - self._saving_held_began)
            if stopped:
                self._log.error(
                    f"The acquisition was stopped while it waited for a save ({waited}). "
                    f"{current.images_waiting} image(s) were not saved."
                )
            else:
                self._log.info(f"Saving works again after {waited}. The acquisition goes on.")
                self._send_slack_message(f"Saving works again after {waited}. The acquisition goes on.")
            try:
                self.callbacks.signal_saving_resumed(time.time() - self._saving_held_began)
            except Exception:
                self._log.exception("signal_saving_resumed callback failed")
            return
        if current is None:
            self._saving_held_began = time.time()
            message = saving_held_message(held)
            self._log.error("The acquisition waits for a save.\n" + message)
            self._send_slack_message(":warning: The acquisition waits for a save.\n" + message)
        elif current.reason == held.reason:
            held = dataclasses.replace(held, since=current.since)
        if held != current:
            self._saving_held = held
            try:
                self.callbacks.signal_saving_held(held)
            except Exception:
                self._log.exception("signal_saving_held callback failed")

    def _send_slack_message(self, text: str) -> None:
        """Of a wait for a save, with the error notifications: who has those off is not told of it."""
        if self._slack_notifier is None or not control._def.SlackNotifications.NOTIFY_ON_ERROR:
            return
        try:
            self._slack_notifier.send_message(text)
        except Exception as e:
            self._log.warning(f"Failed to send Slack message: {e}")

    def _job_runner_ended(self) -> bool:
        """A job runner's process ended while the acquisition runs: what it was given is not saved, and
        nothing more will be. The acquisition ends with an error."""
        for job_class, job_runner in self._job_runners:
            exitcode = getattr(job_runner, "exitcode", None)
            if job_runner is not None and isinstance(exitcode, int):
                self._log.error(
                    f"The {job_class.__name__} job runner ended (exit code {exitcode}) while the acquisition "
                    f"was running. Its images are not saved; ending the acquisition."
                )
                self._abort_due_to_error()
                return True
        return False

    def _a_job_never_arrived(self) -> bool:
        """A job runner sits idle with jobs pending, and has for long: a job was dropped on its way to it (the
        queue drops a job that it cannot send). Its image is lost, and the room it takes in the queue's count
        is never given back, so a wait for that room would never end. The acquisition ends with an error."""
        for status in self._job_runner_statuses():
            if status.alive and status.state == "idle" and status.pending > 0:
                if status.no_progress_s > control._def.SAVE_NO_PROGRESS_AFTER_S:
                    self._log.error(
                        f"{status.pending} save job(s) were dispatched {status.no_progress_s:.0f} s ago and never "
                        f"reached the job runner. Their images are not saved; ending the acquisition."
                    )
                    self._output_incomplete = True
                    self._abort_due_to_error()
                    return True
        return False

    def _saving_wait_round(self, where: str) -> bool:
        """One round of a wait for the saves. False when there is nothing to wait for any more: the
        acquisition was stopped, or a job runner ended. Otherwise tells of the save that is held, if one is,
        and gives up the lights for it: the wait can last for hours, and the claim keeps a laser from idling."""
        if self.abort_requested_fn() or self._job_runner_ended() or self._a_job_never_arrived():
            return False
        held = self._saving_held_now(where)
        if held is not None and self._illumination_hold is not None:
            self._release_illumination()
            self._illumination_released_for_saving = True
        self._show_saving_held(held)
        self._run_state_beat()
        return True

    def _saving_wait_over(self) -> None:
        """After the rounds of a wait: nothing is held any more, as far as the acquisition goes."""
        stopped = bool(self.abort_requested_fn())
        self._show_saving_held(None, stopped=stopped)
        if self._illumination_released_for_saving:
            self._illumination_released_for_saving = False
            if not stopped:
                self._take_illumination()
                if getattr(self, "_laser_engine", None) is not None and self._laser_channels_needed:
                    self._wait_for_laser_engine()  # the lasers may have idled off meanwhile

    def _wait_while_saving_is_held(self) -> None:
        """Before a FOV: do not go to it while a save is held. Nothing is half-way here: the stack of the last
        FOV is undone, and the next one is focused anew."""
        where = "before the next FOV"
        if self._job_runner_ended() or self._a_job_never_arrived():
            return  # the acquisition is ending
        if self._saving_held_now(where) is None:
            return
        while self._saving_wait_round(where) and self._saving_held is not None:
            time.sleep(self.SAVE_WAIT_POLL_S)
        self._saving_wait_over()

    def _keep_waiting_for_room_to_save(self) -> bool:
        return self._saving_wait_round("inside a FOV, before its next image")

    def _write_holding(self, what: str, path: str, write: Callable[[], None]) -> bool:
        """Make a write of the acquisition's own (a folder, coordinates.csv) the way a job runner makes a save:
        again when the disk refuses it, a few times at once and then every few seconds for as long as it
        takes, the acquisition waiting meanwhile. False when the acquisition was stopped before it was made."""
        waits = list(control._def.SAVE_RETRY_WAITS_S)
        attempt = 0
        failing_since = 0.0
        try:
            while True:
                attempt += 1
                try:
                    check_destination(self._destination_marker)
                    write()
                    return True
                except OSError as error:
                    failing_since = failing_since or time.time()
                    described = control.core.job_processing.describe_save_error(error)
                    held = attempt > len(waits)
                    wait_s = control._def.SAVE_HOLD_RETRY_INTERVAL_S if held else waits[attempt - 1]
                    if not held:
                        self._log.warning(f"Could not write {what} (attempt {attempt}): {described}; trying again")
                    deadline = time.monotonic() + wait_s
                    while time.monotonic() < deadline:
                        if self.abort_requested_fn():
                            self._log.error(f"Stopped before {what} could be written: {described}")
                            return False
                        if held:
                            if self._illumination_hold is not None:
                                self._release_illumination()
                                self._illumination_released_for_saving = True
                            waiting = sum(status.pending for status in self._job_runner_statuses())
                            self._show_saving_held(
                                SavingHeld("failing", failing_since, described, str(path), waiting, f"to write {what}")
                            )
                        self._run_state_beat()
                        time.sleep(min(self.SAVE_WAIT_POLL_S, wait_s))
        finally:
            if attempt > 1:
                self._saving_wait_over()

    def _wait_for_outstanding_callback_images(self):
        # If there are outstanding frames, wait for them to come in.
        self._log.info("Waiting for any outstanding frames.")
        if not self._ready_for_next_trigger.wait(self._frame_wait_timeout_s()):
            self._log.warning("Timed out waiting for the last outstanding frames at end of acquisition!")
            self._output_incomplete = True  # triggered, and never handed to its save jobs: it is not saved

        if not self._image_callback_idle.wait(self._frame_wait_timeout_s()):
            self._log.warning("Timed out waiting for the last image to process!")
            self._output_incomplete = True

        # No matter what, set the flags so things can continue
        self._ready_for_next_trigger.set()
        self._image_callback_idle.set()

    def _wait_for_time_point_images(self):
        """Wait until the frame callback has handed on the last image of the time point.

        Unlike _wait_for_outstanding_callback_images this forces no flag: the next time point still relies on
        them. Both waits share one deadline. An abort ends the wait for a frame that may never come at once;
        a callback already in flight is still waited for, so that its image is not cut off.

        False when the image had not been handed on by the end of the wait: it may still come, after the count
        of the images to wait for was taken, so the time point's images do not count as saved.
        """
        deadline = time.monotonic() + self._frame_wait_timeout_s()
        while not self._ready_for_next_trigger.wait(0.05):
            if self.abort_requested_fn():
                return False
            if time.monotonic() >= deadline:
                self._log.warning("Timed out waiting for the last frame of the time point.")
                return False
        if not self._image_callback_idle.wait(max(0.0, deadline - time.monotonic())):
            self._log.warning("Timed out waiting for the last image of the time point to process.")
            return False
        return True

    # --- When the images are saved. A folder's .done waits for it: another program may upload the folder and
    # take it away on seeing the .done, and the save jobs run behind the acquisition, in other processes. ---

    IMAGE_SAVE_POLL_S = 0.05
    # After the acquisition's last image the job runners are given 10 s to finish their jobs and then
    # RUNNER_SHUTDOWN_TIMEOUT_S to exit (_finish_jobs), so this is never reached unless something there hangs or
    # fails: the acquisition's .done is not kept back for ever.
    ALL_IMAGES_SAVED_TIMEOUT_S = 120.0

    def _all_saved(self, marks) -> bool:
        """Whether the jobs up to these marks ((runner, mark), ...) saved their images, and so did those that
        ran in the camera callback. After a save that failed no later time point counts as saved either: which
        folder its image is missing from is not kept."""
        if getattr(self, "_inline_job_failed", False) or self._output_incomplete:
            return False
        return all(runner.saved_up_to(mark) for runner, mark in marks)

    def _images_saved(self) -> Future:
        """A future that is done when every image handed to the save jobs so far is saved (True), or some never
        will be, because their save failed or their job runner has ended (False). Asked after a time point's last image; the
        acquisition goes on meanwhile, and the jobs of later time points, which run behind these, are not
        waited for."""
        future: Future = Future()
        runners = [runner for _, runner in getattr(self, "_job_runners", []) if runner is not None]
        over = getattr(self, "_jobs_over", None)
        try:
            marks = [(runner, runner.jobs_dispatched()) for runner in runners]
            if over is None or over.is_set() or all(runner.finished_up_to(mark) for runner, mark in marks):
                future.set_result(self._all_saved(marks))
                return future
        except Exception:
            self._log.exception("Could not tell whether the images are saved; not waiting for them.")
            future.set_result(False)
            return future

        def wait() -> None:
            saved = False
            try:
                while not over.wait(self.IMAGE_SAVE_POLL_S):
                    if all(runner.finished_up_to(mark) for runner, mark in marks):
                        break
                saved = self._all_saved(marks)
            except Exception:
                self._log.exception("Waiting for the images to be saved failed.")
            finally:
                future.set_result(saved)  # what waits for it (a .done) is written here, on this thread

        thread = threading.Thread(target=wait, name="ImagesSaved", daemon=True)
        self._image_save_waits.append(thread)
        thread.start()
        return future

    def all_images_saved(self) -> Future:
        """A future that is done when the acquisition's last image is saved and its job runners have ended
        (they close the files they write), and every future of :meth:`_images_saved` is done with what waited
        for it. False when some of its images never will be saved, or a job runner did not exit normally.
        For the .done of the acquisition's folder; asked when the acquisition is over."""
        future = getattr(self, "_all_images_saved", None)
        if future is None:
            future = Future()
            future.set_result(True)
        elif not getattr(self, "_image_saving_concluding", True):
            # The acquisition ended without getting to its job runners (its teardown failed before): they are
            # not waited for, and what they have not saved by now counts as not saved.
            self._conclude_image_saving([])
        return future

    def _conclude_image_saving(self, shutdown_threads: List[threading.Thread]) -> None:
        """Complete :meth:`all_images_saved` when the job runners have ended. Not waited for here."""
        self._image_saving_concluding = True
        future, over = self._all_images_saved, self._jobs_over
        waits = self._image_save_waits
        runners = [runner for _, runner in self._job_runners if runner is not None]

        def conclude() -> None:
            saved = False
            try:
                deadline = time.monotonic() + self.ALL_IMAGES_SAVED_TIMEOUT_S
                for thread in shutdown_threads:
                    thread.join(max(0.0, deadline - time.monotonic()))
                over.set()
                for thread in list(waits):  # the time points' .done files are written before the acquisition's
                    thread.join(max(0.0, deadline - time.monotonic()))
                saved = self._all_saved([(runner, runner.jobs_dispatched()) for runner in runners])
                # A runner closes its files while it exits (a Zarr FOV is marked complete then). One that is
                # still running, or was terminated because it did not exit in time, may have left them
                # incomplete though all its jobs have run. Asked only of runners that were told to shut down:
                # with none, the acquisition broke off before it got to them.
                unfinished = [runner for runner in runners if runner.exitcode != 0] if shutdown_threads else []
                if unfinished:
                    states = ["still running" if r.exitcode is None else f"exit code {r.exitcode}" for r in unfinished]
                    self._log.error(
                        f"{len(unfinished)} job runner(s) did not exit normally ({', '.join(states)}): the "
                        f"acquisition's last files may be incomplete, and it does not count as saved."
                    )
                    saved = False
            except Exception:
                self._log.exception("Could not tell whether the acquisition's images are saved.")
            finally:
                over.set()
                if not future.done():
                    future.set_result(saved)

        threading.Thread(target=conclude, name="AllImagesSaved", daemon=True).start()

    def _finish_jobs(self, timeout_s=10):
        shutdown_threads: List[threading.Thread] = []
        try:
            self._finish_jobs_and_shut_down(timeout_s, shutdown_threads)
        finally:
            if getattr(self, "_all_images_saved", None) is not None:
                self._conclude_image_saving(shutdown_threads)

    def _finish_jobs_and_shut_down(self, timeout_s, shutdown_threads: List[threading.Thread]) -> None:
        # Drain and summarize all currently available job results before waiting for completion
        self._summarize_runner_outputs(drain_all=True)

        active_runners = [
            (job_class, job_runner) for job_class, job_runner in self._job_runners if job_runner is not None
        ]

        self._log.info(f"Waiting for jobs to finish on {len(active_runners)} job runners before shutting them down...")

        def still_saving():
            # A runner whose process has ended saves nothing more: it is not waited for.
            return [
                (job_class, job_runner)
                for job_class, job_runner in active_runners
                if job_runner.has_pending() and not isinstance(job_runner.exitcode, int)
            ]

        def abandon(runners, why: str) -> None:
            for job_class, job_runner in runners:
                self._log.error(f"{why} Pending jobs for {job_class.__name__} abandoned!!!")
                job_runner.kill()

        # Wait for the pending jobs of all runners. For as long as it takes while the acquisition was not
        # stopped: on a slow disk, or one that refuses the saves for a while, the last images are saved late,
        # and a wait that ends before them loses them. A stopped acquisition waits timeout_s (stopping it is
        # the way to give up on a save that keeps failing), and so does one that broke off with an error.
        where = "at its end, for its last images"
        stop_deadline = None
        while still_saving():
            if self.abort_requested_fn() or getattr(self, "_run_state_fatal", False):
                if stop_deadline is None:
                    stop_deadline = time.time() + timeout_s
                    self._show_saving_held(None, stopped=True)
                if time.time() > stop_deadline:
                    abandon(still_saving(), f"Timed out after {timeout_s} [s] waiting for jobs to finish.")
                    break
            else:
                never_arrived = []
                for job_class, job_runner in still_saving():
                    status = job_runner.save_status()
                    if (
                        isinstance(status, SaveStatus)
                        and status.state == "idle"
                        and status.no_progress_s > control._def.SAVE_NO_PROGRESS_AFTER_S
                    ):
                        never_arrived.append((job_class, job_runner))
                if never_arrived:
                    abandon(never_arrived, "A job was dispatched and never reached its job runner.")
                else:
                    self._show_saving_held(self._saving_held_now(where))
                    self._run_state_beat()
            # Process any available results while waiting
            self._summarize_runner_outputs(drain_all=True)
            time.sleep(0.1)
        self._show_saving_held(None, stopped=bool(self.abort_requested_fn()))

        # Drain results before shutdown
        self._summarize_runner_outputs(drain_all=True)

        # Shut down all job runners in parallel, and wait for them. The save process of a Zarr run marks each FOV
        # complete while it exits, so the run is not finished before that; reporting it earlier let a quick close
        # of the application terminate the process with FOVs still unmarked. All jobs are done and their results
        # drained by now, so a runner normally exits at once. The threads are daemons so that one that never
        # returns cannot keep the application alive.
        log = self._log  # Capture for closure

        def shutdown_runner(job_runner, timeout):
            try:
                job_runner.shutdown(timeout)
            except Exception as e:
                log.error(f"Error shutting down job runner: {e}")

        self._log.info("Shutting down job runners...")
        runner_threads = []
        for job_class, job_runner in active_runners:
            t = threading.Thread(target=shutdown_runner, args=(job_runner, self.RUNNER_SHUTDOWN_TIMEOUT_S), daemon=True)
            shutdown_threads.append(t)  # the caller's list: the acquisition's .done waits for these too
            t.start()
            runner_threads.append((job_class, t))
        # shutdown() terminates a process that has not exited after its timeout; the margin is for that.
        give_up_time = time.time() + self.RUNNER_SHUTDOWN_TIMEOUT_S + 5
        for job_class, t in runner_threads:
            t.join(max(give_up_time - time.time(), 0))
            if t.is_alive():
                self._log.error(
                    f"The {job_class.__name__} job runner did not shut down within "
                    f"{self.RUNNER_SHUTDOWN_TIMEOUT_S + 5:.0f} s. Ending the acquisition without it; "
                    f"its last files may be incomplete."
                )

        # Final drain of all output queues (should be empty, but check anyway)
        self._summarize_runner_outputs(drain_all=True)

        # Release backpressure resources now that all jobs are complete
        try:
            self._backpressure.close()
        except Exception as e:
            self._log.error(f"Error closing backpressure controller: {e}")

    def wait_till_operation_is_completed(self):
        self.microcontroller.wait_till_operation_is_completed()

    def run_single_time_point(self):
        try:
            start = time.time()
            self._timepoint_start_time = start
            self._timepoint_image_count = 0
            self._timepoint_fov_count = 0
            # Counted from 1. Set together with the counts above: self.time_point moves on to the next time
            # point while the worker still waits for it, and the counts are then still those of this one.
            self._timepoint_number = self.time_point + 1
            self._laser_af_successes = 0
            self._laser_af_failures = 0
            self._laser_af_per_stack_successes = 0
            self._laser_af_per_stack_failures = 0
            self.microcontroller.enable_joystick(False)

            self._log.debug("multipoint acquisition - time point " + str(self.time_point + 1))

            # for each time point, create a new folder
            current_path = os.path.join(self.experiment_path, f"{self.time_point:0{FILE_ID_PADDING}}")

            def create_folders() -> None:
                if self.experiment_path:
                    utils.ensure_directory_exists(str(self.experiment_path))
                utils.ensure_directory_exists(str(current_path))

            if not self._write_holding("the time point's folder", current_path, create_folders):
                # Stopped while the disk refused it. A write was given up: nothing counts as complete.
                self._output_incomplete = True
                return

            # create a dataframe to save coordinates
            self.initialize_coordinates_dataframe()

            # init z parameters, z range
            self.initialize_z_stack()

            with self._timing.get_timer("run_coordinate_acquisition"):
                self.run_coordinate_acquisition(current_path)

            # finished region scan
            coordinates_path = os.path.join(current_path, "coordinates.csv")
            folder_complete = self._write_holding(
                "coordinates.csv",
                current_path,
                lambda: self.coordinates_pd.to_csv(coordinates_path, index=False, header=True),
            )

            # The last frame can still be in the camera callback. Let it finish, so that every image of this
            # time point has gone out before the time point is reported finished: the mosaic overview is
            # saved on that report.
            if self._wait_for_time_point_images() is False:
                folder_complete = False
            if not folder_complete:
                self._output_incomplete = True  # the acquisition's folder is not complete either

            # Send Slack timepoint notification via callback (allows main thread to capture screenshot)
            if self._slack_notifier is not None:
                try:
                    elapsed = time.time() - self.timestamp_acquisition_started
                    timepoint_duration = time.time() - self._timepoint_start_time
                    self._slack_notifier.record_timepoint_duration(timepoint_duration)
                    estimated_remaining = self._slack_notifier.estimate_remaining_time(self.time_point + 1, self.Nt)
                    stats = TimepointStats(
                        timepoint=self.time_point + 1,
                        total_timepoints=self.Nt,
                        elapsed_seconds=elapsed,
                        estimated_remaining_seconds=estimated_remaining,
                        images_captured=self._timepoint_image_count,
                        fovs_captured=self._timepoint_fov_count,
                        laser_af_successes=self._laser_af_successes,
                        laser_af_failures=self._laser_af_failures,
                        laser_af_failure_reasons=[],
                        laser_af_per_stack_successes=self._laser_af_per_stack_successes,
                        laser_af_per_stack_failures=self._laser_af_per_stack_failures,
                    )
                    # Use callback to allow main thread to capture screenshot before sending
                    self.callbacks.signal_slack_timepoint_notification(stats)
                except Exception as e:
                    self._log.warning(f"Failed to send Slack timepoint notification: {e}")

            # The folder's .done waits until this time point's images are saved; the acquisition does not.
            # (Without its last image handed on, or its coordinates, they do not count as saved: see above.)
            images_saved = self._images_saved()
            # Asked before the end of the time point is told, so that the .done can travel with it.
            done_file_taken = False
            try:
                done_file_taken = (
                    self.callbacks.take_timepoint_done_file(self.time_point, current_path, images_saved) is True
                )
            except Exception:
                self._log.exception("take_timepoint_done_file callback failed")
            try:
                self.callbacks.signal_timepoint_finished(self.time_point)
            except Exception:
                self._log.exception("signal_timepoint_finished callback failed")

            if not done_file_taken:
                write_done_file_when(images_saved, current_path, self._log)
            self._log.debug(f"Single time point took: {time.time() - start} [s]")
        finally:
            self.microcontroller.enable_joystick(True)

    def initialize_z_stack(self):
        # z stacking config
        if self.z_stacking_config == "FROM TOP":
            self.deltaZ = -abs(self.deltaZ)
            self.move_to_z_level(self.z_range[1])
        else:
            self.move_to_z_level(self.z_range[0])

        # A piezo range is swept by the piezo from its first plane; each FOV's stack returns it there.
        if self.piezo_z_range_um is not None:
            piezo_min_um, piezo_max_um = self.piezo_z_range_um
            self.piezo.move_to(piezo_max_um if self.z_stacking_config == "FROM TOP" else piezo_min_um)
            self._sleep(control._def.MULTIPOINT_PIEZO_DELAY_MS / 1000)

        self.z_pos = self.stage.get_pos().z_mm  # zpos at the beginning of the scan

    def initialize_coordinates_dataframe(self):
        base_columns = ["z_level", "x (mm)", "y (mm)", "z (um)", "time"]
        piezo_column = ["z_piezo (um)"] if self.use_piezo else []
        self.coordinates_pd = pd.DataFrame(columns=["region", "fov"] + base_columns + piezo_column)

    def update_coordinates_dataframe(self, region_id, z_level, pos: squid.abc.Pos, fov=None, z_piezo_um=None):
        base_data = {
            "z_level": [z_level],
            "x (mm)": [pos.x_mm],
            "y (mm)": [pos.y_mm],
            "z (um)": [pos.z_mm * 1000],
            "time": [datetime.now().strftime("%Y-%m-%d_%H-%M-%S.%f")],
        }
        piezo_data = {}
        if self.use_piezo:
            piezo_data = {"z_piezo (um)": [self.z_piezo_um if z_piezo_um is None else z_piezo_um]}

        new_row = pd.DataFrame({"region": [region_id], "fov": [fov], **base_data, **piezo_data})

        self.coordinates_pd = pd.concat([self.coordinates_pd, new_row], ignore_index=True)

    # The stage's reply was lost or unreadable (in the Prior driver: the '$,S' status polled during a move, or the
    # position 'P' read once it stopped): SquidReplyTimeout when no readable reply came within the driver's timeout,
    # ValueError from a reply that could not be parsed. The moves are to absolute targets, so making them again goes
    # to the same place. Not retried: a plain SquidTimeout (wait_for_idle: the stage is still busy, stuck or moving),
    # a plain TimeoutError (the microcontroller's move may still be running), CommandAborted, StageMotionRefused, an
    # error the controller reported (a limit), and anything else.
    _RETRIABLE_FOV_MOVE_ERRORS = (SquidReplyTimeout, ValueError)
    # How often a retry asks the stage whether it stopped (MULTIPOINT_FOV_MOVE_RETRY_STOP_WAIT_S)
    _FOV_MOVE_RETRY_STOP_POLL_S = 0.05

    def move_to_coordinate(self, coordinate_mm, region_id, fov) -> bool:
        """Move to a FOV, making the move again after a lost stage reply (MULTIPOINT_FOV_MOVE_RETRIES times).

        A lost reply can come while the move is still running, so a retry first needs the stage to report afresh
        that it stopped; a stage still moving, or one whose state cannot be read, is not commanded again.

        Returns True once at the FOV, False if an abort came while a failed move waited to be made again: the move
        error is then not raised, so the run ends as the abort it is. With retries off, a failed move always raises."""
        retries = max(0, int(control._def.MULTIPOINT_FOV_MOVE_RETRIES))
        attempt = 0
        while True:
            try:
                self._move_to_coordinate_once(coordinate_mm, region_id, fov)
                return True
            except self._RETRIABLE_FOV_MOVE_ERRORS as e:
                if retries and self.abort_requested_fn():
                    return self._fov_move_given_up_on_abort(region_id, fov, e)
                if attempt >= retries:
                    raise
                attempt += 1
                self._sleep(control._def.MULTIPOINT_FOV_MOVE_RETRY_DELAY_S)
                if self.abort_requested_fn():
                    return self._fov_move_given_up_on_abort(region_id, fov, e)
                stop_wait_s = control._def.MULTIPOINT_FOV_MOVE_RETRY_STOP_WAIT_S
                stopped = self._stage_reports_stopped_within(stop_wait_s)
                # An abort that came during the wait ends the run, also when the stage reports it stopped.
                if self.abort_requested_fn():
                    return self._fov_move_given_up_on_abort(region_id, fov, e)
                if not stopped:
                    self._log.error(
                        f"Move to region {region_id} fov {fov} failed ({type(e).__name__}: {e}) and the stage did "
                        f"not report it stopped within {stop_wait_s} s: not moving it again"
                    )
                    raise
                self._log.warning(
                    f"Move to region {region_id} fov {fov} failed ({type(e).__name__}: {e}); the stage reports "
                    f"stopped, moving again (retry {attempt} of {retries})"
                )

    def _fov_move_given_up_on_abort(self, region_id, fov, error: Exception) -> bool:
        self._log.warning(
            f"Move to region {region_id} fov {fov} failed ({type(error).__name__}: {error}); not moving again: the "
            "acquisition was aborted"
        )
        return False

    def _stage_reports_stopped_within(self, timeout_s: float) -> bool:
        """True once the stage reports afresh that it stopped (AbstractStage.reports_stopped); False if it has not
        within timeout_s. An abort ends the wait early (False); the caller decides what the abort means."""
        deadline = time.monotonic() + timeout_s
        while not self.stage.reports_stopped():
            if time.monotonic() >= deadline or self.abort_requested_fn():
                return False
            self._sleep(self._FOV_MOVE_RETRY_STOP_POLL_S)
        return True

    def _move_to_coordinate_once(self, coordinate_mm, region_id, fov):
        x_mm = coordinate_mm[0]
        y_mm = coordinate_mm[1]

        if self._alignment_widget is not None and self._alignment_widget.has_offset:
            x_mm, y_mm = self._alignment_widget.apply_offset(x_mm, y_mm)
            self._log.info(
                f"moving to coordinate ({x_mm:.4f}, {y_mm:.4f}) "
                f"[original: ({coordinate_mm[0]:.4f}, {coordinate_mm[1]:.4f}), offset applied]"
            )
        else:
            self._log.info(f"moving to coordinate {coordinate_mm}")

        self.stage.move_x_to(x_mm)
        self._sleep(SCAN_STABILIZATION_TIME_MS_X / 1000)

        self.stage.move_y_to(y_mm)
        self._sleep(SCAN_STABILIZATION_TIME_MS_Y / 1000)

        # check if z is included in the coordinate
        if (self.do_reflection_af or self.do_autofocus) and self.time_point > 0:
            if (region_id, fov) in self._last_time_point_z_pos:
                last_z_mm = self._last_time_point_z_pos[(region_id, fov)]
                self.move_to_z_level(last_z_mm)
                self._log.info(f"Moved to last z position {last_z_mm} [mm]")
                return
            else:
                self._log.warning(f"No last z position found for region {region_id}, fov {fov}")
        if len(coordinate_mm) == 3:
            z_mm = coordinate_mm[2]
            self.move_to_z_level(z_mm)

    def move_to_z_level(self, z_mm):
        self._log.debug("moving z")
        self.stage.move_z_to(z_mm)
        self._sleep(squid.stage.utils.z_stabilization_time_s())

    def _summarize_runner_outputs(self, drain_all: bool = False) -> SummarizeResult:
        """Process job results from output queues.

        Args:
            drain_all: If True, process ALL available results. If False, process at most one per queue.

        Returns:
            SummarizeResult with none_failed and had_results.
        """
        none_failed = True
        had_results = False
        for job_class, job_runner in self._job_runners:
            if job_runner is None:
                continue
            out_queue = job_runner.output_queue()
            if out_queue is None:
                # Queue was cleared during shutdown
                continue
            while True:
                try:
                    job_result: JobResult = out_queue.get_nowait()
                    # Summarized before the "and": after a first failure the later results were not looked at.
                    succeeded = self._summarize_job_result(job_result)
                    none_failed = none_failed and succeeded
                    had_results = True
                    if not drain_all:
                        break  # Only process one result per queue if not draining
                except queue.Empty:
                    break
                except ValueError:
                    # Queue was closed during shutdown - nothing more to drain
                    break

        return SummarizeResult(none_failed=none_failed, had_results=had_results)

    def _summarize_job_result(self, job_result: JobResult) -> bool:
        """
        Prints a summary, then returns True if the result was successful or False otherwise.
        """
        if job_result.exception is not None:
            # The save subprocess does not write to this acquisition's log files: its traceback comes with the result.
            traceback_text = job_result.exception_traceback
            details = f"\n{traceback_text.rstrip()}" if traceback_text else ""
            self._log.error(f"Error while running job {job_result.job_id}: {job_result.exception}{details}")
            self._acquisition_error_count += 1

            # Send Slack error notification
            if self._slack_notifier is not None:
                try:
                    context = {"job_id": job_result.job_id}
                    self._slack_notifier.notify_error(
                        str(job_result.exception),
                        context,
                    )
                except Exception as e:
                    self._log.warning(f"Failed to send Slack error notification: {e}")
            return False
        else:
            self._log.info(f"Got result for job {job_result.job_id}, it completed!")
            # Handle ZarrWriteResult - notify viewer that frame is written
            if isinstance(job_result.result, ZarrWriteResult):
                r = job_result.result
                self.callbacks.signal_zarr_frame_written(r.fov, r.time_point, r.z_index, r.channel_name, r.region_idx)
            return True

    def _create_job(self, job_class: Type[Job], info: CaptureInfo, image: np.ndarray) -> Optional[Job]:
        """Create a job instance for the given job class.

        Returns None if the job should be skipped.
        """
        return job_class(
            capture_info=info, capture_image=JobImage(image_array=image), save_settings=self._save_settings
        )

    def _emit_plate_layout(self, image: np.ndarray) -> None:
        """Emit plate_view_init for the unified mosaic widget on the first image.

        A well's slot covers the largest well scan, full tiles included (the widget does not crop
        overlap; adjacent tiles simply overlap). The size goes out in mm: the widget turns it into
        pixels at the pixel size it renders at, which is exactly the target, and adds its own margin.

        Only fires on plate-based scans, only once per run.
        """
        if self._plate_layout_emitted or not self._is_plate_based_scan:
            return
        if self._overlap_pixels is None:
            self._calculate_overlap_pixels(image)

        height, width = image.shape[:2]
        pixel_size_um = self._pixel_size_um or 1.0
        target_um = float(control._def.MOSAIC_VIEW_TARGET_PIXEL_SIZE_UM)

        tile_w_mm = width * pixel_size_um / 1000.0
        tile_h_mm = height * pixel_size_um / 1000.0

        well_extent_x_mm = tile_w_mm
        well_extent_y_mm = tile_h_mm
        for coords in self.scan_region_fov_coords_mm.values():
            if not coords:
                continue
            x_coords = [c[0] for c in coords]
            y_coords = [c[1] for c in coords]
            well_extent_x_mm = max(well_extent_x_mm, max(x_coords) - min(x_coords) + tile_w_mm)
            well_extent_y_mm = max(well_extent_y_mm, max(y_coords) - min(y_coords) + tile_h_mm)

        well_slot_w = int(math.ceil(well_extent_x_mm * 1000.0 / target_um))
        well_slot_h = int(math.ceil(well_extent_y_mm * 1000.0 / target_um))

        fov_grid_shape: Tuple[int, int] = (1, 1)
        for coords in self.scan_region_fov_coords_mm.values():
            if not coords:
                continue
            x_positions = {round(c[0], 4) for c in coords}
            y_positions = {round(c[1], 4) for c in coords}
            fov_grid_shape = (len(y_positions), len(x_positions))
            break

        well_ids = [name for name, coords in self.scan_region_fov_coords_mm.items() if coords]
        self.callbacks.signal_plate_view_init(
            PlateViewInit(
                num_rows=self._plate_num_rows,
                num_cols=self._plate_num_cols,
                well_slot_shape=(well_slot_h, well_slot_w),
                fov_grid_shape=fov_grid_shape,
                well_ids=well_ids,
                well_slot_size_mm=(well_extent_y_mm, well_extent_x_mm),
                well_spacing_mm=getattr(self, "_plate_well_spacing_mm", None),
            )
        )
        self._plate_layout_emitted = True
        self._log.info(
            f"Emitted plate layout: {self._plate_num_rows}x{self._plate_num_cols} wells, "
            f"slot shape ({well_slot_h}, {well_slot_w}) px @ {target_um:.3f}µm/px, "
            f"well extent ({well_extent_x_mm:.2f}x{well_extent_y_mm:.2f} mm)"
        )

    def _calculate_overlap_pixels(self, image: np.ndarray) -> None:
        """Calculate overlap pixels based on acquisition parameters."""
        height, width = image.shape[:2]
        pixel_size_um = self._pixel_size_um or 1.0

        # Find step size from FOV coordinates by grouping FOVs into rows
        dx_mm = 0.0
        dy_mm = 0.0

        try:
            for coords in self.scan_region_fov_coords_mm.values():
                if len(coords) < 2:
                    continue

                # Group FOVs by Y coordinate to find rows
                # Rounding to 4 decimal places (0.1 µm precision) assumes stage positioning
                # is accurate to within 0.1 µm, which is typical for microscope stages.
                rows: Dict[float, List[float]] = {}
                for coord in coords:
                    x, y = coord[0], coord[1]
                    y_key = round(y, 4)
                    if y_key not in rows:
                        rows[y_key] = []
                    rows[y_key].append(x)

                # Find X step from first row with 2+ FOVs
                for y_key in sorted(rows.keys()):
                    x_coords = rows[y_key]
                    if len(x_coords) >= 2:
                        x_sorted = sorted(x_coords)
                        dx_mm = x_sorted[1] - x_sorted[0]
                        break

                # Find Y step from two adjacent rows
                y_keys = sorted(rows.keys())
                if len(y_keys) >= 2:
                    dy_mm = y_keys[1] - y_keys[0]

                if dx_mm > 0 or dy_mm > 0:
                    break
        except Exception as e:
            self._log.warning(f"Could not calculate step size from coordinates: {e}")
            dx_mm = 0
            dy_mm = 0

        # If only one direction has steps, assume same step in both directions (square grid)
        if dx_mm > 0 and dy_mm == 0:
            dy_mm = dx_mm
        elif dy_mm > 0 and dx_mm == 0:
            dx_mm = dy_mm

        if dx_mm == 0 and dy_mm == 0:
            # No overlap or single FOV per well - don't crop anything
            self._overlap_pixels = (0, 0, 0, 0)
            self._log.info("Single FOV per well or cannot determine step size, no overlap cropping")
        else:
            self._overlap_pixels = calculate_overlap_pixels(width, height, dx_mm, dy_mm, pixel_size_um)
            self._log.info(f"Calculated overlap pixels: {self._overlap_pixels} (dx={dx_mm}mm, dy={dy_mm}mm)")

    def run_coordinate_acquisition(self, current_path):
        n_regions = len(self.scan_region_coords_mm)

        for region_index, (region_id, coordinates) in enumerate(self.scan_region_fov_coords_mm.items()):
            self.callbacks.signal_overall_progress(
                OverallProgressUpdate(
                    current_region=region_index + 1,
                    total_regions=n_regions,
                    current_timepoint=self.time_point,
                    total_timepoints=self.Nt,
                )
            )
            self.num_fovs = len(coordinates)
            self.total_scans = self.num_fovs * self.NZ * len(self.selected_configurations)

            for fov, coordinate_mm in enumerate(coordinates):
                # A save that the disk refuses is made again until it goes through; wait here for it.
                self._wait_while_saving_is_held()
                if self.abort_requested_fn():  # stopped during the wait, or a job runner ended
                    self.handle_acquisition_abort(current_path)
                    return

                # Just so the job result queues don't get too big, check and print a summary of intermediate results here
                with self._timing.get_timer("job result summaries"):
                    result = self._summarize_runner_outputs()
                    if not result.none_failed and self._abort_on_failed_job:
                        self._log.error("Some jobs failed, aborting acquisition because abort_on_failed_job=True")
                        self._abort_due_to_error()
                        return

                with self._timing.get_timer("move_to_coordinate"):
                    at_fov = self.move_to_coordinate(coordinate_mm, region_id, fov)
                if not at_fov:  # aborted while a failed move waited to be made again
                    self.handle_acquisition_abort(current_path)
                    return
                with self._timing.get_timer("acquire_at_position"):
                    self.acquire_at_position(region_id, current_path, fov)

                if self.abort_requested_fn():
                    self.handle_acquisition_abort(current_path)
                    return

    def acquire_at_position(self, region_id, current_path, fov):
        self._applied_config = None
        af_succeeded = self.perform_autofocus(region_id, fov)
        if not af_succeeded:
            stage_z_mm = self.stage.get_pos().z_mm
            if self.piezo is None:
                current_z = f"z={stage_z_mm} [mm]"
            else:
                # The laser AF focuses with the piezo whenever the scope has one, so the stage z alone (0 on a
                # stage with no z) does not say where this FOV is imaged. piezo.position is the tracked value,
                # not a hardware read; the worker's z_piezo_um is stale here (re-read below) or not yet set.
                current_z = f"piezo z={self.piezo.position:.2f} [um], stage z={stage_z_mm} [mm]"
            self._log.error(
                f"Autofocus failed in acquire_at_position.  Continuing to acquire anyway using the current z position ({current_z})"
            )

        if self.use_piezo:
            # Re-read the piezo: laser AF moves it directly, bypassing this cache, and the
            # From Center move below and every stack step start from the cached value.
            self.z_piezo_um = self.piezo.position

        if (self.do_reflection_af or self.do_autofocus) and self.Nt > 1:
            # Where the stage comes back to for this FOV at the next time point, and where that time point's
            # autofocus starts from: the FOV's focus. Read before the stack is prepared - a From Center stage
            # stack goes half a stack down from here, and a FOV whose autofocus is skipped or fails at the next
            # time point is imaged from this z as it is.
            self._last_time_point_z_pos[(region_id, fov)] = self.stage.get_pos().z_mm

        if self.NZ > 1:
            self.prepare_z_stack()

        if self.z_stack_order == "Z FIRST" and self.NZ > 1:
            z_steps_taken = self._acquire_z_first(region_id, current_path, fov, af_succeeded)
        else:
            z_steps_taken = self._acquire_channel_first(region_id, current_path, fov, af_succeeded)

        if self.NZ > 1:
            # Undo only the steps actually taken: an abort leaves the loop before the last plane.
            self.move_z_back_after_stack(z_steps_taken)

        # A finished FOV, for progress and the Slack notification stats. A FOV during which the run was
        # aborted is not finished: the stack loops leave before its last plane.
        if not self.abort_requested_fn():
            self._timepoint_fov_count += 1

    def _acquire_channel_first(self, region_id, current_path, fov, af_succeeded) -> int:
        """At each z level, acquire every selected channel before stepping to the next z level.

        Returns the number of z steps taken (fewer than NZ - 1 after an abort).
        """
        n_configs = len(self.selected_configurations)
        z_steps_taken = 0
        for z_level in range(self.NZ):
            file_ID = f"{region_id}_{fov:0{FILE_ID_PADDING}}_{z_level:0{FILE_ID_PADDING}}"
            acquire_pos = self._begin_z_level(region_id, current_path, fov, z_level, file_ID)

            # iterate through selected modes
            try:
                for config_idx, config in enumerate(self.selected_configurations):
                    if self.abort_requested_fn():
                        break
                    self._apply_channel_z_offset(config, af_succeeded)
                    current_image = fov * self.NZ * n_configs + z_level * n_configs + config_idx + 1
                    self._acquire_channel_image(
                        config, config_idx, file_ID, current_path, z_level, region_id, fov, current_image
                    )
            finally:
                self._reset_channel_z_offset()

            self._finish_z_level(region_id, fov, z_level, acquire_pos)

            # On an abort, stop here: the caller (run_coordinate_acquisition) handles it once. Carrying on
            # would still try every remaining z level and channel, each waiting out its frame timeout.
            if self.abort_requested_fn():
                break

            # update FOV counter
            self.af_fov_count = self.af_fov_count + 1

            if z_level < self.NZ - 1:
                self.move_z_for_stack()
                z_steps_taken += 1
        return z_steps_taken

    def _acquire_z_first(self, region_id, current_path, fov, af_succeeded) -> int:
        """For each selected channel, acquire the whole z stack before switching to the next channel.

        Per-z bookkeeping (coordinates.csv row, FOV signal, AF counter) happens during the first
        channel's pass only. Positions are recorded without the channel z-offset, matching the
        channel-first order. Returns the number of z steps above the first plane where it stopped
        (NZ - 1 unless aborted), so move_z_back_after_stack() applies unchanged.
        """
        n_configs = len(self.selected_configurations)
        z_steps_taken = 0
        try:
            for config_idx, config in enumerate(self.selected_configurations):
                if self.abort_requested_fn():
                    break
                if config_idx > 0:
                    re_anchor = self.laser_af_per_stack and self.do_reflection_af
                    self._move_z_to_stack_start(stack_start, before_laser_af=re_anchor)
                    z_steps_taken = 0
                    if re_anchor:
                        if self.abort_requested_fn():
                            break
                        af_succeeded = self._re_anchor_before_stack(config, region_id, fov, af_succeeded)
                self._apply_channel_z_offset(config, af_succeeded)
                # Where this channel's stack starts (piezo um or stage mm), offset included.
                stack_start = self.z_piezo_um if self.use_piezo else self.stage.get_pos().z_mm
                first_pass = config_idx == 0
                for z_level in range(self.NZ):
                    if self.abort_requested_fn():
                        break
                    file_ID = f"{region_id}_{fov:0{FILE_ID_PADDING}}_{z_level:0{FILE_ID_PADDING}}"
                    if first_pass:
                        # Record the un-offset position (stage z, or piezo for piezo stacks).
                        offset_um = self._current_z_offset_um
                        acquire_pos = self.stage.get_pos()
                        z_piezo_um = None
                        if self.use_piezo:
                            z_piezo_um = self.z_piezo_um - offset_um
                        else:
                            acquire_pos = acquire_pos.model_copy(update={"z_mm": acquire_pos.z_mm - offset_um / 1000})
                        self._begin_z_level(region_id, current_path, fov, z_level, file_ID, acquire_pos)

                    current_image = fov * self.NZ * n_configs + config_idx * self.NZ + z_level + 1
                    self._acquire_channel_image(
                        config, config_idx, file_ID, current_path, z_level, region_id, fov, current_image
                    )

                    if first_pass:
                        self._finish_z_level(region_id, fov, z_level, acquire_pos, z_piezo_um)
                        if not self.abort_requested_fn():
                            self.af_fov_count = self.af_fov_count + 1

                    if z_level < self.NZ - 1 and not self.abort_requested_fn():
                        self.move_z_for_stack()
                        z_steps_taken += 1
        finally:
            self._reset_channel_z_offset()
        return z_steps_taken

    def _begin_z_level(self, region_id, current_path, fov, z_level, file_ID, acquire_pos=None):
        if acquire_pos is None:
            acquire_pos = self.stage.get_pos()
        metadata = {"x": acquire_pos.x_mm, "y": acquire_pos.y_mm, "z": acquire_pos.z_mm}
        self._log.info(f"Acquiring image: ID={file_ID}, Metadata={metadata}")

        # laser af characterization mode
        if self.laser_auto_focus_controller and self.laser_auto_focus_controller.characterization_mode:
            image = self.laser_auto_focus_controller.get_image()
            if image is None:
                # get_image() has logged why. The image is diagnostic: the z level is acquired without it.
                self._log.warning(f"Laser AF characterization: no focus-camera frame for {file_ID}, no image saved.")
            else:
                saving_path = os.path.join(current_path, file_ID + "_laser af camera" + ".bmp")
                iio.imwrite(saving_path, image)

        return acquire_pos

    def _finish_z_level(self, region_id, fov, z_level, acquire_pos, z_piezo_um=None):
        # updates coordinates df
        self.update_coordinates_dataframe(region_id, z_level, acquire_pos, fov, z_piezo_um=z_piezo_um)
        self.callbacks.signal_current_fov(acquire_pos.x_mm, acquire_pos.y_mm)

    def _acquire_channel_image(self, config, config_idx, file_ID, current_path, z_level, region_id, fov, current_image):
        with self._timing.get_timer("acquire_camera_image"):
            # TODO(imo): This really should not look for a string in a user configurable name.  We
            # need some proper flag on the config to signal this instead...
            if "RGB" in config.name:
                self.acquire_rgb_image(config, file_ID, current_path, z_level, region_id, fov)
            else:
                self.acquire_camera_image(
                    config,
                    file_ID,
                    current_path,
                    z_level,
                    region_id=region_id,
                    fov=fov,
                    config_idx=config_idx,
                )

        self.callbacks.signal_region_progress(
            RegionProgressUpdate(current_fov=current_image, region_fovs=self.total_scans)
        )

    def _select_config(self, config: AcquisitionChannel):
        self.callbacks.signal_current_configuration(config)
        self.liveController.set_microscope_mode(config)
        self.wait_till_operation_is_completed()
        self._applied_config = config.model_copy(deep=True)

    def _config_already_applied(self, config: AcquisitionChannel) -> bool:
        # Compared by value against the copy, so a channel edited since it was applied is applied again.
        return (
            self._applied_config is not None
            and config == self._applied_config
            and self.liveController.currentConfiguration == config
        )

    def _scan_unit_triggers_camera(self) -> bool:
        # With an NL5/AION and NL5_USE_DOUT, camera.send_trigger() runs one confocal scan and returns once the
        # unit has triggered the camera (see microscope.py's acquisition_camera_hw_trigger_fn).
        return self.microscope.addons.nl5 is not None and control._def.NL5_USE_DOUT

    def perform_autofocus(self, region_id, fov):
        if not self.do_reflection_af:
            # contrast-based AF; perform AF only if when not taking z stack or doing z stack from center
            if (
                ((self.NZ == 1) or self.z_stacking_config == "FROM CENTER")
                and (self.do_autofocus)
                and (self.af_fov_count % Acquisition.NUMBER_OF_FOVS_PER_AF == 0)
            ):
                configuration_name_AF = self._autofocus_channel_name
                config_AF = self.liveController.get_channel_by_name(
                    self.objectiveStore.current_objective, configuration_name_AF
                )
                self._select_config(config_AF)
                if (
                    self.af_fov_count % Acquisition.NUMBER_OF_FOVS_PER_AF == 0
                ) or self.autofocusController.use_focus_map:
                    self.autofocusController.autofocus()
                    self.autofocusController.wait_till_autofocus_has_completed()
        else:
            self._log.info("laser reflection af")
            record = self._laser_af_record_start()
            af_succeeded = self._laser_af_anchor(region_id, fov, restore_on_failure=False)
            self._laser_af_record_add(record, region_id, fov, af_succeeded)
            if not af_succeeded:
                self._laser_af_failures += 1
                return False
            self._laser_af_successes += 1
        return True

    def _close_laser_af_record(self) -> None:
        """Close laser_af.csv and write laser_af_summary.json (and its lines in the log). Never raises."""
        if self._laser_af_record is None:
            return
        try:
            self._laser_af_record.close()
        except Exception:
            self._log.exception("Could not summarize the laser AF record")

    def _laser_af_z_um(self) -> float:
        """The focus height for the laser AF record: stage z, plus the piezo when laser AF moves the piezo (um)."""
        piezo = getattr(self.laser_auto_focus_controller, "piezo", None)
        return self.stage.get_pos().z_mm * 1000 + (piezo.position if piezo is not None else 0.0)

    def _laser_af_record_start(self) -> Optional[Tuple[float, float]]:
        """(start time, z before) of a laser AF call to record, or None when there is no record."""
        if self._laser_af_record is None:
            return None
        try:
            return time.time(), self._laser_af_z_um()
        except Exception:
            self._log.exception("laser AF record: could not read z before the AF")
            return time.time(), math.nan

    def _laser_af_record_add(self, record, region_id, fov, ok, channel_name=None) -> None:
        """One row of laser_af.csv for the laser AF call that _laser_af_record_start() began. Never raises."""
        if record is None:
            return
        start_time, z_before_um = record
        try:
            laser_af = self.laser_auto_focus_controller
            pos = self.stage.get_pos()
            row = {
                "time": round(start_time, 3),
                "time_point": self.time_point,
                "region": region_id,
                "fov": fov,
                "channel": channel_name or "",
                "x_mm": round(pos.x_mm, 4),
                "y_mm": round(pos.y_mm, 4),
                "z_before_um": round(z_before_um, 3),
                "z_after_um": round(self._laser_af_z_um(), 3),
                "displacement_um": round(float(laser_af.last_displacement_um), 3),
                "z_search": getattr(laser_af, "last_search", ""),
                "z_search_found_um": round(float(getattr(laser_af, "last_search_found_z_um", math.nan)), 3),
                "correlation": round(float(laser_af.last_correlation), 4),
                "ok": bool(ok),
                "target_um": self.region_laser_af_offsets.get(region_id, 0.0),
                "af_time_s": round(time.time() - start_time, 3),
            }
            self._laser_af_record.add(row, laser_af.last_frame)  # None when this call read no frame
        except Exception:
            self._log.exception(f"laser AF record: could not record region '{region_id}' FOV {fov}")

    def _laser_af_anchor(self, region_id, fov, *, restore_on_failure: bool, channel_name=None) -> bool:
        """Closed-loop laser AF to the reference plane, then the region's open-loop offset. True on success.

        move_to_target reports soft failures (no reference, NaN displacement, displacement out of range,
        cross-correlation mismatch) via its return value, NOT by raising; a correction past the piezo's
        travel raises from piezo.move_to. Either way the caller must treat the FOV as unanchored, or the
        per-channel z-offset gate would apply offsets from an unanchored z.

        Z is not reliably unchanged on failure: move_to_target can succeed and leave Z at the reference
        plane before the region offset raises. With restore_on_failure (the per-stack re-AF) the absolute
        pre-AF Z is restored (an exception from that restore propagates: run() treats it as fatal) and the
        piezo cache is re-read on every outcome, since the laser AF controller moves the piezo directly
        (its _move_z). The per-FOV caller re-reads the cache itself in acquire_at_position.
        """
        # The controller moves the piezo whenever the scope has one (its _move_z), whichever actuator runs
        # the stack; so the restore below must follow the controller, not use_piezo.
        af_moves_piezo = self.laser_auto_focus_controller.piezo is not None
        if restore_on_failure:
            pre_af = self.piezo.position if af_moves_piezo else self.stage.get_pos().z_mm
        try:
            target_um = self.region_laser_af_offsets.get(region_id, 0.0)
            # Anchor closed-loop at the reference (displacement 0), where spot-alignment
            # verification is valid, then apply the per-region offset as an OPEN-LOOP
            # relative move. Driving move_to_target() straight to a nonzero displacement
            # would always fail verification (its crop is fixed at x_reference) and revert.
            af_succeeded = self.laser_auto_focus_controller.move_to_target(0.0)
            if af_succeeded and target_um:
                self._log.info(f"applying per-region laser AF offset for region '{region_id}': {target_um:+.2f} µm")
                self.laser_auto_focus_controller.apply_relative_offset_um(target_um)
        except Exception as e:
            self._log.error(
                "!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!! laser AF failed !!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!",
                exc_info=e,
            )
            self._save_laser_af_diagnostic(region_id, fov, channel_name)  # best effort: never blocks the restore
            af_succeeded = False
        if restore_on_failure and not af_succeeded:
            if af_moves_piezo:
                self.piezo.move_to(pre_af)
                self._sleep(self._piezo_settle_s())
            else:
                self.stage.move_z_to(pre_af)
            # Settle as prepare_z_stack does, in both trigger modes: after a partial AF move and its
            # rollback the next exposure must not start before the actuator has settled.
            self._sleep(squid.stage.utils.z_stabilization_time_s())
        # The controller settles every piezo move it makes before the next frame (the correction before its
        # verification image, the return after a failure, the open-loop region offset): nothing is owed here.
        if restore_on_failure and self.use_piezo:
            self.z_piezo_um = self.piezo.position
        return af_succeeded

    def _save_laser_af_diagnostic(self, region_id, fov, channel_name=None) -> None:
        """Best effort: save the focus-camera image of a failed laser AF next to the time point's images.

        Named per region and FOV, plus the channel for a per-stack re-AF, so one failure never overwrites another.
        """
        image = self.laser_auto_focus_controller.image
        if image is None:
            self._log.warning(
                f"Laser AF for region '{region_id}' FOV {fov} captured no focus-camera frame before it failed: "
                "no focus-camera frame to save."
            )
            return
        try:
            file_ID = f"{region_id}_{fov:0{FILE_ID_PADDING}}"
            if channel_name:
                file_ID += "_" + channel_name.replace(" ", "_")
            file_ID += "_focus_camera.bmp"
            saving_path = os.path.join(self.base_path, self.experiment_ID, str(self.time_point), file_ID)
            iio.imwrite(saving_path, image)
        except Exception as e:
            self._log.warning(f"Could not save the laser AF focus-camera image for region '{region_id}': {e}")

    def _re_anchor_before_stack(self, config, region_id, fov, af_succeeded: bool) -> bool:
        """Z First "AF per stack": laser AF before this later channel's stack, at the stack start (the
        bottom for From Center: on an inverted microscope the reflection comes off the coverslip there).

        Returns the af_succeeded to use for this channel: True after a successful re-AF (a verified anchor,
        even if the FOV's per-FOV AF had failed), else the FOV's current value (the previous anchor stands and
        the channel offset is still applied from it).
        """
        record = self._laser_af_record_start()
        anchored = self._laser_af_anchor(region_id, fov, restore_on_failure=True, channel_name=config.name)
        self._laser_af_record_add(record, region_id, fov, anchored, config.name)
        if anchored:
            # The AF consumed the previous channel's offset: Z is at the anchored plane again.
            self._current_z_offset_um = 0.0
            self._laser_af_per_stack_successes += 1
            self._log.info(f"laser AF before '{config.name}' stack: anchored")
            # Exactly as per FOV: From Center moves down half a stack, and the stack settles before its first frame.
            self.prepare_z_stack()
            return True
        self._laser_af_per_stack_failures += 1
        self._log.error(f"laser AF before '{config.name}' stack failed; keeping the previous anchor")
        return af_succeeded

    def prepare_z_stack(self):
        # move to bottom of the z stack
        if self.z_stacking_config == "FROM CENTER":
            self._move_down_half_stack()
        self._sleep(squid.stage.utils.z_stabilization_time_s())

    def _move_down_half_stack(self):
        """From Center: from the anchored plane down to the stack bottom, with the stack's own mover."""
        if self.use_piezo:
            # The piezo takes the whole stack (centring included): on a piezo-only Z the stage
            # has no z to move, and on a stage + piezo system a stage move here was never undone.
            self.z_piezo_um -= self.deltaZ * 1000 * _z_steps_below_center(self.NZ)
            self.piezo.move_to(self.z_piezo_um)
            self._sleep(self._piezo_settle_s())
        else:
            self.stage.move_z(-self.deltaZ * _z_steps_below_center(self.NZ))
            self._sleep(squid.stage.utils.z_stabilization_time_s())

    def _move_z_for_offset(self, delta_um: float) -> float:
        """Dispatch a relative z move via piezo when use_piezo, otherwise via stage.

        Piezo moves are clamped to [0, piezo.range_um] with a warning log if the offset
        would otherwise drive the piezo out of range. Stage moves inherit backlash
        compensation from CephlaStage.move_z().

        Returns:
            The delta actually moved (may differ from requested when the piezo is clamped
            to its range).
        """
        if self.use_piezo:
            requested_piezo_um = self.z_piezo_um + delta_um
            clamped = max(0.0, min(self.piezo.range_um, requested_piezo_um))
            if clamped != requested_piezo_um:
                self._log.warning(
                    f"channel z-offset {delta_um:+.2f} µm would drive piezo out of range "
                    f"({requested_piezo_um:.2f} µm vs [0, {self.piezo.range_um}]); clamping to "
                    f"{clamped:.2f} µm"
                )
            actual_delta_um = clamped - self.z_piezo_um
            # Command the move first; only update the software cache after it succeeds,
            # otherwise an exception in move_to leaves z_piezo_um pointing at a position
            # the hardware never reached, biasing every subsequent z_stack step.
            self.piezo.move_to(clamped)
            self.z_piezo_um = clamped
            self._sleep(self._piezo_settle_s())
            self._log.info(
                f"[z-offset] moved {actual_delta_um:+.2f} µm via piezo; piezo at {self.z_piezo_um:.2f} µm, "
                f"actual stage z = {self.stage.get_pos().z_mm:.5f} mm"
            )
            return actual_delta_um
        else:
            self.stage.move_z(delta_um / 1000)
            self.wait_till_operation_is_completed()
            self._sleep(squid.stage.utils.z_stabilization_time_s())
            self._log.info(
                f"[z-offset] moved {delta_um:+.2f} µm via stage; actual z = {self.stage.get_pos().z_mm:.5f} mm"
            )
            return delta_um

    # Sub-µm tolerance for offset deltas; well below stage µ-step and piezo step resolution.
    # Prevents accumulated float-subtraction error from triggering spurious sub-nm moves.
    _Z_OFFSET_EPS_UM = 1e-4

    def _apply_channel_z_offset(self, config, af_succeeded: bool) -> None:
        """Move z by the delta needed to reach this channel's per-channel z-offset.

        No-op when laser AF is not the active AF method, when the 'Apply channel offset'
        flag is off, when reflection AF failed for this FOV (af_succeeded is False, so no
        anchor), when the channel's z_offset_um is non-finite, or when the resulting delta
        is below the move-resolution tolerance.
        """
        if not (self.apply_channel_offset and self.do_reflection_af):
            return
        if not af_succeeded:
            # Reflection AF failed for this FOV; the FOV is at an unanchored z. Applying
            # the channel offset would shift the FOV by an unintended amount relative to
            # the absent reference, so skip.
            self._log.warning(
                f"Skipping per-channel z-offset for '{config.name}' because reflection AF " f"failed for this FOV"
            )
            return
        raw_target = config.z_offset_um
        if raw_target is None:
            target_um = 0.0
        elif not math.isfinite(raw_target):
            self._log.warning(
                f"Channel '{config.name}' has non-finite z_offset_um={raw_target!r}; "
                f"treating as 0 (will reset to the un-offset baseline if a prior channel "
                f"already applied an offset)"
            )
            target_um = 0.0
        else:
            target_um = raw_target
        delta_um = target_um - self._current_z_offset_um
        if abs(delta_um) < self._Z_OFFSET_EPS_UM:
            return
        actual_delta_um = self._move_z_for_offset(delta_um)
        self._current_z_offset_um = self._current_z_offset_um + actual_delta_um

    def _reset_channel_z_offset(self) -> None:
        """Undo any remaining offset so z returns to the un-offset baseline."""
        if abs(self._current_z_offset_um) < self._Z_OFFSET_EPS_UM:
            # Snap residual FP drift to exact zero so the tracker doesn't grow over runs.
            self._current_z_offset_um = 0.0
            return
        saved = self._current_z_offset_um
        try:
            self._move_z_for_offset(-saved)
            # Only zero the tracker after the move actually succeeds; if it raised below,
            # the tracker stays at `saved` so the next reset attempt knows the outstanding
            # amount and a follow-on apply computes deltas from the right baseline.
            self._current_z_offset_um = 0.0
        except Exception:
            self._log.exception(
                f"Failed to reset channel z-offset of {saved:+.2f} µm; stage may be at "
                f"non-baseline z (tracker retained at {saved:+.2f} µm for the next reset)"
            )

    def _log_ignored_offsets(self) -> None:
        """Log the per-channel z-offset plan at acquisition start.

        Cases:
        - Non-finite offsets exist → warn separately; _apply_channel_z_offset treats
          them as 0, so they must not appear in a "will be applied" summary.
        - Gate is ON AND finite non-zero offsets exist → log they'll be applied (helps
          diagnose 'offsets not applied' reports by confirming the worker saw them).
        - Gate is OFF AND finite non-zero offsets exist → log they're being ignored,
          with the reason.
        """
        non_finite = []
        finite_non_zero = []
        for c in self.selected_configurations:
            offset = c.z_offset_um or 0.0
            if not math.isfinite(offset):
                non_finite.append(c.name)
            elif offset != 0.0:
                finite_non_zero.append((c.name, offset))
        if non_finite:
            self._log.warning(
                f"[multi-point] Channels with non-finite z_offset_um (treated as 0): [{', '.join(non_finite)}]"
            )
        if not finite_non_zero:
            return
        summary = ", ".join(f"{name}: {off:+.2f}µm" for name, off in finite_non_zero)
        if self.apply_channel_offset and self.do_reflection_af:
            self._log.info(f"[multi-point] Per-channel z-offsets will be applied: [{summary}]")
            return
        reason = "laser AF off" if not self.do_reflection_af else "'Apply channel offset' unchecked"
        self._log.info(f"[multi-point] {reason} — ignoring non-zero z-offsets on channels: [{summary}]")

    def _image_callback(self, camera_frame: CameraFrame):
        try:
            if self._ready_for_next_trigger.is_set():
                self._log.warning(
                    "Got an image in the image callback, but we didn't send a trigger.  Ignoring the image."
                )
                return

            self._image_callback_idle.clear()
            with self._timing.get_timer("_image_callback"):
                self._log.debug(f"In Image callback for frame_id={camera_frame.frame_id}")
                info = self._current_capture_info
                self._current_capture_info = None

                self._ready_for_next_trigger.set()
                if not info:
                    self._log.error("In image callback, no current capture info! Something is wrong. Aborting.")
                    self._output_incomplete = True
                    self._abort_due_to_error()
                    return

                image = camera_frame.frame
                if not camera_frame or image is None:
                    self._log.warning("image in frame callback is None. Something is really wrong, aborting!")
                    self._output_incomplete = True
                    self._abort_due_to_error()
                    return

                # Increment image counter for Slack notification stats
                self._timepoint_image_count += 1
                self.image_count += 1
                self._run_state_beat()

                with self._timing.get_timer("job creation and dispatch"):
                    # Wait for subprocess to be ready before first dispatch
                    if not self._first_job_dispatched:
                        for job_class, job_runner in self._job_runners:
                            if job_runner is not None:
                                t_wait_start = time.perf_counter()
                                if job_runner.wait_ready(timeout_s=10.0):
                                    t_wait_end = time.perf_counter()
                                    wait_ms = (t_wait_end - t_wait_start) * 1000
                                    if wait_ms > 10:  # Only log if we actually had to wait
                                        self._log.info(f"Job runner ready (waited {wait_ms:.0f}ms for subprocess)")
                                else:
                                    self._log.warning(f"Job runner for {job_class.__name__} not ready after 10s")
                        self._first_job_dispatched = True

                    for job_class, job_runner in self._job_runners:
                        try:
                            job = self._create_job(job_class, info, image)
                            dispatched = job is None or job_runner is None or job_runner.dispatch(job)
                        except Exception:
                            self._log.exception("Could not hand an image to its save job!")
                            dispatched = False
                        if not dispatched:
                            # No job runner knows of this image, so their count of what is saved does not
                            # tell that it is missing.
                            self._output_incomplete = True
                            self._log.error("Failed to dispatch multiprocessing job!")
                            self._abort_due_to_error()
                            return
                        # job is None: skipped (e.g., downsampled views disabled for this image)
                        if job is not None and job_runner is None and not self._run_job_here(job):
                            return

                height, width = image.shape[:2]
                # with self._timing.get_timer("crop_image"):
                #     image_to_display = utils.crop_image(
                #         image,
                #         round(width * self.display_resolution_scaling),
                #         round(height * self.display_resolution_scaling),
                #     )
                # Emit plate layout once on the first image so the unified mosaic
                # widget can lay out the plate grid before tiles start arriving.
                self._emit_plate_layout(image)
                with self._timing.get_timer("image_to_display*.emit"):
                    self.callbacks.signal_new_image(camera_frame, info)

        finally:
            self._image_callback_idle.set()

    def _run_job_here(self, job: Job) -> bool:
        """Run a save job in the camera callback (without multiprocessing). A save that the disk refuses is
        made again a few times; it cannot be held as a job runner holds it, because the camera's thread waits
        here. False when it failed for good: the acquisition is abandoned."""
        waits = list(control._def.SAVE_RETRY_WAITS_S)
        attempt = 0
        while True:
            attempt += 1
            try:
                check_destination(self._destination_marker)
                job.run()  # NOTE(imo): We don't have any way of people using results, so for now just ignore it.
                return True
            except Exception as error:
                again = control.core.job_processing.is_retried(error) and attempt <= len(waits)
                if again and not self.abort_requested_fn():
                    self._log.warning(f"Failed to execute job (attempt {attempt}): {error!r}; trying again")
                    time.sleep(waits[attempt - 1])
                    continue
                self._inline_job_failed = True
                self._log.exception("Failed to execute job, abandoning acquisition!")
                self._abort_due_to_error()
                return False

    def _frame_wait_timeout_s(self):
        return (self.camera.get_total_frame_time() / 1e3) + 10

    def acquire_camera_image(
        self, config, file_ID: str, current_path: str, k: int, region_id: int, fov: int, config_idx: int
    ):
        if not self._config_already_applied(config):
            self._select_config(config)

        # trigger acquisition (including turning on the illumination) and read frame
        camera_illumination_time = self.camera.get_exposure_time()
        # In HARDWARE mode with an NL5/AION (NL5_USE_DOUT), camera.send_trigger() below starts the confocal
        # scan through the camera's hardware trigger function. Do not also start one here: that second scan
        # gave every image an extra, untracked camera frame (black frames, channels mixed, aborts).
        # This is some large timeout that we use just so as to not block forever
        with self._timing.get_timer("_ready_for_next_trigger.wait"):
            if not self._ready_for_next_trigger.wait(self._frame_wait_timeout_s()):
                self._log.error("Frame callback never set _have_last_triggered_image callback! Aborting acquisition.")
                self._abort_due_to_error()
                return

        # Backpressure check AFTER previous frame dispatched, BEFORE next trigger
        # This is when we know the previous image's jobs have been dispatched (and counters incremented)
        if self._backpressure.should_throttle():
            # Without a time limit: the images taken are all in memory until they are saved, and a save that
            # the disk refuses is made again until it goes through. The wait ends when there is room, or when
            # the acquisition is stopped.
            with self._timing.get_timer("backpressure.wait_for_capacity"):
                try:
                    self._backpressure.wait_for_capacity(keep_waiting=self._keep_waiting_for_room_to_save)
                finally:
                    self._saving_wait_over()
            if self.abort_requested_fn():
                return

        # The light comes on after the waits above, which can be long, and not before them.
        if self.liveController.trigger_mode == TriggerMode.SOFTWARE:
            self.liveController.turn_on_illumination()
            self.wait_till_operation_is_completed()
            camera_illumination_time = None

        with self._timing.get_timer("get_ready_for_trigger re-check"):
            # This should be a noop - we have the frame already.  Still, check!
            while not self.camera.get_ready_for_trigger():
                self._sleep(0.001)

            self._ready_for_next_trigger.clear()
        with self._timing.get_timer("current_capture_info ="):
            # Even though the capture time will be slightly after this, we need to capture and set the capture info
            # before the trigger to be 100% sure the callback doesn't stomp on it.
            # NOTE(imo): One level up from acquire_camera_image, we have acquire_pos.  We're careful to use that as
            # much as we can, but don't use it here because we'd rather take the position as close as possible to the
            # real capture time for the image info.  Ideally we'd use this position for the caller's acquire_pos as well.
            current_capture_info = CaptureInfo(
                position=self.stage.get_pos(),
                z_index=k,
                capture_time=time.time(),
                z_piezo_um=(self.z_piezo_um if self.use_piezo else None),
                configuration=config,
                save_directory=current_path,
                file_id=file_ID,
                region_id=region_id,
                fov=fov,
                configuration_idx=config_idx,
                time_point=self.time_point,
            )
            self._current_capture_info = current_capture_info
        with self._timing.get_timer("send_trigger"):
            try:
                self.camera.send_trigger(illumination_time=camera_illumination_time)
            except ConfocalScanFailedError as e:
                # No frame will come for this image: abort now, with the reason, rather than waiting out the
                # frame timeout. Returning (not raising) keeps the z stack's cleanup, so Z still goes back.
                self._log.error(f"Aborting the acquisition: {e}")
                self._current_capture_info = None
                self._ready_for_next_trigger.set()
                self._abort_due_to_error()
                return

        with self._timing.get_timer("exposure_time_done_sleep_hw or wait_for_image_sw"):
            if self.liveController.trigger_mode == TriggerMode.HARDWARE and self._scan_unit_triggers_camera():
                # send_trigger() above already blocked through the confocal scan, so sleeping a full frame time
                # from here on ended long after the frame had arrived (AION: ~40 ms per image). The frame arriving
                # proves its exposure has ended; waiting at most a frame time keeps the old upper bound when it
                # doesn't come (a dropped trigger is still caught by the next image's _ready_for_next_trigger wait).
                self._ready_for_next_trigger.wait(self.camera.get_total_frame_time() / 1e3)
            elif self.liveController.trigger_mode == TriggerMode.HARDWARE:
                exposure_done_time = time.time() + self.camera.get_total_frame_time() / 1e3
                # Even though we can do overlapping triggers, we want to make sure that we don't move before our exposure
                # is done.  So we still need to at least sleep for the total frame time corresponding to this exposure.
                self._sleep(max(0.0, exposure_done_time - time.time()))
            else:
                # In SW trigger mode (or anything not HARDWARE mode), there's indeterminism in the trigger timing.
                # To overcome this, just wait until the frame for this capture actually comes into the image
                # callback.  That way we know we have it.  This also helps by making sure the illumination for this
                # frame is on from before the trigger until after we get the frame (which guarantees it will be on
                # for the full exposure).
                #
                # If we wait for longer than 5x the exposure + 2 seconds, abort the acquisition because something is
                # wrong.
                non_hw_frame_timeout = 5 * self.camera.get_total_frame_time() / 1e3 + 2
                if not self._ready_for_next_trigger.wait(non_hw_frame_timeout):
                    self._log.error("Timed out waiting {non_hw_frame_timeout} [s] for a frame, aborting acquisition.")
                    self._abort_due_to_error()
                    # Let this fall through so we still turn off illumination.  Let the caller actually break out
                    # of the acquisition.

        # turn off the illumination if using software trigger
        if self.liveController.trigger_mode == TriggerMode.SOFTWARE:
            self.liveController.turn_off_illumination()

    def _piezo_settle_s(self, *, before_laser_af: bool = False) -> float:
        """The wait a piezo move owes before the next light comes on, net of what the trigger path provides.

        Only one path provides anything: a hardware-triggered exposure the controller strobes, where the light
        comes on the camera's strobe time after the trigger edge (a rolling shutter's readout; nothing, or only
        the trigger latency, under global reset). Every other next light comes on at once and gets the whole
        MULTIPOINT_PIEZO_DELAY_MS: a software-triggered exposure (the light is on before the trigger), a
        confocal scan the scan unit runs and triggers the camera from, continuous illumination, and a frame of
        the laser AF camera: the measurement a Z FIRST re-anchor makes right after the move back to the stack
        start (before_laser_af), or the characterization capture of every z level, which can follow any move of
        the stack path (so in that mode no move gets the strobe credit).
        """
        controller_strobes_the_next_light = (
            not before_laser_af
            and not self._characterization_capture_follows()
            and self.liveController.trigger_mode == TriggerMode.HARDWARE
            and not self._scan_unit_triggers_camera()
        )
        light_on_delay_ms = self.camera.get_strobe_time() if controller_strobes_the_next_light else 0.0
        return control.piezo.settle_time_s(light_on_delay_ms=light_on_delay_ms)

    def _characterization_capture_follows(self) -> bool:
        """Laser-AF characterization saves a frame of the laser AF camera at every z level before the main camera
        exposes (_begin_z_level), and the controller turns the AF laser on at once for it. It can follow a stack
        step, the From Center half stack or a channel offset: every piezo move in that mode waits the whole delay
        (a later channel's stack in Z FIRST has no capture, and waits it too; the mode is a diagnostic)."""
        return bool(self.laser_auto_focus_controller and self.laser_auto_focus_controller.characterization_mode)

    def _sleep(self, sec):
        time_to_sleep = max(sec, 1e-6)
        # self._log.debug(f"Sleeping for {time_to_sleep} [s]")
        time.sleep(time_to_sleep)

    def acquire_rgb_image(self, config, file_ID, current_path, k, region_id, fov):
        # go through the channels
        rgb_channels = ["BF LED matrix full_R", "BF LED matrix full_G", "BF LED matrix full_B"]
        images = {}

        for config_ in self.liveController.get_channels(self.objectiveStore.current_objective):
            if config_.name in rgb_channels:
                self._select_config(config_)

                # trigger acquisition (including turning on the illumination)
                if self.liveController.trigger_mode == TriggerMode.SOFTWARE:
                    # TODO(imo): use illum controller
                    self.liveController.turn_on_illumination()
                    self.wait_till_operation_is_completed()

                # read camera frame
                self.camera.send_trigger(illumination_time=self.camera.get_exposure_time())
                image = self.camera.read_frame()
                if image is None:
                    self._log.warning("self.camera.read_frame() returned None")
                    continue

                # TODO(imo): use illum controller
                # turn off the illumination if using software trigger
                if self.liveController.trigger_mode == TriggerMode.SOFTWARE:
                    self.liveController.turn_off_illumination()

                # add the image to dictionary
                images[config_.name] = np.copy(image)

        # Check if the image is RGB or monochrome
        i_size = images["BF LED matrix full_R"].shape

        current_capture_info = CaptureInfo(
            position=self.stage.get_pos(),
            z_index=k,
            capture_time=time.time(),
            z_piezo_um=(self.z_piezo_um if self.use_piezo else None),
            configuration=config,
            save_directory=current_path,
            file_id=file_ID,
            region_id=region_id,
            fov=fov,
            configuration_idx=config.id,
            time_point=self.time_point,
        )

        if len(i_size) == 3:
            # If already RGB, write and emit individual channels
            self._log.debug("writing R, G, B channels")
            self.handle_rgb_channels(images, current_capture_info)
        else:
            # If monochrome, reconstruct RGB image
            self._log.debug("constructing RGB image")
            self.construct_rgb_image(images, current_capture_info)
        # One image of the run. This path reads its frames itself, so _image_callback never counts them.
        self._timepoint_image_count += 1
        self.image_count += 1

    @staticmethod
    def handle_rgb_generation(current_round_images, capture_info: CaptureInfo):
        keys_to_check = ["BF LED matrix full_R", "BF LED matrix full_G", "BF LED matrix full_B"]
        if all(key in current_round_images for key in keys_to_check):
            _log.debug(f"constructing RGB image: dtype={current_round_images['BF LED matrix full_R'].dtype}")
            size = current_round_images["BF LED matrix full_R"].shape
            rgb_image = np.zeros((*size, 3), dtype=current_round_images["BF LED matrix full_R"].dtype)
            _log.debug(f"RGB image shape: {rgb_image.shape}")
            rgb_image[:, :, 0] = current_round_images["BF LED matrix full_R"]
            rgb_image[:, :, 1] = current_round_images["BF LED matrix full_G"]
            rgb_image[:, :, 2] = current_round_images["BF LED matrix full_B"]

            # TODO(imo): There used to be a "display image" comment here, and then an unused cropped image.  Do we need to emit an image here?

            # write the image
            if len(rgb_image.shape) == 3:
                _log.debug("writing RGB image")
                if rgb_image.dtype == np.uint16:
                    iio.imwrite(
                        os.path.join(
                            capture_info.save_directory, capture_info.file_id + "_BF_LED_matrix_full_RGB.tiff"
                        ),
                        rgb_image,
                    )
                else:
                    iio.imwrite(
                        os.path.join(
                            capture_info.save_directory,
                            capture_info.file_id + "_BF_LED_matrix_full_RGB." + Acquisition.IMAGE_FORMAT,
                        ),
                        rgb_image,
                    )

    def handle_rgb_channels(self, images, capture_info: CaptureInfo):
        for channel in ["BF LED matrix full_R", "BF LED matrix full_G", "BF LED matrix full_B"]:
            image_to_display = utils.crop_image(
                images[channel],
                round(images[channel].shape[1] * self.display_resolution_scaling),
                round(images[channel].shape[0] * self.display_resolution_scaling),
            )
            self.callbacks.signal_new_image(
                CameraFrame(
                    self.image_count,
                    capture_info.capture_time,
                    image_to_display,
                    CameraFrameFormat.RAW,
                    CameraPixelFormat.MONO16,
                ),
                capture_info,
            )

            file_name = (
                capture_info.file_id
                + "_"
                + channel.replace(" ", "_")
                + (".tiff" if images[channel].dtype == np.uint16 else "." + Acquisition.IMAGE_FORMAT)
            )
            iio.imwrite(os.path.join(capture_info.save_directory, file_name), images[channel])

    def construct_rgb_image(self, images, capture_info: CaptureInfo):
        rgb_image = np.zeros((*images["BF LED matrix full_R"].shape, 3), dtype=images["BF LED matrix full_R"].dtype)
        rgb_image[:, :, 0] = images["BF LED matrix full_R"]
        rgb_image[:, :, 1] = images["BF LED matrix full_G"]
        rgb_image[:, :, 2] = images["BF LED matrix full_B"]

        # send image to display
        height, width = rgb_image.shape[:2]
        image_to_display = utils.crop_image(
            rgb_image,
            round(width * self.display_resolution_scaling),
            round(height * self.display_resolution_scaling),
        )
        self.callbacks.signal_new_image(
            CameraFrame(
                self.image_count,
                capture_info.capture_time,
                image_to_display,
                CameraFrameFormat.RGB,
                CameraPixelFormat.RGB48,
            ),
            capture_info,
        )

        # write the RGB image
        self._log.debug("writing RGB image")
        file_name = (
            capture_info.file_id
            + "_BF_LED_matrix_full_RGB"
            + (".tiff" if rgb_image.dtype == np.uint16 else "." + Acquisition.IMAGE_FORMAT)
        )
        iio.imwrite(os.path.join(capture_info.save_directory, file_name), rgb_image)

    def handle_acquisition_abort(self, current_path):
        # Undo any stranded per-channel offset before saving abort state
        self._reset_channel_z_offset()
        # Save coordinates.csv. Once, without waiting for a disk that refuses it: the acquisition is ending.
        try:
            check_destination(getattr(self, "_destination_marker", None))
            self.coordinates_pd.to_csv(os.path.join(current_path, "coordinates.csv"), index=False, header=True)
        except OSError as e:
            self._log.error(f"Could not write coordinates.csv of the aborted time point: {e}")
        self.microcontroller.enable_joystick(True)

        self._wait_for_outstanding_callback_images()

    def move_z_for_stack(self):
        if self.use_piezo:
            self.z_piezo_um += self.deltaZ * 1000
            self.piezo.move_to(self.z_piezo_um)
            self._sleep(self._piezo_settle_s())
        else:
            self.stage.move_z(self.deltaZ)
            self._sleep(squid.stage.utils.z_stabilization_time_s())

    def _move_z_to_stack_start(self, stack_start: float, *, before_laser_af: bool = False):
        """Return to the first z level of the stack (z-first order, between channels).

        An absolute move to the recorded start (piezo um, or stage mm): a relative move back would not
        exactly undo the stack's steps, since the stage rounds each move to whole microsteps, and the
        error would build up channel after channel. before_laser_af: a per-stack re-anchor follows, so the
        next light is the AF laser and the piezo settle cannot be netted against the camera's strobe.
        """
        if self.use_piezo:
            self.z_piezo_um = stack_start
            self.piezo.move_to(self.z_piezo_um)
            self._sleep(self._piezo_settle_s(before_laser_af=before_laser_af))
        else:
            self.stage.move_z_to(stack_start)
            self._sleep(squid.stage.utils.z_stabilization_time_s())

    def move_z_back_after_stack(self, steps_taken: Optional[int] = None):
        """Return Z to where the stack started, undoing steps_taken z steps (default: a full stack)."""
        if steps_taken is None:
            steps_taken = self.NZ - 1
        # Undo the steps taken; From Center also climbs back to the centre the stack started below.
        steps_to_start = -steps_taken
        if self.z_stacking_config == "FROM CENTER":
            steps_to_start += _z_steps_below_center(self.NZ)
        if self.use_piezo:
            self.z_piezo_um = self.z_piezo_um + self.deltaZ * 1000 * steps_to_start
            self.piezo.move_to(self.z_piezo_um)
            self._sleep(self._piezo_settle_s())
        else:
            self.stage.move_z(self.deltaZ * steps_to_start)
