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


@pytest.mark.parametrize("command, word", [("get_status", "channel"), ("get_channels", "exposure")])
def test_a_client_reads_a_whole_sentence_as_the_commands_description(command, word):
    """get_schemas gives the first line of the docstring: it has to stand alone, and name what the answer has."""
    from control.microscope_control_server import MicroscopeControlServer

    description = getattr(MicroscopeControlServer, f"_cmd_{command}")._schema["description"]

    assert description.endswith("."), description
    assert word in description, description
