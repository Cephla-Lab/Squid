"""A save that the disk or the network drive refuses does not end the acquisition. The save is made again until it
goes through; the acquisition waits for it before the next FOV, with its lights given up, and goes on by itself.
Giving up on the save is stopping the acquisition, and then the folder gets no .done.

The runs here are whole simulated acquisitions with the real save process. The drive is taken away the way a
dropped network share goes: the file that the acquisition's folder has held from its start is no longer there.
"""

import dataclasses
import os
import threading
import time
from concurrent.futures import Future

import pytest

import control._def
import tests.control.test_MultiPointController as controller_tests
from control.core.multi_point_utils import SavingHeld, saving_held_cause, saving_held_message


def _wait(condition, seconds=60.0):
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.02)
    return condition()


@pytest.fixture(autouse=True)
def quick_retries(monkeypatch):
    monkeypatch.setattr(control._def, "SAVE_RETRY_WAITS_S", [0.05, 0.05])
    monkeypatch.setattr(control._def, "SAVE_HOLD_RETRY_INTERVAL_S", 0.2)


@pytest.fixture
def make_run(tmp_path):
    """Runs that are ended with the test whatever became of it: an acquisition that still waits for its drive
    would keep the test process from ending."""
    runs = []

    def make(**kwargs):
        runs.append(_Run(tmp_path, **kwargs))
        return runs[-1]

    yield make
    for run in runs:
        if run.away.exists():
            run.bring_the_drive_back()
        if run.mpc.thread is not None and run.mpc.thread.is_alive():
            run.mpc.request_abort_aquisition()
            run.mpc.thread.join(60)


class _Run:
    """A simulated acquisition whose drive can be taken away and brought back."""

    def __init__(self, tmp_path, time_points=2):
        self.scope, self.tracker, self.mpc = controller_tests._controller_with_tracker()
        self.mpc.set_base_path(str(tmp_path))
        self.mpc.set_Nt(time_points)
        self.mpc.set_deltat(0)
        self.folder = tmp_path / "run"
        self.marker = self.folder / "acquisition parameters.json"
        self.away = tmp_path / "acquisition parameters.away"
        self.held, self.resumed, self.saved = [], [], []
        self.is_held = threading.Event()
        self.on_image = lambda count: None
        self.on_time_point_finished = lambda time_point: None
        self.images = 0
        self.total_fovs = sum(len(fovs) for fovs in self.mpc.scanCoordinates.region_fov_coordinates.values())
        self.images_per_time_point = self.total_fovs * self.mpc.NZ * len(self.mpc.selected_configurations)

        # The claims on the lights that the acquisition takes, and those it has given up
        self.claims, self.released = [], []
        use = self.scope.illumination_controller.use

        def counted_use(name, wavelengths):
            claim = use(name, wavelengths)
            release = claim.release
            claim.release = lambda: (self.released.append(claim), release())[1]
            self.claims.append(claim)
            return claim

        self.scope.illumination_controller.use = counted_use

        callbacks = self.mpc.callbacks
        new_image = callbacks.signal_new_image

        def image(frame, info):
            new_image(frame, info)
            self.images += 1
            self.on_image(self.images)

        self.mpc.callbacks = dataclasses.replace(
            callbacks,
            signal_new_image=image,
            signal_timepoint_finished=lambda time_point: self.on_time_point_finished(time_point),
            signal_saving_held=lambda held: (self.held.append(held), self.is_held.set()),
            signal_saving_resumed=lambda seconds: (self.resumed.append(seconds), self.is_held.clear()),
            take_acquisition_done_file=lambda folder, saved: self.saved.append(saved) or False,
        )

    def start(self):
        self.mpc.start_new_experiment("run", add_timestamp=False)
        assert self.marker.is_file()
        self.mpc.run_acquisition()
        self.worker = self.mpc.multiPointWorker

    def take_the_drive_away(self):
        os.replace(self.marker, self.away)

    def bring_the_drive_back(self):
        os.replace(self.away, self.marker)

    def finish(self, seconds=120):
        assert self.tracker.finished_event.wait(seconds), "the acquisition ends"
        self.mpc.thread.join(20)
        return self.worker.end_reason

    def image_files(self, time_point):
        folder = self.folder / f"{time_point:0{control._def.FILE_ID_PADDING}}"
        return sorted(p.name for p in folder.glob("*.tiff")) if folder.is_dir() else []

    def done(self, time_point=None):
        folder = self.folder if time_point is None else self.folder / f"{time_point:0{control._def.FILE_ID_PADDING}}"
        return (folder / ".done").exists()


