"""The plate viewer's reading of a run folder: the plan, the planes, pictures made from them."""

import json
import os

import numpy as np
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
        well = data["wells"][0]
        assert {k: v for k, v in well.items() if k not in ("mm", "corner_mm")} == {
            "name": "A1",
            "row": 0,
            "col": 0,
            "grid": [2, 2],
            "fovs": [[0, 0], [1, 0], [0, 1], [1, 1]],
        }
        # where each FOV is, from the well's smallest x and y: the page places the FOVs by these
        assert well["mm"] == [pytest.approx(p) for p in ([0, 0], [0.7, 0], [0, 0.7], [0.7, 0.7])]
        assert len(well["corner_mm"]) == 2 and data["matrix_um"] is None
        assert data["channels"][0] == {"name": "Fluorescence 405 nm Ex", "color": "#20ADF8"}
        assert (data["nz"], data["nt"], data["dz_um"]) == (5, 3, pytest.approx(1.5))


class TestImageToStage:
    """The objective calibration's record in acquisition.yaml, and what it says of two runs together."""

    def plan(self, folder, objective="20x", record=None):
        helpers.write_run_yaml(folder, {"A1": [(20.0, 16.0)]}, objective=objective, image_to_stage=record)
        return run_reader.load_plan(str(folder))

    def test_the_record_is_read(self, tmp_path):
        record = helpers.image_to_stage(0.5, 0.8, (-15.0, 9.0))

        plan = self.plan(tmp_path / "a", record=record)

        assert plan.image_to_stage.offset_um == (-15.0, 9.0) and plan.image_to_stage.reference == "4x"
        assert plan.to_json()["matrix_um"] == record["matrix_um_per_px"]

    @pytest.mark.parametrize(
        "record",
        [
            None,
            "yes",
            {},
            {"matrix_um_per_px": None},
            {"matrix_um_per_px": [[1, 0]]},
            {"matrix_um_per_px": [[0, 0], [0, 0]]},
            {"matrix_um_per_px": [[float("nan"), 0], [0, 1]]},
            {"matrix_um_per_px": [[1, 0], [0, 1]], "xy_offset_um": [1]},
        ],
    )
    def test_a_record_that_cannot_be_used_is_none(self, tmp_path, record):
        assert self.plan(tmp_path / "a", record=record).image_to_stage is None

    def test_the_shift_is_the_difference_of_the_offsets(self, tmp_path):
        run = self.plan(tmp_path / "a", "10x", helpers.image_to_stage(0.7, 0.8, (2.0, 3.0)))
        other = self.plan(tmp_path / "b", "20x", helpers.image_to_stage(0.4, 0.8, (-15.0, 9.0)))

        assert run_reader.shift_between(run, other) == ((17.0, -6.0), "")
        assert run_reader.shift_between(other, run) == ((-17.0, 6.0), "")

    def test_an_offset_that_is_not_known_is_named_not_taken_for_zero(self, tmp_path):
        known = self.plan(tmp_path / "a", "4x", helpers.image_to_stage(1.9, 0.8, (0.0, 0.0)))
        for i, (record, why) in enumerate(
            [
                (None, "20x was not calibrated"),
                (helpers.image_to_stage(0.4, 0.8, None), "the XY offset of 20x is not known"),
                (helpers.image_to_stage(0.4, 0.8, (1.0, 1.0), "10x"), "different objectives (4x, 10x)"),
            ]
        ):
            other = self.plan(tmp_path / f"b{i}", "20x", record)
            assert why in run_reader.shift_between(known, other)[1]
            assert why.split(" (")[0] in run_reader.shift_between(other, known)[1]


