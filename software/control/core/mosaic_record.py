"""The mosaic an acquisition leaves on disk.

A record is one SQLite file: for each field of view and channel of a time point, the image as the mosaic
shows it (reduced to the mosaic's pixel size, z planes projected), with where and when it was taken and which
raw file it came from. The mosaic and plate views are rebuilt from it at any time, whether or not the
acquisition's own images are still on this computer.

- :class:`MosaicRecorder` writes the record of the running acquisition, on its own thread. Nothing an
  acquisition calls here waits for the disk: when the recorder cannot keep up, a tile is recorded without
  its pixels, and shows as missing when the record is opened.
- The record is written on this computer (``<history folder>/mosaics/<entry id>.mosaic.sqlite``), outside
  the acquisition's folder, so that whatever uploads or removes the acquisition's data never meets a file
  that is being written. When a time point ends, that time point is copied into the acquisition's folder
  (``<time point>/mosaic_view/mosaic_record.sqlite``): written under another name, renamed when complete,
  never opened again by Squid.
- On this computer the record keeps the latest complete time point, any time point after it, and any time
  point whose copy could not be written to the acquisition's folder.
- The records on this computer are held to a budget (:func:`enforce_budget`): over it, the oldest are rewritten
  at a coarser pixel size. Nothing is ever deleted to meet it.
- :class:`MosaicRecord` reads a record.
"""

import json
import os
import queue
import shutil
import sqlite3
import threading
import time
import zlib
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable, Dict, Iterator, List, Optional, Tuple

import numpy as np

import squid.logging

SCHEMA_VERSION = 1
LOCAL_DIR_NAME = "mosaics"
LOCAL_SUFFIX = ".mosaic.sqlite"
EXPORT_DIR_NAME = "mosaic_view"
EXPORT_FILE_NAME = "mosaic_record.sqlite"

QUEUE_BYTES = 128 * 1024 * 1024  # pixels waiting to be written; past it tiles are recorded without pixels
QUEUE_ITEMS = 50_000  # and past this many waiting tiles, they are only counted
COMMIT_INTERVAL_S = 0.5
# Tiles are blobs of tens to hundreds of kilobytes. With SQLite's largest page, large ones are written five
# times faster than with its default (measured); each tile wastes up to a page, so a record of small tiles gets
# small pages. A record's page size is chosen when its first tile comes (:func:`page_size_for`).
MAX_PAGE_SIZE = 65536
COMPACT_PAGE_SIZE = 8192  # of a record rewritten for the budget: space counts there, speed does not


def page_size_for(tile_bytes: int) -> int:
    """The page size for a record whose tiles take about ``tile_bytes`` each: a tile spans eight pages or more
    (little slack), up to the largest page there is."""
    size = 4096
    while size < MAX_PAGE_SIZE and size * 8 < tile_bytes:
        size *= 2
    return size


FREE_SPACE_RESERVE_BYTES = 2 * 1024**3  # below this much free space no more pixels are written
FREE_SPACE_CHECK_INTERVAL_S = 2.0

COMPACT_PIXEL_SIZE_UM = 8.0  # what records are reduced to when this computer's budget for them is used up

