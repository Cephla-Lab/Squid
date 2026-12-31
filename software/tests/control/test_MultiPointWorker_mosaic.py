"""What the acquisition worker tells the mosaic view: the plate layout, and when a time point is complete."""

import contextlib
import threading
import time
from unittest.mock import MagicMock

import numpy as np
import pytest

import control._def
from control.core.job_processing import Job
from control.core.multi_point_utils import MosaicTileUpdate
from control.core.multi_point_worker import MultiPointWorker
from control.widgets_mosaic import DisplayMode, UnifiedMosaicWidget


class _SavesAnImage(Job):
    def run(self):
        return True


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
    # Nobody took the folder's .done over (the answer was not True): it is written here, as ever.
    assert (tmp_path / "0" / ".done").exists()


def _worker_for_one_time_point(tmp_path):
    w = MultiPointWorker.__new__(MultiPointWorker)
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
    w._wait_for_time_point_images = MagicMock()
    w.run_coordinate_acquisition = MagicMock()
    return w


def test_a_time_point_s_done_file_is_left_to_whoever_takes_it_over(tmp_path):
    """A folder's .done may start its upload and removal. Whoever still has something to put into the folder
    is asked before the end of the time point is told, and then writes the .done itself."""
    from control.core.multi_point_utils import MultiPointControllerFunctions

    nothing = lambda *args, **kwargs: None  # noqa: E731
    order = []

    def callbacks(**more):
        return MultiPointControllerFunctions(
            signal_acquisition_start=nothing,
            signal_acquisition_finished=nothing,
            signal_new_image=nothing,
            signal_current_configuration=nothing,
            signal_current_fov=nothing,
            signal_overall_progress=nothing,
            signal_region_progress=nothing,
            signal_timepoint_finished=lambda time_point: order.append(("finished", time_point)),
            **more,
        )

    w = _worker_for_one_time_point(tmp_path)
    futures = []
    w.callbacks = callbacks(
        take_timepoint_done_file=lambda time_point, folder, images_saved: (
            order.append(("asked", time_point, folder)),
            futures.append(images_saved),
        )
        and True
    )
    w.run_single_time_point()
    assert order == [("asked", 0, str(tmp_path / "0")), ("finished", 0)]
    assert not (tmp_path / "0" / ".done").exists()
    assert futures[0].done(), "nothing saves images behind this acquisition: they are saved"

    # Not taken over, or asking failed: written at once.
    for time_point, take in ((1, lambda *args: False), (2, lambda *args: 1 / 0)):
        w = _worker_for_one_time_point(tmp_path)
        w.time_point = time_point
        w.callbacks = callbacks(take_timepoint_done_file=take)
        w.run_single_time_point()
        assert (tmp_path / str(time_point) / ".done").exists()
    # By default nobody takes it.
    w = _worker_for_one_time_point(tmp_path)
    w.time_point = 3
    w.callbacks = callbacks()
    w.run_single_time_point()
    assert (tmp_path / "3" / ".done").exists()


class _Runner:
    """A job runner as the worker sees it: jobs run one at a time, in the order they were dispatched."""

    def __init__(self):
        self.dispatched = self.done = 0
        self.ended = False

    def jobs_dispatched(self):
        return self.dispatched

    def ran_up_to(self, mark):
        return self.done >= mark

    saved_up_to = ran_up_to  # none fails here

    def finished_up_to(self, mark):
        return self.ended or self.ran_up_to(mark)


def _wait(condition, seconds=10.0):
    import time

    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.01)
    return condition()


