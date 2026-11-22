"""Conservative geometry reconstruction; all exclusions are explicit and auditable."""
from __future__ import annotations
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import math
import re
import statistics
from collections import Counter
from pathlib import Path

DEFAULT_WATERMARK_PATTERN = r"pdfFactory|fineprint\.com|S22PDF"
PAGE_NUMBER_RE = re.compile(r"^[·.\-—\s]*([0-9]{1,5}|[IVXLCDMivxlcdm]{1,7})[·.\-—\s]*$")
UNKNOWN_GLYPH_RE = re.compile(r"[□\ufffd]|\[\s*\]|<\/?(?:think|analysis)>|作为(?:一个)?AI|以下是.*(?:整理|识别)结果", re.I)


class StageGateError(ValueError):
    def __init__(self, message, details=None):
        super().__init__(message)
        self.details = details


def require(value, message):
    if not value:
        raise ValueError(message)


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def write(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)


def jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")


def evidence(items, expected, label):
    require(isinstance(items, list) and len(items) > 0, f"{label}: page and note required")
    covered = []
    for entry in items:
        require(isinstance(entry, dict) and isinstance(entry.get("note"), str) and entry["note"].strip(), f"{label}: page and note required")
        has_single = "pdf_page" in entry
        has_range = "start_page" in entry or "end_page" in entry
        has_list = "pdf_pages" in entry
        require((1 if has_single else 0) + (1 if has_range else 0) + (1 if has_list else 0) == 1, f"{label}: page and note required")
        if has_single:
            page_num = entry.get("pdf_page")
            require(type(page_num) is int, f"{label}: page and note required")
            covered.append(page_num)
        elif has_range:
            start_page, end_page = entry.get("start_page"), entry.get("end_page")
            require(type(start_page) is int and type(end_page) is int and start_page <= end_page, f"{label}: invalid page range")
            covered.extend(range(start_page, end_page + 1))
        else:
            page_list = entry.get("pdf_pages")
            require(isinstance(page_list, list) and len(page_list) > 0 and all(type(page_num) is int for page_num in page_list), f"{label}: invalid pdf_pages list")
            covered.extend(page_list)
    expected_set = set(expected)
    require(len(covered) == len(expected_set) and set(covered) == expected_set, f"{label}: exact page coverage required")


def load_ocr(workspace, manifest):
    from ingestion.book_pipeline import load_page_records
    records = load_page_records(workspace)
    result, issues, low = {}, [], []
    job_hashes = {}
    page_images = manifest.get("page_images", {})
    image_paths = {}
    for record in records:
        candidate = Path(page_images.get(str(record.pdf_page), "__missing__"))
        if candidate.is_file():
            image_paths[record.pdf_page] = candidate
    if len(image_paths) >= 32:
        with ThreadPoolExecutor(max_workers=8) as pool:
            image_shas = dict(zip(image_paths.keys(), pool.map(sha, image_paths.values())))
    else:
        image_shas = {page_num: sha(image_path) for page_num, image_path in image_paths.items()}
    for record in records:
        page = record.pdf_page
        try:
            notes = json.loads(record.notes)
            lines = notes["lines"]
            require(notes.get("ordering_version") == 3 and notes.get("reading_direction") == "horizontal", "horizontal v3 geometry required")
            require(isinstance(lines, list), "lines must be a list")
            for index, line in enumerate(lines):
                box = line.get("box")
                require(isinstance(line.get("text"), str) and isinstance(box, list) and len(box) == 4 and all(type(v) in (int, float) and math.isfinite(v) for v in box) and box[2] > box[0] and box[3] > box[1], "invalid line coordinates/text")
                require(type(line.get("score")) in (int, float) and 0 <= line["score"] <= 1, "invalid confidence")
                if line["score"] < .94:
                    low.append(dict(pdf_page=page, line_index=index))
            image = Path(page_images.get(str(page), "__missing__"))
            require(image.is_file(), "retained page image missing")
            job_path = image.parent.parent / "local_paddleocr_job.json"
            job_key = str(job_path)
            if job_key not in job_hashes:
                require(job_path.is_file(), "OCR job source provenance mismatch")
                job_bytes = job_path.read_bytes()
                job = json.loads(job_bytes.decode("utf-8"))
                require(job.get("source_pdf", {}).get("sha256") == manifest["source_sha256"], "OCR job source provenance mismatch")
                job_hashes[job_key] = hashlib.sha256(job_bytes).hexdigest()
            result[page] = dict(lines=lines, raw_text=record.text, image=str(image), image_sha256=image_shas[page], job_sha256=job_hashes[job_key])
        except (ValueError, KeyError, TypeError) as exc:
            issues.append(f"Page {page}: {exc}")
    if len(records) != len(result) or set(result) != set(range(1, manifest["page_count"] + 1)):
        issues.append("Full OCR page coverage required")
    return result, digest(result), issues, low


