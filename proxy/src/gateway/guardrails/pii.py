"""Presidio PII guard (docs/design.md section 2).

The analyzer is built once at startup (`build_pii_detector`, slow: loads the spaCy model and
warms it up) and never downloads a model. Scans run on the detector's own single thread, so
the event loop never blocks on spaCy. One NLP pass per message gives both the PII findings
(listed entities, score >= 0.5) and the spaCy entities the mismatch guard reuses (Phase 5).

`pii_mode`: off (no PII check, entities still returned), flag, redact (default: each finding
replaced by `<ENTITY_TYPE>`), block. Nothing here logs, and no error carries input text.
"""

import asyncio
import unicodedata
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Final

import spacy.util
from presidio_analyzer import AnalyzerEngine, RecognizerResult
from presidio_analyzer.nlp_engine import NlpEngineProvider
from presidio_anonymizer import AnonymizerEngine

from gateway.api.admin_schemas import PiiMode
from gateway.guardrails.base import ALLOW, GuardAction, GuardCategory, GuardResult

PII_ENTITIES: Final = (
    "EMAIL_ADDRESS",
    "PHONE_NUMBER",
    "CREDIT_CARD",
    "IBAN_CODE",
    "IP_ADDRESS",
    "PERSON",
    "LOCATION",
    "US_SSN",
)
SCORE_THRESHOLD: Final = 0.5
LANGUAGE: Final = "en"
# The first analyze call is ~1 s slower than the rest (lazy spaCy and recognizer setup).
_WARM_UP_TEXT: Final = "Warm-up: John Smith, jane.doe@example.com, my number is 415-867-5309."

_MODE_ACTIONS: Final = {
    "flag": GuardAction.FLAG,
    "redact": GuardAction.REDACT,
    "block": GuardAction.BLOCK,
}


class PiiDetectorError(Exception):
    """Presidio failed or is unavailable. The message is a class name, never input text."""


@dataclass(frozen=True, slots=True)
class NamedEntity:
    """A spaCy entity (Presidio's label mapping, e.g. GPE -> LOCATION) with its offsets."""

    label: str
    start: int
    end: int
    text: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class PiiScan:
    """The PII verdict plus each message's spaCy entities, in request order."""

    result: GuardResult
    entities: tuple[tuple[NamedEntity, ...], ...] = field(repr=False)


class PiiDetector:
    """Wraps one analyzer and anonymizer; scans run on a private single-thread pool."""

    def __init__(self, analyzer: AnalyzerEngine, anonymizer: AnonymizerEngine) -> None:
        self.analyzer = analyzer
        self.anonymizer = anonymizer
        # One worker: spaCy is CPU-bound under the GIL, so more threads add nothing.
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pii")

    async def scan(self, contents: Sequence[str], mode: PiiMode) -> PiiScan:
        loop = asyncio.get_running_loop()
        try:
            future = loop.run_in_executor(self._executor, self.scan_sync, tuple(contents), mode)
        except RuntimeError:  # executor shut down
            raise PiiDetectorError("detector closed") from None
        return await future

    def scan_sync(self, contents: Sequence[str], mode: PiiMode) -> PiiScan:
        failure: str | None = None
        try:
            return self._scan(contents, mode)
        except Exception as exc:  # dependency boundary: never let input text escape
            failure = type(exc).__name__
        # Raised outside `except`, so the original (and its message) is not even __context__.
        raise PiiDetectorError(failure)

    def close(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)

    def _scan(self, contents: Sequence[str], mode: PiiMode) -> PiiScan:
        entities: list[tuple[NamedEntity, ...]] = []
        findings: list[list[RecognizerResult]] = []
        # NFKC first: lookalikes (e.g. the Kelvin sign in an IBAN) would otherwise slip past the
        # recognizers. Offsets, entities and redactions refer to the normalized text.
        normalized = [unicodedata.normalize("NFKC", text) for text in contents]
        for text in normalized:
            artifacts = self.analyzer.nlp_engine.process_text(text, LANGUAGE)
            entities.append(
                tuple(
                    NamedEntity(span.label_, span.start_char, span.end_char, span.text)
                    for span in artifacts.entities
                )
            )
            if mode == "off":
                findings.append([])
                continue
            findings.append(
                self.analyzer.analyze(
                    text=text,
                    language=LANGUAGE,
                    entities=list(PII_ENTITIES),
                    score_threshold=SCORE_THRESHOLD,
                    nlp_artifacts=artifacts,
                )
            )
        return PiiScan(self._verdict(normalized, findings, mode), tuple(entities))

    def _verdict(
        self, contents: Sequence[str], findings: list[list[RecognizerResult]], mode: PiiMode
    ) -> GuardResult:
        if mode == "off" or not any(findings):
            return ALLOW
        action = _MODE_ACTIONS[mode]
        redacted = None
        if action is GuardAction.REDACT:
            redacted = tuple(
                self._redact(text, found) if found else text
                for text, found in zip(contents, findings, strict=True)
            )
        return GuardResult(action, {GuardCategory.PII: action}, redacted)

    def _redact(self, text: str, found: list[RecognizerResult]) -> str:
        # Default operator is "replace" with `<ENTITY_TYPE>`; overlaps keep the larger span.
        return self.anonymizer.anonymize(text=text, analyzer_results=found).text  # type: ignore[arg-type]


def build_pii_detector(model_name: str) -> PiiDetector:
    """Load the installed spaCy model (never download), build Presidio and warm it up."""
    if not spacy.util.is_package(model_name):
        raise PiiDetectorError("spacy model not installed")
    try:
        nlp_engine = NlpEngineProvider(
            nlp_configuration={
                "nlp_engine_name": "spacy",
                "models": [{"lang_code": LANGUAGE, "model_name": model_name}],
            }
        ).create_engine()
        detector = PiiDetector(
            AnalyzerEngine(
                nlp_engine=nlp_engine, supported_languages=[LANGUAGE], log_decision_process=False
            ),
            AnonymizerEngine(),  # type: ignore[no-untyped-call]
        )
    except Exception as exc:
        failure = type(exc).__name__
    else:
        detector.scan_sync((_WARM_UP_TEXT,), "redact")
        return detector
    raise PiiDetectorError(failure)  # outside `except`: no __context__ with library text
