"""Starting the plate viewer: its command line, the window it opens, and the launcher Squid uses."""

import io
import json
import os
import subprocess
import sys
import time
import urllib.request

import pytest

from control.plate_viewer import __main__ as cli
from control.plate_viewer import launcher
from tests.control.plate_viewer import helpers

SOFTWARE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))


def plan_name(url):
    with urllib.request.urlopen(url + "api/plan", timeout=5) as response:
        return json.loads(response.read()).get("name")


def test_the_process_serves_a_run_follows_its_input_and_ends_with_it(tmp_path):
    first, second = tmp_path / "run_a", tmp_path / "run_b"
    helpers.write_run_yaml(first, {"A1": [(1.0, 1.0)]})
    helpers.write_run_yaml(second, {"B2": [(1.0, 1.0)]})
    process = subprocess.Popen(
        [sys.executable, "-m", "control.plate_viewer", "--no-browser", "--follow-stdin", "--port", "0", str(first)],
        cwd=SOFTWARE_DIR,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    try:
        line = process.stdout.readline().decode("utf-8").strip()
        assert line.startswith("Plate viewer: http://127.0.0.1:")
        url = line.split(": ", 1)[1]
        assert plan_name(url) == "run_a"

        process.stdin.write((str(second) + "\n").encode("utf-8"))
        process.stdin.flush()
        end = time.time() + 10
        while plan_name(url) != "run_b":
            assert time.time() < end, "the second run was not opened"
            time.sleep(0.05)

        process.stdin.close()  # what happens when Squid exits
        assert process.wait(timeout=10) == 0
    finally:
        if process.poll() is None:
            process.kill()
        process.stdout.close()


def test_waiting_is_done_in_short_sleeps_that_an_interrupt_ends():
    # Ctrl+C does not interrupt a wait on a lock on Windows; it does interrupt a sleep.
    naps = []

    def nap(seconds):
        naps.append(seconds)
        if len(naps) == 3:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        cli.wait_forever(sleep=nap)
    assert len(naps) == 3 and max(naps) <= 1.0


def test_an_interrupt_ends_the_viewer_cleanly(tmp_path, monkeypatch, capsys):
    def interrupted():
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "wait_forever", interrupted)
    assert cli.main([str(tmp_path), "--no-browser", "--port", "0"]) == 0
    assert "Plate viewer: http://127.0.0.1:" in capsys.readouterr().out


class FakeServer:
    url = "http://127.0.0.1:5075/"

    def __init__(self, shown_s):
        self.opened = []
        self._shown_s = shown_s

    def open_run(self, folder):
        self.opened.append(folder)

    def seconds_since_page_shown(self):
        return self._shown_s


class TestFollowInput:
    def test_each_line_is_a_run_to_open(self):
        server = FakeServer(shown_s=1.0)
        windows = []

        cli.follow_input(
            server, io.BytesIO("/data/run 1\n\n/data/r\u00e9sum\u00e9\r\n".encode("utf-8")), windows.append
        )

        assert server.opened == ["/data/run 1", "/data/r\u00e9sum\u00e9"]
        assert windows == []  # a page is on screen and asking: it shows the new run by itself, where it is

    def test_a_window_is_opened_when_no_page_on_screen_is_asking(self):
        """The window was closed, or it is covered or minimised: the new one comes to the front."""
        server = FakeServer(shown_s=60.0)
        windows = []

        cli.follow_input(server, io.BytesIO(b"/data/run_2\n"), windows.append)

        assert windows == [server.url]

    def test_one_window_for_runs_that_follow_closely(self):
        """A window that was just opened has not asked yet: a second run right after it opens no second one."""
        server = FakeServer(shown_s=60.0)
        windows = []
        now = [100.0]

        def clock():
            now[0] += 1.0  # a second passes between two looks at the clock
            return now[0]

        cli.follow_input(server, io.BytesIO(b"/data/run_2\n/data/run_3\n"), windows.append, clock=clock)

        assert server.opened == ["/data/run_2", "/data/run_3"] and windows == [server.url]

    def test_no_second_window_right_after_the_first_one(self):
        server = FakeServer(shown_s=60.0)
        windows = []

        cli.follow_input(server, io.BytesIO(b"/data/run_2\n"), windows.append, opened_at=99.5, clock=lambda: 100.0)

        assert windows == []

    def test_a_window_again_once_the_first_has_had_time_to_ask(self):
        server = FakeServer(shown_s=60.0)
        windows = []

        cli.follow_input(server, io.BytesIO(b"/data/run_2\n"), windows.append, opened_at=50.0, clock=lambda: 100.0)

        assert windows == [server.url]

    def test_no_window_when_none_is_wanted(self):
        server = FakeServer(shown_s=60.0)

        cli.follow_input(server, io.BytesIO(b"/data/run_2\n"), None)

        assert server.opened == ["/data/run_2"]


