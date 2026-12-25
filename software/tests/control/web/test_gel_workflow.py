"""The Cells on gel workflow behind its page: what it shows, what it starts, what it refuses."""

import os

import numpy as np
import pytest

from control.core import sample_plane_search as sps
from control.core.sample_plane_search import SamplePlaneSearchParams, SamplePlaneSearchRecord
from control.web.server import WorkflowError
from control.web.workflows.gel import GelWorkflow, stack_for_page

PLAN = {"A1": [(x, y, 1.0) for y in (0.0, 3.0, 6.0) for x in (0.0, 3.0, 6.0)]}


class _Host:
    """A microscope that starts acquisitions into tmp_path and writes the rows the test tells it to."""

    def __init__(self, tmp_path):
        self.tmp_path = tmp_path
        self.problems, self.running, self.started, self.aborted = [], False, [], False
        self.looked, self.look_fails = [], None
        self.tabs = []  # the acquisition tab each start was told the page read its setup from
        self.n = 0
        self.record = None

    def setup(self):
        return {"objective": "20x", "channels": ["405"], "laser_af": True, "nz": 1, "dz_um": 1.0, "nt": 1,
                "save_to": str(self.tmp_path), "tab": "Wellplate Multipoint", "problems": list(self.problems), "notes": []}  # fmt: skip

    def start(self, params, survey_only, map_path, tab=None):
        self.tabs.append(tab)
        self.n += 1
        os.makedirs(self.folder())
        self.record = SamplePlaneSearchRecord(self.folder())
        self.started.append((params, survey_only, map_path))
        self.running = True

    def write_at(self, region, fov, phase=sps.RUN, **values):
        x, y, _ = self.plan()[region][fov]
        self.write(fov, phase, region=region, x_mm=x, y_mm=y, **values)

    def write(self, fov, phase=sps.RUN, outcome=sps.FOUND, **values):
        x, y, _ = PLAN["A1"][fov if fov < len(PLAN["A1"]) else 0]
        row = {"time": 100.0 + fov, "phase": phase, "time_point": 0, "region": "A1", "fov": fov, "x_mm": x, "y_mm": y,
               "reference_z_um": 1000.0, "reference_ok": True, "predicted_um": "", "outcome": outcome,
               "height_um": 40.0 + fov, "z_um": 1040.0, "method": "full", "peak_ratio": 3.0, "peak_metric": 50.0,
               "n_frames": 27, "search_time_s": 5.0, "heights_um": "0.00;6.00", "metrics": "1;2", "thumbnail": ""}  # fmt: skip
        row.update(values)
        self.record.add(row)

    def look(self, x_mm, y_mm, height_um, channel):
        self.looked.append((x_mm, y_mm, height_um, channel))
        if self.look_fails:
            raise WorkflowError(self.look_fails, 409)
        return (np.random.default_rng(0).random((600, 800)) * 4000).astype(np.uint16)

    def abort(self):
        self.aborted = True

    def in_progress(self):
        return self.running

    def progress(self):
        return {"fovs_done": 1, "total_fovs": 9}

    def folder(self):
        return str(self.tmp_path / f"acq{self.n}") if self.n else None

    def plan(self):
        return PLAN


@pytest.fixture
def gel(tmp_path):
    host = _Host(tmp_path)
    return GelWorkflow(host, SamplePlaneSearchParams(min_um=0, max_um=150, survey_spacing_mm=3.0)), host


def test_before_anything_ran_the_page_shows_the_setup_and_the_plan(gel):
    workflow, _ = gel
    state = workflow.state()
    assert state["setup"]["channels"] == ["405"] and state["acquisition"] == {
        "running": False, "run": None, "mode": None, "progress": None, "last_finished": None}  # fmt: skip
    assert state["plan"]["n_fovs"] == 9 and state["plan"]["regions"] == {"A1": 9} and state["plan"]["n_survey"] == 4
    assert state["shown"]["folder"] is None and state["rows"] == [] and state["health"]["issues"] == []
    plan = workflow.get("plan", {})
    assert plan["version"] == state["plan"]["version"] and plan["regions"]["A1"][1] == [3.0, 0.0]


