import pytest
import yaml

from control.models.fluidics_protocol import (
    CoordinatesBlock,
    ProtocolFile,
    SettingsBlock,
    expand_rounds,
    folder_problems,
    imaging_folder,
    load_protocol,
    parse_port_list,
    round_blocks,
    save_protocol,
    split_into_steps,
    strip_for_library,
)

SETTINGS = {"channels": ["A", "B"], "z_stack": {"nz": 3, "delta_z_um": 0.5}, "autofocus": {"laser_af": True}}
COORDS = {"regions": [{"name": "A1", "fovs": [[1.0, 2.0, 3.0], [1.5, 2.0, 3.0]]}]}


def _protocol():
    return ProtocolFile(
        name="demo",
        imaging={"settings": {"cur": SETTINGS}, "coordinates": {"cur": COORDS}},
        sequences=[
            {
                "type": "priming",
                "round": "setup",
                "name": "prime",
                "fluidic_port": 25,
                "flow_rate": 5000,
                "volume": 800,
            },
            {
                "type": "flow_reagent",
                "round": "R01",
                "name": "probe",
                "fluidic_port": 1,
                "flow_rate": 2000,
                "volume": 500,
            },
            {
                "type": "flow_reagent",
                "round": "R01",
                "name": "wash",
                "fluidic_port": 25,
                "flow_rate": 5000,
                "volume": 1000,
            },
            {
                "type": "imaging",
                "round": "R01",
                "name": "image",
                "folder": "image",
                "settings": "cur",
                "coordinates": "cur",
            },
            {
                "type": "flow_reagent",
                "round": "R01",
                "name": "cleave",
                "fluidic_port": 26,
                "flow_rate": 5000,
                "volume": 2000,
            },
            {
                "type": "clean_up",
                "round": "final",
                "name": "cleanup",
                "fluidic_port": 28,
                "flow_rate": 10000,
                "volume": 2000,
            },
        ],
    )


def test_blocks_accept_export_shaped_dicts():
    s = SettingsBlock.model_validate(SETTINGS)
    c = CoordinatesBlock.model_validate(COORDS)
    assert s.channels == ["A", "B"] and s.z_stack.nz == 3
    assert s.autofocus.laser_af is True and s.autofocus.contrast_af is False
    assert c.fov_count == 2 and c.regions[0].name == "A1"


def test_imaging_rows_are_validated_and_unknown_keys_rejected():
    with pytest.raises(ValueError):
        ProtocolFile(sequences=[{"type": "imaging", "folder": "x", "bogus": 1}])
    p = _protocol()
    assert [(i, r.folder) for i, r in p.imaging_rows()] == [(3, "image")]


def test_strip_for_library_drops_imaging_rows_and_keeps_round():
    rows = strip_for_library(_protocol().sequences)
    assert [r["type"] for r in rows] == ["priming", "flow_reagent", "flow_reagent", "flow_reagent", "clean_up"]
    assert all(r.get("round") for r in rows)  # the library accepts round natively
    assert rows[1]["fluidic_port"] == 1  # other keys untouched


def test_split_into_steps_groups_contiguous_fluidics_rows_by_round():
    steps = split_into_steps(_protocol())
    assert [(s.kind, s.round) for s in steps] == [
        ("fluidics", "setup"),
        ("fluidics", "R01"),
        ("imaging", "R01"),
        ("fluidics", "R01"),
        ("fluidics", "final"),
    ]
    assert steps[1].row_indices == [1, 2] and steps[2].row_index == 3 and steps[3].row_indices == [4]
    assert [s.index for s in steps] == [0, 1, 2, 3, 4]


def test_split_into_steps_skips_excluded_rows():
    p = _protocol()
    p.sequences[3]["include"] = False
    p.sequences[2]["include"] = False
    steps = split_into_steps(p)
    assert [(s.kind, s.round) for s in steps] == [("fluidics", "setup"), ("fluidics", "R01"), ("fluidics", "final")]
    assert steps[1].row_indices == [1, 4]


def test_round_blocks_group_contiguous_rows_by_round_including_imaging():
    # unlike split_into_steps, a round block keeps the imaging row inside its round (index 3)
    blocks = round_blocks(_protocol())
    assert blocks == [("setup", [0]), ("R01", [1, 2, 3, 4]), ("final", [5])]


def test_round_blocks_split_when_the_same_label_is_not_contiguous():
    p = ProtocolFile(
        sequences=[
            {"type": "flow_reagent", "round": "R01"},
            {"type": "flow_reagent", "round": None},
            {"type": "flow_reagent", "round": "R01"},
        ]
    )
    assert round_blocks(p) == [("R01", [0]), (None, [1]), ("R01", [2])]


