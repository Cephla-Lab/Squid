import abc
import errno
import struct
import logging
import multiprocessing
import queue
import os
import threading
import time
import traceback
import json
from datetime import datetime
from contextlib import contextmanager
from typing import ClassVar, Dict, Generic, List, Optional, Set, Tuple, TypeVar, Union
from uuid import uuid4

from dataclasses import dataclass, field
from filelock import FileLock, Timeout as FileLockTimeout

import imageio as iio
import numpy as np
import tifffile

from control import _def, utils, utils_acquisition
from control._def import ZProjectionMode, DownsamplingMethod
import squid.abc
import squid.logging
from control.models import AcquisitionChannel
from control.core import utils_ome_tiff_writer as ome_tiff_writer
from control.core.memory_profiler import (
    start_worker_monitoring,
    stop_worker_monitoring,
    set_worker_operation,
    log_memory,
)


@dataclass
class AcquisitionInfo:
    """Acquisition-wide metadata for OME-TIFF file generation.

    This class holds metadata that remains constant across all images in a
    multi-dimensional acquisition (time, z, channel). It is separate from
    CaptureInfo, which holds per-image metadata (position, timestamp, etc.).

    AcquisitionInfo is created once at acquisition start and injected into
    SaveOMETiffJob instances by JobRunner.dispatch() before job execution.

    Attributes:
        total_time_points: Number of time points in the acquisition.
        total_z_levels: Number of z-slices per stack.
        total_channels: Number of imaging channels.
        channel_names: List of channel names for OME-XML metadata.
        experiment_path: Base directory for the experiment output.
        time_increment_s: Time between timepoints in seconds (for OME-XML).
        physical_size_z_um: Z step size in micrometers (for OME-XML).
        physical_size_x_um: Pixel size in X in micrometers (for OME-XML).
        physical_size_y_um: Pixel size in Y in micrometers (for OME-XML).
    """

    total_time_points: int
    total_z_levels: int
    total_channels: int
    channel_names: List[str]
    experiment_path: Optional[str] = None
    time_increment_s: Optional[float] = None
    physical_size_z_um: Optional[float] = None
    physical_size_x_um: Optional[float] = None
    physical_size_y_um: Optional[float] = None


# NOTE(imo): We want this to be fast.  But pydantic does not support numpy serialization natively, which means
# that we need a custom serializer (which will be slow!).  So, use dataclass here instead.
@dataclass
class CaptureInfo:
    position: squid.abc.Pos
    z_index: int
    capture_time: float
    configuration: AcquisitionChannel
    save_directory: str
    file_id: str
    region_id: int
    fov: int
    configuration_idx: int
    z_piezo_um: Optional[float] = None
    time_point: Optional[int] = None


@dataclass()
class JobImage:
    image_array: Optional[np.array]


@dataclass(frozen=True)
class SaveSettings:
    """The saving settings that can be changed while the software is running.

    The values are read from control._def where this is created, and reach the saving subprocess
    with each job.  Jobs must not read them from control._def: the subprocess has its own copy of
    it, from when the subprocess was started.
    """

    file_saving_option: _def.FileSavingOption = field(default_factory=lambda: _def.FILE_SAVING_OPTION)
    tiff_compression_level: int = field(default_factory=lambda: _def.TIFF_COMPRESSION_LEVEL)
    zarr_chunk_mode: _def.ZarrChunkMode = field(default_factory=lambda: _def.ZARR_CHUNK_MODE)
    zarr_compression: _def.ZarrCompression = field(default_factory=lambda: _def.ZARR_COMPRESSION)
    # A save that fails is made again after each of these waits [s], then every hold_retry_interval_s for as
    # long as it fails (see run_with_retry).
    retry_waits_s: Tuple[float, ...] = field(default_factory=lambda: tuple(_def.SAVE_RETRY_WAITS_S))
    hold_retry_interval_s: float = field(default_factory=lambda: float(_def.SAVE_HOLD_RETRY_INTERVAL_S))


T = TypeVar("T")


@dataclass
class Job(abc.ABC, Generic[T]):
    capture_info: CaptureInfo
    capture_image: JobImage

    job_id: str = field(default_factory=lambda: str(uuid4()))
    save_settings: SaveSettings = field(default_factory=SaveSettings)
    # Set by JobRunner.dispatch(). sequence: which job this is of its runner, counted from 1, so that the
    # runner's process notices one that never reached it. destination_marker: a file that was in the
    # acquisition's folder when the acquisition started; see check_destination().
    sequence: int = 0
    # The image bytes of the jobs dispatched before this one (as the backpressure counts them)
    bytes_before: int = 0
    destination_marker: Optional[str] = None

    def image_array(self) -> np.array:
        if self.capture_image.image_array is not None:
            return self.capture_image.image_array

        raise NotImplementedError("Only np array JobImages are supported right now.")

    @abc.abstractmethod
    def run(self) -> T:
        raise NotImplementedError("You must implement run for your job type.")


@dataclass
class JobResult(Generic[T]):
    job_id: str
    result: Optional[T]
    exception: Optional[Exception]
    # The traceback of `exception` as text, from the process the job ran in: an exception loses its traceback on
    # the way through the output queue.
    exception_traceback: Optional[str] = None


class JobCannotSucceed(ValueError):
    """What a job was given cannot be saved, however often it is tried: a bug or a bad parameter, not the
    disk. Such a job is not run again (see run_with_retry)."""


class DestinationMissing(OSError):
    """The acquisition's folder is not the one the acquisition started in (see check_destination)."""


def check_destination(marker: Optional[str]) -> None:
    """Raise DestinationMissing unless ``marker`` is there: a file that was in the acquisition's folder when
    the acquisition started. A network share that drops can leave its mount point behind as an empty local
    folder (Linux); the writers that create folders would rebuild the acquisition's tree in it and go on
    saving onto the wrong disk. Nothing is checked without a marker."""
    if marker and not os.path.isfile(marker):
        raise DestinationMissing(
            errno.ENOENT, "The acquisition's folder is not there (or is not the one the acquisition started in)", marker
        )


# The errors that making the save again cannot cure. Everything else is taken for the disk or the network
# drive: a library does not say which it was (TensorStore reports a file it cannot write as a ValueError).
# Raised before anything is written, or by code that does not touch the disk. (UnicodeError: a name that a TIFF
# tag cannot hold. ArithmeticError, struct.error: a value that does not fit the file's format.)
_NOT_RETRIED = (
    JobCannotSucceed,
    TypeError,
    AttributeError,
    NameError,
    LookupError,
    NotImplementedError,
    AssertionError,
    ImportError,
    UnicodeError,
    ArithmeticError,
    struct.error,
)


def is_retried(error: BaseException) -> bool:
    """Whether a save that failed with ``error`` is made again."""
    return isinstance(error, Exception) and not isinstance(error, _NOT_RETRIED)


def describe_save_error(error: BaseException, limit: int = 400) -> str:
    """One line for the user: the kind of error and what the system said."""
    text = " ".join(f"{type(error).__name__}: {error}".split())
    return text if len(text) <= limit else text[: limit - 1] + "\u2026"


def run_with_retry(
    run,
    retry_waits_s: Tuple[float, ...],
    hold_retry_interval_s: float,
    stop_wait,
    on_attempt_failed=None,
):
    """Call ``run()`` until it succeeds, and return what it returned.

    A call that raises is made again after each of ``retry_waits_s``; when those are used up the save is
    held: it is made again every ``hold_retry_interval_s``, without end. An error that making it again
    cannot cure (is_retried) is raised at once. ``stop_wait(seconds)`` waits and returns True when the retries
    are to stop (the runner is shut down): the last error is then raised. ``on_attempt_failed(attempt, held,
    error)`` is called after each failed attempt that will be made again.
    """
    attempt = 0
    while True:
        attempt += 1
        try:
            return run()
        except Exception as error:
            if not is_retried(error):
                raise
            held = attempt > len(retry_waits_s)
            wait_s = hold_retry_interval_s if held else retry_waits_s[attempt - 1]
            if on_attempt_failed is not None:
                on_attempt_failed(attempt, held, error)
            if stop_wait(max(0.0, float(wait_s))):
                raise


# Timeout in seconds for acquiring file locks during OME-TIFF writing
FILE_LOCK_TIMEOUT_SECONDS = 10


def _metadata_lock_path(metadata_path: str) -> str:
    return metadata_path + ".lock"


