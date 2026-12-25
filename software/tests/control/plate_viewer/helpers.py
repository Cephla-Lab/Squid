"""Run folders for the plate viewer's tests: an acquisition.yaml with the sections Squid writes, and planes
written with Squid's own ZarrWriter (so the files are the real ones)."""

import math
import os
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
import yaml

DEFAULT_CHANNELS = (("Fluorescence 405 nm Ex", "#20ADF8"), ("Fluorescence 488 nm Ex", "#1FFF00"))


def write_run_yaml(
    run_dir,
    wells: Dict[str, List[Tuple[float, float]]],
    *,
    channels: Sequence[Tuple[str, object]] = DEFAULT_CHANNELS,
    nz: int = 2,
    nt: int = 2,
    dz_mm: float = 0.0015,
    dt_s: float = 0.0,
    pixel_size_um: float = 0.376,
    plate: Tuple[object, object] = (8, 12),
    scan_section: str = "wellplate_scan",
    xy_mode: str = "Select Wells",
    objective: str = "20x",
    image_to_stage: Optional[dict] = None,
) -> str:
    """Write <run_dir>/acquisition.yaml. wells maps a well name to its FOV positions (x, y) in mm.
    scan_section "flexible_scan" writes the file as the flexible tab does: its regions are "positions"."""
    os.makedirs(run_dir, exist_ok=True)
    regions = []
    for name, fovs in wells.items():
        cx = sum(x for x, _ in fovs) / len(fovs)
        cy = sum(y for _, y in fovs) / len(fovs)
        regions.append(
            {
                "name": name,
                "center_mm": [cx, cy, 1.05],
                "shape": "Square",
                "fovs": [[x, y, 1.05] for x, y in fovs],
            }
        )
    if scan_section == "flexible_scan":
        for region in regions:
            del region["shape"]
        scan = {"nx": 1, "ny": 1, "delta_x_mm": 0.9, "delta_y_mm": 0.9, "overlap_percent": 10.0, "positions": regions}
    else:
        scan = {"scan_size_mm": 0.0, "overlap_percent": 10.0, "regions": regions}
    data = {
        "acquisition": {
            "experiment_id": os.path.basename(str(run_dir)),
            "widget_type": "flexible" if scan_section == "flexible_scan" else "wellplate",
            "xy_mode": xy_mode,
        },
        "objective": {
            "name": objective,
            "magnification": float(objective.rstrip("x")),
            "pixel_size_um": pixel_size_um,
            "image_to_stage": image_to_stage,
        },
        "sample": {"wellplate_format": "96 well plate"},
        "z_stack": {"nz": nz, "delta_z_mm": dz_mm, "config": "FROM BOTTOM", "order": "CHANNEL FIRST"},
        "time_series": {"nt": nt, "delta_t_s": dt_s},
        "channels": [{"name": n, "enabled": True, "display_color": c} for n, c in channels],
        scan_section: scan,
        "plate": {"num_rows": plate[0], "num_cols": plate[1]},
    }
    path = os.path.join(str(run_dir), "acquisition.yaml")
    with open(path, "w", encoding="utf-8") as f:
        f.write("# Acquisition Parameters\n\n")
        yaml.dump(data, f, default_flow_style=False, sort_keys=False)
    return path


def image_to_stage(pixel_size_um: float, angle_deg: float, offset_um, reference: str = "4x") -> dict:
    """The record an objective calibration leaves with a run (objective.image_to_stage)."""
    c, s = (pixel_size_um * f(math.radians(angle_deg)) for f in (math.cos, math.sin))
    return {
        "matrix_um_per_px": [[c, -s], [s, c]],
        "camera_rotation_deg": angle_deg,
        "xy_offset_um": None if offset_um is None else list(offset_um),
        "reference_objective": reference,
        "xy_offset_reason": "" if offset_um is not None else "not measured",
    }


def square_fovs(cx: float, cy: float, n: int = 2, pitch_mm: float = 0.7) -> List[Tuple[float, float]]:
    """n x n FOV positions around a centre, in Squid's order (row by row)."""
    offsets = [(i - (n - 1) / 2) * pitch_mm for i in range(n)]
    return [(cx + dx, cy + dy) for dy in offsets for dx in offsets]


def frame(height: int, width: int, seed: int, dtype=np.uint16) -> np.ndarray:
    """A frame with no zeros that differs for every seed."""
    rng = np.random.default_rng(seed)
    top = 4000 if np.dtype(dtype) == np.uint16 else 250
    return rng.integers(1, top, size=(height, width)).astype(dtype)


class PlateWriter:
    """Writes planes of a plan's FOVs with Squid's ZarrWriter, one writer per FOV, as a run does."""

    def __init__(
        self,
        plan,
        height: int = 32,
        width: int = 40,
        dtype=np.uint16,
        compression=None,
        chunk_mode=None,
        previews: bool = False,
        by_region: bool = False,
    ):
        """by_region: in the folders of a run Squid does not save as a plate, zarr/<region>/fov_<n>.ome.zarr."""
        self.by_region = by_region
        self.plan = plan
        self.height, self.width, self.dtype = height, width, np.dtype(dtype)
        self._compression, self._chunk_mode, self._previews = compression, chunk_mode, previews
        self._writers = {}
        self._seed = 0

    def array_dir(self, well_i: int, fov: int) -> str:
        well = self.plan.wells[well_i]
        if self.by_region:
            return os.path.join(self.plan.folder, "zarr", well.name, f"fov_{fov}.ome.zarr", "0")
        return os.path.join(self.plan.folder, "plate.ome.zarr", *well.path.split("/"), str(fov), "0")

    def write(self, well_i: int, fov: int, t: int, c: int, z: int, image=None) -> np.ndarray:
        from control.core.zarr_writer import ZarrAcquisitionConfig, ZarrWriter

        writer = self._writers.get((well_i, fov))
        if writer is None:
            extra = {}
            if self._compression is not None:
                extra["compression"] = self._compression
            if self._chunk_mode is not None:
                extra["chunk_mode"] = self._chunk_mode
            config = ZarrAcquisitionConfig(
                output_path=self.array_dir(well_i, fov),
                shape=(self.plan.nt, len(self.plan.channels), self.plan.nz, self.height, self.width),
                dtype=self.dtype,
                pixel_size_um=self.plan.pixel_size_um,
                channel_names=[c.name for c in self.plan.channels],
                previews=self._previews,
                **extra,
            )
            writer = ZarrWriter(config)
            writer.initialize()
            self._writers[(well_i, fov)] = writer
        if image is None:
            self._seed += 1
            image = frame(self.height, self.width, self._seed, self.dtype)
        writer.write_frame(image, t=t, c=c, z=z)
        return image

    def close(self) -> None:
        for writer in self._writers.values():
            writer.finalize()
        self._writers.clear()
