"""The sample plane search: the focus metric, the search over heights, the prediction from nearby FOVs, the record.

The focus curves here are peaks of the width measured on cells on a gel at 20x / 0.8 (about 9 um at half height)
on a background, which is what the real ones look like.
"""

import csv
import dataclasses

import numpy as np
import pytest

import control._def
from control.core import sample_plane_search as sps
from control.core.sample_plane_search import (
    ABOVE_RANGE,
    BELOW_RANGE,
    FOUND,
    NO_CONTRAST,
    HeightPredictor,
    Prediction,
    SamplePlaneSearchParams,
    SamplePlaneSearchRecord,
    SamplePlaneSearchResult,
    focus_metric,
    search_sample_plane,
)

PARAMS = SamplePlaneSearchParams(min_um=0.0, max_um=150.0)


def _curve(*layers, background=1.0, width_um=9.0):
    """A focus curve: a peak per (height_um, strength) layer on a flat background."""

    def metric(height_um):
        value = background
        for at_um, strength in layers:
            value += strength / (1 + ((height_um - at_um) / (width_um / 2)) ** 2)
        return value

    return metric


class _Recorder:
    """Wraps a curve and keeps the heights it was asked for."""

    def __init__(self, metric):
        self._metric = metric
        self.heights = []

    def __call__(self, height_um):
        self.heights.append(height_um)
        return self._metric(height_um)


# ----------------------------------------------------------------------------- the metric


def _texture(seed=0, shape=(256, 256)):
    return np.random.default_rng(seed).integers(0, 4000, size=shape).astype(np.uint16)


def _blurred(image, n):
    out = image.astype(np.float32)
    for _ in range(n):
        out = (out + np.roll(out, 1, 0) + np.roll(out, -1, 0) + np.roll(out, 1, 1) + np.roll(out, -1, 1)) / 5
    return out


def test_the_metric_is_larger_for_a_sharper_image():
    sharp = _blurred(_texture(), 4)  # features a few pixels wide survive the binning
    assert focus_metric(sharp) > 2 * focus_metric(_blurred(sharp, 30))
    assert focus_metric(np.full((256, 256), 1000, dtype=np.uint16)) == 0.0


def test_the_metric_takes_8_bit_16_bit_and_colour_frames():
    image = _blurred(_texture(), 4)
    assert focus_metric(image.astype(np.uint8)) > 0
    assert focus_metric(image.astype(np.uint16)) > 0
    colour = np.stack([image, image, image], axis=2).astype(np.uint16)
    assert focus_metric(colour) == pytest.approx(focus_metric(image.astype(np.uint16)), rel=1e-5)


def test_the_metric_refuses_an_image_too_small_for_its_binning():
    with pytest.raises(ValueError, match="too small"):
        focus_metric(np.zeros((8, 8), dtype=np.uint16), binning=4)


# ----------------------------------------------------------------------------- the settings


def test_the_default_settings_are_valid():
    assert SamplePlaneSearchParams().problem() is None
    assert sps.default_params().problem() is None


@pytest.mark.parametrize(
    "changes, message",
    [
        ({"step_um": 0}, "step must be above 0"),
        ({"min_um": 0, "max_um": 10}, "at least 4 steps"),
        ({"fine_step_um": 6}, "fine step"),
        ({"fine_step_um": -1}, "fine step"),
        ({"window_um": 3}, "window"),
        ({"min_peak_ratio": 1.0}, "peak ratio"),
        ({"window_min_relative_peak": 1.5}, "relative peak"),
        ({"binning": 0}, "binning"),
        ({"max_um": float("nan")}, "must be numbers"),
    ],
)
def test_settings_the_search_cannot_run_with_are_named(changes, message):
    assert message in dataclasses.replace(SamplePlaneSearchParams(), **changes).problem()


def test_the_coarse_heights_start_at_the_minimum_and_end_at_or_below_the_maximum():
    grid = SamplePlaneSearchParams(min_um=-6, max_um=150, step_um=6).grid_um()
    assert grid[0] == -6 and grid[-1] == 150 and len(grid) == 27
    grid = SamplePlaneSearchParams(min_um=0, max_um=100, step_um=6).grid_um()
    assert grid[-1] == 96


def test_saved_settings_round_trip_and_missing_ones_take_this_computers_defaults(monkeypatch):
    params = SamplePlaneSearchParams(min_um=0, max_um=90, step_um=5, fine_step_um=1)
    assert SamplePlaneSearchParams.from_dict(params.as_dict()) == params

    monkeypatch.setattr(control._def, "SAMPLE_PLANE_SEARCH_STEP_UM", 4.0)
    loaded = SamplePlaneSearchParams.from_dict({"max_um": 200})
    assert loaded.max_um == 200 and loaded.step_um == 4.0


def test_a_saved_value_is_off_on_or_settings():
    assert sps.parse_saved(None) is None
    assert sps.parse_saved(False) is None
    assert sps.parse_saved(True) == sps.default_params()
    assert sps.parse_saved({"max_um": 80}).max_um == 80


@pytest.mark.parametrize(
    "value, message",
    [
        ("yes", "expected a mapping"),
        ({"max": 80}, "Unknown sample plane search settings: max"),
        ({"max_um": "far"}, "not a number"),
        ({"max_um": True}, "not a number"),
        ({"step_um": 0}, "step must be above 0"),
    ],
)
def test_a_bad_saved_value_is_refused_with_its_reason(value, message):
    with pytest.raises(ValueError, match=message):
        sps.parse_saved(value)


# ----------------------------------------------------------------------------- the search, whole range


