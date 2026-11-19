from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path
from typing import Sequence
from unittest.mock import patch

from ingestion.book_pipeline import write_knowledge_base
from knowledge import rag_knowledge_base as rag
from knowledge.knowledge_base_cli import main
from knowledge.rag_knowledge_base import metadata_sidecar_path_for, vector_index_path_for


ROWS = [
    {
        "id": "a" * 40,
        "title": "量子理论",
        "chapter_id": "chapter-1",
        "chapter_order": 1,
        "content": "量子叠加描述微观系统。",
    },
    {
        "id": "b" * 40,
        "title": "历史方法",
        "chapter_id": "chapter-2",
        "chapter_order": 2,
        "content": "历史研究依赖档案互证。",
    },
]


class FakeZhipuProvider:
    provider_name = "zhipu"
    model = "embedding-3"

    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs

    @staticmethod
    def _vector(text: str) -> list[float]:
        return [float(text.count("量子")), float(text.count("历史")), 1.0]

    def embed_documents(self, texts: Sequence[str]) -> Sequence[Sequence[float]]:
        return [self._vector(text) for text in texts]

    def embed_query(self, text: str) -> Sequence[float]:
        return self._vector(text)


class MissingKeyProvider(FakeZhipuProvider):
    def embed_query(self, text: str) -> Sequence[float]:
        raise RuntimeError("missing key")


def _json(stdout: io.StringIO) -> dict[str, object]:
    lines = [line for line in stdout.getvalue().splitlines() if line.strip()]
    return json.loads(lines[-1])


class KnowledgeBaseCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.root = Path(self.tempdir.name)
        self.output = self.root / "book"
        self.kb = self.output / "knowledge_base.jsonl"
        write_knowledge_base(self.kb, ROWS)

    def test_global_hybrid_is_one_entrypoint_with_book_sources_and_partial_coverage(self) -> None:
        other = self.root / "unindexed" / "knowledge_base.jsonl"
        write_knowledge_base(other, ROWS)
        with patch("knowledge.knowledge_base_cli.ZhipuEmbeddingProvider", FakeZhipuProvider):
            self.assertEqual(main(["register", str(self.output)], io.StringIO()), 0)
        metadata_sidecar_path_for(self.kb).write_text(
            json.dumps({"id": "a" * 40, "book_title": "量子理论入门", "author": "测试作者"},
                       ensure_ascii=False) + "\n", encoding="utf-8",
        )
        with patch("knowledge.rag_knowledge_base.ZhipuEmbeddingProvider", FakeZhipuProvider):
            stdout = io.StringIO()
            self.assertEqual(main(["retrieve", str(self.root), "量子", "--mode", "hybrid"], stdout), 0)
            payload = _json(stdout)
            self.assertFalse(payload["routing"]["automatic"])
            self.assertTrue(all(hit["retrieval_mode"] == "hybrid" for hit in payload["hits"]))
            hit = payload["hits"][0]
            self.assertEqual(hit["book"], "book")
            self.assertEqual(hit["book_title"], "量子理论入门")
            self.assertEqual(hit["author"], "测试作者")
            self.assertEqual(hit["source_path"], str(self.kb.resolve()))
            self.assertTrue(payload["workspaces"]["partial_coverage"])
            self.assertEqual(payload["workspaces"]["lexical_only"], ["unindexed"])
            self.assertEqual(payload["workspaces"]["workspaces_searched"], ["book"])

            narrowed = io.StringIO()
            self.assertEqual(main(["retrieve", str(self.root), "量子", "--mode", "hybrid",
                                   "--no-auto-route", "--book", "book"], narrowed), 0)
            self.assertEqual(_json(narrowed)["workspaces"]["workspaces_searched"], ["book"])
            self.assertFalse(_json(narrowed)["workspaces"]["partial_coverage"])

    def test_global_hybrid_keeps_nested_book_sources_distinct_and_exact_filter(self) -> None:
        nested = self.root / "other" / "book" / "knowledge_base.jsonl"
        write_knowledge_base(nested, ROWS)
        with patch("knowledge.knowledge_base_cli.ZhipuEmbeddingProvider", FakeZhipuProvider):
            main(["register", str(self.kb)], io.StringIO())
            main(["register", str(nested)], io.StringIO())
        with patch("knowledge.rag_knowledge_base.ZhipuEmbeddingProvider", FakeZhipuProvider):
            stdout = io.StringIO()
            main(["retrieve", str(self.root), "量子", "--mode", "hybrid"], stdout)
            payload = _json(stdout)
            self.assertEqual(payload["workspaces"]["workspaces_searched"], ["book", "other/book"])
            self.assertEqual(payload["hits"][0]["source_path"], str(self.kb.resolve()))
            self.assertTrue(any(source.startswith("other/book/")
                                for source in payload["hits"][0]["duplicate_sources"]))
            narrowed = io.StringIO()
            main(["retrieve", str(self.root), "量子", "--mode", "hybrid", "--book", "book"], narrowed)
            self.assertEqual(_json(narrowed)["workspaces"]["workspaces_searched"], ["book"])

    def test_evaluate_runs_lexical_cases_and_writes_report(self) -> None:
        cases = self.root / "cases.jsonl"
        cases.write_text(
            "\n".join(
                json.dumps(entry, ensure_ascii=False)
                for entry in (
                    {
                        "id": "q1",
                        "query": "量子叠加",
                        "category": "terminology",
                        "relevant_ids": ["a" * 40],
                        "evidence_substrings": ["量子叠加"],
                        "source_corpus": str(self.kb),
                    },
                    {
                        "id": "q2",
                        "query": "板块构造",
                        "category": "unanswerable",
                        "unanswerable": True,
                        "source_corpus": str(self.kb),
                    },
                )
            )
            + "\n",
            encoding="utf-8",
        )
        report = self.root / "report.json"
        stdout = io.StringIO()

        code = main(
            [
                "evaluate",
                str(cases),
                "--mode",
                "lexical",
                "--output",
                str(report),
            ],
            stdout,
        )

        self.assertEqual(code, 0)
        summary = _json(stdout)
        self.assertEqual(summary["answerable"], 1)
        self.assertEqual(summary["unanswerable"], 1)
        self.assertEqual(summary["final_hit_at_k"], 1.0)
        saved = json.loads(report.read_text(encoding="utf-8"))
        self.assertEqual(saved["mode"], "lexical")
        self.assertEqual(len(saved["queries"]), 2)

    def test_evaluate_hybrid_uses_provider_and_reranker(self) -> None:
        cases = self.root / "cases.jsonl"
        cases.write_text(
            json.dumps(
                {
                    "id": "q1",
                    "query": "量子叠加",
                    "category": "terminology",
                    "relevant_ids": ["a" * 40],
                    "evidence_substrings": ["量子叠加"],
                    "source_corpus": str(self.kb),
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        reranker_calls: list[tuple[str, tuple]] = []

        class FakeReranker:
            def rerank(self, query: str, hits: Sequence[object]) -> Sequence[object]:
                reranker_calls.append((query, tuple(hits)))
                return list(hits)

        import knowledge.rag_reranking as rag_reranking

        with (
            patch("knowledge.knowledge_base_cli.ZhipuEmbeddingProvider", FakeZhipuProvider),
            patch.object(rag_reranking, "OpenAICompatibleReranker", return_value=FakeReranker()),
        ):
            stdout = io.StringIO()
            code = main(
                [
                    "evaluate",
                    str(cases),
                    "--mode",
                    "hybrid",
                    "--rerank",
                    "--rerank-model",
                    "test-reranker",
                ],
                stdout,
            )

        self.assertEqual(code, 0)
        self.assertGreaterEqual(len(reranker_calls), 1)

    def test_evaluate_rejects_rerank_without_model(self) -> None:
        cases = self.root / "cases.jsonl"
        cases.write_text(
            json.dumps(
                {"id": "q1", "query": "量子", "source_corpus": str(self.kb)},
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        with self.assertRaises(SystemExit):
            main(["evaluate", str(cases), "--rerank"], io.StringIO())

    def test_register_builds_zhipu_embedding_index_without_network(self) -> None:
        stdout = io.StringIO()

        with patch("knowledge.knowledge_base_cli.ZhipuEmbeddingProvider", FakeZhipuProvider):
            code = main(["register", str(self.output), "--dimensions", "2048"], stdout)

        payload = _json(stdout)
        self.assertEqual(code, 0)
        self.assertTrue(vector_index_path_for(self.kb).is_file())
        self.assertEqual(payload["embedding"]["status"], "ready")
        self.assertEqual(payload["registered"]["provider"], "zhipu")

    def test_repeat_register_reuses_validated_vectors_and_checks_final_files(self) -> None:
        initial, repeated = io.StringIO(), io.StringIO()
        with patch("knowledge.knowledge_base_cli.ZhipuEmbeddingProvider", FakeZhipuProvider):
            self.assertEqual(main(["register", str(self.output)], initial), 0)
            with (
                patch.object(FakeZhipuProvider, "embed_documents", side_effect=AssertionError),
                patch.object(rag, "_load_embedding_index", wraps=rag._load_embedding_index) as reads,
            ):
                self.assertEqual(main(["register", str(self.output)], repeated), 0)
        self.assertEqual(_json(initial), _json(repeated))
        self.assertLessEqual(reads.call_count, 2)
        self.assertTrue(reads.call_args_list)
        for request in reads.call_args_list:
            self.assertTrue(request.kwargs["expected_index_sha256"])

    def test_register_refuses_untranslated_foreign_chunks(self) -> None:
        foreign = [
            *ROWS,
            {
                "id": "c" * 40,
                "title": "意識と自然",
                "chapter_id": "chapter-3",
                "chapter_order": 3,
                "content": "意識は自然に対してどこまで内在するのか。この問いを扱う。",
            },
        ]
        write_knowledge_base(self.kb, foreign)
        stdout = io.StringIO()

        with patch("knowledge.knowledge_base_cli.ZhipuEmbeddingProvider", FakeZhipuProvider):
            code = main(["register", str(self.output)], stdout)

        payload = _json(stdout)
        self.assertEqual(code, 1)
        self.assertEqual(payload["error"], "foreign_language_gate")
        self.assertEqual(payload["language_gate"]["pending_count"], 1)
        self.assertIn("ja", payload["language_gate"]["languages"])

    def test_register_allow_foreign_indexes_untranslated_corpus(self) -> None:
        foreign = [
            {
                "id": "c" * 40,
                "title": "意識と自然",
                "chapter_id": "chapter-3",
                "chapter_order": 3,
                "content": "意識は自然に対してどこまで内在するのか。この問いを扱う。",
            },
        ]
        write_knowledge_base(self.kb, foreign)
        stdout = io.StringIO()

        with patch("knowledge.knowledge_base_cli.ZhipuEmbeddingProvider", FakeZhipuProvider):
            code = main(["register", str(self.output), "--allow-foreign"], stdout)

        payload = _json(stdout)
        self.assertEqual(code, 0)
        self.assertEqual(payload["language_gate"]["pending_count"], 1)
        self.assertTrue(vector_index_path_for(self.kb).is_file())

    def test_retrieve_uses_semantic_when_requested_and_index_ready(self) -> None:
        with patch("knowledge.knowledge_base_cli.ZhipuEmbeddingProvider", FakeZhipuProvider):
            self.assertEqual(main(["register", str(self.output)], io.StringIO()), 0)
            stdout = io.StringIO()
            code = main(
                ["retrieve", str(self.output), "量子问题", "--semantic", "--top-k", "1"],
                stdout,
            )

        payload = _json(stdout)
        self.assertEqual(code, 0)
        self.assertTrue(payload["semantic_used"])
        self.assertEqual(payload["retrieval_mode"], "semantic")
        self.assertEqual(payload["hits"][0]["id"], "a" * 40)

    def test_retrieve_falls_back_to_lexical_when_semantic_is_not_ready(self) -> None:
        stdout = io.StringIO()

        code = main(
            ["retrieve", str(self.output), "历史档案", "--semantic", "--top-k", "1"],
            stdout,
        )

        payload = _json(stdout)
        self.assertEqual(code, 0)
        self.assertFalse(payload["semantic_used"])
        self.assertEqual(payload["retrieval_mode"], "lexical")
        self.assertEqual(payload["hits"][0]["id"], "b" * 40)

    def test_retrieve_falls_back_to_lexical_when_query_provider_fails(self) -> None:
        with patch("knowledge.knowledge_base_cli.ZhipuEmbeddingProvider", FakeZhipuProvider):
            self.assertEqual(main(["register", str(self.output)], io.StringIO()), 0)
        stdout = io.StringIO()

        with patch("knowledge.knowledge_base_cli.ZhipuEmbeddingProvider", MissingKeyProvider):
            code = main(
                ["retrieve", str(self.output), "历史档案", "--semantic", "--top-k", "1"],
                stdout,
            )

        payload = _json(stdout)
        self.assertEqual(code, 0)
        self.assertFalse(payload["semantic_used"])
        self.assertEqual(payload["retrieval_mode"], "lexical")
        self.assertIn("missing key", payload["semantic_error"])

    def test_status_reports_current_manifest_and_embedding_state(self) -> None:
        stdout = io.StringIO()

        code = main(["status", str(self.output)], stdout)

        payload = _json(stdout)
        self.assertEqual(code, 0)
        self.assertTrue(payload["current"])
        self.assertEqual(payload["chunk_count"], 2)
        self.assertEqual(payload["embedding"]["status"], "awaiting_provider")
        self.assertFalse(payload["metadata"]["exists"])
        self.assertEqual(payload["metadata"]["coverage"], 0.0)

    def test_status_reports_metadata_coverage(self) -> None:
        metadata_sidecar_path_for(self.kb).write_text(
            json.dumps(
                {
                    "id": "a" * 40,
                    "book_id": "book-japan",
                    "book_title": "日本的思想",
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        stdout = io.StringIO()

        code = main(["status", str(self.output)], stdout)

        payload = _json(stdout)
        self.assertEqual(code, 0)
        self.assertTrue(payload["metadata"]["exists"])
        self.assertEqual(payload["metadata"]["row_count"], 1)
        self.assertEqual(payload["metadata"]["coverage"], 0.5)

    def test_retrieve_auto_routes_explicit_book_mention(self) -> None:
        sidecar = metadata_sidecar_path_for(self.kb)
        sidecar.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "id": "a" * 40,
                            "book_id": "book-japan",
                            "book_title": "日本的思想",
                            "author": "丸山真男",
                            "language": "zh",
                        },
                        ensure_ascii=False,
                    ),
                    json.dumps(
                        {
                            "id": "b" * 40,
                            "book_id": "book-history",
                            "book_title": "历史方法论",
                            "author": "作者乙",
                            "language": "zh",
                        },
                        ensure_ascii=False,
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        stdout = io.StringIO()

        code = main(
            [
                "retrieve",
                str(self.output),
                "丸山真男如何理解日本思想中的量子理论",
                "--mode",
                "lexical",
                "--top-k",
                "2",
            ],
            stdout,
        )

        payload = _json(stdout)
        self.assertEqual(code, 0)
        self.assertEqual(payload["routing"]["inferred_books"], ["日本的思想"])
        self.assertEqual(payload["routing"]["matched_authors"], ["丸山真男"])
        self.assertEqual([hit["id"] for hit in payload["hits"]], ["a" * 40])

    def test_derive_docx_creates_artifact_directory_and_jsonl(self) -> None:
        from docx import Document

        docx_path = self.root / "source.docx"
        document = Document()
        document.add_heading("第一章", level=1)
        document.add_paragraph("第一章正文。")
        document.add_heading("第二章", level=1)
        document.add_paragraph("第二章正文。")
        document.save(docx_path)
        stdout = io.StringIO()

        code = main(["derive-docx", str(docx_path)], stdout)

        payload = _json(stdout)
        derived = self.root / "source" / "knowledge_base.jsonl"
        self.assertEqual(code, 0)
        self.assertTrue(derived.is_file())
        self.assertEqual(payload["chunk_count"], 2)
        self.assertEqual(payload["derived_from"], str(docx_path.resolve()))

    def test_derive_docx_fails_without_heading_contract(self) -> None:
        from docx import Document

        docx_path = self.root / "flat.docx"
        document = Document()
        document.add_paragraph("没有标题结构。")
        document.save(docx_path)
        stdout = io.StringIO()

        code = main(["derive-docx", str(docx_path)], stdout)

        payload = _json(stdout)
        self.assertEqual(code, 1)
        self.assertEqual(payload["error"], "RuntimeError")
        self.assertIn("Heading 1", payload["message"])


if __name__ == "__main__":
    unittest.main()
