"""Per-request limits (spec §2.2): a body of at most 1 MB, 30 s for a body to arrive, and a bound on the requests
that are answered at one time."""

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
from squid_service.rest.limits import STOP_PLACES, RequestLimits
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


def _scope(method="POST", path="/v1/motion/move", headers=None):
    """A request as the server hands it on. A POST says that it has a body, as a client's does."""
    if headers is None:
        headers = [(b"content-length", b"10")] if method == "POST" else []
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
    # what arrived is half a request: nothing more can be read on this connection
    assert (b"connection", b"close") in answer.messages[0]["headers"]
    assert answer.fault["code"] == F.PROTOCOL_REQUEST_TIMEOUT
    assert "within 0.05 s" in answer.fault["message"]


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

    assert ran == []
    # An answer is given all the same, to nobody: the layers around this one take "no answer" for an error of
    # the server, and recorded a hardware fault for every client that hung up.
    assert answer.status == 400 and answer.fault["category"] == "PROTOCOL"


def test_a_client_that_hangs_up_in_the_middle_of_its_request_is_no_fault_of_the_server(service):
    """Through the whole application: nothing runs, nothing is raised, no internal error is answered."""
    app = create_app(service, ServiceConfig())
    arriving = [{"type": "http.request", "body": b'{"x": 2', "more_body": True}, {"type": "http.disconnect"}]

    async def receive():
        return arriving.pop(0) if arriving else {"type": "http.disconnect"}

    answer = _Answer()
    asyncio.run(app(_whole_scope("POST", "/v1/motion/move", [(b"content-length", b"1000")]), receive, answer.send))

    assert answer.status == 400
    assert service.calls == []


def test_a_request_without_a_body_is_whole_when_its_headers_are(service):
    """An abort that is sent and hung up on is still an abort. The server answers "disconnected" to every read
    once the client is gone, so a request that has no body must not be read for one."""
    ran = []

    async def application(scope, receive, send):
        ran.append(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async def the_client_is_gone():
        return {"type": "http.disconnect"}

    limits = RequestLimits(application, ServiceConfig())
    for headers in ([], [(b"content-length", b"0")]):
        asyncio.run(limits(_scope("POST", "/v1/jobs/c46b7c7d825b/abort", headers), the_client_is_gone, _Answer().send))

    assert ran == ["/v1/jobs/c46b7c7d825b/abort"] * 2


def test_a_request_that_is_still_arriving_holds_no_place():
    """A place is for a request that is being answered. One whose body has not arrived is not: a slow or stalled
    client must not keep the others out."""

    async def scenario():
        async def application(scope, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b""})

        never = asyncio.Event()

        async def half_a_request():
            await never.wait()

        async def whole_request():
            return {"type": "http.request", "body": b"", "more_body": False}

        limits = RequestLimits(application, ServiceConfig(max_connections=1))
        arriving = asyncio.ensure_future(limits(_scope(), half_a_request, _Answer().send))
        await asyncio.sleep(0.05)

        meanwhile = _Answer()
        await limits(_scope("GET", "/v1/system/status"), whole_request, meanwhile.send)
        arriving.cancel()
        return meanwhile

    assert asyncio.run(scenario()).status == 200


@pytest.mark.parametrize(
    "path",
    [
        "/v1/jobs/c46b7c7d825b/abort",
        "/v1/jobs/c46b7c7d825b/emergency_stop",
        "/v1/imaging/illumination/off",
        "/v1/imaging/live/stop",
    ],
)
def test_a_command_that_stops_something_is_not_kept_out_by_the_other_requests(path):
    async def scenario():
        held = asyncio.Event()
        reached = []

        async def application(scope, receive, send):
            reached.append(scope["path"])
            if scope["path"] == "/v1/events":
                await held.wait()
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b""})

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        limits = RequestLimits(application, ServiceConfig(max_connections=1))
        stream = asyncio.ensure_future(limits(_scope("GET", "/v1/events"), receive, _Answer().send))
        await asyncio.sleep(0.05)

        other, stop = _Answer(), _Answer()
        await limits(_scope("POST", "/v1/motion/move"), receive, other.send)
        await limits(_scope("POST", path), receive, stop.send)
        held.set()
        await stream
        return other, stop, reached

    other, stop, reached = asyncio.run(scenario())

    assert other.status == 503
    assert stop.status == 200 and path in reached


def test_reading_stops_as_soon_as_the_body_is_over_the_limit():
    """A body that does not say its length must not be taken in whole before it is refused."""
    pieces_read = []

    async def application(scope, receive, send):
        raise AssertionError("the application must not see it")

    async def receive():
        pieces_read.append(1)
        return {"type": "http.request", "body": b"x" * (64 * 1024), "more_body": True}  # without end

    answer = _Answer()
    scope = _scope(headers=[(b"transfer-encoding", b"chunked")])
    asyncio.run(RequestLimits(application, ServiceConfig())(scope, receive, answer.send))

    assert answer.status == 413
    assert len(pieces_read) == 17  # 16 pieces are 1 MB; the 17th is over it


