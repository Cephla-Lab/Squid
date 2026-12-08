"""The worker writes one laser_af.csv row per laser AF call, and the summary at the end of a simulated acquisition."""

import csv
import json
import math
import os

import imageio as iio
import numpy as np
import pytest

import control._def
import control.microscope
from control.core.laser_af_record import LaserAFRecord
import tests.control.test_stubs as ts
from tests.control.test_MultiPointController import CountingTracker, add_some_coordinates, select_some_configs
from tests.control.test_MultiPointWorker_z_stack_order import _FakePiezo, _worker


class _SurfaceLaserAF:
    """Laser AF over a coverslip at `surface_um` (piezo um): the spot is in view within `capture_um` of it."""

    def __init__(self, piezo, surface_um, capture_um=4.0):
        self.piezo = piezo
        self.surface_um = surface_um
        self.capture_um = capture_um
        self.image = None
        self.characterization_mode = False
        self.last_displacement_um = self.last_correlation = math.nan
        self.last_frame = None
        self.reads_frames = True  # False: every focus-camera read of a call returns None

    def move_to_target(self, target_um):
        d = self.piezo.position - self.surface_um
        self.last_displacement_um = d if abs(d) <= self.capture_um else math.nan
        self.last_correlation = math.nan
        self.last_frame = None
        if self.reads_frames:
            self.image = self.last_frame = np.full((4, 6), int(self.piezo.position), dtype=np.uint8)
        if math.isnan(self.last_displacement_um):
            return False
        self.piezo.move_to(self.piezo.position + target_um - d)
        self.last_correlation = 0.95
        return True

    def apply_relative_offset_um(self, offset_um):
        self.piezo.move_to(self.piezo.position + offset_um)


class _SearchingLaserAF(_SurfaceLaserAF):
    """With the spot out of view where the AF starts, a z search finds it within `search_um` of the surface; the
    move then fails or succeeds as `move_succeeds` says, and z returns to where it started when it fails."""

    def __init__(self, piezo, surface_um, search_um=30.0, move_succeeds=True):
        super().__init__(piezo, surface_um)
        self.search_um = search_um
        self.move_succeeds = move_succeeds
        self.last_search, self.last_search_found_z_um = "", math.nan

    def move_to_target(self, target_um):
        start_um = self.piezo.position
        self.last_search, self.last_search_found_z_um = "", math.nan
        d = start_um - self.surface_um
        if abs(d) <= self.capture_um:
            return super().move_to_target(target_um)
        self.last_displacement_um, self.last_correlation = math.nan, math.nan  # no spot where it started
        if abs(d) > self.search_um:
            self.last_search = "not found"
            return False
        self.last_search, self.last_search_found_z_um = "found", self.surface_um + 2.0
        if not self.move_succeeds:
            self.piezo.move_to(start_um)
            return False
        self.piezo.move_to(self.surface_um + target_um)
        self.last_correlation = 0.95
        return True


def _record_worker(surface_um, start_um=100.0):
    w = _worker("CHANNEL FIRST", nz=1, channels=("A",), use_piezo=True)
    w.piezo = _FakePiezo(position=start_um)
    w.laser_auto_focus_controller = _SurfaceLaserAF(w.piezo, surface_um)
    w.do_reflection_af = True
    del w.perform_autofocus  # the real one
    return w


def _rows(path):
    with open(os.path.join(path, "laser_af.csv")) as f:
        return list(csv.DictReader(f))


def test_one_row_per_per_fov_laser_af(tmp_path):
    w = _record_worker(surface_um=103.0)  # in view from 100: 3 um off
    w._laser_af_record = LaserAFRecord(str(tmp_path))
    w.acquire_at_position("A1", "/tmp", 0)
    w.laser_auto_focus_controller.surface_um = 150.0  # the next FOV: out of view
    w.acquire_at_position("A1", "/tmp", 1)
    rows = _rows(tmp_path)

    assert [(r["fov"], r["ok"]) for r in rows] == [("0", "True"), ("1", "False")]
    # z is the stage (1 mm) plus the piezo
    assert [(float(r["z_before_um"]), float(r["z_after_um"])) for r in rows] == [(1100.0, 1103.0), (1103.0, 1103.0)]
    assert float(rows[0]["displacement_um"]) == pytest.approx(-3.0)  # what the first measurement saw
    assert float(rows[0]["correlation"]) == pytest.approx(0.95)
    assert math.isnan(float(rows[1]["displacement_um"]))  # no spot
    assert math.isnan(float(rows[1]["correlation"]))  # not reached
    assert (rows[0]["x_mm"], rows[0]["y_mm"], rows[0]["channel"], rows[0]["target_um"]) == ("10.0", "20.0", "", "0.0")


