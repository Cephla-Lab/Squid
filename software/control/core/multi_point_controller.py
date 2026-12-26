import dataclasses
import json
import math
import os
import pathlib
import tempfile
import threading
import time
import yaml
from contextlib import contextmanager
from datetime import datetime
from enum import Enum
from threading import Thread
from typing import Any, Callable, Dict, Optional, Tuple

import numpy as np
import pandas as pd

from control import utils, utils_acquisition
import control._def
from control.core.auto_focus_controller import AutoFocusController
from control.core.multi_point_utils import (
    MultiPointControllerFunctions,
    ScanPositionInformation,
    AcquisitionParameters,
    piezo_z_range_problem,
)
from control.core.scan_coordinates import ScanCoordinates
from control.core.laser_auto_focus_controller import LaserAutofocusController
from control.core.live_controller import LiveController
from control.microscope import Microscope
from control.core.multi_point_worker import MultiPointWorker
from control.core.objective_store import ObjectiveStore
from control.core.memory_profiler import MemoryMonitor, log_memory
from control.microcontroller import Microcontroller
from control.piezo import PiezoStage
from squid.abc import CameraFrame, AbstractCamera, AbstractStage
from squid.stage.reservation import StageMotionHold, StageMotionRefused
import squid.acquisition_state
from squid.exceptions import SquidTimeout
import squid.logging
from control.acquisition_history_recorder import NullAcquisitionHistoryRecorder

# What a running acquisition holds the stage-motion reservation as (Microscope.stage_motion)
ACQUISITION_RUNNING = "an acquisition is running"
# Why starts cannot be reserved while a starter is between its first change for a run and its
# run_acquisition() (MultiPointController.preparing_a_start)
START_IN_PREPARATION = "a run is being started"


@dataclasses.dataclass(frozen=True)
class StartClaim:
    """What a starter is told when it begins to prepare a run (MultiPointController.preparing_a_start)."""

    refusal: Optional[str]  # why it must not go on (starts are reserved for another starter); None: it may

    @property
    def allowed(self) -> bool:
        return self.refusal is None


NoOpCallbacks = MultiPointControllerFunctions(
    signal_acquisition_start=lambda *a, **kw: None,
    signal_acquisition_finished=lambda *a, **kw: None,
    signal_new_image=lambda *a, **kw: None,
    signal_current_configuration=lambda *a, **kw: None,
    signal_current_fov=lambda *a, **kw: None,
    signal_overall_progress=lambda *a, **kw: None,
    signal_region_progress=lambda *a, **kw: None,
)


# Local alias kept for diff stability. The shared helper now lives in
# control.utils.serialize_for_yaml.
from control.utils import serialize_for_yaml as _serialize_for_yaml  # noqa: E402


def _save_acquisition_yaml(
    params: "AcquisitionParameters",
    experiment_path: str,
    region_shapes: dict = None,
    widget_type: str = "wellplate",
    objective_info: dict = None,
    wellplate_format: str = None,
    scan_size_mm: float = 0.0,
    overlap_percent: float = 10.0,
    protocol: Optional[dict] = None,
) -> None:
    """Save acquisition parameters to YAML file.

    Args:
        params: AcquisitionParameters dataclass
        experiment_path: Path to experiment folder
        region_shapes: Optional dict of {region_id: shape} from ScanCoordinates
        widget_type: "wellplate" or "flexible"
        objective_info: Dict with objective name, magnification, pixel_size_um
        wellplate_format: String like "384 well plate" or None
        scan_size_mm: Scan size in mm (for wellplate mode)
        overlap_percent: FOV overlap percentage
    """
    # Build common sections
    yaml_dict = {
        "acquisition": {
            "experiment_id": params.experiment_ID,
            "start_time": params.acquisition_start_time,
            "widget_type": widget_type,
            "xy_mode": params.xy_mode,
            "skip_saving": params.skip_saving,
        },
        "objective": objective_info or {},
        "sample": {
            "wellplate_format": wellplate_format,
        },
        "z_stack": {
            "nz": params.NZ,
            "delta_z_mm": params.deltaZ,
            "config": params.z_stacking_config,
            "order": params.z_stack_order,
            "z_range_mm": _serialize_for_yaml(params.z_range) if params.z_range else None,
            "piezo_z_range_um": _serialize_for_yaml(params.piezo_z_range_um) if params.piezo_z_range_um else None,
            "use_piezo": params.use_piezo,
        },
        "time_series": {
            "nt": params.Nt,
            "delta_t_s": params.deltat,
        },
        "autofocus": {
            "contrast_af": params.do_autofocus,
            "laser_af": params.do_reflection_autofocus,
            "laser_af_per_stack": params.laser_af_per_stack,
        },
        "channels": [_serialize_for_yaml(ch) for ch in params.selected_configurations],
    }

    # Add widget-specific scan section
    if widget_type == "wellplate" and params.fov_pattern:
        # Schema v2: a run whose regions were made from a named per-well FOV pattern is recorded as the wells and
        # that pattern. X and Y are derived again from the plate when the file is run (the core service). Every
        # other run keeps the form below, with each region's own FOV list.
        yaml_dict["wellplate_scan"] = {
            "wells": list(params.scan_position_information.scan_region_names),
            "fov_pattern": _serialize_for_yaml(params.fov_pattern),
        }
    elif widget_type == "wellplate":
        yaml_dict["wellplate_scan"] = {
            "scan_size_mm": scan_size_mm,
            "overlap_percent": overlap_percent,
            "regions": [
                {
                    "name": name,
                    "center_mm": _serialize_for_yaml(center),
                    "shape": region_shapes.get(name) if region_shapes else None,
                    "fovs": [
                        _serialize_for_yaml(c)
                        for c in params.scan_position_information.scan_region_fov_coords_mm.get(name, [])
                    ],
                }
                for name, center in zip(
                    params.scan_position_information.scan_region_names,
                    params.scan_position_information.scan_region_coords_mm,
                )
            ],
        }
    else:  # flexible
        yaml_dict["flexible_scan"] = {
            "nx": params.NX,
            "ny": params.NY,
            "delta_x_mm": params.deltaX,
            "delta_y_mm": params.deltaY,
            "overlap_percent": overlap_percent,
            "positions": [
                {
                    "name": name,
                    "center_mm": _serialize_for_yaml(center),
                    "fovs": [
                        _serialize_for_yaml(c)
                        for c in params.scan_position_information.scan_region_fov_coords_mm.get(name, [])
                    ],
                }
                for name, center in zip(
                    params.scan_position_information.scan_region_names,
                    params.scan_position_information.scan_region_coords_mm,
                )
            ],
        }

    # Add remaining common sections
    yaml_dict["mosaic_view"] = {
        "save_overview": control._def.SAVE_DOWNSAMPLED_OVERVIEW,
        "save_well_images": control._def.SAVE_DOWNSAMPLED_WELL_IMAGES,
        "resolution_um": control._def.MOSAIC_VIEW_TARGET_PIXEL_SIZE_UM,
    }
    yaml_dict["plate"] = {
        "num_rows": params.plate_num_rows,
        "num_cols": params.plate_num_cols,
    }

    if protocol:
        yaml_dict["protocol"] = protocol

    yaml_path = os.path.join(experiment_path, "acquisition.yaml")
    try:
        with open(yaml_path, "w", encoding="utf-8") as f:
            f.write(f"# Acquisition Parameters - {params.experiment_ID}\n\n")
            yaml.dump(yaml_dict, f, default_flow_style=False, sort_keys=False, allow_unicode=True)
    except (OSError, yaml.YAMLError) as exc:
        _log = squid.logging.get_logger(__name__)
        _log.error("Failed to write acquisition YAML file '%s': %s", yaml_path, exc)


