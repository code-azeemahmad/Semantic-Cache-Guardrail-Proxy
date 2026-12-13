"""Scripted in-process ModelProvider for API tests (no HTTP)."""

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

from gateway.api.schemas import ChatCompletionRequest
from gateway.providers.base import ChatChunk, ChatResult


@dataclass(frozen=True)
class Sleep:
    seconds: float


def chunk(content: str | None = None, finish: str | None = None) -> ChatChunk:
    delta = {} if content is None else {"content": content}
    return {
        "id": "chatcmpl-upstream",
        "object": "chat.completion.chunk",
        "created": 1700000000,
        "model": "upstream-model",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }


def usage_chunk(prompt: int = 9, completion: int = 2) -> ChatChunk:
    return {
        "id": "chatcmpl-upstream",
        "object": "chat.completion.chunk",
        "created": 1700000000,
        "model": "upstream-model",
        "choices": [],
        "usage": {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_tokens": prompt + completion,
        },
    }


HAPPY = [chunk("Hel"), chunk("lo", finish="stop"), usage_chunk()]


@dataclass
class FakeProvider:
    script: list[Any] = field(default_factory=lambda: list(HAPPY))
    result: ChatResult | Exception | None = None
    calls: list[tuple[str, str]] = field(default_factory=list)
    requests: list[ChatCompletionRequest] = field(default_factory=list)  # as the model got it
    closed: bool = False  # set when the stream generator is finalized (closed or exhausted)
    chat_delay_s: float = 0.0
    chat_gate: asyncio.Event | None = None  # if set, `chat` waits for it (no timing races)
    chat_cancelled: bool = False

    async def stream_chat(
        self, request: ChatCompletionRequest, model: str
    ) -> AsyncIterator[ChatChunk]:
        self.calls.append(("stream_chat", model))
        self.requests.append(request)
        try:
            for item in self.script:
                if isinstance(item, Sleep):
                    await asyncio.sleep(item.seconds)
                elif isinstance(item, Exception):
                    raise item
                else:
                    yield item
        finally:
            self.closed = True

    async def chat(self, request: ChatCompletionRequest, model: str) -> ChatResult:
        self.calls.append(("chat", model))
        self.requests.append(request)
        try:
            await asyncio.sleep(self.chat_delay_s)
            if self.chat_gate is not None:
                await self.chat_gate.wait()
        except asyncio.CancelledError:
            self.chat_cancelled = True
            raise
        if isinstance(self.result, Exception):
            raise self.result
        assert self.result is not None
        return self.result

    async def health_check(self) -> bool:
        return True
