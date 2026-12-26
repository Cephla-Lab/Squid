"""A focus plane found before a run with laser autofocus (the schema v2 z_plan "generate").

The run finds the focus at three corners of the scan and starts every FOV on the plane through them, so that on a
tilted plate each FOV is within the laser autofocus' range. It is asked for one run
(MultiPointController.set_focus_plane_for_next_run); the "generate focus map" setting alone still does nothing for a
run with laser autofocus.
"""

import dataclasses
import threading

import pytest

import control._def
import control.microscope
import tests.control.test_stubs as ts
from control.core.multi_point_controller import NoOpCallbacks


@pytest.fixture(scope="module")
def sim_scope():
    scope = control.microscope.Microscope.build_from_global_config(True)
    yield scope
    scope.close()


def plane_z(x):
    """The known tilted plane: z = 2.0 + 0.01*x. For the FOVs of A1 (x about 5.6 to 6.4 mm) the Z stays well within
    the simulated stage's Z limits."""
    return 2.0 + 0.01 * x


class _Run:
    """A controller with one well A1 of 2 x 2 FOVs and laser autofocus on, and what its runs reported."""

    def __init__(self, sim_scope, monkeypatch):
        control._def.MERGE_CHANNELS = False
        control._def.SUPPORT_LASER_AUTOFOCUS = True

        self.started_with = []  # the AcquisitionParameters of each run that started
        self.finished = threading.Event()
        callbacks = dataclasses.replace(
            NoOpCallbacks,
            signal_acquisition_start=self.started_with.append,
            signal_acquisition_finished=lambda *a, **kw: self.finished.set(),
        )
        self.mpc = mpc = ts.get_test_multi_point_controller(sim_scope, callbacks=callbacks)

        cfg = sim_scope.stage.get_config()
        center_x = cfg.X_AXIS.MIN_POSITION + 1.0
        center_y = cfg.Y_AXIS.MIN_POSITION + 1.0
        self.center_z = (cfg.Z_AXIS.MAX_POSITION - cfg.Z_AXIS.MIN_POSITION) / 2.0
        mpc.scanCoordinates.clear_regions()
        mpc.scanCoordinates.add_flexible_region("A1", center_x, center_y, self.center_z, 2, 2, 0)

        channel_names = [c.name for c in mpc.liveController.get_channels(mpc.objectiveStore.current_objective)]
        mpc.set_selected_configurations(channel_names[0:1])
        mpc.set_reflection_af_flag(True)

        # The measurement at the three corners, without stage moves or a real autofocus: it leaves the three points
        # of the known plane in the autofocus controller, as the real one does.
        self.planes_found = 0

        def fake_gen_focus_map(coord1, coord2, coord3):
            self.planes_found += 1
            mpc.autofocusController.focus_map_coords = [
                (0.0, 0.0, plane_z(0.0)),
                (100.0, 0.0, plane_z(100.0)),
                (0.0, 100.0, plane_z(0.0)),
            ]

        monkeypatch.setattr(mpc.autofocusController, "gen_focus_map", fake_gen_focus_map)

        self.focus_map_use_calls = []
        real_set_focus_map_use = mpc.autofocusController.set_focus_map_use

        def spy_set_focus_map_use(enable):
            self.focus_map_use_calls.append(enable)
            return real_set_focus_map_use(enable)

        monkeypatch.setattr(mpc.autofocusController, "set_focus_map_use", spy_set_focus_map_use)

        # A stored reference, which a run with laser autofocus needs to start...
        sim_scope.addons.camera_focus.send_trigger()
        ref_image = sim_scope.addons.camera_focus.read_frame()
        assert ref_image is not None
        mpc.laserAutoFocusController.laser_af_properties.set_reference_image(ref_image)
        # ...and no closed-loop move of the simulated laser autofocus, on which the run could fail
        monkeypatch.setattr(mpc.laserAutoFocusController, "move_to_target", lambda *a, **kw: True)

    def run_to_its_end(self):
        """Start a run and wait for its end; the FOVs of A1 as that run was given them."""
        self.finished.clear()
        runs_before = len(self.started_with)
        assert self.mpc.run_acquisition() is True
        assert self.finished.wait(60), "acquisition never finished"
        self.mpc.thread.join(timeout=30)
        assert len(self.started_with) == runs_before + 1
        return self.started_with[-1].scan_position_information.scan_region_fov_coords_mm["A1"]


def test_a_run_asked_for_a_focus_plane_starts_every_fov_on_it_with_laser_af(sim_scope, monkeypatch):
    """The plane goes into the run's own coordinates (z = plane(x, y) for every FOV), where the worker moves each
    FOV before its laser autofocus. The contrast autofocus' use of the map is not switched on: a run with laser
    autofocus never asks it. The window's coordinates keep their Z, and the request is for this run only."""
    run = _Run(sim_scope, monkeypatch)
    mpc = run.mpc
    shared_before = list(mpc.scanCoordinates.region_fov_coordinates["A1"])

    mpc.set_focus_plane_for_next_run(True)
    fovs = run.run_to_its_end()

    assert run.planes_found == 1
    assert len(fovs) == 4
    for x, y, z in fovs:
        assert z == pytest.approx(plane_z(x), abs=1e-6)
    assert max(f[2] for f in fovs) > min(f[2] for f in fovs)  # the plane does tilt
    assert True not in run.focus_map_use_calls
    assert mpc.abort_acqusition_requested is False
    # The window's ScanCoordinates is not rewritten: the plane is this run's
    assert mpc.scanCoordinates.region_fov_coordinates["A1"] == shared_before
    # The autofocus controller has its own map back (it had none)
    assert mpc.autofocusController.focus_map_coords == []

    # The run after it was not asked: no plane, the FOVs at the Z they have
    assert mpc.focus_plane_for_next_run is False
    fovs = run.run_to_its_end()
    assert run.planes_found == 1
    assert [f[2] for f in fovs] == [run.center_z] * 4


def test_generate_focus_map_alone_does_nothing_for_a_run_with_laser_af(sim_scope, monkeypatch):
    """The setting of the window's "generate focus map" box, with laser autofocus on: no plane is found and no FOV
    is moved to one, as before the schema v2 request existed."""
    run = _Run(sim_scope, monkeypatch)
    run.mpc.set_gen_focus_map_flag(True)

    fovs = run.run_to_its_end()

    assert run.planes_found == 0
    assert [f[2] for f in fovs] == [run.center_z] * 4


def test_a_start_that_cannot_find_its_focus_plane_reports_its_end(sim_scope, monkeypatch):
    """The scan has no bounds to take three corners from: the start is refused, and its end is reported (the core
    service's job would stay ACQUIRING for ever, and the window disabled). The request is used up all the same."""
    run = _Run(sim_scope, monkeypatch)
    mpc = run.mpc
    monkeypatch.setattr(mpc.scanCoordinates, "get_scan_bounds", lambda: None)

    mpc.set_focus_plane_for_next_run(True)

    assert mpc.run_acquisition() is False
    assert run.finished.wait(30), "the end of the refused start was never reported"
    assert run.started_with == []
    assert run.planes_found == 0
    assert mpc.focus_plane_for_next_run is False
    assert sim_scope.stage_motion.holder is None  # the stage is given back
