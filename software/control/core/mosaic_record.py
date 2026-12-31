"""The mosaic an acquisition leaves on disk.

A record is one SQLite file: for each field of view and channel of a time point, the image as the mosaic
shows it (reduced to a pixel size, z planes projected), with where and when it was taken and which raw file it
came from. The mosaic and plate views are rebuilt from records at any time, whether or not the acquisition's
own images are still on this computer.

An acquisition leaves two kinds of record. Each is written once, at a pixel size that is fixed before its
first tile is written; no record is ever rewritten at another.

- The **local copy** (``<history folder>/mosaics/<entry id>.mosaic.sqlite``): every time point, at a coarse pixel
  size (:func:`local_copy_pixel_size_for`), on this computer, outside the acquisition's folder. It stays whatever
  happens to the acquisition's folder, and Squid removes it only when the user says so
  (:mod:`control.core.mosaic_copies`).
- The **detail**, at the mosaic's own pixel size: one file per time point in the acquisition's folder
  (``<time point>/mosaic_view/mosaic_record.sqlite``). It is written on this computer first, in a working file
  (``<entry id>.work.sqlite``), so that whatever uploads or removes the acquisition's data never meets a file
  that is being written; when a time point ends it is copied into the acquisition's folder (written under
  another name, renamed when complete, never opened again by Squid) and leaves the working file. The working
  file goes when the acquisition has ended and no copy is owed; a time point whose copy could not be made stays
  in it.

- :class:`MosaicRecorder` writes both, on its own thread. Nothing an acquisition calls here waits for the
  disk: when the recorder cannot keep up, a tile's detail is recorded without its pixels (it shows as missing
  when that record is opened) and the local copy still gets them, reduced by the thread that handed the tile in.
- :class:`DoneFile` is the ``.done`` marker of a folder, for when another program takes the folder away on
  seeing it: the recorder writes it once the folder's copy is in.
- :class:`MosaicRecord` reads a record; :func:`replay_plan` says which files show an acquisition best.
- :func:`read_view_file` and :func:`write_view_file` keep which acquisitions the Mosaic View shows, so that it
  can be brought back after it was cleared or Squid was closed.
"""

import contextlib
import json
import math
import os
import queue
import shutil
import sqlite3
import threading
import time
import urllib.parse
import zlib
from concurrent.futures import Future, InvalidStateError
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Dict, Iterator, List, Optional, Tuple

import numpy as np

import squid.logging

SCHEMA_VERSION = 1
LOCAL_DIR_NAME = "mosaics"
LOCAL_SUFFIX = ".mosaic.sqlite"  # the local copy
WORK_SUFFIX = ".work.sqlite"  # the detail, until it is in the acquisition's folder
VIEW_FILE_NAME = "view.json"
EXPORT_DIR_NAME = "mosaic_view"
EXPORT_FILE_NAME = "mosaic_record.sqlite"

QUEUE_BYTES = 128 * 1024 * 1024  # pixels waiting to be written; past it tiles are recorded without pixels
QUEUE_ITEMS = 50_000  # and past this many waiting tiles, they are only counted
COMMIT_INTERVAL_S = 0.5
# Tiles are blobs of tens to hundreds of kilobytes. With SQLite's largest page, large ones are written five
# times faster than with its default (measured); each tile wastes up to a page, so a record of small tiles gets
# small pages. A record's page size is chosen when its first tile comes (:func:`page_size_for`).
MAX_PAGE_SIZE = 65536


def page_size_for(tile_bytes: int) -> int:
    """The page size for a record whose tiles take about ``tile_bytes`` each: a tile spans eight pages or more
    (little slack), up to the largest page there is."""
    size = 4096
    while size < MAX_PAGE_SIZE and size * 8 < tile_bytes:
        size *= 2
    return size


FREE_SPACE_RESERVE_BYTES = 2 * 1024**3  # below this much free space no more pixels are written
FREE_SPACE_CHECK_INTERVAL_S = 2.0

# The local copy's pixel size, unless the recorder is given another. None: the mosaic's pixel size as the
# acquisition started with it. Never finer than the tiles are, and coarser when a time point of the
# acquisition, as planned, would take more than the limit below.
LOCAL_COPY_PIXEL_SIZE_UM: Optional[float] = None
LOCAL_COPY_MAX_BYTES_PER_TIME_POINT = 512 * 1024**2
LOCAL_COPY_PIXEL_SIZE_STEP_UM = 0.5  # a pixel size made coarser for the limit is rounded up to this
COMPRESSION_RATIO = 0.5  # camera images compress to about half
DONE_FILE_TIMEOUT_S = 300.0  # a folder's .done is written this long after it was due, copy or no copy
READ_BATCH_BYTES = 64 * 1024**2  # images read from a record at a time, when it is read back in parts
MAX_VIEW_SOURCES = 64  # acquisitions the view file remembers
# Copies for acquisitions' folders that may wait at once. A folder that stops answering (a network drive)
# holds up the copies behind it: past this many, a time point's copy is not queued, and it stays on this
# computer as one that could not be made.
MAX_QUEUED_EXPORTS = 64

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
    footprint_h_um REAL, footprint_w_um REAL,  -- of a tile kept reduced: what it covered before, NULL otherwise
    codec TEXT, pixels BLOB,                -- NULL pixels: known, not recorded
    UNIQUE(time_point, region, fov, channel)
);
-- A time point's tiles in the order they were written, without sorting rows that carry their pixels.
CREATE INDEX IF NOT EXISTS tile_order ON tile(time_point, seq);
"""
_TILE_COLUMNS = (
    "time_point, region, fov, channel, x_mm, y_mm, pixel_um, height, width, dtype, trailing, well_row, well_col, "
    "well_origin_x, well_origin_y, z_planes, planes_missing, captured, raw_dir, raw_file_id, "
    "footprint_h_um, footprint_w_um, codec, pixels"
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
    # Of a tile that is kept reduced (in a local copy): the (height, width) in um it covered before it was. Its
    # image, rounded up to whole pixels, covers a little more; shown again, it is fitted to this.
    footprint_um: Optional[Tuple[float, float]] = None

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
    # How the copy for the acquisition's folder went: pending, done, failed (its detail stays on this
    # computer), gone (the folder was no longer there), or None when no copy was asked for.
    export: Optional[str]
    kept: bool  # this file still has the time point's tiles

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


def _sqlite_uri(path, mode: str) -> str:
    """SQLite's URI of a file. Not ``Path.as_uri()``: SQLite takes no server name in front of the path, so a
    network path (``\\\\server\\share\\...``) is written with an empty one and both of its slashes. The path
    is not resolved either: that turns a mapped drive into its network path, and asks the network."""
    text = urllib.parse.quote(os.path.abspath(str(path)).replace("\\", "/"), safe="/:")
    if not text.startswith("/"):
        text = "/" + text  # C:/... -> /C:/...
    return f"file://{text}?mode={mode}"


def _read_only_uri(path) -> str:
    return _sqlite_uri(path, "ro")


def _folder_is_gone(folder) -> Optional[bool]:
    """Whether a folder was taken away. True: it is not there and what it was in can be reached. False: it is
    there. None: it cannot be told, because nothing above it answers either (a network share that is away,
    a drive that was unplugged) or it may not be looked at; it may well be back."""
    path = os.path.abspath(str(folder))
    try:
        os.stat(path)
        return False
    except FileNotFoundError:
        pass
    except OSError:
        return None
    parent = os.path.dirname(path)
    while parent and parent != path:
        try:
            os.stat(parent)
            return True
        except FileNotFoundError:
            path, parent = parent, os.path.dirname(parent)
        except OSError:
            return None
    return None


def _retry(action, attempts: int = 4, wait_s: float = 0.25):
    """Run ``action``; a file another program holds for a moment (a virus scanner, an indexer) is tried again."""
    for attempt in range(attempts):
        try:
            return action()
        except (PermissionError, sqlite3.OperationalError):
            if attempt == attempts - 1:
                raise
            time.sleep(wait_s * (attempt + 1))


class _Handover:
    """What a copy into an acquisition's folder asks at each step: whether the folder is being handed over
    (a ``.done`` of it, or of the acquisition it is in, is due or written). ``files``: those markers, or a
    function that gives them."""

    def __init__(self, files=(), should_stop: Optional[Callable[[], bool]] = None):
        self._files = files
        self._should_stop = should_stop

    def files(self) -> List["DoneFile"]:
        return list(self._files() if callable(self._files) else self._files)

    def due(self) -> bool:
        """The copy is to be given up: nothing more should be started in the folder."""
        return (self._should_stop is not None and self._should_stop()) or any(f.due for f in self.files())

    def released(self) -> bool:
        """A marker is written (or being written): the folder is not touched again, not even to tidy up."""
        return any(f.released for f in self.files())

    @contextlib.contextmanager
    def last_step(self):
        """For the copy's last step, which puts the finished file in place: made inside this, and only when it
        gives True. No marker of the folder can be written while it lasts."""
        with contextlib.ExitStack() as stack:
            for file in self.files():
                stack.enter_context(file.holding())
            yield not self.due()


def export_time_point(
    record_path,
    time_point: int,
    target: str,
    page_size: int = MAX_PAGE_SIZE,
    should_stop: Optional[Callable[[], bool]] = None,
    handover: Optional[_Handover] = None,
) -> str:
    """Copy one time point of a record into a file of its own at ``target``. The file appears under its name
    only when it is complete. The folder of the time point must still be there: an acquisition's folder that
    was moved away is not made again (:class:`FolderGone`; a folder that cannot be reached is another matter,
    and an ordinary failure). ``should_stop`` or ``handover``: asked before each step and during the copy;
    once the folder is being handed over the copy is given up (:class:`CopyAbandoned`) and what was written
    of it is removed, unless the folder's ``.done`` is out already: then nothing in it is touched."""
    target_dir = os.path.dirname(target)
    time_point_dir = os.path.dirname(target_dir)
    if handover is None:
        handover = _Handover(should_stop=should_stop)

    def check(when: str) -> None:
        if handover.due():
            raise CopyAbandoned(f"The folder was handed over {when}: {time_point_dir}")

    check("before the copy began")
    gone = _folder_is_gone(time_point_dir)
    if gone:
        raise FolderGone(f"The time point's folder is gone: {time_point_dir}")
    if gone is None:
        raise OSError(f"The time point's folder cannot be reached: {time_point_dir}")
    check("before the copy began")
    made_dir = True
    try:
        os.mkdir(target_dir)  # this one folder only: a time point's folder taken away just now stays away
    except FileExistsError:
        made_dir = False
    partial = target + ".partial"
    try:
        if os.path.exists(partial):
            os.remove(partial)
        check("before the copy began")
        connection = sqlite3.connect(_sqlite_uri(partial, "rwc"), uri=True)
        try:
            # Asked every so many steps of SQLite's; a non-zero answer ends the statement that is running.
            connection.set_progress_handler(lambda: 1 if handover.due() else 0, 20000)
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
                connection.set_progress_handler(None, 0)
                try:
                    connection.rollback()
                    connection.execute("DETACH DATABASE source")
                except sqlite3.Error:
                    pass
        finally:
            connection.close()
        with handover.last_step() as allowed:
            if not allowed:
                raise CopyAbandoned(f"The folder was handed over while the copy was made: {time_point_dir}")
            _retry(lambda: os.replace(partial, target))
    except BaseException as failure:
        if not handover.released():
            try:  # nothing half-made stays in a folder that somebody else may be taking away
                _retry(lambda: os.remove(partial))
            except OSError:
                pass
            if made_dir:
                try:
                    os.rmdir(target_dir)
                except OSError:
                    pass
        if isinstance(failure, sqlite3.OperationalError) and handover.due():
            raise CopyAbandoned(f"The folder was handed over while the copy was made: {time_point_dir}") from None
        raise
    return target


