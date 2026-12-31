"""A POST sent again with the same Idempotency-Key within 60 seconds runs once and gets the same answer."""

import asyncio
import socket
import threading
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from squid_service import faults as F
from squid_service.config import ServiceConfig
from squid_service.rest.app import create_app
from squid_service.rest.idempotency import KEPT_FOR_S, StoredAnswers
from squid_service.rest.server import CoreServiceServer

LOCAL_URL = "http://127.0.0.1:8060"
KEY = {"Idempotency-Key": "3f0a6c1e-7c1b-4f0e-9d58-0c8a2b6d1e11"}
OTHER_KEY = {"Idempotency-Key": "b1946ac9-2492-4d2e-8d4b-7f9d3e3a5c22"}


class _Service:
    """Counts what was run. Every answer names the call it came from, so that a stored answer and a new one differ."""

    def __init__(self):
        self.calls = []
        self.refusals_left = 0
        self.failures_left = 0
        self.breaks_left = 0
        self.turned_down_left = 0
        self.entered = threading.Event()
        self.go_on = None  # set to an Event to keep reserve() from answering

    def _ran(self, name):
        self.calls.append(name)
        return len(self.calls)

    def reserve(self):
        call = self._ran("reserve")
        if self.go_on is not None:
            self.entered.set()
            assert self.go_on.wait(10)
        if self.refusals_left:
            self.refusals_left -= 1
            raise F.FaultError(F.make_fault(F.FaultCategory.PROTOCOL, F.PROTOCOL_WRONG_STATE, "Refused: busy"))
        if self.turned_down_left:
            self.turned_down_left -= 1
            raise F.FaultError(
                F.make_fault(F.FaultCategory.INVALID_PARAM, F.INVALID_PARAM_BAD_VALUE, "It ran until line 3 raised")
            )
        if self.breaks_left:
            self.breaks_left -= 1
            raise RuntimeError("something nobody foresaw")
        if self.failures_left:
            self.failures_left -= 1
            raise F.FaultError(
                F.make_fault(F.FaultCategory.HARDWARE_TRANSIENT, F.HARDWARE_TRANSIENT_TIMEOUT, "The stage timed out")
            )
        return {"state": "RESERVED", "no_op": False, "call": call}

    def release(self):
        return {"state": "INITIALIZED", "no_op": False, "call": self._ran("release")}

    def move(self, body):
        return {"x": body.x, "call": self._ran("move")}

    def start_acquisition(self, body):
        call = self._ran("start")
        return {"job_id": f"job-{call}", "experiment_id": body.experiment_id}

    def status(self):
        return {"state": "INITIALIZED", "call": self._ran("status")}


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture()
def service():
    return _Service()


@pytest.fixture()
def clock():
    return _Clock()


@pytest.fixture()
def client(service, clock):
    app = create_app(service, ServiceConfig())
    app.state.stored_answers.clock = clock
    return TestClient(app, base_url=LOCAL_URL)


def test_a_repeat_with_the_same_key_gets_the_stored_answer_and_nothing_runs_again(client, service):
    first = client.post("/v1/system/reserve", headers=KEY)
    again = client.post("/v1/system/reserve", headers=KEY)

    assert first.status_code == again.status_code == 200
    assert again.content == first.content
    assert service.calls == ["reserve"]


def test_a_stored_answer_says_that_it_is_one(client):
    first = client.post("/v1/system/reserve", headers=KEY)
    again = client.post("/v1/system/reserve", headers=KEY)

    assert "idempotent-replayed" not in first.headers
    assert again.headers["idempotent-replayed"] == "true"
    assert again.headers["content-type"] == first.headers["content-type"]


def test_without_a_key_every_request_runs(client, service):
    first = client.post("/v1/system/reserve")
    again = client.post("/v1/system/reserve")

    assert first.json()["call"] == 1 and again.json()["call"] == 2
    assert service.calls == ["reserve", "reserve"]


def test_another_key_runs_again(client, service):
    client.post("/v1/system/reserve", headers=KEY)
    again = client.post("/v1/system/reserve", headers=OTHER_KEY)

    assert again.json()["call"] == 2
    assert service.calls == ["reserve", "reserve"]


