"""Mismatch guard for L2 candidates (docs/design.md section 5, step 2). Pure: no I/O, no clock.

Similarity is not equivalence: "Is the refund window 30 days?" and "... 60 days?" embed almost
identically. A candidate is rejected when the query and the cached prompt differ in, checked in
this order (the first difference names the reason):

- numbers, in order: digits, number words ("thirty" = 30, "1,000" = 1000, "2.5 million"),
  ordinals ("2nd" = "second"), and other numerals ("²", "½") taken literally;
- arithmetic operators, in order, as words or symbols (plus/add/+, minus/subtract/-, times/×/*,
  divided/÷//, power/^, half, double, average, equals/=/≠ ...); "-" and "/" count only
  between digits, so "well-known" and "and/or" are not operators;
- negations (not, no, never, without, except, nor, none, nothing, nobody, neither, nowhere,
  non; "n't" and "cannot" count as "not"), compared as counts; and negation by prefix: a word
  on one side that is un/in/im/il/ir/dis/non + a word (4+ letters) on the other side only
  ("safe" vs "unsafe", "connect" vs "disconnect");
- antonyms from a small table of opposite poles (allow/forbid, enable/disable,
  accept/decline, increase/decrease, open/closed, early/late, hot/cold, buy/sell,
  send/receive ...): a mismatch only when the two sides use different poles of the same
  group, so a synonym that is not in the table costs nothing;
- comparison words and symbols (more = greater, less = fewer, before/after, above/below,
  superlatives, `>`, `<`, `>=`, `<=`), compared as sets;
- direction: the word after from / into / than / versus / vs, and after "to" when the prompt
  converts or translates (from, convert, translate, change), compared as counts ("celsius to
  fahrenheit" is not "fahrenheit to celsius");
- time words (months, weekdays, today/tomorrow/yesterday/tonight): a backstop for NER;
- named entities from spaCy NER, which the caller runs only when a candidate exists
  (ADR-012). Every entity of either side must occur in both prompts, in the same order ("Is
  Paris bigger than London?" is not the reverse); an entity NER found on one side only is
  fine if its text is in the other prompt, so NER missing "jane smith" in lowercase is not a
  miss.

When unsure it says mismatch: entities that could not be extracted (`None`), an empty prompt
or a number too large to handle give `uncertain`. Being strict costs hits, never
correctness; the Phase 8 sweep measures the cost. Known strict spots: "one" as a pronoun,
"second" as time, "times" in "how many times", "add" as in "add a user", "over" as
"finished", "close" as "near", a prefixed word whose stem is an unrelated word ("inform" vs
"form"). Not caught: antonyms outside the table or with other prefixes ("normal" vs
"abnormal"), and two opposite words swapped ("debit ... credit" vs "credit ... debit"); the
similarity threshold and the optional verifier cover those.
"""

import re
import unicodedata
from collections import Counter
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from typing import Final, NamedTuple


class MismatchReason(StrEnum):
    UNCERTAIN = "uncertain"
    NUMBERS = "numbers"
    ARITHMETIC = "arithmetic"
    NEGATION = "negation"
    ANTONYM = "antonym"
    COMPARISON = "comparison"
    DIRECTION = "direction"
    TIME = "time"
    ENTITIES = "entities"


@dataclass(frozen=True, slots=True)
class Mismatch:
    mismatch: bool
    reason: MismatchReason | None

    def __post_init__(self) -> None:
        if self.mismatch != (self.reason is not None):
            raise ValueError("a mismatch has a reason and a match has none")

    def __iter__(self) -> Iterator[object]:
        yield self.mismatch
        yield self.reason

    def __bool__(self) -> bool:
        # Always-truthy would make `if check_mismatch(...)` reject every candidate silently.
        raise TypeError("read .mismatch (or unpack) instead of testing the result")


class Entity(NamedTuple):
    label: str  # spaCy label, e.g. PERSON, GPE, MONEY
    text: str

    def __repr__(self) -> str:  # the text is prompt content: never in a repr
        return f"Entity(label={self.label!r}, text=<{len(self.text)} chars>)"


# Number-like labels (CARDINAL, ORDINAL) are left to the number check, which reads both
# digits and words; units and currencies (QUANTITY, MONEY, PERCENT) are compared as text.
ENTITY_LABELS: Final = frozenset(
    {
        "PERSON", "NORP", "FAC", "ORG", "GPE", "LOC", "PRODUCT", "EVENT", "WORK_OF_ART",
        "LAW", "LANGUAGE", "DATE", "TIME", "PERCENT", "MONEY", "QUANTITY",
    }
)  # fmt: skip

