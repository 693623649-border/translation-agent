from __future__ import annotations


def _ensure_checkout_importable() -> None:
    """Let `python path/to/entry.py` import this package from a checkout."""
    import sys
    from pathlib import Path

    here = Path(__file__).resolve()
    for candidate in here.parents:
        if (candidate / "pyproject.toml").is_file() and (
            candidate / "translation_agent" / "__init__.py"
        ).is_file():
            root = str(candidate)
            if root not in sys.path:
                sys.path.insert(0, root)
            return


_ensure_checkout_importable()


import argparse
import hashlib
import json
import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, TextIO

from translation_agent.runtime.product_paths import dotenv_path
from translation_agent.pipeline.book_pipeline import load_env_file, split_text, write_knowledge_base
from translation_agent.knowledge.rag_knowledge_base import (
    RagError,
    RagFormatError,
    RagKnowledgeBase,
    ZhipuEmbeddingProvider,
    build_embedding_index,
    initialize_rag_manifest,
    load_metadata_sidecar,
    manifest_path_for,
    metadata_sidecar_path_for,
    vector_index_path_for,
)


DEFAULT_KNOWLEDGE_BASE = "knowledge_base.jsonl"


def _knowledge_base_path(value: str | Path) -> Path:
    path = Path(value).expanduser().resolve()
    if path.is_dir():
        return path / DEFAULT_KNOWLEDGE_BASE
    return path


def _json_line(payload: dict[str, Any], stdout: TextIO) -> None:
    stdout.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")


def _zhipu_provider(args: argparse.Namespace) -> ZhipuEmbeddingProvider:
    return ZhipuEmbeddingProvider(
        api_key_env=args.api_key_env,
        base_url=args.base_url,
        model=args.model,
        dimensions=args.dimensions,
    )


def _provider_from_manifest(
    manifest: Mapping[str, Any],
    args: argparse.Namespace,
) -> ZhipuEmbeddingProvider | None:
    embedding = manifest["retrieval"]["embedding"]
    if embedding.get("status") != "ready" or embedding.get("provider") != "zhipu":
        return None
    dimensions = embedding.get("dimensions")
    if not isinstance(dimensions, int):
        return None
    return ZhipuEmbeddingProvider(
        api_key_env=args.api_key_env,
        base_url=args.base_url,
        model=str(embedding.get("model") or args.model or "embedding-3"),
        dimensions=dimensions,
    )


def _status_payload(knowledge_base_path: Path) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "knowledge_base": str(knowledge_base_path),
        "exists": knowledge_base_path.is_file(),
    }
    if not knowledge_base_path.is_file():
        payload["current"] = False
        payload["error"] = "knowledge_base_missing"
        return payload
    try:
        knowledge_base = RagKnowledgeBase.open(knowledge_base_path)
        manifest = knowledge_base.manifest
        metadata = load_metadata_sidecar(knowledge_base_path)
    except RagError as exc:
        payload["current"] = False
        payload["error"] = exc.__class__.__name__
        payload["message"] = str(exc)
        return payload
    embedding = manifest["retrieval"]["embedding"]
    vector_path = vector_index_path_for(knowledge_base_path)
    payload.update(
        {
            "current": True,
            "chunk_count": knowledge_base.chunk_count,
            "manifest": str(manifest_path_for(knowledge_base_path)),
            "lexical": manifest["retrieval"]["lexical"]["status"],
            "metadata": {
                "path": str(metadata_sidecar_path_for(knowledge_base_path)),
                "exists": metadata_sidecar_path_for(knowledge_base_path).is_file(),
                "row_count": len(metadata),
                "coverage": round(
                    len(metadata) / max(knowledge_base.chunk_count, 1),
                    6,
                ),
            },
            "embedding": {
                "status": embedding["status"],
                "provider": embedding.get("provider"),
                "model": embedding.get("model"),
                "dimensions": embedding.get("dimensions"),
                "index": str(vector_path),
                "index_exists": vector_path.is_file(),
            },
        }
    )
    return payload


