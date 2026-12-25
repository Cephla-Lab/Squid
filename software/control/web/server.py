"""The web server inside Squid: an index of workflows, and each workflow's page and API.

Standard library only, so installing Squid needs nothing more for it. It listens on this computer alone unless
it is told otherwise (WEB_SERVER_HOST), and it refuses:

- requests whose Host header names another site, while it listens on this computer alone (a web page elsewhere
  cannot reach it by pointing its own name at 127.0.0.1);
- commands (POST) without the token that only the pages it serves carry (a web page elsewhere cannot read them,
  so it cannot send commands from the user's browser).

Opened to the network, anyone who can load a page can send its commands: the token then only keeps other
websites out, not other people.
"""

import hmac
import html
import json
import os
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional, Sequence
from urllib.parse import parse_qs, urlsplit

import squid.logging

_log = squid.logging.get_logger(__name__)

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
TOKEN_HEADER = "X-Squid-Token"
MAX_BODY_BYTES = 1_000_000
# A workflow's page counts as open in a browser for this long after it last asked for its state. A page in the
# foreground asks every few seconds; browsers slow one in a tab out of sight for minutes down to once a minute.
PAGE_OPEN_S = 90.0
_LOCAL_NAMES = ("127.0.0.1", "localhost", "::1")
_STATIC_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".ico": "image/x-icon",
}


