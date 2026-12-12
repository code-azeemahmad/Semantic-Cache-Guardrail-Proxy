"""In-memory caches and directories for tests, plus a ready-made test key and tenant.

They follow the same contracts as the Redis caches and Postgres directories: missing → None,
outage → StoreUnavailableError (set `down = True`), cache writes are compare-and-set on the
read time. An entry put straight into `entries` counts as fetched now (fresh).
"""

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field

from gateway.auth.freshness import DirectoryBackoff
from gateway.auth.keys import IssuedKey, generate_key
from gateway.auth.lookup import Authenticator, KeyRecord, StoreUnavailableError
from gateway.auth.read_through import Cached, wall_clock_ms
from gateway.auth.tenant_state import TenantPolicy, TenantState

TEST_PEPPER = "test-pepper-0123456789abcdef-0123456789"
TEST_ADMIN_TOKEN = "admin-token-0123456789abcdef-0123456789"  # noqa: S105 - test value
TEST_METRICS_TOKEN = "metrics-token-0123456789abcdef-01234567"  # noqa: S105 - test value
TEST_TENANT_ID = uuid.UUID("00000000-0000-4000-8000-0000000000aa")
TEST_KEY_ID = uuid.UUID("00000000-0000-4000-8000-0000000000bb")
TEST_ISSUED: IssuedKey = generate_key(TEST_PEPPER)
TEST_KEY = TEST_ISSUED.plaintext
AUTH_HEADERS = {"Authorization": f"Bearer {TEST_KEY}"}

# The documented defaults (docs/database.md section 1), as a fresh tenant gets them.
DEFAULT_POLICY = TenantPolicy(
    rpm=60,
    burst=10,
    daily_token_budget=200000,
    max_prompt_tokens=3000,
    pii_mode="redact",
    injection_mode="flag",
    banned_patterns=(),
    cache_enabled=True,
    semantic_enabled=True,
    similarity_threshold=0.9,
    verify_band=0.0,
    max_cache_temperature=0.3,
    exact_ttl_seconds=3600,
    semantic_ttl_seconds=86400,
    output_mode="streaming",
)
ACTIVE = TenantState(status="active", cache_ns=1, policy=DEFAULT_POLICY)


@dataclass
class InMemoryCache[V]:
    entries: dict[str, V] = field(default_factory=dict)
    stamps: dict[str, int] = field(default_factory=dict)  # fetched_at_ms per entry
    down: bool = False
    gets: int = 0
    clock_ms: Callable[[], int] = wall_clock_ms

    async def get(self, key: str) -> Cached[V] | None:
        self.gets += 1
        if self.down:
            raise StoreUnavailableError
        if key not in self.entries:
            return None
        return Cached(self.entries[key], self.stamps.get(key, self.clock_ms()))

    async def put(self, key: str, value: V, fetched_at_ms: int) -> None:
        if self.down:
            raise StoreUnavailableError
        stored = self.stamps.get(key)
        if key in self.entries and (stored is None or stored >= fetched_at_ms):
            return  # compare-and-set, like the Redis caches
        self.entries[key] = value
        self.stamps[key] = fetched_at_ms


@dataclass
class InMemoryDirectory[V]:
    rows: dict[str, V] = field(default_factory=dict)
    down: bool = False
    finds: int = 0

    async def find(self, key: str) -> V | None:
        self.finds += 1
        if self.down:
            raise StoreUnavailableError
        return self.rows.get(key)


class InMemoryKeyCache(InMemoryCache[KeyRecord]):
    pass


class InMemoryKeyDirectory(InMemoryDirectory[KeyRecord]):
    def add(self, issued: IssuedKey, tenant_id: uuid.UUID, key_id: uuid.UUID) -> None:
        self.rows[issued.key_hash] = KeyRecord(tenant_id=tenant_id, key_id=key_id, revoked=False)


class InMemoryTenantCache(InMemoryCache[TenantState]):
    pass


class InMemoryTenantDirectory(InMemoryDirectory[TenantState]):
    def add(self, tenant_id: uuid.UUID, state: TenantState = ACTIVE) -> None:
        self.rows[str(tenant_id)] = state


def make_authenticator(
    cache: InMemoryKeyCache | None = None,
    directory: InMemoryKeyDirectory | None = None,
    tenant_cache: InMemoryTenantCache | None = None,
    tenant_directory: InMemoryTenantDirectory | None = None,
    clock_ms: Callable[[], int] = wall_clock_ms,
    backoff: DirectoryBackoff | None = None,
) -> Authenticator:
    """Knows TEST_KEY for TEST_TENANT_ID (active, default policy) unless given other stores.
    Every tenant named in the key directory gets an active row unless a tenant directory is
    given."""
    if directory is None:
        directory = InMemoryKeyDirectory()
        directory.add(TEST_ISSUED, TEST_TENANT_ID, TEST_KEY_ID)
    if tenant_directory is None:
        tenant_directory = InMemoryTenantDirectory()
        for record in directory.rows.values():
            tenant_directory.add(record.tenant_id)
    return Authenticator(
        pepper=TEST_PEPPER,
        cache=cache if cache is not None else InMemoryKeyCache(),
        directory=directory,
        tenant_cache=tenant_cache if tenant_cache is not None else InMemoryTenantCache(),
        tenant_directory=tenant_directory,
        clock_ms=clock_ms,
        backoff=backoff,
    )
