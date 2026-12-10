"""API key format, generation and hashing (docs/security.md section 2)."""

import hashlib
import hmac
import re

import pytest

from gateway.auth.keys import (
    KEY_LENGTH,
    KEY_PREFIX,
    PREFIX_LENGTH,
    base62_encode,
    display_prefix,
    generate_key,
    hash_key,
    is_well_formed,
)

PEPPER = "p" * 32
KEY_RE = re.compile(r"^sk-[0-9A-Za-z]{43}$")


def fixed_bytes(value: int) -> bytes:
    return bytes([value]) * 32


def test_key_length_is_prefix_plus_43_base62_chars() -> None:
    assert KEY_PREFIX == "sk-"
    assert KEY_LENGTH == 46
    assert PREFIX_LENGTH == 8


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (b"\x00" * 32, "0" * 43),
        (b"\x00" * 31 + b"\x01", "0" * 42 + "1"),
        (b"\x00" * 31 + b"\x3d", "0" * 42 + "z"),  # 61 -> last symbol
        (b"\x00" * 31 + b"\x3e", "0" * 41 + "10"),  # 62 -> carries
    ],
)
def test_base62_encode_known_values(data: bytes, expected: str) -> None:
    assert base62_encode(data, 43) == expected


def test_base62_of_max_32_bytes_fits_43_chars() -> None:
    encoded = base62_encode(b"\xff" * 32, 43)
    assert len(encoded) == 43
    assert int.from_bytes(b"\xff" * 32) == _base62_decode(encoded)


def test_base62_encode_rejects_values_that_do_not_fit() -> None:
    with pytest.raises(ValueError, match="does not fit"):
        base62_encode(b"\xff" * 32, 42)


def _base62_decode(text: str) -> int:
    alphabet = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
    value = 0
    for char in text:
        value = value * 62 + alphabet.index(char)
    return value


def test_generated_key_round_trips_its_random_bytes() -> None:
    issued = generate_key(PEPPER, token_bytes=lambda n: fixed_bytes(0xAB)[:n])
    assert KEY_RE.fullmatch(issued.plaintext)
    assert _base62_decode(issued.plaintext[3:]) == int.from_bytes(fixed_bytes(0xAB))


def test_generated_key_fields_are_consistent() -> None:
    issued = generate_key(PEPPER)
    assert KEY_RE.fullmatch(issued.plaintext)
    assert issued.prefix == issued.plaintext[:8]
    assert issued.key_hash == hash_key(issued.plaintext, PEPPER)


def test_generated_keys_are_unique() -> None:
    keys = {generate_key(PEPPER).plaintext for _ in range(1000)}
    assert len(keys) == 1000


def test_generation_asks_for_32_random_bytes() -> None:
    asked: list[int] = []

    def spy(n: int) -> bytes:
        asked.append(n)
        return bytes(n)

    generate_key(PEPPER, token_bytes=spy)
    assert asked == [32]


def test_plaintext_never_appears_in_repr_or_str() -> None:
    issued = generate_key(PEPPER)
    assert issued.plaintext not in repr(issued)
    assert issued.plaintext not in str(issued)
    assert issued.prefix in repr(issued)


def test_hash_is_hmac_sha256_hex_with_pepper() -> None:
    key = "sk-" + "a" * 43
    expected = hmac.new(PEPPER.encode(), key.encode(), hashlib.sha256).hexdigest()
    assert hash_key(key, PEPPER) == expected


def test_hash_matches_the_database_check() -> None:
    assert re.fullmatch(r"[0-9a-f]{64}", hash_key(generate_key(PEPPER).plaintext, PEPPER))


def test_hash_depends_on_the_pepper() -> None:
    key = generate_key(PEPPER).plaintext
    assert hash_key(key, PEPPER) != hash_key(key, "q" * 32)


@pytest.mark.parametrize("pepper", ["", "short"])
def test_weak_pepper_is_rejected(pepper: str) -> None:
    with pytest.raises(ValueError, match="pepper"):
        hash_key("sk-" + "a" * 43, pepper)
    with pytest.raises(ValueError, match="pepper"):
        generate_key(pepper)


@pytest.mark.parametrize("token", ["sk-short", "sk-" + "a" * 42 + "\ud800", "Bearer sk-x"])
def test_hash_refuses_malformed_tokens_without_echoing_them(token: str) -> None:
    with pytest.raises(ValueError, match="^malformed API key$") as excinfo:
        hash_key(token, PEPPER)
    assert token not in repr(excinfo.value)
    assert excinfo.value.__context__ is None and excinfo.value.__cause__ is None


def test_display_prefix() -> None:
    assert display_prefix("sk-abcdefGHIJ") == "sk-abcde"


@pytest.mark.parametrize(
    ("token", "ok"),
    [
        ("sk-" + "a" * 43, True),
        ("sk-" + "Z9" * 21 + "x", True),
        ("sk-" + "a" * 42, False),
        ("sk-" + "a" * 44, False),
        ("pk-" + "a" * 43, False),
        ("SK-" + "a" * 43, False),
        ("sk-" + "a" * 42 + "-", False),
        ("sk-" + "a" * 42 + "é", False),
        ("sk-" + "a" * 42 + " ", False),
        ("", False),
    ],
)
def test_is_well_formed(token: str, ok: bool) -> None:
    assert is_well_formed(token) is ok
