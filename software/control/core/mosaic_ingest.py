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
import threading
import time
from dataclasses import asdict, dataclass, is_dataclass, replace
from typing import Callable, Dict, List, Mapping, Optional, Tuple

import numpy as np

import control._def
import squid.logging
from control.core.mosaic_record import MosaicRecord, MosaicRecorder, RecordTile, RunInfo
from control.core.mosaic_tile_store import PlateLayout, Rect, StoreSnapshot, TileStore, nearest_pixel, tile_origin
from control.core.mosaic_utils import parse_well_id, resample_tile_to_pixel_size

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

    @classmethod
    def from_init(cls, plate_view_init) -> "PlateConfig":
        slot_size_mm = getattr(plate_view_init, "well_slot_size_mm", None)
        return cls(
            num_rows=int(plate_view_init.num_rows),
            num_cols=int(plate_view_init.num_cols),
            fov_grid_shape=tuple(plate_view_init.fov_grid_shape) if plate_view_init.fov_grid_shape else (1, 1),
            slot_size_mm=tuple(float(n) for n in slot_size_mm) if slot_size_mm else None,
            slot_shape_given=tuple(int(n) for n in plate_view_init.well_slot_shape),
            well_ids=frozenset(plate_view_init.well_ids) if plate_view_init.well_ids else frozenset(),
            scan_size_mm=tuple(float(n) for n in slot_size_mm) if slot_size_mm else None,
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

    def plate_layout(self) -> Optional[PlateLayout]:
        return build_plate_layout(self.plate, self.well_origins_mm, self.well_cells, self.pixel_size_mm)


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


@dataclass
class _Stack:
    """The planes of one field of view and channel, projected so far. What the mosaic shows and what the
    acquisition's record keeps are both this image, so a mosaic rebuilt from the record is the one that was
    on screen."""

    key: Optional[tuple]  # (time point, region, fov), when the frames say
    first: TileInput  # the first plane: its position is the tile's
    image: np.ndarray
    pixel_size_um: float
    planes: int = 1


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
        stack = self._add_plane(tile, image, pixel_size_um)
        if not self.keep_stores:
            return
        image, tile = stack.image, stack.first
        if stack.pixel_size_um != tile.target_pixel_size_um:
            image = resample_tile_to_pixel_size(image, stack.pixel_size_um, tile.target_pixel_size_um)
        pixel_size_mm = tile.target_pixel_size_um / 1000
        # Only a change to the target itself (Preferences) forces a clear: objective and binning never do.
        if self.stores and not math.isclose(self.pixel_size_mm, pixel_size_mm):
            self._log.info("Mosaic target pixel size changed; clearing canvas.")
            self.clear()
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
        self.latest_tile_in_plate = tile.well_origin_mm is not None and bool(tile.well_id)
        if self.latest_tile_in_plate:
            centre, tolerance_mm = self._scan_centre(tile.well_origin_mm, pixel_size_mm)
            known = self.well_centres_mm.get(tile.well_id)
            if known is not None and max(abs(known[0] - centre[0]), abs(known[1] - centre[1])) > tolerance_mm:
                # The well is now scanned somewhere else on the stage (a recalibrated plate, say), and no
                # plate layout announced it. What is stored belongs to the old positions.
                self._log.info(f"Well {tile.well_id} moved on the stage; clearing the mosaic of the earlier scan.")
                self.clear_data()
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

    def _add_plane(self, tile: TileInput, image: np.ndarray, pixel_size_um: float) -> _Stack:
        """Bring a plane into the projection of its field of view, starting a new one when it is not a later
        plane of the field of view at hand. A plane never joins the pixels of another field of view."""
        name = tile.channel_name
        stack = self._stacks.get(name)
        key = (int(tile.time_point), tile.region or tile.well_id, int(tile.fov)) if tile.fov is not None else None
        later_plane = stack is not None and (tile.combine == "max" or tile.z_index > 0)
        if later_plane and stack.key == key and stack.image.shape == image.shape and stack.image.dtype == image.dtype:
            near = 2 * tile.target_pixel_size_um / 1000
            first = stack.first
            if key is not None or (abs(tile.x_mm - first.x_mm) <= near and abs(tile.y_mm - first.y_mm) <= near):
                # A new array each time: the one before may be on its way to the record.
                stack.image = np.maximum(stack.image, image) if tile.combine == "max" else image
                stack.planes += 1
                return stack
        self._finish_stack(name)
        stack = self._stacks[name] = _Stack(key=key, first=tile, image=image, pixel_size_um=pixel_size_um)
        return stack

    def _finish_stack(self, channel_name: str) -> None:
        stack = self._stacks.pop(channel_name, None)
        if stack is None or self.record is None or stack.first.from_record:
            return
        tile = stack.first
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
                captured_at=tile.captured_at,
                raw_dir=tile.raw_dir,
                raw_file_id=tile.raw_file_id,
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
            for well_id, origin in planned_origins.items():
                known = self.well_centres_mm.get(well_id)
                centre, tolerance_mm = self._scan_centre(origin, pixel_size_mm)
                if known is not None and max(abs(known[0] - centre[0]), abs(known[1] - centre[1])) > tolerance_mm:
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

    def clear(self) -> None:
        """Forget everything but the plate."""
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


@dataclass
class _Clear:
    token: int


@dataclass
class _TimePointEnd(_Marker):
    time_point: int = 0
    complete: bool = True


@dataclass
class _Begin:
    info: RunInfo


@dataclass
class _End:
    outcome: str


@dataclass
class _LeftOut:
    tile: RecordTile


def plate_init_to_dict(plate_view_init) -> dict:
    """A ``PlateViewInit`` as it goes into an acquisition's record."""
    if is_dataclass(plate_view_init):
        return asdict(plate_view_init)
    names = ("num_rows", "num_cols", "well_slot_shape", "fov_grid_shape", "well_ids", "well_slot_size_mm")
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
        target_pixel_size_um = float(control._def.MOSAIC_VIEW_TARGET_PIXEL_SIZE_UM)
        image = update.image
        # The first z-plane of a FOV always replaces, so a new timepoint starts fresh.
        combine = (
            "max"
            if control._def.MOSAIC_Z_PROJECTION is control._def.ZProjectionMode.MIP and update.z_index > 0
            else "replace"
        )
        with self._lock:
            if self._stopped:
                return False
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
            if shrinks:
                image = resample_tile_to_pixel_size(image, source_pixel_size_um, target_pixel_size_um)
            with self._lock:
                fits = shrinks and (
                    self._reduced_bytes == 0 or self._reduced_bytes + image.nbytes <= self.reduced_backlog_bytes
                )
                if fits:
                    self._reduced_bytes += image.nbytes
                    self.tiles_reduced_by_sender += 1
                else:
                    self.tiles_dropped += 1
                    dropped = self.tiles_dropped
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

    def submit_recorded(self, tile: TileInput, should_stop: Optional[Callable[[], bool]] = None) -> bool:
        """Hand in a tile read back from a record. Unlike :meth:`submit_tile` this waits while the mosaic is
        behind: it is for the thread that reopens a record, never for an acquisition."""
        while True:
            with self._lock:
                if self._stopped:
                    return False
                if self._raw_bytes == 0 or self._raw_bytes + tile.image.nbytes <= self.raw_backlog_bytes:
                    self._raw_bytes += tile.image.nbytes
                    break
            if should_stop is not None and should_stop():
                return False
            time.sleep(0.005)
        self._queue.put(replace(tile, reduced=False, from_record=True))
        return True

    def submit_begin(self, info: RunInfo) -> None:
        """An acquisition starts: from here to :meth:`submit_end` the tiles go to its record."""
        self._put(_Begin(info))

    def submit_end(self, outcome: str = "finished") -> None:
        self._put(_End(outcome))

    def submit_timepoint_end(self, time_point: int, save_dir: Optional[str], complete: bool = True) -> None:
        """The end of a time point, behind its last frame and ahead of the next one's first. The record
        closes the time point there (``complete``: the acquisition got through it), and the view gets the
        marker ``(TIMEPOINT_MARKER, time_point, save_dir)`` with the state as it was exactly there."""
        self._put(_TimePointEnd((TIMEPOINT_MARKER, time_point, save_dir), int(time_point), bool(complete)))

    def submit_plate_layout(self, plate_view_init) -> None:
        self._put(_PlateLayout(plate_view_init))

    def submit_clear(self) -> int:
        """Forget everything handed in before this (the plate stays). Returns a number that states carry from
        the moment the clear is in them (``MosaicState.clear_token``), so that a view need not wait for it:
        it empties itself at once and shows no state with a smaller number."""
        with self._lock:
            self._clear_tokens += 1
            token = self._clear_tokens
        self._put(_Clear(token))
        return token

    def submit_marker(self, payload) -> None:
        """Mark a point in what is handed in (the end of a time point, say). The view gets ``payload`` from
        :meth:`take` together with the state as it was exactly there: everything before, nothing after."""
        self._put(_Marker(payload))

    def _put(self, item) -> None:
        with self._lock:
            if self._stopped:
                return
        self._queue.put(item)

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
                break
            try:
                self._handle(item)
            except Exception:
                # One bad frame must not end the mosaic for the rest of the run.
                self._log.exception("Could not bring an item into the mosaic.")
            now = time.monotonic()
            if isinstance(item, (_Flush, _Marker)) or self._queue.empty() or now - last_publish >= PUBLISH_INTERVAL_S:
                try:
                    state = self._publish()
                except Exception:
                    self._log.exception("Could not publish the mosaic's state.")
                    state = None
                last_publish = time.monotonic()
                if isinstance(item, _Marker) and state is not None:
                    with self._lock:
                        self._markers.append((item.payload, state))
                    self._tell()
            if isinstance(item, _Flush):
                item.done.set()

    def _handle(self, item) -> None:
        if isinstance(item, TileInput):
            try:
                self._model.add_tile(item)
            finally:
                with self._lock:
                    if item.reduced:
                        self._reduced_bytes -= item.image.nbytes
                    else:
                        self._raw_bytes -= item.image.nbytes
        elif isinstance(item, _PlateLayout):
            self._model.set_plate_layout(item.init)
            if self._recording:
                self.recorder.set_meta(plate=plate_init_to_dict(item.init))
        elif isinstance(item, _Clear):
            self._model.clear()
            self._model.clear_token = item.token
        elif isinstance(item, _TimePointEnd):
            self._model.finish_tiles()
            if self._recording:
                self.recorder.end_time_point(item.time_point, complete=item.complete)
        elif isinstance(item, _LeftOut):
            self._record(item.tile)
        elif isinstance(item, _Begin):
            self._model.finish_tiles()  # of whatever came before: not this acquisition's
            if self.recorder is not None:
                self._recording = True
                self.recorder.begin(item.info)
        elif isinstance(item, _End):
            self._model.finish_tiles()
            if self._recording:
                self.recorder.end(item.outcome)
            self._recording = False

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
    )


def replay_record(
    record: MosaicRecord,
    time_point: int,
    ingest: MosaicIngest,
    target_pixel_size_um: Optional[float] = None,
    should_stop: Optional[Callable[[], bool]] = None,
) -> int:
    """Bring a time point of a record into a mosaic, in the order it was written: the mosaic is then what it
    was when the acquisition ran. Waits for the mosaic to keep up, so call it from a thread that may wait.
    Returns the number of tiles handed in. Tiles the record has no pixels of are left out."""
    target = float(target_pixel_size_um or record.target_pixel_size_um or control._def.MOSAIC_VIEW_TARGET_PIXEL_SIZE_UM)
    plate = record.meta.get("plate")
    if plate:
        ingest.submit_plate_layout(RecordedPlate(plate))
    count = 0
    for tile in record.tiles(time_point):
        if should_stop is not None and should_stop():
            break
        if tile.image is None:
            continue
        if not ingest.submit_recorded(_input_from(tile, target), should_stop):
            break
        count += 1
    return count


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