@pytest.mark.parametrize(
    "surface_um, move_succeeds, expected",
    [
        (120.0, True, ("True", "found", 122.0, 1120.0)),  # found, moved to the surface
        (120.0, False, ("False", "found", 122.0, 1100.0)),  # found, the move failed: z back where it started
        (150.0, True, ("False", "not found", math.nan, 1100.0)),  # not within the search: z back too
        (102.0, True, ("True", "", math.nan, 1102.0)),  # in view: no search
    ],
)
def test_a_row_records_the_z_search(tmp_path, surface_um, move_succeeds, expected):
    w = _record_worker(surface_um=surface_um)
    w.laser_auto_focus_controller = _SearchingLaserAF(w.piezo, surface_um, move_succeeds=move_succeeds)
    w._laser_af_record = LaserAFRecord(str(tmp_path))
    w.acquire_at_position("A1", "/tmp", 0)
    (row,) = _rows(tmp_path)

    ok, search, found_um, z_after_um = expected
    assert (row["ok"], row["z_search"], float(row["z_before_um"])) == (ok, search, 1100.0)
    assert float(row["z_search_found_um"]) == pytest.approx(found_um, nan_ok=True)
    assert float(row["z_after_um"]) == pytest.approx(z_after_um)  # where z ended
    if search:  # the first measurement, where z was: no spot there
        assert math.isnan(float(row["displacement_um"]))


def test_a_frame_is_saved_only_for_the_call_that_read_it(tmp_path):
    w = _record_worker(surface_um=103.0)
    w._laser_af_record = LaserAFRecord(str(tmp_path), save_frames=True)
    w.acquire_at_position("A1", "/tmp", 0)  # reads a frame at 100 um
    laser_af = w.laser_auto_focus_controller
    laser_af.surface_um, laser_af.reads_frames = 150.0, False  # FOV 1: every read returns None, the AF fails
    w.acquire_at_position("A1", "/tmp", 1)
    assert laser_af.image is not None  # the controller still holds FOV 0's frame

    frames = tmp_path / "laser_af_frames" / "0"
    assert sorted(os.listdir(frames)) == ["A1_0.bmp"]  # no FOV 0 frame saved under FOV 1's name
    assert (iio.imread(frames / "A1_0.bmp") == 100).all()
    assert [r["ok"] for r in _rows(tmp_path)] == ["True", "False"]  # FOV 1 still has its row


def test_no_record_by_default_on_a_bare_worker(tmp_path):
    w = _record_worker(surface_um=103.0)
    w.acquire_at_position("A1", str(tmp_path), 0)
    assert w._laser_af_record is None


@pytest.mark.parametrize("save_record", [True, False, None])  # None: the defaults
def test_simulated_acquisition_writes_the_record_and_its_summary(monkeypatch, save_record):
    monkeypatch.setattr(control._def, "MERGE_CHANNELS", False)
    monkeypatch.setattr(control._def, "SUPPORT_LASER_AUTOFOCUS", True)
    if save_record is not None:
        monkeypatch.setattr(control._def, "LASER_AF_SAVE_RECORD", save_record)
        monkeypatch.setattr(control._def, "LASER_AF_SAVE_FRAMES", save_record)
    scope = control.microscope.Microscope.build_from_global_config(True)
    tt = CountingTracker()
    mpc = ts.get_test_multi_point_controller(microscope=scope, callbacks=tt.get_callbacks())
    add_some_coordinates(mpc)
    select_some_configs(mpc, scope.objective_store.current_objective)
    mpc.set_reflection_af_flag(True)
    scope.addons.camera_focus.send_trigger()
    mpc.laserAutoFocusController.laser_af_properties.set_reference_image(scope.addons.camera_focus.read_frame())

    mpc.run_acquisition()
    assert tt.finished_event.wait(30)
    mpc.thread.join(10)
    experiment_path = os.path.join(mpc.base_path, mpc.experiment_ID)
    n_fovs = sum(len(c) for c in mpc.scanCoordinates.region_fov_coordinates.values())

    if not save_record:  # off, and off by default (opt-in)
        assert not os.path.exists(os.path.join(experiment_path, "laser_af.csv"))
        assert not os.path.exists(os.path.join(experiment_path, "laser_af_frames"))
    else:
        rows = _rows(experiment_path)
        assert len(rows) == n_fovs > 1
        # The simulated focus camera shows no spot this detector finds: every AF fails, imaged where it is.
        assert {r["ok"] for r in rows} == {"False"}
        with open(os.path.join(experiment_path, "laser_af_summary.json")) as f:
            (tp,) = json.load(f)["time_points"]
        assert (tp["n"], tp["ok"], tp["focus_surface"]) == (n_fovs, 0, None)
        assert len(os.listdir(os.path.join(experiment_path, "laser_af_frames", "0"))) == n_fovs
    mpc.close()
    scope.close()


