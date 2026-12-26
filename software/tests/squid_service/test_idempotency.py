"""A POST sent again with the same Idempotency-Key within 60 seconds runs once and gets the same answer."""

import threading

import pytest
from fastapi.testclient import TestClient

from squid_service import faults as F
from squid_service.config import ServiceConfig
from squid_service.rest.app import create_app
from squid_service.rest.idempotency import KEPT_FOR_S, StoredAnswers

LOCAL_URL = "http://127.0.0.1:8060"
KEY = {"Idempotency-Key": "3f0a6c1e-7c1b-4f0e-9d58-0c8a2b6d1e11"}
OTHER_KEY = {"Idempotency-Key": "b1946ac9-2492-4d2e-8d4b-7f9d3e3a5c22"}


class _Service:
    """Counts what was run. Every answer names the call it came from, so that a stored answer and a new one differ."""

    def __init__(self):
        self.calls = []
        self.refusals_left = 0
        self.failures_left = 0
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


@pytest.mark.parametrize("how", ["refusals_left", "failures_left"])
def test_a_request_that_was_refused_or_failed_is_not_stored_its_repeat_runs(client, service, how):
    """A refusal changed nothing and a failure is retried on purpose: the stored answer would only repeat the "no"
    after its reason is gone."""
    setattr(service, how, 1)

    first = client.post("/v1/system/reserve", headers=KEY)
    again = client.post("/v1/system/reserve", headers=KEY)

    assert first.status_code in (409, 503)
    assert again.status_code == 200 and again.json()["call"] == 2
    assert service.calls == ["reserve", "reserve"]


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

    async def send(message):
        raise AssertionError("nobody is there to answer")

    answers = StoredAnswers()
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/v1/motion/move",
        "query_string": b"",
        "headers": [(b"idempotency-key", b"key-1")],
    }
    asyncio.run(RepeatedRequests(application, answers)(scope, receive, send))

    assert ran == []
    # and the key is free for the request when it does arrive
    assert answers.claim("", "key-1", "any request") is StoredAnswers.RUN_IT
