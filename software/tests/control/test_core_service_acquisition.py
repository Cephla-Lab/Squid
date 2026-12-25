import queue
import time
import types

import pytest
import yaml

import control.microscope
import tests.control.test_stubs as ts
from squid_service.faults import FaultCategory, FaultError
from squid_service.models import AcquisitionRequest, MoveRequest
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
    svc = SquidCoreService(
        microscope=sim_scope,
        multipoint_controller=mpc,
        scan_coordinates=mpc.scanCoordinates,
        simulation=True,
        job_persist_path=tmp_path / "last_job.json",
        methods_dir=tmp_path / "methods",
    )
    return svc


def _first_channel(sim_scope):
    objective = sim_scope.objective_store.current_objective
    return sim_scope.live_controller.get_channels(objective)[0].name


def _config(sim_scope, wells_region="A1"):
    return {
        "acquisition": {"widget_type": "wellplate"},
        "sample": {"wellplate_format": "96 well plate"},
        "z_stack": {"nz": 1, "delta_z_mm": 0.001},
        "time_series": {"nt": 1, "delta_t_s": 0.0},
        "channels": [{"name": _first_channel(sim_scope)}],
        "autofocus": {"contrast_af": False, "laser_af": False},
        "wellplate_scan": {
            "scan_size_mm": 0.5,
            "overlap_percent": 10,
            "regions": [{"name": wells_region, "center_mm": [14.3, 11.36, 0.5], "shape": "Square"}],
        },
    }


def _write_yaml(tmp_path, sim_scope, wells_region="A1"):
    path = tmp_path / "acquisition.yaml"
    path.write_text(yaml.safe_dump(_config(sim_scope, wells_region)))
    return str(path)


# ---- preflight ----------------------------------------------------------


def test_preflight_ok(service, sim_scope, tmp_path):
    req = AcquisitionRequest(yaml_path=_write_yaml(tmp_path, sim_scope), overrides={"output_path": str(tmp_path)})
    result = service.preflight(req)
    assert result["ok"] is True
    names = {c["name"] for c in result["checks"]}
    assert {"yaml", "widget_type", "hardware", "channels", "regions", "output_path"} <= names


def test_preflight_reports_bad_yaml_path(service):
    result = service.preflight(AcquisitionRequest(yaml_path="/nonexistent/acq.yaml"))
    assert result["ok"] is False
    assert any(c["name"] == "yaml" and not c["ok"] for c in result["checks"])


def test_preflight_reports_unknown_channel(service, sim_scope, tmp_path):
    path = _write_yaml(tmp_path, sim_scope)
    text = (tmp_path / "acquisition.yaml").read_text().replace(_first_channel(sim_scope), "No Such Channel")
    (tmp_path / "acquisition.yaml").write_text(text)
    result = service.preflight(AcquisitionRequest(yaml_path=path))
    assert result["ok"] is False
    assert any(c["name"] == "channels" and not c["ok"] for c in result["checks"])


# ---- full lifecycle -----------------------------------------------------


def test_full_acquisition_lifecycle(service, sim_scope, tmp_path):
    req = AcquisitionRequest(
        yaml_path=_write_yaml(tmp_path, sim_scope),
        experiment_id="svc_test",
        overrides={"output_path": str(tmp_path / "out")},
    )
    q = service.events.subscribe()
    handle = service.start_acquisition(req)
    assert handle["job_id"]
    assert handle["expected_fov_count"] >= 1
    assert handle["expected_image_count"] >= 1
    assert service.state in (
        InstrumentState.ACQUIRING,
        InstrumentState.PROCESSING,
        InstrumentState.INITIALIZED,
    )

    assert service.jobs.wait(handle["job_id"], timeout_s=120.0), "acquisition did not finish"
    job = service.get_job(handle["job_id"])
    assert job["state"] == "COMPLETED"
    assert job["outcome"] == "SUCCESS"
    assert job["result"]["end_reason"] == "completed"
    assert service.state == InstrumentState.INITIALIZED

    seen = []
    while not q.empty():
        seen.append(q.get_nowait())
    kinds = [e.event for e in seen]
    assert "job_completed" in kinds
    assert any(e.event == "state_changed" and e.data["new"] == "ACQUIRING" for e in seen)
    service.events.unsubscribe(q)

    assert service.last_job()["job_id"] == handle["job_id"]


def test_second_acquisition_rejected_while_running(service, sim_scope, tmp_path):
    req = AcquisitionRequest(
        yaml_path=_write_yaml(tmp_path, sim_scope),
        overrides={"output_path": str(tmp_path / "out2")},
    )
    handle = service.start_acquisition(req)
    try:
        with pytest.raises(FaultError) as exc:
            service.start_acquisition(req)
        assert exc.value.fault.category == FaultCategory.PROTOCOL
        assert exc.value.fault.code == 1002  # PROTOCOL_WRONG_STATE
    finally:
        assert service.jobs.wait(handle["job_id"], timeout_s=120.0)


