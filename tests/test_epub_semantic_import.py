from __future__ import annotations

import json
import re
from translation_agent.pipeline.book_pipeline import build_docx
from translation_agent.sources.epub_semantic_import import prune_long_footnotes
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import zipfile

from translation_agent.sources.epub_semantic_import import EpubSemanticError, apply_translations, import_epub
from translation_agent.publication.epub_publication_verifier import verify_epub_publication
from translation_agent.pipeline.book_pipeline import build_epub
from translation_agent.publication.publication_semantics import parse_markdown_footnotes


def _write_epub(path: Path, *, broken_note: bool = False) -> None:
    target = "missing" if broken_note else "note-1"
    members = {
        "mimetype": b"application/epub+zip",
        "META-INF/container.xml": b'''<?xml version="1.0"?>
<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container" version="1.0">
  <rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>
</container>''',
        "OEBPS/content.opf": b'''<?xml version="1.0"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0">
 <metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Test Book</dc:title><dc:creator>A. Author</dc:creator><dc:language>en</dc:language><dc:identifier>id</dc:identifier></metadata>
 <manifest><item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/><item id="c1" href="chapter1.xhtml" media-type="application/xhtml+xml"/></manifest>
 <spine><itemref idref="c1"/></spine>
</package>''',
        "OEBPS/nav.xhtml": b'''<html xmlns="http://www.w3.org/1999/xhtml"><body><nav><a href="chapter1.xhtml">One</a></nav></body></html>''',
        "OEBPS/chapter1.xhtml": f'''<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"><body>
<section><h1>Chapter One</h1><p>Body <em>word</em><a epub:type="noteref" href="#{target}">1</a>.</p>
<aside epub:type="footnote" id="note-1"><p>Complete <i>note</i>.</p></aside>
<aside epub:type="footnote"><p>Continuation paragraph.</p></aside>
<p>Index locator <a href="chapter1.xhtml#page_12">12</a>.</p></section>
</body></html>'''.encode(),
    }
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("mimetype", members.pop("mimetype"), compress_type=zipfile.ZIP_STORED)
        for name, value in members.items():
            archive.writestr(name, value)


def _write_orphan_note_epub(path: Path) -> None:
    _write_epub(path)
    with zipfile.ZipFile(path, "r") as archive:
        members = {name: archive.read(name) for name in archive.namelist()}
    chapter = members["OEBPS/chapter1.xhtml"].decode()
    chapter = chapter.replace(
        "<section><h1>Chapter One</h1>",
        '<section><aside epub:type="footnote"><p>Orphan.</p></aside><h1>Chapter One</h1>',
    )
    members["OEBPS/chapter1.xhtml"] = chapter.encode()
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("mimetype", members.pop("mimetype"), compress_type=zipfile.ZIP_STORED)
        for name, value in members.items():
            archive.writestr(name, value)


def _write_cross_spine_link_epub(path: Path) -> None:
    _write_epub(path)
    with zipfile.ZipFile(path, "r") as archive:
        members = {name: archive.read(name) for name in archive.namelist()}
    package = members["OEBPS/content.opf"].decode()
    package = package.replace(
        '<item id="c1" href="chapter1.xhtml" media-type="application/xhtml+xml"/>',
        '<item id="c1" href="chapter1.xhtml" media-type="application/xhtml+xml"/>'
        '<item id="c2" href="chapter2.xhtml" media-type="application/xhtml+xml"/>',
    ).replace(
        '<spine><itemref idref="c1"/></spine>',
        '<spine><itemref idref="c1"/><itemref idref="c2"/></spine>',
    )
    members["OEBPS/content.opf"] = package.encode()
    first = members["OEBPS/chapter1.xhtml"].decode()
    first = first.replace(
        "</section>",
        '<p><a href="chapter2.xhtml#id_673">Continue reading</a>.</p></section>',
    )
    members["OEBPS/chapter1.xhtml"] = first.encode()
    members["OEBPS/chapter2.xhtml"] = b'''<html xmlns="http://www.w3.org/1999/xhtml"><body>
<h2><span id="id_673"></span>Second Chapter</h2>
<p>Target paragraph.</p></body></html>'''
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "mimetype",
            members.pop("mimetype"),
            compress_type=zipfile.ZIP_STORED,
        )
        for name, value in members.items():
            archive.writestr(name, value)


