"""What the acquisition worker tells the mosaic view: the plate layout, and when a time point is complete."""

import contextlib
import threading
import time
from unittest.mock import MagicMock

import numpy as np
import pytest

import control._def
from control.core.multi_point_utils import MosaicTileUpdate
from control.core.multi_point_worker import MultiPointWorker
from control.widgets_mosaic import DisplayMode, UnifiedMosaicWidget

PIXEL_SIZE_UM = 0.74  # not a whole fraction of the 2 um target
IMAGE_SHAPE = (1000, 1200)
# Two wells, 2 x 2 FOVs each, 0.5 mm apart (the tiles are 0.74 x 0.888 mm: they overlap).
FOVS = {
    "A1": [(10.0, 10.0, 1.0), (10.5, 10.0, 1.0), (10.0, 10.5, 1.0), (10.5, 10.5, 1.0)],
    "B3": [(28.0, 19.0, 1.0), (28.5, 19.0, 1.0), (28.0, 19.5, 1.0), (28.5, 19.5, 1.0)],
}


def _plate_worker():
    w = MultiPointWorker.__new__(MultiPointWorker)
    w._plate_layout_emitted = False
    w._is_plate_based_scan = True
    w._overlap_pixels = (0, 0, 0, 0)
    w._pixel_size_um = PIXEL_SIZE_UM
    w._plate_num_rows, w._plate_num_cols = 2, 3
    w.scan_region_fov_coords_mm = FOVS
    w.callbacks = MagicMock()
    w._log = MagicMock()
    return w


def _emitted_layout(monkeypatch):
    monkeypatch.setattr(control._def, "MOSAIC_VIEW_TARGET_PIXEL_SIZE_UM", 2.0)
    w = _plate_worker()
    w._emit_plate_layout(np.zeros(IMAGE_SHAPE, np.uint16))
    w._emit_plate_layout(np.zeros(IMAGE_SHAPE, np.uint16))  # only the first image emits
    assert w.callbacks.signal_plate_view_init.call_count == 1
    return w.callbacks.signal_plate_view_init.call_args[0][0]


def test_the_plate_layout_is_sized_at_exactly_the_target_pixel_size(monkeypatch):
    layout = _emitted_layout(monkeypatch)
    # A well's scan: 0.5 mm between FOV centres plus one tile.
    assert layout.well_slot_size_mm == pytest.approx((0.5 + 0.74, 0.5 + 0.888))
    # At 2 um per pixel. An integer downsample (3 x 0.74 = 2.22 um) would make this (559, 625).
    assert layout.well_slot_shape == (620, 694)
    assert (layout.num_rows, layout.num_cols) == (2, 3)
    assert layout.fov_grid_shape == (2, 2) and layout.well_ids == ["A1", "B3"]


class _Objective:
    def get_pixel_size_factor(self):
        return PIXEL_SIZE_UM


class _Camera:
    def get_pixel_size_binned_um(self):
        return 1.0


class _Contrast:
    def get_scaled_limits(self, name, dtype):
        return (0, 4000)

    def update_limits(self, *args, **kwargs):
        pass


@pytest.mark.parametrize("stage_error_um", [0.0, 4.0, -4.0])
def test_every_tile_of_a_well_fits_its_slot(qtbot, monkeypatch, stage_error_um):
    """The slot comes from the worker, the well origins from the GUI, the tile positions from the stage as read
    back: together they must leave no tile cut by its slot, and no well in its neighbour's."""
    layout = _emitted_layout(monkeypatch)
    widget = UnifiedMosaicWidget(_Objective(), _Camera(), _Contrast())
    qtbot.addWidget(widget)
    widget.mode = DisplayMode.PLATE
    widget.setPlateLayout(layout)

    # As QtMultiPointController computes them at acquisition start: first FOV centre minus half a tile.
    half_w_mm = IMAGE_SHAPE[1] * PIXEL_SIZE_UM / 2000.0
    half_h_mm = IMAGE_SHAPE[0] * PIXEL_SIZE_UM / 2000.0
    cells = {"A1": (0, 0), "B3": (1, 2)}
    for well_id, coords in FOVS.items():
        origin = (min(c[0] for c in coords) - half_w_mm, min(c[1] for c in coords) - half_h_mm)
        for x_mm, y_mm, _ in coords:
            widget.updateTile(
                MosaicTileUpdate(
                    image=np.full(IMAGE_SHAPE, 1000, np.uint16),
                    x_mm=x_mm + stage_error_um / 1000,
                    y_mm=y_mm + stage_error_um / 1000,
                    channel_name="BF",
                    well_id=well_id,
                    well_row=cells[well_id][0],
                    well_col=cells[well_id][1],
                    well_origin_mm=origin,
                )
            )

    plate = widget.canvas_array("BF")
    slot_h, slot_w = widget.well_slot_shape
    assert plate.shape == (2 * slot_h, 3 * slot_w)
    widget.mode = DisplayMode.MOSAIC
    full = widget.canvas_array("BF")
    # Every pixel imaged shows in Plate View: nothing fell outside a slot.
    assert np.count_nonzero(plate) == np.count_nonzero(full) > 0
    # And each well's pixels are in its own slot only.
    a1 = np.count_nonzero(plate[:slot_h, :slot_w])
    b3 = np.count_nonzero(plate[slot_h:, 2 * slot_w :])
    assert a1 == b3 and a1 + b3 == np.count_nonzero(plate)


