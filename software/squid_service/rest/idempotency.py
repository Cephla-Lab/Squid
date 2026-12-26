"""A POST sent again with the same Idempotency-Key runs once and gets the same answer (spec §2.9).

A client that lost an answer (a timeout, a dropped connection) cannot tell whether its request ran. It sends the
request again under the key it used the first time; within KEPT_FOR_S of the first answer it gets that answer back
and nothing runs again. The answers are kept in memory only: a restart forgets them.

Kept is the answer of every request that ran, a failure too: a request that failed may have done part of its work,
and the client that lost the answer does not know that it failed. Not kept is a refusal made before anything ran
(a fault of the PROTOCOL category: busy, not reserved, a body the API cannot read): its repeat runs, because the
stored "no" would only be repeated after its reason is gone.
"""

import hashlib
import json
import threading
import time
from collections import OrderedDict
from typing import Callable, List, NamedTuple, Optional, Tuple

from squid_service import faults as F
from squid_service.rest.asgi import fault_response, first_header, the_body_again, whole_body

KEPT_FOR_S = 60.0
MOST_ANSWERS_KEPT = 1000
KEY_HEADER = "Idempotency-Key"
REPLAYED_HEADER = "Idempotent-Replayed"
LONGEST_KEY = 255
# What /openapi.json says about the header, on every POST
KEY_PARAMETER = {
    "name": KEY_HEADER,
    "in": "header",
    "required": False,
    "schema": {"type": "string", "minLength": 1, "maxLength": LONGEST_KEY},
    "description": (
        "A value of the client's own (a UUID) that names this request. The same request sent again under the "
        f"same key within {KEPT_FOR_S:.0f} s of its answer gets that answer back, and nothing runs again."
    ),
}


class Answer(NamedTuple):
    status: int
    headers: List[Tuple[bytes, bytes]]
    body: bytes


class _Entry:
    def __init__(self, request: str):
        self.request = request
        self.answer = None  # None while the first request is still being answered
        self.forget_at = None


class StoredAnswers:
    """Which keys are in use, and the answers kept for them. Safe to use from several threads."""

    RUN_IT = object()  # the key is new: the caller runs the request, then calls keep() or drop()
    IN_PROGRESS = object()  # the first request under this key has no answer yet
    ANOTHER_REQUEST = object()  # the key came with another request before

    def __init__(
        self, kept_for_s: float = KEPT_FOR_S, clock: Callable[[], float] = time.monotonic, most: int = MOST_ANSWERS_KEPT
    ):
        self.kept_for_s = kept_for_s
        self.clock = clock
        self.most = most
        self._lock = threading.Lock()
        self._entries: "OrderedDict[Tuple[str, str], _Entry]" = OrderedDict()

    def claim(self, owner: str, key: str, request: str):
        """Answers RUN_IT, IN_PROGRESS, ANOTHER_REQUEST, or the answer kept for this request."""
        with self._lock:
            self._forget_old()
            entry = self._entries.get((owner, key))
            if entry is None:
                self._entries[(owner, key)] = _Entry(request)
                return self.RUN_IT
            if entry.request != request:
                return self.ANOTHER_REQUEST
            return self.IN_PROGRESS if entry.answer is None else entry.answer

    def keep(self, owner: str, key: str, answer) -> None:
        with self._lock:
            entry = self._entries.get((owner, key))
            if entry is None:
                return
            entry.answer = answer
            entry.forget_at = self.clock() + self.kept_for_s
            self._entries.move_to_end((owner, key))
            answered = [k for k, e in self._entries.items() if e.answer is not None]
            for k in answered[: max(0, len(answered) - self.most)]:
                del self._entries[k]

    def drop(self, owner: str, key: str) -> None:
        with self._lock:
            self._entries.pop((owner, key), None)

    def _forget_old(self) -> None:
        now = self.clock()
        for k in [k for k, e in self._entries.items() if e.forget_at is not None and e.forget_at <= now]:
            del self._entries[k]


def _key_problem(key: str) -> Optional[str]:
    if not 1 <= len(key) <= LONGEST_KEY:
        return f"{KEY_HEADER} must have 1 to {LONGEST_KEY} characters"
    if not all(33 <= ord(c) <= 126 for c in key):
        return f"{KEY_HEADER} must be printable characters without spaces"
    return None


def _what_a_key_names(scope, body: bytes) -> str:
    """One value for the whole request. Each part goes in with its length, so that the same bytes cut at other
    places are another request."""
    digest = hashlib.sha256()
    for part in (scope["path"].encode(), scope.get("query_string", b""), body):
        digest.update(b"%d:" % len(part))
        digest.update(part)
    return digest.hexdigest()


