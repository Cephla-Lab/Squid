"""Time lapse with autofocus on: where each FOV is imaged at the later time points.

The worker goes back to the z each FOV had at the time point before, and the autofocus then starts from there.
A FOV whose autofocus does not run at the later time point (contrast autofocus runs every few FOVs) or fails
(laser autofocus) is imaged from that z as it is, so that z has to be the FOV's focus, not a plane of its stack.
"""

import pytest

from tests.control.test_MultiPointWorker_z_stack_order import _worker


def _time_lapse_worker(order, z_stacking_config, use_piezo=False):
    w = _worker(order, nz=5, z_stacking_config=z_stacking_config, use_piezo=use_piezo)
    w.do_autofocus = True  # perform_autofocus is a double that moves nothing: an autofocus that is skipped
    w.Nt = 3
    w._alignment_widget = None
    w.stage.move_x_to = lambda x_mm: None
    w.stage.move_y_to = lambda y_mm: None
    return w


def _acquire_time_point(w, time_point):
    w.time_point = time_point
    del w.frames[:]
    w._move_to_coordinate_once((10.0, 20.0), "A1", 0)
    w.acquire_at_position("A1", "/tmp", 0)
    return [z for _, _, z in w.frames]


@pytest.mark.parametrize("order", ["CHANNEL FIRST", "Z FIRST"])
@pytest.mark.parametrize("z_stacking_config", ["FROM BOTTOM", "FROM CENTER"])
def test_a_stage_stack_is_imaged_at_the_same_planes_at_every_time_point(order, z_stacking_config):
    w = _time_lapse_worker(order, z_stacking_config)

    first = _acquire_time_point(w, 0)
    second = _acquire_time_point(w, 1)
    third = _acquire_time_point(w, 2)

    assert second == pytest.approx(first)
    assert third == pytest.approx(first)


def test_the_z_kept_for_the_next_time_point_is_the_focus_not_the_stack_bottom():
    w = _time_lapse_worker("CHANNEL FIRST", "FROM CENTER")
    focus_mm = w.stage.z_mm

    _acquire_time_point(w, 0)

    assert w._last_time_point_z_pos[("A1", 0)] == pytest.approx(focus_mm)


def test_a_piezo_stack_keeps_the_stage_z_for_the_next_time_point():
    w = _time_lapse_worker("CHANNEL FIRST", "FROM CENTER", use_piezo=True)
    focus_mm = w.stage.z_mm

    first = _acquire_time_point(w, 0)
    second = _acquire_time_point(w, 1)

    assert w._last_time_point_z_pos[("A1", 0)] == pytest.approx(focus_mm)
    assert second == pytest.approx(first)


def test_nothing_is_kept_without_autofocus_or_for_a_single_time_point():
    w = _time_lapse_worker("CHANNEL FIRST", "FROM CENTER")
    w.do_autofocus = False
    _acquire_time_point(w, 0)
    assert w._last_time_point_z_pos == {}

    w = _time_lapse_worker("CHANNEL FIRST", "FROM CENTER")
    w.Nt = 1
    _acquire_time_point(w, 0)
    assert w._last_time_point_z_pos == {}
