"""Run the repository's existing verification gates and emit evidence JSON."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Sequence


SOURCE_ROOTS = (
    "frontend",
    "ingestion",
    "knowledge",
    "orchestration",
    "pipeline_graph",
    "publication",
    "tests",
    "tools",
    "translation",
)
OUTPUT_TAIL_CHARS = 4000


def _git(root: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", *args],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return completed.stdout.strip() if completed.returncode == 0 else ""


def _step(
    root: Path,
    name: str,
    command: Sequence[str],
) -> dict[str, Any]:
    started = time.perf_counter()
    completed = subprocess.run(
        list(command),
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return {
        "name": name,
        "command": list(command),
        "returncode": completed.returncode,
        "seconds": round(time.perf_counter() - started, 3),
        "stdout_tail": completed.stdout[-OUTPUT_TAIL_CHARS:],
        "stderr_tail": completed.stderr[-OUTPUT_TAIL_CHARS:],
    }


def run_verification(
    root: str | Path,
    *,
    include_tests: bool = True,
) -> dict[str, Any]:
    """Run guard, compilation, and optionally the full unit-test suite."""

    base = Path(root).expanduser().resolve()
    commands = [
        (
            "repository_guard",
            [sys.executable, "-m", "orchestration.repository_guard", "--root", str(base)],
        ),
        (
            "compile",
            [
                sys.executable,
                "-m",
                "compileall",
                "-q",
                *(str(base / directory) for directory in SOURCE_ROOTS),
            ],
        ),
    ]
    if include_tests:
        commands.append(
            (
                "unit_tests",
                [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-q"],
            )
        )
    steps = [_step(base, name, command) for name, command in commands]
    return {
        "schema_version": 1,
        "root": str(base),
        "git_head": _git(base, "rev-parse", "HEAD"),
        "git_dirty_before": bool(_git(base, "status", "--porcelain")),
        "status": "passed" if all(step["returncode"] == 0 for step in steps) else "failed",
        "steps": steps,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--quick", action="store_true", help="skip the unit-test suite")
    parser.add_argument("--json", action="store_true", help="emit evidence JSON only")
    parser.add_argument("--report", type=Path, help="also write the evidence JSON here")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    report = run_verification(args.root, include_tests=not args.quick)
    payload = json.dumps(report, ensure_ascii=False, indent=2)
    if args.report is not None:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(payload + "\n", encoding="utf-8")
    if args.json:
        print(payload)
    else:
        print(f"verification: {report['status']}")
        for step in report["steps"]:
            print(
                f"[{step['returncode']}] {step['name']} "
                f"({step['seconds']:.3f}s): {' '.join(step['command'])}"
            )
            if step["returncode"] != 0:
                if step["stdout_tail"].strip():
                    print(step["stdout_tail"].rstrip())
                if step["stderr_tail"].strip():
                    print(step["stderr_tail"].rstrip(), file=sys.stderr)
    return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
