"""Keep the test suite away from real hardware.

The suite runs on rig PCs too, next to a running Squid. Two things keep it off that rig's hardware:

1. A test machine config. control._def loads the machine .ini at import; left to itself it loads whatever
   configuration*.ini sits in software/, which on a rig PC is the rig's own config (a Prior stage, lasers,
   fluidics...). ``use_test_machine_config()`` writes a hardware-free copy of the checked-in Squid+ template
   to a temp dir and points SQUID_MACHINE_CONFIG at it. It must run before anything imports control._def;
   tests/conftest.py calls it first, and control._def refuses to load under pytest without it.

2. A device guard. For the whole session, opening a serial/USB/HID device raises
   squid.hardware_guard.RealHardwareForbidden: an audit hook on device-node opens, pyserial's Serial.open,
   a non-simulated camera or NL5, and ``hid`` (hidapi), which is replaced by a stub whose ``enumerate`` and
   ``device`` refuse. The stub also keeps hidapi from loading at all: importing it starts libusb, which
   scans /dev/bus/usb. Tests that fake a transport (monkeypatching ``serial.Serial`` or ``module.hid.device``)
   are unaffected. After each test the process's open file descriptors are scanned for device nodes, which
   catches opens made inside other native libraries. A test marked ``real_hardware`` is exempt from all of
   it; none in the suite is, and none may run on CI or on a rig that is in use.
"""

import configparser
import importlib.util
import os
import shutil
import sys
import tempfile
import types
from pathlib import Path
from typing import List, Optional

SOFTWARE_DIR = Path(__file__).resolve().parents[1]
TEMPLATE_INI = SOFTWARE_DIR / "configurations" / "configuration_Squid+.ini"
ENV_VAR = "SQUID_MACHINE_CONFIG"
REAL_HARDWARE_MARKER = "real_hardware"

# [GENERAL] settings the test config forces whatever the template says. Every flag that makes the microscope
# build a device of its own is off; a test that needs one turns it on with monkeypatch, on simulated hardware.
FORCED_GENERAL = {
    "enable_memory_profiling": "False",  # its fork + threads deadlock under pytest
    "use_prior_stage": "False",
    "use_pi_focus_stage": "False",
    "use_xeryon": "False",
    "use_objective_turret": "False",
    "run_fluidics": "False",
    "enable_spinning_disk_confocal": "False",
    "use_dragonfly": "False",
    "use_ldi_serial_control": "False",
    "use_celesta_ethernet_control": "False",
    "use_andor_laser_control": "False",
    "use_vortran_laser_control": "False",
    "use_squid_laser_engine": "False",
    "laser_engine": "none",
    "use_z_lift_stage": "False",
    "enable_nl5": "False",
    "enable_cellx": "False",
    "support_scimicroscopy_led_array": "False",
}

_config_dir: Optional[str] = None


def use_test_machine_config() -> str:
    """Write the test machine config and point SQUID_MACHINE_CONFIG at it. Returns its path."""
    global _config_dir
    if _config_dir is not None:
        return os.environ[ENV_VAR]
    if "control._def" in sys.modules:
        raise RuntimeError("control._def was imported before the test machine config was set up")

    parser = configparser.ConfigParser(interpolation=None)
    if not parser.read(TEMPLATE_INI):
        raise FileNotFoundError(f"test machine config template missing: {TEMPLATE_INI}")
    for key, value in FORCED_GENERAL.items():
        parser.set("GENERAL", key, value)

    # A temp copy, not the template itself: the GUI and the filter-wheel tuner write settings back to the
    # loaded machine config.
    _config_dir = tempfile.mkdtemp(prefix="squid-test-machine-config-")
    path = os.path.join(_config_dir, "configuration_test.ini")
    with open(path, "w") as f:
        parser.write(f)
    os.environ[ENV_VAR] = path
    return path


def remove_test_machine_config() -> None:
    if _config_dir is not None:
        shutil.rmtree(_config_dir, ignore_errors=True)


_SESSION_REASON = "the test suite never opens real hardware (mark a test real_hardware to exempt it)"


def start_device_guard() -> None:
    """Forbid real hardware for the rest of the session. Must run before anything imports ``hid``."""
    import squid.hardware_guard

    squid.hardware_guard.forbid(_SESSION_REASON)
    _install_hid_stub()


def _install_hid_stub() -> None:
    """Put a stand-in for hidapi's ``hid`` module in sys.modules (see the module docstring)."""
    existing = sys.modules.get("hid")
    if getattr(existing, "_squid_test_stub", False):
        return
    if existing is not None:
        raise RuntimeError("hidapi was imported before the test device guard was set up")
    real_spec = importlib.util.find_spec("hid")  # locates hidapi without running it
    real_module = []

    def _real():
        # Only for a test marked real_hardware: load hidapi under another name, leaving the stub in place.
        import squid.hardware_guard

        squid.hardware_guard.check_real_hardware_allowed("HID device (hidapi)")
        if real_spec is None:
            raise ImportError("hidapi is not installed")
        if not real_module:
            module = importlib.util.module_from_spec(real_spec)
            real_spec.loader.exec_module(module)
            real_module.append(module)
        return real_module[0]

    stub = types.ModuleType("hid", "Test stand-in for hidapi: refuses real HID devices (tests/hardware_safety.py).")
    stub._squid_test_stub = True
    stub.enumerate = lambda *args, **kwargs: _real().enumerate(*args, **kwargs)
    stub.device = lambda *args, **kwargs: _real().device(*args, **kwargs)
    sys.modules["hid"] = stub


def open_device_fds() -> List[str]:
    """The device nodes this process holds open, as 'fd -> path' (Linux; empty where /proc is missing)."""
    import squid.hardware_guard

    fd_dir = "/proc/self/fd"
    if not os.path.isdir(fd_dir):
        return []
    found = []
    for fd in os.listdir(fd_dir):
        try:
            target = os.readlink(os.path.join(fd_dir, fd))
        except OSError:
            continue  # closed meanwhile, or the listdir's own fd
        if squid.hardware_guard.is_device_path(target):
            found.append(f"{fd} -> {target}")
    return found
