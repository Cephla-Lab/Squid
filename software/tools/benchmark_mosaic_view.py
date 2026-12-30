#!/usr/bin/env python
"""What one FOV costs the mosaic view, on a scan area of any size.

Hands the mosaic's ingestion the frames of a plate scan, as an acquisition does, with the widget on screen, and
reports per FOV: what handing the frames in costs the acquisition, how long the ingestion thread works on them,
time the GUI thread is busy (taking the new state, redrawing the layers, painting), time until the frame is on
screen (which includes the wait for the next redraw, when the GUI thread is free), megabytes sent to the graphics
card and megapixels read from the tile stores; then memory, the cost of switching views, and of saving the
overview. No microscope and no simulated acquisition: this times the view alone.

With --rate, frames then come from a thread of their own at that many FOVs a second, as fast as or faster than
any acquisition, while the GUI runs freely: what the acquisition pays per frame, how far behind the mosaic gets,
and how long the GUI's event loop is ever held.

Usage (from software/):
    python tools/benchmark_mosaic_view.py                    # 6 wells of a 96-well plate, a 19 800 x 6 300 px canvas
    python tools/benchmark_mosaic_view.py --layout plate     # 12 wells over a whole plate: 51 300 x 33 300 px
    python tools/benchmark_mosaic_view.py --mode plate --save
    python tools/benchmark_mosaic_view.py --rate 20          # then 20 FOVs (100 frames) a second for 20 s
"""

import argparse
import os
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np
import psutil
from qtpy.QtWidgets import QApplication

import control._def
from control.core.mosaic_tile_store import LazyLevel
from control.core.multi_point_utils import MosaicTileUpdate, PlateViewInit
import control.widgets_mosaic
from control.widgets_mosaic import DisplayMode, UnifiedMosaicWidget

PIXEL_SIZE_UM = 0.376  # a 20x objective
FRAME_PX = 3000
STEP_MM = 0.618  # between FOV centres
WELL_PITCH_MM = 9.0
CHANNELS = [f"Fluorescence {wavelength} nm Ex" for wavelength in (405, 488, 561, 638, 730)]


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