def test_round_trip_as_a_plain_sequence_file(tmp_path):
    p = _protocol()
    path = tmp_path / "demo.yaml"
    save_protocol(p, str(path))
    raw = yaml.safe_load(path.read_text())
    assert list(raw) == ["version", "name", "imaging", "sequences"]
    assert list(raw["sequences"][0])[0] == "type"
    again = load_protocol(str(path))
    assert again == p
    # a standalone sequence file (no header) loads too
    (tmp_path / "plain.yaml").write_text(yaml.safe_dump({"sequences": p.sequences[:2]}))
    plain = load_protocol(str(tmp_path / "plain.yaml"))
    assert plain.name is None and len(plain.sequences) == 2 and plain.imaging.settings == {}


def test_folder_problems():
    p = _protocol()
    assert folder_problems(p) == []
    # a second R01 imaging with the same folder_name collides (both derive R01_image)
    p.sequences.append({"type": "imaging", "round": "R01", "name": "image", "folder": "image"})
    p.sequences.append({"type": "imaging", "round": "R03", "name": "image", "folder": "bad/name"})
    p.sequences.append({"type": "imaging", "round": "R04", "name": "image"})
    problems = folder_problems(p)
    assert any("collides" in m for m in problems)
    assert any("bad/name" in m for m in problems)
    assert any("no folder" in m for m in problems)


def test_imaging_folder_is_round_prefixed():
    assert imaging_folder("R02", "image") == "R02_image"
    assert imaging_folder(None, "scan") == "scan"  # no round -> just the name


def test_expand_rounds_copies_a_round_with_new_labels_ports_and_folders():
    p = _protocol()
    out = expand_rounds(p, "R01", count=2, label_pattern="R{n:02d}", start=2, port_row_name="probe", ports=[2, 3])
    rounds = [r.get("round") for r in out.sequences]
    assert rounds.count("R02") == 4 and rounds.count("R03") == 4
    r02 = [r for r in out.sequences if r.get("round") == "R02"]
    assert [r["name"] for r in r02] == ["probe", "wash", "image", "cleave"]
    assert r02[0]["fluidic_port"] == 2
    assert r02[2]["folder"] == "image"  # base unchanged
    assert imaging_folder(r02[2]["round"], r02[2]["folder"]) == "R02_image"  # derived output
    assert [r for r in out.sequences if r.get("round") == "R03"][0]["fluidic_port"] == 3
    assert [r.get("round") for r in out.sequences[5:13]] == ["R02"] * 4 + ["R03"] * 4  # right after R01, in order
    assert out.sequences[-1]["round"] == "final"  # the trailing clean-up group stays last
    assert len(p.sequences) == 6  # the input is untouched
    with pytest.raises(ValueError):
        expand_rounds(p, "R01", count=3, port_row_name="probe", ports=[2])


def test_parse_port_list():
    assert parse_port_list("2-4,7,9-10") == [2, 3, 4, 7, 9, 10]
    with pytest.raises(ValueError):
        parse_port_list("a-b")


def test_expand_rounds_keeps_the_folder_base_and_derives_per_round():
    p = _protocol()  # R01's imaging folder_name is the base "image"
    out = expand_rounds(p, "R01", count=2, label_pattern="R{n:02d}", start=2)
    added = [r for r in out.sequences if r["type"] == "imaging" and r.get("round") in ("R02", "R03")]
    assert [r["folder"] for r in added] == ["image", "image"]  # the base is unchanged across rounds
    assert [imaging_folder(r["round"], r["folder"]) for r in added] == ["R02_image", "R03_image"]  # derived, unique


def test_settings_block_keeps_z_stack_order_through_to_the_acquisition_data():
    from control.core.acquisition_settings import acquisition_data_from_blocks

    block = SettingsBlock.model_validate({**SETTINGS, "z_stack": {**SETTINGS["z_stack"], "order": "z first"}})
    assert block.z_stack.order == "Z FIRST"
    assert acquisition_data_from_blocks(block.model_dump(), COORDS).z_stack_order == "Z FIRST"


def test_settings_block_without_order_is_channel_first():
    assert SettingsBlock.model_validate(SETTINGS).z_stack.order == "CHANNEL FIRST"


def test_settings_block_rejects_an_unknown_z_stack_order_at_load():
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="z_stack.order"):
        SettingsBlock.model_validate({**SETTINGS, "z_stack": {"order": "TIME FIRST"}})


def test_settings_block_keeps_a_piezo_range_through_to_the_acquisition_data():
    from control.core.acquisition_settings import acquisition_data_from_blocks

    z_stack = {**SETTINGS["z_stack"], "use_piezo": True, "z_range_mm": [1.0, 1.0], "piezo_z_range_um": [20.0, 26.0]}
    block = SettingsBlock.model_validate({**SETTINGS, "z_stack": z_stack})
    assert acquisition_data_from_blocks(block.model_dump(), COORDS).piezo_z_range_um == (20.0, 26.0)


