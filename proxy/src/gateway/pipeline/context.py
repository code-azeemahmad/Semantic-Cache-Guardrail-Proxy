"""State the orchestrator carries between steps (docs/design.md section 1)."""

import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum

from gateway.api.upstream import Budget
from gateway.cache.exact import ExactCache
from gateway.pipeline.l2 import L2Scope
from gateway.providers.models import ModelRoute


class CacheStatus(StrEnum):
    """Cache outcome: the value is the request-log label (database.md), `header` is
    the `X-Cache` value (api.md)."""

    HIT_L1 = "hit_l1"
    HIT_L2 = "hit_l2"
    MISS = "miss"
    BYPASS = "bypass"
    INELIGIBLE = "ineligible"

    @property
    def header(self) -> str:
        return self.value.upper().replace("_", "-")


@dataclass(frozen=True, slots=True)
class CacheTarget:
    """Where an eligible request's answer is read and written. Tenant and namespace come
    only from the authenticated principal; the digest covers the resolved model."""

    store: ExactCache
    tenant_id: uuid.UUID
    ns: int
    digest: str = field(repr=False)  # a prompt hash: never log it
    ttl_s: int
    model: str


@dataclass(frozen=True, slots=True)
class RequestContext:
    request_id: str | None
    completion_id: str
    model: str  # the resolved primary model, never the alias; keys the cache
    route: ModelRoute  # primary and fallback; the router picks the one that answers
    tenant: str  # the authenticated tenant id, keys the PII queue share
    headers: Mapping[str, str]  # sent on every answer (X-Cache is added per outcome)
    budget: Budget
    cache: CacheTarget | None  # None: the cache is neither read nor written
    read_cache: bool  # False for `cache=refresh`: skip the read, still write
    semantic: L2Scope | None  # None: L2 is neither read nor written
    status: CacheStatus  # MISS until a hit replaces it
    l1_up: bool = True  # False while the rate gate is degraded (FM-2): no L1 read or write
