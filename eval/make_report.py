"""Build the evaluation report (T8.3, docs/evaluation.md section 5) from the sweep's outputs.

    uv run --project proxy --group eval python eval/make_report.py

Reads eval/report/{sweep.csv, pairs.csv, summary.json} (eval/sweep.py), latency.json when
eval/latency_bench.py has run (T8.4), eval/data/manifest.json and the hand-written pairs.
Writes eval/report/report.md and eval/report/sweep.svg. Both are deterministic (no dates; a
fixed SVG hash salt), so an unchanged sweep gives an unchanged report. QQP rows appear only
as counts and row ids, never as text (Quora's terms; the sample is not committed).
"""

import csv
import json
import sys
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Final

from build_dataset import DATA, MANIFEST, read_jsonl

REPORT: Final = Path(__file__).resolve().parent / "report"
NEAR_MISS_LIMIT: Final = 0.02
DEFAULT_THRESHOLD: Final = (
    0.90  # the adopted default (ADR-007) the report compares with
)
# Chart colors: categorical slots 1-4 of the dataviz reference palette (validated, light);
# text inks; the gray reference line. Lines also differ by marker and dash (CVD relief).
SURFACE, INK, INK_2, GRID = "#ffffff", "#191919", "#666666", "#e6e6e6"
SERIES: Final = ("#257de0", "#f47230", "#00b894", "#f2a600")
RATES: Final = (  # (column, label, marker, dash) for the right-hand panel
    ("qqp_dup_rate", "QQP duplicates hit", "o", "-"),
    ("paraphrase_rate", "Paraphrases hit", "s", "-"),
    ("qqp_non_rate", "QQP non-duplicates wrongly hit", "^", "--"),
    ("near_miss_rate", "Near-misses wrongly hit", "D", "--"),
)
HANDWRITTEN: Final = ("near_misses.jsonl", "paraphrases.jsonl")


def read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(newline="") as f:
        return list(csv.DictReader(f))


def sweep_rows() -> list[dict[str, Any]]:
    rows = []
    for raw in read_csv(REPORT / "sweep.csv"):
        row: dict[str, Any] = {
            k: (raw[k] == "True" if k == "guard" else float(raw[k])) for k in raw
        }
        rows.append(row)
    return rows


def pick(
    rows: Sequence[dict[str, Any]], threshold: float, guard: bool, band: float = 0.0
) -> dict[str, Any]:
    return next(
        r for r in rows
        if r["guard"] == guard and abs(r["threshold"] - threshold) < 1e-9
        and abs(r["verify_band"] - band) < 1e-9
    )  # fmt: skip


def pct(value: float, digits: int = 1) -> str:
    return f"{100 * value:.{digits}f}%"


def frac(row: dict[str, Any], group: str) -> str:
    return f"{int(row[f'{group}_accepted'])}/{int(row[f'{group}_total'])}"


# --- chart ----------------------------------------------------------------------------------


