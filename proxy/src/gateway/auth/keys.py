"""Client API key format, generation and hashing (docs/security.md section 2).

A key is `sk-` + 32 random bytes as fixed-width base62 (43 chars), 46 chars in all. Only its
HMAC-SHA256 (hex, keyed with API_KEY_PEPPER) and an 8-char display prefix are stored. Pure:
no I/O; the pepper and the randomness source are parameters.
"""

import hashlib
import hmac
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field

from gateway.config import MIN_PEPPER_LENGTH

BASE62_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
KEY_PREFIX = "sk-"
RANDOM_BYTES = 32
ENCODED_LENGTH = 43  # ceil(256 / log2(62))
KEY_LENGTH = len(KEY_PREFIX) + ENCODED_LENGTH
PREFIX_LENGTH = 8  # "sk-" + 5 random chars: enough to tell keys apart, useless to guess one

_KEY_RE = re.compile(rf"{re.escape(KEY_PREFIX)}[0-9A-Za-z]{{{ENCODED_LENGTH}}}")


@dataclass(frozen=True, slots=True)
class IssuedKey:
    """A newly generated key. `plaintext` is shown once and never stored or logged."""

    plaintext: str = field(repr=False)
    prefix: str
    key_hash: str


def base62_encode(data: bytes, width: int) -> str:
    """Encode `data` as a big-endian base62 number, left-padded with '0' to `width` chars."""
    value = int.from_bytes(data)
    chars: list[str] = []
    while value:
        value, digit = divmod(value, 62)
        chars.append(BASE62_ALPHABET[digit])
    if len(chars) > width:
        raise ValueError(f"value does not fit in {width} base62 chars")
    return "".join(reversed(chars)).rjust(width, BASE62_ALPHABET[0])


def _check_pepper(pepper: str) -> bytes:
    if len(pepper) < MIN_PEPPER_LENGTH:
        raise ValueError(f"API key pepper must be at least {MIN_PEPPER_LENGTH} characters")
    return pepper.encode()


def hash_key(key: str, pepper: str) -> str:
    """HMAC-SHA256 of the key with the pepper, as 64 lowercase hex chars.

    Only well-formed keys are hashed; the error is fixed text, so it never carries the token.
    """
    if not is_well_formed(key):
        raise ValueError("malformed API key")
    return hmac.new(_check_pepper(pepper), key.encode(), hashlib.sha256).hexdigest()


def display_prefix(key: str) -> str:
    return key[:PREFIX_LENGTH]


def is_well_formed(token: str) -> bool:
    """Cheap syntactic check, so malformed bearer tokens are rejected before hashing."""
    return _KEY_RE.fullmatch(token) is not None


def generate_key(
    pepper: str, token_bytes: Callable[[int], bytes] = secrets.token_bytes
) -> IssuedKey:
    _check_pepper(pepper)
    plaintext = KEY_PREFIX + base62_encode(token_bytes(RANDOM_BYTES), ENCODED_LENGTH)
    return IssuedKey(
        plaintext=plaintext,
        prefix=display_prefix(plaintext),
        key_hash=hash_key(plaintext, pepper),
    )
