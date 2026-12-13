from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from translation_agent.knowledge.kb_translation import plan_translation
from translation_agent.knowledge.rag_apparatus import load_apparatus
from translation_agent.knowledge.rag_knowledge_base import (KNOWLEDGE_FIELDS, _atomic_write_text, load_knowledge_rows,)
from translation_agent.runtime.http_pool import PooledHttpClient

_CLOUD_KB_HTTP = PooledHttpClient(max_idle=8, timeout=120.0)


class ForeignLanguageGateError(ValueError):
    pass

DEFAULT_SPACE_ID = "translation-agent-kb"
CLOUD_RECEIPT_FILENAME = "cloud-registration.json"
DEFAULT_MAX_ARTIFACT_BYTES = 2_200_000
DEFAULT_MAX_SECTION_CHARS = 3_800
DEFAULT_MAX_SECTIONS_PER_BOOK = 50
DEFAULT_LIBRARY_VERIFY_TIMEOUT_SECONDS = 60.0
DEFAULT_LIBRARY_POLL_INTERVAL_SECONDS = 1.5

_SAFE_WORKSPACE_RE = re.compile(r"^[^/\\\x00.][^/\\\x00]{0,180}$")
_ROW_ID_RE = re.compile(r"^[0-9a-f]{40}$")
_LLM_LEAK_RE = re.compile(r"(?:请提供需要翻译|原文内容为空[，,]我无法(?:进行)?翻译|" r"由于您提供的原文内容为空|"
    r"^\s*(?:以下(?:是|为)(?:中文)?(?:译文|翻译)|(?:中文)?(?:译文|翻译)如下)[:：]|" r"作为(?:一个|一名)?\s*(?:AI|人工智能)|As an AI\b|"
    r"Here is the (?:Chinese )?translation|I (?:cannot|can't) (?:read|translate))", re.MULTILINE | re.I,)
_DOUBT_MARKER_RE = re.compile(r"\[(?:(?:原文|OCR|人名|书名)?存疑(?:[：:,，][^\[\]\n]{0,80})?|无法辨认|空白页|脚注缺失)\]")

_NMEM_FALLBACK_PATHS = ("/usr/local/bin/nmem", "/opt/homebrew/bin/nmem",)

_PURGE_ROOT_FILES = ("chapters.json", "source.md", "正文段落.jsonl", "toc.json", "reconstruction-plan.json", "source-review.json",)

_PURGE_SUBDIRS = ("chapters", "pages", "archive", ".translation-cache", ".page_locks",)

_PURGE_AUDIT_SUBDIRS = ("word-render", "vertical-word-render",)

def _short_hash(text: str, length: int = 12) -> str: return hashlib.sha1(text.encode("utf-8")).hexdigest()[:length]

def _safe_filename(name: str, max_len: int = 90) -> str:
    cleaned = re.sub(r"[\\/:*?\"<>|\x00-\x1f]+", "_", name).strip().strip(".")
    if len(cleaned) > max_len: cleaned = f"{cleaned[:max_len - 9].rstrip()}_{_short_hash(name, 8)}"
    return cleaned or "book"

def _compact_book_label(workspace: str) -> str:
    cleaned = re.sub(r"\s*\(z-library\.sk[^)]*\)", "", workspace, flags=re.I).strip()
    if len(cleaned) > 50: return cleaned[:48].rstrip() + "…"
    return cleaned

