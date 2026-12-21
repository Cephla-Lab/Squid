"""Progress of a run, read from the plane files that exist. The planes here are empty files at the planned
names: only their existence matters to the scan."""

import os

import pytest

from control.plate_viewer import progress as progress_module
from control.plate_viewer import run_reader
from control.plate_viewer.progress import Progress
from tests.control.plate_viewer import helpers

LIVE = run_reader.ArrayLayout(height=32, width=40, dtype="uint16", sharded=False, c_per_file=1, tiles=(1, 1))
SHARED = run_reader.ArrayLayout(height=32, width=40, dtype="uint16", sharded=True, c_per_file=2, tiles=(1, 1))


class FakeReader:
    def __init__(self, layout):
        self._layout = layout

    def layout(self):
        return self._layout


class Run:
    """A run folder that grows as the test says."""

    def __init__(self, tmp_path, n_wells=2, fovs_per_well=2, nz=2, nt=2, layout=LIVE, regions=False):
        names = [f"{'ABCDEFGHIJKLMNOP'[i // 24]}{i % 24 + 1}" for i in range(n_wells)]
        if regions:  # the flexible tab's positions
            names = [f"R{i}" for i in range(n_wells)]
        wells = {n: [(10.0 + 0.7 * k, 5.0) for k in range(fovs_per_well)] for n in names}
        self.folder = tmp_path / "run"
        section = "flexible_scan" if regions else "wellplate_scan"
        helpers.write_run_yaml(self.folder, wells, nz=nz, nt=nt, plate=(16, 24), scan_section=section)
        self.plan = run_reader.load_plan(str(self.folder))
        self.layout = layout
        self._tick = 1_700_000_000_000_000_000
        self.clock_now = 1000.0
        self.progress = Progress(self.plan, FakeReader(layout), clock=lambda: self.clock_now)

    def start_time_point(self, t):
        os.makedirs(self.folder / str(t), exist_ok=True)

    def plane(self, flat_fov, t, c, z):
        well_i, fov = self.plan.fov_index[flat_fov]
        path = run_reader.plane_file(self.plan, self.layout, well_i, fov, t, c, z)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb"):
            pass
        self._tick += 1_000_000
        os.utime(path, ns=(self._tick, self._tick))

    def visit(self, flat_fov, t):
        for z in range(self.plan.nz):
            for c in range(len(self.plan.channels)):
                self.plane(flat_fov, t, c, z)

    def end(self):
        (self.folder / ".done").write_text("")

    def scans(self, n=1, budget=300):
        return sum(self.progress.scan(budget) for _ in range(n))

    def count(self, flat_fov, t):
        return self.progress.count(t * self.plan.n_fovs + flat_fov)


@pytest.fixture
def run(tmp_path):
    return Run(tmp_path)


def test_before_the_first_image(run):
    run.progress.scan()

    snap = run.progress.snapshot(0)
    assert snap["state"] == "waiting"
    assert snap["planes_found"] == 0 and snap["planes_planned"] == 2 * 4 * 2 * 2
    assert snap["newest"] is None and snap["current_t"] == -1
    assert snap["seconds_since_new_plane"] is None
    assert snap["changes"] == []
    assert snap["frame"] == {"height": 32, "width": 40, "dtype": "uint16"} and snap["live"] is True


def test_no_array_yet_means_no_frame_and_nothing_found(tmp_path):
    run = Run(tmp_path, layout=None)
    run.start_time_point(0)

    assert run.progress.scan() == 0
    snap = run.progress.snapshot(0)
    assert snap["frame"] is None and snap["state"] == "waiting" and snap["current_t"] == 0


