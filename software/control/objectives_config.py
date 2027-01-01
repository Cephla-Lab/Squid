"""Per-machine list of the mounted objectives: machine_configs/objectives.yaml.

Leaf module. It imports only pydantic, yaml, the standard library,
control.objective_changer_constants and control.atomic_file: control._def loads it while it is
still initializing, and control/models/__init__.py (like most of control.*) imports _def.
"""

import ast
import logging
import math
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Dict, List, Literal, Optional, Set, Tuple, get_args

import yaml
from pydantic import BaseModel, ConfigDict, ValidationError, field_validator

from control.atomic_file import NotDurableError, write_atomically
from control.objective_changer_constants import NIMOTION_TURRET_SLOTS, XERYON_SLOTS

_log = logging.getLogger(__name__)  # the stdlib logger: this leaf module cannot import squid.logging

# Read at call time, so tests can point it elsewhere before control._def is imported.
OBJECTIVES_YAML_PATH = Path(__file__).resolve().parent.parent / "machine_configs" / "objectives.yaml"

_HEADER = (
    "# The objectives mounted on this microscope, written by Settings > Advanced > Objectives...\n"
    "# Hand edits are checked at startup: if this file is invalid, the software stops and names the problem.\n"
)

_RESERVED_NAMES = {"general", ".", ".."}
# Names become channel_configs/<name>.yaml file stems: reject characters that are illegal in a
# Windows file name (":" also makes an NTFS alternate data stream) and Windows' reserved device
# names, so a config authored on macOS/Linux still produces valid file names on a Windows bench PC.
_WINDOWS_ILLEGAL_NAME_CHARS = '<>:"|?*'
_WINDOWS_RESERVED_DEVICE_NAMES = (
    {"CON", "PRN", "AUX", "NUL"} | {f"COM{d}" for d in range(1, 10)} | {f"LPT{d}" for d in range(1, 10)}
)


class ObjectivesConfigError(Exception):
    def __init__(self, path, field: str, reason: str):
        self.path = Path(path) if path is not None else None
        self.field = field
        self.reason = reason
        super().__init__(
            f"{path}: {field}: {reason}. Fix or delete this file; without it the objective list "
            f"comes from objectives.csv and the machine .ini, as before."
        )


# What is between the objective and the sample. Chosen by name: nobody types a refractive index.
Immersion = Literal["air", "water", "silicone oil", "oil"]
IMMERSIONS: Tuple[str, ...] = get_args(Immersion)


def guess_immersion(na: float) -> str:
    """The medium of an objective whose medium was not entered. A silicone oil objective is taken for water or oil."""
    if na <= 1.0:
        return "air"
    return "water" if na <= 1.3 else "oil"


class ChangerKind(str, Enum):
    NIMOTION_TURRET = "nimotion_turret"
    XERYON = "xeryon"
    NONE = "none"


SLOT_COUNTS = {
    ChangerKind.NIMOTION_TURRET: NIMOTION_TURRET_SLOTS,
    ChangerKind.XERYON: XERYON_SLOTS,
    ChangerKind.NONE: 0,
}


class ChangerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: ChangerKind


class ObjectiveEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    magnification: float
    na: float
    tube_lens_f_mm: float
    slot: Optional[int] = None
    model: str = ""
    serial: str = ""
    immersion: Optional[Immersion] = None  # None: not entered (see guess_immersion)

    @field_validator("model", "serial", mode="before")
    @classmethod
    def _number_as_text(cls, value):
        # Free text: a number here (a dict built in code, or a hand edit the file loader could
        # not restore) becomes its text. The file loader puts back the file's own spelling first
        # (`0123` stays "0123"); a bool (YAML `yes`) is still refused as a string.
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return str(value)
        return value


class ObjectivesConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = 1
    changer: ChangerConfig
    objectives: List[ObjectiveEntry]


def changer_kind_for_flags(use_xeryon: bool, use_turret: bool) -> ChangerKind:
    if use_turret:
        return ChangerKind.NIMOTION_TURRET
    if use_xeryon:
        return ChangerKind.XERYON
    return ChangerKind.NONE


def parse_objectives_config(data, path=None) -> ObjectivesConfig:
    try:
        return ObjectivesConfig.model_validate(data)
    except ValidationError as e:
        first = e.errors()[0]
        field = ".".join(str(part) for part in first["loc"]) or "(file)"
        raise ObjectivesConfigError(path, field, first["msg"]) from e