LOCAL_COPY_ESTIMATE_RATIO = 0.6  # what a local copy's tiles are taken to compress to, when its pixel size is decided
EXPORT_RETRY_WAIT_S = 0.5


class FolderGone(FileNotFoundError):
    """The folder a time point's copy was for is no longer there: the copy can never be made."""


class CopyAbandoned(Exception):
    """A copy was given up: the folder it was for has been handed over (its ``.done`` is written)."""


def local_copy_pixel_size_for(
    info: RunInfo,
    tile: "RecordTile",
    wanted_um: float = LOCAL_COPY_PIXEL_SIZE_UM,
    max_bytes: Optional[int] = LOCAL_COPY_MAX_BYTES_PER_TIME_POINT,
) -> float:
    """The pixel size an acquisition's local copy is kept at. Decided once, from the acquisition's first tile and
    what it planned, and never changed afterwards: ``wanted_um``, not finer than the tile is, and as much
    coarser as it takes for a time point (``info.tiles_per_time_point`` tiles like this one) to stay under
    ``max_bytes``, as far as can be told in advance: the tiles are taken to compress as camera images do. An
    acquisition that does not say how many tiles it plans gets ``wanted_um``."""
    pixel = max(float(wanted_um or 0.0), float(tile.pixel_size_um))
    image, tiles = tile.image, info.tiles_per_time_point
    if image is None or not tiles or not max_bytes or pixel <= 0:
        return pixel
    planned = tiles * image.nbytes * (tile.pixel_size_um / pixel) ** 2 * LOCAL_COPY_ESTIMATE_RATIO
    if planned > max_bytes:
        pixel *= math.sqrt(planned / max_bytes)
        pixel = math.ceil(pixel / LOCAL_COPY_PIXEL_SIZE_STEP_UM - 1e-9) * LOCAL_COPY_PIXEL_SIZE_STEP_UM
    return pixel


def reduce_tile(tile: "RecordTile", pixel_um: Optional[float]) -> "RecordTile":
    """``tile`` as a local copy keeps it: reduced to ``pixel_um``, or itself when it is no finer than that (a
    local copy's tiles are at its pixel size, or as they came when they came coarser). A reduced tile says what
    it covered before (``footprint_um``): its whole pixels cover a little more."""
    if tile.image is None or not pixel_um or tile.pixel_size_um >= pixel_um * (1 - 1e-6):
        return tile
    from control.core.mosaic_utils import resample_tile_to_pixel_size

    image = resample_tile_to_pixel_size(tile.image, tile.pixel_size_um, pixel_um)
    if image is tile.image:
        return tile
    footprint = (tile.image.shape[0] * float(tile.pixel_size_um), tile.image.shape[1] * float(tile.pixel_size_um))
    return replace(tile, image=image, pixel_size_um=float(pixel_um), footprint_um=footprint)


class DoneFile:
    """The ``.done`` marker of a folder. An acquisition leaves it when it has finished writing there, and
    another program may upload the folder and take it away on seeing it. So it goes to the recorder with
    the end of the time point (or of the acquisition), which writes it when the mosaic record's copy for the
    folder is in or could not be made. From the moment it is written Squid puts nothing more into the folder.

    It does not wait for ever for that copy (:meth:`write_after`). When that time is up, whoever is writing
    into the folder (it said so: :meth:`claim`) sees that the marker is due, stops, and writes it; were it
    stuck, the marker is written without it a little later. A marker that could not be written (the folder
    does not answer) is tried again a few times; one whose folder was taken away has nothing to mark.

    The acquisition's own images are another matter (:meth:`wait_for`): they are saved behind the acquisition,
    and the marker is not there before they are, however long that takes and whoever asks for it. When some of
    them never will be, the folder is :attr:`incomplete` and gets no marker; nor does the folder above it."""

    GRACE_S = 30.0  # for whoever writes into the folder to stop, once the marker is due
    RETRY_WAITS_S = (2.0, 10.0, 30.0, 60.0, 120.0)  # after a write that failed

    def __init__(self, folder, write: Optional[Callable[[str], None]] = None):
        self.folder = str(folder)
        self._key = os.path.normcase(os.path.abspath(self.folder))
        self._write = write or _write_done_file
        self._lock = threading.RLock()
        self._claimed = False
        self._due = False
        self._released = False
        self._writing = False
        self._written = False
        self._failures = 0
        self._timer: Optional[threading.Timer] = None
        self._holds = 0  # see wait_for
        self._asked = False  # write() was called while it was held: written when the last hold goes
        self._incomplete = False
        # Done when nothing more will be done about the marker: it is written, its folder is gone, or it
        # could not be written and is not tried again. The marker of the folder above waits for this one's.
        self.settled: Future = Future()

    @property
    def written(self) -> bool:
        """It is there, or its folder is gone: nothing is left to do."""
        return self._written

    @property
    def incomplete(self) -> bool:
        """Something that belongs in the folder never will be there: no marker is written."""
        return self._incomplete

    @property
    def released(self) -> bool:
        """It is written or being written: nothing more may be put into the folder."""
        return self._released

    @property
    def due(self) -> bool:
        """It should be written now: whoever is writing into the folder stops."""
        return self._due or self._released

    @property
    def claimed(self) -> bool:
        """Somebody writes into the folder and will write the marker when through."""
        return self._claimed

    def claim(self) -> None:
        """Said by whoever writes into the folder and will call :meth:`write` when through."""
        with self._lock:
            self._claimed = True

    def covers(self, path) -> bool:
        """Whether ``path`` is the marker's folder or in it."""
        key = os.path.normcase(os.path.abspath(str(path)))
        return key == self._key or key.startswith(self._key.rstrip("\\/") + os.sep)

    def wait_for(self, future) -> "DoneFile":
        """Not before ``future`` (a ``concurrent.futures.Future``) is done: the acquisition's images for the
        folder are still being saved until then. :meth:`write` before that only says that the marker is
        wanted, and that nothing but those images goes into the folder any more; it is then written when
        ``future`` is done, on the thread that completes it. Not at all when ``future`` is done with False:
        what was waited for (images, or the marker of a folder inside this one) will not be there."""
        with self._lock:
            if self._written:
                return self
            self._holds += 1
        gone = []  # a future calls back once; all the same, a hold goes once

        def let_go(future) -> None:
            with self._lock:
                if gone:
                    return
                gone.append(True)
                self._holds -= 1
                failed = future.cancelled() or future.exception() is not None or future.result() is False
                missing = failed and not self._incomplete  # said once
                self._incomplete = self._incomplete or failed
                write = self._holds == 0 and self._asked
            if missing:
                squid.logging.get_logger(__name__).error(
                    f"No .done is written in {self.folder}: something that belongs in it was not saved. A program "
                    "that waits for the .done leaves this folder where it is; add an empty .done to have it taken."
                )
                self._settle(False)
            if write:
                self.write()

        future.add_done_callback(let_go)
        return self

    @property
    def held(self) -> bool:
        """The folder's images are still being saved."""
        return self._holds > 0

    def holding(self):
        """While held (``with marker.holding():``) the marker is not written. For the last step of a write
        into the folder, which must not straddle it."""
        return self._lock

    def _start_timer(self, seconds: float, action) -> threading.Timer:
        timer = threading.Timer(max(0.0, float(seconds)), action)
        timer.daemon = True
        timer.start()
        return timer

    def write_after(self, seconds: float) -> "DoneFile":
        """Have it written in ``seconds`` at the latest (and the time :attr:`GRACE_S`, when somebody who
        writes into the folder has to stop first)."""
        with self._lock:
            if not self._released and self._timer is None:
                self._timer = self._start_timer(seconds, self._fall_due)
        return self

    def _fall_due(self) -> None:
        with self._lock:
            if self._released:
                return
            self._due = True
            if self._claimed:
                self._timer = self._start_timer(self.GRACE_S, self.write)
                return
        self.write()

    def write(self) -> bool:
        """Write it now, unless it was written or is being, or the folder is :attr:`incomplete`; or, while the
        folder's images are still being saved (:meth:`wait_for`), when they are. True when it is there after
        this call."""
        with self._lock:
            if self._written or self._writing:
                return False
            self._released = True
            timer, self._timer = self._timer, None
            if self._holds > 0:
                self._asked = True
            elif not self._incomplete:
                self._writing = True
            writing = self._writing
        if timer is not None:
            timer.cancel()
        if not writing:
            return False
        log = squid.logging.get_logger(__name__)
        done, error = False, None
        try:
            self._write(self.folder)
            done = True
        except FileNotFoundError as failure:
            if _folder_is_gone(self.folder):
                log.info(f"No .done written in {self.folder}: the folder is gone.")
                done = True
            else:
                error = failure
        except Exception as failure:
            error = failure
        again = None
        with self._lock:
            self._writing = False
            self._written = done
            if not done:
                self._failures += 1
                if self._failures <= len(self.RETRY_WAITS_S):
                    again = self.RETRY_WAITS_S[self._failures - 1]
                    self._timer = self._start_timer(again, self.write)
        if not done:
            later = f"it is tried again in {again:g} s" if again is not None else "it is not tried again"
            log.warning(f"Could not write .done in {self.folder} ({type(error).__name__}: {error}); {later}.")
        if done or again is None:
            self._settle(done)
        return done

    def _settle(self, written: bool) -> None:
        try:
            self.settled.set_result(written)
        except InvalidStateError:
            pass


