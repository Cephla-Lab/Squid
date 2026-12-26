"""One starter of runs at a time: MultiPointController.reserve_starts().

While starts are reserved for one starter, a start from anyone else is refused in the same step every start passes
(the hold of the stage), whichever door it came through: a tab's button, Snap Images, the control server, a fluidics
imaging step. The Core Service reserves for an API client (POST /v1/system/reserve).
"""

import dataclasses
import threading
from unittest.mock import patch

import pytest

import control._def
import control.microscope
import tests.control.test_stubs as ts
from control.core.multi_point_controller import ACQUISITION_RUNNING, START_IN_PREPARATION, NoOpCallbacks
from control.microscope_control_server import MicroscopeControlServer

RESERVED = "the microscope is reserved over the API"


@pytest.fixture
def scope():
    scope = control.microscope.Microscope.build_from_global_config(True)
    yield scope
    scope.close()


def _acquisition(scope):
    """A multipoint controller on scope with one FOV and one channel; ends counts the reported ends of a run."""
    control._def.MERGE_CHANNELS = False
    finished = threading.Event()
    ends = []

    def acquisition_finished():
        ends.append(True)
        finished.set()

    callbacks = dataclasses.replace(NoOpCallbacks, signal_acquisition_finished=acquisition_finished)
    mpc = ts.get_test_multi_point_controller(microscope=scope, callbacks=callbacks)
    config = scope.stage.get_config()
    mpc.scanCoordinates.add_single_fov_region(
        "one",
        center_x=config.X_AXIS.MIN_POSITION + 1.0,
        center_y=config.Y_AXIS.MIN_POSITION + 1.0,
        center_z=config.Z_AXIS.MIN_POSITION + 1.0,
    )
    objective = scope.objective_store.current_objective
    mpc.set_selected_configurations([mpc.liveController.get_channels(objective)[0].name])
    return mpc, finished, ends


def _wait_until_done(mpc, finished):
    assert finished.wait(30)
    mpc.thread.join(10)


def test_nothing_is_reserved_until_someone_reserves(scope):
    mpc, _, _ = _acquisition(scope)

    assert mpc.starts_reserved_for is None
    assert mpc.start_reservation_refusal(None) is None
    assert mpc.start_reservation_refusal("api") is None


def test_a_start_from_anyone_else_is_refused_with_the_reservations_reason(scope):
    mpc, finished, ends = _acquisition(scope)
    assert mpc.reserve_starts("api", RESERVED) is None

    assert mpc.run_acquisition() is False

    assert mpc.last_start_refusal == RESERVED
    assert mpc.last_end_reason == "failed_to_start"
    assert scope.stage_motion.holder is None  # the stage is given back
    assert mpc.thread is None  # nothing ran
    assert ends == [True]  # the caller is told, as for any refused start: its buttons come back


def test_snap_images_is_refused_too(scope):
    mpc, _, _ = _acquisition(scope)
    mpc.reserve_starts("api", RESERVED)

    assert mpc.run_acquisition(acquire_current_fov=True) is False
    assert mpc.last_start_refusal == RESERVED


def test_the_one_who_reserved_starts_a_run(scope):
    mpc, finished, _ = _acquisition(scope)
    mpc.reserve_starts("api", RESERVED)

    assert mpc.run_acquisition(starter="api") is True
    _wait_until_done(mpc, finished)

    assert mpc.last_end_reason == "completed"
    assert mpc.starts_reserved_for == "api"  # a run does not end the reservation


def test_a_caller_can_ask_before_it_changes_anything(scope):
    mpc, _, _ = _acquisition(scope)
    mpc.reserve_starts("api", RESERVED)

    assert mpc.start_reservation_refusal(None) == RESERVED
    assert mpc.start_reservation_refusal("the control server") == RESERVED
    assert mpc.start_reservation_refusal("api") is None


