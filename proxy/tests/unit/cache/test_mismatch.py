"""T5.3: the mismatch guard (`cache/mismatch.py`, pure).

The table holds near-misses (must be rejected, with the expected reason) and paraphrases (must
pass). Entities are what spaCy NER would return for each side; `None` means extraction failed.
Add cases with the `/mismatch-case` skill. Phase 5 needs >= 40 rows: see `test_case_count`.
"""

import time
from dataclasses import dataclass

import pytest

from gateway.cache.keys import normalize_text
from gateway.cache.mismatch import (
    ENTITY_LABELS,
    Entity,
    Mismatch,
    MismatchReason,
    check_mismatch,
    numbers,
)

R = MismatchReason
NO_ENTITIES: tuple[Entity, ...] = ()


def ents(*pairs: tuple[str, str]) -> tuple[Entity, ...]:
    return tuple(Entity(label, text) for label, text in pairs)


@dataclass(frozen=True)
class Case:
    query: str
    candidate: str
    reason: MismatchReason | None  # None: a paraphrase that must pass
    query_entities: tuple[Entity, ...] | None = NO_ENTITIES
    candidate_entities: tuple[Entity, ...] | None = NO_ENTITIES


JANE = ents(("PERSON", "Jane Smith"))
CASES: list[Case] = [
    # numbers, including number words, order, ordinals and non-decimal numerals
    Case("Is the refund window 30 days?", "Is the refund window 60 days?", R.NUMBERS),
    Case("What is 10 divided by 2?", "What is 2 divided by 10?", R.NUMBERS),
    Case("Is the refund window thirty days?", "Is the refund window sixty days?", R.NUMBERS),
    Case("What happened in 1969?", "What happened in 1968?", R.NUMBERS),
    Case("Convert 5.5 km to miles", "Convert 5.25 km to miles", R.NUMBERS),
    Case("What is 2 to the power of 10?", "What is 2 to the power of 100?", R.NUMBERS),
    Case("Who finished second in the race?", "Who finished third in the race?", R.NUMBERS),
    Case("What is 3²?", "What is 32?", R.NUMBERS),
    Case("What is ½ of 10?", "What is ¼ of 10?", R.NUMBERS),
    Case("What is -5 + 3?", "What is 5 + 3?", R.NUMBERS),
    Case("Is twenty-one a prime?", "Is twenty-two a prime?", R.NUMBERS),
    Case("How many sides does a hexagon have?", "How many sides do 2 hexagons have?", R.NUMBERS),
    # arithmetic operators
    Case("What is 5 plus 3?", "What is 5 minus 3?", R.ARITHMETIC),
    Case("What is 10 divided by 2?", "What is 10 times 2?", R.ARITHMETIC),
    Case("What is 7 * 6?", "What is 7 + 6?", R.ARITHMETIC),
    Case("What is minus 5 plus 3?", "What is 5 plus 3?", R.ARITHMETIC),
    Case("Increase 50 by 10%", "Increase 50 by 10", R.ARITHMETIC),
    Case("What is 5 - 3 + 2?", "What is 5 + 3 - 2?", R.ARITHMETIC),
    # negations
    Case(
        "Can I return an item without a receipt?",
        "Can I return an item with a receipt?",
        R.NEGATION,
    ),
    Case("Is aspirin safe during pregnancy?", "Is aspirin not safe during pregnancy?", R.NEGATION),
    Case("Why don't cats like water?", "Why do cats like water?", R.NEGATION),
    Case("Which countries never had a king?", "Which countries had a king?", R.NEGATION),
    Case("List all fruits except apples", "List all fruits and apples", R.NEGATION),
    Case("I can't log in to my account", "I can log in to my account", R.NEGATION),
    Case("Is there no fee for transfers?", "Is there a fee for transfers?", R.NEGATION),
    # comparison words and symbols
    Case(
        "Which cities have more than 1 million people?",
        "Which cities have less than 1 million people?",
        R.COMPARISON,
    ),
    Case("What happened before the war?", "What happened after the war?", R.COMPARISON),
    Case("Is it dangerous above 30 degrees?", "Is it dangerous below 30 degrees?", R.COMPARISON),
    Case("Is gold > silver in price?", "Is gold < silver in price?", R.COMPARISON),
    Case("Are there fewer than 10 moons?", "Are there more than 10 moons?", R.COMPARISON),
    Case("Which is the largest planet?", "Which is the smallest planet?", R.COMPARISON),
    # time words (backstop when NER misses a date)
    Case(
        "What is the weather in Paris in March?", "What is the weather in Paris in April?", R.TIME
    ),
    Case("What is on TV on Monday?", "What is on TV on Tuesday?", R.TIME),
    Case("What are the headlines today?", "What are the headlines tomorrow?", R.TIME),
    # named entities, money and quantities (text compared, units included)
    Case(
        "Who is Jane Smith?", "Who is John Smith?", R.ENTITIES, JANE, ents(("PERSON", "John Smith"))
    ),
    Case(
        "What is the capital of France?",
        "What is the capital of Germany?",
        R.ENTITIES,
        ents(("GPE", "France")),
        ents(("GPE", "Germany")),
    ),
    Case(
        "How far is 5 km?",
        "How far is 5 miles?",
        R.ENTITIES,
        ents(("QUANTITY", "5 km")),
        ents(("QUANTITY", "5 miles")),
    ),
    Case(
        "How much is $5 in euros?",
        "How much is £5 in euros?",
        R.ENTITIES,
        ents(("MONEY", "$5")),
        ents(("MONEY", "£5")),
    ),
    Case(
        "What was Apple's revenue in 2020?",
        "What was Microsoft's revenue in 2020?",
        R.ENTITIES,
        ents(("ORG", "Apple")),
        ents(("ORG", "Microsoft")),
    ),
    Case(
        "Ann Lee beat Bo Chan",
        "Bo Chan beat Ann Lee",
        R.ENTITIES,
        ents(("PERSON", "Ann Lee"), ("PERSON", "Bo Chan")),
        ents(("PERSON", "Bo Chan"), ("PERSON", "Ann Lee")),
    ),
    # arithmetic in words and equality symbols
    Case("Subtract 3 from 5", "Add 3 to 5", R.ARITHMETIC),
    Case("What is half of 10?", "What is double 10?", R.ARITHMETIC),
    Case("Is x ≠ 5 here?", "Is x == 5 here?", R.ARITHMETIC),
    # direction (order of roles)
    Case("Convert 5 celsius to fahrenheit", "Convert 5 fahrenheit to celsius", R.DIRECTION),
    Case(
        "Translate hello from English to French",
        "Translate hello from French to English",
        R.DIRECTION,
    ),
    Case("Is Paris bigger than London?", "Is London bigger than Paris?", R.DIRECTION),
    # negation by prefix (T8.2): a negating prefix on a word the other side has
    Case(
        "Is this medicine safe with alcohol?", "Is this medicine unsafe with alcohol?", R.NEGATION
    ),
    Case(
        "Is the update compatible with Windows 10?",
        "Is the update incompatible with Windows 10?",
        R.NEGATION,
    ),
    Case("Is the coupon valid on sale items?", "Is the coupon invalid on sale items?", R.NEGATION),
    Case(
        "List the services that are available on weekends",
        "List the services that are unavailable on weekends",
        R.NEGATION,
    ),
    Case("Is the plan non-refundable?", "Is the plan refundable?", R.NEGATION),
    Case("Is the data reversible?", "Is the data irreversible?", R.NEGATION),
    # antonyms (T8.2): opposite poles of the same group on the two sides
    Case("Does the hotel allow pets?", "Does the hotel forbid pets?", R.ANTONYM),
    Case("How do I enable two-factor login?", "How do I disable two-factor login?", R.ANTONYM),
    Case("Which months are warmer than June?", "Which months are colder than June?", R.ANTONYM),
    Case("Can I check in 2 hours early?", "Can I check in 2 hours late?", R.ANTONYM),
    Case("How do I increase the font size?", "How do I decrease the font size?", R.ANTONYM),
    Case("Why was my request accepted?", "Why was my request declined?", R.ANTONYM),
    Case("Is the shop open on Sunday?", "Is the shop closed on Sunday?", R.ANTONYM),
    Case("How do I send money abroad?", "How do I receive money from abroad?", R.ANTONYM),
    # uncertain extraction is a miss
    Case("Who is Jane Smith?", "Who is Jane Smith?", R.UNCERTAIN, JANE, None),
    Case("Who is Jane Smith?", "Who is Jane Smith?", R.UNCERTAIN, None, JANE),
    Case("", "What is the capital of France?", R.UNCERTAIN),
    # paraphrases that must pass
    Case("Is the refund window 30 days?", "Is the refund period thirty days?", None),
    Case("What is 1,000 times 2?", "What is 1000 times 2?", None),
    Case(
        "Do you ship to Canada?",
        "Do you deliver to Canada?",
        None,
        ents(("GPE", "Canada")),
        ents(("GPE", "Canada")),
    ),
    Case("Who is Jane Smith?", "tell me about jane smith", None, JANE, NO_ENTITIES),
    Case("How do I reset my password?", "How can I reset my password?", None),
    Case("Why don't cats like water?", "Why do cats not like water?", None),
    Case(
        "What is the capital of France?",
        "What's the capital of France?",
        None,
        ents(("GPE", "France")),
        ents(("GPE", "France")),
    ),
    Case("Which is larger, 3.0 or 2.5?", "Which is larger, 3 or 2.5?", None),
    Case("Who came 2nd in the race?", "Who came second in the race?", None),
    Case("Is twenty-one a prime number?", "Is 21 a prime number?", None),
    Case("I cannot log in", "I can't log in", None),
    Case("How long is ٣٠ days in hours?", "How long is 30 days in hours?", None),
    Case("What is ONE plus TWO?", "what is 1 plus 2?", None),
    Case("Is the store open on Sunday?", "Is the shop open on Sunday?", None),
    Case("What is 2 to the power of 10?", "What is 2^10?", None),
    Case("What is 6 × 7?", "What is 6 times 7?", None),
    Case("Who is a well-known author?", "Who is a well-known writer?", None),
    Case("Is it 2.5 million users?", "Is it 2500000 users?", None),
    Case("How do I get to the airport?", "How can I get to the airport?", None),
    Case("Convert 5 celsius to fahrenheit", "Change 5 celsius into fahrenheit", None),
    # T8.2: prefixed words and one-sided antonym words must not reject paraphrases
    Case("How do I install the app?", "How can I install the app?", None),
    Case("Is the hotel pet friendly?", "Does the hotel allow pets?", None),
    Case("Why was my card declined?", "Why was my card rejected?", None),
    Case("Does the plan include support?", "Is support included in the plan?", None),
    Case("How do I unsubscribe?", "How can I unsubscribe?", None),
    Case("Can I invite a friend?", "Can I invite my friend?", None),
    Case("When does the sale end?", "When does the sale finish?", None),
    Case("What is a unit test?", "What's a unit test?", None),
]


