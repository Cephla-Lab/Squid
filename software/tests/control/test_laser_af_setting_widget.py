"""LaserAutofocusSettingWidget: the full-sensor live view, the size of the crop region, the area that Initialize
searches, and the Apply button after Initialize."""

import pytest

from control.models import LaserAFConfig
from tests.control.laser_af_fixtures import (  # noqa: F401  (scope, controller and settings_panel are fixtures)
    CROP_REGION,
    NO_SPOT,
    SETTINGS,
    SPOT_AT_THE_CENTRE,
    WHOLE_SENSOR,
    controller,
    out_of_travel,
    roi_frame,
    scope,
    settings_panel,
    spots_image,
)


@pytest.fixture
def rig(settings_panel, controller):
    """The settings panel and its controller."""
    return settings_panel, controller


def test_failed_initialize_leaves_the_apply_button_disabled(rig, monkeypatch):
    """Apply-without-re-initialization only makes sense once Initialize has succeeded."""
    widget, controller = rig
    monkeypatch.setattr(controller, "initialize_auto", lambda centre=None: False)

    widget.initialize_button.click()

    assert not controller.is_initialized
    assert not widget.update_threshold_button.isEnabled()


def test_initialize_that_raises_leaves_the_apply_button_disabled(rig, monkeypatch):
    """Its calibration can raise, as on a piezo move out of its travel. The controller is left uninitialized, and
    the panel must not offer to save settings on top of the calibration of the Initialize before."""
    widget, controller = rig
    controller.initialize_manual(SETTINGS)
    widget.update_values()
    assert widget.update_threshold_button.isEnabled()
    told = []
    widget.signal_apply_settings.connect(lambda: told.append(controller.is_initialized))

    monkeypatch.setattr(controller, "initialize_auto", out_of_travel)

    with pytest.raises(ValueError, match="out of the travel"):
        widget.apply_and_initialize()

    assert not controller.is_initialized
    assert not widget.update_threshold_button.isEnabled()
    assert told == [False]


def test_full_sensor_checkbox_drives_the_camera(rig):
    widget, controller = rig
    controller.initialize_manual(SETTINGS)

    widget.full_sensor_checkbox.setChecked(True)
    assert controller.camera.get_region_of_interest() == WHOLE_SENSOR

    widget.full_sensor_checkbox.setChecked(False)
    assert controller.camera.get_region_of_interest() == CROP_REGION


def test_ticking_show_full_sensor_shows_the_whole_sensor_live(rig):
    """The frame on screen is replaced only by the next one from the camera. With live off, the last frame stayed on
    screen, under the outline that is drawn for a frame of the whole sensor."""
    widget, controller = rig
    controller.initialize_manual(SETTINGS)
    assert not controller.liveController.is_live

    widget.full_sensor_checkbox.click()

    assert controller.camera.get_region_of_interest() == WHOLE_SENSOR
    assert controller.liveController.is_live
    assert widget.btn_live.isChecked()
    assert widget.btn_live.text() == "Stop Live"


def test_unticking_show_full_sensor_leaves_live_on(rig):
    widget, controller = rig
    controller.initialize_manual(SETTINGS)
    widget.full_sensor_checkbox.click()

    widget.full_sensor_checkbox.click()

    assert controller.camera.get_region_of_interest() == CROP_REGION
    assert controller.liveController.is_live
    assert widget.btn_live.isChecked()


def test_a_full_sensor_view_that_the_controller_turns_on_starts_no_live(rig):
    """As after an Initialize that fails: the camera is left on the whole sensor, and the laser stays off."""
    widget, controller = rig
    controller.initialize_manual(SETTINGS)

    controller.set_full_sensor_view(True)

    assert widget.full_sensor_checkbox.isChecked()
    assert not controller.liveController.is_live
    assert not widget.btn_live.isChecked()


def test_stopping_live_leaves_the_full_sensor_view(rig):
    widget, controller = rig
    controller.initialize_manual(SETTINGS)
    widget.full_sensor_checkbox.setChecked(True)

    widget.stop_live()

    assert not widget.full_sensor_checkbox.isChecked()
    assert controller.camera.get_region_of_interest() == CROP_REGION


def test_checkbox_follows_the_controller(rig):
    """Measurements and initialization put the crop region back on their own; the box must show that."""
    widget, controller = rig
    controller.initialize_manual(SETTINGS)
    widget.full_sensor_checkbox.setChecked(True)

    controller.initialize_manual(SETTINGS)

    assert not widget.full_sensor_checkbox.isChecked()


