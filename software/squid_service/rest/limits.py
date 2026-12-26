"""Per-request limits (spec §2.2): the size of a body, the time a body has to arrive, and how many requests are
answered at one time.

They stand inside the token check. Where a token is required the server may be reached from other computers, and
a caller without the token is answered from its headers alone: nothing of its request is read or waited for (the
paths that need no token are open only to a GET or HEAD that announces no body, and no body is read for those).

Not here: a limit on how long an answer may take. A request that moves hardware is answered when the hardware is
done, and that time is the hardware's. Nor a bound on open connections: uvicorn's limit_concurrency refuses every
request once that many connections are open, and it never closes one that sends nothing, so a few silent
connections would lock every client out.
"""

import asyncio
import re
import threading

from squid_service import faults as F
from squid_service.config import ServiceConfig
from squid_service.rest.asgi import BodyTooLarge, broke_off, fault_response, the_body_again, the_requests_body

MEGABYTE = 1024 * 1024


# A command that stops something has a place of its own kind: open event streams and long commands never keep it
# out. A bounded number all the same. An abort waits for its run to stop, for minutes if it must, and a client that
# asks again every second would otherwise use up every thread the server has for handlers (40: Starlette's pool),
# after which no request gets an answer. The others' places and these together stay within those threads.
STOP_PLACES = 8
_STOPS = re.compile(r"^/v1/(jobs/[^/]+/(abort|emergency_stop)|imaging/illumination/off|imaging/live/stop)$")


def _stops_something(scope) -> bool:
    return scope["method"] == "POST" and _STOPS.match(scope["path"]) is not None


def _size(n_bytes: int) -> str:
    return f"{n_bytes // MEGABYTE} MB" if n_bytes % MEGABYTE == 0 else f"{n_bytes} bytes"


class _Places:
    """A bounded number of requests that are answered at one time."""

    def __init__(self, most: int, of_what: str):
        self.most = most
        self.of_what = of_what
        self._taken = 0
        self._lock = threading.Lock()

    def take(self) -> bool:
        with self._lock:
            if self._taken >= self.most:
                return False
            self._taken += 1
            return True

    def give_back(self) -> None:
        with self._lock:
            self._taken -= 1


class RequestLimits:
    """ASGI middleware. It holds a request back until its body is there, which is what bounds the body's size and
    the time it may take to arrive."""

    def __init__(self, app, config: ServiceConfig):
        self.app = app
        self.most_body_bytes = config.max_body_bytes
        self.arrive_within_s = config.request_timeout_s
        self._places = _Places(
            config.max_connections, "requests are being answered already (open event streams among them)"
        )
        self._stop_places = _Places(STOP_PLACES, "commands that stop something are being answered already")

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        too_large = F.make_fault(
            F.FaultCategory.PROTOCOL,
            F.PROTOCOL_BODY_TOO_LARGE,
            f"Refused: the request's body is larger than {_size(self.most_body_bytes)}.",
        )
        declared = dict(scope["headers"]).get(b"content-length", b"")
        if declared.isdigit() and int(declared) > self.most_body_bytes:
            return await fault_response(too_large)(scope, receive, send)
        try:
            body = await asyncio.wait_for(
                the_requests_body(scope, receive, most=self.most_body_bytes), timeout=self.arrive_within_s
            )
        except BodyTooLarge:
            return await fault_response(too_large)(scope, receive, send)
        except asyncio.TimeoutError:
            fault = F.make_fault(
                F.FaultCategory.PROTOCOL,
                F.PROTOCOL_REQUEST_TIMEOUT,
                f"Refused: the request's body did not arrive within {self.arrive_within_s:g} s.",
                recoverable=True,
                scheduler_action=F.SchedulerAction.RETRY,
            )
            # What arrived is half a request: nothing more can be read on this connection.
            return await fault_response(fault, headers={"Connection": "close"})(scope, receive, send)
        if body is None:
            return await broke_off()(scope, receive, send)  # nothing runs

        # A place is taken only now: a request that is still arriving is not being answered.
        places = self._stop_places if _stops_something(scope) else self._places
        if not places.take():
            fault = F.make_fault(
                F.FaultCategory.PROTOCOL,
                F.PROTOCOL_TOO_MANY_CONNECTIONS,
                f"Refused: {places.most} {places.of_what}. Send the request again later.",
                recoverable=True,
                scheduler_action=F.SchedulerAction.RETRY,
            )
            return await fault_response(fault, headers={"Retry-After": "1"})(scope, receive, send)
        try:
            await self.app(scope, the_body_again(body, receive), send)
        finally:
            places.give_back()
