import atexit
import math
import threading
import time
import weakref
from concurrent.futures import Future
from dataclasses import dataclass, field
from typing import List, Tuple, Dict, Optional, Callable, TYPE_CHECKING

from control.core.job_processing import CaptureInfo
from control.core.scan_coordinates import ScanCoordinates
from control.models import AcquisitionChannel
from squid.abc import CameraFrame

if TYPE_CHECKING:
    from control.slack_notifier import TimepointStats, AcquisitionStats


@dataclass
class ScanPositionInformation:
    scan_region_coords_mm: List[List[float]]
    scan_region_names: List[str]
    scan_region_fov_coords_mm: Dict[str, List[Tuple[float, float, float]]]

    @staticmethod
    def from_scan_coordinates(scan_coordinates: ScanCoordinates):
        return ScanPositionInformation(
            scan_region_coords_mm=list(scan_coordinates.region_centers.values()),
            scan_region_names=list(scan_coordinates.region_centers.keys()),
            # Copy the inner lists too: the controller's focus-map branch rewrites
            # FOV entries in place, and sharing them would leak interpolated z into
            # the GUI's ScanCoordinates (and crash a later Save Coordinates).
            scan_region_fov_coords_mm={
                region_id: list(coords) for region_id, coords in scan_coordinates.region_fov_coordinates.items()
            },
        )


@dataclass
class AcquisitionParameters:
    experiment_ID: Optional[str]
    base_path: Optional[str]
    selected_configurations: List[AcquisitionChannel]
    acquisition_start_time: float
    scan_position_information: ScanPositionInformation

    # NOTE(imo): I'm pretty sure NX and NY are broken?  They are not used in MPW anywhere.
    NX: int
    deltaX: float
    NY: int
    deltaY: float

    NZ: int
    deltaZ: float
    Nt: int
    deltat: float

    do_autofocus: bool
    do_reflection_autofocus: bool

    use_piezo: bool
    display_resolution_scaling: float

    z_stacking_config: str
    z_range: Tuple[float, float]
    # Set Z-range on a piezo z-stack: (min, max) piezo positions in µm. The stepper holds at z_range.
    piezo_z_range_um: Optional[Tuple[float, float]] = None

    apply_channel_offset: bool = True
    skip_saving: bool = False

    # "CHANNEL FIRST" (all channels at each z level) or "Z FIRST" (full z stack per channel)
    z_stack_order: str = "CHANNEL FIRST"
    # Z First only: run laser AF before each later channel's stack (opt-in; the first channel keeps the per-FOV AF).
    laser_af_per_stack: bool = False

    # Plate dimensions (only used when xy_mode is plate-based, e.g. "Select Wells").
    plate_num_rows: int = 8  # For 96-well plate
    plate_num_cols: int = 12  # For 96-well plate
    # (x, y) in mm between neighbouring wells of the plate format, when it is known.
    plate_well_spacing_mm: Optional[Tuple[float, float]] = None

    # XY mode for determining scan type
    xy_mode: str = "Current Position"  # "Current Position", "Select Wells", "Manual", "Load Coordinates"

    # Per-region laser-AF target offsets (µm from the global laser-AF reference plane),
    # keyed by region_id. Empty unless the focus-map + laser-AF combined mode is active,
    # in which case each FOV in a region targets that region's offset instead of 0.
    region_laser_af_offsets: Dict[str, float] = field(default_factory=dict)


