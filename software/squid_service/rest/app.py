"""FastAPI app factory for the Squid Core Service."""

import secrets
import threading
from typing import Optional

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exception_handlers import http_exception_handler as default_http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

import squid.logging
from squid_service import faults as F
from squid_service.config import ServiceConfig, is_loopback
from squid_service.rest.asgi import declares_a_body
from squid_service.rest.idempotency import KEY_PARAMETER, RepeatedRequests, StoredAnswers
from squid_service.rest.limits import RequestLimits
from squid_service.rest.routers import build_routers
from squid_service.rest.sse import build_sse_router

OPEN_PATHS = {"/v1/healthz", "/v1/system/auth_status", "/openapi.json", "/docs", "/redoc"}

_log = squid.logging.get_logger("squid_service.rest.app")


def _host_name(host_header: str) -> str:
    """The name in a Host header, without the port: "localhost:8060" -> "localhost", "[::1]:8060" -> "::1"."""
    if host_header.startswith("["):
        return host_header[1:].split("]", 1)[0]
    return host_header.rsplit(":", 1)[0] if ":" in host_header else host_header


def web_page_refusal(request: Request, config: ServiceConfig) -> Optional[str]:
    """Why a request is refused as one a web page sent, or None.

    The server's clients are programs: the MCP bridge, a scheduler, a script. A page open in a browser on the same
    computer can send it requests too, and without a token nothing else tells the two apart:

    - A browser names the site a request comes from (Origin). Any site but the server's own pages is refused.
    - A page whose own name is pointed at this computer reaches the server as that name (Host). Where no token is
      required (the server then listens on this computer only), a name that is not this computer's is refused. Where
      a token is required, the server is addressed by names it cannot know, and such a page does not have the token.
    """
    host = request.headers.get("host", "")
    origin = request.headers.get("origin")
    if origin is not None and origin != f"{request.url.scheme}://{host}":
        return f"the request comes from another site ({origin})"
    if not config.auth_enabled and not is_loopback(_host_name(host)):
        return f"the server was addressed as {_host_name(host)}, which is not this computer"
    return None


def create_app(service, config: ServiceConfig) -> FastAPI:
    app = FastAPI(title="Squid Core Service", version="1.0.0")
    app.state.service = service
    app.state.config = config
    # Set while the server that runs this app stops (CoreServiceServer): the open event streams end themselves
    app.state.server_stopping = threading.Event()
    app.state.stored_answers = StoredAnswers()

    @app.exception_handler(F.FaultError)
    async def fault_handler(request: Request, exc: F.FaultError):
        return JSONResponse(status_code=F.http_status_for(exc.fault), content={"error": exc.fault.model_dump()})

    @app.exception_handler(RequestValidationError)
    async def validation_handler(request: Request, exc: RequestValidationError):
        fault = F.make_fault(
            F.FaultCategory.PROTOCOL,
            F.PROTOCOL_SCHEMA_VIOLATION,
            "Request schema violation",
            detail={"errors": jsonable_encoder(exc.errors())},
        )
        return JSONResponse(status_code=422, content={"error": fault.model_dump()})

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException):
        # Turn an unmatched route (404) into a canonical PROTOCOL_UNKNOWN_RESOURCE
        # fault so scheduler clients get the same {"error": Fault} envelope everywhere.
        if exc.status_code == 404:
            fault = F.make_fault(
                F.FaultCategory.PROTOCOL,
                F.PROTOCOL_UNKNOWN_RESOURCE,
                "Resource not found",
                detail={"path": request.url.path},
            )
            return JSONResponse(status_code=404, content={"error": fault.model_dump()})
        if exc.status_code == 405:
            fault = F.make_fault(
                F.FaultCategory.PROTOCOL,
                F.PROTOCOL_UNKNOWN_RESOURCE,
                "Method not allowed",
                detail={"path": request.url.path, "method": request.method},
            )
            return JSONResponse(status_code=405, content={"error": fault.model_dump()}, headers=exc.headers)
        # Any other HTTP error falls back to FastAPI's default handler.
        return await default_http_exception_handler(request, exc)

    @app.exception_handler(Exception)
    async def internal_error_handler(request: Request, exc: Exception):
        # Any exception that escaped the service layer (not a FaultError): log the
        # full traceback server-side, but return a sanitized canonical fault with a
        # fixed message (URS API-ERR-003 -- never leak str(exc)/internals to clients).
        _log.exception("Unhandled exception handling %s %s", request.method, request.url.path)
        fault = F.make_fault(
            F.FaultCategory.HARDWARE_FAULT,
            F.HARDWARE_FAULT_INTERNAL,
            "Internal server error",
        )
        fault_log = getattr(getattr(request.app.state, "service", None), "fault_log", None)
        if fault_log is not None:
            try:
                fault = fault_log.record(fault)
            except Exception:
                _log.exception("failed to record internal-error fault")
        return JSONResponse(status_code=F.http_status_for(fault), content={"error": fault.model_dump()})

    # Added first, so it is asked last: only a request that passed the checks below is looked up or stored.
    app.add_middleware(RepeatedRequests, answers=app.state.stored_answers, owned_by_token=config.auth_enabled)

    # Added second, so they are asked after the token check and before the lookup above: a body is read, and a
    # place taken, only for a request that may be answered.
    app.add_middleware(RequestLimits, config=config)

    @app.middleware("http")
    async def bearer_auth(request: Request, call_next):
        # The open paths are open to be read, by a request that brings nothing. Everything else needs the token:
        # a request that passes here has the body it announces waited for.
        reads = request.method in ("GET", "HEAD") and not declares_a_body(request.scope)
        open_to_all = reads and request.url.path in OPEN_PATHS
        if config.auth_enabled and not open_to_all:
            header = request.headers.get("authorization", "")
            token = header[7:] if header.startswith("Bearer ") else ""
            # Compared as bytes: compare_digest refuses text with a character outside ASCII, which a caller may
            # send. A header's text is its bytes read as latin-1, so this gives back the bytes as they were sent.
            # The configured token is ASCII (ServiceConfig refuses another).
            sent, wanted = token.encode("latin-1"), config.auth_token.encode("ascii")
            if not (token and secrets.compare_digest(sent, wanted)):
                fault = F.make_fault(F.FaultCategory.PROTOCOL, F.PROTOCOL_AUTH, "Missing or invalid bearer token")
                return JSONResponse(status_code=401, content={"error": fault.model_dump()})
        return await call_next(request)

    # Added last, so it is asked first of all: also for the paths that need no token.
    @app.middleware("http")
    async def programs_only(request: Request, call_next):
        refusal = web_page_refusal(request, config)
        if refusal is not None:
            fault = F.make_fault(F.FaultCategory.PROTOCOL, F.PROTOCOL_FORBIDDEN, f"Refused: {refusal}")
            return JSONResponse(status_code=403, content={"error": fault.model_dump()})
        return await call_next(request)

    for router in build_routers():
        app.include_router(router)
    app.include_router(build_sse_router())

    described = app.openapi

    def openapi_with_the_key_on_every_post():
        first_time = app.openapi_schema is None
        schema = described()
        if first_time:
            for operations in schema["paths"].values():
                if "post" in operations:
                    operations["post"].setdefault("parameters", []).append(KEY_PARAMETER)
        return schema

    app.openapi = openapi_with_the_key_on_every_post
    return app
