"""Cache-hit replay: SSE chunks and the JSON body, as the relay and the OpenAI SDK expect."""

import json
from typing import Any
from unittest.mock import patch

import pytest
from openai.types.chat import ChatCompletion, ChatCompletionChunk

from gateway.api.sse import DONE
from gateway.api.upstream import completion_json as relay_json
from gateway.cache.exact import CachedAnswer, CachedUsage
from gateway.cache.replay import CHUNK_CHARS, completion_json, replay_events, split_text
from gateway.providers.base import ChatResult, Usage

COMPLETION_ID = "chatcmpl-0123456789abcdef"
MODEL = "gemma2:2b"
CREATED = 1_765_000_123
LONG = "The capital of France is Paris, which sits on the Seine river in the north."
ANSWER = CachedAnswer(
    answer=LONG,
    model=MODEL,
    usage=CachedUsage(prompt_tokens=12, completion_tokens=18),
    created_at=1_765_000_000,
)


def events(answer: CachedAnswer = ANSWER, *, include_usage: bool = False) -> list[str]:
    return list(replay_events(answer, COMPLETION_ID, MODEL, CREATED, include_usage=include_usage))


def payloads(raw: list[str]) -> list[dict[str, Any]]:
    assert raw[-1] == DONE
    out = []
    for event in raw[:-1]:
        assert event.startswith("data: ") and event.endswith("\n\n")
        out.append(json.loads(event[len("data: ") :]))
    return out


def content_of(chunks: list[dict[str, Any]]) -> str:
    return "".join(c["choices"][0]["delta"].get("content", "") for c in chunks if c["choices"])


# --- split_text ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    ["x", "a" * CHUNK_CHARS, "a" * (CHUNK_CHARS + 1), LONG, "héllo wörld 🇫🇷 " * 7, "\n\n  "],
)
def test_split_rejoins_to_the_original_in_pieces_of_at_most_chunk_chars(text: str) -> None:
    pieces = split_text(text)

    assert "".join(pieces) == text
    assert all(0 < len(p) <= CHUNK_CHARS for p in pieces)


def test_split_uses_the_fewest_pieces() -> None:
    assert len(split_text("a" * (3 * CHUNK_CHARS + 1))) == 4


# --- SSE replay ----------------------------------------------------------------------------


def test_stream_rebuilds_the_answer_and_ends_with_stop_then_done() -> None:
    chunks = payloads(events())

    assert content_of(chunks) == LONG
    assert chunks[0]["choices"][0]["delta"]["role"] == "assistant"
    assert all("role" not in c["choices"][0]["delta"] for c in chunks[1:])
    assert chunks[-1]["choices"][0] == {"index": 0, "delta": {}, "finish_reason": "stop"}
    assert all(c["choices"][0]["finish_reason"] is None for c in chunks[:-1])


def test_every_chunk_carries_the_gateway_id_model_and_created() -> None:
    for chunk in payloads(events()):
        assert chunk["id"] == COMPLETION_ID
        assert chunk["model"] == MODEL
        assert chunk["created"] == CREATED
        assert chunk["object"] == "chat.completion.chunk"


def test_no_usage_chunk_unless_requested() -> None:
    assert all("usage" not in c for c in payloads(events()))


def test_usage_chunk_last_when_requested() -> None:
    chunks = payloads(events(include_usage=True))

    assert chunks[-1]["choices"] == []
    assert chunks[-1]["usage"] == {"prompt_tokens": 12, "completion_tokens": 18, "total_tokens": 30}
    assert chunks[-2]["choices"][0]["finish_reason"] == "stop"


def test_a_short_answer_is_one_content_chunk_plus_stop() -> None:
    short = ANSWER.model_copy(update={"answer": "Paris."})

    chunks = payloads(events(short))

    assert len(chunks) == 2
    assert chunks[0]["choices"][0]["delta"] == {"role": "assistant", "content": "Paris."}


@pytest.mark.parametrize("include_usage", [False, True])
def test_the_openai_sdk_parses_every_replayed_chunk(include_usage: bool) -> None:
    chunks = [
        ChatCompletionChunk.model_validate(c) for c in payloads(events(include_usage=include_usage))
    ]

    text = "".join(c.choices[0].delta.content or "" for c in chunks if c.choices)
    assert text == LONG
    assert chunks[-1].usage is not None or not include_usage


# --- JSON body -----------------------------------------------------------------------------


def test_json_body_is_a_complete_stop_answer_with_usage() -> None:
    body = completion_json(ANSWER, COMPLETION_ID, MODEL, CREATED)

    parsed = ChatCompletion.model_validate(body)
    assert parsed.choices[0].message.content == LONG
    assert parsed.choices[0].finish_reason == "stop"
    assert parsed.usage is not None and parsed.usage.total_tokens == 30
    assert parsed.created == CREATED


def test_json_body_matches_the_relay_format_for_the_same_answer() -> None:
    result = ChatResult(
        id="ignored",
        model=MODEL,
        content=LONG,
        finish_reason="stop",
        usage=Usage(prompt_tokens=12, completion_tokens=18),
    )
    with patch("gateway.api.upstream.time.time", return_value=CREATED):
        relayed = relay_json(result, COMPLETION_ID, MODEL)

    assert completion_json(ANSWER, COMPLETION_ID, MODEL, CREATED) == relayed


def test_inputs_are_not_changed() -> None:
    before = ANSWER.model_dump()

    events(include_usage=True)
    completion_json(ANSWER, COMPLETION_ID, MODEL, CREATED)

    assert ANSWER.model_dump() == before
