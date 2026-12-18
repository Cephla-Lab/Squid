"""A hardware-sequenced burst cannot move the emission filter, so it is set once before the burst. A move the unit
refuses then is not put right at the next channel switch, as it is in the software path: every image of the run
would be taken through the filter that was in place. The run stops and the user is told instead.
"""

from unittest.mock import MagicMock

import pytest

from control.core.live_controller import LiveController
from control.core.multi_point_worker import MultiPointWorker
from control.serial_peripherals import XLight_Simulation
from tests.control.spinning_disk_test_utils import build_simulated_microscope, enable_spinning_disk, make_channel
from tests.control.test_live_controller_confocal_iris import StuckIlluminationIrisXLight
from tests.control.test_live_controller_emission_wheel import _RecordingWheel
from tests.control.test_MultiPointWorker_sequenced_waits_and_counts import _fov_worker
from tests.control.test_MultiPointWorker_sequenced_z_first import A, B


class _StuckWheel(_RecordingWheel):
    def set_filter_wheel_position(self, positions):
        raise RuntimeError("the wheel did not reach the position")


@pytest.fixture
def scope(tmp_path):
    microscope = build_simulated_microscope(tmp_path)
    yield microscope
    microscope.close()


def _live_with_wheel(scope, wheel) -> LiveController:
    scope.addons.emission_filter_wheel = wheel
    live = LiveController(microscope=scope, camera=scope.camera)
    live.enable_channel_auto_filter_switching = True
    return live


# --- the live controller says whether the unit took the channel -----------------------------------------------


def test_a_wheel_that_took_the_position_is_reported_as_set(scope):
    wheel = _RecordingWheel([1])

    assert _live_with_wheel(scope, wheel).apply_emission_filter(make_channel(filter_position=3)) is True
    assert wheel.positions == [{1: 3}]


def test_a_wheel_that_refused_the_position_is_reported_as_not_set(scope):
    assert _live_with_wheel(scope, _StuckWheel([1])).apply_emission_filter(make_channel(filter_position=3)) is False


def test_with_no_unit_to_move_there_is_nothing_to_refuse(scope):
    live = LiveController(microscope=scope, camera=scope.camera)

    assert live.apply_emission_filter(make_channel(filter_position=3)) is True


@pytest.mark.parametrize("xlight, taken", [(XLight_Simulation, True), (StuckIlluminationIrisXLight, False)])
def test_an_x_light_iris_that_does_not_answer_is_reported_as_not_set(tmp_path, monkeypatch, xlight, taken):
    enable_spinning_disk(monkeypatch, dragonfly=False)
    microscope = build_simulated_microscope(tmp_path)
    try:
        microscope.addons.xlight = xlight()
        live = LiveController(microscope=microscope, camera=microscope.camera)

        assert live.apply_emission_filter(make_channel()) is taken
    finally:
        microscope.close()


# --- the worker stops a sequenced run whose filter could not be set ------------------------------------------


def _worker_whose_filter_unit_refuses():
    w = _fov_worker()
    w.liveController.apply_emission_filter.return_value = False
    w.liveController.emission_filter_unit.return_value.name = "ZABER emission filter wheel"
    # The fixture's stand-in runs any burst it is given; the worker's own does not start one after an abort.
    w._run_sequenced_burst = lambda *args: MultiPointWorker._run_sequenced_burst(w, *args)
    return w


def test_a_filter_the_unit_took_lets_the_burst_run():
    w = _fov_worker()
    w.liveController.apply_emission_filter.return_value = True

    w._acquire_sequenced_stack("A1", "/tmp", 0, af_succeeded=True)

    assert len(w.runs) == 1 and w._burst_dispatcher.submit.called
    w._abort_due_to_error.assert_not_called()


def test_a_filter_the_unit_refused_stops_the_run_before_the_burst_and_tells_the_user():
    w = _worker_whose_filter_unit_refuses()

    w._acquire_sequenced_stack("A1", "/tmp", 0, af_succeeded=True)

    w.microcontroller.seq_run.assert_not_called()
    assert not w._burst_dispatcher.submit.called
    w._abort_due_to_error.assert_called_once()
    told = w.callbacks.signal_user_intervention_needed.call_args.args[0]
    assert "'A'" in told and "ZABER emission filter wheel" in told
    w.handle_acquisition_abort.assert_called_once()


def test_the_filter_set_before_the_first_position_is_checked_too():
    """_prepare_sequenced_acquisition sets the camera and the filter up for the first burst through the same
    method, before any position is visited."""
    w = _worker_whose_filter_unit_refuses()

    w._set_up_for_burst([B])

    w._abort_due_to_error.assert_called_once()
    assert "'B'" in w.callbacks.signal_user_intervention_needed.call_args.args[0]