def _compile_exclude_patterns(raw_patterns):
    if raw_patterns is None:
        return []
    require(isinstance(raw_patterns, list), "exclude_patterns must be a list")
    compiled = []
    for entry in raw_patterns:
        if isinstance(entry, str):
            require(entry.strip(), "exclude_patterns regex must be nonempty")
            pattern_text, reason = entry, f"匹配审阅排除规则: {entry}"
        elif isinstance(entry, dict):
            pattern_text = entry.get("pattern")
            reason = entry.get("reason")
            require(isinstance(pattern_text, str) and pattern_text.strip() and isinstance(reason, str) and reason.strip(), "exclude_patterns dict requires pattern and reason")
        else:
            raise ValueError("exclude_patterns entries must be regex string or {pattern, reason}")
        try:
            compiled.append((re.compile(pattern_text, re.I), reason))
        except re.error as exc:
            raise ValueError(f"Invalid exclude_patterns regex {pattern_text!r}: {exc}") from exc
    return compiled


def validate_plan(plan, count):
    sections, excluded = plan.get("sections", []), plan.get("excluded_pages", [])
    require(sections and all(isinstance(s, dict) and isinstance(s.get("id"), str) and s["id"] and isinstance(s.get("title"), str) and s["title"].strip() and not re.search(r"[\n\r\x00]", s["title"]) and isinstance(s.get("pdf_pages"), list) and s["pdf_pages"] for s in sections), "Explicit nonempty sections with single-line titles required")
    require(len({s["id"] for s in sections}) == len(sections), "Duplicate section ids")
    require(all(e.get("role") and e.get("reason") for e in excluded), "Excluded pages need role and source reason")
    pages = [p for s in sections for p in s["pdf_pages"]] + [e.get("pdf_page") for e in excluded]
    require(all(type(p) is int for p in pages) and len(pages) == count and set(pages) == set(range(1, count + 1)), "Every PDF page must occur exactly once in sections/exclusions")
    overrides = plan.get("page_overrides") or []
    require(isinstance(overrides, list), "page_overrides must be a list")
    included = {p for s in sections for p in s["pdf_pages"]}
    defaults = plan.get("page_defaults")
    override_map = {}
    if defaults is not None:
        require(isinstance(defaults, dict) and "note_boundary_y" in defaults and isinstance(defaults.get("note"), str) and defaults["note"].strip(), "page_defaults requires reviewed note_boundary_y (null for none) and note")
        _compile_exclude_patterns(defaults.get("exclude_patterns"))
        for override in overrides:
            require(isinstance(override, dict) and type(override.get("pdf_page")) is int, "page_overrides entries require integer pdf_page")
            page_num = override["pdf_page"]
            require(page_num in included and page_num not in override_map, "page_overrides pdf_page must be a unique included body page")
            merged_override = dict(defaults)
            merged_override.update(override)
            if "exclude_patterns" in defaults and "exclude_patterns" in override:
                merged_override["exclude_patterns"] = list(defaults["exclude_patterns"]) + list(override["exclude_patterns"])
            require("note_boundary_y" in merged_override and isinstance(merged_override.get("note"), str) and merged_override["note"].strip(), "Every body page needs reviewed note_boundary_y (null for none) and note")
            _compile_exclude_patterns(merged_override.get("exclude_patterns"))
            override_map[page_num] = merged_override
        for page_num in included:
            if page_num not in override_map:
                resolved = dict(defaults)
                resolved["pdf_page"] = page_num
                override_map[page_num] = resolved
    else:
        require(len(overrides) == len(included) and {o.get("pdf_page") for o in overrides} == included, "Each body page needs explicit geometry decisions")
        for override in overrides:
            require("note_boundary_y" in override and override.get("note"), "Every body page needs reviewed note_boundary_y (null for none) and note")
            _compile_exclude_patterns(override.get("exclude_patterns"))
            override_map[override["pdf_page"]] = override
    budget = plan.get("chunk_chars", 2400)
    require(type(budget) is int and 200 <= budget <= 20000, "chunk_chars must be 200..20000")
    return override_map, budget



