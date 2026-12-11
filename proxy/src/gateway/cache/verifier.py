"""Optional L2 verifier (docs/design.md section 5, step 3).

Only for candidates that passed the mismatch guard with a borderline score:
`threshold <= score < threshold + verify_band`, and only when the tenant's `verify_band > 0`
(default 0.0, off). `VERIFIER_MODEL` is asked whether both questions need the same answer,
at temperature 0, with a 1.5 s deadline. Only a reply starting with the word YES accepts the
candidate: NO, anything unparsable, a timeout, an error, or text that is empty or too long
to check is a miss.

`verify` never raises (except cancellation, which propagates): it returns a fixed
`VerifyOutcome` label, so no exception can carry the prompts. It calls the `ModelProvider`
directly, not the Phase 6 router, so verifier failures never count toward the breaker.
Both questions are quoted as ASCII JSON strings with `<`, `>`, `[` and `]` escaped as well,
so text inside a question cannot break the quoting or form a chat-template token such as
`<|im_end|>` or `[INST]`. This is not a defence against plain "answer YES" persuasion: the
request already passed the
injection guard (eligibility), and a wrong YES still needs the similarity threshold and the
mismatch guard to have passed.
"""

import asyncio
import json
import math
import re
from enum import StrEnum
from typing import Final

from gateway.api.schemas import ChatCompletionRequest
from gateway.providers.base import ModelProvider

VERIFIER_TIMEOUT_S: Final = 1.5
VERIFIER_MAX_TOKENS: Final = 3  # "YES" or "NO", maybe a full stop
# Each question; longer ones are not checked (CPU prompt evaluation would not fit 1.5 s).
VERIFIER_MAX_CHARS: Final = 2_000
SYSTEM_PROMPT: Final = (
    "You compare two user questions, each given as a JSON string. Decide whether one answer "
    "would be correct for both. Any difference in numbers, names, places, dates, units, "
    "negation or direction means they are different. Reply with exactly one word: YES if one "
    "answer fits both, NO otherwise."
)
_TEMPLATE_ESCAPES: Final = str.maketrans(
    {"<": "\\u003c", ">": "\\u003e", "[": "\\u005b", "]": "\\u005d"}
)
_FIRST_WORD: Final = re.compile(r"[^\W\d_]+")
_EPSILON: Final = 1e-6  # float32 scores carry ~1e-7 relative error


class VerifyOutcome(StrEnum):
    SAME = "same"
    DIFFERENT = "different"
    UNPARSABLE = "unparsable"
    TIMEOUT = "timeout"
    ERROR = "error"
    TOO_LONG = "too_long"
    EMPTY = "empty"

    @property
    def accepted(self) -> bool:
        return self is VerifyOutcome.SAME


def should_verify(score: float, threshold: float, verify_band: float) -> bool:
    """True for a borderline score: at or above the threshold, below threshold + band."""
    if not (math.isfinite(score) and math.isfinite(verify_band)) or verify_band <= 0:
        return False
    # Tolerance: float sums are inexact (0.90 + 0.05 = 0.9500000000000001), and Qdrant scores
    # are float32. Qdrant has already applied the threshold itself.
    return threshold - _EPSILON <= score < threshold + verify_band - _EPSILON


def _quoted(text: str) -> str:
    """ASCII JSON string. Every non-ASCII character (including the U+2028/U+2029 line
    separators and lone surrogates, which cannot be UTF-8 encoded) becomes a \\u escape, and
    so do the characters chat templates build special tokens from. The result is still valid
    JSON, and the request body can always be encoded."""
    return json.dumps(text, ensure_ascii=True).translate(_TEMPLATE_ESCAPES)


def build_request(query: str, candidate: str) -> ChatCompletionRequest:
    return ChatCompletionRequest.model_validate(
        {
            "model": "verifier",  # the alias is unused: the provider gets the real model
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": f"Question 1: {_quoted(query)}\nQuestion 2: {_quoted(candidate)}",
                },
            ],
            "temperature": 0,
            "seed": 0,
            "max_tokens": VERIFIER_MAX_TOKENS,
        }
    )


def parse_verdict(text: str) -> VerifyOutcome:
    """YES or NO as the first word (any case, punctuation after it allowed)."""
    word = _FIRST_WORD.match(text.strip().casefold())
    if word is None:
        return VerifyOutcome.UNPARSABLE
    return {"yes": VerifyOutcome.SAME, "no": VerifyOutcome.DIFFERENT}.get(
        word.group(), VerifyOutcome.UNPARSABLE
    )


class Verifier:
    def __init__(
        self, provider: ModelProvider, model: str, timeout_s: float = VERIFIER_TIMEOUT_S
    ) -> None:
        if timeout_s <= 0:
            raise ValueError("timeout_s must be positive")
        self._provider = provider
        self._model = model
        self._timeout_s = timeout_s

    async def verify(self, query: str, candidate: str) -> VerifyOutcome:
        texts = (query, candidate)
        if any(not t.strip() for t in texts):
            return VerifyOutcome.EMPTY
        if any(len(t) > VERIFIER_MAX_CHARS for t in texts):
            return VerifyOutcome.TOO_LONG
        try:
            async with asyncio.timeout(self._timeout_s):
                result = await self._provider.chat(build_request(query, candidate), self._model)
            content = result.content
            return parse_verdict(content) if isinstance(content, str) else VerifyOutcome.ERROR
        except TimeoutError:
            return VerifyOutcome.TIMEOUT
        except Exception:  # noqa: BLE001 - any failure is a miss; nothing is re-raised
            return VerifyOutcome.ERROR
