"""One starter of runs at a time: the Core Service's reserve and release.

With Squid's window, the window has the microscope until an API client reserves it (POST /v1/system/reserve): an API
start before that is refused, and from then on a start from the window's side is refused, until the client releases
it or the person at the window takes it back. Without a window (main_headless.py) nobody else can start a run, and a
start needs no reservation.
"""

import threading
import time
from contextlib import contextmanager

import pytest

import control.microscope
import tests.control.test_stubs as ts
from control.core.multi_point_controller import ACQUISITION_RUNNING, START_IN_PREPARATION
from squid_service import faults as F
from squid_service.faults import FaultError
from squid_service.gui_bridge import GuiBridge
from squid_service.models import AcquisitionRequest, MoveRequest
from squid_service.service import CORE_SERVICE_STARTER, RESERVED_OVER_THE_API, SquidCoreService
from squid_service.state import InstrumentState


class _WindowStandIn(GuiBridge):
    """A window is there, and it does at once what the service asks of it."""

    def __init__(self):
        super().__init__(gui=object())
        self.shown = []  # what the window was told about the reservation, in order
        self.take_back = None  # what its "Take back" button calls

    def sync_yaml_to_widgets(self, yaml_data, yaml_path):
        pass

    def set_acquisition_state(self, yaml_data, running):
        pass

    @contextmanager
    def scan_regions_held(self):
        yield

    def show_reserved(self, reserved):
        self.shown.append(reserved)

    def offer_take_back(self, take_back):
        self.take_back = take_back


@pytest.fixture(scope="module")
def sim_scope():
    scope = control.microscope.Microscope.build_from_global_config(True)
    yield scope
    scope.close()


def _service(sim_scope, tmp_path, window=None):
    mpc = ts.get_test_multi_point_controller(sim_scope)
    return SquidCoreService(
        microscope=sim_scope,
        multipoint_controller=mpc,
        scan_coordinates=mpc.scanCoordinates,
        gui_bridge=window,
        simulation=True,
        job_persist_path=tmp_path / "last_job.json",
        methods_dir=tmp_path / "methods",
    )


@pytest.fixture()
def service(sim_scope, tmp_path):
    """Without a window."""
    return _service(sim_scope, tmp_path)


@pytest.fixture()
def window():
    return _WindowStandIn()


@pytest.fixture()
def windowed(sim_scope, tmp_path, window):
    """With a window."""
    return _service(sim_scope, tmp_path, window)


def _grid(sim_scope, tmp_path, name="out", wells="A1"):
    objective = sim_scope.objective_store.current_objective
    channel = sim_scope.live_controller.get_channels(objective)[0].name
    return AcquisitionRequest(
        grid={"wells": wells, "channels": [channel], "nx": 1, "ny": 1},
        overrides={"output_path": str(tmp_path / name)},
    )


def _events(q):
    seen = []
    while not q.empty():
        seen.append(q.get_nowait())
    return seen


def _state_changes(q):
    return [(e.data["old"], e.data["new"]) for e in _events(q) if e.event == "state_changed"]


def _wrong_state(excinfo):
    fault = excinfo.value.fault
    assert fault.category == F.FaultCategory.PROTOCOL
    assert fault.code == F.PROTOCOL_WRONG_STATE
    return fault.message


# ---- reserve and release ------------------------------------------------------------------------------------------


def test_reserve_and_release(windowed, window):
    q = windowed.events.subscribe()

    assert windowed.reserve() == {"state": "RESERVED", "no_op": False}
    assert windowed.state == InstrumentState.RESERVED
    assert windowed.status()["state"] == "RESERVED"

    assert windowed.release() == {"state": "INITIALIZED", "no_op": False}
    assert windowed.state == InstrumentState.INITIALIZED

    assert _state_changes(q) == [("INITIALIZED", "RESERVED"), ("RESERVED", "INITIALIZED")]
    assert window.shown == [True, False]  # the window shows who has the microscope


