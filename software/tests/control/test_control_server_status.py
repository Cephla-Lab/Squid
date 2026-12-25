"""What the control server reports about the channels: which one is selected, and each one's exposure and intensity.

Before, a client could set a channel, an exposure and an intensity, and could read none of them back: get_status had
the camera's exposure only, and get_channels the names only. A client that had not set them itself (a person had,
in Squid's window) could not know what the next image would be taken with.
"""

import pytest

from tests.control.test_stage_motion_exclusion import _server, scope  # noqa: F401


def _channels(scope):
    return [channel.name for channel in scope.live_controller.get_channels(scope.objective_store.current_objective)]


def test_the_status_names_the_selected_channel(scope):
    server = _server(scope)
    first, second = _channels(scope)[:2]

    for name in (second, first):
        assert server._execute("set_channel", {"channel_name": name})["success"]
        assert server._execute("get_status", {})["result"]["channel"] == name


def test_the_status_has_no_channel_before_one_is_selected(scope):
    scope.live_controller.currentConfiguration = None

    assert server_status(scope)["channel"] is None


def server_status(scope):
    return _server(scope)._execute("get_status", {})["result"]


def test_the_status_keeps_what_it_had(scope):
    status = server_status(scope)

    assert set(status) >= {"position", "objective", "camera", "live_controller"}
    assert status["camera"]["exposure_ms"] == scope.camera.get_exposure_time()


def test_get_channels_gives_each_channels_exposure_and_intensity(scope):
    server = _server(scope)
    names = _channels(scope)

    result = server._execute("get_channels", {})["result"]

    assert result["channels"] == names  # the list of names, as before
    assert set(result["settings"]) == set(names)
    stored = {channel.name: channel for channel in scope.live_controller.get_channels(result["objective"])}
    for name in names:
        assert result["settings"][name] == {
            "exposure_ms": stored[name].exposure_time,
            "illumination_intensity": stored[name].illumination_intensity,
        }
    # Not one value for all: the channels of the test configuration differ in their intensity.
    assert len({setting["illumination_intensity"] for setting in result["settings"].values()}) > 1


def _light(scope):
    return server_status(scope)["illumination"]


def test_the_status_says_whether_squid_holds_the_light_on(scope):
    """Before, a client that had turned the light off (or that found the microscope as someone left it) had the
    command's answer to go by and nothing to check it against."""
    server = _server(scope)
    assert server._execute("set_channel", {"channel_name": _channels(scope)[0]})["success"]
    assert _light(scope) == {"on": False}

    assert server._execute("turn_on_illumination", {})["success"]
    assert _light(scope) == {"on": True}

    assert server._execute("turn_off_illumination", {})["success"]
    assert _light(scope) == {"on": False}


def _lit(scope):
    """The wavelengths whose light Squid's light controller has on: what was really sent to the light sources."""
    return sorted(wavelength for wavelength, is_on in scope.illumination_controller.is_on.items() if is_on)


def _lasers(scope):
    return [name for name in _channels(scope) if "luorescence" in name][:2]


def test_the_status_says_off_once_another_channel_is_selected(scope):
    """With live off, another channel turns the light off, and none is turned on for the new channel."""
    server = _server(scope)
    first, second = _lasers(scope)
    assert server._execute("set_channel", {"channel_name": first})["success"]
    assert server._execute("turn_on_illumination", {})["success"]
    assert len(_lit(scope)) == 1

    assert server._execute("set_channel", {"channel_name": second})["success"]

    assert _light(scope) == {"on": False}
    assert _lit(scope) == []


def test_the_status_stays_on_through_a_new_setting_of_the_selected_channel(scope):
    server = _server(scope)
    first = _lasers(scope)[0]
    assert server._execute("set_channel", {"channel_name": first})["success"]
    assert server._execute("turn_on_illumination", {})["success"]
    lit = _lit(scope)

    assert server._execute("set_illumination_intensity", {"channel": first, "intensity": 20})["success"]

    assert _light(scope) == {"on": True}
    assert _lit(scope) == lit and len(lit) == 1


