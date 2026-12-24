"""The placement is checked on rendered images: frames measured, then placed only through ImagePlacement,
must show the same content at the same stage coordinates. The synthetic microscope's own geometry is used
to render, never to place."""

import json
import math

import cv2
import numpy as np
import pytest

from squid.objective_calibration.engine import ObjectiveSpec, RunConfig, run_calibration
from squid.objective_calibration.offsets import OffsetsPhase
from squid.objective_calibration.placement import ImagePlacement
from squid.objective_calibration.registration import phase_shift
from squid.objective_calibration.synthetic import FakeCalibrationHardware, FakeObjective, FakeScene

OPTICS = {"4x": (4, 0.13, 1.6), "20x": (20, 0.8, 0.32)}
OFFSET_20X = (-15.0, 9.0)
CAMERA_DEG = 0.81  # the camera rotation measured on the bench turret (#683)
SHAPE = (192, 256)


def _rot(deg):
    t = math.radians(deg)
    return np.array([[math.cos(t), -math.sin(t)], [math.sin(t), math.cos(t)]])


def _lape(crop):
    return float(np.mean(cv2.Laplacian(crop.astype(np.float64), cv2.CV_64F) ** 2))


@pytest.fixture(scope="module")
def calibrated():
    """The machine, and each objective's placement as a real calibration run measured it."""
    objectives = {
        name: FakeObjective(
            name,
            mag,
            na,
            matrix_um_per_px=px * _rot(CAMERA_DEG),
            parcentric_um=OFFSET_20X if name == "20x" else (0.0, 0.0),
        )
        for name, (mag, na, px) in OPTICS.items()
    }
    hw = FakeCalibrationHardware(objectives, FakeScene.random(), shape=SHAPE, start_objective="4x")
    cfg = RunConfig([ObjectiveSpec(n, *o) for n, o in OPTICS.items()], "BF", search_range_um=100.0, cycles=1)
    phase = OffsetsPhase(cfg, fine_metric=_lape)
    result = run_calibration(hw, cfg, fine_metric=_lape, phase2=phase)
    assert result.cycles[0].error is None
    offset = phase.results[0].offsets["20x"]
    offsets_um = {"4x": (0.0, 0.0), "20x": (offset.dx_um, offset.dy_um)}
    placements = {
        name: ImagePlacement(
            tuple(map(tuple, result.pixel_sizes[name].matrix_um_per_px.tolist())), offsets_um[name], "4x"
        )
        for name in OPTICS
    }
    return hw, placements


def _snap(hw, name, xy_um):
    hw.switch_objective(name)
    hw.move_xy_to_um(*xy_um)
    return hw.snap(name, "BF"), hw.get_xy_um()


def _view(image, affine_um, centre_um, side_um, px_um):
    """The square of the stage around centre_um, read from a placed image."""
    n = int(round(side_um / px_um))
    axis = (np.arange(n) - (n - 1) / 2) * px_um
    x, y = np.meshgrid(centre_um[0] + axis, centre_um[1] + axis)
    cols, rows, _ = np.linalg.inv(affine_um) @ np.stack([x.ravel(), y.ravel(), np.ones(x.size)])
    assert cols.min() >= 0 and rows.min() >= 0 and cols.max() <= SHAPE[1] - 1 and rows.max() <= SHAPE[0] - 1
    maps = [v.reshape(x.shape).astype(np.float32) for v in (cols, rows)]
    return cv2.remap(image.astype(np.float32), *maps, cv2.INTER_LINEAR)


def _mismatch_um(a, b, centre_um, side_um, px_um):
    """How far apart two placed images show the same content: (image, affine) each."""
    shift = phase_shift(_view(*a, centre_um, side_um, px_um), _view(*b, centre_um, side_um, px_um))
    assert shift.response > 0.15
    return math.hypot(shift.dx, shift.dy) * px_um


def test_neighbouring_tiles_meet_only_with_the_camera_rotation(calibrated):
    hw, placements = calibrated
    placement, px = placements["20x"], OPTICS["20x"][2]
    left, left_xy = _snap(hw, "20x", (0.0, 0.0))
    right, right_xy = _snap(hw, "20x", (40.0, 0.0))  # half a frame apart
    centre = np.add(left_xy, right_xy) / 2 - placement.xy_offset_um
    placed = [(im, placement.affine_um(xy, SHAPE)) for im, xy in ((left, left_xy), (right, right_xy))]
    assert _mismatch_um(*placed, centre, 28.0, px) < 0.5 * px

    unrotated = ImagePlacement(((px, 0.0), (0.0, px)), placement.xy_offset_um, "4x")
    placed = [(im, unrotated.affine_um(xy, SHAPE)) for im, xy in ((left, left_xy), (right, right_xy))]
    # what is lost without it: the step times the rotation angle, 0.57 um here
    assert _mismatch_um(*placed, centre, 28.0, px) == pytest.approx(40.0 * math.radians(CAMERA_DEG), abs=0.5 * px)


def test_images_of_two_objectives_line_up_in_the_shared_stage_coordinates(calibrated):
    hw, placements = calibrated
    low, low_xy = _snap(hw, "4x", (0.0, 0.0))
    high, high_xy = _snap(hw, "20x", (90.0, -60.0))  # away from the 4x centre, where the rotation counts too
    centre = np.subtract(high_xy, placements["20x"].xy_offset_um)
    px = OPTICS["4x"][2] / 2
    a = (low, placements["4x"].affine_um(low_xy, SHAPE))
    # content is compared at the 4x image's resolution
    smooth = cv2.GaussianBlur(high, (0, 0), 0.4 * OPTICS["4x"][2] / OPTICS["20x"][2])
    assert _mismatch_um(a, (smooth, placements["20x"].affine_um(high_xy, SHAPE)), centre, 44.0, px) < 1.0

    no_offset = ImagePlacement(placements["20x"].matrix_um_per_px, None, None, "not calibrated")
    assert _mismatch_um(a, (smooth, no_offset.affine_um(high_xy, SHAPE)), centre, 24.0, px) > 3.0


def test_the_image_centre_goes_to_the_stage_position_less_the_offset():
    placement = ImagePlacement(((0.3, 0.0), (0.0, 0.3)), (10.0, -4.0), "4x")
    affine = placement.affine_um((1000.0, 2000.0), (101, 201))
    np.testing.assert_allclose(affine @ [100, 50, 1], [990.0, 2004.0, 1.0])
    np.testing.assert_allclose(affine @ [101, 50, 1], [990.3, 2004.0, 1.0])


def test_metadata_round_trips_through_json():
    matrix = tuple(map(tuple, (0.3744 * _rot(CAMERA_DEG)).tolist()))
    for placement in (
        ImagePlacement(matrix, (10.4, 66.76), "4x"),
        ImagePlacement(matrix, None, None, "camera ROI centre changed"),
    ):
        data = json.loads(json.dumps(placement.to_metadata()))
        assert data["camera_rotation_deg"] == pytest.approx(CAMERA_DEG)
        assert ImagePlacement.from_metadata(data) == placement
    assert placement.pixel_size_um == pytest.approx(0.3744)
    assert ImagePlacement.from_metadata(None) is None


def test_a_damaged_matrix_is_refused():
    with pytest.raises(ValueError, match="2x2"):
        ImagePlacement.from_metadata({"matrix_um_per_px": [[0.3, 0.0]]})
    with pytest.raises(ValueError, match="2x2"):
        ImagePlacement.from_metadata({"matrix_um_per_px": [[0.3, 0.0], [0.0, float("nan")]]})
