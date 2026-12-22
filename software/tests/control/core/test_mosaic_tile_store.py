import threading

import numpy as np
import pytest

from control.core.mosaic_tile_store import (
    BLOCK,
    TOP_LEVEL_MAX_PX,
    EmptyLayout,
    FullLayout,
    LazyLevel,
    PlateLayout,
    TileStore,
    count_blocks,
    nearest_pixel,
    patch_top,
    tile_origin,
    top_level_for,
)


def _dense_reference(tiles, bounds, dtype=np.uint16):
    """The same tiles blitted into one dense array: what the store must read back."""
    r0, r1, c0, c1 = bounds
    canvas = np.zeros((r1 - r0, c1 - c0), dtype)
    for row, col, tile in tiles:
        canvas[row - r0 : row - r0 + tile.shape[0], col - c0 : col - c0 + tile.shape[1]] = tile
    return canvas


class TestTileStore:
    def test_reads_back_what_was_written_across_blocks(self):
        rng = np.random.default_rng(0)
        store = TileStore(np.uint16)
        tiles = [
            (10, 20, rng.integers(1, 60000, (300, 400), dtype=np.uint16)),
            (BLOCK - 5, BLOCK * 3 - 7, rng.integers(1, 60000, (50, 60), dtype=np.uint16)),
        ]
        for row, col, tile in tiles:
            store.write(row, col, tile)
        assert store.bounds == (10, 310, 20, BLOCK * 3 + 53)
        np.testing.assert_array_equal(store.read(0, *store.bounds), _dense_reference(tiles, store.bounds))
        # Nothing written here.
        assert store.read(0, 5000, 5010, 5000, 5010).sum() == 0

    def test_negative_coordinates(self):
        store = TileStore(np.uint8)
        tile = np.arange(1, 101, dtype=np.uint8).reshape(10, 10)
        assert store.write(-7, -BLOCK - 3, tile) == (-7, 3, -BLOCK - 3, -BLOCK + 7)
        np.testing.assert_array_equal(store.read(0, -7, 3, -BLOCK - 3, -BLOCK + 7), tile)
        # The row above and the column to the left stay empty: no wrap-around.
        assert store.read(0, -8, -7, -BLOCK - 3, -BLOCK + 7).sum() == 0
        assert store.read(0, -7, 3, -BLOCK - 4, -BLOCK - 3).sum() == 0

    def test_a_later_tile_replaces_and_max_keeps_the_brighter(self):
        store = TileStore(np.uint8)
        store.write(0, 0, np.full((50, 50), 100, np.uint8))
        store.write(0, 0, np.full((50, 50), 30, np.uint8), combine="max")
        assert store.read(0, 0, 50, 0, 50).min() == 100
        store.write(0, 0, np.full((50, 50), 120, np.uint8), combine="max")
        assert store.read(0, 0, 50, 0, 50).min() == 120
        store.write(0, 0, np.full((50, 50), 7, np.uint8))
        assert store.read(0, 0, 50, 0, 50).max() == 7
        with pytest.raises(ValueError):
            store.write(0, 0, np.ones((2, 2), np.uint8), combine="sum")

    @pytest.mark.parametrize("dtype", [np.uint8, np.uint16, np.float32, np.int32])
    def test_every_level_is_the_mean_of_the_one_below(self, dtype):
        rng = np.random.default_rng(1)
        store = TileStore(dtype, num_levels=5)
        # Odd offsets and sizes, two overlapping tiles, one of them at negative coordinates.
        store.write(-13, 37, rng.integers(0, 200, (91, 77)).astype(dtype))
        store.write(40, 70, rng.integers(0, 200, (33, 129)).astype(dtype))
        r0, r1, c0, c1 = -64, 128, 0, 256
        for level in range(1, 5):
            below = store.read(level - 1, 2 * (r0 >> level), 2 * (r1 >> level), 2 * (c0 >> level), 2 * (c1 >> level))
            h, w = below.shape[0] // 2, below.shape[1] // 2
            expected = below.astype(np.float64).reshape(h, 2, w, 2).mean(axis=(1, 3))
            got = store.read(level, r0 >> level, r1 >> level, c0 >> level, c1 >> level).astype(np.float64)
            assert np.abs(got - expected).max() <= 0.5 + 1e-6

    def test_a_uniform_tile_is_uniform_at_every_level(self):
        store = TileStore(np.uint16, num_levels=6)
        store.write(0, 0, np.full((512, 512), 1000, np.uint16))
        for level in range(6):
            side = 512 >> level
            assert np.all(store.read(level, 0, side, 0, side) == 1000)

    def test_rgb_tiles(self):
        store = TileStore(np.uint8, trailing_shape=(3,), num_levels=3)
        tile = np.zeros((40, 40, 3), np.uint8)
        tile[..., 0], tile[..., 1], tile[..., 2] = 200, 100, 50
        store.write(8, 8, tile)
        assert store.read(0, 0, 60, 0, 60).shape == (60, 60, 3)
        np.testing.assert_array_equal(store.read(1, 4, 24, 4, 24)[10, 10], [200, 100, 50])
        with pytest.raises(ValueError):
            store.write(0, 0, np.zeros((4, 4), np.uint8))

    def test_memory_follows_the_imaged_area_not_the_bounding_box(self):
        store = TileStore(np.uint16)
        tile = np.ones((300, 300), np.uint16)
        store.write(0, 0, tile)
        store.write(40_000, 60_000, tile)
        dense_bounding_box = 40_300 * 60_300 * 2
        assert store.nbytes < dense_bounding_box / 500

    def test_clear(self):
        store = TileStore(np.uint8)
        store.write(3, 4, np.ones((5, 5), np.uint8))
        store.clear()
        assert store.bounds is None and store.nbytes == 0
        assert store.read(0, 0, 10, 0, 10).sum() == 0

    def test_a_snapshot_does_not_see_later_writes(self):
        store = TileStore(np.uint16, num_levels=3)
        store.write(0, 0, np.full((300, 300), 10, np.uint16))
        first = store.snapshot()
        store.write(0, 0, np.full((300, 300), 20, np.uint16))
        store.write(1000, 1000, np.full((10, 10), 5, np.uint16))
        second = store.snapshot()
        store.write(0, 0, np.full((300, 300), 30, np.uint16))

        for level in range(3):
            side = 300 >> level
            assert np.all(first.read(level, 0, side, 0, side) == 10)
            assert np.all(second.read(level, 0, side, 0, side) == 20)
            assert np.all(store.read(level, 0, side, 0, side) == 30)
        assert first.bounds == (0, 300, 0, 300)
        assert first.read(0, 1000, 1010, 1000, 1010).sum() == 0
        assert second.read(0, 1000, 1010, 1000, 1010).min() == 5

    def test_a_snapshot_copies_no_pixels_until_a_block_is_written_again(self):
        store = TileStore(np.uint16, num_levels=2)
        store.write(0, 0, np.ones((BLOCK * 2, BLOCK * 2), np.uint16))
        before = {key: id(block) for key, block in store._levels[0].items()}
        snapshot = store.snapshot()
        assert {key: id(block) for key, block in snapshot._levels[0].items()} == before
        store.write(0, 0, np.full((10, 10), 9, np.uint16))  # touches block (0, 0) only
        after = {key: id(block) for key, block in store._levels[0].items()}
        assert after[(0, 0)] != before[(0, 0)]
        assert all(after[key] == before[key] for key in before if key != (0, 0))

    def test_a_snapshot_reads_consistently_while_the_store_is_written(self):
        store = TileStore(np.uint16, num_levels=2)
        store.write(0, 0, np.full((600, 600), 111, np.uint16))
        snapshot = store.snapshot()
        seen = []

        def reader():
            for _ in range(200):
                seen.append(np.unique(snapshot.read(0, 0, 600, 0, 600)).tolist())

        thread = threading.Thread(target=reader)
        thread.start()
        for value in range(200):
            store.write(0, 0, np.full((600, 600), value, np.uint16))
        thread.join()
        assert all(values == [111] for values in seen)


