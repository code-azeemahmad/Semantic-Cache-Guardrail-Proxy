"""T8.3 `eval/make_report.py`: report sections from sweep rows. Pure parts only (no matplotlib,
which is in the eval group): row lookup, tables, the choice section's margin, the latency
placeholder, and that the failures section quotes hand-written pairs and gives QQP rows only as
a count (it never reads the QQP files)."""

import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

ROOT = Path(__file__).resolve().parents[4]
EVAL = ROOT / "eval"


def load_script() -> ModuleType:
    sys.path.insert(0, str(EVAL))
    spec = importlib.util.spec_from_file_location("make_report", EVAL / "make_report.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["make_report"] = module
    spec.loader.exec_module(module)
    return module


mr = load_script()


def row(
    t: float, near: float, dup: float = 0.5, guard: bool = True, band: float = 0.0
) -> dict[str, Any]:
    out: dict[str, Any] = {"threshold": t, "guard": guard, "verify_band": band, "wrong_share": 0.01}
    for group, rate in (
        ("qqp_dup", dup),
        ("paraphrase", 0.7),
        ("qqp_non", 0.1),
        ("near_miss", near),
    ):
        total = 100
        out |= {f"{group}_rate": rate, f"{group}_accepted": rate * total, f"{group}_total": total}
    return out


def test_pick_matches_threshold_guard_and_band() -> None:
    rows = [row(0.88, 0.01), row(0.88, 0.05, guard=False), row(0.88, 0.0, band=0.05)]

    assert mr.pick(rows, 0.88, True)["near_miss_rate"] == 0.01
    assert mr.pick(rows, 0.88, False)["near_miss_rate"] == 0.05
    assert mr.pick(rows, 0.88, True, 0.05)["near_miss_rate"] == 0.0


def test_table_renders_markdown() -> None:
    assert mr.table(("A", "B"), [["1", "2"]]) == "| A | B |\n|---|---|\n| 1 | 2 |"


def test_choice_section_states_the_margin_below_and_the_default() -> None:
    rows = [row(0.87, 0.022), row(0.88, 0.017, dup=0.455), row(0.90, 0.011, dup=0.398)]

    text = mr.section_choice(rows, 0.88)

    assert "**Result: 0.88**" in text
    assert "(0.87) the near-miss rate is 2.2%" in text
    assert "0.90 gives 1.1% near-miss" in text


def test_latency_section_is_a_placeholder_until_t8_4(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setattr(mr, "REPORT", tmp_path)

    assert "Not measured yet" in mr.section_latency()


def test_failures_quote_only_hand_written_pairs() -> None:
    pairs = [
        {"id": "near_misses.jsonl:1", "group": "near_miss", "category": "numbers", "score": "0.99",
         "guard": "", "verdict": "", "source": "T5.3 unit table"},
        {"id": "qqp_non_duplicates.jsonl:7", "group": "qqp_non", "category": "qqp", "score": "0.99",
         "guard": "", "verdict": "", "source": "qqp:train:123"},
    ]  # fmt: skip

    text = mr.section_failures(pairs, 0.88)

    assert "Is the refund window 30 days?" in text  # near_misses.jsonl line 1
    assert "QQP non-duplicates served at 0.88: 1" in text
    assert "qqp_non_duplicates.jsonl:7" not in text
