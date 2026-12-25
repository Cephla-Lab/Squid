import math

import pytest

from squid_service.focus_search import depth_of_field_um, heights, search_focus


def lens(focus_um, floor=1.0, height=5.0, width_um=8.0):
    return lambda z: floor + height * math.exp(-(((z - focus_um) / width_um) ** 2))


def test_heights_reach_both_ends_going_up():
    assert heights(0, 10, 4) == pytest.approx([0, 10 / 3, 20 / 3, 10])
    assert heights(0, 1, 5) == [0, 1]


def test_depth_of_field():
    assert depth_of_field_um(0.8, 0.376) == pytest.approx(1.33, abs=0.01)
    assert depth_of_field_um(0.13, 1.88) > 40


@pytest.mark.parametrize("focus_um", [-60.0, 0.0, 12.3, 71.7])
def test_the_focus_is_found_between_the_planes_looked_at(focus_um):
    found = search_focus(lens(focus_um), -100, 100, 1.3)

    assert found.z_um == pytest.approx(focus_um, abs=0.1)
    assert found.reason == "" and found.curve == sorted(found.curve)


def test_the_same_sharpness_everywhere_is_no_focus():
    found = search_focus(lambda z: 1.0 + 0.02 * math.sin(z), -100, 100, 1.3)

    assert found.z_um is None and "is there a sample" in found.reason


@pytest.mark.parametrize("focus_um, where", [(-104.0, "below"), (104.0, "above")])
def test_a_focus_outside_the_search_is_not_guessed(focus_um, where):
    found = search_focus(lens(focus_um, width_um=20.0), -100, 100, 1.3)

    assert found.z_um is None and where in found.reason


def test_black_images_are_no_focus():
    assert search_focus(lambda z: 0.0, -10, 10, 1.0).z_um is None