def test_abort_acquisition(service, sim_scope, tmp_path):
    # No Slack notifier is configured on this controller (ts.get_test_multi_point_controller
    # never calls set_slack_notifier), which is exactly the gap this test guards: without it,
    # AcquisitionStats never reaches the service via signal_slack_acquisition_finished, so
    # _on_acq_finished must fall back to _derive_end_reason() to report ABORTED correctly.
    req = AcquisitionRequest(
        yaml_path=_write_yaml(tmp_path, sim_scope),
        # A whole plate: the run cannot end by itself before the stop is asked for
        overrides={"output_path": str(tmp_path / "out3"), "wells": "A1:H12"},
    )
    q = service.events.subscribe()
    handle = service.start_acquisition(req)
    try:
        # Wait for the run to actually reach ACQUIRING before aborting, instead of a
        # fixed sleep, so the abort is issued as early (and as reliably) as possible.
        deadline = time.monotonic() + 10.0
        reached_acquiring = False
        while time.monotonic() < deadline:
            remaining = max(0.0, deadline - time.monotonic())
            try:
                ev = q.get(timeout=remaining)
            except queue.Empty:
                break
            if ev.event == "state_changed" and ev.data.get("new") == "ACQUIRING":
                reached_acquiring = True
                break
        assert reached_acquiring, "acquisition never reached ACQUIRING before the abort was issued"

        result = service.abort_job(handle["job_id"], timeout_s=120.0)
    finally:
        service.events.unsubscribe(q)

    assert result["timed_out"] is False
    job = result["job"]
    assert job["state"] == "COMPLETED"
    # Never skipped: a stopped run reported as SUCCESS is the fault this test is here for
    assert job["outcome"] == "ABORTED"
    assert result["clean"] is True
    assert service.state == InstrumentState.INITIALIZED


# ---- end-reason fallback when no Slack notifier is configured -----------


def test_derive_end_reason_used_when_stats_missing(sim_scope, tmp_path):
    """_on_acq_finished must consult _derive_end_reason() (and thus the worker's
    own _compute_end_reason()) when no AcquisitionStats arrived -- the situation
    for every acquisition when no Slack notifier is configured (the default).

    Drives _on_acq_start/_on_acq_finished directly against a service whose mpc is
    a plain stub namespace (no real MultiPointController/-Worker involved), with a
    fake worker exposing only what the service reads: _compute_end_reason(),
    _acquisition_error_count, _laser_af_failures.
    """
    svc = SquidCoreService(
        microscope=sim_scope,
        simulation=True,
        job_persist_path=tmp_path / "last_job.json",
    )

    fake_worker = types.SimpleNamespace(
        _compute_end_reason=lambda: "error",
        _acquisition_error_count=3,
        _laser_af_failures=2,
        _timepoint_number=1,
    )
    svc._mpc = types.SimpleNamespace(
        multiPointWorker=fake_worker,
        abort_acqusition_requested=False,
        base_path=str(tmp_path),
        experiment_ID="stub_exp",
    )

    svc._on_acq_start(types.SimpleNamespace(experiment_ID="stub_exp", skip_saving=False))
    job_id = svc.jobs.active.job_id
    assert svc._acq_stats is None  # no signal_slack_acquisition_finished ever fired

    svc._on_acq_finished()

    job = svc.get_job(job_id)
    assert job["state"] == "COMPLETED"
    assert job["outcome"] == "FAILURE"  # _REASON_TO_OUTCOME["error"]
    assert job["result"]["end_reason"] == "error"
    assert job["result"]["errors_encountered"] == 3
    assert job["progress"]["af_failures"] == 2
    assert job["progress"]["save_failures"] == 3
    assert svc.state == InstrumentState.ERROR


def test_derive_end_reason_falls_back_without_worker(sim_scope, tmp_path):
    """When multiPointWorker is unavailable, fall back to the abort flag instead
    of silently reporting SUCCESS."""
    svc = SquidCoreService(
        microscope=sim_scope,
        simulation=True,
        job_persist_path=tmp_path / "last_job2.json",
    )
    svc._mpc = types.SimpleNamespace(
        multiPointWorker=None,
        abort_acqusition_requested=True,
        base_path=str(tmp_path),
        experiment_ID="stub_exp2",
    )

    svc._on_acq_start(types.SimpleNamespace(experiment_ID="stub_exp2", skip_saving=False))
    job_id = svc.jobs.active.job_id

    svc._on_acq_finished()

    job = svc.get_job(job_id)
    assert job["state"] == "COMPLETED"
    assert job["outcome"] == "ABORTED"  # _REASON_TO_OUTCOME["user_abort"]
    assert job["result"]["end_reason"] == "user_abort"
    assert svc.state == InstrumentState.INITIALIZED


def test_get_job_unknown_id_faults(service):
    with pytest.raises(FaultError) as exc:
        service.get_job("doesnotexist")
    assert exc.value.fault.code == 1001  # PROTOCOL_UNKNOWN_RESOURCE


# ---- URS delta (LA-WC-0001) ---------------------------------------------


def test_run_by_method_e2e(service, sim_scope, tmp_path):
    service.create_method("routine_a", _config(sim_scope))
    req = AcquisitionRequest(
        method="routine_a",
        operator="alice",
        scheduler_job_id="sched-42",
        overrides={"output_path": str(tmp_path / "meth_out")},
    )
    handle = service.start_acquisition(req)
    assert service.jobs.wait(handle["job_id"], timeout_s=120.0)
    job = service.get_job(handle["job_id"])
    assert job["outcome"] == "SUCCESS"
    assert job["operator"] == "alice"
    assert job["scheduler_job_id"] == "sched-42"

    import json
    import os

    api_json = os.path.join(handle["output_dir"], "api_request.json")
    assert os.path.exists(api_json)
    with open(api_json) as f:
        payload = json.load(f)
    assert payload["operator"] == "alice"
    assert payload["source"] == "routine_a"


