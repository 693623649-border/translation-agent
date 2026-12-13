from __future__ import annotations

import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from translation_agent.knowledge import nmem_kb_sync as cloud
from translation_agent.pipeline.book_pipeline import write_knowledge_base

SAMPLE_ROW = {
    "id": "a" * 40,
    "title": "第一章 导论",
    "chapter_id": "ch1",
    "chapter_order": 1,
    "content": "这是关于马克思主义与后现代批评方法的第一章中文正文讨论，包含充足中文语义段落。",
}


class _FakeNmemCloud:

    def __init__(self, *, corrupt_sha: bool = False, wrong_space: bool = False, fail_state: str | None = None, drop_mem_digest: bool = False) -> None:
        self.sources: dict[str, dict] = {}
        self.documents: dict[str, str] = {}
        self.memories: dict[str, dict] = {}
        self.calls: list[list[str]] = []
        self._counter = 0
        self.corrupt_sha = corrupt_sha
        self.corrupt_size = False
        self.truncate_list = False
        self.pending_once = False
        self.wrong_space = wrong_space
        self.fail_state = fail_state
        self.drop_mem_digest = drop_mem_digest

    def __call__(self, args, *, stdin_text=None, retries=5, timeout=120.0):
        argv = list(args)
        self.calls.append(argv)
        if argv[:2] == ["library", "list"]:
            limit = int(argv[argv.index("--limit") + 1])
            if limit < 1 or limit > 200:
                raise RuntimeError("/sources returned 400: limit must be in [1, 200]")
            space = argv[argv.index("--space-id") + 1]
            items = [s for s in self.sources.values() if s["space_id"] == space][:limit]
            return {"sources": [] if self.truncate_list else items, "total": len(items)}

        if argv[:2] == ["library", "search"]:
            return {"results": [
                {"source_id": item["id"], "title": item["original_name"]}
                for item in self.sources.values()
            ]}

        if argv[:2] == ["library", "add"]:
            space = argv[argv.index("--space-id") + 1]
            fpath = Path(argv[-1])
            raw_bytes = fpath.read_bytes()
            if b"\r\n" in raw_bytes:
                raise AssertionError("Expected LF-normalized Markdown")
            self._counter += 1
            sid = f"src_{self._counter:08x}"
            self.documents[sid] = raw_bytes.decode()
            digest = ("0" * 64) if self.corrupt_sha else hashlib.sha256(raw_bytes).hexdigest()
            state = self.fail_state or "indexed"
            self.sources[sid] = {
                "id": sid,
                "source_type": "file",
                "original_name": fpath.name,
                "sha256": digest,
                "size_bytes": len(raw_bytes),
                "space_id": "wrong-space" if self.wrong_space else space,
                "lifecycle_state": state,
                "chunk_count": 4,
                "error_message": "",
                "index_repair_needed": False,
            }
            return {"source_id": sid, "id": sid}

        if argv[:2] == ["library", "show"]:
            sid = argv[2]
            source = dict(self.sources[sid])
            if self.pending_once and (not self.truncate_list or sum(
                call[:2] == ["library", "show"] for call in self.calls
            ) >= 3):
                self.pending_once = False
                source["lifecycle_state"] = "pending"
            if self.corrupt_size:
                source["size_bytes"] += 1
            return {"source": source}

        if argv[:2] == ["artifacts", "read"]:
            sid = argv[-1]
            start = int(argv[argv.index("--offset") + 1])
            size = int(argv[argv.index("--limit") + 1])
            text = self.documents[sid]
            return {"source_id": sid, "offset": start, "total_length": len(text),
                    "content": text[start:start + size], "space_id": self.sources[sid]["space_id"]}

        if argv[:2] == ["m", "add"]:
            mid = argv[argv.index("--id") + 1]
            space = argv[argv.index("--space-id") + 1]
            title = argv[argv.index("--title") + 1]
            content = stdin_text or ""
            if self.drop_mem_digest:
                content = "corrupted memory without digest"
            self.memories[mid] = {
                "id": mid,
                "space_id": "wrong-space" if self.wrong_space else space,
                "title": title,
                "content": content,
            }
            return {"id": mid, "space_id": space}

        if argv[:2] == ["m", "show"]:
            mid = argv[2]
            return self.memories[mid]

        raise AssertionError(f"Unexpected nmem args: {argv}")


class CloudKbIngestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.dict(os.environ, {"CLOUD_KB_URL": ""}))
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.ws = Path(self.tempdir.name) / "outputs" / "测试哲学书"

    def test_fulltext_and_every_card_are_checked_before_receipt(self) -> None:
        self.ws.mkdir(parents=True)
        kb_path = self.ws / "knowledge_base.jsonl"
        write_knowledge_base(kb_path, [
            {**SAMPLE_ROW, "chapter_id": f"ch{num}", "chapter_order": num, "title": f"第{num}章",
             "id": hashlib.sha1(str(num).encode()).hexdigest(), "content": f"第{num}章。" + "这是中文正文。" * 800}
            for num in range(1, 22)])
        for damage in ("page", "card", None):
            fake = _FakeNmemCloud()
            def run(args, **kwargs):
                response = fake(args, **kwargs)
                if damage == "page" and args[0] == "artifacts" and response["offset"] == 50000:
                    return {**response, "content": response["content"][1:]}
                if damage == "card" and args[:2] == ["m", "show"] and args[2].endswith("-008"):
                    return {**response, "content": response["content"] + "改"}
                return response
            if damage:
                with self.assertRaisesRegex(RuntimeError, "read-back mismatch"):
                    cloud.upload_workspace_to_cloud(kb_path, runner=run, verify_fulltext=True)
                self.assertFalse((self.ws / cloud.CLOUD_RECEIPT_FILENAME).exists())
            else:
                result = cloud.upload_workspace_to_cloud(kb_path, runner=run, verify_fulltext=True)
                records = result["memories"]["verified_samples"]
                self.assertEqual(len(records), 22)
                self.assertTrue(all(len(item["sha256"]) == 64 for item in records))
                self.assertEqual(len([args for args in fake.calls if args[0] == "artifacts"]), 3)
