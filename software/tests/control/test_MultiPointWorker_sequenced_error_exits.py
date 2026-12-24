"""Ways out of a hardware-sequenced stack that are not the controller's word: an error on its way up.

The worker and its channels are the Z FIRST tests' (a bare MultiPointWorker whose burst runner is replaced).
"""

from unittest.mock import MagicMock

import pytest

from tests.control.test_MultiPointWorker_sequenced_z_first import DZ_UM, START_UM, A, B, _worker


def _from_center_worker_on_its_way_into_a_stack():
    """The fixture's worker on acquire_at_position's way in (From Center, piezo). prepare_z_stack() is replaced by
    the piezo move it makes: half a stack down from the centre the FOV is anchored at."""
    w = _worker([A, B], "CHANNEL FIRST")
    w._sequence_unresolved = False
    w.use_piezo = True
    w.z_stacking_config = "FROM CENTER"
    w._timepoint_fov_count = 0
    w.perform_autofocus = MagicMock(return_value=True)

    def down_half_a_stack():
        w.z_piezo_um = START_UM - DZ_UM
        w.piezo.move_to(w.z_piezo_um)

    w.prepare_z_stack = down_half_a_stack

    def climb(steps_taken):
        w.z_piezo_um += DZ_UM
        w.piezo.move_to(w.z_piezo_um)

    w.move_z_back_after_stack = MagicMock(side_effect=climb)
    return w


def test_a_stack_that_ends_on_an_error_puts_the_piezo_back_at_the_centre():
    """An error out of the stack (here the camera is gone when the burst is given up, after the controller's run
    failed two planes up) used to skip the move back: the piezo stayed off the plane the FOV was anchored at while
    the cache said otherwise, and the next acquisition started from there. The error still ends the run."""
    w = _from_center_worker_on_its_way_into_a_stack()

    def fail_two_planes_up(captures, stack_start, channel):
        w.piezo.move_to(START_UM + DZ_UM)  # where the controller's failed run left it
        raise RuntimeError("the camera is gone")

    w._run_sequenced_burst = fail_two_planes_up

    with pytest.raises(RuntimeError, match="the camera is gone"):
        w.acquire_at_position("A1", "/tmp", 0)

    assert w.piezo.position == pytest.approx(START_UM)
    assert w.z_piezo_um == pytest.approx(START_UM)
    w.move_z_back_after_stack.assert_called_once_with(0)
    assert w._timepoint_fov_count == 0


def test_a_piezo_that_cannot_be_put_back_does_not_hide_the_stacks_error():
    w = _from_center_worker_on_its_way_into_a_stack()

    def fail(captures, stack_start, channel):
        w.piezo.move_to = MagicMock(side_effect=OSError("the controller is gone"))
        raise RuntimeError("the camera is gone")

    w._run_sequenced_burst = fail

    with pytest.raises(RuntimeError, match="the camera is gone"):
        w.acquire_at_position("A1", "/tmp", 0)

    logged = " ".join(str(call) for call in w._log.error.call_args_list)
    assert "the controller is gone" in logged and "the camera is gone" in logged


def test_a_stack_that_ends_on_an_error_under_a_controller_that_did_not_stop_leaves_the_piezo_alone():
    """The piezo is the controller's until its word comes, on this way out as on every other."""
    w = _from_center_worker_on_its_way_into_a_stack()
    w.microcontroller.reported_idle_since_last_command.return_value = False

    moves_at_the_error = []

    def fail_unresolved(captures, stack_start, channel):
        w._sequence_unresolved = True
        moves_at_the_error.append(w.piezo._mc.set_piezo_um.call_count)
        raise RuntimeError("the camera is gone")

    w._run_sequenced_burst = fail_unresolved

    with pytest.raises(RuntimeError, match="the camera is gone"):
        w.acquire_at_position("A1", "/tmp", 0)

    assert [w.piezo._mc.set_piezo_um.call_count] == moves_at_the_error
    w.move_z_back_after_stack.assert_not_called()