_UNITS: Final = {
    w: i for i, w in enumerate("zero one two three four five six seven eight nine".split())
}
_TEENS: Final = {
    w: 10 + i
    for i, w in enumerate(
        "ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split()
    )
}
_TENS: Final = {
    w: 20 + 10 * i
    for i, w in enumerate("twenty thirty forty fifty sixty seventy eighty ninety".split())
}
_SCALES: Final = {
    "hundred": 100, "thousand": 10**3, "million": 10**6, "billion": 10**9, "trillion": 10**12
}  # fmt: skip
_ORDINALS: Final = {
    **{w: i + 1 for i, w in enumerate(
        "first second third fourth fifth sixth seventh eighth ninth".split())},
    **{w: 10 + i for i, w in enumerate(
        "tenth eleventh twelfth thirteenth fourteenth fifteenth sixteenth seventeenth "
        "eighteenth nineteenth".split())},
    **{w: 20 + 10 * i for i, w in enumerate(
        "twentieth thirtieth fortieth fiftieth sixtieth seventieth eightieth ninetieth".split())},
    "hundredth": 100, "thousandth": 10**3, "millionth": 10**6,
}  # fmt: skip

_NEGATIONS: Final = frozenset(
    "not no never without except nor none nothing nobody neither nowhere non".split()
)
_NEGATING_PREFIXES: Final = ("non", "dis", "un", "in", "im", "il", "ir")
_MIN_STEM: Final = 4  # "unit" is not un + "it"
# Opposite poles: (one side's words, the other side's words). Comparatives in _COMPARISONS
# (later, cheaper, longer ...) are left there; prefix negations (unsafe) need no entry.
_ANTONYM_GROUPS: Final = (
    ("allow allows allowed allowing permit permits permitted permitting",
     "forbid forbids forbade forbidden forbidding prohibit prohibits prohibited prohibiting "
     "ban bans banned banning"),
    ("accept accepts accepted accepting approve approves approved approving",
     "reject rejects rejected rejecting decline declines declined declining refuse refuses "
     "refused refusing deny denies denied denying"),
    ("include includes included including", "exclude excludes excluded excluding"),
    ("enable enables enabled enabling", "disable disables disabled disabling"),
    ("increase increases increased increasing raise raises raised raising",
     "decrease decreases decreased decreasing reduce reduces reduced reducing"),
    ("open opens opened", "close closes closed shut"),
    ("start starts started starting begin begins began",
     "stop stops stopped stopping end ends ended finish finishes finished"),
    ("succeed succeeds succeeded success successful", "fail fails failed failing failure"),
    ("win wins won winning", "lose loses lost losing"),
    ("buy buys bought buying purchase purchased", "sell sells sold selling"),
    ("send sends sent sending", "receive receives received receiving"),
    ("import imports imported importing", "export exports exported exporting"),
    ("upload uploads uploaded uploading", "download downloads downloaded downloading"),
    ("early", "late"),
    ("warm warmer warmest hot hotter hottest", "cold colder coldest"),
    ("true", "false"),
    ("safe", "dangerous risky"),
    ("good", "bad"),
    ("cheap", "expensive costly"),
    ("long", "short"),
    ("fast quick", "slow"),
    ("big large huge", "small tiny"),
    ("high", "low"),
)  # fmt: skip
_POLES: Final = {
    word: (group, pole)
    for group, poles in enumerate(_ANTONYM_GROUPS)
    for pole, words in enumerate(poles)
    for word in words.split()
}
_COMPARISONS: Final = {
    "more": "more", "greater": "more", "less": "less", "fewer": "less",
    **{w: w for w in (
        "before after above below over under earlier later larger largest smaller smallest "
        "bigger biggest higher highest lower lowest longer longest shorter shortest older "
        "oldest younger youngest faster fastest slower slowest cheaper cheapest better best "
        "worse worst most least max maximum min minimum exceed exceeds").split()},
}  # fmt: skip
# "mean" is left out: "what does X mean" is far more common than the average.
_OPERATOR_WORDS: Final = {
    "plus": "+", "add": "+", "sum": "+", "minus": "-", "negative": "-", "subtract": "-",
    "difference": "-", "times": "*", "multiplied": "*", "multiply": "*", "product": "*",
    "divided": "/", "divide": "/", "quotient": "/", "power": "^", "squared": "^2",
    "cubed": "^3", "percent": "%", "root": "root", "modulo": "mod", "mod": "mod",
    "half": "half", "double": "double", "twice": "double", "triple": "triple",
    "quarter": "quarter", "average": "avg", "equal": "=", "equals": "=",
}  # fmt: skip
_OPERATOR_SYMBOLS: Final = {
    "+": "+", "-": "-", "*": "*", "×": "*", "/": "/", "÷": "/", "^": "^", "%": "%",
    "=": "=", "==": "=", "≠": "!=", "!=": "!=",
}  # fmt: skip
_DIRECTION_WORDS: Final = frozenset({"from", "into", "than", "versus", "vs"})
_CONVERSION_CUES: Final = frozenset({"from", "convert", "translate", "change"})
_ARTICLES: Final = frozenset({"a", "an", "the"})
_SYMBOLS: Final = {">": "more", "<": "less", ">=": "gte", "≥": "gte", "<=": "lte", "≤": "lte"}
# "may" is left out: as a verb it would reject "May I ...?" against "Can I ...?".
_TIME_WORDS: Final = frozenset(
    "january february march april june july august september october november december "
    "monday tuesday wednesday thursday friday saturday sunday "
    "today tomorrow yesterday tonight".split()
)