class FakeProcess:
    def __init__(self):
        self.stdin = io.BytesIO()
        self.exit_code = None
        self.terminated = False
        self.broken_pipe = False
        real_write = self.stdin.write

        def write(data):
            if self.broken_pipe:
                raise BrokenPipeError()
            return real_write(data)

        self.stdin.write = write

    def poll(self):
        return self.exit_code

    def wait(self, timeout=None):
        if self.exit_code is None:
            self.exit_code = 0 if self.stdin.closed else None
        if self.exit_code is None:
            raise subprocess.TimeoutExpired("viewer", timeout)
        return self.exit_code

    def terminate(self):
        self.terminated = True
        self.exit_code = -15


class FakePopen:
    def __init__(self):
        self.calls = []
        self.processes = []
        self.error = None

    def __call__(self, argv, **kw):
        if self.error:
            raise self.error
        self.calls.append((argv, kw))
        self.processes.append(FakeProcess())
        return self.processes[-1]


@pytest.fixture
def popen():
    return FakePopen()


@pytest.fixture
def viewer(popen, tmp_path):
    return launcher.PlateViewerLauncher(popen=popen, python="/env/python", log_path=str(tmp_path / "viewer.log"))


class TestLauncher:
    def test_the_first_run_starts_the_process(self, viewer, popen):
        assert viewer.show_run("/data/run_1") is True

        argv, kw = popen.calls[0]
        assert argv == ["/env/python", "-m", "control.plate_viewer", "--follow-stdin", "/data/run_1"]
        assert kw["cwd"] == SOFTWARE_DIR
        assert kw["stdin"] == subprocess.PIPE
        assert kw["stderr"] == subprocess.STDOUT

    def test_a_later_run_goes_to_the_same_process(self, viewer, popen):
        viewer.show_run("/data/run_1")

        assert viewer.show_run("/data/r\u00e9sum\u00e9 2") is True

        assert len(popen.calls) == 1
        assert popen.processes[0].stdin.getvalue() == "/data/r\u00e9sum\u00e9 2\n".encode("utf-8")

    def test_each_run_lets_the_viewers_window_come_to_the_front(self, popen, tmp_path):
        """Before the run is handed over, so that the window opened for it may take the front."""
        events = []
        popen_and_note = lambda argv, **kw: events.append("start") or popen(argv, **kw)  # noqa: E731
        viewer = launcher.PlateViewerLauncher(
            popen=popen_and_note,
            python="/env/python",
            log_path=str(tmp_path / "viewer.log"),
            allow_front=lambda: events.append("allow"),
        )

        viewer.show_run("/data/run_1")
        viewer.show_run("/data/run_2")

        assert events == ["allow", "start", "allow"]
        assert popen.processes[0].stdin.getvalue() == b"/data/run_2\n"

    def test_a_failure_to_allow_it_does_not_stop_the_viewer(self, popen, tmp_path):
        def allow_front():
            raise OSError("no user32")

        viewer = launcher.PlateViewerLauncher(
            popen=popen, python="/env/python", log_path=str(tmp_path / "viewer.log"), allow_front=allow_front
        )

        assert viewer.show_run("/data/run_1") is True and len(popen.calls) == 1

    def test_a_viewer_that_has_exited_is_started_again(self, viewer, popen):
        viewer.show_run("/data/run_1")
        popen.processes[0].exit_code = 1

        assert viewer.show_run("/data/run_2") is True

        assert len(popen.calls) == 2 and popen.calls[1][0][-1] == "/data/run_2"

    def test_a_viewer_that_no_longer_listens_is_started_again(self, viewer, popen):
        viewer.show_run("/data/run_1")
        popen.processes[0].broken_pipe = True

        assert viewer.show_run("/data/run_2") is True

        assert len(popen.calls) == 2
        assert popen.processes[0].stdin.closed  # the old one is told to end

    def test_a_viewer_that_cannot_start_does_not_raise(self, viewer, popen):
        popen.error = OSError("no such python")

        assert viewer.show_run("/data/run_1") is False

    def test_closing_ends_the_process_by_closing_its_input(self, viewer, popen):
        viewer.show_run("/data/run_1")

        viewer.close()

        assert popen.processes[0].stdin.closed
        assert not popen.processes[0].terminated  # it ended by itself

    def test_closing_with_no_process_is_fine(self, viewer):
        viewer.close()

    def test_the_log_file_is_made(self, viewer, tmp_path):
        viewer.show_run("/data/run_1")

        assert (tmp_path / "viewer.log").exists()


