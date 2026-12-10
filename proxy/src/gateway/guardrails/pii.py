"""Presidio PII guard (docs/design.md section 2).

The analyzer is built once at startup (`build_pii_detector`, slow: loads the spaCy model and
warms it up) and never downloads a model. Scans run on the detector's own single thread, so
the event loop never blocks on spaCy. One NLP pass per message gives both the PII findings
(structured identifiers per ADR-011; score >= 0.5, phone numbers >= 0.4) and the spaCy
entities the mismatch guard reuses (Phase 5).

`pii_mode`: off (no PII check, entities still returned), flag, redact (default: each finding
replaced by `<ENTITY_TYPE>`), block. Nothing here logs, and no error carries input text.
"""

import asyncio
import functools
import time
import unicodedata
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from types import MappingProxyType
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
    "US_SSN",
)
# Structured PII only (owner's choice, T3.6): PERSON and LOCATION redacted 8 of 30 clean
# prompts ("capital of <LOCATION>"). They stay in `PiiScan.entities` for the mismatch guard.
SCORE_THRESHOLD: Final = 0.5
# Presidio scores a phone number 0.4 unless a context word ("phone", "number") is near; at
# 0.5 phone recall was 5/9 on the T3.6 table. Costs 2 of 17 numeric false positives there.
PHONE_SCORE_THRESHOLD: Final = 0.4
_THRESHOLDS: Final = MappingProxyType({"PHONE_NUMBER": PHONE_SCORE_THRESHOLD})
LANGUAGE: Final = "en"
# The first analyze call is ~1 s slower than the rest (lazy spaCy and recognizer setup).
_WARM_UP_TEXT: Final = "Warm-up: John Smith, jane.doe@example.com, my number is 415-555-0134."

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
    """The PII verdict plus, per scanned text in order, its spaCy entities and whether PII
    was found in it."""

    result: GuardResult
    entities: tuple[tuple[NamedEntity, ...], ...] = field(repr=False)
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
        # One worker: spaCy is CPU-bound under the GIL, so more threads add nothing.
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pii")

    def submit(self, contents: Sequence[str], mode: PiiMode) -> PendingScan:
        """Queue a scan on the worker thread. Unbounded here: the detector is shared by every
        app in the process, so each app's `GuardRunner` caps its own queue."""
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        texts = tuple(contents)

        def job() -> PiiScan:
            loop.call_soon_threadsafe(self._mark_started, started, time.monotonic())
            try:
                return self.scan_sync(texts, mode)
            finally:
                loop.call_soon_threadsafe(self._mark_idle)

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

    def _mark_started(self, started: asyncio.Event, at: float) -> None:
        self._running_since = at
        started.set()

    def _mark_idle(self) -> None:
        self._running_since = None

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
        return PiiScan(self._verdict(normalized, findings, mode), tuple(entities), found)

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