_TOKEN: Final = re.compile(
    r"(?P<num>(?:(?<![\w.)])[-−])?(?:\d{1,3}(?:,\d{3})+(?:\.\d+)?(?!\d|,\d)|\d+(?:\.\d+)*))"
    r"(?:(?P<ord>st|nd|rd|th)(?![^\W\d_]))?"
    r"|(?P<word>[^\W\d_]+(?:['’][^\W\d_]+)*)"
    r"|(?P<sym>>=|<=|[≥≤<>])"
    r"|(?P<op>!=|==|[+*×÷^%=≠]|(?<=\d)\s*[-/]\s*(?=\d))"
)


class _Token(NamedTuple):
    kind: str  # "num", "ord", "word", "special", "sym", "op"
    value: str

    def __repr__(self) -> str:  # the value is prompt content: never in a repr
        return f"_Token(kind={self.kind!r}, value=<{len(self.value)} chars>)"


def _fold(text: str) -> str:
    return " ".join(text.casefold().split())


def _literal_number(raw: str) -> str:
    """Canonical text of a written number: ASCII digits, no thousands commas, no trailing
    decimal zeros. Leading zeros stay: "02134" is not "2134"."""
    digits = "".join(str(unicodedata.decimal(c)) if c.isdecimal() else c for c in raw)
    text = digits.replace("−", "-").replace(",", "")
    if text.count(".") == 1:
        text = text.rstrip("0").rstrip(".")
    return text


def _decimal_text(value: Decimal) -> str:
    return format(value.normalize(), "f")


def _tokens(text: str) -> list[_Token]:
    out: list[_Token] = []
    for match in _TOKEN.finditer(text):
        if match["num"] is not None:
            kind = "ord" if match["ord"] else "num"
            out.append(_Token(kind, _literal_number(match["num"])))
        elif match["word"] is not None:
            out.extend(_split_numerals(match["word"]))
        elif match["sym"] is not None:
            out.append(_Token("sym", match["sym"]))
        else:
            out.append(_Token("op", match["op"].strip()))
    return out


def _split_numerals(word: str) -> Iterator[_Token]:
    """Numerals that are not decimal digits ("²", "½", "Ⅳ") match as word characters; each
    becomes its own token, taken literally."""
    letters: list[str] = []
    for char in word:
        if char.isnumeric():
            if letters:
                yield _Token("word", "".join(letters))
                letters = []
            yield _Token("special", char)
        else:
            letters.append(char)
    if letters:
        yield _Token("word", "".join(letters))