def test_reserving_twice_and_releasing_twice_change_nothing(windowed, window):
    windowed.reserve()
    assert windowed.reserve() == {"state": "RESERVED", "no_op": True}
    windowed.release()
    assert windowed.release() == {"state": "INITIALIZED", "no_op": True}

    assert window.shown == [True, False]


def test_commands_work_while_reserved(windowed, sim_scope):
    windowed.reserve()
    x = sim_scope.stage.get_pos().x_mm

    windowed.move(MoveRequest(mode="relative", x=0.01))

    assert sim_scope.stage.get_pos().x_mm == pytest.approx(x + 0.01, abs=1e-3)
    assert windowed.state == InstrumentState.RESERVED


# ---- who may start ------------------------------------------------------------------------------------------------


def test_with_a_window_a_start_needs_the_reservation(windowed, sim_scope, tmp_path):
    regions_before = dict(windowed._scan_coordinates.region_centers)

    with pytest.raises(FaultError) as refused:
        windowed.start_acquisition(_grid(sim_scope, tmp_path))

    assert "reserve" in _wrong_state(refused)
    assert refused.value.fault.detail["current_state"] == "INITIALIZED"
    assert windowed.jobs.active is None and windowed.jobs.last is None  # no job was made
    assert dict(windowed._scan_coordinates.region_centers) == regions_before  # and the window's regions are its own
    assert not (tmp_path / "out").exists()


def test_with_the_reservation_a_run_starts_and_the_microscope_stays_reserved(windowed, sim_scope, tmp_path):
    windowed.reserve()
    q = windowed.events.subscribe()

    handle = windowed.start_acquisition(_grid(sim_scope, tmp_path))
    assert windowed.jobs.wait(handle["job_id"], timeout_s=120.0)

    assert windowed.get_job(handle["job_id"])["outcome"] == "SUCCESS"
    assert windowed.state == InstrumentState.RESERVED  # the next plate needs no new reservation
    changes = _state_changes(q)
    assert changes[0] == ("RESERVED", "ACQUIRING")
    assert changes[-1][1] == "RESERVED"
    assert "INITIALIZED" not in [new for _, new in changes]


def test_without_a_window_a_start_needs_no_reservation(service, sim_scope, tmp_path):
    handle = service.start_acquisition(_grid(sim_scope, tmp_path))
    assert service.jobs.wait(handle["job_id"], timeout_s=120.0)

    assert service.get_job(handle["job_id"])["outcome"] == "SUCCESS"
    assert service.state == InstrumentState.INITIALIZED


def test_without_a_window_a_client_that_reserves_first_runs_too(service, sim_scope, tmp_path):
    service.reserve()

    handle = service.start_acquisition(_grid(sim_scope, tmp_path))
    assert service.jobs.wait(handle["job_id"], timeout_s=120.0)

    assert service.get_job(handle["job_id"])["outcome"] == "SUCCESS"
    assert service.state == InstrumentState.RESERVED
    assert service.release()["state"] == "INITIALIZED"


def test_while_reserved_a_start_from_the_window_s_side_is_refused(windowed):
    windowed.reserve()
    mpc = windowed._mpc

    assert mpc.starts_reserved_for == CORE_SERVICE_STARTER
    assert mpc.run_acquisition() is False  # a tab's Start, Snap Images, the control server, a fluidics step
    assert mpc.last_start_refusal == RESERVED_OVER_THE_API
    assert windowed.state == InstrumentState.RESERVED


def test_after_the_release_the_window_starts_again(windowed):
    windowed.reserve()
    windowed.release()

    assert windowed._mpc.starts_reserved_for is None


# ---- during a run -------------------------------------------------------------------------------------------------


def _wait_for_state(service, state, timeout_s=20.0):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if service.state == state:
            return True
        time.sleep(0.02)
    return False


