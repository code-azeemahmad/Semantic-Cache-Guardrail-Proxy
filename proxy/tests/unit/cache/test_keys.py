import hashlib
import re
import uuid
from typing import Any

import pytest

from gateway.api.schemas import ChatCompletionRequest, ChatMessage
from gateway.cache.keys import (
    L2_POINT_NAMESPACE,
    cache_key,
    exact_key,
    normalize_text,
    point_id,
)

TENANT = uuid.UUID("00000000-0000-4000-8000-0000000000aa")
OTHER_TENANT = uuid.UUID("00000000-0000-4000-8000-0000000000bb")
MODEL = "gemma2:2b"


def request(*messages: tuple[str, str], **params: Any) -> ChatCompletionRequest:
    return ChatCompletionRequest.model_validate(
        {
            "model": "default",
            "messages": [{"role": role, "content": content} for role, content in messages],
            **params,
        }
    )


def digest(*messages: tuple[str, str], model: str = MODEL, **params: Any) -> str:
    return cache_key(request(*messages, **params), model).digest


# --- normalization -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("  hello  ", "hello"),
        ("a \t\n  b", "a b"),
        ("a  b", "a b"),  # no-break and em spaces are whitespace too
        ("Hello World", "Hello World"),  # case kept
        ("café", "café"),  # NFC: one accented letter, however it was typed
    ],
)
def test_normalize_text_trims_collapses_composes_and_keeps_case(raw: str, expected: str) -> None:
    assert normalize_text(raw) == expected


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("what is 3²?", "what is 32?"),  # superscript two is not a digit two
        ("x₂", "x2"),
        ("½ cup", "1⁄2 cup"),
        ("ｈｅｌｌｏ", "hello"),  # fullwidth: a miss, never a wrong hit
        ("ﬁle", "file"),
    ],
)
def test_compatibility_forms_stay_distinct_so_they_never_share_an_answer(a: str, b: str) -> None:
    # ADR-014: NFC, not NFKC, which would map 3² to 32.
    assert normalize_text(a) != normalize_text(b)
    assert digest(("user", a)) != digest(("user", b))


def unvalidated(content: str) -> ChatCompletionRequest:
    """A request the API now rejects (400): the key must still never raise (defense in depth)."""
    message = ChatMessage.model_construct(role="user", content=content)
    return request(("user", "x")).model_copy(update={"messages": [message]})


def test_lone_surrogates_hash_without_error_and_stay_distinct_from_the_replacement() -> None:
    odd = cache_key(unvalidated("a\ud800b"), MODEL).digest
    assert odd != digest(("user", "a�b"))


# --- what makes two requests share a key ---------------------------------------------------


def test_whitespace_variants_share_a_key() -> None:
    assert digest(("user", "What is  the\nrefund window?")) == digest(
        ("user", "  What is the refund window? ")
    )


def test_case_changes_the_key() -> None:
    assert digest(("user", "Who is Bill?")) != digest(("user", "who is bill?"))


def test_the_system_prompt_changes_the_key_and_its_whitespace_does_not() -> None:
    plain = digest(("system", "Be brief."), ("user", "hi"))
    assert plain == digest(("system", " Be   brief. "), ("user", "hi"))
    assert plain != digest(("system", "Be detailed."), ("user", "hi"))
    assert plain != digest(("user", "hi"))


def test_the_resolved_model_changes_the_key() -> None:
    assert digest(("user", "hi"), model="gemma2:2b") != digest(("user", "hi"), model="qwen2.5:0.5b")


@pytest.mark.parametrize(
    ("name", "a", "b"),
    [
        ("temperature", 0.0, 0.2),
        ("temperature", None, 0.0),  # Ollama's default is not 0
        ("top_p", 0.9, 1.0),
        ("max_tokens", 100, 101),
        ("max_tokens", None, 100),
        ("seed", 1, 2),
        ("stop", ["a"], ["b"]),
        ("stop", ["a", "b"], ["b", "a"]),
        ("response_format", {"type": "text"}, {"type": "json_object"}),
    ],
)
def test_each_sampling_parameter_changes_the_key(name: str, a: Any, b: Any) -> None:
    assert digest(("user", "hi"), **{name: a}) != digest(("user", "hi"), **{name: b})


def test_a_single_stop_string_equals_a_one_element_list() -> None:
    assert digest(("user", "hi"), stop="END") == digest(("user", "hi"), stop=["END"])


def test_response_format_key_order_does_not_matter() -> None:
    a = {"type": "json_schema", "json_schema": {"name": "x", "schema": {"a": 1, "b": 2}}}
    b = {"json_schema": {"schema": {"b": 2, "a": 1}, "name": "x"}, "type": "json_schema"}
    assert digest(("user", "hi"), response_format=a) == digest(("user", "hi"), response_format=b)


def test_delivery_options_do_not_change_the_key() -> None:
    # Replay serves both JSON and SSE from one entry; the cache mode is not part of the answer.
    base = digest(("user", "hi"))
    assert base == digest(("user", "hi"), stream=True, stream_options={"include_usage": True})
    assert base == digest(("user", "hi"), cache="refresh")


