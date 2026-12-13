from __future__ import annotations

import io
import json
import os
import re
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import pymupdf as fitz

from tests.test_cloud_kb_ingest import _FakeNmemCloud
from translation_agent.cli import knowledge_base_cli as cli
from translation_agent.knowledge import kb_translation, pdf_ingest, pdf_sections
from translation_agent.runtime.digests import sha256_file
from translation_agent.runtime.pipeline_profiles import ModelProfile, SecretValue
from translation_agent.sources import hybrid_pdf as hybrid


class PdfIngestTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.pdf = self.root / "source.data"
        self.output = self.root / "outputs" / "测试文集"
        self.sentence = "The sample includes a discussion of the collection and its influence. "
        with fitz.open() as document:
            page = document.new_page()
            page.insert_textbox((35, 50, 545, 700), self.sentence * 8, fontsize=12)
            document.set_metadata({"title": "Collection", "author": "Editorial Staff"})
            document.save(self.pdf)
        self.enterContext(patch.dict(os.environ, {"CLOUD_KB_URL": "", "KB_PURGE_LOCAL_AFTER_UPLOAD": "1"}))
        self.enterContext(patch.object(cli, "load_env_file"))
        self.enterContext(patch.object(ModelProfile, "resolve_credential", return_value=SecretValue("fake")))
        self.enterContext(patch.object(pdf_ingest.cloud, "_run_nmem", side_effect=AssertionError("live remote")))
        self.requests = []

        def translate(prompt):
            self.requests.append(prompt)
            markers = re.findall(r"<<<SEG \d{4}>>>", prompt)
            return "\n".join(f"{marker}\n" + "这是一篇有关文集历史及其重要影响的学术研究。" * 8 for marker in markers)

        self.enterContext(patch.object(pdf_ingest.runner, "build_openai_chat_request", return_value=translate))

    def test_routes_sparse_hidden_mixed_and_suspicious_pages_to_vision(self):
        with fitz.open(self.pdf, filetype="pdf") as doc:
            doc.new_page().insert_text((50, 80), "Short page")
            doc.new_page().insert_textbox((35, 50, 545, 700), self.sentence * 8, render_mode=3)
            doc.new_page().insert_textbox((35, 50, 545, 700), "Issue in 201 2. " + self.sentence * 8)
            doc.new_page()
            page = doc.new_page()
            image = fitz.Pixmap(fitz.csRGB, (0, 0, 250, 200), False)
            image.clear_with(90)
            page.insert_image((60, 60, 310, 260), pixmap=image)
            page.insert_text((60, 280), "Figure 1. Collection")
            mixed = self.root / "mixed.pdf"
            doc.save(mixed)
        scan = hybrid.inspect_pdf(mixed)
        self.assertEqual([page.reason for page in scan.pages], ["text", "sparse", "hidden", "damaged", "empty", "mixed"])
        self.assertEqual(scan.summary()["figure_pages"], [6])
        self.assertEqual(hybrid.inspect_pdf(mixed, force=True).summary()["visual_pages"], list(range(1, 7)))
        backend = Mock(ocr_model="unit", ocr_image=Mock(return_value=(self.sentence * 8, "unit")))
        result, hits = hybrid.recognize(mixed, scan, self.root / "pages", source_hash=sha256_file(mixed), backend=backend)
        self.assertEqual((hits, backend.ocr_image.call_count), (0, 4))
        self.assertEqual(result[4].text, "[空白页]")

    def test_visual_cache_integrity_and_loss_gate(self):
        sample = hybrid.inspect_pdf(self.pdf, force=True)
        cache = self.root / "pages"
        backend = Mock(ocr_model="one", ocr_image=Mock(return_value=(self.sentence * 8, "unit")))
        def run(source="original"):
            return hybrid.recognize(self.pdf, sample, cache, source_hash=source, backend=backend)[1]
        self.assertEqual((run(), run()), (0, 1))
        path = cache / "page_0001.json"
        path.write_text("{")
        self.assertEqual(run(), 0)
        data = json.loads(path.read_text())
        path.write_text(json.dumps({**data, "text": "damaged"}))
        self.assertEqual(run(), 0)
        backend.ocr_model = "two"
        self.assertEqual((run(), run("other")), (0, 0))
        backend.ocr_image.return_value = ("Losing most of the text.", "unit")
        with self.assertRaisesRegex(ValueError, "lost substantial text"):
            run("short")
        self.assertEqual(run("other"), 1)

    def test_default_cli_requires_full_visual_recognition(self):
        buffer = io.StringIO()
        code = cli.main(["ingest-pdf", str(self.pdf), "-o", str(self.output), "--plan"], buffer)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(buffer.getvalue())["visual_pages"], [1])
        self.assertFalse(self.output.exists())

    def test_translation_overlaps_visual_references_and_matches_serial(self):
        source = self.root / "with-refs.pdf"
        with fitz.open(self.pdf, filetype="pdf") as doc:
            doc.new_page().insert_text((50, 80), "References")
            doc.set_toc([[1, "References", 2]])
            doc.save(source)
        translating = threading.Event()
        recognizing = threading.Event()
        translate = pdf_ingest._translate
        def wait_for_ocr(*args, **kwargs):
            translating.set()
            self.assertTrue(recognizing.wait(timeout=3))
            return translate(*args, **kwargs)
        def ocr(image):
            recognizing.set()
            self.assertTrue(translating.wait(timeout=3))
            return "# References\n\nAuthor, A. (2000). Collection.", "model"
        engine = Mock(ocr_image=ocr)
        with patch.object(hybrid.paddle_vl, "model_identity", return_value="model"), \
                patch.object(hybrid.paddle_vl, "PaddleVLOCR", return_value=engine):
            with patch.object(pdf_ingest, "_translate", side_effect=wait_for_ocr):
                first = pdf_ingest.ingest_pdf(source, self.output, target="local", mode="hybrid")
            corpus = self.output / "knowledge_base.jsonl"
            expected = corpus.read_bytes()
            second = pdf_ingest.ingest_pdf(source, self.output, target="local", mode="hybrid")
        self.assertTrue(first["overlapped_translation"])
        self.assertFalse(second["overlapped_translation"])
        self.assertEqual(second["translation_requests"], 0)
        self.assertEqual(second["reused_pages"], 1)
        self.assertEqual(expected, corpus.read_bytes())
        self.assertEqual(first["sections"], 2)
        engine.close.assert_called_once()

    def test_figure_keeps_adjacent_body_and_original_position(self):
        source = self.root / "illustrated.pdf"
        with fitz.open() as doc:
            page = doc.new_page()
            page.insert_text((60, 95), "A short paragraph.")
            image = fitz.Pixmap(fitz.csRGB, (0, 0, 200, 180), False)
            image.clear_with(70)
            page.insert_image((60, 150, 260, 330), pixmap=image)
            page.insert_text((60, 370), "Figure 1. Illustration")
            doc.save(source)
        page = hybrid.Page(1, "A short paragraph.\n\nFigure 1. Illustration\n\nContinued body.",
                           "mixed", ((60, 150, 260, 330),))
        sections = pdf_sections.assemble(source, [page], [], "Illustrations")
        parts = sections[0].paragraphs
        self.assertEqual([part.text for part in parts], ["A short paragraph.", "Figure 1. Illustration", "Continued body."])
        self.assertTrue(parts[1].image)
        pdf_ingest._document(self.root / "book.docx", "Illustrations", "", sections, False)

    def test_same_page_outline_and_paragraph_continuation(self):
        with fitz.open(self.pdf, filetype="pdf") as doc:
            doc.new_page()
            source = self.root / "sample.pdf"
            doc.save(source)
        pages = [hybrid.Page(1, "First\n\nOne paragraph.\n\n## Second\n\nA contin-", "text"),
                 hybrid.Page(2, "uation.", "text")]
        sections = pdf_sections.assemble(source, pages, [(1, "First", 1), (2, "Second", 1)], "Collection")
        self.assertEqual([item.title for item in sections], ["First", "Second"])
        self.assertEqual(sections[1].paragraphs[0].text, "A continuation.")
        with self.assertRaisesRegex(ValueError, "coverage"):
            pdf_sections.assemble(source, pages[:1], [], "Book")
        with self.assertRaisesRegex(ValueError, "Cannot locate"):
            pdf_sections.assemble(source, pages, [(1, "First", 1), (2, "Missing", 1)], "Book")
        self.assertEqual(hybrid._restore_notes("A prior note.² Next", "A prior note.2 Next"), "A prior note.² Next")
        self.assertEqual(hybrid._reconcile_index("One\nTwo\nThree", "One\n\nThree\n\nThree"), "One\n\nTwo\n\nThree")

    def test_local_cli_plan_cache_and_source_protection(self):
        def run(*args):
            buffer = io.StringIO()
            code = cli.main(["ingest-pdf", str(self.pdf), "-o", str(self.output), "--ocr", "hybrid", "--target", "local", *args], buffer)
            self.assertEqual(code, 0, buffer.getvalue())
            return json.loads(buffer.getvalue())

        self.assertEqual(run("--plan")["routes"], {"text": 1})
        self.assertFalse(self.output.exists())
        self.assertEqual(run()["status"], "local_verified")
        self.assertTrue(self.requests)
        self.assertEqual(run()["translation_requests"], 0)
        self.assertEqual(len(list(self.output.glob("*.docx"))), 2)
        self.assertTrue((self.output / "knowledge_base.jsonl").is_file())
        with self.assertRaisesRegex(ValueError, "another source"):
            pdf_ingest.ingest_pdf(self.pdf, self.output, target="local", model="other")
        foreign = self.root / "old-book"
        foreign.mkdir()
        (foreign / "old.docx").write_bytes(b"original")
        with self.assertRaisesRegex(ValueError, "overwrite"):
            pdf_ingest.ingest_pdf(self.pdf, foreign, target="local")
        self.assertEqual((foreign / "old.docx").read_bytes(), b"original")

    def test_cloud_recheck_no_upload_no_translation_and_tampering_detection(self):
        remote = _FakeNmemCloud()
        def run(**kwargs):
            return pdf_ingest.ingest_pdf(self.pdf, self.output, mode="hybrid", cloud_runner=remote, **kwargs)
        self.assertTrue(run()["purged_local"])
        self.assertFalse((self.output / ".translation-cache").exists())
        self.assertFalse((self.output / "knowledge_base.jsonl").exists())
        self.assertEqual(len(list(self.output.glob("*.docx"))), 2)
        self.requests.clear()
        remote.calls.clear()
        self.assertFalse(run(plan=True)["remote_checked"])
        self.assertEqual(remote.calls, [])
        result = run()
        self.assertEqual(result["status"], "revalidated")
        self.assertEqual(result["card_hashes"], len(remote.memories))
        self.assertTrue(all(call[1] in ("read", "show") for call in remote.calls))
        self.assertEqual(self.requests, [])
        sid = next(iter(remote.documents))
        original = remote.documents[sid]
        remote.documents[sid] = "!" + original[1:]
        with self.assertRaisesRegex(RuntimeError, "SHA-256"):
            run()
        remote.documents[sid] = original
        next(iter(remote.memories.values()))["content"] += "多出的字"
        with self.assertRaisesRegex(RuntimeError, "card changed"):
            run()
        (self.output / "原文.docx").write_bytes(b"edited")
        with self.assertRaisesRegex(ValueError, "retained files"):
            run()

    def test_validate_cache_and_split_failed_batches(self):
        translator = Mock()
        def translate(prompt):
            if "<<<SEG 0001>>>" in prompt:
                return "bad markers"
            return "<<<SEG 0000>>>\n这是2020年的注释。¹"
        translator.translate.side_effect = translate
        cache = self.root / "translations"
        def run(identity):
            return kb_translation.translate_texts(["First 2020.¹", "Second 2020.¹"], translator,
                cache_dir=cache, cache_identity=identity, validate=pdf_ingest._validate)
        self.assertEqual(len(run("first")), 2)
        count = translator.translate.call_count
        run("first")
        self.assertEqual(translator.translate.call_count, count)
        run("second")
        self.assertGreater(translator.translate.call_count, count)
        for path in cache.glob("*.json"):
            path.write_text("not json")
        self.assertEqual(len(run("second")), 2)
        for invalid in ("缺年份。¹", "2020年注释。", "2021年注释。¹"):
            with self.assertRaises(kb_translation.KbTranslationError):
                pdf_ingest._validate("First 2020.¹", invalid)
