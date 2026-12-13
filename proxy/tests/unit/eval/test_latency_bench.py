"""T8.4 `eval/latency_bench.py`: the pure parts (no gateway, no network): the request plan built
from paraphrase pairs, percentiles per cache status, the AT-7 verdict, Retry-After parsing and
the note make_report prints under the latency table."""

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[4]
EVAL = ROOT / "eval"


def load_script() -> ModuleType:
    sys.path.insert(0, str(EVAL))
    spec = importlib.util.spec_from_file_location("latency_bench", EVAL / "latency_bench.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["latency_bench"] = module
    spec.loader.exec_module(module)
    return module


lb = load_script()
PAIRS = [{"a": f"question {i}", "b": f"paraphrase {i}"} for i in range(3)]


def test_plan_asks_a_then_b_then_a_again_per_pair() -> None:
    plan = lb.build_plan(PAIRS, 9)

    assert [p.text for p in plan[:3]] == ["question 0", "paraphrase 0", "question 0"]
    assert [p.expect for p in plan[:3]] == ["MISS", "HIT-L2", "HIT-L1"]
    assert len(plan) == 9


def test_plan_fills_with_exact_repeats_and_truncates() -> None:
    longer = lb.build_plan(PAIRS, 13)
    shorter = lb.build_plan(PAIRS, 4)

    assert [p.text for p in longer[9:]] == [
        "question 0",
        "question 1",
        "question 2",
        "question 0",
    ]
    assert all(p.expect == "HIT-L1" for p in longer[9:])
    assert len(shorter) == 4


def test_plan_rejects_bad_sizes() -> None:
    with pytest.raises(ValueError):
        lb.build_plan(PAIRS, 0)
    with pytest.raises(ValueError):
        lb.build_plan([], 10)


def test_summarize_orders_statuses_and_takes_percentiles() -> None:
    results = [("MISS", float(ms)) for ms in range(1000, 2001, 10)] + [
        ("HIT-L1", 5.0),
        ("HIT-L1", 7.0),
        ("HIT-L2", 50.0),
        ("INELIGIBLE", 900.0),
    ]

    summary = lb.summarize(results)

    assert list(summary) == ["HIT-L1", "HIT-L2", "MISS", "INELIGIBLE"]
    assert summary["MISS"] == {"n": 101, "p50_ms": 1500.0, "p95_ms": 1950.0}
    assert summary["HIT-L1"]["n"] == 2
    assert summary["HIT-L2"] == {"n": 1, "p50_ms": 50.0, "p95_ms": 50.0}


def test_at7_passes_at_ten_times_and_fails_below() -> None:
    fast = {
        "HIT-L2": {"n": 5, "p50_ms": 40.0, "p95_ms": 100.0},
        "MISS": {"n": 5, "p50_ms": 1, "p95_ms": 1000.0},
    }
    slow = {
        "HIT-L2": {"n": 5, "p50_ms": 40.0, "p95_ms": 101.0},
        "MISS": {"n": 5, "p50_ms": 1, "p95_ms": 1000.0},
    }

    assert lb.at7(fast) == {"ratio": 10.0, "passed": True}
    assert lb.at7(slow)["passed"] is False


def test_at7_is_not_decided_without_both_statuses() -> None:
    assert lb.at7({"MISS": {"n": 1, "p50_ms": 1.0, "p95_ms": 1.0}}) == {
        "ratio": None,
        "passed": None,
    }


@pytest.mark.parametrize(
    ("value", "expected"),
    [("3", 3.0), ("0", 0.0), (None, 1.0), ("soon", 1.0), ("-2", 1.0), ("999", 60.0)],
)
def test_retry_after_is_bounded(value: str | None, expected: float) -> None:
    assert lb.retry_after(value) == expected


def test_system_prompt_scopes_each_run() -> None:
    assert lb.system_prompt("run-a") != lb.system_prompt("run-b")
    assert "run-a" in lb.system_prompt("run-a")


def test_note_states_hardware_models_and_the_at7_verdict() -> None:
    by_status = {
        "HIT-L1": {"n": 80, "p50_ms": 6.0, "p95_ms": 9.0},
        "HIT-L2": {"n": 40, "p50_ms": 60.0, "p95_ms": 90.0},
        "MISS": {"n": 80, "p50_ms": 4000.0, "p95_ms": 6000.0},
    }
    setup = {
        "cpu": "Test CPU",
        "memory_gib": 15.6,
        "platform": "Linux",
        "ollama_version": "0.40.17",
        "primary_model": "gemma2:2b",
        "threshold": 0.9,
    }

    text = lb.note(by_status, lb.at7(by_status), setup, requests=200, sheds=1, errors=0)

    assert "Test CPU" in text and "gemma2:2b" in text and "0.40.17" in text
    assert "AT-7 passes" in text and "66.7x" in text
    assert "200 requests" in text


@pytest.mark.parametrize(
    ("x_cache", "model_used", "expected"),
    [
        ("MISS", "gemma2:2b", "MISS"),
        ("MISS", "qwen2.5:0.5b", "MISS-FALLBACK"),
        ("HIT-L1", "gemma2:2b", "HIT-L1"),
        ("HIT-L2", None, "HIT-L2"),
        (None, None, "none"),
    ],
)
def test_classify_separates_fallback_answers(
    x_cache: str | None, model_used: str | None, expected: str
) -> None:
    assert lb.classify(x_cache, model_used, "gemma2:2b") == expected


def test_summarize_puts_fallback_after_miss() -> None:
    summary = lb.summarize([("MISS-FALLBACK", 900.0), ("MISS", 3000.0), ("HIT-L1", 5.0)])

    assert list(summary) == ["HIT-L1", "MISS", "MISS-FALLBACK"]
