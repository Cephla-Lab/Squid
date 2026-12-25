"""With live off, selecting another channel turns off a light that is on, and a turn-on that failed is undone.

The control server's turn_on_illumination turns the selected channel's light on and leaves it on;
turn_off_illumination turns off the light of the channel that is selected when it is called. A channel change in
between turned the old light off only during live, so with live off the old light stayed on with nothing left that
would turn it off, and the controller lit the new channel's light as well.

The light is not turned on for the new channel. Nothing can tell a light that is to stay on from one that is on for
a picture (snap(), an acquisition, Microscope.acquire_image), and a picture's light that a channel change turned on
again would stay on after its owner's turn-off.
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


def _leave_the_light_on(live):
    """As the control server's turn_on_illumination does."""
    live.hold_current_channel("tcp")
    live.turn_on_illumination()


def _lit(scope):  # noqa: F811
    """The wavelengths whose light Squid's light controller has on."""
    return sorted(wavelength for wavelength, is_on in scope.illumination_controller.is_on.items() if is_on)


def _select(live, channel):
    live.set_microscope_mode(channel)
    return live._get_illumination_wavelength()


def test_another_channel_turns_off_a_light_that_is_on(scope, light):  # noqa: F811
    live, (first, second), sent = light
    a = _select(live, first)
    _leave_the_light_on(live)
    assert _lit(scope) == [a]

    b = _select(live, second)

    assert a != b
    assert sent == [("on", a), ("off", a)]  # the old channel's light, and none turned on for the new one
    assert _lit(scope) == []
    assert live.illumination_on is False


def test_the_light_can_be_turned_on_for_the_new_channel(scope, light):  # noqa: F811
    live, (first, second), _ = light
    _select(live, first)
    _leave_the_light_on(live)
    b = _select(live, second)

    live.turn_on_illumination()

    assert _lit(scope) == [b]
    assert live.illumination_on is True


def test_turning_the_light_off_after_another_channel_was_selected_leaves_none_on(scope, light):  # noqa: F811
    live, (first, second), _ = light
    _select(live, first)
    _leave_the_light_on(live)
    _select(live, second)

    live.turn_off_illumination()

    assert _lit(scope) == []
    assert live.illumination_on is False


def test_a_change_to_the_selected_channels_settings_leaves_its_light_on(scope, light):  # noqa: F811
    """Microscope.set_illumination_intensity and set_exposure_time select the channel again with the new value."""
    live, (first, _), sent = light
    a = _select(live, first)
    _leave_the_light_on(live)

    scope.set_illumination_intensity(first.name, 20.0)
    scope.set_exposure_time(first.name, 30.0)

    assert sent == [("on", a)]
    assert _lit(scope) == [a]
    assert live.illumination_on is True


def test_the_selected_channel_on_another_light_source_turns_the_old_light_off(scope, light):  # noqa: F811
    """A channel that was given another light source (the channel editor) and is selected again under its name:
    the light that is on is not the one a later turn-off would reach."""
    live, (first, second), sent = light
    a = _select(live, first)
    _leave_the_light_on(live)
    edited = first.model_copy(deep=True)
    edited.illumination_settings.illumination_channel = second.illumination_settings.illumination_channel

    b = _select(live, edited)

    assert edited.name == first.name and a != b
    assert sent == [("on", a), ("off", a)]
    assert _lit(scope) == []
    assert live.illumination_on is False


def test_another_channel_on_the_same_light_source_turns_the_light_off_too(scope, light):  # noqa: F811
    """One rule for every other channel: a client asks for the light again, also when it is the same laser."""
    live, (first, _), sent = light
    a = _select(live, first)
    _leave_the_light_on(live)
    another = first.model_copy(deep=True)
    another.name = "another channel on the same laser"

    b = _select(live, another)

    assert a == b
    assert sent == [("on", a), ("off", a)]
    assert _lit(scope) == []
    assert live.illumination_on is False


@pytest.fixture
def board(scope):  # noqa: F811
    """What reaches the controller board, in order: "on" and "off", and ("source", its code) when a light source
    is set with its intensity. The board's on and off name no source: they go to the one that was set last. So a
    turn-off must reach the board before the next channel's source does, or it turns off the wrong light."""
    controller = scope.low_level_drivers.microcontroller
    sent = []

    def noting(what, command):
        def note_and_send(*args, **kwargs):
            sent.append(what(*args))
            return command(*args, **kwargs)

        return note_and_send

    controller.turn_on_illumination = noting(lambda: "on", controller.turn_on_illumination)
    controller.turn_off_illumination = noting(lambda: "off", controller.turn_off_illumination)
    for name in ("set_illumination", "set_illumination_led_matrix"):
        setattr(controller, name, noting(lambda source, *_: ("source", source), getattr(controller, name)))
    return sent


def test_the_old_light_is_turned_off_before_the_new_channels_source_reaches_the_board(
    scope, light, board  # noqa: F811
):
    live, (first, second), _ = light
    _select(live, first)
    _leave_the_light_on(live)
    del board[:]

    _select(live, second)

    assert board == ["off", ("source", live._get_illumination_source())]


def test_a_light_that_was_on_before_any_channel_was_selected_is_off_after_the_first_selection(
    scope, light, board  # noqa: F811
):
    """The microscope built without Squid's window has no channel selected. A turn-on then goes to the controller
    board as it is, and the board lights the first channel's source when that is set while its light counts as on."""
    live, (first, _), sent = light
    assert live.currentConfiguration is None
    live.turn_on_illumination()
    assert board == ["on"] and live.illumination_on is True

    _select(live, first)

    assert board == ["on", "off", ("source", live._get_illumination_source())]
    assert sent == []
    assert live.illumination_on is False


