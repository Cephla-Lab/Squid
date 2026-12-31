# set QT_API environment variable
import dataclasses
import os
import subprocess
import sys
import threading
from configparser import ConfigParser

from control.core.auto_focus_controller import AutoFocusController
from control.core.job_processing import CaptureInfo
from control.core.laser_auto_focus_controller import LaserAutofocusController
from control.core.scan_coordinates import (
    ScanCoordinates,
    ScanCoordinatesUpdate,
    AddScanCoordinateRegion,
    RemovedScanCoordinateRegion,
    ClearedScanCoordinates,
)

os.environ["QT_API"] = "pyqt6"
import re
import time
from enum import Enum, auto
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import serial


class NDViewerMode(Enum):
    """NDViewer acquisition mode for tracking active viewer state."""

    INACTIVE = auto()  # No acquisition active
    TIFF = auto()  # TIFF/OME-TIFF file-based viewing
    ZARR_5D = auto()  # Zarr 5D per-FOV mode (HCS or non-HCS)
    ZARR_6D = auto()  # Zarr 6D with FOV as dimension


# qt libraries
from qtpy.QtCore import *
from qtpy.QtWidgets import *
from qtpy.QtGui import *

from control._def import *

# app specific libraries
from control.laser_engine_widget import LaserEngineWidget
from control.versalase_widget import VersaLaseWidget
from control.NL5Widget import NL5Widget
from control.core.contrast_manager import ContrastManager
from control.core.live_controller import LiveController
from control.core.multi_point_controller import MultiPointController
from control.core.mosaic_ingest import MosaicIngest, OverviewPlan, replay_sources
from control.core.mosaic_record import (
    DoneFile,
    MosaicRecorder,
    RunInfo,
    plan_for_folder,
    read_view_file,
    ViewFileWriter,
)
from control.core.mosaic_utils import parse_well_id
from control.core.multi_point_utils import (
    MultiPointControllerFunctions,
    AcquisitionParameters,
    MosaicTileUpdate,
    OverallProgressUpdate,
    RegionProgressUpdate,
    PlateViewInit,
)
from control.core.objective_store import ObjectiveStore
from control.core.stream_handler import StreamHandler
from control.lighting import LightSourceType, IntensityControlMode, ShutterControlMode, IlluminationController
from control.microcontroller import Microcontroller
from control.microscope import Microscope
from control.models import AcquisitionChannel
from control.startup_homing import (
    StageHomingInProgressError,
    StageHomingRefused,
    StartupHoming,
    home_stage_confirmation_text,
)
from squid.abc import AbstractCamera, AbstractStage, AbstractFilterWheelController
import control._def
import control.lighting
import control.theme as theme
import control.utils
import control.utils_acquisition
import control.microscope
import control.widgets as widgets
import pyqtgraph.dockarea as dock
import squid.abc
import squid.camera.settings_cache
import squid.camera.utils
import squid.config
import squid.logging
import squid.stage.utils

log = squid.logging.get_logger(__name__)

# Home stage / Home X / Home Y: once the homing claim has paused live, how long to wait for the controller to report
# the stage stopped before refusing (a move still under way), and how often to ask.
HOMING_START_SETTLE_S = 0.5
HOMING_START_POLL_S = 0.01

if USE_PRIOR_STAGE:
    import squid.stage.prior
else:
    import squid.stage.cephla
if USE_PI_FOCUS_STAGE:
    import squid.stage.pi
from control.piezo import PiezoStage

if USE_XERYON:
    from control.objective_changer_2_pos_controller import (
        ObjectiveChanger2PosController,
        ObjectiveChanger2PosController_Simulation,
    )

import control.core.core as core
import control.microcontroller as microcontroller
import control.serial_peripherals as serial_peripherals

if SUPPORT_LASER_AUTOFOCUS:
    import control.core_displacement_measurement as core_displacement_measurement


if USE_JUPYTER_CONSOLE:
    from control.console import JupyterWidget

# Import the custom widget
from control.custom_multipoint_widget import TemplateMultiPointWidget

# Slack notifications
from control.slack_notifier import SlackNotifier, TimepointStats, AcquisitionStats
from control.widgets_slack import SlackSettingsDialog, load_slack_settings_from_cache

# Acquisition history (the Gallery tab) and the standalone ndviewer_light window
from concurrent.futures import ThreadPoolExecutor, wait as wait_for_futures
from dataclasses import dataclass, field
from control.acquisition_history_recorder import AcquisitionHistoryRecorder
from control.ndviewer_launcher import default_log_path, launch_ndviewer_light, read_log_tail, resolve_ndviewer_light
from squid.acquisition_history import HistoryStore, entry_id_for, history_dir, normalize_folder
from squid.version import software_version


class MovementUpdater(QObject):
    position_after_move = Signal(squid.abc.Pos)
    position = Signal(squid.abc.Pos)
    piezo_z_um = Signal(float)

    def __init__(
        self, stage: AbstractStage, piezo: Optional[PiezoStage], movement_threshhold_mm=0.0001, *args, **kwargs
    ):
        super().__init__(*args, **kwargs)
        self.stage: AbstractStage = stage
        self.piezo: Optional[PiezoStage] = piezo
        self.movement_threshhold_mm = movement_threshhold_mm
        self.previous_pos: Optional[squid.abc.Pos] = None
        self.previous_piezo_pos: Optional[float] = None
        self.sent_after_stopped = False

    def do_update(self):
        if self.piezo:
            if not self.previous_piezo_pos:
                self.previous_piezo_pos = self.piezo.position
            else:
                current_piezo_position = self.piezo.position
                if self.previous_piezo_pos != current_piezo_position:
                    self.previous_piezo_pos = current_piezo_position
                    self.piezo_z_um.emit(current_piezo_position)

        pos = self.stage.get_pos()
        # Doing previous_pos initialization like this means we technically miss the first real update,
        # but that's okay since this is intended to be run frequently in the background.
        if not self.previous_pos:
            self.previous_pos = pos
            return

        abs_delta_x = abs(self.previous_pos.x_mm - pos.x_mm)
        abs_delta_y = abs(self.previous_pos.y_mm - pos.y_mm)

        if (
            abs_delta_y < self.movement_threshhold_mm
            and abs_delta_x < self.movement_threshhold_mm
            and not self.stage.get_state().busy
        ):
            # In here, send all the signals that must be sent once per stop of movement.  AKA once per arriving at a
            # new position for a while.
            self.sent_after_stopped = True
            self.position_after_move.emit(pos)
        else:
            self.sent_after_stopped = False

        # Here, emit all the signals that want higher fidelity movement updates.
        self.position.emit(pos)

        self.previous_pos = pos


class QtAutoFocusController(AutoFocusController, QObject):
    autofocusFinished = Signal()
    image_to_display = Signal(np.ndarray)

    def __init__(
        self,
        camera: AbstractCamera,
        stage: AbstractStage,
        liveController: LiveController,
        microcontroller: Microcontroller,
        nl5: Optional[control.microscope.NL5],
    ):
        QObject.__init__(self)
        AutoFocusController.__init__(
            self,
            camera,
            stage,
            liveController,
            microcontroller,
            lambda: self.autofocusFinished.emit(),
            lambda image: self.image_to_display.emit(image),
            nl5,
        )


class QtMultiPointController(MultiPointController, QObject):
    acquisition_finished = Signal()
    acquisition_preparing = Signal()
    signal_acquisition_start = Signal()
    image_to_display = Signal(np.ndarray)
    image_to_display_multi = Signal(np.ndarray, int)
    signal_current_configuration = Signal(AcquisitionChannel)
    signal_register_current_fov = Signal(float, float)
    napari_layers_init = Signal(int, int, object)
    napari_layers_update = Signal(np.ndarray, float, float, int, str)  # image, x_mm, y_mm, k, channel
    signal_set_display_tabs = Signal(list, int, str)  # configs: list, Nz: int, xy_mode: str
    signal_acquisition_save_target = Signal(object)  # Optional[str] — output dir for save view
    signal_history_run_started = Signal(object, object)  # history entry id or None, run folder or None
    signal_acquisition_progress = Signal(int, int, int)
    signal_region_progress = Signal(int, int)
    signal_coordinates = Signal(float, float, float, int)  # x, y, z, region
    timepoint_finished = Signal(int)  # time_point index that just completed
    # Slack notification signals (allows main thread to capture screenshot and maintain ordering)
    signal_slack_timepoint = Signal(object)  # TimepointStats
    signal_slack_acq_finished = Signal(object)  # AcquisitionStats
    # NDViewer push-based API signals (TIFF mode)
    ndviewer_start_acquisition = Signal(list, int, int, int, list)  # channels, num_z, height, width, fov_labels
    ndviewer_register_image = Signal(int, int, int, str, str)  # t, fov_idx, z, channel, filepath
    # NDViewer push-based API signals (Zarr mode)
    ndviewer_start_zarr_acquisition = Signal(
        list, list, int, list, int, int
    )  # fov_paths, channels, num_z, fov_labels, height, width
    ndviewer_start_zarr_acquisition_6d = Signal(
        list, list, int, list, int, int, list
    )  # region_paths, channels, num_z, fovs_per_region, height, width, region_labels
    ndviewer_notify_zarr_frame = Signal(int, int, int, str, int)  # t, fov_idx, z, channel, region_idx
    ndviewer_end_zarr_acquisition = Signal()
    # Laser engine gate signals — emitted around per-timepoint blocking waits.
    signal_laser_engine_waiting = Signal(list)  # list[str] of channel keys being waited on
    signal_laser_engine_ready = Signal()

    def __init__(
        self,
        microscope: Microscope,
        live_controller: LiveController,
        autofocus_controller: AutoFocusController,
        objective_store: ObjectiveStore,
        scan_coordinates: Optional[ScanCoordinates] = None,
        laser_autofocus_controller: Optional[LaserAutofocusController] = None,
        alignment_widget=None,
    ):
        MultiPointController.__init__(
            self,
            microscope=microscope,
            live_controller=live_controller,
            autofocus_controller=autofocus_controller,
            objective_store=objective_store,
            callbacks=MultiPointControllerFunctions(
                signal_acquisition_start=self._signal_acquisition_start_fn,
                signal_acquisition_finished=self._signal_acquisition_finished_fn,
                signal_new_image=self._signal_new_image_fn,
                signal_current_configuration=self._signal_current_configuration_fn,
                signal_current_fov=self._signal_current_fov_fn,
                signal_overall_progress=self._signal_overall_progress_fn,
                signal_region_progress=self._signal_region_progress_fn,
                signal_plate_view_init=self._signal_plate_view_init_fn,
                signal_acquisition_preparing=self._signal_acquisition_preparing_fn,
                signal_timepoint_finished=self._signal_timepoint_finished_fn,
                take_timepoint_done_file=self._take_timepoint_done_file_fn,
                take_acquisition_done_file=self._take_acquisition_done_file_fn,
                signal_slack_timepoint_notification=self._signal_slack_timepoint_notification_fn,
                signal_slack_acquisition_finished=self._signal_slack_acquisition_finished_fn,
                signal_zarr_frame_written=self._signal_zarr_frame_written_fn,
                signal_laser_engine_waiting=self._signal_laser_engine_waiting_fn,
                signal_laser_engine_ready=self._signal_laser_engine_ready_fn,
            ),
            scan_coordinates=scan_coordinates,
            laser_autofocus_controller=laser_autofocus_controller,
            alignment_widget=alignment_widget,
        )
        QObject.__init__(self)

        self._napari_inited_for_this_acquisition = False
        # Cache of region_id → (well_row, well_col) so the per-tile parse_well_id
        # call doesn't repeat across thousands of FOVs in a scan.
        self._well_id_index_cache: Dict[str, Tuple[int, int]] = {}
        # Per-well top-left origin (mm) populated on acquisition start so
        # a mosaic tile can carry a stable anchor independent of scan order.
        self._well_origins_mm: Dict[str, Tuple[float, float]] = {}
        # The unified mosaic/plate view's ingestion (a MosaicIngest), or None without that view. Frames,
        # the plate layout and the end of each time point go to it straight from the acquisition's threads,
        # in the order they happen: it has its own thread and bounded backlog, so none of this waits for,
        # or piles up behind, the GUI.
        self.mosaic_ingest = None
        # What saves the view of each time point into its folder (the mosaic widget), or None: a folder's
        # .done waits for that save (expect_timepoint_save, timepoint_saves_pending).
        self.mosaic_saver = None
        self._mosaic_save_target: Optional[str] = None
        self._mosaic_recording = False
        # The folder of the latest acquisition that a mosaic record was begun for; None when it has none
        # (a snap, nothing to save to, records turned off).
        self.mosaic_record_folder: Optional[str] = None
        # The .done markers this controller took over from the acquisition (see _take_timepoint_done_file_fn):
        # of time points whose end is still to be told, of the acquisition's folder, and every one that may
        # not be written yet.
        self._done_files_lock = threading.Lock()
        self._timepoint_done_files: Dict[int, DoneFile] = {}
        self._acquisition_done_file: Optional[DoneFile] = None
        self._done_files: List[DoneFile] = []
        # NDViewer push-based API state
        self._ndviewer_fov_labels: list = []  # ["A1:0", "A1:1", "A2:0", ...]
        self._ndviewer_region_fov_offset: dict = {}  # {"A1": 0, "A2": 5, ...} for flat FOV index
        self._ndviewer_region_idx_offset: list = []  # [0, 5, ...] region_idx -> flat FOV offset
        self._ndviewer_mode: NDViewerMode = NDViewerMode.INACTIVE  # Current viewer mode
        self._ndviewer_region_index_map: dict = {}  # {region_name: region_idx} for 6D mode

    def _signal_acquisition_preparing_fn(self):
        # Live and Snap must be locked before the run touches live or the camera. A run on another thread (the TCP
        # server's) waits here until the GUI thread has run the slots; a queued emit would let it go on first. A run on
        # the GUI thread emits directly: a blocking call into its own event loop could never run.
        # QObject.thread: MultiPointController's acquisition-thread attribute shadows the method.
        if QThread.currentThread() is QObject.thread(self):
            self.acquisition_preparing.emit()
        else:
            QMetaObject.invokeMethod(self, "_emit_acquisition_preparing", Qt.BlockingQueuedConnection)

    @Slot()
    def _emit_acquisition_preparing(self):
        try:  # Qt swallows exceptions in a slot called through BlockingQueuedConnection
            self.acquisition_preparing.emit()
        except Exception:
            self._log.exception("Locking Live and Snap for a run that is preparing failed")

    def _signal_acquisition_start_fn(self, parameters: AcquisitionParameters):
        # TODO mpc napari signals
        self._napari_inited_for_this_acquisition = False
        if not self.run_acquisition_current_fov:
            self.signal_set_display_tabs.emit(self.selected_configurations, self.NZ, self.xy_mode)
        else:
            self.signal_set_display_tabs.emit(self.selected_configurations, 2, self.xy_mode)
        self.signal_acquisition_start.emit()

        # Tell the unified mosaic widget where this run's outputs live so
        # auto-save on finish can default to that path. The widget lives on
        # HighContentScreeningGui, not on this controller, so we emit a Qt
        # signal that the GUI catches in setUp.
        base = parameters.base_path
        exp_id = parameters.experiment_ID
        save_target = os.path.join(base, exp_id) if (base and exp_id) else None
        self._mosaic_save_target = self._view_save_target(parameters, save_target)
        self.signal_acquisition_save_target.emit(self._mosaic_save_target)
        if self.mosaic_ingest is not None:
            try:
                # Ahead of the first frame, and not through the GUI thread: a record being read back into
                # the mosaic stops here, and what the mosaic gets from here on is this acquisition's own.
                # With what it plans: the pixel size of its saved overviews is decided from that, now.
                self.mosaic_ingest.submit_run_start(self._overview_plan(parameters))
            except Exception:
                self._log.exception("Could not tell the mosaic that an acquisition starts.")
        self._begin_mosaic_record(parameters, save_target)
        # The history id is read now, on the starting thread: a short run clears it before a queued slot runs.
        self.signal_history_run_started.emit(self.history_entry_id, save_target)

        # NDViewer push-based API: emit start_acquisition signal
        scan_info = parameters.scan_position_information
        channels = [cfg.name for cfg in parameters.selected_configurations]
        num_z = parameters.NZ

        # Build FOV labels and region offset mapping
        self._ndviewer_fov_labels = []
        self._ndviewer_region_fov_offset = {}
        self._ndviewer_region_idx_offset = []
        fov_idx = 0
        for region_name in scan_info.scan_region_names:
            self._ndviewer_region_fov_offset[region_name] = fov_idx
            self._ndviewer_region_idx_offset.append(fov_idx)  # region_idx -> flat offset
            num_fovs = len(scan_info.scan_region_fov_coords_mm.get(region_name, []))
            for i in range(num_fovs):
                self._ndviewer_fov_labels.append(f"{region_name}:{i}")
                fov_idx += 1

        # Get image dimensions from camera (after binning and software crop)
        crop_width, crop_height = self.microscope.camera.get_crop_size()
        if crop_width is not None and crop_height is not None:
            width, height = crop_width, crop_height
        else:
            width, height = self.microscope.camera.get_resolution()

        # Compute deterministic per-well origins (top-left, mm) for the unified
        # mosaic widget so tiles arriving in any scan order land at non-negative
        # offsets within their well slot. Only "Select Wells" produces a real
        # plate layout; for other scan modes we leave the dict empty, which
        # makes well_origin_mm=None on every tile and signals the widget to
        # skip blitting in Plate View instead of stacking tiles at the origin.
        if parameters.xy_mode == "Select Wells":
            pixel_size_um = (
                self.objectiveStore.get_pixel_size_factor() * self.microscope.camera.get_pixel_size_binned_um()
            )
            half_w_mm = width * pixel_size_um / 2000.0
            half_h_mm = height * pixel_size_um / 2000.0
            self._well_origins_mm = {
                name: (min(c[0] for c in coords) - half_w_mm, min(c[1] for c in coords) - half_h_mm)
                for name, coords in scan_info.scan_region_fov_coords_mm.items()
                if coords
            }
        else:
            self._well_origins_mm = {}

        # Check save format to determine which API to use
        if control._def.FILE_SAVING_OPTION == control._def.FileSavingOption.ZARR_V3:
            is_hcs = self._detect_hcs_mode(scan_info)
            use_6d = control._def.ZARR_USE_6D_FOV_DIMENSION

            if use_6d and not is_hcs:
                # 6D mode (single or multi-region): use unified 6D regions API
                self._ndviewer_mode = NDViewerMode.ZARR_6D
                region_paths, fovs_per_region, region_labels = self._build_6d_region_info(parameters)

                # Build region index map for notify_zarr_frame
                self._ndviewer_region_index_map = {name: idx for idx, name in enumerate(scan_info.scan_region_names)}

                self.ndviewer_start_zarr_acquisition_6d.emit(
                    region_paths, channels, num_z, fovs_per_region, height, width, region_labels
                )
            else:
                # HCS or per-FOV modes: use fov_paths API (5D per-FOV)
                self._ndviewer_mode = NDViewerMode.ZARR_5D
                fov_paths = self._build_zarr_fov_paths(parameters)

                self.ndviewer_start_zarr_acquisition.emit(
                    fov_paths or [], channels, num_z, self._ndviewer_fov_labels, height, width
                )
        else:
            self._ndviewer_mode = NDViewerMode.TIFF
            self.ndviewer_start_acquisition.emit(channels, num_z, height, width, self._ndviewer_fov_labels)

    def _overview_plan(self, parameters: AcquisitionParameters) -> Optional[OverviewPlan]:
        """What the acquisition plans to scan, as far as the size of the overview saved of each time point
        follows from it. None when that cannot be told: its overviews are then at the mosaic's pixel size."""
        try:
            from control.widgets_mosaic import timepoint_overview_max_bytes

            regions = [c for c in parameters.scan_position_information.scan_region_fov_coords_mm.values() if c]
            if not regions:
                return None
            camera = self.microscope.camera
            width, height = camera.get_crop_size()
            if width is None or height is None:
                width, height = camera.get_resolution()
            pixel_size_um = self.objectiveStore.get_pixel_size_factor() * camera.get_pixel_size_binned_um()
            tile_h_mm, tile_w_mm = height * pixel_size_um / 1000, width * pixel_size_um / 1000

            def extent(coords):
                xs, ys = [c[0] for c in coords], [c[1] for c in coords]
                return (max(ys) - min(ys) + tile_h_mm, max(xs) - min(xs) + tile_w_mm)

            wells = [extent(coords) for coords in regions]
            rows, cols = int(parameters.plate_num_rows or 0), int(parameters.plate_num_cols or 0)
            return OverviewPlan(
                pixel_size_um=float(control._def.MOSAIC_VIEW_TARGET_PIXEL_SIZE_UM),
                max_bytes=timepoint_overview_max_bytes(),
                channels=len(parameters.selected_configurations),
                itemsize=1 if camera.get_pixel_format() == squid.config.CameraPixelFormat.MONO8 else 2,
                extent_mm=extent([c for coords in regions for c in coords]),
                # Laid out as a plate, each well's slot is as large as the largest scan of a well.
                plate=(rows, cols) if rows > 0 and cols > 0 else None,
                well_extent_mm=(max(w[0] for w in wells), max(w[1] for w in wells)),
            )
        except Exception:
            self._log.exception("Could not work out what the acquisition's overview will cover.")
            return None

    def _begin_mosaic_record(self, parameters: AcquisitionParameters, save_target: Optional[str]) -> None:
        """Tell the mosaic that an acquisition starts: its tiles go to the acquisition's mosaic record from
        here on. The record is named as the history names the acquisition, by its folder."""
        self._mosaic_recording = False
        self.mosaic_record_folder = None
        if self.mosaic_ingest is None or not save_target or not control._def.SAVE_MOSAIC_RECORD:
            return
        if getattr(self.mosaic_ingest, "recorder", None) is None:
            return  # nothing writes records (the recorder could not be made): no folder waits for one
        if self.run_acquisition_current_fov:
            return  # a snap: one field of view, shown in the mosaic and not worth a record
        if parameters.skip_saving:
            # Nothing of this acquisition is kept: no images, no entry in the history, and so no record
            # that nothing would lead to.
            return
        try:
            fovs = sum(len(c) for c in parameters.scan_position_information.scan_region_fov_coords_mm.values())
            self.mosaic_ingest.submit_begin(
                RunInfo(
                    entry_id=entry_id_for(save_target),
                    folder=save_target,
                    started_at=time.time(),
                    target_pixel_size_um=float(control._def.MOSAIC_VIEW_TARGET_PIXEL_SIZE_UM),
                    z_projection=control._def.MOSAIC_Z_PROJECTION.name,
                    tiles_per_time_point=fovs * len(parameters.selected_configurations) if fovs else None,
                    planes_per_tile=int(parameters.NZ),
                    time_points=int(parameters.Nt),
                    objective=str(self.objectiveStore.current_objective),
                    time_point_padding=int(FILE_ID_PADDING),
                )
            )
            self._mosaic_recording = True
            self.mosaic_record_folder = save_target
        except Exception:
            self._log.exception("Could not start the acquisition's mosaic record.")

    @staticmethod
    def _view_save_target(parameters, save_target: Optional[str]) -> Optional[str]:
        """Where the view of each of an acquisition's time points is saved. Nowhere when it skips saving:
        nothing is kept of it, no overview either."""
        return None if getattr(parameters, "skip_saving", False) else save_target

    def _view_save_expected(self, folder: str):
        """A future for the save of the view into the time point's ``folder``; None when none is made."""
        saver = self.mosaic_saver
        # The save is made when the end of the time point reaches the view through the ingestion, with the
        # folder the acquisition saves to: without either there is none to wait for.
        if saver is None or self.mosaic_ingest is None or not self._mosaic_save_target:
            return None
        try:
            return saver.expect_timepoint_save(folder, float(control._def.MOSAIC_DONE_FILE_TIMEOUT_S))
        except Exception:
            self._log.exception("Could not ask for the save of the time point's view.")
            return None

    def _view_saves_pending(self, folder: str) -> list:
        """The saves of views into the time points' folders of the acquisition in ``folder``."""
        saver = self.mosaic_saver
        if saver is None:
            return []
        try:
            return list(saver.timepoint_saves_pending(folder))
        except Exception:
            self._log.exception("Could not ask which views are still being saved.")
            return []

    def _markers_unsettled(self, folder: str) -> list:
        """Futures for the .done files, not written yet, of the folders inside ``folder``: its own comes
        after them."""
        inside = os.path.normcase(os.path.abspath(str(folder))).rstrip("\\/") + os.sep
        with self._done_files_lock:
            return [
                done.settled
                for done in self._done_files
                if not done.written and os.path.normcase(os.path.abspath(done.folder)).startswith(inside)
            ]

    def _take_done_file(self, folder: str, images_saved=None, views_saved=()) -> Optional[DoneFile]:
        """The .done of ``folder``, to be written when the mosaic record's copy for the folder is in (that is
        waited for a limited time), the folder's images are saved (``images_saved``, a Future; that is
        waited for however long it takes) and the views saved into it are in (``views_saved``, Futures that
        are done after a limited time whatever happens). None when there is neither a record nor a view to
        wait for: the acquisition writes it itself."""
        recording = self.mosaic_ingest is not None and self._mosaic_recording
        views_saved = [future for future in views_saved if future is not None]
        if not recording and not views_saved:
            return None
        done = DoneFile(folder)
        if images_saved is not None:
            done.wait_for(images_saved)
        for view_saved in views_saved:
            done.wait_for(view_saved)
        with self._done_files_lock:
            self._done_files = [d for d in self._done_files if not d.written] + [done]
        if recording:
            done.write_after(float(control._def.MOSAIC_DONE_FILE_TIMEOUT_S))
        else:
            done.write()  # no copy to wait for: it is written when what it waits for above is in
        return done

    @staticmethod
    def _same_folder(done: Optional[DoneFile], folder: str) -> bool:
        return done is not None and os.path.normcase(os.path.abspath(done.folder)) == os.path.normcase(
            os.path.abspath(str(folder))
        )

    def _take_timepoint_done_file_fn(self, time_point: int, folder: str, images_saved=None) -> bool:
        with self._done_files_lock:
            held = self._timepoint_done_files.get(time_point)
            if self._same_folder(held, folder):
                if images_saved is not None:
                    held.wait_for(images_saved)
                return True  # asked twice: the one marker of that folder is already held
        done = self._take_done_file(folder, images_saved, [self._view_save_expected(folder)])
        if done is None:
            return False
        with self._done_files_lock:
            earlier = self._timepoint_done_files.pop(time_point, None)
            self._timepoint_done_files[time_point] = done
        if earlier is not None:
            earlier.write()
        return True

    def _take_acquisition_done_file_fn(self, folder: str, images_saved=None) -> bool:
        with self._done_files_lock:
            held = self._acquisition_done_file
            if self._same_folder(held, folder):
                if images_saved is not None:
                    held.wait_for(images_saved)
                return True
        # After the views of its time points (the last of them may still be on its way into its folder) and
        # after their .done files.
        done = self._take_done_file(
            folder, images_saved, self._view_saves_pending(folder) + self._markers_unsettled(folder)
        )
        if done is None:
            return False
        with self._done_files_lock:
            earlier, self._acquisition_done_file = self._acquisition_done_file, done
        if earlier is not None:
            earlier.write()
        return True

    def _call_off_view_saves(self, markers) -> None:
        """No view will be saved any more into the folders of these .done files: they stop waiting for it."""
        saver = self.mosaic_saver
        for done in markers if saver is not None else ():
            try:
                saver.forget_timepoint_save(done.folder)
            except Exception:
                self._log.exception("Could not call off the save of a time point's view.")

    def write_done_files(self, timeout: float = 3.0, copying_into: Optional[str] = None) -> None:
        """Write every .done that was taken over and is not written yet. For when Squid closes: nothing more
        will be put into those folders. Each on a thread of its own, all of them waited for ``timeout``
        seconds together: a folder on a drive that does not answer holds up neither the others nor the
        caller. A folder's .done comes after those of the folders inside it, and is left out when one of
        those could not be written. A folder gets none when its images are not saved, or it is not known in
        that time whether they are. ``copying_into``: a folder that a mosaic record's copy is still being
        written into (the recorder did not stop in time). It is left out, and so is the folder it is in."""
        with self._done_files_lock:
            pending, self._done_files = [d for d in self._done_files if not d.written], []
            self._timepoint_done_files.clear()
            self._acquisition_done_file = None
        self._call_off_view_saves(pending)
        deadline = time.monotonic() + max(0.0, float(timeout))

        keys = {id(d): os.path.normcase(os.path.abspath(d.folder)).rstrip("\\/") for d in pending}

        def key(done: DoneFile) -> str:
            return keys[id(done)]

        def inside(done: DoneFile) -> list:
            prefix = key(done) + os.sep
            return [other for other in pending if other is not done and key(other).startswith(prefix)]

        def write_one(done: DoneFile) -> None:
            held = done.held
            if not done.write() and held:
                # Its images: the processes that save them are ended as Squid closes, and what they saved is
                # known a moment later. It is written then.
                wait_for_futures([done.settled], timeout=max(0.0, deadline - time.monotonic()))

        def write(markers: list) -> None:
            writers = [
                threading.Thread(target=write_one, args=(d,), name="DoneFileAtClose", daemon=True) for d in markers
            ]
            for writer in writers:
                writer.start()
            for writer in writers:
                writer.join(max(0.0, deadline - time.monotonic()))

        spared = [d for d in pending if copying_into and d.covers(copying_into)]
        # Deepest first: the time points' folders, then the acquisition's.
        for depth in sorted({key(d).count(os.sep) for d in pending}, reverse=True):
            write(
                [
                    d
                    for d in pending
                    if key(d).count(os.sep) == depth and d not in spared and all(o.written for o in inside(d))
                ]
            )
        if spared:
            self._log.warning("A mosaic record was still being copied as Squid closed: its folder gets no .done.")
        unwritten = [d for d in pending if not d.written and d not in spared]
        if any(d.held or d.incomplete for d in unwritten):
            self._log.warning(
                "Folders whose images, or view, were not all saved when Squid closed get no .done: "
                + ", ".join(d.folder for d in unwritten)
            )
        elif unwritten:
            self._log.warning("A .done file could not be written before Squid closed: its folder does not answer.")

    def _signal_acquisition_finished_fn(self):
        with self._done_files_lock:
            done, self._acquisition_done_file = self._acquisition_done_file, None
            # Of time points whose end was never told (the acquisition broke off in them). They go with the
            # acquisition's end: each is written when the record's copy of its time point is in the folder.
            never_told = dict(self._timepoint_done_files)
            self._timepoint_done_files.clear()
        # Nor will the view of such a time point be saved (that follows the end of the time point).
        self._call_off_view_saves(never_told.values())
        handed_over = False
        if self.mosaic_ingest is not None and self._mosaic_recording:
            self._mosaic_recording = False
            try:
                aborted = getattr(self, "abort_acqusition_requested", False)
                handed_over = self.mosaic_ingest.submit_end(
                    "aborted" if aborted else "finished", done=done, time_points=never_told or None
                )
            except Exception:
                self._log.exception("Could not end the acquisition's mosaic record.")
        if not handed_over:
            for left in list(never_told.values()) + ([done] if done is not None else []):
                left.write()
        # End zarr acquisition if active (before general acquisition_finished)
        if self._ndviewer_mode in (NDViewerMode.ZARR_5D, NDViewerMode.ZARR_6D):
            self.ndviewer_end_zarr_acquisition.emit()
            self._ndviewer_region_index_map = {}
        self._ndviewer_mode = NDViewerMode.INACTIVE

        # The widget lives on HighContentScreeningGui, not on this controller;
        # the auto-save hook runs over there via the acquisition_finished signal
        # that we're about to emit.
        self.acquisition_finished.emit()
        finish_pos = self.stage.get_pos()
        self.signal_register_current_fov.emit(finish_pos.x_mm, finish_pos.y_mm)

    def _signal_new_image_fn(self, frame: squid.abc.CameraFrame, info: CaptureInfo):
        self.image_to_display.emit(frame.frame)
        # Z for plot in μm: piezo-only uses piezo position, mixed mode combines stepper + piezo
        stepper_z_um = info.position.z_mm * 1000
        if IS_PIEZO_ONLY:
            z_for_plot = info.z_piezo_um if info.z_piezo_um is not None else 0
        elif info.z_piezo_um is not None:
            z_for_plot = stepper_z_um + info.z_piezo_um
        else:
            z_for_plot = stepper_z_um
        self.signal_coordinates.emit(info.position.x_mm, info.position.y_mm, z_for_plot, info.region_id)

        if not self._napari_inited_for_this_acquisition:
            self._napari_inited_for_this_acquisition = True
            self.napari_layers_init.emit(frame.frame.shape[0], frame.frame.shape[1], frame.frame.dtype)

        objective_magnification = str(int(self.objectiveStore.get_current_objective_info()["magnification"]))
        napri_layer_name = objective_magnification + "x " + info.configuration.name
        self.napari_layers_update.emit(
            frame.frame, info.position.x_mm, info.position.y_mm, info.z_index, napri_layer_name
        )

        # Cache parsed well indices per region_id — usually a small dict (<=96
        # for a standard plate). Non-plate scans (manual ROI, current position)
        # cache (0, 0) on the negative path.
        region_id = info.region_id if isinstance(info.region_id, str) else ""
        well_row, well_col = self._well_id_index_cache.get(region_id, (None, None))
        if well_row is None:
            try:
                well_row, well_col = parse_well_id(region_id) if region_id else (0, 0)
            except (ValueError, TypeError):
                well_row, well_col = 0, 0
            self._well_id_index_cache[region_id] = (well_row, well_col)
        mosaic_ingest = self.mosaic_ingest
        if mosaic_ingest is not None:
            try:
                mosaic_ingest.submit_tile(
                    MosaicTileUpdate(
                        image=frame.frame,
                        x_mm=info.position.x_mm,
                        y_mm=info.position.y_mm,
                        channel_name=napri_layer_name,
                        well_id=region_id,
                        well_row=well_row,
                        well_col=well_col,
                        well_origin_mm=self._well_origins_mm.get(region_id),
                        z_index=info.z_index,
                        time_point=info.time_point or 0,
                        region=str(info.region_id),
                        fov=info.fov,
                        capture_time=info.capture_time,
                        save_directory=info.save_directory or "",
                        file_id=info.file_id or "",
                    ),
                    # As the frame was taken: by the time the mosaic gets to it the objective may have changed.
                    self.objectiveStore.get_pixel_size_factor() * self.camera.get_pixel_size_binned_um(),
                )
            except Exception:
                self._log.exception("Could not hand a frame to the mosaic view.")

        # NDViewer push-based API: register image
        # Compute flat FOV index from region and fov within region
        region_offset = self._ndviewer_region_fov_offset.get(info.region_id)
        if region_offset is None:
            # This should not happen if start_acquisition was called correctly
            self._log.warning(
                f"Unknown region_id '{info.region_id}' in NDViewer registration. "
                f"Available: {list(self._ndviewer_region_fov_offset.keys())}. Skipping."
            )
            return
        flat_fov_idx = region_offset + info.fov

        if self._ndviewer_mode in (NDViewerMode.ZARR_6D, NDViewerMode.ZARR_5D):
            # Zarr modes: notification happens via signal_zarr_frame_written callback
            # when the subprocess completes writing, not here (too early).
            pass
        else:
            # TIFF mode: register with filepath (synchronous write, notification is correct here)
            filepath = control.utils_acquisition.get_image_filepath(
                info.save_directory, info.file_id, info.configuration.name, frame.frame.dtype
            )
            self.ndviewer_register_image.emit(
                info.time_point, flat_fov_idx, info.z_index, info.configuration.name, filepath
            )

    def _signal_current_configuration_fn(self, config: AcquisitionChannel):
        self.signal_current_configuration.emit(config)

    def _signal_current_fov_fn(self, x_mm: float, y_mm: float):
        self.signal_register_current_fov.emit(x_mm, y_mm)

    def _signal_overall_progress_fn(self, overall_progress: OverallProgressUpdate):
        self.signal_acquisition_progress.emit(
            overall_progress.current_region, overall_progress.total_regions, overall_progress.current_timepoint
        )

    def _signal_region_progress_fn(self, region_progress: RegionProgressUpdate):
        self.signal_region_progress.emit(region_progress.current_fov, region_progress.region_fovs)

    def _signal_plate_view_init_fn(self, plate_view_init: PlateViewInit):
        # Where each well is scanned, as the tiles will say: the view can then tell a rerun of the same
        # wells from one on a moved or recalibrated plate before any tile arrives.
        if self._well_origins_mm:
            plate_view_init = dataclasses.replace(plate_view_init, well_origins_mm=dict(self._well_origins_mm))
        if self.mosaic_ingest is not None:
            self.mosaic_ingest.submit_plate_layout(plate_view_init)

    def _signal_timepoint_finished_fn(self, time_point: int):
        with self._done_files_lock:
            done = self._timepoint_done_files.pop(time_point, None)
        handed_over = False
        try:
            if self.mosaic_ingest is not None:
                # Behind this time point's last frame and ahead of the next one's first: the mosaic is saved
                # as it is exactly here, whenever the GUI gets to it, and the mosaic record closes the time
                # point (as incomplete when the acquisition is being stopped). The folder's .done goes with
                # it, and is written when the record's copy of the time point is in the folder.
                handed_over = self.mosaic_ingest.submit_timepoint_end(
                    time_point,
                    self._mosaic_save_target,
                    complete=not getattr(self, "abort_acqusition_requested", False),
                    done=done,
                )
        finally:
            if done is not None and not handed_over:
                done.write()
        self.timepoint_finished.emit(time_point)

    def _signal_slack_timepoint_notification_fn(self, stats: TimepointStats):
        self.signal_slack_timepoint.emit(stats)

    def _signal_slack_acquisition_finished_fn(self, stats: AcquisitionStats):
        self.signal_slack_acq_finished.emit(stats)

    def _signal_zarr_frame_written_fn(
        self, fov: int, time_point: int, z_index: int, channel_name: str, region_idx: int
    ):
        """Called when subprocess completes writing a zarr frame.

        This is the correct time to notify the viewer - after data is on disk.

        Args:
            fov: Local FOV index within the region (not flat/global index)
            time_point: Time point index
            z_index: Z slice index
            channel_name: Channel name string
            region_idx: Index of the region in scan order
        """
        if self._ndviewer_mode == NDViewerMode.ZARR_6D:
            # 6D mode: pass local FOV index and region_idx
            self.ndviewer_notify_zarr_frame.emit(time_point, fov, z_index, channel_name, region_idx)
        elif self._ndviewer_mode == NDViewerMode.ZARR_5D:
            # 5D mode: compute flat FOV index from local FOV + region offset
            # fov is the local index within the region, we need the global/flat index
            if region_idx < len(self._ndviewer_region_idx_offset):
                flat_fov = self._ndviewer_region_idx_offset[region_idx] + fov
            else:
                flat_fov = fov
            self.ndviewer_notify_zarr_frame.emit(time_point, flat_fov, z_index, channel_name, 0)

    def _signal_laser_engine_waiting_fn(self, channel_keys: list):
        self.signal_laser_engine_waiting.emit(channel_keys)

    def _signal_laser_engine_ready_fn(self):
        self.signal_laser_engine_ready.emit()

    # -------------------------------------------------------------------------
    # Helper methods for Zarr FOV path building
    # -------------------------------------------------------------------------

    def _build_6d_region_info(self, parameters: AcquisitionParameters) -> Tuple[List[str], List[int], List[str]]:
        """Build region info for 6D mode (single or multi-region).

        Args:
            parameters: Acquisition parameters containing scan info.

        Returns:
            Tuple of (region_paths, fovs_per_region, region_labels)
        """
        base_path = os.path.join(parameters.base_path, parameters.experiment_ID)
        scan_info = parameters.scan_position_information

        region_paths: List[str] = []
        fovs_per_region: List[int] = []
        region_labels: List[str] = []

        for region_name in scan_info.scan_region_names:
            path = control.utils.build_6d_zarr_path(base_path, region_name)
            region_paths.append(path)

            num_fovs = len(scan_info.scan_region_fov_coords_mm.get(region_name, []))
            fovs_per_region.append(num_fovs)

            region_labels.append(region_name)

        return region_paths, fovs_per_region, region_labels

    def _build_zarr_fov_paths(self, parameters: AcquisitionParameters) -> Optional[List[str]]:
        """Build list of zarr paths for each FOV.

        Args:
            parameters: Acquisition parameters containing scan info.

        Returns:
            List of zarr paths (one per FOV) for HCS/per-FOV modes.
            None for 6D mode (single zarr store).
        """
        base_path = os.path.join(parameters.base_path, parameters.experiment_ID)
        scan_info = parameters.scan_position_information

        # Detect acquisition mode
        is_hcs = self._detect_hcs_mode(scan_info)
        use_6d = control._def.ZARR_USE_6D_FOV_DIMENSION

        if use_6d and not is_hcs:
            # 6D mode: single zarr per region, fov_paths=None
            return None

        # Build fov_paths for HCS or per-FOV modes
        fov_paths: List[str] = []
        for region_name in scan_info.scan_region_names:
            num_fovs = len(scan_info.scan_region_fov_coords_mm.get(region_name, []))
            for fov in range(num_fovs):
                if is_hcs:
                    path = control.utils.build_hcs_zarr_fov_path(base_path, region_name, fov)
                else:
                    path = control.utils.build_per_fov_zarr_path(base_path, region_name, fov)
                fov_paths.append(path)

        return fov_paths

    def _detect_hcs_mode(self, scan_info: ScanCoordinates) -> bool:
        """Detect if this is an HCS (wellplate) acquisition.

        Args:
            scan_info: Scan coordinates with region names.

        Returns:
            True if all region names match well ID pattern (e.g., A1, B12).
        """
        well_pattern = re.compile(r"^[A-Z]+\d+$")

        for region_name in scan_info.scan_region_names:
            if not well_pattern.match(region_name):
                return False
        return len(scan_info.scan_region_names) > 0


