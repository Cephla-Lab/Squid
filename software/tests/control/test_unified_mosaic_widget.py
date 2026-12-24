import types

import numpy as np
import pytest

import control._def
from qtpy.QtGui import QShowEvent
from control.core.multi_point_utils import MosaicTileUpdate
from control.widgets_mosaic import DisplayMode, UnifiedMosaicWidget


class TestDisplayMode:
    def test_display_mode_values(self):
        assert DisplayMode.MOSAIC.value == "mosaic"
        assert DisplayMode.PLATE.value == "plate"


class _FakeObjectiveStore:
    def __init__(self, factor):
        self.factor = factor

    def get_pixel_size_factor(self):
        return self.factor


class _FakeCamera:
    def get_pixel_size_binned_um(self):
        return 1.0  # live_pixel_size_um == objective factor


class _FakeContrast:
    def get_scaled_limits(self, name, dtype):
        return (0, 255)

    def update_limits(self, *args, **kwargs):
        pass


def _tile_update(image, x_mm, y_mm, channel="BF", **extra):
    u = types.SimpleNamespace(
        image=image,
        x_mm=x_mm,
        y_mm=y_mm,
        channel_name=channel,
        well_origin_mm=None,
        well_id=None,
        well_row=0,
        well_col=0,
        z_index=0,
        time_point=0,
    )
    for k, v in extra.items():
        setattr(u, k, v)
    return u


@pytest.fixture
def mosaic_widget(qtbot, monkeypatch):
    monkeypatch.setattr(control._def, "MOSAIC_VIEW_TARGET_PIXEL_SIZE_UM", 2.0)
    obj = _FakeObjectiveStore(factor=1.85)
    widget = UnifiedMosaicWidget(obj, _FakeCamera(), _FakeContrast())
    qtbot.addWidget(widget)
    widget.mode = DisplayMode.MOSAIC
    return widget, obj


class TestFullViewMagnificationPersistence:
    def test_persists_tiles_across_magnification_change(self, mosaic_widget):
        widget, obj = mosaic_widget
        widget.updateTile(_tile_update(np.full((100, 100), 200, dtype=np.uint8), 10.0, 10.0))
        assert widget.viewer_pixel_size_mm == pytest.approx(0.002)
        low_nonzero = int(np.count_nonzero(widget.canvas_array("BF")))
        assert low_nonzero > 0

        # Higher magnification, different location.
        obj.factor = 0.37
        widget.updateTile(_tile_update(np.full((100, 100), 150, dtype=np.uint8), 12.0, 12.0))

        assert widget.layers_initialized is True
        assert widget.viewer_pixel_size_mm == pytest.approx(0.002)  # constant, no re-init
        total_nonzero = int(np.count_nonzero(widget.canvas_array("BF")))
        assert total_nonzero > low_nonzero  # low-mag tile retained AND high-mag tile added

    def test_clears_when_target_pixel_size_changes(self, mosaic_widget, monkeypatch):
        widget, obj = mosaic_widget
        widget.updateTile(_tile_update(np.full((100, 100), 200, dtype=np.uint8), 10.0, 10.0))
        assert widget.viewer_pixel_size_mm == pytest.approx(0.002)

        monkeypatch.setattr(control._def, "MOSAIC_VIEW_TARGET_PIXEL_SIZE_UM", 5.0)
        widget.updateTile(_tile_update(np.full((100, 100), 150, dtype=np.uint8), 30.0, 30.0))

        assert widget.viewer_pixel_size_mm == pytest.approx(0.005)  # re-init at new target
        # Only the new tile remains (round(100 * 1.85 / 5) == 37), not a canvas spanning 10..30 mm.
        assert widget.canvas_array("BF").shape == (37, 37)

    def test_plate_view_uses_the_same_pixel_size_as_full_view(self, qtbot, monkeypatch):
        monkeypatch.setattr(control._def, "MOSAIC_VIEW_TARGET_PIXEL_SIZE_UM", 2.0)
        obj = _FakeObjectiveStore(factor=0.74)  # an integer downsample would give 3 x 0.74 = 2.22 um
        widget = UnifiedMosaicWidget(obj, _FakeCamera(), _FakeContrast())
        qtbot.addWidget(widget)
        widget.mode = DisplayMode.PLATE
        widget.setPlateLayout(
            types.SimpleNamespace(
                num_rows=2, num_cols=2, well_slot_shape=(200, 200), fov_grid_shape=(1, 1), well_ids=["A1"]
            )
        )
        widget.updateTile(
            _tile_update(
                np.full((100, 100), 200, dtype=np.uint8),
                10.0,
                10.0,
                well_origin_mm=(10.0, 10.0),
                well_id="A1",
                well_row=0,
                well_col=0,
            )
        )
        # One pixel grid for both views: exactly the target, whatever the objective.
        assert widget.viewer_pixel_size_mm == pytest.approx(0.002)
        assert widget.canvas_array("BF").shape == (400, 400)


