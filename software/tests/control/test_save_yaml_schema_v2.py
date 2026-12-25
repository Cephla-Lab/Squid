"""Which form a run's acquisition.yaml has (schema v2).

A run whose regions were made from a named per-well FOV pattern (the core service hands the pattern to the run,
MultiPointController.set_fov_pattern) is recorded as its wells and that pattern. Every other run keeps the record
with each region's centre and FOV list, which the control server, the fluidics protocol runner and the gallery read.
"""

import dataclasses
import threading

import pytest

import control.microscope
import tests.control.test_stubs as ts
from control.acquisition_yaml_loader import parse_acquisition_yaml
from control.core.multi_point_controller import NoOpCallbacks


@pytest.fixture(scope="module")
def sim_scope():
    scope = control.microscope.Microscope.build_from_global_config(True)
    yield scope
    scope.close()


def _run_to_its_end(mpc, finished, base_path):
    """Start a run and wait for its end; the parsed acquisition.yaml of that run."""
    finished.clear()
    assert mpc.run_acquisition() is True
    assert finished.wait(120), "acquisition never finished"
    mpc.thread.join(timeout=30)
    saved = list((base_path / mpc.experiment_ID).rglob("acquisition.yaml"))
    assert saved, "acquisition.yaml not written"
    return parse_acquisition_yaml(str(saved[0]))


def _run_one_well(sim_scope, base_path, experiment, xy_mode=None, fov_pattern=None):
    """Run a coverage scan of A1 to its end; the controller, the event its runs set at their end, and the parsed
    acquisition.yaml of the run."""
    finished = threading.Event()
    callbacks = dataclasses.replace(NoOpCallbacks, signal_acquisition_finished=lambda *a, **kw: finished.set())
    mpc = ts.get_test_multi_point_controller(sim_scope, callbacks=callbacks)
    mpc.set_base_path(str(base_path))
    mpc.start_new_experiment(experiment)
    if xy_mode is not None:
        mpc.set_xy_mode(xy_mode)
    mpc.set_scan_size(0.5)
    mpc.set_overlap_percent(10)
    sc = mpc.scanCoordinates
    sc.clear_regions()
    sc.add_region(well_id="A1", center_x=14.3, center_y=11.36, scan_size_mm=0.5, overlap_percent=10, shape="Square")
    channel = sim_scope.live_controller.get_channels(sim_scope.objective_store.current_objective)[0].name
    mpc.set_selected_configurations([channel])
    if fov_pattern is not None:
        mpc.set_fov_pattern(fov_pattern)
    return mpc, finished, _run_to_its_end(mpc, finished, base_path)


def test_a_select_wells_run_keeps_its_regions_and_their_fovs(sim_scope, tmp_path):
    """A run of wells started as the window starts it names no pattern: its record is the one the other readers
    of acquisition.yaml know, with the well's centre and the X and Y of every FOV."""
    mpc, _, data = _run_one_well(sim_scope, tmp_path, "select_wells", xy_mode="Select Wells")

    assert data.wells is None and data.fov_pattern is None
    assert [region["name"] for region in data.wellplate_regions] == ["A1"]
    region = data.wellplate_regions[0]
    assert region["center_mm"][:2] == pytest.approx([14.3, 11.36])
    assert [tuple(fov) for fov in region["fovs"]] == [
        pytest.approx(fov) for fov in mpc.scanCoordinates.region_fov_coordinates["A1"]
    ]
    assert data.scan_size_mm == 0.5 and data.overlap_percent == 10


def test_a_run_of_another_scan_mode_keeps_its_regions(sim_scope, tmp_path):
    mpc, _, data = _run_one_well(sim_scope, tmp_path, "current_position")

    assert mpc.xy_mode == "Current Position"  # what a controller starts with
    assert data.wells is None and data.fov_pattern is None
    assert data.wellplate_regions[0]["name"] == "A1"
    assert "center_mm" in data.wellplate_regions[0]


def test_a_run_made_from_a_fov_pattern_is_recorded_as_wells_and_that_pattern(sim_scope, tmp_path):
    """And only that run: the pattern is handed to one run, so the next run of the same controller is recorded
    with its regions again."""
    pattern = {"type": "centered_grid", "nx": 1, "ny": 1, "overlap_percent": 10.0}
    mpc, finished, data = _run_one_well(sim_scope, tmp_path, "pattern", xy_mode="Select Wells", fov_pattern=pattern)

    assert data.wells == "A1"
    assert data.fov_pattern == pattern
    assert data.wellplate_regions is None
    assert mpc.fov_pattern is None  # used up by the run

    mpc.start_new_experiment("after_the_pattern")
    after = _run_to_its_end(mpc, finished, tmp_path)
    assert after.wells is None and after.fov_pattern is None
    assert after.wellplate_regions[0]["name"] == "A1"
