"""Helpers for the unified mosaic widget pipeline.

- ``calculate_overlap_pixels``: derive per-edge crop pixels from FOV step size,
  used by the worker when building a plate-view layout.
- ``resample_tile_to_pixel_size`` / ``_pyrdown_chain``: resampling a tile to the
  mosaic's pixel size; the unified mosaic widget calls it on every received tile,
  in both of its views. ``downsample_tile`` is the older integer-factor variant.
- ``parse_well_id`` / ``format_well_id``: well-ID ↔ (row, col) conversions
  used by the widget's plate-mode positioning math and by the controller's
  per-tile metadata derivation.
"""

import math
import time
from typing import Tuple

import cv2
import numpy as np

from control._def import DownsamplingMethod
import squid.logging


def calculate_overlap_pixels(
    fov_width: int,
    fov_height: int,
    dx_mm: float,
    dy_mm: float,
    pixel_size_um: float,
) -> Tuple[int, int, int, int]:
    """Calculate overlap pixels to crop from each tile edge.

    Args:
        fov_width: FOV width in pixels
        fov_height: FOV height in pixels
        dx_mm: Step size in x direction (mm)
        dy_mm: Step size in y direction (mm)
        pixel_size_um: Pixel size in micrometers

    Returns:
        Tuple of (top_crop, bottom_crop, left_crop, right_crop) in pixels
    """
    # Convert FOV dimensions to mm
    fov_width_mm = fov_width * pixel_size_um / 1000.0
    fov_height_mm = fov_height * pixel_size_um / 1000.0

    # Calculate overlap in mm
    overlap_x_mm = max(0, fov_width_mm - dx_mm)
    overlap_y_mm = max(0, fov_height_mm - dy_mm)

    # Convert to pixels and divide by 2 (crop from each side)
    overlap_x_pixels = int(round(overlap_x_mm * 1000.0 / pixel_size_um))
    overlap_y_pixels = int(round(overlap_y_mm * 1000.0 / pixel_size_um))

    left_crop = overlap_x_pixels // 2
    right_crop = overlap_x_pixels - left_crop
    top_crop = overlap_y_pixels // 2
    bottom_crop = overlap_y_pixels - top_crop

    return (top_crop, bottom_crop, left_crop, right_crop)


def _pyrdown_chain(tile: np.ndarray, target_width: int, target_height: int) -> np.ndarray:
    """Fast downsampling using Gaussian pyramid (cv2.pyrDown chain).

    Uses repeated 2x reductions via cv2.pyrDown (highly optimized with SIMD),
    then INTER_AREA for final sizing. ~18x faster than pure INTER_AREA with
    similar quality.

    Args:
        tile: Input image
        target_width: Target width
        target_height: Target height

    Returns:
        Downsampled image
    """
    result = tile
    # Apply pyrDown until we're close to target size (within 2x)
    while result.shape[0] > target_height * 2 and result.shape[1] > target_width * 2:
        result = cv2.pyrDown(result)

    # Final resize to exact target size
    if result.shape[0] != target_height or result.shape[1] != target_width:
        result = cv2.resize(result, (target_width, target_height), interpolation=cv2.INTER_AREA)

    return result


def downsample_tile(
    tile: np.ndarray,
    source_pixel_size_um: float,
    target_pixel_size_um: float,
    method: DownsamplingMethod = DownsamplingMethod.INTER_AREA_FAST,
) -> np.ndarray:
    """Downsample a tile to target pixel size.

    Args:
        tile: Image tile
        source_pixel_size_um: Source pixel size in micrometers
        target_pixel_size_um: Target pixel size in micrometers
        method: Interpolation method:
            - INTER_LINEAR: Fast (~0.05ms), good for real-time previews
            - INTER_AREA_FAST: Balanced (~1ms), pyrDown chain + INTER_AREA
            - INTER_AREA: Highest quality (~18ms), pure area averaging

    Returns:
        Downsampled tile, or original if target <= source
    """
    log = squid.logging.get_logger(__name__)
    t_start = time.perf_counter()

    factor = int(round(target_pixel_size_um / source_pixel_size_um))

    if factor <= 1:
        return tile

    new_width = tile.shape[1] // factor
    new_height = tile.shape[0] // factor

    if new_width < 1 or new_height < 1:
        return tile

    # Select downsampling strategy
    if method == DownsamplingMethod.INTER_LINEAR:
        downsampled = cv2.resize(tile, (new_width, new_height), interpolation=cv2.INTER_LINEAR)
        mode = "LINEAR"
    elif method == DownsamplingMethod.INTER_AREA_FAST:
        downsampled = _pyrdown_chain(tile, new_width, new_height)
        mode = "AREA_FAST"
    else:  # INTER_AREA
        downsampled = cv2.resize(tile, (new_width, new_height), interpolation=cv2.INTER_AREA)
        mode = "AREA"

    t_resize = time.perf_counter()

    # Preserve dtype
    if downsampled.dtype != tile.dtype:
        downsampled = downsampled.astype(tile.dtype)

    t_end = time.perf_counter()

    # Log timing for performance analysis
    log.debug(
        f"[PERF] downsample_tile: {tile.shape} -> ({new_height}, {new_width}) factor={factor} mode={mode} | "
        f"resize={t_resize - t_start:.4f}s, dtype={t_end - t_resize:.4f}s, TOTAL={t_end - t_start:.4f}s"
    )

    return downsampled