def test_a_time_point_s_done_file_waits_for_its_images_to_be_saved(tmp_path):
    """Another program may upload a folder and take it away on seeing its .done, and the images are saved
    behind the acquisition, by other processes. The .done is written when the time point's own images are
    saved: the acquisition goes on meanwhile, and the next time point's images are not waited for."""
    import threading
    import time

    from concurrent.futures import Future

    runner = _Runner()
    w = _worker_for_one_time_point(tmp_path)
    w._job_runners = [(object, runner), (object, None)]  # the second job runs in the camera callback itself
    w._jobs_over = threading.Event()
    w._image_save_waits = []
    w._all_images_saved = Future()

    runner.dispatched = 5  # time point 0: five images handed over, two saved so far
    runner.done = 2
    started = time.perf_counter()
    w.run_single_time_point()
    assert time.perf_counter() - started < 2, "the acquisition does not wait for the disk"
    runner.dispatched = 9  # time point 1 is being acquired, and its images queue up behind
    runner.done = 4
    time.sleep(0.3)
    assert not (tmp_path / "0" / ".done").exists()
    runner.done = 5  # the last image of time point 0 is saved; those of time point 1 are not
    assert _wait(lambda: (tmp_path / "0" / ".done").exists())

    # Whoever takes the .done over is told when the images are saved.
    futures = []
    w.time_point = 1
    w.callbacks = MagicMock()
    w.callbacks.take_timepoint_done_file = lambda time_point, folder, images_saved: futures.append(images_saved) or True
    w.run_single_time_point()
    time.sleep(0.3)
    assert not futures[0].done() and not (tmp_path / "1" / ".done").exists()
    runner.done = 9
    assert futures[0].result(10) is True
    assert not (tmp_path / "1" / ".done").exists(), "theirs to write"

    # The acquisition's own .done comes after the time points': when the runners have ended and every time
    # point's wait is over.
    w.time_point = 2
    w.callbacks = MagicMock()
    runner.dispatched = 12
    w.run_single_time_point()
    assert not w.all_images_saved().done()
    runner.done = 12
    w._image_saving_concluding = False
    w._conclude_image_saving([])
    assert w.all_images_saved().result(10) is True
    assert (tmp_path / "2" / ".done").exists(), "written before the acquisition's future was done"


def _worker_with_runner(tmp_path, runner):
    import threading

    from concurrent.futures import Future

    w = _worker_for_one_time_point(tmp_path)
    w.callbacks = MagicMock()
    w._job_runners = [(object, runner)]
    w._jobs_over = threading.Event()
    w._image_save_waits = []
    w._all_images_saved = Future()
    w._image_saving_concluding = False
    return w


def test_a_time_point_whose_images_were_not_all_saved_gets_no_done_file(tmp_path):
    """A runner that ended with jobs left (it was killed: the disk was too far behind) is not waited for, and
    the folders its images are missing from are not marked as complete: not the time point's, not the
    acquisition's. The time points it had saved are."""
    runner = _Runner()
    w = _worker_with_runner(tmp_path, runner)
    runner.dispatched = 3
    w.run_single_time_point()
    w.time_point = 1
    runner.dispatched = 6
    w.run_single_time_point()
    futures = []
    w.time_point = 2
    runner.dispatched = 9
    w.callbacks.take_timepoint_done_file = lambda time_point, folder, images_saved: futures.append(images_saved) or True
    w.run_single_time_point()

    runner.done = 4  # all of time point 0, one image of time point 1
    runner.ended = True
    assert futures[0].result(10) is False, "whoever took the .done over is told"
    w._conclude_image_saving([])
    assert w.all_images_saved().result(10) is False
    assert (tmp_path / "0" / ".done").exists()
    assert not (tmp_path / "1" / ".done").exists()


@pytest.mark.parametrize("saved", [True, False])
def test_an_acquisition_that_broke_off_before_its_job_runners_is_not_waited_for(tmp_path, saved):
    """Its teardown failed before it got to them. Asked when it is over, it says at once what was saved."""
    runner = _Runner()
    w = _worker_with_runner(tmp_path, runner)
    runner.dispatched = 1
    w.run_single_time_point()
    assert not (tmp_path / "0" / ".done").exists()
    runner.done = int(saved)
    assert w.all_images_saved().result(10) is saved
    assert (tmp_path / "0" / ".done").exists() is saved


