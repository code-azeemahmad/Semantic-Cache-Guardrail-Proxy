"""Token estimation, reservation and reconciliation maths (docs/design.md section 8). Pure.

Before the call, reserve `ceil(prompt chars / 4) + max_tokens` (the 4096 cap when the client
sets none). After it, charge what was really used: the upstream usage when reported, else an
estimate from what was produced; nothing if the upstream produced nothing. Cache hits charge
their stored usage (gateway usage, Phase 4). The difference is applied to the reservation's
own day counter, so a request that crosses midnight settles where it reserved.
"""

import datetime
import math
import uuid
from dataclasses import dataclass

from gateway.api.schemas import MAX_COMPLETION_TOKENS, ChatCompletionRequest
from gateway.providers.base import Usage

CHARS_PER_TOKEN = 4


@dataclass(frozen=True, slots=True)
class Reservation:
    """Budget tokens taken from one tenant's day counter by an admitted request."""

    tenant_id: uuid.UUID
    day: datetime.date
    tokens: int

    def __post_init__(self) -> None:
        if self.tokens < 0:
            raise ValueError("reservation tokens must not be negative")


def estimate_text_tokens(text: str) -> int:
    """Characters (not bytes) / 4, rounded up: cheap, model-agnostic, errs high."""
    return math.ceil(len(text) / CHARS_PER_TOKEN)


def estimate_prompt_tokens(request: ChatCompletionRequest) -> int:
    return estimate_text_tokens("".join(message.content for message in request.messages))


def reserve_for(request: ChatCompletionRequest) -> int:
    completion = request.max_tokens if request.max_tokens is not None else MAX_COMPLETION_TOKENS
    return estimate_prompt_tokens(request) + completion


def token_split(
    usage: Usage | None, prompt_estimate: int, completion_chars: int, *, produced: bool = True
) -> tuple[int, int]:
    """(prompt, completion) tokens to charge after the call (also the request log's tokens_in
    and tokens_out). `produced=False`: the upstream returned nothing."""
    if usage is not None:
        if usage.prompt_tokens < 0 or usage.completion_tokens < 0:
            raise ValueError("usage must not be negative")
        return usage.prompt_tokens, usage.completion_tokens
    if not produced:
        return 0, 0
    return prompt_estimate, math.ceil(completion_chars / CHARS_PER_TOKEN)


def actual_tokens(
    usage: Usage | None, prompt_estimate: int, completion_chars: int, *, produced: bool = True
) -> int:
    """Tokens to charge after the call. `produced=False`: the upstream returned nothing."""
    return sum(token_split(usage, prompt_estimate, completion_chars, produced=produced))


def reconcile_delta(reservation: Reservation, actual: int) -> int:
    """Amount to add to the day counter: negative refunds, positive charges the overrun."""
    return actual - reservation.tokens