def test_every_message_counts_not_only_the_last_user_message() -> None:
    last_only = digest(("user", "and then?"))
    assert last_only != digest(
        ("user", "tell me a story"), ("assistant", "ok"), ("user", "and then?")
    )


def test_message_boundaries_and_roles_are_part_of_the_key() -> None:
    assert digest(("user", "a b")) != digest(("user", "a"), ("user", "b"))
    assert digest(("system", "hi"), ("user", "x")) != digest(("user", "hi"), ("user", "x"))
    assert digest(("system", "s"), ("user", "u")) != digest(("user", "u"), ("system", "s"))


def test_the_digest_layout_is_pinned() -> None:
    # Changing this layout silently empties every L1 entry and re-keys L2: do it on purpose only.
    canonical = (
        '{"messages":[["system","Be brief."],["user","Hi there"]],"model":"gemma2:2b",'
        '"params":{"max_tokens":50,"response_format":null,"seed":null,"stop":["END"],'
        '"temperature":0.0,"top_p":null}}'
    )
    key = cache_key(
        request(
            ("system", "Be brief."),
            ("user", " Hi  there "),
            max_tokens=50,
            temperature=0,
            stop="END",
        ),
        MODEL,
    )
    assert key.digest == hashlib.sha256(canonical.encode()).hexdigest()


# --- the parts L2 filters on ---------------------------------------------------------------


def test_system_hash_is_empty_without_a_system_message() -> None:
    assert cache_key(request(("user", "hi")), MODEL).system_hash == ""


def test_system_hash_covers_only_the_normalized_system_messages() -> None:
    a = cache_key(request(("system", "Be brief."), ("user", "hi")), MODEL)
    b = cache_key(request(("system", " Be brief. "), ("user", "something else")), MODEL)
    c = cache_key(request(("system", "Be detailed."), ("user", "hi")), MODEL)
    assert a.system_hash == b.system_hash != c.system_hash
    assert len(a.system_hash) == 64


def test_params_hash_tracks_only_the_sampling_parameters() -> None:
    a = cache_key(request(("user", "hi"), max_tokens=10), MODEL)
    b = cache_key(request(("user", "bye"), max_tokens=10, stream=True), "other-model")
    c = cache_key(request(("user", "hi"), max_tokens=11), MODEL)
    assert a.params_hash == b.params_hash != c.params_hash


def test_the_key_holds_hashes_only() -> None:
    key = cache_key(request(("system", "secret-system"), ("user", "secret-user")), MODEL)
    assert "secret" not in repr(key)
    for value in (key.digest, key.system_hash, key.params_hash):
        assert re.fullmatch(r"[0-9a-f]{64}", value)


# --- Redis key and Qdrant point id ---------------------------------------------------------


def test_exact_key_layout_matches_database_md() -> None:
    d = digest(("user", "hi"))
    assert exact_key(TENANT, 3, d) == f"exact:{TENANT}:3:{d}"


def test_exact_key_separates_tenants_and_namespaces() -> None:
    d = digest(("user", "hi"))
    assert (
        len({exact_key(TENANT, 1, d), exact_key(OTHER_TENANT, 1, d), exact_key(TENANT, 2, d)}) == 3
    )


@pytest.mark.parametrize("bad", ["", "abc", "g" * 64, "A" * 64])
def test_exact_key_rejects_anything_but_a_sha256_hex_digest(bad: str) -> None:
    with pytest.raises(ValueError):
        exact_key(TENANT, 1, bad)


@pytest.mark.parametrize("ns", [0, -1])
def test_exact_key_rejects_a_namespace_below_one(ns: int) -> None:
    with pytest.raises(ValueError):
        exact_key(TENANT, ns, "a" * 64)


def test_point_id_is_the_uuid5_of_the_l1_key() -> None:
    d = digest(("user", "hi"))
    assert point_id(TENANT, 1, d) == uuid.uuid5(L2_POINT_NAMESPACE, exact_key(TENANT, 1, d))
    assert point_id(TENANT, 1, d) == point_id(TENANT, 1, d)
    assert point_id(TENANT, 1, d) != point_id(OTHER_TENANT, 1, d)
    assert point_id(TENANT, 1, d) != point_id(TENANT, 2, d)


@pytest.mark.parametrize("tenant", [str(TENANT), "x:9", None])
def test_exact_key_and_point_id_need_a_real_tenant_uuid(tenant: Any) -> None:
    with pytest.raises(TypeError):
        exact_key(tenant, 1, "a" * 64)
    with pytest.raises(TypeError):
        point_id(tenant, 1, "a" * 64)


@pytest.mark.parametrize("ns", [True, "1", 1.0])
def test_exact_key_needs_an_int_namespace(ns: Any) -> None:
    with pytest.raises(TypeError):
        exact_key(TENANT, ns, "a" * 64)


def test_the_point_namespace_is_pinned() -> None:
    # Changing it re-keys every L2 point, leaving the old ones as duplicates until they expire.
    assert L2_POINT_NAMESPACE == uuid.UUID("6f1c2c4e-8a51-5b8e-9d0a-3e7f5c1b2a90")
