"""GET /readyz (T6.6, docs/api.md section 3): each dependency `ok` or `degraded`; 200 unless
Postgres and Redis are both down. Bounded, never raises, never echoes an error's text."""

import asyncio
import time
import uuid
from typing import Any

import httpx
import pytest
from structlog.testing import capture_logs

from gateway.config import Settings
from gateway.main import create_app
from gateway.pipeline.l2 import SemanticLookup
from tests.fakes.auth import DEFAULT_POLICY, make_authenticator
from tests.fakes.guards import make_guards
from tests.fakes.ratelimit import RecordingLimiter, make_rate_gate
from tests.unit.api.fake_provider import FakeProvider

SECRET = "postgres://user:hunter2@db/secret-host"  # noqa: S105 - fake, must not leak


class Redis:
    def __init__(self, error: Exception | None = None, hang: bool = False) -> None:
        self.error, self.hang = error, hang

    async def ping(self) -> bool:
        if self.hang:
            await asyncio.sleep(30)
        if self.error is not None:
            raise self.error
        return True


class Sessions:
    """Stands in for the async sessionmaker: `async with sessions() as session`."""

    def __init__(self, error: Exception | None = None, hang: bool = False) -> None:
        self.error, self.hang = error, hang

    def __call__(self) -> "Sessions":
        return self

    async def __aenter__(self) -> "Sessions":
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def execute(self, statement: Any) -> None:
        if self.hang:
            await asyncio.sleep(30)
        if self.error is not None:
            raise self.error


class Ollama(FakeProvider):
    def __init__(self, up: bool = True) -> None:
        super().__init__()
        self.up = up

    async def health_check(self) -> bool:
        return self.up


def l2(ready: bool, failure: str | None = None) -> SemanticLookup:
    lookup = SemanticLookup(
        object(),  # type: ignore[arg-type]
        object(),  # type: ignore[arg-type]
        object(),  # type: ignore[arg-type]
        None,
        timeout_s=0.25,
        embedding_model="m",
    )
    lookup._ready = ready  # noqa: SLF001
    lookup._last_failure = failure  # noqa: SLF001
    return lookup


def app_with(
    *,
    redis: Any = None,
    sessions: Any = None,
    provider: FakeProvider | None = None,
    semantic: SemanticLookup | None = None,
    limiter: RecordingLimiter | None = None,
    log_level: str = "INFO",
) -> Any:
    app = create_app(
        Settings(_env_file=None, log_level=log_level),  # type: ignore[call-arg]
        provider=provider or Ollama(),
        authenticator=make_authenticator(),
        rate_gate=make_rate_gate(limiter or RecordingLimiter()),
        guards=make_guards(),
        semantic=semantic if semantic is not None else l2(True),
    )
    app.state.redis = redis if redis is not None else Redis()
    app.state.sessions = sessions if sessions is not None else Sessions()
    return app


async def ready(app: Any) -> httpx.Response:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://gw"
    ) as client:
        return await client.get("/readyz")


async def test_everything_up_is_200_and_ok() -> None:
    response = await ready(app_with())
    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "dependencies": {"redis": "ok", "postgres": "ok", "qdrant": "ok", "ollama": "ok"},
    }


async def test_ollama_down_is_degraded_but_200() -> None:
    response = await ready(app_with(provider=Ollama(up=False)))
    assert response.status_code == 200
    assert response.json()["status"] == "degraded"
    assert response.json()["dependencies"]["ollama"] == "degraded"


async def test_qdrant_not_ready_is_degraded_and_names_the_failure_class() -> None:
    response = await ready(app_with(semantic=l2(False, "CollectionMismatchError")))
    body = response.json()
    assert response.status_code == 200
    assert body["dependencies"]["qdrant"] == "degraded"
    assert body["detail"] == {"qdrant": "CollectionMismatchError"}


async def test_no_semantic_cache_at_all_is_degraded() -> None:
    app = app_with()
    app.state.semantic = None
    assert (await ready(app)).json()["dependencies"]["qdrant"] == "degraded"


def failed_checks(logs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [entry for entry in logs if entry["event"] == "readiness_check_failed"]


async def test_redis_failing_is_degraded_but_200() -> None:
    app = app_with(redis=Redis(error=ConnectionError(SECRET)), log_level="DEBUG")  # before capture
    with capture_logs() as logs:
        response = await ready(app)
    assert response.status_code == 200
    assert response.json()["dependencies"]["redis"] == "degraded"
    assert "hunter2" not in response.text and "secret-host" not in response.text
    assert [(e["outcome"], e["error_class"]) for e in failed_checks(logs)] == [
        ("redis", "ConnectionError")
    ]
    assert "hunter2" not in repr(logs) and "secret-host" not in repr(logs)


async def test_postgres_failing_is_degraded_but_200() -> None:
    app = app_with(sessions=Sessions(error=RuntimeError(SECRET)), log_level="DEBUG")
    with capture_logs() as logs:
        response = await ready(app)
    assert response.status_code == 200
    assert response.json()["dependencies"]["postgres"] == "degraded"
    assert "hunter2" not in response.text
    assert [(e["outcome"], e["error_class"]) for e in failed_checks(logs)] == [
        ("postgres", "RuntimeError")
    ]
    assert "hunter2" not in repr(logs) and "secret-host" not in repr(logs)


async def test_redis_and_postgres_both_down_is_503() -> None:
    app = app_with(redis=Redis(error=OSError()), sessions=Sessions(error=OSError()))
    response = await ready(app)
    assert response.status_code == 503
    assert response.json()["status"] == "unavailable"
    assert response.json()["dependencies"]["redis"] == "degraded"
    assert response.json()["dependencies"]["postgres"] == "degraded"


async def test_the_in_memory_limiter_makes_redis_degraded_even_if_it_answers_a_ping() -> None:
    limiter = RecordingLimiter(down=True)
    app = app_with(limiter=limiter)
    gate = app.state.rate_gate
    await gate.admit(uuid.uuid4(), DEFAULT_POLICY, now_ms=0, reserve=1)  # switches to memory
    assert gate.degraded
    response = await ready(app)
    assert response.status_code == 200
    assert response.json()["dependencies"]["redis"] == "degraded"


async def test_a_hanging_dependency_cannot_hang_the_probe() -> None:
    app = app_with(redis=Redis(hang=True), sessions=Sessions(hang=True))
    started = time.monotonic()
    response = await ready(app)
    assert time.monotonic() - started < 4
    assert response.status_code == 503  # neither answered in time


async def test_the_probe_does_not_need_auth_and_is_not_a_chat_request() -> None:
    response = await ready(app_with())
    assert response.status_code == 200
    assert "X-Request-Id" in response.headers


async def test_an_app_without_stores_reports_them_degraded_not_an_error() -> None:
    app = create_app(
        Settings(_env_file=None),  # type: ignore[call-arg]
        provider=Ollama(),
        authenticator=make_authenticator(),
        rate_gate=make_rate_gate(RecordingLimiter()),
        guards=make_guards(),
    )
    response = await ready(app)
    assert response.status_code == 503
    assert response.json()["dependencies"]["redis"] == "degraded"


@pytest.mark.parametrize("path", ["/healthz"])
async def test_healthz_is_still_always_200(path: str) -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_with(redis=Redis(error=OSError()))),
        base_url="http://gw",
    ) as client:
        assert (await client.get(path)).status_code == 200
