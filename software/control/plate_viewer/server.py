"""The plate viewer's local web server (127.0.0.1 only).

GET /                      the page
GET /api/plan              the open run's plan, or {"ready": false, "message": ...}
GET /api/progress?since=N  what the scan has found; the visits whose count changed after revision N
GET /api/plane?...         one plane as 16-bit values, whole or averaged down, with its histogram
GET /api/thumbs?...        small pictures of every FOV of a well at a time point

Every request must name this server in its Host header (127.0.0.1 or localhost, this port), so a page of
another site that resolves its own name to 127.0.0.1 (DNS rebinding) is refused. Only GET is answered and no
request changes anything. Planes are asked for by their indexes in the plan, never by a path.

A plane or thumbnail answer is: a uint32 (little endian) with the length of a JSON header, the header
(padded with spaces so that the pixels start at a multiple of 4 bytes), then the pixels as uint16, little
endian, row by row.
"""

import json
import logging
import os
import secrets
import struct
import sys
import threading
import time
import urllib.parse
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Dict, List, Optional, Tuple

import numpy as np

from control.plate_viewer import run_reader
from control.plate_viewer.progress import Progress

log = logging.getLogger(__name__)

DEFAULT_PORT = 5075
LOCAL_HOSTS = ("127.0.0.1", "localhost")
STEPS = (1, 2, 4, 8)
THUMB_SIZE = 64
MAX_THUMBS = 8000
# The full frames behind a well's small pictures are read several at a time (one after another, a well of
# 13 FOVs and 5 channels took over a second). No more at a time than this, and than fit in this much memory.
READ_TOGETHER_MAX = 16
READ_TOGETHER_BYTES = 128e6
# A run can hold every plane a second time, 8 times smaller (Squid's small copies): the small pictures are then
# made from those, up to this many at a time (and no more than fit in the same memory).
SMALL_READ_TOGETHER = 256
PAGE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "page.html")

Plane = Tuple[int, int, int, int, int]  # well, fov, t, c, z


