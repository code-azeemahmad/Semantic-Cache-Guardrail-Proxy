"""Server-sent-event helpers for the chat relay (docs/design.md section 7). Pure functions."""

import json
from typing import Any

from gateway.api.schemas import ChatCompletionRequest
from gateway.providers.base import ChatChunk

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
