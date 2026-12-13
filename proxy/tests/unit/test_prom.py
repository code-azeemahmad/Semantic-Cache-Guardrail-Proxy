"""Metric helpers (docs/design.md section 9, T7.1): names, bounded labels, encodings."""

import uuid

import pytest
from prometheus_client import REGISTRY

from gateway.guardrails.base import GuardAction, GuardCategory
from gateway.metrics import prom
from gateway.providers.breaker import BreakerState

ALLOWED_LABELS = {"tenant", "status", "cache", "layer", "model", "type", "action", "reason"}
TENANT = uuid.UUID("00000000-0000-4000-8000-0000000000aa")


def value(name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


def test_every_metric_in_the_design_list_is_registered() -> None:
    families = list(REGISTRY.collect())
    names = {m.name for m in families} | {
        f"{m.name}_total" for m in families if m.type == "counter"
    }
    for expected in prom.METRIC_NAMES:
        assert expected in names, expected


def test_only_bounded_label_names_are_used() -> None:
    for name, labels in prom.LABEL_NAMES.items():
        assert set(labels) <= ALLOWED_LABELS, name


def test_record_request_counts_and_times_by_cache_status() -> None:
    before = value("requests_total", tenant=str(TENANT), status="200", cache="hit_l1")
    hist_before = value("request_latency_seconds_count", cache="hit_l1")
    prom.record_request(tenant=TENANT, status=200, cache="hit_l1", seconds=0.012)
    assert value("requests_total", tenant=str(TENANT), status="200", cache="hit_l1") == before + 1
    assert value("request_latency_seconds_count", cache="hit_l1") == hist_before + 1


def test_record_request_without_tenant_status_or_cache_uses_fixed_values() -> None:
    before = value("requests_total", tenant="none", status="499", cache="none")
    prom.record_request(tenant=None, status=None, cache=None, seconds=0.1)
    assert value("requests_total", tenant="none", status="499", cache="none") == before + 1


def test_unknown_cache_status_is_folded_into_other() -> None:
    before = value("requests_total", tenant="none", status="200", cache="other")
    prom.record_request(tenant=None, status=200, cache="anything-a-client-chose", seconds=0.1)
    assert value("requests_total", tenant="none", status="200", cache="other") == before + 1


@pytest.mark.parametrize("layer", ["l1", "l2"])
def test_cache_hits_by_layer(layer: str) -> None:
    before = value("cache_hits_total", layer=layer)
    prom.record_cache_hit(layer)
    assert value("cache_hits_total", layer=layer) == before + 1


@pytest.fixture(autouse=True)
def configured_models() -> None:
    prom.set_models("m-a", "m-b", "m-c")


def test_unconfigured_model_names_are_folded_into_other() -> None:
    before = value("ttft_seconds_count", model="other")
    prom.record_stream(model="client-chosen", ttft_s=0.1, completion_tokens=None, generation_s=0)
    prom.set_breaker_state("client-chosen", BreakerState.OPEN)
    assert value("ttft_seconds_count", model="other") == before + 1
    assert REGISTRY.get_sample_value("ttft_seconds_count", {"model": "client-chosen"}) is None
    assert REGISTRY.get_sample_value("breaker_state", {"model": "client-chosen"}) is None


def test_stream_timings_record_ttft_and_throughput() -> None:
    ttft_before = value("ttft_seconds_count", model="m-a")
    tps_before = value("upstream_tokens_per_second_sum", model="m-a")
    prom.record_stream(model="m-a", ttft_s=0.4, completion_tokens=20, generation_s=2.0)
    assert value("ttft_seconds_count", model="m-a") == ttft_before + 1
    assert value("upstream_tokens_per_second_sum", model="m-a") == pytest.approx(tps_before + 10)


@pytest.mark.parametrize(("tokens", "seconds"), [(None, 1.0), (5, 0.0), (0, 1.0)])
def test_throughput_needs_tokens_and_time(tokens: int | None, seconds: float) -> None:
    before = value("upstream_tokens_per_second_count", model="m-b")
    prom.record_stream(model="m-b", ttft_s=0.1, completion_tokens=tokens, generation_s=seconds)
    assert value("upstream_tokens_per_second_count", model="m-b") == before


def test_queue_wait_and_depth() -> None:
    before = value("queue_wait_seconds_count")
    prom.record_queue_wait(0.25)
    assert value("queue_wait_seconds_count") == before + 1
    prom.set_queue_depth(3)
    assert value("queue_depth") == 3
    prom.set_queue_depth(0)


def test_guardrail_events_by_category_and_action() -> None:
    before_pii = value("guardrail_events_total", type="pii", action="redact")
    before_inj = value("guardrail_events_total", type="prompt_injection", action="block")
    prom.record_guardrail(
        {GuardCategory.PII: GuardAction.REDACT, GuardCategory.PROMPT_INJECTION: GuardAction.BLOCK}
    )
    assert value("guardrail_events_total", type="pii", action="redact") == before_pii + 1
    assert value("guardrail_events_total", type="prompt_injection", action="block") == (
        before_inj + 1
    )


@pytest.mark.parametrize(
    ("label", "action"), [("output-pii-redacted", "redact"), ("output-pii-flagged", "flag")]
)
def test_output_pii_labels(label: str, action: str) -> None:
    before = value("guardrail_events_total", type="output_pii", action=action)
    prom.record_output_labels(("output-incomplete", label))
    assert value("guardrail_events_total", type="output_pii", action=action) == before + 1


@pytest.mark.parametrize(
    ("state", "code"),
    [(BreakerState.CLOSED, 0), (BreakerState.HALF_OPEN, 1), (BreakerState.OPEN, 2)],
)
def test_breaker_state_encoding(state: BreakerState, code: int) -> None:
    prom.set_breaker_state("m-c", state)
    assert value("breaker_state", model="m-c") == code


def test_fallback_and_rate_limited() -> None:
    fb = value("fallback_total")
    rate = value("rate_limited_total", reason="rate")
    budget = value("rate_limited_total", reason="budget")
    prom.record_fallback()
    prom.record_rate_limited("rate")
    prom.record_rate_limited("budget")
    assert value("fallback_total") == fb + 1
    assert value("rate_limited_total", reason="rate") == rate + 1
    assert value("rate_limited_total", reason="budget") == budget + 1


def test_admission_rejections_are_counted_by_reason() -> None:
    reasons = ("queue_full", "queue_full_early", "queue_timeout")
    before = {r: value("admission_rejected_total", reason=r) for r in reasons}
    other = value("admission_rejected_total", reason="other")
    for reason in reasons:
        prom.record_admission_rejected(reason)
    prom.record_admission_rejected("free text")
    for reason in reasons:
        assert value("admission_rejected_total", reason=reason) == before[reason] + 1
    assert value("admission_rejected_total", reason="other") == other + 1


def test_l2_similarity_histogram() -> None:
    before = value("l2_similarity_count")
    prom.record_l2_similarity(0.91)
    assert value("l2_similarity_count") == before + 1
    assert REGISTRY.get_sample_value("l2_similarity_bucket", {"le": "0.9"}) is not None


def test_render_is_prometheus_text() -> None:
    body, content_type = prom.render()
    assert content_type.startswith("text/plain")
    assert b"# TYPE requests_total counter" in body


def test_queue_capacity_and_ratelimit_degraded_are_plain_gauges() -> None:
    prom.set_queue_capacity(16)
    prom.set_ratelimit_degraded(True)
    assert value("queue_capacity") == 16
    assert value("ratelimit_degraded") == 1

    prom.set_ratelimit_degraded(False)
    assert value("ratelimit_degraded") == 0
