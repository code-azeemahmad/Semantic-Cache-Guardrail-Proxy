"""In-memory key cache and directory for tests, plus a ready-made test key.

They follow the same contracts as RedisKeyCache and PostgresKeyDirectory: missing → None,
outage → StoreUnavailableError (set `down = True`).
"""

import uuid
from dataclasses import dataclass, field

from gateway.auth.keys import IssuedKey, generate_key
from gateway.auth.lookup import Authenticator, KeyRecord, StoreUnavailableError

TEST_PEPPER = "test-pepper-0123456789abcdef-0123456789"
TEST_ADMIN_TOKEN = "admin-token-0123456789abcdef-0123456789"  # noqa: S105 - test value
TEST_TENANT_ID = uuid.UUID("00000000-0000-4000-8000-0000000000aa")
TEST_KEY_ID = uuid.UUID("00000000-0000-4000-8000-0000000000bb")
TEST_ISSUED: IssuedKey = generate_key(TEST_PEPPER)
TEST_KEY = TEST_ISSUED.plaintext
AUTH_HEADERS = {"Authorization": f"Bearer {TEST_KEY}"}


@dataclass
class InMemoryKeyCache:
    entries: dict[str, KeyRecord] = field(default_factory=dict)
    ttls: dict[str, int] = field(default_factory=dict)
    down: bool = False
    gets: int = 0

    async def get(self, key_hash: str) -> KeyRecord | None:
        self.gets += 1
        if self.down:
            raise StoreUnavailableError
        return self.entries.get(key_hash)

    async def put(self, key_hash: str, record: KeyRecord, ttl_s: int) -> None:
        if self.down:
            raise StoreUnavailableError
        if key_hash not in self.entries:  # SET NX, like RedisKeyCache
            self.entries[key_hash] = record
            self.ttls[key_hash] = ttl_s


@dataclass
class InMemoryKeyDirectory:
    rows: dict[str, KeyRecord] = field(default_factory=dict)
    down: bool = False
    finds: int = 0

    async def find(self, key_hash: str) -> KeyRecord | None:
        self.finds += 1
        if self.down:
            raise StoreUnavailableError
        return self.rows.get(key_hash)

    def add(self, issued: IssuedKey, tenant_id: uuid.UUID, key_id: uuid.UUID) -> None:
        self.rows[issued.key_hash] = KeyRecord(tenant_id=tenant_id, key_id=key_id, revoked=False)


def make_authenticator(
    cache: InMemoryKeyCache | None = None, directory: InMemoryKeyDirectory | None = None
) -> Authenticator:
    """An authenticator that knows TEST_KEY (for TEST_TENANT_ID) unless given other stores."""
    if directory is None:
        directory = InMemoryKeyDirectory()
        directory.add(TEST_ISSUED, TEST_TENANT_ID, TEST_KEY_ID)
    return Authenticator(
        pepper=TEST_PEPPER,
        cache=cache if cache is not None else InMemoryKeyCache(),
        directory=directory,
    )