def _full_house_and(method, path):
    """One place, taken by an open stream; then the request asked about. Returns its answer."""

    async def scenario():
        held = asyncio.Event()

        async def application(scope, receive, send):
            if scope["path"] == "/v1/events":
                await held.wait()
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b""})

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        limits = RequestLimits(application, ServiceConfig(max_connections=1))
        stream = asyncio.ensure_future(limits(_scope("GET", "/v1/events"), receive, _Answer().send))
        await asyncio.sleep(0.05)
        asked = _Answer()
        await limits(_scope(method, path), receive, asked.send)
        held.set()
        await stream
        return asked

    return asyncio.run(scenario())


@pytest.mark.parametrize(
    "method, path",
    [
        ("POST", "/v1/imaging/illumination/on"),
        ("POST", "/v1/imaging/live/start"),
        ("GET", "/v1/jobs/c46b7c7d825b"),
        ("GET", "/v1/jobs/c46b7c7d825b/abort"),
        ("POST", "/v1/jobs/c46b7c7d825b/abort/"),
        ("POST", "/v1/jobs/c46b7c7d825b/more/abort"),
        ("POST", "/v1/jobs/c46b7c7d825b/pause"),
    ],
)
def test_a_command_that_stops_nothing_waits_for_a_place_like_any_other(method, path):
    assert _full_house_and(method, path).status == 503


def test_the_commands_that_stop_something_have_places_of_their_own():
    """A bounded number, and none of the others' places: an abort waits for its run to stop, for minutes if it
    must, and a client that asks again every second must not use up every thread the server has for handlers."""

    async def scenario():
        held = asyncio.Event()

        async def application(scope, receive, send):
            await held.wait()
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b""})

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def asked(path):
            answer = _Answer()
            await limits(_scope("POST", path), receive, answer.send)
            return answer.status

        async def asked_and_answered_at_once(path):
            try:
                return await asyncio.wait_for(asked(path), timeout=1)
            except asyncio.TimeoutError:
                return "it was let in"

        abort, move = "/v1/jobs/c46b7c7d825b/abort", "/v1/motion/move"
        limits = RequestLimits(application, ServiceConfig(max_connections=1))
        waiting = [asyncio.ensure_future(asked(abort)) for _ in range(STOP_PLACES)]
        await asyncio.sleep(0.05)
        one_stop_too_many = await asked_and_answered_at_once(abort)
        a_move = asyncio.ensure_future(asked(move))  # the stops took none of the others' places
        await asyncio.sleep(0.05)
        one_move_too_many = await asked_and_answered_at_once(move)
        held.set()
        first_answers = await asyncio.gather(*waiting, a_move)
        return one_stop_too_many, one_move_too_many, first_answers, await asked(abort), await asked(move)

    one_stop_too_many, one_move_too_many, first_answers, a_stop_after, a_move_after = asyncio.run(scenario())

    assert one_stop_too_many == 503 and one_move_too_many == 503
    assert first_answers == [200] * (STOP_PLACES + 1)
    assert (a_stop_after, a_move_after) == (200, 200)  # every place was given back


def test_a_request_that_has_a_place_does_not_wait_for_a_thread():
    """The server runs a handler in one of a fixed number of threads. More requests in handlers than threads, and
    the ones over wait without an answer, a stop command among them."""
    import anyio
    import anyio.to_thread

    async def threads_for_handlers():
        return anyio.to_thread.current_default_thread_limiter().total_tokens

    assert ServiceConfig().max_connections + STOP_PLACES <= anyio.run(threads_for_handlers)


def _whole_scope(method, path, headers=()):
    """A request as uvicorn hands it to the whole application."""
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [(b"host", b"127.0.0.1:8060"), *headers],
        "server": ("127.0.0.1", 8060),
        "client": ("127.0.0.1", 50000),
    }


def _the_real_application_asked(app, path, headers=(), method="POST"):
    """One request to the whole application that says it has a body, which never arrives. Returns the answer, or
    None after 2 s."""

    async def scenario():
        never = asyncio.Event()

        async def a_body_that_never_comes():
            await never.wait()

        answer = _Answer()
        scope = _whole_scope(method, path, [(b"content-length", b"1000"), *headers])
        try:
            await asyncio.wait_for(app(scope, a_body_that_never_comes, answer.send), timeout=2)
        except asyncio.TimeoutError:
            return None
        return answer

    return asyncio.run(scenario())


