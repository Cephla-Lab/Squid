"""Software trigger: the light goes on only once nothing is left to wait for.

acquire_camera_image waits twice before it triggers: for the previous frame, and for room in the save queue
when saving is behind (up to 30 s). Neither wait may be spent with the sample lit.
"""

import threading
from unittest.mock import MagicMock

import pytest

from control._def import TriggerMode
from control.core.multi_point_worker import MultiPointWorker


def _worker(trigger_mode, saving_is_behind, events):
    """A stand-in for the worker with what acquire_camera_image uses; `events` gets what happens, in order."""
    worker = MagicMock()
    worker.liveController.trigger_mode = trigger_mode
    worker._config_already_applied.return_value = True
    worker._scan_unit_triggers_camera.return_value = False
    worker._frame_wait_timeout_s.return_value = 0.05
    worker.camera.get_total_frame_time.return_value = 1.0  # ms
    worker.camera.get_exposure_time.return_value = 1.0
    worker.camera.get_ready_for_trigger.return_value = True
    worker._ready_for_next_trigger = threading.Event()
    worker._ready_for_next_trigger.set()  # the previous frame has arrived

    worker._backpressure.should_throttle.return_value = saving_is_behind
    worker.abort_requested_fn.return_value = False  # nobody pressed Stop

    def wait_for_capacity():
        events.append("waited for the disk")
        return True

    def send_trigger(illumination_time=None):
        events.append("trigger")
        worker._ready_for_next_trigger.set()  # what the frame callback does when the frame arrives

    worker._backpressure.wait_for_capacity.side_effect = wait_for_capacity
    worker.camera.send_trigger.side_effect = send_trigger
    worker.liveController.turn_on_illumination.side_effect = lambda: events.append("light on")
    worker.liveController.turn_off_illumination.side_effect = lambda: events.append("light off")
    return worker


def _acquire(worker):
    MultiPointWorker.acquire_camera_image(
        worker, config=MagicMock(), file_ID="A1_0_0", current_path="/tmp/x", k=0, region_id="A1", fov=0, config_idx=0
    )


def test_software_trigger_waits_for_the_disk_before_the_light_goes_on():
    events = []
    worker = _worker(TriggerMode.SOFTWARE, saving_is_behind=True, events=events)

    _acquire(worker)

    assert events == ["waited for the disk", "light on", "trigger", "light off"]


def test_software_trigger_with_room_in_the_queue_is_light_trigger_light_off():
    events = []
    worker = _worker(TriggerMode.SOFTWARE, saving_is_behind=False, events=events)

    _acquire(worker)

    assert events == ["light on", "trigger", "light off"]


def test_software_trigger_leaves_the_light_off_when_the_previous_frame_never_came():
    events = []
    worker = _worker(TriggerMode.SOFTWARE, saving_is_behind=False, events=events)
    worker._ready_for_next_trigger.clear()  # the previous frame never arrived

    _acquire(worker)

    worker._abort_due_to_error.assert_called_once()
    assert events == []  # no light, no trigger: the run is aborted with the sample dark


def test_hardware_trigger_never_turns_the_light_on_itself():
    events = []
    worker = _worker(TriggerMode.HARDWARE, saving_is_behind=True, events=events)

    _acquire(worker)

    assert events == ["waited for the disk", "trigger"]
    worker.camera.send_trigger.assert_called_once_with(illumination_time=1.0)


@pytest.mark.parametrize("trigger_mode", [TriggerMode.SOFTWARE, TriggerMode.HARDWARE])
def test_stop_pressed_during_the_wait_for_the_disk_is_followed_by_no_light_and_no_image(trigger_mode):
    # The wait for the disk can take 30 s and does not look at Stop. What comes after it must.
    events = []
    worker = _worker(trigger_mode, saving_is_behind=True, events=events)

    def wait_for_capacity_while_stop_is_pressed():
        events.append("waited for the disk")
        worker.abort_requested_fn.return_value = True
        return True

    worker._backpressure.wait_for_capacity.side_effect = wait_for_capacity_while_stop_is_pressed

    _acquire(worker)

    assert events == ["waited for the disk"]
    worker._abort_due_to_error.assert_not_called()  # a Stop is no error
