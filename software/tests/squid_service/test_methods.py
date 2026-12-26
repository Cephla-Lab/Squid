"""Unit tests for the named acquisition-method registry (URS API-METH-001..005).

Pure Python: no hardware, no Microscope. Uses tmp_path for the methods dir.
"""

import pytest
import yaml

from squid_service.faults import FaultCategory, FaultError
from squid_service.methods import MethodRegistry


def _valid_config(channel="BF LED matrix full"):
    return {
        "acquisition": {"widget_type": "wellplate"},
        "sample": {"wellplate_format": "96 well plate"},
        "z_stack": {"nz": 1, "delta_z_mm": 0.001},
        "time_series": {"nt": 1, "delta_t_s": 0.0},
        "channels": [{"name": channel}],
        "autofocus": {"contrast_af": False, "laser_af": False},
        "wellplate_scan": {
            "scan_size_mm": 0.5,
            "overlap_percent": 10,
            "regions": [{"name": "A1", "center_mm": [14.3, 11.36, 0.5], "shape": "Square"}],
        },
    }


def test_save_list_get_roundtrip(tmp_path):
    reg = MethodRegistry(tmp_path)
    reg.save("scan_a", _valid_config(), overwrite=False)

    listed = reg.list()
    assert len(listed) == 1
    summary = listed[0]
    assert summary["name"] == "scan_a"
    assert summary["widget_type"] == "wellplate"
    assert summary["nz"] == 1
    assert summary["nt"] == 1
    assert summary["wellplate_format"] == "96 well plate"
    # No fov_pattern -> legacy coverage behavior.
    assert summary["pattern"] == "coverage"

    got = reg.get("scan_a")
    assert got["name"] == "scan_a"
    assert got["config"]["acquisition"]["widget_type"] == "wellplate"


def test_list_summary_reports_fov_pattern(tmp_path):
    reg = MethodRegistry(tmp_path)
    config = _valid_config()
    # A per-well pattern requires wells-by-name (not explicit regions).
    config["wellplate_scan"] = {
        "overlap_percent": 10,
        "wells": "A1:B2",
        "fov_pattern": {"type": "centered_grid", "nx": 2, "ny": 2},
    }
    reg.save("grid_method", config, overwrite=False)

    summary = reg.list()[0]
    assert summary["pattern"] == "centered_grid"
    assert summary["wells"] == "A1:B2"


def test_save_existing_without_overwrite_faults(tmp_path):
    reg = MethodRegistry(tmp_path)
    reg.save("dup", _valid_config(), overwrite=False)
    with pytest.raises(FaultError) as exc:
        reg.save("dup", _valid_config(), overwrite=False)
    assert exc.value.fault.category == FaultCategory.INVALID_PARAM


def test_overwrite_missing_faults_unknown(tmp_path):
    reg = MethodRegistry(tmp_path)
    with pytest.raises(FaultError) as exc:
        reg.save("ghost", _valid_config(), overwrite=True)
    assert exc.value.fault.category == FaultCategory.PROTOCOL
    assert exc.value.fault.code == 1001  # PROTOCOL_UNKNOWN_RESOURCE


def test_update_existing_with_overwrite(tmp_path):
    reg = MethodRegistry(tmp_path)
    reg.save("m", _valid_config(), overwrite=False)
    updated = _valid_config()
    updated["time_series"]["nt"] = 3
    reg.save("m", updated, overwrite=True)
    assert reg.get("m")["config"]["time_series"]["nt"] == 3


def test_delete_unknown_faults(tmp_path):
    reg = MethodRegistry(tmp_path)
    with pytest.raises(FaultError) as exc:
        reg.delete("nope")
    assert exc.value.fault.category == FaultCategory.PROTOCOL
    assert exc.value.fault.code == 1001


def test_delete_roundtrip(tmp_path):
    reg = MethodRegistry(tmp_path)
    reg.save("gone", _valid_config(), overwrite=False)
    assert reg.exists("gone")
    reg.delete("gone")
    assert not reg.exists("gone")