def test_count_blocks_predicts_what_a_store_allocates():
    rects = [(10, 310, 20, 420), (40_000, 40_300, 60_000, 60_400), (-700, -400, -900, -500), (0, 0, 5, 5)]
    store = TileStore(np.uint8)
    for r0, r1, c0, c1 in rects:
        store.write(r0, c0, np.ones((r1 - r0, c1 - c0), np.uint8))
    assert count_blocks(rects) * BLOCK * BLOCK == store.nbytes
    assert count_blocks([]) == 0


class TestFullLayout:
    def test_covers_the_bounds_on_an_aligned_window(self):
        layout = FullLayout.covering((-3, 5001, 17, 20000))
        step = 1 << layout.top_level
        assert layout.origin[0] % step == 0 and layout.origin[1] % step == 0
        assert layout.shape[0] % step == 0 and layout.shape[1] % step == 0
        assert layout.contains((-3, 5001, 17, 20000))
        assert max(layout.level_shape(layout.top_level)) <= TOP_LEVEL_MAX_PX + 1
        assert max(layout.level_shape(layout.top_level - 1)) > TOP_LEVEL_MAX_PX

    def test_nothing_to_show(self):
        layout = FullLayout.covering(None)
        assert layout.shape == (2, 2) and layout.top_level == 1 and layout.level_shape(1) == (1, 1)

    def test_a_small_canvas_still_has_two_levels(self):
        layout = FullLayout.covering((10, 47, 10, 47))
        assert layout.top_level == 1 and layout.origin == (10, 10) and layout.shape == (38, 38)

    def test_reads_every_level_through_the_window(self):
        store = TileStore(np.uint16)
        tile = np.random.default_rng(2).integers(1, 5000, (900, 1300), dtype=np.uint16)
        store.write(-400, 2600, tile)
        layout = FullLayout.covering(store.bounds)
        y, x = -400 - layout.origin[0], 2600 - layout.origin[1]
        np.testing.assert_array_equal(layout.read(store, 0, y, y + 900, x, x + 1300), tile)
        for level in range(1, layout.top_level + 1):
            h, w = layout.level_shape(level)
            row, col = layout.origin[0] >> level, layout.origin[1] >> level
            np.testing.assert_array_equal(
                layout.read(store, level, 0, h, 0, w), store.read(level, row, row + h, col, col + w)
            )

    def test_canvas_rects(self):
        layout = FullLayout(origin=(100, 200), shape=(64, 64), top_level=1)
        assert layout.canvas_rects((110, 120, 190, 230)) == [(10, 20, 0, 30)]
        assert layout.canvas_rects((0, 10, 0, 10)) == []

    def test_the_deepest_level_needed_grows_with_the_canvas(self):
        assert top_level_for(1) == 1
        assert top_level_for(TOP_LEVEL_MAX_PX * 2) == 1
        assert top_level_for(TOP_LEVEL_MAX_PX * 2 + 1) == 2
        # A 128 mm plate at 0.5 um per pixel.
        assert top_level_for(256_000) == 8


