from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any, Iterable, Mapping, Sequence
import unicodedata

from translation_agent.publication.publication_semantics import (
    markdown_footnote_contract_sha256,
    parse_markdown_footnotes,
    semantic_audit_summary,
)
from translation_agent.runtime.digests import sha256_bytes
from translation_agent.semantic.semantic_ir import SourceLocator, TranslationUnit
from translation_agent.semantic.semantic_review_policy import (
    refresh_semantic_review,
)


SCHEMA_VERSION = 1
RECONSTRUCTOR_VERSION = "pdf-semantic-units-v1"
CONTRACT_MODE = "pdf-semantic-units-v1"

BOUNDARY_MARKERS = frozenset({"[封面页]", "[封底页]", "[空白页]"})

_TERMINAL = "。！？!?…．.”’」』）】]〉》"
_HEADING = re.compile(r"^(?P<marks>#{1,6})\s+(?P<title>.+)$")
_LIST = re.compile(r"^(?P<indent>\s*)(?P<marker>[-+*]|\d+[.)])\s+")
_FOOTNOTE_DEF = re.compile(r"^\[\^(?P<id>[^\]\s]+)\]:\s*")
_TABLE_ROW = re.compile(r"^\|.*\|$")
_ANGLE_URL = re.compile(r"<\s*(https?)\s*:\s*/+\s*([^<>]*?)\s*>")
_BARE_URL_ANGLE = re.compile(r"<\s*(https?://[^<>\s]+)\s*>")
_SCHEME_SLASHES = re.compile(r"(https?):/{2,}\s*")
_PAGE_FOLIO = re.compile(
    r"^(?:[-–—]\s*)?(?P<number>\d{1,4})(?:\s*[-–—])?$"
)
_RUNNING_HEADER = re.compile(
    r"^(?P<number>\d{1,4})\s*[|｜]\s*(?P<label>\S.*)$"
)
_SENTENCE_SPLIT = re.compile(r"(?<=[。！？!?])")
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_HEADER_PREFIX = re.compile(r"^[|｜]\s*\S.*$")
_HEADER_SUFFIX = re.compile(r"^\S.*[|｜]$")
_PARA_TERMINAL = frozenset("。！？!?…．.”’」』）】.")
_ABBREV_END = re.compile(
    r"(?:^|\s)(?:p|pp|vol|no|trans|ed|eds|dr|mr|ms|prof|cf|fig|ch|st|al|et al|etc|ibid|op|cit)\.$",
    re.I,
)
_BIB_ENTRY_START = re.compile(r"^(?:——\s*\(\d{4}|[A-ZÀ-ÖØ-Þ‘'“\"][^\n]{0,60}\(\d{4}[a-z]?\))")