def test_planes_appearing_in_order_are_counted_and_newest_follows(run):
    run.start_time_point(0)
    run.plane(0, 0, c=0, z=0)
    run.plane(0, 0, c=1, z=0)

    assert run.scans() == 2

    snap = run.progress.snapshot(0)
    assert snap["state"] == "acquiring" and snap["current_t"] == 0
    assert snap["planes_found"] == 2
    assert snap["newest"] == {"t": 0, "well": 0, "fov": 0, "c": 1, "z": 0}
    assert snap["changes"] == [[0, 2]]
    assert run.progress.has(0, 0, 0, 1, 0) and not run.progress.has(0, 0, 0, 0, 1)

    run.plane(0, 0, c=0, z=1)
    run.plane(0, 0, c=1, z=1)
    run.plane(1, 0, c=0, z=0)
    assert run.scans() == 3
    assert run.progress.snapshot(0)["newest"] == {"t": 0, "well": 0, "fov": 1, "c": 0, "z": 0}
    assert (run.count(0, 0), run.count(1, 0)) == (4, 1)


def test_changes_hold_only_what_changed_since_the_given_revision(run):
    run.start_time_point(0)
    run.visit(0, 0)
    run.scans()
    seen = run.progress.snapshot(0)["rev"]

    run.plane(1, 0, c=0, z=0)
    run.scans()

    snap = run.progress.snapshot(seen)
    assert snap["changes"] == [[1, 1]]
    assert snap["rev"] > seen
    assert run.progress.snapshot(snap["rev"])["changes"] == []
    assert sorted(run.progress.snapshot(0)["changes"]) == [[0, 4], [1, 1]]


def test_seconds_since_the_newest_plane(run):
    run.start_time_point(0)
    run.plane(0, 0, 0, 0)
    run.scans()
    run.clock_now += 12.5

    assert run.progress.snapshot(0)["seconds_since_new_plane"] == pytest.approx(12.5)


def test_fovs_imaged_in_another_order_are_found(tmp_path):
    run = Run(tmp_path, n_wells=30, fovs_per_well=2)  # 60 FOVs
    run.start_time_point(0)
    run.visit(57, 0)
    run.visit(20, 0)

    run.scans(3)

    assert (run.count(57, 0), run.count(20, 0)) == (4, 4)
    run.visit(58, 0)
    run.scans(1)  # the scan now watches where the run is
    assert run.count(58, 0) == 4


def test_a_fov_left_incomplete_keeps_its_count_and_a_late_plane_is_still_found(run):
    run.start_time_point(0)
    for c, z in ((0, 0), (1, 0), (0, 1)):
        run.plane(0, 0, c, z)
    run.visit(1, 0)
    run.visit(2, 0)

    run.scans(3)
    assert (run.count(0, 0), run.count(1, 0), run.count(2, 0)) == (3, 4, 4)

    run.plane(0, 0, c=1, z=1)
    run.scans(3)
    assert run.count(0, 0) == 4


def test_a_plane_saved_after_the_next_time_point_started_is_found(run):
    run.start_time_point(0)
    for f in range(3):
        run.visit(f, 0)
    for c, z in ((0, 0), (1, 0), (0, 1)):
        run.plane(3, 0, c, z)
    run.scans(2)
    run.start_time_point(1)  # the save process is behind: time point 1 starts before the last plane is on disk
    run.plane(0, 1, 0, 0)
    run.scans(2)
    assert run.count(3, 0) == 3

    run.plane(3, 0, c=1, z=1)
    run.scans(3)

    assert run.count(3, 0) == 4


def test_a_skipped_time_point_stays_empty(tmp_path):
    run = Run(tmp_path, nt=3)
    run.start_time_point(0)
    for f in range(4):
        run.visit(f, 0)
    run.scans(2)
    run.start_time_point(2)  # time point 1 started late and was skipped: it has no folder
    run.visit(0, 2)
    run.scans(2)

    snap = run.progress.snapshot(0)
    assert snap["current_t"] == 2
    assert [run.count(f, 1) for f in range(4)] == [0, 0, 0, 0]
    assert run.count(0, 2) == 4
    assert snap["planes_found"] == 16 + 4


