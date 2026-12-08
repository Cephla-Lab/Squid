"""Laser AF must use the saved Min Peak Width / Distance / Prominence, and the machine config's crop sizes."""

import numpy as np
import pytest

import control._def
import control.microscope
import tests.control.test_stubs as ts
from control._def import SpotDetectionMode
from control.models import LaserAFConfig

SPOT_X_PX = 522.0  # 10 px right of the reference (512) = 2 um at 0.2 um/px


def spots_image(spots, shape=(256, 1024), y_px=128):
    """spots: (x_px, amplitude, sigma_x_px) for each spot on one row, like the AF laser's reflections."""
    x = np.arange(shape[1])
    profile = sum(amplitude * np.exp(-((x - x_px) ** 2) / (2 * sigma_px**2)) for x_px, amplitude, sigma_px in spots)
    gy = np.exp(-((np.arange(shape[0]) - y_px) ** 2) / (2 * 5.0**2))
    return np.round(255 * np.outer(gy, profile) / profile.max()).astype(np.uint8)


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


def test_initialize_takes_the_crop_sizes_from_the_machine_config(laser_af, monkeypatch):
    """For an objective that has no settings yet: the .ini gives the defaults, of the crop region and of the search
    area."""
    monkeypatch.setattr(control._def, "LASER_AF_CROP_WIDTH", 1024)
    # tall enough for spot detection's y window (96 rows either side of the spot), and not the stock 256
    monkeypatch.setattr(control._def, "LASER_AF_CROP_HEIGHT", 224)
    monkeypatch.setattr(control._def, "LASER_AF_INITIALIZE_CROP_WIDTH", 2800)
    monkeypatch.setattr(control._def, "LASER_AF_INITIALIZE_CROP_HEIGHT", 1800)
    # keep the simulated calibration out of the checkout's user profile
    monkeypatch.setattr(laser_af._config_repo, "save_laser_af_config", lambda *args: None)
    laser_af.laser_af_properties = LaserAFConfig(spot_detection_mode=SpotDetectionMode.SINGLE, laser_af_averaging_n=1)
    # outside the stock search area (1200 x 800 around the sensor centre), inside the .ini one
    sensor = spots_image([(604.0, 1.0, 5.0)], shape=(2064, 3088), y_px=401)
    laser_af.get_new_frame = lambda: roi_frame(laser_af.camera, sensor)

    assert laser_af.initialize_auto()
    assert laser_af.camera.get_region_of_interest() == (88, 288, 1024, 224)


@pytest.fixture
def initialize_on(laser_af, monkeypatch):
    """Run Initialize on an image of the whole sensor. Returns whether it succeeded and what it saved to the profile."""

    def initialize(sensor, initialize_crop=None, resolution=None, **settings):
        monkeypatch.setattr(control._def, "LASER_AF_CROP_WIDTH", 1024)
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
        return laser_af.initialize_auto(), saved

    return initialize


def test_initialize_searches_the_sensor_the_camera_reports(laser_af, initialize_on):
    """The spot sits beyond the 3088 x 2064 that used to be hard-coded, on a camera reporting 4000 x 3000."""
    sensor = spots_image([(3500.0, 1.0, 5.0)], shape=(3000, 4000), y_px=1500)

    succeeded, _ = initialize_on(sensor, initialize_crop=(4000, 3000), resolution=(4000, 3000))

    assert succeeded
    # the crop region centred on the spot would end 12 px past the sensor: it is moved in
    assert laser_af.camera.get_region_of_interest() == (2976, 1388, 1024, 224)


def test_initialize_finds_the_spot_when_the_initialize_crop_exceeds_the_sensor(laser_af, initialize_on):
    """The 2800 x 1800 search crop is clamped to the 1920 x 1080 simulated sensor; the spot must map back
    to its true sensor position, not be shifted by half the missing crop."""
    sensor = spots_image([(604.0, 1.0, 5.0)], shape=(1080, 1920), y_px=401)

    succeeded, _ = initialize_on(sensor, initialize_crop=(2800, 1800))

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
    sensor = spots_image([(960.0, 1.0, 5.0)], shape=(1080, 1920), y_px=540)

    succeeded, saved = initialize_on(sensor, width=4000, height=3000)

    assert succeeded
    assert laser_af.camera.get_region_of_interest() == (0, 0, 1920, 1080)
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


