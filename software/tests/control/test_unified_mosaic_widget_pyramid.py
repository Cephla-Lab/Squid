"""The mosaic view as a pyramid over sparse tile stores: both views on one pixel grid, a redraw that costs the
screen and not the scanned area, and saving from the stores."""

import os
import types

import numpy as np
import pytest
import tifffile
import yaml

import control._def
import control.widgets_mosaic as widgets_mosaic
from control.core.mosaic_ingest import OverviewPlan
from control.core.mosaic_tile_store import TOP_LEVEL_MAX_PX, FullLayout, LazyLevel, PlateLayout
from control.core.multi_point_utils import MosaicTileUpdate, PlateViewInit
from control.widgets_mosaic import MANUAL_ROI_LAYER, PLATE_BOUNDARIES_LAYER, DisplayMode, UnifiedMosaicWidget

PX_MM = 0.002  # the target pixel size in these tests
TILE = 100  # tile side in pixels: 0.2 mm


class _Objective:
    def get_pixel_size_factor(self):
        return 2.0  # with the camera below: 2 um per pixel, the target, so tiles are stored as they come


class _Camera:
    def get_pixel_size_binned_um(self):
        return 1.0


class _Contrast:
    def get_scaled_limits(self, name, dtype):
        return (0, 4000)

    def update_limits(self, *args, **kwargs):
        pass


def _tile(value, shape=(TILE, TILE), dtype=np.uint16):
    return np.full(shape, value, dtype=dtype)


def _update(image, x_mm, y_mm, channel="BF", **extra):
    return MosaicTileUpdate(image=image, x_mm=x_mm, y_mm=y_mm, channel_name=channel, **extra)


@pytest.fixture
def widget(qtbot, monkeypatch, tmp_path):
    monkeypatch.setattr(control._def, "MOSAIC_VIEW_TARGET_PIXEL_SIZE_UM", 2.0)
    monkeypatch.setattr(control._def, "SAVE_DOWNSAMPLED_OVERVIEW", True)
    monkeypatch.setattr(control._def, "SAVE_DOWNSAMPLED_WELL_IMAGES", True)
    monkeypatch.setattr(widgets_mosaic, "LAST_VIEW_MODE_CACHE", str(tmp_path / "last_view_mode.yaml"))
    w = UnifiedMosaicWidget(_Objective(), _Camera(), _Contrast())
    qtbot.addWidget(w)
    w.mode = DisplayMode.MOSAIC
    w._sync_mode_buttons()
    return w


# Two wells of a 2 x 3 plate, each scanned as 2 x 2 FOVs of 0.2 mm. A1's scan starts at (10, 10) mm, B3's at
# (28, 19) mm.
WELLS = {"A1": (0, 0, 10.0, 10.0), "B3": (1, 2, 28.0, 19.0)}
SLOT = 200 + 2 * 5  # 0.4 mm at 2 um, plus the 10 um margin on each side


def _plate_init(well_ids=("A1", "B3"), slot_mm=(0.4, 0.4), fov_grid=(2, 2), origins=None):
    return PlateViewInit(
        num_rows=2,
        num_cols=3,
        well_slot_shape=(200, 200),
        fov_grid_shape=fov_grid,
        well_ids=list(well_ids),
        well_slot_size_mm=slot_mm,
        well_origins_mm=origins,
    )


def _boundaries_shown(w):
    layers = w.viewer.layers
    return PLATE_BOUNDARIES_LAYER in layers and layers[PLATE_BOUNDARIES_LAYER].visible


def _scan_wells(w, channel="BF", scale=1, shift_mm=0.0):
    """Send the 2 x 2 FOVs of each well; every FOV has its own value. ``shift_mm`` moves the plate on the stage."""
    value = 0
    for well_id, (row, col, x0, y0) in WELLS.items():
        x0, y0 = x0 + shift_mm, y0 + shift_mm
        for fy in range(2):
            for fx in range(2):
                value += 100
                w.updateTile(
                    _update(
                        _tile(value * scale),
                        x0 + 0.1 + fx * 0.2,
                        y0 + 0.1 + fy * 0.2,
                        channel,
                        well_id=well_id,
                        well_row=row,
                        well_col=col,
                        well_origin_mm=(x0, y0),
                    )
                )


def _top(widget, channel="BF"):
    """The coarsest level the channel's layer holds: what is on screen with the whole canvas in view."""
    return np.asarray(widget.viewer.layers[channel].data[-1])


def _expected_plate_canvas(scale=1):
    canvas = np.zeros((2 * SLOT, 3 * SLOT), np.uint16)
    value = 0
    for row, col, _, _ in WELLS.values():
        for fy in range(2):
            for fx in range(2):
                value += 100
                y, x = row * SLOT + 5 + fy * TILE, col * SLOT + 5 + fx * TILE
                canvas[y : y + TILE, x : x + TILE] = value * scale
    return canvas


class TestOnePixelGridForBothViews:
    def test_plate_view_packs_each_well_into_its_slot(self, widget):
        widget.mode = DisplayMode.PLATE
        widget.setPlateLayout(_plate_init())
        _scan_wells(widget)
        assert widget.well_slot_shape == (SLOT, SLOT)
        np.testing.assert_array_equal(widget.canvas_array("BF"), _expected_plate_canvas())

    def test_switching_views_keeps_the_image(self, widget, monkeypatch):
        asked = []
        monkeypatch.setattr(widgets_mosaic.QMessageBox, "question", lambda *a, **k: asked.append(a))
        modes = []
        widget.signal_mode_changed.connect(modes.append)
        cleared = []
        widget.signal_clear_viewer.connect(lambda: cleared.append(True))

        widget.mode = DisplayMode.PLATE
        widget.setPlateLayout(_plate_init())
        _scan_wells(widget)
        widget._sync_display()
        plate = widget.canvas_array("BF")

        widget._switch_mode(DisplayMode.MOSAIC)
        widget._sync_display()
        # Full View: the same tiles, now at their stage positions. A1 starts at (10, 10) mm, B3 at (28, 19) mm.
        full = widget.canvas_array("BF")
        assert full.shape == (int(9.4 / PX_MM), int(18.4 / PX_MM))
        np.testing.assert_array_equal(full[:200, :200], plate[5:205, 5:205])
        np.testing.assert_array_equal(full[-200:, -200:], plate[SLOT + 5 : SLOT + 205, 2 * SLOT + 5 : 2 * SLOT + 205])
        assert np.count_nonzero(full) == np.count_nonzero(plate)
        assert isinstance(widget._layout, FullLayout)
        assert not _boundaries_shown(widget)

        widget._switch_mode(DisplayMode.PLATE)
        widget._sync_display()
        np.testing.assert_array_equal(widget.canvas_array("BF"), plate)
        assert isinstance(widget._layout, PlateLayout)
        assert _boundaries_shown(widget)

        assert asked == [] and cleared == []  # nothing is lost, so nothing to confirm
        assert modes == [DisplayMode.MOSAIC, DisplayMode.PLATE]

    def test_leaving_plate_view_keeps_the_layer_of_the_well_boundaries(self, widget):
        """Deleting it crashes the process at the next draw with the software graphics of Ubuntu 22.04."""
        widget.mode = DisplayMode.PLATE
        widget.setPlateLayout(_plate_init())
        _scan_wells(widget)
        widget._sync_display()
        layer = widget.viewer.layers[PLATE_BOUNDARIES_LAYER]
        lines, colors, widths = [np.array(line) for line in layer.data], np.array(layer.edge_color), layer.edge_width
        assert len(lines) == (2 + 1) + (3 + 1)  # 2 rows, 3 columns

        for _ in range(2):
            widget._switch_mode(DisplayMode.MOSAIC)
            widget._sync_display()
            assert widget.viewer.layers[PLATE_BOUNDARIES_LAYER] is layer and not layer.visible
            widget._switch_mode(DisplayMode.PLATE)
            widget._sync_display()
            assert widget.viewer.layers[PLATE_BOUNDARIES_LAYER] is layer and layer.visible
            np.testing.assert_array_equal(np.array(layer.data), np.array(lines))
            np.testing.assert_array_equal(layer.edge_color, colors)
            assert layer.edge_width == widths

    def test_a_new_plate_gets_its_own_well_boundaries(self, widget):
        widget.mode = DisplayMode.PLATE
        widget.setPlateLayout(_plate_init())
        _scan_wells(widget)
        widget._sync_display()
        layer = widget.viewer.layers[PLATE_BOUNDARIES_LAYER]
        before = np.array(layer.data).max()
        widget.setPlateLayout(_plate_init(slot_mm=(0.6, 0.6)))
        _scan_wells(widget)
        widget._sync_display()
        layer = widget.viewer.layers[PLATE_BOUNDARIES_LAYER]
        assert layer.visible and len(layer.data) == (2 + 1) + (3 + 1)
        assert np.array(layer.data).max() == 3 * widget.well_slot_shape[1] > before

    @pytest.mark.parametrize("hidden_by_the_user", [False, True])
    def test_full_view_is_fitted_to_the_scan_and_not_to_the_boundaries(self, widget, hidden_by_the_user):
        """One field of view on a plate: the plate canvas is several times wider than Full View."""
        widget.mode = DisplayMode.PLATE
        widget.setPlateLayout(_plate_init())
        widget.updateTile(_update(_tile(1000), 10.1, 10.1, well_id="A1", well_row=0, well_col=0))
        widget._sync_display()
        plate_zoom = widget.viewer.camera.zoom
        widget.viewer.layers[PLATE_BOUNDARIES_LAYER].visible = not hidden_by_the_user
        widget._switch_mode(DisplayMode.MOSAIC)
        widget._sync_display()
        (top, left), (bottom, right) = widget.viewer.layers["BF"].extent.world
        assert widget.viewer.camera.center[-2:] == pytest.approx(((top + bottom) / 2, (left + right) / 2), abs=2.0)
        assert widget.viewer.camera.zoom > 1.5 * plate_zoom

    def test_tiles_received_in_full_view_show_in_plate_view(self, widget):
        widget.setPlateLayout(_plate_init())
        _scan_wells(widget)  # in Full View
        widget._switch_mode(DisplayMode.PLATE)
        np.testing.assert_array_equal(widget.canvas_array("BF"), _expected_plate_canvas())

    def test_a_tile_with_no_well_is_kept_for_full_view(self, widget):
        widget.mode = DisplayMode.PLATE
        widget.setPlateLayout(_plate_init())
        widget.updateTile(_update(_tile(700), 5.0, 5.0))  # not a plate scan: no well origin
        assert np.count_nonzero(widget.canvas_array("BF")) == 0  # no slot shows it
        widget._switch_mode(DisplayMode.MOSAIC)
        assert np.all(widget.canvas_array("BF") == 700)

    def test_a_tile_read_back_a_few_microns_off_stays_whole_in_its_slot(self, widget):
        widget.mode = DisplayMode.PLATE
        widget.setPlateLayout(_plate_init())
        row, col, x0, y0 = WELLS["A1"]
        # The first FOV of the well, with the stage read back 6 um up and left of the planned position.
        widget.updateTile(
            _update(_tile(900), x0 + 0.1 - 0.006, y0 + 0.1 - 0.006, well_id="A1", well_origin_mm=(x0, y0))
        )
        assert np.count_nonzero(widget.canvas_array("BF")) == TILE * TILE

    def test_a_plate_scan_of_other_wells_keeps_what_earlier_scans_left(self, widget):
        widget.mode = DisplayMode.PLATE
        widget.setPlateLayout(_plate_init())
        _scan_wells(widget)
        widget._sync_display()
        layer = widget.viewer.layers["BF"]
        layout = widget._layout

        widget.setPlateLayout(_plate_init())  # the same scan again
        np.testing.assert_array_equal(widget.canvas_array("BF"), _expected_plate_canvas())

        widget.setPlateLayout(_plate_init(well_ids=("A1",), fov_grid=(1, 1)))  # other wells, another FOV grid
        np.testing.assert_array_equal(widget.canvas_array("BF"), _expected_plate_canvas())
        assert widget._target_layout() == layout and widget.viewer.layers["BF"] is layer

        # The new run writes over what was there, where it scans.
        row, col, x0, y0 = WELLS["A1"]
        widget.updateTile(_update(_tile(5000), x0 + 0.1, y0 + 0.1, well_id="A1", well_origin_mm=(x0, y0)))
        widget._sync_display()
        expected = _expected_plate_canvas()
        expected[5 : 5 + TILE, 5 : 5 + TILE] = 5000
        np.testing.assert_array_equal(widget.canvas_array("BF"), expected)
        assert {5000, 200, 800} <= set(np.unique(_top(widget)))

    def test_a_scan_at_a_higher_magnification_shows_inside_the_earlier_one(self, widget):
        """Another objective: a smaller scan around the same well centres. The slots stay the size of the
        larger scan, and nothing of it is lost in either view."""
        widget.mode = DisplayMode.PLATE
        widget.setPlateLayout(_plate_init())
        _scan_wells(widget)
        # 0.2 mm around each well's centre: it starts 0.1 mm in from where the 0.4 mm scan started.
        origins = {well: (x0 + 0.1, y0 + 0.1) for well, (_, _, x0, y0) in WELLS.items()}
        widget.setPlateLayout(_plate_init(slot_mm=(0.2, 0.2), fov_grid=(1, 1), origins=origins))
        assert widget.well_slot_shape == (SLOT, SLOT)
        np.testing.assert_array_equal(widget.canvas_array("BF"), _expected_plate_canvas())

        row, col, x0, y0 = WELLS["B3"]
        widget.updateTile(
            _update(
                _tile(5000), x0 + 0.2, y0 + 0.2, well_id="B3", well_row=row, well_col=col, well_origin_mm=origins["B3"]
            )
        )
        widget._sync_display()
        expected = _expected_plate_canvas()
        expected[SLOT + 55 : SLOT + 155, 2 * SLOT + 55 : 2 * SLOT + 155] = 5000
        np.testing.assert_array_equal(widget.canvas_array("BF"), expected)
        widget._set_mode(DisplayMode.MOSAIC)
        assert np.count_nonzero(widget.canvas_array("BF")) == 8 * TILE * TILE

        # Clear: the slots go back to the size of the scan that is running.
        widget.clearAllLayers()
        widget.updateTile(
            _update(
                _tile(5000), x0 + 0.2, y0 + 0.2, well_id="B3", well_row=row, well_col=col, well_origin_mm=origins["B3"]
            )
        )
        assert widget.well_slot_shape == (TILE + 10, TILE + 10)

    def test_a_larger_scan_after_a_smaller_one_grows_the_slots_around_it(self, widget):
        widget.mode = DisplayMode.PLATE
        row, col, x0, y0 = WELLS["A1"]
        widget.setPlateLayout(_plate_init(well_ids=("A1",), slot_mm=(0.2, 0.2), fov_grid=(1, 1)))
        widget.updateTile(_update(_tile(5000), x0 + 0.2, y0 + 0.2, well_id="A1", well_origin_mm=(x0 + 0.1, y0 + 0.1)))
        assert widget.well_slot_shape == (TILE + 10, TILE + 10)
        widget.setPlateLayout(_plate_init(well_ids=("A1",)))
        widget.updateTile(_update(_tile(100), x0 + 0.1, y0 + 0.1, well_id="A1", well_origin_mm=(x0, y0)))
        widget._sync_display()
        assert widget.well_slot_shape == (SLOT, SLOT)
        slot = widget.canvas_array("BF")[:SLOT, :SLOT]
        # The new tile over the top-left quarter of the scan, and around it what is left of the earlier one.
        assert np.all(slot[5:105, 5:105] == 100)
        assert np.all(slot[105:155, 55:155] == 5000) and np.all(slot[55:105, 105:155] == 5000)
        assert not slot[155:, :].any() and not slot[105:, :55].any()

    def test_the_first_plate_scan_keeps_scans_that_were_not_of_wells(self, widget):
        widget.updateTile(_update(_tile(3000), 5.0, 5.0))
        widget.setPlateLayout(_plate_init())
        _scan_wells(widget)
        assert np.count_nonzero(widget.canvas_array("BF")) == 9 * TILE * TILE

    def test_another_plate_format_empties_the_view(self, widget):
        widget.mode = DisplayMode.PLATE
        widget.setPlateLayout(_plate_init())
        _scan_wells(widget)
        other = _plate_init()
        other.num_rows, other.num_cols = 4, 6
        widget.setPlateLayout(other)
        assert np.count_nonzero(widget.canvas_array("BF")) == 0 and widget.layers_initialized

    def test_a_rerun_of_two_wells_between_two_redraws_shows_both(self, widget):
        """The first well's tile arrives while the layout called for has only that well, the second brings it
        back to the layout on screen: the first must not be lost from the level on screen."""
        widget.mode = DisplayMode.PLATE
        widget.setPlateLayout(_plate_init())
        _scan_wells(widget)
        widget._sync_display()
        layout = widget._layout

        widget.setPlateLayout(_plate_init(fov_grid=(1, 1)))  # same wells, same slots, another FOV grid
        _scan_wells(widget, scale=10)
        assert widget._target_layout() == layout
        widget._sync_display()
        top = _top(widget)
        height, width = layout.level_shape(layout.top_level)
        np.testing.assert_array_equal(top, layout.read(widget._stores["BF"], layout.top_level, 0, height, 0, width))
        assert set(np.unique(top)) >= {1000, 8000} and 100 not in np.unique(top)

    def test_a_tile_that_arrives_during_a_round_trip_through_the_other_view_shows(self, widget):
        widget.setPlateLayout(_plate_init())
        _scan_wells(widget)
        widget._sync_display()
        layout = widget._layout
        widget._set_mode(DisplayMode.PLATE)
        row, col, x0, y0 = WELLS["A1"]
        widget.updateTile(_update(_tile(4000), x0 + 0.1, y0 + 0.1, well_id="A1", well_origin_mm=(x0, y0)))
        widget._set_mode(DisplayMode.MOSAIC)
        assert widget._target_layout() == layout
        widget._sync_display()
        assert 4000 in np.unique(_top(widget))

    def test_wells_scanned_somewhere_else_on_the_stage_replace_the_earlier_scan(self, widget):
        """The same wells, slots and FOV grid after the plate was recalibrated by 1 mm."""
        origins = {well: (x0, y0) for well, (_, _, x0, y0) in WELLS.items()}
        widget.mode = DisplayMode.PLATE
        widget.setPlateLayout(_plate_init(origins=origins))
        row, col, x0, y0 = WELLS["A1"]
        widget.updateTile(_update(_tile(1), x0 + 0.1, y0 + 0.1, well_id="A1", well_origin_mm=(x0, y0)))
        # With the first tile the whole plate is laid out, and it does not change as wells come in.
        layout = widget._target_layout()
        assert len(layout.wells) == 2
        _scan_wells(widget)
        assert widget._target_layout() == layout
        widget._sync_display()
        np.testing.assert_array_equal(widget.canvas_array("BF"), _expected_plate_canvas())
        widget.setPlateLayout(_plate_init(origins=origins))  # the same plate again
        np.testing.assert_array_equal(widget.canvas_array("BF"), _expected_plate_canvas())

        moved = {well: (x0 + 1.0, y0 + 1.0) for well, (x0, y0) in origins.items()}
        widget.setPlateLayout(_plate_init(origins=moved))
        assert np.count_nonzero(widget.canvas_array("BF")) == 0  # before the first tile of the new run
        _scan_wells(widget, scale=3, shift_mm=1.0)
        widget._sync_display()
        np.testing.assert_array_equal(widget.canvas_array("BF"), _expected_plate_canvas(scale=3))
        assert widget._snapshot_for_save()["plate"]["well_origins_mm"] == {k: list(v) for k, v in moved.items()}
        assert widget.viewer_extents == pytest.approx(
            [11.0, 20.4, 11.0, 29.4]
        )  # y and x: nothing left of the old place

    def test_a_well_that_moved_with_no_plate_layout_to_say_so(self, widget):
        widget.mode = DisplayMode.PLATE
        widget.setPlateLayout(_plate_init())
        _scan_wells(widget)
        widget.setPlateLayout(_plate_init())
        _scan_wells(widget, scale=3, shift_mm=1.0)
        widget._sync_display()
        np.testing.assert_array_equal(widget.canvas_array("BF"), _expected_plate_canvas(scale=3))
        np.testing.assert_array_equal(_top(widget).max(), 2400)

    def test_plate_view_with_no_plate_layout_shows_nothing_and_moves_nothing(self, widget):
        widget.mode = DisplayMode.PLATE
        widget.updateTile(_update(_tile(3000), 0.05, 0.05))  # over the stage's own origin
        widget._sync_display()
        assert not _top(widget).any()
        clicks = []
        widget.signal_coordinates_clicked.connect(lambda x, y: clicks.append((x, y)))
        widget.signal_well_fov_clicked.connect(lambda well, fov: clicks.append((well, fov)))
        layer = TestDoubleClick._Layer((0.5, 0.5))
        widget._on_double_click(layer, types.SimpleNamespace(position=None))
        assert clicks == []
        widget._set_mode(DisplayMode.MOSAIC)
        widget._sync_display()
        assert _top(widget).any()  # the tile was kept for Full View

    def test_odd_sized_tiles_one_tile_apart_meet_exactly(self, widget):
        for i, x_mm in enumerate((0.200, 0.402, 0.604)):
            widget.updateTile(_update(_tile(100 * (i + 1), shape=(101, 101)), x_mm, 0.2))
        canvas = widget.canvas_array("BF")
        assert canvas.shape == (101, 303)
        np.testing.assert_array_equal(canvas[0], np.repeat([100, 200, 300], 101))

    def test_the_slot_follows_the_pixel_size(self, widget, monkeypatch):
        widget.setPlateLayout(_plate_init())
        assert widget.well_slot_shape == (SLOT, SLOT)
        monkeypatch.setattr(control._def, "MOSAIC_VIEW_TARGET_PIXEL_SIZE_UM", 4.0)
        widget.updateTile(_update(_tile(100), 10.0, 10.0))
        assert widget.viewer_pixel_size_mm == pytest.approx(0.004)
        assert widget.well_slot_shape == (100 + 2 * 3, 100 + 2 * 3)