def _excerpt_text(full_text: str, max_chars: int = DEFAULT_MAX_SECTION_CHARS) -> str:
    text = full_text.strip()
    if len(text) <= max_chars: return text
    head_len = int(max_chars * 0.58)
    mid_len = int(max_chars * 0.20)
    tail_len = max_chars - head_len - mid_len - 40
    mid_start = max(head_len, (len(text) - mid_len) // 2)
    return (f"{text[:head_len].rstrip()}\n\n" f"[…中段节选，完整原文见关联 Artifact…]\n\n" f"{text[mid_start:mid_start + mid_len].strip()}\n\n"
        f"[…尾段节选…]\n\n" f"{text[-tail_len:].lstrip()}")

def _resolve_nmem_bin() -> str:
    env_bin = os.getenv("NMEM_BIN", "").strip()
    if env_bin:
        candidate = Path(env_bin).expanduser()
        if candidate.is_file(): return str(candidate)
        found_env = shutil.which(env_bin)
        if found_env: return found_env
        raise RuntimeError(f"Configured NMEM_BIN does not exist: {env_bin}")

    found = shutil.which("nmem")
    if found: return found

    home_candidate = Path.home() / ".local" / "bin" / ("nmem.exe" if os.name == "nt" else "nmem")
    for raw in (*_NMEM_FALLBACK_PATHS, str(home_candidate)):
        path = Path(raw)
        if path.is_file(): return str(path)

    raise RuntimeError("nmem CLI executable not found in PATH (/usr/local/bin/nmem, "
        "/opt/homebrew/bin/nmem, ~/.local/bin/nmem). Install nmem-cli or set NMEM_BIN.")

def _run_nmem(args: Sequence[str], *, stdin_text: str | None = None, retries: int = 5, timeout: float = 120.0,) -> dict[str, Any]:
    nmem_bin = _resolve_nmem_bin()
    last_err = ""
    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",}
    for attempt in range(1, retries + 1):
        try:
            proc = subprocess.run([nmem_bin, *args], input=stdin_text, text=True, encoding="utf-8", errors="replace",
                capture_output=True, timeout=timeout, env=env, check=False,)
        except subprocess.TimeoutExpired as exc:
            last_err = f"timeout after {timeout}s: {exc}"
        else:
            if proc.returncode == 0:
                out = (proc.stdout or "").strip()
                if not out: return {"ok": True}
                parsed = json.loads(out)
                if isinstance(parsed, dict): return parsed
                return {"ok": True, "data": parsed}
            last_err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        if attempt < retries: time.sleep(min(1.5 * (1.7 ** (attempt - 1)), 20.0))
    raise RuntimeError(f"nmem {' '.join(args[:4])} failed after {retries} attempts: {last_err[:320]}")

def _infer_workspace_name(kb_path: Path, workspace_name: str | None = None) -> str:
    if workspace_name and workspace_name.strip(): return workspace_name.strip()
    ws_dir = kb_path.parent
    if ws_dir.parent.name == "editions" and ws_dir.parent.parent != ws_dir.parent: return ws_dir.parent.parent.name
    return ws_dir.name

def load_workspace_rows(kb_path: Path | str, *, workspace_name: str | None = None,
) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]]:
    resolved = Path(kb_path).expanduser().resolve()
    rows = load_knowledge_rows(resolved)
    apparatus = load_apparatus(resolved, rows)
    ws_name = _infer_workspace_name(resolved, workspace_name)

    enriched: list[dict[str, Any]] = []
    canonical_raw: list[dict[str, Any]] = []
    for seq, row in enumerate(rows, start=1):
        rid = str(row["id"])
        content = str(row["content"])
        weight = float(apparatus.get(rid, {}).get("default_weight", 1.0)) if apparatus else 1.0
        content_sha256 = hashlib.sha256(content.encode("utf-8")).hexdigest()
        canonical_row = {field: row[field] for field in KNOWLEDGE_FIELDS}
        canonical_raw.append(canonical_row)
        enriched.append({**canonical_row, "workspace": ws_name, "seq": seq, "content_sha256": content_sha256,
                "apparatus_weight": weight,})
    return ws_name, enriched, canonical_raw

def validate_workspace_for_cloud(workspace_name: str, rows: Sequence[Mapping[str, Any]],) -> list[dict[str, Any]]:
    errors: list[dict[str, Any]] = []
    ws = workspace_name.strip()
    if not ws or not _SAFE_WORKSPACE_RE.match(ws) or ".." in ws:
        errors.append({"code": "invalid_workspace_name", "message": f"Unsafe workspace name: {ws!r}"})
    if ".before-" in ws or ws.endswith("-local"):
        errors.append({"code": "backup_workspace_rejected", "message": f"Refusing backup/local workspace: {ws}"})

    if not rows:
        errors.append({"code": "empty_rows", "message": "Knowledge base contains zero rows"})
        return errors

    seen_ids: set[str] = set()
    llm_leaks = 0
    doubt_markers = 0
    for idx, row in enumerate(rows, start=1):
        if any(field not in row for field in KNOWLEDGE_FIELDS):
            errors.append({"code": "invalid_fields", "line": idx, "message": "Missing canonical fields"})
            continue
        rid = row.get("id")
        if not isinstance(rid, str) or not _ROW_ID_RE.match(rid) or rid in seen_ids:
            errors.append({"code": "invalid_or_duplicate_id", "line": idx, "id": rid})
            continue
        seen_ids.add(rid)
        if type(row.get("chapter_order")) is not int: errors.append({"code": "invalid_chapter_order", "line": idx})
        content = row.get("content")
        title = row.get("title")
        chapter_id = row.get("chapter_id")
        if not all(isinstance(v, str) and v.strip() for v in (content, title, chapter_id)):
            errors.append({"code": "empty_text_field", "line": idx})
            continue
        assert isinstance(content, str)
        if _LLM_LEAK_RE.search(content): llm_leaks += 1
        doubt_markers += len(_DOUBT_MARKER_RE.findall(content))

    if llm_leaks:
        errors.append({"code": "llm_refusal_or_preamble_leak", "count": llm_leaks,
                "message": f"Rejected: {llm_leaks} chunks contain LLM refusal/preamble leakage",})
    if doubt_markers:
        errors.append({"code": "unresolved_uncertainty_markers", "count": doubt_markers,
                "message": f"Rejected: {doubt_markers} unresolved [存疑]/[无法辨认] markers",})
    return errors

