"""Resolve a bearer token to an allowed caller: key, then tenant (design steps 2-3).

Order: strict `Authorization: Bearer <key>` parse and format check (no store touched for
malformed tokens) → HMAC → key (Redis `apikey:{hash}`, Postgres fallback) → revoked? →
tenant state (Redis `tenant:{id}`, Postgres fallback; ADR-009) → suspended? The tenant
comes only from the stored key record, never from the request.

Outages (docs/failure-modes.md FM-2, FM-3): cache down → directory only; directory down →
cached entries only. Anything that cannot be checked is 503 with Retry-After, not 401: a
valid key must not look invalid because a store is down. Unknown keys are not cached
(negative caching would let random tokens fill Redis); revocations are. A tenant or policy
row that does not exist fails closed (401), never falls back to code defaults.
"""

import uuid
from dataclasses import dataclass, field

import structlog
from pydantic import BaseModel, ConfigDict

from gateway.api.errors import AuthenticationError, OverloadedError, TenantSuspendedError
from gateway.auth.errors import StoreUnavailableError
from gateway.auth.keys import hash_key, is_well_formed
from gateway.auth.read_through import Cache, Directory, read_through
from gateway.auth.tenant_state import TENANT_STATE_TTL_S, TenantPolicy, TenantState, tenant_key

__all__ = ["StoreUnavailableError"]  # re-exported: older imports use gateway.auth.lookup

KEY_CACHE_TTL_S = 300
AUTH_UNAVAILABLE_RETRY_AFTER_S = 5
BEARER_SCHEME = "Bearer "

logger = structlog.get_logger(__name__)


class KeyRecord(BaseModel):
    """What the key cache stores (Redis JSON, validated on read) and the directory returns."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tenant_id: uuid.UUID
    key_id: uuid.UUID
    revoked: bool


@dataclass(frozen=True, slots=True)
class Principal:
    """The authenticated caller. The only source of tenant_id and policy for the request."""

    tenant_id: uuid.UUID
    key_id: uuid.UUID
    cache_ns: int  # the tenant's L1 namespace (docs/design.md section 4)
    policy: TenantPolicy = field(repr=False)  # banned_patterns text stays out of reprs


def _token(authorization: str | None) -> str | None:
    """The key from an exact `Bearer <key>` header, or None if anything is off."""
    if authorization is None or not authorization.startswith(BEARER_SCHEME):
        return None
    token = authorization[len(BEARER_SCHEME) :]
    return token if is_well_formed(token) else None


def _reject(outcome: str) -> AuthenticationError:
    logger.info("auth_rejected", outcome=outcome)
    return AuthenticationError()


def _unavailable() -> OverloadedError:
    logger.warning("auth_unavailable")
    return OverloadedError(retry_after_s=AUTH_UNAVAILABLE_RETRY_AFTER_S)


class Authenticator:
    def __init__(
        self,
        *,
        pepper: str,
        cache: Cache[KeyRecord],
        directory: Directory[KeyRecord],
        tenant_cache: Cache[TenantState],
        tenant_directory: Directory[TenantState],
    ) -> None:
        self._pepper = pepper
        self._cache = cache
        self._directory = directory
        self._tenant_cache = tenant_cache
        self._tenant_directory = tenant_directory

    async def authenticate(self, authorization: str | None) -> Principal:
        token = _token(authorization)
        if token is None:
            raise _reject("missing" if not authorization else "malformed")
        try:
            record = await read_through(
                hash_key(token, self._pepper),
                self._cache,
                self._directory,
                ttl_s=KEY_CACHE_TTL_S,
                store="key",
            )
            if record is None:
                raise _reject("unknown")
            if record.revoked:
                raise _reject("revoked")
            state = await read_through(
                tenant_key(record.tenant_id),
                self._tenant_cache,
                self._tenant_directory,
                ttl_s=TENANT_STATE_TTL_S,
                store="tenant",
            )
        except StoreUnavailableError:
            raise _unavailable() from None
        if state is None:
            raise _reject("no_tenant")
        if state.status != "active":
            logger.info("tenant_suspended_rejected", tenant_id=str(record.tenant_id))
            raise TenantSuspendedError()
        return Principal(
            tenant_id=record.tenant_id,
            key_id=record.key_id,
            cache_ns=state.cache_ns,
            policy=state.policy,
        )
