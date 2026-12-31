"""A whole plate acquisition with Zarr saving, in simulation: wells x FOVs x time points x channels x z, through
the real saving subprocess, then read back from disk plane by plane.

Needs no hardware. On a microscope's computer, run it from the software folder:
    python -m pytest tests/control/test_zarr_plate_acquisition.py
"""

import contextlib
import dataclasses
import json
import logging
import multiprocessing
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Sequence, Tuple

import numpy as np
import pytest

import control._def
import control.microscope
import squid.config
import tests.control.test_stubs as ts
from control.core.backpressure import BackpressureController
from control.core.job_processing import JobRunner
from control.core.multi_point_controller import MultiPointController, NoOpCallbacks
from control.core.multi_point_worker import MultiPointWorker

tensorstore = pytest.importorskip("tensorstore")

PlaneKey = Tuple[str, int, int, int, int]  # (well, fov, t, c, z)

# Small frames keep a run of dozens of planes to a few seconds; the default binning of 2 makes them 256 x 256.
_CROP_UNBINNED = 512


@dataclasses.dataclass
class PlateRun:
    plate: Path  # .../plate.ome.zarr
    planned: Dict[str, int]  # well -> number of FOVs
    acquired: Dict[PlaneKey, np.ndarray]  # every image the acquisition handed to saving
    shape: Tuple[int, int, int]  # (nt, n_channels, nz)
    mpc: MultiPointController
    finish_note: Any = None  # what at_finish() returned, called inside the acquisition-finished callback


def _well_row_col(well: str) -> Tuple[str, str]:
    letters = "".join(ch for ch in well if ch.isalpha())
    return letters, well[len(letters) :]


@contextlib.contextmanager
def fresh_save_process():
    """Start save processes as a fresh Python ("spawn", what Windows and macOS do) also where the default is
    "fork" (Linux). TensorStore aborts in a forked child of a process that has used it ("fork() use detected"),
    and a test process has: other test files write Zarr in-process, and this one reads the planes back. Squid
    itself uses TensorStore only inside the save process."""
    default = multiprocessing.get_start_method()
    if default == "spawn":
        yield
        return
    multiprocessing.set_start_method("spawn", force=True)
    try:
        yield
    finally:
        multiprocessing.set_start_method(default, force=True)


def run_plate(monkeypatch, **settings) -> "PlateRun":
    """Run a Select Wells acquisition with Zarr saving and return what it acquired and where it saved it.
    The settings are those of _run_plate."""
    with fresh_save_process():
        return _run_plate(monkeypatch, **settings)


def _run_plate(
    monkeypatch,
    *,
    wells: Sequence[str] = ("A1", "A2", "B1"),
    nx: int = 2,
    ny: int = 1,
    n_channels: int = 2,
    nz: int = 2,
    nt: int = 2,
    z_stack_order: str = "CHANNEL FIRST",
    xy_mode: str = "Select Wells",
    widget_type: str = "wellplate",
    places: Optional[Sequence[Tuple[int, int]]] = None,
    abort_after_images: Optional[int] = None,
    on_first_image: Optional[Callable[[], None]] = None,
    at_finish: Optional[Callable[[MultiPointController, Path], Any]] = None,
) -> PlateRun:
    monkeypatch.setattr(control._def, "FILE_SAVING_OPTION", control._def.FileSavingOption.ZARR_V3)
    monkeypatch.setattr(control._def, "MERGE_CHANNELS", False)
    monkeypatch.setattr(squid.config._camera_config, "crop_width", _CROP_UNBINNED)
    monkeypatch.setattr(squid.config._camera_config, "crop_height", _CROP_UNBINNED)

    scope = control.microscope.Microscope.build_from_global_config(True)
    acquired: Dict[PlaneKey, np.ndarray] = {}
    finished = threading.Event()
    run = PlateRun(plate=Path(), planned={}, acquired=acquired, shape=(nt, n_channels, nz), mpc=None)

    def on_image(frame, info):
        # The array in the frame is the one given to the save job (MultiPointWorker._image_callback).
        acquired[(str(info.region_id), info.fov, info.time_point, info.configuration_idx, info.z_index)] = (
            frame.frame.copy()
        )
        if on_first_image is not None and len(acquired) == 1:
            on_first_image()
        if abort_after_images is not None and len(acquired) == abort_after_images:
            run.mpc.request_abort_aquisition()

    def on_finished():
        try:
            if at_finish is not None:
                run.finish_note = at_finish(run.mpc, run.plate)
        finally:
            finished.set()

    callbacks = dataclasses.replace(NoOpCallbacks, signal_new_image=on_image, signal_acquisition_finished=on_finished)
    mpc = ts.get_test_multi_point_controller(microscope=scope, callbacks=callbacks)
    run.mpc = mpc

    stage_config = mpc.stage.get_config()
    x0 = stage_config.X_AXIS.MIN_POSITION + 15.0
    y0 = stage_config.Y_AXIS.MIN_POSITION + 12.0
    z0 = stage_config.Z_AXIS.MIN_POSITION + 1.0
    mpc.scanCoordinates.clear_regions()
    for i, well in enumerate(wells):
        if places is not None:  # regions that are not wells: (row, column) of a 9 mm grid for each
            row, col = places[i]
        else:
            letters, digits = _well_row_col(well)
            row, col = ord(letters) - ord("A"), int(digits) - 1
        mpc.scanCoordinates.add_flexible_region(well, x0 + 9.0 * col, y0 + 9.0 * row, z0, nx, ny)
    run.planned = {name: len(coords) for name, coords in mpc.scanCoordinates.region_fov_coordinates.items()}
    mpc.set_xy_mode(xy_mode)  # set by the wellplate tab only: the flexible tab runs with what was left
    mpc.set_widget_type(widget_type)

    channel_names = [m.name for m in mpc.liveController.get_channels(scope.objective_store.current_objective)]
    mpc.set_selected_configurations(selected_configurations_name=channel_names[:n_channels])
    mpc.set_NZ(nz)
    mpc.set_deltaZ(1.5)
    mpc.set_Nt(nt)
    mpc.set_deltat(0)
    mpc.set_z_stack_order(z_stack_order)

    base_path = ts.new_acquisition_base_path()
    mpc.set_base_path(base_path)
    mpc.start_new_experiment("plate", add_timestamp=False)
    run.plate = Path(base_path) / "plate" / "plate.ome.zarr"

    mpc.run_acquisition()
    assert finished.wait(120), "the acquisition did not report its end"
    mpc.thread.join(30)
    return run


