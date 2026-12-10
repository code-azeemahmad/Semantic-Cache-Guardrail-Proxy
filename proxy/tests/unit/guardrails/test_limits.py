"""Length and banned-pattern guards (pure; docs/design.md section 2)."""

import time

import pytest

from gateway.api.schemas import ChatCompletionRequest, ChatMessage
from gateway.guardrails.base import ALLOW, GuardAction, GuardCategory, GuardResult
from gateway.guardrails.limits import (
    BannedPatternError,
    check_banned,
    check_length,
    compile_banned,
)
from gateway.guardrails.text import MAX_SCAN_CHARS

BLOCK_LENGTH = GuardResult(GuardAction.BLOCK, {GuardCategory.LENGTH: GuardAction.BLOCK}, None)
BLOCK_BANNED = GuardResult(
    GuardAction.BLOCK, {GuardCategory.BANNED_PATTERN: GuardAction.BLOCK}, None
)


def request(*contents: str) -> ChatCompletionRequest:
    return ChatCompletionRequest(
        model="m",
        messages=[{"role": "user", "content": c} for c in contents],  # type: ignore[misc]
    )


def user(text: str) -> ChatMessage:
    return ChatMessage(role="user", content=text)


@pytest.mark.parametrize(
    ("chars", "result"),
    [(0, ALLOW), (40, ALLOW), (41, BLOCK_LENGTH)],  # 40 chars = 10 tokens at 4 chars/token
)
def test_length_blocks_only_above_max_prompt_tokens(chars: int, result: GuardResult) -> None:
    assert check_length(request("a" * chars), max_prompt_tokens=10) == result


def test_length_counts_every_message_including_system() -> None:
    body = ChatCompletionRequest(
        model="m",
        messages=[  # type: ignore[list-item]
            {"role": "system", "content": "s" * 24},
            {"role": "user", "content": "u" * 20},
        ],
    )

    assert check_length(body, max_prompt_tokens=10) == BLOCK_LENGTH  # 44 chars = 11 tokens


def test_no_banned_patterns_allows() -> None:
    assert check_banned([user("anything at all")], ()) == ALLOW


@pytest.mark.parametrize(
    ("patterns", "text", "blocked"),
    [
        (("acme",), "we use acme tools", True),
        (("acme",), "we use ACME tools", False),  # case kept: admins write (?i)
        (("(?i)acme",), "we use ACME tools", True),
        (("foo", r"\bproject x\b"), "about project x today", True),
        ((r"\d{3}-\d{4}",), "nothing numeric", False),
        (("acme corp",), "acme   corp", True),  # whitespace collapsed
        (("acme",), "ac​me", True),  # zero-width removed
        (("acme",), "ａｃｍｅ", True),  # fullwidth NFKC-folded
    ],
)
def test_banned_patterns(patterns: tuple[str, ...], text: str, blocked: bool) -> None:
    assert check_banned([user(text)], patterns) == (BLOCK_BANNED if blocked else ALLOW)


def test_system_message_is_not_checked_for_banned_patterns() -> None:
    messages = [ChatMessage(role="system", content="never mention acme"), user("hi")]

    assert check_banned(messages, ("acme",)) == ALLOW


def test_any_non_system_message_can_match() -> None:
    messages = [user("hi"), ChatMessage(role="assistant", content="acme"), user("ok")]

    assert check_banned(messages, ("acme",)) == BLOCK_BANNED


def test_catastrophic_python_pattern_is_linear_under_re2() -> None:
    text = "a" * (MAX_SCAN_CHARS - 1) + "!"  # within the scan cap, so "!" is seen
    started = time.perf_counter()

    result = check_banned([user(text)], ("(a+)+$",))

    assert time.perf_counter() - started < 0.05  # Python's re would backtrack for ages
    assert result == ALLOW  # "$" needs the end of text, which is "!"


def test_fifty_patterns_over_a_full_scan_stay_fast() -> None:
    patterns = tuple(f"word{i}[a-z]{{0,20}}x" for i in range(50))
    text = "lorem ipsum dolor " * (MAX_SCAN_CHARS // 18)
    check_banned([user("warm")], patterns)
    started = time.perf_counter()

    check_banned([user(text)], patterns)

    assert time.perf_counter() - started < 0.02


def test_compiled_sets_are_cached_per_pattern_tuple() -> None:
    assert compile_banned(("a", "b")) is compile_banned(("a", "b"))
    assert compile_banned(("a", "b")) is not compile_banned(("b", "a"))


@pytest.mark.parametrize("pattern", ["(?=x)y", r"(a)\1", "(unclosed", "x{1001}"])
def test_invalid_stored_pattern_raises_without_echoing_it(pattern: str) -> None:
    with pytest.raises(BannedPatternError) as caught:
        check_banned([user("text")], ("ok", pattern))

    assert pattern not in str(caught.value)
    assert caught.value.__context__ is None


def test_lone_surrogates_are_matched_not_raised() -> None:
    # Valid JSON ("\ud800") yields a lone surrogate; RE2's UTF-8 encoding would raise with the
    # whole prompt on the exception. It must be a normal guard decision instead.
    assert check_banned([user("acme \ud800 tools")], ("acme",)) == BLOCK_BANNED
    assert check_banned([user("\udfff only")], ("acme",)) == ALLOW


def test_invalid_pattern_writes_nothing_to_stderr(capfd: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(BannedPatternError):
        compile_banned(("(SECRETPATTERN",))

    captured = capfd.readouterr()
    assert "SECRETPATTERN" not in captured.err + captured.out
