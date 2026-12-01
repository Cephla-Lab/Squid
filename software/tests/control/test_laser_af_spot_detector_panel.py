"""The spot detector of laser AF in the settings panel: which one, and the settings of the one that is chosen."""

from unittest.mock import MagicMock

import numpy as np
import pytest

import control.widgets
from control._def import SpotDetectionMode, SpotDetector
from control.models import LaserAFConfig
from control.widgets import LaserAutofocusSettingWidget

SETTINGS = {
    SpotDetector.LINE_PROFILE: {
        "y_window",
        "x_window",
        "min_peak_width",
        "min_peak_distance",
        "min_peak_prominence",
        "spot_spacing",
        "filter_sigma",
    },
    SpotDetector.CONNECTED_COMPONENTS: {
        "cc_threshold",
        "cc_min_area",
        "cc_max_area",
        "cc_row_tolerance",
        "cc_max_aspect_ratio",
        "cc_filter_sigma",
    },
}


@pytest.fixture
def make_panel(qtbot):
    """A panel on a controller that holds the settings it is given; the controller is panel.laserAutofocusController."""

    def make(**settings):
        controller = MagicMock()
        controller.laser_af_properties = LaserAFConfig(**settings)

        def set_laser_af_properties(updates):
            controller.laser_af_properties = controller.laser_af_properties.model_copy(update=updates)

        controller.set_laser_af_properties.side_effect = set_laser_af_properties
        panel = LaserAutofocusSettingWidget(MagicMock(), MagicMock(), controller)
        qtbot.addWidget(panel)
        return panel

    return make


def shown_detector_settings(panel):
    """The settings of a detector that the panel shows: those of one detector, and none of the other."""
    return {name for names in SETTINGS.values() for name in names if not panel.spinboxes[name].parent().isHidden()}


def choose(panel, detector):
    panel.spot_detector_combo.setCurrentIndex(panel.spot_detector_combo.findData(detector))


def test_panel_offers_both_detectors_and_shows_the_one_of_the_profile(make_panel):
    panel = make_panel()
    combo = panel.spot_detector_combo
    assert [combo.itemData(index) for index in range(combo.count())] == list(SpotDetector)
    assert combo.currentData() == SpotDetector.LINE_PROFILE

    panel = make_panel(spot_detector=SpotDetector.CONNECTED_COMPONENTS)
    assert panel.spot_detector_combo.currentData() == SpotDetector.CONNECTED_COMPONENTS


@pytest.mark.parametrize("detector", list(SpotDetector))
def test_panel_shows_the_settings_of_the_detector_of_the_profile(make_panel, detector):
    panel = make_panel(spot_detector=detector)

    assert shown_detector_settings(panel) == SETTINGS[detector]


def test_choosing_a_detector_shows_its_settings(make_panel):
    panel = make_panel()

    choose(panel, SpotDetector.CONNECTED_COMPONENTS)
    assert shown_detector_settings(panel) == SETTINGS[SpotDetector.CONNECTED_COMPONENTS]

    choose(panel, SpotDetector.LINE_PROFILE)
    assert shown_detector_settings(panel) == SETTINGS[SpotDetector.LINE_PROFILE]


def test_panel_shows_the_detector_and_settings_of_another_objective(make_panel):
    """update_values runs when the objective, and with it the profile, changes."""
    panel = make_panel()

    panel.laserAutofocusController.laser_af_properties = LaserAFConfig(
        spot_detector=SpotDetector.CONNECTED_COMPONENTS, cc_max_area=9000, cc_filter_sigma=2.0
    )
    panel.update_values()

    assert panel.spot_detector_combo.currentData() == SpotDetector.CONNECTED_COMPONENTS
    assert panel.spinboxes["cc_max_area"].value() == 9000
    assert panel.spinboxes["cc_filter_sigma"].value() == 2.0
    assert shown_detector_settings(panel) == SETTINGS[SpotDetector.CONNECTED_COMPONENTS]


def test_initialize_applies_the_chosen_detector_and_its_settings(make_panel):
    panel = make_panel()
    controller = panel.laserAutofocusController

    choose(panel, SpotDetector.CONNECTED_COMPONENTS)
    panel.spinboxes["cc_threshold"].setValue(40)
    panel.spinboxes["cc_min_area"].setValue(12)
    panel.spinboxes["cc_max_area"].setValue(9000)
    panel.spinboxes["cc_row_tolerance"].setValue(30)
    panel.spinboxes["cc_max_aspect_ratio"].setValue(2.0)
    panel.spinboxes["cc_filter_sigma"].setValue(1.5)
    panel.apply_and_initialize()

    assert controller.laser_af_properties.spot_detection_arguments() == {
        "detector": SpotDetector.CONNECTED_COMPONENTS,
        "params": {"threshold": 40.0, "min_area": 12, "max_area": 9000, "row_tolerance": 30.0, "max_aspect_ratio": 2.0},
        "filter_sigma": 1.5,
    }
    assert isinstance(controller.laser_af_properties.cc_min_area, int)
    controller.initialize_auto.assert_called_once()