@pytest.mark.parametrize("at_um", [10.0, 37.3, 64.9, 100.0, 139.0])
@pytest.mark.parametrize("strength", [3.0, 60.0])
def test_the_whole_range_is_searched_and_the_peak_found(at_um, strength):
    measure = _Recorder(_curve((at_um, strength)))

    result = search_sample_plane(measure, PARAMS)

    assert result.outcome == FOUND
    assert result.height_um == pytest.approx(at_um, abs=0.5)
    assert not result.used_window and result.predicted_um is None
    n_coarse = len(PARAMS.grid_um())
    assert measure.heights[:n_coarse] == list(PARAMS.grid_um())
    assert result.heights_um == measure.heights and len(result.metrics) == result.n_frames


def test_each_pass_is_one_upward_sweep():
    measure = _Recorder(_curve((64.9, 60)))
    search_sample_plane(measure, PARAMS)
    n_coarse = len(PARAMS.grid_um())
    for sweep in (measure.heights[:n_coarse], measure.heights[n_coarse:]):
        assert sweep == sorted(sweep)
    assert len(measure.heights) > n_coarse  # the fine pass


def test_the_fine_pass_refines_the_coarse_peak_and_can_be_turned_off():
    coarse_only = dataclasses.replace(PARAMS, fine_step_um=0)
    measure = _Recorder(_curve((40.0, 60)))
    result = search_sample_plane(measure, coarse_only)
    assert len(measure.heights) == len(PARAMS.grid_um())
    assert result.height_um == pytest.approx(40.0, abs=1.5)

    refined = search_sample_plane(_curve((40.0, 60)), PARAMS)
    assert abs(refined.height_um - 40.0) < abs(result.height_um - 40.0) + 1e-9
    assert refined.height_um == pytest.approx(40.0, abs=0.5)


def test_the_sharpest_layer_wins_not_the_first():
    # cells left on the glass under the edge of a gel: a fainter layer below the sample
    result = search_sample_plane(_curve((15, 10), (62, 60)), PARAMS)
    assert result.outcome == FOUND and result.height_um == pytest.approx(62, abs=0.5)


def test_a_sample_above_the_range_is_reported_at_the_top():
    result = search_sample_plane(_curve((170, 60)), PARAMS)
    assert result.outcome == ABOVE_RANGE and result.height_um == 150.0


def test_a_sample_below_the_range_is_reported_at_the_bottom():
    result = search_sample_plane(_curve((-10, 60)), PARAMS)
    assert result.outcome == BELOW_RANGE and result.height_um == 0.0


def test_a_fov_with_nothing_to_focus_on_has_no_height():
    noise = np.random.default_rng(1)
    result = search_sample_plane(lambda h: 1.0 + 0.05 * noise.random(), PARAMS)
    assert result.outcome == NO_CONTRAST and result.height_um is None
    assert result.n_frames == len(PARAMS.grid_um())  # no fine pass


# ----------------------------------------------------------------------------- the search, with a prediction


def test_a_good_prediction_is_answered_from_the_window():
    measure = _Recorder(_curve((64.9, 60)))

    result = search_sample_plane(measure, PARAMS, Prediction(height_um=63.0, peak_metric=55.0))

    assert result.outcome == FOUND and result.used_window
    assert result.height_um == pytest.approx(64.9, abs=0.5)
    assert result.predicted_um == 63.0
    coarse = [h for h in measure.heights if h in set(PARAMS.grid_um())]
    assert min(coarse) >= 63 - 12 - 6 and max(coarse) <= 63 + 12 + 6
    assert result.n_frames < len(PARAMS.grid_um()) / 2


def test_a_peak_at_the_edge_of_the_window_is_followed():
    measure = _Recorder(_curve((84.0, 60)))
    result = search_sample_plane(measure, PARAMS, Prediction(height_um=66.0, peak_metric=55.0))
    assert result.used_window and result.height_um == pytest.approx(84.0, abs=0.5)

    measure = _Recorder(_curve((45.0, 60)))
    result = search_sample_plane(measure, PARAMS, Prediction(height_um=66.0, peak_metric=55.0))
    assert result.used_window and result.height_um == pytest.approx(45.0, abs=0.5)


def test_a_prediction_far_from_the_sample_falls_back_to_the_whole_range():
    measure = _Recorder(_curve((120.0, 60)))
    result = search_sample_plane(measure, PARAMS, Prediction(height_um=15.0, peak_metric=55.0))
    assert result.outcome == FOUND and not result.used_window
    assert result.height_um == pytest.approx(120.0, abs=0.5)

    # every coarse height once: the window's are not taken again
    measure = _Recorder(_curve((120.0, 60)))
    search_sample_plane(measure, dataclasses.replace(PARAMS, fine_step_um=0), Prediction(15.0, 55.0))
    assert sorted(measure.heights) == list(PARAMS.grid_um())


def test_a_fainter_layer_at_the_predicted_height_is_not_taken_for_the_sample():
    # The FOVs next to this one are bare glass with cells at 15 um; this one is on the gel, with the cells at
    # 62 um and a few left on the glass.
    curve = _curve((15, 6), (62, 60))

    result = search_sample_plane(curve, PARAMS, Prediction(height_um=15.0, peak_metric=55.0))

    assert result.outcome == FOUND and not result.used_window
    assert result.height_um == pytest.approx(62, abs=0.5)


def test_a_layer_as_sharp_as_its_neighbours_is_taken_from_the_window():
    curve = _curve((15, 40), (62, 60))
    result = search_sample_plane(curve, PARAMS, Prediction(height_um=15.0, peak_metric=55.0))
    assert result.used_window and result.height_um == pytest.approx(15, abs=0.5)


def test_a_prediction_without_a_peak_metric_is_not_compared():
    curve = _curve((15, 6), (62, 60))
    result = search_sample_plane(curve, PARAMS, Prediction(height_um=15.0))
    assert result.used_window and result.height_um == pytest.approx(15, abs=0.5)