@pytest.mark.parametrize("exitcode, saved", [(0, True), (None, False), (-15, False)])
def test_a_job_runner_that_did_not_exit_normally_leaves_the_acquisition_without_a_done_file(tmp_path, exitcode, saved):
    """It closes its files while it exits. All its jobs have run, and it hangs there (exit code None) or was
    terminated: the time point's images are saved, but the acquisition is not marked as complete."""
    import threading

    runner = _Runner()
    runner.exitcode = exitcode
    w = _worker_with_runner(tmp_path, runner)
    runner.dispatched = runner.done = 1
    w.run_single_time_point()
    assert (tmp_path / "0" / ".done").exists()

    w.ALL_IMAGES_SAVED_TIMEOUT_S = 0.2
    release = threading.Event()
    shutdown = threading.Thread(target=release.wait, args=(30,), daemon=True)
    shutdown.start()
    if exitcode is not None:
        release.set()
    try:
        w._conclude_image_saving([shutdown])
        assert w.all_images_saved().result(10) is saved
    finally:
        release.set()


def test_a_done_file_that_nobody_took_over_is_not_written_for_images_that_were_not_saved(tmp_path):
    from concurrent.futures import Future

    from control.core.multi_point_utils import done_future, write_done_file_when

    write_done_file_when(done_future(False), str(tmp_path))
    assert not (tmp_path / ".done").exists()
    later = Future()
    write_done_file_when(later, str(tmp_path))
    later.set_result(False)
    assert not (tmp_path / ".done").exists()
    write_done_file_when(done_future(True), str(tmp_path))
    assert (tmp_path / ".done").exists()


def test_a_job_runner_says_whether_the_jobs_up_to_a_mark_have_run():
    from control.core.job_processing import JobRunner

    runner = JobRunner()  # not started: nothing runs
    assert runner.jobs_dispatched() == 0 and runner.finished_up_to(0)

    class _Job:
        capture_image = None

    runner.dispatch(_Job())
    runner.dispatch(_Job())
    mark = runner.jobs_dispatched()
    runner.dispatch(_Job())
    assert mark == 2 and not runner.finished_up_to(mark)
    with runner._pending_count.get_lock():
        runner._pending_count.value -= 1  # as the runner's process does when a job has run
    assert not runner.finished_up_to(mark) and runner.finished_up_to(1)
    with runner._pending_count.get_lock():
        runner._pending_count.value -= 1
    assert runner.finished_up_to(mark) and not runner.finished_up_to(3)
    for mp_queue in (runner._input_queue, runner._output_queue):
        mp_queue.cancel_join_thread()
        mp_queue.close()
    runner._pending_count = None  # as shutdown() leaves it
    assert runner.finished_up_to(3), "shut down: what did not run will not"


def test_a_real_job_runner_keeps_count_across_processes():
    """The jobs run in another process. One that has run counts; one that never ends does not, until the
    runner is killed (as the acquisition does with a runner that is too far behind when it ends)."""
    from control.core.job_processing import HangForeverJob, JobRunner, ThrowImmediatelyJob

    runner = JobRunner()
    runner.start()
    try:
        assert runner.wait_ready(30)
        runner.dispatch(ThrowImmediatelyJob(capture_info=None, capture_image=None))
        assert _wait(lambda: runner.finished_up_to(1), 30), "a job that failed has run all the same"
        runner.dispatch(HangForeverJob(capture_info=None, capture_image=None))
        runner.dispatch(ThrowImmediatelyJob(capture_info=None, capture_image=None))
        mark = runner.jobs_dispatched()
        assert mark == 3 and runner.finished_up_to(1)
        import time

        time.sleep(0.5)
        assert not runner.finished_up_to(2) and not runner.finished_up_to(mark)
        runner.kill()
        assert _wait(lambda: runner.finished_up_to(mark), 30), "it ended: what did not run will not"
        assert runner.ran_up_to(1) and not runner.ran_up_to(2), "and it says which did not"
    finally:
        if runner.is_alive():
            runner.kill()
        runner.shutdown(timeout_s=2.0)
    assert runner.finished_up_to(mark)
    assert runner.ran_up_to(1) and not runner.ran_up_to(2), "still known when it is shut down"