class TestPlateLayout:
    def _plate(self):
        """Two wells far apart on the stage, shown side by side in a 2 x 3 grid of 100 x 120 slots."""
        store = TileStore(np.uint16)
        a1 = np.full((100, 120), 1000, np.uint16)
        b3 = np.full((100, 120), 3000, np.uint16)
        store.write(5000, 7000, a1)
        store.write(45_000, 90_000, b3)
        layout = PlateLayout.build(2, 3, (100, 120), [(0, 0, 5000, 7000), (1, 2, 45_000, 90_000)])
        return store, layout

    def test_wells_are_packed_into_their_slots(self):
        store, layout = self._plate()
        assert layout.exact_shape == (200, 360)
        canvas = layout.read(store, 0, 0, 200, 0, 360)
        assert np.all(canvas[0:100, 0:120] == 1000)
        assert np.all(canvas[100:200, 240:360] == 3000)
        canvas[0:100, 0:120] = 0
        canvas[100:200, 240:360] = 0
        assert canvas.sum() == 0

    def test_a_slot_shows_only_its_own_window(self):
        store, layout = self._plate()
        # Signal just outside A1's window on the stage must not leak into the next slot.
        store.write(5000, 7120, np.full((100, 50), 777, np.uint16))
        canvas = layout.read(store, 0, 0, 200, 0, 360)
        assert not np.any(canvas == 777)

    def test_coarse_levels_show_each_well_within_a_pixel_of_its_slot(self):
        store, layout = self._plate()
        level = 2
        h, w = layout.level_shape(level)
        canvas = layout.read(store, level, 0, h, 0, w)
        assert np.all(canvas[1:24, 1:29] == 1000)
        assert np.all(canvas[26:49, 61:89] == 3000)
        assert canvas[1:24, 31:59].sum() == 0

    def test_canvas_rects_and_well_window(self):
        _, layout = self._plate()
        assert layout.canvas_rects((5010, 5020, 7000, 7010)) == [(10, 20, 0, 10)]
        assert layout.canvas_rects((45_090, 45_200, 90_100, 90_300)) == [(190, 200, 340, 360)]
        assert layout.canvas_rects((0, 10, 0, 10)) == []
        assert layout.well_window(1, 2) == (45_000, 45_100, 90_000, 90_120)
        assert layout.well_window(0, 1) is None

    def test_overlapping_windows_show_the_shared_pixels_in_both_slots(self):
        store = TileStore(np.uint16)
        store.write(0, 100, np.full((50, 40), 500, np.uint16))
        layout = PlateLayout.build(1, 2, (50, 120), [(0, 0, 0, 0), (0, 1, 0, 80)])
        assert layout.canvas_rects((0, 50, 100, 140)) == [(0, 50, 100, 120), (0, 50, 140, 180)]
        canvas = layout.read(store, 0, 0, 50, 0, 240)
        assert np.all(canvas[:, 100:120] == 500) and np.all(canvas[:, 140:180] == 500)

    def test_layouts_compare_by_value(self):
        first = PlateLayout.build(2, 3, (100, 120), [(1, 2, 4, 5), (0, 0, 1, 2)])
        second = PlateLayout.build(2, 3, (100, 120), [(0, 0, 1, 2), (1, 2, 4, 5)])
        assert first == second
        assert first != PlateLayout.build(2, 3, (100, 120), [(0, 0, 1, 2)])


