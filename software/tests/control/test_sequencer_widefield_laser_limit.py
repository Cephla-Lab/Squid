"""A hardware-sequenced burst strobes a laser at the level the software path would send for the channel.

On a spinning disk microscope in widefield that level is held to the widefield limit, and a calibrated source that
cannot go as low as the limit stays off (LiveController._send_laser_intensity). The sequencer resolves its channels
up front (LiveController.resolve_mcu_illumination), so it has to apply the same rule.
"""

from tests.control.test_intensity_cap import _acquisition_channel, disk_live, live, scope  # noqa: F401 (fixtures)


def _sent_by_a_channel_switch(disk_live, channel) -> float:
    disk_live.sent.clear()
    disk_live.currentConfiguration = channel
    disk_live.update_illumination()
    (_, percent), *_ = disk_live.sent
    return percent


def test_a_burst_holds_a_laser_to_the_widefield_limit(disk_live):  # noqa: F811
    channel = _acquisition_channel("Fluorescence 405 nm Ex", intensity=60.0)

    assert disk_live.resolve_mcu_illumination(channel)[1] == _sent_by_a_channel_switch(disk_live, channel) == 10.0


def test_a_burst_keeps_a_laser_off_that_cannot_go_as_low_as_the_widefield_limit(disk_live, monkeypatch):  # noqa: F811
    # a calibrated source that jumps on at 12 %: asked for the 10 % limit it would give 12 %
    monkeypatch.setattr(
        disk_live.microscope.illumination_controller, "describe_intensity", lambda w: {"lowest_percent": 12.0}
    )
    channel = _acquisition_channel("Fluorescence 405 nm Ex", intensity=60.0)

    assert _sent_by_a_channel_switch(disk_live, channel) == 0.0
    assert disk_live.resolve_mcu_illumination(channel)[1] == 0.0

    disk_live.toggle_confocal_widefield(True)  # with the disk in, the channel's own intensity again
    assert disk_live.resolve_mcu_illumination(channel)[1] == _sent_by_a_channel_switch(disk_live, channel) == 60.0
