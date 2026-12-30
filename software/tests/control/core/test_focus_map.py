"""Fitting a FocusMap surface and reading it back at one FOV."""

import pytest

from control.core.core import FocusMap

GRID = [(x, y) for x in range(4) for y in range(4)]
# A 4 x 4 grid on a round well loses its corners. A cubic spline needs 16 points, so 12 fall back to RBF.
ROUND_WELL = [p for p in GRID if p not in {(0, 0), (0, 3), (3, 0), (3, 3)}]


@pytest.mark.parametrize(
    "method, coords",
    [("spline", GRID), ("rbf", GRID), ("spline", ROUND_WELL)],
    ids=["spline", "rbf", "spline-falls-back-to-rbf"],
)
def test_interpolate_single_fov_on_tilted_plane(method, coords):
    focus_map = FocusMap()
    focus_map.set_method(method)
    focus_map.fit({"A1": [(x, y, 1.0 + 0.001 * x) for x, y in coords]})

    z = focus_map.interpolate(1.5, 1.5)

    assert isinstance(z, float)
    assert z == pytest.approx(1.0015, abs=1e-6)
