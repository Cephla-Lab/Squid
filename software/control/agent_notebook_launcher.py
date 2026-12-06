"""Start the lab notebook of an agent session from the Squid window (Utils > Agent Notebook).

The notebook is a separate program: a local web page with a chat, a notebook that is written while an agent
operates the microscope, and who is driving. Squid does not import it. Squid has a command line (the setting
agent_notebook_command) and the address of the page (agent_notebook_url). With no command there is no menu entry.

The notebook program says what it is: it answers GET <address>api/service with a JSON object that has
"role": "agent-notebook". Squid opens a page, and starts the control server for it, only when the program at the
address says so.

No Qt in this module: the window gives the functions that start the control server and open a page.
"""

import json
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from typing import Callable, List, Optional, Union

import psutil

import squid.logging

LOG_FILE_NAME = "agent_notebook.log"
SERVICE_PATH = "api/service"  # after the address of the page: what the program is
NOTEBOOK_ROLE = "agent-notebook"
SERVICE_ANSWER_MAX_BYTES = 64 * 1024  # the answer at api/service is a small JSON object
START_WAIT_S = 20.0  # how long the program gets to answer at its page
SQUID_CLOSES = "Squid closes: the page of the notebook was not opened."
END_WAIT_S = 5.0  # how long the programs get to end when asked, and again after a forced end


def default_log_path() -> str:
    return os.path.join(squid.logging.get_default_log_directory(), LOG_FILE_NAME)


def read_log_tail(path: str, lines: int = 8) -> str:
    """The last lines of the notebook program's output, for the message of a failed start."""
    try:
        with open(path, "r", errors="replace") as f:
            return "".join(f.readlines()[-lines:]).strip()
    except OSError:
        return ""


def command_from_setting(
    setting: str, now: Optional[datetime] = None, windows: bool = sys.platform == "win32"
) -> Union[List[str], str]:
    """The program and its arguments from the setting. `{timestamp}` in an argument becomes the time of the
    start (YYYYMMDD-HHMMSS), so that each start can have its own folder. An empty setting gives [] (or "").

    On Windows the result is the command line itself: Windows reads it (CreateProcess), with its own rules for
    backslashes and quotes. The rules of POSIX would take the backslashes out of a path such as C:\\Tools."""
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    if windows:
        return setting.strip().replace("{timestamp}", stamp)
    return [part.replace("{timestamp}", stamp) for part in shlex.split(setting, posix=True)]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """An answer that sends the question to a different address is an answer of a program that is not the notebook.
    The question does not follow it: the address in it is not the address of the setting, and urllib reads the
    whole body of such an answer first, with no time limit of its own."""

    def redirect_request(self, *args, **kwargs):
        return None  # urllib then gives the answer as an HTTPError


_ask = urllib.request.build_opener(_NoRedirect).open


def notebook_answers(url: str, timeout_s: float = 0.5) -> bool:
    """True when a program answers at the address of the page (with any HTTP status)."""
    try:
        with _ask(url, timeout=timeout_s):
            return True
    except urllib.error.HTTPError:
        return True
    except (urllib.error.URLError, OSError, ValueError):
        return False


def notebook_runs(url: str, timeout_s: float = 0.5) -> bool:
    """True only when the program at the address says that it is the notebook. A different program that answers
    there, and no answer, are both False."""
    try:
        with _ask(url.rstrip("/") + "/" + SERVICE_PATH, timeout=timeout_s) as response:
            # The answer is a small JSON object. An answer that is longer, or that does not end in time, is not it.
            deadline = time.monotonic() + timeout_s
            body = b""
            while len(body) <= SERVICE_ANSWER_MAX_BYTES and time.monotonic() < deadline:
                part = response.read1(SERVICE_ANSWER_MAX_BYTES + 1 - len(body))
                if not part:
                    said = json.loads(body)
                    return isinstance(said, dict) and said.get("role") == NOTEBOOK_ROLE
                body += part
            return False
    except (urllib.error.URLError, OSError, ValueError):
        return False


