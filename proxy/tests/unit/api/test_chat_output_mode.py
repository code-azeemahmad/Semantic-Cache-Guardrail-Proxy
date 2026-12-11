"""Output modes through the endpoint (T6.5, DA-3, docs/design.md section 7).

`buffered`: the whole answer is inspected before the first byte is sent (a stream is sent
afterwards as SSE), following the tenant's `pii_mode`: redact replaces, block is 502
`output_blocked`, flag labels, off does not scan; an empty answer is 502 `upstream_error`; a
truncated one is delivered with `output-incomplete`. `streaming` (default) delivers as it comes.
"""

import asyncio
import json
from typing import Any

import fakeredis
import pytest
import structlog
from fastapi.testclient import TestClient

from gateway.auth.tenant_state import TenantState
from gateway.cache.exact import ExactCache
from gateway.config import Settings
from gateway.main import create_app
from gateway.providers.base import ChatResult, ProviderConnectionError, Usage
from tests.fakes.auth import (
    AUTH_HEADERS,
    DEFAULT_POLICY,
    TEST_ISSUED,
    TEST_KEY_ID,
    TEST_TENANT_ID,
    InMemoryKeyDirectory,
    InMemoryTenantDirectory,
    make_authenticator,
)
from tests.fakes.guards import make_guards
from tests.fakes.ratelimit import RecordingLimiter, make_rate_gate
from tests.unit.api.fake_provider import FakeProvider, chunk, usage_chunk

URL = "/v1/chat/completions"
QUESTION = "Who should I write to about my refund?"
EMAIL = "jane.doe@example.com"
DIRTY = f"Write to {EMAIL} for help."
CLEAN = "Paris is the capital of France."


def build(provider: FakeProvider, server: fakeredis.FakeServer, **policy: Any) -> TestClient:
    keys = InMemoryKeyDirectory()
    keys.add(TEST_ISSUED, TEST_TENANT_ID, TEST_KEY_ID)
    tenants = InMemoryTenantDirectory()
    state = TenantState(
        status="active", cache_ns=1, policy=DEFAULT_POLICY.model_copy(update=policy)
    )
    tenants.add(TEST_TENANT_ID, state)
    redis = fakeredis.FakeAsyncRedis(server=server, decode_responses=True)
    app = create_app(
        Settings(_env_file=None, primary_model="primary-x", fallback_model="fallback-y"),  # type: ignore[call-arg]
        provider=provider,
        authenticator=make_authenticator(directory=keys, tenant_directory=tenants),
        rate_gate=make_rate_gate(RecordingLimiter()),
        guards=make_guards(),
        exact_cache=ExactCache(redis),
    )
    return TestClient(app, headers=AUTH_HEADERS)


def provider_for(text: str, finish: str | None = "stop") -> FakeProvider:
    return FakeProvider(
        script=[chunk(text, finish=finish), usage_chunk()],
        result=ChatResult("up", "up", text, finish, Usage(9, 2)),
    )


def body(**extra: Any) -> dict[str, Any]:
    return {
        "model": "default",
        "temperature": 0,
        "messages": [{"role": "user", "content": QUESTION}],
        **extra,
    }


def cached(server: fakeredis.FakeServer) -> list[str]:
    return sorted(fakeredis.FakeRedis(server=server).keys("exact:*"))  # type: ignore[arg-type]


def stream_text(raw: str) -> str:
    text = ""
    for line in raw.splitlines():
        if line.startswith("data: {"):
            for choice in json.loads(line[6:]).get("choices", []):
                text += choice["delta"].get("content") or ""
    return text


@pytest.fixture
def server() -> fakeredis.FakeServer:
    return fakeredis.FakeServer()


