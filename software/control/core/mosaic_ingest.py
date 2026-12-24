"""Brings camera frames into the mosaic's tile stores on a thread of its own. No Qt, no napari.

* :class:`MosaicModel` holds the stores and decides what each tile does to them (where it goes, when an
  earlier scan has to be emptied first). One thread uses it.
* :class:`MosaicState` is what a model held at one moment. It never changes, so any thread may read it.
* :class:`MosaicIngest` is the thread. An acquisition hands it frames and returns at once; the view is told
  that there is something new and takes the latest state when it gets to it. With a recorder
  (:mod:`control.core.mosaic_record`) each tile also goes to the acquisition's record on disk, view or no view.

The point of the split: the acquisition never waits for the view, the view does a bounded amount of work per
redraw however fast frames come, and the frames that wait in between are bounded in memory.
"""

import math
import queue
import sqlite3
import threading
import time
from dataclasses import asdict, dataclass, field, is_dataclass, replace
from typing import Callable, Dict, List, Mapping, Optional, Tuple

import cv2
import numpy as np

import control._def
import squid.logging
from control.core.mosaic_record import DoneFile, MosaicRecord, MosaicRecorder, RecordTile, RunInfo, read_tiles
from control.core.mosaic_tile_store import PlateLayout, Rect, StoreSnapshot, TileStore, nearest_pixel, tile_origin
from control.core.mosaic_utils import parse_well_id, pixels_to_cover, resample_tile_to_pixel_size

# A well's slot is this much larger, on every side, than the planned scan of the well: the stage is read back a few
# micrometres off the planned position, and a tile must not lose its edge to the slot boundary.
PLATE_SLOT_MARGIN_UM = 10.0
# A well whose scan is centred this far from where an earlier scan of it was centred is on a plate that has been
# moved or recalibrated: what the mosaic holds is of other places on the sample, and is emptied. Scans of the same
# plate at another objective, FOV grid or set of wells are centred on the same wells and keep what is there.
PLATE_MOVED_TOLERANCE_UM = 10.0
# A marker (MosaicIngest.submit_marker) of this kind is the end of a time point: (TIMEPOINT_MARKER, time point,
# folder of the acquisition). The view saves the mosaic as it was there.
TIMEPOINT_MARKER = "timepoint"
# Full camera frames waiting to be brought in. Past this the thread that hands a frame in shrinks it to the
# mosaic's pixel size itself (a millisecond or two) and that small copy waits instead.
RAW_BACKLOG_BYTES = 256 * 1024**2
# Shrunk frames waiting. Past this a frame is left out of the live view, and counted.
REDUCED_BACKLOG_BYTES = 256 * 1024**2
# With frames waiting, the state is still published this often.
PUBLISH_INTERVAL_S = 0.03
# More changed rectangles than this for one channel between two looks by the view: it reads the channel whole.
MAX_DIRTY_RECTS = 64
# Tiles read back from records that may wait at once. They have an allowance of their own, so that reading a
# record back never takes room from an acquisition's frames.
REPLAY_BACKLOG_BYTES = 64 * 1024**2
MAX_SOURCES = 64  # acquisitions a mosaic remembers holding
OVERVIEW_PIXEL_SIZE_STEP_UM = 0.5  # an overview's pixel size made coarser for its limit is rounded up to this


def convert_image_dtype(image: np.ndarray, target_dtype) -> np.ndarray:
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


@dataclass(frozen=True)
class PlateConfig:
    """The plate the wells are laid out on. Rows, columns, FOV grid and wells are the latest acquisition's, as
    its ``PlateViewInit`` gives them. The slot is large enough for every scan of a well since the mosaic was
    last emptied, so a scan at a higher magnification shows inside what a lower one left."""

    num_rows: int
    num_cols: int
    fov_grid_shape: Tuple[int, int]
    slot_size_mm: Optional[Tuple[float, float]]  # (height, width) a slot shows of the stage, around its well
    slot_shape_given: Tuple[int, int]  # slot in pixels, when no size in mm is given
    well_ids: frozenset
    scan_size_mm: Optional[Tuple[float, float]] = None  # (height, width) of the latest acquisition's scan of a well
    # (x, y) between neighbouring wells, when the acquisition says: two plates with as many rows and columns
    # and another spacing are not the same plate.
    well_spacing_mm: Optional[Tuple[float, float]] = None

    @classmethod
    def from_init(cls, plate_view_init) -> "PlateConfig":
        slot_size_mm = getattr(plate_view_init, "well_slot_size_mm", None)
        spacing = getattr(plate_view_init, "well_spacing_mm", None)
        return cls(
            num_rows=int(plate_view_init.num_rows),
            num_cols=int(plate_view_init.num_cols),
            fov_grid_shape=tuple(plate_view_init.fov_grid_shape) if plate_view_init.fov_grid_shape else (1, 1),
            slot_size_mm=tuple(float(n) for n in slot_size_mm) if slot_size_mm else None,
            slot_shape_given=tuple(int(n) for n in plate_view_init.well_slot_shape),
            well_ids=frozenset(plate_view_init.well_ids) if plate_view_init.well_ids else frozenset(),
            scan_size_mm=tuple(float(n) for n in slot_size_mm) if slot_size_mm else None,
            well_spacing_mm=tuple(float(n) for n in spacing) if spacing else None,
        )


def plate_slot(plate: Optional[PlateConfig], pixel_size_mm: float) -> Tuple[Tuple[int, int], int]:
    """A well's slot in pixels at a pixel size, and its margin. With the scan's size in mm (a real acquisition)
    the slot gets a margin on every side; a bare pixel shape is used as given."""
    if plate is None:
        return (0, 0), 0
    if plate.slot_size_mm:
        margin = max(2, int(math.ceil(PLATE_SLOT_MARGIN_UM / 1000 / pixel_size_mm)))
        height_mm, width_mm = plate.slot_size_mm
        return (
            int(math.ceil(height_mm / pixel_size_mm)) + 2 * margin,
            int(math.ceil(width_mm / pixel_size_mm)) + 2 * margin,
        ), margin
    return (int(plate.slot_shape_given[0]), int(plate.slot_shape_given[1])), 0


@dataclass(frozen=True)
class OverviewPlan:
    """What an acquisition says of itself when it starts, as far as the size of the overview that is saved of
    each of its time points follows from it."""

    pixel_size_um: float  # the mosaic's: an overview is never finer
    max_bytes: Optional[int]  # the most one overview may take; None or 0 for no limit
    channels: int
    itemsize: int  # bytes per pixel of the camera's images
    extent_mm: Optional[Tuple[float, float]] = None  # (height, width) of the rectangle around all its tiles
    # Of a scan of wells: the plate's (rows, columns), and the (height, width) of the largest scan of a well.
    plate: Optional[Tuple[int, int]] = None
    well_extent_mm: Optional[Tuple[float, float]] = None


def overview_shape(shape: Tuple[int, int], scale: float) -> Tuple[int, int]:
    """The (height, width) that a canvas or a well's slot of mosaic pixels has in an overview whose pixels
    are ``scale`` times as large."""
    return (max(1, int(math.ceil(shape[0] / scale - 1e-9))), max(1, int(math.ceil(shape[1] / scale - 1e-9))))


def overview_pixel_sizes_for(plan: OverviewPlan, itemsize: Optional[int] = None) -> Dict[str, float]:
    """The pixel size of the overviews an acquisition saves, in um: ``{"full": ..., "plate": ...}``, one for
    each way an overview is laid out, as far as the plan says how large it gets. Decided once, when the
    acquisition starts, and the same for all its time points: the mosaic's pixel size, and as much coarser
    (rounded up to OVERVIEW_PIXEL_SIZE_STEP_UM) as it takes for the planned canvas, all channels, to stay
    under ``plan.max_bytes``. ``itemsize``: the bytes per pixel of the mosaic, when it holds images already
    and the acquisition's are converted to theirs."""
    base_um = float(plan.pixel_size_um)
    if base_um <= 0:
        return {}
    per_pixel = max(1, int(plan.channels)) * max(1, int(itemsize or plan.itemsize))
    canvases = {}
    if plan.extent_mm:
        # The rectangle around the tiles, in mosaic pixels. Two pixels spare: where it starts and ends on the
        # pixel grid is only known when the tiles are in.
        shape = tuple(int(math.ceil(mm * 1000 / base_um)) for mm in plan.extent_mm)
        canvases["full"] = (shape, lambda scale, shape=shape: tuple(n + 2 for n in overview_shape(shape, scale)))
    if plan.plate and plan.well_extent_mm and min(plan.plate) > 0:
        rows, cols = int(plan.plate[0]), int(plan.plate[1])
        scan = PlateConfig(rows, cols, (1, 1), tuple(float(mm) for mm in plan.well_extent_mm), (0, 0), frozenset())
        slot, _ = plate_slot(scan, base_um / 1000)

        def plate_canvas(scale, slot=slot, rows=rows, cols=cols):
            height, width = overview_shape(slot, scale)
            return (rows * height, cols * width)

        canvases["plate"] = ((rows * slot[0], cols * slot[1]), plate_canvas)
    sizes = {}
    for name, (shape, canvas_at) in canvases.items():

        def nbytes_at(scale, canvas_at=canvas_at):
            height, width = canvas_at(scale)
            return per_pixel * height * width

        pixel_um = base_um
        if plan.max_bytes and nbytes_at(1.0) > plan.max_bytes:
            step = OVERVIEW_PIXEL_SIZE_STEP_UM
            steps = int(math.ceil(base_um * math.sqrt(nbytes_at(1.0) / plan.max_bytes) / step - 1e-9))
            # A canvas is whole pixels, so the square root can come out a step short. Past a pixel as
            # large as the canvas there is nothing more to gain.
            while nbytes_at(steps * step / base_um) > plan.max_bytes and steps * step < base_um * max(shape):
                steps += 1
            pixel_um = max(base_um, steps * step)
        sizes[name] = pixel_um
    return sizes