def test_the_answer_is_kept_for_60_seconds_and_then_forgotten(client, service, clock):
    assert KEPT_FOR_S == 60.0
    client.post("/v1/system/reserve", headers=KEY)

    clock.now += 59.0
    assert client.post("/v1/system/reserve", headers=KEY).json()["call"] == 1
    assert service.calls == ["reserve"]

    clock.now += 2.0  # 61 s after the first answer
    late = client.post("/v1/system/reserve", headers=KEY)
    assert late.json()["call"] == 2
    assert "idempotent-replayed" not in late.headers
    assert service.calls == ["reserve", "reserve"]


def test_a_repeated_start_gets_the_same_job_its_status_and_its_location(client, service):
    body = {"method": "plate_scan", "experiment_id": "exp_42"}
    first = client.post("/v1/acquisitions", json=body, headers=KEY)
    again = client.post("/v1/acquisitions", json=body, headers=KEY)

    assert first.status_code == again.status_code == 202
    assert again.json() == first.json() == {"job_id": "job-1", "experiment_id": "exp_42"}
    assert again.headers["location"] == first.headers["location"] == "/v1/jobs/job-1"
    assert service.calls == ["start"]


@pytest.mark.parametrize(
    "second",
    [
        lambda client: client.post("/v1/motion/move", json={"x": 21.0}, headers=KEY),
        lambda client: client.post("/v1/system/release", headers=KEY),
    ],
    ids=["another body", "another path"],
)
def test_a_key_that_comes_with_another_request_is_refused_and_nothing_runs(client, service, second):
    """One key is one request. Handing out the first request's answer for another one would be a wrong answer."""
    client.post("/v1/motion/move", json={"x": 20.0}, headers=KEY)

    refused = second(client)

    assert refused.status_code == 422
    fault = refused.json()["error"]
    assert fault["category"] == "PROTOCOL" and fault["code"] == F.PROTOCOL_IDEMPOTENCY_KEY_REUSED
    assert service.calls == ["move"]
    # the first request's answer is still there for its own repeat
    assert client.post("/v1/motion/move", json={"x": 20.0}, headers=KEY).json() == {"x": 20.0, "call": 1}


def test_a_request_that_was_refused_before_anything_ran_is_not_stored_its_repeat_runs(client, service):
    """A refusal such as "busy" or "not reserved" changed nothing. Its stored "no" would only be repeated after its
    reason is gone."""
    service.refusals_left = 1

    first = client.post("/v1/system/reserve", headers=KEY)
    again = client.post("/v1/system/reserve", headers=KEY)

    assert first.status_code == 409 and first.json()["error"]["category"] == "PROTOCOL"
    assert again.status_code == 200 and again.json()["call"] == 2
    assert "idempotent-replayed" not in again.headers
    assert service.calls == ["reserve", "reserve"]


def test_a_request_that_is_not_one_the_api_can_read_is_not_stored(client, service):
    first = client.post("/v1/motion/move", json={"x": "far"}, headers=KEY)
    again = client.post("/v1/motion/move", json={"x": "far"}, headers=KEY)

    assert first.status_code == again.status_code == 422
    assert "idempotent-replayed" not in again.headers
    assert service.calls == []


def test_a_request_that_failed_is_not_run_again_its_repeat_gets_the_same_failure(client, service):
    """A request that failed may have done part of its work (a move in X and Y whose Y failed). The client that lost
    the answer does not know that it failed: its repeat must not do that part again."""
    service.failures_left = 1

    first = client.post("/v1/system/reserve", headers=KEY)
    again = client.post("/v1/system/reserve", headers=KEY)

    assert first.status_code == again.status_code == 503
    assert first.json()["error"]["category"] == "HARDWARE_TRANSIENT"
    assert again.content == first.content
    assert again.headers["idempotent-replayed"] == "true"
    assert service.calls == ["reserve"]


def test_a_request_that_broke_is_not_run_again(service):
    """An error nobody foresaw: the answer is the server's "internal error", made outside this middleware. What ran
    until then is not run again."""
    client = TestClient(create_app(service, ServiceConfig()), base_url=LOCAL_URL, raise_server_exceptions=False)
    service.breaks_left = 1

    first = client.post("/v1/system/reserve", headers=KEY)
    again = client.post("/v1/system/reserve", headers=KEY)

    assert first.status_code == again.status_code == 500
    assert again.json()["error"]["code"] == F.HARDWARE_FAULT_INTERNAL
    assert again.headers["idempotent-replayed"] == "true"
    assert service.calls == ["reserve"]


