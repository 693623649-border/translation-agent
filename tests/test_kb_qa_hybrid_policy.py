"""Offline policy regression tests; never call an embedding service."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from tools.kb_qa_plugin import kb_qa as qa


class HybridPolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "index.sqlite"
        self.db.touch()
        self.row = dict(id="fts", workspace="book", title="chapter", excerpt="量子发现片段",
                        score=1, chapter_order=1, report_status="passed", source_path="source")
        self.hit = dict(id="hybrid", workspace="book", book="book", title="chapter",
                        content="量子正文证据", score=1, channels="lexical,semantic", stage="deep")
        self.report = dict(hits=[self.hit], diagnostics={"used_mode": "hybrid"})

    def run_ask(self, report=None, **kwargs):
        with patch.object(qa, "_load_global_module", return_value=SimpleNamespace(search=lambda *a, **k: [self.row])), \
             patch.object(qa, "shelf", return_value={"shelf": []}), \
             patch.object(qa, "resolve_workspace", return_value=Path(self.tmp.name)), \
             patch.object(qa, "_deep_search", side_effect=report if isinstance(report, Exception) else None,
                          return_value=report or self.report):
            return qa.ask("量子", db=self.db, outputs=self.tmp.name, **kwargs)

    def test_discovery_never_enters_formal_evidence(self):
        result = self.run_ask()
        self.assertEqual([h["id"] for h in result["hits"]], ["hybrid"])
        self.assertNotIn("发现片段", result["context"])
        self.assertEqual(result["discovery"][0]["id"], "fts")
        self.assertEqual(result["diagnostics"]["effective_mode"], "hybrid")

    def test_failures_are_unavailable_not_fts_answers(self):
        with self.assertRaisesRegex(qa.CorpusError, "hybrid unavailable"):
            self.run_ask(qa.CorpusError("missing vectors"))

    def test_empty_success_differs_from_unavailable(self):
        result = self.run_ask(dict(hits=[], diagnostics={"used_mode": "hybrid"}))
        self.assertEqual(result["hits"], [])
        self.assertEqual(result["diagnostics"]["effective_mode"], "hybrid")

    def test_explicit_diagnostic_flags(self):
        result = self.run_ask(semantic=False, deep=False)
        self.assertTrue(result["diagnostics"]["diagnostic_only"])
        self.assertEqual(result["diagnostics"]["effective_mode"], "lexical")
        self.assertEqual(result["diagnostics"]["requested_mode"], "lexical")

    def test_reader_scope_required(self):
        with self.assertRaisesRegex(ValueError, "reader"):
            qa.ask("量子", scope="pages")

    def test_evidence_gate_and_budget_remain(self):
        hit = dict(self.hit, title="unmatched", content="毫不相关")
        result = self.run_ask(dict(hits=[hit], diagnostics={"used_mode": "hybrid"}))
        self.assertEqual(result["hits"], [])
        self.assertEqual(result["diagnostics"]["deep_rejected_ids"], ["hybrid"])
        hits, dropped = qa._apply_budget([dict(self.hit, content="证" * 900),
                                          dict(self.hit, id="second", content="据" * 900)],
                                         max_chars=1000, hit_chars=700)
        self.assertEqual(dropped, ["second"])
        self.assertTrue(hits[0]["truncated"])
        self.assertEqual(hits[0]["id"], "hybrid")

    def test_partial_coverage_keeps_successful_hybrid(self):
        rows = [self.row, dict(self.row, workspace="missing")]
        with patch.object(qa, "_load_global_module", return_value=SimpleNamespace(search=lambda *a, **k: rows)), \
             patch.object(qa, "shelf", return_value={"shelf": []}), \
             patch.object(qa, "resolve_workspace", return_value=Path(self.tmp.name)), \
             patch.object(qa, "_deep_search", side_effect=[self.report, qa.CorpusError("no vectors")]):
            result = qa.ask("量子", db=self.db, outputs=self.tmp.name)
        self.assertTrue(result["diagnostics"]["partial_coverage"])
        self.assertEqual(result["diagnostics"]["effective_mode"], "hybrid")
        self.assertEqual([h["id"] for h in result["hits"]], ["hybrid"])

    def test_real_rrf_with_fake_provider_and_embedding_failure(self):
        from ingestion.book_pipeline import write_knowledge_base
        from knowledge.rag_knowledge_base import build_embedding_index, RagProviderError
        from tests.test_rag_knowledge_base import FakeEmbeddingProvider, ROWS
        path = Path(self.tmp.name) / "knowledge_base.jsonl"
        write_knowledge_base(path, ROWS)
        provider = FakeEmbeddingProvider()
        build_embedding_index(path, provider)
        with patch("knowledge.knowledge_base_cli._provider_from_manifest", return_value=provider):
            result = qa._deep_search(path.parent, "量子", top_k=2, max_chars=2000,
                                     semantic=True, apparatus_weight=None)
            self.assertEqual(result["diagnostics"]["effective_mode"], "hybrid")
            self.assertTrue(any("lexical" in h["channels"] and "semantic" in h["channels"]
                                for h in result["hits"]))
            self.assertTrue(result["context"])
            with patch.object(provider, "embed_query", side_effect=RagProviderError("offline failure")):
                with self.assertRaisesRegex(qa.CorpusError, "offline failure"):
                    qa._deep_search(path.parent, "量子", top_k=2, max_chars=2000,
                                    semantic=True, apparatus_weight=None)

    def test_deep_missing_provider_cannot_claim_hybrid(self):
        from knowledge.rag_knowledge_base import RagKnowledgeBase
        base = Path(self.tmp.name)
        path = base / "knowledge_base.jsonl"
        path.touch()
        with patch("knowledge.knowledge_base_cli._knowledge_base_path", return_value=path), \
             patch.object(RagKnowledgeBase, "open", return_value=SimpleNamespace(embedding_ready=False)), \
             patch("knowledge.knowledge_base_cli._provider_from_manifest", return_value=None):
            with self.assertRaisesRegex(qa.CorpusError, "hybrid unavailable"):
                qa._deep_search(base, "量子", top_k=3, max_chars=100, semantic=True, apparatus_weight=None)

    def test_provider_from_manifest_uses_already_validated_snapshot(self):
        from knowledge import knowledge_base_cli

        manifest = {
            "retrieval": {
                "embedding": {
                    "status": "ready",
                    "provider": "zhipu",
                    "model": "embedding-3",
                    "dimensions": 512,
                }
            }
        }
        args = SimpleNamespace(
            api_key_env="ZHIPU_API_KEY",
            base_url="https://example.invalid/",
            model="embedding-3",
            dimensions=2048,
        )
        with patch.object(
            knowledge_base_cli,
            "read_rag_manifest",
            side_effect=AssertionError("validated manifest must be reused"),
        ):
            provider = knowledge_base_cli._provider_from_manifest(
                Path(self.tmp.name) / "knowledge_base.jsonl",
                args,
                manifest=manifest,
            )
        self.assertIsNotNone(provider)
        self.assertEqual(provider.dimensions, 512)

    def test_merge_hits_ranks_deep_scores_descending_and_keeps_discovery_order(self):
        global_hits = [
            dict(self.row, id="discovery-first", score=100.0, stage="discovery"),
            dict(self.row, id="discovery-second", score=200.0, stage="discovery"),
        ]
        deep_hits = [
            dict(self.hit, id="deep-weak", score=0.0164, chapter_order=2),
            dict(self.hit, id="deep-strong", score=0.0328, chapter_order=1),
        ]
        merged = qa.merge_hits(global_hits, deep_hits, limit=4)
        self.assertEqual(
            [hit["id"] for hit in merged],
            ["deep-strong", "deep-weak", "discovery-first", "discovery-second"],
        )

    def test_candidate_books_share_query_embedding(self):
        from ingestion.book_pipeline import write_knowledge_base
        from knowledge.rag_knowledge_base import build_embedding_index
        from tests.test_rag_knowledge_base import FakeEmbeddingProvider, ROWS

        class CountingProvider(FakeEmbeddingProvider):
            dimensions = 3

            def __init__(self):
                super().__init__()
                self.query_calls = 0

            def embed_query(self, text):
                self.query_calls += 1
                return super().embed_query(text)

        provider = CountingProvider()
        root = Path(self.tmp.name)
        workspaces = []
        discovery_rows = []
        for name in ("book-one", "book-two"):
            directory = root / name
            directory.mkdir()
            path = directory / "knowledge_base.jsonl"
            write_knowledge_base(path, ROWS)
            build_embedding_index(path, provider)
            workspaces.append(name)
            discovery_rows.append(
                dict(
                    self.row,
                    id="a" * 40,
                    workspace=name,
                    title="量子理论",
                    excerpt="量子叠加",
                )
            )

        module = SimpleNamespace(search=lambda *args, **kwargs: discovery_rows)
        with patch.object(qa, "_load_global_module", return_value=module), \
             patch.object(qa, "shelf", return_value={"shelf": []}), \
             patch.object(
                 qa,
                 "resolve_workspace",
                 side_effect=lambda name, _root: root / name,
             ), \
             patch(
                 "knowledge.knowledge_base_cli._provider_from_manifest",
                 return_value=provider,
             ):
            result = qa.ask(
                "量子",
                db=self.db,
                outputs=root,
                limit=2,
                max_chars=5000,
                deep_books=2,
            )

        self.assertEqual(provider.query_calls, 1)
        self.assertEqual(set(result["diagnostics"]["deep_books"]), set(workspaces))
        self.assertTrue(result["hits"])

    def test_scoped_formal_hybrid_skips_shelf_and_global_discovery(self):
        module = SimpleNamespace(
            search=lambda *args, **kwargs: self.fail("global discovery must be skipped")
        )
        with patch.object(qa, "_load_global_module", return_value=module), \
             patch.object(
                 qa,
                 "shelf",
                 side_effect=AssertionError("shelf must be skipped"),
             ), \
             patch.object(
                 qa,
                 "resolve_workspace",
                 return_value=Path(self.tmp.name),
             ), \
             patch.object(qa, "_deep_search", return_value=self.report):
            result = qa.ask(
                "量子",
                workspace="book",
                db=self.db,
                outputs=self.tmp.name,
            )
        self.assertEqual(result["diagnostics"]["discovery_skipped"], "workspace_scope")
        self.assertEqual([hit["id"] for hit in result["hits"]], ["hybrid"])

    def test_shelf_skips_integrity_scan(self):
        captured = {}

        def status(_path, *, check_integrity=True):
            captured["check_integrity"] = check_integrity
            return {
                "database": str(self.db),
                "workspace_count": 1,
                "chunks_by_kind": {},
                "integrity": "not_checked",
                "workspaces": [
                    {
                        "name": "book",
                        "reader_chunks": 1,
                        "page_chunks": 0,
                        "archive_chunks": 0,
                        "report_status": "missing",
                    }
                ],
            }

        with patch.object(
            qa,
            "_load_global_module",
            return_value=SimpleNamespace(status=status),
        ):
            result = qa.shelf(limit=10, db=self.db)

        self.assertFalse(captured["check_integrity"])
        self.assertEqual(result["global"]["integrity"], "not_checked")
        self.assertEqual(result["shelf"][0]["workspace"], "book")

    def test_load_global_module_real_import(self):
        mod = qa._load_global_module()
        self.assertIsNotNone(mod)
        self.assertTrue(hasattr(mod, "search"))
        self.assertTrue(hasattr(mod, "status"))


if __name__ == "__main__":
    unittest.main()
