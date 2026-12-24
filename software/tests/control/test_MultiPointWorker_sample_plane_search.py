"""The sample plane search in MultiPointWorker.acquire_at_position: cells on a gel, some tens of um above the plane
laser AF locks on, at a height that changes over the well.

A bare worker gets a fake stage that tracks z and a fake camera whose frames are sharpest at the sample's plane,
so the tests check where each FOV is imaged, where z is left, and what the search does to the camera.
"""

import csv
import dataclasses
import os
import threading
from unittest.mock import MagicMock

import numpy as np
import pytest

from control._def import TriggerMode
from control.core import sample_plane_search as sps
from control.core.sample_plane_search import HeightPredictor, SamplePlaneSearchParams, SamplePlaneSearchRecord
from tests.control.test_MultiPointWorker_z_stack_order import _FakeLaserAF, _worker

PARAMS = SamplePlaneSearchParams(min_um=0.0, max_um=150.0)
REFERENCE_MM = 1.0  # where the fake stage starts


class _FakeCamera:
    """Frames of a texture whose contrast peaks where the stage z is at the sample (9 um wide at half height)."""

    def __init__(self, stage, sample_z_mm, contrast=60.0):
        self._stage = stage
        self.sample_z_mm = sample_z_mm  # None: nothing to focus on
        self._contrast = contrast
        rng = np.random.default_rng(0)
        self._texture = np.kron(rng.random((16, 16)), np.ones((8, 8)))  # features that survive 4x4 binning
        self.callbacks_enabled = True
        self.callbacks_history = []
        self.triggers = []  # the illumination_time of each trigger
        self.frame_z_mm = []  # stage z of every frame read
        self.no_frames = False

    def get_callbacks_enabled(self):
        return self.callbacks_enabled

    def enable_callbacks(self, enabled):
        self.callbacks_enabled = enabled
        self.callbacks_history.append(enabled)

    def get_ready_for_trigger(self):
        return True

    def get_exposure_time(self):
        return 50.0

    def get_total_frame_time(self):
        return 60.0

    def send_trigger(self, illumination_time=None):
        self.triggers.append(illumination_time)

    def read_frame(self):
        if self.no_frames:
            return None
        assert not self.callbacks_enabled, "a search frame must not reach the acquisition's image callback"
        self.frame_z_mm.append(self._stage.z_mm)
        amplitude = 1.0
        if self.sample_z_mm is not None:
            off_um = (self._stage.z_mm - self.sample_z_mm) * 1000
            amplitude += self._contrast / (1 + (off_um / 4.5) ** 2)
        # the metric goes with the square of the amplitude
        return (1000 + 100 * np.sqrt(amplitude) * self._texture).astype(np.uint16)


def _search_worker(sample_height_um=60.0, tmp_path=None, params=PARAMS, **kwargs):
    kwargs.setdefault("nz", 1)
    w = _worker(kwargs.pop("order", "CHANNEL FIRST"), tmp_path=tmp_path, **kwargs)
    sample_z_mm = None if sample_height_um is None else REFERENCE_MM + sample_height_um / 1000
    w.camera = _FakeCamera(w.stage, sample_z_mm)
    w._sample_plane_search = params
    w._sample_plane_predictor = HeightPredictor()
    w._ready_for_next_trigger = threading.Event()
    w._ready_for_next_trigger.set()
    w.experiment_path = os.path.join(w.base_path, "exp")
    if tmp_path is not None:
        w._sample_plane_record = SamplePlaneSearchRecord(w.experiment_path)
    return w


def _image_z_um(w):
    return [z for _, _, z in w.frames]


def test_a_fov_is_imaged_at_the_plane_found_above_the_reference_plane():
    w = _search_worker(sample_height_um=61.3)

    w.acquire_at_position("A1", "/tmp", 0)

    assert _image_z_um(w) == pytest.approx([REFERENCE_MM * 1000 + 61.3] * 2, abs=0.5)  # both channels


def test_z_is_back_at_the_reference_plane_after_the_fov():
    # Laser AF at the next FOV starts from here: it only reaches so far from the glass.
    w = _search_worker(sample_height_um=61.3)
    w.acquire_at_position("A1", "/tmp", 0)
    assert w.stage.z_mm == pytest.approx(REFERENCE_MM)


