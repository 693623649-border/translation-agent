from __future__ import annotations

import collections
import difflib
import json
import re
import tempfile
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import pymupdf as fitz

from translation_agent.ocr import paddle_vl
from translation_agent.pipeline import book_pipeline as pipeline
from translation_agent.runtime.digests import sha256_bytes
from translation_agent.sources.born_digital_pdf_import import _join_lines


@dataclass(frozen=True)
class Page:
    number: int
    text: str
    reason: str
    figures: tuple[tuple[float, ...], ...] = ()


@dataclass(frozen=True)
class Scan:
    pages: list[Page]
    outline: list[tuple[int, str, int]]
    title: str
    author: str

    def summary(self):
        reasons = collections.Counter(page.reason for page in self.pages)
        return {"page_count": len(self.pages), "outline_count": len(self.outline), "routes": dict(reasons),
                "visual_pages": [page.number for page in self.pages if page.reason != "text"],
                "figure_pages": [page.number for page in self.pages if page.figures]}


_GARBLED = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\uFFFD\uE000-\uF8FF]|\(cid:\d+\)|"
                      r"\b[a-zA-Z]{2,}\d+[a-zA-Z]+\b|\b(?:19|20)(?:\d{3}|\d \d| \d\d)\b|\b[a-zA-Z]{4,}\d[;,]|"
                      r"(?:[^\w\s]){6,}|([^\W\d_])\1{5,}")
_MIXED = re.compile(r"\b(?:\d[a-zA-Z]+|[a-zA-Z]{3,}\d+)\b|[a-zA-Z’'][.,;:]\d{1,2}\b|\(\)[a-z]{2,}|"
                    r"[a-z][(<][a-z \d]|[a-z][=•@][a-z]|[.][•:]\w|[¥µ]|[a-z]{3,}[A-Z][a-z]\b|"
                    r"(?:[a-z][A-Z]){3}|[a-z]rrn[a-z]|[a-z]rnw\b|[a-z]ff[a-z]{2}[A-Z]")
_NOTE_DIGITS = str.maketrans("0123456789", "⁰¹²³⁴⁵⁶⁷⁸⁹")
_VISUAL_MARKUP = re.compile(r"<(?:/?div\b[^>]*|/?center)>", re.I)
_BLANK = "[空白页]"
_NOTES = "⁰¹²³⁴⁵⁶⁷⁸⁹"


def _restore_notes(native: str, visual: str) -> str:
    for marker in re.finditer(f"[{_NOTES}]+", native):
        note = marker[0]
        if note in visual:
            continue
        words = re.findall(r"[a-zA-Z]+", native[:marker.start()])[-2:]
        if not words:
            continue
        after = re.search(r"[a-zA-Z]+", native[marker.end():])
        suffix = rf"(?=\s*{re.escape(after[0])}\b)" if after else r"(?=\s*$)"
        prefix = r"\W+".join(map(re.escape, words))
        pattern = re.compile(rf"({prefix})[’'”\".,!?)\-]*(?:{note.translate(str.maketrans(_NOTES, '0123456789'))})?{suffix}", re.I)
        matches = list(pattern.finditer(visual))
        if len(matches) == 1:
            match = matches[0]
            punctuation = re.match(r"[\s’'”\".,!?)\-]*", native[:marker.start()][::-1])[0][::-1]
            value = match[1] + punctuation.strip() + note
            visual = visual[:match.start()] + value + visual[match.end():]
    return visual


def _reconcile_index(native: str, visual: str) -> str:
    norm = lambda value: "".join(char for char in value.casefold() if char.isalnum())
    lines = [line.strip() for line in native.splitlines() if line.strip()]
    blocks = [block.strip() for block in visual.split("\n\n") if block.strip()]
    if not lines or not blocks:
        return visual
    plain = norm(native)
    kept = []
    for index, block in enumerate(blocks):
        token = norm(block)
        if not token:
            continue
        if token not in plain and index > 0:
            before = norm(blocks[index - 1])
            after = norm(blocks[index + 1]) if index + 1 < len(blocks) else ""
            if after and before + after in plain and re.fullmatch(r"[A-Za-z]{3}\. \d{1,2}, \d{4}", block):
                continue
            if len(token) == 1 and not after and plain.endswith(before):
                continue
        if token in {norm(item) for item in kept[-2:]} and plain.count(token) == 1:
            continue
        if index + 1 < len(blocks) and (block.endswith(",") or re.search(r"\d$", block)):
            following = norm(blocks[index + 1])
            if following.startswith(token) and following in plain and plain.count(token) == 1:
                continue
        kept.append(block)
    for position, line in enumerate(lines[1:-1], 1):
        token = norm(line)
        if not line.isalpha() or len(token) < 3 or token in map(norm, kept):
            continue
        before, after = norm(lines[position - 1]), norm(lines[position + 1])
        for index in range(1, len(kept)):
            if norm(kept[index - 1]).endswith(before) and norm(kept[index]).startswith(after):
                kept.insert(index, line)
                break
    return "\n\n".join(kept)