def test_after_the_release_anyone_starts_again(scope):
    mpc, finished, _ = _acquisition(scope)
    mpc.reserve_starts("api", RESERVED)
    mpc.release_starts()

    assert mpc.starts_reserved_for is None
    assert mpc.run_acquisition() is True
    _wait_until_done(mpc, finished)


def test_no_reservation_while_a_run_is_in_progress(scope):
    mpc, finished, _ = _acquisition(scope)
    running, go_on = threading.Event(), threading.Event()
    real_log = mpc._start_per_acquisition_log

    def slow_log():  # the start holds the stage here, before it marks itself starting
        running.set()
        go_on.wait(30)
        real_log()

    with patch.object(mpc, "_start_per_acquisition_log", new=slow_log):
        starter = threading.Thread(target=mpc.run_acquisition)
        starter.start()
        assert running.wait(10)
        try:
            refusal = mpc.reserve_starts("api", RESERVED)
            reserved_meanwhile = mpc.starts_reserved_for
        finally:
            go_on.set()
            starter.join(30)
    _wait_until_done(mpc, finished)

    assert refusal == ACQUISITION_RUNNING
    assert reserved_meanwhile is None  # refused means not reserved: the run's owner starts the next one
    assert mpc.last_end_reason == "completed"  # and the run was left alone


def test_a_start_that_takes_the_stage_after_the_reservation_is_refused(scope):
    """The two orders of one race: whoever is second sees the first. Here the reservation is first."""
    mpc, _, _ = _acquisition(scope)
    seen = []
    real_take = scope.stage_motion.take

    def take_after_the_reservation(reason):
        seen.append(mpc.reserve_starts("api", RESERVED))  # lands just before this start takes the stage
        return real_take(reason)

    with patch.object(scope.stage_motion, "take", new=take_after_the_reservation):
        started = mpc.run_acquisition()

    assert seen == [None]
    assert started is False
    assert mpc.last_start_refusal == RESERVED
    assert scope.stage_motion.holder is None


# --- a start that is being prepared -----------------------------------------------------------------------------------
#
# A starter changes the shared controller (channels, regions, the experiment and its folder) before run_acquisition().
# It holds a claim for that span, so that a reservation cannot land in the middle of it: a reserver that started its
# own run then would have it changed under it.


def test_a_starter_that_prepares_a_run_is_told_whether_it_may(scope):
    mpc, _, _ = _acquisition(scope)

    with mpc.preparing_a_start() as start:
        assert start.allowed is True
        assert start.refusal is None

    mpc.reserve_starts("api", RESERVED)
    with mpc.preparing_a_start() as start:
        assert start.allowed is False
        assert start.refusal == RESERVED
    with mpc.preparing_a_start("api") as start:
        assert start.allowed is True


def test_no_reservation_while_a_start_is_being_prepared(scope):
    """The other order of the race: the starter is first. The reserver is refused and nothing is left reserved, so
    the start that was told it may goes through."""
    mpc, finished, _ = _acquisition(scope)

    with mpc.preparing_a_start() as start:
        refusal = mpc.reserve_starts("api", RESERVED)
        reserved_meanwhile = mpc.starts_reserved_for
        started = mpc.run_acquisition()
    _wait_until_done(mpc, finished)

    assert start.allowed is True
    assert refusal == START_IN_PREPARATION
    assert reserved_meanwhile is None
    assert started is True
    assert mpc.reserve_starts("api", RESERVED) is None  # the preparation is over


def test_a_preparation_inside_another_lasts_until_the_outer_one_ends(scope):
    """A workflow's step loads a file into the tab and then presses the tab's Start: two claims, one start."""
    mpc, _, _ = _acquisition(scope)

    with mpc.preparing_a_start():
        with mpc.preparing_a_start():
            pass
        assert mpc.reserve_starts("api", RESERVED) == START_IN_PREPARATION
    assert mpc.reserve_starts("api", RESERVED) is None