def build_book_markdown_volumes(workspace: str, rows: Sequence[Mapping[str, Any]], *, origin_machine: str = "unified",
    max_volume_bytes: int = DEFAULT_MAX_ARTIFACT_BYTES,) -> list[dict[str, Any]]:
    ordered_rows = [dict(r) for r in rows]
    total_chars = sum(len(str(r["content"])) for r in ordered_rows)
    kb_hash = hashlib.sha256("\n".join(str(r["content_sha256"]) for r in ordered_rows).encode("utf-8")).hexdigest()[:16]

    volumes: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    cur_bytes = 0
    for row in ordered_rows:
        est = len(str(row["content"]).encode("utf-8")) + len(str(row["title"]).encode("utf-8")) + 120
        if cur and cur_bytes + est > max_volume_bytes:
            volumes.append(cur)
            cur = []
            cur_bytes = 0
        cur.append(row)
        cur_bytes += est
    if cur: volumes.append(cur)

    result: list[dict[str, Any]] = []
    base = _safe_filename(workspace)
    multi = len(volumes) > 1
    for vol_idx, vol_rows in enumerate(volumes, 1):
        filename = f"{base}__vol{vol_idx:02d}of{len(volumes):02d}.md" if multi else f"{base}.md"
        header = [f"# {workspace}" + (f" (卷 {vol_idx}/{len(volumes)})" if multi else ""), "", f"- **Workspace**: `{workspace}`",
            f"- **Origin**: `{origin_machine}`", f"- **Book Chunks / Chars**: {len(ordered_rows)} chunks / {total_chars:,} chars",
            f"- **Volume Chunks**: {len(vol_rows)} chunks (`{vol_rows[0]['id'][:12]}`..`{vol_rows[-1]['id'][:12]}`)",
            f"- **Book Digest**: `sha256:{kb_hash}`", "", "---", "",]
        body_parts: list[str] = list(header)
        last_title: str | None = None
        for row in vol_rows:
            title = str(row["title"] or "").strip()
            if title and title != last_title:
                body_parts.append(f"## {title}\n")
                last_title = title
            body_parts.append(f"<!-- chunk_id:{row['id']} order:{row['chapter_order']} sha256:{str(row['content_sha256'])[:16]} -->\n"
                f"{str(row['content']).strip()}\n")
        md_text = "\n".join(body_parts).replace("\r\n", "\n")
        md_bytes = md_text.encode("utf-8")
        full_sha256 = hashlib.sha256(md_bytes).hexdigest()
        result.append({"vol_index": vol_idx, "vol_total": len(volumes), "filename": filename,
                "chunk_ids": [str(r["id"]) for r in vol_rows], "markdown": md_text, "sha256": full_sha256[:16],
                "full_sha256": full_sha256, "size_bytes": len(md_bytes),})
    return result

