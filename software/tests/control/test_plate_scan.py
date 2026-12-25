"""The scan page's work on the simulated microscope, with a sample that is sharp at one height."""

import time

import numpy as np
import pytest
import yaml
from fastapi.testclient import TestClient

import control._def
import control.microscope
from squid_service import plate_scan as ps
from squid_service.config import ServiceConfig
from squid_service.headless import create_headless_service
from squid_service.rest.app import create_app
from squid_service.rest.scan_page import close_plate_scan, plate_scan_of
from squid_service.simulated_sample import SimulatedSample

PLATE = "96 well plate"


@pytest.fixture(scope="module", params=[False, True], ids=["no laser", "laser"])
def scope(request):
    """The microscope without laser autofocus, and with it."""
    before = control._def.SUPPORT_LASER_AUTOFOCUS, control._def.LASER_AF_DISPLAY_SPOT_IMAGE
    control._def.SUPPORT_LASER_AUTOFOCUS, control._def.LASER_AF_DISPLAY_SPOT_IMAGE = request.param, False
    scope = control.microscope.Microscope.build_from_global_config(True)
    yield scope
    scope.close()
    control._def.SUPPORT_LASER_AUTOFOCUS, control._def.LASER_AF_DISPLAY_SPOT_IMAGE = before


@pytest.fixture
def sample(scope, monkeypatch):
    monkeypatch.setattr(ps, "SEARCH_UM", 60.0)  # the same search, sooner done
    sample = SimulatedSample(scope)
    return sample


@pytest.fixture
def client(scope, sample, tmp_path):
    service = create_headless_service(
        scope, simulation=True, job_persist_path=tmp_path / "last.json", methods_dir=tmp_path / "methods"
    )
    laser = scope.laser_autofocus_controller
    if laser is not None:  # as before the first plate, whatever an earlier test stored
        laser.is_initialized = False
        laser.laser_af_properties = laser.laser_af_properties.model_copy(update={"has_reference": False})
        monkeypatched_save = laser._save_profile
        laser._save_profile = lambda: None
    objective = scope.objective_store.current_objective
    channel = next(c.name for c in scope.live_controller.get_channels(objective) if "fluorescence" in c.name.lower())
    config = {
        "acquisition": {"widget_type": "wellplate"},
        "objective": {"name": objective},
        "sample": {"wellplate_format": PLATE},
        "z_stack": {"nz": 1, "delta_z_mm": 0.001},
        "time_series": {"nt": 1, "delta_t_s": 0.0},
        "channels": [{"name": channel}],
        "autofocus": {"contrast_af": False, "laser_af": False},
        "wellplate_scan": {"scan_size_mm": 0.1, "overlap_percent": 10, "wells": "B2:B3"},
    }
    (tmp_path / "methods").mkdir()
    (tmp_path / "methods" / "cells.yaml").write_text(yaml.safe_dump(config))
    app = create_app(service, ServiceConfig())
    client = TestClient(app, base_url="http://127.0.0.1:8060")
    client.scan, client.service, client.out = plate_scan_of(app), service, tmp_path / "out"
    yield client
    client.scan.stop()
    settled(client)
    close_plate_scan(app)
    if laser is not None:
        laser._save_profile = monkeypatched_save


def settled(client, timeout_s=90.0):
    end = time.time() + timeout_s
    while time.time() < end:
        status = client.get("/v1/scan").json()
        if status["phase"] not in ("FOCUSING", "SCANNING"):
            return status
        time.sleep(0.05)
    raise AssertionError("the scan did not end in time")


def start(client, **more):
    body = {"method": "cells", "plate_name": "Plate 1", "output_path": str(client.out), **more}
    return client.post("/v1/scan", json=body)


def runs(client):
    return sorted(client.out.glob("Plate_1_*")) if client.out.exists() else []


def off_by_um(scope, sample, z_mm):
    pos = scope.stage.get_pos()
    return (z_mm - sample.focus_z_mm(pos.x_mm, pos.y_mm)) * 1000


def test_one_request_focuses_and_scans(client, scope):
    seen = []
    begin = client.service.start_acquisition
    client.service.start_acquisition = lambda req: (seen.append(req), begin(req))[1]

    assert start(client).status_code == 202
    status = settled(client)

    assert status["phase"] == "DONE", status["message"]
    assert status["job"]["progress"]["images_acquired"] == 2 and len(runs(client)) == 1
    # held in every well by the laser where there is one, else by autofocus on the images
    laser = scope.addons.camera_focus is not None
    assert (seen[0].autofocus.reflection, bool(seen[0].autofocus.contrast)) == (laser, not laser)
    assert status["focus"] is None  # the next plate is focused anew