def chart(rows: Sequence[dict[str, Any]], chosen: float, path: Path) -> None:
    import matplotlib

    matplotlib.use("svg")
    import matplotlib.pyplot as plt

    matplotlib.rcParams.update(
        {"svg.hashsalt": "eval-report", "svg.fonttype": "none", "font.size": 9,
         "text.color": INK, "axes.labelcolor": INK_2, "xtick.color": INK_2,
         "ytick.color": INK_2, "axes.edgecolor": GRID, "lines.linewidth": 2}
    )  # fmt: skip
    base = [r for r in rows if not r["verify_band"]]
    fig, (left, right) = plt.subplots(1, 2, figsize=(10, 4.8), facecolor=SURFACE)
    for ax in (left, right):
        ax.set_facecolor(SURFACE)
        ax.grid(color=GRID, linewidth=0.8)
        ax.set_axisbelow(True)
        for side in ("top", "right"):
            ax.spines[side].set_visible(False)

    left.axvline(100 * NEAR_MISS_LIMIT, color=INK_2, linewidth=1, linestyle=":")
    left.text(100 * NEAR_MISS_LIMIT * 1.08, 93, "2% limit", color=INK_2, fontsize=8)
    for guard, color, marker, name in (
        (False, SERIES[0], "o", "Guard off"),
        (True, SERIES[1], "s", "Guard on"),
    ):
        series = sorted(
            (r for r in base if r["guard"] == guard), key=lambda r: r["threshold"]
        )
        xs = [100 * r["near_miss_rate"] for r in series]
        ys = [100 * r["qqp_dup_rate"] for r in series]
        left.plot(xs, ys, color=color, marker=marker, markersize=4, label=name)
        for r, x, y in zip(series, xs, ys, strict=True):
            if round(r["threshold"], 2) in (0.80, 0.90, 0.98):
                left.annotate(f"{r['threshold']:.2f}", (x, y), textcoords="offset points",
                              xytext=(5, -3), fontsize=7, color=INK_2)  # fmt: skip
        left.annotate(name, (xs[0], ys[0]), textcoords="offset points", xytext=(6, 4),
                      fontsize=8, color=INK)  # fmt: skip
    best = pick(rows, chosen, True)
    left.plot([100 * best["near_miss_rate"]], [100 * best["qqp_dup_rate"]], marker="o",
              markersize=11, markerfacecolor="none", markeredgecolor=INK, markeredgewidth=1.5)  # fmt: skip
    left.annotate(f"rule pick {chosen:.2f}", (100 * best["near_miss_rate"], 100 * best["qqp_dup_rate"]),
                  textcoords="offset points", xytext=(-68, 6), fontsize=8, color=INK)  # fmt: skip
    # symlog: linear up to 1%, logarithmic above, so the guard-on curve (0-4%) is readable
    # beside guard off (up to 93%); 0% stays plottable.
    left.set_xscale("symlog", linthresh=1, linscale=0.6)
    ticks = [0, 1, 2, 5, 10, 20, 50, 100]
    left.set_xticks(ticks, [str(t) for t in ticks])
    left.set_xlim(-0.1, 110)
    left.set_ylim(0, 100)
    left.set_xlabel("Near-misses wrongly served (%, log scale above 1%)")
    left.set_ylabel("QQP duplicates served from cache (%)")
    left.set_title(
        "Hit rate vs near-miss wrong hits, 0.80–0.98",
        fontsize=10,
        loc="left",
        color=INK,
    )
    left.legend(
        frameon=False,
        fontsize=8,
        loc="upper center",
        bbox_to_anchor=(0.5, -0.16),
        ncol=2,
    )

    on = sorted((r for r in base if r["guard"]), key=lambda r: r["threshold"])
    ts = [r["threshold"] for r in on]
    for (column, label, marker, dash), color in zip(RATES, SERIES, strict=True):
        ys = [100 * r[column] for r in on]
        right.plot(
            ts,
            ys,
            color=color,
            marker=marker,
            markersize=4,
            linestyle=dash,
            label=label,
        )
    right.axvline(chosen, color=INK_2, linewidth=1, linestyle=":")
    right.text(chosen + 0.002, 95, f"rule pick {chosen:.2f}", color=INK_2, fontsize=8)
    right.set_ylim(0, 100)
    right.set_xlabel("Similarity threshold (guard on)")
    right.set_ylabel("Share of pairs (%)")
    right.set_title("Rates by threshold, guard on", fontsize=10, loc="left", color=INK)
    right.legend(
        frameon=False,
        fontsize=8,
        loc="upper center",
        bbox_to_anchor=(0.5, -0.16),
        ncol=2,
    )
    fig.tight_layout()
    fig.savefig(path, format="svg", metadata={"Date": None}, facecolor=SURFACE)
    plt.close(fig)


# --- report sections ------------------------------------------------------------------------


def table(header: Sequence[str], body: Sequence[Sequence[str]]) -> str:
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    lines += ["| " + " | ".join(row) + " |" for row in body]
    return "\n".join(lines)


def rate_row(r: dict[str, Any], label: str) -> list[str]:
    return [
        label,
        f"{pct(r['qqp_dup_rate'])} ({frac(r, 'qqp_dup')})",
        f"{pct(r['paraphrase_rate'])} ({frac(r, 'paraphrase')})",
        f"{pct(r['qqp_non_rate'])} ({frac(r, 'qqp_non')})",
        f"{pct(r['near_miss_rate'])} ({frac(r, 'near_miss')})",
        pct(r["wrong_share"]),
    ]


RATE_HEADER: Final = (
    "Setting", "QQP duplicates hit", "Paraphrases hit", "QQP non-duplicates wrong",
    "Near-misses wrong", "Wrong hits / eligible",
)  # fmt: skip