def _fovs(wells):
    """21 FOVs per well, in a 5 x 5 snake without its corners: (well id, row, col, origin, x_mm, y_mm)."""
    half_mm = FRAME_PX * PIXEL_SIZE_UM / 2000
    fovs = []
    for row, col in wells:
        x0, y0 = 14.0 + col * WELL_PITCH_MM, 11.0 + row * WELL_PITCH_MM
        well_id = f"{chr(ord('A') + row)}{col + 1}"
        for i in range(5):
            for j in range(5) if i % 2 == 0 else reversed(range(5)):
                if (i, j) not in {(0, 0), (0, 4), (4, 0), (4, 4)}:
                    fovs.append((well_id, row, col, (x0 - half_mm, y0 - half_mm), x0 + j * STEP_MM, y0 + i * STEP_MM))
    return fovs


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--layout", choices=["six-wells", "plate"], default="six-wells")
    parser.add_argument("--mode", choices=["full", "plate"], default="full")
    parser.add_argument("--timepoints", type=int, default=2)
    parser.add_argument("--save", action="store_true", help="also time saving the overview")
    parser.add_argument("--rate", type=float, default=0.0, help="then hand in this many FOVs a second from a thread")
    parser.add_argument("--seconds", type=float, default=20.0, help="how long the --rate run lasts")
    args = parser.parse_args()

    from vispy.gloo import glir

    app = QApplication.instance() or QApplication(sys.argv)
    uploaded = {"bytes": 0}
    set_data = glir.GlirTexture2D.set_data

    def counting_set_data(texture, offset, data):
        uploaded["bytes"] += data.nbytes
        return set_data(texture, offset, data)

    glir.GlirTexture2D.set_data = counting_set_data

    control._def.MOSAIC_VIEW_TARGET_PIXEL_SIZE_UM = 2.0
    wells = (
        [(r, c) for r in (0, 1) for c in (0, 2, 4)]
        if args.layout == "six-wells"
        else [(r, c) for r in (0, 3, 7) for c in (0, 4, 8, 11)]
    )
    fovs = _fovs(wells)
    process = psutil.Process()
    rss_start = process.memory_info().rss

    # The view this benchmark switches to must not become the one Squid opens in next time.
    control.widgets_mosaic._save_last_view_mode = lambda mode: None
    widget = UnifiedMosaicWidget(_Objective(), _Camera(), _Contrast())
    widget.mode = DisplayMode.PLATE if args.mode == "plate" else DisplayMode.MOSAIC
    widget._sync_mode_buttons()
    widget.resize(1400, 900)
    widget.show()
    scan_mm = 4 * STEP_MM + FRAME_PX * PIXEL_SIZE_UM / 1000
    widget.setPlateLayout(
        PlateViewInit(
            num_rows=8,
            num_cols=12,
            well_slot_shape=(0, 0),
            fov_grid_shape=(5, 5),
            well_ids=sorted({f[0] for f in fovs}),
            well_slot_size_mm=(scan_mm, scan_mm),
        )
    )
    # Time the GUI thread spends on the view: taking a new state, in the redraw of the layers, and in painting.
    draws = [0]
    busy = {"seconds": 0.0, "draw_started": 0.0}
    scene = widget.viewer.window._qt_viewer.canvas._scene_canvas

    def draw_started(event):
        busy["draw_started"] = time.perf_counter()

    def draw_done(event):
        busy["seconds"] += time.perf_counter() - busy["draw_started"]
        draws[0] += 1

    scene.events.draw.connect(draw_started, position="first")
    scene.events.draw.connect(draw_done, position="last")
    sync_display = widget._sync_display

    def timed_sync_display():
        start = time.perf_counter()
        sync_display()
        busy["seconds"] += time.perf_counter() - start

    widget._sync_display = timed_sync_display
    show_state = widget._show_state

    def timed_show_state(state, dirty):
        start = time.perf_counter()
        show_state(state, dirty)
        busy["seconds"] += time.perf_counter() - start

    widget._show_state = timed_show_state
    widget._display_timer.timeout.disconnect()
    widget._display_timer.timeout.connect(lambda: widget.isVisible() and widget._sync_display())

    def settle(seconds=0.5):
        end = time.perf_counter() + seconds
        while time.perf_counter() < end:
            app.processEvents()
            time.sleep(0.002)

    def wait_for_paint(limit=0.5):
        before, deadline = draws[0], time.perf_counter() + limit
        while draws[0] == before and time.perf_counter() < deadline:
            app.processEvents()
        app.processEvents()

    rng = np.random.default_rng(0)
    frames = [rng.integers(200, 3000, (FRAME_PX, FRAME_PX), dtype=np.uint16) for _ in range(3)]

    def run(label, subset):
        rows = []
        for n, (well_id, row, col, origin, x_mm, y_mm) in enumerate(subset):
            layout_before = widget._target_layout()
            sent, read, start = uploaded["bytes"], LazyLevel.pixels_read, time.perf_counter()
            busy["seconds"] = 0.0
            for channel in CHANNELS:
                widget.ingest.submit_tile(
                    MosaicTileUpdate(
                        image=frames[n % 3],
                        x_mm=x_mm,
                        y_mm=y_mm,
                        channel_name=channel,
                        well_id=well_id,
                        well_row=row,
                        well_col=col,
                        well_origin_mm=origin,
                    ),
                    PIXEL_SIZE_UM,
                )
            handed_in = time.perf_counter() - start
            # Waiting here stands for the ingestion thread's work: in an acquisition nobody waits for it.
            widget.ingest.flush()
            ingested = time.perf_counter() - start - handed_in
            wait_for_paint()
            rows.append(
                (
                    busy["seconds"] * 1000,
                    (time.perf_counter() - start) * 1000,
                    (uploaded["bytes"] - sent) / 1e6,
                    (LazyLevel.pixels_read - read) / 1e6,
                    widget._target_layout() != layout_before,
                    handed_in * 1000,
                    ingested * 1000,
                )
            )
        a = np.array(rows, dtype=float)
        grew = a[:, 4] > 0
        print(
            f"  {label}: {len(rows)} FOVs x {len(CHANNELS)} channels. Per FOV, median (max): "
            f"handing in {np.median(a[:, 5]):.2f} ({a[:, 5].max():.2f}) ms, "
            f"ingestion thread {np.median(a[:, 6]):.1f} ({a[:, 6].max():.1f}) ms, "
            f"GUI thread busy {np.median(a[:, 0]):.1f} ({a[:, 0].max():.1f}) ms, "
            f"until on screen {np.median(a[:, 1]):.0f} ({a[:, 1].max():.0f}) ms, "
            f"to the GPU {np.median(a[:, 2]):.1f} ({a[:, 2].max():.1f}) MB, "
            f"read from the stores {np.median(a[:, 3]):.1f} ({a[:, 3].max():.1f}) MP"
        )
        if grew.any():
            print(
                f"    the canvas changed on {int(grew.sum())} of them: GUI thread busy "
                f"{np.median(a[grew, 0]):.1f} ({a[grew, 0].max():.1f}) ms"
            )

    settle()
    print(
        f"{args.layout}, {DisplayMode(widget.mode).value} view, {len(fovs)} FOVs, frames {FRAME_PX} px at {PIXEL_SIZE_UM} um"
    )
    for time_point in range(args.timepoints):
        run(f"time point {time_point + 1}, whole canvas in view", fovs)
        if time_point == 0:
            layout = widget._layout
            stores = sum(store.nbytes for store in widget._stores.values())
            height, width = layout.shape
            print(
                f"  canvas {width} x {height} px, {layout.top_level + 1} levels; the stores hold {stores / 1e9:.2f} GB "
                f"(a dense canvas: {len(CHANNELS) * height * width * 2 / 1e9:.2f} GB); process memory grew "
                f"{(process.memory_info().rss - rss_start) / 1e9:.2f} GB"
            )

    well_id, row, col, origin, x_mm, y_mm = fovs[-11]
    if widget.mode == DisplayMode.MOSAIC:
        top, left = widget.top_left_coordinate
        centre = (0, (y_mm - top) * 1000, (x_mm - left) * 1000)
    else:
        slot_h, slot_w = widget.well_slot_shape
        centre = (0, (row + 0.5) * slot_h * 2.0, (col + 0.5) * slot_w * 2.0)
    for label, zoom in (("one well in view", 0.2), ("one mosaic pixel per screen pixel", 0.5)):
        widget._clamping_zoom = True  # the benchmark sets the camera itself
        widget.viewer.camera.center = centre
        widget.viewer.camera.zoom = zoom
        widget._clamping_zoom = False
        settle()
        run(label, fovs[-21:])
        print(f"    level on screen: {widget.viewer.layers[CHANNELS[0]].data_level}")

    other = DisplayMode.MOSAIC if widget.mode == DisplayMode.PLATE else DisplayMode.PLATE
    for target in (other, widget.mode):
        sent, start = uploaded["bytes"], time.perf_counter()
        widget._switch_mode(target)
        wait_for_paint(2.0)
        print(
            f"  switch to {target.value} view: {(time.perf_counter() - start) * 1000:.0f} ms, "
            f"{(uploaded['bytes'] - sent) / 1e6:.1f} MB to the GPU, canvas {widget._layout.shape[1]} x {widget._layout.shape[0]} px"
        )
        settle(0.3)

    if args.rate > 0:
        _paced_run(app, widget, fovs, frames, args.rate, args.seconds, uploaded, process)

    if args.save:
        control._def.SAVE_DOWNSAMPLED_OVERVIEW = True
        control._def.SAVE_DOWNSAMPLED_WELL_IMAGES = False
        with tempfile.TemporaryDirectory(prefix="mosaic_benchmark_") as folder:
            done = []
            widget.signal_view_saved.connect(done.append)
            start = time.perf_counter()
            widget._dispatch_save(os.path.join(folder, "mosaic_view"))
            held = time.perf_counter() - start
            peak = process.memory_info().rss
            while not done:
                app.processEvents()
                peak = max(peak, process.memory_info().rss)
                time.sleep(0.01)
            files = os.listdir(os.path.join(folder, "mosaic_view"))
            size = sum(os.path.getsize(os.path.join(folder, "mosaic_view", name)) for name in files)
            print(
                f"  save: the GUI thread was held {held * 1000:.1f} ms; written in {time.perf_counter() - start:.1f} s, "
                f"{size / 1e9:.2f} GB ({', '.join(sorted(files))}); process memory peaked "
                f"{(peak - rss_start) / 1e9:.2f} GB above the start"
            )
    sys.stdout.flush()
    widget.close()
    os._exit(0)  # napari's teardown is slow and not what is measured


