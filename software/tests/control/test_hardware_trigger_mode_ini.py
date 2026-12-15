import pytest

from control._def import HardwareTriggerMode, _parse_hardware_trigger_mode


@pytest.mark.parametrize(
    "value, expected",
    [
        ("edge", HardwareTriggerMode.EDGE),
        ("level", HardwareTriggerMode.LEVEL),
        (" LEVEL ", HardwareTriggerMode.LEVEL),
        ("Edge", HardwareTriggerMode.EDGE),
        (0, HardwareTriggerMode.EDGE),
        (1, HardwareTriggerMode.LEVEL),
    ],
)
def test_ini_value_maps_to_the_trigger_mode(value, expected):
    assert _parse_hardware_trigger_mode(value) == expected


@pytest.mark.parametrize("value", ["pulse", "", 2, -1, True, False, None, 1.5])
def test_anything_else_is_refused(value):
    with pytest.raises(ValueError, match="hardware_trigger_mode"):
        _parse_hardware_trigger_mode(value)
