"""The mosaic an acquisition leaves on disk: what is written is what was on screen, it survives the
acquisition's folder being taken away, a crash and a disk that cannot keep up, and nothing here ever makes the
acquisition wait."""

import os
import shutil
import sqlite3
import threading
import time

import numpy as np
import pytest

import control._def
from control.core import mosaic_record
from control.core.mosaic_ingest import MosaicIngest, replay_record
from control.core.mosaic_record import (
    COMPLETE,
    PARTIAL,
    MosaicRecord,
    MosaicRecorder,
    RecordTile,
    RunInfo,
    export_path,
    find_record,
    local_record_path,
)
from control.core.multi_point_utils import MosaicTileUpdate, PlateViewInit

TILE = 100


@pytest.fixture(autouse=True)
def _two_micron_target(monkeypatch):
    monkeypatch.setattr(control._def, "MOSAIC_VIEW_TARGET_PIXEL_SIZE_UM", 2.0)
    monkeypatch.setattr(control._def, "MOSAIC_Z_PROJECTION", control._def.ZProjectionMode.MIP)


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

    def test_this_computer_keeps_the_latest_complete_time_point_and_what_follows_it(
        self, recorder, history, acquisition
    ):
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
            assert status == {0: (COMPLETE, False), 1: (COMPLETE, True), 2: (PARTIAL, True)}
            assert record.best_time_point() == 1
            assert record.tile_count(0) == 0 and record.tile_count(1) == 2 and record.tile_count(2) == 1
        for time_point, tiles in ((0, 2), (1, 2), (2, 1)):  # every time point is in the acquisition's folder
            with MosaicRecord(export_path(str(acquisition), time_point)) as record:
                assert len(list(record.tiles(time_point))) == tiles
                assert [info.time_point for info in record.time_points()] == [time_point]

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

    def test_a_time_point_whose_folder_was_taken_away_is_kept_here(self, recorder, history, acquisition):
        recorder.begin(_info(acquisition))
        recorder.add(_tile(0, 0))
        shutil.rmtree(acquisition / "0")  # uploaded and removed before the mosaic was copied into it
        recorder.end_time_point(0)
        recorder.add(_tile(1, 0))
        recorder.end_time_point(1)
        recorder.flush()
        with MosaicRecord(local_record_path(history, "run_1")) as record:
            exports = {info.time_point: (info.export, info.kept) for info in record.time_points()}
            assert exports == {0: ("failed", True), 1: ("done", True)}
            assert record.tile_count(0) == 1
        assert not (acquisition / "0").exists(), "a folder that was moved away is not made again"
        # The folder is back by the end of the acquisition (a drive that was away): the copy is made then.
        (acquisition / "0").mkdir()
        recorder.end()
        recorder.flush()
        assert os.path.isfile(export_path(str(acquisition), 0))
        with MosaicRecord(local_record_path(history, "run_1")) as record:
            assert {i.time_point: (i.export, i.kept) for i in record.time_points()} == {
                0: ("done", False),
                1: ("done", True),
            }

    def test_a_disk_that_cannot_keep_up_costs_pixels_and_never_time(self, history, monkeypatch):
        recorder = MosaicRecorder(history, queue_bytes=3 * TILE * TILE * 2)
        held = threading.Event()
        add = mosaic_record._Run.add

        def slow(run, tile, with_pixels):
            held.wait(30)
            return add(run, tile, with_pixels)

        monkeypatch.setattr(mosaic_record._Run, "add", slow)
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
                assert info.status == PARTIAL and info.recorded + info.missing == 20 and info.missing >= 16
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
            assert [(i.status, i.export) for i in record.time_points()] == [(COMPLETE, "done"), (PARTIAL, None)]
        assert os.path.isfile(export_path(str(acquisition), 0))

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
        # Time point 0 is no longer on this computer: its copy in the acquisition's folder is.
        assert find_record(history, "run_1", str(acquisition), time_point=0) == export_path(str(acquisition), 0)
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
    wanders by a pixel, two time points; then half of a third that is aborted."""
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
                                x_mm=x0 + 0.1 + fx * 0.18 + (0.002 if z == 1 else 0.0),  # overlapping, wandering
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
                    (0, COMPLETE, False),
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
            expected = _everything(at_time_point[1])
            assert set(expected) == {"BF", "DAPI"} and all(image.any() for image in expected.values())
            for name, image in _everything(rebuilt).items():
                np.testing.assert_array_equal(image, expected[name])
            assert rebuilt.plate_layout() == at_time_point[1].plate_layout()

            # Time point 0 is no longer on this computer: it is in the acquisition's folder.
            again.submit_clear()
            with MosaicRecord(find_record(history, "run_1", str(acquisition), time_point=0)) as record:
                assert replay_record(record, 0, again) == 16
            again.flush()
            for name, image in _everything(again.take()[0]).items():
                np.testing.assert_array_equal(image, _everything(at_time_point[0])[name])

            # The aborted time point on top of the one before, as it was on screen at the end.
            with MosaicRecord(path) as record:
                again.submit_clear()
                replay_record(record, 1, again)
                replay_record(record, 2, again)
            again.flush()
            for name, image in _everything(again.take()[0]).items():
                np.testing.assert_array_equal(image, _everything(shown)[name])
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
            assert not state.channels and len(markers) == 1
            with MosaicRecord(local_record_path(history, "run_1")) as record:
                assert [(int(t.image.max()), t.z_planes) for t in record.tiles(0)] == [(300, 3)]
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

    def late(*args):
        held.wait(30)  # the copy for the acquisition's folder only gets its turn after the folder is gone
        return exports(*args)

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
                (0, COMPLETE, "failed", True),
                (1, PARTIAL, "done", True),
            ]
            assert record.best_time_point() == 0
            assert replay_record(record, record.best_time_point(), again) == 2
        again.flush()
        image = _everything(again.take()[0])["BF"]
        assert set(np.unique(image)) == {0, 1001, 2001}
    finally:
        again.stop()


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


class TestBudget:
    """This computer keeps the records within what was set for them by keeping the oldest at 8 um. Nothing is
    deleted, and the copies in the acquisitions' folders are not touched."""

    @staticmethod
    def _record(recorder, entry_id, folder=None, tiles=6):
        rng = np.random.default_rng(1)
        recorder.begin(_info(folder, entry_id=entry_id))
        for fov in range(tiles):
            image = rng.integers(0, 4000, (400, 400)).astype(np.uint16)
            recorder.add(RecordTile(0, "A1", fov, "BF", 10.0 + fov, 10.0, 2.0, image, well_origin_mm=(9.0, 9.0)))
        recorder.end_time_point(0)
        recorder.end()
        assert recorder.flush()

    def test_the_oldest_records_are_reduced_until_they_fit(self, history, acquisition):
        recorder = MosaicRecorder(history)
        try:
            for entry_id in ("first", "second", "third"):
                self._record(recorder, entry_id, acquisition if entry_id == "first" else None)
                os.utime(local_record_path(history, entry_id), (1000.0 + len(entry_id),) * 2)  # 5, 6 and 5 letters
            os.utime(local_record_path(history, "third"), (2000.0, 2000.0))
            sizes = {name: os.path.getsize(local_record_path(history, name)) for name in ("first", "second", "third")}
            copy_size = os.path.getsize(export_path(str(acquisition), 0))

            total, compacted = mosaic_record.enforce_budget(history, sum(sizes.values()) + 1)
            assert (total, compacted) == (sum(sizes.values()), []), "within the budget: nothing is touched"

            budget = sizes["second"] + sizes["third"] + sizes["first"] // 4
            total, compacted = mosaic_record.enforce_budget(history, budget)
            assert [os.path.basename(path) for path in compacted] == ["first.mosaic.sqlite"]
            assert total == sum(os.path.getsize(local_record_path(history, name)) for name in sizes)
            assert os.path.getsize(local_record_path(history, "first")) < sizes["first"] / 8
            assert os.path.getsize(local_record_path(history, "third")) == sizes["third"]
            with MosaicRecord(local_record_path(history, "first")) as record:
                tiles = list(record.tiles(0))
                assert len(tiles) == 6 and {t.image.shape for t in tiles} == {(100, 100)}
                assert {t.pixel_size_um for t in tiles} == {8.0} and tiles[2].x_mm == 12.0
                assert tiles[0].well_origin_mm == (9.0, 9.0) and record.meta["compacted_pixel_um"] == 8.0
                assert record.time_points()[0].status == COMPLETE and record.meta["finished"] is True
                # It still opens as a mosaic, where it was on the stage.
                again = MosaicIngest()
                try:
                    assert replay_record(record, 0, again) == 6
                    again.flush()
                    state = again.take()[0]
                    assert state.bounds == (4800, 5200, 4800, 7700) and _everything(state)["BF"].any()
                finally:
                    again.stop()
            assert os.path.getsize(export_path(str(acquisition), 0)) == copy_size
            assert sorted(os.listdir(history / "mosaics")) == [
                f"{n}.mosaic.sqlite" for n in ("first", "second", "third")
            ]

            # A budget that nothing can meet: everything is reduced once, and nothing is removed.
            total, compacted = mosaic_record.enforce_budget(history, 1)
            assert len(compacted) == 2 and total > 1
            assert mosaic_record.enforce_budget(history, 1) == (total, [])
            assert len(os.listdir(history / "mosaics")) == 3
        finally:
            recorder.stop()

    def test_a_record_being_written_or_read_is_left_alone(self, history):
        recorder = MosaicRecorder(history)
        try:
            self._record(recorder, "old")
            recorder.begin(_info(entry_id="running"))
            recorder.add(_tile(0, 0))
            assert recorder.flush()
            running = local_record_path(history, "running")
            size = os.path.getsize(local_record_path(history, "old"))
            with MosaicRecord(local_record_path(history, "old")) as reader:  # the Gallery has it open
                total, compacted = mosaic_record.enforce_budget(history, 1, skip=[running])
                assert compacted == [] and len(list(reader.tiles(0))) == 6
            assert os.path.getsize(local_record_path(history, "old")) == size
            assert not [name for name in os.listdir(history / "mosaics") if name.endswith(".compacting")]
            recorder.end()
            assert recorder.flush()
        finally:
            recorder.stop()

    def test_the_recorder_holds_the_budget_when_an_acquisition_ends_and_not_while_one_runs(self, history):
        events = []
        recorder = MosaicRecorder(history, budget_bytes=lambda: 400_000, listener=lambda e, d: events.append((e, d)))
        try:
            self._record(recorder, "one")
            deadline = time.monotonic() + 20
            while not [d for e, d in events if e == "budget"] and time.monotonic() < deadline:
                time.sleep(0.02)
            (budget,) = [d for e, d in events if e == "budget"]
            assert budget["compacted"] == 1 and budget["over"] is False
            with MosaicRecord(local_record_path(history, "one")) as record:
                assert record.meta["compacted_pixel_um"] == 8.0

            events.clear()
            recorder.begin(_info(entry_id="two"))
            recorder.check_budget()  # asked for in the middle of an acquisition: not now
            recorder.add(_tile(0, 0))
            assert recorder.flush() and recorder._budget_thread is not None and not recorder._budget_thread.is_alive()
            assert not [e for e, _ in events if e == "budget"]
            recorder.end()
            assert recorder.flush()
        finally:
            recorder.stop()
