import threading
import os
import time

import pytest

from control.core.acquisition_settings import acquisition_data_from_blocks, apply_acquisition_settings
from control.core.fluidics_protocol.ports import ImagingRequest, ImagingStartError
from control.core.multi_point_controller import ACQUISITION_RUNNING
from control.models.fluidics_protocol import CoordinatesBlock, SettingsBlock
from control.widgets_fluidics.qt_imaging_port import QtImagingPort


def _request(scope, controller, run_dir, folder="R01_image"):
    channel = [m.name for m in controller.liveController.get_channels(scope.objective_store.current_objective)][:1]
    limits = controller.stage.get_config()
    fov = [limits.X_AXIS.MIN_POSITION + 1.0, limits.Y_AXIS.MIN_POSITION + 1.0, limits.Z_AXIS.MIN_POSITION + 0.5]
    return ImagingRequest(
        folder=folder,
        run_dir=str(run_dir),
        settings=SettingsBlock.model_validate({"channels": channel, "z_stack": {"nz": 1}}),
        coordinates=CoordinatesBlock.model_validate({"regions": [{"name": "A1", "fovs": [fov]}]}),
        step_index=0,
        attempt=1,
        protocol={"round": "R01", "run_name": "t"},
    )


def _wait_result(qtbot, handle, timeout=30000):
    box = {}

    def done():
        result = handle.wait(0.05)
        if result is None:
            return False
        box["result"] = result
        return True

    qtbot.waitUntil(done, timeout=timeout)
    return box["result"]


def test_start_runs_a_named_acquisition_to_completion(qtbot, qt_controller, tmp_path):
    scope, controller = qt_controller
    controller.set_base_path(str(tmp_path / "manual"))  # what the multipoint UI had set
    port = QtImagingPort(controller, controller.scanCoordinates, scope)
    channels_seen = []
    port.signal_acquisition_channels.connect(channels_seen.append)

    handle = port.start(_request(scope, controller, tmp_path))
    result = _wait_result(qtbot, handle)

    assert result.end_reason == "completed" and result.folder == "R01_image"
    assert controller.base_path == str(tmp_path / "manual")  # the operator's path came back
    assert result.image_count > 0
    assert (tmp_path / "R01_image" / ".done").exists()
    assert len(channels_seen) == 1 and len(channels_seen[0]) == 1
    import yaml

    data = yaml.safe_load((tmp_path / "R01_image" / "acquisition.yaml").read_text())
    assert data["protocol"]["round"] == "R01"


def test_start_from_a_worker_thread_like_the_runner(qtbot, qt_controller, tmp_path):
    scope, controller = qt_controller
    port = QtImagingPort(controller, controller.scanCoordinates, scope)
    box = {}

    def runner_side():
        try:
            handle = port.start(_request(scope, controller, tmp_path, folder="R02_image"))
            while True:
                result = handle.wait(0.05)
                if result is not None:
                    box["result"] = result
                    return
        except Exception as e:  # pragma: no cover - surfaced by the assertion below
            box["error"] = e

    thread = threading.Thread(target=runner_side, daemon=True)
    thread.start()
    qtbot.waitUntil(lambda: "result" in box or "error" in box, timeout=30000)
    thread.join(5)
    assert box.get("error") is None
    assert box["result"].end_reason == "completed"


def test_abort_reports_user_abort(qtbot, qt_controller, tmp_path):
    scope, controller = qt_controller
    port = QtImagingPort(controller, controller.scanCoordinates, scope)
    handle = port.start(_request(scope, controller, tmp_path, folder="R03_image"))
    handle.abort()
    result = _wait_result(qtbot, handle)
    assert result.end_reason == "user_abort"


def test_start_refusals_raise_imaging_start_error(qtbot, qt_controller, tmp_path):
    scope, controller = qt_controller
    port = QtImagingPort(controller, controller.scanCoordinates, scope)
    controller.set_base_path(str(tmp_path / "manual"))
    request = _request(scope, controller, tmp_path, folder="R04_image")
    (tmp_path / "R04_image").mkdir()
    with pytest.raises(ImagingStartError, match="R04_image"):
        port.start(request)
    assert controller.base_path == str(tmp_path / "manual")  # restored on the failure path

    bad = _request(scope, controller, tmp_path, folder="R05_image")
    bad.settings.channels = ["No Such Channel"]
    with pytest.raises(ImagingStartError, match="Invalid channels"):
        port.start(bad)
    assert not (tmp_path / "R05_image").exists()