def pixels_to_cover(length: float) -> int:
    """The whole pixels a tile gets for ``length`` mosaic pixels, a frame's height or width: rounded up, and
    at least one.

    A tile rounded to the nearest pixel can be up to half a pixel shorter than the frame it shows. Tiles a
    frame apart (a scan with no overlap) land on the pixel grid that distance rounded down or up from each
    other, and where it is up, the shorter tiles leave a row or column between them unwritten: a frame of
    313.43 pixels made tiles of 313 rows, 313 or 314 apart. The length is first rounded to a millionth of a
    pixel, as ``mosaic_tile_store.nearest_pixel`` does, because a whole number of pixels comes out of the
    division a hair off.
    """
    return max(1, int(math.ceil(round(float(length), 6))))


def resample_tile_to_pixel_size(
    tile: np.ndarray,
    source_pixel_size_um: float,
    target_pixel_size_um: float,
) -> np.ndarray:
    """Resample a tile so its pixel size is (nominally) ``target_pixel_size_um``.

    Unlike :func:`downsample_tile` (integer downsample factors only), this resamples
    to an exact target so tiles acquired at different magnifications all land on one
    shared grid in Full View. Output dims are ``dim * source / target`` rounded up
    (:func:`pixels_to_cover`), so a tile covers all of its frame and the rendered pixel
    size matches the target to within a pixel of the tile's size.

    Shrinking (source < target) reuses the fast pyrDown chain; enlarging (objective
    coarser than target) uses INTER_LINEAR. Returns the tile unchanged when the output
    dimensions equal the input.
    """
    if source_pixel_size_um <= 0 or target_pixel_size_um <= 0:
        return tile

    scale = source_pixel_size_um / target_pixel_size_um
    new_width = pixels_to_cover(tile.shape[1] * scale)
    new_height = pixels_to_cover(tile.shape[0] * scale)

    if new_width == tile.shape[1] and new_height == tile.shape[0]:
        return tile

    if scale < 1.0:
        resampled = _pyrdown_chain(tile, new_width, new_height)
    else:
        resampled = cv2.resize(tile, (new_width, new_height), interpolation=cv2.INTER_LINEAR)

    if resampled.dtype != tile.dtype:
        resampled = resampled.astype(tile.dtype)

    return resampled


def _area_average(data: np.ndarray, edges: np.ndarray, axis: int) -> np.ndarray:
    """``data`` averaged along ``axis`` over the intervals between consecutive ``edges`` (in pixels of
    ``data``, rising, within its length): floating point, zero where an interval is empty."""
    data = np.moveaxis(data, axis, 0)
    length = data.shape[0]
    start, end = edges[:-1], edges[1:]
    first = np.minimum(np.floor(start).astype(np.int64), max(0, length - 1))
    # 32 bits hold 8- and 16-bit pixels exactly; wider ones need 64.
    kind = np.float32 if data.dtype.itemsize <= 2 else np.float64
    out = np.zeros((len(start),) + data.shape[1:], kind)
    shape = (-1,) + (1,) * (data.ndim - 1)
    for k in range(int(math.ceil(float(np.max(end - start, initial=0.0)))) + 1):
        index = first + k
        # How much of pixel ``index`` lies inside each interval.
        weight = np.clip(np.minimum(end, index + 1) - np.maximum(start, index), 0.0, 1.0).astype(kind)
        if not weight.any():
            continue
        out += data[np.minimum(index, length - 1)] * weight.reshape(shape)
    width = (end - start).astype(kind)
    out /= np.where(width > 0, width, 1.0).reshape(shape)
    return np.moveaxis(out, 0, axis)