@pytest.mark.parametrize("order", ["CHANNEL FIRST", "Z FIRST"])
def test_a_from_center_stack_is_centred_on_the_plane_found(order):
    w = _search_worker(sample_height_um=40.0, nz=5, order=order, z_stacking_config="FROM CENTER", channels=("A",))

    w.acquire_at_position("A1", "/tmp", 0)

    found_um = REFERENCE_MM * 1000 + 40.0
    assert _image_z_um(w) == pytest.approx([found_um + 2 * k for k in (-2, -1, 0, 1, 2)], abs=0.5)
    assert w.stage.z_mm == pytest.approx(REFERENCE_MM)


def test_a_from_bottom_stack_starts_at_the_plane_found():
    w = _search_worker(sample_height_um=40.0, nz=3, channels=("A",))
    w.acquire_at_position("A1", "/tmp", 0)
    found_um = REFERENCE_MM * 1000 + 40.0
    assert _image_z_um(w) == pytest.approx([found_um, found_um + 2, found_um + 4], abs=0.5)
    assert w.stage.z_mm == pytest.approx(REFERENCE_MM)


def test_the_reference_plane_is_where_laser_af_puts_z():
    w = _search_worker(sample_height_um=None)
    glass_mm = 1.012  # laser AF finds the glass 12 um above where z was
    w.camera.sample_z_mm = glass_mm + 0.045
    laser_af = _FakeLaserAF(w.stage, references=[glass_mm])
    w.laser_auto_focus_controller, w.do_reflection_af = laser_af, True
    del w.perform_autofocus

    w.acquire_at_position("A1", "/tmp", 0)

    assert _image_z_um(w) == pytest.approx([glass_mm * 1000 + 45.0] * 2, abs=0.5)
    assert w.stage.z_mm == pytest.approx(glass_mm)
    assert min(w.camera.frame_z_mm) == pytest.approx(glass_mm)  # the range is measured from the glass


def test_the_search_still_runs_where_laser_af_failed_but_does_not_teach_the_fovs_next_to_it():
    w = _search_worker(sample_height_um=45.0)
    laser_af = _FakeLaserAF(w.stage, references=[1.0], fail_calls=(1,))
    w.laser_auto_focus_controller, w.do_reflection_af = laser_af, True
    w._laser_af_record = None
    w._save_laser_af_diagnostic = MagicMock()
    del w.perform_autofocus

    w.acquire_at_position("A1", "/tmp", 0)

    assert _image_z_um(w) == pytest.approx([REFERENCE_MM * 1000 + 45.0] * 2, abs=0.5)
    assert w._sample_plane_predictor.predict("A1", 1, 10.0, 20.0) is None


def test_the_next_fov_starts_around_the_height_of_the_one_before():
    w = _search_worker(sample_height_um=60.0)
    w.acquire_at_position("A1", "/tmp", 0)
    whole_range = len(w.camera.frame_z_mm)

    del w.camera.frame_z_mm[:]
    w.camera.sample_z_mm = REFERENCE_MM + 0.0615  # the gel is 1.5 um thicker at the next FOV
    del w.frames[:]
    w.acquire_at_position("A1", "/tmp", 1)

    assert _image_z_um(w) == pytest.approx([REFERENCE_MM * 1000 + 61.5] * 2, abs=0.5)
    assert len(w.camera.frame_z_mm) < whole_range / 2
    assert min(w.camera.frame_z_mm) > REFERENCE_MM + 0.030  # nowhere near the glass


def test_a_fov_with_nothing_to_focus_on_is_imaged_at_the_reference_plane_without_a_prediction():
    w = _search_worker(sample_height_um=None)
    w.acquire_at_position("A1", "/tmp", 0)
    assert _image_z_um(w) == pytest.approx([REFERENCE_MM * 1000] * 2)


def test_a_fov_with_nothing_to_focus_on_is_imaged_at_the_height_of_the_fovs_next_to_it():
    w = _search_worker(sample_height_um=60.0)
    w.acquire_at_position("A1", "/tmp", 0)

    w.camera.sample_z_mm = None  # no cells in the next FOV
    del w.frames[:]
    w.acquire_at_position("A1", "/tmp", 1)

    assert _image_z_um(w) == pytest.approx([REFERENCE_MM * 1000 + 60.0] * 2, abs=0.5)
    assert w.stage.z_mm == pytest.approx(REFERENCE_MM)