class _NumberReader:
    """Folds runs of number words (and a digit followed by a scale word) into values."""

    def __init__(self) -> None:
        self.out: list[str] = []
        self._reset()

    def _reset(self) -> None:
        self._total = Decimal(0)
        self._current = Decimal(0)
        self._state = "empty"  # empty, digits, unit, teen, tens, scale
        self._literal: str | None = None  # a digit token not (yet) scaled

    @property
    def active(self) -> bool:
        return self._state != "empty"

    def flush(self) -> None:
        if self._state == "digits" and self._literal is not None:
            self.out.append(self._literal)
        elif self.active:
            self.out.append(_decimal_text(self._total + self._current))
        self._reset()

    def digits(self, literal: str) -> None:
        self.flush()
        self._literal = literal
        try:
            self._current = Decimal(literal)
            self._state = "digits"
        except ArithmeticError:  # e.g. "1.2.3": kept literally, never scaled
            self.out.append(literal)
            self._reset()

    def word(self, word: str, next_word: str | None) -> bool:
        """Consume `word` if it is part of a number; False if it is not."""
        if word in _UNITS:
            return self._small(_UNITS[word], "unit", ("unit", "teen", "digits"))
        if word in _TEENS:
            return self._small(_TEENS[word], "teen", ("unit", "teen", "tens", "digits"))
        if word in _TENS:
            return self._small(_TENS[word], "tens", ("unit", "teen", "tens", "digits"))
        if word in _SCALES:
            self._scale(_SCALES[word])
            return True
        if word in _ORDINALS:
            value = _ORDINALS[word]
            if value >= 100 and self.active:
                ordinal = (self._total + (self._current or 1)) * value
            elif self._state == "tens" and value < 10:
                ordinal = self._total + self._current + value
            else:
                self.flush()
                ordinal = Decimal(value)
            self._reset()
            self.out.append(f"ord:{_decimal_text(Decimal(ordinal))}")
            return True
        if word == "and" and self._state == "scale" and next_word in _SMALL_WORDS:
            return True
        if word in ("a", "one") and next_word in _SCALES and not self.active:
            self._current, self._state = Decimal(1), "unit"
            return True
        return False

    def _small(self, value: int, state: str, starts_new: tuple[str, ...]) -> bool:
        if self._state in starts_new:
            self.flush()
        self._current += value
        self._state = state
        return True

    def _scale(self, scale: int) -> None:
        current = self._current if self.active else Decimal(1)
        if scale == 100:
            self._current = current * scale
        else:
            self._total += current * scale
            self._current = Decimal(0)
        self._literal = None
        self._state = "scale"


_SMALL_WORDS: Final = frozenset(_UNITS) | frozenset(_TEENS) | frozenset(_TENS)


def numbers(text: str) -> tuple[str, ...]:
    """Every number in `text`, in order, as canonical text (ordinals as "ord:N")."""
    tokens = _tokens(_fold(text))
    reader = _NumberReader()
    for index, token in enumerate(tokens):
        if token.kind == "num":
            reader.digits(token.value)
        elif token.kind == "ord":
            reader.flush()
            reader.out.append(f"ord:{token.value}")
        elif token.kind == "special":
            reader.flush()
            reader.out.append(token.value)
        elif token.kind == "word":
            following = tokens[index + 1] if index + 1 < len(tokens) else None
            next_word = following.value if following and following.kind == "word" else None
            if not reader.word(token.value, next_word):
                reader.flush()
        else:
            reader.flush()
    reader.flush()
    return tuple(reader.out)


def _words(text: str) -> list[str]:
    return [t.value for t in _tokens(_fold(text)) if t.kind == "word"]


def _operators(text: str) -> tuple[str, ...]:
    found: list[str] = []
    for token in _tokens(_fold(text)):
        if token.kind == "op":
            found.append(_OPERATOR_SYMBOLS[token.value])
        elif token.kind == "word" and token.value in _OPERATOR_WORDS:
            found.append(_OPERATOR_WORDS[token.value])
    return tuple(found)


def _negations(text: str) -> Counter[str]:
    found: Counter[str] = Counter()
    for word in _words(text):
        if word in _NEGATIONS:
            found[word] += 1
        elif word == "cannot" or word.endswith(("n't", "n’t")):
            found["not"] += 1
    return found


def _prefix_negated(words: frozenset[str], others: frozenset[str]) -> bool:
    """A word of `words` is a negating prefix + a word that only `others` has."""
    only_here, only_there = words - others, others - words
    return any(
        word.startswith(prefix) and len(word) - len(prefix) >= _MIN_STEM
        and word[len(prefix):] in only_there
        for word in only_here
        for prefix in _NEGATING_PREFIXES
    )  # fmt: skip


def _poles(words: frozenset[str]) -> dict[int, frozenset[int]]:
    found: dict[int, set[int]] = {}
    for word in words:
        if word in _POLES:
            group, pole = _POLES[word]
            found.setdefault(group, set()).add(pole)
    return {group: frozenset(poles) for group, poles in found.items()}