class TestRegionRuns:
    """A run whose regions are not the wells of a plate: the flexible tab's positions, and the wellplate tab's
    regions under other names than wells. It is shown as a list of regions."""

    def test_a_run_of_the_flexible_tab(self, tmp_path):
        run = tmp_path / "r"
        regions = {"R0": helpers.square_fovs(20.0, 16.0), "R1": [(31.0, 16.0)]}
        helpers.write_run_yaml(run, regions, scan_section="flexible_scan", xy_mode="Current Position")

        plan = run_reader.load_plan(str(run))

        assert plan.kind == "regions"
        assert [(w.name, w.row, w.col, w.grid, len(w.fovs)) for w in plan.wells] == [
            ("R0", None, None, (2, 2), 4),
            ("R1", None, None, (1, 1), 1),
        ]
        assert plan.fov_index == ((0, 0), (0, 1), (0, 2), (0, 3), (1, 0))
        as_json = plan.to_json()
        assert as_json["kind"] == "regions" and as_json["plate"] is None
        assert [(w["name"], w["row"], w["col"]) for w in as_json["wells"]] == [("R0", None, None), ("R1", None, None)]

    def test_a_plate_run_says_that_it_is_one(self, tmp_path):
        plan = run_reader.load_plan(str(three_wells(tmp_path)))

        assert plan.kind == "plate"
        assert plan.to_json()["kind"] == "plate" and plan.to_json()["plate"] == {"rows": 8, "cols": 12}

    def test_positions_of_the_flexible_tab_named_like_wells_are_regions_all_the_same(self, tmp_path):
        """With R0 deleted the flexible tab's list reads R1, R2: no plate has them as wells of its row R."""
        run = tmp_path / "r"
        helpers.write_run_yaml(run, {"R1": [(1.0, 1.0)], "R2": [(2.0, 1.0)]}, scan_section="flexible_scan")

        assert run_reader.load_plan(str(run)).kind == "regions"

    @pytest.mark.parametrize(
        "names",
        [
            ("current",),  # Current Position
            ("manual0", "manual1"),  # Manual
            ("A1", "tumour"),  # loaded coordinates under the user's own names
            ("A0",),  # no plate has a column 0
            ("A49",),  # nor a column 49: the largest plate is 32 x 48
            ("AG1",),  # nor a row 33
        ],
    )
    def test_regions_of_the_wellplate_tab_that_are_not_wells(self, tmp_path, names):
        run = tmp_path / "r"
        helpers.write_run_yaml(run, {name: [(1.0 + i, 1.0)] for i, name in enumerate(names)}, xy_mode="Manual")

        plan = run_reader.load_plan(str(run))

        assert plan.kind == "regions" and [w.name for w in plan.wells] == list(names)
        assert (plan.rows, plan.cols) == (0, 0)

    def test_planes_and_previews_are_read_from_the_regions_folders(self, tmp_path):
        """zarr/<region>/fov_<n>.ome.zarr: where Squid saves a run that is not one of selected wells."""
        run = tmp_path / "r"
        helpers.write_run_yaml(
            run,
            {"R0": helpers.square_fovs(20.0, 16.0), "R1": [(31.0, 16.0)]},
            nz=3,
            nt=1,
            scan_section="flexible_scan",
            xy_mode="Current Position",
        )
        plan = run_reader.load_plan(str(run))
        writer = helpers.PlateWriter(plan, previews=True, by_region=True)
        images = {(w, f, z): writer.write(w, f, 0, 1, z) for w, f in ((0, 3), (1, 0)) for z in range(3)}
        writer.close()
        reader = run_reader.PlaneReader(plan)
        try:
            layout = reader.layout()

            assert layout.by_region and layout.preview_step == 8 and layout.preview_mip
            assert run_reader.plane_file(plan, layout, 0, 3, 0, 1, 2) == os.path.join(
                str(run), "zarr", "R0", "fov_3.ome.zarr", "0", "c", "0", "1", "2", "0", "0"
            )
            for (w, f, z), image in images.items():
                np.testing.assert_array_equal(reader.read(w, f, 0, 1, z), image)
            assert reader.read(0, 0, 0, 1, 0) is None  # not imaged
            middle, mip = (
                reader.read_previews(name, [(1, 0, 0, 1)])[0]
                for name in (run_reader.PREVIEW_MIDDLE, run_reader.PREVIEW_MIP)
            )
            np.testing.assert_array_equal(middle, run_reader.bin_mean(images[(1, 0, 1)], 8))
            assert mip.shape == middle.shape and (mip >= middle).all()
        finally:
            reader.close()

    def test_regions_that_squid_saved_in_the_plates_folders_are_read_too(self, tmp_path):
        """The flexible tab leaves the scan mode as the wellplate tab set it. With Select Wells left over, Squid
        saves the flexible tab's run as a plate, a region's name split into letters and the rest: R0 is in
        plate.ome.zarr/R/0."""
        run = tmp_path / "r"
        helpers.write_run_yaml(
            run,
            {"R0": [(20.0, 16.0)], "R1": [(31.0, 16.0), (31.9, 16.0)]},
            nz=1,
            nt=1,
            scan_section="flexible_scan",
            xy_mode="Select Wells",
        )
        plan = run_reader.load_plan(str(run))
        writer = helpers.PlateWriter(plan)
        image = writer.write(1, 1, 0, 0, 0)
        writer.close()
        reader = run_reader.PlaneReader(plan)
        try:
            layout = reader.layout()

            assert plan.kind == "regions" and not layout.by_region
            assert run_reader.plane_file(plan, layout, 1, 1, 0, 0, 0).startswith(
                os.path.join(str(run), "plate.ome.zarr", "R", "1", "1", "0", "c")
            )
            np.testing.assert_array_equal(reader.read(1, 1, 0, 0, 0), image)
        finally:
            reader.close()

    def test_a_region_without_fovs_is_left_out(self, tmp_path):
        """Squid lists a region whose every FOV lies outside the stage's travel, with no FOV: nothing is imaged
        there. The other regions are shown."""
        run = tmp_path / "r"
        path = helpers.write_run_yaml(run, {"R0": [(1.0, 1.0)], "R1": [(2.0, 1.0)]}, scan_section="flexible_scan")
        text = open(path, encoding="utf-8").read()
        start = text.index("    fovs:")
        end = text.index("  - name: R1")
        open(path, "w", encoding="utf-8").write(text[:start] + "    fovs: []\n" + text[end:])

        plan = run_reader.load_plan(str(run))

        assert [w.name for w in plan.wells] == ["R1"] and plan.fov_index == ((0, 0),)

    def test_no_layout_before_the_first_image(self, tmp_path):
        run = tmp_path / "r"
        helpers.write_run_yaml(run, {"R0": [(1.0, 1.0)]}, scan_section="flexible_scan")
        reader = run_reader.PlaneReader(run_reader.load_plan(str(run)))

        assert reader.layout() is None and reader.read(0, 0, 0, 0, 0) is None


