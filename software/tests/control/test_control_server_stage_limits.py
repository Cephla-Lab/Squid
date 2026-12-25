"""The control server reports the stage's travel limits.

Before, a client had no way to ask how far the stage may go: a program that plans moves (a script, a driver, an
agent) had to be given the numbers by hand, and they went stale when someone changed them in Preferences.
"""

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


def test_a_change_of_the_limits_is_in_the_next_answer(scope, monkeypatch):
    """Preferences changes the limits while Squid runs (control._def.SOFTWARE_POS_LIMIT is assigned to).

    One server answers before and after the change, as the running Squid's does: limits that the server read once,
    when it was made, would be the old ones in the second answer."""
    server = _server(scope)
    before = _limits(scope, server)
    monkeypatch.setattr(control._def.SOFTWARE_POS_LIMIT, "X_POSITIVE", 42.5)
    monkeypatch.setattr(control._def.SOFTWARE_POS_LIMIT, "Z_NEGATIVE", 0.25)

    limits = _limits(scope, server)

    assert (before["x_mm"]["max"], before["z_mm"]["min"]) != (42.5, 0.25)
    assert limits["x_mm"]["max"] == 42.5
    assert limits["z_mm"]["min"] == 0.25


def test_a_limit_made_wider_is_not_reported_before_the_stage_has_it(scope, monkeypatch):
    """The stage controller is given its limits once, when Squid starts, and Preferences does not send them again.
    Until the restart a move beyond the old limit is still cut short there, so the old limit is the true answer."""
    server = _server(scope)
    before = _limits(scope, server)
    monkeypatch.setattr(control._def.SOFTWARE_POS_LIMIT, "X_POSITIVE", before["x_mm"]["max"] + 5)
    monkeypatch.setattr(control._def.SOFTWARE_POS_LIMIT, "Y_NEGATIVE", before["y_mm"]["min"] - 2)
    monkeypatch.setattr(control._def.SOFTWARE_POS_LIMIT, "Z_POSITIVE", before["z_mm"]["max"] + 1)

    assert _limits(scope, server) == before


def test_the_limits_are_never_wider_than_what_the_stage_was_given(scope):
    config = scope.stage.get_config()

    limits = _limits(scope)

    for name, axis in (("x_mm", config.X_AXIS), ("y_mm", config.Y_AXIS), ("z_mm", config.Z_AXIS)):
        assert axis.MIN_POSITION <= limits[name]["min"] < limits[name]["max"] <= axis.MAX_POSITION


def test_a_client_reads_a_whole_sentence_as_the_commands_description():
    """get_schemas gives the first line of the docstring: it has to stand alone."""
    from control.microscope_control_server import MicroscopeControlServer

    description = MicroscopeControlServer._cmd_get_stage_limits._schema["description"]

    assert description.endswith("."), description
    assert "limits" in description and "millimeters" in description, description