def test_method_crud_and_delete_while_running(service, sim_scope, tmp_path):
    service.create_method("crud_m", _config(sim_scope))
    assert any(m["name"] == "crud_m" for m in service.list_methods()["methods"])
    assert service.get_method("crud_m")["config"]["acquisition"]["widget_type"] == "wellplate"

    updated = _config(sim_scope)
    updated["time_series"]["nt"] = 2
    service.update_method("crud_m", updated)
    assert service.get_method("crud_m")["config"]["time_series"]["nt"] == 2

    # delete-while-running rejection (URS API-METH-005)
    service.create_method("run_m", _config(sim_scope))
    req = AcquisitionRequest(method="run_m", overrides={"output_path": str(tmp_path / "crud_out")})
    handle = service.start_acquisition(req)
    try:
        with pytest.raises(FaultError) as exc:
            service.delete_method("run_m")
        assert exc.value.fault.category == FaultCategory.PROTOCOL
        assert exc.value.fault.code == 1002  # PROTOCOL_WRONG_STATE
    finally:
        assert service.jobs.wait(handle["job_id"], timeout_s=120.0)

    # deletion succeeds once idle
    service.delete_method("crud_m")
    assert not any(m["name"] == "crud_m" for m in service.list_methods()["methods"])


def test_grid_acquisition_e2e(service, sim_scope, tmp_path):
    req = AcquisitionRequest(
        grid={"wells": "A1", "channels": [_first_channel(sim_scope)], "nx": 1, "ny": 1},
        overrides={"output_path": str(tmp_path / "grid_out")},
    )
    handle = service.start_acquisition(req)
    assert handle["expected_fov_count"] >= 1
    assert service.jobs.wait(handle["job_id"], timeout_s=120.0)
    assert service.get_job(handle["job_id"])["outcome"] == "SUCCESS"


def test_autofocus_override_respected(service, sim_scope, tmp_path):
    req = AcquisitionRequest(
        yaml_path=_write_yaml(tmp_path, sim_scope),
        autofocus={"reflection": False, "contrast": False},
        overrides={"output_path": str(tmp_path / "af_out")},
    )
    handle = service.start_acquisition(req)
    try:
        assert service._mpc.do_reflection_af is False
        assert service._mpc.do_autofocus is False
    finally:
        assert service.jobs.wait(handle["job_id"], timeout_s=120.0)


def test_validate_method_ok(service, sim_scope):
    service.create_method("valid_m", _config(sim_scope))
    result = service.validate_method("valid_m")
    assert result["ok"] is True
    names = {c["name"] for c in result["checks"]}
    assert "output_path" not in names
    assert {"yaml", "widget_type", "hardware", "channels", "regions"} <= names


# ---- ERROR-state rejection + recovery (URS API-LIFE-003) ----------------


def test_error_state_rejects_commands_creates_no_job_then_recovers(service, sim_scope, tmp_path, monkeypatch):
    """While ERROR, state-changing commands must be rejected with a canonical
    PROTOCOL_WRONG_STATE (409) carrying detail.current_state=="ERROR" and must NOT
    create a job. Only reset()/initialize() recover; afterwards a real acquisition
    runs end-to-end.
    """

    # Drive the service into ERROR via a probe failure during initialize(home=True).
    def boom():
        raise RuntimeError("stage communication lost")

    monkeypatch.setattr(sim_scope.stage, "get_pos", boom)
    with pytest.raises(FaultError):
        service.initialize(home=True)
    monkeypatch.undo()
    assert service.state == InstrumentState.ERROR

    req = AcquisitionRequest(
        yaml_path=_write_yaml(tmp_path, sim_scope),
        overrides={"output_path": str(tmp_path / "err_out")},
    )

    # start_acquisition is rejected before any job is created.
    with pytest.raises(FaultError) as exc:
        service.start_acquisition(req)
    assert exc.value.fault.category == FaultCategory.PROTOCOL
    assert exc.value.fault.code == 1002  # PROTOCOL_WRONG_STATE
    assert exc.value.fault.detail["current_state"] == "ERROR"
    assert service.jobs.active is None  # no phantom active job

    # move gets the same rejection.
    with pytest.raises(FaultError) as exc2:
        service.move(MoveRequest(mode="absolute", x=1.0))
    assert exc2.value.fault.code == 1002
    assert exc2.value.fault.detail["current_state"] == "ERROR"

    # reset() recovers to INITIALIZED, then a real acquisition succeeds.
    assert service.reset()["state"] == "INITIALIZED"
    assert service.state == InstrumentState.INITIALIZED

    handle = service.start_acquisition(req)
    assert service.jobs.wait(handle["job_id"], timeout_s=120.0)
    assert service.get_job(handle["job_id"])["outcome"] == "SUCCESS"


# ---- z_range refresh per run (no stale leakage) -------------------------


