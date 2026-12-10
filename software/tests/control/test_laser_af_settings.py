"""Laser AF must use the saved settings of its spot detector, and the machine config's crop sizes."""

import numpy as np
import pytest

import control._def
import tests.control.test_stubs as ts
from control._def import SpotDetectionMode, SpotDetector
from control.models import LaserAFConfig
from tests.control.laser_af_fixtures import (  # noqa: F401  (scope is a fixture)
    CROP_REGION,
    NO_SPOT,
    SETTINGS,
    SPOT_AT_THE_CENTRE,
    WHOLE_SENSOR,
    out_of_travel,
    roi_frame,
    scope,
    spots_image,
)
from tests.control.test_utils import blobs_image

SPOT_X_PX = 522.0  # 10 px right of the reference (512) = 2 um at 0.2 um/px


@pytest.fixture(scope="module")
def laser_af(scope):
    return ts.get_test_laser_autofocus_controller(scope)


@pytest.fixture
def recorded():
    """recorded(signal) is the list of what the signal emits from then on, until the test ends."""
    connections = []

    def record(signal):
        emitted = []
        slot = emitted.append
        signal.connect(slot)
        connections.append((signal, slot))
        return emitted

    yield record
    for signal, slot in connections:
        signal.disconnect(slot)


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
SPOT_AMONG_BRIGHT_PIXELS = blobs_image([SPOT])
SPOT_AMONG_BRIGHT_PIXELS[::16, ::64] = 255


