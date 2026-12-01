"""Laser AF must use the saved settings of its spot detector, and the machine config's crop sizes."""

import numpy as np
import pytest

import control._def
import control.microscope
import tests.control.test_stubs as ts
from control._def import SpotDetectionMode, SpotDetector
from control.models import LaserAFConfig

SPOT_X_PX = 522.0  # 10 px right of the reference (512) = 2 um at 0.2 um/px


def spots_image(spots, shape=(256, 1024), y_px=128):
    """spots: (x_px, amplitude, sigma_x_px) for each spot on one row, like the AF laser's reflections."""
    x = np.arange(shape[1])
    profile = sum(amplitude * np.exp(-((x - x_px) ** 2) / (2 * sigma_px**2)) for x_px, amplitude, sigma_px in spots)
    gy = np.exp(-((np.arange(shape[0]) - y_px) ** 2) / (2 * 5.0**2))
    return np.round(255 * np.outer(gy, profile) / profile.max()).astype(np.uint8)


def blobs_image(blobs, shape=(256, 1024)):
    """blobs: (x_px, y_px, amplitude, sigma_x_px, sigma_y_px) for each one, the brightest at 255."""
    y, x = np.ogrid[: shape[0], : shape[1]]
    image = sum(
        amplitude * np.exp(-((x - x_px) ** 2) / (2 * sigma_x_px**2) - ((y - y_px) ** 2) / (2 * sigma_y_px**2))
        for x_px, y_px, amplitude, sigma_x_px, sigma_y_px in blobs
    )
    return np.round(255 * image / image.max()).astype(np.uint8)


def roi_frame(camera, sensor):
    """The sensor image cut to the camera's region of interest, as the real focus camera returns it."""
    x, y, width, height = camera.get_region_of_interest()
    return sensor[y : y + height, x : x + width]


@pytest.fixture(scope="module")
def laser_af():
    scope = control.microscope.Microscope.build_from_global_config(True, skip_init=True)
    yield ts.get_test_laser_autofocus_controller(scope)
    scope.close()


@pytest.mark.parametrize(
    "setting, saved_value, spots",
    [
        # one spot narrower than the default min width (10 px)
        ("min_peak_width", 3, [(SPOT_X_PX, 1.0, 1.5)]),
        # a second, weaker spot that stands out more than the default prominence (0.2) but less than the saved one
        ("min_peak_prominence", 0.8, [(SPOT_X_PX, 1.0, 5.0), (700.0, 0.5, 5.0)]),
        # a second, weaker spot farther than the default min distance (10 px) but closer than the saved one
        ("min_peak_distance", 60, [(SPOT_X_PX, 1.0, 5.0), (SPOT_X_PX + 40, 0.6, 5.0)]),
    ],
)
def test_saved_peak_setting_reaches_spot_detection(laser_af, setting, saved_value, spots):
    """The default settings reject each image, so the measurement succeeds only if the saved value is used."""
    laser_af.laser_af_properties = LaserAFConfig(
        x_reference=512.0,
        pixel_to_um=0.2,
        has_reference=True,
        spot_detection_mode=SpotDetectionMode.SINGLE,
        laser_af_averaging_n=1,
        **{setting: saved_value},
    )
    laser_af.get_new_frame = lambda: spots_image(spots)

    assert laser_af.measure_displacement() == pytest.approx(2.0, abs=0.05)


CENTER_ROW_PX = 128.0
SPOT = (SPOT_X_PX, CENTER_ROW_PX, 1.0, 5.0, 5.0)


@pytest.mark.parametrize(
    "setting, saved_value, blobs",
    [
        # a second, weaker spot brighter than the default threshold (8) but dimmer than the saved one
        ("cc_threshold", 100, [SPOT, (700.0, CENTER_ROW_PX, 0.3, 5.0, 5.0)]),
        # a second, small spot larger than the default min area (5 px) but smaller than the saved one
        ("cc_min_area", 200, [SPOT, (700.0, CENTER_ROW_PX, 1.0, 1.5, 1.5)]),
        # a second spot smaller than the default max area (20000 px) but larger than the saved one
        ("cc_max_area", 1000, [SPOT, (700.0, CENTER_ROW_PX, 1.0, 12.0, 12.0)]),
        # one spot farther from the centre row than the default row tolerance (50 px)
        ("cc_row_tolerance", 100, [(SPOT_X_PX, CENTER_ROW_PX + 70, 1.0, 5.0, 5.0)]),
        # one spot more elongated than the default max aspect ratio (2.5)
        ("cc_max_aspect_ratio", 5.0, [(SPOT_X_PX, CENTER_ROW_PX, 1.0, 20.0, 5.0)]),
        # single bright pixels, which are regions of their own unless the frame is filtered
        ("cc_filter_sigma", 1.0, "spot and bright pixels"),
    ],
)
def test_saved_connected_components_setting_reaches_spot_detection(laser_af, setting, saved_value, blobs):
    """The other settings reject each image, so the measurement succeeds only if the saved value is used."""
    settings = {"cc_filter_sigma": 0.0}
    if blobs == "spot and bright pixels":
        image = blobs_image([SPOT])
        image[::16, ::64] = 255
        settings.update(cc_threshold=100.0, cc_min_area=1)
    else:
        image = blobs_image(blobs)
    laser_af.get_new_frame = lambda: image

    def measure(**changed):
        laser_af.laser_af_properties = LaserAFConfig(
            x_reference=512.0,
            pixel_to_um=0.2,
            has_reference=True,
            spot_detection_mode=SpotDetectionMode.SINGLE,
            spot_detector=SpotDetector.CONNECTED_COMPONENTS,
            laser_af_averaging_n=1,
            **{**settings, **changed},
        )
        return laser_af.measure_displacement()

    assert np.isnan(measure())
    assert measure(**{setting: saved_value}) == pytest.approx(2.0, abs=0.05)