def test_a_sample_above_the_range_is_imaged_at_the_top_of_the_range_with_a_warning():
    w = _search_worker(sample_height_um=170.0)
    w.acquire_at_position("A1", "/tmp", 0)
    assert _image_z_um(w) == pytest.approx([REFERENCE_MM * 1000 + 150.0] * 2)
    assert any("above the top of the range" in str(c) for c in w._log.warning.call_args_list)


def test_the_search_frames_are_of_the_first_channel_and_stay_out_of_the_image_callback():
    w = _search_worker()
    w.acquire_at_position("A1", "/tmp", 0)

    w.liveController.set_microscope_mode.assert_called_once_with(w.selected_configurations[0])
    assert w.camera.callbacks_history == [False, True]
    assert w.camera.callbacks_enabled


def test_a_software_trigger_search_frame_has_the_illumination_on_and_then_off():
    w = _search_worker()
    w.acquire_at_position("A1", "/tmp", 0)

    n = len(w.camera.frame_z_mm)
    assert n > 0 and w.camera.triggers == [None] * n
    assert w.liveController.turn_on_illumination.call_count == n
    assert w.liveController.turn_off_illumination.call_count == n


def test_a_hardware_trigger_search_frame_strobes_the_illumination_for_the_exposure():
    w = _search_worker()
    w.liveController.trigger_mode = TriggerMode.HARDWARE
    w.acquire_at_position("A1", "/tmp", 0)

    assert w.camera.triggers == [50.0] * len(w.camera.frame_z_mm)
    w.liveController.turn_on_illumination.assert_not_called()


def test_an_abort_during_the_search_images_nothing_and_returns_z():
    w = _search_worker()
    w.abort_requested_fn = lambda: len(w.camera.frame_z_mm) >= 5

    w.acquire_at_position("A1", "/tmp", 0)

    assert w.frames == []
    assert w.stage.z_mm == pytest.approx(REFERENCE_MM)
    assert w.camera.callbacks_enabled
    assert w._timepoint_fov_count == 0


def test_a_camera_that_gives_no_frame_ends_the_search_with_an_error_and_the_callbacks_back_on():
    w = _search_worker()
    w.camera.no_frames = True
    with pytest.raises(TimeoutError, match="No camera frame"):
        w.acquire_at_position("A1", "/tmp", 0)
    assert w.camera.callbacks_enabled
    assert w.liveController.turn_off_illumination.call_count == 1


def test_an_image_still_on_its_way_to_the_callback_is_waited_for_before_the_callbacks_go_off():
    w = _search_worker()
    w._ready_for_next_trigger.clear()
    w.camera.get_total_frame_time = lambda: -10_000 + 50.0  # a frame wait of 0.05 s
    with pytest.raises(TimeoutError, match="last image did not arrive"):
        w.acquire_at_position("A1", "/tmp", 0)
    assert w.camera.callbacks_history == []


def test_a_time_lapse_comes_back_to_the_reference_plane_not_to_the_sample():
    # At the next time point laser AF runs from this z, and the search starts from it again.
    w = _search_worker(sample_height_um=61.3)
    w.Nt = 3
    w._alignment_widget = None
    w.stage.move_x_to = lambda x_mm: None
    w.stage.move_y_to = lambda y_mm: None

    w.acquire_at_position("A1", "/tmp", 0)
    assert w._last_time_point_z_pos[("A1", 0)] == pytest.approx(REFERENCE_MM)

    w.time_point = 1
    w.stage.z_mm = 1.2  # wherever the last FOV of the time point left it
    w._move_to_coordinate_once((10.0, 20.0), "A1", 0)
    assert w.stage.z_mm == pytest.approx(REFERENCE_MM)

    del w.frames[:]
    del w.camera.frame_z_mm[:]
    w.acquire_at_position("A1", "/tmp", 0)
    assert _image_z_um(w) == pytest.approx([REFERENCE_MM * 1000 + 61.3] * 2, abs=0.5)
    assert len(w.camera.frame_z_mm) <= 13  # the FOV predicts itself


