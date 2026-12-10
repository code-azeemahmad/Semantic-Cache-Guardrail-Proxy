"""Server-sent-event helpers for the chat relay (docs/design.md section 7). Pure functions."""

import json
from typing import Any

from gateway.api.schemas import ChatCompletionRequest
from gateway.providers.base import ChatChunk, Usage

KEEPALIVE = ": keep-alive\n\n"
DONE = "data: [DONE]\n\n"


def format_event(payload: dict[str, Any]) -> str:
    return f"data: {json.dumps(payload, separators=(',', ':'))}\n\n"


def restamp(chunk: ChatChunk, completion_id: str, model: str) -> ChatChunk:
    """Copy of `chunk` carrying the gateway's id and the real model name."""
    return {**chunk, "id": completion_id, "model": model}


def is_usage_only(chunk: ChatChunk) -> bool:
    return not chunk.get("choices") and "usage" in chunk


def wants_usage(request: ChatCompletionRequest) -> bool:
    return bool((request.stream_options or {}).get("include_usage"))


def chunk_text(chunk: ChatChunk) -> str:
    """The content delta of a chunk ("" if none)."""
    choices = chunk.get("choices") or []
    if not choices or not isinstance(choices[0], dict):
        return ""
    content = (choices[0].get("delta") or {}).get("content")
    return content if isinstance(content, str) else ""


def chunk_finish_reason(chunk: ChatChunk) -> str | None:
    """The finish reason a chunk reports, if any."""
    choices = chunk.get("choices") or []
    if not choices or not isinstance(choices[0], dict):
        return None
    reason = choices[0].get("finish_reason")
    return reason if isinstance(reason, str) else None


def chunk_usage(chunk: ChatChunk) -> Usage | None:
    """The usage a chunk reports, if it reports a well-formed one."""
    usage = chunk.get("usage")
    if not isinstance(usage, dict):
        return None
    prompt, completion = usage.get("prompt_tokens"), usage.get("completion_tokens")
    if not isinstance(prompt, int) or not isinstance(completion, int):
        return None
    if prompt < 0 or completion < 0:
        return None
    return Usage(prompt_tokens=prompt, completion_tokens=completion)
