"""The local copies of past acquisitions' mosaics (:mod:`control.core.mosaic_record`), taken together: what they
take on this computer, which of them are the last mosaic there is of an acquisition, and removing the ones the
user chose. Nothing here decides to remove anything.

All of it reads the disk, and :func:`copy_elsewhere` the acquisitions' own folders, which may be on a drive that
is slow to answer: not for the GUI thread."""

import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Container, Dict, List, Optional, Set, Tuple

import squid.logging
from control.core.mosaic_record import (
    LOCAL_SUFFIX,
    WORK_SUFFIX,
    MosaicRecord,
    _exported_copies,
    _remove_record_file,
    _sqlite_uri,
    _work_file_is_settled,
    local_record_dir,
    local_record_path,
    work_record_path,
)
from squid.acquisition_history import HistoryEntry, HistoryStore, folder_availability

_log = squid.logging.get_logger(__name__)

_SUFFIXES = (LOCAL_SUFFIX, WORK_SUFFIX)
_LOG_SUFFIXES = ("-wal", "-shm")  # what SQLite keeps beside a file that is, or was, open

# Whether an acquisition's folder has its mosaic record too.
IN_FOLDER = "in_folder"  # every time point the local copy has
PARTLY_IN_FOLDER = "partly_in_folder"
NOT_IN_FOLDER = "not_in_folder"  # the folder is there, without one
FOLDER_MISSING = "folder_missing"
DRIVE_OFFLINE = "drive_offline"
NOT_CHECKED = "not_checked"


class CopyInUse(OSError):
    """A local copy is being written or read, by this Squid or another program."""


@dataclass(frozen=True)
class MosaicCopy:
    """What this computer keeps of one acquisition's mosaic."""

    entry_id: str
    name: str
    bytes: int
    folder: Optional[str] = None
    started_at: Optional[float] = None
    time_points: Tuple[int, ...] = ()
    in_use: bool = False  # its acquisition is running, or its copies into the folder are still being made
    holds_detail: bool = False  # full detail that never got into the acquisition's folder
    elsewhere: str = NOT_CHECKED

    @property
    def is_last(self) -> bool:
        """Whether removing it may lose something of the mosaic: only a complete record found in the
        acquisition's folder says that it does not."""
        return self.elsewhere != IN_FOLDER or self.holds_detail


def _split_name(name: str) -> Optional[str]:
    """The entry id a file in the folder of local copies belongs to; None for any other file."""
    for log_suffix in _LOG_SUFFIXES:
        if name.endswith(log_suffix):
            name = name[: -len(log_suffix)]
            break
    for suffix in _SUFFIXES:
        if name.endswith(suffix) and len(name) > len(suffix):
            return name[: -len(suffix)]
    return None


def _sizes(history_directory) -> Dict[str, int]:
    """Bytes on disk by entry id."""
    sizes: Dict[str, int] = {}
    try:
        with os.scandir(local_record_dir(history_directory)) as entries:
            for entry in entries:
                entry_id = _split_name(entry.name)
                if entry_id is None:
                    continue
                try:
                    if entry.is_file():
                        sizes[entry_id] = sizes.get(entry_id, 0) + entry.stat().st_size
                except OSError:
                    pass  # it went meanwhile: a working file does when its acquisition is over
    except OSError:
        pass  # no acquisition has left one yet
    return sizes


def total_size(history_directory) -> int:
    """What the local copies take together, in bytes. Opens none of them."""
    return sum(_sizes(history_directory).values())


def _facts(path: Path) -> Tuple[dict, Tuple[int, ...]]:
    """A record's meta and the time points it has tiles of; nothing when it cannot be read."""
    try:
        with MosaicRecord(path) as record:
            return record.meta, tuple(info.time_point for info in record.time_points() if info.kept)
    except (sqlite3.Error, OSError, ValueError):
        return {}, ()


def _history_entries(history_directory) -> Dict[str, HistoryEntry]:
    try:
        entries = HistoryStore(Path(history_directory)).load()
    except Exception:
        _log.exception("Could not read the acquisition history: mosaic copies are listed by what they say themselves")
        return {}
    return {entry.id: entry for top in entries for entry in [top, *top.rounds]}


