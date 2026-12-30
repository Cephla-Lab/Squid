"""The mosaic an acquisition leaves on disk: what is written is what was on screen, it survives the
acquisition's folder being taken away, a crash and a disk that cannot keep up, nothing here ever makes the
acquisition wait, and no record is ever rewritten."""

import hashlib

import os
import shutil
import sqlite3
import threading
import time

import numpy as np
import pytest

import control._def
from control.core import mosaic_record
from control.core import mosaic_ingest
from control.core.mosaic_ingest import MosaicIngest, RecordedPlate, _input_from, replay_record, replay_sources
from control.core.mosaic_record import (
    COMPLETE,
    PARTIAL,
    DoneFile,
    MosaicRecord,
    MosaicRecorder,
    RecordTile,
    RunInfo,
    local_copy_pixel_size_for,
    export_path,
    find_record,
    local_record_path,
    read_tiles,
    read_view_file,
    replay_plan,
    work_record_path,
    write_view_file,
)
from control.core.multi_point_utils import MosaicTileUpdate, PlateViewInit

TILE = 100


@pytest.fixture(autouse=True)
def _two_micron_target(monkeypatch):
    monkeypatch.setattr(control._def, "MOSAIC_VIEW_TARGET_PIXEL_SIZE_UM", 2.0)
    monkeypatch.setattr(control._def, "MOSAIC_Z_PROJECTION", control._def.ZProjectionMode.MIP)


DEFAULT_LOCAL_COPY_PIXEL_SIZE_UM = mosaic_record.LOCAL_COPY_PIXEL_SIZE_UM  # before any test changes it


@pytest.fixture(autouse=True)
def _local_copy_at_the_mosaic_s_pixel_size(monkeypatch):
    """Unless a test says otherwise the local copy is kept at the tiles' own pixel size: what is read from this
    computer is then, pixel for pixel, what was handed in. TestTwoRecords is about a local copy that is coarser."""
    monkeypatch.setattr(mosaic_record, "LOCAL_COPY_PIXEL_SIZE_UM", 2.0)


@pytest.fixture
def history(tmp_path):
    return tmp_path / "history"


@pytest.fixture
def acquisition(tmp_path):
    """An acquisition's folder with three time points in it."""
    folder = tmp_path / "data" / "run_1"
    for time_point in range(3):
        (folder / str(time_point)).mkdir(parents=True)
    return folder


def _info(folder=None, **extra):
    values = dict(entry_id="run_1", folder=str(folder) if folder else None, target_pixel_size_um=2.0, started_at=1.0)
    values.update(extra)
    return RunInfo(**values)


def _tile(time_point=0, fov=0, value=100, channel="BF", x_mm=10.0, dtype=np.uint16, **extra):
    image = np.full((TILE, TILE), value, dtype)
    image[0, 0] = fov  # tells tiles apart
    return RecordTile(
        time_point=time_point, region="A1", fov=fov, channel=channel, x_mm=x_mm, y_mm=10.0, pixel_size_um=2.0,
        image=image, **extra,
    )  # fmt: skip


@pytest.fixture
def recorder(history):
    recorder = MosaicRecorder(history)
    yield recorder
    recorder.stop()


class TestRecorder:
    def test_what_is_written_is_read_back(self, recorder, history, acquisition):
        recorder.begin(_info(acquisition, tiles_per_time_point=3, objective="20x"))
        recorder.set_meta(plate={"num_rows": 2})
        for fov in range(3):
            recorder.add(_tile(fov=fov, value=100 + fov, well_origin_mm=(9.0, 9.5), captured_at=5.0 + fov))
        recorder.add(_tile(fov=0, value=7, channel="DAPI", dtype=np.uint8, raw_dir="0", raw_file_id="A1_0_0"))
        recorder.end_time_point(0)
        recorder.end()
        assert recorder.flush()

        local = local_record_path(history, "run_1")
        for path in (local, export_path(str(acquisition), 0)):
            with MosaicRecord(path) as record:
                assert record.meta["objective"] == "20x" and record.meta["plate"] == {"num_rows": 2}
                assert record.channels == ["BF", "DAPI"] and record.target_pixel_size_um == 2.0
                tiles = list(record.tiles(0))
                assert [(t.fov, t.channel) for t in tiles] == [(0, "BF"), (1, "BF"), (2, "BF"), (0, "DAPI")]
                assert [int(t.image[5, 5]) for t in tiles] == [100, 101, 102, 7]
                assert tiles[3].image.dtype == np.uint8 and tiles[3].raw_file_id == "A1_0_0"
                assert tiles[1].well_origin_mm == (9.0, 9.5) and tiles[1].captured_at == 6.0
                assert tiles[3].well_origin_mm is None
                assert [t.image for t in record.tiles(0, pixels=False)] == [None] * 4
        with MosaicRecord(local) as record:
            assert record.meta["finished"] is True and record.meta["outcome"] == "finished"
            (info,) = record.time_points()
            # 4 tiles where 3 were planned: both channels count, and the plan said 3 in all.
            assert (info.status, info.recorded, info.missing, info.export) == (COMPLETE, 4, 0, "done")
        assert not os.path.exists(export_path(str(acquisition), 0) + ".partial")
        assert sorted(os.listdir(history / "mosaics")) == ["run_1.mosaic.sqlite"], "one plain file when closed"

    def test_a_field_of_view_imaged_again_replaces_its_tile_and_lies_on_top(self, recorder, history):
        recorder.begin(_info())
        recorder.add(_tile(fov=0, value=100))
        recorder.add(_tile(fov=1, value=200))
        recorder.add(_tile(fov=0, value=300))
        recorder.end()
        recorder.flush()
        with MosaicRecord(local_record_path(history, "run_1")) as record:
            assert [(t.fov, int(t.image[5, 5])) for t in record.tiles(0)] == [(1, 200), (0, 300)]
            assert record.time_points()[0].recorded == 2

    def test_this_computer_keeps_every_time_point_and_the_working_file_goes(self, recorder, history, acquisition):
        recorder.begin(_info(acquisition, tiles_per_time_point=2))
        for time_point in range(2):
            for fov in range(2):
                recorder.add(_tile(time_point, fov))
            recorder.end_time_point(time_point)
        recorder.add(_tile(2, 0))  # the acquisition is stopped half way through the third
        recorder.end_time_point(2, complete=False)
        recorder.end("aborted")
        recorder.flush()
        with MosaicRecord(local_record_path(history, "run_1")) as record:
            status = {info.time_point: (info.status, info.kept) for info in record.time_points()}
            assert status == {0: (COMPLETE, True), 1: (COMPLETE, True), 2: (PARTIAL, True)}
            assert record.best_time_point() == 1 and record.kind == "local_copy"
            assert record.tile_count(0) == 2 and record.tile_count(1) == 2 and record.tile_count(2) == 1
        for time_point, tiles in ((0, 2), (1, 2), (2, 1)):  # every time point is in the acquisition's folder
            with MosaicRecord(export_path(str(acquisition), time_point)) as record:
                assert len(list(record.tiles(time_point))) == tiles and record.kind == "detail"
                assert [info.time_point for info in record.time_points()] == [time_point]
        # ... so the file the detail was written in first has done its work.
        assert not work_record_path(history, "run_1").exists()
        assert sorted(os.listdir(history / "mosaics")) == ["run_1.mosaic.sqlite"]

    def test_fewer_tiles_than_planned_is_not_a_complete_time_point(self, recorder, history):
        recorder.begin(_info(tiles_per_time_point=2))
        recorder.add(_tile(0, 0))
        recorder.add(_tile(0, 1))
        recorder.end_time_point(0)
        recorder.add(_tile(1, 0))
        recorder.end_time_point(1)  # the acquisition says it got through it; a tile never came
        recorder.end()
        recorder.flush()
        with MosaicRecord(local_record_path(history, "run_1")) as record:
            assert [(i.status, i.kept) for i in record.time_points()] == [(COMPLETE, True), (PARTIAL, True)]
            assert record.best_time_point() == 0

    def test_a_time_point_whose_folder_was_taken_away_is_still_in_the_local_copy(self, recorder, history, acquisition):
        recorder.begin(_info(acquisition))
        recorder.add(_tile(0, 0))
        shutil.rmtree(acquisition / "0")  # uploaded and removed before the mosaic was copied into it
        recorder.end_time_point(0)
        recorder.add(_tile(1, 0))
        recorder.end_time_point(1)
        recorder.flush()
        with MosaicRecord(local_record_path(history, "run_1")) as record:
            exports = {info.time_point: (info.export, info.kept) for info in record.time_points()}
            assert exports == {0: ("gone", True), 1: ("done", True)}
            assert record.tile_count(0) == 1
        assert not (acquisition / "0").exists(), "a folder that was moved away is not made again"
        recorder.end()
        recorder.flush()
        # Its detail had nowhere to go and is not kept: nothing is owed, and the working file goes.
        assert not work_record_path(history, "run_1").exists()
        assert recorder.exports_failed == 1

    def test_a_disk_that_cannot_keep_up_costs_pixels_and_never_time(self, history, monkeypatch):
        recorder = MosaicRecorder(history, queue_bytes=3 * TILE * TILE * 2)
        held = threading.Event()
        add = mosaic_record._File.add

        def slow(file, tile, with_pixels):
            held.wait(30)
            return add(file, tile, with_pixels)

        monkeypatch.setattr(mosaic_record._File, "add", slow)
        try:
            recorder.begin(_info(tiles_per_time_point=20))
            started = time.perf_counter()
            for fov in range(20):
                assert recorder.add(_tile(0, fov))
            assert time.perf_counter() - started < 0.5
            held.set()
            recorder.end_time_point(0)
            recorder.end()
            assert recorder.flush()
            assert recorder.tiles_written + recorder.tiles_without_pixels == 20 and recorder.tiles_without_pixels >= 16
            with MosaicRecord(local_record_path(history, "run_1")) as record:
                (info,) = record.time_points()
                # The local copy, at the tiles' own pixel size here, still gets the pixels of a tile the
                # detail does not, until twice the room for waiting tiles is taken.
                assert info.status == PARTIAL and info.recorded + info.missing == 20
                assert info.missing < recorder.tiles_without_pixels
                # Never more than twice the room (3 tiles) waiting: at most 6 before the disk answers, and the
                # one the writing thread has already taken from the queue, which is no longer waiting.
                assert info.recorded <= 7
                tiles = list(record.tiles(0))
                assert len(tiles) == 20 and sum(t.image is None for t in tiles) == info.missing
        finally:
            held.set()
            recorder.stop()

    def test_no_pixels_are_written_to_a_disk_that_is_nearly_full(self, history):
        recorder = MosaicRecorder(history, free_space_reserve_bytes=1 << 60)
        events = []
        recorder.set_listener(lambda event, details: events.append(event))
        try:
            recorder.begin(_info())
            recorder.add(_tile(0, 0))
            recorder.end()
            recorder.flush()
            with MosaicRecord(local_record_path(history, "run_1")) as record:
                assert [t.image for t in record.tiles(0)] == [None]
            assert "low_disk" in events
        finally:
            recorder.stop()

    def test_a_record_can_be_read_while_it_is_written_and_after_a_crash(self, history):
        recorder = MosaicRecorder(history)
        try:
            recorder.begin(_info())
            recorder.add(_tile(0, 0))
            recorder.add(_tile(0, 1))
            assert recorder.flush()
            path = local_record_path(history, "run_1")
            with MosaicRecord(path) as record:  # as the Gallery would, mid-acquisition
                assert len(list(record.tiles(0))) == 2 and record.meta["finished"] is False
                recorder.add(_tile(0, 2))
                assert recorder.flush(), "a reader does not hold the writer up"
            # The program is killed: the file is copied as it lies, with its write-ahead log, and nothing is closed.
            crashed = history / "crashed"
            crashed.mkdir()
            for name in os.listdir(path.parent):
                shutil.copy(path.parent / name, crashed / name)
            with MosaicRecord(crashed / path.name) as record:
                assert [t.fov for t in record.tiles(0)] == [0, 1, 2] and record.meta["finished"] is False
                assert record.time_points()[0].status == "running" and record.best_time_point() == 0
        finally:
            recorder.stop()

    def test_a_folder_that_cannot_be_written_ends_the_record_and_nothing_else(self, tmp_path):
        blocked = tmp_path / "history"
        blocked.write_text("a file where the folder should be")
        events = []
        recorder = MosaicRecorder(blocked, listener=lambda event, details: events.append(event))
        try:
            recorder.begin(_info())
            assert recorder.add(_tile(0, 0))
            recorder.end_time_point(0)
            recorder.end()
            assert recorder.flush()
            assert "error" in events
            recorder.begin(_info(entry_id="run_2"))  # and the next acquisition is tried afresh
            assert recorder.flush()
        finally:
            recorder.stop()

    def test_stopping_ends_the_record_of_a_running_acquisition(self, history, acquisition):
        recorder = MosaicRecorder(history)
        recorder.begin(_info(acquisition))
        recorder.add(_tile(0, 0))
        recorder.end_time_point(0)
        recorder.add(_tile(1, 0))
        recorder.stop()
        assert not recorder.add(_tile(1, 1))
        with MosaicRecord(local_record_path(history, "run_1")) as record:
            assert record.meta["outcome"] == "interrupted"
            assert [(i.status, i.export) for i in record.time_points()] == [(COMPLETE, "done"), (PARTIAL, "done")]
        # The time point that was under way is copied too, as far as it got: nothing of it is left behind.
        assert os.path.isfile(export_path(str(acquisition), 0)) and os.path.isfile(export_path(str(acquisition), 1))
        assert not work_record_path(history, "run_1").exists()

    def test_finding_the_record_of_an_acquisition(self, recorder, history, acquisition):
        recorder.begin(_info(acquisition))
        for time_point in range(2):
            recorder.add(_tile(time_point, 0))
            recorder.end_time_point(time_point)
        recorder.end()
        recorder.flush()
        local = str(local_record_path(history, "run_1"))
        assert find_record(history, "run_1", str(acquisition)) == local
        assert find_record(history, "run_1", str(acquisition), time_point=1) == local
        assert find_record(history, "run_1", str(acquisition), time_point=0) == local, "every time point is here"
        # On another computer there is only the folder.
        assert find_record(history, "other", str(acquisition)) == export_path(str(acquisition), 1)
        assert find_record(None, None, str(acquisition), time_point=5) is None
        shutil.rmtree(acquisition)
        assert find_record(history, "run_1", str(acquisition)) == local
        assert find_record(history, "other", str(acquisition)) is None