def test_the_line_profile_detector_is_not_given_the_settings_of_connected_components(laser_af):
    """A profile keeps the settings of both detectors. With the line profile, a spot that the connected-components
    settings would reject is measured."""
    laser_af.laser_af_properties = LaserAFConfig(
        x_reference=512.0,
        pixel_to_um=0.2,
        has_reference=True,
        spot_detection_mode=SpotDetectionMode.SINGLE,
        laser_af_averaging_n=1,
        cc_threshold=250.0,
        cc_max_area=6,
    )
    laser_af.get_new_frame = lambda: spots_image([(SPOT_X_PX, 1.0, 5.0)])

    assert laser_af.measure_displacement() == pytest.approx(2.0, abs=0.05)


def test_initialize_with_connected_components_finds_a_spot_far_from_the_centre_row_of_the_sensor(laser_af, monkeypatch):
    """The row tolerance is for the detection strip, which Initialize centres on the spot. On the whole sensor the
    spot is on any row."""
    monkeypatch.setattr(laser_af._config_repo, "save_laser_af_config", lambda *args: None)
    laser_af.laser_af_properties = LaserAFConfig(
        spot_detection_mode=SpotDetectionMode.SINGLE,
        spot_detector=SpotDetector.CONNECTED_COMPONENTS,
        laser_af_averaging_n=1,
    )
    # 240 rows above the centre row, with a row tolerance of 50
    sensor = blobs_image([(960.0, 300.0, 1.0, 5.0, 5.0)], shape=(1080, 1920))
    laser_af.get_new_frame = lambda: roi_frame(laser_af.camera, sensor)

    assert laser_af.initialize_auto()
    x, y, width, height = laser_af.camera.get_region_of_interest()
    assert (x + width / 2, y + height / 2) == (pytest.approx(960.0, abs=8), pytest.approx(300.0, abs=2))


def test_initialize_takes_the_crop_sizes_from_the_machine_config(laser_af, monkeypatch):
    """A loaded profile carries the crop sizes it was saved with; Initialize must use the .ini ones."""
    monkeypatch.setattr(control._def, "LASER_AF_CROP_WIDTH", 1024)
    # tall enough for spot detection's y window (96 rows either side of the spot), and not the saved 256
    monkeypatch.setattr(control._def, "LASER_AF_CROP_HEIGHT", 224)
    monkeypatch.setattr(control._def, "LASER_AF_INITIALIZE_CROP_WIDTH", 2800)
    monkeypatch.setattr(control._def, "LASER_AF_INITIALIZE_CROP_HEIGHT", 1800)
    # keep the simulated calibration out of the checkout's user profile
    monkeypatch.setattr(laser_af._config_repo, "save_laser_af_config", lambda *args: None)
    laser_af.laser_af_properties = LaserAFConfig(
        width=1536,
        height=256,
        initialize_crop_width=1200,
        initialize_crop_height=800,
        spot_detection_mode=SpotDetectionMode.SINGLE,
        laser_af_averaging_n=1,
    )
    # outside the saved initialize crop (1200 x 800 around the sensor centre), inside the .ini one
    sensor = spots_image([(604.0, 1.0, 5.0)], shape=(2064, 3088), y_px=401)
    laser_af.get_new_frame = lambda: roi_frame(laser_af.camera, sensor)

    assert laser_af.initialize_auto()
    assert laser_af.camera.get_region_of_interest() == (88, 288, 1024, 224)


def test_initialize_finds_the_spot_of_a_controller_that_has_a_reference(laser_af, monkeypatch):
    """The reference x is on the strip of the last Initialize, and the search is on the whole sensor: a spot is not
    held against that reference."""
    monkeypatch.setattr(laser_af._config_repo, "save_laser_af_config", lambda *args: None)
    laser_af.laser_af_properties = LaserAFConfig(
        spot_detection_mode=SpotDetectionMode.SINGLE, laser_af_averaging_n=1, x_reference=100.0, has_reference=True
    )
    sensor = spots_image([(960.0, 1.0, 5.0)], shape=(1080, 1920), y_px=540)
    laser_af.get_new_frame = lambda: roi_frame(laser_af.camera, sensor)

    assert laser_af.initialize_auto()