def test_a_survey_is_started_with_the_pages_settings_and_its_rows_arrive_as_they_are_written(gel):
    workflow, host = gel
    assert workflow.post("survey", {})["started"] == "survey"
    params, survey_only, map_path = host.started[0]
    assert survey_only is True and map_path is None and params.max_um == 150

    state = workflow.state()
    assert state["acquisition"]["running"] and state["acquisition"]["mode"] == "survey"
    assert state["shown"]["live"] and state["rows"] == []
    host.write(0, sps.SURVEY)
    host.write(4, sps.SURVEY, outcome=sps.ABOVE_RANGE)
    state = workflow.state(0, state["shown"]["id"])
    assert [r["fov"] for r in state["rows"]] == [0, 4] and state["rows"][0]["hs"] == [0.0, 6.0]
    host.write(8, sps.SURVEY)
    later = workflow.state(2, state["shown"]["id"])  # the page has two rows: it gets the third
    assert [r["i"] for r in later["rows"]] == [2] and later["shown"]["n_rows"] == 3
    assert workflow.state(2, "another record")["shown"]["from"] == 0  # a page showing something else gets it all
    # the issue is there while the survey still runs
    assert later["health"]["issues"][0]["code"] == "above_range"


def test_the_surface_between_the_fovs_found_is_given_for_every_fov_of_the_plan(gel):
    workflow, host = gel
    assert workflow.get("surface", {}) == {"regions": {}}  # nothing found yet: no surface
    workflow.start("survey")
    # the corners of the 3 x 3 FOVs, on a plane; the middle FOV visited and empty
    for fov, height in ((0, 20.0), (2, 32.0), (6, 44.0), (8, 56.0)):
        host.write(fov, sps.SURVEY, height_um=height)
    host.write(4, sps.SURVEY, outcome=sps.NO_CONTRAST)
    workflow.state()
    surface = workflow.get("surface", {})["regions"]["A1"]
    assert [surface[i] for i in (0, 2, 6, 8)] == [20.0, 32.0, 44.0, 56.0]  # found: what was found
    assert surface[4] is None  # visited, nothing found: no height
    assert (surface[1], surface[3], surface[5], surface[7]) == (26.0, 32.0, 44.0, 50.0)  # between: along the slope

    # a FOV found later is in the next answer; one that laser AF did not reach says nothing
    host.write(1, sps.RUN, height_um=29.0)
    host.write(3, sps.RUN, height_um=90.0, reference_ok=False)
    workflow.state()
    surface = workflow.get("surface", {})["regions"]["A1"]
    assert surface[1] == 29.0 and surface[3] is None

    # next to a FOV whose cells are beyond the range there is no height to show
    host.write(8, sps.RUN, outcome=sps.ABOVE_RANGE)
    workflow.state()
    surface = workflow.get("surface", {})["regions"]["A1"]
    assert surface[8] is None and surface[7] is None and surface[5] is None and surface[1] == 29.0


