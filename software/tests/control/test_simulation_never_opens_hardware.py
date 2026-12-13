"""A simulated microscope opens no real hardware, and the test suite refuses to.

The Prior stage used to have no simulated branch: Microscope.build_from_global_config(simulated=True) from a
rig's machine .ini opened the live Prior stage's port, once from main_hcs.py --simulation and once from a
test fixture. These tests turn on every real-device flag and build a simulated microscope with every real
device class booby-trapped, and check that pytest itself refuses a real port open.
"""

import os
import subprocess
import sys
import textwrap
import types
from pathlib import Path

import pytest
import serial

import control._def
import control.celesta
import control.illumination_andor
import control.illumination_versalase
import control.laser_engine_v2
import control.laser_engine_v2_link
import control.microcontroller
import control.microscope
import control.objective_changer_2_pos_controller
import control.objective_turret_controller
import control.serial_peripherals as serial_peripherals
import control.squid_laser_engine
import squid.camera.utils
import squid.config
import squid.hardware_guard
import squid.stage.cephla
import squid.stage.pi
import squid.stage.prior
from squid.filter_wheel_controller.optospin import Optospin
from squid.filter_wheel_controller.utils import SimulatedFilterWheelController
from squid.filter_wheel_controller.zaber import ZaberFilterController
from squid.hardware_guard import RealHardwareForbidden
from tests import hardware_safety

SOFTWARE_DIR = Path(__file__).resolve().parents[2]

# A device-node path that matches the guard but does not exist: if the guard ever failed, the open would
# fail with "no such file" rather than reach a real device on the machine running the tests.
NONEXISTENT_PORT = "/dev/ttyUSB_squid_test_does_not_exist"

# Every class that talks to a real device when constructed.
REAL_DEVICE_CLASSES = [
    squid.stage.prior.PriorStage,
    squid.stage.pi.C414FocusStage,
    serial_peripherals.SerialDevice,
    serial_peripherals.XLight,
    serial_peripherals.Dragonfly,
    serial_peripherals.LDI,
    serial_peripherals.SciMicroscopyLEDArray,
    serial_peripherals.CellX,
    control.celesta.CELESTA,
    control.illumination_andor.AndorLaser,
    control.illumination_versalase.VersaLase,
    control.squid_laser_engine.SquidLaserEngine,
    control.objective_changer_2_pos_controller.ObjectiveChanger2PosController,
    control.objective_turret_controller.ObjectiveTurret4PosController,
    Optospin,
    ZaberFilterController,
]


def _booby_trap_real_devices(monkeypatch):
    for cls in REAL_DEVICE_CLASSES:
        monkeypatch.setattr(cls, "__init__", _refuse_real(cls.__name__))
    # Laser engine v2: the real engine is the one whose link opens the USB device (the simulated one gets a fake).
    monkeypatch.setattr(control.laser_engine_v2, "build_from_config", _refuse_real_fn("laser engine v2"))
    monkeypatch.setattr(control.laser_engine_v2_link.EngineLink, "open", _refuse_real_fn("laser engine v2 link"))


