"""A move to a position outside the stage's travel limits is refused.

Before, move_to and move_relative sent any target on. Nothing below the control server refuses an XY target (see
control.utils.within_travel): the controller's own limit cuts the move short, the simulated stage goes all the way,
and either way the command answered with success. Squid's own planning keeps inside the limits; a client of the
control server was not held to them.
"""

import math

import pytest

import control._def
from tests.control.test_stage_motion_exclusion import _server, scope  # noqa: F401

LIMITS = control._def.SOFTWARE_POS_LIMIT
BEYOND = {
    "x_mm above": ("x_mm", lambda: LIMITS.X_POSITIVE + 50),
    "x_mm below": ("x_mm", lambda: LIMITS.X_NEGATIVE - 1),
    "y_mm above": ("y_mm", lambda: LIMITS.Y_POSITIVE + 0.01),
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


def _the_stage_never_reports_stopped(scope, monkeypatch):
    """The simulated stage reports stopped at once, which gives the stage back after a failed move too. With a
    stage that never does, a refusal that was counted as a failed move keeps the stage for ever."""
    monkeypatch.setattr(scope, "_stage_reports_stopped", lambda: False)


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
def test_a_move_to_a_position_outside_the_limits_is_refused_and_nothing_moves(scope, monkeypatch, case):
    axis, target = BEYOND[case]
    before = _inside(scope)
    _the_stage_never_reports_stopped(scope, monkeypatch)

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
def test_a_relative_move_that_would_end_outside_the_limits_is_refused_and_nothing_moves(scope, monkeypatch, step):
    before = _inside(scope)
    _the_stage_never_reports_stopped(scope, monkeypatch)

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


@pytest.mark.parametrize(
    "at_a_limit",
    [
        lambda: {"x_mm": LIMITS.X_POSITIVE},
        lambda: {"x_mm": LIMITS.X_NEGATIVE},
        lambda: {"y_mm": LIMITS.Y_POSITIVE},
        lambda: {"y_mm": LIMITS.Y_NEGATIVE},
        lambda: {"z_mm": LIMITS.Z_POSITIVE},
        lambda: {"z_mm": LIMITS.Z_NEGATIVE},
    ],
    ids=["x max", "x min", "y max", "y min", "z max", "z min"],
)
def test_the_position_that_squid_reports_at_a_limit_can_be_sent_back(scope, at_a_limit):
    """The stage moves in whole steps: sent to a limit, it reports a position a fraction of a micrometer away from
    it, on either side. A client that sends back what get_position told it must not be refused."""
    _inside(scope)
    server = _server(scope)
    assert server._execute("move_to", at_a_limit())["success"]
    reported = server._execute("get_position", {})["result"]

    sent_back = server._execute("move_to", reported)
    not_moved = server._execute("move_relative", {"dx_mm": 0.0, "dy_mm": 0.0, "dz_mm": 0.0})

    assert sent_back["success"], (reported, sent_back)
    assert not_moved["success"], (reported, not_moved)


ENDS = {
    "x max": ("x_mm", lambda: LIMITS.X_POSITIVE, +1),
    "x min": ("x_mm", lambda: LIMITS.X_NEGATIVE, -1),
    "y max": ("y_mm", lambda: LIMITS.Y_POSITIVE, +1),
    "y min": ("y_mm", lambda: LIMITS.Y_NEGATIVE, -1),
    "z max": ("z_mm", lambda: LIMITS.Z_POSITIVE, +1),
    "z min": ("z_mm", lambda: LIMITS.Z_NEGATIVE, -1),
}


@pytest.mark.parametrize("end", list(ENDS))
def test_a_target_within_the_tolerance_is_sent_to_the_stage_as_the_limit(scope, monkeypatch, end):
    """The controller does not hold the target of an absolute move inside its limits: it stops the motor at the
    limit, and the move then never reports its end. So a target that is taken as "at the limit" goes to the stage
    as the limit itself, never as a position past it."""
    axis, limit, outwards = ENDS[end]
    _inside(scope)
    sent = {}
    for name in ("x", "y", "z"):
        move = getattr(scope, f"move_{name}_to")

        def note_and_move(mm, blocking=True, name=name, move=move):
            sent[f"{name}_mm"] = mm
            return move(mm, blocking=blocking)

        monkeypatch.setattr(scope, f"move_{name}_to", note_and_move)

    answer = _server(scope)._execute("move_to", {axis: limit() + outwards * 0.0005})

    assert answer["success"], answer
    assert sent == {axis: limit()}


def _what_is_sent(scope, monkeypatch):
    """Each absolute move that reaches the microscope, as axis: (target, blocking)."""
    sent = {}
    for name in ("x", "y", "z"):
        move = getattr(scope, f"move_{name}_to")

        def note_and_move(mm, blocking=True, name=name, move=move):
            sent[f"{name}_mm"] = (mm, blocking)
            return move(mm, blocking=blocking)

        monkeypatch.setattr(scope, f"move_{name}_to", note_and_move)
    return sent


def test_a_target_inside_the_limits_is_sent_as_it_was_asked(scope, monkeypatch):
    """Only a target taken as "at the limit" is changed. Any other goes to the stage with every digit it had."""
    inside = _inside(scope)
    asked = {axis: mm + 0.00012345 for axis, mm in inside.items()}
    sent = _what_is_sent(scope, monkeypatch)

    assert _server(scope)._execute("move_to", asked)["success"]

    assert {axis: mm for axis, (mm, _) in sent.items()} == asked


@pytest.mark.parametrize("blocking", [True, False])
def test_every_axis_is_moved_with_the_blocking_that_was_asked(scope, monkeypatch, blocking):
    inside = _inside(scope)
    sent = _what_is_sent(scope, monkeypatch)

    answer = _server(scope)._execute(
        "move_to", {**{axis: mm + 0.1 for axis, mm in inside.items()}, "blocking": blocking}
    )

    assert answer["success"], answer
    assert {axis: asked_blocking for axis, (_, asked_blocking) in sent.items()} == dict.fromkeys(inside, blocking)


@pytest.mark.parametrize("end", list(ENDS))
def test_a_target_at_a_limit_of_preferences_is_sent_as_that_limit(scope, monkeypatch, end):
    """The limit a target is sent as is the one of get_stage_limits: a limit made narrower in Preferences, where
    there is one, and not the wider one the stage was given."""
    axis, limit, outwards = ENDS[end]
    _inside(scope)
    name = {"x_mm": "X", "y_mm": "Y", "z_mm": "Z"}[axis] + ("_POSITIVE" if outwards > 0 else "_NEGATIVE")
    narrower = limit() - outwards * 0.5
    monkeypatch.setattr(LIMITS, name, narrower)
    sent = _what_is_sent(scope, monkeypatch)

    answer = _server(scope)._execute("move_to", {axis: narrower + outwards * 0.0005})

    assert answer["success"], answer
    assert sent == {axis: (narrower, True)}


def test_the_position_that_squid_reports_can_be_sent_back_from_outside_the_limits(scope, monkeypatch):
    """The simulated microscope stands at y = 0 and z = 0 when it is built, outside both limits; a stage without a Z
    of its own reports z = 0 for ever. A client that sends back the position it was given, with one axis changed,
    must get that axis moved."""
    _the_stage_never_reports_stopped(scope, monkeypatch)
    stands = _position(scope)
    assert stands["y_mm"] < LIMITS.Y_NEGATIVE and stands["z_mm"] < LIMITS.Z_NEGATIVE
    x_mm = (LIMITS.X_NEGATIVE + LIMITS.X_POSITIVE) / 2

    answer = _server(scope)._execute("move_to", {**stands, "x_mm": x_mm})

    assert answer["success"], answer
    assert _position(scope) == _at({**stands, "x_mm": x_mm})
    assert scope.stage_motion.holder is None


@pytest.mark.parametrize(
    "beside",
    [lambda mm: mm + 0.0005, lambda mm: math.nextafter(mm, math.inf)],
    ids=["half a micrometer from it", "the next number after it"],
)
def test_a_target_beside_where_the_stage_stands_outside_the_limits_is_refused(scope, monkeypatch, beside):
    """Only the reported position itself is no move. Any other number, outside the limits, is a move there."""
    _the_stage_never_reports_stopped(scope, monkeypatch)
    stands = _position(scope)
    assert stands["y_mm"] < LIMITS.Y_NEGATIVE

    answer = _server(scope)._execute("move_to", {"y_mm": beside(stands["y_mm"])})

    assert not answer["success"]
    assert "outside the stage's travel limits" in answer["error"]
    assert _position(scope) == stands
    assert scope.stage_motion.holder is None


def test_a_relative_step_too_small_to_change_the_position_is_refused_outside_the_limits(scope, monkeypatch):
    """Only move_to leaves an axis alone at its reported position. A relative step is a move, however small: sent
    on, it reaches the controller as a move of no steps, which the controller answers by taking a stage that stands
    outside its own limit to that limit."""
    _the_stage_never_reports_stopped(scope, monkeypatch)
    scope.stage.move_y_to(LIMITS.Y_NEGATIVE - 1)
    stands = _position(scope)
    step = 1e-17
    assert stands["y_mm"] < LIMITS.Y_NEGATIVE and stands["y_mm"] + step == stands["y_mm"]
    steps = []
    monkeypatch.setattr(scope, "move_y", lambda *args, **kwargs: steps.append(args))

    answer = _server(scope)._execute("move_relative", {"dy_mm": step})

    assert not answer["success"], answer
    assert "outside the stage's travel limits" in answer["error"]
    assert steps == []
    assert scope.stage_motion.holder is None


def test_a_move_to_where_the_stage_stands_inside_the_limits_is_sent(scope, monkeypatch):
    """Leaving an axis alone is for one that stands outside the limits. Inside them nothing changed: the stage is
    sent the move, also to where it stands."""
    inside = _inside(scope)
    stands = _position(scope)
    sent = _what_is_sent(scope, monkeypatch)

    assert _server(scope)._execute("move_to", stands)["success"]

    assert sent == {axis: (mm, True) for axis, mm in stands.items()}
    assert set(stands) == set(inside)


def test_a_target_two_micrometers_outside_a_limit_is_still_refused(scope):
    _inside(scope)

    answer = _server(scope)._execute("move_to", {"x_mm": LIMITS.X_POSITIVE + 0.002})

    assert not answer["success"], answer
    assert f"{LIMITS.X_POSITIVE + 0.002:.3f}" in answer["error"], answer  # not "115 is outside ... (5 to 115 mm)"


@pytest.mark.parametrize("command, step", [("move_relative", "dx_mm"), ("move_to", "x_mm")])
def test_where_the_stage_stands_is_read_while_the_stage_is_held(scope, monkeypatch, command, step):
    """A relative move's start, and for move_to the position an axis may be left at. Read before the stage is
    taken, it could be the position before another client's move ended."""
    inside = _inside(scope)
    parameters = {"dx_mm": 0.5} if command == "move_relative" else {"x_mm": inside["x_mm"] + 0.5}
    assert step in parameters
    holders = []
    get_pos = scope.stage.get_pos

    def get_pos_and_note_the_holder():
        holders.append(scope.stage_motion.holder)
        return get_pos()

    monkeypatch.setattr(scope.stage, "get_pos", get_pos_and_note_the_holder)

    assert _server(scope)._execute(command, parameters)["success"]

    assert holders and holders[0] is not None, holders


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
