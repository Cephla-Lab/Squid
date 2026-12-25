"""The plate viewer's local web server (127.0.0.1 only).

GET /                      the page
GET /api/plan              the open run's plan, or {"ready": false, "message": ...}
GET /api/progress?since=N  what the scan has found; the visits whose count changed after revision N
                           (&hidden=1 from a page that is not on screen)
GET /api/plane?...         one plane as 16-bit values, whole or averaged down, with its histogram
GET /api/thumbs?...        thumbnails of every FOV of a well at a time point
GET /api/fovs?...&fovs=0-3-4   one plane of several FOVs of a well, averaged down, for the whole well in the image
                           (&layer=N: of that layer, not of the open run)
GET /api/layers            runs at other objectives beside the open one that cover some of its wells
GET /api/layer?layer=N     the plan of one of those, and how its images are placed on the open run's

Every request must name this server in its Host header (127.0.0.1 or localhost, this port), so a page of
another site that resolves its own name to 127.0.0.1 (DNS rebinding) is refused. Only GET is answered and no
request changes anything. Planes are asked for by their indexes in the plan, and layers by the numbers /api/layers
gave them, never by a path.

A plane, thumbnail or FOVs answer is: a uint32 (little endian) with the length of a JSON header, the header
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
WELL_STEPS = (1, 2, 4, 8, 16, 32, 64)  # of the whole well: a well of many FOVs is seen from further away
LAYERS_LOOKED_AT = 60  # runs beside the open one whose plans are read to find layers, nearest in time first
LAYERS_OPEN = 4  # layers whose arrays are kept open
FOVS_MOST_BYTES = 64e6  # the most pixels one answer of /api/fovs holds; the page asks for far less
THUMB_SIZE = 64
MAX_THUMBS = 8000
# The full frames behind a well's thumbnails are read several at a time (one after another, a well of
# 13 FOVs and 5 channels took over a second). No more at a time than this, and than fit in this much memory.
READ_TOGETHER_MAX = 16
READ_TOGETHER_BYTES = 128e6
# A run can hold previews (Squid writes the middle z plane and the max over z of every stack 8 times smaller):
# the thumbnails are then made from those, up to this many at a time (and no more than fit in the same memory).
PREVIEW_READ_TOGETHER = 256
MIP = -1  # in the place of z in the key of a kept picture: the stack's max projection
PAGE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "page.html")

Plane = Tuple[int, int, int, int, int]  # well, fov, t, c, z
Stack = Tuple[int, int, int, int]  # well, fov, t, c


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
        self._layer_lock = threading.Lock()
        self._layer_plans: Dict[int, run_reader.RunPlan] = {}  # by the number given to the page
        self._layer_sessions: "OrderedDict[int, RunSession]" = OrderedDict()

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
        with self._layer_lock:
            for layer in self._layer_sessions.values():
                layer.close()
            self._layer_sessions.clear()

    # ---- layers ----

    def layers(self, q: Dict[str, int]) -> dict:
        """The runs in the same folder, at another objective, that image some place of this run's wells. By stage
        position only: whether it was the same plate, and whether it was moved between the runs, is not known."""
        plan = self._plan_for(q)
        layout = self.reader.layout()
        if layout is None or not plan.pixel_size_um > 0:
            return {"layers": []}
        out = []
        with self._layer_lock:
            numbers = {p.folder: n for n, p in self._layer_plans.items()}
            for folder, saved in run_reader.runs_beside(self.folder, LAYERS_LOOKED_AT):
                number = numbers.get(folder)
                try:
                    other = run_reader.load_plan(folder) if number is None else self._layer_plans[number]
                except (run_reader.PlanNotReady, run_reader.PlanError):
                    continue
                if other.objective == plan.objective or not other.pixel_size_um > 0:
                    continue
                frame = run_reader.PlaneReader(other).layout()
                if frame is None:
                    continue
                wells = run_reader.shared_wells(plan, _frame_mm(plan, layout), other, _frame_mm(other, frame))
                if not wells:
                    continue
                if number is None:
                    number = len(self._layer_plans) + 1
                    self._layer_plans[number] = other
                why = run_reader.shift_between(plan, other)[1]
                out.append(
                    {
                        "layer": number,
                        "name": other.name,
                        "objective": other.objective,
                        "saved": saved,
                        "wells": wells,
                        "not_aligned": why,  # "" where the recorded offsets line the two up
                    }
                )
        return {"layers": out}

    def layer(self, q: Dict[str, int]) -> dict:
        session = self.layer_session(q)
        layout = session.reader.layout()
        shift, why = run_reader.shift_between(self.plan, session.plan)
        return {
            **session.plan.to_json(),
            "layer": q["layer"],
            "frame": {"height": layout.height, "width": layout.width, "dtype": layout.dtype},
            "shift_um": list(shift),
            "not_aligned": why,
        }

    def layer_session(self, q: Dict[str, int]) -> "RunSession":
        self._plan_for(q)
        with self._layer_lock:
            number = q.get("layer")
            if number not in self._layer_plans:
                raise Refused(404, "no such layer")
            session = self._layer_sessions.get(number)
            if session is None:
                # A layer is a run of its own, only read: no scan of its files, so it is not followed while it is saved.
                session = RunSession(self.run_id, self._layer_plans[number].folder, self._scan_interval_s)
                session.plan = self._layer_plans[number]
                session.reader = run_reader.PlaneReader(session.plan)
                if session.reader.layout() is None:
                    raise Refused(404, "the layer's images are not there any more")
                self._layer_sessions[number] = session
            self._layer_sessions.move_to_end(number)
            while len(self._layer_sessions) > LAYERS_OPEN:
                self._layer_sessions.popitem(last=False)[1].close()
            return session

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

    def fovs(self, q: Dict[str, int], fovs: List[int]) -> bytes:
        """The plane (t, c, z) of these FOVs of a well, step x step pixels averaged. The page puts them at their
        stage positions, so nothing is stitched or stored here. From step 8 on the middle z plane comes from the
        previews where the run has them; everything else is made from the full planes."""
        plan = self._plan_for(q)
        well_i = _index(q, "well", len(plan.wells))
        t, c, z = _index(q, "t", plan.nt), _index(q, "c", len(plan.channels)), _index(q, "z", plan.nz)
        n_fovs, step = len(plan.wells[well_i].fovs), q.get("step")
        if step not in WELL_STEPS:
            raise Refused(400, "step must be 1, 2, 4, 8, 16, 32 or 64")
        if not fovs or len(set(fovs)) != len(fovs) or not all(0 <= fov < n_fovs for fov in fovs):
            raise Refused(400, f"fovs must be different whole numbers from 0 to {n_fovs - 1}, with - between them")
        layout = self.reader.layout()
        if layout is None:
            raise Refused(404, "nothing imaged yet")
        height, width = layout.height // step, layout.width // step
        if not height or not width:
            raise Refused(400, "the images are smaller than one step")
        if len(fovs) > 1 and len(fovs) * height * width * 2 > FOVS_MOST_BYTES:
            raise Refused(400, "too many FOVs for one answer at this step")
        out = np.zeros((len(fovs), height, width), dtype=np.uint16)
        imaged = [False] * len(fovs)

        def take(places: List[int], frames, by: int) -> None:
            for place, frame in zip(places, frames):
                if frame is not None:
                    small = run_reader.bin_mean(frame, by)
                    if small.shape == (height, width):
                        out[place], imaged[place] = small, True

        previews = layout.preview_step
        if previews and z == plan.nz // 2 and step % previews == 0:
            places = list(range(len(fovs)))
            stacks = [(well_i, fov, t, c) for fov in fovs]
            take(places, self.reader.read_previews(run_reader.PREVIEW_MIDDLE, stacks), step // previews)
        left = [place for place in range(len(fovs)) if not imaged[place]]
        together = self._together(READ_TOGETHER_MAX, layout.height * layout.width * np.dtype(layout.dtype).itemsize)
        for i in range(0, len(left), together):
            places = left[i : i + together]
            take(places, self.reader.read_many([(well_i, fovs[place], t, c, z) for place in places]), step)
        eight_bit = np.dtype(layout.dtype) == np.uint8
        pixels = out[imaged]
        counts, bin_width = run_reader.histogram(pixels.astype(np.uint8) if eight_bit else pixels)
        header = {
            "height": height,
            "width": width,
            "step": step,
            "fovs": fovs,
            "imaged": imaged,
            "hist": counts,  # of the averaged pixels of all these FOVs
            "hist_bin": bin_width,
        }
        return framed(header, out)

    def thumbs(self, q: Dict[str, int]) -> bytes:
        plan = self._plan_for(q)
        well_i = _index(q, "well", len(plan.wells))
        t = _index(q, "t", plan.nt)
        if q.get("mip", 0) not in (0, 1):
            raise Refused(400, "mip must be 0 or 1")
        layout = self.reader.layout()
        if layout is None:
            raise Refused(404, "nothing imaged yet")
        # A picture is made from a preview where the run has those, else from a plane: the same size either way.
        step = layout.preview_step or 1
        height, width = layout.height // step, layout.width // step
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
        imaged = [(fov, c, z) for fov, row in enumerate(chosen) for c, z in enumerate(row) if z >= 0]
        # The max projection where it is asked for and there: a stack still being imaged, or one whose max
        # projection is missing, is shown by its plane as above.
        mips: Dict[Stack, np.ndarray] = {}
        if q.get("mip") and layout.preview_mip:
            mips = self._mips_of([(well_i, fov, t, c) for fov, c, _ in imaged], layout)
        made = self._thumbs_of(
            [(well_i, fov, t, c, z) for fov, c, z in imaged if (well_i, fov, t, c) not in mips], layout
        )
        is_mip = [[False] * n_channels for _ in range(n_fovs)]
        for fov, c, z in imaged:
            thumb = mips.get((well_i, fov, t, c))
            is_mip[fov][c] = thumb is not None
            if thumb is None:
                thumb = made.get((well_i, fov, t, c, z))
            if thumb is None or thumb.shape != (height, width):
                chosen[fov][c], is_mip[fov][c] = -1, False
            else:
                out[fov, c] = thumb
        header = {
            "height": height,
            "width": width,
            "fovs": n_fovs,
            "channels": n_channels,
            "z": chosen,
            "mip": is_mip,  # per FOV and channel: its picture is the max projection
            "mip_available": layout.preview_mip,  # the run has max projections
        }
        return framed(header, out)

    def _kept(self, keys: List[Plane]) -> Dict[Plane, np.ndarray]:
        """The pictures kept from earlier calls, by key: a plane, or a stack with MIP in the place of z."""
        found: Dict[Plane, np.ndarray] = {}
        with self._lock:
            for key in keys:
                thumb = self._thumbs.get(key)
                if thumb is not None:
                    self._thumbs.move_to_end(key)
                    found[key] = thumb
        return found

    def _make(self, keys: List[Plane], read, group_size: int, shrink) -> Dict[Plane, np.ndarray]:
        """Pictures of the keys, read group_size at a time and kept: read(keys) gives each one's frame or None."""
        found: Dict[Plane, np.ndarray] = {}
        for i in range(0, len(keys), group_size):
            group = keys[i : i + group_size]
            made = {
                key: run_reader.thumbnail(shrink(frame), THUMB_SIZE)
                for key, frame in zip(group, read(group))
                if frame is not None
            }
            with self._lock:
                self._thumbs.update(made)
                while len(self._thumbs) > MAX_THUMBS:
                    self._thumbs.popitem(last=False)
            found.update(made)
        return found

    @staticmethod
    def _together(most: int, nbytes: int) -> int:
        return max(1, min(most, int(READ_TOGETHER_BYTES // max(1, nbytes))))

    @staticmethod
    def _preview_bytes(layout: run_reader.ArrayLayout) -> int:
        step = layout.preview_step
        return (layout.height // step) * (layout.width // step) * np.dtype(layout.dtype).itemsize

    def _mips_of(self, stacks: List[Stack], layout: run_reader.ArrayLayout) -> Dict[Stack, np.ndarray]:
        """The thumbnails of these stacks' max projections: none for a stack that has none."""
        keys = [(*stack, MIP) for stack in stacks]
        found = self._kept(keys)
        found.update(
            self._make(
                [key for key in keys if key not in found],
                lambda group: self.reader.read_previews(run_reader.PREVIEW_MIP, [key[:4] for key in group]),
                self._together(PREVIEW_READ_TOGETHER, self._preview_bytes(layout)),
                lambda preview: preview,
            )
        )
        return {key[:4]: thumb for key, thumb in found.items()}

    def _thumbs_of(self, planes: List[Plane], layout: run_reader.ArrayLayout) -> Dict[Plane, np.ndarray]:
        """The thumbnails of these planes (none for a plane that cannot be read). The ones not kept from an
        earlier call are made from the middle planes' previews where the run has them, and from the full frames
        for the rest: the same picture either way. Both are read several at a time."""
        step = layout.preview_step or 1
        found = self._kept(planes)
        if step > 1:
            middle = self.plan.nz // 2
            found.update(
                self._make(
                    [plane for plane in planes if plane not in found and plane[4] == middle],
                    lambda group: self.reader.read_previews(run_reader.PREVIEW_MIDDLE, [plane[:4] for plane in group]),
                    self._together(PREVIEW_READ_TOGETHER, self._preview_bytes(layout)),
                    lambda preview: preview,
                )
            )
        frame_bytes = layout.height * layout.width * np.dtype(layout.dtype).itemsize
        found.update(
            self._make(
                [plane for plane in planes if plane not in found],
                self.reader.read_many,
                self._together(READ_TOGETHER_MAX, frame_bytes),
                lambda frame: run_reader.bin_mean(frame, step),
            )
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


def _frame_mm(plan: run_reader.RunPlan, layout: run_reader.ArrayLayout) -> Tuple[float, float]:
    return layout.width * plan.pixel_size_um / 1000.0, layout.height * plan.pixel_size_um / 1000.0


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
                q = _numbers(url.query)
                return self._json(200, self.viewer.progress_answer(q.get("since", 0), bool(q.get("hidden"))))
            if url.path in ("/api/plane", "/api/thumbs"):
                if session is None:
                    raise Refused(404, "no run is open")
                q = _numbers(url.query)
                body = session.plane(q) if url.path == "/api/plane" else session.thumbs(q)
                return self._send(200, "application/octet-stream", body)
            if url.path == "/api/fovs":
                if session is None:
                    raise Refused(404, "no run is open")
                query, fovs = _fov_list(url.query)
                q = _numbers(query)
                of = session.layer_session(q) if "layer" in q else session
                return self._send(200, "application/octet-stream", of.fovs(q, fovs))
            if url.path in ("/api/layers", "/api/layer"):
                if session is None:
                    raise Refused(404, "no run is open")
                q = _numbers(url.query)
                return self._json(200, session.layers(q) if url.path == "/api/layers" else session.layer(q))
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


def _fov_list(query: str) -> Tuple[str, List[int]]:
    """(the query without its fovs value, the FOVs that value names): "well=0&fovs=0-3-4" -> ("well=0", [0, 3, 4])."""
    pairs = urllib.parse.parse_qsl(query, keep_blank_values=True)
    named = [value for name, value in pairs if name == "fovs"]
    try:
        fovs = [int(n) for n in named[0].split("-")] if len(named) == 1 else []
    except ValueError:
        raise Refused(400, "fovs must be whole numbers with - between them") from None
    return urllib.parse.urlencode([pair for pair in pairs if pair[0] != "fovs"]), fovs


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
        self._page_shown: Optional[float] = None  # when a page that is on screen last asked for progress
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

    def seconds_since_page_shown(self) -> float:
        """How long ago a page that is on screen last asked for progress (very long when none ever did). A page
        says so itself when it is not: its window is covered or minimised, or it is a tab in the background."""
        return float("inf") if self._page_shown is None else time.monotonic() - self._page_shown

    def plan_answer(self) -> dict:
        session = self.session
        if session is None:
            return self._answer(0, False, message="No run is open.")
        if not session.ready():
            return self._answer(session.run_id, False, message=session.message, folder=session.folder)
        return self._answer(session.run_id, True, **session.plan.to_json())

    def progress_answer(self, since: int, page_hidden: bool = False) -> dict:
        if not page_hidden:
            self._page_shown = time.monotonic()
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
