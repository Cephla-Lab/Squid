"""A Select Wells run saved as Zarr is refused at its start when one of its regions is no well.

Select Wells says that the regions are the plate's wells, and Zarr then gives every region the folder of its well:
plate.ome.zarr/<row>/<column>. A region that is no well ("current", "tumor") has no row and column. Its save jobs
failed one by one, in the save process: the run looked normal and its images were not on disk. The wellplate tab
cannot make such a run from its plate map, but a run can start elsewhere: an acquisition.yaml or a fluidics
protocol step that says Select Wells and brings regions of its own.

The run is now refused where every run starts, before the stage is held or anything moves, and the refusal names
the region. Nothing else is refused: a run that is not saved as Zarr gives a region no folder of a well, and a
snap is a run at the current position whatever the tab is at.

In simulation. Needs no hardware.
"""

import dataclasses
import threading
from pathlib import Path

import pytest

import control._def
import control.microscope
import squid.config
import tests.control.test_stubs as ts
from control import utils
from control._def import FileSavingOption
from control.acquisition_yaml_loader import AcquisitionYAMLData
from control.core.acquisition_settings import apply_acquisition_settings
from control.core.multi_point_controller import NoOpCallbacks
from tests.control.test_zarr_non_well_regions import fresh_save_process, image_files


@pytest.mark.parametrize("name", ["A1", "H12", "AF48", "a1", "P24"])
def test_a_wells_name_is_row_letters_then_the_column_number(name):
    assert utils.is_well_name(name)


@pytest.mark.parametrize(
    "name",
    [
        "current",  # what Squid names the region where the stage is
        "tumor",
        "R0",  # the flexible tab's first region: a plate has no column 0
        "A01",  # Squid writes A1; the plate's folders would get a column "01" that its metadata calls 1
        "1A",
        "A-1",
        "A 1",
        "A1 ",
        "region_1",
        "12",
        "A",
        "",
        1,  # a name read from a file as a number
    ],
)
def test_any_other_name_is_no_wells_name(name):
    assert not utils.is_well_name(name)


@pytest.fixture
def scope(monkeypatch):
    monkeypatch.setattr(control._def, "MERGE_CHANNELS", False)
    monkeypatch.setattr(squid.config._camera_config, "crop_width", 512)
    monkeypatch.setattr(squid.config._camera_config, "crop_height", 512)
    scope = control.microscope.Microscope.build_from_global_config(True)
    yield scope
    scope.close()


def _run_ready_to_start(monkeypatch, scope, mode, regions, *, saving=FileSavingOption.ZARR_V3, callbacks=None):
    """A controller with everything set for a run of these regions: one FOV, one channel, one plane per region."""
    monkeypatch.setattr(control._def, "FILE_SAVING_OPTION", saving)
    mpc = ts.get_test_multi_point_controller(microscope=scope, **({"callbacks": callbacks} if callbacks else {}))
    stage_config = mpc.stage.get_config()
    x0 = stage_config.X_AXIS.MIN_POSITION + 15.0
    y0 = stage_config.Y_AXIS.MIN_POSITION + 12.0
    z0 = stage_config.Z_AXIS.MIN_POSITION + 1.0
    scope.stage.move_x_to(x0)
    scope.stage.move_y_to(y0)
    scope.stage.move_z_to(z0)
    mpc.scanCoordinates.clear_regions()
    for i, name in enumerate(regions):
        mpc.scanCoordinates.add_flexible_region(name, x0 + 9.0 * i, y0, z0, 1, 1)
    mpc.set_xy_mode(mode)
    names = [m.name for m in mpc.liveController.get_channels(scope.objective_store.current_objective)]
    mpc.set_selected_configurations(selected_configurations_name=names[:1])
    mpc.set_NZ(1)
    mpc.set_Nt(1)
    mpc.set_base_path(ts.new_acquisition_base_path())
    mpc.start_new_experiment("run", add_timestamp=False)
    return mpc


@pytest.mark.parametrize(
    "regions, named",
    [
        (("current",), "'current'"),  # a fluidics step with coordinates of its own
        (("A1", "tumor", "B2"), "'tumor'"),  # one region among wells
        (("R0", "R1"), "'R0'"),  # R1 is shaped like a well, R0 is not
    ],
)
def test_a_select_wells_run_with_a_region_that_is_no_well_is_refused_before_anything_moves(
    monkeypatch, scope, regions, named
):
    ended, started, stage_taken = threading.Event(), [], []
    callbacks = dataclasses.replace(
        NoOpCallbacks, signal_acquisition_start=started.append, signal_acquisition_finished=ended.set
    )
    mpc = _run_ready_to_start(monkeypatch, scope, "Select Wells", regions, callbacks=callbacks)
    take = scope.stage_motion.take
    monkeypatch.setattr(scope.stage_motion, "take", lambda reason: stage_taken.append(reason) or take(reason))
    position_before = scope.stage.get_pos()

    with fresh_save_process():  # only used when the run is not refused, which is this test failing
        refused = mpc.run_acquisition() is False
        if not refused:  # end the run before failing, so that the microscope can be closed
            mpc.request_abort_aquisition()
            ended.wait(120)
            mpc.thread.join(30)
    assert refused, "the run started"

    assert named in mpc.last_start_refusal and "Select Wells" in mpc.last_start_refusal
    assert mpc.last_end_reason == "failed_to_start"
    assert ended.is_set()  # whoever started it is told, as for every refused start
    assert stage_taken == [] and scope.stage_motion.holder is None  # the stage was never held
    assert scope.stage.get_pos() == position_before
    assert started == [] and not mpc.acquisition_in_progress()
    assert image_files(Path(mpc.base_path) / "run") == []