def piezo_z_range_problem(
    piezo_z_range_um: Tuple[float, float], nz: int, delta_z_um: float, z_stacking_config: str, travel_um: float
) -> Optional[str]:
    """Why a Set Z-range piezo stack cannot run, or None when every plane is inside the travel [0, travel_um].

    The worker starts the stack at Z-max and steps down by delta_z_um for "FROM TOP", otherwise starts at
    Z-min and steps up: nz planes in all. The widget sets nz = ceil((max - min) / dz) + 1, so the last plane
    can land up to one dz past the far end of the range. "FROM CENTER" is refused: the worker would centre
    the stack on Z-min, half of it below the range. So is a range that is not two numbers with Z-min at or
    below Z-max: a reversed one would pass the travel check while the stack never covers it.
    """
    if z_stacking_config == "FROM CENTER":
        return (
            "A Z-range runs from Z-min up (From Bottom) or from Z-max down (From Top), not From Center: "
            "choose From Bottom, or clear the range."
        )
    z_min_um, z_max_um = piezo_z_range_um
    if not (math.isfinite(z_min_um) and math.isfinite(z_max_um) and z_min_um <= z_max_um):
        return (
            f"The Z-range must run from Z-min up to Z-max, got {z_min_um:.1f} to {z_max_um:.1f} µm: "
            "set the range again."
        )
    span_um = delta_z_um * (nz - 1)
    if z_stacking_config == "FROM TOP":
        first_um, last_um = z_max_um, z_max_um - span_um
    else:
        first_um, last_um = z_min_um, z_min_um + span_um
    low_um, high_um = min(first_um, last_um), max(first_um, last_um)
    if low_um < 0.0:
        return (
            f"The z-stack would reach {low_um:.1f} µm, {-low_um:.1f} µm below the piezo's travel "
            f"(0 to {travel_um:.0f} µm): reduce Nz or dz, or raise Z-min."
        )
    if high_um > travel_um:
        return (
            f"The z-stack would reach {high_um:.1f} µm, {high_um - travel_um:.1f} µm past the piezo's travel "
            f"(0 to {travel_um:.0f} µm): reduce Nz or dz, or lower Z-max."
        )
    return None


@dataclass
class OverallProgressUpdate:
    current_region: int
    total_regions: int

    current_timepoint: int
    total_timepoints: int


@dataclass
class RegionProgressUpdate:
    current_fov: int
    region_fovs: int


@dataclass
class MosaicTileUpdate:
    """Data for unified mosaic/plate view tile update.

    Constructed in MultiPointController._signal_new_image_fn from the
    CameraFrame and CaptureInfo already available there. well_row/well_col
    are derived from CaptureInfo.region_id via parse_well_id; for non-plate
    scans where region_id is not a well ID, they default to 0 and plate mode
    is unavailable anyway.

    well_origin_mm is the (top-left x, top-left y) of the well's bounding box
    in stage coordinates, computed once at acquisition start from the scan
    plan. The widget uses this as a stable per-well anchor so tiles arriving
    in arbitrary scan order always land in non-negative offsets within the
    well slot. ``None`` for non-plate scans (plate mode is disabled then).
    """

    image: "np.ndarray"
    x_mm: float
    y_mm: float
    channel_name: str
    well_id: str = ""
    well_row: int = 0
    well_col: int = 0
    well_origin_mm: Optional[Tuple[float, float]] = None
    z_index: int = 0
    time_point: int = 0
    # Which field of view the frame is a plane of, and where its raw image is saved: what the acquisition's
    # mosaic record keeps with each tile. Left out by callers that only feed the view.
    region: str = ""
    fov: Optional[int] = None
    capture_time: float = 0.0
    save_directory: str = ""
    file_id: str = ""


@dataclass
class PlateViewInit:
    """Data for plate view initialization."""

    num_rows: int
    num_cols: int
    well_slot_shape: Tuple[int, int]  # (height, width) in mosaic pixels, at the target pixel size
    fov_grid_shape: Tuple[int, int]
    well_ids: List[str]  # wells scanned this acquisition; used to detect coverage changes
    # (height, width) in mm of the largest well's scan, tiles included. The widget sizes the slots from
    # this at its own pixel size and adds a margin; ``well_slot_shape`` is used when it is not given.
    well_slot_size_mm: Optional[Tuple[float, float]] = None
    # Well id -> (x, y) in mm of the top-left corner of the well's scan, when known before the first tile.
    well_origins_mm: Optional[Dict[str, Tuple[float, float]]] = None
    # (x, y) in mm between neighbouring wells: tells this plate from another with as many rows and columns.
    well_spacing_mm: Optional[Tuple[float, float]] = None


