"""GET /metrics and the metric hook points through the endpoint (T7.1, design.md section 9).

Counters live in the process-wide registry, so every assertion compares against a reading
taken before the request.
"""

from collections.abc import Iterator

import fakeredis
import pytest
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY

from gateway.guardrails.runner import GuardRunner
from gateway.providers.base import ProviderTimeoutError
from gateway.providers.breaker import BreakerConfig
from gateway.providers.router import ModelRouter
from gateway.ratelimit.limiter import Decision
from tests.fakes.auth import AUTH_HEADERS, TEST_ISSUED, TEST_TENANT_ID
from tests.fakes.guards import make_guards
from tests.fakes.ratelimit import RecordingLimiter
from tests.unit.api.fake_provider import FakeProvider
from tests.unit.api.test_chat_cache import STREAM_SCRIPT, URL, body, build, result
from tests.unit.api.test_chat_fallback import FALLBACK, PRIMARY, Clock, PerModel

TENANT = str(TEST_TENANT_ID)
MARKED_PROMPT = "Tell me about the zebra-quokka-7731 migration"


def value(name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


@pytest.fixture(scope="module")
def guards() -> GuardRunner:
    return make_guards()


@pytest.fixture
def server() -> fakeredis.FakeServer:
    return fakeredis.FakeServer()


@pytest.fixture
def provider() -> FakeProvider:
    return FakeProvider(script=list(STREAM_SCRIPT), result=result())


@pytest.fixture
def client(
    provider: FakeProvider, server: fakeredis.FakeServer, guards: GuardRunner
) -> Iterator[TestClient]:
    with TestClient(build(provider, server, guards), headers=AUTH_HEADERS) as test_client:
        yield test_client


def test_metrics_is_prometheus_text_without_auth(client: TestClient) -> None:
    response = client.get("/metrics", headers={"Authorization": ""})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert "# TYPE requests_total counter" in response.text


def test_miss_then_l1_hit_are_counted(client: TestClient) -> None:
    miss = value("requests_total", tenant=TENANT, status="200", cache="miss")
    hit = value("requests_total", tenant=TENANT, status="200", cache="hit_l1")
    layer = value("cache_hits_total", layer="l1")
    latency = value("request_latency_seconds_count", cache="hit_l1")
    waits = value("queue_wait_seconds_count")
    assert client.post(URL, json=body()).headers["X-Cache"] == "MISS"
    assert client.post(URL, json=body()).headers["X-Cache"] == "HIT-L1"
    assert value("requests_total", tenant=TENANT, status="200", cache="miss") == miss + 1
    assert value("requests_total", tenant=TENANT, status="200", cache="hit_l1") == hit + 1
    assert value("cache_hits_total", layer="l1") == layer + 1
    assert value("request_latency_seconds_count", cache="hit_l1") == latency + 1
    assert value("queue_wait_seconds_count") == waits + 1  # only the miss took a slot


def test_stream_records_ttft_and_throughput(client: TestClient) -> None:
    ttft = value("ttft_seconds_count", model=PRIMARY)
    tps = value("upstream_tokens_per_second_count", model=PRIMARY)
    response = client.post(URL, json=body(stream=True, stream_options={"include_usage": True}))
    assert response.status_code == 200
    assert value("ttft_seconds_count", model=PRIMARY) == ttft + 1
    assert value("upstream_tokens_per_second_count", model=PRIMARY) == tps + 1


def test_unauthenticated_request_has_no_tenant_or_cache(client: TestClient) -> None:
    before = value("requests_total", tenant="none", status="401", cache="none")
    assert (
        client.post(URL, json=body(), headers={"Authorization": "Bearer nope"}).status_code == 401
    )
    assert value("requests_total", tenant="none", status="401", cache="none") == before + 1


def test_a_crash_is_recorded_as_500_not_499(
    provider: FakeProvider, server: fakeredis.FakeServer, guards: GuardRunner
) -> None:
    provider.result = RuntimeError("a bug")
    before = value("requests_total", tenant=TENANT, status="500", cache="miss")
    with TestClient(build(provider, server, guards), headers=AUTH_HEADERS) as client:
        assert client.post(URL, json=body()).status_code == 500
    assert value("requests_total", tenant=TENANT, status="500", cache="miss") == before + 1


def test_pii_in_a_prompt_never_reaches_the_exposition(client: TestClient) -> None:
    client.post(URL, json=body("Email me at jane.doe@example.com please"))
    assert "jane.doe" not in client.get("/metrics").text


def test_rate_limited_is_counted_by_reason(
    provider: FakeProvider, server: fakeredis.FakeServer, guards: GuardRunner
) -> None:
    limiter = RecordingLimiter(reject=Decision(False, 0, 1500, "rate"))
    app = build(provider, server, guards, limiter=limiter)
    rejected = value("rate_limited_total", reason="rate")
    requests = value("requests_total", tenant=TENANT, status="429", cache="none")
    with TestClient(app, headers=AUTH_HEADERS) as client:
        assert client.post(URL, json=body()).status_code == 429
    assert value("rate_limited_total", reason="rate") == rejected + 1
    assert value("requests_total", tenant=TENANT, status="429", cache="none") == requests + 1


def test_guardrail_redaction_is_counted(client: TestClient) -> None:
    before = value("guardrail_events_total", type="pii", action="redact")
    response = client.post(URL, json=body("Email me at jane.doe@example.com please"))
    assert response.headers["X-Guardrail"] == "pii-redacted"
    assert value("guardrail_events_total", type="pii", action="redact") == before + 1


def test_breaker_gauge_and_fallback_counter(
    server: fakeredis.FakeServer, guards: GuardRunner
) -> None:
    per_model = PerModel(errors={PRIMARY: ProviderTimeoutError("slow")})
    app = build(per_model, server, guards)  # type: ignore[arg-type]
    app.state.router = ModelRouter(per_model, BreakerConfig(), Clock())
    fallbacks = value("fallback_total")
    with TestClient(app, headers=AUTH_HEADERS) as client:
        for _ in range(3):  # three timeouts in a row open the primary's breaker
            assert client.post(URL, json=body()).headers["X-Model-Used"] == FALLBACK
        client.get("/metrics")
        assert value("breaker_state", model=PRIMARY) == 2
        assert value("breaker_state", model=FALLBACK) == 0
        assert value("queue_depth") == 0
    assert value("fallback_total") == fallbacks + 3


def test_queue_capacity_is_max_queue_from_settings(client: TestClient) -> None:
    client.get("/metrics")

    assert value("queue_capacity") == client.app.state.settings.max_queue  # type: ignore[attr-defined]


def test_ratelimit_degraded_follows_the_gate(
    provider: FakeProvider, server: fakeredis.FakeServer, guards: GuardRunner
) -> None:
    healthy = build(provider, server, guards)
    with TestClient(healthy, headers=AUTH_HEADERS) as client:
        client.post(URL, json=body())
        client.get("/metrics")
        assert value("ratelimit_degraded") == 0

    down = build(provider, server, guards, limiter=RecordingLimiter(down=True))
    with TestClient(down, headers=AUTH_HEADERS) as client:
        assert client.post(URL, json=body()).status_code == 200  # in-memory limits
        client.get("/metrics")
        assert value("ratelimit_degraded") == 1


def test_breaker_gauge_shows_half_open_after_the_cooldown_without_a_request(
    server: fakeredis.FakeServer, guards: GuardRunner
) -> None:
    per_model = PerModel(errors={PRIMARY: ProviderTimeoutError("slow")})
    app = build(per_model, server, guards)  # type: ignore[arg-type]
    clock = Clock()
    config = BreakerConfig()
    app.state.router = ModelRouter(per_model, config, clock)
    with TestClient(app, headers=AUTH_HEADERS) as client:
        for _ in range(3):
            client.post(URL, json=body())
        clock.now += config.base_cooldown_s + 1
        client.get("/metrics")
        assert value("breaker_state", model=PRIMARY) == 1


def test_exposition_holds_no_request_id_key_or_prompt(client: TestClient) -> None:
    response = client.post(URL, json=body(MARKED_PROMPT))
    exposition = client.get("/metrics").text
    assert response.headers["X-Request-Id"] not in exposition
    assert TEST_ISSUED.plaintext not in exposition
    assert "zebra-quokka" not in exposition