def _write_image_epub(path: Path) -> None:
    image_bytes = b"\xff\xd8\xff\xe0test-image-bytes\xff\xd9"
    members = {
        "mimetype": b"application/epub+zip",
        "META-INF/container.xml": b'''<?xml version="1.0"?>
<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container" version="1.0">
  <rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>
</container>''',
        "OEBPS/content.opf": b'''<?xml version="1.0"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0">
 <metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Image Book</dc:title><dc:creator>A. Author</dc:creator><dc:language>zh</dc:language><dc:identifier>id</dc:identifier></metadata>
 <manifest><item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/><item id="c1" href="chapter1.xhtml" media-type="application/xhtml+xml"/></manifest>
 <spine><itemref idref="c1"/></spine>
</package>''',
        "OEBPS/nav.xhtml": b'''<html xmlns="http://www.w3.org/1999/xhtml"><body><nav><a href="chapter1.xhtml">One</a></nav></body></html>''',
        "OEBPS/chapter1.xhtml": '''<html xmlns="http://www.w3.org/1999/xhtml"><body>
<section><h1>封面章</h1><p><img src="../images/cover.jpg" alt="封面"/></p>
<p>正文段落。</p></section></body></html>'''.encode(),
        "images/cover.jpg": image_bytes,
    }
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("mimetype", members.pop("mimetype"), compress_type=zipfile.ZIP_STORED)
        for name, value in members.items():
            archive.writestr(name, value)


def _write_calibre_note_epub(path: Path) -> None:
    members = {
        "mimetype": b"application/epub+zip",
        "META-INF/container.xml": b'''<?xml version="1.0"?>
<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container" version="1.0">
  <rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>
</container>''',
        "OEBPS/content.opf": b'''<?xml version="1.0"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0">
 <metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Note Book</dc:title><dc:creator>A. Author</dc:creator><dc:language>zh</dc:language><dc:identifier>id</dc:identifier></metadata>
 <manifest><item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/><item id="c1" href="chapter1.xhtml" media-type="application/xhtml+xml"/></manifest>
 <spine><itemref idref="c1"/></spine>
</package>''',
        "OEBPS/nav.xhtml": b'''<html xmlns="http://www.w3.org/1999/xhtml"><body><nav><a href="chapter1.xhtml">One</a></nav></body></html>''',
        "OEBPS/chapter1.xhtml": '''<html xmlns="http://www.w3.org/1999/xhtml"><body>
<section><h1>致读者</h1>
<p>正文第一行<sup><a id="noteBack_1" href="#note_1">[1]</a></sup>。</p>
<p class="note"><a id="note_1" href="#noteBack_1">[1]</a>注释定义文本。</p></section></body></html>'''.encode(),
    }
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("mimetype", members.pop("mimetype"), compress_type=zipfile.ZIP_STORED)
        for name, value in members.items():
            archive.writestr(name, value)


