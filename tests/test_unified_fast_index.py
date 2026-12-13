from __future__ import annotations

import hashlib
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

from translation_agent.knowledge import qa_bundle as qb
from translation_agent.knowledge.unified_fast_index import UnifiedFastIndex


def _make_test_unified_db(db_path: Path, dim: int = 8) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as conn:
        conn.executescript(
            "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
            "CREATE TABLE workspaces (name TEXT PRIMARY KEY, chapter_count INTEGER, reader_chunks INTEGER,"
            " page_chunks INTEGER, archive_chunks INTEGER, asset_count INTEGER, report_status TEXT);"
            "CREATE TABLE chunks (seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL, workspace TEXT NOT NULL,"
            " kind TEXT NOT NULL, chapter_id TEXT NOT NULL, chapter_order INTEGER NOT NULL, title TEXT NOT NULL,"
            " content TEXT NOT NULL, content_sha256 TEXT NOT NULL, source_path TEXT NOT NULL,"
            " source_row_id TEXT NOT NULL, source_metadata TEXT NOT NULL, apparatus_weight REAL NOT NULL);"
            "CREATE TABLE chunk_vectors (content_sha256 TEXT NOT NULL, provider TEXT NOT NULL,"
            " model TEXT NOT NULL, dimensions INTEGER NOT NULL, vector BLOB NOT NULL);"
            "CREATE VIRTUAL TABLE reader_fts USING fts5(title, content, content='');"
        )
        conn.execute("INSERT INTO meta VALUES ('vector_dimensions', ?)", (str(dim),))
        conn.execute("INSERT INTO meta VALUES ('search_normalization', 'nfkc+t2s')")
        rows = [
            (
                "ch-hegel-1",
                "法哲学原理",
                "knowledge_base",
                "pref-1",
                1,
                "序言",
                "当哲学把它的灰色绘成灰色的时候，这一生活形态就变老了。密纳发的猫头鹰要等黄昏到来，才会起飞。",
                1.0,
                np.array([1.0, 0.2, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0], dtype=np.float32),
            ),
            (
                "ch-hegel-2",
                "法哲学原理",
                "knowledge_base",
                "pref-2",
                2,
                "序言二",
                "哲学作为有关世界的思想，要在现实完成其自身之后才会出现，这就是黄昏降临时事后反思的智慧。",
                1.0,
                np.array([0.98, 0.22, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0], dtype=np.float32),
            ),
            (
                "ch-kant-1",
                "纯粹理性批判 (康德)",
                "knowledge_base",
                "td-1",
                1,
                "先验分析论",
                "我思之伴随于我所有一切表象，必为可能之事。此种纯粹统觉，又名之为本源的统觉。",
                1.0,
                np.array([0.0, 0.0, 1.0, 0.1, 0.0, 0.0, 0.0, 0.0], dtype=np.float32),
            ),
        ]
        for seq_i, (cid, ws, kind, chid, cord, title, content, aw, vec) in enumerate(rows, 1):
            sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
            nrm = vec / np.linalg.norm(vec)
            conn.execute("INSERT OR IGNORE INTO workspaces VALUES (?, 1, 1, 0, 0, 0, 'passed')", (ws,))
            conn.execute(
                "INSERT INTO chunks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (seq_i, cid, ws, kind, chid, cord, title, content, sha, "kb.jsonl", cid, "{}", aw),
            )
            conn.execute(
                "INSERT INTO chunk_vectors VALUES (?, 'mistral', 'mistral/mistral-embed', ?, ?)",
                (sha, dim, nrm.astype("<f4").tobytes()),
            )
            conn.execute("INSERT INTO reader_fts(rowid, title, content) VALUES (?, ?, ?)", (seq_i, title, content))
        conn.commit()