@pytest.mark.parametrize("bad_name", ["../evil", "", "a/b", "with space", ".hidden"])
def test_invalid_name_faults(tmp_path, bad_name):
    reg = MethodRegistry(tmp_path)
    with pytest.raises(FaultError) as exc:
        reg.path_for(bad_name)
    assert exc.value.fault.category == FaultCategory.INVALID_PARAM
    assert reg.exists(bad_name) is False


def test_save_invalid_name_faults(tmp_path):
    reg = MethodRegistry(tmp_path)
    with pytest.raises(FaultError) as exc:
        reg.save("../evil", _valid_config(), overwrite=False)
    assert exc.value.fault.category == FaultCategory.INVALID_PARAM


def test_save_invalid_config_faults(tmp_path):
    reg = MethodRegistry(tmp_path)
    bad = {"acquisition": {"widget_type": "not_a_real_type"}}
    with pytest.raises(FaultError) as exc:
        reg.save("bad_cfg", bad, overwrite=False)
    assert exc.value.fault.category == FaultCategory.INVALID_PARAM


def test_list_carries_error_for_unparseable(tmp_path):
    reg = MethodRegistry(tmp_path)
    reg.save("good", _valid_config(), overwrite=False)
    (tmp_path / "broken.yaml").write_text("{ this is not: valid: yaml :::")

    listed = {s["name"]: s for s in reg.list()}
    assert "good" in listed and "error" not in listed["good"]
    assert "broken" in listed and "error" in listed["broken"]


def test_list_empty_when_dir_missing(tmp_path):
    reg = MethodRegistry(tmp_path / "does_not_exist")
    assert reg.list() == []


def test_get_unknown_faults(tmp_path):
    reg = MethodRegistry(tmp_path)
    with pytest.raises(FaultError) as exc:
        reg.get("missing")
    assert exc.value.fault.code == 1001


def test_saved_file_is_yaml(tmp_path):
    reg = MethodRegistry(tmp_path)
    reg.save("y", _valid_config(), overwrite=False)
    path = tmp_path / "y.yaml"
    assert path.exists()
    loaded = yaml.safe_load(path.read_text())
    assert loaded["acquisition"]["widget_type"] == "wellplate"


def test_an_update_that_fails_while_it_is_written_keeps_the_method_as_it_was(tmp_path, monkeypatch):
    import squid_service.methods as methods

    reg = MethodRegistry(tmp_path)
    reg.save("scan_a", _valid_config(), overwrite=False)
    saved = reg.get("scan_a")
    changed = _valid_config()
    changed["z_stack"]["nz"] = 7
    real_dump = yaml.safe_dump

    def dump_that_fills_the_disk(data, stream=None, **kwargs):
        if stream is not None and tmp_path in __import__("pathlib").Path(stream.name).parents:
            stream.write("acquisition: {widg")
            raise OSError(28, "No space left on device")
        return real_dump(data, stream, **kwargs)

    monkeypatch.setattr(methods.yaml, "safe_dump", dump_that_fills_the_disk)
    with pytest.raises(OSError):
        reg.save("scan_a", changed, overwrite=True)
    monkeypatch.undo()

    assert reg.get("scan_a") == saved
    assert [p.name for p in tmp_path.iterdir()] == ["scan_a.yaml"]


def test_two_creations_of_one_name_at_the_same_moment_make_one_method(tmp_path, monkeypatch):
    # The second request arrives while the first is between "no such method yet" and writing the file.
    import threading

    reg = MethodRegistry(tmp_path)
    first_config = _valid_config()
    second_config = _valid_config()
    second_config["z_stack"]["nz"] = 7
    second_result = []

    def create_second():
        try:
            reg.save("scan_a", second_config, overwrite=False)
            second_result.append("created")
        except FaultError as refused:
            second_result.append(refused.fault.message)

    second = threading.Thread(target=create_second)
    validate = reg._validate_config

    def validate_with_a_second_request_arriving(config):
        if config is first_config:
            second.start()
            second.join(timeout=0.5)
        validate(config)

    monkeypatch.setattr(reg, "_validate_config", validate_with_a_second_request_arriving)
    reg.save("scan_a", first_config, overwrite=False)
    second.join(timeout=5)

    assert len(second_result) == 1 and "already exists" in second_result[0]
    assert reg.get("scan_a")["config"]["z_stack"]["nz"] == 1