COMPLETE = "complete"
PARTIAL = "partial"
RUNNING = "running"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS channel(id INTEGER PRIMARY KEY, name TEXT UNIQUE);
CREATE TABLE IF NOT EXISTS timepoint(
    time_point INTEGER PRIMARY KEY,
    status TEXT,          -- running | complete | partial
    expected INTEGER,     -- tiles the acquisition planned, when it said
    recorded INTEGER,     -- tiles with pixels
    missing INTEGER,      -- tiles known and without pixels
    ended REAL,
    export TEXT,          -- pending | done | failed, or NULL when no copy was asked for
    export_detail TEXT,
    kept INTEGER DEFAULT 1  -- 0 once its tiles were removed from this file
);
CREATE TABLE IF NOT EXISTS tile(
    seq INTEGER PRIMARY KEY AUTOINCREMENT,  -- the order tiles were written in: later ones lie on top
    time_point INTEGER, region TEXT, fov INTEGER, channel INTEGER,
    x_mm REAL, y_mm REAL,                   -- the centre of the field of view on the stage
    pixel_um REAL, height INTEGER, width INTEGER, dtype TEXT, trailing INTEGER,
    well_row INTEGER, well_col INTEGER, well_origin_x REAL, well_origin_y REAL,
    z_planes INTEGER, planes_missing INTEGER DEFAULT 0,
    captured REAL, raw_dir TEXT, raw_file_id TEXT,
    codec TEXT, pixels BLOB,                -- NULL pixels: known, not recorded
    UNIQUE(time_point, region, fov, channel)
);
"""
_TILE_COLUMNS = (
    "time_point, region, fov, channel, x_mm, y_mm, pixel_um, height, width, dtype, trailing, well_row, well_col, "
    "well_origin_x, well_origin_y, z_planes, planes_missing, captured, raw_dir, raw_file_id, codec, pixels"
)

try:  # comes with zarr; ten times faster than zlib on camera images
    from numcodecs import Blosc as _Blosc

    _BLOSC = _Blosc(cname="zstd", clevel=3, shuffle=_Blosc.SHUFFLE)
except Exception:  # pragma: no cover - depends on the installation
    _BLOSC = None


def encode_pixels(image: np.ndarray) -> Tuple[str, bytes]:
    image = np.ascontiguousarray(image)
    if _BLOSC is not None:
        return "blosc", bytes(_BLOSC.encode(image))
    return "zlib", zlib.compress(image.tobytes(), 1)


def decode_pixels(codec: str, data: bytes, dtype: str, shape: Tuple[int, ...]) -> np.ndarray:
    if codec == "blosc":
        if _BLOSC is None:
            raise RuntimeError("This record's images are Blosc-compressed and numcodecs is not installed.")
        raw = _BLOSC.decode(data)
    elif codec == "zlib":
        raw = zlib.decompress(data)
    elif codec == "raw":
        raw = data
    else:
        raise ValueError(f"Unknown codec '{codec}' in a mosaic record.")
    return np.frombuffer(raw, dtype=np.dtype(dtype)).reshape(shape)


@dataclass(frozen=True)
class RunInfo:
    """What an acquisition says about itself when it starts."""

    entry_id: str  # names the record on this computer; the acquisition's id in the history
    folder: Optional[str] = None  # the acquisition's folder; None: nothing is copied there
    started_at: float = 0.0
    target_pixel_size_um: float = 0.0
    z_projection: str = ""
    tiles_per_time_point: Optional[int] = None  # fields of view x channels, when known
    planes_per_tile: int = 1  # z planes that make one tile
    time_points: int = 1
    objective: str = ""
    time_point_padding: int = 0  # digits the acquisition pads its time point folders' names to


@dataclass(frozen=True)
class RecordTile:
    """One field of view of one channel at one time point, as the mosaic shows it."""

    time_point: int
    region: str
    fov: int
    channel: str
    x_mm: float
    y_mm: float
    pixel_size_um: float
    image: Optional[np.ndarray]  # None: known, without pixels
    well_row: int = 0
    well_col: int = 0
    well_origin_mm: Optional[Tuple[float, float]] = None
    z_planes: int = 1
    planes_missing: int = 0
    captured_at: float = 0.0
    raw_dir: str = ""
    raw_file_id: str = ""
    seq: int = 0
    # As read from a record: the image's (height, width), also when the pixels were not asked for.
    size_px: Tuple[int, int] = (0, 0)

    @property
    def has_pixels(self) -> bool:
        return self.size_px[0] > 0


@dataclass(frozen=True)
class TimePointInfo:
    time_point: int
    status: str
    expected: Optional[int]
    recorded: int
    missing: int
    export: Optional[str]
    kept: bool

    @property
    def complete(self) -> bool:
        return self.status == COMPLETE


def local_record_dir(history_directory) -> Path:
    return Path(history_directory) / LOCAL_DIR_NAME


def local_record_path(history_directory, entry_id: str) -> Path:
    return local_record_dir(history_directory) / f"{entry_id}{LOCAL_SUFFIX}"


def export_path(acquisition_folder: str, time_point: int, padding: int = 0) -> str:
    """Where a time point's copy goes in the acquisition's folder (``padding``: as the acquisition names its
    time point folders)."""
    name = f"{int(time_point):0{int(padding)}}"
    return os.path.join(acquisition_folder, name, EXPORT_DIR_NAME, EXPORT_FILE_NAME)


def _exported_copies(acquisition_folder: str) -> Dict[int, str]:
    """The time points that have a copy in an acquisition's folder, however their folders are padded."""
    found: Dict[int, str] = {}
    try:
        names = [name for name in os.listdir(acquisition_folder) if name.isdigit()]
    except OSError:
        return found
    for name in names:
        path = os.path.join(acquisition_folder, name, EXPORT_DIR_NAME, EXPORT_FILE_NAME)
        if os.path.isfile(path):
            found[int(name)] = path
    return found


def _read_only_uri(path) -> str:
    return Path(path).resolve().as_uri() + "?mode=ro"


def _retry(action, attempts: int = 4, wait_s: float = 0.25):
    """Run ``action``; a file another program holds for a moment (a virus scanner, an indexer) is tried again."""
    for attempt in range(attempts):
        try:
            return action()
        except (PermissionError, sqlite3.OperationalError):
            if attempt == attempts - 1:
                raise
            time.sleep(wait_s * (attempt + 1))


def export_time_point(record_path, time_point: int, target: str, page_size: int = MAX_PAGE_SIZE) -> str:
    """Copy one time point of a record into a file of its own at ``target``. The file appears under its name
    only when it is complete. The folder of the time point must still be there: an acquisition's folder that
    was moved away is not made again."""
    target_dir = os.path.dirname(target)
    time_point_dir = os.path.dirname(target_dir)
    if not os.path.isdir(time_point_dir):
        raise FileNotFoundError(f"The time point's folder is gone: {time_point_dir}")
    os.makedirs(target_dir, exist_ok=True)
    partial = target + ".partial"
    if os.path.exists(partial):
        os.remove(partial)
    connection = sqlite3.connect(Path(partial).resolve().as_uri() + "?mode=rwc", uri=True)
    try:
        connection.execute(f"PRAGMA page_size={int(page_size)}")
        connection.execute("PRAGMA journal_mode=DELETE")
        connection.executescript(_SCHEMA)
        # Read-only: the copy never writes to, or checkpoints, the record it reads.
        connection.execute("ATTACH DATABASE ? AS source", (_read_only_uri(record_path),))
        try:
            connection.execute("INSERT INTO meta SELECT key, value FROM source.meta")
            connection.execute("INSERT INTO channel SELECT id, name FROM source.channel")
            connection.execute(
                "INSERT INTO timepoint(time_point, status, expected, recorded, missing, ended) "
                "SELECT time_point, status, expected, recorded, missing, ended FROM source.timepoint "
                "WHERE time_point = ?",
                (int(time_point),),
            )
            connection.execute(
                f"INSERT INTO tile(seq, {_TILE_COLUMNS}) SELECT seq, {_TILE_COLUMNS} FROM source.tile "
                "WHERE time_point = ? ORDER BY seq",
                (int(time_point),),
            )
            connection.commit()
        finally:
            connection.execute("DETACH DATABASE source")
    finally:
        connection.close()
    _retry(lambda: os.replace(partial, target))
    return target