def section_setup(summary: dict[str, Any], manifest: dict[str, Any]) -> str:
    s, q = summary["setup"], manifest["qqp"]
    body = [
        [
            "Embedding model",
            f"`{s['embed_model']}` ({s['embed_dim']} dims, `search_query: ` prefix)",
        ],
        ["Mismatch guard NER", f"`{s['spacy_model']}`"],
        ["Verifier model", f"`{s['verifier_model']}` (1.5 s deadline)"],
        ["Ollama", s["ollama_version"]],
        ["Hardware", f"{s['cpu']}, {s['memory_gib']} GiB visible to WSL2, CPU only"],
        ["Platform", s["platform"]],
        ["Seed", str(s["seed"])],
        [
            "QQP source",
            f"`{q['dataset']}` / `{q['config']}` / `{q['split']}` at `{q['revision'][:12]}`",
        ],
        ["Dataset manifest sha256", f"`{s['manifest_sha256'][:16]}…`"],
        [
            "Embedding drift (20 texts re-embedded)",
            f"{summary['embedding_drift_max']:.1e}",
        ],
    ]
    return "## 1. Setup\n\n" + table(("Item", "Value"), body)


def section_dataset(manifest: dict[str, Any], pairs: Sequence[dict[str, str]]) -> str:
    files = manifest["files"]
    sources = Counter(
        (p["group"], p["source"]) for p in pairs if not p["source"].startswith("qqp:")
    )
    body = [
        [
            name,
            str(entry["rows"]),
            ", ".join(f"{k} {v}" for k, v in entry["categories"].items()),
        ]
        for name, entry in sorted(files.items())
    ]
    by_source = [
        [group, source, str(n)] for (group, source), n in sorted(sources.items())
    ]
    return (
        "## 2. Dataset\n\n"
        "Each pair is one eligible request: `a` is the cached prompt, `b` the incoming query. "
        'QQP "duplicate" means the same intent, not always the same answer, so QQP is a '
        "sanity check; the hand-written near-misses are the decisive test.\n\n"
        + table(("File", "Pairs", "Categories"), body)
        + "\n\nHand-written pairs by origin. `T8.2 held-out` pairs were committed before the "
        "guard learned prefix negation and antonyms, and the guard was not tuned to them.\n\n"
        + table(("Group", "Source", "Pairs"), by_source)
    )


def section_sweep(rows: Sequence[dict[str, Any]], chosen: float) -> str:
    near = sorted(
        {round(chosen + d, 2) for d in (-0.03, -0.02, -0.01, 0, 0.01, 0.02, 0.03)}
        | {DEFAULT_THRESHOLD}
    )
    body = [
        rate_row(
            pick(rows, t, True),
            f"{t:.2f}" + (" (rule pick)" if abs(t - chosen) < 1e-9 else ""),
        )
        for t in near
        if 0.80 <= t <= 0.98
    ]
    return (
        "## 3. Sweep\n\n![Hit rate vs near-miss wrong hits, and rates by threshold](sweep.svg)\n\n"
        "Left: each point is a threshold (0.80 to 0.98); up and to the left is better. The x "
        "axis is linear to 1% and logarithmic above, so both curves fit. "
        "Right: the four rates with the guard on. Full numbers: [sweep.csv](sweep.csv).\n\n"
        "### Around the rule's pick (guard on)\n\n" + table(RATE_HEADER, body)
    )


def section_guard(
    rows: Sequence[dict[str, Any]], chosen: float, pairs: Sequence[dict[str, str]]
) -> str:
    body = []
    for t in sorted({chosen, DEFAULT_THRESHOLD}):
        body.append(rate_row(pick(rows, t, False), f"{t:.2f}, guard off"))
        body.append(rate_row(pick(rows, t, True), f"{t:.2f}, guard on"))
    reasons = Counter(
        p["guard"] for p in pairs if p["group"] == "qqp_dup" and p["guard"]
    )
    near = Counter(
        p["category"] for p in pairs if p["group"] == "near_miss" and not p["guard"]
    )
    totals = Counter(p["category"] for p in pairs if p["group"] == "near_miss")
    missed = ", ".join(f"{c} {near[c]}/{totals[c]}" for c in sorted(totals))
    cost = ", ".join(f"{r} {n}" for r, n in reasons.most_common())
    return (
        "## 4. Mismatch guard on vs off\n\n"
        + table(RATE_HEADER, body)
        + f"\n\nNear-misses the guard lets through at any score, by category: {missed}. "
        f"QQP duplicates it rejects ({sum(reasons.values())}/1,000), by reason: {cost}. Part of "
        "that cost is correct: QQP pairs often differ in a number or a name and still count as "
        "duplicates."
    )


