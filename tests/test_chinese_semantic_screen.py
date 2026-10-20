from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from publication.chinese_semantic_screen import (
    SemanticScreenBlocked,
    SemanticScreenConfig,
    SemanticScreenUnavailable,
    SentenceRef,
    collect_sentences,
    enforce_semantic_screen,
    extract_sentences_from_markdown,
    load_semantic_screen_config,
    screen_sentences,
    semantic_screen_config_digest,
)
from orchestration.pipeline_profiles import load_pipeline_profiles


class _SequenceClient:
    def __init__(self, scores: list[float]) -> None:
        self._scores = list(scores)

    def score(self, context: str, text: str) -> float:
        return self._scores.pop(0)


class _UnavailableClient:
    def score(self, context: str, text: str) -> float:
        raise SemanticScreenUnavailable("test service down")


def _sentence_refs(count: int = 11) -> list[SentenceRef]:
    return [
        SentenceRef(
            chapter_id="chapter-1",
            chapter_title="第一章",
            line=index + 1,
            text=f"这是第{index}个测试句子，内容长度足够参与打分。",
        )
        for index in range(count)
    ]


def _bundle(
    directory: Path,
    lines: int = 11,
) -> tuple[Path, list[dict[str, object]], str, Path]:
    chapter_dir = directory / "chapters"
    chapter_dir.mkdir(parents=True)
    body = "\n\n".join(
        f"这是第{index}个测试句子，内容长度足够参与语义合理度打分。"
        for index in range(lines)
    )
    (chapter_dir / "001.md").write_text(
        "# 第一章\n\n" + body + "\n",
        encoding="utf-8",
    )
    manifest = [
        {
            "id": "chapter-1",
            "sequence": 1,
            "display_title": "第一章",
            "filename": "001.md",
        }
    ]
    manifest_path = directory / "chapters.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    files = [manifest_path, chapter_dir / "001.md"]
    digest = hashlib.sha256()
    for path in sorted(files, key=lambda item: item.as_posix()):
        digest.update(path.name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).hexdigest().encode("ascii"))
        digest.update(b"\0")
    return chapter_dir, manifest, digest.hexdigest(), manifest_path


def _config(path: Path, mode: str = "warn") -> Path:
    path.write_text(
        "schema_version = 1\n"
        "\n"
        "[semantic_screen]\n"
        f'mode = "{mode}"\n'
        'url = "http://127.0.0.1:8088/rerank"\n'
        'model = "25M"\n'
        "max_sentences = 100\n",
        encoding="utf-8",
    )
    return path


class SemanticScreenExtractionTests(unittest.TestCase):
    def test_markup_is_skipped_and_prose_keeps_line_numbers_and_context(self) -> None:
        markdown = "\n".join(
            [
                "# 第一章",
                "",
                "<!-- PDF_PAGE: 12 -->",
                "正文第一句足够长。正文第二句也足够长！",
                "",
                "![插图](image.png)",
                "",
                "[^1]: 脚注定义不应该被当作正文。",
                "",
                "```python",
                "print('代码不抽检')",
                "```",
                "",
                "| 表格 | 不抽检 |",
                "| --- | --- |",
                "",
                "- 列表中的完整句子也可以参与抽检，但长度要够。",
                "",
                "引用[^1]在正文里要保留这句话的其余部分。",
            ]
        )
        sentences, stats = extract_sentences_from_markdown(
            markdown,
            chapter_id="chapter-1",
            chapter_title="第一章",
            min_chars=4,
        )
        texts = [item.text for item in sentences]
        self.assertEqual(len(texts), 4)
        self.assertIn("正文第一句足够长。", texts)
        self.assertIn("正文第二句也足够长！", texts)
        self.assertNotIn("插图", "".join(texts))
        self.assertNotIn("脚注定义", "".join(texts))
        self.assertNotIn("代码不抽检", "".join(texts))
        self.assertNotIn("表格", "".join(texts))
        second = sentences[1]
        self.assertEqual(second.line, 4)
        self.assertEqual(second.context, "正文第一句足够长。")
        self.assertEqual(stats["skipped_short"], 0)

    def test_soft_wrapped_prose_is_joined_before_sentence_split(self) -> None:
        sentences, _stats = extract_sentences_from_markdown(
            "这是一个被编辑器软换行的完整句子，\n第二行继续同一句话，直到这里结束。",
            chapter_id="chapter-1",
            chapter_title="第一章",
            min_chars=2,
        )
        self.assertEqual(len(sentences), 1)
        self.assertIn("第二行继续同一句话", sentences[0].text)
        self.assertEqual(sentences[0].line, 1)

    def test_long_sentence_is_split_at_punctuation(self) -> None:
        sentence = "这是一个用于测试超长句切分的句子，" * 12 + "最后结束。"
        sentences, _stats = extract_sentences_from_markdown(
            sentence,
            chapter_id="chapter-1",
            chapter_title="第一章",
            min_chars=2,
        )
        self.assertGreater(len(sentences), 1)
        self.assertTrue(all(len(item.text) <= 80 for item in sentences))


