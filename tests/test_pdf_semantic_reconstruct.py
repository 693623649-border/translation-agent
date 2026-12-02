from __future__ import annotations

import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from translation_agent.pipeline.book_pipeline import PageRecord
from translation_agent.semantic import pdf_semantic_reconstruct as reconstruct
from translation_agent.semantic.semantic_apply import apply_translation_transaction


def _record(page: int, text: str, **overrides: object) -> PageRecord:
    return PageRecord(pdf_page=page, text=text, language="zh", **overrides)


def _toc(*entries: tuple[str, str, int]) -> dict:
    return {
        "schema_version": 1,
        "toc_pdf_pages": [],
        "page_offset": 0,
        "printed_pages_per_pdf_page": 1,
        "offset_evidence": [],
        "entries": [
            {
                "id": chapter_id,
                "index": "",
                "title": title,
                "level": 1,
                "kind": "chapter",
                "printed_page": None,
                "pdf_page": page,
                "end_pdf_page": None,
            }
            for chapter_id, title, page in entries
        ],
    }


class PageStitchingTests(unittest.TestCase):
    def _build(self, records: list[PageRecord], toc: dict) -> dict:
        self._root = tempfile.TemporaryDirectory()
        self.addCleanup(self._root.cleanup)
        root = Path(self._root.name)
        return reconstruct.reconstruct_pdf_semantic_units(
            root,
            source_pdf=Path(__file__).resolve(),
            page_records=records,
            toc_payload=toc,
            source_mode="text-pdf",
            publication_title="测试书",
        )

    def _chapter(self, name: str) -> str:
        root = Path(self._root.name)
        return (root / "chapters" / name).read_text(encoding="utf-8")

    def _units(self) -> list[dict]:
        root = Path(self._root.name)
        path = root / "semantic" / "translation-units.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def test_japanese_sentence_and_repeated_header_are_stitched(self) -> None:
        records = [
            _record(1, "第一章 序\n\n近年では、架空のキャラクターへ惹かれる研究が展開されている。\n\nその議論は二次元性愛の成立を\n"),
            _record(2, "2 | Gender and Sexuality vol.20\n\nめぐって交わされてきた。\n\n第二段落はここで完結する。\n"),
        ]
        result = self._build(records, _toc(("c1", "第一章 序", 1)))
        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["stitch_count"], 1)
        self.assertEqual(result["stripped_header_count"], 1)
        chapter = self._chapter("001_第一章_序.md")
        self.assertTrue(chapter.startswith("# 第一章 序\n\n"), chapter[:40])
        self.assertIn("# 第一章 序", chapter)
        self.assertIn("成立をめぐって交わされてきた。", chapter)
        self.assertNotIn("Gender and Sexuality", chapter)
        self.assertIn("第二段落はここで完結する。", chapter)

        merged = [
            unit
            for unit in self._units()
            if unit["locators"][0]["anchor"] == "pages:1-2"
        ]
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["locators"][0]["page"], 1)

    def test_split_folios_strip_control_glyphs_without_losing_body(self) -> None:
        records = [
            _record(1, "序章\n日本の社会を考える\x01従来のフェミニ"),
            _record(2, "2\x08\n| Gender and Sexuality vol.20\nズムでも扱われず、これは一"),
            _record(3, "研究ノート : 見出し|\x08\n\n3\n般的な議論に関わる。"),
        ]
        result = self._build(records, _toc(("c1", "序章", 1)))
        self.assertEqual(result["stripped_header_count"], 4)
        self.assertEqual(result["stitch_count"], 2)
        chapter = self._chapter("001_序章.md")
        self.assertIn("考える従来のフェミニズムでも扱われず、これは一般的な議論に関わる。", chapter)
        self.assertNotIn("Gender and Sexuality", chapter)
        self.assertNotIn("研究ノート", chapter)
        self.assertNotIn("\x01", chapter)
        self.assertNotIn("\x08", chapter)

    def test_single_newlines_preserve_bibliography_entries_and_abbreviations(self) -> None:
        lines = [
            "Abse, T. (1985) ‘Judging the PCI’, New Left Review 153: 5–40.",
            "Alliez, É. (1980) ‘Hegel and the Wobblies’, trans.",
            "  W. Pagnotta, Semiotext(e): Italy: Autonomia, p.",
            "  73–82.",
            "—— (1986) Reflections, New York: Schocken Books.",
        ]
        self._build([_record(1, "\n".join(lines))], _toc(("c1", "参考文献", 1)))
        self.assertEqual(
            [row["source_markdown"] for row in self._units()],
            ["# 参考文献", lines[0], "\n".join(line.strip() for line in lines[1:4]), lines[4]],
        )

    def test_short_terminal_visual_line_starts_new_paragraph(self) -> None:
        lines = [
            "这是一行很长的正文，用于提供这一页正文栏的参照长度",
            "此段结束。",
            "另一段从这里开始，并继续写到下一行之后才会真正结束。",
            "这里是一段短句。",
        ]
        self.assertEqual(
            reconstruct.split_blocks("\n".join(lines)),
            ["\n".join(lines[:2]), "\n".join(lines[2:])],
        )

    def test_three_page_paragraph_is_stitched_once(self) -> None:
        records = [
            _record(1, "第一章 三页\n\n这是一个很长的段落，第一页只写到\n"),
            _record(2, "中间这一页继续写但还没有结束\n"),
            _record(3, "直到第三页才把这句话写完。\n"),
        ]
        result = self._build(records, _toc(("c1", "第一章 三页", 1)))
        self.assertEqual(result["stitch_count"], 2)
        chapter = self._chapter("001_第一章_三页.md")
        self.assertIn(
            "这是一个很长的段落，第一页只写到中间这一页继续写但还没有结束直到第三页才把这句话写完。",
            chapter,
        )

    def test_carry_is_flushed_when_next_page_starts_with_heading(self) -> None:
        records = [
            _record(1, "第一章 结构\n\n上一页正文在句中断开，没有标点\n"),
            _record(2, "## 第二节\n\n这里是新一节的完整句子。\n"),
        ]
        result = self._build(records, _toc(("c1", "第一章 结构", 1)))
        self.assertEqual(result["stitch_count"], 0)
        chapter = self._chapter("001_第一章_结构.md")
        self.assertIn("上一页正文在句中断开，没有标点", chapter)
        self.assertIn("## 第二节", chapter)
        self.assertLess(chapter.index("没有标点"), chapter.index("## 第二节"))

    def test_english_hyphen_is_rejoined_across_pages(self) -> None:
        records = [
            _record(1, "One\n\nThis argument concerns the inter-"),
            _record(2, "national division of labour.\n"),
        ]
        result = self._build(records, _toc(("c1", "One", 1)))
        self.assertEqual(result["stitch_count"], 1)
        self.assertIn("international division of labour.", self._chapter("001_One.md"))

    def test_previous_blocks_are_not_overwritten_by_stitching(self) -> None:
        records = [
            _record(1, "第一章 保真\n\n第一段完整。\n\n第二段在页尾断开，没有结束\n"),
            _record(2, "的部分在下一页继续。\n"),
        ]
        self._build(records, _toc(("c1", "第一章 保真", 1)))
        units = self._units()
        self.assertEqual(units[0]["source_markdown"], "# 第一章 保真")
        self.assertEqual(units[1]["source_markdown"], "第一段完整。")
        self.assertIn("断开", units[2]["source_markdown"])
        self.assertIn("继续。", units[2]["source_markdown"])

    def test_roundtrip_matches_source_chapter_bytes(self) -> None:
        records = [
            _record(1, "第一章 往返\n\n正文一。\n\n正文二\n"),
            _record(2, "续正文二。\n"),
        ]
        self._build(records, _toc(("c1", "第一章 往返", 1)))
        root = Path(self._root.name)
        source = (root / "semantic" / "source_chapters" / "001_第一章_往返.md").read_text(
            encoding="utf-8"
        )
        rebuilt = (
            "\n\n".join(unit["source_markdown"] for unit in self._units()).rstrip()
            + "\n"
        )
        self.assertEqual(rebuilt, source)