def build_plate_layout(
    plate: Optional[PlateConfig],
    well_origins_mm: Mapping[str, Tuple[float, float]],
    well_cells: Mapping[str, Tuple[int, int]],
    pixel_size_mm: Optional[float],
) -> Optional[PlateLayout]:
    """The Plate View canvas for these wells, or None while there is no plate or no pixel size to lay it out."""
    if plate is None or not pixel_size_mm:
        return None
    slot_shape, margin = plate_slot(plate, pixel_size_mm)
    if plate.num_rows <= 0 or plate.num_cols <= 0 or slot_shape[0] <= 0 or slot_shape[1] <= 0:
        return None
    wells = []
    for well_id, (origin_x_mm, origin_y_mm) in well_origins_mm.items():
        row, col = well_cells[well_id]
        if 0 <= row < plate.num_rows and 0 <= col < plate.num_cols:
            wells.append(
                (
                    row,
                    col,
                    nearest_pixel(origin_y_mm / pixel_size_mm) - margin,
                    nearest_pixel(origin_x_mm / pixel_size_mm) - margin,
                )
            )
    return PlateLayout.build(plate.num_rows, plate.num_cols, slot_shape, wells)


@dataclass(frozen=True)
class MosaicState:
    """What the mosaic held at one moment. Nothing in it changes afterwards."""

    revision: int
    # Counted up when everything was cleared (the channels' layers go), when the pixels were emptied (what a
    # view copied from them is stale), and when the plate or where its wells are scanned changed.
    layers_epoch: int
    data_epoch: int
    plate_epoch: int
    # The number MosaicIngest.submit_clear gave the latest clear that is in this state. A view that asked for
    # a clear shows nothing older.
    clear_token: int
    pixel_size_mm: Optional[float]
    dtype: Optional[np.dtype]
    channels: Mapping[str, StoreSnapshot]
    bounds: Optional[Rect]  # level-0 rectangle around every tile of every channel
    plate: Optional[PlateConfig]
    well_origins_mm: Mapping[str, Tuple[float, float]]  # well id -> (x, y) of the well's scan
    well_cells: Mapping[str, Tuple[int, int]]  # well id -> (row, col) on the plate
    # Whether the latest tile belongs to a well slot: what the running acquisition's saves are laid out as.
    latest_tile_in_plate: bool
    # What the latest acquisition wrote (since MosaicIngest.submit_run_start, or since the mosaic was last
    # emptied): the channels, and the level-0 rectangle around its tiles. The mosaic holds earlier
    # acquisitions too; an acquisition's own files are made of these.
    run_channels: frozenset = frozenset()
    run_bounds: Optional[Rect] = None
    # The pixel size, in um, of the overviews saved of the latest acquisition, as decided when it started
    # (overview_pixel_sizes_for). Empty when it did not say what it planned.
    run_overview_um: Mapping[str, float] = field(default_factory=dict)
    # The recorded acquisitions the mosaic holds tiles of, (entry id, folder) in the order they were last drawn
    # in; and what that was when the mosaic was last cleared by hand (with ``clear_token``: the clear it was).
    sources: Tuple[Tuple[str, str], ...] = ()
    cleared_sources: Tuple[Tuple[str, str], ...] = ()

    def plate_layout(self) -> Optional[PlateLayout]:
        return build_plate_layout(self.plate, self.well_origins_mm, self.well_cells, self.pixel_size_mm)

    def run_plate(self) -> Tuple[Optional[PlateLayout], Optional[PlateConfig], Mapping[str, Tuple[float, float]]]:
        """The plate as the latest acquisition scanned it: its wells only, and of each the area it scanned,
        not the larger slot the view keeps for an earlier, larger scan. Returns the layout, the plate it is
        laid out for, and where each well's slot starts."""
        plate = self.plate
        if plate is None:
            return None, None, {}
        origins = {k: v for k, v in self.well_origins_mm.items() if not plate.well_ids or k in plate.well_ids}
        if plate.scan_size_mm and plate.slot_size_mm and tuple(plate.slot_size_mm) != tuple(plate.scan_size_mm):
            down = (plate.slot_size_mm[0] - plate.scan_size_mm[0]) / 2
            right = (plate.slot_size_mm[1] - plate.scan_size_mm[1]) / 2
            origins = {k: (x + right, y + down) for k, (x, y) in origins.items()}
            plate = replace(plate, slot_size_mm=plate.scan_size_mm)
        return build_plate_layout(plate, origins, self.well_cells, self.pixel_size_mm), plate, origins


@dataclass
class TileInput:
    """One frame for the mosaic and all that was true when it was taken."""

    image: np.ndarray
    x_mm: float
    y_mm: float
    channel_name: str
    source_pixel_size_um: float
    target_pixel_size_um: float
    combine: str = "replace"
    well_id: str = ""
    well_row: int = 0
    well_col: int = 0
    well_origin_mm: Optional[Tuple[float, float]] = None
    reduced: bool = False  # the image is already at the target pixel size
    z_index: int = 0
    time_point: int = 0
    region: str = ""
    fov: Optional[int] = None  # with region and time point: which field of view this is a plane of
    captured_at: float = 0.0
    raw_dir: str = ""
    raw_file_id: str = ""
    from_record: bool = False  # read back from a record: shown, and not recorded again
    replay: Optional[int] = None  # which reading back it belongs to (MosaicIngest.begin_replay)
    source: Optional[Tuple[str, str]] = None  # read back from the record of this acquisition (entry id, folder)
    # Read back from a local copy, where it is kept reduced: the (height, width) in um it covered when acquired.
    footprint_um: Optional[Tuple[float, float]] = None


@dataclass
class _Stack:
    """The planes of one field of view and channel, projected so far. What the mosaic shows of the field of
    view and what the acquisition's record keeps are both this image, so the tiles of a time point read back
    from the record are the tiles that were shown."""

    key: Optional[tuple]  # (time point, region, fov), when the frames say
    first: TileInput  # the first plane: its position is the tile's
    image: np.ndarray
    pixel_size_um: float
    planes: int = 1
    # The plane the image is of, when it is of one (the last plane): the raw file the record names.
    source: Optional[TileInput] = None
    # What the view shows of the field of view: the same projection, unless the view was emptied part-way
    # through the planes. Then it is the projection of the planes since, and the record still gets them all.
    shown: Optional[np.ndarray] = None


