from __future__ import annotations

import argparse
import hashlib
import importlib
import inspect
import io
import json
import platform
import statistics
import subprocess
import sys
import tempfile
import time
import types
from contextlib import redirect_stderr
from pathlib import Path
from typing import Any, Callable, Sequence
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
QUERY = "现代性与主体的历史研究"


def _snapshot(revision: str | None) -> None:
    sys.path.insert(0, str(ROOT))
    if revision is None:
        return
    for name in (
        "translation_agent.knowledge.rag_knowledge_base",
        "translation_agent.knowledge.global_knowledge_base",
        "translation_agent.cli.knowledge_base_cli",
    ):
        relative = name.replace(".", "/") + ".py"
        source = subprocess.check_output(
            ["git", "show", f"{revision}:{relative}"], cwd=ROOT, text=True,
        )
        module = types.ModuleType(name)
        module.__file__ = str(ROOT / relative)
        module.__package__ = name.rpartition(".")[0]
        package = importlib.import_module(module.__package__)
        sys.modules[name] = module
        setattr(package, name.rpartition(".")[2], module)
        exec(compile(source, module.__file__, "exec"), module.__dict__)


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser(description="Offline, repeatable retrieval timings; optionally load code from a Git revision.")
    parser.add_argument("--revision", help="Read module sources with git show, without checkout")
    parser.add_argument("--db", type=Path, help="Optional read-only global SQLite database")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--repeat", type=int, default=5)
    parser.add_argument("--chunks", type=int, default=500)
    parser.add_argument("--dimensions", type=int, default=1024)
    args = parser.parse_args()
    if min(args.repeat, args.chunks, args.dimensions) < 1:
        parser.error("repeat, chunks and dimensions must be positive")
    output = args.output.expanduser().resolve()
    if not output.is_relative_to(ROOT):
        parser.error("output must be inside the workspace")
    output.parent.mkdir(parents=True, exist_ok=True)
    report: dict[str, Any] = {
        "status": "running",
        "revision": args.revision or "worktree",
        "head": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
        "python": platform.python_version(),
        "runner": "in-process; OS file caches are not cleared; excludes subprocess startup",
        "network": False,
        "fixture": {"kind": "synthetic", "chunks": args.chunks, "dimensions": args.dimensions},
        "repeat": args.repeat,
        "measurements": {},
    }

    def save() -> None:
        output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def measure(name: str, operation: Callable[[], Any]) -> None:
        samples: list[float] = []
        digests: list[str] = []
        for _ in range(args.repeat):
            started = time.perf_counter()
            result = operation()
            samples.append(time.perf_counter() - started)
            digests.append(_digest(result))
        if len(set(digests)) != 1:
            raise RuntimeError(f"Unstable output: {name}")
        report["measurements"][name] = {
            "seconds": samples, "median_s": statistics.median(samples),
            "result_sha256": digests[0],
        }
        save()

    save()
    _snapshot(args.revision)
    rag = importlib.import_module("translation_agent.knowledge.rag_knowledge_base")
    cli = importlib.import_module("translation_agent.cli.knowledge_base_cli")

    class FakeProvider:
        provider_name = "zhipu"
        model = "offline-benchmark"

        def __init__(self, **kwargs: Any) -> None:
            self.dimensions = kwargs.get("dimensions") or args.dimensions

        def _vector(self, text: str) -> list[float]:
            digest = hashlib.sha256(text.encode("utf-8")).digest()
            return [(digest[index % len(digest)] + 1) / 256 for index in range(self.dimensions)]

        def embed_documents(self, texts: Sequence[str]) -> Sequence[Sequence[float]]:
            return [self._vector(text) for text in texts]

        def embed_query(self, text: str) -> Sequence[float]:
            return self._vector(text)

    with tempfile.TemporaryDirectory(prefix="rag-fixture-", dir=output.parent) as temporary:
        corpus = Path(temporary) / "knowledge_base.jsonl"
        rows = [
            {
                "id": hashlib.sha1(str(index).encode()).hexdigest(),
                "title": f"研究章节 {index}", "chapter_id": f"chapter-{index}",
                "chapter_order": index,
                "content": f"第{index}段讨论现代性与主体的历史研究。" + "文献与理论需要交叉核对。" * 12,
            }
            for index in range(args.chunks)
        ]
        corpus.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
        provider = FakeProvider()
        rag.build_embedding_index(corpus, provider)
        report["fixture"].update({
            "corpus_sha256": hashlib.sha256(corpus.read_bytes()).hexdigest(),
            "vector_bytes": rag.vector_index_path_for(corpus).stat().st_size,
        })
        save()

        def context(kb: Any) -> dict[str, Any]:
            result = kb.retrieve_context(QUERY, mode="hybrid", embedding_provider=provider, top_k=5)
            return {"text": result.text, "hits": [vars(hit) for hit in result.hits], "diagnostics": result.diagnostics}

        def opened() -> dict[str, Any]:
            kb = rag.RagKnowledgeBase.open(corpus)
            return {"chunk_count": kb.chunk_count, "embedding_ready": kb.embedding_ready}

        def request() -> dict[str, Any]:
            return context(rag.RagKnowledgeBase.open(corpus))

        def cli_request() -> dict[str, Any]:
            stdout, stderr = io.StringIO(), io.StringIO()
            with patch.object(cli, "load_env_file"), patch.object(cli, "ZhipuEmbeddingProvider", FakeProvider), redirect_stderr(stderr):
                code = cli.main(["retrieve", str(corpus), QUERY, "--mode", "hybrid", "--top-k", "5"], stdout=stdout)
            if code:
                raise RuntimeError(f"Offline CLI failed: {stderr.getvalue()}")
            return json.loads(stdout.getvalue())

        measure("rag_open", opened)
        measure("rag_request", request)
        measure("rag_cli_in_process", cli_request)
        kb = rag.RagKnowledgeBase.open(corpus)
        measure("rag_reused_instance", lambda: context(kb))

    if args.db:
        global_kb = importlib.import_module("translation_agent.knowledge.global_knowledge_base")
        database = args.db.expanduser().resolve()
        report["database"] = {"path": str(database), "bytes": database.stat().st_size, "mtime_ns": database.stat().st_mtime_ns}
        fixture = json.loads((ROOT / "tests/fixtures/global_kb_retrieval_cases.json").read_text(encoding="utf-8"))
        for case in fixture["cases"]:
            measure(
                f"global_query/{case['id']}",
                lambda case=case: global_kb.search(case["query"], db_path=database, scope="reader", workspace=case.get("workspace_filter"), limit=fixture["top_k"]),
            )
        measure("global_status_full", lambda: global_kb.status(database))
        report["quick_status_supported"] = "quick" in inspect.signature(global_kb.status).parameters
        if report["quick_status_supported"]:
            measure("global_status_quick", lambda: global_kb.status(database, quick=True))
    report["status"] = "complete"
    save()
    print(json.dumps({"report": str(output), "revision": report["revision"], "measurements": len(report["measurements"]), "fixture": report["fixture"]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