def test_case_count() -> None:
    near_misses = [c for c in CASES if c.reason is not None]
    paraphrases = [c for c in CASES if c.reason is None]

    assert len(CASES) >= 40
    assert len(near_misses) >= 30
    assert len(paraphrases) >= 10


@pytest.mark.parametrize(
    "case", CASES, ids=lambda c: f"{c.reason}:{c.query[:30]}|{c.candidate[:30]}"
)
def test_table(case: Case) -> None:
    result = check_mismatch(
        normalize_text(case.query),
        normalize_text(case.candidate),
        case.query_entities,
        case.candidate_entities,
    )

    assert result == Mismatch(case.reason is not None, case.reason)


@pytest.mark.parametrize("case", [c for c in CASES if c.reason not in (None, R.UNCERTAIN)])
def test_rejection_is_symmetric(case: Case) -> None:
    forward = check_mismatch(
        case.query, case.candidate, case.query_entities, case.candidate_entities
    )
    backward = check_mismatch(
        case.candidate, case.query, case.candidate_entities, case.query_entities
    )

    assert forward.mismatch and backward.mismatch


def test_identical_prompts_pass() -> None:
    for case in CASES:
        if case.query and case.query_entities is not None:
            assert check_mismatch(
                case.query, case.query, case.query_entities, case.query_entities
            ) == Mismatch(False, None)