class MosaicModel:
    """The stores, and what each tile does to them. Not thread safe: one thread calls it, others read what
    :meth:`publish` returns.

    ``record``, when set, is called with each finished tile (a :class:`RecordTile`): once per field of view,
    channel and time point, when its last plane is in. With ``keep_stores=False`` that is all the model does.
    """

    def __init__(self, keep_stores: bool = True):
        self._log = squid.logging.get_logger(self.__class__.__name__)
        self.keep_stores = keep_stores
        self.record: Optional[Callable[[RecordTile], None]] = None
        self._stacks: Dict[str, _Stack] = {}
        self._unnamed_tiles = 0
        self.run_channels: set = set()
        self.run_bounds: Optional[Rect] = None
        self.run_overview_um: Dict[str, float] = {}
        # The recorded acquisitions whose tiles the stores hold, in the order they were last drawn in; the
        # one being recorded now; and what the stores held when they were last cleared by hand.
        self.sources: List[Tuple[str, str]] = []
        self.run_source: Optional[Tuple[str, str]] = None
        self.cleared_sources: Tuple[Tuple[str, str], ...] = ()
        self.stores: Dict[str, TileStore] = {}
        self.pixel_size_mm: Optional[float] = None  # the target pixel size, fixed at the first tile
        self.dtype = None
        self.plate: Optional[PlateConfig] = None
        # A plate given without the size of a well's scan in mm (only a slot in pixels) cannot be told from a
        # moved one: for those, any other layout empties the stores. This is the last such layout.
        self._plate_key = None
        # Where each well's scans are centred, (x, y) on the stage. With only a slot in pixels: where the
        # slot starts.
        self.well_centres_mm: Dict[str, Tuple[float, float]] = {}
        self.well_cells: Dict[str, Tuple[int, int]] = {}
        self.latest_tile_in_plate = False
        self.layers_epoch = 0
        self.data_epoch = 0
        self.plate_epoch = 0
        self.clear_token = 0
        self._revision = 0
        self._snapshots: Dict[str, StoreSnapshot] = {}
        self._changed: set = set()  # channels written since the last publish
        self._rects: Dict[str, List[Rect]] = {}  # and where
        self._wells_published: Tuple[Mapping, Mapping] = ({}, {})
        self._wells_changed = False

    # --- What comes in ---

    def add_tile(self, tile: TileInput) -> None:
        image = tile.image
        pixel_size_um = tile.target_pixel_size_um
        if not tile.reduced:
            if tile.source_pixel_size_um > tile.target_pixel_size_um:
                # Coarser than the mosaic. It is kept as it is (and recorded so), and enlarged only to be shown.
                pixel_size_um = tile.source_pixel_size_um
            else:
                # Every tile is resampled to EXACTLY the target pixel size, so tiles from any magnification
                # share one grid and coexist, in both views.
                image = resample_tile_to_pixel_size(image, tile.source_pixel_size_um, tile.target_pixel_size_um)
        from_record = tile.from_record
        stack = self._add_plane(tile, image, pixel_size_um)
        if not self.keep_stores:
            return
        image, tile = stack.shown, stack.first
        shown = image
        if tile.footprint_um is not None:
            image = _fit_to_footprint(image, tile.footprint_um, tile.target_pixel_size_um)
        elif stack.pixel_size_um != tile.target_pixel_size_um:
            image = resample_tile_to_pixel_size(image, stack.pixel_size_um, tile.target_pixel_size_um)
        pixel_size_mm = tile.target_pixel_size_um / 1000
        # Only a change to the target itself (Preferences) forces a clear: objective and binning never do.
        if self.stores and not math.isclose(self.pixel_size_mm, pixel_size_mm):
            self._log.info("Mosaic target pixel size changed; clearing canvas.")
            self.clear()
            stack.shown = shown  # this tile comes after the clear it caused
        if not self.stores:
            self.pixel_size_mm = pixel_size_mm
            self.dtype = image.dtype
        else:
            # For the view only: the record keeps the pixels as the camera gave them.
            image = convert_image_dtype(image, self.dtype)

        channel_name = tile.channel_name
        store = self.stores.get(channel_name)
        if store is None:
            store = self.stores[channel_name] = TileStore(image.dtype, image.shape[2:])
        elif tuple(image.shape[2:]) != store.trailing_shape:
            self._log.warning(
                f"Dropping a tile for '{channel_name}': its shape {image.shape} does not match the layer."
            )
            return

        # well_origin_mm is None when the source acquisition isn't a plate scan (anything other than
        # Select Wells). Such tiles have no slot in Plate View; they are stored and show in Full View.
        in_plate = tile.well_origin_mm is not None and bool(tile.well_id)
        if not from_record:
            self.latest_tile_in_plate = in_plate  # of the running acquisition: a record read back says nothing
        if in_plate:
            centre, tolerance_mm = self._scan_centre(tile.well_origin_mm, pixel_size_mm)
            known = self.well_centres_mm.get(tile.well_id)
            if known is not None and math.hypot(known[0] - centre[0], known[1] - centre[1]) > tolerance_mm:
                # The well is now scanned somewhere else on the stage (a recalibrated plate, say), and no
                # plate layout announced it. What is stored belongs to the old positions.
                self._log.info(f"Well {tile.well_id} moved on the stage; clearing the mosaic of the earlier scan.")
                self.clear_data()
                stack.shown = shown
                known = None
            if known is None:
                self.well_centres_mm[tile.well_id] = centre
                self.well_cells[tile.well_id] = (int(tile.well_row), int(tile.well_col))
                self._wells_changed = True

        # The tile's top-left pixel on the stage's pixel grid. Every plane of a field of view is written
        # where its first plane is, as the projection of the planes so far.
        row = tile_origin(tile.y_mm, image.shape[0], pixel_size_mm)
        col = tile_origin(tile.x_mm, image.shape[1], pixel_size_mm)
        rect = store.write(row, col, image, "replace")
        if rect is not None:
            self._changed.add(channel_name)
            self._rects.setdefault(channel_name, []).append(rect)
            if not from_record:
                self.run_channels.add(channel_name)
                b = self.run_bounds
                self.run_bounds = (
                    rect
                    if b is None
                    else (min(b[0], rect[0]), max(b[1], rect[1]), min(b[2], rect[2]), max(b[3], rect[3]))
                )
            source = tile.source if from_record else self.run_source
            if source is not None and (not self.sources or self.sources[-1] != source):
                # Its tiles are the ones on top now.
                self.sources = [s for s in self.sources if s != source][-(MAX_SOURCES - 1) :] + [source]

    def start_run(self, overview_plan: Optional[OverviewPlan] = None) -> None:
        """An acquisition starts: what is written from here on is its own. ``overview_plan``: what it plans,
        from which the pixel size of its saved overviews is decided here, before its first tile."""
        self.finish_tiles()
        self.run_channels = set()
        self.run_bounds = None
        self.run_overview_um = {}
        if overview_plan is None:
            return
        try:
            # Tiles that join images the mosaic holds are converted to their type. (At another pixel size
            # the mosaic is emptied first, and takes the type of the acquisition's images.)
            joins = (
                bool(self.stores)
                and self.dtype is not None
                and self.pixel_size_mm is not None
                and math.isclose(self.pixel_size_mm, float(overview_plan.pixel_size_um) / 1000)
            )
            # The larger of the two: a mosaic emptied during the run takes the type of the next tile.
            itemsize = max(int(overview_plan.itemsize), np.dtype(self.dtype).itemsize) if joins else None
            self.run_overview_um = overview_pixel_sizes_for(overview_plan, itemsize)
        except Exception:
            self._log.exception("Could not decide the pixel size of the acquisition's overviews.")

    def _add_plane(self, tile: TileInput, image: np.ndarray, pixel_size_um: float) -> _Stack:
        """Bring a plane into the projection of its field of view, starting a new one when it is not a later
        plane of the field of view at hand. A plane never joins the pixels of another field of view."""
        key = (int(tile.time_point), tile.region or tile.well_id, int(tile.fov)) if tile.fov is not None else None
        if tile.from_record:
            # Read back from a record: a finished tile. It has no part in the projections an acquisition is
            # building, which may be of a field of view with the same time point, region and number.
            return _Stack(key=key, first=tile, image=image, pixel_size_um=pixel_size_um, shown=image)
        name = tile.channel_name
        stack = self._stacks.get(name)
        later_plane = stack is not None and (tile.combine == "max" or tile.z_index > 0)
        if later_plane and stack.key == key and stack.image.shape == image.shape and stack.image.dtype == image.dtype:
            near = 2 * tile.target_pixel_size_um / 1000
            first = stack.first
            if key is not None or (abs(tile.x_mm - first.x_mm) <= near and abs(tile.y_mm - first.y_mm) <= near):
                # A new array each time: the one before may be on its way to the record.
                if tile.combine == "max":
                    whole = stack.shown is stack.image
                    stack.image = np.maximum(stack.image, image)
                    if whole:
                        stack.shown = stack.image
                    else:  # the view was emptied since this field of view's first plane
                        stack.shown = image if stack.shown is None else np.maximum(stack.shown, image)
                else:
                    stack.image = stack.shown = image
                    stack.source = tile
                stack.planes += 1
                return stack
        self._finish_stack(name)
        stack = self._stacks[name] = _Stack(key=key, first=tile, image=image, pixel_size_um=pixel_size_um, shown=image)
        return stack

    def _finish_stack(self, channel_name: str) -> None:
        stack = self._stacks.pop(channel_name, None)
        if stack is None or self.record is None or stack.first.from_record:
            return
        tile = stack.first
        source = stack.source or tile
        if stack.key is None:
            # Frames that do not say which field of view they are of: each tile is one of its own.
            self._unnamed_tiles += 1
            time_point, region, fov = int(tile.time_point), tile.region or tile.well_id, -self._unnamed_tiles
        else:
            time_point, region, fov = stack.key
        self.record(
            RecordTile(
                time_point=time_point,
                region=region,
                fov=fov,
                channel=channel_name,
                x_mm=tile.x_mm,
                y_mm=tile.y_mm,
                pixel_size_um=stack.pixel_size_um,
                image=stack.image,
                well_row=tile.well_row,
                well_col=tile.well_col,
                well_origin_mm=tile.well_origin_mm if tile.well_id else None,
                z_planes=stack.planes,
                captured_at=source.captured_at,
                raw_dir=source.raw_dir,
                raw_file_id=source.raw_file_id,
            )
        )

    def finish_tiles(self) -> None:
        """Every tile whose planes are still being collected is finished as it is (and goes to the record):
        at the end of a time point or of an acquisition."""
        for name in list(self._stacks):
            self._finish_stack(name)

    def _scan_centre(self, origin_mm, pixel_size_mm: float) -> Tuple[Tuple[float, float], float]:
        """Where a well's scan is centred, from where it starts ((x, y), as tiles and plate layouts give it),
        and how far that may differ from an earlier scan of the same well on a plate that has not moved."""
        x, y = float(origin_mm[0]), float(origin_mm[1])
        scan = self.plate.scan_size_mm if self.plate is not None else None
        if not scan:
            return (x, y), pixel_size_mm / 2
        return (x + scan[1] / 2, y + scan[0] / 2), PLATE_MOVED_TOLERANCE_UM / 1000

    def set_plate_layout(self, plate_view_init) -> None:
        """Take the plate of a plate-based acquisition, at its start.

        What the mosaic holds is kept: another objective, FOV grid or set of wells scans the same plate,
        and a well's slot shows the stage around the well's centre, large enough for the largest scan of a
        well so far. The stores are emptied only when what they hold is no longer of these places: the
        plate has other rows and columns, or a well is now scanned around another centre (the plate was
        moved or recalibrated).

        A layout with only a slot in pixels, and not the size of a well's scan in mm, cannot be compared
        that way: any change to such a layout empties the stores.
        """
        run = PlateConfig.from_init(plate_view_init)
        planned_origins = getattr(plate_view_init, "well_origins_mm", None) or {}
        previous = self.plate
        pixel_size_mm = self.pixel_size_mm or float(control._def.MOSAIC_VIEW_TARGET_PIXEL_SIZE_UM) / 1000
        slot_shape, _ = plate_slot(run, pixel_size_mm)
        if run.num_rows * slot_shape[0] <= 0 or run.num_cols * slot_shape[1] <= 0:
            self.plate = run
            return

        if run.scan_size_mm is None or (previous is not None and previous.scan_size_mm is None):
            key = (run, tuple(sorted((well, round(x, 6), round(y, 6)) for well, (x, y) in planned_origins.items())))
            emptied = key != self._plate_key
            self._plate_key = key
            self.plate = run
        elif previous is None:
            # The first plate: what is there (scans that were not of wells) stays, in Full View.
            emptied = False
            self.plate = run
        else:
            self._plate_key = None
            self.plate = replace(previous, scan_size_mm=run.scan_size_mm)  # for _scan_centre
            moved = (run.num_rows, run.num_cols) != (previous.num_rows, previous.num_cols)
            if run.well_spacing_mm and previous.well_spacing_mm:
                # As many rows and columns, spaced otherwise: another plate, whichever wells are scanned.
                moved = moved or not all(
                    math.isclose(a, b, abs_tol=1e-3) for a, b in zip(run.well_spacing_mm, previous.well_spacing_mm)
                )
            for well_id, origin in planned_origins.items():
                known = self.well_centres_mm.get(well_id)
                centre, tolerance_mm = self._scan_centre(origin, pixel_size_mm)
                if known is not None and math.hypot(known[0] - centre[0], known[1] - centre[1]) > tolerance_mm:
                    self._log.info(f"Well {well_id} moved on the stage; clearing the mosaic of the earlier scans.")
                    moved = True
                    break
            emptied = moved
            # Never smaller than what an earlier scan needed, or its edges would drop out of Plate View.
            slot_size_mm = (
                run.scan_size_mm
                if moved
                else (
                    max(previous.slot_size_mm[0], run.scan_size_mm[0]),
                    max(previous.slot_size_mm[1], run.scan_size_mm[1]),
                )
            )
            self.plate = replace(run, slot_size_mm=slot_size_mm)
        if emptied:
            self.clear_data(keep_plate=True)
        if emptied or previous is None or self._slot_key(self.plate) != self._slot_key(previous):
            self.plate_epoch += 1
            self._wells_changed = True  # where a slot starts follows from its size
        # Where each well will be scanned, when the acquisition says: the plate is then laid out before the
        # first tile, and does not change as wells come in.
        for well_id, origin in planned_origins.items():
            try:
                cell = parse_well_id(well_id)
            except (ValueError, TypeError):
                continue
            self.well_centres_mm[well_id] = self._scan_centre(origin, pixel_size_mm)[0]
            self.well_cells[well_id] = cell
            self._wells_changed = True

    @staticmethod
    def _slot_key(plate: PlateConfig):
        return (plate.num_rows, plate.num_cols, plate.slot_size_mm, plate.slot_shape_given)

    def well_origins_mm(self) -> Dict[str, Tuple[float, float]]:
        """Where each well's slot starts on the stage, (x, y): the slot is centred on the well's scans."""
        slot = self.plate.slot_size_mm if self.plate is not None and self.plate.scan_size_mm else None
        if not slot:
            return dict(self.well_centres_mm)
        return {well: (x - slot[1] / 2, y - slot[0] / 2) for well, (x, y) in self.well_centres_mm.items()}

    def clear_data(self, keep_plate: bool = False) -> None:
        """Empty every store and keep the channels (their layers keep contrast and visibility). The plate's
        slots go back to the size of the latest acquisition's scan: nothing larger is left to show."""
        for store in self.stores.values():
            store.clear()
        for stack in self._stacks.values():
            # A field of view whose planes are still coming: the view starts it again from its next plane, so
            # that nothing from before comes back. Its record is not the view's business and gets every plane.
            stack.shown = None
        self.run_channels = set()
        self.run_bounds = None
        self.sources = []
        self.data_epoch += 1
        self._changed.update(self.stores)
        self._rects.clear()
        self.well_centres_mm.clear()
        self.well_cells.clear()
        self._wells_changed = True
        plate = self.plate
        if not keep_plate and plate is not None and plate.scan_size_mm and plate.slot_size_mm != plate.scan_size_mm:
            self.plate = replace(plate, slot_size_mm=plate.scan_size_mm)
            self.plate_epoch += 1

    def clear(self, by_hand: bool = False) -> None:
        """Forget everything but the plate. ``by_hand``: somebody asked for it (the Clear button): which
        acquisitions were shown is kept, so that they can be brought back."""
        if by_hand:
            self.cleared_sources = tuple(self.sources)
        self.clear_data()
        self.stores.clear()
        self._snapshots.clear()
        self._changed.clear()
        self.dtype = None  # the pixel size stays: a plate is still laid out at it until the next tile says otherwise
        self.layers_epoch += 1

    # --- What goes out ---

    def bounds(self) -> Optional[Rect]:
        bounds = None
        for store in self.stores.values():
            b = store.bounds
            if b is None:
                continue
            bounds = (
                b
                if bounds is None
                else (min(bounds[0], b[0]), max(bounds[1], b[1]), min(bounds[2], b[2]), max(bounds[3], b[3]))
            )
        return bounds

    def publish(self) -> Tuple[MosaicState, Dict[str, List[Rect]]]:
        """The model as it is now, and the level-0 rectangles written per channel since the last call.

        A channel written since then is snapshotted again (one small dict copy per level: the pixel blocks
        are shared, and a block is copied only when it is next written). Others keep the snapshot they had.
        """
        for name in self._changed:
            if name in self.stores:
                self._snapshots[name] = self.stores[name].snapshot()
        self._changed.clear()
        for name, store in self.stores.items():
            if name not in self._snapshots:
                self._snapshots[name] = store.snapshot()
        if self._wells_changed:
            self._wells_changed = False
            self._wells_published = (self.well_origins_mm(), dict(self.well_cells))
        self._revision += 1
        state = MosaicState(
            revision=self._revision,
            layers_epoch=self.layers_epoch,
            data_epoch=self.data_epoch,
            plate_epoch=self.plate_epoch,
            clear_token=self.clear_token,
            pixel_size_mm=self.pixel_size_mm,
            dtype=self.dtype,
            channels={name: self._snapshots[name] for name in self.stores},
            bounds=self.bounds(),
            plate=self.plate,
            well_origins_mm=self._wells_published[0],
            well_cells=self._wells_published[1],
            latest_tile_in_plate=self.latest_tile_in_plate,
            run_channels=frozenset(self.run_channels),
            run_bounds=self.run_bounds,
            run_overview_um=dict(self.run_overview_um),
            sources=tuple(self.sources),
            cleared_sources=self.cleared_sources,
        )
        rects, self._rects = self._rects, {}
        return state, rects


