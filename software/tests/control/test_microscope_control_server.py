"""
Unit tests for control/microscope_control_server.py

Tests for the _cmd_run_acquisition_from_yaml command.
"""

import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from qtpy.QtCore import QObject, QThread, Slot

from squid.stage.reservation import StageMotionReservation


def create_mock_channel(name: str) -> MagicMock:
    """Create a mock channel configuration."""
    mock = MagicMock()
    mock.name = name
    return mock


def create_mock_server(objective: str = "20x", channels: list = None):
    """Create a mock MicroscopeControlServer with configurable attributes."""
    from control.microscope_control_server import MicroscopeControlServer

    if channels is None:
        channels = ["BF LED matrix full", "Fluorescence 488 nm Ex"]

    mock_microscope = MagicMock()
    mock_microscope.stage_motion = StageMotionReservation()  # free: a MagicMock holder would refuse every start
    mock_microscope.objective_store.current_objective = objective
    mock_microscope.stage.get_pos.return_value = MagicMock(z_mm=1.0)
    mock_microscope.camera = MagicMock()
    mock_microscope.camera.get_binning.return_value = (1, 1)

    mock_channels = [create_mock_channel(name) for name in channels]
    mock_microscope.config_repo.get_merged_channels.return_value = mock_channels

    mock_multipoint = MagicMock()
    mock_multipoint.acquisition_in_progress.return_value = False
    mock_multipoint.last_start_refusal = None
    mock_multipoint.experiment_ID = "test_experiment"
    # What set_selected_configurations would have resolved for these channels
    mock_multipoint.selected_configurations = mock_channels

    mock_scan_coords = MagicMock()
    mock_scan_coords.region_fov_coordinates = {"B6": [(0, 0)], "B7": [(0, 0)]}

    with patch.object(MicroscopeControlServer, "__init__", lambda self: None):
        server = MicroscopeControlServer()
        server._log = MagicMock()
        server.microscope = mock_microscope
        server.multipoint_controller = mock_multipoint
        server.scan_coordinates = mock_scan_coords
        server.gui = None

    return server


SAMPLE_WELLPLATE_YAML = """
acquisition:
  widget_type: wellplate
  xy_mode: Select Wells
objective:
  name: 20x
  magnification: 20.0
  pixel_size_um: 0.188
  camera_binning:
    - 1
    - 1
z_stack:
  nz: 3
  delta_z_mm: 0.002
  use_piezo: true
time_series:
  nt: 2
  delta_t_s: 30.0
channels:
  - name: BF LED matrix full
  - name: Fluorescence 488 nm Ex
autofocus:
  contrast_af: false
  laser_af: true
sample:
  wellplate_format: 96 well plate
wellplate_scan:
  scan_size_mm: 2.0
  overlap_percent: 10.0
  regions:
    - name: B6
      center_mm: [56.31, 19.75, 1.2]
      shape: Square
    - name: B7
      center_mm: [65.31, 19.75, 1.2]
      shape: Square
"""


