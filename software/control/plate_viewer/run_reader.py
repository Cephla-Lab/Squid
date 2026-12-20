"""What a run's folder says: the plan (acquisition.yaml), the planes, and pictures made from them.

A run is shown as a plate when its regions are the wells of one, and as a list of regions otherwise (the
flexible tab's positions; the wellplate tab's regions under other names than wells). Where its planes are is a
separate matter, read from the disk: Squid has two folder layouts (see fov_dir).

Nothing here writes to the folder, and nothing imports the rest of Squid: the viewer's process starts fast and
runs without a microscope's configuration.
"""

import json
import logging
import os
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass, replace
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
import yaml

log = logging.getLogger(__name__)

YAML_NAME = "acquisition.yaml"
PLATE_NAME = "plate.ome.zarr"
REGIONS_NAME = "zarr"  # the folder of a run Squid does not save as a plate
SIX_D_NAME = "acquisition.zarr"  # in a region's folder: every FOV of the region in one array (Squid's 6D option)
MAX_PLATE = (32, 48)  # rows and columns of the largest plate (1536 wells): a name beyond it is not a well
# Squid's previews, arrays next to a FOV's images (control.core.zarr_writer): of every time point and channel the
# middle z plane, and the max over z, several times smaller.
PREVIEW_MIDDLE = "preview_middle"
PREVIEW_MIP = "preview_mip"
_GRID_TOLERANCE_MM = 0.001  # FOV positions closer than this are on the same grid line
_WELL_NAME = re.compile(r"^([A-Za-z]+)(\d+)$")
_COLOR = re.compile(r"^#[0-9A-Fa-f]{6}$")


class PlanNotReady(Exception):
    """The run folder has no acquisition.yaml (yet)."""


class PlanError(Exception):
    """The run in the folder cannot be shown. The message is shown on the page."""


@dataclass(frozen=True)
class Fov:
    x_mm: float
    y_mm: float
    gx: int  # column in the well's grid of FOVs, 0 at the left (smallest stage x)
    gy: int  # row in that grid, 0 at the top (smallest stage y)


@dataclass(frozen=True)
class Well:
    """A region of the run: a well of the plate, or a region of a run that is shown as a list."""

    name: str  # as Squid names the region, e.g. "C5", "R0", "manual1"
    row: Optional[int]  # 0 for row A; None in a list of regions
    col: Optional[int]  # 0 for column 1; None in a list of regions
    path: str  # its folder under plate.ome.zarr, e.g. "C/5": the name's letters, then the rest (Squid's split)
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
    kind: str  # "plate": the regions are wells, shown on the plate; "regions": shown as a list
    rows: int  # of the plate; 0 for a list of regions
    cols: int
    wells: Tuple[Well, ...]  # the regions, in the order they are imaged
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
    def regions_dir(self) -> str:
        return os.path.join(self.folder, REGIONS_NAME)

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
            "kind": self.kind,
            "plate": {"rows": self.rows, "cols": self.cols} if self.kind == "plate" else None,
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


def _plate_place(name: str) -> Optional[Tuple[int, int]]:
    """(row, column) from 0 of the well of that name, or None when no plate has such a well."""
    match = _WELL_NAME.match(name)
    if not match:
        return None
    row, col = _row_index(match.group(1).upper()), int(match.group(2)) - 1
    return (row, col) if 0 <= row < MAX_PLATE[0] and 0 <= col < MAX_PLATE[1] else None


def _plate_path(name: str) -> str:
    """The region's folder under plate.ome.zarr, as Squid makes it (control.utils.parse_well_id): the name in
    capitals, its letters, then every other character."""
    upper = name.upper()
    return "".join(ch for ch in upper if ch.isalpha()) + "/" + "".join(ch for ch in upper if not ch.isalpha())


