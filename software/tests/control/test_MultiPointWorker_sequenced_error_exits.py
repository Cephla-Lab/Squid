"""Ways out of a hardware-sequenced stack that are not the controller's word: an error on its way up, and the wait
for a controller that was told to stop.

The worker and its channels are the Z FIRST tests' (a bare MultiPointWorker whose burst runner is replaced).
"""

import threading
from unittest.mock import MagicMock

import pytest

from control.core.multi_point_worker import MultiPointWorker
from control.core.pending_captures import PendingCaptures
from control.sequencer_program import SeqError, SeqState, SequencerStatus
from tests.control.test_MultiPointWorker_sequenced_z_first import DZ_UM, START_UM, A, B, _channel, _worker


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


def _flat_worker_whose_burst_raises():
    """One plane (a flat program, which drives no axis) and a burst that ends on an error."""
    w = _worker([A, B], "CHANNEL FIRST", nz=1)
    w.z_stacking_config = "FROM CENTER"
    w.move_z_back_after_stack = MagicMock()

    def fail(captures, stack_start, channel):
        raise RuntimeError("the camera is gone")

    w._run_sequenced_burst = fail
    return w


def test_an_error_out_of_a_flat_burst_leaves_the_piezo_alone():
    """A flat program never moved the piezo, so an error out of it has nothing to put back: no move, no climb, and
    no word of a restore in the log. The error still ends the run."""
    w = _flat_worker_whose_burst_raises()
    moves_before = w.piezo._mc.set_piezo_um.call_count

    with pytest.raises(RuntimeError, match="the camera is gone"):
        w._acquire_sequenced_stack("A1", "/tmp", 0, af_succeeded=True)

    assert w.piezo._mc.set_piezo_um.call_count == moves_before
    assert w.z_piezo_um == START_UM
    w.move_z_back_after_stack.assert_not_called()
    w._log.error.assert_not_called()


def test_an_error_out_of_a_flat_burst_on_a_system_without_a_piezo_is_the_only_error():
    """Without a piezo there is no piezo position to read and no piezo to move: the stack's error ends the run as it
    is, with no failed restore reported beside it."""
    w = _flat_worker_whose_burst_raises()
    w.use_piezo = False
    w.piezo = None
    del w.z_piezo_um  # the worker gives it a value only on a system with a piezo

    with pytest.raises(RuntimeError, match="the camera is gone"):
        w._acquire_sequenced_stack("A1", "/tmp", 0, af_succeeded=True)

    w._log.error.assert_not_called()


def test_the_wait_for_a_cancelled_single_channel_burst_is_sized_on_the_channel_that_ran():
    """After a cancel the controller still finishes the exposure in flight, so the host waits one exposure step
    (plus the return move's wait and a margin) for its word. A Z FIRST burst runs one channel: the step that can be
    in flight is that channel's, not the longest of the program - a 5 ms channel's burst beside a 2 s channel was
    given 2 s more before the controller was called gone."""
    slow = _channel("slow", exposure_ms=2000)
    w = _worker([A, slow], "Z FIRST")
    w._run_sequenced_burst = MultiPointWorker._run_sequenced_burst.__get__(w)
    w._ready_for_next_trigger = threading.Event()
    w._ready_for_next_trigger.set()
    w._image_callback_idle = threading.Event()
    w._image_callback_idle.set()
    w._pending_captures = PendingCaptures()
    w._sequence_unresolved = False
    w._frame_wait_timeout_s = lambda: 0.001
    w._sleep = lambda seconds: None
    w._ensure_uploaded(w._burst_program())

    def overrun(timeout):
        raise TimeoutError("the hardware sequence did not finish")

    w._wait_for_sequence = overrun
    w.microcontroller.reported_idle_since_last_command.return_value = True  # its word comes at once: no real wait
    w.microcontroller.seq_status = SequencerStatus(SeqState.DONE, SeqError.CANCELED, 0, 0)
    waits = {}
    for channel in (0, 1, None):
        w.microcontroller.seq_cancel.side_effect = lambda: waits.__setitem__(channel, w._overdue_cancel_wait_s())
        w._run_sequenced_burst([MagicMock()], 1000, channel)

    assert waits[1] - waits[0] == pytest.approx((2000 - 5) / 1000)
    assert waits[None] == waits[1], "a burst of every channel can have the longest step in flight"