class TestRunAcquisitionFromYAML:
    """Tests for _cmd_run_acquisition_from_yaml command."""

    @pytest.fixture
    def sample_yaml_content(self):
        """Sample YAML content for testing."""
        return SAMPLE_WELLPLATE_YAML

    @pytest.fixture
    def yaml_file(self, tmp_path, sample_yaml_content):
        """Create a temporary YAML file for testing."""
        yaml_path = tmp_path / "test_acquisition.yaml"
        yaml_path.write_text(sample_yaml_content)
        return str(yaml_path)

    @pytest.fixture
    def mock_server(self):
        """Create a mock MicroscopeControlServer with necessary attributes."""
        return create_mock_server()

    def test_file_not_found(self, mock_server):
        """Test that FileNotFoundError is raised for missing YAML file."""
        with pytest.raises(FileNotFoundError, match="YAML file not found"):
            mock_server._cmd_run_acquisition_from_yaml(yaml_path="/nonexistent/path/acquisition.yaml")

    def test_parse_yaml_success(self, mock_server, yaml_file):
        """Test successful YAML parsing and acquisition start."""
        result = mock_server._cmd_run_acquisition_from_yaml(yaml_path=yaml_file)

        assert result["started"] is True
        assert result["widget_type"] == "wellplate"
        assert result["channels"] == ["BF LED matrix full", "Fluorescence 488 nm Ex"]
        assert result["nz"] == 3
        assert result["nt"] == 2
        assert "experiment_id" in result

    def test_acquisition_in_progress_error(self, mock_server, yaml_file):
        """Test error when acquisition is already running."""
        mock_server.multipoint_controller.acquisition_in_progress.return_value = True

        with pytest.raises(RuntimeError, match="Acquisition already in progress"):
            mock_server._cmd_run_acquisition_from_yaml(yaml_path=yaml_file)

    def test_hardware_mismatch_objective(self, mock_server, yaml_file):
        """Test error when objective doesn't match YAML."""
        mock_server.microscope.objective_store.current_objective = "10x"  # Different from YAML's 20x

        with pytest.raises(RuntimeError, match="Hardware configuration mismatch"):
            mock_server._cmd_run_acquisition_from_yaml(yaml_path=yaml_file)

    def test_hardware_mismatch_piezo(self, mock_server, yaml_file):
        """A YAML whose z-stack ran on the piezo is refused on a microscope without one."""
        mock_server.multipoint_controller.piezo = None  # SAMPLE_WELLPLATE_YAML has use_piezo: true

        with pytest.raises(RuntimeError, match="(?s)Hardware configuration mismatch.*no piezo"):
            mock_server._cmd_run_acquisition_from_yaml(yaml_path=yaml_file)

    def test_hardware_mismatch_binning(self, mock_server, yaml_file):
        """Test error when camera binning doesn't match YAML."""
        mock_server.microscope.camera.get_binning.return_value = (2, 2)  # Different from YAML's (1,1)

        with pytest.raises(RuntimeError, match="Hardware configuration mismatch"):
            mock_server._cmd_run_acquisition_from_yaml(yaml_path=yaml_file)

    def test_invalid_channel_error(self, mock_server, yaml_file):
        """Test error when YAML specifies channels that don't exist."""
        # Only return one channel, so the second one will be invalid
        mock_channel = MagicMock()
        mock_channel.name = "BF LED matrix full"
        mock_server.microscope.config_repo.get_merged_channels.return_value = [mock_channel]

        with pytest.raises(ValueError, match="Invalid channels"):
            mock_server._cmd_run_acquisition_from_yaml(yaml_path=yaml_file)

    def test_failed_start_is_reported_as_an_error(self, mock_server, yaml_file):
        """A start aborted by the controller (busy MCU) must not come back as started: True."""
        mock_server.multipoint_controller.run_acquisition.return_value = False

        with pytest.raises(RuntimeError, match="did not start"):
            mock_server._cmd_run_acquisition_from_yaml(yaml_path=yaml_file)

    def test_wells_override(self, mock_server, yaml_file):
        """Test that wells parameter overrides YAML regions."""
        result = mock_server._cmd_run_acquisition_from_yaml(yaml_path=yaml_file, wells="A1:A2")

        assert result["started"] is True
        # Verify scan_coordinates.clear_regions was called
        mock_server.scan_coordinates.clear_regions.assert_called_once()
        # Verify add_region was called (for wellplate mode with wells override)
        assert mock_server.scan_coordinates.add_region.called

    def test_multipoint_controller_settings(self, mock_server, yaml_file):
        """Test that MultiPointController is configured correctly from YAML."""
        mock_server._cmd_run_acquisition_from_yaml(yaml_path=yaml_file)

        # Verify controller settings were applied
        mock_server.multipoint_controller.set_NZ.assert_called_with(3)
        mock_server.multipoint_controller.set_deltaZ.assert_called_with(2.0)  # 0.002 mm * 1000 = 2.0 um
        mock_server.multipoint_controller.set_Nt.assert_called_with(2)
        mock_server.multipoint_controller.set_deltat.assert_called_with(30.0)
        mock_server.multipoint_controller.set_selected_configurations.assert_called_with(
            ["BF LED matrix full", "Fluorescence 488 nm Ex"]
        )

    def test_autofocus_settings(self, mock_server, yaml_file):
        """Test that autofocus settings are applied from YAML."""
        mock_server._cmd_run_acquisition_from_yaml(yaml_path=yaml_file)

        mock_server.multipoint_controller.set_af_flag.assert_called_with(False)
        mock_server.multipoint_controller.set_reflection_af_flag.assert_called_with(True)

    def test_run_acquisition_called(self, mock_server, yaml_file):
        """Test that run_acquisition is called after configuration."""
        mock_server._cmd_run_acquisition_from_yaml(yaml_path=yaml_file)

        mock_server.multipoint_controller.run_acquisition.assert_called_once()

    def test_no_regions_error(self, mock_server, tmp_path):
        """Test error when YAML has no regions and no wells override."""
        yaml_content = """
acquisition:
  widget_type: wellplate
  xy_mode: Select Wells
objective:
  name: 20x
  camera_binning: [1, 1]
z_stack:
  nz: 1
  delta_z_mm: 0.001
time_series:
  nt: 1
channels:
  - name: BF LED matrix full
autofocus:
  contrast_af: false
  laser_af: false
wellplate_scan:
  overlap_percent: 10.0
"""
        yaml_path = tmp_path / "no_regions.yaml"
        yaml_path.write_text(yaml_content)

        # The ValueError is wrapped in RuntimeError by the exception handler
        with pytest.raises(RuntimeError, match="No wells or regions specified"):
            mock_server._cmd_run_acquisition_from_yaml(yaml_path=str(yaml_path))


