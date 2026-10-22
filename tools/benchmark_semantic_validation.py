"""Offline before/after validation replay; book text stays in temporary files."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import random
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import types
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from translation import semantic_apply as current
from translation import semantic_translation_runner as runner


def baseline_module(revision):
    source = subprocess.check_output(
        ["git", "show", f"{revision}:translation/semantic_apply.py"], cwd=ROOT
    ).decode("utf-8")
    module = types.ModuleType("_validation_benchmark_baseline")
    sys.modules[module.__name__] = module
    exec(compile(source, "baseline/semantic_apply.py", "exec"), module.__dict__)
    return module


def forbid_request(_prompt):
    raise runner.SemanticRequestError("cache replay unexpectedly needs a model", retryable=False)


def replay(book, validate, root):
    cache = root / "cache"
    shutil.copytree(book / ".translation-cache", cache)
    output = root / "translations.jsonl"
    with patch.object(runner, "validate_translation_pair", validate):
        started = time.perf_counter()
        report = runner.translate_units(
            book / "semantic/translation-units.jsonl", output,
            cache_dir=cache, request=forbid_request,
            provider="local", model=runner.DEFAULT_LOCAL_LLM_MODEL,
            base_url=runner.DEFAULT_LOCAL_LLM_API_BASE,
            prompt_profile="local_llm", thinking="omit", concurrency=16,
        )
        elapsed = time.perf_counter() - started
    assert report["model_requests"] == 0
    return elapsed, hashlib.sha256(output.read_bytes()).hexdigest(), report


def verdict(module, source, translated, kwargs):
    try:
        module.validate_translation_pair(source, translated, **kwargs)
    except module.SemanticApplyError as exc:
        return str(exc)
    return "passed"


def summary(values):
    return {"median_seconds": statistics.median(values), "min_seconds": min(values),
            "max_seconds": max(values), "samples_seconds": values}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--book", type=Path, required=True)
    parser.add_argument("--baseline", default="c7c644b")
    parser.add_argument("--repeats", type=int, default=7)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    baseline = baseline_module(args.baseline)
    modules = {"baseline": baseline, "optimized": current}
    pairs = []

    def capture(source, translated, **kwargs):
        pairs.append((source, translated, kwargs))
        baseline.validate_translation_pair(source, translated, **kwargs)

    samples = {name: {"validation": [], "resume": []} for name in modules}
    digests = set()
    rng = random.Random(20261022)
    with tempfile.TemporaryDirectory(prefix="semantic-validation-") as temporary:
        root = Path(temporary)
        _, digest, report = replay(args.book, capture, root / "capture")
        digests.add(digest)
        pairs.sort(key=lambda pair: pair[2]["unit_id"])
        # Untimed warmup, then alternating/randomized paired runs. Cache copy,
        # output hashing, and comparison are outside the measured operations.
        for iteration in range(args.repeats + 1):
            names = list(modules)
            rng.shuffle(names)
            for name in names:
                validate = modules[name].validate_translation_pair
                started = time.perf_counter()
                for source, translated, kwargs in pairs:
                    validate(source, translated, **kwargs)
                validation_time = time.perf_counter() - started
                elapsed, digest, _ = replay(args.book, validate, root / f"{iteration}-{name}")
                digests.add(digest)
                if iteration:
                    samples[name]["validation"].append(validation_time)
                    samples[name]["resume"].append(elapsed)
    assert len(digests) == 1, "baseline/optimized output bytes differ"
    print("Timed replays complete; checking normal and damaged translations...", file=sys.stderr)

    outcomes = {"passed": 0, "rejected": 0}
    for source, translated, kwargs in pairs:
        for candidate in (translated, source, "【译】" + source, "中" + source[:len(source)//2], ""):
            old = verdict(baseline, source, candidate, kwargs)
            new = verdict(current, source, candidate, kwargs)
            assert old == new, f"validation changed for {kwargs['unit_id']}: {old!r} != {new!r}"
            outcomes["passed" if old == "passed" else "rejected"] += 1
    result = {
        "baseline": args.baseline,
        "validator_sha256": hashlib.sha256(Path(current.__file__).read_bytes()).hexdigest(),
        "units_sha256": hashlib.sha256((args.book / "semantic/translation-units.jsonl").read_bytes()).hexdigest(),
        "python": sys.version,
        "unit_count": len(pairs), "batch_count": report["batch_count"],
        "concurrency": 16, "repeats": args.repeats, "model_requests": 0,
        "output_sha256": next(iter(digests)), "differential_cases": outcomes,
        "timings": {name: {kind: summary(values) for kind, values in cases.items()}
                    for name, cases in samples.items()},
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=True, indent=2))


if __name__ == "__main__":
    main()
