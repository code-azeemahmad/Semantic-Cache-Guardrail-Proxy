"""Tenant status and policy as the request path sees them (ADR-009, design step 3).

Cached in Redis `tenant:{tenant_id}` (300 s) and read on every request; admin PATCH/PUT
overwrite it after the Postgres commit, so changes apply on the next request.
"""

import uuid
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

TENANT_STATE_TTL_S = 300


class TenantPolicy(BaseModel):
    """One tenant's policy (docs/database.md section 1). Validated on every cache read."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    rpm: int
    burst: int
    daily_token_budget: int
    max_prompt_tokens: int
    pii_mode: Literal["off", "flag", "redact", "block"]
    injection_mode: Literal["off", "flag", "block"]
    banned_patterns: tuple[str, ...]
    cache_enabled: bool
    semantic_enabled: bool
    similarity_threshold: float
    verify_band: float
    max_cache_temperature: float
    exact_ttl_seconds: int
    semantic_ttl_seconds: int
    output_mode: Literal["streaming", "buffered"]


class TenantState(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    status: Literal["active", "suspended"]
    # L1 keys include it; a flush increments it. Required, so an entry cached before it was
    # added fails validation and is re-read from Postgres instead of guessing a namespace.
    cache_ns: int = Field(ge=1)
    policy: TenantPolicy


def tenant_key(tenant_id: uuid.UUID) -> str:
    """Cache/directory key for a tenant (the Redis key adds the `tenant:` prefix)."""
    return str(tenant_id)