@dataclass(eq=False)
class _HistoryRun:
    """One acquisition's gallery-preview timing: its last timepoint, the overview saves seen, the one awaited."""

    entry_id: Optional[str]
    folder: Optional[str]
    last_timepoint: Optional[int] = None
    saved_paths: set = field(default_factory=set)  # normalized mosaic_view dirs saved while it ran
    awaited_save: Optional[str] = None  # its last timepoint's mosaic_view dir, once it ended without it
    preview_made: bool = False
    finished: bool = False
    timer: Optional[QTimer] = None  # the wait for awaited_save
    record_expected: bool = False  # the run writes a mosaic record: its preview is drawn from that


class HighContentScreeningGui(QMainWindow):
    fps_software_trigger = 100
    LASER_BASED_FOCUS_TAB_NAME = "Laser-Based Focus"
    FLUIDICS_TAB_NAME = "Fluidics"
    GALLERY_PREVIEW_WAIT_MS = 60_000  # how long a finished run's preview waits for its last mosaic overview save
    NDVIEWER_LAUNCH_CHECK_MS = 3000  # an ndviewer_light window that has exited by then could not start
    signal_performance_mode_changed = Signal(bool)
    # (success, error message) of a Home stage run in its worker thread, delivered on the GUI thread
    signal_home_stage_finished = Signal(bool, str)
    # (event, details) from the mosaic recorder's threads, delivered on the GUI thread
    signal_mosaic_record_event = Signal(str, object)
    signal_mosaic_record_shown = Signal(object)  # what came of showing a past acquisition's mosaic (a dict)

    def __init__(
        self,
        microscope: control.microscope.Microscope,
        is_simulation=False,
        live_only_mode=False,
        skip_init=False,
        *args,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)

        self.log = squid.logging.get_logger(self.__class__.__name__)
        self._skip_init = skip_init
        # Set while a manual V-308 objective swap runs (retract, servo off, confirm, servo on, restore).
        self._objective_swap_active = False
        self._loading_position_locked = False  # a Z lift system at the loading position: nothing moves
        self._objective_swap_saved_enabled = {}
        # Follows the Microscope's homing claim, whoever took it (Home stage, Home X/Y, TCP home): nothing moves.
        self._stage_homing_locked = False
        self._stage_homing_saved_enabled = {}
        # Firmware < 1.8 cannot lock the control panel: said once per session, not at every home
        self._panel_lock_unsupported_logged = False
        # A transient status-bar message for startup, shown once the window first appears (showEvent)
        self._startup_status_message: Optional[str] = None

        self.microscope: control.microscope.Microscope = microscope
        self.stage: AbstractStage = microscope.stage
        self.camera: AbstractCamera = microscope.camera
        self.microcontroller: Microcontroller = microscope.low_level_drivers.microcontroller

        self.xlight: Optional[serial_peripherals.XLight] = microscope.addons.xlight
        self.dragonfly: Optional[serial_peripherals.Dragonfly] = microscope.addons.dragonfly
        self.nl5: Optional[Any] = microscope.addons.nl5
        self.cellx: Optional[serial_peripherals.CellX] = microscope.addons.cellx
        self.emission_filter_wheel: Optional[serial_peripherals.Optospin | serial_peripherals.FilterController] = (
            microscope.addons.emission_filter_wheel
        )
        self.objective_changer: Optional[Any] = microscope.addons.objective_changer
        self.camera_focus: Optional[AbstractCamera] = microscope.addons.camera_focus
        self.fluidics: Optional[Any] = microscope.addons.fluidics  # FluidicsService (uninitialized) or None
        self.piezo: Optional[PiezoStage] = microscope.addons.piezo_stage

        self.contrastManager: ContrastManager = microscope.contrast_manager
        self.liveController: LiveController = microscope.live_controller
        self.objectiveStore: ObjectiveStore = microscope.objective_store

        self.liveController_focus_camera: Optional[AbstractCamera] = None
        self.streamHandler_focus_camera: Optional[StreamHandler] = None
        self.imageDisplayWindow_focus: Optional[core.ImageDisplayWindow] = None
        self.displacementMeasurementController: Optional[
            core_displacement_measurement.DisplacementMeasurementController
        ] = None
        self.laserAutofocusController: Optional[LaserAutofocusController] = None

        if SUPPORT_LASER_AUTOFOCUS:
            self.liveController_focus_camera = self.microscope.live_controller_focus
            self.streamHandler_focus_camera = core.QtStreamHandler(
                accept_new_frame_fn=lambda: self.liveController_focus_camera.is_live
            )
            self.imageDisplayWindow_focus = core.ImageDisplayWindow(
                liveController=self.liveController, show_LUT=False, autoLevels=False, refit_on_new_frame_size=True
            )
            self.displacementMeasurementController = core_displacement_measurement.DisplacementMeasurementController()
            self.laserAutofocusController = LaserAutofocusController(
                self.microcontroller,
                self.camera_focus,
                self.liveController_focus_camera,
                self.stage,
                self.piezo,
                self.objectiveStore,
            )
            # Share the GUI's instance with the Microscope so widgets can reach it via
            # microscope.laser_autofocus_controller, and Microscope.on_settings_changed
            # paths operate on the same controller the GUI is configuring.
            self.microscope._laser_af_controller = self.laserAutofocusController

        self.live_only_mode = live_only_mode or LIVE_ONLY_MODE
        self.is_live_scan_grid_on = False
        self.live_scan_grid_was_on = None
        self.performance_mode = False
        self.napari_connections = []
        self.well_selector_visible = False  # Add this line to track well selector visibility

        self.multipointController: QtMultiPointController = None
        self.streamHandler: core.QtStreamHandler = None
        self.autofocusController: AutoFocusController = None
        self.imageSaver: core.ImageSaver = core.ImageSaver()
        self.imageDisplay: core.ImageDisplay = core.ImageDisplay()
        self.trackingController: core.TrackingController = None
        self.navigationViewer: core.NavigationViewer = None
        self.scanCoordinates: Optional[ScanCoordinates] = None
        self.slackNotifier: Optional[SlackNotifier] = None
        self.slackSettingsDialog: Optional[SlackSettingsDialog] = None
        self.workflowRunnerDialog = None
        self.workflowRunner = None
        self.control_server = None  # the MCP control server, set by main_hcs.py

        # Load Slack settings from cache
        load_slack_settings_from_cache()

        self.load_objects(is_simulation=is_simulation)
        self.setup_hardware()

        self.setup_movement_updater()

        # Pre-declare and give types to all our widgets so type hinting tools work.  You should
        # add to this as you add widgets.
        self.spinningDiskConfocalWidget: Optional[QWidget] = None  # X-Light or Dragonfly widget
        self.nl5Wdiget: Optional[NL5Widget] = None
        self.cameraSettingWidget: Optional[widgets.CameraSettingsWidget] = None
        self.profileWidget: Optional[widgets.ProfileWidget] = None
        self.liveControlWidget: Optional[widgets.LiveControlWidget] = None
        self.navigationWidget: Optional[widgets.NavigationWidget] = None
        self.stageUtils: Optional[widgets.StageUtils] = None
        self.zLiftWidget = None  # control.widgets_z_lift.ZLiftWidget (the Z Lift tab) on a Z lift system
        self.zLiftLoadingButton = (
            None  # the loading-position toggle in the Stages tab (shares the window's motion guard)
        )
        self.dacControlWidget: Optional[widgets.DACControWidget] = None
        self.autofocusWidget: Optional[widgets.AutoFocusWidget] = None
        self.piezoWidget: Optional[widgets.PiezoWidget] = None
        self.objectivesWidget: Optional[widgets.ObjectivesWidget] = None
        self.filterControllerWidget: Optional[widgets.FilterControllerWidget] = None
        self.squidFilterWidget: Optional[widgets.SquidFilterWidget] = None
        self.laserEngineWidget: Optional[QWidget] = None
        self.versaLaseWidget: Optional[VersaLaseWidget] = None
        self.recordingControlWidget: Optional[widgets.RecordingWidget] = None
        self.wellplateFormatWidget: Optional[widgets.WellplateFormatWidget] = None
        self.wellSelectionWidget: Optional[widgets.WellSelectionWidget] = None
        self.focusMapWidget: Optional[widgets.FocusMapWidget] = None
        self.cameraSettingWidget_focus_camera: Optional[widgets.CameraSettingsWidget] = None
        self.laserAutofocusSettingWidget: Optional[widgets.LaserAutofocusSettingWidget] = None
        self.waveformDisplay: Optional[widgets.WaveformDisplay] = None
        self.displacementMeasurementWidget: Optional[widgets.DisplacementMeasurementWidget] = None
        self.laserAutofocusControlWidget: Optional[widgets.LaserAutofocusControlWidget] = None
        self.flexibleMultiPointWidget: Optional[widgets.FlexibleMultiPointWidget] = None
        self.wellplateMultiPointWidget: Optional[widgets.WellplateMultiPointWidget] = None
        self.templateMultiPointWidget: Optional[TemplateMultiPointWidget] = None
        self.sampleSettingsWidget: Optional[widgets.SampleSettingsWidget] = None
        self.trackingControlWidget: Optional[widgets.TrackingControllerWidget] = None
        self.alignmentWidget: Optional[widgets.AlignmentWidget] = None
        self.imageDisplayWindow: Optional[core.ImageDisplayWindow] = None
        self.imageDisplayWindow_focus: Optional[core.ImageDisplayWindow] = None
        self.napariMultiChannelWidget: Optional[widgets.NapariMultiChannelWidget] = None
        self.mosaicCopiesKeeper = None  # widgets_mosaic_copies.MosaicCopiesKeeper unless live-only mode
        self.acquisitionGalleryWidget = None  # widgets_gallery.AcquisitionGalleryWidget unless live-only mode
        self.zPlotWidget: Optional[widgets.SurfacePlotWidget] = None
        self.ramMonitorWidget: Optional[widgets.RAMMonitorWidget] = None
        self.backpressureMonitorWidget: Optional[widgets.BackpressureMonitorWidget] = None
        self.fluidicsDisplayTab = None  # widgets_fluidics.FluidicsDisplayTab when RUN_FLUIDICS
        self.fluidicsProtocolWidget = None  # widgets_fluidics.FluidicsProtocolWidget when RUN_FLUIDICS
        self.qtImagingPort = None
        self._fluidics_protocol_active = False

        self.recordTabWidget: QTabWidget = QTabWidget()
        self.cameraTabWidget: QTabWidget = QTabWidget()
        self.load_widgets()
        self.setup_layout()
        self.make_connections()

        # Emit initial performance mode state to sync widgets
        self.signal_performance_mode_changed.emit(self.performance_mode)

        # Initialize live scan grid state
        self.wellplateMultiPointWidget.initialize_live_scan_grid_state()

        # Initialize Slack notifier
        self._setup_slack_notifier()

        # A Z lift system closed at the loading position starts there again: lift lowered (the Microscope did not
        # raise it), Z retracted, XY back at the loading position, everything locked (_enter_restored_loading_position).
        self._restored_loading_state = (
            squid.stage.utils.load_loading_state() if self.microscope.z_lift is not None else None
        )
        if self._restored_loading_state is not None and self.zLiftWidget is not None:
            # Once the window is up (make_connections has run: every connection to the loading signal exists)
            QTimer.singleShot(0, self._enter_restored_loading_position)

        # Skip cached position restoration on restart (hardware position hasn't changed),
        # except Z when using Xeryon (Z was retracted during cleanup).
        if self._skip_init:
            if USE_XERYON and self.objective_changer:
                if cached_pos := squid.stage.utils.get_cached_position():
                    safety_z_mm = int(Z_HOME_SAFETY_POINT) / 1000.0
                    target_z_mm = max(cached_pos.z_mm, safety_z_mm)
                    self.log.info(f"Restoring cached Z position after Xeryon restart: {target_z_mm} mm")
                    self.stage.move_z_to(target_z_mm)
            else:
                self.log.info("Skipping cached position restoration (--skip-init flag set)")
        elif HOMING_ENABLED_X and HOMING_ENABLED_Y and self._restored_loading_state is not None:
            still_homed = self.microscope.startup_homing is StartupHoming.ALREADY_HOMED
            if still_homed and squid.stage.utils.is_at_loading_xy(self.stage):
                # Still homed and still there: no round trip through the clamp to arrive where the stage already is
                self.log.info("Squid was closed at the loading position and the stage is still there, still homed.")
            elif still_homed:
                # Still homed elsewhere (a session that died on its way back to scanning, the lift possibly raised and
                # the objective lowered): the loading UI needs it there, and nothing homed it, so nothing lowered the
                # lift or retracted the objective yet. Both happen first, as on a move to the loading position.
                self.log.info(
                    "Squid was closed at the loading position and the stage is elsewhere, still homed: moving back "
                    "there (objective retracted and lift lowered first)."
                )
                squid.stage.utils.return_to_loading_position(self.stage, is_wellplate=self.stageUtils.is_wellplate)
            else:
                # Homed at startup: homing lowered the lift and retracted the objective first
                self.log.info(
                    "Squid was closed at the loading position: moving back there (lift lowered, Z retracted)."
                )
                squid.stage.utils.move_xy_to_loading_position(self.stage, is_wellplate=self.stageUtils.is_wellplate)
        elif (
            control._def.HOMING_ENABLED_X
            and control._def.HOMING_ENABLED_Y
            and self.microscope.startup_homing is StartupHoming.ALREADY_HOMED
        ):
            # (The flags read through control._def, as the startup decision, required_homed_axes_mask, reads them.)
            # The controller vouched that the stage never lost its homing: X/Y stay where the stage stands (after a
            # crash the cached X/Y is stale anyway). Z comes back as after a homed startup (a clean close retracted
            # it), but only while X/Y are where the position was cached: the position is cached only at a clean close,
            # so after a crash, or a panel jog while Squid was closed, the cached Z is another place's focus height.
            cached_pos = squid.stage.utils.get_cached_position()
            if cached_pos is not None and not squid.stage.utils.is_at_xy(self.stage, cached_pos.x_mm, cached_pos.y_mm):
                self.log.info("Cached position was saved at another XY: Z left where it is")
                if squid.stage.utils.z_is_referenced():
                    self._init_multipoint_z()
            else:
                self.log.info("Stage still homed: X/Y stay where they are, Z is restored")
                self._restore_cached_z(cached_pos)
        elif HOMING_ENABLED_X and HOMING_ENABLED_Y:
            # TODO(imo): Why is moving to the cached position after boot hidden behind homing?
            cached_pos = squid.stage.utils.get_cached_position()
            if cached_pos:
                self.log.info(f"Cache position exists.  Moving X/Y to: ({cached_pos.x_mm},{cached_pos.y_mm}) [mm]")
                self.stage.move_x_to(cached_pos.x_mm)
                self.stage.move_y_to(cached_pos.y_mm)

            self._restore_cached_z(cached_pos)
        if self.microscope.startup_homing is StartupHoming.ALREADY_HOMED:
            # Every warm start says so, whichever restore ran above
            self._startup_status_message = "Stage still homed: startup homing skipped"

        # Create the menu bar
        menubar = self.menuBar()
        settings_menu = menubar.addMenu("Settings")

        # Settings action (opens Preferences dialog)
        config_action = QAction("Settings...", self)
        config_action.setMenuRole(QAction.NoRole)
        config_action.triggered.connect(self.openPreferences)
        settings_menu.addAction(config_action)
        self._build_appearance_menu(settings_menu)

        if SUPPORT_SCIMICROSCOPY_LED_ARRAY:
            led_matrix_action = QAction("LED Matrix", self)
            led_matrix_action.triggered.connect(self.openLedMatrixSettings)
            settings_menu.addAction(led_matrix_action)

        # Channel Configuration (user-facing acquisition channels)
        acq_channel_config_action = QAction("Channel Configuration...", self)
        acq_channel_config_action.setMenuRole(QAction.NoRole)
        acq_channel_config_action.triggered.connect(self.openAcquisitionChannelConfigEditor)
        settings_menu.addAction(acq_channel_config_action)

        # Advanced submenu
        advanced_menu = settings_menu.addMenu("Advanced")

        # Notifications section
        settings_menu.addSeparator()
        slack_action = QAction("Slack Notifications...", self)
        slack_action.setMenuRole(QAction.NoRole)
        slack_action.triggered.connect(self.openSlackSettings)
        settings_menu.addAction(slack_action)

        # Illumination Channel Configuration (in Advanced menu)
        channel_config_action = QAction("Illumination Channel Configuration", self)
        channel_config_action.triggered.connect(self.openChannelConfigurationEditor)
        advanced_menu.addAction(channel_config_action)

        # Objectives (machine_configs/objectives.yaml; takes effect after a restart)
        objectives_action = QAction("Objectives...", self)
        objectives_action.setMenuRole(QAction.NoRole)
        objectives_action.triggered.connect(self.openObjectivesEditor)
        advanced_menu.addAction(objectives_action)

        # Filter Wheel Configuration (only shown if filter wheel is enabled)
        if USE_EMISSION_FILTER_WHEEL:
            filter_wheel_config_action = QAction("Filter Wheel Configuration", self)
            filter_wheel_config_action.triggered.connect(self.openFilterWheelConfigEditor)
            advanced_menu.addAction(filter_wheel_config_action)

        # Utils: per-instrument procedures that drive the hardware, not settings. The one Utils menu: main_hcs.py used
        # to add a second one with the first three.
        utils_menu = menubar.addMenu("Utils")
        stage_utils_action = QAction("Stage Utils", self)
        stage_utils_action.triggered.connect(self.stageUtils.show)
        utils_menu.addAction(stage_utils_action)
        # Kept: the homing lock disables it (the reset drives Z and the turret)
        self.resetObjectiveTurretAction = None
        if USE_OBJECTIVE_TURRET:
            self.resetObjectiveTurretAction = QAction("Reset Objective Turret", self)
            self.resetObjectiveTurretAction.triggered.connect(self.resetObjectiveTurret)
            utils_menu.addAction(self.resetObjectiveTurretAction)
        workflow_runner_action = QAction("Workflow Runner...", self)
        workflow_runner_action.triggered.connect(self.openWorkflowRunner)
        utils_menu.addAction(workflow_runner_action)
        if self.mosaicCopiesKeeper is not None:
            mosaic_copies_action = QAction("Mosaic Copies on This Computer...", self)
            mosaic_copies_action.setMenuRole(QAction.NoRole)
            mosaic_copies_action.triggered.connect(lambda: self.mosaicCopiesKeeper.show_dialog())
            utils_menu.addAction(mosaic_copies_action)
        if self.zLiftWidget is not None:
            z_lift_action = QAction("Z Lift...", self)
            z_lift_action.setMenuRole(QAction.NoRole)
            z_lift_action.triggered.connect(lambda: self.cameraTabWidget.setCurrentWidget(self.zLiftWidget))
            utils_menu.addAction(z_lift_action)
        if USE_EMISSION_FILTER_WHEEL:
            filter_wheel_tuning_action = QAction("Filter Wheel Tuning...", self)
            filter_wheel_tuning_action.setMenuRole(QAction.NoRole)
            filter_wheel_tuning_action.triggered.connect(self.openFilterWheelTuning)
            utils_menu.addAction(filter_wheel_tuning_action)

        illumination_calibration_action = QAction("Illumination Power Calibration...", self)
        illumination_calibration_action.setMenuRole(QAction.NoRole)
        illumination_calibration_action.triggered.connect(self.openIntensityCalibration)
        utils_menu.addAction(illumination_calibration_action)

        if USE_JUPYTER_CONSOLE:
            # Create namespace to expose to Jupyter
            self.namespace = {
                "microscope": self.microscope,
            }

            # Create Jupyter widget as a dock widget
            self.jupyter_dock = QDockWidget("Jupyter Console", self)
            self.jupyter_widget = JupyterWidget(namespace=self.namespace)
            self.jupyter_dock.setWidget(self.jupyter_widget)
            self.addDockWidget(Qt.LeftDockWidgetArea, self.jupyter_dock)

    def load_objects(self, is_simulation):
        self.streamHandler = core.QtStreamHandler(
            accept_new_frame_fn=lambda: self.liveController.should_display_frames(),
            force_display_fn=lambda: self.liveController.is_snapping,
        )
        self.autofocusController = QtAutoFocusController(
            self.camera, self.stage, self.liveController, self.microcontroller, self.nl5
        )
        if ENABLE_TRACKING:
            self.trackingController = core.TrackingController(
                self.camera,
                self.microcontroller,
                self.stage,
                self.objectiveStore,
                self.liveController,
                self.autofocusController,
                self.imageDisplayWindow,
            )
        if WELLPLATE_FORMAT == "glass slide" and IS_HCS:
            self.navigationViewer = core.NavigationViewer(self.objectiveStore, self.camera, sample="4 glass slide")
        else:
            self.navigationViewer = core.NavigationViewer(self.objectiveStore, self.camera, sample=WELLPLATE_FORMAT)

        def scan_coordinate_callback(update: ScanCoordinatesUpdate):
            if isinstance(update, AddScanCoordinateRegion):
                self.navigationViewer.register_fovs_to_image(update.fov_centers)
            elif isinstance(update, RemovedScanCoordinateRegion):
                self.navigationViewer.deregister_fovs_from_image(update.fov_centers)
            elif isinstance(update, ClearedScanCoordinates):
                self.navigationViewer.clear_overlay()
            if self.focusMapWidget:
                self.focusMapWidget.on_regions_updated()

        self.scanCoordinates = ScanCoordinates(
            objectiveStore=self.objectiveStore,
            stage=self.stage,
            camera=self.camera,
            update_callback=scan_coordinate_callback,
        )
        self.multipointController = QtMultiPointController(
            self.microscope,
            self.liveController,
            self.autofocusController,
            self.objectiveStore,
            scan_coordinates=self.scanCoordinates,
            laser_autofocus_controller=self.laserAutofocusController,
        )
        self._setup_acquisition_history()

    def setup_hardware(self):
        self.camera.add_frame_callback(self.streamHandler.get_frame_callback())
        self.camera.enable_callbacks(enabled=True)

        if self.camera_focus:
            self.camera_focus.add_frame_callback(self.streamHandler_focus_camera.get_frame_callback())
            self.camera_focus.enable_callbacks(enabled=True)
            self.camera_focus.start_streaming()

    def waitForMicrocontroller(self, timeout=5.0, error_message=None):
        try:
            self.microcontroller.wait_till_operation_is_completed(timeout)
        except TimeoutError as e:
            self.log.error(error_message or "Microcontroller operation timed out!")
            raise e

    def load_widgets(self):
        # Initialize all GUI widgets
        if ENABLE_SPINNING_DISK_CONFOCAL:
            # TODO: For user compatibility, when ENABLE_SPINNING_DISK_CONFOCAL is True, we use XLight/Cicero on default.
            # This needs to be changed when we figure out better machine configuration structure.
            if USE_DRAGONFLY:
                self.spinningDiskConfocalWidget = widgets.DragonflyConfocalWidget(self.dragonfly)
            else:
                self.spinningDiskConfocalWidget = widgets.SpinningDiskConfocalWidget(self.xlight)
        if ENABLE_NL5:
            import control.NL5Widget as NL5Widget

            self.nl5Wdiget = NL5Widget.NL5Widget(self.nl5)

        if CAMERA_TYPE in ["Toupcam", "Tucsen", "Kinetix"]:
            self.cameraSettingWidget = widgets.CameraSettingsWidget(
                self.camera,
                include_gain_exposure_time=False,
                include_camera_temperature_setting=True,
                include_camera_auto_wb_setting=False,
            )
        else:
            self.cameraSettingWidget = widgets.CameraSettingsWidget(
                self.camera,
                include_gain_exposure_time=False,
                include_camera_temperature_setting=False,
                include_camera_auto_wb_setting=True,
            )

        self._restore_cached_camera_settings()

        self.profileWidget = widgets.ProfileWidget(self.microscope.config_repo)
        self.liveControlWidget = widgets.LiveControlWidget(
            self.streamHandler,
            self.liveController,
            self.objectiveStore,
            show_autolevel=True,
            autolevel=True,
        )
        self.navigationWidget = widgets.NavigationWidget(
            self.stage, widget_configuration=f"{WELLPLATE_FORMAT} well plate"
        )
        self.stageUtils = widgets.StageUtils(
            self.stage, self.liveController, is_wellplate=True, stage_motion=self.microscope.stage_motion
        )
        if self.microscope.z_lift is not None:
            from control.widgets_z_lift import LoadingPositionButton, ZLiftWidget

            self.zLiftWidget = ZLiftWidget(
                self.microscope.z_lift,
                lambda: list(control._def.WELLPLATE_FORMAT_SETTINGS),
                stage_utils=self.stageUtils,
                parent=self,
            )
            self.zLiftLoadingButton = LoadingPositionButton(self.stageUtils, self.zLiftWidget.motion_guard)
            # Utils > Stage Utils has its own loading button: it follows the same guard.
            self.stageUtils.set_lift_motion_guard(self.zLiftWidget.motion_guard)
        self.dacControlWidget = widgets.DACControWidget(self.microcontroller)
        self.autofocusWidget = widgets.AutoFocusWidget(self.autofocusController)
        if self.piezo:
            self.piezoWidget = widgets.PiezoWidget(self.piezo)

        self.objectivesWidget = widgets.ObjectivesWidget(
            self.objectiveStore,
            self.objective_changer,
            focus_servo=self.stage.z_stage if USE_PI_FOCUS_STAGE else None,
            z_in_use=lambda: self.autofocusController.autofocus_in_progress
            or self.multipointController.acquisition_in_progress(),
            z_lift=self.microscope.z_lift,
            lift_motion_guard=self.zLiftWidget.motion_guard if self.zLiftWidget is not None else None,
        )
        if self.microscope.focus_wheel_router is not None:
            # The focus wheel moves the V-308 only when nothing else is driving it (or has its servo off).
            self.microscope.focus_wheel_router.set_enabled_check(
                lambda: not self._objective_swap_active
                and not self._loading_position_locked
                and not self.microscope.stage_homing_in_progress
                and not self.autofocusController.autofocus_in_progress
                and not self.multipointController.acquisition_in_progress()
            )

        if self.emission_filter_wheel:
            self.filterControllerWidget = widgets.FilterControllerWidget(
                self.emission_filter_wheel, self.liveController, config_repo=self.microscope.config_repo
            )

        if LASER_ENGINE == "v1" and self.microscope.addons.squid_laser_engine is not None:
            self.laserEngineWidget = LaserEngineWidget(self.microscope.addons.squid_laser_engine)

        if LASER_ENGINE == "v2" and self.microscope.addons.squid_laser_engine is not None:
            from control.laser_engine_v2_widget import LaserEngineV2Widget

            self.laserEngineWidget = LaserEngineV2Widget(self.microscope.addons.squid_laser_engine)

        if self.microscope.illumination_controller.light_source_type == LightSourceType.VersaLase:
            self.versaLaseWidget = VersaLaseWidget(
                self.microscope.illumination_controller.light_source,
                is_busy=lambda: self.multipointController is not None
                and self.multipointController.acquisition_in_progress(),
            )

        self.recordingControlWidget = widgets.RecordingWidget(
            self.streamHandler,
            self.imageSaver,
            channel_provider=lambda: self.liveController.currentConfiguration,
        )
        self.wellplateFormatWidget = widgets.WellplateFormatWidget(
            self.stage, self.navigationViewer, self.streamHandler, self.liveController
        )
        if self.microscope.z_lift is not None:
            # The lift's working height follows the sample format selected here.
            self.microscope.z_lift.current_format_fn = lambda: self.wellplateFormatWidget.wellplate_format
            self.wellplateFormatWidget.signalWellplateSettings.connect(self.zLiftWidget.refresh_formats)
        if WELLPLATE_FORMAT != "1536 well plate":
            self.wellSelectionWidget = widgets.WellSelectionWidget(WELLPLATE_FORMAT, self.wellplateFormatWidget)
        else:
            self.wellSelectionWidget = widgets.Well1536SelectionWidget(self.wellplateFormatWidget)
        self.scanCoordinates.add_well_selector(self.wellSelectionWidget)
        self.focusMapWidget = widgets.FocusMapWidget(
            self.stage,
            self.navigationViewer,
            self.scanCoordinates,
            core.FocusMap(),
            self.laserAutofocusController,
            self.liveController,
        )

        if SUPPORT_LASER_AUTOFOCUS:
            if FOCUS_CAMERA_TYPE == "Toupcam":
                self.cameraSettingWidget_focus_camera = widgets.CameraSettingsWidget(
                    self.camera_focus,
                    include_gain_exposure_time=False,
                    include_camera_temperature_setting=True,
                    include_camera_auto_wb_setting=False,
                )
            else:
                self.cameraSettingWidget_focus_camera = widgets.CameraSettingsWidget(
                    self.camera_focus,
                    include_gain_exposure_time=False,
                    include_camera_temperature_setting=False,
                    include_camera_auto_wb_setting=True,
                )
            self.laserAutofocusSettingWidget = widgets.LaserAutofocusSettingWidget(
                self.streamHandler_focus_camera,
                self.liveController_focus_camera,
                self.laserAutofocusController,
                stretch=False,
            )
            self.waveformDisplay = widgets.WaveformDisplay(N=1000, include_x=True, include_y=False)
            self.displacementMeasurementWidget = widgets.DisplacementMeasurementWidget(
                self.displacementMeasurementController, self.waveformDisplay
            )
            self.laserAutofocusControlWidget: widgets.LaserAutofocusControlWidget = widgets.LaserAutofocusControlWidget(
                self.laserAutofocusController,
                self.liveController,
                liveControlWidget=self.liveControlWidget,
            )
            # the focus camera switches between its crop region and its whole sensor
            self.imageDisplayWindow_focus = core.ImageDisplayWindow(
                liveController=self.liveController, refit_on_new_frame_size=True
            )

        self.imageDisplayWindow = self._create_live_image_display()
        if self.live_only_mode:
            self.imageDisplayTabs = self.imageDisplayWindow.widget
            self.unifiedMosaicWidget = None
        else:
            self.imageDisplayTabs = QTabWidget(parent=self)
            self.setupImageDisplayTabs()
            self._setup_alignment_widget()

        self.flexibleMultiPointWidget = widgets.FlexibleMultiPointWidget(
            self.stage,
            self.navigationViewer,
            self.multipointController,
            self.objectiveStore,
            self.scanCoordinates,
            self.focusMapWidget,
            self.unifiedMosaicWidget,
        )
        self.wellplateMultiPointWidget = widgets.WellplateMultiPointWidget(
            self.stage,
            self.navigationViewer,
            self.multipointController,
            self.liveController,
            self.objectiveStore,
            self.scanCoordinates,
            self.focusMapWidget,
            self.unifiedMosaicWidget,
            tab_widget=self.recordTabWidget,
            well_selection_widget=self.wellSelectionWidget,
        )
        if USE_TEMPLATE_MULTIPOINT:
            self.templateMultiPointWidget = TemplateMultiPointWidget(
                self.stage,
                self.navigationViewer,
                self.multipointController,
                self.objectiveStore,
                self.scanCoordinates,
                self.focusMapWidget,
            )
        self.sampleSettingsWidget = widgets.SampleSettingsWidget(self.objectivesWidget, self.wellplateFormatWidget)

        if ENABLE_TRACKING:
            self.trackingControlWidget = widgets.TrackingControllerWidget(
                self.trackingController,
                self.objectiveStore,
                show_configurations=TRACKING_SHOW_MICROSCOPE_CONFIGURATIONS,
            )

        if self.fluidics is not None:
            self._setup_fluidics_widgets()

        self.setupRecordTabWidget()
        self.setupCameraTabWidget()

    def _restore_cached_camera_settings(self) -> None:
        """Restore cached camera settings from disk and update UI widgets.

        Applies both hardware settings (via camera API) and synchronizes the UI
        dropdown widgets. Silently returns if no cached settings exist.
        Errors are logged but do not prevent application startup.
        """
        cached_settings = squid.camera.settings_cache.load_camera_settings()
        if not cached_settings:
            return

        binning_restored = self._restore_binning(cached_settings.binning)
        pixel_format_restored = self._restore_pixel_format(cached_settings.pixel_format)
        sensor_mode_restored = self._restore_sensor_mode(cached_settings.sensor_mode)

        if binning_restored or pixel_format_restored or sensor_mode_restored:
            self.log.info(
                f"Restored camera settings: binning={cached_settings.binning}, "
                f"pixel_format={cached_settings.pixel_format}, "
                f"sensor_mode={cached_settings.sensor_mode}"
            )

    def _restore_binning(self, binning: Tuple[int, int]) -> bool:
        """Apply binning setting to camera and sync UI dropdown.

        Returns True if successfully applied, False otherwise.
        """
        restored = self.cameraSettingWidget.restore_binning(binning)
        if not restored:
            self.log.warning(f"Cannot restore binning {binning} - not supported by the camera")
        return restored

    def _restore_pixel_format(self, pixel_format_str: Optional[str]) -> bool:
        """Apply pixel format setting to camera and sync UI dropdown.

        Returns True if successfully applied, False otherwise.
        """
        if not pixel_format_str:
            return False

        return self.cameraSettingWidget.restore_pixel_format(pixel_format_str)

    def _restore_sensor_mode(self, sensor_mode: Optional[str]) -> bool:
        """Apply cached sensor mode via the camera settings widget.

        Returns True if successfully applied, False otherwise.
        """
        if not sensor_mode:
            return False

        restored = self.cameraSettingWidget.restore_sensor_mode(sensor_mode)
        if not restored:
            self.log.warning(
                f"Cannot restore sensor mode '{sensor_mode}' - camera does not support it or the mode name is unknown"
            )
        return restored

    def _create_live_image_display(self) -> core.ImageDisplayWindow:
        if ENABLE_TRACKING:
            window = core.ImageDisplayWindow(self.liveController, self.contrastManager)
            window.show_ROI_selector()
            return window
        return core.ImageDisplayWindow(self.liveController, self.contrastManager, show_LUT=True, autoLevels=True)

    def setupImageDisplayTabs(self):
        self.imageDisplayTabs.addTab(self.imageDisplayWindow.widget, "Live View")

        if not self.live_only_mode:
            self.napariMultiChannelWidget = widgets.NapariMultiChannelWidget(
                self.objectiveStore, self.camera, self.contrastManager
            )
            self.imageDisplayTabs.addTab(self.napariMultiChannelWidget, "Multichannel Acquisition")

            from control.widgets_mosaic import UnifiedMosaicWidget

            # The mosaic is brought in, and each acquisition's mosaic record written, on threads of their
            # own that belong to this window: with no Mosaic View to show it in, the record is still made.
            self.mosaicRecorder = None
            try:
                self.signal_mosaic_record_event.connect(self._on_mosaic_record_event)
                self.signal_mosaic_record_shown.connect(self._on_mosaic_record_shown)
                self.mosaicRecorder = MosaicRecorder(
                    history_dir(),
                    listener=self.signal_mosaic_record_event.emit,
                    # The local copy starts from the pixel size its acquisition's mosaic has (RunInfo), as
                    # the detail and the overview do.
                    local_copy_max_bytes=lambda: int(control._def.MOSAIC_LOCAL_COPY_MAX_GB_PER_TIME_POINT * 1024**3),
                )
            except Exception:
                self.log.exception("Mosaic records will not be written.")
            self.mosaicIngest = MosaicIngest(recorder=self.mosaicRecorder, keep_stores=USE_NAPARI_FOR_MOSAIC_DISPLAY)
            self.unifiedMosaicWidget = None
            if USE_NAPARI_FOR_MOSAIC_DISPLAY:
                self.unifiedMosaicWidget = UnifiedMosaicWidget(
                    self.objectiveStore, self.camera, self.contrastManager, ingest=self.mosaicIngest
                )
                self.imageDisplayTabs.addTab(self.unifiedMosaicWidget, "Mosaic View")

            # Embedded NDViewer (lightweight) - initialized AFTER napari widgets because
            # NDV and napari both use vispy for OpenGL rendering. Initializing NDV first
            # can cause OpenGL context conflicts since both libraries share vispy state.
            self.ndviewerTab = None
            if control._def.ENABLE_NDVIEWER and not widgets.NDViewerTab.viewer_importable():
                self.log.warning(
                    "NDViewer tab unavailable: the ndviewer_light submodule is not checked out "
                    "(git submodule update --init software/control/ndviewer_light)"
                )
            elif control._def.ENABLE_NDVIEWER:
                try:
                    self.ndviewerTab = widgets.NDViewerTab()
                    self.imageDisplayTabs.addTab(self.ndviewerTab, "NDViewer")
                except ImportError:
                    self.log.warning("NDViewer tab unavailable: ndviewer_light module not installed")
                except (RuntimeError, OSError) as e:
                    self.log.exception(f"Failed to initialize NDViewer tab due to system error: {e}")
                except Exception:
                    self.log.exception("Failed to initialize NDViewer tab - unexpected error")

            # Connect plate-mode double-click on the unified widget to NDViewer navigation.
            if self.unifiedMosaicWidget is not None and self.ndviewerTab is not None:
                self.unifiedMosaicWidget.signal_well_fov_clicked.connect(self._on_plate_view_fov_clicked)
            elif self.unifiedMosaicWidget is None:
                self.log.debug("Mosaic/plate view not available, FOV click navigation disabled")
            elif self.ndviewerTab is None:
                self.log.debug("NDViewer tab not available, FOV click navigation disabled")

            # Gallery of the acquisitions saved under the saving folder: one opens in the NDViewer tab, shows
            # in the file browser, or hands its settings back to the multipoint tab it was run from. Its tab is
            # hidden while Squid has no viewer to open one with (_update_gallery_tab_visibility).
            from control.widgets_gallery import AcquisitionGalleryWidget

            self.acquisitionGalleryWidget = AcquisitionGalleryWidget(
                self.historyStore, import_root_provider=self._acquisition_saving_root
            )
            self.imageDisplayTabs.addTab(self.acquisitionGalleryWidget, "Gallery")

            # Asks the user to remove some of the local copies of the mosaics when they take a lot of disk.
            from control.widgets_mosaic_copies import FIRST_CHECK_MS, MosaicCopiesKeeper

            self.mosaicCopiesKeeper = MosaicCopiesKeeper(
                history_dir(),
                busy=self._acquisition_is_running,
                in_use=lambda: self.mosaicRecorder.entries_in_use() if self.mosaicRecorder is not None else set(),
                parent=self,
            )
            self.mosaicCopiesKeeper.check_in(FIRST_CHECK_MS)
            self._set_gallery_open_in_squid(acquiring=False)
            self._refresh_viewers()

            # z plot
            self.zPlotWidget = widgets.SurfacePlotWidget()
            dock_surface_plot = dock.Dock("Z Plot", autoOrientation=False)
            dock_surface_plot.showTitleBar()
            dock_surface_plot.addWidget(self.zPlotWidget)
            dock_surface_plot.setStretch(x=100, y=100)

            surface_plot_dockArea = dock.DockArea()
            surface_plot_dockArea.addDock(dock_surface_plot)

            self.imageDisplayTabs.addTab(surface_plot_dockArea, "Plots")

            # Connect the point clicked signal to move the stage
            self.zPlotWidget.signal_point_clicked.connect(self.move_to_mm)

        if SUPPORT_LASER_AUTOFOCUS:
            dock_laserfocus_image_display = dock.Dock("Focus Camera Image Display", autoOrientation=False)
            dock_laserfocus_image_display.showTitleBar()
            dock_laserfocus_image_display.addWidget(self.imageDisplayWindow_focus.widget)
            dock_laserfocus_image_display.setStretch(x=100, y=100)

            dock_laserfocus_liveController = dock.Dock("Laser Autofocus Settings", autoOrientation=False)
            dock_laserfocus_liveController.showTitleBar()
            dock_laserfocus_liveController.addWidget(self.laserAutofocusSettingWidget)
            dock_laserfocus_liveController.setStretch(x=100, y=100)
            dock_laserfocus_liveController.setFixedWidth(self.laserAutofocusSettingWidget.minimumSizeHint().width())

            dock_waveform = dock.Dock("Displacement Measurement", autoOrientation=False)
            dock_waveform.showTitleBar()
            dock_waveform.addWidget(self.waveformDisplay)
            dock_waveform.setStretch(x=100, y=40)

            dock_displayMeasurement = dock.Dock("Displacement Measurement Control", autoOrientation=False)
            dock_displayMeasurement.showTitleBar()
            dock_displayMeasurement.addWidget(self.displacementMeasurementWidget)
            dock_displayMeasurement.setStretch(x=100, y=40)
            dock_displayMeasurement.setFixedWidth(self.displacementMeasurementWidget.minimumSizeHint().width())

            laserfocus_dockArea = dock.DockArea()
            laserfocus_dockArea.addDock(dock_laserfocus_image_display)
            laserfocus_dockArea.addDock(
                dock_laserfocus_liveController, "right", relativeTo=dock_laserfocus_image_display
            )
            if SHOW_LEGACY_DISPLACEMENT_MEASUREMENT_WINDOWS:
                laserfocus_dockArea.addDock(dock_waveform, "bottom", relativeTo=dock_laserfocus_liveController)
                laserfocus_dockArea.addDock(dock_displayMeasurement, "bottom", relativeTo=dock_waveform)

            self.imageDisplayTabs.addTab(laserfocus_dockArea, self.LASER_BASED_FOCUS_TAB_NAME)

    def setupRecordTabWidget(self):
        if ENABLE_WELLPLATE_MULTIPOINT:
            self.recordTabWidget.addTab(self.wellplateMultiPointWidget, "Wellplate Multipoint")
        if ENABLE_FLEXIBLE_MULTIPOINT:
            self.recordTabWidget.addTab(self.flexibleMultiPointWidget, "Flexible Multipoint")
        if USE_TEMPLATE_MULTIPOINT:
            self.recordTabWidget.addTab(self.templateMultiPointWidget, "Template Multipoint")
        if self.fluidicsProtocolWidget is not None:
            self.recordTabWidget.addTab(self.fluidicsProtocolWidget, "Fluidics Protocol")
        if ENABLE_TRACKING:
            self.recordTabWidget.addTab(self.trackingControlWidget, "Tracking")
        if ENABLE_RECORDING:
            self.recordTabWidget.addTab(self.recordingControlWidget, "Simple Recording")
        self.recordTabWidget.currentChanged.connect(lambda: self.resizeCurrentTab(self.recordTabWidget))
        self.resizeCurrentTab(self.recordTabWidget)

    def _setup_alignment_widget(self):
        """Setup alignment widget and connect to navigation viewer and multipoint controller."""
        self.alignmentWidget = widgets.AlignmentWidget(self.imageDisplayWindow)

        self.alignmentWidget.signal_move_to_position.connect(self._alignment_move_to)
        self.alignmentWidget.signal_request_current_position.connect(self._alignment_provide_position)
        self.alignmentWidget.signal_auto_align_requested.connect(self._alignment_auto_align)
        self.alignmentWidget.signal_offset_set.connect(
            lambda x, y: self.log.info(f"Alignment offset active: ({x:.4f}, {y:.4f})mm")
        )
        self.alignmentWidget.signal_offset_cleared.connect(lambda: self.log.info("Alignment offset cleared"))

        self.multipointController.set_alignment_widget(self.alignmentWidget)
        self.navigationViewer.set_alignment_widget(self.alignmentWidget)
        self.log.info("Alignment widget setup complete")

    def _alignment_move_to(self, x_mm: float, y_mm: float):
        """Handle alignment widget request to move stage."""
        self.stage.move_x_to(x_mm)
        self.stage.move_y_to(y_mm)
        self.imageDisplayWindow.invalidate_current_image()

    def _alignment_provide_position(self):
        """Provide current stage position to alignment widget."""
        pos = self.stage.get_pos()
        self.alignmentWidget.set_current_position(pos.x_mm, pos.y_mm)

    def _alignment_auto_align(self, reference_image: np.ndarray):
        """Register the live view against the reference image and move the stage to cancel the displacement."""
        live_image = self.imageDisplayWindow.current_image()
        pixel_size_um = self.microscope.get_image_pixel_size_um()
        if not self.liveController.is_live or pixel_size_um is None:
            QMessageBox.warning(self, "Alignment Error", "Auto align needs a running live view and a known pixel size.")
            return
        if live_image is None:
            QMessageBox.warning(self, "Alignment Error", "No live frame since the last stage move yet; try again.")
            return

        dx_px, dy_px = control.utils.measure_translation_px(reference_image, live_image)
        self.log.info(f"Auto align: live view displaced by ({dx_px:.1f}, {dy_px:.1f}) px")
        self._move_stage_by_image_delta(dx_px, dy_px, pixel_size_um)

    def _move_stage_by_image_delta(self, delta_x_px: float, delta_y_px: float, pixel_size_um: float):
        """Shift the displayed image content by (-delta_x_px, -delta_y_px)."""
        delta_x_mm, delta_y_mm = control.utils.image_delta_to_stage_delta_mm(delta_x_px, delta_y_px, pixel_size_um)
        self.stage.move_x(delta_x_mm, blocking=False)
        self.stage.move_y(delta_y_mm, blocking=True)
        self.imageDisplayWindow.invalidate_current_image()  # the frame on screen predates this move

    def setupCameraTabWidget(self):
        if self.zLiftLoadingButton is not None:
            stages_tab = QWidget()
            stages_layout = QVBoxLayout(stages_tab)
            stages_layout.setContentsMargins(0, 0, 0, 0)
            stages_layout.addWidget(self.navigationWidget)
            stages_layout.addWidget(self.zLiftLoadingButton)
            self.cameraTabWidget.addTab(stages_tab, "Stages")
        else:
            self.cameraTabWidget.addTab(self.navigationWidget, "Stages")
        if self.zLiftWidget is not None:
            self.cameraTabWidget.addTab(self.zLiftWidget, "Z Lift")
        if self.piezoWidget:
            self.cameraTabWidget.addTab(self.piezoWidget, "Piezo")
        if ENABLE_NL5:
            self.cameraTabWidget.addTab(self.nl5Wdiget, "NL5")
        if ENABLE_SPINNING_DISK_CONFOCAL:
            self.cameraTabWidget.addTab(self.spinningDiskConfocalWidget, "Confocal")
        if self.emission_filter_wheel:
            self.cameraTabWidget.addTab(self.filterControllerWidget, "Emission Filter")
        self.cameraTabWidget.addTab(self.cameraSettingWidget, "Camera")
        self.cameraTabWidget.addTab(self.autofocusWidget, "Contrast AF")
        if SUPPORT_LASER_AUTOFOCUS:
            self.cameraTabWidget.addTab(self.laserAutofocusControlWidget, "Laser AF")
        self.cameraTabWidget.addTab(self.focusMapWidget, "Focus Map")
        if self.laserEngineWidget:
            self.cameraTabWidget.addTab(self.laserEngineWidget, "Laser Engine")
        if self.versaLaseWidget:
            self.cameraTabWidget.addTab(self.versaLaseWidget, "VersaLase")
        self.cameraTabWidget.currentChanged.connect(lambda: self.resizeCurrentTab(self.cameraTabWidget))
        self.resizeCurrentTab(self.cameraTabWidget)

        # RAM monitor widget (always create, visibility controlled by setting)
        self.ramMonitorWidget = widgets.RAMMonitorWidget()
        self.ramMonitorWidget.setVisible(False)
        self._ram_monitor_should_show = False

        # Backpressure monitor widget (always create, visibility controlled during acquisition)
        self.backpressureMonitorWidget = widgets.BackpressureMonitorWidget()
        self.backpressureMonitorWidget.setVisible(False)
        self._bp_monitor_should_show = False

        # Warning/Error display widget (auto-hides when empty)
        self.warningErrorWidget = widgets.WarningErrorWidget()
        self.warningErrorWidget.setVisible(False)
        self._warning_handler = None

    def setup_layout(self):
        layout = QVBoxLayout()

        # Add warning banner if simulated disk I/O mode is enabled
        import control._def

        if control._def.SIMULATED_DISK_IO_ENABLED:
            simulated_io_banner = QLabel("  SIMULATED DISK I/O - Images are encoded but NOT saved to disk  ")
            theme.set_role(simulated_io_banner, "banner-danger")
            simulated_io_banner.setAlignment(Qt.AlignCenter)
            layout.addWidget(simulated_io_banner)

        theme.set_role(self.profileWidget, "card")
        theme.set_role(self.liveControlWidget, "card")
        layout.addWidget(self.profileWidget)
        layout.addWidget(self.liveControlWidget)

        layout.addWidget(self.cameraTabWidget)

        if SHOW_DAC_CONTROL:
            theme.set_role(self.dacControlWidget, "card")
            layout.addWidget(self.dacControlWidget)

        # Create a widget to hold sample settings and navigation viewer
        navigation_section_widget = QWidget()
        theme.set_role(navigation_section_widget, "card")
        navigation_section_layout = QVBoxLayout()
        navigation_section_layout.setContentsMargins(0, 0, 0, 0)
        navigation_section_layout.setSpacing(0)
        navigation_section_layout.addWidget(self.sampleSettingsWidget)
        navigation_section_layout.addWidget(self.navigationViewer)
        navigation_section_widget.setLayout(navigation_section_layout)

        # Create a splitter between recordTabWidget and navigation section (50/50)
        splitter = QSplitter(Qt.Vertical)
        splitter.addWidget(self.recordTabWidget)
        splitter.addWidget(navigation_section_widget)
        splitter.setStretchFactor(0, 1)  # recordTabWidget 50%
        splitter.setStretchFactor(1, 1)  # navigation section 50%

        layout.addWidget(splitter)

        # Add performance mode toggle button at the bottom with natural height
        if not self.live_only_mode:
            self.performanceModeToggle = QPushButton("Enable Performance Mode")
            self.performanceModeToggle.setCheckable(True)
            self.performanceModeToggle.setChecked(self.performance_mode)
            self.performanceModeToggle.clicked.connect(self.togglePerformanceMode)
            layout.addWidget(self.performanceModeToggle)

        self.centralWidget = QWidget()
        self.centralWidget.setLayout(layout)
        self.centralWidget.setFixedWidth(self.centralWidget.minimumSizeHint().width())

        self.setupSingleWindowLayout()

        # Add RAM monitor widget to left side of status bar
        # Visibility update is deferred to showEvent since status bar isn't visible until window is shown
        if self.ramMonitorWidget is not None:
            self.statusBar().addWidget(self.ramMonitorWidget)  # Left-aligned

        # Add backpressure monitor widget to status bar (next to RAM monitor)
        # Only visible during acquisition when throttling is enabled
        if self.backpressureMonitorWidget is not None:
            self.statusBar().addWidget(self.backpressureMonitorWidget)  # Left-aligned

        # Add warning/error display widget to status bar
        # Auto-hides when no messages pending, and a pending message shows the status bar
        if self.warningErrorWidget is not None:
            self.statusBar().addWidget(self.warningErrorWidget)  # Left-aligned
            self.warningErrorWidget.signal_messages_changed.connect(self._update_status_bar_visibility)

        # A transient message (e.g. "Stage homed") shows the status bar for as long as it is displayed
        # A bound method, not a lambda: under PyQt6 a garbage collection can free a lambda slot while the window's
        # C++ side still lives (a closed window awaiting deletion), and its status-bar timer then calls freed memory.
        self.statusBar().messageChanged.connect(self._on_status_bar_message_changed)

    def _getMainWindowMinimumSize(self):
        """
        We want our main window to fit on the primary screen, so grab the users primary screen and return
        something slightly smaller than that.
        """
        # QApplication.primaryScreen() works on Qt 5 and 6 (QDesktopWidget was removed in Qt 6).
        primary_screen_size = QApplication.primaryScreen().size()

        height_min = int(0.9 * primary_screen_size.height())
        width_min = int(0.96 * primary_screen_size.width())

        return (width_min, height_min)

    def setupSingleWindowLayout(self):
        main_dockArea = dock.DockArea()

        dock_display = dock.Dock("Image Display", autoOrientation=False)
        dock_display.showTitleBar()
        dock_display.addWidget(self.imageDisplayTabs)
        dock_display.setStretch(x=100, y=100)
        main_dockArea.addDock(dock_display)

        self.dock_wellSelection = dock.Dock("Well Selector", autoOrientation=False)
        self.dock_wellSelection.showTitleBar()
        self.dock_wellSelection.addWidget(self.wellSelectionWidget)
        self.dock_wellSelection.setFixedHeight(self.dock_wellSelection.minimumSizeHint().height())
        main_dockArea.addDock(self.dock_wellSelection, "bottom")

        dock_controlPanel = dock.Dock("Controls", autoOrientation=False)
        dock_controlPanel.addWidget(self.centralWidget)
        dock_controlPanel.setStretch(x=1, y=None)
        dock_controlPanel.setFixedWidth(dock_controlPanel.minimumSizeHint().width())
        main_dockArea.addDock(dock_controlPanel, "right")
        self.setCentralWidget(main_dockArea)

        self.setMinimumSize(*self._getMainWindowMinimumSize())
        self.onTabChanged(self.recordTabWidget.currentIndex())

    def make_connections(self):
        self.streamHandler.signal_new_frame_received.connect(self.liveController.on_new_frame)
        self.streamHandler.packet_image_to_write.connect(self.imageSaver.enqueue)
        self.liveController.signal_warning.connect(self._on_live_controller_warning)

        if ENABLE_FLEXIBLE_MULTIPOINT:
            self.flexibleMultiPointWidget.signal_acquisition_started.connect(self.toggleAcquisitionStart)
            self.signal_performance_mode_changed.connect(self.flexibleMultiPointWidget.set_performance_mode)

        if ENABLE_WELLPLATE_MULTIPOINT:
            self.wellplateMultiPointWidget.signal_acquisition_started.connect(self.toggleAcquisitionStart)
            self.wellplateMultiPointWidget.signal_toggle_live_scan_grid.connect(self.toggle_live_scan_grid)
            self.signal_performance_mode_changed.connect(self.wellplateMultiPointWidget.set_performance_mode)

        if self.fluidicsProtocolWidget is not None:
            # widget-to-widget wiring lives in wire_fluidics; only GUI-owned objects here
            self.fluidicsProtocolWidget.signal_acquisition_started.connect(self.toggleAcquisitionStart)
            self.fluidicsProtocolWidget.signal_acquisition_started.connect(self._set_fluidics_protocol_active)
            self.fluidicsProtocolWidget.signal_show_fluidics_tab.connect(
                lambda: self.imageDisplayTabs.setCurrentWidget(self.fluidicsDisplayTab)
            )
            self.fluidicsProtocolWidget.signal_run_notification.connect(self._handle_fluidics_notification)
            # the record tab's height is fitted to its page; refit it when the run card or HELD panel appears
            self.fluidicsProtocolWidget.signal_size_changed.connect(lambda: self.resizeCurrentTab(self.recordTabWidget))

        self.profileWidget.signal_profile_changed.connect(self.liveControlWidget.refresh_mode_list)

        self.liveControlWidget.signal_newExposureTime.connect(self.cameraSettingWidget.set_exposure_time)
        self.liveControlWidget.signal_newAnalogGain.connect(self.cameraSettingWidget.set_analog_gain)
        if not self.live_only_mode:
            self.liveControlWidget.signal_start_live.connect(self.onStartLive)
            self.liveControlWidget.signal_show_live_view.connect(self.onShowLiveView)
        self.liveControlWidget.update_camera_settings()

        self.connectSlidePositionController()
        self._connect_stage_homing()

        self.navigationViewer.signal_coordinates_clicked.connect(self.move_from_click_mm)
        self.objectivesWidget.signal_objective_changed.connect(self.navigationViewer.redraw_fov)
        self.objectivesWidget.signal_swap_active.connect(self._on_objective_swap_active)
        self.cameraSettingWidget.signal_binning_changed.connect(self.navigationViewer.redraw_fov)
        # Sensor mode changes (readout speed) can shift the valid exposure range;
        # refresh the exposure control the user actually sees (LiveControlWidget's),
        # since CameraSettingsWidget's own exposure entry is hidden here
        # (include_gain_exposure_time=False). The focus camera has no
        # LiveControlWidget, so its CameraSettingsWidget signal is left unconnected.
        self.cameraSettingWidget.signal_sensor_mode_changed.connect(self.liveControlWidget.refresh_exposure_time_limits)
        if ENABLE_FLEXIBLE_MULTIPOINT:
            self.objectivesWidget.signal_objective_changed.connect(self.flexibleMultiPointWidget.update_fov_positions)
        # TODO(imo): Fix position updates after removal of navigation controller
        self.movement_updater.position_after_move.connect(self.navigationViewer.draw_fov_current_location)
        self.multipointController.signal_register_current_fov.connect(self.navigationViewer.register_fov)
        self.multipointController.signal_current_configuration.connect(self.liveControlWidget.update_ui_for_mode)
        if self.piezoWidget:
            self.movement_updater.piezo_z_um.connect(self.piezoWidget.update_displacement_um_display)
        self.multipointController.signal_set_display_tabs.connect(self.setAcquisitionDisplayTabs)

        # Unified mosaic widget: save hooks and its data feed. The feed is not part of
        # napari_connections because performance mode keeps it: the mosaic still
        # builds during the run and only its redraw is deferred, by keeping the tab hidden
        # until the run finishes (UnifiedMosaicWidget.showEvent, toggleAcquisitionStart).
        self.multipointController.signal_acquisition_save_target.connect(self._on_acquisition_save_target)
        # Frames, the plate layout and the start and end of acquisitions and time points do not come
        # through Qt signals: the controller hands them to the mosaic's ingestion thread directly.
        self.multipointController.mosaic_ingest = getattr(self, "mosaicIngest", None)
        self.multipointController.mosaic_saver = self.unifiedMosaicWidget
        if self.unifiedMosaicWidget is not None:
            self.unifiedMosaicWidget.signal_coordinates_clicked.connect(self.move_from_click_mm)
            self.unifiedMosaicWidget.signal_clear_viewer.connect(self.navigationViewer.clear_slide)
            # Only a Clear by hand ends a record that is being read back: the view also drops its layers
            # by itself (the first tile after the pixel size was changed, say), and goes on.
            self.unifiedMosaicWidget.signal_user_cleared.connect(self._stop_mosaic_replay)
            # Which recorded acquisitions the view shows is kept on disk, so that they can be brought back
            # after a Clear, or after Squid was closed.
            self.unifiedMosaicWidget.signal_view_sources.connect(self._on_mosaic_view_sources)
            self.unifiedMosaicWidget.signal_restore_requested.connect(self._restore_mosaic_view)
            self.multipointController.signal_acquisition_start.connect(self._on_mosaic_acquisition_start)
            self.multipointController.acquisition_finished.connect(self._on_mosaic_acquisition_finished)
            self._load_mosaic_view_file()
            if ENABLE_WELLPLATE_MULTIPOINT:  # ROI shape drawing in mosaic mode
                self.wellplateMultiPointWidget.signal_manual_shape_mode.connect(
                    self.unifiedMosaicWidget.enable_shape_drawing
                )
                self.unifiedMosaicWidget.signal_shape_drawn.connect(self.wellplateMultiPointWidget.update_manual_shape)

        # Laser engine readiness gate — modal progress dialog while waiting at timepoint boundaries.
        self.multipointController.signal_laser_engine_waiting.connect(self._show_laser_engine_dialog)
        self.multipointController.signal_laser_engine_ready.connect(self._hide_laser_engine_dialog)

        # RAM monitor widget connections - use controller signals which fire AFTER memory monitor is created
        self.multipointController.signal_acquisition_start.connect(self._connect_ram_monitor_widget)
        self.multipointController.acquisition_finished.connect(self._disconnect_ram_monitor_widget)

        # Backpressure monitor widget connections - fires AFTER worker is created
        self.multipointController.signal_acquisition_start.connect(self._connect_backpressure_monitor_widget)
        self.multipointController.acquisition_finished.connect(self._disconnect_backpressure_monitor_widget)

        # The controller stops live at the start of every run (GUI, TCP, fluidics) and, only when the INI sets
        # resume_live_after_acquisition, turns it back on at the end: Live and Snap are locked in between.
        # The lock lands on preparing, before the run stops live: a TCP run prepares on the server's thread
        # while the GUI still takes clicks. The start re-syncs the button once live is off.
        self.multipointController.acquisition_preparing.connect(
            lambda: self.liveControlWidget.set_acquisition_running(True)
        )
        self.multipointController.signal_acquisition_start.connect(
            lambda: self.liveControlWidget.set_acquisition_running(True)
        )
        self.multipointController.acquisition_finished.connect(
            lambda: self.liveControlWidget.set_acquisition_running(False)
        )

        # NDViewer push-based API connections
        if self.ndviewerTab is not None:
            # TIFF mode signals
            self.multipointController.ndviewer_start_acquisition.connect(self.ndviewerTab.start_acquisition)
            self.multipointController.ndviewer_register_image.connect(self.ndviewerTab.register_image)
            self.multipointController.acquisition_finished.connect(self.ndviewerTab.end_acquisition)
            # Zarr mode signals
            self.multipointController.ndviewer_start_zarr_acquisition.connect(self.ndviewerTab.start_zarr_acquisition)
            self.multipointController.ndviewer_start_zarr_acquisition_6d.connect(
                self.ndviewerTab.start_zarr_acquisition_6d
            )
            self.multipointController.ndviewer_notify_zarr_frame.connect(self.ndviewerTab.notify_zarr_frame)
            self.multipointController.ndviewer_end_zarr_acquisition.connect(self.ndviewerTab.end_zarr_acquisition)

        # Acquisition history: the finished run's preview waits for its last mosaic overview save (live-only too).
        # No preview work while a run is under way: the recorder queues preview requests until it is over.
        self.multipointController.signal_acquisition_start.connect(self._on_history_acquisition_start)
        self.multipointController.signal_history_run_started.connect(self._on_history_run_started)
        self.multipointController.timepoint_finished.connect(self._on_history_timepoint_finished)
        self.multipointController.acquisition_finished.connect(self._on_history_acquisition_finished)
        if self.unifiedMosaicWidget is not None:
            self.unifiedMosaicWidget.signal_view_saved.connect(self._on_history_view_saved)

        if self.acquisitionGalleryWidget is not None:
            gallery = self.acquisitionGalleryWidget
            gallery.signal_open_in_squid.connect(self._open_acquisition_in_ndviewer)
            gallery.signal_open_in_window.connect(self._open_acquisition_in_window)
            gallery.signal_open_mosaic.connect(self._open_mosaic_record)
            gallery.set_open_mosaic(self.unifiedMosaicWidget is not None)
            gallery.signal_load_settings.connect(self._load_acquisition_settings_from_folder)
            gallery.signal_shown.connect(self._refresh_ndviewer_launcher)
            self.multipointController.signal_acquisition_start.connect(self._on_gallery_acquisition_start)
            self.multipointController.acquisition_finished.connect(self._on_gallery_acquisition_finished)
            self.multipointController.signal_acquisition_progress.connect(self._on_gallery_acquisition_progress)
            self.multipointController.signal_region_progress.connect(self._on_gallery_region_progress)
            self.multipointController.acquisition_finished.connect(self._refresh_gallery_after_acquisition)
            # Not while the tab is hidden for lack of a viewer: _update_gallery_tab_visibility offers it then.
            if self.imageDisplayTabs.isTabVisible(self.imageDisplayTabs.indexOf(gallery)):
                QTimer.singleShot(0, gallery.offer_initial_import)

        self.recordTabWidget.currentChanged.connect(self.onTabChanged)
        if not self.live_only_mode:
            self.imageDisplayTabs.currentChanged.connect(self.onDisplayTabChanged)

        self.streamHandler.image_to_display.connect(self.imageDisplay.enqueue)
        self.imageDisplay.image_to_display.connect(self.imageDisplayWindow.display_image)
        self.autofocusController.image_to_display.connect(self.imageDisplayWindow.display_image)
        self.multipointController.image_to_display.connect(self.imageDisplayWindow.display_image)
        self.liveControlWidget.signal_autoLevelSetting.connect(self.imageDisplayWindow.set_autolevel)
        self.imageDisplayWindow.image_click_coordinates.connect(self.move_from_click_image)
        self.imageDisplayWindow.signal_z_um_delta.connect(self.move_z_from_scroll)

        self.makeNapariConnections()

        self.wellplateFormatWidget.signalWellplateSettings.connect(self.navigationViewer.update_wellplate_settings)
        self.wellplateFormatWidget.signalWellplateSettings.connect(self.scanCoordinates.update_wellplate_settings)
        self.wellplateFormatWidget.signalWellplateSettings.connect(self.wellSelectionWidget.onWellplateChanged)
        self.wellplateFormatWidget.signalWellplateSettings.connect(
            lambda settings: self.onWellplateChanged(settings.format)
        )

        self.wellSelectionWidget.signal_wellSelectedPos.connect(self.move_to_mm)
        if ENABLE_WELLPLATE_MULTIPOINT:
            self.wellSelectionWidget.signal_wellSelected.connect(self.wellplateMultiPointWidget.update_well_coordinates)
            self.objectivesWidget.signal_objective_changed.connect(
                self.wellplateMultiPointWidget.handle_objective_change
            )

        self.profileWidget.signal_profile_changed.connect(
            lambda: self.liveControlWidget.select_new_microscope_mode_by_name(
                self.liveControlWidget.currentConfiguration.name
            )
        )
        self.objectivesWidget.signal_objective_changed.connect(
            lambda: self.liveControlWidget.select_new_microscope_mode_by_name(
                self.liveControlWidget.currentConfiguration.name
            )
        )

        if SUPPORT_LASER_AUTOFOCUS:

            def slot_settings_changed_laser_af():
                self.laserAutofocusController.on_settings_changed()
                self.laserAutofocusControlWidget.update_init_state()
                self.laserAutofocusSettingWidget.update_values()

            self.profileWidget.signal_profile_changed.connect(slot_settings_changed_laser_af)
            self.objectivesWidget.signal_objective_changed.connect(slot_settings_changed_laser_af)
            self.laserAutofocusSettingWidget.signal_newExposureTime.connect(
                self.cameraSettingWidget_focus_camera.set_exposure_time
            )
            self.laserAutofocusSettingWidget.signal_newAnalogGain.connect(
                self.cameraSettingWidget_focus_camera.set_analog_gain
            )
            self.laserAutofocusSettingWidget.signal_apply_settings.connect(
                self.laserAutofocusControlWidget.update_init_state
            )
            self.laserAutofocusSettingWidget.signal_laser_spot_location.connect(self.imageDisplayWindow_focus.mark_spot)
            self.laserAutofocusSettingWidget.update_exposure_time(
                self.laserAutofocusSettingWidget.exposure_spinbox.value()
            )
            self.laserAutofocusSettingWidget.update_analog_gain(
                self.laserAutofocusSettingWidget.analog_gain_spinbox.value()
            )
            self.laserAutofocusController.signal_cross_correlation.connect(
                self.laserAutofocusSettingWidget.show_cross_correlation_result
            )

            # A run reads the laser autofocus settings and owns the focus camera and z: both panels are locked from
            # preparing until it finishes, like Live and Snap above.
            def lock_laser_af_panels(running: bool):
                self.laserAutofocusSettingWidget.set_acquisition_running(running)
                self.laserAutofocusControlWidget.set_acquisition_running(running)

            self.multipointController.acquisition_preparing.connect(lambda: lock_laser_af_panels(True))
            self.multipointController.signal_acquisition_start.connect(lambda: lock_laser_af_panels(True))
            self.multipointController.acquisition_finished.connect(lambda: lock_laser_af_panels(False))

            def slot_full_sensor_view(enabled: bool):
                # while the focus camera streams its whole sensor, outline where the crop region sits
                settings = self.laserAutofocusController.laser_af_properties
                if enabled and self.laserAutofocusController.is_initialized:
                    self.imageDisplayWindow_focus.show_region_outline(
                        settings.x_offset, settings.y_offset, settings.width, settings.height
                    )
                else:
                    self.imageDisplayWindow_focus.hide_region_outline()

            self.laserAutofocusController.signal_full_sensor_view_changed.connect(slot_full_sensor_view)

            def slot_initialize_region(region):
                # While the area that Initialize will search is being selected, it is drawn on the frame of the whole
                # sensor, and a click on the frame moves it. None: it is not being selected.
                self.imageDisplayWindow_focus.set_point_selection(region is not None)
                if region is None:
                    self.imageDisplayWindow_focus.hide_selected_region()
                else:
                    self.imageDisplayWindow_focus.show_selected_region(*region)

            self.laserAutofocusSettingWidget.signal_initialize_region.connect(slot_initialize_region)
            self.imageDisplayWindow_focus.signal_point_selected.connect(
                self.laserAutofocusSettingWidget.set_initialize_region_centre
            )

            self.streamHandler_focus_camera.signal_new_frame_received.connect(
                self.liveController_focus_camera.on_new_frame
            )
            self.streamHandler_focus_camera.image_to_display.connect(self.imageDisplayWindow_focus.display_image)

            # The legacy displacement measurement computes a whole-frame centroid on the GUI
            # thread for every live frame, which makes full-sensor focus-camera live crawl.
            # Only run it when its windows are actually shown.
            if SHOW_LEGACY_DISPLACEMENT_MEASUREMENT_WINDOWS:
                self.streamHandler_focus_camera.image_to_display.connect(
                    self.displacementMeasurementController.update_measurement
                )
                self.displacementMeasurementController.signal_plots.connect(self.waveformDisplay.plot)
                self.displacementMeasurementController.signal_readings.connect(
                    self.displacementMeasurementWidget.display_readings
                )
            self.laserAutofocusController.image_to_display.connect(self.imageDisplayWindow_focus.display_image)

            # Add connection for piezo position updates
            if self.piezoWidget:
                self.laserAutofocusController.signal_piezo_position_update.connect(
                    self.piezoWidget.update_displacement_um_display
                )

        if ENABLE_SPINNING_DISK_CONFOCAL:
            self.spinningDiskConfocalWidget.prepare_for_widefield = self.liveController.prepare_for_widefield
            for signal, running in (
                (self.multipointController.acquisition_preparing, True),
                (self.multipointController.signal_acquisition_start, True),
                (self.multipointController.acquisition_finished, False),
            ):
                signal.connect(lambda running=running: self.spinningDiskConfocalWidget.set_acquisition_running(running))
            self.spinningDiskConfocalWidget.signal_toggle_confocal_widefield.connect(
                self.liveController.toggle_confocal_widefield
            )
            self.spinningDiskConfocalWidget.signal_toggle_confocal_widefield.connect(
                lambda: self.liveControlWidget.select_new_microscope_mode_by_name(
                    self.liveControlWidget.currentConfiguration.name
                )
            )
        # Per-channel iris values exist only on the X-Light widget; the Dragonfly has no irises.
        if isinstance(self.spinningDiskConfocalWidget, widgets.SpinningDiskConfocalWidget):
            # Update iris UI when channel changes
            self.liveControlWidget.signal_live_configuration.connect(
                self.spinningDiskConfocalWidget.update_iris_from_config
            )
            # Save iris values to config when changed (persistence through LiveControlWidget)
            self.spinningDiskConfocalWidget.signal_illumination_iris_changed.connect(
                self.liveControlWidget.update_config_illumination_iris
            )
            self.spinningDiskConfocalWidget.signal_emission_iris_changed.connect(
                self.liveControlWidget.update_config_emission_iris
            )
            # Sync iris UI from the initial channel config (signal wasn't connected during __init__)
            if self.liveControlWidget.currentConfiguration:
                self.spinningDiskConfocalWidget.update_iris_from_config(self.liveControlWidget.currentConfiguration)

        # Connect to plot xyz data when coordinates are saved
        self.multipointController.signal_coordinates.connect(self.zPlotWidget.add_point)

        def plot_after_each_region(current_region: int, total_regions: int, current_timepoint: int):
            if current_region > 1:
                self.zPlotWidget.plot()
            self.zPlotWidget.clear()

        self.multipointController.signal_acquisition_progress.connect(plot_after_each_region)
        # Since we don't get a region progress call after the last, make sure there's one last plot for
        # the final region.
        self.multipointController.acquisition_finished.connect(self.zPlotWidget.plot)

        # Connect well selector button
        if hasattr(self.imageDisplayWindow, "btn_well_selector"):
            self.imageDisplayWindow.btn_well_selector.clicked.connect(
                lambda: self.toggleWellSelector(not self.dock_wellSelection.isVisible())
            )

    def setup_movement_updater(self):
        # We provide a few signals about the system's physical movement to other parts of the UI.  Ideally, they other
        # parts would register their interest (instead of us needing to know that they want to hear about the movements
        # here), but as an intermediate pumping it all from one location is better than nothing.
        self.movement_updater = MovementUpdater(stage=self.stage, piezo=self.piezo)
        self.movement_update_timer = QTimer()
        self.movement_update_timer.setInterval(100)
        self.movement_update_timer.timeout.connect(self.movement_updater.do_update)
        self.movement_update_timer.start()

    def makeNapariConnections(self):
        """Collect the (signal, slot[, connection_type]) pairs that performance mode disconnects.

        That is the multichannel view's feed; the mosaic's is permanent (see make_connections).
        """
        self.napari_connections = []

        if not self.live_only_mode:
            self.napari_connections += [
                (self.multipointController.napari_layers_init, self.napariMultiChannelWidget.initLayers),
                (self.multipointController.napari_layers_update, self.napariMultiChannelWidget.updateLayers),
            ]

            if ENABLE_FLEXIBLE_MULTIPOINT:
                self.napari_connections += [
                    (
                        self.flexibleMultiPointWidget.signal_acquisition_channels,
                        self.napariMultiChannelWidget.initChannels,
                    ),
                    (
                        self.flexibleMultiPointWidget.signal_acquisition_shape,
                        self.napariMultiChannelWidget.initLayersShape,
                    ),
                ]

            if ENABLE_WELLPLATE_MULTIPOINT:
                self.napari_connections += [
                    (
                        self.wellplateMultiPointWidget.signal_acquisition_channels,
                        self.napariMultiChannelWidget.initChannels,
                    ),
                    (
                        self.wellplateMultiPointWidget.signal_acquisition_shape,
                        self.napariMultiChannelWidget.initLayersShape,
                    ),
                ]
            if self.qtImagingPort is not None:
                self.napari_connections += [
                    (
                        self.qtImagingPort.signal_acquisition_channels,
                        self.napariMultiChannelWidget.initChannels,
                    ),
                    (
                        self.qtImagingPort.signal_acquisition_shape,
                        self.napariMultiChannelWidget.initLayersShape,
                    ),
                ]

            # Make initial connections
            self.updateNapariConnections()

            # Not in napari_connections: Performance Mode must not disconnect it. Enabled
            # mid-acquisition, the viewer would otherwise stay in the 2D it was switched to.
            self.multipointController.acquisition_finished.connect(self.napariMultiChannelWidget.finishAcquisition)

    def updateNapariConnections(self):
        """Performance mode disconnects the multichannel napari view; leaving it reconnects it.

        Disconnect first so repeated calls are idempotent: plain connect() stacks a second
        connection instead of raising. (Qt.UniqueConnection would do this but can't be OR'd
        with the requested connection type under PyQt6.)
        """
        for signal, slot, *connection_type in self.napari_connections:
            try:
                signal.disconnect(slot)
            except TypeError:
                pass  # not connected yet
            if not self.performance_mode:
                signal.connect(slot, *connection_type)

    def _set_napari_tabs_enabled(self, enabled: bool):
        """Enable or disable the napari display tabs; disabling also returns to Live View."""
        for i in range(1, self.imageDisplayTabs.count()):
            if self.imageDisplayTabs.tabText(i) not in (self.LASER_BASED_FOCUS_TAB_NAME, self.FLUIDICS_TAB_NAME):
                self.imageDisplayTabs.setTabEnabled(i, enabled)

        if not enabled:
            self.imageDisplayTabs.setCurrentIndex(0)  # Live View

    def togglePerformanceMode(self):
        self.performance_mode = self.performanceModeToggle.isChecked()
        button_txt = "Disable" if self.performance_mode else "Enable"
        self.performanceModeToggle.setText(button_txt + " Performance Mode")
        self.updateNapariConnections()
        self._set_napari_tabs_enabled(not self.performance_mode)
        self.signal_performance_mode_changed.emit(self.performance_mode)
        print(f"Performance mode {'enabled' if self.performance_mode else 'disabled'}")

    def _on_acquisition_save_target(self, save_target):
        """Route the controller's per-run save dir to the unified widget."""
        if self.unifiedMosaicWidget is not None:
            self.unifiedMosaicWidget.set_acquisition_save_target(save_target)

    def _on_live_controller_warning(self, message: str) -> None:
        """Non-modal warning from LiveController. 5s rate-limit; one popup max."""
        self.log.warning(message)
        now = time.monotonic()
        last = getattr(self, "_last_live_warning_s", 0.0)
        if now - last < 5.0:
            return
        self._last_live_warning_s = now
        prior = getattr(self, "_live_warning_box", None)
        if prior is not None:
            try:
                prior.close()
            except RuntimeError:
                pass  # C++ side already deleted via WA_DeleteOnClose
        box = QMessageBox(self)
        box.setAttribute(Qt.WA_DeleteOnClose)
        box.setIcon(QMessageBox.Warning)
        box.setWindowTitle("Laser engine")
        box.setText(message)
        box.setStandardButtons(QMessageBox.Ok)
        box.destroyed.connect(lambda _=None: setattr(self, "_live_warning_box", None))
        self._live_warning_box = box
        box.show()

    def _show_laser_engine_dialog(self, channel_keys: list) -> None:
        """Show a non-cancelable modal progress dialog while the worker waits
        for the laser engine to reach ACTIVE on the requested channel(s).

        The standard Abort button still works — `wait_until_ready` is wired to
        `abort_requested_fn`, so the worker breaks out of the gate normally.
        """
        from qtpy.QtWidgets import QProgressDialog
        from qtpy.QtCore import Qt

        msg = (
            f"Waiting for laser engine to be ready: {', '.join(channel_keys)}…\n"
            "(acquisition will resume automatically)"
        )
        # Non-modal: the main window's Abort button must remain reachable while the
        # dialog is up. We just float it as a regular always-on-top window.
        self._laser_engine_dialog = QProgressDialog(msg, "", 0, 0, self)
        self._laser_engine_dialog.setWindowTitle("Laser engine warming up")
        self._laser_engine_dialog.setCancelButton(None)
        self._laser_engine_dialog.setWindowModality(Qt.NonModal)
        self._laser_engine_dialog.setWindowFlags(self._laser_engine_dialog.windowFlags() | Qt.WindowStaysOnTopHint)
        # Capture the engine reference at show-time so later addon swaps can't
        # leak this status_updated connection.
        engine = self.microscope.addons.squid_laser_engine
        self._laser_engine_dialog_engine = engine
        if engine is not None:
            engine.status_updated.connect(self._update_laser_engine_dialog_label)
        self._laser_engine_dialog.show()

    def _update_laser_engine_dialog_label(self, status) -> None:
        dlg = getattr(self, "_laser_engine_dialog", None)
        if dlg is None or not dlg.isVisible():
            return
        lines = []
        for key, info in status.channels.items():
            lines.append(f"  {key}: {info.display_state.name}")
        dlg.setLabelText("Waiting for laser engine to be ready…\n" + "\n".join(lines))

    def _hide_laser_engine_dialog(self) -> None:
        dlg = getattr(self, "_laser_engine_dialog", None)
        if dlg is None:
            return
        engine = getattr(self, "_laser_engine_dialog_engine", None)
        if engine is not None:
            try:
                engine.status_updated.disconnect(self._update_laser_engine_dialog_label)
            except TypeError:
                # PyQt raises TypeError when the slot wasn't connected. RuntimeError
                # would indicate the C++ object was destroyed — let that surface.
                pass
        dlg.close()
        self._laser_engine_dialog = None
        self._laser_engine_dialog_engine = None

    def setAcquisitionDisplayTabs(self, selected_configurations, Nz, xy_mode=None):
        if self._fluidics_protocol_active:
            return  # the display stays on the Fluidics tab for the whole protocol run
        if self.performance_mode:
            self.imageDisplayTabs.setCurrentIndex(0)
            return
        if self.live_only_mode:
            return

        # Only "Select Wells" produces a plate layout. Other scan modes (Current
        # Position, Manual, Load Coordinates without a plate format) would stack
        # tiles at the origin if the widget is in Plate View — prompt the user
        # to switch to Full View and clear before tiles arrive.
        if self.unifiedMosaicWidget is not None and xy_mode != "Select Wells":
            self.unifiedMosaicWidget.maybe_switch_to_full_view(xy_mode or "")

        if Nz == 1 and self.unifiedMosaicWidget is not None:
            self.imageDisplayTabs.setCurrentWidget(self.unifiedMosaicWidget)
        else:
            self.imageDisplayTabs.setCurrentWidget(self.napariMultiChannelWidget)

    def openLedMatrixSettings(self):
        if SUPPORT_SCIMICROSCOPY_LED_ARRAY:
            dialog = widgets.LedMatrixSettingsDialog(self.liveController.led_array)
            dialog.exec_()

    def _build_appearance_menu(self, settings_menu):
        """Settings > Appearance: Classic / Dark. Classic <-> Dark changes apply after a restart."""
        # The theme the machine ini asks for. It differs from the active theme after a deferred Classic
        # transition or a failed save, and the menu marks that difference "(after restart)".
        self._saved_theme = theme.load_theme_choice()
        self.appearance_actions = {}
        appearance_menu = settings_menu.addMenu("Appearance")
        group = QActionGroup(self)
        group.setExclusive(True)
        for name in theme.THEMES:
            action = QAction(name.capitalize(), self)
            action.setMenuRole(QAction.NoRole)
            action.setCheckable(True)
            group.addAction(action)
            appearance_menu.addAction(action)
            action.triggered.connect(lambda _=False, c=name: self._on_theme_chosen(c))
            self.appearance_actions[name] = action
        self._appearance_group = group
        self._refresh_appearance_labels()

    def _refresh_appearance_labels(self):
        active = theme.manager().current
        pending = self._saved_theme if self._saved_theme != active else None
        for name, action in self.appearance_actions.items():
            action.setText(name.capitalize() + (" (after restart)" if name == pending else ""))
        self.appearance_actions[pending or active].setChecked(True)

    def _on_theme_chosen(self, choice):
        manager = theme.manager()
        if choice == manager.current and choice == self._saved_theme:
            return  # already active and already saved: nothing to do
        saved = theme.save_theme_choice(control._def.CACHED_CONFIG_FILE_PATH, choice)
        if saved:
            self._saved_theme = choice
        # A failed save leaves the ini (and so _saved_theme) as it was; the labels keep saying so.
        if manager.needs_restart(choice):
            self._refresh_appearance_labels()
            if not saved:
                QMessageBox.warning(
                    self,
                    "Appearance",
                    "The theme could not be saved to the machine configuration file, so it cannot change at the next start.",
                )
                return
            widgets.offer_restart(self, "The theme has been saved.", self.restart_application)
            return
        # Re-picking the active theme: only the saved choice changes (it cancels a pending switch).
        self._refresh_appearance_labels()
        if not saved:
            QMessageBox.warning(
                self,
                "Appearance",
                "The theme could not be saved to the machine configuration file. "
                f"The next start will use {self._saved_theme.capitalize()}.",
            )

    def openPreferences(self):
        if CACHED_CONFIG_FILE_PATH and os.path.exists(CACHED_CONFIG_FILE_PATH):
            config = ConfigParser()
            config.read(CACHED_CONFIG_FILE_PATH)
            dialog = widgets.PreferencesDialog(
                config,
                CACHED_CONFIG_FILE_PATH,
                parent=self,
                on_restart=self.restart_application,
                stage=self.stage,
            )
            self._widefield_limit_applied = control._def.WIDEFIELD_MAX_INTENSITY_PERCENT
            dialog.signal_config_changed.connect(self._reapply_widefield_limit)
            dialog.signal_config_changed.connect(self._update_ram_monitor_visibility)
            dialog.signal_config_changed.connect(
                lambda: self.navigationWidget.set_click_to_move(control._def.ENABLE_CLICK_TO_MOVE)
            )
            # The ndviewer_light location preference applies live: the gallery re-resolves the launcher, and its
            # tab comes or goes with it.
            dialog.signal_config_changed.connect(self._refresh_viewers)
            # The Z-stack order dropdown preference applies live: the tabs re-read the flag.
            for tab in (self.wellplateMultiPointWidget, self.flexibleMultiPointWidget, self.templateMultiPointWidget):
                if tab is not None:
                    dialog.signal_config_changed.connect(tab.update_z_order_dropdown_visibility)
            dialog.exec_()
        else:
            self.log.warning("No configuration file found")

    def _reapply_widefield_limit(self) -> None:
        """A changed widefield laser limit applies to the live channel at once; an acquisition takes it at its next channel
        switch."""
        limit = control._def.WIDEFIELD_MAX_INTENSITY_PERCENT
        if not ENABLE_SPINNING_DISK_CONFOCAL or limit == self._widefield_limit_applied:
            return
        self._widefield_limit_applied = limit
        config = self.liveControlWidget.currentConfiguration
        if config is not None and not self.multipointController.acquisition_in_progress():
            self.liveControlWidget.select_new_microscope_mode_by_name(config.name)

    def _setup_slack_notifier(self):
        """Initialize the Slack notifier and wire up connections."""
        # Create the slack notifier
        self.slackNotifier = SlackNotifier()

        # Set slack notifier on multipoint controller
        if self.multipointController is not None:
            self.multipointController.set_slack_notifier(self.slackNotifier)
            # Connect Slack notification signals to handlers (runs on main thread for proper ordering)
            self.multipointController.signal_slack_timepoint.connect(self._handle_slack_timepoint_notification)
            self.multipointController.signal_slack_acq_finished.connect(self._handle_slack_acquisition_finished)

        self.log.info("Slack notifier initialized")

    def _handle_slack_timepoint_notification(self, stats: TimepointStats):
        """Handle Slack timepoint notification on the main Qt thread.

        Captures screenshot from mosaic widget (if available) and sends notification.
        """
        try:
            # Capture screenshot from mosaic widget (must be done on main Qt thread)
            mosaic_image = None
            if self.unifiedMosaicWidget is not None:
                mosaic_image = self.unifiedMosaicWidget.get_screenshot()

            # Send notification with screenshot
            if self.slackNotifier is not None:
                self.slackNotifier.notify_timepoint_complete(stats, mosaic_image)
        except Exception as e:
            self.log.warning(f"Failed to send Slack timepoint notification: {e}")

    def _handle_slack_acquisition_finished(self, stats: AcquisitionStats):
        """Handle Slack acquisition finished notification on the main Qt thread."""
        try:
            if self.slackNotifier is not None:
                self.slackNotifier.notify_acquisition_finished(stats)
        except Exception as e:
            self.log.warning(f"Failed to send Slack acquisition finished notification: {e}")

    def _setup_fluidics_widgets(self):
        from control.core.acquisition_settings import export_acquisition_settings
        from control.widgets_fluidics import wire_fluidics
        from control.widgets_fluidics.display_tab import FluidicsDisplayTab
        from control.widgets_fluidics.protocol_widget import FluidicsProtocolWidget
        from control.widgets_fluidics.qt_imaging_port import QtImagingPort

        self.qtImagingPort = QtImagingPort(self.multipointController, self.scanCoordinates, self.microscope)

        def current_imaging_source():
            problem = self.wellplateMultiPointWidget.configure_controller_from_ui()
            if problem:
                return problem, {}, {}
            settings, coordinates = export_acquisition_settings(
                self.multipointController, self.scanCoordinates, self.objectiveStore, self.camera
            )
            return None, settings, coordinates

        def fluidics_busy_check():
            if self.multipointController.acquisition_in_progress():
                return "an acquisition is already in progress"
            if self.workflowRunner is not None and self.workflowRunner.is_running():
                return "a workflow is running"
            if self.fluidicsDisplayTab is not None and self.fluidicsDisplayTab.quick_op_active():
                return "a manual fluidics operation is running"
            return None

        self.fluidicsDisplayTab = FluidicsDisplayTab(self.fluidics, current_source=current_imaging_source)
        if isinstance(self.imageDisplayTabs, QTabWidget):  # absent in live-only mode
            self.imageDisplayTabs.addTab(self.fluidicsDisplayTab, self.FLUIDICS_TAB_NAME)
        self.fluidicsProtocolWidget = FluidicsProtocolWidget(
            self.fluidics,
            self.fluidicsDisplayTab.protocol_tab,
            imaging_port=self.qtImagingPort,
            busy_check=fluidics_busy_check,
        )
        # Acquisition history: a protocol run is one Gallery entry, its imaging rounds nested under it.
        self.fluidicsProtocolWidget.signal_run_started.connect(self._on_protocol_run_started)
        self.fluidicsProtocolWidget.signal_run_finished.connect(self.historyRecorder.protocol_finished)
        wire_fluidics(self.fluidicsDisplayTab, self.fluidicsProtocolWidget)

    def _confirm_end_fluidics_run(self, action: str) -> bool:
        """True when no fluidics run is active, or the user confirmed; the run is ended
        only after that consent (ending it is irreversible)."""
        widget = self.fluidicsProtocolWidget
        if widget is None or not widget.is_run_active():
            return True
        reply = QMessageBox.question(
            self,
            "Fluidics protocol running",
            f"A fluidics protocol run is in progress. End it and {action}?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply == QMessageBox.No:
            return False
        if not widget.end_run_for_exit(15):
            # Tearing hardware out from under a still-unwinding run is worse than staying open:
            # an abort on real hardware can legitimately take longer than the wait.
            QMessageBox.warning(
                self,
                "Fluidics protocol still ending",
                f"The protocol run did not end within 15 s; not {action}ing yet — try again in a moment.",
            )
            return False
        return True

    def _set_fluidics_protocol_active(self, active: bool):
        self._fluidics_protocol_active = active
        if self.fluidicsDisplayTab is not None:
            self.fluidicsDisplayTab.set_run_active(active)
            if active and isinstance(self.imageDisplayTabs, QTabWidget):
                self.imageDisplayTabs.setCurrentWidget(self.fluidicsDisplayTab)

    def _handle_fluidics_notification(self, text: str):
        try:
            if self.slackNotifier is not None:
                self.slackNotifier.send_message(text)  # no-op unless notifications are enabled
        except Exception as e:
            self.log.warning(f"Failed to send the fluidics Slack notification: {e}")

    def openSlackSettings(self):
        """Open the Slack notifications settings dialog."""
        if self.slackSettingsDialog is None:
            self.slackSettingsDialog = SlackSettingsDialog(
                slack_notifier=self.slackNotifier,
                parent=self,
            )
        self.slackSettingsDialog.show()
        self.slackSettingsDialog.raise_()
        self.slackSettingsDialog.activateWindow()

    def openWorkflowRunner(self):
        """Open the Workflow Runner dialog."""
        from control.widgets_workflow import WorkflowRunnerDialog
        from control.workflow_runner import WorkflowRunner

        if self.workflowRunnerDialog is None:
            self.workflowRunnerDialog = WorkflowRunnerDialog(parent=self)
            self.workflowRunnerDialog.signal_run_workflow.connect(self._start_workflow)
            self.workflowRunnerDialog.signal_pause_workflow.connect(self._pause_workflow)
            self.workflowRunnerDialog.signal_resume_workflow.connect(self._resume_workflow)
            self.workflowRunnerDialog.signal_stop_workflow.connect(self._stop_workflow)

        self.workflowRunnerDialog.show()
        self.workflowRunnerDialog.raise_()
        self.workflowRunnerDialog.activateWindow()

    def resetObjectiveTurret(self):
        """Clear faults, re-enable the motor, re-home, and rotate back to the current objective."""
        if self.objective_changer is None:
            return
        if self.microscope.stage_homing_in_progress:
            # The reset retracts and restores Z and turns the turret: not while a home sweeps the stage.
            self.log.info("Reset Objective Turret refused: the stage is homing")
            QMessageBox.information(
                self, "Stage Homing", "The stage is homing. Reset the objective turret once it has finished."
            )
            return
        self.log.info("Resetting objective turret")
        try:
            current = self.objectiveStore.current_objective or None
            if hasattr(self.objective_changer, "reset"):
                # Turret: clear, enable, re-home with Z retracted (so the position tracker matches the
                # physical slot without short-circuiting the rotate), rotate back, and restore Z only
                # then - under the selected objective, not at the sensor reference. One Z round trip.
                self.objective_changer.reset(current)
            else:
                self.objective_changer.clear_alarm()
                self.objective_changer.enable()
                self.objective_changer.home()
                if current:
                    self.objective_changer.move_to_objective(current)
        except Exception as exc:
            self.log.exception("Reset of objective turret failed")
            QMessageBox.warning(
                self,
                "Reset Objective Turret",
                f"Failed to reset objective turret:\n{exc}",
            )

    def _get_actual_acquisition_path(self) -> str:
        """Get the actual acquisition path (base_path + experiment_ID with timestamp)."""
        if hasattr(self, "multipointController") and self.multipointController:
            base = self.multipointController.base_path
            exp_id = self.multipointController.experiment_ID
            if base and exp_id:
                return os.path.join(base, exp_id)
        return None

    def _start_workflow(self, workflow):
        """Start executing a workflow."""
        from control.workflow_runner import WorkflowRunner

        # Validate: if any acquisition has config_path, current widget must support YAML loading
        has_config_path = any(seq.is_acquisition() and seq.config_path for seq in workflow.get_included_sequences())
        if has_config_path:
            widget = self.recordTabWidget.currentWidget()
            if not hasattr(widget, "_load_acquisition_yaml"):
                from qtpy.QtWidgets import QMessageBox

                QMessageBox.warning(
                    self,
                    "Incompatible Tab",
                    f"This workflow has acquisition sequences with config files, but the current "
                    f"tab ({type(widget).__name__}) does not support loading YAML settings.\n\n"
                    f"Either:\n"
                    f"• Switch to Wellplate or Flexible Multipoint tab, or\n"
                    f"• Edit the acquisition sequences to remove config file paths",
                )
                return

        # Create runner if needed
        if self.workflowRunner is None:
            self.workflowRunner = WorkflowRunner(self)
            self.workflowRunner.signal_workflow_started.connect(self._on_workflow_started)
            self.workflowRunner.signal_workflow_finished.connect(self._on_workflow_finished)
            self.workflowRunner.signal_workflow_paused.connect(self._on_workflow_paused)
            self.workflowRunner.signal_workflow_resumed.connect(self._on_workflow_resumed)
            self.workflowRunner.signal_sequence_started.connect(self._on_sequence_started)
            self.workflowRunner.signal_sequence_finished.connect(self._on_sequence_finished)
            self.workflowRunner.signal_request_acquisition.connect(self._run_acquisition_for_workflow)
            self.workflowRunner.signal_error.connect(self._on_workflow_error)
            self.workflowRunner.signal_script_output.connect(self._on_script_output)
            # Connect acquisition finished signal (permanent connection)
            self.multipointController.acquisition_finished.connect(self.workflowRunner.on_acquisition_finished)

        self.workflowRunner.set_workflow(workflow)
        self.workflowRunner.set_acquisition_path_getter(self._get_actual_acquisition_path)

        # Enable running state immediately (before thread starts)
        # This ensures Pause/Stop buttons are enabled right away
        self._set_workflow_controls_enabled(False)
        if self.workflowRunnerDialog:
            self.workflowRunnerDialog.set_running_state(True)

        self.workflowRunner.start()

    def _on_workflow_started(self):
        """Called when workflow thread starts (from background thread signal)."""
        self.log.info("Workflow started signal received")

    def _on_workflow_finished(self, success: bool):
        """Re-enable main window controls when workflow finishes."""
        self.log.info(f"Workflow finished, success={success}")
        self._set_workflow_controls_enabled(True)
        if self.workflowRunnerDialog:
            self.workflowRunnerDialog.on_workflow_finished(success)

    def _on_sequence_started(self, index: int, name: str):
        """Handle sequence start."""
        self.log.info(f"Sequence started: {name} (index {index})")
        if self.workflowRunnerDialog:
            self.workflowRunnerDialog.on_sequence_started(index, name)

    def _on_sequence_finished(self, index: int, name: str, success: bool):
        """Handle sequence completion."""
        self.log.info(f"Sequence finished: {name}, success={success}")

        # Disable acquisition widget after acquisition completes (if workflow still running)
        if not (self.workflowRunner and self.workflowRunner.is_running()):
            return
        workflow = self.workflowRunner._workflow
        if not workflow or index >= len(workflow.sequences):
            return
        if workflow.sequences[index].is_acquisition():
            widget = self.recordTabWidget.currentWidget()
            if widget:
                widget.setEnabled(False)

    def _on_workflow_error(self, error_msg: str):
        """Handle workflow error."""
        self.log.error(f"Workflow error: {error_msg}")
        if self.workflowRunnerDialog:
            self.workflowRunnerDialog.on_error(error_msg)

    def _on_script_output(self, line: str):
        """Handle script output."""
        if self.workflowRunnerDialog:
            self.workflowRunnerDialog.on_script_output(line)

    def _on_workflow_paused(self):
        """Handle workflow paused."""
        self.log.info("Workflow paused - enabling GUI controls")
        self._set_workflow_controls_enabled(True)  # Re-enable GUI while paused
        if self.workflowRunnerDialog:
            self.workflowRunnerDialog.on_workflow_paused()

    def _on_workflow_resumed(self):
        """Handle workflow resumed."""
        self.log.info("Workflow resumed - disabling GUI controls")
        self._set_workflow_controls_enabled(False)  # Disable GUI when resumed
        if self.workflowRunnerDialog:
            self.workflowRunnerDialog.on_workflow_resumed()

    def _pause_workflow(self):
        """Pause the workflow after current sequence."""
        if self.workflowRunner:
            self.workflowRunner.request_pause()

    def _resume_workflow(self):
        """Resume the paused workflow."""
        if self.workflowRunner:
            self.workflowRunner.request_resume()

    def _stop_workflow(self):
        """Stop the workflow after current sequence."""
        if self.workflowRunner:
            self.workflowRunner.request_stop()

    # Controls that can move the stage, run autofocus or start an acquisition.
    _OBJECTIVE_SWAP_BLOCKED_WIDGETS = (
        "navigationWidget",
        "stageUtils",
        "zLiftWidget",
        "zLiftLoadingButton",
        "autofocusWidget",
        "piezoWidget",
        "laserAutofocusControlWidget",
        "laserAutofocusSettingWidget",
        "focusMapWidget",
        "wellSelectionWidget",
        "recordTabWidget",
    )

    def _on_objective_swap_active(self, active: bool):
        """Block every other stage / focus / acquisition control for the whole manual objective swap.

        The swap retracts Z and releases the V-308 servo from background threads, so anything else
        driving the stage meanwhile would interleave with it or fail with the servo off. Each widget
        gets back the enabled state it had when the swap began.
        """
        self._objective_swap_active = active
        if active:
            self._objective_swap_saved_enabled = self._disable_widgets_saving_state(
                self._OBJECTIVE_SWAP_BLOCKED_WIDGETS
            )
        else:
            self._restore_widgets_state(self._objective_swap_saved_enabled)
            self._objective_swap_saved_enabled = {}

    def _disable_widgets_saving_state(self, names) -> dict:
        """Disable each named widget this window has; returns {name: was enabled} for _restore_widgets_state."""
        saved = {}
        for name in names:
            widget = getattr(self, name, None)
            if widget is not None:
                saved[name] = widget.isEnabled()
                widget.setEnabled(False)
        return saved

    def _restore_widgets_state(self, saved: dict) -> None:
        for name, was_enabled in saved.items():
            widget = getattr(self, name, None)
            if widget is not None:
                widget.setEnabled(was_enabled)

    # Controls that move the stage or focus, disabled at the loading position on a Z lift system. Not the Z Lift
    # window or the loading buttons: they hold the toggle back to scanning, and the lift's own moves are refused by
    # its LiftMotionGuard.
    _LOADING_POSITION_BLOCKED_WIDGETS = (
        "navigationWidget",
        "stageUtils",
        "liveControlWidget",  # live stays off at the loading position (StageUtils.keep_live_off_at_loading)
        "objectivesWidget",
        "autofocusWidget",
        "piezoWidget",
        "laserAutofocusControlWidget",
        "laserAutofocusSettingWidget",
        "focusMapWidget",
        "wellSelectionWidget",
        "recordTabWidget",
    )

    def _enter_restored_loading_position(self):
        """Squid was closed at the loading position: start in that state (StageUtils, the lift guard, the loading
        buttons and every lock follow its signal), with the Z and lift height to return to as they were."""
        squid.stage.utils.restore_loading_state(self.stage, self._restored_loading_state or {})
        self.stageUtils.enter_restored_loading_position()

    def _connect_loading_position_lock(self):
        """Z lift system: nothing moves from the moment the loading toggle starts (the move to the loading position,
        the stay there while a sample is loaded, and the move back) until the stage is back at the scanning
        position. A failed move either way still ends "at the loading position", so it stays locked."""
        self.stageUtils.signal_threaded_stage_move_started.connect(self._lock_stage_at_loading_position)
        self.stageUtils.signal_loading_position_reached.connect(self._lock_stage_at_loading_position)
        self.stageUtils.signal_scanning_position_reached.connect(self._unlock_stage_after_loading_position)

    def _lock_stage_at_loading_position(self):
        """Moving to, at, or moving back from the loading position nothing else may move: every stage / focus /
        live / acquisition control is disabled until the stage is back at the scanning position, each getting back
        the enabled state it had. Click-to-move, Z scroll and map moves are refused through
        _stage_moves_blocked_by_objective_swap."""
        if self._loading_position_locked:
            return
        self._loading_position_locked = True
        self.log.info("Loading position: stage, focus, live and lift controls are locked until scanning position")
        self._loading_position_saved_enabled = self._disable_widgets_saving_state(
            self._LOADING_POSITION_BLOCKED_WIDGETS
        )
        self._set_control_panel_lock(True)

    def _unlock_stage_after_loading_position(self):
        if not self._loading_position_locked:
            return
        self._loading_position_locked = False
        if not self._stage_homing_locked:
            self._set_control_panel_lock(False)
        self._restore_widgets_state(self._loading_position_saved_enabled)
        self._loading_position_saved_enabled = {}

    # The homing lock: the loading-position set, plus the Z lift tab, the loading toggle (a home lowers the lift
    # and sweeps XY; neither may move under it) and the turret reset (it retracts and restores Z).
    _STAGE_HOMING_BLOCKED_WIDGETS = _LOADING_POSITION_BLOCKED_WIDGETS + (
        "zLiftWidget",
        "zLiftLoadingButton",
        "resetObjectiveTurretAction",
    )

    def _relay_stage_homing_changed(self, active: bool) -> None:
        """Microscope homing listener, called from whichever thread takes or releases the claim. On the GUI thread
        the lock changes at once; from another thread (a TCP home, a release once the stage stopped) that thread
        waits until the GUI thread has changed it. So the controls and the control panel lock command are in place
        before that thread sends any homing command, and the changes apply in the order the Microscope made them."""
        if QThread.currentThread() == self.thread():
            self._on_stage_homing_changed(active)
        else:
            QMetaObject.invokeMethod(self, "_on_stage_homing_changed", Qt.BlockingQueuedConnection, Q_ARG(bool, active))

    @Slot(bool)
    def _on_stage_homing_changed(self, active: bool) -> None:
        """The homing lock follows the claim, whatever took it (Home stage, Home X/Y, TCP home): every stage, focus,
        live and acquisition control is disabled and the control panel locked from the claim to its release, each
        control getting back the state it had. Acts on the event itself: while the release's False is delivered the
        claim is still held, so stage_homing_in_progress is still True."""
        try:  # called through BlockingQueuedConnection too, where Qt would swallow an exception
            if active == self._stage_homing_locked:
                return
            self._stage_homing_locked = active
            if active:
                self.log.info("Stage homing: stage, focus, live and acquisition controls are locked until it stops")
                self._stage_homing_saved_enabled = self._disable_widgets_saving_state(
                    self._STAGE_HOMING_BLOCKED_WIDGETS
                )
                self._set_control_panel_lock(True)
            else:
                if not self._loading_position_locked:
                    self._set_control_panel_lock(False)
                self._restore_widgets_state(self._stage_homing_saved_enabled)
                self._stage_homing_saved_enabled = {}
                self.log.info("Stage homing ended: controls unlocked")
        except Exception:
            self.log.exception(f"Could not {'lock' if active else 'unlock'} the controls for stage homing")

    def _stage_homing_blocker(self) -> Optional[str]:
        """Why the stage must not home now, or None. The Microscope's homing blocker (set_stage_homing_blocker):
        every homing claim - Home stage, Home X/Y, a TCP home, a script - is refused while it gives a reason, so the
        homing lock never starts inside another lock. A claim already held is refused by the claim itself.

        Runs on whichever thread claims (the server's for a TCP home): plain reads of flags only, no widget access."""
        if self.multipointController.acquisition_in_progress():
            return "an acquisition is running"
        if self._objective_swap_active:
            return "an objective change is in progress"
        if self._loading_position_locked:
            return "the stage is at (or moving to or from) the loading position"
        if self.autofocusController.autofocus_in_progress:
            return "autofocus is running"
        if self.zLiftWidget is not None and self.zLiftWidget.motion_guard.busy:
            return "the Z lift is moving (a lift move, the loading toggle or an objective change)"
        # Not stage.get_state().busy: that is the host's flag, set by every command (live's included). A move still
        # under way is refused by _claim_stage_for_homing, on the controller's own report.
        return None

    def _claim_stage_for_homing(self, operation: str) -> "control.microscope.StageHomingClaim":
        """Take the homing claim for a home started here (Home stage, Home X/Y): live paused, other motion refused,
        the controls locked. Then wait up to HOMING_START_SETTLE_S for fresh controller evidence that the stage
        stopped (AbstractStage.reports_stopped). Raises StageHomingRefused if the homing blocker gives a reason, if
        the stage is homing already, or if it is still moving: that claim is then released once the stage stops, and
        live resumes."""
        try:
            claim = self.microscope.claim_stage_homing(operation)
        except StageHomingInProgressError:
            raise StageHomingRefused(operation, "the stage is homing") from None
        deadline = time.monotonic() + HOMING_START_SETTLE_S
        while not self.stage.reports_stopped():
            if time.monotonic() >= deadline:
                self.log.info(f"{operation} refused: the controller still reports the stage moving")
                refusal = "the stage is still moving"
                claim.release_when_stopped(refusal=refusal)
                raise StageHomingRefused(operation, refusal)
            time.sleep(HOMING_START_POLL_S)
        return claim

    def _on_home_stage_requested(self):
        """Home stage (Stage Utils): the startup homing sequence, finishing at the end-of-homing safe position, run
        in a worker thread. Refused while anything else drives the stage; confirmed first; the homing claim (live
        paused, motion refused, the controls locked) is taken here, once the stage reports it stopped and before the
        worker starts, and released by Microscope.home_stage once the stage reports it stopped again."""
        if self._home_stage_refused():
            return
        if control._def.IS_PIEZO_ONLY:
            objective_lowered = widgets.confirm_nosepiece_lowered(self, decline_text="Cancel")
            confirmed = objective_lowered
        else:
            objective_lowered = False
            confirmed = self._confirm_home_stage()
        if not confirmed:
            return
        try:
            # The claim asks the blocker again: something may have started while the confirmation was open.
            claim = self._claim_stage_for_homing("Home stage")
        except StageHomingRefused as e:
            self._refuse_home_stage(e.reason)
            return
        try:
            control.utils.threaded_operation_helper(
                self.microscope.home_stage,
                lambda ok, err: self.signal_home_stage_finished.emit(ok, err or ""),
                objective_lowered=objective_lowered,
                claim=claim,
            )
        except Exception:
            claim.release_when_stopped()  # the worker never got it: nothing moved
            raise

    def _home_stage_refused(self) -> bool:
        reason = self._stage_homing_blocker()
        if reason:
            self._refuse_home_stage(reason)
        return bool(reason)

    def _refuse_home_stage(self, reason: str):
        QMessageBox.information(self, "Home Stage", f"Homing refused: {reason}.")

    def _confirm_home_stage(self) -> bool:
        """What will move, and that the stage will not come back. Enter is Cancel."""
        msg = QMessageBox(self)
        msg.setIcon(QMessageBox.Question)
        msg.setWindowTitle("Home Stage")
        msg.setText(home_stage_confirmation_text(has_z_lift=self.microscope.z_lift is not None))
        msg.setStandardButtons(QMessageBox.Ok | QMessageBox.Cancel)
        msg.setDefaultButton(QMessageBox.Cancel)
        return msg.exec_() == QMessageBox.Ok

    def _on_home_stage_finished(self, ok: bool, error: str):
        """Home stage's result. The controls and live come back with the claim's release, not here."""
        if ok:
            self.statusBar().showMessage("Stage homed", 10000)
        else:
            widgets.show_homing_failure(
                self, "Home Stage", error, still_homing=self.microscope.stage_homing_in_progress
            )

    def _restore_cached_z(self, cached_pos: Optional[squid.abc.Pos]) -> None:
        """Startup's Z restore, once the stage is homed (HOMED) or still homed (ALREADY_HOMED), when Z is referenced:
        the cached Z, not below Z_HOME_SAFETY_POINT for a stepper Z (a V-308 takes it as is), or the safety position
        with nothing cached; then the multipoint widgets take the new Z."""
        if not squid.stage.utils.z_is_referenced():
            return
        if not cached_pos:
            self.log.info("No cached position.  Moving Z axis to safety position")
            squid.stage.utils.move_z_axis_to_safety_position(self.stage)
        elif USE_PI_FOCUS_STAGE:
            # V-308: no Z_HOME_SAFETY_POINT floor; restore the cached absolute Z directly.
            # The PI driver clamps every move to the configured Z limits, so a stale
            # cached Z cannot command an out-of-range move.
            self.stage.move_z_to(cached_pos.z_mm)
        else:
            safety_z_mm = int(Z_HOME_SAFETY_POINT) / 1000.0
            if cached_pos.z_mm < safety_z_mm:
                self.log.info("Cache z position is smaller than Z_HOME_SAFETY_POINT, move to Z_HOME_SAFETY_POINT")
            self.stage.move_z_to(max(cached_pos.z_mm, safety_z_mm))
        self._init_multipoint_z()

    def _init_multipoint_z(self) -> None:
        """The Wellplate tab takes the stage's current Z as its Z range (startup, once Z is where it stays)."""
        if ENABLE_WELLPLATE_MULTIPOINT:
            self.wellplateMultiPointWidget.init_z()

    def _connect_stage_homing(self):
        """Home stage, Home X/Y, the homing lock, and the one exclusion every homing claim goes through."""
        self.microscope.set_stage_homing_blocker(self._stage_homing_blocker)
        self.microscope.add_stage_homing_listener(self._relay_stage_homing_changed)
        self.stageUtils.set_homing_hooks(self._stage_homing_blocker, self._claim_stage_for_homing)
        self.stageUtils.signal_home_stage_requested.connect(self._on_home_stage_requested)
        self.signal_home_stage_finished.connect(self._on_home_stage_finished)

    def _claim_lift_for_acquisition(self):
        """MultiPointController.start_blocker on a Z lift system: hold the lift for the acquisition, or say why not."""
        guard = self.zLiftWidget.motion_guard
        if guard.at_loading_position:
            return "the stage is at the loading position (move it to the scanning position first)"
        if not guard.claim():
            return "the Z lift is moving (a lift move, the loading toggle or an objective change)"
        self._acquisition_holds_lift = True
        return None

    def _acquisition_start_blocker(self) -> Optional[str]:
        """MultiPointController.start_blocker: no acquisition while the stage homes; on a Z lift system the
        acquisition also holds the lift."""
        if self.microscope.stage_homing_in_progress:
            return "the stage is homing"
        if self.zLiftWidget is not None:
            return self._claim_lift_for_acquisition()
        return None

    def _release_lift_after_acquisition(self):
        if self._acquisition_holds_lift:
            self._acquisition_holds_lift = False
            self.zLiftWidget.motion_guard.release()

    def _set_control_panel_lock(self, locked: bool):
        """The control panel's joystick and wheel are driven by the controller firmware on its own: lock them too
        (firmware >= 1.8; older firmware cannot, which is logged once per session: every home locks the panel)."""
        mcu = self.microcontroller
        if mcu is None:
            return
        if not mcu.supports_panel_lock():
            if locked and not self._panel_lock_unsupported_logged:
                self._panel_lock_unsupported_logged = True
                self.log.warning("This controller firmware cannot lock the control panel: its joystick still moves XY")
            return
        try:
            mcu.set_panel_lock(locked)
        except Exception:
            self.log.exception("Could not change the control panel lock")

    def _stage_moves_blocked_by_objective_swap(self, what: str) -> bool:
        """True (and logged) while an objective swap runs, on a Z lift system at the loading position, or while the
        stage is homing."""
        homing = self.microscope.stage_homing_in_progress
        if self._objective_swap_active:
            self.log.info(f"{what} ignored: an objective change is in progress")
        elif self._loading_position_locked:
            self.log.info(f"{what} ignored: the stage is at (or moving to or from) the loading position")
        elif homing:
            self.log.info(f"{what} ignored: the stage is homing")
        return self._objective_swap_active or self._loading_position_locked or homing

    def _set_workflow_controls_enabled(self, enabled: bool):
        """Enable/disable main window controls during workflow.

        Note: imageDisplayWindow stays enabled for live updates during acquisition.
        """
        # Disable control widgets
        widget_names = ["navigationWidget", "liveControlWidget", "autofocusWidget", "objectivesWidget"]
        for name in widget_names:
            widget = getattr(self, name, None)
            if widget:
                widget.setEnabled(enabled)

        # Disable tab switching and current tab content
        record_tab = getattr(self, "recordTabWidget", None)
        if record_tab:
            record_tab.tabBar().setEnabled(enabled)
            current_widget = record_tab.currentWidget()
            if current_widget:
                current_widget.setEnabled(enabled)

    def _fail_workflow_acquisition(self, error_msg: str):
        """Fail the current workflow acquisition step with an error."""
        self.log.error(error_msg)
        if self.workflowRunner:
            self.workflowRunner.signal_error.emit(error_msg)
            self.workflowRunner.on_acquisition_finished()

    def _run_acquisition_for_workflow(self, config_path: str = ""):
        """Called by workflow runner to start acquisition.

        Args:
            config_path: Optional path to acquisition.yaml file. If provided,
                        settings are loaded from the file before starting acquisition.
        """
        self.log.info(f"Workflow requesting acquisition start (config_path={config_path or 'None'})")
        widget = self.recordTabWidget.currentWidget()

        # Check if current tab supports acquisition
        has_acquisition = hasattr(widget, "btn_startAcquisition") and hasattr(widget, "toggle_acquisition")
        if not has_acquisition:
            self._handle_acquisition_tab_error()
            return

        # Load settings from YAML if provided
        if config_path:
            if not hasattr(widget, "_load_acquisition_yaml"):
                self._fail_workflow_acquisition(
                    f"Widget {type(widget).__name__} does not support loading YAML settings."
                )
                return
            try:
                self.log.info(f"Loading acquisition settings from: {config_path}")
                if not widget._load_acquisition_yaml(config_path):
                    self._fail_workflow_acquisition(f"Failed to load settings from '{config_path}'")
                    return
            except Exception as e:
                self._fail_workflow_acquisition(f"Error loading '{config_path}': {e}")
                return

        # Re-enable widget and start acquisition
        widget.setEnabled(True)
        if not widget.btn_startAcquisition.isChecked():
            widget.btn_startAcquisition.setChecked(True)
            widget.toggle_acquisition(True, ask_about_restart=False)

    def _handle_acquisition_tab_error(self):
        """Handle error when current tab does not support acquisition."""
        error_msg = "Current tab does not support acquisition - switch to a multipoint tab"
        self.log.error(error_msg)
        if self.workflowRunner:
            self.workflowRunner.signal_error.emit(error_msg)
            self.workflowRunner.on_acquisition_finished()

    def openChannelConfigurationEditor(self):
        """Open the illumination channel configurator dialog"""
        dialog = widgets.IlluminationChannelConfiguratorDialog(
            self.microscope.config_repo, self, engine_drive=self.microscope.illumination_controller.engine_drive
        )
        dialog.signal_channels_updated.connect(self._refresh_channel_lists)
        dialog.exec_()

    def openAcquisitionChannelConfigEditor(self):
        """Open the acquisition channel configurator dialog for editing user profiles."""
        dialog = widgets.AcquisitionChannelConfiguratorDialog(self.microscope.config_repo, self)
        dialog.signal_channels_updated.connect(self._refresh_channel_lists)
        dialog.exec_()

    def openAdvancedChannelMapping(self):
        """Open the advanced channel hardware mapping dialog"""
        dialog = widgets.ControllerPortMappingDialog(self.microscope.config_repo, self)
        dialog.signal_mappings_updated.connect(self._refresh_channel_lists)
        dialog.exec_()

    def openFilterWheelTuning(self):
        """Open Utils > Filter Wheel Tuning...: Verify / Tune the Squid filter wheel on this instrument.

        The dialog runs on the microscope's existing controller and wheel (nothing is reset), refuses to start while
        the instrument is busy, and puts the wheel back - re-configured, homed and on the slot the user was on -
        however the run ends. See control/widgets_filter_wheel_tuning.py.
        """
        from control.widgets_filter_wheel_tuning import FilterWheelTuningDialog

        def busy_reason():
            if self.liveController is not None and self.liveController.is_live:
                return "Live view is running. Stop it before tuning: the wheel moves continuously for minutes."
            if self.multipointController is not None and self.multipointController.acquisition_in_progress():
                return "An acquisition is running. Tuning moves the filter wheel through hundreds of slot changes."
            return None

        dialog = FilterWheelTuningDialog(
            self.microcontroller,
            self.emission_filter_wheel,
            busy_reason=busy_reason,
            parent=self,
        )
        dialog.exec_()

    def openIntensityCalibration(self):
        """Open Utils > Illumination Power Calibration...: measure DAC-driven illumination channels or laser engine v2
        lines with a power meter and make their intensity linear in power. See control/widgets_intensity_calibration.py.
        """
        from control.lighting import IntensityControlMode, LightSourceType
        from control.widgets_intensity_calibration import IntensityCalibrationDialog
        from squid.intensity_calibration_run import CalibrationSession, measured_in_label

        def busy_reason():
            if self.liveController is not None and self.liveController.is_live:
                return "Live view is running. Stop it first: the calibration drives the light itself."
            if self.liveController_focus_camera is not None and self.liveController_focus_camera.is_live:
                return "The laser autofocus camera is live. Stop it first: it triggers through the same controller."
            if self.multipointController is not None and self.multipointController.acquisition_in_progress():
                return "An acquisition is running."
            return None

        def restore_live_channel():
            # A run or the test beam leaves the controller on its last port at DAC 0; live start and snap only turn
            # the light on. Re-send the live channel (through the new calibration, if one was saved).
            if self.liveController.currentConfiguration is not None and self.liveController.control_illumination:
                self.liveController.update_illumination()

        illumination = self.microscope.illumination_controller
        engine = None
        if illumination.light_source_type == LightSourceType.CephlaLaserEngineV2:
            from control.laser_engine_v2_calibration import EngineCalibration

            engine = EngineCalibration(illumination)
        session = CalibrationSession(
            self.microcontroller,
            self.microscope.config_repo,
            dac_driven=illumination.light_source_type is None
            and illumination.intensity_control_mode == IntensityControlMode.SquidControllerDAC,
            engine=engine,
        )
        measured_in = measured_in_label(
            self.microscope.config_repo.has_confocal(), self.liveController.is_confocal_mode()
        )
        dialog = IntensityCalibrationDialog(
            session, measured_in, busy_reason=busy_reason, restore_illumination=restore_live_channel, parent=self
        )
        dialog.exec_()
        if self.liveController.currentConfiguration is not None:
            # suffix, tooltip and cap of the live intensity control follow a saved calibration
            self.liveControlWidget.update_ui_for_mode(self.liveController.currentConfiguration)

    def openFilterWheelConfigEditor(self):
        """Open the filter wheel configuration dialog"""
        dialog = widgets.FilterWheelConfiguratorDialog(self.microscope.config_repo, self)
        dialog.signal_config_updated.connect(self._refresh_channel_lists)
        dialog.exec_()

    def openObjectivesEditor(self):
        """Open the Objectives editor (Settings > Advanced > Objectives...)."""
        from control.widgets_objectives import ObjectivesEditorDialog

        dialog = ObjectivesEditorDialog.for_current_machine(
            self.microscope.config_repo, on_restart=self.restart_application, parent=self
        )
        dialog.exec_()

    def _refresh_channel_lists(self):
        """Refresh channel lists in all widgets after channel configuration changes"""
        if self.liveControlWidget:
            self.liveControlWidget.refresh_mode_list()
        if self.flexibleMultiPointWidget:
            self.flexibleMultiPointWidget.refresh_channel_list()
        if self.wellplateMultiPointWidget:
            self.wellplateMultiPointWidget.refresh_channel_list()

    def onTabChanged(self, index):
        if self.fluidicsProtocolWidget is not None and index == self.recordTabWidget.indexOf(
            self.fluidicsProtocolWidget
        ):
            return  # switching to the protocol tab must not clear captured scan regions
        is_flexible_acquisition = (
            (index == self.recordTabWidget.indexOf(self.flexibleMultiPointWidget))
            if ENABLE_FLEXIBLE_MULTIPOINT
            else False
        )
        is_wellplate_acquisition = (
            (index == self.recordTabWidget.indexOf(self.wellplateMultiPointWidget))
            if ENABLE_WELLPLATE_MULTIPOINT
            else False
        )
        self.scanCoordinates.clear_regions()

        if is_wellplate_acquisition:
            if self.wellplateMultiPointWidget.combobox_xy_mode.currentText() == "Manual":
                # trigger manual shape update
                if self.wellplateMultiPointWidget.shapes_mm:
                    self.wellplateMultiPointWidget.update_manual_shape(self.wellplateMultiPointWidget.shapes_mm)
            else:
                # trigger wellplate update
                self.wellplateMultiPointWidget.update_coordinates()
        elif is_flexible_acquisition:
            # trigger flexible regions update
            self.flexibleMultiPointWidget.update_fov_positions()

        self.toggleWellSelector(is_wellplate_acquisition and self.wellSelectionWidget.format != "glass slide")

    def resizeCurrentTab(self, tabWidget):
        current_widget = tabWidget.currentWidget()
        if current_widget:
            total_height = current_widget.sizeHint().height() + tabWidget.tabBar().height()
            tabWidget.resize(tabWidget.width(), total_height)
            tabWidget.setMaximumHeight(total_height)
            tabWidget.updateGeometry()
            self.updateGeometry()

    def onDisplayTabChanged(self, index):
        current_widget = self.imageDisplayTabs.widget(index)
        if hasattr(current_widget, "viewer"):
            current_widget.activate()

        # Stop focus camera live if not on laser focus tab
        if SUPPORT_LASER_AUTOFOCUS:
            is_laser_focus_tab = self.imageDisplayTabs.tabText(index) == self.LASER_BASED_FOCUS_TAB_NAME

            if hasattr(self, "dock_wellSelection"):
                self.dock_wellSelection.setVisible(not is_laser_focus_tab)

            if not is_laser_focus_tab:
                self.laserAutofocusSettingWidget.stop_live()

        # Only show well selector in Live View tab if it was previously shown
        if self.imageDisplayTabs.tabText(index) == "Live View":
            self.toggleWellSelector(self.well_selector_visible)  # Use stored visibility state
        else:
            self.toggleWellSelector(False)

    def onWellplateChanged(self, format_):
        # TODO(imo): Not sure why glass slide is so special here?  It seems like it's just a "1 well plate".
        if format_ == "glass slide":
            self.toggleWellSelector(False)
            self.stageUtils.is_wellplate = False
        else:
            self.toggleWellSelector(True)
            self.stageUtils.is_wellplate = True

            # replace and reconnect new well selector
            if format_ == "1536 well plate":
                self.replaceWellSelectionWidget(widgets.Well1536SelectionWidget(self.wellplateFormatWidget))
                self.connectWellSelectionWidget()
            elif isinstance(self.wellSelectionWidget, widgets.Well1536SelectionWidget):
                self.replaceWellSelectionWidget(widgets.WellSelectionWidget(format_, self.wellplateFormatWidget))
                self.connectWellSelectionWidget()

        if ENABLE_FLEXIBLE_MULTIPOINT:  # clear regions
            self.flexibleMultiPointWidget.clear_only_location_list()
        if ENABLE_WELLPLATE_MULTIPOINT:  # reset regions onto new wellplate with default size/shape
            self.scanCoordinates.clear_regions()
            self.wellplateMultiPointWidget.set_default_scan_size()

    def toggle_live_scan_grid(self, on):
        # Idempotent: PyQt removes only one connection per disconnect(), so a duplicate connect
        # would leave a dangling slot that keeps the live grid chasing the stage during acquisition.
        if on == self.is_live_scan_grid_on:
            return
        if on:
            self.movement_updater.position_after_move.connect(self.wellplateMultiPointWidget.update_live_coordinates)
            self.is_live_scan_grid_on = True
        else:
            try:
                self.movement_updater.position_after_move.disconnect(
                    self.wellplateMultiPointWidget.update_live_coordinates
                )
            except TypeError:
                # Signal was not connected, ignore
                pass
            self.is_live_scan_grid_on = False

    def connectSlidePositionController(self):
        if ENABLE_FLEXIBLE_MULTIPOINT:
            self.stageUtils.signal_loading_position_reached.connect(
                self.flexibleMultiPointWidget.disable_the_start_aquisition_button
            )
        if ENABLE_WELLPLATE_MULTIPOINT:
            self.stageUtils.signal_loading_position_reached.connect(
                self.wellplateMultiPointWidget.disable_the_start_aquisition_button
            )

        if ENABLE_FLEXIBLE_MULTIPOINT:
            self.stageUtils.signal_scanning_position_reached.connect(
                self.flexibleMultiPointWidget.enable_the_start_aquisition_button
            )
        if ENABLE_WELLPLATE_MULTIPOINT:
            self.stageUtils.signal_scanning_position_reached.connect(
                self.wellplateMultiPointWidget.enable_the_start_aquisition_button
            )

        self.stageUtils.signal_scanning_position_reached.connect(self.navigationViewer.clear_slide)

        # No acquisition starts while the stage homes. Every start goes through run_acquisition, so the check covers
        # the GUI widgets, the workflow runner and the server.
        self.multipointController.start_blocker = self._acquisition_start_blocker
        if self.zLiftWidget is not None:
            # Z lift system: an acquisition holds the lift (no lift move, loading toggle or swap while it images),
            # and does not start while the lift is moving or the stage is at the loading position.
            self._acquisition_holds_lift = False
            self.multipointController.acquisition_finished.connect(self._release_lift_after_acquisition)

            # Z lift system: nothing moves from the start of the move to the loading position until the stage is
            # back at scanning; the lift itself is held by its LiftMotionGuard, these are the rest.
            self._connect_loading_position_lock()
            self.stageUtils.keep_live_off_at_loading = True
            self.stageUtils.ask_objective_return = True

    def replaceWellSelectionWidget(self, new_widget):
        self.wellSelectionWidget.setParent(None)
        self.wellSelectionWidget.deleteLater()
        self.wellSelectionWidget = new_widget
        self.scanCoordinates.add_well_selector(self.wellSelectionWidget)
        self.dock_wellSelection.addWidget(self.wellSelectionWidget)

    def connectWellSelectionWidget(self):
        self.wellSelectionWidget.signal_wellSelectedPos.connect(self.move_to_mm)
        self.wellplateFormatWidget.signalWellplateSettings.connect(self.wellSelectionWidget.onWellplateChanged)
        if ENABLE_WELLPLATE_MULTIPOINT:
            self.wellSelectionWidget.signal_wellSelected.connect(self.wellplateMultiPointWidget.update_well_coordinates)

    def toggleWellSelector(self, show, remember_state=True):
        if show and self.imageDisplayTabs.tabText(self.imageDisplayTabs.currentIndex()) == "Live View":
            self.dock_wellSelection.setVisible(True)
        else:
            self.dock_wellSelection.setVisible(False)

        # Only update visibility state if we're in Live View tab and we want to remember the state
        # remember_state is False when we're toggling the well selector for starting/stopping an acquisition
        if self.imageDisplayTabs.tabText(self.imageDisplayTabs.currentIndex()) == "Live View" and remember_state:
            self.well_selector_visible = show

        # Update button text
        if hasattr(self.imageDisplayWindow, "btn_well_selector"):
            self.imageDisplayWindow.btn_well_selector.setText("Hide Well Selector" if show else "Show Well Selector")

    def toggleAcquisitionStart(self, acquisition_started):
        self.log.debug(f"toggleAcquisitionStarted({acquisition_started=})")
        if acquisition_started:
            self.log.info("STARTING ACQUISITION")
            # NDViewer is now configured via push-based API signals (ndviewer_start_acquisition)
            if self.is_live_scan_grid_on:
                self.toggle_live_scan_grid(on=False)
                self.live_scan_grid_was_on = True
            else:
                self.live_scan_grid_was_on = False
            # NOTE: RAM monitor widget is connected via multipointController.signal_acquisition_start
            # which fires AFTER the memory monitor is created (see make_connections)

            # Performance mode: hide the napari tabs for the run so the mosaic canvas builds
            # without rendering (the previous run's completion re-enabled them).
            if self.performance_mode:
                self._set_napari_tabs_enabled(False)
        else:
            self.log.info("FINISHED ACQUISITION")
            if self.live_scan_grid_was_on:
                self.toggle_live_scan_grid(on=True)
                self.live_scan_grid_was_on = False
            # NOTE: RAM monitor widget is disconnected via multipointController.acquisition_finished

            # Performance mode: show the assembled mosaic once, now that the run is done;
            # becoming visible flushes its deferred redraw (UnifiedMosaicWidget.showEvent).
            if self.performance_mode:
                self._set_napari_tabs_enabled(True)
                if self.unifiedMosaicWidget is not None:
                    self.imageDisplayTabs.setCurrentWidget(self.unifiedMosaicWidget)

        # click to move off during acquisition
        self.navigationWidget.set_click_to_move(not acquisition_started)

        # the Z lift holds still during an acquisition (it carries the sample being focused on)
        for lift_widget in (self.zLiftWidget, self.zLiftLoadingButton):
            if lift_widget is not None:
                lift_widget.setEnabled(not acquisition_started)

        # disable other acqusiition tabs during acquisition
        current_index = self.recordTabWidget.currentIndex()
        for index in range(self.recordTabWidget.count()):
            self.recordTabWidget.setTabEnabled(index, not acquisition_started or index == current_index)

        # disable autolevel once acquisition started
        if acquisition_started:
            self.liveControlWidget.toggle_autolevel(not acquisition_started)

        # hide well selector during acquisition
        is_wellplate_acquisition = (
            (current_index == self.recordTabWidget.indexOf(self.wellplateMultiPointWidget))
            if ENABLE_WELLPLATE_MULTIPOINT
            else False
        )
        if is_wellplate_acquisition and self.wellSelectionWidget.format != "glass slide":
            self.toggleWellSelector(not acquisition_started, remember_state=False)
        else:
            self.toggleWellSelector(False)

    def _update_ram_monitor_visibility(self):
        """Update RAM monitor widget visibility based on setting."""
        import control._def

        if self.ramMonitorWidget is None:
            return

        if control._def.ENABLE_MEMORY_PROFILING:
            self._ram_monitor_should_show = True
            self.ramMonitorWidget.setVisible(True)
            self.ramMonitorWidget.start_monitoring()
            self.log.info("RAM monitor: enabled, showing widget")
        else:
            self._ram_monitor_should_show = False
            self.ramMonitorWidget.stop_monitoring()
            self.ramMonitorWidget.setVisible(False)
            self.log.debug("RAM monitor: disabled, hiding widget")

        self._update_status_bar_visibility()

    def _on_status_bar_message_changed(self, _message: str) -> None:
        self._update_status_bar_visibility()

    def _update_status_bar_visibility(self):
        """Show the status bar while there is something in it: the RAM monitor, the backpressure monitor, a pending
        warning or error, or a transient message. With nothing in it, it is hidden."""
        warning_has_messages = self.warningErrorWidget is not None and self.warningErrorWidget.has_messages()
        self.statusBar().setVisible(
            self._ram_monitor_should_show
            or self._bp_monitor_should_show
            or warning_has_messages
            or bool(self.statusBar().currentMessage())
        )

    def _connect_ram_monitor_widget(self):
        """Connect RAM monitor widget to memory monitor during acquisition."""
        import control._def

        if not control._def.ENABLE_MEMORY_PROFILING:
            return

        if self.ramMonitorWidget is None:
            return

        # Connect to the memory monitor from the multipointController for more detailed acquisition tracking
        if self.multipointController is not None and self.multipointController._memory_monitor is not None:
            self.log.info("RAM monitor: connecting widget to memory monitor for acquisition")
            self.ramMonitorWidget.connect_monitor(self.multipointController._memory_monitor)

    def _disconnect_ram_monitor_widget(self):
        """Disconnect RAM monitor widget from acquisition memory monitor."""
        import control._def

        if self.ramMonitorWidget is not None:
            self.ramMonitorWidget.disconnect_monitor()
            # Control monitoring based on current profiling setting
            if control._def.ENABLE_MEMORY_PROFILING:
                # Resume background monitoring, preserve peak from acquisition
                self.ramMonitorWidget.start_monitoring(reset_peak=False)
                self.log.debug("RAM monitor: disconnected from acquisition, continuing background monitoring")
            else:
                # Stop monitoring entirely when profiling is disabled
                self.ramMonitorWidget.stop_monitoring()
                self.log.debug("RAM monitor: disconnected from acquisition, monitoring stopped (profiling disabled)")

    def _connect_backpressure_monitor_widget(self):
        """Connect backpressure monitor widget during acquisition."""
        import control._def

        if not control._def.ACQUISITION_THROTTLING_ENABLED:
            self.log.debug("Backpressure monitor: throttling disabled, skipping")
            return

        if self.backpressureMonitorWidget is None:
            self.log.warning("Backpressure monitor: widget not initialized")
            return

        # Get the backpressure controller from the multipoint worker
        bp_controller = self.multipointController.backpressure_controller
        if bp_controller is None:
            self.log.debug("Backpressure monitor: no controller available from worker")
            return

        if not bp_controller.enabled:
            self.log.debug("Backpressure monitor: controller exists but is disabled")
            return

        self.log.info("Backpressure monitor: connecting widget to backpressure controller")
        self._bp_monitor_should_show = True
        self.backpressureMonitorWidget.start_monitoring(bp_controller)
        self.backpressureMonitorWidget.setVisible(True)
        self._update_status_bar_visibility()

    def _disconnect_backpressure_monitor_widget(self):
        """Disconnect backpressure monitor widget after acquisition."""
        if self.backpressureMonitorWidget is None:
            return

        self._bp_monitor_should_show = False
        self.backpressureMonitorWidget.stop_monitoring()
        self.backpressureMonitorWidget.setVisible(False)
        self.log.debug("Backpressure monitor: disconnected from acquisition")
        self._update_status_bar_visibility()

    def _connect_warning_handler(self):
        """Connect logging handler to warning/error widget."""
        if self.warningErrorWidget is None:
            return

        self._warning_handler = squid.logging.BufferingHandler()
        squid.logging.get_logger().addHandler(self._warning_handler)
        self.warningErrorWidget.connect_handler(self._warning_handler)
        self.log.debug("Warning/error widget: connected logging handler")

    def _disconnect_warning_handler(self):
        """Disconnect logging handler from warning/error widget.

        Uses robust error handling to ensure cleanup completes even if
        individual operations fail (e.g., handler already removed).
        """
        if self.warningErrorWidget is not None:
            self.warningErrorWidget.disconnect_handler()

        if self._warning_handler is not None:
            try:
                squid.logging.get_logger().removeHandler(self._warning_handler)
            except Exception as e:
                self.log.debug(f"Error removing warning handler (may already be removed): {e}")

            try:
                self._warning_handler.close()
            except Exception as e:
                self.log.debug(f"Error closing warning handler: {e}")

            self._warning_handler = None
            self.log.debug("Warning/error widget: disconnected logging handler")

    def onStartLive(self):
        self.onShowLiveView()
        if self.alignmentWidget is not None:
            self.alignmentWidget.enable()

    def onShowLiveView(self):
        self.imageDisplayTabs.setCurrentIndex(0)

    def move_from_click_image(self, click_x, click_y, image_width, image_height):
        if self._stage_moves_blocked_by_objective_swap("Click to move"):
            return
        if not self.navigationWidget.get_click_to_move_enabled():
            self.log.debug(f"Click to move disabled, ignoring click at {click_x=}, {click_y=}")
            return

        pixel_size_um = self.microscope.get_image_pixel_size_um()
        if pixel_size_um is None:
            self.log.warning("Click to move: pixel size unavailable, ignoring click")
            return

        self._move_stage_by_image_delta(click_x, click_y, pixel_size_um)

    def move_z_from_scroll(self, delta_um: float):
        if self._stage_moves_blocked_by_objective_swap("Z scroll"):
            return
        if not self.navigationWidget.get_click_to_move_enabled():
            return
        if self.stage.get_state().busy:
            self.log.debug("z scroll ignored: stage busy")
            return

        delta_mm = delta_um / 1000.0
        current_z_mm = self.stage.get_pos().z_mm
        target_z_mm = current_z_mm + delta_mm
        if target_z_mm < SOFTWARE_POS_LIMIT.Z_NEGATIVE or target_z_mm > SOFTWARE_POS_LIMIT.Z_POSITIVE:
            self.log.debug(f"z scroll clamped: target={target_z_mm:.4f} mm out of bounds")
            return
        self.log.debug(f"z scroll: delta={delta_um:.2f} um, {current_z_mm=:.4f} -> {target_z_mm=:.4f}")
        self.stage.move_z(delta_mm, blocking=False)

    def move_from_click_mm(self, x_mm, y_mm):
        if self.navigationWidget.get_click_to_move_enabled():
            self.log.debug(f"Click to move enabled, moving to {x_mm=}, {y_mm=}")
            self.move_to_mm(x_mm, y_mm)
        else:
            self.log.debug(f"Click to move disabled, ignoring click request for {x_mm=}, {y_mm=}")

    def move_to_mm(self, x_mm, y_mm):
        if self._stage_moves_blocked_by_objective_swap("Stage move"):
            return
        self.stage.move_x_to(x_mm)
        self.stage.move_y_to(y_mm)

    def showEvent(self, event):
        """Handle window show event to initialize visibility-dependent widgets."""
        super().showEvent(event)
        # Initialize visibility-dependent widgets now that window is shown
        if hasattr(self, "_show_event_initialized") and self._show_event_initialized:
            return  # Only initialize once
        self._show_event_initialized = True
        self._update_ram_monitor_visibility()
        self._connect_warning_handler()
        if self._startup_status_message:
            # After the widgets above: a status-bar widget shown after a transient message is drawn over it. Shown
            # now, not when built, so its 10 s start when the window appears.
            self.statusBar().showMessage(self._startup_status_message, 10000)

    def _on_plate_view_fov_clicked(self, well_id: str, fov_index: int) -> None:
        """Handle double-click on plate view: navigate NDViewer to FOV and switch tab."""
        if self.ndviewerTab is None:
            self.log.debug("FOV click ignored: NDViewer tab not available")
            return

        shown = getattr(self, "_mosaic_record_folder_shown", None)
        if shown is not None:
            # The plate on screen is a past acquisition's, shown from its mosaic record: the images to go to
            # are that acquisition's, not those of whichever dataset the viewer holds.
            held = getattr(self, "_mosaic_view_shown", [])
            if len(held) > 1:
                self.statusBar().showMessage(
                    "The Mosaic View shows more than one acquisition. Open the one you want from the Gallery.", 8000
                )
                return
            if len(held) == 1:
                shown = held[0][1]
            if not shown or not os.path.isdir(shown):
                self.statusBar().showMessage("The images of this acquisition are not on this computer.", 8000)
                return
            self.ndviewerTab.set_dataset_path(shown)
        if not self.ndviewerTab.go_to_fov(well_id, fov_index):
            self.log.debug(f"Could not navigate to FOV well={well_id}, fov={fov_index} - may not exist in dataset")
            return

        ndviewer_tab_idx = self.imageDisplayTabs.indexOf(self.ndviewerTab)
        if ndviewer_tab_idx >= 0:
            self.imageDisplayTabs.setCurrentIndex(ndviewer_tab_idx)
        else:
            self.log.warning("NDViewer tab exists but not found in tab widget")

    # ----- Gallery tab -----

    def _acquisition_saving_root(self) -> Optional[str]:
        """The folder new acquisitions are saved under: the multipoint tabs' saving directory."""
        if self.multipointController is not None and self.multipointController.base_path:
            return self.multipointController.base_path
        return widgets.get_last_used_saving_path()

    def _open_acquisition_in_ndviewer(self, folder: str) -> None:
        """Show a saved acquisition folder in the NDViewer tab and switch to it."""
        if self.ndviewerTab is None:
            self.log.warning(f"Cannot open {folder}: the NDViewer tab is not available")
            return
        self.log.info(f"Opening saved acquisition in NDViewer: {folder}")
        self.ndviewerTab.set_dataset_path(folder)
        ndviewer_tab_idx = self.imageDisplayTabs.indexOf(self.ndviewerTab)
        if ndviewer_tab_idx >= 0:
            self.imageDisplayTabs.setCurrentIndex(ndviewer_tab_idx)

    def _load_acquisition_settings_from_folder(self, folder: str) -> bool:
        """Load a saved acquisition's acquisition.yaml into the multipoint tab it was run from.

        The tab is chosen from the file's widget_type, so the user never sees the type-mismatch dialog a drop on
        the wrong tab shows. Returns True when the settings were applied.
        """
        from control.acquisition_yaml_loader import parse_acquisition_yaml

        if self.multipointController is not None and self.multipointController.acquisition_in_progress():
            QMessageBox.warning(self, "Acquisition Running", "Wait for the running acquisition to finish first.")
            return False
        yaml_path = os.path.join(folder, "acquisition.yaml")
        try:
            widget_type = parse_acquisition_yaml(yaml_path).widget_type
        except Exception as e:
            QMessageBox.warning(self, "Load Error", f"Could not read the saved acquisition settings:\n{e}")
            return False
        widget = self.wellplateMultiPointWidget if widget_type == "wellplate" else self.flexibleMultiPointWidget
        if widget is None or self.recordTabWidget.indexOf(widget) < 0:
            QMessageBox.warning(
                self,
                "Tab Not Available",
                f"These settings are for the {widget_type} multipoint tab, which is not enabled.",
            )
            return False
        self.recordTabWidget.setCurrentWidget(widget)
        loaded = widget._load_acquisition_yaml(yaml_path)
        if loaded:
            self.log.info(f"Loaded acquisition settings from {yaml_path} into {type(widget).__name__}")
        return loaded

    def _refresh_gallery_after_acquisition(self) -> None:
        """A finished acquisition appears in the gallery once its last mosaic overview has been written."""
        if self.acquisitionGalleryWidget is None:
            return
        QTimer.singleShot(2000, self.acquisitionGalleryWidget.reload)

    def _setup_acquisition_history(self) -> None:
        """The history store and the recorder the multipoint controller records every run into (live-only too: runs
        started over the TCP server are recorded); then close the entries a crashed Squid left running."""
        self.historyStore = HistoryStore(history_dir())
        self.historyRecorder = AcquisitionHistoryRecorder(
            self.historyStore,
            preview_executor=ThreadPoolExecutor(max_workers=1, thread_name_prefix="history-preview"),
            software_version=software_version(),
        )
        self.multipointController.history_recorder = self.historyRecorder
        # Per-run preview timing (see _on_history_acquisition_finished).
        self._history_run: Optional[_HistoryRun] = None  # the latest run
        self._history_waiting: List[_HistoryRun] = []  # ended runs still waiting for their last overview save
        self._history_preview_futures: list = []
        self._history_preview_poll: Optional[QTimer] = None
        self._gallery_acquisition_progress: Optional[Tuple[int, int, int]] = None  # region, regions, timepoint
        self._gallery_region_progress: Optional[Tuple[int, int]] = None  # fov, region fovs
        self._ndviewer_launcher = None  # control.ndviewer_launcher.LauncherResolution once resolved
        try:
            closed = self.historyRecorder.reconcile_orphans()
        except Exception:
            self.log.exception("Could not close the acquisitions an earlier Squid left running")
            closed = 0
        if closed:
            self.log.info(f"Acquisition history: closed {closed} run(s) left running by a Squid that is gone")

    # Preview timing: the preview is drawn from the last timepoint's mosaic overview, which the save executor may
    # still be writing when acquisition_finished arrives (or which may never come).

    def _on_history_run_started(self, entry_id: Optional[str], save_target: Optional[str]) -> None:
        """A run started. The controller emits its history id and folder at start time, from the thread that started
        it, so a short TCP-started run that is over before this slot runs still gets its preview. A run still waiting
        for its overview save keeps waiting: it is in _history_waiting with its own timer."""
        self._history_run = _HistoryRun(entry_id, save_target)
        # Whether its preview will come from a mosaic record: as the controller began the run.
        record_folder = getattr(self.multipointController, "mosaic_record_folder", None)
        self._history_run.record_expected = bool(save_target) and record_folder == save_target

    def _on_history_timepoint_finished(self, time_point: int) -> None:
        run = self._history_run
        if run is not None and not run.finished:
            run.last_timepoint = time_point

    def _overview_save_expected(self, run: _HistoryRun) -> bool:
        mosaic = self.unifiedMosaicWidget
        return (
            mosaic is not None
            and mosaic.layers_initialized
            and bool(control._def.SAVE_DOWNSAMPLED_OVERVIEW or control._def.SAVE_DOWNSAMPLED_WELL_IMAGES)
            and not self.performance_mode
            and run.last_timepoint is not None
        )

    def _on_history_acquisition_start(self) -> None:
        self.historyRecorder.set_busy(True)

    def _on_history_acquisition_finished(self) -> None:
        """Ask for the finished run's preview, then let the recorder make the previews queued while it ran (this
        one included, unless it waits for the run's last overview save)."""
        try:
            self._request_finished_run_preview()
        finally:
            try:
                futures = self.historyRecorder.set_busy(False)
            except Exception:
                self.log.exception("Could not make the gallery previews queued during the acquisition")
                futures = []
            for future in futures or []:
                self._watch_history_preview(future)

    def _request_finished_run_preview(self) -> None:
        run = self._history_run
        if run is None or run.finished:
            return
        run.finished = True
        if run.entry_id is None or not run.folder:
            return
        if self._mosaic_record_expected(run):
            # The preview is drawn from the run's mosaic record, once its last tiles are written.
            awaited = self._mosaic_record_token(entry_id_for(run.folder))
        elif not self._overview_save_expected(run):
            self._make_history_preview(run, replace=False)
            return
        else:
            awaited = normalize_folder(
                os.path.join(run.folder, f"{run.last_timepoint:0{control._def.FILE_ID_PADDING}}", "mosaic_view")
            )
        if awaited in run.saved_paths:
            self._make_history_preview(run, replace=False)
            return
        run.awaited_save = awaited
        run.timer = QTimer(self)
        run.timer.setSingleShot(True)
        run.timer.timeout.connect(lambda run=run: self._on_history_preview_wait_over(run))
        run.timer.start(self.GALLERY_PREVIEW_WAIT_MS)
        self._history_waiting.append(run)

    def _on_history_view_saved(self, path: str) -> None:
        """A mosaic overview save finished (queued from the save executor's thread)."""
        self._on_history_save_reported(normalize_folder(path))

    def _mosaic_record_expected(self, run: _HistoryRun) -> bool:
        return getattr(self, "mosaicRecorder", None) is not None and run.record_expected and bool(run.folder)

    @staticmethod
    def _mosaic_record_token(entry_id: Optional[str]) -> str:
        return f"mosaic record of {entry_id}"

    def _on_mosaic_record_event(self, event: str, details: dict) -> None:
        """Something the mosaic recorder reports (queued from its threads)."""
        try:
            if event == "ended":
                self._on_history_save_reported(self._mosaic_record_token(details.get("entry_id")))
            elif event == "low_disk":
                self.statusBar().showMessage(
                    "Disk nearly full: the mosaic is no longer recorded. The acquisition is not affected.", 30000
                )
            elif event in ("closed", "error") and self.mosaicCopiesKeeper is not None:
                self.mosaicCopiesKeeper.check()  # an acquisition's local copy has its final size
        except Exception:
            self.log.exception(f"Could not handle the mosaic recorder's '{event}'")

    def _acquisition_is_running(self) -> bool:
        return self.multipointController is not None and self.multipointController.acquisition_in_progress()

    def _on_history_save_reported(self, saved: str) -> None:
        """What a run's preview may be waiting for is there: an overview save, or its mosaic record."""
        run = self._history_run
        if run is not None and not run.finished:
            run.saved_paths.add(saved)
        for waiting in [w for w in self._history_waiting if w.awaited_save == saved]:
            self._stop_waiting(waiting)
            # When the wait ran out first, the final overview replaces the provisional preview.
            self._make_history_preview(waiting, replace=waiting.preview_made)

    def _on_history_preview_wait_over(self, run: _HistoryRun) -> None:
        if run not in self._history_waiting:
            return
        if run.preview_made:  # the second wait is over too: a save this late is not waited for
            self._stop_waiting(run)
            return
        self.log.info(f"The last mosaic overview of {run.folder} has not reported; making its preview without it")
        self._make_history_preview(run, replace=False)
        run.timer.start(self.GALLERY_PREVIEW_WAIT_MS)  # the overview may still land and replace it

    def _stop_waiting(self, run: _HistoryRun) -> None:
        run.awaited_save = None
        if run.timer is not None:
            run.timer.stop()
            run.timer.deleteLater()
            run.timer = None
        if run in self._history_waiting:
            self._history_waiting.remove(run)

    def _make_history_preview(self, run: _HistoryRun, *, replace: bool) -> None:
        run.preview_made = True
        try:
            future = self.historyRecorder.make_preview(run.entry_id, run.folder, replace=replace)
        except Exception:
            self.log.exception(f"Could not schedule the gallery preview of {run.folder}")
            return
        if future is not None:
            self._watch_history_preview(future)

    def _watch_history_preview(self, future) -> None:
        """Reload the gallery once the preview job is done."""
        if self.acquisitionGalleryWidget is None:
            return
        self._history_preview_futures.append(future)
        if self._history_preview_poll is None:
            self._history_preview_poll = QTimer(self)
            self._history_preview_poll.setInterval(500)
            self._history_preview_poll.timeout.connect(self._poll_history_previews)
        self._history_preview_poll.start()

    def _poll_history_previews(self) -> None:
        """Reload the gallery once a preview job is done (its mtime watcher only runs while the tab is visible)."""
        done = [f for f in self._history_preview_futures if f.done()]
        if not done:
            return
        self._history_preview_futures = [f for f in self._history_preview_futures if not f.done()]
        if not self._history_preview_futures and self._history_preview_poll is not None:
            self._history_preview_poll.stop()
        if self.acquisitionGalleryWidget is not None:
            self.acquisitionGalleryWidget.reload()

    # Gallery state during an acquisition

    def _set_gallery_open_in_squid(self, *, acquiring: bool) -> None:
        if self.acquisitionGalleryWidget is None:
            return
        has_viewer = getattr(self, "ndviewerTab", None) is not None
        if acquiring:
            available, reason = False, "Wait for the running acquisition to finish"
        else:
            available, reason = has_viewer, "The NDViewer tab is off (Settings > Preferences > Views)"
        self.acquisitionGalleryWidget.set_open_in_squid(available, reason, hidden=not has_viewer)

    # Showing recorded mosaics: the Gallery's "Show mosaic" and the Mosaic View's Restore

    def _load_mosaic_view_file(self) -> None:
        """Restore brings back what the Mosaic View showed when Squid was last closed or, when it showed
        nothing recorded then, what its last Clear took away."""
        self._mosaic_view_shown: List[Tuple[str, str]] = []
        self._mosaic_view_restorable: List[Tuple[str, str]] = []
        self._mosaic_view_clear_token = 0
        self._mosaic_acquiring = False
        self._mosaic_restored: List[Tuple[str, str]] = []  # what the last Restore read back
        self._mosaic_view_writer = ViewFileWriter()
        try:
            shown, restorable = read_view_file(history_dir())
            self._mosaic_view_restorable = [tuple(source) for source in (shown or restorable)]
        except Exception:
            self.log.exception("Could not read what the Mosaic View showed last")
        self._update_mosaic_restore()

    def _save_mosaic_view_file(self) -> None:
        """Not written here: by a thread of its own, the latest of what it is given."""
        try:
            self._mosaic_view_writer.save(history_dir(), self._mosaic_view_shown, self._mosaic_view_restorable)
        except Exception:
            self.log.exception("Could not keep what the Mosaic View shows")

    def _settle_mosaic_restore(self) -> bool:
        """What a Restore read back, once the view shows it, needs no restoring any more. (Not before: until
        then the list of what to restore is the only place it is written down.) True when that changed
        something."""
        back = [source for source in self._mosaic_restored if source in self._mosaic_view_shown]
        if not back:
            return False
        self._mosaic_restored = [source for source in self._mosaic_restored if source not in back]
        self._mosaic_view_restorable = [source for source in self._mosaic_view_restorable if source not in back]
        return True

    def _update_mosaic_restore(self) -> None:
        widget = self.unifiedMosaicWidget
        if widget is not None:
            widget.set_restore_available(bool(self._mosaic_view_restorable) and not self._mosaic_acquiring)

    def _on_mosaic_acquisition_start(self, *_args) -> None:
        self._mosaic_acquiring = True
        self._update_mosaic_restore()

    def _on_mosaic_acquisition_finished(self, *_args) -> None:
        self._mosaic_acquiring = False
        self._update_mosaic_restore()

    def _on_mosaic_view_sources(self, sources, cleared, clear_token: int) -> None:
        """The Mosaic View shows other recorded acquisitions than before, or was cleared by hand
        (``clear_token`` is new: ``cleared`` is what that Clear took away)."""
        try:
            sources = [tuple(source) for source in sources]
            changed = False
            if clear_token != self._mosaic_view_clear_token:
                self._mosaic_view_clear_token = clear_token
                self._mosaic_restored = []
                if cleared:  # a Clear of a view that showed nothing recorded leaves the last one to restore
                    self._mosaic_view_restorable = [tuple(source) for source in cleared]
                    changed = True
            if sources != self._mosaic_view_shown:
                self._mosaic_view_shown = sources
                changed = True
            changed = self._settle_mosaic_restore() or changed
            if changed:
                self._save_mosaic_view_file()
                self._update_mosaic_restore()
        except Exception:
            self.log.exception("Could not keep track of what the Mosaic View shows")

    def _mosaic_replay_allowed(self) -> bool:
        """Past acquisitions are not read into the mosaic while one runs: the mosaic is the running one's."""
        running = getattr(self, "_mosaic_acquiring", False) or (
            self.multipointController is not None and self.multipointController.acquisition_in_progress()
        )
        if running:
            self.statusBar().showMessage("Wait for the running acquisition to finish first.", 8000)
        return not running

    def _open_mosaic_record(self, folder: str, entry_id: str) -> None:
        """Show a past acquisition's mosaic in the Mosaic View, from the mosaic records it left: the local copy on
        this computer, and the detail in its folder when that is there. It joins what the view already shows,
        as a new scan would."""
        if self.unifiedMosaicWidget is None or not self._mosaic_replay_allowed():
            return
        try:
            entry_id = entry_id or (entry_id_for(folder) if folder else "")
        except Exception:
            entry_id = ""
        self._replay_mosaic_sources([(entry_id or "", folder or "")], restore=False)

    def _restore_mosaic_view(self) -> None:
        """The Mosaic View's Restore: what it showed before its last Clear, or when Squid was last closed, is
        read back from the mosaic records. What it shows now is drawn again after that, in the order it
        lies in now, so that it stays on top."""
        if self.unifiedMosaicWidget is None or not self._mosaic_replay_allowed():
            return
        sources: List[Tuple[str, str]] = []
        for source in reversed(self._mosaic_view_restorable + self._mosaic_view_shown):
            if source not in sources:  # one that is in both keeps the place it has in the view now
                sources.append(source)
        sources.reverse()
        if self._mosaic_view_restorable and sources:
            self._replay_mosaic_sources(sources, restore=True)

    def _replay_mosaic_sources(self, sources, restore: bool) -> None:
        """Read recorded acquisitions into the Mosaic View, on a thread of its own (an acquisition's folder
        may be on a drive that is slow to answer). First quickly from what this computer has, then in full
        detail; what came of each step is reported by :meth:`_on_mosaic_record_shown`."""
        self._stop_mosaic_replay()
        stop = self._mosaic_replay_stop = threading.Event()
        ingest = self.mosaicIngest
        replay = ingest.begin_replay()
        target_pixel_size_um = float(control._def.MOSAIC_VIEW_TARGET_PIXEL_SIZE_UM)
        result = {
            "sources": list(sources),
            "restore": restore,
            "replay": replay,
            "tiles": 0,
            "detail_tiles": 0,
            "shown": [],
            "plate": False,
            "stopped": False,
            "found": False,
            "finished": False,
        }

        def plan_for(folder, entry_id, detail):
            plan = plan_for_folder(folder, entry_id, detail)
            result["found"] = result["found"] or bool(plan)
            return plan

        def report(update: dict, finished: bool) -> None:
            try:
                self.signal_mosaic_record_shown.emit({**result, **update, "finished": finished})
            except RuntimeError:
                pass  # the window is gone

        def read_back():
            update = {}
            try:
                update = replay_sources(
                    sources, ingest, plan_for, target_pixel_size_um, stop.is_set, replay, lambda u: report(u, False)
                )
                if not update.get("stopped"):
                    # Handed in is not yet shown. It is finished when the mosaic has taken all of it in, and
                    # nothing else was asked for meanwhile.
                    taken_in = ingest.flush(timeout=120.0)
                    update["stopped"] = not taken_in or stop.is_set() or ingest.replay_number() != replay
            except Exception:
                self.log.exception("Could not read the mosaic records back")
                update = {"stopped": stop.is_set()}
            finally:
                report(update, True)

        threading.Thread(target=read_back, name="MosaicReplay", daemon=True).start()

    def _on_mosaic_record_shown(self, result: dict) -> None:
        """What came of reading recorded acquisitions into the Mosaic View (queued from the thread that does
        it): once when what this computer has of them is in, and once when all of it is."""
        try:
            widget, ingest = self.unifiedMosaicWidget, getattr(self, "mosaicIngest", None)
            if widget is None or ingest is None or result.get("stopped"):
                return  # an acquisition started, the view was cleared, or something else was asked for
            if result.get("replay") != ingest.replay_number():
                return
            restore, finished = bool(result.get("restore")), bool(result.get("finished"))
            sources = result.get("sources") or []
            folder = sources[0][1] if len(sources) == 1 else ""
            name = os.path.basename(os.path.normpath(folder)) if folder else "the acquisition"
            gallery = self.acquisitionGalleryWidget
            tiles = int(result.get("tiles") or 0) + int(result.get("detail_tiles") or 0)
            if not tiles:
                if not finished:
                    return
                if restore:
                    # What to restore stays as it is: the records may be on a drive that is away just now.
                    self.statusBar().showMessage(
                        "Nothing to restore: the mosaic records of what was shown could not be read.", 10000
                    )
                    return
                reason = (
                    "Its mosaic record has no image in it."
                    if result.get("found")
                    else "It left no mosaic record, or the copy on this computer was removed and its folder has none. "
                    "Records are made by Squid from this version on, with the mosaic record turned on."
                )
                if gallery is not None:
                    gallery.status_label.setText(f"No mosaic to show for {name}")
                QMessageBox.information(self, "No mosaic to show", f"{name}: {reason}")
                return
            if (
                getattr(self, "_mosaic_record_folder_shown", None) is None
            ):  # the first report that has something to show
                # A double-click in Plate View goes to this acquisition's images, not the viewer's dataset.
                self._mosaic_record_folder_shown = folder
                if not result.get("plate"):
                    widget.show_full_view()  # it has no wells: Plate View would go on showing the plate before
                if not restore:
                    self.imageDisplayTabs.setCurrentWidget(widget)
            more = "" if finished else "; reading the full detail"
            if restore:
                back = [tuple(source) for source in result.get("shown") or []]
                what = "1 acquisition" if len(back) == 1 else f"{len(back)} acquisitions"
                unread = len(sources) - len(back) if finished else 0
                if unread:
                    more = f"; the mosaic record of {unread} more could not be read"
                self.statusBar().showMessage(f"Mosaic View restored from {what}{more}.", 10000)
                if finished:
                    # Those it brought back leave the list of what to restore when the view shows them.
                    self._mosaic_restored = back
                    if self._settle_mosaic_restore():
                        self._save_mosaic_view_file()
                        self._update_mosaic_restore()
            elif gallery is not None:
                gallery.status_label.setText(f"Showing the mosaic of {name} ({result.get('tiles', 0)} tiles{more})")
        except Exception:
            self.log.exception("Could not report on showing a mosaic record")

    def _stop_mosaic_replay(self) -> None:
        """A record being brought into the Mosaic View stops there: an acquisition starts, or another record
        is asked for. Whatever of it is still on its way to the mosaic is left out."""
        stop = getattr(self, "_mosaic_replay_stop", None)
        if stop is not None:
            stop.set()
        ingest = getattr(self, "mosaicIngest", None)
        if ingest is not None:
            ingest.cancel_replay()
        # What the Mosaic View shows from here on is no longer (only) that acquisition.
        self._mosaic_record_folder_shown = None

    def _on_gallery_acquisition_start(self) -> None:
        self._stop_mosaic_replay()
        self._gallery_acquisition_progress = None
        self._gallery_region_progress = None
        self.acquisitionGalleryWidget.set_running_progress(None)
        self._set_gallery_open_in_squid(acquiring=True)
        self.acquisitionGalleryWidget.set_acquiring(True)  # no import (and its previews) during the run
        self.acquisitionGalleryWidget.reload()  # the running entry appears

    def _on_gallery_acquisition_finished(self) -> None:
        self._set_gallery_open_in_squid(acquiring=False)
        self.acquisitionGalleryWidget.set_acquiring(False)
        self.acquisitionGalleryWidget.set_running_progress(None)

    def _on_gallery_acquisition_progress(self, current_region: int, num_regions: int, current_time_point: int):
        self._gallery_acquisition_progress = (current_region, num_regions, current_time_point)
        if self._gallery_region_progress is not None:  # a new region starts at FOV 0, as the progress bar does
            self._gallery_region_progress = (0, self._gallery_region_progress[1])
        self._on_gallery_progress()

    def _on_gallery_region_progress(self, current_fov: int, num_fovs: int) -> None:
        self._gallery_region_progress = (current_fov, num_fovs)
        self._on_gallery_progress()

    def _on_gallery_progress(self) -> None:
        """The running row's fraction done, counted in FOVs as the multipoint tabs' progress bar and ETA count them."""
        if self.acquisitionGalleryWidget is None or self._gallery_acquisition_progress is None:
            return
        current_region, num_regions, current_time_point = self._gallery_acquisition_progress
        current_fov, num_fovs = self._gallery_region_progress or (0, 1)
        num_fovs = max(int(num_fovs), 1)
        num_regions = max(int(num_regions), 1)
        nt = max(int(self.multipointController.Nt or 1), 1)
        processed = (current_region - 1) * num_fovs + current_fov + current_time_point * num_regions * num_fovs
        fraction = processed / (num_regions * num_fovs * nt)
        self.acquisitionGalleryWidget.set_running_progress(min(max(fraction, 0.0), 1.0))

    # The standalone ndviewer_light window

    def _refresh_ndviewer_launcher(self) -> None:
        """Find ndviewer_light again (the Preferences location, the PATH, the package, the submodule)."""
        if self.acquisitionGalleryWidget is None:
            return
        try:
            resolution = resolve_ndviewer_light(control._def.NDVIEWER_LIGHT_COMMAND)
        except Exception:
            self.log.exception("Could not look for ndviewer_light")
            return
        self._ndviewer_launcher = resolution
        self.acquisitionGalleryWidget.set_open_in_window(resolution.command is not None, resolution.reason)

    def _refresh_viewers(self) -> None:
        """At startup and when the Preferences change: look for ndviewer_light again, then show or hide the
        Gallery tab."""
        self._refresh_ndviewer_launcher()
        self._update_gallery_tab_visibility()

    def _update_gallery_tab_visibility(self) -> None:
        """The Gallery tab is shown only while Squid has a viewer to open an acquisition with: the NDViewer tab,
        or an ndviewer_light it can start in a window. Without one the tab is hidden and the first-launch import
        is not offered; the history is recorded all the same, so the runs are there once a viewer is.

        Not called when the tab is shown (a tab must not vanish as the user opens it): a viewer that went away
        since startup disables Open in window, which says why."""
        gallery = self.acquisitionGalleryWidget
        if gallery is None:  # live-only mode: no gallery and no display tabs, and the Preferences still call this
            return
        index = self.imageDisplayTabs.indexOf(gallery)
        launcher = self._ndviewer_launcher
        has_viewer = self.ndviewerTab is not None or (launcher is not None and launcher.command is not None)
        if has_viewer == self.imageDisplayTabs.isTabVisible(index):
            return
        self.imageDisplayTabs.setTabVisible(index, has_viewer)
        if has_viewer:
            self.log.info("Gallery tab shown: a viewer for saved acquisitions is available")
            QTimer.singleShot(0, gallery.offer_initial_import)
        else:
            reason = launcher.reason if launcher is not None else "ndviewer_light could not be looked for"
            self.log.info(f"Gallery tab hidden: no viewer for saved acquisitions ({reason})")
            gallery.withdraw_initial_import()  # a folder check still running asks nothing when it comes back

    def _open_acquisition_in_window(self, folder: str) -> None:
        if self._ndviewer_launcher is None:
            self._refresh_ndviewer_launcher()
        resolution = self._ndviewer_launcher
        log_path = default_log_path()
        try:
            if resolution is None:
                raise RuntimeError("ndviewer_light could not be looked for")
            process = launch_ndviewer_light(resolution, folder, log_path=log_path)
        except Exception as e:
            self.log.exception(f"Could not start ndviewer_light on {folder}")
            QMessageBox.warning(self, "Cannot open ndviewer_light", str(e) or type(e).__name__)
            return
        # A viewer that cannot start (an import error, a wrong Qt binding, a mistyped command) exits at once: look
        # again shortly and show why from its log. The timer keeps the Popen.
        check = QTimer(self)
        check.setSingleShot(True)
        check.timeout.connect(
            lambda: self._check_ndviewer_launch(
                check, process, folder, log_path, f"{resolution.source}: {resolution.reason}"
            )
        )
        check.start(self.NDVIEWER_LAUNCH_CHECK_MS)

    def _check_ndviewer_launch(self, timer: QTimer, process, folder: str, log_path: str, how: str) -> None:
        timer.deleteLater()
        try:
            code = process.poll()
        except Exception:
            self.log.exception("Could not check the ndviewer_light process")
            return
        if code is None:
            self.log.info(f"Opened {folder} in ndviewer_light ({how})")
            return
        tail = read_log_tail(log_path)
        self.log.warning(f"ndviewer_light exited with code {code} on {folder} ({how}); see {log_path}:\n{tail}")
        if self.acquisitionGalleryWidget is not None:
            self.acquisitionGalleryWidget.status_label.setText(f"ndviewer_light exited (code {code}); see {log_path}")
        text = f"ndviewer_light exited (code {code}) before showing {folder}."
        text += f"\n\nLast lines of {log_path}:\n{tail}" if tail else f"\n\nIt wrote nothing to {log_path}."
        QMessageBox.warning(self, "ndviewer_light exited", text)

    # Fluidics protocol runs

    def _on_protocol_run_started(self, run_dir: str, run_name: str) -> None:
        resolved = getattr(self.fluidicsProtocolWidget, "_resolved", None)
        protocol_name = getattr(getattr(resolved, "protocol", None), "name", None) or run_name
        self.historyRecorder.protocol_started(run_dir, run_name, protocol_name)

    def _restart_args(self) -> list:
        """The command of the new process: the original arguments and --skip-init. Without --enable-python-exec when
        python_exec is off now: the operator has switched it off since."""
        argv = list(sys.argv)
        if self.control_server is not None and not self.control_server.is_python_exec_enabled():
            # argparse also takes a shortened option (--enable)
            argv = argv[:1] + [a for a in argv[1:] if len(a) <= 2 or not "--enable-python-exec".startswith(a)]
        if "--skip-init" not in argv:
            argv.append("--skip-init")
        return [sys.executable] + argv

    def restart_application(self):
        """Restart the application with --skip-init flag.

        Performs hardware cleanup, spawns a new process with --skip-init flag,
        then quits the current application. Hardware initialization is skipped in the new
        process since hardware is already in a known state.
        """
        if self._refuse_to_close_while_homing("Restart"):
            return
        if not self._confirm_end_fluidics_run("restart"):
            return

        self.log.info("Restarting application with --skip-init...")

        args = self._restart_args()

        # Clean up hardware BEFORE spawning new process to release resources
        self._cleanup_for_restart()

        # Spawn new process AFTER cleanup so it can acquire hardware
        try:
            subprocess.Popen(args)
        except OSError as e:
            self.log.exception("Failed to spawn new process for restart")
            QMessageBox.critical(
                self,
                "Restart Failed",
                f"Failed to restart the application.\n\nError: {e}\n\n"
                "The application will now close. Please restart manually.",
            )
            # Still exit since hardware is already cleaned up
            QApplication.exit(0)
            return

        # exit(), not quit(): on Qt 6 quit() first closes every window, so closeEvent would ask "Are you sure you want to
        # exit?" (and clean up a second time) while the new process finds the single-instance lock still held.
        QApplication.exit(0)

    def _cleanup_common(self, for_restart: bool = False):
        """Common cleanup logic shared between closeEvent and restart.

        Args:
            for_restart: If True, wrap operations in try-except to ensure cleanup completes.
                        Z retraction and objective-changer teardown still run when using Xeryon
                        (Xeryon must be zeroed before re-init). For a turret or a manual setup,
                        restart skips this block (turret re-inits cleanly from any position).
        """
        context = "restart" if for_restart else "shutdown"

        # A Z lift system closed at the loading position: unlock the control panel first, before any step below
        # can fail and abort the rest (Microscope.close() unlocks it too), so the joystick works without Squid.
        if self._loading_position_locked:
            self._set_control_panel_lock(False)

        # Cache position and settings
        try:
            squid.stage.utils.cache_position(
                pos=self.stage.get_pos(),
                stage_config=self.stage.get_config(),
                validate_z=squid.stage.utils.z_is_referenced(),
            )
        except ValueError as e:
            # ValueError is expected when position is out of bounds
            self.log.error(f"Couldn't cache position while closing for {context}. Error: {e}")
        except Exception:
            if for_restart:
                self.log.exception(f"Unexpected error caching position during {context}")
            else:
                raise

        try:
            squid.camera.settings_cache.save_camera_settings(self.camera)
        except Exception:
            if for_restart:
                self.log.exception(f"Error saving camera settings during {context}")
            else:
                raise

        try:
            self._disconnect_warning_handler()
        except Exception:
            if for_restart:
                self.log.exception(f"Error disconnecting warning handler during {context}")
            else:
                raise

        # Clean up multipoint controller
        if self.multipointController is not None:
            try:
                self.multipointController.close()
            except Exception:
                self.log.exception(f"Error closing multipoint controller during {context}")

        # The mosaic's threads: what the acquisition handed in is brought in, and the mosaic record of
        # an acquisition that was still running is closed as interrupted.
        # Each is waited for a bounded time: a copy to a folder that no longer answers must not hold the
        # window open. What the recorder has written by then is safe on disk.
        for name, timeout_s in (("mosaicIngest", 5.0), ("mosaicRecorder", 10.0)):
            worker = getattr(self, name, None)
            if worker is not None:
                try:
                    worker.stop(timeout=timeout_s)
                except Exception:
                    self.log.exception(f"Error stopping {name} during {context}")
        # The view of a time point that ended just now, or is being saved, is saved first: its folder's
        # .done waits for it, and is not to be written under it.
        mosaic_widget = getattr(self, "unifiedMosaicWidget", None)
        if mosaic_widget is not None and hasattr(mosaic_widget, "shutdown"):
            try:
                mosaic_widget.shutdown()
            except Exception:
                self.log.exception(f"Error finishing the mosaic's saves during {context}")
        # Nothing more goes into the acquisition's folders from here: any .done that was waiting for a copy
        # of the mosaic record is written now.
        # On a thread that is waited for a short time only: a folder on a drive that no longer answers must not
        # hold the window open.
        if self.multipointController is not None:
            try:
                # Not under a copy of the mosaic record that is still being written into a folder.
                recorder = getattr(self, "mosaicRecorder", None)
                copying_into = recorder.copying_into() if recorder is not None else None
                self.multipointController.write_done_files(timeout=3.0, copying_into=copying_into)
            except Exception:
                self.log.exception(f"Error writing .done files during {context}")
        view_writer = getattr(self, "_mosaic_view_writer", None)
        if view_writer is not None:
            try:
                view_writer.close(timeout=2.0)  # what the Mosaic View showed last, for Restore next time
            except Exception:
                self.log.exception(f"Error writing the Mosaic View's file during {context}")

        # Stop the Slack notifier's worker thread. It is a plain daemon thread, so
        # without this it outlives the window (and, in the test suite, the test).
        if self.slackNotifier is not None:
            try:
                self.slackNotifier.close()
            except Exception:
                self.log.exception(f"Error closing Slack notifier during {context}")

        # Clean up NDViewer
        if self.ndviewerTab is not None:
            try:
                self.ndviewerTab.close()
            except Exception:
                self.log.exception(f"Error closing NDViewer tab during {context}")

        if self.mosaicCopiesKeeper is not None:
            try:
                self.mosaicCopiesKeeper.shutdown()
            except Exception:
                self.log.exception(f"Error closing the list of mosaic copies during {context}")

        # Stop the history's preview thread, then the gallery's scan and thumbnail threads
        if getattr(self, "historyRecorder", None) is not None:
            try:
                for run in list(self._history_waiting):
                    self._stop_waiting(run)
                if self._history_preview_poll is not None:
                    self._history_preview_poll.stop()
                self.historyRecorder.shutdown()
            except Exception:
                self.log.exception(f"Error shutting down the acquisition history recorder during {context}")
        if self.acquisitionGalleryWidget is not None:
            try:
                self.acquisitionGalleryWidget.shutdown()
            except Exception:
                self.log.exception(f"Error shutting down the gallery tab during {context}")

        # Close napari viewers — they run background threads that prevent clean exit.
        for widget_name in [
            "napariMultiChannelWidget",
            "unifiedMosaicWidget",
        ]:
            widget = getattr(self, widget_name, None)
            if widget is None or not hasattr(widget, "viewer"):
                continue
            if hasattr(widget, "shutdown"):
                # Closing the embedded viewer does not close the widget around it: its closeEvent, which
                # waits for a mosaic save in flight, would never run before the process exits.
                try:
                    widget.shutdown()
                except Exception:
                    self.log.exception(f"Error shutting down {widget_name} during {context}")
            try:
                widget.viewer.close()
            except Exception:
                self.log.exception(f"Error closing {widget_name} viewer during {context}")
                if not for_restart:
                    raise

        try:
            self.movement_update_timer.stop()
        except Exception:
            if for_restart:
                self.log.exception(f"Error stopping movement update timer during {context}")
            else:
                raise

        # Close filter wheel
        if self.emission_filter_wheel:
            try:
                # Back to position 1 on the first configured wheel, which is not always index 1 (an Optospin
                # wheel may sit on rotor port 2): addressing a missing wheel raised and aborted the rest of shutdown.
                wheels = self.emission_filter_wheel.available_filter_wheels
                if not for_restart and wheels:
                    self.emission_filter_wheel.set_filter_wheel_position({wheels[0]: 1})
                self.emission_filter_wheel.close()
            except Exception:
                if for_restart:
                    self.log.exception(f"Error closing filter wheel during {context}")
                else:
                    raise

        # Close Squid laser engine
        if self.microscope.addons.squid_laser_engine is not None:
            try:
                self.microscope.addons.squid_laser_engine.close()
            except Exception:
                if for_restart:
                    self.log.exception(f"Error closing squid laser engine during {context}")
                else:
                    raise

        # Release the Dragonfly serial port so a restarted process can open it
        if self.dragonfly is not None:
            try:
                self.dragonfly.close()
            except Exception:
                if for_restart:
                    self.log.exception(f"Error closing Dragonfly during {context}")
                else:
                    raise

        # Stop laser autofocus
        if SUPPORT_LASER_AUTOFOCUS:
            try:
                self.liveController_focus_camera.stop_live()
                self.imageDisplayWindow_focus.close()
            except Exception:
                if for_restart:
                    self.log.exception(f"Error closing laser AF during {context}")
                else:
                    raise

        # Stop live view and close camera
        try:
            self.liveController.stop_live()
            self.camera.stop_streaming()
            self.camera.close()
        except Exception:
            if for_restart:
                self.log.exception(f"Error closing camera during {context}")
            else:
                raise

        # Turn off and release an external light source (VersaLase, CELESTA, LDI, Andor) once live view,
        # which may still switch it, has stopped. Only logged on failure, even on a full shutdown: a light
        # source that has dropped off its link must not keep the stage and microcontroller from closing.
        if self.microscope.illumination_controller.light_source is not None:
            try:
                if self.versaLaseWidget is not None:
                    self.versaLaseWidget.stop()  # no status read may use the lasers while they shut down
                self.microscope.illumination_controller.close()
            except Exception:
                self.log.exception(f"Error closing the light source during {context}")

        # Z-retract + Xeryon zero: needed on full shutdown, and on Xeryon restart
        # (Xeryon must be zeroed before re-init).
        if not for_restart or USE_XERYON:
            z_retracted = False
            try:
                if USE_PI_FOCUS_STAGE:
                    # The V-308's home(z) is its configured objective-clear retract, which on an
                    # upright system is the positive travel limit rather than OBJECTIVE_RETRACTED_POS_MM.
                    self.stage.home(x=False, y=False, z=True, theta=False)
                else:
                    self.stage.move_z_to(OBJECTIVE_RETRACTED_POS_MM)
                z_retracted = True
            except Exception:
                if for_restart:
                    self.log.exception(f"Error retracting Z during {context}")
                else:
                    raise

            if USE_XERYON and self.objective_changer and z_retracted:
                try:
                    self.objective_changer.moveToZero()
                except Exception:
                    if for_restart:
                        self.log.exception(f"Error resetting Xeryon during {context}")
                    else:
                        raise

        # Turret close: always release the serial port so the new process (on restart)
        # can acquire it, and so the motor is de-energized on full shutdown. Independent
        # of Z-retract success — the close path must run even if Z retract failed.
        if USE_OBJECTIVE_TURRET and self.objective_changer:
            try:
                self.objective_changer.close()
            except Exception:
                if for_restart:
                    self.log.exception(f"Error closing turret during {context}")
                else:
                    raise

        if not for_restart:
            self.microcontroller.turn_off_all_pid()

        # Turn off CellX lasers
        if ENABLE_CELLX:
            try:
                for channel in [1, 2, 3, 4]:
                    self.cellx.turn_off(channel)
                self.cellx.close()
            except Exception:
                if for_restart:
                    self.log.exception(f"Error closing CellX during {context}")
                else:
                    raise

        if self.fluidicsDisplayTab is not None:
            try:
                self.fluidicsDisplayTab.shutdown()  # detaches logging, flushes open recordings
            except Exception:
                self.log.exception(f"Error shutting down the fluidics display tab during {context}")

        # Close fluidics (a no-op unless Initialize was pressed; Microscope.close() would also do it)
        if self.fluidics is not None:
            try:
                self.fluidics.close()
            except Exception:
                if for_restart:
                    self.log.exception(f"Error closing fluidics during {context}")
                else:
                    raise

        # Close image display resources
        try:
            self.imageSaver.close()
            self.imageDisplay.close()
        except Exception:
            if for_restart:
                self.log.exception(f"Error closing display windows during {context}")
            else:
                raise

        # Release stage-owned transports (e.g. the PI C-414 serial handle) so a restart's
        # new process can acquire them.
        try:
            self.stage.close()
        except Exception:
            if for_restart:
                self.log.exception(f"Error closing stage during {context}")
            else:
                raise

        # Close microcontroller last (releases serial port)
        try:
            self.microcontroller.close()
        except Exception:
            if for_restart:
                self.log.exception(f"Error closing microcontroller during {context}")
            else:
                raise

    def _cleanup_for_restart(self):
        """Clean up hardware and resources for restart. Retracts Z and zeros Xeryon if present
        (skipped for turret or manual setups; the turret re-inits cleanly from any position)."""
        self._cleanup_common(for_restart=True)

    def _refuse_to_close_while_homing(self, action: str) -> bool:
        """True (and said) while the stage homes: the cleanup would cache a position from mid-sweep and send the Z
        retract from this thread while the homing thread still drives the controller. action: "Close", "Restart"."""
        if not self.microscope.stage_homing_in_progress:
            return False
        self.log.info(f"{action} refused: the stage is homing")
        QMessageBox.information(self, "Stage Homing", f"The stage is homing. {action} Squid once it has finished.")
        return True

    def closeEvent(self, event):
        if self._refuse_to_close_while_homing("Close"):
            event.ignore()
            return
        if self.fluidicsProtocolWidget is not None and self.fluidicsProtocolWidget.is_run_active():
            # The fluidics question doubles as the exit confirmation.
            if not self._confirm_end_fluidics_run("exit"):
                event.ignore()
                return
        else:
            reply = QMessageBox.question(
                self,
                "Confirm Exit",
                "Are you sure you want to exit the software?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if reply == QMessageBox.No:
                event.ignore()
                return

        self._cleanup_common(for_restart=False)

        try:
            self.cswWindow.closeForReal(event)
        except AttributeError:
            pass

        try:
            self.cswfcWindow.closeForReal(event)
        except AttributeError:
            pass

        event.accept()