class ChannelSource:
    """One channel for a view to read: always the latest snapshot of its store. A view keeps one of these per
    channel and builds its read-through levels on it, so they follow the mosaic without being rebuilt. Set
    ``snapshot`` on the thread that reads."""

    def __init__(self, snapshot: StoreSnapshot):
        self.snapshot = snapshot

    @property
    def dtype(self):
        return self.snapshot.dtype

    @property
    def trailing_shape(self):
        return self.snapshot.trailing_shape

    @property
    def bounds(self) -> Optional[Rect]:
        return self.snapshot.bounds

    @property
    def nbytes(self) -> int:
        return self.snapshot.nbytes

    def read(self, level: int, r0: int, r1: int, c0: int, c1: int) -> np.ndarray:
        return self.snapshot.read(level, r0, r1, c0, c1)


class _Flush:
    def __init__(self):
        self.done = threading.Event()


@dataclass
class _Marker:
    payload: object


@dataclass
class _PlateLayout:
    init: object
    replay: Optional[int] = None  # of a record being read back: shown, and no part of a running acquisition


@dataclass
class _RunStart:
    overview_plan: Optional[OverviewPlan] = None


@dataclass
class _Clear:
    token: int


@dataclass
class _TimePointEnd(_Marker):
    time_point: int = 0
    complete: bool = True
    done: Optional[DoneFile] = None  # the .done marker of the time point's folder, for the recorder to write