def test_start_acquisition_refreshes_z_range_from_current_stage_z(service, sim_scope, tmp_path):
    """_configure_controller must derive z_range from the *current* stage z on every
    run (mirroring the GUI pre-run path), not reuse a value derived once by the
    controller. With nz=1 the range collapses to (z, z).
    """
    z1 = 1.0
    service.move(MoveRequest(mode="absolute", z=z1))
    req1 = AcquisitionRequest(
        yaml_path=_write_yaml(tmp_path, sim_scope),
        overrides={"output_path": str(tmp_path / "z1_out")},
    )
    handle1 = service.start_acquisition(req1)
    try:
        assert service._mpc.z_range == pytest.approx([z1, z1], abs=0.01)
    finally:
        assert service.jobs.wait(handle1["job_id"], timeout_s=120.0)

    # Move Z, run again: the second run's z_range must update, not reuse z1's value.
    z2 = 2.0
    service.move(MoveRequest(mode="absolute", z=z2))
    req2 = AcquisitionRequest(
        yaml_path=_write_yaml(tmp_path, sim_scope),
        overrides={"output_path": str(tmp_path / "z2_out")},
    )
    handle2 = service.start_acquisition(req2)
    try:
        assert service._mpc.z_range == pytest.approx([z2, z2], abs=0.01)
    finally:
        assert service.jobs.wait(handle2["job_id"], timeout_s=120.0)


# ---- wells-by-name method + z_reference policy (Task 16) ----------------


def _wells_config(sim_scope, wells="A1", **overrides):
    """A wellplate method that specifies wells by NAME (no regions)."""
    cfg = {
        "acquisition": {"widget_type": "wellplate"},
        "sample": {"wellplate_format": "96 well plate"},
        "z_stack": {"nz": 1, "delta_z_mm": 0.001},
        "time_series": {"nt": 1, "delta_t_s": 0.0},
        "channels": [{"name": _first_channel(sim_scope)}],
        "autofocus": {"contrast_af": False, "laser_af": False},
        "wellplate_scan": {"scan_size_mm": 0.5, "overlap_percent": 10, "wells": wells},
    }
    for section, value in overrides.items():
        cfg[section] = {**cfg.get(section, {}), **value} if isinstance(value, dict) else value
    return cfg


def test_method_with_wells_e2e(service, sim_scope, tmp_path):
    """A method specifying wells by name (no regions) runs end-to-end, and the derived
    region X/Y are the well's centre from the one well -> stage transform (plate_transform_for)."""
    from control.core.plate_transform import plate_transform_for

    service.create_method("wells_method", _wells_config(sim_scope, wells="A1"))
    req = AcquisitionRequest(method="wells_method", overrides={"output_path": str(tmp_path / "wells_out")})
    handle = service.start_acquisition(req)
    try:
        exp_x, exp_y = plate_transform_for("96 well plate").well_center_mm(0, 0)
        centers = service._scan_coordinates.region_centers
        assert "A1" in centers
        assert centers["A1"][0] == pytest.approx(exp_x, abs=1e-6)
        assert centers["A1"][1] == pytest.approx(exp_y, abs=1e-6)
    finally:
        assert service.jobs.wait(handle["job_id"], timeout_s=120.0)
    assert service.get_job(handle["job_id"])["outcome"] == "SUCCESS"


def test_wells_by_name_are_regions_named_as_this_api_reads_them(service, sim_scope, tmp_path):
    """overrides.wells with a zero-padded name and a range: the regions are A1, A2, B1, B2, at the plate's well
    centres, whatever the form the wells were written in."""
    from control.core.plate_transform import plate_transform_for

    req = AcquisitionRequest(
        yaml_path=_write_yaml(tmp_path, sim_scope),
        overrides={"wells": "A01:B2", "output_path": str(tmp_path / "wells_named_out")},
    )
    handle = service.start_acquisition(req)
    try:
        centers = service._scan_coordinates.region_centers
        assert sorted(centers) == ["A1", "A2", "B1", "B2"]
        assert centers["B2"][:2] == pytest.approx(plate_transform_for("96 well plate").well_center_mm(1, 1))
    finally:
        assert service.jobs.wait(handle["job_id"], timeout_s=120.0)


def test_z_reference_z_mm_sets_z_range_and_region_z(service, sim_scope, tmp_path):
    """z_reference={"z_mm": v} makes v the run's Z baseline: z_range[0]==v and each
    derived region's z==v (independent of the current stage z)."""
    service.move(MoveRequest(mode="absolute", z=1.0))  # current z deliberately != z_mm
    z_mm = 3.0  # inside the sim Z limits [0.05, 7]
    service.create_method("wells_zmm", _wells_config(sim_scope, wells="A1"))
    req = AcquisitionRequest(
        method="wells_zmm",
        z_reference={"z_mm": z_mm},
        overrides={"output_path": str(tmp_path / "zmm_out")},
    )
    handle = service.start_acquisition(req)
    try:
        assert service._mpc.z_range == pytest.approx([z_mm, z_mm], abs=1e-6)
        assert service._scan_coordinates.region_centers["A1"][2] == pytest.approx(z_mm, abs=1e-6)
    finally:
        assert service.jobs.wait(handle["job_id"], timeout_s=120.0)