class UnifiedFastIndexTests(unittest.TestCase):
    def test_append_books_preserves_vector_search_and_matches_full_build(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db = root / "books.sqlite3"
            _make_test_unified_db(db)
            cache = root / "cache"
            mirror = qb.CloudMirrorCache(cache_dir=cache)
            options = dict(unified_db=db, mirror_db=mirror.db_path, ledger_path=root / "missing")
            first = UnifiedFastIndex.open_or_build(cache_dir=cache, prefer_ram_vecs=False, **options)
            second = UnifiedFastIndex.open_or_build(cache_dir=cache, **options)
            self.addCleanup(first.close)
            self.addCleanup(second.close)
            vec_stamp = first.vec_path.stat().st_mtime_ns
            sample = {"id": "kb-book-1", "title": "《雨水》· 概览",
                      "content": "[书名] 雨水\n[全文 Artifact] src_rain\n黄昏雨水浇灌大地"}
            extra = {"id": "kb-sec-1-001", "title": "《雨水》· 降水",
                     "content": "[书名] 雨水\n[章节] 降水\n[全文 Artifact] src_rain\n灰色积云与雨水降落"}
            other = {"id": "kb-book-2", "title": "《风》· 概览",
                     "content": "[书名] 风\n[全文 Artifact] src_wind\n春风拂面，白云飘动。"}
            with patch.object(UnifiedFastIndex, "_build", side_effect=AssertionError("unexpected full rebuild")):
                mirror.upsert_cards([sample, extra])
                self.assertEqual(first.ensure_current()["cards"], 2)
                self.assertEqual(second.catalog("雨水")[0]["source_ids"], "src_rain")
                mirror.upsert_cards([other])
                self.assertEqual(second.ensure_current()["cards"], 3)
                self.assertEqual(first.ensure_current()["books"], 4)
                self.assertEqual(first.vec_path.stat().st_mtime_ns, vec_stamp)
                fingerprint = first.stats()["source_fp"]
                mirror.upsert_cards([sample, extra, other])
                self.assertEqual(first.ensure_current()["source_fp"], fingerprint)
                first.close()
                first.ensure_current()
            rebuilt = UnifiedFastIndex.open_or_build(cache_dir=root / "rebuilt", **options)
            self.addCleanup(rebuilt.close)
            self.assertEqual(first.stats()["total_docs"], rebuilt.stats()["total_docs"])
            for query in ("雨水", "春风", "灰色", "先验统觉", "黄昏"):
                self.assertEqual(first.batch_search([query], per_query=3), rebuilt.batch_search([query], per_query=3))
            class Embedding:
                provider_name = "test"
                model = "mock"

                def embed_query(self, query):
                    return [1., .2, 0., 0., 0., 0., 0., 0.]

            hits = second.search_detailed("unseen", top_k=1, embedding_provider=Embedding())
            self.assertEqual(hits[0].hit.id, "ch-hegel-1")
            with patch.object(first, "_build", wraps=first._build) as build:
                mirror.upsert_cards([{**sample, "content": sample["content"].replace("黄昏", "清晨")}])
                self.assertEqual(first.batch_search(["清晨"])[0]["id"], "kb-book-1")
                build.assert_called_once()
                self.assertEqual(second.batch_search(["清晨"])[0]["id"], "kb-book-1")

    def test_legacy_or_changed_base_requires_full_rebuild(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db = root / "source.db"
            _make_test_unified_db(db)
            mirror = qb.CloudMirrorCache(cache_dir=root)
            index = UnifiedFastIndex.open_or_build(cache_dir=root, unified_db=db, ledger_path=root / "missing")
            index.close()
            with sqlite3.connect(index.db_path) as conn:
                conn.execute("DELETE FROM meta WHERE key='base_fp'")
            mirror.upsert_cards([{"id": "new", "title": "文集", "content": "[书名] 文集\n短文"}])
            with patch.object(index, "_build", wraps=index._build) as build:
                index.ensure_current()
                build.assert_called_once()
                db.touch()
                index.ensure_current()
                self.assertEqual(build.call_count, 2)
            index.close()
