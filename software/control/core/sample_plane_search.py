"""Find the plane of a sample that sits at an unknown height above a reference plane, by image contrast.

For cells on a gel: laser AF locks on the coverslip, but the gel is not the same thickness everywhere, so the
cells are some tens of um above the glass, at a height that changes over the well. The search steps z up from the
reference plane, scores each frame with a focus metric, and takes the sharpest plane.

This module holds what needs no hardware: the metric, the search over heights (it is given a function that
moves z and returns the metric there), the prediction of a FOV's height from the FOVs already found near it, and
the per-FOV record. MultiPointWorker supplies the moves and the frames.

Heights are in um above the reference plane: where z is when the search starts (after laser AF, when that is on).
"""

import csv
import dataclasses
import math
import os
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np

import squid.logging

_log = squid.logging.get_logger(__name__)

# Outcomes of a search.
FOUND = "found"
ABOVE_RANGE = "above_range"  # sharpest at the top of the range: the sample is there or higher
BELOW_RANGE = "below_range"  # sharpest at the bottom of the range: the sample is there or lower
NO_CONTRAST = "no_contrast"  # no plane stands out: nothing to focus on in this FOV


def focus_metric(image: np.ndarray, binning: int = 4) -> float:
    """Brenner gradient of the binned image: larger is sharper.

    The frame is averaged in binning x binning blocks, then the squared difference of pixels two apart is
    averaged, in x and in y. The binning removes pixel noise and makes it cheap (about 12 ms for a 2084 x 2084
    frame). A colour frame is averaged over its channels first.
    """
    if image.ndim == 3:
        image = image.mean(axis=2)
    binning = max(1, int(binning))
    h = (image.shape[0] // binning) * binning
    w = (image.shape[1] // binning) * binning
    if h < 3 * binning or w < 3 * binning:
        raise ValueError(f"Image {image.shape} is too small for the focus metric with binning {binning}")
    d = image[:h, :w].astype(np.float32).reshape(h // binning, binning, w // binning, binning).mean(axis=(1, 3))
    return float(((d[:, 2:] - d[:, :-2]) ** 2).mean() + ((d[2:, :] - d[:-2, :]) ** 2).mean())


@dataclass(frozen=True)
class SamplePlaneSearchParams:
    """The search range and steps, in um above the reference plane."""

    min_um: float = -6.0  # lowest height looked at
    max_um: float = 150.0  # highest height looked at: the objective must be free to go this far up
    step_um: float = 6.0  # coarse step: at most about two thirds of the width of the focus peak
    fine_step_um: float = 2.0  # step of the second pass around the coarse peak; 0: no second pass
    window_um: float = 12.0  # with a height predicted from nearby FOVs, look this far either side of it first
    min_peak_ratio: float = 1.5  # sharpest plane / typical plane: below this the FOV has nothing to focus on
    # A peak found in the window is taken only if it is at least this fraction as sharp as the peaks of the FOVs
    # the prediction came from. A weaker one may be a second, fainter layer (cells left on the glass under the
    # edge of a gel), so the whole range is searched.
    window_min_relative_peak: float = 0.5
    binning: int = 4  # of the focus metric
    # With a height the FOVs around agree on (they lie on a plane), three frames this far apart around it take
    # the place of the window: the peak must be between them and about as sharp as theirs. 0: always the window.
    check_step_um: float = 3.0
    # Before a region is imaged, the whole range is searched at FOVs about this far apart, so that every FOV
    # has a height to start from on all sides. 0: no survey, each FOV starts from the ones imaged before it.
    survey_spacing_mm: float = 5.0
    # The survey is there to show the whole sample within minutes. A region (a well) that would have more
    # survey FOVs than this at that spacing has them spread further apart. 0: no limit.
    survey_max_per_region: int = 9
    # The channel the sample is found in, by name: one of the acquisition's, or any other of the objective (it
    # is then used for the search alone, and not saved). Empty: the first channel of the acquisition.
    channel: str = ""

    def problem(self) -> Optional[str]:
        """Why a search with these settings cannot run, or None."""
        values = (
            self.min_um,
            self.max_um,
            self.step_um,
            self.fine_step_um,
            self.window_um,
            self.min_peak_ratio,
            self.window_min_relative_peak,
            self.check_step_um,
            self.survey_spacing_mm,
        )
        if not isinstance(self.channel, str):
            return f"The sample plane search channel must be a channel's name, got {self.channel!r}."
        if not all(math.isfinite(v) for v in values):
            return "The sample plane search settings must be numbers."
        if self.step_um <= 0:
            return f"The sample plane search step must be above 0, got {self.step_um} um."
        if self.max_um - self.min_um < 3 * self.step_um:
            return (
                f"The sample plane search range ({self.min_um:g} to {self.max_um:g} um) must hold at least "
                f"4 steps of {self.step_um:g} um."
            )
        if self.fine_step_um < 0 or self.fine_step_um >= self.step_um:
            return (
                f"The fine step ({self.fine_step_um:g} um) must be below the search step ({self.step_um:g} um), "
                "or 0 for no fine pass."
            )
        if self.window_um < self.step_um:
            return f"The search window ({self.window_um:g} um) must be at least one step ({self.step_um:g} um)."
        if self.min_peak_ratio <= 1:
            return f"The minimum peak ratio must be above 1, got {self.min_peak_ratio:g}."
        if not 0 <= self.window_min_relative_peak <= 1:
            return f"The window's minimum relative peak must be from 0 to 1, got {self.window_min_relative_peak:g}."
        if self.binning < 1:
            return f"The focus metric binning must be at least 1, got {self.binning}."
        if self.check_step_um < 0 or self.check_step_um > self.step_um:
            return (
                f"The check step ({self.check_step_um:g} um) must be from 0 (no check) to the search step "
                f"({self.step_um:g} um)."
            )
        if self.survey_spacing_mm < 0:
            return f"The survey spacing must be 0 (no survey) or above, got {self.survey_spacing_mm:g} mm."
        if self.survey_max_per_region < 0:
            return (
                "The most survey FOVs in a well or region must be 0 (no limit) or above, got "
                f"{self.survey_max_per_region}."
            )
        return None

    def as_dict(self) -> dict:
        """For acquisition.yaml and saved settings."""
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, value) -> "SamplePlaneSearchParams":
        """From as_dict(); a missing setting takes this computer's default. Raises ValueError on a value that
        is not a setting, is not a number, or that the search cannot run with."""
        if not isinstance(value, dict):
            raise ValueError(f"Invalid sample plane search settings '{value}': expected a mapping")
        names = {f.name: f.type for f in dataclasses.fields(cls)}
        unknown = sorted(set(value) - set(names))
        if unknown:
            raise ValueError(f"Unknown sample plane search settings: {', '.join(unknown)}")
        settings = {}
        for name, raw in value.items():
            if names[name] in (str, "str"):
                if not isinstance(raw, str):
                    raise ValueError(f"Invalid sample plane search setting {name}: '{raw}' is not a name")
                settings[name] = raw.strip()
                continue
            if isinstance(raw, bool) or not isinstance(raw, (int, float)):
                raise ValueError(f"Invalid sample plane search setting {name}: '{raw}' is not a number")
            settings[name] = int(raw) if names[name] in (int, "int") else float(raw)
        params = dataclasses.replace(default_params(), **settings)
        problem = params.problem()
        if problem:
            raise ValueError(problem)
        return params

    def grid_um(self) -> np.ndarray:
        """The coarse heights: from min_um up in steps, the last one at or below max_um."""
        n = int(math.floor((self.max_um - self.min_um) / self.step_um + 1e-9))
        return self.min_um + self.step_um * np.arange(n + 1)


def default_params() -> SamplePlaneSearchParams:
    """The settings of this computer: the SAMPLE_PLANE_SEARCH_* values, which its configuration file can set."""
    import control._def

    return SamplePlaneSearchParams(
        min_um=float(control._def.SAMPLE_PLANE_SEARCH_MIN_UM),
        max_um=float(control._def.SAMPLE_PLANE_SEARCH_MAX_UM),
        step_um=float(control._def.SAMPLE_PLANE_SEARCH_STEP_UM),
        fine_step_um=float(control._def.SAMPLE_PLANE_SEARCH_FINE_STEP_UM),
    )


def parse_saved(value) -> Optional[SamplePlaneSearchParams]:
    """A saved autofocus.sample_plane_search value: missing, null or false is off, true is on with this
    computer's defaults, a mapping is on with those settings. Raises ValueError on anything else."""
    if value is None or value is False:
        return None
    if value is True:
        return default_params()
    return SamplePlaneSearchParams.from_dict(value)


@dataclass
class SamplePlaneSearchResult:
    outcome: str
    # Where to image, um above the reference plane: the peak, or the end of the range it lies beyond. None when
    # the FOV has no contrast: the caller decides (the predicted height, or the reference plane).
    height_um: Optional[float]
    peak_ratio: float  # sharpest plane / typical plane of the frames taken (a window has less background)
    # The metric at the peak, estimated from the coarse frames around it (at the end of the range: the frame there).
    peak_metric: float = float("nan")
    predicted_um: Optional[float] = None  # the height the search was started around, if any
    used_window: bool = False  # the answer came from the window around the prediction, without the full range
    used_check: bool = False  # the answer came from the three frames around a prediction the FOVs around agree on
    # Every frame taken, in the order taken.
    heights_um: List[float] = field(default_factory=list)
    metrics: List[float] = field(default_factory=list)

    @property
    def n_frames(self) -> int:
        return len(self.heights_um)

    @property
    def method(self) -> str:
        """What gave the answer: "check", "window", or "full" (the whole range)."""
        return "check" if self.used_check else "window" if self.used_window else "full"


def _peak_of_three(below: float, peak: float, above: float) -> Tuple[float, float]:
    """The peak of three equally spaced values: its position in steps from the middle one (-0.5 to 0.5), and
    its height.

    A parabola through their logarithms: exact for a Gaussian peak, and closer than a parabola through the
    values themselves for the peaked curves a focus metric gives.
    """
    values = np.maximum(np.array([below, peak, above], dtype=float), 1e-30)
    a, b, c = np.log(values)
    curvature = a - 2 * b + c
    if not curvature < 0:
        return 0.0, float(peak)
    offset = float(np.clip(0.5 * (a - c) / curvature, -0.5, 0.5))
    return offset, float(np.exp(b - 0.25 * (a - c) * offset))


@dataclass(frozen=True)
class Prediction:
    """Where nearby FOVs say the sample is, and how sharp their peaks were."""

    height_um: float
    peak_metric: float = float("nan")  # nan: not known, a peak in the window is not compared with it
    # The FOVs around lie on a plane (or this FOV was found before): good to a um or two, so a check will do.
    confident: bool = False


def search_sample_plane(
    measure: Callable[[float], float],
    params: SamplePlaneSearchParams,
    prediction: Optional[Prediction] = None,
) -> SamplePlaneSearchResult:
    """Find the height of the sharpest plane.

    measure(height_um) moves z to that height above the reference plane and returns the focus metric of a frame
    taken there. Heights are asked for in rising order within each pass (the window, the rest of the range, the
    fine pass), so a pass is one upward sweep.

    Without a prediction the whole range is measured and the sharpest plane of all is taken. The search does not
    stop at the first peak: a FOV can have a fainter layer below the sample (cells left on the glass under the
    edge of a gel).

    With a prediction, the coarse heights within window_um of it are measured first, and a peak at the edge of
    them is followed a step at a time. The peak found this way is taken if it is inside the range, stands out,
    and is about as sharp as the peaks of the FOVs the prediction came from. Otherwise the rest of the range is
    measured too, and the answer is the same as without a prediction.
    """
    grid = params.grid_um()
    top = len(grid) - 1
    measured: Dict[int, float] = {}
    result = SamplePlaneSearchResult(outcome=NO_CONTRAST, height_um=None, peak_ratio=float("nan"))
    if prediction is not None and math.isfinite(prediction.height_um):
        result.predicted_um = float(prediction.height_um)

    def take(height_um: float) -> float:
        value = float(measure(float(height_um)))
        result.heights_um.append(float(height_um))
        result.metrics.append(value)
        return value

    def take_grid(index: int) -> None:
        measured[index] = take(grid[index])

    def sharpest() -> int:
        return max(measured, key=measured.get)

    def has_contrast(background: float) -> bool:
        peak = measured[sharpest()]
        result.peak_ratio = peak / background if background > 0 else float("inf")
        return math.isfinite(peak) and result.peak_ratio >= params.min_peak_ratio

    def peak_at(index: int) -> Tuple[float, float]:
        """Height and metric of the peak at a coarse height that has a measured height either side."""
        offset, metric = _peak_of_three(measured[index - 1], measured[index], measured[index + 1])
        return float(grid[index] + params.step_um * offset), metric

    if (
        result.predicted_um is not None
        and prediction.confident
        and params.check_step_um > 0
        and math.isfinite(prediction.peak_metric)
    ):
        checked = _check(take, result.predicted_um, prediction.peak_metric, params)
        if checked is not None:
            result.outcome, result.used_check = FOUND, True
            result.height_um, result.peak_metric = checked
            result.peak_ratio = max(result.metrics) / min(result.metrics) if min(result.metrics) > 0 else float("inf")
            return result

    peak_index: Optional[int] = None
    if result.predicted_um is not None:
        centre = int(round((float(np.clip(result.predicted_um, grid[0], grid[-1])) - grid[0]) / params.step_um))
        half = max(1, int(math.ceil(params.window_um / params.step_um - 1e-9)))
        low, high = max(0, centre - half), min(top, centre + half)
        for index in range(low, high + 1):
            take_grid(index)
        # Follow a peak at the edge of the window, for no more than the width of the window again.
        for _ in range(2 * half):
            k = sharpest()
            if k == high and high < top:
                high += 1
                take_grid(high)
            elif k == low and low > 0:
                low -= 1
                take_grid(low)
            else:
                break
        k = sharpest()
        # A peak at the end of the range is a bound, not a peak: the whole range decides. A window has little
        # background in it, so its dimmest frame stands in for the typical one.
        if low < k < high and has_contrast(min(measured.values())):
            expected = prediction.peak_metric
            if not math.isfinite(expected) or peak_at(k)[1] >= params.window_min_relative_peak * expected:
                peak_index = k
                result.used_window = True

    if peak_index is None:
        for index in range(top + 1):
            if index not in measured:
                take_grid(index)
        if not has_contrast(float(np.median(list(measured.values())))):
            return result
        peak_index = sharpest()

    if peak_index == top:
        result.outcome, result.height_um, result.peak_metric = ABOVE_RANGE, float(grid[top]), measured[top]
        return result
    if peak_index == 0:
        result.outcome, result.height_um, result.peak_metric = BELOW_RANGE, float(grid[0]), measured[0]
        return result

    result.outcome = FOUND
    result.height_um, result.peak_metric = peak_at(peak_index)
    if params.fine_step_um > 0:
        result.height_um = _fine_pass(take, result.height_um, params)
    return result


_CHECK_MAX_FOLLOW = 2  # frames a check may add to follow a peak that is not between its three


def _check(
    take: Callable[[float], float], predicted_um: float, expected_metric: float, params: SamplePlaneSearchParams
) -> Optional[Tuple[float, float]]:
    """Three frames around a height the FOVs around agree on. Returns the peak's height and metric, or None when
    the sample is not there: no peak between the frames (also after following it two frames further), or one
    much less sharp than the peaks of the FOVs around, which is some other layer or an empty FOV."""
    step = params.check_step_um
    centre = float(np.clip(predicted_um, params.min_um + step, params.max_um - step))
    heights = [centre - step, centre, centre + step]
    values = [take(h) for h in heights]
    for _ in range(_CHECK_MAX_FOLLOW + 1):
        k = int(np.argmax(values))
        if 0 < k < len(values) - 1:
            offset, metric = _peak_of_three(values[k - 1], values[k], values[k + 1])
            if not metric >= params.window_min_relative_peak * expected_metric:
                return None
            return float(heights[k] + step * offset), metric
        if len(values) == 3 + _CHECK_MAX_FOLLOW:
            return None
        if k == 0:
            below = heights[0] - step
            if below < params.min_um - 1e-9:
                return None
            # Going back down for one frame costs a backlash move; it is rare (the prediction was high).
            heights.insert(0, below)
            values.insert(0, take(below))
        else:
            above = heights[-1] + step
            if above > params.max_um + 1e-9:
                return None
            heights.append(above)
            values.append(take(above))
    return None


def _fine_pass(take: Callable[[float], float], coarse_um: float, params: SamplePlaneSearchParams) -> float:
    """A second sweep in fine steps across the coarse peak. Returns the refined height."""
    fine = params.fine_step_um
    # Far enough either side to hold the peak wherever it is within half a coarse step, plus a point beyond it.
    half = int(math.ceil(params.step_um / 2 / fine - 1e-9)) + 1
    heights = [coarse_um + fine * j for j in range(-half, half + 1)]
    heights = [h for h in heights if params.min_um - 1e-9 <= h <= params.max_um + 1e-9]
    if len(heights) < 3:
        return coarse_um
    values = [take(h) for h in heights]
    k = int(np.argmax(values))
    if k == 0 or k == len(values) - 1:
        return float(heights[k])
    return float(heights[k] + fine * _peak_of_three(values[k - 1], values[k], values[k + 1])[0])


class HeightPredictor:
    """Predicts a FOV's sample height from the FOVs already searched: the gel surface changes slowly, so a FOV is
    almost always within a few um of the ones next to it.

    A FOV found before (at an earlier time point, or in the survey) predicts itself. Otherwise the nearest found
    FOVs of the same region within radius_mm predict it: by the plane through them when they lie on one (the
    surface of a gel is a slope, which a median lags behind), else by the nearest one when it is within near_mm
    (the FOV next door), else by their median. All but the median are "confident": good enough for a check.

    A FOV with no found FOV near it in its region (the first FOV of a well that the survey did not visit) starts
    from the nearest found FOVs wherever they are: the gels of a plate are often about as thick as each other.
    That is a place to start, not a confident prediction: the heights around it are measured, and the rest of
    the range too unless they hold a peak about as sharp as those FOVs had. When the well is different, nothing
    is lost: the frames of the window are frames of the whole range.

    Only FOVs with a peak predict: one whose sample is beyond the range, or that has no contrast, says nothing
    sure about the height, and takes back what the FOV said before.
    """

    _SAME_PLACE_MM = 0.02

    def __init__(
        self,
        radius_mm: float = 3.0,
        max_neighbours: int = 3,
        plane_neighbours: int = 8,
        plane_tolerance_um: float = 3.0,
        near_mm: float = 1.5,
    ):
        self._radius_mm = radius_mm
        self._max_neighbours = max_neighbours
        self._plane_neighbours = plane_neighbours
        self._plane_tolerance_um = plane_tolerance_um
        self._near_mm = near_mm
        # region -> key -> (x, y, height, peak metric). The key is the FOV's index, or ("map", n) for a point of
        # a map loaded from another acquisition, whose FOV indices may differ.
        self._found: Dict[str, Dict[object, Tuple[float, float, float, float]]] = {}

    def add(self, region_id, fov: int, x_mm: float, y_mm: float, result: SamplePlaneSearchResult) -> None:
        fovs = self._found.setdefault(str(region_id), {})
        # What this place said in a loaded map is replaced by what it says now.
        for key in [k for k, v in fovs.items() if isinstance(k, tuple) and self._same_place(v, x_mm, y_mm)]:
            del fovs[key]
        if result.outcome == FOUND and result.height_um is not None:
            fovs[fov] = (x_mm, y_mm, float(result.height_um), float(result.peak_metric))
        else:
            fovs.pop(fov, None)

    def add_map_point(self, region_id, x_mm: float, y_mm: float, height_um: float, peak_metric: float) -> None:
        """A height found in an earlier acquisition of the same sample (its survey), by position."""
        fovs = self._found.setdefault(str(region_id), {})
        fovs[("map", len(fovs))] = (float(x_mm), float(y_mm), float(height_um), float(peak_metric))

    def n_points(self, region_id=None) -> int:
        if region_id is not None:
            return len(self._found.get(str(region_id), {}))
        return sum(len(fovs) for fovs in self._found.values())

    def _same_place(self, point, x_mm: float, y_mm: float) -> bool:
        return math.hypot(point[0] - x_mm, point[1] - y_mm) <= self._SAME_PLACE_MM

    def predict(self, region_id, fov: int, x_mm: float, y_mm: float) -> Optional[Prediction]:
        fovs = self._found.get(str(region_id))
        if not fovs:
            return self._from_the_nearest_anywhere(x_mm, y_mm)
        if fov in fovs:
            return Prediction(fovs[fov][2], fovs[fov][3], confident=True)
        points = np.array(list(fovs.values()))
        distance = np.hypot(points[:, 0] - x_mm, points[:, 1] - y_mm)
        order = np.argsort(distance, kind="stable")
        order = order[distance[order] <= self._radius_mm]
        if order.size == 0:
            return self._from_the_nearest_anywhere(x_mm, y_mm)
        if distance[order[0]] <= self._SAME_PLACE_MM:
            return Prediction(float(points[order[0], 2]), float(points[order[0], 3]), confident=True)

        near = points[order[: self._plane_neighbours]]
        if len(near) >= 4:
            a = np.c_[np.ones(len(near)), near[:, 0] - x_mm, near[:, 1] - y_mm]
            # Points in a line (a single row of FOVs) cannot hold a plane.
            if np.linalg.matrix_rank(a, tol=1e-6) == 3:
                coefficients, *_ = np.linalg.lstsq(a, near[:, 2], rcond=None)
                if float(np.abs(near[:, 2] - a @ coefficients).max()) <= self._plane_tolerance_um:
                    return Prediction(float(coefficients[0]), float(np.median(near[:, 3])), confident=True)

        nearest = points[order[: self._max_neighbours]]
        if distance[order[0]] <= self._near_mm:
            # A found FOV right next to this one: a gel does not change by more than a check reaches in that
            # distance. The nearest one alone: a median of three would lag behind the slope.
            return Prediction(float(points[order[0], 2]), float(np.median(nearest[:, 3])), confident=True)
        return Prediction(float(np.median(nearest[:, 2])), float(np.median(nearest[:, 3])))

    def _from_the_nearest_anywhere(self, x_mm: float, y_mm: float) -> Optional[Prediction]:
        """Where to start a FOV that has no found FOV near it: the nearest found FOVs of the whole sample."""
        found = [point for fovs in self._found.values() for point in fovs.values()]
        if not found:
            return None
        points = np.array(found)
        order = np.argsort(np.hypot(points[:, 0] - x_mm, points[:, 1] - y_mm), kind="stable")
        nearest = points[order[: self._max_neighbours]]
        return Prediction(float(np.median(nearest[:, 2])), float(np.median(nearest[:, 3])))


def height_surface(
    found: Sequence[Sequence[float]], at: Sequence[Sequence[float]], reach_mm: Optional[float] = None
) -> np.ndarray:
    """The height of the sample at the places `at` ((x, y) each), read off the surface through the places where
    it was found (`found`: (x, y, height) each). Between found places it follows the triangles they span;
    outside them it is the height at the nearest point of their outline, so that it has no steps of its own.
    Places in one line span no triangle: the surface then follows the line. NaN where nothing was found within
    reach_mm.

    For a picture of the sample (a map, contour lines). An acquisition does not start its FOVs from it: a gel
    has steps, at its edge, which this smooths over and the FOVs next to a FOV do not (HeightPredictor).
    """
    from scipy.spatial import Delaunay, QhullError, cKDTree

    at = np.array([[p[0], p[1]] for p in at], dtype=float).reshape(-1, 2)
    points = np.array([[p[0], p[1], p[2]] for p in found], dtype=float).reshape(-1, 3)
    if len(points) == 0 or len(at) == 0:
        return np.full(len(at), np.nan)
    distance, nearest = cKDTree(points[:, :2]).query(at)
    heights = points[nearest, 2].copy()
    outside = np.ones(len(at), dtype=bool)
    outline = None  # pairs of found places: the sides of what they span
    if len(points) >= 3:
        try:
            from scipy.interpolate import LinearNDInterpolator

            triangles = Delaunay(points[:, :2])
            between = LinearNDInterpolator(triangles, points[:, 2])(at)
            outside = np.isnan(between)
            heights[~outside] = between[~outside]
            outline = triangles.convex_hull
        except (QhullError, ValueError):  # places in one line
            pass
    if outline is None and len(points) >= 2:
        centred = points[:, :2] - points[:, :2].mean(axis=0)
        along = centred @ np.linalg.svd(centred, full_matrices=False)[2][0]  # where each place is on the line
        order = np.argsort(along, kind="stable")
        outline = np.c_[order[:-1], order[1:]]
    if outline is not None and outside.any():
        heights[outside] = _height_on_the_outline(points, outline, at[outside])
    if reach_mm is not None:
        heights[distance > reach_mm] = np.nan
    return heights


def _height_on_the_outline(points: np.ndarray, outline: np.ndarray, at: np.ndarray) -> np.ndarray:
    """The height at the point of the outline (sides between found places) nearest each of the places `at`."""
    a, b = points[outline[:, 0]], points[outline[:, 1]]
    side = b[:, :2] - a[:, :2]
    length2 = np.maximum((side**2).sum(axis=1), 1e-12)
    heights = np.empty(len(at))
    for start in range(0, len(at), 4096):  # a piece at a time: places x sides numbers are held at once
        q = at[start : start + 4096]
        t = np.clip(((q[:, None, :] - a[None, :, :2]) * side[None]).sum(axis=2) / length2[None], 0.0, 1.0)
        nearest_on_side = a[None, :, :2] + t[:, :, None] * side[None]
        best = np.hypot(*np.moveaxis(q[:, None, :] - nearest_on_side, 2, 0)).argmin(axis=1)
        t_best = t[np.arange(len(q)), best]
        heights[start : start + 4096] = a[best, 2] + t_best * (b[best, 2] - a[best, 2])
    return heights


def survey_fovs(coordinates_mm: Sequence[Sequence[float]], spacing_mm: float) -> List[int]:
    """Which FOVs of a region to survey: about one every spacing_mm in x and y, in the order they are scanned.

    The region is cut into equal squares of about spacing_mm that cover it exactly, and the FOV nearest the
    middle of each square that holds any is taken: the survey FOVs are spread evenly over the region and centred
    on it. A region smaller than one square has one survey FOV, its most central.
    """
    if spacing_mm <= 0 or len(coordinates_mm) == 0:
        return []
    xy = np.array([[c[0], c[1]] for c in coordinates_mm], dtype=float)
    low = xy.min(axis=0)
    span = xy.max(axis=0) - low
    n = np.maximum(1, np.floor(span / spacing_mm + 0.5)).astype(int)  # squares along x, along y
    size = span / n
    # Of two FOVs as near the middle of a square, the one further from the middle of the region (then further
    # from it in x): squares that mirror each other then take FOVs that do, and neighbours never the same one.
    aside = np.round(np.abs(xy - (low + span / 2)), 6)
    from_the_centre = np.round(np.hypot(*aside.T), 6)
    order = np.arange(len(xy))
    chosen = set()
    for ix in range(int(n[0])):
        for iy in range(int(n[1])):
            offset = xy - (low + (np.array([ix, iy]) + 0.5) * size)
            inside = (np.abs(offset) <= size / 2 + 1e-9).all(axis=1)  # a FOV on an edge is in both squares
            if not inside.any():
                continue
            from_the_middle = np.round(np.hypot(*offset[inside].T), 6)
            best = np.lexsort((order[inside], -aside[inside, 0], -from_the_centre[inside], from_the_middle))[0]
            chosen.add(int(order[inside][best]))
    return sorted(chosen)


def survey_plan(
    regions: Dict[str, Sequence[Sequence[float]]], spacing_mm: float, max_per_region: int = 0
) -> Dict[str, List[int]]:
    """Which FOVs of each region to survey, for a sample of any layout: one large gel, a plate of many wells.

    A region wider than spacing_mm has a survey FOV about every spacing_mm (survey_fovs), and no more than
    max_per_region of them (0: no limit): in a region that would have more, they are spread further apart, so
    that the survey of a plate of large wells still takes minutes. Of the regions smaller than spacing_mm (the
    wells of a plate), those at least spacing_mm from each other are surveyed, at their most central FOV, taken
    in the order of the acquisition: wells closer together than the spacing are not each visited.

    Regions with no survey FOV are left out. The order of the regions is kept.
    """
    if spacing_mm <= 0:
        return {}
    spacing = float(spacing_mm)
    plan: Dict[str, List[int]] = {}
    small: List[Tuple[str, int, float, float]] = []  # region, its central FOV, where that is
    for name, coordinates in regions.items():
        if len(coordinates) == 0:
            continue
        xy = np.array([[c[0], c[1]] for c in coordinates], dtype=float)
        if float((xy.max(axis=0) - xy.min(axis=0)).max()) >= spacing:
            fovs, wider = survey_fovs(coordinates, spacing), spacing
            while max_per_region > 0 and len(fovs) > max_per_region:
                wider *= 1.15
                fovs = survey_fovs(coordinates, wider)
            plan[name] = fovs
        else:
            central = survey_fovs(coordinates, spacing)[0]
            small.append((name, central, float(xy[central, 0]), float(xy[central, 1])))
    kept = np.empty((0, 2))
    for name, central, x, y in small:
        if len(kept) == 0 or float(np.hypot(kept[:, 0] - x, kept[:, 1] - y).min()) >= spacing - 1e-9:
            kept = np.vstack([kept, [x, y]])
            plan[name] = [central]
    return {name: plan[name] for name in regions if name in plan}


CSV_NAME = "sample_plane_search.csv"

THUMBNAIL_DIR = "sample_plane_search"  # in the experiment folder: a small picture of what each FOV focused on
SURVEY, RUN = "survey", "run"

COLUMNS = (
    "time",  # unix time (s) the search started
    "phase",  # survey: the whole range at a FOV of the survey, nothing imaged. run: before the FOV was imaged
    "time_point",
    "region",
    "fov",
    "x_mm",
    "y_mm",
    "reference_z_um",  # stage z of the reference plane: where the search started (after laser AF, if on)
    "reference_ok",  # False: laser AF failed at this FOV, so the reference plane is where z happened to be
    "predicted_um",  # the height the search started around (from nearby FOVs); empty: the whole range was searched
    "outcome",  # found / above_range / below_range / no_contrast
    "height_um",  # where the FOV was imaged, above the reference plane
    "z_um",  # stage z the FOV was imaged at (the centre or the bottom of its stack)
    "method",  # what gave the answer: check (three frames around the prediction), window, or full (the whole range)
    "peak_ratio",
    "peak_metric",  # sharpness at the peak, to compare FOVs with (it falls as a sample bleaches)
    "n_frames",
    "search_time_s",
    "heights_um",  # every frame of the search, in the order taken, separated by ";"
    "metrics",
    "thumbnail",  # file in sample_plane_search/ of the sharpest frame of the search; empty: none
    "channel",  # the channel the search looked in
    # The camera counts the darkest and the brightest value of the thumbnail stand for (see encode_picture).
    "thumbnail_low",
    "thumbnail_high",
)


class SamplePlaneSearchRecord:
    """sample_plane_search.csv in the experiment folder: one row per FOV, written as it happens, so a run that
    ends early keeps its rows. Writing never raises: a failure is logged once and the acquisition goes on."""

    def __init__(self, experiment_path: str):
        self._experiment_path = experiment_path
        self._file = None
        self._writer = None
        self._failed = False
        self._thumbnail_failed = False
        self.counts: Dict[str, int] = {}

    def add(self, row: dict) -> None:
        if row.get("phase") != SURVEY:
            self.counts[row["outcome"]] = self.counts.get(row["outcome"], 0) + 1
        if self._failed:
            return
        try:
            if self._writer is None:
                self._file = open(os.path.join(self._experiment_path, CSV_NAME), "w", newline="")
                self._writer = csv.DictWriter(self._file, fieldnames=COLUMNS)
                self._writer.writeheader()
            self._writer.writerow(row)
            self._file.flush()
        except Exception as e:
            self._failed = True
            _log.warning(f"Could not write {CSV_NAME}, the sample plane search record stops here: {e}")

    def save_picture(self, frame: Optional[np.ndarray], region_id, fov: int, time_point: int, survey: bool) -> dict:
        """Save a picture of the sharpest frame of a search (encode_picture: up to PICTURE_MAX_PX across, the
        camera's whole range) in sample_plane_search/. Returns the row's columns for it: the file's name and the
        camera counts its darkest and brightest values stand for; all empty when there is no picture
        (SAMPLE_PLANE_SEARCH_SAVE_THUMBNAILS off, or it could not be written)."""
        import control._def

        none = {"thumbnail": "", "thumbnail_low": "", "thumbnail_high": ""}
        if frame is None or self._failed or not control._def.SAMPLE_PLANE_SEARCH_SAVE_THUMBNAILS:
            return none
        try:
            import imageio as iio

            folder = os.path.join(self._experiment_path, THUMBNAIL_DIR)
            os.makedirs(folder, exist_ok=True)
            safe_region = "".join(c if c.isalnum() or c in "-_" else "_" for c in str(region_id))
            name = f"{safe_region}_{int(fov)}_t{int(time_point)}{'_survey' if survey else ''}.jpg"
            picture, low, high = encode_picture(frame)
            iio.imwrite(os.path.join(folder, name), picture, quality=PICTURE_JPEG_QUALITY)
            return {"thumbnail": name, "thumbnail_low": round(low, 1), "thumbnail_high": round(high, 1)}
        except Exception as e:
            if not self._thumbnail_failed:
                self._thumbnail_failed = True
                _log.warning(f"Could not write a sample plane search thumbnail (the search goes on): {e}")
            return none

    def close(self) -> None:
        if self._file is not None:
            try:
                self._file.close()
            except Exception as e:
                _log.warning(f"Could not close {CSV_NAME}: {e}")
            self._file = self._writer = None
        if self.counts:
            total = sum(self.counts.values())
            parts = ", ".join(f"{count} {outcome}" for outcome, count in sorted(self.counts.items()))
            _log.info(f"sample plane search: {total} FOVs searched ({parts})")


def format_series(values: Sequence[float], fmt: str) -> str:
    """A list of numbers as one CSV field, e.g. format_series(heights, ".2f")."""
    return ";".join(format(v, fmt) for v in values)


def parse_row(raw: dict) -> Optional[dict]:
    """A row of sample_plane_search.csv with its numbers parsed and its two series as lists, or None for a line
    of another version of the file, or one cut short."""
    try:
        row = dict(raw)
        for name in ("time", "x_mm", "y_mm", "reference_z_um", "height_um", "z_um", "search_time_s"):
            row[name] = float(raw[name])
        for name in ("predicted_um", "peak_ratio", "peak_metric", "thumbnail_low", "thumbnail_high"):
            row[name] = float(raw[name]) if raw.get(name) not in (None, "") else None
        for name in ("time_point", "fov", "n_frames"):
            row[name] = int(raw[name])
        row["reference_ok"] = raw["reference_ok"] == "True"
        row["heights_um"] = [float(v) for v in raw["heights_um"].split(";") if v]
        row["metrics"] = [float(v) for v in raw["metrics"].split(";") if v]
        return row
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


def read_rows(csv_path: str) -> List[dict]:
    """The rows of a sample_plane_search.csv, also one that is still being written (a last, partial line is
    left for the next read)."""
    with open(csv_path, newline="") as f:
        text = f.read()
    complete = text[: text.rfind("\n") + 1]
    rows = (parse_row(raw) for raw in csv.DictReader(complete.splitlines()))
    return [row for row in rows if row is not None]


def load_map(csv_path: str) -> Dict[str, List[Tuple[float, float, float, float]]]:
    """The heights found in an earlier acquisition of the same sample, per region: (x, y, height, peak metric)
    of every place where the sample was found above a reference plane that laser AF reached. A place searched
    more than once says what it said last."""
    latest: Dict[Tuple[str, float, float], dict] = {}
    for row in read_rows(csv_path):
        latest[(row["region"], round(row["x_mm"], 3), round(row["y_mm"], 3))] = row
    points: Dict[str, List[Tuple[float, float, float, float]]] = {}
    for row in latest.values():
        if row["outcome"] == FOUND and row["reference_ok"] and row["peak_metric"] is not None:
            points.setdefault(row["region"], []).append(
                (row["x_mm"], row["y_mm"], row["height_um"], row["peak_metric"])
            )
    return points


# The picture kept of a FOV's sharpest search frame: at most this many pixels across. A 2084 px frame is kept
# at half its size (1042 px, 0.75 um a pixel at 20x), about 40 KB as a JPEG of fluorescent cells.
PICTURE_MAX_PX = 1100
PICTURE_JPEG_QUALITY = 85


def encode_picture(image: np.ndarray, max_px: int = PICTURE_MAX_PX) -> Tuple[np.ndarray, float, float]:
    """An 8-bit picture of a frame, at most max_px across (averaged down by a whole number), that keeps the
    camera's whole range, so that its brightness and contrast can be set when it is looked at.

    Returns (picture, low, high): the value v of the picture stands for low + (v / 255)^2 * (high - low) camera
    counts (decode_picture). The square root gives the dim end, where the detail of the cells is, most of the
    256 values. low is the background (the 0.1th percentile), high the brightest pixel; a flat frame is all 0
    with high = low.
    """
    if image.ndim == 3:
        image = image.mean(axis=2)
    step = max(1, int(math.ceil(max(image.shape) / max_px)))
    h, w = (image.shape[0] // step) * step, (image.shape[1] // step) * step
    small = image[:h, :w].astype(np.float32).reshape(h // step, step, w // step, step).mean(axis=(1, 3))
    every = max(1, max(small.shape) // 256)  # a pixel in every few says where the background is
    low, high = float(np.percentile(small[::every, ::every], 0.1)), float(small.max())
    if not high > low:
        return np.zeros(small.shape, dtype=np.uint8), low, low
    return (np.sqrt(np.clip((small - low) / (high - low), 0, 1)) * 255).round().astype(np.uint8), low, high


def decode_picture(picture: np.ndarray, low: float, high: float) -> np.ndarray:
    """The camera counts a picture of encode_picture stands for."""
    return low + (picture.astype(np.float32) / 255) ** 2 * (high - low)


def health(rows: Sequence[dict], params: Optional[SamplePlaneSearchParams] = None) -> dict:
    """What the rows of a run say about how it is going: counts, the cost of the searches, and its issues, for
    the person or the agent watching it. An issue has a level ("problem": the images are affected; "warning":
    worth a look), a code, a message that says what to do, and the number of FOVs."""
    run = [r for r in rows if r.get("phase", RUN) == RUN]
    survey = [r for r in rows if r.get("phase") == SURVEY]
    counted = run if run else survey
    # The rows say which channel the searches looked in; a record from before they did looked in the first one.
    channels = {str(r.get("channel") or "") for r in counted}
    in_channel = f"in {channels.pop()}" if len(channels) == 1 and "" not in channels else "in the first channel"
    n = len(counted)
    outcomes = {o: sum(r["outcome"] == o for r in counted) for o in (FOUND, ABOVE_RANGE, BELOW_RANGE, NO_CONTRAST)}
    methods = {m: sum(r.get("method") == m for r in run) for m in ("check", "window", "full")}
    summary = {
        "n_survey": len(survey),
        "n_run": len(run),
        "outcomes": outcomes,
        "methods": methods,
        "frames_per_fov": round(sum(r["n_frames"] for r in run) / len(run), 1) if run else None,
        "search_time_per_fov_s": round(sum(r["search_time_s"] for r in run) / len(run), 2) if run else None,
        "issues": [],
        "regions": {},
    }
    if n == 0:
        return summary

    # Each region (a well of a plate) by itself: an issue names the wells it is in.
    by_region: Dict[str, List[dict]] = {}
    for r in counted:
        by_region.setdefault(str(r["region"]), []).append(r)
    for name, rows_of in by_region.items():
        heights = [r["height_um"] for r in rows_of if r["outcome"] == FOUND]
        summary["regions"][name] = {
            "n": len(rows_of),
            **{o: sum(r["outcome"] == o for r in rows_of) for o in (FOUND, ABOVE_RANGE, BELOW_RANGE, NO_CONTRAST)},
            "height_um": round(float(np.median(heights)), 1) if heights else None,
        }

    def named(names: List[str]) -> str:
        return ", ".join(names[:6]) + (f" and {len(names) - 6} more" if len(names) > 6 else "")

    def where(outcome: str) -> str:
        """The regions an outcome is in, the most affected first; nothing to say with a single region."""
        if len(by_region) < 2:
            return ""
        names = [name for name, counts in summary["regions"].items() if counts[outcome]]
        names.sort(key=lambda name: -summary["regions"][name][outcome] / summary["regions"][name]["n"])
        return f" In {named(names)}."

    def issue(level: str, code: str, count: int, message: str) -> None:
        summary["issues"].append({"level": level, "code": code, "count": count, "message": message})

    def share(count: int) -> str:
        return f"{count} of {n} FOVs ({100 * count / n:.0f}%)"

    top = f" ({params.max_um:g} um)" if params is not None else ""
    if outcomes[ABOVE_RANGE] and outcomes[ABOVE_RANGE] >= max(1, 0.02 * n):
        issue(
            "problem",
            "above_range",
            outcomes[ABOVE_RANGE],
            f"{share(outcomes[ABOVE_RANGE])}: the sample is at or above the top of the search range{top}. "
            f"They are imaged at the top of the range, out of focus. Raise 'Search to'.{where(ABOVE_RANGE)}",
        )
    if outcomes[BELOW_RANGE] and outcomes[BELOW_RANGE] >= max(1, 0.02 * n):
        issue(
            "problem",
            "below_range",
            outcomes[BELOW_RANGE],
            f"{share(outcomes[BELOW_RANGE])}: the sample is at or below the bottom of the search range. "
            f"Lower 'Search from', or check that laser AF is on the coverslip.{where(BELOW_RANGE)}",
        )
    if n >= 5 and outcomes[NO_CONTRAST] >= 0.5 * n:
        issue(
            "problem",
            "no_contrast",
            outcomes[NO_CONTRAST],
            f"{share(outcomes[NO_CONTRAST])} have nothing to focus on {in_channel}. Check that channel's "
            "illumination and exposure, and that the sample is in the search range.",
        )
    else:
        # A well with nothing in it is a few FOVs of a plate, but all the FOVs of that well. A well counts once
        # enough of it is seen: three FOVs, or as many as the wells have (one, on a plate imaged at one FOV a
        # well), or its survey FOV.
        regions = summary["regions"]
        enough = min(3, int(np.median([counts["n"] for counts in regions.values()])))
        empty = [
            name
            for name, counts in regions.items()
            if len(by_region) > 1 and counts[NO_CONTRAST] == counts["n"] and (counts["n"] >= enough or not run)
        ]
        if empty:
            issue(
                "warning",
                "empty_region",
                sum(regions[name]["n"] for name in empty),
                f"Nothing to focus on {in_channel} anywhere in {named(empty)}: empty, too dim, or the cells "
                "are far outside the search range there.",
            )
        elsewhere = outcomes[NO_CONTRAST] - sum(regions[name]["n"] for name in empty)
        if elsewhere >= max(1, 0.1 * n):
            issue(
                "warning",
                "no_contrast",
                elsewhere,
                f"{share(elsewhere)} have nothing to focus on {in_channel}: empty FOVs, or a "
                "channel too dim to focus on.",
            )
    bad_reference = sum(not r["reference_ok"] for r in counted)
    if bad_reference >= max(1, 0.05 * n):
        issue(
            "problem" if bad_reference >= 0.3 * n else "warning",
            "laser_af",
            bad_reference,
            f"Laser AF failed at {share(bad_reference)}: their search started from where z happened to be, and "
            "their heights are not used for the FOVs next to them.",
        )
    # Of the FOVs whose cells were found: one beyond the range is searched over all of it whatever is predicted.
    found_run = [r for r in run if r["outcome"] == FOUND]
    found_full = sum(r.get("method") == "full" for r in found_run)
    if len(found_run) >= 20 and found_full >= 0.3 * len(found_run):
        issue(
            "warning",
            "unpredictable",
            found_full,
            f"{found_full} of {len(found_run)} FOVs with cells needed the whole range: the heights of nearby FOVs "
            "do not predict them, so the run is slower than it should be. The surface may be rough, or have two "
            "layers.",
        )
    # Bleaching, or focus slowly lost: the peaks of the last FOVs against those of the first.
    found = [r["peak_metric"] for r in run if r["outcome"] == FOUND and r.get("peak_metric")]
    if len(found) >= 40:
        quarter = len(found) // 4
        first, last = float(np.median(found[:quarter])), float(np.median(found[-quarter:]))
        if first > 0 and last < 0.5 * first:
            issue(
                "warning",
                "sharpness_falling",
                quarter,
                f"The focus peaks of the latest FOVs are {100 * last / first:.0f}% as sharp as those of the first: "
                "the sample may be bleaching or drying, or the later FOVs hold less.",
            )
    return summary
