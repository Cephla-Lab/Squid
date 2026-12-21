import collections
import enum
import errno
import inspect
import pathlib
import re
import sys
import shutil
import statistics
import time
import threading
import uuid

import cv2
import git
from numpy import square, mean
import numpy as np
from scipy.ndimage import label, gaussian_filter
from scipy import signal
from skimage.registration import phase_cross_correlation
import os
from typing import Optional, Tuple, List, Callable

from control._def import (
    LASER_AF_Y_WINDOW,
    LASER_AF_X_WINDOW,
    LASER_AF_MIN_PEAK_WIDTH,
    LASER_AF_MIN_PEAK_DISTANCE,
    LASER_AF_MIN_PEAK_PROMINENCE,
    LASER_AF_SPOT_SPACING,
    LASER_AF_CC_THRESHOLD,
    LASER_AF_CC_MIN_AREA,
    LASER_AF_CC_MAX_AREA,
    LASER_AF_CC_ROW_TOLERANCE,
    LASER_AF_CC_MAX_ASPECT_RATIO,
    SpotDetectionMode,
    SpotDetector,
    FocusMeasureOperator,
)
import control._def
import squid.logging

_log = squid.logging.get_logger("control.utils")


def to_grayscale(image: np.ndarray) -> np.ndarray:
    return cv2.cvtColor(image, cv2.COLOR_RGB2GRAY) if image.ndim == 3 else image


def measure_translation_px(reference: np.ndarray, live: np.ndarray) -> Tuple[float, float]:
    """Displacement (dx, dy), in pixels of ``live``, of its content relative to ``reference``.

    ``reference`` is resampled to ``live``'s shape, so a reference acquired at a different binning works too.
    """
    reference = to_grayscale(reference)
    live = to_grayscale(live)
    if reference.shape != live.shape:
        height, width = live.shape
        reference = cv2.resize(reference, (width, height), interpolation=cv2.INTER_AREA)
    # skimage returns the (row, col) shift that registers ``live`` onto ``reference``
    shift_rows, shift_cols = phase_cross_correlation(reference, live)[0]
    return (-float(shift_cols), -float(shift_rows))


def image_delta_to_stage_delta_mm(delta_x_px: float, delta_y_px: float, pixel_size_um: float) -> Tuple[float, float]:
    """Stage move that shifts the displayed image content by (-delta_x_px, -delta_y_px).

    Used both to center a clicked point and to undo a measured displacement.
    """
    pixel_sign_y = 1 if control._def.INVERTED_OBJECTIVE else -1
    return (pixel_size_um * delta_x_px / 1000.0, pixel_sign_y * pixel_size_um * delta_y_px / 1000.0)


def crop_image(image, crop_width, crop_height):
    image_height = image.shape[0]
    image_width = image.shape[1]
    if crop_width is None:
        crop_width = image_width
    if crop_height is None:
        crop_height = image_height
    roi_left = int(max(image_width / 2 - crop_width / 2, 0))
    roi_right = int(min(image_width / 2 + crop_width / 2, image_width))
    roi_top = int(max(image_height / 2 - crop_height / 2, 0))
    roi_bottom = int(min(image_height / 2 + crop_height / 2, image_height))
    image_cropped = image[roi_top:roi_bottom, roi_left:roi_right]
    return image_cropped


def calculate_focus_measure(image, method=FocusMeasureOperator.LAPE):
    image = to_grayscale(image)
    if method == FocusMeasureOperator.LAPE:
        # float, not CV_16S: squaring an int16 Laplacian wraps around, which makes sharp 8-bit images score low
        lap = cv2.Laplacian(image, cv2.CV_32F)
        focus_measure = mean(square(lap, dtype=np.float64))
    elif method == FocusMeasureOperator.GLVA:
        focus_measure = np.std(image, axis=None)  # GLVA
    elif method == FocusMeasureOperator.TENENGRAD:
        sobelx = cv2.Sobel(image, cv2.CV_64F, 1, 0, ksize=3)
        sobely = cv2.Sobel(image, cv2.CV_64F, 0, 1, ksize=3)
        focus_measure = np.sum(cv2.magnitude(sobelx, sobely))
    else:
        raise ValueError(f"Invalid focus measure operator: {method}")
    return focus_measure


def unsigned_to_signed(unsigned_array, N):
    signed = 0
    for i in range(N):
        signed = signed + int(unsigned_array[i]) * (256 ** (N - 1 - i))
    signed = signed - (256**N) / 2
    return signed


class FlipVariant(enum.Enum):
    # The mixed case is a historical artifact.
    VERTICAL = "Vertical"
    HORIZONTAL = "Horizontal"
    BOTH = "Both"


def rotate_and_flip_image(image, rotate_image_angle: float, flip_image: Optional[FlipVariant]):
    """Returns a new C-contiguous array, never a view of `image` (callers may pass a view of driver memory).

    Flips are taken as views and materialized by a single copy at the end, so a flip costs one pass over the
    frame instead of a copy plus a flip (about 5 ms instead of 14 ms for a 3200x3200 16-bit frame).
    """
    ret_image = image
    if rotate_image_angle and rotate_image_angle != 0:
        """
        # ROTATE_90_CLOCKWISE
        # ROTATE_90_COUNTERCLOCKWISE
        """
        if rotate_image_angle == 90:
            ret_image = cv2.rotate(ret_image, cv2.ROTATE_90_CLOCKWISE)
        elif rotate_image_angle == -90:
            ret_image = cv2.rotate(ret_image, cv2.ROTATE_90_COUNTERCLOCKWISE)
        elif rotate_image_angle == 180:
            ret_image = cv2.rotate(ret_image, cv2.ROTATE_180)
        else:
            raise ValueError(f"Unhandled rotation: {rotate_image_angle}")

    if flip_image is not None:
        if flip_image == FlipVariant.VERTICAL:
            ret_image = ret_image[::-1]
        elif flip_image == FlipVariant.HORIZONTAL:
            ret_image = ret_image[:, ::-1]
        elif flip_image == FlipVariant.BOTH:
            ret_image = ret_image[::-1, ::-1]

    if np.may_share_memory(ret_image, image) or not ret_image.flags.c_contiguous:
        ret_image = ret_image.copy(order="C")
    return ret_image