def test_no_release_during_a_run(windowed, sim_scope, tmp_path):
    windowed.reserve()
    handle = windowed.start_acquisition(_grid(sim_scope, tmp_path, wells="A1:H12"))
    try:
        assert _wait_for_state(windowed, InstrumentState.ACQUIRING)
        with pytest.raises(FaultError) as refused:
            windowed.release()
        assert "ACQUIRING" in _wrong_state(refused)
        assert windowed._mpc.starts_reserved_for == CORE_SERVICE_STARTER
    finally:
        windowed.abort_job(handle["job_id"])
        assert windowed.jobs.wait(handle["job_id"], timeout_s=120.0)

    assert windowed.state == InstrumentState.RESERVED
    assert windowed.release()["state"] == "INITIALIZED"


def test_no_reservation_while_the_window_s_run_is_in_progress(windowed, window, tmp_path):
    """The window's own run: the state reads ACQUIRING from its first image on."""
    mpc = windowed._mpc
    config = windowed._microscope.stage.get_config()
    mpc.scanCoordinates.clear_regions()
    for i in range(40):
        mpc.scanCoordinates.add_single_fov_region(
            f"r{i}", config.X_AXIS.MIN_POSITION + 1 + 0.5 * i, config.Y_AXIS.MIN_POSITION + 1, 1.0
        )
    objective = windowed._microscope.objective_store.current_objective
    mpc.set_selected_configurations([mpc.liveController.get_channels(objective)[0].name])
    mpc.set_NZ(1)
    mpc.set_Nt(1)
    mpc.set_base_path(str(tmp_path))
    mpc.start_new_experiment("window_run")
    assert mpc.run_acquisition() is True
    try:
        assert _wait_for_state(windowed, InstrumentState.ACQUIRING)
        with pytest.raises(FaultError) as refused:
            windowed.reserve()
        assert "ACQUIRING" in _wrong_state(refused)
    finally:
        mpc.request_abort_aquisition()
        mpc.thread.join(60)

    assert mpc.starts_reserved_for is None
    assert window.shown == []


def test_no_reservation_while_the_window_s_run_is_starting(windowed, window, monkeypatch):
    """Before its first image the state still reads INITIALIZED: the controller says that a run is starting."""
    monkeypatch.setattr(windowed._mpc, "_another_acquisition_in_progress", lambda: True)

    with pytest.raises(FaultError) as refused:
        windowed.reserve()

    assert ACQUISITION_RUNNING in _wrong_state(refused)
    assert windowed.state == InstrumentState.INITIALIZED
    assert windowed._mpc.starts_reserved_for is None
    assert window.shown == []


def test_a_refused_start_from_the_window_s_side_does_not_end_the_job_that_is_starting(
    windowed, sim_scope, tmp_path, monkeypatch
):
    """While the API's start is between its job and its run, a start from the window's side (the control server, say)
    is refused and reports its end to everyone who listens. That end is not the API job's."""
    windowed.reserve()
    mpc = windowed._mpc
    real_run = mpc.run_acquisition
    from_the_window = []

    def run_after_a_refused_start_elsewhere(*args, **kwargs):
        other = threading.Thread(target=lambda: from_the_window.append(real_run()))
        other.start()
        other.join(30)
        return real_run(*args, **kwargs)

    monkeypatch.setattr(mpc, "run_acquisition", run_after_a_refused_start_elsewhere)

    handle = windowed.start_acquisition(_grid(sim_scope, tmp_path))
    assert windowed.jobs.wait(handle["job_id"], timeout_s=120.0)

    assert from_the_window == [False]
    job = windowed.get_job(handle["job_id"])
    assert job["outcome"] == "SUCCESS", job
    assert job["result"]["image_count_written"] == 1
    assert windowed.state == InstrumentState.RESERVED


# ---- errors -------------------------------------------------------------------------------------------------------