class TestRunAcquisitionFromYAMLIntegration:
    """Integration-style tests that use more realistic mocking."""

    @pytest.fixture
    def flexible_yaml_content(self):
        """Sample flexible widget YAML content."""
        return """
acquisition:
  widget_type: flexible
  xy_mode: Manual
objective:
  name: 10x
  magnification: 10.0
  camera_binning: [1, 1]
z_stack:
  nz: 1
  delta_z_mm: 0.001
  use_piezo: false
time_series:
  nt: 1
  delta_t_s: 0.0
channels:
  - name: BF LED matrix full
autofocus:
  contrast_af: false
  laser_af: false
flexible_scan:
  nx: 2
  ny: 2
  delta_x_mm: 0.5
  delta_y_mm: 0.5
  overlap_percent: 10.0
  positions:
    - name: pos1
      center_mm: [10.0, 20.0, 1.0]
    - name: pos2
      center_mm: [15.0, 25.0, 1.0]
"""

    @pytest.fixture
    def flexible_yaml_file(self, tmp_path, flexible_yaml_content):
        """Create a temporary flexible YAML file for testing."""
        yaml_path = tmp_path / "test_flexible.yaml"
        yaml_path.write_text(flexible_yaml_content)
        return str(yaml_path)

    @pytest.fixture
    def mock_flexible_server(self):
        """Create a mock server for flexible widget tests."""
        return create_mock_server(objective="10x", channels=["BF LED matrix full"])

    def test_flexible_widget_type_is_accepted(self, mock_flexible_server, flexible_yaml_file):
        """Flexible YAMLs run through the shared settings function (positions -> add_flexible_region)."""
        result = mock_flexible_server._cmd_run_acquisition_from_yaml(yaml_path=flexible_yaml_file)

        assert result["started"] is True
        assert result["widget_type"] == "flexible"
        assert mock_flexible_server.scan_coordinates.add_flexible_region.called
        mock_flexible_server.multipoint_controller.set_widget_type.assert_called_with("flexible")


SIMPLE_WELLPLATE_YAML = """
acquisition:
  widget_type: wellplate
  xy_mode: Select Wells
objective:
  name: 20x
  camera_binning: [1, 1]
z_stack:
  nz: 1
  delta_z_mm: 0.001
  use_piezo: true
time_series:
  nt: 1
  delta_t_s: 0.0
channels:
  - name: BF LED matrix full
autofocus:
  contrast_af: false
  laser_af: false
wellplate_scan:
  scan_size_mm: 2.0
  overlap_percent: 10.0
  regions:
    - name: B6
      center_mm: [56.31, 19.75, 1.2]
"""


class TestRunAcquisitionFromYAMLOverrides:
    """Tests for parameter overrides in run_acquisition_from_yaml."""

    @pytest.fixture
    def yaml_file(self, tmp_path):
        """Create a temporary YAML file for testing."""
        yaml_path = tmp_path / "test_acquisition.yaml"
        yaml_path.write_text(SIMPLE_WELLPLATE_YAML)
        return str(yaml_path)

    @pytest.fixture
    def mock_server(self):
        """Create a mock MicroscopeControlServer."""
        server = create_mock_server(channels=["BF LED matrix full"])
        server.scan_coordinates.region_fov_coordinates = {"B6": [(0, 0)]}
        return server

    def test_experiment_id_override(self, mock_server, yaml_file):
        """Test that experiment_id parameter overrides auto-generated ID."""
        custom_id = "my_custom_experiment_123"
        result = mock_server._cmd_run_acquisition_from_yaml(yaml_path=yaml_file, experiment_id=custom_id)

        assert result["started"] is True
        mock_server.multipoint_controller.start_new_experiment.assert_called_with(custom_id)

    def test_base_path_override(self, mock_server, yaml_file):
        """Test that base_path parameter overrides default path."""
        custom_path = "/custom/save/path"
        result = mock_server._cmd_run_acquisition_from_yaml(yaml_path=yaml_file, base_path=custom_path)

        assert result["started"] is True
        mock_server.multipoint_controller.set_base_path.assert_called_with(custom_path)
        assert custom_path in result["save_dir"]

    def test_piezo_setting_applied(self, mock_server, yaml_file):
        """Test that use_piezo setting from YAML is applied to controller."""
        mock_server.multipoint_controller.use_piezo = False  # Initial value

        mock_server._cmd_run_acquisition_from_yaml(yaml_path=yaml_file)

        # Verify piezo was set to True (from YAML) through the setter
        mock_server.multipoint_controller.set_use_piezo.assert_called_with(True)


