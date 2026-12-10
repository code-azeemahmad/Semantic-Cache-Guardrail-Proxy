"""Presidio PII guard on the real spaCy model (docs/design.md section 2)."""

import threading
from typing import Any

import pytest
from presidio_analyzer import RecognizerResult

from gateway.guardrails.base import ALLOW, GuardAction, GuardCategory
from gateway.guardrails.pii import (
    LOWERCASE_LEMMA,
    PHONE_SCORE_THRESHOLD,
    PII_ENTITIES,
    SCORE_THRESHOLD,
    PiiDetector,
    PiiDetectorError,
    build_pii_detector,
)

PII = GuardCategory.PII


def test_entity_list_and_threshold_match_design() -> None:
    assert PII_ENTITIES == (
        "EMAIL_ADDRESS",
        "PHONE_NUMBER",
        "CREDIT_CARD",
        "IBAN_CODE",
        "IP_ADDRESS",
        "US_SSN",
    )
    assert SCORE_THRESHOLD == 0.5
    assert PHONE_SCORE_THRESHOLD == 0.4


@pytest.mark.parametrize(
    ("text", "redacted"),
    [
        ("mail me at jane.doe@example.com", "mail me at <EMAIL_ADDRESS>"),
        ("my number is 415-555-0134", "my number is <PHONE_NUMBER>"),
        ("card 4111 1111 1111 1111 please", "card <CREDIT_CARD> please"),
        ("IBAN GB82 WEST 1234 5698 7654 32", "IBAN <IBAN_CODE>"),
        ("server 192.168.1.10 is down", "server <IP_ADDRESS> is down"),
        ("my ssn is 219-09-9999", "my ssn is <US_SSN>"),
    ],
)
def test_each_entity_is_replaced_by_its_placeholder(
    detector: PiiDetector, text: str, redacted: str
) -> None:
    scan = detector.scan_sync((text,), "redact")

    assert scan.result.action is GuardAction.REDACT
    assert dict(scan.result.categories) == {PII: GuardAction.REDACT}
    assert scan.result.redacted_messages == (redacted,)


@pytest.mark.parametrize(
    "text",
    [
        "How do I reverse a list in Python?",
        "Visit https://example.com tomorrow at 5pm",  # URL and DATE_TIME are not in the list
        "",
    ],
)
def test_clean_text_is_allowed(detector: PiiDetector, text: str) -> None:
    assert detector.scan_sync((text,), "redact").result == ALLOW


@pytest.mark.parametrize(
    "text", ["call me on +1 415-555-0134", "dial 202.555.0143", "reach me on 617 555 0123"]
)
def test_phone_without_a_context_word_is_still_redacted(detector: PiiDetector, text: str) -> None:
    # Presidio scores a bare number 0.4 ("phone"/"number" nearby lifts it to 0.75); phones
    # use their own 0.4 threshold (T3.6: recall 5/9 at 0.5).
    scan = detector.scan_sync((text,), "redact")

    assert scan.result.redacted_messages is not None
    assert "<PHONE_NUMBER>" in scan.result.redacted_messages[0]


@pytest.mark.parametrize(
    "text",
    [
        "My name is John Smith",
        "I live in Berlin",
        "What is the capital of France?",
        "Convert 30 Celsius to Fahrenheit",
    ],
)
def test_names_and_places_are_not_pii(detector: PiiDetector, text: str) -> None:
    # Owner's choice (T3.6): structured PII only; 8 of 30 clean prompts were mangled before.
    scan = detector.scan_sync((text,), "redact")

    assert scan.result == ALLOW