def order_body(body, override):
    split = override.get("column_split_x")
    bottom = override.get("column_bottom_y")
    if split is None and bottom is None:
        body.sort(key=lambda row: (row["y"], row["x"]))
        return body
    require(type(split) in (int, float) and type(bottom) in (int, float) and split > 0 and bottom > 0, "column_split_x and column_bottom_y must both be positive numbers")
    columns = [row for row in body if row["y"] < bottom]
    rest = [row for row in body if row["y"] >= bottom]
    left = sorted((row for row in columns if row["x"] < split), key=lambda row: (row["y"], row["x"]))
    right = sorted((row for row in columns if row["x"] >= split), key=lambda row: (row["y"], row["x"]))
    rest.sort(key=lambda row: (row["y"], row["x"]))
    return left + right + rest


def _validate_low_confidence_review(review, low, ledger):
    checked = review.get("low_confidence_lines", [])
    require(isinstance(checked, list), "low_confidence_lines must be a list")
    reviewed_keys = set()
    for entry in checked:
        require(isinstance(entry, dict) and isinstance(entry.get("note"), str) and entry["note"].strip(), "Every low-confidence line needs a source review note")
        if "line_indices" in entry:
            page_num = entry.get("pdf_page")
            indices = entry.get("line_indices")
            require(type(page_num) is int and isinstance(indices, list) and len(indices) > 0 and all(type(idx) is int for idx in indices), "Every low-confidence line needs a source review note")
            for idx in indices:
                require((page_num, idx) not in reviewed_keys, "Duplicate low-confidence line review")
                reviewed_keys.add((page_num, idx))
        else:
            page_num, line_idx = entry.get("pdf_page"), entry.get("line_index")
            require(type(page_num) is int and type(line_idx) is int, "Every low-confidence line needs a source review note")
            require((page_num, line_idx) not in reviewed_keys, "Duplicate low-confidence line review")
            reviewed_keys.add((page_num, line_idx))
    all_low_keys = {(item["pdf_page"], item["line_index"]) for item in low}
    excluded_note = review.get("excluded_low_confidence_note")
    if isinstance(excluded_note, str) and excluded_note.strip():
        body_keys = {(row["pdf_page"], row["line_index"]) for row in ledger if row["role"] == "body"}
        required_keys = all_low_keys & body_keys
        require(reviewed_keys.issubset(all_low_keys) and required_keys.issubset(reviewed_keys), "Every low-confidence line needs a source review note")
    else:
        require(reviewed_keys == all_low_keys, "Every low-confidence line needs a source review note")


