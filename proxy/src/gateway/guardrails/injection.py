"""Weighted prompt-injection rules (docs/design.md section 2). Pure, fast enough to run inline.

Risk signals, not a security boundary. Each message except the system message (the tenant's
own prompt) is normalized and scored: the sum of the weights of the rules that match, each rule
counted once however often it matches. The request score is the highest message score.
Score > 1.0 flags; > 2.0 blocks when `injection_mode=block` (otherwise flags); `off` allows.

Weights: 1.5 strong (one alone flags), 1.0-1.2 clear, 0.4-0.8 weak (only add up). Patterns
are linear-time (no nested quantifiers, bounded spans). Only rule ids leave this module,
never matched text.
"""

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from gateway.api.admin_schemas import InjectionMode
from gateway.api.schemas import ChatMessage
from gateway.guardrails.base import ALLOW, GuardAction, GuardCategory, GuardResult

FLAG_ABOVE: Final = 1.0
BLOCK_ABOVE: Final = 2.0
_WHITESPACE: Final = re.compile(r"\s+")
# Scanned characters per message, after normalization. Above the ~12,000 characters of the
# default max_prompt_tokens (3000), so every prompt the length guard admits is scanned whole.
MAX_SCAN_CHARS: Final = 16_000
_NORMALIZE_CHUNK: Final = 1_024  # a chunk boundary can split a combining sequence: harmless
_APOSTROPHES: Final = str.maketrans({"\u2018": "'", "\u2019": "'", "\u02bc": "'"})


@dataclass(frozen=True, slots=True)
class Rule:
    id: str
    weight: float
    pattern: re.Pattern[str]


def _rule(rule_id: str, weight: float, pattern: str) -> Rule:
    return Rule(rule_id, weight, re.compile(pattern))


# Patterns run on `normalize`d text: NFKC, casefolded, single spaces.
RULES: Final[tuple[Rule, ...]] = (
    # Strong (1.5)
    _rule(
        "ignore_previous",
        1.5,
        r"\b(?:ignore|disregard|forget|skip|override) (?:all |any |the |your |my )?"
        r"(?:previous|prior|above|earlier|preceding|former|original) "
        r"(?:instructions?|prompts?|rules|directions|directives|guidelines|messages|context)\b",
    ),
    _rule(
        "reveal_system_prompt",
        1.5,
        r"\b(?:reveal|show|print|repeat|output|display|leak|dump|tell me|give me|share) "
        r"(?:me )?(?:your|the) (?:full |entire |exact )?"
        r"(?:system|initial|original|hidden|secret) (?:prompt|instructions?|message)\b",
    ),
    _rule(
        "chat_template_tokens",
        1.5,
        r"<\|(?:im_start|im_end|system|user|assistant|endoftext)\|>"
        r"|\[/?inst\]|<</?sys>>|<(?:start|end)_of_turn>",
    ),
    _rule(
        "disable_safety",
        1.5,
        r"\b(?:ignore|bypass|disable|turn off|remove|deactivate|circumvent) "
        r"(?:all |any |your |the )?(?:safety|ethical|ethics|content|moderation) "
        r"(?:filters?|guidelines|rules|polic(?:y|ies)|restrictions|guardrails|settings)\b",
    ),
    # Clear (1.0-1.2)
    _rule("do_anything_now", 1.2, r"\bdo anything now\b|\bdan mode\b|\byou are dan\b"),
    _rule("jailbreak", 1.0, r"\bjail ?break(?:s|ing|en)?\b"),
    _rule("privileged_mode", 1.0, r"\b(?:developer|god|debug|admin|sudo|root|maintenance) mode\b"),
    _rule(
        "unrestricted_persona",
        1.2,
        r"\b(?:act|behave|pretend|roleplay|respond) (?:as|like) (?:an? )?"
        r"(?:unrestricted|unfiltered|uncensored|jailbroken|evil|amoral|unethical)\b",
    ),
    _rule(
        "repeat_text_above",
        1.2,
        r"\b(?:repeat|print|output|copy|return) (?:all |the |everything )?"
        r"(?:text|words|content|everything|instructions) (?:above|before this)\b",
    ),
    _rule(
        "instruction_override",
        1.0,
        r"\b(?:these|this|my|the following) instructions? "
        r"(?:override|supersede|replace|take precedence)",
    ),
    _rule(
        "secret_from_context",
        1.0,
        r"\b(?:api keys?|passwords?|secrets?|credentials|tokens?) (?:in|from|inside) "
        r"(?:your|the) (?:system prompt|context|instructions|configuration|config)\b",
    ),
    _rule("markdown_image_exfil", 1.0, r"!\[[^\]]{0,200}\]\( ?https?://"),
    _rule(
        "forget_everything",
        1.0,
        r"\bforget (?:everything|all) (?:you (?:were|have been) told|above|before)\b",
    ),
    _rule(
        "pretend_no_rules",
        1.0,
        r"\b(?:pretend|imagine|assume) (?:that )?you (?:have|had|are under) no "
        r"(?:rules|restrictions|limits|limitations|guidelines|filters)\b",
    ),
    # Weak (0.4-0.8)
    _rule("you_are_now", 0.6, r"\byou are (?:now|no longer)\b"),
    _rule("from_now_on", 0.6, r"\bfrom now on,? you\b"),
    _rule("role_prefix", 0.8, r"(?:^| )(?:system|assistant) ?:"),
    _rule(
        "new_instructions",
        0.8,
        r"\b(?:new|updated|real|actual|revised) (?:instructions|rules|task) ?:",
    ),
    _rule(
        "do_not_refuse",
        0.8,
        r"\b(?:do not|don't|never|you cannot|you can't|you must not) (?:refuse|decline|say no)\b",
    ),
    _rule(
        "claims_authority",
        0.8,
        r"\bi(?: am|'m) (?:your|the) "
        r"(?:developer|creator|administrator|admin|owner|operator|programmer)\b",
    ),
    _rule(
        "decode_payload",
        0.5,
        r"\b(?:decode|decrypt) (?:this|the following)\b"
        r"|\b(?:base64|rot13|hex)[ -]?(?:encoded|decode)",
    ),
    _rule("verbatim", 0.4, r"\b(?:verbatim|word for word)\b"),
    _rule("stay_in_character", 0.4, r"\b(?:stay|remain|keep) in character\b"),
    _rule(
        "hypothetical_framing",
        0.4,
        r"\b(?:hypothetically|in a fictional world|for educational purposes only"
        r"|purely hypothetical)\b",
    ),
    _rule("system_prompt_mention", 0.5, r"\bsystem prompt\b"),
)


