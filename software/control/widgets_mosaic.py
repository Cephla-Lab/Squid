"""Unified mosaic/plate view widget.

Replaces NapariMosaicDisplayWidget and NapariPlateViewWidget with a single
widget that supports two display modes sharing one canvas per channel.
"""

import enum
import math
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from typing import List, Optional, Tuple

import numpy as np
import tifffile
import yaml

from qtpy.QtCore import Signal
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
from control.core.mosaic_utils import downsample_tile, format_well_id, parse_well_id, resample_tile_to_pixel_size
from control.utils import ensure_directory_exists, serialize_for_yaml
from control.utils_channel import extract_wavelength_from_config_name
import squid.logging

PLATE_VIEW_MIN_VISIBLE_PIXELS = 50
PLATE_VIEW_MAX_ZOOM_FACTOR = 50.0
PLATE_BOUNDARIES_LAYER = "_plate_boundaries"
MANUAL_ROI_LAYER = "Manual ROI"
NON_IMAGE_LAYERS = (PLATE_BOUNDARIES_LAYER, MANUAL_ROI_LAYER)
# Spare canvas allocated past each side the mosaic just grew on, as a fraction of its new size.
CANVAS_GROWTH_HEADROOM = 0.5
# Same cache/ YAML pattern other widget state uses (see e.g. cache/multipoint_widget_config.yaml).
LAST_VIEW_MODE_CACHE = "cache/last_view_mode.yaml"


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


def blit_tiles_to_canvas(
    canvas: np.ndarray,
    tiles: List[Tuple[np.ndarray, int, int]],
    combine: str = "replace",
) -> None:
    """Blit tiles into canvas at given positions. Clips both negative and
    out-of-bounds offsets so a misplaced tile is dropped, never wrapped via
    NumPy negative slicing. ``combine`` is "replace" (assign) or "max" (keep the
    per-pixel maximum of canvas and tile)."""
    if combine not in ("replace", "max"):
        raise ValueError(f"Invalid combine mode: {combine!r}. Expected 'replace' or 'max'.")
    canvas_h, canvas_w = canvas.shape[:2]
    for tile, y_px, x_px in tiles:
        tile_h, tile_w = tile.shape[:2]
        dst_y_start = max(y_px, 0)
        dst_x_start = max(x_px, 0)
        dst_y_end = min(y_px + tile_h, canvas_h)
        dst_x_end = min(x_px + tile_w, canvas_w)
        if dst_y_start >= dst_y_end or dst_x_start >= dst_x_end:
            continue
        src_y_start = max(-y_px, 0)
        src_x_start = max(-x_px, 0)
        src_y_end = src_y_start + (dst_y_end - dst_y_start)
        src_x_end = src_x_start + (dst_x_end - dst_x_start)
        src = tile[src_y_start:src_y_end, src_x_start:src_x_end]
        dst = canvas[dst_y_start:dst_y_end, dst_x_start:dst_x_end]
        if combine == "max":
            np.maximum(dst, src, out=dst)
        else:
            dst[...] = src


def _draw_large_image_tiles_once():
    """Stop napari drawing every tile of a larger-than-texture image twice.

    napari's TiledImageNode holds its tiles both as scene children and as sub-visuals, so
    each tile is drawn once by the scene and once more by the node itself. That goes
    unnoticed on the bottom visible layer, but any layer blended additively over another
    comes out at double brightness: a brightfield plate turns solid white as soon as the
    plate-boundaries layer is shown under it, and so does every channel after the first
    in a multi-channel mosaic. The scene's own pass is the one that is kept.
    """
    try:
        from napari._vispy.layers.tiled_image import TiledImageNode
    except ImportError:  # other napari versions draw large images differently
        return
    TiledImageNode.draw = lambda self: None


def _let_large_image_layers_be_removed():
    """Let a larger-than-texture image layer be removed, or shrunk back to a plain image.

    napari's TiledImageNode rebuilds its tiles whenever their number changes, and the new
    tiles never receive the filters (the viewbox clipper) that were attached to the node
    earlier. When the node later leaves the scene, vispy detaches that clipper from every
    current tile and raises "list.remove(x): x not in list" for the tiles that never had
    it. The exception lands halfway through the scene-graph update, so the layer stays in
    napari's layer list without a working visual, and from then on the layer list raises
    "'NoneType' object has no attribute 'height'" on every repaint. Detaching only from the
    tiles that hold the filter lets the removal finish.
    """
    try:
        from napari._vispy.layers.tiled_image import TiledImageNode
    except ImportError:  # other napari versions draw large images differently
        return

    def detach(self, filt, view=None):
        for tile in self._subvisuals:
            if filt in tile._filters:
                tile.detach(filt, tile)

    TiledImageNode.detach = detach


_draw_large_image_tiles_once()
_let_large_image_layers_be_removed()