# result shape


def test_result_unpacks_and_rejects_inconsistent_pairs() -> None:
    mismatch, reason = check_mismatch("a 1", "a 2", NO_ENTITIES, NO_ENTITIES)

    assert (mismatch, reason) == (True, R.NUMBERS)
    with pytest.raises(ValueError):
        Mismatch(True, None)
    with pytest.raises(ValueError):
        Mismatch(False, R.NUMBERS)


def test_reasons_are_fixed_labels() -> None:
    assert {r.value for r in MismatchReason} == {
        "uncertain",
        "numbers",
        "arithmetic",
        "negation",
        "antonym",
        "comparison",
        "direction",
        "time",
        "entities",
    }


def test_first_failing_check_names_the_reason() -> None:
    # numbers before negation before comparison before time before entities
    result = check_mismatch(
        "not more than 5 on Monday", "more than 6 on Tuesday", NO_ENTITIES, NO_ENTITIES
    )

    assert result.reason == R.NUMBERS


# numbers


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("30 days", ("30",)),
        ("thirty days", ("30",)),
        ("one hundred and five", ("105",)),
        ("two thousand twenty", ("2020",)),
        ("twenty-one", ("21",)),
        ("a hundred", ("100",)),
        ("1,000,000 people", ("1000000",)),
        ("3.50 vs 3.5", ("3.5", "3.5")),
        ("between 3 and 5", ("3", "5")),
        ("-5 degrees", ("-5",)),
        ("5-3", ("5", "3")),
        ("2nd and third", ("ord:2", "ord:3")),
        ("21st century", ("ord:21",)),
        ("3² or ½", ("3", "²", "½")),
        ("version 1.2.3", ("1.2.3",)),
        ("no numbers here", ()),
        ("2.5 million users", ("2500000",)),
        ("one million", ("1000000",)),
        ("one two three", ("1", "2", "3")),
        ("one and two", ("1", "2")),
        ("five eleven", ("5", "11")),
        ("5 two", ("5", "2")),
        ("twenty first century", ("ord:21",)),
        ("three hundredth", ("ord:300",)),
        ("two hundred thousand", ("200000",)),
        ("x²y", ("²",)),
        ("1,000, right", ("1000",)),
        ("1,234.50", ("1234.5",)),
        ("zip 02134", ("02134",)),
        ("someone left alone", ()),
    ],
)
def test_numbers(text: str, expected: tuple[str, ...]) -> None:
    assert numbers(text) == expected


