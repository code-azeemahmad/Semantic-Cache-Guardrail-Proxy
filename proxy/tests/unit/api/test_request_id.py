import asyncio
import io
import json
import uuid
from typing import Any

import httpx
import structlog
from fastapi.responses import JSONResponse, Response
from fastapi.testclient import TestClient
from starlette.background import BackgroundTask

from gateway.api.errors import UpstreamError
from gateway.api.request_id import RequestIdMiddleware
from gateway.config import Settings
from gateway.logs import configure_logging
from gateway.main import create_app
from tests.fakes.auth import AUTH_HEADERS, make_authenticator
from tests.fakes.ratelimit import make_rate_gate


def app_with_probes(stream: io.StringIO | None = None) -> Any:
    app = create_app(
        Settings(_env_file=None), authenticator=make_authenticator(), rate_gate=make_rate_gate()
    )  # type: ignore[call-arg]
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
    with TestClient(headers=AUTH_HEADERS, app=app_with_probes()) as client:
        first = client.get("/healthz").headers["x-request-id"]
        second = client.get("/v1/models").headers["x-request-id"]

    assert is_uuid(first) and is_uuid(second)
    assert first != second


def test_incoming_uuid_never_becomes_the_request_id() -> None:
    # Retries reuse client IDs, and a tenant could replay another tenant's ID: the
    # gateway's request_id (unique in the request log) is always its own.
    incoming = str(uuid.uuid4())
    with TestClient(headers=AUTH_HEADERS, app=app_with_probes()) as client:
        first = client.get("/healthz", headers={"X-Request-Id": incoming})
        retry = client.get("/healthz", headers={"X-Request-Id": incoming})

    ids = {first.headers["x-request-id"], retry.headers["x-request-id"], incoming}
    assert len(ids) == 3 and all(is_uuid(i) for i in ids)


def test_valid_incoming_uuid_is_logged_as_client_request_id() -> None:
    incoming = str(uuid.uuid4()).upper()
    stream = io.StringIO()
    with TestClient(headers=AUTH_HEADERS, app=app_with_probes(stream)) as client:
        rid = client.get("/probe-log", headers={"X-Request-Id": incoming}).headers["x-request-id"]

    records = [json.loads(line) for line in stream.getvalue().splitlines()]
    inside = next(r for r in records if r["event"] == "inside_request")
    assert inside["request_id"] == rid
    assert inside["client_request_id"] == incoming.lower()  # normalised form


def test_invalid_incoming_id_is_not_logged() -> None:
    stream = io.StringIO()
    with TestClient(headers=AUTH_HEADERS, app=app_with_probes(stream)) as client:
        client.get("/probe-log", headers={"X-Request-Id": "evil\nforged log line"})

    assert "evil" not in stream.getvalue() and "client_request_id" not in stream.getvalue()


def test_invalid_incoming_id_is_replaced() -> None:
    with TestClient(headers=AUTH_HEADERS, app=app_with_probes()) as client:
        response = client.get("/healthz", headers={"X-Request-Id": "evil\nforged log line"})

    assert is_uuid(response.headers["x-request-id"])
    assert "evil" not in response.headers["x-request-id"]


def test_error_body_request_id_matches_header() -> None:
    with TestClient(headers=AUTH_HEADERS, app=app_with_probes()) as client:
        response = client.get("/probe-error")

    assert response.json()["error"]["request_id"] == response.headers["x-request-id"]


async def test_unexpected_500_also_carries_the_request_id() -> None:
    transport = httpx.ASGITransport(app=app_with_probes())
    async with httpx.AsyncClient(
        transport=transport, base_url="http://t", headers=AUTH_HEADERS
    ) as client:
        response = await client.get("/probe-crash")

    assert response.status_code == 500
    assert response.json()["error"]["request_id"] == response.headers["x-request-id"]


