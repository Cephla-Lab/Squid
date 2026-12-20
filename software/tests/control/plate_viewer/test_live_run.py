"""A real simulated plate acquisition with Zarr saving, followed by the plate viewer's reader while it runs.

The viewer's server does two things with a run folder: it scans for the plane files that exist, and it reads
the planes the page asks for. Here both happen in a thread of the test during a whole acquisition (the real
saving subprocess included), reading every plane as soon as the scan reports it. What must hold: every plane
read while the run went on is the image the camera produced, the acquisition saved everything although it was
being read, and at the end the viewer knows the run as it is on disk.

Needs no hardware. On a microscope's computer, run it from the software folder:
    python -m pytest tests/control/plate_viewer/test_live_run.py
"""

import threading
import time

import numpy as np
import pytest

import control._def
import tests.control.test_stubs as ts
from control.plate_viewer import run_reader
from control.plate_viewer.progress import Progress
from tests.control.test_zarr_plate_acquisition import run_plate

pytest.importorskip("tensorstore")


class Follower:
    """Follows the run in a folder as the viewer does, from before its start until it has seen its end."""

    def __init__(self, folder):
        self.folder = str(folder)
        self.read = {}  # (well, fov, t, c, z) -> the plane as it was first read
        self.found_before_the_end = 0  # the most planes the scan reported while the run was still going on
        self.errors = []
        self.waiting_for = "its plan was read"  # or why the plan could not be read yet
        self.progress = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._follow, name="follower", daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc_info):
        self._stop.set()
        self._thread.join(30)

    def wait_for_the_end(self, timeout_s=60.0):
        self._thread.join(timeout_s)
        assert not self._thread.is_alive(), f"the follower did not see the end of the run ({self.waiting_for})"
        assert self.errors == []

    def _follow(self):
        try:
            plan = None
            while plan is None and not self._stop.is_set():
                try:
                    plan = run_reader.load_plan(self.folder)
                except (run_reader.PlanNotReady, run_reader.PlanError) as e:
                    # Tried again, as the viewer does: the file may not be there yet, or be there and still empty,
                    # in the moment between Squid creating it and writing it.
                    self.waiting_for = str(e)
                    time.sleep(0.01)
            if plan is None:
                return
            reader = run_reader.PlaneReader(plan)
            self.progress = Progress(plan, reader)
            while not self._stop.is_set():
                self.progress.scan()
                ended = self.progress.ended
                if not ended:
                    self.found_before_the_end = self.progress.snapshot(0)["planes_found"]
                self._read_what_was_found(plan, reader)
                if ended:
                    break
                time.sleep(0.01)
            reader.close()
        except Exception as e:  # reported by wait_for_the_end, in the test's thread
            self.errors.append(e)

    def _read_what_was_found(self, plan, reader):
        for t in range(plan.nt):
            for well_i, well in enumerate(plan.wells):
                for fov in range(len(well.fovs)):
                    present = self.progress.planes_of(well_i, fov, t)
                    for c, z in zip(*np.nonzero(present)):
                        key = (well.name, fov, t, int(c), int(z))
                        if key not in self.read:
                            plane = reader.read(well_i, fov, t, int(c), int(z))
                            if plane is not None:
                                self.read[key] = np.array(plane)


@pytest.fixture
def run_folder(tmp_path, monkeypatch):
    """Where run_plate saves: known before the run starts, so that it can be followed from its first moment."""
    monkeypatch.setattr(ts, "new_acquisition_base_path", lambda: str(tmp_path))
    return tmp_path / "plate"


def test_a_run_is_followed_plane_by_plane_and_saved_whole(monkeypatch, run_folder):
    with Follower(run_folder) as follower:
        run = run_plate(monkeypatch)  # 3 wells x 2 FOVs x 2 t x 2 channels x 2 z
        follower.wait_for_the_end()

    assert follower.found_before_the_end > 0, "nothing was seen while the run went on"
    assert len(run.acquired) == 48 and sorted(follower.read) == sorted(run.acquired)
    for key, image in run.acquired.items():
        np.testing.assert_array_equal(follower.read[key], image, err_msg=str(key))
    end = follower.progress.snapshot(0)
    assert (end["state"], end["live"], end["planes_found"], end["planes_planned"]) == ("ended", True, 48, 48)
    assert follower.progress.complete


def test_an_aborted_run_ends_with_what_was_written(monkeypatch, run_folder):
    with Follower(run_folder) as follower:
        run = run_plate(monkeypatch, nt=3, abort_after_images=10)
        follower.wait_for_the_end()

    assert 10 <= len(run.acquired) < 72
    assert sorted(follower.read) == sorted(run.acquired)
    for key, image in run.acquired.items():
        np.testing.assert_array_equal(follower.read[key], image, err_msg=str(key))
    end = follower.progress.snapshot(0)
    assert (end["state"], end["planes_found"], end["planes_planned"]) == ("ended", len(run.acquired), 72)
    assert follower.progress.complete  # every planned plane has been looked for since the end: the count is final


def test_a_run_saved_in_shards_is_shown_only_after_its_end(monkeypatch, run_folder):
    """Balanced and Best compression keep the planes of a z level in one file that grows: nothing is read from
    it, or counted, while the run goes on."""
    monkeypatch.setattr(control._def, "ZARR_COMPRESSION", control._def.ZarrCompression.BALANCED)

    with Follower(run_folder) as follower:
        run = run_plate(monkeypatch)
        follower.wait_for_the_end()

    assert follower.found_before_the_end == 0
    for key, image in run.acquired.items():
        np.testing.assert_array_equal(follower.read[key], image, err_msg=str(key))
    end = follower.progress.snapshot(0)
    assert (end["state"], end["live"], end["planes_found"]) == ("ended", False, 48)


@pytest.mark.parametrize(
    "scan_mode_left_over, saved_in",
    [("Current Position", ("zarr", "R1", "fov_1.ome.zarr")), ("Select Wells", ("plate.ome.zarr", "R", "1", "1"))],
)
def test_a_run_of_the_flexible_tab_is_followed_as_a_list_of_regions(
    monkeypatch, run_folder, scan_mode_left_over, saved_in
):
    """The flexible tab does not set the scan mode: its run is saved in the regions' folders, or in the plate's
    ones when the wellplate tab was last at Select Wells. The viewer reads either."""
    with Follower(run_folder) as follower:
        run = run_plate(
            monkeypatch,
            wells=("R0", "R1", "R2"),
            places=((0, 0), (0, 1), (1, 0)),
            nt=1,
            xy_mode=scan_mode_left_over,
            widget_type="flexible",
        )
        follower.wait_for_the_end()

    assert (run_folder.joinpath(*saved_in) / "0" / "zarr.json").is_file()
    plan = follower.progress._plan
    assert plan.kind == "regions" and [w.name for w in plan.wells] == ["R0", "R1", "R2"]
    assert follower.found_before_the_end > 0, "nothing was seen while the run went on"
    assert len(run.acquired) == 24 and sorted(follower.read) == sorted(run.acquired)
    for key, image in run.acquired.items():
        np.testing.assert_array_equal(follower.read[key], image, err_msg=str(key))
    end = follower.progress.snapshot(0)
    assert (end["state"], end["live"], end["planes_found"], end["planes_planned"]) == ("ended", True, 24, 24)