def test_a_window_at_the_end_of_the_range_is_decided_by_the_whole_range():
    # The window sees the metric rise to the top of the range, but the sample is the layer far below.
    curve = _curve((20, 60), (165, 5))
    result = search_sample_plane(curve, PARAMS, Prediction(height_um=148.0, peak_metric=55.0))
    assert result.outcome == FOUND and not result.used_window
    assert result.height_um == pytest.approx(20, abs=0.5)

    result = search_sample_plane(_curve((170, 60)), PARAMS, Prediction(height_um=148.0, peak_metric=55.0))
    assert result.outcome == ABOVE_RANGE and not result.used_window


def test_no_contrast_in_the_window_and_in_the_range_keeps_the_prediction_for_the_caller():
    result = search_sample_plane(lambda h: 1.0, PARAMS, Prediction(height_um=40.0, peak_metric=55.0))
    assert result.outcome == NO_CONTRAST and result.height_um is None and result.predicted_um == 40.0


def test_a_prediction_outside_the_range_starts_at_its_end():
    result = search_sample_plane(_curve((140, 60)), PARAMS, Prediction(height_um=400.0, peak_metric=55.0))
    assert result.outcome == FOUND and result.height_um == pytest.approx(140, abs=0.5)


def test_the_peak_metric_of_a_result_does_not_depend_on_where_the_coarse_heights_fall():
    peaks = []
    for shift in (0.0, 1.5, 3.0, 4.5):
        params = dataclasses.replace(PARAMS, min_um=shift)
        peaks.append(search_sample_plane(_curve((61.0, 60)), params).peak_metric)
    assert max(peaks) / min(peaks) < 1.25  # the frames themselves differ by 1.5x at these shifts


# ----------------------------------------------------------------------------- the prediction


def _found(height_um, peak_metric=50.0):
    return SamplePlaneSearchResult(outcome=FOUND, height_um=height_um, peak_ratio=30.0, peak_metric=peak_metric)


def test_no_prediction_before_any_fov_is_found():
    assert HeightPredictor().predict("A1", 0, 10.0, 10.0) is None


def test_the_prediction_is_the_median_of_the_nearest_found_fovs():
    predictor = HeightPredictor()
    predictor.add("A1", 0, 10.0, 10.0, _found(40.0, 50.0))
    predictor.add("A1", 1, 10.7, 10.0, _found(42.0, 70.0))
    predictor.add("A1", 2, 11.4, 10.0, _found(90.0, 60.0))  # one off value does not move the median
    predictor.add("A1", 3, 30.0, 10.0, _found(15.0, 10.0))  # too far to be among the nearest three

    prediction = predictor.predict("A1", 9, 10.7, 10.7)

    assert prediction.height_um == 42.0 and prediction.peak_metric == 60.0


def test_a_fov_with_nothing_found_near_it_starts_from_the_nearest_found_fovs_of_the_whole_sample():
    predictor = HeightPredictor(radius_mm=3.0)
    assert predictor.predict("A1", 0, 10.0, 10.0) is None  # nothing found anywhere: the whole range
    predictor.add("A1", 0, 10.0, 10.0, _found(40.0, 50.0))
    predictor.add("A2", 0, 19.0, 10.0, _found(46.0, 70.0))
    predictor.add("A3", 0, 28.0, 10.0, _found(52.0, 90.0))
    predictor.add("H12", 0, 109.0, 73.0, _found(90.0, 10.0))  # the far corner of the plate: not among the nearest

    beyond_the_radius = predictor.predict("A1", 1, 13.1, 10.0)  # same well, too far for its own FOV to count
    another_well = predictor.predict("B2", 0, 19.0, 19.0)  # a well the survey did not visit
    for prediction in (beyond_the_radius, another_well):
        assert not prediction.confident  # a place to start the window, not a height to check
        assert (prediction.height_um, prediction.peak_metric) == (46.0, 70.0)  # the middle one of the nearest three


def test_a_well_that_differs_from_its_neighbours_is_still_found_and_costs_no_more_than_the_whole_range():
    predictor = HeightPredictor()
    predictor.add("A1", 0, 10.0, 10.0, _found(40.0, 60.0))
    prediction = predictor.predict("A2", 0, 19.0, 10.0)
    alike = search_sample_plane(_curve((43.0, 60)), PARAMS, prediction)  # a gel about as thick as the last one
    thicker = search_sample_plane(_curve((110.0, 60)), PARAMS, prediction)
    whole_range = search_sample_plane(_curve((110.0, 60)), PARAMS)
    assert alike.method == "window" and alike.height_um == pytest.approx(43.0, abs=0.5) and alike.n_frames <= 13
    assert thicker.method == "full" and thicker.height_um == pytest.approx(110.0, abs=0.5)
    assert thicker.n_frames == whole_range.n_frames  # the frames of the window are frames of the range


def test_a_fov_found_at_an_earlier_time_point_predicts_itself():
    predictor = HeightPredictor()
    predictor.add("A1", 0, 10.0, 10.0, _found(40.0))
    predictor.add("A1", 1, 10.7, 10.0, _found(55.0, 80.0))
    prediction = predictor.predict("A1", 1, 10.7, 10.0)
    assert prediction.height_um == 55.0 and prediction.peak_metric == 80.0


@pytest.mark.parametrize("outcome, height_um", [(NO_CONTRAST, None), (ABOVE_RANGE, 150.0), (BELOW_RANGE, 0.0)])
def test_only_a_fov_with_a_peak_predicts(outcome, height_um):
    predictor = HeightPredictor()
    predictor.add("A1", 0, 10.0, 10.0, _found(40.0))
    predictor.add("A1", 0, 10.0, 10.0, SamplePlaneSearchResult(outcome=outcome, height_um=height_um, peak_ratio=1.0))
    assert predictor.predict("A1", 0, 10.0, 10.0) is None