def generate_dpc(im_left, im_right):
    # Normalize the images
    im_left = im_left.astype(float) / 255
    im_right = im_right.astype(float) / 255
    # differential phase contrast calculation
    im_dpc = 0.5 + np.divide(im_left - im_right, im_left + im_right)
    # take care of errors
    im_dpc[im_dpc < 0] = 0
    im_dpc[im_dpc > 1] = 1
    im_dpc[np.isnan(im_dpc)] = 0

    im_dpc = (im_dpc * 255).astype(np.uint8)

    return im_dpc


def colorize_mask(mask):
    # Label the detected objects
    labeled_mask, ___ = label(mask)
    # Color them
    colored_mask = np.array((labeled_mask * 83) % 255, dtype=np.uint8)
    colored_mask = cv2.applyColorMap(colored_mask, cv2.COLORMAP_HSV)
    # make sure background is black
    colored_mask[labeled_mask == 0] = 0
    return colored_mask


def colorize_mask_get_counts(mask):
    # Label the detected objects
    labeled_mask, no_cells = label(mask)
    # Color them
    colored_mask = np.array((labeled_mask * 83) % 255, dtype=np.uint8)
    colored_mask = cv2.applyColorMap(colored_mask, cv2.COLORMAP_HSV)
    # make sure background is black
    colored_mask[labeled_mask == 0] = 0
    return colored_mask, no_cells


def overlay_mask_dpc(color_mask, im_dpc):
    # Overlay the colored mask and DPC image
    # make DPC 3-channel
    im_dpc = np.stack([im_dpc] * 3, axis=2)
    return (0.75 * im_dpc + 0.25 * color_mask).astype(np.uint8)


def centerCrop(image, crop_sz):
    center = image.shape
    x = int(center[1] / 2 - crop_sz / 2)
    y = int(center[0] / 2 - crop_sz / 2)
    cropped = image[y : y + crop_sz, x : x + crop_sz]

    return cropped


def interpolate_plane(triple1, triple2, triple3, point):
    """
    Given 3 triples triple1-3 of coordinates (x,y,z)
    and a pair of coordinates (x,y), linearly interpolates
    the z-value at (x,y).
    """
    # Unpack points
    x1, y1, z1 = triple1
    x2, y2, z2 = triple2
    x3, y3, z3 = triple3

    x, y = point
    # Calculate barycentric coordinates
    detT = (y2 - y3) * (x1 - x3) + (x3 - x2) * (y1 - y3)
    if detT == 0:
        raise ValueError("Your 3 x-y coordinates are linear")
    alpha = ((y2 - y3) * (x - x3) + (x3 - x2) * (y - y3)) / detT
    beta = ((y3 - y1) * (x - x3) + (x1 - x3) * (y - y3)) / detT
    gamma = 1 - alpha - beta

    # Interpolate z-coordinate
    z = alpha * z1 + beta * z2 + gamma * z3

    return z


def create_done_file(path):
    with open(os.path.join(path, ".done"), "w") as file:
        pass  # This creates an empty file


def ensure_directory_exists(raw_string_path: str):
    path: pathlib.Path = pathlib.Path(raw_string_path)
    _log.debug(f"Making sure directory '{path}' exists.")
    path.mkdir(parents=True, exist_ok=True)


def update_ini_text(text: str, updates: dict, comment: str):
    """Set `updates` (key -> value) in the [GENERAL] section of an ini file's text, keeping every other line,
    comment and the file's line endings. An existing key is replaced in place; missing keys are appended to
    the end of [GENERAL] under `comment`. Returns (new_text, {key: (old_or_None, new)}).

    Sections and keys are found the way ConfigParser finds them (which is how Squid reads the file back): the
    section name is case-sensitive and may be followed by text (``[GENERAL] # note``), and a key may use ``=`` or
    ``:``. Matching more loosely would edit a line Squid then ignores, or add a duplicate key it refuses to load."""
    from configparser import ConfigParser

    nl = "\r\n" if "\r\n" in text else "\n"
    lines = text.replace("\r\n", "\n").split("\n")

    def section_of(line):
        mo = ConfigParser.SECTCRE.match(line.strip())
        return mo.group("header") if mo else None

    start = next((i for i, l in enumerate(lines) if section_of(l) == "GENERAL"), None)
    if start is None:
        raise ValueError("no [GENERAL] section in the ini")
    end = next((i for i in range(start + 1, len(lines)) if section_of(lines[i]) is not None), len(lines))
    options = {}  # lower-cased key -> (line index, old value), first occurrence wins
    for i in range(start + 1, end):
        if lines[i].lstrip().startswith(("#", ";")):
            continue
        mo = re.match(r"\s*(?P<key>.*?)\s*[=:]\s*(?P<value>.*)$", lines[i])
        if mo:
            options.setdefault(mo.group("key").lower(), (i, mo.group("value").strip()))
    changes, missing = {}, []
    for key, value in updates.items():
        if key.lower() in options:
            hit, old = options[key.lower()]
            indent = lines[hit][
                : len(lines[hit]) - len(lines[hit].lstrip())
            ]  # an indent change can make it a continuation
            lines[hit] = f"{indent}{key} = {value}"
            changes[key] = (old, str(value))
        else:
            missing.append(key)
            changes[key] = (None, str(value))
    if missing:
        insert_at = end
        while insert_at > start + 1 and lines[insert_at - 1].strip() == "":
            insert_at -= 1
        block = [f"# {comment}"] + [f"{k} = {updates[k]}" for k in missing]
        lines[insert_at:insert_at] = block
    return nl.join(lines), changes


