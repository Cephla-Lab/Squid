#!/usr/bin/env python
"""Soak test of the mosaic view: an acquisition streams frames into it from its own thread while the GUI is
driven at random (pan, zoom, switch views, hide and show, clear, save, new plates), for as long as asked.

It runs the view in a child process and watches it from outside, because the two failures that matter cannot
report themselves: a GUI thread that hangs, and a crash in the graphics driver. The child's GUI thread writes
a heartbeat; the parent kills the child if the heartbeat stops, and fails on a crash, a hang, an exception on
any thread, an error in the log, or a view that does not match its stores at the end.

Usage (from software/):
    python tools/soak_mosaic_view.py                 # 60 s
    python tools/soak_mosaic_view.py --seconds 600 --seed 7

Exit code 0: nothing went wrong. The last line of output is a one-line JSON summary.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time

HEARTBEAT_INTERVAL_S = 0.2
HANG_AFTER_S = 30.0  # without a heartbeat. Generous: a save of a large view may hold the disk for a while.


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--seconds", type=float, default=60.0)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--child", metavar="WORK_DIR", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.child:
        _child(args.child, args.seconds, args.seed)
    else:
        sys.exit(_watch(args.seconds, args.seed))


# --- The parent: start the view, watch it from outside ---


def _watch(seconds: float, seed: int) -> int:
    work_dir = tempfile.mkdtemp(prefix="mosaic_soak_")
    heartbeat = os.path.join(work_dir, "heartbeat")
    result_file = os.path.join(work_dir, "result.json")
    log_file = os.path.join(work_dir, "child.log")
    try:
        with open(log_file, "wb") as log:
            child = subprocess.Popen(
                [sys.executable, "-u", os.path.abspath(__file__), "--child", work_dir, "--seconds", str(seconds)]
                + ["--seed", str(seed)],
                stdout=log,
                stderr=subprocess.STDOUT,
                cwd=os.getcwd(),
            )
            started = time.monotonic()
            hung = False
            while child.poll() is None:
                time.sleep(0.5)
                try:
                    last_beat = os.path.getmtime(heartbeat)
                    stalled = time.time() - last_beat
                except OSError:
                    stalled = time.monotonic() - started  # not up yet: starting counts as stalling
                if stalled > HANG_AFTER_S + (60.0 if not os.path.exists(heartbeat) else 0.0):
                    hung = True
                    child.kill()
                    child.wait()
                    break
        with open(log_file, "r", errors="replace") as log:
            output = log.read()
        summary = {"seconds": seconds, "seed": seed, "exit_code": child.returncode, "hung": hung}
        if os.path.exists(result_file):
            with open(result_file) as f:
                summary.update(json.load(f))
        problems = list(summary.get("problems", []))
        if hung:
            problems.append(f"the GUI thread stopped responding for {HANG_AFTER_S:.0f} s and the view was killed")
        elif "result" not in summary:
            problems.append(f"the view ended without a result (exit code {child.returncode}): a crash")
        if "Traceback (most recent call last)" in output:
            problems.append("a traceback in the output")
        summary["problems"] = problems
        summary["result"] = "skipped" if summary.get("result") == "skipped" else ("failed" if problems else "ok")
        if problems:
            at = output.find("Traceback (most recent call last)")
            if at >= 0:  # the first one, with what led up to it: the end of the output is rarely where it is
                print(output[max(0, at - 2000) : at + 4000])
                print("[...]")
            print(output[-12000:])  # a crash trace of every thread, then the list of extension modules
        print(json.dumps(summary))
        return 0 if not problems else 1
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


# --- The child: the view, an acquisition feeding it, and a user who never rests ---


def _child(work_dir: str, seconds: float, seed: int) -> None:
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import logging
    import math

    import numpy as np
    from qtpy.QtCore import QTimer
    from qtpy.QtWidgets import QApplication

    import control._def
    import control.widgets_mosaic as widgets_mosaic
    from control.core.mosaic_ingest import MosaicIngest, OverviewPlan, replay_sources
    from control.core.mosaic_record import DoneFile, MosaicRecord, MosaicRecorder, RunInfo, replay_plan
    from control.core.multi_point_utils import MosaicTileUpdate, PlateViewInit
    from control.widgets_mosaic import DisplayMode, UnifiedMosaicWidget
    import squid.logging

    problems = []
    result_file = os.path.join(work_dir, "result.json")

    def finish(result, **extra):
        with open(result_file, "w") as f:
            json.dump({"result": result, "problems": problems[:20], **extra}, f)
        sys.stdout.flush()
        os._exit(0)  # napari's teardown is slow, and nothing here needs it

    def note(problem):
        problems.append(problem)
        print("PROBLEM:", problem, flush=True)

    sys.excepthook = lambda kind, value, tb: note(f"exception on the GUI thread: {kind.__name__}: {value}")
    threading.excepthook = lambda a: note(f"exception on thread {a.thread.name}: {a.exc_type.__name__}: {a.exc_value}")

    class _Errors(logging.Handler):
        def emit(self, record):
            # A folder without its view gets no .done and says so: which do, and that it is for that, is
            # looked at in the end (views_of).
            if record.levelno >= logging.ERROR and not record.getMessage().startswith("No .done is written in"):
                note(f"logged {record.levelname} by {record.name}: {record.getMessage()[:300]}")

    logging.getLogger().addHandler(_Errors())
    squid.logging.get_logger("soak").parent.addHandler(_Errors())
    logging.getLogger("vispy").addHandler(_Errors())

    class _Objective:
        pixel_size_um = 0.752

        def get_pixel_size_factor(self):
            return self.pixel_size_um

    class _Camera:
        def get_pixel_size_binned_um(self):
            return 1.0

    class _Contrast:
        def get_scaled_limits(self, name, dtype):
            return (0, 4000)

        def update_limits(self, *args, **kwargs):
            pass

    app = QApplication.instance() or QApplication(sys.argv)
    control._def.MOSAIC_VIEW_TARGET_PIXEL_SIZE_UM = 2.0
    control._def.SAVE_DOWNSAMPLED_OVERVIEW = True
    control._def.SAVE_DOWNSAMPLED_WELL_IMAGES = True
    # Saved overviews are written at a coarser level above this: the soak is of the view, not of the disk.
    widgets_mosaic.SAVE_OVERVIEW_MAX_BYTES = 32 * 1024**2
    widgets_mosaic._save_last_view_mode = lambda mode: None
    widgets_mosaic.LAST_VIEW_MODE_CACHE = os.path.join(work_dir, "last_view_mode.yaml")

    # Every acquisition also writes its mosaic records: a local copy here, and its time points copied into
    # folders that are at times taken away the moment the time point ends, and else when their .done is
    # written (as an uploader would). Nothing may be put into a folder after its .done.
    recorder = MosaicRecorder(os.path.join(work_dir, "history"))
    widget = UnifiedMosaicWidget(_Objective(), _Camera(), _Contrast(), ingest=MosaicIngest(recorder=recorder))
    widget.resize(1200, 800)
    widget.show()
    for _ in range(50):
        app.processEvents()
        time.sleep(0.01)
    try:
        # Without a working OpenGL (a remote desktop without it, say) there is nothing to soak.
        probe = widget.viewer.add_image(np.zeros((8, 8), np.uint8), name="probe")
        widget.viewer.screenshot(canvas_only=True, flash=False)
        widget.viewer.layers.remove(probe)
    except Exception as error:
        finish("skipped", reason=f"no OpenGL here: {error}")

    # The longest the widget's own steps held the GUI thread, by step.
    steps = {}

    def timed(name):
        step = getattr(widget, name)

        def run(*args, **kwargs):
            started = time.perf_counter()
            try:
                return step(*args, **kwargs)
            finally:
                steps[name] = max(steps.get(name, 0), round((time.perf_counter() - started) * 1000))

        setattr(widget, name, run)

    for name in ("_show_state", "_sync_display", "_create_channel_layer", "_drop_layers", "_dispatch_save"):
        timed(name)
    widget._display_timer.timeout.disconnect()
    widget._display_timer.timeout.connect(lambda: widget.isVisible() and widget._sync_display())

    heartbeat = os.path.join(work_dir, "heartbeat")

    def beat():
        with open(heartbeat, "w") as f:
            f.write(str(time.time()))

    beat()
    heart = QTimer()
    heart.timeout.connect(beat)
    heart.start(int(HEARTBEAT_INTERVAL_S * 1000))

    saves_dir = os.path.join(work_dir, "saves")
    counts = {"frames": 0, "acquisitions": 0, "time_points": 0, "actions": 0, "saved": 0, "lag_max_ms": 0.0}
    # What was handed to the mosaic, kept apart from what the recorder says it wrote: per acquisition, the
    # tiles of a time point and the time points that were ended. The records are checked against this.
    ledger = {}
    slowest = {"action": "", "ms": 0.0}
    limits = {}  # acquisition folder -> the size its overviews were planned to stay under

    def on_view_saved(target):
        counts["saved"] += 1
        try:
            names = [name for name in os.listdir(target) if name.endswith(".ome.tiff")]
        except OSError:
            return  # taken away already
        for name in names:
            pixel_um = float(name[: -len("um.ome.tiff")].rsplit("_", 1)[1])
            if not math.log2(pixel_um / 2.0).is_integer():
                counts["overviews_at_a_planned_pixel_size"] = counts.get("overviews_at_a_planned_pixel_size", 0) + 1
            try:
                size = os.path.getsize(os.path.join(target, name))
            except OSError:
                continue
            # Against what its acquisition planned for, when it said: the limit the pixel size was decided for.
            limit = limits.get(os.path.normcase(os.path.dirname(os.path.dirname(os.path.abspath(target)))))
            if limit is None:
                limit = widgets_mosaic.SAVE_OVERVIEW_MAX_BYTES
            if size > limit * 1.02 + 256 * 1024:
                note(f"{name} in {target} is {size / 1e6:.1f} MB: over the limit of {limit / 1e6:.1f} MB")

    widget.signal_view_saved.connect(on_view_saved)
    stop = threading.Event()
    idle = threading.Event()  # no acquisition runs: the time for a Restore
    restoring = threading.Event()
    channels = ["Fluorescence 405 nm Ex", "Fluorescence 488 nm Ex", "Fluorescence 638 nm Ex", "BF LED matrix full"]
    history = os.path.join(work_dir, "history")
    done_files = []
    done_counts = {
        "written": 0,
        "without_copy": 0,
        "folders_taken": 0,
        "restores": 0,
        "restored_tiles": 0,
        "waited_for_images": 0,
        "in_a_hurry": 0,
        "waited_for_views": 0,
    }
    let_go = {}  # folder -> what was in it when its .done was written
    views_of = {}  # marker -> the futures of the views it waits for
    being_saved = {}  # folder -> set when its images are saved and its .done is dealt with
    to_take_away = []  # acquisitions' folders whose .done is written, oldest first

    def listing(folder):
        found = []
        for root, _, names in os.walk(folder):
            for name in names:
                path = os.path.join(root, name)
                try:
                    found.append((os.path.relpath(path, folder), os.path.getsize(path), os.path.getmtime(path)))
                except OSError:
                    pass
        return sorted(found)

    def take_away(folder):
        """What an uploader does on seeing .done. Somebody reading a copy for a moment may hold it up."""
        for _ in range(40):
            shutil.rmtree(folder, ignore_errors=True)
            if not os.path.exists(folder):
                done_counts["folders_taken"] += 1
                return
            time.sleep(0.05)
        note(f"{folder} could not be taken away 2 s after its .done: something of Squid's holds a file in it")

    def check_untouched(folder):
        before = let_go.pop(folder, None)
        if before is not None and os.path.isdir(folder) and listing(folder) != before:
            note(f"{folder} was written into after its .done")

    def time_point_done(folder, remove):
        def write(path):
            if os.path.isdir(path):
                view = os.path.join(path, "mosaic_view")
                names = os.listdir(view) if os.path.isdir(view) else []
                if any(name.endswith(".partial") for name in names):
                    note(f"a copy was still being made in {path} when its .done was written")
                if "mosaic_record.sqlite" not in names:
                    done_counts["without_copy"] += 1
                with open(os.path.join(path, ".done"), "w"):
                    pass
                if remove:
                    take_away(path)
                else:
                    let_go[path] = listing(path)
            done_counts["written"] += 1

        return write

    def acquisition_done(path):
        if os.path.isdir(path):
            for folder in [f for f in list(let_go) if os.path.dirname(f) == path]:
                check_untouched(folder)
            partial = [name for name, _, _ in listing(path) if name.endswith(".partial")]
            if partial:
                note(f"copies were still being made in {path} when its .done was written: {partial[:3]}")
            with open(os.path.join(path, ".done"), "w"):
                pass
            let_go[path] = listing(path)
        done_counts["written"] += 1
        to_take_away.append(path)
        while len(to_take_away) > 2:  # the two latest stay a while: a Restore reads their detail
            folder = to_take_away.pop(0)
            check_untouched(folder)
            take_away(folder)

    def new_done(folder, write, views_saved=()):
        # The images of the time points' folders in this one (when it is an acquisition's) that are still
        # being saved: an acquisition's images are saved when its time points' are, as the acquisition says.
        # (Waited for as the acquisition does: until whatever waited for a time point's images, its .done, is
        # dealt with too, which is a moment after its future is done.)
        inside = [over for path, over in list(being_saved.items()) if os.path.dirname(path) == folder]
        images_saved = None
        if inside or rng.random() < 0.3:
            # The folder's images are still being saved, by another process, for a while: its .done waits.
            from concurrent.futures import Future

            images_saved, checked = Future(), write

            def write(path, images_saved=images_saved, checked=checked):
                if not images_saved.done():
                    note(f"the .done of {path} was written while its images were still being saved")
                checked(path)

            over = threading.Event()

            def saved(images_saved=images_saved, inside=inside, over=over):
                for earlier in inside:
                    earlier.wait(30)
                images_saved.set_result(True)  # the .done that waited for it is written in here
                over.set()
                being_saved.pop(folder, None)

            being_saved[folder] = over
            saving = threading.Timer(float(rng.uniform(0.0, 0.6)), saved)
            saving.daemon = True
            saving.start()
            done_counts["waited_for_images"] += 1
        done = DoneFile(folder, write=write)
        views_of[done] = list(views_saved)
        if images_saved is not None:
            done.wait_for(images_saved)
        for view_saved in views_saved:
            # The view of the time point is saved into the folder too, by the widget: the .done waits for it.
            done.wait_for(view_saved)
            done_counts["waited_for_views"] += 1
        if rng.random() < 0.1:
            # One that does not wait long: it falls due before, while or after the folder's copy is made.
            done.write_after(float(rng.uniform(0.0, 0.5)))
            done_counts["in_a_hurry"] += 1
        done_files.append(done)
        return done

    def acquire():
        """One acquisition after another: a plate scan of a few wells, or a scan with no wells at all, each
        with a few time points and sometimes a z-stack, at one of two objectives."""
        rng = np.random.default_rng(seed)
        frame_px = 800
        frames = [rng.integers(100, 3500, (frame_px, frame_px), dtype=np.uint16) for _ in range(4)]
        while not stop.is_set():
            counts["acquisitions"] += 1
            pixel_size_um = float(rng.choice([0.752, 0.376]))
            fov_mm = frame_px * pixel_size_um / 1000
            grid = int(rng.integers(1, 4))
            used = list(rng.choice(channels, size=int(rng.integers(1, len(channels) + 1)), replace=False))
            num_z = int(rng.choice([1, 1, 3]))
            plate_scan = rng.random() < 0.7
            run_dir = os.path.join(saves_dir, f"run{counts['acquisitions'] % 3}")
            if plate_scan:
                wells = {
                    (int(r), int(c))
                    for r, c in zip(rng.integers(0, 8, int(rng.integers(1, 7))), rng.integers(0, 12, 6))
                }
                jitter = float(rng.choice([0.0, 0.0, 0.05]))  # a plate put back a little off
                origins = {
                    f"{chr(65 + r)}{c + 1}": (14.0 + 9.0 * c + jitter, 11.0 + 9.0 * r + jitter) for r, c in wells
                }
                widget.ingest.submit_plate_layout(
                    PlateViewInit(
                        num_rows=8,
                        num_cols=12,
                        well_slot_shape=(0, 0),
                        fov_grid_shape=(grid, grid),
                        well_ids=sorted(origins),
                        well_slot_size_mm=(grid * fov_mm, grid * fov_mm),
                        well_origins_mm=origins if rng.random() < 0.8 else None,
                    )
                )
                places = [(well_id, origin) for well_id, origin in sorted(origins.items())]
            else:
                x0, y0 = float(rng.uniform(5, 100)), float(rng.uniform(5, 70))
                places = [("", (x0, y0))]
            time_points = int(rng.integers(1, 4))
            # Where the record's copies go: not where the view saves its TIFFs, so that taking a folder
            # away tests the record alone.
            copies_dir = os.path.join(work_dir, "copies", f"acquisition_{counts['acquisitions']}")
            for time_point in range(time_points):
                os.makedirs(os.path.join(copies_dir, str(time_point)), exist_ok=True)
                os.makedirs(os.path.join(run_dir, str(time_point)), exist_ok=True)  # as an acquisition does
            entry = ledger[f"acquisition_{counts['acquisitions']}"] = {
                "tiles": len(places) * grid * grid * len(used),
                "ended": 0,
            }
            # What it plans, as an acquisition says it: the pixel size of its overviews is decided from this.
            xs, ys = [origin[0] for _, origin in places], [origin[1] for _, origin in places]
            plan = OverviewPlan(
                pixel_size_um=float(control._def.MOSAIC_VIEW_TARGET_PIXEL_SIZE_UM),
                max_bytes=int(rng.choice([2, 8, 32])) * 1024**2,
                channels=len(used),
                itemsize=2,
                extent_mm=(max(ys) - min(ys) + grid * fov_mm, max(xs) - min(xs) + grid * fov_mm),
                plate=(8, 12) if plate_scan else None,
                well_extent_mm=(grid * fov_mm, grid * fov_mm),
            )
            if rng.random() < 0.9:
                limits[os.path.normcase(os.path.abspath(copies_dir))] = plan.max_bytes
                widget.ingest.submit_run_start(plan)
            else:
                widget.ingest.submit_run_start(None)
            widget.ingest.submit_begin(
                RunInfo(
                    entry_id=f"acquisition_{counts['acquisitions']}",
                    folder=copies_dir,
                    started_at=time.time(),
                    target_pixel_size_um=float(control._def.MOSAIC_VIEW_TARGET_PIXEL_SIZE_UM),
                    tiles_per_time_point=len(places) * grid * grid * len(used),
                    planes_per_tile=num_z,
                    time_points=time_points,
                )
            )
            for time_point in range(time_points):
                for place, (well_id, (x0, y0)) in enumerate(places):
                    for i in range(grid):
                        for j in range(grid):
                            for z in range(num_z):
                                for channel in used:
                                    if stop.is_set():
                                        # It breaks off in a time point, whose folder's .done goes with the
                                        # acquisition's end.
                                        folder = os.path.join(copies_dir, str(time_point))
                                        left = {time_point: new_done(folder, time_point_done(folder, remove=False))}
                                        widget.ingest.submit_end(
                                            "aborted",
                                            done=new_done(
                                                copies_dir, acquisition_done, widget.timepoint_saves_pending()
                                            ),
                                            time_points=left,
                                        )
                                        return
                                    widget.ingest.submit_tile(
                                        MosaicTileUpdate(
                                            image=frames[counts["frames"] % 4],
                                            x_mm=x0 + (j + 0.5) * fov_mm,
                                            y_mm=y0 + (i + 0.5) * fov_mm,
                                            channel_name=channel,
                                            well_id=well_id,
                                            well_row=ord(well_id[0]) - 65 if well_id else 0,
                                            well_col=int(well_id[1:]) - 1 if well_id else 0,
                                            well_origin_mm=(x0, y0) if well_id else None,
                                            z_index=z,
                                            time_point=time_point,
                                            region=well_id or f"region{place}",
                                            fov=i * grid + j,
                                        ),
                                        pixel_size_um,
                                    )
                                    counts["frames"] += 1
                            time.sleep(float(rng.choice([0.0, 0.002, 0.02])))
                folder = os.path.join(copies_dir, str(time_point))
                done, save_dir = None, run_dir
                if rng.random() < 0.7:  # the folder's .done goes with the end of the time point
                    # And the view of the time point is saved into that folder, as an acquisition's is. Now and
                    # then it is not waited for long: the save then leaves the folder alone, which gets no .done.
                    save_dir = copies_dir
                    view_saved = widget.expect_timepoint_save(
                        folder, float(rng.uniform(0.0, 0.3)) if rng.random() < 0.1 else 30.0
                    )
                    done = new_done(
                        folder,
                        time_point_done(folder, remove=rng.random() < 0.5),
                        [view_saved] if view_saved is not None else [],
                    )
                widget.ingest.submit_timepoint_end(time_point, save_dir, complete=rng.random() < 0.9, done=done)
                entry["ended"] += 1
                if done is None and rng.random() < 0.3:
                    shutil.rmtree(folder, ignore_errors=True)  # taken away with no .done to wait for
                counts["time_points"] += 1
            widget.ingest.submit_end(done=new_done(copies_dir, acquisition_done, widget.timepoint_saves_pending()))
            if rng.random() < 0.3:
                idle.set()
                time.sleep(float(rng.uniform(0.2, 1.0)))
                idle.clear()

    rng = np.random.default_rng(seed + 1)

    def layers():
        return widget._image_layers()

    def pan():
        height, width = widget._layout.shape if widget._layout is not None else (2, 2)
        scale = (widget.viewer_pixel_size_mm or 0.002) * 1000
        widget.viewer.camera.center = (0, float(rng.uniform(0, height)) * scale, float(rng.uniform(0, width)) * scale)

    def zoom():
        widget.viewer.camera.zoom = float(10 ** rng.uniform(-3.5, 0.3))

    def zoom_all_the_way_in():
        widget.viewer.camera.zoom = float(rng.uniform(1.0, 8.0))

    def fit():
        widget.resetView()

    def switch_view():
        widget._switch_mode(DisplayMode.PLATE if widget.mode == DisplayMode.MOSAIC else DisplayMode.MOSAIC)

    def hide_or_show():
        widget.setVisible(not widget.isVisible())

    def clear():
        widget.clearAllLayers()

    def save_view():
        if widget.layers_initialized:
            widget._dispatch_save(os.path.join(saves_dir, f"manual{counts['actions'] % 2}"))

    def toggle_layer():
        if layers():
            layer = layers()[int(rng.integers(len(layers())))]
            layer.visible = not layer.visible

    def contrast():
        if layers():
            low = float(rng.uniform(0, 1000))
            layers()[int(rng.integers(len(layers())))].contrast_limits = (low, low + float(rng.uniform(100, 3000)))

    def resize():
        widget.resize(int(rng.integers(500, 1500)), int(rng.integers(400, 1000)))

    def remove_layer():
        if len(layers()) > 1:
            widget.viewer.layers.remove(layers()[int(rng.integers(len(layers())))])

    def pixel_size():
        control._def.MOSAIC_VIEW_TARGET_PIXEL_SIZE_UM = float(rng.choice([2.0, 2.0, 4.0]))

    def restore():
        """Bring back what the last Clear took away and draw what is shown again, from the records."""
        state = widget._state
        if state is None or not idle.is_set() or restoring.is_set():
            return
        sources = []
        for source in list(state.cleared_sources) + list(state.sources):
            if source not in sources:
                sources.append(source)
        if not sources:
            return
        sources = sources[-3:]
        restoring.set()
        replay = widget.ingest.begin_replay()
        done_counts["restores"] += 1

        def read_back():
            try:
                result = replay_sources(
                    sources, widget.ingest, lambda f, e, detail: replay_plan(history, e, f, detail), replay=replay
                )
                done_counts["restored_tiles"] += result["tiles"] + result["detail_tiles"]
            finally:
                restoring.clear()

        threading.Thread(target=read_back, name="soak-restore", daemon=True).start()

    def double_click():
        if layers() and widget._layout is not None:
            height, width = widget._layout.shape
            scale = (widget.viewer_pixel_size_mm or 0.002) * 1000

            class _Event:
                position = (float(rng.uniform(0, height)) * scale, float(rng.uniform(0, width)) * scale)

            widget._on_double_click(layers()[0], _Event())

    actions = (
        [pan] * 8 + [zoom] * 6 + [zoom_all_the_way_in] * 3 + [fit] * 2 + [switch_view] * 3 + [hide_or_show] * 2
        + [clear, save_view, save_view, toggle_layer, toggle_layer, contrast, resize, remove_layer, pixel_size]
        + [double_click] * 2 + [restore] * 4
    )  # fmt: skip

    def act():
        counts["actions"] += 1
        action = actions[int(rng.integers(len(actions)))]
        started = time.perf_counter()
        try:
            action()
        except Exception as error:
            note(f"{action.__name__} raised {type(error).__name__}: {error}")
        took = (time.perf_counter() - started) * 1000
        if took > slowest["ms"]:
            slowest.update(action=action.__name__, ms=round(took))
        user.start(int(rng.choice([5, 20, 60, 150])))

    user = QTimer()
    user.setSingleShot(True)
    user.timeout.connect(act)
    user.start(100)

    acquisition = threading.Thread(target=acquire, name="soak-acquisition")
    acquisition.start()
    end = time.monotonic() + seconds
    last = time.perf_counter()
    while time.monotonic() < end:
        app.processEvents()
        now = time.perf_counter()
        counts["lag_max_ms"] = max(counts["lag_max_ms"], (now - last) * 1000)
        last = now
        time.sleep(0.001)
    stop.set()
    user.stop()
    acquisition.join(20)
    if acquisition.is_alive():
        note("the acquisition thread did not end: handing a frame to the mosaic must never block")

    # What is on screen must be what the stores hold.
    try:
        if not widget.isVisible():
            widget.show()
        widget._catch_up()
        widget._sync_display()
        app.processEvents()
        layout = widget._layout
        for name, layer in widget._channel_layers.items():
            if layer not in widget.viewer.layers:
                continue
            top = np.asarray(layer.data[-1])
            expected = layout.read(widget._stores[name], layout.top_level, 0, top.shape[0], 0, top.shape[1])
            if not np.array_equal(top, expected):
                note(f"the layer of {name} does not show what its store holds")
        raw, reduced = widget.ingest.backlog()
        if raw or reduced:
            note(f"frames still counted as waiting after catching up: {raw} + {reduced} bytes")
        widget.viewer.screenshot(canvas_only=True, flash=False)
        print("soak: closing the view", flush=True)
        widget.shutdown()
        beat()
        print("soak: closing the records", flush=True)
        recorder.stop()
        beat()
        print("soak: reading the records back", flush=True)
        # Every record opens and reads back, and what the recorder says it wrote is in them.
        records_dir = os.path.join(work_dir, "history", "mosaics")
        names = sorted(os.listdir(records_dir)) if os.path.isdir(records_dir) else []
        # A record that a Restore was reading when it was closed keeps its write-ahead log beside it until
        # Squid starts again: it reads back all the same, which is checked below. A working file too, when it
        # has a time point's only full detail and the Restore read that.
        logs_left = [name for name in names if name.endswith((".sqlite-wal", ".sqlite-shm"))]
        leftovers = [
            name for name in names if name not in logs_left and not name.endswith((".mosaic.sqlite", ".work.sqlite"))
        ]
        if leftovers or (logs_left and not done_counts["restores"]):
            note(f"files left beside the closed records: {(leftovers + logs_left)[:4]}")
        # A working file stays only while it has the one full-detail copy of a time point.
        work_left = [name for name in names if name.endswith(".work.sqlite")]
        for name in work_left:
            with MosaicRecord(os.path.join(records_dir, name)) as record:
                if not any(info.kept and info.export in ("failed", "pending") for info in record.time_points()):
                    note(f"{name} was left though no copy is owed from it")
        names = [name for name in names if name.endswith(".mosaic.sqlite")]
        # Every .done that was handed over is written, but for those of folders whose view was not saved.
        # (Those whose images were still "being saved" when the soak ended are written when they are.)
        deadline = time.monotonic() + 10.0
        while any(
            done.held or (done.released and not done.written and not done.incomplete) for done in done_files
        ) and (time.monotonic() < deadline):
            time.sleep(0.05)
        without_view = [done for done in done_files if done.incomplete]
        if any(done.written for done in without_view):
            note("a .done was written though the view of its folder was not saved")
        for done in done_files:
            view_missing = any(view.done() and view.result() is False for view in views_of[done])
            if done.incomplete != view_missing:
                note(f"{done.folder}: incomplete is {done.incomplete}, a view of it missing is {view_missing}")
        left = [done for done in done_files if not done.written and not done.incomplete]
        if left:
            unwritten = len(left)
            held = sum(1 for done in left if done.held)
            asked = sum(1 for done in left if done.released)
            note(f"{unwritten} of {len(done_files)} .done files were never written ({held} held, {asked} asked for)")
        if done_counts["without_copy"] > recorder.exports_failed:
            note(
                f"{done_counts['without_copy']} folders got their .done without the mosaic record's copy, "
                f"{recorder.exports_failed} copies were reported as not made"
            )
        for folder in list(let_go):
            check_untouched(folder)
        in_records = 0
        absent = sorted(set(ledger) - {name[: -len(".mosaic.sqlite")] for name in names})
        if absent:
            note(f"{len(absent)} acquisition(s) left no record: {absent[:4]}")
        # Every tile handed in is in its record, with or without pixels, unless one was left out on the way.
        nothing_left_out = widget.ingest.tiles_dropped == 0 and recorder.tiles_lost == 0
        few = len(names) <= 400
        for index, name in enumerate(names):
            beat()  # thousands of records after a long soak: this is not the view hanging
            with MosaicRecord(os.path.join(records_dir, name)) as record:
                if record.kind != "local_copy" or not record.meta.get("local_copy_pixel_size_um"):
                    if any(info.recorded for info in record.time_points()):
                        note(f"{name} does not say what pixel size it is kept at")
                if record.meta.get("finished") is not True:
                    note(f"{name} was not closed as finished")
                infos = record.time_points()
                entry = ledger.get(name[: -len(".mosaic.sqlite")])
                if entry is None:
                    note(f"{name} is of no acquisition that was run")
                else:
                    if len(infos) not in (entry["ended"], entry["ended"] + 1):  # + the one it was stopped in
                        note(f"{name}: {len(infos)} time points, {entry['ended']} were ended")
                    for info in infos[: entry["ended"]]:
                        held = info.recorded + info.missing
                        if held > entry["tiles"] or (nothing_left_out and held != entry["tiles"]):
                            note(f"{name}: time point {info.time_point} has {held} of {entry['tiles']} tiles")
                for info in infos:
                    in_records += info.recorded + info.missing
                    if info.status not in ("complete", "partial"):
                        note(f"{name}: time point {info.time_point} is left as {info.status}")
                    if info.kept:
                        # Every tile is listed; after a long soak the pixels are read back for one record in
                        # twenty, else for all.
                        count = sum(1 for _ in record.tiles(info.time_point, pixels=few or index % 20 == 0))
                        if count != info.recorded + info.missing:
                            note(f"{name}: time point {info.time_point} holds {count} tiles, says otherwise")
        written = recorder.tiles_written + recorder.tiles_without_pixels + recorder.tiles_after_copy
        if recorder.tiles_lost or in_records > written or (written and not in_records):
            note(f"the records hold {in_records} tiles, the recorder wrote {written} and lost {recorder.tiles_lost}")
        counts.update(
            records=len(names),
            working_files_left=len(work_left),
            records_closed_while_read=len([name for name in logs_left if name.endswith("-wal")]),
            tiles_recorded=recorder.tiles_written,
            tiles_recorded_without_pixels=recorder.tiles_without_pixels,
            tiles_after_their_folder_was_let_go=recorder.tiles_after_copy,
            local_copy_tiles_without_pixels=recorder.local_copy_tiles_without_pixels,
            copies_not_made=recorder.exports_failed,
            done_files=len(done_files),
            done_without_copy=done_counts["without_copy"],
            folders_taken_away=done_counts["folders_taken"],
            restores=done_counts["restores"],
            done_in_a_hurry=done_counts["in_a_hurry"],
            done_waited_for_images=done_counts["waited_for_images"],
            done_waited_for_views=done_counts["waited_for_views"],
            restored_tiles=done_counts["restored_tiles"],
        )
    except Exception as error:
        note(f"the final check raised {type(error).__name__}: {error}")
    counts["lag_max_ms"] = round(counts["lag_max_ms"])
    finish(
        "ok" if not problems else "failed",
        dropped=widget.ingest.tiles_dropped,
        shrunk_by_sender=widget.ingest.tiles_reduced_by_sender,
        slowest_action=f"{slowest['action']} {slowest['ms']} ms",
        longest_step_ms=steps,
        **counts,
    )


if __name__ == "__main__":
    main()