def test_initialize_whose_calibration_raises_leaves_the_whole_sensor_on(laser_af, initialize_on, monkeypatch):
    """As when the calibration fails. Its z moves can raise, as a piezo move out of its travel does."""

    def out_of_travel():
        raise ValueError("the move is out of the travel")

    monkeypatch.setattr(laser_af, "_calibrate_pixel_to_um", out_of_travel)
    sensor = spots_image([(960.0, 1.0, 5.0)], shape=(1080, 1920), y_px=540)
    seen = []
    laser_af.signal_full_sensor_view_changed.connect(seen.append)
    try:
        with pytest.raises(ValueError, match="out of the travel"):
            initialize_on(sensor)
    finally:
        laser_af.signal_full_sensor_view_changed.disconnect(seen.append)

    assert not laser_af.is_initialized
    assert laser_af.camera.get_region_of_interest() == (0, 0, 1920, 1080)
    assert seen[-1] is True


def test_no_displacement_is_measured_on_the_whole_sensor(laser_af, initialize_on):
    """After an Initialize that failed there is no crop region, and the reference x that is left is on the one that
    was: a spot on the whole sensor is not compared with it."""
    succeeded, _ = initialize_on(np.zeros((1080, 1920), dtype=np.uint8), x_reference=100.0, pixel_to_um=0.2)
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
    sensor = spots_image([(960.0, 1.0, 5.0)], shape=(1080, 1920), y_px=540)

    succeeded, saved = initialize_on(sensor)

    assert not succeeded
    assert not laser_af.is_initialized
    assert saved == []
    # like an Initialize that finds no spot, it leaves the camera on the whole sensor
    assert laser_af.camera.get_region_of_interest() == (0, 0, 1920, 1080)


def test_initialize_that_finds_no_spot_is_not_initialized_and_shows_the_full_sensor(laser_af, initialize_on):
    """Also for a controller that an earlier Initialize left initialized."""
    laser_af.is_initialized = True
    seen = []
    laser_af.signal_full_sensor_view_changed.connect(seen.append)
    try:
        succeeded, saved = initialize_on(np.zeros((1080, 1920), dtype=np.uint8))
    finally:
        laser_af.signal_full_sensor_view_changed.disconnect(seen.append)

    assert not succeeded
    assert not laser_af.is_initialized
    assert saved == []
    # the camera is left on the whole sensor, where the search looked, and the view says so
    assert laser_af.camera.get_region_of_interest() == (0, 0, 1920, 1080)
    assert seen[-1:] == [True]
    laser_af.set_full_sensor_view(False)


CROP_REGION = dict(x_offset=800, y_offset=900, width=1536, height=256)


@pytest.fixture
def on_the_crop_region(laser_af, monkeypatch):
    """The controller set up on a crop region away from the sensor corner, reference 512 px into the crop region."""
    monkeypatch.setattr(laser_af._config_repo, "save_laser_af_config", lambda *args: None)
    laser_af.initialize_manual(
        LaserAFConfig(
            **CROP_REGION,
            x_reference=800 + 512.0,
            pixel_to_um=0.2,
            has_reference=True,
            spot_detection_mode=SpotDetectionMode.SINGLE,
            laser_af_averaging_n=1,
        )
    )
    # initialize_manual drops a reference that has no image; these tests only need its x
    laser_af.laser_af_properties = laser_af.laser_af_properties.model_copy(update={"has_reference": True})
    laser_af.get_new_frame = lambda: spots_image([(SPOT_X_PX, 1.0, 5.0)])
    seen = []
    laser_af.signal_full_sensor_view_changed.connect(seen.append)
    yield laser_af, seen
    laser_af.signal_full_sensor_view_changed.disconnect(seen.append)


def test_full_sensor_view_streams_the_whole_sensor_then_the_crop_region_again(on_the_crop_region):
    laser_af, seen = on_the_crop_region

    laser_af.set_full_sensor_view(True)
    assert laser_af.camera.get_region_of_interest() == (0, 0, 1920, 1080)  # the simulated focus camera

    laser_af.set_full_sensor_view(False)
    assert laser_af.camera.get_region_of_interest() == (800, 900, 1536, 256)
    assert seen == [True, False]


def test_measuring_returns_to_the_crop_region_first(on_the_crop_region):
    """x_reference is relative to the crop region, so a measurement taken on the full sensor would be nonsense."""
    laser_af, seen = on_the_crop_region
    laser_af.set_full_sensor_view(True)

    assert laser_af.measure_displacement() == pytest.approx(2.0, abs=0.05)
    assert laser_af.camera.get_region_of_interest() == (800, 900, 1536, 256)
    assert seen == [True, False]


def test_setting_the_reference_returns_to_the_crop_region_first(on_the_crop_region):
    laser_af, seen = on_the_crop_region
    laser_af.set_full_sensor_view(True)

    assert laser_af.set_reference()
    assert laser_af.camera.get_region_of_interest() == (800, 900, 1536, 256)
    assert seen == [True, False]


