"""z_plan (schema v2) through the core service: where each FOV starts in Z on a tilted plate.

"points" names the plane; the run reads each FOV's Z from it once it holds the stage. "generate" asks the run to find
the plane itself, at three corners of the scan, also once it holds the stage. Nothing moves before the run, and both
are the one run's: nothing of a z_plan is left on the controller for a run started later, from anywhere.
"""

import csv

import pytest
import yaml

import control.microscope
import tests.control.test_stubs as ts
from squid_service.faults import FaultCategory, FaultError
from squid_service.models import AcquisitionRequest
from squid_service.service import SquidCoreService
from squid_service.state import InstrumentState


@pytest.fixture(scope="module")
def sim_scope():
    scope = control.microscope.Microscope.build_from_global_config(True)
    yield scope
    scope.close()


@pytest.fixture()
def service(sim_scope, tmp_path):
    mpc = ts.get_test_multi_point_controller(sim_scope)
    return SquidCoreService(
        microscope=sim_scope,
        multipoint_controller=mpc,
        scan_coordinates=mpc.scanCoordinates,
        simulation=True,
        job_persist_path=tmp_path / "last_job.json",
        methods_dir=tmp_path / "methods",
    )


def _write_yaml(tmp_path, sim_scope, z_plan, name="acq.yaml"):
    objective = sim_scope.objective_store.current_objective
    channel = sim_scope.live_controller.get_channels(objective)[0].name
    config = {
        "acquisition": {"widget_type": "wellplate"},
        "sample": {"wellplate_format": "96 well plate"},
        "z_stack": {"nz": 1, "delta_z_mm": 0.001},
        "channels": [{"name": channel}],
        "autofocus": {"contrast_af": False, "laser_af": False},
        "wellplate_scan": {"wells": "A1,A3", "scan_size_mm": 0.5, "overlap_percent": 10, "z_plan": z_plan},
    }
    path = tmp_path / name
    path.write_text(yaml.safe_dump(config))
    return str(path)


def _plane(z_at_origin, z_per_mm_x):
    """Three points of the plane z = z_at_origin + z_per_mm_x * x."""
    return [[0.0, 0.0, z_at_origin], [100.0, 0.0, z_at_origin + 100.0 * z_per_mm_x], [0.0, 100.0, z_at_origin]]


def test_z_plan_points_puts_every_fov_on_the_plane(service, sim_scope, tmp_path):
    """Each FOV is imaged at the plane's Z for its X and Y: A3 is right of A1, so higher on this plane. The plane is
    the run's: the regions the window shares keep X and Y only, and the controller has no focus surface afterwards
    (a run started later by the control server's run_acquisition, which sets none, must not find this one)."""
    z_plan = {"type": "focus_map", "points": _plane(1.0, 0.01)}
    req = AcquisitionRequest(
        yaml_path=_write_yaml(tmp_path, sim_scope, z_plan), overrides={"output_path": str(tmp_path / "out")}
    )
    assert service.preflight(req)["ok"] is True

    handle = service.start_acquisition(req)
    assert service.jobs.wait(handle["job_id"], timeout_s=120.0)
    assert service.get_job(handle["job_id"])["outcome"] == "SUCCESS"

    with open(f"{handle['output_dir']}/0/coordinates.csv", newline="") as f:  # where the stage was at each image
        imaged = [(r["region"], float(r["x (mm)"]), float(r["z (um)"]) / 1000) for r in csv.DictReader(f)]
    assert {region for region, _, _ in imaged} == {"A1", "A3"}
    for _, x, z in imaged:
        assert z == pytest.approx(1.0 + 0.01 * x, abs=1e-3)
    z_of = {region: z for region, _, z in imaged}
    assert z_of["A3"] > z_of["A1"] + 0.1
    assert all(len(fov) == 2 for fovs in service._scan_coordinates.region_fov_coordinates.values() for fov in fovs)
    assert service._mpc.focus_map is None