def test_box_stays_ticked_while_the_controller_has_no_crop_region_to_return_to(rig):
    """After an Initialize that failed, the camera is on the whole sensor and stays there."""
    widget, controller = rig
    controller.is_initialized = False
    widget.full_sensor_checkbox.setChecked(True)

    widget.full_sensor_checkbox.setChecked(False)

    assert widget.full_sensor_checkbox.isChecked()
    assert controller.camera.get_region_of_interest() == WHOLE_SENSOR


def test_the_panel_shows_the_crop_size_of_the_settings(rig):
    widget, controller = rig
    controller.laser_af_properties = controller.laser_af_properties.model_copy(update={"width": 1024, "height": 224})

    widget.update_values()

    assert (widget.spinboxes["width"].value(), widget.spinboxes["height"].value()) == (1024, 224)


def test_the_panel_shows_the_defaults_for_an_objective_without_saved_settings(rig, monkeypatch):
    """As the GUI does on a change of objective: the controller takes the settings of the new one, then the panel."""
    widget, controller = rig
    controller.initialize_manual(SETTINGS.model_copy(update={"width": 800, "height": 400, "laser_af_range": 55.0}))
    widget.update_values()
    assert (widget.spinboxes["width"].value(), widget.spinboxes["laser_af_range"].value()) == (800, 55.0)
    monkeypatch.setattr(controller._config_repo, "get_laser_af_config", lambda *args, **kwargs: None)

    controller.on_settings_changed()
    widget.update_values()

    defaults = LaserAFConfig()
    assert widget.spinboxes["width"].value() == defaults.width
    assert widget.spinboxes["height"].value() == defaults.height
    assert widget.spinboxes["laser_af_range"].value() == defaults.laser_af_range
    assert not widget.update_threshold_button.isEnabled()
    assert widget.full_sensor_checkbox.isChecked()  # the camera has no crop region: it is on the whole sensor


def test_the_live_view_goes_on_after_an_initialize(rig):
    """Initialize reads its frames itself, with the callbacks of the camera off. Left off, live stayed on and showed
    nothing new: Show full sensor then changed the region of a view that stood still."""
    widget, controller = rig
    controller.get_new_frame = lambda: roi_frame(controller.camera, SPOT_AT_THE_CENTRE)
    widget.btn_live.click()
    assert controller.liveController.is_live and controller.camera.get_callbacks_enabled()

    widget.initialize_button.click()

    assert controller.is_initialized
    assert controller.liveController.is_live
    assert controller.camera.get_callbacks_enabled()


def test_initialize_places_a_crop_region_of_the_size_in_the_panel(rig):
    widget, controller = rig
    controller.get_new_frame = lambda: roi_frame(controller.camera, SPOT_AT_THE_CENTRE)
    widget.spinboxes["width"].setValue(1024)
    widget.spinboxes["height"].setValue(224)

    widget.initialize_button.click()

    assert controller.is_initialized
    assert controller.camera.get_region_of_interest() == (448, 428, 1024, 224)


@pytest.mark.parametrize(
    "entered, placed",
    [
        ((1001, 100), (1000, 224)),  # a width the camera takes, and a height with room for the y window (96)
        ((4000, 3000), (1920, 1080)),  # the sensor of the simulated focus camera
    ],
)
def test_the_panel_shows_the_crop_size_that_initialize_placed(rig, entered, placed):
    """Initialize fits the crop region to the sensor and to spot detection."""
    widget, controller = rig
    controller.get_new_frame = lambda: roi_frame(controller.camera, SPOT_AT_THE_CENTRE)
    widget.spinboxes["width"].setValue(entered[0])
    widget.spinboxes["height"].setValue(entered[1])

    widget.initialize_button.click()

    assert controller.camera.get_region_of_interest()[2:] == placed
    assert (widget.spinboxes["width"].value(), widget.spinboxes["height"].value()) == placed


# Settings with a crop region that lies on the 1920 x 1080 sensor of the simulated focus camera. Its centre is
# (712, 812).
SETTINGS_ON_THE_SENSOR = LaserAFConfig(x_offset=200, y_offset=700, width=1024, height=224)
# one spot far from the centre of the sensor, where Initialize looks by itself
SPOT_IN_A_CORNER = spots_image([(300.0, 1.0, 5.0)], shape=(1080, 1920), y_px=900)


@pytest.fixture
def selecting(rig):
    """The panel with the initialize region being selected, as the main window uses it: the areas it is told to
    draw (None: none)."""
    widget, controller = rig
    areas = []
    widget.signal_initialize_region.connect(areas.append)

    def select(crop_region_before=None, size=(1024, 224)):
        if crop_region_before is not None:
            controller.initialize_manual(crop_region_before)
            widget.update_values()
        widget.spinboxes["width"].setValue(size[0])
        widget.spinboxes["height"].setValue(size[1])
        widget.select_region_checkbox.setChecked(True)
        return widget, controller, areas

    return select


