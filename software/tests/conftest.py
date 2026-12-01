"""
Suite-wide pytest fixtures.

Ensures hardware-simulation objects created during a test (Microscope,
MultiPointController, Microcontroller) are closed at test teardown. Leaked
instances keep daemon threads (camera streaming, laser-engine tick, slack
notifier) and JobRunner child processes alive; those have caused CI segfaults
both mid-suite (a leftover thread touching a destroyed Qt object) and at
interpreter shutdown (daemon threads frozen inside C code during
finalization).
"""

import collections
import logging
import os
import shutil
import sys
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

# Must run before any control.* import (which pulls in control._def, which reads this path at
# import time): a real machine_configs/objectives.yaml on a dev/bench machine would otherwise
# change OBJECTIVES for the whole in-process suite, or sys.exit(1) the collection itself.
import control.objectives_config as _objectives_config

_objectives_config.OBJECTIVES_YAML_PATH = Path(tempfile.gettempdir()) / "squid-tests-no-objectives.yaml"

import control.microcontroller
import control.microscope
from control.core.multi_point_controller import MultiPointController

from tests.control.test_stubs import cleanup_stub_acquisition_dirs
from tests.sharding import files_for_shard, parse_shard

logger = logging.getLogger(__name__)

# Junk dir for watchdog breadcrumbs written by leaked acquisitions while
# cleanup_leaked_hardware closes them; nothing reads it. A plain string, not
# pytest's tmp_path — tmp_path would cost a mkdir per test suite-wide, and the
# breadcrumb writer creates parent dirs itself.
_CLEANUP_STATE_DIR = os.path.join(tempfile.gettempdir(), f"squid-test-watchdog-cleanup-{os.getpid()}")


def pytest_report_header(config):
    shard = os.environ.get("SQUID_TEST_SHARD")
    return f"SQUID_TEST_SHARD={shard}: running this shard's test files only" if shard else None


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items):
    """With SQUID_TEST_SHARD=k/n (CI), keep only shard k's test files; the rest are deselected."""
    spec = os.environ.get("SQUID_TEST_SHARD")
    if not spec:
        return
    try:
        index, total = parse_shard(spec)
    except ValueError as e:
        raise pytest.UsageError(str(e))
    tests_per_file = collections.Counter(item.nodeid.split("::")[0] for item in items)
    keep = files_for_shard(tests_per_file, tests_per_file, index, total)
    deselected = [item for item in items if item.nodeid.split("::")[0] not in keep]
    if deselected:
        config.hook.pytest_deselected(items=deselected)
        items[:] = [item for item in items if item.nodeid.split("::")[0] in keep]
    _probe_apply_variant(config, items)


# ---------------------------------------------------------------------------------------------------------------
# PROBE. This branch only, never for master. Shard 3/3 of this tree ends in a segmentation fault on Ubuntu 24.04:
# the first processEvents() of pytest-qt's teardown, at a test of tests/control/test_image_display_window.py.
# SQUID_PROBE picks a variant of that shard: leave out some of the files that run before that one, or write a
# log of what each test leaves behind. The files are still collected, so the shards are dealt out as before.
_PROBE_VICTIM = "tests/control/test_image_display_window.py"
_PROBE_BEFORE = [
    "tests/acquisition_watchdog/test_alerts.py",
    "tests/acquisition_watchdog/test_config.py",
    "tests/acquisition_watchdog/test_monitor.py",
    "tests/control/core/config/test_repository.py",
    "tests/control/core/test_coordinate_provenance.py",
    "tests/control/core/test_memory_profiler.py",
    "tests/control/core/test_plate_geometry_oracle.py",
    "tests/control/core/test_plate_transform.py",
    "tests/control/core/test_zarr_writer.py",
    "tests/control/models/test_fluidics_run.py",
    "tests/control/models/test_sample_format_config.py",
    "tests/control/test_MultiPointWorker.py",
    "tests/control/test_MultiPointWorker_offsets.py",
    "tests/control/test_MultiPointWorker_piezo_z_range.py",
    "tests/control/test_acquisition_duty_cycle.py",
    "tests/control/test_alignment.py",
    "tests/control/test_apply_channel_offset_checkbox.py",
    "tests/control/test_camera_andor.py",
    "tests/control/test_camera_hamamatsu_error_string.py",
    "tests/control/test_camera_hamamatsu_exposure_trigger_lock.py",
    "tests/control/test_camera_toupcam_global_reset.py",
    "tests/control/test_camera_toupcam_pixel_format.py",
    "tests/control/test_channel_sequence.py",
    "tests/control/test_custom_plate_image_lookup.py",
    "tests/control/test_def.py",
    "tests/control/test_dragonfly.py",
    "tests/control/test_filter_controller_widget.py",
    "tests/control/test_filter_wheel_stack_review.py",
    "tests/control/test_firmware_protocol.py",
    "tests/control/test_gui_config_editors.py",
    "tests/control/test_holder_alignment_dialog.py",
    "tests/control/test_illumination_andor.py",
]
_PROBE_VARIANTS = {
    "plain": {},  # the shard as it is: expected to crash
    "log": {"log": True},  # the shard as it is, with the log
    "alone": {"drop": _PROBE_BEFORE},
    "q1": {"drop": _PROBE_BEFORE[0:8]},
    "q2": {"drop": _PROBE_BEFORE[8:16]},
    "q3": {"drop": _PROBE_BEFORE[16:24]},
    "q4": {"drop": _PROBE_BEFORE[24:32]},
    # The three that the passing shard of the pull request stacked on this one does not run before that file.
    "drop3": {
        "drop": [
            "tests/control/test_camera_toupcam_global_reset.py",
            "tests/control/test_filter_controller_widget.py",
            "tests/control/test_firmware_protocol.py",
        ]
    },
    "last3": {"drop": _PROBE_BEFORE[:-3]},
}
_probe_log = None
_probe_widgets_before: dict = {}
_probe_threads_before: set = set()