def _atomic_text(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(value)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _atomic_json(path: Path, value: Any) -> None:
    _atomic_text(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def slugify(title: str) -> str:
    normalized = unicodedata.normalize("NFKC", title).strip()
    value = re.sub(r"[\\/:*?\"<>|\s]+", "_", normalized)
    value = re.sub(r"_+", "_", value).strip("_")
    return value or "chapter"


def source_text(record: Any) -> str:
    text = str(getattr(record, "text", "") or "")
    proofread = str(getattr(record, "proofread_text", "") or "")
    if proofread.strip():
        expected = hashlib.sha256(text.encode("utf-8")).hexdigest()
        if getattr(record, "proofread_source_sha256", "") == expected:
            return proofread
    return text


def _is_plain_paragraph(block: str) -> bool:
    stripped = block.strip()
    if not stripped or stripped in BOUNDARY_MARKERS:
        return False
    if _HEADING.match(stripped) or _LIST.match(stripped):
        return False
    if _TABLE_ROW.match(stripped) or _FOOTNOTE_DEF.match(stripped):
        return False
    if stripped.startswith(">") or stripped.startswith("```"):
        return False
    return True


def _ends_sentence(block: str) -> bool:
    stripped = block.rstrip()
    if not stripped:
        return True
    return stripped[-1] in _TERMINAL


def join_across_pages(left: str, right: str) -> str:
    left = left.rstrip()
    right = right.lstrip()
    if not left:
        return right
    if not right:
        return left
    if re.search(r"[A-Za-z]-$", left) and re.match(r"[a-z]", right):
        return left[:-1] + right
    if left[-1].isascii() and left[-1].isalnum() and right[0].isascii() and right[0].isalnum():
        return f"{left} {right}"
    return left + right


def normalise_urls(text: str) -> str:
    def _angle(match: re.Match[str]) -> str:
        return f"{match.group(1)}://{match.group(2).replace(' ', '')}"

    text = _ANGLE_URL.sub(_angle, text)
    text = _BARE_URL_ANGLE.sub(lambda match: match.group(1), text)
    text = _SCHEME_SLASHES.sub(lambda match: f"{match.group(1)}://", text)
    text = re.sub(
        r"(https?://[^\s<>]*?[/.])\s+(?=[A-Za-z0-9_~%\-]+(?:\.[A-Za-z0-9_~%\-]+)+)",
        lambda match: match.group(1),
        text,
    )
    return text


def escape_unpaired_asterisks(text: str) -> str:
    if _LIST.match(text) and text.lstrip().startswith("*"):
        return text

    parts = text.split("**")
    rebuilt: list[str] = []
    for index, part in enumerate(parts):
        chunks = part.split("*")
        if len(chunks) == 1:
            rebuilt.append(part)
        else:
            rebuilt.append(chunks[0])
            for chunk in chunks[1:]:
                rebuilt.append("\0AMP\0")
                rebuilt.append(chunk)
        if index < len(parts) - 1:
            rebuilt.append("**")
    value = "".join(rebuilt)
    value = re.sub(r"\0AMP\0([^\0]+?)\0AMP\0", r"*\1*", value)
    value = value.replace("\0AMP\0", r"\*")
    return value


def _display_len(text: str) -> int:
    return sum(2 if ord(char) > 127 else 1 for char in text)


def split_blocks(text: str) -> list[str]:
    chunks: list[list[str]] = []
    chunk: list[str] = []
    lengths: list[int] = []
    for line in _CONTROL_CHARS.sub("", text).splitlines():
        stripped = line.strip()
        if not stripped or stripped in BOUNDARY_MARKERS:
            if chunk:
                chunks.append(chunk)
                chunk = []
            continue
        if stripped == ">":
            continue
        chunk.append(line)
        lengths.append(_display_len(stripped))
    if chunk:
        chunks.append(chunk)
    lengths.sort()
    typical = lengths[len(lengths) * 3 // 4] if len(lengths) >= 4 else None

    blocks: list[str] = []
    for chunk in chunks:
        lines = [line.strip() for line in chunk]
        if len(lines) < 3 or any(not _is_plain_paragraph(line) for line in lines):
            blocks.append("\n".join(lines))
            continue
        current: list[str] = []
        for raw, line in zip(chunk, lines):
            previous = current[-1] if current else ""
            if (
                previous
                and previous[-1] in _PARA_TERMINAL
                and not _ABBREV_END.search(previous)
                and (
                    raw.startswith(("\u3000", "  "))
                    or _BIB_ENTRY_START.match(line)
                    or (typical is not None and typical >= 30 and _display_len(previous) <= typical * 0.85)
                )
            ):
                blocks.append("\n".join(current))
                current = []
            current.append(line)
        blocks.append("\n".join(current))
    return blocks


def _normalised(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).split()).casefold()


def strip_running_furniture(
    pages: Sequence[tuple[int, list[str]]],
    *,
    printed_pages: Mapping[int, int | None] | None = None,
) -> tuple[list[tuple[int, list[str]]], list[dict[str, Any]]]:
    printed_pages = printed_pages or {}
    counts: dict[str, int] = {}
    for _page, blocks in pages:
        if not blocks:
            continue
        boundary_keys = {
            _normalised(blocks[0].partition("\n")[0]),
            _normalised(blocks[-1].rsplit("\n", 1)[-1]),
        }
        for key in boundary_keys - {""}:
            counts[key] = counts.get(key, 0) + 1

    stripped: list[dict[str, Any]] = []

    def is_furniture(page: int, line: str, position: str) -> bool:
        kind = None
        folio = _PAGE_FOLIO.fullmatch(line)
        header = _RUNNING_HEADER.fullmatch(line)
        numbers = {page, printed_pages.get(page)}
        if folio and int(folio.group("number")) in numbers:
            kind = "folio"
        elif header and int(header.group("number")) in numbers:
            kind = "running-header"
        elif position == "top":
            key = _normalised(line)
            if counts.get(key, 0) >= 3 and len(key) <= 80 and not _ends_sentence(line):
                kind = "repeated-header"
        if kind is None:
            return False
        stripped.append({"pdf_page": page, "position": position, "kind": kind, "text": line})
        return True

    cleaned: list[tuple[int, list[str]]] = []

    def pop_first_line(blocks: list[str]) -> str:
        line, _, rest = blocks[0].partition("\n")
        if rest.strip():
            blocks[0] = rest.lstrip("\n")
        else:
            blocks.pop(0)
        return line.strip()

    for page, blocks in pages:
        remaining = list(blocks)
        if remaining:
            first, _, rest = remaining[0].partition("\n")
            second = rest.partition("\n")[0] if rest else (
                remaining[1].partition("\n")[0] if len(remaining) > 1 else ""
            )
            first, second = first.strip(), second.strip()
            numbers = {page, printed_pages.get(page)}
            first_folio = _PAGE_FOLIO.fullmatch(first)
            second_folio = _PAGE_FOLIO.fullmatch(second)
            kinds = ()
            if first_folio and int(first_folio.group("number")) in numbers and _HEADER_PREFIX.fullmatch(second):
                kinds = ("folio", "running-header")
            elif second_folio and int(second_folio.group("number")) in numbers and _HEADER_SUFFIX.fullmatch(first):
                kinds = ("running-header", "folio")
            for kind in kinds:
                stripped.append({
                    "pdf_page": page, "position": "top", "kind": kind,
                    "text": pop_first_line(remaining),
                })
        while remaining:
            line = remaining[0].partition("\n")[0].strip()
            if not is_furniture(page, line, "top"):
                break
            pop_first_line(remaining)
        while remaining:
            head, _, line = remaining[-1].rpartition("\n")
            if not is_furniture(page, line.strip(), "bottom"):
                break
            if head.strip():
                remaining[-1] = head.rstrip("\n")
            else:
                remaining.pop()
        cleaned.append((page, remaining))
    return cleaned, stripped


def _chapter_ranges(
    toc_payload: Mapping[str, Any],
    page_count: int,
    *,
    granularity: str = "chapter",
) -> list[dict[str, Any]]:
    from translation_agent.publication.publication_verifier import (
        _expected_chapter_end_pages,
        _select_toc_entries,
    )

    entries = [
        dict(entry)
        for entry in (toc_payload.get("entries") or [])
        if isinstance(entry, Mapping)
    ]
    selected = _select_toc_entries(entries, granularity)
    if not selected:
        return [
            {
                "id": "pdf-unit-0001",
                "title": "",
                "pdf_page": 1,
                "end_pdf_page": page_count,
            }
        ]
    ends = _expected_chapter_end_pages(
        entries, selected, granularity=granularity, last_pdf_page=page_count,
        printed_pages_per_pdf_page=int(toc_payload.get("printed_pages_per_pdf_page") or 1),
        toc_pages=toc_payload.get("toc_pdf_pages") or (),
    )
    ranges: list[dict[str, Any]] = []
    for index, entry in enumerate(selected):
        start = int(entry["pdf_page"])
        end = ends[str(entry.get("id") or "")]
        if not 1 <= start <= end <= page_count:
            raise ValueError(f"invalid mapped PDF range for TOC entry {entry.get('id')!r}: {start}–{end}")
        ranges.append(
            {
                "id": str(entry.get("id") or f"pdf-unit-{index + 1:04d}"),
                "title": str(entry.get("title") or ""),
                "level": int(entry.get("level") or 1),
                "kind": str(entry.get("kind") or "other"),
                "index": str(entry.get("index") or ""),
                "pdf_page": start,
                "end_pdf_page": end,
            }
        )
    return ranges


def _emit_units(
    chapter_id: str,
    blocks: Sequence[tuple[str, int, int]],
    filename: str,
    source_name: str,
) -> tuple[list[TranslationUnit], str]:
    units: list[TranslationUnit] = []
    for sequence, (markdown, start_page, end_page) in enumerate(blocks, start=1):
        digest = hashlib.sha256(markdown.encode("utf-8")).hexdigest()
        anchor = f"pages:{start_page}-{end_page}" if end_page != start_page else None
        unit = TranslationUnit(
            schema_version=1,
            id=f"{chapter_id}-u{sequence:04d}-{digest[:8]}",
            chapter_id=chapter_id,
            sequence=sequence,
            kind=_unit_kind(markdown),
            source_markdown=markdown,
            source_sha256=digest,
            locators=(
                SourceLocator(
                    adapter="pdf",
                    source=source_name,
                    page=start_page,
                    anchor=anchor,
                    block_index=sequence - 1,
                ),
            ),
        )
        units.append(unit)
    chapter_markdown = "\n\n".join(unit.source_markdown for unit in units).rstrip() + "\n"
    return units, chapter_markdown


def _unit_kind(markdown: str) -> str:
    stripped = markdown.strip()
    if _HEADING.match(stripped):
        return "heading"
    if _TABLE_ROW.match(stripped):
        return "table"
    if stripped.startswith(">"):
        return "quote"
    if _LIST.match(stripped):
        return "list_item"
    if _FOOTNOTE_DEF.match(stripped):
        return "footnote_definition"
    return "paragraph"


def reconstruct_pdf_semantic_units(
    output_dir: Path,
    *,
    source_pdf: Path,
    page_records: Iterable[Any],
    toc_payload: Mapping[str, Any],
    source_mode: str,
    granularity: str = "chapter",
    publication_title: str = "",
) -> dict[str, Any]:
    output_dir = Path(output_dir).expanduser().resolve()
    records = sorted(page_records, key=lambda item: int(item.pdf_page))
    if not records:
        raise ValueError("no page checkpoints were supplied for reconstruction")
    page_count = len(records)
    printed_pages: dict[int, int | None] = {}
    for record in records:
        printed = getattr(record, "printed_page", None)
        printed_pages[int(record.pdf_page)] = (
            int(printed) if isinstance(printed, int) else None
        )

    raw_pages: list[tuple[int, list[str]]] = []
    for record in records:
        text = source_text(record)
        raw_pages.append((int(record.pdf_page), split_blocks(text)))
    cleaned_pages, stripped = strip_running_furniture(
        raw_pages, printed_pages=printed_pages
    )
    blocks_by_page = dict(cleaned_pages)

    ranges = _chapter_ranges(toc_payload, page_count, granularity=granularity)
    chapter_dir = output_dir / "semantic" / "source_chapters"
    reader_dir = output_dir / "chapters"
    manifest: list[dict[str, Any]] = []
    audit_chapters: list[dict[str, Any]] = []
    all_units: list[TranslationUnit] = []
    stitch_count = 0
    issues: list[dict[str, Any]] = []
    expected_files: set[str] = set()

    for index, entry in enumerate(ranges, start=1):
        title = entry["title"] or publication_title or f"第 {index} 章"
        chapter_id = entry["id"]
        filename = f"{index:03d}_{slugify(title)}.md"
        expected_files.add(filename)
        start, end = int(entry["pdf_page"]), int(entry["end_pdf_page"])

        typed: list[tuple[str, int, int]] = [(f"# {title}", start, start)]
        carry: tuple[str, int, int] | None = None
        for page in range(start, end + 1):
            page_blocks = blocks_by_page.get(page, [])
            if not page_blocks and carry is not None:
                typed.append(carry)
                carry = None
            for position, block in enumerate(page_blocks):
                block = normalise_urls(escape_unpaired_asterisks(block))
                if page == start and position == 0:
                    first_line, _, body = block.partition("\n")
                    if _normalised(re.sub(r"^#{1,6}\s+", "", first_line)) == _normalised(title):
                        if not body.strip():
                            continue
                        block = body.lstrip("\n")
                last_on_page = position == len(page_blocks) - 1
                if carry is not None:
                    if position == 0 and _is_plain_paragraph(block):
                        start_page = carry[1]
                        merged = join_across_pages(carry[0], block)
                        carry = None
                        stitch_count += 1
                        if (
                            last_on_page
                            and page < end
                            and _is_plain_paragraph(merged)
                            and not _ends_sentence(merged)
                        ):
                            carry = (merged, start_page, page)
                        else:
                            typed.append((merged, start_page, page))
                        continue
                    typed.append(carry)
                    carry = None
                if (
                    last_on_page
                    and page < end
                    and _is_plain_paragraph(block)
                    and not _ends_sentence(block)
                ):
                    carry = (block, page, page)
                    continue
                typed.append((block, page, page))
        if carry is not None:
            typed.append(carry)
            carry = None

        units, chapter_markdown = _emit_units(
            chapter_id, typed, filename, source_pdf.name
        )
        inventory = parse_markdown_footnotes(chapter_markdown)
        chapter_issues: list[dict[str, Any]] = []
        if not inventory.valid:
            chapter_issues.append(
                {
                    "code": "pdf_semantic_footnote_contract_invalid",
                    "message": "脚注引用与定义未形成一一闭环。",
                    "chapter_id": chapter_id,
                    "duplicate_definitions": list(inventory.duplicate_definitions),
                    "missing_definitions": list(inventory.missing_definitions),
                    "unused_definitions": list(inventory.unused_definitions),
                    "duplicate_references": list(inventory.duplicate_references),
                    "blocking": True,
                }
            )
            issues.extend(chapter_issues)

        _atomic_text(chapter_dir / filename, chapter_markdown)
        all_units.extend(units)
        manifest.append(
            {
                "id": chapter_id,
                "sequence": index,
                "level": int(entry.get("level") or 1),
                "index": str(entry.get("index") or ""),
                "kind": str(entry.get("kind") or "other"),
                "title": title,
                "display_title": title,
                "filename": filename,
                "printed_page": None,
                "pdf_page": start,
                "end_pdf_page": end,
                "granularity": granularity,
                "source_format": f"{source_mode}-semantic",
                "source_pages": f"{start}-{end}",
                "reviewed_override": False,
                "semantic_footnote_count": len(inventory.definitions),
                "semantic_issue_count": len(chapter_issues),
            }
        )
        audit_chapters.append(
            {
                "chapter_id": chapter_id,
                "filename": filename,
                "source_pages": f"{start}-{end}",
                "markdown_sha256": sha256_bytes(chapter_markdown.encode("utf-8")),
                "footnote_contract_sha256": markdown_footnote_contract_sha256(
                    chapter_markdown
                ),
                "footnote_count": len(inventory.definitions),
                "translation_unit_count": len(units),
                "issues": chapter_issues,
                "release_blocked": any(
                    issue.get("blocking", True) for issue in chapter_issues
                ),
            }
        )

    for directory in (chapter_dir, reader_dir):
        if not directory.is_dir():
            continue
        for stale in directory.glob("*.md"):
            if stale.name not in expected_files:
                stale.unlink()
    for filename in expected_files:
        _atomic_text(
            reader_dir / filename,
            (chapter_dir / filename).read_text(encoding="utf-8"),
        )

    summary = semantic_audit_summary(audit_chapters)
    summary.update(
        {
            "translation_unit_count": len(all_units),
            "stitched_paragraph_count": stitch_count,
            "stripped_line_count": len(stripped),
            "issue_count": summary.get("issue_count", 0) + len(issues),
            "blocking_issue_count": summary.get("blocking_issue_count", 0)
            + sum(bool(issue.get("blocking", True)) for issue in issues),
        }
    )
    summary["release_blocked"] = bool(summary["blocking_issue_count"])

    units_text = "".join(
        json.dumps(unit.to_dict(), ensure_ascii=False) + "\n" for unit in all_units
    )
    _atomic_json(output_dir / "chapters.json", manifest)
    _atomic_text(output_dir / "semantic" / "translation-units.jsonl", units_text)
    _atomic_json(output_dir / "semantic" / "source_toc.json", dict(toc_payload))

    audit = {
        "schema_version": SCHEMA_VERSION,
        "status": "blocked" if summary["release_blocked"] else "passed",
        "release_blocked": summary["release_blocked"],
        "generated_by": "core.reconstruct.semantic",
        "contract_mode": CONTRACT_MODE,
        "reconstructor_version": RECONSTRUCTOR_VERSION,
        "source": {
            "path": str(source_pdf),
            "name": source_pdf.name,
            "sha256": (
                hashlib.sha256(source_pdf.read_bytes()).hexdigest()
                if source_pdf.is_file()
                else hashlib.sha256(str(source_pdf).encode("utf-8")).hexdigest()
            ),
            "source_mode": source_mode,
        },
        "summary": summary,
        "issues": issues,
        "chapters": audit_chapters,
        "stripped_headers": stripped,
        "stitch_count": stitch_count,
    }
    audit_path = output_dir / "audit" / "semantic-reconstruction.json"
    _atomic_json(audit_path, audit)
    review = refresh_semantic_review(
        output_dir,
        create_decision_log=True,
        expected_reconstruction_sha256=sha256_bytes(audit_path.read_bytes()),
    )
    return {
        "status": audit["status"],
        "release_blocked": audit["release_blocked"],
        "chapter_count": len(manifest),
        "translation_unit_count": len(all_units),
        "stitch_count": stitch_count,
        "stripped_header_count": len(stripped),
        "manifest": str(output_dir / "chapters.json"),
        "chapters": str(reader_dir),
        "source_chapters": str(chapter_dir),
        "translation_units": str(output_dir / "semantic" / "translation-units.jsonl"),
        "audit": str(audit_path),
        "review_audit": str(review.audit_path),
        "review_status": review.resolution.status,
    }


def split_sentences(text: str) -> list[str]:
    return [part for part in _SENTENCE_SPLIT.split(text) if part.strip()]


__all__ = [
    "CONTRACT_MODE",
    "RECONSTRUCTOR_VERSION",
    "escape_unpaired_asterisks",
    "join_across_pages",
    "normalise_urls",
    "reconstruct_pdf_semantic_units",
    "slugify",
    "source_text",
    "split_blocks",
    "strip_running_furniture",
]