def test_only_phones_get_the_lower_threshold(
    detector: PiiDetector, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = "aaa bbb"
    scored = [
        RecognizerResult("IP_ADDRESS", 0, 3, 0.45),
        RecognizerResult("PHONE_NUMBER", 4, 7, 0.45),
    ]
    monkeypatch.setattr(detector.analyzer, "analyze", lambda **_: scored)

    scan = detector.scan_sync((text,), "redact")

    assert scan.result.redacted_messages == ("aaa <PHONE_NUMBER>",)


def test_lookalike_characters_are_normalized_before_scanning(detector: PiiDetector) -> None:
    kelvin = "\u212a"  # KELVIN SIGN, NFKC -> "K"

    scan = detector.scan_sync((f"my iban is D{kelvin}50 0040 0440 1162 43",), "redact")

    assert scan.result.action is GuardAction.REDACT
    assert scan.result.redacted_messages == ("my iban is <IBAN_CODE>",)


def test_redact_keeps_every_message_in_order(detector: PiiDetector) -> None:
    scan = detector.scan_sync(("Be brief.", "mail jane.doe@example.com"), "redact")

    assert scan.result.redacted_messages == ("Be brief.", "mail <EMAIL_ADDRESS>")


@pytest.mark.parametrize(
    ("mode", "action"),
    [("flag", GuardAction.FLAG), ("block", GuardAction.BLOCK)],
)
def test_flag_and_block_modes_name_pii_without_redacting(
    detector: PiiDetector, mode: str, action: GuardAction
) -> None:
    scan = detector.scan_sync(("mail jane.doe@example.com",), mode)  # type: ignore[arg-type]

    assert scan.result.action is action
    assert dict(scan.result.categories) == {PII: action}
    assert scan.result.redacted_messages is None


def test_off_mode_allows_without_scanning(detector: PiiDetector) -> None:
    scan = detector.scan_sync(("mail jane.doe@example.com",), "off")

    assert scan.result == ALLOW
    assert scan.found == (False,)


def test_the_scan_runs_no_neural_spacy_components(detector: PiiDetector) -> None:
    # ADR-012: every PII entity is pattern/checksum based; NER, parser and tagger cost ~90% of
    # the scan (an 11k-character prompt: ~255 ms -> ~17 ms) and are not needed for it. The one
    # active pipe only copies each token's lowercase text into its lemma, for context words.
    nlp = detector.analyzer.nlp_engine.nlp["en"]  # type: ignore[attr-defined]

    assert nlp.pipe_names == [LOWERCASE_LEMMA]


@pytest.mark.parametrize(
    ("text", "entity", "with_context"),
    [
        ("my phone number is 2125550187", "PHONE_NUMBER", 0.75),
        ("server ip 192.0.2.10 is down", "IP_ADDRESS", 0.95),
    ],
)
def test_context_words_still_raise_scores(
    detector: PiiDetector, text: str, entity: str, with_context: float
) -> None:
    # Presidio matches context words against lemmas; without a lemma they never match.
    scores = [
        r.score
        for r in detector.analyzer.analyze(text=text, language="en")
        if r.entity_type == entity
    ]

    assert max(scores) >= with_context


def test_found_marks_which_texts_held_pii(detector: PiiDetector) -> None:
    scan = detector.scan_sync(("Be brief.", "mail jane.doe@example.com"), "redact")

    assert scan.found == (False, True)


def test_repr_never_shows_text(detector: PiiDetector) -> None:
    scan = detector.scan_sync(("I live in Berlin, mail jane.doe@example.com",), "redact")

    shown = repr(scan)
    assert "Berlin" not in shown
    assert "jane" not in shown
    assert "REDACT" in shown


def test_no_messages_is_allowed(detector: PiiDetector) -> None:
    scan = detector.scan_sync((), "redact")

    assert scan.result == ALLOW
    assert scan.found == ()


async def test_scan_runs_off_the_event_loop_thread(
    detector: PiiDetector, monkeypatch: pytest.MonkeyPatch
) -> None:
    threads: list[int] = []
    analyze = detector.analyzer.analyze

    def recording(*args: Any, **kwargs: Any) -> Any:
        threads.append(threading.get_ident())
        return analyze(*args, **kwargs)

    monkeypatch.setattr(detector.analyzer, "analyze", recording)

    scan = await detector.scan(("mail jane.doe@example.com",), "redact")

    assert scan.result.redacted_messages == ("mail <EMAIL_ADDRESS>",)
    assert threads and threading.get_ident() not in threads


def test_analyzer_failure_hides_text(
    detector: PiiDetector, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("leaked jane.doe@example.com")

    monkeypatch.setattr(detector.analyzer, "analyze", boom)

    with pytest.raises(PiiDetectorError) as caught:
        detector.scan_sync(("mail jane.doe@example.com",), "redact")

    assert "jane" not in str(caught.value)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


def test_unknown_model_fails_at_build() -> None:
    with pytest.raises(PiiDetectorError):
        build_pii_detector("en_core_web_does_not_exist")


async def test_closed_detector_refuses_work(detector: PiiDetector) -> None:
    closing = PiiDetector(detector.analyzer, detector.anonymizer)  # same engines, own thread
    closing.close()

    with pytest.raises(PiiDetectorError):
        await closing.scan(("hello",), "redact")