def test_the_acquisition_waits_for_a_drive_that_went_away_and_goes_on_when_it_is_back(make_run):
    run = make_run()
    run.on_image = lambda count: run.take_the_drive_away() if count == 2 else None
    run.start()
    assert run.is_held.wait(60), "the acquisition tells that it waits"

    # It waits: no more images, its lights given up, and whoever asks is told.
    taken = run.images
    assert 2 <= taken < 2 * run.images_per_time_point
    held = run.held[-1]
    assert held.reason == "failing" and held.where == "before the next FOV"
    assert held.images_waiting >= 1 and "acquisition's folder is not there" in held.error
    assert _wait(lambda: len(run.released) == len(run.claims) == 1, 5), "the lights are given up for the wait"
    status = run.mpc.acquisition_saving_status()
    assert status["state"] == "held" and status["images_waiting"] >= 1 and status["since"] == held.since
    time.sleep(1.5)  # several more attempts to save
    assert run.images == taken, "no image is taken while the save is held"
    assert not run.tracker.finished_event.is_set() and not run.resumed
    assert not run.done(0)

    run.bring_the_drive_back()
    assert run.finish() == "completed", "a wait is not an error"
    assert len(run.resumed) == 1 and run.resumed[0] >= 1.5
    assert len(run.claims) == 3, "taken again after the wait, and for the second time point"
    assert len(run.released) == 3
    # Every image of both time points is there, the one whose save was refused included.
    assert run.images == 2 * run.images_per_time_point
    assert len(run.image_files(0)) == len(run.image_files(1)) == run.images_per_time_point
    assert run.saved[0].result(60) is True
    assert _wait(lambda: run.done(0) and run.done(1) and run.done(), 30)


def test_stopping_the_acquisition_gives_up_on_the_save_and_leaves_no_done_file(make_run):
    run = make_run()
    run.on_image = lambda count: run.take_the_drive_away() if count == 2 else None
    run.start()
    assert run.is_held.wait(60)
    taken = run.images

    stopped = time.monotonic()
    run.mpc.request_abort_aquisition()
    assert run.finish(60) == "user_abort"
    assert time.monotonic() - stopped < 45, "the save gets its ten seconds, not for ever"
    assert len(run.resumed) == 1, "the window is closed"
    assert run.images == taken
    assert len(run.image_files(0)) < taken, "its image is not saved"
    assert run.saved[0].result(60) is False
    time.sleep(0.5)
    assert not run.done(0) and not run.done(), "a folder with an image missing is not marked complete"


def test_the_end_of_a_time_point_waits_for_the_drive(make_run):
    """The drive goes with the last image: the time point's coordinates cannot be written, nor its last images
    saved. The acquisition waits with both, and ends complete."""
    run = make_run(time_points=1)
    run.on_image = lambda count: run.take_the_drive_away() if count == run.images_per_time_point else None
    run.start()
    assert run.is_held.wait(60)
    assert run.held[-1].where == "to write coordinates.csv"
    time.sleep(1.0)
    assert not run.tracker.finished_event.is_set(), "it does not end without them"
    assert not run.done(0) and not run.done()

    run.bring_the_drive_back()
    assert run.finish() == "completed"
    assert len(run.image_files(0)) == run.images_per_time_point
    assert (run.folder / f"{0:0{control._def.FILE_ID_PADDING}}" / "coordinates.csv").is_file()
    assert run.saved[0].result(60) is True
    assert _wait(lambda: run.done(0) and run.done(), 30)


