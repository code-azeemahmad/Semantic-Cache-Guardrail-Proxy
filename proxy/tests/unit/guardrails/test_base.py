"""GuardResult invariants, action ordering and combining (pure; docs/design.md section 2)."""

import itertools

import pytest

from gateway.api.errors import GuardrailCategory
from gateway.guardrails.base import ALLOW, GuardAction, GuardCategory, GuardResult, combine

A, F, R, B = GuardAction.ALLOW, GuardAction.FLAG, GuardAction.REDACT, GuardAction.BLOCK
PII, INJ, BAN = GuardCategory.PII, GuardCategory.PROMPT_INJECTION, GuardCategory.BANNED_PATTERN

FLAGGED = GuardResult(F, {INJ: F}, None)
REDACTED = GuardResult(R, {PII: R}, ("be brief", "my mail is <EMAIL_ADDRESS>"))
BLOCKED = GuardResult(B, {BAN: B}, None)


def test_actions_are_ordered_allow_flag_redact_block() -> None:
    assert A < F < R < B
    assert max([F, B, A, R]) is B


def test_allow_constant_has_no_categories_or_text() -> None:
    assert ALLOW.action is A
    assert dict(ALLOW.categories) == {}
    assert ALLOW.redacted_messages is None


@pytest.mark.parametrize(
    ("action", "categories", "text"),
    [
        pytest.param(A, {PII: F}, None, id="allow-with-categories"),
        pytest.param(F, {}, None, id="flag-without-categories"),
        pytest.param(F, {PII: F, INJ: A}, None, id="category-with-allow"),
        pytest.param(F, {INJ: B}, None, id="action-below-top-category"),
        pytest.param(B, {INJ: F}, None, id="action-above-top-category"),
        pytest.param(R, {PII: R}, None, id="redact-without-text"),
        pytest.param(F, {INJ: F}, ("x",), id="text-on-flag"),
        pytest.param(B, {PII: B}, ("x",), id="text-on-block"),
    ],
)
def test_invalid_results_are_rejected(
    action: GuardAction, categories: dict[GuardCategory, GuardAction], text: tuple[str, ...] | None
) -> None:
    with pytest.raises(ValueError):
        GuardResult(action, categories, text)


def test_categories_are_read_only_and_copied() -> None:
    source = {INJ: F}
    result = GuardResult(F, source, None)

    source[PII] = B

    assert dict(result.categories) == {INJ: F}
    with pytest.raises(TypeError):
        result.categories[PII] = F  # type: ignore[index]


def test_repr_omits_redacted_messages() -> None:
    text = repr(REDACTED)

    assert "EMAIL_ADDRESS" not in text and "my mail" not in text and "brief" not in text
    assert "REDACT" in text and "pii" in text


def test_combine_of_nothing_is_allow() -> None:
    assert combine([]) == ALLOW


@pytest.mark.parametrize("result", [ALLOW, FLAGGED, REDACTED, BLOCKED])
def test_combine_of_one_result_is_that_result(result: GuardResult) -> None:
    assert combine([result]) == result


def test_flag_and_redact_redacts_and_keeps_text() -> None:
    combined = combine([FLAGGED, REDACTED, ALLOW])

    assert combined.action is R
    assert dict(combined.categories) == {INJ: F, PII: R}
    assert combined.redacted_messages == REDACTED.redacted_messages


def test_block_wins_and_drops_redacted_messages() -> None:
    combined = combine([REDACTED, BLOCKED, FLAGGED])

    assert combined.action is B
    assert dict(combined.categories) == {PII: R, BAN: B, INJ: F}
    assert combined.redacted_messages is None


def test_same_category_twice_keeps_strongest_action() -> None:
    combined = combine([GuardResult(F, {INJ: F}, None), GuardResult(B, {INJ: B}, None)])

    assert combined.action is B
    assert dict(combined.categories) == {INJ: B}


def test_two_redacted_texts_are_rejected() -> None:
    other = GuardResult(R, {PII: R}, ("other <PERSON>",))

    with pytest.raises(ValueError):
        combine([REDACTED, other])


@pytest.mark.parametrize("order", list(itertools.permutations([ALLOW, FLAGGED, REDACTED, BLOCKED])))
def test_combine_ignores_order(order: tuple[GuardResult, ...]) -> None:
    assert combine(order) == combine([ALLOW, FLAGGED, REDACTED, BLOCKED])


def test_combine_leaves_inputs_unchanged() -> None:
    inputs = [FLAGGED, REDACTED]
    before = [(r.action, dict(r.categories), r.redacted_messages) for r in inputs]

    combine(inputs)

    assert [(r.action, dict(r.categories), r.redacted_messages) for r in inputs] == before


def test_combine_accepts_a_generator() -> None:
    assert combine(r for r in [FLAGGED, REDACTED]).action is R


def test_blockable_categories_match_the_403_error_categories() -> None:
    assert {c.value for c in GuardrailCategory} <= {c.value for c in GuardCategory}
    assert {c.value for c in GuardCategory} - {c.value for c in GuardrailCategory} == {
        "length",
        "timeout",
    }