class TestTopLevelAndLazyLevels:
    def test_patch_top_matches_a_full_rebuild(self):
        rng = np.random.default_rng(3)
        store = TileStore(np.uint16)
        store.write(0, 0, rng.integers(1, 4000, (3000, 5000), dtype=np.uint16))
        layout = FullLayout.covering(store.bounds)
        h, w = layout.level_shape(layout.top_level)
        top = layout.read(store, layout.top_level, 0, h, 0, w)

        rect = store.write(1234, 2345, rng.integers(1, 4000, (375, 375), dtype=np.uint16))
        for canvas_rect in layout.canvas_rects(rect):
            patch_top(layout, store, top, canvas_rect)
        np.testing.assert_array_equal(top, layout.read(store, layout.top_level, 0, h, 0, w))

    def test_a_lazy_level_reads_only_what_is_asked(self):
        store = TileStore(np.uint16)
        tile = np.random.default_rng(4).integers(1, 4000, (400, 400), dtype=np.uint16)
        store.write(0, 0, tile)
        store.write(30_000, 50_000, tile)
        layout = FullLayout.covering(store.bounds)
        level0 = LazyLevel(layout, store, 0)
        assert level0.shape == layout.shape and level0.ndim == 2 and level0.dtype == np.uint16
        assert level0.size == layout.shape[0] * layout.shape[1] and len(level0) == layout.shape[0]

        before = LazyLevel.pixels_read
        np.testing.assert_array_equal(level0[10:110, 20:220], tile[10:110, 20:220])
        assert LazyLevel.pixels_read - before == 100 * 200

    def test_lazy_level_indexing_matches_numpy(self):
        store = TileStore(np.uint16)
        store.write(0, 0, np.arange(64 * 64, dtype=np.uint16).reshape(64, 64))
        layout = FullLayout.covering(store.bounds)
        lazy = LazyLevel(layout, store, 0)
        dense = np.asarray(lazy)
        assert dense.shape == (64, 64)
        for key in [
            (slice(3, 40), slice(5, 60, 3)),
            (slice(None, None, -1), slice(None)),
            (slice(50, 2, -7), slice(1, 9)),
            (7, slice(None)),
            (slice(None), -1),
            (slice(10, 10), slice(None)),
            (Ellipsis, slice(4, 8)),
            slice(2, 5),
        ]:
            np.testing.assert_array_equal(lazy[key], dense[key])
        with pytest.raises(IndexError):
            lazy[64, 0]

    def test_a_lazy_rgb_level(self):
        store = TileStore(np.uint8, trailing_shape=(3,))
        tile = np.random.default_rng(5).integers(1, 255, (32, 32, 3), dtype=np.uint8)
        store.write(0, 0, tile)
        layout = FullLayout.covering(store.bounds)
        lazy = LazyLevel(layout, store, 0)
        assert lazy.shape == (32, 32, 3) and lazy.ndim == 3
        np.testing.assert_array_equal(lazy[4:9, 2:30], tile[4:9, 2:30])
        np.testing.assert_array_equal(lazy[4:9, 2:30, 1], tile[4:9, 2:30, 1])