@dataclass
class _Begin:
    info: RunInfo


@dataclass
class _End:
    outcome: str
    done: Optional[DoneFile] = None  # the .done marker of the acquisition's folder
    time_points: Optional[Dict[int, DoneFile]] = None  # those of time points whose end was never told


def _done_files_of(item) -> List[DoneFile]:
    """The ``.done`` markers that came with a message, those of time points ahead of the acquisition's."""
    files = list((getattr(item, "time_points", None) or {}).values())
    done = getattr(item, "done", None)
    if isinstance(done, DoneFile):
        files.append(done)
    return [file for file in files if isinstance(file, DoneFile)]


@dataclass
class _LeftOut:
    tile: RecordTile


def plate_init_to_dict(plate_view_init) -> dict:
    """A ``PlateViewInit`` as it goes into an acquisition's record."""
    if is_dataclass(plate_view_init):
        return asdict(plate_view_init)
    names = ("num_rows", "num_cols", "well_slot_shape", "fov_grid_shape", "well_ids", "well_slot_size_mm")
    names += ("well_spacing_mm",)
    values = {name: getattr(plate_view_init, name, None) for name in names + ("well_origins_mm",)}
    return values


class RecordedPlate:
    """The plate of a recorded acquisition, as :meth:`MosaicModel.set_plate_layout` takes it."""

    def __init__(self, values: Mapping):
        self.num_rows = int(values["num_rows"])
        self.num_cols = int(values["num_cols"])
        self.well_slot_shape = tuple(values.get("well_slot_shape") or (0, 0))
        self.fov_grid_shape = tuple(values.get("fov_grid_shape") or (1, 1))
        self.well_ids = list(values.get("well_ids") or [])
        self.well_slot_size_mm = tuple(values["well_slot_size_mm"]) if values.get("well_slot_size_mm") else None
        self.well_spacing_mm = tuple(values["well_spacing_mm"]) if values.get("well_spacing_mm") else None
        self.well_origins_mm = {k: tuple(v) for k, v in (values.get("well_origins_mm") or {}).items()}


_STOP = object()