def fov_dirs(run: PlateRun) -> Dict[Tuple[str, int], Path]:
    """The FOV folders that exist on disk, by (well, fov)."""
    found = {}
    for well, n_fovs in run.planned.items():
        letters, digits = _well_row_col(well)
        for fov in range(n_fovs):
            fov_dir = run.plate / letters / digits / str(fov)
            if (fov_dir / "0" / "zarr.json").is_file():
                found[(well, fov)] = fov_dir
    return found


def read_plane(fov_dir: Path, t: int, c: int, z: int, array: str = "0") -> np.ndarray:
    """A plane as saved (array 0), or a preview of its stack (array preview_middle or preview_mip, z 0)."""
    spec = {"driver": "zarr3", "kvstore": {"driver": "file", "path": str(fov_dir / array)}}
    return np.asarray(tensorstore.open(spec, read=True).result()[t, c, z, :, :].read().result())


def marked_complete(fov_dir: Path) -> bool:
    attributes = json.loads((fov_dir / "zarr.json").read_text())["attributes"]
    return attributes["_squid"]["acquisition_complete"] is True


@pytest.mark.parametrize("z_stack_order", ["CHANNEL FIRST", "Z FIRST"])
def test_every_plane_of_a_plate_run_is_saved_as_acquired(monkeypatch, z_stack_order):
    run = run_plate(monkeypatch, z_stack_order=z_stack_order)  # 3 wells x 2 FOVs x 2 t x 2 channels x 2 z

    dirs = fov_dirs(run)
    assert sorted(dirs) == [(well, fov) for well in ("A1", "A2", "B1") for fov in range(2)]
    assert len(run.acquired) == 48
    # Every simulated image differs, so a plane saved under another index would not compare equal below.
    assert len({image.tobytes() for image in run.acquired.values()}) == 48
    for (well, fov, t, c, z), image in run.acquired.items():
        np.testing.assert_array_equal(read_plane(dirs[(well, fov)], t, c, z), image)

    plate = json.loads((run.plate / "zarr.json").read_text())["attributes"]["ome"]["plate"]
    assert [w["path"] for w in plate["wells"]] == ["A/1", "A/2", "B/1"]


@pytest.mark.parametrize("z_stack_order", ["CHANNEL FIRST", "Z FIRST"])
def test_every_stack_of_a_plate_run_gets_its_previews(monkeypatch, z_stack_order):
    """What a viewer of the whole plate reads in place of the full planes: the middle plane and the max over z of
    every FOV, time point and channel, 8 times smaller."""
    from control.core.zarr_writer import preview_of

    # On, as by default: a machine's .ini with zarr_previews = False must not fail this test.
    monkeypatch.setattr(control._def, "ZARR_PREVIEWS", True)
    run = run_plate(monkeypatch, z_stack_order=z_stack_order)  # 2 z planes: the middle one is z 1

    dirs = fov_dirs(run)
    assert len(run.acquired) == 48
    for well, fov, t, c in {key[:4] for key in run.acquired}:
        small = [preview_of(run.acquired[(well, fov, t, c, z)]) for z in range(2)]
        np.testing.assert_array_equal(read_plane(dirs[(well, fov)], t, c, 0, "preview_middle"), small[1])
        np.testing.assert_array_equal(read_plane(dirs[(well, fov)], t, c, 0, "preview_mip"), np.maximum(*small))
    for fov_dir in dirs.values():
        assert sorted(entry.name for entry in fov_dir.iterdir()) == ["0", "preview_middle", "preview_mip", "zarr.json"]
        levels = json.loads((fov_dir / "zarr.json").read_text())["attributes"]["ome"]["multiscales"][0]["datasets"]
        assert [level["path"] for level in levels] == ["0"]
        assert marked_complete(fov_dir)


