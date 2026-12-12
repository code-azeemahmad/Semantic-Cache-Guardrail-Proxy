"""One request-log row per authenticated chat request, through the endpoint (T7.2).

The writer is real; its sink records rows instead of writing Postgres. The lifespan starts
the writer and flushes it on shutdown, so rows are read after the client closes.
"""

import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from typing import Any

import fakeredis
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from gateway.db.log_writer import RequestLogWriter
from gateway.db.request_row import RequestRow
from gateway.guardrails.runner import GuardRunner
from gateway.providers.base import ProviderTimeoutError
from gateway.ratelimit.limiter import Decision
from tests.fakes.auth import AUTH_HEADERS, TEST_ISSUED, TEST_KEY_ID, TEST_TENANT_ID
from tests.fakes.guards import make_guards
from tests.fakes.ratelimit import RecordingLimiter
from tests.unit.api.fake_provider import FakeProvider
from tests.unit.api.test_chat_cache import STREAM_SCRIPT, URL, body, build, result
from tests.unit.api.test_chat_fallback import FALLBACK, PRIMARY, Clock, PerModel


class Rows:
    def __init__(self) -> None:
        self.rows: list[RequestRow] = []

    async def __call__(self, batch: Sequence[RequestRow]) -> None:
        self.rows.extend(batch)


@pytest.fixture(scope="module")
def guards() -> GuardRunner:
    return make_guards()


@pytest.fixture
def server() -> fakeredis.FakeServer:
    return fakeredis.FakeServer()


@pytest.fixture
def provider() -> FakeProvider:
    return FakeProvider(script=list(STREAM_SCRIPT), result=result())


@contextmanager
def logged(app: FastAPI) -> Iterator[tuple[TestClient, Rows]]:
    rows = Rows()
    app.state.log_writer = RequestLogWriter(rows, interval_s=60)
    with TestClient(app, headers=AUTH_HEADERS) as client:
        yield client, rows


@pytest.fixture
def make(
    provider: FakeProvider, server: fakeredis.FakeServer, guards: GuardRunner
) -> Callable[..., FastAPI]:
    def factory(**kwargs: Any) -> FastAPI:
        return build(provider, server, guards, **kwargs)

    return factory


def only(rows: Rows) -> RequestRow:
    assert len(rows.rows) == 1, rows.rows
    return rows.rows[0]


def test_a_miss_then_a_hit(make: Callable[..., FastAPI]) -> None:
    with logged(make()) as (client, rows):
        first = client.post(URL, json=body())
        second = client.post(URL, json=body())
    miss, hit = rows.rows
    assert miss.request_id == uuid.UUID(first.headers["X-Request-Id"])
    assert (miss.tenant_id, miss.api_key_id) == (TEST_TENANT_ID, TEST_KEY_ID)
    assert (miss.model_requested, miss.model_used, miss.cache_status) == (
        "default",
        PRIMARY,
        "miss",
    )
    assert (miss.status_code, miss.outcome, miss.stream, miss.error_code) == (
        200,
        "ok",
        False,
        None,
    )
    assert (miss.tokens_in, miss.tokens_out) == (9, 2)
    assert miss.ttft_ms is None and miss.latency_ms >= 0 and miss.queue_wait_ms >= 0
    assert hit.request_id == uuid.UUID(second.headers["X-Request-Id"])
    assert (hit.cache_status, hit.model_used, hit.tokens_in, hit.tokens_out) == (
        "hit_l1",
        None,
        9,
        2,
    )


def test_a_stream_records_ttft(make: Callable[..., FastAPI]) -> None:
    with logged(make()) as (client, rows):
        client.post(URL, json=body(stream=True, stream_options={"include_usage": True}))
    row = only(rows)
    assert row.stream is True
    assert row.ttft_ms is not None and row.ttft_ms >= 0
    assert row.model_used == PRIMARY
    assert (row.tokens_in, row.tokens_out) == (9, 2)


def test_a_rate_limited_request_has_no_cache_status(make: Callable[..., FastAPI]) -> None:
    limiter = RecordingLimiter(reject=Decision(False, 0, 1500, "budget"))
    with logged(make(limiter=limiter)) as (client, rows):
        assert client.post(URL, json=body()).status_code == 429
    row = only(rows)
    assert (row.cache_status, row.outcome, row.error_code) == (
        None,
        "rate_limited",
        "budget_exceeded",
    )
    assert (row.status_code, row.tokens_in, row.tokens_out) == (429, 0, 0)


def test_a_redacted_prompt_is_flagged_but_never_stored(make: Callable[..., FastAPI]) -> None:
    prompt = "Email me at jane.doe@example.com please"
    with logged(make()) as (client, rows):
        client.post(URL, json=body(prompt))
    row = only(rows)
    assert row.guardrail_flags == {"pii": "redact"}
    assert row.cache_status == "ineligible"
    assert "jane.doe" not in repr(row)


