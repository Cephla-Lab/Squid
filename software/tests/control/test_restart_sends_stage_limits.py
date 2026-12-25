"""The stage is given its travel limits at every start, the restart from inside Squid too.

Squid restarts itself after a change in Preferences that needs it. That restart keeps the controller as it is
(--skip-init: no reset, no homing), with the travel limits of the session before, and it skipped sending the limits
as well. A limit changed in Preferences was then in Squid (what it plans with, what it tells a client) and not in
the stage: one made wider still stopped the stage at the old place, one made narrower did not stop it at the new.
"""

import pytest

import control.microscope
from control.microcontroller import Microcontroller


@pytest.fixture
def limits_sent(monkeypatch):
    """Every limit that is sent to the controller, as (limit code, microsteps)."""
    sent = []
    set_lim = Microcontroller.set_lim

    def note_and_send(self, limit_code, usteps):
        sent.append((limit_code, usteps))
        return set_lim(self, limit_code, usteps)

    monkeypatch.setattr(Microcontroller, "set_lim", note_and_send)
    return sent


def _limits_sent_at_a_start(limits_sent, skip_init):
    limits_sent.clear()
    scope = control.microscope.Microscope.build_from_global_config(True, skip_init=skip_init)
    scope.close()
    return sorted(limits_sent)


def test_the_restart_from_inside_squid_sends_the_limits_of_a_full_start(limits_sent):
    at_a_full_start = _limits_sent_at_a_start(limits_sent, skip_init=False)
    at_a_restart = _limits_sent_at_a_start(limits_sent, skip_init=True)

    assert len(at_a_full_start) == 6  # both ends of X, Y and Z
    assert at_a_restart == at_a_full_start


def test_each_end_of_each_axis_is_sent_its_own_limit_at_a_restart(monkeypatch):
    """What the stage is asked for is compared with the configuration, and not only with another start."""
    from squid.stage.cephla import CephlaStage

    asked = {}
    set_limits = CephlaStage.set_limits

    def note_and_set(self, **limits):
        asked.update(limits)
        return set_limits(self, **limits)

    monkeypatch.setattr(CephlaStage, "set_limits", note_and_set)
    scope = control.microscope.Microscope.build_from_global_config(True, skip_init=True)
    try:
        config = scope.stage.get_config()
    finally:
        scope.close()

    assert asked == {
        "x_pos_mm": config.X_AXIS.MAX_POSITION,
        "x_neg_mm": config.X_AXIS.MIN_POSITION,
        "y_pos_mm": config.Y_AXIS.MAX_POSITION,
        "y_neg_mm": config.Y_AXIS.MIN_POSITION,
        "z_pos_mm": config.Z_AXIS.MAX_POSITION,
        "z_neg_mm": config.Z_AXIS.MIN_POSITION,
    }
    assert len(set(asked.values())) == 6  # or a limit sent to the wrong end could not be told from the right one


def test_a_z_lift_is_sent_its_travel_at_a_restart(limits_sent, monkeypatch):
    """On a lift system the controller's Z is the lift under the stage (the focus Z is a stage of its own). Its travel
    is the only Z limit the controller gets, at a restart as at a full start."""
    import control._def

    monkeypatch.setattr(control._def, "USE_PI_FOCUS_STAGE", True, raising=False)
    monkeypatch.setattr(control._def, "SIMULATE_PI_FOCUS_STAGE", True, raising=False)
    monkeypatch.setattr(control._def, "USE_Z_LIFT_STAGE", True, raising=False)
    limits_sent.clear()
    scope = control.microscope.Microscope.build_from_global_config(True, skip_init=True)
    try:
        lift = scope.z_lift
        travel_in_microsteps = sorted(lift._axis.convert_real_units_to_ustep(mm) for mm in (lift.min_mm, lift.max_mm))
    finally:
        scope.close()

    z_codes = (control._def.LIMIT_CODE.Z_POSITIVE, control._def.LIMIT_CODE.Z_NEGATIVE)
    assert sorted(usteps for code, usteps in limits_sent if code in z_codes) == travel_in_microsteps
    assert sorted(code for code, _ in limits_sent if code in z_codes) == sorted(z_codes)


def test_the_restart_from_inside_squid_still_homes_nothing(limits_sent, monkeypatch):
    """Only the limits are new at a restart: nothing is homed. (The controller itself moves a Z that stands outside a
    Z limit to that limit as soon as it has the limit, as it does after the homing of a full start.)"""
    homed = []
    monkeypatch.setattr(control.microscope.Microscope, "home_xyz", lambda self, **_kwargs: homed.append(True))

    _limits_sent_at_a_start(limits_sent, skip_init=True)

    assert homed == []


def test_a_focus_stage_of_its_own_is_fenced_after_a_restart_too(monkeypatch):
    """The PI focus stage's controller is set back to its whole travel each time Squid connects to it. Only the
    limits that Squid sends after that fence it: without them a restart left Z with no limit at all."""
    import control._def

    monkeypatch.setattr(control._def, "USE_PI_FOCUS_STAGE", True, raising=False)
    monkeypatch.setattr(control._def, "SIMULATE_PI_FOCUS_STAGE", True, raising=False)
    scope = control.microscope.Microscope.build_from_global_config(True, skip_init=True)
    try:
        z = scope.stage.get_config().Z_AXIS
        scope.stage.home(x=False, y=False, z=True, theta=False)  # a restart leaves it unreferenced

        scope.stage.move_z_to(z.MAX_POSITION + 1.0)

        assert scope.stage.get_pos().z_mm <= z.MAX_POSITION + 1e-6
    finally:
        scope.close()
