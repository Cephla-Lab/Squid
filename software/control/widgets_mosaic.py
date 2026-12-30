"""Unified mosaic/plate view widget.

One widget, two views of the same images. Tiles are kept in a sparse image pyramid per channel
(control.core.mosaic_tile_store), on one pixel grid fixed to the stage. Full View shows a window of that grid,
Plate View shows each well's window packed into a grid of slots, and napari is given each as a pyramid whose
levels are read on demand: it uploads the part on screen at the level that matches the zoom, whatever the size
of the scanned area.

The pyramids are filled on a thread of their own (control.core.mosaic_ingest), which an acquisition feeds
directly. This widget is the view: it is told when there is something new, takes the latest state, and
redraws at its own pace.
"""

import enum
import math
import os
import sys
import threading
import time
from concurrent.futures import Future, InvalidStateError, ThreadPoolExecutor, wait as wait_for_futures
from typing import Dict, List, Optional, Tuple

import numpy as np
import tifffile
import yaml

from qtpy.QtCore import Qt, QTimer, Signal
from qtpy.QtWidgets import (
    QButtonGroup,
    QFileDialog,
    QHBoxLayout,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

import napari
from napari.utils import Colormap
from napari.utils.colormaps import AVAILABLE_COLORMAPS

import control._def
from control._def import CHANNEL_COLORS_MAP, FILE_ID_PADDING
from control.core.mosaic_ingest import (
    PLATE_SLOT_MARGIN_UM,  # noqa: F401 (part of this module's interface)
    TIMEPOINT_MARKER,
    ChannelSource,
    MosaicIngest,
    MosaicState,
    PlateConfig,
    overview_shape,
    plate_slot,
)
from control.core.mosaic_tile_store import EmptyLayout, FullLayout, LazyLevel, PlateLayout, patch_top
from control.core.mosaic_utils import area_average_rows, format_well_id, parse_well_id
from control.utils import ensure_directory_exists, serialize_for_yaml
from control.utils_channel import extract_wavelength_from_config_name
import squid.logging

PLATE_VIEW_MIN_VISIBLE_PIXELS = 50
PLATE_VIEW_MAX_ZOOM_FACTOR = 50.0
PLATE_BOUNDARIES_LAYER = "_plate_boundaries"
MANUAL_ROI_LAYER = "Manual ROI"
NON_IMAGE_LAYERS = (PLATE_BOUNDARIES_LAYER, MANUAL_ROI_LAYER)
# The napari layers are brought up to date with the stores at most this often, however fast tiles arrive.
DISPLAY_REFRESH_INTERVAL_MS = 33
# A saved overview larger than this is written from a coarser pyramid level instead (twice the pixel size per level).
# The file covers the bounding box of everything imaged, which for a few wells far apart is mostly empty.
# This is the limit of the Save View button. The overview saved for each time point of an acquisition has the
# smaller one of Preferences (control._def.MOSAIC_OVERVIEW_MAX_GB_PER_TIME_POINT), and that one is kept another
# way: the acquisition's overviews get a pixel size when it starts, from what it plans to scan
# (control.core.mosaic_ingest.overview_pixel_sizes_for), and are written at it.
SAVE_OVERVIEW_MAX_BYTES = 8 * 1024**3
SAVE_STRIP_BYTES = 16 * 1024**2
# As the window closes a save under way is waited for as long as it gets on. One that has not written a strip in
# this time is on a drive that does not answer.
SAVE_STALLED_AFTER_S = 10.0
# Time points' saves that may be unfinished at once, the one being written included. Each holds the mosaic as it was
# when its time point ended, and what later tiles overwrite is kept in memory as a copy for it: on a drive slower
# than the acquisition they would pile up without end. The view of a time point beyond this is not saved.
MAX_UNFINISHED_TIMEPOINT_SAVES = 3
# Same cache/ YAML pattern other widget state uses (see e.g. cache/multipoint_widget_config.yaml).
LAST_VIEW_MODE_CACHE = "cache/last_view_mode.yaml"


def timepoint_overview_max_bytes() -> int:
    """The most the overview saved for one time point may take: what an acquisition's overview pixel size is
    decided from when it starts."""
    limit_gb = float(getattr(control._def, "MOSAIC_OVERVIEW_MAX_GB_PER_TIME_POINT", 0.0) or 0.0)
    return min(SAVE_OVERVIEW_MAX_BYTES, int(limit_gb * 1024**3)) if limit_gb > 0 else SAVE_OVERVIEW_MAX_BYTES


class SaveGivenUp(Exception):
    """This save is no longer waited for: it puts nothing more into the folder."""


class PendingSave:
    """The save of a time point's view into its folder, which the folder's .done waits for.

    ``future`` is done when the save is made, has failed or turns out not to be needed (:meth:`finish`), or
    when it has been waited for long enough (:meth:`give_up`). It is done with True when the folder has all it
    should have of the view (the save is complete, or none was to be made), and with False when a view that
    should be there is not: the folder then gets no .done (control.core.mosaic_record.DoneFile.wait_for).
    With True the .done may be written, and the folder uploaded and removed, from that moment. Either way
    nothing in the folder changes afterwards. So all that a save
    does in the folder is done between :meth:`begin_write` and :meth:`end_write`, it asks :meth:`check`
    before each step and stops when that says so, and giving up waits for a save that is at work to have
    stopped. That takes as long as the step it is in (one strip of a TIFF; longer only on a drive that does
    not answer, where the .done could not be written either): a late .done is better than one that is there
    while a file is still being written. A save that stops leaves no file half written; a file it had
    finished stays."""

    def __init__(self, timeout_s: float):
        self.future: Future = Future()
        self.gave_up = False
        self.taken = False  # the end of the time point has reached the view: the save is made, or is not
        self._writing = False
        self._complete = False  # the save got to its end: all its files are in the folder
        self._changed = threading.Condition()
        self._timer = threading.Timer(max(0.0, float(timeout_s)), self.give_up)
        self._timer.daemon = True
        self._timer.start()

    def give_up(self) -> None:
        with self._changed:
            self.gave_up = not self.future.done()
            while self._writing:
                self._changed.wait()
            complete = self._complete  # it may have got to its end while it was waited for
        self._settle(complete)

    def finish(self, saved: bool) -> None:
        """``saved``: nothing is missing from the folder. False when the view should be there and is not."""
        self._timer.cancel()
        self._settle(saved)

    def give_up_unless_writing(self) -> bool:
        """:meth:`give_up`, but never waiting: False, and nothing is given up, while the save is at work in the
        folder."""
        with self._changed:
            if self._writing:
                return False
            self.gave_up = not self.future.done()
        self.finish(saved=not self.taken)  # not taken: its time point never ended, and there is no view of it
        return True

    def check(self) -> None:
        if self.gave_up:
            raise SaveGivenUp()

    def begin_write(self) -> None:
        """The save starts to work in the folder; SaveGivenUp when it was given up already."""
        with self._changed:
            self.check()
            self._writing = True

    def end_write(self, complete: bool) -> None:
        with self._changed:
            self._writing = False
            self._complete = complete
            self._changed.notify_all()

    def _settle(self, saved: bool) -> None:
        try:
            self.future.set_result(bool(saved))  # the .done is written from here, when this was all it waited for
        except InvalidStateError:
            pass


class DisplayMode(enum.Enum):
    MOSAIC = "mosaic"
    PLATE = "plate"


def _load_last_view_mode() -> "DisplayMode":
    """Read the persisted display mode from cache/, or default to MOSAIC."""
    try:
        with open(LAST_VIEW_MODE_CACHE, "r") as f:
            data = yaml.safe_load(f) or {}
        return DisplayMode(data.get("mode"))
    except (OSError, ValueError, yaml.YAMLError):
        return DisplayMode.MOSAIC


def _save_last_view_mode(mode: "DisplayMode") -> None:
    """Persist the display mode so the next session opens in the same view."""
    try:
        ensure_directory_exists(os.path.dirname(LAST_VIEW_MODE_CACHE))
        with open(LAST_VIEW_MODE_CACHE, "w") as f:
            yaml.safe_dump({"mode": mode.value}, f)
    except OSError:
        # Cache write is best-effort; nothing fatal if the disk is read-only.
        squid.logging.get_logger(__name__).debug("Failed to persist last view mode", exc_info=True)


# User-facing labels for the two modes inside the Mosaic View tab. The enum
# keeps the historical "MOSAIC" name (it's internal); the UI calls it
# "Full View" since "Mosaic View" is now the umbrella tab title.
DISPLAY_MODE_LABELS = {
    DisplayMode.MOSAIC: "Full View",
    DisplayMode.PLATE: "Plate View",
}


class _MosaicImage(napari.layers.Image):
    """A pyramid image layer that always picks its level from what is on screen.

    napari's layer controls let the user pin a layer to one level. A pinned layer is read whole at that level:
    for the finest level of a plate that is tens of gigabytes, and a canvas wider than one texture goes down
    napari's tiled path, which draws every additive channel but the bottom one twice.
    """

    @property
    def _type_string(self) -> str:
        return "image"

    @property
    def locked_data_level(self):
        return None

    @locked_data_level.setter
    def locked_data_level(self, level):
        # Not taken. The event sends the layer controls' selector back to "Auto".
        self.events.locked_data_level()


class UnifiedMosaicWidget(QWidget):
    """Single widget for mosaic and plate view display.

    Replaces NapariMosaicDisplayWidget and NapariPlateViewWidget.
    One tile store per channel, two display modes over it. The stores belong to ``self.ingest``
    (a MosaicIngest, on its own thread); this widget shows the latest state it published.

    Mosaic mode ("Full View") shows tiles at stage coordinates with physical spacing.
    Plate mode shows each well's part of the stage in a compact grid with well boundary lines.
    Both read the same stores on the same pixel grid, so toggling between them keeps the image.
    Napari layers use scale=(um, um) so world coordinates are in micrometers.

    An acquisition hands its frames to ``self.ingest`` from its own threads and never waits for this
    widget. The widget takes the new state in _apply_state when told there is one, and the napari layers
    follow in _sync_display, at most once per DISPLAY_REFRESH_INTERVAL_MS and never while the tab is hidden,
    so a burst of tiles costs one redraw. updateTile, setPlateLayout and clearAllLayers are the same thing
    done at once, for a caller on the GUI thread.
    """

    signal_coordinates_clicked = Signal(float, float)  # x_mm, y_mm (mosaic mode)
    signal_well_fov_clicked = Signal(str, int)  # well_id, fov_index (plate mode)
    signal_clear_viewer = Signal()  # the layers were dropped, by Clear or because what is shown changed
    signal_user_cleared = Signal()  # Clear was pressed (after signal_clear_viewer)
    # Which recorded acquisitions the mosaic holds: (entry id, folder) pairs in the order they were drawn, those
    # the latest Clear by hand took away, and that Clear's number. Sent when any of it changes.
    signal_view_sources = Signal(object, object, int)
    signal_restore_requested = Signal()  # the Restore button
    signal_view_saved = Signal(str)  # target dir, once its save is done (or failed); from the save executor's thread
    signal_layers_initialized = Signal()
    signal_shape_drawn = Signal(list)
    signal_mode_changed = Signal(object)  # DisplayMode
    _signal_state_ready = Signal()  # from the ingestion thread: there is something to take

    def __init__(self, objectiveStore, camera, contrastManager, parent=None, ingest: Optional[MosaicIngest] = None):
        super().__init__(parent)
        self._log = squid.logging.get_logger(self.__class__.__name__)
        self.objectiveStore = objectiveStore
        self.camera = camera
        self.contrastManager = contrastManager

        self.mode = _load_last_view_mode()
        self.layers_initialized = False
        self.mosaic_dtype = None
        self.viewer_pixel_size_mm = None  # the target pixel size, fixed at the first tile

        # Where the images are kept and brought in. Frames go to it from any thread; this widget reads
        # the states it publishes.
        self.ingest = ingest if ingest is not None else MosaicIngest()
        self._state: Optional[MosaicState] = None  # the latest one taken
        self._layers_epoch = 0
        self._data_epoch = 0
        self._plate_epoch = 0
        self._clear_token = 0  # of this widget's latest Clear: states from before it are not shown
        self._sources_told = ((), (), 0)  # what signal_view_sources last said
        self._shut_down = False
        # The images as this widget reads them: channel name -> the latest snapshot of its sparse pyramid,
        # on the stage's pixel grid.
        self._stores: Dict[str, ChannelSource] = {}
        # Each channel's napari layer. Not looked up by name: the user can rename a layer in napari.
        self._channel_layers: Dict[str, object] = {}
        # What the napari layers show now: a FullLayout or PlateLayout, and each layer's dense top level.
        self._layout = None
        self._tops: Dict[str, np.ndarray] = {}
        self._dirty_layers: set = set()  # channels whose pixels changed since the last redraw
        # The top levels miss something the stores have (a tile that came while the layout on screen was not
        # the one called for, or a clear): the next redraw reads them again, same layout or not.
        self._rebuild_needed = False
        self._pending_view_reset = False  # the canvas changed size: fit the view at the next redraw
        self._display_timer = QTimer(self)
        self._display_timer.setSingleShot(True)
        self._display_timer.setInterval(DISPLAY_REFRESH_INTERVAL_MS)
        self._display_timer.timeout.connect(self._on_display_timer)

        self.viewer_extents = None  # [min_y, max_y, min_x, max_x] in mm: the bounding box of every tile
        self.top_left_coordinate = None  # [y_mm, x_mm] of the Full View canvas origin
        self._full_window: Optional[FullLayout] = None  # the Full View canvas: an aligned window around the tiles

        self.num_rows = 0
        self.num_cols = 0
        self.well_slot_shape: Tuple[int, int] = (0, 0)
        self.fov_grid_shape: Tuple[int, int] = (1, 1)
        # The plate of the most recent plate layout, from the state.
        self._plate: Optional[PlateConfig] = None
        self._plate_well_ids: frozenset = frozenset()
        self._plate_margin_px = 0
        # Per-well origin (well_id → (x_mm, y_mm)) and grid cell (well_id → (row, col)), from the state.
        self._plate_well_origins_mm: dict = {}
        self._plate_well_cells: dict = {}
        self._plate_layout_cache: Optional[PlateLayout] = None
        # Whether the latest tile belongs to a well slot: what the running acquisition's saves are laid out as.
        self._latest_tile_in_plate = False

        # Save state. Saves go through a single worker thread so multi-GB writes
        # never block the GUI. Acquisition path is set at acquisition start.
        self._save_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="UnifiedMosaicSave")
        self._saves_queued: List[Future] = []  # the executor's, those that may not be done
        self._timepoint_saves: List[Future] = []  # of those, the automatic saves of time points
        self._save_steps = 0  # counts up while a save gets on (see _wait_for_saves)
        self._acquisition_save_dir: Optional[str] = None
        # The saves that time-point folders' .done files wait for (expect_timepoint_save), by folder.
        self._pending_saves: Dict[str, PendingSave] = {}
        # Time points' folders (by key) for which no save was expected when they ended: saving was off.
        self._declined_saves: Dict[str, bool] = {}
        # Acquisitions' folders (by key) -> whether their overviews are laid out as the plate.
        self._run_layouts: Dict[str, bool] = {}
        self._pending_saves_lock = threading.Lock()

        self.shapes_mm: list = []
        self.shape_layer = None
        self.is_drawing_shape = False
        # Manual ROIs set aside while Plate View is shown: (shapes in mm, napari shape types).
        self._parked_shapes: Optional[Tuple[list, list]] = None

        self.min_zoom = 0.1
        self.max_zoom = None
        self._clamping_zoom = False

        self.viewer = napari.Viewer(show=False)
        # A double click moves the stage to the place clicked (_on_double_click), in the Full View and in
        # the Plate View, and does nothing else: napari's own zoom on a double click is taken out.
        self.viewer.mouse_double_click_callbacks[:] = [
            callback
            for callback in self.viewer.mouse_double_click_callbacks
            if getattr(callback, "__name__", "") != "double_click_to_zoom"
        ]
        if sys.platform == "darwin":
            self.viewer.window.main_menu.setNativeMenuBar(False)
        self.viewer.window.main_menu.hide()

        canvas_widget = self.viewer.window._qt_viewer.canvas.native
        canvas_widget.wheelEvent = self._custom_wheel_event
        self.viewer.layers.events.removing.connect(self._make_canvas_current)
        self.viewer.camera.events.zoom.connect(self._on_zoom_changed)

        layout = QVBoxLayout()
        layout.addWidget(self.viewer.window._qt_window)

        button_layout = QHBoxLayout()

        # Segmented mode selector. Two checkable buttons in an exclusive
        # group so the active mode is shown by the pressed-in button. The
        # whole pair is sized to match the width of the old single
        # "Switch to <mode>" button so other buttons in the row don't
        # shift.
        self.full_view_button = QPushButton(DISPLAY_MODE_LABELS[DisplayMode.MOSAIC])
        self.full_view_button.setCheckable(True)
        self.plate_view_button = QPushButton(DISPLAY_MODE_LABELS[DisplayMode.PLATE])
        self.plate_view_button.setCheckable(True)
        self._mode_button_group = QButtonGroup(self)
        self._mode_button_group.setExclusive(True)
        self._mode_button_group.addButton(self.full_view_button)
        self._mode_button_group.addButton(self.plate_view_button)
        self.full_view_button.clicked.connect(lambda: self._switch_mode(DisplayMode.MOSAIC))
        self.plate_view_button.clicked.connect(lambda: self._switch_mode(DisplayMode.PLATE))
        self._sync_mode_buttons()

        mode_container = QWidget()
        mode_inner = QHBoxLayout(mode_container)
        mode_inner.setContentsMargins(0, 0, 0, 0)
        mode_inner.setSpacing(0)
        mode_inner.addWidget(self.full_view_button)
        mode_inner.addWidget(self.plate_view_button)
        # Match QPushButton's growth behavior so the segmented pair takes
        # the same share of the row as the previous single toggle button.
        # setMinimumWidth (not setFixedWidth) keeps the container growable
        # — fixed width would let Clear/Save absorb the row's extra space
        # and look much wider than before. The minimum is anchored to the
        # longest label the old toggle button ever showed.
        reference_button = QPushButton("Switch to Plate View")
        mode_container.setMinimumWidth(reference_button.sizeHint().width())
        mode_container.setSizePolicy(QSizePolicy.Minimum, QSizePolicy.Fixed)
        reference_button.deleteLater()
        button_layout.addWidget(mode_container)

        self.clear_button = QPushButton("Clear")
        self.clear_button.clicked.connect(self.clearAllLayers)
        button_layout.addWidget(self.clear_button)

        self.restore_button = QPushButton("Restore")
        self.restore_button.setToolTip(
            "Bring back what the Mosaic View showed when it was last cleared, or when Squid was closed, from "
            "the mosaic records of those acquisitions. Not while an acquisition is running."
        )
        self.restore_button.setEnabled(False)
        self.restore_button.clicked.connect(lambda: self.signal_restore_requested.emit())
        button_layout.addWidget(self.restore_button)

        self.save_button = QPushButton("Save View")
        self.save_button.clicked.connect(self._on_save_clicked)
        button_layout.addWidget(self.save_button)

        layout.addLayout(button_layout)
        self.setLayout(layout)

        # Last: from here on the ingestion thread can reach this widget.
        self._signal_state_ready.connect(self._apply_state, Qt.QueuedConnection)
        self.ingest.set_listener(self._signal_state_ready.emit)
        ingest = self.ingest
        self.destroyed.connect(lambda *_: ingest.stop(timeout=0))

    # --- Plate layout setup ---

    def setPlateLayout(self, plate_view_init):
        """Configure plate layout for plate mode, from a ``PlateViewInit`` payload, and wait for it to show.

        An acquisition hands its plate to ``self.ingest`` itself, ahead of its frames (see
        MosaicModel.set_plate_layout for when that empties the stores). This is the same for a caller on
        the GUI thread.
        """
        self.ingest.submit_plate_layout(plate_view_init)
        self._catch_up()

    def _apply_plate(self, plate: Optional[PlateConfig]):
        """Take the plate of a new state: its size, and the zoom limits that go with it."""
        self._plate = plate
        if plate is None:
            return
        self.num_rows = plate.num_rows
        self.num_cols = plate.num_cols
        self.fov_grid_shape = plate.fov_grid_shape
        self._plate_well_ids = plate.well_ids
        self._update_plate_slot_shape()
        plate_height = self.num_rows * self.well_slot_shape[0]
        plate_width = self.num_cols * self.well_slot_shape[1]
        if plate_height > 0 and plate_width > 0:
            min_plate_dim = min(plate_height, plate_width)
            max_plate_dim = max(plate_height, plate_width)
            self.max_zoom = min(
                max(1.0, min_plate_dim / PLATE_VIEW_MIN_VISIBLE_PIXELS),
                PLATE_VIEW_MAX_ZOOM_FACTOR,
            )
            # Let the user zoom out far enough to see the whole plate (and a
            # bit beyond). Default min_zoom=0.1 was tighter than the fit-zoom
            # for plates >~6000px on a side, which made wheel-down stop short
            # of showing the full plate.
            self.min_zoom = max(0.0001, 150.0 / max_plate_dim)

    def _update_plate_slot_shape(self):
        """Slot size in pixels at the current pixel size (the default target until the first tile)."""
        pixel_size_mm = self.viewer_pixel_size_mm or float(control._def.MOSAIC_VIEW_TARGET_PIXEL_SIZE_UM) / 1000
        slot_shape, margin = plate_slot(self._plate, pixel_size_mm)
        if (slot_shape, margin) != (self.well_slot_shape, self._plate_margin_px):
            self.well_slot_shape = slot_shape
            self._plate_margin_px = margin
            self._plate_layout_cache = None

    def _image_layers(self):
        """Iterate napari image layers, skipping shape/boundary overlays."""
        return [lyr for lyr in self.viewer.layers if lyr.name not in NON_IMAGE_LAYERS and hasattr(lyr, "data")]

    def _layer_of(self, channel_name):
        """The channel's layer, or None if there is none (or the user removed it from the viewer)."""
        layer = self._channel_layers.get(channel_name)
        return layer if layer is not None and layer in self.viewer.layers else None

    def _channel_of(self, layer) -> Optional[str]:
        return next((name for name, lyr in self._channel_layers.items() if lyr is layer), None)

    # --- Stores -> napari layers ---

    def _data_bounds(self):
        """Level-0 rectangle (row0, row1, col0, col1) around every tile of every channel, or None."""
        return self._state.bounds if self._state is not None else None

    def _has_plate_layout(self) -> bool:
        return self.num_rows > 0 and self.num_cols > 0 and self.well_slot_shape[0] > 0 and self.well_slot_shape[1] > 0

    def _plate_layout(self) -> Optional[PlateLayout]:
        if self._plate_layout_cache is None and self._state is not None:
            self._plate_layout_cache = self._state.plate_layout()
        return self._plate_layout_cache

    def _target_layout(self):
        """The layout the current mode and data call for. The napari layers show ``self._layout``, which
        _sync_display brings up to this."""
        if self.mode == DisplayMode.PLATE:
            # No plate layout yet: nothing to show in Plate View.
            return (self._plate_layout() if self._has_plate_layout() else None) or EmptyLayout()
        return self._full_window or FullLayout.covering(None)

    def _build_levels(self, channel_name, layout):
        """The pyramid napari reads for one channel: levels read on demand, and a real array at the top.

        napari keeps one array of the top level (it makes thumbnails from it) and shows that array whenever the
        whole canvas is in view, so the top level has to be an array that is kept up to date in place.
        """
        store = self._stores[channel_name]
        height, width = layout.level_shape(layout.top_level)
        top = layout.read(store, layout.top_level, 0, height, 0, width)
        self._tops[channel_name] = top
        return [LazyLevel(layout, store, level) for level in range(layout.top_level)] + [top]

    @staticmethod
    def _set_layer_levels(layer, levels):
        # Point the layer at the whole (small) top level first. napari slices the new data with the corners it
        # had for the old: if they lie outside the new canvas the slice is empty, and uploading an empty texture
        # is a GL error.
        corners = np.zeros((2, layer.ndim), dtype=int)
        corners[1] = [levels[-1].shape[0] - 1, levels[-1].shape[1] - 1]
        layer.corner_pixels = corners
        layer.data = levels
        if not layer.visible:
            # napari drops a layer's cached extent in refresh(), which does nothing for a hidden layer: the
            # viewer would go on fitting the view to the old canvas.
            layer._clear_extent()

    def _schedule_display(self):
        """Ask for a redraw. Hidden, nothing is scheduled: showEvent redraws."""
        if self.isVisible() and not self._display_timer.isActive():
            # Not restarted while it runs: a steady stream of tiles would otherwise push the redraw back forever.
            self._display_timer.start()

    def _on_display_timer(self):
        # Painting this napari/vispy canvas while its tab is hidden fails on PyQt6: the hidden QOpenGLWidget
        # has no valid framebuffer, which corrupts the shared GL program and cascades into "Cannot SIZE
        # object N" on later frames. The stores have every tile regardless (so saves stay correct); only the
        # layers wait for showEvent.
        if self.isVisible():
            self._sync_display()

    def _sync_display(self):
        """Bring the napari layers up to date with the stores and the current mode."""
        target = self._target_layout()
        if target != self._layout or self._rebuild_needed:
            self._layout = target
            self._rebuild_needed = False
            for name in self._stores:
                layer = self._layer_of(name)
                if layer is not None:
                    self._set_layer_levels(layer, self._build_levels(name, target))
        else:
            for name in self._dirty_layers:
                layer = self._layer_of(name)
                if layer is not None:
                    layer.refresh(extent=False, highlight=False)
        self._dirty_layers.clear()

        if isinstance(self._layout, PlateLayout) and self._image_layers():
            self._draw_plate_boundaries()
        else:
            self._take_away_plate_boundaries()

        if self._pending_view_reset:
            self._pending_view_reset = False
            if self.mode == DisplayMode.PLATE:
                self._fit_view_to_plate()  # not resetView(): bypasses the plate zoom clamp
            else:
                self.resetView()

    def showEvent(self, event):
        super().showEvent(event)
        self._sync_display()

    def canvas_array(self, channel_name: str) -> np.ndarray:
        """One channel of the current view as a dense array at full resolution: the tiles' bounding box in
        Full View, the grid of well slots in Plate View. This is what Save View writes. It can be large."""
        store = self._stores[channel_name]
        layout = self._target_layout()
        if isinstance(layout, PlateLayout):
            height, width = layout.exact_shape
            return layout.read(store, 0, 0, height, 0, width)
        bounds = self._data_bounds()
        if bounds is None:
            return np.zeros((0, 0) + store.trailing_shape, store.dtype)
        return store.read(0, *bounds)

    def enable_shape_drawing(self, enable):
        """Set Manual-ROI drawing on/off. Idempotent: the upstream signal
        only emits True on entry to Manual mode (never False on exit), so
        repeated True calls must keep drawing enabled."""
        if self.mode != DisplayMode.MOSAIC:
            return

        if enable and MANUAL_ROI_LAYER not in self.viewer.layers:
            self.shape_layer = self.viewer.add_shapes(
                name=MANUAL_ROI_LAYER, edge_width=40, edge_color="red", face_color="transparent"
            )
            self.shape_layer.events.data.connect(self._on_shape_change)
        elif MANUAL_ROI_LAYER in self.viewer.layers:
            self.shape_layer = self.viewer.layers[MANUAL_ROI_LAYER]

        self.is_drawing_shape = bool(enable)
        if self.shape_layer is not None:
            if not enable:
                self.shape_layer.mode = "pan_zoom"
            elif len(self.shape_layer.data) > 0:
                self.shape_layer.mode = "select"
                self.shape_layer.select_mode = "vertex"
            else:
                self.shape_layer.mode = "add_polygon"

        self._on_shape_change()

    def _on_shape_change(self, event=None):
        if self.shape_layer is not None and len(self.shape_layer.data) > 0:
            # Only convert shapes once we have a coordinate system.
            if self.layers_initialized and self.top_left_coordinate is not None:
                self.shapes_mm = [self._convert_shape_to_mm(shape) for shape in self.shape_layer.data]
        else:
            self.shapes_mm = []
        self.signal_shape_drawn.emit(self.shapes_mm)

    def _convert_shape_to_mm(self, shape_data):
        """Pixel-coords-on-canvas → mm in stage coordinate frame."""
        result = []
        scale = self.viewer_pixel_size_mm * 1000  # napari layer scale is in um
        for point in shape_data:
            y_data = point[0] / scale
            x_data = point[1] / scale
            x_mm = self.top_left_coordinate[1] + x_data * self.viewer_pixel_size_mm
            y_mm = self.top_left_coordinate[0] + y_data * self.viewer_pixel_size_mm
            result.append([x_mm, y_mm])
        return np.array(result)

    def _convert_mm_to_viewer_shapes(self, shapes_mm):
        """mm in stage coordinate frame → world coordinates (um) for napari."""
        viewer_shapes = []
        scale = self.viewer_pixel_size_mm * 1000
        for shape_mm in shapes_mm:
            viewer_shape = []
            for point_mm in shape_mm:
                x_data = (point_mm[0] - self.top_left_coordinate[1]) / self.viewer_pixel_size_mm
                y_data = (point_mm[1] - self.top_left_coordinate[0]) / self.viewer_pixel_size_mm
                viewer_shape.append([y_data * scale, x_data * scale])
            viewer_shapes.append(viewer_shape)
        return viewer_shapes

    def _update_shape_layer_position(self):
        """Re-render shapes after the canvas origin shifts (mosaic mode canvas growth)."""
        if self.shape_layer is None or not self.shapes_mm:
            return
        try:
            self.shape_layer.data = self._convert_mm_to_viewer_shapes(self.shapes_mm)
        except Exception as e:
            self._log.warning(f"Failed to reposition shape layer after canvas shift: {e}")

    def _clear_shape(self):
        self._parked_shapes = None
        if self.shape_layer is not None:
            try:
                self.viewer.layers.remove(self.shape_layer)
            except Exception:
                pass
            self.shape_layer = None
            self.is_drawing_shape = False
            self.signal_shape_drawn.emit([])

    def _park_roi_layer(self):
        """Entering Plate View: take the Manual ROI layer out of the viewer and keep its shapes.

        ROIs are in stage coordinates and mean nothing on the plate grid. Left in the viewer, even hidden, the
        layer would count toward the fit of the plate view and could become the active layer.
        """
        if self.shape_layer is None or MANUAL_ROI_LAYER not in self.viewer.layers:
            return
        if self.shapes_mm:
            self._parked_shapes = (list(self.shapes_mm), list(self.shape_layer.shape_type))
        self.viewer.layers.remove(self.shape_layer)
        self.shape_layer = None
        self.is_drawing_shape = False

    def _restore_roi_layer(self):
        """Back in Full View: put the ROIs set aside by _park_roi_layer back where they were on the stage."""
        parked = self._parked_shapes
        if not parked:
            return
        if MANUAL_ROI_LAYER in self.viewer.layers:
            self._parked_shapes = None
            return
        if self.top_left_coordinate is None:
            return  # the view was cleared: they are put back when the first tile gives it coordinates again
        self._parked_shapes = None
        shapes_mm, shape_types = parked
        self.shapes_mm = shapes_mm
        self.shape_layer = self.viewer.add_shapes(
            self._convert_mm_to_viewer_shapes(shapes_mm),
            shape_type=shape_types,
            name=MANUAL_ROI_LAYER,
            edge_width=40,
            edge_color="red",
            face_color="transparent",
        )
        self.shape_layer.mode = "pan_zoom"
        self.shape_layer.events.data.connect(self._on_shape_change)

    # --- Mode toggle ---

    def _sync_mode_buttons(self):
        """Reflect ``self.mode`` in the segmented button group's checked state."""
        self.full_view_button.setChecked(self.mode == DisplayMode.MOSAIC)
        self.plate_view_button.setChecked(self.mode == DisplayMode.PLATE)

    def maybe_switch_to_full_view(self, scan_label: str = "") -> None:
        """If currently in Plate View, offer to switch to Full View. Intended for
        acquisitions that don't produce a plate layout (everything except Select Wells).

        No-op when the widget is already in Full View. If the user declines, Plate View stays up. The
        tiles are kept all the same and show when the user switches to Full View; in Plate View they show
        only where they fall on a well that an earlier plate scan laid out.
        """
        if self.mode != DisplayMode.PLATE:
            return
        label_suffix = f" ('{scan_label}')" if scan_label else ""
        reply = QMessageBox.question(
            self,
            "Switch to Full View?",
            (
                f"Plate View only lays out Select Wells acquisitions. "
                f"This acquisition{label_suffix} has no place of its own in Plate View.\n\n"
                "Switch to Full View now?\n"
                "(Choose No to stay in Plate View; you can switch at any time and nothing is lost.)"
            ),
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.Yes,
        )
        if reply != QMessageBox.Yes:
            return
        self._set_mode(DisplayMode.MOSAIC)

    def show_full_view(self) -> None:
        """Show Full View, if Plate View is up: for something that has no wells to show."""
        if self.mode == DisplayMode.PLATE:
            self._set_mode(DisplayMode.MOSAIC)

    def _switch_mode(self, target: DisplayMode):
        """Set the active display mode in response to a segmented-button click."""
        if self.mode == target:
            self._sync_mode_buttons()
            return
        self._set_mode(target)

    def _set_mode(self, target: DisplayMode):
        """Show the other view of the same stores. Nothing is cleared: the layers get the other layout."""
        self.mode = target
        _save_last_view_mode(self.mode)
        self._sync_mode_buttons()
        if target == DisplayMode.PLATE:
            self._park_roi_layer()
        else:
            self._restore_roi_layer()
        self._pending_view_reset = True
        self._schedule_display()
        self.signal_mode_changed.emit(self.mode)

    # --- Tile ingestion ---

    def updateTile(self, update):
        """Bring one FOV image (a ``MosaicTileUpdate``) into the mosaic and wait until it shows.

        For a caller on the GUI thread. An acquisition hands its frames to ``self.ingest`` from its own
        threads and does not wait: see MosaicIngest.submit_tile. Either way the tile goes into its
        channel's store at its stage position whichever view is shown; the views differ only in which
        part of the stores they show where.
        """
        live_pixel_size_um = self.objectiveStore.get_pixel_size_factor() * self.camera.get_pixel_size_binned_um()
        self.ingest.submit_tile(update, live_pixel_size_um)
        self._catch_up()

    def _catch_up(self):
        """Wait for everything handed to the ingestion so far, and show it."""
        self.ingest.flush()
        self._apply_state()

    def _apply_state(self):
        """Take what the ingestion has published since the last look: the state to show, and any marker
        (the end of a time point) with the state as it was at that marker."""
        if self._shut_down:
            return
        state, dirty, markers = self.ingest.take()
        if state is not None and state.clear_token < self._clear_token:
            pass  # from before the Clear that was asked for here: the one with the clear in it follows
        elif state is not None and (self._state is None or state.revision != self._state.revision):
            self._show_state(state, dirty)
        for payload, marker_state in markers:
            self._on_marker(payload, marker_state)

    def _on_marker(self, payload, state: MosaicState):
        if isinstance(payload, tuple) and payload and payload[0] == TIMEPOINT_MARKER:
            _, time_point, save_dir = payload
            if not save_dir:
                # Of an acquisition that saves no views (it skips saving): not saved into the folder of
                # whichever acquisition has started since.
                return
            self.save_for_timepoint(time_point, state=state, save_dir=save_dir)

    def _show_state(self, state: MosaicState, dirty: dict):
        """Make this widget's picture of the mosaic the one in ``state``. ``dirty`` says where pixels changed
        since the state shown before: per channel, level-0 rectangles, or None for the whole channel.

        The work here is the same however many tiles the state gathers: no pixels are resampled or stored,
        only the layers' small top levels are patched from the stores.
        """
        self._state = state
        told = (tuple(state.sources), tuple(state.cleared_sources), int(state.clear_token))
        if told != self._sources_told:
            self._sources_told = told
            self.signal_view_sources.emit(list(told[0]), list(told[1]), told[2])
        if state.layers_epoch != self._layers_epoch:
            # Everything was cleared in between: the layers on screen are of channels that are gone.
            self._layers_epoch = state.layers_epoch
            self._data_epoch = state.data_epoch
            if self._stores or self._channel_layers or self.layers_initialized:
                self._drop_layers()  # not after Clear here: that emptied the widget when it was asked for
        if state.plate is not self._plate:
            self._apply_plate(state.plate)
        if state.plate_epoch != self._plate_epoch:
            self._plate_epoch = state.plate_epoch
            # Boundaries depend on slot dims — drop so they get redrawn with the next redraw.
            self._take_away_plate_boundaries()
            if self.mode == DisplayMode.PLATE:
                self._pending_view_reset = True
        if state.data_epoch != self._data_epoch:
            # The stores were emptied in between. The top levels the layers hold are copies: read them
            # again, whatever layout comes next.
            self._data_epoch = state.data_epoch
            self._rebuild_needed = True
        if state.well_origins_mm is not self._plate_well_origins_mm:
            self._plate_well_origins_mm = state.well_origins_mm
            self._plate_well_cells = state.well_cells
            self._plate_layout_cache = None
        self._latest_tile_in_plate = state.latest_tile_in_plate

        for name, snapshot in state.channels.items():
            source = self._stores.get(name)
            if source is None:
                self._stores[name] = ChannelSource(snapshot)
            else:
                source.snapshot = snapshot
        if state.channels and not self.layers_initialized:
            self.layers_initialized = True
            self.viewer_pixel_size_mm = state.pixel_size_mm
            self.mosaic_dtype = state.dtype
            self._update_plate_slot_shape()
            self.signal_layers_initialized.emit()

        pixel_size_mm = self.viewer_pixel_size_mm
        bounds = state.bounds
        if bounds is None:
            self.viewer_extents = None
            self.top_left_coordinate = None
            self._full_window = None
        else:
            self.viewer_extents = [b * pixel_size_mm for b in bounds]
            window = FullLayout.covering(bounds)
            if window != self._full_window:
                # The Full View canvas grew. No pixel moves: the layers are given a larger window on the stores.
                self._full_window = window
                self.top_left_coordinate = [window.origin[0] * pixel_size_mm, window.origin[1] * pixel_size_mm]
                # Keep ROI vertices anchored to their stage-coordinate positions after the shift.
                self._update_shape_layer_position()
                if self.mode == DisplayMode.MOSAIC:
                    self._pending_view_reset = True
                    self._restore_roi_layer()  # ROIs that waited for the view to have coordinates again

        for name, rects in dirty.items():
            source = self._stores.get(name)
            if source is None or name not in state.channels:
                continue
            layer = self._layer_of(name)
            if layer is None:
                layer = self._create_channel_layer(name)
            elif not self._rebuild_needed and self._layout is not None and self._layout == self._target_layout():
                # Same canvas as on screen: patch the top level in place.
                top = self._tops[name]
                if rects is None:
                    top[...] = self._layout.read(source, self._layout.top_level, 0, top.shape[0], 0, top.shape[1])
                else:
                    for rect in rects:
                        for canvas_rect in self._layout.canvas_rects(rect):
                            patch_top(self._layout, source, top, canvas_rect)
                self._dirty_layers.add(name)
            else:
                # Another canvas is called for. These tiles are not in the top levels on screen, and the
                # layout may be back to the one on screen by the next redraw: remember to read them again.
                self._rebuild_needed = True
            # Contrast is per-monochrome-channel; RGB layers display the colour image directly and don't
            # go through the channel ContrastManager.
            if source.trailing_shape != (3,):
                new_limits = self._contrast_limits(name)
                if tuple(layer.contrast_limits) != tuple(new_limits):
                    layer.contrast_limits = new_limits
        self._schedule_display()

    def _contrast_limits(self, channel_name):
        """A channel's contrast limits, on the scale of the mosaic's pixels."""
        dtype = np.dtype(self.mosaic_dtype)
        if getattr(self.contrastManager, "acquisition_dtype", dtype) is None:
            # Frames come here straight from the acquisition, and can be shown before the image display
            # has seen one and told the contrast manager what type the camera's pixels are.
            return self.contrastManager.get_limits(channel_name, dtype)
        return self.contrastManager.get_scaled_limits(channel_name, dtype)

    def _create_channel_layer(self, channel_name):
        """Create the napari image layer for a channel, on the layout the other layers show.

        RGB tiles (e.g. from MultiPointWorker.construct_rgb_image) get ``rgb=True`` on the napari layer so
        it renders the colour image directly instead of running a colormap over channel-0.
        """
        store = self._stores[channel_name]
        if not self._image_layers():
            # Fit the view when the first layer is created so the user immediately sees the whole canvas;
            # subsequent tiles preserve any pan/zoom they've made since, unless the canvas grows.
            self._pending_view_reset = True
        if self._layout is None:
            self._layout = self._target_layout()
        levels = self._build_levels(channel_name, self._layout)

        scale_um = self.viewer_pixel_size_mm * 1000
        layer_kwargs = dict(name=channel_name, visible=True, scale=(scale_um, scale_um), multiscale=True)
        if store.trailing_shape == (3,):
            layer = _MosaicImage(levels, rgb=True, **layer_kwargs)
        else:
            wavelength = extract_wavelength_from_config_name(channel_name)
            channel_info = CHANNEL_COLORS_MAP.get(wavelength, {"hex": 0xFFFFFF, "name": "gray"})
            if channel_info["name"] in AVAILABLE_COLORMAPS:
                color = AVAILABLE_COLORMAPS[channel_info["name"]]
            else:
                color = self._generate_colormap(channel_info)
            layer = _MosaicImage(
                levels,
                colormap=color,
                blending="additive",
                contrast_limits=self._contrast_limits(channel_name),
                **layer_kwargs,
            )
            layer.events.contrast_limits.connect(self._on_contrast_change)
        self.viewer.add_layer(layer)
        layer.mouse_double_click_callbacks.append(self._on_double_click)
        self._channel_layers[channel_name] = layer
        return layer

    def _generate_colormap(self, channel_info):
        c0 = (0, 0, 0)
        c1 = (
            ((channel_info["hex"] >> 16) & 0xFF) / 255,
            ((channel_info["hex"] >> 8) & 0xFF) / 255,
            (channel_info["hex"] & 0xFF) / 255,
        )
        return Colormap(colors=[c0, c1], controls=[0, 1], name=channel_info["name"])

    # --- Double-click navigation ---

    def _on_double_click(self, layer, event):
        """Handle double-click for navigation."""
        coords = layer.world_to_data(event.position)
        layout = self._layout
        if coords is None or layout is None:
            return
        # On a pyramid layer these are level-0 pixels of the canvas, whatever level is on screen.
        y, x = int(math.floor(coords[-2])), int(math.floor(coords[-1]))

        if isinstance(layout, FullLayout):
            if self.mode != DisplayMode.MOSAIC:
                return  # Plate View was asked for: a click is not a stage position
            row, col = layout.origin[0] + y, layout.origin[1] + x
            bounds = self._data_bounds()
            # The canvas is padded past the tiles to an aligned size: a click there is not a stage position
            # anyone imaged, and must not move the stage.
            if bounds is None or not (bounds[0] <= row < bounds[1] and bounds[2] <= col < bounds[3]):
                return
            self.signal_coordinates_clicked.emit(col * self.viewer_pixel_size_mm, row * self.viewer_pixel_size_mm)
            return
        if not isinstance(layout, PlateLayout):
            return

        slot_h, slot_w = layout.slot_shape
        if slot_h == 0 or slot_w == 0 or y < 0 or x < 0:
            return
        well_row = y // slot_h
        well_col = x // slot_w
        if well_row >= layout.num_rows or well_col >= layout.num_cols:
            return
        well_id = format_well_id(well_row, well_col)
        # The latest acquisition's scan of the well sits in the middle of the slot: inside the margin, and
        # inside whatever more the slot shows of a larger, earlier scan.
        margin = self._plate_margin_px
        scan_h, scan_w = slot_h - 2 * margin, slot_w - 2 * margin
        scan_size_mm = self._plate.scan_size_mm if self._plate is not None else None
        if scan_size_mm and self.viewer_pixel_size_mm:
            scan_h = max(1, min(scan_h, int(math.ceil(scan_size_mm[0] / self.viewer_pixel_size_mm))))
            scan_w = max(1, min(scan_w, int(math.ceil(scan_size_mm[1] / self.viewer_pixel_size_mm))))
        y_in_well = min(max(y % slot_h - (slot_h - scan_h) // 2, 0), scan_h - 1)
        x_in_well = min(max(x % slot_w - (slot_w - scan_w) // 2, 0), scan_w - 1)
        fov_ny, fov_nx = self.fov_grid_shape
        if fov_ny > 0 and fov_nx > 0:
            fov_height = scan_h // fov_ny
            fov_width = scan_w // fov_nx
            if fov_height > 0 and fov_width > 0:
                fov_row = min(y_in_well // fov_height, fov_ny - 1)
                fov_col = min(x_in_well // fov_width, fov_nx - 1)
                fov_index = fov_row * fov_nx + fov_col
            else:
                fov_index = 0
        else:
            fov_index = 0
        self.signal_well_fov_clicked.emit(well_id, fov_index)

    def _on_contrast_change(self, event):
        layer = event.source
        min_val, max_val = layer.contrast_limits
        self.contrastManager.update_limits(self._channel_of(layer) or layer.name, min_val, max_val)

    # --- Zoom limits (active in plate mode) ---

    def _custom_wheel_event(self, event):
        """Wheel handler that enforces zoom limits in plate mode only.

        max_zoom may have been set by setPlateLayout from a previous plate-based
        config — we ignore it in mosaic mode so mosaic zooming stays unrestricted.
        """
        event.accept()
        delta = event.angleDelta().y()
        if delta == 0:
            return
        zoom = self.viewer.camera.zoom
        zoom_factor = 1.1 ** (delta / 120.0)
        new_zoom = zoom * zoom_factor

        if self.mode == DisplayMode.MOSAIC:
            self.viewer.camera.zoom = new_zoom
            return

        new_zoom = max(self.min_zoom, new_zoom)
        if self.max_zoom is not None:
            new_zoom = min(self.max_zoom, new_zoom)
        if new_zoom != zoom:
            self._clamping_zoom = True
            self.viewer.camera.zoom = new_zoom
            self._clamping_zoom = False

    def _fit_view_to_plate(self):
        """Reset napari's camera to fit the full plate canvas in the viewport.

        Bypasses the plate-mode zoom clamp because the fit-zoom for a typical
        plate (>10k pixels per side) is well below ``min_zoom``; without the
        bypass, ``_on_zoom_changed`` would re-clamp the zoom right after
        ``reset_view`` and the user would see only a fraction of the plate.
        """
        self._clamping_zoom = True
        try:
            self.viewer.reset_view()
        finally:
            self._clamping_zoom = False

    def _on_zoom_changed(self, event):
        """Clamp zoom to limits after any zoom change."""
        if self._clamping_zoom or self.mode == DisplayMode.MOSAIC:
            return
        zoom = self.viewer.camera.zoom
        target = zoom
        if zoom < self.min_zoom:
            target = self.min_zoom
        elif self.max_zoom is not None and zoom > self.max_zoom:
            target = self.max_zoom
        if target != zoom:
            self._clamping_zoom = True
            self.viewer.camera.zoom = target
            self._clamping_zoom = False

    # --- Plate grid lines ---

    def _plate_boundaries(self):
        """The layer of the well boundary lines, or None."""
        layers = self.viewer.layers
        return layers[PLATE_BOUNDARIES_LAYER] if PLATE_BOUNDARIES_LAYER in layers else None

    def _make_canvas_current(self, event=None):
        """Make the canvas's OpenGL context the current one, before a layer is removed.

        napari frees a removed layer's OpenGL objects at once, in whichever context is current then, which is often
        the window's and not the canvas's. Mesa before the middle of 2024 (Ubuntu 22.04 has 23.2.1) cannot have a
        shader freed from another context than the one that drew with it: with its software graphics the next frame
        is drawn without a vertex shader and the process ends with a segmentation fault
        (https://gitlab.freedesktop.org/mesa/mesa/-/issues/11122)."""
        try:
            self.viewer.window._qt_viewer.canvas._scene_canvas.set_current()
        except RuntimeError:  # the canvas is gone: the view is being closed
            pass

    def _take_away_plate_boundaries(self):
        """Empty and hide the layer of the lines, and keep it. Deleting it was what crashed the process with the
        software graphics of Ubuntu 22.04, for the reason given in _make_canvas_current. Hiding it is not enough:
        napari fits the view to hidden layers too."""
        boundaries = self._plate_boundaries()
        if boundaries is not None and len(boundaries.data):
            boundaries.data = []
            boundaries.visible = False
            boundaries._clear_extent()  # as in _set_layer_levels: a hidden layer keeps its old extent

    def _draw_plate_boundaries(self):
        """Draw grid lines at well boundaries (plate mode only). Drawn once."""
        if self.num_rows == 0 or self.num_cols == 0:
            return
        if self.well_slot_shape[0] == 0 or self.well_slot_shape[1] == 0:
            return
        boundaries = self._plate_boundaries()
        if boundaries is not None and len(boundaries.data):
            return

        lines = []
        slot_h, slot_w = self.well_slot_shape
        plate_height = self.num_rows * slot_h
        plate_width = self.num_cols * slot_w

        for row in range(self.num_rows + 1):
            y = row * slot_h
            lines.append([[y, 0], [y, plate_width]])
        for col in range(self.num_cols + 1):
            x = col * slot_w
            lines.append([[0, x], [plate_height, x]])

        if not lines:
            return
        style = dict(edge_color="white", edge_width=2)
        # Image layers carry scale=(um, um) so their world coords are µm. The
        # boundary lines were generated in canvas-pixel coordinates — match the
        # image-layer scale so they align in world space.
        scale_um = (self.viewer_pixel_size_mm or 0.0) * 1000
        scale = (scale_um, scale_um) if scale_um else (1, 1)
        if boundaries is not None:  # emptied by _take_away_plate_boundaries
            boundaries.scale = scale
            boundaries.add_lines(lines, **style)
            boundaries.selected_data = set()
            boundaries.visible = True
            return
        self.viewer.add_shapes(lines, shape_type="line", name=PLATE_BOUNDARIES_LAYER, scale=scale, **style)
        boundaries = self.viewer.layers[PLATE_BOUNDARIES_LAYER]
        boundaries.mouse_pan = False
        boundaries.mouse_zoom = False
        self.viewer.layers.move(len(self.viewer.layers) - 1, 0)
        for layer in reversed(self.viewer.layers):
            if layer.name != PLATE_BOUNDARIES_LAYER:
                self.viewer.layers.selection.active = layer
                break

    def clearAllLayers(self):
        """Clear all layers and reset state. Preserves the Manual ROI layer.

        The widget is emptied here and now. The stores are emptied on their own thread when it gets to it,
        behind the frames handed in before; nothing of those is shown in the meantime.
        """
        self._clear_token = self.ingest.submit_clear()
        self._state = None
        self.viewer_extents = None
        self.top_left_coordinate = None
        self._full_window = None
        self._plate_well_origins_mm = {}
        self._plate_well_cells = {}
        self._drop_layers()
        self.signal_user_cleared.emit()

    def set_restore_available(self, available: bool) -> None:
        """Whether there is something for Restore to bring back (and nothing in its way)."""
        self.restore_button.setEnabled(bool(available))

    def _drop_layers(self):
        """This widget's half of a clear: the layers, and everything remembered about them."""
        for layer in [lyr for lyr in self.viewer.layers if lyr.name != MANUAL_ROI_LAYER]:
            self.viewer.layers.remove(layer)
        self._stores.clear()
        self._channel_layers.clear()
        self._tops.clear()
        self._dirty_layers.clear()
        self._layout = None
        self._rebuild_needed = False
        self._plate_layout_cache = None
        self.layers_initialized = False
        self.mosaic_dtype = None
        self.signal_clear_viewer.emit()

    # --- Save (downsampled view) ---

    def set_acquisition_save_target(self, experiment_path: Optional[str]) -> None:
        """Called from gui_hcs at acquisition start with the run's output dir.
        Cleared (None) on acquisitions without a known path."""
        self._acquisition_save_dir = experiment_path
        if experiment_path:
            # How the acquisition's overviews are laid out is settled here, with the view that is shown as
            # it starts, and holds for all its time points: each layout has its own pixel size.
            # (One short entry for each acquisition of the session: none is dropped.)
            self._run_layouts[self._folder_key(experiment_path)] = self.mode == DisplayMode.PLATE

    @staticmethod
    def _folder_key(folder) -> str:
        return os.path.normcase(os.path.abspath(str(folder)))

    def expect_timepoint_save(self, timepoint_dir: str, timeout_s: float) -> Optional[Future]:
        """Said by an acquisition when a time point ends, before that end is handed to the ingestion: the
        view of the time point will be saved into ``timepoint_dir``, and the folder's .done should wait for
        it. Returns a future that is done when the save is (or is not made after all), and after
        ``timeout_s`` at the latest: with False when the view should be in the folder and is not. None when no save is made automatically. From any thread.
        """
        if self._shut_down:
            return None
        key = self._folder_key(timepoint_dir)
        if not (control._def.SAVE_DOWNSAMPLED_OVERVIEW or control._def.SAVE_DOWNSAMPLED_WELL_IMAGES):
            # None is made, and the folder's .done will not wait: so none is made either if saving is turned
            # on before the end of the time point gets here.
            with self._pending_saves_lock:
                # It goes when the end of its time point gets here, or is called off.
                self._declined_saves[key] = True
            return None
        with self._pending_saves_lock:
            self._declined_saves.pop(key, None)
            pending = self._pending_saves.get(key)
            if pending is not None and not pending.future.done():
                return pending.future  # asked twice: the one save of that folder
            pending = self._pending_saves[key] = PendingSave(timeout_s)
        pending.future.add_done_callback(lambda _future: self._forget_pending_save(key, pending))
        return pending.future

    def timepoint_saves_pending(self, within: Optional[str] = None) -> List[Future]:
        """The futures of the time-point saves that are expected or under way; ``within``: only those into
        folders inside that one (an acquisition's). From any thread."""
        inside = self._folder_key(within).rstrip("\\/") + os.sep if within else ""
        with self._pending_saves_lock:
            return [
                pending.future
                for key, pending in self._pending_saves.items()
                if not pending.future.done() and key.startswith(inside)
            ]

    def _forget_pending_save(self, key: str, pending: PendingSave) -> None:
        # One that was given up before the end of its time point got here stays: it is what tells the save,
        # when it does come, that the folder is no longer to be written into.
        with self._pending_saves_lock:
            if pending.taken and self._pending_saves.get(key) is pending:
                del self._pending_saves[key]

    def _take_pending_save(self, folder: Optional[str]) -> Optional[PendingSave]:
        if not folder:
            return None
        key = self._folder_key(folder)
        with self._pending_saves_lock:
            pending = self._pending_saves.get(key)
            if pending is not None:
                pending.taken = True
                if pending.future.done():
                    del self._pending_saves[key]
            return pending

    def forget_timepoint_save(self, timepoint_dir: str) -> None:
        """The end of that time point will not come (the acquisition broke off in it), and with it no save
        of its view: the folder's .done does not wait for one. Nothing happens when the save is already
        being made. From any thread."""
        key = self._folder_key(timepoint_dir)
        with self._pending_saves_lock:
            self._declined_saves.pop(key, None)
            pending = self._pending_saves.get(key)
            if pending is None or pending.taken:
                return
            pending.taken = True
            del self._pending_saves[key]
        pending.finish(saved=True)  # none was to be made

    def _submit_save(self, function, *args) -> Future:
        """Hand something to the save thread. RuntimeError when the widget is shut down."""
        future = self._save_executor.submit(function, *args)
        self._saves_queued = [f for f in self._saves_queued if not f.done()] + [future]
        return future

    def _too_many_timepoint_saves(self) -> bool:
        self._timepoint_saves = [f for f in self._timepoint_saves if not f.done()]
        return len(self._timepoint_saves) >= MAX_UNFINISHED_TIMEPOINT_SAVES

    def _wait_for_saves(self) -> bool:
        """Wait until the saves are done, for as long as they get on. False when one is stuck."""
        steps, since = self._save_steps, time.monotonic()
        waiting = self._saves_queued
        while waiting:
            done, not_done = wait_for_futures(waiting, timeout=min(0.2, SAVE_STALLED_AFTER_S))
            waiting = list(not_done)
            if done or steps != self._save_steps:
                steps, since = self._save_steps, time.monotonic()
            elif time.monotonic() - since > SAVE_STALLED_AFTER_S:
                return False
        return True

    def _finish_unsaved(self, pending: Optional[PendingSave], missing: bool) -> None:
        """The save that ``pending`` stands for is not made; ``missing``: it should have been. Said from the
        save thread: behind the saves already queued, and the .done that may follow is not written on the GUI
        thread."""
        if pending is None:
            return
        try:
            self._submit_save(pending.finish, not missing)
        except RuntimeError:  # shut down
            pending.finish(not missing)

    def save_for_timepoint(
        self, time_point: int, state: Optional[MosaicState] = None, save_dir: Optional[str] = None
    ) -> None:
        """Save the view under the worker's per-timepoint folder. The stores
        are left intact: subsequent timepoints overwrite the same
        positions, and the final view stays on screen after acquisition.

        An acquisition marks the end of each time point in what it hands to the ingestion; the save is then
        made here from ``state``, the mosaic exactly as it was at that mark, into ``save_dir``. Called
        without them, on the GUI thread, it saves everything handed in so far.
        """
        save_dir = save_dir or self._acquisition_save_dir
        timepoint_dir = os.path.join(save_dir, f"{time_point:0{FILE_ID_PADDING}}") if save_dir else None
        # The folder's .done may be waiting for this save: it is told when the save is done, and here when
        # there is none to make.
        pending = self._take_pending_save(timepoint_dir)
        with self._pending_saves_lock:
            declined = bool(timepoint_dir) and self._declined_saves.pop(self._folder_key(timepoint_dir), False)
        dispatched = False
        missing = False  # there is a view that should be in the folder, and it will not be
        try:
            if not (control._def.SAVE_DOWNSAMPLED_OVERVIEW or control._def.SAVE_DOWNSAMPLED_WELL_IMAGES):
                return
            if declined:
                # Saving was off when the time point ended, and its folder's .done did not wait.
                self._log.info(f"The view is not saved in {timepoint_dir}: saving was turned on after its time point.")
                return
            if pending is not None and pending.gave_up:
                self._log.warning(f"The view is not saved in {timepoint_dir}: it was not made in time.")
                return
            if state is None:
                self._catch_up()
                state = self._state
                if not self.layers_initialized:
                    return
            if state is None:
                return
            if not save_dir:
                self._log.warning("Per-timepoint save requested but no acquisition save dir is set; skipping.")
                return
            missing = True  # until it is handed off
            if self._too_many_timepoint_saves():
                self._log.warning(
                    f"The view is not saved in {timepoint_dir}: {MAX_UNFINISHED_TIMEPOINT_SAVES} earlier time points' "
                    f"views are still being saved, the drive is slower than the acquisition. The images themselves "
                    f"are not affected."
                )
                return
            # Laid out as the plate only if this acquisition's tiles go in well slots. With Plate View left up
            # for another kind of scan, the plate on screen is an earlier run's: this one is saved as Full View.
            # And as the view was when the acquisition started, whichever is shown now.
            as_plate = self._run_layouts.get(self._folder_key(save_dir), self.mode == DisplayMode.PLATE)
            as_plate = bool(state.latest_tile_in_plate and as_plate)
            snapshot = self._snapshot_for_save(plate=as_plate, state=state, run_only=True)
            if snapshot is None:
                missing = False  # nothing in the mosaic: there is no view to save
                return
            dispatched = self._dispatch_save(
                os.path.join(timepoint_dir, "mosaic_view"),
                snapshot=snapshot,
                within=timepoint_dir,
                # The pixel size the acquisition's overviews were given when it started.
                overview_um=state.run_overview_um,
                pending=pending,
                timepoint=True,
            )
        finally:
            if not dispatched:
                self._finish_unsaved(pending, missing)

    def _on_save_clicked(self) -> None:
        """Manual Save View button: always prompt for a save directory, and always write the overview. The
        Preferences checkboxes are for the automatic save of each time point; of them only the per-well
        images are also followed here."""
        if not self.layers_initialized:
            QMessageBox.information(self, "Nothing to save", "No tiles have been received yet.")
            return
        picked = QFileDialog.getExistingDirectory(self, "Choose save directory")
        if not picked:
            return
        target_dir = os.path.join(picked, f"mosaic_view_{int(time.time())}")
        self._dispatch_save(target_dir, manual=True)

    def _dispatch_save(
        self,
        target_dir: str,
        snapshot: Optional[dict] = None,
        manual: bool = False,
        within: Optional[str] = None,
        overview_um=None,
        pending: Optional[PendingSave] = None,
        timepoint: bool = False,
    ) -> bool:
        """Hand off the disk writes of ``snapshot`` (_snapshot_for_save; the view that is shown, bundled here on
        the GUI thread, when none is given) to the save executor. ``manual``: asked for by the
        user, so the overview is written whatever the automatic save is set to. ``overview_um``: the pixel
        size to write the overview at, by how it is laid out ({"full": um, "plate": um}); without one it is
        written at the mosaic's. ``pending``: the folder's .done waits for this save, which says when it is
        done. ``timepoint``: the automatic save of a time point, of which only so many may be unfinished
        (MAX_UNFINISHED_TIMEPOINT_SAVES). True when the save was handed off."""
        if snapshot is None:
            snapshot = self._snapshot_for_save()
        if snapshot is not None and manual:
            snapshot["save_overview"] = True
        if snapshot is None:
            return False
        snapshot["overview_um"] = (overview_um or {}).get("plate" if "layout" in snapshot else "full")
        self._log.info(f"Dispatching mosaic-view save → {target_dir}")
        # ``within``: a folder that is somebody else's to take away (an acquisition's time point, which may be
        # uploaded and removed while the acquisition runs). The save is not made once it is gone.
        snapshot["within"] = within
        snapshot["pending"] = pending
        try:
            future = self._submit_save(self._write_save_snapshot, target_dir, snapshot)
        except RuntimeError:  # shut down
            self._log.warning(f"The view is not saved in {target_dir}: the widget is closed.")
            return False
        if timepoint:
            self._timepoint_saves.append(future)
        return True

    def _snapshot_for_save(
        self, plate: Optional[bool] = None, state: Optional[MosaicState] = None, run_only: bool = False
    ) -> Optional[dict]:
        """Bundle everything the worker thread needs, from one state of the mosaic (the one shown, unless
        given). A state's stores are snapshots: they share the pixel blocks with the live stores, and a block
        that a later tile writes is copied then, so the writer never races with acquisition and the GUI
        thread copies nothing here."""
        state = state if state is not None else self._state
        resolution_um = state.pixel_size_mm * 1000 if state is not None and state.pixel_size_mm else None
        if resolution_um is None or not state.channels:
            self._log.warning("Save skipped: there is nothing in the mosaic.")
            return None
        if run_only and not state.run_channels:
            self._log.warning("Save skipped: the mosaic holds nothing of this acquisition.")
            return None
        # By the layer, not its name: the user may have renamed it, and the file takes the new name.
        named = [(self._channel_of(layer), layer.name) for layer in self._image_layers()]
        if run_only:
            # An acquisition's own files are of the mosaic as it was at ``state``. The viewer may have
            # moved on (cleared, or not shown that far yet): a channel it has no layer for is still saved.
            # One whose layer the user took out of the viewer stays out, as before.
            shown = {channel for channel, _name in named}
            named += [
                (channel, channel)
                for channel in state.channels
                if channel not in shown and channel not in self._channel_layers
            ]
        channels = []
        for channel, name in named:
            store = state.channels.get(channel)
            if store is None:
                continue
            if run_only and channel not in state.run_channels:
                continue  # a channel of an earlier acquisition: in the view, not in this one's files
            if store.trailing_shape:
                # Defer RGB save support — see plan R7.
                self._log.warning(f"Skipping RGB layer '{name}' from save (not supported yet).")
                continue
            channels.append((name, store))
        if not channels:
            self._log.warning("Save skipped: no monochrome image layers present.")
            return None
        if plate is None:
            plate = self.mode == DisplayMode.PLATE
        layout = state.plate_layout() if plate else None
        plate_config = state.plate
        well_origins_mm = state.well_origins_mm
        bounds = state.bounds
        if run_only:
            # An acquisition's own files. The view keeps what earlier acquisitions left: other wells, and
            # around a well more than this one scanned of it. Neither is this acquisition's: its plate is
            # its own wells, each as large as it scanned them, and its full view ends where its tiles end.
            if layout is not None:
                layout, plate_config, well_origins_mm = state.run_plate()
            bounds = state.run_bounds if state.run_bounds is not None else bounds
        if layout is None and bounds is None:
            self._log.warning("Save skipped: no tiles in the view.")
            return None
        snapshot = {
            # Named for what is written: Plate View with no plate layout has only the full view to save.
            "mode": (DisplayMode.PLATE if layout is not None else DisplayMode.MOSAIC).value,
            "resolution_um": resolution_um,
            "channels": channels,
            "saved_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            # Capture the flag values now so toggling them between snapshot and
            # write doesn't leave the sidecar describing one thing and the
            # actual files describing another.
            "save_overview": bool(control._def.SAVE_DOWNSAMPLED_OVERVIEW),
            "save_per_well": bool(control._def.SAVE_DOWNSAMPLED_WELL_IMAGES),
            "max_overview_bytes": SAVE_OVERVIEW_MAX_BYTES,
        }
        if layout is not None:
            slot_shape, margin = plate_slot(plate_config, state.pixel_size_mm)
            snapshot["layout"] = layout
            snapshot["plate"] = {
                "num_rows": plate_config.num_rows,
                "num_cols": plate_config.num_cols,
                "well_slot_shape_px": list(slot_shape),
                # The first pixel of a well's slot is this far up and left of its origin.
                "well_slot_margin_px": margin,
                "fov_grid_shape": list(plate_config.fov_grid_shape),
                "well_ids": sorted(plate_config.well_ids),
                # Where each well's slot starts, before the margin.
                "well_origins_mm": {k: list(v) for k, v in well_origins_mm.items()},
            }
        else:
            snapshot["bounds"] = bounds
            pixel_size_mm = state.pixel_size_mm
            snapshot["full"] = {
                # Of the saved image's first pixel, and of the tiles' bounding box.
                "top_left_mm": [bounds[0] * pixel_size_mm, bounds[2] * pixel_size_mm],
                "extents_mm": [b * pixel_size_mm for b in bounds],
            }
        return snapshot

    @staticmethod
    def _overview_reader(snapshot: dict, overview_um: float, num_levels: int):
        """(height, width, read, level, slot shape) for the overview at a pixel size; ``read(source, y0, y1)``
        gives full-width rows of one channel. At the mosaic's pixel size times a power of two the overview
        of a full view is that level of the pyramid as it is, and the slot shape is None. At any other it
        is the level below, made coarser by area averaging (a factor between 1 and 2). Of a plate, at any
        pixel size coarser than the mosaic's, each well's slot is made on its own from where it starts to
        where it ends, so that every slot has the same whole number of pixels, (height, width)
        ``slot shape``, and none is short of its edge."""
        scale = max(1.0, float(overview_um) / snapshot["resolution_um"])
        level = min(num_levels - 1, int(math.floor(math.log2(scale) + 1e-9)))
        factor = scale / (1 << level)
        exact = abs(factor - 1.0) < 1e-9
        layout = snapshot.get("layout")
        if layout is not None and exact and level == 0:
            height, width = layout.exact_shape
            return height, width, lambda source, y0, y1: layout.read(source, 0, y0, y1, 0, width), level, None
        if layout is not None:
            slot_h, slot_w = layout.slot_shape
            out_h, out_w = overview_shape(layout.slot_shape, scale)
            width = layout.num_cols * out_w

            def read_plate(source, y0, y1):
                out = np.zeros((y1 - y0, width), source.dtype)
                for well_row, well_col, origin_row, origin_col in layout.wells:
                    ya, yb = max(y0, well_row * out_h), min(y1, (well_row + 1) * out_h)
                    if ya >= yb:
                        continue
                    # The well's slot at the level, exactly from where it starts to where it ends, which
                    # need not be on a pixel of the level: every well gets as many pixels, and all of its
                    # slot is in them.
                    step = 1 << level
                    row, col = origin_row >> level, origin_col >> level
                    rows = -(-(origin_row + slot_h) >> level) - row
                    cols = -(-(origin_col + slot_w) >> level) - col
                    top, left = origin_row / step - row, origin_col / step - col
                    out[ya - y0 : yb - y0, well_col * out_w : (well_col + 1) * out_w] = area_average_rows(
                        lambda a, b, row=row, col=col, cols=cols: source.read(level, row + a, row + b, col, col + cols),
                        (rows, cols),
                        factor,
                        ya - well_row * out_h,
                        yb - well_row * out_h,
                        out_w,
                        source.dtype,
                        window=(top, top + slot_h / step, left, left + slot_w / step),
                    )
                return out

            return layout.num_rows * out_h, width, read_plate, level, (out_h, out_w)
        r0, r1, c0, c1 = snapshot["bounds"]
        row, col = r0 >> level, c0 >> level
        height, width = -(-r1 >> level) - row, -(-c1 >> level) - col
        if exact:
            return (
                height,
                width,
                lambda source, y0, y1: source.read(level, row + y0, row + y1, col, col + width),
                level,
                None,
            )
        out_height, out_width = overview_shape((height, width), factor)

        def read_full(source, y0, y1):
            return area_average_rows(
                lambda a, b: source.read(level, row + a, row + b, col, col + width),
                (height, width),
                factor,
                y0,
                y1,
                out_width,
                source.dtype,
            )

        return out_height, out_width, read_full, level, None

    @staticmethod
    def _resolution_tag(resolution_um: float) -> str:
        """'2um', '0.5um': the pixel size as it appears in the saved file names."""
        return f"{resolution_um:g}um"

    def _write_tiff_strips(
        self,
        path: str,
        sources,
        height: int,
        width: int,
        read,
        dtype,
        resolution_um: float,
        names,
        ome=None,
        extra=None,
        pending: Optional[PendingSave] = None,
        strip_bytes: int = SAVE_STRIP_BYTES,
    ) -> int:
        """Write a (channel, y, x) TIFF a strip at a time, each strip read when it is needed: the file is the
        size of the canvas, and this way memory is not. ``read(source, y0, y1)`` gives full-width rows of one
        channel. The file appears under its name only once it is complete. ``pending``: the folder's .done
        waits for this save; once it no longer does, the file is left unwritten (SaveGivenUp)."""
        nbytes = len(sources) * height * width * dtype.itemsize
        rows_per_strip = int(max(1, min(height, strip_bytes // max(1, width * dtype.itemsize))))

        def strips():
            for source in sources:
                for y in range(0, height, rows_per_strip):
                    self._save_steps += 1
                    if pending is not None:
                        pending.check()
                    yield read(source, y, min(height, y + rows_per_strip))

        partial = path + ".partial"
        try:
            tifffile.imwrite(
                partial,
                strips(),
                shape=(len(sources), height, width),
                dtype=dtype,
                rowsperstrip=rows_per_strip,
                photometric="minisblack",
                metadata={
                    "axes": "CYX",
                    "PhysicalSizeX": resolution_um,
                    "PhysicalSizeXUnit": "µm",
                    "PhysicalSizeY": resolution_um,
                    "PhysicalSizeYUnit": "µm",
                    "Channel": {"Name": list(names)},
                    **(extra or {}),
                },
                bigtiff=nbytes > 2_000_000_000,
                ome=ome,
            )
            if pending is not None:
                pending.check()
            os.replace(partial, path)
        except BaseException:  # given up, or failed: nothing half written stays
            try:
                os.remove(partial)
            except OSError:
                pass  # never begun, or the folder is gone already
            raise
        return nbytes

    def _write_save_snapshot(self, target_dir: str, snapshot: dict) -> None:
        """Worker-thread entrypoint. Writes whichever outputs are enabled by
        SAVE_DOWNSAMPLED_OVERVIEW / SAVE_DOWNSAMPLED_WELL_IMAGES. Always writes
        the YAML sidecar so consumers know what (if anything) was produced."""
        pending = snapshot.get("pending")
        writing = False
        complete = False
        try:
            if pending is not None:
                # From here to the end the save is at work in the folder: its .done is not written meanwhile.
                pending.begin_write()
                writing = True
            within = snapshot.get("within")
            if within and not os.path.isdir(within):
                self._log.info(f"The view is not saved in {target_dir}: {within} is no longer there.")
                complete = True  # nothing is left to mark, or to miss a view
                return
            ensure_directory_exists(target_dir)
            mode = snapshot["mode"]
            channels = snapshot["channels"]
            channel_names = [name for name, _ in channels]
            sources = [source for _, source in channels]
            dtype = sources[0].dtype
            sidecar = {
                k: v
                for k, v in snapshot.items()
                if k not in ("channels", "layout", "bounds", "max_overview_bytes", "overview_um", "within", "pending")
            }
            sidecar["channel_names"] = channel_names

            save_overview = snapshot["save_overview"]
            save_per_well = snapshot["save_per_well"] and mode == DisplayMode.PLATE.value
            # ``resolution_um`` in the sidecar is the mosaic's own pixel size: plate geometry given in pixels
            # and the per-well files are at it. The overview has its own, below.
            base_um = snapshot["resolution_um"]
            res_tag = self._resolution_tag(base_um)

            if save_overview:
                # The overview is the whole canvas, empty parts included. An acquisition's is written at the
                # pixel size it was given when it started. One that is still too large for a file (the Save
                # View button's has no pixel size decided for it) is written twice as coarse until it fits.
                num_levels = sources[0].num_levels
                overview_um = max(base_um, float(snapshot.get("overview_um") or base_um))
                height, width, read, level, slot_shape = self._overview_reader(snapshot, overview_um, num_levels)
                while (
                    len(channels) * height * width * dtype.itemsize > snapshot["max_overview_bytes"]
                    and level < num_levels - 1
                    and min(height, width) > 1
                ):
                    overview_um *= 2
                    height, width, read, level, slot_shape = self._overview_reader(snapshot, overview_um, num_levels)
                # As a level of the pyramid is; a plate's wells are each made on their own (slot_shape).
                exact = math.isclose(overview_um, base_um * (1 << level)) and slot_shape is None
                res_tag = self._resolution_tag(overview_um)
                whole_path = os.path.join(target_dir, f"mosaic_{mode}_{res_tag}.ome.tiff")
                nbytes = self._write_tiff_strips(
                    whole_path,
                    sources,
                    height,
                    width,
                    read,
                    dtype,
                    overview_um,
                    channel_names,
                    ome=True,
                    pending=pending,
                    # Made coarser from a finer level, a strip takes several times its size while it is made.
                    strip_bytes=SAVE_STRIP_BYTES if exact else SAVE_STRIP_BYTES // 4,
                )
                sidecar["whole_view_file"] = os.path.basename(whole_path)
                if exact:
                    sidecar["overview"] = {
                        "resolution_um": overview_um,
                        # Pixel (y, x) of the overview is the mean of the 2**level square of mosaic pixels at
                        # (y, x) << level. In a plate overview, slot (row, col) starts at
                        # (row * slot height) >> level, (col * slot width) >> level.
                        "pyramid_level": level,
                        "shape_px": [height, width],
                    }
                else:
                    sidecar["overview"] = {
                        "resolution_um": overview_um,
                        # Pixel (y, x) of the overview is the mean of the mosaic over the square from
                        # (y, x) * scale to (y + 1, x + 1) * scale mosaic pixels, where scale is
                        # resolution_um / the mosaic's; counted from top_left_mm, or in a plate overview
                        # from where the well's slot starts.
                        "shape_px": [height, width],
                    }
                    if slot_shape is not None:
                        # Slot (row, col) starts at (row * slot height, col * slot width).
                        sidecar["overview"]["well_slot_shape_px"] = list(slot_shape)
                if "bounds" in snapshot:
                    bounds = snapshot["bounds"]
                    sidecar["overview"]["top_left_mm"] = [
                        ((bounds[0] >> level) << level) * base_um / 1000,
                        ((bounds[2] >> level) << level) * base_um / 1000,
                    ]
                self._log.info(
                    f"Saved whole view: {whole_path} ({(len(channels), height, width)}, {nbytes/1e6:.1f} MB"
                    + (f", {overview_um:g} um per pixel" if overview_um != base_um else "")
                    + ")"
                )

            if save_per_well:
                self._write_per_well_tiffs(target_dir, snapshot)
                sidecar["per_well_dir"] = "wells"

            sidecar_text = yaml.safe_dump(serialize_for_yaml(sidecar), sort_keys=False)

            def write_sidecar():
                with open(os.path.join(target_dir, f"mosaic_{mode}_{res_tag}.yaml"), "w") as f:
                    f.write(sidecar_text)

            if pending is not None:
                pending.check()
            write_sidecar()
            complete = True
        except SaveGivenUp:
            self._log.warning(f"The view is not saved, or not all of it, in {target_dir}: it was not made in time.")
        except Exception:
            self._log.exception(f"Mosaic-view save failed for {target_dir}")
        finally:
            if pending is not None:
                if writing:
                    pending.end_write(complete)
                pending.finish(complete)
            self.signal_view_saved.emit(target_dir)

    def _write_per_well_tiffs(self, target_dir: str, snapshot: dict) -> None:
        """Plate-mode helper: read each well's slot from every channel and
        write one multi-channel TIFF per well, at full resolution."""
        plate = snapshot.get("plate") or {}
        layout = snapshot["layout"]
        slot_h, slot_w = layout.slot_shape
        if slot_h == 0 or slot_w == 0:
            return
        res_tag = self._resolution_tag(snapshot["resolution_um"])
        wells_dir = os.path.join(target_dir, "wells")
        if snapshot.get("pending") is not None:
            snapshot["pending"].check()
        ensure_directory_exists(wells_dir)
        channel_names = [name for name, _ in snapshot["channels"]]
        sources = [source for _, source in snapshot["channels"]]
        written = 0
        for well_id in plate.get("well_ids", []):
            try:
                row, col = parse_well_id(well_id)
            except (ValueError, TypeError):
                self._log.warning(f"Skipping per-well save for unparseable well_id '{well_id}'")
                continue
            if not (0 <= row < layout.num_rows and 0 <= col < layout.num_cols):
                continue
            y_start = row * slot_h
            x_start = col * slot_w

            def read(source, y0, y1, y_start=y_start, x_start=x_start):
                return layout.read(source, 0, y_start + y0, y_start + y1, x_start, x_start + slot_w)

            self._write_tiff_strips(
                os.path.join(wells_dir, f"{well_id}_{res_tag}.tiff"),
                sources,
                slot_h,
                slot_w,
                read,
                sources[0].dtype,
                snapshot["resolution_um"],
                channel_names,
                extra={"well_id": well_id},
                pending=snapshot.get("pending"),
            )
            written += 1
        self._log.info(f"Saved {written} per-well TIFFs → {wells_dir}")

    def shutdown(self) -> None:
        """Stop redrawing, bring in what an acquisition handed over, and let the saves finish: the ones in
        flight, and the one of a time point that ended just now. The application exits through os._exit,
        which would cut a TIFF off mid-write. A save that does not get on (its drive does not answer) is not
        waited for any longer than SAVE_STALLED_AFTER_S; those behind it are not made. Safe to call more
        than once."""
        self._display_timer.stop()
        if not self._shut_down:
            self.ingest.set_listener(None)
            self.ingest.stop()
            # A time point's end that the event loop had not delivered yet. Nothing is drawn any more.
            _, _, markers = self.ingest.take()
            for payload, marker_state in markers:
                try:
                    self._on_marker(payload, marker_state)
                except Exception:
                    self._log.exception("Could not save the mosaic of a time point at shutdown.")
            self._shut_down = True
        self._save_executor.shutdown(wait=False)  # takes no more
        if not self._wait_for_saves():
            self._log.warning("A save of the mosaic view does not get on: closing without it and those behind it.")
            for save in self._saves_queued:
                save.cancel()
            self._saves_queued = []  # not waited for again
        # Saves that were expected and will not be made now: their folders' .done files stop waiting. A folder
        # whose view should have been saved gets none.
        with self._pending_saves_lock:
            unsaved = list(self._pending_saves.values())
        for pending in unsaved:
            # Not of the one that is stuck in its folder: it is still at work there, and the .done goes on waiting.
            pending.give_up_unless_writing()

    def closeEvent(self, event):  # noqa: N802 (Qt naming)
        self.shutdown()
        super().closeEvent(event)

    def resetView(self):
        self.viewer.reset_view()

    def get_screenshot(self):
        """Return RGB screenshot of the current view."""
        try:
            if self.isVisible():
                self._sync_display()  # tiles that are still waiting for the next redraw
            return self.viewer.screenshot(canvas_only=True)
        except Exception as e:
            self._log.warning(f"Screenshot failed: {e}")
            return None

    def activate(self):
        self.viewer.window.activate()