def _command_status(args: argparse.Namespace, stdout: TextIO) -> int:
    payload = _status_payload(_knowledge_base_path(args.path))
    _json_line(payload, stdout)
    return 0 if payload.get("exists") else 1


def _command_evaluate(args: argparse.Namespace, stdout: TextIO) -> int:
    from collections import defaultdict

    from translation_agent.knowledge.rag_evaluation import evaluate_retrieval, load_evaluation_cases
    from translation_agent.knowledge.rag_knowledge_base import RagKnowledgeBase, ZhipuEmbeddingProvider

    cases = load_evaluation_cases(args.cases)
    by_corpus: dict[str, list[dict]] = defaultdict(list)
    for case in cases:
        corpus = case.get("source_corpus")
        if not corpus:
            raise SystemExit("evaluate requires cases with source_corpus fields")
        by_corpus[str(corpus)].append(case)

    embedding_provider = None
    if args.mode in {"hybrid", "semantic"}:
        embedding_provider = ZhipuEmbeddingProvider(
            api_key_env=args.api_key_env,
            base_url=args.base_url,
            model=args.embedding_model,
            dimensions=args.dimensions,
        )
    reranker = None
    if args.rerank:
        from translation_agent.knowledge.rag_reranking import OpenAICompatibleReranker

        if not args.rerank_model:
            raise SystemExit("--rerank requires --rerank-model")
        reranker = OpenAICompatibleReranker(
            model=args.rerank_model,
            base_url=args.base_url,
            api_key_env=args.api_key_env,
        )

    rows: list[dict] = []
    for corpus, group in sorted(by_corpus.items()):
        report = evaluate_retrieval(
            RagKnowledgeBase.open(corpus),
            group,
            mode=args.mode,
            embedding_provider=embedding_provider,
            reranker=reranker,
            candidate_depth=args.candidate_depth,
            top_k=args.top_k,
            max_chars=args.max_chars,
            apparatus_weight=args.apparatus_weight,
        )
        rows.extend(report["queries"])
        _json_line(
            {
                "corpus": corpus,
                "cases": len(group),
                "final_hit_at_k": report["summary"]["metrics"]["final_hit_at_k"],
            },
            stdout,
        )

    answerable = [row for row in rows if not row["unanswerable"]]
    unanswerable = [row for row in rows if row["unanswerable"]]

    def _rate(key: str, subset: list[dict]) -> float | None:
        values = [row[key] for row in subset if row.get(key) is not None]
        return sum(values) / len(values) if values else None

    summary = {
        "schema_version": 1,
        "cases": args.cases,
        "mode": args.mode,
        "rerank_model": args.rerank_model if reranker else None,
        "candidate_depth": args.candidate_depth,
        "top_k": args.top_k,
        "answerable": len(answerable),
        "unanswerable": len(unanswerable),
        "candidate_hit_at_n": _rate("candidate_hit_at_n", answerable),
        "final_hit_at_k": _rate("final_hit_at_k", answerable),
        "mrr": _rate("mrr", answerable),
        "context_evidence_coverage": _rate("context_evidence_coverage", answerable),
        "unanswerable_returned_any_rate": _rate("returned_any", unanswerable),
        "queries": rows,
    }
    if args.output:
        Path(args.output).write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        _json_line({"report": args.output}, stdout)
    _json_line({k: v for k, v in summary.items() if k != "queries"}, stdout)
    return 0


def _command_ingest_pdf(args: argparse.Namespace, stdout: TextIO) -> int:
    from translation_agent.knowledge.pdf_ingest import ingest_pdf
    from translation_agent.semantic.semantic_translation_runner import load_glossary
    payload = ingest_pdf(args.source, args.output, title=args.title, author=args.author, mode=args.ocr,
        target=args.target, config=args.config, profile=args.translation_profile, model=args.model,
        glossary=load_glossary(args.glossary), workers=args.concurrency, plan=args.plan, keep_local=args.keep_local)
    _json_line(payload, stdout)
    return 0


