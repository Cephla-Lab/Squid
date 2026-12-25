"""The laser AF spot detection modes, in the settings panel and in the shipped configurations."""

from configparser import ConfigParser
from pathlib import Path
from unittest.mock import MagicMock

from control._def import SpotDetectionMode, conf_attribute_reader
from control.models import LaserAFConfig
from control.widgets import LaserAutofocusSettingWidget

CONFIG_DIR = Path(__file__).parent.parent.parent / "configurations"
MODE_NAMES = [mode.value for mode in SpotDetectionMode]


def test_settings_panel_offers_every_spot_detection_mode(qtbot):
    controller = MagicMock()
    controller.laser_af_properties = LaserAFConfig()
    widget = LaserAutofocusSettingWidget(MagicMock(), MagicMock(), controller)
    qtbot.addWidget(widget)
    combo = widget.spot_mode_combo

    assert [combo.itemData(index) for index in range(combo.count())] == list(SpotDetectionMode)


def _shipped_configurations_with_a_spot_detection_mode():
    for path in sorted(CONFIG_DIR.glob("*.ini")):
        cfp = ConfigParser()
        cfp.read(path)
        if cfp.has_option("GENERAL", "laser_af_spot_detection_mode"):
            yield path.name, cfp


def test_shipped_configurations_name_a_current_spot_detection_mode():
    """The former names (dual_left, dual_right) are still read, but a shipped file does not start a machine on one."""
    configurations = list(_shipped_configurations_with_a_spot_detection_mode())
    assert configurations
    for name, cfp in configurations:
        mode = conf_attribute_reader(cfp.get("GENERAL", "laser_af_spot_detection_mode"))
        assert mode in MODE_NAMES, name


def test_shipped_configurations_list_the_spot_detection_modes_for_the_configuration_editor():
    for name, cfp in _shipped_configurations_with_a_spot_detection_mode():
        # the configuration editor reads the list the same way
        listed = [
            value.strip()
            for value in cfp.get("GENERAL", "_laser_af_spot_detection_mode_options").strip("[]").split(",")
        ]
        assert listed == MODE_NAMES, name
