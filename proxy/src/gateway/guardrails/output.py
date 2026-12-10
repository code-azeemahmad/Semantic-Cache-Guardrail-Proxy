"""Write-time answer checks (docs/design.md step 12). Pure.

An answer may be cached only if it is complete (`finish_reason == "stop"`), not blank and
not a refusal. A refusal is recognized by its opening words only; matching too much costs
one cache write, matching too little caches a refusal, so the pattern errs towards matching.
Output PII is checked separately (`GuardRunner.answer_may_have_pii`), since it needs the
detector. Phase 6 adds the output guardrail modes (`output_mode`).
"""

import re
import unicodedata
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
