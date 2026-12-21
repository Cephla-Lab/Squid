"""python -m control.plate_viewer RUN_FOLDER [--port N] [--no-browser] [--follow-stdin]

Serves the plate viewer for a run folder and opens a window on it. Run from Squid's software folder.

With --follow-stdin (how Squid starts it) every line on standard input is another run folder to show, and
the process ends when its input ends, which is when Squid exits. Without it the process runs until it is
interrupted (Ctrl+C).
"""

import argparse
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from typing import Callable, Optional

from control.plate_viewer.server import DEFAULT_PORT, ViewerServer

log = logging.getLogger("control.plate_viewer")

PAGE_GONE_S = 2.5  # a page on screen asks for progress twice a second; none for this long: no window is on screen
WINDOW_OPENING_S = 10.0  # a window that was opened has this long to load and ask, before another one is opened


def find_app_browser(
    platform: str = sys.platform, *, exists=os.path.isfile, which=shutil.which, env=None
) -> Optional[str]:
    """A browser that can show a page in a window of its own (Edge or Chrome), or None."""
    env = os.environ if env is None else env
    candidates = []
    if platform == "win32":
        bases = [env.get(name) for name in ("ProgramFiles(x86)", "ProgramFiles", "LocalAppData")]
        for relative in (r"Microsoft\Edge\Application\msedge.exe", r"Google\Chrome\Application\chrome.exe"):
            candidates += [base + "\\" + relative for base in bases if base]
        names = ("msedge", "chrome")
    elif platform == "darwin":
        candidates = [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        ]
        names = ()
    else:
        names = ("google-chrome", "chromium", "chromium-browser", "microsoft-edge")
    for path in candidates:
        if exists(path):
            return path
    for name in names:
        found = which(name)
        if found:
            return found
    return None


def open_window(
    url: str,
    *,
    popen: Optional[Callable] = subprocess.Popen,
    find: Callable[[], Optional[str]] = find_app_browser,
    fallback: Callable[[str], object] = webbrowser.open,
) -> str:
    """Show url in a window of its own when Edge or Chrome is found, else in the default browser.
    Returns "app window", "browser" or "none"; never raises."""
    try:
        browser = find()
        if browser:
            popen(
                [browser, f"--app={url}", "--window-size=1500,950"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
            )
            return "app window"
    except Exception as e:
        log.warning("could not open a browser app window (%s); using the default browser", e)
    try:
        fallback(url)
        return "browser"
    except Exception as e:
        log.warning("could not open a browser on %s: %s", url, e)
        return "none"


def call_later(delay_s: float, fn: Callable[[], None]):
    """Run fn in a thread of its own after delay_s seconds; the answer's cancel() calls it off."""
    timer = threading.Timer(delay_s, fn)
    timer.daemon = True
    timer.start()
    return timer


def follow_input(
    server,
    stream,
    show: Optional[Callable[[str], object]],
    *,
    opened_at: float = float("-inf"),
    clock: Callable[[], float] = time.monotonic,
    later: Callable[[float, Callable[[], None]], object] = call_later,
) -> None:
    """Open every run folder that arrives as a UTF-8 line on stream, until the stream ends. A page that is on
    screen shows the new run where it is. When none has asked for progress lately (the window was closed, or
    it is covered or minimised), show(url) opens a window, which comes to the front; a page that is not on
    screen then leaves the run to the new one and closes (see the page).

    A page that asked just before the run came may be gone just after, and a window that was just opened may
    have been closed before it asked. So where no window is opened at once, the viewer looks once more, when a
    page on screen would have asked again: if none has asked since the run came, it opens a window then.
    opened_at: when a window was last opened, by clock. later: how something is done after a delay."""
    lock = threading.Lock()
    last = {"opened_at": opened_at, "run": 0, "look": None}

    def open_window_now() -> None:
        last["opened_at"] = clock()
        log.info("no window is on screen: opening one (%s)", show(server.url))

    def look_again(run: int, came_at: float) -> None:
        try:
            with lock:
                if run == last["run"] and server.seconds_since_page_shown() > clock() - came_at:
                    open_window_now()
        except Exception:
            log.exception("looking for the viewer's window failed")

    for raw in iter(stream.readline, b""):
        folder = raw.decode("utf-8", "replace").strip()
        if not folder:
            continue
        log.info("opening %s", folder)
        server.open_run(folder)
        if show is None:
            continue
        with lock:
            last["run"] += 1
            if last["look"] is not None:
                last["look"].cancel()  # the newer run has its own
                last["look"] = None
            now = clock()
            to_load = last["opened_at"] + WINDOW_OPENING_S - now  # what a window that was just opened still has
            if to_load <= 0 and server.seconds_since_page_shown() > PAGE_GONE_S:
                open_window_now()
            else:
                # (the values of now, bound here: a later run changes the names)
                last["look"] = later(max(PAGE_GONE_S, to_load), lambda run=last["run"], at=now: look_again(run, at))
    with lock:
        if last["look"] is not None:
            last["look"].cancel()


def wait_forever(sleep: Callable[[float], object] = time.sleep) -> None:
    """Wait until interrupted. In short sleeps: on Windows Ctrl+C interrupts a sleep but not a wait on a lock."""
    while True:
        sleep(0.5)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m control.plate_viewer", description="Show an acquisition saved as Zarr in the browser."
    )
    parser.add_argument("run_folder", help="the acquisition's folder (the one that holds acquisition.yaml)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="preferred port (a free one is taken if busy)")
    parser.add_argument("--no-browser", action="store_true", help="do not open a window")
    parser.add_argument(
        "--follow-stdin",
        action="store_true",
        help="open each run folder that arrives as a line on standard input; end when the input ends",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    server = ViewerServer(port=args.port)
    server.open_run(args.run_folder)
    server.start()
    print(f"Plate viewer: {server.url}", flush=True)
    show = None if args.no_browser else open_window
    opened_at = time.monotonic()
    if show is not None:
        log.info("window: %s", show(server.url))
    try:
        if args.follow_stdin:
            follow_input(server, sys.stdin.buffer, show, opened_at=opened_at)
        else:
            wait_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