def test_no_reservation_while_the_window_s_side_prepares_a_start(windowed, window):
    """A tab's Start with a question still open, a control-server command that is building its regions: the run is
    not starting yet for the controller, and it is already the window's."""
    with windowed._mpc.preparing_a_start():
        with pytest.raises(FaultError) as refused:
            windowed.reserve()

    assert START_IN_PREPARATION in _wrong_state(refused)
    assert windowed.state == InstrumentState.INITIALIZED
    assert windowed._mpc.starts_reserved_for is None
    assert window.shown == []
    assert windowed.reserve()["state"] == "RESERVED"  # the preparation is over


def test_no_reservation_while_the_window_is_in_a_workflow_or_a_fluidics_protocol(windowed, window):
    """Between two of its runs nothing runs: a reservation made then would take the rest of the series away."""
    windowed._mpc.reservation_blocker = lambda: "a workflow is running in Squid's window"

    with pytest.raises(FaultError) as refused:
        windowed.reserve()

    assert _wrong_state(refused) == "Refused: a workflow is running in Squid's window"
    assert windowed.state == InstrumentState.INITIALIZED
    assert windowed._mpc.starts_reserved_for is None
    assert window.shown == []


def test_a_reset_and_a_release_at_the_same_moment_agree(windowed, window, monkeypatch):
    """Before, a release that had read ERROR and a reset that had read "reserved" each finished their half: the state
    read RESERVED with nothing reserved, the window showed no bar, and a start was told to reserve first."""
    windowed.reserve()
    windowed._state.transition(InstrumentState.ERROR)
    in_release, go_on = threading.Event(), threading.Event()
    real_release_starts = windowed._mpc.release_starts

    def release_starts():  # the release has checked the state and has not changed anything yet
        in_release.set()
        go_on.wait(10)
        real_release_starts()

    monkeypatch.setattr(windowed._mpc, "release_starts", release_starts)
    releaser = threading.Thread(target=windowed.release)
    releaser.start()
    assert in_release.wait(10)
    real_transition = windowed._state.transition

    def transition(new):  # a reset that got this far lets the release finish before its own last step
        if new == InstrumentState.RESERVED:
            go_on.set()
            releaser.join(10)
        real_transition(new)

    monkeypatch.setattr(windowed._state, "transition", transition)
    try:
        with pytest.raises(FaultError) as refused:
            windowed.reset()
    finally:
        go_on.set()
        releaser.join(10)

    assert "in flight" in _wrong_state(refused)  # asked again after the release, the reset works
    assert windowed._mpc.starts_reserved_for is None
    assert windowed.state == InstrumentState.ERROR
    assert window.shown == [True, False]
    assert windowed.reset()["state"] == "INITIALIZED"


def test_the_reservation_outlives_an_error_and_its_reset(windowed):
    windowed.reserve()
    windowed._state.transition(InstrumentState.ERROR)  # a run that failed

    assert windowed.reset()["state"] == "RESERVED"
    assert windowed._mpc.starts_reserved_for == CORE_SERVICE_STARTER


def test_a_release_in_the_error_state_gives_the_microscope_back(windowed, window):
    windowed.reserve()
    windowed._state.transition(InstrumentState.ERROR)

    assert windowed.release() == {"state": "ERROR", "no_op": False}
    assert windowed._mpc.starts_reserved_for is None
    assert windowed.reset()["state"] == "INITIALIZED"
    assert window.shown == [True, False]


def test_reset_from_reserved_changes_nothing(windowed):
    windowed.reserve()

    assert windowed.reset()["no_op"] is True
    assert windowed.state == InstrumentState.RESERVED


def test_no_reservation_in_the_error_state(windowed):
    windowed._state.transition(InstrumentState.ERROR)

    with pytest.raises(FaultError) as refused:
        windowed.reserve()

    assert "ERROR" in _wrong_state(refused)


# ---- the window takes it back -------------------------------------------------------------------------------------


def test_the_window_is_offered_its_take_back_button(windowed, window):
    assert window.take_back == windowed.take_back_for_the_window