class MosaicIngest:
    """The thread that owns a :class:`MosaicModel`.

    ``submit_*`` may be called from any thread and never wait for the mosaic: they are how an acquisition
    feeds it. What is handed in is dealt with in the order it came. The view calls :meth:`take` when the
    listener tells it there is something new (or after :meth:`flush`, to see everything handed in so far).
    """

    def __init__(
        self,
        raw_backlog_bytes: int = RAW_BACKLOG_BYTES,
        reduced_backlog_bytes: int = REDUCED_BACKLOG_BYTES,
        recorder: Optional[MosaicRecorder] = None,
        keep_stores: bool = True,
    ):
        self._log = squid.logging.get_logger(self.__class__.__name__)
        self.raw_backlog_bytes = int(raw_backlog_bytes)
        self.reduced_backlog_bytes = int(reduced_backlog_bytes)
        # Writes the record of the acquisition between submit_begin and submit_end. With keep_stores=False
        # there is nothing to view and the record is all that is made.
        self.recorder = recorder
        self._recording = False
        self._keep_stores = bool(keep_stores)
        # Under the lock: an acquisition's record was begun and not ended (as handed in, which is ahead of
        # _recording), and the number of the reading back of a record that may still add to the mosaic.
        self._record_wanted = False
        self._replay = 0
        # Of the acquisition being recorded, as it said when it began: its frames are all brought to this
        # pixel size and projected this way, whatever the settings are changed to while it runs.
        self._run_target_um: Optional[float] = None
        self._run_projection: Optional[str] = None
        self.replay_backlog_bytes = REPLAY_BACKLOG_BYTES
        self._replay_bytes = 0
        self._model = MosaicModel(keep_stores=keep_stores)
        if recorder is not None:
            self._model.record = self._record
        self._queue: "queue.SimpleQueue" = queue.SimpleQueue()
        self._lock = threading.Lock()
        # Under the lock: the backlog, what the view has yet to take, and the counters.
        self._raw_bytes = 0
        self._reduced_bytes = 0
        self._state: Optional[MosaicState] = None
        self._dirty: Dict[str, Optional[List[Rect]]] = {}  # channel -> rectangles, or None for all of it
        self._markers: List[Tuple[object, MosaicState]] = []
        self._told = False  # the listener was told and the view has not looked yet
        self._clear_tokens = 0
        self._listener: Optional[Callable[[], None]] = None
        self._stopped = False
        self.tiles_received = 0
        self.tiles_reduced_by_sender = 0
        self.tiles_dropped = 0
        self._last_drop_log = 0.0
        self._thread = threading.Thread(target=self._run, name="MosaicIngest", daemon=True)
        self._thread.start()

    # --- Any thread: hand something in ---

    def submit_tile(self, update, source_pixel_size_um: float) -> bool:
        """Hand in a frame (a ``MosaicTileUpdate``) taken at ``source_pixel_size_um``. False if it was left
        out: the mosaic is stopped, or it is so far behind that even shrunk frames do not fit in the backlog."""
        target_pixel_size_um = self._run_target_um or float(control._def.MOSAIC_VIEW_TARGET_PIXEL_SIZE_UM)
        projection = self._run_projection or control._def.MOSAIC_Z_PROJECTION.name
        image = update.image
        # The first z-plane of a FOV always replaces, so a new timepoint starts fresh.
        combine = "max" if projection == control._def.ZProjectionMode.MIP.name and update.z_index > 0 else "replace"
        with self._lock:
            if self._stopped or not (self._keep_stores or self._record_wanted):
                return False  # nobody to show it to and no record to put it in: nothing is done with it
            self.tiles_received += 1
            raw = self._raw_bytes == 0 or self._raw_bytes + image.nbytes <= self.raw_backlog_bytes
            if raw:
                self._raw_bytes += image.nbytes
        well_id = getattr(update, "well_id", "") or ""
        region = getattr(update, "region", "") or well_id
        fov = getattr(update, "fov", None)
        time_point = int(getattr(update, "time_point", 0) or 0)
        if not raw:
            # Too many full frames wait already. Shrinking this one here costs the caller a millisecond
            # or two; holding it whole would cost memory without bound.
            shrinks = source_pixel_size_um < target_pixel_size_um
            # Room is taken for what the frame will be when shrunk, before the work of shrinking it: a
            # frame that will be left out costs its sender nothing.
            room = int(image.nbytes * (source_pixel_size_um / target_pixel_size_um) ** 2) if shrinks else 0
            with self._lock:
                fits = shrinks and (
                    self._reduced_bytes == 0 or self._reduced_bytes + room <= self.reduced_backlog_bytes
                )
                if fits:
                    self._reduced_bytes += room
                    self.tiles_reduced_by_sender += 1
                else:
                    self.tiles_dropped += 1
                    dropped = self.tiles_dropped
            if fits:
                try:
                    image = resample_tile_to_pixel_size(image, source_pixel_size_um, target_pixel_size_um)
                except BaseException:
                    with self._lock:
                        self._reduced_bytes -= room  # kept, it would hold back every record read from here on
                    raise
                with self._lock:
                    self._reduced_bytes += image.nbytes - room
            if not fits:
                now = time.monotonic()
                if now - self._last_drop_log > 5.0:
                    self._last_drop_log = now
                    self._log.warning(
                        f"The mosaic view cannot keep up: {dropped} frame(s) left out of it so far. "
                        "The acquisition and the saved images are not affected."
                    )
                if self.recorder is not None and fov is not None:
                    # The record says that this field of view has a plane the mosaic does not.
                    self._queue.put(
                        _LeftOut(
                            RecordTile(
                                time_point=time_point,
                                region=region,
                                fov=int(fov),
                                channel=update.channel_name,
                                x_mm=update.x_mm,
                                y_mm=update.y_mm,
                                pixel_size_um=max(source_pixel_size_um, target_pixel_size_um),
                                image=None,
                                well_row=update.well_row,
                                well_col=update.well_col,
                                well_origin_mm=update.well_origin_mm if well_id else None,
                                z_planes=0,
                                planes_missing=1,
                                captured_at=float(getattr(update, "capture_time", 0.0) or 0.0),
                                raw_dir=getattr(update, "save_directory", "") or "",
                                raw_file_id=getattr(update, "file_id", "") or "",
                            )
                        )
                    )
                return False
        self._queue.put(
            TileInput(
                image=image,
                x_mm=update.x_mm,
                y_mm=update.y_mm,
                channel_name=update.channel_name,
                source_pixel_size_um=source_pixel_size_um,
                target_pixel_size_um=target_pixel_size_um,
                combine=combine,
                well_id=well_id,
                well_row=update.well_row,
                well_col=update.well_col,
                well_origin_mm=update.well_origin_mm,
                reduced=not raw,
                z_index=int(update.z_index),
                time_point=time_point,
                region=region,
                fov=fov,
                captured_at=float(getattr(update, "capture_time", 0.0) or 0.0),
                raw_dir=getattr(update, "save_directory", "") or "",
                raw_file_id=getattr(update, "file_id", "") or "",
            )
        )
        return True

    def begin_replay(self) -> int:
        """A record is about to be read back into the mosaic. Returns the number to hand its tiles and plate
        in with; whatever an earlier reading back still has on its way is left out from here on."""
        with self._lock:
            self._replay += 1
            return self._replay

    def replay_number(self) -> int:
        """The number of the reading back that may add to the mosaic now: what :meth:`begin_replay` last
        returned, unless it was cancelled since."""
        with self._lock:
            return self._replay

    def cancel_replay(self) -> None:
        """Leave out whatever a reading back of a record still has on its way, and take no more of it."""
        with self._lock:
            self._replay += 1

    def submit_recorded(
        self, tile: TileInput, should_stop: Optional[Callable[[], bool]] = None, replay: Optional[int] = None
    ) -> bool:
        """Hand in a tile read back from a record (``replay``: from :meth:`begin_replay`). Unlike
        :meth:`submit_tile` this waits while the mosaic is behind: it is for the thread that reopens a
        record, never for an acquisition. Tiles read back wait in an allowance of their own and give way to
        an acquisition's frames: none is taken while those are piling up. False once the reading back was
        cancelled: an acquisition started, the mosaic was cleared, or another record is being read back."""
        with self._lock:
            if self._stopped or (replay is not None and replay != self._replay):
                return False
        nbytes = tile.image.nbytes
        while True:
            with self._lock:
                if self._stopped or (replay is not None and replay != self._replay):
                    return False
                live_behind = self._reduced_bytes > 0 or self._raw_bytes > self.raw_backlog_bytes // 2
                if not live_behind and (
                    self._replay_bytes == 0 or self._replay_bytes + nbytes <= self.replay_backlog_bytes
                ):
                    self._replay_bytes += nbytes
                    break
            if should_stop is not None and should_stop():
                return False
            time.sleep(0.005)
        self._queue.put(replace(tile, reduced=False, from_record=True, replay=replay))
        return True

    def submit_run_start(self, overview_plan: Optional[OverviewPlan] = None) -> None:
        """An acquisition starts, with or without a record: whatever is being read back from a record stops
        there (none of it comes between the acquisition's frames), and what is written from here on is the
        acquisition's own (``MosaicState.run_channels``, ``run_bounds``). ``overview_plan``: what it plans,
        which decides the pixel size of its saved overviews here and now (``MosaicState.run_overview_um``)."""
        with self._lock:
            if self._stopped:
                return
            self._replay += 1
            # The pixel size its tiles are brought to holds from here, whatever the setting is changed to
            # while it runs: its overviews' pixel size was decided for it. (A recorded acquisition says the
            # same again when its record begins, and lets go of it when that ends.)
            self._run_target_um = float(overview_plan.pixel_size_um) if overview_plan is not None else None
            self._queue.put(_RunStart(overview_plan))

    def submit_begin(self, info: RunInfo) -> None:
        """An acquisition starts: from here to :meth:`submit_end` the tiles go to its record."""
        with self._lock:
            if self._stopped:
                return
            self._record_wanted = self.recorder is not None
            # What it said it is recorded at holds until it ends: a record's pixel size and projection are
            # fixed before its first tile.
            self._run_target_um = float(info.target_pixel_size_um) or None
            self._run_projection = info.z_projection or None
            self._queue.put(_Begin(info))

    def submit_end(self, outcome: str = "finished", done: Optional[DoneFile] = None, time_points=None) -> bool:
        """The acquisition is over. ``done``: the ``.done`` marker of its folder, which is then written when
        the last copy of its mosaic record is in the folder. ``time_points``: the markers, by time point, of
        time points' folders whose end was never told (the acquisition broke off in them): each is written
        when its time point's copy is in. False when the mosaic is stopped: nothing was taken, and the
        markers are the caller's to write."""
        with self._lock:
            if self._stopped:
                return False
            self._record_wanted = False
            self._run_target_um = self._run_projection = None
            item = _End(outcome, done, dict(time_points) if time_points else None)
            self._watch(item)
            self._queue.put(item)  # inside: nothing that was taken in comes after the stop
        return True

    def _watch(self, item) -> None:
        """The recorder hears of a folder's marker now, not when the message that carries it has come through
        behind the tiles before it: from here on no copy into the folder goes on under a marker that falls
        due."""
        recorder = self.recorder
        if recorder is not None:
            recorder.watch(*_done_files_of(item))

    def submit_timepoint_end(
        self, time_point: int, save_dir: Optional[str], complete: bool = True, done: Optional[DoneFile] = None
    ) -> bool:
        """The end of a time point, behind its last frame and ahead of the next one's first. The record
        closes the time point there (``complete``: the acquisition got through it), and the view gets the
        marker ``(TIMEPOINT_MARKER, time_point, save_dir)`` with the state as it was exactly there.
        ``done``: the ``.done`` marker of the time point's folder, which is then written when the time point's
        copy of the mosaic record is in the folder. False when the mosaic is stopped: nothing was taken, and
        ``done`` is the caller's to write."""
        item = _TimePointEnd((TIMEPOINT_MARKER, time_point, save_dir), int(time_point), bool(complete), done)
        self._watch(item)
        return self._put(item)

    def submit_plate_layout(self, plate_view_init, replay: Optional[int] = None) -> None:
        """The plate of an acquisition that starts, or (``replay``) of a record that is being read back."""
        self._put(_PlateLayout(plate_view_init, replay))

    def submit_clear(self) -> int:
        """Forget everything handed in before this (the plate stays). Returns a number that states carry from
        the moment the clear is in them (``MosaicState.clear_token``), so that a view need not wait for it:
        it empties itself at once and shows no state with a smaller number."""
        with self._lock:
            self._clear_tokens += 1
            token = self._clear_tokens
            self._replay += 1  # a record being read back does not fill the mosaic up again
        self._put(_Clear(token))
        return token

    def submit_marker(self, payload) -> None:
        """Mark a point in what is handed in (the end of a time point, say). The view gets ``payload`` from
        :meth:`take` together with the state as it was exactly there: everything before, nothing after."""
        self._put(_Marker(payload))

    def _put(self, item) -> bool:
        with self._lock:
            if self._stopped:
                return False
            self._queue.put(item)
        return True

    def flush(self, timeout: Optional[float] = 10.0) -> bool:
        """Wait until everything handed in so far is in the published state. For callers that want the old
        behaviour of a tile being there when the call returns; an acquisition does not use it."""
        with self._lock:
            stopped = self._stopped
        if stopped or threading.current_thread() is self._thread or not self._thread.is_alive():
            return True
        flush = _Flush()
        self._queue.put(flush)
        done = flush.done.wait(timeout)
        if not done:
            self._log.warning("The mosaic did not catch up in time.")
        return done

    def stop(self, timeout: Optional[float] = 10.0) -> None:
        """Deal with what was handed in, then end the thread. Later ``submit_*`` calls do nothing."""
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
            self._queue.put(_STOP)
        if timeout == 0:
            return  # told to stop; not waited for
        self._thread.join(timeout)
        if self._thread.is_alive():
            self._log.warning("The mosaic ingestion thread did not stop in time.")

    # --- The view ---

    def set_listener(self, listener: Optional[Callable[[], None]]) -> None:
        """``listener()`` is called, on the ingestion thread, when there is something to :meth:`take`. Not
        again until it has been taken, so a slow view gets one call however much came in."""
        with self._lock:
            self._listener = listener

    def take(self) -> Tuple[Optional[MosaicState], Dict[str, Optional[List[Rect]]], List[Tuple[object, MosaicState]]]:
        """The latest state; per channel, the level-0 rectangles written since the last take (None: all of
        the channel); and the markers passed since then, each with the state at its place."""
        with self._lock:
            state, dirty, markers = self._state, self._dirty, self._markers
            self._dirty, self._markers = {}, []
            self._told = False
        return state, dirty, markers

    def backlog(self) -> Tuple[int, int]:
        """Bytes of (full, shrunk) frames handed in and not yet dealt with."""
        with self._lock:
            return self._raw_bytes, self._reduced_bytes

    # --- The thread ---

    def _run(self) -> None:
        last_publish = 0.0
        while True:
            item = self._queue.get()
            if item is _STOP:
                try:
                    self._model.finish_tiles()
                except Exception:
                    self._log.exception("Could not finish the mosaic's last tiles.")
                self._after_stop()
                break
            try:
                self._handle(item)
            except Exception:
                # One bad frame must not end the mosaic for the rest of the run.
                self._log.exception("Could not bring an item into the mosaic.")
                for done in _done_files_of(item):
                    done.write()  # whatever went wrong here, the folder is not kept waiting for it
            now = time.monotonic()
            if isinstance(item, (_Flush, _Marker)) or self._queue.empty() or now - last_publish >= PUBLISH_INTERVAL_S:
                try:
                    state = self._publish()
                except Exception:
                    self._log.exception("Could not publish the mosaic's state.")
                    state = None
                last_publish = time.monotonic()
                if isinstance(item, _Marker) and state is not None and self._keep_stores:
                    # With nothing to view there is no view to take the markers: none are kept.
                    with self._lock:
                        self._markers.append((item.payload, state))
                    self._tell()
            if isinstance(item, _Flush):
                item.done.set()

    def _after_stop(self) -> None:
        """What was handed in just as the mosaic was stopped is not dealt with. Nobody is left waiting for
        it: a folder's ``.done`` is written, a flush is answered."""
        while True:
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                return
            for done in _done_files_of(item):
                done.write()
            if isinstance(item, _Flush):
                item.done.set()

    def _handle(self, item) -> None:
        if isinstance(item, TileInput):
            try:
                if not item.from_record or self._replay_wanted(item.replay):
                    self._model.add_tile(item)
            finally:
                with self._lock:
                    if item.from_record:
                        self._replay_bytes -= item.image.nbytes
                    elif item.reduced:
                        self._reduced_bytes -= item.image.nbytes
                    else:
                        self._raw_bytes -= item.image.nbytes
        elif isinstance(item, _PlateLayout):
            if item.replay is not None:
                if self._replay_wanted(item.replay):
                    self._model.set_plate_layout(item.init)
                return
            self._model.set_plate_layout(item.init)
            if self._recording:
                self.recorder.set_meta(plate=plate_init_to_dict(item.init))
        elif isinstance(item, _RunStart):
            self._model.start_run(item.overview_plan)
        elif isinstance(item, _Clear):
            self._model.clear(by_hand=True)
            self._model.clear_token = item.token
        elif isinstance(item, _TimePointEnd):
            self._model.finish_tiles()
            if self._recording:
                self.recorder.end_time_point(item.time_point, complete=item.complete, done=item.done)
            elif item.done is not None:
                item.done.write()  # no record whose copy it could wait for
        elif isinstance(item, _LeftOut):
            self._record(item.tile)
        elif isinstance(item, _Begin):
            self._model.finish_tiles()  # of whatever came before: not this acquisition's
            if self.recorder is not None:
                self._recording = True
                self._model.run_source = (item.info.entry_id, item.info.folder or "")
                self.recorder.begin(item.info)
        elif isinstance(item, _End):
            self._model.finish_tiles()
            self._model.run_source = None
            if self._recording:
                self.recorder.end(item.outcome, done=item.done, time_points=item.time_points)
            else:
                for done in _done_files_of(item):
                    done.write()
            self._recording = False

    def _replay_wanted(self, replay: Optional[int]) -> bool:
        with self._lock:
            return replay is None or replay == self._replay

    def _record(self, tile: RecordTile) -> None:
        if self._recording:
            self.recorder.add(tile)

    def _publish(self) -> MosaicState:
        state, rects = self._model.publish()
        with self._lock:
            previous = self._state
            self._state = state
            if previous is not None and (
                previous.data_epoch != state.data_epoch or previous.layers_epoch != state.layers_epoch
            ):
                # Emptied in between: whatever the view copied is stale, in every channel.
                self._dirty = {name: None for name in state.channels}
            for name, new in rects.items():
                have = self._dirty.get(name, [])
                if have is None:
                    continue
                have = have + new
                self._dirty[name] = have if len(have) <= MAX_DIRTY_RECTS else None
        self._tell()
        return state

    def _tell(self) -> None:
        with self._lock:
            listener = self._listener
            if listener is None or self._told:
                return  # nobody to tell, or told already: the take that is coming gets this too
            self._told = True
        try:
            listener()
        except Exception:
            # The view may be gone (its Qt object deleted) while frames still arrive.
            self._log.debug("The mosaic's listener failed.", exc_info=True)