class TestPlanProblems:
    def test_no_yaml_yet(self, tmp_path):
        with pytest.raises(run_reader.PlanNotReady):
            run_reader.load_plan(str(tmp_path))

    def test_a_folder_that_does_not_exist(self, tmp_path):
        with pytest.raises(run_reader.PlanNotReady):
            run_reader.load_plan(str(tmp_path / "nothing_here"))

    def test_a_yaml_that_lists_nothing_to_image(self, tmp_path):
        run = tmp_path / "r"
        helpers.write_run_yaml(run, {})

        with pytest.raises(run_reader.PlanError, match="lists no well or region"):
            run_reader.load_plan(str(run))

    @pytest.mark.parametrize("name", ["../elsewhere", "a/b", "a\\b", "..", ".", "", "a.."])
    def test_a_region_whose_name_cannot_be_a_folder(self, tmp_path, name):
        """The name is a folder name on disk: one that would lead out of the run's folder is refused. In the
        plate's folders Squid splits a name into its letters and the rest, so the rest counts too: a.. would
        be the folder A/.. there."""
        run = tmp_path / "r"
        helpers.write_run_yaml(run, {"R0": [(1.0, 1.0)], name: [(2.0, 1.0)]}, scan_section="flexible_scan")

        with pytest.raises(run_reader.PlanError, match="cannot be a folder"):
            run_reader.load_plan(str(run))

    @pytest.mark.parametrize("name", ["sample.left", "x.", "v1.a"])
    def test_a_name_with_one_dot_is_a_region_like_any_other(self, tmp_path, name):
        """With one dot the rest of the name is "." in the plate's folders: the letters' own folder, inside the
        run. Such a name must not stop the whole run from opening."""
        run = tmp_path / "r"
        helpers.write_run_yaml(run, {"R0": [(1.0, 1.0)], name: [(2.0, 1.0)]}, scan_section="flexible_scan")

        plan = run_reader.load_plan(str(run))

        assert [w.name for w in plan.wells] == ["R0", name]
        inside = os.path.normpath(str(run)) + os.sep
        for by_region in (True, False):
            assert os.path.normpath(run_reader.fov_dir(plan, by_region, 1, 0)).startswith(inside)

    def test_a_name_with_a_windows_drive_is_refused_on_windows(self, tmp_path):
        """On Windows a path that starts with a drive (D:sample) takes the place of the folder it is joined to:
        the viewer would read outside the run's folder. Elsewhere a colon is an ordinary character."""
        import ntpath
        import posixpath

        assert run_reader.is_folder_name("D:sample", ntpath) is False
        assert run_reader.is_folder_name("C:1", ntpath) is False
        assert run_reader.is_folder_name("D:sample", posixpath) is True
        assert run_reader.is_folder_name("R0", ntpath) is True and run_reader.is_folder_name("t:1", posixpath) is True

    def test_a_run_saved_as_one_array_per_region(self, tmp_path):
        """Squid's 6D option (off by default): zarr/<region>/acquisition.zarr holds every FOV of the region."""
        run = tmp_path / "r"
        helpers.write_run_yaml(run, {"R0": [(1.0, 1.0)]}, scan_section="flexible_scan")
        (run / "zarr" / "R0" / "acquisition.zarr").mkdir(parents=True)

        with pytest.raises(run_reader.PlanError, match="one array per region"):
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


