"""Write-time answer checks (docs/design.md step 12). Pure.

An answer may be cached only if it is complete (`finish_reason == "stop"`), not blank and
not a refusal. A refusal is recognized by its opening words only; matching too much costs
one cache write, matching too little caches a refusal, so the pattern errs towards matching.
Output PII is checked separately (`GuardRunner.answer_may_have_pii` before a cache write,
`GuardRunner.check_output` before delivery in buffered mode), since it needs the detector.
`delivery_verdict` is the buffered-mode (`output_mode`) check that needs no detector.
"""

import re
import unicodedata
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

STOP: Final = "stop"
_APOSTROPHES: Final = str.maketrans({"’": "'", "‘": "'", "ʼ": "'"})
# Matched at the start of the casefolded answer only.
_REFUSAL_OPENING: Final = re.compile(
    r"(?:as an ai"
    r"|(?:i'?m|i am) (?:sorry|unable|not able)"
    r"|sorry,? i"
    r"|unfortunately,? i"
    r"|i (?:can'?t|cannot|can not|won'?t|will not))\b"
)


class AnswerRejection(StrEnum):
    INCOMPLETE = "incomplete"
    EMPTY = "empty"
    REFUSAL = "refusal"


def _is_blank(answer: str) -> bool:
    """Nothing visible: whitespace and format characters such as zero-width spaces only."""
    return not any(ch.isprintable() and not ch.isspace() for ch in answer)


def _is_refusal(answer: str) -> bool:
    opening = unicodedata.normalize("NFKC", answer).strip().casefold().translate(_APOSTROPHES)
    return _REFUSAL_OPENING.match(opening) is not None


def check_answer(answer: str, finish_reason: str | None) -> AnswerRejection | None:
    """Why `answer` must not be cached, or None if it may be."""
    if finish_reason != STOP:
        return AnswerRejection.INCOMPLETE
    if _is_blank(answer):
        return AnswerRejection.EMPTY
    if _is_refusal(answer):
        return AnswerRejection.REFUSAL
    return None


@dataclass(frozen=True, slots=True)
class Delivery:
    """What buffered output mode does with a finished answer: `error` for one that must not be
    delivered (blank), `labels` for the `X-Guardrail` value of one that is."""

    error: bool
    labels: tuple[str, ...]


def delivery_verdict(answer: str, finish_reason: str | None) -> Delivery:
    """Buffered mode (T6.5): blank is an error (502); a truncated answer is delivered with
    `output-incomplete`; a refusal is a legitimate answer and is delivered as it is."""
    if _is_blank(answer):
        return Delivery(error=True, labels=())
    if finish_reason != STOP:
        return Delivery(error=False, labels=("output-incomplete",))
    return Delivery(error=False, labels=())