def _input_from(tile: RecordTile, target_pixel_size_um: float) -> TileInput:
    in_plate = tile.well_origin_mm is not None
    return TileInput(
        image=tile.image,
        x_mm=tile.x_mm,
        y_mm=tile.y_mm,
        channel_name=tile.channel,
        source_pixel_size_um=tile.pixel_size_um,
        target_pixel_size_um=target_pixel_size_um,
        well_id=tile.region if in_plate else "",
        well_row=tile.well_row,
        well_col=tile.well_col,
        well_origin_mm=tile.well_origin_mm,
        time_point=tile.time_point,
        region=tile.region,
        fov=tile.fov,
        captured_at=tile.captured_at,
        raw_dir=tile.raw_dir,
        raw_file_id=tile.raw_file_id,
        footprint_um=tile.footprint_um,
    )


def _fit_to_footprint(image: np.ndarray, footprint_um: Tuple[float, float], target_pixel_size_um: float) -> np.ndarray:
    """A tile that was kept reduced, at the mosaic's pixel size and covering exactly what it covered when it was
    acquired: the same pixels its full detail covers, so that the one can lie over the other."""
    height = pixels_to_cover(footprint_um[0] / target_pixel_size_um)
    width = pixels_to_cover(footprint_um[1] / target_pixel_size_um)
    if (height, width) == tuple(image.shape[:2]):
        return image
    enlarging = height >= image.shape[0] and width >= image.shape[1]
    fitted = cv2.resize(image, (width, height), interpolation=cv2.INTER_LINEAR if enlarging else cv2.INTER_AREA)
    return fitted if fitted.dtype == image.dtype else fitted.astype(image.dtype)


class _ReadBack:
    """The tiles of one record file on their way into a mosaic."""

    def __init__(self, ingest, target_pixel_size_um, should_stop, replay, source):
        self.ingest, self.target, self.should_stop = ingest, target_pixel_size_um, should_stop
        self.replay = ingest.replay_number() if replay is None else replay
        self.source = source
        self.count = 0
        self._plate_said = False

    def hand_in(self, tile: RecordTile, meta: Mapping) -> bool:
        """False when the reading back is over. A tile without pixels is passed by."""
        if self.should_stop is not None and self.should_stop():
            return False
        if tile.image is None:
            return True
        if not self._plate_said:
            # With the first tile there is to show, not before: a record with nothing in it changes nothing
            # in the mosaic, the plate it lays its wells out on included.
            self._plate_said = True
            plate = meta.get("plate")
            if plate:
                self.ingest.submit_plate_layout(RecordedPlate(plate), self.replay)
        target = float(self.target or meta.get("target_pixel_size_um") or control._def.MOSAIC_VIEW_TARGET_PIXEL_SIZE_UM)
        tile_in = replace(_input_from(tile, target), source=self.source)
        if not self.ingest.submit_recorded(tile_in, self.should_stop, self.replay):
            return False
        self.count += 1
        return True


def replay_record(
    record: MosaicRecord,
    time_point: int,
    ingest: MosaicIngest,
    target_pixel_size_um: Optional[float] = None,
    should_stop: Optional[Callable[[], bool]] = None,
    replay: Optional[int] = None,
    source: Optional[Tuple[str, str]] = None,
) -> int:
    """Bring a time point of a record into a mosaic, in the order it was written: into an empty mosaic, that
    gives the tiles of the time point as the acquisition showed them. (The view an acquisition ran in may have
    held more: earlier acquisitions, and of an earlier time point whatever the later one's tiles, a pixel
    or two to the side, did not cover.) Waits for the mosaic to keep up, so call it from a thread that may
    wait. Returns the number of tiles handed in. Tiles the record has no pixels of are left out.

    The reading back ends when an acquisition starts, the mosaic is cleared or ``ingest.begin_replay()`` is
    called for another record (``replay``: the number it gave for this one; when not given, this joins the
    reading back that is under way, so that time points can be read back one after the other)."""
    reader = _ReadBack(ingest, target_pixel_size_um or record.target_pixel_size_um, should_stop, replay, source)
    for tile in record.tiles(time_point):
        if not reader.hand_in(tile, record.meta):
            break
    return reader.count


def replay_file(
    path,
    time_point: int,
    ingest: MosaicIngest,
    target_pixel_size_um: Optional[float] = None,
    should_stop: Optional[Callable[[], bool]] = None,
    replay: Optional[int] = None,
    source: Optional[Tuple[str, str]] = None,
) -> Tuple[int, dict]:
    """:func:`replay_record` for a record file that is not kept open: its tiles are read in parts, and the
    file is closed while the mosaic takes each part in. For a record in an acquisition's folder, which
    another program may be about to take away. Returns the number of tiles handed in and the record's meta."""
    reader = _ReadBack(ingest, target_pixel_size_um, should_stop, replay, source)
    after, meta = 0, {}
    while True:
        tiles, meta, more = read_tiles(path, time_point, after)
        for tile in tiles:
            after = tile.seq
            if not reader.hand_in(tile, meta):
                return reader.count, meta
        if not more:
            return reader.count, meta