def test_contrast_autofocus_does_not_run_as_well():
    w = _search_worker()
    w.do_autofocus = True
    w.autofocusController = MagicMock()
    w.objectiveStore = MagicMock()
    del w.perform_autofocus

    w.acquire_at_position("A1", "/tmp", 0)

    w.autofocusController.autofocus.assert_not_called()
    assert _image_z_um(w) == pytest.approx([REFERENCE_MM * 1000 + 60.0] * 2, abs=0.5)


def test_a_plane_found_where_laser_af_failed_takes_the_channel_offsets():
    w = _search_worker(sample_height_um=45.0, offsets={"A": 0.0, "B": 3.0})
    w.perform_autofocus = MagicMock(return_value=False)  # laser AF failed at this FOV

    w.acquire_at_position("A1", "/tmp", 0)

    found_um = REFERENCE_MM * 1000 + 45.0
    assert _image_z_um(w) == pytest.approx([found_um, found_um + 3.0], abs=0.5)
    assert w.stage.z_mm == pytest.approx(REFERENCE_MM)


def test_every_fov_gets_a_row_in_the_record(tmp_path):
    w = _search_worker(sample_height_um=61.3, tmp_path=tmp_path)
    w.acquire_at_position("A1", "/tmp", 0)
    w.camera.sample_z_mm = None
    w.acquire_at_position("A1", "/tmp", 1)
    w._sample_plane_record.close()

    with open(tmp_path / "exp" / sps.CSV_NAME, newline="") as f:
        rows = list(csv.DictReader(f))
    assert [r["outcome"] for r in rows] == [sps.FOUND, sps.NO_CONTRAST]
    first, second = rows
    assert first["region"] == "A1" and first["fov"] == "0" and first["reference_ok"] == "True"
    assert float(first["reference_z_um"]) == pytest.approx(1000.0)
    assert float(first["height_um"]) == pytest.approx(61.3, abs=0.5)
    assert float(first["z_um"]) == pytest.approx(1061.3, abs=0.5)
    assert first["predicted_um"] == ""
    assert int(first["n_frames"]) == len(first["heights_um"].split(";")) == len(first["metrics"].split(";"))
    # no cells: imaged at the height of the FOV before
    assert float(second["predicted_um"]) == pytest.approx(61.3, abs=0.5)
    assert float(second["height_um"]) == pytest.approx(61.3, abs=0.5)


def test_without_the_search_nothing_changes():
    w = _worker("CHANNEL FIRST", nz=1)
    w.camera = MagicMock()
    w.acquire_at_position("A1", "/tmp", 0)
    assert _image_z_um(w) == pytest.approx([REFERENCE_MM * 1000] * 2)
    w.camera.enable_callbacks.assert_not_called()


# ----------------------------------------------------------------------------- the survey and the map


def _survey_worker(tmp_path, coordinates, **kwargs):
    """A worker whose move_to_coordinate goes to the FOV's x and y at the reference z (the gel is the same
    everywhere in these tests, the camera does not look at x and y)."""
    import squid.abc

    w = _search_worker(tmp_path=tmp_path, **kwargs)
    w.time_point = 0
    visited = []
    w.stage.x_mm, w.stage.y_mm = 10.0, 20.0
    w.stage.get_pos = lambda: squid.abc.Pos(x_mm=w.stage.x_mm, y_mm=w.stage.y_mm, z_mm=w.stage.z_mm, theta_rad=None)

    def move_to_coordinate(coordinate_mm, region_id, fov):
        visited.append(fov)
        w.stage.x_mm, w.stage.y_mm, w.stage.z_mm = coordinate_mm[0], coordinate_mm[1], REFERENCE_MM
        return True

    w.move_to_coordinate = move_to_coordinate
    w.visited = visited
    return w


GRID = [(x, y) for y in (0.0, 3.0, 6.0, 9.0) for x in (0.0, 3.0, 6.0, 9.0)]  # 16 FOVs, 3 mm apart
SURVEYED = sps.survey_plan({"A1": GRID}, PARAMS.survey_spacing_mm, PARAMS.survey_max_per_region)["A1"]  # 4 of them