def compact_record(
    path, pixel_size_um: float = COMPACT_PIXEL_SIZE_UM, should_stop: Optional[Callable[[], bool]] = None
) -> bool:
    """Rewrite a record that nobody is writing with its images reduced to ``pixel_size_um`` (those that are
    finer). The new file is built beside the record and takes its place only when it is complete and holds
    every tile. False when there was nothing to do, or it was stopped."""
    from control.core.mosaic_utils import resample_tile_to_pixel_size

    path = str(path)
    partial = path + ".compacting"
    if os.path.exists(partial):
        os.remove(partial)
    done = False
    with MosaicRecord(path) as record:
        if float(record.meta.get("compacted_pixel_um") or 0) >= pixel_size_um:
            return False
        source = record._connection
        target = sqlite3.connect(partial)
        try:
            target.execute(f"PRAGMA page_size={COMPACT_PAGE_SIZE}")
            target.execute("PRAGMA journal_mode=DELETE")
            target.executescript(_SCHEMA)
            meta = dict(record.meta, compacted_pixel_um=pixel_size_um)
            target.executemany(
                "INSERT INTO meta(key, value) VALUES(?, ?)", [(k, json.dumps(v)) for k, v in meta.items()]
            )
            target.executemany(
                "INSERT INTO channel(id, name) VALUES(?, ?)", source.execute("SELECT id, name FROM channel")
            )
            columns = "time_point, status, expected, recorded, missing, ended, export, export_detail, kept"
            target.executemany(
                f"INSERT INTO timepoint({columns}) VALUES({', '.join('?' * 9)})",
                source.execute(f"SELECT {columns} FROM timepoint"),
            )
            names = ["seq"] + [name.strip() for name in _TILE_COLUMNS.split(",")]
            at = {name: index for index, name in enumerate(names)}
            count = 0
            for row in source.execute(f"SELECT seq, {_TILE_COLUMNS} FROM tile ORDER BY seq"):
                if should_stop is not None and should_stop():
                    break
                row = list(row)
                if row[at["pixels"]] is not None and row[at["pixel_um"]] < pixel_size_um:
                    trailing = row[at["trailing"]]
                    shape = (row[at["height"]], row[at["width"]]) + ((trailing,) if trailing else ())
                    image = decode_pixels(row[at["codec"]], row[at["pixels"]], row[at["dtype"]], shape)
                    image = resample_tile_to_pixel_size(image, row[at["pixel_um"]], pixel_size_um)
                    row[at["codec"]], row[at["pixels"]] = encode_pixels(image)
                    row[at["height"]], row[at["width"]] = int(image.shape[0]), int(image.shape[1])
                    row[at["pixel_um"]] = float(pixel_size_um)
                target.execute(f"INSERT INTO tile(seq, {_TILE_COLUMNS}) VALUES({', '.join('?' * len(names))})", row)
                count += 1
            else:
                target.commit()
                done = count == source.execute("SELECT COUNT(*) FROM tile").fetchone()[0]
        finally:
            target.close()
    if not done:
        os.remove(partial)
        return False
    try:
        _retry(lambda: os.replace(partial, path))
    except OSError:  # somebody is reading the record: it stays as it is, for the next time
        os.remove(partial)
        return False
    for leftover in (path + "-wal", path + "-shm"):  # of a record that was never closed (a crash)
        try:
            os.remove(leftover)
        except OSError:
            pass
    return True


def enforce_budget(
    history_directory, budget_bytes: int, skip=(), should_stop: Optional[Callable[[], bool]] = None
) -> Tuple[int, List[str]]:
    """Hold the records on this computer to ``budget_bytes``: while they take more, the oldest that is still
    at full detail is rewritten at :data:`COMPACT_PIXEL_SIZE_UM` (``skip``: records being written). Returns
    what they take afterwards and the records that were rewritten. No record is deleted: if they still take
    more than the budget, the caller says so."""
    log = squid.logging.get_logger(__name__)
    directory = local_record_dir(history_directory)
    skip = {os.path.normcase(os.path.abspath(str(path))) for path in skip}
    records = []
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.is_file() and entry.name.endswith(LOCAL_SUFFIX):
                    stat = entry.stat()
                    records.append((stat.st_mtime, stat.st_size, entry.path))
    except OSError:
        return 0, []
    total = sum(size for _, size, _ in records)
    compacted: List[str] = []
    for _, size, path in sorted(records):
        if total <= budget_bytes or (should_stop is not None and should_stop()):
            break
        if os.path.normcase(os.path.abspath(path)) in skip:
            continue
        try:
            if compact_record(path, should_stop=should_stop):
                total += os.path.getsize(path) - size
                compacted.append(path)
        except Exception:
            log.exception(f"Could not reduce the mosaic record {path}")
    return total, compacted