def replay_with_detail(
    local_copy_path,
    detail_path,
    time_point: int,
    ingest: MosaicIngest,
    target_pixel_size_um: Optional[float] = None,
    should_stop: Optional[Callable[[], bool]] = None,
    replay: Optional[int] = None,
    source: Optional[Tuple[str, str]] = None,
) -> Tuple[int, dict]:
    """Bring a time point into a mosaic from its two records at once: the tiles in the order they were
    written, each with its full detail when ``detail_path`` has its pixels and as the local copy keeps it
    otherwise (the disk was behind when it was recorded, or its frame came after the time point's folder had
    been handed over). So a tile always lies over the ones acquired before it, whichever file it is read
    from. Neither file is kept open. Returns the number of tiles handed in and the record's meta."""

    def key(tile: RecordTile):
        return (tile.region, tile.fov, tile.channel)

    with MosaicRecord(detail_path) as record:
        in_detail = {key(tile) for tile in record.tiles(time_point, pixels=False) if tile.has_pixels}
    with MosaicRecord(local_copy_path) as record:
        order = [(tile.seq, key(tile)) for tile in record.tiles(time_point, pixels=False) if tile.has_pixels]
        local_copy_meta = record.meta
    position = {tile_key: index for index, (_, tile_key) in enumerate(order)}
    local_copy_only = [(index, seq) for index, (seq, tile_key) in enumerate(order) if tile_key not in in_detail]
    reader = _ReadBack(ingest, target_pixel_size_um, should_stop, replay, source)
    taken = 0  # of local_copy_only

    def from_local_copy(before: int) -> bool:
        """Hand in, from the local copy, the tiles only it has that were written before the one at ``before``."""
        nonlocal taken
        while taken < len(local_copy_only) and local_copy_only[taken][0] < before:
            seqs = []
            while taken < len(local_copy_only) and local_copy_only[taken][0] < before and len(seqs) < 32:
                seqs.append(local_copy_only[taken][1])
                taken += 1
            with MosaicRecord(local_copy_path) as record:
                tiles = list(record.tiles(time_point, seqs=seqs))
            for tile in tiles:
                if not reader.hand_in(tile, local_copy_meta):
                    return False
        return True

    after, more, meta = 0, True, local_copy_meta
    while more:
        tiles, meta, more = read_tiles(detail_path, time_point, after)
        for tile in tiles:
            after = tile.seq
            if tile.image is None:
                continue
            at = position.get(key(tile))
            if at is not None and not from_local_copy(at):
                return reader.count, meta
            if not reader.hand_in(tile, meta):
                return reader.count, meta
    from_local_copy(len(order))
    return reader.count, meta


def replay_sources(
    sources,
    ingest: MosaicIngest,
    plan_for: Callable[[Optional[str], Optional[str], bool], List[Tuple[int, str]]],
    target_pixel_size_um: Optional[float] = None,
    should_stop: Optional[Callable[[], bool]] = None,
    replay: Optional[int] = None,
    progress: Optional[Callable[[dict], None]] = None,
) -> dict:
    """Bring recorded acquisitions back into a mosaic: ``sources`` are ``(entry id, folder)`` in the order
    they were drawn in, ``plan_for(folder, entry_id, detail)`` says which record files show one
    (:func:`control.core.mosaic_record.plan_for_folder`). It joins what the mosaic holds, as new scans would.

    Twice over: first from what this computer has of each (the local copies), which is quick and asks nothing of
    the acquisitions' folders; then, from the first acquisition that has more than that, again with the full
    detail (:func:`replay_with_detail`). Until the second pass is through, a detailed acquisition can lie
    over a later one where they overlap; at the end each lies as it was drawn. Waits for the mosaic to keep
    up: for a thread that may wait, and not while an acquisition runs (one that starts ends the reading back).

    Returns ``tiles`` (handed in by the first pass), ``detail_tiles`` (by the second), ``shown`` (the sources
    that had something to show), ``plate`` (whether any was of a plate) and ``stopped``. ``progress`` is
    called with the same, as far as it is known, when the first pass is through. The tiles are handed in,
    not yet shown: :meth:`MosaicIngest.flush` waits for that."""
    log = squid.logging.get_logger(__name__)
    if replay is None:
        replay = ingest.replay_number()
    sources = [(str(entry_id or ""), str(folder or "")) for entry_id, folder in sources]
    result = {"tiles": 0, "detail_tiles": 0, "shown": [], "plate": False, "stopped": False}

    def stopped() -> bool:
        return (should_stop is not None and should_stop()) or ingest.replay_number() != replay

    def read_back(source, key, read, path) -> bool:
        """Run ``read`` (which hands a file's tiles in) and count what it did. False when it could not."""
        try:
            count, meta = read()
        except (OSError, sqlite3.Error) as error:
            # A file that is gone (its folder was taken away), cannot be opened or breaks off part-way:
            # the others still show.
            log.info(f"The mosaic record {path} could not be read: {type(error).__name__}: {error}")
            return False
        except Exception:
            log.warning(f"Could not read the mosaic record {path}", exc_info=True)
            return False
        result[key] += count
        result["plate"] = result["plate"] or bool(meta.get("plate"))
        if count and source not in result["shown"]:
            result["shown"].append(source)
        return True

    def one_file(source, key, time_point, path) -> bool:
        return read_back(
            source,
            key,
            lambda: replay_file(path, time_point, ingest, target_pixel_size_um, stopped, replay, source),
            path,
        )

    quick = []
    for source in sources:
        if stopped():
            break
        plan = plan_for(source[1] or None, source[0] or None, False)
        quick.append(plan)
        for time_point, path in plan:
            if stopped():
                break
            one_file(source, "tiles", time_point, path)
    if progress is not None:
        progress(dict(result, shown=list(result["shown"]), stopped=stopped()))
    full = []
    for source in sources:
        if stopped():
            break
        full.append(plan_for(source[1] or None, source[0] or None, True))
    first = next((i for i, plan in enumerate(full) if plan != quick[i]), None) if len(full) == len(sources) else None
    for index in range(first if first is not None else len(sources), len(sources)):
        source = sources[index]
        files: Dict[int, List[str]] = {}  # time point -> its local copy (when this computer has one), its detail
        for time_point, path in full[index]:
            files.setdefault(time_point, []).append(path)
        for time_point, paths in files.items():
            if stopped():
                break
            if len(paths) > 1:
                merged = read_back(
                    source,
                    "detail_tiles",
                    lambda: replay_with_detail(
                        paths[0], paths[-1], time_point, ingest, target_pixel_size_um, stopped, replay, source
                    ),
                    paths[-1],
                )
                if not merged and not stopped():
                    one_file(source, "detail_tiles", time_point, paths[0])  # in its place among the others
            else:
                one_file(source, "detail_tiles", time_point, paths[0])
    result["stopped"] = stopped()
    return result


def render_record(
    record: MosaicRecord,
    time_point: int,
    max_side: int = 1024,
    should_stop: Optional[Callable[[], bool]] = None,
) -> Dict[str, np.ndarray]:
    """One image per channel of a time point of a record, about ``max_side`` pixels on its longer side: the
    plate (each well in its slot) when the acquisition was of wells, else everything where it is on the stage.
    Made at that size from the start, so a plate of thousands of tiles costs little memory."""
    target = float(record.target_pixel_size_um or control._def.MOSAIC_VIEW_TARGET_PIXEL_SIZE_UM)
    left = top = math.inf
    right = bottom = -math.inf
    in_plate = False
    for tile in record.tiles(time_point, pixels=False):
        if not tile.has_pixels:
            continue
        half_h = tile.size_px[0] * tile.pixel_size_um / 2000
        half_w = tile.size_px[1] * tile.pixel_size_um / 2000
        left, right = min(left, tile.x_mm - half_w), max(right, tile.x_mm + half_w)
        top, bottom = min(top, tile.y_mm - half_h), max(bottom, tile.y_mm + half_h)
        in_plate = in_plate or tile.well_origin_mm is not None
    if right < left:
        return {}
    extent_mm = max(right - left, bottom - top)
    plate = record.meta.get("plate")
    # A plate that gives its slots only in pixels cannot be laid out at another pixel size.
    in_plate = bool(in_plate and plate and plate.get("well_slot_size_mm"))
    if in_plate:
        slot_h, slot_w = plate["well_slot_size_mm"]
        extent_mm = max(int(plate["num_rows"]) * slot_h, int(plate["num_cols"]) * slot_w)
    pixel_size_um = max(target, extent_mm * 1000 / max(1, int(max_side)))

    model = MosaicModel()
    model.pixel_size_mm = pixel_size_um / 1000  # what the plate's slots are laid out at
    if in_plate:
        model.set_plate_layout(RecordedPlate(plate))
    for tile in record.tiles(time_point):
        if should_stop is not None and should_stop():
            return {}
        if tile.image is not None:
            model.add_tile(_input_from(tile, pixel_size_um))
    state, _ = model.publish()
    if state.bounds is None:
        return {}
    layout = state.plate_layout() if in_plate else None
    if layout is not None and layout.wells:
        height, width = layout.exact_shape
        return {name: layout.read(source, 0, 0, height, 0, width) for name, source in state.channels.items()}
    return {name: source.read(0, *state.bounds) for name, source in state.channels.items()}