def test_the_refusal_names_every_region_that_is_no_well_up_to_three(monkeypatch, scope):
    mpc = _run_ready_to_start(monkeypatch, scope, "Select Wells", ("a", "b", "A1", "c", "d", "e"))

    assert mpc.select_wells_refusal().startswith("Regions 'a', 'b', 'c' and 2 more are not wells")


@pytest.mark.parametrize("mode", ["Current Position", "Manual", "Load Coordinates", "Flexible"])
def test_a_run_in_another_scan_mode_is_not_refused_for_its_regions_names(monkeypatch, scope, mode):
    mpc = _run_ready_to_start(monkeypatch, scope, mode, ("current", "tumor"))

    assert mpc.select_wells_refusal() is None


@pytest.mark.parametrize("saving", [s for s in FileSavingOption if s is not FileSavingOption.ZARR_V3])
def test_a_select_wells_run_that_is_not_saved_as_zarr_is_not_refused(monkeypatch, scope, saving):
    """Its files are named by region, in one folder: nothing is lost, and such runs are in use (a fluidics
    protocol step that images its own position while the wellplate tab is at Select Wells)."""
    mpc = _run_ready_to_start(monkeypatch, scope, "Select Wells", ("current",), saving=saving)

    assert mpc.select_wells_refusal() is None


def test_a_select_wells_run_that_saves_nothing_is_not_refused(monkeypatch, scope):
    mpc = _run_ready_to_start(monkeypatch, scope, "Select Wells", ("current",))
    mpc.set_skip_saving(True)

    assert mpc.select_wells_refusal() is None


def test_a_select_wells_run_of_wells_is_not_refused(monkeypatch, scope):
    mpc = _run_ready_to_start(monkeypatch, scope, "Select Wells", ("A1", "H12", "AF48"))

    assert mpc.select_wells_refusal() is None


def test_a_snap_is_not_refused_for_the_regions_a_scan_left_behind(monkeypatch, scope):
    """A snap images where the stage is and is saved as a run at the current position, whatever the tab is at;
    the regions of the last scan are not its regions."""
    ended = threading.Event()
    callbacks = dataclasses.replace(NoOpCallbacks, signal_acquisition_finished=ended.set)
    with fresh_save_process():
        mpc = _run_ready_to_start(monkeypatch, scope, "Select Wells", ("tumor",), callbacks=callbacks)

        assert mpc.run_acquisition(acquire_current_fov=True) is not False
        assert ended.wait(120), "the snap did not report its end"
        mpc.thread.join(30)

    assert mpc.last_start_refusal is None
    assert image_files(Path(mpc.base_path) / "run") == ["zarr/current/fov_0.ome.zarr/0/c/0/0/0/0/0"]


def _a_file_of(scope, mpc, *, widget_type, xy_mode, names):
    """What an acquisition.yaml or a fluidics protocol step hands to apply_acquisition_settings."""
    limits = mpc.stage.get_config()
    x0, y0 = limits.X_AXIS.MIN_POSITION + 15.0, limits.Y_AXIS.MIN_POSITION + 12.0
    z0 = limits.Z_AXIS.MIN_POSITION + 1.0
    regions = [{"name": name, "center_mm": [x0 + 9.0 * i, y0, z0]} for i, name in enumerate(names)]
    channels = [m.name for m in mpc.liveController.get_channels(scope.objective_store.current_objective)][:1]
    return AcquisitionYAMLData(
        widget_type=widget_type,
        xy_mode=xy_mode,
        nz=1,
        nt=1,
        channel_names=channels,
        wellplate_regions=regions if widget_type == "wellplate" else None,
        flexible_positions=regions if widget_type != "wellplate" else None,
    )


def test_a_run_from_a_file_of_the_flexible_tab_is_not_refused_for_the_select_wells_it_recorded(monkeypatch, scope):
    """The flexible tab used to hand no scan mode on, so its acquisition.yaml recorded what the wellplate tab
    was at: very often Select Wells. Run again from that file, it is a flexible run (apply_acquisition_settings),
    saved by region, and no scan of wells to be refused for regions named R0 or by hand."""
    mpc = _run_ready_to_start(monkeypatch, scope, "Current Position", ("A1",))
    data = _a_file_of(scope, mpc, widget_type="flexible", xy_mode="Select Wells", names=("R0", "tumor"))

    apply_acquisition_settings(mpc, mpc.scanCoordinates, scope, data)

    assert sorted(mpc.scanCoordinates.region_fov_coordinates) == ["R0", "tumor"]
    assert mpc.select_wells_refusal() is None


def test_a_run_from_a_file_of_the_wellplate_tab_is_refused_like_any_other(monkeypatch, scope):
    mpc = _run_ready_to_start(monkeypatch, scope, "Current Position", ("A1",))
    data = _a_file_of(scope, mpc, widget_type="wellplate", xy_mode="Select Wells", names=("current",))

    apply_acquisition_settings(mpc, mpc.scanCoordinates, scope, data)

    assert "'current'" in mpc.select_wells_refusal()
