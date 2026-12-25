import pytest

import control._def
from control.core import plate_transform
from squid_service.wells import index_to_row, parse_well_names, row_to_index, well_center_mm

PLATE = "96 well plate"


def test_row_index_roundtrip():
    for name, idx in (("A", 0), ("H", 7), ("Z", 25), ("AA", 26), ("AF", 31)):
        assert row_to_index(name) == idx
        assert index_to_row(idx) == name


def test_parse_single_and_list():
    assert parse_well_names("A1") == ["A1"]
    assert parse_well_names("a1, b12") == ["A1", "B12"]


def test_parse_range_expands_rectangle():
    assert parse_well_names("A1:B3") == ["A1", "A2", "A3", "B1", "B2", "B3"]


def test_parse_mixed_range_and_list():
    assert parse_well_names("A1:A2,C5") == ["A1", "A2", "C5"]


def test_parse_rejects_garbage():
    with pytest.raises(ValueError):
        parse_well_names("1A")
    with pytest.raises(ValueError):
        parse_well_names("")


def _nominal(monkeypatch):
    """The 96 well plate as shipped: A1 not measured on this machine (so WELLPLATE_OFFSET applies), holder not
    rotated. Returns its settings."""
    settings = dict(control._def.get_wellplate_settings(PLATE), a1_measured=False)
    monkeypatch.setattr(control._def, "get_wellplate_settings", lambda _format: settings)
    monkeypatch.setattr(plate_transform, "_resolve_rotation", lambda _settings, _definition: (0.0, "none"))
    return settings


def test_well_center_includes_wellplate_offset(monkeypatch):
    settings = _nominal(monkeypatch)
    monkeypatch.setattr(control._def, "WELLPLATE_OFFSET_X_mm", 2.0, raising=False)
    monkeypatch.setattr(control._def, "WELLPLATE_OFFSET_Y_mm", -1.0, raising=False)
    x, y = well_center_mm("B3", PLATE)
    assert x == pytest.approx(settings["a1_x_mm"] + 2 * settings["well_spacing_x_mm"] + 2.0)
    assert y == pytest.approx(settings["a1_y_mm"] + 1 * settings["well_spacing_y_mm"] - 1.0)


def test_well_center_is_the_plate_transform_s(monkeypatch):
    # One owner of the well -> stage transform: a measured A1 (no WELLPLATE_OFFSET then) and the holder's rotation
    # reach the API's wells as they reach the GUI's.
    settings = dict(control._def.get_wellplate_settings(PLATE), a1_measured=True)
    monkeypatch.setattr(control._def, "get_wellplate_settings", lambda _format: settings)
    monkeypatch.setattr(plate_transform, "_resolve_rotation", lambda _settings, _definition: (90.0, "holder"))
    monkeypatch.setattr(control._def, "WELLPLATE_OFFSET_X_mm", 2.0, raising=False)
    monkeypatch.setattr(control._def, "WELLPLATE_OFFSET_Y_mm", -1.0, raising=False)

    x, y = well_center_mm("B3", PLATE)

    # +90 degrees about A1: two columns along x become +y, one row along y becomes -x
    assert x == pytest.approx(settings["a1_x_mm"] - 1 * settings["well_spacing_y_mm"])
    assert y == pytest.approx(settings["a1_y_mm"] + 2 * settings["well_spacing_x_mm"])
    assert (x, y) == plate_transform.plate_transform_for(PLATE).well_center_mm(1, 2)


def test_well_center_rejects_out_of_plate():
    with pytest.raises(ValueError):
        well_center_mm("I1", PLATE)  # row 9 on an 8-row plate
    with pytest.raises(ValueError):
        well_center_mm("A13", PLATE)


def test_well_center_rejects_an_unknown_format():
    with pytest.raises(ValueError):
        well_center_mm("A1", "no such plate")


def test_a_range_no_plate_could_hold_is_refused_before_it_is_built():
    # "A1:A1000000000" in a request or a saved method would build a billion names before the first is checked
    # against the plate. (A smaller range here: without the refusal this test fails; it does not take the
    # computer down.)
    with pytest.raises(ValueError, match="more wells than any plate"):
        parse_well_names("A1:A200000")


def test_the_largest_plate_can_still_be_named_as_one_range():
    assert len(parse_well_names("A1:AF48")) == 1536