def test_a_saved_fov_list_is_imaged_at_its_x_and_y_and_at_the_request_s_z(service, sim_scope, tmp_path):
    """A region's saved FOV list wins over its centre (the rule of control.core.acquisition_settings, which the
    control server follows too), but Z is the request's: the Z a FOV was saved at does not move the stage."""
    import csv

    config = _config(sim_scope)
    config["wellplate_scan"]["regions"][0]["fovs"] = [[14.0, 11.0, 1.2], [14.6, 11.7, 1.3]]
    path = tmp_path / "acquisition.yaml"
    path.write_text(yaml.safe_dump(config))
    z_mm = 3.0
    req = AcquisitionRequest(
        yaml_path=str(path), z_reference={"z_mm": z_mm}, overrides={"output_path": str(tmp_path / "fovs_out")}
    )

    handle = service.start_acquisition(req)
    try:
        assert handle["expected_fov_count"] == 2
        assert service._scan_coordinates.region_fov_coordinates["A1"] == [(14.0, 11.0), (14.6, 11.7)]
        assert service._mpc.z_range == pytest.approx([z_mm, z_mm], abs=1e-6)
    finally:
        assert service.jobs.wait(handle["job_id"], timeout_s=120.0)
    assert service.get_job(handle["job_id"])["outcome"] == "SUCCESS"

    with open(f"{handle['output_dir']}/0/coordinates.csv", newline="") as f:  # where the stage was at each image
        imaged = [(float(r["x (mm)"]), float(r["y (mm)"]), float(r["z (um)"]) / 1000) for r in csv.DictReader(f)]
    assert imaged == [pytest.approx((14.0, 11.0, z_mm), abs=1e-3), pytest.approx((14.6, 11.7, z_mm), abs=1e-3)]


def test_z_reference_z_mm_out_of_limits_faults_no_job(service, sim_scope, tmp_path):
    """An out-of-limits z_mm is rejected with INVALID_PARAM_OUT_OF_RANGE (2001,
    component stage.z) and creates no job."""
    zmax = sim_scope.stage.get_config().Z_AXIS.MAX_POSITION
    service.create_method("wells_bad_z", _wells_config(sim_scope, wells="A1"))
    req = AcquisitionRequest(
        method="wells_bad_z",
        z_reference={"z_mm": zmax + 100.0},
        overrides={"output_path": str(tmp_path / "badz_out")},
    )
    # preflight reports the failed z_reference check
    pre = service.preflight(req)
    assert pre["ok"] is False
    assert any(c["name"] == "z_reference" and not c["ok"] for c in pre["checks"])

    with pytest.raises(FaultError) as exc:
        service.start_acquisition(req)
    assert exc.value.fault.category == FaultCategory.INVALID_PARAM
    assert exc.value.fault.code == 2001  # INVALID_PARAM_OUT_OF_RANGE
    assert exc.value.fault.component == "stage.z"
    assert service.jobs.active is None


def test_z_reference_autofocus_without_reference_rejected(service, sim_scope, tmp_path):
    """z_reference='autofocus' with laser AF enabled but no stored reference: preflight
    reports the failed check and start_acquisition raises AUTOFOCUS_NOT_READY (8002),
    creating no job. (Sim boots with support_laser_autofocus but no reference set.)"""
    assert service.autofocus_status()["reference_set"] is False
    service.create_method("wells_af", _wells_config(sim_scope, wells="A1", autofocus={"laser_af": True}))
    req = AcquisitionRequest(
        method="wells_af",
        z_reference="autofocus",
        overrides={"output_path": str(tmp_path / "af_out")},
    )
    pre = service.preflight(req)
    assert pre["ok"] is False
    assert any(c["name"] == "z_reference" and not c["ok"] for c in pre["checks"])

    with pytest.raises(FaultError) as exc:
        service.start_acquisition(req)
    assert exc.value.fault.category == FaultCategory.AUTOFOCUS
    assert exc.value.fault.code == 8002  # AUTOFOCUS_NOT_READY
    assert service.jobs.active is None


def test_z_reference_autofocus_with_af_disabled_is_invalid_param(service, sim_scope, tmp_path):
    """z_reference='autofocus' but no AF mode enabled for the run -> INVALID_PARAM."""
    service.create_method("wells_noaf", _wells_config(sim_scope, wells="A1"))
    req = AcquisitionRequest(
        method="wells_noaf",
        z_reference="autofocus",
        overrides={"output_path": str(tmp_path / "noaf_out")},
    )
    with pytest.raises(FaultError) as exc:
        service.start_acquisition(req)
    assert exc.value.fault.category == FaultCategory.INVALID_PARAM
    assert exc.value.fault.code == 2002  # INVALID_PARAM_BAD_VALUE
    assert service.jobs.active is None


def test_z_stacking_from_center_baseline(service, sim_scope, tmp_path):
    """FROM CENTER semantics (verified against widgets.py/multi_point_worker.py): the
    service does NOT pre-shift z_range. z_range[0] is set to the baseline z0 and the
    controller's z_stacking_config is set to "FROM CENTER" so the WORKER performs the
    half-stack shift at run time (prepare_z_stack / move_z_back_after_stack). Headlessly
    we therefore assert z_range[0]==z0 and z_stacking_config=="FROM CENTER"; the physical
    center-at-z0 is realized by the worker's stage moves, not by a z_range midpoint.
    """
    z_mm = 3.0
    cfg = _wells_config(sim_scope, wells="A1", z_stack={"nz": 3, "delta_z_mm": 0.002, "config": "FROM CENTER"})
    service.create_method("wells_center", cfg)
    req = AcquisitionRequest(
        method="wells_center",
        z_reference={"z_mm": z_mm},
        overrides={"output_path": str(tmp_path / "center_out")},
    )
    handle = service.start_acquisition(req)
    try:
        assert service._mpc.z_stacking_config == "FROM CENTER"
        assert service._mpc.z_range[0] == pytest.approx(z_mm, abs=1e-6)
        assert service._mpc.z_range[1] == pytest.approx(z_mm + 0.002 * (3 - 1), abs=1e-6)
    finally:
        assert service.jobs.wait(handle["job_id"], timeout_s=120.0)