def _command_register(args: argparse.Namespace, stdout: TextIO) -> int:
    knowledge_base_path = _knowledge_base_path(args.path)
    initialize_rag_manifest(knowledge_base_path)
    payload = _status_payload(knowledge_base_path)
    if not args.lexical_only:
        metadata = build_embedding_index(
            knowledge_base_path,
            _zhipu_provider(args),
            batch_size=args.batch_size,
        )
        payload = _status_payload(knowledge_base_path)
        payload["registered"] = {
            "embedding_index": str(metadata.index_path),
            "provider": metadata.provider_name,
            "model": metadata.model,
            "dimensions": metadata.dimensions,
            "chunk_count": metadata.chunk_count,
        }
    else:
        payload["registered"] = {"embedding_index": None, "mode": "lexical"}
    _json_line(payload, stdout)
    return 0


def _command_annotate_apparatus(args: argparse.Namespace, stdout: TextIO) -> int:
    from translation_agent.knowledge.rag_apparatus import annotate_apparatus
    root = Path(args.path).expanduser().resolve()
    paths = sorted(root.rglob(DEFAULT_KNOWLEDGE_BASE)) if args.recursive else [_knowledge_base_path(root)]
    if not paths:
        raise ValueError("No knowledge bases found")
    results = [annotate_apparatus(path) for path in paths]
    _json_line({"libraries": len(results), "affected_libraries": sum(row["tagged_count"] > 0 for row in results),
                "tagged_chunks": sum(row["tagged_count"] for row in results), "results": results}, stdout)
    return 0


def _command_translate_kb(args: argparse.Namespace, stdout: TextIO) -> int:
    from translation_agent.knowledge.kb_translation import DeepSeekTranslator, normalise_corpus_file

    root = Path(args.path).expanduser().resolve()
    paths = (
        sorted(root.rglob(DEFAULT_KNOWLEDGE_BASE))
        if args.recursive and root.is_dir()
        else [_knowledge_base_path(root)]
    )
    if not paths:
        raise ValueError("No knowledge bases found")
    translator = None if args.dry_run else DeepSeekTranslator(
        api_key_env=args.api_key_env,
        base_url=args.api_base,
        model=args.model,
    )
    results = [
        normalise_corpus_file(path, translator, batch_chars=args.batch_chars, dry_run=args.dry_run)
        for path in paths
    ]
    _json_line(
        {
            "libraries": len(results),
            "translate_total": sum(int(row.get("translate_count") or 0) for row in results),
            "written": sum(bool(row.get("written")) for row in results),
            "results": results,
        },
        stdout,
    )
    return 0


def _hits_payload(hits: Sequence[Any]) -> list[dict[str, Any]]:
    return [
        {
            "id": hit.id,
            "title": hit.title,
            "chapter_id": hit.chapter_id,
            "chapter_order": hit.chapter_order,
            "score": hit.score,
            "retrieval_mode": hit.retrieval_mode,
            "book": getattr(hit, "book", ""),
            "channels": getattr(hit, "channels", ""),
            "content": hit.content,
        }
        for hit in hits
    ]


