"""Per-request limits (spec §2.2): the size of a body, the time a body has to arrive, and how many requests are
answered at one time. They hold for every request, with or without a token.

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
from squid_service.rest.asgi import BodyTooLarge, fault_response, the_body_again, whole_body

MEGABYTE = 1024 * 1024


# A command that stops something is answered whatever else is going on: it needs no place and is never refused.
_STOPS = re.compile(r"^/v1/(jobs/[^/]+/(abort|emergency_stop)|imaging/illumination/off|imaging/live/stop)$")


def _stops_something(scope) -> bool:
    return scope["method"] == "POST" and _STOPS.match(scope["path"]) is not None


def _size(n_bytes: int) -> str:
    return f"{n_bytes // MEGABYTE} MB" if n_bytes % MEGABYTE == 0 else f"{n_bytes} bytes"


class RequestLimits:
    """ASGI middleware, the outermost one."""

    def __init__(self, app, config: ServiceConfig):
        self.app = app
        self.most_body_bytes = config.max_body_bytes
        self.arrive_within_s = config.request_timeout_s
        self.most_at_one_time = config.max_connections
        self._lock = threading.Lock()
        self._being_answered = 0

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
            body = await asyncio.wait_for(whole_body(receive, most=self.most_body_bytes), timeout=self.arrive_within_s)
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
            return  # the client went away in the middle of its request: nothing to run, nobody to answer
        receive = the_body_again(body, receive)

        # A place is taken only now: a request that is still arriving is not being answered, whoever sends it.
        if _stops_something(scope):
            return await self.app(scope, receive, send)
        with self._lock:
            has_a_place = self._being_answered < self.most_at_one_time
            if has_a_place:
                self._being_answered += 1
        if not has_a_place:
            fault = F.make_fault(
                F.FaultCategory.PROTOCOL,
                F.PROTOCOL_TOO_MANY_CONNECTIONS,
                f"Refused: {self.most_at_one_time} requests are being answered already (open event streams among "
                "them). Send the request again later.",
                recoverable=True,
                scheduler_action=F.SchedulerAction.RETRY,
            )
            return await fault_response(fault, headers={"Retry-After": "1"})(scope, receive, send)
        try:
            await self.app(scope, receive, send)
        finally:
            with self._lock:
                self._being_answered -= 1
