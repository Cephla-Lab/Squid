"""What a plate run's folder says: the plan (acquisition.yaml), and later in this file the planes.

Nothing here writes to the folder, and nothing imports the rest of Squid: the viewer's process starts fast and
runs without a microscope's configuration.
"""

import os
import re
from dataclasses import dataclass
from typing import Dict, List, Sequence, Tuple

import yaml

YAML_NAME = "acquisition.yaml"
PLATE_NAME = "plate.ome.zarr"
_GRID_TOLERANCE_MM = 0.001  # FOV positions closer than this are on the same grid line
_WELL_NAME = re.compile(r"^([A-Za-z]+)(\d+)$")
_COLOR = re.compile(r"^#[0-9A-Fa-f]{6}$")


class PlanNotReady(Exception):
    """The run folder has no acquisition.yaml (yet)."""


class PlanError(Exception):
    """The folder cannot be shown as a plate run. The message is shown on the page."""


@dataclass(frozen=True)
class Fov:
    x_mm: float
    y_mm: float
    gx: int  # column in the well's grid of FOVs, 0 at the left (smallest stage x)
    gy: int  # row in that grid, 0 at the top (smallest stage y)


@dataclass(frozen=True)
class Well:
    name: str  # as Squid names the region, e.g. "C5"
    row: int  # 0 for row A
    col: int  # 0 for column 1
    path: str  # folder under plate.ome.zarr, e.g. "C/5"
    fovs: Tuple[Fov, ...]
    grid: Tuple[int, int]  # (columns, rows) of the FOV grid


@dataclass(frozen=True)
class Channel:
    name: str
    color: str  # "#RRGGBB"


@dataclass(frozen=True)
class RunPlan:
    folder: str
    name: str
    rows: int
    cols: int
    wells: Tuple[Well, ...]  # in the order they are imaged
    channels: Tuple[Channel, ...]
    nz: int
    nt: int
    dz_um: float
    dt_s: float
    pixel_size_um: float
    objective: str
    fov_index: Tuple[Tuple[int, int], ...]  # flat FOV index -> (well index, FOV in the well)

    @property
    def plate_dir(self) -> str:
        return os.path.join(self.folder, PLATE_NAME)

    @property
    def n_fovs(self) -> int:
        return len(self.fov_index)

    @property
    def planes_per_visit(self) -> int:
        return len(self.channels) * self.nz

    @property
    def n_visits(self) -> int:
        """A visit is one FOV at one time point; visit = t * n_fovs + flat FOV index."""
        return self.nt * self.n_fovs

    def to_json(self) -> dict:
        return {
            "name": self.name,
            "folder": self.folder,
            "plate": {"rows": self.rows, "cols": self.cols},
            "wells": [
                {
                    "name": w.name,
                    "row": w.row,
                    "col": w.col,
                    "grid": list(w.grid),
                    "fovs": [[f.gx, f.gy] for f in w.fovs],
                }
                for w in self.wells
            ],
            "channels": [{"name": c.name, "color": c.color} for c in self.channels],
            "nz": self.nz,
            "nt": self.nt,
            "dz_um": self.dz_um,
            "dt_s": self.dt_s,
            "pixel_size_um": self.pixel_size_um,
            "objective": self.objective,
        }


def _grid_lines(values: Sequence[float]) -> Dict[float, int]:
    """Each value's index among the distinct values, where values within the tolerance are one."""
    index: Dict[float, int] = {}
    line = -1
    last = None
    for v in sorted(set(values)):
        if last is None or v - last > _GRID_TOLERANCE_MM:
            line += 1
        last = v
        index[v] = line
    return index


def _row_index(letters: str) -> int:
    n = 0
    for ch in letters:
        n = n * 26 + (ord(ch) - ord("A") + 1)
    return n - 1