class TestFullViewCanvas:
    def test_growth_keeps_every_tile_where_it_is_on_the_stage(self, widget):
        widget.updateTile(_update(_tile(100), 10.0, 10.0))
        widget._sync_display()
        first_origin = list(widget.top_left_coordinate)
        widget.updateTile(_update(_tile(200), 6.0, 7.0))  # up and to the left: the origin moves
        widget.updateTile(_update(_tile(300), 14.0, 12.0))
        widget._sync_display()

        canvas = widget.canvas_array("BF")
        assert canvas.shape == (int(5.2 / PX_MM), int(8.2 / PX_MM))
        assert np.all(canvas[1500:1600, 2000:2100] == 100)
        assert np.all(canvas[:100, :100] == 200)
        assert np.all(canvas[-100:, -100:] == 300)
        assert np.count_nonzero(canvas) == 3 * TILE * TILE
        assert widget.viewer_extents == pytest.approx([6.9, 12.1, 5.9, 14.1])
        assert widget.top_left_coordinate != first_origin
        assert widget.top_left_coordinate[0] <= 6.9 and widget.top_left_coordinate[1] <= 5.9

    def test_layers_are_pyramids_read_on_demand(self, widget):
        widget.updateTile(_update(_tile(100), 2.0, 2.0))
        before = LazyLevel.pixels_read
        # 90 x 60 mm apart: a 45 000 x 30 000 px canvas, wider than any single texture.
        widget.updateTile(_update(_tile(200), 92.0, 62.0))
        widget.updateTile(_update(_tile(300), 92.0, 62.0, channel="Fluorescence 488 nm Ex"))
        widget._sync_display()

        for name in ("BF", "Fluorescence 488 nm Ex"):
            layer = widget.viewer.layers[name]
            assert layer.multiscale
            levels = layer.data
            assert len(levels) == widget._layout.top_level + 1
            assert tuple(levels[0].shape) == widget._layout.shape and max(levels[0].shape) > 45_000
            # Each level is exactly half the one below, down to a small real array at the top.
            for lower, upper in zip(levels[:-1], levels[1:]):
                assert (lower.shape[0] // 2, lower.shape[1] // 2) == tuple(upper.shape)
            assert isinstance(np.asarray(levels[-1]), np.ndarray) and max(levels[-1].shape) <= TOP_LEVEL_MAX_PX + 1
            assert np.count_nonzero(np.asarray(levels[-1])) > 0
        # Nothing read a fine level whole: that would be 1.35 gigapixels.
        assert LazyLevel.pixels_read - before < 20e6
        # And the stores hold the tiles, not the canvas.
        assert sum(store.nbytes for store in widget._stores.values()) < 30e6

    def test_a_hidden_channel_does_not_keep_the_view_fitted_to_the_old_canvas(self, widget):
        widget.setPlateLayout(_plate_init())
        _scan_wells(widget)
        _scan_wells(widget, channel="Fluorescence 488 nm Ex")
        widget._sync_display()
        full = widget.viewer.layers.extent.world[1] - widget.viewer.layers.extent.world[0]
        widget.viewer.layers["Fluorescence 488 nm Ex"].visible = False

        widget._set_mode(DisplayMode.PLATE)
        widget._sync_display()
        world = widget.viewer.layers.extent.world
        plate = np.array(widget._layout.shape) * PX_MM * 1000  # um
        assert np.all(plate < full[-2:] / 5)
        np.testing.assert_allclose((world[1] - world[0])[-2:], plate, rtol=0.02)

    def test_a_renamed_layer_is_still_its_channel(self, widget, qtbot, tmp_path):
        widget.updateTile(_update(_tile(100), 10.0, 10.0, channel="Fluorescence 488 nm Ex"))
        widget._sync_display()
        layer = widget.viewer.layers["Fluorescence 488 nm Ex"]
        layer.name = "GFP"
        widget.updateTile(_update(_tile(700), 10.0, 10.0, channel="Fluorescence 488 nm Ex"))
        widget._sync_display()
        assert [lyr.name for lyr in widget.viewer.layers] == ["GFP"]
        assert np.asarray(layer.data[-1]).max() == 700

        target = str(tmp_path / "view")
        with qtbot.waitSignal(widget.signal_view_saved, timeout=20000):
            widget._dispatch_save(target)
        with tifffile.TiffFile(os.path.join(target, "mosaic_mosaic_2um.ome.tiff")) as tif:
            assert 'Name="GFP"' in tif.ome_metadata
            assert tif.asarray().max() == 700

    def test_a_layer_the_user_removed_comes_back_with_the_next_tile(self, widget):
        widget.updateTile(_update(_tile(100), 10.0, 10.0))
        widget._sync_display()
        widget.viewer.layers.remove(widget.viewer.layers["BF"])
        widget.updateTile(_update(_tile(700), 10.2, 10.0))
        widget._sync_display()
        assert set(np.unique(_top(widget))) >= {100, 700}

    def test_the_resolution_level_cannot_be_pinned(self, widget):
        widget.updateTile(_update(_tile(100), 2.0, 2.0))
        widget.updateTile(_update(_tile(200), 92.0, 62.0))
        widget._sync_display()
        layer = widget.viewer.layers["BF"]
        before = LazyLevel.pixels_read
        layer.locked_data_level = 0  # what the layer controls' resolution box does
        assert layer.locked_data_level is None
        assert LazyLevel.pixels_read == before

    def test_the_top_level_follows_each_tile(self, widget):
        widget.updateTile(_update(_tile(100), 2.0, 2.0))
        widget.updateTile(_update(_tile(100), 22.0, 12.0))
        widget._sync_display()
        layout = widget._layout
        top = np.asarray(widget.viewer.layers["BF"].data[-1])
        lit = np.count_nonzero(top)
        widget.updateTile(_update(_tile(3000), 12.0, 7.0))  # inside the canvas: no new layout
        assert widget._layout is layout and widget._dirty_layers == {"BF"}
        assert np.count_nonzero(top) > lit and top.max() == 3000  # the very array napari holds
        widget._sync_display()
        assert widget._dirty_layers == set()

    def test_rgb_tiles(self, widget):
        image = np.zeros((TILE, TILE, 3), np.uint8)
        image[..., 0], image[..., 1], image[..., 2] = 200, 100, 50
        widget.updateTile(_update(image, 10.0, 10.0, channel="BF LED matrix full_RGB"))
        widget.updateTile(_update(image, 10.4, 10.0, channel="BF LED matrix full_RGB"))
        widget._sync_display()
        layer = widget.viewer.layers["BF LED matrix full_RGB"]
        assert layer.rgb and layer.multiscale
        canvas = widget.canvas_array("BF LED matrix full_RGB")
        assert canvas.shape == (TILE, 3 * TILE, 3)
        np.testing.assert_array_equal(canvas[50, 50], [200, 100, 50])
        np.testing.assert_array_equal(canvas[50, 150], [0, 0, 0])

    def test_later_tiles_are_converted_to_the_first_dtype(self, widget):
        widget.updateTile(_update(_tile(100, dtype=np.uint16), 10.0, 10.0))
        widget.updateTile(_update(_tile(255, dtype=np.uint8), 10.4, 10.0))
        canvas = widget.canvas_array("BF")
        assert canvas.dtype == np.uint16 and canvas[50, 250] == 65535

    def test_only_a_clear_by_hand_says_so(self, widget):
        """The view drops its layers by itself too (what is shown changed under it). That must not be taken
        for Clear: a record that is being read back goes on."""
        dropped, by_hand = [], []
        widget.signal_clear_viewer.connect(lambda: dropped.append(True))
        widget.signal_user_cleared.connect(lambda: by_hand.append(True))
        widget._drop_layers()
        assert dropped == [True] and by_hand == []
        widget.clearAllLayers()
        assert dropped == [True, True] and by_hand == [True]

    def test_clear_drops_everything(self, widget):
        widget.updateTile(_update(_tile(100), 10.0, 10.0))
        widget._sync_display()
        widget.clearAllLayers()
        assert widget._stores == {} and widget._layout is None and not widget.layers_initialized
        assert len(widget.viewer.layers) == 0
        widget.updateTile(_update(_tile(100), 3.0, 3.0))
        assert widget.canvas_array("BF").shape == (TILE, TILE)


class TestDoubleClick:
    class _Layer:
        def __init__(self, coords):
            self._coords = coords

        def world_to_data(self, position):
            return self._coords

    @pytest.mark.parametrize("mode", [DisplayMode.MOSAIC, DisplayMode.PLATE])
    def test_a_double_click_moves_the_stage_and_does_not_zoom(self, widget, mode):
        """napari zooms in on a double click by itself; in the Full View and the Plate View it only moves
        the stage. Also where there is nothing to move to, and with Alt held (napari's zoom out)."""
        from napari.utils.interactions import mouse_double_click_callbacks

        widget.mode = DisplayMode.PLATE
        widget.setPlateLayout(_plate_init())
        _scan_wells(widget)
        widget._set_mode(mode)
        widget._sync_display()
        clicks, well_clicks = [], []
        widget.signal_coordinates_clicked.connect(lambda x, y: clicks.append((x, y)))
        if hasattr(widget, "signal_well_fov_clicked"):
            widget.signal_well_fov_clicked.connect(lambda *args: well_clicks.append(args))
        layer = widget.viewer.layers["BF"]
        widget.viewer.layers.selection.active = layer
        assert layer.mode == "pan_zoom"
        zoom, center = widget.viewer.camera.zoom, tuple(widget.viewer.camera.center)
        # In the first tile of A1, and far outside the canvas.
        if mode == DisplayMode.MOSAIC:
            bounds, origin = widget._data_bounds(), widget._layout.origin
            inside = layer.data_to_world((bounds[0] + 20 - origin[0], bounds[2] + 20 - origin[1]))
        else:
            inside = layer.data_to_world((30, 30))
        for position, modifiers in ((inside, []), (inside, ["Alt"]), ((-1e6, -1e6), [])):
            event = types.SimpleNamespace(position=tuple(position), modifiers=modifiers, handled=False)
            # As napari hands a double click on: to the viewer's callbacks, then to the layer's.
            mouse_double_click_callbacks(widget.viewer, event)
            mouse_double_click_callbacks(layer, event)
        assert widget.viewer.camera.zoom == zoom and tuple(widget.viewer.camera.center) == center
        assert len(clicks) + len(well_clicks) == 2, "the two double clicks on the image moved the stage"

    def test_full_view_gives_the_stage_position_and_ignores_the_padding(self, widget):
        widget.updateTile(_update(_tile(100), 10.0, 10.0))
        widget.updateTile(_update(_tile(100), 12.05, 11.03))  # an odd size: the canvas is padded to an even one
        widget._sync_display()
        clicks = []
        widget.signal_coordinates_clicked.connect(lambda x, y: clicks.append((x, y)))
        origin = widget._layout.origin

        y, x = 4950 + 20 - origin[0], 4950 + 30 - origin[1]  # 20 px down, 30 px right of the first tile's corner
        widget._on_double_click(self._Layer((y + 0.4, x + 0.6)), types.SimpleNamespace(position=None))
        assert clicks == [pytest.approx((4980 * PX_MM, 4970 * PX_MM))]

        bounds = widget._data_bounds()
        padded = (widget._layout.shape[0] - 1, widget._layout.shape[1] - 1)
        assert origin[0] + padded[0] >= bounds[1] or origin[1] + padded[1] >= bounds[3]
        widget._on_double_click(self._Layer(padded), types.SimpleNamespace(position=None))
        widget._on_double_click(self._Layer((-3, -3)), types.SimpleNamespace(position=None))
        assert len(clicks) == 1

    def test_plate_view_gives_the_well_and_fov(self, widget):
        widget.mode = DisplayMode.PLATE
        widget.setPlateLayout(_plate_init())
        _scan_wells(widget)
        widget._sync_display()
        clicks = []
        widget.signal_well_fov_clicked.connect(lambda well, fov: clicks.append((well, fov)))
        event = types.SimpleNamespace(position=None)
        widget._on_double_click(self._Layer((SLOT + 5 + 150, 2 * SLOT + 5 + 50)), event)  # B3, lower-left FOV
        widget._on_double_click(self._Layer((2, 2)), event)  # in A1's margin: its first FOV
        widget._on_double_click(self._Layer((5 * SLOT, 10)), event)  # below the plate
        assert clicks == [("B3", 2), ("A1", 0)]

    def test_plate_view_counts_fovs_in_the_latest_scan_not_in_the_larger_slot(self, widget):
        """A 4 x 4 scan of 0.2 mm in the middle of slots that an earlier 0.4 mm scan made larger."""
        widget.mode = DisplayMode.PLATE
        widget.setPlateLayout(_plate_init())
        _scan_wells(widget)
        origins = {well: (x0 + 0.1, y0 + 0.1) for well, (_, _, x0, y0) in WELLS.items()}
        widget.setPlateLayout(_plate_init(slot_mm=(0.2, 0.2), fov_grid=(4, 4), origins=origins))
        widget._sync_display()
        clicks = []
        widget.signal_well_fov_clicked.connect(lambda well, fov: clicks.append((well, fov)))
        event = types.SimpleNamespace(position=None)
        # The scan is 100 px in a 210 px slot: it starts 55 px in, and each FOV is 25 px.
        widget._on_double_click(self._Layer((55 + 30, 55 + 5)), event)  # second row, first column
        widget._on_double_click(self._Layer((55 + 99, 55 + 99)), event)  # the last FOV
        widget._on_double_click(self._Layer((20, 200)), event)  # outside the scan: the nearest FOV
        assert clicks == [("A1", 4), ("A1", 15), ("A1", 3)]


class TestManualRoi:
    def _draw_roi(self, widget):
        widget.updateTile(_update(_tile(100), 10.0, 10.0))
        widget.updateTile(_update(_tile(100), 12.0, 12.0))
        widget._sync_display()
        widget.enable_shape_drawing(True)
        scale = PX_MM * 1000
        widget.shape_layer.add(np.array([[100, 100], [100, 600], [700, 600], [700, 100]]) * scale, shape_type="polygon")
        return [np.array(shape) for shape in widget.shapes_mm]

    def test_rois_stay_on_the_stage_when_the_canvas_grows(self, widget):
        before = self._draw_roi(widget)
        assert len(before) == 1
        widget.updateTile(_update(_tile(100), 4.0, 5.0))  # the canvas origin moves up and left
        widget._sync_display()
        widget._on_shape_change()
        np.testing.assert_allclose(widget.shapes_mm[0], before[0], atol=1e-9)

    def test_rois_survive_a_round_trip_through_plate_view(self, widget):
        widget.setPlateLayout(_plate_init())
        before = self._draw_roi(widget)
        emitted = []
        widget.signal_shape_drawn.connect(emitted.append)

        widget._switch_mode(DisplayMode.PLATE)
        widget._sync_display()
        assert MANUAL_ROI_LAYER not in widget.viewer.layers and widget.shape_layer is None
        assert emitted == []  # the ROIs are set aside, not deleted

        widget._switch_mode(DisplayMode.MOSAIC)
        widget._sync_display()
        assert MANUAL_ROI_LAYER in widget.viewer.layers
        widget.enable_shape_drawing(True)
        assert len(emitted[-1]) == 1
        np.testing.assert_allclose(emitted[-1][0], before[0], atol=1e-9)

    def test_rois_survive_a_clear_while_plate_view_is_up(self, widget):
        widget.setPlateLayout(_plate_init())
        before = self._draw_roi(widget)
        widget._switch_mode(DisplayMode.PLATE)
        widget.clearAllLayers()
        widget._switch_mode(DisplayMode.MOSAIC)  # nothing imaged: no coordinates to draw them in yet
        widget._sync_display()
        assert MANUAL_ROI_LAYER not in widget.viewer.layers

        widget.updateTile(_update(_tile(100), 11.0, 11.0))
        widget._sync_display()
        assert MANUAL_ROI_LAYER in widget.viewer.layers
        widget.enable_shape_drawing(True)
        assert len(widget.shapes_mm) == 1
        np.testing.assert_allclose(widget.shapes_mm[0], before[0], atol=1e-9)


class TestSave:
    def _save(self, widget, qtbot, tmp_path, name="view"):
        target = str(tmp_path / name)
        with qtbot.waitSignal(widget.signal_view_saved, timeout=20000) as blocker:
            widget._dispatch_save(target)
        assert blocker.args == [target]
        return target

    def test_full_view(self, widget, qtbot, tmp_path):
        widget.updateTile(_update(_tile(100), 10.0, 10.0))
        widget.updateTile(_update(_tile(200), 12.05, 11.03))
        widget.updateTile(_update(_tile(300), 12.05, 11.03, channel="Fluorescence 488 nm Ex"))
        target = self._save(widget, qtbot, tmp_path)

        assert sorted(os.listdir(target)) == ["mosaic_mosaic_2um.ome.tiff", "mosaic_mosaic_2um.yaml"]
        saved = tifffile.imread(os.path.join(target, "mosaic_mosaic_2um.ome.tiff"))
        assert saved.shape == (2, 615, 1125) and saved.dtype == np.uint16  # the tiles' bounding box, no padding
        np.testing.assert_array_equal(saved[0], widget.canvas_array("BF"))
        np.testing.assert_array_equal(saved[1], widget.canvas_array("Fluorescence 488 nm Ex"))
        with tifffile.TiffFile(os.path.join(target, "mosaic_mosaic_2um.ome.tiff")) as tif:
            assert tif.is_ome and tif.series[0].axes == "CYX"
            assert "BF" in tif.ome_metadata and 'PhysicalSizeX="2.0"' in tif.ome_metadata
        with open(os.path.join(target, "mosaic_mosaic_2um.yaml")) as f:
            sidecar = yaml.safe_load(f)
        assert sidecar["mode"] == "mosaic" and sidecar["resolution_um"] == 2.0
        assert sidecar["channel_names"] == ["BF", "Fluorescence 488 nm Ex"]
        assert sidecar["whole_view_file"] == "mosaic_mosaic_2um.ome.tiff"
        # Where the file's first pixel is on the stage.
        assert sidecar["full"]["top_left_mm"] == pytest.approx([9.9, 9.9])
        assert sidecar["full"]["extents_mm"] == pytest.approx([9.9, 11.13, 9.9, 12.15])

    def test_plate_view_and_its_wells(self, widget, qtbot, tmp_path):
        widget.mode = DisplayMode.PLATE
        widget.setPlateLayout(_plate_init())
        _scan_wells(widget)
        target = self._save(widget, qtbot, tmp_path)

        saved = tifffile.imread(os.path.join(target, "mosaic_plate_2um.ome.tiff"))  # one channel: read as 2D
        assert saved.shape == (2 * SLOT, 3 * SLOT)  # the slots, with no padding
        np.testing.assert_array_equal(saved, _expected_plate_canvas())
        assert sorted(os.listdir(os.path.join(target, "wells"))) == ["A1_2um.tiff", "B3_2um.tiff"]
        b3 = tifffile.imread(os.path.join(target, "wells", "B3_2um.tiff"))
        np.testing.assert_array_equal(b3.squeeze(), _expected_plate_canvas()[SLOT:, 2 * SLOT :])
        with open(os.path.join(target, "mosaic_plate_2um.yaml")) as f:
            sidecar = yaml.safe_load(f)
        assert sidecar["plate"]["well_slot_shape_px"] == [SLOT, SLOT]
        assert sidecar["plate"]["well_slot_margin_px"] == 5
        assert sidecar["plate"]["well_origins_mm"] == {"A1": [10.0, 10.0], "B3": [28.0, 19.0]}
        assert sidecar["per_well_dir"] == "wells"

    def test_the_overview_is_written_in_strips(self, widget, qtbot, tmp_path, monkeypatch):
        monkeypatch.setattr(widgets_mosaic, "SAVE_STRIP_BYTES", 40_000)  # many strips, the last one short
        rng = np.random.default_rng(0)
        for x_mm in (10.0, 10.2, 10.4):
            for y_mm in (10.0, 10.2, 10.4, 10.55):
                widget.updateTile(_update(rng.integers(1, 4000, (TILE, TILE), dtype=np.uint16), x_mm, y_mm))
        target = self._save(widget, qtbot, tmp_path)
        path = os.path.join(target, "mosaic_mosaic_2um.ome.tiff")
        np.testing.assert_array_equal(tifffile.imread(path).squeeze(), widget.canvas_array("BF"))
        with tifffile.TiffFile(path) as tif:
            assert len(tif.pages[0].dataoffsets) > 5
        np.testing.assert_array_equal(tifffile.memmap(path).squeeze(), widget.canvas_array("BF"))  # still mappable

    def test_an_overview_too_large_is_saved_coarser(self, widget, qtbot, tmp_path, monkeypatch):
        monkeypatch.setattr(widgets_mosaic, "SAVE_OVERVIEW_MAX_BYTES", 200_000)
        widget.updateTile(_update(_tile(1000), 10.0, 10.0))
        widget.updateTile(_update(_tile(1000), 12.0, 11.0))  # 600 x 1100 px, 1.3 MB at full resolution
        target = self._save(widget, qtbot, tmp_path)
        # Two levels up: 8 um per pixel. The bounding box, 4950 to 5550 by 4950 to 6050, on the 4-pixel grid.
        assert sorted(os.listdir(target)) == ["mosaic_mosaic_8um.ome.tiff", "mosaic_mosaic_8um.yaml"]
        saved = tifffile.imread(os.path.join(target, "mosaic_mosaic_8um.ome.tiff")).squeeze()
        assert saved.shape == (151, 276)
        assert np.all(saved[1:24, 1:24] == 1000) and np.all(saved[-24:-1, -24:-1] == 1000)
        with open(os.path.join(target, "mosaic_mosaic_8um.yaml")) as f:
            sidecar = yaml.safe_load(f)
        assert sidecar["resolution_um"] == 2.0  # the mosaic's own pixel size
        assert sidecar["overview"] == {
            "resolution_um": 8.0,
            "pyramid_level": 2,
            "shape_px": [151, 276],
            "top_left_mm": pytest.approx([9.896, 9.896]),  # of the coarse file's first pixel
        }
        assert sidecar["full"]["top_left_mm"] == pytest.approx([9.9, 9.9])  # of the first pixel imaged

    def test_a_plate_overview_saved_coarser_and_its_wells_at_full_resolution(
        self, widget, qtbot, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(widgets_mosaic, "SAVE_OVERVIEW_MAX_BYTES", 40_000)
        widget.mode = DisplayMode.PLATE
        widget.setPlateLayout(_plate_init())
        _scan_wells(widget)
        target = self._save(widget, qtbot, tmp_path)

        assert sorted(os.listdir(target)) == ["mosaic_plate_8um.ome.tiff", "mosaic_plate_8um.yaml", "wells"]
        saved = tifffile.imread(os.path.join(target, "mosaic_plate_8um.ome.tiff"))
        # 210 px slots do not divide by 4: every well gets 53 pixels, the last of them half a slot's.
        assert saved.shape == (2 * 53, 3 * 53)
        assert sorted(os.listdir(os.path.join(target, "wells"))) == ["A1_2um.tiff", "B3_2um.tiff"]
        b3 = tifffile.imread(os.path.join(target, "wells", "B3_2um.tiff")).squeeze()
        np.testing.assert_array_equal(b3, _expected_plate_canvas()[SLOT:, 2 * SLOT :])
        with tifffile.TiffFile(os.path.join(target, "wells", "B3_2um.tiff")) as tif:
            assert tif.series[0].shape == (1, SLOT, SLOT)
        with open(os.path.join(target, "mosaic_plate_8um.yaml")) as f:
            sidecar = yaml.safe_load(f)
        # The plate geometry and the wells are at the mosaic's pixel size; the overview says its own.
        assert sidecar["resolution_um"] == 2.0 and sidecar["plate"]["well_slot_shape_px"] == [SLOT, SLOT]
        assert sidecar["overview"] == {"resolution_um": 8.0, "shape_px": [106, 159], "well_slot_shape_px": [53, 53]}
        # Slot (1, 2) starts where the sidecar says it does, and the two wells are as large as each other.
        y, x = 1 * 53, 2 * 53
        assert saved[y + 3, x + 3] == 500 and saved[y - 3, x + 3] == 0
        assert np.count_nonzero(saved[:53, :53]) == np.count_nonzero(saved[53:, 106:])

    def test_wells_alone_are_not_named_for_an_overview_that_was_not_written(self, widget, qtbot, tmp_path, monkeypatch):
        monkeypatch.setattr(widgets_mosaic, "SAVE_OVERVIEW_MAX_BYTES", 40_000)
        monkeypatch.setattr(control._def, "SAVE_DOWNSAMPLED_OVERVIEW", False)
        widget.mode = DisplayMode.PLATE
        widget.setPlateLayout(_plate_init())
        _scan_wells(widget)
        target = self._save(widget, qtbot, tmp_path)
        assert sorted(os.listdir(target)) == ["mosaic_plate_2um.yaml", "wells"]
        with open(os.path.join(target, "mosaic_plate_2um.yaml")) as f:
            sidecar = yaml.safe_load(f)
        assert sidecar["resolution_um"] == 2.0 and "overview" not in sidecar and "whole_view_file" not in sidecar

    def test_a_scan_with_no_wells_is_saved_as_full_view_though_plate_view_is_up(self, widget, qtbot, tmp_path):
        """Plate View left up for a Current Position scan still shows an earlier plate: the scan's own
        overview must not be that plate."""
        widget.mode = DisplayMode.PLATE
        widget.setPlateLayout(_plate_init())
        _scan_wells(widget)
        (tmp_path / "plate_run" / "0").mkdir(parents=True)  # as the acquisition makes it
        widget.set_acquisition_save_target(str(tmp_path / "plate_run"))
        with qtbot.waitSignal(widget.signal_view_saved, timeout=20000):
            widget.save_for_timepoint(0)
        assert "mosaic_plate_2um.ome.tiff" in os.listdir(tmp_path / "plate_run" / "0" / "mosaic_view")

        (tmp_path / "position_run" / "0").mkdir(parents=True)  # as the acquisition makes it
        widget.set_acquisition_save_target(str(tmp_path / "position_run"))
        widget.updateTile(_update(_tile(4000), 15.0, 15.0))
        with qtbot.waitSignal(widget.signal_view_saved, timeout=20000):
            widget.save_for_timepoint(0)
        saved = sorted(os.listdir(tmp_path / "position_run" / "0" / "mosaic_view"))
        assert saved == ["mosaic_mosaic_2um.ome.tiff", "mosaic_mosaic_2um.yaml"]
        # Save View still saves the view that is up.
        assert "mosaic_plate_2um.ome.tiff" in os.listdir(self._save(widget, qtbot, tmp_path))

    def test_file_names_keep_a_pixel_size_below_one_micron(self, widget):
        assert [widget._resolution_tag(um) for um in (0.5, 2.0, 2.5, 16.0)] == ["0.5um", "2um", "2.5um", "16um"]

    def test_shutdown_waits_for_a_save_in_flight(self, widget, tmp_path):
        widget.updateTile(_update(_tile(100), 10.0, 10.0))
        widget._dispatch_save(str(tmp_path / "v"))
        widget.shutdown()
        assert sorted(os.listdir(tmp_path / "v")) == ["mosaic_mosaic_2um.ome.tiff", "mosaic_mosaic_2um.yaml"]
        widget.shutdown()  # the application's cleanup and the widget's own close both call it

    def test_tiles_that_arrive_after_the_snapshot_are_not_in_the_file(self, widget, tmp_path):
        widget.updateTile(_update(_tile(100), 10.0, 10.0))
        snapshot = widget._snapshot_for_save()
        widget.updateTile(_update(_tile(999), 10.0, 10.0))  # the next time point writes the same place
        widget.updateTile(_update(_tile(999), 14.0, 14.0))
        saved_dirs = []
        widget.signal_view_saved.connect(saved_dirs.append)
        widget._write_save_snapshot(str(tmp_path / "v"), snapshot)
        saved = tifffile.imread(str(tmp_path / "v" / "mosaic_mosaic_2um.ome.tiff")).squeeze()
        assert saved.shape == (TILE, TILE) and np.all(saved == 100)
        assert saved_dirs == [str(tmp_path / "v")]

    def test_save_view_writes_the_overview_when_the_automatic_save_is_off(self, widget, qtbot, tmp_path, monkeypatch):
        """The TIFFs are an export: off by default at the end of a time point, always there on request."""
        monkeypatch.setattr(control._def, "SAVE_DOWNSAMPLED_OVERVIEW", False)
        monkeypatch.setattr(control._def, "SAVE_DOWNSAMPLED_WELL_IMAGES", False)
        widget.mode = DisplayMode.PLATE
        widget.setPlateLayout(_plate_init())
        _scan_wells(widget)
        (tmp_path / "run" / "0").mkdir(parents=True)  # as the acquisition makes it
        widget.set_acquisition_save_target(str(tmp_path / "run"))
        widget.save_for_timepoint(0)
        widget._save_executor.submit(lambda: None).result(timeout=20)
        assert os.listdir(tmp_path / "run" / "0") == []

        monkeypatch.setattr(
            widgets_mosaic.QFileDialog, "getExistingDirectory", lambda *a, **k: str(tmp_path / "picked")
        )
        with qtbot.waitSignal(widget.signal_view_saved, timeout=20000) as blocker:
            widget._on_save_clicked()
        saved = blocker.args[0]
        assert tifffile.imread(os.path.join(saved, "mosaic_plate_2um.ome.tiff")).shape == (2 * SLOT, 3 * SLOT)
        assert not os.path.exists(os.path.join(saved, "wells")), "the per-well images follow their own setting"

    def test_nothing_to_save(self, widget, tmp_path):
        origins = {well: (x0, y0) for well, (_, _, x0, y0) in WELLS.items()}
        widget.setPlateLayout(_plate_init(origins=origins))
        _scan_wells(widget)
        # The plate was moved: the new layout emptied the stores.
        widget.setPlateLayout(_plate_init(origins={well: (x + 1.0, y + 1.0) for well, (x, y) in origins.items()}))
        assert widget._snapshot_for_save() is None

    def test_a_time_point_is_saved_without_the_wells_of_earlier_acquisitions(self, widget, qtbot, tmp_path):
        """They stay in the view. The file is of the acquisition that wrote it."""
        widget.mode = DisplayMode.PLATE
        widget.setPlateLayout(_plate_init())
        _scan_wells(widget)
        widget.setPlateLayout(_plate_init(well_ids=("A1",)))
        row, col, x0, y0 = WELLS["A1"]
        widget.updateTile(_update(_tile(5000), x0 + 0.1, y0 + 0.1, well_id="A1", well_origin_mm=(x0, y0)))
        (tmp_path / "run" / "0").mkdir(parents=True)  # as the acquisition makes it
        widget.set_acquisition_save_target(str(tmp_path / "run"))
        with qtbot.waitSignal(widget.signal_view_saved, timeout=20000):
            widget.save_for_timepoint(0)
        folder = tmp_path / "run" / "0" / "mosaic_view"
        saved = tifffile.imread(str(folder / "mosaic_plate_2um.ome.tiff")).squeeze()
        assert saved.shape == (2 * SLOT, 3 * SLOT) and np.all(saved[5:105, 5:105] == 5000)
        assert not saved[SLOT:, :].any(), "B3 was scanned by the earlier acquisition"
        assert os.listdir(folder / "wells") == ["A1_2um.tiff"]
        with open(folder / "mosaic_plate_2um.yaml") as f:
            assert list(yaml.safe_load(f)["plate"]["well_origins_mm"]) == ["A1"]
        # Save View saves the view, with both.
        shown = tifffile.imread(os.path.join(self._save(widget, qtbot, tmp_path), "mosaic_plate_2um.ome.tiff"))
        assert shown.squeeze()[SLOT:, :].any()

    def test_a_time_point_is_saved_without_what_an_earlier_scan_left_around_and_under_it(self, widget, qtbot, tmp_path):
        """A1 is scanned whole in two channels, then its middle in one. The second acquisition's files are of
        what it scanned: not the rest of the well, and not the channel it did not take."""
        widget.mode = DisplayMode.PLATE
        widget.setPlateLayout(_plate_init(well_ids=("A1",)))
        row, col, x0, y0 = WELLS["A1"]
        for channel in ("BF", "DAPI"):
            for fy in range(2):
                for fx in range(2):
                    widget.updateTile(
                        _update(
                            _tile(700),
                            x0 + 0.1 + fx * 0.2,
                            y0 + 0.1 + fy * 0.2,
                            channel,
                            well_id="A1",
                            well_origin_mm=(x0, y0),
                        )
                    )
        widget.ingest.submit_run_start()  # the next acquisition: one field of view in the middle of the well
        widget.setPlateLayout(_plate_init(well_ids=("A1",), slot_mm=(0.2, 0.2), fov_grid=(1, 1)))
        widget.updateTile(_update(_tile(5000), x0 + 0.2, y0 + 0.2, well_id="A1", well_origin_mm=(x0 + 0.1, y0 + 0.1)))
        (tmp_path / "run" / "0").mkdir(parents=True)  # as the acquisition makes it
        widget.set_acquisition_save_target(str(tmp_path / "run"))
        with qtbot.waitSignal(widget.signal_view_saved, timeout=20000):
            widget.save_for_timepoint(0)
        folder = tmp_path / "run" / "0" / "mosaic_view"
        small = 100 + 2 * 5  # the slot of the 0.2 mm scan
        with tifffile.TiffFile(str(folder / "mosaic_plate_2um.ome.tiff")) as tif:
            saved = tif.asarray().squeeze()
        assert saved.shape == (2 * small, 3 * small), "one channel, slots the size of this acquisition's scan"
        assert np.all(saved[5:105, 5:105] == 5000) and set(np.unique(saved)) <= {0, 5000, 700}
        assert not (saved[:small, :small] == 700)[5:105, 5:105].any()
        well = tifffile.imread(str(folder / "wells" / "A1_2um.tiff")).squeeze()
        assert well.shape == (small, small) and np.all(well[5:105, 5:105] == 5000)
        with open(folder / "mosaic_plate_2um.yaml") as f:
            sidecar = yaml.safe_load(f)
        assert sidecar["plate"]["well_slot_shape_px"] == [small, small]
        assert sidecar["plate"]["well_origins_mm"] == {"A1": pytest.approx([x0 + 0.1, y0 + 0.1])}
        # The view still holds all of it, and Save View saves the view.
        shown = tifffile.imread(os.path.join(self._save(widget, qtbot, tmp_path), "mosaic_plate_2um.ome.tiff"))
        assert shown.shape == (2, 2 * SLOT, 3 * SLOT) and (shown == 700).any() and (shown == 5000).any()

    def test_a_full_view_time_point_ends_where_the_acquisition_s_tiles_end(self, widget, qtbot, tmp_path):
        widget.updateTile(_update(_tile(700), 5.0, 5.0, "DAPI"))  # an earlier acquisition, somewhere else
        widget.updateTile(_update(_tile(700), 5.0, 5.0))
        widget.ingest.submit_run_start()
        widget.updateTile(_update(_tile(5000), 10.0, 10.0))
        widget.updateTile(_update(_tile(6000), 10.2, 10.0))
        (tmp_path / "run" / "0").mkdir(parents=True)  # as the acquisition makes it
        widget.set_acquisition_save_target(str(tmp_path / "run"))
        with qtbot.waitSignal(widget.signal_view_saved, timeout=20000):
            widget.save_for_timepoint(0)
        folder = tmp_path / "run" / "0" / "mosaic_view"
        saved = tifffile.imread(str(folder / "mosaic_mosaic_2um.ome.tiff")).squeeze()
        assert saved.shape == (TILE, 2 * TILE) and np.all(saved[:, :TILE] == 5000) and np.all(saved[:, TILE:] == 6000)
        with open(folder / "mosaic_mosaic_2um.yaml") as f:
            assert yaml.safe_load(f)["full"]["top_left_mm"] == pytest.approx([9.9, 9.9])

    def test_a_time_point_s_folder_that_was_taken_away_is_not_made_again(self, widget, qtbot, tmp_path):
        """A time point's folder may be uploaded and removed while the acquisition runs: a save that gets its
        turn after that leaves it gone."""
        widget.ingest.submit_run_start()
        widget.updateTile(_update(_tile(5000), 10.0, 10.0))
        widget.set_acquisition_save_target(str(tmp_path / "run"))  # time point 0's folder is not there
        with qtbot.waitSignal(widget.signal_view_saved, timeout=20000):  # said all the same: nobody waits for it
            widget.save_for_timepoint(0)
        assert not (tmp_path / "run").exists()


def _look_at(widget, x_mm, y_mm, zoom):
    """Centre the view on a stage position. The layers' world coordinates are um from the canvas origin."""
    top, left = widget.top_left_coordinate
    widget.viewer.camera.center = (0, (y_mm - top) * 1000, (x_mm - left) * 1000)
    widget.viewer.camera.zoom = zoom


class TestTheOverviewOfATimePoint:
    """Saved by default, under a size limit, and before its folder's .done."""

    def _run(self, widget, tmp_path, name="run"):
        (tmp_path / name / "0").mkdir(parents=True)  # as the acquisition makes it
        widget.set_acquisition_save_target(str(tmp_path / name))
        return str(tmp_path / name / "0")

    def test_it_is_saved_by_default_and_the_well_images_are_not(self):
        # As the file says it, whatever a machine's saved preferences have made of the values.
        source = open(control._def.__file__, encoding="utf-8").read()
        assert "\nSAVE_DOWNSAMPLED_OVERVIEW = True" in source
        assert "\nSAVE_DOWNSAMPLED_WELL_IMAGES = False" in source
        assert "\nMOSAIC_OVERVIEW_MAX_GB_PER_TIME_POINT = 0.5" in source

    def test_it_is_written_at_the_pixel_size_decided_when_the_acquisition_started(
        self, widget, qtbot, tmp_path, monkeypatch
    ):
        """An acquisition whose overview would pass the limit at the mosaic's pixel size gets a coarser one
        when it starts, from what it plans to scan: every time point is written at it, whatever the limit
        is changed to meanwhile. Save View is not held to it."""
        monkeypatch.setattr(control._def, "SAVE_DOWNSAMPLED_OVERVIEW", True)
        # Two tiles 2 mm and 1 mm apart: 600 x 1100 px, 1.3 MB at the mosaic's 2 um.
        widget.ingest.submit_run_start(
            OverviewPlan(pixel_size_um=2.0, max_bytes=200_000, channels=1, itemsize=2, extent_mm=(1.2, 2.2))
        )
        monkeypatch.setattr(control._def, "MOSAIC_OVERVIEW_MAX_GB_PER_TIME_POINT", 1000 / 1024**3)  # too late
        widget.updateTile(_update(_tile(1000), 10.0, 10.0))
        widget.updateTile(_update(_tile(1000), 12.0, 11.0))
        (tmp_path / "run" / "1").mkdir(parents=True)
        folder = self._run(widget, tmp_path)
        for time_point in (0, 1):
            with qtbot.waitSignal(widget.signal_view_saved, timeout=20000):
                widget.save_for_timepoint(time_point)
            saved = os.path.join(os.path.dirname(folder), str(time_point), "mosaic_view")
            assert sorted(os.listdir(saved)) == ["mosaic_mosaic_5.5um.ome.tiff", "mosaic_mosaic_5.5um.yaml"]
        path = os.path.join(saved, "mosaic_mosaic_5.5um.ome.tiff")
        assert 150_000 < os.path.getsize(path) < 200_000 + 4096, "under the limit, and not far under"
        image = tifffile.imread(path).squeeze()
        assert image.shape == (219, 400)  # 600 x 1100 px of 2 um, in 5.5 um pixels
        # A tile is 200 um: 36 pixels of 5.5 um, the ones on its edge part empty.
        assert np.all(image[1:35, 1:35] == 1000) and np.all(image[-35:-2, -35:-2] == 1000)
        assert np.all(image[:36, 40:] == 0) and image.max() == 1000
        # As bright in all as the mosaic: nothing is lost or counted twice. (The pixels on the canvas's last
        # row and column are the mean of what the canvas has of them, which makes it a little more.)
        assert image.sum() * 2.75**2 == pytest.approx(2 * TILE * TILE * 1000, rel=0.02)
        with tifffile.TiffFile(path) as tif:
            assert 'PhysicalSizeX="5.5"' in tif.ome_metadata
        with open(os.path.join(saved, "mosaic_mosaic_5.5um.yaml")) as f:
            sidecar = yaml.safe_load(f)
        assert sidecar["resolution_um"] == 2.0  # the mosaic's own pixel size
        assert sidecar["overview"] == {
            "resolution_um": 5.5,
            "shape_px": [219, 400],
            "top_left_mm": pytest.approx([9.9, 9.9]),
        }

        target = str(tmp_path / "by_hand")
        with qtbot.waitSignal(widget.signal_view_saved, timeout=20000):
            widget._dispatch_save(target)
        assert "mosaic_mosaic_2um.ome.tiff" in os.listdir(target)

    def test_in_many_strips_it_is_the_same_image(self, widget, qtbot, tmp_path, monkeypatch):
        plan = OverviewPlan(pixel_size_um=2.0, max_bytes=110_000, channels=1, itemsize=2, extent_mm=(0.75, 0.6))
        rng = np.random.default_rng(0)

        def scan(name):
            widget.ingest.submit_run_start(plan)
            for x_mm in (10.0, 10.2, 10.4):
                for y_mm in (10.0, 10.2, 10.4, 10.55):
                    widget.updateTile(_update(rng.integers(1, 4000, (TILE, TILE), dtype=np.uint16), x_mm, y_mm))
            folder = self._run(widget, tmp_path, name)
            with qtbot.waitSignal(widget.signal_view_saved, timeout=20000):
                widget.save_for_timepoint(0)
            (name,) = [n for n in os.listdir(os.path.join(folder, "mosaic_view")) if n.endswith(".tiff")]
            return os.path.join(folder, "mosaic_view", name)

        rng = np.random.default_rng(0)
        whole = scan("whole")
        assert os.path.basename(whole) == "mosaic_mosaic_3um.ome.tiff"
        monkeypatch.setattr(widgets_mosaic, "SAVE_STRIP_BYTES", 12_000)
        rng = np.random.default_rng(0)
        strips = scan("strips")
        with tifffile.TiffFile(strips) as tif:
            assert len(tif.pages[0].dataoffsets) > 5
        np.testing.assert_array_equal(tifffile.imread(strips), tifffile.imread(whole))
        # And it is the mosaic, each pixel the mean of the 1.5 x 1.5 mosaic pixels under it.
        import cv2

        mosaic = widget.canvas_array("BF")[:375, :300]
        expected = cv2.resize(mosaic, (200, 250), interpolation=cv2.INTER_AREA)
        assert np.abs(tifffile.imread(whole).squeeze().astype(int) - expected.astype(int)).max() <= 1

    def test_a_plate_s_wells_each_get_a_whole_number_of_pixels(self, widget, qtbot, tmp_path):
        widget.mode = DisplayMode.PLATE
        widget.ingest.submit_run_start(
            OverviewPlan(
                pixel_size_um=2.0,
                max_bytes=100_000,
                channels=1,
                itemsize=2,
                extent_mm=(9.4, 18.4),
                plate=(2, 3),
                well_extent_mm=(0.4, 0.4),
            )
        )
        widget.setPlateLayout(_plate_init())
        _scan_wells(widget)
        folder = self._run(widget, tmp_path)
        with qtbot.waitSignal(widget.signal_view_saved, timeout=20000):
            widget.save_for_timepoint(0)
        saved = os.path.join(folder, "mosaic_view")
        assert sorted(os.listdir(saved)) == ["mosaic_plate_5um.ome.tiff", "mosaic_plate_5um.yaml", "wells"]
        image = tifffile.imread(os.path.join(saved, "mosaic_plate_5um.ome.tiff")).squeeze()
        assert image.shape == (2 * 84, 3 * 84) and image.nbytes <= 100_000  # a 210 px slot of 2 um: 84 px of 5 um
        with open(os.path.join(saved, "mosaic_plate_5um.yaml")) as f:
            sidecar = yaml.safe_load(f)
        assert sidecar["overview"] == {"resolution_um": 5.0, "shape_px": [168, 252], "well_slot_shape_px": [84, 84]}
        assert sidecar["plate"]["well_slot_shape_px"] == [SLOT, SLOT]  # at the mosaic's pixel size
        # Slot (1, 2) is B3 and starts where the sidecar says; the slot above it was not scanned. Each of
        # its four fields of view is 40 px, behind a 2 px margin.
        y, x = 1 * 84, 2 * 84
        assert np.all(image[y + 3 : y + 41, x + 3 : x + 41] == 500) and np.all(
            image[y + 43 : y + 81, x + 43 : x + 81] == 800
        )
        assert not image[:84, x:].any() and np.all(image[3:41, 3:41] == 100)
        assert sorted(os.listdir(os.path.join(saved, "wells"))) == ["A1_2um.tiff", "B3_2um.tiff"]

    def test_no_limit_of_its_own_leaves_the_widget_s(self, monkeypatch):
        monkeypatch.setattr(control._def, "MOSAIC_OVERVIEW_MAX_GB_PER_TIME_POINT", 0.0)
        assert widgets_mosaic.timepoint_overview_max_bytes() == widgets_mosaic.SAVE_OVERVIEW_MAX_BYTES
        monkeypatch.setattr(control._def, "MOSAIC_OVERVIEW_MAX_GB_PER_TIME_POINT", 0.5)
        assert widgets_mosaic.timepoint_overview_max_bytes() == 512 * 1024**2
        monkeypatch.setattr(control._def, "MOSAIC_OVERVIEW_MAX_GB_PER_TIME_POINT", 100.0)
        assert widgets_mosaic.timepoint_overview_max_bytes() == widgets_mosaic.SAVE_OVERVIEW_MAX_BYTES

    def test_the_folder_is_told_when_its_view_is_saved(self, widget, qtbot, tmp_path, monkeypatch):
        monkeypatch.setattr(control._def, "SAVE_DOWNSAMPLED_OVERVIEW", True)
        widget.updateTile(_update(_tile(1000), 10.0, 10.0))
        folder = self._run(widget, tmp_path)
        saved = widget.expect_timepoint_save(folder, 60.0)
        assert saved is not None and not saved.done()
        assert widget.expect_timepoint_save(folder, 60.0) is saved  # asked twice: the one save
        assert widget.timepoint_saves_pending() == [saved]
        seen = []
        saved.add_done_callback(lambda _f: seen.append(sorted(os.listdir(os.path.join(folder, "mosaic_view")))))
        with qtbot.waitSignal(widget.signal_view_saved, timeout=20000):
            widget.save_for_timepoint(0)
        assert saved.result(timeout=20) is True
        qtbot.waitUntil(lambda: bool(seen), timeout=5000)  # the callbacks follow the result by a moment
        # Everything was in the folder when the future was done: nothing follows the .done.
        assert seen == [["mosaic_mosaic_2um.ome.tiff", "mosaic_mosaic_2um.yaml"]]
        assert widget.timepoint_saves_pending() == [] and widget._pending_saves == {}

    def test_the_folder_does_not_wait_for_a_save_that_is_not_made(self, widget, qtbot, tmp_path, monkeypatch):
        monkeypatch.setattr(control._def, "SAVE_DOWNSAMPLED_OVERVIEW", False)
        monkeypatch.setattr(control._def, "SAVE_DOWNSAMPLED_WELL_IMAGES", False)
        folder = self._run(widget, tmp_path)
        assert widget.expect_timepoint_save(folder, 60.0) is None  # nothing is saved automatically

        monkeypatch.setattr(control._def, "SAVE_DOWNSAMPLED_OVERVIEW", True)
        saved = widget.expect_timepoint_save(folder, 60.0)
        widget.save_for_timepoint(0)  # nothing in the mosaic: there is no view to save
        assert saved.result(timeout=20) is True
        assert os.listdir(folder) == [] and widget._pending_saves == {}

        # Turned off between the end of the time point and its save.
        widget.updateTile(_update(_tile(1000), 10.0, 10.0))
        saved = widget.expect_timepoint_save(folder, 60.0)
        monkeypatch.setattr(control._def, "SAVE_DOWNSAMPLED_OVERVIEW", False)
        widget.save_for_timepoint(0)
        assert saved.result(timeout=20) is True
        assert os.listdir(folder) == []

    @pytest.mark.parametrize("what", ["_write_tiff_strips", "_snapshot_for_save"])
    def test_the_folder_is_told_when_the_save_of_its_view_fails(self, widget, tmp_path, monkeypatch, what):
        """The view should be in the folder and is not: False, on which the folder gets no .done."""

        def fails(*args, **kwargs):
            raise OSError("the disk is full")

        monkeypatch.setattr(control._def, "SAVE_DOWNSAMPLED_OVERVIEW", True)
        monkeypatch.setattr(widget, what, fails)
        widget.updateTile(_update(_tile(1000), 10.0, 10.0))
        saved = widget.expect_timepoint_save(self._run(widget, tmp_path), 60.0)
        try:
            widget.save_for_timepoint(0)
        except OSError:
            pass  # of the snapshot, on this thread
        assert saved.result(timeout=20) is False
        assert widget._pending_saves == {}

    def test_a_save_that_was_waited_for_long_enough_puts_nothing_into_the_folder(
        self, widget, qtbot, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(control._def, "SAVE_DOWNSAMPLED_OVERVIEW", True)
        widget.updateTile(_update(_tile(1000), 10.0, 10.0))
        folder = self._run(widget, tmp_path)
        saved = widget.expect_timepoint_save(folder, 0.05)
        assert saved.result(timeout=20) is False  # given up: the folder gets no .done
        assert widget.timepoint_saves_pending() == []
        widget.save_for_timepoint(0)  # the end of the time point reaches the view only now
        widget._save_executor.submit(lambda: None).result(timeout=20)
        assert os.listdir(folder) == [] and widget._pending_saves == {}

    @pytest.mark.parametrize("when", ["before the first strip", "before the file gets its name"])
    def test_a_save_given_up_while_it_is_written_leaves_no_file(self, widget, qtbot, tmp_path, monkeypatch, when):
        import threading
        import time

        monkeypatch.setattr(control._def, "SAVE_DOWNSAMPLED_OVERVIEW", True)
        widget.updateTile(_update(_tile(1000), 10.0, 10.0))
        folder = self._run(widget, tmp_path)
        saved = widget.expect_timepoint_save(folder, 600.0)
        pending = widget._pending_saves[widget._folder_key(folder)]
        real_imwrite = widgets_mosaic.tifffile.imwrite

        def time_runs_out():
            threading.Thread(target=pending.give_up, daemon=True).start()  # as its timer does
            while not pending.gave_up:
                time.sleep(0.005)

        def imwrite(path, data, **kwargs):
            if when == "before the first strip":
                time_runs_out()
            real_imwrite(path, data, **kwargs)
            time_runs_out()

        monkeypatch.setattr(widgets_mosaic.tifffile, "imwrite", imwrite)
        seen = []
        # What is in the folder when the save counts as given up: the write has stopped and left nothing.
        saved.add_done_callback(lambda _f: seen.append(os.listdir(os.path.join(folder, "mosaic_view"))))
        with qtbot.waitSignal(widget.signal_view_saved, timeout=20000):
            widget.save_for_timepoint(0)
        assert saved.result(timeout=20) is False
        qtbot.waitUntil(lambda: bool(seen), timeout=5000)  # the callbacks follow the result by a moment
        assert seen == [[]]
        assert os.listdir(os.path.join(folder, "mosaic_view")) == []  # neither the TIFF, nor its part, nor the YAML

    def test_closing_lets_go_of_the_folders_that_still_wait(self, widget, qtbot, tmp_path, monkeypatch):
        monkeypatch.setattr(control._def, "SAVE_DOWNSAMPLED_OVERVIEW", True)
        folder = self._run(widget, tmp_path)
        saved = widget.expect_timepoint_save(folder, 600.0)
        widget.shutdown()
        assert saved.result(timeout=20) is True  # its time point never ended: there is no view to miss
        assert widget.expect_timepoint_save(folder, 600.0) is None


@pytest.fixture
def shown(widget, qtbot):
    """The widget on screen, with a canvas that really paints (skipped where it does not)."""
    widget.resize(1200, 800)
    widget.show()
    qtbot.waitExposed(widget)
    # Whether OpenGL works here is settled with an ordinary napari image, not with the mosaic's own layers:
    # a mosaic that stops painting must fail these tests, not skip them.
    probe = widget.viewer.add_image(np.full((64, 64), 4000, np.uint16), name="probe", contrast_limits=(0, 4000))
    qtbot.wait(200)
    try:
        shot = widget.viewer.screenshot(canvas_only=True, flash=False)
    except Exception as e:  # no usable OpenGL
        pytest.skip(f"the napari canvas does not paint here: {e}")
    if shot[..., :3].max() < 100:
        pytest.skip("the napari canvas does not paint here")
    widget.viewer.layers.remove(probe)
    return widget


class TestOnScreen:
    def test_tiles_between_two_frames_cost_one_redraw(self, shown, qtbot, monkeypatch):
        widget = shown
        widget.updateTile(_update(_tile(1000), 2.0, 2.0))
        widget.updateTile(_update(_tile(1000), 30.0, 20.0))
        qtbot.wait(150)
        syncs = []
        real = widget._sync_display
        monkeypatch.setattr(widget, "_sync_display", lambda: (syncs.append(1), real())[1])
        for i in range(20):
            widget.updateTile(_update(_tile(2000), 4.0 + i * 0.2, 4.0))  # inside the canvas
        assert syncs == []  # nothing drawn inside updateTile
        qtbot.waitUntil(lambda: len(syncs) >= 1, timeout=2000)
        qtbot.wait(150)
        assert len(syncs) == 1

    def test_a_tile_costs_the_screen_not_the_canvas(self, shown, qtbot):
        """On a canvas wider than any texture, at every zoom: what is read for a tile is bounded by the viewport."""
        widget = shown
        channels = ["Fluorescence 405 nm Ex", "Fluorescence 488 nm Ex", "Fluorescence 561 nm Ex"]
        for channel in channels:
            widget.updateTile(_update(_tile(1000), 2.0, 2.0, channel))
            widget.updateTile(_update(_tile(1000), 92.0, 62.0, channel))  # 45 000 x 30 000 px
        qtbot.wait(300)
        assert max(widget._layout.shape) > 45_000
        canvas_size = widget.viewer.window._qt_viewer.canvas.size
        viewport = int(canvas_size[0]) * int(canvas_size[1])

        def cost_of_a_fov(x_mm, y_mm):
            qtbot.wait(100)
            before = LazyLevel.pixels_read
            for channel in channels:
                widget.updateTile(_update(_tile(3000), x_mm, y_mm, channel))
            qtbot.wait(200)
            return (LazyLevel.pixels_read - before) / len(channels)

        whole = cost_of_a_fov(40.0, 30.0)
        _look_at(widget, 40.0, 30.0, zoom=0.5)  # on the tile; one screen pixel = one mosaic pixel
        full_resolution = cost_of_a_fov(40.0, 30.0)
        assert widget.viewer.layers[channels[0]].data_level == 0
        widget.viewer.camera.zoom = 0.05
        between = cost_of_a_fov(40.0, 30.0)

        # napari reads the visible part at a level no finer than the screen, with some margin around it.
        for cost in (whole, full_resolution, between):
            assert cost < 6 * viewport, (whole, full_resolution, between, viewport)

    def test_equal_channels_show_at_equal_brightness_on_a_canvas_wider_than_one_texture(self, shown, qtbot):
        """napari draws a canvas wider than one texture as tiles, and draws each twice: with additive blending
        every channel but the bottom one came out twice as bright. Pyramid layers never take that path."""
        widget = shown
        red, green = "Fluorescence 638 nm Ex", "Fluorescence 488 nm Ex"
        for channel in (red, green):
            widget.updateTile(_update(_tile(2000, (500, 500)), 2.0, 2.0, channel))
            widget.updateTile(_update(_tile(2000, (500, 500)), 92.0, 2.0, channel))  # 45 000 px wide
        qtbot.wait(200)
        for zoom in (0.5, 0.02):
            _look_at(widget, 2.0, 2.0, zoom)
            qtbot.wait(300)
            shot = widget.viewer.screenshot(canvas_only=True, flash=False)[..., :3].astype(int)
            lit = shot[shot.sum(axis=2) > 60]
            assert len(lit) > 50
            r, g, b = np.median(lit, axis=0)
            # 2000 of 4000 in both channels: half red plus half green.
            assert abs(r - g) <= 12 and 100 <= r <= 160 and b <= 30, (zoom, r, g, b)

    def test_switching_to_a_smaller_canvas_while_zoomed_into_a_far_corner(self, shown, qtbot):
        """The plate canvas is much smaller than the full view here, and the camera sits far outside it."""
        widget = shown
        widget.setPlateLayout(_plate_init())
        _scan_wells(widget)
        widget.updateTile(_update(_tile(1500), 95.0, 65.0))  # a far tile: Full View is about 43 000 px wide
        qtbot.wait(200)
        assert max(widget._layout.shape) > 40_000
        _look_at(widget, 95.0, 65.0, zoom=0.5)
        qtbot.wait(200)
        assert widget.viewer.layers["BF"].data_level == 0

        widget.plate_view_button.click()
        qtbot.wait(300)
        assert widget.mode == DisplayMode.PLATE and isinstance(widget._layout, PlateLayout)
        plate = widget.viewer.screenshot(canvas_only=True, flash=False)[..., :3]
        assert (plate.max(axis=2) > 20).mean() > 0.05  # the plate, fitted to the view

        widget.full_view_button.click()
        qtbot.wait(300)
        shot = widget.viewer.screenshot(canvas_only=True, flash=False)[..., :3]
        assert isinstance(widget._layout, FullLayout) and shot.max() > 20

        widget.plate_view_button.click()
        qtbot.wait(300)
        again = widget.viewer.screenshot(canvas_only=True, flash=False)[..., :3]
        np.testing.assert_array_equal(again, plate)  # the well boundaries too

    def test_tiles_that_arrive_while_hidden_show_when_the_tab_comes_back(self, shown, qtbot):
        widget = shown
        widget.updateTile(_update(_tile(3000), 2.0, 2.0))
        qtbot.wait(150)
        widget.hide()
        widget.updateTile(_update(_tile(3000), 8.0, 6.0))  # grows the canvas while hidden
        qtbot.wait(100)
        assert not widget._display_timer.isActive()
        widget.show()
        qtbot.waitExposed(widget)
        qtbot.wait(300)
        assert widget._layout == widget._target_layout()
        shot = widget.viewer.screenshot(canvas_only=True, flash=False)[..., :3]
        lit_columns = np.flatnonzero((shot.max(axis=2) > 60).any(axis=0))
        assert lit_columns.max() - lit_columns.min() > shot.shape[1] * 0.4  # both tiles, far apart

    def test_a_removed_layer_is_freed_in_the_canvas_own_opengl_context(self, shown, qtbot, monkeypatch):
        """napari frees a removed layer's OpenGL objects at once, in whichever context is current. Mesa before the
        middle of 2024 cannot have a shader freed from another context than the one that drew with it: Ubuntu
        22.04's software graphics then draws the next frame without a vertex shader, a segmentation fault."""
        from qtpy.QtGui import QOffscreenSurface, QOpenGLContext
        from vispy.gloo import glir

        widget = shown
        widget.updateTile(_update(_tile(1000), 2.0, 2.0))
        qtbot.wait(200)
        widget.viewer.screenshot(canvas_only=True, flash=False)  # drawn, so the layer has a program to free
        canvas = widget.viewer.window._qt_viewer.canvas.native

        freed_in = []
        free = glir.GlirProgram.delete
        monkeypatch.setattr(
            glir.GlirProgram, "delete", lambda self: (freed_in.append(QOpenGLContext.currentContext()), free(self))[1]
        )
        other, surface = QOpenGLContext(), QOffscreenSurface()
        surface.create()
        assert other.create() and other.makeCurrent(surface)
        try:
            widget.clearAllLayers()
        finally:
            other.doneCurrent()

        assert freed_in, "no program was freed"
        assert [context for context in freed_in if context is not canvas.context()] == []


def test_a_frame_shown_before_the_image_display_has_seen_one(qtbot, widget):
    """The contrast manager learns the camera's pixel type from the image display. The mosaic gets its frames
    straight from the acquisition, and can be first."""
    from control.core.contrast_manager import ContrastManager

    widget.contrastManager = ContrastManager()
    widget.updateTile(_update(_tile(100), 10.0, 10.0))
    assert tuple(widget.viewer.layers["BF"].contrast_limits) == (0, 65535)
    assert widget.contrastManager.acquisition_dtype == np.uint16


class TestFedFromOtherThreads:
    """An acquisition hands its frames to the widget's ingestion from its own threads. The widget is told
    there is something new and catches up when the event loop gets to it."""

    @staticmethod
    def _from_another_thread(work):
        import threading

        thread = threading.Thread(target=work)
        thread.start()
        thread.join()

    def test_frames_show_without_the_widget_being_called(self, widget, qtbot):
        self._from_another_thread(
            lambda: [widget.ingest.submit_tile(_update(_tile(100 + n), 10.0 + 0.2 * n, 10.0), 2.0) for n in range(3)]
        )
        assert widget._stores == {} and len(widget.viewer.layers) == 0, "nothing yet: the event loop has not run"
        qtbot.waitUntil(lambda: "BF" in widget._stores and widget._data_bounds() == (4950, 5050, 4950, 5250))
        assert widget.layers_initialized and "BF" in widget.viewer.layers
        canvas = widget.canvas_array("BF")
        assert [int(canvas[50, 50 + 100 * n]) for n in range(3)] == [100, 101, 102]
        widget._sync_display()  # the redraw, which the hidden widget leaves for when it is shown
        np.testing.assert_array_equal(_top(widget)[:50, :150], canvas[::2, ::2])

    def test_the_widget_looks_once_for_a_burst_of_frames(self, widget, qtbot, monkeypatch):
        """Its work does not grow with how many frames came while it was busy."""
        shown = []
        show_state = widget._show_state
        monkeypatch.setattr(
            widget, "_show_state", lambda state, dirty: (shown.append(state.revision), show_state(state, dirty))
        )
        self._from_another_thread(
            lambda: [
                widget.ingest.submit_tile(_update(_tile(100), 10.0 + 0.2 * (n % 40), 10.0 + 0.2 * (n // 40)), 2.0)
                for n in range(200)
            ]
        )
        widget.ingest.flush()
        qtbot.waitUntil(lambda: widget._data_bounds() == (4950, 5450, 4950, 8950))
        assert 1 <= len(shown) <= 3
        assert np.all(widget.canvas_array("BF") == 100)

    def test_a_time_point_is_saved_as_it_was_when_it_ended(self, widget, qtbot, tmp_path):
        """The next time point's frames are already handed in when the widget gets to the save."""

        def acquire():
            widget.ingest.submit_tile(_update(_tile(100), 10.0, 10.0), 2.0)
            (tmp_path / "run" / "0").mkdir(parents=True)  # as the acquisition makes it
            widget.ingest.submit_marker((widgets_mosaic.TIMEPOINT_MARKER, 0, str(tmp_path / "run")))
            widget.ingest.submit_tile(_update(_tile(999), 10.0, 10.0), 2.0)  # time point 1, same place
            widget.ingest.submit_tile(_update(_tile(999), 14.0, 14.0), 2.0)
            widget.ingest.flush()

        with qtbot.waitSignal(widget.signal_view_saved, timeout=20000):
            self._from_another_thread(acquire)
        saved = tifffile.imread(str(tmp_path / "run" / "0" / "mosaic_view" / "mosaic_mosaic_2um.ome.tiff")).squeeze()
        assert saved.shape == (TILE, TILE) and np.all(saved == 100)
        assert widget.canvas_array("BF").shape == (2100, 2100), "and the widget shows time point 1"

    def test_closing_saves_a_time_point_that_has_just_ended(self, widget, tmp_path):
        """The mark is handed in, and Squid is closed before the event loop delivers it."""
        widget.updateTile(_update(_tile(100), 10.0, 10.0))
        widget.ingest.submit_tile(_update(_tile(300), 10.2, 10.0), 2.0)
        (tmp_path / "run" / "2").mkdir(parents=True)  # as the acquisition makes it
        widget.ingest.submit_marker((widgets_mosaic.TIMEPOINT_MARKER, 2, str(tmp_path / "run")))
        widget.shutdown()
        saved = tifffile.imread(str(tmp_path / "run" / "2" / "mosaic_view" / "mosaic_mosaic_2um.ome.tiff")).squeeze()
        assert saved.shape == (TILE, 2 * TILE) and np.all(saved[:, :TILE] == 100) and np.all(saved[:, TILE:] == 300)

    def test_frames_after_closing_are_ignored(self, widget):
        widget.updateTile(_update(_tile(100), 10.0, 10.0))
        widget.shutdown()
        assert not widget.ingest.submit_tile(_update(_tile(200), 10.0, 10.0), 2.0)
        widget.updateTile(_update(_tile(200), 10.0, 10.0))  # no error, nothing drawn
        assert np.all(widget.canvas_array("BF") == 100)

    def test_clear_while_frames_come_in_keeps_only_what_came_after(self, widget, qtbot):
        self._from_another_thread(
            lambda: [
                widget.ingest.submit_tile(_update(_tile(100), 10.0 + 0.2 * n, 10.0, "old"), 2.0) for n in range(20)
            ]
        )
        widget.clearAllLayers()
        assert widget._stores == {} and not widget.layers_initialized
        widget.updateTile(_update(_tile(200), 12.0, 12.0, "new"))
        assert list(widget._stores) == ["new"] and [lyr.name for lyr in widget.viewer.layers] == ["new"]
        assert widget.canvas_array("new").shape == (TILE, TILE)

    def test_the_frame_is_placed_by_the_pixel_size_it_was_taken_at(self, widget, qtbot):
        """Handed in at 4 um per pixel: twice the size on the 2 um grid, whatever objective is in by the time
        the widget looks."""
        self._from_another_thread(lambda: widget.ingest.submit_tile(_update(_tile(100), 10.0, 10.0), 4.0))
        qtbot.waitUntil(lambda: "BF" in widget._stores)
        assert widget.canvas_array("BF").shape == (2 * TILE, 2 * TILE)


class TestWhatCanChangeWhileAnAcquisitionRuns:
    """The files of an acquisition are what was settled when it started and when each time point ended."""

    def _run(self, widget, tmp_path, name="run", time_points=1):
        for time_point in range(time_points):
            (tmp_path / name / str(time_point)).mkdir(parents=True)  # as the acquisition makes them
        widget.set_acquisition_save_target(str(tmp_path / name))
        return tmp_path / name

    def test_the_layout_of_its_overviews_is_the_view_shown_when_it_started(self, widget, qtbot, tmp_path):
        """Each layout has its own pixel size, so a run does not change layout between its time points."""
        widget.mode = DisplayMode.PLATE
        widget.setPlateLayout(_plate_init())
        run = self._run(widget, tmp_path, time_points=2)
        widget.ingest.submit_run_start()
        _scan_wells(widget)
        with qtbot.waitSignal(widget.signal_view_saved, timeout=20000):
            widget.save_for_timepoint(0)
        widget.mode = DisplayMode.MOSAIC  # the user looks at the Full View meanwhile
        with qtbot.waitSignal(widget.signal_view_saved, timeout=20000):
            widget.save_for_timepoint(1)
        for time_point in (0, 1):
            assert "mosaic_plate_2um.ome.tiff" in os.listdir(run / str(time_point) / "mosaic_view")

        # A run that starts with the Full View shown is saved as that, whatever is shown later; and the
        # end of an earlier run's time point that comes late is still saved as that run's.
        other = self._run(widget, tmp_path, "other")
        widget.mode = DisplayMode.PLATE
        with qtbot.waitSignal(widget.signal_view_saved, timeout=20000):
            widget.save_for_timepoint(0)
        assert "mosaic_mosaic_2um.ome.tiff" in os.listdir(other / "0" / "mosaic_view")
        os.remove(run / "1" / "mosaic_view" / "mosaic_plate_2um.ome.tiff")
        with qtbot.waitSignal(widget.signal_view_saved, timeout=20000):
            widget.save_for_timepoint(1, save_dir=str(run))
        assert "mosaic_plate_2um.ome.tiff" in os.listdir(run / "1" / "mosaic_view")

    def test_saving_turned_on_after_a_time_point_ended_does_not_save_it(self, widget, qtbot, tmp_path, monkeypatch):
        """The folder's .done did not wait for a save (none was to be made), and may be there already."""
        monkeypatch.setattr(control._def, "SAVE_DOWNSAMPLED_OVERVIEW", False)
        monkeypatch.setattr(control._def, "SAVE_DOWNSAMPLED_WELL_IMAGES", False)
        widget.updateTile(_update(_tile(1000), 10.0, 10.0))
        run = self._run(widget, tmp_path, time_points=2)
        assert widget.expect_timepoint_save(str(run / "0"), 60.0) is None
        monkeypatch.setattr(control._def, "SAVE_DOWNSAMPLED_OVERVIEW", True)
        widget.save_for_timepoint(0)
        widget._save_executor.submit(lambda: None).result(timeout=10)
        assert os.listdir(run / "0") == []
        # The next time point ends with saving on, and is saved.
        saved = widget.expect_timepoint_save(str(run / "1"), 60.0)
        widget.save_for_timepoint(1)
        saved.result(timeout=20)
        assert "mosaic_mosaic_2um.ome.tiff" in os.listdir(run / "1" / "mosaic_view")

    def test_an_acquisition_waits_for_its_own_saves_only(self, widget, tmp_path):
        first, second = self._run(widget, tmp_path, "first"), self._run(widget, tmp_path, "second")
        a = widget.expect_timepoint_save(str(first / "0"), 60.0)
        b = widget.expect_timepoint_save(str(second / "0"), 60.0)
        assert widget.timepoint_saves_pending(str(first)) == [a]
        assert widget.timepoint_saves_pending(str(second)) == [b]
        assert sorted(map(id, widget.timepoint_saves_pending())) == sorted(map(id, [a, b]))
        assert widget.timepoint_saves_pending(str(tmp_path / "fir")) == [], "not a folder that only begins alike"
        widget.forget_timepoint_save(str(first / "0"))
        widget.forget_timepoint_save(str(second / "0"))

    def test_giving_a_save_up_waits_until_it_has_stopped_working_in_the_folder(self):
        import threading

        pending = widgets_mosaic.PendingSave(timeout_s=3600)
        pending.begin_write()
        giving_up = threading.Thread(target=pending.give_up, daemon=True)
        giving_up.start()
        giving_up.join(0.3)
        assert giving_up.is_alive() and not pending.future.done(), "the .done would be written under the save"
        with pytest.raises(widgets_mosaic.SaveGivenUp):
            pending.check()  # the save is told at its next step
        pending.end_write(complete=False)
        giving_up.join(5)
        assert pending.future.result(timeout=5) is False
        with pytest.raises(widgets_mosaic.SaveGivenUp):
            pending.begin_write()  # and one that had not begun does not begin
        pending.finish(False)

    def test_a_save_that_gets_to_its_end_while_it_is_given_up_counts(self):
        import threading

        pending = widgets_mosaic.PendingSave(timeout_s=3600)
        pending.begin_write()
        giving_up = threading.Thread(target=pending.give_up, daemon=True)
        giving_up.start()
        giving_up.join(0.3)
        pending.end_write(complete=True)
        giving_up.join(5)
        assert pending.future.result(timeout=5) is True

    def test_a_tiff_that_fails_part_way_leaves_nothing_behind(self, widget, tmp_path):
        def read(source, y0, y1):
            if y0:
                raise OSError("the disk is full")
            return np.zeros((y1 - y0, 50), np.uint16)

        path = str(tmp_path / "overview.ome.tiff")
        with pytest.raises(OSError):
            widget._write_tiff_strips(path, [None], 100, 50, read, np.dtype(np.uint16), 2.0, ["BF"], strip_bytes=1000)
        assert os.listdir(tmp_path) == []

    def test_every_well_of_a_plate_overview_is_made_of_as_many_pixels(self, widget, qtbot, tmp_path):
        """A slot that does not divide by the pyramid level the overview is made from: the wells still
        come out alike, none short of its last row or column."""
        widget.mode = DisplayMode.PLATE
        run = self._run(widget, tmp_path)
        widget.ingest.submit_run_start(
            OverviewPlan(
                pixel_size_um=2.0,
                max_bytes=27_000,
                channels=1,
                itemsize=2,
                extent_mm=(9.4, 18.4),
                plate=(2, 3),
                well_extent_mm=(0.4, 0.4),
            )
        )
        widget.setPlateLayout(_plate_init())
        for well_id, (row, col, x0, y0) in WELLS.items():
            for fy in range(2):
                for fx in range(2):
                    widget.updateTile(
                        _update(
                            _tile(1000),
                            x0 + 0.1 + fx * 0.2,
                            y0 + 0.1 + fy * 0.2,
                            well_id=well_id,
                            well_row=row,
                            well_col=col,
                            well_origin_mm=(x0, y0),
                        )
                    )
        with qtbot.waitSignal(widget.signal_view_saved, timeout=20000):
            widget.save_for_timepoint(0)
        image = tifffile.imread(str(run / "0" / "mosaic_view" / "mosaic_plate_9um.ome.tiff")).squeeze()
        assert image.shape == (2 * 47, 3 * 47)  # 210 px slots of 2 um, made from the 8 um level (52.5 px each)
        a1, b3 = image[:47, :47], image[47:, 94:]
        assert a1.max() == 1000
        np.testing.assert_array_equal(a1, b3)

    def test_the_limit_on_saved_overviews_leaves_what_is_shown_as_it_is(self, widget, qtbot, tmp_path):
        """The limit is for the files: the Full View and the Plate View on screen keep the mosaic's pixel
        size and every pixel of the tiles, while the files of the same run are written coarser."""
        widget.mode = DisplayMode.PLATE
        widget.setPlateLayout(_plate_init())
        run = self._run(widget, tmp_path)
        widget.ingest.submit_run_start(
            OverviewPlan(
                pixel_size_um=2.0,
                max_bytes=20_000,
                channels=1,
                itemsize=2,
                extent_mm=(9.4, 18.4),
                plate=(2, 3),
                well_extent_mm=(0.4, 0.4),
            )
        )
        _scan_wells(widget)
        with qtbot.waitSignal(widget.signal_view_saved, timeout=20000):
            widget.save_for_timepoint(0)
        saved = [name for name in os.listdir(run / "0" / "mosaic_view") if name.endswith(".ome.tiff")]
        assert saved and "mosaic_plate_2um.ome.tiff" not in saved, "the file is coarser than the mosaic"
        tiles = len(WELLS) * 4
        for mode in (DisplayMode.PLATE, DisplayMode.MOSAIC):
            widget._set_mode(mode)
            widget._sync_display()
            assert widget.viewer_pixel_size_mm == pytest.approx(0.002), mode
            assert np.count_nonzero(widget.canvas_array("BF")) == tiles * TILE * TILE, mode
            on_screen = np.asarray(widget.viewer.layers["BF"].data[0])  # the finest level the layer holds
            assert np.count_nonzero(on_screen) == tiles * TILE * TILE, mode

    def test_a_well_s_slot_that_starts_off_the_level_s_pixels_keeps_its_last_rows(self):
        """A plate overview made from a coarser level of the pyramid: the slot of a well starts where it
        starts, on a pixel of that level or not, and all of it is in the well's pixels."""
        from control.core.mosaic_tile_store import TileStore

        slot = 208
        results = []
        for origin in (0, 3):  # on a pixel of level 2 (4 x 4), and off one
            store = TileStore(np.uint16)
            tile = np.zeros((slot, slot), np.uint16)
            tile[-1, :] = 4000  # the slot's last row, and nothing else
            tile[:, -1] = 4000  # and its last column
            store.write(origin, origin, tile)
            layout = PlateLayout.build(1, 1, (slot, slot), [(0, 0, origin, origin)])
            snapshot = {"resolution_um": 5.0, "layout": layout}
            height, width, read, level, slot_shape = UnifiedMosaicWidget._overview_reader(snapshot, 20.5, 6)
            assert level == 2 and slot_shape == (height, width) == (51, 51)
            image = read(store.snapshot(), 0, height)
            assert image[-1].min() > 0 and image[:, -1].min() > 0, f"the last row or column is lost at {origin}"
            assert image[:-2, :-2].max() == 0
            # And a slot that is evenly bright comes out evenly bright, up to the pixels on its edge, which
            # the coarser level has mixed with what lies outside the slot.
            store = TileStore(np.uint16)
            store.write(origin, origin, np.full((slot, slot), 1000, np.uint16))
            image = read(store.snapshot(), 0, height)
            assert np.all(image[1:-1, 1:-1] == 1000) and image.min() >= 500  # a corner has 3 of 4 rows and columns
            results.append(image)
            # At the level's own pixel size (4 times the mosaic's) too: 52 pixels for the 208, none lost.
            height, width, read, level, slot_shape = UnifiedMosaicWidget._overview_reader(snapshot, 20.0, 6)
            assert level == 2 and slot_shape == (height, width) == (52, 52)
            image = read(store.snapshot(), 0, height)
            assert np.all(image[1:-1, 1:-1] == 1000) and image.min() >= 500
            store = TileStore(np.uint16)
            store.write(origin, origin, tile)
            image = read(store.snapshot(), 0, height)
            assert image[-1].min() > 0 and image[:, -1].min() > 0, f"lost at {origin}, at the level's pixel size"
        np.testing.assert_array_equal(results[0][1:-1, 1:-1], results[1][1:-1, 1:-1])

    def test_a_time_point_is_saved_though_the_viewer_no_longer_shows_it(self, widget, qtbot, tmp_path):
        """Clear, pressed between the end of a time point and the save of it: the files are of the mosaic
        as it was at that end."""
        widget.updateTile(_update(_tile(1000), 10.0, 10.0))
        widget._sync_display()
        state = widget._state
        run = self._run(widget, tmp_path)
        widget.updateTile(_update(_tile(2000), 14.0, 14.0))  # the next time point's, after that end
        widget._sync_display()
        widget._drop_layers()  # what Clear does to the viewer
        assert not widget._image_layers() and widget._state is not state
        with qtbot.waitSignal(widget.signal_view_saved, timeout=20000):
            widget.save_for_timepoint(0, state=state)
        saved = tifffile.imread(str(run / "0" / "mosaic_view" / "mosaic_mosaic_2um.ome.tiff")).squeeze()
        assert saved.shape == (TILE, TILE) and np.all(saved == 1000)

    def test_a_channel_whose_layer_the_user_removed_stays_out_of_the_files(self, widget, qtbot, tmp_path):
        widget.updateTile(_update(_tile(1000), 10.0, 10.0, channel="BF"))
        widget.updateTile(_update(_tile(500), 10.0, 10.0, channel="DAPI"))
        widget._sync_display()
        state = widget._state
        run = self._run(widget, tmp_path)
        widget.viewer.layers.remove(widget.viewer.layers["DAPI"])
        with qtbot.waitSignal(widget.signal_view_saved, timeout=20000):
            widget.save_for_timepoint(0, state=state)
        saved = tifffile.imread(str(run / "0" / "mosaic_view" / "mosaic_mosaic_2um.ome.tiff")).squeeze()
        assert saved.shape == (TILE, TILE) and np.all(saved == 1000)

    def test_the_end_of_a_time_point_that_names_no_folder_saves_nothing(self, widget, qtbot, tmp_path):
        """Of an acquisition that skips saving, reaching the view when the next acquisition has started:
        not saved into that one's folder, and that one's own save still waits."""
        widget.updateTile(_update(_tile(1000), 10.0, 10.0))
        widget._sync_display()
        run = self._run(widget, tmp_path)  # the next acquisition, which does save
        waiting = widget.expect_timepoint_save(str(run / "0"), 60.0)
        widget._on_marker((widgets_mosaic.TIMEPOINT_MARKER, 0, None), widget._state)
        widget._save_executor.submit(lambda: None).result(timeout=10)
        assert os.listdir(run / "0") == [] and not waiting.done()
        widget.forget_timepoint_save(str(run / "0"))


def test_saves_do_not_pile_up_behind_a_slow_drive(widget, monkeypatch, tmp_path):
    """Each unfinished one holds the mosaic of its time point in memory. Beyond the limit a time point's view
    is not saved, its folder gets no .done, and the Save View button still works."""
    import threading

    monkeypatch.setattr(control._def, "SAVE_DOWNSAMPLED_OVERVIEW", True)
    limit = widgets_mosaic.MAX_UNFINISHED_TIMEPOINT_SAVES
    release, write = threading.Event(), widget._write_tiff_strips

    def slow(*args, **kwargs):
        release.wait(60)
        return write(*args, **kwargs)

    monkeypatch.setattr(widget, "_write_tiff_strips", slow)
    widget.updateTile(_update(_tile(100), 10.0, 10.0))
    run = tmp_path / "run"
    for t in range(limit + 3):
        (run / str(t)).mkdir(parents=True)
    widget.set_acquisition_save_target(str(run))

    def end_of(t):
        future = widget.expect_timepoint_save(str(run / str(t)), 3600.0)
        widget.save_for_timepoint(t)
        return future

    try:
        futures = [end_of(t) for t in range(limit + 2)]
        assert widget._dispatch_save(str(tmp_path / "by_hand"), manual=True)
    finally:
        release.set()
    assert [future.result(timeout=20) for future in futures] == [True] * limit + [False, False]
    widget._save_executor.submit(lambda: None).result(timeout=20)
    saved = [(run / str(t) / "mosaic_view").exists() for t in range(limit + 2)]
    assert saved == [True] * limit + [False, False]
    assert (tmp_path / "by_hand" / "mosaic_mosaic_2um.ome.tiff").exists()

    end_of(limit + 2).result(timeout=20)  # the drive has caught up: saved again
    assert (run / str(limit + 2) / "mosaic_view" / "mosaic_mosaic_2um.ome.tiff").exists()


class TestClosingWithASaveUnderWay:
    def _held_save(self, widget, monkeypatch, tmp_path):
        """Two time points' saves: the first is stuck in a write, the second waits behind it."""
        import threading

        release, started, wrote = threading.Event(), threading.Event(), []

        def stuck(path, *args, **kwargs):
            wrote.append(path)
            started.set()
            release.wait(60)
            return 0

        monkeypatch.setattr(widget, "_write_tiff_strips", stuck)
        widget.updateTile(_update(_tile(100), 10.0, 10.0))
        run = tmp_path / "run"
        for name in ("0", "1"):
            (run / name).mkdir(parents=True)
        widget.set_acquisition_save_target(str(run))
        futures = [widget.expect_timepoint_save(str(run / name), 3600.0) for name in ("0", "1")]
        widget.save_for_timepoint(0)
        widget.save_for_timepoint(1)
        assert started.wait(20)
        return release, futures, wrote, run

    def test_a_drive_that_does_not_answer_does_not_hold_the_window_open(self, widget, monkeypatch, tmp_path):
        import threading

        release, (stuck, waiting), wrote, run = self._held_save(widget, monkeypatch, tmp_path)
        monkeypatch.setattr(widgets_mosaic, "SAVE_STALLED_AFTER_S", 0.5, raising=False)
        closing = threading.Thread(target=widget.shutdown, daemon=True)
        try:
            closing.start()
            closing.join(8)
            assert not closing.is_alive()
            assert not stuck.done(), "the save is still at work in that folder: it gets no .done"
            assert waiting.result(timeout=5) is False, "its view is not saved: no .done"
            widget.shutdown()  # the second call does not wait again
        finally:
            release.set()
        stuck.result(timeout=20)
        assert len(wrote) == 1 and not (run / "1" / "mosaic_view").exists(), "the save that waited is not begun"

    def test_a_save_that_gets_on_is_waited_for(self, widget, monkeypatch, tmp_path):
        """However long it takes altogether: a large overview on a slow drive is not cut off."""
        import time

        monkeypatch.setattr(widgets_mosaic, "SAVE_STALLED_AFTER_S", 1.0, raising=False)
        reader, write = widget._overview_reader, widget._write_tiff_strips

        def slow_reader(*args):
            height, width, read, level, slot = reader(*args)
            return height, width, lambda *a: (time.sleep(0.1), read(*a))[1], level, slot

        monkeypatch.setattr(widget, "_overview_reader", slow_reader)
        # 5 rows at a time: 20 steps, two seconds.
        monkeypatch.setattr(widget, "_write_tiff_strips", lambda *a, **k: write(*a, **{**k, "strip_bytes": 1000}))
        widget.updateTile(_update(_tile(100), 10.0, 10.0))
        widget._dispatch_save(str(tmp_path / "v"))
        widget.shutdown()
        assert "mosaic_mosaic_2um.ome.tiff" in os.listdir(tmp_path / "v")
