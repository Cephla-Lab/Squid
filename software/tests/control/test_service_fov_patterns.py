import pytest
import yaml

import control.microscope
import tests.control.test_stubs as ts
from squid_service.models import AcquisitionRequest
from squid_service.service import SquidCoreService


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


def _write_yaml(tmp_path, sim_scope, wellplate_scan):
    objective = sim_scope.objective_store.current_objective
    channel = sim_scope.live_controller.get_channels(objective)[0].name
    config = {
        "acquisition": {"widget_type": "wellplate"},
        "sample": {"wellplate_format": "96 well plate"},
        "z_stack": {"nz": 1, "delta_z_mm": 0.001},
        "time_series": {"nt": 1, "delta_t_s": 0.0},
        "channels": [{"name": channel}],
        "autofocus": {"contrast_af": False, "laser_af": False},
        "wellplate_scan": {"wells": "A1:A2", "overlap_percent": 10, **wellplate_scan},
    }
    path = tmp_path / "acquisition.yaml"
    path.write_text(yaml.safe_dump(config))
    return str(path)


def _preflight_and_configure(service, yaml_path, tmp_path):
    req = AcquisitionRequest(yaml_path=yaml_path, overrides={"output_path": str(tmp_path)})
    assert service.preflight(req)["ok"] is True
    # the regions and the controller's settings exactly as start_acquisition makes them, without running
    from control.acquisition_yaml_loader import parse_acquisition_yaml

    yaml_data = parse_acquisition_yaml(yaml_path)
    z0 = service._microscope.stage.get_pos().z_mm
    service._apply_yaml_settings(yaml_data, None, None, z0)
    return service._scan_coordinates


def test_centered_grid_counts_and_rowmajor_order(service, sim_scope, tmp_path):
    sc = _preflight_and_configure(
        service,
        _write_yaml(tmp_path, sim_scope, {"fov_pattern": {"type": "centered_grid", "nx": 3, "ny": 2}}),
        tmp_path,
    )
    for well in ("A1", "A2"):
        coords = sc.region_fov_coordinates[well]
        assert len(coords) == 6
        # row-major: y non-decreasing, x increasing within each row
        ys = [c[1] for c in coords]
        assert ys == sorted(ys)
        row0 = coords[0:3]
        assert [c[0] for c in row0] == sorted(c[0] for c in row0)
    # same relative offsets in every well
    a1 = sc.region_fov_coordinates["A1"]
    a2 = sc.region_fov_coordinates["A2"]
    rel1 = [(round(x - a1[0][0], 6), round(y - a1[0][1], 6)) for x, y, *_ in a1]
    rel2 = [(round(x - a2[0][0], 6), round(y - a2[0][1], 6)) for x, y, *_ in a2]
    assert rel1 == rel2


def test_a_pattern_s_fovs_are_x_and_y_and_the_well_is_recorded_at_its_centre(service, sim_scope, tmp_path):
    """The FOVs of a pattern carry no Z of their own (as the FOVs of a coverage scan: the run's Z is the request's),
    and the region is the well: its centre is the well's, not the mean of the FOVs picked in it."""
    from squid_service.wells import well_center_mm

    pattern = {"type": "grid_subset", "nx": 3, "ny": 3, "tiles": [[0, 0], [0, 1]]}
    sc = _preflight_and_configure(service, _write_yaml(tmp_path, sim_scope, {"fov_pattern": pattern}), tmp_path)

    z0 = service._microscope.stage.get_pos().z_mm
    for well in ("A1", "A2"):
        assert all(len(fov) == 2 for fov in sc.region_fov_coordinates[well])
        assert sc.region_centers[well] == [*well_center_mm(well, "96 well plate"), z0]
        assert sc.region_shapes[well] == "Square"
    assert list(sc.region_centers) == ["A1", "A2"]


def test_coverage_unchanged(service, sim_scope, tmp_path):
    sc = _preflight_and_configure(service, _write_yaml(tmp_path, sim_scope, {"scan_size_mm": 0.5}), tmp_path)
    assert set(sc.region_fov_coordinates.keys()) == {"A1", "A2"}