def _opposed(query: frozenset[str], candidate: frozenset[str]) -> bool:
    """Both sides use an antonym group, with different poles."""
    left, right = _poles(query), _poles(candidate)
    return any(left[g] != right[g] for g in left.keys() & right.keys())


def _comparisons(text: str) -> frozenset[str]:
    tokens = _tokens(_fold(text))
    words = {_COMPARISONS[t.value] for t in tokens if t.kind == "word" and t.value in _COMPARISONS}
    symbols = {_SYMBOLS[t.value] for t in tokens if t.kind == "sym"}
    return frozenset(words | symbols)


def _directions(text: str) -> Counter[tuple[str, str]]:
    """(preposition, next word) pairs; articles are skipped."""
    words = [w for w in _words(text) if w not in _ARTICLES]
    converting = not _CONVERSION_CUES.isdisjoint(words)
    pairs: Counter[tuple[str, str]] = Counter()
    for word, following in zip(words, words[1:], strict=False):
        if word in _DIRECTION_WORDS or (converting and word == "to"):
            role = "to" if word == "into" else "vs" if word == "versus" else word
            pairs[(role, following)] += 1
    return pairs


def _time_words(text: str) -> frozenset[str]:
    return frozenset(w for w in _words(text) if w in _TIME_WORDS)


def _entity_texts(entities: Sequence[Entity]) -> frozenset[str]:
    texts = (_fold(e.text) for e in entities if e.label in ENTITY_LABELS)
    return frozenset(t for t in texts if t)


def _position(phrase: str, text: str) -> int | None:
    found = re.search(rf"(?<!\w){re.escape(phrase)}(?!\w)", text)
    return None if found is None else found.start()


def _entity_order(texts: frozenset[str], folded: str) -> list[str] | None:
    """The entity texts in order of first occurrence; None if one does not occur."""
    positions = {t: _position(t, folded) for t in texts}
    if any(p is None for p in positions.values()):
        return None
    return sorted(texts, key=lambda t: (positions[t] or 0, t))


def _entities_differ(
    query: str, candidate: str, query_entities: Sequence[Entity], cand_entities: Sequence[Entity]
) -> bool:
    """Every entity of either side must occur in both prompts, in the same order. An entity
    NER found on one side only is fine if its text is in the other prompt."""
    texts = _entity_texts(query_entities) | _entity_texts(cand_entities)
    in_query = _entity_order(texts, _fold(query))
    in_candidate = _entity_order(texts, _fold(candidate))
    return in_query is None or in_candidate is None or in_query != in_candidate


def check_mismatch(
    query: str,
    candidate: str,
    query_entities: Sequence[Entity] | None,
    candidate_entities: Sequence[Entity] | None,
) -> Mismatch:
    """Compare the normalized query with a candidate's `prompt_norm`. Checks run in a fixed
    order and the first difference names the reason."""
    if query_entities is None or candidate_entities is None:
        return Mismatch(True, MismatchReason.UNCERTAIN)
    if not query.strip() or not candidate.strip():
        return Mismatch(True, MismatchReason.UNCERTAIN)
    try:
        same_numbers = numbers(query) == numbers(candidate)
    except ArithmeticError:  # e.g. decimal.Overflow on an absurd number: never raise
        return Mismatch(True, MismatchReason.UNCERTAIN)
    if not same_numbers:
        return Mismatch(True, MismatchReason.NUMBERS)
    if _operators(query) != _operators(candidate):
        return Mismatch(True, MismatchReason.ARITHMETIC)
    query_words, cand_words = frozenset(_words(query)), frozenset(_words(candidate))
    if _negations(query) != _negations(candidate) or (
        _prefix_negated(query_words, cand_words) or _prefix_negated(cand_words, query_words)
    ):
        return Mismatch(True, MismatchReason.NEGATION)
    if _opposed(query_words, cand_words):
        return Mismatch(True, MismatchReason.ANTONYM)
    if _comparisons(query) != _comparisons(candidate):
        return Mismatch(True, MismatchReason.COMPARISON)
    if _directions(query) != _directions(candidate):
        return Mismatch(True, MismatchReason.DIRECTION)
    if _time_words(query) != _time_words(candidate):
        return Mismatch(True, MismatchReason.TIME)
    if _entities_differ(query, candidate, query_entities, candidate_entities):
        return Mismatch(True, MismatchReason.ENTITIES)
    return Mismatch(False, None)
