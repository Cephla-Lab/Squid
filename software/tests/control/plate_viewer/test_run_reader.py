"""The plate viewer's reading of a run folder: the plan, the planes, pictures made from them."""

import os

import pytest

from control.plate_viewer import run_reader
from tests.control.plate_viewer import helpers


def three_wells(tmp_path, **kw):
    wells = {
        "A1": helpers.square_fovs(20.0, 16.0),
        "A2": helpers.square_fovs(29.0, 16.0),
        "B1": [(20.0, 25.0)],
    }
    run = tmp_path / "run_a"
    helpers.write_run_yaml(run, wells, **kw)
    return run


class TestPlan:
    def test_the_plan_is_read_from_the_yaml(self, tmp_path):
        run = three_wells(tmp_path, nz=5, nt=3, dz_mm=0.0015, dt_s=60.0, pixel_size_um=0.376)

        plan = run_reader.load_plan(str(run))

        assert plan.name == "run_a"
        assert (plan.rows, plan.cols) == (8, 12)
        assert [w.name for w in plan.wells] == ["A1", "A2", "B1"]
        assert [(w.row, w.col, w.path) for w in plan.wells] == [(0, 0, "A/1"), (0, 1, "A/2"), (1, 0, "B/1")]
        assert [(c.name, c.color) for c in plan.channels] == [
            ("Fluorescence 405 nm Ex", "#20ADF8"),
            ("Fluorescence 488 nm Ex", "#1FFF00"),
        ]
        assert (plan.nz, plan.nt) == (5, 3)
        assert plan.dz_um == pytest.approx(1.5)
        assert plan.dt_s == 60.0
        assert plan.pixel_size_um == pytest.approx(0.376)
        assert plan.objective == "20x"
        assert plan.plate_dir == os.path.join(str(run), "plate.ome.zarr")

    def test_fovs_get_their_place_in_the_wells_grid(self, tmp_path):
        plan = run_reader.load_plan(str(three_wells(tmp_path)))

        a1, _, b1 = plan.wells
        assert a1.grid == (2, 2)
        assert [(f.gx, f.gy) for f in a1.fovs] == [(0, 0), (1, 0), (0, 1), (1, 1)]  # x grows right, y grows down
        assert b1.grid == (1, 1)
        assert [(f.gx, f.gy) for f in b1.fovs] == [(0, 0)]

    def test_positions_a_micrometre_apart_share_a_grid_line(self, tmp_path):
        run = tmp_path / "r"
        helpers.write_run_yaml(run, {"C3": [(10.0, 5.0), (10.7, 5.0004), (10.0003, 5.7), (10.7, 5.7)]})

        well = run_reader.load_plan(str(run)).wells[0]

        assert well.grid == (2, 2)
        assert [(f.gx, f.gy) for f in well.fovs] == [(0, 0), (1, 0), (0, 1), (1, 1)]

    def test_visits_count_every_fov_at_every_time_point(self, tmp_path):
        plan = run_reader.load_plan(str(three_wells(tmp_path, nz=5, nt=3)))

        assert plan.n_fovs == 9
        assert plan.fov_index == ((0, 0), (0, 1), (0, 2), (0, 3), (1, 0), (1, 1), (1, 2), (1, 3), (2, 0))
        assert plan.planes_per_visit == 2 * 5
        assert plan.n_visits == 3 * 9

    def test_two_letter_rows_and_wells_outside_the_stated_plate(self, tmp_path):
        run = tmp_path / "r"
        helpers.write_run_yaml(run, {"AA3": [(1.0, 1.0)], "B30": [(2.0, 2.0)]}, plate=(8, 12))

        plan = run_reader.load_plan(str(run))

        assert [(w.row, w.col, w.path) for w in plan.wells] == [(26, 2, "AA/3"), (1, 29, "B/30")]
        assert (plan.rows, plan.cols) == (27, 30)  # the plate grows to hold every well of the run

    def test_a_plate_size_that_is_not_stated_is_taken_from_the_wells(self, tmp_path):
        run = tmp_path / "r"
        helpers.write_run_yaml(run, {"B2": [(1.0, 1.0)]}, plate=(None, None))

        plan = run_reader.load_plan(str(run))

        assert (plan.rows, plan.cols) == (2, 2)

    def test_leading_zeros_stay_in_the_wells_folder(self, tmp_path):
        run = tmp_path / "r"
        helpers.write_run_yaml(run, {"A01": [(1.0, 1.0)]})

        well = run_reader.load_plan(str(run)).wells[0]

        assert (well.row, well.col, well.path) == (0, 0, "A/01")

    def test_a_colour_that_is_missing_or_malformed_is_white(self, tmp_path):
        run = tmp_path / "r"
        helpers.write_run_yaml(run, {"A1": [(1.0, 1.0)]}, channels=(("a", None), ("b", "green"), ("c", "#12ab9F")))

        plan = run_reader.load_plan(str(run))

        assert [c.color for c in plan.channels] == ["#FFFFFF", "#FFFFFF", "#12AB9F"]

    def test_the_plan_as_json(self, tmp_path):
        plan = run_reader.load_plan(str(three_wells(tmp_path, nz=5, nt=3)))

        data = plan.to_json()

        assert data["name"] == "run_a"
        assert data["plate"] == {"rows": 8, "cols": 12}
        assert data["wells"][0] == {
            "name": "A1",
            "row": 0,
            "col": 0,
            "grid": [2, 2],
            "fovs": [[0, 0], [1, 0], [0, 1], [1, 1]],
        }
        assert data["channels"][0] == {"name": "Fluorescence 405 nm Ex", "color": "#20ADF8"}
        assert (data["nz"], data["nt"], data["dz_um"]) == (5, 3, pytest.approx(1.5))