# ---- a start that is refused (one owner of the stage at a time) ----------


def test_start_is_refused_while_something_else_holds_the_stage(service, sim_scope, tmp_path):
    """The early answer: before a job exists and before the regions and the experiment are replaced."""
    service._scan_coordinates.clear_regions()
    req = AcquisitionRequest(
        yaml_path=_write_yaml(tmp_path, sim_scope), overrides={"output_path": str(tmp_path / "refused_out")}
    )
    hold = sim_scope.stage_motion.take("the stage is homing")
    try:
        with pytest.raises(FaultError) as exc:
            service.start_acquisition(req)
    finally:
        hold.release()

    fault = exc.value.fault
    assert (fault.category, fault.code) == (FaultCategory.PROTOCOL, 1002)  # PROTOCOL_WRONG_STATE
    assert fault.message == "Refused: the stage is homing"
    assert service.jobs.active is None
    assert service.state == InstrumentState.INITIALIZED
    assert service._scan_coordinates.region_centers == {}
    assert not (tmp_path / "refused_out").exists()


def test_a_start_the_controller_refuses_ends_the_job_as_failed_with_the_reason(service, sim_scope, tmp_path):
    """The controller's own refusal (its start blocker here: the GUI's is the Z lift or a home in progress) comes
    after the job was accepted: the job ends as FAILURE with the reason, and the instrument is ready again."""
    req = AcquisitionRequest(
        yaml_path=_write_yaml(tmp_path, sim_scope), overrides={"output_path": str(tmp_path / "blocked_out")}
    )
    service._mpc.start_blocker = lambda: "the Z lift is moving"
    try:
        handle = service.start_acquisition(req)
    finally:
        service._mpc.start_blocker = None

    job = service.get_job(handle["job_id"])
    assert (job["state"], job["outcome"]) == ("COMPLETED", "FAILURE")
    assert job["fault"]["code"] == 6001  # ACQUISITION_START_FAILED
    assert job["fault"]["message"] == "Refused: the Z lift is moving"
    assert service.jobs.active is None
    assert service.state == InstrumentState.INITIALIZED
    assert sim_scope.stage_motion.holder is None

    # Ready again: the same request runs.
    handle = service.start_acquisition(req)
    assert service.jobs.wait(handle["job_id"], timeout_s=120.0)
    assert service.get_job(handle["job_id"])["outcome"] == "SUCCESS"


def test_a_start_refused_because_another_acquisition_took_the_stage_is_closed_by_the_service(
    service, sim_scope, tmp_path, monkeypatch
):
    """Another start (the GUI's) takes the stage between the early answer and run_acquisition(). The controller then
    reports no end for the refused start (the other run reports its own), so the service closes the job itself."""
    from control.core.multi_point_controller import ACQUISITION_RUNNING

    holds = []
    start_new_experiment = service._mpc.start_new_experiment

    def start_then_the_gui_takes_the_stage(*args, **kwargs):
        start_new_experiment(*args, **kwargs)
        holds.append(sim_scope.stage_motion.take(ACQUISITION_RUNNING))

    monkeypatch.setattr(service._mpc, "start_new_experiment", start_then_the_gui_takes_the_stage)
    req = AcquisitionRequest(
        yaml_path=_write_yaml(tmp_path, sim_scope), overrides={"output_path": str(tmp_path / "raced_out")}
    )
    try:
        handle = service.start_acquisition(req)
    finally:
        for hold in holds:
            hold.release()

    job = service.get_job(handle["job_id"])
    assert (job["state"], job["outcome"]) == ("COMPLETED", "FAILURE")
    assert job["fault"]["message"] == f"Refused: {ACQUISITION_RUNNING}"
    assert service.jobs.active is None
    assert service.state == InstrumentState.INITIALIZED


# ---- one run after another ------------------------------------------------


def test_the_next_start_is_accepted_as_soon_as_a_job_reads_completed(service, sim_scope, tmp_path, monkeypatch):
    """A run reports its end, and its job reads COMPLETED, a moment before its thread has closed the run's own log
    and gone. A client that starts the next run in that moment is not told that an acquisition is in progress."""
    close_the_log = service._mpc._stop_per_acquisition_log
    thread_is_leaving = []

    def close_the_log_slowly():
        thread_is_leaving.append(True)
        time.sleep(1.0)
        close_the_log()

    monkeypatch.setattr(service._mpc, "_stop_per_acquisition_log", close_the_log_slowly)
    req = AcquisitionRequest(
        yaml_path=_write_yaml(tmp_path, sim_scope), overrides={"output_path": str(tmp_path / "back_to_back")}
    )
    first = service.start_acquisition(req)
    assert service.jobs.wait(first["job_id"], timeout_s=120.0)
    assert service.get_job(first["job_id"])["outcome"] == "SUCCESS"
    assert service._mpc.acquisition_in_progress(), "the test is void: the first run's thread is gone already"

    second = service.start_acquisition(req)

    assert thread_is_leaving == [True], "the second run started under the first run's thread"
    assert service.jobs.wait(second["job_id"], timeout_s=120.0)
    assert service.get_job(second["job_id"])["outcome"] == "SUCCESS"
    assert second["job_id"] != first["job_id"]