def build_semantic_memory_cards(workspace: str, rows: Sequence[Mapping[str, Any]], *, volume_map: Sequence[Mapping[str, Any]],
    origin_machine: str = "unified", max_section_chars: int = DEFAULT_MAX_SECTION_CHARS,
    max_sections_per_book: int = DEFAULT_MAX_SECTIONS_PER_BOOK,) -> list[dict[str, Any]]:
    chunk_to_source: dict[str, str] = {}
    all_source_ids: list[str] = []
    for vol in volume_map:
        sid = str(vol.get("source_id") or "")
        if sid:
            all_source_ids.append(sid)
            for cid in vol.get("chunk_ids", []): chunk_to_source[str(cid)] = sid

    book_hash8 = _short_hash(workspace, 8)
    book_hash12 = _short_hash(workspace, 12)
    short_label = _compact_book_label(workspace)
    total_chars = sum(len(str(r["content"])) for r in rows)
    book_digest = hashlib.sha256("\n".join(str(r["content_sha256"]) for r in rows).encode("utf-8")).hexdigest()[:16]

    chapters: list[tuple[tuple[str, str], list[Mapping[str, Any]]]] = []
    for row in rows:
        if float(row.get("apparatus_weight", 1.0)) <= 0.3: continue
        key = (str(row["chapter_id"]), str(row["title"]))
        if not chapters or chapters[-1][0] != key: chapters.append((key, [row]))
        else:
            chapters[-1][1].append(row)
    if not chapters: chapters = [(("all", workspace), list(rows))]

    unique_titles: list[str] = []
    for (_, title), _ in chapters:
        t = title.strip()
        if t and (not unique_titles or unique_titles[-1] != t): unique_titles.append(t)
    toc_preview = " / ".join(unique_titles[:60])
    if len(unique_titles) > 60: toc_preview += f" …（共 {len(unique_titles)} 章节，完整目录见全文 Artifact）"

    opening_text = "\n\n".join(str(r["content"]).strip() for r in chapters[0][1][:2])
    master_header = ("[类型] 书目总览卡 (Book Master)\n" f"[书名] {workspace}\n"
        f"[来源] {origin_machine} | 切片: {len(rows)} | 正文字数: {total_chars:,} | 摘要哈希: {book_digest}\n"
        f"[全文 Artifact] {', '.join(all_source_ids) if all_source_ids else 'N/A'}\n" f"[章节目录] {toc_preview}\n\n" "[开篇导读]\n")
    remaining_for_opening = max(600, max_section_chars - len(master_header))
    master_content = master_header + _excerpt_text(opening_text, remaining_for_opening)
    cards: list[dict[str, Any]] = [{"id": f"kb-book-{book_hash12}", "title": f"《{short_label}》· 全书总览与目录", "importance": 0.85,
            "labels": ["book-rag", "book-master"], "content": master_content, "digest": book_digest,}]

    merged: list[dict[str, Any]] = []
    for (_, title), crows in chapters:
        clen = sum(len(str(x["content"])) for x in crows)
        if merged and merged[-1]["chars"] + clen <= 3600 and len(merged[-1]["titles"]) < 12:
            merged[-1]["rows"].extend(crows)
            merged[-1]["chars"] += clen
            if title not in merged[-1]["titles"]:
                merged[-1]["titles"].append(title)
        else:
            merged.append({"titles": [title], "rows": list(crows), "chars": clen})

    if len(merged) > max_sections_per_book:
        bucketed: list[dict[str, Any]] = []
        n = len(merged)
        for b in range(max_sections_per_book):
            start = (b * n) // max_sections_per_book
            end = ((b + 1) * n) // max_sections_per_book
            slice_items = merged[start:end]
            if not slice_items: continue
            b_titles: list[str] = []
            b_rows: list[Mapping[str, Any]] = []
            for item in slice_items:
                for t in item["titles"]:
                    if t not in b_titles: b_titles.append(t)
                b_rows.extend(item["rows"])
            bucketed.append({"titles": b_titles, "rows": b_rows, "chars": sum(len(str(r["content"])) for r in b_rows),})
        sections = bucketed
    else:
        sections = merged

    for sec_idx, sec in enumerate(sections, 1):
        s_rows = sec["rows"]
        titles_list = sec["titles"]
        if len(titles_list) == 1:
            sec_title_display = titles_list[0][:60]
            titles_line = titles_list[0]
        else:
            sec_title_display = f"{titles_list[0][:28]} … {titles_list[-1][:24]} ({len(titles_list)}篇)"
            titles_line = " | ".join(titles_list[:20]) + (f" …等{len(titles_list)}篇" if len(titles_list) > 20 else "")

        first_cid = str(s_rows[0]["id"])
        last_cid = str(s_rows[-1]["id"])
        cid_range = first_cid if first_cid == last_cid else f"{first_cid}..{last_cid} ({len(s_rows)} chunks)"
        sec_sha = hashlib.sha256("\n".join(str(r["content_sha256"]) for r in s_rows).encode("utf-8")).hexdigest()[:16]
        sec_sources = sorted({chunk_to_source[str(r["id"])] for r in s_rows if str(r["id"]) in chunk_to_source})
        header = (f"[书名] {workspace}\n" f"[章节] {titles_line}\n" f"[chunk_id] {cid_range} | [sha256] {sec_sha}\n"
            f"[全文 Artifact] {', '.join(sec_sources) if sec_sources else 'N/A'}\n\n")
        raw_body = "\n\n".join(str(r["content"]).strip() for r in s_rows)
        body_budget = max(800, max_section_chars - len(header))
        content = header + _excerpt_text(raw_body, body_budget)
        cards.append({"id": f"kb-sec-{book_hash8}-{sec_idx:03d}", "title": f"《{short_label}》· {sec_title_display}", "importance": 0.70,
                "labels": ["book-rag", "book-section"], "content": content, "digest": sec_sha,})
    return cards

def _extract_source_id(res: Mapping[str, Any]) -> str:
    nested = res.get("source")
    if isinstance(nested, Mapping) and nested.get("id"): return str(nested["id"])
    return str(res.get("source_id") or res.get("id") or "")