def _update(value, x_mm=10.0, y_mm=10.0, channel="BF", shape=(TILE, TILE), dtype=np.uint16, **extra):
    if np.isscalar(value):
        value = np.full(shape, value, dtype)
    return MosaicTileUpdate(image=value, x_mm=x_mm, y_mm=y_mm, channel_name=channel, **extra)


def _everything(state):
    """Every channel's pixels over the whole mosaic."""
    top, bottom, left, right = state.bounds
    return {name: snapshot.read(0, top, bottom, left, right) for name, snapshot in state.channels.items()}


def _run_acquisition(ingest, acquisition, rng):
    """Two wells of 2 x 2 fields of view that overlap, two channels, three z planes whose stage position
    wanders by a pixel, two time points; then half of a third that is aborted. The stage comes back a pixel to
    the side at each time point, so a time point's tiles do not quite cover those of the one before."""
    origins = {"A1": (9.8, 9.8), "B2": (19.8, 19.8)}
    ingest.submit_begin(_info(acquisition, tiles_per_time_point=16, planes_per_tile=3, z_projection="MIP"))
    ingest.submit_plate_layout(
        PlateViewInit(
            num_rows=2, num_cols=3, well_slot_shape=(190, 190), fov_grid_shape=(2, 2), well_ids=list(origins),
            well_slot_size_mm=(0.38, 0.38), well_origins_mm=origins,
        )  # fmt: skip
    )
    for time_point in range(3):
        for (well, (x0, y0)), (row, col) in zip(origins.items(), ((0, 0), (1, 1))):
            for fov, (fx, fy) in enumerate(((0, 0), (1, 0), (0, 1), (1, 1))):
                if time_point == 2 and (well, fov) == ("A1", 2):
                    return  # aborted here, in the middle of the acquisition
                for z in range(3):
                    for channel in ("BF", "DAPI"):
                        if time_point == 2 and (fov, z, channel) == (1, 2, "DAPI"):
                            continue  # ... and half way through this stack
                        image = rng.integers(0, 4000, (TILE, TILE)).astype(np.uint16)
                        ingest.submit_tile(
                            _update(
                                image,
                                # overlapping, wandering
                                x_mm=x0 + 0.1 + fx * 0.18 + (0.002 if z == 1 else 0.0) + 0.002 * time_point,
                                y_mm=y0 + 0.1 + fy * 0.18 - (0.002 if z == 2 else 0.0),
                                channel=channel, well_id=well, well_row=row, well_col=col, well_origin_mm=(x0, y0),
                                z_index=z, time_point=time_point, region=well, fov=fov,
                                capture_time=100.0 * time_point + fov, save_directory=str(time_point),
                                file_id=f"{well}_{fov}_{z}",
                            ),  # fmt: skip
                            2.0,
                        )
        ingest.submit_timepoint_end(time_point, str(acquisition))


class TestWhatWasOnScreenIsWhatIsRecorded:
    def test_a_mosaic_rebuilt_from_the_record_is_the_one_that_was_shown(self, history, acquisition):
        recorder = MosaicRecorder(history)
        live = MosaicIngest(recorder=recorder)
        again = MosaicIngest()
        try:
            _run_acquisition(live, acquisition, np.random.default_rng(3))
            live.submit_timepoint_end(2, str(acquisition), complete=False)
            live.submit_end("aborted")
            assert live.flush() and recorder.flush()
            shown, _, markers = live.take()
            at_time_point = {payload[1]: state for payload, state in markers}

            path = local_record_path(history, "run_1")
            with MosaicRecord(path) as record:
                assert [(i.time_point, i.status, i.kept) for i in record.time_points()] == [
                    (0, COMPLETE, True),
                    (1, COMPLETE, True),
                    (2, PARTIAL, True),
                ]
                assert record.meta["plate"]["well_ids"] == ["A1", "B2"]
                tiles = list(record.tiles(2))
                assert len(tiles) == 4 and {t.z_planes for t in tiles} == {2, 3}, "the stack that was cut short"
                assert tiles[0].raw_file_id == "A1_0_0" and tiles[0].raw_dir == "2"
                assert replay_record(record, 1, again) == 16
            again.flush()
            rebuilt, _, _ = again.take()
            # Time point 1 by itself is its own tiles and nothing else. The view held more: where the stage
            # came back a pixel to the side, a strip of time point 0 was left showing beside them.
            screen = at_time_point[1]
            top, bottom, left, right = rebuilt.bounds
            assert (top, bottom) == screen.bounds[:2] and (left, right) == (screen.bounds[2] + 1, screen.bounds[3])
            for name, image in _everything(rebuilt).items():
                on_screen = screen.channels[name].read(0, top, bottom, left, right)
                assert image.any() and np.all((image == on_screen) | (image == 0))
                assert np.count_nonzero(image != on_screen) < image.size // 50
            assert rebuilt.plate_layout() == screen.plate_layout()

            # Every time point in turn, into an empty mosaic, is the view exactly: bounds, channels, type and
            # pixels. Time point 0 from its copy in the acquisition's folder, the others from this computer.
            def same(a, b):
                assert a.bounds == b.bounds and set(a.channels) == set(b.channels) == {"BF", "DAPI"}
                assert a.dtype == b.dtype
                for name, image in _everything(a).items():
                    np.testing.assert_array_equal(image, _everything(b)[name])

            again.submit_clear()
            with MosaicRecord(export_path(str(acquisition), 0)) as record:
                assert replay_record(record, 0, again) == 16
            again.flush()
            same(again.take()[0], at_time_point[0])
            with MosaicRecord(path) as record:
                replay_record(record, 1, again)
                again.flush()
                same(again.take()[0], at_time_point[1])
                # ... and the aborted time point on top, as it was on screen at the end.
                replay_record(record, 2, again)
            again.flush()
            same(again.take()[0], shown)
        finally:
            live.stop()
            again.stop()
            recorder.stop()

    def test_the_record_keeps_the_pixels_as_the_camera_gave_them(self, history):
        """The view shows a 16-bit acquisition at 8 bits when an 8-bit one came first, and enlarges a tile that
        is coarser than the mosaic. Neither is done to what is recorded."""
        recorder = MosaicRecorder(history)
        live = MosaicIngest(recorder=recorder)
        try:
            live.submit_tile(_update(200, dtype=np.uint8, x_mm=5.0), 2.0)  # an earlier scan, not recorded
            live.submit_begin(_info())
            live.submit_tile(_update(40000, fov=0), 2.0)
            live.submit_tile(_update(30000, x_mm=12.0, shape=(50, 50), fov=1), 4.0)  # 4 um pixels
            live.submit_tile(_update(20000, x_mm=14.0, shape=(200, 200), fov=2), 1.0)  # 1 um pixels
            live.submit_end()
            live.flush()
            recorder.flush()
            state, _, _ = live.take()
            assert state.dtype == np.uint8
            with MosaicRecord(local_record_path(history, "run_1")) as record:
                tiles = {t.fov: t for t in record.tiles(0)}
            assert len(tiles) == 3
            assert tiles[0].image.dtype == np.uint16 and np.all(tiles[0].image == 40000)
            assert tiles[1].image.shape == (50, 50) and tiles[1].pixel_size_um == 4.0
            assert tiles[2].image.shape == (100, 100) and tiles[2].pixel_size_um == 2.0
        finally:
            live.stop()
            recorder.stop()

    def test_a_plane_never_joins_another_field_of_view(self, history):
        recorder = MosaicRecorder(history)
        live = MosaicIngest(recorder=recorder)
        try:
            live.submit_begin(_info())
            live.submit_tile(_update(900, fov=0, z_index=0), 2.0)
            # The first plane of the next field of view never came; its second plane is at the same place.
            live.submit_tile(_update(100, fov=1, z_index=1), 2.0)
            live.submit_end()
            live.flush()
            recorder.flush()
            state, _, _ = live.take()
            assert np.all(_everything(state)["BF"] == 100)
            with MosaicRecord(local_record_path(history, "run_1")) as record:
                assert [(t.fov, int(t.image.max()), t.z_planes) for t in record.tiles(0)] == [(0, 900, 1), (1, 100, 1)]
        finally:
            live.stop()
            recorder.stop()

    def test_the_record_is_made_with_nothing_to_view(self, history):
        recorder = MosaicRecorder(history)
        live = MosaicIngest(recorder=recorder, keep_stores=False)
        try:
            live.submit_begin(_info())
            for z in range(3):
                live.submit_tile(_update(100 * (z + 1), fov=0, z_index=z), 2.0)
            live.submit_timepoint_end(0, None)
            live.submit_end()
            live.flush()
            recorder.flush()
            state, _, markers = live.take()
            assert not state.channels
            with MosaicRecord(local_record_path(history, "run_1")) as record:
                assert [(int(t.image.max()), t.z_planes) for t in record.tiles(0)] == [(300, 3)]
            # No view takes the time points' markers: none pile up, however long the acquisition.
            for time_point in range(1, 40):
                live.submit_timepoint_end(time_point, None)
            live.flush()
            assert markers == [] and live._markers == []
            # ... and with no record either, a frame is not even taken in.
            assert not live.submit_tile(_update(100, fov=1), 2.0) and live.tiles_received == 3
        finally:
            live.stop()
            recorder.stop()

    def test_a_record_shown_while_another_acquisition_is_recorded_is_not_recorded_again(self, history):
        recorder = MosaicRecorder(history)
        live = MosaicIngest(recorder=recorder)
        try:
            live.submit_begin(_info())
            live.submit_tile(_update(100, fov=0), 2.0)
            live.submit_end()
            live.flush()
            recorder.flush()
            live.submit_begin(_info(entry_id="run_2"))
            live.submit_tile(_update(300, x_mm=12.0, fov=0), 2.0)
            with MosaicRecord(local_record_path(history, "run_1")) as record:
                assert replay_record(record, 0, live) == 1  # the Gallery's "Show mosaic"
            live.submit_end()
            live.flush()
            recorder.flush()
            assert set(np.unique(_everything(live.take()[0])["BF"])) == {0, 100, 300}
            with MosaicRecord(local_record_path(history, "run_2")) as record:
                assert [int(t.image.max()) for t in record.tiles(0)] == [300]
        finally:
            live.stop()
            recorder.stop()

    def test_frames_the_mosaic_left_out_are_in_the_record_as_missing(self, history, monkeypatch):
        recorder = MosaicRecorder(history)
        live = MosaicIngest(raw_backlog_bytes=1, reduced_backlog_bytes=1, recorder=recorder)
        held = threading.Event()
        add_tile = live._model.add_tile
        monkeypatch.setattr(live._model, "add_tile", lambda tile: (held.wait(30), add_tile(tile))[1])
        try:
            live.submit_begin(_info(tiles_per_time_point=3))
            assert live.submit_tile(_update(100, fov=0), 1.0)  # an empty backlog always takes one
            time.sleep(0.2)  # ... and the thread is now held with it
            assert live.submit_tile(_update(200, x_mm=11.0, shape=(200, 200), fov=1), 1.0)
            assert not live.submit_tile(_update(300, x_mm=12.0, shape=(200, 200), fov=2), 1.0)
            held.set()
            live.submit_timepoint_end(0, None)
            live.submit_end()
            live.flush()
            recorder.flush()
            with MosaicRecord(local_record_path(history, "run_1")) as record:
                tiles = {t.fov: t for t in record.tiles(0)}
                assert tiles[2].image is None and tiles[2].planes_missing == 1 and tiles[2].x_mm == 12.0
                assert tiles[0].image is not None and tiles[1].image is not None
                (info,) = record.time_points()
                assert (info.status, info.recorded, info.missing) == (PARTIAL, 2, 1)
        finally:
            held.set()
            live.stop()
            recorder.stop()