def test_with_authentication_off_a_token_sent_along_changes_nothing(client, service):
    first = client.post("/v1/system/reserve", headers=KEY)
    again = client.post("/v1/system/reserve", headers={**KEY, "Authorization": "Bearer whatever"})

    assert again.content == first.content
    assert service.calls == ["reserve"]


def test_a_repeat_that_arrives_while_the_first_is_still_being_answered_runs_nothing(client, service):
    service.go_on = threading.Event()
    answers = []
    first = threading.Thread(target=lambda: answers.append(client.post("/v1/system/reserve", headers=KEY)))
    first.start()
    assert service.entered.wait(10)

    early = client.post("/v1/system/reserve", headers=KEY)

    assert early.status_code == 409
    fault = early.json()["error"]
    assert fault["code"] == F.PROTOCOL_REQUEST_IN_PROGRESS
    assert fault["recoverable"] is True and fault["scheduler_action"] == "RETRY"
    assert early.headers["retry-after"] == "1"

    service.go_on.set()
    first.join(10)
    later = client.post("/v1/system/reserve", headers=KEY)
    assert later.content == answers[0].content
    assert later.headers["idempotent-replayed"] == "true"
    assert service.calls == ["reserve"]


def test_a_request_that_is_not_a_post_takes_no_notice_of_the_key(client, service):
    client.get("/v1/system/status", headers=KEY)
    again = client.get("/v1/system/status", headers=KEY)

    assert again.json()["call"] == 2
    assert "idempotent-replayed" not in again.headers


@pytest.mark.parametrize("key", ["", "k" * 256, "two words"], ids=["empty", "256 characters", "with a space"])
def test_a_key_that_is_no_key_is_refused(client, service, key):
    refused = client.post("/v1/system/reserve", headers={"Idempotency-Key": key})

    assert refused.status_code == 422
    assert refused.json()["error"]["code"] == F.PROTOCOL_SCHEMA_VIOLATION
    assert service.calls == []


def test_every_post_in_the_api_description_takes_the_key(client):
    paths = client.get("/openapi.json").json()["paths"]
    posts = {path: operations["post"] for path, operations in paths.items() if "post" in operations}

    assert len(posts) > 20
    for path, post in posts.items():
        names = [(p["name"], p["in"], p["required"]) for p in post.get("parameters", [])]
        assert ("Idempotency-Key", "header", False) in names, path
    gets = [operations["get"] for operations in paths.values() if "get" in operations]
    assert all("Idempotency-Key" not in [p["name"] for p in get.get("parameters", [])] for get in gets)


# --- the store by itself ---


def test_answers_are_kept_for_each_token_apart():
    answers = StoredAnswers()
    assert answers.claim("Bearer one", "key", "request") is StoredAnswers.RUN_IT
    answers.keep("Bearer one", "key", "the answer")

    assert answers.claim("Bearer one", "key", "request") == "the answer"
    assert answers.claim("Bearer two", "key", "request") is StoredAnswers.RUN_IT


def test_a_request_that_ended_without_an_answer_to_keep_can_run_again():
    answers = StoredAnswers()
    assert answers.claim("", "key", "request") is StoredAnswers.RUN_IT
    assert answers.claim("", "key", "request") is StoredAnswers.IN_PROGRESS

    answers.drop("", "key")

    assert answers.claim("", "key", "request") is StoredAnswers.RUN_IT


def test_the_store_does_not_grow_without_end():
    clock = _Clock()
    answers = StoredAnswers(clock=clock, most=3)
    for n in range(5):
        assert answers.claim("", f"key-{n}", "request") is StoredAnswers.RUN_IT
        answers.keep("", f"key-{n}", f"answer {n}")
        clock.now += 1.0

    # the oldest two made room; a request whose answer is gone runs again, as after the 60 seconds
    assert answers.claim("", "key-4", "request") == "answer 4"
    assert answers.claim("", "key-2", "request") == "answer 2"
    assert answers.claim("", "key-0", "request") is StoredAnswers.RUN_IT