def list_copies(history_directory, in_use: Container[str] = ()) -> List[MosaicCopy]:
    """The local copies, the oldest acquisition first. ``in_use``: entry ids this Squid is still writing. The
    acquisitions' own folders are not looked at (:func:`copy_elsewhere`)."""
    history = _history_entries(history_directory)
    copies = []
    for entry_id, size in _sizes(history_directory).items():
        local, work = local_record_path(history_directory, entry_id), work_record_path(history_directory, entry_id)
        meta, time_points = _facts(local if local.is_file() else work)
        entry = history.get(entry_id)
        # The history knows where a folder was moved to; the record only where it was.
        folder = (entry.folder if entry is not None else None) or meta.get("folder") or None
        name = (entry.name if entry is not None else None) or (
            os.path.basename(os.path.normpath(folder)) if folder else ""
        )
        started_at = (entry.started_at if entry is not None else None) or meta.get("started_at") or None
        copies.append(
            MosaicCopy(
                entry_id=entry_id,
                name=name or entry_id,
                bytes=size,
                folder=folder,
                started_at=started_at,
                time_points=time_points,
                in_use=entry_id in in_use or (entry is not None and entry.is_running),
                holds_detail=work.is_file() and not _work_file_is_settled(str(work)),
            )
        )
    copies.sort(key=lambda copy: (copy.started_at or 0.0, copy.entry_id))
    return copies


def copy_elsewhere(copy: MosaicCopy, drives_offline: Optional[Set[str]] = None) -> str:
    """Whether the acquisition's folder has its mosaic record too. ``drives_offline``: shared by the calls for
    several copies, so that a drive that does not answer is waited for once."""
    if not copy.folder:
        return NOT_IN_FOLDER
    drive = Path(copy.folder).anchor if os.name == "nt" else ""  # elsewhere one root holds every drive
    if drive and drives_offline is not None and drive in drives_offline:
        return DRIVE_OFFLINE
    availability = folder_availability(copy.folder)
    if availability == "drive_offline":
        if drive and drives_offline is not None:
            drives_offline.add(drive)
        return DRIVE_OFFLINE
    if availability != "online":
        return FOLDER_MISSING
    there = _exported_copies(copy.folder)
    if not there:
        return NOT_IN_FOLDER
    return IN_FOLDER if copy.time_points and set(copy.time_points) <= set(there) else PARTLY_IN_FOLDER


def _check_not_in_use(path: Path) -> None:
    """Raise :class:`CopyInUse` when another connection has the record open for writing. Windows refuses to remove
    an open file; elsewhere it would go from under whoever writes it."""
    try:
        connection = sqlite3.connect(_sqlite_uri(path, "rw"), uri=True, timeout=0.5)
    except sqlite3.Error:
        return  # not something SQLite can open: nobody is writing a record in it
    try:
        # A record being written keeps a write-ahead log, and leaving that takes the file for oneself.
        connection.execute("PRAGMA journal_mode=DELETE").fetchone()
    except sqlite3.OperationalError as error:
        if "locked" in str(error) or "busy" in str(error):
            raise CopyInUse(f"{path.name} is in use") from error
    except sqlite3.Error:
        pass  # a damaged file can be removed like any other
    finally:
        connection.close()


def remove_copy(history_directory, entry_id: str) -> None:
    """Remove what this computer keeps of an acquisition's mosaic: its local copy, and its working file when there
    is one. The acquisition's folder is not touched. Raises :class:`CopyInUse` when that is being used."""
    paths = [
        path
        for path in (local_record_path(history_directory, entry_id), work_record_path(history_directory, entry_id))
        if path.exists()
    ]
    for path in paths:
        _check_not_in_use(path)
    for path in paths:
        if not _remove_record_file(str(path)):
            raise CopyInUse(f"{path.name} is in use")
    _log.info(f"Removed the local copy of the mosaic of {entry_id}, as the user asked")