def test_the_folder_goes_at_done_the_next_stack_is_aborted_and_squid_is_restarted(history, acquisition):
    """The time point's folder is removed the moment the time point ends, the following one is aborted half
    way through a stack, the program ends. Afterwards, with the acquisition's drive away, the last complete
    mosaic opens from this computer."""
    recorder = MosaicRecorder(history)
    live = MosaicIngest(recorder=recorder)
    held = threading.Event()
    exports = mosaic_record.export_time_point

    def late(*args, **kwargs):
        held.wait(30)  # the copy for the acquisition's folder only gets its turn after the folder is gone
        return exports(*args, **kwargs)

    mosaic_record.export_time_point = late
    try:
        live.submit_begin(_info(acquisition, tiles_per_time_point=2, planes_per_tile=2))
        for fov in range(2):
            for z in range(2):
                live.submit_tile(_update(1000 * (fov + 1) + z, x_mm=10.0 + fov, fov=fov, z_index=z, region="A1"), 2.0)
        live.submit_timepoint_end(0, str(acquisition))
        live.flush()
        shutil.rmtree(acquisition / "0")
        held.set()
        live.submit_tile(_update(5000, fov=0, z_index=0, region="A1", time_point=1), 2.0)
        live.submit_timepoint_end(1, str(acquisition), complete=False)
        live.submit_end("aborted")
        live.stop()
        recorder.stop()
    finally:
        held.set()
        mosaic_record.export_time_point = exports
    shutil.rmtree(acquisition.parent)

    path = find_record(history, "run_1", str(acquisition))
    again = MosaicIngest()
    try:
        with MosaicRecord(path) as record:
            assert record.meta["outcome"] == "aborted"
            assert [(i.time_point, i.status, i.export, i.kept) for i in record.time_points()] == [
                (0, COMPLETE, "gone", True),
                (1, PARTIAL, "done", True),
            ]
            assert record.best_time_point() == 0
            assert replay_record(record, record.best_time_point(), again) == 2
        again.flush()
        image = _everything(again.take()[0])["BF"]
        assert set(np.unique(image)) == {0, 1001, 2001}
    finally:
        again.stop()


class TestWhatAReviewFound:
    """Defects a review of the first version found, each with the sequence of events that showed it."""

    @staticmethod
    def _status(history, time_point=0, entry_id="run_1"):
        with MosaicRecord(local_record_path(history, entry_id)) as record:
            return {info.time_point: info for info in record.time_points()}[time_point]

    def test_a_tile_that_lacks_a_plane_does_not_make_a_complete_time_point(self, recorder, history):
        recorder.begin(_info(tiles_per_time_point=1, planes_per_tile=2))
        recorder.add(_tile(0, 0, z_planes=2))
        recorder.end_time_point(0)
        # The mosaic left the second plane of the stack out, and says so; then the tile comes, of one plane.
        recorder.add(RecordTile(1, "A1", 0, "BF", 10.0, 10.0, 2.0, None, z_planes=0, planes_missing=1))
        recorder.add(_tile(1, 0, z_planes=1))
        recorder.end_time_point(1)
        # A stack that was simply cut short.
        recorder.add(_tile(2, 0, z_planes=1))
        recorder.end_time_point(2)
        recorder.end()
        assert recorder.flush()
        with MosaicRecord(local_record_path(history, "run_1")) as record:
            infos = record.time_points()
            assert [(i.status, i.recorded, i.missing) for i in infos] == [(COMPLETE, 1, 0)] + [(PARTIAL, 1, 0)] * 2
            assert next(record.tiles(1)).planes_missing == 1 and record.best_time_point() == 0

    def test_a_tile_that_comes_after_its_time_point_ended_is_in_the_copy_before_anything_is_let_go(
        self, recorder, history, acquisition, monkeypatch
    ):
        held, calls = threading.Event(), []
        export = mosaic_record.export_time_point

        def slow(record_path, time_point, *args, **kwargs):
            calls.append(time_point)
            if len(calls) == 1:
                held.wait(30)  # the first copy is still being made when the late tile comes
            return export(record_path, time_point, *args, **kwargs)

        monkeypatch.setattr(mosaic_record, "export_time_point", slow)
        recorder.begin(_info(acquisition, tiles_per_time_point=2))
        recorder.add(_tile(0, 0))
        recorder.end_time_point(0)  # the worker gave up waiting for the last frame of the time point
        recorder.add(_tile(0, 1))  # ... which comes now
        recorder.add(_tile(1, 0))
        recorder.add(_tile(1, 1))
        deadline = time.monotonic() + 10
        while len(calls) < 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        held.set()
        recorder.end_time_point(1)
        recorder.end()
        assert recorder.flush()
        assert calls.count(0) == 2, "copied again, as it is now"
        with MosaicRecord(export_path(str(acquisition), 0)) as copy:
            assert [t.fov for t in copy.tiles(0)] == [0, 1] and copy.time_points()[0].status == COMPLETE
        with MosaicRecord(local_record_path(history, "run_1")) as record:
            assert [(i.time_point, i.status, i.export, i.kept) for i in record.time_points()] == [
                (0, COMPLETE, "done", True),
                (1, COMPLETE, "done", True),
            ]

    def test_a_record_read_back_takes_no_part_in_the_stack_an_acquisition_is_building(self, history):
        recorder = MosaicRecorder(history)
        live = MosaicIngest(recorder=recorder)
        try:
            live.submit_begin(_info(tiles_per_time_point=1, planes_per_tile=2))
            live.submit_tile(_update(10, fov=0, z_index=0, region="A1"), 2.0)
            # A tile of a past acquisition, of the same time point, region and field of view number.
            past = _input_from(_tile(0, 0, value=500), 2.0)
            assert live.submit_recorded(past, replay=live.begin_replay())
            live.submit_plate_layout(RecordedPlate({"num_rows": 2, "num_cols": 3}), replay=live.replay_number())
            live.submit_tile(_update(300, fov=0, z_index=1, region="A1"), 2.0)
            live.submit_timepoint_end(0, None)
            live.submit_end()
            assert live.flush() and recorder.flush()
            with MosaicRecord(local_record_path(history, "run_1")) as record:
                assert [(int(t.image.max()), t.z_planes) for t in record.tiles(0)] == [(300, 2)]
                assert record.time_points()[0].status == COMPLETE and "plate" not in record.meta
        finally:
            live.stop()
            recorder.stop()

    def test_a_record_being_read_back_stops_where_an_acquisition_starts(self, monkeypatch):
        live = MosaicIngest()
        held = threading.Event()
        add_tile = live._model.add_tile
        monkeypatch.setattr(live._model, "add_tile", lambda tile: (held.wait(30), add_tile(tile))[1])
        try:
            replay = live.begin_replay()
            assert live.submit_recorded(_input_from(_tile(0, 0, value=500), 2.0), replay=replay)
            time.sleep(0.2)  # ... and the thread is now held with it
            assert live.submit_recorded(_input_from(_tile(0, 1, value=600, x_mm=11.0), 2.0), replay=replay)  # waits
            live.submit_run_start()
            assert not live.submit_recorded(_input_from(_tile(0, 2, value=700, x_mm=12.0), 2.0), replay=replay)
            live.submit_tile(_update(40, x_mm=13.0, fov=0), 2.0)
            held.set()
            assert live.flush()
            state = live.take()[0]
            # The tile that was being brought in when the acquisition started is in; the one behind it is not.
            assert set(np.unique(_everything(state)["BF"])) == {0, 40, 500}
            assert state.run_channels == {"BF"} and state.run_bounds == (4950, 5050, 6450, 6550)
            # Clear ends a reading back too.
            replay = live.begin_replay()
            live.submit_clear()
            assert not live.submit_recorded(_input_from(_tile(0, 0), 2.0), replay=replay)
        finally:
            held.set()
            live.stop()

    def test_the_last_plane_s_raw_file_is_the_one_named(self, history, monkeypatch):
        monkeypatch.setattr(control._def, "MOSAIC_Z_PROJECTION", control._def.ZProjectionMode.LAST_PLANE)
        recorder = MosaicRecorder(history)
        live = MosaicIngest(recorder=recorder)
        try:
            live.submit_begin(_info(planes_per_tile=2))
            for z in range(2):
                live.submit_tile(
                    _update(
                        100 + z, y_mm=10.0 + 0.002 * z, fov=0, z_index=z, file_id=f"A1_0_{z}", capture_time=5.0 + z
                    ),
                    2.0,
                )
            live.submit_end()
            assert live.flush() and recorder.flush()
            with MosaicRecord(local_record_path(history, "run_1")) as record:
                (tile,) = record.tiles(0)
            assert int(tile.image.max()) == 101 and (tile.raw_file_id, tile.captured_at) == ("A1_0_1", 6.0)
            assert (tile.y_mm, tile.z_planes) == (10.0, 2), "placed where the first plane was"
        finally:
            live.stop()
            recorder.stop()

    def test_clear_between_two_planes_brings_nothing_back_and_costs_the_record_nothing(self, history):
        recorder = MosaicRecorder(history)
        live = MosaicIngest(recorder=recorder)
        try:
            live.submit_begin(_info(planes_per_tile=3))
            live.submit_tile(_update(999, fov=0, z_index=0), 2.0)
            live.submit_clear()
            live.submit_tile(_update(1, fov=0, z_index=1), 2.0)
            live.submit_tile(_update(2, fov=0, z_index=2), 2.0)
            live.submit_end()
            assert live.flush() and recorder.flush()
            assert set(np.unique(_everything(live.take()[0])["BF"])) == {2}
            with MosaicRecord(local_record_path(history, "run_1")) as record:
                assert [(int(t.image.max()), t.z_planes) for t in record.tiles(0)] == [(999, 3)]
        finally:
            live.stop()
            recorder.stop()

    def test_a_copy_that_fails_after_the_acquisition_ended_is_still_tried_again(
        self, recorder, history, acquisition, monkeypatch
    ):
        held, calls = threading.Event(), []
        export = mosaic_record.export_time_point

        def flaky(*args, **kwargs):
            calls.append(args[1])
            if len(calls) == 1:
                held.wait(30)
                raise OSError("the drive was away")
            return export(*args, **kwargs)

        monkeypatch.setattr(mosaic_record, "export_time_point", flaky)
        recorder.begin(_info(acquisition))
        recorder.add(_tile(0, 0))
        recorder.end_time_point(0)
        recorder.end()  # the acquisition is over while the copy is still being made
        deadline = time.monotonic() + 10
        while not calls and time.monotonic() < deadline:
            time.sleep(0.01)
        time.sleep(0.2)
        held.set()
        assert recorder.flush()
        assert calls == [0, 0] and self._status(history).export == "done"
        assert os.path.isfile(export_path(str(acquisition), 0))

    def test_a_copy_does_not_make_a_folder_that_was_taken_away_again(self, recorder, history, acquisition, monkeypatch):
        recorder.begin(_info())
        recorder.add(_tile(0, 0))
        recorder.end()
        assert recorder.flush()
        shutil.rmtree(acquisition)
        # The folder goes between the look at it and the copy.
        monkeypatch.setattr(os.path, "isdir", lambda path: True)
        with pytest.raises(OSError):
            mosaic_record.export_time_point(local_record_path(history, "run_1"), 0, export_path(str(acquisition), 0))
        monkeypatch.undo()
        assert not os.path.exists(acquisition)

    def test_a_record_that_cannot_be_opened_is_not_left_held(self, history):
        path = local_record_path(history, "run_1")
        path.parent.mkdir(parents=True)
        path.write_bytes(b"this is not a database, " * 500)
        events = []
        recorder = MosaicRecorder(history, listener=lambda event, details: events.append(event))
        try:
            recorder.begin(_info())
            recorder.add(_tile(0, 0))
            recorder.end()
            assert recorder.flush() and "error" in events
            os.remove(path)  # on Windows this fails while anything still has the file open
        finally:
            recorder.stop()

    def test_copies_do_not_pile_up_behind_a_folder_that_does_not_answer(
        self, recorder, history, acquisition, monkeypatch
    ):
        held = threading.Event()
        export = mosaic_record.export_time_point
        monkeypatch.setattr(
            mosaic_record, "export_time_point", lambda *args, **kwargs: (held.wait(30), export(*args, **kwargs))[1]
        )
        monkeypatch.setattr(mosaic_record, "MAX_QUEUED_EXPORTS", 2)
        for time_point in range(3, 5):
            (acquisition / str(time_point)).mkdir()
        recorder.begin(_info(acquisition))
        for time_point in range(5):
            recorder.add(_tile(time_point, 0))
            recorder.end_time_point(time_point)
        deadline = time.monotonic() + 10
        while recorder.exports_failed < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert recorder.exports_failed == 3 and recorder._exports_queued == 2
        with MosaicRecord(local_record_path(history, "run_1")) as record:
            assert [(i.export, i.kept) for i in record.time_points()] == [("pending", True)] * 2 + [
                ("failed", True)
            ] * 3
        held.set()
        recorder.end()  # the folder answers again: what was not copied is tried once more
        assert recorder.flush()
        with MosaicRecord(local_record_path(history, "run_1")) as record:
            assert [i.export for i in record.time_points()] == ["done"] * 5

    def test_stopping_waits_a_bounded_time_for_a_folder_that_does_not_answer(self, history, acquisition, monkeypatch):
        held = threading.Event()
        monkeypatch.setattr(mosaic_record, "export_time_point", lambda *args, **kwargs: held.wait(60))
        recorder = MosaicRecorder(history)
        try:
            recorder.begin(_info(acquisition))
            recorder.add(_tile(0, 0))
            recorder.end_time_point(0)
            assert not recorder.flush(timeout=0.3)
            started = time.monotonic()
            assert recorder.stop(timeout=1.0) is False
            assert time.monotonic() - started < 3.0
            with MosaicRecord(local_record_path(history, "run_1")) as record:  # what was written is there
                assert record.tile_count(0) == 1 and record.time_points()[0].export == "pending"
        finally:
            held.set()
            recorder._thread.join(10)

    def test_a_frame_that_will_be_left_out_is_not_shrunk_first(self, monkeypatch):
        live = MosaicIngest(raw_backlog_bytes=1, reduced_backlog_bytes=1)
        held = threading.Event()
        add_tile = live._model.add_tile
        monkeypatch.setattr(live._model, "add_tile", lambda tile: (held.wait(30), add_tile(tile))[1])
        shrunk_by = []
        resample = mosaic_ingest.resample_tile_to_pixel_size
        monkeypatch.setattr(
            mosaic_ingest,
            "resample_tile_to_pixel_size",
            lambda *args: (shrunk_by.append(threading.current_thread().name), resample(*args))[1],
        )
        try:
            assert live.submit_tile(_update(100, fov=0), 1.0)
            time.sleep(0.2)
            assert live.submit_tile(_update(200, x_mm=11.0, shape=(200, 200), fov=1), 1.0)  # shrunk by its sender
            here = threading.current_thread().name
            assert shrunk_by.count(here) == 1
            assert not live.submit_tile(_update(300, x_mm=12.0, shape=(200, 200), fov=2), 1.0)
            assert shrunk_by.count(here) == 1, "left out, at no cost to whoever handed it in"
            held.set()
            assert live.flush() and live.backlog() == (0, 0)
        finally:
            held.set()
            live.stop()

    def test_a_time_point_s_tiles_are_read_in_order_without_sorting_their_pixels(self, recorder, history):
        recorder.begin(_info())
        for time_point in range(60):
            recorder.add(_tile(time_point, 0))
            recorder.end_time_point(time_point, export=False)
        recorder.end()
        assert recorder.flush()
        connection = sqlite3.connect(local_record_path(history, "run_1"))
        try:
            plan = connection.execute(
                "EXPLAIN QUERY PLAN SELECT pixels FROM tile WHERE time_point=3 ORDER BY seq"
            ).fetchall()
            assert "tile_order" in str(plan) and "TEMP B-TREE" not in str(plan).upper()
            rows = connection.execute("SELECT status, recorded, kept FROM timepoint ORDER BY time_point").fetchall()
            assert rows == [(COMPLETE, 1, 1)] * 60
        finally:
            connection.close()