def validate_objectives_config(config: ObjectivesConfig, *, use_xeryon: bool, use_turret: bool, path=None) -> None:
    def fail(field, reason):
        raise ObjectivesConfigError(path, field, reason)

    if config.version != 1:
        fail("version", f"is {config.version}, but only version 1 is supported")
    if not config.objectives:
        fail("objectives", "at least one objective is required")
    expected = changer_kind_for_flags(use_xeryon, use_turret)
    if config.changer.kind is not expected:
        fail(
            "changer.kind",
            f"is {config.changer.kind.value}, but the machine .ini selects {expected.value} "
            f"(USE_OBJECTIVE_TURRET / USE_XERYON)",
        )
    n_slots = SLOT_COUNTS[config.changer.kind]
    names: Dict[str, str] = {}
    slots: Dict[int, str] = {}
    for i, obj in enumerate(config.objectives):
        where = f"objectives[{i}]"
        name = obj.name
        if not name or name != name.strip():
            fail(f"{where}.name", "must be non-empty, with no leading or trailing spaces")
        if "/" in name or "\\" in name or name.lower() in _RESERVED_NAMES:
            fail(f"{where}.name", f"'{name}' is reserved or contains a path separator (names become file names)")
        for ch in name:
            if ch in _WINDOWS_ILLEGAL_NAME_CHARS:
                fail(f"{where}.name", f"'{name}' contains '{ch}', which is invalid in a Windows file name")
            if ord(ch) < 32:
                fail(f"{where}.name", f"'{name}' contains a control character, which is invalid in a file name")
        if name.split(".")[0].strip().upper() in _WINDOWS_RESERVED_DEVICE_NAMES:
            fail(f"{where}.name", f"'{name}' is a reserved Windows device name and cannot be used as a file name")
        if name.lower() in names:
            fail(
                f"{where}.name", f"'{name}' duplicates '{names[name.lower()]}' (names are compared case-insensitively)"
            )
        names[name.lower()] = name
        if not (math.isfinite(obj.magnification) and obj.magnification > 0):
            fail(f"{where}.magnification", "must be greater than 0")
        if not (math.isfinite(obj.na) and 0 < obj.na <= 1.5):
            fail(f"{where}.na", "must be greater than 0 and at most 1.5")
        if not (math.isfinite(obj.tube_lens_f_mm) and obj.tube_lens_f_mm > 0):
            fail(f"{where}.tube_lens_f_mm", "must be greater than 0")
        if n_slots == 0:
            if obj.slot is not None:
                fail(f"{where}.slot", "must be empty when changer.kind is none")
            continue
        if obj.slot is None:
            fail(f"{where}.slot", f"is required on a {config.changer.kind.value}")
        if not 1 <= obj.slot <= n_slots:
            fail(f"{where}.slot", f"must be 1..{n_slots}")
        if obj.slot in slots:
            fail(
                f"{where}.slot",
                f"slot {obj.slot} is already used by '{slots[obj.slot]}' (one mounted objective per slot)",
            )
        slots[obj.slot] = name


def load_objectives_config(path=None) -> Optional[ObjectivesConfig]:
    path = Path(path) if path is not None else OBJECTIVES_YAML_PATH
    if not path.exists():
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise ObjectivesConfigError(path, "(file)", f"cannot be read: {e}") from e
    return _parse_objectives_text(text, path)


class _TextLoader(yaml.SafeLoader):
    """SafeLoader that leaves plain numeric scalars as text: `0123` loads as "0123", not 83."""


