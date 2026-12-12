"""Build the Phase 8 evaluation dataset (T8.1, docs/evaluation.md section 1).

    uv run --project proxy --group eval python eval/build_dataset.py          # build + manifest
    uv run --project proxy --group eval python eval/build_dataset.py --check  # rebuild, compare

Outputs in `eval/data/`:
  qqp_duplicates.jsonl / qqp_non_duplicates.jsonl  N_PER_LABEL pairs each from QQP (GLUE train,
      pinned revision), sampled with SEED. Not committed (Quora's terms); rebuilt from the seed.
  near_misses.jsonl / paraphrases.jsonl  hand-written, committed; validated here, not written.
  manifest.json  seed, QQP source and revision, and per file the row count, per-category counts
      and sha256. Committed; no timestamps, so a rebuild is byte-identical.

`--check` rebuilds everything in memory and exits 1 if any file differs from the manifest:
the "reproducible with seed" proof for the Phase 8 exit. All rows share one schema:
{"a", "b", "label": "same" | "different", "category", "source"}.
"""

import argparse
import hashlib
import json
import random
import re
import sys
from collections import Counter
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any, NamedTuple

from gateway.cache.keys import normalize_text

SEED = 20261212
QQP_DATASET = "nyu-mll/glue"
QQP_CONFIG = "qqp"
QQP_SPLIT = "train"
QQP_REVISION = "bcdcba79d07bc864c1c254ccfcedcce55bcc9a8c"  # 2024-01-30
QQP_FILE = f"{QQP_CONFIG}/{QQP_SPLIT}-00000-of-00001.parquet"
N_PER_LABEL = 1000
MAX_CHARS = 500  # longer QQP questions are rare and nothing like a cacheable prompt

DATA = Path(__file__).resolve().parent / "data"
MANIFEST = DATA / "manifest.json"
QQP_FILES = {"qqp_duplicates.jsonl": "same", "qqp_non_duplicates.jsonl": "different"}
HANDWRITTEN = {"near_misses.jsonl": "different", "paraphrases.jsonl": "same"}
NEAR_MISS_CATEGORIES = frozenset(
    {"numbers", "negation", "entities", "comparison", "time", "arithmetic", "direction"}
)
CATEGORIES = {"different": NEAR_MISS_CATEGORIES, "same": frozenset({"paraphrase"})}
FIELDS = ("a", "b", "label", "category", "source")
# Hand-written pairs must never carry personal data; a cheap tripwire, not a PII detector.
# `source` lands in the committed eval/report/pairs.csv: a short tag, never text.
SOURCE = re.compile(r"T\d+\.\d+ [\w -]{1,30}|mismatch-case:\d{4}-\d{2}-\d{2}")
PII_LIKE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+|\b\d{3}[-. ]\d{3}[-. ]\d{4}\b")


class Row(NamedTuple):
    idx: int
    a: str
    b: str
    label: int  # QQP: 1 duplicate, 0 not


def load_qqp() -> list[Row]:
    """The pinned QQP train split: one parquet file from the Hub (cached after the first run).
    Fetched directly rather than with `load_dataset`, which also downloads the other splits."""
    # eval group only; imported lazily so unit tests do not need them
    import pyarrow.parquet as pq
    from huggingface_hub import hf_hub_download

    path = hf_hub_download(
        QQP_DATASET,
        QQP_FILE,
        repo_type="dataset",
        revision=QQP_REVISION,
    )
    table = pq.read_table(path, columns=["idx", "question1", "question2", "label"])
    return [
        Row(int(r["idx"]), r["question1"] or "", r["question2"] or "", int(r["label"]))
        for r in table.to_pylist()
    ]


def clean(rows: Iterable[Row]) -> list[Row]:
    """Whitespace-normalized; drops empty, identical and overlong questions."""
    kept = []
    for row in rows:
        a, b = normalize_text(row.a), normalize_text(row.b)
        if not a or not b or a == b or max(len(a), len(b)) > MAX_CHARS:
            continue
        kept.append(row._replace(a=a, b=b))
    return kept


def sample(rows: Sequence[Row], n: int, seed: int) -> tuple[list[Row], list[Row]]:
    """n duplicates and n non-duplicates. Rows are sorted by idx before sampling, so the result
    depends only on the data and the seed, not on load order or the library's shuffle."""
    rng = random.Random(seed)  # reproducible sampling, not security
    picked = []
    for label in (1, 0):
        pool = sorted((r for r in rows if r.label == label), key=lambda r: r.idx)
        if len(pool) < n:
            raise ValueError(f"label {label}: {len(pool)} rows, need {n}")
        picked.append(sorted(rng.sample(pool, n), key=lambda r: r.idx))
    return picked[0], picked[1]


def to_pairs(rows: Iterable[Row], label: str) -> list[dict[str, str]]:
    return [
        {
            "a": r.a,
            "b": r.b,
            "label": label,
            "category": "qqp",
            "source": f"qqp:{QQP_SPLIT}:{r.idx}",
        }
        for r in rows
    ]