def test_a_coverage_pattern_is_the_scan_of_a_well_with_the_pattern_s_settings(service, sim_scope, tmp_path):
    """fov_pattern "coverage" is what a file without a pattern asks for, with the scan size, overlap and shape
    read from the pattern: the same FOVs as the same values given the old way, and the controller told the same."""
    flat = {"scan_size_mm": 1.5, "overlap_percent": 20}
    sc = _preflight_and_configure(service, _write_yaml(tmp_path, sim_scope, flat), tmp_path)
    expected = {well: list(fovs) for well, fovs in sc.region_fov_coordinates.items()}
    assert len(expected["A1"]) > 1

    pattern = {"type": "coverage", "scan_size_mm": 1.5, "overlap_percent": 20, "shape": "Square"}
    sc = _preflight_and_configure(service, _write_yaml(tmp_path, sim_scope, {"fov_pattern": pattern}), tmp_path)

    assert {well: list(fovs) for well, fovs in sc.region_fov_coordinates.items()} == expected
    assert (service._mpc.scan_size_mm, service._mpc.overlap_percent) == (1.5, 20.0)


def test_grid_subset_filters_rowmajor_tiles(service, sim_scope, tmp_path):
    pattern = {"type": "grid_subset", "nx": 3, "ny": 2, "tiles": [[0, 0], [1, 2]]}
    sc = _preflight_and_configure(service, _write_yaml(tmp_path, sim_scope, {"fov_pattern": pattern}), tmp_path)
    for well in ("A1", "A2"):
        assert len(sc.region_fov_coordinates[well]) == 2
    # tile [0,0] is the grid's min-x/min-y corner; [1,2] is max-x of row 1
    a1 = sc.region_fov_coordinates["A1"]
    assert a1[0][0] < a1[1][0] and a1[0][1] < a1[1][1]
    # identical relative geometry across wells
    a2 = sc.region_fov_coordinates["A2"]
    rel1 = [(round(x - a1[0][0], 6), round(y - a1[0][1], 6)) for x, y, *_ in a1]
    rel2 = [(round(x - a2[0][0], 6), round(y - a2[0][1], 6)) for x, y, *_ in a2]
    assert rel1 == rel2


def test_grid_subset_tiles_are_row_and_column_whatever_the_scan_order(service, sim_scope, tmp_path):
    """With the scan set to S-Pattern the second row of a grid is imaged right to left. A tile is still named by
    its row and its column from the left: [1, 0] is the second row's left FOV. The scan's setting is not touched."""
    from squid_service.wells import well_center_mm

    sc = service._scan_coordinates
    original = sc.fov_pattern
    sc.fov_pattern = "S-Pattern"
    try:
        pattern = {"type": "grid_subset", "nx": 2, "ny": 2, "tiles": [[1, 0]]}
        _preflight_and_configure(service, _write_yaml(tmp_path, sim_scope, {"fov_pattern": pattern}), tmp_path)
        a1 = service._scan_coordinates.region_fov_coordinates["A1"]
        assert len(a1) == 1
        cx, cy = well_center_mm("A1", "96 well plate")
        assert a1[0][0] < cx and a1[0][1] > cy
        assert service._scan_coordinates.fov_pattern == "S-Pattern"
    finally:
        sc.fov_pattern = original


def test_grid_subset_clipped_by_the_stage_s_travel_is_refused(service, sim_scope, tmp_path, monkeypatch):
    """With FOVs of the grid outside the stage's travel a tile's place in the grid would name another FOV."""
    import control._def
    from squid_service.faults import FaultCategory, FaultError
    from squid_service.wells import well_center_mm

    cx, _ = well_center_mm("A1", "96 well plate")
    monkeypatch.setattr(control._def.SOFTWARE_POS_LIMIT, "X_NEGATIVE", cx)  # the left half of A1 is out of reach
    pattern = {"type": "grid_subset", "nx": 2, "ny": 2, "tiles": [[0, 1]]}
    yaml_path = _write_yaml(tmp_path, sim_scope, {"fov_pattern": pattern})
    from control.acquisition_yaml_loader import parse_acquisition_yaml

    with pytest.raises(FaultError) as refused:
        service._apply_yaml_settings(parse_acquisition_yaml(yaml_path), None, None, 1.0)

    assert refused.value.fault.category == FaultCategory.INVALID_PARAM
    assert "grid clipped by stage limits (2/4" in refused.value.fault.message