def _enable_every_real_device(monkeypatch, spinning_disk, objective_changer, laser_engine):
    """Set every real-device flag a rig's ini could set, as that ini would (per-component SIMULATE_* off).

    Returns whether the NL5 is part of it (its module needs pycparser, which not every environment has)."""
    try:
        import control.NL5 as nl5_module
    except ImportError:
        nl5_module = None

    d = control._def
    for name, value in {
        "USE_PRIOR_STAGE": True,
        "PRIOR_STAGE_SN": "PRIOR-SN",
        "USE_PI_FOCUS_STAGE": True,
        "PI_FOCUS_STAGE_SN": "PI-SN",
        "ENABLE_SPINNING_DISK_CONFOCAL": True,
        "USE_DRAGONFLY": spinning_disk == "dragonfly",
        "USE_XERYON": objective_changer == "xeryon",
        "USE_OBJECTIVE_TURRET": objective_changer == "turret",
        "DEFAULT_OBJECTIVE": "20x",
        "USE_LDI_SERIAL_CONTROL": True,
        "USE_CELESTA_ETHERNET_CONTROL": True,
        "USE_ANDOR_LASER_CONTROL": True,
        "USE_VORTRAN_LASER_CONTROL": True,
        "LASER_ENGINE": laser_engine,
        "LASER_ENGINE_SN": "LASER-SN",
        "ENABLE_NL5": nl5_module is not None,
        "NL5_USE_DOUT": False,
        "ENABLE_CELLX": True,
        "CELLX_SN": "CELLX-SN",
        "SUPPORT_SCIMICROSCOPY_LED_ARRAY": True,
        "SCIMICROSCOPY_LED_ARRAY_SN": "LED-SN",
        "SUPPORT_LASER_AUTOFOCUS": True,
        "RUN_FLUIDICS": False,  # the fluidics service is covered separately (needs the fluidics package)
        "SIMULATE_CAMERA": False,
        "SIMULATE_MICROCONTROLLER": False,
        "SIMULATE_SPINNING_DISK": False,
        "SIMULATE_FILTER_WHEEL": False,
        "SIMULATE_OBJECTIVE_CHANGER": False,
        "SIMULATE_LASER_AF_CAMERA": False,
        "SIMULATE_PI_FOCUS_STAGE": False,
    }.items():
        monkeypatch.setattr(d, name, value, raising=False)

    # control.microscope binds these at import time, only when the flags were on then.
    m = control.microscope
    if nl5_module is not None:
        monkeypatch.setattr(m, "NL5", nl5_module, raising=False)
        monkeypatch.setattr(nl5_module.NL5, "__init__", _refuse_real("NL5"))
    monkeypatch.setattr(
        m,
        "ObjectiveChanger2PosController",
        control.objective_changer_2_pos_controller.ObjectiveChanger2PosController,
        raising=False,
    )
    monkeypatch.setattr(
        m,
        "ObjectiveChanger2PosController_Simulation",
        control.objective_changer_2_pos_controller.ObjectiveChanger2PosController_Simulation,
        raising=False,
    )
    monkeypatch.setattr(
        m,
        "ObjectiveTurret4PosController",
        control.objective_turret_controller.ObjectiveTurret4PosController,
        raising=False,
    )
    monkeypatch.setattr(
        m,
        "ObjectiveTurret4PosControllerSimulation",
        control.objective_turret_controller.ObjectiveTurret4PosControllerSimulation,
        raising=False,
    )

    # An Optospin emission filter wheel, which talks over its own serial port.
    monkeypatch.setattr(
        squid.config,
        "get_filter_wheel_config",
        lambda: squid.config.FilterWheelConfig(
            controller_type=squid.config.FilterWheelControllerVariant.OPTOSPIN,
            indices=[1],
            controller_config=squid.config.OptospinFilterWheelConfig(
                serial_number="WHEEL-SN", speed_hz=50, delay_ms=10, ttl_trigger=False
            ),
        ),
    )
    return nl5_module is not None


def _refuse_real(name):
    def refuse(self, *args, **kwargs):
        raise AssertionError(f"a simulated microscope constructed the real {name}")

    return refuse


def _refuse_real_fn(name):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a simulated microscope built the real {name}")

    return refuse


@pytest.mark.parametrize(
    "spinning_disk, objective_changer, laser_engine",
    [("xlight", "xeryon", "v1"), ("dragonfly", "turret", "v2")],
)
def test_simulated_microscope_builds_no_real_device(monkeypatch, spinning_disk, objective_changer, laser_engine):
    with_nl5 = _enable_every_real_device(monkeypatch, spinning_disk, objective_changer, laser_engine)
    _booby_trap_real_devices(monkeypatch)

    scope = control.microscope.Microscope.build_from_global_config(True)
    try:
        assert isinstance(scope.stage, squid.stage.pi.CombinedStage)
        assert isinstance(scope.stage._xy, squid.stage.cephla.CephlaStage)  # stands in for the Prior
        assert isinstance(scope.stage._z._c414, squid.stage.pi._SimulatedC414)
        assert scope.low_level_drivers.microcontroller.is_simulated
        assert isinstance(scope.camera, squid.camera.utils.SimulatedCamera)
        assert isinstance(scope.addons.camera_focus, squid.camera.utils.SimulatedCamera)
        assert isinstance(scope.addons.emission_filter_wheel, SimulatedFilterWheelController)
        engine = scope.addons.squid_laser_engine
        if laser_engine == "v1":
            assert isinstance(engine, control.squid_laser_engine.SquidLaserEngine_Simulation)
            # the LDI, CELESTA, Andor laser and VersaLase are left out: the controller DAC drives the channels
            assert scope.illumination_controller.light_source is None
        else:
            assert getattr(engine, "simulated", False) and engine.serial_number == "SIMULATED"
            assert scope.illumination_controller.light_source is engine.light_source
        assert isinstance(scope.addons.cellx, serial_peripherals.CellX_Simulation)
        assert isinstance(scope.addons.sci_microscopy_led_array, serial_peripherals.SciMicroscopyLEDArray_Simulation)
        if with_nl5:
            assert isinstance(scope.addons.nl5, control.microscope.NL5.NL5_Simulation)
        if spinning_disk == "dragonfly":
            assert isinstance(scope.addons.dragonfly, serial_peripherals.Dragonfly_Simulation)
        else:
            assert isinstance(scope.addons.xlight, serial_peripherals.XLight_Simulation)
        expected_changer = {
            "xeryon": control.objective_changer_2_pos_controller.ObjectiveChanger2PosController_Simulation,
            "turret": control.objective_turret_controller.ObjectiveTurret4PosControllerSimulation,
        }[objective_changer]
        assert isinstance(scope.addons.objective_changer, expected_changer)
        assert hardware_safety.open_device_fds() == []
    finally:
        scope.close()