def test_a_scan_over_a_wedge_is_answered_by_the_check_once_the_fovs_around_hold_a_plane():
    # 3 um/mm, as measured on a gel; 0.7 mm between FOVs, rows from the left each time
    predictor = HeightPredictor()
    methods, n_frames = [], []
    for row in range(6):
        for col in range(8):
            x_mm, y_mm = 10 + 0.7 * col, 10 + 0.7 * row
            at_um = 30 + 3.0 * (y_mm - 10) + 1.0 * (x_mm - 10)
            fov = row * 8 + col
            result = search_sample_plane(_curve((at_um, 60)), PARAMS, predictor.predict("A1", fov, x_mm, y_mm))
            predictor.add("A1", fov, x_mm, y_mm, result)
            assert result.outcome == FOUND and result.height_um == pytest.approx(at_um, abs=0.5)
            methods.append(result.method)
            n_frames.append(result.n_frames)
    assert methods[0] == "full" and n_frames[0] > 25
    # every other FOV has a found FOV next to it, or a plane of them around it: three frames, or a fourth to
    # follow the slope from the FOV next door
    assert set(methods[1:]) == {"check"} and max(n_frames[1:]) <= 4 and np.mean(n_frames[1:]) < 3.5


def test_without_the_fov_next_door_a_line_of_fovs_is_answered_from_the_window():
    predictor = HeightPredictor(near_mm=0)
    methods = []
    for col in range(8):
        x_mm = 10 + 0.7 * col
        result = search_sample_plane(_curve((30 + x_mm - 10, 60)), PARAMS, predictor.predict("A1", col, x_mm, 10.0))
        predictor.add("A1", col, x_mm, 10.0, result)
        methods.append(result.method)
    assert methods[0] == "full" and set(methods[1:]) == {"window"}  # a line holds no plane


# ----------------------------------------------------------------------------- the check


def _confident(height_um, peak_metric=61.0):
    return Prediction(height_um, peak_metric, confident=True)


def test_a_confident_prediction_is_checked_with_three_frames():
    metric = _Recorder(_curve((61.3, 60)))
    result = search_sample_plane(metric, PARAMS, _confident(60.0))
    assert result.outcome == FOUND and result.method == "check" and result.n_frames == 3
    assert metric.heights == [57.0, 60.0, 63.0]
    assert result.height_um == pytest.approx(61.3, abs=0.3)
    assert result.peak_metric == pytest.approx(61.0, rel=0.05)


def test_the_check_follows_a_peak_that_is_not_between_its_frames():
    metric = _Recorder(_curve((65.0, 60)))
    result = search_sample_plane(metric, PARAMS, _confident(60.0))
    assert result.method == "check" and metric.heights == [57.0, 60.0, 63.0, 66.0, 69.0]
    assert result.height_um == pytest.approx(65.0, abs=0.3)


def test_a_check_that_finds_no_peak_gives_way_to_the_window():
    result = search_sample_plane(_curve((72.0, 60)), PARAMS, _confident(60.0))  # 12 um off: beyond the check
    assert result.outcome == FOUND and result.method == "window"
    assert result.height_um == pytest.approx(72.0, abs=0.5)


def test_a_check_on_a_layer_much_fainter_than_the_fovs_around_gives_way_to_the_whole_range():
    # the gel ends here: a few cells left at its height, the sharp layer is on the glass
    result = search_sample_plane(_curve((60.0, 8), (15.0, 60)), PARAMS, _confident(60.0))
    assert result.method == "full" and result.height_um == pytest.approx(15.0, abs=0.5)


def test_an_empty_fov_is_not_taken_by_the_check():
    result = search_sample_plane(_curve(), PARAMS, _confident(60.0))
    assert result.outcome == NO_CONTRAST and result.method == "full"


@pytest.mark.parametrize(
    "params, prediction",
    [
        (dataclasses.replace(PARAMS, check_step_um=0), _confident(60.0)),  # the check is off
        (PARAMS, Prediction(60.0, 61.0)),  # not confident: the FOVs around hold no plane
        (PARAMS, Prediction(60.0, confident=True)),  # nothing to compare the peak with
    ],
)
def test_without_a_confident_prediction_the_window_is_searched(params, prediction):
    result = search_sample_plane(_curve((61.0, 60)), params, prediction)
    assert result.method == "window" and result.height_um == pytest.approx(61.0, abs=0.5)


def test_the_check_stays_inside_the_range():
    metric = _Recorder(_curve((148.0, 60)))
    result = search_sample_plane(metric, PARAMS, _confident(149.5))
    assert max(metric.heights[:3]) <= 150.0 and result.height_um == pytest.approx(148.0, abs=0.5)


@pytest.mark.parametrize(
    "settings, message",
    [
        ({"check_step_um": 7.0}, "check step"),
        ({"check_step_um": -1.0}, "check step"),
        ({"survey_spacing_mm": -1}, "survey spacing"),
    ],
)
def test_check_and_survey_settings_that_cannot_run_are_refused(settings, message):
    assert message in dataclasses.replace(PARAMS, **settings).problem()


# ----------------------------------------------------------------------------- the plane, the map, the survey


def _slope(predictor, points, at=lambda x, y: 30 + 3.0 * y + 1.0 * x):
    for fov, (x_mm, y_mm) in enumerate(points):
        predictor.add("A1", fov, x_mm, y_mm, _found(at(x_mm, y_mm)))


def test_fovs_on_a_slope_predict_by_their_plane_not_their_median():
    predictor = HeightPredictor()
    _slope(predictor, [(0, 0), (0.7, 0), (1.4, 0), (0, 0.7), (0.7, 0.7)])
    prediction = predictor.predict("A1", 99, 1.4, 0.7)  # beyond them all: a median would lag the slope
    assert prediction.confident and prediction.height_um == pytest.approx(30 + 3.0 * 0.7 + 1.4, abs=0.01)


def test_fovs_in_a_line_or_too_few_predict_by_their_median_without_confidence():
    line = HeightPredictor(near_mm=0)
    _slope(line, [(0, 0), (0.7, 0), (1.4, 0), (2.1, 0)])
    assert not line.predict("A1", 99, 2.8, 0).confident
    few = HeightPredictor(near_mm=0)
    _slope(few, [(0, 0), (0.7, 0), (0, 0.7)])
    assert not few.predict("A1", 99, 0.7, 0.7).confident