def test_selecting_the_initialize_region_shows_the_whole_sensor_live(selecting):
    widget, controller, _ = selecting(crop_region_before=SETTINGS_ON_THE_SENSOR)

    assert controller.camera.get_region_of_interest() == WHOLE_SENSOR
    assert widget.full_sensor_checkbox.isChecked()
    assert controller.liveController.is_live
    assert widget.btn_live.isChecked() and widget.btn_live.text() == "Stop Live"


@pytest.mark.parametrize("crop_region_before", [None, SETTINGS_ON_THE_SENSOR])
def test_before_a_click_the_area_shown_is_the_one_that_initialize_searches_by_itself(selecting, crop_region_before):
    """The initialize crop of the settings, the stock 1200 x 800 here, around the centre of the sensor: wherever a
    crop region is, and whatever the size in the boxes."""
    _, _, areas = selecting(crop_region_before=crop_region_before)

    assert areas[-1] == (360, 140, 1200, 800)


def test_a_click_on_the_frame_moves_the_area_there(selecting):
    widget, _, areas = selecting()

    widget.set_initialize_region_centre(700.0, 300.0)

    assert areas[-1] == (188, 188, 1024, 224)


def test_the_area_follows_the_crop_size_in_the_boxes(selecting):
    widget, _, areas = selecting()
    widget.set_initialize_region_centre(700.0, 300.0)

    widget.spinboxes["width"].setValue(800)
    assert areas[-1] == (300, 188, 800, 224)

    widget.spinboxes["height"].setValue(400)
    assert areas[-1] == (300, 100, 800, 400)


def test_a_click_does_nothing_unless_the_region_is_being_selected(rig):
    widget, controller = rig
    areas = []
    widget.signal_initialize_region.connect(areas.append)
    controller.get_new_frame = lambda: roi_frame(controller.camera, SPOT_IN_A_CORNER)

    widget.set_initialize_region_centre(350.0, 880.0)
    widget.initialize_button.click()

    assert areas == []
    assert not controller.is_initialized  # it looked around the centre of the sensor


def test_initialize_searches_the_area_that_was_selected(selecting):
    widget, controller, _ = selecting()
    controller.get_new_frame = lambda: roi_frame(controller.camera, SPOT_IN_A_CORNER)
    widget.set_initialize_region_centre(350.0, 880.0)

    widget.initialize_button.click()

    assert controller.is_initialized
    assert controller.camera.get_region_of_interest() == (0, 788, 1024, 224)  # around the spot, at (300, 900)


def test_the_selection_ends_when_initialize_has_placed_the_crop_region(selecting):
    widget, controller, areas = selecting()
    controller.get_new_frame = lambda: roi_frame(controller.camera, SPOT_IN_A_CORNER)
    widget.set_initialize_region_centre(350.0, 880.0)

    widget.initialize_button.click()

    assert not widget.select_region_checkbox.isChecked()
    assert areas[-1] is None


def test_the_selection_stays_after_an_initialize_that_finds_no_spot(selecting):
    """The camera is left on the whole sensor, with the area where it was: it can be moved and tried again."""
    widget, controller, areas = selecting()
    controller.get_new_frame = lambda: NO_SPOT
    widget.set_initialize_region_centre(350.0, 880.0)

    widget.initialize_button.click()

    assert not controller.is_initialized
    assert widget.select_region_checkbox.isChecked()
    assert areas[-1] == (0, 768, 1024, 224)


def test_unticking_the_option_forgets_the_point(selecting):
    widget, _, areas = selecting()
    widget.set_initialize_region_centre(700.0, 300.0)

    widget.select_region_checkbox.setChecked(False)
    assert areas[-1] is None

    widget.select_region_checkbox.setChecked(True)
    assert areas[-1] == (360, 140, 1200, 800)


def test_leaving_the_full_sensor_view_ends_the_selection(selecting):
    """A click on a frame of the crop region would not be a point of the sensor."""
    widget, controller, areas = selecting(crop_region_before=SETTINGS_ON_THE_SENSOR)

    widget.full_sensor_checkbox.setChecked(False)

    assert controller.camera.get_region_of_interest() == (200, 700, 1024, 224)
    assert not widget.select_region_checkbox.isChecked()
    assert areas[-1] is None


def test_a_change_of_objective_ends_the_selection(selecting, monkeypatch):
    widget, controller, areas = selecting()
    widget.set_initialize_region_centre(700.0, 300.0)
    monkeypatch.setattr(controller._config_repo, "get_laser_af_config", lambda *args, **kwargs: None)

    controller.on_settings_changed()
    widget.update_values()

    assert not widget.select_region_checkbox.isChecked()
    assert areas[-1] is None
