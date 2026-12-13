from __future__ import annotations

import collections
import re
from dataclasses import dataclass, field
from pathlib import Path

import pymupdf as fitz

from translation_agent.semantic.pdf_semantic_reconstruct import join_across_pages, normalise_urls
from translation_agent.sources.hybrid_pdf import Page


@dataclass
class Paragraph:
    page: int
    text: str
    image: bytes | None = None
    subheading: bool = False


@dataclass
class Section:
    level: int
    title: str
    start: int
    paragraphs: list[Paragraph] = field(default_factory=list)

    @property
    def reference(self):
        return self.title.casefold() in {"index", "references", "bibliography", "索引", "参考文献", "参考书目"}


def _key(text):
    return "".join(char for char in text.casefold() if char.isalnum())


def _blocks(page):
    if page.text == "[空白页]":
        return []
    text = re.sub(r"(?m)^#{1,6}\s+", "", page.text)
    text = re.sub(r":\s*\n\n(\d+\)\.)", r": \1", text)
    text = re.sub(r"(?m)^\*\*|\*\*$|(?<=:)\*\* \*\*", " ", text)
    text = re.sub(r"([⁰¹²³⁴⁵⁶⁷⁸⁹])(?=[a-zA-Z])", r"\1 ", text)
    return [part.strip() for part in re.split(r"\n\s*\n", text) if part.strip()]


def _find_heading(blocks, title):
    target = _key(title)
    for pos in range(len(blocks)):
        for count in range(1, min(4, len(blocks) - pos) + 1):
            candidate = _key(" ".join(blocks[pos:pos+count]))
            if candidate == target:
                return pos, count
            if len(candidate) >= len(target):
                break
    return None


def _strip_headers(pages, outline):
    by_page = {page.number: _blocks(page) for page in pages}
    starts = {num: title for level, title, num in outline if level == 1}
    pairs = {}
    offsets = collections.Counter()
    for number, blocks in by_page.items():
        if number in starts or len(blocks) < 3:
            continue
        for pos in (0, 1):
            if re.fullmatch(r"\d{1,4}", blocks[pos]) and len(blocks[1-pos]) < 85:
                offset = number - int(blocks[pos])
                offsets[offset] += 1
                pairs[number] = offset, _key(blocks[1-pos])
                break
    counts = collections.Counter(label for _, label in pairs.values())
    labels = {_key(title) for title in starts.values()}
    for number, (offset, label) in pairs.items():
        if offsets[offset] >= 2 and (counts[label] >= 2 or label in labels or label.startswith("notestopages")):
            del by_page[number][:2]
    for number, blocks in by_page.items():
        if len(blocks) > 2 and re.fullmatch("[ivxlcdm]+", blocks[0], re.I) and _key(blocks[1]) in labels:
            del blocks[:2]
    return by_page


def _merge(left, right):
    if (left.endswith("–") and right[0].isdigit()) or right.startswith("/"):
        return left + right
    if left.endswith("-") or (not left[-1].isascii() and not right[0].isascii()):
        return join_across_pages(left, right)
    return left + " " + right


def _append(section: Section, number: int, text: str, first: bool, heading: bool = False):
    items = section.paragraphs
    if section.reference:
        text = normalise_urls(text)
        if "http" in text:
            text = re.sub(r"https?://.+$", lambda match: match[0].replace(" ", ""), text)
    if items and not heading:
        last = next((part for part in reversed(items) if part.image is None), items[-1])
        previous = last.text
        unfinished = not re.search(r"""[.?!;:。！？；：…]['"’”）)]*[⁰¹²³⁴⁵⁶⁷⁸⁹]*$""", previous)
        crosses = first and number - last.page <= 1 and (unfinished or re.search(r"\(\w[^()]{1,90}:$", previous)
                             or previous.endswith(("’", "'")) and text[0].islower())
        resumed = (text.startswith("– ") and unfinished) or (re.match(r"\d{4}[a-z]?\)", text) and previous.endswith(","))
        if section.title.casefold() in ("index", "索引"):
            crosses = bool(re.fullmatch(r"[\d,– -]+", text) or previous.endswith(("see also", " of")))
        elif section.reference:
            crosses = (not re.search(r"\((?:\d{4}|n\.d\.|undated|no date|forthcoming)", text)
                       and (first and not previous.endswith(".") or previous.endswith(("–", "-"))
                            or previous.endswith(" and") or text.startswith("http")))
        if last.image is None and not last.subheading and (crosses or resumed) and not re.match(r"[-•]\s", text):
            last.text = _merge(last.text, text)
            return
    items.append(Paragraph(number, text, subheading=heading))