def test_simulated_prior_microscope_keeps_positions_and_limits(monkeypatch):
    monkeypatch.setattr(control._def, "USE_PRIOR_STAGE", True)
    monkeypatch.setattr(control._def, "PRIOR_STAGE_SN", "PRIOR-SN")
    monkeypatch.setattr(control._def, "USE_PI_FOCUS_STAGE", False)
    _booby_trap_real_devices(monkeypatch)

    scope = control.microscope.Microscope.build_from_global_config(True)
    try:
        config = scope.stage.get_config()
        scope.stage.move_x_to(config.X_AXIS.MAX_POSITION / 2)
        scope.stage.move_y_to(config.Y_AXIS.MAX_POSITION / 3)
        pos = scope.stage.get_pos()
        assert pos.x_mm == pytest.approx(config.X_AXIS.MAX_POSITION / 2, abs=0.01)
        assert pos.y_mm == pytest.approx(config.Y_AXIS.MAX_POSITION / 3, abs=0.01)
        # The travel limits are the ones the machine config gives the Prior.
        machine = squid.config.get_stage_config()
        for axis in ("X_AXIS", "Y_AXIS"):
            assert getattr(config, axis).MIN_POSITION == getattr(machine, axis).MIN_POSITION
            assert getattr(config, axis).MAX_POSITION == getattr(machine, axis).MAX_POSITION
    finally:
        scope.close()


def test_run_fluidics_is_simulated_in_a_simulated_microscope(monkeypatch):
    pytest.importorskip("fluidics")
    from control.fluidics_system import FluidicsService

    monkeypatch.setattr(control._def, "RUN_FLUIDICS", True)
    monkeypatch.setattr(control._def, "SIMULATE_FLUIDICS", False)  # a rig's setting
    monkeypatch.setattr(control.microscope, "FluidicsService", FluidicsService, raising=False)
    scope = control.microscope.Microscope.build_from_global_config(True)
    try:
        assert scope.addons.fluidics.simulated is True
    finally:
        scope.close()


def test_simulated_build_forbids_device_opens_even_outside_the_test_guard(monkeypatch):
    """The build's own guard holds in production too, where no pytest session guard is active."""

    def stage_that_opens_a_port(*args, **kwargs):
        os.open(NONEXISTENT_PORT, os.O_RDWR)

    monkeypatch.setattr(control.microscope, "CephlaStage", stage_that_opens_a_port)
    with squid.hardware_guard.permit_real_hardware():
        assert squid.hardware_guard.real_hardware_forbidden() is None
        with pytest.raises(RealHardwareForbidden, match="simulated microscope"):
            control.microscope.Microscope.build_from_global_config(True)
        assert squid.hardware_guard.real_hardware_forbidden() is None  # scoped to the build


# --- the pytest guard ----------------------------------------------------------------------------------------


def test_pytest_refuses_a_serial_port_open():
    with pytest.raises(RealHardwareForbidden):
        serial.Serial(NONEXISTENT_PORT, baudrate=115200)


def test_pytest_refuses_a_raw_device_open(tmp_path):
    with pytest.raises(RealHardwareForbidden):
        os.open(NONEXISTENT_PORT, os.O_RDWR)
    with pytest.raises(RealHardwareForbidden):
        open("/dev/bus/usb/001/squid_test_does_not_exist", "rb")
    # Through a symlink, the way /dev/serial/by-id/ names ports.
    link = tmp_path / "stage_port"
    link.symlink_to(NONEXISTENT_PORT)
    with pytest.raises(RealHardwareForbidden):
        os.open(str(link), os.O_RDWR)