class AgentNotebook:
    """The notebook as the window uses it: open() makes sure that the page is there and opens it."""

    def __init__(
        self,
        setting: str,
        url: str,
        start_control_server: Callable[[], None],
        open_page: Callable[[str], None],
        log_path: Optional[str] = None,
        wait_s: float = START_WAIT_S,
    ):
        self._setting = setting
        self._url = url
        self._start_control_server = start_control_server
        self._open_page = open_page
        self._log_path = log_path or default_log_path()
        self._wait_s = wait_s
        self.process: Optional[subprocess.Popen] = None  # the program, when this Squid started it
        # close() and the start of the program take turns: a close during a start is either before the program
        # starts (then it does not start) or after (then close() ends it).
        self._lock = threading.Lock()
        self._closed = False
        # One end of the programs at a time, and no look at the exit code of the program during it (_end_process).
        self._ending = threading.Lock()

    def open(self) -> Optional[str]:
        """Open the page of the notebook. Squid starts the control server each time (the agent of the notebook
        talks to it, and a notebook that someone started by hand can run while the server is off). A notebook that
        runs already is then opened. Else Squid starts the program, and waits until it says that it is the notebook.

        Returns None, or the reason why there is no page (for a message to the user). It can take wait_s: do not
        call it on the GUI thread."""
        runs = notebook_runs(self._url)
        if not runs and self.process is not None and self._exit_code() is None:
            # The program that this Squid started runs and is busy. A second program would take its place here,
            # and the close of Squid would then not end the first one.
            return f"The notebook program that Squid started runs, but it does not answer at {self._url}. Try again."
        try:
            command = command_from_setting(self._setting)
        except ValueError as e:  # e.g. a quote that does not close
            return f"Squid can not read the setting agent_notebook_command ({e}): {self._setting}"
        if not runs and not command:
            return f"No notebook answers at {self._url}, and the setting agent_notebook_command is empty."
        if not runs and notebook_answers(self._url):
            # The port has a program that is not the notebook. Squid starts nothing for it and opens nothing.
            return f"A different program answers at {self._url}. Squid does not start the notebook."
        self._start_control_server()
        if runs:
            self._open_page(self._url)
            return None
        os.makedirs(os.path.dirname(os.path.abspath(self._log_path)), exist_ok=True)
        kwargs = {}
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        with self._lock:
            if self._closed:
                return "Squid closes: the notebook program was not started."
            try:
                with open(self._log_path, "wb") as log:  # the child keeps its own handle
                    self.process = subprocess.Popen(
                        command,
                        stdin=subprocess.DEVNULL,
                        stdout=log,
                        stderr=subprocess.STDOUT,
                        close_fds=True,
                        **kwargs
                    )
            except OSError as e:
                program = command if isinstance(command, str) else command[0]
                return f"The notebook program could not start ({program}): {e}"
        deadline = time.monotonic() + self._wait_s
        while time.monotonic() < deadline:
            if self._closed:
                return SQUID_CLOSES
            code = self._exit_code()
            if code is not None:
                return self._failure(f"The notebook program ended with code {code}.")
            if notebook_runs(self._url):
                with self._lock:  # close() takes this lock for its flag: after it, no page opens
                    if self._closed:
                        return SQUID_CLOSES
                    self._open_page(self._url)
                return None
            time.sleep(0.2)
        self._end_process()
        return self._failure(
            f"The notebook page did not answer at {self._url} in {self._wait_s:g} s; the program was ended."
        )

    def _exit_code(self) -> Optional[int]:
        """The exit code of the program that Squid started, or None while it runs. Not during an end of the
        programs: the look takes the exit code, and the end must be the one that takes it (_end_process)."""
        with self._ending:
            return self.process.poll()

    def _failure(self, text: str) -> str:
        tail = read_log_tail(self._log_path)
        return (
            f"{text}\n\nIts last output ({self._log_path}):\n{tail}"
            if tail
            else f"{text} Its output is in {self._log_path}."
        )

    def close(self) -> None:
        """Squid closes: end the program if this Squid started it, and start none after this. A notebook that
        someone else started is left alone."""
        with self._lock:
            self._closed = True
        self._end_process()

    def _end_process(self) -> None:
        """End the program. On Linux and macOS the programs that it started end too: they are in its process
        group (it starts in a session of its own), also when the program itself ended before them (a wrapper that
        starts the notebook and ends). On Windows only the program itself ends.

        A program whose end Squid saw before (open() gave its exit code) gets no signal: the number of its process
        group can belong to a different program by now. For the same reason this takes the exit code of the
        program LAST, after each signal: while the exit code is not taken, the system keeps the number.

        One end at a time. A close of Squid that comes during an end on the thread of a start waits for it, so
        Squid does not exit between the request to end and the forced end."""
        with self._ending:
            process = self.process
            if process is None or process.returncode is not None:
                return
            try:
                for force in (False, True):
                    _end(process, force)
                    if _all_ended_in(process, END_WAIT_S):
                        return
                # Reported, not raised: this runs while Squid closes, and the rest of its close must still run.
                squid.logging.get_logger(__name__).error(
                    f"The notebook program (pid {process.pid}), or a program that it started, did not end after a "
                    "forced end"
                )
            finally:
                try:
                    process.wait(timeout=1.0)  # the exit code: from here the number of the group is not ours
                except subprocess.TimeoutExpired:
                    pass  # it did not end: reported above


def _group_has_a_live_program(pgid: int) -> bool:
    """True while a program of the process group runs. A program that ended and whose exit code nobody took yet
    (the system keeps it in its table) does not count."""
    for pid in psutil.pids():
        try:
            if os.getpgid(pid) == pgid and psutil.Process(pid).status() != psutil.STATUS_ZOMBIE:
                return True
        except (ProcessLookupError, PermissionError, psutil.Error):
            continue  # it ended in this moment, or it is a program of a different user
    return False


def _all_ended_in(process: subprocess.Popen, timeout_s: float) -> bool:
    """Wait at most timeout_s until the program and, on Linux and macOS, each program of its process group ended.
    On Linux and macOS it does not take the exit code of the program (see _end_process)."""
    if sys.platform == "win32":
        try:
            process.wait(timeout_s)
        except subprocess.TimeoutExpired:
            return False
        return True
    deadline = time.monotonic() + timeout_s
    while _group_has_a_live_program(process.pid):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)
    return True


def _end(process: subprocess.Popen, force: bool) -> None:
    if sys.platform == "win32":
        if force:
            process.kill()
        else:
            process.terminate()
        return
    try:
        os.killpg(process.pid, signal.SIGKILL if force else signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass  # each program of the group has ended already (macOS gives PermissionError while they wait to be reaped)
