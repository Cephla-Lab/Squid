"""Per-request limits (spec §2.2): a body of at most 1 MB, a bounded number of connections, and 30 s for a request
to arrive."""

import asyncio
import json
import socket
import threading

import httpx
import pytest
from fastapi.testclient import TestClient

from squid_service import faults as F
from squid_service.config import ServiceConfig
from squid_service.rest.app import create_app
from squid_service.rest.limits import RequestLimits
from squid_service.rest.server import CoreServiceServer

LOCAL_URL = "http://127.0.0.1:8060"
MEGABYTE = 1024 * 1024


class _Service:
    def __init__(self):
        self.calls = []
        self.entered = threading.Semaphore(0)
        self.go_on = None  # set to an Event to keep reserve() from answering

    def create_method(self, name, config):
        self.calls.append("create_method")
        return {"name": name, "size": len(json.dumps(config))}

    def reserve(self):
        self.calls.append("reserve")
        if self.go_on is not None:
            self.entered.release()
            assert self.go_on.wait(10)
        return {"state": "RESERVED", "no_op": False}

    def status(self):
        return {"state": "INITIALIZED"}


@pytest.fixture()
def service():
    return _Service()


@pytest.fixture()
def client(service):
    return TestClient(create_app(service, ServiceConfig()), base_url=LOCAL_URL)


def _method_of(size):
    """A request to POST /v1/methods whose whole body has exactly `size` bytes."""
    empty = len(json.dumps({"name": "m", "config": {"note": ""}}).encode())
    return json.dumps({"name": "m", "config": {"note": "x" * (size - empty)}}).encode()


def test_the_limits_are_those_of_the_spec():
    config = ServiceConfig()
    assert config.max_body_bytes == MEGABYTE
    assert config.request_timeout_s == 30.0
    assert config.max_connections == 32


def test_a_body_of_one_megabyte_is_taken(client, service):
    body = _method_of(MEGABYTE)
    assert len(body) == MEGABYTE

    taken = client.post("/v1/methods", content=body, headers={"Content-Type": "application/json"})

    assert taken.status_code == 201
    assert service.calls == ["create_method"]


def test_a_body_over_one_megabyte_is_refused_and_nothing_runs(client, service):
    refused = client.post("/v1/methods", content=_method_of(MEGABYTE + 1), headers={"Content-Type": "application/json"})

    assert refused.status_code == 413
    fault = refused.json()["error"]
    assert fault["category"] == "PROTOCOL" and fault["code"] == F.PROTOCOL_BODY_TOO_LARGE
    assert "1 MB" in fault["message"]
    assert service.calls == []


def test_a_body_that_does_not_say_its_length_is_refused_once_it_is_over_the_limit(client, service):
    body = _method_of(MEGABYTE + 1)

    def in_pieces():
        for start in range(0, len(body), 64 * 1024):
            yield body[start : start + 64 * 1024]

    refused = client.post("/v1/methods", content=in_pieces(), headers={"Content-Type": "application/json"})

    assert "content-length" not in refused.request.headers
    assert refused.status_code == 413
    assert refused.json()["error"]["code"] == F.PROTOCOL_BODY_TOO_LARGE
    assert service.calls == []


def test_no_more_requests_are_answered_at_one_time_than_the_limit(service):
    client = TestClient(create_app(service, ServiceConfig(max_connections=2)), base_url=LOCAL_URL)
    service.go_on = threading.Event()
    answers = []
    waiting = [threading.Thread(target=lambda: answers.append(client.post("/v1/system/reserve"))) for _ in range(2)]
    for thread in waiting:
        thread.start()
    assert service.entered.acquire(timeout=10) and service.entered.acquire(timeout=10)

    refused = client.get("/v1/system/status")

    assert refused.status_code == 503
    fault = refused.json()["error"]
    assert fault["category"] == "PROTOCOL" and fault["code"] == F.PROTOCOL_TOO_MANY_CONNECTIONS
    assert fault["recoverable"] is True and fault["scheduler_action"] == "RETRY"
    assert refused.headers["retry-after"] == "1"

    service.go_on.set()
    for thread in waiting:
        thread.join(10)
    assert [answer.status_code for answer in answers] == [200, 200]
    assert client.get("/v1/system/status").status_code == 200  # their places are free again


# --- the middleware by itself: what a test client cannot do (a slow sender, a client that goes away, a stream) ---


def _scope(method="POST", path="/v1/motion/move", headers=()):
    return {"type": "http", "method": method, "path": path, "query_string": b"", "headers": list(headers)}


