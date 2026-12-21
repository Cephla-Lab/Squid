"""Zarr saving of runs whose regions are not wells, while the wellplate tab is at Select Wells.

The scan mode is what the wellplate tab was left at. A snap (Snap Images: the FOV under the objective, a region
named "current") and a run of the flexible tab keep that mode, and their regions are not wells. Saved in the
plate's folders (plate.ome.zarr/<row>/<column>), a region without a column number made every save job fail:
the images were shown and never written.

In simulation, through the real saving subprocess. Needs no hardware.
"""

import contextlib
import dataclasses
import multiprocessing
import threading
from pathlib import Path
from typing import List, Optional, Sequence

import pytest

import control._def
import control.microscope
import squid.config
import tests.control.test_stubs as ts
from control import utils
from control.core.multi_point_controller import NoOpCallbacks

pytest.importorskip("tensorstore")


@pytest.mark.parametrize("name", ["A1", "B12", "AA3", "a1", "R0"])
def test_letters_then_digits_looks_like_a_well(name):
    assert utils.looks_like_well_id(name) is True


@pytest.mark.parametrize("name", ["current", "manual", "tumor", "region_1", "1A", "A1b", "A 1", "", "12"])
def test_any_other_name_does_not(name):
    assert utils.looks_like_well_id(name) is False


@contextlib.contextmanager
def fresh_save_process():
    """Start the save process as a fresh Python ("spawn", what Windows and macOS do) also where the default is
    "fork" (Linux): TensorStore aborts in a forked child of a process that has used it, and a test process may
    have (other test files write Zarr in-process)."""
    default = multiprocessing.get_start_method()
    if default == "spawn":
        yield
        return
    multiprocessing.set_start_method("spawn", force=True)
    try:
        yield
    finally:
        multiprocessing.set_start_method(default, force=True)


def image_files(run_folder: Path) -> List[str]:
    """The image files of a Zarr run (the chunks of every array named 0), as paths below the run's folder."""
    return sorted(
        p.relative_to(run_folder).as_posix()
        for p in run_folder.rglob("*")
        if p.is_file() and "/0/c/" in p.relative_to(run_folder).as_posix()
    )


def run_at_select_wells(monkeypatch, *, regions: Optional[Sequence[str]], widget_type: str = "wellplate"):
    """A run saved as Zarr with the scan mode at Select Wells: one FOV, one channel, one plane per region.
    regions None is a snap (Snap Images). Returns (the regions of the images handed to saving, the run's folder,
    the plate layouts sent to the mosaic view)."""
    monkeypatch.setattr(control._def, "FILE_SAVING_OPTION", control._def.FileSavingOption.ZARR_V3)
    monkeypatch.setattr(control._def, "MERGE_CHANNELS", False)
    monkeypatch.setattr(squid.config._camera_config, "crop_width", 512)
    monkeypatch.setattr(squid.config._camera_config, "crop_height", 512)
    with fresh_save_process():
        scope = control.microscope.Microscope.build_from_global_config(True)
        try:
            finished, handed, layouts = threading.Event(), [], []
            callbacks = dataclasses.replace(
                NoOpCallbacks,
                signal_new_image=lambda frame, info: handed.append(str(info.region_id)),
                signal_plate_view_init=layouts.append,
                signal_acquisition_finished=finished.set,
            )
            mpc = ts.get_test_multi_point_controller(microscope=scope, callbacks=callbacks)
            stage_config = mpc.stage.get_config()
            x0 = stage_config.X_AXIS.MIN_POSITION + 15.0
            y0 = stage_config.Y_AXIS.MIN_POSITION + 12.0
            z0 = stage_config.Z_AXIS.MIN_POSITION + 1.0
            scope.stage.move_x_to(x0)
            scope.stage.move_y_to(y0)
            scope.stage.move_z_to(z0)
            mpc.scanCoordinates.clear_regions()
            for i, name in enumerate(regions or ()):
                mpc.scanCoordinates.add_flexible_region(name, x0 + 9.0 * i, y0, z0, 1, 1)
            mpc.set_xy_mode("Select Wells")  # what the wellplate tab was left at
            mpc.set_widget_type(widget_type)
            names = [m.name for m in mpc.liveController.get_channels(scope.objective_store.current_objective)]
            mpc.set_selected_configurations(selected_configurations_name=names[:1])
            mpc.set_NZ(1)
            mpc.set_Nt(1)
            base_path = ts.new_acquisition_base_path()
            mpc.set_base_path(base_path)
            mpc.start_new_experiment("run", add_timestamp=False)

            assert mpc.run_acquisition(acquire_current_fov=regions is None) is not False
            assert finished.wait(120), "the acquisition did not report its end"
            mpc.thread.join(30)
        finally:
            scope.close()
    return handed, Path(base_path) / "run", layouts


def test_a_snap_is_saved(monkeypatch):
    handed, run, _ = run_at_select_wells(monkeypatch, regions=None)

    assert handed == ["current"]
    assert image_files(run) == ["zarr/current/fov_0.ome.zarr/0/c/0/0/0/0/0"]


def test_a_flexible_run_with_regions_named_by_hand_is_saved(monkeypatch):
    handed, run, _ = run_at_select_wells(monkeypatch, regions=("tumor", "edge"), widget_type="flexible")

    assert sorted(handed) == ["edge", "tumor"]
    assert image_files(run) == [
        "zarr/edge/fov_0.ome.zarr/0/c/0/0/0/0/0",
        "zarr/tumor/fov_0.ome.zarr/0/c/0/0/0/0/0",
    ]


@pytest.mark.parametrize(
    "regions, folders",
    [
        (("A1", "B2"), ["plate.ome.zarr/A/1", "plate.ome.zarr/B/2"]),  # selected wells
        (("R0", "R1"), ["plate.ome.zarr/R/0", "plate.ome.zarr/R/1"]),  # the flexible tab's own names: as before
    ],
)
def test_regions_named_like_wells_stay_in_the_plates_folders(monkeypatch, regions, folders):
    handed, run, _ = run_at_select_wells(monkeypatch, regions=regions)

    assert sorted(handed) == sorted(regions)
    assert image_files(run) == [f"{folder}/0/0/c/0/0/0/0/0" for folder in folders]


@pytest.mark.parametrize("regions", [None, ("tumor", "edge"), ("A1", "B2")])
def test_the_mosaic_view_gets_the_plate_layout_as_before(monkeypatch, regions):
    """Only where the Zarr files go follows the names. The mosaic view is told the plate layout at Select Wells
    whatever the regions are called, as it was: Squid's window gives every tile of such a run a place in it."""
    _, _, layouts = run_at_select_wells(monkeypatch, regions=regions)

    assert len(layouts) == 1
    assert sorted(layouts[0].well_ids) == sorted(regions or ["current"])