class TestGuiInvocation:
    """The server thread calls into the GUI with a real QMetaObject.invokeMethod."""

    @staticmethod
    def _call_from_server_thread(qtbot, call):
        # BlockingQueuedConnection needs a caller off the widget's thread, and that thread's event loop running
        thread = threading.Thread(target=call, daemon=True)
        thread.start()
        qtbot.waitUntil(lambda: not thread.is_alive(), timeout=5000)

    def test_successful_calls_log_no_failure(self, qtbot):
        calls = []

        class Widget(QObject):
            @Slot(str)
            def load_acquisition_yaml_slot(self, path):
                calls.append(("load", path))

            @Slot(bool, int, float)
            def set_acquisition_running_state(self, is_running, nz, delta_z_um):
                calls.append(("state", is_running, nz, delta_z_um))

        widget = Widget()
        server = create_mock_server()
        server.gui = SimpleNamespace(wellplateMultiPointWidget=widget)
        yaml_data = SimpleNamespace(widget_type="wellplate", nz=3, delta_z_um=1.5)

        def call():
            server._update_gui_from_yaml(yaml_data, "acquisition.yaml")
            server._set_gui_acquisition_state(yaml_data, is_running=True)

        self._call_from_server_thread(qtbot, call)

        assert calls == [("load", "acquisition.yaml"), ("state", True, 3, 1.5)]
        server._log.warning.assert_not_called()
        server._log.error.assert_not_called()

    def test_calls_that_cannot_be_made_are_logged(self, qtbot):
        calls = []

        class NotASlot(QObject):
            # Methods without @Slot: hasattr finds them, but Qt's meta-object system does not know them
            def load_acquisition_yaml_slot(self, path):
                calls.append("load")

            def set_acquisition_running_state(self, is_running, nz, delta_z_um):
                calls.append("state")

        widget = NotASlot()
        server = create_mock_server()
        server.gui = SimpleNamespace(wellplateMultiPointWidget=widget)
        yaml_data = SimpleNamespace(widget_type="wellplate", nz=3, delta_z_um=1.5)

        def call():
            server._update_gui_from_yaml(yaml_data, "acquisition.yaml")
            server._set_gui_acquisition_state(yaml_data, is_running=True)

        self._call_from_server_thread(qtbot, call)

        assert calls == []
        load_error, state_error = [c.args[0] for c in server._log.error.call_args_list]
        assert "Could not run the acquisition YAML load on NotASlot" in load_error
        assert "Failed to update GUI acquisition state on NotASlot" in state_error


class TestHelperMethods:
    """Tests for helper methods extracted from run_acquisition_from_yaml."""

    @pytest.fixture
    def mock_server(self):
        """Create a mock MicroscopeControlServer."""
        return create_mock_server(channels=["Channel1", "Channel2"])

    def test_validate_channels_success(self, mock_server):
        """Test _validate_channels returns available channels when all requested exist."""
        result = mock_server._validate_channels(["Channel1", "Channel2"], "20x")
        assert result == ["Channel1", "Channel2"]

    def test_validate_channels_invalid(self, mock_server):
        """Test _validate_channels raises ValueError for invalid channels."""
        with pytest.raises(ValueError, match="Invalid channels"):
            mock_server._validate_channels(["Channel1", "NonexistentChannel"], "20x")

    def test_update_gui_from_yaml_no_gui(self, mock_server):
        """Test _update_gui_from_yaml handles missing GUI gracefully."""
        yaml_data = MagicMock()
        yaml_data.widget_type = "wellplate"

        # Should not raise, just return early
        mock_server._update_gui_from_yaml(yaml_data, "/path/to/yaml")

    def test_apply_acquisition_settings_drives_every_setter(self, mock_server):
        from control.acquisition_yaml_loader import AcquisitionYAMLData
        from control.core.acquisition_settings import apply_acquisition_settings

        data = AcquisitionYAMLData(
            widget_type="wellplate",
            nz=5,
            delta_z_um=10.0,
            nt=3,
            delta_t_s=60.0,
            contrast_af=True,
            laser_af=False,
            use_piezo=True,
            channel_names=["Channel1"],
            wellplate_regions=[{"name": "A1", "center_mm": [1.0, 2.0, 3.0]}],
        )
        channel = MagicMock()
        channel.name = "Channel1"
        mock_server.multipoint_controller.selected_configurations = [channel]

        apply_acquisition_settings(
            mock_server.multipoint_controller, mock_server.scan_coordinates, mock_server.microscope, data
        )

        mpc = mock_server.multipoint_controller
        mpc.set_NZ.assert_called_with(5)
        mpc.set_deltaZ.assert_called_with(10.0)
        mpc.set_Nt.assert_called_with(3)
        mpc.set_deltat.assert_called_with(60.0)
        mpc.set_af_flag.assert_called_with(True)
        mpc.set_reflection_af_flag.assert_called_with(False)
        mpc.set_use_piezo.assert_called_with(True)
        mpc.set_focus_map.assert_called_with(None)
        mpc.set_region_laser_af_offsets.assert_called_with({})
        mpc.set_widget_type.assert_called_with("wellplate")
        mpc.set_selected_configurations.assert_called_with(["Channel1"])
        mock_server.scan_coordinates.clear_regions.assert_called_once()
        assert mock_server.scan_coordinates.add_region.called