def test_a_random_fov_outside_the_stage_s_travel_is_refused(service, sim_scope, tmp_path, monkeypatch):
    """A FOV the stage cannot reach is never left out silently and never handed to the run."""
    import control._def
    from control.acquisition_yaml_loader import parse_acquisition_yaml
    from squid_service.faults import FaultCategory, FaultError
    from squid_service.wells import well_center_mm

    cx, _ = well_center_mm("A1", "96 well plate")
    monkeypatch.setattr(control._def.SOFTWARE_POS_LIMIT, "X_NEGATIVE", cx)
    pattern = {"type": "random", "n_fovs": 20, "seed": 3}
    yaml_path = _write_yaml(tmp_path, sim_scope, {"fov_pattern": pattern})

    with pytest.raises(FaultError) as refused:
        service._apply_yaml_settings(parse_acquisition_yaml(yaml_path), None, None, 1.0)

    assert refused.value.fault.category == FaultCategory.INVALID_PARAM
    assert "outside the software XY limits" in refused.value.fault.message


def test_random_seeded_reproducible_and_per_well_different(service, sim_scope, tmp_path):
    pattern = {"type": "random", "n_fovs": 5, "seed": 42}
    sc1 = _preflight_and_configure(service, _write_yaml(tmp_path, sim_scope, {"fov_pattern": pattern}), tmp_path)
    a1_first = list(sc1.region_fov_coordinates["A1"])
    a2_first = list(sc1.region_fov_coordinates["A2"])
    assert len(a1_first) == 5 and len(a2_first) == 5
    assert a1_first != a2_first  # independent per well
    # reproducible: reconfigure, same coordinates
    sc2 = _preflight_and_configure(service, _write_yaml(tmp_path, sim_scope, {"fov_pattern": pattern}), tmp_path)
    assert list(sc2.region_fov_coordinates["A1"]) == a1_first


def test_api_centered_grid_run_saves_v2_record(service, sim_scope, tmp_path):
    from control.acquisition_yaml_loader import parse_acquisition_yaml
    from squid_service.models import AcquisitionRequest

    out = tmp_path / "out"
    req = AcquisitionRequest(
        yaml_path=_write_yaml(tmp_path, sim_scope, {"fov_pattern": {"type": "centered_grid", "nx": 2, "ny": 2}}),
        overrides={"output_path": str(out)},
    )
    assert service.preflight(req)["ok"] is True
    handle = service.start_acquisition(req)
    assert service.jobs.wait(handle["job_id"], timeout_s=120.0)
    saved = list(out.rglob("acquisition.yaml"))
    assert saved, "acquisition.yaml record not written"
    data = parse_acquisition_yaml(str(saved[0]))
    assert data.wells is not None  # not the legacy regions form
    assert data.wellplate_regions is None
    assert data.fov_pattern is not None and data.fov_pattern["type"] == "centered_grid"
    assert data.fov_pattern["nx"] == 2 and data.fov_pattern["ny"] == 2
    # The pattern was this run's: the controller keeps none for a run started from the window after it
    assert service._mpc.fov_pattern is None
    assert service.get_job(handle["job_id"])["outcome"] == "SUCCESS"
    assert handle["expected_fov_count"] == 8


def test_api_wells_run_without_a_pattern_keeps_the_region_lists(service, sim_scope, tmp_path):
    """A method of wells that names no fov_pattern is recorded as before schema v2: each well with its centre and
    the X and Y of every FOV, the record the control server, the fluidics runner and the gallery read."""
    from control.acquisition_yaml_loader import parse_acquisition_yaml

    out = tmp_path / "out"
    req = AcquisitionRequest(
        yaml_path=_write_yaml(tmp_path, sim_scope, {"scan_size_mm": 0.5}), overrides={"output_path": str(out)}
    )
    handle = service.start_acquisition(req)
    assert service.jobs.wait(handle["job_id"], timeout_s=120.0)

    data = parse_acquisition_yaml(str(next(out.rglob("acquisition.yaml"))))
    assert data.wells is None and data.fov_pattern is None
    assert [region["name"] for region in data.wellplate_regions] == ["A1", "A2"]
    assert all(region["fovs"] for region in data.wellplate_regions)