def test_time_point_folders_with_padded_names(recorder, history, tmp_path):
    folder = tmp_path / "data" / "padded"
    (folder / "0003").mkdir(parents=True)
    recorder.begin(_info(folder, time_point_padding=4))
    recorder.add(_tile(3, 0))
    recorder.end_time_point(3)
    recorder.end()
    recorder.flush()
    copy = str(folder / "0003" / "mosaic_view" / "mosaic_record.sqlite")
    assert os.path.isfile(copy) and export_path(str(folder), 3, 4) == copy
    assert find_record(None, None, str(folder)) == copy and find_record(None, None, str(folder), time_point=3) == copy


def test_the_copy_in_the_acquisition_folder_is_a_plain_sqlite_file(recorder, history, acquisition):
    recorder.begin(_info(acquisition))
    recorder.add(_tile(0, 0))
    recorder.end_time_point(0)
    recorder.flush()
    target = export_path(str(acquisition), 0)
    assert sorted(os.listdir(os.path.dirname(target))) == ["mosaic_record.sqlite"]
    connection = sqlite3.connect(target)
    try:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        assert connection.execute("SELECT COUNT(*) FROM tile").fetchone()[0] == 1
    finally:
        connection.close()


def _big(time_point=0, fov=0, value=100, **extra):
    """A tile of 400 x 400 pixels at 2 um: 100 x 100 at a local copy's 8."""
    image = np.full((400, 400), value, np.uint16)
    return RecordTile(time_point, "A1", fov, "BF", 10.0 + fov, 10.0, 2.0, image, **extra)


def _wait(condition, seconds=10.0):
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.01)
    return condition()


class TestTwoRecords:
    """An acquisition leaves a coarse local copy of every time point on this computer and the full detail in its own
    folder. Each is written once, at a pixel size that is fixed before its first tile is written."""

    @pytest.fixture(autouse=True)
    def _eight_micron_local_copy(self, monkeypatch):
        monkeypatch.setattr(mosaic_record, "LOCAL_COPY_PIXEL_SIZE_UM", 8.0)

    def test_the_local_copy_is_coarse_has_every_time_point_and_stays_when_the_folder_goes(
        self, recorder, history, acquisition
    ):
        recorder.begin(_info(acquisition, tiles_per_time_point=2))
        for time_point in range(3):
            for fov in range(2):
                recorder.add(_big(time_point, fov, value=1000 * time_point + fov, well_origin_mm=(9.0, 9.0)))
            recorder.end_time_point(time_point)
        recorder.end()
        assert recorder.flush()
        local_copy = local_record_path(history, "run_1")
        with MosaicRecord(local_copy) as record:
            assert record.kind == "local_copy" and record.meta["local_copy_pixel_size_um"] == 8.0
            assert record.target_pixel_size_um == 2.0
            assert [(i.status, i.export, i.kept) for i in record.time_points()] == [(COMPLETE, "done", True)] * 3
            for time_point in range(3):
                tiles = list(record.tiles(time_point))
                assert [(t.image.shape, t.pixel_size_um, int(t.image.max())) for t in tiles] == [
                    ((100, 100), 8.0, 1000 * time_point + fov) for fov in range(2)
                ]
                assert tiles[1].x_mm == 11.0 and tiles[1].well_origin_mm == (9.0, 9.0)
        for time_point in range(3):
            with MosaicRecord(export_path(str(acquisition), time_point)) as record:
                assert record.kind == "detail" and "local_copy_pixel_size_um" not in record.meta
                assert {(t.image.shape, t.pixel_size_um) for t in record.tiles(time_point)} == {((400, 400), 2.0)}
        assert sorted(os.listdir(history / "mosaics")) == ["run_1.mosaic.sqlite"]

        shutil.rmtree(acquisition)
        assert find_record(history, "run_1", str(acquisition)) == str(local_copy)
        again = MosaicIngest()
        try:
            with MosaicRecord(local_copy) as record:
                assert replay_record(record, 2, again) == 2
            again.flush()
            state = again.take()[0]
            # Where it was on the stage, at the mosaic's own pixel size.
            assert state.bounds == (4800, 5200, 4800, 5700)
            assert set(np.unique(_everything(state)["BF"])) == {0, 2000, 2001}
        finally:
            again.stop()

    def test_the_local_copy_s_pixel_size_is_decided_from_the_plan_and_then_holds(self, history):
        tile = _big()
        assert local_copy_pixel_size_for(_info(), tile, 8.0, 1) == 8.0, "no plan: the setting"
        assert local_copy_pixel_size_for(_info(tiles_per_time_point=10), tile, 8.0, 10**9) == 8.0
        # 400 tiles of 320 kB, a sixteenth of that at 8 um, taken to compress to 0.6: 4.8 MB.
        assert local_copy_pixel_size_for(_info(tiles_per_time_point=400), tile, 8.0, 1_200_000) == 16.0
        assert (
            local_copy_pixel_size_for(_info(tiles_per_time_point=400), tile, 8.0, 1_000_000) == 18.0
        ), "to half a micron"
        coarse = RecordTile(0, "A1", 0, "BF", 10.0, 10.0, 10.0, np.zeros((80, 80), np.uint16))
        assert local_copy_pixel_size_for(_info(), coarse, 8.0, None) == 10.0, "never finer than the tile is"

        recorder = MosaicRecorder(history, local_copy_max_bytes=1_200_000)
        try:
            recorder.begin(_info(tiles_per_time_point=400))
            # A tile without pixels decides nothing.
            recorder.add(RecordTile(0, "A1", 9, "BF", 10.0, 10.0, 2.0, None, z_planes=0, planes_missing=1))
            for fov in range(3):
                recorder.add(_big(0, fov))
            recorder.end()
            assert recorder.flush()
            with MosaicRecord(local_record_path(history, "run_1")) as record:
                assert record.meta["local_copy_pixel_size_um"] == 16.0
                tiles = [t for t in record.tiles(0) if t.image is not None]
                assert [(t.image.shape, t.pixel_size_um) for t in tiles] == [((50, 50), 16.0)] * 3
        finally:
            recorder.stop()

    def test_a_disk_that_is_behind_costs_the_detail_and_not_the_local_copy(self, history, acquisition, monkeypatch):
        recorder = MosaicRecorder(history, queue_bytes=3 * 400 * 400 * 2)
        held = threading.Event()
        add = mosaic_record._File.add
        # The working file is the slow one; the local copy's writes are small and go through.
        monkeypatch.setattr(
            mosaic_record._Run, "add", lambda run, tile, with_pixels: (held.wait(30), add(run, tile, with_pixels))[1]
        )
        try:
            recorder.begin(_info(acquisition, tiles_per_time_point=20))
            recorder.add(_big(0, 0, value=500))
            assert _wait(lambda: recorder._plan.pixel_um == 8.0), "the first tile says what the local copy is kept at"
            started = time.perf_counter()
            for fov in range(1, 20):
                assert recorder.add(_big(0, fov, value=500 + fov))
            assert time.perf_counter() - started < 1.0
            held.set()
            recorder.end_time_point(0)
            recorder.end()
            assert recorder.flush()
            assert recorder.tiles_reduced_by_sender >= 14 and recorder.local_copy_tiles_without_pixels == 0
            with MosaicRecord(local_record_path(history, "run_1")) as record:
                (info,) = record.time_points()
                assert (info.status, info.recorded, info.missing) == (COMPLETE, 20, 0)
                assert sorted(int(t.image.max()) for t in record.tiles(0)) == [500 + fov for fov in range(20)]
            with MosaicRecord(export_path(str(acquisition), 0)) as record:
                (info,) = record.time_points()
                assert info.status == PARTIAL and info.missing == recorder.tiles_reduced_by_sender
        finally:
            held.set()
            recorder.stop()

    def test_a_record_is_never_rewritten(self, history, acquisition):
        recorder = MosaicRecorder(history)
        try:
            recorder.begin(_info(acquisition))
            for fov in range(3):
                recorder.add(_big(0, fov))
            recorder.end_time_point(0)
            recorder.end()
            assert recorder.flush()
        finally:
            recorder.stop()

        def prints():
            files = (local_record_path(history, "run_1"), export_path(str(acquisition), 0))
            return [hashlib.sha256(open(path, "rb").read()).hexdigest() for path in files]

        before = prints()
        later = MosaicRecorder(history)  # Squid is started again, and records something else
        try:
            later.begin(_info(entry_id="run_2"))
            later.add(_big(0, 0))
            later.end()
            assert later.flush()
        finally:
            later.stop()
        assert prints() == before
        assert not hasattr(mosaic_record, "compact_record") and not hasattr(mosaic_record, "enforce_budget")

    def test_a_time_point_that_was_never_said_to_be_over_is_copied_before_the_working_file_goes(
        self, recorder, history, acquisition
    ):
        recorder.begin(_info(acquisition, tiles_per_time_point=2))
        recorder.add(_big(0, 0))
        recorder.add(_big(0, 1))
        recorder.end_time_point(0)
        recorder.add(_big(1, 0))  # the acquisition breaks off here: the end of the time point is never said
        recorder.end("failed")
        assert recorder.flush()
        with MosaicRecord(export_path(str(acquisition), 1)) as record:
            assert [(i.status, i.recorded) for i in record.time_points()] == [(PARTIAL, 1)]
            assert next(record.tiles(1)).image.shape == (400, 400)
        assert not work_record_path(history, "run_1").exists()

    def test_the_working_file_stays_while_a_copy_is_owed(self, history, acquisition, monkeypatch):
        export = mosaic_record.export_time_point

        def refuse(record_path, time_point, *args, **kwargs):
            if time_point == 1:
                raise PermissionError("the folder cannot be written")
            return export(record_path, time_point, *args, **kwargs)

        monkeypatch.setattr(mosaic_record, "export_time_point", refuse)
        recorder = MosaicRecorder(history)
        try:
            recorder.begin(_info(acquisition, tiles_per_time_point=1))
            for time_point in range(2):
                recorder.add(_big(time_point, 0, value=700 + time_point))
                recorder.end_time_point(time_point)
            recorder.end()
            assert recorder.flush()
        finally:
            recorder.stop()
        work = work_record_path(history, "run_1")
        with MosaicRecord(work) as record:
            assert record.kind == "detail"
            assert [(i.time_point, i.export, i.kept) for i in record.time_points()] == [
                (0, "done", False),
                (1, "failed", True),
            ]
            assert next(record.tiles(1)).image.shape == (400, 400)
        # To show the acquisition: the time point from the local copy, and the detail there is of it on top.
        local_copy = str(local_record_path(history, "run_1"))
        assert replay_plan(history, "run_1", str(acquisition)) == [(1, local_copy), (1, str(work))]
        MosaicRecorder(history).stop()  # Squid is started again
        assert work.exists(), "it is the only full detail there is of that time point"

    def test_a_working_file_that_could_not_be_removed_goes_at_the_next_start(self, history, acquisition, monkeypatch):
        remove = mosaic_record._remove_record_file
        monkeypatch.setattr(mosaic_record, "_remove_record_file", lambda path: False)  # somebody was reading it
        recorder = MosaicRecorder(history)
        try:
            recorder.begin(_info(acquisition))
            recorder.add(_big(0, 0))
            recorder.end_time_point(0)
            recorder.end()
            assert recorder.flush()
        finally:
            recorder.stop()
        work = work_record_path(history, "run_1")
        assert work.exists()
        monkeypatch.setattr(mosaic_record, "_remove_record_file", remove)
        MosaicRecorder(history).stop()
        assert not work.exists() and local_record_path(history, "run_1").exists()

    def test_a_local_copy_that_was_being_read_when_it_closed_is_one_file_again_at_the_next_start(self, history):
        recorder = MosaicRecorder(history)
        path = local_record_path(history, "run_1")
        try:
            recorder.begin(_info())
            recorder.add(_big(0, 0, value=321))
            assert recorder.flush()
            reader = MosaicRecord(path)  # a Restore, or the Gallery, has it open as the acquisition ends
            recorder.end()
            assert recorder.flush()
        finally:
            recorder.stop()
        assert [int(tile.image.max()) for tile in reader.tiles(0)] == [321]
        reader.close()
        assert os.path.exists(str(path) + "-wal"), "SQLite leaves its log beside a file whose last user only read"
        with MosaicRecord(path) as record:  # readable as it is
            assert record.meta["finished"] is True and record.tile_count(0) == 1
        MosaicRecorder(history).stop()  # Squid is started again
        assert sorted(os.listdir(history / "mosaics")) == ["run_1.mosaic.sqlite"]
        with MosaicRecord(path) as record:
            assert record.meta["finished"] is True and [int(t.image.max()) for t in record.tiles(0)] == [321]

    def test_a_working_file_that_was_being_read_when_it_closed_is_one_file_again_too(
        self, history, acquisition, monkeypatch
    ):
        def refuse(*args, **kwargs):
            raise PermissionError("the folder cannot be written")

        monkeypatch.setattr(mosaic_record, "export_time_point", refuse)  # its copy is owed: the file stays
        recorder = MosaicRecorder(history)
        path = work_record_path(history, "run_1")
        try:
            recorder.begin(_info(acquisition))
            recorder.add(_big(0, 0, value=321))
            recorder.end_time_point(0)
            assert recorder.flush()
            reader = MosaicRecord(path)  # a Restore reads the full detail from it
            recorder.end()
            assert recorder.flush()
        finally:
            recorder.stop()
        reader.close()
        assert os.path.exists(str(path) + "-wal")
        MosaicRecorder(history).stop()  # Squid is started again
        assert sorted(os.listdir(history / "mosaics")) == ["run_1.mosaic.sqlite", "run_1.work.sqlite"]
        with MosaicRecord(path) as record:
            assert [int(t.image.max()) for t in record.tiles(0)] == [321]
            assert [(info.export, info.kept) for info in record.time_points()] == [("failed", True)]


