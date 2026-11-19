from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import fitz

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tools")]

import local_paddleocr_import as importer
from ingestion import book_pipeline
from local_paddleocr_import import (  # noqa: E402
    _mark_visually_blank_pages,
    _model_id,
    _previous_fallback_evidence_state,
    _validate_pages,
    _write_fallback_report,
    select_xiaomi_fallback_pages,
)
from ingestion.ocr_quality_gate import read_json_object
from PIL import Image, ImageDraw


class LocalPaddleImportTests(unittest.TestCase):
    def test_structural_anomaly_does_not_trigger_xiaomi_without_page_failure_or_calibrated_low_confidence(self) -> None:
        self.assertEqual(select_xiaomi_fallback_pages([], []), [])
        self.assertEqual(select_xiaomi_fallback_pages([4], []), [4])
        self.assertEqual(select_xiaomi_fallback_pages([], [8]), [8])
        self.assertEqual(select_xiaomi_fallback_pages([4, 8], [8, 9]), [4, 8, 9])

    def test_v6_model_identity_is_source_pdf_bound(self) -> None:
        import argparse

        args = argparse.Namespace(
            backend="paddleocr",
            dpi=200,
            max_side=3000,
            jpeg_quality=90,
            reading_direction="vertical",
        )
        first = _model_id(args, "a" * 64)
        second = _model_id(args, "b" * 64)
        self.assertIn("PP-OCRv6-medium", first)
        self.assertIn("src" + "a" * 64, first)
        self.assertNotEqual(first, second)

    def test_empty_primary_checkpoint_is_an_explicit_hard_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            pages = work / "pages"
            pages.mkdir()
            (pages / "page_0001.json").write_text(
                json.dumps(
                    {
                        "pdf_page": 1,
                        "text": "",
                        "ocr_model": "primary",
                        "notes": json.dumps({"hard_failure": True}),
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(
                _validate_pages(work, [1], "primary", allow_hard_failures=True),
                [1],
            )
            with self.assertRaisesRegex(RuntimeError, "blank_text"):
                _validate_pages(work, [1], "primary")

    def test_only_visually_blank_failed_page_becomes_blank_marker(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            (work / "images").mkdir()
            (work / "pages").mkdir()
            Image.new("RGB", (100, 100), "white").save(work / "images" / "page_0001.jpg")
            image = Image.new("RGB", (100, 100), "white")
            ImageDraw.Draw(image).text((10, 10), "TEXT", fill="black")
            image.save(work / "images" / "page_0002.jpg")
            for page in (1, 2):
                (work / "pages" / f"page_{page:04d}.json").write_text(
                    json.dumps(
                        {
                            "pdf_page": page,
                            "text": "",
                            "ocr_model": "primary",
                            "notes": json.dumps({"hard_failure": True}),
                        }
                    ),
                    encoding="utf-8",
                )
            _mark_visually_blank_pages(work, [1, 2])
            blank = json.loads((work / "pages" / "page_0001.json").read_text(encoding="utf-8"))
            text_page = json.loads((work / "pages" / "page_0002.json").read_text(encoding="utf-8"))
            self.assertEqual(blank["text"], "[空白页]")
            self.assertFalse(json.loads(blank["notes"])["hard_failure"])
            self.assertEqual(text_page["text"], "")
            self.assertTrue(json.loads(text_page["notes"])["hard_failure"])

    def test_punctuation_diff_always_queues_review_without_auto_replacement(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            output = root / "output"
            work = root / "work"
            (work / "pages").mkdir(parents=True)
            primary_text = "本文。"
            primary_notes = {"source_image_sha256": "image-hash", "score_avg": 0.99}
            (work / "pages" / "page_0001.json").write_text(
                json.dumps(
                    {
                        "pdf_page": 1,
                        "text": primary_text,
                        "ocr_model": "primary",
                        "notes": json.dumps(primary_notes),
                    }
                ),
                encoding="utf-8",
            )
            _write_fallback_report(
                output,
                {"path": "source.pdf", "sha256": "f" * 64},
                "primary",
                "xiaomi",
                [1],
                work,
                {1: {"text": "本文!", "text_sha256": "fallback-hash", "model_id": "xiaomi", "notes": {"status": "passed", "finish_reason": "stop"}}},
                {"disagreement_cer_threshold": 1.0},
            )
            report = read_json_object(output / "audit" / "ocr-fallbacks.json")
            page = report["pages"][0]
            self.assertTrue(page["punctuation_diff"])
            self.assertTrue(page["review_required"])
            self.assertIn("punctuation_difference", page["reasons"])
            checkpoint = json.loads((work / "pages" / "page_0001.json").read_text(encoding="utf-8"))
            self.assertEqual(checkpoint["text"], primary_text)


    def test_truncated_fallback_candidate_always_requires_review_and_preserves_raw_text(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            work = root / "work"
            (work / "pages").mkdir(parents=True)
            primary = "本文。"
            (work / "pages" / "page_0001.json").write_text(json.dumps({
                "pdf_page": 1, "text": primary, "ocr_model": "primary",
                "notes": json.dumps({"source_image_sha256": "image-hash", "score_avg": .99}),
            }), encoding="utf-8")
            _write_fallback_report(
                root / "out", {"path": "source.pdf", "sha256": "f" * 64},
                "primary", "xiaomi", [1], work,
                {1: {"error": "finish_reason_length", "raw_text": "本文尾部截断", "model_id": "xiaomi",
                     "notes": {"status": "failed", "hard_failure": True,
                               "finish_reason": "length", "failure_reason": "retry_finish_reason_length"}}},
                {"disagreement_cer_threshold": 1.0},
            )
            page = read_json_object(root / "out" / "audit" / "ocr-fallbacks.json")["pages"][0]
            self.assertTrue(page["review_required"])
            self.assertIn("fallback_hard_failure", page["reasons"])
            self.assertEqual(page["fallback_candidate_raw_text"], "本文尾部截断")
            self.assertEqual(page["fallback_candidate_status"], "failed")

    def test_old_fallback_evidence_is_legacy_and_not_reused_as_passed(self) -> None:
        entry = {
            "primary_text_sha256": "primary-hash",
            "image_sha256": "image-hash",
            "fallback_model_id": "xiaomi-v2",
            "fallback_text": "可能被截断的旧候选",
        }
        state = _previous_fallback_evidence_state(
            {"schema_version": 1}, entry,
            primary_text_sha256="primary-hash", image_sha256="image-hash",
            expected_fallback_model_id="xiaomi-v3",
        )
        self.assertEqual(state, "legacy")
        self.assertEqual(
            _previous_fallback_evidence_state(
                {"fallback_evidence_version": 2},
                {**entry, "fallback_model_id": "xiaomi-v3", "fallback_candidate_status": "passed"},
                primary_text_sha256="primary-hash", image_sha256="image-hash",
                expected_fallback_model_id="xiaomi-v3",
            ),
            "current",
        )

    def test_legacy_fallback_evidence_is_preserved_and_queued_for_review(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            work = root / "work"
            (work / "pages").mkdir(parents=True)
            (work / "pages" / "page_0001.json").write_text(json.dumps({
                "pdf_page": 1, "text": "本文。", "ocr_model": "primary",
                "notes": json.dumps({"source_image_sha256": "image-hash"}),
            }), encoding="utf-8")
            _write_fallback_report(
                root / "out", {"path": "source.pdf", "sha256": "f" * 64},
                "primary", None, [], work, {}, {"disagreement_cer_threshold": 1.0},
                legacy_candidates={1: {
                    "error": "legacy_fallback_evidence_unverified",
                    "raw_text": "可能被截断的旧候选",
                    "model_id": "xiaomi-v2",
                    "notes": {"status": "legacy_unresolved", "hard_failure": True},
                }},
            )
            report = read_json_object(root / "out" / "audit" / "ocr-fallbacks.json")
            page = report["pages"][0]
            self.assertEqual(report["attempted_pages"], [])
            self.assertEqual(report["review_pages"], [1])
            self.assertEqual(page["fallback_candidate_status"], "legacy_unresolved")
            self.assertEqual(page["fallback_candidate_raw_text"], "可能被截断的旧候选")
            self.assertIn("fallback_hard_failure", page["reasons"])

    def test_structural_anomaly_requires_review_even_when_models_agree(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            work = root / "work"
            (work / "pages").mkdir(parents=True)
            text = "高い確信度でも「閉じ忘れ"
            (work / "pages" / "page_0001.json").write_text(json.dumps({
                "pdf_page": 1, "text": text,
                "notes": json.dumps({"score_avg": .999, "source_image_sha256": "image"}),
            }), encoding="utf-8")
            _write_fallback_report(root / "out", {"path": "source.pdf", "sha256": "hash"},
                                   "primary", "xiaomi", [1], work,
                                   {1: {"text": text}}, {})
            report = read_json_object(root / "out" / "audit" / "ocr-fallbacks.json")
            self.assertEqual(report["review_pages"], [1])
            self.assertIn("unclosed_document_quote", report["pages"][0]["reasons"])


class RenderCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = self.root / "synthetic.pdf"
        with fitz.open() as pdf:
            for page_number in range(1, 6):
                page = pdf.new_page(width=160, height=220)
                page.draw_rect(fitz.Rect(20, 20, 20 + 10 * page_number, 60), fill=(0, 0, 0))
            pdf.save(self.source)
        with self.source.open("ab") as stream:
            stream.write(b"\n% fixture A\n")
        self.io = self.root / "paddleocr" / "io"
        self.enterContext(patch.dict(importer.BACKENDS, paddleocr=self.io.parent))
        self.render = self.enterContext(
            patch.object(book_pipeline, "render_pdf_page", wraps=book_pipeline.render_pdf_page)
        )
        self.ocr = self.enterContext(patch.object(importer, "_run_ocr", side_effect=self._fake_ocr))
        fallback = self.enterContext(patch.object(importer, "_run_xiaomi_fallback"))
        self.addCleanup(fallback.assert_not_called)

    def _fake_ocr(self, work_dir, args, model_id, *, tolerate_page_errors) -> bool:
        for image in sorted((work_dir / "images").glob("page_*.jpg")):
            page = int(image.stem.removeprefix("page_"))
            importer._atomic_write_json(work_dir / "pages" / f"{image.stem}.json", {
                "pdf_page": page,
                "text": "合成页。",
                "ocr_model": model_id,
                "notes": json.dumps({"source_image_sha256": importer._sha256_file(image)}),
            })
        return False

    def _run_import(self, start, end, *options, job=None) -> int:
        command = [
            str(self.source), "--output-dir", str(self.root / "output"),
            "--start-page", str(start), "--end-page", str(end), *options,
        ]
        if job is not None:
            command.extend(["--work-dir", str(job)])
        return importer.main(command)

    def test_reuses_rendered_pages_for_exact_retries(self) -> None:
        for direction in ("horizontal", "vertical"):
            with self.subTest(direction=direction):
                explicit = direction == "horizontal"
                options = ["--reading-direction", direction]
                if explicit:
                    options += ["--dpi", "300", "--max-side", "3500", "--force-ocr"]
                self.render.reset_mock()
                self.ocr.reset_mock()
                job = self.io / "chinese-fixture" / "1-5-first" if explicit else None
                self.assertEqual(self._run_import(1, 5, *options, job=job), 0)
                first_job, _, first_model = self.ocr.call_args.args
                initial_renders = self.render.call_count
                self.render.reset_mock()
                self.ocr.reset_mock()

                for page in (2, 5):
                    job = self.io / "chinese-fixture" / f"{page}-{page}-retry" if explicit else None
                    self.assertEqual(self._run_import(page, page, *options, job=job), 0)
                    retry_job, args, model = self.ocr.call_args.args
                    self.assertNotEqual(first_job, retry_job)
                    self.assertEqual(args.force_ocr, explicit)
                    self.assertEqual(model, first_model)
                    self.assertEqual(
                        (retry_job / importer.MANIFEST_NAME).read_bytes(),
                        (first_job / importer.MANIFEST_NAME).read_bytes(),
                    )
                    images = list((retry_job / "images").glob("*.jpg"))
                    self.assertEqual([image.name for image in images], [f"page_{page:04d}.jpg"])
                    self.assertEqual(images[0].read_bytes(), (first_job / "images" / images[0].name).read_bytes())

                print(
                    f"{direction}: initial renders={initial_renders}, "
                    f"retry renders={self.render.call_count}, retry OCR calls={self.ocr.call_count}"
                )
                self.assertEqual(initial_renders, 5)
                self.assertEqual(self.ocr.call_count, 2)
                self.render.assert_not_called()

    def test_render_cache_rejects_changed_provenance_and_image(self) -> None:
        first = self.io / "first"
        self.assertEqual(self._run_import(2, 2, "--render-only", job=first), 0)
        manifest = first / importer.MANIFEST_NAME
        wrong_source = read_json_object(manifest)
        wrong_source["source_pdf"]["sha256"] = "0" * 64
        manifest.write_text(json.dumps(wrong_source), encoding="utf-8")
        correct_image = (first / "images" / "page_0002.jpg").read_bytes()

        second = self.io / "second"
        self.render.reset_mock()
        self.assertEqual(self._run_import(2, 2, "--render-only", job=second), 0)
        self.render.assert_called_once()
        image = second / "images" / "page_0002.jpg"
        self.assertEqual(image.read_bytes(), correct_image)
        image.write_bytes(b"corrupted image")

        third = self.io / "third"
        self.render.reset_mock()
        self.assertEqual(self._run_import(2, 2, "--render-only", job=third), 0)
        self.render.assert_called_once()
        self.assertEqual((third / "images" / image.name).read_bytes(), correct_image)

    def test_force_render_and_source_or_parameter_change_require_render(self) -> None:
        self.assertEqual(self._run_import(2, 2, "--render-only", job=self.io / "seed"), 0)
        for index, options in enumerate((
            ("--force-render",), ("--dpi", "201"), ("--max-side", "3001"),
            ("--jpeg-quality", "91"), ("--reading-direction", "vertical"),
        )):
            with self.subTest(options=options):
                self.render.reset_mock()
                self.assertEqual(self._run_import(2, 2, "--render-only", *options, job=self.io / f"job-{index}"), 0)
                self.render.assert_called_once()

        stat = self.source.stat()
        self.source.write_bytes(self.source.read_bytes().replace(b"% fixture A", b"% fixture B"))
        os.utime(self.source, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        self.assertEqual(self.source.stat().st_size, stat.st_size)
        self.assertEqual(self.source.stat().st_mtime_ns, stat.st_mtime_ns)
        self.render.reset_mock()
        self.assertEqual(self._run_import(2, 2, "--render-only", job=self.io / "changed-source"), 0)
        self.render.assert_called_once()

    def test_cache_hit_preserves_startup_failure_and_ocr_only_gate(self) -> None:
        self.assertEqual(self._run_import(2, 2, "--render-only", job=self.io / "seed"), 0)
        job = self.io / "retry"
        self.render.reset_mock()
        self.assertEqual(self._run_import(2, 2, "--ocr-only", job=job), 2)
        self.ocr.assert_not_called()

        self.ocr.side_effect = None
        self.ocr.return_value = True
        self.assertEqual(self._run_import(2, 2, "--force-ocr", job=job), 1)
        self.render.assert_not_called()
        self.ocr.assert_called_once()
        self.assertTrue(self.ocr.call_args.args[1].force_ocr)
        self.assertFalse((self.root / "output" / "_checkpoints").exists())


if __name__ == "__main__":
    unittest.main()