def test_api_grid_branch_run_saves_v2_centered_grid(service, sim_scope, tmp_path):
    """A service inline-`grid` request must round-trip its dict construction end-to-end as a
    v2 `centered_grid` record. Unlike the yaml/method branch, the grid branch builds the
    `fov_pattern` dict itself (start_acquisition hands it to the run with the request's nx, ny
    and overlap), so this exercises that inline construction rather than a loader-normalized dict."""
    from control.acquisition_yaml_loader import parse_acquisition_yaml
    from squid_service.models import AcquisitionRequest, GridSpec

    objective = sim_scope.objective_store.current_objective
    channel = sim_scope.live_controller.get_channels(objective)[0].name
    out = tmp_path / "out"
    req = AcquisitionRequest(
        grid=GridSpec(
            wells="A1:A2",
            channels=[channel],
            nx=2,
            ny=3,
            overlap_percent=15,
            wellplate_format="96 well plate",
        ),
        overrides={"output_path": str(out)},
    )
    assert service.preflight(req)["ok"] is True
    handle = service.start_acquisition(req)
    assert service.jobs.wait(handle["job_id"], timeout_s=120.0)
    saved = list(out.rglob("acquisition.yaml"))
    assert saved, "acquisition.yaml record not written"
    data = parse_acquisition_yaml(str(saved[0]))
    assert data.wells is not None  # not the legacy regions form
    assert data.wellplate_regions is None
    assert data.fov_pattern is not None and data.fov_pattern["type"] == "centered_grid"
    assert data.fov_pattern["nx"] == 2
    assert data.fov_pattern["ny"] == 3
    assert data.fov_pattern["overlap_percent"] == 15


def test_api_legacy_regions_run_saves_regions_form(service, sim_scope, tmp_path):
    """An API run of a legacy regions[].center_mm method (no wells) must still save the
    coordinate-based `regions` form: it names no pattern, whatever its scan mode."""
    from control.acquisition_yaml_loader import parse_acquisition_yaml
    from squid_service.models import AcquisitionRequest

    regions = [{"name": "R1", "center_mm": [14.3, 11.36, 0.5], "shape": "Square"}]
    out = tmp_path / "out"
    req = AcquisitionRequest(
        yaml_path=_write_yaml(tmp_path, sim_scope, {"wells": None, "scan_size_mm": 0.5, "regions": regions}),
        overrides={"output_path": str(out)},
    )
    assert service.preflight(req)["ok"] is True
    handle = service.start_acquisition(req)
    assert service.jobs.wait(handle["job_id"], timeout_s=120.0)
    saved = list(out.rglob("acquisition.yaml"))
    assert saved, "acquisition.yaml record not written"
    data = parse_acquisition_yaml(str(saved[0]))
    assert data.wells is None  # legacy regions form preserved
    assert data.wellplate_regions is not None
    assert data.fov_pattern is None


def test_random_within_well_bounds(service, sim_scope, tmp_path):
    import control._def

    pattern = {"type": "random", "n_fovs": 8, "seed": 1}
    sc = _preflight_and_configure(service, _write_yaml(tmp_path, sim_scope, {"fov_pattern": pattern}), tmp_path)
    settings = control._def.get_wellplate_settings("96 well plate")
    from squid_service.wells import well_center_mm

    cx, cy = well_center_mm("A1", "96 well plate")
    radius = settings["well_size_mm"] / 2.0
    for x, y, *_ in sc.region_fov_coordinates["A1"]:
        assert ((x - cx) ** 2 + (y - cy) ** 2) ** 0.5 <= radius + 1e-9


def test_the_tab_is_not_asked_to_load_a_pattern_it_has_no_controls_for(service, sim_scope, tmp_path, monkeypatch):
    """The tab answers such a file with a message box, and a start from the API would wait until someone closed
    it. A coverage pattern and a file without one are loaded into the tab as before."""
    loaded = []
    monkeypatch.setattr(
        service._gui_bridge,
        "sync_yaml_to_widgets",
        lambda yaml_data, yaml_path: loaded.append((yaml_data.fov_pattern or {}).get("type")),
    )
    # The start is refused: nothing runs.
    monkeypatch.setattr(service._mpc, "run_acquisition", lambda starter=None: False)

    for wellplate_scan in (
        {"fov_pattern": {"type": "random", "n_fovs": 2, "seed": 1}},
        {"fov_pattern": {"type": "coverage", "scan_size_mm": 0.5}},
        {"scan_size_mm": 0.5},
    ):
        yaml_path = _write_yaml(tmp_path, sim_scope, wellplate_scan)
        service.start_acquisition(AcquisitionRequest(yaml_path=yaml_path, overrides={"output_path": str(tmp_path)}))

    assert loaded == ["coverage", None]