def section_verifier(
    rows: Sequence[dict[str, Any]],
    chosen: float,
    summary: dict[str, Any],
    pairs: Sequence[dict[str, str]],
) -> str:
    configs = [r for r in rows if r["verify_band"]]
    allowed = [r for r in configs if r["near_miss_rate"] <= NEAR_MISS_LIMIT]
    best = (
        max(allowed, key=lambda r: (r["qqp_dup_rate"], r["threshold"]))
        if allowed
        else None
    )
    base = pick(rows, chosen, True)
    verdicts = Counter(p["verdict"] for p in pairs if p["verdict"])
    lat = summary["verifier_latency_ms"]
    body = [rate_row(base, f"{chosen:.2f}, no verifier")]
    if best is not None:
        body.append(
            rate_row(
                best,
                f"{best['threshold']:.2f} + band {best['verify_band']:.2f} (best within 2%)",
            )
        )
    lines = [
        "## 5. Verifier",
        "",
        (
            f"Configurations: guard on, thresholds from {chosen - 0.05:.2f} to {chosen:.2f}, bands "
            "0.02 / 0.05 / 0.10. A pair in `[threshold, threshold + band)` that passed the guard is "
            "served only if the verifier answers YES."
        ),
        "",
        table(RATE_HEADER, body),
        "",
        f"Calls: {summary['verifier_calls']} pairs in the window; verdicts "
        + ", ".join(f"{k} {v}" for k, v in verdicts.most_common())
        + f". Latency per call: p50 {lat['p50']} ms, p95 {lat['p95']} ms (qwen2.5:0.5b on CPU, "
        "nomic-embed-text loaded).",
        "",
    ]
    if best is None or best["qqp_dup_rate"] <= base["qqp_dup_rate"]:
        lines.append(
            "**Result: the verifier does not earn its latency here.** No configuration within the "
            f"2% near-miss limit serves more QQP duplicates than {chosen:.2f} without it, and each "
            "borderline request would wait for a model call. Keep `verify_band = 0`."
        )
    else:
        gain = best["qqp_dup_rate"] - base["qqp_dup_rate"]
        lines.append(
            f"**Result:** the best verifier configuration adds {pct(gain)} QQP-duplicate hits, at "
            f"one verifier call per borderline request ({int(best['verify_calls'])} of the "
            f"{int(sum(best[f'{g}_total'] for g in ('qqp_dup', 'paraphrase', 'qqp_non', 'near_miss')))} pairs)."
        )
    return "\n".join(lines)


def section_latency() -> str:
    path = REPORT / "latency.json"
    if not path.exists():
        return "## 6. Latency\n\nNot measured yet: `eval/latency_bench.py` (T8.4) writes `latency.json`, and this section is rebuilt from it."
    data = json.loads(path.read_text())
    body = [
        [status, str(v["n"]), f"{v['p50_ms']:.0f}", f"{v['p95_ms']:.0f}"]
        for status, v in data["by_status"].items()
    ]
    return (
        "## 6. Latency\n\n"
        + table(("Cache status", "Requests", "p50 ms", "p95 ms"), body)
        + "\n\n"
        + data.get("note", "")
    )


def section_choice(rows: Sequence[dict[str, Any]], chosen: float) -> str:
    best = pick(rows, chosen, True)
    lower = [
        r
        for r in rows
        if r["guard"] and not r["verify_band"] and r["threshold"] < chosen - 1e-9
    ]
    below = max(lower, key=lambda r: r["threshold"]) if lower else None
    default = pick(rows, DEFAULT_THRESHOLD, True)
    lines = [
        f"## 7. Threshold: rule pick {chosen:.2f}, adopted {DEFAULT_THRESHOLD:.2f}",
        "",
        (
            "Rule (evaluation.md §3): the highest QQP-duplicate hit rate whose near-miss wrong-hit "
            f"rate is at most 2% with the guard on. **Result: {chosen:.2f}**: QQP duplicates "
            f"{pct(best['qqp_dup_rate'])}, paraphrases {pct(best['paraphrase_rate'])}, near-misses "
            f"wrong {pct(best['near_miss_rate'])} ({frac(best, 'near_miss')}), wrong hits "
            f"{pct(best['wrong_share'])} of eligible requests."
        ),
        "",
    ]
    if below is not None:
        lines.append(
            f"Margin: one step lower ({below['threshold']:.2f}) the near-miss rate is "
            f"{pct(below['near_miss_rate'])}, over the limit. The current default "
            f"{DEFAULT_THRESHOLD:.2f} gives {pct(default['near_miss_rate'])} near-miss wrong hits "
            f"and {pct(default['qqp_dup_rate'])} QQP-duplicate hits."
        )
    lines += [
        "",
        (
            f"**Adopted default: {DEFAULT_THRESHOLD:.2f}** (owner decision, ADR-007): it keeps a "
            "margin below the 2% limit. A tenant can lower its own threshold."
        ),
    ]
    return "\n".join(lines)