class Refused(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def framed(header: dict, pixels: np.ndarray) -> bytes:
    head = json.dumps(header, separators=(",", ":")).encode("utf-8")
    head += b" " * (-len(head) % 4)
    return struct.pack("<I", len(head)) + head + np.ascontiguousarray(pixels, dtype="<u2").tobytes()


class RunSession:
    """One run folder being shown: its plan once it can be read, its planes, its progress."""

    def __init__(self, run_id: int, folder: str, scan_interval_s: float):
        self.run_id = run_id
        self.folder = os.path.abspath(folder)
        self.plan: Optional[run_reader.RunPlan] = None
        self.reader: Optional[run_reader.PlaneReader] = None
        self.progress: Optional[Progress] = None
        self.message = ""
        self._scan_interval_s = scan_interval_s
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thumbs: "OrderedDict[Plane, np.ndarray]" = OrderedDict()

    def ready(self) -> bool:
        """True once the plan is read. Tried again on every call until then: the yaml may not be there yet."""
        with self._lock:
            if self.plan is not None:
                return True
            if self._stop.is_set():
                return False
            try:
                plan = run_reader.load_plan(self.folder)
            except (run_reader.PlanNotReady, run_reader.PlanError) as e:
                self.message = str(e)
                return False
            self.reader = run_reader.PlaneReader(plan)
            self.progress = Progress(plan, self.reader)
            self.plan = plan
            threading.Thread(
                target=self.progress.run_forever,
                args=(self._stop, self._scan_interval_s),
                name="plate-viewer-scan",
                daemon=True,
            ).start()
            return True

    def close(self) -> None:
        self._stop.set()
        with self._lock:
            if self.reader is not None:
                self.reader.close()

    # ---- answers ----

    def plane(self, q: Dict[str, int]) -> bytes:
        plan = self._plan_for(q)
        well_i, fov = self._fov(q)
        t, c, z = _index(q, "t", plan.nt), _index(q, "c", len(plan.channels)), _index(q, "z", plan.nz)
        step = q.get("step")
        if step not in STEPS:
            raise Refused(400, "step must be 1, 2, 4 or 8")
        plane = self.reader.read(well_i, fov, t, c, z)
        if plane is None:
            raise Refused(404, "not imaged")
        counts, bin_width = run_reader.histogram(plane)
        out = run_reader.bin_mean(plane, step)
        header = {
            "height": out.shape[0],
            "width": out.shape[1],
            "step": step,
            "full_height": plane.shape[0],
            "full_width": plane.shape[1],
            "min": int(plane.min()),
            "max": int(plane.max()),
            "hist": counts,
            "hist_bin": bin_width,
        }
        return framed(header, out)

    def thumbs(self, q: Dict[str, int]) -> bytes:
        plan = self._plan_for(q)
        well_i = _index(q, "well", len(plan.wells))
        t = _index(q, "t", plan.nt)
        layout = self.reader.layout()
        if layout is None:
            raise Refused(404, "nothing imaged yet")
        # A picture is made from the plane's small copy where the run has those, else from the plane itself.
        small_step = layout.small_step or 1
        height, width = layout.height // small_step, layout.width // small_step
        factor = -(-max(height, width) // THUMB_SIZE)
        if factor > 1:
            height, width = height // factor, width // factor
        n_fovs, n_channels = len(plan.wells[well_i].fovs), len(plan.channels)
        out = np.zeros((n_fovs, n_channels, height, width), dtype=np.uint16)
        chosen = []  # per FOV and channel: the z of its picture (the middle plane, or the last one imaged), or -1
        middle = plan.nz // 2
        for fov in range(n_fovs):
            have = self.progress.planes_of(well_i, fov, t)
            row = []
            for c in range(n_channels):
                present = np.flatnonzero(have[c])
                row.append(middle if have[c, middle] else (int(present[-1]) if len(present) else -1))
            chosen.append(row)
        made = self._thumbs_of(
            [(well_i, fov, t, c, z) for fov, row in enumerate(chosen) for c, z in enumerate(row) if z >= 0], layout
        )
        for fov, row in enumerate(chosen):
            for c, z in enumerate(row):
                thumb = made.get((well_i, fov, t, c, z))
                if thumb is None or thumb.shape != (height, width):
                    row[c] = -1
                else:
                    out[fov, c] = thumb
        header = {"height": height, "width": width, "fovs": n_fovs, "channels": n_channels, "z": chosen}
        return framed(header, out)

    def _thumbs_of(self, planes: List[Plane], layout: run_reader.ArrayLayout) -> Dict[Plane, np.ndarray]:
        """The small pictures of these planes (none for a plane that cannot be read). The ones not kept from an
        earlier call are made from the planes' small copies where the run has them, and from the full frames for
        the rest: the same picture either way. Both are read several at a time."""
        small_step = layout.small_step or 1
        frame_bytes = layout.height * layout.width * np.dtype(layout.dtype).itemsize

        def together(most: int, nbytes: int) -> int:
            return max(1, min(most, int(READ_TOGETHER_BYTES // max(1, nbytes))))

        found: Dict[Plane, np.ndarray] = {}
        with self._lock:
            for plane in planes:
                thumb = self._thumbs.get(plane)
                if thumb is not None:
                    self._thumbs.move_to_end(plane)
                    found[plane] = thumb

        def make(read, group_size: int, shrink) -> None:
            missing = [plane for plane in planes if plane not in found]
            for i in range(0, len(missing), group_size):
                group = missing[i : i + group_size]
                made = {
                    plane: run_reader.thumbnail(shrink(frame), THUMB_SIZE)
                    for plane, frame in zip(group, read(group))
                    if frame is not None
                }
                with self._lock:
                    self._thumbs.update(made)
                    while len(self._thumbs) > MAX_THUMBS:
                        self._thumbs.popitem(last=False)
                found.update(made)

        if small_step > 1:
            small_bytes = frame_bytes // (small_step * small_step)
            make(self.reader.read_small_many, together(SMALL_READ_TOGETHER, small_bytes), lambda small: small)
        make(
            self.reader.read_many,
            together(READ_TOGETHER_MAX, frame_bytes),
            lambda frame: run_reader.bin_mean(frame, small_step),
        )
        return found

    def _plan_for(self, q: Dict[str, int]) -> run_reader.RunPlan:
        if not self.ready():
            raise Refused(404, self.message or "the run's plan is not read yet")
        if "run" in q and q["run"] != self.run_id:
            raise Refused(409, "another run is open now")
        return self.plan

    def _fov(self, q: Dict[str, int]) -> Tuple[int, int]:
        well_i = _index(q, "well", len(self.plan.wells))
        return well_i, _index(q, "fov", len(self.plan.wells[well_i].fovs))


def _index(q: Dict[str, int], name: str, size: int) -> int:
    value = q.get(name)
    if value is None or not 0 <= value < size:
        raise Refused(400, f"{name} must be a whole number from 0 to {size - 1}")
    return value


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    viewer: "ViewerServer" = None  # set by ViewerServer

    def log_message(self, *args):  # the page asks twice a second: no access log
        pass

    def _send(self, status: int, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, data: dict) -> None:
        self._send(status, "application/json", json.dumps(data, separators=(",", ":")).encode("utf-8"))

    def _refusal(self) -> Optional[str]:
        host = (self.headers.get("Host") or "").strip().lower()
        name, _, port = host.rpartition(":")
        if name not in LOCAL_HOSTS or port != str(self.server.server_address[1]):
            return f"Host {host!r} is not this server"
        return None

    def do_GET(self):
        try:
            refusal = self._refusal()
            if refusal:
                return self._json(403, {"error": refusal})
            url = urllib.parse.urlsplit(self.path)
            session = self.viewer.session
            if url.path == "/":
                with open(PAGE_PATH, "rb") as f:
                    return self._send(200, "text/html; charset=utf-8", f.read())
            if url.path == "/api/plan":
                return self._json(200, self.viewer.plan_answer())
            if url.path == "/api/progress":
                return self._json(200, self.viewer.progress_answer(_numbers(url.query).get("since", 0)))
            if url.path in ("/api/plane", "/api/thumbs"):
                if session is None:
                    raise Refused(404, "no run is open")
                q = _numbers(url.query)
                body = session.plane(q) if url.path == "/api/plane" else session.thumbs(q)
                return self._send(200, "application/octet-stream", body)
            return self._json(404, {"error": "no such address"})
        except Refused as e:
            self._json(e.status, {"error": str(e)})
        except ConnectionError:
            pass  # the page went away while it was being answered (on Windows: WinError 10053 or 10054)
        except Exception as e:
            log.exception("answering %s failed", self.path)
            try:
                self._json(500, {"error": f"{type(e).__name__}: {e}"})
            except OSError:
                pass


def _numbers(query: str) -> Dict[str, int]:
    """The query's whole-number values; anything else makes the request a bad one."""
    out: Dict[str, int] = {}
    for name, value in urllib.parse.parse_qsl(query, keep_blank_values=True):
        try:
            out[name] = int(value)
        except ValueError:
            raise Refused(400, f"{name} must be a whole number") from None
    return out


def reuses_address(platform: str = sys.platform) -> bool:
    """Whether the listening socket sets SO_REUSEADDR. On Windows that option lets a second server bind a port
    that is in use, and both then get requests; without it the second bind fails and a free port is taken.
    Elsewhere it only allows a port to be used again right after its server has closed."""
    return platform != "win32"


class _Httpd(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = reuses_address()

    def handle_error(self, request, client_address):
        # A browser closes connections it no longer needs. On Windows the server sees that as an error where
        # elsewhere it mostly reads the end of the input; it is not a fault, so no traceback is printed for it.
        if isinstance(sys.exc_info()[1], ConnectionError):
            return
        super().handle_error(request, client_address)


class ViewerServer:
    """The server and the run it shows. open_run() may be called again with another folder at any time."""

    def __init__(self, port: int = DEFAULT_PORT, scan_interval_s: float = 0.5):
        handler = type("Handler", (_Handler,), {"viewer": self})
        try:
            self._httpd = _Httpd(("127.0.0.1", port), handler)
        except OSError:  # the port is taken (another viewer, or anything else): any free one will do
            self._httpd = _Httpd(("127.0.0.1", 0), handler)
        self._scan_interval_s = scan_interval_s
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._run_id = 0
        self._id = secrets.token_hex(4)  # in every answer: a page left open sees when the viewer was started again
        self._page_seen: Optional[float] = None
        self.session: Optional[RunSession] = None

    @property
    def port(self) -> int:
        return self._httpd.server_address[1]

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/"

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._httpd.serve_forever, kwargs={"poll_interval": 0.05}, name="plate-viewer-http", daemon=True
        )
        self._thread.start()

    def open_run(self, folder: str) -> None:
        with self._lock:
            old = self.session
            self._run_id += 1
            self.session = RunSession(self._run_id, folder, self._scan_interval_s)
        if old is not None:
            old.close()
        self.session.ready()

    def seconds_since_page_seen(self) -> float:
        """How long ago a page last asked for progress (very long when none ever did)."""
        return float("inf") if self._page_seen is None else time.monotonic() - self._page_seen

    def plan_answer(self) -> dict:
        session = self.session
        if session is None:
            return self._answer(0, False, message="No run is open.")
        if not session.ready():
            return self._answer(session.run_id, False, message=session.message, folder=session.folder)
        return self._answer(session.run_id, True, **session.plan.to_json())

    def progress_answer(self, since: int) -> dict:
        self._page_seen = time.monotonic()
        session = self.session
        if session is None:
            return self._answer(0, False, message="No run is open.")
        if not session.ready():
            return self._answer(session.run_id, False, message=session.message)
        return self._answer(session.run_id, True, **session.progress.snapshot(since))

    def _answer(self, run_id: int, ready: bool, **rest) -> dict:
        return {"server": self._id, "run_id": run_id, "ready": ready, **rest}

    def close(self) -> None:
        if self._thread is not None:
            self._httpd.shutdown()
            self._thread.join(timeout=5)
        self._httpd.server_close()
        if self.session is not None:
            self.session.close()
