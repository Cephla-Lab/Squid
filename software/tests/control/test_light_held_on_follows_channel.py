"""A light that the control server holds on moves with the channel, and a turn-on that failed is undone.

The control server's turn_on_illumination holds the selected channel (hold_current_channel) and turns its light on;
turn_off_illumination turns off the light of the channel that is selected when it is called. A channel change in
between turned the old light off only during live, so with live off the old light stayed on with nothing left that
would turn it off, and the controller lit the new channel's light as well.

A light that is on for one picture (snap(), an acquisition, Microscope.acquire_image) is not held: whoever turned it
on turns it off, and a channel change leaves it alone, as before.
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


def _hold_the_light_on(live):
    """As the control server's turn_on_illumination does."""
    live.hold_current_channel("tcp")
    live.turn_on_illumination()


def _lit_ports(scope):  # noqa: F811
    """The illumination ports that the simulated controller has on."""
    microcontroller = scope.low_level_drivers.microcontroller
    return [
        port for port in range(len(microcontroller._serial.port_is_on)) if microcontroller.simulated_port_is_on(port)
    ]


def _lit(scope):  # noqa: F811
    """The wavelengths whose light Squid's light controller has on."""
    return sorted(wavelength for wavelength, is_on in scope.illumination_controller.is_on.items() if is_on)


def _select(live, channel):
    live.set_microscope_mode(channel)
    return live._get_illumination_wavelength()


def test_a_channel_change_moves_a_light_that_is_held_on(scope, light):  # noqa: F811
    live, (first, second), sent = light
    a = _select(live, first)
    _hold_the_light_on(live)
    assert _lit(scope) == [a]

    b = _select(live, second)

    assert a != b
    assert _lit(scope) == [b]
    assert live.illumination_on is True
    assert sent == [("on", a), ("off", a), ("on", b)]


def test_the_light_is_turned_on_again_once_the_new_channels_source_is_set(scope, light):  # noqa: F811
    """The controller lights the source that was set last. Turned on before the new channel's source is sent, the
    light that comes on is the old channel's again."""
    live, (first, second), _ = light
    _select(live, second)
    _hold_the_light_on(live)
    lit_for_the_second = _lit_ports(scope)
    live.turn_off_illumination()
    live.release_current_channel("tcp")
    _select(live, first)
    _hold_the_light_on(live)
    lit_for_the_first = _lit_ports(scope)

    _select(live, second)

    assert len(lit_for_the_first) == 1 and len(lit_for_the_second) == 1 and lit_for_the_first != lit_for_the_second
    assert _lit_ports(scope) == lit_for_the_second


def test_a_light_that_is_on_for_a_picture_is_not_moved(scope, light):  # noqa: F811
    """Nobody holds it: its owner (a snap, an acquisition, a picture) turns it off itself. A channel selected from
    another thread meanwhile must not turn it off and on again, which would leave it on after its owner's turn-off."""
    live, (first, second), sent = light
    a = _select(live, first)
    live.turn_on_illumination()  # as a picture does, with no hold

    _select(live, second)

    assert sent == [("on", a)]


def test_a_light_left_on_by_a_failed_run_is_not_turned_on_for_the_next_channel(scope, light):  # noqa: F811
    live, (first, second), sent = light
    a = _select(live, first)
    live.turn_on_illumination()  # the run's, and the run ended before its turn-off
    sent.clear()

    _select(live, second)

    assert ("on", live._get_illumination_wavelength()) not in sent
    assert a != live._get_illumination_wavelength()


def test_turning_the_light_off_after_a_channel_change_leaves_none_on(scope, light):  # noqa: F811
    live, (first, second), _ = light
    _select(live, first)
    _hold_the_light_on(live)
    _select(live, second)

    live.turn_off_illumination()

    assert _lit(scope) == []
    assert live.illumination_on is False


