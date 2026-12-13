"""T8.1 `eval/build_dataset.py`: the QQP sample is reproducible from the seed, cleaning and
validation reject what they should, and the committed hand-written sets are valid, big enough
and match the committed manifest (so an edit without a rebuild is caught).

The script lives outside the package, so it is loaded by path. Nothing here downloads QQP:
`load_qqp` imports `datasets` lazily and is not called.
"""

import hashlib
import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[4]
SCRIPT = ROOT / "eval" / "build_dataset.py"
DATA = ROOT / "eval" / "data"


def load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("build_dataset", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["build_dataset"] = module
    spec.loader.exec_module(module)
    return module


bd = load_script()


def rows(n: int) -> list[Any]:
    return [
        bd.Row(idx=i, a=f"question {i} a?", b=f"question {i} b?", label=i % 2) for i in range(n)
    ]


def pair(a: str = "Is it 30 days?", b: str = "Is it 60 days?", **extra: str) -> dict[str, str]:
    base = {"a": a, "b": b, "label": "different", "category": "numbers", "source": "T0.0 test"}
    return {**base, **extra}


# --- sampling -------------------------------------------------------------------------------


def test_sample_is_deterministic_for_a_seed_and_independent_of_input_order() -> None:
    data = rows(200)

    first = bd.sample(data, 30, seed=7)
    again = bd.sample(list(reversed(data)), 30, seed=7)

    assert first == again


def test_a_different_seed_gives_a_different_sample() -> None:
    data = rows(200)

    assert bd.sample(data, 30, seed=7) != bd.sample(data, 30, seed=8)


def test_sample_takes_exactly_n_per_label_sorted_by_idx() -> None:
    duplicates, non_duplicates = bd.sample(rows(200), 30, seed=7)

    assert len(duplicates) == len(non_duplicates) == 30
    assert {r.label for r in duplicates} == {1}
    assert {r.label for r in non_duplicates} == {0}
    assert [r.idx for r in duplicates] == sorted(r.idx for r in duplicates)


def test_sample_fails_when_a_label_has_too_few_rows() -> None:
    with pytest.raises(ValueError, match="label 1"):
        bd.sample(rows(10), 30, seed=7)


# --- cleaning -------------------------------------------------------------------------------


def test_clean_strips_and_drops_empty_identical_and_overlong_rows() -> None:
    long = "x" * (bd.MAX_CHARS + 1)
    raw = [
        bd.Row(1, "  Keep me?  ", "Keep this\none?", 1),
        bd.Row(2, "", "Empty a?", 0),
        bd.Row(3, "Same  text?", "Same text?", 1),
        bd.Row(4, long, "Too long?", 0),
        bd.Row(5, "Fine?", "   ", 0),
    ]

    cleaned = bd.clean(raw)

    assert cleaned == [bd.Row(1, "Keep me?", "Keep this one?", 1)]


def test_to_pairs_writes_the_shared_schema() -> None:
    out = bd.to_pairs([bd.Row(42, "A?", "B?", 1)], "same")

    assert out == [
        {"a": "A?", "b": "B?", "label": "same", "category": "qqp", "source": "qqp:train:42"}
    ]


def test_serialize_is_byte_stable_and_keeps_unicode() -> None:
    pairs = [{"b": "Ça va?", "a": "Wie geht's?", "label": "same", "category": "qqp", "source": "x"}]

    one = bd.serialize(pairs)

    assert one == bd.serialize([dict(reversed(list(pairs[0].items())))])
    assert one.endswith(b"\n")
    assert "Ça va?".encode() in one


# --- validation -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("bad", "message"),
    [
        ({k: v for k, v in pair().items() if k != "source"}, "missing"),
        (pair(label="same"), "label"),
        (pair(category="weather"), "category"),
        (pair(b="Is it 30 days?"), "identical"),
        (pair(a="   "), "empty"),
        (pair(b="Email jane.doe@example.com about 60 days?"), "PII"),
        (pair(b="Call 415-555-0134 about 60 days?"), "PII"),
        (pair(source="Is the refund window 30 days?"), "source"),
    ],
)
def test_validate_rejects_bad_rows(bad: dict[str, str], message: str) -> None:
    errors = bd.validate({"near_misses.jsonl": ([bad], "different")})

    assert any(message in e for e in errors), errors


def test_validate_rejects_duplicate_pairs_in_either_order_and_across_files() -> None:
    errors = bd.validate(
        {
            "near_misses.jsonl": (
                [pair(), pair(a="Is it 60 days?", b="Is it 30 days?")],
                "different",
            ),
            "paraphrases.jsonl": (
                [pair(label="same", category="paraphrase")],
                "same",
            ),
        }
    )

    assert sum("duplicate" in e for e in errors) == 2, errors


def test_validate_accepts_good_rows() -> None:
    assert bd.validate({"near_misses.jsonl": ([pair()], "different")}) == []


# --- the committed data ---------------------------------------------------------------------


def committed(name: str) -> list[dict[str, Any]]:
    return bd.read_jsonl(DATA / name)


def test_committed_hand_written_sets_are_valid_and_big_enough() -> None:
    near = committed("near_misses.jsonl")
    para = committed("paraphrases.jsonl")

    errors = bd.validate(
        {"near_misses.jsonl": (near, "different"), "paraphrases.jsonl": (para, "same")}
    )

    assert errors == []
    assert len(near) >= 140
    assert len(para) >= 45
    assert {p["category"] for p in near} == bd.NEAR_MISS_CATEGORIES


def test_manifest_matches_the_committed_hand_written_files() -> None:
    manifest = json.loads((DATA / "manifest.json").read_text())

    assert manifest["seed"] == bd.SEED
    assert manifest["qqp"]["revision"] == bd.QQP_REVISION
    for name in bd.HANDWRITTEN:
        entry = manifest["files"][name]
        content = (DATA / name).read_bytes()
        assert entry["sha256"] == hashlib.sha256(content).hexdigest(), (
            f"rebuild after editing {name}"
        )
        assert entry["rows"] == len(committed(name))
    for name in bd.QQP_FILES:
        assert manifest["files"][name]["rows"] == bd.N_PER_LABEL
