from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, TextIO

from ingestion.book_pipeline import (
    DEFAULT_DEEPSEEK_MODEL as DEFAULT_TRANSLATION_MODEL,
    DEFAULT_LOCAL_LLM_API_BASE,
    DEFAULT_LOCAL_LLM_MODEL,
    load_env_file,
    split_text,
    write_knowledge_base,
)
from knowledge.rag_knowledge_base import (
    RagError,
    RagFormatError,
    RagKnowledgeBase,
    ZhipuEmbeddingProvider,
    build_embedding_index,
    initialize_rag_manifest,
    load_metadata_sidecar,
    manifest_path_for,
    metadata_sidecar_path_for,
    read_rag_manifest,
    retrieve_hybrid_context,
    retrieve_multi_book,
    vector_index_path_for,
)


DEFAULT_KNOWLEDGE_BASE = "knowledge_base.jsonl"


def _knowledge_base_path(value: str | Path) -> Path:
    path = Path(value).expanduser().resolve()
    if path.is_dir():
        return path / DEFAULT_KNOWLEDGE_BASE
    return path


def _discover_workspace_knowledge_bases(root: Path) -> list[Path]:
    """Find workspace knowledge bases under an outputs-style root.

    Hidden directories (`.codex-trash`, `.tmp`, …) are skipped so archived
    or scratch workspaces never leak into a cross-book search.
    """

    return [
        path
        for path in sorted(root.rglob(DEFAULT_KNOWLEDGE_BASE))
        if not any(part.startswith(".") for part in path.relative_to(root).parts)
    ]


def _foreign_language_report(knowledge_base_path: Path) -> dict[str, Any] | None:
    """Classify every chunk for foreign prose; None when the gate is clean.

    Mirrors publication_verifier._check_knowledge_base_chinese so the register
    command (the single-book database write) refuses untranslated corpora at
    the same threshold the release gate uses.  Reference material and
    non-prose rows stay exempt, exactly as in translate-kb.
    """

    if not knowledge_base_path.is_file():
        return None
    from translation.kb_translation import classify_row

    pending: list[dict[str, Any]] = []
    exempt: dict[str, int] = {}
    chunk_count = 0
    try:
        lines = [
            line
            for line in knowledge_base_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
    except (OSError, UnicodeError):
        return None
    for line_number, line in enumerate(lines, start=1):
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict):
            continue
        chunk_count += 1
        verdict = classify_row(
            str(row.get("title") or ""), str(row.get("content") or "")
        )
        if verdict["needs_translation"]:
            pending.append(
                {
                    "line": line_number,
                    "title": str(row.get("title") or ""),
                    "language": verdict["language"],
                }
            )
        else:
            reason = verdict["reason"]
            exempt[reason] = exempt.get(reason, 0) + 1
    return {
        "chunk_count": chunk_count,
        "pending_count": len(pending),
        "pending": pending[:5],
        "languages": sorted({item["language"] for item in pending}),
        "exempt": exempt,
    }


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
    knowledge_base_path: Path,
    args: argparse.Namespace,
    *,
    manifest: Mapping[str, Any] | None = None,
) -> ZhipuEmbeddingProvider | None:
    if manifest is None:
        try:
            manifest = read_rag_manifest(knowledge_base_path)
        except RagError:
            return None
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

    from knowledge.rag_evaluation import evaluate_retrieval, load_evaluation_cases
    from knowledge.rag_knowledge_base import RagKnowledgeBase, ZhipuEmbeddingProvider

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
        from knowledge.rag_reranking import OpenAICompatibleReranker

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


def _command_register(args: argparse.Namespace, stdout: TextIO) -> int:
    knowledge_base_path = _knowledge_base_path(args.path)
    language = _foreign_language_report(knowledge_base_path)
    if language and language["pending_count"] and not getattr(args, "allow_foreign", False):
        payload = {
            "knowledge_base": str(knowledge_base_path),
            "error": "foreign_language_gate",
            "message": (
                f"知识库有 {language['pending_count']} 个未翻译的外文文本块"
                f"（语言：{'、'.join(language['languages'])}）。"
                "先运行 translation-agent-kb translate-kb 完成翻译，"
                "或显式传 --allow-foreign 按原样注册。"
            ),
            "language_gate": language,
        }
        _json_line(payload, stdout)
        return 1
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
    if language:
        payload["language_gate"] = {
            "pending_count": language["pending_count"],
            "languages": language["languages"],
            "exempt": language["exempt"],
        }
    _json_line(payload, stdout)
    return 0


