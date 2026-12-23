"""Sparse image pyramid for the mosaic view, and the layouts that show it. NumPy and OpenCV only: no Qt, no napari.

A :class:`TileStore` holds one channel on a pixel grid fixed to the stage: level-0 pixel (row, col) covers stage
y = row * pixel size, x = col * pixel size. Memory is taken in ``block`` x ``block`` pieces where tiles land, so it
follows the imaged area and not the bounding box, and nothing is reallocated when the scanned area grows. Each
tile is written to level 0 and averaged into every level above it (level n is 2**n times coarser).

A layout maps a rectangular canvas (what the viewer shows and what is saved) onto stores:

* :class:`FullLayout`: a window in stage space.
* :class:`PlateLayout`: one window per well, packed into a grid of equal slots.

Both read the same store, so the two views share one pixel grid and switching between them moves no pixels.
"""

import math
import threading
import weakref
from collections import deque
from dataclasses import dataclass
from typing import Deque, Dict, List, Optional, Sequence, Tuple

import cv2
import numpy as np

BLOCK = 256
# Blocks get their memory in pieces of about this size: 64 blocks of 16-bit pixels each.
SLAB_BYTES = 8 * 1024 * 1024
# Level 11 is 2048 times coarser than level 0: a canvas a metre across at 0.5 um per pixel still gets a top level
# of about a thousand pixels.
NUM_LEVELS = 12
# The coarsest level given to the viewer is the first whose longer side is at most this.
TOP_LEVEL_MAX_PX = 1024

Rect = Tuple[int, int, int, int]  # (row0, row1, col0, col1), ends exclusive

_CV2_AREA_DTYPES = (np.dtype(np.uint8), np.dtype(np.uint16), np.dtype(np.float32))


def nearest_pixel(value: float) -> int:
    """The pixel index nearest to ``value`` pixels, halves always up.

    Python's round() sends halves to the even neighbour, which places odd-sized tiles one step apart
    alternately a pixel too close and a pixel too far. The value is first rounded to a millionth of a pixel:
    a position in mm divided by the pixel size lands a hair off the half it stands for.
    """
    return int(math.floor(round(float(value), 6) + 0.5))


def tile_origin(center_mm: float, size_px: int, pixel_size_mm: float) -> int:
    """First pixel, along one axis, of a tile ``size_px`` long whose centre is at ``center_mm`` on the stage."""
    return nearest_pixel(center_mm / pixel_size_mm - size_px / 2)


def _halve(src: np.ndarray) -> np.ndarray:
    """Mean of each 2 x 2 group. ``src`` has even height and width."""
    h, w = src.shape[0] // 2, src.shape[1] // 2
    if src.dtype in _CV2_AREA_DTYPES:
        return cv2.resize(src, (w, h), interpolation=cv2.INTER_AREA)
    mean = src.reshape((h, 2, w, 2) + src.shape[2:]).mean(axis=(1, 3))
    if np.issubdtype(src.dtype, np.integer):
        mean = np.rint(mean)
    return mean.astype(src.dtype)


class _Slab:
    """One allocation that holds the pixels of many blocks."""

    __slots__ = ("data", "unused", "free", "live")

    def __init__(self, count: int, block_shape: Tuple[int, ...], dtype):
        self.data = np.zeros((count,) + block_shape, dtype)
        self.unused = 0  # slots from here on have never been handed out, so they are still zero
        self.free: List[int] = []  # slots handed out before and given back
        self.live = 0  # slots handed out now


class _Claim(weakref.ref):
    """Gives a block's slot back to the pool when the block's array ends.

    A block is the array ``slab.data[index]``, and holding that array is what keeps the slot: whoever reads or
    writes a block holds the array while doing it. A slice of the array does not keep the slot, so neither
    leaves this module: the readers copy the pixels out.

    The end of the array is used, and not a ``__del__`` of some object around it, because the garbage
    collector runs ``__del__`` on everything in a cycle before it knows whether something in the cycle was kept
    after all, and a snapshot kept that way would read slots already given to other blocks. An array is not
    tracked by the collector, so it ends when nothing refers to it and only then.
    """

    __slots__ = ("pool", "slab", "index")


# The claims on the slots in use, by id(). Kept here and not by the pools: what this refers to is never garbage,
# so the collector cannot take a pool or a slab apart while a block of theirs is still to end.
_claims: Dict[int, _Claim] = {}


