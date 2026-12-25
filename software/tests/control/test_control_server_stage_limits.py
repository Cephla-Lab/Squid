"""The control server reports the stage's travel limits.

Before, a client had no way to ask how far the stage may go: a program that plans moves (a script, a driver, an
agent) had to be given the numbers by hand, and they went stale when someone changed them in Preferences.
"""

import pytest

import control._def
from tests.control.test_stage_motion_exclusion import _server, scope  # noqa: F401


def _limits(scope, server=None):
    answer = (server or _server(scope))._execute("get_stage_limits", {})
    assert answer["success"], answer
    return answer["result"]


def test_the_limits_are_the_software_position_limits_of_each_axis(scope):
    limits = control._def.SOFTWARE_POS_LIMIT

    assert _limits(scope) == {
        "x_mm": {"min": limits.X_NEGATIVE, "max": limits.X_POSITIVE},
        "y_mm": {"min": limits.Y_NEGATIVE, "max": limits.Y_POSITIVE},
        "z_mm": {"min": limits.Z_NEGATIVE, "max": limits.Z_POSITIVE},
    }


def test_the_limits_have_the_axes_of_get_position(scope):
    """A client compares a position with the limits key by key."""
    position = _server(scope)._execute("get_position", {})["result"]

    assert set(_limits(scope)) == set(position)


# each end of each axis: (the axis in the answer, "min" or "max", its name in control._def, the direction outwards)
ENDS = {
    "x max": ("x_mm", "max", "X_POSITIVE", +1),
    "x min": ("x_mm", "min", "X_NEGATIVE", -1),
    "y max": ("y_mm", "max", "Y_POSITIVE", +1),
    "y min": ("y_mm", "min", "Y_NEGATIVE", -1),
    "z max": ("z_mm", "max", "Z_POSITIVE", +1),
    "z min": ("z_mm", "min", "Z_NEGATIVE", -1),
}


@pytest.mark.parametrize("end", list(ENDS))
def test_a_limit_made_narrower_is_in_the_next_answer(scope, monkeypatch, end):
    """Preferences changes the limits while Squid runs (control._def.SOFTWARE_POS_LIMIT is assigned to).

    One server answers before and after the change, as the running Squid's does: limits that the server read once,
    when it was made, would be the old ones in the second answer."""
    axis, which, name, outwards = ENDS[end]
    server = _server(scope)
    before = _limits(scope, server)
    narrower = before[axis][which] - outwards * 0.5
    monkeypatch.setattr(control._def.SOFTWARE_POS_LIMIT, name, narrower)

    limits = _limits(scope, server)

    assert limits[axis][which] == narrower
    assert {key: value for key, value in limits.items() if key != axis} == {
        key: value for key, value in before.items() if key != axis
    }


@pytest.mark.parametrize("end", list(ENDS))
def test_a_limit_made_wider_is_not_reported_before_the_stage_has_it(scope, monkeypatch, end):
    """The stage controller is given its limits when Squid starts, and Preferences does not send them again. Until
    the next start a move beyond the old limit still stops there, so the old limit is the true answer."""
    _, _, name, outwards = ENDS[end]
    server = _server(scope)
    before = _limits(scope, server)
    wider = getattr(control._def.SOFTWARE_POS_LIMIT, name) + outwards * 0.5
    monkeypatch.setattr(control._def.SOFTWARE_POS_LIMIT, name, wider)

    assert _limits(scope, server) == before


def test_the_limits_are_never_wider_than_what_the_stage_was_given(scope):
    config = scope.stage.get_config()

    limits = _limits(scope)

    for name, axis in (("x_mm", config.X_AXIS), ("y_mm", config.Y_AXIS), ("z_mm", config.Z_AXIS)):
        assert axis.MIN_POSITION <= limits[name]["min"] < limits[name]["max"] <= axis.MAX_POSITION


@pytest.mark.parametrize("end", list(ENDS))
def test_the_limits_are_those_that_this_microscopes_stage_was_given(scope, monkeypatch, end):
    """A stage's own configuration is what its controller was sent. The configuration file read again can be
    another one by then."""
    axis, which, _, outwards = ENDS[end]
    given = scope.stage.get_config()
    name = axis[0].upper() + "_AXIS"
    side = "MAX_POSITION" if which == "max" else "MIN_POSITION"
    narrower = getattr(getattr(given, name), side) - outwards * 0.25
    of_this_stage = given.model_copy(update={name: getattr(given, name).model_copy(update={side: narrower})})
    monkeypatch.setattr(scope.stage, "get_config", lambda: of_this_stage)

    assert _limits(scope)[axis][which] == narrower


def test_a_client_reads_a_whole_sentence_as_the_commands_description():
    """get_schemas gives the first line of the docstring: it has to stand alone."""
    from control.microscope_control_server import MicroscopeControlServer

    description = MicroscopeControlServer._cmd_get_stage_limits._schema["description"]

    assert description.endswith("."), description
    assert "limits" in description and "millimeters" in description, description
