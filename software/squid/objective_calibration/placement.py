"""Where an image's pixels are on the stage, from the calibration: pixel size, camera rotation and the
objective's XY offset in one affine.

A pixel p from the image centre (columns, rows), taken with objective k at stage position S, shows the
sample point that the reference objective would centre at

    S + M_k p - offset_k

M_k (pixel_size.py) holds the pixel size, the camera's rotation and any flip; offset_k (offsets.py) is the
stage move that keeps a point centred when the reference is replaced by k. Images of different objectives
placed this way share one set of stage coordinates, so an image pyramid per objective lines up with the others.

Every acquisition records this (`image_to_stage` in acquisition parameters.json, in acquisition.yaml under
`objective`, and in the `_squid` attributes of a Zarr image), so images can be placed without the machine.
"""

import math
from dataclasses import dataclass
from typing import Optional, Tuple

import numpy as np

from squid.objective_calibration.pixel_size import decompose


@dataclass(frozen=True)
class ImagePlacement:
    matrix_um_per_px: Tuple[Tuple[float, float], Tuple[float, float]]  # (column, row) px -> stage (x, y) um
    xy_offset_um: Optional[Tuple[float, float]] = None  # None: unknown, so not comparable across objectives
    reference_objective: Optional[str] = None  # the objective whose stage coordinates xy_offset_um leads to
    xy_offset_reason: str = ""  # why xy_offset_um is None

    @property
    def pixel_size_um(self) -> float:
        return decompose(self.matrix_um_per_px)[0]

    @property
    def camera_rotation_deg(self) -> float:
        return decompose(self.matrix_um_per_px)[1]

    def affine_um(self, stage_xy_um: Tuple[float, float], image_shape: Tuple[int, int]) -> np.ndarray:
        """The 3x3 matrix that takes a pixel index (column, row, 1) of an image of `image_shape` (rows,
        columns) taken at `stage_xy_um` to stage um. Pixel indices are pixel centres. Without a known offset
        the result is in this objective's own stage coordinates, right within one objective only."""
        rows, cols = image_shape[:2]
        m = np.asarray(self.matrix_um_per_px, dtype=float)
        centre_px = np.array([(cols - 1) / 2, (rows - 1) / 2])
        offset_um = np.asarray(self.xy_offset_um if self.xy_offset_um is not None else (0.0, 0.0), dtype=float)
        affine = np.eye(3)
        affine[:2, :2] = m
        affine[:2, 2] = np.asarray(stage_xy_um, dtype=float) - offset_um - m @ centre_px
        return affine

    def to_metadata(self) -> dict:
        """Plain JSON/YAML values. camera_rotation_deg is for people: the matrix already contains it."""
        return {
            "matrix_um_per_px": [[float(v) for v in row] for row in self.matrix_um_per_px],
            "camera_rotation_deg": float(self.camera_rotation_deg),
            "xy_offset_um": None if self.xy_offset_um is None else [float(v) for v in self.xy_offset_um],
            "reference_objective": self.reference_objective,
            "xy_offset_reason": self.xy_offset_reason,
        }

    @classmethod
    def from_metadata(cls, data: Optional[dict]) -> Optional["ImagePlacement"]:
        """The placement recorded with an acquisition; None for one taken without a valid calibration."""
        if not data:
            return None
        matrix = tuple(tuple(float(v) for v in row) for row in data["matrix_um_per_px"])
        if len(matrix) != 2 or any(len(row) != 2 or not all(map(math.isfinite, row)) for row in matrix):
            raise ValueError(f"matrix_um_per_px must be a finite 2x2 matrix, got {data['matrix_um_per_px']!r}")
        offset = data.get("xy_offset_um")
        return cls(
            matrix_um_per_px=matrix,
            xy_offset_um=None if offset is None else (float(offset[0]), float(offset[1])),
            reference_objective=data.get("reference_objective"),
            xy_offset_reason=data.get("xy_offset_reason") or "",
        )