def test_a_preparation_that_raised_is_over(scope):
    mpc, _, _ = _acquisition(scope)

    with pytest.raises(RuntimeError):
        with mpc.preparing_a_start():
            raise RuntimeError("the file could not be read")

    assert mpc.reserve_starts("api", RESERVED) is None


def test_no_reservation_while_the_window_is_in_a_series_of_runs(scope):
    """A workflow or a fluidics protocol starts a run, waits, starts the next: between two of them nothing runs, and
    a reservation made then would take the rest of the series away from it. The window says so when asked."""
    mpc, _, _ = _acquisition(scope)
    series = ["a workflow is running"]
    mpc.reservation_blocker = lambda: series[0]

    assert mpc.reserve_starts("api", RESERVED) == "a workflow is running"
    assert mpc.starts_reserved_for is None

    series[0] = None
    assert mpc.reserve_starts("api", RESERVED) is None
    assert mpc.starts_reserved_for == "api"


# --- the control server ---------------------------------------------------------------------------------------------


def test_the_control_server_s_run_is_refused_before_it_replaces_anything(scope):
    mpc, _, ends = _acquisition(scope)
    server = MicroscopeControlServer(
        microscope=scope, port=0, multipoint_controller=mpc, scan_coordinates=mpc.scanCoordinates
    )
    mpc.reserve_starts("api", RESERVED)
    channel = scope.live_controller.get_channels(scope.objective_store.current_objective)[0].name
    regions_before = dict(mpc.scanCoordinates.region_centers)

    reply = server._execute("run_acquisition", {"wells": "A1", "channels": [channel], "nx": 1, "ny": 1})

    assert reply["success"] is False
    assert reply["error"] == f"Refused: {RESERVED}"
    assert mpc.scanCoordinates.region_centers == regions_before  # the regions are the reserver's
    assert ends == []  # no start was made, so none was reported as ended


def test_the_control_server_s_run_from_a_file_is_refused_before_the_file_is_read(scope, tmp_path):
    mpc, _, _ = _acquisition(scope)
    server = MicroscopeControlServer(
        microscope=scope, port=0, multipoint_controller=mpc, scan_coordinates=mpc.scanCoordinates
    )
    mpc.reserve_starts("api", RESERVED)

    plan = tmp_path / "acquisition.yaml"
    plan.write_text("not an acquisition file")  # reading it would fail with another message

    reply = server._execute("run_acquisition_from_yaml", {"yaml_path": str(plan)})

    assert reply["success"] is False
    assert reply["error"] == f"Refused: {RESERVED}"


def test_no_reservation_while_the_control_server_prepares_its_run(scope):
    """Between the command's first check and its run_acquisition() the control server replaces the window's regions
    and the experiment: a reservation is refused for that span, so no other run can be prepared at the same time."""
    mpc, finished, _ = _acquisition(scope)
    server = MicroscopeControlServer(
        microscope=scope, port=0, multipoint_controller=mpc, scan_coordinates=mpc.scanCoordinates
    )
    channel = scope.live_controller.get_channels(scope.objective_store.current_objective)[0].name
    config = scope.stage.get_config()
    scope.stage.move_x_to(config.X_AXIS.MIN_POSITION + 20.0)
    scope.stage.move_y_to(config.Y_AXIS.MIN_POSITION + 20.0)
    seen = []
    real_clear = mpc.scanCoordinates.clear_regions

    def clear_regions():  # the command is in the middle of its preparation here
        seen.append(mpc.reserve_starts("api", RESERVED))
        real_clear()

    with patch.object(mpc.scanCoordinates, "clear_regions", new=clear_regions):
        reply = server._execute("run_acquisition", {"wells": "A1", "channels": [channel], "nx": 1, "ny": 1})
    if reply["success"]:
        _wait_until_done(mpc, finished)

    assert seen and set(seen) == {START_IN_PREPARATION}
    assert reply["success"] is True, reply
    assert mpc.reserve_starts("api", RESERVED) is None  # the command has returned: its claim is over