class TestDoneFile:
    """A folder's .done can make another program upload the folder and take it away. It is written when the mosaic
    record's copy for the folder is in, and nothing goes into the folder afterwards."""

    @staticmethod
    def _held_export(monkeypatch):
        held, calls = threading.Event(), []
        export = mosaic_record.export_time_point

        def slow(record_path, time_point, *args, **kwargs):
            calls.append(time_point)
            held.wait(30)
            return export(record_path, time_point, *args, **kwargs)

        monkeypatch.setattr(mosaic_record, "export_time_point", slow)
        return held, calls

    def test_done_is_written_when_the_copy_is_in(self, recorder, history, acquisition, monkeypatch):
        held, calls = self._held_export(monkeypatch)
        folder, copy_was_there = acquisition / "0", []

        def write(path):
            copy_was_there.append(os.path.isfile(export_path(str(acquisition), 0)))
            open(os.path.join(path, ".done"), "w").close()

        done = DoneFile(folder, write=write)
        recorder.begin(_info(acquisition))
        recorder.add(_tile(0, 0))
        recorder.end_time_point(0, done=done)
        assert _wait(lambda: calls == [0])
        time.sleep(0.2)
        assert not done.written and not (folder / ".done").exists()
        held.set()
        assert recorder.flush()
        assert done.written and (folder / ".done").exists() and copy_was_there == [True]
        assert not done.write(), "written once"

    def test_a_copy_that_fails_is_tried_once_more_at_once_and_then_the_folder_is_let_go(
        self, recorder, history, acquisition, monkeypatch
    ):
        calls = []
        monkeypatch.setattr(mosaic_record, "EXPORT_RETRY_WAIT_S", 0.01)

        def refuse(record_path, time_point, *args, **kwargs):
            calls.append(time_point)
            raise PermissionError("the folder cannot be written")

        monkeypatch.setattr(mosaic_record, "export_time_point", refuse)
        done = DoneFile(acquisition / "0")
        recorder.begin(_info(acquisition))
        recorder.add(_tile(0, 0))
        recorder.end_time_point(0, done=done)
        assert recorder.flush()
        assert calls == [0, 0] and done.written and (acquisition / "0" / ".done").exists()
        recorder.end()
        assert recorder.flush()
        assert calls == [0, 0], "nothing more is written into a folder that was handed over"
        with MosaicRecord(work_record_path(history, "run_1")) as record:  # its detail stays on this computer
            assert [(i.export, i.kept) for i in record.time_points()] == [("failed", True)]

    def test_done_is_not_kept_waiting_and_the_copy_is_then_given_up(self, recorder, history, acquisition, monkeypatch):
        held, calls = self._held_export(monkeypatch)
        monkeypatch.setattr(DoneFile, "GRACE_S", 0.2)  # the copy here does not stop when asked
        folder = acquisition / "0"
        done = DoneFile(folder).write_after(0.2)
        recorder.begin(_info(acquisition))
        recorder.add(_tile(0, 0))
        recorder.end_time_point(0, done=done)
        assert _wait(lambda: (folder / ".done").exists(), 5), "the copy is stuck; the folder is let go all the same"
        held.set()
        assert recorder.flush()
        assert os.listdir(folder) == [".done"] and calls == [0], "and nothing is written into it afterwards"
        with MosaicRecord(local_record_path(history, "run_1")) as record:
            assert record.time_points()[0].export == "failed"

    def test_a_copy_under_way_when_its_folder_is_let_go_leaves_nothing_half_made(self, recorder, history, acquisition):
        recorder.begin(_info())
        for fov in range(30):
            recorder.add(_tile(0, fov))
        recorder.end()
        assert recorder.flush()
        asked = []
        target = export_path(str(acquisition), 0)
        with pytest.raises(mosaic_record.CopyAbandoned):
            mosaic_record.export_time_point(
                local_record_path(history, "run_1"), 0, target, should_stop=lambda: (asked.append(1), len(asked) > 1)[1]
            )
        assert os.listdir(acquisition / "0") == []

    def test_a_frame_that_comes_after_its_folder_was_let_go_reaches_the_local_copy_only(
        self, recorder, history, acquisition, monkeypatch
    ):
        calls = []
        export = mosaic_record.export_time_point
        monkeypatch.setattr(
            mosaic_record, "export_time_point", lambda p, t, *a, **k: (calls.append(t), export(p, t, *a, **k))[1]
        )
        recorder.begin(_info(acquisition, tiles_per_time_point=2))
        recorder.add(_tile(0, 0))
        recorder.end_time_point(0, done=DoneFile(acquisition / "0"))
        recorder.add(_tile(0, 1))  # its frame was late
        recorder.add(_tile(1, 0))
        recorder.add(_tile(1, 1))
        recorder.end_time_point(1, done=DoneFile(acquisition / "1"))
        recorder.end()
        assert recorder.flush()
        assert calls == [0, 1] and recorder.tiles_after_copy == 1
        with MosaicRecord(export_path(str(acquisition), 0)) as copy:
            assert [t.fov for t in copy.tiles(0)] == [0]
        with MosaicRecord(local_record_path(history, "run_1")) as record:
            assert [t.fov for t in record.tiles(0)] == [0, 1]
            assert [(i.status, i.export) for i in record.time_points()] == [(COMPLETE, "done")] * 2

    def test_the_acquisition_s_done_waits_for_its_last_copy(self, recorder, history, acquisition, monkeypatch):
        held, calls = self._held_export(monkeypatch)
        order = []
        recorder.begin(_info(acquisition))
        recorder.add(_tile(0, 0))
        recorder.end_time_point(0, done=DoneFile(acquisition / "0", write=lambda path: order.append("time point")))
        recorder.end(done=DoneFile(acquisition, write=lambda path: order.append("acquisition")))
        assert _wait(lambda: calls == [0])
        time.sleep(0.2)
        assert order == []
        held.set()
        assert recorder.flush()
        assert _wait(lambda: order == ["time point", "acquisition"]), order

    def test_done_goes_through_the_mosaic_behind_the_time_point_s_last_frame(self, history, acquisition):
        recorder = MosaicRecorder(history)
        live = MosaicIngest(recorder=recorder)
        in_the_copy = []

        def write(path):
            with MosaicRecord(export_path(str(acquisition), 0)) as copy:
                in_the_copy.append([t.fov for t in copy.tiles(0)])

        try:
            live.submit_begin(_info(acquisition, tiles_per_time_point=2))
            for fov in range(2):
                live.submit_tile(_update(100 + fov, x_mm=10.0 + fov, fov=fov, region="A1"), 2.0)
            assert live.submit_timepoint_end(0, str(acquisition), done=DoneFile(acquisition / "0", write=write))
            assert live.submit_end(done=DoneFile(acquisition))
            assert live.flush() and recorder.flush()
            assert in_the_copy == [[0, 1]]
            assert _wait(lambda: (acquisition / ".done").exists())
        finally:
            live.stop()
            recorder.stop()

    def test_with_nothing_to_wait_for_done_is_written_at_once(self, history, acquisition):
        live = MosaicIngest()  # no record is made
        try:
            first, second = DoneFile(acquisition / "0"), DoneFile(acquisition)
            assert live.submit_timepoint_end(0, None, done=first) and live.submit_end(done=second)
            assert live.flush() and first.written and second.written
        finally:
            live.stop()
        third = DoneFile(acquisition / "1")
        assert not live.submit_timepoint_end(1, None, done=third) and not third.written, "the caller's to write"

        recorder = MosaicRecorder(history)
        fourth = DoneFile(acquisition / "1")
        recorder.end_time_point(1, done=fourth)  # no acquisition was begun
        assert recorder.flush() and _wait(lambda: fourth.written)
        recorder.stop()
        fifth = DoneFile(acquisition / "2")
        recorder.end_time_point(2, done=fifth)  # the recorder has stopped
        assert fifth.written and (acquisition / "2" / ".done").exists()
        gone = DoneFile(acquisition / "nowhere")
        assert gone.write() and gone.written, "a folder that is gone is nobody's problem"