class HygieneTests(unittest.TestCase):
    def test_wrapped_url_is_repaired(self) -> None:
        value = reconstruct.normalise_urls(
            "Available <http://lists.\nvillage.virginia.edu/archive.html> and <http:/ /x.test/a>."
        )
        self.assertNotIn("<http", value)
        self.assertIn("http://lists.", value)
        self.assertIn("http://x.test/a", value)

    def test_unpaired_asterisk_is_escaped_but_bullets_survive(self) -> None:
        self.assertEqual(
            reconstruct.escape_unpaired_asterisks("除木更津*以外"),
            r"除木更津\*以外",
        )
        self.assertEqual(
            reconstruct.escape_unpaired_asterisks("* 一项目"),
            "* 一项目",
        )
        self.assertEqual(
            reconstruct.escape_unpaired_asterisks("这是 *强调* 文本"),
            "这是 *强调* 文本",
        )

    def test_bare_blockquote_glyph_is_dropped(self) -> None:
        blocks = reconstruct.split_blocks("引用正文。\n\n>\n\n（Author 1999: 12）")
        self.assertEqual(blocks, ["引用正文。", "（Author 1999: 12）"])

    def test_boundary_markers_are_not_prose(self) -> None:
        self.assertEqual(reconstruct.split_blocks("[封面页]\n\n正文。\n"), ["正文。"])