def test_fovs_across_a_step_do_not_hold_a_plane():
    predictor = HeightPredictor(near_mm=0)
    _slope(predictor, [(0, 0), (0.7, 0), (0, 0.7), (0.7, 0.7), (1.4, 0)], at=lambda x, y: 15 if x > 1 else 60)
    assert not predictor.predict("A1", 99, 1.4, 0.7).confident


def test_the_fov_next_door_predicts_with_confidence_by_its_own_height():
    predictor = HeightPredictor(near_mm=1.5)
    _slope(predictor, [(0, 0), (0.7, 0), (1.4, 0), (2.1, 0)])  # a line: no plane
    next_door = predictor.predict("A1", 99, 2.8, 0)
    assert next_door.confident and next_door.height_um == pytest.approx(30 + 2.1)  # the nearest, not the median
    assert not predictor.predict("A1", 98, 4.0, 0).confident  # 1.9 mm from the nearest: too far to be sure


def test_a_step_next_to_a_found_fov_is_found_all_the_same():
    # the edge of a gel: the FOV next door is at 60 um, this one at 15 um
    predictor = HeightPredictor()
    predictor.add("A1", 0, 10.0, 10.0, _found(60.0, 60.0))
    prediction = predictor.predict("A1", 1, 10.7, 10.0)
    result = search_sample_plane(_curve((15.0, 60)), PARAMS, prediction)
    assert prediction.confident and result.method == "full" and result.height_um == pytest.approx(15.0, abs=0.5)


def test_a_map_point_predicts_its_place_until_the_place_is_searched_again():
    predictor = HeightPredictor()
    predictor.add_map_point("A1", 10.0, 10.0, 42.0, 80.0)
    assert predictor.n_points("A1") == predictor.n_points() == 1 and predictor.n_points("B2") == 0
    prediction = predictor.predict("A1", 7, 10.0, 10.0)  # by its place: the FOV's index is another acquisition's
    assert prediction.confident and (prediction.height_um, prediction.peak_metric) == (42.0, 80.0)
    assert predictor.predict("A1", 8, 11.0, 10.0).confident  # the FOV next to it
    assert not predictor.predict("A1", 9, 12.0, 10.0).confident  # further off: one point holds no plane

    predictor.add("A1", 7, 10.0, 10.0, _found(45.0))
    assert predictor.n_points() == 1 and predictor.predict("A1", 7, 10.0, 10.0).height_um == 45.0


def test_the_height_surface_runs_along_the_triangles_between_the_places_found():
    found = [(0, 0, 10.0), (10, 0, 30.0), (0, 10, 50.0), (10, 10, 70.0)]  # a plane: 10 + 2x + 4y
    at = [(5, 5), (2, 1), (0, 0), (10, 10), (7.5, 2.5)]
    assert sps.height_surface(found, at) == pytest.approx([40.0, 18.0, 10.0, 70.0, 35.0])
    # outside the places found: the height at the nearest point of their outline, and nothing beyond the reach
    outside = sps.height_surface(found, [(-2, -1), (13, 11), (5, -3), (12, 5), (30, 30)], reach_mm=6.0)
    assert outside[:4] == pytest.approx([10.0, 70.0, 20.0, 50.0]) and np.isnan(outside[4])
    # so that the surface has no step of its own out there: places close together are close in height
    ring = [(5 + 9 * np.cos(a), 5 + 9 * np.sin(a)) for a in np.linspace(0, 2 * np.pi, 721)]
    assert np.abs(np.diff(sps.height_surface(found, ring))).max() < 1.0
    # never above or below what was found: a step stays a step, with a slope across it
    step = [(0, 0, 15.0), (0, 5, 15.0), (5, 0, 60.0), (5, 5, 60.0)]
    across = sps.height_surface(step, [(x, 2.5) for x in np.linspace(0, 5, 11)])
    assert across.min() >= 15.0 and across.max() <= 60.0 and np.all(np.diff(across) >= 0)


def test_the_height_surface_of_one_place_is_its_height_and_of_places_in_a_line_follows_the_line():
    assert np.isnan(sps.height_surface([], [(1, 1)])).all() and len(sps.height_surface([(0, 0, 5.0)], [])) == 0
    assert sps.height_surface([(0, 0, 20.0)], [(3, 4), (0, 0)]) == pytest.approx([20.0, 20.0])
    two = [(0, 0, 20.0), (10, 0, 40.0)]
    assert sps.height_surface(two, [(2, 0), (9, 3), (-4, 1), (15, 0)]) == pytest.approx([24.0, 38.0, 20.0, 40.0])
    in_a_line = [(10, 0, 40.0), (0, 0, 20.0), (5, 0, 26.0)]  # one row of FOVs spans no triangle
    assert sps.height_surface(in_a_line, [(2.5, 1), (7.5, -1), (12, 2)]) == pytest.approx([23.0, 33.0, 40.0])
    assert sps.height_surface([(1, 1, 20.0), (1, 1, 30.0)], [(1, 2)])[0] in (20.0, 30.0)  # one place twice
    assert sps.height_surface([(0, 0, 20.0, 3.3)], [(1, 1, 0.5)]) == pytest.approx([20.0])  # more columns: ignored


def test_the_survey_takes_about_one_fov_per_square_of_its_spacing():
    xs = 5 + 0.7 * np.arange(48)
    grid = [(x, y) for y in xs for x in xs]  # 33 mm x 33 mm
    chosen = sps.survey_fovs(grid, 5.0)
    assert len(chosen) == 49 and chosen == sorted(chosen)
    picked = np.array([grid[i] for i in chosen])
    nearest = [np.sort(np.hypot(*(picked - p).T))[1] for p in picked]
    assert 3.5 <= min(nearest) and max(nearest) <= 6.5