def _build_body(manifest, plan, records, *, collect_issues=False):
    from publication.docx_translation import needs_translation
    overrides, budget = validate_plan(plan, manifest["page_count"])
    issues = []

    def record_issue(code, message, **extra):
        if collect_issues:
            issues.append(dict(code=code, message=message, **extra))
        else:
            raise StageGateError(message, details=[dict(code=code, message=message, **extra)])

    corrections = {}
    for item in plan.get("corrections", []):
        key = (item.get("pdf_page"), item.get("line_index"))
        require(key not in corrections and key[0] in records and type(key[1]) is int and 0 <= key[1] < len(records[key[0]]["lines"]), "Invalid/duplicate correction")
        require(item.get("reason") and item.get("before") == records[key[0]]["lines"][key[1]]["text"] and isinstance(item.get("after"), str) and item.get("evidence_image_sha256") == records[key[0]]["image_sha256"], "Correction requires exact original line and current image evidence")
        require(key[0] in overrides, "Corrections belong to body pages; excluded source remains raw")
        require(len(re.findall(r"…+",item["after"])) <= len(re.findall(r"…+",item["before"])), "Introduced ellipsis may hide omitted source text")
        corrections[key] = item
    paragraphs, ledger, archive = [], [], []
    page_sizes = {}
    for section in plan["sections"]:
        section_rows = []
        last_indent = None
        last_width = None
        for page in section["pdf_pages"]:
            data, override = records[page], overrides[page]
            if page not in page_sizes:
                from PIL import Image
                with Image.open(data["image"]) as image:
                    page_sizes[page] = image.size
            width, height = page_sizes[page]
            boundary, header = override["note_boundary_y"], override.get("header_bottom_y", 0)
            if not (type(header) in (int, float) and 0 <= header < height and (boundary is None or type(boundary) in (int, float) and header <= boundary <= height)):
                record_issue("invalid_boundary", f"Invalid header/note boundary on page {page}", pdf_page=page, header_bottom_y=header, note_boundary_y=boundary, image_height=height)
                continue
            compiled_patterns = _compile_exclude_patterns(override.get("exclude_patterns"))
            page_number_min_y = override.get("footer_page_number_min_y")
            if page_number_min_y is not None:
                require(type(page_number_min_y) in (int, float) and 0 < page_number_min_y <= height, f"Invalid footer_page_number_min_y on page {page}")
            margin_max_chars = override.get("margin_noise_max_chars")
            margin_left_x = override.get("margin_left_x")
            margin_right_x = override.get("margin_right_x")
            sets = {}
            for key in ("exclude_line_indices", "diagram_line_indices", "heading_line_indices", "paragraph_start_line_indices", "opening_title_line_indices"):
                values = override.get(key, [])
                require(isinstance(values, list) and len(values) == len(set(values)) and all(type(i) is int and 0 <= i < len(data["lines"]) for i in values), f"Invalid {key}")
                sets[key] = set(values)
            require(not (sets["diagram_line_indices"] & sets["heading_line_indices"]), "Conflicting line kinds")
            body = []
            page_digest = digest(data)
            for index, line in enumerate(data["lines"]):
                x, y, right, bottom = line["box"]
                role = "body"
                reason = None
                if index in sets["exclude_line_indices"]: role = "excluded-noise"
                elif bottom <= header: role = "header"
                elif boundary is not None and y >= boundary: role = "note"
                elif index in sets["opening_title_line_indices"]:
                    require(page == section["pdf_pages"][0] and line["text"] in section.get("opening_title_aliases", []), "Opening title exclusion requires exact reviewed alias at chapter start")
                    role = "opening-title"
                else:
                    stripped_text = line["text"].strip()
                    for pattern_re, pattern_reason in compiled_patterns:
                        if pattern_re.search(line["text"]):
                            role = "excluded-pattern"
                            reason = pattern_reason
                            break
                    if role == "body" and page_number_min_y is not None and y >= page_number_min_y and PAGE_NUMBER_RE.fullmatch(stripped_text):
                        role = "page-number"
                        reason = f"页脚页码 (y>={page_number_min_y})"
                    if role == "body" and margin_max_chars is not None and len(stripped_text) <= margin_max_chars:
                        if (margin_left_x is not None and right <= margin_left_x) or (margin_right_x is not None and x >= margin_right_x):
                            role = "margin-noise"
                            reason = "页缘短碎片按审阅规则排除"
                edited = corrections.get((page, index))
                text = edited["after"] if edited else line["text"]
                entry = dict(pdf_page=page, line_index=index, role=role, raw_text=line["text"], text=text, raw_page_sha256=page_digest, image_sha256=data["image_sha256"], decision_note=override["note"], correction=edited)
                if reason:
                    entry["reason"] = reason
                ledger.append(entry)
                if role != "body":
                    archive.append(entry)
                    continue
                if not text.strip():
                    record_issue("empty_body_line", f"Empty body line requires explicit exclusion decision (page {page}, line {index})", pdf_page=page, line_index=index)
                    continue
                kind = "diagram" if index in sets["diagram_line_indices"] else "heading" if index in sets["heading_line_indices"] else "body"
                body.append(dict(text=text, x=x, y=y, right=right, bottom=bottom, height=bottom-y, kind=kind, forced=index in sets["paragraph_start_line_indices"], refs=[dict(pdf_page=page, line_index=index)]))
            body = order_body(body, override)
            if not body:
                record_issue("empty_body_page", f"Included page {page} has no body lines; classify explicitly as excluded", pdf_page=page, section_id=section["id"])
                continue
            median = statistics.median(r["height"] for r in body)
            merged = []
            for row in body:
                if merged and row["kind"] == merged[-1]["kind"] == "body" and not row["forced"] and abs((row["y"]+row["bottom"]-merged[-1]["y"]-merged[-1]["bottom"])/2) < median*.4:
                    prev = merged[-1]
                    pieces = prev.setdefault("pieces", [(prev["x"], prev["right"], prev["text"])])
                    candidate_pieces = sorted(pieces + [(row["x"], row["right"], row["text"])])
                    if not all(right_piece[0] >= left_piece[1] - median*.3 for left_piece, right_piece in zip(candidate_pieces, candidate_pieces[1:])):
                        record_issue(
                            "overlap_fragments",
                            f"Overlapping OCR fragments on page {page} need source repair",
                            pdf_page=page,
                            line_indices=[ref["line_index"] for ref in prev["refs"] + row["refs"]],
                            texts=[prev["text"], row["text"]],
                        )
                        merged.append(row)
                        continue
                    pieces[:] = candidate_pieces
                    prev["text"] = ""
                    for _, _, part in pieces: prev["text"] = join(prev["text"], part)
                    prev["x"], prev["right"] = pieces[0][0], max(p[1] for p in pieces)
                    prev["refs"] += row["refs"]
                else: merged.append(row)
            baseline = override.get("column_left", min(r["x"] for r in merged))
            for i, row in enumerate(merged):
                previous = merged[i-1] if i else None
                following = merged[i+1] if i+1 < len(merged) else None
                continuing_indent = (previous is not None and abs(row["x"]-previous["x"])<median*.6 and previous["right"]>=row["right"]-median*1.25) or (previous is None and last_indent is not None and abs((row["x"]-baseline)/median-last_indent)<.6 and last_width>=row["right"]-row["x"]-median*1.25)
                first_indent = following is not None and row["x"] - following["x"] > median*1.15 and not continuing_indent
                entering_indent = row["x"] - baseline > median*1.35 and (previous["x"]-baseline < median*.6 if previous is not None else last_indent is None or last_indent<.6)
                gap = previous and row["y"] - previous["bottom"] > median*1.4
                start = row["forced"] or first_indent or entering_indent or gap or row["kind"] != "body" or not section_rows or section_rows[-1]["kind"] != "body"
                if start:
                    section_rows.append(dict(section_id=section["id"], chapter_title=section["title"], text=row["text"], kind=row["kind"], source_lines=row["refs"]))
                else:
                    section_rows[-1]["text"] = join(section_rows[-1]["text"], row["text"])
                    section_rows[-1]["source_lines"] += row["refs"]
                last_indent=(row["x"]-baseline)/median
                last_width=row["right"]-row["x"]
        paragraphs += section_rows
    for excluded in plan["excluded_pages"]:
        page = excluded["pdf_page"]
        page_digest = digest(records[page])
        for index, line in enumerate(records[page]["lines"]):
            entry = dict(pdf_page=page, line_index=index, role=excluded["role"], reason=excluded["reason"], text=line["text"], raw_page_sha256=page_digest)
            ledger.append(entry); archive.append(entry)
        archive.append(dict(pdf_page=page, role=excluded["role"], reason=excluded["reason"], raw_text=records[page]["raw_text"], raw_page_sha256=page_digest))
    if not collect_issues:
        expected={(page,i) for page,data in records.items() for i in range(len(data["lines"]))}
        require(len(ledger)==len(expected) and {(r["pdf_page"],r["line_index"]) for r in ledger}==expected, "OCR line coverage mismatch")
        body_keys=Counter((r["pdf_page"],r["line_index"]) for r in ledger if r["role"]=="body")
        consumed=Counter((r["pdf_page"],r["line_index"]) for p in paragraphs for r in p["source_lines"])
        require(consumed==body_keys, "Body line consumed more than once or silently lost")
    for paragraph in paragraphs:
        text = paragraph["text"]
        pdf_pages = list(dict.fromkeys(r["pdf_page"] for r in paragraph["source_lines"]))
        paragraph["pdf_pages"] = pdf_pages
        if len(text) > budget:
            record_issue(
                "paragraph_over_budget",
                f"Paragraph exceeds chunk budget ({len(text)} > {budget}, pages {pdf_pages}); raise reviewed budget without splitting original paragraph",
                pdf_pages=pdf_pages,
                section_id=paragraph["section_id"],
                length=len(text),
                budget=budget,
                source_lines=paragraph["source_lines"][:4],
                text=text[:120],
            )
        if UNKNOWN_GLYPH_RE.search(text):
            record_issue(
                "unknown_glyph",
                f"Unknown glyph, empty note marker or model trace remains (pages {pdf_pages}): {text[:80]}",
                pdf_pages=pdf_pages,
                section_id=paragraph["section_id"],
                source_lines=paragraph["source_lines"],
                text=text[:120],
            )
        if not (paragraph["kind"] == "diagram" or not needs_translation(text) or re.search(r"[\u4e00-\u9fff]", text)):
            record_issue(
                "foreign_prose",
                f"Foreign prose paragraph requires reviewed handling (pages {pdf_pages}): {text[:80]}",
                pdf_pages=pdf_pages,
                section_id=paragraph["section_id"],
                source_lines=paragraph["source_lines"],
                text=text[:120],
            )
        if text.startswith(("#", "```")):
            record_issue(
                "markdown_prefix",
                f"Markdown control prefix requires source-specific adapter (pages {pdf_pages}): {text[:80]}",
                pdf_pages=pdf_pages,
                section_id=paragraph["section_id"],
                source_lines=paragraph["source_lines"],
                text=text[:120],
            )
        paragraph["paragraph_id"]=digest(dict(source=manifest["source_sha256"],section=paragraph["section_id"],lines=paragraph["source_lines"]))
    return paragraphs, ledger, archive, budget, issues


