"""Request body cap (docs/api.md section 4): over MAX_BODY_BYTES → 413 `request_too_large`.

A pure ASGI middleware that wraps `receive`: when the body is read (FastAPI parsing a JSON
body), a declared Content-Length over the cap, or streamed bytes that pass it, raise
Starlette's HTTPException(413). FastAPI re-raises HTTPException from body parsing, so the
single error handler (errors.py) answers in the OpenAI shape. A route that never reads its body
is unaffected.

Not FastAPI's own `max_body_size`: for a declared Content-Length over the limit, Starlette's
limiter replaces whatever response the app sends with a plain-text 413, which would break the
documented error shape.
"""

from typing import Final

from starlette.exceptions import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

MAX_BODY_BYTES: Final = 256 * 1024


def _declared_length(scope: Scope) -> int | None:
    for name, value in scope.get("headers", []):
        if name == b"content-length":
            try:
                return int(value)
            except ValueError:
                return None  # a malformed header is the server's (uvicorn's) problem
    return None


class BodyLimitMiddleware:
    def __init__(self, app: ASGIApp, max_body_bytes: int = MAX_BODY_BYTES) -> None:
        self.app = app
        self.max_body_bytes = max_body_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        declared = _declared_length(scope)
        limit = self.max_body_bytes
        received = 0

        async def receive_with_limit() -> Message:
            nonlocal received
            if declared is not None and declared > limit:
                raise HTTPException(status_code=413)
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise HTTPException(status_code=413)
            return message

        await self.app(scope, receive_with_limit, send)