def test_initialize_keeps_the_settings_of_the_detector_that_is_not_chosen(make_panel):
    """Each detector has its own, so going back to one finds it as it was set up."""
    panel = make_panel(y_window=80, min_peak_width=8.0, cc_max_area=9000)

    choose(panel, SpotDetector.CONNECTED_COMPONENTS)
    panel.apply_and_initialize()

    applied = panel.laserAutofocusController.laser_af_properties
    assert (applied.y_window, applied.min_peak_width, applied.cc_max_area) == (80, 8.0, 9000)


def test_initialize_does_not_round_settings_that_were_not_edited(make_panel):
    """Initialize applies what every box shows, also for the detector that is not chosen."""
    panel = make_panel(cc_threshold=7.5, cc_row_tolerance=30.5, cc_max_aspect_ratio=2.5, cc_filter_sigma=1.5)

    panel.apply_and_initialize()

    applied = panel.laserAutofocusController.laser_af_properties
    assert (applied.cc_threshold, applied.cc_row_tolerance) == (7.5, 30.5)
    assert (applied.cc_max_aspect_ratio, applied.cc_filter_sigma) == (2.5, 1.5)


@pytest.mark.parametrize("detector", list(SpotDetector))
def test_run_spot_detection_uses_the_chosen_detector_with_the_settings_as_entered(make_panel, monkeypatch, detector):
    """The button tries the settings in the panel, before Initialize applies them."""
    panel = make_panel(spot_detection_mode=SpotDetectionMode.MULTI_RIGHT)
    frame = np.zeros((256, 1024), dtype=np.uint8)
    monkeypatch.setattr(panel, "illuminate_and_get_frame", lambda: frame)
    find_spot_location = MagicMock(return_value=(512.0, 128.0))
    monkeypatch.setattr(control.widgets.utils, "find_spot_location", find_spot_location)

    choose(panel, detector)
    panel.spinboxes["y_window"].setValue(80)
    panel.spinboxes["filter_sigma"].setValue(2.0)
    panel.spinboxes["cc_max_area"].setValue(9000)
    panel.spinboxes["cc_filter_sigma"].setValue(1.5)
    panel.run_spot_detection()

    (image,), arguments = find_spot_location.call_args
    assert image is frame
    assert arguments["detector"] == detector
    assert arguments["mode"] == SpotDetectionMode.MULTI_RIGHT
    assert arguments["debug_plot"]
    if detector is SpotDetector.CONNECTED_COMPONENTS:
        assert arguments["params"]["max_area"] == 9000
        assert arguments["filter_sigma"] == 1.5
        # the frame is the detection strip
        assert arguments["params"]["row_tolerance"] == 50.0
    else:
        assert arguments["params"]["y_window"] == 80
        assert arguments["filter_sigma"] == 2.0


def test_run_spot_detection_does_not_hold_the_spot_to_the_centre_row_of_a_frame_that_is_not_the_strip(
    make_panel, monkeypatch
):
    """Before Initialize the camera gives the whole sensor, and the spot is on any row of it."""
    panel = make_panel(spot_detector=SpotDetector.CONNECTED_COMPONENTS, height=256)
    monkeypatch.setattr(panel, "illuminate_and_get_frame", lambda: np.zeros((2064, 3088), dtype=np.uint8))
    find_spot_location = MagicMock(return_value=(512.0, 128.0))
    monkeypatch.setattr(control.widgets.utils, "find_spot_location", find_spot_location)

    panel.run_spot_detection()

    assert find_spot_location.call_args.kwargs["params"]["row_tolerance"] is None


def test_run_spot_detection_does_not_hold_the_spot_to_the_centre_row_before_laser_af_is_initialized(
    make_panel, monkeypatch
):
    """After a change to an objective that has no profile, the camera still gives the strip of the objective before
    it. It has the height of a strip, and it is not centred on the spot of this objective."""
    panel = make_panel(spot_detector=SpotDetector.CONNECTED_COMPONENTS, height=256)
    panel.laserAutofocusController.is_initialized = False
    monkeypatch.setattr(panel, "illuminate_and_get_frame", lambda: np.zeros((256, 1536), dtype=np.uint8))
    find_spot_location = MagicMock(return_value=(512.0, 128.0))
    monkeypatch.setattr(control.widgets.utils, "find_spot_location", find_spot_location)

    panel.run_spot_detection()

    assert find_spot_location.call_args.kwargs["params"]["row_tolerance"] is None
