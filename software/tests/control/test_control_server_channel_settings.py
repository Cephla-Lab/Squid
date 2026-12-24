"""An exposure or an intensity that the control server sets for a channel is kept for that channel.

Before, set_exposure with a channel and set_illumination_intensity changed the camera and the light at that moment
only. The value was put on a copy of the channel's configuration and never saved, so the next selection of the
channel, and the next acquisition, used the saved value again. Setting one of the two also put the other back to its
saved value. Squid's window saves a changed exposure or intensity to the profile; the control server now does the same.
"""

import pytest

import tests.control.test_stubs as ts
from tests.control.test_stage_motion_exclusion import _server, scope  # noqa: F401


@pytest.fixture
def profile_restored(scope):
    """The commands save to the profile's files: put them back as they were."""
    folder = scope.config_repo.user_profiles_path
    before = {path: path.read_bytes() for path in folder.rglob("*") if path.is_file()}
    yield
    for path in folder.rglob("*"):
        if path.is_file() and path not in before:
            path.unlink()
    for path, content in before.items():
        path.write_bytes(content)


def _two_channels(scope):
    names = [channel.name for channel in scope.live_controller.get_channels(scope.objective_store.current_objective)]
    return names[0], names[1]


def _saved(scope, name):
    return scope.live_controller.get_channel_by_name(scope.objective_store.current_objective, name)


def _ok(server, command, **params):
    reply = server._execute(command, params)
    assert reply["success"], reply
    return reply["result"]


def test_an_exposure_set_for_a_channel_is_there_when_the_channel_is_selected_again(scope, profile_restored):
    server = _server(scope)
    one, other = _two_channels(scope)
    exposure = _saved(scope, one).exposure_time + 13.0

    _ok(server, "set_exposure", exposure_ms=exposure, channel=one)
    _ok(server, "set_channel", channel_name=other)
    _ok(server, "set_channel", channel_name=one)

    assert scope.camera.get_exposure_time() == pytest.approx(exposure)


def test_setting_a_channels_intensity_leaves_the_exposure_that_was_set_for_it(scope, profile_restored):
    server = _server(scope)
    one, _ = _two_channels(scope)
    exposure = _saved(scope, one).exposure_time + 13.0

    _ok(server, "set_exposure", exposure_ms=exposure, channel=one)
    _ok(server, "set_illumination_intensity", channel=one, intensity=7.0)

    assert scope.camera.get_exposure_time() == pytest.approx(exposure)
    assert scope.live_controller.currentConfiguration.illumination_intensity == pytest.approx(7.0)


def test_setting_a_channels_exposure_leaves_the_intensity_that_was_set_for_it(scope, profile_restored):
    server = _server(scope)
    one, _ = _two_channels(scope)

    _ok(server, "set_illumination_intensity", channel=one, intensity=7.0)
    _ok(server, "set_exposure", exposure_ms=_saved(scope, one).exposure_time + 13.0, channel=one)

    assert scope.live_controller.currentConfiguration.illumination_intensity == pytest.approx(7.0)


def test_an_acquisition_gets_the_channel_with_what_was_set_for_it(scope, profile_restored):
    server = _server(scope)
    one, _ = _two_channels(scope)
    exposure = _saved(scope, one).exposure_time + 13.0
    _ok(server, "set_exposure", exposure_ms=exposure, channel=one)
    _ok(server, "set_illumination_intensity", channel=one, intensity=7.0)

    mpc = ts.get_test_multi_point_controller(microscope=scope)
    mpc.set_selected_configurations([one])

    (channel,) = mpc.selected_configurations
    assert (channel.exposure_time, channel.illumination_intensity) == (pytest.approx(exposure), pytest.approx(7.0))


def test_an_exposure_set_with_no_channel_is_the_cameras_only(scope, profile_restored):
    server = _server(scope)
    one, _ = _two_channels(scope)
    _ok(server, "set_channel", channel_name=one)
    saved = _saved(scope, one).exposure_time

    _ok(server, "set_exposure", exposure_ms=saved + 13.0)

    assert scope.camera.get_exposure_time() == pytest.approx(saved + 13.0)
    assert _saved(scope, one).exposure_time == saved  # as before: not kept for the channel


def test_a_channel_that_does_not_exist_is_refused_and_nothing_is_saved(scope, profile_restored):
    server = _server(scope)
    folder = scope.config_repo.user_profiles_path
    before = {path: path.read_bytes() for path in folder.rglob("*") if path.is_file()}

    reply = server._execute("set_exposure", {"exposure_ms": 33.0, "channel": "no such channel"})

    assert not reply["success"] and "not found" in reply["error"]
    assert {path: path.read_bytes() for path in folder.rglob("*") if path.is_file()} == before


@pytest.mark.parametrize(
    "command, params",
    [
        ("set_illumination_intensity", {"intensity": 101.0}),
        ("set_exposure", {"exposure_ms": 0.0}),
    ],
)
def test_a_value_the_profile_cannot_hold_is_refused_and_nothing_is_saved(scope, profile_restored, command, params):
    """A saved 101 % or 0 ms makes the objective's file unreadable: every channel setting is lost at the next start."""
    server = _server(scope)
    one, _ = _two_channels(scope)
    _ok(server, "set_channel", channel_name=one)
    folder = scope.config_repo.user_profiles_path
    before = {path: path.read_bytes() for path in folder.rglob("*") if path.is_file()}
    was = (scope.camera.get_exposure_time(), scope.live_controller.currentConfiguration.illumination_intensity)

    reply = server._execute(command, {"channel": one, **params})

    assert not reply["success"], reply
    assert {path: path.read_bytes() for path in folder.rglob("*") if path.is_file()} == before
    now = (scope.camera.get_exposure_time(), scope.live_controller.currentConfiguration.illumination_intensity)
    assert now == was  # the camera and the light were not given it either


@pytest.mark.parametrize("command", ["set_exposure", "set_illumination_intensity"])
def test_a_client_reads_a_whole_sentence_as_the_commands_description(scope, command):
    """get_schemas gives the first line of the docstring: it has to stand alone."""
    description = _ok(_server(scope), "get_schemas")["schemas"][command]["description"]

    assert description.endswith("."), description
