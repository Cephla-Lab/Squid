import dataclasses
import math
import os
import queue
import threading
import time
from typing import Callable, Dict, List, NamedTuple, Optional, Sequence, Tuple, Type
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
)
from control.core.objective_store import ObjectiveStore
from control.microcontroller import CommandAborted, Microcontroller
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
from control.sequencer_program import SeqError
from control.core.pending_captures import PendingCaptures
from control.core.burst_dispatcher import BurstDispatcher
from control.core.sequenced_acquisition import (
    BurstPlan,
    burst_plans,
    BurstOutcome,
    ChannelPlan,
    ControllerDidNotStop,
    StackPlan,
    StackReturnFailed,
    StepperStack,
    build_program,
    burst_failure_reason,
    camera_record,
    ineligibility_reason,
    intervention_message,
    outcome_after_failed_burst,
    stack_return_message,
)
from control.sequencer_program import SequencerProgram, StackAxisType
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


# How far CephlaStage goes past a lower Z target before it comes back up to it (its backlash compensation).
_Z_BACKLASH_OVERSHOOT_MM = 0.005  # CephlaStage's overshoot on a downward blocking Z move (a test keeps them equal)


def _z_steps_below_center(nz: int) -> int:
    """Number of z steps a From Center stack starts below its centre (and climbs back afterwards)."""
    return round((nz - 1) / 2.0)


