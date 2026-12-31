"""The local copies of past mosaics taken together: what they take, which are the last mosaic of their
acquisition, and that removing one removes that one and nothing else."""

import os
import shutil
import sqlite3

import numpy as np
import pytest

from control.core import mosaic_copies
from control.core.mosaic_copies import (
    DRIVE_OFFLINE,
    FOLDER_MISSING,
    IN_FOLDER,
    NOT_IN_FOLDER,
    PARTLY_IN_FOLDER,
    CopyInUse,
    copy_elsewhere,
    list_copies,
    remove_copy,
    total_size,
)
from control.core.mosaic_record import (
    MosaicRecord,
    MosaicRecorder,
    RecordTile,
    RunInfo,
    export_path,
    local_record_dir,
    local_record_path,
    work_record_path,
    write_view_file,
)
from squid.acquisition_history import HistoryStore


def _record(recorder, entry_id, folder=None, time_points=1, started_at=1.0, end=True):
    recorder.begin(RunInfo(entry_id=entry_id, folder=folder, started_at=started_at, target_pixel_size_um=2.0))
    for time_point in range(time_points):
        image = np.random.default_rng(time_point).integers(0, 4000, (100, 100), np.uint16)
        recorder.add(
            RecordTile(
                time_point=time_point, region="A1", fov=0, channel="BF", x_mm=1.0, y_mm=1.0, pixel_size_um=2.0, image=image
            )  # fmt: skip
        )
        if end:
            recorder.end_time_point(time_point)
    if end:
        recorder.end()
    assert recorder.flush()


@pytest.fixture
def history(tmp_path):
    return tmp_path / "history"


@pytest.fixture
def recorder(history):
    recorder = MosaicRecorder(history)
    yield recorder
    recorder.stop()


def _folder(tmp_path, name, time_points=1):
    folder = tmp_path / "data" / name
    for time_point in range(time_points):
        (folder / str(time_point)).mkdir(parents=True)
    return str(folder)


def test_nothing_is_there_before_the_first_acquisition(history):
    assert total_size(history) == 0 and list_copies(history) == []


def test_the_total_is_what_the_files_of_all_records_take_and_no_other_file(recorder, history):
    _record(recorder, "a")
    _record(recorder, "b", time_points=3)
    directory = local_record_dir(history)
    (directory / "a.work.sqlite").write_bytes(b"x" * 1000)
    (directory / "a.mosaic.sqlite-wal").write_bytes(b"x" * 500)
    records = sum(path.stat().st_size for path in directory.iterdir())
    write_view_file(history, [("a", "")], [])
    (directory / "notes.txt").write_bytes(b"x" * 9999)

    assert total_size(history) == records
    sizes = {copy.entry_id: copy.bytes for copy in list_copies(history)}
    assert sizes["a"] == local_record_path(history, "a").stat().st_size + 1500
    assert sum(sizes.values()) == records and set(sizes) == {"a", "b"}


def test_the_list_is_named_by_the_history_and_starts_with_the_oldest(recorder, history, tmp_path):
    moved, kept = _folder(tmp_path, "moved"), _folder(tmp_path, "kept")
    _record(recorder, "new", moved, started_at=200.0)
    _record(recorder, "old", kept, started_at=100.0)
    store = HistoryStore(history)
    store.append({"type": "started", "id": "new", "name": "My scan", "folder": moved, "at": 200.0})
    store.append({"type": "finished", "id": "new", "outcome": "complete"})
    store.append({"type": "relocated", "id": "new", "folder": str(tmp_path / "elsewhere" / "moved")})

    old, new = list_copies(history)
    assert (old.entry_id, old.name, old.folder, old.started_at) == ("old", "kept", kept, 100.0)
    assert (new.entry_id, new.name, new.folder) == ("new", "My scan", str(tmp_path / "elsewhere" / "moved"))


def test_what_is_being_written_is_in_use(recorder, history):
    _record(recorder, "over")
    _record(recorder, "here", end=False)
    _record_of_another_squid = {"type": "started", "id": "over", "name": "over", "folder": "x"}
    assert recorder.entries_in_use() == {"here"}
    assert {c.entry_id: c.in_use for c in list_copies(history, recorder.entries_in_use())} == {
        "over": False,
        "here": True,
    }
    HistoryStore(history).append(_record_of_another_squid)
    assert all(c.in_use for c in list_copies(history, recorder.entries_in_use()))
    recorder.end()
    recorder.flush()
    assert recorder.entries_in_use() == set()