def test_a_time_point_waits_for_a_drive_that_is_away_when_it_starts(make_run):
    """Between two time points nothing is being saved, so no save job notices. The acquisition's own writes
    (the time point's folder) do: it must not create the folder in the empty place the drive left."""
    run = make_run()
    run.on_time_point_finished = lambda time_point: run.take_the_drive_away() if time_point == 0 else None
    run.start()
    assert run.is_held.wait(60)
    held = run.held[-1]
    assert held.where == "to write the time point's folder" and "acquisition's folder is not there" in held.error
    time.sleep(0.5)
    assert not (run.folder / f"{1:0{control._def.FILE_ID_PADDING}}").exists(), "nothing is written meanwhile"
    assert run.images == run.images_per_time_point

    run.bring_the_drive_back()
    assert run.finish() == "completed"
    assert len(run.image_files(1)) == run.images_per_time_point
    assert _wait(lambda: run.done(0) and run.done(1) and run.done(), 30)


@pytest.mark.parametrize("answer", [lambda self: 1 / 0, lambda self: None], ids=["raises", "no answer"])
def test_an_acquisition_that_cannot_say_whether_its_images_are_saved_gets_no_done_file(make_run, monkeypatch, answer):
    """The .done can make another program take the folder away. It used to be written when asking failed, or
    gave nothing to wait for."""
    from control.core.multi_point_worker import MultiPointWorker

    monkeypatch.setattr(MultiPointWorker, "all_images_saved", answer)
    run = make_run(time_points=1)
    run.start()
    run.finish()
    assert run.saved[0].result(10) is False
    assert _wait(lambda: run.done(0), 30), "the time point's own .done is not concerned"
    time.sleep(0.5)
    assert not run.done()


# --- What the user is told ----------------------------------------------------------------------------------


def _held(**changes):
    held = SavingHeld(
        reason="failing",
        since=time.time() - 3900,
        error="OSError: [Errno 28] No space left on device",
        path="E:\\run\\0003",
        images_waiting=7,
        where="before the next FOV",
    )
    return dataclasses.replace(held, **changes)


@pytest.mark.parametrize(
    "changes, cause",
    [
        ({}, "the disk is full"),
        ({"error": "FileNotFoundError: [Errno 2] No such file or directory: 'Z:\\\\run\\\\0'"}, "not there"),
        ({"error": "DestinationMissing: [Errno 2] The acquisition's folder is not there"}, "not there"),
        ({"error": "ValueError: NOT_FOUND: Error writing local file"}, "not there"),
        ({"error": "PermissionError: [Errno 13] Permission denied"}, "not permitted"),
        ({"error": "OSError: [Errno 122] Disk quota exceeded"}, "quota"),
        ({"error": "RuntimeError: something else"}, "saving fails"),
        ({"reason": "no_progress", "error": ""}, "has not returned"),
    ],
)
def test_the_cause_is_told_in_plain_words(changes, cause):
    assert cause in saving_held_cause(_held(**changes))


def test_the_message_says_where_since_when_how_many_and_what_happens_next():
    message = saving_held_message(_held())
    assert "E:\\run\\0003" in message and "the disk is full" in message
    assert "1 h 05 min" in message and "7 images are in memory" in message
    assert "waits before the next FOV" in message and "goes on by itself" in message
    assert "[Errno 28] No space left on device" in message, "the system's own words too"
    assert "1 image is in memory" in saving_held_message(_held(images_waiting=1))


