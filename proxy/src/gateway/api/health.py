"""Readiness probe (docs/api.md section 3, T6.6). No auth; never exposed publicly.

`GET /readyz` reports each dependency as `ok` or `degraded` and is 200 unless Postgres and
Redis are both down (then no key can be checked: 503). Every check is bounded and none raises;
an error's text is never returned (connection strings can hold credentials) or logged.
"""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any, Final

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text

from gateway.api import app_state
from gateway.ratelimit.gate import RateLimitGate

logger = structlog.get_logger(__name__)
router = APIRouter()

REDIS_TIMEOUT_S: Final = 0.5
POSTGRES_TIMEOUT_S: Final = 2.0
OLLAMA_TIMEOUT_S: Final = 2.5  # OllamaProvider.health_check has its own 2 s
OK: Final = "ok"
DEGRADED: Final = "degraded"


async def _up(name: str, check: Callable[[], Awaitable[Any]], timeout_s: float) -> bool:
    try:
        async with asyncio.timeout(timeout_s):
            result = await check()
    except Exception as exc:  # timeout or any store error: down (class only, never the text)
        logger.debug("readiness_check_failed", outcome=name, error_class=type(exc).__name__)
        return False
    return result is not False


async def _redis_up(request: Request) -> bool:
    redis = getattr(request.app.state, "redis", None)
    if redis is None:
        return False
    return await _up("redis", redis.ping, REDIS_TIMEOUT_S)


async def _postgres_up(request: Request) -> bool:
    sessions = getattr(request.app.state, "sessions", None)
    if sessions is None:
        return False

    async def select_one() -> None:
        async with sessions() as session:
            await session.execute(text("SELECT 1"))

    return await _up("postgres", select_one, POSTGRES_TIMEOUT_S)


async def _ollama_up(request: Request) -> bool:
    provider = getattr(request.app.state, "provider", None)
    if provider is None:
        return False
    return await _up("ollama", provider.health_check, OLLAMA_TIMEOUT_S)


def _label(up: bool) -> str:
    return OK if up else DEGRADED


@router.get("/readyz", include_in_schema=False)
async def readyz(request: Request) -> JSONResponse:
    redis_up, postgres_up, ollama_up = await asyncio.gather(
        _redis_up(request), _postgres_up(request), _ollama_up(request)
    )
    gate = getattr(request.app.state, "rate_gate", None)
    limits_in_memory = isinstance(gate, RateLimitGate) and gate.degraded
    semantic = app_state.semantic(request)
    dependencies = {
        "redis": _label(redis_up and not limits_in_memory),
        "postgres": _label(postgres_up),
        "qdrant": _label(semantic is not None and semantic.ready),
        "ollama": _label(ollama_up),
    }
    body: dict[str, Any] = {"status": OK, "dependencies": dependencies}
    if any(state != OK for state in dependencies.values()):
        body["status"] = DEGRADED
    if semantic is not None and not semantic.ready and semantic.last_failure is not None:
        body["detail"] = {"qdrant": semantic.last_failure}  # an error class name only
    if not redis_up and not postgres_up:
        body["status"] = "unavailable"
        return JSONResponse(body, status_code=503)
    return JSONResponse(body)
