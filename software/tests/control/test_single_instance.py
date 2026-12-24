"""Tests for the Squid single-instance lock helper."""

import os
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

from control.single_instance import acquire_single_instance_lock


def test_acquire_returns_lock_and_path(tmp_path):
    lock_path = str(tmp_path / "squid-test.lock")

    result = acquire_single_instance_lock(lock_path=lock_path)

    assert result.lock is not None
    assert result.path == lock_path
    assert result.busy is False
    assert Path(lock_path).exists()

    result.lock.unlock()


def test_second_acquire_in_same_process_is_busy(tmp_path):
    lock_path = str(tmp_path / "squid-test.lock")

    first = acquire_single_instance_lock(lock_path=lock_path)
    second = acquire_single_instance_lock(lock_path=lock_path)

    assert first.lock is not None
    assert second.lock is None
    assert second.busy is True
    assert second.path == lock_path

    first.lock.unlock()


def test_release_allows_subsequent_acquire(tmp_path):
    lock_path = str(tmp_path / "squid-test.lock")

    first = acquire_single_instance_lock(lock_path=lock_path)
    assert first.lock is not None
    first.lock.unlock()

    second = acquire_single_instance_lock(lock_path=lock_path)
    assert second.lock is not None

    second.lock.unlock()


def test_stale_lock_from_dead_process_is_reclaimed(tmp_path):
    lock_path = str(tmp_path / "squid-test.lock")

    # Child acquires the lock, prints a marker, then dies without releasing.
    # os._exit() skips Python and Qt destructors, leaving the lock file on
    # disk holding a PID that is no longer alive.
    child_script = textwrap.dedent(
        f"""
        import os, sys
        from qtpy.QtCore import QLockFile

        lock = QLockFile({lock_path!r})
        lock.setStaleLockTime(0)
        if not lock.tryLock(0):
            sys.exit(2)
        print("acquired", flush=True)
        os._exit(0)
        """
    )

    # Pin QT_API so qtpy in the child selects the same binding as the parent
    # regardless of what other Qt bindings are installed in the environment.
    child_env = {**os.environ, "QT_API": "pyqt6"}
    result = subprocess.run(
        [sys.executable, "-c", child_script],
        capture_output=True,
        text=True,
        timeout=30,
        env=child_env,
    )
    assert (
        result.returncode == 0
    ), f"child exited {result.returncode}; stdout={result.stdout!r} stderr={result.stderr!r}"
    assert "acquired" in result.stdout

    # The lock file is on disk with a dead PID. Acquiring should succeed via
    # QLockFile's PID-based stale-lock recovery.
    acquired = acquire_single_instance_lock(lock_path=lock_path)
    assert acquired.lock is not None

    acquired.lock.unlock()


def test_a_restart_waits_for_the_old_instance_to_let_go(tmp_path):
    lock_path = str(tmp_path / "squid-test.lock")
    first = acquire_single_instance_lock(lock_path=lock_path)
    timer = threading.Timer(0.5, first.lock.unlock)
    timer.start()
    try:
        second = acquire_single_instance_lock(lock_path=lock_path, wait_s=30.0)
    finally:
        timer.join()
    assert second.lock is not None
    second.lock.unlock()


def test_a_live_instance_is_refused_at_once(tmp_path):
    lock_path = str(tmp_path / "squid-test.lock")
    first = acquire_single_instance_lock(lock_path=lock_path)
    begin = time.monotonic()
    second = acquire_single_instance_lock(lock_path=lock_path)
    assert second.lock is None and second.busy
    assert time.monotonic() - begin < 5.0  # not the wait for a dead instance's processes
    first.lock.unlock()


def test_restart_leaves_the_event_loop_without_closing_the_window(tmp_path):
    """On Qt 6 QApplication.quit() closes the windows first: closeEvent asked whether to exit, and the old instance kept
    the lock until somebody answered. In its own process: it ends the application's event loop."""
    script = tmp_path / "restart.py"
    script.write_text(
        textwrap.dedent(
            """
            import logging, os
            from unittest.mock import MagicMock
            import control.gui_hcs as gui_hcs
            from qtpy.QtCore import QTimer
            from qtpy.QtWidgets import QApplication, QDialog, QMainWindow

            events = []

            class Window(QMainWindow):
                log = logging.getLogger("test")
                _refuse_to_close_while_homing = lambda self, action: False
                _confirm_end_fluidics_run = lambda self, action: True
                _cleanup_for_restart = lambda self: events.append("cleanup")
                control_server = None
                _restart_args = gui_hcs.HighContentScreeningGui._restart_args
                restart_application = gui_hcs.HighContentScreeningGui.restart_application

                def closeEvent(self, event):
                    events.append("closeEvent")
                    event.ignore()

            app = QApplication([])
            app.aboutToQuit.connect(lambda: events.append("lock released"))
            gui_hcs.subprocess = MagicMock()
            window = Window()
            window.show()

            def restart_from_preferences():
                dialog = QDialog(window)
                QTimer.singleShot(0, window.restart_application)
                dialog.exec_()

            def give_up():
                print("still running", events, flush=True)
                os._exit(1)

            QTimer.singleShot(0, restart_from_preferences)
            QTimer.singleShot(5000, give_up)
            app.exec_()
            print("ended", events, gui_hcs.subprocess.Popen.call_count, flush=True)
            os._exit(0)
            """
        )
    )
    software_dir = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [sys.executable, str(script)],
        cwd=software_dir,
        env={**os.environ, "QT_API": "pyqt6", "QT_QPA_PLATFORM": "offscreen", "PYTHONPATH": str(software_dir)},
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert "ended ['cleanup', 'lock released'] 1" in result.stdout, result.stdout + result.stderr