def test_the_window_shows_the_wait_and_stops_the_acquisition_only_when_confirmed(qtbot, monkeypatch):
    from qtpy.QtWidgets import QMessageBox

    from control.widgets_saving_held import SavingHeldDialog

    stops = []
    dialog = SavingHeldDialog(lambda: stops.append(True))
    qtbot.addWidget(dialog)
    dialog.show_held(_held())
    assert dialog.isVisible() and "the disk is full" in dialog.label.text()
    dialog.show_held(_held(images_waiting=9))
    assert "9 images" in dialog.label.text()

    asked = []
    monkeypatch.setattr(QMessageBox, "question", lambda *args: asked.append(args[2]) or QMessageBox.No)
    dialog.stop_button.click()
    assert stops == [] and "9 images are not saved yet and will be lost" in asked[0] and ".done" in asked[0]
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.Yes)
    dialog.stop_button.click()
    assert stops == [True] and not dialog.stop_button.isEnabled()

    dialog.close()  # closed by the user: not shown again for the same wait
    dialog.show_held(_held(images_waiting=10))
    assert not dialog.isVisible()
    dialog.resumed()
    dialog.show_held(_held())  # a new wait
    assert dialog.isVisible() and dialog.stop_button.isEnabled()
    dialog.resumed()
    assert not dialog.isVisible()


# --- The parts, one at a time -------------------------------------------------------------------------------

import contextlib  # noqa: E402
from unittest.mock import MagicMock  # noqa: E402

from control.core.job_processing import (  # noqa: E402
    FailsThenSavesJob,
    Job,
    JobCannotSucceed,
    JobResult,
    JobRunner,
    SaveSettings,
    SaveStatus,
)
from control.core.multi_point_worker import MultiPointWorker  # noqa: E402

QUICK = SaveSettings(retry_waits_s=(0.01, 0.01), hold_retry_interval_s=0.05)


class _Saves(Job):
    def run(self):
        return True


def _worker(tmp_path, runner):
    """A worker with only what the end of a time point and of an acquisition read."""
    w = MultiPointWorker.__new__(MultiPointWorker)
    w.time_point = 0
    w.experiment_path = str(tmp_path)
    w.microcontroller = MagicMock()
    w._log = MagicMock()
    w._timing = MagicMock()
    w._timing.get_timer.return_value = contextlib.nullcontext()
    w.coordinates_pd = MagicMock()
    w.initialize_coordinates_dataframe = MagicMock()
    w.initialize_z_stack = MagicMock()
    w._wait_for_time_point_images = MagicMock(return_value=True)
    w.run_coordinate_acquisition = MagicMock()
    w.callbacks = MagicMock()
    w.abort_requested_fn = lambda: False
    w.request_abort_fn = MagicMock()
    w._run_state_beat = MagicMock()
    w._backpressure = MagicMock()
    w._acquisition_error_count = 0
    w._run_state_fatal = False
    w._abort_cause = None
    w._job_runners = [(_Saves, runner)]
    w._jobs_over = threading.Event()
    w._image_save_waits = []
    w._all_images_saved = Future()
    w._image_saving_concluding = False
    return w


@pytest.fixture
def held_runner(tmp_path):
    """A real job runner whose first job is held for as long as the file ``disk_full`` exists."""
    disk_full = tmp_path / "disk_full"
    disk_full.write_text("")
    runner = JobRunner()
    runner.start()
    assert runner.wait_ready(30)
    runner.dispatch(
        FailsThenSavesJob(capture_info=None, capture_image=None, save_settings=QUICK, while_exists=str(disk_full))
    )
    runner.dispatch(_Saves(capture_info=None, capture_image=None))
    assert _wait(lambda: runner.save_status().state == "held")
    yield runner, disk_full
    if runner._shutdown_event is not None:
        if runner.is_alive():
            runner.kill()
        runner.shutdown(timeout_s=5.0)


def test_the_end_of_the_acquisition_waits_for_a_held_save_however_long(tmp_path, held_runner):
    """It used to give the last saves ten seconds, then end the save process and lose them."""
    runner, disk_full = held_runner
    w = _worker(tmp_path, runner)
    finishing = threading.Thread(target=w._finish_jobs, kwargs={"timeout_s": 0.5}, daemon=True)
    finishing.start()
    assert _wait(lambda: w.callbacks.signal_saving_held.called, 10)
    held = w.callbacks.signal_saving_held.call_args[0][0]
    assert held.where == "at its end, for its last images" and held.images_waiting == 2
    finishing.join(2.0)  # several times the timeout
    assert finishing.is_alive() and runner.is_alive(), "the save is not given up while the acquisition is not stopped"

    disk_full.unlink()
    finishing.join(30)
    assert not finishing.is_alive()
    w.callbacks.signal_saving_resumed.assert_called_once()
    assert w.all_images_saved().result(30) is True
    assert w._compute_end_reason() == "completed"