class TestBufferedNonStream:
    def test_a_clean_answer_is_delivered_untouched_and_cached(
        self, server: fakeredis.FakeServer
    ) -> None:
        with build(provider_for(CLEAN), server, output_mode="buffered") as client:
            response = client.post(URL, json=body())
        assert response.status_code == 200
        assert response.json()["choices"][0]["message"]["content"] == CLEAN
        assert "X-Guardrail" not in response.headers
        assert len(cached(server)) == 1

    def test_redact_replaces_the_pii_and_does_not_cache(self, server: fakeredis.FakeServer) -> None:
        with build(
            provider_for(DIRTY), server, output_mode="buffered", pii_mode="redact"
        ) as client:
            response = client.post(URL, json=body())
        assert response.status_code == 200
        assert EMAIL not in response.text
        assert "<EMAIL_ADDRESS>" in response.json()["choices"][0]["message"]["content"]
        assert response.headers["X-Guardrail"] == "output-pii-redacted"
        assert cached(server) == []

    def test_block_is_a_502_without_the_answer(self, server: fakeredis.FakeServer) -> None:
        with build(provider_for(DIRTY), server, output_mode="buffered", pii_mode="block") as client:
            response = client.post(URL, json=body())
        assert response.status_code == 502
        assert response.json()["error"]["code"] == "output_blocked"
        assert EMAIL not in response.text
        assert cached(server) == []

    def test_flag_delivers_unchanged_with_a_label_and_no_cache(
        self, server: fakeredis.FakeServer
    ) -> None:
        with build(provider_for(DIRTY), server, output_mode="buffered", pii_mode="flag") as client:
            response = client.post(URL, json=body())
        assert response.json()["choices"][0]["message"]["content"] == DIRTY
        assert response.headers["X-Guardrail"] == "output-pii-flagged"
        assert cached(server) == []

    def test_off_does_not_scan_and_the_cache_write_still_refuses_pii(
        self, server: fakeredis.FakeServer
    ) -> None:
        with build(provider_for(DIRTY), server, output_mode="buffered", pii_mode="off") as client:
            response = client.post(URL, json=body())
        assert response.json()["choices"][0]["message"]["content"] == DIRTY
        assert "X-Guardrail" not in response.headers
        assert cached(server) == []

    def test_an_empty_answer_is_a_502(self, server: fakeredis.FakeServer) -> None:
        with build(provider_for("  "), server, output_mode="buffered") as client:
            response = client.post(URL, json=body())
        assert response.status_code == 502
        assert response.json()["error"]["code"] == "upstream_error"
        assert cached(server) == []

    def test_a_truncated_answer_is_delivered_with_a_label_and_not_cached(
        self, server: fakeredis.FakeServer
    ) -> None:
        with build(provider_for(CLEAN, finish="length"), server, output_mode="buffered") as client:
            response = client.post(URL, json=body())
        assert response.status_code == 200
        assert response.json()["choices"][0]["finish_reason"] == "length"
        assert response.headers["X-Guardrail"] == "output-incomplete"
        assert cached(server) == []

    def test_output_labels_join_the_input_labels(self, server: fakeredis.FakeServer) -> None:
        with build(provider_for(DIRTY), server, output_mode="buffered", pii_mode="redact") as c:
            response = c.post(
                URL,
                json=body(messages=[{"role": "user", "content": "Mail me at a.b@example.org"}]),
            )
        assert response.headers["X-Guardrail"] == "pii-redacted,output-pii-redacted"

    def test_the_answer_never_reaches_the_logs(self, server: fakeredis.FakeServer) -> None:
        with build(provider_for(DIRTY), server, output_mode="buffered", pii_mode="block") as c:
            with structlog.testing.capture_logs() as logs:
                c.post(URL, json=body())
        assert "jane.doe" not in repr(logs)