class TestBringingAViewBack:
    """The mosaic says which recorded acquisitions it holds, and they can be read back, in the order they were
    drawn in, from what this computer and their folders have of them."""

    def test_the_mosaic_says_which_acquisitions_it_holds(self, history):
        recorder = MosaicRecorder(history)
        live = MosaicIngest(recorder=recorder)
        try:
            live.submit_tile(_update(5, x_mm=3.0), 2.0)  # a snap: not recorded, so nothing to bring back
            live.flush()
            assert live.take()[0].sources == ()
            for name, x_mm in (("a", 10.0), ("b", 10.1)):
                live.submit_run_start()
                live.submit_begin(_info(entry_id=name))
                live.submit_tile(_update(100, x_mm=x_mm, fov=0), 2.0)
                live.submit_end()
            live.flush()
            state = live.take()[0]
            assert state.sources == (("a", ""), ("b", "")) and state.cleared_sources == ()

            token = live.submit_clear()
            live.flush()
            state = live.take()[0]
            assert state.sources == () and state.clear_token == token
            assert state.cleared_sources == (("a", ""), ("b", "")), "what a Restore would bring back"

            # A record that is read back is held once a tile of it is in.
            assert recorder.flush()
            with MosaicRecord(local_record_path(history, "a")) as record:
                assert replay_record(record, 0, live, replay=live.begin_replay(), source=("a", "")) == 1
            live.flush()
            state = live.take()[0]
            assert state.sources == (("a", ""),) and state.cleared_sources == (("a", ""), ("b", ""))
        finally:
            live.stop()
            recorder.stop()

    def test_which_files_show_an_acquisition(self, recorder, history, acquisition):
        recorder.begin(_info(acquisition, tiles_per_time_point=1))
        for time_point in range(2):
            recorder.add(_tile(time_point, 0))
            recorder.end_time_point(time_point)
        recorder.add(_tile(2, 0))
        recorder.end_time_point(2, complete=False)
        recorder.end("aborted")
        assert recorder.flush()
        local_copy = str(local_record_path(history, "run_1"))

        def copy(time_point):
            return export_path(str(acquisition), time_point)

        # From the latest complete time point on; each from the local copy first, with its detail on top.
        assert replay_plan(history, "run_1", str(acquisition)) == [
            (1, local_copy),
            (1, copy(1)),
            (2, local_copy),
            (2, copy(2)),
        ]
        assert replay_plan(history, "run_1", str(acquisition), detail=False) == [(1, local_copy), (2, local_copy)]
        # On another computer there is only the folder.
        assert replay_plan(history, "other", str(acquisition)) == [(1, copy(1)), (2, copy(2))]
        assert replay_plan(None, None, str(acquisition), detail=False) == [(1, copy(1)), (2, copy(2))]
        shutil.rmtree(acquisition)
        assert replay_plan(history, "run_1", str(acquisition)) == [(1, local_copy), (2, local_copy)]
        assert replay_plan(history, "other", str(acquisition)) == []

        # With no time point complete, every one of them: each may show what the others do not.
        recorder.begin(_info(entry_id="run_2", tiles_per_time_point=5))
        for time_point in range(3):
            recorder.add(_tile(time_point, time_point))
            recorder.end_time_point(time_point)
        recorder.end()
        assert recorder.flush()
        assert [time_point for time_point, _ in replay_plan(history, "run_2", None)] == [0, 1, 2]

    def test_a_view_of_two_acquisitions_is_brought_back_as_it_was(self, history, tmp_path, monkeypatch):
        monkeypatch.setattr(mosaic_record, "LOCAL_COPY_PIXEL_SIZE_UM", 8.0)
        folders = {name: tmp_path / "data" / name for name in ("a", "b")}
        for folder in folders.values():
            (folder / "0").mkdir(parents=True)
        recorder = MosaicRecorder(history)
        live, again, coarse = MosaicIngest(recorder=recorder), MosaicIngest(), MosaicIngest()
        try:
            rng = np.random.default_rng(5)
            for name, x0 in (("a", 10.0), ("b", 10.1)):  # the second lies half over the first
                live.submit_run_start()
                live.submit_begin(_info(folders[name], entry_id=name, tiles_per_time_point=2))
                for fov in range(2):
                    image = rng.integers(1000, 4000, (TILE, TILE)).astype(np.uint16)
                    live.submit_tile(_update(image, x_mm=x0 + 0.2 * fov, fov=fov, region="R"), 2.0)
                live.submit_timepoint_end(0, str(folders[name]))
                live.submit_end()
            assert live.flush() and recorder.flush()
            shown = live.take()[0]
            sources = [(name, str(folders[name])) for name in ("a", "b")]
            assert list(shown.sources) == sources

            def plan_for(folder, entry_id, detail):
                return replay_plan(history, entry_id, folder, detail)

            result = replay_sources(sources, again, plan_for, 2.0, replay=again.begin_replay())
            assert again.flush()
            back = again.take()[0]
            assert result["tiles"] == 4 and result["detail_tiles"] and result["shown"] == sources
            assert not result["stopped"] and not result["plate"]
            assert back.bounds == shown.bounds and list(back.sources) == sources
            np.testing.assert_array_equal(_everything(back)["BF"], _everything(shown)["BF"])

            # With the acquisitions' folders gone it comes back from what this computer kept: coarser, all there.
            for folder in folders.values():
                shutil.rmtree(folder)
            result = replay_sources(sources, coarse, plan_for, 2.0, replay=coarse.begin_replay())
            assert coarse.flush()
            low = coarse.take()[0]
            assert result["tiles"] == 4 and result["detail_tiles"] == 0 and result["shown"] == sources
            assert low.bounds == shown.bounds and list(low.sources) == sources
            ours, theirs = _everything(low)["BF"].astype(float), _everything(shown)["BF"].astype(float)
            assert not np.array_equal(ours, theirs) and abs(ours.mean() - theirs.mean()) < 0.03 * theirs.mean()
            assert np.count_nonzero(ours) == np.count_nonzero(theirs)

            # An acquisition that starts ends a reading back: none of it comes between the acquisition's frames.
            replay = coarse.begin_replay()
            coarse.submit_run_start()
            assert replay_sources(sources, coarse, plan_for, 2.0, replay=replay)["stopped"]
        finally:
            for ingest in (live, again, coarse):
                ingest.stop()
            recorder.stop()

    def test_reading_a_record_back_gives_way_to_an_acquisition_s_frames(self, monkeypatch):
        live = MosaicIngest(raw_backlog_bytes=4 * TILE * TILE * 2)
        held = threading.Event()
        add_tile = live._model.add_tile
        monkeypatch.setattr(live._model, "add_tile", lambda tile: (held.wait(30), add_tile(tile))[1])
        went_in = []
        try:
            for fov in range(4):  # frames wait: the mosaic is behind
                assert live.submit_tile(_update(100, x_mm=10.0 + fov, fov=fov), 2.0)
            time.sleep(0.1)
            waiting = live.backlog()
            replay = live.begin_replay()
            past = _input_from(_tile(0, 9, x_mm=20.0), 2.0)
            reader = threading.Thread(target=lambda: went_in.append(live.submit_recorded(past, replay=replay)))
            reader.start()
            time.sleep(0.3)
            assert went_in == [] and live.backlog() == waiting, "it waits, and takes no room from the frames"
            held.set()
            reader.join(10)
            assert went_in == [True] and live.flush() and live.backlog() == (0, 0) and live._replay_bytes == 0
        finally:
            held.set()
            live.stop()

    def test_what_the_view_shows_is_kept_in_a_small_file(self, history):
        assert read_view_file(history) == ([], [])
        write_view_file(history, [("a", "D:/data/a"), ("b", "")], [("c", "D:/data/c")])
        assert read_view_file(history) == ([("a", "D:/data/a"), ("b", "")], [("c", "D:/data/c")])
        write_view_file(history, [("a", "x"), ("a", "x")], [])
        assert read_view_file(history) == ([("a", "x")], [])
        assert sorted(os.listdir(history / "mosaics")) == ["view.json"]
        mosaic_record.view_file_path(history).write_text("not json")
        assert read_view_file(history) == ([], [])

    def test_an_acquisition_s_pixel_size_and_projection_hold_while_it_runs(self, history, monkeypatch):
        recorder = MosaicRecorder(history)
        live = MosaicIngest(recorder=recorder)
        try:
            live.submit_begin(_info(planes_per_tile=2, z_projection="MIP"))
            live.submit_tile(_update(900, fov=0, z_index=0), 1.0)
            # Preferences are changed while it runs.
            monkeypatch.setattr(control._def, "MOSAIC_VIEW_TARGET_PIXEL_SIZE_UM", 4.0)
            monkeypatch.setattr(control._def, "MOSAIC_Z_PROJECTION", control._def.ZProjectionMode.LAST_PLANE)
            live.submit_tile(_update(100, fov=0, z_index=1), 1.0)
            live.submit_tile(_update(500, x_mm=11.0, fov=1, z_index=0), 1.0)
            live.submit_end()
            assert live.flush() and recorder.flush()
            with MosaicRecord(local_record_path(history, "run_1")) as record:
                assert [(int(t.image.max()), t.pixel_size_um, t.image.shape) for t in record.tiles(0)] == [
                    (900, 2.0, (50, 50)),
                    (500, 2.0, (50, 50)),
                ]
            assert live._run_target_um is None and live._run_projection is None, "the next one takes the new ones"
        finally:
            live.stop()
            recorder.stop()

    def test_a_record_is_read_in_parts_and_not_held_open(self, recorder, history):
        recorder.begin(_info())
        for fov in range(5):
            recorder.add(_tile(0, fov))
        recorder.end()
        assert recorder.flush()
        path = local_record_path(history, "run_1")
        seen, after, more = [], 0, True
        while more:
            tiles, meta, more = read_tiles(path, 0, after, max_bytes=2 * TILE * TILE * 2)
            assert 1 <= len(tiles) <= 2 and meta["entry_id"] == "run_1"
            os.rename(path, str(path) + ".away")  # on Windows this fails while anything has the file open
            os.rename(str(path) + ".away", path)
            seen += [tile.fov for tile in tiles]
            after = tiles[-1].seq
        assert seen == [0, 1, 2, 3, 4]