@pytest.fixture
def plan(tmp_path):
    return run_reader.load_plan(str(three_wells(tmp_path)))


@pytest.fixture
def reader(plan):
    reader = run_reader.PlaneReader(plan)
    yield reader
    reader.close()


class TestPlanes:
    def test_no_layout_before_the_first_image(self, reader):
        assert reader.layout() is None
        assert reader.read(0, 0, 0, 0, 0) is None

    def test_a_written_plane_is_read_back(self, plan, reader):
        writer = helpers.PlateWriter(plan, height=32, width=40)
        image = writer.write(1, 2, t=1, c=1, z=0)

        layout = reader.layout()
        assert (layout.height, layout.width, layout.dtype) == (32, 40, "uint16")
        assert layout.live
        assert os.path.isfile(run_reader.plane_file(plan, layout, 1, 2, 1, 1, 0))
        np.testing.assert_array_equal(reader.read(1, 2, 1, 1, 0), image)
        writer.close()

    def test_the_layout_is_found_whichever_fov_is_imaged_first(self, plan, reader):
        writer = helpers.PlateWriter(plan)
        writer.write(2, 0, t=0, c=0, z=0)

        assert reader.layout() is not None
        writer.close()

    def test_a_plane_that_was_not_written_is_none(self, plan, reader):
        writer = helpers.PlateWriter(plan)
        writer.write(0, 0, t=0, c=0, z=0)

        layout = reader.layout()
        assert not os.path.exists(run_reader.plane_file(plan, layout, 0, 0, 0, 1, 0))
        assert reader.read(0, 0, 0, 1, 0) is None  # same FOV, another channel
        assert reader.read(0, 1, 0, 0, 0) is None  # a FOV with no array yet
        writer.close()

    def test_a_plane_of_zeros_is_none(self, plan, reader):
        writer = helpers.PlateWriter(plan)
        writer.write(0, 0, t=0, c=0, z=0, image=np.zeros((32, 40), np.uint16))
        writer.write(0, 0, t=0, c=1, z=0)

        assert reader.read(0, 0, 0, 0, 0) is None
        assert reader.read(0, 0, 0, 1, 0) is not None
        writer.close()

    def test_several_planes_are_read_in_one_call_in_the_order_asked(self, plan, reader):
        writer = helpers.PlateWriter(plan, height=32, width=40)
        first = writer.write(0, 0, t=0, c=0, z=0)
        second = writer.write(1, 2, t=1, c=1, z=0)
        writer.write(0, 1, t=0, c=0, z=0, image=np.zeros((32, 40), np.uint16))

        planes = reader.read_many([(1, 2, 1, 1, 0), (0, 0, 0, 1, 0), (0, 0, 0, 0, 0), (0, 1, 0, 0, 0), (2, 0, 0, 0, 0)])

        np.testing.assert_array_equal(planes[0], second)
        assert planes[1] is None  # not written
        np.testing.assert_array_equal(planes[2], first)
        assert planes[3] is None  # only zeros
        assert planes[4] is None  # a FOV with no array yet
        writer.close()

    def test_several_planes_before_the_first_image(self, reader):
        assert reader.read_many([(0, 0, 0, 0, 0), (0, 0, 0, 1, 0)]) == [None, None]

    def test_the_reads_of_one_call_are_all_started_before_the_first_is_waited_for(self, plan, reader, monkeypatch):
        """What makes reading together faster: TensorStore works on every read that has been started."""
        writer = helpers.PlateWriter(plan, height=32, width=40)
        for c in (0, 1):
            writer.write(0, 0, t=0, c=c, z=0)
        events = []

        class Started:
            def __init__(self, future):
                self._future = future

            def result(self):
                events.append("waited for")
                return self._future.result()

        class View:
            def __init__(self, view):
                self._view = view

            def read(self):
                events.append("started")
                return Started(self._view.read())

        class Array:
            def __init__(self, array):
                self._array = array

            def __getitem__(self, index):
                return View(self._array[index])

        real = reader._array
        monkeypatch.setattr(reader, "_array", lambda *which: Array(real(*which)))

        planes = reader.read_many([(0, 0, 0, 0, 0), (0, 0, 0, 1, 0)])

        assert events == ["started", "started", "waited for", "waited for"]
        assert all(plane is not None for plane in planes)
        writer.close()

    def test_an_eight_bit_run(self, plan, reader):
        writer = helpers.PlateWriter(plan, dtype=np.uint8)
        image = writer.write(0, 0, t=0, c=0, z=1)

        assert reader.layout().dtype == "uint8"
        np.testing.assert_array_equal(reader.read(0, 0, 0, 0, 1), image)
        writer.close()

    def test_balanced_compression_shares_a_file_between_channels(self, plan, reader):
        from control._def import ZarrCompression

        writer = helpers.PlateWriter(plan, compression=ZarrCompression.BALANCED)
        first = writer.write(0, 0, t=1, c=0, z=1)
        second = writer.write(0, 0, t=1, c=1, z=1)

        layout = reader.layout()
        assert layout.sharded and not layout.live
        shared = run_reader.plane_file(plan, layout, 0, 0, 1, 0, 1)
        assert shared == run_reader.plane_file(plan, layout, 0, 0, 1, 1, 1)
        assert os.path.isfile(shared)
        np.testing.assert_array_equal(reader.read(0, 0, 1, 0, 1), first)
        np.testing.assert_array_equal(reader.read(0, 0, 1, 1, 1), second)
        writer.close()

    def test_tiled_chunks_are_several_files_per_plane(self, plan, reader):
        from control._def import ZarrChunkMode

        writer = helpers.PlateWriter(plan, height=600, width=520, chunk_mode=ZarrChunkMode.TILED_512)
        image = writer.write(0, 0, t=0, c=1, z=0)

        layout = reader.layout()
        assert layout.tiles == (2, 2) and not layout.live
        assert run_reader.plane_file(plan, layout, 0, 0, 0, 1, 0).endswith(os.path.join("c", "0", "1", "0", "1", "1"))
        assert os.path.isfile(run_reader.plane_file(plan, layout, 0, 0, 0, 1, 0))
        np.testing.assert_array_equal(reader.read(0, 0, 0, 1, 0), image)
        writer.close()