class TestBufferedStream:
    def test_a_stream_is_sent_after_inspection_with_the_pii_redacted(
        self, server: fakeredis.FakeServer
    ) -> None:
        with build(
            provider_for(DIRTY), server, output_mode="buffered", pii_mode="redact"
        ) as client:
            response = client.post(URL, json=body(stream=True))
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        assert EMAIL not in response.text
        assert "<EMAIL_ADDRESS>" in stream_text(response.text)
        assert response.text.rstrip().endswith("data: [DONE]")
        assert response.headers["X-Guardrail"] == "output-pii-redacted"
        assert cached(server) == []

    def test_block_on_a_stream_is_a_real_502_before_any_byte(
        self, server: fakeredis.FakeServer
    ) -> None:
        with build(provider_for(DIRTY), server, output_mode="buffered", pii_mode="block") as client:
            response = client.post(URL, json=body(stream=True))
        assert response.status_code == 502
        assert response.json()["error"]["code"] == "output_blocked"

    def test_a_clean_stream_keeps_its_usage_chunk_and_is_cached(
        self, server: fakeredis.FakeServer
    ) -> None:
        with build(provider_for(CLEAN), server, output_mode="buffered") as client:
            response = client.post(
                URL, json=body(stream=True, stream_options={"include_usage": True})
            )
        assert stream_text(response.text) == CLEAN
        usage = [
            json.loads(line[6:])
            for line in response.text.splitlines()
            if line.startswith("data: {") and '"usage"' in line
        ]
        assert usage and usage[0]["usage"]["completion_tokens"] == 2
        assert len(cached(server)) == 1

    def test_a_truncated_stream_ends_with_its_real_finish_reason(
        self, server: fakeredis.FakeServer
    ) -> None:
        with build(provider_for(CLEAN, finish="length"), server, output_mode="buffered") as c:
            response = c.post(URL, json=body(stream=True))
        reasons = [
            ch["finish_reason"]
            for line in response.text.splitlines()
            if line.startswith("data: {")
            for ch in json.loads(line[6:]).get("choices", [])
            if ch["finish_reason"]
        ]
        assert reasons == ["length"]
        assert response.headers["X-Guardrail"] == "output-incomplete"


class TestStreamingModeIsUnchanged:
    def test_pii_in_a_streamed_answer_is_delivered_but_never_cached(
        self, server: fakeredis.FakeServer
    ) -> None:
        with build(provider_for(DIRTY), server, output_mode="streaming", pii_mode="redact") as c:
            response = c.post(URL, json=body(stream=True))
        assert response.status_code == 200
        assert EMAIL in stream_text(response.text)  # no pre-delivery protection is claimed
        assert "X-Guardrail" not in response.headers
        assert cached(server) == []


# --- reviews' gaps: edges of the buffered path -------------------------------------------------


class PrimaryDown(FakeProvider):
    """The primary model refuses to connect, so the fallback answers."""

    async def chat(self, request: Any, model: str) -> ChatResult:
        if model == "primary-x":
            raise ProviderConnectionError("down")
        return await super().chat(request, model)