class TestZProjection:
    def test_mip_keeps_the_brighter_plane(self, mosaic_widget, monkeypatch):
        monkeypatch.setattr(control._def, "MOSAIC_Z_PROJECTION", control._def.ZProjectionMode.MIP)
        widget, _ = mosaic_widget
        widget.updateTile(_tile_update(np.full((100, 100), 200, dtype=np.uint8), 10.0, 10.0, z_index=0))
        widget.updateTile(_tile_update(np.full((100, 100), 50, dtype=np.uint8), 10.0, 10.0, z_index=1))
        assert int(widget.canvas_array("BF").max()) == 200
        widget.updateTile(_tile_update(np.full((100, 100), 230, dtype=np.uint8), 10.0, 10.0, z_index=2))
        assert int(widget.canvas_array("BF").max()) == 230

    def test_last_plane_overwrites(self, mosaic_widget, monkeypatch):
        monkeypatch.setattr(control._def, "MOSAIC_Z_PROJECTION", control._def.ZProjectionMode.LAST_PLANE)
        widget, _ = mosaic_widget
        widget.updateTile(_tile_update(np.full((100, 100), 200, dtype=np.uint8), 10.0, 10.0, z_index=0))
        widget.updateTile(_tile_update(np.full((100, 100), 50, dtype=np.uint8), 10.0, 10.0, z_index=1))
        assert int(widget.canvas_array("BF").max()) == 50

    def test_first_plane_of_the_next_timepoint_replaces(self, mosaic_widget, monkeypatch):
        monkeypatch.setattr(control._def, "MOSAIC_Z_PROJECTION", control._def.ZProjectionMode.MIP)
        widget, _ = mosaic_widget
        widget.updateTile(_tile_update(np.full((100, 100), 200, dtype=np.uint8), 10.0, 10.0, z_index=0, time_point=0))
        widget.updateTile(_tile_update(np.full((100, 100), 50, dtype=np.uint8), 10.0, 10.0, z_index=0, time_point=1))
        assert int(widget.canvas_array("BF").max()) == 50


def test_z_projection_enum_round_trips():
    assert control._def.ZProjectionMode.convert_to_enum("last_plane") is control._def.ZProjectionMode.LAST_PLANE
    with pytest.raises(ValueError):
        control._def.ZProjectionMode.convert_to_enum("middle")


def test_mosaic_tile_update_carries_z_and_time():
    img = np.zeros((4, 4), dtype=np.uint8)
    u = MosaicTileUpdate(image=img, x_mm=0, y_mm=0, channel_name="BF", z_index=3, time_point=2)
    assert (u.z_index, u.time_point) == (3, 2)
    d = MosaicTileUpdate(image=img, x_mm=0, y_mm=0, channel_name="BF")
    assert (d.z_index, d.time_point) == (0, 0)


def test_write_save_snapshot_emits_view_saved(mosaic_widget, qtbot, tmp_path):
    widget, _ = mosaic_widget
    widget.updateTile(_tile_update(np.full((100, 100), 200, dtype=np.uint8), 10.0, 10.0))
    target = str(tmp_path / "v")
    with qtbot.waitSignal(widget.signal_view_saved, timeout=10000) as blocker:
        widget._dispatch_save(target)
    assert blocker.args == [target]


def test_a_deferred_tile_refresh_keeps_the_view(mosaic_widget, monkeypatch):
    """While the tab is hidden, tiles reach the stores and the redraw waits for showEvent. Showing the tab again
    must only redraw: the user's pan/zoom is kept, as it is when the tab is visible. Only a canvas that changed
    size while hidden resets the view."""
    widget, _ = mosaic_widget
    resets = []
    monkeypatch.setattr(widget, "resetView", lambda: resets.append("reset"))
    monkeypatch.setattr(widget, "_fit_view_to_plate", lambda: resets.append("fit"))
    assert not widget.isVisible()
    tile = np.full((100, 100), 200, dtype=np.uint8)

    widget.updateTile(_tile_update(tile, 10.0, 10.0))  # the first tile makes the canvas
    widget.showEvent(QShowEvent())
    assert resets == ["reset"]

    widget.updateTile(_tile_update(tile, 10.0, 10.0))  # an ordinary tile, same canvas
    assert not widget._display_timer.isActive()  # hidden: nothing is scheduled
    widget.showEvent(QShowEvent())
    assert resets == ["reset"]

    widget.updateTile(_tile_update(tile, 12.0, 12.0))  # the canvas grew
    widget.showEvent(QShowEvent())
    assert resets == ["reset", "reset"]
