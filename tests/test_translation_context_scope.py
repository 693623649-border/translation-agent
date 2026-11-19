import io
import json
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from ingestion import book_pipeline as book
from publication.publication_verifier import _check_checkpoints


def response(content):
    payload = {"choices": [{"message": {"content": content}}]}
    return io.BytesIO(json.dumps(payload).encode("utf-8"))


class TranslationContextScopeTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.store = book.PageStore(root / "output")
        self.audit = self.store.output_dir / "audit"
        self.config = root / "pipeline.toml"
        self.config.write_text(
            '[profiles.local_llm]\n'
            'adapter = "openai-chat"\n'
            'provider = "local"\n'
            'model = "synthetic"\n'
            'base_url = "http://127.0.0.1:1/v1"\n'
            'credential_env = "TRANSLATION_CONTEXT_TEST_KEY"\n',
            encoding="utf-8",
        )
        self.enterContext(patch.object(book, "load_env_file"))
        self.http = self.enterContext(patch.object(book.urllib.request, "urlopen"))

    def save_sources(self, texts):
        for page, text in enumerate(texts, 1):
            self.store.save(book.PageRecord(page, text, language="ja", ocr_model="paddleocr-local/test"))

    def translate(self, first, last, *, expected_status=0):
        stderr = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(stderr):
            result = book.main([
                "-o", str(self.store.output_dir), "--phase", "translate",
                "--config", str(self.config), "--translation-profile", "local_llm",
                "--translate-non-chinese", "--translation-source-language", "ja",
                "--start-page", str(first), "--end-page", str(last),
            ])
        self.assertEqual(result, expected_status, stderr.getvalue())
        return stderr.getvalue()

    def page_files(self, *, except_path=None):
        return {
            path.name: path.read_bytes()
            for path in (self.store.output_dir / "pages").iterdir()
            if path != except_path
        }

    def checkpoint_issues(self, first, last):
        return _check_checkpoints(SimpleNamespace(
            output_dir=self.store.output_dir,
            source_pdf=None,
            require_translation=True,
            expected_translation_fingerprint=None,
            manifest=[{"pdf_page": first, "end_pdf_page": last}],
        ))["issues"]

    def test_narrow_retry_uses_full_book_fingerprint_and_touches_only_target(self):
        self.save_sources(["町は静かだった。", "前の人物は兄だ。", "彼が話した。", "話が終わった。"])
        self.http.side_effect = [
            response(text) for text in ["小镇很安静。", "前文人物是哥哥。", "哥哥说话了。", "谈话结束了。"]
        ]
        self.translate(1, 4)
        self.assertEqual(self.http.call_count, 4)
        self.assertEqual(self.checkpoint_issues(1, 4), [])
        original_hash = self.store.load(3).translation_input_sha256
        request_log = self.audit / "performance" / "translation-requests.jsonl"
        original_log = request_log.read_bytes()

        before_retry = self.page_files()
        self.http.reset_mock()
        self.http.side_effect = AssertionError("fresh page sent a request")
        self.translate(3, 3)
        self.http.assert_not_called()
        self.assertEqual(self.page_files(), before_retry)
        self.assertEqual(request_log.read_bytes(), original_log)
        summary = self.audit / "performance" / "translation-run-summary.json"
        self.assertEqual(json.loads(summary.read_text(encoding="utf-8"))["requests"], 0)

        neighbor = self.store.load(2)
        neighbor.text = "```\n前の人物は弟だ。\n```"
        neighbor.translated_text = "前文人物是哥哥。這是舊譯文。"
        self.store.save(neighbor)
        [issue] = self.checkpoint_issues(3, 3)
        self.assertEqual(issue["code"], "checkpoint_translation_stale_or_missing")
        self.assertEqual(issue["evidence"]["pages"], [3])

        untouched = self.page_files(except_path=self.store.path(3))
        self.http.side_effect = [response("弟弟说话了。")]
        self.translate(3, 3)
        self.http.assert_called_once()
        request = self.http.call_args.args[0]
        self.assertEqual(request.full_url, "http://127.0.0.1:1/v1/chat/completions")
        prompt = json.loads(request.data)["messages"][-1]["content"]
        self.assertIn("<context_before>\n```\n前の人物は弟だ。\n```\n</context_before>", prompt)
        saved = self.store.load(3)
        self.assertEqual(saved.translated_text, "弟弟说话了。")
        self.assertNotEqual(saved.translation_input_sha256, original_hash)
        self.assertEqual(self.checkpoint_issues(3, 3), [])
        self.assertEqual(self.page_files(except_path=self.store.path(3)), untouched)
        events = request_log.read_bytes()[len(original_log):].splitlines()
        [event] = map(json.loads, events)
        self.assertEqual(event["pdf_page"], 3)
        self.assertEqual(event["requests"], 1)
        self.assertEqual(event["status"], "passed_structural_checks")

    def test_narrow_retry_keeps_document_quotes_and_page_scoped_structure_gate(self):
        self.save_sources(["『前の欠落。", "彼は「言葉を", "続けた」と記した。", "ここには＜異常がある。"])
        self.http.side_effect = [response("继续了」并记下。")]
        untouched = self.page_files(except_path=self.store.path(3))
        self.translate(3, 3)
        self.http.assert_called_once()
        self.assertEqual(self.checkpoint_issues(3, 3), [])
        self.assertEqual(self.page_files(except_path=self.store.path(3)), untouched)
        layout = json.loads((self.audit / "source-layout.json").read_text(encoding="utf-8"))
        self.assertEqual(set(layout), {"3"})

        target = self.store.load(3)
        target.text = "続けた」と記した」。"
        self.store.save(target)
        before_block = self.page_files()
        self.http.reset_mock()
        self.http.side_effect = AssertionError("structurally invalid page sent a request")
        request_log = self.audit / "performance" / "translation-requests.jsonl"
        before_log = request_log.read_bytes()
        stderr = self.translate(3, 3, expected_status=1)
        self.assertIn("OCR source needs image review before translation: [3]", stderr)
        self.http.assert_not_called()
        self.assertEqual(self.page_files(), before_block)
        self.assertEqual(request_log.read_bytes(), before_log)
        report = json.loads((self.audit / "ocr-structure-issues.json").read_text(encoding="utf-8"))
        self.assertEqual(report["status"], "blocked_before_translation")
        self.assertEqual(report["pages"], {"3": ["unmatched_closing_quote"]})


if __name__ == "__main__":
    unittest.main()