def _command_retrieve(args: argparse.Namespace, stdout: TextIO) -> int:
    knowledge_base_path = _knowledge_base_path(args.path)
    try:
        knowledge_base = RagKnowledgeBase.open(knowledge_base_path)
    except RagFormatError:
        initialize_rag_manifest(knowledge_base_path)
        knowledge_base = RagKnowledgeBase.open(knowledge_base_path)
    # Explicit --mode wins; the legacy --semantic flag keeps its meaning;
    # otherwise default to hybrid ranking per the retrieval plan.
    mode = args.mode or ("semantic" if args.semantic else "hybrid")
    provider = (
        _provider_from_manifest(knowledge_base.manifest, args)
        if mode in ("semantic", "hybrid")
        else None
    )
    per_book_cap = max(0, int(args.per_book_cap or 0)) or None
    inferred_routes = {"book_ids": frozenset(), "authors": frozenset()}
    auto_route = bool(args.auto_route)
    if auto_route and not args.book and not args.author:
        inferred_routes = knowledge_base.infer_query_routes(args.query)
    filters = {
        "book_ids": (
            set(args.book)
            if args.book
            else set(inferred_routes["book_ids"]) or None
        ),
        "authors": set(args.author or []) or None,
        "languages": set(args.language or []) or None,
    }
    semantic_error: str | None = None
    try:
        context = knowledge_base.retrieve_context(
            args.query,
            top_k=args.top_k,
            max_chars=args.max_chars,
            chapter_ids=set(args.chapter_id) if args.chapter_id else None,
            embedding_provider=provider,
            mode=mode,
            per_book_cap=per_book_cap,
            candidate_depth=int(args.candidate_depth or 30),
            apparatus_weight=args.apparatus_weight,
            **filters,
        )
    except RagError as exc:
        if provider is None:
            raise
        semantic_error = str(exc)
        context = knowledge_base.retrieve_context(
            args.query,
            top_k=args.top_k,
            max_chars=args.max_chars,
            chapter_ids=set(args.chapter_id) if args.chapter_id else None,
            embedding_provider=None,
            mode="lexical",
            per_book_cap=per_book_cap,
            apparatus_weight=args.apparatus_weight,
            **filters,
        )
    _json_line(
        {
            "query": args.query,
            "retrieval_mode": (
                context.hits[0].retrieval_mode if context.hits else mode
            ),
            "requested_mode": mode,
            "books": sorted(set(args.book)) if args.book else [],
            "routing": {
                "automatic": auto_route,
                "inferred_books": sorted(inferred_routes["book_ids"]),
                "matched_authors": sorted(inferred_routes["authors"]),
            },
            "per_book_cap": per_book_cap,
            "semantic_requested": mode in ("semantic", "hybrid"),
            "semantic_used": bool(context.hits and context.hits[0].retrieval_mode in ("semantic", "hybrid")),
            "semantic_error": semantic_error,
            "apparatus": context.diagnostics.get("apparatus", {}),
            "hits": _hits_payload(context.hits),
            "context": context.text,
        },
        stdout,
    )
    return 0


def _normalize_chapter_id(title: str, sequence: int) -> str:
    normalized = re.sub(r"\W+", "-", title.casefold()).strip("-")
    digest = hashlib.sha1(f"{sequence}:{title}".encode()).hexdigest()[:10]
    return f"docx-{sequence:04d}-{normalized[:32] or digest}"


def _docx_rows(source: Path) -> list[dict[str, Any]]:
    try:
        from docx import Document
    except ImportError as exc:  # pragma: no cover - dependency boundary.
        raise RuntimeError("derive-docx requires python-docx") from exc

    document = Document(source)
    chapters: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for paragraph in document.paragraphs:
        text = paragraph.text.strip()
        style = getattr(getattr(paragraph, "style", None), "name", "")
        if style == "Heading 1" and text:
            if current is not None:
                chapters.append(current)
            current = {"title": text, "paragraphs": []}
            continue
        if current is not None and text:
            current["paragraphs"].append(text)
    if current is not None:
        chapters.append(current)
    if not chapters:
        raise RuntimeError("DOCX has no Heading 1 chapters; cannot derive canonical KB rows")

    rows: list[dict[str, Any]] = []
    for sequence, chapter in enumerate(chapters, start=1):
        content = "\n\n".join(chapter["paragraphs"]).strip()
        if not content:
            continue
        chapter_id = _normalize_chapter_id(str(chapter["title"]), sequence)
        for chunk_index, chunk in enumerate(split_text(content, 4000), start=1):
            row_id = hashlib.sha1(
                f"{source.name}:{chapter_id}:{chunk_index}:{chunk}".encode()
            ).hexdigest()
            rows.append(
                {
                    "id": row_id,
                    "title": str(chapter["title"]),
                    "chapter_id": chapter_id,
                    "chapter_order": sequence,
                    "content": chunk,
                }
            )
    if not rows:
        raise RuntimeError("DOCX Heading 1 chapters contain no non-empty body text")
    return rows


