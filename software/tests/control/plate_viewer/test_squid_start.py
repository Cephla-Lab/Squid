"""Squid's side: which runs are handed to the plate viewer when they start."""

import os
from types import SimpleNamespace

import pytest

import control
import control._def
from control.plate_viewer import launcher


def parameters(**changes):
    values = dict(base_path="/data", experiment_ID="run_1", xy_mode="Select Wells", skip_saving=False)
    values.update(changes)
    return SimpleNamespace(**values)


@pytest.fixture
def zarr_with_the_preference_on(monkeypatch):
    monkeypatch.setattr(control._def, "FILE_SAVING_OPTION", control._def.FileSavingOption.ZARR_V3)
    monkeypatch.setattr(control._def, "OPEN_PLATE_VIEWER", True)


class TestWantsPlateViewer:
    @pytest.mark.parametrize(
        "saves_zarr, one_array_per_fov, skip_saving, enabled, expected",
        [
            (True, True, False, True, True),
            (False, True, False, True, False),
            (True, False, False, True, False),
            (True, True, True, True, False),
            (True, True, False, False, False),
            (False, False, True, False, False),
        ],
    )
    def test_only_a_run_saved_as_zarr_fov_by_fov_with_the_preference_on(
        self, saves_zarr, one_array_per_fov, skip_saving, enabled, expected
    ):
        assert launcher.wants_plate_viewer(saves_zarr, one_array_per_fov, skip_saving, enabled) is expected


@pytest.mark.usefixtures("zarr_with_the_preference_on")
class TestPlateRunFolder:
    def test_a_select_wells_run_saved_as_zarr_gives_its_folder(self):
        assert launcher.plate_run_folder(parameters()) == os.path.join("/data", "run_1")

    def test_none_with_the_preference_off(self, monkeypatch):
        monkeypatch.setattr(control._def, "OPEN_PLATE_VIEWER", False)

        assert launcher.plate_run_folder(parameters()) is None

    def test_none_for_another_saving_format(self, monkeypatch):
        monkeypatch.setattr(control._def, "FILE_SAVING_OPTION", control._def.FileSavingOption.OME_TIFF)

        assert launcher.plate_run_folder(parameters()) is None

    @pytest.mark.parametrize("xy_mode", ["Current Position", "Manual", "Load Coordinates"])
    def test_a_run_of_another_scan_mode_gives_its_folder_too(self, xy_mode):
        """Also the flexible tab's runs, which carry the scan mode the wellplate tab last set: the viewer shows
        a run that is not one of wells as a list of regions."""
        assert launcher.plate_run_folder(parameters(xy_mode=xy_mode)) == os.path.join("/data", "run_1")

    @pytest.mark.parametrize("xy_mode", ["Current Position", "Manual", "Load Coordinates"])
    def test_none_for_a_run_saved_as_one_array_per_region(self, monkeypatch, xy_mode):
        """Squid's 6D option: the viewer reads one array per FOV."""
        monkeypatch.setattr(control._def, "ZARR_USE_6D_FOV_DIMENSION", True)

        assert launcher.plate_run_folder(parameters(xy_mode=xy_mode)) is None

    def test_selected_wells_are_saved_fov_by_fov_whatever_that_option(self, monkeypatch):
        monkeypatch.setattr(control._def, "ZARR_USE_6D_FOV_DIMENSION", True)

        assert launcher.plate_run_folder(parameters()) == os.path.join("/data", "run_1")

    def test_none_for_a_snap(self):
        """Snap Images saves the FOV under the objective as a run of its own. Handed over, every snap would
        take the place of the run on screen, and bring a browser window in front of Squid."""
        assert launcher.plate_run_folder(parameters(), snap=True) is None
        assert launcher.plate_run_folder(parameters(), snap=False) == os.path.join("/data", "run_1")

    def test_squid_says_whether_the_run_is_a_snap(self):
        """The call in Squid's window: a snap is known to the controller alone (run_acquisition_current_fov)."""
        import ast

        source = open(os.path.join(os.path.dirname(control.__file__), "gui_hcs.py"), encoding="utf-8").read()
        calls = [
            node
            for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "plate_run_folder"
        ]

        assert len(calls) == 1
        assert [ast.unparse(k.value) for k in calls[0].keywords if k.arg == "snap"] == [
            "self.run_acquisition_current_fov"
        ]

    def test_none_when_saving_is_skipped(self):
        assert launcher.plate_run_folder(parameters(skip_saving=True)) is None

    @pytest.mark.parametrize("missing", [{"base_path": None}, {"experiment_ID": None}, {"base_path": ""}])
    def test_none_for_a_run_without_a_folder(self, missing):
        assert launcher.plate_run_folder(parameters(**missing)) is None