def test_a_round_is_refused_before_it_changes_anything_while_another_start_holds_the_stage(
    qtbot, qt_controller, tmp_path
):
    # Another starter (the control server, on its own thread) is inside run_acquisition(): it holds the stage, its
    # thread does not exist yet, so acquisition_in_progress() still says no; and it has not read its regions, its
    # channels and its experiment yet. It waits for the window's thread at "preparing", which is where this test
    # holds it. A round that starts now is refused before it touches any of that, and the other run goes on as it
    # was set up. (The round used to replace all of it, wait, and take the other run's end for its own.)
    scope, controller = qt_controller
    port = QtImagingPort(controller, controller.scanCoordinates, scope)
    other = _request(scope, controller, tmp_path)
    other.coordinates.regions[0].name = "B2"
    apply_acquisition_settings(
        controller,
        controller.scanCoordinates,
        scope,
        acquisition_data_from_blocks(other.settings.model_dump(), other.coordinates.model_dump()),
    )
    controller.set_base_path(str(tmp_path / "server"))
    controller.start_new_experiment("the_other_run", add_timestamp=False)
    answer = {}
    starter = threading.Thread(target=lambda: answer.update(started=controller.run_acquisition()), daemon=True)
    starter.start()
    deadline = time.time() + 10
    while scope.stage_motion.holder != ACQUISITION_RUNNING and time.time() < deadline:
        time.sleep(0.01)  # no Qt events are processed here: the other start stays where it waits
    assert scope.stage_motion.holder == ACQUISITION_RUNNING and not controller.acquisition_in_progress()

    with pytest.raises(ImagingStartError, match="another acquisition"):
        port.start(_request(scope, controller, tmp_path, folder="R06_image"))

    assert controller.experiment_ID == "the_other_run" and controller.base_path == str(tmp_path / "server")
    assert list(controller.scanCoordinates.region_centers) == ["B2"]
    assert not (tmp_path / "R06_image").exists()
    qtbot.waitUntil(lambda: (tmp_path / "server" / "the_other_run" / ".done").exists(), timeout=30000)
    qtbot.waitUntil(lambda: not controller.acquisition_in_progress(), timeout=10000)
    starter.join(10)
    assert answer == {"started": True} and controller.last_end_reason == "completed"
    assert "B2" in (tmp_path / "server" / "the_other_run" / "coordinates.csv").read_text()
    assert controller.last_image_count > 0


@pytest.mark.parametrize("the_settings_are_valid", [True, False])
def test_a_start_refused_without_an_end_of_its_own_is_an_error_and_not_a_wait(
    qtbot, qt_controller, tmp_path, monkeypatch, the_settings_are_valid
):
    # The other start takes the stage after the round's first look and before the round's own start does. The
    # controller then refuses the round and reports no end for it, whatever it refused it for, because the end
    # that will come is the other run's. Waiting for that end took the other run's outcome and image count for the
    # round's: a round recorded as completed with no picture in its folder.
    scope, controller = qt_controller
    port = QtImagingPort(controller, controller.scanCoordinates, scope)
    controller.set_base_path(str(tmp_path / "manual"))
    held = []

    def the_other_start_arrives():  # run_acquisition() asks this first, before it takes the stage
        held.append(scope.stage_motion.take(ACQUISITION_RUNNING))
        return the_settings_are_valid

    monkeypatch.setattr(controller, "validate_acquisition_settings", the_other_start_arrives)
    try:
        with pytest.raises(ImagingStartError, match="another acquisition"):
            port.start(_request(scope, controller, tmp_path, folder="R06_image"))
        assert controller.base_path == str(tmp_path / "manual")  # restored on the failure path

        # The other run's end, when it comes, is nobody's result here, and moves nothing of this port's.
        controller.set_base_path(str(tmp_path / "the other run"))
        controller.last_end_reason, controller.last_image_count = "completed", 7
        controller.acquisition_finished.emit()
        assert controller.base_path == str(tmp_path / "the other run")
    finally:
        for hold in held:
            hold.release()
    monkeypatch.undo()

    # With the stage free again, the round starts and reports its own acquisition.
    result = _wait_result(qtbot, port.start(_request(scope, controller, tmp_path, folder="R06_image_attempt2")))
    assert result.end_reason == "completed" and result.folder == "R06_image_attempt2" and result.image_count > 0