class TestWhatASecondReviewFound:
    """From a review of the two records, the .done markers and Restore."""

    @staticmethod
    def _copies_that_take_long(monkeypatch):
        """Each copy goes on only when it is told to, or asked to stop."""
        go, calls = threading.Event(), []
        export = mosaic_record.export_time_point

        def slow(record_path, time_point, target, page_size, handover=None, **kwargs):
            calls.append(time_point)
            _wait(lambda: go.is_set() or handover.due(), 30)
            return export(record_path, time_point, target, page_size, handover=handover, **kwargs)

        monkeypatch.setattr(mosaic_record, "export_time_point", slow)
        return go, calls

    @staticmethod
    def _exports(history, entry_id="run_1"):
        with MosaicRecord(work_record_path(history, entry_id)) as record:
            return [(info.export, info.kept) for info in record.time_points()]

    def test_a_marker_that_falls_due_stops_the_copy_which_then_writes_it(
        self, recorder, history, acquisition, monkeypatch
    ):
        go, calls = self._copies_that_take_long(monkeypatch)
        folder = acquisition / "0"
        done = DoneFile(folder).write_after(0.2)  # GRACE_S is not waited for: the copy stops by itself
        recorder.begin(_info(acquisition))
        recorder.add(_tile(0, 0))
        recorder.end_time_point(0, done=done)
        assert _wait(lambda: done.written, 5)
        assert os.listdir(folder) == [".done"], "nothing of the copy is in the folder, before .done or after"
        assert recorder.flush()
        assert calls == [0] and self._exports(history) == [("failed", True)], "the detail stays on this computer"

    def test_a_marker_is_not_written_while_the_copy_s_last_step_is_made(
        self, recorder, history, acquisition, monkeypatch
    ):
        recorder.begin(_info())
        recorder.add(_tile(0, 0))
        recorder.end()
        assert recorder.flush()
        folder = acquisition / "0"
        done, seen, writers = DoneFile(folder), [], []
        retry = mosaic_record._retry

        def last_step(action):
            writers.append(threading.Thread(target=done.write))
            writers[-1].start()  # the marker falls due just as the finished file is put in place
            time.sleep(0.2)
            seen.append(((folder / ".done").exists(), done.released))
            return retry(action)

        monkeypatch.setattr(mosaic_record, "_retry", last_step)
        target = export_path(str(acquisition), 0)
        mosaic_record.export_time_point(
            local_record_path(history, "run_1"), 0, target, handover=mosaic_record._Handover([done])
        )
        writers[0].join(5)
        assert seen == [(False, False)], "it waited for the step"
        assert done.written and os.path.isfile(target) and not os.path.exists(target + ".partial")

        # And the other way round: a marker that is out when the last step comes. The step is not made, and
        # nothing in the folder is touched, not even to tidy up.
        folder = acquisition / "1"
        late = DoneFile(folder)
        monkeypatch.setattr(mosaic_record, "_retry", retry)
        handover = mosaic_record._Handover([late])
        last = handover.last_step

        def written_first():
            late.write()
            return last()

        handover.last_step = written_first
        recorder.begin(_info(entry_id="run_2"))
        recorder.add(_tile(1, 0))
        recorder.end()
        assert recorder.flush()
        target = export_path(str(acquisition), 1)
        with pytest.raises(mosaic_record.CopyAbandoned):
            mosaic_record.export_time_point(local_record_path(history, "run_2"), 1, target, handover=handover)
        assert not os.path.exists(target)
        assert sorted(os.listdir(folder)) == [".done", "mosaic_view"], "left as it was when .done was written"

    def test_the_acquisition_s_marker_falling_due_stops_the_copies_still_to_be_made(
        self, recorder, history, acquisition, monkeypatch
    ):
        go, calls = self._copies_that_take_long(monkeypatch)
        done = DoneFile(acquisition).write_after(0.3)
        recorder.begin(_info(acquisition))
        for time_point in range(2):
            recorder.add(_tile(time_point, 0))
            recorder.end_time_point(time_point)  # no marker of their own
        recorder.end(done=done)
        assert _wait(lambda: done.written, 5)
        assert recorder.flush()
        assert sorted(os.listdir(acquisition)) == [".done", "0", "1", "2"]
        assert not os.listdir(acquisition / "0") and not os.listdir(acquisition / "1")
        assert calls == [0, 1], "each was given up, and none tried again"
        assert self._exports(history) == [("failed", True), ("failed", True)]

    def test_a_marker_still_on_its_way_to_the_recorder_already_stops_the_copies(
        self, history, acquisition, monkeypatch
    ):
        """The marker comes to the recorder behind the tiles handed in before it. Should it fall due while it
        is still on its way, the copies into its folder stop all the same, and it is written after them."""
        go, calls = self._copies_that_take_long(monkeypatch)
        monkeypatch.setattr(DoneFile, "GRACE_S", 1.0)
        recorder = MosaicRecorder(history)
        ingest = MosaicIngest(recorder=recorder)
        held, seen = threading.Event(), []

        def write(folder):
            seen.append(sorted(os.listdir(acquisition / "0")))
            mosaic_record._write_done_file(folder)

        try:
            ingest.submit_run_start()
            ingest.submit_begin(_info(acquisition))
            ingest.submit_tile(_update(100, fov=0, region="R"), 2.0)
            ingest.submit_timepoint_end(0, str(acquisition))
            assert _wait(lambda: calls == [0]), "the time point's copy is being made"
            handle = ingest._handle
            monkeypatch.setattr(ingest, "_handle", lambda item: (held.wait(30), handle(item))[1])
            ingest.submit_tile(_update(100, fov=0, region="R", time_point=1), 2.0)  # the mosaic is behind
            done = DoneFile(acquisition, write).write_after(0.1)
            assert ingest.submit_end(done=done)
            assert _wait(lambda: done.written, 10)
            assert seen == [[]], "the copy had stopped, and left nothing, before .done was written"
            held.set()
            assert ingest.flush() and recorder.flush()
            assert sorted(os.listdir(acquisition)) == [".done", "0", "1", "2"]
            assert not os.listdir(acquisition / "0") and not os.listdir(acquisition / "1")
        finally:
            held.set()
            ingest.stop()
            recorder.stop()

    def test_a_folder_that_cannot_be_reached_is_not_a_folder_that_is_gone(
        self, recorder, history, acquisition, tmp_path, monkeypatch
    ):
        gone = mosaic_record._folder_is_gone
        assert gone(acquisition / "0") is False
        assert gone(acquisition / "7") is True and gone(tmp_path / "no" / "such" / "folder") is True
        with monkeypatch.context() as patch:  # a drive that is not there: nothing above the folder is, either

            def nothing_there(path, *args, **kwargs):
                raise FileNotFoundError(2, "The system cannot find the path specified", str(path))

            patch.setattr(os, "stat", nothing_there)
            unplugged = gone(acquisition / "0")
        with monkeypatch.context() as patch:  # a share that does not answer

            def no_answer(path, *args, **kwargs):
                raise OSError(53, "The network path was not found", str(path))

            patch.setattr(os, "stat", no_answer)
            away = gone(acquisition / "0")
        assert unplugged is None and away is None

        # The copy of a time point whose folder cannot be reached has failed, not lost its folder: its
        # detail stays on this computer.
        monkeypatch.setattr(mosaic_record, "_folder_is_gone", lambda folder: None)
        recorder.begin(_info(acquisition))
        recorder.add(_tile(0, 0))
        recorder.end_time_point(0)
        assert recorder.flush()
        assert self._exports(history) == [("failed", True)]

    def test_a_marker_that_could_not_be_written_is_tried_again(self, acquisition, monkeypatch):
        monkeypatch.setattr(DoneFile, "RETRY_WAITS_S", (0.05, 0.05))
        attempts = []

        def write(folder):
            attempts.append(folder)
            if len(attempts) < 3:
                raise PermissionError("the share is away")
            mosaic_record._write_done_file(folder)

        done = DoneFile(acquisition / "0", write)
        assert not done.write() and not done.written, "not there, and not said to be"
        assert done.released, "though nothing more goes into the folder"
        assert _wait(lambda: done.written, 5) and len(attempts) == 3 and (acquisition / "0" / ".done").exists()

        refused = []
        never = DoneFile(
            acquisition / "1", lambda folder: (refused.append(1), open(os.path.join(folder, "no", "x")))[1]
        )
        never.write()
        assert _wait(lambda: len(refused) == 3, 5)
        time.sleep(0.3)
        assert len(refused) == 3 and not never.written, "tried as often as it says, and no more"

        # A folder that was taken away has nothing to mark.
        gone = DoneFile(acquisition / "9")
        assert gone.write() and gone.written

    @pytest.mark.skipif(os.name != "nt", reason="Windows paths")
    def test_a_record_on_a_network_path_can_be_opened(self, recorder, history, acquisition):
        uri = mosaic_record._sqlite_uri
        assert uri("C:\\a b\\x#1.sqlite", "ro") == "file:///C:/a%20b/x%231.sqlite?mode=ro"
        assert (
            uri("\\\\server\\share\\run 1\\0\\x.sqlite", "rwc") == "file:////server/share/run%201/0/x.sqlite?mode=rwc"
        )

        recorder.begin(_info(acquisition))
        recorder.add(_tile(0, 0))
        recorder.end_time_point(0)
        recorder.end()
        assert recorder.flush()

        def by_network(path):
            drive, rest = os.path.splitdrive(os.path.abspath(str(path)))
            return f"\\\\localhost\\{drive[0]}$" + rest

        local_copy = by_network(local_record_path(history, "run_1"))
        if not os.path.isfile(local_copy):
            pytest.skip("this computer's drive is not reachable as a network share")
        with MosaicRecord(local_copy) as record:
            assert [tile.fov for tile in record.tiles(0)] == [0]
        with MosaicRecord(by_network(export_path(str(acquisition), 0))) as record:
            assert [tile.fov for tile in record.tiles(0)] == [0]
        target = by_network(export_path(str(acquisition), 1))
        mosaic_record.export_time_point(local_copy, 0, target)
        assert os.path.isfile(target)
        tiles, _, more = read_tiles(target, 0)
        assert len(tiles) == 1 and not more

    def test_the_marker_of_a_time_point_that_was_never_said_to_be_over_waits_for_its_copy(
        self, recorder, history, acquisition
    ):
        order = []

        def write(folder):
            order.append((os.path.basename(folder), os.path.isfile(export_path(str(acquisition), 1))))
            mosaic_record._write_done_file(folder)

        recorder.begin(_info(acquisition))
        recorder.add(_tile(0, 0))
        recorder.end_time_point(0)
        recorder.add(_tile(1, 0))  # the acquisition broke off in time point 1; nothing was taken of 2
        left = {1: DoneFile(acquisition / "1", write), 2: DoneFile(acquisition / "2", write)}
        recorder.end("aborted", done=DoneFile(acquisition, write), time_points=left)
        assert recorder.flush()
        assert order == [("1", True), ("2", True), ("run_1", True)]
        assert not work_record_path(history, "run_1").exists(), "every copy is in: the working file has gone"

    def test_a_record_that_fails_under_a_marker_lets_the_folder_go(self, recorder, acquisition, monkeypatch):
        order = []

        def write(folder):
            order.append(os.path.basename(folder))
            mosaic_record._write_done_file(folder)

        def broken(*args, **kwargs):
            raise RuntimeError("the record broke")

        monkeypatch.setattr(recorder, "_end_time_point", broken)
        recorder.begin(_info(acquisition))
        recorder.add(_tile(0, 0))
        recorder.end_time_point(0, done=DoneFile(acquisition / "0", write))
        recorder.end(done=DoneFile(acquisition, write), time_points={1: DoneFile(acquisition / "1", write)})
        assert _wait(lambda: len(order) == 3, 5)
        assert order == ["0", "1", "run_1"], "the time points' before the acquisition's"

    def test_a_time_point_that_is_said_to_be_over_twice_is_copied_once(
        self, recorder, history, acquisition, monkeypatch
    ):
        calls = []
        export = mosaic_record.export_time_point
        monkeypatch.setattr(
            mosaic_record,
            "export_time_point",
            lambda record_path, time_point, *a, **k: (
                calls.append(time_point),
                export(record_path, time_point, *a, **k),
            )[1],
        )
        first, second = DoneFile(acquisition / "0"), DoneFile(acquisition / "0")
        recorder.begin(_info(acquisition))
        recorder.add(_tile(0, 0))
        recorder.end_time_point(0, done=first)
        assert recorder.flush() and first.written
        stamp = os.stat(export_path(str(acquisition), 0)).st_mtime_ns
        recorder.end_time_point(0, complete=False, done=second)
        assert recorder.flush() and second.written
        recorder.end()
        assert recorder.flush()
        assert calls == [0] and os.stat(export_path(str(acquisition), 0)).st_mtime_ns == stamp

    def test_a_copy_whose_folder_waits_for_it_is_not_turned_away(self, recorder, history, acquisition, monkeypatch):
        monkeypatch.setattr(mosaic_record, "MAX_QUEUED_EXPORTS", 0)  # the copies before are not getting through
        done = DoneFile(acquisition / "0")
        recorder.begin(_info(acquisition))
        recorder.add(_tile(0, 0))
        recorder.end_time_point(0, done=done)
        recorder.add(_tile(1, 0))
        recorder.end_time_point(1)  # nothing waits for this one: it is tried again when the acquisition ends
        assert recorder.flush()
        assert done.written and os.path.isfile(export_path(str(acquisition), 0))
        assert not os.path.exists(export_path(str(acquisition), 1))
        assert self._exports(history) == [("done", False), ("failed", True)]

    def test_the_local_copy_gets_its_pixels_when_the_disk_is_behind_from_the_first_tile(
        self, history, acquisition, monkeypatch
    ):
        monkeypatch.setattr(mosaic_record, "LOCAL_COPY_PIXEL_SIZE_UM", 8.0)
        recorder = MosaicRecorder(history, queue_bytes=2 * 400 * 400 * 2)
        held = threading.Event()
        handle = recorder._handle
        # The recorder is still busy with what an earlier Squid left when the acquisition's tiles come.
        monkeypatch.setattr(recorder, "_handle", lambda item: (held.wait(30), handle(item))[1])
        try:
            recorder.begin(_info(acquisition, tiles_per_time_point=10))
            for fov in range(10):
                assert recorder.add(_big(0, fov, value=500 + fov))
            assert recorder._plan.pixel_um == 8.0, "decided by the thread that hands the tiles in"
            assert recorder.tiles_reduced_by_sender >= 6
            held.set()
            recorder.end_time_point(0)
            recorder.end()
            assert recorder.flush()
            with MosaicRecord(local_record_path(history, "run_1")) as record:
                assert record.meta["local_copy_pixel_size_um"] == 8.0
                tiles = list(record.tiles(0))
                assert sorted(int(tile.image.max()) for tile in tiles) == [500 + fov for fov in range(10)]
                assert {(tile.image.shape, tile.pixel_size_um) for tile in tiles} == {((100, 100), 8.0)}
        finally:
            held.set()
            recorder.stop()

    def test_a_reduced_tile_says_what_it_covered(self, recorder, history, acquisition, monkeypatch):
        monkeypatch.setattr(mosaic_record, "LOCAL_COPY_PIXEL_SIZE_UM", 8.0)
        tile = RecordTile(0, "A1", 0, "BF", 10.0, 10.0, 2.0, np.full((102, 102), 7, np.uint16))
        small = mosaic_record.reduce_tile(tile, 8.0)
        assert small.footprint_um == (204.0, 204.0) and small.image.shape[0] * 8.0 != 204.0, "25.5 pixels is not kept"
        assert mosaic_record.reduce_tile(tile, 2.0) is tile and tile.footprint_um is None

        recorder.begin(_info(acquisition))
        recorder.add(tile)
        recorder.end_time_point(0)
        recorder.end()
        assert recorder.flush()
        local_copy = local_record_path(history, "run_1")
        with MosaicRecord(local_copy) as record:
            assert [(t.pixel_size_um, t.footprint_um) for t in record.tiles(0)] == [(8.0, (204.0, 204.0))]
            assert [t.footprint_um for t in record.tiles(0, pixels=False)] == [(204.0, 204.0)]
        with MosaicRecord(export_path(str(acquisition), 0)) as record:
            assert [(t.pixel_size_um, t.footprint_um) for t in record.tiles(0)] == [(2.0, None)]
        tiles, _, _ = read_tiles(str(local_copy), 0)
        assert _input_from(tiles[0], 2.0).footprint_um == (204.0, 204.0)

        # A record written before tiles said so is read as before.
        connection = sqlite3.connect(str(local_copy))
        connection.execute("ALTER TABLE tile DROP COLUMN footprint_h_um")
        connection.execute("ALTER TABLE tile DROP COLUMN footprint_w_um")
        connection.commit()
        connection.close()
        with MosaicRecord(local_copy) as record:
            assert [(t.image.shape, t.footprint_um) for t in record.tiles(0)] == [(small.image.shape, None)]

    def test_what_only_the_local_copy_has_lies_where_and_as_it_did(self, history, tmp_path, monkeypatch):
        """A tile whose detail was not recorded is shown from the local copy: in its place among the others (over
        the ones acquired before it, under the ones after), and covering what it covered."""
        monkeypatch.setattr(mosaic_record, "LOCAL_COPY_PIXEL_SIZE_UM", 8.0)
        folder = tmp_path / "data" / "a"
        (folder / "0").mkdir(parents=True)
        recorder = MosaicRecorder(history)
        live, again, coarse = MosaicIngest(recorder=recorder), MosaicIngest(), MosaicIngest()
        try:
            live.submit_run_start()
            live.submit_begin(_info(folder, entry_id="a"))
            for fov, value in enumerate(
                (100, 200, 300)
            ):  # 102 pixels wide (25.5 of the local copy's), half over each other
                image = np.full((102, 102), value, np.uint16)
                live.submit_tile(_update(image, x_mm=10.0 + 0.1 * fov, fov=fov, region="R"), 2.0)
            live.submit_timepoint_end(0, str(folder))
            live.submit_end()
            assert live.flush() and recorder.flush()
            shown = live.take()[0]
            theirs = _everything(shown)["BF"]

            # The detail of the second tile was not recorded (the disk was behind).
            connection = sqlite3.connect(export_path(str(folder), 0))
            connection.execute("UPDATE tile SET pixels=NULL, codec=NULL WHERE fov=1")
            connection.commit()
            connection.close()

            sources = [("a", str(folder))]

            def plan_for(folder, entry_id, detail):
                return replay_plan(history, entry_id, folder, detail)

            result = replay_sources(sources, again, plan_for, 2.0, replay=again.begin_replay())
            assert again.flush()
            back = again.take()[0]
            assert result["tiles"] == 3 and result["detail_tiles"] == 3 and not result["stopped"]
            assert back.bounds == shown.bounds
            np.testing.assert_array_equal(_everything(back)["BF"], theirs)

            shutil.rmtree(folder)  # and from the local copy alone
            result = replay_sources(sources, coarse, plan_for, 2.0, replay=coarse.begin_replay())
            assert coarse.flush()
            low = coarse.take()[0]
            assert result["tiles"] == 3 and result["detail_tiles"] == 0
            assert low.bounds == shown.bounds
            np.testing.assert_array_equal(_everything(low)["BF"], theirs)
        finally:
            for ingest in (live, again, coarse):
                ingest.stop()
            recorder.stop()

    def test_a_record_with_nothing_to_show_changes_nothing_in_the_mosaic(self, recorder, history):
        recorder.begin(_info())
        recorder.set_meta(plate={"rows": 2, "cols": 3})
        recorder.add(replace_image(_tile(0, 0), None))
        recorder.end()
        assert recorder.flush()

        class Ingest:
            said = []

            def replay_number(self):
                return 1

            def submit_plate_layout(self, plate, replay=None):
                self.said.append("plate")

            def submit_recorded(self, tile, should_stop=None, replay=None):
                self.said.append("tile")
                return True

        count, meta = mosaic_ingest.replay_file(local_record_path(history, "run_1"), 0, Ingest())
        assert count == 0 and meta.get("plate") and Ingest.said == [], "its plate is laid out with its first tile"

    def test_the_view_file_is_written_by_a_thread_of_its_own_and_the_latest_wins(self, history, monkeypatch):
        writer = mosaic_record.ViewFileWriter()
        held, written = threading.Event(), []
        write = mosaic_record.write_view_file

        def slow(directory, shown, restorable):
            held.wait(30)
            written.append(list(shown))
            write(directory, shown, restorable)

        monkeypatch.setattr(mosaic_record, "write_view_file", slow)
        started = time.perf_counter()
        for number in range(20):
            writer.save(history, [(f"run_{number}", "")], [("old", "d")])
        assert time.perf_counter() - started < 0.5, "saving waits for no disk"
        assert not writer.flush(0.05)
        held.set()
        assert writer.close()
        assert read_view_file(history) == ([("run_19", "")], [("old", "d")])
        assert written[-1] == [("run_19", "")] and len(written) <= 2, "what was overtaken is not written"
        writer.save(history, [], [])  # closed: nothing more
        assert read_view_file(history) == ([("run_19", "")], [("old", "d")])


