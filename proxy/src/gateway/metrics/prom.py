"""Prometheus metrics (docs/design.md section 9, T7.1). One process, one worker: the default
registry. Callers use the helpers below, never the metric objects, so every label name and
value is decided here. Labels take bounded values only (tenant ID, HTTP status, cache status,
layer, model name from config, guard category and action, limit reason): never request IDs,
keys, prompts or digests. Anything outside a known set is folded into `other`.
"""

from collections.abc import Mapping
from typing import Final
from uuid import UUID

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    REGISTRY,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)

from gateway.cache.keys import tenant_text
from gateway.guardrails.base import GuardAction, GuardCategory
from gateway.providers.breaker import BreakerState

NONE: Final = "none"
OTHER: Final = "other"
CLIENT_GONE_STATUS: Final = "499"  # the client left before a response started

CACHE_VALUES: Final = frozenset({"hit_l1", "hit_l2", "miss", "bypass", "ineligible"})
LAYERS: Final = frozenset({"l1", "l2"})
LIMIT_REASONS: Final = frozenset({"rate", "budget"})
ADMISSION_REASONS: Final = frozenset({"queue_full", "queue_full_early", "queue_timeout"})
BREAKER_CODES: Final = {BreakerState.CLOSED: 0, BreakerState.HALF_OPEN: 1, BreakerState.OPEN: 2}
OUTPUT_PII_ACTIONS: Final = {"output-pii-redacted": "redact", "output-pii-flagged": "flag"}

LATENCY_BUCKETS_S: Final = (
    0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 20.0, 60.0, 120.0,
)  # fmt: skip
TTFT_BUCKETS_S: Final = (0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0, 20.0)
TOKENS_PER_S_BUCKETS: Final = (1.0, 2.0, 5.0, 10.0, 20.0, 50.0, 100.0)
QUEUE_WAIT_BUCKETS_S: Final = (0.001, 0.01, 0.05, 0.1, 0.5, 1.0, 2.5, 5.0, 10.0)
SIMILARITY_BUCKETS: Final = (
    0.5, 0.6, 0.7, 0.75, 0.8, 0.85, 0.875, 0.9, 0.925, 0.95, 0.975, 1.0,
)  # fmt: skip

LABEL_NAMES: Final[Mapping[str, tuple[str, ...]]] = {
    "requests_total": ("tenant", "status", "cache"),
    "cache_hits_total": ("layer",),
    "request_latency_seconds": ("cache",),
    "ttft_seconds": ("model",),
    "upstream_tokens_per_second": ("model",),
    "queue_wait_seconds": (),
    "queue_depth": (),
    "queue_capacity": (),
    "guardrail_events_total": ("type", "action"),
    "breaker_state": ("model",),
    "fallback_total": (),
    "rate_limited_total": ("reason",),
    "admission_rejected_total": ("reason",),
    "l2_similarity": (),
    "ratelimit_degraded": (),
}
METRIC_NAMES: Final = tuple(LABEL_NAMES)

_REQUESTS: Final = Counter(
    "requests_total", "Chat completion requests", LABEL_NAMES["requests_total"]
)
_CACHE_HITS: Final = Counter("cache_hits_total", "Answers served from the cache", ["layer"])
_LATENCY: Final = Histogram(
    "request_latency_seconds",
    "Chat completion latency up to the last response byte",
    ["cache"],
    buckets=LATENCY_BUCKETS_S,
)
_TTFT: Final = Histogram(
    "ttft_seconds", "Upstream time to first chunk (streams)", ["model"], buckets=TTFT_BUCKETS_S
)
_TOKENS_PER_S: Final = Histogram(
    "upstream_tokens_per_second",
    "Completion tokens per second after the first chunk (streams)",
    ["model"],
    buckets=TOKENS_PER_S_BUCKETS,
)
_QUEUE_WAIT: Final = Histogram(
    "queue_wait_seconds", "Wait for a model slot (admitted calls)", buckets=QUEUE_WAIT_BUCKETS_S
)
_QUEUE_DEPTH: Final = Gauge("queue_depth", "Requests waiting for a model slot")
_QUEUE_CAPACITY: Final = Gauge("queue_capacity", "Most requests that may wait (MAX_QUEUE)")
_GUARDRAIL: Final = Counter(
    "guardrail_events_total", "Guardrail findings by category and action", ["type", "action"]
)
_BREAKER: Final = Gauge(
    "breaker_state", "Circuit breaker: 0 closed, 1 half-open, 2 open", ["model"]
)
_FALLBACK: Final = Counter("fallback_total", "Calls sent to the fallback model")
_RATE_LIMITED: Final = Counter("rate_limited_total", "Requests refused by limits", ["reason"])
_ADMISSION_REJECTED: Final = Counter(
    "admission_rejected_total",
    "Requests refused by the model queue (503 overloaded), early ones before auth (ADR-018)",
    ["reason"],
)
_L2_SIMILARITY: Final = Histogram(
    "l2_similarity", "Best L2 candidate's cosine similarity", buckets=SIMILARITY_BUCKETS
)
_RATELIMIT_DEGRADED: Final = Gauge(
    "ratelimit_degraded", "1 while rate limits come from memory because Redis is down"
)


