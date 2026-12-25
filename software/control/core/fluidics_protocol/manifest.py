"""Run folder layout and the manifest on disk (the runner is the only writer).

{run_name}_{YYYY-MM-DD_HH-MM-SS}/      the only timestamp anywhere
|-- protocol.yaml                      exactly what ran (blocks inlined)
|-- run_manifest.json                  status, cursor, attempts - atomic rewrite at every transition
|-- run.log                            protocol + fluidics log for the run
`-- R01_image/ ...                     one Squid experiment folder per imaging attempt (never renamed)
"""

import hashlib
import json
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Tuple, Union

import squid.logging
from control.models.fluidics_run import RunManifest

_log = squid.logging.get_logger(__name__)

MANIFEST_NAME = "run_manifest.json"
PROTOCOL_COPY_NAME = "protocol.yaml"
RUN_LOG_NAME = "run.log"
ABORTED_MARKER = "aborted.json"
STEP_INFO_NAME = "protocol_step.json"

PathLike = Union[str, os.PathLike]


_RUN_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def run_folder_name(run_name: str, when: datetime) -> str:
    safe = run_name.strip().replace(" ", "_")
    if not _RUN_NAME_RE.match(safe):
        raise ValueError(f"Run name '{run_name}' must be a plain name (letters, digits, spaces, . _ -)")
    return f"{safe}_{when:%Y-%m-%d_%H-%M-%S}"


def create_run_dir(base_dir: PathLike, run_name: str, when: Optional[datetime] = None) -> Path:
    run_dir = Path(base_dir) / run_folder_name(run_name, when or datetime.now())
    if run_dir.exists():
        raise FileExistsError(str(run_dir))
    run_dir.mkdir(parents=True)
    return run_dir


def atomic_write_json(path: PathLike, data: dict) -> None:
    """tmp file in the same directory + fsync + os.replace (the squid.acquisition_state pattern)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".manifest-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, sort_keys=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_manifest(run_dir: PathLike, manifest: RunManifest) -> Path:
    path = Path(run_dir) / MANIFEST_NAME
    atomic_write_json(path, manifest.model_dump(mode="json"))
    return path


def close_run_past_last_step(manifest: RunManifest) -> None:
    """Write the end of a run whose process stopped after its last step and before the end was written.

    Nothing is run for it. The end is dated at the record's last write, which is when the last step was passed.
    An OSError means the end is not on disk: the run is still unfinished, and is offered again."""
    if manifest.is_terminal or not manifest.passed_last_step:
        raise ValueError(f"Run '{manifest.run_name}' is not a run that stopped after its last step")
    closed = manifest.model_copy(update={"status": "finished", "ended_at": manifest.heartbeat_at})
    write_manifest(manifest.run_dir, closed)


def read_manifest(run_dir: PathLike) -> RunManifest:
    with open(Path(run_dir) / MANIFEST_NAME, "r", encoding="utf-8") as f:
        return RunManifest.model_validate_json(f.read())


def write_aborted_marker(folder: PathLike, info: dict) -> None:
    atomic_write_json(Path(folder) / ABORTED_MARKER, info)


def write_step_info(folder: PathLike, info: dict) -> None:
    atomic_write_json(Path(folder) / STEP_INFO_NAME, info)


def sha256_of_file(path: PathLike) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            digest.update(chunk)
    return digest.hexdigest()


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def folder_identity(folder: PathLike) -> Optional[Tuple[int, int]]:
    """Which folder on the disk a path leads to now, or None when it leads to none.

    Two paths lead to one folder when this is equal for both. A path that leads to another folder later, because
    a link on the way was pointed elsewhere or the folder was replaced, gives another answer."""
    try:
        found = os.stat(folder)
    except (OSError, ValueError):  # nothing there; or what was given is no path (a damaged record)
        return None
    return (found.st_dev, found.st_ino)


def _is_this_folder(recorded: str, folder: Path) -> bool:
    try:
        return os.path.samefile(recorded, folder)
    except (OSError, ValueError):  # the recorded folder is not there; or what is recorded is no path
        return False


def unfinished_run_in(folder: PathLike) -> Optional[RunManifest]:
    """The record of the run in `folder` when that run can be offered for recovery, else None.

    It can be offered when its record can be read, is not terminal, was written by a process that is gone, and
    names this folder. A run folder that was copied or moved still names the folder it was written in, and
    everything done for a run is done in the folder its record names: such a record is about another folder."""
    folder = Path(folder)
    try:
        if not (folder / MANIFEST_NAME).is_file():
            return None
        manifest = read_manifest(folder)
    except Exception:  # a folder that cannot be looked into, a record that cannot be read
        return None
    if manifest.is_terminal or pid_alive(manifest.pid):
        return None
    if not _is_this_folder(manifest.run_dir, folder):
        _log.warning(f"The run record in {folder} names another folder ({manifest.run_dir}): it is not offered")
        return None
    return manifest


def find_unfinished_runs(base_dir: PathLike) -> List[RunManifest]:
    """The runs under base_dir that can be offered for recovery (unfinished_run_in), newest first."""
    base = Path(base_dir)
    if not base.is_dir():
        return []
    found = [manifest for manifest in map(unfinished_run_in, base.iterdir()) if manifest is not None]
    return sorted(found, key=lambda man: man.started_at, reverse=True)


def reagent_totals(manifest) -> "tuple[dict[int, float], dict[int, float]]":
    """Per-port reagent use: (whole-run totals, the most recent reagent-using attempt)."""
    totals: dict = {}
    last_step: dict = {}
    for step in manifest.steps:
        for attempt in step.attempts:
            if not attempt.reagent_used_ul:
                continue
            for port_str, ul in attempt.reagent_used_ul.items():
                port = int(port_str)
                totals[port] = totals.get(port, 0.0) + ul
            last_step = {int(p): u for p, u in attempt.reagent_used_ul.items()}
    return totals, last_step