def _command_annotate_apparatus(args: argparse.Namespace, stdout: TextIO) -> int:
    from knowledge.rag_apparatus import annotate_apparatus
    root = Path(args.path).expanduser().resolve()
    paths = sorted(root.rglob(DEFAULT_KNOWLEDGE_BASE)) if args.recursive else [_knowledge_base_path(root)]
    if not paths:
        raise ValueError("No knowledge bases found")
    results = [annotate_apparatus(path) for path in paths]
    _json_line({"libraries": len(results), "affected_libraries": sum(row["tagged_count"] > 0 for row in results),
                "tagged_chunks": sum(row["tagged_count"] for row in results), "results": results}, stdout)
    return 0


def _command_translate_kb(args: argparse.Namespace, stdout: TextIO) -> int:
    from translation.kb_translation import DeepSeekTranslator, LocalTranslator, normalise_corpus_file

    root = Path(args.path).expanduser().resolve()
    paths = (
        sorted(root.rglob(DEFAULT_KNOWLEDGE_BASE))
        if args.recursive and root.is_dir()
        else [_knowledge_base_path(root)]
    )
    if not paths:
        raise ValueError("No knowledge bases found")
    if args.dry_run:
        translator = None
    elif args.provider == "local":
        translator = LocalTranslator(
            api_key_env=args.api_key_env or "LOCAL_LLM_API_KEY",
            base_url=args.api_base or DEFAULT_LOCAL_LLM_API_BASE,
            model=args.model or DEFAULT_LOCAL_LLM_MODEL,
        )
    else:
        translator = DeepSeekTranslator(
            api_key_env=args.api_key_env or "DEEPSEEK_API_KEY",
            base_url=args.api_base or "https://api.deepseek.com",
            model=args.model or DEFAULT_TRANSLATION_MODEL,
        )
    results = [
        normalise_corpus_file(path, translator, batch_chars=args.batch_chars,
                              concurrency=args.concurrency, dry_run=args.dry_run)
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


def _hits_payload(hits: Sequence[Any], *, source_paths=None, default_source=None) -> list[dict[str, Any]]:
    metadata = {}
    rows = []
    for hit in hits:
        source = (source_paths or {}).get(getattr(hit, "book", ""), default_source)
        if source and source not in metadata:
            metadata[source] = load_metadata_sidecar(source)
        book_metadata = metadata.get(source, {}).get(hit.id, {})
        rows.append({
            "id": hit.id,
            "title": hit.title,
            "chapter_id": hit.chapter_id,
            "chapter_order": hit.chapter_order,
            "score": hit.score,
            "retrieval_mode": hit.retrieval_mode,
            "book": getattr(hit, "book", ""),
            "book_title": book_metadata.get("book_title") or getattr(hit, "book", ""),
            "author": book_metadata.get("author", ""),
            "source_path": str(source or ""),
            "duplicate_sources": list(getattr(hit, "duplicate_sources", ())),
            "channels": getattr(hit, "channels", ""),
            "content": hit.content,
        })
    return rows


def _command_retrieve(args: argparse.Namespace, stdout: TextIO) -> int:
    root = Path(args.path).expanduser().resolve()
    knowledge_base_path = _knowledge_base_path(root)
    multi_sources: list[tuple[str, Path]] | None = None
    if not knowledge_base_path.is_file() and root.is_dir():
        discovered = _discover_workspace_knowledge_bases(root)
        if not discovered:
            raise RagFormatError(f"No {DEFAULT_KNOWLEDGE_BASE} found under {root}")
        multi_sources = [(path.parent.relative_to(root).as_posix(), path) for path in discovered]
    # Explicit --mode wins; the legacy --semantic flag keeps its meaning;
    # otherwise default to hybrid ranking per the retrieval plan.
    mode = getattr(args, "mode", None) or ("semantic" if args.semantic else "hybrid")

    if multi_sources is not None:
        if getattr(args, "book", None):
            wanted = [name.casefold() for name in args.book]
            exact_labels = {label.casefold() for label, _ in multi_sources}
            multi_sources = [
                (label, path) for label, path in multi_sources
                if any(label.casefold() == name if name in exact_labels else name in label.casefold()
                       for name in wanted)
            ]
            if not multi_sources:
                raise RagError(f"No workspace matches --book {sorted(args.book)}")
        per_book_cap = max(0, int(getattr(args, "per_book_cap", 3) or 0)) or None
        route_option = getattr(args, "auto_route", None)
        auto_route = False if route_option is None else bool(route_option)
        provider_kwargs = (
            {"api_key_env": args.api_key_env, "base_url": args.base_url}
            if mode in ("semantic", "hybrid")
            else None
        )
        context = retrieve_multi_book(
            multi_sources,
            args.query,
            mode=mode,
            top_k=args.top_k,
            max_chars=args.max_chars,
            candidate_depth=int(getattr(args, "candidate_depth", 30) or 30),
            per_book_cap=per_book_cap,
            apparatus_weight=args.apparatus_weight,
            chapter_ids=set(args.chapter_id) if args.chapter_id else None,
            authors=set(args.author) or None,
            languages=set(args.language) or None,
            auto_route=auto_route,
            provider_kwargs=provider_kwargs,
            strict_hybrid=mode == "hybrid",
        )
        _json_line(
            {
                "query": args.query,
                "scope": "multi-workspace",
                "retrieval_mode": (
                    context.hits[0].retrieval_mode if context.hits else mode
                ),
                "requested_mode": mode,
                "workspaces": context.diagnostics["multi_book"],
                "books": sorted(set(args.book)) if getattr(args, "book", None) else [],
                "routing": {"automatic": auto_route, "inferred_books": []},
                "per_book_cap": per_book_cap,
                "semantic_requested": mode in ("semantic", "hybrid"),
                "semantic_used": bool(context.diagnostics.get("semantic_used")),
                "semantic_error": None,
                "apparatus": context.diagnostics.get("apparatus", {}),
                "hits": _hits_payload(context.hits, source_paths=dict(multi_sources)),
                "context": context.text,
            },
            stdout,
        )
        return 0

    try:
        knowledge_base = RagKnowledgeBase.open(knowledge_base_path)
    except RagFormatError:
        initialize_rag_manifest(knowledge_base_path)
        knowledge_base = RagKnowledgeBase.open(knowledge_base_path)
    provider = (
        _provider_from_manifest(knowledge_base_path, args)
        if mode in ("semantic", "hybrid")
        else None
    )
    per_book_cap = max(0, int(getattr(args, "per_book_cap", 3) or 0)) or None
    inferred_routes = {"book_ids": frozenset(), "authors": frozenset()}
    route_option = getattr(args, "auto_route", None)
    auto_route = True if route_option is None else bool(route_option)
    if auto_route and not args.book and not args.author:
        inferred_routes = knowledge_base.infer_query_routes(args.query)
    filters = {
        "book_ids": (
            set(args.book)
            if getattr(args, "book", None)
            else set(inferred_routes["book_ids"]) or None
        ),
        "authors": set(getattr(args, "author", None) or []) or None,
        "languages": set(getattr(args, "language", None) or []) or None,
    }
    semantic_error: str | None = None
    try:
        retrieve = (
            lambda query, **kwargs: retrieve_hybrid_context(knowledge_base, query, **kwargs)
        ) if mode == "hybrid" else knowledge_base.retrieve_context
        context = retrieve(
            args.query,
            top_k=args.top_k,
            max_chars=args.max_chars,
            chapter_ids=set(args.chapter_id) if args.chapter_id else None,
            embedding_provider=provider,
            mode=mode,
            per_book_cap=per_book_cap,
            candidate_depth=int(getattr(args, "candidate_depth", 30) or 30),
            apparatus_weight=args.apparatus_weight,
            **filters,
        )
    except RagError as exc:
        if mode == "hybrid" or provider is None:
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
            "books": sorted(set(args.book)) if getattr(args, "book", None) else [],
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
            "hits": _hits_payload(context.hits, default_source=knowledge_base_path),
            "context": context.text,
        },
        stdout,
    )
    return 0