def _region(region: dict, as_well: bool) -> Well:
    name = str(region.get("name", ""))
    rest = _plate_path(name).split("/")[1]
    if not name or name in (".", "..") or rest in (".", "..") or any(ch in name for ch in ("/", chr(92), chr(0))):
        raise PlanError(f"The region name {name!r} cannot be a folder's name.")
    try:
        positions = [(float(p[0]), float(p[1])) for p in (region.get("fovs") or [])]
    except (TypeError, ValueError, IndexError) as e:
        raise PlanError(f"The FOV positions of {name} cannot be read ({e}).") from e
    if not positions:
        raise PlanError(f"{name} has no FOV in {YAML_NAME}.")
    xs = _grid_lines([x for x, _ in positions])
    ys = _grid_lines([y for _, y in positions])
    fovs = tuple(Fov(x, y, xs[x], ys[y]) for x, y in positions)
    row, col = _plate_place(name) if as_well else (None, None)
    grid = (max(xs.values()) + 1, max(ys.values()) + 1)
    return Well(name=name, row=row, col=col, path=_plate_path(name), fovs=fovs, grid=grid)


def well_places(well: Well, pixel_size_um: float, height: int, width: int) -> Tuple[List[Tuple[int, int]], bool]:
    """Where each FOV's top left corner goes in one picture of the whole well, as (x, y) in frame pixels, and
    whether that is to scale. To scale means by the stage positions, so that FOVs that overlap do so in the
    picture. It is used when it gives a tiling: FOVs that lie between half a frame and a frame apart, along x and
    along y. FOVs with room between them, and a pixel size that is missing or wrong, are put side by side in
    their grid places instead, where a picture to scale would be mostly empty or a pile."""
    side_by_side = [(f.gx * width, f.gy * height) for f in well.fovs]
    if pixel_size_um > 0:
        x0, y0 = min(f.x_mm for f in well.fovs), min(f.y_mm for f in well.fovs)
        per_mm = 1000.0 / pixel_size_um
        to_scale = [(round((f.x_mm - x0) * per_mm), round((f.y_mm - y0) * per_mm)) for f in well.fovs]
        spans = [(max(p[i] for p in to_scale), max(p[i] for p in side_by_side)) for i in (0, 1)]
        if all(0.5 * apart <= span <= 1.05 * apart for span, apart in spans):
            return to_scale, True
    return side_by_side, False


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
    """The plan of the run in run_folder. PlanNotReady while the folder has no acquisition.yaml, PlanError when
    it cannot be read or shown."""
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

    def listed(key: str, under: str) -> list:
        value = section(key).get(under)
        return [r if isinstance(r, dict) else {} for r in value] if isinstance(value, list) else []

    # The wellplate tab writes its regions (wells, or regions drawn or loaded) as wellplate_scan.regions, the
    # flexible tab its positions as flexible_scan.positions.
    of_wellplate_tab = listed("wellplate_scan", "regions")
    regions = of_wellplate_tab or listed("flexible_scan", "positions")
    if not regions:
        raise PlanError(f"{YAML_NAME} lists no well or region to image.")
    # Squid also lists a region whose every FOV lies outside the stage's travel, without FOVs: nothing is imaged
    # there, and it is left out here.
    regions = [r for r in regions if r.get("fovs")] or regions[:1]
    is_plate = bool(of_wellplate_tab) and all(_plate_place(str(r.get("name", ""))) for r in regions)
    wells = tuple(_region(r, as_well=is_plate) for r in regions)
    if os.path.isdir(os.path.join(folder, REGIONS_NAME, wells[0].name, SIX_D_NAME)):
        raise PlanError(
            "This run was saved as one array per region (Squid's 6D option). "
            "The plate viewer shows runs saved as one array per FOV."
        )

    channels: List[Channel] = []
    for ch in data.get("channels") or []:
        if not isinstance(ch, dict) or not ch.get("name"):
            continue
        color = ch.get("display_color")
        color = color.upper() if isinstance(color, str) and _COLOR.match(color) else "#FFFFFF"
        channels.append(Channel(str(ch["name"]), color))
    if not channels:
        raise PlanError(f"{YAML_NAME} lists no channel.")

    rows = cols = 0
    if is_plate:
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
        kind="plate" if is_plate else "regions",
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


