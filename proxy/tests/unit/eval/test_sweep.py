"""T8.2 `eval/sweep.py`: the acceptance rule is the production L2 decision (threshold, then
guard, then the verifier only inside the band), rates count the right groups, and the chosen
threshold follows docs/evaluation.md section 3. Pure functions only: no Ollama, no spaCy.
"""

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[4]
EVAL = ROOT / "eval"


def load_script() -> ModuleType:
    sys.path.insert(0, str(EVAL))  # sweep.py imports build_dataset as a sibling script
    spec = importlib.util.spec_from_file_location("sweep", EVAL / "sweep.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["sweep"] = module
    spec.loader.exec_module(module)
    return module


sw = load_script()


def s(
    score: float,
    group: str = "near_miss",
    guard: str | None = None,
    verdict: str | None = None,
) -> object:
    label = "same" if group in {"qqp_dup", "paraphrase"} else "different"
    return sw.Scored(
        id="x", group=group, label=label, category="c", score=score, guard=guard, verdict=verdict
    )


# --- acceptance -----------------------------------------------------------------------------


def test_threshold_is_inclusive_like_qdrant_score_threshold() -> None:
    assert sw.accepted(s(0.90), 0.90, guard=False)
    assert not sw.accepted(s(0.899999), 0.90, guard=False)


def test_guard_rejects_only_when_on() -> None:
    pair = s(0.95, guard="numbers")

    assert sw.accepted(pair, 0.90, guard=False)
    assert not sw.accepted(pair, 0.90, guard=True)


def test_verifier_decides_only_inside_the_band() -> None:
    borderline_no = s(0.92, verdict="different")
    borderline_yes = s(0.92, verdict="same")
    above_band = s(0.96, verdict=None)

    assert not sw.accepted(borderline_no, 0.90, guard=True, band=0.05)
    assert sw.accepted(borderline_yes, 0.90, guard=True, band=0.05)
    assert sw.accepted(above_band, 0.90, guard=True, band=0.05)


@pytest.mark.parametrize("verdict", [None, "timeout", "error", "unparsable", "too_long"])
def test_anything_but_a_yes_from_the_verifier_is_a_miss(verdict: str | None) -> None:
    assert not sw.accepted(s(0.91, verdict=verdict), 0.90, guard=True, band=0.05)


def test_the_guard_runs_before_the_verifier() -> None:
    pair = s(0.91, guard="negation", verdict="same")

    assert not sw.accepted(pair, 0.90, guard=True, band=0.05)
    assert not sw.needs_verdict(pair, 0.90, 0.05)


# --- rates ----------------------------------------------------------------------------------


def test_rates_split_hits_and_wrong_hits_by_group() -> None:
    scored = [
        s(0.95, "qqp_dup"),
        s(0.85, "qqp_dup"),
        s(0.95, "paraphrase"),
        s(0.95, "qqp_non"),
        s(0.70, "qqp_non"),
        s(0.95, "near_miss", guard="numbers"),
        s(0.95, "near_miss"),
        s(0.50, "near_miss"),
    ]

    off = sw.rates(scored, 0.90, guard=False)
    on = sw.rates(scored, 0.90, guard=True)

    assert (off["qqp_dup_accepted"], off["qqp_dup_total"], off["qqp_dup_rate"]) == (1, 2, 0.5)
    assert off["paraphrase_rate"] == 1.0
    assert off["qqp_non_rate"] == 0.5
    assert off["near_miss_accepted"] == 2
    assert on["near_miss_accepted"] == 1
    assert off["wrong_share"] == round(3 / 8, 4)  # 1 QQP + 2 near-miss wrong, of 8 requests
    assert on["wrong_share"] == round(2 / 8, 4)


def test_sweep_covers_every_threshold_with_guard_off_and_on() -> None:
    rows = sw.sweep([s(0.9, "qqp_dup")])

    assert len(rows) == 2 * 19
    assert [r["threshold"] for r in rows[:19]] == list(sw.THRESHOLDS)
    assert sw.THRESHOLDS[0] == 0.80 and sw.THRESHOLDS[-1] == 0.98


# --- choice ---------------------------------------------------------------------------------


def row(t: float, dup: float, near: float, guard: bool = True, band: float = 0.0) -> dict:
    return {
        "threshold": t,
        "guard": guard,
        "verify_band": band,
        "qqp_dup_rate": dup,
        "near_miss_rate": near,
    }


def test_choose_takes_the_highest_hit_rate_within_the_near_miss_limit_with_guard_on() -> None:
    rows = [
        row(0.80, 0.90, 0.05),  # too many wrong hits
        row(0.84, 0.80, 0.02),  # at the limit: allowed
        row(0.88, 0.70, 0.00),
        row(0.80, 0.95, 0.00, guard=False),  # guard off never chosen
        row(0.80, 0.99, 0.00, band=0.05),  # verifier rows never chosen here
    ]

    assert sw.choose(rows)["threshold"] == 0.84


def test_choose_prefers_the_higher_threshold_on_a_tie() -> None:
    assert sw.choose([row(0.85, 0.7, 0.0), row(0.87, 0.7, 0.0)])["threshold"] == 0.87


def test_choose_returns_none_when_nothing_meets_the_limit() -> None:
    assert sw.choose([row(0.98, 0.1, 0.03)]) is None


def test_verifier_configs_and_window_span_below_the_chosen_threshold() -> None:
    configs = sw.verifier_configs(0.90)
    low, high = sw.verdict_window(0.90)

    assert {t for t, _ in configs} == {0.85, 0.86, 0.87, 0.88, 0.89, 0.90}
    assert {b for _, b in configs} == set(sw.VERIFY_BANDS)
    assert low <= 0.85 and high == pytest.approx(1.00)


def test_cosine_and_percentile() -> None:
    assert sw.cosine([1, 0], [0, 1]) == 0.0
    assert sw.cosine([1, 1], [2, 2]) == pytest.approx(1.0)
    assert sw.percentile([1, 2, 3, 4, 5], 0.5) == 3
