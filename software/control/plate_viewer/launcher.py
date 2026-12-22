"""Squid's side of the plate viewer: start its process, hand it each new run, end it with Squid.

The viewer is a separate process. Squid passes it a run folder when a run starts and nothing else: the first
as a command line argument, later ones as lines on the process's standard input. That pipe is also the
viewer's lifetime: when Squid exits, or crashes, the pipe closes and the viewer ends by itself.

Nothing here may disturb an acquisition: show_run_later(), which Squid calls when a run starts, returns at once
and never raises. The hand-off itself is made by a thread of its own.
"""

import os
import subprocess
import sys
import threading
from typing import Callable, Optional

import squid.logging

_SOFTWARE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
LOG_FILE_NAME = "plate_viewer.log"

_log = squid.logging.get_logger(__name__)


def wants_plate_viewer(saves_zarr: bool, one_array_per_fov: bool, skip_saving: bool, enabled: bool) -> bool:
    """Whether a run that is starting should be shown in the plate viewer: the preference is on and the run
    is saved as Zarr, one array per FOV."""
    return bool(enabled and saves_zarr and one_array_per_fov and not skip_saving)


def plate_run_folder(parameters, snap: bool = False) -> Optional[str]:
    """The folder of a run that is starting, when the plate viewer should show it; else None.

    parameters is the run's AcquisitionParameters. Runs of both tabs are shown: selected wells on the plate, any
    other run as a list of its regions. Not shown:

    - a snap (Snap Images: the FOV under the objective, saved as a run of its own). Handed over, every snap
      would take the place of the run on screen and could bring a browser window in front of Squid.
    - a run saved as one array per region (the 6D option). With that option on, only a run with the scan mode
      Select Wells is taken here as saved FOV by FOV; Squid saves some runs of loaded coordinates so too
      (MultiPointWorker: is_hcs), and those are opened from the Gallery.
    """
    import control._def

    if snap or not (parameters.base_path and parameters.experiment_ID):
        return None
    if not wants_plate_viewer(
        saves_zarr=control._def.FILE_SAVING_OPTION == control._def.FileSavingOption.ZARR_V3,
        one_array_per_fov=parameters.xy_mode == "Select Wells" or not control._def.ZARR_USE_6D_FOV_DIMENSION,
        skip_saving=parameters.skip_saving,
        enabled=control._def.OPEN_PLATE_VIEWER,
    ):
        return None
    return os.path.join(parameters.base_path, parameters.experiment_ID)


def default_log_path() -> str:
    from squid.acquisition_history import history_dir

    return os.path.join(str(history_dir()), LOG_FILE_NAME)


ASFW_ANY = 0xFFFFFFFF  # AllowSetForegroundWindow: every process


def allow_window_to_front(platform: str = sys.platform, user32=None) -> bool:
    """Let another program's window take the front. Windows lets only the program in front do that, and lets
    it pass the right on. Squid is in front when a run is started or opened from it; the viewer and the browser
    are not, so without this the window that the viewer opens for a run could only flash in the taskbar.
    Nothing is needed on other systems. False when Windows refused (Squid was not in front itself)."""
    if platform != "win32":
        return True
    if user32 is None:
        import ctypes

        user32 = ctypes.windll.user32
    return bool(user32.AllowSetForegroundWindow(ASFW_ANY))


class PlateViewerLauncher:
    def __init__(
        self,
        *,
        popen: Callable = subprocess.Popen,
        python: str = sys.executable,
        log_path: Optional[str] = None,
        allow_front: Callable[[], None] = allow_window_to_front,
    ):
        self._popen = popen
        self._python = python
        self._log_path = log_path
        self._allow_front = allow_front
        self._process = None
        self._lock = threading.Lock()  # for the three below
        self._waiting: Optional[str] = None  # the run to hand over next; a newer one takes its place
        self._hand_off: Optional[threading.Thread] = None  # while a hand-off is under way
        self._closed = False

    def show_run_later(self, folder: str) -> None:
        """Show the run in folder, without waiting for it: returns at once. A thread of its own starts the viewer
        or writes to it, so a viewer that is slow to start, or that runs but no longer reads its input (a write
        to a full pipe does not return), cannot hold up the caller. Of several runs that wait, only the newest
        is handed over."""
        self._allow()  # here and now: Squid is in front at this moment, the hand-off thread may come to it later
        with self._lock:
            if self._closed:
                return
            self._waiting = folder
            if self._hand_off is None:
                self._hand_off = threading.Thread(target=self._hand_over, name="plate-viewer-hand-off", daemon=True)
                self._hand_off.start()

    def _hand_over(self) -> None:
        while True:
            with self._lock:
                folder, self._waiting = self._waiting, None
                if folder is None or self._closed:
                    self._hand_off = None
                    return
            self._show(folder)

    def wait_until_idle(self, timeout: float) -> bool:
        """Wait until no hand-off is under way; False when one still is after timeout seconds."""
        with self._lock:
            thread = self._hand_off
        if thread is not None:
            thread.join(timeout)
        with self._lock:
            return self._hand_off is None

    def show_run(self, folder: str) -> bool:
        """Show the run in folder: in the viewer that is running, or in a new one. False when it could not.
        This waits for the start of the viewer or for the write to it: use show_run_later() where that must
        not hold anything up."""
        self._allow()  # first: the window that the viewer opens for this run may then take the front
        return self._show(folder)

    def _allow(self) -> None:
        try:
            if self._allow_front() is False:
                _log.debug("Windows did not let Squid pass the front on: the plate viewer's window may stay behind.")
        except Exception as e:
            _log.debug(f"The plate viewer's window may stay behind: {e}")

    def _show(self, folder: str) -> bool:
        try:
            if self._process is not None and self._process.poll() is None:
                if self._send(folder):
                    return True
                self._end(self._process)  # it runs but does not listen: replace it
            self._process = self._start(folder)
            return True
        except Exception:
            _log.exception("The plate viewer could not be started; the acquisition is not affected.")
            return False

    def _send(self, folder: str) -> bool:
        try:
            self._process.stdin.write((folder + "\n").encode("utf-8"))
            self._process.stdin.flush()
            return True
        except (OSError, ValueError):
            return False

    def _start(self, folder: str):
        log_path = self._log_path or default_log_path()
        os.makedirs(os.path.dirname(os.path.abspath(log_path)), exist_ok=True)
        kwargs = {}
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        with open(log_path, "wb") as log:  # the child keeps its own handle
            process = self._popen(
                [self._python, "-m", "control.plate_viewer", "--follow-stdin", folder],
                cwd=_SOFTWARE_DIR,
                stdin=subprocess.PIPE,
                stdout=log,
                stderr=subprocess.STDOUT,
                **kwargs,
            )
        _log.info(f"Plate viewer started for {folder} (its log: {log_path})")
        return process

    @staticmethod
    def _end(process) -> None:
        try:
            process.stdin.close()
        except (OSError, ValueError):
            pass
        try:
            process.wait(timeout=2)
        except Exception:
            try:
                process.terminate()
            except Exception:
                pass

    def close(self) -> None:
        """End the viewer (it would also end by itself when this process exits)."""
        with self._lock:
            self._closed = True
            self._waiting = None
            busy = self._hand_off is not None
        process, self._process = self._process, None
        if process is None or process.poll() is not None:
            return
        if busy:
            # A hand-off is under way and may be held in a write to this viewer. Closing the pipe would wait
            # for that write; ending the process releases it.
            try:
                process.terminate()
            except Exception:
                pass
        else:
            self._end(process)
