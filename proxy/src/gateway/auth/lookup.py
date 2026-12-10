"""Resolve a bearer token to the tenant and key it belongs to (docs/design.md step 2).

Order: strict `Authorization: Bearer <key>` parse and format check (no store touched for
malformed tokens) → HMAC → key cache (Redis `apikey:{hash}`, 300 s) → key directory
(Postgres) on a miss, writing the result back to the cache. The tenant comes only from the
stored record, never from the request.

Outages (docs/failure-modes.md FM-2, FM-3): cache down → directory only; directory down →
cached keys only. A key that cannot be checked at all is 503 with Retry-After, not 401: a
valid key must not look invalid to the client because a store is down. Unknown keys are not
cached (negative caching would let random tokens fill Redis); revocations are.
"""

import uuid
from dataclasses import dataclass
from typing import Protocol

import structlog
from pydantic import BaseModel, ConfigDict

from gateway.api.errors import AuthenticationError, OverloadedError
from gateway.auth.keys import hash_key, is_well_formed

KEY_CACHE_TTL_S = 300
AUTH_UNAVAILABLE_RETRY_AFTER_S = 5
BEARER_SCHEME = "Bearer "

logger = structlog.get_logger(__name__)


class StoreUnavailableError(Exception):
    """A key store could not answer (connection, timeout, protocol error)."""


class KeyRecord(BaseModel):
    """What the key cache stores (Redis JSON, validated on read) and the directory returns."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tenant_id: uuid.UUID
    key_id: uuid.UUID
    revoked: bool


@dataclass(frozen=True, slots=True)
class Principal:
    """The authenticated caller. The only source of tenant_id for the rest of the request."""

    tenant_id: uuid.UUID
    key_id: uuid.UUID


class KeyCache(Protocol):
    async def get(self, key_hash: str) -> KeyRecord | None: ...

    async def put(self, key_hash: str, record: KeyRecord, ttl_s: int) -> None:
        """Store only if no entry exists (never overwrite: revocations must win races)."""
        ...


class KeyDirectory(Protocol):
    async def find(self, key_hash: str) -> KeyRecord | None: ...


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
    def __init__(self, *, pepper: str, cache: KeyCache, directory: KeyDirectory) -> None:
        self._pepper = pepper
        self._cache = cache
        self._directory = directory

    async def authenticate(self, authorization: str | None) -> Principal:
        token = _token(authorization)
        if token is None:
            raise _reject("missing" if not authorization else "malformed")
        record = await self._lookup(hash_key(token, self._pepper))
        if record is None:
            raise _reject("unknown")
        if record.revoked:
            raise _reject("revoked")
        return Principal(tenant_id=record.tenant_id, key_id=record.key_id)

    async def _lookup(self, key_hash: str) -> KeyRecord | None:
        cache_up = True
        try:
            record = await self._cache.get(key_hash)
        except StoreUnavailableError:
            logger.warning("key_cache_unavailable")
            cache_up, record = False, None
        if record is not None:
            return record
        try:
            record = await self._directory.find(key_hash)
        except StoreUnavailableError:
            logger.warning("key_directory_unavailable")
            raise _unavailable() from None
        if record is not None and cache_up:
            await self._remember(key_hash, record)
        return record

    async def _remember(self, key_hash: str, record: KeyRecord) -> None:
        try:
            await self._cache.put(key_hash, record, KEY_CACHE_TTL_S)
        except StoreUnavailableError:
            logger.warning("key_cache_unavailable")