class MultiPointController:
    def __init__(
        self,
        microscope: Microscope,
        live_controller: LiveController,
        autofocus_controller: AutoFocusController,
        objective_store: ObjectiveStore,
        callbacks: MultiPointControllerFunctions,
        scan_coordinates: Optional[ScanCoordinates] = None,
        laser_autofocus_controller: Optional[LaserAutofocusController] = None,
        alignment_widget=None,
    ):
        super().__init__()
        self._log = squid.logging.get_logger(self.__class__.__name__)
        self._alignment_widget = alignment_widget  # Optional AlignmentWidget for coordinate offset
        self.microscope: Microscope = microscope
        self.camera: AbstractCamera = microscope.camera
        self.stage: AbstractStage = microscope.stage
        self.piezo: Optional[PiezoStage] = microscope.addons.piezo_stage
        self.microcontroller: Microcontroller = microscope.low_level_drivers.microcontroller
        self.liveController: LiveController = live_controller
        self.autofocusController: AutoFocusController = autofocus_controller
        self.laserAutoFocusController: LaserAutofocusController = laser_autofocus_controller
        self.objectiveStore: ObjectiveStore = objective_store
        self.callbacks: MultiPointControllerFunctions = callbacks
        self.multiPointWorker: Optional[MultiPointWorker] = None
        self.thread: Optional[Thread] = None
        self._per_acq_log_handler = None
        self._memory_monitor: Optional[MemoryMonitor] = None
        self._slack_notifier = None  # Optional SlackNotifier for notifications

        # Pre-warm job runner subprocess at controller init (reduces acquisition start delay)
        # Backpressure values (tuple) are created here and shared with both the pre-warmed runner
        # and the BackpressureController in the worker, ensuring consistent tracking.
        self._prewarmed_job_runner: Optional["JobRunner"] = None
        self._prewarmed_bp_values: Optional["BackpressureValues"] = None
        if control._def.Acquisition.USE_MULTIPROCESSING:
            self._start_prewarmed_job_runner()

        self.NX = 1
        self.deltaX = control._def.Acquisition.DX
        self.NY = 1
        self.deltaY = control._def.Acquisition.DY
        self.NZ = 1
        # TODO(imo): Switch all to consistent mm units
        self.deltaZ = control._def.Acquisition.DZ / 1000
        self.Nt = 1
        self.deltat = 0

        self.do_autofocus = False
        self.do_reflection_af = False
        # GUI-facing default: OFF, so the per-channel Z-offset applies only when the user
        # opts in (the GUI checkbox seeds this flag on construction). build_params() copies
        # this flag into AcquisitionParameters.apply_channel_offset at acquisition time, so
        # the two are coupled at runtime; only the dataclass *default* stays True, as the
        # direct-constructor contract for TCP/MCP callers that build AcquisitionParameters
        # without going through this controller.
        self.apply_channel_offset = False
        self.laser_af_per_stack = False
        self.display_resolution_scaling = control._def.Acquisition.IMAGE_DISPLAY_SCALING_FACTOR
        self.use_piezo = control._def.MULTIPOINT_USE_PIEZO_FOR_ZSTACKS
        self.experiment_ID = None
        # Outcome of the last run_acquisition(): None while in flight; "completed" |
        # "completed_with_errors" | "user_abort" | "error" from the worker, or "failed_to_start" when the
        # run never launched a worker. Read by finished-callback consumers (no payload on the signal).
        self.last_end_reason: Optional[str] = None
        self.last_image_count: int = 0
        self.protocol_info: Optional[dict] = None  # fluidics protocol context for the next run's acquisition.yaml
        # Acquisition history (the Gallery): the GUI installs a real recorder; the id is the running run's entry.
        self.history_recorder = NullAcquisitionHistoryRecorder()
        self._history_entry_id: Optional[str] = None
        self._starting = False  # a run_acquisition call is between its refusals and its worker thread
        # The stage-motion reservation held by the run under way (Microscope.stage_motion): taken before the start
        # blocker, given back when the run ends or its start fails. Why the last start was refused, or None.
        self._stage_motion_hold: Optional[StageMotionHold] = None
        self.last_start_refusal: Optional[str] = None
        self._expected_image_count = 0
        self.use_manual_focus_map = False
        self.base_path = None
        self.skip_saving = False
        self.xy_mode = "Current Position"
        self.widget_type = "wellplate"  # "wellplate" or "flexible"
        self.scan_size_mm = 0.0  # For wellplate mode: size of scan area per region
        self.overlap_percent = 10.0  # FOV overlap percentage

        self.focus_map = None
        self.region_laser_af_offsets = {}
        # Two more that only one run carries, as the offsets above: run_acquisition hands each to its run and forgets
        # it. The schema v2 FOV pattern the run's regions were made from (for its acquisition.yaml), and the request
        # to find the focus plane before the run's first FOV (set_focus_plane_for_next_run).
        self.fov_pattern = None
        self.focus_plane_for_next_run = False
        # True from the moment a run has found its focus plane until the autofocus controller's own map is put back
        self._focus_plane_made_for_run = False
        self.gen_focus_map = False
        # Optional check run before every start (GUI widgets, workflow runner, TCP server), once the run holds the
        # stage: returns why the acquisition must not start now, or None. A Z lift system uses it to refuse a start
        # while the lift is moving.
        self.start_blocker: Optional[Callable[[], Optional[str]]] = None
        # (starter, reason) while starts are reserved for one starter (reserve_starts), else None. One assignment sets
        # both, so that a reader on another thread never sees one without the other.
        self._starts_reserved: Optional[Tuple[str, str]] = None
        # Asked by reserve_starts(): why starts cannot be reserved now for a reason only the window knows (it is
        # in a workflow or a fluidics protocol, whose next run would be taken from it). On the reserver's thread.
        self.reservation_blocker: Optional[Callable[[], Optional[str]]] = None
        self._starts_in_preparation = 0  # see preparing_a_start
        self._preparation_lock = threading.Lock()
        self.focus_map_storage = []
        self.already_using_fmap = False
        self.selected_configurations = []
        self.scanCoordinates = scan_coordinates
        self.old_images_per_page = 1
        self.z_range: Tuple[float, float] = None
        self.piezo_z_range_um: Optional[Tuple[float, float]] = None
        self.z_stacking_config = control._def.Z_STACKING_CONFIG
        self.z_stack_order = control._def.Z_STACK_ORDER

        self._start_position: Optional[squid.abc.Pos] = None

    @property
    def history_entry_id(self) -> Optional[str]:
        """The acquisition history entry of the running acquisition, or None."""
        return self._history_entry_id

    def _record_failed_start(
        self,
        reason: str,
        acquire_current_fov: bool,
        run_protocol_info: Optional[dict],
        *,
        own_entry_id: Optional[str],
    ) -> None:
        """Record in the acquisition history a start that never launched a worker. own_entry_id is the entry this
        call recorded as started (None when it never got that far): it is finished as failed and forgotten. Without
        one, a failed start of its own is recorded and the entry id then held is left alone: it belongs to a run still
        in progress (a Snap refused by the start blocker, or failing before its own entry, while a flexible
        acquisition runs)."""
        try:
            if own_entry_id is not None:
                self.history_recorder.finished(
                    own_entry_id, reason, images=0, expected_images=self._expected_image_count
                )
            else:
                self.history_recorder.failed_start(
                    os.path.join(self.base_path, self.experiment_ID) if self.experiment_ID else None,
                    reason,
                    snap=acquire_current_fov,
                    skip_saving=self.skip_saving,
                    protocol=run_protocol_info,
                )
        except Exception:
            self._log.exception("Failed to record the failed acquisition start in the acquisition history")
        finally:
            if own_entry_id is not None and self._history_entry_id == own_entry_id:
                self._history_entry_id = None

    def _another_acquisition_in_progress(self) -> bool:
        """True while a start is between its refusals and its worker thread, or a worker thread is running: a start
        refused or failing then belongs to a second caller (Snap Images during a flexible acquisition), not to the run
        in progress. A start holding the stage counts too: it takes the stage before it marks itself starting."""
        return (
            self._starting
            or self.microscope.stage_motion.holder == ACQUISITION_RUNNING
            or (self.thread is not None and self.thread.is_alive())
        )

    def _signal_failed_start(self, another_run_holds_the_stage: bool = False) -> None:
        """Tell the callers a start went nowhere, so the UI they put into its acquiring state is released. Not while
        another acquisition is being started or is running: acquisition_finished would end the GUI's acquiring state
        (and the Gallery's pause, and its Z lift claim) under a run still going, and that run reports its own end.
        another_run_holds_the_stage: this start was refused because another start holds the stage, which it takes
        before it marks itself starting."""
        if another_run_holds_the_stage or self._another_acquisition_in_progress():
            self._log.warning("A start failed while an acquisition is in progress; that run reports its own end")
            return
        try:
            self.callbacks.signal_acquisition_finished()
        except Exception:
            self._log.exception("acquisition_finished callback failed after a failed acquisition start")

    def _end_refused_start(
        self, acquire_current_fov: bool, run_protocol_info: Optional[dict], another_run_holds_the_stage: bool = False
    ) -> None:
        """Close out a start refused before anything was prepared: record it and tell the callers."""
        self.last_end_reason = "failed_to_start"
        self._record_failed_start(self.last_end_reason, acquire_current_fov, run_protocol_info, own_entry_id=None)
        self._signal_failed_start(another_run_holds_the_stage)

    def _start_prewarmed_job_runner(self):
        """Start a job runner subprocess that warms up in the background.

        This reduces acquisition start delay by having the subprocess already
        running when the user clicks 'Start Acquisition'.

        Also creates backpressure values that will be used by both the
        pre-warmed runner and the BackpressureController in the worker.

        Known limitation: Pre-warming for the NEXT acquisition is started when
        the CURRENT acquisition begins (i.e., when ``get_prewarmed_job_runner()``
        is called). If the user starts another acquisition before pre-warming
        finishes (~1.2s), the worker will wait for the subprocess. This only
        affects rapid-fire manual clicking; real workloads (full plate scans,
        time-lapse with intervals >2s) are unaffected.
        """
        from control.core.job_processing import JobRunner
        from control.core.backpressure import create_backpressure_values

        self._log.info("Pre-warming job runner subprocess...")
        # Create shared backpressure values for cross-process tracking
        self._prewarmed_bp_values = create_backpressure_values()

        self._prewarmed_job_runner = JobRunner(
            bp_pending_jobs=self._prewarmed_bp_values[0],
            bp_pending_bytes=self._prewarmed_bp_values[1],
            bp_capacity_event=self._prewarmed_bp_values[2],
        )
        self._prewarmed_job_runner.start()

    def _cleanup_prewarmed_runner(
        self,
        runner: Optional["JobRunner"],
        timeout_s: float = 1.0,
        context: str = "",
    ) -> None:
        """Shutdown a pre-warmed job runner.

        Args:
            runner: JobRunner to shutdown, or None
            timeout_s: Timeout for runner shutdown
            context: Context string for error messages (e.g., "during close")
        """
        if runner is not None:
            try:
                runner.shutdown(timeout_s=timeout_s)
            except Exception as e:
                self._log.error(f"Error shutting down pre-warmed runner {context}: {e}")

    def get_prewarmed_job_runner(self) -> Tuple[Optional["JobRunner"], Optional["BackpressureValues"]]:
        """Get the pre-warmed job runner and its shared backpressure values.

        Returns:
            Tuple of (runner, bp_values) where:
            - runner: JobRunner instance or None if not available
            - bp_values: BackpressureValues tuple or None

        The runner and values are cleared (so they're only used once).

        Usage:
            runner, bp_values = controller.get_prewarmed_job_runner()
            worker = MultiPointWorker(..., prewarmed_job_runner=runner,
                                      prewarmed_bp_values=bp_values)
        """
        runner = self._prewarmed_job_runner
        bp_values = self._prewarmed_bp_values

        # Clear references (so they're only used once)
        self._prewarmed_job_runner = None
        self._prewarmed_bp_values = None

        # Start warming up a new one for the next acquisition
        if control._def.Acquisition.USE_MULTIPROCESSING:
            self._start_prewarmed_job_runner()

        return runner, bp_values

    def set_alignment_widget(self, alignment_widget):
        """Set the alignment widget for coordinate offset during acquisitions."""
        self._alignment_widget = alignment_widget

    def set_slack_notifier(self, slack_notifier):
        """Set the Slack notifier for acquisition notifications."""
        self._slack_notifier = slack_notifier

    def _start_per_acquisition_log(self) -> None:
        if not control._def.ENABLE_PER_ACQUISITION_LOG:
            return
        if self._per_acq_log_handler is not None:
            return
        if not self.base_path or not self.experiment_ID:
            return

        acq_dir = os.path.join(self.base_path, self.experiment_ID)
        log_path = os.path.join(acq_dir, "acquisition.log")
        try:
            self._per_acq_log_handler = squid.logging.add_file_handler(
                log_path, replace_existing=True, level=squid.logging.py_logging.DEBUG
            )
        except Exception:
            self._log.exception("Failed to start per-acquisition logging")
            self._per_acq_log_handler = None

    def _stop_per_acquisition_log(self) -> None:
        if self._per_acq_log_handler is None:
            return
        try:
            squid.logging.remove_handler(self._per_acq_log_handler)
        except Exception:
            self._log.exception("Failed to stop per-acquisition logging")
        finally:
            self._per_acq_log_handler = None

    def acquisition_progress(self) -> Optional[Dict[str, int]]:
        """The running acquisition's progress (MultiPointWorker.progress), or None when none is running."""
        worker = self.multiPointWorker  # read once: the end of a run sets it to None from another thread
        if worker is None or not self.acquisition_in_progress():
            return None
        progress = worker.progress()
        # A new run may have started between the reads above. Its worker is another one, and these counts
        # are then those of the run before it.
        return progress if self.multiPointWorker is worker else None

    def acquisition_in_progress(self):
        if self.thread and self.thread.is_alive() and self.multiPointWorker:
            return True
        return False

    def set_use_piezo(self, checked):
        if checked and self.piezo is None:
            raise ValueError("Cannot enable piezo - no piezo stage configured")
        self.use_piezo = checked
        # TODO(imo): Why do we only allow runtime updates of use_piezo (not all the other params?)
        if self.multiPointWorker:
            self.multiPointWorker.update_use_piezo(checked)

    def set_z_stacking_config(self, z_stacking_config: str):
        """Where the stack sits relative to each position's z: "FROM BOTTOM", "FROM CENTER" or "FROM TOP"."""
        valid = set(control._def.Z_STACKING_CONFIG_MAP.values())
        if z_stacking_config not in valid:
            raise ValueError(f"Unknown z_stacking_config '{z_stacking_config}'; expected one of {sorted(valid)}")
        self.z_stacking_config = z_stacking_config
        self._log.info(f"z-stacking configuration set to {self.z_stacking_config}")

    def set_z_stack_order(self, z_stack_order: str):
        if z_stack_order not in control._def.Z_STACK_ORDERS:
            raise ValueError(f"Unknown z_stack_order '{z_stack_order}'; expected one of {control._def.Z_STACK_ORDERS}")
        self.z_stack_order = z_stack_order
        self._log.info(f"z-stack order set to {self.z_stack_order}")

    def set_z_range(self, minZ, maxZ):
        self.z_range = [minZ, maxZ]

    def set_piezo_z_range_um(self, piezo_z_range_um: Optional[Tuple[float, float]]):
        """Set Z-range on a piezo stack: (min, max) piezo positions in µm, or None to start from the current piezo."""
        self.piezo_z_range_um = piezo_z_range_um

    def set_NX(self, N):
        self.NX = N

    def set_NY(self, N):
        self.NY = N

    def set_NZ(self, N):
        self.NZ = N

    def set_Nt(self, N):
        self.Nt = N

    def set_deltaX(self, delta):
        self.deltaX = delta

    def set_deltaY(self, delta):
        self.deltaY = delta

    def set_deltaZ(self, delta_um):
        self.deltaZ = delta_um / 1000

    def set_deltat(self, delta):
        self.deltat = delta

    def set_af_flag(self, flag):
        self.do_autofocus = flag

    def set_reflection_af_flag(self, flag):
        self.do_reflection_af = flag

    def set_apply_channel_offset(self, flag: bool):
        self.apply_channel_offset = flag

    def set_laser_af_per_stack(self, flag: bool):
        """Z First only: re-run laser AF before each later channel's stack (opt-in, default off)."""
        self.laser_af_per_stack = flag

    def set_manual_focus_map_flag(self, flag):
        self.use_manual_focus_map = flag

    def set_gen_focus_map_flag(self, flag):
        self.gen_focus_map = flag
        if not flag:
            self.autofocusController.set_focus_map_use(False)

    def set_focus_map(self, focusMap):
        self.focus_map = focusMap  # None if dont use focusMap

    def set_region_laser_af_offsets(self, offsets):
        # region_id -> µm offset from the global laser-AF reference plane. Empty dict means
        # every FOV targets the reference (displacement 0), i.e. current behavior.
        self.region_laser_af_offsets = dict(offsets or {})

    def set_fov_pattern(self, pattern):
        # The normalized fov_pattern (acquisition_yaml_loader) the next run's regions were made from, or None.
        # For that run only: run_acquisition hands it to the run and forgets it, so it never reaches a later run.
        self.fov_pattern = pattern

    def set_focus_plane_for_next_run(self, flag: bool):
        """For the next run only: before its first FOV the run finds the focus at three corners of the scan, and
        every FOV starts on the plane through them (a tilted plate: the schema v2 z_plan "generate").

        What gen_focus_map asks for every run with contrast autofocus, asked for one run, and for a run with laser
        autofocus as well: there the worker moves each FOV to the plane before its laser autofocus. gen_focus_map
        itself still does nothing for a run with laser autofocus."""
        self.focus_plane_for_next_run = flag

    def set_base_path(self, path):
        self.base_path = path

    def set_skip_saving(self, skip_saving):
        self.skip_saving = skip_saving

    def set_xy_mode(self, xy_mode):
        self.xy_mode = xy_mode

    def set_widget_type(self, widget_type: str):
        self.widget_type = widget_type

    def set_scan_size(self, scan_size_mm: float):
        self.scan_size_mm = scan_size_mm

    def set_overlap_percent(self, overlap_percent: float):
        self.overlap_percent = overlap_percent

    def start_new_experiment(self, experiment_ID, add_timestamp=True):
        """Create the experiment folder and write its parameter files.

        add_timestamp=True (default): folder = experiment_ID (spaces -> underscores) + "_" + now.
        add_timestamp=False: folder = experiment_ID verbatim; raises FileExistsError if it already exists
        (the fluidics protocol runner names session folders itself and never reuses one).
        """
        if add_timestamp:
            self.experiment_ID = experiment_ID.replace(" ", "_") + "_" + datetime.now().strftime("%Y-%m-%d_%H-%M-%S.%f")
        else:
            self.experiment_ID = experiment_ID
        self.recording_start_time = time.time()
        # create a new folder
        experiment_dir = os.path.join(self.base_path, self.experiment_ID)
        if not add_timestamp and os.path.exists(experiment_dir):
            raise FileExistsError(experiment_dir)
        utils.ensure_directory_exists(experiment_dir)
        # Save acquisition configuration via ConfigRepository
        self.liveController.microscope.config_repo.save_acquisition_output(
            output_dir=experiment_dir,
            objective=self.objectiveStore.current_objective,
            channels=self.selected_configurations,
            confocal_mode=self.liveController.is_confocal_mode(),
        )  # save the configuration for the experiment
        # Prepare acquisition parameters
        acquisition_parameters = {
            "dx(mm)": self.deltaX,
            "Nx": self.NX,
            "dy(mm)": self.deltaY,
            "Ny": self.NY,
            "dz(um)": self.deltaZ * 1000 if self.deltaZ != 0 else 1,
            "Nz": self.NZ,
            "dt(s)": self.deltat,
            "Nt": self.Nt,
            "with AF": self.do_autofocus,
            "with reflection AF": self.do_reflection_af,
            "with manual focus map": self.use_manual_focus_map,
        }
        try:  # write objective data if it is available
            current_objective = self.objectiveStore.current_objective
            objective_info = self.objectiveStore.objectives_dict.get(current_objective, {})
            acquisition_parameters["objective"] = {}
            for k in objective_info.keys():
                acquisition_parameters["objective"][k] = objective_info[k]
            acquisition_parameters["objective"]["name"] = current_objective
        except (AttributeError, KeyError) as e:
            self._log.debug(f"Could not get objective from objectiveStore: {e}, trying defaults")
            try:
                objective_info = control._def.OBJECTIVES[control._def.DEFAULT_OBJECTIVE]
                acquisition_parameters["objective"] = {}
                for k in objective_info.keys():
                    acquisition_parameters["objective"][k] = objective_info[k]
                acquisition_parameters["objective"]["name"] = control._def.DEFAULT_OBJECTIVE
            except (AttributeError, KeyError) as e:
                self._log.debug(f"Could not get default objective info: {e}")
        # TODO: USE OBJECTIVE STORE DATA
        acquisition_parameters["sensor_pixel_size_um"] = self.camera.get_pixel_size_binned_um()
        acquisition_parameters["tube_lens_mm"] = control._def.TUBE_LENS_MM
        acquisition_parameters["confocal_mode"] = self.liveController.is_confocal_mode()
        acquisition_parameters["illumination"] = {
            channel.name: self.liveController.get_intensity_description(channel)
            for channel in self.selected_configurations
        }
        f = open(os.path.join(self.base_path, self.experiment_ID) + "/acquisition parameters.json", "w")
        f.write(json.dumps(acquisition_parameters))
        f.close()

    def set_selected_configurations(self, selected_configurations_name):
        self.selected_configurations = []
        for configuration_name in selected_configurations_name:
            config = self.liveController.get_channel_by_name(self.objectiveStore.current_objective, configuration_name)
            if config:
                self.selected_configurations.append(config)

    def get_acquisition_image_count(self):
        """
        Given the current settings on this controller, return how many images an acquisition will
        capture and save to disk.

        NOTE: This does not cover debug images (eg: auto focus) or user created images (eg: custom scripts).

        NOTE: This does attempt to include the "merged" image if that config is enabled.

        Raises a ValueError if the class is not configured for a valid acquisition.
        """
        try:
            # We have Nt timepoints.  For each timepoint, we capture images at all the regions.  Each
            # region has a list of coordinates that we capture at, and at each coordinate we need to
            # do a capture for each requested camera + lighting + other configuration selected.  So
            # total image count is:
            coords_per_region = [
                len(region_coords) for (region_id, region_coords) in self.scanCoordinates.region_fov_coordinates.items()
            ]
            all_regions_coord_count = sum(coords_per_region)

            non_merged_images = self.Nt * self.NZ * all_regions_coord_count * len(self.selected_configurations)
            # When capturing merged images, we capture 1 per fov (where all the configurations are merged)
            merged_images = self.Nt * self.NZ * all_regions_coord_count if control._def.MERGE_CHANNELS else 0

            return non_merged_images + merged_images
        except AttributeError:
            # We don't init all fields in __init__, so it's easy to get attribute errors.  We consider
            # this "not configured" and want it to be a ValueError.
            raise ValueError("Not properly configured for an acquisition, cannot calculate image count.")

    def get_estimated_acquisition_disk_storage(self):
        """
        This does its best to return the number of bytes needed to store the settings for the currently
        configured acquisition on disk.  If you don't have at least this amount of disk space available
        when starting this acquisition, it is likely it will fail with an "out of disk space" error.
        """
        # TODO(imo): This needs updating for AbstractCamera
        if not len(self.liveController.get_channels(self.objectiveStore.current_objective)):
            raise ValueError("Cannot calculate disk space requirements without any valid configurations.")
        first_config = self.liveController.get_channels(self.objectiveStore.current_objective)[0]

        # A worst-case image with the camera's size and format: random 16-bit data, which compression can't shrink.
        # This used to trigger the camera for a real frame. In hardware trigger mode nothing but the acquisition
        # delivers that frame (on AION the trigger ran a confocal scan and then timed out, 1.1 s per acquisition
        # start), and in software trigger mode it was a dark frame, which compresses better than the real images.
        is_color = squid.abc.CameraPixelFormat.is_color_format(self.camera.get_pixel_format())
        width, height = self.camera.get_crop_size()
        # Shaped like the camera's frames: (height, width) monochrome, which pseudocolor saving turns into RGB.
        shape = (height, width, 3) if is_color else (height, width)
        test_image = np.random.randint(2**16 - 1, size=shape, dtype=np.uint16)

        # Depending on settings, we modify the image before saving.  This means we need to actually save an image
        # to see how much disk space it takes up.  This can be very wrong (eg: if we compress during saving, then
        # it is dependent on the data), but is better than just guessing based on raw image size.
        with tempfile.TemporaryDirectory() as temp_save_dir:
            file_id = "test_id"
            test_config = first_config
            size_before = utils.get_directory_disk_usage(pathlib.Path(temp_save_dir))
            saved_image = utils_acquisition.save_image(
                test_image,
                file_id,
                temp_save_dir,
                test_config,
                is_color,
                tiff_compression_level=control._def.TIFF_COMPRESSION_LEVEL,
            )
            size_after = utils.get_directory_disk_usage(pathlib.Path(temp_save_dir))

            size_per_image = size_after - size_before

        # Add in 100kB for non-image files.  This is normally more like 10k total, so this gives us extra.
        non_image_file_size = 100 * 1024

        return size_per_image * self.get_acquisition_image_count() + non_image_file_size

    def get_estimated_mosaic_ram_bytes(self) -> int:
        """
        Estimate the RAM (in bytes) required to hold the mosaic view in memory.

        The estimate is based on:

        * The mosaic scan bounds in stage space (mm) derived from ``self.scanCoordinates``.
        * The effective camera pixel size at the sample, computed from the objective
          magnification factor and the binned camera pixel size in microns.
        * A downsampling factor chosen so that the effective mosaic pixel size is at
          least ``control._def.MOSAIC_VIEW_TARGET_PIXEL_SIZE_UM`` (in µm). The scan
          extents are divided by this downsampled pixel size to obtain the mosaic width
          and height in pixels.

        Assumptions:

        * Each mosaic pixel is stored as a 16‑bit unsigned integer (2 bytes per pixel).
        * The returned value includes memory for all mosaic channel layers, by
          multiplying by ``len(self.selected_configurations)``.
        * The estimate only applies when ``control._def.USE_NAPARI_FOR_MOSAIC_DISPLAY``
          is enabled and when valid scan coordinates with regions are available;
          otherwise, it returns 0.
        """
        if not control._def.USE_NAPARI_FOR_MOSAIC_DISPLAY:
            return 0

        if not self.scanCoordinates or not self.scanCoordinates.has_regions():
            return 0

        bounds = self.scanCoordinates.get_scan_bounds()
        if not bounds:
            return 0

        # Calculate scan extents in mm
        width_mm = bounds["x"][1] - bounds["x"][0]
        height_mm = bounds["y"][1] - bounds["y"][0]

        # Get effective pixel size (with downsampling)
        pixel_size_um = self.objectiveStore.get_pixel_size_factor() * self.camera.get_pixel_size_binned_um()
        downsample_factor = max(1, int(control._def.MOSAIC_VIEW_TARGET_PIXEL_SIZE_UM / pixel_size_um))
        viewer_pixel_size_mm = (pixel_size_um * downsample_factor) / 1000

        # Calculate mosaic dimensions in pixels
        mosaic_width = int(math.ceil(width_mm / viewer_pixel_size_mm))
        mosaic_height = int(math.ceil(height_mm / viewer_pixel_size_mm))

        # Assume 2 bytes per pixel component (uint16), adjust for color and multiply by number of channels
        bytes_per_pixel = 2

        # If the camera provides color images (e.g. RGB), account for multiple components per pixel.
        # Mirror the logic used in get_estimated_acquisition_disk_storage to keep estimates consistent.
        try:
            # Common patterns: a boolean property or a zero-arg method named "is_color"
            is_color_attr = getattr(self.camera, "is_color", None)
            if callable(is_color_attr):
                if is_color_attr():
                    bytes_per_pixel *= 3
            elif isinstance(is_color_attr, bool) and is_color_attr:
                bytes_per_pixel *= 3
        except Exception:
            # If color information isn't available, fall back to the monochrome assumption.
            pass
        num_channels = len(self.selected_configurations)
        if num_channels == 0:
            # No channels selected; this is likely an invalid acquisition state.
            # Log a warning (similar to disk storage estimation) and return 0 as a sentinel.
            squid.logging.get_logger(__name__).warning(
                "Estimated mosaic RAM is 0 because no channel configurations are selected."
            )
            return 0

        return mosaic_width * mosaic_height * bytes_per_pixel * num_channels

    _MCU_IDLE_WAIT_S = 15  # a wedged MCU clears a few seconds after live triggers stop

    def run_acquisition(self, acquire_current_fov=False, starter: Optional[str] = None) -> bool:
        """Start the acquisition worker; returns True once it is running, False if the start was aborted.

        starter: who starts. It matters only while starts are reserved (reserve_starts): then every start but the
        reserver's is refused."""
        # Consume the per-region laser-AF offsets for THIS run and clear the sticky controller
        # copy up-front. Any early return below — or a prior GUI abort that pushed offsets but
        # never reached run_acquisition (e.g. aborted on the disk/RAM dialog) — then cannot leak
        # them into a later acquisition from an entry point that never sets them (fluidics
        # widget, TCP control server).
        run_region_laser_af_offsets = self.region_laser_af_offsets
        self.region_laser_af_offsets = {}
        # The same for the schema v2 FOV pattern and the request for a focus plane: a run started from the window
        # never sets them, so one left behind would change that run.
        run_fov_pattern = self.fov_pattern
        self.fov_pattern = None
        run_finds_focus_plane = self.focus_plane_for_next_run
        self.focus_plane_for_next_run = False
        # Same one-run consumption for the protocol context: an early return must not leak it into a later run.
        run_protocol_info = self.protocol_info
        self.protocol_info = None
        self.last_end_reason = None
        self.last_image_count = 0
        self.last_start_refusal = None
        if not self.validate_acquisition_settings():
            self._end_refused_start(acquire_current_fov, run_protocol_info)  # tells the callers, to re-enable the UI
            return False
        refusal = self._hold_stage_for_run(starter)
        if refusal:
            self._log.error(f"Acquisition not started: {refusal}")
            self.last_start_refusal = refusal
            self._end_refused_start(
                acquire_current_fov, run_protocol_info, another_run_holds_the_stage=refusal == ACQUISITION_RUNNING
            )
            return False
        try:
            self._start_per_acquisition_log()

            # Start memory monitoring for the acquisition (if enabled)
            if control._def.ENABLE_MEMORY_PROFILING:
                self._memory_monitor = MemoryMonitor(
                    sample_interval_ms=200,
                    process_name="main",
                    track_children=True,
                    log_interval_s=30.0,  # Log every 30 seconds during acquisition
                )
                self._memory_monitor.start("ACQUISITION_START")
                log_memory("ACQUISITION START", include_children=True)
        except BaseException:
            self._release_stage_after_run()  # before the protected region: nothing below runs to give it back
            raise

        thread_started = False
        stage_may_be_moving = False  # the start ended in an exception or a stage timeout: a move may still run
        hardware_prepared = False
        own_history_entry_id: Optional[str] = None  # the history entry this call records as started, once it does
        expected_image_count = 0
        self._run_state_writer = squid.acquisition_state.NullRunStateWriter()
        # From here to the worker thread this call is "starting": a second start refused meanwhile (Snap Images during
        # a flexible acquisition) must not report this run's end. Only the call that set the flag clears it, in the
        # finally below, so the flag is set only where that finally is guaranteed to run.
        starting_here = not self._starting
        self._starting = True
        try:
            # First in the try: from here every failed start reaches the finally below and reports finished.
            self.callbacks.signal_acquisition_preparing()
            self._log.info("start multipoint")
            self._start_position = self.stage.get_pos()

            if self.z_range is None:
                self.z_range = (self._start_position.z_mm, self._start_position.z_mm + self.deltaZ * (self.NZ - 1))

            acquisition_scan_coordinates = self.scanCoordinates
            self.run_acquisition_current_fov = False
            if acquire_current_fov:
                pos = self.stage.get_pos()
                # No callback - we don't want to clobber existing info with this one off fov acquisition
                acquisition_scan_coordinates = ScanCoordinates(
                    objectiveStore=self.scanCoordinates.objectiveStore,
                    stage=self.scanCoordinates.stage,
                    camera=self.scanCoordinates.camera,
                )
                acquisition_scan_coordinates.clear_regions()
                acquisition_scan_coordinates.add_single_fov_region(
                    "current", center_x=pos.x_mm, center_y=pos.y_mm, center_z=pos.z_mm
                )
                self.run_acquisition_current_fov = True

            scan_position_information = ScanPositionInformation.from_scan_coordinates(acquisition_scan_coordinates)

            # Save coordinates to CSV in top level folder
            coordinates_df = pd.DataFrame(columns=["region", "x (mm)", "y (mm)", "z (mm)"])
            for region_id, coords_list in scan_position_information.scan_region_fov_coords_mm.items():
                for coord in coords_list:
                    row = {"region": region_id, "x (mm)": coord[0], "y (mm)": coord[1]}
                    # Add z coordinate if available
                    if len(coord) > 2:
                        row["z (mm)"] = coord[2]
                    coordinates_df = pd.concat([coordinates_df, pd.DataFrame([row])], ignore_index=True)
            coordinates_df.to_csv(os.path.join(self.base_path, self.experiment_ID, "coordinates.csv"), index=False)

            self._log.info(
                f"num fovs: {sum(len(coords) for coords in scan_position_information.scan_region_fov_coords_mm)}"
            )
            self._log.info(f"num regions: {len(scan_position_information.scan_region_coords_mm)}")
            self._log.info(f"region ids: {scan_position_information.scan_region_names}")
            self._log.info(f"region centers: {scan_position_information.scan_region_coords_mm}")

            self.abort_acqusition_requested = False

            self.configuration_before_running_multipoint = self.liveController.currentConfiguration
            # stop live
            if self.liveController.is_live:
                self.liveController_was_live_before_multipoint = True
                try:
                    self.liveController.stop_live()  # the GUI's Live button is locked already; it follows on signal_acquisition_start
                except TimeoutError:
                    # Live is already stopped and its trigger timer cancelled by this
                    # point; the idle wait below is the recovery, so don't abort here.
                    self._log.warning(
                        "Stopping live timed out waiting for the microcontroller; "
                        "waiting for it to go idle before starting the acquisition."
                    )
            else:
                self.liveController_was_live_before_multipoint = False

            # A wedged MCU (see LiveController.trigger_acquisition) clears once live
            # triggers stop; wait it out rather than timing out the first stage move.
            try:
                self.microcontroller.wait_till_operation_is_completed(timeout_limit_s=self._MCU_IDLE_WAIT_S)
            except TimeoutError:
                self._log.error(
                    f"Microcontroller still busy after {self._MCU_IDLE_WAIT_S} s - home the stage or "
                    "power-cycle the controller. Aborting the acquisition start."
                )
                return False

            self.camera_callback_was_enabled_before_multipoint = self.camera.get_callbacks_enabled()
            # We need callbacks, because we trigger and then use callbacks for image processing.  This
            # lets us do overlapping triggering (soon).
            self.camera.enable_callbacks(True)
            hardware_prepared = True

            # run the acquisition
            self.timestamp_acquisition_started = time.time()
            if self.focus_map and not acquire_current_fov:
                self._log.info("Using focus surface for Z interpolation")
                for region_id in scan_position_information.scan_region_names:
                    region_fov_coords = scan_position_information.scan_region_fov_coords_mm[region_id]
                    # Rewrite this acquisition's private snapshot; the GUI's
                    # ScanCoordinates keeps the user-configured coordinates.
                    for i, coords in enumerate(region_fov_coords):
                        x, y = coords[:2]  # This handles both (x,y) and (x,y,z) formats
                        z = self.focus_map.interpolate(x, y, region_id)
                        region_fov_coords[i] = (x, y, z)

            elif run_finds_focus_plane or (self.gen_focus_map and not self.do_reflection_af):
                self._log.info("Generating autofocus plane for multipoint grid")
                bounds = self.scanCoordinates.get_scan_bounds()
                if not bounds:
                    return False
                x_min, x_max = bounds["x"]
                y_min, y_max = bounds["y"]

                # Calculate scan dimensions and center
                x_span = abs(x_max - x_min)
                y_span = abs(y_max - y_min)
                x_center = (x_max + x_min) / 2
                y_center = (y_max + y_min) / 2

                # Determine grid size based on scan dimensions
                if x_span < self.deltaX:
                    fmap_Nx = 2
                    fmap_dx = self.deltaX  # Force deltaX spacing for small scans
                else:
                    fmap_Nx = min(4, max(2, int(x_span / self.deltaX) + 1))
                    fmap_dx = max(self.deltaX, x_span / (fmap_Nx - 1))

                if y_span < self.deltaY:
                    fmap_Ny = 2
                    fmap_dy = self.deltaY  # Force deltaY spacing for small scans
                else:
                    fmap_Ny = min(4, max(2, int(y_span / self.deltaY) + 1))
                    fmap_dy = max(self.deltaY, y_span / (fmap_Ny - 1))

                # Calculate starting corner position (top-left of the AF map grid)
                starting_x_mm = x_center - (fmap_Nx - 1) * fmap_dx / 2
                starting_y_mm = y_center - (fmap_Ny - 1) * fmap_dy / 2
                # TODO(sm): af map should be a grid mapped to a surface, instead of just corners mapped to a plane
                try:
                    # Store existing AF map if any
                    self.focus_map_storage = []
                    self.already_using_fmap = self.autofocusController.use_focus_map
                    for x, y, z in self.autofocusController.focus_map_coords:
                        self.focus_map_storage.append((x, y, z))

                    # Define grid corners for AF map
                    coord1 = (starting_x_mm, starting_y_mm)  # Starting corner
                    coord2 = (
                        starting_x_mm + (fmap_Nx - 1) * fmap_dx,
                        starting_y_mm,
                    )  # X-axis corner
                    coord3 = (
                        starting_x_mm,
                        starting_y_mm + (fmap_Ny - 1) * fmap_dy,
                    )  # Y-axis corner

                    self._log.info(f"Generating AF Map: Nx={fmap_Nx}, Ny={fmap_Ny}")
                    self._log.info(f"Spacing: dx={fmap_dx:.3f}mm, dy={fmap_dy:.3f}mm")
                    self._log.info(f"Center:  x=({x_center:.3f}mm, y={y_center:.3f}mm)")

                    # Generate and enable the AF map
                    self.autofocusController.gen_focus_map(coord1, coord2, coord3)
                    self._focus_plane_made_for_run = True
                    if self.do_reflection_af:
                        # A run with laser AF never asks the contrast autofocus for the plane. The plane's z is
                        # written into this run's own copy of the coordinates instead, as the focus surface above
                        # is: the worker moves each FOV there before its laser AF, which on a tilted plate brings
                        # the spot into the laser AF's range. The GUI's ScanCoordinates keeps its coordinates.
                        pts = [tuple(p) for p in self.autofocusController.focus_map_coords[:3]]
                        for region_id in scan_position_information.scan_region_names:
                            region_fov_coords = scan_position_information.scan_region_fov_coords_mm[region_id]
                            for i, coords in enumerate(region_fov_coords):
                                x, y = coords[:2]
                                z = utils.interpolate_plane(pts[0], pts[1], pts[2], (x, y))
                                region_fov_coords[i] = (x, y, z)
                    else:
                        self.autofocusController.set_focus_map_use(True)

                    # Return to center position
                    self.stage.move_x_to(x_center)
                    self.stage.move_y_to(y_center)

                except ValueError:
                    self._log.exception("Invalid coordinates for autofocus plane, aborting.")
                    return False
                except SquidTimeout:
                    # The stage did not report stopped, or its position stayed unreadable after a move (Prior). A
                    # failed start, as above, rather than an exception for the callers; the move may still be running.
                    self._log.exception("The stage timed out while making the autofocus plane, aborting.")
                    stage_may_be_moving = True
                    return False

            def finish_fn():
                try:
                    self._on_acquisition_completed()
                    # Note: signal_acquisition_finished is called inside _on_acquisition_completed()
                finally:
                    self._stop_per_acquisition_log()

            updated_callbacks = dataclasses.replace(self.callbacks, signal_acquisition_finished=finish_fn)

            acquisition_params = self.build_params(
                scan_position_information=scan_position_information,
                region_laser_af_offsets=run_region_laser_af_offsets,
                fov_pattern=run_fov_pattern,
            )

            # Gather objective and camera info for YAML
            current_objective = self.objectiveStore.current_objective
            objective_dict = self.objectiveStore.objectives_dict.get(current_objective, {})
            pixel_size_um = self.objectiveStore.get_pixel_size_factor() * self.camera.get_pixel_size_binned_um()
            objective_info = {
                "name": current_objective,
                "magnification": objective_dict.get("magnification"),
                "NA": objective_dict.get("NA"),
                "pixel_size_um": pixel_size_um,
                "camera_binning": list(self.camera.get_binning()) if hasattr(self.camera, "get_binning") else None,
                "sensor_pixel_size_um": self.camera.get_pixel_size_binned_um(),
            }

            # Get wellplate format if available
            wellplate_format = getattr(self.scanCoordinates, "format", None)

            # Save acquisition parameters to YAML
            experiment_path = os.path.join(self.base_path, self.experiment_ID)
            region_shapes = getattr(self.scanCoordinates, "region_shapes", None)
            _save_acquisition_yaml(
                acquisition_params,
                experiment_path,
                region_shapes,
                self.widget_type,
                objective_info,
                wellplate_format,
                self.scan_size_mm,
                self.overlap_percent,
                protocol=run_protocol_info,
            )

            # Acquisition watchdog: drop the "running" breadcrumb (covers GUI + MCP-server runs).
            # self._run_state_writer is already a NullRunStateWriter (set before the outer try); it
            # stays one if start() below fails, so a breadcrumb write failure never breaks acquisition.
            try:
                expected = {
                    "timepoints": self.Nt,
                    "regions": len(scan_position_information.scan_region_coords_mm),
                    "fovs": sum(len(c) for c in scan_position_information.scan_region_fov_coords_mm.values()),
                    "channels": len(self.selected_configurations),
                    "z": self.NZ,
                }
                expected_image_count = expected["fovs"] * expected["timepoints"] * expected["z"] * expected["channels"]
                config_path = (getattr(control._def, "CACHED_CONFIG_FILE_PATH", None) or "").strip() or None
                self._run_state_writer = squid.acquisition_state.RunStateWriter.start(
                    experiment_id=self.experiment_ID,
                    pid=os.getpid(),
                    config_path=config_path,
                    output_path=experiment_path,
                    expected=expected,
                )
            except Exception as e:
                self._log.warning(f"Failed to write acquisition watchdog start state: {e}")

            # Acquisition history (the Gallery): record the run as started. Never breaks the acquisition. The count and
            # the entry become this call's only here: a start failing earlier leaves a running acquisition's alone.
            self._expected_image_count = expected_image_count
            try:
                own_history_entry_id = self._history_entry_id = self.history_recorder.started(
                    acquisition_params,
                    experiment_path,
                    snap=acquire_current_fov,
                    skip_saving=self.skip_saving,
                    protocol=run_protocol_info,
                )
            except Exception:
                self._log.exception("Failed to record the acquisition start in the acquisition history")

            # Get pre-warmed job runner and its shared backpressure values
            # (starts a new one warming for next acquisition)
            prewarmed_runner, prewarmed_bp_values = self.get_prewarmed_job_runner()

            # Worker creation can fail - ensure runner is cleaned up on error
            try:
                self.multiPointWorker = MultiPointWorker(
                    scope=self.microscope,
                    live_controller=self.liveController,
                    auto_focus_controller=self.autofocusController,
                    laser_auto_focus_controller=self.laserAutoFocusController,
                    objective_store=self.objectiveStore,
                    acquisition_parameters=acquisition_params,
                    callbacks=updated_callbacks,
                    abort_requested_fn=lambda: self.abort_acqusition_requested,
                    request_abort_fn=self.request_abort_aquisition,
                    extra_job_classes=[],
                    alignment_widget=self._alignment_widget,
                    slack_notifier=self._slack_notifier,
                    prewarmed_job_runner=prewarmed_runner,
                    prewarmed_bp_values=prewarmed_bp_values,
                    run_state_writer=self._run_state_writer,
                )
            except Exception:
                # Clean up pre-warmed runner if worker creation failed.
                # Note: get_prewarmed_job_runner() already started a NEW pre-warmed runner,
                # so we're cleaning up the one that was handed off to us.
                self._cleanup_prewarmed_runner(
                    prewarmed_runner,
                    context="after worker creation failure",
                )
                raise

            # Signal after worker creation so backpressure_controller is available
            self.callbacks.signal_acquisition_start(acquisition_params)

            self.thread = Thread(
                target=self._run_worker,
                args=(self.multiPointWorker, self._stage_motion_hold),
                name="Acquisition thread",
                daemon=True,
            )
            self.thread.start()
            thread_started = True
        except BaseException:
            stage_may_be_moving = True
            raise
        finally:
            if starting_here:
                self._starting = False
            if not thread_started:
                self._release_stage_after_run(after_failed_move=stage_may_be_moving)
                # Acquisition never launched a worker — close out the breadcrumb so the
                # watchdog doesn't later misread the lingering "running" state as a hang.
                self._run_state_writer.end("error", None)
                self._stop_per_acquisition_log()
                # Stop memory monitor if acquisition setup failed
                if self._memory_monitor is not None:
                    self._memory_monitor.stop()
                    self._memory_monitor = None
                # The run never launched a worker (validation passed but a focus-map early return or a
                # pre-worker exception ended it). Undo what was prepared and report exactly once, so every
                # caller - GUI widgets, TCP server, the fluidics protocol runner - sees acquisition_finished.
                if hardware_prepared:
                    try:
                        self.camera.enable_callbacks(self.camera_callback_was_enabled_before_multipoint)
                        if (
                            self.liveController_was_live_before_multipoint
                            and control._def.RESUME_LIVE_AFTER_ACQUISITION
                        ):
                            self.liveController.start_live()
                    except Exception:
                        self._log.exception("Failed to restore camera/live state after a failed acquisition start")
                self.last_end_reason = "failed_to_start"
                self._record_failed_start(
                    self.last_end_reason, acquire_current_fov, run_protocol_info, own_entry_id=own_history_entry_id
                )
                self._signal_failed_start()
        return thread_started

    def build_params(
        self,
        scan_position_information: ScanPositionInformation,
        region_laser_af_offsets: Optional[dict] = None,
        fov_pattern: Optional[dict] = None,
    ) -> AcquisitionParameters:
        # Determine plate dimensions from wellplate format if available
        plate_num_rows = 8  # Default for 96-well
        plate_num_cols = 12
        if hasattr(self.scanCoordinates, "format") and self.scanCoordinates.format:
            format_settings = control._def.get_wellplate_settings(self.scanCoordinates.format)
            if format_settings:
                plate_num_rows = format_settings.get("rows", 8)
                plate_num_cols = format_settings.get("cols", 12)
            else:
                self._log.debug(
                    f"Unknown wellplate format '{self.scanCoordinates.format}', using default 96-well dimensions"
                )

        return AcquisitionParameters(
            experiment_ID=self.experiment_ID,
            base_path=self.base_path,
            selected_configurations=self.selected_configurations,
            acquisition_start_time=self.timestamp_acquisition_started,
            scan_position_information=scan_position_information,
            NX=self.NX,
            deltaX=self.deltaX,
            NY=self.NY,
            deltaY=self.deltaY,
            NZ=self.NZ,
            deltaZ=self.deltaZ,
            Nt=self.Nt,
            deltat=self.deltat,
            do_autofocus=self.do_autofocus,
            do_reflection_autofocus=self.do_reflection_af,
            apply_channel_offset=self.apply_channel_offset,
            # Only meaningful with laser AF in Z First; the snap paths turn reflection AF off before running, so
            # normalise here or the saved acquisition.yaml could fail the loaders' strict check on reload.
            laser_af_per_stack=bool(
                self.laser_af_per_stack and self.do_reflection_af and self.z_stack_order == "Z FIRST"
            ),
            use_piezo=self.use_piezo,
            display_resolution_scaling=self.display_resolution_scaling,
            z_stacking_config=self.z_stacking_config,
            z_stack_order=self.z_stack_order,
            z_range=self.z_range,
            piezo_z_range_um=self.piezo_z_range_um,
            skip_saving=self.skip_saving,
            plate_num_rows=plate_num_rows,
            plate_num_cols=plate_num_cols,
            xy_mode=self.xy_mode,
            region_laser_af_offsets=region_laser_af_offsets if region_laser_af_offsets is not None else {},
            fov_pattern=fov_pattern,
        )

    def _on_acquisition_completed(self):
        self._log.debug("MultiPointController._on_acquisition_completed called")
        worker = self.multiPointWorker
        self.last_end_reason = getattr(worker, "end_reason", None) or "completed"
        self.last_image_count = int(getattr(worker, "image_count", 0) or 0)
        try:
            self.history_recorder.finished(
                self._history_entry_id,
                self.last_end_reason,
                images=self.last_image_count,
                expected_images=self._expected_image_count,
            )
        except Exception:
            self._log.exception("Failed to record the end of the acquisition in the acquisition history")
        finally:
            self._history_entry_id = None
        # Each group runs even when the other one fails, and the end of the run is reported either way: otherwise the
        # GUI stays in "acquiring" with no acquisition left to abort (e.g. after the stage stopped answering).
        try:
            self._restore_software_state_after_acquisition()
        except Exception:
            self._log.exception("Restoring after the acquisition failed in _restore_software_state_after_acquisition")
        try:
            self._restore_hardware_after_acquisition()
            hardware_restored = True
        except Exception:
            self._log.exception("Restoring after the acquisition failed in _restore_hardware_after_acquisition")
            hardware_restored = False
        # The stage is done with (the move back to the start position included): the next owner may take it. A move
        # back that raised may have left it moving: then not before the stage reports it stopped.
        self._release_stage_after_run(after_failed_move=not hardware_restored)
        # emit the acquisition finished signal to enable the UI
        self.callbacks.signal_acquisition_finished()

    def _run_worker(self, worker: MultiPointWorker, hold: StageMotionHold) -> None:
        """The acquisition thread. A worker whose teardown raised never reported its end, so _on_acquisition_completed
        never gave the stage back: give it back here, once the stage reports stopped (it may have been moving). When
        the completion ran, the hold the controller has now is not this run's (none, or the next run's)."""
        try:
            worker.run()
        finally:
            if self._stage_motion_hold is hold:
                self._log.error("The acquisition ended without reporting its end")
                self._release_stage_after_run(after_failed_move=True)

    @property
    def starts_reserved_for(self) -> Optional[str]:
        """The one starter that may start a run now, None while anyone may (nothing is reserved)."""
        reserved = self._starts_reserved
        return reserved[0] if reserved else None

    def start_reservation_refusal(self, starter: Optional[str]) -> Optional[str]:
        """Why `starter` may not start a run now: starts are reserved for another starter. None when it may.

        run_acquisition() asks this itself once it holds the stage. A caller that prepares a run on the shared
        controller (channels, regions, an experiment folder) holds preparing_a_start(), which asks this for it."""
        reserved = self._starts_reserved
        if reserved is None or reserved[0] == starter:
            return None
        return reserved[1]

    def reserve_starts(self, starter: str, reason: str) -> Optional[str]:
        """From now on only `starter` starts a run (run_acquisition(starter=...)); a start from anyone else is
        refused with `reason`. Returns why the reservation was not made (a run is starting or in progress: it is its
        starter's), or None when it was.

        The order makes this safe against a start on another thread without a lock of its own: the reservation is
        written first and the run is looked for second, and a start takes the stage first and reads the reservation
        second. Whichever of the two is later sees the other. The same holds for a start that is still being
        prepared (preparing_a_start): its claim is counted first and the reservation is read second."""
        self._starts_reserved = (starter, reason)
        refusal = self._why_starts_cannot_be_reserved()
        if refusal:
            self._starts_reserved = None
        return refusal

    def _why_starts_cannot_be_reserved(self) -> Optional[str]:
        if self._another_acquisition_in_progress():
            return ACQUISITION_RUNNING
        if self._starts_in_preparation:
            return START_IN_PREPARATION
        if self.reservation_blocker is not None:
            return self.reservation_blocker()
        return None

    @contextmanager
    def preparing_a_start(self, starter: Optional[str] = None):
        """Held by a starter from before it changes anything on this controller for its run (the channels, the
        regions, the experiment and its folder) until its run_acquisition() has returned. Yields a StartClaim: the
        starter goes on only when it is `allowed`, and otherwise has changed nothing.

        For this span reserve_starts() is refused. Without it a reservation could land between a starter's question
        and its start: the reserver's own run would then be prepared at the same time on the same controller, and
        imaged with the other one's regions. Claims nest (a workflow's step, then the tab's Start that it presses).
        Every new place that starts a run on behalf of the window's side holds one."""
        with self._preparation_lock:
            self._starts_in_preparation += 1
        try:
            yield StartClaim(self.start_reservation_refusal(starter))
        finally:
            with self._preparation_lock:
                self._starts_in_preparation -= 1

    def release_starts(self) -> None:
        """Anyone may start a run again."""
        self._starts_reserved = None

    def _hold_stage_for_run(self, starter: Optional[str] = None) -> Optional[str]:
        """Take the stage-motion reservation for this run, then ask whether starts are reserved for another starter,
        then the start blocker. Returns why the run must not start (nothing held then), or None with the reservation
        held until _release_stage_after_run."""
        try:
            hold = self.microscope.stage_motion.take(ACQUISITION_RUNNING)
        except StageMotionRefused as e:
            return e.reason
        try:
            # After the stage is taken: see reserve_starts for the order
            refusal = self.start_reservation_refusal(starter)
            if refusal is None and self.start_blocker is not None:
                refusal = self.start_blocker()
        except BaseException:
            hold.release()
            raise
        if refusal:
            hold.release()
            return refusal
        self._stage_motion_hold = hold
        return None

    def _release_stage_after_run(self, after_failed_move: bool = False) -> None:
        hold, self._stage_motion_hold = self._stage_motion_hold, None
        if hold is None:
            return
        if after_failed_move:
            self.microscope.release_stage_motion_when_stopped(hold, after_failed_move=True)
        else:
            hold.release()

    def _restore_software_state_after_acquisition(self):
        """The steps that talk to no device, so a dead controller cannot stop them."""
        # Note: Plate views are saved per timepoint in the worker's run_single_time_point method

        # restore the previous focus map
        if self.gen_focus_map or self._focus_plane_made_for_run:
            self._focus_plane_made_for_run = False
            self.autofocusController.clear_focus_map()
            for x, y, z in self.focus_map_storage:
                self.autofocusController.focus_map_coords.append((x, y, z))
            self.autofocusController.use_focus_map = self.already_using_fmap

        # Restore callbacks to pre-acquisition state
        self.camera.enable_callbacks(self.camera_callback_was_enabled_before_multipoint)

        # Stop memory monitoring and log final report (in background to not delay acquisition finish)
        if self._memory_monitor is not None:
            monitor = self._memory_monitor
            self._memory_monitor = None

            def _stop_monitor_background():
                try:
                    if control._def.ENABLE_MEMORY_PROFILING:
                        log_memory("ACQUISITION COMPLETE", include_children=True)
                    monitor.stop()
                except Exception as e:
                    self._log.error(f"Error stopping memory monitor in background: {e}")

            Thread(target=_stop_monitor_background, daemon=True).start()

        self._log.info(f"total time for acquisition + processing + reset: {time.time() - self.recording_start_time}")
        utils.create_done_file(os.path.join(self.base_path, self.experiment_ID))

        if self.run_acquisition_current_fov:
            self.run_acquisition_current_fov = False

    def _restore_hardware_after_acquisition(self):
        """In order, stopping at the first failure: the rest would only wait out timeouts on the same dead device."""
        # restore the previous selected mode
        self.callbacks.signal_current_configuration(self.configuration_before_running_multipoint)
        self.liveController.set_microscope_mode(self.configuration_before_running_multipoint)

        # re-enable live if it's previously on
        if self.liveController_was_live_before_multipoint and control._def.RESUME_LIVE_AFTER_ACQUISITION:
            self.liveController.start_live()

        if self._start_position:
            x_mm = self._start_position.x_mm
            y_mm = self._start_position.y_mm
            z_mm = self._start_position.z_mm
            self._log.info(f"Moving back to start position: (x,y,z) [mm] = ({x_mm}, {y_mm}, {z_mm})")
            self.stage.move_x_to(x_mm)
            self.stage.move_y_to(y_mm)
            self.stage.move_z_to(z_mm)
            self._start_position = None

        ending_pos = self.stage.get_pos()
        self.callbacks.signal_current_fov(ending_pos.x_mm, ending_pos.y_mm)

    def request_abort_aquisition(self):
        self.abort_acqusition_requested = True

    def validate_acquisition_settings(self) -> bool:
        """Validate settings before starting acquisition"""
        if self.do_reflection_af and not self.laserAutoFocusController.laser_af_properties.has_reference:
            self._log.error(
                "Laser Autofocus Not Ready - Please set the laser autofocus reference position before starting acquisition with laser AF enabled."
            )
            return False
        if self.do_autofocus and not self.do_reflection_af:
            # The name is free text in Preferences. Looked up only at the first autofocus, a wrong one would end
            # the run there with an error.
            name = control._def.MULTIPOINT_AUTOFOCUS_CHANNEL
            if self.liveController.get_channel_by_name(self.objectiveStore.current_objective, name) is None:
                self._log.error(
                    f"Contrast autofocus is on, but its channel '{name}' is not a channel of this objective - "
                    "set Autofocus Channel in Preferences, or turn contrast autofocus off."
                )
                return False
        if self.piezo_z_range_um is not None:
            if not self.use_piezo:
                self._log.error(
                    "The Z-range holds piezo positions, but the z-stack is set to run on the stepper - set the range again."
                )
                return False
            if self.do_reflection_af:
                self._log.error(
                    "Laser AF can't run with Set Range: the range is absolute piezo positions and laser AF would "
                    "move the piezo off them at every FOV. Turn laser AF off, or use From Bottom / From Center."
                )
                return False
            problem = piezo_z_range_problem(
                self.piezo_z_range_um, self.NZ, abs(self.deltaZ) * 1000, self.z_stacking_config, self.piezo.range_um
            )
            if problem:
                self._log.error(problem)
                return False
        return True

    def get_plate_view(self) -> np.ndarray:
        """Get the current plate view array from the acquisition.

        Returns:
            Copy of the plate view array, or None if not available.
        """
        if self.multiPointWorker is not None:
            return self.multiPointWorker.get_plate_view()
        return None

    @property
    def backpressure_controller(self) -> Optional["BackpressureController"]:
        """Get the backpressure controller from the current worker.

        Returns:
            BackpressureController if worker exists, None otherwise.
        """
        if self.multiPointWorker is not None:
            return getattr(self.multiPointWorker, "_backpressure", None)
        return None

    _PROCESS_TERMINATE_TIMEOUT_S = 1.0

    def close(self, timeout_s: float = 5.0) -> None:
        """Clean up resources on application shutdown.

        Aborts any running acquisition and waits for cleanup to complete.
        If job runner processes do not terminate gracefully, they are forcefully
        terminated (SIGTERM) then killed (SIGKILL). This may result in incomplete
        well images or unsaved data.

        Args:
            timeout_s: Maximum time to wait for acquisition thread to finish.
                      Job runner processes have a separate timeout defined by
                      _PROCESS_TERMINATE_TIMEOUT_S.
        """
        # Clean up pre-warmed job runner if it exists
        if self._prewarmed_job_runner is not None:
            self._log.info("Shutting down pre-warmed job runner...")
        self._cleanup_prewarmed_runner(
            self._prewarmed_job_runner,
            timeout_s=self._PROCESS_TERMINATE_TIMEOUT_S,
            context="during close",
        )
        self._prewarmed_job_runner = None
        self._prewarmed_bp_values = None

        # Abort any running acquisition
        try:
            if self.acquisition_in_progress():
                self.request_abort_aquisition()
                if self.thread is not None:
                    self.thread.join(timeout=timeout_s)
                    if self.thread.is_alive():
                        self._log.warning(f"Acquisition thread did not stop within {timeout_s}s")
        except Exception:
            self._log.exception("Error aborting acquisition during close")

        # Stop memory monitor if running
        try:
            if self._memory_monitor is not None:
                self._memory_monitor.stop()
                self._memory_monitor = None
        except Exception:
            self._log.exception("Error stopping memory monitor during close")

        # Forcefully terminate any remaining job runner processes
        if self.multiPointWorker is not None:
            job_runners = getattr(self.multiPointWorker, "_job_runners", [])
            for job_class, job_runner in job_runners:
                try:
                    if job_runner is not None and job_runner.is_alive():
                        self._log.warning(f"Terminating {job_class.__name__} job runner (abnormal shutdown)")
                        job_runner.terminate()
                        job_runner.join(timeout=self._PROCESS_TERMINATE_TIMEOUT_S)
                        # If still alive after terminate, force kill
                        if job_runner.is_alive():
                            self._log.warning(f"Force killing {job_class.__name__} job runner")
                            job_runner.kill()
                            job_runner.join(timeout=self._PROCESS_TERMINATE_TIMEOUT_S)
                            # Final check - warn if zombie process remains
                            if job_runner.is_alive():
                                self._log.error(
                                    f"{job_class.__name__} job runner could not be terminated - "
                                    "zombie process may remain"
                                )
                except Exception:
                    self._log.exception(f"Error terminating {job_class.__name__} job runner")

            # Release backpressure controller resources to prevent semaphore leaks
            try:
                backpressure = getattr(self.multiPointWorker, "_backpressure", None)
                if backpressure is not None:
                    backpressure.close()
            except Exception:
                self._log.exception("Error closing backpressure controller during shutdown")

        # Clear worker reference
        self.multiPointWorker = None
        self.thread = None