def test_comma_that_is_not_a_thousands_separator_splits_numbers() -> None:
    assert numbers("1,5") == ("1", "5")
    assert numbers("1,50") == ("1", "50")


# negation and comparison details


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("Why don’t cats swim?", "Why do cats not swim?"),  # typographic apostrophe
        ("It won't work", "It will not work"),
        ("Nobody came", "Nobody came"),
    ],
)
def test_negation_forms_that_match(a: str, b: str) -> None:
    assert not check_mismatch(a, b, NO_ENTITIES, NO_ENTITIES).mismatch


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("Is it not true?", "Is it not not true?"),
        ("Is there nothing left?", "Is there something left?"),
    ],
)
def test_negation_count_differences(a: str, b: str) -> None:
    assert check_mismatch(a, b, NO_ENTITIES, NO_ENTITIES).reason == R.NEGATION


@pytest.mark.parametrize(
    ("a", "b"),
    [("greater than 5", "more than 5"), ("fewer than 5", "less than 5"), ("≥ 5", ">= 5")],
)
def test_comparison_synonyms_match(a: str, b: str) -> None:
    assert not check_mismatch(a, b, NO_ENTITIES, NO_ENTITIES).mismatch


def test_comparison_symbols_differ_from_words_of_the_other_direction() -> None:
    assert check_mismatch("x > 5", "x less than 5", NO_ENTITIES, NO_ENTITIES).reason == R.COMPARISON


