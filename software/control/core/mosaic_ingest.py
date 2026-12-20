"""Brings camera frames into the mosaic's tile stores on a thread of its own. No Qt, no napari.

* :class:`MosaicModel` holds the stores and decides what each tile does to them (where it goes, when an
  earlier scan has to be emptied first). One thread uses it.
* :class:`MosaicState` is what a model held at one moment. It never changes, so any thread may read it.
* :class:`MosaicIngest` is the thread. An acquisition hands it frames and returns at once; the view is told
  that there is something new and takes the latest state when it gets to it.

The point of the split: the acquisition never waits for the view, the view does a bounded amount of work per
redraw however fast frames come, and the frames that wait in between are bounded in memory.
"""

import math
import queue
import threading
import time
from dataclasses import dataclass
from typing import Callable, Dict, List, Mapping, Optional, Tuple

import numpy as np

import control._def
import squid.logging
from control.core.mosaic_tile_store import PlateLayout, Rect, StoreSnapshot, TileStore, nearest_pixel, tile_origin
from control.core.mosaic_utils import parse_well_id, resample_tile_to_pixel_size

# A well's slot is this much larger, on every side, than the planned scan of the well: the stage is read back a few
# micrometres off the planned position, and a tile must not lose its edge to the slot boundary.
PLATE_SLOT_MARGIN_UM = 10.0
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
    """The plate an acquisition lays its wells out on, as its ``PlateViewInit`` gives it."""

    num_rows: int
    num_cols: int
    fov_grid_shape: Tuple[int, int]
    slot_size_mm: Optional[Tuple[float, float]]  # (height, width) of a well's scan
    slot_shape_given: Tuple[int, int]  # slot in pixels, when no size in mm is given
    well_ids: frozenset

    @classmethod
    def from_init(cls, plate_view_init) -> "PlateConfig":
        slot_size_mm = getattr(plate_view_init, "well_slot_size_mm", None)
        return cls(
            num_rows=int(plate_view_init.num_rows),
            num_cols=int(plate_view_init.num_cols),
            fov_grid_shape=tuple(plate_view_init.fov_grid_shape) if plate_view_init.fov_grid_shape else (1, 1),
            slot_size_mm=tuple(slot_size_mm) if slot_size_mm else None,
            slot_shape_given=tuple(int(n) for n in plate_view_init.well_slot_shape),
            well_ids=frozenset(plate_view_init.well_ids) if plate_view_init.well_ids else frozenset(),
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


class MosaicModel:
    """The stores, and what each tile does to them. Not thread safe: one thread calls it, others read what
    :meth:`publish` returns."""

    def __init__(self):
        self._log = squid.logging.get_logger(self.__class__.__name__)
        self.stores: Dict[str, TileStore] = {}
        self.pixel_size_mm: Optional[float] = None  # the target pixel size, fixed at the first tile
        self.dtype = None
        self.plate: Optional[PlateConfig] = None
        # The plate and where its wells are scanned, from the latest plate layout. A different one means the
        # next run scans other wells or other positions in them, and the stores are emptied.
        self._plate_key = None
        self.well_origins_mm: Dict[str, Tuple[float, float]] = {}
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
        if not tile.reduced:
            # Every tile is resampled to EXACTLY the target pixel size, so tiles from any magnification
            # share one grid and coexist, in both views.
            image = resample_tile_to_pixel_size(image, tile.source_pixel_size_um, tile.target_pixel_size_um)
        pixel_size_mm = tile.target_pixel_size_um / 1000
        # Only a change to the target itself (Preferences) forces a clear: objective and binning never do.
        if self.stores and not math.isclose(self.pixel_size_mm, pixel_size_mm):
            self._log.info("Mosaic target pixel size changed; clearing canvas.")
            self.clear()
        if not self.stores:
            self.pixel_size_mm = pixel_size_mm
            self.dtype = image.dtype
        else:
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
            origin = (float(tile.well_origin_mm[0]), float(tile.well_origin_mm[1]))
            known = self.well_origins_mm.get(tile.well_id)
            if known is not None and max(abs(known[0] - origin[0]), abs(known[1] - origin[1])) > pixel_size_mm / 2:
                # The well is now scanned somewhere else on the stage (a recalibrated plate, say), and no
                # plate layout announced it. What is stored belongs to the old positions.
                self._log.info(f"Well {tile.well_id} moved on the stage; clearing the mosaic of the earlier scan.")
                self.clear_data()
                known = None
            if known is None:
                self.well_origins_mm[tile.well_id] = origin
                self.well_cells[tile.well_id] = (int(tile.well_row), int(tile.well_col))
                self._wells_changed = True

        # The tile's top-left pixel on the stage's pixel grid.
        row = tile_origin(tile.y_mm, image.shape[0], pixel_size_mm)
        col = tile_origin(tile.x_mm, image.shape[1], pixel_size_mm)
        rect = store.write(row, col, image, tile.combine)
        if rect is not None:
            self._changed.add(channel_name)
            self._rects.setdefault(channel_name, []).append(rect)

    def set_plate_layout(self, plate_view_init) -> None:
        """Take the plate of a plate-based acquisition, at its start.

        The stores are emptied whenever the layout differs from the previous run's: slot size, well
        coverage, the per-well FOV grid shape, or where on the stage the wells are scanned. A slot shows
        the part of the stage its well's scan covers, so a run that scans other wells or other positions
        would otherwise show the old run's tiles around the new ones. A run with the same layout writes
        over the previous one in place.
        """
        plate = PlateConfig.from_init(plate_view_init)
        planned_origins = getattr(plate_view_init, "well_origins_mm", None) or {}
        if plate != self.plate:
            self.plate = plate
        pixel_size_mm = self.pixel_size_mm or float(control._def.MOSAIC_VIEW_TARGET_PIXEL_SIZE_UM) / 1000
        slot_shape, _ = plate_slot(plate, pixel_size_mm)
        if plate.num_rows * slot_shape[0] <= 0 or plate.num_cols * slot_shape[1] <= 0:
            return
        key = (plate, tuple(sorted((well, round(x, 6), round(y, 6)) for well, (x, y) in planned_origins.items())))
        if key != self._plate_key:
            self._plate_key = key
            self.plate_epoch += 1
            self.clear_data()
        # Where each well will be scanned, when the acquisition says: the plate is then laid out before the
        # first tile, and does not change as wells come in.
        for well_id, origin in planned_origins.items():
            try:
                cell = parse_well_id(well_id)
            except (ValueError, TypeError):
                continue
            self.well_origins_mm[well_id] = (float(origin[0]), float(origin[1]))
            self.well_cells[well_id] = cell
            self._wells_changed = True

    def clear_data(self) -> None:
        """Empty every store and keep the channels (their layers keep contrast and visibility)."""
        for store in self.stores.values():
            store.clear()
        self.data_epoch += 1
        self._changed.update(self.stores)
        self._rects.clear()
        self.well_origins_mm.clear()
        self.well_cells.clear()
        self._wells_changed = True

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
            self._wells_published = (dict(self.well_origins_mm), dict(self.well_cells))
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


_STOP = object()


class MosaicIngest:
    """The thread that owns a :class:`MosaicModel`.

    ``submit_*`` may be called from any thread and never wait for the mosaic: they are how an acquisition
    feeds it. What is handed in is dealt with in the order it came. The view calls :meth:`take` when the
    listener tells it there is something new (or after :meth:`flush`, to see everything handed in so far).
    """

    def __init__(self, raw_backlog_bytes: int = RAW_BACKLOG_BYTES, reduced_backlog_bytes: int = REDUCED_BACKLOG_BYTES):
        self._log = squid.logging.get_logger(self.__class__.__name__)
        self.raw_backlog_bytes = int(raw_backlog_bytes)
        self.reduced_backlog_bytes = int(reduced_backlog_bytes)
        self._model = MosaicModel()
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
        if not raw:
            # Too many full frames wait already. Shrinking this one here costs the caller a millisecond
            # or two; holding it whole would cost memory without bound.
            image = resample_tile_to_pixel_size(image, source_pixel_size_um, target_pixel_size_um)
            with self._lock:
                fits = self._reduced_bytes == 0 or self._reduced_bytes + image.nbytes <= self.reduced_backlog_bytes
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
                well_id=getattr(update, "well_id", "") or "",
                well_row=update.well_row,
                well_col=update.well_col,
                well_origin_mm=update.well_origin_mm,
                reduced=not raw,
            )
        )
        return True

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
        elif isinstance(item, _Clear):
            self._model.clear()
            self._model.clear_token = item.token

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