@dataclass(frozen=True)
class SavingHeld:
    """The acquisition waits for a save that does not go through (signal_saving_held). The save is made again
    every few seconds by its job runner, and the acquisition goes on by itself when it succeeds."""

    # "failing": the save keeps failing (a full disk, a drive that is gone).
    # "no_progress": the save has not returned (a drive that hangs).
    reason: str
    since: float  # time.time() of the first failed attempt, or of the start of the save that does not return
    error: str  # the last failed attempt, in one line
    path: str  # the folder being saved to
    images_waiting: int  # taken and not saved yet: they are in memory
    where: str  # where the acquisition waits, to complete "The acquisition waits ..."


def saving_held_cause(held: SavingHeld) -> str:
    """Why the save does not go through, in plain words, for the common cases."""
    error = held.error.lower()
    if held.reason == "no_progress":
        return "a save has not returned (the drive may not be answering)"
    if "no space left" in error or "errno 28" in error or "not enough space" in error or "disk full" in error:
        return "the disk is full"
    if "quota" in error:
        return "the disk quota is used up"
    if error.startswith(("filenotfounderror", "destinationmissing", "notadirectoryerror")) or "not_found" in error:
        return "the folder or drive is not there"
    if error.startswith("permissionerror") or "permission_denied" in error or "read-only" in error:
        return "writing is not permitted (read-only, or the file is open in another program)"
    return "saving fails"


def format_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds} s"
    if seconds < 3600:
        return f"{seconds // 60} min {seconds % 60:02d} s"
    return f"{seconds // 3600} h {seconds % 3600 // 60:02d} min"


def saving_held_message(held: SavingHeld, now: Optional[float] = None) -> str:
    """What the user is told while the acquisition waits for a save."""
    now = time.time() if now is None else now
    since = time.strftime("%H:%M", time.localtime(held.since))
    images = "1 image is" if held.images_waiting == 1 else f"{held.images_waiting} images are"
    lines = [
        (
            f"Squid cannot save to {held.path}: {saving_held_cause(held)}."
            if held.path
            else f"Squid cannot save: {saving_held_cause(held)}."
        ),
        f"Waiting since {since} ({format_duration(now - held.since)}). {images} in memory, not saved yet.",
        f"The acquisition waits {held.where}. Squid keeps trying to save and goes on by itself when it can.",
    ]
    if held.error:
        lines.append(held.error)
    return "\n".join(lines)


@dataclass
class MultiPointControllerFunctions:
    signal_acquisition_start: Callable[[AcquisitionParameters], None]
    signal_acquisition_finished: Callable[[], None]
    signal_new_image: Callable[[CameraFrame, CaptureInfo], None]
    signal_current_configuration: Callable[[AcquisitionChannel], None]
    signal_current_fov: Callable[[float, float], None]
    signal_overall_progress: Callable[[OverallProgressUpdate], None]
    signal_region_progress: Callable[[RegionProgressUpdate], None]
    # Optional plate-layout callback (used by the unified mosaic widget for Plate Mode).
    # Default no-op lambda avoids None checks at every call site. Unlike mutable defaults
    # (lists/dicts), lambdas are safe as defaults since they're not modified.
    signal_plate_view_init: Callable[[PlateViewInit], None] = lambda *a, **kw: None
    # A run passed its start checks and is about to stop live and prepare the hardware. Sent from the
    # caller's thread (the TCP server's, for a TCP run); every start that then fails sends
    # signal_acquisition_finished, so a lock taken on this always comes off.
    signal_acquisition_preparing: Callable[[], None] = lambda *a, **kw: None
    signal_timepoint_finished: Callable[[int], None] = lambda *a, **kw: None
    # A folder's .done can make another program upload the folder and take it away. So it is written only when
    # the folder's images are saved: ``images_saved`` is a concurrent.futures.Future that is done then (the
    # save jobs run behind the acquisition, in other processes), with False when some of them never will be: the
    # folder then gets no .done. Whoever has something more to put into the
    # folder (the mosaic record's copy) answers True here and writes the .done itself, when that is in and
    # ``images_saved`` is done (control.core.mosaic_record.DoneFile); on any other answer the acquisition
    # writes it when ``images_saved`` is done.
    # take_timepoint_done_file(time_point, folder, images_saved) is called just before
    # signal_timepoint_finished, take_acquisition_done_file(folder, images_saved) when the acquisition is over,
    # before signal_acquisition_finished.
    take_timepoint_done_file: Callable[[int, str, Future], bool] = lambda *a, **kw: False
    take_acquisition_done_file: Callable[[str, Future], bool] = lambda *a, **kw: False
    # Optional Slack notification callbacks (allows main thread to capture screenshot and maintain ordering)
    signal_slack_timepoint_notification: Callable[["TimepointStats"], None] = lambda *a, **kw: None
    signal_slack_acquisition_finished: Callable[["AcquisitionStats"], None] = lambda *a, **kw: None
    # Zarr frame written callback - called when subprocess completes writing a frame
    # Args: (fov, time_point, z_index, channel_name, region_idx)
    signal_zarr_frame_written: Callable[[int, int, int, str, int], None] = lambda *a, **kw: None
    # Laser engine readiness gate — fired by MultiPointWorker around per-timepoint blocking waits.
    # The waiting callback receives the list of channel keys it's waiting on (e.g. ["470", "55x"]).
    signal_laser_engine_waiting: Callable[[List[str]], None] = lambda *a, **kw: None
    signal_laser_engine_ready: Callable[[], None] = lambda *a, **kw: None
    # The acquisition waits for a save that does not go through. signal_saving_held comes when the wait begins
    # and again whenever what there is to tell changes (the error, the number of images waiting);
    # signal_saving_resumed(seconds_waited) when the wait is over, because saving works again or because the
    # acquisition was stopped.
    signal_saving_held: Callable[[SavingHeld], None] = lambda *a, **kw: None
    signal_saving_resumed: Callable[[float], None] = lambda *a, **kw: None