def test_a_stored_answer_is_not_handed_out_without_the_token(service):
    """An answer is kept for the token it was given under, and the token is checked on a repeat as on any request."""
    app = create_app(service, ServiceConfig(auth_enabled=True, auth_token="the-token"))
    client = TestClient(app, base_url=LOCAL_URL)
    with_token = {**KEY, "Authorization": "Bearer the-token"}
    assert client.post("/v1/system/reserve", headers=with_token).status_code == 200

    assert client.post("/v1/system/reserve", headers=KEY).status_code == 401
    assert client.post("/v1/system/reserve", headers={**KEY, "Authorization": "Bearer guess"}).status_code == 401
    assert client.post("/v1/system/reserve", headers=with_token).headers["idempotent-replayed"] == "true"
    assert service.calls == ["reserve"]


def test_a_request_whose_body_never_arrived_whole_is_not_run():
    """The client went away in the middle of its request: what arrived is not the request."""
    import asyncio

    from squid_service.rest.idempotency import RepeatedRequests

    ran = []

    async def application(scope, receive, send):
        ran.append(scope["path"])

    arriving = [
        {"type": "http.request", "body": b'{"x": 2', "more_body": True},
        {"type": "http.disconnect"},
    ]

    async def receive():
        return arriving.pop(0)

    sent = []
    answers = StoredAnswers()
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/v1/motion/move",
        "query_string": b"",
        "headers": [(b"idempotency-key", b"key-1"), (b"content-length", b"1000")],
    }
    asyncio.run(RepeatedRequests(application, answers)(scope, receive, _collecting(sent)))

    assert ran == []
    # an answer is given all the same, to nobody: "no answer" is an error of the server to the layers around
    assert sent[0]["status"] == 400
    # and the key is free for the request when it does arrive
    assert answers.claim("", "key-1", "any request") is StoredAnswers.RUN_IT


def test_a_request_that_takes_longer_than_60_seconds_is_still_one_request():
    """The 60 seconds count from the answer. Homing can take longer than that: a repeat that arrives after 61 s of
    it must not home again."""
    clock = _Clock()
    answers = StoredAnswers(clock=clock)
    assert answers.claim("", "key", "request") is StoredAnswers.RUN_IT

    clock.now += 61.0
    assert answers.claim("", "key", "request") is StoredAnswers.IN_PROGRESS

    answers.keep("", "key", "the answer")
    clock.now += 59.0
    assert answers.claim("", "key", "request") == "the answer"


def _post(path="/v1/motion/move", query=b"", body=b"{}", key=b"key-1"):
    scope = {
        "type": "http",
        "method": "POST",
        "path": path,
        "query_string": query,
        "headers": [(b"idempotency-key", key), (b"content-length", str(len(body)).encode())],
    }
    messages = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive():
        return messages.pop(0)

    return scope, receive


def _run(middleware, scope, receive, send=None):
    import asyncio

    sent = []

    async def collect(message):
        sent.append(message)

    asyncio.run(middleware(scope, receive, send or collect))
    return sent