def test_a_base_path_that_another_start_has_set_since_is_not_put_back(qtbot, qt_controller, tmp_path, monkeypatch):
    # The other starter sets up its own run AFTER the round has set up its own, and takes the stage before the
    # round's start does. The round is refused. What it put on the controller is no longer there: the base path it
    # saved to put back is not the controller's any more, and writing it would send the other run's files to a
    # folder that was never its own.
    scope, controller = qt_controller
    port = QtImagingPort(controller, controller.scanCoordinates, scope)
    controller.set_base_path(str(tmp_path / "manual"))
    other = _request(scope, controller, tmp_path)
    other.coordinates.regions[0].name = "B2"
    other_data = acquisition_data_from_blocks(other.settings.model_dump(), other.coordinates.model_dump())
    answer = {}
    starter = threading.Thread(target=lambda: answer.update(started=controller.run_acquisition()), daemon=True)
    the_real_question = controller.validate_acquisition_settings

    def the_other_start_arrives():  # the round's run_acquisition() asks this first, before it takes the stage
        monkeypatch.undo()  # the other start asks the real question
        apply_acquisition_settings(controller, controller.scanCoordinates, scope, other_data)
        controller.set_base_path(str(tmp_path / "server"))
        controller.start_new_experiment("the_other_run", add_timestamp=False)
        starter.start()
        deadline = time.time() + 10
        while scope.stage_motion.holder != ACQUISITION_RUNNING and time.time() < deadline:
            time.sleep(0.01)  # no Qt events here: the other start stays where it waits for this thread
        return the_real_question()

    monkeypatch.setattr(controller, "validate_acquisition_settings", the_other_start_arrives)

    with pytest.raises(ImagingStartError, match="another acquisition"):
        port.start(_request(scope, controller, tmp_path, folder="R06_image"))

    assert controller.base_path == str(tmp_path / "server") and controller.experiment_ID == "the_other_run"
    qtbot.waitUntil(lambda: (tmp_path / "server" / "the_other_run" / ".done").exists(), timeout=30000)
    qtbot.waitUntil(lambda: not controller.acquisition_in_progress(), timeout=10000)
    starter.join(10)
    assert answer == {"started": True} and controller.last_end_reason == "completed"
    assert "B2" in (tmp_path / "server" / "the_other_run" / "coordinates.csv").read_text()
    assert not (tmp_path / "manual").exists()


def test_an_early_refusal_writes_no_base_path(qtbot, qt_controller, tmp_path):
    # Refused before it changed anything, the round has nothing to put back: the base path is whatever it is now.
    scope, controller = qt_controller
    port = QtImagingPort(controller, controller.scanCoordinates, scope)
    written = []
    controller.set_base_path(str(tmp_path / "manual"))
    controller.set_base_path = written.append
    other_start = scope.stage_motion.take(ACQUISITION_RUNNING)
    try:
        with pytest.raises(ImagingStartError, match="another acquisition"):
            port.start(_request(scope, controller, tmp_path, folder="R06_image"))
    finally:
        other_start.release()
        del controller.set_base_path

    assert written == []


@pytest.mark.parametrize("refused_by", ["its settings", "a stage held for something else"])
def test_a_start_that_failed_by_itself_still_reports_its_own_end(
    qtbot, qt_controller, tmp_path, monkeypatch, refused_by
):
    # The other kind of refused start (no other acquisition is being started or runs) reports its end itself, and
    # the round gets that as its result, as before: a refusal with a reason is not by itself "another acquisition".
    scope, controller = qt_controller
    port = QtImagingPort(controller, controller.scanCoordinates, scope)
    held = []
    before = controller.base_path
    if refused_by == "its settings":
        monkeypatch.setattr(controller, "validate_acquisition_settings", lambda: False)
    else:
        held.append(scope.stage_motion.take("the stage is at the loading position"))

    try:
        result = _wait_result(qtbot, port.start(_request(scope, controller, tmp_path, folder="R07_image")))
    finally:
        for hold in held:
            hold.release()

    assert result.end_reason == "failed_to_start" and result.image_count == 0
    assert (controller.last_start_refusal is None) == (refused_by == "its settings")
    qtbot.waitUntil(lambda: controller.base_path == before, timeout=5000)  # put back after a failed start too


@pytest.mark.parametrize("the_round", ["completes", "cannot start"])
def test_a_base_path_that_another_starter_set_while_the_round_was_set_up(
    qtbot, qt_controller, tmp_path, monkeypatch, the_round
):
    # Another starter sets its base path while the round's settings are applied. A round that completes gives the
    # operator's path back, as it always did (the other start was refused under it and is over). A round that
    # cannot start gives back what it replaced: the other starter may still go on to its own start.
    scope, controller = qt_controller
    port = QtImagingPort(controller, controller.scanCoordinates, scope)
    controller.set_base_path(str(tmp_path / "manual"))

    def applied_and_then_the_other_starter(*args, **kwargs):
        applied = apply_acquisition_settings(*args, **kwargs)
        controller.set_base_path(str(tmp_path / "server"))
        return applied

    monkeypatch.setattr(
        "control.widgets_fluidics.qt_imaging_port.apply_acquisition_settings", applied_and_then_the_other_starter
    )
    request = _request(scope, controller, tmp_path, folder="R06_image")

    if the_round == "completes":
        result = _wait_result(qtbot, port.start(request))
        assert result.end_reason == "completed"
        qtbot.waitUntil(lambda: controller.base_path == str(tmp_path / "manual"), timeout=5000)
    else:
        os.makedirs(os.path.join(request.run_dir, request.folder))  # the round's folder is already there
        with pytest.raises(ImagingStartError):
            port.start(request)
        assert controller.base_path == str(tmp_path / "server")
