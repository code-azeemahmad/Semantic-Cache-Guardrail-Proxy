"""Static bearer tokens (ADMIN_TOKEN for /admin, METRICS_TOKEN for /metrics; security.md
section 2): exactly one `Authorization: Bearer <token>` header, compared in constant time."""

import hmac
from typing import Final

from pydantic import SecretStr

BEARER_SCHEME: Final = "Bearer "


def bearer_matches(header_values: list[str], expected: SecretStr) -> bool:
    """True only for a single well-formed header carrying `expected`. The comparison runs
    even for a bad shape, so timing does not reveal which check failed."""
    single = len(header_values) == 1
    given = header_values[0][len(BEARER_SCHEME) :] if single else ""
    valid_shape = single and header_values[0].startswith(BEARER_SCHEME)
    matches = hmac.compare_digest(given.encode(), expected.get_secret_value().encode())
    return valid_shape and matches