class EpubSemanticImportTests(unittest.TestCase):
    def test_cross_spine_links_are_rewritten_and_target_anchors_survive_publish(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "book.epub"
            output = root / "output"
            _write_cross_spine_link_epub(source)

            result = import_epub(source, output)
            manifest = json.loads(
                (output / "chapters.json").read_text(encoding="utf-8")
            )
            by_href = {item["source_href"]: item for item in manifest}
            first = (output / "chapters" / by_href["OEBPS/chapter1.xhtml"]["filename"]).read_text(
                encoding="utf-8"
            )
            second_item = by_href["OEBPS/chapter2.xhtml"]
            second = (output / "chapters" / second_item["filename"]).read_text(
                encoding="utf-8"
            )
            published_target = Path(second_item["filename"]).with_suffix(".xhtml").name

            self.assertEqual(result["status"], "passed")
            self.assertIn(f"]({published_target}#id_673)", first)
            self.assertIn('<span id="id_673"></span>\n\n## Second Chapter', second)
            self.assertNotIn("<span", second_item["display_title"])

            artifact = output / "Test_Book.epub"
            build_epub(
                artifact,
                output / "chapters",
                manifest,
                book_title="Test Book",
                language="en",
            )
            report = verify_epub_publication(
                output,
                source_epub=source,
                artifact_path=artifact,
                target_language="en",
                require_translation=False,
            )
            self.assertTrue(report["release_ready"], report["errors"])

    def test_source_images_are_materialized_and_packaged_in_published_epub(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "book.epub"
            output = root / "output"
            _write_image_epub(source)

            result = import_epub(source, output)
            manifest = json.loads(
                (output / "chapters.json").read_text(encoding="utf-8")
            )
            markdown = (output / "chapters" / manifest[0]["filename"]).read_text(
                encoding="utf-8"
            )
            audit = json.loads(
                (output / "audit" / "semantic-reconstruction.json").read_text(
                    encoding="utf-8"
                )
            )

            self.assertEqual(result["status"], "passed")
            self.assertEqual(result["image_count"], 1)
            self.assertIn("](../images/cover.jpg)", markdown)
            materialized = output / "images" / "cover.jpg"
            self.assertTrue(materialized.is_file())
            self.assertEqual(audit["images"], [
                {
                    "member": "images/cover.jpg",
                    "name": "cover.jpg",
                    "sha256": hashlib.sha256(materialized.read_bytes()).hexdigest(),
                }
            ])

            artifact = output / "Image_Book.epub"
            build_epub(
                artifact,
                output / "chapters",
                manifest,
                book_title="Image Book",
                language="zh-CN",
            )
            with zipfile.ZipFile(artifact) as archive:
                names = archive.namelist()
                self.assertIn("OEBPS/images/cover.jpg", names)
                self.assertEqual(
                    archive.read("OEBPS/images/cover.jpg"),
                    materialized.read_bytes(),
                )
                chapter_xhtml = archive.read(
                    f"OEBPS/{Path(manifest[0]['filename']).with_suffix('.xhtml').name}"
                )
                package = archive.read("OEBPS/package.opf").decode()
            self.assertIn(b'src="images/cover.jpg"', chapter_xhtml)
            self.assertIn(
                'href="images/cover.jpg" media-type="image/jpeg"',
                package,
            )

            report = verify_epub_publication(
                output,
                source_epub=source,
                artifact_path=artifact,
                target_language="zh-CN",
                require_translation=False,
            )
            self.assertTrue(report["release_ready"], report["errors"])

    def test_image_only_spine_uses_alt_or_fallback_without_altering_path(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "book.epub"
            output = root / "output"
            _write_image_epub(source)
            with zipfile.ZipFile(source) as archive:
                members = {name: archive.read(name) for name in archive.namelist()}
            members["OEBPS/nav.xhtml"] = members["OEBPS/nav.xhtml"].replace(b">One<", b"><")
            members["OEBPS/content.opf"] = members["OEBPS/content.opf"].replace(
                b"</manifest>",
                b'<item id="c2" href="chapter2.xhtml" media-type="application/xhtml+xml"/>'
                b'<item id="img" href="image/title_page.jpg" media-type="image/jpeg"/></manifest>',
            ).replace(b"</spine>", b'<itemref idref="c2"/></spine>')
            members["OEBPS/image/title_page.jpg"] = members.pop("images/cover.jpg")
            for number, alt in [(1, "书名页"), (2, "")]:
                members[f"OEBPS/chapter{number}.xhtml"] = (
                    '<html xmlns="http://www.w3.org/1999/xhtml"><body>'
                    f'<p><img src="image/title_page.jpg" alt="{alt}"/></p></body></html>'
                ).encode()
            with zipfile.ZipFile(source, "w") as archive:
                archive.writestr("mimetype", members.pop("mimetype"), compress_type=zipfile.ZIP_STORED)
                for name, value in members.items():
                    archive.writestr(name, value)

            result = import_epub(source, output)
            manifest = json.loads((output / "chapters.json").read_text(encoding="utf-8"))
            self.assertEqual(result["status"], "passed")
            self.assertEqual([item["title"] for item in manifest], ["书名页", "chapter2"])
            for entry, alt in zip(manifest, ["书名页", ""]):
                text = (output / "chapters" / entry["filename"]).read_text(encoding="utf-8")
                self.assertIn(f"![{alt}](../images/title_page.jpg)", text)
            artifact = output / "Image_Book.epub"
            build_epub(artifact, output / "chapters", manifest, book_title="Image Book", language="zh")
            report = verify_epub_publication(
                output, source_epub=source, artifact_path=artifact,
                target_language="zh", require_translation=False,
            )
            self.assertTrue(report["release_ready"], report["errors"])

    def test_ruby_renders_base_text_without_reading_or_parentheses(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "book.epub"
            output = root / "output"
            _write_epub(source)
            with zipfile.ZipFile(source) as archive:
                members = {name: archive.read(name) for name in archive.namelist()}
            members["OEBPS/chapter1.xhtml"] = (
                '<html xmlns="http://www.w3.org/1999/xhtml"><body><h1>序章</h1><p>'
                '登場人物：<ruby><rb>昭</rb><rp>（</rp><rt>てる</rt><rp>）</rp>'
                '<rb>夫</rb><rt>お</rt></ruby>。次の段落へ。'
                '</p></body></html>'
            ).encode()
            with zipfile.ZipFile(source, "w") as archive:
                archive.writestr("mimetype", members.pop("mimetype"), compress_type=zipfile.ZIP_STORED)
                for name, value in members.items():
                    archive.writestr(name, value)

            result = import_epub(source, output)
            manifest = json.loads((output / "chapters.json").read_text(encoding="utf-8"))
            text = (output / "chapters" / manifest[0]["filename"]).read_text(encoding="utf-8")
            self.assertEqual(result["status"], "passed")
            self.assertEqual(text, "# 序章\n\n登場人物：昭夫。次の段落へ。\n")

    def test_superscript_note_backlinks_keep_fragment_targets(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "book.epub"
            output = root / "output"
            _write_calibre_note_epub(source)

            result = import_epub(source, output)
            manifest = json.loads(
                (output / "chapters.json").read_text(encoding="utf-8")
            )
            markdown = (output / "chapters" / manifest[0]["filename"]).read_text(
                encoding="utf-8"
            )
            published = Path(manifest[0]["filename"]).with_suffix(".xhtml").name

            self.assertEqual(result["status"], "passed")
            self.assertIn('<span id="noteBack_1"></span><sup>[[1]](#note_1)</sup>', markdown)
            self.assertIn('<span id="note_1"></span>[[1]](#noteBack_1)', markdown)

            artifact = output / "Note_Book.epub"
            build_epub(
                artifact,
                output / "chapters",
                manifest,
                book_title="Note Book",
                language="zh-CN",
            )
            with zipfile.ZipFile(artifact) as archive:
                chapter_xhtml = archive.read(f"OEBPS/{published}").decode()
            self.assertIn('id="noteBack_1"', chapter_xhtml)
            self.assertIn('id="note_1"', chapter_xhtml)

            report = verify_epub_publication(
                output,
                source_epub=source,
                artifact_path=artifact,
                target_language="zh-CN",
                require_translation=False,
            )
            self.assertTrue(report["release_ready"], report["errors"])

    def test_spine_and_notes_become_publishable_semantic_chapters(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "book.epub"
            output = root / "output"
            _write_epub(source)

            result = import_epub(source, output)
            manifest = json.loads((output / "chapters.json").read_text(encoding="utf-8"))
            markdown = (output / "chapters" / manifest[0]["filename"]).read_text(encoding="utf-8")
            audit = json.loads((output / "audit" / "semantic-reconstruction.json").read_text(encoding="utf-8"))
            review = json.loads(
                (output / "audit" / "semantic-review.json").read_text(
                    encoding="utf-8"
                )
            )

            self.assertEqual(result["status"], "passed")
            self.assertEqual(result["chapter_count"], 1)
            self.assertEqual(manifest[0]["source_href"], "OEBPS/chapter1.xhtml")
            self.assertIn("# Chapter One", markdown)
            self.assertIn("*word*", markdown)
            inventory = parse_markdown_footnotes(markdown)
            self.assertTrue(inventory.valid)
            self.assertEqual(len(inventory.definitions), 1)
            self.assertIn("Continuation paragraph.", inventory.definitions[0][1])
            self.assertIn("Index locator 12.", markdown)
            self.assertNotIn("chapter1.xhtml#page_12", markdown)
            self.assertEqual(audit["generated_by"], "core.source.epub+core.reconstruct.semantic")
            self.assertEqual(audit["summary"]["continuation_merged_count"], 1)
            self.assertFalse(audit["release_blocked"])
            self.assertEqual(review["status"], "passed")
            self.assertEqual(
                review["upstream_reconstruction"]["sha256"],
                hashlib.sha256(
                    (output / "audit" / "semantic-reconstruction.json").read_bytes()
                ).hexdigest(),
            )
            self.assertTrue((output / "audit" / "review-decisions.jsonl").is_file())
            units = [
                json.loads(line)
                for line in (output / "semantic" / "translation-units.jsonl")
                .read_text(encoding="utf-8")
                .splitlines()
            ]
            note_unit = next(
                unit for unit in units if unit["kind"] == "footnote_definition"
            )
            self.assertIn("\n\n    Continuation paragraph.", note_unit["source_markdown"])

    def test_orphan_anonymous_note_continuation_is_a_visible_blocker(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "book.epub"
            _write_orphan_note_epub(source)

            result = import_epub(source, root / "output")
            audit = json.loads((root / "output" / "audit" / "semantic-reconstruction.json").read_text(encoding="utf-8"))

            self.assertTrue(result["release_blocked"])
            self.assertIn(
                "epub_orphan_note_continuation",
                {issue["code"] for issue in audit["chapters"][0]["issues"]},
            )

    def test_missing_note_target_blocks_semantic_release(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "book.epub"
            _write_epub(source, broken_note=True)

            result = import_epub(source, root / "output")
            audit = json.loads((root / "output" / "audit" / "semantic-reconstruction.json").read_text(encoding="utf-8"))

            self.assertTrue(result["release_blocked"])
            self.assertEqual(audit["chapters"][0]["issues"][0]["code"], "epub_footnote_target_missing")

    def test_translation_exchange_is_hash_bound_and_preserves_note_ids(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "book.epub"
            output = root / "output"
            _write_epub(source)
            import_epub(source, output)
            units_path = output / "semantic" / "translation-units.jsonl"
            units = [json.loads(line) for line in units_path.read_text(encoding="utf-8").splitlines()]
            for unit in units:
                unit["translated_markdown"] = (
                    unit["source_markdown"]
                    .replace("Chapter One", "第一章")
                    .replace("Body", "正文")
                    .replace("word", "词语")
                    .replace("Index locator", "索引定位")
                    .replace("Complete", "完整的")
                    .replace("note", "注释")
                    .replace("Continuation paragraph", "续接段落")
                )
            translated = root / "translated.jsonl"
            translated.write_text("".join(json.dumps(unit, ensure_ascii=False) + "\n" for unit in units), encoding="utf-8")
            reconstruction_path = output / "audit" / "semantic-reconstruction.json"
            reconstruction_before = reconstruction_path.read_bytes()

            result = apply_translations(output, translated)
            manifest = json.loads((output / "chapters.json").read_text(encoding="utf-8"))
            markdown = (output / "chapters" / manifest[0]["filename"]).read_text(encoding="utf-8")

            self.assertEqual(result["status"], "passed")
            self.assertEqual(manifest[0]["display_title"], "第一章")
            self.assertTrue(parse_markdown_footnotes(markdown).valid)
            self.assertEqual(reconstruction_path.read_bytes(), reconstruction_before)
            translation_audit = json.loads(
                (output / "audit" / "semantic-translation.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(
                translation_audit["contract_mode"],
                "epub-spine-translated-markdown-footnotes",
            )
            self.assertEqual(
                translation_audit["upstream_reconstruction"]["sha256"],
                hashlib.sha256(reconstruction_before).hexdigest(),
            )
            self.assertEqual(translation_audit["schema_version"], 1)
            review_resolution = translation_audit["review_resolution"]
            self.assertEqual(review_resolution["schema_version"], 1)
            self.assertEqual(review_resolution["status"], "passed")
            self.assertFalse(review_resolution["release_blocked"])
            self.assertEqual(
                review_resolution["upstream_reconstruction"]["sha256"],
                hashlib.sha256(reconstruction_before).hexdigest(),
            )
            self.assertEqual(review_resolution["issue_set"]["count"], 0)
            self.assertEqual(review_resolution["decision_log"]["record_count"], 0)
            self.assertEqual(
                review_resolution["audit"]["path"],
                "audit/semantic-review.json",
            )
            effective = translation_audit["effective_semantic_bundle"]
            self.assertEqual(effective["status"], "passed")
            self.assertEqual(len(effective["sha256"]), 64)
            self.assertEqual(
                effective["review_audit_sha256"],
                review_resolution["audit"]["sha256"],
            )

            units[1]["translated_markdown"] = units[1]["translated_markdown"].replace("[^epub-", "[^changed-")
            translated.write_text("".join(json.dumps(unit, ensure_ascii=False) + "\n" for unit in units), encoding="utf-8")
            with self.assertRaises(EpubSemanticError):
                apply_translations(output, translated)

    def test_blocked_reconstruction_cannot_be_cleared_by_apply(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "book.epub"
            output = root / "output"
            _write_orphan_note_epub(source)
            result = import_epub(source, output)
            self.assertTrue(result["release_blocked"])
            reconstruction = output / "audit" / "semantic-reconstruction.json"
            before = reconstruction.read_bytes()
            units = [
                json.loads(line)
                for line in (output / "semantic" / "translation-units.jsonl")
                .read_text(encoding="utf-8")
                .splitlines()
            ]
            for unit in units:
                unit["translated_markdown"] = "中文译文"
            translated = root / "translated.jsonl"
            translated.write_text(
                "".join(json.dumps(unit, ensure_ascii=False) + "\n" for unit in units),
                encoding="utf-8",
            )

            with self.assertRaisesRegex(EpubSemanticError, "blocked"):
                apply_translations(output, translated)

            self.assertEqual(reconstruction.read_bytes(), before)
            self.assertFalse((output / "audit" / "semantic-translation.json").exists())

    def test_source_text_cannot_be_submitted_as_simplified_chinese(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "book.epub"
            output = root / "output"
            _write_epub(source)
            import_epub(source, output)
            units = [
                json.loads(line)
                for line in (output / "semantic" / "translation-units.jsonl")
                .read_text(encoding="utf-8")
                .splitlines()
            ]
            for unit in units:
                unit["translated_markdown"] = unit["source_markdown"]
            translated = root / "translated.jsonl"
            translated.write_text(
                "".join(json.dumps(unit, ensure_ascii=False) + "\n" for unit in units),
                encoding="utf-8",
            )

            with self.assertRaisesRegex(EpubSemanticError, "unchanged source"):
                apply_translations(output, translated)

    def test_commit_failure_rolls_back_chapters_manifest_and_audit(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "book.epub"
            output = root / "output"
            _write_epub(source)
            import_epub(source, output)
            units = [
                json.loads(line)
                for line in (output / "semantic" / "translation-units.jsonl")
                .read_text(encoding="utf-8")
                .splitlines()
            ]
            replacements = {
                "Chapter One": "第一章",
                "Body": "正文",
                "word": "词语",
                "Index locator": "索引定位",
                "Complete": "完整的",
                "note": "注释",
                "Continuation paragraph": "续接段落",
            }
            for unit in units:
                value = unit["source_markdown"]
                for old, new in replacements.items():
                    value = value.replace(old, new)
                unit["translated_markdown"] = value
            translated = root / "translated.jsonl"
            translated.write_text(
                "".join(json.dumps(unit, ensure_ascii=False) + "\n" for unit in units),
                encoding="utf-8",
            )
            manifest_path = output / "chapters.json"
            manifest_before = manifest_path.read_bytes()
            manifest = json.loads(manifest_before)
            chapter_path = output / "chapters" / manifest[0]["filename"]
            chapter_before = chapter_path.read_bytes()

            import translation_agent.semantic.semantic_apply as semantic_apply

            real_replace = semantic_apply._replace_file
            calls = 0

            def fail_once(source_path: Path, target_path: Path) -> None:
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise OSError("injected commit failure")
                real_replace(source_path, target_path)

            with mock.patch("translation_agent.semantic.semantic_apply._replace_file", side_effect=fail_once):
                with self.assertRaisesRegex(EpubSemanticError, "rolled back"):
                    apply_translations(output, translated)

            self.assertEqual(manifest_path.read_bytes(), manifest_before)
            self.assertEqual(chapter_path.read_bytes(), chapter_before)
            self.assertFalse((output / "audit" / "semantic-translation.json").exists())


    def test_prune_long_footnotes_updates_publication_contract_but_not_source_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "book.epub"
            output = root / "output"
            _write_epub(source)
            import_epub(source, output)
            manifest_before = json.loads(
                (output / "chapters.json").read_text(encoding="utf-8")
            )
            filename = manifest_before[0]["filename"]
            source_chapter = output / "semantic" / "source_chapters" / filename
            source_before = source_chapter.read_bytes()
            current_chapter = output / "chapters" / filename
            current_chapter.write_text(
                current_chapter.read_text(encoding="utf-8")
                + "\n3\n\n6\n\n11\n",
                encoding="utf-8",
            )

            result = prune_long_footnotes(
                output,
                minimum_characters=10,
                remove_standalone_page_markers=True,
            )
            manifest = json.loads(
                (output / "chapters.json").read_text(encoding="utf-8")
            )
            markdown = (output / "chapters" / filename).read_text(encoding="utf-8")
            audit = json.loads(
                (output / "audit" / "semantic-reconstruction.json").read_text(
                    encoding="utf-8"
                )
            )

            self.assertTrue(result["changed"])
            self.assertEqual(result["removed_count"], 1)
            self.assertEqual(result["remaining_count"], 0)
            self.assertEqual(result["removed_page_marker_count"], 3)
            self.assertNotRegex(markdown, r"(?m)^\s*(?:3|6|11)\s*$")
            self.assertEqual(manifest[0]["semantic_footnote_count"], 0)
            self.assertEqual(manifest[0]["suppressed_long_footnote_count"], 1)
            self.assertEqual(parse_markdown_footnotes(markdown).definitions, ())
            self.assertEqual(source_chapter.read_bytes(), source_before)
            self.assertEqual(audit["summary"]["footnote_count"], 0)
            self.assertIn(
                "core.publication.prune-long-footnotes",
                audit["generated_by"],
            )
            self.assertTrue((output / "audit" / "reader-edition-pruning.json").is_file())


    def test_printed_page_markers_are_removed_without_losing_real_footnotes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "book.epub"
            output = root / "output"
            _write_printed_page_marker_epub(source)

            result = import_epub(source, output)
            manifest = json.loads(
                (output / "chapters.json").read_text(encoding="utf-8")
            )
            markdown = (
                output / "chapters" / manifest[0]["filename"]
            ).read_text(encoding="utf-8")
            inventory = parse_markdown_footnotes(markdown)

            self.assertEqual(result["status"], "passed")
            self.assertIsNone(re.search(r"(?m)^\s*17\s*$", markdown))
            self.assertNotIn('<sup>1</sup>', markdown)
            self.assertNotIn('<sup>8</sup>', markdown)
            self.assertIn('x<sup>2</sup>', markdown)
            self.assertTrue(inventory.valid)
            self.assertEqual(len(inventory.references), 1)
            self.assertEqual(len(inventory.definitions), 1)


    def test_split_bracket_links_become_semantic_footnotes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "book.epub"
            output = root / "output"
            _write_split_bracket_link_epub(source)

            result = import_epub(source, output)
            manifest = json.loads(
                (output / "chapters.json").read_text(encoding="utf-8")
            )
            markdown = (
                output / "chapters" / manifest[0]["filename"]
            ).read_text(encoding="utf-8")
            destination = root / "book.docx"
            inventory = parse_markdown_footnotes(markdown)

            self.assertEqual(result["status"], "passed")
            self.assertTrue(inventory.valid)
            self.assertEqual(len(inventory.definitions), 2)
            self.assertIn("Note label.", inventory.definitions[1][1])
            self.assertNotIn("#note-1-ref", markdown)
            self.assertNotIn("#note-1-back", markdown)
            build_docx(
                destination,
                output / "chapters",
                manifest,
                book_title="Test Book",
            )
            self.assertTrue(destination.is_file())


    def test_relative_epub_image_paths_are_materialized_for_publication(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "book.epub"
            output = root / "output"
            _write_relative_image_epub(source)

            result = import_epub(source, output)
            manifest = json.loads(
                (output / "chapters.json").read_text(encoding="utf-8")
            )
            markdown = (
                output / "chapters" / manifest[0]["filename"]
            ).read_text(encoding="utf-8")

            self.assertEqual(result["status"], "passed")
            self.assertIn("![Cover](../images/", markdown)
            self.assertNotIn("../Images/cover.png", markdown)
            image_refs = re.findall(r"!\[[^]]*]\((../images/[^)]+)\)", markdown)
            self.assertEqual(len(image_refs), 1)
            self.assertTrue((output / "chapters" / image_refs[0]).is_file())

            docx_path = root / "image.docx"
            build_docx(
                docx_path,
                output / "chapters",
                manifest,
                book_title="Image Book",
            )
            with zipfile.ZipFile(docx_path) as archive:
                self.assertIn("word/media/image1.png", archive.namelist())

            epub_path = root / "image.epub"
            build_epub(
                epub_path,
                output / "chapters",
                manifest,
                book_title="Image Book",
                language="zh-CN",
            )
            with zipfile.ZipFile(epub_path) as archive:
                names = archive.namelist()
                self.assertTrue(
                    any(name.startswith("OEBPS/images/") for name in names)
                )
                xhtml = archive.read("OEBPS/001_Illustrated.xhtml").decode()
            self.assertIn('src="images/', xhtml)




if __name__ == "__main__":
    unittest.main()


def _write_split_bracket_link_epub(path: Path) -> None:
    _write_epub(path)
    with zipfile.ZipFile(path, "r") as archive:
        members = {name: archive.read(name) for name in archive.namelist()}
    chapter = members["OEBPS/chapter1.xhtml"].decode()
    chapter = chapter.replace(
        "</section>",
        '''<p>Text <sup><a id="note-1-ref" href="#note-1-ref">[</a></sup><sup><a href="#note-1-ref">1</a></sup><sup><a href="#note-1-ref">]</a></sup>.</p>
<p><span id="note-1-back"><a href="#note-1-back">[</a><a href="#note-1-back">1</a><a href="#note-1-back">]</a> Note label.</span></p></section>''',
    )
    members["OEBPS/chapter1.xhtml"] = chapter.encode()
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "mimetype",
            members.pop("mimetype"),
            compress_type=zipfile.ZIP_STORED,
        )
        for name, value in members.items():
            archive.writestr(name, value)


def _write_printed_page_marker_epub(path: Path) -> None:
    _write_epub(path)
    with zipfile.ZipFile(path, "r") as archive:
        members = {name: archive.read(name) for name in archive.namelist()}
    chapter = members["OEBPS/chapter1.xhtml"].decode()
    chapter = chapter.replace(
        '<section><h1>Chapter One</h1><p>Body <em>word</em>',
        '<section><h1>Chapter One</h1>'
        '<p class="calibre7"><span class="calibre21">17</span></p>'
        '<p>Body <sup class="calibre14">1</sup>'
        '<sup class="calibre14">8</sup><em>word</em> x<sup>2</sup>',
    )
    members["OEBPS/chapter1.xhtml"] = chapter.encode()
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "mimetype",
            members.pop("mimetype"),
            compress_type=zipfile.ZIP_STORED,
        )
        for name, value in members.items():
            archive.writestr(name, value)


def _write_relative_image_epub(path: Path) -> None:
    import io

    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (1, 1), (255, 0, 0)).save(buffer, "PNG")
    image = buffer.getvalue()
    members = {
        "mimetype": b"application/epub+zip",
        "META-INF/container.xml": b'''<?xml version="1.0"?>
<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container" version="1.0">
  <rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>
</container>''',
        "OEBPS/content.opf": b'''<?xml version="1.0"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0">
 <metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Image Book</dc:title><dc:language>en</dc:language><dc:identifier>id</dc:identifier></metadata>
 <manifest><item id="c1" href="Text/chapter1.xhtml" media-type="application/xhtml+xml"/><item id="cover" href="Images/cover.png" media-type="image/png"/></manifest>
 <spine><itemref idref="c1"/></spine>
</package>''',
        "OEBPS/Text/chapter1.xhtml": b'''<html xmlns="http://www.w3.org/1999/xhtml"><body>
<section><h1>Illustrated</h1><p><img alt="Cover" src="../Images/cover.png"/></p><p>Body.</p></section>
</body></html>''',
        "OEBPS/Images/cover.png": image,
    }
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "mimetype",
            members.pop("mimetype"),
            compress_type=zipfile.ZIP_STORED,
        )
        for name, value in members.items():
            archive.writestr(name, value)