def test_after_a_survey_a_fov_that_was_not_visited_can_be_looked_at(gel):
    workflow, host = gel
    look = workflow.state()["look"]
    assert look["available"] and look["looks"] == [] and "Survey the sample first" in look["refusal"]
    with pytest.raises(WorkflowError, match="Survey the sample first"):
        workflow.post("look", {"region": "A1", "fov": 1})

    workflow.start("survey")
    for fov, height in ((0, 20.0), (2, 32.0), (6, 44.0), (8, 56.0)):
        host.write(fov, sps.SURVEY, height_um=height)
    assert workflow.state()["look"]["refusal"] == "An acquisition is running."
    with pytest.raises(WorkflowError, match="An acquisition is running"):
        workflow.post("look", {"region": "A1", "fov": 1})
    assert host.looked == []  # the stage is the acquisition's

    host.running = False
    assert workflow.state()["look"]["refusal"] is None
    # the picture is taken at the FOV, at the height the surface gives there, in the channel the cells are found in
    taken = workflow.post("look", {"region": "A1", "fov": 1})
    assert host.looked == [(3.0, 0.0, 26.0, "405")]
    assert (taken["region"], taken["fov"], taken["h"], taken["ch"]) == ("A1", 1, 26.0, "405")
    assert workflow.state()["look"]["looks"] == [taken]
    picture = workflow.get("look", {"region": "A1", "fov": "1"})
    assert picture.content_type == "image/jpeg" and picture.body[:2] == b"\xff\xd8"
    with pytest.raises(WorkflowError, match="No such picture"):
        workflow.get("look", {"region": "A1", "fov": "5"})
    # nothing is recorded: the FOV stays one that was not visited
    assert [r["fov"] for r in workflow.state()["rows"]] == [0, 2, 6, 8]

    with pytest.raises(WorkflowError, match="No such FOV"):
        workflow.post("look", {"region": "A1", "fov": 99})
    host.look_fails = "The stage is in use: the stage is homing."
    with pytest.raises(WorkflowError, match="The stage is in use"):
        workflow.post("look", {"region": "A1", "fov": 3})
    host.look_fails = None
    workflow.post("look", {"region": "A1", "fov": 3})  # one that failed can be asked for again
    host.problems = ["Turn on Use Workflow in Squid's Wellplate Multipoint tab."]
    with pytest.raises(WorkflowError, match="Turn on Use Workflow"):
        workflow.post("look", {"region": "A1", "fov": 5})
    assert len(host.looked) == 3


def test_a_fov_of_an_earlier_acquisition_is_not_looked_at(gel, tmp_path):
    workflow, host = gel
    workflow.start("survey")
    host.write(0, sps.SURVEY)
    host.running = False
    earlier = tmp_path / "earlier"
    earlier.mkdir()
    (earlier / sps.CSV_NAME).write_bytes((tmp_path / "acq1" / sps.CSV_NAME).read_bytes())
    show = workflow.post("open", {"folder": str(earlier)})["id"]
    assert "earlier acquisition" in workflow.state(show=show)["look"]["refusal"]
    with pytest.raises(WorkflowError, match="earlier acquisition"):
        workflow.post("look", {"region": "A1", "fov": 1, "show": show})
    assert host.looked == []


def test_imaging_can_start_from_the_survey_on_show(gel):
    workflow, host = gel
    workflow.post("survey", {"tab": "Wellplate Multipoint"})
    assert host.tabs == ["Wellplate Multipoint"]  # the host starts the tab the page read its setup from, or none
    survey = workflow.state()["shown"]["id"]
    host.running = False
    with pytest.raises(WorkflowError, match="survey first"):  # nothing was found in it
        workflow.post("image", {"map": survey})
    host.write(0, sps.SURVEY)
    state = workflow.state()
    assert state["acquisition"]["last_finished"] == "survey" and state["shown"]["n_found"] == 1

    survey_csv = os.path.join(host.folder(), sps.CSV_NAME)
    workflow.post("image", {"map": survey})
    assert host.started[1][1:] == (False, survey_csv)
    state = workflow.state()  # the survey's FOVs stay on the map under the acquisition started from them
    assert [r["fov"] for r in state["map"]] == [0] and state["rows"] == []
    host.running = False
    workflow.state()
    workflow.post("image", {})  # in one go: its own survey
    assert host.started[2][1:] == (False, None) and workflow.state()["map"] == []


def test_nothing_starts_while_an_acquisition_runs_or_the_setup_has_a_problem(gel):
    workflow, host = gel
    host.problems = ["Choose the folder to save to in Squid's acquisition tab."]
    with pytest.raises(WorkflowError, match="folder to save to"):
        workflow.post("survey", {})
    host.problems = []
    host.running = True
    with pytest.raises(WorkflowError, match="is running") as refused:
        workflow.post("image", {})
    assert refused.value.status == 409 and host.started == []