_NUMERIC_TAGS = {"tag:yaml.org,2002:int", "tag:yaml.org,2002:float"}
_TextLoader.yaml_implicit_resolvers = {
    first: [(tag, regexp) for tag, regexp in resolvers if tag not in _NUMERIC_TAGS]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
_FREE_TEXT_FIELDS = ("model", "serial")


def _restore_free_text(data, as_text) -> None:
    """A hand edit can leave `serial: 0123` or `model: 0x1F` unquoted, which YAML 1.1 reads as
    83 and 31. For the two free-text fields, put the file's own spelling back from a second load
    that never resolves numbers. Everything else stays as safe_load read it (a bool, YAML `yes`,
    resolves the same way in both loads and is refused by the model)."""
    if not isinstance(data, dict) or not isinstance(as_text, dict):
        return
    entries, texts = data.get("objectives"), as_text.get("objectives")
    if not isinstance(entries, list) or not isinstance(texts, list):
        return
    for entry, entry_text in zip(entries, texts):
        if not isinstance(entry, dict) or not isinstance(entry_text, dict):
            continue
        for field in _FREE_TEXT_FIELDS:
            value, spelling = entry.get(field), entry_text.get(field)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and isinstance(spelling, str):
                entry[field] = spelling


def _parse_objectives_text(text: str, path: Path) -> ObjectivesConfig:
    try:
        data = yaml.safe_load(text)
        _restore_free_text(data, yaml.load(text, Loader=_TextLoader))
    except yaml.YAMLError as e:
        raise ObjectivesConfigError(path, "(file)", f"is not valid YAML: {e}") from e
    if data is None:
        raise ObjectivesConfigError(path, "(file)", "is empty")
    return parse_objectives_config(data, path)


def backup_path(path: Path) -> Path:
    """Where save_objectives_config keeps the last good version of `path` (objectives.yaml.bak)."""
    return path.with_name(path.name + ".bak")


def _last_good_bytes(path: Path) -> Optional[bytes]:
    """The bytes of `path` when it holds a valid objective list, else None (missing, unreadable or
    damaged). Validated against its own changer kind: this module cannot read the machine .ini."""
    try:
        data = path.read_bytes()
        config = _parse_objectives_text(data.decode("utf-8"), path)
        kind = config.changer.kind
        validate_objectives_config(
            config,
            use_xeryon=kind is ChangerKind.XERYON,
            use_turret=kind is ChangerKind.NIMOTION_TURRET,
            path=path,
        )
    except (OSError, UnicodeDecodeError, ObjectivesConfigError):
        return None
    return data


def save_objectives_config(config: ObjectivesConfig, path=None) -> None:
    """Write machine_configs/objectives.yaml, with a header comment, through write_atomically: a
    reader never sees a partial file, a power cut leaves the old or the new file (never an empty
    one), and a failed write leaves the previous file untouched.

    Raises NotDurableError when objectives.yaml already holds the new list but its directory sync
    failed; any other error means objectives.yaml was not changed.

    Before replacing a previous file that is itself valid, keeps it as objectives.yaml.bak, which
    startup names when it refuses a damaged file. A damaged previous file is not kept, so it never
    overwrites the last good copy."""
    path = Path(path) if path is not None else OBJECTIVES_YAML_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    previous = _last_good_bytes(path)
    if previous is not None:
        try:
            write_atomically(backup_path(path), previous)
        except NotDurableError as e:
            # The backup is in place; only its survival of a power cut is unconfirmed. Go on, so a
            # NotDurableError from this function always concerns objectives.yaml itself.
            _log.warning(f"kept the last good objective list, but could not confirm it on disk: {e}")
    data = config.model_dump(mode="json")
    for entry in data["objectives"]:
        if entry["immersion"] is None:
            del entry["immersion"]  # a Squid from before this field refuses a list that has it
    text = _HEADER + yaml.safe_dump(data, sort_keys=False)
    write_atomically(path, text.encode("utf-8"))


def restore_hint(path: Path) -> str:
    """The sentence startup appends to its error for a damaged `path` when a last good copy exists."""
    backup = backup_path(path)
    if not backup.exists():
        return ""
    return f" The last good version is {backup}: to restore it, rename it to {path.name}, replacing this file."


def to_objectives_dict(config: ObjectivesConfig) -> Dict[str, Dict[str, float]]:
    return {
        o.name: {"magnification": o.magnification, "NA": o.na, "tube_lens_f_mm": o.tube_lens_f_mm}
        for o in config.objectives
    }


def to_turret_positions(config: ObjectivesConfig) -> Dict[str, int]:
    return {o.name: o.slot for o in config.objectives}


def to_xeryon_lists(config: ObjectivesConfig) -> Tuple[List[str], List[str]]:
    return (
        [o.name for o in config.objectives if o.slot == 1],
        [o.name for o in config.objectives if o.slot == 2],
    )


def serial_matches(recorded: str, current: str) -> bool:
    """Spec A §4.5, used by B and C: a serial counts only when one was recorded at calibration."""
    return recorded == "" or recorded == current


def _as_name_list(value) -> List[str]:
    """An ini-derived list of objective names; the shipped Xeryon ini gives a Python-literal string."""
    if isinstance(value, str):
        try:
            value = ast.literal_eval(value)
        except (ValueError, SyntaxError):
            return []
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value]
    return []