# ---------------------------------------------------------------------------------------------------------
# Planes
# ---------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ArrayLayout:
    """How a FOV's array (t, c, z, y, x) is laid out in files. Every FOV of a run has the same layout."""

    height: int
    width: int
    dtype: str
    sharded: bool  # the file of a plane is written more than once (Balanced and Best compression)
    c_per_file: int  # channels that share a file
    tiles: Tuple[int, int]  # files per plane along (y, x)
    preview_step: int = 0  # the run has previews with sides this many times shorter than a plane (0: none)
    preview_mip: bool = False  # and among them the max projections
    by_region: bool = False  # the FOVs' folders are the regions' ones, not the plate's (see fov_dir)

    @property
    def live(self) -> bool:
        """True when each plane is one file that appears once, whole: the run can be followed while it runs."""
        return not self.sharded and self.c_per_file == 1 and self.tiles == (1, 1)


def read_layout(array_dir: str) -> Optional[ArrayLayout]:
    """The layout of the array in array_dir, or None while its zarr.json is absent or not readable."""
    try:
        with open(os.path.join(array_dir, "zarr.json"), "r", encoding="utf-8") as f:
            meta = json.load(f)
        shape = meta["shape"]
        chunk = meta["chunk_grid"]["configuration"]["chunk_shape"]
        if len(shape) != 5 or len(chunk) != 5:
            return None
        height, width = int(shape[3]), int(shape[4])
        dtype = str(meta["data_type"])
        group = os.path.dirname(array_dir)
        step = _preview_step(os.path.join(group, PREVIEW_MIDDLE), height, width, dtype)
        return ArrayLayout(
            height=height,
            width=width,
            dtype=dtype,
            sharded=any(c.get("name") == "sharding_indexed" for c in meta.get("codecs", [])),
            c_per_file=max(1, int(chunk[1])),
            tiles=(-(-height // int(chunk[3])), -(-width // int(chunk[4]))),
            preview_step=step,
            preview_mip=step > 0 and _preview_step(os.path.join(group, PREVIEW_MIP), height, width, dtype) == step,
        )
    except (OSError, ValueError, KeyError, TypeError, IndexError, ZeroDivisionError):
        return None


def _preview_step(preview_dir: str, height: int, width: int, dtype: str) -> int:
    """How many times shorter the sides of the previews in preview_dir are than height x width, or 0 when there
    are none the viewer can use: the same counts as the planes, one picture per time point and channel, each one
    file that is written once. Squid makes these arrays before the planes' own, so they are there whenever the
    planes' layout can be read."""
    try:
        with open(os.path.join(preview_dir, "zarr.json"), "r", encoding="utf-8") as f:
            meta = json.load(f)
        shape = [int(n) for n in meta["shape"]]
        step = height // shape[3]
        usable = (
            len(shape) == 5
            and shape[2] == 1
            and step > 1
            and shape[3:] == [height // step, width // step]
            and [int(n) for n in meta["chunk_grid"]["configuration"]["chunk_shape"]] == [1, 1, 1] + shape[3:]
            and not any(c.get("name") == "sharding_indexed" for c in meta.get("codecs", []))
            and str(meta["data_type"]) == dtype
        )
        return step if usable else 0
    except (OSError, ValueError, KeyError, TypeError, IndexError, ZeroDivisionError, AttributeError):
        return 0


def fov_dir(plan: RunPlan, by_region: bool, well_i: int, fov: int) -> str:
    """The folder of a FOV's arrays. Squid has two layouts, and which one a run has is read from the disk:

    - the plate's: plate.ome.zarr/<letters>/<the rest>/<fov>, for a run of selected wells. A run of the flexible
      tab is saved so too when the wellplate tab's scan mode was left at Select Wells (R0 is then R/0).
    - the regions': zarr/<region>/fov_<fov>.ome.zarr, for every other run.
    """
    well = plan.wells[well_i]
    if by_region:
        return os.path.join(plan.regions_dir, well.name, f"fov_{fov}.ome.zarr")
    return os.path.join(plan.plate_dir, *well.path.split("/"), str(fov))


def array_dir(plan: RunPlan, layout: ArrayLayout, well_i: int, fov: int, name: str = "0") -> str:
    """The folder of one of a FOV's arrays: its planes ("0"), or one of its previews."""
    return os.path.join(fov_dir(plan, layout.by_region, well_i, fov), name)


def plane_file(plan: RunPlan, layout: ArrayLayout, well_i: int, fov: int, t: int, c: int, z: int) -> str:
    """The file whose existence stands for the plane: the plane's own file, or the last written of its files."""
    return os.path.join(
        array_dir(plan, layout, well_i, fov),
        "c",
        str(t),
        str(c // layout.c_per_file),
        str(z),
        str(layout.tiles[0] - 1),
        str(layout.tiles[1] - 1),
    )


def preview_file(plan: RunPlan, layout: ArrayLayout, name: str, well_i: int, fov: int, t: int, c: int) -> str:
    """The file of a stack's picture in the preview array of that name."""
    return os.path.join(array_dir(plan, layout, well_i, fov, name), "c", str(t), str(c), "0", "0", "0")


class PlaneReader:
    """Reads planes of a run with TensorStore (the library that wrote them). Safe to use from several threads."""

    MAX_OPEN_ARRAYS = 256

    def __init__(self, plan: RunPlan):
        self._plan = plan
        self._layout: Optional[ArrayLayout] = None
        self._arrays: "OrderedDict[Tuple[int, int, str], object]" = OrderedDict()  # by well, fov, array name
        self._lock = threading.Lock()

    def layout(self) -> Optional[ArrayLayout]:
        """The run's array layout, from the first array found in the run's folder; None before the first image."""
        if self._layout is None:
            self._layout = self._find_layout()
        return self._layout

    def _find_layout(self) -> Optional[ArrayLayout]:
        def folders(path: str) -> List[str]:
            try:
                return sorted(e.path for e in os.scandir(path) if e.is_dir())
            except OSError:
                return []

        plan = self._plan
        # The plan's first FOV is the first to be imaged; then any FOV on disk, should a run start elsewhere.
        in_plate = [fov_dir(plan, False, 0, 0)]
        in_plate += [fov for row in folders(plan.plate_dir) for well in folders(row) for fov in folders(well)]
        in_regions = [fov_dir(plan, True, 0, 0)]
        in_regions += [fov for region in folders(plan.regions_dir) for fov in folders(region)]
        for by_region, fovs in ((False, in_plate), (True, in_regions)):
            for fov in fovs:
                layout = read_layout(os.path.join(fov, "0"))
                if layout is not None:
                    return replace(layout, by_region=by_region)
        return None

    def _array(self, well_i: int, fov: int, name: str = "0"):
        key = (well_i, fov, name)
        with self._lock:
            array = self._arrays.get(key)
            if array is not None:
                self._arrays.move_to_end(key)
                return array
        import tensorstore

        path = array_dir(self._plan, self._layout, well_i, fov, name)
        spec = {"driver": "zarr3", "kvstore": {"driver": "file", "path": path}}
        array = tensorstore.open(spec, read=True).result()
        with self._lock:
            self._arrays[key] = array
            while len(self._arrays) > self.MAX_OPEN_ARRAYS:
                self._arrays.popitem(last=False)
        return array

    def read(self, well_i: int, fov: int, t: int, c: int, z: int) -> Optional[np.ndarray]:
        """The plane as a 2D array, or None when it was not imaged: its file is absent, or it holds only zeros
        (what a plane that was never written reads as)."""
        return self.read_many([(well_i, fov, t, c, z)])[0]

    def read_many(self, planes: Sequence[Tuple[int, int, int, int, int]]) -> List[Optional[np.ndarray]]:
        """The planes (well, fov, t, c, z) as read() gives them, in the order asked. Every read is started before
        the first is waited for, so TensorStore reads and decodes them side by side: several times faster than
        one after another. All of them are in memory at once: the caller keeps the list short."""
        layout = self.layout()
        if layout is None:
            return [None] * len(planes)
        return self._read_many(planes, "0", lambda *plane: plane_file(self._plan, layout, *plane))

    def read_previews(self, name: str, stacks: Sequence[Tuple[int, int, int, int]]) -> List[Optional[np.ndarray]]:
        """The pictures of the stacks (well, fov, t, c) in the preview array of that name (PREVIEW_MIDDLE or
        PREVIEW_MIP), in the order asked and read side by side as read_many() does. None for a stack that has
        none: the run has no such previews, the stack is not imaged or not complete, its picture is missing or
        holds only zeros. The caller then makes a picture from a plane."""
        layout = self.layout()
        if layout is None or not (layout.preview_mip if name == PREVIEW_MIP else layout.preview_step):
            return [None] * len(stacks)
        return self._read_many(
            [(*stack, 0) for stack in stacks],
            name,
            lambda well_i, fov, t, c, z: preview_file(self._plan, layout, name, well_i, fov, t, c),
        )

    def _read_many(self, planes, name: str, file_of) -> List[Optional[np.ndarray]]:
        out: List[Optional[np.ndarray]] = [None] * len(planes)
        started = []
        for i, (well_i, fov, t, c, z) in enumerate(planes):
            if not os.path.isfile(file_of(well_i, fov, t, c, z)):
                continue
            try:
                started.append((i, self._array(well_i, fov, name)[t, c, z, :, :].read()))
            except Exception as e:  # TensorStore raises its own errors; a plane that cannot be read is not shown
                log.warning("plane %s could not be read: %s", tuple(planes[i]), e)
        for i, future in started:
            try:
                plane = np.asarray(future.result())
            except Exception as e:
                log.warning("plane %s could not be read: %s", tuple(planes[i]), e)
                continue
            if plane.any():
                out[i] = plane
        return out

    def close(self) -> None:
        with self._lock:
            self._arrays.clear()


# ---------------------------------------------------------------------------------------------------------
# Pictures made from a plane
# ---------------------------------------------------------------------------------------------------------


def _as_uint16(plane: np.ndarray) -> np.ndarray:
    if plane.dtype == np.uint16:
        return plane
    if plane.dtype == np.uint8:
        return plane.astype(np.uint16)
    return np.clip(plane, 0, 65535).astype(np.uint16)


def bin_mean(plane: np.ndarray, step: int) -> np.ndarray:
    """The plane as uint16 with step x step blocks averaged (an incomplete block at an edge is dropped)."""
    plane = _as_uint16(plane)
    height, width = plane.shape
    if step <= 1 or height < step or width < step:
        return plane
    h, w = height // step, width // step
    blocks = plane[: h * step, : w * step].reshape(h, step, w, step)
    area = step * step
    return ((blocks.sum(axis=(1, 3), dtype=np.uint32) + area // 2) // area).astype(np.uint16)


def histogram(plane: np.ndarray) -> Tuple[List[int], int]:
    """(counts, bin width in camera counts): 256 bins of 1 for 8-bit, 4096 bins of 16 otherwise."""
    if plane.dtype == np.uint8:
        return np.bincount(plane.ravel(), minlength=256).tolist(), 1
    return np.bincount(_as_uint16(plane).ravel() >> 4, minlength=4096).tolist(), 16


def thumbnail(plane: np.ndarray, size: int = 64) -> np.ndarray:
    """The plane averaged down by a whole factor so that its longest side is at most size."""
    return bin_mean(plane, -(-max(plane.shape) // size))
