"""While an acquisition runs, the control server refuses the commands that change what the acquisition images with:
the camera, the light, the channel, the objective.

Before, only the stage commands were refused. stop_live ended the camera's stream under the acquisition (most
cameras then refuse its next trigger, and the light it had on stays on), and set_channel, set_exposure,
set_illumination_intensity, acquire_image and the others changed its images.
"""

import dataclasses

import pytest

from tests.control.test_stage_motion_exclusion import (  # noqa: F401  (scope is a fixture)
    ACQUISITION,
    AT_LOADING,
    _acquisition,
    _server,
    _wait_until_done,
    scope,
)

REFUSED = f"Refused: {ACQUISITION}"


def _a_channel(scope) -> str:
    return scope.live_controller.get_channels(scope.objective_store.current_objective)[-1].name


# What each command is sent with, given the microscope.
CHANGES = {
    "start_live": lambda scope: {},
    "stop_live": lambda scope: {},
    "acquire_image": lambda scope: {},
    "set_channel": lambda scope: {"channel_name": _a_channel(scope)},
    "set_exposure": lambda scope: {"exposure_ms": 33.0},
    "set_illumination_intensity": lambda scope: {"channel": _a_channel(scope), "intensity": 7.0},
    "set_objective": lambda scope: {"objective_name": list(scope.objective_store.objectives_dict)[-1]},
    "turn_on_illumination": lambda scope: {},
    "acquire_laser_af_image": lambda scope: {"use_last_frame": False},
}


def _what_an_acquisition_images_with(scope):
    live = scope.live_controller
    return (
        scope.camera.get_is_streaming(),
        live.is_live,
        live.illumination_on,
        scope.camera.get_exposure_time(),
        live.currentConfiguration.name if live.currentConfiguration else None,
        scope.objective_store.current_objective,
    )


@pytest.mark.parametrize("command", list(CHANGES))
def test_a_change_of_what_an_acquisition_images_with_is_refused_while_one_runs(scope, command):
    server = _server(scope)
    params = CHANGES[command](scope)
    scope.stage_motion.take(ACQUISITION)  # as an acquisition does, from its start to its end
    before = _what_an_acquisition_images_with(scope)

    reply = server._execute(command, params)

    assert reply["success"] is False
    assert reply["error"] == REFUSED
    assert _what_an_acquisition_images_with(scope) == before


@pytest.mark.parametrize("command", [name for name in CHANGES if name != "acquire_laser_af_image"])
def test_the_same_commands_are_accepted_when_no_acquisition_runs(scope, command):
    server = _server(scope)

    reply = server._execute(command, CHANGES[command](scope))

    assert reply["success"] is True, reply


def test_they_are_not_refused_for_another_holder_of_the_stage(scope):
    server = _server(scope)
    scope.stage_motion.take(AT_LOADING)

    reply = server._execute("set_exposure", {"exposure_ms": 33.0})

    assert reply["success"] is True, reply
    assert scope.camera.get_exposure_time() == pytest.approx(33.0)


def test_turning_the_light_off_is_never_refused(scope):
    server = _server(scope)
    scope.stage_motion.take(ACQUISITION)

    assert server._execute("turn_off_illumination", {})["success"] is True


@pytest.mark.parametrize("command", ["get_status", "get_position", "get_channels", "get_objectives"])
def test_readings_are_answered_while_an_acquisition_runs(scope, command):
    server = _server(scope)
    scope.stage_motion.take(ACQUISITION)

    assert server._execute(command, {})["success"] is True


def test_the_last_laser_af_frame_can_be_read_while_an_acquisition_runs(scope):
    server = _server(scope)
    scope.stage_motion.take(ACQUISITION)

    reply = server._execute("acquire_laser_af_image", {"use_last_frame": True})

    assert REFUSED not in str(reply)


def test_stop_live_sent_during_an_acquisition_is_refused_and_the_acquisition_goes_on(scope):
    mpc, finished = _acquisition(scope)
    server = _server(scope, multipoint_controller=mpc, scan_coordinates=mpc.scanCoordinates)
    replies = []
    mpc.callbacks = dataclasses.replace(
        mpc.callbacks, signal_acquisition_start=lambda *_: replies.append(server._execute("stop_live", {}))
    )

    assert mpc.run_acquisition() is True
    _wait_until_done(mpc, finished)

    assert [(reply["success"], reply["error"]) for reply in replies] == [(False, REFUSED)]
    assert mpc.last_end_reason == "completed"
    assert server._execute("stop_live", {})["success"] is True  # accepted again once it has ended


def _description(command):
    """What a client reads about a command: get_schemas gives the first line of the docstring."""
    from control.microscope_control_server import MicroscopeControlServer

    return getattr(MicroscopeControlServer, f"_cmd_{command}")._schema["description"]


@pytest.mark.parametrize("command", list(CHANGES))
def test_a_client_reads_that_the_command_is_refused_while_an_acquisition_runs(command):
    description = _description(command)

    assert description.endswith("."), description  # a whole sentence: the line has to stand alone
    assert "efused while an acquisition runs" in description, description
    assert "never" not in description.lower(), description


def test_a_client_reads_that_turning_the_light_off_is_never_refused():
    description = _description("turn_off_illumination")

    assert description.endswith("."), description
    assert "Never refused" in description, description