def _as_slot_map(value) -> Dict[str, int]:
    """An ini-derived objective -> slot map; tolerates a Python-literal string like _as_name_list."""
    if isinstance(value, str):
        try:
            value = ast.literal_eval(value)
        except (ValueError, SyntaxError):
            return {}
    if isinstance(value, dict):
        return {str(k): int(v) for k, v in value.items()}
    return {}


@dataclass
class EditorRow:
    """One row of the Objectives editor. Optics are None while blank; copy_from names the
    mounted objective whose channel settings a newly added row copies (None for existing rows)."""

    name: str
    magnification: Optional[float]
    na: Optional[float]
    tube_lens_f_mm: Optional[float]
    slot: Optional[int]
    model: str = ""
    serial: str = ""
    copy_from: Optional[str] = None
    immersion: Optional[str] = None


def catalog_immersion(name, catalog, immersions) -> Optional[str]:
    """The medium that an objective taken from the catalog brings into the list: the catalog's where the guess from
    its NA is another one, else None. A list whose media can all be guessed stays readable by an older Squid."""
    medium = immersions.get(name)
    return None if medium == guess_immersion(catalog[name]["NA"]) else medium


def _row_from_catalog(name, slot, catalog, immersions) -> EditorRow:
    optics = catalog.get(name)
    if optics is None:
        return EditorRow(name, None, None, None, slot)
    return EditorRow(
        name,
        optics["magnification"],
        optics["NA"],
        optics["tube_lens_f_mm"],
        slot,
        immersion=catalog_immersion(name, catalog, immersions),
    )


def seed_rows(kind, *, catalog, turret_positions, xeryon_pos_1, xeryon_pos_2, immersions=None) -> List[EditorRow]:
    """First-open rows when no objectives.yaml exists (spec A §5)."""
    turret_positions = _as_slot_map(turret_positions)
    xeryon_pos_1 = _as_name_list(xeryon_pos_1)
    xeryon_pos_2 = _as_name_list(xeryon_pos_2)

    if kind is ChangerKind.NIMOTION_TURRET:
        pairs = sorted(turret_positions.items(), key=lambda item: item[1])
    elif kind is ChangerKind.XERYON:
        pairs = [(name, 1) for name in xeryon_pos_1] + [(name, 2) for name in xeryon_pos_2]
    else:
        pairs = [(name, None) for name in catalog]
    return [_row_from_catalog(name, slot, catalog, immersions or {}) for name, slot in pairs]


def config_to_rows(config: ObjectivesConfig) -> List[EditorRow]:
    return [
        EditorRow(o.name, o.magnification, o.na, o.tube_lens_f_mm, o.slot, o.model, o.serial, immersion=o.immersion)
        for o in config.objectives
    ]


def rows_to_config(kind: ChangerKind, rows: List[EditorRow]) -> ObjectivesConfig:
    return parse_objectives_config(
        {
            "version": 1,
            "changer": {"kind": kind.value},
            "objectives": [
                {
                    "name": r.name,
                    "magnification": r.magnification,
                    "na": r.na,
                    "tube_lens_f_mm": r.tube_lens_f_mm,
                    "slot": r.slot,
                    "model": r.model,
                    "serial": r.serial,
                    "immersion": r.immersion,
                }
                for r in rows
            ],
        }
    )


def slot_conflicts(rows: List[EditorRow]) -> Set[int]:
    """Indexes of rows whose slot another row also uses."""
    by_slot: Dict[int, List[int]] = {}
    for i, row in enumerate(rows):
        if row.slot is not None:
            by_slot.setdefault(row.slot, []).append(i)
    return {i for indexes in by_slot.values() if len(indexes) > 1 for i in indexes}


def nearest_by_magnification(magnification: Optional[float], rows: List[EditorRow]) -> Optional[str]:
    """The row with optics closest in magnification (the lowest one when magnification is None)."""
    candidates = [r for r in rows if r.magnification is not None]
    if not candidates:
        return None
    if magnification is None:
        return min(candidates, key=lambda r: r.magnification).name
    return min(candidates, key=lambda r: abs(r.magnification - magnification)).name
