import json
import os
import shutil
from datetime import datetime

import pytest

from control.core.fluidics_protocol import manifest as m
from control.models.fluidics_run import AttemptRecord, RunCursor, RunManifest, StepRecord


def _manifest(run_dir, status="running", pid=None):
    return RunManifest(
        run_name="liver",
        run_dir=str(run_dir),
        status=status,
        cursor=RunCursor(step=2, attempt=1, sequence=3),
        pid=pid if pid is not None else os.getpid(),
        heartbeat_at=1.0,
        started_at=1.0,
    )


def test_run_folder_name_and_create_run_dir(tmp_path):
    when = datetime(2026, 8, 30, 14, 2, 11)
    assert m.run_folder_name("liver s3", when) == "liver_s3_2026-08-30_14-02-11"
    run_dir = m.create_run_dir(tmp_path, "liver s3", when)
    assert run_dir == tmp_path / "liver_s3_2026-08-30_14-02-11" and run_dir.is_dir()
    with pytest.raises(FileExistsError):
        m.create_run_dir(tmp_path, "liver s3", when)


def test_manifest_write_is_atomic_and_readable(tmp_path):
    path = m.write_manifest(tmp_path, _manifest(tmp_path))
    assert path.name == m.MANIFEST_NAME
    assert not [p for p in tmp_path.iterdir() if p.suffix == ".tmp"]
    assert m.read_manifest(tmp_path).cursor.sequence == 3


def test_markers_and_sha(tmp_path):
    folder = tmp_path / "R01_image"
    folder.mkdir()
    m.write_aborted_marker(folder, {"reason": "user_abort"})
    m.write_step_info(folder, {"round": "R01"})
    assert json.loads((folder / m.ABORTED_MARKER).read_text())["reason"] == "user_abort"
    assert json.loads((folder / m.STEP_INFO_NAME).read_text())["round"] == "R01"
    (tmp_path / "p.yaml").write_text("a: 1\n")
    digest = m.sha256_of_file(tmp_path / "p.yaml")
    assert len(digest) == 64 and digest == m.sha256_of_file(tmp_path / "p.yaml")


def test_find_unfinished_runs_reports_dead_non_terminal_runs_newest_first(tmp_path):
    dead_pid = 2**22 - 7  # very unlikely to exist
    for name, status, pid, started in [
        ("a", "running", dead_pid, 1.0),
        ("b", "finished", dead_pid, 2.0),
        ("c", "held", dead_pid, 3.0),
        ("d", "running", os.getpid(), 4.0),
    ]:
        run_dir = tmp_path / name
        run_dir.mkdir()
        man = _manifest(run_dir, status=status, pid=pid)
        man.started_at = started
        m.write_manifest(run_dir, man)
    (tmp_path / "noise").mkdir()

    found = m.find_unfinished_runs(tmp_path)

    assert [os.path.basename(x.run_dir) for x in found] == ["c", "a"]
    assert m.pid_alive(os.getpid()) is True and m.pid_alive(dead_pid) is False


def test_a_copied_run_folder_is_not_offered_for_the_folder_it_was_copied_from(tmp_path):
    # A copy of a run folder still names the original in its record. Resuming or closing "the copy" would act on
    # the original's folder, and the copy would stay unfinished for ever.
    original = tmp_path / "liver_1"
    original.mkdir()
    m.write_manifest(original, _manifest(original, pid=2**22 - 7))
    copy = tmp_path / "liver_1 copy"
    shutil.copytree(original, copy)
    moved = tmp_path / "moved here"
    moved.mkdir()
    m.write_manifest(moved, _manifest(tmp_path / "no longer there", pid=2**22 - 7))

    assert [x.run_dir for x in m.find_unfinished_runs(tmp_path)] == [str(original)]


def test_a_record_that_names_no_path_does_not_end_the_search(tmp_path):
    # What a damaged record names as its folder need not be a path at all. It is not offered, and the search goes on.
    damaged = tmp_path / "liver_1"
    damaged.mkdir()
    m.write_manifest(damaged, _manifest("/data/\x00liver_1", pid=2**22 - 7))
    good = tmp_path / "liver_2"
    good.mkdir()
    m.write_manifest(good, _manifest(good, pid=2**22 - 7))

    assert [x.run_dir for x in m.find_unfinished_runs(tmp_path)] == [str(good)]
    assert m.folder_identity("/data/\x00liver_1") is None


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="needs a folder its user cannot enter")
def test_a_run_folder_that_cannot_be_looked_into_is_not_offered(tmp_path):
    locked = tmp_path / "liver_1"
    locked.mkdir()
    m.write_manifest(locked, _manifest(locked, pid=2**22 - 7))
    good = tmp_path / "liver_2"
    good.mkdir()
    m.write_manifest(good, _manifest(good, pid=2**22 - 7))
    assert m.unfinished_run_in(locked) is not None
    os.chmod(locked, 0)
    try:
        assert m.unfinished_run_in(locked) is None
        assert [x.run_dir for x in m.find_unfinished_runs(tmp_path)] == [str(good)]
    finally:
        os.chmod(locked, 0o700)


def _past_the_last_step(run_dir):
    return RunManifest(
        run_name="liver",
        run_dir=str(run_dir),
        status="running",
        cursor=RunCursor(step=None, attempt=0, sequence=None),
        steps=[
            StepRecord(
                index=0,
                kind="fluidics",
                round="R01",
                label="R01",
                row_indices=[0],
                attempts=[AttemptRecord(attempt=1, started_at=2.0, ended_at=3.0, outcome="finished")],
            )
        ],
        pid=2**22 - 7,
        heartbeat_at=3.5,
        started_at=1.0,
    )


def test_only_a_run_that_stopped_after_its_last_step_is_closed_as_finished(tmp_path):
    past = _past_the_last_step(tmp_path)
    in_a_step = past.model_copy(update={"cursor": RunCursor(step=0, attempt=1, sequence=0)})
    not_begun = past.model_copy(update={"steps": [past.steps[0].model_copy(update={"attempts": []})]})
    ended = past.model_copy(update={"status": "stopped", "ended_at": 9.0})
    for other in (in_a_step, not_begun, ended):
        m.write_manifest(tmp_path, other)
        with pytest.raises(ValueError, match="not a run that stopped after its last step"):
            m.close_run_past_last_step(other)
        assert m.read_manifest(tmp_path) == other  # nothing was written

    m.write_manifest(tmp_path, past)
    m.close_run_past_last_step(past)
    closed = m.read_manifest(tmp_path)
    assert closed.status == "finished" and closed.ended_at == 3.5
    assert closed.model_copy(update={"status": "running", "ended_at": None}) == past  # nothing else changed


def test_a_close_that_cannot_be_written_leaves_the_run_unfinished(tmp_path, monkeypatch):
    run_dir = tmp_path / "liver_x"
    run_dir.mkdir()
    past = _past_the_last_step(run_dir)
    m.write_manifest(run_dir, past)

    def full_disk(path, data):
        raise OSError("No space left on device")

    monkeypatch.setattr(m, "atomic_write_json", full_disk)
    with pytest.raises(OSError, match="No space left"):
        m.close_run_past_last_step(past)
    assert m.read_manifest(run_dir) == past
    assert [x.run_dir for x in m.find_unfinished_runs(tmp_path)] == [str(run_dir)]


def test_run_names_must_be_a_single_filesystem_safe_component(tmp_path):
    for bad in ("../evil", "/tmp/abs", "a/b", "", ".hidden"):
        with pytest.raises(ValueError):
            m.create_run_dir(tmp_path, bad)
    assert not list(tmp_path.iterdir())