def _write_done_file(folder: str) -> None:
    with open(os.path.join(folder, ".done"), "w"):
        pass


class _Plan:
    """What the local copy of an acquisition is reduced to. Made when the acquisition begins; the pixel size is
    set once (:meth:`decide`), by the first tile with pixels that asks."""

    def __init__(self, info: RunInfo, wanted_um: float, max_bytes: Optional[int]):
        self.info = info
        self.wanted_um = float(wanted_um)
        self.max_bytes = max_bytes
        self.pixel_um: Optional[float] = None
        self._lock = threading.Lock()

    def decide(self, tile: "RecordTile") -> Optional[float]:
        """The local copy's pixel size, decided here when it was not yet and ``tile`` has pixels. From whichever
        thread asks first: the recorder's, or (the disk being behind from the start) the one that hands the
        tiles in. Every tile of the local copy is then reduced to the same."""
        if self.pixel_um is None and tile.image is not None:
            with self._lock:
                if self.pixel_um is None:
                    self.pixel_um = local_copy_pixel_size_for(self.info, tile, self.wanted_um, self.max_bytes)
        return self.pixel_um


class _File:
    """One record file, open for writing. Used on the recorder's thread only."""

    # Both of an acquisition's files are in one folder on one disk: a write that fails there ends both.

    def __init__(self, path: Path, info: RunInfo, kind: str):
        self.path = path
        self.info = info
        self.kind = kind  # "detail" or "local_copy"
        self.connection: Optional[sqlite3.Connection] = None
        self.channels: Dict[str, int] = {}
        self.counts: Dict[int, List[int]] = {}  # time point -> [recorded, missing]
        self.dirty: set = set()  # time points whose counts are not written yet
        self.uncommitted = False
        self.page_size = MAX_PAGE_SIZE
        self.meta_to_come: dict = {}  # said before the file was made
        self.pruned: set = set()  # time points whose tiles this file no longer keeps

    def ensure_open(self, first_tile: Optional["RecordTile"] = None) -> None:
        """Make the file, when the first tile comes (its size decides the file's page size) or, with no tile
        yet, when there is something else to write."""
        if self.connection is not None:
            return
        image = first_tile.image if first_tile is not None else None
        self.open(page_size_for(int(image.nbytes * COMPRESSION_RATIO)) if image is not None else 16384)
        if self.meta_to_come:
            self.set_meta(**self.meta_to_come)
            self.meta_to_come = {}

    def open(self, page_size: int = MAX_PAGE_SIZE) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(str(self.path), check_same_thread=False)
        try:
            connection.execute(f"PRAGMA page_size={int(page_size)}")  # of a new file; one that exists keeps its own
            self.page_size = int(connection.execute("PRAGMA page_size").fetchone()[0])
            mode = connection.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            if str(mode).lower() != "wal":  # a folder that is not on a local disk
                connection.execute("PRAGMA journal_mode=DELETE")
            connection.execute("PRAGMA synchronous=NORMAL")
            connection.execute("PRAGMA journal_size_limit=67108864")
            connection.executescript(_SCHEMA)
            channels = {name: cid for cid, name in connection.execute("SELECT id, name FROM channel")}
            rows = connection.execute("SELECT time_point, recorded, missing, kept FROM timepoint").fetchall()
        except BaseException:
            connection.close()  # or the file stays held (on Windows: cannot be removed) until Python lets go
            raise
        self.connection = connection
        self.channels = channels
        for time_point, recorded, missing, kept in rows:
            self.counts[int(time_point)] = [int(recorded or 0), int(missing or 0)]
            if not kept:
                self.pruned.add(int(time_point))
        info = self.info
        self.set_meta(
            schema_version=SCHEMA_VERSION,
            kind=self.kind,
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

    def tell(self, **values) -> None:
        """Facts for the file's meta, whether or not the file is made yet."""
        if self.connection is None:
            self.meta_to_come.update(values)
        else:
            self.set_meta(**values)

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

    def add(self, tile: RecordTile, with_pixels: bool) -> bool:
        """Take a tile in. False for a tile of a time point this file no longer keeps."""
        connection = self.connection
        if tile.time_point in self.pruned:
            return False
        counts = self.touch_time_point(tile.time_point)
        self.dirty.add(tile.time_point)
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
            return True
        if before is not None:
            counts[0 if before[1] else 1] -= 1
        planes_missing = tile.planes_missing + (int(before[0] or 0) if before is not None else 0)
        codec, pixels, height, width, dtype, trailing = None, None, 0, 0, "", 0
        if image is not None:
            height, width = int(image.shape[0]), int(image.shape[1])
            dtype, trailing = image.dtype.str, (int(image.shape[2]) if image.ndim == 3 else 0)
            codec, pixels = encode_pixels(image)
        origin = tile.well_origin_mm or (None, None)
        footprint = tile.footprint_um if image is not None and tile.footprint_um else (None, None)
        connection.execute(
            f"INSERT OR REPLACE INTO tile({_TILE_COLUMNS}) VALUES({', '.join('?' * 24)})",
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
                footprint[0],
                footprint[1],
                codec,
                pixels,
            ),
        )
        counts[0 if pixels is not None else 1] += 1
        self.uncommitted = True
        return True

    def write_counts(self, time_point: int) -> None:
        recorded, missing = self.counts.get(time_point, (0, 0))
        self.connection.execute(
            "UPDATE timepoint SET recorded=?, missing=? WHERE time_point=?", (recorded, missing, time_point)
        )
        self.dirty.discard(time_point)

    def incomplete_tiles(self, time_point: int) -> int:
        """Tiles of a time point that are not all of their field of view: a plane was left out, or fewer
        planes came than the acquisition takes of each."""
        planes = int(self.info.planes_per_tile or 1)
        return self.connection.execute(
            "SELECT COUNT(*) FROM tile WHERE time_point=? AND pixels IS NOT NULL "
            "AND (planes_missing > 0 OR z_planes < ?)",
            (time_point, planes),
        ).fetchone()[0]

    def finish_time_point(self, time_point: int, complete: bool) -> str:
        """A time point is over (``complete``: the acquisition got through it). Returns what this file has of
        it. Complete: the acquisition got through it, every tile it planned is here with its pixels, and every
        one of them is all the planes of its field of view."""
        recorded, missing = self.touch_time_point(time_point)
        expected = self.info.tiles_per_time_point
        whole = (
            complete
            and missing == 0
            and (expected is None or recorded >= expected)
            and self.incomplete_tiles(time_point) == 0
        )
        status = COMPLETE if whole else PARTIAL
        self.write_counts(time_point)
        self.connection.execute(
            "UPDATE timepoint SET status=?, ended=? WHERE time_point=?", (status, time.time(), time_point)
        )
        self.uncommitted = True
        return status

    def finish(self, outcome: str) -> None:
        """The acquisition is over."""
        for time_point in self.counts:
            self.write_counts(time_point)
        self.connection.execute("UPDATE timepoint SET status=? WHERE status=?", (PARTIAL, RUNNING))
        self.set_meta(finished=True, outcome=outcome, ended_at=time.time())

    def commit(self) -> None:
        if self.connection is not None and self.uncommitted:
            for time_point in list(self.dirty):
                self.write_counts(time_point)
            self.connection.commit()
            self.uncommitted = False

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