def test_a_plate_run_with_previews_turned_off_is_saved_as_before(monkeypatch):
    monkeypatch.setattr(control._def, "ZARR_PREVIEWS", False)

    run = run_plate(monkeypatch, wells=("A1",), nt=1)

    dirs = fov_dirs(run)
    assert len(run.acquired) == 8
    for (well, fov, t, c, z), image in run.acquired.items():
        np.testing.assert_array_equal(read_plane(dirs[(well, fov)], t, c, z), image)
    for fov_dir in dirs.values():
        assert sorted(entry.name for entry in fov_dir.iterdir()) == ["0", "zarr.json"]


def test_an_aborted_run_marks_only_fully_written_fovs_complete(monkeypatch):
    run = run_plate(monkeypatch, nt=3, abort_after_images=10)

    nt, n_channels, nz = run.shape
    dirs = fov_dirs(run)
    for (well, fov), fov_dir in dirs.items():
        written = sum(
            (well, fov, t, c, z) in run.acquired for t in range(nt) for c in range(n_channels) for z in range(nz)
        )
        assert marked_complete(fov_dir) == (written == nt * n_channels * nz), f"{well} fov {fov}: {written} planes"
    assert dirs and not all(marked_complete(fov_dir) for fov_dir in dirs.values())
    for (well, fov, t, c, z), image in run.acquired.items():  # what was written stays readable
        np.testing.assert_array_equal(read_plane(dirs[(well, fov)], t, c, z), image)


def test_at_the_finished_signal_every_fov_is_marked_and_the_save_process_is_gone(monkeypatch):
    def at_finish(mpc, plate):
        alive = [runner.is_alive() for _, runner in mpc.multiPointWorker._job_runners if runner is not None]
        marks = [marked_complete(fov_dir) for fov_dir in sorted(plate.glob("*/*/*")) if (fov_dir / "0").is_dir()]
        return alive, marks

    run = run_plate(monkeypatch, at_finish=at_finish)

    alive, marks = run.finish_note
    assert alive and not any(alive), "a save process was still running when the run was reported finished"
    assert len(marks) == 6 and all(marks)


def test_a_save_process_that_does_not_exit_does_not_hold_the_run_forever(monkeypatch, caplog):
    monkeypatch.setattr(MultiPointWorker, "RUNNER_SHUTDOWN_TIMEOUT_S", 1.0, raising=False)
    acquiring = threading.Event()  # a save process replaced before the run starts is shut down as usual
    release = threading.Event()
    shutdown_called_at = []
    real_shutdown = JobRunner.shutdown

    def stuck_shutdown(self, timeout_s=1.0):
        if acquiring.is_set():
            shutdown_called_at.append(time.monotonic())
            release.wait(60)
        real_shutdown(self, timeout_s)

    monkeypatch.setattr(JobRunner, "shutdown", stuck_shutdown)
    try:
        with caplog.at_level(logging.ERROR):
            run = run_plate(
                monkeypatch,
                wells=("A1",),
                nx=1,
                n_channels=1,
                nz=1,
                nt=1,
                on_first_image=acquiring.set,
                at_finish=lambda *_: time.monotonic(),
            )
    finally:
        release.set()

    assert shutdown_called_at, "the save process was never asked to shut down"
    assert run.finish_note - shutdown_called_at[0] < 10
    assert any("did not shut down" in record.getMessage() for record in caplog.records)


def test_the_queue_limit_is_reset_once_per_run(monkeypatch):
    """A reset at every time point forgets the images still waiting to be saved, so the queue could grow by its
    limit at each time point when saving is slower than imaging."""
    resets = []
    real_reset = BackpressureController.reset

    def counting_reset(self):
        resets.append(1)
        real_reset(self)

    monkeypatch.setattr(BackpressureController, "reset", counting_reset)

    run_plate(monkeypatch, wells=("A1",), nx=1, n_channels=1, nz=1, nt=3)

    assert len(resets) == 1


def test_the_save_process_is_started_fresh_whatever_the_platform_default():
    # Linux forks by default, and TensorStore aborts in a forked child of a process that has used it.
    before = multiprocessing.get_start_method()
    default = "fork" if "fork" in multiprocessing.get_all_start_methods() else before
    multiprocessing.set_start_method(default, force=True)
    try:
        with fresh_save_process():
            assert multiprocessing.get_start_method() == "spawn"
        assert multiprocessing.get_start_method() == default
    finally:
        multiprocessing.set_start_method(before, force=True)