def test_cmd_home_passes_the_confirmation():
    server = create_mock_server()
    server.microscope.home_xyz = MagicMock()
    server._cmd_home(objective_lowered=True)
    server.microscope.home_xyz.assert_called_once_with(objective_lowered=True)


def test_cmd_home_left_out_is_not_a_confirmation():
    server = create_mock_server()
    server.microscope.home_xyz = MagicMock()
    server._cmd_home()
    server.microscope.home_xyz.assert_called_once_with(objective_lowered=False)


# Only a JSON true confirms: a truthy string or number does not.
@pytest.mark.parametrize(
    "params", [{}, {"objective_lowered": False}, {"objective_lowered": "false"}, {"objective_lowered": 1}]
)
def test_unconfirmed_tcp_home_sends_no_motion(monkeypatch, params):
    import control._def
    import control.microscope
    from tests.control.test_startup_homing import _spy_commands

    monkeypatch.setattr(control._def, "IS_PIEZO_ONLY", True)
    scope = control.microscope.Microscope.build_from_global_config(True, skip_init=True)
    server = create_mock_server()
    server.microscope = scope
    server._commands = {"home": server._cmd_home}
    sent = _spy_commands(scope.low_level_drivers.microcontroller)
    response = server._execute("home", params)
    assert response["success"] is False and "objective_lowered=true" in response["error"]
    assert response["error"].startswith("Home XYZ refused:")  # not Home stage's name
    assert sent == []
    scope.close()


def test_a_blocked_tcp_home_returns_the_reason_moves_nothing_and_takes_no_claim():
    import control.microscope
    from tests.control.test_startup_homing import _spy_commands

    scope = control.microscope.Microscope.build_from_global_config(True, skip_init=True)
    scope.set_stage_homing_blocker(lambda: "an acquisition is running")
    server = create_mock_server()
    server.microscope = scope
    server._commands = {"home": server._cmd_home}
    events = []
    scope.add_stage_homing_listener(events.append)
    sent = _spy_commands(scope.low_level_drivers.microcontroller)
    response = server._execute("home", {"objective_lowered": True})
    assert response == {"success": False, "error": "Home XYZ refused: an acquisition is running"}
    assert sent == [] and events == [] and not scope.stage_homing_in_progress
    scope.close()


def test_server_refuses_all_but_reads_while_homing():
    server = create_mock_server()
    server.microscope.stage_homing_in_progress = True
    server._commands = {
        name: MagicMock(return_value={})
        for name in ("move_relative", "autofocus", "start_live", "turn_on_illumination", "home", "get_position", "ping")
    }
    for name in ("move_relative", "autofocus", "start_live", "turn_on_illumination", "home"):
        assert server._execute(name, {"dz_mm": 0.1} if name == "move_relative" else {}) == {
            "success": False,
            "error": "the stage is homing",
        }
        server._commands[name].assert_not_called()
    assert server._execute("get_position", {})["success"] and server._execute("ping", {})["success"]


def test_relative_z_goes_through_the_microscope():
    server = create_mock_server()
    server._cmd_move_relative(dx_mm=0, dy_mm=0, dz_mm=0.1, blocking=True)
    server.microscope.move_z.assert_called_once_with(0.1, blocking=True)
    server.microscope.stage.move_z.assert_not_called()


