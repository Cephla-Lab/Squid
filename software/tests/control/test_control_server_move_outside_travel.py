"""A move to a position outside the stage's travel limits is refused.

Before, move_to and move_relative sent any target on. Nothing below the control server refuses an XY target (see
control.utils.within_travel): the controller's own limit cuts the move short, the simulated stage goes all the way,
and either way the command answered with success. Squid's own planning keeps inside the limits; a client of the
control server was not held to them.
"""

import pytest

import control._def
from tests.control.test_stage_motion_exclusion import _server, scope  # noqa: F401

LIMITS = control._def.SOFTWARE_POS_LIMIT
BEYOND = {
    "x_mm above": ("x_mm", lambda: LIMITS.X_POSITIVE + 50),
    "x_mm below": ("x_mm", lambda: LIMITS.X_NEGATIVE - 1),
    "y_mm above": ("y_mm", lambda: LIMITS.Y_POSITIVE + 0.001),
    "y_mm below": ("y_mm", lambda: LIMITS.Y_NEGATIVE - 50),
    "z_mm above": ("z_mm", lambda: LIMITS.Z_POSITIVE + 1),
    "z_mm below": ("z_mm", lambda: LIMITS.Z_NEGATIVE - 0.01),
}


def _position(scope):
    pos = scope.stage.get_pos()
    return {"x_mm": pos.x_mm, "y_mm": pos.y_mm, "z_mm": pos.z_mm}


def _at(expected):
    """Equal within a micrometer: the stage moves in whole steps."""
    return pytest.approx(expected, abs=0.001)


def _inside(scope):
    """A position well inside the limits, and the stage put there."""
    inside = {
        "x_mm": (LIMITS.X_NEGATIVE + LIMITS.X_POSITIVE) / 2,
        "y_mm": (LIMITS.Y_NEGATIVE + LIMITS.Y_POSITIVE) / 2,
        "z_mm": (LIMITS.Z_NEGATIVE + LIMITS.Z_POSITIVE) / 2,
    }
    assert _server(scope)._execute("move_to", inside)["success"]
    assert _position(scope) == _at(inside)
    return inside


@pytest.mark.parametrize("case", list(BEYOND))
def test_a_move_to_a_position_outside_the_limits_is_refused_and_nothing_moves(scope, case):
    axis, target = BEYOND[case]
    before = _inside(scope)

    answer = _server(scope)._execute("move_to", {axis: target()})

    assert not answer["success"], answer
    assert answer["error"].startswith("Refused: "), answer
    assert axis in answer["error"] and "travel limits" in answer["error"], answer
    assert _position(scope) == _at(before)
    assert scope.stage_motion.holder is None  # the next command is not refused for a move that never began


def test_a_move_with_one_axis_outside_moves_no_axis(scope):
    before = _inside(scope)

    answer = _server(scope)._execute(
        "move_to", {"x_mm": before["x_mm"] + 1, "y_mm": LIMITS.Y_POSITIVE + 10, "z_mm": before["z_mm"]}
    )

    assert not answer["success"], answer
    assert _position(scope) == _at(before)


@pytest.mark.parametrize(
    "step",
    [
        {"dx_mm": 1000.0},
        {"dy_mm": -1000.0},
        {"dz_mm": 100.0},
        {"dx_mm": 1.0, "dz_mm": -100.0},
    ],
)
def test_a_relative_move_that_would_end_outside_the_limits_is_refused_and_nothing_moves(scope, step):
    before = _inside(scope)

    answer = _server(scope)._execute("move_relative", step)

    assert not answer["success"], answer
    assert answer["error"].startswith("Refused: ") and "travel limits" in answer["error"], answer
    assert _position(scope) == _at(before)
    assert scope.stage_motion.holder is None


def test_a_move_to_the_limit_itself_is_made(scope):
    _inside(scope)

    answer = _server(scope)._execute("move_to", {"x_mm": LIMITS.X_POSITIVE, "y_mm": LIMITS.Y_NEGATIVE})

    assert answer["success"], answer
    assert _position(scope)["x_mm"] == _at(LIMITS.X_POSITIVE)
    assert _position(scope)["y_mm"] == _at(LIMITS.Y_NEGATIVE)


def test_an_axis_that_is_not_moved_is_not_checked(scope, monkeypatch):
    """The stage can stand outside the limits (they were made narrower in Preferences, or it is at the loading
    position): a move of another axis, or a move back inside, is still made."""
    before = _inside(scope)
    monkeypatch.setattr(LIMITS, "X_POSITIVE", before["x_mm"] - 5)  # x now stands above its limit

    moved_y = _server(scope)._execute("move_to", {"y_mm": before["y_mm"] + 1})
    stepped_z = _server(scope)._execute("move_relative", {"dz_mm": 0.1})
    back_inside = _server(scope)._execute("move_to", {"x_mm": before["x_mm"] - 6})

    assert moved_y["success"] and stepped_z["success"] and back_inside["success"], (moved_y, stepped_z, back_inside)
    assert _position(scope)["x_mm"] == _at(before["x_mm"] - 6)


def test_the_refusal_follows_the_limits_of_get_stage_limits(scope, monkeypatch):
    before = _inside(scope)
    monkeypatch.setattr(LIMITS, "X_POSITIVE", before["x_mm"] + 2)
    server = _server(scope)
    assert server._execute("get_stage_limits", {})["result"]["x_mm"]["max"] == before["x_mm"] + 2

    assert server._execute("move_to", {"x_mm": before["x_mm"] + 2})["success"]
    assert not server._execute("move_to", {"x_mm": before["x_mm"] + 2.5})["success"]


@pytest.mark.parametrize("command", ["move_to", "move_relative"])
def test_a_client_reads_that_a_move_outside_the_limits_is_refused(command):
    """get_schemas gives the first line of the docstring: it has to stand alone."""
    from control.microscope_control_server import MicroscopeControlServer

    description = getattr(MicroscopeControlServer, f"_cmd_{command}")._schema["description"]

    assert description.endswith("."), description
    assert "travel limits" in description and "efused" in description, description