def _application(ran):
    async def application(scope, receive, send):
        ran.append(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": b'{"ran": %d}' % len(ran)})

    return application


def test_an_answer_is_kept_when_the_first_client_is_gone():
    """The case the key is for: the request ran, its answer could not be delivered, the client sends it again."""
    from squid_service.rest.idempotency import RepeatedRequests

    ran = []
    middleware = RepeatedRequests(_application(ran), StoredAnswers())

    async def nobody_there(message):
        raise OSError("the connection is closed")

    _run(middleware, *_post(), send=nobody_there)
    again = _run(middleware, *_post())

    assert ran == ["/v1/motion/move"]
    assert again[0]["status"] == 200 and (b"idempotent-replayed", b"true") in again[0]["headers"]
    assert again[1]["body"] == b'{"ran": 1}'


@pytest.mark.parametrize(
    "first, second",
    [
        (dict(query=b"dry_run=1"), dict(query=b"dry_run=0")),
        # the same bytes in a row, cut at other places: another request all the same
        (dict(path="/x\nq", query=b"", body=b"B"), dict(path="/x", query=b"q", body=b"\nB")),
    ],
    ids=["another query", "the same bytes cut elsewhere"],
)
def test_what_a_key_names_is_the_whole_request(first, second):
    from squid_service.rest.idempotency import RepeatedRequests

    ran = []
    middleware = RepeatedRequests(_application(ran), StoredAnswers())

    _run(middleware, *_post(**first))
    refused = _run(middleware, *_post(**second))

    assert len(ran) == 1
    assert refused[0]["status"] == 422


def test_a_request_that_ran_and_was_then_turned_down_is_not_run_again(client, service):
    """Code sent to python_exec that acted and then raised is answered 400: what it did is done. Any fault but a
    PROTOCOL one may come after work was done."""
    service.turned_down_left = 1

    first = client.post("/v1/system/reserve", headers=KEY)
    again = client.post("/v1/system/reserve", headers=KEY)

    assert first.status_code == again.status_code == 400
    assert again.content == first.content
    assert again.headers["idempotent-replayed"] == "true"
    assert service.calls == ["reserve"]


def test_a_redirect_is_not_the_requests_answer_what_follows_it_runs(client, service):
    """A path with a slash at its end is answered with a redirect to the path without it. A client that follows
    sends the same request there, key and all: that one is the request. A kept redirect made it "another request
    under this key", and nothing ran for 60 s."""
    answer = client.post("/v1/system/reserve/", headers=KEY)  # the test client follows the redirect

    assert [r.status_code for r in answer.history] == [307]
    assert answer.status_code == 200, answer.text
    assert service.calls == ["reserve"]


def test_a_body_that_cannot_be_read_as_text_is_not_stored(client, service):
    headers = {**KEY, "Content-Type": "application/json"}

    first = client.post("/v1/motion/move", content=b"\xff\xfe{", headers=headers)
    again = client.post("/v1/motion/move", content=b"\xff\xfe{", headers=headers)

    assert first.status_code == again.status_code and 400 <= first.status_code < 500
    assert "idempotent-replayed" not in again.headers
    assert service.calls == []


def _collecting(messages):
    async def send(message):
        messages.append(message)

    return send


def test_a_request_cut_off_when_the_server_stops_is_not_run_again():
    """Switching the service off and on in the window stops the server and keeps the answers. A handler's thread
    cannot be stopped and goes on moving hardware: a repeat after the switch must not run it a second time, and
    its key must not stay "in progress" for ever."""
    from squid_service.rest.idempotency import RepeatedRequests

    ran = []

    async def scenario():
        never = asyncio.Event()

        async def application(scope, receive, send):
            ran.append(scope["path"])
            await never.wait()

        middleware = RepeatedRequests(application, StoredAnswers())
        first = asyncio.ensure_future(middleware(*_post(), _collecting([])))
        await asyncio.sleep(0.05)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        again = []
        try:
            await asyncio.wait_for(middleware(*_post(), _collecting(again)), timeout=1)
        except asyncio.TimeoutError:
            pass  # it was run again, and waits as the first did
        return again

    again = asyncio.run(scenario())

    assert ran == ["/v1/motion/move"], "the request was run a second time"
    assert again[0]["status"] == 500 and (b"idempotent-replayed", b"true") in again[0]["headers"]
    assert b"not known" in again[1]["body"]


@pytest.mark.parametrize("then", ["it broke", "the server stopped"])
def test_an_answer_that_was_complete_is_the_one_kept_whatever_came_after(then):
    from squid_service.rest.idempotency import RepeatedRequests

    ran = []

    async def scenario():
        never = asyncio.Event()

        async def application(scope, receive, send):
            await _application(ran)(scope, receive, send)
            if then == "it broke":
                raise RuntimeError("after the answer")
            await never.wait()

        middleware = RepeatedRequests(application, StoredAnswers())
        first = asyncio.ensure_future(middleware(*_post(), _collecting([])))
        await asyncio.sleep(0.05)
        first.cancel()
        with pytest.raises((asyncio.CancelledError, RuntimeError)):
            await first
        again = []
        try:
            await asyncio.wait_for(middleware(*_post(), _collecting(again)), timeout=1)
        except asyncio.TimeoutError:
            pass  # it was run again, and waits as the first did
        return again

    again = asyncio.run(scenario())

    assert len(ran) == 1
    assert again[0]["status"] == 200 and again[1]["body"] == b'{"ran": 1}'


def test_a_client_that_gave_up_waiting_gets_the_answer_when_it_asks_again(service):
    """What the key is for, with the real server: the client's own timeout ends its wait and its connection while
    the request runs on. The request is finished, its answer kept, and the repeat gets it."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = CoreServiceServer(create_app(service, ServiceConfig()), "127.0.0.1", port)
    server.start()
    url = f"http://127.0.0.1:{port}/v1/system/reserve"
    service.go_on = threading.Event()
    try:
        with pytest.raises(httpx.TimeoutException):
            httpx.post(url, headers=KEY, timeout=0.5)
        assert service.entered.wait(5)
        while_it_runs = httpx.post(url, headers=KEY, timeout=5)
        service.go_on.set()

        deadline = time.time() + 10
        again = httpx.post(url, headers=KEY, timeout=5)
        while again.status_code == 409 and time.time() < deadline:
            time.sleep(0.05)
            again = httpx.post(url, headers=KEY, timeout=5)
    finally:
        service.go_on.set()
        server.stop()

    assert while_it_runs.status_code == 409 and while_it_runs.json()["error"]["code"] == F.PROTOCOL_REQUEST_IN_PROGRESS
    assert again.status_code == 200 and again.json()["call"] == 1
    assert again.headers["idempotent-replayed"] == "true"
    assert service.calls == ["reserve"]


@pytest.mark.parametrize("then", ["it broke", "the server stopped"])
def test_a_refusal_that_was_complete_gives_the_key_back_whatever_came_after(then):
    """The answer says that nothing ran: what happens after it does not change that."""
    from squid_service.rest.asgi import fault_response
    from squid_service.rest.idempotency import RepeatedRequests

    ran = []

    async def scenario():
        never = asyncio.Event()

        async def application(scope, receive, send):
            ran.append(scope["path"])
            if len(ran) > 1:
                return await _application([])(scope, receive, send)
            busy = F.make_fault(F.FaultCategory.PROTOCOL, F.PROTOCOL_WRONG_STATE, "Refused: busy")
            await fault_response(busy)(scope, receive, send)
            if then == "it broke":
                raise RuntimeError("after the answer")
            await never.wait()

        middleware = RepeatedRequests(application, StoredAnswers())
        first = asyncio.ensure_future(middleware(*_post(), _collecting([])))
        await asyncio.sleep(0.05)
        first.cancel()
        with pytest.raises((asyncio.CancelledError, RuntimeError)):
            await first
        again = []
        await asyncio.wait_for(middleware(*_post(), _collecting(again)), timeout=1)
        return again

    again = asyncio.run(scenario())

    assert len(ran) == 2, "the refused request was not tried again"
    assert again[0]["status"] == 200


def test_an_answer_that_broke_off_is_not_taken_for_nothing_ran():
    from squid_service.rest.idempotency import RepeatedRequests

    ran = []

    async def application(scope, receive, send):
        ran.append(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": []})  # and no body after it

    middleware = RepeatedRequests(application, StoredAnswers())
    _run(middleware, *_post())
    again = _run(middleware, *_post())

    assert ran == ["/v1/motion/move"]
    assert again[0]["status"] == 500 and b"not known" in again[1]["body"]


def test_a_command_in_its_thread_when_the_server_stops_is_not_run_again(service):
    """The real application, with the command in a worker thread as the server runs it. The stop cancels the
    request; the thread cannot be stopped and finishes later."""
    app = create_app(service, ServiceConfig())
    service.go_on = threading.Event()

    def request():
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/v1/system/reserve",
            "raw_path": b"/v1/system/reserve",
            "root_path": "",
            "query_string": b"",
            "headers": [(b"host", b"127.0.0.1:8060"), (b"idempotency-key", b"key-1")],
            "server": ("127.0.0.1", 8060),
            "client": ("127.0.0.1", 50000),
        }

        async def receive():
            await asyncio.Event().wait()  # the client stays and sends nothing more

        return scope, receive

    async def scenario():
        first = asyncio.ensure_future(app(*request(), _collecting([])))
        for _ in range(300):
            if service.entered.is_set():
                break
            await asyncio.sleep(0.01)
        assert service.entered.is_set(), "the command was never run"
        first.cancel()
        try:
            await asyncio.wait_for(asyncio.shield(first), timeout=1)
        except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
            pass
        service.go_on.set()  # the thread finishes its command
        try:
            await asyncio.wait_for(first, timeout=5)
        except (asyncio.CancelledError, Exception):
            pass
        again = []
        await asyncio.wait_for(app(*request(), _collecting(again)), timeout=5)
        return again

    again = asyncio.run(scenario())

    assert service.calls == ["reserve"], "the command was run a second time"
    assert again[0]["status"] in (200, 500)
    assert (b"idempotent-replayed", b"true") in again[0]["headers"]
