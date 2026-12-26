"""What the service's ASGI middlewares share: reading a request's body ahead of the application, and answering with
a fault."""

from typing import Optional

from fastapi.responses import JSONResponse

from squid_service import faults as F


class BodyTooLarge(Exception):
    pass


def first_header(scope, name: str) -> Optional[str]:
    """The first value of a request header, as Starlette's request.headers.get() reads it, or None."""
    wanted = name.lower().encode()
    for header, value in scope["headers"]:
        if header == wanted:
            return value.decode("latin-1")
    return None


async def whole_body(receive, most: Optional[int] = None) -> Optional[bytes]:
    """The request's body, or None when the client went away before it was whole. With `most`, reading stops with
    BodyTooLarge as soon as the body is longer than that many bytes."""
    parts = []
    size = 0
    while True:
        message = await receive()
        if message["type"] != "http.request":
            return None
        part = message.get("body", b"")
        size += len(part)
        if most is not None and size > most:
            raise BodyTooLarge()
        parts.append(part)
        if not message.get("more_body", False):
            return b"".join(parts)


def declares_a_body(scope) -> bool:
    """Whether the request's headers say that a body follows them: a Content-Length other than 0, or a
    Transfer-Encoding. Without either, an HTTP request ends with its headers."""
    length = first_header(scope, "content-length")
    return first_header(scope, "transfer-encoding") is not None or (length is not None and length.strip() != "0")


async def the_requests_body(scope, receive, most: Optional[int] = None) -> Optional[bytes]:
    """The request's body, or None when the client went away before a body it announced was whole.

    A request that announces no body is not read for one. The server answers "disconnected" to every read once the
    client is gone, also when the request was whole: an abort without a body that is sent and hung up on must
    still be an abort. (One WITH a body can still be lost that way: the server says "gone" before it hands out
    the body it holds. The API document tells clients to send a stop without a body.)
    """
    if not declares_a_body(scope):
        return b""
    return await whole_body(receive, most)


def broke_off() -> JSONResponse:
    """The answer to a request whose client went away in the middle of it. Nobody is there to read it, but an
    application that answers nothing is an error of the server to the layers around these middlewares: they
    answered 500 and recorded a hardware fault for every client that hung up."""
    fault = F.make_fault(
        F.FaultCategory.PROTOCOL, F.PROTOCOL_SCHEMA_VIOLATION, "The request ended before its body had arrived."
    )
    return JSONResponse(status_code=400, content={"error": fault.model_dump()})


def the_body_again(body: bytes, receive):
    """A receive() for the application: the body that was read already, then whatever the client sends next."""
    handed_out = False

    async def receive_again():
        nonlocal handed_out
        if not handed_out:
            handed_out = True
            return {"type": "http.request", "body": body, "more_body": False}
        return await receive()

    return receive_again


def fault_response(fault: F.Fault, headers: Optional[dict] = None) -> JSONResponse:
    return JSONResponse(status_code=F.http_status_for(fault), content={"error": fault.model_dump()}, headers=headers)
