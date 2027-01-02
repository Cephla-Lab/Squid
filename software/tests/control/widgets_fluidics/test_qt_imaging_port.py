import threading

import pytest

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


def test_a_start_refused_under_another_start_is_an_error_and_not_a_wait(qtbot, qt_controller, tmp_path):
    # Another start (the control server's, on its own thread) holds the stage and has not started its thread yet:
    # acquisition_in_progress() is still False, and run_acquisition() refuses without reporting an end, because
    # the end that will be reported is the other run's. Waiting for that end took the other run's outcome and
    # image count for this round's: a round recorded as completed with no picture in its folder.
    scope, controller = qt_controller
    port = QtImagingPort(controller, controller.scanCoordinates, scope)
    controller.set_base_path(str(tmp_path / "manual"))
    other_start = scope.stage_motion.take(ACQUISITION_RUNNING)
    try:
        assert not controller.acquisition_in_progress()
        with pytest.raises(ImagingStartError, match=ACQUISITION_RUNNING):
            port.start(_request(scope, controller, tmp_path, folder="R06_image"))
        assert controller.base_path == str(tmp_path / "manual")  # restored on the failure path

        # The other run's end, when it comes, is nobody's result here, and moves nothing of this port's.
        controller.set_base_path(str(tmp_path / "the other run"))
        controller.last_end_reason, controller.last_image_count = "completed", 7
        controller.acquisition_finished.emit()
        assert controller.base_path == str(tmp_path / "the other run")
    finally:
        other_start.release()

    # With the stage free again, the round starts and reports its own acquisition.
    result = _wait_result(qtbot, port.start(_request(scope, controller, tmp_path, folder="R06_image_attempt2")))
    assert result.end_reason == "completed" and result.folder == "R06_image_attempt2" and result.image_count > 0


def test_a_start_that_failed_by_itself_still_reports_its_own_end(qtbot, qt_controller, tmp_path, monkeypatch):
    # The other kind of refused start (nothing else holds the stage) reports its end itself, and the round gets
    # that as its result, as before.
    scope, controller = qt_controller
    port = QtImagingPort(controller, controller.scanCoordinates, scope)
    monkeypatch.setattr(controller, "validate_acquisition_settings", lambda: False)

    result = _wait_result(qtbot, port.start(_request(scope, controller, tmp_path, folder="R07_image")))

    assert result.end_reason == "failed_to_start" and result.image_count == 0