def _probe_apply_variant(config, items):
    global _probe_log
    name = os.environ.get("SQUID_PROBE", "plain")
    variant = _PROBE_VARIANTS[name]
    files = list(dict.fromkeys(item.nodeid.split("::")[0] for item in items))
    if files[: len(_PROBE_BEFORE) + 1] != _PROBE_BEFORE + [_PROBE_VICTIM] and not os.environ.get(
        "SQUID_PROBE_ANY_LAYOUT"
    ):
        # Not the layout that crashes: a result from it would say nothing.
        raise pytest.UsageError(f"probe: unexpected shard layout, first files are {files[:34]}")
    dropped = set(variant.get("drop", ()))
    if dropped:
        dropped |= set(files[files.index(_PROBE_VICTIM) + 1 :])  # nothing after that file: a clean run ends early
        gone = [item for item in items if item.nodeid.split("::")[0] in dropped]
        config.hook.pytest_deselected(items=gone)
        items[:] = [item for item in items if item.nodeid.split("::")[0] not in dropped]
    if variant.get("log") and os.environ.get("SQUID_PROBE_LOG"):
        _probe_log = open(os.environ["SQUID_PROBE_LOG"], "w", encoding="utf-8")
    print(f"SQUID_PROBE={name}: {len(dropped)} files left out, {len(items)} tests run")


def _probe(line):
    _probe_log.write(line + "\n")
    _probe_log.flush()
    os.fsync(_probe_log.fileno())  # the process may die at the next line


def _probe_widgets() -> dict:
    """C++ address -> description, of every top-level widget alive. Qt is not imported here if no test has."""
    widgets_module = sys.modules.get("PyQt6.QtWidgets")
    app = widgets_module.QApplication.instance() if widgets_module is not None else None
    if app is None:
        return {}
    from PyQt6 import sip

    found = {}
    for widget in app.topLevelWidgets():
        try:
            found[sip.unwrapinstance(widget)] = (
                f"{type(widget).__name__}(name={widget.objectName()!r}, visible={widget.isVisible()})"
            )
        except RuntimeError as error:
            found[id(widget)] = f"<{type(widget).__name__}: {error}>"
    return found


def _probe_threads() -> set:
    return {f"{thread.name}#{thread.ident}" for thread in threading.enumerate()}


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_setup(item):
    global _probe_widgets_before, _probe_threads_before
    if _probe_log is not None:
        _probe_widgets_before, _probe_threads_before = _probe_widgets(), _probe_threads()
        _probe(f"SETUP    {item.nodeid}")
    yield


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_teardown(item):
    # tryfirst: this runs before pytest-qt's teardown, whose first processEvents() is where the process dies.
    if _probe_log is None:
        yield
        return
    widgets = _probe_widgets()
    _probe(f"TEARDOWN {item.nodeid} | top-level widgets alive: {len(widgets)}")
    yield
    widgets, threads = _probe_widgets(), _probe_threads()
    left = collections.Counter(
        text.split("(")[0] for address, text in widgets.items() if address not in _probe_widgets_before
    )
    started = sorted(threads - _probe_threads_before)
    if left:
        _probe(f"  LEFT WIDGETS by {item.nodeid}: {dict(sorted(left.items()))}")
    if started:
        _probe(f"  LEFT THREADS by {item.nodeid}: {started}")
    _probe(f"DONE     {item.nodeid} | widgets {len(widgets)} | threads {len(threads)}")


