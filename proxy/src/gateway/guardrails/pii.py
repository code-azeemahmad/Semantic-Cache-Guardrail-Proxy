"""Presidio PII guard (docs/design.md section 2).

The analyzer is built once at startup (`build_pii_detector`, slow: loads the spaCy model and
warms it up) and never downloads a model. Scans run on the detector's own single thread, so
the event loop never blocks on spaCy. Every PII entity is pattern/checksum based (structured
identifiers, ADR-011; score >= 0.5, phone numbers >= 0.4), so spaCy runs no neural components
(ADR-012): they cost ~90% of the scan and found nothing the patterns need. One tiny pipe sets
each token's lemma to its lowercase text, which Presidio's context words are matched against.

`pii_mode`: off (no scan), flag, redact (default: each finding replaced by `<ENTITY_TYPE>`),
block. Nothing here logs, and no error carries input text.
"""

import asyncio
import functools
import time
import unicodedata
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final

import spacy.util
from presidio_analyzer import AnalyzerEngine, RecognizerResult
from presidio_analyzer.nlp_engine import NlpEngineProvider
from presidio_anonymizer import AnonymizerEngine
from spacy.language import Language
from spacy.tokens import Doc

from gateway.api.admin_schemas import PiiMode
from gateway.guardrails.base import ALLOW, GuardAction, GuardCategory, GuardResult

PII_ENTITIES: Final = (
    "EMAIL_ADDRESS",
    "PHONE_NUMBER",
    "CREDIT_CARD",
    "IBAN_CODE",
    "IP_ADDRESS",
    "US_SSN",
)
# Structured PII only (owner's choice, T3.6): PERSON and LOCATION redacted 8 of 30 clean
# prompts ("capital of <LOCATION>"). The mismatch guard runs its own NER (Phase 5, ADR-012).
SCORE_THRESHOLD: Final = 0.5
# Presidio scores a phone number 0.4 unless a context word ("phone", "number") is near; at
# 0.5 phone recall was 5/9 on the T3.6 table. Costs 2 of 17 numeric false positives there.
PHONE_SCORE_THRESHOLD: Final = 0.4
_THRESHOLDS: Final = MappingProxyType({"PHONE_NUMBER": PHONE_SCORE_THRESHOLD})
LANGUAGE: Final = "en"
# The first analyze call is ~1 s slower than the rest (lazy spaCy and recognizer setup).
LOWERCASE_LEMMA: Final = "lowercase_lemma"


@Language.component(LOWERCASE_LEMMA)
def _lowercase_lemma(doc: Doc) -> Doc:
    """Lemma = lowercase text, so Presidio's context words match without the lemmatizer."""
    for token in doc:
        token.lemma_ = token.lower_
    return doc


_WARM_UP_TEXT: Final = "Warm-up: John Smith, jane.doe@example.com, my number is 415-555-0134."

_MODE_ACTIONS: Final = {
    "flag": GuardAction.FLAG,
    "redact": GuardAction.REDACT,
    "block": GuardAction.BLOCK,
}


class PiiDetectorError(Exception):
    """Presidio failed or is unavailable. The message is a class name, never input text."""


@dataclass(frozen=True, slots=True)
class PiiScan:
    """The PII verdict plus, per scanned text in order, whether PII was found in it."""

    result: GuardResult
    found: tuple[bool, ...]


@dataclass(frozen=True, slots=True)
class PendingScan:
    """A submitted scan: `started` is set when the worker picks it up (queue wait ends)."""

    started: asyncio.Event
    result: "asyncio.Future[PiiScan]"


class PiiDetector:
    """Wraps one analyzer and anonymizer; scans run on a private single-thread pool."""

    def __init__(
        self,
        analyzer: AnalyzerEngine,
        anonymizer: AnonymizerEngine,
    ) -> None:
        self.analyzer = analyzer
        self.anonymizer = anonymizer
        self._running_since: float | None = None  # monotonic start of the worker's scan
        # One worker: spaCy is CPU-bound under the GIL, so more threads add nothing. `busy_for`
        # and `_running_since` assume exactly one: revisit both before adding workers.
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pii")

    def submit(self, contents: Sequence[str], mode: PiiMode) -> PendingScan:
        """Queue a scan on the worker thread. Unbounded here: the detector is shared by every
        app in the process, so each app's `GuardRunner` caps its own queue."""
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        texts = tuple(contents)

        def job() -> PiiScan:
            # Set and cleared on the worker itself: a callback on the submitting loop would
            # never run if that loop closed first, leaving the detector "stuck" for good.
            self._running_since = time.monotonic()
            try:
                loop.call_soon_threadsafe(started.set)
                return self.scan_sync(texts, mode)
            finally:
                self._running_since = None

        try:
            future = loop.run_in_executor(self._executor, job)
        except RuntimeError:  # executor shut down
            raise PiiDetectorError("detector closed") from None
        return PendingScan(started, future)

    def busy_for(self) -> float:
        """Seconds the worker has spent on its current scan; 0 when idle. A scan cannot be
        stopped once running, so a large value means the worker is stuck, not just busy."""
        since = self._running_since
        return 0.0 if since is None else time.monotonic() - since

    async def scan(self, contents: Sequence[str], mode: PiiMode) -> PiiScan:
        return await self.submit(contents, mode).result

    def scan_sync(self, contents: Sequence[str], mode: PiiMode) -> PiiScan:
        failure: str | None = None
        try:
            return self._scan(contents, mode)
        except Exception as exc:  # dependency boundary: never let input text escape
            failure = type(exc).__name__
        # Raised outside `except`, so the original (and its message) is not even __context__.
        raise PiiDetectorError(failure)

    def close(self) -> None:
        """For detectors you built yourself. Never on `shared_pii_detector`'s: every app and
        request in the process uses that one."""
        self._executor.shutdown(wait=False, cancel_futures=True)

    def _scan(self, contents: Sequence[str], mode: PiiMode) -> PiiScan:
        if mode == "off":
            return PiiScan(ALLOW, tuple(False for _ in contents))
        findings: list[list[RecognizerResult]] = []
        # NFKC first: lookalikes (e.g. the Kelvin sign in an IBAN) would otherwise slip past the
        # recognizers. Offsets and redactions refer to the normalized text.
        normalized = [unicodedata.normalize("NFKC", text) for text in contents]
        for text in normalized:
            artifacts = self.analyzer.nlp_engine.process_text(text, LANGUAGE)
            candidates = self.analyzer.analyze(
                text=text,
                language=LANGUAGE,
                entities=list(PII_ENTITIES),
                score_threshold=min(SCORE_THRESHOLD, *_THRESHOLDS.values()),
                nlp_artifacts=artifacts,
            )
            findings.append(
                [
                    f
                    for f in candidates
                    if f.score >= _THRESHOLDS.get(f.entity_type, SCORE_THRESHOLD)
                ]
            )
        found = tuple(bool(f) for f in findings)
        return PiiScan(self._verdict(normalized, findings, mode), found)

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


@functools.cache
def shared_pii_detector(model_name: str) -> PiiDetector:
    """One detector per process and model, never closed: the spaCy weights (~300 MB) are
    read-only and every app instance (and test) shares them. Failures are not cached."""
    return build_pii_detector(model_name)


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
        # No neural components (ADR-012): Presidio needs tokens, plus lemmas for its context
        # words ("phone", "ip"); a lowercase copy of each token is enough for those.
        nlp = nlp_engine.nlp[LANGUAGE]  # type: ignore[attr-defined]
        nlp.select_pipes(disable=nlp.pipe_names)
        nlp.add_pipe(LOWERCASE_LEMMA)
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
