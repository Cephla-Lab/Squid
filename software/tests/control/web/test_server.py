"""The web server: what it serves, and what it refuses."""

import json
import os
import struct
import time
import urllib.error
import urllib.request

import pytest

from control.web.server import TOKEN_HEADER, Response, WebServer, Workflow, WorkflowError


class _Echo(Workflow):
    name = "echo"
    title = "Echo <test>"
    description = "Says what it was told."

    def __init__(self, static_dir):
        self.static_dir = str(static_dir)
        self.commands = []

    def get(self, endpoint, query):
        if endpoint == "state":
            return {"ok": True}
        if endpoint == "hello":
            return {"hello": query.get("name", "you"), "nan": float("nan")}
        if endpoint == "picture":
            return Response(b"\xff\xd8", "image/jpeg")
        if endpoint == "broken":
            raise RuntimeError("boom")
        return super().get(endpoint, query)

    def post(self, endpoint, body):
        if endpoint == "do":
            self.commands.append(body)
            return {"done": body}
        if endpoint == "refuse":
            raise WorkflowError("Not now.", 409)
        return super().post(endpoint, body)


@pytest.fixture
def served(tmp_path):
    (tmp_path / "index.html").write_text("<html><head><!--squid-token--></head><body>echo</body></html>")
    (tmp_path / "page.js").write_text("// js")
    (tmp_path / "secret.txt").write_text("not a page file")
    workflow = _Echo(tmp_path)
    server = WebServer([workflow], port=0)
    server.start()
    yield server, workflow
    server.stop()


def _request(server, path, method="GET", body=None, headers=None):
    request = urllib.request.Request(
        f"http://127.0.0.1:{server.port}{path}",
        method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers=headers or {},
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, response.headers, response.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read()


def test_the_index_lists_the_workflows(served):
    server, _ = served
    status, headers, body = _request(server, "/")
    assert status == 200 and headers["Content-Type"].startswith("text/html")
    assert b'href="/w/echo/"' in body and b"Echo &lt;test&gt;" in body  # titles are escaped


def test_a_workflow_page_carries_the_token_and_its_files_are_served(served):
    server, _ = served
    status, _, body = _request(server, "/w/echo/")
    assert status == 200 and f'content="{server.token}"'.encode() in body
    assert _request(server, "/w/echo/static/page.js")[2] == b"// js"
    assert _request(server, "/static/squid.css")[0] == 200


@pytest.mark.parametrize(
    "path",
    [
        "/w/echo/static/secret.txt",
        "/w/echo/static/../../server.py",
        "/w/echo/static/%2e%2e/x.js",
        "/w/none/",
        "/nothing",
    ],
)
def test_what_is_not_a_page_file_is_not_served(served, path):
    assert _request(served[0], path)[0] == 404


def test_questions_are_answered_as_json(served):
    server, _ = served
    status, headers, body = _request(server, "/w/echo/api/hello?name=Ada")
    assert status == 200 and headers["Cache-Control"] == "no-store"
    assert json.loads(body) == {"hello": "Ada", "nan": None}  # NaN is not JSON
    assert _request(server, "/w/echo/api/picture")[1]["Content-Type"] == "image/jpeg"
    assert _request(server, "/w/echo/api/unknown")[0] == 404
    status, _, body = _request(server, "/w/echo/api/broken")
    assert status == 500 and "boom" in json.loads(body)["error"]


def test_the_server_knows_whether_a_workflows_page_is_open_in_a_browser(served, monkeypatch):
    import control.web.server as web_server

    server, _ = served
    assert not server.page_open() and not server.page_open("echo")
    _request(server, "/w/echo/api/state")  # something else asking for the state (a script): not a page
    assert not server.page_open("echo")

    _request(server, "/w/echo/api/state?page=tab-1")  # a page says which one it is with every poll
    _request(server, "/w/echo/api/state?page=tab-2")
    assert server.page_open() and server.page_open("echo") and not server.page_open("other")

    # a page says when it is closed, which takes the token like every command
    assert _request(server, "/w/echo/api/closed", "POST", {"page": "tab-1"})[0] == 403
    for page in ("tab-1", "tab-2"):
        assert server.page_open("echo")
        assert _request(server, "/w/echo/api/closed", "POST", {"page": page}, {TOKEN_HEADER: server.token})[0] == 200
    assert not server.page_open("echo")

    # and one that went without saying so (the browser was closed) is forgotten after a while
    _request(server, "/w/echo/api/state?page=tab-3")
    assert server.page_open("echo")
    now = web_server.time.monotonic()
    monkeypatch.setattr(web_server.time, "monotonic", lambda: now + web_server.PAGE_OPEN_S + 1)
    assert not server.page_open("echo")
    monkeypatch.undo()

    _request(server, "/w/echo/api/state?page=tab-4")
    server.stop()  # no pages of a server that is off
    assert not server.page_open()


def test_a_browser_that_goes_away_mid_request_is_not_printed_as_an_error(served, capsys):
    import socket

    server, _ = served
    with socket.create_connection(("127.0.0.1", server.port)) as s:
        # closing sends a reset, as a killed browser does
        s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("hh" if os.name == "nt" else "ii", 1, 0))
        s.sendall(b"POST /w/echo/api/do HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 100\r\n\r\n{")
    assert _request(server, "/w/echo/api/hello")[0] == 200  # still serving
    time.sleep(0.3)
    assert "Traceback" not in capsys.readouterr().err


def test_a_command_needs_the_token(served):
    server, workflow = served
    assert _request(server, "/w/echo/api/do", "POST", {"a": 1})[0] == 403
    assert _request(server, "/w/echo/api/do", "POST", {"a": 1}, {TOKEN_HEADER: "guess"})[0] == 403
    assert workflow.commands == []

    status, _, body = _request(server, "/w/echo/api/do", "POST", {"a": 1}, {TOKEN_HEADER: server.token})
    assert status == 200 and json.loads(body) == {"done": {"a": 1}} and workflow.commands == [{"a": 1}]


def test_a_refused_command_says_why(served):
    server, _ = served
    status, _, body = _request(server, "/w/echo/api/refuse", "POST", {}, {TOKEN_HEADER: server.token})
    assert status == 409 and json.loads(body) == {"error": "Not now."}
    assert _request(server, "/w/echo/api/do", "POST", [1, 2], {TOKEN_HEADER: server.token})[0] == 400


def test_a_request_under_another_sites_name_is_refused_on_a_local_server(served):
    server, workflow = served
    # A page elsewhere that points its own name at 127.0.0.1 reaches the server, but under its own name.
    status, _, body = _request(server, "/w/echo/api/hello", headers={"Host": "evil.example:5080"})
    assert status == 403 and "127.0.0.1" in json.loads(body)["error"]
    assert _request(server, "/w/echo/api/hello", headers={"Host": f"localhost:{server.port}"})[0] == 200


def test_a_server_opened_to_the_network_takes_any_name_but_still_wants_the_token():
    server = WebServer([], host="0.0.0.0", port=0)
    assert not server.local_only and server.host_allowed("microscope-3:5080")
    assert not server.token_ok(None) and not server.token_ok("") and server.token_ok(server.token)
    assert server.url.startswith("http://127.0.0.1:")


def test_start_and_stop(tmp_path):
    server = WebServer([], port=0)
    assert not server.is_running()
    server.start()
    port = server.port
    assert server.is_running() and port != 0
    server.start()  # again: nothing
    server.stop()
    assert not server.is_running()
    server.stop()
