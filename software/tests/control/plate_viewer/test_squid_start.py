"""Squid's side: which runs are handed to the plate viewer when they start."""

import os
from types import SimpleNamespace

import pytest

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
        "saves_zarr, is_plate_run, skip_saving, enabled, expected",
        [
            (True, True, False, True, True),
            (False, True, False, True, False),
            (True, False, False, True, False),
            (True, True, True, True, False),
            (True, True, False, False, False),
            (False, False, True, False, False),
        ],
    )
    def test_only_a_saved_zarr_plate_run_with_the_preference_on(
        self, saves_zarr, is_plate_run, skip_saving, enabled, expected
    ):
        assert launcher.wants_plate_viewer(saves_zarr, is_plate_run, skip_saving, enabled) is expected


@pytest.mark.usefixtures("zarr_with_the_preference_on")
class TestPlateRunFolder:
    def test_a_select_wells_run_saved_as_zarr_gives_its_folder(self):
        assert launcher.plate_run_folder(parameters(), "wellplate") == os.path.join("/data", "run_1")

    def test_none_with_the_preference_off(self, monkeypatch):
        monkeypatch.setattr(control._def, "OPEN_PLATE_VIEWER", False)

        assert launcher.plate_run_folder(parameters(), "wellplate") is None

    def test_none_for_another_saving_format(self, monkeypatch):
        monkeypatch.setattr(control._def, "FILE_SAVING_OPTION", control._def.FileSavingOption.OME_TIFF)

        assert launcher.plate_run_folder(parameters(), "wellplate") is None

    @pytest.mark.parametrize("xy_mode", ["Current Position", "Manual", "Load Coordinates"])
    def test_none_for_another_scan_mode(self, xy_mode):
        assert launcher.plate_run_folder(parameters(xy_mode=xy_mode), "wellplate") is None

    def test_none_for_a_run_of_the_flexible_tab_even_with_select_wells_left_over(self):
        """The flexible tab does not set the scan mode, and its run file has no plate section."""
        assert launcher.plate_run_folder(parameters(), "flexible") is None

    def test_none_when_saving_is_skipped(self):
        assert launcher.plate_run_folder(parameters(skip_saving=True), "wellplate") is None

    @pytest.mark.parametrize("missing", [{"base_path": None}, {"experiment_ID": None}, {"base_path": ""}])
    def test_none_for_a_run_without_a_folder(self, missing):
        assert launcher.plate_run_folder(parameters(**missing), "wellplate") is None