def _subheadings(page, source, blocks):
    headings = {_key(match[1]) for match in re.finditer(r"(?m)^#{1,6}[ \t]+(.+)$", page.text)}
    candidates = {_key(text) for text in blocks if 6 <= len(text) <= 90 and not text.endswith((".", "。", ","))}
    if candidates:
        for line in source.get_text("dict", flags=fitz.TEXTFLAGS_DICT & ~fitz.TEXT_PRESERVE_IMAGES)["blocks"]:
            for row in line.get("lines", ()):
                spans = row["spans"]
                if spans and all(span["flags"] & 18 for span in spans):
                    key = _key("".join(span["text"] for span in spans))
                    if key in candidates:
                        headings.add(key)
    return headings


def _captioned_image(document, page, blocks):
    if not page.figures:
        return None
    captions = [idx for idx, part in enumerate(blocks) if re.match(r"^(?:Figure|Fig\.|图|圖)\s*\d", part, re.I)]
    source = document[page.number - 1]
    rect = source.rect
    region = fitz.Rect(page.figures[0])
    for coordinates in page.figures[1:]:
        region |= fitz.Rect(coordinates)
    caption = None
    if len(captions) == 1:
        pos = captions[0]
        caption = blocks[pos]
        lines = [(fitz.Rect(item[:4]) * source.rotation_matrix, item[4].strip()) for item in source.get_text("blocks")]
        bounds = [box for box, text in lines if _key(text).startswith(_key(caption)[:8])]
        if bounds and bounds[0].y0 > region.y0:
            region.y1 = min(region.y1 + 4, bounds[0].y0 - 1)
        for box, value in lines:
            if (box.y0 > rect.height * .085 and box.y1 <= region.y0 + 5
                    and region.y0 - box.y1 < 35 and box.width < rect.width * .69):
                region.y0 = box.y0
        if bounds and bounds[0].y0 >= region.y1 and pos:
            preceding = [value for box, value in lines if box.y0 > rect.height * .085 and box.y1 <= region.y0]
            inside = "".join(_key(value) for box, value in lines if box.intersects(region))
            if preceding:
                end = _key(preceding[-1])[-16:]
                adjacent = [idx for idx in range(pos) if end and _key(blocks[idx]).endswith(end)]
                first = adjacent[-1] + 1 if adjacent else pos
            else:
                first = 0
            if any(_key(text)[-16:] in inside for text in blocks[first:pos] if len(_key(text)) >= 10):
                del blocks[first:pos]
    region.y0 = max(0, region.y0 - 10)
    region.x0 = max(0, min(rect.width * .1, region.x0))
    region.x1 = min(rect.width, max(rect.width * .9, region.x1))
    image = source.get_pixmap(clip=region, dpi=220, alpha=False).tobytes("png")
    return Paragraph(page.number, caption or "", image)


def assemble(source: Path, pages: list[Page], outline: list[tuple[int, str, int]], title: str, *,
             prefix_end: int | None = None) -> list[Section]:
    boundaries = collections.defaultdict(list)
    for level, heading, number in outline:
        boundaries[number].append((level, heading))
    blocks_by_page = _strip_headers(pages, outline)
    sections = []
    current = Section(1, title, 1)
    with fitz.open(source, filetype="pdf") as document:
        end = len(document) if prefix_end is None else prefix_end
        if end > len(document) or [page.number for page in pages] != list(range(1, end + 1)):
            raise ValueError("PDF page coverage is incomplete")
        for page in pages:
            number = page.number
            blocks = blocks_by_page[number]
            figure = _captioned_image(document, page, blocks)
            headings = _subheadings(page, document[number - 1], blocks)
            first = True

            def append_block(value):
                nonlocal first, figure
                if figure and value == figure.text:
                    current.paragraphs.append(figure)
                    figure = None
                else:
                    _append(current, number, value, first, not current.reference and _key(value) in headings)
                    first = False

            for order, (level, heading) in enumerate(boundaries[number]):
                location = _find_heading(blocks, heading)
                if location is None and (level > 1 or order > 0):
                    raise ValueError(f"Cannot locate outline heading on page {number}: {heading}")
                position, width = location or (0, 0)
                for value in blocks[:position]:
                    append_block(value)
                if current.paragraphs:
                    sections.append(current)
                current = Section(level, heading, number)
                blocks = blocks[position + width:]
            for value in blocks:
                append_block(value)
            if figure:
                current.paragraphs.append(figure)
    if current.paragraphs:
        sections.append(current)
    if not sections or not any(part.text for section in sections for part in section.paragraphs):
        raise ValueError("No reader text extracted from PDF")
    return sections