class TestPlanProblems:
    def test_no_yaml_yet(self, tmp_path):
        with pytest.raises(run_reader.PlanNotReady):
            run_reader.load_plan(str(tmp_path))

    def test_a_folder_that_does_not_exist(self, tmp_path):
        with pytest.raises(run_reader.PlanNotReady):
            run_reader.load_plan(str(tmp_path / "nothing_here"))

    def test_a_run_that_is_not_a_plate_run(self, tmp_path):
        run = tmp_path / "r"
        helpers.write_run_yaml(run, {"A1": [(1.0, 1.0)]}, scan_section="flexible_scan")

        with pytest.raises(run_reader.PlanError, match="not a plate run"):
            run_reader.load_plan(str(run))

    def test_a_region_that_is_not_a_well(self, tmp_path):
        run = tmp_path / "r"
        helpers.write_run_yaml(run, {"region_1": [(1.0, 1.0)]})

        with pytest.raises(run_reader.PlanError, match="region_1"):
            run_reader.load_plan(str(run))

    def test_a_well_without_fovs(self, tmp_path):
        run = tmp_path / "r"
        path = helpers.write_run_yaml(run, {"A1": [(1.0, 1.0)]})
        text = open(path, encoding="utf-8").read()
        start = text.index("    fovs:")
        end = text.index("plate:")
        open(path, "w", encoding="utf-8").write(text[:start] + "    fovs: []\n" + text[end:])

        with pytest.raises(run_reader.PlanError, match="no FOV"):
            run_reader.load_plan(str(run))

    def test_a_yaml_that_does_not_parse(self, tmp_path):
        run = tmp_path / "r"
        run.mkdir()
        (run / "acquisition.yaml").write_text("channels: [unclosed\n  - {", encoding="utf-8")

        with pytest.raises(run_reader.PlanError, match="acquisition.yaml"):
            run_reader.load_plan(str(run))

    def test_no_channels(self, tmp_path):
        run = tmp_path / "r"
        helpers.write_run_yaml(run, {"A1": [(1.0, 1.0)]}, channels=())

        with pytest.raises(run_reader.PlanError, match="channel"):
            run_reader.load_plan(str(run))