def replace_image(tile, image):
    import dataclasses

    return dataclasses.replace(tile, image=image)


class TestDoneWaitsForTheImages:
    """The acquisition's images are saved behind it, by other processes. A folder's .done is not written before
    they are: on seeing it another program may upload the folder and take it away."""

    def test_done_is_written_when_the_copy_is_in_and_the_images_are_saved(self, recorder, history, acquisition):
        from concurrent.futures import Future

        folder = acquisition / "0"
        images_saved = Future()
        done = DoneFile(folder).wait_for(images_saved)
        recorder.begin(_info(acquisition))
        recorder.add(_tile(0, 0))
        recorder.end_time_point(0, done=done)
        assert recorder.flush(), "the record does not wait for the images"
        assert os.path.isfile(export_path(str(acquisition), 0))
        assert done.released and done.held and not done.written and not (folder / ".done").exists()
        images_saved.set_result(True)
        assert done.written and (folder / ".done").exists() and not done.held

        # The other way round: the images are saved first, the copy comes later.
        folder = acquisition / "1"
        saved = Future()
        saved.set_result(True)
        done = DoneFile(folder).wait_for(saved)
        assert not done.held and not done.written
        recorder.add(_tile(1, 0))
        recorder.end_time_point(1, done=done)
        assert recorder.flush() and done.written and (folder / ".done").exists()

    def test_the_time_the_copy_is_given_is_not_the_images(self, acquisition, monkeypatch):
        """A marker that falls due stops the mosaic record's copy. It does not put the .done in a folder whose
        images are still being saved."""
        from concurrent.futures import Future

        monkeypatch.setattr(DoneFile, "GRACE_S", 0.05)
        folder = acquisition / "0"
        images_saved, also_saved = Future(), Future()
        done = DoneFile(folder).wait_for(images_saved).wait_for(also_saved)
        done.claim()
        done.write_after(0.05)
        assert _wait(lambda: done.released, 5), "a copy into the folder stops"
        time.sleep(0.2)
        assert not done.written and not (folder / ".done").exists()
        images_saved.set_result(True)
        assert not done.written, "asked to wait twice (the folder was asked about twice): both are waited for"
        also_saved.set_result(True)
        assert done.written and (folder / ".done").exists()

    @pytest.mark.parametrize("asked_first", [True, False])
    def test_a_folder_whose_images_were_not_saved_gets_no_done(self, acquisition, asked_first):
        """The process that saves them ended first. The folder is not complete, and is never said to be."""
        from concurrent.futures import Future

        folder = acquisition / "0"
        images_saved = Future()
        done = DoneFile(folder).wait_for(images_saved)
        if asked_first:
            done.write()
        images_saved.set_result(False)
        assert not done.write() and not done.written and not (folder / ".done").exists()
        assert done.incomplete and done.settled.result(0) is False, "nothing more will be done about it"

    def test_a_view_that_was_not_saved_does_not_keep_the_done_back(self, acquisition):
        """The view saved into the folder is an extra: its future is done with None, made or not."""
        from concurrent.futures import Future

        view_saved = Future()
        done = DoneFile(acquisition / "0").wait_for(view_saved)
        done.write()
        view_saved.set_result(None)
        assert done.written and not done.incomplete

    def test_the_acquisition_gets_no_done_when_one_of_its_time_points_got_none(self, acquisition, monkeypatch):
        """Its marker says that everything in the folder is there, the folders in it included."""
        monkeypatch.setattr(DoneFile, "RETRY_WAITS_S", (0.02,))

        def refused(folder):
            raise PermissionError("the share is away")

        time_point = DoneFile(acquisition / "0", refused)
        whole = DoneFile(acquisition).wait_for(time_point.settled)
        whole.write()
        time_point.write()
        assert time_point.settled.result(5) is False
        assert _wait(lambda: whole.settled.done(), 5) and whole.settled.result(0) is False
        assert not whole.written and not (acquisition / ".done").exists()


class TestTheLocalCopyOfARun:
    def test_it_starts_from_the_pixel_size_the_acquisition_started_with(self, history, acquisition, monkeypatch):
        """Not from a setting read later, and not from a fixed 8 um."""
        assert DEFAULT_LOCAL_COPY_PIXEL_SIZE_UM is None, "as Squid runs it: no fixed pixel size of its own"
        monkeypatch.setattr(mosaic_record, "LOCAL_COPY_PIXEL_SIZE_UM", DEFAULT_LOCAL_COPY_PIXEL_SIZE_UM)
        recorder = MosaicRecorder(history)
        try:
            recorder.begin(_info(acquisition, target_pixel_size_um=5.0, tiles_per_time_point=1))
            assert recorder.add(_tile(0, 0))  # a tile of 2 um, as one that was handed in finer than the target
            recorder.end_time_point(0)
            recorder.end()
            assert recorder.flush()
            with MosaicRecord(local_record_path(history, "run_1")) as record:
                assert record.meta.get("local_copy_pixel_size_um") == 5.0
                (tile,) = list(record.tiles(0))
                assert tile.pixel_size_um == 5.0
        finally:
            recorder.stop()