@pytest.mark.parametrize("method, path", [("POST", "/v1/motion/move"), ("POST", "/v1/healthz"), ("GET", "/v1/healthz")])
def test_nothing_of_a_request_without_a_token_is_read(service, method, path):
    """Where a token is required the server may be reached from other computers. A caller without the token is
    answered from the headers alone: waiting for its body held a megabyte and 30 s for each such caller, without
    a bound. A path that needs no token is open to a read that brings no body, and to nothing else."""
    app = create_app(service, ServiceConfig(auth_enabled=True, auth_token="the-token"))

    answer = _the_real_application_asked(app, path, method=method)

    assert answer is not None, "the server waited for the body of a caller it does not know"
    assert answer.status == 401


def test_the_paths_that_need_no_token_are_open_to_a_read_that_brings_nothing(service):
    app = create_app(service, ServiceConfig(auth_enabled=True, auth_token="the-token"))

    def asked(method, headers=()):
        async def scenario():
            async def receive():
                return {"type": "http.request", "body": b"", "more_body": False}

            answer = _Answer()
            await app(_whole_scope(method, "/v1/healthz", headers), receive, answer.send)
            return answer.status

        return asyncio.run(scenario())

    assert asked("GET") == 200
    assert asked("GET", [(b"content-length", b"0")]) == 200  # an empty body announced is no body
    # Not "needs a token", which a GET does not either. What it is instead is the web framework's own answer to a
    # HEAD on a GET path: "not served" (405) from an older FastAPI, served (200) from a newer one.
    assert asked("HEAD") in (200, 405)


def test_with_the_token_the_request_is_waited_for(service):
    app = create_app(service, ServiceConfig(auth_enabled=True, auth_token="the-token", request_timeout_s=0.05))

    answer = _the_real_application_asked(app, "/v1/motion/move", headers=[(b"authorization", b"Bearer the-token")])

    assert answer is not None and answer.status == 408
    assert (b"connection", b"close") in answer.messages[0]["headers"]  # through every layer


def test_with_the_token_the_limits_hold_and_without_it_the_answer_is_the_same_no(service):
    app = create_app(service, ServiceConfig(auth_enabled=True, auth_token="the-token"))
    client = TestClient(app, base_url=LOCAL_URL)
    json_body = {"Content-Type": "application/json"}
    with_the_token = {**json_body, "Authorization": "Bearer the-token"}

    assert client.post("/v1/methods", content=_method_of(MEGABYTE + 1), headers=with_the_token).status_code == 413
    assert client.post("/v1/methods", content=_method_of(MEGABYTE + 1), headers=json_body).status_code == 401
    assert client.get("/v1/healthz").status_code == 200  # read without a token, as before
    assert service.calls == []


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


def test_connections_that_send_nothing_lock_nobody_out(service):
    """The limit counts requests that are being answered. A connection that is open and sends nothing holds no
    place: with a bound on open connections in the server, a handful of silent ones refused every request."""
    port = _free_port()
    server = CoreServiceServer(create_app(service, ServiceConfig(max_connections=2)), "127.0.0.1", port)
    server.start()
    silent = []
    try:
        for _ in range(10):
            silent.append(socket.create_connection(("127.0.0.1", port), timeout=5))

        assert httpx.get(f"http://127.0.0.1:{port}/v1/healthz", timeout=5).status_code == 200
    finally:
        for connection in silent:
            connection.close()
        server.stop()


def test_an_event_stream_ends_and_gives_its_place_back_when_its_client_leaves(service):
    """Through the whole application. The stream learns that its client left from the reads that come after the
    request, and those pass through every layer here."""
    from types import SimpleNamespace

    from squid_service.events import EventBus

    service.events = EventBus()
    service.state = SimpleNamespace(value="INITIALIZED")
    app = create_app(service, ServiceConfig(max_connections=1))

    async def scenario():
        leaves = asyncio.Event()
        given = []

        async def the_streams_client():
            # As the server does: the request's empty body once, then nothing until the client leaves.
            if not given:
                given.append(True)
                return {"type": "http.request", "body": b"", "more_body": False}
            await leaves.wait()
            return {"type": "http.disconnect"}

        async def a_whole_request():
            return {"type": "http.request", "body": b"", "more_body": False}

        stream = asyncio.ensure_future(app(_whole_scope("GET", "/v1/events"), the_streams_client, _Answer().send))
        await asyncio.sleep(0.3)
        during = _Answer()
        await app(_whole_scope("GET", "/v1/system/status"), a_whole_request, during.send)
        leaves.set()
        await asyncio.wait_for(stream, timeout=5)
        after = _Answer()
        await app(_whole_scope("GET", "/v1/system/status"), a_whole_request, after.send)
        return during.status, after.status

    during, after = asyncio.run(scenario())

    assert during == 503  # the stream holds the one place
    assert after == 200