def area_average_rows(
    read, source_shape, factor: float, y0: int, y1: int, width: int, dtype, window=None
) -> np.ndarray:
    """Rows ``y0`` to ``y1`` of an image made ``factor`` (1 or more, whole or not) times coarser: pixel
    (y, x) is the mean of the source over the square from (y, x) * factor to (y + 1, x + 1) * factor, as far
    as the source reaches. ``read(a, b)`` gives the full-width source rows a to b; ``source_shape`` is the
    source's (height, width). Only the source rows these rows cover are read, so a large image can be made
    coarser a strip at a time, and every strip comes out as if the whole image had been done at once.

    ``window``: (top, bottom, left, right) in source pixels, whole or not, when the image is of that part of
    the source only: its pixel (0, 0) then starts at (top, left), and nothing outside the window counts."""
    source_height, source_width = int(source_shape[0]), int(source_shape[1])
    dtype = np.dtype(dtype)
    out = np.zeros((max(0, y1 - y0), max(0, width)), dtype)
    if out.size == 0 or source_height <= 0 or source_width <= 0:
        return out
    top, bottom, left, right = (0.0, source_height, 0.0, source_width) if window is None else window
    top, left = float(top), float(left)
    # The image's pixels are counted from where the window starts, also when that is outside the source;
    # what they are the mean of is the window as far as the source reaches.
    row_lo, row_hi = max(0.0, top), min(float(source_height), float(bottom))
    col_lo, col_hi = max(0.0, left), min(float(source_width), float(right))
    if row_hi <= row_lo or col_hi <= col_lo:
        return out
    row_edges = np.clip(top + np.arange(y0, y1 + 1, dtype=np.float64) * factor, row_lo, row_hi)
    a, b = int(math.floor(row_edges[0])), int(math.ceil(row_edges[-1]))
    if b <= a:
        return out
    col_edges = np.clip(left + np.arange(width + 1, dtype=np.float64) * factor, col_lo, col_hi)
    averaged = _area_average(_area_average(read(a, b), col_edges, 1), row_edges - a, 0)
    if np.issubdtype(dtype, np.integer):
        info = np.iinfo(dtype)
        np.rint(averaged, out=averaged)
        # A mean lies between the values it is of; only its rounding in floating point can pass the type's
        # largest value. Where floating point holds that value exactly it is the limit; where it does not
        # (64-bit integers), the largest it holds below it.
        highest = averaged.dtype.type(info.max)
        if int(highest) > info.max:
            highest = np.nextafter(highest, averaged.dtype.type(0))
        np.clip(averaged, info.min, highest, out=averaged)
    out[...] = averaged
    return out


def parse_well_id(well_id: str) -> Tuple[int, int]:
    """Parse well ID string to (row, col) indices.

    Args:
        well_id: Well ID string (e.g., "A1", "B12", "AA1")

    Returns:
        Tuple of (row_index, col_index), 0-based

    Raises:
        ValueError: If well_id is empty, missing letters, missing numbers,
                   or contains invalid characters in the number part.
    """
    if not well_id:
        raise ValueError("Well ID cannot be empty")

    well_id = well_id.upper()

    # Find where letters end and numbers begin
    letter_part = ""
    number_part = ""
    for char in well_id:
        if char.isalpha():
            letter_part += char
        else:
            number_part += char

    # Validate parts
    if not letter_part:
        raise ValueError(f"Well ID '{well_id}' missing row letter(s) (e.g., 'A', 'B', 'AA')")
    if not number_part:
        raise ValueError(f"Well ID '{well_id}' missing column number (e.g., '1', '12')")

    # Convert letter part to row index (A=0, B=1, ..., Z=25, AA=26, AB=27, ...)
    row = 0
    for char in letter_part:
        row = row * 26 + (ord(char) - ord("A") + 1)
    row -= 1  # Convert to 0-based

    # Convert number part to column index (1=0, 2=1, ...)
    try:
        col = int(number_part) - 1
    except ValueError:
        raise ValueError(f"Well ID '{well_id}' has invalid column number '{number_part}'")

    if col < 0:
        raise ValueError(f"Well ID '{well_id}' has invalid column number '{number_part}' (must be >= 1)")

    return (row, col)


def format_well_id(row: int, col: int) -> str:
    """Format row and column indices to well ID string.

    This is the inverse of parse_well_id. Supports rows 0-701 (A through ZZ).
    Standard plates only use up to row 31 (AF for 1536-well plates).

    Args:
        row: Row index (0-based, A=0, B=1, ..., Z=25, AA=26, ..., ZZ=701)
        col: Column index (0-based, 1=0, 2=1, ...)

    Returns:
        Well ID string (e.g., "A1", "B12", "AA1")
    """
    if row < 26:
        letter_part = chr(ord("A") + row)
    else:
        # For rows >= 26, use AA, AB, etc.
        first_letter = chr(ord("A") + (row // 26) - 1)
        second_letter = chr(ord("A") + (row % 26))
        letter_part = f"{first_letter}{second_letter}"

    return f"{letter_part}{col + 1}"
