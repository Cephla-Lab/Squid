"""find_spot_location on focus-camera frames with no laser spot in them.

On a rig, a coverslip pulled far enough moves the reflection off the focus camera: the frames come back black (8-bit
background of about 1 count, maximum 1-2). The x profile of a frame is normalized before its peaks are found, so the
noise of a black frame, or a faint glow of stray light, used to give a spot and so a displacement. These frames
must give no spot.
"""

import numpy as np
import pytest

from control.utils import SpotDetectionMode, find_spot_location

SHAPE = (256, 1536)  # the laser AF crop
RIG_PARAMS = {  # the 60x profile of the rig where the black frames were recorded
    "y_window": 96,
    "x_window": 20,
    "min_peak_width": 10,
    "min_peak_distance": 10,
    "min_peak_prominence": 0.2,
    "spot_spacing": 100,
}
MODES = [SpotDetectionMode.SINGLE, SpotDetectionMode.MULTI_RIGHT, SpotDetectionMode.MULTI_LEFT]


def black_frame(seed):
    """Background 1 count, a few pixels 0 or 2: what the focus camera reads with the reflection out of view."""
    rng = np.random.default_rng(seed)
    return np.clip(np.round(1 + rng.normal(0, 0.3, SHAPE)), 0, 255).astype(np.uint8)


def blob(x_px, y_px, peak, sigma_x, sigma_y):
    x = np.arange(SHAPE[1])
    y = np.arange(SHAPE[0])
    return peak * np.outer(np.exp(-((y - y_px) ** 2) / (2 * sigma_y**2)), np.exp(-((x - x_px) ** 2) / (2 * sigma_x**2)))


def with_light(frame, light):
    return np.clip(np.round(frame + light), 0, 255).astype(np.uint8)


@pytest.mark.parametrize("mode", MODES)
def test_a_faint_glow_on_a_black_frame_is_not_a_spot(mode):
    # 1-2 counts of stray light, broad and alone: its normalized profile is a clean single peak
    frame = with_light(np.zeros(SHAPE), blob(620, 128, 2.4, 60, 40))

    with pytest.raises(ValueError, match="No spot"):
        find_spot_location(frame, mode=mode, params=RIG_PARAMS)


@pytest.mark.parametrize("mode", MODES)
def test_stray_light_a_few_counts_over_the_background_is_not_a_spot(mode):
    frame = with_light(black_frame(seed=1), blob(1100, 128, 5, 120, 50))

    with pytest.raises(ValueError, match="No spot"):
        find_spot_location(frame, mode=mode, params=RIG_PARAMS)


@pytest.mark.parametrize("seed", range(20))
def test_black_frames_give_no_spot(seed):
    with pytest.raises(ValueError):
        find_spot_location(black_frame(seed), mode=SpotDetectionMode.SINGLE, params=RIG_PARAMS)


@pytest.mark.parametrize("peak", [30, 150, 255])
def test_a_spot_on_the_same_background_is_found_where_it_is(peak):
    frame = with_light(black_frame(seed=2), blob(700.0, 128, peak, 5, 7))

    x, y = find_spot_location(frame, mode=SpotDetectionMode.SINGLE, params=RIG_PARAMS)

    assert x == pytest.approx(700.0, abs=1)
    assert y == pytest.approx(128.0, abs=1)


def test_the_needed_signal_to_noise_is_a_parameter():
    frame = with_light(black_frame(seed=3), blob(700.0, 128, 30, 5, 7))

    with pytest.raises(ValueError, match="No spot"):
        find_spot_location(frame, mode=SpotDetectionMode.SINGLE, params={**RIG_PARAMS, "min_spot_snr": 100})
