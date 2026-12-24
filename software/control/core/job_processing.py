import abc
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
from typing import Callable, ClassVar, Dict, Generic, List, Optional, Sequence, Set, Tuple, TypeVar, Union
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


T = TypeVar("T")


@dataclass
class Job(abc.ABC, Generic[T]):
    capture_info: CaptureInfo
    capture_image: JobImage

    job_id: str = field(default_factory=lambda: str(uuid4()))
    save_settings: SaveSettings = field(default_factory=SaveSettings)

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


class SaveImageJob(Job):
    _log: ClassVar = squid.logging.get_logger("SaveImageJob")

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

            with tifffile.TiffWriter(output_path, append=True) as tiff_writer:
                tiff_writer.write(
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

    def run(self) -> bool:
        if self.acquisition_info is None:
            raise ValueError(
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
                metadata = ome_tiff_writer.initialize_metadata(self.acquisition_info, info, image)
                target_dtype = np.dtype(metadata[ome_tiff_writer.DTYPE_KEY])
                if os.path.exists(output_path):
                    os.remove(output_path)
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
                    raise ValueError("Image dimensions do not match existing OME memmap stack")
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
                raise ValueError("Time point index out of range for OME stack")
            if not (0 <= z_index < shape[1]):
                raise ValueError("Z index out of range for OME stack")
            if not (0 <= channel_index < shape[2]):
                raise ValueError("Channel index out of range for OME stack")

            stack = tifffile.memmap(output_path, dtype=target_dtype, mode="r+")
            if stack.shape != shape:
                stack.shape = shape
            try:
                stack[time_point, z_index, channel_index, :, :] = image_to_store
                stack.flush()
            finally:
                del stack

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
                with tifffile.TiffFile(output_path) as tif:
                    current_xml = tif.ome_metadata
                ome_xml = ome_tiff_writer.augment_ome_xml(current_xml, metadata)
                tifffile.tiffcomment(output_path, ome_xml.encode("utf-8"))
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
            raise ValueError(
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
                # Write HCS plate and well metadata
                self._write_hcs_metadata_if_needed(region_id, fov)
            elif is_6d:
                mode_str = f"non-HCS 6D (fov_count={fov_count})"
            else:
                mode_str = "non-HCS 5D per-FOV"
            self._log.info(f"Initialized zarr writer ({mode_str}): {output_path}")

        writer = self._zarr_writers[writer_key]

        # Write frame
        t = info.time_point or 0
        c = info.configuration_idx
        z = info.z_index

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


class ThrowImmediatelyJobException(RuntimeError):
    pass


class ThrowImmediatelyJob(Job):
    def run(self) -> bool:
        raise ThrowImmediatelyJobException("ThrowImmediatelyJob threw")


class JobRunner(multiprocessing.Process):
    MAIN_PROCESS_GONE_GRACE_S = 5.0  # well above _input_timeout, after which an idle run() notices by itself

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
        self._ready_event: multiprocessing.Event = multiprocessing.Event()  # Signals subprocess is ready
        # Track jobs in flight (dispatched but not yet completed)
        self._pending_count = multiprocessing.Value("i", 0)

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
        return True

    def output_queue(self) -> multiprocessing.Queue:
        return self._output_queue

    def has_pending(self):
        return self.pending_count() > 0

    def pending_count(self) -> int:
        """Number of dispatched jobs the subprocess has not completed yet.

        Returns 0 after shutdown() has released the shared counter.
        """
        pending_count = self._pending_count
        if pending_count is None:
            return 0
        with pending_count.get_lock():
            return pending_count.value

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

        while not self._shutdown_event.is_set() and not self._main_process_gone:
            job = None
            try:
                t_wait_start = time.perf_counter()
                job = self._input_queue.get(timeout=self._input_timeout)
                self._running_job = True
                t_got_job = time.perf_counter()

                # None is a shutdown sentinel - skip processing and check shutdown flag
                if job is None:
                    continue

                self._log.info(f"Running job {job.job_id} (waited {(t_got_job - t_wait_start)*1000:.1f}ms in queue)...")

                # Set operation context for memory tracking
                set_worker_operation(job.__class__.__name__)

                t_run_start = time.perf_counter()
                result = job.run()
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
            except queue.Empty:
                pass
            except Exception as e:
                if job:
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


@dataclass
class DrainResult:
    """Outcome of drain_runners(): which pending jobs had to be abandoned, and why."""

    # job class name -> number of pending jobs abandoned for that runner
    abandoned: Dict[str, int] = field(default_factory=dict)
    # job class names whose runner subprocess was found dead
    dead: List[str] = field(default_factory=list)

    @property
    def total_abandoned(self) -> int:
        return sum(self.abandoned.values())


def find_dead_runners(
    runners: Sequence[Tuple[type, Optional[JobRunner]]],
) -> List[Tuple[type, JobRunner]]:
    """Return runners that have pending jobs but whose subprocess is no longer alive.

    Pending jobs on a dead runner can never complete: the pending/backpressure
    counters are only decremented by the subprocess, so a dead runner presents as a
    permanently-full job queue to the acquisition loop.
    """
    return [
        (job_class, runner)
        for job_class, runner in runners
        if runner is not None and runner.pending_count() > 0 and not runner.is_alive()
    ]


def drain_runners(
    runners: Sequence[Tuple[type, Optional[JobRunner]]],
    stall_timeout_s: float = 10.0,
    poll_fn: Optional[Callable[[], None]] = None,
    poll_interval_s: float = 0.1,
) -> DrainResult:
    """Wait for all pending jobs on the given runners to complete.

    The deadline is progress-based: every completed job resets the stall clock, so a
    full-but-steadily-draining queue gets as long as it needs. Pending jobs are
    abandoned only when nothing completes for stall_timeout_s (the stalled runner is
    killed so later shutdown cannot hang on it), or immediately when a runner
    subprocess has died.

    Args:
        runners: (job_class, runner) pairs; None runners are skipped.
        stall_timeout_s: max time with zero completed jobs before giving up.
        poll_fn: optional callback invoked every poll iteration (e.g. to drain
            result queues while waiting).
        poll_interval_s: sleep between polls.
    """
    result = DrainResult()
    waiting = [(job_class, runner) for job_class, runner in runners if runner is not None]
    stall_deadline = time.monotonic() + stall_timeout_s
    last_total = None

    while True:
        if poll_fn is not None:
            poll_fn()

        still_waiting = []
        total = 0
        for job_class, runner in waiting:
            pending = runner.pending_count()
            if pending == 0:
                continue
            if not runner.is_alive():
                # Nothing can complete these jobs anymore - abandon immediately.
                result.abandoned[job_class.__name__] = pending
                result.dead.append(job_class.__name__)
                continue
            still_waiting.append((job_class, runner))
            total += pending
        waiting = still_waiting

        if total == 0:
            return result

        if last_total is None or total < last_total:
            # Progress since the last look: reset the stall clock.
            stall_deadline = time.monotonic() + stall_timeout_s
            last_total = total
        elif time.monotonic() > stall_deadline:
            for job_class, runner in waiting:
                pending = runner.pending_count()
                if pending > 0:
                    result.abandoned[job_class.__name__] = pending
                    runner.kill()
            return result

        time.sleep(poll_interval_s)