def test_the_survey_searches_the_whole_range_at_spread_fovs_and_images_nothing(tmp_path):
    w = _survey_worker(tmp_path, GRID, sample_height_um=61.3)
    assert w._sample_plane_survey_due()

    assert w._survey_sample_plane("A1", GRID, SURVEYED) is True

    assert w.visited == SURVEYED and len(w.visited) == 4
    assert w.frames == []  # nothing imaged
    assert w.stage.z_mm == pytest.approx(REFERENCE_MM)  # back at the reference plane
    assert w._sample_plane_predictor.n_points("A1") == 4
    w._sample_plane_record.close()
    rows = sps.read_rows(str(tmp_path / "exp" / sps.CSV_NAME))
    assert [r["phase"] for r in rows] == [sps.SURVEY] * 4 and {r["method"] for r in rows} == {"full"}
    assert all(r["predicted_um"] is None and r["n_frames"] > 25 for r in rows)  # no FOV started from another
    assert all(r["height_um"] == pytest.approx(61.3, abs=0.5) for r in rows)
    assert sorted(os.listdir(tmp_path / "exp" / sps.THUMBNAIL_DIR)) == sorted(r["thumbnail"] for r in rows)


def test_a_surveyed_fov_is_then_imaged_after_a_check_of_three_frames(tmp_path):
    w = _survey_worker(tmp_path, GRID, sample_height_um=61.3)
    w._survey_sample_plane("A1", GRID, SURVEYED)
    fov = w.visited[0]
    del w.camera.frame_z_mm[:]

    w.acquire_at_position("A1", "/tmp", fov)

    assert len(w.camera.frame_z_mm) == 3
    assert _image_z_um(w) == pytest.approx([REFERENCE_MM * 1000 + 61.3] * 2, abs=0.5)
    w._sample_plane_record.close()
    last = sps.read_rows(str(tmp_path / "exp" / sps.CSV_NAME))[-1]
    assert (last["phase"], last["method"], last["n_frames"]) == (sps.RUN, "check", 3)
    assert last["thumbnail"] == f"A1_{fov}_t0.jpg"


def test_the_survey_runs_once_at_the_first_time_point_and_not_with_a_map_or_a_spacing_of_zero(tmp_path):
    import dataclasses

    w = _survey_worker(tmp_path, GRID)
    w._sample_plane_surveyed = True
    assert not w._sample_plane_survey_due()
    w._sample_plane_surveyed, w.time_point = False, 1
    assert not w._sample_plane_survey_due()
    w.time_point = 0
    w._sample_plane_search = dataclasses.replace(PARAMS, survey_spacing_mm=0)
    assert not w._sample_plane_survey_due()
    w._sample_plane_search = PARAMS
    w._sample_plane_predictor.add_map_point("A1", 0.0, 0.0, 60.0, 50.0)
    assert not w._sample_plane_survey_due()
    w._sample_plane_search = None
    assert not w._sample_plane_survey_due()


def test_an_abort_during_the_survey_ends_it_with_z_back_at_the_reference_plane(tmp_path):
    w = _survey_worker(tmp_path, GRID, sample_height_um=61.3)
    w.abort_requested_fn = lambda: len(w.camera.frame_z_mm) >= 10
    assert w._survey_sample_plane("A1", GRID, SURVEYED) is False
    assert len(w.visited) == 1 and w.stage.z_mm == pytest.approx(REFERENCE_MM)
    assert w.camera.callbacks_enabled is True


def test_an_acquisition_can_start_from_the_map_of_an_earlier_one(tmp_path):
    survey = _survey_worker(tmp_path / "survey", GRID, sample_height_um=61.3)
    survey._survey_sample_plane("A1", GRID, SURVEYED)
    survey._sample_plane_record.close()

    w = _survey_worker(tmp_path / "run", GRID, sample_height_um=62.0)  # the gel swelled a little since
    w._load_sample_plane_map(str(tmp_path / "survey" / "exp" / sps.CSV_NAME))
    assert w._sample_plane_predictor.n_points("A1") == 4 and not w._sample_plane_survey_due()

    w.stage.x_mm, w.stage.y_mm = GRID[survey.visited[0]]
    w.acquire_at_position("A1", "/tmp", 0)  # the FOV's index is not the one the survey gave this place
    assert len(w.camera.frame_z_mm) == 3
    assert _image_z_um(w) == pytest.approx([REFERENCE_MM * 1000 + 62.0] * 2, abs=0.5)