def lint_plan(workspace, manifest, plan, records):
    paragraphs, ledger, archive, budget, issues = _build_body(manifest, plan, records, collect_issues=True)
    summary = dict(Counter(item["code"] for item in issues))
    return dict(
        ok=len(issues) == 0,
        issue_count=len(issues),
        summary=summary,
        issues=issues,
        paragraphs=len(paragraphs),
        lines=len(ledger),
        archived_lines=len(archive),
        chunk_chars=budget,
    )


def draft_plan(manifest, records, *, watermark_regex=None):
    page_count = manifest["page_count"]
    from PIL import Image
    heights = []
    line_text_pages = Counter()
    for page_num, data in sorted(records.items()):
        with Image.open(data["image"]) as img:
            heights.append(img.size[1])
        seen_on_page = set()
        for line in data["lines"]:
            text = line["text"].strip()
            if text and len(text) <= 80 and text not in seen_on_page:
                seen_on_page.add(text)
                line_text_pages[text] += 1
    median_height = int(statistics.median(heights)) if heights else 3500
    patterns = [dict(pattern=watermark_regex or DEFAULT_WATERMARK_PATTERN, reason="扫描软件页脚水印按规则排除")]
    if page_count >= 10:
        min_hits = max(5, int(page_count * 0.25))
        default_re = re.compile(watermark_regex or DEFAULT_WATERMARK_PATTERN, re.I)
        for text, hits in line_text_pages.most_common(5):
            if hits >= min_hits and not default_re.search(text) and not PAGE_NUMBER_RE.fullmatch(text):
                patterns.append(dict(pattern=re.escape(text), reason=f"在 {hits}/{page_count} 页重复出现的页眉/水印候选"))
    compiled = _compile_exclude_patterns(patterns)
    footer_min_y = int(median_height * 0.88)
    excluded_pages = []
    body_pages = []
    for page_num in range(1, page_count + 1):
        data = records.get(page_num)
        lines = data["lines"] if data else []
        remaining = []
        for line in lines:
            stripped = line["text"].strip()
            if not stripped:
                continue
            if any(pat.search(line["text"]) for pat, _ in compiled):
                continue
            if line["box"][1] >= footer_min_y and PAGE_NUMBER_RE.fullmatch(stripped):
                continue
            remaining.append(line)
        if not remaining:
            excluded_pages.append(dict(pdf_page=page_num, role="blank-or-plate", reason="草案候选：去除水印与页码后无正文行，请核对原图"))
        else:
            body_pages.append(page_num)
    if not body_pages and page_count > 0:
        body_pages = [1]
        excluded_pages = [item for item in excluded_pages if item["pdf_page"] != 1]
    plan = dict(
        chunk_chars=2400,
        page_defaults=dict(
            header_bottom_y=0,
            note_boundary_y=None,
            footer_page_number_min_y=footer_min_y,
            exclude_patterns=patterns,
            note="草案默认规则：横排单栏无页下注，请核对封面、目录、章首与注释页后再补充 page_overrides。",
        ),
        sections=[dict(id="body", title=manifest["title"], pdf_pages=body_pages)],
        excluded_pages=excluded_pages,
        page_overrides=[],
        corrections=[],
    )
    diagnostics = lint_plan(None, manifest, plan, records) if len(records) == page_count else dict(ok=False, issue_count=1, summary={"incomplete_ocr": 1}, issues=[dict(code="incomplete_ocr", message=f"OCR covers {len(records)}/{page_count} pages")])
    return dict(status="drafted", plan=plan, diagnostics=diagnostics, stats=dict(page_count=page_count, body_pages=len(body_pages), excluded_pages=len(excluded_pages), median_height=median_height))


