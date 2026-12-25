"""tools/script_create_zarr_from_acquisition.py: the command line is read as its usage text says."""

import importlib.util
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[1] / "tools" / "script_create_zarr_from_acquisition.py"


@pytest.fixture(scope="module")
def tool():
    spec = importlib.util.spec_from_file_location("script_create_zarr_from_acquisition", TOOL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_last_argument_limits_the_time_points(tool):
    arguments = tool.parse_arguments(["tool", "in", "out.zarr", "1", "2", "3.45", "10", "3", "2"])

    assert arguments == ("in", "out.zarr", 1, 2, 3.45, 10.0, [0, 1, 2], [0, 1])


def test_with_the_z_limit_only_every_time_point_is_used(tool):
    arguments = tool.parse_arguments(["tool", "in", "out.zarr", "1", "2", "3.45", "10", "3"])

    assert arguments == ("in", "out.zarr", 1, 2, 3.45, 10.0, [0, 1, 2], None)


def test_without_the_optional_arguments_the_defaults_apply(tool):
    assert tool.parse_arguments(["tool", "in", "out.zarr"]) == ("in", "out.zarr", 0, 0, 1.85, 20.0, None, None)


def test_a_wrong_number_of_arguments_is_refused(tool):
    with pytest.raises(RuntimeError):
        tool.parse_arguments(["tool", "in"])