@contextmanager
def _acquire_file_lock(lock_path: str, context: str = ""):
    """Acquire a file lock with timeout, providing a clear error message on failure.

    Args:
        lock_path: Path to the lock file.
        context: Optional context string (e.g., output file path) included in error messages.
    """
    lock = FileLock(lock_path, timeout=FILE_LOCK_TIMEOUT_SECONDS)
    try:
        with lock:
            yield
    except FileLockTimeout as exc:
        context_msg = f" (writing to: {context})" if context else ""
        raise TimeoutError(
            f"Failed to acquire file lock '{lock_path}' within {FILE_LOCK_TIMEOUT_SECONDS} seconds{context_msg}. "
            f"Another process may be holding the lock."
        ) from exc


# A multi-page TIFF is a classic TIFF, whose offsets are 32 bits: nothing in it can begin past 4 GB. tifffile
# refuses the page that would get there (measured with tifffile 2026.11.26: without compression the page that
# begins past 4 GB, with compression the page that ends past it). An acquisition whose files would get there
# is refused when it is started (MultiPointController.multi_page_tiff_problem).
MULTI_PAGE_TIFF_MAX_BYTES = 2**32


def multi_page_tiff_file_bytes(pages: int, image_bytes: int) -> int:
    """The most that a multi-page TIFF of ``pages`` images of ``image_bytes`` takes.

    A page's directory and description take well under 4 KiB, and an image that does not compress grows by
    less than a thousandth when it is compressed (0.04 % measured, with its strip table).
    """
    return pages * (image_bytes + image_bytes // 1000 + 4096)


class TiffPageAppend:
    """Appends pages to a multi-page TIFF so that an append which failed can be made again.

    tifffile's own ``TiffWriter(append=True)`` cannot be: it first links the new page into the file, then
    writes the image, then the page's directory, so a failure in between leaves a file that the next append
    makes unreadable. When it cannot read the existing file at open it starts a new file in its place, and
    when it cannot read all of the file's pages it takes an earlier page for the last and links the new page
    there: the pages behind it are gone, and the save reports success.

    One of these belongs to one job and lives across the job's attempts. Before an append it notes what the
    append will change (the file's length, its header, the link in the last page); a failed attempt puts that
    back at once, or, when that fails too (the drive is gone), the next attempt does. A file that this job
    itself created is removed in the same way.
    """

    def __init__(self) -> None:
        # What an attempt that failed has still to undo: (path, length, header, link at, link) of the file
        # as it was, or the path of the file that this job created.
        self._before: Optional[Tuple[str, int, bytes, Optional[int], bytes]] = None
        self._created: Optional[str] = None

    @staticmethod
    def _restore(before: Tuple[str, int, bytes, Optional[int], bytes]) -> None:
        path, length, header, link_at, link = before
        with open(path, "r+b") as fh:
            if fh.seek(0, os.SEEK_END) < length:
                raise OSError(errno.EIO, "The file is shorter than before the save that failed", path)
            fh.seek(0)
            fh.write(header)
            if link_at is not None:
                fh.seek(link_at)
                fh.write(link)
            fh.truncate(length)

    @staticmethod
    def _remove(path: str) -> None:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass

    def _undo(self) -> None:
        """Take back what a failed attempt left. Raises when it cannot be (the drive is gone): it is then
        still to do, and nothing is written before it is done."""
        if self._before is not None:
            self._restore(self._before)
            self._before = None
        if self._created is not None:
            self._remove(self._created)
            self._created = None

    def _undo_now(self) -> None:
        """Right after a failed attempt, so that the earlier pages are readable also when the save is never
        made again (the run is stopped)."""
        try:
            self._undo()
        except Exception:
            pass  # the next attempt does it

    def write(self, path: str, image: np.ndarray, **write_kwargs) -> None:
        self._undo()
        try:
            length = os.stat(path).st_size
        except FileNotFoundError:
            length = None  # a new file. Any other error is the disk's: the file may be there
        try:
            if length is None:
                self._write_new(path, image, write_kwargs)
            else:
                self._append(path, length, image, write_kwargs)
        except BaseException:
            self._undo_now()
            raise
        self._before = self._created = None  # the page is in

    def _write_new(self, path: str, image: np.ndarray, write_kwargs: dict) -> None:
        # "x": never over a file that is there (the folder may have come back with it in it). Opened here and
        # not by the writer, so that it is closed, and can be removed, when the writer fails.
        with open(path, "x+b") as new_file:
            self._created = path  # only now: a file that this job did not create is never removed
            with tifffile.TiffWriter(new_file) as writer:
                writer.write(image, **write_kwargs)

    def _append(self, path: str, length: int, image: np.ndarray, write_kwargs: dict) -> None:
        with open(path, "rb") as fh:
            header = fh.read(16)
        self._before = (path, length, header, None, b"")  # a writer that begins the file anew rewrites the header
        try:
            writer = tifffile.TiffWriter(path, mode="r+", append=True)
        except ValueError as error:  # the file is untouched
            self._before = None
            if "containing metadata" in str(error):
                raise JobCannotSucceed(f"Cannot append to {path}: {error}") from error
            # What tifffile makes of a file that it could not read (a "corrupted tag list")
            raise OSError(errno.EIO, f"The existing file could not be read to append to it ({error})", path) from error
        try:
            # A writer that could not read the file does not append: it begins the file anew, from its header.
            # Its position tells: an appending one stands at the end of the file.
            if not hasattr(writer, "_ifdoffset"):
                # Without it nothing tells whether the writer saw every page. Not a matter of the disk.
                raise JobCannotSucceed(
                    f"tifffile {tifffile.__version__} does not say where it links a new page: cannot append to {path}"
                )
            link_at = writer._ifdoffset  # where it will link the new page
            handle = writer.filehandle
            if link_at is None or handle.tell() != length:
                raise OSError(errno.EIO, "The existing file could not be read to append to it", path)
            # The link it will write over must be that of the last page, which is zero. A writer that could
            # not read all the pages stands at an earlier one, whose link leads to the pages it did not see.
            handle.seek(link_at)
            link = handle.read(writer.tiff.offsetsize)
            handle.seek(length)
            if len(link) != writer.tiff.offsetsize or any(link):
                raise OSError(errno.EIO, "Not all pages of the existing file could be read to append to it", path)
            self._before = (path, length, header, int(link_at), link)
            try:
                writer.write(image, **write_kwargs)
            except (ValueError, struct.error) as error:
                # The file has reached a TIFF's 4 GB. tifffile says so in two ways: where it looks, with a
                # ValueError; elsewhere the offset does not fit its 32 bits (a struct.error).
                past_4_gb = length + multi_page_tiff_file_bytes(1, image.nbytes) > MULTI_PAGE_TIFF_MAX_BYTES
                if (isinstance(error, struct.error) and past_4_gb) or "too large for non-BigTIFF" in str(error):
                    raise JobCannotSucceed(
                        f"Cannot append to {path}: the file has reached the 4 GB that a multi-page TIFF can hold "
                        f"({error})"
                    ) from error
                raise
        finally:
            writer.close()


class SaveImageJob(Job):
    _log: ClassVar = squid.logging.get_logger("SaveImageJob")
    _page_append: Optional[TiffPageAppend] = None  # of this job, across its attempts (multi-page TIFF)

    def run(self) -> bool:
        from control.core.io_simulation import is_simulation_enabled, simulated_tiff_write

        image = self.image_array()

        # Simulated disk I/O mode - encode to buffer, throttle, discard
        if is_simulation_enabled():
            bytes_written = simulated_tiff_write(image)
            self._log.debug(
                f"SaveImageJob {self.job_id}: simulated write of {bytes_written} bytes " f"(image shape={image.shape})"
            )
            return True

        is_color = len(image.shape) > 2
        return self.save_image(image, self.capture_info, is_color)

    def save_image(self, image: np.array, info: CaptureInfo, is_color: bool):
        # NOTE(imo): We silently fall back to individual image saving here.  We should warn or do something.
        if self.save_settings.file_saving_option == _def.FileSavingOption.MULTI_PAGE_TIFF:
            metadata = {
                "z_level": info.z_index,
                "channel": info.configuration.name,
                "channel_index": info.configuration_idx,
                "region_id": info.region_id,
                "fov": info.fov,
                "x_mm": info.position.x_mm,
                "y_mm": info.position.y_mm,
                "z_mm": info.position.z_mm,
            }
            # Add requested fields: human-readable time and optional piezo position
            try:
                metadata["time"] = datetime.fromtimestamp(info.capture_time).strftime("%Y-%m-%d %H:%M:%S.%f")
            except Exception:
                metadata["time"] = info.capture_time
            if info.z_piezo_um is not None:
                metadata["z_piezo (um)"] = info.z_piezo_um
            output_path = os.path.join(
                info.save_directory, f"{info.region_id}_{info.fov:0{_def.FILE_ID_PADDING}}_stack.tiff"
            )
            # Ensure channel information is preserved across common TIFF readers by:
            # - embedding full metadata as JSON in ImageDescription (description=)
            # - setting PageName (tag 285) to the channel name via extratags
            description = json.dumps(metadata)
            page_name = str(info.configuration.name)

            # extratags format: (code, dtype, count, value, writeonce)
            # PageName (285) expects ASCII; dtype 's' denotes a null-terminated string in tifffile
            extratags = [(285, "s", 0, page_name, False)]

            if self._page_append is None:
                self._page_append = TiffPageAppend()
            self._page_append.write(
                output_path,
                image,
                metadata=metadata,
                description=description,
                extratags=extratags,
                **utils_acquisition.tiff_compression_kwargs(self.save_settings.tiff_compression_level),
            )
        else:
            saved_image = utils_acquisition.save_image(
                image=image,
                file_id=info.file_id,
                save_directory=info.save_directory,
                config=info.configuration,
                is_color=is_color,
                tiff_compression_level=self.save_settings.tiff_compression_level,
            )

            if _def.MERGE_CHANNELS:
                # TODO(imo): Add this back in
                raise NotImplementedError("Image merging not supported yet")

        return True


@dataclass
class SaveOMETiffJob(Job):
    """Job for saving images to OME-TIFF format.

    The acquisition_info field is injected by JobRunner.dispatch() before the job runs.
    """

    _log: ClassVar = squid.logging.get_logger("SaveOMETiffJob")
    acquisition_info: Optional[AcquisitionInfo] = field(default=None)
    _began_stack: ClassVar[bool] = False  # set on the job (not the class) that creates the stack's file
    # What a failed write of the stack's final description has still to put back (set on the job)
    _description_before: ClassVar[Optional[tuple]] = None

    def run(self) -> bool:
        if self.acquisition_info is None:
            raise JobCannotSucceed(
                "SaveOMETiffJob.run() requires acquisition_info but it is None. "
                "This job must be dispatched via JobRunner.dispatch(), which injects acquisition_info. "
                "If running directly, set job.acquisition_info before calling run()."
            )

        from control.core.io_simulation import is_simulation_enabled, simulated_ome_tiff_write

        image = self.image_array()

        # Simulated disk I/O mode - encode to buffer, throttle, discard
        if is_simulation_enabled():
            # Build stack key from output path
            ome_folder = ome_tiff_writer.ome_output_folder(self.acquisition_info, self.capture_info)
            base_name = ome_tiff_writer.ome_base_name(self.capture_info)
            stack_key = os.path.join(ome_folder, base_name)

            # Determine 5D shape (T, Z, C, Y, X)
            shape = (
                self.acquisition_info.total_time_points,
                self.acquisition_info.total_z_levels,
                self.acquisition_info.total_channels,
                image.shape[0],
                image.shape[1],
            )

            bytes_written = simulated_ome_tiff_write(
                image=image,
                stack_key=stack_key,
                shape=shape,
                time_point=self.capture_info.time_point or 0,
                z_index=self.capture_info.z_index,
                channel_index=self.capture_info.configuration_idx,
            )
            self._log.debug(
                f"SaveOMETiffJob {self.job_id}: simulated write of {bytes_written} bytes "
                f"(image shape={image.shape})"
            )
            return True

        self._save_ome_tiff(image, self.capture_info)
        return True

    def _save_ome_tiff(self, image: np.ndarray, info: CaptureInfo) -> None:
        # with reference to Talley's https://github.com/pymmcore-plus/pymmcore-plus/blob/main/src/pymmcore_plus/mda/handlers/_ome_tiff_writer.py and Christoph's https://forum.image.sc/t/how-to-create-an-image-series-ome-tiff-from-python/42730/7
        ome_tiff_writer.validate_capture_info(info, self.acquisition_info, image)

        ome_folder = ome_tiff_writer.ome_output_folder(self.acquisition_info, info)
        ome_tiff_writer.ensure_output_directory(ome_folder)

        base_name = ome_tiff_writer.ome_base_name(info)
        output_path = os.path.join(ome_folder, base_name + ".ome.tiff")
        metadata_path = ome_tiff_writer.metadata_temp_path(self.acquisition_info, info, base_name)
        lock_path = _metadata_lock_path(metadata_path)

        with _acquire_file_lock(lock_path, context=output_path):
            metadata = ome_tiff_writer.load_metadata(metadata_path)
            if metadata is None:
                # No record of planes written: this is the stack's first plane. A file that is there all the
                # same holds planes whose record was lost (it is kept in the temp folder): it is not replaced
                # by an empty one, unless it is what an earlier attempt of this very job left.
                if os.path.exists(output_path):
                    if not self._began_stack:
                        raise JobCannotSucceed(
                            f"{output_path} exists, but the record of the planes written to it "
                            f"({metadata_path}) is missing. Not replacing it with an empty stack."
                        )
                    os.remove(output_path)
                self._began_stack = True
                metadata = ome_tiff_writer.initialize_metadata(self.acquisition_info, info, image)
                target_dtype = np.dtype(metadata[ome_tiff_writer.DTYPE_KEY])
                tifffile.imwrite(
                    output_path,
                    shape=tuple(metadata[ome_tiff_writer.SHAPE_KEY]),
                    dtype=target_dtype,
                    metadata=ome_tiff_writer.metadata_for_imwrite(metadata),
                    ome=True,
                )
            else:
                expected_shape = tuple(metadata[ome_tiff_writer.SHAPE_KEY])
                if expected_shape[-2:] != image.shape[-2:]:
                    raise JobCannotSucceed("Image dimensions do not match existing OME memmap stack")
                # acquisition_info is guaranteed non-None here (validated in run())
                if not metadata.get(ome_tiff_writer.CHANNEL_NAMES_KEY) and self.acquisition_info.channel_names:
                    metadata[ome_tiff_writer.CHANNEL_NAMES_KEY] = self.acquisition_info.channel_names

            target_dtype = np.dtype(metadata[ome_tiff_writer.DTYPE_KEY])
            image_to_store = image if image.dtype == target_dtype else image.astype(target_dtype)

            time_point = int(info.time_point)
            z_index = int(info.z_index)
            channel_index = int(info.configuration_idx)
            shape = tuple(metadata[ome_tiff_writer.SHAPE_KEY])
            if not (0 <= time_point < shape[0]):
                raise JobCannotSucceed("Time point index out of range for OME stack")
            if not (0 <= z_index < shape[1]):
                raise JobCannotSucceed("Z index out of range for OME stack")
            if not (0 <= channel_index < shape[2]):
                raise JobCannotSucceed("Channel index out of range for OME stack")

            plane_index = (time_point * shape[1] + z_index) * shape[2] + channel_index
            ome_tiff_writer.write_plane(output_path, shape, target_dtype, plane_index, image_to_store)

            metadata = ome_tiff_writer.update_plane_metadata(metadata, info)
            index_key = f"{time_point}-{channel_index}-{z_index}"
            if index_key not in metadata[ome_tiff_writer.WRITTEN_INDICES_KEY]:
                metadata[ome_tiff_writer.WRITTEN_INDICES_KEY].append(index_key)
                metadata[ome_tiff_writer.SAVED_COUNT_KEY] = len(metadata[ome_tiff_writer.WRITTEN_INDICES_KEY])

            # Check if all images have been saved
            is_complete = metadata[ome_tiff_writer.SAVED_COUNT_KEY] >= metadata[ome_tiff_writer.EXPECTED_COUNT_KEY]
            if is_complete:
                metadata[ome_tiff_writer.COMPLETED_KEY] = True

            # Write metadata (includes completed flag if acquisition is done)
            ome_tiff_writer.write_metadata(metadata_path, metadata)

            if is_complete:
                # Finalize OME-XML and clean up temporary files
                if self._description_before is not None:  # of an attempt that failed part-way
                    ome_tiff_writer.restore_description(output_path, self._description_before)
                    self._description_before = None
                with tifffile.TiffFile(output_path) as tif:
                    current_xml = tif.ome_metadata
                ome_xml = ome_tiff_writer.augment_ome_xml(current_xml, metadata)
                # tifffile changes the description's tag and writes the new text behind the file's end, in
                # two steps. A failure between them leaves a tag that leads nowhere, and no later attempt can
                # then find the description to replace.
                self._description_before = ome_tiff_writer.read_description_state(output_path)
                try:
                    tifffile.tiffcomment(output_path, ome_xml.encode("utf-8"))
                except BaseException:
                    try:
                        ome_tiff_writer.restore_description(output_path, self._description_before)
                        self._description_before = None
                    except Exception:
                        pass  # the next attempt does it
                    raise
                self._description_before = None
                if os.path.exists(metadata_path):
                    os.remove(metadata_path)

        # Clean up lock file after lock is released (only when acquisition completed).
        # Race condition note: Between releasing the lock and this cleanup, another process
        # could theoretically acquire the same lock path. However:
        # 1. We only attempt removal if metadata_path is gone (acquisition completed)
        # 2. If another process holds the lock, os.remove fails with OSError (caught below)
        # 3. This is best-effort cleanup; stale locks are also cleaned by cleanup_stale_metadata_files
        try:
            if not os.path.exists(metadata_path):
                os.remove(lock_path)
        except OSError:
            pass  # Lock held by another process, already removed, or platform-specific issue


@dataclass
class ZarrWriterInfo:
    """Info for Zarr v3 saving, injected by JobRunner.

    Output path depends on acquisition mode:
    - HCS mode: {base_path}/plate.ome.zarr/{row}/{col}/{fov}/0  (5D per FOV, OME-NGFF compliant)
    - Non-HCS default: {base_path}/zarr/{region_id}/fov_{n}.ome.zarr  (5D per FOV, OME-NGFF compliant)
    - Non-HCS 6D: {base_path}/zarr/{region_id}/acquisition.zarr  (6D with FOV dimension, non-standard)

    Attributes:
        base_path: Base path for zarr outputs (e.g., experiment_path)
        t_size: Total time points
        c_size: Total channels
        z_size: Total z levels
        is_hcs: True for wellplate (HCS) acquisitions
        use_6d_fov: Use 6D (FOV, T, C, Z, Y, X) instead of per-FOV files (non-standard)
        region_fov_counts: Map of region_id -> num_fovs (for 6D shape calculation)
        pixel_size_um: Physical pixel size in micrometers
        z_step_um: Z step size in micrometers (optional)
        time_increment_s: Time between timepoints in seconds (optional)
        channel_names: List of channel names for metadata
        channel_colors: List of hex colors for channels (e.g., "#FF0000")
        channel_wavelengths: List of wavelengths in nm (None for brightfield)
    """

    base_path: str
    t_size: int
    c_size: int
    z_size: int
    is_hcs: bool = False
    use_6d_fov: bool = False
    region_fov_counts: Dict[str, int] = field(default_factory=dict)
    pixel_size_um: Optional[float] = None
    z_step_um: Optional[float] = None
    time_increment_s: Optional[float] = None
    channel_names: List[str] = field(default_factory=list)
    channel_colors: List[str] = field(default_factory=list)
    channel_wavelengths: List[Optional[int]] = field(default_factory=list)

    def get_output_path(self, region_id: str, fov: int) -> str:
        """Get output path for writing (array path).

        HCS mode: {base}/plate.ome.zarr/{row}/{col}/{fov}/0  (array at resolution level 0)
        Non-HCS per-FOV: {base}/zarr/{region_id}/fov_{n}.ome.zarr/0  (array at resolution level 0)
        Non-HCS 6D: {base}/zarr/{region_id}/acquisition.zarr  (6D with FOV dimension)
        """
        if self.is_hcs:
            # build_hcs_zarr_fov_path returns group path; append /0 for array
            group_path = utils.build_hcs_zarr_fov_path(self.base_path, region_id, fov)
            return os.path.join(group_path, "0")
        elif self.use_6d_fov:
            return utils.build_6d_zarr_path(self.base_path, region_id)
        else:
            # build_per_fov_zarr_path returns group path; append /0 for array
            group_path = utils.build_per_fov_zarr_path(self.base_path, region_id, fov)
            return os.path.join(group_path, "0")

    def get_fov_count(self, region_id: str) -> int:
        """Get total FOV count for a region (for 6D shape calculation)."""
        return self.region_fov_counts.get(str(region_id), 1)

    def get_plate_path(self) -> str:
        """Get path to plate.ome.zarr directory (HCS mode only)."""
        return os.path.join(self.base_path, "plate.ome.zarr")

    def get_well_path(self, well_id: str) -> str:
        """Get path to well directory (HCS mode only)."""
        row_letter, col_num = utils.parse_well_id(well_id)
        return os.path.join(self.base_path, "plate.ome.zarr", row_letter, col_num)

    def get_hcs_structure(self) -> Tuple[List[str], List[int], List[Tuple[str, int]]]:
        """Extract HCS structure from region_fov_counts.

        Returns:
            Tuple of (rows, cols, wells) where:
            - rows: unique row letters in plate order (e.g., ["A", "B", "C"])
            - cols: sorted unique column numbers (e.g., [1, 2, 3])
            - wells: list of (row, col) tuples for all wells
        """
        rows_set = set()
        cols_set = set()
        wells = []

        for well_id in self.region_fov_counts.keys():
            row_letter, col_num = utils.parse_well_id(well_id)
            rows_set.add(row_letter)
            cols_set.add(int(col_num))
            wells.append((row_letter, int(col_num)))

        # Sort by row index, not lexicographically: on a 1536-well plate "AA" is row 26
        # and belongs after "Z", but sorts before "B" as a string.
        rows = sorted(rows_set, key=utils.row_to_index)
        cols = sorted(cols_set)
        return rows, cols, wells


@dataclass
class ZarrWriteResult:
    """Result from a SaveZarrJob, containing frame info for viewer notification."""

    fov: int
    time_point: int
    z_index: int
    channel_name: str
    region_idx: int = 0


@dataclass
class SaveZarrJob(Job):
    """Job for saving images to Zarr v3 format using TensorStore.

    Uses a process-local ZarrWriter that is initialized lazily on first write.
    The zarr_writer_info field is injected by JobRunner.dispatch() before the job runs.
    """

    _log: ClassVar = squid.logging.get_logger("SaveZarrJob")
    zarr_writer_info: Optional[ZarrWriterInfo] = field(default=None)

    # Class-level writer storage keyed by output_path.
    # SAFETY: JobRunner runs in a multiprocessing.Process (not threads), so each
    # worker process has its own independent copy of this class variable.
    # WARNING: This dict is NOT thread-safe. DO NOT use SaveZarrJob with threading
    # (e.g., ThreadPoolExecutor) - it will cause race conditions and data corruption.
    _zarr_writers: ClassVar[Dict[str, "ZarrWriter"]] = {}

    # Track HCS metadata that has been written (plate path -> True, well path -> True)
    _hcs_plate_written: ClassVar[Set[str]] = set()
    _hcs_wells_written: ClassVar[Set[str]] = set()

    @classmethod
    def clear_writers(cls) -> None:
        """Clear all zarr writers, aborting any that are still active.

        Call at start of new acquisition to ensure clean state.
        Uses try-finally to guarantee dictionaries are cleared even if abort fails.
        """
        try:
            for writer in list(cls._zarr_writers.values()):
                if writer.is_initialized and not writer.is_finalized:
                    try:
                        writer.abort()
                    except Exception as e:
                        cls._log.warning(f"Error aborting writer during clear: {e}")
        finally:
            # Always clear dictionaries, even if abort loop fails
            cls._zarr_writers.clear()
            cls._hcs_plate_written.clear()
            cls._hcs_wells_written.clear()

    @classmethod
    def finalize_all_writers(cls) -> bool:
        """Finalize all active zarr writers.

        Call at end of acquisition to ensure all data is written.

        Returns:
            True if all writers finalized successfully, False if any failed.
        """
        failed_paths = []
        for path, writer in list(cls._zarr_writers.items()):
            if writer.is_initialized and not writer.is_finalized:
                try:
                    writer.finalize()
                    cls._log.info(f"Finalized zarr writer: {path}")
                except Exception as e:
                    cls._log.error(f"Error finalizing writer {path}: {e}")
                    failed_paths.append(path)
        cls._zarr_writers.clear()
        if failed_paths:
            cls._log.error(f"Failed to finalize {len(failed_paths)} zarr writers: {failed_paths}")
            return False
        return True

    def _write_hcs_metadata_if_needed(self, region_id: str, fov: int) -> None:
        """Write HCS plate and well metadata if not already written.

        Called when a new writer is initialized for an HCS acquisition.
        Uses class-level sets to track which plate/well metadata has been written.

        Args:
            region_id: Well ID (e.g., "A1", "B12")
            fov: Field of view index
        """
        from control.core.zarr_writer import write_plate_metadata, write_well_metadata

        info = self.zarr_writer_info

        # Write plate metadata (once per acquisition)
        plate_path = info.get_plate_path()
        if plate_path not in self._hcs_plate_written:
            rows, cols, wells = info.get_hcs_structure()
            write_plate_metadata(plate_path, rows, cols, wells, plate_name="plate")
            self._hcs_plate_written.add(plate_path)
            self._log.info(f"Wrote HCS plate metadata: {len(wells)} wells")

        # Write well metadata (once per well)
        well_path = info.get_well_path(region_id)
        if well_path not in self._hcs_wells_written:
            # Get FOV count for this well
            fov_count = info.get_fov_count(region_id)
            fields = list(range(fov_count))
            write_well_metadata(well_path, fields)
            self._hcs_wells_written.add(well_path)
            self._log.debug(f"Wrote HCS well metadata for {region_id}: {fov_count} fields")

    def run(self) -> ZarrWriteResult:
        if self.zarr_writer_info is None:
            raise JobCannotSucceed(
                "SaveZarrJob.run() requires zarr_writer_info but it is None. "
                "This job must be dispatched via JobRunner.dispatch(), which injects zarr_writer_info. "
                "If running directly, set job.zarr_writer_info before calling run()."
            )

        from control.core.io_simulation import is_simulation_enabled, simulated_zarr_write

        image = self.image_array()
        info = self.capture_info

        # Get per-region/FOV output path to avoid overwriting between FOVs
        region_id = str(info.region_id) if info.region_id is not None else "0"
        fov = info.fov if info.fov is not None else 0
        output_path = self.zarr_writer_info.get_output_path(region_id, fov)

        # Build result with frame info for viewer notification
        region_names = list(self.zarr_writer_info.region_fov_counts.keys())
        result = ZarrWriteResult(
            fov=fov,
            time_point=info.time_point or 0,
            z_index=info.z_index,
            channel_name=info.configuration.name,
            region_idx=region_names.index(region_id) if region_id in region_names else 0,
        )

        # Determine shape based on acquisition mode
        is_hcs = self.zarr_writer_info.is_hcs
        use_6d_fov = self.zarr_writer_info.use_6d_fov
        if is_hcs or not use_6d_fov:
            # 5D shape: (T, C, Z, Y, X) - one writer per FOV
            shape = (
                self.zarr_writer_info.t_size,
                self.zarr_writer_info.c_size,
                self.zarr_writer_info.z_size,
                image.shape[0],
                image.shape[1],
            )
        else:
            # 6D shape: (FOV, T, C, Z, Y, X) - FOV first for contiguous per-FOV data
            fov_count = self.zarr_writer_info.get_fov_count(region_id)
            shape = (
                fov_count,
                self.zarr_writer_info.t_size,
                self.zarr_writer_info.c_size,
                self.zarr_writer_info.z_size,
                image.shape[0],
                image.shape[1],
            )

        # Simulated disk I/O mode
        if is_simulation_enabled():
            bytes_written = simulated_zarr_write(
                image=image,
                stack_key=output_path,
                shape=shape,
                time_point=info.time_point or 0,
                z_index=info.z_index,
                channel_index=info.configuration_idx,
            )
            self._log.debug(
                f"SaveZarrJob {self.job_id}: simulated write of {bytes_written} bytes "
                f"to {output_path} (image shape={image.shape})"
            )
            return result

        self._save_zarr(image, info, output_path)
        return result

    def _save_zarr(self, image: np.ndarray, info: CaptureInfo, output_path: str) -> None:
        """Write image to zarr dataset using TensorStore.

        Args:
            image: Image array to write
            info: Capture info with t/c/z indices
            output_path: Path to the zarr dataset for this region/FOV
        """
        from control.core.zarr_writer import ZarrWriter, ZarrAcquisitionConfig
        from control import _def

        is_hcs = self.zarr_writer_info.is_hcs
        use_6d_fov = self.zarr_writer_info.use_6d_fov
        region_id = str(info.region_id) if info.region_id is not None else "0"
        fov = info.fov if info.fov is not None else 0

        # Key logic:
        # - HCS: unique per (region, fov) via output_path
        # - Non-HCS 6D: shared per region (all FOVs in one 6D array)
        # - Non-HCS default: unique per (region, fov) via output_path
        if not is_hcs and use_6d_fov:
            writer_key = f"{self.zarr_writer_info.base_path}:{region_id}"
        else:
            writer_key = output_path  # Unique per FOV

        if writer_key not in self._zarr_writers:
            if is_hcs or not use_6d_fov:
                # 5D shape: (T, C, Z, Y, X) - one writer per FOV
                shape = (
                    self.zarr_writer_info.t_size,
                    self.zarr_writer_info.c_size,
                    self.zarr_writer_info.z_size,
                    image.shape[0],
                    image.shape[1],
                )
                is_6d = False
            else:
                # 6D shape: (FOV, T, C, Z, Y, X) - FOV first for contiguous per-FOV data
                fov_count = self.zarr_writer_info.get_fov_count(region_id)
                shape = (
                    fov_count,
                    self.zarr_writer_info.t_size,
                    self.zarr_writer_info.c_size,
                    self.zarr_writer_info.z_size,
                    image.shape[0],
                    image.shape[1],
                )
                is_6d = True

            config = ZarrAcquisitionConfig(
                output_path=output_path,
                shape=shape,
                dtype=image.dtype,
                pixel_size_um=self.zarr_writer_info.pixel_size_um or 1.0,
                z_step_um=self.zarr_writer_info.z_step_um,
                time_increment_s=self.zarr_writer_info.time_increment_s,
                channel_names=self.zarr_writer_info.channel_names,
                channel_colors=self.zarr_writer_info.channel_colors,
                channel_wavelengths=self.zarr_writer_info.channel_wavelengths,
                chunk_mode=self.save_settings.zarr_chunk_mode,
                compression=self.save_settings.zarr_compression,
                is_hcs=is_hcs or not use_6d_fov,  # 5D for HCS and non-HCS default
            )
            try:
                writer = ZarrWriter(config)
                writer.initialize()
            except Exception as e:
                self._log.error(f"Failed to initialize zarr writer for {output_path}: {e}")
                raise
            self._zarr_writers[writer_key] = writer
            if is_hcs:
                mode_str = "HCS 5D"
            elif is_6d:
                mode_str = f"non-HCS 6D (fov_count={fov_count})"
            else:
                mode_str = "non-HCS 5D per-FOV"
            self._log.info(f"Initialized zarr writer ({mode_str}): {output_path}")

        writer = self._zarr_writers[writer_key]
        if is_hcs:
            # Plate and well metadata, once each. Asked with every frame and not only where the writer is
            # made: a write of them that failed is then made again with the frame.
            self._write_hcs_metadata_if_needed(region_id, fov)

        # Write frame
        t = info.time_point or 0
        c = info.configuration_idx
        z = info.z_index

        sizes = self.zarr_writer_info
        if not (0 <= t < sizes.t_size and 0 <= c < sizes.c_size and 0 <= z < sizes.z_size):
            raise JobCannotSucceed(
                f"Frame t={t}, c={c}, z={z} is outside the dataset (t {sizes.t_size}, c {sizes.c_size}, z {sizes.z_size})"
            )

        if is_hcs or not use_6d_fov:
            # 5D write
            writer.write_frame(image, t=t, c=c, z=z)
            self._log.debug(f"Wrote frame t={t}, c={c}, z={z} to {output_path}")
        else:
            # 6D write with FOV index
            writer.write_frame(image, t=t, c=c, z=z, fov=fov)
            self._log.debug(f"Wrote frame t={t}, c={c}, z={z}, fov={fov} to {output_path}")


# These are debugging jobs - they should not be used in normal usage!
class HangForeverJob(Job):
    def run(self) -> bool:
        while True:
            time.sleep(1)

        return True  # noqa


class ThrowImmediatelyJobException(JobCannotSucceed, RuntimeError):
    """Stands for a bug in a job: it is not run again."""


@dataclass
class FailsThenSavesJob(Job):
    """Debugging job: the disk refuses the save ``failures`` times, then takes it. With ``while_exists``, it
    refuses for as long as that file is there instead."""

    failures: int = 2
    while_exists: Optional[str] = None
    wrote: Optional[str] = None  # a file to create on success, for a test to see that it saved

    def run(self) -> bool:
        if self.while_exists is not None:
            if os.path.exists(self.while_exists):
                raise OSError(errno.ENOSPC, "No space left on device (FailsThenSavesJob)")
        elif self.failures > 0:
            self.failures -= 1
            raise OSError(errno.ENOSPC, "No space left on device (FailsThenSavesJob)")
        if self.wrote is not None:
            with open(self.wrote, "w"):
                pass
        return True


class ThrowImmediatelyJob(Job):
    def run(self) -> bool:
        raise ThrowImmediatelyJobException("ThrowImmediatelyJob threw")


@dataclass(frozen=True)
class SaveStatus:
    """Where a job runner stands with its saves, as the main process sees it (JobRunner.save_status)."""

    # "idle": waiting for a job. "saving": running one. "retrying": the job failed and is being made again
    # (the first few times). "held": it keeps failing, and is made again every few seconds, without end.
    state: str = "idle"
    attempts: int = 0  # of the job being saved
    failing_since: Optional[float] = None  # time.time() of the job's first failed attempt
    last_progress: float = 0.0  # time.time() when a job last finished or an attempt last ended
    error: str = ""  # the last failed attempt, in one line
    path: str = ""  # where the job saves
    pending: int = 0  # jobs dispatched and not finished, the one being saved included
    alive: bool = True  # the runner's process
    # With jobs pending: the seconds since something last happened (a job was dispatched, begun, finished, or
    # an attempt failed). Large while "saving": the save does not return (a drive that hangs). Large while
    # "idle": a job never arrived. 0.0 with nothing pending.
    no_progress_s: float = 0.0


_SAVE_STATES = ("idle", "saving", "retrying", "held")


class JobRunner(multiprocessing.Process):
    MAIN_PROCESS_GONE_GRACE_S = 5.0  # well above _input_timeout, after which an idle run() notices by itself
    _STATUS_TEXT_BYTES = 1024

    def __init__(
        self,
        acquisition_info: Optional[AcquisitionInfo] = None,
        cleanup_stale_ome_files: bool = False,
        log_file_path: Optional[str] = None,
        # Backpressure shared values (from BackpressureController)
        bp_pending_jobs: Optional[multiprocessing.Value] = None,
        bp_pending_bytes: Optional[multiprocessing.Value] = None,
        bp_capacity_event: Optional[multiprocessing.Event] = None,
        # Zarr writer info (for ZARR_V3 saving)
        zarr_writer_info: Optional[ZarrWriterInfo] = None,
    ):
        super().__init__()
        # Daemon processes are terminated when the main process exits normally. After a crash, or os._exit() as in
        # main_hcs.py, nothing terminates them: _end_with_main_process does. Note: forceful termination
        # means the shutdown cleanup code (releasing incomplete well bytes) may
        # be skipped - see the cleanup block after the main while loop in run().
        self.daemon = True
        self._log = squid.logging.get_logger(__class__.__name__)
        self._acquisition_info = acquisition_info
        self._zarr_writer_info = zarr_writer_info
        self._log_file_path = log_file_path  # Will be used in subprocess to set up file logging

        self._input_queue: multiprocessing.Queue = multiprocessing.Queue()
        self._input_timeout = 1.0
        self._output_queue: multiprocessing.Queue = multiprocessing.Queue()
        self._shutdown_event: multiprocessing.Event = multiprocessing.Event()
        # The same word, for the wait between two attempts of a held save. Without a lock: a runner that is
        # killed in that wait (the acquisition was stopped) must not hold one, or shutdown() blocks on it.
        self._stop_retrying = multiprocessing.Value("b", 0, lock=False)
        self._ready_event: multiprocessing.Event = multiprocessing.Event()  # Signals subprocess is ready
        # Track jobs in flight (dispatched but not yet completed)
        self._pending_count = multiprocessing.Value("i", 0)
        # Jobs handed to dispatch() so far. Counted in the main process only; see jobs_dispatched().
        self._dispatched_count = 0
        self._ran_at_shutdown = 0  # how many of them had run when the runner was shut down
        # Which job (counted from 1, in the order they were dispatched) was the first that failed; 0: none did.
        # Written by the runner's process only, before it takes the job off the pending count.
        self._first_failed_job = multiprocessing.Value("i", 0, lock=False)
        # For save_status(): [state, attempts, time of the job's first failure, time of the last progress],
        # and the last error and the path as text. Written by the runner's process under the array's lock.
        self._status = multiprocessing.Array("d", [0.0, 0.0, 0.0, time.time()])
        self._status_text = multiprocessing.Array("c", self._STATUS_TEXT_BYTES, lock=False)
        self._destination_marker: Optional[str] = None

        # Backpressure tracking (shared with BackpressureController)
        self._bp_pending_jobs = bp_pending_jobs
        self._bp_pending_bytes = bp_pending_bytes
        self._bp_capacity_event = bp_capacity_event

        # Clean up stale metadata files from previous crashed acquisitions
        # Only run when explicitly requested (i.e., when OME-TIFF saving is being used)
        if cleanup_stale_ome_files:
            removed = ome_tiff_writer.cleanup_stale_metadata_files()
            if removed:
                self._log.info(f"Cleaned up {len(removed)} stale OME-TIFF metadata files")

    def dispatch(self, job: Job):
        # Inject acquisition_info into SaveOMETiffJob instances before serialization.
        # The job object is pickled when placed in the queue, so injection must happen here.
        if isinstance(job, SaveOMETiffJob):
            if self._acquisition_info is None:
                raise ValueError(
                    "Cannot dispatch SaveOMETiffJob: JobRunner was initialized without acquisition_info. "
                    "When using OME-TIFF saving, initialize JobRunner with an AcquisitionInfo instance."
                )
            job.acquisition_info = self._acquisition_info

        # Inject zarr_writer_info into SaveZarrJob instances before serialization.
        if isinstance(job, SaveZarrJob):
            if self._zarr_writer_info is None:
                raise ValueError(
                    "Cannot dispatch SaveZarrJob: JobRunner was initialized without zarr_writer_info. "
                    "When using ZARR_V3 saving, initialize JobRunner with a ZarrWriterInfo instance."
                )
            job.zarr_writer_info = self._zarr_writer_info

        # Which job this is, for the runner's process to notice one that never reached it (the queue pickles
        # on a thread of its own, and a job that cannot be pickled there is dropped without a word).
        job.sequence = self._dispatched_count + 1
        job.bytes_before = getattr(self, "_dispatched_bytes", 0)
        job.destination_marker = self._destination_marker
        self._last_dispatch_time = time.time()

        # Calculate image bytes for backpressure tracking
        image_bytes = 0
        if self._bp_pending_jobs is not None:
            if job.capture_image and job.capture_image.image_array is not None:
                image_bytes = job.capture_image.image_array.nbytes

        # Increment counters BEFORE putting job in queue to prevent race condition
        # where worker processes job before counter is incremented, causing
        # has_pending() to return False while job is still in flight.
        with self._pending_count.get_lock():
            self._pending_count.value += 1
        if self._bp_pending_jobs is not None:
            with self._bp_pending_jobs.get_lock():
                self._bp_pending_jobs.value += 1
            with self._bp_pending_bytes.get_lock():
                self._bp_pending_bytes.value += image_bytes

        try:
            self._input_queue.put_nowait(job)
        except Exception as original_exc:
            # Roll back ALL counters if enqueue fails
            try:
                with self._pending_count.get_lock():
                    self._pending_count.value -= 1
                if self._bp_pending_jobs is not None:
                    with self._bp_pending_jobs.get_lock():
                        self._bp_pending_jobs.value = max(0, self._bp_pending_jobs.value - 1)
                    with self._bp_pending_bytes.get_lock():
                        self._bp_pending_bytes.value = max(0, self._bp_pending_bytes.value - image_bytes)
            except Exception as rollback_exc:
                self._log.error(
                    f"Failed to rollback counters after dispatch failure: {rollback_exc}. "
                    f"Counters may be inconsistent. Original error: {original_exc}"
                )
            raise original_exc
        self._dispatched_count += 1  # after the pending count: finished_up_to() then errs on the side of "not yet"
        self._dispatched_bytes = getattr(self, "_dispatched_bytes", 0) + image_bytes
        return True

    def jobs_dispatched(self) -> int:
        """How many jobs were dispatched so far. With :meth:`finished_up_to`, a mark in the stream of jobs:
        ``mark = runner.jobs_dispatched()`` after a time point's last image, and ``runner.finished_up_to(mark)``
        says later whether that time point's images are all saved, whatever was dispatched since."""
        return self._dispatched_count

    def ran_up_to(self, mark: int) -> bool:
        """Whether the first ``mark`` jobs dispatched have all run (jobs run one at a time, in the order they
        were dispatched). It stays False when the runner ended before it got to them. For the main process."""
        pending = self._pending_count
        if pending is None:
            return self._ran_at_shutdown >= mark
        dispatched = self._dispatched_count  # read before the pending count, never after
        lock = pending.get_lock()
        # Not waited for without end: a runner's process that was killed holding it never lets go.
        if not lock.acquire(timeout=1.0):
            return dispatched - pending.get_obj().value >= mark
        try:
            return dispatched - pending.value >= mark
        finally:
            lock.release()

    def saved_up_to(self, mark: int) -> bool:
        """Whether the first ``mark`` jobs dispatched have all run and none of them failed (its image is then
        not on the disk)."""
        if not self.ran_up_to(mark):
            return False
        first_failed = self._first_failed_job.value  # read after the count of the jobs that ran
        return first_failed == 0 or first_failed > mark

    def finished_up_to(self, mark: int) -> bool:
        """Whether there is nothing more to wait for: the first ``mark`` jobs dispatched have all run, or
        never will, because the runner was shut down or its process has ended. :meth:`saved_up_to` then says
        whether what they save is there."""
        if self._pending_count is None or self.ran_up_to(mark):
            return True
        try:
            return self.exitcode is not None  # it ended (was killed) with jobs left: they will not run
        except Exception:
            return False

    def output_queue(self) -> multiprocessing.Queue:
        return self._output_queue

    def set_destination_marker(self, marker: Optional[str]) -> None:
        """A file that is in the acquisition's folder now. Each job checks that it is still there before it
        saves (check_destination). Like set_acquisition_info: before the first dispatch()."""
        self._destination_marker = marker

    def pending_count(self) -> int:
        """Jobs dispatched and not finished. 0 once the runner is shut down. Does not wait for ever for the
        lock: a runner's process that was killed holding it never lets go."""
        pending = self._pending_count
        if pending is None:
            return 0
        lock = pending.get_lock()
        if not lock.acquire(timeout=1.0):
            return pending.get_obj().value
        try:
            return pending.value
        finally:
            lock.release()

    def save_status(self) -> SaveStatus:
        """Where the runner stands with its saves. For the main process; cheap enough to ask before each image."""
        try:
            alive = self.exitcode is None
        except Exception:
            alive = False
        lock = self._status.get_lock()
        locked = lock.acquire(timeout=1.0)
        try:
            state, attempts, failing_since, last_progress = self._status.get_obj()[:]
            text = bytes(self._status_text.value)
        finally:
            if locked:
                lock.release()
        error, _, path = text.decode("utf-8", "replace").partition("\n")
        pending = self.pending_count()
        last_event = max(last_progress, getattr(self, "_last_dispatch_time", 0.0))
        return SaveStatus(
            state=_SAVE_STATES[int(state)] if 0 <= int(state) < len(_SAVE_STATES) else "idle",
            attempts=int(attempts),
            failing_since=failing_since or None,
            last_progress=last_progress,
            error=error,
            path=path,
            pending=pending,
            alive=alive,
            no_progress_s=max(0.0, time.time() - last_event) if pending > 0 else 0.0,
        )

    def _set_status(self, state: str, attempts: int = 0, failing_since: float = 0.0, error: str = "", path: str = ""):
        """In the runner's process."""
        text = f"{error}\n{path}".encode("utf-8", "replace")[: self._STATUS_TEXT_BYTES - 1]
        with self._status.get_lock():
            self._status[0] = _SAVE_STATES.index(state)
            self._status[1] = attempts
            self._status[2] = failing_since
            self._status[3] = time.time()
            self._status_text.value = text

    def has_pending(self):
        return self.pending_count() > 0

    def wait_ready(self, timeout_s: float = 5.0) -> bool:
        """Wait for the subprocess to signal it's ready to process jobs.

        Args:
            timeout_s: Maximum time to wait in seconds.

        Returns:
            True if subprocess is ready, False if timed out.
        """
        return self._ready_event.wait(timeout=timeout_s)

    def set_acquisition_info(self, acquisition_info: AcquisitionInfo):
        """Set acquisition info for OME-TIFF saving.

        Thread safety: This method and dispatch() are NOT synchronized. The caller
        must ensure this method completes BEFORE any dispatch() calls that need
        the acquisition_info. In practice, this is called during worker init
        before the acquisition loop starts, so no synchronization is needed.
        """
        self._acquisition_info = acquisition_info

    def set_zarr_writer_info(self, zarr_writer_info: "ZarrWriterInfo"):
        """Set zarr writer info for ZARR_V3 saving.

        Thread safety: This method and dispatch() are NOT synchronized. The caller
        must ensure this method completes BEFORE any dispatch() calls that need
        the zarr_writer_info. In practice, this is called during worker init
        before the acquisition loop starts, so no synchronization is needed.
        """
        self._zarr_writer_info = zarr_writer_info

    def is_ready(self) -> bool:
        """Check if the subprocess is ready without blocking."""
        return self._ready_event.is_set()

    def shutdown(self, timeout_s=1.0):
        # Guard against double shutdown
        if self._shutdown_event is None:
            return
        self._stop_retrying.value = 1
        self._shutdown_event.set()
        # Send sentinel to wake up worker blocked on queue.get()
        try:
            self._input_queue.put_nowait(None)
        except (queue.Full, OSError, ValueError) as e:
            # queue.Full: Queue is at capacity (unlikely for sentinel)
            # OSError: Queue's underlying pipe/semaphore closed
            # ValueError: Queue has been closed
            self._log.debug(f"Could not send shutdown sentinel to worker: {e}")
        self.join(timeout=timeout_s)
        # If process is still alive after timeout, terminate it
        if self.is_alive():
            self.terminate()
            self.join(timeout=1.0)
        # Clean up multiprocessing primitives to avoid semaphore leaks. cancel_join_thread()
        # first: a Queue feeds its pipe from a background thread, and if the worker was
        # terminated with unread data queued that thread is stuck in a write nobody will
        # read, so join_thread() would wait forever (deterministic on Windows, where the
        # write blocks once the pipe buffer fills). Both queues are being dropped, so
        # discarding those bytes is fine.
        # (Not named `queue`: that would shadow the queue module, which the except clause above needs.)
        for mp_queue in (self._input_queue, self._output_queue):
            mp_queue.cancel_join_thread()
            mp_queue.close()
            mp_queue.join_thread()
        # Clear references to allow garbage collection of Event and Value semaphores
        self._input_queue = None
        self._output_queue = None
        self._shutdown_event = None
        self._ran_at_shutdown = self._dispatched_count - self._pending_count.get_obj().value  # its process is over
        self._pending_count = None

    def _end_with_main_process(self, main_process):
        """Thread of the subprocess: once the main process is gone, however it ended, end this one after the job it is
        running. On Linux it is forked, so it would otherwise keep the main process's files and sockets open: the
        single-instance lock (the next Squid refuses to start) and the control server's port."""
        main_process.join()
        self._main_process_gone = True  # run() stops after its current job
        while not self._loop_ended.wait(self.MAIN_PROCESS_GONE_GRACE_S):
            if self._running_job:
                continue
            if not self._cleanup_claim.acquire(blocking=False):
                return  # run() has just left its loop and cleans up itself
            # run() waits for the rest of a job that the main process was still sending
            self._log.error("The main process ended while sending a job: exiting")
            self._finalize_zarr_writers()
            logging.shutdown()
            os._exit(1)

    def _finalize_zarr_writers(self):
        try:
            success = SaveZarrJob.finalize_all_writers()
            if not success:
                self._log.error("ZARR FINALIZATION INCOMPLETE - Some data may not be saved correctly")
        except Exception as e:
            self._log.error(f"Error finalizing zarr writers during shutdown: {e}")

    def _stop_wait(self, seconds: float) -> bool:
        """Wait between two attempts of a save. True when the retries are to stop: the runner is shut down,
        or the main process is gone (nobody is left to see the save through)."""
        deadline = time.monotonic() + seconds
        while True:
            # Not _shutdown_event, neither wait() nor is_set(): a held runner is killed when the acquisition
            # is stopped, and an Event whose waiter was killed, or whose lock was held, blocks whoever sets it
            # next, for ever (the main process, in shutdown()).
            if self._stop_retrying.value or self._main_process_gone:
                return True
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            time.sleep(min(left, 0.1))

    def _run_until_saved(self, job: Job):
        """Run the job; when the disk or the network drive refuses it, run it again until it is saved
        (run_with_retry). The job stays the one being run all the while: it is still pending, nothing behind
        it is saved before it, and its image is kept here. Raises when the job cannot succeed, or when the
        runner is shut down while the job still fails: it then counts as failed."""
        settings = getattr(job, "save_settings", None)
        waits = tuple(getattr(settings, "retry_waits_s", ()) or ())
        interval = float(getattr(settings, "hold_retry_interval_s", 10.0) or 10.0)
        info = getattr(job, "capture_info", None)
        path = str(getattr(info, "save_directory", "") or "")
        marker = getattr(job, "destination_marker", None)
        failing_since = [0.0]
        attempts = [0]

        def run():
            attempts[0] += 1
            if attempts[0] == 1:
                self._set_status("saving", 1, path=path)
            check_destination(marker)
            return job.run()

        def on_attempt_failed(attempt: int, held: bool, error: BaseException) -> None:
            if not failing_since[0]:
                failing_since[0] = time.time()
            self._set_status(
                "held" if held else "retrying", attempt, failing_since[0], describe_save_error(error), path
            )
            # Every attempt at first; a held save once a minute or so, not every few seconds for hours.
            every = max(1, int(60.0 / max(interval, 0.1)))
            if not held or (attempt - len(waits)) % every == 1 or every == 1:
                self._log.warning(
                    f"Job {job.job_id}: attempt {attempt} failed ({describe_save_error(error)}); "
                    + (f"held, trying again every {interval:g} s" if held else "trying again")
                )

        result = run_with_retry(run, waits, interval, self._stop_wait, on_attempt_failed)
        if attempts[0] > 1:
            self._log.info(
                f"Job {job.job_id} saved at attempt {attempts[0]}, "
                f"{time.time() - failing_since[0]:.1f} s after its first failure."
            )
        return result

    def _jobs_never_arrived(self, first: int, count: int, image_bytes: int) -> None:
        """Jobs ``first`` .. ``first + count - 1`` were dispatched and never came out of the queue. Their
        images (``image_bytes`` in all) are lost; they count as failed, and are taken off the counts of what
        is pending."""
        self._log.error(
            f"{count} job(s) from number {first} never arrived: their images are not saved. "
            "(A job that cannot be sent to this process is dropped by the queue.)"
        )
        if self._first_failed_job.value == 0:
            self._first_failed_job.value = first
        with self._pending_count.get_lock():
            self._pending_count.value -= count
        if self._bp_pending_jobs is not None:
            with self._bp_pending_jobs.get_lock():
                self._bp_pending_jobs.value = max(0, self._bp_pending_jobs.value - count)
            with self._bp_pending_bytes.get_lock():
                self._bp_pending_bytes.value = max(0, self._bp_pending_bytes.value - max(0, image_bytes))
            if self._bp_capacity_event is not None:
                self._bp_capacity_event.set()

    def run(self):
        main_process = multiprocessing.parent_process()  # None when run() is called in the main process
        if main_process is not None:
            # A forked subprocess inherits the log files of the acquisition (and of the protocol run) under way
            # when it was started. A pre-warmed one is started for the NEXT acquisition, so its lines do not
            # belong in them, and would still land there after those runs ended. The main process logs each
            # failed job, with its traceback, into the files of the acquisition the job belongs to
            # (MultiPointWorker._summarize_job_result).
            squid.logging.remove_added_file_handlers()

        # Configure logging in subprocess - the squid.logging module sets up console logging
        # on import, but we need to ensure it's properly initialized in this process.
        # Default to INFO for stdout in the worker, and allow overriding via
        # the SQUID_WORKER_LOG_LEVEL environment variable (e.g. "DEBUG").
        stdout_level = logging.INFO
        env_level = os.environ.get("SQUID_WORKER_LOG_LEVEL")
        if env_level:
            env_level_upper = env_level.upper()
            if hasattr(logging, env_level_upper):
                stdout_level = getattr(logging, env_level_upper)
        squid.logging.set_stdout_log_level(stdout_level)

        # Set up file logging if a log file path was provided
        # Use a separate file for the worker to avoid multiprocess file write conflicts
        worker_log_path = None
        if self._log_file_path:
            base, ext = os.path.splitext(self._log_file_path)
            worker_log_path = f"{base}_worker{ext}"
            squid.logging.add_file_handler(worker_log_path, replace_existing=True, level=logging.DEBUG)

        self._log = squid.logging.get_logger(self.__class__.__name__)
        worker_log_msg = f", worker_log={worker_log_path}" if worker_log_path else ""
        self._log.info(f"JobRunner subprocess started (PID={os.getpid()}{worker_log_msg})")

        # Start memory monitoring for the worker process
        start_worker_monitoring(sample_interval_ms=200)
        log_memory("WORKER_START", include_children=False)

        self._main_process_gone = False
        self._running_job = False
        self._loop_ended = threading.Event()
        self._cleanup_claim = threading.Lock()  # taken once, by the thread that closes the zarr files and exits
        if main_process is not None:
            threading.Thread(
                target=self._end_with_main_process, args=(main_process,), daemon=True, name="EndWithMainProcess"
            ).start()

        # Signal to main process that we're ready to receive jobs
        self._ready_event.set()

        jobs_taken = 0
        bytes_taken = 0  # the image bytes of the jobs taken off the queue, and of those known to be lost
        while not self._shutdown_event.is_set() and not self._main_process_gone:
            job = None
            try:
                t_wait_start = time.perf_counter()
                try:
                    job = self._input_queue.get(timeout=self._input_timeout)
                except queue.Empty:  # only the queue's own: a job that raises it has failed like any other
                    continue
                self._running_job = True
                t_got_job = time.perf_counter()

                # None is a shutdown sentinel - skip processing and check shutdown flag
                if job is None:
                    continue
                sequence = getattr(job, "sequence", 0)
                bytes_before = getattr(job, "bytes_before", 0)
                if sequence > jobs_taken + 1:
                    self._jobs_never_arrived(jobs_taken + 1, sequence - jobs_taken - 1, bytes_before - bytes_taken)
                    jobs_taken = sequence - 1
                jobs_taken += 1
                image = getattr(getattr(job, "capture_image", None), "image_array", None)
                bytes_taken = bytes_before + (image.nbytes if image is not None else 0)

                self._log.info(f"Running job {job.job_id} (waited {(t_got_job - t_wait_start)*1000:.1f}ms in queue)...")

                # Set operation context for memory tracking
                set_worker_operation(job.__class__.__name__)

                t_run_start = time.perf_counter()
                result = self._run_until_saved(job)
                t_run_end = time.perf_counter()

                # Only queue non-None results (some jobs return None when their work is suppressed)
                if result is not None:
                    self._log.info(
                        f"Job {job.job_id} returned in {(t_run_end - t_run_start)*1000:.1f}ms. "
                        f"Sending result to output queue."
                    )
                    self._output_queue.put_nowait(JobResult(job_id=job.job_id, result=result, exception=None))
                    self._log.debug(f"Result for {job.job_id} is on output queue.")
                else:
                    self._log.debug(
                        f"Job {job.job_id} returned None in {(t_run_end - t_run_start)*1000:.1f}ms, not queuing."
                    )
            except Exception as e:
                if job is None:
                    # The queue could not hand over a job (it could not be unpickled). The next job's number
                    # shows that one is missing.
                    self._log.exception("A job could not be read from the queue.")
                else:
                    if self._first_failed_job.value == 0:
                        self._first_failed_job.value = jobs_taken
                    self._log.exception(f"Job {job.job_id} failed! Returning exception result.")
                    self._output_queue.put_nowait(
                        JobResult(
                            job_id=job.job_id, result=None, exception=e, exception_traceback=traceback.format_exc()
                        )
                    )
            finally:
                # Clear operation context after job completes
                self._running_job = False
                set_worker_operation("")
                if job is not None:
                    self._set_status("idle")
                # Decrement pending count when job completes (success, None result, or exception)
                if job is not None:
                    with self._pending_count.get_lock():
                        self._pending_count.value -= 1

                    # Backpressure tracking: decrement counters immediately when job completes.
                    # Backpressure tracks queue memory, not subprocess memory.
                    if self._bp_pending_jobs is not None:
                        with self._bp_pending_jobs.get_lock():
                            self._bp_pending_jobs.value = max(0, self._bp_pending_jobs.value - 1)

                        # Decrement image bytes
                        if job.capture_image and job.capture_image.image_array is not None:
                            image_bytes = job.capture_image.image_array.nbytes
                            with self._bp_pending_bytes.get_lock():
                                self._bp_pending_bytes.value = max(0, self._bp_pending_bytes.value - image_bytes)

                        # Signal capacity available for all job completions
                        if self._bp_capacity_event is not None:
                            self._bp_capacity_event.set()

        self._loop_ended.set()
        self._cleanup_claim.acquire()  # held by _end_with_main_process: it is ending this process, so wait for that

        # Finalize any zarr writers that are still open
        self._finalize_zarr_writers()

        # Stop memory monitoring and log final report
        log_memory("WORKER_SHUTDOWN", include_children=False)
        stop_worker_monitoring()
        if self._main_process_gone:
            self._log.warning("The main process is gone, exiting.")
            logging.shutdown()
            os._exit(0)  # a normal exit would wait for the main process to read the results
        self._log.info("Shutdown request received, exiting run.")