def done_future(value=True) -> Future:
    """A future that is done already."""
    future: Future = Future()
    future.set_result(value)
    return future


# The .done files that wait for their images (write_done_file_when): future -> an event set once its .done is
# written, or is not to be. Weak: with a future that nobody can complete any more goes its wait.
_done_files_to_come: "weakref.WeakKeyDictionary[Future, List[threading.Event]]" = weakref.WeakKeyDictionary()
_done_files_lock = threading.Lock()


def wait_for_done_files(timeout: float) -> bool:
    """Wait until the .done files that :func:`write_done_file_when` still has to write are written. They are
    written on daemon threads, which end with the program: whoever ends it waits here first. False when some
    were not written in ``timeout`` seconds."""
    with _done_files_lock:
        waiting = [event for events in _done_files_to_come.values() for event in events]
    deadline = time.monotonic() + timeout
    return all([event.wait(max(0.0, deadline - time.monotonic())) for event in waiting])


# For a script that ends without closing its controller. (Squid leaves through os._exit, past this:
# MultiPointController.close waits.) The job runners have 10 s to finish after an acquisition.
atexit.register(wait_for_done_files, 15.0)


def write_done_file_when(images_saved: Future, folder: str, log=None) -> None:
    """Write ``folder``'s .done when ``images_saved`` is done: now, on this thread, when it is already (a
    failure is then the caller's, as it always was); otherwise on the thread that completes the future. Not
    at all when it is done with False: images are missing from the folder."""
    from control import utils

    def write_if_complete() -> None:
        if isinstance(images_saved, Future) and images_saved.result() is False:
            if log is not None:
                log.error(
                    f"No .done is written in {folder}: not all of its images were saved. A program that waits for "
                    "the .done leaves this folder where it is; add an empty .done to have it taken."
                )
            return
        utils.create_done_file(folder)

    if not isinstance(images_saved, Future) or images_saved.done():
        write_if_complete()
        return

    settled = threading.Event()
    with _done_files_lock:
        _done_files_to_come.setdefault(images_saved, []).append(settled)

    def write(_future) -> None:
        try:
            write_if_complete()
        except FileNotFoundError:
            if log is not None:
                log.info(f"No .done written in {folder}: the folder is gone.")
        except Exception:
            if log is not None:
                log.exception(f"Could not write .done in {folder}")
        finally:
            settled.set()

    images_saved.add_done_callback(write)