def test_the_record_is_closed_and_summarized_when_the_teardown_raises(monkeypatch):
    from control.core.multi_point_worker import MultiPointWorker

    monkeypatch.setattr(control._def, "MERGE_CHANNELS", False)
    monkeypatch.setattr(control._def, "SUPPORT_LASER_AUTOFOCUS", True)
    monkeypatch.setattr(control._def, "LASER_AF_SAVE_RECORD", True)
    real_finish_jobs = MultiPointWorker._finish_jobs

    def finish_jobs_then_fail(worker, *args, **kwargs):
        real_finish_jobs(worker, *args, **kwargs)  # the job runners still shut down: no orphaned subprocess
        raise EOFError("the job runner's output queue closed")

    monkeypatch.setattr(MultiPointWorker, "_finish_jobs", finish_jobs_then_fail)
    scope = control.microscope.Microscope.build_from_global_config(True)
    mpc = ts.get_test_multi_point_controller(microscope=scope)
    add_some_coordinates(mpc)
    select_some_configs(mpc, scope.objective_store.current_objective)
    mpc.set_reflection_af_flag(True)
    scope.addons.camera_focus.send_trigger()
    mpc.laserAutoFocusController.laser_af_properties.set_reference_image(scope.addons.camera_focus.read_frame())

    assert mpc.run_acquisition() is True
    mpc.thread.join(30)
    assert not mpc.thread.is_alive()
    experiment_path = os.path.join(mpc.base_path, mpc.experiment_ID)
    with open(os.path.join(experiment_path, "laser_af_summary.json")) as f:
        (tp,) = json.load(f)["time_points"]
    assert tp["n"] == len(_rows(experiment_path)) > 1
    mpc.close()
    scope.close()


def test_the_laser_af_controller_keeps_its_last_displacement_and_correlation(monkeypatch):
    monkeypatch.setattr(control._def, "SUPPORT_LASER_AUTOFOCUS", True)
    scope = control.microscope.Microscope.build_from_global_config(True)
    mpc = ts.get_test_multi_point_controller(microscope=scope)
    laser_af = mpc.laserAutoFocusController
    laser_af.laser_af_properties = laser_af.laser_af_properties.model_copy(
        update={"has_reference": True, "x_reference": 500.0, "pixel_to_um": 0.5}
    )
    assert math.isnan(laser_af.last_displacement_um) and math.isnan(laser_af.last_correlation)

    monkeypatch.setattr(laser_af, "_get_laser_spot_centroid", lambda *a, **k: (520.0, 100.0))  # 10 um off
    monkeypatch.setattr(laser_af, "_verify_spot_alignment", lambda: (True, 0.93))
    monkeypatch.setattr(laser_af, "_move_z", lambda um: None)
    assert laser_af.move_to_target(0.0)
    assert (laser_af.last_displacement_um, laser_af.last_correlation) == (10.0, 0.93)

    monkeypatch.setattr(laser_af, "_get_laser_spot_centroid", lambda *a, **k: None)  # the spot is lost
    assert not laser_af.move_to_target(0.0)
    assert math.isnan(laser_af.last_displacement_um) and math.isnan(laser_af.last_correlation)
    mpc.close()
    scope.close()


def test_the_laser_af_controller_keeps_the_frame_of_its_last_move_to_target_only(monkeypatch):
    monkeypatch.setattr(control._def, "SUPPORT_LASER_AUTOFOCUS", True)
    # Displaying the spot image of a call that read no frame emits None, which raises; not what this test is about.
    monkeypatch.setattr(control._def, "LASER_AF_DISPLAY_SPOT_IMAGE", False)
    scope = control.microscope.Microscope.build_from_global_config(True)
    mpc = ts.get_test_multi_point_controller(microscope=scope)
    laser_af = mpc.laserAutoFocusController
    laser_af.laser_af_properties = laser_af.laser_af_properties.model_copy(
        update={"has_reference": True, "x_reference": 500.0, "pixel_to_um": 0.5}
    )
    assert laser_af.last_frame is None
    frame = np.zeros((256, 1536), dtype=np.uint8)
    monkeypatch.setattr(laser_af, "get_new_frame", lambda: frame)
    laser_af.move_to_target(0.0)  # no spot in a dark frame: fails, but read frames
    assert laser_af.last_frame is frame and laser_af.image is frame

    monkeypatch.setattr(laser_af, "get_new_frame", lambda: None)  # every read of the next call fails
    assert not laser_af.move_to_target(0.0)
    assert laser_af.last_frame is None
    # Nor does the failed-AF diagnostic image show the frame of an earlier call.
    assert laser_af.image is None
    mpc.close()
    scope.close()