def serialize(pairs: Iterable[dict[str, Any]]) -> bytes:
    lines = (json.dumps(p, ensure_ascii=False, sort_keys=True) for p in pairs)
    return "".join(f"{line}\n" for line in lines).encode()


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _row_errors(where: str, row: dict[str, Any], label: str) -> list[str]:
    missing = [f for f in FIELDS if f not in row]
    if missing:
        return [f"{where}: missing {missing}"]
    errors = []
    if row["label"] != label:
        errors.append(f"{where}: label {row['label']!r}, expected {label!r}")
    if row["category"] not in CATEGORIES[label]:
        errors.append(f"{where}: unknown category {row['category']!r}")
    a, b = normalize_text(str(row["a"])), normalize_text(str(row["b"]))
    if not a or not b:
        errors.append(f"{where}: empty text")
    elif a == b:
        errors.append(f"{where}: a and b identical")
    if not SOURCE.fullmatch(str(row["source"])):
        errors.append(f"{where}: source must be a short tag like 'T8.1 hand-written'")
    if PII_LIKE.search(f"{a} {b}"):
        errors.append(f"{where}: PII-like text (use obviously fake values, or none)")
    return errors


def validate(files: dict[str, tuple[list[dict[str, Any]], str]]) -> list[str]:
    """Schema, label, category, non-empty distinct texts, no PII-like text, and no pair twice
    (in either order) within or across files. Returns every problem found."""
    errors: list[str] = []
    seen: dict[frozenset[str], str] = {}
    for name, (rows, label) in files.items():
        for n, row in enumerate(rows, start=1):
            where = f"{name}:{n}"
            row_errors = _row_errors(where, row, label)
            errors += row_errors
            if row_errors:
                continue
            key = frozenset(
                {normalize_text(row["a"]).lower(), normalize_text(row["b"]).lower()}
            )
            if key in seen:
                errors.append(f"{where}: duplicate of {seen[key]}")
            else:
                seen[key] = where
    return errors


def build() -> dict[str, bytes]:
    """Every dataset file's bytes, QQP rebuilt from the seed, hand-written files as committed."""
    loaded = load_qqp()
    cleaned = clean(loaded)
    duplicates, non_duplicates = sample(cleaned, N_PER_LABEL, SEED)
    print(f"QQP {QQP_SPLIT}: {len(loaded)} rows, {len(cleaned)} after cleaning")
    out = {
        "qqp_duplicates.jsonl": serialize(to_pairs(duplicates, "same")),
        "qqp_non_duplicates.jsonl": serialize(to_pairs(non_duplicates, "different")),
    }
    for name in HANDWRITTEN:
        out[name] = (DATA / name).read_bytes()
    return out


def manifest(files: dict[str, bytes]) -> dict[str, Any]:
    entries = {}
    for name, content in sorted(files.items()):
        rows = [
            json.loads(line) for line in content.decode().splitlines() if line.strip()
        ]
        entries[name] = {
            "rows": len(rows),
            "categories": dict(sorted(Counter(r["category"] for r in rows).items())),
            "sha256": hashlib.sha256(content).hexdigest(),
        }
    return {
        "seed": SEED,
        "qqp": {
            "dataset": QQP_DATASET,
            "config": QQP_CONFIG,
            "split": QQP_SPLIT,
            "revision": QQP_REVISION,
            "per_label": N_PER_LABEL,
            "max_chars": MAX_CHARS,
        },
        "files": entries,
    }


def manifest_bytes(files: dict[str, bytes]) -> bytes:
    return (json.dumps(manifest(files), indent=2, sort_keys=True) + "\n").encode()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--check", action="store_true", help="rebuild and compare, write nothing"
    )
    args = parser.parse_args()

    handwritten = {
        name: (read_jsonl(DATA / name), label) for name, label in HANDWRITTEN.items()
    }
    errors = validate(handwritten)
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1

    files = build()
    if args.check:
        expected = json.loads(MANIFEST.read_text())["files"]
        actual = manifest(files)["files"]
        stale = [
            n
            for n in sorted(expected.keys() | actual.keys())
            if expected.get(n) != actual.get(n)
        ]
        on_disk = [
            n
            for n in QQP_FILES
            if (DATA / n).exists() and (DATA / n).read_bytes() != files[n]
        ]
        for name in stale:
            print(f"differs from manifest: {name}", file=sys.stderr)
        for name in on_disk:
            print(f"file on disk differs from the rebuild: {name}", file=sys.stderr)
        print("reproduced: OK" if not stale and not on_disk else "NOT reproduced")
        return 1 if stale or on_disk else 0

    for name in QQP_FILES:
        (DATA / name).write_bytes(files[name])
    MANIFEST.write_bytes(manifest_bytes(files))
    for name, entry in manifest(files)["files"].items():
        print(f"{name:<26} {entry['rows']:>5} rows  {entry['categories']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