class SemanticScreenConfigTests(unittest.TestCase):
    def test_config_loads_and_pipeline_profiles_ignore_the_section(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = _config(Path(directory) / "pipeline.toml", "warn")
            config = load_semantic_screen_config(path)
            self.assertTrue(config.enabled)
            self.assertEqual(config.model, "25M")
            self.assertEqual(config.max_sentences, 100)
            loaded = load_pipeline_profiles(path)
            self.assertEqual(loaded.schema_version, 1)

    def test_config_rejects_invalid_mode_and_unknown_fields(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "pipeline.toml"
            path.write_text(
                'schema_version = 1\n[semantic_screen]\nmode = "clean"\n',
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "off, warn, strict"):
                load_semantic_screen_config(path)

            path.write_text(
                'schema_version = 1\n[semantic_screen]\nmode = "warn"\nfoo = 1\n',
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "unknown fields"):
                load_semantic_screen_config(path)

    def test_digest_tracks_mode_and_calibration(self) -> None:
        warn = SemanticScreenConfig(mode="warn")
        strict = SemanticScreenConfig(mode="strict")
        self.assertNotEqual(warn.digest, strict.digest)
        self.assertNotEqual(
            warn.digest,
            SemanticScreenConfig(mode="warn", z_threshold=2.5).digest,
        )
        with tempfile.TemporaryDirectory() as directory:
            path = _config(Path(directory) / "pipeline.toml", "warn")
            expected = SemanticScreenConfig(mode="warn", max_sentences=100)
            self.assertEqual(semantic_screen_config_digest(path), expected.digest)


class SemanticScreenReportTests(unittest.TestCase):
    def test_relative_outlier_is_flagged_and_would_block(self) -> None:
        refs = _sentence_refs()
        scores = [
            -4.8,
            -5.0,
            -5.1,
            -4.9,
            -5.2,
            -5.05,
            -4.95,
            -5.15,
            -5.0,
            -4.85,
            -7.5,
        ]
        config = SemanticScreenConfig(mode="warn", min_chars=2)
        report = screen_sentences(refs, _SequenceClient(scores), config)
        self.assertEqual(report["status"], "warned")
        self.assertTrue(report["would_block"])
        self.assertEqual(report["flag_count"], 1)
        self.assertEqual(report["severe_count"], 1)
        self.assertEqual(report["flagged"][0]["line"], 11)
        self.assertIn("relative_outlier", report["flagged"][0]["reasons"])
        self.assertGreater(report["statistics"]["scale"], 0)

    def test_warn_mode_writes_report_without_blocking(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            chapter_dir, manifest, digest, manifest_path = _bundle(root)
            output = root / "output"
            config = SemanticScreenConfig(
                mode="warn",
                min_chars=2,
                max_sentences=100,
                max_flagged_ratio=0.05,
            )
            scores = [-5.0] * 10 + [-7.5]
            report = enforce_semantic_screen(
                output,
                chapter_dir,
                manifest,
                digest,
                config,
                client_factory=lambda _config: _SequenceClient(scores),
            )
            self.assertEqual(report["status"], "warned")
            self.assertTrue(report["would_block"])
            self.assertTrue(
                (output / "audit" / "chinese-semantic-screen.json").is_file()
            )
            self.assertTrue(
                (output / "audit" / "chinese-semantic-screen.md").is_file()
            )

    def test_strict_mode_writes_report_then_raises(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            chapter_dir, manifest, digest, manifest_path = _bundle(root)
            output = root / "output"
            config = SemanticScreenConfig(
                mode="strict",
                min_chars=2,
                max_sentences=100,
                max_flagged_ratio=0.05,
            )
            with self.assertRaises(SemanticScreenBlocked):
                enforce_semantic_screen(
                    output,
                    chapter_dir,
                    manifest,
                    digest,
                    config,
                    client_factory=lambda _config: _SequenceClient(
                        [-5.0] * 10 + [-7.5]
                    ),
                )
            saved = json.loads(
                (output / "audit" / "chinese-semantic-screen.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(saved["status"], "blocked")
            self.assertTrue(saved["would_block"])

    def test_warn_mode_reports_unavailable_service(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            chapter_dir, manifest, digest, manifest_path = _bundle(root)
            output = root / "output"
            config = SemanticScreenConfig(mode="warn", min_chars=2)
            report = enforce_semantic_screen(
                output,
                chapter_dir,
                manifest,
                digest,
                config,
                client_factory=lambda _config: _UnavailableClient(),
            )
            self.assertEqual(report["status"], "unavailable")
            self.assertFalse(report["would_block"])
            self.assertTrue(
                (output / "audit" / "chinese-semantic-screen.json").is_file()
            )

    def test_strict_mode_fails_closed_when_service_is_unavailable(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            chapter_dir, manifest, digest, manifest_path = _bundle(root)
            config = SemanticScreenConfig(mode="strict", min_chars=2)
            with self.assertRaises(SemanticScreenUnavailable):
                enforce_semantic_screen(
                    root / "output",
                    chapter_dir,
                    manifest,
                    digest,
                    config,
                    client_factory=lambda _config: _UnavailableClient(),
                )

    def test_cached_report_is_reused_for_same_input_and_config(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            chapter_dir, manifest, digest, manifest_path = _bundle(root)
            output = root / "output"
            config = SemanticScreenConfig(mode="warn", min_chars=2)
            calls: list[int] = []

            def factory(_config: SemanticScreenConfig) -> _SequenceClient:
                calls.append(1)
                return _SequenceClient([-5.0] * 11)

            first = enforce_semantic_screen(
                output, chapter_dir, manifest, digest, config, client_factory=factory
            )
            second = enforce_semantic_screen(
                output, chapter_dir, manifest, digest, config, client_factory=factory
            )
            self.assertEqual(len(calls), 1)
            self.assertEqual(first["input"]["chapters_sha256"], digest)
            self.assertEqual(second["input"]["chapters_sha256"], digest)


class SemanticScreenPublisherIntegrationTests(unittest.TestCase):
    def test_docx_publisher_runs_screen_before_landing(self) -> None:
        from pipeline_graph.book import (
            ART_READER_CHAPTERS,
            NODE_DOCX,
            prepare_book_graph,
        )

        from docx import Document

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "output"
            chapter_dir, manifest, digest, manifest_path = _bundle(root)
            config_path = _config(root / "pipeline.toml", "warn")
            prepared = prepare_book_graph(
                [
                    "--output-dir",
                    str(output),
                    "--phase",
                    "docx",
                    "--title",
                    "Book",
                    "--config",
                    str(config_path),
                ]
            )
            prepared.context.values[ART_READER_CHAPTERS] = {
                "chapter_dir": str(chapter_dir.resolve()),
                "manifest": str(manifest_path.resolve()),
                "sha256": digest,
            }
            node = next(item for item in prepared.graph.nodes if item.name == NODE_DOCX)
            with patch(
                "publication.chinese_semantic_screen.RerankerClient",
                lambda _config: _SequenceClient([-5.0] * 10 + [-7.5]),
            ):
                result = node.handler(prepared.context)
            self.assertTrue((output / "Book.docx").is_file())
            self.assertEqual(
                result.metadata["semantic_screen"]["status"],
                "warned",
            )
            document = Document(output / "Book.docx")
            self.assertIn(
                "这是第0个测试句子",
                "\n".join(item.text for item in document.paragraphs),
            )


if __name__ == "__main__":
    unittest.main()