def test_pytest_refuses_real_device_classes(monkeypatch):
    # The guard sits at the transport: device classes reach it when they open their port. The port they find is
    # a non-existent one, so a guard failure could not reach a device either.
    import serial.tools.list_ports

    fake_port = types.SimpleNamespace(
        device=NONEXISTENT_PORT, serial_number="FAKE-SN", description="", manufacturer="Teensyduino"
    )
    monkeypatch.setattr(serial.tools.list_ports, "comports", lambda: [fake_port])
    with pytest.raises(RealHardwareForbidden):
        squid.stage.prior.PriorStage(sn="FAKE-SN")
    with pytest.raises(RealHardwareForbidden):
        control.microcontroller.get_microcontroller_serial_device(sn="FAKE-SN")
    # Should the guard ever fail, the camera drivers fail to import instead of reaching a camera.
    for module in ["control.camera", "control.camera_toupcam", "control.camera_hamamatsu", "control.camera_tucsen"]:
        monkeypatch.setitem(sys.modules, module, None)
    with pytest.raises(RealHardwareForbidden):
        squid.camera.utils.get_camera(squid.config.get_camera_config(), simulated=False)


def test_pytest_refuses_hid_devices():
    import hid

    assert getattr(hid, "_squid_test_stub", False)  # hidapi itself (and libusb) is never loaded
    with pytest.raises(RealHardwareForbidden):
        hid.enumerate(0x1BDB, 0x0300)
    with pytest.raises(RealHardwareForbidden):
        hid.device()
    with pytest.raises(RealHardwareForbidden):
        control.illumination_andor.AndorLaser().initialize()


def test_ordinary_files_and_terminals_are_not_devices(tmp_path):
    assert not squid.hardware_guard.is_device_path(str(tmp_path / "x.txt"))
    assert not squid.hardware_guard.is_device_path("/dev/null")
    assert not squid.hardware_guard.is_device_path("/dev/tty")
    assert not squid.hardware_guard.is_device_path("/dev/pts/3")
    assert not squid.hardware_guard.is_device_path(3)
    for device in ["/dev/ttyUSB2", "/dev/ttyACM0", "/dev/ttyS0", "/dev/serial/by-id/usb-Prior", "/dev/hidraw1"]:
        assert squid.hardware_guard.is_device_path(device), device
    with open(tmp_path / "x.txt", "w") as f:  # the guard leaves ordinary files alone
        f.write("ok")


# --- the test machine config ---------------------------------------------------------------------------------


def test_suite_loads_the_test_machine_config():
    path = os.environ[hardware_safety.ENV_VAR]
    assert control._def.CACHED_CONFIG_FILE_PATH == path
    assert Path(path).parent != SOFTWARE_DIR
    for key, value in hardware_safety.FORCED_GENERAL.items():
        name = key.upper()
        if hasattr(control._def, name) and value == "False":
            assert getattr(control._def, name) is False, name


_RIG_INI = """\
[GENERAL]
use_prior_stage = True
prior_stage_sn = "RIG-PRIOR"
"""


def _import_def_in(cwd, env_overrides):
    """Import control._def in a fresh interpreter whose cwd holds a rig-like machine .ini."""
    (cwd / "configuration_rig.ini").write_text(_RIG_INI)
    (cwd / "cache").mkdir()
    (cwd / "objective_and_sample_formats").symlink_to(SOFTWARE_DIR / "objective_and_sample_formats")
    env = {k: v for k, v in os.environ.items() if k != hardware_safety.ENV_VAR}
    env.update(env_overrides)
    env["PYTHONPATH"] = os.pathsep.join([str(SOFTWARE_DIR), env.get("PYTHONPATH", "")])
    code = textwrap.dedent(
        """\
        import sys
        import pytest  # as under a pytest run
        import control._def as d
        print("USE_PRIOR_STAGE", d.USE_PRIOR_STAGE)
        print("CONFIG", d.CACHED_CONFIG_FILE_PATH)
        """
    )
    return subprocess.run([sys.executable, "-c", code], cwd=cwd, env=env, capture_output=True, text=True, timeout=120)


def test_def_refuses_the_machine_ini_in_cwd_under_pytest(tmp_path):
    result = _import_def_in(tmp_path, {})
    assert result.returncode != 0
    assert "SQUID_MACHINE_CONFIG" in result.stderr
    assert not (tmp_path / "cache" / "config_file_path.txt").exists()


def test_def_loads_squid_machine_config_and_ignores_the_ini_in_cwd(tmp_path):
    test_ini = os.environ[hardware_safety.ENV_VAR]
    result = _import_def_in(tmp_path, {hardware_safety.ENV_VAR: test_ini})
    assert result.returncode == 0, result.stderr
    assert "USE_PRIOR_STAGE False" in result.stdout
    assert f"CONFIG {test_ini}" in result.stdout
    assert not (tmp_path / "cache" / "config_file_path.txt").exists()
