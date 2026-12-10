"""Admin API request and response models (docs/api.md section 2).

Requests forbid unknown fields. Validator messages are fixed text (listed in
VALIDATOR_MESSAGES) so a 400 never echoes input, e.g. a rejected regex.
"""

import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from gateway.guardrails.limits import BannedPatternError, compile_pattern

TENANT_NAME_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,62}$"  # lowercase: "Acme" vs "acme" cannot both exist
MAX_KEY_NAME = 100
MAX_BANNED_PATTERNS = 50
MAX_PATTERN_LENGTH = 200
MAX_PROMPT_TOKENS_LIMIT = 32768
MAX_TTL_SECONDS = 30 * 86400
PATTERN_INVALID = "contains a pattern that is not a valid regular expression"
VALIDATOR_MESSAGES = frozenset({PATTERN_INVALID})

TenantStatus = Literal["active", "suspended"]
PiiMode = Literal["off", "flag", "redact", "block"]
InjectionMode = Literal["off", "flag", "block"]
OutputMode = Literal["streaming", "buffered"]
BannedPattern = Annotated[str, Field(min_length=1, max_length=MAX_PATTERN_LENGTH)]


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TenantCreate(_Request):
    name: str = Field(pattern=TENANT_NAME_PATTERN)


class TenantStatusUpdate(_Request):
    status: TenantStatus


class KeyCreate(_Request):
    name: str = Field(min_length=1, max_length=MAX_KEY_NAME)


class PolicyIn(_Request):
    """Full replacement (PUT): every field is required; ranges mirror and tighten the DB CHECKs."""

    rpm: int = Field(ge=1, le=100_000)
    burst: int = Field(ge=1, le=10_000)
    daily_token_budget: int = Field(ge=1, le=1_000_000_000)
    max_prompt_tokens: int = Field(ge=1, le=MAX_PROMPT_TOKENS_LIMIT)
    pii_mode: PiiMode
    injection_mode: InjectionMode
    banned_patterns: list[BannedPattern] = Field(max_length=MAX_BANNED_PATTERNS)
    cache_enabled: bool
    semantic_enabled: bool
    similarity_threshold: float = Field(ge=0.5, le=1.0)
    verify_band: float = Field(ge=0.0, le=0.5)
    max_cache_temperature: float = Field(ge=0.0, le=2.0)
    exact_ttl_seconds: int = Field(ge=1, le=MAX_TTL_SECONDS)
    semantic_ttl_seconds: int = Field(ge=1, le=MAX_TTL_SECONDS)
    output_mode: OutputMode

    @field_validator("banned_patterns")
    @classmethod
    def patterns_compile(cls, patterns: list[str]) -> list[str]:
        for pattern in patterns:  # must run under RE2 (linear time), see guardrails/limits.py
            try:
                compile_pattern(pattern)
            except BannedPatternError:
                raise ValueError(PATTERN_INVALID) from None
        return patterns


class PolicyOut(PolicyIn):
    model_config = ConfigDict(extra="ignore", from_attributes=True)

    tenant_id: uuid.UUID
    updated_at: datetime


class TenantOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    status: TenantStatus
    cache_ns: int
    created_at: datetime


class TenantUsage(TenantOut):
    tokens_today: int | None  # null when Redis is unavailable


class TenantList(BaseModel):
    data: list[TenantUsage]


class KeyOut(BaseModel):
    id: uuid.UUID
    tenant_id: uuid.UUID
    name: str
    prefix: str
    created_at: datetime
    revoked_at: datetime | None


class KeyCreated(KeyOut):
    key: str  # the only time the plaintext key is ever returned


ADMIN_FIELD_NAMES = frozenset(
    {*TenantCreate.model_fields, *TenantStatusUpdate.model_fields, *KeyCreate.model_fields}
    | set(PolicyIn.model_fields)
)