class _Answer:
    def __init__(self):
        self.messages = []

    async def send(self, message):
        self.messages.append(message)

    @property
    def status(self):
        return self.messages[0]["status"]

    @property
    def fault(self):
        return json.loads(b"".join(m.get("body", b"") for m in self.messages[1:]))["error"]


def test_a_request_that_does_not_arrive_in_its_time_is_refused_and_nothing_runs():
    ran = []

    async def application(scope, receive, send):
        ran.append(scope["path"])

    async def receive():
        await asyncio.sleep(30)  # the rest of the body never comes

    answer = _Answer()
    limits = RequestLimits(application, ServiceConfig(request_timeout_s=0.05))
    asyncio.run(limits(_scope(), receive, answer.send))

    assert ran == []
    assert answer.status == 408
    assert answer.fault["code"] == F.PROTOCOL_REQUEST_TIMEOUT
    assert "0.05 s" in answer.fault["message"] or "30 s" in answer.fault["message"]


def test_a_request_that_arrives_in_its_time_reaches_the_application_whole():
    seen = []

    async def application(scope, receive, send):
        first = await receive()
        seen.append((first["body"], first.get("more_body", False)))
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    arriving = [
        {"type": "http.request", "body": b'{"x": ', "more_body": True},
        {"type": "http.request", "body": b"2}", "more_body": False},
    ]

    async def receive():
        return arriving.pop(0)

    answer = _Answer()
    asyncio.run(RequestLimits(application, ServiceConfig())(_scope(), receive, answer.send))

    assert seen == [(b'{"x": 2}', False)]
    assert answer.status == 200


def test_a_client_that_goes_away_before_its_request_is_whole_runs_nothing():
    ran = []

    async def application(scope, receive, send):
        ran.append(scope["path"])

    arriving = [{"type": "http.request", "body": b'{"x": 2', "more_body": True}, {"type": "http.disconnect"}]

    async def receive():
        return arriving.pop(0)

    answer = _Answer()
    asyncio.run(RequestLimits(application, ServiceConfig())(_scope(), receive, answer.send))

    assert ran == [] and answer.messages == []


def test_an_open_stream_holds_its_place_until_it_ends():
    """An event stream is a connection for as long as it is open: the limit counts it, and its end frees the place."""

    async def scenario():
        open_streams = asyncio.Event()
        opened = asyncio.Event()

        async def application(scope, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": []})
            if scope["path"] == "/v1/events":
                opened.set()
                await open_streams.wait()
            await send({"type": "http.response.body", "body": b""})

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        limits = RequestLimits(application, ServiceConfig(max_connections=1))
        stream = asyncio.ensure_future(limits(_scope("GET", "/v1/events"), receive, _Answer().send))
        await opened.wait()

        during = _Answer()
        await limits(_scope("GET", "/v1/system/status"), receive, during.send)

        open_streams.set()
        await stream
        after = _Answer()
        await limits(_scope("GET", "/v1/system/status"), receive, after.send)
        return during, after

    during, after = asyncio.run(scenario())

    assert during.status == 503 and during.fault["code"] == F.PROTOCOL_TOO_MANY_CONNECTIONS
    assert after.status == 200


def test_a_request_that_failed_gives_its_place_back():
    async def scenario():
        async def application(scope, receive, send):
            if scope["path"] == "/breaks":
                raise RuntimeError("the application broke")
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b""})

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        limits = RequestLimits(application, ServiceConfig(max_connections=1))
        with pytest.raises(RuntimeError):
            await limits(_scope("GET", "/breaks"), receive, _Answer().send)
        after = _Answer()
        await limits(_scope("GET", "/v1/system/status"), receive, after.send)
        return after

    assert asyncio.run(scenario()).status == 200


# --- the server: connections that send nothing ---


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_the_server_bounds_the_connections_that_are_open_and_send_nothing(service):
    """The limit above counts requests. A client can also open connections and send nothing on them: the server takes
    twice the limit of connections and answers 503 on any more."""
    port = _free_port()
    server = CoreServiceServer(create_app(service, ServiceConfig(max_connections=2)), "127.0.0.1", port)
    server.start()
    idle = []
    try:
        assert httpx.get(f"http://127.0.0.1:{port}/v1/healthz", timeout=5).status_code == 200
        for _ in range(4):
            idle.append(socket.create_connection(("127.0.0.1", port), timeout=5))

        one_too_many = httpx.get(f"http://127.0.0.1:{port}/v1/healthz", timeout=5)

        assert one_too_many.status_code == 503
    finally:
        for connection in idle:
            connection.close()
        server.stop()