def _well(region: dict) -> Well:
    name = str(region.get("name", ""))
    match = _WELL_NAME.match(name)
    if not match:
        raise PlanError(f"This is not a plate run: the region {name!r} is not a well (a well is named like C5).")
    letters, digits = match.group(1).upper(), match.group(2)
    if int(digits) < 1:
        raise PlanError(f"The well {name!r} has no column number.")
    try:
        positions = [(float(p[0]), float(p[1])) for p in (region.get("fovs") or [])]
    except (TypeError, ValueError, IndexError) as e:
        raise PlanError(f"The FOV positions of well {name} cannot be read ({e}).") from e
    if not positions:
        raise PlanError(f"The well {name} has no FOV in {YAML_NAME}.")
    xs = _grid_lines([x for x, _ in positions])
    ys = _grid_lines([y for _, y in positions])
    fovs = tuple(Fov(x, y, xs[x], ys[y]) for x, y in positions)
    return Well(
        name=name,
        row=_row_index(letters),
        col=int(digits) - 1,
        path=f"{letters}/{digits}",
        fovs=fovs,
        grid=(max(xs.values()) + 1, max(ys.values()) + 1),
    )


def _whole(value, least: int, what: str) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise PlanError(f"{YAML_NAME} does not give {what}.") from None
    if n < least:
        raise PlanError(f"{YAML_NAME} gives {what} as {n}.")
    return n


def _number(value, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def load_plan(run_folder: str) -> RunPlan:
    """The plan of the plate run in run_folder. PlanNotReady while the folder has no acquisition.yaml,
    PlanError when it is not a plate run or cannot be read."""
    folder = os.path.abspath(run_folder)
    path = os.path.join(folder, YAML_NAME)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except FileNotFoundError:
        raise PlanNotReady(f"Waiting for {YAML_NAME} in {folder}") from None
    except (OSError, yaml.YAMLError, UnicodeDecodeError) as e:
        raise PlanError(f"{YAML_NAME} cannot be read: {e}") from e
    if not isinstance(data, dict):
        raise PlanError(f"{YAML_NAME} is empty.")

    def section(key: str) -> dict:
        value = data.get(key)
        return value if isinstance(value, dict) else {}

    regions = section("wellplate_scan").get("regions")
    if not isinstance(regions, list) or not regions:
        raise PlanError(
            "This is not a plate run: acquisition.yaml lists no wells (the plate viewer shows Select Wells runs)."
        )
    wells = tuple(_well(r if isinstance(r, dict) else {}) for r in regions)

    channels: List[Channel] = []
    for ch in data.get("channels") or []:
        if not isinstance(ch, dict) or not ch.get("name"):
            continue
        color = ch.get("display_color")
        color = color.upper() if isinstance(color, str) and _COLOR.match(color) else "#FFFFFF"
        channels.append(Channel(str(ch["name"]), color))
    if not channels:
        raise PlanError(f"{YAML_NAME} lists no channel.")

    plate = section("plate")
    rows = max([_whole(plate.get("num_rows") or 0, 0, "the plate's rows")] + [w.row + 1 for w in wells])
    cols = max([_whole(plate.get("num_cols") or 0, 0, "the plate's columns")] + [w.col + 1 for w in wells])

    acquisition, objective, z_stack, time_series = (
        section("acquisition"),
        section("objective"),
        section("z_stack"),
        section("time_series"),
    )
    return RunPlan(
        folder=folder,
        name=str(acquisition.get("experiment_id") or os.path.basename(folder)),
        rows=rows,
        cols=cols,
        wells=wells,
        channels=tuple(channels),
        nz=_whole(z_stack.get("nz"), 1, "the number of z planes"),
        nt=_whole(time_series.get("nt"), 1, "the number of time points"),
        dz_um=_number(z_stack.get("delta_z_mm"), 0.0) * 1000.0,
        dt_s=_number(time_series.get("delta_t_s"), 0.0),
        pixel_size_um=_number(objective.get("pixel_size_um"), 0.0),
        objective=str(objective.get("name") or ""),
        fov_index=tuple((wi, fi) for wi, w in enumerate(wells) for fi in range(len(w.fovs))),
    )