def write_ini_atomically(config, path: str):
    """Write a ConfigParser (or ready-made ini text) to path so that a failed write (a full disk, say) leaves the file as it was, rather than
    emptied or cut off: the text goes to a temp file next to it, which then replaces it. Squid reads the machine ini
    at start-up, so a half-written one stops it starting. A read-only file still raises PermissionError, as writing
    it in place did (replacing it would succeed on Linux)."""
    path = os.path.realpath(path)  # an ini reached through a symlink keeps the link
    if os.path.exists(path) and not os.access(path, os.W_OK):
        raise PermissionError(errno.EACCES, "Permission denied", path)
    # A temp file of this save's own: a shared ini may be saved from another user or host at the same time. "x"
    # creates it or fails, so this save never writes to, publishes or deletes another one's. (tempfile.mkstemp would
    # make a new ini readable by its owner only; this gets the usual permissions.)
    tmp_path = f"{path}.{uuid.uuid4().hex}.tmp"
    f = open(tmp_path, "x")
    try:
        with f:
            if os.path.exists(path):  # before the fsync below, so it covers these too
                _give_the_access_of(path, tmp_path)
            if isinstance(config, str):
                f.write(config)
            else:
                config.write(f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    # The new name itself only survives a power cut once its directory is synced (POSIX). The ini is replaced by now,
    # so a failure here isn't reported as a failed save.
    if hasattr(os, "O_DIRECTORY"):
        try:
            dir_fd = os.open(os.path.dirname(path), os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass


def save_general_ini_values(ini_path: Optional[str], updates: dict, comment: str) -> bool:
    """Set `updates` (key -> value) in [GENERAL] of the ini at ini_path, keeping every other line and comment, and
    write it with write_ini_atomically (the ini is either untouched or fully replaced; a read-only ini is refused).
    A missing [GENERAL] is added. False, with the ini untouched, if there is no ini, it cannot be read or written, or the
    edited text would not read back as the old settings plus `updates` (values continued on indented lines can do that).
    """
    if not ini_path:
        return False
    from configparser import ConfigParser, Error as ConfigParserError

    try:
        if not pathlib.Path(ini_path).is_file():
            return False
        text = pathlib.Path(ini_path).read_text(encoding="utf-8")
        parser = ConfigParser()
        parser.read_string(text)  # refuse an ini Squid could not read back
        if not parser.has_section("GENERAL"):
            text = text + ("" if text.endswith("\n") or not text else "\n") + "\n[GENERAL]\n"
        new_text, _ = update_ini_text(text, updates, comment)
        new_parser = ConfigParser()
        new_parser.read_string(new_text)
        expected = {section: dict(parser.items(section, raw=True)) for section in parser.sections()}
        expected.setdefault("GENERAL", dict(parser.defaults())).update({k.lower(): str(v) for k, v in updates.items()})
        if {section: dict(new_parser.items(section, raw=True)) for section in new_parser.sections()} != expected:
            return False
        write_ini_atomically(new_text, ini_path)
        return True
    except (OSError, UnicodeDecodeError, ConfigParserError, ValueError):
        return False


def _give_the_access_of(path: str, new_path: str):
    """Give new_path the group and permission bits of path, so a shared ini stays as usable to its other users as
    writing it in place left it. The group goes only where this user may set it (a member of that group); otherwise
    the file keeps this user's group, as any new file would."""
    if hasattr(os, "chown"):  # POSIX
        try:
            os.chown(new_path, -1, os.stat(path).st_gid)
        except OSError:
            pass
    shutil.copymode(path, new_path)  # after chown, which may clear setuid/setgid bits


def serialize_for_yaml(obj):
    """Recursively convert objects into YAML/JSON-safe Python primitives.

    Handles Enum (→ .value), numpy scalars/arrays, dataclasses, Pydantic
    models, and the usual container types. Sets and frozensets become sorted
    lists. Returns the input unchanged for already-primitive types.
    """
    import dataclasses
    from enum import Enum

    import numpy as np

    if obj is None:
        return None
    if isinstance(obj, Enum):
        return obj.value
    if isinstance(obj, np.ndarray):
        return [serialize_for_yaml(item) for item in obj.tolist()]
    if isinstance(obj, np.generic):
        return obj.item()
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {k: serialize_for_yaml(v) for k, v in dataclasses.asdict(obj).items()}
    if hasattr(obj, "model_dump"):
        return serialize_for_yaml(obj.model_dump())
    if isinstance(obj, dict):
        return {str(k): serialize_for_yaml(v) for k, v in obj.items()}
    if isinstance(obj, (set, frozenset)):
        return sorted(serialize_for_yaml(item) for item in obj)
    if isinstance(obj, (list, tuple)):
        return [serialize_for_yaml(item) for item in obj]
    return obj


def find_spot_location(
    image: np.ndarray,
    mode: SpotDetectionMode = SpotDetectionMode.SINGLE,
    params: Optional[dict] = None,
    filter_sigma: Optional[float] = None,
    debug_plot: bool = False,
    detector: SpotDetector = SpotDetector.LINE_PROFILE,
) -> Optional[Tuple[float, float]]:
    """Find the location of a spot in an image.

    Args:
        image: Input grayscale image as numpy array
        mode: Which spot to detect when multiple spots are present
        params: Dictionary of parameters of the detector. If None, default parameters will be used.
            Of the line-profile detector:
            - y_window (int): Half-height of y-axis crop (default: 96)
            - x_window (int): Half-width of centroid window (default: 20)
            - min_peak_width (int): Minimum width of peaks (default: 10)
            - min_peak_distance (int): Minimum distance between peaks (default: 10)
            - min_peak_prominence (float): Minimum peak prominence, on the normalized 0-1 profile (default: 0.2)
            - intensity_threshold (float): Threshold for intensity filtering (default: 0.1)
            - spot_spacing (int): Expected spacing between spots for multi-spot modes (default: 100)
            Of the connected-components detector:
            - threshold (float): A pixel brighter than this belongs to a region (default: 8)
            - min_area (int): Minimum area of a region in pixels (default: 5)
            - max_area (int): Maximum area of a region in pixels (default: 20000)
            - row_tolerance (float): Maximum distance of a region's centre from the centre row of the image, in
              pixels, or None for a spot on any row (default: 50)
            - max_aspect_ratio (float): Maximum of the longer side of a region's bounding box over the shorter
              (default: 2.5)
        filter_sigma: Sigma of a Gaussian filter applied before detection, or None or 0 for no filter
        debug_plot: If True, show debug plots
        detector: How the spots are found

    Returns:
        Optional[Tuple[float, float]]: (x,y) coordinates of selected spot, or None if detection fails

    Raises:
        ValueError: If image is invalid, params has an unsupported key, or mode is incompatible with detected spots
    """
    # Input validation
    if image is None or not isinstance(image, np.ndarray) or image.size == 0:
        raise ValueError("Invalid input image")

    find_spot, default_params, filter_frame = _SPOT_DETECTORS[detector]
    p = dict(default_params)
    if params is not None:
        # A misspelled key would otherwise be ignored and its default used instead.
        unknown_keys = set(params) - set(p)
        if unknown_keys:
            raise ValueError(f"Unknown spot detection parameters: {sorted(unknown_keys)}")
        p.update(params)

    try:
        # Apply Gaussian filter if requested
        if filter_sigma is not None and filter_sigma > 0:
            image = filter_frame(image, filter_sigma)

        return find_spot(image, mode, p, debug_plot)

    except (ValueError, NotImplementedError) as e:
        raise e
    except Exception:
        # TODO: this should not be a blank Exception catch, we should jsut return None above if we have a valid "no spots"
        # case, and let exceptions raise otherwise.
        _log.exception(f"Error in spot detection")
        return None


def _pick_spot(spots_left_to_right, mode: SpotDetectionMode):
    """The one of the spots, ordered from left to right, that the mode picks. There is at least one."""
    count = len(spots_left_to_right)
    if mode == SpotDetectionMode.SINGLE:
        if count > 1:
            raise ValueError(f"Found {count} spots but expected a single spot")
        return spots_left_to_right[0]
    if mode == SpotDetectionMode.MULTI_LEFT:
        return spots_left_to_right[0]
    if mode == SpotDetectionMode.MULTI_RIGHT:
        return spots_left_to_right[-1]
    if mode == SpotDetectionMode.MULTI_SECOND_RIGHT:
        if count < 2:
            raise ValueError(f"Found {count} spot but expected at least two")
        return spots_left_to_right[-2]
    raise ValueError(f"Unknown spot detection mode: {mode}")


def _find_spot_by_line_profile(
    image: np.ndarray, mode: SpotDetectionMode, p: dict, debug_plot: bool
) -> Tuple[float, float]:
    """Sum the image along y, take the peaks of the profile along x, and return the centroid around the picked one."""
    # Get the y position of the spots
    y_intensity_profile = np.sum(image, axis=1)
    if np.all(y_intensity_profile == 0):
        raise ValueError("No spots detected in image")

    peak_y = np.argmax(y_intensity_profile)

    # Validate peak_y location
    if peak_y < p["y_window"] or peak_y > image.shape[0] - p["y_window"]:
        raise ValueError("Spot too close to image edge")

    # Crop along the y axis
    cropped_image = image[peak_y - p["y_window"] : peak_y + p["y_window"], :]

    # Get signal along x
    x_intensity_profile = np.sum(cropped_image, axis=0)

    # Normalize intensity profile
    x_intensity_profile = x_intensity_profile - np.min(x_intensity_profile)
    x_intensity_profile = x_intensity_profile / np.max(x_intensity_profile)

    # Find all peaks
    peaks = signal.find_peaks(
        x_intensity_profile,
        width=p["min_peak_width"],
        distance=p["min_peak_distance"],
        prominence=p["min_peak_prominence"],
    )
    peak_locations = peaks[0]
    peak_properties = peaks[1]

    if len(peak_locations) == 0:
        raise ValueError("No peaks detected")

    peak_x = _pick_spot(peak_locations, mode)

    if debug_plot:
        import matplotlib.pyplot as plt

        fig, (ax1, ax2, ax3) = plt.subplots(3, 1, figsize=(10, 8))

        # Plot original image
        ax1.imshow(image, cmap="gray")
        ax1.axhline(y=peak_y, color="r", linestyle="--", label="Peak Y")
        ax1.axhline(y=peak_y - p["y_window"], color="g", linestyle="--", label="Crop Window")
        ax1.axhline(y=peak_y + p["y_window"], color="g", linestyle="--")
        ax1.legend()
        ax1.set_title("Original Image with Y-crop Lines")

        # Plot Y intensity profile
        ax2.plot(y_intensity_profile)
        ax2.axvline(x=peak_y, color="r", linestyle="--", label="Peak Y")
        ax2.axvline(x=peak_y - p["y_window"], color="g", linestyle="--", label="Crop Window")
        ax2.axvline(x=peak_y + p["y_window"], color="g", linestyle="--")
        ax2.legend()
        ax2.set_title("Y Intensity Profile")

        # Plot X intensity profile and detected peaks
        ax3.plot(x_intensity_profile, label="Intensity Profile")
        ax3.plot(peak_locations, x_intensity_profile[peak_locations], "x", color="r", label="All Peaks")

        # Plot prominence for all peaks
        for peak_idx, prominence in zip(peak_locations, peak_properties["prominences"]):
            ax3.vlines(
                x=peak_idx,
                ymin=x_intensity_profile[peak_idx] - prominence,
                ymax=x_intensity_profile[peak_idx],
                color="g",
            )

        # Highlight selected peak
        ax3.plot(peak_x, x_intensity_profile[peak_x], "o", color="yellow", markersize=10, label="Selected Peak")
        ax3.axvline(x=peak_x, color="yellow", linestyle="--", alpha=0.5)

        ax3.legend()
        ax3.set_title(f"X Intensity Profile (Mode: {mode.name})")

        plt.tight_layout()
        plt.show()

    # Calculate centroid in window around selected peak
    return _calculate_spot_centroid(cropped_image, peak_x, peak_y, p)


def _calculate_spot_centroid(cropped_image: np.ndarray, peak_x: int, peak_y: int, params: dict) -> Tuple[float, float]:
    """Calculate precise centroid location in window around peak."""
    h, w = cropped_image.shape
    x, y = np.meshgrid(range(w), range(h))

    # Crop region around the peak
    intensity_window = cropped_image[:, peak_x - params["x_window"] : peak_x + params["x_window"]]
    x_coords = x[:, peak_x - params["x_window"] : peak_x + params["x_window"]]
    y_coords = y[:, peak_x - params["x_window"] : peak_x + params["x_window"]]

    # Process intensity values
    intensity_window = intensity_window.astype(float)
    intensity_window = intensity_window - np.amin(intensity_window)
    if np.amax(intensity_window) > 0:  # Avoid division by zero
        intensity_window[intensity_window / np.amax(intensity_window) < params["intensity_threshold"]] = 0

    # Calculate centroid
    sum_intensity = np.sum(intensity_window)
    if sum_intensity == 0:
        raise ValueError("No significant intensity in centroid window")

    centroid_x = np.sum(x_coords * intensity_window) / sum_intensity
    centroid_y = np.sum(y_coords * intensity_window) / sum_intensity

    # Convert back to original image coordinates
    centroid_y = peak_y - params["y_window"] + centroid_y

    return (centroid_x, centroid_y)


def _find_spot_by_connected_components(
    image: np.ndarray, mode: SpotDetectionMode, p: dict, debug_plot: bool
) -> Tuple[float, float]:
    """Take the connected regions of pixels brighter than the threshold, keep those with the area, row and shape of a
    spot, and return the intensity-weighted centroid of the picked one."""
    if image.max() <= p["threshold"]:
        raise ValueError("No spots detected in image: no pixel is brighter than the threshold")

    binary = (image > p["threshold"]).astype(np.uint8)
    num_labels, labels, stats, centroids = cv2.connectedComponentsWithStats(binary, connectivity=8)

    # Which regions are spots, all regions at once: a frame of noise near the threshold has thousands.
    # Row 0 of stats and centroids is the background.
    areas = stats[1:, cv2.CC_STAT_AREA]
    widths = stats[1:, cv2.CC_STAT_WIDTH]
    heights = stats[1:, cv2.CC_STAT_HEIGHT]
    is_spot = (areas >= p["min_area"]) & (areas <= p["max_area"])
    if p["row_tolerance"] is not None:
        is_spot &= np.abs(centroids[1:, 1] - image.shape[0] / 2.0) <= p["row_tolerance"]
    is_spot &= np.maximum(widths, heights) / np.minimum(widths, heights) <= p["max_aspect_ratio"]
    spot_labels = np.flatnonzero(is_spot) + 1
    if spot_labels.size == 0:
        raise ValueError("No spots detected in image: no region has the area, row and shape of a spot")

    # from left to right
    spot_labels = spot_labels[np.argsort(centroids[spot_labels, 0], kind="stable")]
    selected_label = _pick_spot(spot_labels, mode)

    # Intensity-weighted centroid of the region, for sub-pixel accuracy, within its bounding box
    left, top, width, height = stats[selected_label, cv2.CC_STAT_LEFT : cv2.CC_STAT_AREA]
    bounding_box = np.s_[top : top + height, left : left + width]
    region = labels[bounding_box] == selected_label
    y_coords, x_coords = np.nonzero(region)
    intensities = image[bounding_box][region].astype(float)
    # The dimmest pixel of the region is taken as the background
    intensities -= intensities.min()

    sum_intensity = intensities.sum()
    if sum_intensity == 0:
        # A region of one brightness: its geometric centre
        centroid_x, centroid_y = centroids[selected_label]
    else:
        centroid_x = ((x_coords + left) * intensities).sum() / sum_intensity
        centroid_y = ((y_coords + top) * intensities).sum() / sum_intensity

    if debug_plot:
        _show_connected_components_debug_plot(
            image, labels, stats, centroids, spot_labels, selected_label, centroid_x, centroid_y, p, mode
        )

    return (centroid_x, centroid_y)


def _show_connected_components_debug_plot(
    image: np.ndarray,
    labels: np.ndarray,
    stats: np.ndarray,
    centroids: np.ndarray,
    spot_labels: np.ndarray,
    selected_label: int,
    centroid_x: float,
    centroid_y: float,
    params: dict,
    mode: SpotDetectionMode,
) -> None:
    """Show the image, its regions, the regions accepted as spots and the picked one."""
    import matplotlib.pyplot as plt

    num_labels = labels.max() + 1  # labels are 0 (background) to num_labels - 1
    center_row = image.shape[0] / 2.0
    selected_mask = labels == selected_label

    fig, axes = plt.subplots(2, 2, figsize=(14, 10))

    # Plot 1: the image with the centroid and the rows a spot can be on
    ax1 = axes[0, 0]
    ax1.imshow(image, cmap="gray")
    ax1.axhline(y=center_row, color="cyan", linestyle="--", alpha=0.5, label="Centre row")
    if params["row_tolerance"] is not None:
        ax1.axhline(y=center_row - params["row_tolerance"], color="cyan", linestyle=":", alpha=0.3)
        ax1.axhline(y=center_row + params["row_tolerance"], color="cyan", linestyle=":", alpha=0.3)
    ax1.plot(centroid_x, centroid_y, "r+", markersize=20, markeredgewidth=2, label="Detected centroid")
    ax1.legend(loc="upper right")
    ax1.set_title(f"Image (threshold={params['threshold']})")

    # Plot 2: the pixels brighter than the threshold
    ax2 = axes[0, 1]
    ax2.imshow(labels > 0, cmap="gray")
    ax2.set_title(f"Brighter than {params['threshold']}")

    # Plot 3: the regions, each in a colour
    ax3 = axes[1, 0]
    colors = (plt.cm.tab20(np.linspace(0, 1, 20))[:, :3] * 255).astype(np.uint8)
    colored_labels = colors[labels % 20]
    colored_labels[labels == 0] = 0
    ax3.imshow(colored_labels)
    ax3.plot(centroids[spot_labels, 0], centroids[spot_labels, 1], "go", markersize=8, linestyle="none")
    ax3.plot(*centroids[selected_label], "r*", markersize=15, label="Selected")
    ax3.legend(loc="upper right")
    ax3.set_title(f"Regions ({num_labels - 1} in all, {len(spot_labels)} accepted as spots)")

    # Plot 4: zoomed view around the picked spot
    ax4 = axes[1, 1]
    zoom_size = 100
    x_start = max(0, int(centroid_x) - zoom_size)
    x_end = min(image.shape[1], int(centroid_x) + zoom_size)
    y_start = max(0, int(centroid_y) - zoom_size)
    y_end = min(image.shape[0], int(centroid_y) + zoom_size)
    ax4.imshow(image[y_start:y_end, x_start:x_end], cmap="gray")
    ax4.plot(centroid_x - x_start, centroid_y - y_start, "r+", markersize=20, markeredgewidth=2)
    ax4.contour(selected_mask[y_start:y_end, x_start:x_end], colors="yellow", linewidths=1)
    ax4.set_title(f"Zoomed View - Mode: {mode.name}\nCentroid: ({centroid_x:.2f}, {centroid_y:.2f})")

    spot_coords = ", ".join(f"({col:.1f}, {row:.1f})" for col, row in centroids[spot_labels])
    info_text = (
        f"Selected spot: area={stats[selected_label, cv2.CC_STAT_AREA]}, "
        f"intensity={image[selected_mask].mean():.1f}\n"
        f"All accepted spots: [{spot_coords}]"
    )
    fig.text(0.5, 0.02, info_text, ha="center", fontsize=9, family="monospace")

    plt.tight_layout()
    plt.subplots_adjust(bottom=0.1)
    plt.show()


def _scipy_gaussian_filter(image: np.ndarray, sigma: float) -> np.ndarray:
    """The frame filtered with a Gaussian, as uint8."""
    return np.clip(gaussian_filter(image.astype(float), sigma=sigma), 0, 255).astype(np.uint8)


def _opencv_gaussian_filter(image: np.ndarray, sigma: float) -> np.ndarray:
    """The same filter in float32, several times faster on a frame of the focus camera.

    It has the kernel and the border of scipy's, so a pixel differs only where the two precisions truncate to either
    side of a whole number: by one count, in well under 1% of a frame.
    """
    radius = int(4.0 * sigma + 0.5)  # where scipy.ndimage.gaussian_filter cuts its kernel off
    kernel_size = (2 * radius + 1, 2 * radius + 1)
    filtered = cv2.GaussianBlur(image.astype(np.float32), kernel_size, sigma, borderType=cv2.BORDER_REFLECT)
    return np.clip(filtered, 0, 255).astype(np.uint8)


# Each detector with its default parameters and its Gaussian filter. The line profile keeps scipy's filter, and so
# the results it had before there were two detectors, to the last digit. Connected components filters every frame by
# default, so it has the faster one.
_SPOT_DETECTORS = {
    SpotDetector.LINE_PROFILE: (
        _find_spot_by_line_profile,
        {
            "y_window": LASER_AF_Y_WINDOW,  # Half-height of y-axis crop
            "x_window": LASER_AF_X_WINDOW,  # Half-width of centroid window
            "min_peak_width": LASER_AF_MIN_PEAK_WIDTH,  # Minimum width of peaks
            "min_peak_distance": LASER_AF_MIN_PEAK_DISTANCE,  # Minimum distance between peaks
            "min_peak_prominence": LASER_AF_MIN_PEAK_PROMINENCE,  # Minimum peak prominence
            "intensity_threshold": 0.1,  # Threshold for intensity filtering
            "spot_spacing": LASER_AF_SPOT_SPACING,  # Expected spacing between spots
        },
        _scipy_gaussian_filter,
    ),
    SpotDetector.CONNECTED_COMPONENTS: (
        _find_spot_by_connected_components,
        {
            "threshold": LASER_AF_CC_THRESHOLD,
            "min_area": LASER_AF_CC_MIN_AREA,
            "max_area": LASER_AF_CC_MAX_AREA,
            "row_tolerance": LASER_AF_CC_ROW_TOLERANCE,
            "max_aspect_ratio": LASER_AF_CC_MAX_ASPECT_RATIO,
        },
        _opencv_gaussian_filter,
    ),
}


def get_squid_repo_state_description() -> Optional[str]:
    # From here: https://stackoverflow.com/a/22881871
    def get_script_dir(follow_symlinks=True):
        if getattr(sys, "frozen", False):  # py2exe, PyInstaller, cx_Freeze
            path = os.path.abspath(sys.executable)
        else:
            path = inspect.getabsfile(get_script_dir)
        if follow_symlinks:
            path = os.path.realpath(path)
        return os.path.dirname(path)

    try:
        repo = git.Repo(get_script_dir(), search_parent_directories=True)
        return f"{repo.head.object.hexsha} (dirty={repo.is_dirty()})"
    except git.GitError as e:
        _log.warning(f"Failed to get script git repo info: {e}")
        return None


def truncate_to_interval(val, interval: int):
    return int(interval * (val // interval))


def get_available_disk_space(directory: pathlib.Path) -> int:
    """
    Returns the available disk space, in bytes, for files created as children of the given directory.

    Raises: ValueError if directory is not a directory, or doesn't exist.  PermissionError if you do not have access.
    """
    if not isinstance(directory, pathlib.Path):
        directory = pathlib.Path(directory)

    if not directory.exists():
        raise ValueError(f"Cannot check for free space in '{directory}' because it does not exist.")

    if not directory.is_dir():
        raise ValueError(f"Path must be a directory, but '{directory}' is not.")

    (total, used, free) = shutil.disk_usage(directory)

    return free


def threaded_operation_helper(
    operation: Callable, callback: Optional[Callable[[bool, Optional[str]], None]] = None, **kwargs
):
    """
    Helper function to execute an operation in a separate thread, and notify the callback when done.

    Args:
        operation: The operation to execute.
        callback: The callback to notify when the operation is done.
    Returns:
        threading.Thread: The thread that is executing the operation.
    """
    method_name = operation.__name__

    def _threaded_operation():
        try:
            _log.info(f"Executing {method_name}...")
            operation(**kwargs)
            _log.info(f"Successfully executed {method_name}")
            if callback:
                callback(True, None)
        except NotImplementedError as e:
            error_msg = str(e)
            _log.warning(error_msg)
            if callback:
                callback(False, error_msg)
        except Exception as e:
            error_msg = f"Failed to execute {method_name}: {str(e)}"
            _log.error(error_msg)
            if callback:
                callback(False, error_msg)

    thread = threading.Thread(target=_threaded_operation, name=method_name)
    thread.daemon = True
    thread.start()
    return thread


def get_directory_disk_usage(directory: pathlib.Path) -> int:
    """
    Returns the total disk size used by the contents of this directory in bytes.

    Cribbed from the interwebs here: https://stackoverflow.com/a/1392549
    """
    total_size = 0
    if isinstance(directory, str):
        directory = pathlib.Path(directory)
    for dirpath, _, filenames in os.walk(directory.absolute()):
        for f in filenames:
            fp = os.path.join(dirpath, f)
            # skip if it is symbolic link
            if not os.path.islink(fp):
                total_size += os.path.getsize(fp)

    return total_size


class TimingManager:
    class Timer:
        # How many of its most recent intervals a Timer keeps, for the median in its report. The report's count,
        # total, mean, min and max come from running totals, so what a Timer holds does not grow with the length of
        # a run. It must not: a full garbage collection walks everything that is kept, with every thread stopped.
        MAX_KEPT_INTERVALS = 1000

        def __init__(self, name):
            self._log = squid.logging.get_logger(self.__class__.__name__)
            self._name = name
            self._recent_intervals = collections.deque(maxlen=self.MAX_KEPT_INTERVALS)
            self._count = 0
            self._total = 0.0
            self._min = float("inf")
            self._max = float("-inf")
            self._last_start: Optional[float] = None

        def __enter__(self):
            self.start()

        def __exit__(self, exc_type, exc_val, exc_tb):
            self.stop()

        def start(self):
            if self._last_start:
                self._log.warning(f"Double start detected for Timer={self._name}")
            self._log.debug(f"Starting name={self._name}")
            self._last_start = time.perf_counter()

        def stop(self):
            if not self._last_start:
                self._log.error(f"Timer={self._name} got stop() without start() first.")
                return
            elapsed = time.perf_counter() - self._last_start
            self._count += 1
            self._total += elapsed
            self._min = min(self._min, elapsed)
            self._max = max(self._max, elapsed)
            self._recent_intervals.append(elapsed)
            self._log.debug(f"Stopping name={self._name} with elapsed={elapsed} [s]")
            self._last_start = None

        def get_intervals(self) -> List[float]:
            """The most recent intervals, oldest first: at most MAX_KEPT_INTERVALS of them."""
            return list(self._recent_intervals)

        def get_report(self):
            if not self._count:
                return f"{self._name:>30}: (N=0, total=N/A [s]): mean=N/A [s], median=N/A [s], min/max=N/A [s]"

            # The median is the one figure that needs the intervals themselves, so it is of those still kept.
            recent = self.get_intervals()
            median_label = "median" if len(recent) == self._count else f"median (last {len(recent)})"
            return (
                f"{self._name:>30}: (N={self._count}, total={self._total:.4f} [s]): "
                f"mean={self._total / self._count:.4f} [s], "
                f"{median_label}={statistics.median(recent):.4f} [s], "
                f"min/max={self._min:.4f}/{self._max:.4f} [s]"
            )

    def __init__(self, name):
        self._name = name
        self._timers = collections.OrderedDict()
        self._log = squid.logging.get_logger(self.__class__.__name__)

    def get_timer(self, name) -> Timer:
        if name not in self._timers:
            self._log.debug(f"Creating timer={name} for manager={self._name}")
            self._timers[name] = TimingManager.Timer(name)

        return self._timers[name]

    def get_report(self) -> str:
        timer_names = sorted(self._timers.keys())
        report = f"Timings For {self._name}:\n"
        for name in timer_names:
            timer = self._timers[name]
            report += f"  {timer.get_report()}\n"

        return report

    def get_intervals(self, name) -> List[float]:
        return self.get_timer(name).get_intervals()


def parse_well_id(well_id: str) -> Tuple[str, str]:
    """Parse well ID to (row_letter, col_number) strings.

    Extracts alphabetic row identifier and numeric column identifier from
    a well ID string. Handles single and multi-letter rows.

    Note:
        Input is normalized to uppercase. Both "a1" and "A1" return ("A", "1").

    Args:
        well_id: Well identifier, e.g., "A1", "B12", "AA3" (case-insensitive)

    Returns:
        Tuple of (row_letters, col_digits), e.g., ("A", "1"), ("AA", "3")

    Examples:
        >>> parse_well_id("A1")
        ("A", "1")
        >>> parse_well_id("B12")
        ("B", "12")
        >>> parse_well_id("aa3")  # lowercase normalized to uppercase
        ("AA", "3")
    """
    well_id = str(well_id).upper()
    letter_part = ""
    number_part = ""
    for char in well_id:
        if char.isalpha():
            letter_part += char
        else:
            number_part += char
    return (letter_part, number_part)


def within_travel(x_mm: float, y_mm: float) -> bool:
    """Is this XY inside the software travel limits? Read live: the limits
    class is mutated at runtime (Preferences), and nothing below this layer
    clamps an XY move - the firmware truncates silently."""
    limits = control._def.SOFTWARE_POS_LIMIT
    return limits.X_NEGATIVE <= x_mm <= limits.X_POSITIVE and limits.Y_NEGATIVE <= y_mm <= limits.Y_POSITIVE


def row_to_index(row: str) -> int:
    """Convert a well row label to a 0-based row index.

    Row labels are bijective base-26 (A=0, ..., Z=25, AA=26, ..., AF=31 on a
    1536-well plate), so a leading "A" is worth 26 and must not be treated as a
    plain base-26 zero digit. Sorting rows by this index is NOT the same as
    sorting the labels as strings ("AA" < "B" lexicographically).

    Args:
        row: Row letters, e.g. "A", "Z", "AA" (case-insensitive)

    Returns:
        0-based row index
    """
    index = 0
    for char in row.upper():
        index = index * 26 + (ord(char) - ord("A") + 1)
    return index - 1


# -----------------------------------------------------------------------------
# Zarr path building utilities
# -----------------------------------------------------------------------------


def build_hcs_zarr_fov_path(base_path: str, well_id: str, fov: int) -> str:
    """Build path for HCS (wellplate) zarr FOV group (OME-NGFF compliant).

    Returns the field GROUP path per OME-NGFF spec. The image array is at
    {group_path}/0 (resolution level 0).

    Args:
        base_path: Base experiment path (e.g., /data/experiment_001)
        well_id: Well identifier (e.g., "A1", "B12")
        fov: FOV index within the well

    Returns:
        Path to zarr group: {base_path}/plate.ome.zarr/{row}/{col}/{fov}
    """
    row_letter, col_num = parse_well_id(well_id)
    return os.path.join(base_path, "plate.ome.zarr", row_letter, col_num, str(fov))


def build_per_fov_zarr_path(base_path: str, region_id: str, fov: int) -> str:
    """Build path for non-HCS per-FOV zarr store.

    Args:
        base_path: Base experiment path (e.g., /data/experiment_001)
        region_id: Region identifier (e.g., "region_0", "scan_area_1")
        fov: FOV index within the region

    Returns:
        Path to zarr store: {base_path}/zarr/{region_id}/fov_{fov}.ome.zarr
    """
    return os.path.join(base_path, "zarr", str(region_id), f"fov_{fov}.ome.zarr")


def build_6d_zarr_path(base_path: str, region_id: str) -> str:
    """Build path for 6D (FOV as dimension) zarr store.

    Args:
        base_path: Base experiment path (e.g., /data/experiment_001)
        region_id: Region identifier (e.g., "region_0")

    Returns:
        Path to zarr store: {base_path}/zarr/{region_id}/acquisition.zarr
    """
    return os.path.join(base_path, "zarr", str(region_id), "acquisition.zarr")