def test_a_stopped_acquisition_gives_a_held_save_its_timeout_and_no_more(tmp_path, held_runner):
    runner, disk_full = held_runner
    w = _worker(tmp_path, runner)
    w.abort_requested_fn = lambda: True
    finishing = threading.Thread(target=w._finish_jobs, kwargs={"timeout_s": 0.5}, daemon=True)
    finishing.start()
    finishing.join(20)
    assert not finishing.is_alive(), "the end of a stopped acquisition does not wait for the disk"
    w.callbacks.signal_saving_held.assert_not_called()  # stopped: no wait to tell of
    assert w.all_images_saved().result(30) is False, "its image is not saved"
    assert w._compute_end_reason() == "user_abort"


def test_the_end_of_the_acquisition_does_not_wait_for_a_job_that_never_arrived(tmp_path, monkeypatch):
    """The last job dispatched was dropped on its way to the save process (the queue drops a job it cannot
    send). No job after it comes to show the gap: the runner sits idle with a job pending, for ever."""

    class _IdleWithAJobPending:
        exitcode = None
        killed = False

        def has_pending(self):
            return True

        def save_status(self):
            return SaveStatus(state="idle", pending=1, no_progress_s=self.no_progress_s)

        def kill(self):
            self.killed, self.exitcode = True, -15

        def shutdown(self, timeout_s):
            pass

        def output_queue(self):
            return None

        def jobs_dispatched(self):
            return 5

        def saved_up_to(self, mark):
            return False

    monkeypatch.setattr(control._def, "SAVE_NO_PROGRESS_AFTER_S", 120.0)
    runner = _IdleWithAJobPending()
    w = _worker(tmp_path, runner)
    runner.no_progress_s = 1.0  # a job on its way
    finishing = threading.Thread(target=w._finish_jobs, kwargs={"timeout_s": 0.2}, daemon=True)
    finishing.start()
    finishing.join(1.0)
    assert finishing.is_alive() and not runner.killed, "it is waited for"
    runner.no_progress_s = 121.0  # it is not coming
    finishing.join(10)
    assert not finishing.is_alive() and runner.killed
    assert w.all_images_saved().result(10) is False
    assert w._compute_end_reason() == "completed_with_errors"


def test_an_acquisition_that_ran_to_its_end_with_an_image_not_saved_did_not_just_complete(tmp_path):
    """The result of a last save that failed may not have come back when the end reason is asked."""

    class _Runner:
        exitcode = None

        def jobs_dispatched(self):
            return 3

        def saved_up_to(self, mark):
            return self.saved

    runner = _Runner()
    w = _worker(tmp_path, runner)
    runner.saved = True
    assert w._compute_end_reason() == "completed"
    runner.saved = False
    assert w._compute_end_reason() == "completed_with_errors"
    runner.saved = True
    w._output_incomplete = True
    assert w._compute_end_reason() == "completed_with_errors"


def test_a_time_point_whose_last_image_was_not_handed_on_gets_no_done_file(tmp_path):
    """The .done waits for the jobs dispatched so far. An image that had not been handed to its job when that
    count was taken is not among them."""

    class _Runner:
        exitcode = None

        def jobs_dispatched(self):
            return 2

        def finished_up_to(self, mark):
            return True

        def saved_up_to(self, mark):
            return True

    w = _worker(tmp_path, _Runner())
    w.run_single_time_point()
    assert _wait(lambda: (tmp_path / "0" / ".done").exists(), 10)

    w.time_point = 1
    w._wait_for_time_point_images = MagicMock(return_value=False)  # timed out: the image may still come
    w.run_single_time_point()
    w._conclude_image_saving([])
    assert w.all_images_saved().result(10) is False, "nor the acquisition's folder"
    assert not (tmp_path / "1" / ".done").exists()