def _insert_image_page(document) -> None:
    import pymupdf

    pixmap = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 80, 120), 0)
    pixmap.set_rect(pixmap.irect, (30, 60, 120))
    page = document.new_page()
    page.insert_image(pymupdf.Rect(60, 60, 300, 460), pixmap=pixmap)


class BoundaryCoverTests(unittest.TestCase):
    def test_boundary_image_pages_are_accepted_only_at_the_edges(self) -> None:
        import pymupdf

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            pdf = root / "cover.pdf"
            document = pymupdf.open()
            _insert_image_page(document)
            body = document.new_page()
            body.insert_text(
                (72, 100), "Body text with enough characters to count.", fontsize=12
            )
            document.save(pdf)
            document.close()

            with self.assertRaisesRegex(ValueError, r"PDF 1 \(image-only\)"):
                reconstruct_extract(pdf, allow_boundary=False)

            texts = reconstruct_extract(pdf, allow_boundary=True)
            self.assertEqual(texts[0], "[封面页]")
            self.assertIn("Body text", texts[1])

    def test_internal_image_page_still_fails(self) -> None:
        import pymupdf

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            pdf = root / "internal.pdf"
            document = pymupdf.open()
            first = document.new_page()
            first.insert_text((72, 100), "First page has real text here.", fontsize=12)
            _insert_image_page(document)
            last = document.new_page()
            last.insert_text((72, 100), "Last page has real text here.", fontsize=12)
            document.save(pdf)
            document.close()

            with self.assertRaisesRegex(ValueError, r"PDF 2 \(image-only\)"):
                reconstruct_extract(pdf, allow_boundary=True)


def reconstruct_extract(pdf: Path, *, allow_boundary: bool) -> list[str]:
    from translation_agent.sources.extract_textbook_layer import extract_page_texts

    return extract_page_texts(pdf, allow_boundary_image_pages=allow_boundary)


class ApplyRoundtripTests(unittest.TestCase):
    def test_apply_transaction_accepts_reconstructed_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            records = [
                _record(1, "第一章 应用\n\n第一段正文。\n\n第二段正文。\n"),
            ]
            reconstruct.reconstruct_pdf_semantic_units(
                root,
                source_pdf=Path(__file__).resolve(),
                page_records=records,
                toc_payload=_toc(("c1", "第一章 应用", 1)),
                source_mode="text-pdf",
                publication_title="测试书",
            )
            units_path = root / "semantic" / "translation-units.jsonl"
            units = [
                json.loads(line)
                for line in units_path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            translations = root / "semantic" / "translations.jsonl"
            rows = []
            for unit in units:
                body = unit["source_markdown"]
                translated = "# 第一章 应用" if body.startswith("# ") else body
                rows.append(
                    {
                        "schema_version": unit["schema_version"],
                        "id": unit["id"],
                        "chapter_id": unit["chapter_id"],
                        "sequence": unit["sequence"],
                        "source_sha256": unit["source_sha256"],
                        "translated_markdown": translated,
                    }
                )
            translations.write_text(
                "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
                encoding="utf-8",
            )
            result = apply_translation_transaction(
                root,
                translations,
                generated_by="test-reconstruct",
                contract_mode="pdf-semantic-translated-v1",
                translation_metadata={"translation_fingerprint": "abc"},
            )
            self.assertEqual(result["status"], "passed")
            audit = json.loads(
                (root / "audit" / "semantic-translation.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(
                audit["translation_metadata"]["translation_fingerprint"], "abc"
            )
            self.assertEqual(
                audit["upstream_reconstruction"]["sha256"],
                hashlib.sha256(
                    (root / "audit" / "semantic-reconstruction.json").read_bytes()
                ).hexdigest(),
            )


if __name__ == "__main__":
    unittest.main()