_models: frozenset[str] = frozenset()


def set_models(*models: str) -> None:
    """The configured model names (create_app): any other `model` label value becomes `other`,
    so a future caller passing client text cannot grow the label set."""
    global _models
    _models = frozenset(m for m in models if m)


def _model(model: str) -> str:
    return model if model in _models else OTHER


def _known(value: str | None, allowed: frozenset[str]) -> str:
    if value is None:
        return NONE
    return value if value in allowed else OTHER


def record_request(
    *, tenant: UUID | None, status: int | None, cache: str | None, seconds: float
) -> None:
    cache_label = _known(cache, CACHE_VALUES)
    status_label = CLIENT_GONE_STATUS if status is None else str(status)
    tenant_label = NONE if tenant is None else tenant_text(tenant)  # canonical, security.md
    _REQUESTS.labels(tenant=tenant_label, status=status_label, cache=cache_label).inc()
    _LATENCY.labels(cache=cache_label).observe(seconds)


def record_cache_hit(layer: str) -> None:
    _CACHE_HITS.labels(layer=_known(layer, LAYERS)).inc()


def record_stream(
    *, model: str, ttft_s: float, completion_tokens: int | None, generation_s: float
) -> None:
    """`model` comes from config (the model that answered). Throughput needs reported usage
    and a positive generation time after the first chunk."""
    label = _model(model)
    _TTFT.labels(model=label).observe(ttft_s)
    if completion_tokens and generation_s > 0:
        _TOKENS_PER_S.labels(model=label).observe(completion_tokens / generation_s)


def record_queue_wait(seconds: float) -> None:
    _QUEUE_WAIT.observe(seconds)


def set_queue_depth(waiting: int) -> None:
    _QUEUE_DEPTH.set(waiting)


def set_queue_capacity(max_queue: int) -> None:
    _QUEUE_CAPACITY.set(max_queue)


def set_ratelimit_degraded(degraded: bool) -> None:
    _RATELIMIT_DEGRADED.set(1 if degraded else 0)


def record_guardrail(categories: Mapping[GuardCategory, GuardAction]) -> None:
    for category, action in categories.items():
        _GUARDRAIL.labels(type=category.value, action=action.name.lower()).inc()


def record_output_labels(labels: tuple[str, ...]) -> None:
    """Buffered-mode output PII findings (`output-pii-redacted` / `-flagged`)."""
    for label in labels:
        action = OUTPUT_PII_ACTIONS.get(label)
        if action is not None:
            _GUARDRAIL.labels(type="output_pii", action=action).inc()


def set_breaker_state(model: str, state: BreakerState) -> None:
    _BREAKER.labels(model=_model(model)).set(BREAKER_CODES[state])


def record_fallback() -> None:
    _FALLBACK.inc()


def record_rate_limited(reason: str) -> None:
    _RATE_LIMITED.labels(reason=_known(reason, LIMIT_REASONS)).inc()


def record_admission_rejected(reason: str) -> None:
    _ADMISSION_REJECTED.labels(reason=_known(reason, ADMISSION_REASONS)).inc()


def record_l2_similarity(score: float) -> None:
    _L2_SIMILARITY.observe(score)


def render() -> tuple[bytes, str]:
    """The exposition body and its content type."""
    return generate_latest(REGISTRY), CONTENT_TYPE_LATEST