def _command_derive_docx(args: argparse.Namespace, stdout: TextIO) -> int:
    source = Path(args.docx).expanduser().resolve()
    if not source.is_file() or source.suffix.lower() != ".docx":
        raise RuntimeError(f"derive-docx expects a .docx file: {source}")
    output_dir = (
        Path(args.output_dir).expanduser().resolve()
        if args.output_dir
        else source.parent / source.stem
    )
    output_dir.mkdir(parents=True, exist_ok=True)
    knowledge_base_path = output_dir / DEFAULT_KNOWLEDGE_BASE
    rows = _docx_rows(source)
    write_knowledge_base(knowledge_base_path, rows)
    payload = _status_payload(knowledge_base_path)
    payload["derived_from"] = str(source)
    _json_line(payload, stdout)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="translation-agent-kb",
        description="Register, inspect, retrieve, and derive RAG knowledge bases.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    ingest = subparsers.add_parser("ingest-pdf", help="Recognize, translate, audit and register a PDF with both Word editions")
    ingest.add_argument("source", type=Path)
    ingest.add_argument("-o", "--output", required=True, type=Path, help="Dedicated directory for this book")
    ingest.add_argument("--title", default="")
    ingest.add_argument("--author", default="")
    ingest.add_argument("--ocr", choices=("visual", "hybrid"), default="visual",
                        help="Run PaddleOCR-VL on every nonblank page (default). Hybrid trusts the PDF text layer on pages that pass checks")
    ingest.add_argument("--config", type=Path)
    ingest.add_argument("--translation-profile")
    ingest.add_argument("--model", help="Translation model on the configured gateway")
    ingest.add_argument("--glossary", type=Path)
    ingest.add_argument("--concurrency", type=int)
    ingest.add_argument("--target", choices=("cloud", "local"), default="cloud")
    ingest.add_argument("--plan", action="store_true", help="Inspect routes or compare local receipt without network or writes")
    ingest.add_argument("--keep-local", action="store_true")
    ingest.set_defaults(func=_command_ingest_pdf)

    provider = argparse.ArgumentParser(add_help=False)
    provider.add_argument("--api-key-env", default="ZHIPU_API_KEY")
    provider.add_argument("--base-url", default=None)
    provider.add_argument("--model", default=None)
    provider.add_argument("--dimensions", type=int, default=None)

    register = subparsers.add_parser("register", parents=[provider])
    register.add_argument("path", help="knowledge_base.jsonl path or artifact directory")
    register.add_argument("--batch-size", type=int, default=64)
    register.add_argument("--lexical-only", action="store_true")
    register.set_defaults(func=_command_register)

    annotate = subparsers.add_parser("annotate-apparatus", help="Annotate document roles without rebuilding vectors")
    annotate.add_argument("path")
    annotate.add_argument("--recursive", action="store_true", help="Annotate every knowledge_base.jsonl below path")
    annotate.set_defaults(func=_command_annotate_apparatus)

    translate_kb = subparsers.add_parser(
        "translate-kb",
        help="Translate non-Chinese chunks to Chinese before they stay in the corpus",
    )
    translate_kb.add_argument("path")
    translate_kb.add_argument("--recursive", action="store_true", help="Process every knowledge_base.jsonl below path")
    translate_kb.add_argument("--dry-run", action="store_true", help="Report what would be translated without calling a model")
    translate_kb.add_argument("--batch-chars", type=int, default=8000)
    translate_kb.add_argument("--api-key-env", default="DEEPSEEK_API_KEY")
    translate_kb.add_argument("--api-base", default="https://api.deepseek.com")
    translate_kb.add_argument("--model", default="deepseek-chat")
    translate_kb.set_defaults(func=_command_translate_kb)

    retrieve = subparsers.add_parser("retrieve", parents=[provider])
    retrieve.add_argument("path", help="knowledge_base.jsonl path or artifact directory")
    retrieve.add_argument("query")
    retrieve.add_argument("--semantic", action="store_true")
    retrieve.add_argument("--apparatus-weight", type=float, default=None,
                          help="Override marked section weight (0 excludes, 1 disables; default .25 structural/.7 explanatory)")
    retrieve.add_argument("--top-k", type=int, default=5)
    retrieve.add_argument("--max-chars", type=int, default=12_000)
    retrieve.add_argument("--chapter-id", action="append", default=[])
    retrieve.add_argument(
        "--mode",
        choices=("hybrid", "lexical", "semantic"),
        default=None,
        help=(
            "Retrieval ranking: hybrid (BM25+vector RRF fusion, default), "
            "lexical (BM25 only), or semantic (cosine only)."
        ),
    )
    retrieve.add_argument(
        "--book",
        action="append",
        default=[],
        help="Restrict retrieval to a book title/id (repeatable).",
    )
    retrieve.add_argument(
        "--author",
        action="append",
        default=[],
        help="Restrict retrieval to an author via the metadata sidecar (repeatable).",
    )
    retrieve.add_argument(
        "--language",
        action="append",
        default=[],
        help="Restrict retrieval to a language via the metadata sidecar (repeatable).",
    )
    retrieve.add_argument(
        "--per-book-cap",
        type=int,
        default=3,
        help=(
            "Maximum results per book so large books cannot flood the answer; "
            "0 disables the cap (default 3)."
        ),
    )
    retrieve.add_argument(
        "--candidate-depth",
        type=int,
        default=30,
        help="Per-channel candidate pool before RRF fusion.",
    )
    auto_route = retrieve.add_mutually_exclusive_group()
    auto_route.add_argument(
        "--auto-route",
        dest="auto_route",
        action="store_true",
        help="Route explicit book/author mentions before ranking (default).",
    )
    auto_route.add_argument(
        "--no-auto-route",
        dest="auto_route",
        action="store_false",
        help="Disable automatic query routing.",
    )
    retrieve.set_defaults(auto_route=True)
    retrieve.set_defaults(func=_command_retrieve)

    status = subparsers.add_parser("status")
    status.add_argument("path", help="knowledge_base.jsonl path or artifact directory")
    status.set_defaults(func=_command_status)

    evaluate = subparsers.add_parser(
        "evaluate",
        parents=[provider],
        description="Run labelled three-layer retrieval evaluation.",
    )
    evaluate.add_argument(
        "cases",
        help="evaluation cases JSONL (e.g. tests/fixtures/retrieval_eval.jsonl)",
    )
    evaluate.add_argument(
        "--mode", choices=("hybrid", "lexical", "semantic"), default="hybrid"
    )
    evaluate.add_argument("--rerank", action="store_true")
    evaluate.add_argument("--rerank-model", default=None)
    evaluate.add_argument("--embedding-model", default=None)
    evaluate.add_argument("--top-k", type=int, default=5)
    evaluate.add_argument("--candidate-depth", type=int, default=60)
    evaluate.add_argument("--max-chars", type=int, default=12_000)
    evaluate.add_argument("--apparatus-weight", type=float, default=None)
    evaluate.add_argument(
        "--output", default=None, help="write the full report JSON here"
    )
    evaluate.set_defaults(func=_command_evaluate)

    derive_docx = subparsers.add_parser("derive-docx")
    derive_docx.add_argument("docx")
    derive_docx.add_argument("--output-dir", default=None)
    derive_docx.set_defaults(func=_command_derive_docx)
    return parser


def main(argv: Sequence[str] | None = None, stdout: TextIO | None = None) -> int:
    stdout = stdout or sys.stdout
    # Secrets live in the repo-local .env; loading it here matches every other
    # CLI entrypoint so the semantic channel does not silently fall back to BM25
    # just because the caller's shell never exported ZHIPU_API_KEY.
    load_env_file(dotenv_path())
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args, stdout))
    except (OSError, RagError, RuntimeError, ValueError) as exc:
        _json_line(
            {
                "ok": False,
                "error": exc.__class__.__name__,
                "message": str(exc),
            },
            stdout,
        )
        return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