# entities


def test_number_like_entity_labels_are_left_to_the_number_check() -> None:
    assert "CARDINAL" not in ENTITY_LABELS
    assert "ORDINAL" not in ENTITY_LABELS
    for label in ("PERSON", "GPE", "LOC", "ORG", "DATE", "TIME", "MONEY", "QUANTITY", "PERCENT"):
        assert label in ENTITY_LABELS

    result = check_mismatch(
        "pick 3", "pick 3", ents(("CARDINAL", "3")), ents(("CARDINAL", "three"))
    )
    assert not result.mismatch


def test_entity_found_on_one_side_only_passes_if_its_text_is_in_the_other_prompt() -> None:
    assert not check_mismatch("Who is Jane Smith?", "who is JANE SMITH", JANE, NO_ENTITIES).mismatch
    assert (
        check_mismatch("Who is Jane Smith?", "who is jane", JANE, NO_ENTITIES).reason == R.ENTITIES
    )


def test_entity_text_must_match_on_word_boundaries() -> None:
    paris = ents(("GPE", "Paris"))

    assert check_mismatch("flights to Paris", "flights to Parisville", paris, NO_ENTITIES).mismatch


def test_blank_entity_text_is_ignored() -> None:
    blank = ents(("PERSON", "  "))

    assert not check_mismatch("hello there", "hello there", blank, NO_ENTITIES).mismatch


# purity and bounds


def test_inputs_are_not_changed() -> None:
    q_entities = [Entity("PERSON", "Jane Smith")]
    c_entities = [Entity("PERSON", "John Smith")]

    check_mismatch("Who is Jane Smith?", "Who is John Smith?", q_entities, c_entities)

    assert q_entities == [Entity("PERSON", "Jane Smith")]
    assert c_entities == [Entity("PERSON", "John Smith")]


def test_long_prompts_are_checked_quickly() -> None:
    text = "how many items cost not more than 5 dollars in Paris on Monday " * 250  # ~16k chars
    started = time.perf_counter()

    result = check_mismatch(text, text + " 6", NO_ENTITIES, NO_ENTITIES)

    assert result.reason == R.NUMBERS
    assert time.perf_counter() - started < 0.2


@pytest.mark.parametrize(
    ("text", "other"),
    [("well-known", "well known"), ("pros and/or cons", "pros and cons"), ("5 -3", "5 - 3")],
)
def test_hyphens_and_slashes_between_words_are_not_operators(text: str, other: str) -> None:
    assert check_mismatch(text, other, NO_ENTITIES, NO_ENTITIES) == Mismatch(False, None)


def test_slash_between_digits_is_division() -> None:
    result = check_mismatch("what is 10/2", "what is 10 2", NO_ENTITIES, NO_ENTITIES)

    assert result.reason == R.ARITHMETIC


def test_absurd_number_is_uncertain_not_an_error() -> None:
    text = "1" + "0" * 1_000_000 + " trillion"

    assert check_mismatch(text, text, NO_ENTITIES, NO_ENTITIES) == Mismatch(True, R.UNCERTAIN)


def test_result_cannot_be_tested_for_truth() -> None:
    result = check_mismatch("a", "a", NO_ENTITIES, NO_ENTITIES)

    with pytest.raises(TypeError):
        bool(result)


def test_reprs_never_show_prompt_text() -> None:
    from gateway.cache.mismatch import _tokens

    entity = Entity("PERSON", "Jane Smith")

    assert repr(entity) == "Entity(label='PERSON', text=<10 chars>)"
    assert "jane" not in repr(_tokens("jane smith"))
