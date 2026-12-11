"""Cache-hit replay (docs/design.md section 7). Pure: the caller passes `created`.

Streaming: the stored text in pieces of at most `CHUNK_CHARS` characters (the first chunk
carries the assistant role), a final chunk with `finish_reason: "stop"`, the usage chunk
when the client asked for it, then `[DONE]`. No artificial delay. Non-stream: the same JSON
body the relay builds for an upstream answer.
"""

from collections.abc import Iterator
from typing import Any, Final

from gateway.api.sse import DONE, format_event
from gateway.cache.exact import CachedAnswer

CHUNK_CHARS: Final = 20
STOP: Final = "stop"


def split_text(text: str) -> list[str]:
    """Consecutive pieces of at most `CHUNK_CHARS` characters that join back to `text`."""
    return [text[i : i + CHUNK_CHARS] for i in range(0, len(text), CHUNK_CHARS)]


def _usage(answer: CachedAnswer) -> dict[str, int]:
    prompt, completion = answer.usage.prompt_tokens, answer.usage.completion_tokens
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
    }


def _chunk(
    completion_id: str, model: str, created: int, choices: list[dict[str, Any]]
) -> dict[str, Any]:
    return {
        "id": completion_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": choices,
    }


def replay_events(
    answer: CachedAnswer,
    completion_id: str,
    model: str,
    created: int,
    *,
    include_usage: bool,
    finish_reason: str = STOP,
) -> Iterator[str]:
    """SSE events (each `data: ...\\n\\n`) replaying `answer`, ending with `[DONE]`.
    `finish_reason` is `stop` for a cached answer; buffered output mode passes the real one."""
    for index, piece in enumerate(split_text(answer.answer)):
        delta = {"role": "assistant", "content": piece} if index == 0 else {"content": piece}
        choice = {"index": 0, "delta": delta, "finish_reason": None}
        yield format_event(_chunk(completion_id, model, created, [choice]))
    stop = {"index": 0, "delta": {}, "finish_reason": finish_reason}
    yield format_event(_chunk(completion_id, model, created, [stop]))
    if include_usage:
        yield format_event({**_chunk(completion_id, model, created, []), "usage": _usage(answer)})
    yield DONE


def completion_json(
    answer: CachedAnswer, completion_id: str, model: str, created: int
) -> dict[str, Any]:
    """Non-stream body for a hit, in the relay's format (`api/chat.py`)."""
    return {
        "id": completion_id,
        "object": "chat.completion",
        "created": created,
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": answer.answer},
                "finish_reason": STOP,
            }
        ],
        "usage": _usage(answer),
    }