def test_a_grid_run_saves_its_images_after_a_run_that_did_not(service, sim_scope, tmp_path):
    """A grid request says nothing about saving, so it saves: it does not keep "skip saving" from the run before,
    which would report its images as written with none on the disk."""
    config = _config(sim_scope)
    config["acquisition"]["skip_saving"] = True
    plan = tmp_path / "no_saving.yaml"
    plan.write_text(yaml.safe_dump(config))
    handle = service.start_acquisition(
        AcquisitionRequest(yaml_path=str(plan), overrides={"output_path": str(tmp_path / "not_saved")})
    )
    assert service.jobs.wait(handle["job_id"], timeout_s=120.0)
    assert service._mpc.skip_saving is True, "the test is void: the plan did not switch saving off"
    not_saved = service.get_job(handle["job_id"])
    assert not_saved["outcome"] == "SUCCESS" and not_saved["progress"]["images_acquired"] == 1
    assert not_saved["result"]["image_count_written"] == 0, "a run that saves nothing reported an image as written"

    handle = service.start_acquisition(
        AcquisitionRequest(
            grid={"wells": "A1", "channels": [_first_channel(sim_scope)], "nx": 1, "ny": 1},
            overrides={"output_path": str(tmp_path / "grid_saved")},
        )
    )
    assert service.jobs.wait(handle["job_id"], timeout_s=120.0)

    job = service.get_job(handle["job_id"])
    assert job["outcome"] == "SUCCESS"
    run_folder = tmp_path / "grid_saved" / handle["experiment_id"]
    images = [p for p in run_folder.rglob("*") if p.is_file() and p.suffix in (".tiff", ".tif", ".bmp")]
    assert len(images) == job["result"]["image_count_written"] == 1


def test_a_grid_run_is_a_run_of_wells_whatever_the_run_before_was(service, sim_scope, tmp_path):
    """What a saved plan sets and a grid request does not name is set by the grid run itself: wells picked by name
    on the wellplate tab, with the request's overlap."""
    config = _config(sim_scope)
    config["acquisition"]["xy_mode"] = "Current Position"
    config["wellplate_scan"]["overlap_percent"] = 33
    plan = tmp_path / "current_position.yaml"
    plan.write_text(yaml.safe_dump(config))
    handle = service.start_acquisition(
        AcquisitionRequest(yaml_path=str(plan), overrides={"output_path": str(tmp_path / "plan_out")})
    )
    assert service.jobs.wait(handle["job_id"], timeout_s=120.0)
    assert (service._mpc.xy_mode, service._mpc.overlap_percent) == ("Current Position", 33.0)

    handle = service.start_acquisition(
        AcquisitionRequest(
            grid={"wells": "A1", "channels": [_first_channel(sim_scope)], "nx": 1, "ny": 1, "overlap_percent": 15},
            overrides={"output_path": str(tmp_path / "grid_out")},
        )
    )
    assert service.jobs.wait(handle["job_id"], timeout_s=120.0)

    mpc = service._mpc
    assert (mpc.xy_mode, mpc.widget_type, mpc.overlap_percent, mpc.scan_size_mm) == (
        "Select Wells",
        "wellplate",
        15.0,
        0.0,
    )


def _service_with_a_stand_in_run(sim_scope, tmp_path, worker):
    """A service whose controller is a stand-in with only what the service reads at the end of a run."""
    svc = SquidCoreService(microscope=sim_scope, simulation=True, job_persist_path=tmp_path / "last_job.json")
    svc._mpc = types.SimpleNamespace(
        multiPointWorker=worker, abort_acqusition_requested=False, base_path=str(tmp_path), experiment_ID="run"
    )
    svc._on_acq_start(types.SimpleNamespace(experiment_ID="run", skip_saving=False))
    return svc, svc.jobs.active.job_id


def test_autofocus_failures_of_every_time_point_are_counted(sim_scope, tmp_path):
    # The worker counts a time point's failures and starts again from 0 at the next. Three in time point 1 and
    # none in time point 2 used to be reported as none (with no Slack set up).
    worker = types.SimpleNamespace(
        _compute_end_reason=lambda: "completed", _acquisition_error_count=0, _laser_af_failures=3, _timepoint_number=1
    )
    svc, job_id = _service_with_a_stand_in_run(sim_scope, tmp_path, worker)

    svc._on_timepoint_finished(0)
    worker._laser_af_failures, worker._timepoint_number = 0, 2
    svc._on_timepoint_finished(1)
    svc._on_acq_finished()

    assert svc.get_job(job_id)["progress"]["af_failures"] == 3


def test_autofocus_failures_of_a_time_point_that_was_cut_short_are_counted_too(sim_scope, tmp_path):
    worker = types.SimpleNamespace(
        _compute_end_reason=lambda: "user_abort", _acquisition_error_count=0, _laser_af_failures=1, _timepoint_number=1
    )
    svc, job_id = _service_with_a_stand_in_run(sim_scope, tmp_path, worker)

    svc._on_timepoint_finished(0)
    worker._laser_af_failures, worker._timepoint_number = 2, 2  # stopped inside time point 2
    svc._on_acq_finished()

    assert svc.get_job(job_id)["progress"]["af_failures"] == 3


def test_the_end_of_a_time_point_reaches_the_service_from_the_controller(service):
    worker = types.SimpleNamespace(_laser_af_failures=4, _timepoint_number=1)
    service._mpc.multiPointWorker = worker
    service._on_acq_start(types.SimpleNamespace(experiment_ID="run", skip_saving=False))
    try:
        service._mpc.callbacks.signal_timepoint_finished(0)
        assert service.jobs.active.progress.af_failures == 4
    finally:
        service._mpc.multiPointWorker = None
        service._on_acq_finished()