def test_whether_the_folder_has_the_mosaic_too(recorder, history, tmp_path):
    both, part, none = (_folder(tmp_path, name, 2) for name in ("both", "part", "none"))
    for name, folder in (("both", both), ("part", part), ("none", none), ("gone", _folder(tmp_path, "gone", 2))):
        _record(recorder, name, folder, time_points=2)
    _record(recorder, "homeless")
    os.remove(export_path(part, 1))
    for time_point in range(2):
        os.remove(export_path(none, time_point))
    shutil.rmtree(tmp_path / "data" / "gone")

    copies = {copy.entry_id: copy for copy in list_copies(history)}
    assert {name: copy_elsewhere(copy) for name, copy in copies.items()} == {
        "both": IN_FOLDER,
        "part": PARTLY_IN_FOLDER,
        "none": NOT_IN_FOLDER,
        "gone": FOLDER_MISSING,
        "homeless": NOT_IN_FOLDER,
    }


def test_only_a_copy_known_to_be_whole_elsewhere_is_not_the_last():
    copy = mosaic_copies.MosaicCopy("a", "a", 1)
    from dataclasses import replace

    assert copy.is_last  # not looked at yet
    assert not replace(copy, elsewhere=IN_FOLDER).is_last
    assert replace(copy, elsewhere=IN_FOLDER, holds_detail=True).is_last
    for elsewhere in (PARTLY_IN_FOLDER, NOT_IN_FOLDER, FOLDER_MISSING, DRIVE_OFFLINE):
        assert replace(copy, elsewhere=elsewhere).is_last


@pytest.mark.skipif(os.name != "nt", reason="one root holds every drive")
def test_a_drive_that_is_away_is_asked_once(monkeypatch):
    asked = []
    monkeypatch.setattr(mosaic_copies, "folder_availability", lambda f: asked.append(f) or "drive_offline")
    copies = [mosaic_copies.MosaicCopy(n, n, 1, folder=f"Q:\\data\\{n}") for n in "abc"]
    offline = set()
    assert [copy_elsewhere(c, offline) for c in copies] == [DRIVE_OFFLINE] * 3 and len(asked) == 1


def test_full_detail_that_never_got_into_the_folder_is_told(recorder, history, tmp_path):
    folder = _folder(tmp_path, "away")
    with open(os.path.join(folder, "0", "mosaic_view"), "w") as file:
        file.write("a file where the record's folder goes: no copy can be made into it")
    _record(recorder, "away", folder)
    (copy,) = list_copies(history)
    assert work_record_path(history, "away").is_file() and copy.holds_detail


def test_removing_one_removes_its_files_and_nothing_else(recorder, history, tmp_path):
    folder = _folder(tmp_path, "a")
    _record(recorder, "a", folder)
    _record(recorder, "a2")
    shutil.copy(local_record_path(history, "a"), work_record_path(history, "a"))

    remove_copy(history, "a")
    assert sorted(os.listdir(local_record_dir(history))) == ["a2.mosaic.sqlite"]
    with MosaicRecord(export_path(folder, 0)) as record:
        assert record.tile_count(0) == 1, "the acquisition's folder keeps its record"


def test_a_record_being_written_is_not_removed_and_goes_on(recorder, history):
    # As when another Squid writes it: this one's in_use does not know.
    _record(recorder, "a", end=False)
    with pytest.raises(CopyInUse):
        remove_copy(history, "a")
    recorder.end_time_point(0)
    recorder.end()
    recorder.flush()
    with MosaicRecord(local_record_path(history, "a")) as record:
        assert record.tile_count(0) == 1 and record.meta["finished"] is True


def test_when_the_working_file_is_in_use_the_local_copy_stays_too(recorder, history):
    _record(recorder, "a")
    writer = sqlite3.connect(str(work_record_path(history, "a")))
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE t(x)")
        with pytest.raises(CopyInUse):
            remove_copy(history, "a")
        assert local_record_path(history, "a").is_file()
    finally:
        writer.close()


def test_a_damaged_file_is_listed_and_can_be_removed(history):
    path = local_record_path(history, "broken")
    path.parent.mkdir(parents=True)
    path.write_bytes(b"not a database" * 100)
    (copy,) = list_copies(history)
    assert (copy.name, copy.bytes, copy.time_points) == ("broken", 1400, ())
    remove_copy(history, "broken")
    assert not path.exists()
