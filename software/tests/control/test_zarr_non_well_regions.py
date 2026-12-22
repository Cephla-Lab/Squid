"""Where a Zarr run is saved follows the run's scan mode, and the mode is said by whoever starts the run.

Select Wells says that the regions are the plate's wells: plate.ome.zarr/<row>/<column>. Any other mode:
zarr/<region>/fov_<n>.ome.zarr. The mode used to be what the wellplate tab had last handed on, also for a run
that the tab did not start or whose regions were no wells. Saved in the plate's folders, a region without a
column number made every save job fail: the images were shown and never written. Now:

- A snap (Snap Images: the FOV under the objective) is a run at the current position, whatever the tab is at.
- The flexible tab hands on a mode of its own, and the wellplate tab hands on Current Position for a sample
  without wells (a glass slide). Those two are tested at the tabs, in test_widgets.py.

Nothing looks at the regions' names. In simulation, through the real saving subprocess. Needs no hardware.
"""

import contextlib
import dataclasses
import multiprocessing
import threading
from pathlib import Path
from typing import List, Optional, Sequence

import pytest
import yaml

import control._def
import control.microscope
import squid.config
import tests.control.test_stubs as ts
from control.core.multi_point_controller import NoOpCallbacks

pytest.importorskip("tensorstore")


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


@dataclasses.dataclass
class Run:
    handed: List[str]  # the region of every image handed to saving
    folder: Path
    layouts: list  # the plate layouts sent to the mosaic view
    params: list  # the parameters every listener of the run's start was given
    mode_after: str  # the controller's scan mode once the run has ended

    @property
    def image_files(self) -> List[str]:
        return image_files(self.folder)

    @property
    def saved_scan_mode(self) -> str:
        return yaml.safe_load((self.folder / "acquisition.yaml").read_text())["acquisition"]["xy_mode"]


def run_in_mode(monkeypatch, mode: str, *, regions: Optional[Sequence[str]], widget_type: str = "wellplate") -> Run:
    """A run saved as Zarr: one FOV, one channel, one plane per region. mode is the controller's scan mode when
    the run starts: what the tab that starts the run has handed on. regions None is a snap (Snap Images), which
    no tab hands a mode on for: mode is then what the wellplate tab was left at."""
    monkeypatch.setattr(control._def, "FILE_SAVING_OPTION", control._def.FileSavingOption.ZARR_V3)
    monkeypatch.setattr(control._def, "MERGE_CHANNELS", False)
    monkeypatch.setattr(squid.config._camera_config, "crop_width", 512)
    monkeypatch.setattr(squid.config._camera_config, "crop_height", 512)
    with fresh_save_process():
        scope = control.microscope.Microscope.build_from_global_config(True)
        try:
            finished, handed, layouts, params = threading.Event(), [], [], []
            callbacks = dataclasses.replace(
                NoOpCallbacks,
                signal_acquisition_start=params.append,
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
            mpc.set_xy_mode(mode)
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
            mode_after = mpc.xy_mode
        finally:
            scope.close()
    return Run(handed, Path(base_path) / "run", layouts, params, mode_after)


@pytest.mark.parametrize("tab_mode", ["Select Wells", "Load Coordinates", "Manual", "Flexible"])
def test_a_snap_is_a_run_at_the_current_position_whatever_the_tab_is_at(monkeypatch, tab_mode):
    run = run_in_mode(monkeypatch, tab_mode, regions=None)

    assert [p.xy_mode for p in run.params] == ["Current Position"]  # what the listeners of the start are told
    assert run.saved_scan_mode == "Current Position"  # acquisition.yaml
    assert run.layouts == []  # a snap is not laid out on the plate
    assert run.handed == ["current"]
    assert run.image_files == ["zarr/current/fov_0.ome.zarr/0/c/0/0/0/0/0"]
    assert run.mode_after == tab_mode  # the tab's own setting is not touched


@pytest.mark.parametrize(
    "regions",
    [
        ("tumor", "edge"),  # named by hand
        ("R0", "R1"),  # the tab's own names: they were saved as row R, columns 0 and 1 of a plate
        ("A1", "B2"),  # named like wells by hand: still no wells
    ],
)
def test_a_run_of_the_flexible_tab_is_saved_by_region_whatever_its_regions_are_named(monkeypatch, regions):
    run = run_in_mode(monkeypatch, "Flexible", regions=regions, widget_type="flexible")

    assert sorted(run.handed) == sorted(regions)
    assert run.image_files == [f"zarr/{name}/fov_0.ome.zarr/0/c/0/0/0/0/0" for name in sorted(regions)]
    assert run.layouts == []  # no plate for the mosaic view
    assert run.saved_scan_mode == "Flexible"


def test_a_scan_of_a_glass_slide_is_saved_by_region(monkeypatch):
    """The wellplate tab scans a sample without wells where the stage is, as one region named "current"
    (ScanCoordinates.set_well_coordinates), and hands it on as a run at the current position."""
    run = run_in_mode(monkeypatch, "Current Position", regions=("current",))

    assert run.handed == ["current"]
    assert run.image_files == ["zarr/current/fov_0.ome.zarr/0/c/0/0/0/0/0"]
    assert run.layouts == []


def test_a_scan_of_selected_wells_is_saved_in_the_plates_folders(monkeypatch):
    run = run_in_mode(monkeypatch, "Select Wells", regions=("A1", "B2"))

    assert sorted(run.handed) == ["A1", "B2"]
    assert run.image_files == [f"plate.ome.zarr/{well}/0/0/c/0/0/0/0/0" for well in ("A/1", "B/2")]
    assert run.saved_scan_mode == "Select Wells"
    assert [sorted(layout.well_ids) for layout in run.layouts] == [["A1", "B2"]]  # the plate, for the mosaic view
