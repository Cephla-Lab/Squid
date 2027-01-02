import threading

import pytest

from control.core.fluidics_protocol.ports import ImagingRequest, ImagingStartError
from control.models.fluidics_protocol import CoordinatesBlock, SettingsBlock
from control.widgets_fluidics.qt_imaging_port import QtImagingPort


def _request(scope, controller, run_dir, folder="R01_image", z_stack=None, two_fovs_without_z=False):
    channel = [m.name for m in controller.liveController.get_channels(scope.objective_store.current_objective)][:1]
    limits = controller.stage.get_config()
    fov = [limits.X_AXIS.MIN_POSITION + 1.0, limits.Y_AXIS.MIN_POSITION + 1.0, limits.Z_AXIS.MIN_POSITION + 0.5]
    # FOVs with no z of their own are imaged from the z the stage is at: the second from where the first left it.
    fovs = [fov[:2], [fov[0] + 0.5, fov[1]]] if two_fovs_without_z else [fov]
    return ImagingRequest(
        folder=folder,
        run_dir=str(run_dir),
        settings=SettingsBlock.model_validate({"channels": channel, "z_stack": z_stack or {"nz": 1}}),
        coordinates=CoordinatesBlock.model_validate({"regions": [{"name": "A1", "fovs": fovs}]}),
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


def _z_um(folder):
    """The z of every plane taken, in the order taken (coordinates.csv of the step's only time point)."""
    import csv

    with open(folder / "0" / "coordinates.csv") as f:
        return [float(row["z (um)"]) for row in csv.DictReader(f)]


def test_a_step_with_a_z_offset_is_taken_that_far_from_the_focus_and_the_next_step_is_not(
    qtbot, qt_controller, tmp_path
):
    """z_stack.offset_um moves the whole stack of that step; the step after it, which sets none, is where it
    always was (the offset belongs to one run and is not kept on the shared controller)."""
    import yaml

    scope, controller = qt_controller
    port = QtImagingPort(controller, controller.scanCoordinates, scope)
    stack = {"nz": 3, "delta_z_um": 1.5, "config": "FROM CENTER"}

    shifted = _request(scope, controller, tmp_path, folder="R02_prescan", z_stack={**stack, "offset_um": -3.0})
    focus_um = shifted.coordinates.regions[0].fovs[0][2] * 1000
    assert _wait_result(qtbot, port.start(shifted)).end_reason == "completed"

    plain = _request(scope, controller, tmp_path, folder="R02_image", z_stack=stack)
    assert _wait_result(qtbot, port.start(plain)).end_reason == "completed"

    assert _z_um(tmp_path / "R02_image") == pytest.approx([focus_um - 1.5, focus_um, focus_um + 1.5], abs=0.2)
    assert _z_um(tmp_path / "R02_prescan") == pytest.approx([focus_um - 4.5, focus_um - 3.0, focus_um - 1.5], abs=0.2)
    # the record of each step says where its stack was taken
    record = {
        f: yaml.safe_load((tmp_path / f / "acquisition.yaml").read_text())["z_stack"]
        for f in ("R02_prescan", "R02_image")
    }
    assert record["R02_prescan"]["offset_um"] == -3.0 and record["R02_image"]["offset_um"] == 0.0


def test_one_plane_with_a_z_offset_is_one_picture_at_that_distance(qtbot, qt_controller, tmp_path):
    scope, controller = qt_controller
    port = QtImagingPort(controller, controller.scanCoordinates, scope)
    request = _request(scope, controller, tmp_path, folder="R02_prescan", z_stack={"nz": 1, "offset_um": 2.0})
    focus_um = request.coordinates.regions[0].fovs[0][2] * 1000
    result = _wait_result(qtbot, port.start(request))
    assert result.end_reason == "completed" and result.image_count == 1
    assert _z_um(tmp_path / "R02_prescan") == pytest.approx([focus_um + 2.0], abs=0.2)


def test_the_z_offset_is_taken_back_after_each_fov(qtbot, qt_controller, tmp_path):
    """FOVs with no z of their own: the second is imaged from the z the first one left, so it is at the same
    distance from the same focus, not at twice the distance (which an offset that is not taken back would give)."""
    scope, controller = qt_controller
    port = QtImagingPort(controller, controller.scanCoordinates, scope)
    request = _request(
        scope,
        controller,
        tmp_path,
        folder="R02_prescan",
        z_stack={"nz": 2, "delta_z_um": 1.5, "config": "FROM BOTTOM", "offset_um": -3.0},
        two_fovs_without_z=True,
    )
    controller.stage.move_z_to(controller.stage.get_config().Z_AXIS.MIN_POSITION + 0.5)  # the focus the run starts from
    focus_um = controller.stage.get_pos().z_mm * 1000
    assert _wait_result(qtbot, port.start(request)).end_reason == "completed"
    one_fov = [focus_um - 3.0, focus_um - 1.5]
    assert _z_um(tmp_path / "R02_prescan") == pytest.approx(one_fov + one_fov, abs=0.2)