@pytest.mark.parametrize("across", [12, 13, 14, 17, 40])
@pytest.mark.parametrize("spacing_mm", [2.0, 3.0, 5.0, 8.0])
@pytest.mark.parametrize("round_well", [False, True])
def test_the_survey_fovs_are_centred_on_the_region(across, spacing_mm, round_well):
    pitch = 0.8
    centre = 20.0 + pitch * (across - 1) / 2
    grid = [(20.0 + pitch * i, 20.0 + pitch * j) for j in range(across) for i in range(across)]
    if round_well:
        grid = [p for p in grid if np.hypot(p[0] - centre, p[1] - centre) <= pitch * across / 2]
    picked = np.array([grid[i] for i in sps.survey_fovs(grid, spacing_mm)])
    xs = sorted({p[0] for p in grid})
    squares = max(1, int((xs[-1] - xs[0]) / spacing_mm + 0.5))
    if len(xs) % 2 == 1 or squares % 2 == 0:
        # as many to the left of the middle as to the right, above as below: the same FOVs mirrored
        mirrored = 2 * centre - picked
        assert {tuple(np.round(p, 6)) for p in picked} == {tuple(np.round(p, 6)) for p in mirrored}
    # (with an even number of FOVs across there is none in the middle, for the square in the middle to take)
    assert np.abs(picked.mean(axis=0) - centre).max() <= pitch / 2 / squares + 1e-9


def test_a_region_smaller_than_the_spacing_has_one_survey_fov_in_its_middle():
    grid = [(x, y) for y in (0, 0.7, 1.4) for x in (0, 0.7, 1.4)]
    assert sps.survey_fovs(grid, 5.0) == [4]
    assert sps.survey_fovs([(3.0, 4.0, 1.0)], 5.0) == [0]  # coordinates may carry z
    assert sps.survey_fovs(grid, 0) == [] and sps.survey_fovs([], 5.0) == []


def _plate(rows, cols, pitch_mm, fovs_across=1, step_mm=0.8):
    """Wells in the order a plate is scanned: rows from the top, every other one from the right."""
    wells = {}
    for row in range(rows):
        for col in range(cols) if row % 2 == 0 else reversed(range(cols)):
            wells[f"{chr(65 + row)}{col + 1}"] = [
                (col * pitch_mm + i * step_mm, row * pitch_mm + j * step_mm)
                for j in range(fovs_across)
                for i in range(fovs_across)
            ]
    return wells


def test_the_survey_of_one_large_region_is_that_regions_own():
    xs = 5 + 0.7 * np.arange(48)
    grid = [(x, y) for y in xs for x in xs]
    assert sps.survey_plan({"gel": grid}, 5.0) == {"gel": sps.survey_fovs(grid, 5.0)}
    assert sps.survey_plan({"gel": grid}, 0) == {} and sps.survey_plan({}, 5.0) == {}


def test_the_survey_of_a_plate_visits_every_well_at_its_central_fov():
    plate = _plate(8, 12, 9.0, fovs_across=3)  # 96 wells, 9 FOVs each
    plan = sps.survey_plan(plate, 5.0, max_per_region=9)  # wells are further apart than the spacing: all of them
    assert list(plan) == list(plate) and set(map(tuple, plan.values())) == {(4,)}


@pytest.mark.parametrize("rows, cols, pitch_mm, wells", [(16, 24, 4.5, 192), (32, 48, 2.25, 264)])
def test_wells_closer_together_than_the_spacing_are_not_each_surveyed(rows, cols, pitch_mm, wells):
    plate = _plate(rows, cols, pitch_mm)
    plan = sps.survey_plan(plate, 5.0, max_per_region=9)
    assert len(plan) == wells and all(len(fovs) == 1 for fovs in plan.values())
    centres = np.array([plate[name][0] for name in plan])
    for well in plate.values():  # no well is far from a surveyed one
        assert np.hypot(*(centres - well[0]).T).min() <= 5.0
    assert len(sps.survey_plan(plate, pitch_mm, max_per_region=9)) == len(plate)  # a spacing of the pitch: all


def test_the_limit_is_of_the_survey_fovs_in_one_well():
    plate = _plate(2, 3, 39.0, fovs_across=40)  # 6 wells, FOVs over 32 mm of each
    unlimited = sps.survey_plan(plate, 5.0)
    assert {len(fovs) for fovs in unlimited.values()} == {36}  # one every 5 mm
    plan = sps.survey_plan(plate, 5.0, max_per_region=9)
    assert set(plan) == set(plate) and {len(fovs) for fovs in plan.values()} == {9}  # 3 x 3, spread over the well
    xy = np.array(plate["A1"])[plan["A1"]]
    assert np.ptp(xy[:, 0]) > 15 and np.ptp(xy[:, 1]) > 15
    assert {len(fovs) for fovs in sps.survey_plan(plate, 5.0, max_per_region=1).values()} == {1}


# ----------------------------------------------------------------------------- the record


def _row(fov, outcome):
    row = dict.fromkeys(sps.COLUMNS, "")
    row.update({"fov": fov, "outcome": outcome, "region": "A1", "time_point": 0})
    return row


def test_the_record_writes_a_row_per_fov_as_it_happens(tmp_path):
    record = SamplePlaneSearchRecord(str(tmp_path))
    record.add(_row(0, FOUND))
    record.add(_row(1, NO_CONTRAST))

    with open(tmp_path / sps.CSV_NAME, newline="") as f:  # before close(): a run that ends early keeps its rows
        rows = list(csv.DictReader(f))
    assert [r["fov"] for r in rows] == ["0", "1"] and tuple(rows[0]) == sps.COLUMNS

    record.close()
    assert record.counts == {FOUND: 1, NO_CONTRAST: 1}


def test_a_record_that_cannot_be_written_does_not_raise(tmp_path):
    record = SamplePlaneSearchRecord(str(tmp_path / "missing folder"))
    record.add(_row(0, FOUND))
    record.add(_row(1, FOUND))
    record.close()
    assert record.counts == {FOUND: 2}