def test_logs_inside_a_request_carry_its_id_and_do_not_leak_to_the_next() -> None:
    stream = io.StringIO()
    with TestClient(headers=AUTH_HEADERS, app=app_with_probes(stream)) as client:
        rid = client.get("/probe-log").headers["x-request-id"]
        structlog.get_logger("outside").info("after_request")

    records = [json.loads(line) for line in stream.getvalue().splitlines()]
    inside = next(r for r in records if r["event"] == "inside_request")
    after = next(r for r in records if r["event"] == "after_request")
    assert inside["request_id"] == rid
    assert "request_id" not in after


# ---------- access log (T1.5a) ----------


def test_access_line_has_method_path_status_duration_and_no_query_or_client() -> None:
    app = create_app(
        Settings(_env_file=None), authenticator=make_authenticator(), rate_gate=make_rate_gate()
    )  # type: ignore[call-arg]
    stream = io.StringIO()
    configure_logging(Settings(_env_file=None), stream=stream)  # type: ignore[call-arg]
    with TestClient(headers=AUTH_HEADERS, app=app) as client:
        response = client.get("/healthz?api_key=jane@example.com")

    lines = [json.loads(raw) for raw in stream.getvalue().splitlines()]
    [line] = [entry for entry in lines if entry["event"] == "request_completed"]
    assert line["method"] == "GET" and line["path"] == "/healthz" and line["status"] == 200
    assert isinstance(line["duration_ms"], float) and line["duration_ms"] >= 0
    assert line["request_id"] == response.headers["x-request-id"]
    assert "jane@example.com" not in stream.getvalue() and "client" not in line


def test_access_line_maps_unknown_methods_to_other() -> None:
    app = create_app(
        Settings(_env_file=None), authenticator=make_authenticator(), rate_gate=make_rate_gate()
    )  # type: ignore[call-arg]
    stream = io.StringIO()
    configure_logging(Settings(_env_file=None), stream=stream)  # type: ignore[call-arg]
    with TestClient(headers=AUTH_HEADERS, app=app) as client:
        client.request("JANEATEXAMPLE", "/healthz")

    lines = [json.loads(raw) for raw in stream.getvalue().splitlines()]
    [line] = [entry for entry in lines if entry["event"] == "request_completed"]
    assert line["method"] == "OTHER" and "JANE" not in stream.getvalue()


async def test_principal_log_fields_do_not_outlive_the_request() -> None:
    """Two requests in one task context: the second must not inherit the first's tenant."""

    async def inner(scope: Any, receive: Any, send: Any) -> None:
        if scope["path"] == "/authed":
            structlog.contextvars.bind_contextvars(tenant_id="t-1", key_id="k-1")
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Any) -> None:
        return None

    stream = io.StringIO()
    configure_logging(Settings(_env_file=None), stream=stream)  # type: ignore[call-arg]
    middleware = RequestIdMiddleware(inner)
    for path in ("/authed", "/anonymous"):
        scope = {"type": "http", "method": "GET", "path": path, "headers": []}
        await middleware(scope, receive, send)

    lines = [json.loads(line) for line in stream.getvalue().splitlines()]
    completed = [e for e in lines if e["event"] == "request_completed"]
    assert completed[0]["tenant_id"] == "t-1"
    assert "tenant_id" not in completed[1] and "key_id" not in completed[1]


def test_duration_ends_at_the_last_response_byte_not_after_background_work() -> None:
    app = create_app(
        Settings(_env_file=None), authenticator=make_authenticator(), rate_gate=make_rate_gate()
    )  # type: ignore[call-arg]
    stream = io.StringIO()
    configure_logging(Settings(_env_file=None), stream=stream)  # type: ignore[call-arg]

    @app.get("/probe-background")
    async def probe_background() -> Response:
        return JSONResponse({"ok": "yes"}, background=BackgroundTask(asyncio.sleep, 0.3))

    with TestClient(app=app) as client:
        client.get("/probe-background")

    lines = [json.loads(raw) for raw in stream.getvalue().splitlines()]
    [line] = [entry for entry in lines if entry["event"] == "request_completed"]
    assert line["duration_ms"] < 200  # the 300 ms background task is not the client's wait
