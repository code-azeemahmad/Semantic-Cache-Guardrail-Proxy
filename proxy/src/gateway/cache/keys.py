"""Cache keys (docs/design.md section 4, ADR-014). Pure.

The digest is SHA-256 over canonical JSON of the resolved model, every message as
[role, normalized content] in order, and the sampling parameters. Text is NFC-normalized,
trimmed and whitespace-collapsed, case kept. NFC, not NFKC: NFKC maps "3²" to "32", so two
different questions would share an answer (ADR-014).

Only hashes come out: never log them, since a short prompt's hash can be guessed. Callers
pass text the guards admitted, so its length is already bounded.
"""

import hashlib
import json
import re
import unicodedata
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final

from gateway.api.schemas import ChatCompletionRequest, ChatMessage

# UUIDv5 namespace for L2 point IDs. Changing it re-keys every point (old ones linger as
# duplicates until they expire), so it is pinned by a test.
L2_POINT_NAMESPACE: Final = uuid.UUID("6f1c2c4e-8a51-5b8e-9d0a-3e7f5c1b2a90")

_DIGEST: Final = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True, slots=True)
class CacheKey:
    """`digest` names the L1 entry; L2 filters on `system_hash` and `params_hash` too."""

    digest: str
    system_hash: str  # "" without a system message
    params_hash: str


def normalize_text(text: str) -> str:
    """NFC, trimmed, any run of whitespace collapsed to one space; case kept."""
    return " ".join(unicodedata.normalize("NFC", text).split())


def _canonical(value: object) -> bytes:
    # ensure_ascii: lone surrogates (valid JSON "\ud800") become escapes, so encoding cannot
    # fail and they stay distinct from U+FFFD. allow_nan keeps it total (NaN is deterministic).
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=True
    ).encode("ascii")


def _sha256(value: object) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


def _params(request: ChatCompletionRequest) -> dict[str, Any]:
    """The parameters that change the answer. Delivery options (stream, stream_options) and
    the cache mode do not; other fields make a request ineligible (design.md section 3)."""
    stop = [request.stop] if isinstance(request.stop, str) else request.stop
    return {
        "temperature": request.temperature,
        "top_p": request.top_p,
        "max_tokens": request.max_tokens,
        "response_format": request.response_format,
        "seed": request.seed,
        "stop": stop,
    }


def _system_hash(messages: Sequence[ChatMessage]) -> str:
    system = [normalize_text(m.content) for m in messages if m.role == "system"]
    return _sha256(system) if system else ""


def cache_key(request: ChatCompletionRequest, model: str) -> CacheKey:
    """Key for `request` answered by `model`, the resolved model, never the alias."""
    params = _params(request)
    messages = [[m.role, normalize_text(m.content)] for m in request.messages]
    return CacheKey(
        digest=_sha256({"model": model, "messages": messages, "params": params}),
        system_hash=_system_hash(request.messages),
        params_hash=_sha256(params),
    )


def check_scope(tenant_id: uuid.UUID, ns: int) -> None:
    """Runtime check of a cache scope, shared by L1 keys and every L2 query and write.

    Checked, not only typed: a string tenant such as "x:9" or a bool namespace would change
    the key layout or the Qdrant filter and could land in another tenant's entries."""
    if not isinstance(tenant_id, uuid.UUID):
        raise TypeError("tenant_id must be a uuid.UUID")
    if isinstance(ns, bool) or not isinstance(ns, int):
        raise TypeError("cache namespace must be an int")
    if ns < 1:
        raise ValueError("cache namespace must be at least 1")


def tenant_text(tenant_id: uuid.UUID) -> str:
    """Canonical text of a checked tenant ID, rebuilt from its integer: a UUID subclass (e.g.
    asyncpg's) is accepted, but its own `__str__` never shapes a key or a filter."""
    return str(uuid.UUID(int=tenant_id.int))


def is_digest(value: object) -> bool:
    """True for a 64-character lowercase hex SHA-256 digest."""
    return isinstance(value, str) and _DIGEST.fullmatch(value) is not None


def exact_key(tenant_id: uuid.UUID, ns: int, digest: str) -> str:
    """Redis key of an L1 entry (docs/database.md section 2)."""
    check_scope(tenant_id, ns)
    if not is_digest(digest):
        raise ValueError("digest must be 64 lowercase hex characters")
    return f"exact:{tenant_text(tenant_id)}:{ns}:{digest}"


def point_id(tenant_id: uuid.UUID, ns: int, digest: str) -> uuid.UUID:
    """Qdrant point ID: UUIDv5 of the L1 key, so a repeat write overwrites the same point.

    Built from the parts, not a passed-in string: a bare digest would give every tenant the
    same point, and one tenant's write would overwrite another's."""
    return uuid.uuid5(L2_POINT_NAMESPACE, exact_key(tenant_id, ns, digest))