class MultiPointWorker:
    _laser_af_record: Optional[LaserAFRecord] = None  # laser_af.csv; None: not recorded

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
        if self.z_stacking_config == "FROM TOP":
            # The stack steps DOWN. Resolved here, once: what is built per acquisition (the sequencer
            # program) and what runs per time point (initialize_z_stack) must agree on the sign.
            self.deltaZ = -abs(self.deltaZ)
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
        # The captures whose frames are still to arrive, in order: one for an ordinary capture, N
        # for a hardware-sequenced burst. Each batch says which run of the camera stream its frames
        # are read in and where a paired frame goes (an ordinary capture dispatches at once; a burst
        # collects, so nothing is saved until the whole burst is validated).
        # Invariant: _ready_for_next_trigger set => empty.
        self._pending_captures: PendingCaptures[CaptureInfo] = PendingCaptures()
        # The bursts one FOV's stack is split into when this acquisition is hardware-sequenced (empty
        # otherwise): CHANNEL FIRST is one burst of every channel, Z FIRST one burst per channel, each a
        # SEQ_RUN that selects its channel of the one uploaded program. Decided once, in
        # _prepare_sequenced_acquisition().
        self._sequenced_bursts: List[BurstPlan] = []
        self._stack_plan: Optional[StackPlan] = None  # how a burst drives z: the piezo, the Z stepper, or nothing
        # A stepper stack only. The stack bottom the stage rests on between bursts and FOVs, with the reference
        # it was prepared from. None when there is none yet, or when something put Z on a new focus since (an
        # explicit move, an autofocus that succeeded): the next stepper burst then reads the reference where Z
        # is and prepares from it.
        self._stepper_stack: Optional[StepperStack] = None
        self._stepper_floor_warned = False  # said once per acquisition (_ensure_at_stepper_stack_bottom)
        # What the program is built from (_burst_program): the resolved channels and the stack.
        self._burst_channel_plans: List[ChannelPlan] = []
        self._program_kwargs: dict = {}
        # The program the controller holds now (it holds one; a burst whose program differs uploads first).
        self._sequenced_program: Optional[SequencerProgram] = None
        # The channels the camera and the emission filter were last set up for (_set_up_for_burst).
        self._burst_configs: Optional[tuple] = None
        # A cancelled hardware sequence the controller never reported over (ControllerDidNotStop): until its word
        # comes, the piezo and the stage are the controller's (hardware_sequence_unresolved).
        self._sequence_unresolved = False
        # Hands validated bursts to the save jobs while the worker moves on (see burst_dispatcher.py).
        self._burst_dispatcher: Optional[BurstDispatcher] = None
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

        self._zarr_writer_info = zarr_writer_info  # kept: a stepper-sequenced run corrects its z spacing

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
        return "completed"

    def run(self):
        this_image_callback_id = None
        self._run_state_fatal = False
        try:
            start_time = time.perf_counter_ns()
            self.camera.start_streaming()
            this_image_callback_id = self.camera.add_frame_callback(self._image_callback)
            self._prepare_sequenced_acquisition()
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

            while self.time_point < self.Nt:
                # check if abort acquisition has been requested
                if self.abort_requested_fn():
                    self._log.debug("In run, abort_acquisition_requested=True")
                    break
                self._run_state_beat()

                # The time point uses its channels (wakes the lines, keeps the 560 on, opens its mechanical shutter),
                # released for the wait to the next one. The gate runs inside it, so it sees the shutter open.
                with self.microscope.illumination_controller.use("acquisition", self._illumination_wavelengths):
                    # Gate on laser engine readiness for the channels this acquisition will fire.
                    # Re-checked every timepoint so dt-induced sleep gaps are handled.
                    if self._laser_engine is not None and self._laser_channels_needed:
                        self._wait_for_laser_engine()
                        if self.abort_requested_fn():
                            break

                    with self._timing.get_timer("run_single_time_point"):
                        self.run_single_time_point()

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

            # A stepper-sequenced run rests on the last stack's bottom: up to its reference, once, now that the
            # run is over (also after an abort), so Z is not left parked below the focus.
            self._climb_to_stack_reference()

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

                if self._burst_dispatcher is not None:
                    self._burst_dispatcher.stop()  # drained just above; this ends its thread
                    self._burst_dispatcher = None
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

    def _drain_validated_bursts(self) -> None:
        """Validated bursts still being handed to the save jobs are outstanding frames too. A validated
        burst is never dropped while the save jobs take frames, on an abort either - as captured frames are
        saved in software mode. The wait has no limit of its own, so a time point never ends with frames of it
        still on their way; a save that has stopped ends the hand-over itself (_dispatch_burst)."""
        if self._burst_dispatcher is None:
            return
        while not self._burst_dispatcher.drain(60):
            self._log.warning("Still handing validated bursts to the save jobs.")

    def _wait_for_outstanding_callback_images(self):
        self._drain_validated_bursts()

        # If there are outstanding frames, wait for them to come in.
        self._log.info("Waiting for any outstanding frames.")
        if not self._ready_for_next_trigger.wait(self._frame_wait_timeout_s()):
            self._log.warning("Timed out waiting for the last outstanding frames at end of acquisition!")

        if not self._image_callback_idle.wait(self._frame_wait_timeout_s()):
            self._log.warning("Timed out waiting for the last image to process!")

        # No matter what, set the flags so things can continue. Captures whose frames never
        # came are dropped with them, so the queue and the flag cannot disagree.
        never_arrived = self._pending_captures.drop_remaining()
        if never_arrived:
            self._log.warning(f"{len(never_arrived)} expected frame(s) never arrived at end of acquisition.")
        self._ready_for_next_trigger.set()
        self._image_callback_idle.set()

    def _finish_jobs(self, timeout_s=10):
        # Drain and summarize all currently available job results before waiting for completion
        self._summarize_runner_outputs(drain_all=True)

        active_runners = [
            (job_class, job_runner) for job_class, job_runner in self._job_runners if job_runner is not None
        ]

        self._log.info(f"Waiting for jobs to finish on {len(active_runners)} job runners before shutting them down...")
        timeout_time = time.time() + timeout_s

        def timed_out():
            return time.time() > timeout_time

        def time_left():
            return max(timeout_time - time.time(), 0)

        # Wait for all pending jobs across all runners (round-robin to avoid blocking on one)
        while not timed_out():
            any_pending = False
            for job_class, job_runner in active_runners:
                if job_runner.has_pending():
                    any_pending = True
                    break
            if not any_pending:
                break
            # Process any available results while waiting
            self._summarize_runner_outputs(drain_all=True)
            time.sleep(0.1)
        else:
            # Timed out - kill any runners that still have pending jobs
            for job_class, job_runner in active_runners:
                if job_runner.has_pending():
                    self._log.error(
                        f"Timed out after {timeout_s} [s] waiting for jobs to finish. Pending jobs for {job_class.__name__} abandoned!!!"
                    )
                    job_runner.kill()

        # Drain results before shutdown
        self._summarize_runner_outputs(drain_all=True)

        # Shut down all job runners in parallel (in background to avoid blocking on subprocess termination).
        # Using daemon threads is safe here because:
        # 1. All jobs are complete and results are already drained
        # 2. The subprocess termination is best-effort cleanup only
        # 3. If app exits before threads complete, OS will terminate subprocesses anyway
        # 4. This prevents slow subprocess termination from blocking acquisition completion
        log = self._log  # Capture for closure

        def shutdown_runner(job_runner, timeout):
            try:
                job_runner.shutdown(timeout)
            except Exception as e:
                log.error(f"Error shutting down job runner in background: {e}")

        self._log.info("Shutting down job runners (non-blocking)...")
        remaining_time = time_left()
        for job_class, job_runner in active_runners:
            t = threading.Thread(target=shutdown_runner, args=(job_runner, remaining_time), daemon=True)
            t.start()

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
            if self.experiment_path:
                utils.ensure_directory_exists(str(self.experiment_path))
            current_path = os.path.join(self.experiment_path, f"{self.time_point:0{FILE_ID_PADDING}}")
            utils.ensure_directory_exists(str(current_path))

            # create a dataframe to save coordinates
            self.initialize_coordinates_dataframe()

            # init z parameters, z range
            self.initialize_z_stack()

            with self._timing.get_timer("run_coordinate_acquisition"):
                self.run_coordinate_acquisition(current_path)
            # Bursts overlap across FOVs, not across time points: the image count, coordinates file and
            # stats below belong to THIS time point, so all of its frames must have been handed over.
            self._drain_validated_bursts()

            # finished region scan
            self.coordinates_pd.to_csv(os.path.join(current_path, "coordinates.csv"), index=False, header=True)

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

            try:
                self.callbacks.signal_timepoint_finished(self.time_point)
            except Exception:
                self._log.exception("signal_timepoint_finished callback failed")

            utils.create_done_file(current_path)
            self._log.debug(f"Single time point took: {time.time() - start} [s]")
        finally:
            self.microcontroller.enable_joystick(True)

    def initialize_z_stack(self):
        # z stacking config (deltaZ already carries FROM TOP's sign, see __init__)
        if self.z_stacking_config == "FROM TOP":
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

    def update_coordinates_dataframe(
        self, region_id, z_level, pos: squid.abc.Pos, fov=None, z_piezo_um=None, time_s: Optional[float] = None
    ):
        """time_s: when the plane was imaged (epoch seconds), for a row that is written later than that - the
        planes of a hardware-sequenced burst. Without it the row is stamped as it is written."""
        when = datetime.now() if time_s is None else datetime.fromtimestamp(time_s)
        base_data = {
            "z_level": [z_level],
            "x (mm)": [pos.x_mm],
            "y (mm)": [pos.y_mm],
            "z (um)": [pos.z_mm * 1000],
            "time": [when.strftime("%Y-%m-%d_%H-%M-%S.%f")],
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
        self._stepper_stack = None  # Z has a new reference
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
                    none_failed = none_failed and self._summarize_job_result(job_result)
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

        Slot dimensions must match what UnifiedMosaicWidget actually renders:
          - effective µm/px is ``pixel_size_um * int(target_um / pixel_size_um)``
            (integer downsample factor, can be smaller than target_um)
          - tile dims are full (the widget does not crop overlap; adjacent tiles
            simply overlap on the canvas)
        Mismatching either of these can under-size slots and cause tiles to spill
        into neighboring wells.

        Only fires on plate-based scans, only once per run.
        """
        if self._plate_layout_emitted or not self._is_plate_based_scan:
            return
        if self._overlap_pixels is None:
            self._calculate_overlap_pixels(image)

        height, width = image.shape[:2]
        pixel_size_um = self._pixel_size_um or 1.0
        target_um = float(control._def.MOSAIC_VIEW_TARGET_PIXEL_SIZE_UM)
        # Must match downsample_tile's `int(round(...))` so the slot pixel
        # space exactly equals what the widget renders (any disagreement under-
        # or over-sizes slots and tiles spill into neighbors).
        downsample_factor = max(1, int(round(target_um / pixel_size_um)))
        effective_um_per_px = pixel_size_um * downsample_factor

        tile_w_mm = width * pixel_size_um / 1000.0
        tile_h_mm = height * pixel_size_um / 1000.0

        well_extent_x_mm = 0.0
        well_extent_y_mm = 0.0
        for coords in self.scan_region_fov_coords_mm.values():
            if not coords:
                continue
            x_coords = [c[0] for c in coords]
            y_coords = [c[1] for c in coords]
            well_extent_x_mm = max(well_extent_x_mm, max(x_coords) - min(x_coords) + tile_w_mm)
            well_extent_y_mm = max(well_extent_y_mm, max(y_coords) - min(y_coords) + tile_h_mm)

        well_slot_w = int(round(well_extent_x_mm * 1000.0 / effective_um_per_px))
        well_slot_h = int(round(well_extent_y_mm * 1000.0 / effective_um_per_px))
        min_slot_w = int(round(tile_w_mm * 1000.0 / effective_um_per_px))
        min_slot_h = int(round(tile_h_mm * 1000.0 / effective_um_per_px))
        well_slot_w = max(well_slot_w, min_slot_w)
        well_slot_h = max(well_slot_h, min_slot_h)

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
            )
        )
        self._plate_layout_emitted = True
        self._log.info(
            f"Emitted plate layout: {self._plate_num_rows}x{self._plate_num_cols} wells, "
            f"slot shape ({well_slot_h}, {well_slot_w}) px @ {effective_um_per_px:.3f}µm/px, "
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
        # Reset backpressure counters at acquisition start
        # IMPORTANT: Must be before any camera triggers
        self._backpressure.reset()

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
        try:
            self._acquire_at_position(region_id, current_path, fov)
        except StackReturnFailed as e:
            # A stepper-sequenced run whose stage did not come back to the stack bottom (after a burst, or after
            # a failed autofocus). Where Z is, is not known: the worker holds no bottom and sends Z nothing more.
            self._stepper_stack = None
            self._ask_user_to_intervene(stack_return_message(region_id=region_id, fov=fov, why=str(e)))

    def _acquire_at_position(self, region_id, current_path, fov):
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

        # A stepper-sequenced stack prepares itself (_ensure_at_stepper_stack_bottom): the reference is read
        # before the move down, and no move is made when the stage still rests on the bottom of the FOV before.
        stepper_sequenced = bool(self._sequenced_bursts) and self._stack_plan.drives_stepper
        if self.NZ > 1 and not stepper_sequenced:
            self.prepare_z_stack()

        if self._sequenced_bursts:
            # The microcontroller runs the stack, one burst per plan, and returns the piezo after each
            # to the stack bottom, where prepare_z_stack() put it.
            self._acquire_sequenced_stack(region_id, current_path, fov, af_succeeded)
            if (
                self.NZ > 1
                and self.z_stacking_config == "FROM CENTER"
                and not stepper_sequenced  # the stage stays on the bottom; up to the reference once, at the end
                and not self.hardware_sequence_unresolved()
            ):
                # Climb back to the centre the stack was anchored at, as the software stack does.
                # The next FOV's From Center move starts from the cached piezo position: left at
                # the bottom, every FOV would start half a stack below the previous one. Not under a
                # controller that may still be running the stack: the piezo is its until its word comes.
                self.move_z_back_after_stack(0)
            # As below: a FOV the run was aborted in is not finished. Every burst that is given up aborts the
            # run (the intervention, a controller that did not stop, the user's abort) and saves nothing.
            if not self.abort_requested_fn():
                self._timepoint_fov_count += 1
            return

        if self._stack_order_in_effect() == "Z FIRST":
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

    def _stack_order_in_effect(self) -> str:
        """Z FIRST is an order of a stack's planes: each channel's whole stack before the next channel's. One plane
        has no such order, so it is taken channel by channel whatever is selected - by the software loop and by
        the bursts alike (one burst of every channel), and judged for eligibility as such."""
        return "Z FIRST" if self.z_stack_order == "Z FIRST" and self.NZ > 1 else "CHANNEL FIRST"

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

    # ------------------------------------------------------------------------------------------
    # Hardware-sequenced acquisition (opt-in, controller firmware >= 1.7). Pure logic lives in
    # control/core/sequenced_acquisition.py; this is the part that touches hardware and frames.
    # ------------------------------------------------------------------------------------------

    def _channel_plans(self) -> List[ChannelPlan]:
        plans = []
        for config in self.selected_configurations:
            source_code, dac_percent = self.liveController.resolve_mcu_illumination(config)
            z_offset_um = config.z_offset_um
            iris = config.confocal_hardware_settings
            plans.append(
                ChannelPlan(
                    name=config.name,
                    exposure_ms=config.exposure_time,
                    source_code=source_code,
                    dac_percent=float(dac_percent),
                    z_offset_um=z_offset_um if (z_offset_um is not None and math.isfinite(z_offset_um)) else 0.0,
                    filter_position=config.filter_position,
                    iris=(iris.illumination_iris, iris.emission_iris) if iris is not None else (None, None),
                )
            )
        return plans

    def _camera_gains_that_matter(self) -> list:
        """The selected channels' analog gains - or nothing, for a camera that has no analog gain
        (the Hamamatsu driver raises NotImplementedError): there the values in the channel configs
        are never applied, so differing ones are no reason to give up hardware sequencing."""
        try:
            self.camera.get_gain_range()
        except NotImplementedError:
            return []
        return [config.analog_gain for config in self.selected_configurations]

    def _stack_axis(self) -> Optional[StackAxisType]:
        """What the controller would step this acquisition's z-stack along: the piezo when the stack uses it,
        else the Z stepper when the stage's Z is one of the controller's, else nothing (None)."""
        if self.use_piezo:
            return StackAxisType.PIEZO
        if self.stage.controller_z_axis() is not None:
            return StackAxisType.STEPPER
        return None

    def _prepare_sequenced_acquisition(self) -> None:
        """Decide ONCE per acquisition whether it is hardware-sequenced, and upload the program.

        An ineligible acquisition runs software-sequenced exactly as before; the log says why.
        Asking for the feature on firmware that cannot do it raises (it would answer the
        sequencer commands with success and do nothing).
        """
        self._sequenced_bursts = []
        self._sequenced_program = None
        if not control._def.USE_HARDWARE_SEQUENCED_ACQUISITION:
            return

        plans = self._channel_plans()
        bursts = burst_plans(self._stack_order_in_effect(), len(plans))
        width, height = self.camera.get_resolution()
        frames_per_burst = self.NZ * max((len(plan.channel_indices) for plan in bursts), default=0)
        z_axis = self.stage.get_config().Z_AXIS
        reason = ineligibility_reason(
            firmware_supports_sequencer=self.microcontroller.supports_hardware_sequencer(),
            trigger_is_hardware=self.liveController.trigger_mode == TriggerMode.HARDWARE,
            stack_axis=self._stack_axis(),
            global_reset_active=control._def.use_level_trigger_global_reset(),
            intensity_is_mcu_dac=self.microscope.illumination_controller.intensity_is_mcu_dac,
            shutter_is_mcu_ttl=self.microscope.illumination_controller.shutter_is_mcu_ttl,
            channels=plans,
            camera_gains=self._camera_gains_that_matter(),
            burst_bytes=frames_per_burst * width * height * 2,
            byte_budget=int(control._def.ACQUISITION_MAX_PENDING_MB * 1024 * 1024),
            use_ready_line=control._def.SEQUENCER_USE_CAMERA_READY_LINE,
            camera_drives_ready_line=control._def.CAMERA_TRIGGER_READY_OUTPUT,
            z_stack_order=self._stack_order_in_effect(),
            nz=self.NZ,
            dz_um=self.deltaZ * 1000,
            piezo_range_um=self.piezo.range_um if self.piezo is not None else None,
            emission_filter_unit=self.liveController.emission_filter_unit(),
            nl5_configured=self.microscope.addons.nl5 is not None,
            z_stacking_config=self.z_stacking_config,
            z_axis_uses_encoder=z_axis.USE_ENCODER,
            z_reports_counter=self.microcontroller.z_reports_motor_counter(),
            dz_usteps=z_axis.convert_real_units_to_ustep(self.deltaZ),
            ustep_um=abs(z_axis.convert_to_real_units(1)) * 1000,
            laser_af_moves_piezo=bool(self.do_reflection_af) and self.laser_auto_focus_controller.piezo is not None,
        )
        if (
            reason is None
            and self.laser_auto_focus_controller
            and self.laser_auto_focus_controller.characterization_mode
        ):
            reason = "laser autofocus characterization mode saves an extra image per z level"
        if reason is None and not self.camera.level_trigger_global_reset_active():
            reason = (
                "the camera has not confirmed LEVEL trigger + global reset (its driver does not implement it, or the "
                "switch to hardware trigger did not put it there)"
            )
        if reason is not None:
            self._log.warning(
                f"Hardware-sequenced acquisition is enabled, but this acquisition runs software-sequenced: {reason}."
            )
            return

        bursts = burst_plans(self._stack_order_in_effect(), len(plans))
        self._burst_channel_plans = plans
        self._stack_plan = StackPlan.for_acquisition(
            nz=self.NZ,
            stack_axis=self._stack_axis(),
            piezo_range_um=self.piezo.range_um if self.use_piezo else None,
            piezo_flip=control._def.OBJECTIVE_PIEZO_FLIP_DIR,
            z_axis=z_axis,
            stepper_axis_id=self.stage.controller_z_axis(),
        )
        self._program_kwargs = dict(
            n_layers=self.NZ,
            dz_um=self.deltaZ * 1000,
            stack=self._stack_plan,
            # What the host waits after its own Z step: the stepper's stabilization time, or the piezo's delay.
            z_settle_ms=(
                control._def.SCAN_STABILIZATION_TIME_MS_Z
                if self._stack_plan.drives_stepper
                else control._def.MULTIPOINT_PIEZO_DELAY_MS
            ),
            intensity_factor=control._def.ILLUMINATION_INTENSITY_FACTOR,
            wait_timeout_s=control._def.SEQUENCER_WAIT_TIMEOUT_S,
            illum_lead_us=control._def.SEQUENCER_ILLUMINATION_LEAD_US,
        )
        self._sequenced_bursts = bursts
        if self._stack_plan.drives_stepper:
            self._record_sequenced_z_spacing(self._stack_plan.stepper_step_um(self.deltaZ * 1000))
        elif self._stack_plan.drives_piezo:
            self._record_sequenced_z_spacing(self._stack_plan.piezo_step_um(self.deltaZ * 1000))
        # The program is uploaded now, after the camera is set up for the first burst (the program carries
        # the camera's strobe delay for that exposure), so firmware that refuses it fails the acquisition
        # here, before any FOV. A later burst uploads again only when its program differs from the one held.
        self._set_up_for_burst([self.selected_configurations[index] for index in bursts[0].channel_indices])
        self._ensure_uploaded(self._burst_program())
        self._burst_dispatcher = BurstDispatcher(self._dispatch_burst, on_error=lambda e: self._abort_due_to_error())
        self._burst_dispatcher.start()
        stack_text = "flat (no stack axis)" if self._stack_plan.axis is StackAxisType.NONE else f"{self.NZ} layers"
        self._log.info(
            f"Hardware-sequenced acquisition: {stack_text} x {len(plans)} channels per position in "
            f"{len(bursts)} burst(s) ({self.z_stack_order}; {len(self._sequenced_program.pack())} byte program "
            "uploaded)."
        )

    def _record_sequenced_z_spacing(self, step_um: float) -> None:
        """The z spacing the saved files carry (OME PhysicalSizeZ, the Zarr z scale) is the step the controller
        really takes: the requested one rounded to whole microsteps (a stepper stack) or truncated to whole DAC
        counts (a piezo stack), as the per-plane positions are. The job runners were given the requested spacing
        when they were created, before it was known that this run is sequenced; they get the corrected info
        here, before the first frame is dispatched. (The requested step stays in "acquisition parameters.json".)"""
        self._physical_size_z_um = step_um
        self.acquisition_info = dataclasses.replace(self.acquisition_info, physical_size_z_um=step_um)
        if self._zarr_writer_info is not None:
            self._zarr_writer_info = dataclasses.replace(self._zarr_writer_info, z_step_um=step_um)
        for _, job_runner in self._job_runners:
            if job_runner is None:  # multiprocessing off: no runner holds the info
                continue
            job_runner.set_acquisition_info(self.acquisition_info)
            if self._zarr_writer_info is not None:
                job_runner.set_zarr_writer_info(self._zarr_writer_info)

    def _burst_program(self) -> SequencerProgram:
        """The program for the next burst, with the camera's strobe delay AS IT IS NOW.

        One program holds every channel (a Z FIRST burst selects its channel in SEQ_RUN), so what can
        change between bursts is the camera record only.

        The camera has just been set up for the burst's exposure, and a camera's trigger latency can depend
        on the exposure (the ToupCam's does, in global reset). One strobe snapshot per acquisition, taken
        before any exposure was set, would hand every burst a stale delay: the illumination would start
        before the sensor integrates, and nothing would notice.
        """
        camera_spec = camera_record(
            use_ready_line=control._def.SEQUENCER_USE_CAMERA_READY_LINE,
            strobe_delay_ms=self.camera.get_strobe_time(),
            readout_ms=control._def.SEQUENCER_CAMERA_READOUT_MS,
        )
        return build_program(self._burst_channel_plans, camera=camera_spec, **self._program_kwargs)

    def _ensure_uploaded(self, program: SequencerProgram) -> None:
        """The controller holds one program: upload this one unless it equals the one held (programs are
        values, so a burst whose strobe delay is unchanged uploads nothing)."""
        if self._sequenced_program != program:
            self.wait_till_operation_is_completed()
            self.microcontroller.seq_upload(program)
            self._sequenced_program = program

    def _ensure_set_up_for_burst(self, configs: Sequence[AcquisitionChannel]) -> None:
        """Again after a channel was selected at this position (contrast autofocus: its own exposure,
        gain and filter), and whenever the burst's channels differ from the last setup (Z FIRST)."""
        if self._applied_config is not None or self._burst_configs != tuple(configs):
            self._set_up_for_burst(configs)

    def _set_up_for_burst(self, configs: Sequence[AcquisitionChannel]) -> None:
        """What a burst runs with and cannot change between its frames: the camera's exposure and
        gain, and the emission filter - for the channels of this burst.

        No camera register write is possible inside a burst: the pulse width sets each channel's
        exposure (LEVEL trigger), so the camera gets the longest one and its timeouts cover every
        frame; the gain is the same for all of a burst's channels (an eligibility condition). Nothing
        moves the emission filter inside a burst either, so the one position the burst's channels
        share (another eligibility condition) is set here, where the software path sets it per channel.
        A Z FIRST burst has one channel: this is that channel's own exposure, gain and filter.
        """
        self.camera.set_exposure_time(max(config.exposure_time for config in configs))
        try:
            self.camera.set_analog_gain(configs[0].analog_gain)
        except NotImplementedError:
            pass
        filter_config = next((config for config in configs if config.filter_position), configs[0])
        if self.liveController.apply_emission_filter(filter_config) is False:
            # A channel switch of the software path tries again at the next switch; a burst has none. Nothing is
            # run through the filter that was left in place: the user is told, which ends the run before the burst.
            unit = self.liveController.emission_filter_unit()
            self._ask_user_to_intervene(
                f"Hardware-sequenced acquisition stopped: the {unit.name if unit else 'emission filter unit'} could "
                f"not be set for channel '{filter_config.name}' before an image burst (the log has the unit's "
                "error), so the burst's images would have been taken through the filter that was in place. "
                "Check the unit, then restart the acquisition."
            )
        self._burst_configs = tuple(configs)
        self._applied_config = None
        if len(configs) == 1:
            # The software path tells the GUI every channel it selects (_select_config). A burst of one channel
            # is that channel's whole stack (Z FIRST); a burst of several has no one channel to show.
            self.callbacks.signal_current_configuration(configs[0])

    def _sequenced_burst_timeout_s(self, channel: Optional[int]) -> float:
        """Upper bound for one burst - of every channel, or of `channel` alone: what every step takes on
        its own (illumination lead, strobe delay, exposure, readout) and every layer's settle, plus every
        wait at its worst case, the return move and a margin.

        The waits are the only part the controller cannot predict (a camera-ready line, a move that
        reports done late); the rest is what the program itself takes, and no wait timeout covers it.
        """
        program = self._sequenced_program
        channels = program.channels if channel is None else [program.channels[channel]]
        layers = program.loop.n_layers
        steps = layers * len(channels)
        steps_s = sum(self._step_time_us(program, spec) for spec in channels) * layers / 1e6
        settle_s = layers * program.loop.z_settle_us / 1e6
        return steps_s + settle_s + (steps + 1) * (program.wait_timeout_us / 1e6) + 5.0

    @staticmethod
    def _step_time_us(program: SequencerProgram, channel) -> int:
        """What one exposure of `channel` takes the controller before the next can start: the longest over
        the cameras it triggers (seq_engine.cpp schedule_exposures)."""
        return max(
            channel.illum_lead_us + camera.strobe_delay_us + channel.exposure_us + camera.readout_time_us
            for cam_index, camera in enumerate(program.cameras)
            if (channel.camera_mask >> cam_index) & 1
        )

    # The channel selector of the SEQ_RUN last sent (None: every channel of the program).
    _channel_of_last_run: Optional[int] = None

    def _overdue_cancel_wait_s(self) -> float:
        """How long a cancelled run can still take: the exposure in flight (never truncated), the return
        move's wait, and a margin. The exposure in flight is one of the run's own channels: of the one a Z FIRST
        burst selected, or the longest of the program."""
        program = self._sequenced_program
        selected = self._channel_of_last_run
        channels = program.channels if selected is None else [program.channels[selected]]
        longest_step_s = max(self._step_time_us(program, channel) for channel in channels) / 1e6
        return longest_step_s + program.wait_timeout_us / 1e6 + 5.0

    def _stop_unresolved_sequence(self, why: str) -> bool:
        """The host has no word that the run is over (`why`: it gave up waiting, or the link failed under the
        pending SEQ_RUN), but the controller may still be running the burst: cancel it and wait for the
        controller to report the run over before anything else touches the camera or the controller.

        Restarting the camera under a run that keeps firing would leave its frames pairing with nothing (or
        with the retry's captures), and the retry's SEQ_RUN would be refused while the controller is busy.
        Only the controller's own word counts (reported_idle_since_last_command); is_busy() is the host's
        flag, which a link failure clears without stopping anything. Returns whether that word came; until
        it does, the hardware is the controller's (hardware_sequence_unresolved).
        """
        self._log.warning(f"{why}: cancelling the hardware sequence.")
        try:
            self.microcontroller.seq_cancel()
        except Exception as e:
            # The cancel itself could not go out (a link fault is why this runs: the serial write raises when the
            # device is gone). That is no word that the run is over either; the wait below still listens for the
            # run's own completion, and without it the hardware stays the controller's, as after an unanswered cancel.
            self._log.error(f"The cancel of the hardware sequence could not be sent: {e!r}")
        deadline = time.monotonic() + self._overdue_cancel_wait_s()
        while time.monotonic() < deadline:
            if self.microcontroller.reported_idle_since_last_command():
                return True
            self._sleep(0.005)
        self._sequence_unresolved = True
        self._log.error(
            "The controller did not report the cancelled sequence over; the camera is left alone, the burst is "
            "not retried, and nothing moves the piezo or the stage while the run may still be firing."
        )
        return False

    def hardware_sequence_unresolved(self) -> bool:
        """True while a cancelled hardware sequence the controller never reported over (ControllerDidNotStop)
        may still be running: nothing of this run moves the piezo or the stage, or sets the microscope mode,
        until the controller has said the run is over - the controller refuses those commands under a run,
        and the piezo is where the run has it. Its word can still come late (a COMPLETED for the cancel, or
        for a heartbeat sent since); from then on the hardware is restored as usual. The completion
        (MultiPointController) asks this too.
        """
        if not self._sequence_unresolved:
            return False
        if self.microcontroller.reported_idle_since_last_command():
            self._log.warning(
                "The controller reported the cancelled hardware sequence over after all; the hardware is restored as usual."
            )
            self._sequence_unresolved = False
            return False
        return True

    def hardware_sequence_steps_the_stage(self) -> bool:
        """True when this acquisition's bursts step the Z stepper. An unresolved sequence
        (hardware_sequence_unresolved) may then still be moving the stage, so the completion gives the stage to
        its next owner only once it reports stopped. A piezo or flat sequence never moves the stage."""
        return self._stack_plan is not None and self._stack_plan.drives_stepper

    def _wait_for_sequence(self, timeout_s: float) -> None:
        """Wait for the pending SEQ_RUN. A user abort cancels the run (the controller finishes
        the exposure in progress, never truncates it) and the wait continues until it ends."""
        deadline = time.monotonic() + timeout_s
        cancel_sent = False
        while self.microcontroller.is_busy():
            if not cancel_sent and self.abort_requested_fn():
                self._log.info("Abort requested: cancelling the running hardware sequence.")
                self.microcontroller.seq_cancel()
                cancel_sent = True
            if time.monotonic() > deadline:
                raise TimeoutError(f"The hardware sequence did not finish within {timeout_s:.1f} s.")
            self._sleep(0.005)
        # Surfaces CommandAborted (with the decoded sequencer error) if the run failed.
        self.microcontroller.wait_till_operation_is_completed()

    def _run_sequenced_burst(
        self, captures: List[CaptureInfo], stack_start: int, channel: Optional[int]
    ) -> Tuple[Optional[List[Tuple[CameraFrame, CaptureInfo]]], Optional[str]]:
        """Run one burst - the whole program, or `channel` of it alone (SEQ_RUN's channel selector).
        Returns (frames, None) only if the burst is provably complete and in order; otherwise
        (None, why), and NOTHING of it has reached a save job."""
        if self.abort_requested_fn():
            # The software path checks before every capture; a burst is one SEQ_RUN, so before the burst.
            # Cancelling after sending would still let the controller fire the first exposure.
            return None, "the acquisition was aborted before the burst started"
        if not self._ready_for_next_trigger.wait(self._frame_wait_timeout_s()):
            return self._discard_failed_burst("a frame from before the hardware sequence never arrived")

        collected: List[Tuple[CameraFrame, CaptureInfo]] = []

        def collect(camera_frame: CameraFrame, info: CaptureInfo):
            collected.append((camera_frame, dataclasses.replace(info, capture_time=time.time())))

        run_error: Optional[Exception] = None
        command_fault: Optional[Exception] = None
        first_gap = None
        try:
            self._ready_for_next_trigger.clear()
            self._pending_captures.expect(captures, stream_generation=self.camera.stream_generation(), deliver=collect)
            try:
                self._channel_of_last_run = channel
                self.microcontroller.seq_run(stack_start, channel)
                self._wait_for_sequence(self._sequenced_burst_timeout_s(channel))
            except CommandAborted as e:
                run_error = e
                self.microcontroller.acknowledge_aborted_command()  # consumed here: the burst is given up below
                # Only an abort that carries the sequencer status is the firmware's own word that the run is
                # over (it failed or refused the run). Without one the host gave up on the link - no
                # acknowledgement, or the checksum retries ran out - and the run may still be firing.
                if e.seq_status is None and not self._stop_unresolved_sequence(
                    "The link to the controller failed under the hardware sequence"
                ):
                    raise ControllerDidNotStop(
                        f"the link to the controller failed under the hardware sequence ({e}) and the controller "
                        "did not report it over after the cancel"
                    )
            except TimeoutError as e:
                run_error = e
                if not self._stop_unresolved_sequence("The hardware sequence overran the host's deadline"):
                    raise ControllerDidNotStop(
                        f"the hardware sequence overran the host's deadline ({e}) and the controller did not "
                        "report it over after the cancel"
                    )
            except Exception as e:
                # Neither the controller's word nor the host's deadline: a command of the run failed on its way
                # (the serial write of SEQ_RUN, or of the abort's cancel, raised). Whether the controller is
                # running the burst is not known, as after a link that failed under it.
                run_error = command_fault = e
                self._log.exception("A command of the hardware sequence failed on its way.")
                if not self._stop_unresolved_sequence("A command of the hardware sequence failed on its way"):
                    raise ControllerDidNotStop(
                        f"a command of the hardware sequence failed on its way ({e!r}) and the controller did not "
                        "report it over after the cancel"
                    )
            # The last frames may still be on their way over USB. What can still arrive is bounded
            # by what the controller FIRED, not by what was expected: a run it refused (interlock
            # open, stack out of range) fired nothing, and waiting for "the last expected frame"
            # of a burst that never started only burns the frame timeout.
            self._wait_for_fired_frames(collected, expected=len(captures))
            if not self._image_callback_idle.wait(self._frame_wait_timeout_s()):
                # The burst is given up regardless: once its batch is dropped below, a callback still on its
                # way to pairing finds no batch (or the retry's, for a later run) and pairs with nothing.
                self._log.warning("Timed out waiting for the frame callback to finish after the hardware sequence.")
        finally:
            # The batch is closed before it is asked for its gap: a late frame paired in between would be in
            # the count with its gap unseen.
            self._pending_captures.drop_remaining()
            first_gap = self._pending_captures.first_gap
            self._ready_for_next_trigger.set()

        status = self.microcontroller.seq_status
        reason = burst_failure_reason(status, expected=len(captures), received=len(collected), first_gap=first_gap)
        if command_fault is not None:
            # The status is the controller's answer to the cancel, not the cause.
            reason = f"a command of the hardware sequence failed on its way ({command_fault!r})" + (
                f"; {reason}" if reason else ""
            )
        elif reason is None and run_error is not None:
            reason = f"the controller reported an error: {run_error}"
        if reason is not None:
            # A cancel the host sent to end an overrun or a failed link (run_error) is not the abort's.
            cancelled_by_abort = (
                run_error is None
                and self.abort_requested_fn()
                and status is not None
                and status.error == SeqError.CANCELED
            )
            return self._discard_failed_burst(reason, cancelled_by_abort=cancelled_by_abort)
        return collected, None

    def _discard_failed_burst(self, reason: str, *, cancelled_by_abort: bool = False) -> Tuple[None, str]:
        """Nothing of a failed burst reaches a save job - and nothing of it may reach the NEXT burst.

        A frame the controller fired can still be on its way (a late frame is one of the ways a burst
        fails); paired with the retry's first capture it would be saved under the wrong z, and the retry's
        count and consecutive-id checks would still pass. Restarting the camera stream loses what is still
        in the camera or its SDK, and bumps the stream run: a frame the driver had already read is delivered
        afterwards stamped with the run before, and the retry's batch (queued for the new run) refuses it
        at pairing - also when its callback was already running when this burst was given up.
        """
        if cancelled_by_abort:
            # What the user asked for, not a fault: the abort cancelled the run (_wait_for_sequence) and the
            # controller says so. Any other ending during an abort is still reported as the failure it is.
            self._log.info(f"Hardware-sequenced burst cancelled by the abort and discarded (nothing saved): {reason}.")
        else:
            self._log.warning(f"Hardware-sequenced burst failed and was discarded (nothing saved): {reason}.")
        try:
            answers = {"stop_streaming": self.camera.stop_streaming(), "start_streaming": self.camera.start_streaming()}
            refused = [call for call, answer in answers.items() if answer is False]
            if refused:
                # The Hamamatsu driver answers False where the others raise.
                raise RuntimeError(f"the camera driver answered False to {' and '.join(refused)} (the log has why)")
        except Exception as e:
            # Without the restart a frame of this burst may still arrive, so there is no retry: the user is told,
            # which ends the run. The burst is still returned as a failed one, not raised: the controller's run is
            # over, and the caller puts back what a failed run leaves where it stopped (the piezo).
            self._log.exception("The camera's stream could not be restarted after the failed burst.")
            self._ask_user_to_intervene(
                f"Hardware-sequenced acquisition stopped: the camera's stream could not be restarted after a failed "
                f"image burst ({reason}): {e!r}. Nothing from the failed burst was saved. Check the camera "
                "connection, then restart the acquisition."
            )
        return None, reason

    def _wait_for_fired_frames(self, collected: list, *, expected: int) -> None:
        """Wait, up to the frame timeout, for the frames the controller says it fired."""
        status = self.microcontroller.seq_status
        fired = expected if status is None else min(status.frames_fired, expected)
        if fired >= expected:
            # The ready flag is set when the last expected frame was PAIRED.
            self._ready_for_next_trigger.wait(self._frame_wait_timeout_s())
            return
        deadline = time.monotonic() + self._frame_wait_timeout_s()
        while len(collected) < fired and time.monotonic() < deadline:
            time.sleep(0.005)

    # Since when the save jobs have neither made room nor kept up; None while they do either.
    _save_stopped_since: Optional[float] = None
    _jobs_before_last_hand_over: Optional[int] = None

    def _dispatch_burst(self, burst) -> None:
        """Runs on the burst dispatcher's thread: one validated burst into the save / display pipeline.

        The save jobs' backpressure paces it. A frame they made no room for within the backpressure timeout is
        handed over anyway, as in the software path - until, for the frame timeout + 60 s, they have neither made
        room nor once kept up with a frame: finished as many jobs as it gave them, so that no more are waiting
        than before it was handed over. Then the save has stopped, or is so slow that it falls further behind
        with every frame: the user is told what was not handed over and the hand-over fails, which discards the
        bursts behind it and ends the run (BurstDispatcher). That time runs on from one burst to the next: a
        burst of one or two frames is over before it has passed."""
        frames, first_index = burst
        for index, (camera_frame, info) in enumerate(frames):
            if self._backpressure.should_throttle():
                waiting_since = time.monotonic()
                made_room = self._backpressure.wait_for_capacity()
                if not made_room:
                    self._log.error(
                        f"Backpressure timeout - disk I/O cannot keep up. Stats: {self._backpressure.get_stats()}"
                    )
                if made_room or self._save_jobs_kept_up():
                    self._save_stopped_since = None
                else:
                    if self._save_stopped_since is None:
                        self._save_stopped_since = waiting_since
                    stopped_s = time.monotonic() - self._save_stopped_since
                    if stopped_s >= self._frame_wait_timeout_s() + 60:
                        self._ask_user_to_intervene(
                            f"Hardware-sequenced acquisition stopped: for {stopped_s:.0f} s the save jobs neither "
                            f"made room for another frame nor kept up with the frames they were given. Of the "
                            f"validated image burst of region {info.region_id} FOV {info.fov}, {index} of "
                            f"{len(frames)} frames were handed over; the rest of it and every burst after it were "
                            "not. Check the disk and its free space, then restart the acquisition."
                        )
                        raise RuntimeError("the save jobs stopped taking frames")
            else:
                self._save_stopped_since = None
            self._jobs_before_last_hand_over = self._backpressure.get_pending_jobs()
            self._dispatch_frame(camera_frame, info)
            self.callbacks.signal_region_progress(
                RegionProgressUpdate(current_fov=first_index + index + 1, region_fovs=self.total_scans)
            )

    def _save_jobs_kept_up(self) -> bool:
        """True when no more jobs are waiting than before the last frame was handed over: the save jobs finished
        what that frame gave them, whenever in between - while it was handed over or during the wait after it.
        Every job runner counts into the one number, so a runner that still finishes its jobs does not make up
        for one that stopped."""
        before = self._jobs_before_last_hand_over
        return before is not None and self._backpressure.get_pending_jobs() <= before

    def _ask_user_to_intervene(self, message: str) -> None:
        """The acquisition cannot continue on its own, so the user decides what happens next.

        Pausing an acquisition is not supported yet, so the run is failed (end reason "error")
        and the user is told what happened and what to check - in the log, in the GUI, and on
        Slack when configured. When pause / resume lands, this is the place to pause instead.
        """
        self._log.error(message)
        if self._slack_notifier is not None:
            try:
                self._slack_notifier.notify_error(message, {"time_point": self.time_point})
            except Exception as e:
                self._log.warning(f"Failed to send Slack error notification: {e}")
        self.callbacks.signal_user_intervention_needed(message)
        self._abort_due_to_error()

    def _acquire_sequenced_stack(self, region_id, current_path, fov, af_succeeded: bool) -> None:
        """One FOV's hardware-sequenced stack (_acquire_stack_in_bursts). An error out of it still ends the run,
        after the piezo is put back where the FOV was anchored. A flat program drives no axis: nothing was
        moved, so nothing is put back (and a system without a piezo has no piezo position to read)."""
        if not self._stack_plan.drives_piezo:
            self._acquire_stack_in_bursts(region_id, current_path, fov, af_succeeded)
            return
        stack_bottom_um = self.z_piezo_um
        try:
            self._acquire_stack_in_bursts(region_id, current_path, fov, af_succeeded)
        except Exception as stack_error:
            self._put_piezo_back_after_stack_error(stack_bottom_um, stack_error)
            raise

    def _put_piezo_back_after_stack_error(self, stack_bottom_um: float, stack_error: Exception) -> None:
        """An error is on its way out of a hardware-sequenced stack (the upload was refused, the camera is gone).
        The piezo can be anywhere in the stack - a failed run leaves it at the plane it stopped at - while the
        cache says the stack's bottom, and From Center has not climbed back: put it where the FOV was anchored,
        as every other way out of the stack does, so that the next acquisition starts where the cache says.
        Not under a controller that may still be running the stack. Never raises: the stack's error is the one
        that ends the run."""
        try:
            if self.hardware_sequence_unresolved():
                return
            self.z_piezo_um = stack_bottom_um
            self.piezo.move_to(stack_bottom_um)
            if self.NZ > 1 and self.z_stacking_config == "FROM CENTER":
                self.move_z_back_after_stack(0)
        except Exception as restore_error:
            self._log.error(
                f"The piezo could not be put back after the hardware-sequenced stack ended on an error: "
                f"{restore_error!r}. The stack's error: {stack_error!r}"
            )

    def _acquire_stack_in_bursts(self, region_id, current_path, fov, af_succeeded: bool) -> None:
        """One FOV's stack as hardware-sequenced bursts: one (CHANNEL FIRST) or one per channel (Z FIRST).

        Between Z FIRST bursts the host does what the software Z FIRST loop does between channels:
        that channel's exposure, gain and emission filter, and laser AF per stack when asked for. The
        controller returns the piezo to the stack start after every burst, so each burst starts there
        (or where the per-stack AF left it). A flat program (one plane) drives no axis: the piezo, when
        there is one, stays where the host left it. The per-z bookkeeping (coordinates rows, AF counter)
        is written after the first burst only, as the software loop does in its first channel's pass.

        A stack on the Z stepper differs in who brings Z back. Its program ends on the top plane (the way down
        reverses the screw, and the controller cannot take out the backlash), so the worker makes the compensated
        return to the stack bottom after every burst, good or failed, and the stage rests there: the next burst
        starts from the bottom with no move, unless something gave Z a new reference meanwhile
        (_ensure_at_stepper_stack_bottom). A return that fails raises StackReturnFailed, which stops the
        acquisition (acquire_at_position). Every plane is recorded at the controller's own target for it.
        """
        configs = self.selected_configurations
        dz_um = self.deltaZ * 1000
        stepper = self._stack_plan.drives_stepper
        acquire_pos = self.stage.get_pos()
        if not stepper and (self.do_reflection_af or self.do_autofocus) and self.Nt > 1:
            self._last_time_point_z_pos[(region_id, fov)] = acquire_pos.z_mm

        for burst_index, plan in enumerate(self._sequenced_bursts):
            if self.abort_requested_fn():
                self.handle_acquisition_abort(current_path)
                return
            burst_configs = [configs[index] for index in plan.channel_indices]
            # A burst of one channel of a multi-channel program selects it in SEQ_RUN; a burst of the
            # whole program (CHANNEL FIRST, or a single-channel acquisition) runs it as is.
            channel = plan.channel_indices[0] if len(plan.channel_indices) == 1 and len(configs) > 1 else None
            if burst_index > 0 and self.laser_af_per_stack and self.do_reflection_af:
                if stepper:
                    # Prepared below, from the new anchor (or it stays on its bottom after a failed one).
                    af_succeeded = self._re_anchor_before_stack(
                        burst_configs[0], region_id, fov, af_succeeded, prepare_stack=False
                    )
                else:
                    af_succeeded = self._re_anchor_before_stack(burst_configs[0], region_id, fov, af_succeeded)
            stack: Optional[StepperStack] = None
            if stepper:
                stack = self._ensure_at_stepper_stack_bottom()
                stack_start = stack.stack_start  # the raw Z counter on the bottom: the controller steps from it
                start_um = None
                if burst_index == 0 and (self.do_reflection_af or self.do_autofocus) and self.Nt > 1:
                    # The focus the stack was prepared from, not the bottom the stage rests on.
                    self._last_time_point_z_pos[(region_id, fov)] = stack.z_ref_mm
            else:
                start_um = self.z_piezo_um if self.use_piezo else None  # the software path's idiom; None: no piezo
                stack_start = self._stack_plan.start_dac(start_um)  # 0 for a flat program: the controller ignores it
            self._ensure_set_up_for_burst(burst_configs)
            self._ensure_uploaded(self._burst_program())

            def plane_position(z_level: int) -> squid.abc.Pos:
                """Where the stage is for a plane: it does not move in a piezo or flat burst; a stepper burst puts
                it on the controller's target for the layer (whole microsteps from the bottom)."""
                if stack is None:
                    return acquire_pos
                z_mm = self._stack_plan.stepper_plane_z_mm(stack_start, z_level, dz_um)
                return acquire_pos.model_copy(update={"z_mm": z_mm})

            def captures() -> List[CaptureInfo]:
                return [
                    CaptureInfo(
                        position=plane_position(z_level),
                        z_index=z_level,
                        capture_time=time.time(),
                        z_piezo_um=(
                            None if start_um is None else self._stack_plan.piezo_plane_z_um(start_um, z_level, dz_um)
                        ),
                        configuration=configs[config_idx],
                        save_directory=current_path,
                        file_id=f"{region_id}_{fov:0{FILE_ID_PADDING}}_{z_level:0{FILE_ID_PADDING}}",
                        region_id=region_id,
                        fov=fov,
                        configuration_idx=config_idx,
                        time_point=self.time_point,
                    )
                    for z_level in range(self.NZ)
                    for config_idx in plan.channel_indices
                ]

            which = f"region {region_id} fov {fov} burst {burst_index + 1}/{len(self._sequenced_bursts)}"
            frames = None
            attempt = 0
            while frames is None:
                attempt += 1
                self._log.info(f"Hardware sequence: {which}, attempt {attempt}.")
                try:
                    frames, reason = self._run_sequenced_burst(captures(), stack_start, channel)
                except ControllerDidNotStop as e:
                    # The controller may still be running the program: the camera is its, and so is the piezo
                    # or the Z stepper when the program drives it (no return to the bottom, and no bottom held).
                    self._stepper_stack = None
                    self._ask_user_to_intervene(
                        intervention_message(region_id=region_id, fov=fov, attempts=attempt, last_reason=str(e))
                    )
                    return
                if frames is not None:
                    break
                # A failed run leaves the piezo where the controller stopped it (the engine's fail() does not
                # return to the start; Done and a cancel do) while the cache still says the stack start. Put it
                # back before anything else, an abort included: the next acquisition starts where the cache says.
                # A flat program never drove it, so there is nothing to put back.
                if self._stack_plan.drives_piezo:
                    self.piezo.move_to(start_um)
                # A stepper is where the run ended (a failed run stops it, a cancelled one finishes its step):
                # back to the bottom, compensated, before the retry decision and on an abort alike.
                if stack is not None:
                    self._return_to_stepper_stack_bottom(stack)
                if self.abort_requested_fn():
                    break
                # O1 (Hongquan, 2026-09-20): retry, retry again, then ask the user to intervene.
                if outcome_after_failed_burst(attempt) == BurstOutcome.ASK_USER:
                    self._ask_user_to_intervene(
                        intervention_message(region_id=region_id, fov=fov, attempts=attempt, last_reason=reason)
                    )
                    return
                self._log.warning(f"Retrying {which} (hardware-sequenced), attempt {attempt + 1}.")

            if frames is None:  # user abort during the burst
                self.handle_acquisition_abort(current_path)
                return

            # The burst is validated: only now do its frames reach the save / display pipeline - on the
            # dispatcher's thread, so the stage move, autofocus and the next burst do not wait for the
            # save queue (it blocks: the pending-jobs cap is smaller than a burst).
            self._burst_dispatcher.submit((frames, fov * self.NZ * len(configs) + plan.channel_indices[0] * self.NZ))

            if burst_index == 0:
                frames_per_plane = len(plan.channel_indices)
                for z_level in range(self.NZ):
                    if self._stack_plan.drives_piezo:
                        # the coordinates table records the piezo z per level, where the controller put it
                        self.z_piezo_um = self._stack_plan.piezo_plane_z_um(start_um, z_level, dz_um)
                    # ... and the time the plane was imaged, not the time the burst was over: its last frame's
                    # arrival (frames come z outer, channels inner), where the software path writes the row.
                    plane_imaged_s = frames[(z_level + 1) * frames_per_plane - 1][1].capture_time
                    self.update_coordinates_dataframe(
                        region_id, z_level, plane_position(z_level), fov, time_s=plane_imaged_s
                    )
                    self.af_fov_count = self.af_fov_count + 1
            if self._stack_plan.drives_piezo:
                self.z_piezo_um = start_um  # the controller returned the piezo to the start of the burst
            if stack is not None:
                # The program ended on the top plane. After the frames were handed over: a return that fails
                # stops the acquisition, and what was imaged before it is good data.
                self._return_to_stepper_stack_bottom(stack)
        self.callbacks.signal_current_fov(acquire_pos.x_mm, acquire_pos.y_mm)

        if self.abort_requested_fn():
            self.handle_acquisition_abort(current_path)

    def _ensure_at_stepper_stack_bottom(self) -> StepperStack:
        """The stage on the bottom of the stepper stack to run next, with the raw Z counter there.

        The bottom held from the burst before is reused, with no move, while Z has no new reference and the
        counter still reads it. With none held, where Z is now is the reference: the stack is prepared from it
        (From Center: the compensated move half a stack down) and the counter is read after that move has
        completed, which is exact - a completed move ends on its target.

        A bottom is held but the counter reads something else: Z was moved from outside while the stage rested
        there (the focus wheel, which the controller locks only during a move or a sequence). That is the user
        moving the focus, so the reference moves by as much - where Z is now is NOT a focus, it is the old
        bottom shifted. The stage goes to the shifted reference and the stack is prepared from it as any other,
        so it comes to the new bottom the compensated way whichever way the wheel was turned."""
        self.wait_till_operation_is_completed()
        held = self._stepper_stack
        counter = self.microcontroller.get_pos()[2]
        if held is not None and counter == held.stack_start:
            return held
        if held is None:
            z_ref_mm = self.stage.get_pos().z_mm
        else:
            z_ref_mm = self._reference_of_held_stack(held, counter)
            self._stepper_stack = None  # none is held while the stage is on its way
            self.stage.move_z_to(z_ref_mm)
        self.prepare_z_stack()
        self.wait_till_operation_is_completed()
        stack = StepperStack(z_ref_mm=z_ref_mm, stack_start=self.microcontroller.get_pos()[2])
        self._stepper_stack = stack
        z_axis = self.stage.get_config().Z_AXIS
        bottom_mm = z_axis.convert_to_real_units(stack.stack_start)
        if not self._stepper_floor_warned and bottom_mm - z_axis.MIN_POSITION < _Z_BACKLASH_OVERSHOOT_MM:
            self._stepper_floor_warned = True
            self._log.warning(
                f"The stack bottom ({bottom_mm:.4f} mm) is within {_Z_BACKLASH_OVERSHOOT_MM * 1000:.0f} um of the Z "
                f"axis's lower limit ({z_axis.MIN_POSITION:.4f} mm): the stage cannot overshoot below it, so the "
                "return to the bottom after each burst is not fully backlash-compensated."
            )
        return stack

    def _reference_of_held_stack(self, held: StepperStack, counter: int) -> float:
        """The reference (mm) of the stack held, with the stage resting at `counter`: the one it was prepared
        from, moved by as much as Z was moved from outside since (the focus wheel) - logged when it was."""
        if counter == held.stack_start:
            return held.z_ref_mm
        moved_mm = self.stage.get_config().Z_AXIS.convert_to_real_units(counter - held.stack_start)
        z_ref_mm = held.z_ref_mm + moved_mm
        self._log.info(
            f"Z was moved by {moved_mm * 1000:+.2f} um from outside the acquisition while the stage rested on "
            f"the stack bottom; the stack reference moves with it, to {z_ref_mm:.4f} mm."
        )
        return z_ref_mm

    def _go_up_to_held_reference(self) -> None:
        """Before a per-FOV autofocus of a stepper-sequenced run: from the stack bottom the stage rests on, up
        to the reference of that stack - the focus of the FOV before, where a software-sequenced run is when its
        autofocus starts. From the bottom of a From Center stack the focus is half a stack away, which can be
        further than a contrast autofocus searches (it would end on the edge of its search, and that edge would
        be the next reference).

        The stack stays held: a laser autofocus that fails goes back down onto its bottom (the compensated
        return), one that succeeds gives Z a new reference. An upward move: nothing to compensate. From Bottom:
        the reference is the bottom, nothing moves."""
        held = self._stepper_stack
        self.wait_till_operation_is_completed()
        counter = self.microcontroller.get_pos()[2]
        z_ref_mm = self._reference_of_held_stack(held, counter)
        if counter != held.stack_start:  # moved from outside: the stack held is the one shifted by as much
            self._stepper_stack = StepperStack(z_ref_mm=z_ref_mm, stack_start=counter)
        if self.stage.get_config().Z_AXIS.convert_real_units_to_ustep(z_ref_mm) == counter:
            return
        self.stage.move_z_to(z_ref_mm)
        self._sleep(squid.stage.utils.z_stabilization_time_s())

    def _return_to_stepper_stack_bottom(self, stack: StepperStack) -> None:
        """Bring the stage back onto the stack bottom, wherever a burst or a failed autofocus left it.

        An absolute, blocking move: going down, the stage overshoots and comes back up, so it rests on the flank
        every host move rests on and the next burst steps from there. The counter must then read the bottom
        again; anything else (the move raised or timed out, the counter is off) raises StackReturnFailed: the
        next planes would not be where the metadata says. No move when the counter already reads the bottom
        (a run the controller refused, an autofocus that moved nothing): nothing reversed the screw."""
        z_axis = self.stage.get_config().Z_AXIS
        try:
            self.wait_till_operation_is_completed()
            if self.microcontroller.get_pos()[2] == stack.stack_start:
                return
            self.stage.move_z_to(z_axis.convert_to_real_units(stack.stack_start))
            self.wait_till_operation_is_completed()
        except Exception as e:
            raise StackReturnFailed(f"the move back failed: {e}") from e
        counter = self.microcontroller.get_pos()[2]
        if counter != stack.stack_start:
            raise StackReturnFailed(f"the Z counter reads {counter}, the stack bottom is {stack.stack_start}")

    def _climb_to_stack_reference(self) -> None:
        """At the end of a stepper-sequenced run: from the bottom the stage rests on, up to the reference that
        stack was prepared from (an upward move: nothing to compensate). Only from the bottom: when the worker
        holds none (Z has a new reference, a return failed, the controller did not stop) or Z is somewhere
        else, nothing moves."""
        stack, self._stepper_stack = self._stepper_stack, None
        if stack is None:
            return
        self.wait_till_operation_is_completed()
        if self.microcontroller.get_pos()[2] != stack.stack_start:
            return
        if self.stage.get_config().Z_AXIS.convert_real_units_to_ustep(stack.z_ref_mm) == stack.stack_start:
            return  # From Bottom: the reference is the bottom
        self.stage.move_z_to(stack.z_ref_mm)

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
                    if self._stepper_stack is not None:
                        self._go_up_to_held_reference()  # the search starts from the focus, not the stack bottom
                    self.autofocusController.autofocus()
                    self.autofocusController.wait_till_autofocus_has_completed()
                    self._stepper_stack = None  # Z has a new reference
        else:
            self._log.info("laser reflection af")
            if self._stepper_stack is not None:
                self._go_up_to_held_reference()  # the attempt starts from the focus, not the stack bottom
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
        if af_succeeded:
            self._stepper_stack = None  # Z has a new reference
        elif self._stepper_stack is not None:
            # A failed autofocus gives no new focus. The stepper stack held from before stands: back onto its
            # bottom from wherever the attempt left Z (taking that as a reference would shift the stack).
            self._return_to_stepper_stack_bottom(self._stepper_stack)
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

    def _re_anchor_before_stack(
        self, config, region_id, fov, af_succeeded: bool, *, prepare_stack: bool = True
    ) -> bool:
        """Z First "AF per stack": laser AF before this later channel's stack, at the stack start (the
        bottom for From Center: on an inverted microscope the reflection comes off the coverslip there).

        Returns the af_succeeded to use for this channel: True after a successful re-AF (a verified anchor,
        even if the FOV's per-FOV AF had failed), else the FOV's current value (the previous anchor stands and
        the channel offset is still applied from it).

        prepare_stack=False: the caller prepares the stack itself from the new anchor (a stepper-sequenced stack).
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
            if prepare_stack:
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
            self._image_callback_idle.clear()
            with self._timing.get_timer("_image_callback"):
                self._log.debug(f"In Image callback for frame_id={camera_frame.frame_id}")
                # One decision, under the batch's own lock: the frame is paired with the next capture of the
                # batch queued for the run of the camera stream it was read in, or with nothing. The worker may
                # give a batch up, restart the stream and queue the retry's batch while this callback is already
                # running (a failed burst's resync); the frame then finds a batch of a later run and is refused.
                pairing = self._pending_captures.take(
                    camera_frame.frame_id, stream_generation=camera_frame.stream_generation
                )
                if pairing is None:
                    self._log_unpaired_frame(camera_frame)
                    return
                info, deliver = pairing

                # Ready for the next trigger once every expected frame arrived: the one frame of
                # an ordinary capture, or all N of a hardware-sequenced burst.
                if self._pending_captures.empty:
                    self._ready_for_next_trigger.set()

                image = camera_frame.frame
                if not camera_frame or image is None:
                    self._log.warning("image in frame callback is None. Something is really wrong, aborting!")
                    self._abort_due_to_error()
                    return

                # To the sink of the batch the frame was paired from: an ordinary capture dispatches at once; a
                # hardware-sequenced burst collects, so nothing is saved until the whole burst is validated.
                deliver(camera_frame, info)

        finally:
            self._image_callback_idle.set()

    def _log_unpaired_frame(self, camera_frame: CameraFrame) -> None:
        """A frame no capture was waiting for is ignored; say why."""
        current_run = self.camera.stream_generation()
        queued_run = self._pending_captures.stream_generation
        if camera_frame.stream_generation != current_run:
            # The driver had already read it when the stream was restarted (a failed burst's resync): a
            # frame of the run before, delivered after. Nothing of that run may be paired with a capture.
            self._log.warning(
                f"Ignoring frame {camera_frame.frame_id}: it is from run {camera_frame.stream_generation} of the "
                f"camera stream, which was restarted since (now run {current_run})."
            )
        elif queued_run is not None and queued_run != camera_frame.stream_generation:
            # The stream was restarted under a queued burst, and not by the worker (the camera or its driver
            # recovered on its own). The burst's frames are suspect: it times out and is retried.
            self._log.warning(
                f"Ignoring frame {camera_frame.frame_id} of run {camera_frame.stream_generation} of the camera "
                f"stream: the queued captures are for run {queued_run}, and the stream was restarted under them."
            )
        elif self._ready_for_next_trigger.is_set():
            self._log.warning("Got an image in the image callback, but we didn't send a trigger.  Ignoring the image.")
        else:
            # Between the worker giving the captures up (a failed burst, the end of the acquisition) and it
            # marking itself ready: the frame is late for a batch that no longer exists.
            self._log.warning(f"Ignoring frame {camera_frame.frame_id}: the capture it was for was given up.")

    def _dispatch_frame(self, camera_frame: CameraFrame, info: CaptureInfo):
        """Hand one paired frame to the save / display pipeline (the default frame sink)."""
        image = camera_frame.frame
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
                job = self._create_job(job_class, info, image)
                if job is None:
                    continue  # Skip if job creation returns None (e.g., downsampled views disabled for this image)
                if job_runner is not None:
                    if not job_runner.dispatch(job):
                        self._log.error("Failed to dispatch multiprocessing job!")
                        self._abort_due_to_error()
                        return
                else:
                    try:
                        # NOTE(imo): We don't have any way of people using results, so for now just
                        # grab and ignore it.
                        result = job.run()
                    except Exception:
                        self._log.exception("Failed to execute job, abandoning acquisition!")
                        self._abort_due_to_error()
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

    def _frame_wait_timeout_s(self):
        return (self.camera.get_total_frame_time() / 1e3) + 10

    def acquire_camera_image(
        self, config, file_ID: str, current_path: str, k: int, region_id: int, fov: int, config_idx: int
    ):
        if not self._config_already_applied(config):
            self._select_config(config)

        # trigger acquisition (including turning on the illumination) and read frame
        camera_illumination_time = self.camera.get_exposure_time()
        if self.liveController.trigger_mode == TriggerMode.SOFTWARE:
            self.liveController.turn_on_illumination()
            self.wait_till_operation_is_completed()
            camera_illumination_time = None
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
            with self._timing.get_timer("backpressure.wait_for_capacity"):
                got_capacity = self._backpressure.wait_for_capacity()
                if not got_capacity:
                    self._log.error(
                        f"Backpressure timeout - disk I/O cannot keep up. Stats: {self._backpressure.get_stats()}"
                    )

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
            # Queued for no particular run of the camera stream: an ordinary capture follows the camera. The
            # trigger below may restart the stream under it (a confocal unit re-arms the camera after a stalled
            # scan, then scans again, and the frame comes from the new run). Only a hardware-sequenced burst,
            # which the worker itself gives up and retries after a restart, is pinned to its run.
            self._pending_captures.expect([current_capture_info], stream_generation=None, deliver=self._dispatch_frame)
        with self._timing.get_timer("send_trigger"):
            try:
                self.camera.send_trigger(illumination_time=camera_illumination_time)
            except ConfocalScanFailedError as e:
                # No frame will come for this image: abort now, with the reason, rather than waiting out the
                # frame timeout. Returning (not raising) keeps the z stack's cleanup, so Z still goes back.
                self._log.error(f"Aborting the acquisition: {e}")
                self._pending_captures.drop_remaining()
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
        # Save coordinates.csv
        self.coordinates_pd.to_csv(os.path.join(current_path, "coordinates.csv"), index=False, header=True)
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
