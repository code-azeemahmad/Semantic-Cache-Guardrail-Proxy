"""`/v1` authentication dependency (docs/design.md step 2).

Runs before the route; on success the Principal is on `request.state.principal` and its
tenant_id/key_id are bound to the log context. Moves into the orchestrator with T4.4.
"""

import structlog
from fastapi import Request

from gateway.api.errors import AuthenticationError
from gateway.auth.lookup import Authenticator, Principal


def _authenticator(request: Request) -> Authenticator:
    authenticator = getattr(request.app.state, "authenticator", None)
    if not isinstance(authenticator, Authenticator):
        raise RuntimeError("authenticator missing: the app lifespan has not started")
    return authenticator


async def require_principal(request: Request) -> Principal:
    values = request.headers.getlist("authorization")
    if len(values) > 1:
        raise AuthenticationError()  # ambiguous: never pick one of several credentials
    principal = await _authenticator(request).authenticate(values[0] if values else None)
    request.state.principal = principal
    structlog.contextvars.bind_contextvars(
        tenant_id=str(principal.tenant_id), key_id=str(principal.key_id)
    )
    return principal
