"""A hardware-sequenced burst cannot move the emission filter, so it is set once before the burst. A move the unit
refuses then is not put right at the next channel switch, as it is in the software path: every image of the run
would be taken through the filter that was in place. The run stops and the user is told instead.
"""

import pytest

from control.core.live_controller import LiveController
from control.core.multi_point_worker import MultiPointWorker
from control.serial_peripherals import XLight_Simulation
from squid.filter_wheel_controller.utils import SimulatedFilterWheelController
from tests.control.spinning_disk_test_utils import build_simulated_microscope, enable_spinning_disk, make_channel
from tests.control.test_live_controller_confocal_iris import StuckIlluminationIrisXLight
from tests.control.test_live_controller_emission_wheel import _RecordingWheel
from tests.control.test_MultiPointWorker_sequenced_waits_and_counts import _fov_worker, _told


class _StuckWheel(_RecordingWheel):
    def set_filter_wheel_position(self, positions):
        raise RuntimeError("the wheel did not reach the position")


@pytest.fixture(scope="module")
def simulated_microscope(tmp_path_factory):
    microscope = build_simulated_microscope(tmp_path_factory.mktemp("microscope"))
    yield microscope
    microscope.close()


@pytest.fixture
def scope(simulated_microscope):
    """The module's one simulated microscope (building one waits 1.5 s on its controller); the filter units a
    test gives it are taken away again."""
    addons = simulated_microscope.addons
    before = addons.emission_filter_wheel, addons.xlight
    yield simulated_microscope
    addons.emission_filter_wheel, addons.xlight = before


@pytest.mark.parametrize(
    "unit, taken",
    [
        pytest.param(None, True, id="no unit to move"),
        pytest.param(_RecordingWheel, True, id="a wheel that took the position"),
        pytest.param(_StuckWheel, False, id="a wheel that refused the position"),
        pytest.param(XLight_Simulation, True, id="an X-Light that answered"),
        pytest.param(StuckIlluminationIrisXLight, False, id="an X-Light whose iris does not answer"),
    ],
)
def test_the_live_controller_says_whether_the_filter_unit_took_the_channel(scope, monkeypatch, unit, taken):
    channel = make_channel(filter_position=3)
    if unit is not None and issubclass(unit, XLight_Simulation):
        enable_spinning_disk(monkeypatch, dragonfly=False)
        scope.addons.xlight = unit()
        channel = make_channel()  # the iris values are set for every channel
    elif unit is not None:
        scope.addons.emission_filter_wheel = unit([1])
    live = LiveController(microscope=scope, camera=scope.camera)
    live.enable_channel_auto_filter_switching = True

    assert live.apply_emission_filter(channel) is taken


def test_a_channel_that_asks_for_no_filter_position_asks_nothing_of_the_wheel(scope):
    """A channel's filter position is optional, and a wheel given None raises (this one a TypeError, the Cephla
    wheel a ValueError). The wheel is left where it is, as the X-Light and the Dragonfly are: no move was made,
    so none was refused, and a burst of such channels runs."""
    wheel = SimulatedFilterWheelController(simulate_delays=False)
    wheel.initialize([1])
    wheel.set_filter_wheel_position({1: 5})
    scope.addons.emission_filter_wheel = wheel
    live = LiveController(microscope=scope, camera=scope.camera)
    live.enable_channel_auto_filter_switching = True

    assert live.apply_emission_filter(make_channel()) is True
    assert wheel.get_filter_wheel_position() == {1: 5}


@pytest.mark.parametrize("answer", [True, None], ids=["taken", "no answer"])
def test_a_filter_the_unit_took_lets_the_burst_run(answer):
    w = _fov_worker()
    w.liveController.apply_emission_filter.return_value = answer

    w._acquire_sequenced_stack("A1", "/tmp", 0, af_succeeded=True)

    assert len(w.runs) == 1 and w._burst_dispatcher.submit.called
    w._abort_due_to_error.assert_not_called()


def test_a_filter_the_unit_refused_stops_the_run_before_the_burst_and_tells_the_user():
    """Through _set_up_for_burst, which also sets the filter up before the first position is visited."""
    w = _fov_worker()
    w.liveController.apply_emission_filter.return_value = False
    w.liveController.emission_filter_unit.return_value.name = "ZABER emission filter wheel"
    # The fixture's stand-in runs any burst it is given; the worker's own does not start one after an abort.
    w._run_sequenced_burst = lambda *args: MultiPointWorker._run_sequenced_burst(w, *args)

    w._acquire_sequenced_stack("A1", "/tmp", 0, af_succeeded=True)

    w.microcontroller.seq_run.assert_not_called()
    assert not w._burst_dispatcher.submit.called
    w._abort_due_to_error.assert_called_once()
    assert "'A'" in _told(w) and "ZABER emission filter wheel" in _told(w)
    w.handle_acquisition_abort.assert_called_once()