def test_a_series_is_one_csv_field():
    assert sps.format_series([1.0, 2.5, -6.0], ".2f") == "1.00;2.50;-6.00"


def _full_row(fov, outcome=FOUND, phase=sps.RUN, **values):
    row = {
        "time": 100.0 + fov, "phase": phase, "time_point": 0, "region": "A1", "fov": fov, "x_mm": 10 + 0.7 * fov,
        "y_mm": 5.0, "reference_z_um": 1000.0, "reference_ok": True, "predicted_um": "", "outcome": outcome,
        "height_um": 40.0, "z_um": 1040.0, "method": "check", "peak_ratio": 3.0, "peak_metric": 50.0, "n_frames": 3,
        "search_time_s": 0.6, "heights_um": "37.00;40.00;43.00", "metrics": "30;50;31", "thumbnail": "",
    }  # fmt: skip
    row.update(values)
    return row


def test_the_rows_of_a_record_are_read_back_also_while_it_is_written(tmp_path):
    record = SamplePlaneSearchRecord(str(tmp_path))
    record.add(_full_row(0, predicted_um=39.5))
    record.add(_full_row(1, NO_CONTRAST, peak_metric=""))
    with open(tmp_path / sps.CSV_NAME, "a") as f:
        f.write("101.5,run,0,A1,2,11.4")  # a row half written
    rows = sps.read_rows(str(tmp_path / sps.CSV_NAME))
    assert [r["fov"] for r in rows] == [0, 1]
    assert rows[0]["heights_um"] == [37.0, 40.0, 43.0] and rows[0]["metrics"] == [30.0, 50.0, 31.0]
    assert rows[0]["predicted_um"] == 39.5 and rows[0]["reference_ok"] is True
    assert rows[1]["predicted_um"] is None and rows[1]["peak_metric"] is None
    record.close()


def test_a_map_is_the_places_found_above_a_plane_laser_af_reached_as_last_searched(tmp_path):
    record = SamplePlaneSearchRecord(str(tmp_path))
    record.add(_full_row(0, phase=sps.SURVEY, height_um=40.0))
    record.add(_full_row(1, sps.ABOVE_RANGE, phase=sps.SURVEY))
    record.add(_full_row(2, phase=sps.SURVEY, reference_ok=False))
    record.add(_full_row(3, phase=sps.SURVEY, region="B2", height_um=55.0))
    record.add(_full_row(0, height_um=41.5))  # the run after the survey
    record.close()
    assert sps.load_map(str(tmp_path / sps.CSV_NAME)) == {
        "A1": [(10.0, 5.0, 41.5, 50.0)],
        "B2": [(12.1, 5.0, 55.0, 50.0)],
    }


def test_the_survey_rows_are_not_counted_as_fovs_searched(tmp_path):
    record = SamplePlaneSearchRecord(str(tmp_path))
    record.add(_full_row(0, phase=sps.SURVEY))
    record.add(_full_row(0))
    assert record.counts == {FOUND: 1}
    record.close()


def test_the_picture_of_a_fov_keeps_the_cameras_whole_range(tmp_path):
    frame = (_texture(shape=(3000, 4000)) * 40 + 500).astype(np.uint16)
    frame[100:140, 200:240] = 60000  # a bright nucleus: brighter than nearly everything else
    small, low, high = sps.encode_picture(frame, 256)
    assert small.dtype == np.uint8 and small.shape == (187, 250) and small.max() == 255
    averaged = frame[:2992].astype(np.float32).reshape(187, 16, 250, 16).mean(axis=(1, 3))
    assert high == pytest.approx(averaged.max()) and averaged.min() <= low < np.percentile(averaged, 1)
    # the counts it stands for are the frame's, closely at the dim end, where the cells' detail is
    counts = sps.decode_picture(small, low, high)
    dim = averaged < np.percentile(averaged, 90)
    assert np.abs(counts - averaged)[dim & (averaged >= low)].max() < 0.02 * (high - low)
    assert counts.max() == pytest.approx(high)  # and the brightest pixel is not clipped
    flat, low, high = sps.encode_picture(np.full((64, 64), 7, np.uint16))
    assert flat.max() == 0 and low == high == 7

    record = SamplePlaneSearchRecord(str(tmp_path))
    saved = record.save_picture(frame, "A1", 12, 0, survey=True)
    name = saved["thumbnail"]
    assert saved["thumbnail_high"] == 60000 and 0 < saved["thumbnail_low"] < 30000  # the nucleus, the background
    # the picture kept of a FOV is large enough to zoom in on: a frame of this size at a quarter of it
    import imageio

    kept = imageio.imread(str(tmp_path / sps.THUMBNAIL_DIR / name))
    assert kept.shape[:2] == (750, 1000) and max(kept.shape) <= sps.PICTURE_MAX_PX
    assert name == "A1_12_t0_survey.jpg" and (tmp_path / sps.THUMBNAIL_DIR / name).stat().st_size > 1000
    assert record.save_picture(None, "A1", 13, 0, survey=False) == {
        "thumbnail": "",
        "thumbnail_low": "",
        "thumbnail_high": "",
    }


def test_thumbnails_can_be_turned_off(tmp_path, monkeypatch):
    monkeypatch.setattr(control._def, "SAMPLE_PLANE_SEARCH_SAVE_THUMBNAILS", False)
    assert SamplePlaneSearchRecord(str(tmp_path)).save_picture(_texture(), "A1", 0, 0, False)["thumbnail"] == ""
    assert not (tmp_path / sps.THUMBNAIL_DIR).exists()


# ----------------------------------------------------------------------------- the health of a run


def _issues(rows, params=PARAMS):
    return {i["code"]: i for i in sps.health(rows, params)["issues"]}