def test_a_map_that_cannot_be_read_leaves_the_acquisition_to_survey_itself(tmp_path):
    w = _survey_worker(tmp_path, GRID)
    w._load_sample_plane_map(str(tmp_path / "nowhere.csv"))
    assert w._sample_plane_predictor.n_points() == 0 and w._sample_plane_survey_due()


def test_on_a_plate_a_well_the_survey_did_not_visit_starts_from_the_wells_around_it(tmp_path):
    # Three wells 9 mm apart with a gel about as thick in each; the survey looked at the first and the third.
    wells = {name: [(x, 0.0), (x + 0.8, 0.0)] for name, x in (("A1", 0.0), ("A2", 9.0), ("A3", 18.0))}
    w = _survey_worker(tmp_path, wells["A1"], sample_height_um=61.3)
    for name in ("A1", "A3"):
        w._survey_sample_plane(name, wells[name], [0])
    del w.camera.frame_z_mm[:]

    w.stage.x_mm, w.stage.y_mm = wells["A2"][0]
    w.acquire_at_position("A2", "/tmp", 0)
    first = len(w.camera.frame_z_mm)
    w.stage.x_mm, w.stage.y_mm = wells["A2"][1]
    w.acquire_at_position("A2", "/tmp", 1)

    w._sample_plane_record.close()
    rows = [r for r in sps.read_rows(str(tmp_path / "exp" / sps.CSV_NAME)) if r["phase"] == sps.RUN]
    assert [r["method"] for r in rows] == ["window", "check"]  # around the other wells' height, then next door
    assert rows[0]["predicted_um"] == pytest.approx(61.3, abs=0.5) and first < len(PARAMS.grid_um())
    assert all(r["height_um"] == pytest.approx(61.3, abs=0.5) for r in rows)


def _channels_applied(w):
    return [call.args[0].name for call in w.liveController.set_microscope_mode.call_args_list]


def test_the_search_looks_in_the_first_channel_unless_its_settings_name_another(tmp_path):
    w = _search_worker(sample_height_um=40.0)
    w.acquire_at_position("A1", "/tmp", 0)
    assert _channels_applied(w)[0] == "A"

    w = _search_worker(sample_height_um=40.0, tmp_path=tmp_path, params=dataclasses.replace(PARAMS, channel="B"))
    w.acquire_at_position("A1", "/tmp", 0)
    w._sample_plane_record.close()

    assert _channels_applied(w)[0] == "B"  # the search, then the FOV in the acquisition's order
    assert [(c, z) for _, c, z in w.frames] == [
        ("A", pytest.approx(REFERENCE_MM * 1000 + 40.0, abs=0.5)),
        ("B", pytest.approx(REFERENCE_MM * 1000 + 40.0, abs=0.5)),
    ]
    assert [r["channel"] for r in sps.read_rows(str(tmp_path / "exp" / sps.CSV_NAME))] == ["B"]


def test_the_search_can_look_in_a_channel_that_is_not_imaged(tmp_path):
    w = _search_worker(sample_height_um=40.0, tmp_path=tmp_path, params=dataclasses.replace(PARAMS, channel="Nuclei"))
    nuclei = MagicMock()
    nuclei.name = "Nuclei"
    w.objectiveStore = MagicMock(current_objective="20x")
    w.liveController.get_channel_by_name.side_effect = lambda objective, name: (
        nuclei if (objective, name) == ("20x", "Nuclei") else None
    )

    w.acquire_at_position("A1", "/tmp", 0)
    w._sample_plane_record.close()

    assert _channels_applied(w)[0] == "Nuclei"
    assert [c for _, c, _ in w.frames] == ["A", "B"]  # and no image of it
    assert [z for _, _, z in w.frames] == pytest.approx([REFERENCE_MM * 1000 + 40.0] * 2, abs=0.5)
    assert sps.read_rows(str(tmp_path / "exp" / sps.CSV_NAME))[0]["channel"] == "Nuclei"

    w._sample_plane_search = dataclasses.replace(PARAMS, channel="Gone")
    with pytest.raises(ValueError, match="'Gone' is not a channel of this objective"):
        w.acquire_at_position("A1", "/tmp", 1)