def preview_file(plan, name, well_i, fov, t, c):
    return os.path.join(
        plan.plate_dir, *plan.wells[well_i].path.split("/"), str(fov), name, "c", str(t), str(c), "0", "0", "0"
    )


MIDDLE, MIP = "preview_middle", "preview_mip"


class TestPreviews:
    """Squid can write, 8 times smaller, the middle z plane and the max over z of every FOV, time point and
    channel (<fov>/preview_middle and <fov>/preview_mip): what the plate's pictures are read from."""

    def stack(self, writer, well_i, fov, t, c):
        """Both z planes of a stack; returns their images."""
        return [writer.write(well_i, fov, t=t, c=c, z=z) for z in range(2)]

    def test_the_arrays_have_the_names_squid_gives_them(self):
        from control.core import zarr_writer

        assert (run_reader.PREVIEW_MIDDLE, run_reader.PREVIEW_MIP) == (
            zarr_writer.PREVIEW_MIDDLE,
            zarr_writer.PREVIEW_MIP,
        )
        assert (run_reader.PREVIEW_MIDDLE, run_reader.PREVIEW_MIP) == (MIDDLE, MIP)

    def test_a_run_with_previews_says_how_much_smaller_they_are(self, plan, reader):
        writer = helpers.PlateWriter(plan, height=64, width=83, previews=True)
        writer.write(1, 2, t=1, c=1, z=0)

        layout = reader.layout()
        assert (layout.preview_step, layout.preview_mip) == (8, True)
        writer.close()

    def test_a_run_with_one_z_plane_has_no_max_projection(self, tmp_path):
        plan = run_reader.load_plan(str(three_wells(tmp_path, nz=1)))
        reader = run_reader.PlaneReader(plan)
        writer = helpers.PlateWriter(plan, height=64, width=80, previews=True)
        image = writer.write(0, 0, t=0, c=0, z=0)

        layout = reader.layout()
        assert (layout.preview_step, layout.preview_mip) == (8, False)
        np.testing.assert_array_equal(reader.read_previews(MIDDLE, [(0, 0, 0, 0)])[0], run_reader.bin_mean(image, 8))
        assert reader.read_previews(MIP, [(0, 0, 0, 0)]) == [None]
        writer.close()
        reader.close()

    def test_a_run_without_previews(self, plan, reader):
        writer = helpers.PlateWriter(plan, height=64, width=80)
        self.stack(writer, 0, 0, 0, 0)

        layout = reader.layout()
        assert (layout.preview_step, layout.preview_mip) == (0, False)
        assert reader.read_previews(MIDDLE, [(0, 0, 0, 0)]) == [None]
        assert reader.read_previews(MIP, [(0, 0, 0, 0)]) == [None]
        writer.close()

    def test_previews_before_the_first_image(self, reader):
        assert reader.read_previews(MIDDLE, [(0, 0, 0, 0), (0, 0, 0, 1)]) == [None, None]
        assert reader.read_previews(MIP, [(0, 0, 0, 0), (0, 0, 0, 1)]) == [None, None]

    CHANGES = [
        lambda meta: meta.update(shape=meta["shape"][:3] + [9, 10]),  # not a whole number of times smaller
        lambda meta: meta.update(shape=meta["shape"][:3] + [64, 80]),  # not smaller
        lambda meta: meta.update(shape=meta["shape"][:2] + [2, 8, 10]),  # more than one picture per stack
        lambda meta: meta["chunk_grid"]["configuration"].update(chunk_shape=[1, 2, 1, 8, 10]),  # a shared file
        lambda meta: meta["codecs"].insert(0, {"name": "sharding_indexed"}),  # a file written more than once
        lambda meta: meta.update(data_type="uint8"),  # other counts than the images
        lambda meta: meta.clear(),
    ]

    def changed(self, plan, name, change):
        """A run with one stack written, and the zarr.json of one of its preview arrays changed."""
        writer = helpers.PlateWriter(plan, height=64, width=80, previews=True)
        self.stack(writer, 0, 0, 0, 0)
        path = os.path.join(os.path.dirname(writer.array_dir(0, 0)), name, "zarr.json")
        with open(path) as f:
            meta = json.load(f)
        change(meta)
        with open(path, "w") as f:
            json.dump(meta, f)
        return writer

    @pytest.mark.parametrize("change", CHANGES)
    def test_middle_previews_the_viewer_cannot_use_are_left_alone(self, plan, reader, change):
        """And the max projections with them: their pictures would not be the size of the others."""
        writer = self.changed(plan, MIDDLE, change)

        layout = reader.layout()
        assert (layout.preview_step, layout.preview_mip) == (0, False)
        assert reader.read_previews(MIDDLE, [(0, 0, 0, 0)]) == [None]
        assert reader.read_previews(MIP, [(0, 0, 0, 0)]) == [None]
        assert reader.read(0, 0, 0, 0, 0) is not None
        writer.close()

    @pytest.mark.parametrize(
        "change", CHANGES + [lambda meta: meta.update(shape=meta["shape"][:3] + [16, 20])]  # not the middle's size
    )
    def test_max_projections_the_viewer_cannot_use_are_left_alone(self, plan, reader, change):
        writer = self.changed(plan, MIP, change)

        layout = reader.layout()
        assert (layout.preview_step, layout.preview_mip) == (8, False)
        assert reader.read_previews(MIDDLE, [(0, 0, 0, 0)])[0] is not None
        assert reader.read_previews(MIP, [(0, 0, 0, 0)]) == [None]
        writer.close()

    def test_previews_are_read_in_one_call_in_the_order_asked(self, plan, reader):
        writer = helpers.PlateWriter(plan, height=64, width=83, previews=True)
        first = self.stack(writer, 0, 0, 0, 0)
        second = self.stack(writer, 1, 2, 1, 1)
        for z in range(2):
            writer.write(0, 1, t=0, c=0, z=z, image=np.zeros((64, 83), np.uint16))
        self.stack(writer, 0, 2, 0, 0)
        for name in (MIDDLE, MIP):
            os.remove(preview_file(plan, name, 0, 2, 0, 0))
        writer.write(0, 3, t=0, c=0, z=0)  # a stack that is still being imaged: its middle plane is z 1
        asked = [(1, 2, 1, 1), (0, 0, 0, 1), (0, 0, 0, 0), (0, 1, 0, 0), (2, 0, 0, 0), (0, 2, 0, 0), (0, 3, 0, 0)]

        middle, mip = reader.read_previews(MIDDLE, asked), reader.read_previews(MIP, asked)

        assert middle[0].shape == mip[0].shape == (8, 10)
        np.testing.assert_array_equal(middle[0], run_reader.bin_mean(second[1], 8))
        np.testing.assert_array_equal(middle[2], run_reader.bin_mean(first[1], 8))
        np.testing.assert_array_equal(
            mip[0], np.maximum(run_reader.bin_mean(second[0], 8), run_reader.bin_mean(second[1], 8))
        )
        np.testing.assert_array_equal(
            mip[2], np.maximum(run_reader.bin_mean(first[0], 8), run_reader.bin_mean(first[1], 8))
        )
        for small in (middle, mip):
            assert small[1] is None  # not written
            assert small[3] is None  # only zeros
            assert small[4] is None  # a FOV with no array yet
            assert small[5] is None  # the planes are there, their preview is not
            assert small[6] is None  # not complete yet
        writer.close()

    def test_the_average_squid_writes_is_the_viewers_own(self):
        """A plane whose preview is missing gets the same picture, made from the plane itself."""
        from control.core.zarr_writer import PREVIEW_STEP, preview_of

        for dtype in (np.uint16, np.uint8):
            image = helpers.frame(70, 83, seed=5, dtype=dtype)
            np.testing.assert_array_equal(preview_of(image), run_reader.bin_mean(image, PREVIEW_STEP))

    def test_previews_of_an_eight_bit_run(self, plan, reader):
        writer = helpers.PlateWriter(plan, height=64, width=80, dtype=np.uint8, previews=True)
        images = self.stack(writer, 0, 0, 0, 0)

        assert reader.layout().preview_step == 8
        np.testing.assert_array_equal(
            reader.read_previews(MIDDLE, [(0, 0, 0, 0)])[0], run_reader.bin_mean(images[1], 8)
        )
        np.testing.assert_array_equal(
            reader.read_previews(MIP, [(0, 0, 0, 0)])[0],
            np.maximum(run_reader.bin_mean(images[0], 8), run_reader.bin_mean(images[1], 8)),
        )
        writer.close()