def _refused_before_anything_ran(answer: "_AnswerOnItsWay") -> bool:
    """A fault of the PROTOCOL category: the request was turned away as it came in."""
    if 200 <= answer.status < 300:
        return False
    try:
        return json.loads(b"".join(answer.body))["error"]["category"] == F.FaultCategory.PROTOCOL.value
    except (ValueError, KeyError, TypeError):
        return False


def _internal_error() -> Answer:
    """What a repeat gets for a request that broke: the server's answer to it was made outside this middleware."""
    response = fault_response(
        F.make_fault(F.FaultCategory.HARDWARE_FAULT, F.HARDWARE_FAULT_INTERNAL, "Internal server error")
    )
    return Answer(response.status_code, list(response.raw_headers), response.body)


class RepeatedRequests:
    """ASGI middleware. It stands inside the token check: only a request that may be answered is looked up.

    owned_by_token: answers are kept for the token they were given under (authentication is on). Without it the
    Authorization header means nothing to the server, and must not make two requests of one.
    """

    def __init__(self, app, answers: StoredAnswers, owned_by_token: bool = False):
        self.app = app
        self.answers = answers
        self.owned_by_token = owned_by_token

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] != "POST":
            return await self.app(scope, receive, send)
        key = first_header(scope, KEY_HEADER)
        if key is None:
            return await self.app(scope, receive, send)
        problem = _key_problem(key)
        if problem is not None:
            fault = F.make_fault(F.FaultCategory.PROTOCOL, F.PROTOCOL_SCHEMA_VIOLATION, problem)
            return await fault_response(fault)(scope, receive, send)

        body = await whole_body(receive)
        if body is None:
            return  # the client went away in the middle of its request: nothing to run, nobody to answer
        owner = (first_header(scope, "Authorization") or "") if self.owned_by_token else ""
        found = self.answers.claim(owner, key, _what_a_key_names(scope, body))
        if found is StoredAnswers.ANOTHER_REQUEST:
            fault = F.make_fault(
                F.FaultCategory.PROTOCOL,
                F.PROTOCOL_IDEMPOTENCY_KEY_REUSED,
                f"Refused: this {KEY_HEADER} came with another request in the last {self.answers.kept_for_s:.0f} s. "
                "A key names one request: send a new key with a new request.",
            )
            return await fault_response(fault)(scope, receive, send)
        if found is StoredAnswers.IN_PROGRESS:
            fault = F.make_fault(
                F.FaultCategory.PROTOCOL,
                F.PROTOCOL_REQUEST_IN_PROGRESS,
                f"The first request under this {KEY_HEADER} is still being answered. Send it again later.",
                recoverable=True,
                scheduler_action=F.SchedulerAction.RETRY,
            )
            return await fault_response(fault, headers={"Retry-After": "1"})(scope, receive, send)
        if found is not StoredAnswers.RUN_IT:
            await send(
                {
                    "type": "http.response.start",
                    "status": found.status,
                    "headers": found.headers + [(REPLAYED_HEADER.lower().encode(), b"true")],
                }
            )
            return await send({"type": "http.response.body", "body": found.body})

        answer = _AnswerOnItsWay(send)
        try:
            await self.app(scope, the_body_again(body, receive), answer.send)
        except Exception:
            # It ran until it broke. The answer the client gets is made further out (the server's "internal error").
            self.answers.keep(owner, key, answer.kept() if answer.complete else _internal_error())
            raise
        except BaseException:  # cancelled: the server stops
            self.answers.drop(owner, key)
            raise
        if answer.complete and not _refused_before_anything_ran(answer):
            self.answers.keep(owner, key, answer.kept())
        else:
            self.answers.drop(owner, key)


class _AnswerOnItsWay:
    """Passes an answer on to the client and keeps a copy of it."""

    def __init__(self, send):
        self._send = send
        self._client_is_gone = False
        self.status = 0
        self.headers: List[Tuple[bytes, bytes]] = []
        self.body: List[bytes] = []
        self.complete = False

    def kept(self) -> Answer:
        return Answer(self.status, self.headers, b"".join(self.body))

    async def send(self, message):
        if message["type"] == "http.response.start":
            self.status = message["status"]
            self.headers = [(bytes(name), bytes(value)) for name, value in message.get("headers", [])]
        elif message["type"] == "http.response.body":
            self.body.append(message.get("body", b""))
            if not message.get("more_body", False):
                self.complete = True
        if self._client_is_gone:
            return
        try:
            await self._send(message)
        except Exception:
            # Nobody is there to take the answer. The application goes on to its end all the same: the copy is
            # what the client's repeat gets.
            self._client_is_gone = True
