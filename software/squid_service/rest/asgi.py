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