def _normalize_chapter_id(title: str, sequence: int) -> str:
    normalized = re.sub(r"\W+", "-", title.casefold()).strip("-")
    digest = hashlib.sha1(f"{sequence}:{title}".encode("utf-8")).hexdigest()[:10]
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
                f"{source.name}:{chapter_id}:{chunk_index}:{chunk}".encode("utf-8")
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

    provider = argparse.ArgumentParser(add_help=False)
    provider.add_argument("--api-key-env", default="ZHIPU_API_KEY")
    provider.add_argument("--base-url", default=None)
    provider.add_argument("--model", default=None)
    provider.add_argument("--dimensions", type=int, default=None)

    register = subparsers.add_parser("register", parents=[provider])
    register.add_argument("path", help="knowledge_base.jsonl path or artifact directory")
    register.add_argument("--batch-size", type=int, default=64)
    register.add_argument("--lexical-only", action="store_true")
    register.add_argument(
        "--allow-foreign",
        action="store_true",
        help=(
            "Register untranslated foreign chunks as-is. The default language "
            "gate refuses them: every database chunk must be Chinese "
            "(reference material stays exempt), mirroring the release gate."
        ),
    )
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
    translate_kb.add_argument(
        "--concurrency",
        type=int,
        default=8,
        help="Parallel translation requests; lower it when the provider rate-limits",
    )
    translate_kb.add_argument(
        "--provider",
        choices=("deepseek", "local"),
        default=os.getenv("TRANSLATION_PROVIDER", "deepseek"),
        help=(
            "Translation backend: deepseek (cloud API) or local "
            "(deploy/local-llm vLLM endpoint, no credential required)."
        ),
    )
    translate_kb.add_argument("--api-key-env", default=None,
                              help="Credential env var (default: DEEPSEEK_API_KEY, or LOCAL_LLM_API_KEY with --provider local)")
    translate_kb.add_argument("--api-base", default=None,
                              help="API base URL (default: https://api.deepseek.com, or the local vLLM endpoint with --provider local)")
    # Pinned to the project-wide translation model. ``kb_translation`` and
    # ``book_pipeline`` both default to this value; hardcoding a different name
    # here silently translated the corpus with a model no other translation path
    # uses, and the resulting chunks carried the wrong ``model`` field in their
    # provenance sidecar.
    translate_kb.add_argument("--model", default=None,
                              help="Model name (default: project translation model for the selected provider)")
    translate_kb.set_defaults(func=_command_translate_kb)

    retrieve = subparsers.add_parser("retrieve", parents=[provider])
    retrieve.add_argument(
        "path",
        help=(
            "knowledge_base.jsonl path, artifact directory, or an outputs root "
            "spanning multiple workspaces (cross-book search)"
        ),
    )
    retrieve.add_argument("query")
    retrieve.add_argument("--semantic", action="store_true", help="Diagnostic semantic-only retrieval (production default: hybrid)")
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
        help=(
            "Restrict retrieval to a book title/id, or to workspace "
            "directories by name in multi-workspace scope (repeatable)."
        ),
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
        help="Route explicit book/author mentions before ranking (default for a single corpus, off for global scope).",
    )
    auto_route.add_argument(
        "--no-auto-route",
        dest="auto_route",
        action="store_false",
        help="Disable automatic query routing.",
    )
    retrieve.set_defaults(auto_route=None)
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
    if stdout is None and hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    stdout = stdout or sys.stdout
    # Secrets live in the repo-local .env; loading it here matches every other
    # CLI entrypoint so the semantic channel does not silently fall back to BM25
    # just because the caller's shell never exported ZHIPU_API_KEY.
    load_env_file(Path(__file__).resolve().parents[1] / ".env")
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
