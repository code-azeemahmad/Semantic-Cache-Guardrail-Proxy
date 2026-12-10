"""Length and banned-pattern guards (docs/design.md section 2). Pure.

Length: the same estimate as the token budget (`ceil(chars / 4)` over every message, system
included); above the tenant's `max_prompt_tokens` -> block, category `length` (400
`prompt_too_long`). Run it before the other guards: it bounds what they have to read.

Banned patterns: tenant regexes run with RE2, which guarantees time linear in the input, so
a pattern such as `(a+)+$` cannot stall the single worker. Each non-system message (the system
message is the tenant's own prompt) is matched after `visible_text` (NFKC, no zero-width
characters, collapsed whitespace, case kept: write `(?i)` for case-insensitive). Any match ->
block, category `banned_pattern` (403); which pattern matched is never recorded.
"""

import functools
import re
from collections.abc import Sequence
from typing import Any, Final

import re2  # type: ignore[import-untyped]  # no type hints; wrapped below

from gateway.api.schemas import ChatCompletionRequest, ChatMessage
from gateway.guardrails.base import ALLOW, GuardAction, GuardCategory, GuardResult
from gateway.guardrails.text import visible_text
from gateway.ratelimit.tokens import estimate_prompt_tokens

_COMPILED_SETS_CACHED: Final = 1_024  # distinct pattern tuples (one per tenant policy version)

BLOCK_LENGTH: Final = GuardResult(
    GuardAction.BLOCK, {GuardCategory.LENGTH: GuardAction.BLOCK}, None
)
BLOCK_BANNED: Final = GuardResult(
    GuardAction.BLOCK, {GuardCategory.BANNED_PATTERN: GuardAction.BLOCK}, None
)


class BannedPatternError(Exception):
    """A stored pattern cannot run. Fixed message: the pattern is tenant data, never echoed."""

    def __init__(self) -> None:
        super().__init__("banned pattern cannot be compiled")


def _options() -> Any:
    options = re2.Options()
    options.log_errors = False  # RE2 would write the pattern to stderr, past the log filter
    return options


def compile_pattern(pattern: str) -> Any:
    """Compile one pattern the way it will run. Python's `re` must accept it too: RE2 reads
    some invalid syntax (`a{4294967296}`) as literal text, which no admin means."""
    failed = False
    try:
        re.compile(pattern)
        compiled = re2.compile(pattern, _options())
    except (re.error, re2.error, OverflowError, RecursionError):
        failed = True
    if failed:
        raise BannedPatternError  # outside `except`: no __context__ holding the pattern
    return compiled


@functools.lru_cache(maxsize=_COMPILED_SETS_CACHED)
def compile_banned(patterns: tuple[str, ...]) -> tuple[Any, ...]:
    """Compiled RE2 patterns, cached per tuple so a request does not recompile its policy."""
    return tuple(compile_pattern(pattern) for pattern in patterns)


def check_length(request: ChatCompletionRequest, max_prompt_tokens: int) -> GuardResult:
    return BLOCK_LENGTH if estimate_prompt_tokens(request) > max_prompt_tokens else ALLOW


def check_banned(messages: Sequence[ChatMessage], patterns: tuple[str, ...]) -> GuardResult:
    if not patterns:
        return ALLOW
    compiled = compile_banned(patterns)
    for message in messages:
        if message.role == "system":
            continue
        text = visible_text(message.content)
        if any(regex.search(text) for regex in compiled):
            return BLOCK_BANNED
    return ALLOW