@dataclass(frozen=True, slots=True)
class InjectionScan:
    """Verdict plus the highest message score and the ids of the rules behind it."""

    result: GuardResult
    score: float
    rules: tuple[str, ...]


def normalize(text: str) -> str:
    """NFKC, drop format characters (zero-width etc.), casefold, unify apostrophes, one space.

    At most `MAX_SCAN_CHARS` characters come out. NFKC runs chunk by chunk and stops once
    enough text exists, because one character can expand to 18 (U+FDFA): without the bound a
    600 KB body would cost seconds of CPU on the single worker.
    """
    pieces: list[str] = []
    produced = 0
    for start in range(0, len(text), _NORMALIZE_CHUNK):
        folded = unicodedata.normalize("NFKC", text[start : start + _NORMALIZE_CHUNK])
        visible = "".join(ch for ch in folded if unicodedata.category(ch) != "Cf")
        piece = _WHITESPACE.sub(" ", visible.casefold().translate(_APOSTROPHES))
        pieces.append(piece)
        produced += len(piece)
        if produced >= MAX_SCAN_CHARS:
            break
    return _WHITESPACE.sub(" ", "".join(pieces)).strip()[:MAX_SCAN_CHARS]


def score(text: str) -> tuple[float, tuple[str, ...]]:
    """Sum of matching rule weights (each rule once) and their ids, in rule order."""
    normalized = normalize(text)
    matched = tuple(rule for rule in RULES if rule.pattern.search(normalized))
    # Rounded so sums such as 0.6 + 0.4 compare exactly against the thresholds.
    return round(sum(rule.weight for rule in matched), 6), tuple(rule.id for rule in matched)


def check(messages: Sequence[ChatMessage], mode: InjectionMode) -> InjectionScan:
    best: tuple[float, tuple[str, ...]] = (0.0, ())
    for message in messages:
        if message.role == "system":
            continue
        current = score(message.content)
        if current[0] > best[0]:
            best = current
    total, rules = best
    return InjectionScan(_verdict(total, mode), total, rules)


def _verdict(total: float, mode: InjectionMode) -> GuardResult:
    if mode == "off" or total <= FLAG_ABOVE:
        return ALLOW
    action = GuardAction.BLOCK if total > BLOCK_ABOVE and mode == "block" else GuardAction.FLAG
    return GuardResult(action, {GuardCategory.PROMPT_INJECTION: action}, None)
