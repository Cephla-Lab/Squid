"""A light that is held on with live off moves with the channel, and a turn-on that failed counts as on.

turn_on_illumination (the control server's command, a script) turns on the light of the selected channel and leaves
it on. turn_off_illumination turns off the light of the channel that is selected when it is called. A channel change
in between turned the old light off only during live, so with live off the old light stayed on with nothing left
that would turn it off, and the controller lit the new channel's light as well.
"""

import pytest

from tests.control.test_stage_motion_exclusion import _server, scope  # noqa: F401


@pytest.fixture
def light(scope):  # noqa: F811
    """The live controller, two laser channels, and the on/off commands that reach the light sources."""
    live = scope.live_controller
    channels = live.get_channels(scope.objective_store.current_objective)
    lasers = [channel for channel in channels if "luorescence" in channel.name][:2]
    controller = scope.illumination_controller
    turn_on, turn_off = controller.turn_on_illumination, controller.turn_off_illumination
    sent = []

    def on(channel=None):
        sent.append(("on", channel))
        turn_on(channel)

    def off(channel=None):
        sent.append(("off", channel))
        turn_off(channel)

    controller.turn_on_illumination, controller.turn_off_illumination = on, off
    return live, lasers, sent


def _lit(scope):  # noqa: F811
    """The wavelengths whose light Squid's light controller has on."""
    return sorted(wavelength for wavelength, is_on in scope.illumination_controller.is_on.items() if is_on)


def _select(live, channel):
    live.set_microscope_mode(channel)
    return live._get_illumination_wavelength()


def test_a_channel_change_moves_a_light_that_is_held_on(scope, light):  # noqa: F811
    live, (first, second), sent = light
    a = _select(live, first)
    live.turn_on_illumination()
    assert _lit(scope) == [a]

    b = _select(live, second)

    assert a != b
    assert _lit(scope) == [b]
    assert live.illumination_on is True
    assert sent == [("on", a), ("off", a), ("on", b)]


def test_turning_the_light_off_after_a_channel_change_leaves_none_on(scope, light):  # noqa: F811
    live, (first, second), _ = light
    _select(live, first)
    live.turn_on_illumination()
    _select(live, second)

    live.turn_off_illumination()

    assert _lit(scope) == []
    assert live.illumination_on is False


def test_a_channel_change_with_the_light_off_turns_none_on(scope, light):  # noqa: F811
    live, (first, second), sent = light

    _select(live, first)
    _select(live, second)

    assert sent == []
    assert _lit(scope) == []
    assert live.illumination_on is False


def test_the_control_servers_light_follows_its_set_channel(scope, light):  # noqa: F811
    _, (first, second), _ = light
    ask = _server(scope)._execute
    assert ask("set_channel", {"channel_name": first.name})["success"]
    assert ask("turn_on_illumination", {})["success"]

    assert ask("set_channel", {"channel_name": second.name})["success"]
    assert len(_lit(scope)) == 1  # the new channel's, and not the old one's with it
    assert ask("turn_off_illumination", {})["success"]

    assert _lit(scope) == []


def test_a_turn_on_that_failed_counts_as_on(scope, light, monkeypatch):  # noqa: F811
    """The command may have reached the controller before the failure (an acknowledgement that never came). A
    record that says off would leave that light on: nothing turns off a light that counts as off."""
    live, (first, _), sent = light
    a = _select(live, first)
    microcontroller = scope.low_level_drivers.microcontroller

    def no_acknowledgement(*_args, **_kwargs):
        raise TimeoutError("no acknowledgement")

    with monkeypatch.context() as patched:
        patched.setattr(microcontroller, "wait_till_operation_is_completed", no_acknowledgement)
        with pytest.raises(TimeoutError, match="no acknowledgement"):
            live.turn_on_illumination()

    assert live.illumination_on is True

    live.turn_off_illumination()

    assert sent == [("on", a), ("off", a)]
    assert live.illumination_on is False