def test_a_time_point_without_its_coordinates_gets_no_done_file(tmp_path):
    """The acquisition was stopped while the disk refused coordinates.csv: the images are all saved, and the
    folder is still not complete."""

    class _Runner:
        exitcode = None

        def jobs_dispatched(self):
            return 2

        def finished_up_to(self, mark):
            return True

        def saved_up_to(self, mark):
            return True

    w = _worker(tmp_path, _Runner())
    write_holding = w._write_holding
    w._write_holding = lambda what, path, write: what != "coordinates.csv" and write_holding(what, path, write)
    futures = []
    w.callbacks.take_timepoint_done_file = lambda time_point, folder, saved: futures.append(saved) or False
    w.run_single_time_point()
    assert futures[0].result(10) is False
    w._conclude_image_saving([])
    assert w.all_images_saved().result(10) is False
    assert not (tmp_path / "0" / ".done").exists()


def _callback_worker(tmp_path, dispatch):
    w = _worker(tmp_path, None)
    runner = MagicMock()
    runner.dispatch = dispatch
    w._job_runners = [(_Saves, runner)]
    w._ready_for_next_trigger = threading.Event()
    w._image_callback_idle = threading.Event()
    w._current_capture_info = MagicMock()
    w._timepoint_image_count = w.image_count = 0
    w._first_job_dispatched = True
    w._save_settings = QUICK
    w._emit_plate_layout = MagicMock()
    frame = MagicMock()
    frame.frame = MagicMock(shape=(8, 8))
    return w, frame


@pytest.mark.parametrize("dispatch", [lambda job: False, lambda job: 1 / 0], ids=["refused", "raised"])
def test_an_image_that_could_not_be_handed_to_its_save_job_counts_as_not_saved(tmp_path, dispatch):
    """No job runner knows of it, so their count of what is saved does not tell that it is missing."""
    w, frame = _callback_worker(tmp_path, dispatch)
    w._image_callback(frame)
    w.request_abort_fn.assert_called_once()
    assert w._output_incomplete and not w._all_saved([])
    assert w._image_callback_idle.is_set()


def test_every_result_is_looked_at_after_one_that_failed(tmp_path):
    """After the first failure the results behind it were not summarized: their errors were not logged or
    counted, and the frames they had written were not told to the viewer."""
    import queue

    w = _worker(tmp_path, MagicMock())
    results = queue.Queue()
    for exception in (JobCannotSucceed("first"), None, JobCannotSucceed("third")):
        results.put(JobResult(job_id="j", result=None, exception=exception))
    w._job_runners[0][1].output_queue.return_value = results
    summary = w._summarize_runner_outputs(drain_all=True)
    assert summary.none_failed is False and w._acquisition_error_count == 2


def test_a_job_runner_that_ended_while_the_acquisition_runs_ends_it(tmp_path):
    runner = MagicMock()
    runner.exitcode = None
    w = _worker(tmp_path, runner)
    assert not w._job_runner_ended()
    runner.exitcode = -9
    assert w._job_runner_ended() and not w._saving_wait_round("before the next FOV")
    assert w._abort_cause == "error"
    w.request_abort_fn.assert_called()


def test_a_save_in_the_camera_callback_is_made_again_a_few_times(tmp_path, monkeypatch):
    """Without a save process the job runs in the camera callback. It cannot be held there; a few quick
    attempts take it past a short refusal."""
    monkeypatch.setattr(control._def, "SAVE_RETRY_WAITS_S", [0.01, 0.01])
    w = _worker(tmp_path, None)
    attempts = []

    class _Refused(Job):
        def run(self):
            attempts.append(1)
            if len(attempts) <= self.failures:
                raise OSError(28, "No space left on device")

    job = _Refused(capture_info=None, capture_image=None)
    job.failures = 2
    assert w._run_job_here(job) is True and len(attempts) == 3
    assert not getattr(w, "_inline_job_failed", False)

    attempts.clear()
    job.failures = 5  # more than the attempts it gets
    assert w._run_job_here(job) is False and len(attempts) == 3
    assert w._inline_job_failed and w._abort_cause == "error"

    attempts.clear()
    w2 = _worker(tmp_path, None)

    class _Wrong(Job):
        def run(self):
            attempts.append(1)
            raise JobCannotSucceed("bad index")

    assert w2._run_job_here(_Wrong(capture_info=None, capture_image=None)) is False and len(attempts) == 1