def _reconcile_remote_artifacts(space_id: str, workspace_name: str | None = None, runner: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    active_runner = _run_nmem if runner is None else runner
    mapping: dict[str, dict[str, Any]] = {}
    res = active_runner(["library", "list", "--space-id", space_id, "--limit", "200", "--json"], retries=3)
    sources = res.get("sources", []) if isinstance(res, Mapping) else []
    total = int(res.get("total") or len(sources)) if isinstance(res, Mapping) else len(sources)
    for src in sources:
        if not isinstance(src, Mapping): continue
        name = str(src.get("original_name") or "")
        sid = str(src.get("id") or "")
        if name and sid:
            mapping[name] = {"id": sid, "sha256": str(src.get("sha256") or ""), "size_bytes": src.get("size_bytes"),
                "lifecycle_state": str(src.get("lifecycle_state") or ""),}
    if workspace_name and total > len(sources):
        search_res = active_runner(["library", "search", workspace_name, "--space-id", space_id, "--limit", "50", "--json"], retries=2,)
        for hit in search_res.get("results", []) if isinstance(search_res, Mapping) else []:
            sid = str(hit.get("source_id") or "")
            title = str(hit.get("title") or "")
            if not sid or title in mapping: continue
            shown = active_runner(["library", "show", sid, "--space-id", space_id, "--json"], retries=2)
            src = shown.get("source") if isinstance(shown, Mapping) else None
            if isinstance(src, Mapping):
                name = str(src.get("original_name") or title)
                mapping[name] = {"id": str(src.get("id") or sid), "sha256": str(src.get("sha256") or ""),
                    "size_bytes": src.get("size_bytes"), "lifecycle_state": str(src.get("lifecycle_state") or ""),}
    return mapping

def _verify_library_artifact(source_id: str, *, space_id: str, expected_sha256: str, expected_size_bytes: int,
    timeout_seconds: float = DEFAULT_LIBRARY_VERIFY_TIMEOUT_SECONDS, poll_interval: float = DEFAULT_LIBRARY_POLL_INTERVAL_SECONDS,
    runner: Callable[..., dict[str, Any]] | None = None,) -> dict[str, Any]:
    active_runner = _run_nmem if runner is None else runner
    deadline = time.monotonic() + max(0.5, float(timeout_seconds))
    last_src: Mapping[str, Any] = {}
    while True:
        res = active_runner(["library", "show", source_id, "--space-id", space_id, "--json"], retries=3)
        src = res.get("source") if isinstance(res, Mapping) and isinstance(res.get("source"), Mapping) else res
        if not isinstance(src, Mapping) or src.get("id") != source_id:
            raise RuntimeError(f"Cloud read-back failed for artifact {source_id}: missing source metadata")
        last_src = src
        if str(src.get("space_id") or "") != space_id:
            raise RuntimeError(f"Artifact {source_id} landed in wrong space {src.get('space_id')!r} != {space_id!r}")
        remote_sha = str(src.get("sha256") or "")
        if not re.fullmatch(r"[0-9a-f]{64}", remote_sha) or remote_sha != expected_sha256:
            raise RuntimeError(f"Artifact {source_id} SHA-256 mismatch: remote={remote_sha!r} != local={expected_sha256!r}")
        remote_size = int(src.get("size_bytes") or -1)
        if remote_size != expected_size_bytes:
            raise RuntimeError(f"Artifact {source_id} size_bytes mismatch: remote={remote_size} != local={expected_size_bytes}")
        err_msg = str(src.get("error_message") or "").strip()
        if err_msg or src.get("error") or src.get("index_repair_needed"):
            raise RuntimeError(f"Artifact {source_id} indexing error: state={src.get('lifecycle_state')!r} err={err_msg!r}")
        state = str(src.get("lifecycle_state") or "")
        if state == "indexed":
            return {"source_id": str(src["id"]), "space_id": space_id, "sha256": remote_sha, "size_bytes": remote_size,
                "lifecycle_state": state, "chunk_count": int(src.get("chunk_count") or 0), "verified": True,}
        if state == "error" or time.monotonic() >= deadline:
            raise RuntimeError(f"Artifact {source_id} did not reach indexed state (last={state!r}, src={dict(last_src)})")
        time.sleep(poll_interval)

def _verify_card(card: Mapping[str, Any], space_id: str, runner: Callable[..., dict[str, Any]]) -> dict[str, Any]:
    cid = str(card["id"])
    remote = runner(["m", "show", cid, "--space-id", space_id, "--json"], retries=3)
    if remote.get("id") != cid or remote.get("space_id") != space_id:
        raise RuntimeError(f"Wrong memory or space on read-back for {cid}")
    content = str(remote.get("content") or "").strip()
    if remote.get("title") != card["title"] or content != str(card["content"]).strip():
        raise RuntimeError(f"Memory content read-back mismatch for {cid}")
    return {"id": cid, "space_id": space_id, "digest": card["digest"], "verified": True,
            "sha256": hashlib.sha256(content.encode()).hexdigest(), "title": card["title"]}

def _read_fulltext(volume: Mapping[str, Any], space_id: str, runner: Callable[..., dict[str, Any]], workers: int) -> None:
    source_id = volume["source_id"]
    limit = 50000
    total = volume.get("text_length")
    def read_part(offset: int) -> str:
        nonlocal total
        payload = runner(["artifacts", "read", "--space-id", space_id, "--offset", str(offset),
                          "--limit", str(limit), "--json", source_id], retries=3)
        if total is None:
            total = payload.get("total_length")
        content = payload.get("content")
        if (payload.get("source_id") != source_id or payload.get("offset") != offset
                or payload.get("space_id", space_id) != space_id or not isinstance(total, int)
                or not 0 < total <= volume["size_bytes"] or payload.get("total_length") != total
                or not isinstance(content, str) or len(content) != min(limit, total - offset)):
            raise RuntimeError(f"Parsed artifact read-back mismatch for {source_id} at {offset}")
        return content
    parts = [read_part(0)] if total is None else []
    with ThreadPoolExecutor(max_workers=min(workers, 4)) as pool:
        parts.extend(pool.map(read_part, range(len(parts) * limit, total, limit)))
    data = "".join(parts).encode("utf-8")
    if len(data) != volume["size_bytes"] or hashlib.sha256(data).hexdigest() != volume["sha256"]:
        raise RuntimeError(f"Parsed artifact SHA-256 mismatch for {source_id}")

def _mirror_cards(workspace: Path, cards: list[dict[str, Any]]) -> None:
    from translation_agent.knowledge.qa_bundle import CloudMirrorCache
    env_cache = os.getenv("RAG_FAST_CACHE_DIR", "").strip()
    directory = workspace.parent / ".rag_fast_cache" if workspace.parent.name == "outputs" else None
    CloudMirrorCache(cache_dir=Path(env_cache) if env_cache else directory).upsert_cards(cards)

def _publish_to_cloud_kb_service(*, url: str, token: str | None, workspace_name: str, canonical_rows: Sequence[Mapping[str, Any]],
    workspace_dir: Path, timeout: float = 120.0,) -> dict[str, Any]:
    payload: dict[str, Any] = {"workspace": workspace_name, "rows": list(canonical_rows), "embed": True}
    meta_path = workspace_dir / "knowledge_base.meta.jsonl"
    if meta_path.is_file():
        payload["metadata_rows"] = [json.loads(line) for line in meta_path.read_text(encoding="utf-8-sig").splitlines() if line.strip()]
    for report_name in ("release-report.json", "epub-release-report.json"):
        report_path = workspace_dir / "audit" / report_name
        if report_path.is_file():
            payload["release_report"] = json.loads(report_path.read_text(encoding="utf-8-sig"))
            break
    endpoint = f"{url.rstrip('/')}/publish"
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        status_code, body = _CLOUD_KB_HTTP.request_json("POST", endpoint, payload=payload, headers=headers, timeout=timeout)
    except Exception as exc:
        raise RuntimeError(f"Cloud KB /publish unreachable ({endpoint}): {exc}") from exc
    if status_code >= 400: raise RuntimeError(f"Cloud KB /publish HTTP {status_code}: {body}")
    if status_code != 200 or not isinstance(body, Mapping) or body.get("ok") is not True:
        raise RuntimeError(f"Cloud KB /publish rejected payload: status={status_code} body={body}")
    return {"enabled": True, "url": endpoint, "status_code": status_code, "response": dict(body)}

def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""): digest.update(block)
    return digest.hexdigest()