@pytest.mark.parametrize(
    "setting, saved_value, image, other_settings",
    [
        # a second, weaker spot brighter than the default threshold (8) but dimmer than the saved one
        ("cc_threshold", 100, blobs_image([SPOT, (700.0, CENTER_ROW_PX, 0.3, 5.0, 5.0)]), {}),
        # a second, small spot larger than the default min area (5 px) but smaller than the saved one
        ("cc_min_area", 200, blobs_image([SPOT, (700.0, CENTER_ROW_PX, 1.0, 1.5, 1.5)]), {}),
        # a second spot smaller than the default max area (20000 px) but larger than the saved one
        ("cc_max_area", 1000, blobs_image([SPOT, (700.0, CENTER_ROW_PX, 1.0, 12.0, 12.0)]), {}),
        # one spot farther from the centre row than the default row tolerance (50 px)
        ("cc_row_tolerance", 100, blobs_image([(SPOT_X_PX, CENTER_ROW_PX + 70, 1.0, 5.0, 5.0)]), {}),
        # one spot more elongated than the default max aspect ratio (2.5)
        ("cc_max_aspect_ratio", 5.0, blobs_image([(SPOT_X_PX, CENTER_ROW_PX, 1.0, 20.0, 5.0)]), {}),
        # single bright pixels, which are regions of their own unless the frame is filtered
        ("cc_filter_sigma", 1.0, SPOT_AMONG_BRIGHT_PIXELS, {"cc_threshold": 100.0, "cc_min_area": 1}),
    ],
)
def test_saved_connected_components_setting_reaches_spot_detection(
    laser_af, setting, saved_value, image, other_settings
):
    """The other settings reject each image, so the measurement succeeds only if the saved value is used."""
    laser_af.get_new_frame = lambda: image

    def measure(**settings):
        laser_af.laser_af_properties = LaserAFConfig(
            x_reference=512.0,
            pixel_to_um=0.2,
            has_reference=True,
            spot_detection_mode=SpotDetectionMode.SINGLE,
            spot_detector=SpotDetector.CONNECTED_COMPONENTS,
            laser_af_averaging_n=1,
            **{"cc_filter_sigma": 0.0, **other_settings, **settings},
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


@pytest.fixture
def initialize_on(laser_af, monkeypatch):
    """Run Initialize on an image of the whole sensor, for an objective that has no settings yet: the .ini gives the
    defaults. Returns whether it succeeded and what it saved to the profile."""

    def initialize(sensor, initialize_crop=None, resolution=None, centre=None, **settings):
        """centre: the point of the sensor that Initialize is told to look around, as selected on the frame."""
        monkeypatch.setattr(control._def, "LASER_AF_CROP_WIDTH", 1024)
        # tall enough for spot detection's y window (96 rows either side of the spot), and not the stock 256
        monkeypatch.setattr(control._def, "LASER_AF_CROP_HEIGHT", 224)
        if initialize_crop is not None:
            monkeypatch.setattr(control._def, "LASER_AF_INITIALIZE_CROP_WIDTH", initialize_crop[0])
            monkeypatch.setattr(control._def, "LASER_AF_INITIALIZE_CROP_HEIGHT", initialize_crop[1])
        if resolution is not None:
            monkeypatch.setattr(laser_af.camera, "get_resolution", lambda: resolution)
        saved = []
        monkeypatch.setattr(laser_af._config_repo, "save_laser_af_config", lambda *args: saved.append(args[-1]))
        laser_af.laser_af_properties = LaserAFConfig(
            spot_detection_mode=SpotDetectionMode.SINGLE, laser_af_averaging_n=1, **settings
        )
        laser_af.get_new_frame = lambda: roi_frame(laser_af.camera, sensor)
        return laser_af.initialize_auto(centre), saved

    return initialize


def test_initialize_searches_the_sensor_the_camera_reports(laser_af, initialize_on):
    """The spot sits beyond 3088 x 2064, the sensor of the usual focus camera, on a camera reporting 4000 x 3000."""
    sensor = spots_image([(3500.0, 1.0, 5.0)], shape=(3000, 4000), y_px=1500)

    succeeded, _ = initialize_on(sensor, initialize_crop=(4000, 3000), resolution=(4000, 3000))

    assert succeeded
    # the crop region centred on the spot would end 12 px past the sensor: it is moved in
    assert laser_af.camera.get_region_of_interest() == (2976, 1388, 1024, 224)


# outside the stock search area (1200 x 800 around the sensor centre), inside one of 2800 x 1800
SPOT_OUTSIDE_THE_STOCK_SEARCH_AREA = spots_image([(604.0, 1.0, 5.0)], shape=(1080, 1920), y_px=401)


def test_initialize_takes_the_crop_sizes_from_the_machine_config(initialize_on):
    """For an objective that has no settings yet: the .ini gives the defaults, of the crop region and of the search
    area."""
    succeeded, saved = initialize_on(SPOT_OUTSIDE_THE_STOCK_SEARCH_AREA, initialize_crop=(2800, 1800))

    assert succeeded
    assert (saved[-1].width, saved[-1].height) == (1024, 224)
    assert (saved[-1].initialize_crop_width, saved[-1].initialize_crop_height) == (2800, 1800)


def test_initialize_finds_the_spot_when_the_initialize_crop_exceeds_the_sensor(laser_af, initialize_on):
    """The 2800 x 1800 search crop is clamped to the 1920 x 1080 simulated sensor; the spot must map back
    to its true sensor position, not be shifted by half the missing crop."""
    succeeded, _ = initialize_on(SPOT_OUTSIDE_THE_STOCK_SEARCH_AREA, initialize_crop=(2800, 1800))

    assert succeeded
    assert laser_af.camera.get_region_of_interest() == (88, 288, 1024, 224)


def test_initialize_takes_the_crop_region_and_the_search_area_from_the_settings(laser_af, initialize_on):
    """The .ini sizes (a crop region of 1024 x 224 and a search area of 1200 x 800 here) are only the defaults of an
    objective that has no settings yet."""
    # 60 px left of the search area of the .ini, which is 1200 x 800 around the centre of the 1920 x 1080 sensor
    sensor = spots_image([(300.0, 1.0, 5.0)], shape=(1080, 1920), y_px=540)

    succeeded, saved = initialize_on(
        sensor, width=800, height=400, initialize_crop_width=1800, initialize_crop_height=1000
    )

    assert succeeded
    assert laser_af.camera.get_region_of_interest() == (0, 340, 800, 400)
    assert (saved[-1].width, saved[-1].height) == (800, 400)
    assert (saved[-1].initialize_crop_width, saved[-1].initialize_crop_height) == (1800, 1000)


# ─── The area that Initialize searches: the initialize crop, or around a point selected on the frame ───


def test_without_a_point_initialize_searches_the_initialize_crop_around_the_centre_of_the_sensor(laser_af):
    """Whatever the size of the crop region is, in the settings or in the boxes of the panel."""
    laser_af.laser_af_properties = LaserAFConfig(initialize_crop_width=1200, initialize_crop_height=800)

    assert laser_af.initialize_region() == (360, 140, 1200, 800)
    assert laser_af.initialize_region(size=(1024, 224)) == (360, 140, 1200, 800)


def test_the_initialize_crop_that_is_searched_is_no_larger_than_the_sensor(laser_af):
    laser_af.laser_af_properties = LaserAFConfig(initialize_crop_width=2800, initialize_crop_height=1800)

    assert laser_af.initialize_region() == WHOLE_SENSOR


@pytest.mark.parametrize(
    "centre, size, region",
    [
        ((700, 300), (1024, 224), (188, 188, 1024, 224)),  # around the point
        ((100, 50), (1024, 224), (0, 0, 1024, 224)),  # moved onto the sensor
        ((1900, 1070), (1024, 224), (896, 856, 1024, 224)),
        ((700, 300), (4000, 3000), WHOLE_SENSOR),  # no larger than the sensor
    ],
)
def test_around_a_point_initialize_searches_an_area_of_the_size_of_the_crop_region(laser_af, centre, size, region):
    assert laser_af.initialize_region(centre, size) == region


def test_around_a_point_the_area_has_the_size_of_the_crop_region_of_the_settings(laser_af):
    """Without a size that is not in the settings yet, as the boxes of the panel have."""
    laser_af.laser_af_properties = LaserAFConfig(width=800, height=400)

    assert laser_af.initialize_region((700, 300)) == (300, 100, 800, 400)


@pytest.mark.parametrize(
    "spot_x, spot_y, found",
    [
        # the area is 1024 x 224 around (960, 540): columns 448 to 1471, rows 428 to 651
        (480.0, 540, True),  # spot detection needs its x window, 20 px, left of the spot
        (430.0, 540, False),
        (1460.0, 540, True),
        (1490.0, 540, False),
        # and its y window, 96 rows, above and below it: of the 224 rows of the area, rows 524 to 556
        (960.0, 528, True),
        (960.0, 516, False),
        (960.0, 552, True),
        (960.0, 564, False),
    ],
)
def test_around_a_point_initialize_finds_a_spot_that_has_its_windows_in_the_area(
    laser_af, initialize_on, spot_x, spot_y, found
):
    """Spot detection is given the area, and refuses a spot closer than its y window to the top or the bottom of the
    frame it is given."""
    sensor = spots_image([(spot_x, 1.0, 5.0)], shape=(1080, 1920), y_px=spot_y)

    succeeded, _ = initialize_on(sensor, centre=(960, 540))

    assert succeeded is found


@pytest.mark.parametrize("spot_y, found", [(250, True), (200, False), (830, True), (880, False)])
def test_initialize_finds_a_spot_that_has_its_y_window_in_the_initialize_crop(initialize_on, spot_y, found):
    """Rows 140 to 939 of the 1920 x 1080 sensor, for the stock 1200 x 800: a spot on rows 236 to 844."""
    sensor = spots_image([(960.0, 1.0, 5.0)], shape=(1080, 1920), y_px=spot_y)

    succeeded, _ = initialize_on(sensor, initialize_crop=(1200, 800))

    assert succeeded is found


@pytest.mark.parametrize(
    "centre, row_outside",
    [
        (None, 100),  # the initialize crop is rows 140 to 939: 40 rows above it
        ((960, 540), 380),  # the area around the point is rows 428 to 651: 48 rows above it
        ((960, 540), 700),  # and 48 rows below it
    ],
)
def test_a_brighter_spot_just_outside_the_area_does_not_hide_the_one_inside(
    laser_af, initialize_on, centre, row_outside
):
    """Spot detection takes the brightest row of the frame it is given, and refuses one near the top or the bottom of
    that frame. So it is given the area and nothing of the rows around it."""
    inside = spots_image([(960.0, 1.0, 5.0)], shape=(1080, 1920), y_px=540) // 2
    outside = spots_image([(700.0, 1.0, 5.0)], shape=(1080, 1920), y_px=row_outside)

    succeeded, _ = initialize_on(np.maximum(inside, outside), initialize_crop=(1200, 800), centre=centre)

    assert succeeded
    assert laser_af.camera.get_region_of_interest() == (448, 428, 1024, 224)  # centred on the spot inside


def test_the_frame_shown_after_a_search_is_the_whole_sensor(laser_af, initialize_on, recorded):
    """Not the part of it that was searched: the display of the whole sensor takes the clicks for the place to
    search, and Initialize leaves the camera on the whole sensor when it finds no spot."""
    shown = recorded(laser_af.image_to_display)

    succeeded, _ = initialize_on(NO_SPOT)

    assert not succeeded
    assert shown[-1].shape == (1080, 1920)


def test_initialize_looks_around_the_point_it_is_given(laser_af, initialize_on):
    """Far from the centre of the sensor, where it looks by itself."""
    sensor = spots_image([(300.0, 1.0, 5.0)], shape=(1080, 1920), y_px=900)

    succeeded, _ = initialize_on(sensor, centre=(350, 890))

    assert succeeded
    # centred on the spot, not on the point
    assert laser_af.camera.get_region_of_interest() == (0, 788, 1024, 224)


def test_initialize_looks_only_around_the_point_it_is_given(initialize_on):
    """Not also where it looks by itself: the point chooses one reflection among those on the sensor."""
    succeeded, _ = initialize_on(SPOT_AT_THE_CENTRE, centre=(350, 880))

    assert not succeeded


def test_initialize_finds_the_spot_in_an_area_that_was_moved_onto_the_sensor(laser_af, initialize_on):
    """A point near the edge of the sensor: the spot is found where it is, not shifted by the part of the area that
    did not fit."""
    sensor = spots_image([(604.0, 1.0, 5.0)], shape=(1080, 1920), y_px=401)

    succeeded, _ = initialize_on(sensor, centre=(100, 400))

    assert succeeded
    assert laser_af.camera.get_region_of_interest() == (88, 288, 1024, 224)


@pytest.mark.parametrize(
    "spot_x, spot_y, region",
    [
        (300.0, 540, (0, 428, 1024, 224)),  # 512 px of crop region do not fit left of the spot
        (1800.0, 540, (896, 428, 1024, 224)),  # nor right of it
        (960.0, 100, (448, 0, 1024, 224)),  # 112 rows do not fit above it
    ],
)
def test_initialize_keeps_the_crop_region_on_the_sensor(laser_af, initialize_on, spot_x, spot_y, region):
    """A camera refuses a region that leaves its sensor, and stays on the one it had."""
    sensor = spots_image([(spot_x, 1.0, 5.0)], shape=(1080, 1920), y_px=spot_y)

    succeeded, saved = initialize_on(sensor, initialize_crop=(1920, 1080))  # search the whole sensor for the spot

    assert succeeded
    assert laser_af.camera.get_region_of_interest() == region
    assert (saved[-1].x_offset, saved[-1].y_offset) == region[:2]


def test_initialize_places_no_crop_region_larger_than_the_sensor(laser_af, initialize_on):
    succeeded, saved = initialize_on(SPOT_AT_THE_CENTRE, width=4000, height=3000)

    assert succeeded
    assert laser_af.camera.get_region_of_interest() == WHOLE_SENSOR
    assert (saved[-1].width, saved[-1].height) == (1920, 1080)


@pytest.mark.parametrize(
    "y_window, height, spot_y, region",
    [
        # spot detection refuses a spot less than 96 rows from the top or the bottom of its frame
        (96, 100, 540, (448, 428, 1024, 224)),
        # the crop region starts on an even row, so this spot is a row below its centre row
        (96, 100, 541, (448, 428, 1024, 224)),
        (20, 100, 540, (448, 490, 1024, 100)),
    ],
)
def test_initialize_places_a_crop_region_tall_enough_for_the_y_window(
    laser_af, initialize_on, y_window, height, spot_y, region
):
    """On a crop region of twice the y window, spot detection accepts a spot on the centre row only: the crop region
    has 16 rows more on each side."""
    sensor = spots_image([(960.0, 1.0, 5.0)], shape=(1080, 1920), y_px=spot_y)

    succeeded, saved = initialize_on(sensor, height=height, y_window=y_window)

    assert succeeded
    assert laser_af.camera.get_region_of_interest() == region
    assert saved[-1].height == region[3]


@pytest.mark.parametrize(
    "spot_y, region",
    [
        (300, (448, 0, 1024, 600)),  # 300 rows fit above the spot
        (800, (448, 520, 1024, 560)),  # 280 rows fit below it
    ],
)
def test_initialize_centres_a_tall_crop_region_on_the_row_of_the_spot(laser_af, initialize_on, spot_y, region):
    """The reference image and the alignment check read the rows around the centre row of the crop region. One of
    1000 rows that is moved onto the 1080 rows of the sensor has the spot far from that row: it is made as tall as
    fits around the spot."""
    sensor = spots_image([(960.0, 1.0, 5.0)], shape=(1080, 1920), y_px=spot_y)

    succeeded, saved = initialize_on(sensor, height=1000)

    assert succeeded
    assert laser_af.camera.get_region_of_interest() == region
    assert saved[-1].height == region[3]


@pytest.mark.parametrize("enabled", [True, False])
def test_a_measurement_leaves_the_callbacks_of_the_camera_as_they_were(laser_af, enabled):
    """It reads its frames itself, with the callbacks off. They were left off, so the live view that was on showed no
    frame any more, with live still on."""
    during = []

    def frame():
        during.append(laser_af.camera.get_callbacks_enabled())
        return SPOT_AT_THE_CENTRE

    laser_af.laser_af_properties = LaserAFConfig(spot_detection_mode=SpotDetectionMode.SINGLE, laser_af_averaging_n=2)
    laser_af.get_new_frame = frame
    laser_af.camera.enable_callbacks(enabled)

    assert laser_af._get_laser_spot_centroid() is not None

    assert during == [False, False]
    assert laser_af.camera.get_callbacks_enabled() is enabled


def test_a_measurement_that_gets_no_frame_leaves_the_callbacks_of_the_camera_as_they_were(laser_af):
    def no_frame():
        raise RuntimeError("the camera gave no frame")

    laser_af.get_new_frame = no_frame
    laser_af.camera.enable_callbacks(True)

    assert laser_af._get_laser_spot_centroid() is None

    assert laser_af.camera.get_callbacks_enabled()


def test_the_reference_of_a_spot_near_the_edge_of_the_sensor_shows_the_spot(laser_af, initialize_on):
    """With a crop region as tall as the sensor nearly is. The alignment check of every autofocus move compares the spot
    with the reference image."""
    sensor = spots_image([(960.0, 1.0, 5.0)], shape=(1080, 1920), y_px=300)
    succeeded, _ = initialize_on(sensor, height=1000)
    assert succeeded

    assert laser_af.set_reference()
    aligned, _ = laser_af._verify_spot_alignment()

    assert laser_af.reference_crop.max() > 0.5
    assert aligned


def test_initialize_whose_calibration_raises_leaves_the_whole_sensor_on(laser_af, initialize_on, recorded, monkeypatch):
    """As when the calibration fails. Its z moves can raise, as a piezo move out of its travel does."""
    monkeypatch.setattr(laser_af, "_calibrate_pixel_to_um", out_of_travel)
    seen = recorded(laser_af.signal_full_sensor_view_changed)

    with pytest.raises(ValueError, match="out of the travel"):
        initialize_on(SPOT_AT_THE_CENTRE)

    assert not laser_af.is_initialized
    assert laser_af.camera.get_region_of_interest() == WHOLE_SENSOR
    assert seen[-1] is True


def test_no_displacement_is_measured_on_the_whole_sensor(laser_af, initialize_on):
    """After an Initialize that failed there is no crop region, and the reference x that is left is on the one that
    was: a spot on the whole sensor is not compared with it."""
    succeeded, _ = initialize_on(NO_SPOT, x_reference=100.0, pixel_to_um=0.2)
    assert not succeeded
    frames_read = []

    def spot_10_px_from_the_reference():
        frames_read.append(1)
        return spots_image([(110.0, 1.0, 5.0)], shape=(1080, 1920), y_px=540)

    laser_af.get_new_frame = spot_10_px_from_the_reference

    assert np.isnan(laser_af.measure_displacement())
    assert frames_read == []


def test_initialize_whose_calibration_fails_is_not_initialized_and_saves_nothing(laser_af, initialize_on, monkeypatch):
    """The crop region is on the camera by then, but nothing can be measured on it without the calibration, and the
    profile keeps what the last Initialize that succeeded saved."""
    monkeypatch.setattr(laser_af, "_calibrate_pixel_to_um", lambda: False)

    succeeded, saved = initialize_on(SPOT_AT_THE_CENTRE)

    assert not succeeded
    assert not laser_af.is_initialized
    assert saved == []
    # like an Initialize that finds no spot, it leaves the camera on the whole sensor
    assert laser_af.camera.get_region_of_interest() == WHOLE_SENSOR


def test_initialize_that_finds_no_spot_is_not_initialized_and_shows_the_full_sensor(laser_af, initialize_on, recorded):
    """Also for a controller that an earlier Initialize left initialized."""
    laser_af.is_initialized = True
    seen = recorded(laser_af.signal_full_sensor_view_changed)

    succeeded, saved = initialize_on(NO_SPOT)

    assert not succeeded
    assert not laser_af.is_initialized
    assert saved == []
    # the camera is left on the whole sensor, where the search looked, and the view says so
    assert laser_af.camera.get_region_of_interest() == WHOLE_SENSOR
    assert seen[-1:] == [True]


@pytest.fixture
def on_the_crop_region(laser_af, recorded, monkeypatch):
    """The controller set up on a crop region away from the sensor corner, reference 512 px into the crop region."""
    monkeypatch.setattr(laser_af._config_repo, "save_laser_af_config", lambda *args: None)
    laser_af.initialize_manual(
        SETTINGS.model_copy(
            update=dict(
                x_reference=800 + 512.0,
                pixel_to_um=0.2,
                has_reference=True,
                spot_detection_mode=SpotDetectionMode.SINGLE,
                laser_af_averaging_n=1,
            )
        )
    )
    # initialize_manual drops a reference that has no image; these tests only need its x
    laser_af.laser_af_properties = laser_af.laser_af_properties.model_copy(update={"has_reference": True})
    laser_af.get_new_frame = lambda: spots_image([(SPOT_X_PX, 1.0, 5.0)])
    return laser_af, recorded(laser_af.signal_full_sensor_view_changed)


def test_full_sensor_view_streams_the_whole_sensor_then_the_crop_region_again(on_the_crop_region):
    laser_af, seen = on_the_crop_region

    laser_af.set_full_sensor_view(True)
    assert laser_af.camera.get_region_of_interest() == WHOLE_SENSOR

    laser_af.set_full_sensor_view(False)
    assert laser_af.camera.get_region_of_interest() == CROP_REGION
    assert seen == [True, False]


def test_measuring_returns_to_the_crop_region_first(on_the_crop_region):
    """x_reference is relative to the crop region, so a measurement taken on the full sensor would be nonsense."""
    laser_af, seen = on_the_crop_region
    laser_af.set_full_sensor_view(True)

    assert laser_af.measure_displacement() == pytest.approx(2.0, abs=0.05)
    assert laser_af.camera.get_region_of_interest() == CROP_REGION
    assert seen == [True, False]


def test_setting_the_reference_returns_to_the_crop_region_first(on_the_crop_region):
    laser_af, seen = on_the_crop_region
    laser_af.set_full_sensor_view(True)

    assert laser_af.set_reference()
    assert laser_af.camera.get_region_of_interest() == CROP_REGION
    assert seen == [True, False]


def test_capturing_an_image_returns_to_the_crop_region_first(on_the_crop_region, monkeypatch):
    """An acquisition in characterization mode saves these images, of the crop region."""
    laser_af, seen = on_the_crop_region
    monkeypatch.setattr(laser_af.camera, "send_trigger", lambda *args: None)
    monkeypatch.setattr(laser_af.camera, "read_frame", lambda: spots_image([(SPOT_X_PX, 1.0, 5.0)]))
    laser_af.set_full_sensor_view(True)

    assert laser_af.get_image() is not None
    assert laser_af.camera.get_region_of_interest() == CROP_REGION
    assert seen == [True, False]


def test_the_view_stays_on_the_whole_sensor_while_there_is_no_crop_region_to_return_to(
    laser_af, initialize_on, recorded
):
    """After an Initialize that failed, the camera is on the whole sensor. Asking for the crop region changes
    nothing, and says so, so that the box of the panel stays ticked."""
    initialize_on(NO_SPOT)
    seen = recorded(laser_af.signal_full_sensor_view_changed)

    laser_af.set_full_sensor_view(False)

    assert laser_af.camera.get_region_of_interest() == WHOLE_SENSOR
    assert seen == [True]


def test_loading_saved_settings_writes_nothing_to_the_profile(laser_af, monkeypatch):
    """A profile is written when settings are saved, not when it is read at start or on a change of objective."""
    written = []
    monkeypatch.setattr(laser_af._config_repo, "save_laser_af_config", lambda *args: written.append(args))
    monkeypatch.setattr(laser_af._config_repo, "get_laser_af_config", lambda *args, **kwargs: SETTINGS)

    laser_af.on_settings_changed()

    assert laser_af.is_initialized
    assert laser_af.camera.get_region_of_interest() == CROP_REGION
    assert written == []


def test_an_objective_without_saved_settings_starts_from_the_defaults(on_the_crop_region, recorded, monkeypatch):
    """Not from the settings of the objective that was left: its crop region, its reference and its calibration are not
    this objective's. The camera goes to the whole sensor, as there is no crop region."""
    laser_af, seen = on_the_crop_region
    laser_af.laser_af_properties = laser_af.laser_af_properties.model_copy(update={"laser_af_range": 55.0})
    laser_af.reference_crop = spots_image([(SPOT_X_PX, 1.0, 5.0)])
    monkeypatch.setattr(laser_af._config_repo, "get_laser_af_config", lambda *args, **kwargs: None)
    references = recorded(laser_af.signal_reference_changed)

    laser_af.on_settings_changed()

    assert not laser_af.is_initialized
    assert laser_af.laser_af_properties.model_dump() == LaserAFConfig().model_dump()
    assert laser_af.reference_crop is None
    assert references == [False]
    assert laser_af.camera.get_region_of_interest() == WHOLE_SENSOR
    assert seen == [True]


def test_an_objective_without_saved_settings_is_announced_when_the_whole_sensor_was_on_already(
    on_the_crop_region, monkeypatch
):
    """The crop region that the view's listeners outline was the crop region of the objective that was left."""
    laser_af, seen = on_the_crop_region
    laser_af.set_full_sensor_view(True)
    monkeypatch.setattr(laser_af._config_repo, "get_laser_af_config", lambda *args, **kwargs: None)

    laser_af.on_settings_changed()

    assert not laser_af.is_initialized
    assert seen == [True, True]


def test_initialize_announces_the_view_again_when_it_was_on_the_whole_sensor_already(on_the_crop_region):
    """The crop region that its listeners outline is no longer the crop region of an initialized controller."""
    laser_af, seen = on_the_crop_region
    laser_af.set_full_sensor_view(True)
    laser_af.get_new_frame = lambda: NO_SPOT

    assert not laser_af.initialize_auto()

    assert not laser_af.is_initialized
    assert seen == [True, True]


def test_initializing_leaves_the_full_sensor_view(on_the_crop_region):
    laser_af, seen = on_the_crop_region
    laser_af.set_full_sensor_view(True)

    laser_af.initialize_manual(SETTINGS)
    assert laser_af.camera.get_region_of_interest() == CROP_REGION
    assert seen == [True, False]


def test_initialize_finds_the_spot_of_a_controller_that_has_a_reference(initialize_on):
    """The reference x is on the crop region of the last Initialize, and the search is on the whole sensor: a spot is
    not held against that reference."""
    succeeded, _ = initialize_on(SPOT_AT_THE_CENTRE, x_reference=100.0, has_reference=True)

    assert succeeded


def test_initialize_that_finds_no_spot_tells_its_listeners_that_the_reference_is_gone(
    laser_af, initialize_on, recorded
):
    """Initialize clears the reference before it looks for the spot, so it says so before it can fail."""
    changes = recorded(laser_af.signal_reference_changed)

    succeeded, _ = initialize_on(NO_SPOT, x_reference=100.0, has_reference=True)

    assert not succeeded
    assert not laser_af.laser_af_properties.has_reference
    assert changes == [False]