def test_imaging_starts_from_the_survey_the_page_names_or_not_at_all(gel):
    """The page says which survey it has on show. When another acquisition has been made since the person looked at
    the map, the start is refused: it does not go from whatever is the latest by then."""
    workflow, host = gel
    workflow.post("survey", {})
    host.write(0, sps.SURVEY)
    host.running = False
    first = workflow.state()["shown"]["id"]

    host.start(None, True, None)  # another survey, started in Squid, before any page has asked again
    host.write(4, sps.SURVEY)
    host.running = False
    with pytest.raises(WorkflowError, match="not the one on show any more") as refused:
        workflow.post("image", {"map": first})
    assert refused.value.status == 409 and len(host.started) == 2
    assert workflow.state()["shown"]["id"] != first

    second_csv = os.path.join(host.folder(), sps.CSV_NAME)
    workflow.post("image", {"map": workflow.state()["shown"]["id"]})
    assert host.started[2][1:] == (False, second_csv)


def test_stop_stops_the_acquisition_the_page_saw_and_no_later_one(gel):
    workflow, host = gel
    workflow.post("survey", {})
    first = workflow.state()["acquisition"]["run"]
    assert first
    host.running = False
    assert workflow.state()["acquisition"]["run"] is None
    host.start(None, False, None)  # another acquisition, started in Squid after the first ended
    second = workflow.state()["acquisition"]["run"]
    assert second and second != first

    for stale in (first, ""):  # a Stop sent again for the first one, and one that names none
        with pytest.raises(WorkflowError, match="was not stopped") as refused:
            workflow.post("abort", {"run": stale})
        assert refused.value.status == 409 and not host.aborted
    assert workflow.post("abort", {"run": second}) == {"stopping": True} and host.aborted


def test_stop_asks_the_microscope_to_abort(gel):
    workflow, host = gel
    with pytest.raises(WorkflowError, match="No acquisition"):
        workflow.post("abort", {"run": "anything"})
    workflow.post("survey", {})
    assert workflow.post("abort", {"run": workflow.state()["acquisition"]["run"]}) == {"stopping": True}
    assert host.aborted


def test_the_pages_settings_are_checked(gel):
    workflow, _ = gel
    assert workflow.post("params", {"max_um": 200})["params"]["max_um"] == 200.0
    assert workflow.state()["params"]["max_um"] == 200.0
    with pytest.raises(WorkflowError, match="at least 4 steps"):
        workflow.post("params", {"max_um": 5})
    with pytest.raises(WorkflowError, match="Not a setting of this page: binning"):
        workflow.post("params", {"binning": 2})
    # the channel the cells are found in: a name, or empty for the first channel of the acquisition
    assert workflow.post("params", {"channel": "561"})["params"]["channel"] == "561"
    assert workflow.state()["params"]["channel"] == "561"
    with pytest.raises(WorkflowError, match="not a name"):
        workflow.post("params", {"channel": 561})
    assert workflow.post("params", {"channel": ""})["params"]["channel"] == ""
    workflow.post("params", {"survey_spacing_mm": 0})
    with pytest.raises(WorkflowError, match="survey spacing"):
        workflow.post("survey", {})


def test_an_acquisition_started_in_squid_is_shown_too(gel):
    workflow, host = gel
    host.start(None, False, None)  # not through the page
    host.write(0)
    state = workflow.state()
    assert state["acquisition"]["running"] and state["acquisition"]["mode"] is None
    assert state["shown"]["folder"] == host.folder() and len(state["rows"]) == 1


def test_an_earlier_acquisition_can_be_opened_and_left_again(gel, tmp_path):
    workflow, host = gel
    workflow.post("survey", {})
    host.write(0, sps.SURVEY)
    first = host.folder()
    host.running = False
    workflow.state()
    host.start(None, False, None)
    host.write(1)
    assert workflow.state()["shown"]["folder"] == host.folder()

    opened = workflow.post("open", {"folder": f'"{first}"'})  # pasted with its quotes
    assert opened["folder"] == os.path.normpath(first)
    state = workflow.state(show=opened["id"])
    assert state["shown"]["folder"] == os.path.normpath(first) and not state["shown"]["live"]
    assert state["shown"]["id"] == opened["id"] and [r["fov"] for r in state["rows"]] == [0]
    assert workflow.get("csv", {"show": opened["id"]}).body.count(b"\n") == 2  # its record, not the latest's
    with pytest.raises(WorkflowError, match="no acquisition with the sample plane search"):
        workflow.post("open", {"folder": str(tmp_path / "nowhere")})
    # What a page has on show is that page's: a second browser, which opened nothing, still sees the latest.
    assert workflow.state()["shown"]["folder"] == host.folder()
    assert workflow.get("csv", {}).body != workflow.get("csv", {"show": opened["id"]}).body
    # back to the latest: the page stops naming the one it opened. One that Squid no longer keeps is the latest too.
    assert workflow.state(show="")["shown"]["folder"] == host.folder()
    assert workflow.state(show="gone")["shown"]["folder"] == host.folder()