def test_settings_block_from_an_acquisition_file_keeps_its_piezo_range():
    from control.acquisition_yaml_loader import AcquisitionYAMLData
    from control.core.fluidics_protocol.resolve import settings_block_from_acquisition

    data = AcquisitionYAMLData(
        widget_type="wellplate", use_piezo=True, z_range_mm=(1.0, 1.0), piezo_z_range_um=(20.0, 26.0)
    )
    assert settings_block_from_acquisition(data, "acquisition.yaml").z_stack.piezo_z_range_um == [20.0, 26.0]


def test_settings_block_carries_laser_af_per_stack_to_the_acquisition_data():
    from control.core.acquisition_settings import acquisition_data_from_blocks

    block = SettingsBlock.model_validate(
        {
            **SETTINGS,
            "z_stack": {**SETTINGS["z_stack"], "order": "Z FIRST"},
            "autofocus": {"laser_af": True, "laser_af_per_stack": True},
        }
    )
    assert block.autofocus.laser_af_per_stack is True
    assert acquisition_data_from_blocks(block.model_dump(), COORDS).laser_af_per_stack is True


def test_settings_block_laser_af_per_stack_defaults_off():
    assert SettingsBlock.model_validate(SETTINGS).autofocus.laser_af_per_stack is False


@pytest.mark.parametrize(
    "autofocus, z_stack",
    [
        ({"laser_af": False, "laser_af_per_stack": True}, {"order": "Z FIRST"}),  # no laser AF
        ({"laser_af": True, "laser_af_per_stack": True}, {"order": "CHANNEL FIRST"}),  # not Z First
    ],
)
def test_settings_block_rejects_laser_af_per_stack_without_its_prerequisites(autofocus, z_stack):
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="laser_af_per_stack"):
        SettingsBlock.model_validate(
            {**SETTINGS, "autofocus": autofocus, "z_stack": {**SETTINGS["z_stack"], **z_stack}}
        )


def test_resolve_carries_laser_af_per_stack_into_the_settings_block():
    from control.acquisition_yaml_loader import parse_acquisition_dict
    from control.core.fluidics_protocol.resolve import settings_block_from_acquisition

    data = parse_acquisition_dict(
        {"z_stack": {"nz": 3, "order": "Z FIRST"}, "autofocus": {"laser_af": True, "laser_af_per_stack": True}}
    )
    assert settings_block_from_acquisition(data, "acquisition.yaml").autofocus.laser_af_per_stack is True


# ---- z_stack.offset_um: the whole stack of an imaging step taken at a distance from the focus ----


def test_z_stack_offset_defaults_to_zero_and_reaches_the_acquisition_data():
    from control.core.acquisition_settings import acquisition_data_from_blocks

    plain = SettingsBlock.model_validate(SETTINGS)
    assert plain.z_stack.offset_um == 0.0
    assert acquisition_data_from_blocks(plain.model_dump(), COORDS).z_offset_um == 0.0

    block = SettingsBlock.model_validate({**SETTINGS, "z_stack": {**SETTINGS["z_stack"], "offset_um": -3.0}})
    assert block.z_stack.offset_um == -3.0
    assert acquisition_data_from_blocks(block.model_dump(), COORDS).z_offset_um == -3.0
    # ... and a settings block read from a saved acquisition keeps it
    from control.core.fluidics_protocol.resolve import settings_block_from_acquisition

    data = acquisition_data_from_blocks(block.model_dump(), COORDS)
    assert settings_block_from_acquisition(data, "acquisition.yaml").z_stack.offset_um == -3.0


@pytest.mark.parametrize(
    "z_stack, autofocus, words",
    [
        ({"offset_um": 25.5}, {}, "between -25 and 25"),
        ({"offset_um": -26}, {}, "between -25 and 25"),
        ({"offset_um": float("nan")}, {}, "a number"),
        ({"offset_um": "low"}, {}, "a number"),
        ({"offset_um": -3.0, "use_piezo": True, "piezo_z_range_um": [20.0, 26.0]}, {}, "piezo_z_range_um"),
        ({"offset_um": -3.0, "order": "Z FIRST"}, {"laser_af": True, "laser_af_per_stack": True}, "laser_af_per_stack"),
    ],
)
def test_z_stack_offset_refusals_say_why(z_stack, autofocus, words):
    with pytest.raises(ValueError) as e:
        SettingsBlock.model_validate(
            {**SETTINGS, "z_stack": {**SETTINGS["z_stack"], **z_stack}, "autofocus": autofocus}
        )
    assert "offset_um" in str(e.value) and words in str(e.value)


def test_z_stack_offset_of_zero_is_allowed_with_a_piezo_range_and_with_af_per_stack():
    SettingsBlock.model_validate(
        {
            **SETTINGS,
            "z_stack": {
                **SETTINGS["z_stack"],
                "offset_um": 0,
                "order": "Z FIRST",
                "use_piezo": True,
                "piezo_z_range_um": [20.0, 26.0],
            },
            "autofocus": {"laser_af": True, "laser_af_per_stack": True},
        }
    )
