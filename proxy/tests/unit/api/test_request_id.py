import io
import json
import uuid
from typing import Any

import httpx
import structlog
from fastapi.testclient import TestClient

from gateway.api.errors import UpstreamError
from gateway.config import Settings
from gateway.logs import configure_logging
from gateway.main import create_app


def app_with_probes(stream: io.StringIO | None = None) -> Any:
    app = create_app(Settings(_env_file=None))  # type: ignore[call-arg]
    if stream is not None:
        configure_logging(Settings(_env_file=None), stream=stream)  # type: ignore[call-arg]

    @app.get("/probe-log")
    async def probe_log() -> dict[str, str]:
        structlog.get_logger("probe").info("inside_request")
        return {"ok": "yes"}

    @app.get("/probe-error")
    async def probe_error() -> None:
        raise UpstreamError("upstream sent garbage")

    @app.get("/probe-crash")
    async def probe_crash() -> None:
        raise RuntimeError("boom")

    return app


def is_uuid(value: str) -> bool:
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


def test_every_response_gets_a_fresh_uuid_request_id() -> None:
    with TestClient(app_with_probes()) as client:
        first = client.get("/healthz").headers["x-request-id"]
        second = client.get("/v1/models").headers["x-request-id"]

    assert is_uuid(first) and is_uuid(second)
    assert first != second


def test_valid_incoming_uuid_is_kept() -> None:
    incoming = str(uuid.uuid4())
    with TestClient(app_with_probes()) as client:
        response = client.get("/healthz", headers={"X-Request-Id": incoming})

    assert response.headers["x-request-id"] == incoming


def test_invalid_incoming_id_is_replaced() -> None:
    with TestClient(app_with_probes()) as client:
        response = client.get("/healthz", headers={"X-Request-Id": "evil\nforged log line"})

    assert is_uuid(response.headers["x-request-id"])
    assert "evil" not in response.headers["x-request-id"]


def test_error_body_request_id_matches_header() -> None:
    with TestClient(app_with_probes()) as client:
        response = client.get("/probe-error")

    assert response.json()["error"]["request_id"] == response.headers["x-request-id"]


async def test_unexpected_500_also_carries_the_request_id() -> None:
    transport = httpx.ASGITransport(app=app_with_probes())
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        response = await client.get("/probe-crash")

    assert response.status_code == 500
    assert response.json()["error"]["request_id"] == response.headers["x-request-id"]


def test_logs_inside_a_request_carry_its_id_and_do_not_leak_to_the_next() -> None:
    stream = io.StringIO()
    with TestClient(app_with_probes(stream)) as client:
        rid = client.get("/probe-log").headers["x-request-id"]
        structlog.get_logger("outside").info("after_request")

    records = [json.loads(line) for line in stream.getvalue().splitlines()]
    inside = next(r for r in records if r["event"] == "inside_request")
    after = next(r for r in records if r["event"] == "after_request")
    assert inside["request_id"] == rid
    assert "request_id" not in after