def _line_text(line, rotation):
    spans = line["spans"]
    size = max(span["size"] for span in spans)
    base = max((fitz.Point(span["origin"]) * rotation).y for span in spans)
    text = ""
    for span in spans:
        value = span["text"]
        raised = (fitz.Point(span["origin"]) * rotation).y < base - size * .14
        if (span["flags"] & 1 or (span["size"] < size * .83 and raised)) and re.fullmatch(r"\s*\d{1,3}['’]?\s*", value):
            value = value.translate(_NOTE_DIGITS).lstrip()
            text = text.rstrip()
        text += value
    return re.sub(r"([⁰¹²³⁴⁵⁶⁷⁸⁹])(?=[A-Za-z])", r"\1 ", unicodedata.normalize("NFC", text.strip()))


def _paragraphs(lines, page_width):
    result = []
    current = []
    previous = None
    for box, value, size in lines:
        if previous:
            prior, prior_size = previous
            same_line = abs(box.y0 - prior.y0) < .4 * size
            separated = box.y0 - prior.y1 > size * .45 or box.y0 < prior.y0 - size
            short = prior.width < page_width * .63 and not current[-1].endswith(("-", "\xad"))
            indent = box.x0 - prior.x0 > size * .6 and current[-1][-1] in ".!?”’。！？:"
            if same_line or separated or short or indent or abs(size - prior_size) > size * .23:
                result.append(_join_lines(current))
                current = []
        if current and current[-1].endswith("\xad"):
            current[-1] = current[-1][:-1] + value
        else:
            current.append(value)
        previous = box, size
    if current:
        result.append(_join_lines(current))
    return "\n\n".join(result).replace("\xad", "-")


def _page(page: fitz.Page, *, force: bool) -> Page:
    number = page.number + 1
    rect = page.rect
    area = rect.get_area()
    rotation = page.rotation_matrix
    images = [fitz.Rect(item["bbox"]) * rotation & rect for item in page.get_image_info()]
    large = [box for box in images if box.get_area() >= .015 * area]
    figures = tuple(tuple(box) for box in large if box.get_area() < .80 * area and box.width > rect.width * .12)
    lines = []
    reason = ""
    blocks = page.get_text("dict", flags=fitz.TEXTFLAGS_DICT & ~fitz.TEXT_PRESERVE_IMAGES)["blocks"]
    for block in blocks:
        for line in block.get("lines", ()):
            value = _line_text(line, rotation)
            if not value:
                continue
            box = fitz.Rect(line["bbox"]) * rotation
            if (fitz.Point(line["dir"]) * rotation - fitz.Point(0, 0) * rotation).x < .98:
                reason = reason or "vertical"
            if any(span.get("alpha", 255) == 0 or not (span.get("char_flags", 16) & 24) for span in line["spans"]):
                reason = reason or "hidden"
            lines.append((box, value, max(span["size"] for span in line["spans"])))
    text = _paragraphs(lines, rect.width)
    if force and not reason:
        reason = "forced"
    if not reason:
        plain = re.sub(r"https?://\S+", "", text)
        if not text:
            reason = "image" if images else "empty"
        elif large or sum(box.get_area() for box in images) > area * .12:
            reason = "mixed"
        elif len(re.sub(r"\s", "", text)) < 240:
            reason = "sparse"
        elif _GARBLED.search(plain) or _MIXED.search(plain) or re.search(r"(?i)https?://\S+ [/a-z.-]\S+", text):
            reason = "damaged"
        elif any(box.y0 + size * 2 < before.y0 for (before, _, _), (box, _, size) in zip(lines, lines[1:])):
            reason = "reading_order"
        elif sum(abs(box.y0 - before.y0) < .45 * size for (before, _, _), (box, _, size) in zip(lines, lines[1:])) >= 3:
            reason = "columns"
    return Page(number, text, reason or "text", figures)