def section_failures(pairs: Sequence[dict[str, str]], chosen: float) -> str:
    texts = {
        f"{name}:{n}": row
        for name in HANDWRITTEN
        for n, row in enumerate(read_jsonl(DATA / name), start=1)
    }

    def served(p: dict[str, str]) -> bool:
        return float(p["score"]) >= chosen and not p["guard"]

    leaks = sorted(
        (p for p in pairs if p["group"] == "near_miss" and served(p)),
        key=lambda p: -float(p["score"]),
    )
    blocked = sorted(
        (
            p
            for p in pairs
            if p["group"] == "paraphrase" and float(p["score"]) >= chosen and p["guard"]
        ),
        key=lambda p: -float(p["score"]),
    )
    low = sorted(
        (p for p in pairs if p["group"] == "paraphrase" and float(p["score"]) < chosen),
        key=lambda p: float(p["score"]),
    )[:5]

    def rows(items: Sequence[dict[str, str]], extra: str) -> list[list[str]]:
        return [
            [f"{float(p['score']):.3f}", p[extra] or p["category"], p["source"],
             f"{texts[p['id']]['a']} / {texts[p['id']]['b']}"]
            for p in items
        ]  # fmt: skip

    qqp_wrong = sum(1 for p in pairs if p["group"] == "qqp_non" and served(p))
    return (
        f"## 8. Known failures at the rule pick ({chosen:.2f})\n\n"
        "Near-misses served the cached answer (wrong hits):\n\n"
        + table(
            ("Score", "Category", "Source", "Cached / query"), rows(leaks, "category")
        )
        + "\n\nParaphrases above the threshold that the guard rejects (lost hits):\n\n"
        + table(
            ("Score", "Guard reason", "Source", "Cached / query"),
            rows(blocked, "guard"),
        )
        + "\n\nThe five lowest-scoring paraphrases (below the threshold, so never served):\n\n"
        + table(
            ("Score", "Category", "Source", "Cached / query"), rows(low, "category")
        )
        + f"\n\nQQP non-duplicates served at {chosen:.2f}: {qqp_wrong}. Their ids are in "
        "[pairs.csv](pairs.csv) (`qqp:train:<idx>`); the text is not reproduced here."
    )


def section_reproduce() -> str:
    return (
        "## 9. Reproduce\n\n"
        "```bash\n"
        "make eval        # builds the dataset if the QQP sample is missing, then the sweep\n"
        "uv run --project proxy --group eval python eval/build_dataset.py --check  # same seed, same files\n"
        "uv run --project proxy --group eval python eval/make_report.py           # this report and sweep.svg\n"
        "```\n\n"
        "Needs Ollama with `EMBED_MODEL` and `VERIFIER_MODEL`; no stores. Vectors and verdicts are "
        "cached in `eval/data/cache/` (git-ignored); `eval/sweep.py --no-cache` recomputes them "
        "(about 5 minutes of embeddings and 3 of verifier calls on the machine above)."
    )


def main() -> int:
    summary = json.loads((REPORT / "summary.json").read_text())
    if summary["chosen"] is None:
        print(
            "no threshold meets the near-miss limit: nothing to report", file=sys.stderr
        )
        return 1
    manifest = json.loads(MANIFEST.read_text())
    rows = sweep_rows()
    pairs = read_csv(REPORT / "pairs.csv")
    chosen = float(summary["chosen"]["threshold"])
    chart(rows, chosen, REPORT / "sweep.svg")
    sections = [
        (
            "# Semantic-cache evaluation\n\nGenerated by `eval/make_report.py` from `eval/sweep.py` "
            "output; do not edit by hand. Spec: [docs/evaluation.md](../../docs/evaluation.md)."
        ),
        section_setup(summary, manifest),
        section_dataset(manifest, pairs),
        section_sweep(rows, chosen),
        section_guard(rows, chosen, pairs),
        section_verifier(rows, chosen, summary, pairs),
        section_latency(),
        section_choice(rows, chosen),
        section_failures(pairs, chosen),
        section_reproduce(),
    ]
    (REPORT / "report.md").write_text("\n\n".join(sections) + "\n")
    print(f"wrote {REPORT / 'report.md'} and sweep.svg (chosen {chosen:.2f})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