def _triggering_worker(tmp_path):
    from control._def import TriggerMode

    w = _worker(tmp_path, None)
    w._job_runners = []
    order = []
    w._config_already_applied = lambda config: True
    w.camera = MagicMock()
    w.camera.get_total_frame_time.return_value = 10.0
    w.camera.get_ready_for_trigger.return_value = True
    w.camera.send_trigger.side_effect = lambda **kwargs: (order.append("trigger"), w._ready_for_next_trigger.set())
    w.liveController = MagicMock()
    w.liveController.trigger_mode = TriggerMode.SOFTWARE
    w.liveController.turn_on_illumination.side_effect = lambda: order.append("light on")
    w.liveController.turn_off_illumination.side_effect = lambda: order.append("light off")
    w.wait_till_operation_is_completed = MagicMock()
    w.stage = MagicMock()
    w.use_piezo = False
    w._ready_for_next_trigger = threading.Event()
    w._ready_for_next_trigger.set()
    w._backpressure.should_throttle.return_value = True
    w._backpressure.wait_for_capacity.side_effect = lambda keep_waiting: order.append("wait for room") or keep_waiting()
    return w, order


def test_the_light_comes_on_after_the_wait_for_room_to_save(tmp_path):
    """The wait has no time limit. With the software trigger the light used to come on before it."""
    w, order = _triggering_worker(tmp_path)
    w.acquire_camera_image(MagicMock(), "id", str(tmp_path), 0, "A1", 0, 0)
    assert order == ["wait for room", "light on", "trigger", "light off"]
    w._run_state_beat.assert_called()  # the watchdog's heartbeat goes on through the wait


def test_no_image_is_taken_when_the_acquisition_is_stopped_during_the_wait_for_room(tmp_path):
    w, order = _triggering_worker(tmp_path)
    w.abort_requested_fn = lambda: True
    w.acquire_camera_image(MagicMock(), "id", str(tmp_path), 0, "A1", 0, 0)
    assert order == ["wait for room"]
    w.camera.send_trigger.assert_not_called()


def test_the_wait_for_room_has_no_time_limit_while_the_acquisition_goes_on():
    from control.core.backpressure import BackpressureController

    controller = BackpressureController(max_jobs=1, max_mb=1000.0, timeout_s=0.05)
    controller.job_dispatched(1000)
    assert controller.should_throttle()
    assert controller.wait_for_capacity() is False, "without the question it gives up after its timeout, as before"

    asked = []

    def keep_waiting():
        asked.append(time.monotonic())
        if len(asked) == 8:  # long after the timeout: the save process finishes a job
            with controller.pending_jobs_value.get_lock():
                controller.pending_jobs_value.value = 0
        return True

    assert controller.wait_for_capacity(keep_waiting=keep_waiting) is True
    assert len(asked) == 8 and asked[-1] - asked[0] > 3 * 0.05

    controller.job_dispatched(1000)
    assert controller.wait_for_capacity(keep_waiting=lambda: False) is False, "stopped"
    controller.close()