def test_a_stop_request_and_a_start_take_turns(service, sim_scope, tmp_path):
    # A stop request names a job. Between "that job is still running" and the stop itself, the job could end and
    # the next run start: the stop would then end a run nobody asked to stop. A start holds the command lock, so
    # the stop request does both steps under it.
    import threading

    service._mpc.multiPointWorker = types.SimpleNamespace(
        _compute_end_reason=lambda: "user_abort", _acquisition_error_count=0, _laser_af_failures=0, _timepoint_number=1
    )
    service._mpc.abort_acqusition_requested = False
    service._on_acq_start(types.SimpleNamespace(experiment_ID="run", skip_saving=False))
    job_id = service.jobs.active.job_id
    stopping = threading.Thread(target=service.abort_job, args=(job_id,), kwargs={"timeout_s": 5.0}, daemon=True)
    service._command_lock.acquire()  # a start is in flight
    try:
        stopping.start()
        stopping.join(timeout=0.3)
        asked_during_the_start = service._mpc.abort_acqusition_requested
    finally:
        service._command_lock.release()  # the start returns
    try:
        deadline = time.monotonic() + 5
        while not service._mpc.abort_acqusition_requested and time.monotonic() < deadline:
            time.sleep(0.01)
        asked_after_it = service._mpc.abort_acqusition_requested
    finally:
        service._on_acq_finished()  # the run ends; the stop request returns
        stopping.join(timeout=10)
        service._mpc.multiPointWorker = None
        service._mpc.abort_acqusition_requested = False

    assert not asked_during_the_start and asked_after_it


def test_shutting_down_stops_the_run_in_progress(service, sim_scope, tmp_path):
    req = AcquisitionRequest(
        yaml_path=_write_yaml(tmp_path, sim_scope),
        overrides={"output_path": str(tmp_path / "out_shutdown"), "wells": "A1:D6"},
    )
    handle = service.start_acquisition(req)

    assert service.shut_down(abort_timeout_s=120.0) is True

    job = service.get_job(handle["job_id"])
    assert job["state"] == "COMPLETED" and job["outcome"] in ("ABORTED", "SUCCESS")
    assert service.state == InstrumentState.SHUTTING_DOWN
    with pytest.raises(FaultError) as refused:
        service.start_acquisition(req)
    assert "shutting down" in refused.value.fault.message
    service._let_the_ended_run_leave()
    assert sim_scope.stage_motion.holder is None


def test_a_folder_named_without_a_path_is_looked_for_where_squid_runs(service, sim_scope, tmp_path, monkeypatch):
    # "new_output" has no folder part to climb to: the check used to call it not writable
    monkeypatch.chdir(tmp_path)
    req = AcquisitionRequest(yaml_path=_write_yaml(tmp_path, sim_scope), overrides={"output_path": "new_output"})
    checks = {c["name"]: c for c in service.preflight(req)["checks"]}
    assert checks["output_path"]["ok"] is True


def _order_of_a_start(service, monkeypatch):
    """Records the hold of the regions, their replacement and the controller's start, in the order they happen."""
    from contextlib import contextmanager

    order = []

    @contextmanager
    def held():
        order.append("regions held")
        try:
            yield
        finally:
            order.append("regions let go")

    monkeypatch.setattr(service._gui_bridge, "scan_regions_held", held)
    clear_regions = service._scan_coordinates.clear_regions
    run_acquisition = service._mpc.run_acquisition

    def clear_and_note():
        order.append("regions replaced")
        clear_regions()

    def run_and_note(*args, **kwargs):
        order.append("start")
        return run_acquisition(*args, **kwargs)

    monkeypatch.setattr(service._scan_coordinates, "clear_regions", clear_and_note)
    monkeypatch.setattr(service._mpc, "run_acquisition", run_and_note)
    return order


def test_a_grid_s_regions_are_held_from_before_they_are_built_until_the_run_has_started(
    service, sim_scope, tmp_path, monkeypatch
):
    """The window's tab that follows the stage replaces the shared regions with its own one-field grid whenever the
    stage comes to rest and no run is in progress. Seen in the simulated window: a grid started right after a move
    imaged that one field at the stage's position instead of its wells, and the job was a success."""
    order = _order_of_a_start(service, monkeypatch)

    handle = service.start_acquisition(
        AcquisitionRequest(
            grid={"wells": "A1", "channels": [_first_channel(sim_scope)], "nx": 1, "ny": 1},
            overrides={"output_path": str(tmp_path / "held_grid")},
        )
    )
    assert service.jobs.wait(handle["job_id"], timeout_s=120.0)

    assert order[0] == "regions held"
    assert order[-1] == "regions let go"
    assert "regions replaced" in order and order.index("regions replaced") < order.index("start")


def test_a_file_s_regions_are_held_from_before_they_are_built_until_the_run_has_started(
    service, sim_scope, tmp_path, monkeypatch
):
    order = _order_of_a_start(service, monkeypatch)

    handle = service.start_acquisition(
        AcquisitionRequest(
            yaml_path=_write_yaml(tmp_path, sim_scope), overrides={"output_path": str(tmp_path / "held_file")}
        )
    )
    assert service.jobs.wait(handle["job_id"], timeout_s=120.0)

    assert order[0] == "regions held"
    assert order[-1] == "regions let go"
    assert "regions replaced" in order and order.index("regions replaced") < order.index("start")
