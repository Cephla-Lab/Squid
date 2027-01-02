"""The immersion medium of an objective: in objectives.yaml, in the shipped objectives.csv, and guessed from the NA.

Nothing on a real system reads it yet. So an objective list without it is written, and runs, as before.
"""

import pytest
import yaml

import control._def
import control.objectives_config as oc
from control.objectives_config import ObjectivesConfigError
from tests.control.objectives_startup_harness import run_def

ENTRY = {"name": "60x", "magnification": 60.0, "na": 1.3, "tube_lens_f_mm": 180.0, "slot": None}
OPTICS = {"magnification", "NA", "tube_lens_f_mm"}


def _config(**entry):
    return oc.parse_objectives_config(
        {"version": 1, "changer": {"kind": "none"}, "objectives": [{**ENTRY, "model": "", "serial": "", **entry}]}
    )


@pytest.mark.parametrize(
    "na, medium",
    [(0.1, "air"), (1.0, "air"), (1.05, "water"), (1.2, "water"), (1.3, "water"), (1.31, "oil"), (1.49, "oil")],
)
def test_the_guess_from_the_na(na, medium):
    assert oc.guess_immersion(na) == medium


def test_a_list_without_a_medium_is_written_as_before(tmp_path):
    """Byte for byte. An older Squid refuses a field it does not know, so the field is there only when it was entered."""
    path = tmp_path / "objectives.yaml"
    oc.save_objectives_config(_config(), path)
    before = {"version": 1, "changer": {"kind": "none"}, "objectives": [{**ENTRY, "model": "", "serial": ""}]}
    assert path.read_text() == oc._HEADER + yaml.safe_dump(before, sort_keys=False)


def test_an_entered_medium_is_there_after_saving(tmp_path):
    path = tmp_path / "objectives.yaml"
    oc.save_objectives_config(_config(immersion="silicone oil"), path)
    assert oc.load_objectives_config(path).objectives[0].immersion == "silicone oil"


def test_an_unknown_medium_is_refused_by_name():
    with pytest.raises(ObjectivesConfigError) as e:
        _config(immersion="honey")
    assert e.value.field == "objectives.0.immersion"


def test_the_objective_dictionary_keeps_its_three_numbers():
    """It is written whole into the acquisition parameters of every run: one more entry would change a run's output."""
    assert set(oc.to_objectives_dict(_config(immersion="oil"))["60x"]) == OPTICS
    assert all(set(optics) == OPTICS for optics in control._def.OBJECTIVES.values())


class TestGetImmersion:
    def _with(self, monkeypatch, *, config=None, shipped=None):
        monkeypatch.setattr(
            control._def, "OBJECTIVES", {"60x": {"magnification": 60, "NA": 1.3, "tube_lens_f_mm": 180}}
        )
        monkeypatch.setattr(control._def, "OBJECTIVES_CONFIG", config)
        monkeypatch.setattr(control._def, "CATALOG_IMMERSIONS", shipped or {})

    def test_entered_in_the_machines_list(self, monkeypatch):
        self._with(monkeypatch, config=_config(immersion="silicone oil"), shipped={"60x": "oil"})
        assert control._def.get_immersion("60x") == "silicone oil"

    def test_blank_in_the_machines_list_is_a_guess(self, monkeypatch):
        """Not the shipped list's medium: the machine's 60x can be another objective than the shipped one."""
        self._with(monkeypatch, config=_config(), shipped={"60x": "oil"})
        assert control._def.get_immersion("60x") == "water"

    def test_from_the_shipped_list_without_a_machines_list(self, monkeypatch):
        self._with(monkeypatch, shipped={"60x": "oil"})
        assert control._def.get_immersion("60x") == "oil"

    def test_a_guess_when_neither_says(self, monkeypatch):
        self._with(monkeypatch)
        assert control._def.get_immersion("60x") == "water"

    def test_an_objective_that_is_not_there(self, monkeypatch):
        self._with(monkeypatch)
        with pytest.raises(KeyError):
            control._def.get_immersion("7x")


def _csv(tmp_path, *lines):
    path = tmp_path / "objectives.csv"
    path.write_text("\n".join(lines) + "\n")
    return str(path)


class TestShippedList:
    def test_every_shipped_objective_has_a_medium(self):
        shipped = control._def.read_objective_immersions_csv("objective_and_sample_formats/objectives.csv")
        assert shipped == {name: "water" if name == "60x" else "air" for name in control._def.OBJECTIVES}

    def test_a_list_from_before_the_column(self, tmp_path):
        path = _csv(tmp_path, "name,magnification,NA,tube_lens_f_mm", "60x,60,1.2,180")
        assert control._def.read_objective_immersions_csv(path) == {}

    def test_a_blank_and_an_unknown_medium_are_left_to_the_guess(self, tmp_path):
        """Squid starts all the same: nothing that a microscope does depends on it."""
        path = _csv(tmp_path, "name,magnification,NA,tube_lens_f_mm,immersion", "a,60,1.2,180,", "b,60,1.2,180,honey")
        assert control._def.read_objective_immersions_csv(path) == {}

    def test_the_last_row_of_a_name_counts_as_for_the_three_numbers(self, tmp_path):
        path = _csv(tmp_path, "name,magnification,NA,tube_lens_f_mm,immersion", "a,60,1.4,180,oil", "a,60,1.2,180,")
        assert control._def.read_objective_immersions_csv(path) == {}

    def test_the_last_row_of_a_name_counts_also_when_its_medium_is_unknown(self, tmp_path):
        path = _csv(
            tmp_path, "name,magnification,NA,tube_lens_f_mm,immersion", "a,60,1.4,180,oil", "a,60,1.2,180,honey"
        )
        assert control._def.read_objective_immersions_csv(path) == {}

    def test_the_column_leaves_the_three_numbers_as_they_are(self, tmp_path):
        path = _csv(tmp_path, "name,magnification,NA,tube_lens_f_mm,immersion", "60x,60,1.2,180,water")
        assert control._def.read_objectives_csv(path) == {
            "60x": {"magnification": 60.0, "NA": 1.2, "tube_lens_f_mm": 180.0}
        }


def test_startup_with_a_medium_in_the_machines_list(tmp_path):
    entry = "{name: 60x, magnification: 60, na: 1.3, tube_lens_f_mm: 180, immersion: silicone oil}"
    run = run_def(tmp_path, objectives_yaml=f"version: 1\nchanger: {{kind: none}}\nobjectives:\n  - {entry}\n")
    assert run.returncode == 0, run.output
    assert run.report["objectives"] == {"60x": {"magnification": 60.0, "NA": 1.3, "tube_lens_f_mm": 180.0}}