def test_a_run_without_a_z_plan_is_given_no_plane(service, sim_scope, tmp_path, monkeypatch):
    """After a run with a plane, a method without a z_plan starts with no focus surface and no request for one."""
    seen = []

    def start_refused(starter=None):
        seen.append((service._mpc.focus_map, service._mpc.focus_plane_for_next_run))
        return False

    monkeypatch.setattr(service._mpc, "run_acquisition", start_refused)
    with_plan = _write_yaml(tmp_path, sim_scope, {"type": "focus_map", "points": _plane(1.0, 0.0)})
    without = _write_yaml(tmp_path, sim_scope, None, name="without.yaml")

    for path in (with_plan, without):
        service.start_acquisition(AcquisitionRequest(yaml_path=path, overrides={"output_path": str(tmp_path)}))

    assert seen[0][0].interpolate(14.0, 11.0) == pytest.approx(1.0)
    assert seen[1] == (None, False)


def test_a_z_plan_that_puts_a_fov_outside_the_z_limits_is_refused(service, sim_scope, tmp_path):
    """The plane is the one Z a file gives the stage. A FOV whose Z on it is outside the stage's Z limits refuses
    the start: no job, no run, the plane not handed on."""
    z_max = sim_scope.stage.get_config().Z_AXIS.MAX_POSITION
    z_plan = {"type": "focus_map", "points": _plane(z_max - 0.1, 0.01)}  # A1 is at x of about 14 mm: 0.14 mm up
    req = AcquisitionRequest(
        yaml_path=_write_yaml(tmp_path, sim_scope, z_plan), overrides={"output_path": str(tmp_path / "out")}
    )

    with pytest.raises(FaultError) as refused:
        service.start_acquisition(req)

    assert refused.value.fault.category == FaultCategory.INVALID_PARAM
    assert "z_plan" in refused.value.fault.message and "A1" in refused.value.fault.message
    assert service._mpc.focus_map is None
    assert service.state == InstrumentState.INITIALIZED
    assert service.jobs.active is None


def test_preflight_rejects_colinear_z_plan_points(service, sim_scope, tmp_path):
    """B1: a z_plan whose 3 points are colinear in XY must fail cleanly at preflight
    (INVALID_PARAM on the ``yaml`` check), NOT escape interpolate_plane's raw ValueError
    to a HARDWARE_FAULT 500 during start_acquisition after preflight already passed."""
    # All y=0 -> colinear in XY -> cannot define a plane.
    z_plan = {"type": "focus_map", "points": [[0.0, 0.0, 1.0], [1.0, 0.0, 2.0], [2.0, 0.0, 3.0]]}
    p = _write_yaml(tmp_path, sim_scope, z_plan, name="acq_colinear.yaml")
    req = AcquisitionRequest(yaml_path=p, overrides={"output_path": str(tmp_path)})

    # preflight must not raise and must report ok=False on the yaml check.
    result = service.preflight(req)
    assert result["ok"] is False
    yaml_check = next(c for c in result["checks"] if c["name"] == "yaml")
    assert yaml_check["ok"] is False
    assert "colinear" in yaml_check["message"].lower()

    # And the underlying fault is INVALID_PARAM (not HARDWARE_FAULT / a 500).
    with pytest.raises(FaultError) as ei:
        service._load_yaml_or_fault(p)
    assert ei.value.fault.category == FaultCategory.INVALID_PARAM


def test_z_plan_generate_asks_the_run_for_a_focus_plane_and_leaves_no_setting_behind(
    service, sim_scope, tmp_path, monkeypatch
):
    """ "generate" is asked of the one run the service starts. The window's "generate focus map" setting, which
    every run with contrast autofocus follows, stays off: a run started from the window later finds no plane it
    did not ask for. A start that was refused has left neither the request nor a plane on the controller."""
    asked = []

    def start_refused(starter=None):
        asked.append((service._mpc.focus_plane_for_next_run, service._mpc.gen_focus_map, service._mpc.focus_map))
        return False

    monkeypatch.setattr(service._mpc, "run_acquisition", start_refused)

    for z_plan in ({"type": "focus_map", "generate": True}, {"type": "focus_map", "points": _plane(1.0, 0.0)}):
        path = _write_yaml(tmp_path, sim_scope, z_plan)
        service.start_acquisition(AcquisitionRequest(yaml_path=path, overrides={"output_path": str(tmp_path)}))

    (generate_asked, generate_setting, generate_surface), (points_asked, points_setting, points_surface) = asked
    assert (generate_asked, generate_setting, generate_surface) == (True, False, None)
    assert (points_asked, points_setting) == (False, False)
    assert points_surface.interpolate(3.0, 4.0) == pytest.approx(1.0)
    assert service._mpc.focus_map is None