def test_the_status_never_says_off_while_a_light_is_on(scope):
    """With "on" false, no light source has been told to be on and not told off again. Before, turning the light off
    after a channel change turned off the new channel's light only: the status said off with the old laser on."""
    server = _server(scope)
    first, second = _lasers(scope)
    for command, params in [
        ("set_channel", {"channel_name": first}),
        ("turn_on_illumination", {}),
        ("set_channel", {"channel_name": second}),
        ("turn_off_illumination", {}),
        ("set_channel", {"channel_name": first}),
    ]:
        assert server._execute(command, params)["success"]
        assert _light(scope)["on"] or _lit(scope) == [], (command, params, _light(scope), _lit(scope))

    assert _light(scope) == {"on": False}


def test_after_a_failed_turn_on_the_light_is_asked_off_and_reported_as_off(scope, monkeypatch):
    """The command may have reached the light before the failure (here it did: only the acknowledgement is lost).
    Squid then asks for the light off, so that "off" is what it did and not a guess."""
    server = _server(scope)
    assert server._execute("set_channel", {"channel_name": _lasers(scope)[0]})["success"]
    controller = scope.illumination_controller
    turn_on = controller.turn_on_illumination

    def turn_on_and_lose_the_acknowledgement(channel=None):
        turn_on(channel)
        raise TimeoutError("no acknowledgement")

    monkeypatch.setattr(controller, "turn_on_illumination", turn_on_and_lose_the_acknowledgement)

    assert not server._execute("turn_on_illumination", {})["success"]

    assert _lit(scope) == []
    assert _light(scope) == {"on": False}


def test_live_has_its_light_after_a_turn_on_that_failed(scope, monkeypatch):
    """Live turns the light on only when Squid's record says off: a record that said on after a failed turn-on
    left live dark."""
    server = _server(scope)
    assert server._execute("set_channel", {"channel_name": _lasers(scope)[0]})["success"]

    def no_acknowledgement(*_args, **_kwargs):
        raise TimeoutError("no acknowledgement")

    with monkeypatch.context() as patched:
        patched.setattr(scope.low_level_drivers.microcontroller, "wait_till_operation_is_completed", no_acknowledgement)
        assert not server._execute("turn_on_illumination", {})["success"]
    assert _light(scope) == {"on": False}

    assert server._execute("turn_on_illumination", {})["success"]

    assert len(_lit(scope)) == 1
    assert _light(scope) == {"on": True}
    assert server._execute("turn_off_illumination", {})["success"]
    assert _light(scope) == {"on": False}


def test_a_client_reads_what_the_light_status_leaves_out():
    from control.microscope_control_server import MicroscopeControlServer

    text = " ".join(MicroscopeControlServer._cmd_get_status.__doc__.split())

    assert "autofocus laser" in text and "calibration" in text, text
    assert "turn-on that failed" in text and "not known" in text, text
    assert "selecting another channel turns the light off" in text, text


def test_the_light_of_a_picture_is_on_for_the_picture_and_off_after_it(scope):
    """What the status says is Squid's own record of the light, the one a picture and live imaging go by."""
    server = _server(scope)
    assert server._execute("set_channel", {"channel_name": _channels(scope)[0]})["success"]
    seen = []
    trigger = scope.camera.send_trigger

    def trigger_and_look(*args, **kwargs):
        seen.append(_light(scope))
        return trigger(*args, **kwargs)

    scope.camera.send_trigger = trigger_and_look

    assert server._execute("acquire_image", {})["success"]

    assert seen == [{"on": True}]
    assert _light(scope) == {"on": False}


@pytest.mark.parametrize(
    "command, word", [("get_status", "channel"), ("get_status", "light"), ("get_channels", "exposure")]
)
def test_a_client_reads_a_whole_sentence_as_the_commands_description(command, word):
    """get_schemas gives the first line of the docstring: it has to stand alone, and name what the answer has."""
    from control.microscope_control_server import MicroscopeControlServer

    description = getattr(MicroscopeControlServer, f"_cmd_{command}")._schema["description"]

    assert description.endswith("."), description
    assert word in description, description