def reconstruct(workspace, manifest, plan, review, plan_sha, records, ocr_sha, low):
    for key, value in dict(source_sha256=manifest["source_sha256"], plan_sha256=plan_sha, ocr_sha256=ocr_sha).items():
        require(review.get(key) == value, f"Source review {key} is stale")
    require(review.get("reviewer") and review.get("note"), "Source reviewer/note required")
    evidence(review.get("checked_pages"), range(1, manifest["page_count"] + 1), "Source review")
    paragraphs, ledger, archive, budget, _ = _build_body(manifest, plan, records, collect_issues=False)
    _validate_low_confidence_review(review, low, ledger)
    markdown = []
    for section in plan["sections"]:
        markdown.append("# " + section["title"])
        markdown.extend(("## " if p["kind"] == "heading" else "") + p["text"] for p in paragraphs if p["section_id"] == section["id"])
    (workspace / "source.md").write_text("\n\n".join(markdown) + "\n", encoding="utf-8")
    jsonl(workspace / "正文段落.jsonl", paragraphs)
    jsonl(workspace / "archive/非正文材料.jsonl", [line for line in archive if line["role"] != "note"])
    jsonl(workspace / "archive/页下注释.jsonl", [line for line in archive if line["role"] == "note"])
    jsonl(workspace / "audit/cleaning-ledger.jsonl", ledger)
    return dict(paragraphs=len(paragraphs), lines=len(ledger), archived_lines=len(archive), chunk_chars=budget)


def join(left, right):
    return left + (" " if re.search(r"[A-Za-z0-9]$", left) and re.match(r"[A-Za-z0-9]", right) else "") + right