class WorkflowError(Exception):
    """A request that cannot be done, with the reason for the person at the page."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


class Response:
    """An answer that is not JSON (a picture, a file)."""

    def __init__(self, body: bytes, content_type: str, status: int = 200):
        self.body, self.content_type, self.status = body, content_type, status


class Workflow:
    """One kind of workflow: its page (static_dir, with an index.html) and what the page asks and commands.

    get() answers questions and must change nothing: it is open to any page on this computer. post() carries
    out commands and is only reached with the server's token. Both return something JSON can hold, or a
    Response, and raise WorkflowError to refuse.
    """

    name = ""  # in the address: /w/<name>/
    title = ""
    description = ""
    static_dir = ""

    def get(self, endpoint: str, query: Dict[str, str]) -> Any:
        raise WorkflowError(f"No such question: {endpoint}", 404)

    def post(self, endpoint: str, body: dict) -> Any:
        raise WorkflowError(f"No such command: {endpoint}", 404)


def _static_file(folder: str, relative: str) -> Optional[Response]:
    """A file of a static folder, or None: outside the folder, not there, or not a kind of file pages use."""
    root = os.path.realpath(folder)
    path = os.path.realpath(os.path.join(root, relative))
    if os.path.commonpath([root, path]) != root or not os.path.isfile(path):
        return None
    content_type = _STATIC_TYPES.get(os.path.splitext(path)[1].lower())
    if content_type is None:
        return None
    with open(path, "rb") as f:
        return Response(f.read(), content_type)


class WebServer:
    def __init__(self, workflows: Sequence[Workflow], host: str = "127.0.0.1", port: int = 5080):
        self._log = squid.logging.get_logger(self.__class__.__name__)
        self.workflows: Dict[str, Workflow] = {w.name: w for w in workflows}
        self.host, self.port = host, port
        self.token = secrets.token_urlsafe(24)
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._pages: Dict[tuple, float] = {}  # (workflow, the id a page gave itself): when it last asked
        self._before_close: List[Callable[[], Any]] = []
        self._pages_lock = threading.Lock()

    @property
    def local_only(self) -> bool:
        return self.host in _LOCAL_NAMES

    @property
    def url(self) -> str:
        shown = "127.0.0.1" if self.host in ("0.0.0.0", "", "::") else self.host
        return f"http://{shown}:{self.port}/"

    def is_running(self) -> bool:
        return self._httpd is not None

    def start(self) -> None:
        if self._httpd is not None:
            return
        server = self

        class Handler(_Handler):
            web = server

        self._httpd = _QuietServer((self.host, self.port), Handler)
        self._httpd.daemon_threads = True
        self.port = self._httpd.server_address[1]  # the one given, when asked for port 0
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True, name="SquidWebServer")
        self._thread.start()
        self._log.info(f"Web workflows at {self.url}" + ("" if self.local_only else " (open to the network)"))

    def on_close(self, function: Callable[[], Any]) -> None:
        """Call function() when Squid closes (close()), before its microscope is let go: for a workflow to
        refuse what comes after and to wait for what it has under way on the microscope."""
        self._before_close.append(function)

    def close(self) -> None:
        """Squid is closing. Call it before anything of the microscope is closed: no new request is taken,
        then every workflow ends what it has under way (on_close). stop() alone leaves a request that is being
        answered to go on, which is right when only the pages are turned off."""
        self.stop()
        for function in self._before_close:
            try:
                function()
            except Exception:
                self._log.exception("A web workflow could not end what it was doing")

    def stop(self) -> None:
        httpd, self._httpd = self._httpd, None
        if httpd is None:
            return
        httpd.shutdown()
        httpd.server_close()
        with self._pages_lock:
            self._pages.clear()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        self._log.info("Web workflows stopped")

    # ------------------------------------------------------------------ what the handler asks

    def page_seen(self, workflow: str, page: str) -> None:
        """A page of this workflow, open in a browser, has just asked for its state."""
        now = time.monotonic()
        with self._pages_lock:
            for key in [k for k, seen in self._pages.items() if now - seen > PAGE_OPEN_S]:
                del self._pages[key]
            if (workflow, page[:64]) in self._pages or len(self._pages) < 256:
                self._pages[(workflow, page[:64])] = now

    def page_closed(self, workflow: str, page: str) -> None:
        """A page says it is being closed (or reloaded: it then says it is open again)."""
        with self._pages_lock:
            self._pages.pop((workflow, page[:64]), None)

    def page_open(self, workflow: Optional[str] = None) -> bool:
        """Whether a page of this workflow (of any, without a name) is open in a browser, as far as it has said."""
        now = time.monotonic()
        with self._pages_lock:
            return any(
                now - seen <= PAGE_OPEN_S and (workflow is None or name == workflow)
                for (name, _page), seen in self._pages.items()
            )

    def host_allowed(self, host_header: Optional[str]) -> bool:
        if not self.local_only:
            return True
        name = (host_header or "").strip().lower()
        if name.startswith("["):  # [::1]:5080
            name = name[1 : name.find("]")] if "]" in name else name
        else:
            name = name.rsplit(":", 1)[0] if ":" in name else name
        return name in _LOCAL_NAMES

    def token_ok(self, given: Optional[str]) -> bool:
        return bool(given) and hmac.compare_digest(given.encode(), self.token.encode())

    def index_page(self) -> Response:
        items = "\n".join(
            f'<li><a href="/w/{html.escape(w.name)}/"><span class="wf-title">{html.escape(w.title)}</span>'
            f'<span class="wf-text">{html.escape(w.description)}</span></a></li>'
            for w in self.workflows.values()
        )
        with open(os.path.join(STATIC_DIR, "index.html"), encoding="utf-8") as f:
            page = f.read().replace("<!--workflows-->", items)
        return Response(page.encode("utf-8"), _STATIC_TYPES[".html"])

    def workflow_page(self, workflow: Workflow) -> Optional[Response]:
        page = _static_file(workflow.static_dir, "index.html")
        if page is None:
            return None
        # The token rides in the page: only a page this server served can send commands.
        body = page.body.replace(b"<!--squid-token-->", f'<meta name="squid-token" content="{self.token}">'.encode())
        return Response(body, page.content_type)


class _QuietServer(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        """A browser that went away in the middle of a request (a closed tab) is not an error to print."""
        import sys

        if isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            return
        super().handle_error(request, client_address)


class _Handler(BaseHTTPRequestHandler):
    web: WebServer
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):  # noqa: A002 - the base class's name
        _log.debug("web: " + format % args)

    # ------------------------------------------------------------------ answers

    def _send(self, response: Response) -> None:
        self.send_response(response.status)
        self.send_header("Content-Type", response.content_type)
        self.send_header("Content-Length", str(len(response.body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(response.body)

    def _send_json(self, value: Any, status: int = 200) -> None:
        body = json.dumps(value, allow_nan=False, default=str).encode("utf-8")
        self._send(Response(body, "application/json; charset=utf-8", status))

    def _refuse(self, status: int, message: str) -> None:
        self._send_json({"error": message}, status)

    def _answer(self, call) -> None:
        try:
            result = call()
        except WorkflowError as e:
            self._refuse(e.status, str(e))
            return
        except Exception as e:
            _log.exception(f"web: {self.command} {self.path} failed")
            self._refuse(500, f"Squid could not do that: {e}")
            return
        if isinstance(result, Response):
            self._send(result)
        else:
            self._send_json(_json_safe(result))

    # ------------------------------------------------------------------ requests

    def _route(self) -> Optional[List[str]]:
        """The path's parts, after the checks every request gets; None when it was refused."""
        if not self.web.host_allowed(self.headers.get("Host")):
            self._refuse(403, "This address is not this computer's: open the page as http://127.0.0.1")
            return None
        return [part for part in urlsplit(self.path).path.split("/") if part]

    def do_GET(self):  # noqa: N802 - the base class's name
        parts = self._route()
        if parts is None:
            return
        query = {k: v[-1] for k, v in parse_qs(urlsplit(self.path).query).items()}
        if not parts:
            self._send(self.web.index_page())
            return
        if parts[0] == "static" and len(parts) > 1:
            found = _static_file(STATIC_DIR, "/".join(parts[1:]))
        elif parts[0] == "w" and len(parts) >= 2 and parts[1] in self.web.workflows:
            workflow = self.web.workflows[parts[1]]
            if len(parts) == 2:
                if not urlsplit(self.path).path.endswith("/"):  # so the page's relative addresses hold
                    self.send_response(308)
                    self.send_header("Location", f"/w/{workflow.name}/")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                found = self.web.workflow_page(workflow)
            elif parts[2] == "static" and len(parts) > 3:
                found = _static_file(workflow.static_dir, "/".join(parts[3:]))
            elif parts[2] == "api" and len(parts) == 4:
                if parts[3] == "state" and query.get("page"):
                    self.web.page_seen(workflow.name, query["page"])
                self._answer(lambda: workflow.get(parts[3], query))
                return
            else:
                found = None
        else:
            found = None
        if found is None:
            self._refuse(404, "Nothing at this address")
        else:
            self._send(found)

    do_HEAD = do_GET  # noqa: N815

    def do_POST(self):  # noqa: N802
        parts = self._route()
        if parts is None:
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY_BYTES:
            self.close_connection = True
            self._refuse(413, "The request is too large")
            return
        raw = self.rfile.read(length) if length else b""
        if not self.web.token_ok(self.headers.get(TOKEN_HEADER)):
            self._refuse(403, "This page is out of date: reload it")
            return
        if len(parts) != 4 or parts[0] != "w" or parts[2] != "api" or parts[1] not in self.web.workflows:
            self._refuse(404, "Nothing at this address")
            return
        try:
            body = json.loads(raw.decode("utf-8")) if raw else {}
            if not isinstance(body, dict):
                raise ValueError("not an object")
        except (ValueError, UnicodeDecodeError):
            self._refuse(400, "The request is not valid JSON")
            return
        workflow = self.web.workflows[parts[1]]
        if parts[3] == "closed":
            self.web.page_closed(workflow.name, str(body.get("page", "")))
            self._send_json({"ok": True})
            return
        self._answer(lambda: workflow.post(parts[3], body))


def _json_safe(value: Any) -> Any:
    """NaN and infinity are not JSON: they become null."""
    if isinstance(value, float):
        return value if value == value and value not in (float("inf"), float("-inf")) else None
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return value