def test_an_led_matrix_light_is_turned_off_when_a_laser_channel_is_selected(scope, light, board):  # noqa: F811
    live, (laser, _), sent = light
    channels = live.get_channels(scope.objective_store.current_objective)
    _select(live, next(channel for channel in channels if "LED matrix" in channel.name))
    assert live._is_led_matrix()
    _leave_the_light_on(live)
    assert board[-1] == "on"
    del board[:]

    _select(live, laser)

    assert board == ["off", ("source", live._get_illumination_source())]
    assert sent == []  # and no laser turned on for the new channel
    assert live.illumination_on is False


def test_during_live_another_channel_turns_the_old_light_off_and_the_new_one_on(
    scope, light, monkeypatch  # noqa: F811
):
    """What live does at a channel change, and did before: the light follows the channel there."""
    live, (first, second), sent = light
    monkeypatch.setattr(live, "_start_new_timer", lambda *args, **kwargs: None)  # no frames: only the change
    a = _select(live, first)
    monkeypatch.setattr(live, "is_live", True)
    live.turn_on_illumination()

    b = _select(live, second)

    assert sent == [("on", a), ("off", a), ("on", b)]
    assert _lit(scope) == [b]
    assert live.illumination_on is True
    live.turn_off_illumination()


def test_a_pictures_light_is_off_after_another_channel_and_its_owners_clean_up(scope, light):  # noqa: F811
    """A channel selected from another thread while a picture's light is on. Whatever becomes of that picture, no
    light is on after its owner has cleaned up."""
    live, (first, second), sent = light
    a = _select(live, first)
    live.turn_on_illumination()  # as a picture does

    _select(live, second)
    if live.illumination_on:  # the question snap() and Microscope.acquire_image ask before their turn-off
        live.turn_off_illumination()

    assert sent == [("on", a), ("off", a)]
    assert _lit(scope) == []
    assert live.illumination_on is False


def test_a_channel_change_with_the_light_off_sends_no_light_command(scope, light):  # noqa: F811
    live, (first, second), sent = light

    _select(live, first)
    _select(live, second)

    assert sent == []
    assert _lit(scope) == []
    assert live.illumination_on is False


def test_a_controller_that_does_not_drive_the_lights_sends_no_light_command(scope, light):  # noqa: F811
    """The laser autofocus camera has a live controller of its own, with control_illumination off."""
    live, (first, second), sent = light
    a = _select(live, first)
    live.turn_on_illumination()
    live.control_illumination = False

    _select(live, second)

    assert sent == [("on", a)]


def test_the_control_servers_set_channel_turns_its_light_off(scope, light):  # noqa: F811
    live, (first, second), _ = light
    ask = _server(scope)._execute
    assert ask("set_channel", {"channel_name": first.name})["success"]
    assert ask("turn_on_illumination", {})["success"]

    assert ask("set_channel", {"channel_name": second.name})["success"]

    assert _lit(scope) == []
    assert live.illumination_on is False
    assert ask("turn_on_illumination", {})["success"]
    assert _lit(scope) == [live._get_illumination_wavelength()]
    assert ask("turn_off_illumination", {})["success"]
    assert _lit(scope) == []


def _no_acknowledgement(*_args, **_kwargs):
    raise TimeoutError("no acknowledgement")


@pytest.mark.parametrize("failure", [TimeoutError, OSError, RuntimeError])
def test_a_turn_on_that_failed_is_followed_by_a_turn_off(scope, light, monkeypatch, failure):  # noqa: F811
    """The command may have reached the light before the failure (an acknowledgement that was lost, a serial port
    that failed after the write). The record says off after a failed turn-on, so Squid asks for the light off again:
    then the record is true whenever the light controller still answers."""
    live, (first, _), sent = light
    a = _select(live, first)
    controller = scope.illumination_controller
    turn_on = controller.turn_on_illumination

    def turn_on_and_fail(channel=None):
        turn_on(channel)
        raise failure("the turn-on failed")

    monkeypatch.setattr(controller, "turn_on_illumination", turn_on_and_fail)

    with pytest.raises(failure, match="the turn-on failed"):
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


def _the_light_answers_nothing(scope, monkeypatch):  # noqa: F811
    controller = scope.illumination_controller

    def on_fails(channel=None):
        raise TimeoutError("the turn-on failed")

    def off_fails(channel=None):
        raise RuntimeError("the turn-off failed")

    monkeypatch.setattr(controller, "turn_on_illumination", on_fails)
    monkeypatch.setattr(controller, "turn_off_illumination", off_fails)


def test_the_first_failure_is_the_one_reported_when_the_turn_off_fails_too(scope, light, monkeypatch):  # noqa: F811
    live, (first, _), _ = light
    _select(live, first)
    _the_light_answers_nothing(scope, monkeypatch)

    with pytest.raises(TimeoutError, match="the turn-on failed"):
        live.turn_on_illumination()

    assert live.illumination_on is False


def test_the_record_says_off_after_a_failed_turn_on_whatever_it_said_before(scope, light, monkeypatch):  # noqa: F811
    """A second turn-on of a light that is on, and neither it nor the turn-off after it is answered. The light's
    true state is not known then. The record says off, as after every failed turn-on, so that the next turn-on is
    sent: live and Snap skip theirs while the record says on."""
    live, (first, _), _ = light
    _select(live, first)
    live.turn_on_illumination()
    assert live.illumination_on is True
    _the_light_answers_nothing(scope, monkeypatch)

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