class _Run:
    """The record of one acquisition, open for writing. Used on the recorder's thread only."""

    def __init__(self, path: Path, info: RunInfo):
        self.path = path
        self.info = info
        self.connection: Optional[sqlite3.Connection] = None
        self.channels: Dict[str, int] = {}
        self.counts: Dict[int, List[int]] = {}  # time point -> [recorded, missing]
        self.pending_exports = 0
        self.ended = False
        self.failed = False
        self.uncommitted = False
        self.page_size = MAX_PAGE_SIZE
        self.meta_to_come: dict = {}  # said before the file was made

    def ensure_open(self, first_tile: Optional["RecordTile"] = None) -> None:
        """Make the file, when the first tile comes (its size decides the file's page size) or, with no tile
        yet, when there is something else to write."""
        if self.connection is not None or self.failed:
            return
        image = first_tile.image if first_tile is not None else None
        # Camera images compress to about half.
        self.open(page_size_for(image.nbytes // 2) if image is not None else 16384)
        if self.meta_to_come:
            self.set_meta(**self.meta_to_come)
            self.meta_to_come = {}

    def open(self, page_size: int = MAX_PAGE_SIZE) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(str(self.path), check_same_thread=False)
        connection.execute(f"PRAGMA page_size={int(page_size)}")  # of a new file; one that exists keeps its own
        self.page_size = int(connection.execute("PRAGMA page_size").fetchone()[0])
        mode = connection.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        if str(mode).lower() != "wal":  # a folder that is not on a local disk
            connection.execute("PRAGMA journal_mode=DELETE")
        connection.execute("PRAGMA synchronous=NORMAL")
        connection.execute("PRAGMA journal_size_limit=67108864")
        connection.executescript(_SCHEMA)
        self.connection = connection
        self.channels = {name: cid for cid, name in connection.execute("SELECT id, name FROM channel")}
        for time_point, recorded, missing in connection.execute("SELECT time_point, recorded, missing FROM timepoint"):
            self.counts[int(time_point)] = [int(recorded or 0), int(missing or 0)]
        info = self.info
        self.set_meta(
            schema_version=SCHEMA_VERSION,
            entry_id=info.entry_id,
            folder=info.folder,
            started_at=info.started_at,
            target_pixel_size_um=info.target_pixel_size_um,
            z_projection=info.z_projection,
            tiles_per_time_point=info.tiles_per_time_point,
            time_point_padding=info.time_point_padding,
            planes_per_tile=info.planes_per_tile,
            time_points=info.time_points,
            objective=info.objective,
            finished=False,
        )
        connection.commit()

    def set_meta(self, **values) -> None:
        self.connection.executemany(
            "INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)", [(k, json.dumps(v)) for k, v in values.items()]
        )
        self.uncommitted = True

    def channel_id(self, name: str) -> int:
        cid = self.channels.get(name)
        if cid is None:
            cid = self.connection.execute("INSERT INTO channel(name) VALUES(?)", (name,)).lastrowid
            self.channels[name] = cid
        return cid

    def touch_time_point(self, time_point: int) -> List[int]:
        counts = self.counts.get(time_point)
        if counts is None:
            counts = self.counts[time_point] = [0, 0]
            self.connection.execute(
                "INSERT OR IGNORE INTO timepoint(time_point, status, expected, recorded, missing) VALUES(?, ?, ?, 0, 0)",
                (time_point, RUNNING, self.info.tiles_per_time_point),
            )
        return counts

    def add(self, tile: RecordTile, with_pixels: bool) -> None:
        connection = self.connection
        counts = self.touch_time_point(tile.time_point)
        channel = self.channel_id(tile.channel)
        key = (tile.time_point, tile.region, tile.fov, channel)
        before = connection.execute(
            "SELECT planes_missing, pixels IS NOT NULL FROM tile WHERE time_point=? AND region=? AND fov=? AND channel=?",
            key,
        ).fetchone()
        image = tile.image if with_pixels else None
        if image is None and tile.z_planes == 0 and before is not None:
            # A plane that was left out of a tile that is here: the tile stays, and says so.
            connection.execute(
                "UPDATE tile SET planes_missing = planes_missing + ? "
                "WHERE time_point=? AND region=? AND fov=? AND channel=?",
                (max(1, tile.planes_missing),) + key,
            )
            self.uncommitted = True
            return
        if before is not None:
            counts[0 if before[1] else 1] -= 1
        planes_missing = tile.planes_missing + (int(before[0] or 0) if before is not None else 0)
        codec, pixels, height, width, dtype, trailing = None, None, 0, 0, "", 0
        if image is not None:
            height, width = int(image.shape[0]), int(image.shape[1])
            dtype, trailing = image.dtype.str, (int(image.shape[2]) if image.ndim == 3 else 0)
            codec, pixels = encode_pixels(image)
        origin = tile.well_origin_mm or (None, None)
        connection.execute(
            f"INSERT OR REPLACE INTO tile({_TILE_COLUMNS}) VALUES({', '.join('?' * 22)})",
            key[:3]
            + (
                channel,
                float(tile.x_mm),
                float(tile.y_mm),
                float(tile.pixel_size_um),
                height,
                width,
                dtype,
                trailing,
                int(tile.well_row),
                int(tile.well_col),
                origin[0],
                origin[1],
                int(tile.z_planes),
                planes_missing,
                float(tile.captured_at),
                tile.raw_dir,
                tile.raw_file_id,
                codec,
                pixels,
            ),
        )
        counts[0 if pixels is not None else 1] += 1
        self.uncommitted = True

    def write_counts(self, time_point: int) -> None:
        recorded, missing = self.counts.get(time_point, (0, 0))
        self.connection.execute(
            "UPDATE timepoint SET recorded=?, missing=? WHERE time_point=?", (recorded, missing, time_point)
        )

    def commit(self) -> None:
        if self.connection is not None and self.uncommitted:
            for time_point in self.counts:
                self.write_counts(time_point)
            self.connection.commit()
            self.uncommitted = False

    def retain(self) -> None:
        """Remove the tiles of time points this computer need not keep: those before the latest complete one,
        unless their copy for the acquisition's folder is still owed."""
        connection = self.connection
        rows = connection.execute("SELECT time_point, status, export, kept FROM timepoint").fetchall()
        complete = [t for t, status, _, _ in rows if status == COMPLETE]
        if not complete:
            return
        latest = max(complete)
        for time_point, _, export, kept in rows:
            if kept and time_point < latest and export not in ("pending", "failed"):
                connection.execute("DELETE FROM tile WHERE time_point=?", (time_point,))
                connection.execute("UPDATE timepoint SET kept=0 WHERE time_point=?", (time_point,))
                self.uncommitted = True

    def close(self) -> None:
        connection, self.connection = self.connection, None
        if connection is None:
            return
        try:
            connection.commit()
            # A finished record is one plain file: it can be copied, or read where nothing can be written.
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            connection.execute("PRAGMA journal_mode=DELETE")
        except sqlite3.Error:
            pass  # somebody is reading it: it stays as it is, and is as readable
        connection.close()


class _Begin:
    def __init__(self, info: RunInfo):
        self.info = info


class _Meta:
    def __init__(self, values: dict):
        self.values = values


class _TimePointEnd:
    def __init__(self, time_point: int, complete: bool, export: bool):
        self.time_point, self.complete, self.export = int(time_point), bool(complete), bool(export)


class _End:
    def __init__(self, outcome: str):
        self.outcome = outcome


class _Exported:
    def __init__(self, run: _Run, time_point: int, error: Optional[str], final: bool):
        self.run, self.time_point, self.error, self.final = run, time_point, error, final


class _Flush:
    def __init__(self):
        self.done = threading.Event()
        self.idle = True  # no copy for an acquisition's folder was still being made


_STOP = object()


class MosaicRecorder:
    """Writes the record of the running acquisition. Every method may be called from any thread and returns
    at once; ``listener(event, details)`` is called on the recorder's threads."""

    def __init__(
        self,
        history_directory,
        queue_bytes: int = QUEUE_BYTES,
        free_space_reserve_bytes: int = FREE_SPACE_RESERVE_BYTES,
        listener: Optional[Callable[[str, dict], None]] = None,
        budget_bytes=None,
    ):
        self._log = squid.logging.get_logger(self.__class__.__name__)
        self._directory = local_record_dir(history_directory)
        # What the records on this computer may take, in bytes (or a function that says): checked whenever a
        # record is closed, never while an acquisition is being recorded. None: no budget.
        self.budget_bytes = budget_bytes
        self._budget_stop = threading.Event()
        self._budget_thread: Optional[threading.Thread] = None
        self._acquiring = 0  # acquisitions begun and not yet ended
        self.queue_bytes = int(queue_bytes)
        self.free_space_reserve_bytes = int(free_space_reserve_bytes)
        self._listener = listener
        self._queue: "queue.SimpleQueue" = queue.SimpleQueue()
        self._exports: "queue.SimpleQueue" = queue.SimpleQueue()
        self._lock = threading.Lock()
        self._queued_bytes = 0
        self._queued_tiles = 0
        self._stopped = False
        self.tiles_written = 0
        self.tiles_without_pixels = 0
        self.tiles_lost = 0  # not even their place was recorded
        self.exports_failed = 0
        self._run_now: Optional[_Run] = None
        self._open_runs: List[_Run] = []
        self._low_disk = False
        self._last_space_check = 0.0
        self._thread = threading.Thread(target=self._run, name="MosaicRecorder", daemon=True)
        self._export_thread = threading.Thread(target=self._run_exports, name="MosaicRecordExport", daemon=True)
        self._thread.start()
        self._export_thread.start()

    # --- Any thread ---

    def set_listener(self, listener: Optional[Callable[[str, dict], None]]) -> None:
        self._listener = listener

    def begin(self, info: RunInfo) -> None:
        self._budget_stop.set()  # an acquisition has the disk to itself
        with self._lock:
            self._acquiring += 1  # from this call on, not from when the recorder's thread gets to it
        if not self._put(_Begin(info)):
            with self._lock:
                self._acquiring -= 1

    def check_budget(self) -> None:
        """Hold the records to the budget, on a thread of its own, unless an acquisition is being recorded."""
        budget = self.budget_bytes() if callable(self.budget_bytes) else self.budget_bytes
        with self._lock:
            busy = self._budget_thread is not None and self._budget_thread.is_alive()
            if budget is None or busy or self._stopped or self._acquiring:
                return
            skip = [run.path for run in self._open_runs]
            self._budget_stop = stop = threading.Event()
            self._budget_thread = thread = threading.Thread(
                target=self._hold_to_budget, args=(int(budget), skip, stop), name="MosaicRecordBudget", daemon=True
            )
        thread.start()

    def _hold_to_budget(self, budget: int, skip, stop: threading.Event) -> None:
        try:
            total, compacted = enforce_budget(self._directory.parent, budget, skip, stop.is_set)
        except Exception:
            self._log.exception("Could not check the space the mosaic records take.")
            return
        if compacted:
            self._log.info(
                f"Mosaic records take more than {budget / 1024**3:.1f} GB on this computer: the {len(compacted)} "
                f"oldest are now kept at {COMPACT_PIXEL_SIZE_UM:g} um."
            )
        if total > budget and not stop.is_set():
            self._log.warning(
                f"Mosaic records take {total / 1024**3:.1f} GB in {self._directory}, more than the "
                f"{budget / 1024**3:.1f} GB set for them, and all are already reduced. None is removed."
            )
        self._tell("budget", None, total=total, budget=budget, compacted=len(compacted), over=total > budget)

    def set_meta(self, **values) -> None:
        """Facts about the acquisition that come after it started (its plate, say)."""
        self._put(_Meta(values))

    def add(self, tile: RecordTile) -> bool:
        """Hand in a tile. False if not even its place could be taken in."""
        nbytes = tile.image.nbytes if tile.image is not None else 0
        with self._lock:
            if self._stopped:
                return False
            if self._queued_tiles >= QUEUE_ITEMS:
                self.tiles_lost += 1
                return False
            if nbytes and self._queued_bytes and self._queued_bytes + nbytes > self.queue_bytes:
                # The disk is not keeping up: the tile's place is recorded, its pixels are not.
                tile, nbytes = replace(tile, image=None), 0
            self._queued_bytes += nbytes
            self._queued_tiles += 1
        self._queue.put(tile)
        return True

    def end_time_point(self, time_point: int, complete: bool = True, export: bool = True) -> None:
        self._put(_TimePointEnd(time_point, complete, export))

    def end(self, outcome: str = "finished") -> None:
        self._put(_End(outcome))

    def flush(self, timeout: Optional[float] = 30.0) -> bool:
        """Wait until everything handed in so far is written and the copies asked for so far are made."""
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            flush = _Flush()
            if not self._put(flush):
                return True
            if not flush.done.wait(None if deadline is None else max(0.0, deadline - time.monotonic())):
                return False
            if flush.idle:
                return True
            if deadline is not None and time.monotonic() >= deadline:
                return False
            time.sleep(0.01)

    def stop(self, timeout: Optional[float] = 30.0) -> None:
        """Write what was handed in, end the record of an acquisition still running, and end the threads."""
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
        self._budget_stop.set()
        self._queue.put(_STOP)
        if timeout == 0:
            return
        self._thread.join(timeout)
        self._export_thread.join(timeout)
        budget_thread = self._budget_thread
        if budget_thread is not None:
            budget_thread.join(timeout)

    def _put(self, item) -> bool:
        with self._lock:
            if self._stopped:
                return False
        self._queue.put(item)
        return True

    # --- The recorder's thread ---

    def _run(self) -> None:
        last_commit = time.monotonic()
        while True:
            try:
                item = self._queue.get(timeout=COMMIT_INTERVAL_S)
            except queue.Empty:
                item = None
            if item is _STOP:
                break
            try:
                if item is not None:
                    self._handle(item)
                if item is None or isinstance(item, _Flush) or time.monotonic() - last_commit >= COMMIT_INTERVAL_S:
                    self._commit_all()
                    last_commit = time.monotonic()
            except Exception as error:
                self._fail(error)
            if isinstance(item, _Flush):
                # Said by this thread, which is the one that takes the copies' results in: when it says
                # nothing is owed, what followed from the last copy (closing the record) is done too.
                item.idle = not any(run.pending_exports for run in self._open_runs)
                item.done.set()
        try:
            run = self._run_now
            if run is not None and not run.ended:
                self._end_run(run, "interrupted")
            self._commit_all()
        except Exception as error:
            self._fail(error)
        # Copies still to be made are made before the files are closed.
        self._exports.put(_STOP)
        self._export_thread.join()
        while True:
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                break
            if isinstance(item, _Exported):
                try:
                    self._handle(item)
                except Exception as error:
                    self._fail(error)
            elif isinstance(item, _Flush):
                item.done.set()
        for run in list(self._open_runs):
            self._close_run(run)

    def _handle(self, item) -> None:
        run = self._run_now
        if isinstance(item, RecordTile):
            with self._lock:
                self._queued_tiles -= 1
                if item.image is not None:
                    self._queued_bytes -= item.image.nbytes
            if run is None or run.failed or run.ended:
                return
            run.ensure_open(item)
            with_pixels = item.image is not None and not self._disk_is_low()
            run.add(item, with_pixels)
            if with_pixels:
                self.tiles_written += 1
            else:
                self.tiles_without_pixels += 1
        elif isinstance(item, _Begin):
            if run is not None and not run.ended:
                self._end_run(run, "interrupted")
            run = _Run(local_record_path(self._directory.parent, item.info.entry_id), item.info)
            self._run_now = run
            with self._lock:
                self._open_runs.append(run)
            # Its folder is made now, so that one that cannot be written is found at the start; the file
            # itself when the first tile says how large the tiles are.
            run.path.parent.mkdir(parents=True, exist_ok=True)
        elif isinstance(item, _Meta):
            if run is not None and not run.failed and not run.ended:
                if run.connection is None:
                    run.meta_to_come.update(item.values)
                else:
                    run.set_meta(**item.values)
        elif isinstance(item, _TimePointEnd):
            if run is not None and not run.failed and not run.ended:
                run.ensure_open()
                self._end_time_point(run, item.time_point, item.complete, item.export)
        elif isinstance(item, _End):
            if run is not None and not run.ended:
                if not run.failed:
                    run.ensure_open()
                self._end_run(run, item.outcome)
        elif isinstance(item, _Exported):
            try:
                self._exported(item)
            except Exception as error:  # of the record the copy was of, which may not be the one being written
                self._fail(error, item.run)

    def _end_time_point(self, run: _Run, time_point: int, complete: bool, export: bool) -> None:
        recorded, missing = run.touch_time_point(time_point)
        expected = run.info.tiles_per_time_point
        whole = complete and missing == 0 and (expected is None or recorded >= expected)
        export = export and bool(run.info.folder)
        run.write_counts(time_point)
        run.connection.execute(
            "UPDATE timepoint SET status=?, ended=?, export=? WHERE time_point=?",
            (COMPLETE if whole else PARTIAL, time.time(), "pending" if export else None, time_point),
        )
        run.uncommitted = True
        run.commit()
        self._tell("time_point", run, time_point=time_point, status=COMPLETE if whole else PARTIAL)
        if export:
            with self._lock:
                run.pending_exports += 1
            self._exports.put((run, time_point, False))
        else:
            run.retain()

    def _end_run(self, run: _Run, outcome: str) -> None:
        run.ended = True
        with self._lock:
            self._acquiring = max(0, self._acquiring - 1)
        if run.failed or run.connection is None:
            return
        for time_point in run.counts:
            run.write_counts(time_point)
        run.connection.execute("UPDATE timepoint SET status=? WHERE status=?", (PARTIAL, RUNNING))
        run.set_meta(finished=True, outcome=outcome, ended_at=time.time())
        run.commit()
        # A copy that could not be made is tried once more: the folder may have been away for a moment.
        for (time_point,) in run.connection.execute("SELECT time_point FROM timepoint WHERE export='failed' AND kept"):
            with self._lock:
                run.pending_exports += 1
            self._exports.put((run, int(time_point), True))
        self._tell("ended", run, outcome=outcome)
        self._maybe_close(run)

    def _exported(self, item: _Exported) -> None:
        run = item.run
        with self._lock:
            run.pending_exports -= 1
        if run.connection is not None and not run.failed:
            run.connection.execute(
                "UPDATE timepoint SET export=?, export_detail=? WHERE time_point=?",
                ("failed" if item.error else "done", item.error, item.time_point),
            )
            run.uncommitted = True
            run.retain()
            run.commit()
        if item.error:
            self.exports_failed += 1
            if self.exports_failed == 1 or self.exports_failed % 20 == 0:
                self._log.warning(
                    f"The mosaic of time point {item.time_point} could not be copied to the acquisition's folder "
                    f"({item.error}). It is kept on this computer. ({self.exports_failed} such so far.)"
                )
        self._tell("exported", run, time_point=item.time_point, error=item.error)
        self._maybe_close(run)

    def _maybe_close(self, run: _Run) -> None:
        if run.ended and run.pending_exports == 0:
            self._close_run(run)

    def _close_run(self, run: _Run) -> None:
        try:
            run.close()
        except Exception:
            self._log.exception(f"Could not close the mosaic record {run.path}")
        with self._lock:
            if run in self._open_runs:
                self._open_runs.remove(run)
        if run is self._run_now and run.ended:
            self._run_now = None
        self._tell("closed", run)
        self.check_budget()

    def _commit_all(self) -> None:
        for run in list(self._open_runs):
            if not run.failed:
                try:
                    run.commit()
                except Exception as error:
                    self._fail(error, run)

    def _disk_is_low(self) -> bool:
        now = time.monotonic()
        if now - self._last_space_check >= FREE_SPACE_CHECK_INTERVAL_S:
            self._last_space_check = now
            try:
                low = shutil.disk_usage(str(self._directory)).free < self.free_space_reserve_bytes
            except OSError:
                low = False
            if low and not self._low_disk:
                self._log.warning(
                    f"Less than {self.free_space_reserve_bytes / 1024**3:.1f} GB is free in {self._directory}: "
                    "the mosaic is no longer recorded there. The acquisition is not affected."
                )
                self._tell("low_disk", self._run_now)
            self._low_disk = low
        return self._low_disk

    def _fail(self, error: Exception, run: Optional[_Run] = None) -> None:
        run = run if run is not None else self._run_now
        self._log.exception(f"The mosaic record could not be written: {error}. The acquisition is not affected.")
        if run is not None and not run.failed:
            run.failed = True
            try:
                run.close()
            except Exception:
                pass
            with self._lock:
                if run in self._open_runs:
                    self._open_runs.remove(run)
            self._tell("error", run, error=str(error))

    def _tell(self, event: str, run: Optional[_Run], **details) -> None:
        listener = self._listener
        if listener is None:
            return
        if run is not None:
            details.update(path=str(run.path), entry_id=run.info.entry_id, folder=run.info.folder)
        try:
            listener(event, details)
        except Exception:
            self._log.debug("The mosaic recorder's listener failed.", exc_info=True)

    # --- The thread that copies time points into the acquisition's folder ---

    def _run_exports(self) -> None:
        while True:
            job = self._exports.get()
            if job is _STOP:
                break
            run, time_point, final = job
            error = None
            try:
                target = export_path(run.info.folder, time_point, run.info.time_point_padding)
                export_time_point(run.path, time_point, target, run.page_size)
            except Exception as failure:  # a slow or missing destination is the destination's problem
                error = f"{type(failure).__name__}: {failure}"
            self._queue.put(_Exported(run, time_point, error, final))


class MosaicRecord:
    """A record, open for reading. Close it when done (or use ``with``): it is opened read-only and may be
    read while the acquisition that writes it is running."""

    def __init__(self, path):
        self.path = str(path)
        if not os.path.isfile(self.path):
            raise FileNotFoundError(self.path)
        self._connection = _retry(lambda: sqlite3.connect(_read_only_uri(self.path), uri=True))
        try:
            self.meta: Dict[str, object] = {
                key: json.loads(value) for key, value in self._connection.execute("SELECT key, value FROM meta")
            }
            self._channels = {cid: name for cid, name in self._connection.execute("SELECT id, name FROM channel")}
        except Exception:
            self._connection.close()
            raise

    def __enter__(self) -> "MosaicRecord":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        self._connection.close()

    @property
    def channels(self) -> List[str]:
        return [self._channels[cid] for cid in sorted(self._channels)]

    @property
    def target_pixel_size_um(self) -> float:
        return float(self.meta.get("target_pixel_size_um") or 0.0)

    def time_points(self) -> List[TimePointInfo]:
        rows = self._connection.execute(
            "SELECT time_point, status, expected, recorded, missing, export, kept FROM timepoint ORDER BY time_point"
        )
        return [
            TimePointInfo(
                int(t), status or RUNNING, expected, int(recorded or 0), int(missing or 0), export, bool(kept)
            )
            for t, status, expected, recorded, missing, export, kept in rows
        ]

    def best_time_point(self) -> Optional[int]:
        """The time point to show: the latest complete one that is here, else the latest that is here."""
        here = [info for info in self.time_points() if info.kept]
        complete = [info.time_point for info in here if info.complete]
        if complete:
            return max(complete)
        return max((info.time_point for info in here), default=None)

    def tile_count(self, time_point: int) -> int:
        return self._connection.execute("SELECT COUNT(*) FROM tile WHERE time_point=?", (int(time_point),)).fetchone()[
            0
        ]

    def tiles(self, time_point: int, pixels: bool = True) -> Iterator[RecordTile]:
        """The tiles of a time point in the order they were written. With ``pixels=False`` only where and
        what they are."""
        columns = _TILE_COLUMNS if pixels else _TILE_COLUMNS.replace("codec, pixels", "codec, pixels IS NOT NULL")
        cursor = self._connection.execute(
            f"SELECT seq, {columns} FROM tile WHERE time_point=? ORDER BY seq", (int(time_point),)
        )
        for row in cursor:
            (seq, t, region, fov, channel, x_mm, y_mm, pixel_um, height, width, dtype, trailing) = row[:12]
            (well_row, well_col, origin_x, origin_y, z_planes, planes_missing, captured, raw_dir, raw_file_id) = row[
                12:21
            ]
            codec, data = row[21], row[22]
            image = None
            if pixels and data is not None:
                shape = (height, width, trailing) if trailing else (height, width)
                image = decode_pixels(codec, data, dtype, shape)
            yield RecordTile(
                time_point=int(t),
                region=region or "",
                fov=int(fov),
                channel=self._channels.get(channel, str(channel)),
                x_mm=x_mm,
                y_mm=y_mm,
                pixel_size_um=pixel_um,
                image=image,
                well_row=int(well_row or 0),
                well_col=int(well_col or 0),
                well_origin_mm=(origin_x, origin_y) if origin_x is not None else None,
                z_planes=int(z_planes or 0),
                planes_missing=int(planes_missing or 0),
                captured_at=captured or 0.0,
                raw_dir=raw_dir or "",
                raw_file_id=raw_file_id or "",
                seq=int(seq),
                size_px=(int(height or 0), int(width or 0)) if data else (0, 0),
            )


def record_for_folder(folder: Optional[str], entry_id: Optional[str] = None, time_point: Optional[int] = None):
    """:func:`find_record` for an acquisition's folder, with Squid's own history folder. ``entry_id`` when the
    history knows the acquisition under another id than its folder gives (a folder that was moved)."""
    from squid.acquisition_history import entry_id_for, history_dir

    if not folder and not entry_id:
        return None
    try:
        return find_record(history_dir(), entry_id or entry_id_for(folder), folder, time_point)
    except Exception:
        squid.logging.get_logger(__name__).exception(f"Could not look for the mosaic record of {folder}")
        return None


def find_record(
    history_directory, entry_id: Optional[str], folder: Optional[str], time_point: Optional[int] = None
) -> Optional[str]:
    """The record to read for an acquisition: the one on this computer, or the copy of a time point in the
    acquisition's folder (the latest that has one, unless a time point is asked for)."""
    if entry_id and history_directory is not None:
        local = local_record_path(history_directory, entry_id)
        if local.is_file():
            if time_point is None:
                return str(local)
            try:
                with MosaicRecord(local) as record:
                    if any(info.kept and info.time_point == time_point for info in record.time_points()):
                        return str(local)
            except (sqlite3.Error, OSError, ValueError):
                pass
    if not folder:
        return None
    copies = _exported_copies(folder)
    if time_point is not None:
        return copies.get(int(time_point))
    return copies[max(copies)] if copies else None