class TestAllowFront:
    def test_on_windows_every_program_is_allowed_to_take_the_front(self):
        calls = []

        class User32:
            @staticmethod
            def AllowSetForegroundWindow(process_id):
                calls.append(process_id)
                return 1

        launcher.allow_window_to_front(platform="win32", user32=User32)

        assert calls == [launcher.ASFW_ANY] and launcher.ASFW_ANY == 0xFFFFFFFF

    def test_elsewhere_nothing_is_done(self):
        class User32:
            @staticmethod
            def AllowSetForegroundWindow(process_id):
                raise AssertionError("not on this system")

        launcher.allow_window_to_front(platform="darwin", user32=User32)
        launcher.allow_window_to_front(platform="linux", user32=User32)


class TestHandOffThatDoesNotWait:
    """show_run_later() is what Squid calls when an acquisition starts, from its window's thread. It must return
    at once, whatever the viewer does: a start that takes long, or a viewer that runs but no longer reads."""

    def test_it_returns_while_the_viewer_is_still_being_started(self, tmp_path):
        import threading

        release, calls = threading.Event(), []

        def slow_popen(argv, **kw):
            release.wait(5)
            calls.append(argv)
            return FakeProcess()

        viewer = launcher.PlateViewerLauncher(popen=slow_popen, python="/env/python", log_path=str(tmp_path / "v.log"))

        began = time.monotonic()
        viewer.show_run_later("/data/run_1")
        waited = time.monotonic() - began

        release.set()
        assert waited < 1.0
        assert viewer.wait_until_idle(5) and calls[0][-1] == "/data/run_1"

    def test_of_the_runs_that_wait_only_the_newest_is_handed_over(self, tmp_path):
        import threading

        release, processes = threading.Event(), []

        def slow_popen(argv, **kw):
            release.wait(5)
            processes.append((argv, FakeProcess()))
            return processes[-1][1]

        viewer = launcher.PlateViewerLauncher(popen=slow_popen, python="/env/python", log_path=str(tmp_path / "v.log"))

        viewer.show_run_later("/data/run_1")  # the start of the viewer for it is held up
        time.sleep(0.2)
        viewer.show_run_later("/data/run_2")
        viewer.show_run_later("/data/run_3")
        release.set()

        assert viewer.wait_until_idle(5)
        assert len(processes) == 1 and processes[0][0][-1] == "/data/run_1"
        assert processes[0][1].stdin.getvalue() == b"/data/run_3\n"

    def test_a_viewer_that_does_not_read_holds_up_neither_the_caller_nor_the_close(self, viewer, popen):
        import threading

        viewer.show_run("/data/run_1")
        process, release, closed_input = popen.processes[0], threading.Event(), []
        process.stdin.write = lambda data: release.wait(5)  # the pipe is full: the write does not return
        process.stdin.close = lambda: closed_input.append(1)  # (a real close would wait for that write)

        began = time.monotonic()
        viewer.show_run_later("/data/run_2")
        viewer.show_run_later("/data/run_3")
        time.sleep(0.2)
        viewer.close()
        waited = time.monotonic() - began

        release.set()
        assert waited < 1.5
        assert process.terminated and not closed_input

    def test_a_failure_in_the_background_is_not_raised_anywhere(self, viewer, popen):
        popen.error = OSError("no such python")

        viewer.show_run_later("/data/run_1")

        assert viewer.wait_until_idle(5)