def test_a_run_that_goes_well_has_no_issues():
    summary = sps.health(
        [_full_row(i, phase=sps.SURVEY, method="full", n_frames=27) for i in range(5)]
        + [_full_row(i) for i in range(30)],
        PARAMS,
    )
    assert summary["issues"] == []
    assert (summary["n_survey"], summary["n_run"], summary["frames_per_fov"]) == (5, 30, 3.0)
    assert summary["outcomes"][FOUND] == 30 and summary["methods"] == {"check": 30, "window": 0, "full": 0}
    assert sps.health([], PARAMS)["issues"] == []


def test_a_survey_with_fovs_above_the_range_says_so_before_anything_is_imaged():
    rows = [_full_row(i, sps.ABOVE_RANGE if i < 4 else FOUND, phase=sps.SURVEY) for i in range(12)]
    issue = _issues(rows)["above_range"]
    assert issue["level"] == "problem" and issue["count"] == 4
    assert (
        "4 of 12 FOVs (33%)" in issue["message"] and "(150 um)" in issue["message"] and "Search to" in issue["message"]
    )


def test_fovs_with_nothing_to_focus_on_are_a_warning_and_most_of_them_a_problem():
    some = [_full_row(i, NO_CONTRAST if i < 3 else FOUND) for i in range(20)]
    assert _issues(some)["no_contrast"]["level"] == "warning"
    most = [_full_row(i, NO_CONTRAST if i < 15 else FOUND) for i in range(20)]
    assert (
        _issues(most)["no_contrast"]["level"] == "problem"
        and "illumination and exposure" in _issues(most)["no_contrast"]["message"]
    )


def test_on_a_plate_the_issues_name_the_wells_and_an_empty_well_is_reported_by_itself():
    rows = []
    for well, outcome in (("A1", FOUND), ("A2", FOUND), ("A3", NO_CONTRAST), ("B1", ABOVE_RANGE), ("B2", FOUND)):
        rows += [dict(_full_row(len(rows) + i, outcome), region=well, height_um=40.0 + len(rows)) for i in range(4)]
    rows[0]["outcome"] = NO_CONTRAST  # one empty FOV in a well with cells: not an empty well

    health = sps.health(rows, PARAMS)
    issues = {issue["code"]: issue for issue in health["issues"]}

    assert health["regions"]["A2"] == {
        "n": 4, FOUND: 4, ABOVE_RANGE: 0, BELOW_RANGE: 0, NO_CONTRAST: 0, "height_um": 44.0}  # fmt: skip
    assert health["regions"]["A3"]["height_um"] is None and health["regions"]["A1"][NO_CONTRAST] == 1
    assert issues["above_range"]["message"].endswith("In B1.")
    assert issues["empty_region"]["count"] == 4 and "anywhere in A3:" in issues["empty_region"]["message"]
    assert "no_contrast" not in issues  # the one empty FOV elsewhere is 5% of the FOVs: not worth a line


def test_on_a_plate_imaged_at_one_fov_a_well_an_empty_fov_is_an_empty_well():
    rows = [dict(_full_row(i, NO_CONTRAST if i in (3, 30) else FOUND), region=f"W{i}") for i in range(40)]
    issue = _issues(rows)["empty_region"]
    assert issue["count"] == 2 and "anywhere in W3, W30:" in issue["message"]


def test_many_wells_with_an_issue_are_named_up_to_six_the_worst_first():
    rows = []
    for index in range(9):
        beyond = 4 if index == 8 else 1  # the last well is beyond the range everywhere
        rows += [
            dict(_full_row(len(rows) + i, ABOVE_RANGE if i < beyond else FOUND), region=f"C{index + 1}")
            for i in range(4)
        ]
    message = _issues(rows)["above_range"]["message"]
    assert message.endswith("In C9, C1, C2, C3, C4, C5 and 3 more.")
    assert "In " not in _issues([_full_row(i, ABOVE_RANGE) for i in range(8)])["above_range"]["message"]  # one region


def test_laser_af_failures_and_unpredictable_heights_and_falling_sharpness_are_issues():
    rows = [_full_row(i, reference_ok=i >= 3) for i in range(30)]
    assert _issues(rows)["laser_af"]["count"] == 3
    rows = [_full_row(i, method="full" if i < 12 else "check") for i in range(30)]
    assert _issues(rows)["unpredictable"]["count"] == 12
    # a FOV beyond the range is searched over all of it whatever was predicted: that says nothing of the surface
    rows = [_full_row(i, ABOVE_RANGE if i < 12 else FOUND, method="full" if i < 12 else "check") for i in range(40)]
    assert "unpredictable" not in _issues(rows) and _issues(rows)["above_range"]["count"] == 12
    rows = [_full_row(i, peak_metric=50.0 if i < 30 else 15.0) for i in range(60)]
    assert "30% as sharp" in _issues(rows)["sharpness_falling"]["message"]


def test_the_channel_the_sample_is_found_in_is_a_setting_by_name():
    assert SamplePlaneSearchParams().channel == ""  # the first channel of the acquisition
    params = SamplePlaneSearchParams.from_dict({"channel": " Fluorescence 405 nm Ex ", "max_um": 100})
    assert params.channel == "Fluorescence 405 nm Ex" and params.max_um == 100.0
    assert SamplePlaneSearchParams.from_dict(params.as_dict()) == params
    with pytest.raises(ValueError, match="channel: '3' is not a name"):
        SamplePlaneSearchParams.from_dict({"channel": 3})
    with pytest.raises(ValueError, match="max_um: 'far' is not a number"):
        SamplePlaneSearchParams.from_dict({"max_um": "far"})


def test_an_issue_names_the_channel_the_searches_looked_in():
    rows = [dict(_full_row(i, NO_CONTRAST), channel="DAPI") for i in range(10)]
    assert "nothing to focus on in DAPI." in _issues(rows)["no_contrast"]["message"]
    rows = [_full_row(i, NO_CONTRAST) for i in range(10)]  # a record from before its rows said which
    assert "nothing to focus on in the first channel." in _issues(rows)["no_contrast"]["message"]