def test_a_held_light_that_was_turned_off_meanwhile_is_not_turned_on_again(scope, light, monkeypatch):  # noqa: F811
    """Two clients: one selects a channel while the other turns the light off and gives up its hold. The channel
    change looks again before it turns the light on."""
    live, (first, second), sent = light
    a = _select(live, first)
    _hold_the_light_on(live)
    set_exposure = live.camera.set_exposure_time

    def the_other_client_turns_the_light_off(*args, **kwargs):  # in the middle of the channel change
        live.release_current_channel("tcp")
        return set_exposure(*args, **kwargs)

    monkeypatch.setattr(live.camera, "set_exposure_time", the_other_client_turns_the_light_off)

    _select(live, second)

    assert sent == [("on", a), ("off", a)]
    assert _lit(scope) == []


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


def _no_acknowledgement(*_args, **_kwargs):
    raise TimeoutError("no acknowledgement")


def test_a_turn_on_that_failed_is_followed_by_a_turn_off(scope, light, monkeypatch):  # noqa: F811
    """The command may have reached the light before the failure (an acknowledgement that was lost). The record says
    off after a failed turn-on, so Squid asks for the light off again: then the record is true whenever the light
    controller still answers."""
    live, (first, _), sent = light
    a = _select(live, first)
    controller = scope.illumination_controller
    turn_on = controller.turn_on_illumination

    def turn_on_and_lose_the_acknowledgement(channel=None):
        turn_on(channel)
        raise TimeoutError("no acknowledgement")

    monkeypatch.setattr(controller, "turn_on_illumination", turn_on_and_lose_the_acknowledgement)

    with pytest.raises(TimeoutError, match="no acknowledgement"):
        live.turn_on_illumination()

    assert sent == [("on", a), ("off", a)]
    assert _lit(scope) == []
    assert live.illumination_on is False


def test_a_turn_on_that_failed_does_not_keep_the_next_one_from_being_sent(scope, light, monkeypatch):  # noqa: F811
    """Live and Snap turn the light on only when the record says off. A record that said on after a failed turn-on
    left them dark."""
    live, (first, _), sent = light
    a = _select(live, first)
    microcontroller = scope.low_level_drivers.microcontroller
    with monkeypatch.context() as patched:
        patched.setattr(microcontroller, "wait_till_operation_is_completed", _no_acknowledgement)
        with pytest.raises(TimeoutError, match="no acknowledgement"):
            live.turn_on_illumination()
    assert live.illumination_on is False
    sent.clear()

    if not live.illumination_on:  # the question live and Snap ask
        live.turn_on_illumination()

    assert sent == [("on", a)]
    assert _lit(scope) == [a]


def test_the_first_failure_is_the_one_reported_when_the_turn_off_fails_too(scope, light, monkeypatch):  # noqa: F811
    live, (first, _), _ = light
    _select(live, first)
    controller = scope.illumination_controller

    def on_fails(channel=None):
        raise TimeoutError("the turn-on failed")

    def off_fails(channel=None):
        raise RuntimeError("the turn-off failed")

    monkeypatch.setattr(controller, "turn_on_illumination", on_fails)
    monkeypatch.setattr(controller, "turn_off_illumination", off_fails)

    with pytest.raises(TimeoutError, match="the turn-on failed"):
        live.turn_on_illumination()

    assert live.illumination_on is False


def test_snap_cleans_up_when_the_light_does_not_answer(scope, light, monkeypatch):  # noqa: F811
    """The turn-on fails and so does every turn-off. Snap must still give the camera back as it found it: a record
    that said on after the failed turn-on sent Snap's clean-up into a turn-off that raised and ended it there."""
    live, (first, _), _ = light
    _select(live, first)
    controller = scope.illumination_controller
    was_streaming = bool(live.camera.get_is_streaming())  # the simulated camera says None before its first stream

    def no_answer(channel=None):
        raise TimeoutError("the light does not answer")

    monkeypatch.setattr(controller, "turn_on_illumination", no_answer)
    monkeypatch.setattr(controller, "turn_off_illumination", no_answer)

    with pytest.raises(TimeoutError, match="the light does not answer"):
        live.snap()

    assert live.is_snapping is False
    assert bool(live.camera.get_is_streaming()) == was_streaming