class TestPictures:
    def test_bin_mean_averages_blocks(self):
        plane = np.array([[1, 3, 10, 10], [5, 7, 10, 10], [0, 0, 65535, 65535], [0, 0, 65535, 65535]], np.uint16)

        binned = run_reader.bin_mean(plane, 2)

        assert binned.dtype == np.uint16
        np.testing.assert_array_equal(binned, [[4, 10], [0, 65535]])

    def test_bin_mean_drops_an_incomplete_edge_block(self):
        assert run_reader.bin_mean(np.ones((9, 7), np.uint16), 4).shape == (2, 1)

    def test_step_one_is_the_plane_itself_as_sixteen_bit(self):
        plane = helpers.frame(6, 5, 1, np.uint8)

        out = run_reader.bin_mean(plane, 1)

        assert out.dtype == np.uint16
        np.testing.assert_array_equal(out, plane)

    def test_a_frame_smaller_than_the_step_is_not_binned(self):
        assert run_reader.bin_mean(np.ones((3, 3), np.uint16), 8).shape == (3, 3)

    def test_histogram_of_sixteen_bit_counts_in_bins_of_sixteen(self):
        plane = np.zeros((10, 10), np.uint16)
        plane[0, :3] = 1000
        plane[1, 0] = 65535

        counts, bin_width = run_reader.histogram(plane)

        assert (len(counts), bin_width) == (4096, 16)
        assert sum(counts) == 100
        assert (counts[0], counts[1000 // 16], counts[4095]) == (96, 3, 1)

    def test_histogram_of_eight_bit_counts_every_value(self):
        plane = np.full((4, 4), 200, np.uint8)

        counts, bin_width = run_reader.histogram(plane)

        assert (len(counts), bin_width) == (256, 1)
        assert counts[200] == 16

    def test_thumbnail_keeps_the_longest_side_within_the_size(self):
        thumb = run_reader.thumbnail(np.full((200, 100), 7, np.uint16), size=64)

        assert thumb.shape == (50, 25)
        assert thumb.dtype == np.uint16 and int(thumb[0, 0]) == 7

    def test_thumbnail_of_a_small_frame_is_the_frame(self):
        assert run_reader.thumbnail(np.ones((32, 40), np.uint16), size=64).shape == (32, 40)
