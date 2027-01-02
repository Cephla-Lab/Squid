"""The optics of the laser autofocus simulation: where the reflections of the coverslip fall on the focus camera."""

import pytest

from squid.laser_af_optics import LaserAFOptics, LaserAFScene, Objective, reflections

OPTICS = LaserAFOptics()
OBJECTIVES = {
    "2x": Objective(2, 0.10, 180, "air"),
    "4x": Objective(4, 0.13, 180, "air"),
    "10x": Objective(10, 0.3, 180, "air"),
    "20x": Objective(20, 0.8, 180, "air"),
    "40x": Objective(40, 0.95, 180, "air"),
    "50x": Objective(50, 0.8, 180, "air"),
    "60x": Objective(60, 1.2, 180, "water"),
}
PIXEL_UM = 2.4


def _spots(name, z_um=0.0, optics=OPTICS):
    return reflections(optics, OBJECTIVES[name], z_um)


@pytest.mark.parametrize(
    "name, um_per_pixel",
    [("2x", 97), ("4x", 24.3), ("10x", 3.86), ("20x", 0.948), ("40x", 0.218), ("50x", 0.129), ("60x", 0.124)],
)
def test_how_far_the_spot_moves(name, um_per_pixel):
    sample_surface = _spots(name, 1.0)[0]
    assert PIXEL_UM / sample_surface.x_um == pytest.approx(um_per_pixel, rel=0.01)


@pytest.mark.parametrize("immersion, um_per_pixel", [("water", 0.124), ("silicone oil", 0.133), ("oil", 0.146)])
def test_the_medium_changes_it(immersion, um_per_pixel):
    spot = reflections(OPTICS, Objective(60, 1.2, 180, immersion), 1.0)[0]
    assert PIXEL_UM / spot.x_um == pytest.approx(um_per_pixel, rel=0.01)


def test_the_tube_lens_changes_it():
    spot = reflections(OPTICS, Objective(20, 0.8, 200, "air"), 1.0)[0]
    assert PIXEL_UM / spot.x_um == pytest.approx(1.18, rel=0.01)


@pytest.mark.parametrize(
    "name, z_um, x_px, width_x_px, width_y_px, peak",
    [
        # from a full diffraction calculation of the same optics, one surface, 2 mm beam offset
        ("10x", 0, 0, 23, 23, 1),
        ("10x", 100, 25.9, 27, 27, 0.764),
        ("20x", 25, 26.4, 26, 27, 0.748),
        ("20x", 50, 52.8, 35, 35, 0.429),
        ("20x", 100, 105.7, 59, 57, 0.158),
        ("40x", 15, 69.5, 48, 41, 0.269),
        ("40x", 30, 139.1, 87, 71, 0.085),
        ("50x", 5, 39.4, 36, 29, 0.491),
        ("50x", 15, 118.2, 85, 61, 0.104),
        ("60x", 5, 40.8, 35, 31, 0.493),
        ("60x", 15, 122.4, 82, 63, 0.102),
        ("60x", 30, 244.8, 158, 119, 0.028),
    ],
)
def test_against_the_diffraction_calculation(name, z_um, x_px, width_x_px, width_y_px, peak):
    spot = _spots(name, z_um)[0]
    assert spot.x_um / PIXEL_UM == pytest.approx(x_px, rel=0.02, abs=0.1)
    assert 2 * spot.radius_x_um / PIXEL_UM == pytest.approx(width_x_px, rel=0.05)
    assert 2 * spot.radius_y_um / PIXEL_UM == pytest.approx(width_y_px, rel=0.05)
    assert spot.peak == pytest.approx(peak, rel=0.05)


@pytest.mark.parametrize(
    "name, x_px, peak",
    [("2x", 1, 11), ("10x", 29, 8), ("20x", 117, 1.5), ("40x", 483, 0.09), ("50x", 776, 0.04), ("60x", 1157, 0.0013)],
)
def test_the_other_surface_of_the_coverslip(name, x_px, peak):
    """Beside the sample surface, and how bright against it. 0.43 % and 4.2 % of the light come back from them, so the
    other surface is the brighter one until it is out of focus."""
    sample_surface, other_surface = _spots(name)
    assert (sample_surface.x_um, sample_surface.peak) == (0, 1)
    assert other_surface.x_um / PIXEL_UM == pytest.approx(x_px, abs=0.6)
    assert other_surface.peak == pytest.approx(peak, rel=0.25)


@pytest.mark.parametrize("name, lower_by_um", [("10x", 112), ("20x", 111), ("40x", 105), ("50x", 100), ("60x", 144)])
def test_the_z_at_which_the_other_surface_is_where_the_sample_surface_was(name, lower_by_um):
    per_um = _spots(name, 1.0)[0].x_um
    other_surface = _spots(name, -lower_by_um)[1]
    assert abs(other_surface.x_um / per_um) < 1


def test_no_light_comes_back_when_the_beam_misses_the_opening_of_the_objective():
    # 60x / 1.2: its opening has a radius of 1.2 * 3 mm
    assert len(_spots("60x", optics=LaserAFOptics(beam_offset_mm=3.5))) == 2
    assert _spots("60x", optics=LaserAFOptics(beam_offset_mm=3.7)) == []
    # an NA that the medium cannot have
    assert reflections(LaserAFOptics(beam_offset_mm=3.2), Objective(60, 1.2, 180, "air"), 0) == []


def test_total_reflection_at_the_sample_surface():
    """A beam steeper than water takes: all of it comes back from the sample surface."""
    sample_surface, other_surface = reflections(LaserAFOptics(beam_offset_mm=4.1), Objective(60, 1.45, 180, "oil"), 0)
    assert sample_surface.peak == 1
    assert other_surface.peak < 1e-4


class TestScene:
    """What the microscope is doing: where the sample is, and whether the AF laser is on."""

    def _scene(self, **values):
        self.now = {"z_um": 1000.0, "x_mm": 10.0, "on": True, "objective": OBJECTIVES["20x"], "optics": OPTICS}
        self.now.update(values)
        return LaserAFScene(
            z_um=lambda: self.now["z_um"],
            x_mm=lambda: self.now["x_mm"],
            laser_is_on=lambda: self.now["on"],
            objective=lambda: self.now["objective"],
            optics=lambda: self.now["optics"],
            tilt_um_per_mm=lambda: 0.5,
        )

    def test_dark_with_the_laser_off(self):
        assert self._scene(on=False).reflections() == []

    def test_in_focus_where_z_is_when_the_laser_is_first_on(self):
        scene = self._scene(on=False)
        scene.reflections()
        self.now.update(z_um=1234.0, on=True)
        assert scene.reflections() == _spots("20x", 0.0)
        self.now["z_um"] = 1244.0
        assert scene.reflections() == _spots("20x", 10.0)
        self.now["on"] = False
        scene.reflections()
        self.now["on"] = True
        assert scene.reflections() == _spots("20x", 10.0)  # the sample stays where it is

    def test_the_sample_rises_along_x(self):
        scene = self._scene()
        scene.reflections()
        self.now["x_mm"] = 30.0  # 20 mm further the sample is 10 um higher: z is 10 um below it
        assert scene.reflections() == _spots("20x", -10.0)

    def test_follows_the_objective_and_the_beam_offset(self):
        scene = self._scene()
        scene.reflections()
        self.now.update(z_um=1010.0, objective=OBJECTIVES["60x"])
        assert scene.reflections() == _spots("60x", 10.0)
        self.now["optics"] = LaserAFOptics(beam_offset_mm=1.5)
        assert scene.reflections() == _spots("60x", 10.0, LaserAFOptics(beam_offset_mm=1.5))