def test_the_end_of_a_run_brings_an_exact_pass(tmp_path):
    run = Run(tmp_path, n_wells=40, fovs_per_well=1)
    run.start_time_point(0)
    run.plane(39, 0, c=1, z=1)  # not the plane the sweep looks for in an empty FOV
    run.scans(4, budget=5)
    assert run.count(39, 0) == 0
    assert not run.progress.ended

    run.end()
    run.scans(1, budget=5)

    snap = run.progress.snapshot(0)
    assert snap["state"] == "ended"
    assert run.progress.ended and run.progress.complete
    assert run.count(39, 0) == 1
    assert snap["planes_found"] == 1


def test_a_finished_run_is_exact_after_one_pass(tmp_path):
    run = Run(tmp_path, n_wells=50, fovs_per_well=2, nt=5)  # 100 FOVs x 5 time points x 4 planes
    missing = {(7, 0, 1, 1), (63, 2, 0, 0), (99, 4, 1, 0)}
    for t in range(5):
        run.start_time_point(t)
        for f in range(100):
            for z in range(2):
                for c in range(2):
                    if (f, t, c, z) not in missing:
                        run.plane(f, t, c, z)
    run.end()

    run.progress.scan(None)

    snap = run.progress.snapshot(0)
    assert snap["planes_planned"] == 2000 and snap["planes_found"] == 1997
    assert run.progress.complete
    for f, t, c, z in missing:
        assert not run.progress.has(*run.plan.fov_index[f], t, c, z)
    assert run.progress.has(*run.plan.fov_index[7], 0, 0, 0)
    assert run.progress.scan(None) == 0


def test_an_aborted_run_that_never_imaged_is_ended_and_empty(tmp_path):
    run = Run(tmp_path, layout=None)
    run.end()

    run.progress.scan()

    assert run.progress.snapshot(0)["state"] == "ended"
    assert run.progress.complete


def test_a_quiet_pass_on_a_big_plate_stays_within_the_budget(tmp_path, monkeypatch):
    run = Run(tmp_path, n_wells=375, fovs_per_well=4)  # 1,500 FOVs
    run.start_time_point(0)
    run.plane(0, 0, 0, 0)
    run.scans(8)
    calls = []
    real_stat = os.stat

    def counting_stat(path, *a, **kw):
        calls.append(path)
        return real_stat(path, *a, **kw)

    monkeypatch.setattr(progress_module.os, "stat", counting_stat)

    assert run.progress.scan(300) == 0

    hot_set = run.plan.planes_per_visit + Progress.HOT_AHEAD
    assert 0 < len(calls) <= 300 + hot_set


def test_a_run_that_cannot_be_followed_live_is_read_after_its_end(tmp_path):
    run = Run(tmp_path, layout=SHARED)
    run.start_time_point(0)
    run.visit(0, 0)

    assert run.scans(3) == 0
    snap = run.progress.snapshot(0)
    assert snap["live"] is False and snap["planes_found"] == 0 and snap["state"] == "waiting"

    run.end()
    run.scans(1)
    snap = run.progress.snapshot(0)
    assert snap["state"] == "ended" and snap["planes_found"] == 4
    assert run.count(0, 0) == 4


@pytest.mark.parametrize("by_region", [True, False])
def test_a_run_of_regions_is_followed_in_either_of_squids_folder_layouts(tmp_path, by_region):
    """zarr/<region>/fov_<n>.ome.zarr, or the plate's folders when Squid saved the regions as wells."""
    import dataclasses

    run = Run(
        tmp_path, n_wells=3, fovs_per_well=2, nt=1, regions=True, layout=dataclasses.replace(LIVE, by_region=by_region)
    )
    run.start_time_point(0)
    for flat in range(5):
        run.visit(flat, 0)
    run.plane(5, 0, 0, 0)

    assert run.scans(3) == 21
    where = os.path.join("zarr", "R2", "fov_1.ome.zarr") if by_region else os.path.join("plate.ome.zarr", "R", "2", "1")
    assert os.path.isdir(run.folder / where)
    now = run.progress.snapshot(0)
    assert (now["planes_found"], now["planes_planned"]) == (21, 24)
    assert now["newest"]["well"] == 2 and now["newest"]["fov"] == 1