def test_a_save_that_failed_leaves_its_folder_without_a_done_file(tmp_path):
    """A save failed for good (its job cannot succeed; one that the disk refuses is made again instead, see the
    next test): the job has run, and its image is not there. Neither its time point's folder nor the
    acquisition's is marked as complete. The time point before it is."""
    from control.core.job_processing import JobRunner, ThrowImmediatelyJob

    runner = JobRunner()
    runner.start()
    try:
        assert runner.wait_ready(30)
        w = _worker_with_runner(tmp_path, runner)
        runner.dispatch(_SavesAnImage(capture_info=None, capture_image=None))
        w.run_single_time_point()
        assert _wait(lambda: (tmp_path / "0" / ".done").exists(), 30)

        futures = []
        w.callbacks.take_timepoint_done_file = lambda time_point, folder, saved: futures.append(saved) or False
        w.time_point = 1
        runner.dispatch(ThrowImmediatelyJob(capture_info=None, capture_image=None))
        runner.dispatch(_SavesAnImage(capture_info=None, capture_image=None))
        w.run_single_time_point()
        assert futures[0].result(30) is False
    finally:
        runner.shutdown(timeout_s=5.0)
    w._conclude_image_saving([])
    assert w.all_images_saved().result(10) is False, "still known when the runner is shut down"
    assert not (tmp_path / "1" / ".done").exists()


def test_a_save_that_the_disk_refused_and_then_took_leaves_its_folder_with_a_done_file(tmp_path):
    """The disk is full or the network drive is gone: the save is made again until it goes through. Meanwhile
    the job has not run, so the folder's .done waits; afterwards nothing is missing, and it is written."""
    from control.core.job_processing import FailsThenSavesJob, JobRunner, SaveSettings

    quick = SaveSettings(retry_waits_s=(0.01, 0.01), hold_retry_interval_s=0.05)
    disk_full = tmp_path / "disk_full"
    disk_full.write_text("")
    runner = JobRunner()
    runner.start()
    try:
        assert runner.wait_ready(30)
        w = _worker_with_runner(tmp_path, runner)
        futures = []
        w.callbacks.take_timepoint_done_file = lambda time_point, folder, saved: futures.append(saved) or False
        refused = FailsThenSavesJob(
            capture_info=None, capture_image=None, save_settings=quick, while_exists=str(disk_full)
        )
        runner.dispatch(refused)
        runner.dispatch(_SavesAnImage(capture_info=None, capture_image=None))
        w.run_single_time_point()
        assert _wait(lambda: runner.save_status().state == "held", 30)
        import time

        time.sleep(0.3)  # many attempts
        assert not runner.finished_up_to(2) and not runner.saved_up_to(1), "it has not run: it is being made again"
        assert not futures[0].done() and not (tmp_path / "0" / ".done").exists()

        disk_full.unlink()  # room again
        assert futures[0].result(30) is True, "saved at a later attempt: nothing is missing"
        assert runner.saved_up_to(2)
        assert _wait(lambda: (tmp_path / "0" / ".done").exists(), 30)
    finally:
        runner.shutdown(timeout_s=5.0)
    w._conclude_image_saving([])
    assert w.all_images_saved().result(10) is True


def test_a_save_in_the_camera_callback_that_failed_counts_as_well(tmp_path):
    """Without a process of their own, the save jobs run in the camera callback."""
    w = _worker_with_runner(tmp_path, None)
    w._inline_job_failed = True
    w.run_single_time_point()
    w._conclude_image_saving([])
    assert w.all_images_saved().result(10) is False
    assert not (tmp_path / "0" / ".done").exists()