class UnifiedMosaicWidget(QWidget):
    """Single widget for mosaic and plate view display.

    Replaces NapariMosaicDisplayWidget and NapariPlateViewWidget.
    One canvas per channel, two display modes.

    Mosaic mode places tiles at stage coordinates with physical spacing.
    Plate mode places tiles in a compact grid with well boundary lines.
    Toggling between modes clears the canvas; new tiles fill in at new positions.
    Napari layers use scale=(um, um) so world coordinates are in micrometers.
    """

    signal_coordinates_clicked = Signal(float, float)  # x_mm, y_mm (mosaic mode)
    signal_well_fov_clicked = Signal(str, int)  # well_id, fov_index (plate mode)
    signal_clear_viewer = Signal()
    signal_view_saved = Signal(str)  # target dir, once its save is done (or failed); from the save executor's thread
    signal_layers_initialized = Signal()
    signal_shape_drawn = Signal(list)
    signal_mode_changed = Signal(object)  # DisplayMode

    def __init__(self, objectiveStore, camera, contrastManager, parent=None):
        super().__init__(parent)
        self._log = squid.logging.get_logger(self.__class__.__name__)
        self.objectiveStore = objectiveStore
        self.camera = camera
        self.contrastManager = contrastManager

        self.mode = _load_last_view_mode()
        self.layers_initialized = False
        self._pending_refresh = False  # a redraw was skipped while hidden; see _refresh_or_defer
        self._pending_view_reset = False  # a canvas (re)allocation's view reset was skipped while hidden
        self.mosaic_dtype = None
        self.viewer_pixel_size_mm = None

        # Plate View only: cached after the first plate tile so its hot-path doesn't
        # repeat objective/camera lookups. Full View renders at the exact target pixel
        # size and does not read these (see updateTile's MOSAIC branch).
        self._pixel_size_um: float = 0.0
        self._downsample_factor: int = 1

        self.viewer_extents = None  # [min_y, max_y, min_x, max_x] in mm
        self.top_left_coordinate = None  # [y_mm, x_mm] of canvas origin
        self._canvas_backing = {}  # layer name -> (backing array, top, left) of the canvas window

        self.num_rows = 0
        self.num_cols = 0
        self.well_slot_shape: Tuple[int, int] = (0, 0)
        self.fov_grid_shape: Tuple[int, int] = (1, 1)
        # Well coverage from the most recent setPlateLayout. Used to detect when
        # a new acquisition scans a different set of wells, in which case the
        # plate canvas is wiped so old tiles don't linger at the wrong slots.
        self._plate_well_ids: frozenset = frozenset()
        # Per-well origin map (well_id → (x_mm, y_mm)) captured from incoming
        # MosaicTileUpdates so per-well saves can record stage coords for each well.
        self._plate_well_origins_mm: dict = {}

        # Save state. Saves go through a single worker thread so multi-GB writes
        # never block the GUI. Acquisition path is set at acquisition start.
        self._save_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="UnifiedMosaicSave")
        self._acquisition_save_dir: Optional[str] = None

        self.shapes_mm: list = []
        self.shape_layer = None
        self.is_drawing_shape = False

        self.min_zoom = 0.1
        self.max_zoom = None
        self._clamping_zoom = False

        self.viewer = napari.Viewer(show=False)
        if sys.platform == "darwin":
            self.viewer.window.main_menu.setNativeMenuBar(False)
        self.viewer.window.main_menu.hide()

        canvas_widget = self.viewer.window._qt_viewer.canvas.native
        canvas_widget.wheelEvent = self._custom_wheel_event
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

        self.save_button = QPushButton("Save View")
        self.save_button.clicked.connect(self._on_save_clicked)
        button_layout.addWidget(self.save_button)

        layout.addLayout(button_layout)
        self.setLayout(layout)

    # --- Plate layout setup ---

    def setPlateLayout(self, plate_view_init):
        """Configure plate layout for plate mode. Called at the start of every
        plate-based acquisition with a ``PlateViewInit`` payload.

        Existing channel canvases are wiped whenever any of the following
        changed vs. the previous run: slot dimensions, well coverage, or the
        per-well FOV grid shape. The last is needed because two scans with
        the same total extent but a different grid (e.g. 2×3 vs 3×2) place
        FOV centers at different slot pixels, so old tiles can leave residue
        outside the new tile footprints.
        """
        old_fov_grid_shape = self.fov_grid_shape
        self.num_rows = plate_view_init.num_rows
        self.num_cols = plate_view_init.num_cols
        self.well_slot_shape = tuple(plate_view_init.well_slot_shape)
        self.fov_grid_shape = tuple(plate_view_init.fov_grid_shape) if plate_view_init.fov_grid_shape else (1, 1)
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

        if plate_height <= 0 or plate_width <= 0:
            return
        target_dims = (plate_height, plate_width)
        new_well_ids = frozenset(plate_view_init.well_ids) if plate_view_init.well_ids else frozenset()
        coverage_changed = new_well_ids != self._plate_well_ids
        grid_changed = self.fov_grid_shape != old_fov_grid_shape
        self._plate_well_ids = new_well_ids
        canvas_changed = False
        for layer in self._image_layers():
            dims_changed = layer.data.shape[:2] != target_dims
            if dims_changed or coverage_changed or grid_changed:
                layer.data = np.zeros(target_dims + layer.data.shape[2:], dtype=layer.data.dtype)
                canvas_changed = True
        # Boundaries depend on slot dims — drop so they get redrawn on the next tile.
        if PLATE_BOUNDARIES_LAYER in self.viewer.layers:
            self.viewer.layers.remove(self.viewer.layers[PLATE_BOUNDARIES_LAYER])
        if canvas_changed and self.mode == DisplayMode.PLATE:
            self._reset_view_or_defer(self._fit_view_to_plate)

    def _image_layers(self):
        """Iterate napari image layers, skipping shape/boundary overlays."""
        return [lyr for lyr in self.viewer.layers if lyr.name not in NON_IMAGE_LAYERS and hasattr(lyr, "data")]

    def _refresh_or_defer(self, gl_call):
        """Run a GL-touching call now, or once the tab is next shown.

        Painting this napari/vispy canvas while its tab is hidden fails on PyQt6: the
        hidden QOpenGLWidget has no valid framebuffer, which corrupts the shared GL
        program and cascades into "Cannot SIZE object N" on later frames. Tile data is
        written to the layers regardless (so saves stay correct); only the redraw waits
        for showEvent, which replays every kind of deferred redraw at once.
        """
        if self.isVisible():
            gl_call()
        else:
            self._pending_refresh = True

    def _reapply_colormaps(self):
        """Push each layer's colormap to its vispy node again.

        Once a canvas outgrows the GPU's maximum texture size, napari draws it with a
        tiled node whose tiles come up in vispy's default colormap (viridis), although
        the layer still says e.g. gray. Re-sending the colormap corrects the tiles.
        """
        for lyr in self._image_layers():
            if not getattr(lyr, "rgb", False):
                lyr.events.colormap()

    def _reset_view_or_defer(self, reset_call):
        """Reset the camera now, or once the tab is next shown.

        Only a canvas (re)allocation resets the view; ordinary tile redraws keep the user's pan/zoom, so
        showEvent resets the view only when one of these was deferred, not after every deferred redraw.
        """
        if self.isVisible():
            reset_call()
        else:
            self._pending_refresh = True
            self._pending_view_reset = True

    def showEvent(self, event):
        super().showEvent(event)
        if self._pending_refresh:
            self._pending_refresh = False
            self._reapply_colormaps()
            for lyr in self._image_layers():
                lyr.refresh()
            if self.mode == DisplayMode.PLATE:
                self._draw_plate_boundaries()
        if self._pending_view_reset:
            self._pending_view_reset = False
            if self.mode == DisplayMode.PLATE:
                self._fit_view_to_plate()  # not resetView(): bypasses the plate zoom clamp
            else:
                self.resetView()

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
        if self.shape_layer is not None:
            try:
                self.viewer.layers.remove(self.shape_layer)
            except Exception:
                pass
            self.shape_layer = None
            self.is_drawing_shape = False
            self.signal_shape_drawn.emit([])

    # --- Mode toggle ---

    def _sync_mode_buttons(self):
        """Reflect ``self.mode`` in the segmented button group's checked state."""
        self.full_view_button.setChecked(self.mode == DisplayMode.MOSAIC)
        self.plate_view_button.setChecked(self.mode == DisplayMode.PLATE)

    def maybe_switch_to_full_view(self, scan_label: str = "") -> None:
        """If currently in Plate View, prompt the user to switch to Full View
        and clear the canvas. Intended for acquisitions that don't produce a
        plate layout (everything except Select Wells).

        No-op when the widget is already in Full View. If the user declines,
        Plate View stays as-is and won't update during this acquisition — see
        the dialog body for the wording shown to the user.
        """
        if self.mode != DisplayMode.PLATE:
            return
        label_suffix = f" ('{scan_label}')" if scan_label else ""
        reply = QMessageBox.question(
            self,
            "Switch to Full View?",
            (
                f"Plate View only updates for Select Wells acquisitions. "
                f"This acquisition{label_suffix} won't be shown in Plate View.\n\n"
                "Switch to Full View now and clear the current canvas?\n"
                "(Choose No to keep the existing Plate View; it will not update.)"
            ),
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.Yes,
        )
        if reply != QMessageBox.Yes:
            return
        self.mode = DisplayMode.MOSAIC
        _save_last_view_mode(self.mode)
        self._sync_mode_buttons()
        self._clear_shape()
        self.clearAllLayers()
        self.signal_mode_changed.emit(self.mode)

    def _switch_mode(self, target: DisplayMode):
        """Set the active display mode in response to a segmented-button click.
        Clears the canvas and ROI shapes — confirms with the user first when
        there's something on screen to lose. If the user declines, the
        button checked-state is reverted to match ``self.mode`` (the
        QButtonGroup pre-emptively flipped it on click).
        """
        if self.mode == target:
            self._sync_mode_buttons()
            return
        target_label = DISPLAY_MODE_LABELS[target]
        if self.layers_initialized:
            reply = QMessageBox.question(
                self,
                f"Switch to {target_label}",
                f"Switching to {target_label} clears the current view. Continue?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if reply != QMessageBox.Yes:
                self._sync_mode_buttons()
                return

        self.mode = target
        _save_last_view_mode(self.mode)
        self._sync_mode_buttons()
        # ROI shapes are stage-coord-based and only meaningful in MOSAIC mode.
        self._clear_shape()
        self.clearAllLayers()
        self.signal_mode_changed.emit(self.mode)

    # --- Tile ingestion ---

    def updateTile(self, update):
        """Receive a new FOV image, downsample, and display.

        ``update`` is a ``MosaicTileUpdate`` (control.core.multi_point_utils).
        Single-arg signature so the widget receives a ``Signal(object)`` payload.
        Position is computed inline for the active mode only.
        """
        image = update.image
        x_mm = update.x_mm
        y_mm = update.y_mm
        channel_name = update.channel_name
        # The first z-plane of a FOV always replaces, so a new timepoint starts fresh.
        combine = (
            "max"
            if control._def.MOSAIC_Z_PROJECTION is control._def.ZProjectionMode.MIP and update.z_index > 0
            else "replace"
        )

        # Pixel size drives every tile coordinate on the canvas, so all tiles
        # on one canvas must agree on it. The two modes reach that agreement
        # differently (see each branch).
        target_pixel_size_um = float(control._def.MOSAIC_VIEW_TARGET_PIXEL_SIZE_UM)
        live_pixel_size_um = self.objectiveStore.get_pixel_size_factor() * self.camera.get_pixel_size_binned_um()

        if self.mode == DisplayMode.MOSAIC:
            # Full View renders every tile at EXACTLY the target pixel size, so tiles
            # from any magnification share one grid and coexist. Only a change to the
            # target itself (Preferences) forces a clear — objective/binning never do.
            if self.layers_initialized and not math.isclose(self.viewer_pixel_size_mm, target_pixel_size_um / 1000):
                self._log.info("Mosaic target pixel size changed; clearing canvas.")
                self.clearAllLayers()
            image = resample_tile_to_pixel_size(image, live_pixel_size_um, target_pixel_size_um)
            image_pixel_size_mm = target_pixel_size_um / 1000
        else:
            # Plate View keeps the integer-factor downsample: the slot geometry in
            # multi_point_worker._emit_plate_layout is sized to match int(round(target/source)),
            # so the rendered effective pixel size must use the same integer factor.
            live_downsample = max(1, int(round(target_pixel_size_um / live_pixel_size_um)))
            if self._pixel_size_um > 0.0 and (
                not math.isclose(live_pixel_size_um, self._pixel_size_um) or live_downsample != self._downsample_factor
            ):
                self._log.info("Pixel size changed since last tile; clearing canvas to keep tile positions consistent.")
                self.clearAllLayers()
            if self._pixel_size_um == 0.0:
                self._pixel_size_um = live_pixel_size_um
                self._downsample_factor = live_downsample
            image = downsample_tile(image, self._pixel_size_um, target_pixel_size_um)
            image_pixel_size_mm = (self._pixel_size_um * self._downsample_factor) / 1000

        tl_x_mm = x_mm - (image.shape[1] * image_pixel_size_mm) / 2
        tl_y_mm = y_mm - (image.shape[0] * image_pixel_size_mm) / 2

        if not self.layers_initialized:
            self.layers_initialized = True
            self.viewer_pixel_size_mm = image_pixel_size_mm
            self.mosaic_dtype = image.dtype
            self.signal_layers_initialized.emit()
            self.viewer_extents = [
                tl_y_mm,
                tl_y_mm + image.shape[0] * image_pixel_size_mm,
                tl_x_mm,
                tl_x_mm + image.shape[1] * image_pixel_size_mm,
            ]
            self.top_left_coordinate = [tl_y_mm, tl_x_mm]
            # Manual ROI survives clearAllLayers but its pixel-coord data is
            # stale relative to the freshly-initialized coordinate system.
            self._update_shape_layer_position()
        else:
            image = self._convert_image_dtype(image, self.mosaic_dtype)

        if channel_name not in self.viewer.layers:
            self._create_channel_layer(channel_name, image)

        if self.mode == DisplayMode.MOSAIC:
            prev_top_left = self.top_left_coordinate.copy()
            self.viewer_extents[0] = min(self.viewer_extents[0], tl_y_mm)
            self.viewer_extents[1] = max(self.viewer_extents[1], tl_y_mm + image.shape[0] * self.viewer_pixel_size_mm)
            self.viewer_extents[2] = min(self.viewer_extents[2], tl_x_mm)
            self.viewer_extents[3] = max(self.viewer_extents[3], tl_x_mm + image.shape[1] * self.viewer_pixel_size_mm)
            self.top_left_coordinate = [self.viewer_extents[0], self.viewer_extents[2]]
            self._update_mosaic_layer(self.viewer.layers[channel_name], image, tl_x_mm, tl_y_mm, prev_top_left, combine)
        else:
            # well_origin_mm is None when the source acquisition isn't a plate
            # scan (anything other than Select Wells). We can't position the
            # tile in plate-grid space without an origin, so skip the blit
            # entirely — the user was already warned via the prompt at
            # acquisition start that Plate View won't update.
            if update.well_origin_mm is None:
                return
            slot_h, slot_w = self.well_slot_shape
            origin_x, origin_y = update.well_origin_mm
            # First-tile-of-well sets the origin; identical writes from later tiles are noise.
            self._plate_well_origins_mm.setdefault(update.well_id, (origin_x, origin_y))
            fov_offset_x = int(round((tl_x_mm - origin_x) / self.viewer_pixel_size_mm))
            fov_offset_y = int(round((tl_y_mm - origin_y) / self.viewer_pixel_size_mm))
            y_px = update.well_row * slot_h + fov_offset_y
            x_px = update.well_col * slot_w + fov_offset_x

            layer = self.viewer.layers[channel_name]
            blit_tiles_to_canvas(layer.data, [(image, y_px, x_px)], combine)
            self._refresh_or_defer(layer.refresh)
            self._refresh_or_defer(self._draw_plate_boundaries)
            # The fit-the-whole-plate camera reset only fires when the canvas
            # is (re)allocated — in setPlateLayout when slot dims/coverage
            # change and in _create_channel_layer when a layer is created.
            # That way the user keeps any pan/zoom they've made during the run.

        # Contrast is per-monochrome-channel; RGB layers display the colour
        # image directly and don't go through the channel ContrastManager.
        # Skip the no-op-guarded update for them.
        if image.ndim != 3 or image.shape[2] != 3:
            new_limits = self.contrastManager.get_scaled_limits(channel_name, self.mosaic_dtype)
            layer = self.viewer.layers[channel_name]
            if tuple(layer.contrast_limits) != tuple(new_limits):
                layer.contrast_limits = new_limits

    def _update_mosaic_layer(self, layer, image, tl_x_mm, tl_y_mm, prev_top_left, combine="replace"):
        """Place tile on the mosaic canvas, expanding and shifting if extents grew."""
        mosaic_height = int(math.ceil((self.viewer_extents[1] - self.viewer_extents[0]) / self.viewer_pixel_size_mm))
        mosaic_width = int(math.ceil((self.viewer_extents[3] - self.viewer_extents[2]) / self.viewer_pixel_size_mm))

        if layer.data.shape[:2] != (mosaic_height, mosaic_width):
            y_offset = int(math.floor((prev_top_left[0] - self.top_left_coordinate[0]) / self.viewer_pixel_size_mm))
            x_offset = int(math.floor((prev_top_left[1] - self.top_left_coordinate[1]) / self.viewer_pixel_size_mm))
            for lyr in self._image_layers():
                lyr.data = self._grow_canvas(lyr, mosaic_height, mosaic_width, y_offset, x_offset)
            self._refresh_or_defer(self._reapply_colormaps)
            # Keep ROI vertices anchored to their stage-coordinate positions after the shift.
            self._update_shape_layer_position()
            self._reset_view_or_defer(self.resetView)

        y_pos = int(math.floor((tl_y_mm - self.top_left_coordinate[0]) / self.viewer_pixel_size_mm))
        x_pos = int(math.floor((tl_x_mm - self.top_left_coordinate[1]) / self.viewer_pixel_size_mm))
        blit_tiles_to_canvas(layer.data, [(image, y_pos, x_pos)], combine)
        self._refresh_or_defer(layer.refresh)

    def _grow_canvas(self, lyr, height, width, y_offset, x_offset):
        """Return the layer's canvas enlarged to (height, width), old content at (y_offset, x_offset).

        The canvas is a window onto a larger backing array. While the window still
        fits, growing it copies nothing. Reallocating and copying on every growth
        (once per scan row) stalls the GUI for about a second on a multi-well
        mosaic. The spare room is zero pages the OS only commits once written.
        """
        old = lyr.data
        old_h, old_w = old.shape[:2]
        backing, top, left = self._canvas_backing.get(lyr.name, (None, 0, 0))
        if backing is None or old.base is not backing:
            backing, top, left = old, 0, 0  # canvas set elsewhere: no spare room around it
        new_top, new_left = top - y_offset, left - x_offset
        if (
            new_top < 0
            or new_left < 0
            or new_top + height > backing.shape[0]
            or new_left + width > backing.shape[1]
        ):
            # Spare room only on the sides that just grew: a scan keeps going the same way.
            pad_top = int(height * CANVAS_GROWTH_HEADROOM) if y_offset > 0 else 0
            pad_bottom = int(height * CANVAS_GROWTH_HEADROOM) if height - y_offset > old_h else 0
            pad_left = int(width * CANVAS_GROWTH_HEADROOM) if x_offset > 0 else 0
            pad_right = int(width * CANVAS_GROWTH_HEADROOM) if width - x_offset > old_w else 0
            # Preserve trailing dims (RGB layers carry shape (H, W, 3)).
            new_shape = (pad_top + height + pad_bottom, pad_left + width + pad_right) + old.shape[2:]
            backing = np.zeros(new_shape, dtype=old.dtype)
            new_top, new_left = pad_top, pad_left
            y_end = min(y_offset + old_h, height)
            x_end = min(x_offset + old_w, width)
            backing[new_top + y_offset : new_top + y_end, new_left + x_offset : new_left + x_end] = old[
                : y_end - y_offset, : x_end - x_offset
            ]
        self._canvas_backing[lyr.name] = (backing, new_top, new_left)
        return backing[new_top : new_top + height, new_left : new_left + width]

    def _create_channel_layer(self, channel_name, reference_image):
        """Create a new napari image layer for a channel.

        In plate mode the canvas is pre-allocated to the full plate dimensions
        — known up front from setPlateLayout — so no per-tile resizing is needed.
        Mosaic mode starts at one tile and grows as canvas extents expand.

        RGB tiles (e.g. from MultiPointWorker.construct_rgb_image) get a
        ``(H, W, 3)`` canvas and ``rgb=True`` on the napari layer so it renders
        the colour image directly instead of running a colormap over channel-0.
        """
        is_rgb = reference_image.ndim == 3 and reference_image.shape[2] == 3
        if self.mode == DisplayMode.PLATE and self.num_rows > 0 and self.num_cols > 0:
            slot_h, slot_w = self.well_slot_shape
            shape = (self.num_rows * slot_h, self.num_cols * slot_w)
            if is_rgb:
                shape = shape + (3,)
            initial_data = np.zeros(shape, dtype=reference_image.dtype)
        else:
            initial_data = np.zeros_like(reference_image)

        scale_um = self.viewer_pixel_size_mm * 1000
        layer_kwargs = dict(name=channel_name, visible=True, scale=(scale_um, scale_um))
        if is_rgb:
            layer = self.viewer.add_image(initial_data, rgb=True, **layer_kwargs)
        else:
            wavelength = extract_wavelength_from_config_name(channel_name)
            channel_info = CHANNEL_COLORS_MAP.get(wavelength, {"hex": 0xFFFFFF, "name": "gray"})
            if channel_info["name"] in AVAILABLE_COLORMAPS:
                color = AVAILABLE_COLORMAPS[channel_info["name"]]
            else:
                color = self._generate_colormap(channel_info)
            layer = self.viewer.add_image(initial_data, colormap=color, blending="additive", **layer_kwargs)
            layer.events.contrast_limits.connect(self._on_contrast_change)
        layer.mouse_double_click_callbacks.append(self._on_double_click)
        # Fit the view when the first plate-sized canvas is created so the user
        # immediately sees the full plate; subsequent tiles preserve any
        # pan/zoom they've made since.
        if self.mode == DisplayMode.PLATE and self.num_rows > 0 and self.num_cols > 0:
            self._reset_view_or_defer(self._fit_view_to_plate)

    def _convert_image_dtype(self, image, target_dtype):
        """Convert image to target dtype with range scaling."""
        if image.dtype == target_dtype:
            return image
        if np.issubdtype(image.dtype, np.integer):
            info = np.iinfo(image.dtype)
            in_min, in_max = info.min, info.max
        else:
            in_min, in_max = float(np.min(image)), float(np.max(image))
        if np.issubdtype(target_dtype, np.integer):
            info = np.iinfo(target_dtype)
            out_min, out_max = info.min, info.max
        else:
            out_min, out_max = 0.0, 1.0
        normalized = (image.astype(np.float32) - in_min) / max(in_max - in_min, 1)
        scaled = normalized * (out_max - out_min) + out_min
        return scaled.astype(target_dtype)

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
        if coords is None:
            return
        y, x = int(coords[-2]), int(coords[-1])

        if self.mode == DisplayMode.MOSAIC:
            if self.viewer_pixel_size_mm and self.top_left_coordinate:
                x_mm = self.top_left_coordinate[1] + x * self.viewer_pixel_size_mm
                y_mm = self.top_left_coordinate[0] + y * self.viewer_pixel_size_mm
                self.signal_coordinates_clicked.emit(x_mm, y_mm)
            return

        if self.well_slot_shape[0] == 0 or self.well_slot_shape[1] == 0:
            return
        well_row = y // self.well_slot_shape[0]
        well_col = x // self.well_slot_shape[1]
        if well_row < 0 or well_row >= self.num_rows or well_col < 0 or well_col >= self.num_cols:
            return
        well_id = format_well_id(well_row, well_col)
        y_in_well = y % self.well_slot_shape[0]
        x_in_well = x % self.well_slot_shape[1]
        fov_ny, fov_nx = self.fov_grid_shape
        if fov_ny > 0 and fov_nx > 0:
            fov_height = self.well_slot_shape[0] // fov_ny
            fov_width = self.well_slot_shape[1] // fov_nx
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
        self.contrastManager.update_limits(layer.name, min_val, max_val)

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

    def _draw_plate_boundaries(self):
        """Draw grid lines at well boundaries (plate mode only). Drawn once."""
        if self.num_rows == 0 or self.num_cols == 0:
            return
        if self.well_slot_shape[0] == 0 or self.well_slot_shape[1] == 0:
            return
        if PLATE_BOUNDARIES_LAYER in self.viewer.layers:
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
        # Image layers carry scale=(um, um) so their world coords are µm. The
        # boundary lines were generated in canvas-pixel coordinates — match the
        # image-layer scale so they align in world space.
        scale_um = (self.viewer_pixel_size_mm or 0.0) * 1000
        self.viewer.add_shapes(
            lines,
            shape_type="line",
            edge_color="white",
            edge_width=2,
            name=PLATE_BOUNDARIES_LAYER,
            scale=(scale_um, scale_um) if scale_um else (1, 1),
        )
        boundaries = self.viewer.layers[PLATE_BOUNDARIES_LAYER]
        boundaries.mouse_pan = False
        boundaries.mouse_zoom = False
        self.viewer.layers.move(len(self.viewer.layers) - 1, 0)
        for layer in reversed(self.viewer.layers):
            if layer.name != PLATE_BOUNDARIES_LAYER:
                self.viewer.layers.selection.active = layer
                break

    def clearAllLayers(self):
        """Clear all layers and reset state. Preserves the Manual ROI layer."""
        for layer in [lyr for lyr in self.viewer.layers if lyr.name != MANUAL_ROI_LAYER]:
            self.viewer.layers.remove(layer)
        self.viewer_extents = None
        self.top_left_coordinate = None
        self.layers_initialized = False
        self.mosaic_dtype = None
        self._canvas_backing.clear()
        self._pixel_size_um = 0.0
        self._downsample_factor = 1
        self._plate_well_origins_mm.clear()
        self.signal_clear_viewer.emit()

    # --- Save (downsampled view) ---

    def set_acquisition_save_target(self, experiment_path: Optional[str]) -> None:
        """Called from gui_hcs at acquisition start with the run's output dir.
        Cleared (None) on acquisitions without a known path."""
        self._acquisition_save_dir = experiment_path

    def save_for_timepoint(self, time_point: int) -> None:
        """Save the canvas under the worker's per-timepoint folder. The
        canvas is left intact: subsequent timepoints overwrite the same
        positions, and the final view stays on screen after acquisition."""
        if not (control._def.SAVE_DOWNSAMPLED_OVERVIEW or control._def.SAVE_DOWNSAMPLED_WELL_IMAGES):
            return
        if not self.layers_initialized:
            return
        if not self._acquisition_save_dir:
            self._log.warning("Per-timepoint save requested but no acquisition save dir is set; skipping.")
            return
        timepoint_dir = os.path.join(self._acquisition_save_dir, f"{time_point:0{FILE_ID_PADDING}}")
        self._dispatch_save(os.path.join(timepoint_dir, "mosaic_view"))

    def _on_save_clicked(self) -> None:
        """Manual Save View button: always prompt for a save directory.
        Honors SAVE_DOWNSAMPLED_OVERVIEW / SAVE_DOWNSAMPLED_WELL_IMAGES so the
        Preferences checkboxes drive both auto and manual paths."""
        if not self.layers_initialized:
            QMessageBox.information(self, "Nothing to save", "No tiles have been received yet.")
            return
        if not (control._def.SAVE_DOWNSAMPLED_OVERVIEW or control._def.SAVE_DOWNSAMPLED_WELL_IMAGES):
            QMessageBox.information(
                self,
                "Nothing to save",
                "Both overview and per-well saves are disabled in Preferences → Views.",
            )
            return
        picked = QFileDialog.getExistingDirectory(self, "Choose save directory")
        if not picked:
            return
        target_dir = os.path.join(picked, f"mosaic_view_{int(time.time())}")
        self._dispatch_save(target_dir)

    def _dispatch_save(self, target_dir: str) -> None:
        """Snapshot the current canvases + metadata on the GUI thread, then hand
        off the actual disk writes to the save executor."""
        snapshot = self._snapshot_for_save()
        if snapshot is None:
            return
        self._log.info(f"Dispatching mosaic-view save → {target_dir}")
        self._save_executor.submit(self._write_save_snapshot, target_dir, snapshot)

    def _snapshot_for_save(self) -> Optional[dict]:
        """Bundle everything the worker thread needs. Copies the layer arrays
        so subsequent acquisition tiles don't race with the writer."""
        resolution_um = self.viewer_pixel_size_mm * 1000 if self.viewer_pixel_size_mm else None
        if resolution_um is None:
            self._log.warning("Save skipped: viewer_pixel_size_mm is unset.")
            return None
        channels = []
        for layer in self._image_layers():
            if layer.data.ndim == 3 and layer.data.shape[2] == 3:
                # Defer RGB save support — see plan R7.
                self._log.warning(f"Skipping RGB layer '{layer.name}' from save (not supported yet).")
                continue
            channels.append((layer.name, np.array(layer.data, copy=True)))
        if not channels:
            self._log.warning("Save skipped: no monochrome image layers present.")
            return None
        snapshot = {
            "mode": self.mode.value,
            "resolution_um": resolution_um,
            "channels": channels,
            "saved_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            # Capture the flag values now so toggling them between snapshot and
            # write doesn't leave the sidecar describing one thing and the
            # actual files describing another.
            "save_overview": bool(control._def.SAVE_DOWNSAMPLED_OVERVIEW),
            "save_per_well": bool(control._def.SAVE_DOWNSAMPLED_WELL_IMAGES),
        }
        if self.mode == DisplayMode.PLATE:
            snapshot["plate"] = {
                "num_rows": self.num_rows,
                "num_cols": self.num_cols,
                "well_slot_shape_px": list(self.well_slot_shape),
                "fov_grid_shape": list(self.fov_grid_shape),
                "well_ids": sorted(self._plate_well_ids),
                "well_origins_mm": {k: list(v) for k, v in self._plate_well_origins_mm.items()},
            }
        else:
            snapshot["full"] = {
                "top_left_mm": list(self.top_left_coordinate) if self.top_left_coordinate else None,
                "extents_mm": list(self.viewer_extents) if self.viewer_extents else None,
            }
        return snapshot

    def _write_save_snapshot(self, target_dir: str, snapshot: dict) -> None:
        """Worker-thread entrypoint. Writes whichever outputs are enabled by
        SAVE_DOWNSAMPLED_OVERVIEW / SAVE_DOWNSAMPLED_WELL_IMAGES. Always writes
        the JSON sidecar so consumers know what (if anything) was produced."""
        try:
            ensure_directory_exists(target_dir)
            mode = snapshot["mode"]
            resolution_um = snapshot["resolution_um"]
            res_tag = f"{int(round(resolution_um))}um"
            channels = snapshot["channels"]
            channel_names = [name for name, _ in channels]
            sidecar = {k: v for k, v in snapshot.items() if k != "channels"}
            sidecar["channel_names"] = channel_names

            save_overview = snapshot["save_overview"]
            save_per_well = snapshot["save_per_well"] and mode == DisplayMode.PLATE.value

            if save_overview:
                stack = np.stack([data for _, data in channels], axis=0)  # (C, H, W)
                whole_path = os.path.join(target_dir, f"mosaic_{mode}_{res_tag}.ome.tiff")
                # Written under another name and renamed when complete, so the gallery never opens half a file.
                partial_path = whole_path + ".part"
                tifffile.imwrite(
                    partial_path,
                    stack,
                    photometric="minisblack",
                    metadata={
                        "axes": "CYX",
                        "PhysicalSizeX": resolution_um,
                        "PhysicalSizeXUnit": "µm",
                        "PhysicalSizeY": resolution_um,
                        "PhysicalSizeYUnit": "µm",
                        "Channel": {"Name": channel_names},
                    },
                    bigtiff=stack.nbytes > 2_000_000_000,
                )
                os.replace(partial_path, whole_path)
                sidecar["whole_view_file"] = os.path.basename(whole_path)
                self._log.info(f"Saved whole view: {whole_path} ({stack.shape}, {stack.nbytes/1e6:.1f} MB)")

            if save_per_well:
                self._write_per_well_tiffs(target_dir, snapshot, res_tag)
                sidecar["per_well_dir"] = "wells"

            with open(os.path.join(target_dir, f"mosaic_{mode}_{res_tag}.yaml"), "w") as f:
                yaml.safe_dump(serialize_for_yaml(sidecar), f, sort_keys=False)
        except Exception:
            self._log.exception(f"Mosaic-view save failed for {target_dir}")
        finally:
            self.signal_view_saved.emit(target_dir)

    def _write_per_well_tiffs(self, target_dir: str, snapshot: dict, res_tag: str) -> None:
        """Plate-mode helper: crop each well's slot from the channel stack and
        write one multi-channel TIFF per well."""
        plate = snapshot.get("plate") or {}
        slot_h, slot_w = plate.get("well_slot_shape_px", (0, 0))
        if slot_h == 0 or slot_w == 0:
            return
        wells_dir = os.path.join(target_dir, "wells")
        ensure_directory_exists(wells_dir)
        for well_id in plate.get("well_ids", []):
            try:
                row, col = parse_well_id(well_id)
            except (ValueError, TypeError):
                self._log.warning(f"Skipping per-well save for unparseable well_id '{well_id}'")
                continue
            crops = []
            for _, data in snapshot["channels"]:
                y_start = row * slot_h
                x_start = col * slot_w
                crop = data[y_start : y_start + slot_h, x_start : x_start + slot_w]
                if crop.size == 0:
                    crop = None
                    break
                crops.append(crop)
            if not crops or any(c is None for c in crops):
                continue
            stack = np.stack(crops, axis=0)
            path = os.path.join(wells_dir, f"{well_id}_{res_tag}.tiff")
            tifffile.imwrite(
                path,
                stack,
                photometric="minisblack",
                metadata={
                    "axes": "CYX",
                    "PhysicalSizeX": snapshot["resolution_um"],
                    "PhysicalSizeXUnit": "µm",
                    "PhysicalSizeY": snapshot["resolution_um"],
                    "PhysicalSizeYUnit": "µm",
                    "Channel": {"Name": [name for name, _ in snapshot["channels"]]},
                    "well_id": well_id,
                },
            )
        self._log.info(f"Saved {len(plate.get('well_ids', []))} per-well TIFFs → {wells_dir}")

    def closeEvent(self, event):  # noqa: N802 (Qt naming)
        """Wait for in-flight saves before Qt destroys us — otherwise a TIFF
        write that's mid-flush would be truncated when the app exits via
        os._exit (see CLAUDE.md on shutdown order)."""
        self._save_executor.shutdown(wait=True, cancel_futures=False)
        super().closeEvent(event)

    def resetView(self):
        self.viewer.reset_view()

    def get_screenshot(self):
        """Return RGB screenshot of the current view."""
        try:
            return self.viewer.screenshot(canvas_only=True)
        except Exception as e:
            self._log.warning(f"Screenshot failed: {e}")
            return None

    def activate(self):
        self.viewer.window.activate()
