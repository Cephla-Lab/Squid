"""Run folders for the plate viewer's tests: an acquisition.yaml with the sections Squid writes, and planes
written with Squid's own ZarrWriter (so the files are the real ones)."""

import os
from typing import Dict, List, Sequence, Tuple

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
) -> str:
    """Write <run_dir>/acquisition.yaml. wells maps a well name to its FOV positions (x, y) in mm."""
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
    data = {
        "acquisition": {"experiment_id": os.path.basename(str(run_dir)), "widget_type": "wellplate"},
        "objective": {"name": "20x", "magnification": 20.0, "pixel_size_um": pixel_size_um},
        "sample": {"wellplate_format": "96 well plate"},
        "z_stack": {"nz": nz, "delta_z_mm": dz_mm, "config": "FROM BOTTOM", "order": "CHANNEL FIRST"},
        "time_series": {"nt": nt, "delta_t_s": dt_s},
        "channels": [{"name": n, "enabled": True, "display_color": c} for n, c in channels],
        scan_section: {"scan_size_mm": 0.0, "overlap_percent": 10.0, "regions": regions},
        "plate": {"num_rows": plate[0], "num_cols": plate[1]},
    }
    path = os.path.join(str(run_dir), "acquisition.yaml")
    with open(path, "w", encoding="utf-8") as f:
        f.write("# Acquisition Parameters\n\n")
        yaml.dump(data, f, default_flow_style=False, sort_keys=False)
    return path


def square_fovs(cx: float, cy: float, n: int = 2, pitch_mm: float = 0.7) -> List[Tuple[float, float]]:
    """n x n FOV positions around a centre, in Squid's order (row by row)."""
    offsets = [(i - (n - 1) / 2) * pitch_mm for i in range(n)]
    return [(cx + dx, cy + dy) for dy in offsets for dx in offsets]


def frame(height: int, width: int, seed: int, dtype=np.uint16) -> np.ndarray:
    """A frame with no zeros that differs for every seed."""
    rng = np.random.default_rng(seed)
    top = 4000 if np.dtype(dtype) == np.uint16 else 250
    return rng.integers(1, top, size=(height, width)).astype(dtype)