def _waiting_worker(frame_timeout_s=5.0):
    w = MultiPointWorker.__new__(MultiPointWorker)
    w._ready_for_next_trigger = threading.Event()
    w._image_callback_idle = threading.Event()
    w._image_callback_idle.set()
    w._frame_wait_timeout_s = lambda: frame_timeout_s
    w.abort_requested_fn = lambda: False
    w._log = MagicMock()
    return w


def test_the_time_point_waits_for_its_last_image_to_be_handed_on():
    """The FOV loop can end with the last frame still on its way through the camera callback."""
    w = _waiting_worker()
    events = []

    def late_frame():
        time.sleep(0.05)
        # What MultiPointWorker._image_callback does around its work.
        w._image_callback_idle.clear()
        w._ready_for_next_trigger.set()
        time.sleep(0.1)
        events.append("image sent to the mosaic")
        w._image_callback_idle.set()

    thread = threading.Thread(target=late_frame)
    thread.start()
    w._wait_for_time_point_images()
    events.append("time point finished")
    thread.join()
    assert events == ["image sent to the mosaic", "time point finished"]
    w._log.warning.assert_not_called()


def test_a_frame_that_never_comes_does_not_hang_the_time_point_or_fake_its_arrival():
    w = _waiting_worker(frame_timeout_s=0.05)
    w._wait_for_time_point_images()
    w._log.warning.assert_called_once()
    # The flag is left as it was: the next image's own wait still catches the missing frame.
    assert not w._ready_for_next_trigger.is_set()


def test_an_aborted_run_waits_only_for_a_callback_in_flight():
    w = _waiting_worker(frame_timeout_s=30.0)
    w.abort_requested_fn = lambda: True
    started = time.perf_counter()
    w._wait_for_time_point_images()  # no frame is coming, and none is waited for
    assert time.perf_counter() - started < 1.0


def test_an_abort_ends_the_wait_for_a_frame_that_is_not_coming():
    w = _waiting_worker(frame_timeout_s=30.0)
    aborted = threading.Event()
    w.abort_requested_fn = aborted.is_set
    threading.Timer(0.15, aborted.set).start()
    started = time.perf_counter()
    w._wait_for_time_point_images()
    assert 0.1 < time.perf_counter() - started < 2.0
    w._log.warning.assert_not_called()


def test_the_two_waits_share_one_deadline():
    """The frame arrives late and its callback then never finishes: one timeout in all, not one after the other."""
    w = _waiting_worker(frame_timeout_s=0.4)
    w._image_callback_idle.clear()
    threading.Timer(0.3, w._ready_for_next_trigger.set).start()
    started = time.perf_counter()
    w._wait_for_time_point_images()
    assert time.perf_counter() - started < 0.7
    w._log.warning.assert_called_once()


def test_the_time_point_is_reported_finished_only_after_that_wait(tmp_path):
    w = MultiPointWorker.__new__(MultiPointWorker)
    order = []
    w.time_point = 0
    w.experiment_path = str(tmp_path)
    w.microcontroller = MagicMock()
    w._slack_notifier = None
    w._log = MagicMock()
    w._timing = MagicMock()
    w._timing.get_timer.return_value = contextlib.nullcontext()
    w.coordinates_pd = MagicMock()
    w.initialize_coordinates_dataframe = MagicMock()
    w.initialize_z_stack = MagicMock()
    # The real wait, with the last frame still in the camera callback when the FOV loop returns.
    w._ready_for_next_trigger = threading.Event()
    w._image_callback_idle = threading.Event()
    w._image_callback_idle.set()
    w._frame_wait_timeout_s = lambda: 10.0
    w.abort_requested_fn = lambda: False

    def last_frame():
        time.sleep(0.05)
        w._image_callback_idle.clear()
        w._ready_for_next_trigger.set()
        time.sleep(0.1)
        order.append("last image sent to the mosaic")
        w._image_callback_idle.set()

    callback = threading.Thread(target=last_frame)

    def acquire(path):
        order.append("acquired")
        callback.start()

    w.run_coordinate_acquisition = acquire
    w.callbacks = MagicMock()
    w.callbacks.signal_timepoint_finished = lambda time_point: order.append("finished")

    w.run_single_time_point()
    callback.join()

    assert order == ["acquired", "last image sent to the mosaic", "finished"]