def _paced_run(app, widget, fovs, frames, rate, seconds, uploaded, process):
    """Frames from a thread of their own at ``rate`` FOVs a second, the GUI running freely."""
    widget._clamping_zoom = True
    widget.viewer.reset_view()
    widget._clamping_zoom = False
    hand_in_ms, backlog_mb, stop = [], [], threading.Event()
    sent_fovs = [0]

    def acquire():
        start, n = time.perf_counter(), 0
        while not stop.is_set() and time.perf_counter() - start < seconds:
            well_id, row, col, origin, x_mm, y_mm = fovs[n % len(fovs)]
            for channel in CHANNELS:
                update = MosaicTileUpdate(
                    image=frames[n % 3],
                    x_mm=x_mm,
                    y_mm=y_mm,
                    channel_name=channel,
                    well_id=well_id,
                    well_row=row,
                    well_col=col,
                    well_origin_mm=origin,
                )
                t0 = time.perf_counter()
                widget.ingest.submit_tile(update, PIXEL_SIZE_UM)
                hand_in_ms.append((time.perf_counter() - t0) * 1000)
            raw, reduced = widget.ingest.backlog()
            backlog_mb.append((raw + reduced) / 1e6)
            n += 1
            sent_fovs[0] = n
            delay = start + n / rate - time.perf_counter()
            if delay > 0:
                time.sleep(delay)

    counts = (widget.ingest.tiles_received, widget.ingest.tiles_reduced_by_sender, widget.ingest.tiles_dropped)
    sent, rss = uploaded["bytes"], process.memory_info().rss
    thread = threading.Thread(target=acquire, name="benchmark-acquisition")
    lags, last, peak_rss = [], time.perf_counter(), rss
    thread.start()
    while thread.is_alive():
        app.processEvents()
        now = time.perf_counter()
        lags.append((now - last) * 1000)
        last = now
        peak_rss = max(peak_rss, process.memory_info().rss)
        time.sleep(0.001)
    thread.join()
    start_catch_up = time.perf_counter()
    widget.ingest.flush()
    catch_up = time.perf_counter() - start_catch_up
    received, reduced, dropped = (
        after - before
        for after, before in zip(
            (widget.ingest.tiles_received, widget.ingest.tiles_reduced_by_sender, widget.ingest.tiles_dropped), counts
        )
    )
    hand_in, lag = np.array(hand_in_ms), np.array(lags)
    print(
        f"  {rate:g} FOVs/s for {seconds:g} s from a thread ({sent_fovs[0]} FOVs, {received} frames; asked for "
        f"{rate * seconds:.0f} FOVs):"
    )
    print(
        f"    the acquisition pays per frame: median {np.median(hand_in) * 1000:.0f} us, 99th percentile "
        f"{np.percentile(hand_in, 99) * 1000:.0f} us, max {hand_in.max():.2f} ms"
    )
    print(
        f"    frames waiting: at most {max(backlog_mb):.0f} MB; {reduced} shrunk by the acquisition's thread, "
        f"{dropped} left out of the view; caught up {catch_up * 1000:.0f} ms after the last frame"
    )
    print(
        f"    GUI event loop held: median {np.median(lag):.1f} ms, 95th percentile {np.percentile(lag, 95):.1f} ms, "
        f"max {lag.max():.0f} ms; {(uploaded['bytes'] - sent) / 1e6 / max(1, sent_fovs[0]):.1f} MB to the GPU per FOV; "
        f"process memory peaked {(peak_rss - rss) / 1e9:+.2f} GB"
    )


if __name__ == "__main__":
    main()