def test_an_optional_parameter_gets_the_schema_type_of_what_it_holds():
    from typing import Any, Dict, List, Optional

    from pydantic import Field

    from control.microscope_control_server import schema_method

    @schema_method
    def _cmd_toy(
        self,
        number: Optional[float] = Field(None, description="n", ge=0),
        whole: Optional[int] = Field(None, description="w"),
        flag: Optional[bool] = Field(None, description="f"),
        text: Optional[str] = Field(None, description="t"),
        numbers: Optional[List[float]] = Field(None, description="l"),
        newer: float | None = Field(None, description="the other way to write Optional[float]"),
    ) -> Dict[str, Any]:
        """Toy."""

    parameters = _cmd_toy._schema["parameters"]

    assert {name: info["type"] for name, info in parameters.items()} == {
        "number": "number",
        "whole": "integer",
        "flag": "boolean",
        "text": "string",
        "numbers": "array",
        "newer": "number",
    }
    assert parameters["numbers"]["items"] == {"type": "number"}
    assert parameters["number"]["minimum"] == 0
    assert _cmd_toy._schema["required"] == []


def test_agents_are_told_that_coordinates_are_numbers_and_switches_are_booleans():
    # The MCP bridge copies these types into each tool's input schema.
    from control.microscope_control_server import MicroscopeControlServer

    schemas = MicroscopeControlServer(MagicMock())._cmd_get_schemas()["schemas"]

    def types(command):
        return {name: info["type"] for name, info in schemas[command]["parameters"].items()}

    # Every parameter by name: one that drops out of the schema is a control the agent loses.
    assert types("move_to") == {"x_mm": "number", "y_mm": "number", "z_mm": "number", "blocking": "boolean"}
    assert types("set_view_settings") == {
        "save_downsampled_overview": "boolean",
        "save_downsampled_well_images": "boolean",
        "display_mosaic_view": "boolean",
    }


def _server_with_a_real_shaped_controller():
    """A server whose controller and worker stand-ins have only what the real classes have."""
    from unittest.mock import create_autospec

    from control.core.multi_point_controller import MultiPointController
    from control.core.multi_point_worker import MultiPointWorker

    server = create_mock_server()
    controller = create_autospec(MultiPointController, instance=True)
    controller.multiPointWorker = create_autospec(MultiPointWorker, instance=True)
    controller.experiment_ID = "plate_7"
    controller.base_path = "/data"
    server.multipoint_controller = controller
    return server, controller


def test_acquisition_status_reports_progress_while_a_run_is_in_progress():
    server, controller = _server_with_a_real_shaped_controller()
    progress = {
        "current_timepoint": 2,
        "total_timepoints": 5,
        "fovs_done": 30,
        "total_fovs": 96,
        "images_acquired": 252,
    }
    controller.acquisition_in_progress.return_value = True
    controller.acquisition_progress.return_value = progress

    assert server._cmd_get_acquisition_status() == {
        "in_progress": True,
        "status": "running",
        **progress,
        "experiment_id": "plate_7",
        "base_path": "/data",
    }


def test_acquisition_status_has_no_progress_when_nothing_runs():
    server, controller = _server_with_a_real_shaped_controller()
    controller.acquisition_in_progress.return_value = False
    controller.acquisition_progress.return_value = None

    assert server._cmd_get_acquisition_status() == {
        "in_progress": False,
        "status": "idle",
        "experiment_id": "plate_7",
        "base_path": "/data",
    }


def test_acquisition_status_is_never_idle_together_with_progress():
    # A run that starts between the command's two questions: not in progress at the first, progress at the second.
    server, controller = _server_with_a_real_shaped_controller()
    progress = {"current_timepoint": 1, "total_timepoints": 1, "fovs_done": 0, "total_fovs": 4, "images_acquired": 0}
    controller.acquisition_in_progress.return_value = False
    controller.acquisition_progress.return_value = progress

    result = server._cmd_get_acquisition_status()

    assert (result["in_progress"], result["status"]) == (True, "running")
    assert {key: result[key] for key in progress} == progress


class _TabThatFollowsTheStage(QObject):
    """The wellplate tab's part in a start from outside the window: the slot that holds it, and the two slots the
    file command calls. Each call is recorded with whether it ran on the tab's own thread."""

    def __init__(self, events):
        super().__init__()
        self.events = events

    def _on_own_thread(self) -> bool:
        return QThread.currentThread() is self.thread()

    @Slot(bool)
    def hold_scan_regions_for_a_start(self, held):
        self.events.append(("tab held", held, self._on_own_thread()))

    @Slot(str)
    def load_acquisition_yaml_slot(self, path):
        self.events.append("tab loaded the file")

    @Slot(bool, int, float)
    def set_acquisition_running_state(self, is_running, nz, delta_z_um):
        self.events.append(("tab told running", is_running))