def _slot_freed(claim: _Claim, _claims: Dict[int, _Claim] = _claims) -> None:
    # Only a claim that is in the table has a slot to give back: see _BlockPool.take.
    if _claims.pop(id(claim), None) is not None:
        claim.pool._give_back(claim.slab, claim.index)


class _BlockPool:
    """Where one store's blocks get their memory: slots cut from slabs of about ``SLAB_BYTES``.

    A block of its own from the heap costs more and more as a scan goes on. On Windows, allocating and freeing
    128 KiB pieces took 15 us at the start of a 1,400-position scan and over 200 us at its end, once the
    copies made for snapshots had left thousands of free pieces just too small for a block. A slab is large
    enough for the system to map it separately, and handing out a slot is a list operation.

    ``take`` is called by the store's thread. A block can be dropped on any thread (the view lets go of a
    snapshot on the GUI thread, a save on its worker), and by the garbage collector in the middle of anything,
    ``take`` included. So dropping a block only puts its slot on a queue; the slots are put back in their slabs
    by whoever gets the lock without waiting.
    """

    def __init__(self, block_shape: Tuple[int, ...], dtype):
        self._block_shape = block_shape
        self._dtype = dtype
        block_bytes = int(np.prod(block_shape, dtype=np.int64)) * dtype.itemsize
        self._per_slab = max(1, SLAB_BYTES // max(1, block_bytes))
        self._lock = threading.Lock()
        self._returned: Deque[Tuple[_Slab, int]] = deque()
        # The slabs with a slot to hand out, as the keys of a dict: the newest is used first. A slab with all
        # its slots handed out is in no list. Its blocks keep it alive.
        self._roomy: Dict[_Slab, None] = {}

    def take(self, zeroed: bool) -> np.ndarray:
        """A block no one else has. ``zeroed``: all zero; otherwise whatever its slot held last."""
        try:
            with self._lock:
                self._put_back()
                if self._roomy:
                    slab = next(reversed(self._roomy))
                else:
                    slab = _Slab(self._per_slab, self._block_shape, self._dtype)
                    self._roomy[slab] = None
                used_before = bool(slab.free)
                index = slab.free.pop() if used_before else slab.unused
                if not used_before:
                    slab.unused += 1
                slab.live += 1
                if not slab.free and slab.unused == self._per_slab:
                    del self._roomy[slab]
                claim = None
                try:
                    block = slab.data[index]
                    claim = _Claim(block, _slot_freed)
                    claim.pool, claim.slab, claim.index = self, slab, index
                    # From here on the end of the array is what gives the slot back.
                    _claims[id(claim)] = claim
                except BaseException:
                    # The block is not handed out (no memory for its claim, say). Its slot goes back once: here,
                    # and not also when the array ends.
                    if claim is not None:
                        _claims.pop(id(claim), None)
                    self._returned.append((slab, index))
                    raise
        finally:
            if self._returned:
                self._settle()
        if zeroed and used_before:
            block.fill(0)
        return block

    def _give_back(self, slab: _Slab, index: int) -> None:
        self._returned.append((slab, index))
        self._settle()

    def _settle(self) -> None:
        # Never waits for the lock: this also runs when the garbage collector drops a block on a thread that
        # holds it. Whoever holds the lock looks at the queue again after letting go, so nothing is left on it.
        while self._returned:
            if not self._lock.acquire(blocking=False):
                return
            try:
                self._put_back()
            finally:
                self._lock.release()

    def _put_back(self) -> None:
        """Called with the lock held."""
        while True:
            try:
                slab, index = self._returned.popleft()
            except IndexError:
                return
            slab.live -= 1
            if slab.live:
                slab.free.append(index)
                self._roomy[slab] = None
            else:
                # Nothing in the slab is in use: its memory goes back to the system.
                self._roomy.pop(slab, None)


def _read_blocks(blocks: Dict[Tuple[int, int], np.ndarray], block: int, dtype, trailing, rect: Rect) -> np.ndarray:
    r0, r1, c0, c1 = rect
    out = np.zeros((max(0, r1 - r0), max(0, c1 - c0)) + tuple(trailing), dtype)
    if out.size == 0:
        return out
    for br in range(r0 // block, (r1 - 1) // block + 1):
        for bc in range(c0 // block, (c1 - 1) // block + 1):
            data = blocks.get((br, bc))
            if data is None:
                continue
            ya, yb = max(r0, br * block), min(r1, (br + 1) * block)
            xa, xb = max(c0, bc * block), min(c1, (bc + 1) * block)
            out[ya - r0 : yb - r0, xa - c0 : xb - c0] = data[
                ya - br * block : yb - br * block, xa - bc * block : xb - bc * block
            ]
    return out


class StoreSnapshot:
    """A store as it was when :meth:`TileStore.snapshot` was called. Safe to read from another thread."""

    def __init__(self, levels, block, dtype, trailing_shape, bounds):
        self._levels = levels
        self.block = block
        self.dtype = dtype
        self.trailing_shape = trailing_shape
        self.bounds: Optional[Rect] = bounds
        self.num_levels = len(levels)

    @property
    def nbytes(self) -> int:
        per_block = self.block * self.block * int(np.prod(self.trailing_shape, dtype=np.int64)) * self.dtype.itemsize
        return per_block * sum(len(level) for level in self._levels)

    def read(self, level: int, r0: int, r1: int, c0: int, c1: int) -> np.ndarray:
        return _read_blocks(self._levels[level], self.block, self.dtype, self.trailing_shape, (r0, r1, c0, c1))


class TileStore:
    """One channel of the mosaic. Not thread safe: write and read it on one thread, hand others a snapshot."""

    def __init__(self, dtype, trailing_shape: Sequence[int] = (), block: int = BLOCK, num_levels: int = NUM_LEVELS):
        self.dtype = np.dtype(dtype)
        self.trailing_shape = tuple(int(n) for n in trailing_shape)
        self.block = int(block)
        self.num_levels = int(num_levels)
        self._levels: List[Dict[Tuple[int, int], np.ndarray]] = [{} for _ in range(self.num_levels)]
        # Blocks no snapshot holds. Any other block is copied before it is written.
        self._owned: List[set] = [set() for _ in range(self.num_levels)]
        self._pool = self._new_pool()
        self.bounds: Optional[Rect] = None  # level-0 rectangle around everything written

    def _new_pool(self) -> _BlockPool:
        return _BlockPool((self.block, self.block) + self.trailing_shape, self.dtype)

    @property
    def nbytes(self) -> int:
        """The pixels of the blocks in the store. The memory taken is this rounded up to whole slabs, plus the
        slots of slabs that are partly in use and the blocks that only snapshots still hold."""
        per_block = self.block * self.block * int(np.prod(self.trailing_shape, dtype=np.int64)) * self.dtype.itemsize
        return per_block * sum(len(level) for level in self._levels)

    def clear(self) -> None:
        self._levels = [{} for _ in range(self.num_levels)]
        self._owned = [set() for _ in range(self.num_levels)]
        # A new pool: the old one goes, with its slabs, when the last snapshot of what was here does.
        self._pool = self._new_pool()
        self.bounds = None

    def read(self, level: int, r0: int, r1: int, c0: int, c1: int) -> np.ndarray:
        """Dense copy of a rectangle of one level, in that level's pixels. Zero where nothing was written."""
        return _read_blocks(self._levels[level], self.block, self.dtype, self.trailing_shape, (r0, r1, c0, c1))

    def write(self, row: int, col: int, tile: np.ndarray, combine: str = "replace") -> Optional[Rect]:
        """Put a tile with its top-left pixel at level-0 (row, col) and bring every level above up to date.

        ``combine`` is "replace", or "max" to keep the brighter of the tile and what is there (a z projection).
        Returns the level-0 rectangle written.
        """
        if combine not in ("replace", "max"):
            raise ValueError(f"Invalid combine mode: {combine!r}. Expected 'replace' or 'max'.")
        if tuple(tile.shape[2:]) != self.trailing_shape:
            raise ValueError(f"Tile shape {tile.shape} does not match the store's pixel shape {self.trailing_shape}.")
        h, w = tile.shape[:2]
        if h == 0 or w == 0:
            return None
        # A plain array of the store's type. (A subclass could keep hold of the block it is combined into.)
        tile = np.asarray(tile, dtype=self.dtype)
        r0, r1, c0, c1 = int(row), int(row) + h, int(col), int(col) + w
        rect = (r0, r1, c0, c1)
        self._write_level(0, r0, c0, tile, combine)
        for level in range(1, self.num_levels):
            # Whole 2 x 2 groups around the changed rectangle, pixels outside the tile included.
            r0, r1, c0, c1 = r0 >> 1, (r1 + 1) >> 1, c0 >> 1, (c1 + 1) >> 1
            below = self.read(level - 1, 2 * r0, 2 * r1, 2 * c0, 2 * c1)
            self._write_level(level, r0, c0, _halve(below), "replace")
        if self.bounds is None:
            self.bounds = rect
        else:
            b = self.bounds
            self.bounds = (min(b[0], rect[0]), max(b[1], rect[1]), min(b[2], rect[2]), max(b[3], rect[3]))
        return rect

    def _write_level(self, level: int, r0: int, c0: int, data: np.ndarray, combine: str) -> None:
        block = self.block
        blocks = self._levels[level]
        owned = self._owned[level]
        r1, c1 = r0 + data.shape[0], c0 + data.shape[1]
        for br in range(r0 // block, (r1 - 1) // block + 1):
            for bc in range(c0 // block, (c1 - 1) // block + 1):
                key = (br, bc)
                target = blocks.get(key)
                if target is None:
                    target = blocks[key] = self._pool.take(zeroed=True)
                    owned.add(key)
                elif key not in owned:
                    shared = target
                    target = self._pool.take(zeroed=False)
                    target[...] = shared
                    blocks[key] = target
                    owned.add(key)
                ya, yb = max(r0, br * block), min(r1, (br + 1) * block)
                xa, xb = max(c0, bc * block), min(c1, (bc + 1) * block)
                dst = target[ya - br * block : yb - br * block, xa - bc * block : xb - bc * block]
                src = data[ya - r0 : yb - r0, xa - c0 : xb - c0]
                if combine == "max":
                    np.maximum(dst, src, out=dst)
                else:
                    dst[...] = src

    def snapshot(self) -> StoreSnapshot:
        """The store as it is now, for another thread to read. Costs one small dict copy per level: the pixel
        blocks are shared, and a block is copied only if it is written again."""
        snapshot = StoreSnapshot(
            [dict(level) for level in self._levels], self.block, self.dtype, self.trailing_shape, self.bounds
        )
        self._owned = [set() for _ in range(self.num_levels)]
        return snapshot


def count_blocks(rects, block: int = BLOCK, num_levels: int = NUM_LEVELS) -> int:
    """How many blocks, over all levels, a store holds after tiles are written to these level-0 rectangles.
    Times ``block * block * bytes per pixel`` this is the store's memory: the estimate to make before a scan."""
    occupied = set()
    for r0, r1, c0, c1 in rects:
        if r0 >= r1 or c0 >= c1:
            continue
        for br in range(r0 // block, (r1 - 1) // block + 1):
            for bc in range(c0 // block, (c1 - 1) // block + 1):
                occupied.add((br, bc))
    total = 0
    for _ in range(num_levels):
        total += len(occupied)
        # A block of the next level covers 2 x 2 blocks of this one.
        occupied = {(br >> 1, bc >> 1) for br, bc in occupied}
    return total


def top_level_for(longest_side: int, max_level: int = NUM_LEVELS - 1) -> int:
    """The first level, from 1, at which a canvas ``longest_side`` level-0 pixels long fits in TOP_LEVEL_MAX_PX."""
    level = 1
    while level < max_level and -(-int(longest_side) // (1 << level)) > TOP_LEVEL_MAX_PX:
        level += 1
    return level


def _round_up(value: int, multiple: int) -> int:
    return -(-value // multiple) * multiple


@dataclass(frozen=True)
class FullLayout:
    """A window in stage space: canvas pixel (y, x) is store pixel (origin + (y, x)).

    Origin and shape are multiples of ``2 ** top_level``, so each level is exactly half the one below.
    """

    origin: Tuple[int, int]
    shape: Tuple[int, int]
    top_level: int

    @classmethod
    def covering(cls, bounds: Optional[Rect], max_level: int = NUM_LEVELS - 1) -> "FullLayout":
        """The smallest aligned window around ``bounds``. With nothing to show, a 2 x 2 window."""
        if bounds is None:
            return cls(origin=(0, 0), shape=(2, 2), top_level=1)
        r0, r1, c0, c1 = bounds
        top_level = top_level_for(max(r1 - r0, c1 - c0), max_level)
        step = 1 << top_level
        origin = ((r0 // step) * step, (c0 // step) * step)
        shape = (max(step, _round_up(r1, step) - origin[0]), max(step, _round_up(c1, step) - origin[1]))
        return cls(origin=origin, shape=shape, top_level=top_level)

    def level_shape(self, level: int) -> Tuple[int, int]:
        return (self.shape[0] >> level, self.shape[1] >> level)

    def read(self, source, level: int, y0: int, y1: int, x0: int, x1: int) -> np.ndarray:
        row, col = self.origin[0] >> level, self.origin[1] >> level
        return source.read(level, row + y0, row + y1, col + x0, col + x1)

    def canvas_rects(self, store_rect: Rect) -> List[Rect]:
        """Where a level-0 store rectangle shows on the canvas."""
        r0, r1, c0, c1 = store_rect
        y0, y1 = max(0, r0 - self.origin[0]), min(self.shape[0], r1 - self.origin[0])
        x0, x1 = max(0, c0 - self.origin[1]), min(self.shape[1], c1 - self.origin[1])
        return [(y0, y1, x0, x1)] if y0 < y1 and x0 < x1 else []

    def contains(self, store_rect: Rect) -> bool:
        r0, r1, c0, c1 = store_rect
        return (
            r0 >= self.origin[0]
            and c0 >= self.origin[1]
            and r1 <= self.origin[0] + self.shape[0]
            and c1 <= self.origin[1] + self.shape[1]
        )


@dataclass(frozen=True)
class EmptyLayout:
    """A canvas with nothing on it, whatever the stores hold: Plate View before any plate layout is known."""

    shape: Tuple[int, int] = (2, 2)
    top_level: int = 1

    def level_shape(self, level: int) -> Tuple[int, int]:
        return (self.shape[0] >> level, self.shape[1] >> level)

    def read(self, source, level: int, y0: int, y1: int, x0: int, x1: int) -> np.ndarray:
        return np.zeros((max(0, y1 - y0), max(0, x1 - x0)) + tuple(source.trailing_shape), source.dtype)

    def canvas_rects(self, store_rect: Rect) -> List[Rect]:
        return []


@dataclass(frozen=True)
class PlateLayout:
    """Wells packed in a grid: slot (row, col) shows the store window that starts at that well's origin.

    ``wells`` holds (well row, well col, store row, store col) for each well with a known origin; other slots are
    empty. Level 0 is exact. At level n a slot starts at ``(index * slot size) >> n`` and reads the store from
    ``origin >> n``, so a slot can sit up to one level-n pixel off: less than a screen pixel at the zoom where
    that level is shown.
    """

    num_rows: int
    num_cols: int
    slot_shape: Tuple[int, int]
    wells: Tuple[Tuple[int, int, int, int], ...]
    top_level: int

    @classmethod
    def build(cls, num_rows, num_cols, slot_shape, wells, max_level: int = NUM_LEVELS - 1) -> "PlateLayout":
        slot_shape = (int(slot_shape[0]), int(slot_shape[1]))
        top_level = top_level_for(max(num_rows * slot_shape[0], num_cols * slot_shape[1]), max_level)
        return cls(int(num_rows), int(num_cols), slot_shape, tuple(sorted(wells)), top_level)

    @property
    def exact_shape(self) -> Tuple[int, int]:
        return (self.num_rows * self.slot_shape[0], self.num_cols * self.slot_shape[1])

    @property
    def shape(self) -> Tuple[int, int]:
        """The canvas given to the viewer: ``exact_shape`` padded so that every level halves exactly."""
        step = 1 << self.top_level
        height, width = self.exact_shape
        return (max(step, _round_up(height, step)), max(step, _round_up(width, step)))

    def level_shape(self, level: int) -> Tuple[int, int]:
        return (self.shape[0] >> level, self.shape[1] >> level)

    def read(self, source, level: int, y0: int, y1: int, x0: int, x1: int) -> np.ndarray:
        out = np.zeros((max(0, y1 - y0), max(0, x1 - x0)) + tuple(source.trailing_shape), source.dtype)
        if out.size == 0:
            return out
        slot_h, slot_w = self.slot_shape
        for well_row, well_col, origin_row, origin_col in self.wells:
            sy0, sy1 = (well_row * slot_h) >> level, ((well_row + 1) * slot_h) >> level
            sx0, sx1 = (well_col * slot_w) >> level, ((well_col + 1) * slot_w) >> level
            ya, yb = max(y0, sy0), min(y1, sy1)
            xa, xb = max(x0, sx0), min(x1, sx1)
            if ya >= yb or xa >= xb:
                continue
            row = (origin_row >> level) + (ya - sy0)
            col = (origin_col >> level) + (xa - sx0)
            out[ya - y0 : yb - y0, xa - x0 : xb - x0] = source.read(level, row, row + (yb - ya), col, col + (xb - xa))
        return out

    def canvas_rects(self, store_rect: Rect) -> List[Rect]:
        """Where a level-0 store rectangle shows on the canvas: once in every well window it reaches.

        A coarse level reads a slot's edge pixels from store pixels that lie partly outside the well's
        window (up to one top-level pixel), so a rectangle that close to a window counts, and maps to the
        slot's edge. Level 0 itself shows nothing from outside the window.
        """
        r0, r1, c0, c1 = store_rect
        slot_h, slot_w = self.slot_shape
        reach = 1 << self.top_level
        rects = []
        for well_row, well_col, origin_row, origin_col in self.wells:
            if (
                r1 <= origin_row - reach
                or r0 >= origin_row + slot_h + reach
                or c1 <= origin_col - reach
                or c0 >= origin_col + slot_w + reach
            ):
                continue
            # Clamped into the window, keeping at least the edge pixel.
            ya = min(max(r0, origin_row), origin_row + slot_h - 1)
            yb = max(min(r1, origin_row + slot_h), ya + 1)
            xa = min(max(c0, origin_col), origin_col + slot_w - 1)
            xb = max(min(c1, origin_col + slot_w), xa + 1)
            y, x = well_row * slot_h - origin_row, well_col * slot_w - origin_col
            rects.append((ya + y, yb + y, xa + x, xb + x))
        return rects

    def well_window(self, well_row: int, well_col: int) -> Optional[Rect]:
        """The level-0 store rectangle shown in a well's slot, or None if the well has no origin."""
        for row, col, origin_row, origin_col in self.wells:
            if (row, col) == (well_row, well_col):
                return (origin_row, origin_row + self.slot_shape[0], origin_col, origin_col + self.slot_shape[1])
        return None


def patch_top(layout, source, top: np.ndarray, canvas_rect: Rect) -> None:
    """Refresh, in the dense top-level array of a layout, the pixels a level-0 canvas rectangle falls on."""
    level = layout.top_level
    y0, y1, x0, x1 = canvas_rect
    # One pixel of slack: a plate slot can sit a top-level pixel off its level-0 position.
    ty0, ty1 = max(0, (y0 >> level) - 1), min(top.shape[0], ((y1 - 1) >> level) + 2)
    tx0, tx1 = max(0, (x0 >> level) - 1), min(top.shape[1], ((x1 - 1) >> level) + 2)
    if ty0 < ty1 and tx0 < tx1:
        top[ty0:ty1, tx0:tx1] = layout.read(source, level, ty0, ty1, tx0, tx1)


class LazyLevel:
    """One pyramid level of a layout as a read-through array: it has no pixels of its own, and indexing it reads
    that rectangle from the store. This is what lets a viewer show a canvas far larger than memory or one texture,
    as long as it asks only for what is on screen."""

    # Pixels read through all instances: a full-canvas read of a fine level is the failure this design removes,
    # and tests and the benchmark watch this to catch one.
    pixels_read = 0

    def __init__(self, layout, source, level: int):
        self._layout = layout
        self._source = source
        self.level = level
        self.shape = tuple(layout.level_shape(level)) + tuple(source.trailing_shape)
        self.dtype = source.dtype
        self.ndim = len(self.shape)

    @property
    def size(self) -> int:
        return int(np.prod(self.shape, dtype=np.int64))

    def __len__(self) -> int:
        return self.shape[0]

    def __getitem__(self, key):
        if not isinstance(key, tuple):
            key = (key,)
        if any(k is Ellipsis for k in key):
            position = next(i for i, k in enumerate(key) if k is Ellipsis)
            fill = (slice(None),) * (self.ndim - (len(key) - 1))
            key = key[:position] + fill + key[position + 1 :]
        key = key + (slice(None),) * (self.ndim - len(key))
        ranges, post = [], []
        for k, n in zip(key[:2], self.shape[:2]):
            if isinstance(k, slice):
                indices = range(*k.indices(n))
                if len(indices) == 0:
                    ranges.append((0, 0))
                else:
                    ranges.append((min(indices[0], indices[-1]), max(indices[0], indices[-1]) + 1))
                post.append(slice(None, None, indices.step))
            else:
                index = int(k)
                if index < 0:
                    index += n
                if not 0 <= index < n:
                    raise IndexError(f"index {int(k)} is out of bounds for axis with size {n}")
                ranges.append((index, index + 1))
                post.append(0)
        (y0, y1), (x0, x1) = ranges
        LazyLevel.pixels_read += (y1 - y0) * (x1 - x0)
        data = self._layout.read(self._source, self.level, y0, y1, x0, x1)
        return data[tuple(post) + tuple(key[2:])]

    def __array__(self, dtype=None, copy=None):
        data = self[:, :]
        return data if dtype is None else data.astype(dtype)