def _snapshot_docx_files(workspace_dir: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    for path in sorted(workspace_dir.iterdir(), key=lambda p: p.name):
        if path.is_file() and path.suffix.lower() == ".docx" and not path.name.startswith("~$"): result[path.name] = _file_sha256(path)
    return result

def upload_workspace_to_cloud(kb_path: Path | str, *, space_id: str | None = None, cloud_kb_url: str | None = None,
    cloud_kb_token: str | None = None, origin_machine: str = "mac", workspace_name: str | None = None, allow_foreign: bool = False,
    memory_concurrency: int = 12, verify_timeout_seconds: float = DEFAULT_LIBRARY_VERIFY_TIMEOUT_SECONDS,
    poll_interval: float = DEFAULT_LIBRARY_POLL_INTERVAL_SECONDS, runner: Callable[..., dict[str, Any]] | None = None,
    verify_fulltext: bool = False, pdf_ingest: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    active_runner = _run_nmem if runner is None else runner
    resolved_kb = Path(kb_path).expanduser().resolve()
    workspace_dir = resolved_kb.parent
    corpus_sha256 = _file_sha256(resolved_kb)
    target_space = (space_id or os.getenv("KB_CLOUD_SPACE_ID") or DEFAULT_SPACE_ID).strip()
    ws_name, rows, canonical_rows = load_workspace_rows(resolved_kb, workspace_name=workspace_name)

    hygiene_errors = validate_workspace_for_cloud(ws_name, rows)
    physical_name = _infer_workspace_name(resolved_kb)
    if workspace_name and physical_name != ws_name:
        hygiene_errors.extend(issue for issue in validate_workspace_for_cloud(physical_name, [])
            if issue["code"] == "backup_workspace_rejected")
    if hygiene_errors:
        summary = "; ".join(f"{e['code']}: {e.get('message', '')}" for e in hygiene_errors)
        raise ValueError(f"Cloud upload blocked by write hygiene gate: {summary}")

    if not allow_foreign:
        pending = plan_translation(canonical_rows)["translate_count"]
        if pending: raise ForeignLanguageGateError(f"Cloud upload blocked by foreign language gate: {pending} chunks need translation")

    book_sha256 = hashlib.sha256("\n".join(str(r["content_sha256"]) for r in rows).encode("utf-8")).hexdigest()
    total_chars = sum(len(str(r["content"])) for r in rows)
    docx_files = _snapshot_docx_files(workspace_dir)

    remote_artifacts = _reconcile_remote_artifacts(target_space, ws_name, runner=active_runner)
    volumes = build_book_markdown_volumes(ws_name, rows, origin_machine=origin_machine)

    artifact_records: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="nmem_cloud_upload_") as tmp_dir:
        tmp_root = Path(tmp_dir)

        def _process_vol(vol: dict[str, Any]) -> dict[str, Any]:
            existing = remote_artifacts.get(vol["filename"])
            reused = False
            if existing and existing.get("sha256") == vol["full_sha256"] and existing.get("lifecycle_state") == "indexed":
                source_id = str(existing["id"])
                reused = True
            else:
                fpath = tmp_root / vol["filename"]
                fpath.write_bytes(vol["markdown"].encode("utf-8"))
                add_res = active_runner(["library", "add", "--space-id", target_space, "--label", "book-rag-fulltext", "--comment",
                     f"Unified Book RAG verbatim text: {ws_name} (vol {vol['vol_index']}/{vol['vol_total']})", "--json", str(fpath)],
                    retries=5,)
                source_id = _extract_source_id(add_res)
                if not source_id: raise RuntimeError(f"Missing source_id in nmem library add response for {vol['filename']}: {add_res}")
            verified_art = _verify_library_artifact(source_id, space_id=target_space, expected_sha256=vol["full_sha256"],
                expected_size_bytes=int(vol["size_bytes"]), timeout_seconds=verify_timeout_seconds,
                poll_interval=poll_interval, runner=active_runner,)
            vol["source_id"] = source_id
            return {**verified_art, "filename": vol["filename"], "vol_index": vol["vol_index"], "text_length": len(vol["markdown"]),
                    "vol_total": vol["vol_total"], "reused": reused}

        vol_workers = max(1, min(int(memory_concurrency), len(volumes)))
        if vol_workers == 1: artifact_records = [_process_vol(v) for v in volumes]
        else:
            with ThreadPoolExecutor(max_workers=vol_workers) as pool: artifact_records = list(pool.map(_process_vol, volumes))

    cards = build_semantic_memory_cards(ws_name, rows, volume_map=volumes, origin_machine=origin_machine,)

    def _upload_card(card: Mapping[str, Any]) -> dict[str, Any]:
        args = ["m", "add", "--id", str(card["id"]), "--space-id", target_space, "--title", str(card["title"]), "--unit-type", "fact",
            "--importance", f"{float(card['importance']):.2f}", "--source", "translation-agent-kb", "--stdin", "--json",]
        for lbl in card["labels"]: args.extend(["--label", str(lbl)])
        active_runner(args, stdin_text=str(card["content"]), retries=5)
        return _verify_card(card, target_space, active_runner)

    workers = max(1, min(int(memory_concurrency), len(cards)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        pending = [pool.submit(_upload_card, card) for card in cards]
        if verify_fulltext:
            for volume in artifact_records:
                _read_fulltext(volume, target_space, active_runner, workers)
        verified_memories = [future.result() for future in pending]

    resolved_url = (cloud_kb_url if cloud_kb_url is not None else os.getenv("CLOUD_KB_URL", "")).strip()
    resolved_token = (cloud_kb_token if cloud_kb_token is not None else os.getenv("CLOUD_KB_TOKEN", "")).strip() or None
    if resolved_url:
        cloud_kb_status = _publish_to_cloud_kb_service(url=resolved_url, token=resolved_token, workspace_name=ws_name,
            canonical_rows=canonical_rows, workspace_dir=workspace_dir,)
    else:
        cloud_kb_status = {"enabled": False, "skipped": True}

    if _file_sha256(resolved_kb) != corpus_sha256: raise RuntimeError("Knowledge base changed during cloud upload")
    receipt: dict[str, Any] = {"schema_version": 1, "target": "cloud", "space_id": target_space, "workspace": ws_name,
        "workspace_dir": str(workspace_dir), "origin_machine": origin_machine, "book_sha256": book_sha256,
        "corpus_sha256": corpus_sha256, "corpus_file": resolved_kb.name, "chunk_count": len(rows), "total_chars": total_chars,
        "docx_files": docx_files, "artifacts": artifact_records, "fulltext_readback": verify_fulltext,
        "memories": {"count": len(verified_memories),
            "master_id": str(cards[0]["id"]) if cards else None, "verified_samples": verified_memories,},
        "cloud_kb_service": cloud_kb_status, "verified": True, "verified_at": datetime.now(UTC).isoformat(), "purged_local": False,
        "purged_paths": [],}
    if pdf_ingest:
        receipt["pdf_ingest"] = dict(pdf_ingest)
    _atomic_write_text(workspace_dir / CLOUD_RECEIPT_FILENAME, json.dumps(receipt, ensure_ascii=False, indent=2) + "\n",)
    if runner is None and target_space == DEFAULT_SPACE_ID:
        try:
            _mirror_cards(workspace_dir, cards)
        except Exception:
            pass
    return receipt

def purge_local_workspace_after_cloud(workspace_dir: Path | str, receipt: Mapping[str, Any] | None = None,) -> dict[str, Any]:
    ws_dir = Path(workspace_dir).expanduser().resolve()
    receipt_path = ws_dir / CLOUD_RECEIPT_FILENAME
    if not receipt_path.is_file(): raise RuntimeError(f"Refusing purge without receipt file: {receipt_path}")
    disk_receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    active_receipt = dict(receipt) if receipt is not None else disk_receipt
    if not isinstance(disk_receipt, dict) or disk_receipt.get("verified") is not True:
        raise RuntimeError("Refusing local purge: cloud upload receipt is not verified")

    if receipt_path.is_symlink() or disk_receipt.get("workspace_dir") != str(ws_dir):
        raise RuntimeError("Refusing local purge: receipt does not belong to this workspace")
    if receipt is not None and active_receipt != disk_receipt:
        raise RuntimeError("Refusing local purge: receipt differs from the verified file")
    if ws_dir.name in {"outputs", "work"} or (ws_dir / ".git").exists():
        raise RuntimeError("Refusing local purge on a project or staging root directory")
    corpus_name = disk_receipt.get("corpus_file", "knowledge_base.jsonl")
    if not isinstance(corpus_name, str) or Path(corpus_name).name != corpus_name or not corpus_name.endswith(".jsonl"):
        raise RuntimeError("Refusing local purge: invalid corpus filename")
    corpus = ws_dir / corpus_name
    if corpus.is_symlink() or (corpus.is_file() and _file_sha256(corpus) != disk_receipt.get("corpus_sha256")):
        raise RuntimeError("Refusing local purge: knowledge base differs from verified upload")
    for child in ws_dir.iterdir():
        if child.is_dir() and (child / "knowledge_base.jsonl").is_file():
            raise RuntimeError(f"Refusing local purge: nested child knowledge base detected ({child})")

    resolved_root = ws_dir.resolve()
    purged: list[str] = []

    def _safe_unlink(path: Path) -> None:
        resolved = path.resolve()
        if resolved == resolved_root or not resolved.is_relative_to(resolved_root): return
        if path.is_file() or path.is_symlink():
            rel = path.relative_to(ws_dir).as_posix()
            path.unlink()
            purged.append(rel)

    def _safe_rmtree(path: Path) -> None:
        resolved = path.resolve()
        if resolved == resolved_root or not resolved.is_relative_to(resolved_root): return
        if path.is_dir() and not path.is_symlink():
            rel = path.relative_to(ws_dir).as_posix() + "/"
            shutil.rmtree(path)
            purged.append(rel)

    for rel_name in _PURGE_ROOT_FILES: _safe_unlink(ws_dir / rel_name)
    _safe_unlink(corpus)

    for item in list(ws_dir.iterdir()):
        if item.is_file():
            low = item.name.lower()
            if ((item.name.startswith("knowledge_base.") and not low.endswith(".docx"))
                or low.endswith((".epub", ".pdf", "-attempts.jsonl")) or (item.name.startswith("~$") and low.endswith(".docx"))):
                _safe_unlink(item)

    for subdir in _PURGE_SUBDIRS: _safe_rmtree(ws_dir / subdir)

    audit_dir = ws_dir / "audit"
    if audit_dir.is_dir() and not audit_dir.is_symlink():
        for subdir in _PURGE_AUDIT_SUBDIRS: _safe_rmtree(audit_dir / subdir)
        _safe_unlink(audit_dir / "cleaning-ledger.jsonl")

    updated_receipt = dict(disk_receipt)
    updated_receipt["purged_local"] = True
    updated_receipt["purged_paths"] = sorted(set(disk_receipt.get("purged_paths", [])) | set(purged))
    updated_receipt["purged_at"] = datetime.now(UTC).isoformat()
    _atomic_write_text(receipt_path, json.dumps(updated_receipt, ensure_ascii=False, indent=2) + "\n",)
    return updated_receipt