def test_capturing_an_image_returns_to_the_crop_region_first(on_the_crop_region, monkeypatch):
    """An acquisition in characterization mode saves these images, of the crop region."""
    laser_af, seen = on_the_crop_region
    monkeypatch.setattr(laser_af.camera, "send_trigger", lambda *args: None)
    monkeypatch.setattr(laser_af.camera, "read_frame", lambda: spots_image([(SPOT_X_PX, 1.0, 5.0)]))
    laser_af.set_full_sensor_view(True)

    assert laser_af.get_image() is not None
    assert laser_af.camera.get_region_of_interest() == (800, 900, 1536, 256)
    assert seen == [True, False]


def test_the_view_stays_on_the_whole_sensor_while_there_is_no_crop_region_to_return_to(laser_af, initialize_on):
    """After an Initialize that failed, the camera is on the whole sensor. Asking for the crop region changes
    nothing, and says so, so that the box of the panel stays ticked."""
    initialize_on(np.zeros((1080, 1920), dtype=np.uint8))
    seen = []
    laser_af.signal_full_sensor_view_changed.connect(seen.append)
    try:
        laser_af.set_full_sensor_view(False)
    finally:
        laser_af.signal_full_sensor_view_changed.disconnect(seen.append)

    assert laser_af.camera.get_region_of_interest() == (0, 0, 1920, 1080)
    assert seen == [True]


def test_loading_saved_settings_writes_nothing_to_the_profile(laser_af, monkeypatch):
    """A profile is written when settings are saved, not when it is read at start or on a change of objective."""
    written = []
    monkeypatch.setattr(laser_af._config_repo, "save_laser_af_config", lambda *args: written.append(args))
    saved_settings = LaserAFConfig(**CROP_REGION)
    monkeypatch.setattr(laser_af._config_repo, "get_laser_af_config", lambda *args, **kwargs: saved_settings)

    laser_af.on_settings_changed()

    assert laser_af.is_initialized
    assert laser_af.camera.get_region_of_interest() == (800, 900, 1536, 256)
    assert written == []


def test_an_objective_without_saved_settings_starts_from_the_defaults(on_the_crop_region, monkeypatch):
    """Not from the settings of the objective that was left: its crop region, its reference and its calibration are not
    this objective's. The camera goes to the whole sensor, as there is no crop region."""
    laser_af, seen = on_the_crop_region
    laser_af.laser_af_properties = laser_af.laser_af_properties.model_copy(update={"laser_af_range": 55.0})
    laser_af.reference_crop = spots_image([(SPOT_X_PX, 1.0, 5.0)])
    monkeypatch.setattr(laser_af._config_repo, "get_laser_af_config", lambda *args, **kwargs: None)
    references = []
    laser_af.signal_reference_changed.connect(references.append)
    try:
        laser_af.on_settings_changed()
    finally:
        laser_af.signal_reference_changed.disconnect(references.append)

    assert not laser_af.is_initialized
    assert laser_af.laser_af_properties.model_dump() == LaserAFConfig().model_dump()
    assert laser_af.reference_crop is None
    assert references == [False]
    assert laser_af.camera.get_region_of_interest() == (0, 0, 1920, 1080)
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
    laser_af.get_new_frame = lambda: np.zeros((1080, 1920), dtype=np.uint8)

    assert not laser_af.initialize_auto()

    assert not laser_af.is_initialized
    assert seen == [True, True]


def test_initializing_leaves_the_full_sensor_view(on_the_crop_region):
    laser_af, seen = on_the_crop_region
    laser_af.set_full_sensor_view(True)

    laser_af.initialize_manual(LaserAFConfig(**CROP_REGION))
    assert laser_af.camera.get_region_of_interest() == (800, 900, 1536, 256)
    assert seen == [True, False]


def test_initialize_finds_the_spot_of_a_controller_that_has_a_reference(initialize_on):
    """The reference x is on the crop region of the last Initialize, and the search is on the whole sensor: a spot is
    not held against that reference."""
    sensor = spots_image([(960.0, 1.0, 5.0)], shape=(1080, 1920), y_px=540)

    succeeded, _ = initialize_on(sensor, x_reference=100.0, has_reference=True)

    assert succeeded


def test_initialize_that_finds_no_spot_tells_its_listeners_that_the_reference_is_gone(laser_af, initialize_on):
    """Initialize clears the reference before it looks for the spot, so it says so before it can fail."""
    changes = []
    laser_af.signal_reference_changed.connect(changes.append)
    try:
        succeeded, _ = initialize_on(np.zeros((1080, 1920), dtype=np.uint8), x_reference=100.0, has_reference=True)
    finally:
        laser_af.signal_reference_changed.disconnect(changes.append)
        laser_af.set_full_sensor_view(False)

    assert not succeeded
    assert not laser_af.laser_af_properties.has_reference
    assert changes == [False]
