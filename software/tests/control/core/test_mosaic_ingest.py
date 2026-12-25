"""The thread that brings frames into the mosaic: it never holds up whoever hands a frame in, it deals with
what it is given in order, and what it publishes can be read from another thread while it goes on writing."""

import threading
import time

import numpy as np
import pytest

import control._def
from control.core import mosaic_ingest
from control.core.mosaic_ingest import (
    ChannelSource,
    MosaicIngest,
    MosaicModel,
    OverviewPlan,
    TileInput,
    _input_from,
    overview_pixel_sizes_for,
)
from control.core.mosaic_record import RecordTile, reduce_tile
from control.core.multi_point_utils import MosaicTileUpdate, PlateViewInit

TILE = 100  # tile side in pixels; at the 2 um target that is 0.2 mm


def _update(value, x_mm=10.0, y_mm=10.0, channel="BF", shape=(TILE, TILE), **extra):
    return MosaicTileUpdate(image=np.full(shape, value, np.uint16), x_mm=x_mm, y_mm=y_mm, channel_name=channel, **extra)


def _region(source, channel="BF", x_mm=10.0, y_mm=10.0, level=0):
    """The pixels of one tile-sized square, centred where ``_update`` puts its tile: of a state's channel, or
    of anything with ``read``. On a coarser level, only the pixels that lie wholly inside the square."""
    if hasattr(source, "channels"):
        source = source.channels[channel]
    row, col = int(y_mm / 0.002) - TILE // 2, int(x_mm / 0.002) - TILE // 2
    step = 1 << level
    return source.read(level, -(-row // step), (row + TILE) // step, -(-col // step), (col + TILE) // step)


@pytest.fixture(autouse=True)
def _two_micron_target(monkeypatch):
    monkeypatch.setattr(control._def, "MOSAIC_VIEW_TARGET_PIXEL_SIZE_UM", 2.0)


@pytest.fixture
def ingest():
    ingest = MosaicIngest()
    yield ingest
    ingest.stop()


class _Gate:
    """Holds the ingestion thread at its next tile until opened."""

    def __init__(self, ingest, monkeypatch):
        self.open = threading.Event()
        self.reached = threading.Event()
        add_tile = ingest._model.add_tile

        def gated(tile):
            self.reached.set()
            assert self.open.wait(30)
            return add_tile(tile)

        monkeypatch.setattr(ingest._model, "add_tile", gated)


class TestOrder:
    def test_a_tile_is_there_after_a_flush(self, ingest):
        assert ingest.submit_tile(_update(700), 2.0)
        assert ingest.flush()
        state, dirty, markers = ingest.take()
        assert np.all(_region(state) == 700)
        assert state.pixel_size_mm == pytest.approx(0.002) and state.dtype == np.uint16
        assert dirty == {"BF": [(4950, 5050, 4950, 5050)]} and markers == []
        assert ingest.backlog() == (0, 0)

    def test_what_is_handed_in_is_dealt_with_in_the_order_it_came(self, ingest):
        ingest.submit_tile(_update(100, channel="before"), 2.0)
        ingest.submit_clear()
        ingest.submit_tile(_update(200, channel="after"), 2.0)
        ingest.flush()
        state, _, _ = ingest.take()
        assert list(state.channels) == ["after"] and state.layers_epoch == 1

    def test_a_marker_gets_the_mosaic_exactly_as_it_was_at_its_place(self, ingest, monkeypatch):
        gate = _Gate(ingest, monkeypatch)  # so that everything is handed in before anything is dealt with
        ingest.submit_tile(_update(100), 2.0)
        ingest.submit_marker(("timepoint", 0, "run"))
        ingest.submit_tile(_update(200), 2.0)  # the next time point writes the same place
        ingest.submit_tile(_update(200, x_mm=11.0), 2.0)
        gate.open.set()
        ingest.flush()
        state, _, markers = ingest.take()
        assert [payload for payload, _ in markers] == [("timepoint", 0, "run")]
        at_marker = markers[0][1]
        assert np.all(_region(at_marker) == 100) and not _region(at_marker, x_mm=11.0).any()
        assert np.all(_region(at_marker, level=3) == 100), "every level is of the same moment"
        assert np.all(_region(state) == 200) and np.all(_region(state, x_mm=11.0) == 200)

    def test_a_plate_layout_ahead_of_the_tiles_lays_the_wells_out(self, ingest):
        init = PlateViewInit(
            num_rows=2,
            num_cols=3,
            well_slot_shape=(200, 200),
            fov_grid_shape=(2, 2),
            well_ids=["A1"],
            well_slot_size_mm=(0.4, 0.4),
            well_origins_mm={"A1": (10.0, 10.0)},
        )
        ingest.submit_plate_layout(init)
        ingest.submit_tile(
            _update(300, 10.1, 10.1, well_id="A1", well_row=0, well_col=0, well_origin_mm=(10.0, 10.0)), 2.0
        )
        ingest.flush()
        state, _, _ = ingest.take()
        layout = state.plate_layout()
        assert layout.slot_shape == (210, 210) and state.latest_tile_in_plate
        assert np.all(layout.read(state.channels["BF"], 0, 5, 105, 5, 105) == 300)

        # The same plate again keeps the tiles, and so does a scan of other wells of it.
        ingest.submit_plate_layout(init)
        ingest.flush()
        assert _region(ingest.take()[0], x_mm=10.1, y_mm=10.1).any()
        ingest.submit_plate_layout(
            PlateViewInit(
                num_rows=2,
                num_cols=3,
                well_slot_shape=(200, 200),
                fov_grid_shape=(1, 1),
                well_ids=["B2"],
                well_slot_size_mm=(0.2, 0.2),
                well_origins_mm={"B2": (19.0, 19.0)},
            )
        )
        ingest.flush()
        state, _, _ = ingest.take()
        assert _region(state, x_mm=10.1, y_mm=10.1).any()
        assert state.plate.slot_size_mm == (0.4, 0.4) and state.plate.scan_size_mm == (0.2, 0.2)
        # B2's slot is centred on its scan: it starts 0.1 mm before the scan does.
        assert state.well_origins_mm == {"A1": (10.0, 10.0), "B2": pytest.approx((18.9, 18.9))}

        # A1 scanned 1 mm from where it was: the plate has moved, and what is stored is of other places.
        moved = PlateViewInit(
            num_rows=2,
            num_cols=3,
            well_slot_shape=(200, 200),
            fov_grid_shape=(2, 2),
            well_ids=["A1"],
            well_slot_size_mm=(0.4, 0.4),
            well_origins_mm={"A1": (11.0, 10.0)},
        )
        ingest.submit_plate_layout(moved)
        ingest.flush()
        state, dirty, _ = ingest.take()
        assert not _region(state, x_mm=10.1, y_mm=10.1).any() and dirty == {"BF": None}
        assert state.well_origins_mm == {"A1": (11.0, 10.0)}

    @staticmethod
    def _plate(origin=(10.0, 10.0), wells=("A1",), **extra):
        return PlateViewInit(
            num_rows=2,
            num_cols=3,
            well_slot_shape=(200, 200),
            fov_grid_shape=(2, 2),
            well_ids=list(wells),
            well_slot_size_mm=(0.4, 0.4),
            well_origins_mm={well: origin for well in wells},
            **extra,
        )

    def _scan_a1(self, ingest, plate):
        ingest.submit_plate_layout(plate)
        ingest.submit_tile(
            _update(300, 10.1, 10.1, well_id="A1", well_row=0, well_col=0, well_origin_mm=(10.0, 10.0)), 2.0
        )
        ingest.flush()
        assert _region(ingest.take()[0], x_mm=10.1, y_mm=10.1).any()

    def test_how_far_a_well_moved_is_measured_across_both_axes(self, ingest):
        """8 um along x and 8 um along y is 11 um: over the 10 um that tells a moved plate."""
        self._scan_a1(ingest, self._plate())
        ingest.submit_plate_layout(self._plate(origin=(10.007, 10.007)))  # 9.9 um: the same plate
        ingest.flush()
        assert _region(ingest.take()[0], x_mm=10.1, y_mm=10.1).any()
        # From where the well is now scanned, 8 um further along each axis.
        ingest.submit_plate_layout(self._plate(origin=(10.015, 10.015)))
        ingest.flush()
        assert not _region(ingest.take()[0], x_mm=10.1, y_mm=10.1).any()

    def test_a_plate_with_as_many_wells_and_another_spacing_is_another_plate(self, ingest):
        self._scan_a1(ingest, self._plate(well_spacing_mm=(9.0, 9.0)))
        # Other wells of the same plate: what is there stays.
        ingest.submit_plate_layout(self._plate(origin=(19.0, 19.0), wells=("B2",), well_spacing_mm=(9.0, 9.0)))
        ingest.flush()
        assert _region(ingest.take()[0], x_mm=10.1, y_mm=10.1).any()
        # Another plate of 2 x 3 wells, 4.5 mm apart, of which a well not scanned before is scanned: no well
        # is seen to have moved, and still nothing that is stored is of this plate.
        ingest.submit_plate_layout(self._plate(origin=(14.5, 10.0), wells=("A3",), well_spacing_mm=(4.5, 4.5)))
        ingest.flush()
        state = ingest.take()[0]
        assert not _region(state, x_mm=10.1, y_mm=10.1).any() and list(state.well_origins_mm) == ["A3"]


class TestNeverInTheWay:
    def test_handing_a_frame_in_does_not_wait_for_the_mosaic(self, ingest, monkeypatch):
        gate = _Gate(ingest, monkeypatch)
        frame = _update(100, shape=(3000, 3000))
        started = time.perf_counter()
        for _ in range(5):
            assert ingest.submit_tile(frame, 0.376)
        assert time.perf_counter() - started < 0.5, "five frames handed in while the mosaic is stuck"
        assert gate.reached.wait(5)
        gate.open.set()

    def test_the_frames_that_wait_are_bounded_in_memory(self, monkeypatch):
        frame_bytes = 3000 * 3000 * 2
        # Room for three full frames, then for four shrunk to the 2 um grid (564 px a side).
        ingest = MosaicIngest(raw_backlog_bytes=3 * frame_bytes, reduced_backlog_bytes=4 * 564 * 564 * 2)
        try:
            gate = _Gate(ingest, monkeypatch)
            accepted = [
                ingest.submit_tile(_update(100 + n, x_mm=10.0 + 1.2 * n, shape=(3000, 3000)), 0.376) for n in range(12)
            ]
            raw_bytes, reduced_bytes = ingest.backlog()
            assert raw_bytes <= 3 * frame_bytes and reduced_bytes <= 4 * 564 * 564 * 2
            # Three wait whole, four shrunk by the thread that handed them in, the rest are left out.
            assert accepted == [True] * 7 + [False] * 5
            assert (ingest.tiles_received, ingest.tiles_reduced_by_sender, ingest.tiles_dropped) == (12, 4, 5)

            gate.open.set()
            ingest.flush()
            state, _, _ = ingest.take()
            store = state.channels["BF"]
            centres = [int(store.read(0, 5000, 5001, 5000 + 600 * n, 5001 + 600 * n)[0, 0]) for n in range(12)]
            assert centres == [100 + n for n in range(7)] + [0] * 5
            assert ingest.backlog() == (0, 0)
            assert ingest.submit_tile(_update(999, x_mm=40.0, shape=(3000, 3000)), 0.376), "caught up: frames fit again"
        finally:
            ingest.stop()

    def test_a_frame_that_cannot_be_shrunk_gives_its_room_back(self, monkeypatch):
        """The room is taken before the work. Kept, it would count as an acquisition's frame that waits, and
        nothing would be read back from a record any more until Squid is started again."""
        ingest = MosaicIngest(raw_backlog_bytes=1)
        held = threading.Event()
        add_tile = ingest._model.add_tile
        monkeypatch.setattr(ingest._model, "add_tile", lambda tile: (held.wait(30), add_tile(tile))[1])

        def fail(*args):
            raise MemoryError("no room for the shrunk frame")

        try:
            assert ingest.submit_tile(_update(100), 1.0)  # fills the backlog of full frames
            with monkeypatch.context() as patch:
                patch.setattr(mosaic_ingest, "resample_tile_to_pixel_size", fail)
                with pytest.raises(MemoryError):
                    ingest.submit_tile(_update(200, x_mm=12.0), 1.0)
            assert ingest.backlog()[1] == 0
        finally:
            held.set()
            ingest.stop()

    def test_one_frame_that_cannot_be_brought_in_does_not_end_the_mosaic(self, ingest, monkeypatch):
        add_tile = ingest._model.add_tile
        monkeypatch.setattr(
            ingest._model,
            "add_tile",
            lambda tile: (
                (_ for _ in ()).throw(RuntimeError("bad frame")) if tile.channel_name == "bad" else add_tile(tile)
            ),
        )
        ingest.submit_tile(_update(100, channel="bad"), 2.0)
        ingest.submit_tile(_update(200), 2.0)
        assert ingest.flush()
        state, _, _ = ingest.take()
        assert list(state.channels) == ["BF"] and np.all(_region(state) == 200)
        assert ingest.backlog() == (0, 0)


class TestTheView:
    def test_the_view_is_told_once_however_much_comes_in_until_it_looks(self, ingest):
        told = []
        ingest.set_listener(lambda: told.append(threading.current_thread().name))
        for n in range(20):
            ingest.submit_tile(_update(100 + n, x_mm=10.0 + 0.2 * n), 2.0)
            ingest.flush()
        assert told == ["MosaicIngest"]
        _, dirty, _ = ingest.take()
        assert len(dirty["BF"]) == 20
        ingest.submit_tile(_update(500), 2.0)
        ingest.flush()
        assert len(told) == 2

    def test_too_many_changes_to_list_become_the_whole_channel(self, ingest):
        for n in range(80):
            ingest.submit_tile(_update(100, x_mm=10.0 + 0.2 * n), 2.0)
        ingest.flush()
        assert ingest.take()[1] == {"BF": None}

    def test_a_listener_that_fails_does_not_end_the_mosaic(self, ingest):
        ingest.set_listener(lambda: (_ for _ in ()).throw(RuntimeError("the view is gone")))
        ingest.submit_tile(_update(100), 2.0)
        assert ingest.flush()
        assert np.all(_region(ingest.take()[0]) == 100)

    def test_a_state_can_be_read_while_tiles_go_on_being_written(self, ingest):
        """Two values written over and over on the same place: a reader sees one or the other, on every
        level, and never a mixture."""
        stop = threading.Event()

        def write():
            n = 0
            while not stop.is_set():
                ingest.submit_tile(_update(1000 if n % 2 else 3000), 2.0)
                n += 1
                if n % 8 == 0:
                    ingest.flush()

        writer = threading.Thread(target=write)
        writer.start()
        try:
            seen = set()
            deadline = time.perf_counter() + 1.0
            while time.perf_counter() < deadline:
                state, _, _ = ingest.take()
                if state is None or "BF" not in state.channels:
                    continue
                source = ChannelSource(state.channels["BF"])
                for level in (0, 1, 4):
                    pixels = np.unique(_region(source, level=level))
                    assert len(pixels) == 1 and pixels[0] in (1000, 3000)
                    seen.add(int(pixels[0]))
        finally:
            stop.set()
            writer.join()
        assert seen == {1000, 3000}


class TestStopping:
    def test_stop_deals_with_what_was_handed_in_and_refuses_what_comes_after(self, ingest):
        ingest.submit_tile(_update(100), 2.0)
        ingest.submit_marker("end")
        ingest.stop()
        state, _, markers = ingest.take()
        assert np.all(_region(state) == 100) and [payload for payload, _ in markers] == ["end"]
        assert not ingest.submit_tile(_update(200), 2.0)
        assert ingest.flush(timeout=1), "nothing to wait for"
        ingest.stop()  # twice is fine


class TestModel:
    def test_the_z_projection_keeps_the_brightest_plane(self):
        model = MosaicModel()

        def plane(value, combine):
            model.add_tile(
                TileInput(
                    image=np.full((TILE, TILE), value, np.uint16),
                    x_mm=10.0,
                    y_mm=10.0,
                    channel_name="BF",
                    source_pixel_size_um=2.0,
                    target_pixel_size_um=2.0,
                    combine=combine,
                )
            )

        plane(500, "replace")
        plane(900, "max")
        plane(300, "max")
        state, _ = model.publish()
        assert np.all(_region(state) == 900)
        plane(200, "replace")  # the first plane of the next time point
        assert np.all(_region(model.publish()[0]) == 200)

    def test_a_channel_not_written_keeps_its_snapshot(self):
        model = MosaicModel()
        for channel in ("A", "B"):
            model.add_tile(
                TileInput(
                    image=np.full((TILE, TILE), 100, np.uint16),
                    x_mm=10.0,
                    y_mm=10.0,
                    channel_name=channel,
                    source_pixel_size_um=2.0,
                    target_pixel_size_um=2.0,
                )
            )
        first, _ = model.publish()
        model.add_tile(
            TileInput(
                image=np.full((TILE, TILE), 200, np.uint16),
                x_mm=10.0,
                y_mm=10.0,
                channel_name="B",
                source_pixel_size_um=2.0,
                target_pixel_size_um=2.0,
            )
        )
        second, rects = model.publish()
        assert second.channels["A"] is first.channels["A"] and second.channels["B"] is not first.channels["B"]
        assert list(rects) == ["B"] and second.revision == first.revision + 1
        assert np.all(_region(first, "B") == 100) and np.all(_region(second, "B") == 200)

    def test_fields_of_view_one_frame_apart_leave_nothing_unwritten_between_them(self):
        # A scan with no overlap: 2084 x 3104 frames of 0.752 um, each a frame's height or width from the
        # next, in a 5 um mosaic. A frame is 313.43 x 466.84 mosaic pixels, so on the pixel grid the tiles
        # are 313 or 314 rows apart.
        model = MosaicModel()
        height, width, pixel_um = 2084, 3104, 0.752
        for i in range(6):
            for j in range(3):
                model.add_tile(
                    TileInput(
                        image=np.full((height, width), 1000, np.uint16),
                        x_mm=20.0 + j * width * pixel_um / 1000,
                        y_mm=10.0 + i * height * pixel_um / 1000,
                        channel_name="BF",
                        source_pixel_size_um=pixel_um,
                        target_pixel_size_um=5.0,
                    )
                )
        state, _ = model.publish()
        written = state.channels["BF"].read(0, *state.bounds) > 0
        assert written.all(), (
            f"unwritten rows {np.flatnonzero(~written.any(axis=1)).tolist()}, "
            f"columns {np.flatnonzero(~written.any(axis=0)).tolist()}"
        )

    def test_a_tile_kept_reduced_is_shown_over_the_pixels_its_full_detail_covers(self):
        # A local copy keeps the frame at 7.5 um; shown again in a 5 um mosaic it lies where the frame
        # itself would, 313.43 mosaic pixels high.
        full = RecordTile(0, "A1", 0, "BF", 20.0, 10.0, 0.752, np.full((2084, 3104), 1000, np.uint16))

        def bounds(tile):
            model = MosaicModel()
            model.add_tile(_input_from(tile, 5.0))
            return model.publish()[0].bounds

        assert bounds(reduce_tile(full, 7.5)) == bounds(full)


class TestTheOverviewPixelSize:
    """Decided when an acquisition starts, from what it plans to scan, and not changed afterwards."""

    def _plan(self, **changes):
        # Tiles over 1.2 x 2.2 mm: 600 x 1100 mosaic pixels of 2 um.
        values = dict(pixel_size_um=2.0, max_bytes=None, channels=1, itemsize=2, extent_mm=(1.2, 2.2))
        return OverviewPlan(**{**values, **changes})

    def test_the_mosaic_s_pixel_size_when_that_fits(self):
        assert overview_pixel_sizes_for(self._plan()) == {"full": 2.0}
        assert overview_pixel_sizes_for(self._plan(max_bytes=0)) == {"full": 2.0}
        assert overview_pixel_sizes_for(self._plan(max_bytes=2_000_000)) == {"full": 2.0}
        assert overview_pixel_sizes_for(self._plan(extent_mm=None)) == {}, "no plan: nothing is decided"

    @pytest.mark.parametrize(
        "changes, pixel_um",
        [
            ({}, 5.5),
            ({"itemsize": 1}, 4.0),  # 8-bit images: half the bytes
            ({"channels": 4}, 10.5),
            ({"max_bytes": 20_000}, 17.0),
            ({"pixel_size_um": 5.0, "extent_mm": (70.0, 110.0), "max_bytes": 512 * 1024**2, "channels": 6}, 13.5),
        ],
    )
    def test_as_much_coarser_as_the_limit_takes_to_half_a_micron(self, changes, pixel_um):
        plan = self._plan(**{"max_bytes": 200_000, **changes})
        assert overview_pixel_sizes_for(plan) == {"full": pixel_um}
        # It fits at that pixel size and would not at half a micron finer.
        scale = pixel_um / plan.pixel_size_um
        height, width = (plan.extent_mm[0] * 1000 / plan.pixel_size_um, plan.extent_mm[1] * 1000 / plan.pixel_size_um)
        per_pixel = plan.channels * plan.itemsize
        assert per_pixel * (height / scale) * (width / scale) <= plan.max_bytes
        finer = (pixel_um - 0.5) / plan.pixel_size_um
        assert per_pixel * (height / finer + 2) * (width / finer + 2) > plan.max_bytes

    def test_a_plate_is_sized_by_its_slots(self):
        # 2 x 3 wells, each scanned over 0.4 mm: slots of 210 px with their margin, 529 kB in all.
        plan = self._plan(max_bytes=100_000, extent_mm=(9.4, 18.4), plate=(2, 3), well_extent_mm=(0.4, 0.4))
        sizes = overview_pixel_sizes_for(plan)
        assert sizes["plate"] == 5.0  # 84 px slots: 85 kB
        assert sizes["full"] > 20  # the rectangle around wells far apart is mostly empty, and much larger
        assert overview_pixel_sizes_for(self._plan(plate=(2, 3)))["full"] == 2.0  # no size of a well: no plate

    def test_a_limit_nothing_can_meet_ends_at_one_pixel(self):
        sizes = overview_pixel_sizes_for(self._plan(max_bytes=1))
        assert 2200 <= sizes["full"] < 2400

    def test_the_model_decides_it_at_the_start_of_the_run(self):
        model = MosaicModel()
        assert model.publish()[0].run_overview_um == {}
        model.start_run(self._plan(max_bytes=200_000))
        assert model.publish()[0].run_overview_um == {"full": 5.5}
        model.add_tile(
            TileInput(
                image=np.full((TILE, TILE), 7, np.uint8),
                x_mm=10.0,
                y_mm=10.0,
                channel_name="BF",
                source_pixel_size_um=2.0,
                target_pixel_size_um=2.0,
            )
        )
        model.clear(by_hand=True)
        assert model.publish()[0].run_overview_um == {"full": 5.5}, "nothing changes it while the run goes on"
        model.start_run()
        assert model.publish()[0].run_overview_um == {}, "a run that says nothing of its plan"

    def test_it_is_sized_for_the_larger_of_the_mosaic_s_pixels_and_the_camera_s(self):
        """A run's tiles are converted to the type of the images the mosaic holds; emptied during the run,
        the mosaic takes the type of the next tile. Whichever is larger is what the overview may come to."""

        def model_holding(dtype):
            model = MosaicModel()
            model.add_tile(
                TileInput(
                    image=np.full((TILE, TILE), 7, dtype),
                    x_mm=10.0,
                    y_mm=10.0,
                    channel_name="BF",
                    source_pixel_size_um=2.0,
                    target_pixel_size_um=2.0,
                )
            )
            return model

        for held, camera_itemsize, pixel_um in ((np.uint8, 2, 5.5), (np.uint16, 1, 5.5), (np.uint8, 1, 4.0)):
            model = model_holding(held)
            model.start_run(self._plan(max_bytes=200_000, itemsize=camera_itemsize))
            assert model.publish()[0].run_overview_um == {"full": pixel_um}, (held, camera_itemsize)

    def test_the_run_s_tiles_stay_at_the_pixel_size_it_started_with(self, ingest, monkeypatch):
        ingest.submit_run_start(self._plan(max_bytes=200_000))
        monkeypatch.setattr(control._def, "MOSAIC_VIEW_TARGET_PIXEL_SIZE_UM", 4.0)  # in Preferences, mid-run
        ingest.submit_tile(_update(5), 2.0)
        assert ingest.flush()
        state, _, _ = ingest.take()
        assert state.pixel_size_mm == pytest.approx(0.002) and state.run_overview_um == {"full": 5.5}
        ingest.submit_run_start()  # the next one, which says nothing of its plan, takes the setting as it is
        ingest.submit_tile(_update(5), 2.0)
        assert ingest.flush()
        assert ingest.take()[0].pixel_size_mm == pytest.approx(0.004)

    def test_it_comes_with_the_state_of_the_run(self, ingest):
        ingest.submit_run_start(self._plan(max_bytes=200_000))
        ingest.submit_tile(_update(5), 2.0)
        assert ingest.flush()
        state, _, _ = ingest.take()
        assert state.run_overview_um == {"full": 5.5}