class TestARunKeepsItsRegions:
    """The window's wellplate tab follows the stage: when the stage comes to rest and no run is in progress it
    replaces the shared regions with its own one field at that place, and a run is in progress only once its thread
    is alive. Both run commands build their regions in the shared object and then start. In the simulated window a
    run sent right after a move was imaged as the tab's one field (1 of 15), and the command answered "started"."""

    CHANNEL = "BF LED matrix full"

    def _server_in_a_window(self, events, run_starts=True):
        server = create_mock_server()
        server.microscope.live_controller.get_channels.return_value = [create_mock_channel(self.CHANNEL)]
        server.gui = SimpleNamespace(wellplateMultiPointWidget=_TabThatFollowsTheStage(events))
        server.scan_coordinates.clear_regions.side_effect = lambda: events.append("regions cleared")

        def run_acquisition():
            events.append("run asked to start")
            return run_starts

        server.multipoint_controller.run_acquisition.side_effect = run_acquisition
        return server

    def _command(self, server, which, tmp_path, **changes):
        if which == "wells":
            arguments = dict(wells="A1", channels=[self.CHANNEL], nx=1, ny=1, base_path=str(tmp_path))
            return lambda: server._cmd_run_acquisition(**{**arguments, **changes})
        yaml_path = tmp_path / "acquisition.yaml"
        yaml_path.write_text(SAMPLE_WELLPLATE_YAML)
        arguments = dict(yaml_path=str(yaml_path), base_path=str(tmp_path))
        return lambda: server._cmd_run_acquisition_from_yaml(**{**arguments, **changes})

    @staticmethod
    def _from_the_servers_thread(qtbot, call):
        """As a client's command arrives: on a thread without a Qt event loop. Returns what the call returned, or
        the exception it raised."""
        outcome = []

        def run():
            try:
                outcome.append(call())
            except Exception as e:
                outcome.append(e)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        qtbot.waitUntil(lambda: not thread.is_alive(), timeout=10000)
        return outcome[0]

    @pytest.mark.parametrize("which", ["wells", "file"])
    def test_the_tab_is_held_from_before_the_regions_change_until_the_run_was_asked_to_start(
        self, qtbot, tmp_path, which
    ):
        events = []
        server = self._server_in_a_window(events)

        answer = self._from_the_servers_thread(qtbot, self._command(server, which, tmp_path))

        assert isinstance(answer, dict) and answer["started"] is True, answer
        # each call into the tab was made on the tab's thread and waited for: it has its place in the order
        held, let_go = events.index(("tab held", True, True)), events.index(("tab held", False, True))
        assert held < events.index("regions cleared") < events.index("run asked to start") < let_go
        assert events.count(("tab held", True, True)) == events.count(("tab held", False, True)) == 1

    @pytest.mark.parametrize(
        "first, second", [("wells", "wells"), ("file", "file"), ("wells", "file"), ("file", "wells")]
    )
    def test_a_run_command_that_arrives_while_another_is_being_started_is_refused(self, qtbot, tmp_path, first, second):
        """Each client has a thread of its own. Two run commands that arrive together both pass the "already
        running" check (neither has started yet); both then cleared and filled the same regions, and the run that
        started could image a mix of the two. The second is refused at once, not kept waiting: a command that
        waits can start its run after its client has given up, and holds one of the server's few connections."""
        events = []
        server = self._server_in_a_window(events)
        first_is_inside, go_on = threading.Event(), threading.Event()

        def clear_regions():
            events.append("regions cleared")
            if not first_is_inside.is_set():
                first_is_inside.set()
                assert go_on.wait(10)

        server.scan_coordinates.clear_regions.side_effect = clear_regions
        first_command = self._command(server, first, tmp_path)
        second_command = self._command(server, second, tmp_path)
        first_client = threading.Thread(target=first_command, daemon=True)
        first_client.start()
        try:
            qtbot.waitUntil(first_is_inside.is_set, timeout=10000)
            sent = time.monotonic()
            answer = self._from_the_servers_thread(qtbot, second_command)  # raises here if it is kept waiting
            answered_after_s = time.monotonic() - sent
            while_the_first_was_inside = list(events)
        finally:
            go_on.set()
        qtbot.waitUntil(lambda: not first_client.is_alive(), timeout=10000)

        assert isinstance(answer, RuntimeError) and "another run command" in str(answer), answer
        assert "get_acquisition_status" in str(answer)  # what the client can do: its first command may still start
        assert answered_after_s < 2.0, "the second command was kept waiting before it was refused"
        assert while_the_first_was_inside.count(("tab held", True, True)) == 1
        assert while_the_first_was_inside.count("regions cleared") == 1
        assert events.count("run asked to start") == 1  # the first one's

    @pytest.mark.parametrize("which", ["wells", "file"])
    def test_a_run_command_that_failed_does_not_keep_the_next_one_out(self, qtbot, tmp_path, which):
        events = []
        server = self._server_in_a_window(events, run_starts=False)
        command = self._command(server, which, tmp_path)
        failed, the_client_stays = [], threading.Event()

        def a_client_whose_command_fails():
            try:
                failed.append(command())
            except Exception as e:
                failed.append(e)
            # The client's thread lives on: a new thread can get a dead one's identity, and would then pass for
            # the owner of what that one still held.
            the_client_stays.wait(10)

        first_client = threading.Thread(target=a_client_whose_command_fails, daemon=True)
        first_client.start()
        try:
            qtbot.waitUntil(lambda: bool(failed), timeout=10000)
            assert isinstance(failed[0], Exception)
            server.multipoint_controller.run_acquisition.side_effect = lambda: True
            answer = self._from_the_servers_thread(qtbot, self._command(server, which, tmp_path))
        finally:
            the_client_stays.set()

        assert isinstance(answer, dict) and answer["started"] is True, answer

    @pytest.mark.parametrize("which", ["wells", "file"])
    def test_the_command_waits_until_the_tab_is_held(self, qtbot, tmp_path, which):
        """A hold that is only sent comes too late: the window's thread may be in the middle of replacing the
        regions, or get to the hold after the command has built its own."""

        class SlowTab(_TabThatFollowsTheStage):
            @Slot(bool)
            def hold_scan_regions_for_a_start(self, held):
                if held:
                    time.sleep(0.3)  # the window's thread is busy
                self.events.append(("tab held", held, self._on_own_thread()))

        events = []
        server = self._server_in_a_window(events)
        server.gui = SimpleNamespace(wellplateMultiPointWidget=SlowTab(events))

        self._from_the_servers_thread(qtbot, self._command(server, which, tmp_path))

        assert events[0] == ("tab held", True, True), events

    @pytest.mark.parametrize("which", ["wells", "file"])
    def test_the_tab_is_let_go_when_the_run_did_not_start(self, qtbot, tmp_path, which):
        events = []
        server = self._server_in_a_window(events, run_starts=False)

        answer = self._from_the_servers_thread(qtbot, self._command(server, which, tmp_path))

        assert isinstance(answer, RuntimeError)
        assert events.index("run asked to start") < events.index(("tab held", False, True))
        assert events[-1] == ("tab held", False, True)

    @pytest.mark.parametrize("which", ["wells", "file"])
    def test_the_tab_is_let_go_when_the_command_is_refused_before_it_changes_anything(self, qtbot, tmp_path, which):
        events = []
        server = self._server_in_a_window(events)
        server.multipoint_controller.acquisition_in_progress.return_value = True

        answer = self._from_the_servers_thread(qtbot, self._command(server, which, tmp_path))

        assert isinstance(answer, RuntimeError) and "already in progress" in str(answer)
        assert events == [("tab held", True, True), ("tab held", False, True)]

    @pytest.mark.parametrize("which", ["wells", "file"])
    def test_a_tab_that_cannot_be_held_means_no_run(self, qtbot, tmp_path, which):
        """Going on would image whatever the tab puts in the regions' place, and call that a start."""

        class TabWithoutTheSlot(QObject):
            pass

        events = []
        server = self._server_in_a_window(events)
        server.gui = SimpleNamespace(wellplateMultiPointWidget=TabWithoutTheSlot())

        answer = self._from_the_servers_thread(qtbot, self._command(server, which, tmp_path))

        assert isinstance(answer, RuntimeError) and "could not be held for this start" in str(answer), answer
        assert events == []
        server.multipoint_controller.run_acquisition.assert_not_called()

    @pytest.mark.parametrize("which", ["wells", "file"])
    def test_the_commands_keep_their_description_and_parameters(self, which):
        from control.microscope_control_server import MicroscopeControlServer

        name = {"wells": "run_acquisition", "file": "run_acquisition_from_yaml"}[which]
        schema = MicroscopeControlServer(MagicMock())._cmd_get_schemas()["schemas"][name]

        assert schema["description"].startswith("Run ")
        assert {"wells": "channels", "file": "yaml_path"}[which] in schema["required"]