class TestPlacement:
    def test_halves_go_one_way(self):
        assert [nearest_pixel(v) for v in (0.5, 1.5, 2.5, -0.5, -1.5)] == [1, 2, 3, 0, -1]
        assert nearest_pixel(150.49999999999997) == 151  # 0.402 mm / 0.002 mm - 50.5, in floating point

    def test_odd_tiles_one_tile_apart_neither_overlap_nor_leave_a_gap(self):
        starts = [tile_origin(center_mm, 101, 0.002) for center_mm in (0.200, 0.402, 0.604, 0.806)]
        assert np.diff(starts).tolist() == [101, 101, 101]
        # The same rule on the other side of the stage origin.
        starts = [tile_origin(center_mm, 101, 0.002) for center_mm in (-0.604, -0.402, -0.200)]
        assert np.diff(starts).tolist() == [101, 101]


def test_an_empty_layout_shows_nothing_of_a_store():
    store = TileStore(np.uint16)
    store.write(0, 0, np.full((64, 64), 700, np.uint16), "replace")
    layout = EmptyLayout()
    top = layout.read(store, layout.top_level, 0, 1, 0, 1)
    assert top.shape == (1, 1) and top.dtype == np.uint16 and not top.any()
    assert not np.asarray(LazyLevel(layout, store, 0)).any()
    assert layout.canvas_rects((0, 64, 0, 64)) == []
    assert layout != FullLayout.covering(None)


def test_a_write_just_outside_a_well_window_patches_the_slot_edge_like_a_rebuild():
    """A coarse level reads a slot's edge pixel from store pixels on both sides of the window's edge."""
    store = TileStore(np.uint16)
    # The window starts at 4995, which no coarse level is aligned to.
    layout = PlateLayout.build(2, 2, (2000, 2000), [(0, 0, 4995, 4995), (1, 1, 9003, 9001)], max_level=11)
    assert layout.top_level >= 2
    store.write(5200, 5200, np.full((300, 300), 900, np.uint16), "replace")
    height, width = layout.level_shape(layout.top_level)
    top = layout.read(store, layout.top_level, 0, height, 0, width)

    for row, col in ((4990, 5100), (5100, 4991), (6996, 5100), (5100, 6996), (11004, 9500)):
        rect = store.write(row, col, np.full((4, 4), 60000, np.uint16), "replace")
        for canvas_rect in layout.canvas_rects(rect):
            patch_top(layout, store, top, canvas_rect)
    np.testing.assert_array_equal(top, layout.read(store, layout.top_level, 0, height, 0, width))
    # Far from every window, nothing on the canvas changes.
    assert layout.canvas_rects((100, 200, 100, 200)) == []