class _Run(_File):
    """The records of one acquisition, open for writing: this file is the detail (the working file), and
    :attr:`local_copy` the local copy. Used on the recorder's thread only."""

    def __init__(self, directory: Path, info: RunInfo, plan: _Plan):
        super().__init__(Path(directory) / f"{info.entry_id}{WORK_SUFFIX}", info, "detail")
        self.local_copy = _File(Path(directory) / f"{info.entry_id}{LOCAL_SUFFIX}", info, "local_copy")
        self.plan = plan
        self.pending_exports = 0
        self.ended = False
        self.failed = False
        # Time points that were ended, with what was said then: (the acquisition got through it, a copy for
        # the acquisition's folder was asked for).
        self.ended_points: Dict[int, Tuple[bool, bool]] = {}
        # Counted up whenever an ended time point changes: a copy made of an earlier version does not count.
        self.versions: Dict[int, int] = {}
        self.reopened: set = set()  # ended time points that got a tile since: to be ended again
        # Ended time points whose detail has left this file, and whose local copy got a tile since.
        self.local_copy_reopened: set = set()
        self.retried: set = set()  # time points whose copy was tried once more after the acquisition ended
        # Time points whose folder is handed over when their copy is in (their end came with a .done marker):
        # nothing more goes into that folder, so a frame that comes late for one reaches the local copy only.
        self.sealed: set = set()
        self.done_at_close: List[DoneFile] = []  # the markers that wait for the acquisition's last copy
        self.local_copy_size_told = False  # the local copy's meta says what pixel size it is kept at

    def open_files(self, tile: Optional[RecordTile] = None, small: Optional[RecordTile] = None) -> None:
        """Make both files (``tile`` and ``small``: the first tile as each of them keeps it)."""
        if self.failed:
            return
        self.ensure_open(tile)
        self.local_copy.ensure_open(small if small is not None else tile)

    def tell_both(self, **values) -> None:
        self.tell(**values)
        self.local_copy.tell(**values)

    def both(self, sql: str, parameters: tuple = ()) -> None:
        """A statement about a time point (how its copy went) for both files."""
        for file in (self, self.local_copy):
            if file.connection is not None:
                file.connection.execute(sql, parameters)
                file.uncommitted = True

    def commit(self) -> None:
        super().commit()
        self.local_copy.commit()

    def retain(self) -> None:
        """Remove from the working file the tiles of the time points it need not keep any longer: those that
        wait for no copy (it is in the acquisition's folder, the folder is gone, or none was asked for), once
        a later time point has ended or the acquisition has. Until then a frame that comes late can still
        join its time point, and the copy be made again."""
        connection = self.connection
        rows = connection.execute("SELECT time_point, export, kept FROM timepoint").fetchall()
        last_ended = max(self.ended_points, default=None)
        for time_point, export, kept in rows:
            if not kept or export in ("pending", "failed") or time_point in self.reopened:
                continue
            if self.ended or (last_ended is not None and time_point < last_ended):
                connection.execute("DELETE FROM tile WHERE time_point=?", (time_point,))
                connection.execute("UPDATE timepoint SET kept=0 WHERE time_point=?", (time_point,))
                self.pruned.add(int(time_point))
                self.uncommitted = True

    def owes_copies(self) -> bool:
        """Whether a time point's detail is in this file only: its copy for the acquisition's folder is
        still to be made, or could not be."""
        if self.connection is None:
            return False
        return bool(
            self.connection.execute(
                "SELECT COUNT(*) FROM timepoint WHERE export IN ('pending', 'failed') AND kept"
            ).fetchone()[0]
        )

    def take_done_files(self) -> List[DoneFile]:
        waiting, self.done_at_close = self.done_at_close, []
        return waiting

    def close(self) -> None:
        try:
            super().close()
        finally:
            self.local_copy.close()


class _Begin:
    def __init__(self, info: RunInfo, plan: _Plan):
        self.info, self.plan = info, plan


class _Meta:
    def __init__(self, values: dict):
        self.values = values


class _Reduced:
    """A tile whose pixels the detail does not get (the disk is behind), with the tile as the local copy keeps
    it, reduced by the thread that handed it in."""

    def __init__(self, tile: RecordTile, small: RecordTile):
        self.tile, self.small = tile, small


class _TimePointEnd:
    def __init__(self, time_point: int, complete: bool, export: bool, done: Optional[DoneFile] = None):
        self.time_point, self.complete, self.export = int(time_point), bool(complete), bool(export)
        self.done = done


class _End:
    def __init__(self, outcome: str, done: Optional[DoneFile] = None, time_points=None):
        self.outcome, self.done = outcome, done
        self.time_points: Dict[int, DoneFile] = dict(time_points or {})  # see MosaicRecorder.end


def _done_files_of(item) -> List[DoneFile]:
    """The markers that came with a message, those of time points ahead of the acquisition's."""
    files = list(getattr(item, "time_points", {}).values())
    done = getattr(item, "done", None)
    return files + ([done] if isinstance(done, DoneFile) else [])


class _Exported:
    def __init__(self, run: _Run, time_point: int, error: Optional[str], final: bool, version: int = 0, gone=False):
        self.run, self.time_point, self.error, self.final, self.version = run, time_point, error, final, version
        self.gone = gone  # the folder the copy was for is no longer there


class _Flush:
    def __init__(self):
        self.done = threading.Event()
        self.idle = True  # no copy for an acquisition's folder was still being made


_STOP = object()