def test_a_guardrail_block_is_blocked(make: Callable[..., FastAPI]) -> None:
    with logged(make(pii_mode="block")) as (client, rows):
        assert client.post(URL, json=body("Mail jane.doe@example.com")).status_code == 403
    row = only(rows)
    assert (row.outcome, row.error_code, row.cache_status) == (
        "blocked",
        "blocked_by_guardrail",
        None,
    )
    assert row.guardrail_flags == {"pii": "block"}


def test_a_model_that_is_not_allowed_never_stores_the_client_text(
    make: Callable[..., FastAPI],
) -> None:
    with logged(make()) as (client, rows):
        response = client.post(URL, json={**body(), "model": "my-secret-model-name"})
        assert response.status_code == 400
    row = only(rows)
    assert (row.model_requested, row.outcome, row.error_code) == (
        "unknown",
        "invalid_request",
        "model_not_allowed",
    )


def test_a_crash_is_an_error_row(make: Callable[..., FastAPI], provider: FakeProvider) -> None:
    provider.result = RuntimeError("a bug")
    with logged(make()) as (client, rows):
        assert client.post(URL, json=body()).status_code == 500
    row = only(rows)
    assert (row.status_code, row.outcome, row.error_code) == (500, "error", "internal_error")


def test_unauthenticated_requests_get_no_row(make: Callable[..., FastAPI]) -> None:
    with logged(make()) as (client, rows):
        client.post(URL, json=body(), headers={"Authorization": "Bearer nope"})
        client.get("/healthz")
    assert rows.rows == []


def test_a_fallback_answer_names_the_fallback(
    server: fakeredis.FakeServer, guards: GuardRunner
) -> None:
    from gateway.providers.breaker import BreakerConfig
    from gateway.providers.router import ModelRouter

    per_model = PerModel(errors={PRIMARY: ProviderTimeoutError("slow")})
    app = build(per_model, server, guards)  # type: ignore[arg-type]
    app.state.router = ModelRouter(per_model, BreakerConfig(), Clock())
    with logged(app) as (client, rows):
        client.post(URL, json=body())
    assert only(rows).model_used == FALLBACK


def test_client_request_id_is_kept_for_correlation(make: Callable[..., FastAPI]) -> None:
    mine = uuid.uuid4()
    with logged(make()) as (client, rows):
        client.post(URL, json=body(), headers={"X-Request-Id": str(mine)})
    assert only(rows).client_request_id == mine


def test_no_row_holds_the_api_key(make: Callable[..., FastAPI]) -> None:
    with logged(make()) as (client, rows):
        client.post(URL, json=body())
    assert TEST_ISSUED.plaintext not in repr(rows.rows)


def test_each_tenant_gets_its_own_row_whatever_the_body_or_headers_claim(
    make: Callable[..., FastAPI],
) -> None:
    from tests.unit.api.test_chat_cache import OTHER_HEADERS, OTHER_TENANT_ID

    spoof = {"X-Tenant-Id": str(TEST_TENANT_ID), "X-Api-Key-Id": str(TEST_KEY_ID)}
    with logged(make()) as (client, rows):
        mine = client.post(URL, json=body(stream=True, user=str(OTHER_TENANT_ID)))
        theirs = client.post(
            URL,
            json=body("Other tenant question", user=str(TEST_TENANT_ID)),
            headers={**OTHER_HEADERS, **spoof},
        )
    by_request = {row.request_id: row for row in rows.rows}
    first = by_request[uuid.UUID(mine.headers["X-Request-Id"])]
    second = by_request[uuid.UUID(theirs.headers["X-Request-Id"])]
    assert (first.tenant_id, first.api_key_id) == (TEST_TENANT_ID, TEST_KEY_ID)
    assert second.tenant_id == OTHER_TENANT_ID
    assert second.api_key_id != TEST_KEY_ID
    assert (first.stream, second.stream) == (True, False)


def test_a_reused_client_request_id_never_replaces_the_gateway_id(
    make: Callable[..., FastAPI],
) -> None:
    from tests.unit.api.test_chat_cache import OTHER_HEADERS

    with logged(make()) as (client, rows):
        first = client.post(URL, json=body())
        replayed = first.headers["X-Request-Id"]  # another tenant tries to collide with it
        client.post(URL, json=body("x"), headers={**OTHER_HEADERS, "X-Request-Id": replayed})
    assert len({row.request_id for row in rows.rows}) == 2
    assert rows.rows[1].client_request_id == uuid.UUID(replayed)