def test_only_a_few_opened_acquisitions_are_kept(gel, tmp_path):
    from control.web.workflows import gel as gel_module

    workflow, host = gel
    workflow.post("survey", {})
    host.write(0, sps.SURVEY)
    ids = []
    for i in range(gel_module.OPENED_KEPT + 1):
        folder = tmp_path / f"earlier{i}"
        folder.mkdir()
        (folder / sps.CSV_NAME).write_bytes((tmp_path / "acq1" / sps.CSV_NAME).read_bytes())
        ids.append(workflow.post("open", {"folder": str(folder)})["id"])
    assert workflow.state(show=ids[-1])["shown"]["id"] == ids[-1]
    assert workflow.state(show=ids[0])["shown"]["folder"] == host.folder()  # the oldest: no longer kept


def test_thumbnails_and_the_record_are_served_from_the_acquisition_on_show(gel):
    workflow, host = gel
    with pytest.raises(WorkflowError):
        workflow.get("csv", {})
    workflow.post("survey", {})
    os.makedirs(os.path.join(host.folder(), sps.THUMBNAIL_DIR))
    with open(os.path.join(host.folder(), sps.THUMBNAIL_DIR, "A1_0_t0.jpg"), "wb") as f:
        f.write(b"jpeg")
    host.write(0, sps.SURVEY, thumbnail="A1_0_t0.jpg")
    workflow.state()
    assert workflow.get("thumbnail", {"name": "A1_0_t0.jpg"}).body == b"jpeg"
    assert workflow.get("csv", {}).body.startswith(b"time,phase,")
    for name in ("", "../" + sps.CSV_NAME, "A1_9_t0.jpg", "A1_0_t0.png"):
        with pytest.raises(WorkflowError):
            workflow.get("thumbnail", {"name": name})


class _PlateHost(_Host):
    """A 96-well plate with four wells chosen, three FOVs in each, and a z-stack set up."""

    WELLS = {
        f"{'ABCDEFGH'[row]}{col + 1}": [14.3 + 9.0 * col, 11.4 + 9.0 * row] for row in range(8) for col in range(12)
    }
    CHOSEN = ("A1", "A2", "B2", "B1")

    def setup(self):
        return {**super().setup(), "nz": 5, "dz_um": 2.0, "stack": stack_for_page(5, 2.0, "FROM CENTER")}

    def plan(self):
        return {
            name: [(self.WELLS[name][0] + dx, self.WELLS[name][1], 1.0) for dx in (-0.8, 0.0, 0.8)]
            for name in self.CHOSEN
        }

    def plate(self):
        return {
            "format": "96 well plate",
            "rows": 8,
            "cols": 12,
            "well_size_mm": 6.21,
            "shape": "circle",
            "wells": self.WELLS,
        }

    def fov_mm(self):
        return 0.9