def test_the_focus_is_found_to_a_fraction_of_a_micrometre(client, scope, sample):
    client.post("/v1/focus/check", json={"method": "cells"})
    focus = settled(client)["focus"]

    assert focus["how"] == "images" and focus["well"] == "B2"
    assert abs(off_by_um(scope, sample, focus["z_mm"])) < 0.5
    assert focus["laser_reference"] == (scope.addons.camera_focus is not None)


def test_a_reference_of_another_kind_of_plate_is_found_out(client, scope, sample):
    if scope.addons.camera_focus is None:
        pytest.skip("needs laser autofocus")
    client.post("/v1/focus/check", json={"method": "cells"})
    settled(client)
    client.post("/v1/focus/step", json={"um": 12})
    scope.laser_autofocus_controller.set_reference()

    client.post("/v1/focus/check", json={"method": "cells"})
    corrected = settled(client)["focus"]
    client.post("/v1/focus/check", json={"method": "cells"})
    kept = settled(client)["focus"]

    assert corrected["how"] == "images" and abs(off_by_um(scope, sample, corrected["z_mm"])) < 0.5
    assert kept["how"] == "laser" and abs(off_by_um(scope, sample, kept["z_mm"])) < 1.0


def test_without_a_focus_nothing_is_scanned(client, scope, monkeypatch):
    noise = np.random.default_rng(0)
    monkeypatch.setattr(scope.camera, "frame_source", lambda h, w: noise.random((h, w), np.float32))
    before = scope.stage.get_pos().z_mm

    start(client)
    status = settled(client)

    assert status["phase"] == "FOCUS_FAILED" and "B2" in status["message"] and "B3" in status["message"]
    assert not runs(client)
    assert scope.stage.get_pos().z_mm == pytest.approx(before, abs=1e-4)


def test_a_persons_focus_is_used_as_it_is(client, scope):
    seen = []
    begin = client.service.start_acquisition
    client.service.start_acquisition = lambda req: (seen.append(req), begin(req))[1]
    client.post("/v1/focus/step", json={"um": 5})
    z = scope.stage.get_pos().z_mm

    assert client.post("/v1/focus/use").json()["focus"]["how"] == "person"
    start(client)
    status = settled(client)

    assert status["phase"] == "DONE", status["message"]
    assert seen[0].z_reference.z_mm == pytest.approx(z, abs=1e-4)
    assert not seen[0].autofocus.contrast  # autofocus on the images would undo the person's choice


def test_stop_while_focusing_scans_nothing(client, scope):
    before = scope.stage.get_pos().z_mm
    start(client)
    client.post("/v1/scan/stop")

    status = settled(client)

    assert status["phase"] == "STOPPED" and not runs(client)
    assert scope.stage.get_pos().z_mm == pytest.approx(before, abs=1e-4)
    assert scope.stage_motion.holder is None  # the stage is free for the next command


def test_only_one_at_a_time(client):
    start(client)
    for path, body in (("/v1/scan", None), ("/v1/focus/step", {"um": 1}), ("/v1/live", {"on": True})):
        answer = start(client) if body is None else client.post(path, json=body)
        assert answer.status_code == 409, path
    client.post("/v1/scan/stop")


@pytest.mark.parametrize(
    "more", [{"plate_name": "../x"}, {"plate_name": ""}, {"method": "none"}, {"wells": "Z99"}, {"focus": "maybe"}]
)
def test_a_request_that_cannot_run_is_refused_before_anything_moves(client, more):
    answer = start(client, **more)

    assert 400 <= answer.status_code < 500 and answer.json()["error"]["message"]
    assert client.get("/v1/scan").json()["phase"] == "IDLE"


def test_the_live_picture_and_the_light_going_off(client, scope, monkeypatch):
    monkeypatch.setattr(ps, "LIVE_WITHOUT_VIEWER_S", 1.0)
    assert client.post("/v1/live", json={"on": True}).json()["live"]

    first = client.get("/v1/live/frame")
    second = client.get("/v1/live/frame", params={"after": first.headers["X-Frame-Number"]})

    assert first.headers["Content-Type"] == "image/jpeg" and first.content[:2] == b"\xff\xd8"
    assert int(second.headers["X-Frame-Number"]) > int(first.headers["X-Frame-Number"])
    end = time.time() + 15
    while scope.live_controller.is_live and time.time() < end:  # nobody asks for a picture any more
        time.sleep(0.1)
    assert not scope.live_controller.is_live


def test_the_page_and_its_options(client):
    page = client.get("/scan")
    options = client.get("/v1/scan/options").json()

    assert page.status_code == 200 and "Start scan" in page.text
    assert [(m["name"], m["well_names"]) for m in options["methods"]] == [("cells", ["B2", "B3"])]
    assert PLATE in [f["name"] for f in options["formats"]]


def test_another_web_site_cannot_start_a_scan(client):
    answer = client.post("/v1/scan/stop", headers={"Origin": "http://example.com"})

    assert answer.status_code == 403