def test_the_window_takes_the_microscope_back(windowed, window):
    windowed.reserve()
    q = windowed.events.subscribe()

    assert windowed.take_back_for_the_window() is None  # None: done

    assert windowed.state == InstrumentState.INITIALIZED
    assert windowed._mpc.starts_reserved_for is None
    assert _state_changes(q) == [("RESERVED", "INITIALIZED")]  # a client that listens learns of it
    assert window.shown == [True, False]


def test_after_the_take_back_the_client_must_reserve_again(windowed, sim_scope, tmp_path):
    windowed.reserve()
    windowed.take_back_for_the_window()

    with pytest.raises(FaultError) as refused:
        windowed.start_acquisition(_grid(sim_scope, tmp_path))

    assert "reserve" in _wrong_state(refused)


def test_the_window_cannot_take_it_back_during_a_run(windowed, sim_scope, tmp_path):
    windowed.reserve()
    handle = windowed.start_acquisition(_grid(sim_scope, tmp_path, wells="A1:H12"))
    try:
        assert _wait_for_state(windowed, InstrumentState.ACQUIRING)
        answer = windowed.take_back_for_the_window()
        # The window has no Stop for every run that the API started (a grid has none): do not send the person to one
        assert answer == (
            "A run that was started over the API is in progress. Take the microscope back when it has ended, or was "
            "stopped over the API."
        )
        assert windowed._mpc.starts_reserved_for == CORE_SERVICE_STARTER
    finally:
        windowed.abort_job(handle["job_id"])
        assert windowed.jobs.wait(handle["job_id"], timeout_s=120.0)


# ---- initialize ---------------------------------------------------------------------------------------------------


def test_initialize_keeps_the_window_from_starting_a_run_until_it_is_done(windowed, sim_scope, monkeypatch):
    """Before, a run started in the window during the probes was under way when initialize put INITIALIZED back."""
    mpc = windowed._mpc
    during = []

    def probe():
        during.append((mpc.starts_reserved_for, mpc.start_reservation_refusal(None)))
        return (1, 1)

    monkeypatch.setattr(sim_scope.camera, "get_resolution", probe)
    windowed._state.transition(InstrumentState.ERROR)

    assert windowed.initialize()["state"] == "INITIALIZED"

    assert during == [(CORE_SERVICE_STARTER, "the microscope is being initialized over the API")]
    assert mpc.starts_reserved_for is None  # given back


def test_initialize_is_refused_while_the_window_s_run_is_starting(windowed, monkeypatch):
    windowed._state.transition(InstrumentState.ERROR)
    monkeypatch.setattr(windowed._mpc, "_another_acquisition_in_progress", lambda: True)

    with pytest.raises(FaultError) as refused:
        windowed.initialize()

    assert ACQUISITION_RUNNING in _wrong_state(refused)
    assert windowed.state == InstrumentState.ERROR
    assert windowed._mpc.starts_reserved_for is None


def test_initialize_is_refused_while_the_window_is_in_a_workflow(windowed):
    """With a home it would move the stage between two runs of the series."""
    windowed._state.transition(InstrumentState.ERROR)
    windowed._mpc.reservation_blocker = lambda: "a workflow is running in Squid's window"

    with pytest.raises(FaultError) as refused:
        windowed.initialize()

    assert "a workflow is running" in _wrong_state(refused)
    assert windowed.state == InstrumentState.ERROR
    assert windowed._mpc.starts_reserved_for is None


def test_initialize_while_reserved_ends_reserved(windowed):
    windowed.reserve()

    assert windowed.initialize(home=False)["no_op"] is True
    windowed._state.transition(InstrumentState.ERROR)
    assert windowed.initialize()["state"] == "RESERVED"
    assert windowed._mpc.starts_reserved_for == CORE_SERVICE_STARTER


# ---- the end of the program ---------------------------------------------------------------------------------------


def test_no_reservation_once_the_service_shuts_down(windowed):
    windowed.shut_down()

    with pytest.raises(FaultError) as refused:
        windowed.reserve()

    assert "shutting down" in _wrong_state(refused)