class MosaicRecorder:
    """Writes the records of the running acquisition. Every method may be called from any thread and returns
    at once; ``listener(event, details)`` is called on the recorder's threads.

    ``local_copy_pixel_size_um`` and ``local_copy_max_bytes`` (numbers, or functions that say) are what
    :func:`local_copy_pixel_size_for` decides an acquisition's local copy pixel size from, read when it begins."""

    def __init__(
        self,
        history_directory,
        queue_bytes: int = QUEUE_BYTES,
        free_space_reserve_bytes: int = FREE_SPACE_RESERVE_BYTES,
        listener: Optional[Callable[[str, dict], None]] = None,
        local_copy_pixel_size_um=None,
        local_copy_max_bytes=None,
    ):
        self._log = squid.logging.get_logger(self.__class__.__name__)
        self._directory = local_record_dir(history_directory)
        self.local_copy_pixel_size_um = local_copy_pixel_size_um
        self.local_copy_max_bytes = local_copy_max_bytes
        self.queue_bytes = int(queue_bytes)
        self.free_space_reserve_bytes = int(free_space_reserve_bytes)
        self._listener = listener
        self._queue: "queue.SimpleQueue" = queue.SimpleQueue()
        self._exports: "queue.SimpleQueue" = queue.SimpleQueue()
        self._lock = threading.Lock()
        self._queued_bytes = 0
        self._queued_tiles = 0
        self._stopped = False
        self._plan: Optional[_Plan] = None  # of the acquisition that began last
        self.tiles_written = 0  # into the detail, with their pixels
        self.tiles_without_pixels = 0  # into the detail, without
        self.local_copy_tiles_without_pixels = 0
        self.tiles_reduced_by_sender = 0  # the detail without pixels, the local copy with
        self.tiles_after_copy = 0  # came when their time point's detail had left: the local copy has them
        self.tiles_lost = 0  # not even their place was recorded
        self.exports_failed = 0
        self._exports_queued = 0
        self._markers_queued = 0  # .done markers on their way to the thread that writes into folders
        self._watched: List[DoneFile] = []  # the markers that are not written yet (see watch)
        self._run_now: Optional[_Run] = None
        self._open_runs: List[_Run] = []
        self._low_disk = False
        self._local_copy_low_disk = False
        self._last_space_check = 0.0
        self._exports_open = True  # the thread that writes into acquisitions' folders still takes work
        self._copying_into: Optional[str] = None  # the time point's folder a copy is being made into right now
        self._no_more_copies = False  # Squid closes and did not wait for the copies still to be made
        self._thread = threading.Thread(target=self._run, name="MosaicRecorder", daemon=True)
        self._export_thread = threading.Thread(target=self._run_exports, name="MosaicRecordExport", daemon=True)
        self._thread.start()
        self._export_thread.start()

    # --- Any thread ---

    def set_listener(self, listener: Optional[Callable[[str, dict], None]]) -> None:
        self._listener = listener

    def begin(self, info: RunInfo) -> None:
        wanted = (
            self.local_copy_pixel_size_um()
            if callable(self.local_copy_pixel_size_um)
            else self.local_copy_pixel_size_um
        )
        limit = self.local_copy_max_bytes() if callable(self.local_copy_max_bytes) else self.local_copy_max_bytes
        if wanted is None:
            wanted = LOCAL_COPY_PIXEL_SIZE_UM
        if wanted is None:
            # The mosaic's pixel size as the acquisition started with it, whatever the setting is by now.
            wanted = float(info.target_pixel_size_um or 0.0)
        plan = _Plan(
            info,
            wanted,
            LOCAL_COPY_MAX_BYTES_PER_TIME_POINT if limit is None else limit,
        )
        with self._lock:
            if self._stopped:
                return
            self._plan = plan
            self._queue.put(_Begin(info, plan))

    def set_meta(self, **values) -> None:
        """Facts about the acquisition that come after it started (its plate, say)."""
        self._put(_Meta(values))

    def add(self, tile: RecordTile) -> bool:
        """Hand in a tile. False if not even its place could be taken in. For the thread that makes the tiles
        (the mosaic's ingestion), not for an acquisition's: when the disk is behind, the tile is reduced to
        the local copy's pixel size here."""
        nbytes = tile.image.nbytes if tile.image is not None else 0
        with self._lock:
            if self._stopped:
                return False
            if self._queued_tiles >= QUEUE_ITEMS:
                self.tiles_lost += 1
                return False
            behind = bool(nbytes and self._queued_bytes and self._queued_bytes + nbytes > self.queue_bytes)
            far_behind = self._queued_bytes > 2 * self.queue_bytes
            if not behind:
                self._queued_bytes += nbytes
            self._queued_tiles += 1
            plan = self._plan
        if not behind:
            self._queue.put(tile)
            return True
        # The disk is not keeping up. The detail gets the tile's place without its pixels; the local copy still
        # gets them, reduced here: they are small, and the disk keeps up with those.
        bare = replace(tile, image=None)
        if far_behind:
            self._queue.put(bare)  # nor is the local copy keeping up: the tile's place only
            return True
        # As the local copy keeps it: reduced, or the tile itself when the local copy is no coarser.
        small = reduce_tile(tile, plan.decide(tile) if plan is not None else None)
        with self._lock:
            kept = self._queued_bytes + small.image.nbytes <= 2 * self.queue_bytes
            if kept:
                self._queued_bytes += small.image.nbytes
                if small is not tile:
                    self.tiles_reduced_by_sender += 1
        # Never more waiting than twice the room: past that the local copy gets the tile's place only too.
        self._queue.put(_Reduced(bare, small) if kept else bare)
        return True

    def end_time_point(
        self, time_point: int, complete: bool = True, export: bool = True, done: Optional[DoneFile] = None
    ) -> None:
        """A time point is over. ``done``: the ``.done`` marker of the time point's folder, when whoever
        writes it leaves that to the recorder. It is written when the time point's copy is in the folder or
        could not be made (or at once, with no copy to wait for), and from this call on nothing but that
        copy goes into the folder."""
        self.watch(done)
        if not self._put(_TimePointEnd(time_point, complete, export, done)) and done is not None:
            done.write()

    def watch(self, *markers: Optional[DoneFile]) -> None:
        """Markers that are on their way here with the end of a time point or of the acquisition, said as
        soon as they exist and from any thread (the mosaic's ingestion does, when it is handed them). From
        this call on every copy into a marker's folder asks it at each step, and stops when it falls due;
        and the marker, when it falls due, gives a copy that is being made the time to stop
        (:attr:`DoneFile.GRACE_S`) before it is written. Without this, a marker that fell due while its
        message was still waiting behind tiles would be written under a copy."""
        markers = [marker for marker in markers if marker is not None]
        if not markers:
            return
        for marker in markers:
            marker.claim()
        with self._lock:
            kept = [m for m in self._watched if not m.written and all(m is not marker for marker in markers)]
            self._watched = kept + markers

    def _handover_for(self, run: "_Run", time_point: int, done: Optional[DoneFile]) -> _Handover:
        """What a copy of a time point asks at each step: the markers of the folder it writes into and of the
        folders that one is in."""
        folder = os.path.dirname(os.path.dirname(export_path(run.info.folder, time_point, run.info.time_point_padding)))

        def markers() -> List[DoneFile]:
            with self._lock:
                watched = list(self._watched)
            files = [marker for marker in watched if marker.covers(folder)]
            for marker in ([done] if done is not None else []) + list(run.done_at_close):
                if all(marker is not file for file in files):
                    files.append(marker)
            return files

        return _Handover(markers)

    def end(self, outcome: str = "finished", done: Optional[DoneFile] = None, time_points=None) -> None:
        """The acquisition is over. ``done``: the ``.done`` marker of the acquisition's folder, written when
        the last of its copies is in or could not be made. ``time_points``: the markers (by time point) of
        time points' folders whose end was never told, the acquisition having broken off in them: each is
        written when that time point's copy is in."""
        item = _End(outcome, done, time_points)
        self.watch(*_done_files_of(item))
        if not self._put(item):
            for left in _done_files_of(item):
                left.write()

    def flush(self, timeout: Optional[float] = 30.0, copies: bool = True) -> bool:
        """Wait until everything handed in so far is written and (``copies``) the copies asked for so far are
        made, with the ``.done`` markers that waited for them."""
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            flush = _Flush()
            if not self._put(flush):
                return True
            if not flush.done.wait(None if deadline is None else max(0.0, deadline - time.monotonic())):
                return False
            if flush.idle or not copies:
                return True
            if deadline is not None and time.monotonic() >= deadline:
                return False
            time.sleep(0.01)

    def stop(self, timeout: Optional[float] = 30.0) -> bool:
        """Write what was handed in, end the record of an acquisition still running, and end the threads.
        Waits ``timeout`` seconds for all of it together. False when a thread was still at work then (a copy
        to a folder that does not answer, say): what was written is safe, and the thread ends with the
        program. No further copy is begun then; :meth:`copying_into` says which one is still being made."""
        with self._lock:
            if self._stopped:
                return True
            self._stopped = True
            self._queue.put(_STOP)  # inside: nothing that was taken in comes after it
        if timeout == 0:
            return False
        deadline = None if timeout is None else time.monotonic() + timeout
        threads = [self._thread, self._export_thread]
        for thread in threads:
            thread.join(None if deadline is None else max(0.0, deadline - time.monotonic()))
        stopped = not any(thread.is_alive() for thread in threads)
        if not stopped:
            with self._lock:
                self._no_more_copies = True
            self._log.warning("The mosaic recorder did not finish in time; what it had written is safe.")
        return stopped

    def entries_in_use(self) -> set:
        """The entry ids of the acquisitions whose record files are open here: the running one, and those whose
        copies into their folders are still being made."""
        with self._lock:
            return {run.info.entry_id for run in self._open_runs}

    def copying_into(self) -> Optional[str]:
        """The time point's folder that a copy is being made into right now; None when none is."""
        with self._lock:
            return self._copying_into

    def _put(self, item) -> bool:
        with self._lock:
            if self._stopped:
                return False
            self._queue.put(item)
        return True

    # --- The recorder's thread ---

    def _run(self) -> None:
        try:
            self._tidy()
        except Exception:
            self._log.exception(f"Could not look through {self._directory}")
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
                    self._end_reopened()
                    self._commit_all()
                    last_commit = time.monotonic()
            except Exception as error:
                self._fail(error)
                for done in _done_files_of(item):
                    # Its record failed under it. The folder is let go all the same, and before the
                    # acquisition's own, which may follow at once.
                    self._publish(done)
            if isinstance(item, _Flush):
                # Said by this thread, which is the one that takes the copies' results in: when it says
                # nothing is owed, what followed from the last copy (closing the record) is done too.
                item.idle = not any(run.pending_exports for run in self._open_runs) and not self._markers_queued
                item.done.set()
        try:
            self._end_reopened()
            run = self._run_now
            if run is not None and not run.ended:
                self._end_run(run, "interrupted")
            self._commit_all()
        except Exception as error:
            self._fail(error)
        # Copies still to be made are made before the files are closed.
        self._exports_open = False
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
            else:
                for done in _done_files_of(item):
                    done.write()
        for run in list(self._open_runs):
            self._close_run(run)

    def _tidy(self) -> None:
        """At the start: remove the working files an earlier Squid was done with and could not remove
        (somebody was reading them), and say what the records here take. A working file of an acquisition
        that did not end, or that still owes a copy, is the only full detail there is of it and stays."""
        total = owed = 0
        try:
            entries = list(os.scandir(self._directory))
        except OSError:
            return
        for entry in entries:
            if not entry.is_file() or not entry.name.endswith((WORK_SUFFIX, LOCAL_SUFFIX)):
                continue
            if entry.name.endswith(WORK_SUFFIX):
                if _work_file_is_settled(entry.path) and _remove_record_file(entry.path):
                    continue
                owed += 1
            if os.path.exists(entry.path + "-wal"):
                # Somebody was reading it when it was closed (a Restore, the Gallery), and SQLite left its
                # log beside it.
                _make_one_file(entry.path)
            total += entry.stat().st_size
        if total:
            detail = f", {owed} of them full detail that is not in its acquisition's folder" if owed else ""
            self._log.info(f"The mosaic records in {self._directory} take {total / 1024**3:.2f} GB{detail}.")

    def _handle(self, item) -> None:
        run = self._run_now
        if isinstance(item, (RecordTile, _Reduced)):
            tile = item if isinstance(item, RecordTile) else item.tile
            small = None if isinstance(item, RecordTile) else item.small
            with self._lock:
                self._queued_tiles -= 1
                if tile.image is not None:
                    self._queued_bytes -= tile.image.nbytes
                if small is not None:
                    self._queued_bytes -= small.image.nbytes
            if run is None or run.failed or run.ended:
                return
            self._take_tile(run, tile, small)
        elif isinstance(item, _Begin):
            if run is not None and not run.ended:
                self._end_run(run, "interrupted")
            run = _Run(self._directory, item.info, item.plan)
            self._run_now = run
            with self._lock:
                self._open_runs.append(run)
            # Its folder is made now, so that one that cannot be written is found at the start; the files
            # themselves when the first tile says how large the tiles are.
            run.path.parent.mkdir(parents=True, exist_ok=True)
        elif isinstance(item, _Meta):
            if run is not None and not run.failed and not run.ended:
                run.tell_both(**item.values)
        elif isinstance(item, _TimePointEnd):
            if run is not None and not run.failed and not run.ended:
                run.open_files()
                self._end_time_point(run, item.time_point, item.complete, item.export, item.done)
            elif item.done is not None:
                self._publish(item.done)  # no record to wait for
        elif isinstance(item, _End):
            if run is not None and not run.ended:
                if not run.failed:
                    run.open_files()
                    self._end_reopened()
                self._end_run(run, item.outcome, item.done, item.time_points)
            else:
                for done in _done_files_of(item):
                    self._publish(done)
        elif isinstance(item, _Exported):
            try:
                self._exported(item)
            except Exception as error:  # of the record the copy was of, which may not be the one being written
                self._fail(error, item.run)

    def _take_tile(self, run: _Run, tile: RecordTile, small: Optional[RecordTile]) -> None:
        """Write a tile into both files. ``small``: the tile as the local copy keeps it, when the thread that
        handed it in reduced it already (``tile`` then has no pixels)."""
        plan = run.plan
        if small is None:
            # The local copy's pixel size is fixed before its first tile is written.
            small = reduce_tile(tile, plan.decide(tile))
        if not run.local_copy_size_told and plan.pixel_um is not None:
            run.local_copy_size_told = True
            run.local_copy.tell(local_copy_pixel_size_um=plan.pixel_um)
            if tile.image is not None and plan.pixel_um > max(plan.wanted_um, tile.pixel_size_um) + 1e-9:
                self._log.info(
                    f"The mosaic local copy of this acquisition is kept at {plan.pixel_um:g} um per pixel, not "
                    f"{plan.wanted_um:g}: as planned, a time point would otherwise take more than "
                    f"{plan.max_bytes / 1024**3:.2f} GB on this computer."
                )
        run.open_files(tile, small)
        low = self._disk_is_low()
        # The local copy first: it is the one that has to be there.
        local_copy_pixels = small.image is not None and not self._local_copy_low_disk
        run.local_copy.add(small, local_copy_pixels)
        if not local_copy_pixels:
            self.local_copy_tiles_without_pixels += 1
        with_pixels = tile.image is not None and not low
        in_detail = tile.time_point not in run.sealed and run.add(tile, with_pixels)
        if not in_detail:
            # Of a time point that is over, whose folder was handed over or whose detail has left this
            # computer for it: the frame was late. The local copy has it.
            self.tiles_after_copy += 1
            if tile.time_point in run.ended_points:
                run.local_copy_reopened.add(tile.time_point)
            return
        if with_pixels:
            self.tiles_written += 1
        else:
            self.tiles_without_pixels += 1
        if tile.time_point in run.ended_points:
            self._reopen_time_point(run, tile.time_point)

    def _end_time_point(
        self, run: _Run, time_point: int, complete: bool, export: bool, done: Optional[DoneFile] = None
    ) -> None:
        if time_point in run.sealed:
            # Said to be over once more, after its folder was handed over (or is, when the copy being made is
            # in): nothing more goes there. A marker that comes with it is written behind that copy.
            run.local_copy.finish_time_point(time_point, complete)
            run.local_copy_reopened.discard(time_point)
            run.commit()
            if done is not None:
                self._publish(done)
            return
        status = run.finish_time_point(time_point, complete)
        local_copy_status = run.local_copy.finish_time_point(time_point, complete)
        run.ended_points[time_point] = (bool(complete), bool(export))
        export = export and bool(run.info.folder)
        run.reopened.discard(time_point)
        run.local_copy_reopened.discard(time_point)
        if done is not None:
            run.sealed.add(time_point)
        run.both("UPDATE timepoint SET export=? WHERE time_point=?", ("pending" if export else None, time_point))
        run.commit()
        self._tell("time_point", run, time_point=time_point, status=status, local_copy_status=local_copy_status)
        if export:
            self._queue_export(run, time_point, final=False, done=done)
        else:
            run.retain()
            if done is not None:
                self._publish(done)

    def _publish(self, done: DoneFile) -> None:
        """Have a folder's ``.done`` written, by the thread that writes into acquisitions' folders and behind
        the copies it was given before: a folder that does not answer holds up that thread, not this one."""
        if self._exports_open:
            with self._lock:
                self._markers_queued += 1
            self._exports.put(done)
        else:
            done.write()

    def _reopen_time_point(self, run: _Run, time_point: int) -> None:
        """A tile came for a time point that was ended already (its frame was late). The copy made of the time
        point, or being made, is not of all of it: until it is ended again and copied again, the time point is
        owed a copy, and so is kept here."""
        run.versions[time_point] = run.versions.get(time_point, 0) + 1
        run.reopened.add(time_point)
        if run.info.folder:
            run.both("UPDATE timepoint SET export='pending' WHERE time_point=? AND export IS NOT NULL", (time_point,))

    def _end_reopened(self) -> None:
        """End again the time points that got late tiles: counted, judged and copied as they now are."""
        for run in list(self._open_runs):
            if run.failed or run.connection is None:
                continue
            for time_point in sorted(run.reopened):
                complete, export = run.ended_points.get(time_point, (False, True))
                self._end_time_point(run, time_point, complete, export)
            for time_point in sorted(run.local_copy_reopened):
                run.local_copy.finish_time_point(time_point, run.ended_points.get(time_point, (False, True))[0])
            run.local_copy_reopened.clear()

    def _queue_export(self, run: _Run, time_point: int, final: bool, done: Optional[DoneFile] = None) -> None:
        with self._lock:
            # A copy whose folder waits for it (its .done rides along) is always queued: should the copies
            # before it not get through, it is given up by itself when the marker falls due.
            room = self._exports_open and (done is not None or self._exports_queued < MAX_QUEUED_EXPORTS)
            if room:
                self._exports_queued += 1
                run.pending_exports += 1
        if room:
            if done is not None:
                done.claim()
            self._exports.put((run, time_point, final, run.versions.get(time_point, 0), done))
            return
        # The copies before this one are not getting through, or Squid is closing. This one is not queued.
        detail = (
            f"{MAX_QUEUED_EXPORTS} copies were already waiting for a folder that does not answer"
            if self._exports_open
            else "Squid was closed before the copy could be made"
        )
        run.both("UPDATE timepoint SET export='failed', export_detail=? WHERE time_point=?", (detail, time_point))
        run.commit()
        self._count_failed_export(time_point, detail)
        if done is not None:
            self._publish(done)

    def _end_run(self, run: _Run, outcome: str, done: Optional[DoneFile] = None, time_points=None) -> None:
        run.ended = True
        left: Dict[int, DoneFile] = dict(time_points or {})  # of time points whose end was never told
        if done is not None:
            # Written when the last copy is in (_close_run). Until then every copy asks it too: once it is
            # due, nothing more is started in the acquisition's folder.
            done.claim()
            run.done_at_close.append(done)
        if run.failed or run.connection is None:
            for waiting in left.values():  # no copy to wait for; and ahead of the acquisition's own
                self._publish(waiting)
        if run.failed:
            for waiting in run.take_done_files():
                self._publish(waiting)
            return
        if run.connection is None:
            self._close_run(run)  # nothing was ever written for it
            return
        if run.info.folder:
            # A time point that was never said to be over (the acquisition broke off in it) is over now, and
            # its copy is made like any other's: what this computer has of it is the only detail there is.
            for time_point in sorted(set(run.counts) - set(run.ended_points) - run.pruned):
                self._end_time_point(run, time_point, complete=False, export=True, done=left.pop(time_point, None))
        for waiting in left.values():  # nothing was recorded of them, or there is no folder to copy into
            self._publish(waiting)
        run.finish(outcome)
        run.local_copy.finish(outcome)
        run.retain()
        run.commit()
        self._retry_failed(run)
        self._tell("ended", run, outcome=outcome)
        self._maybe_close(run)

    def _retry_failed(self, run: _Run) -> None:
        """Once the acquisition has ended, a copy that could not be made is tried once more: the folder may
        have been away for a moment. Also one that fails only after the end, when its failure comes in; and
        as many at a time as there is room for behind the copies already waiting."""
        if not run.ended or run.failed or run.connection is None:
            return
        if not self._exports_open or any(done.due for done in run.done_at_close):
            return  # Squid is closing, or the acquisition's folder is being handed over
        failed = run.connection.execute(
            "SELECT time_point FROM timepoint WHERE export='failed' AND kept ORDER BY time_point"
        ).fetchall()
        for (time_point,) in failed:
            if time_point in run.retried or time_point in run.sealed:
                continue  # tried again already, or its folder was handed over: nothing more goes there
            with self._lock:
                room = self._exports_queued < MAX_QUEUED_EXPORTS
            if not room:
                break
            run.retried.add(time_point)
            self._queue_export(run, int(time_point), final=True)

    def _exported(self, item: _Exported) -> None:
        run = item.run
        with self._lock:
            run.pending_exports -= 1
        usable = run.connection is not None and not run.failed
        if usable and item.version != run.versions.get(item.time_point, 0):
            # A copy of the time point as it was before a late tile came: the copy of what it is now is
            # queued, or will be when the time point is ended again. This one settles nothing.
            self._maybe_close(run)
            return
        if usable:
            state = "gone" if item.gone else ("failed" if item.error else "done")
            run.both(
                "UPDATE timepoint SET export=?, export_detail=? WHERE time_point=?",
                (state, item.error, item.time_point),
            )
            run.retain()
            run.commit()
        if item.error:
            self._count_failed_export(item.time_point, item.error, item.gone)
        self._tell("exported", run, time_point=item.time_point, error=item.error)
        self._retry_failed(run)
        self._maybe_close(run)

    def _count_failed_export(self, time_point: int, error: str, gone: bool = False) -> None:
        self.exports_failed += 1
        if self.exports_failed == 1 or self.exports_failed % 20 == 0:
            kept = "Its local copy is on this computer." if gone else "Its full detail stays on this computer."
            self._log.warning(
                f"The mosaic of time point {time_point} could not be copied to the acquisition's folder "
                f"({error}). {kept} ({self.exports_failed} such so far.)"
            )

    def _maybe_close(self, run: _Run) -> None:
        if run.ended and run.pending_exports == 0:
            self._close_run(run)

    def _close_run(self, run: _Run) -> None:
        settled = False
        try:
            settled = run.connection is not None and not run.failed and run.ended and not run.owes_copies()
            run.close()
        except Exception:
            self._log.exception(f"Could not close the mosaic record {run.path}")
        if settled:
            # Every time point's detail is where it belongs: the working file has done its work.
            _remove_record_file(str(run.path))
        for done in run.take_done_files():
            self._publish(done)
        with self._lock:
            if run in self._open_runs:
                self._open_runs.remove(run)
        if run is self._run_now and run.ended:
            self._run_now = None
        self._tell("closed", run)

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
                free = shutil.disk_usage(str(self._directory)).free
            except OSError:
                free = None
            low = free is not None and free < self.free_space_reserve_bytes
            # The local copy is small and is what has to be there: it goes on into a quarter of the reserve.
            self._local_copy_low_disk = free is not None and free < self.free_space_reserve_bytes // 4
            if low and not self._low_disk:
                self._log.warning(
                    f"Less than {self.free_space_reserve_bytes / 1024**3:.1f} GB is free in {self._directory}: "
                    "the mosaic's full detail is no longer recorded there, and below a quarter of that its "
                    "local copy is not either. The acquisition is not affected."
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
            for done in run.take_done_files():
                self._publish(done)
            with self._lock:
                if run in self._open_runs:
                    self._open_runs.remove(run)
            self._tell("error", run, error=str(error))

    def _tell(self, event: str, run: Optional[_Run], **details) -> None:
        listener = self._listener
        if listener is None:
            return
        if run is not None:
            details.update(path=str(run.local_copy.path), entry_id=run.info.entry_id, folder=run.info.folder)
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
            if isinstance(job, DoneFile):
                try:
                    job.write()
                finally:
                    with self._lock:
                        self._markers_queued -= 1
                continue
            run, time_point, final, version, done = job
            # Asked at every step of the copy: the folder's own marker and the acquisition's, from the moment
            # they exist. A folder that is being handed over is not written into any more.
            handover = self._handover_for(run, time_point, done)
            error, gone = None, False
            for attempt in range(2):
                error, gone = None, False
                target = export_path(run.info.folder, time_point, run.info.time_point_padding)
                with self._lock:
                    if self._no_more_copies:
                        error = "Squid was closed before the copy could be made"
                        break
                    self._copying_into = os.path.dirname(os.path.dirname(target))
                try:
                    export_time_point(run.path, time_point, target, run.page_size, handover=handover)
                    break
                except Exception as failure:  # a slow or missing destination is the destination's problem
                    error = f"{type(failure).__name__}: {failure}"
                    gone = isinstance(failure, FolderGone)
                    # With a .done to follow there is no later: the copy is tried once more now, in case the
                    # folder was away for a moment. Without, it is tried again when the acquisition ends.
                    if done is None or attempt or gone or isinstance(failure, CopyAbandoned) or self._stopped:
                        break
                    if handover.due():
                        break
                    time.sleep(EXPORT_RETRY_WAIT_S)
                finally:
                    with self._lock:
                        self._copying_into = None
            if done is not None:
                done.write()
            with self._lock:
                self._exports_queued -= 1
            self._queue.put(_Exported(run, time_point, error, final, version, gone))


def _work_file_is_settled(path: str) -> bool:
    """Whether a working file nobody is writing has done its work: its acquisition ended and no time point
    in it still waits for its copy."""
    try:
        connection = sqlite3.connect(_read_only_uri(path), uri=True, timeout=1.0)
    except sqlite3.Error:
        return False
    try:
        finished = connection.execute("SELECT value FROM meta WHERE key='finished'").fetchone()
        if finished is None or json.loads(finished[0]) is not True:
            return False
        owed = connection.execute(
            "SELECT COUNT(*) FROM timepoint WHERE export IN ('pending', 'failed') AND kept"
        ).fetchone()[0]
        return not owed
    except (sqlite3.Error, ValueError):
        return False
    finally:
        connection.close()


def _make_one_file(path: str) -> None:
    """A record that was being read when it was closed keeps SQLite's write-ahead log beside it. Everything
    is in the two files together; this folds the log into the record, whose content does not change."""
    try:
        connection = sqlite3.connect(path, timeout=1.0)
    except sqlite3.Error:
        return
    try:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        connection.execute("PRAGMA journal_mode=DELETE")
    except sqlite3.Error:
        pass  # somebody is reading it again: the next start
    finally:
        connection.close()


def _remove_record_file(path: str) -> bool:
    """Remove a record file nobody needs any more. False when it could not be (somebody is reading it): it is
    removed the next time Squid starts."""
    for suffix in ("", "-wal", "-shm"):
        try:
            _retry(lambda: os.remove(path + suffix), attempts=3, wait_s=0.1)
        except FileNotFoundError:
            pass
        except OSError:
            return False
    return True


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
            columns = {row[1] for row in self._connection.execute("PRAGMA table_info(tile)")}
            # A record written before reduced tiles said what they covered.
            self._tile_columns = (
                _TILE_COLUMNS
                if "footprint_h_um" in columns
                else _TILE_COLUMNS.replace("footprint_h_um, footprint_w_um", "NULL, NULL")
            )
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

    @property
    def kind(self) -> str:
        """``local_copy`` (reduced, every time point) or ``detail`` (at the mosaic's pixel size)."""
        return str(self.meta.get("kind") or "detail")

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

    def tiles(
        self, time_point: int, pixels: bool = True, after_seq: int = 0, seqs: Optional[List[int]] = None
    ) -> Iterator[RecordTile]:
        """The tiles of a time point in the order they were written (``after_seq``: those written after the
        tile with that ``seq``; ``seqs``: only those with these). With ``pixels=False`` only where and what
        they are."""
        columns = self._tile_columns
        if not pixels:
            columns = columns.replace("codec, pixels", "codec, pixels IS NOT NULL")
        which, parameters = "", [int(time_point), int(after_seq)]
        if seqs is not None:
            which = f" AND seq IN ({', '.join('?' * len(seqs))})"
            parameters += [int(seq) for seq in seqs]
        cursor = self._connection.execute(
            f"SELECT seq, {columns} FROM tile WHERE time_point=? AND seq>?{which} ORDER BY seq", parameters
        )
        for row in cursor:
            (seq, t, region, fov, channel, x_mm, y_mm, pixel_um, height, width, dtype, trailing) = row[:12]
            (well_row, well_col, origin_x, origin_y, z_planes, planes_missing, captured, raw_dir, raw_file_id) = row[
                12:21
            ]
            footprint_h, footprint_w, codec, data = row[21], row[22], row[23], row[24]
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
                footprint_um=(float(footprint_h), float(footprint_w)) if footprint_h and footprint_w else None,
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


def read_tiles(
    path, time_point: int, after_seq: int = 0, max_bytes: int = READ_BATCH_BYTES
) -> Tuple[List[RecordTile], dict, bool]:
    """Some tiles of a time point of the record at ``path``, with their pixels: those after ``after_seq``, up
    to about ``max_bytes`` of images. Returns them, the record's meta, and whether there are more. The file
    is open only for this call: a record in an acquisition's folder is never held while its tiles are shown,
    so whatever takes that folder away is not kept waiting."""
    tiles: List[RecordTile] = []
    taken = 0
    with MosaicRecord(path) as record:
        for tile in record.tiles(time_point, after_seq=after_seq):
            if taken >= max_bytes and tiles:
                return tiles, record.meta, True
            tiles.append(tile)
            taken += tile.image.nbytes if tile.image is not None else 0
        return tiles, record.meta, False


def work_record_path(history_directory, entry_id: str) -> Path:
    """The working file of an acquisition: its detail, as far as it is not in the acquisition's folder."""
    return local_record_dir(history_directory) / f"{entry_id}{WORK_SUFFIX}"


def _time_points_of(path) -> Dict[int, TimePointInfo]:
    """The time points a record file has tiles of; none when it cannot be read."""
    try:
        with MosaicRecord(path) as record:
            return {info.time_point: info for info in record.time_points() if info.kept}
    except (sqlite3.Error, OSError, ValueError):
        return {}


def replay_plan(
    history_directory, entry_id: Optional[str], folder: Optional[str], detail: bool = True
) -> List[Tuple[int, str]]:
    """The record files to read back, in order, to show an acquisition as its mosaic last showed it:
    ``(time point, file)`` pairs, from the latest complete time point on (all of them when none is complete).

    Each time point is read from the local copy on this computer first, and then (``detail``) from the file that
    has its full detail, which goes on top: its copy in the acquisition's folder, or the working file on this
    computer for a time point whose copy is not there. A tile the detail has no pixels of, or does not have,
    then still shows as the local copy has it. With ``detail=False`` only the local copy is used, and the
    acquisition's folder, which may be on a drive that is slow to answer, is not looked at; unless this
    computer has no local copy of the acquisition (it was made on another one), when the folder is all there is.

    Not for the GUI thread."""
    local_copy = work = None
    if entry_id and history_directory is not None:
        local_copy = local_record_path(history_directory, entry_id)
        work = work_record_path(history_directory, entry_id)
    in_local_copy = _time_points_of(local_copy) if local_copy is not None and local_copy.is_file() else {}
    in_work: Dict[int, TimePointInfo] = {}
    copies: Dict[int, str] = {}
    if detail or not in_local_copy:
        if work is not None and work.is_file():
            in_work = _time_points_of(work)
        if folder:
            copies = _exported_copies(folder)
    known = sorted(set(in_local_copy) | set(in_work) | set(copies))
    if not known:
        return []
    # What each time point came to, from the file that says most about it.
    status = {t: info.status for t, info in in_work.items()}
    status.update({t: info.status for t, info in in_local_copy.items()})
    for time_point in copies:
        if time_point not in status:
            info = _time_points_of(copies[time_point]).get(time_point)
            status[time_point] = info.status if info is not None else PARTIAL
    complete = [t for t in known if status.get(t) == COMPLETE]
    first = max(complete) if complete else known[0]
    plan: List[Tuple[int, str]] = []
    for time_point in known:
        if time_point < first:
            continue
        if time_point in in_local_copy:
            plan.append((time_point, str(local_copy)))
        if time_point in copies:
            plan.append((time_point, copies[time_point]))
        elif time_point in in_work:
            plan.append((time_point, str(work)))
    return plan


def plan_for_folder(
    folder: Optional[str], entry_id: Optional[str] = None, detail: bool = True
) -> List[Tuple[int, str]]:
    """:func:`replay_plan` for an acquisition's folder, with Squid's own history folder. ``entry_id`` when the
    history knows the acquisition under another id than its folder gives (a folder that was moved)."""
    from squid.acquisition_history import entry_id_for, history_dir

    try:
        entry_id = entry_id or (entry_id_for(folder) if folder else None)
        return replay_plan(history_dir(), entry_id, folder, detail)
    except Exception:
        squid.logging.get_logger(__name__).exception(f"Could not look for the mosaic records of {folder}")
        return []


def view_file_path(history_directory) -> Path:
    return local_record_dir(history_directory) / VIEW_FILE_NAME


def _sources(values) -> List[Tuple[str, str]]:
    sources: List[Tuple[str, str]] = []
    for value in values if isinstance(values, list) else []:
        if isinstance(value, (list, tuple)) and len(value) == 2 and isinstance(value[0], str):
            source = (value[0], value[1] if isinstance(value[1], str) else "")
            if source not in sources:
                sources.append(source)
    return sources[-MAX_VIEW_SOURCES:]


def read_view_file(history_directory) -> Tuple[List[Tuple[str, str]], List[Tuple[str, str]]]:
    """Which acquisitions the Mosaic View showed, as :func:`write_view_file` left it: ``(shown, restorable)``,
    each a list of ``(entry id, folder)`` in the order they were drawn. Empty lists when nothing was kept."""
    try:
        with open(view_file_path(history_directory), encoding="utf-8") as file:
            values = json.load(file)
        return _sources(values.get("shown")), _sources(values.get("restorable"))
    except (OSError, ValueError, AttributeError):
        return [], []


def write_view_file(history_directory, shown, restorable) -> None:
    """Keep which acquisitions the Mosaic View shows (``shown``) and which a Restore would bring back
    (``restorable``). A small file, replaced whole."""
    path = view_file_path(history_directory)
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = str(path) + ".partial"
    with open(partial, "w", encoding="utf-8") as file:
        json.dump({"version": 1, "shown": _sources(list(shown)), "restorable": _sources(list(restorable))}, file)
    _retry(lambda: os.replace(partial, path))


class ViewFileWriter:
    """Writes the view file (:func:`write_view_file`) on a thread of its own, the latest of what it was given
    and nothing older after it: whoever says what the Mosaic View shows (the window) does not wait for a
    disk."""

    def __init__(self):
        self._condition = threading.Condition()
        self._latest: Optional[tuple] = None
        self._asked = self._written = 0
        self._closed = False
        self._thread: Optional[threading.Thread] = None
        self._log = squid.logging.get_logger(__name__)

    def save(self, history_directory, shown, restorable) -> None:
        with self._condition:
            if self._closed:
                return
            self._latest = (history_directory, list(shown), list(restorable))
            self._asked += 1
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="MosaicViewFile", daemon=True)
                self._thread.start()
            self._condition.notify_all()

    def flush(self, timeout: Optional[float] = 5.0) -> bool:
        """Wait until what was given so far is written (or could not be). False when it was not in time."""
        with self._condition:
            asked = self._asked
            return self._condition.wait_for(lambda: self._written >= asked, timeout)

    def close(self, timeout: Optional[float] = 5.0) -> bool:
        """Write what is still to be written and end the thread."""
        written = self.flush(timeout)
        with self._condition:
            self._closed = True
            self._condition.notify_all()
        return written

    def _run(self) -> None:
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._closed or self._written < self._asked)
                if self._written >= self._asked:
                    return  # closed, with nothing left to write
                number, (directory, shown, restorable) = self._asked, self._latest
            try:
                write_view_file(directory, shown, restorable)
            except Exception:
                self._log.exception("Could not keep what the Mosaic View shows")
            with self._condition:
                self._written = number
                self._condition.notify_all()


def find_record(
    history_directory, entry_id: Optional[str], folder: Optional[str], time_point: Optional[int] = None
) -> Optional[str]:
    """One record to read for an acquisition (for a preview, or what it is of): the local copy on this computer,
    which has every time point, or else the copy of a time point in the acquisition's folder (the latest
    that has one, unless a time point is asked for). To show the acquisition in full detail see
    :func:`replay_plan`."""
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