def test_an_acquisition_waits_for_a_drive_that_went_away_before_its_first_image(make_run):
    """The drive goes between the making of the acquisition's folder and the start of the acquisition. The file
    that tells the folder from an empty place is then not there to be seen, and is expected all the same."""
    run = make_run(time_points=1)
    run.mpc.start_new_experiment("run", add_timestamp=False)
    run.take_the_drive_away()
    run.mpc.run_acquisition()
    run.worker = run.mpc.multiPointWorker
    assert run.is_held.wait(60)
    assert "acquisition's folder is not there" in run.held[-1].error
    time.sleep(0.5)
    assert not (run.folder / f"{0:0{control._def.FILE_ID_PADDING}}").exists(), "nothing is written meanwhile"
    run.bring_the_drive_back()
    assert run.finish() == "completed"
    assert len(run.image_files(0)) == run.images_per_time_point
    assert _wait(lambda: run.done(0) and run.done(), 30)


class _RunnerWithStatus:
    """A job runner as the acquisition sees it between two FOVs."""

    exitcode = None

    def __init__(self, **status):
        self.status = status

    def save_status(self):
        return SaveStatus(**self.status)


def test_a_job_runner_that_ended_is_seen_before_the_next_fov(tmp_path):
    """An ended runner holds no save, so the look for a held save found nothing and the acquisition went on
    taking images that nobody saved."""
    runner = MagicMock()
    runner.exitcode = -9
    w = _worker(tmp_path, runner)
    w._wait_while_saving_is_held()
    assert w._abort_cause == "error"
    w.request_abort_fn.assert_called()


def test_a_job_that_never_arrived_ends_the_acquisition_before_the_next_fov(tmp_path, monkeypatch):
    """Its room in the queue is never given back: with a queue of one, the next image would wait for it for
    ever, and no later job would come to show the gap."""
    monkeypatch.setattr(control._def, "SAVE_NO_PROGRESS_AFTER_S", 120.0)
    runner = _RunnerWithStatus(state="idle", pending=1, no_progress_s=5.0)
    w = _worker(tmp_path, runner)
    w._wait_while_saving_is_held()
    assert w._abort_cause is None and not w._output_incomplete, "a job on its way"
    assert w._saving_wait_round("inside a FOV, before its next image") is True

    runner.status["no_progress_s"] = 121.0
    assert w._saving_wait_round("inside a FOV, before its next image") is False, "the wait for room ends"
    assert w._abort_cause == "error" and w._output_incomplete
    assert not w._all_saved([])


@pytest.mark.parametrize("state", ["saving", "retrying", "held"])
def test_a_save_that_does_not_return_is_told_at_whichever_attempt(tmp_path, monkeypatch, state):
    """A drive that hangs: the first attempt may have failed and the second not come back."""
    monkeypatch.setattr(control._def, "SAVE_NO_PROGRESS_AFTER_S", 120.0)
    monkeypatch.setattr(control._def, "SAVE_HOLD_RETRY_INTERVAL_S", 10.0)
    monkeypatch.setattr(control._def, "SAVE_RETRY_WAITS_S", [0.5, 2.0, 5.0])
    runner = _RunnerWithStatus(state=state, pending=2, no_progress_s=8.0, failing_since=time.time() - 300, error="e")
    w = _worker(tmp_path, runner)
    held = w._saving_held_now("before the next FOV")
    assert (held.reason if held else None) == {"saving": None, "retrying": None, "held": "failing"}[state]
    runner.status["no_progress_s"] = 200.0
    held = w._saving_held_now("before the next FOV")
    assert held is not None and held.reason == "no_progress" and held.images_waiting == 2


def test_stopping_while_the_time_point_folder_is_refused_leaves_no_done_file(tmp_path):
    """The images of the time points before it are all saved; the acquisition is still not complete."""

    class _Runner:
        exitcode = None

        def jobs_dispatched(self):
            return 2

        def finished_up_to(self, mark):
            return True

        def saved_up_to(self, mark):
            return True

    w = _worker(tmp_path, _Runner())
    w._write_holding = lambda what, path, write: False  # stopped while the disk refused it
    assert w._all_saved([])
    w.run_single_time_point()
    w.run_coordinate_acquisition.assert_not_called()
    assert not w._all_saved([])
    w._conclude_image_saving([])
    assert w.all_images_saved().result(10) is False