def pytest_sessionfinish(session, exitstatus):
    session.config._squid_exitstatus = int(exitstatus)
    # Nothing reads the watchdog cleanup breadcrumbs after the session.
    shutil.rmtree(_CLEANUP_STATE_DIR, ignore_errors=True)


def pytest_unconfigure(config):
    """Optionally skip interpreter teardown after the test session.

    A pytest process that constructed the full HCS GUI segfaults during
    interpreter shutdown (Qt C++ destructor order conflicts with Python GC)
    even though every test passed. main_hcs.py sidesteps the same crash with
    os._exit(); SQUID_PYTEST_HARD_EXIT=1 lets CI do likewise, preserving
    pytest's exit status so real test failures still fail the step.
    """
    if os.environ.get("SQUID_PYTEST_HARD_EXIT") == "1":
        sys.stdout.flush()
        sys.stderr.flush()
        # Default 1, not 0: if pytest_sessionfinish never ran (e.g. a
        # sessionstart failure), an unrecorded status must fail the step.
        os._exit(getattr(config, "_squid_exitstatus", 1))


def _make_tracking_init(original_init, instances_list):
    """Create an __init__ wrapper that records constructed instances."""

    def _tracking_init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        instances_list.append(self)

    return _tracking_init


def _close_quietly(obj, label):
    try:
        obj.close()
    except Exception:
        logger.exception(f"Failed to close {label} in test cleanup")


@pytest.fixture(autouse=True)
def _loading_state_in_tmp(tmp_path, monkeypatch):
    """Every move to the loading position on a Z lift system writes Z_LIFT_LOADING_STATE_PATH: keep tests from
    writing it into the real cache/ (a startup there would then begin at the loading position)."""
    import control._def

    monkeypatch.setattr(control._def, "Z_LIFT_LOADING_STATE_PATH", str(tmp_path / "z_lift_loading_state.json"))


@pytest.fixture(autouse=True)
def cleanup_leaked_hardware(monkeypatch):
    """
    Automatically close hardware-simulation objects created during each test.

    Teardown order matters:
    1. MultiPointControllers first — joins the acquisition thread and shuts
       down JobRunner child processes while the microcontroller is still
       alive, so the worker's stage-return move can complete instead of
       timing out.
    2. Microscopes next — stops camera streaming threads and closes the
       microcontroller and addons.
    3. Any Microcontrollers created standalone (skipped if a Microscope
       already closed them).
    """
    microscopes = []
    controllers = []
    microcontrollers = []

    with patch.object(
        control.microscope.Microscope,
        "__init__",
        _make_tracking_init(control.microscope.Microscope.__init__, microscopes),
    ), patch.object(
        MultiPointController,
        "__init__",
        _make_tracking_init(MultiPointController.__init__, controllers),
    ), patch.object(
        control.microcontroller.Microcontroller,
        "__init__",
        _make_tracking_init(control.microcontroller.Microcontroller.__init__, microcontrollers),
    ):
        yield

    # A breadcrumb written by a leaked acquisition while it is closed below
    # must not land in the real user state dir. Setting the env var here, at
    # teardown start, is deterministic regardless of what the test body or
    # other fixtures did with it: their monkeypatches are already undone (they
    # were set up after this fixture), raw os.environ writes are overwritten,
    # and our own monkeypatch reverts this value after the fixture finishes.
    monkeypatch.setenv("SQUID_WATCHDOG_STATE_DIR", _CLEANUP_STATE_DIR)

    for controller in reversed(controllers):
        _close_quietly(controller, "MultiPointController")

    for microscope in reversed(microscopes):
        _close_quietly(microscope, "Microscope")

    for micro in reversed(microcontrollers):
        if not micro.terminate_reading_received_packet_thread:
            _close_quietly(micro, "Microcontroller")

    # Last, after every writer above is closed: delete this test's simulated-acquisition output.
    cleanup_stub_acquisition_dirs()


@pytest.fixture(autouse=True, scope="session")
def use_leak_safe_log_records():
    """Shadow napari's session fixture of the same name (napari.utils._testsupport, napari 0.7).

    napari's pytest plugin swaps in a LogRecord factory that rewrites ``record.args`` as
    ``tuple(str(a) for a in args)``. When a call logs a single dict, ``logging`` stores the dict
    itself as ``args`` (so ``%(key)s`` formats work), and iterating it yields its keys: the
    record then raises "not all arguments converted" and pytest's capture handler re-raises
    that into the caller. The fluidics library logs each sequence that way, which failed every
    fluidics run in the suite. None of these tests use napari's fixtures, so an inert
    stand-in is enough.
    """
    yield