class TestEdges:
    def test_a_fallback_answer_with_pii_is_redacted_too(self, server: fakeredis.FakeServer) -> None:
        provider = PrimaryDown(result=ChatResult("up", "up", DIRTY, "stop", Usage(9, 2)))
        with build(provider, server, output_mode="buffered", pii_mode="redact") as client:
            response = client.post(URL, json=body())
        assert response.headers["X-Model-Used"] == "fallback-y"
        assert EMAIL not in response.text
        assert response.headers["X-Guardrail"] == "output-pii-redacted"

    def test_an_answer_too_long_to_scan_fails_closed_for_redact(
        self, server: fakeredis.FakeServer
    ) -> None:
        with build(
            provider_for("a" * 16_001), server, output_mode="buffered", pii_mode="redact"
        ) as client:
            response = client.post(URL, json=body())
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "guardrail_unavailable"

    def test_an_answer_too_long_to_scan_is_delivered_unchecked_for_flag_and_not_cached(
        self, server: fakeredis.FakeServer
    ) -> None:
        with build(
            provider_for("a" * 16_001), server, output_mode="buffered", pii_mode="flag"
        ) as client:
            response = client.post(URL, json=body())
        assert response.status_code == 200
        assert response.headers["X-Guardrail"] == "output-unchecked"
        assert cached(server) == []

    @pytest.mark.parametrize(
        ("pii_mode", "extra"),
        [("block", {}), ("redact", {}), ("redact", {"stream": True})],
    )
    def test_the_answer_never_reaches_the_logs(
        self, server: fakeredis.FakeServer, pii_mode: str, extra: dict[str, Any]
    ) -> None:
        with build(provider_for(DIRTY), server, output_mode="buffered", pii_mode=pii_mode) as c:
            with structlog.testing.capture_logs() as logs:
                c.post(URL, json=body(**extra))
        assert "jane.doe" not in repr(logs)

    def test_a_stream_asking_for_usage_gets_none_when_the_model_reported_none(
        self, server: fakeredis.FakeServer
    ) -> None:
        provider = FakeProvider(result=ChatResult("up", "up", CLEAN, "stop", None))
        with build(provider, server, output_mode="buffered") as client:
            response = client.post(
                URL, json=body(stream=True, stream_options={"include_usage": True})
            )
        assert stream_text(response.text) == CLEAN
        assert '"usage"' not in response.text

    @pytest.mark.parametrize(
        ("text", "mode"), [(DIRTY, "block"), ("  ", "redact"), ("a" * 16_001, "redact")]
    )
    def test_every_refusal_frees_the_slot_and_settles_the_budget_once(
        self, server: fakeredis.FakeServer, text: str, mode: str
    ) -> None:
        with build(provider_for(text), server, output_mode="buffered", pii_mode=mode) as client:
            assert client.post(URL, json=body()).status_code in (502, 503)
            assert client.app.state.limiter.inflight == 0  # type: ignore[attr-defined]
            assert client.post(URL, json=body()).status_code in (502, 503)  # not wedged


async def test_a_client_that_leaves_during_the_output_scan_cancels_it() -> None:
    from gateway.guardrails.runner import GuardRunner
    from tests.fakes.scanners import FakeScanner
    from tests.unit.api.test_disconnect import Client

    class LeavesDuringTheSecondScan(FakeScanner):
        """The first scan (the prompt) passes; during the second (the answer) the client leaves."""

        client: Client

        async def run(self, contents: Any, mode: Any) -> Any:
            if self.submitted == 2:
                self.client.disconnected.set()
                await asyncio.sleep(30)  # the scan would take far longer than the test allows
            return await super().run(contents, mode)

    scanner = LeavesDuringTheSecondScan()
    client = Client(disconnect_after=99, body=body())
    scanner.client = client
    provider = provider_for(CLEAN)
    keys = InMemoryKeyDirectory()
    keys.add(TEST_ISSUED, TEST_TENANT_ID, TEST_KEY_ID)
    tenants = InMemoryTenantDirectory()
    tenants.add(
        TEST_TENANT_ID,
        TenantState(
            status="active",
            cache_ns=1,
            policy=DEFAULT_POLICY.model_copy(
                update={"output_mode": "buffered", "pii_mode": "redact"}
            ),
        ),
    )
    app = create_app(
        Settings(_env_file=None, primary_model="primary-x", fallback_model="fallback-y"),  # type: ignore[call-arg]
        provider=provider,
        authenticator=make_authenticator(directory=keys, tenant_directory=tenants),
        rate_gate=make_rate_gate(RecordingLimiter()),
        guards=GuardRunner(scanner, timeout_s=0.3),
    )
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": URL,
        "raw_path": URL.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"content-type", b"application/json"),
            (b"host", b"gw"),
            (b"authorization", AUTH_HEADERS["Authorization"].encode()),
        ],
        "client": ("127.0.0.1", 1),
        "server": ("gw", 80),
        "state": {},
    }
    with structlog.testing.capture_logs() as logs:
        await asyncio.wait_for(app(scope, client.receive, client.send), 2)
    assert scanner.submitted == 2
    assert any(entry["event"] == "client_disconnected" for entry in logs)
    assert client.bodies == [] or client.status in (None, 499)
