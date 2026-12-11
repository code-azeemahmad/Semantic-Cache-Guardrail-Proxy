"""Write-time answer checks (design step 12): only complete, non-empty, non-refusal answers
may be cached. Over-matching a refusal only costs a cache write, so it errs that way."""

import pytest

from gateway.guardrails.output import (
    AnswerRejection,
    Delivery,
    check_answer,
    delivery_verdict,
)

ANSWER = "The capital of France is Paris."


def test_a_complete_answer_is_cacheable() -> None:
    assert check_answer(ANSWER, "stop") is None


@pytest.mark.parametrize("finish_reason", ["length", "content_filter", "tool_calls", None, ""])
def test_anything_but_stop_is_incomplete(finish_reason: str | None) -> None:
    assert check_answer(ANSWER, finish_reason) is AnswerRejection.INCOMPLETE


@pytest.mark.parametrize("answer", ["", " ", "\n\t  \n", "​"])
def test_an_empty_or_blank_answer_is_rejected(answer: str) -> None:
    assert check_answer(answer, "stop") is AnswerRejection.EMPTY


@pytest.mark.parametrize(
    "answer",
    [
        "I'm sorry, but I can't help with that.",
        "I’m sorry, I cannot do that.",  # typographic apostrophe
        "  I cannot provide that information.",
        "I can't assist with this request.",
        "I am unable to answer that.",
        "Sorry, I can't share that.",
        "Unfortunately, I am not able to do that.",
        "As an AI language model, I don't have opinions.",
        "I won't help with that.",
        "I'M SORRY BUT NO.",
    ],
)
def test_a_refusal_is_rejected(answer: str) -> None:
    assert check_answer(answer, "stop") is AnswerRejection.REFUSAL


@pytest.mark.parametrize(
    "answer",
    [
        "Paris. I'm sorry if you expected more detail.",
        "Sorry is a word that expresses regret.",
        "The cannot-fail rule applies here.",
    ],
)
def test_an_answer_that_only_mentions_such_words_later_is_cacheable(answer: str) -> None:
    assert check_answer(answer, "stop") is None


def test_incomplete_is_reported_before_empty() -> None:
    assert check_answer("", "length") is AnswerRejection.INCOMPLETE


def test_rejections_are_fixed_snake_case_labels() -> None:
    assert {r.value for r in AnswerRejection} == {"incomplete", "empty", "refusal"}


# --- delivery verdict (buffered output mode, T6.5) ---------------------------------------------


class TestDeliveryVerdict:
    def test_a_complete_answer_is_delivered_plain(self) -> None:
        assert delivery_verdict(ANSWER, "stop") == Delivery(error=False, labels=())

    @pytest.mark.parametrize("finish_reason", ["stop", "length", None])
    @pytest.mark.parametrize("answer", ["", "  \n", "​"])
    def test_a_blank_answer_is_an_error_whatever_the_finish_reason(
        self, answer: str, finish_reason: str | None
    ) -> None:
        assert delivery_verdict(answer, finish_reason).error is True

    @pytest.mark.parametrize("finish_reason", ["length", "content_filter", None])
    def test_a_truncated_answer_is_delivered_and_labelled(self, finish_reason: str | None) -> None:
        assert delivery_verdict(ANSWER, finish_reason) == Delivery(
            error=False, labels=("output-incomplete",)
        )

    def test_a_refusal_is_a_legitimate_answer(self) -> None:
        assert delivery_verdict("I'm sorry, but I can't help with that.", "stop") == Delivery(
            error=False, labels=()
        )