def test_the_plan_of_a_plate_has_its_wells_and_the_ones_the_survey_visits(tmp_path):
    workflow = GelWorkflow(_PlateHost(tmp_path), SamplePlaneSearchParams(survey_spacing_mm=10.0))
    plan = workflow.get("plan", {})
    assert list(plan["regions"]) == ["A1", "A2", "B2", "B1"] and plan["fov_mm"] == 0.9
    assert (
        plan["plate"]["rows"] == 8
        and len(plan["plate"]["wells"]) == 96
        and plan["plate"]["wells"]["B1"] == [14.3, 20.4]
    )
    assert plan["survey"] == {"A1": [1], "B2": [1]}  # wells 9 mm apart, a survey FOV every 10 mm: the diagonal
    state = workflow.state()
    assert state["plan"]["n_survey"] == 2 and state["plan"]["n_survey_regions"] == 2 and state["plan"]["n_fovs"] == 12
    assert state["plan"]["version"] == plan["version"]
    # the page says what the survey will do
    assert state["plan"]["survey_per_region"] == [1, 1] and state["plan"]["n_survey_limited"] == 0

    workflow.post("params", {"survey_spacing_mm": 5.0})  # the survey changes: the page asks for the plan again
    assert workflow.state()["plan"]["version"] != plan["version"]
    assert set(workflow.get("plan", {})["survey"]) == {"A1", "A2", "B2", "B1"}

    # the limit is of the survey FOVs in one well, and a setting of the page as well
    workflow.post("params", {"survey_spacing_mm": 0.5})
    assert workflow.state()["plan"]["survey_per_region"] == [3, 3]
    workflow.post("params", {"survey_max_per_region": 2})
    state = workflow.state()
    assert state["params"]["survey_max_per_region"] == 2 and state["plan"]["survey_per_region"] == [2, 2]
    assert state["plan"]["n_survey"] == 8 and state["plan"]["n_survey_limited"] == 4


@pytest.mark.parametrize(
    "nz, config, expected",
    [
        (1, "FROM BOTTOM", ("bottom", 0.0, 0.0)),
        (11, "FROM CENTER", ("center", -10.0, 10.0)),
        (4, "FROM CENTER", ("center", -4.0, 2.0)),  # an even stack starts two steps below, as the acquisition does
        (11, "FROM BOTTOM", ("bottom", 0.0, 20.0)),
    ],
)
def test_a_z_stack_is_placed_around_the_plane_found_as_the_acquisition_places_it(nz, config, expected):
    from control.core.multi_point_worker import _z_steps_below_center

    stack = stack_for_page(nz, 2.0, config)
    assert (stack["from"], stack["low_um"], stack["high_um"]) == expected and stack["nz"] == nz
    if config == "FROM CENTER":
        assert stack["low_um"] == -2.0 * _z_steps_below_center(nz)


def test_the_page_shows_the_z_stack_of_the_acquisition_on_show(tmp_path):
    host = _PlateHost(tmp_path)
    workflow = GelWorkflow(host, SamplePlaneSearchParams())
    assert workflow.state()["setup"]["stack"]["high_um"] == 4.0  # what is set up, before anything ran
    workflow.post("image", {})
    assert workflow.state()["shown"]["stack"] is None  # the acquisition has not written its settings yet
    with open(os.path.join(host.folder(), "acquisition.yaml"), "w") as f:
        f.write("z_stack:\n  nz: 11\n  delta_z_mm: 0.0015\n  config: FROM BOTTOM\n")
    stack = workflow.state()["shown"]["stack"]
    assert stack == {"nz": 11, "dz_um": 1.5, "from": "bottom", "low_um": 0.0, "high_um": 15.0}


def test_a_fov_of_the_survey_an_acquisition_started_from_keeps_its_picture(tmp_path):
    host = _PlateHost(tmp_path)
    workflow = GelWorkflow(host, SamplePlaneSearchParams())
    workflow.post("survey", {})
    os.makedirs(os.path.join(host.folder(), sps.THUMBNAIL_DIR))
    with open(os.path.join(host.folder(), sps.THUMBNAIL_DIR, "A1_1_t0_survey.jpg"), "wb") as f:
        f.write(b"survey picture")
    host.write_at("A1", 1, sps.SURVEY, thumbnail="A1_1_t0_survey.jpg")
    workflow.state()
    host.running = False
    workflow.state()
    workflow.post("image", {"map": workflow.state()["shown"]["id"]})  # another folder: its rows stay on the map
    state = workflow.state()
    assert [r["thumb"] for r in state["map"]] == ["A1_1_t0_survey.jpg"]
    assert workflow.get("thumbnail", {"name": "A1_1_t0_survey.jpg"}).body == b"survey picture"