def inspect_pdf(source: Path, *, force: bool = False) -> Scan:
    with fitz.open(source, filetype="pdf") as document:
        if not document.is_pdf or document.needs_pass or not document.page_count:
            raise ValueError("Expected a readable, non-empty PDF")
        outline = [(level, title.strip(), number) for level, title, number in document.get_toc()]
        if any(not title or not 1 <= number <= len(document) for _, title, number in outline):
            raise ValueError("Invalid outline destination or heading")
        pages = [_page(page, force=force) for page in document]
        word_counts = collections.Counter(word for page in pages for word in re.findall(r"[a-z]{5,}", page.text.lower()))
        initials = collections.Counter(word for page in pages for word in re.findall(r"\b[A-Z]{2}\b", page.text))
        missing_initials = {suffix for page in pages for suffix in re.findall(r"\(\)([a-z]{3,})\b", page.text)}
        ambiguous = {word for word, count in word_counts.items() if count <= 3 and any(
            word_counts[word[:pos] + new + word[pos+len(old):]] >= 8 * count
            for old, new in (("rn", "m"), ("m", "rn"), ("cl", "d"), ("q", "n"), ("t", "l"), ("l", "k"))
            for pos in (match.start() for match in re.finditer(old, word)))}
        for number, page in enumerate(pages):
            variants = any(name[1:] in missing_initials or ("d" in name and word_counts[name.lower().replace("d", "tl")])
                           for name in re.findall(r"\b[A-Z][a-z]{4,}\b", page.text))
            unusual = any(initials[word] == 1 for word in re.findall(r"[a-z], ([A-Z]{2}), [a-z]", page.text))
            words = set(re.findall(r"[a-z]{5,}", page.text.lower()))
            variants |= any(word[:-3] + "ers" in words for word in words if word.endswith("ors"))
            if page.reason == "text" and (variants or unusual or ambiguous.intersection(words)):
                pages[number] = Page(page.number, page.text, "ambiguous", page.figures)
        return Scan(pages, outline, document.metadata.get("title") or "", document.metadata.get("author") or "")


def _validated_visual(page, text, blank):
    text = _VISUAL_MARKUP.sub("", text).strip()
    if not text or pipeline.is_unreadable_ocr_text(text) or text == _BLANK:
        if blank and not page.text.strip():
            return _BLANK
        raise ValueError(f"Page {page.number} returned no readable text")
    text = re.sub(r"\s*\$\s*\^\{(\d+)\}\s*\$", lambda match: match[1].translate(_NOTE_DIGITS), text)
    return text.replace(r"$ \rightarrow $", "→")


def _resolved(page: Page, recognized: str, section: str) -> Page:
    text = _validated_visual(page, recognized, recognized == _BLANK)
    if page.text and page.reason not in {"hidden", "image", "vertical"}:
        text = _restore_notes(page.text, text)
        if section in ("index", "索引") and page.reason != "forced":
            text = _reconcile_index(page.text, text)
        if len(page.text) > 200 and not page.figures:
            left = re.sub(r"\W", "", page.text).casefold()
            right = re.sub(r"\W", "", text).casefold()
            if len(right) < len(left) * .75 and difflib.SequenceMatcher(None, left, right).quick_ratio() < .85:
                raise ValueError(f"Visual OCR lost substantial text on page {page.number}")
    return Page(page.number, text, page.reason, page.figures)


def recognize(source: Path, scan: Scan, cache: Path, *, source_hash: str, backend=None,
              prefix_end: int = 0, on_prefix: Callable[[list[Page]], None] | None = None,
              progress: Callable[[int, int], None] | None = None) -> tuple[list[Page], int]:
    todo = [page for page in scan.pages if page.reason != "text"]
    if not todo:
        return list(scan.pages), 0
    options = paddle_vl.PaddleVLOptions()
    identity = backend.ocr_model if backend else paddle_vl.model_identity(options)
    cache.mkdir(parents=True, exist_ok=True)
    result = list(scan.pages)
    section = ""
    titles = {num: title.casefold() for level, title, num in scan.outline if level == 1}
    engine = backend
    hits = 0
    done = 0
    try:
        with tempfile.TemporaryDirectory(dir=cache) as tmp:
            for page in scan.pages:
                section = titles.get(page.number, section)
                if page.reason == "text":
                    continue
                done += 1
                path = cache / f"page_{page.number:04d}.json"
                metadata = {"source": source_hash, "model": identity, "page": page.number}
                if path.is_file():
                    try:
                        saved = json.loads(path.read_text(encoding="utf-8"))
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        saved = None
                    if (isinstance(saved, dict) and saved.get("identity") == metadata
                            and isinstance(saved.get("text"), str) and saved["text"]
                            and saved.get("digest") == sha256_bytes(saved["text"].encode())):
                        result[page.number - 1] = _resolved(page, saved["text"], section)
                        hits += 1
                        continue
                if on_prefix and 0 < prefix_end < page.number:
                    on_prefix(result[:prefix_end])
                    on_prefix = None
                image = Path(tmp) / f"page_{page.number:04d}.jpg"
                pipeline.render_pdf_page(source, page.number, image, dpi=200, max_side=3000, quality=90)
                blank = not page.text and pipeline.is_visually_blank_page(image)[0]
                if blank:
                    text = _BLANK
                else:
                    if engine is None:
                        engine = paddle_vl.PaddleVLOCR(options, model_id=identity)
                    text, _ = engine.ocr_image(image)
                image.unlink()
                text = _validated_visual(page, text, blank)
                result[page.number - 1] = _resolved(page, text, section)
                pipeline.write_json(path, {"identity": metadata, "digest": sha256_bytes(text.encode()), "text": text})
                if progress:
                    progress(done, len(todo))
    finally:
        if engine is not None and backend is None:
            engine.close()
    return result, hits
