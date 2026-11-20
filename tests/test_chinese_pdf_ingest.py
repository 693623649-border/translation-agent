from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import fitz
from PIL import Image
from ingestion.book_pipeline import PageRecord, save_page_record
from tools.chinese_pdf_kb_plugin import reader_ingest as v


class ChineseIngestTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "book.pdf"
        with fitz.open() as doc:
            for _ in range(2): doc.new_page()
            doc.save(self.source)
        self.ws = self.root / "work"
        self.args = dict(source=str(self.source), workspace=str(self.ws), title="测试书", author="作者")
        v.prepare(self.args)

    def populate(self, text="这是一段正文，保留日期[1932]和解释[原文说明]。"):
        job = self.root / "job"
        (job / "images").mkdir(parents=True)
        self.job_manifest = job / "local_paddleocr_job.json"
        v.write(self.job_manifest, dict(source_pdf=dict(sha256=v.sha(self.source))))
        manifest = v.read(self.ws / v.MANIFEST)
        for page in (1, 2):
            image = job / "images" / f"page_{page:04d}.jpg"
            Image.new("RGB", (1000, 1400), "white").save(image)
            manifest["page_images"][str(page)] = str(image)
            lines = [dict(text="页眉", score=.99, box=[20, 10, 80, 30]), dict(text=text if page == 1 else "这是下一页延续的正文。", score=.99, box=[50, 100, 850, 125]), dict(text="这是保留在档案中的注释。", score=.99, box=[50, 1200, 850, 1225])]
            save_page_record(self.ws, PageRecord(page, "\n".join(x["text"] for x in lines), notes=json.dumps(dict(reading_direction="horizontal", ordering_version=3, lines=lines))))
        v.write(self.ws / v.MANIFEST, manifest)
        self.plan = dict(sections=[dict(id="chapter", title="第一章", pdf_pages=[1, 2])], excluded_pages=[], page_overrides=[dict(pdf_page=p, header_bottom_y=40, note_boundary_y=1100, note="源图可见页下注线") for p in (1, 2)])
        self.review()

    def review(self):
        v.write(self.ws / "reconstruction-plan.json", self.plan)
        state = v.snapshot(self.ws)[0]
        v.write(self.ws / "source-review.json", dict(source_sha256=state["source_sha256"], plan_sha256=v.sha(self.ws / "reconstruction-plan.json"), ocr_sha256=state["ocr_sha256"], reviewer="fixture", note="合成几何图检查", checked_pages=[dict(pdf_page=p, note="版面检查") for p in (1, 2)], low_confidence_lines=[]))

    def run_stage(self, stage):
        return v.run(dict(workspace=str(self.ws), stage=stage))

    def rewrite_preserving_mtime(self, path, content):
        before = path.stat()
        self.assertNotEqual(path.read_bytes(), content)
        path.write_bytes(content)
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = path.stat()
        self.assertEqual((after.st_size, after.st_mtime_ns), (before.st_size, before.st_mtime_ns))

    def test_status_and_reconstruct_read_and_hash_inputs_once_per_snapshot(self):
        self.populate()
        paths = (self.source, self.job_manifest)
        content_paths = {path.read_bytes(): path for path in paths}
        reads, hashes = Counter(), Counter()
        original_open, original_sha256 = Path.open, hashlib.sha256

        def count_open(path, mode="r", *args, **kwargs):
            if path in paths and mode in ("r", "rb"):
                reads[path] += 1
            return original_open(path, mode, *args, **kwargs)

        def count_sha256(data=b"", **kwargs):
            if data in content_paths:
                hashes[content_paths[data]] += 1
            return original_sha256(data, **kwargs)

        with (
            patch.object(Path, "open", count_open),
            patch.object(hashlib, "sha256", count_sha256),
            patch.object(v, "load_ocr", wraps=v.load_ocr) as load,
        ):
            status = v.dispatch(dict(command="status", args=dict(workspace=str(self.ws))))
            self.assertEqual(status["ocr_pages"], [1, 2])
            self.assertTrue(status["source_current"])
            self.assertEqual(reads, dict.fromkeys(paths, 1))
            self.assertEqual(hashes, dict.fromkeys(paths, 1))
            self.assertEqual(load.call_count, 1)

            reads.clear()
            hashes.clear()
            load.reset_mock()
            self.assertTrue(self.run_stage("reconstruct")["state"]["reconstructed"])
            self.assertEqual(reads, dict.fromkeys(paths, 3))
            self.assertEqual(hashes, dict.fromkeys(paths, 3))
            self.assertEqual(load.call_count, 3)

    def test_new_snapshot_detects_content_changes_with_same_size_and_mtime(self):
        self.populate()
        initial = self.run_stage("reconstruct")["state"]
        self.assertTrue(initial["reconstructed"])
        image = Path(initial["page_images"]["1"])
        page_record = self.ws / "pages/page_0001.json"
        for path, before, after in (
            (self.source, b"/Size ", b"/Size\t"),
            (self.job_manifest, b'  "source_pdf"', b'\t "source_pdf"'),
            (image, b"JFIF\x00\x01\x01", b"JFIF\x00\x01\x02"),
            (page_record, b"0.99", b"0.90"),
        ):
            with self.subTest(path=path.name):
                original = path.read_bytes()
                self.rewrite_preserving_mtime(path, original.replace(before, after, 1))
                state = v.snapshot(self.ws)[0]
                self.assertFalse(state["reconstructed"])
                self.assertNotEqual(state["fingerprint"], initial["fingerprint"])
                self.assertEqual(state["issues"], [])
                self.assertEqual(state["source_current"], path != self.source)
                self.assertEqual(state["ocr_sha256"] == initial["ocr_sha256"], path == self.source)
                self.rewrite_preserving_mtime(path, original)
                self.assertTrue(v.snapshot(self.ws)[0]["reconstructed"])

    def test_bad_shared_job_reports_all_affected_pages(self):
        self.populate()
        for data, error in (
            (b"{}", "OCR job source provenance mismatch"),
            (b"{", "Expecting property name"),
            (None, "OCR job source provenance mismatch"),
        ):
            with self.subTest(data=data):
                if data is None:
                    self.job_manifest.unlink()
                else:
                    self.job_manifest.write_bytes(data)
                state = v.snapshot(self.ws)[0]
                self.assertEqual(state["ocr_pages"], [])
                self.assertEqual(len(state["issues"]), 3)
                for page, issue in enumerate(state["issues"][:2], 1):
                    self.assertTrue(issue.startswith(f"Page {page}: {error}"), issue)
                self.assertEqual(state["issues"][-1], "Full OCR page coverage required")
                with self.assertRaisesRegex(ValueError, error):
                    self.run_stage("reconstruct")

    def test_reconstruct_preserves_low_confidence_review_gate(self):
        self.populate()
        page_record = self.ws / "pages/page_0001.json"
        page_record.write_bytes(page_record.read_bytes().replace(b"0.99", b"0.90", 1))
        self.review()
        with self.assertRaisesRegex(ValueError, "Every low-confidence line"):
            self.run_stage("reconstruct")
        review_path = self.ws / "source-review.json"
        review = v.read(review_path)
        review["low_confidence_lines"] = [dict(pdf_page=1, line_index=0, note="Synthetic header checked")]
        v.write(review_path, review)
        self.assertTrue(self.run_stage("reconstruct")["state"]["reconstructed"])

    def test_changed_ocr_job_during_reconstruct_cannot_receive_receipt(self):
        self.populate()
        original_reconstruct = v.reconstruct

        def reconstruct_then_change_job(*args):
            result = original_reconstruct(*args)
            content = self.job_manifest.read_bytes().replace(b'  "source_pdf"', b'\t "source_pdf"', 1)
            self.rewrite_preserving_mtime(self.job_manifest, content)
            return result

        with patch.object(v, "reconstruct", side_effect=reconstruct_then_change_job):
            with self.assertRaisesRegex(ValueError, "Source review ocr_sha256 is stale"):
                self.run_stage("reconstruct")
        self.assertNotIn("reconstructed", v.read(self.ws / v.MANIFEST))
        self.assertFalse(v.snapshot(self.ws)[0]["reconstructed"])

    def test_cross_page_paragraph_and_archive_coverage(self):
        self.populate()
        self.run_stage("reconstruct")
        paragraphs = [json.loads(x) for x in (self.ws / "正文段落.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(paragraphs), 1)
        self.assertIn("[1932]", paragraphs[0]["text"])
        self.assertIn("[原文说明]", paragraphs[0]["text"])
        self.assertEqual(len(paragraphs[0]["source_lines"]), 2)
        self.assertNotIn("注释", (self.ws / "source.md").read_text(encoding="utf-8"))
        self.assertEqual(len((self.ws / "audit/cleaning-ledger.jsonl").read_text(encoding="utf-8").splitlines()), 6)
        self.assertTrue(v.snapshot(self.ws)[0]["reconstructed"])

    def test_duplicate_missing_page_blocks(self):
        self.populate()
        self.plan["sections"][0]["pdf_pages"] = [1, 1]
        self.review()
        with self.assertRaisesRegex(ValueError, "exactly once"): self.run_stage("reconstruct")

    def test_stale_review_and_image_block(self):
        self.populate()
        self.plan["page_overrides"][0]["note_boundary_y"] = 1000
        v.write(self.ws / "reconstruction-plan.json", self.plan)
        with self.assertRaisesRegex(ValueError, "plan_sha256"): self.run_stage("reconstruct")
        self.review()
        image = Path(v.read(self.ws / v.MANIFEST)["page_images"]["1"])
        Image.new("RGB", (1000, 1400), "black").save(image)
        with self.assertRaisesRegex(ValueError, "ocr_sha256"): self.run_stage("reconstruct")

    def test_unknown_glyph_and_overlong_paragraph_block(self):
        self.populate("这是一段含□字的正文。")
        with self.assertRaisesRegex(ValueError, "Unknown glyph"): self.run_stage("reconstruct")

    def test_budget_preserves_unsplit_paragraph(self):
        self.populate("正文。" * 100)
        self.plan["chunk_chars"] = 200
        self.review()
        with self.assertRaisesRegex(ValueError, "Paragraph exceeds"): self.run_stage("reconstruct")

    def test_exact_correction_requires_image(self):
        self.populate("这是一段含□字的正文。")
        state = v.snapshot(self.ws)[0]
        self.plan["corrections"] = [dict(pdf_page=1, line_index=1, before="这是一段含□字的正文。", after="这是一段含口字的正文。", reason="源图核对", evidence_image_sha256=state["geometry_review"][0]["image_sha256"])]
        self.review()
        self.run_stage("reconstruct")
        self.assertIn("含口字", (self.ws / "source.md").read_text(encoding="utf-8"))

    def test_publish_is_real_offline_and_five_fields(self):
        self.populate()
        self.run_stage("reconstruct")
        self.run_stage("publish")
        self.assertTrue(v.snapshot(self.ws)[0]["published"])
        v.corpus_gate(self.ws)
        self.assertTrue((self.ws / "测试书.docx").is_file())
        (self.ws / "source.md").write_text("changed", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Fresh publication"): self.run_stage("verify")

    def test_no_register_without_word_render(self):
        self.populate()
        with patch.object(v, "execute") as execute:
            with self.assertRaisesRegex(ValueError, "Fresh Word"): self.run_stage("register")
            execute.assert_not_called()

    def test_exact_page_ranges_and_dirty_workspace(self):
        self.assertEqual(v.ranges([1, 2, 5], 5), [[1, 2], [5, 5]])
        for pages in ([1, 1], [True], [], [0], [3]):
            with self.assertRaises(ValueError): v.ranges(pages, 2)
        dirty = self.root / "dirty"
        dirty.mkdir(); (dirty / "keep").write_text("keep")
        with self.assertRaisesRegex(ValueError, "nonempty"): v.prepare({**self.args, "workspace": str(dirty)})

    def test_quote_continuation_and_noisy_baseline_fragments(self):
        self.populate()
        path=self.ws/'pages/page_0001.json'
        record=json.loads(path.read_text(encoding='utf-8'))
        rows=[dict(text='页眉',score=.99,box=[20,10,80,30]),
              dict(text='引文的第一行继续讨论文学。',score=.99,box=[100,100,800,125]),
              dict(text='引文的第二行仍属于同一段。',score=.99,box=[100,140,800,165]),
              dict(text='普通段落另起。',score=.99,box=[50,180,500,205]),
              dict(text='作为政治的对立面',score=.99,box=[310,240,850,265]),
              dict(text='文化的',score=.99,box=[100,241,220,266]),
              dict(text='注释。',score=.99,box=[50,1200,500,1225])]
        record['text']='\n'.join(r['text'] for r in rows)
        record['notes']=json.dumps(dict(lines=rows,ordering_version=3,reading_direction='horizontal'))
        v.write(path,record)
        self.plan['page_overrides'][0].update(column_left=50,paragraph_start_line_indices=[3])
        self.review();self.run_stage('reconstruct')
        ps=[json.loads(s) for s in (self.ws/'正文段落.jsonl').read_text(encoding='utf-8').splitlines()]
        self.assertEqual(ps[0]['text'],'引文的第一行继续讨论文学。引文的第二行仍属于同一段。')
        self.assertTrue(any('文化的作为政治的对立面' in p['text'] for p in ps))
        self.assertTrue(all(p['paragraph_id'] and p['pdf_pages'] for p in ps))

    def test_introduced_ellipsis_is_blocked_and_original_kept(self):
        self.populate('原文保留……这样的省略。')
        self.run_stage('reconstruct')
        self.assertIn('……',(self.ws/'source.md').read_text(encoding='utf-8'))
        original='原文保留……这样的省略。'
        image_hash=v.snapshot(self.ws)[0]['geometry_review'][0]['image_sha256']
        self.plan['corrections']=[dict(pdf_page=1,line_index=1,before=original,after=original+'省略……',reason='fixture',evidence_image_sha256=image_hash)]
        self.review()
        with self.assertRaisesRegex(ValueError,'Introduced ellipsis'):self.run_stage('reconstruct')
        self.assertFalse(v.snapshot(self.ws)[0]['reconstructed'])

    def test_sanitized_word_filename_and_chapter_files_bind_receipt(self):
        manifest=v.read(self.ws/v.MANIFEST);manifest['title']='测试书（正文版）:续篇';v.write(self.ws/v.MANIFEST,manifest)
        self.populate();self.run_stage('reconstruct');self.run_stage('publish')
        self.assertTrue((self.ws/v.docx_name(manifest)).is_file())
        self.assertTrue(v.snapshot(self.ws)[0]['published'])
        next((self.ws/'chapters').glob('*.md')).write_text('changed',encoding='utf-8')
        self.assertFalse(v.snapshot(self.ws)[0]['published'])

    def test_metadata_edit_invalidates_current_receipts(self):
        self.populate();self.run_stage('reconstruct');self.run_stage('publish')
        manifest=v.read(self.ws/v.MANIFEST);manifest['author']='不同作者';v.write(self.ws/v.MANIFEST,manifest)
        self.assertFalse(v.snapshot(self.ws)[0]['reconstructed'])
        self.assertFalse(v.snapshot(self.ws)[0]['published'])

    def test_verify_and_register_receipts_expire_on_layout_change(self):
        self.populate();self.run_stage('reconstruct');self.run_stage('publish')
        def execute(command,timeout):
            if '-DocxPath' in command:
                target=Path(command[command.index('-OutputDirectory')+1]);target.mkdir(parents=True,exist_ok=True)
                with fitz.open() as pdf:
                    page=pdf.new_page();page.insert_text((50,80),'Synthetic Word rendering fixture')
                    pdf.save(target/'测试书.pdf')
            else:
                v.write(self.ws/'knowledge_base.rag.json',dict(fixture=True))
                (self.ws/'knowledge_base.vectors.jsonl').write_text('{}\n',encoding='utf-8')
        with patch.object(v,'execute',side_effect=execute):
            self.run_stage('verify');state=v.snapshot(self.ws)[0];r=state['verified']
            v.write(self.ws/'layout-review.json',dict(artifact_sha256=state['artifact_sha256'],rendered_pdf=r['rendered_pdf'],rendered_pdf_sha256=r['rendered_pdf_sha256'],reviewer='fixture',note='Synthetic fixture only',pages=[dict(pdf_page=1,note='fixture')]))
            self.run_stage('register')
        self.assertTrue(v.snapshot(self.ws)[0]['registration_current'])
        (self.ws/'layout-review.json').write_text('changed',encoding='utf-8')
        self.assertFalse(v.snapshot(self.ws)[0]['registration_current'])


    def test_parallel_columns_read_left_then_right_before_shared_tail(self):
        self.populate()
        path=self.ws/'pages/page_0001.json'
        record=json.loads(path.read_text(encoding='utf-8'))
        rows=[
            dict(text='左栏第一行讨论国家。',score=.99,box=[80,100,480,125]),
            dict(text='右栏第一行讨论君主。',score=.99,box=[560,102,940,127]),
            dict(text='左栏第二行继续国家。',score=.99,box=[80,140,480,165]),
            dict(text='右栏第二行继续君主。',score=.99,box=[560,142,940,167]),
            dict(text='两栏结束后的共同正文。',score=.99,box=[80,260,940,285]),
        ]
        record['text']='\n'.join(row['text'] for row in rows)
        record['notes']=json.dumps(dict(lines=rows,ordering_version=3,reading_direction='horizontal'))
        v.write(path,record)
        self.plan['page_overrides'][0].update(note_boundary_y=None,column_split_x=520,column_bottom_y=200)
        self.review();self.run_stage('reconstruct')
        paragraphs=[json.loads(line) for line in (self.ws/'正文段落.jsonl').read_text(encoding='utf-8').splitlines()]
        page_one=[item['text'] for item in paragraphs if 1 in item['pdf_pages']]
        self.assertEqual(page_one[0],'左栏第一行讨论国家。左栏第二行继续国家。'); self.assertEqual(page_one[1],'右栏第一行讨论君主。右栏第二行继续君主。'); self.assertTrue(page_one[2].startswith('两栏结束后的共同正文。'))

    def test_bilingual_quotation_stays_when_chinese_is_present(self):
        self.populate('原文说明：status quo〔現状〕并不构成新的命题。')
        self.run_stage('reconstruct')
        self.assertIn('status quo', (self.ws/'source.md').read_text(encoding='utf-8'))

    def test_pure_foreign_diagram_is_kept_but_body_is_blocked(self):
        self.populate('ZUR KRITIK DER RECHTSPHILOSOPHIE')
        self.plan['page_overrides'][1]['paragraph_start_line_indices']=[1]
        self.review()
        with self.assertRaisesRegex(ValueError,'Foreign prose'):
            self.run_stage('reconstruct')
        self.plan['page_overrides'][0]['diagram_line_indices']=[1]
        self.review()
        self.run_stage('reconstruct')
        self.assertIn('ZUR KRITIK', (self.ws/'source.md').read_text(encoding='utf-8'))

if __name__ == "__main__":
    unittest.main()
