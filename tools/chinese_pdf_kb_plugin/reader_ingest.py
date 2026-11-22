"""Staged Chinese scanned-PDF body edition, with checksum-bound quality gates."""
from __future__ import annotations
import argparse
from concurrent.futures import ThreadPoolExecutor
import contextlib
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import time
import uuid

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from tools.chinese_pdf_kb_plugin.reconstruction import (
    StageGateError,
    digest,
    draft_plan,
    evidence,
    jsonl,
    lint_plan,
    load_ocr,
    read,
    reconstruct,
    require,
    sha,
    write,
)

MANIFEST = "chinese-pdf-ingest.json"
LOCK_FILE = ".manifest.lock"


@contextlib.contextmanager
def manifest_lock(workspace: Path, timeout_seconds: float = 30.0):
    lock_path = Path(workspace) / LOCK_FILE
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout_seconds
    with lock_path.open("a+b") as handle:
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        acquired = False
        while True:
            try:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out waiting for workspace lock: {lock_path}")
                time.sleep(0.05)
        try:
            yield
        finally:
            if acquired:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def update_manifest(workspace: Path, mutator):
    manifest_path = Path(workspace) / MANIFEST
    with manifest_lock(workspace):
        current = read(manifest_path)
        mutator(current)
        write(manifest_path, current)
        return current


def prepare(args):
    import fitz
    source, workspace = Path(args["source"]).resolve(), Path(args["workspace"]).resolve()
    title, author = args["title"].strip(), args["author"].strip()
    require(title and author and not any(c in title+author for c in '\n\r\x00'), "Explicit single-line title and author required")
    require(source.is_file() and source.suffix.lower() == ".pdf", "Source PDF required")
    with fitz.open(source) as pdf:
        count = len(pdf)
    require(count, "Empty source PDF")
    identity = dict(source=str(source), source_sha256=sha(source), page_count=count, title=title, author=author)
    target = workspace / MANIFEST
    if target.exists():
        require(all(read(target).get(k) == v for k, v in identity.items()), "Workspace identity differs")
    else:
        require(not workspace.exists() or not any(workspace.iterdir()), "Refusing nonempty unrelated workspace")
        workspace.mkdir(parents=True, exist_ok=True)
        write(target, dict(schema_version=1, page_images={}, **identity))
    return dict(status="prepared", workspace=str(workspace), **identity)


def hashes(workspace, names):
    return {name: sha(workspace / name) if (workspace / name).is_file() else None for name in names}


def docx_name(manifest):
    from tools.kb_ingest_plugin.kb_ingest import slugify
    return slugify(manifest["title"]) + ".docx"


RECON_FILES = ["source.md", "正文段落.jsonl", "archive/非正文材料.jsonl", "archive/页下注释.jsonl", "audit/cleaning-ledger.jsonl", "reconstruction-plan.json", "source-review.json"]


def snapshot(workspace, *, include_geometry=True, geometry_pages=None):
    manifest = read(workspace / MANIFEST)
    records, ocr_sha, issues, low = load_ocr(workspace, manifest)
    source = Path(manifest["source"])
    source_sha = sha(source) if source.is_file() else None
    current = source_sha is not None and source_sha == manifest["source_sha256"]
    base = dict(source_sha256=source_sha, identity={k:manifest[k] for k in ("title","author","page_count")}, ocr_sha256=ocr_sha, files=hashes(workspace, RECON_FILES))
    fingerprint = digest(base)
    reconstructed = current and not issues and manifest.get("reconstructed", {}).get("fingerprint") == fingerprint
    published_files = hashes(workspace, ["knowledge_base.jsonl", "chapters.json", docx_name(manifest),"knowledge_base.meta.jsonl"])
    published_files.update({str(p.relative_to(workspace)):sha(p) for p in sorted((workspace/"chapters").glob("*.md"))})
    artifact = digest(dict(reconstructed=fingerprint, published=published_files))
    published = reconstructed and all(published_files.values()) and manifest.get("published", {}).get("artifact_sha256") == artifact
    receipt = manifest.get("verified", {})
    render = Path(receipt.get("rendered_pdf", "__missing__"))
    report = workspace / "audit/chinese-word-verification.json"
    verified = published and receipt.get("artifact_sha256") == artifact and render.is_file() and sha(render) == receipt.get("rendered_pdf_sha256") and report.is_file() and sha(report) == receipt.get("report_sha256")
    sidecars = hashes(workspace, ["knowledge_base.rag.json", "knowledge_base.vectors.jsonl", "layout-review.json"])
    registered = verified and all(sidecars.values()) and manifest.get("registered", {}).get("files") == sidecars and manifest.get("registered", {}).get("artifact_sha256") == artifact
    state = dict(
        status="inspected",
        workspace=str(workspace),
        source_current=current,
        source_sha256=manifest["source_sha256"],
        page_count=manifest["page_count"],
        ocr_sha256=ocr_sha,
        ocr_pages=sorted(records),
        issues=issues,
        low_confidence_lines=low,
        reconstructed=bool(reconstructed),
        published=bool(published),
        verification_current=bool(verified),
        registration_current=bool(registered),
        publication_ready=bool(registered),
        fingerprint=fingerprint,
        artifact_sha256=artifact,
        verified=receipt,
        page_images=manifest.get("page_images", {}),
        geometry_included=bool(include_geometry or geometry_pages is not None),
        geometry_summary=dict(
            page_count=len(records),
            line_count=sum(len(data["lines"]) for data in records.values()),
            low_confidence_count=len(low),
        ),
    )
    if include_geometry or geometry_pages is not None:
        page_filter = set(geometry_pages) if geometry_pages is not None else None
        state["geometry_review"] = [
            dict(
                pdf_page=page,
                image=data["image"],
                image_sha256=data["image_sha256"],
                line_count=len(data["lines"]),
                lines=[dict(line_index=i, text=line["text"], box=line["box"], score=line["score"]) for i, line in enumerate(data["lines"])],
            )
            for page, data in records.items()
            if page_filter is None or page in page_filter
        ]
    return state, manifest, records


def execute(command, timeout):
    require(timeout > 0, "Stage deadline exhausted")
    process = subprocess.Popen(command, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", shell=False, start_new_session=os.name != "nt", env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"})
    try:
        output, _ = process.communicate(timeout=timeout)
    except BaseException:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True, timeout=15)
        else:
            import signal
            os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=15)
        tail,_=process.communicate(timeout=5)
        if tail:print(tail,file=sys.stderr)
        raise
    print(output, file=sys.stderr)
    require(process.returncode == 0, f"Stage command failed: {process.returncode}; inspect stderr")


def ranges(pages, count):
    require(isinstance(pages, list) and 0 < len(pages) <= 100 and len(pages) == len(set(pages)) and all(type(p) is int and 1 <= p <= count for p in pages), "OCR requires exact unique PDF pages (1..100 per call)")
    result = []
    for page in sorted(pages):
        if result and result[-1][1] + 1 == page: result[-1][1] = page
        else: result.append([page, page])
    return result


def parse_pages_spec(spec: str, count: int) -> list[int]:
    require(isinstance(spec, str) and spec.strip(), "Page spec must be a nonempty string")
    pages = []
    for token in spec.split(","):
        part = token.strip()
        require(part, f"Empty token in page spec: {spec!r}")
        if "-" in part:
            bounds = part.split("-")
            require(len(bounds) == 2 and bounds[0].strip().isdigit() and bounds[1].strip().isdigit(), f"Invalid page range: {part!r}")
            start_page, end_page = int(bounds[0].strip()), int(bounds[1].strip())
            require(1 <= start_page <= end_page <= count, f"Page range out of bounds (1..{count}): {part!r}")
            pages.extend(range(start_page, end_page + 1))
        else:
            require(part.isdigit(), f"Invalid page number: {part!r}")
            page_num = int(part)
            require(1 <= page_num <= count, f"Page out of bounds (1..{count}): {page_num}")
            pages.append(page_num)
    require(len(pages) == len(set(pages)), f"Duplicate pages in page spec: {spec!r}")
    return sorted(pages)


def chunk_pages(pages: list[int], count: int, batch_size: int = 100) -> list[list[int]]:
    require(type(batch_size) is int and 1 <= batch_size <= 100, "batch_size must be 1..100")
    require(isinstance(pages, list) and len(pages) > 0 and len(pages) == len(set(pages)) and all(type(page_num) is int and 1 <= page_num <= count for page_num in pages), "OCR requires exact unique PDF pages")
    ordered = sorted(pages)
    return [ordered[offset : offset + batch_size] for offset in range(0, len(ordered), batch_size)]


def _extract_gate_details(result):
    if not isinstance(result, dict):
        return str(result), {"raw": str(result)}
    issues = []
    if isinstance(result.get("issues"), list):
        issues.extend(result["issues"])
    docx_fidelity = result.get("docx_fidelity")
    if isinstance(docx_fidelity, dict) and isinstance(docx_fidelity.get("issues"), list):
        issues.extend(docx_fidelity["issues"])
    language_gate = result.get("language_gate")
    if isinstance(language_gate, dict) and language_gate.get("ok") is False:
        issues.append(dict(code="language_gate", message=str(language_gate.get("message") or language_gate.get("error") or "language gate failed"), evidence=language_gate))
    details = dict(
        error=result.get("error"),
        issue_count=len(issues),
        issues=issues[:20],
    )
    if issues:
        parts = []
        for issue in issues[:5]:
            if isinstance(issue, dict):
                parts.append(f"{issue.get('code', 'issue')}: {issue.get('message', '')}")
            else:
                parts.append(str(issue))
        summary = "; ".join(parts)
    else:
        summary = str(result.get("error") or "gate rejected artifact")
    return summary, details


def corpus_gate(workspace):
    import hashlib
    from tools.kb_ingest_plugin.kb_ingest import slugify
    paragraphs = [json.loads(line) for line in (workspace / "正文段落.jsonl").read_text(encoding="utf-8").splitlines()]
    chunks = [json.loads(line) for line in (workspace / "knowledge_base.jsonl").read_text(encoding="utf-8").splitlines()]
    require(chunks and all(set(c) == {"id", "title", "chapter_id", "chapter_order", "content"} for c in chunks), "Canonical corpus must have exactly five fields")
    require(len({c["id"] for c in chunks}) == len(chunks) and all(isinstance(c["id"], str) and c["id"] and isinstance(c["chapter_id"], str) and c["chapter_id"] and type(c["chapter_order"]) is int and c["chapter_order"] > 0 and isinstance(c["title"], str) and isinstance(c["content"], str) for c in chunks), "Invalid corpus field types or duplicate ids")
    plan = read(workspace / "reconstruction-plan.json")
    title = read(workspace / MANIFEST)["title"]
    chapter_ids = {section["id"]: f"01_{slugify(title)}:{slugify(section['title'])}" for section in plan["sections"]}
    require(len(set(chapter_ids.values())) == len(chapter_ids), "Chapter titles collide after slug normalization")
    counts = {}
    for order, chunk in enumerate(chunks, 1):
        chapter = chunk["chapter_id"]
        counts[chapter] = counts.get(chapter, 0) + 1
        expected_id = hashlib.sha1(f"source.md:{chapter}:{counts[chapter]}".encode()).hexdigest()
        require(chunk["id"] == expected_id and chunk["chapter_order"] == order, "Corpus identity/order differs from publisher contract")
    for paragraph in paragraphs:
        require(any(paragraph["text"] in c["content"] and c["chapter_id"] == chapter_ids[paragraph["section_id"]] and c["title"] == f"[{title}] {paragraph['chapter_title']}" for c in chunks), "Publisher split, changed or misplaced an original paragraph")


def _run(args):
    workspace = Path(args["workspace"]).resolve()
    state, manifest, records = snapshot(workspace, include_geometry=False)
    require(state["source_current"], "Source PDF changed or missing")
    stage = args["stage"]
    require(stage in {"ocr", "reconstruct", "publish", "verify", "register"}, "Unknown stage")
    timeout = args.get("timeout_seconds", 600)
    require(type(timeout) is int and 1 <= timeout <= 3600, "timeout_seconds must be 1..3600")
    deadline = time.monotonic() + timeout
    invalidates={"ocr":["reconstructed","published","verified","registered"],"reconstruct":["reconstructed","published","verified","registered"],"publish":["published","verified","registered"],"verify":["verified","registered"],"register":["registered"]}
    def clear_receipts(current_manifest):
        for key in invalidates[stage]:
            current_manifest.pop(key, None)
    manifest = update_manifest(workspace, clear_receipts)
    if stage == "ocr":
        for start, end in ranges(args.get("pages"), manifest["page_count"]):
            job = ROOT / "deploy/paddleocr/io" / ("chinese-" + manifest["source_sha256"][:16]) / f"{start}-{end}-{uuid.uuid4().hex[:8]}"
            job_str = str(job)
            attempt = dict(job_dir=job_str, pdf_pages=list(range(start, end + 1)), status="running")
            def register_job(current_manifest):
                for key in invalidates["ocr"]:
                    current_manifest.pop(key, None)
                current_manifest.setdefault("ocr_jobs", []).append(dict(attempt))
            update_manifest(workspace, register_job)
            command = [sys.executable, str(ROOT / "tools/local_paddleocr_import.py"), manifest["source"], "--output-dir", str(workspace), "--work-dir", str(job), "--start-page", str(start), "--end-page", str(end), "--reading-direction", "horizontal", "--dpi", "300", "--max-side", "3500", "--det-len", "1280", "--force-ocr"]
            try:
                execute(command, deadline - time.monotonic())
            except BaseException:
                def mark_failed(current_manifest):
                    for item in reversed(current_manifest.get("ocr_jobs", [])):
                        if item.get("job_dir") == job_str:
                            item["status"] = "failed"
                            break
                update_manifest(workspace, mark_failed)
                raise
            completed_images = {}
            for page in range(start, end + 1):
                image = job / "images" / f"page_{page:04d}.jpg"
                require(image.is_file(), "OCR did not retain source image")
                completed_images[str(page)] = str(image)
            def mark_completed(current_manifest):
                for item in reversed(current_manifest.get("ocr_jobs", [])):
                    if item.get("job_dir") == job_str:
                        item["status"] = "completed"
                        break
                current_manifest.setdefault("page_images", {}).update(completed_images)
            manifest = update_manifest(workspace, mark_completed)
    elif stage == "reconstruct":
        require(not state["issues"], "; ".join(state["issues"]))
        plan_path = Path(args.get("plan_file") or workspace / "reconstruction-plan.json").resolve()
        review_path = Path(args.get("source_review_file") or workspace / "source-review.json").resolve()
        plan, review = read(plan_path), read(review_path)
        low = state["low_confidence_lines"]
        result = reconstruct(workspace, manifest, plan, review, sha(plan_path), records, state["ocr_sha256"], low)
        # Copy exact bytes: review refers to the user's file hash, not a reserialization.
        plan_bytes, review_bytes = plan_path.read_bytes(), review_path.read_bytes()
        (workspace / "reconstruction-plan.json").write_bytes(plan_bytes)
        (workspace / "source-review.json").write_bytes(review_bytes)
        rebuilt_state = snapshot(workspace, include_geometry=False)[0]
        require(rebuilt_state["source_current"], "Source PDF changed or missing")
        require(not rebuilt_state["issues"], "; ".join(rebuilt_state["issues"]))
        require(rebuilt_state["ocr_sha256"] == state["ocr_sha256"], "Source review ocr_sha256 is stale")
        update_manifest(workspace, lambda m: m.__setitem__("reconstructed", dict(fingerprint=rebuilt_state["fingerprint"], **result)))
    elif stage == "publish":
        require(state["reconstructed"], "Fresh successful reconstruction receipt required")
        from tools.kb_ingest_plugin.kb_ingest import ingest_source
        result = ingest_source(workspace / "source.md", output_dir=workspace, title=manifest["title"], author=manifest["author"], chunk_chars=read(workspace / "reconstruction-plan.json").get("chunk_chars", 2400), strip_running_titles=False)
        if result.get("ok") is not True:
            summary, details = _extract_gate_details(result)
            raise StageGateError(f"Publisher fidelity/language gate failed: {summary}", details=details)
        corpus_gate(workspace)
        artifact_sha = snapshot(workspace, include_geometry=False)[0]["artifact_sha256"]
        update_manifest(workspace, lambda m: m.__setitem__("published", dict(artifact_sha256=artifact_sha)))
    elif stage == "verify":
        require(state["published"], "Fresh publication receipt required")
        from tools.kb_ingest_plugin.kb_ingest import verify_word
        corpus_gate(workspace)
        result = verify_word(workspace)
        if result.get("ok") is not True:
            summary, details = _extract_gate_details(result)
            raise StageGateError(f"Word character fidelity gate failed: {summary}", details=details)
        docx = workspace / docx_name(manifest)
        render_dir = workspace / "audit/word-render"
        execute(["powershell", "-NoProfile", "-File", str(ROOT / "skills/docx-publication-finisher/scripts/render_docx_with_word.ps1"), "-DocxPath", str(docx), "-OutputDirectory", str(render_dir), "-Force"], deadline-time.monotonic())
        render = render_dir / (docx.stem + ".pdf")
        require(render.is_file(), "Retained Word PDF required")
        import fitz
        with fitz.open(render) as pdf:
            require(len(pdf)>0 and all(re.search(r"[^\d\s]",page.get_text()) for page in pdf), "Word render contains blank pages or missing text")
        report = workspace / "audit/chinese-word-verification.json"
        write(report, result)
        verified_receipt = dict(artifact_sha256=state["artifact_sha256"], report_sha256=sha(report), rendered_pdf=str(render.resolve()), rendered_pdf_sha256=sha(render))
        update_manifest(workspace, lambda m: m.__setitem__("verified", verified_receipt))
    else:
        require(state["verification_current"], "Fresh Word verification required")
        layout_path = Path(args.get("layout_review_file") or workspace / "layout-review.json")
        layout, receipt = read(layout_path), manifest["verified"]
        require(layout.get("reviewer") and layout.get("note") and layout.get("artifact_sha256") == state["artifact_sha256"] and layout.get("rendered_pdf_sha256") == receipt["rendered_pdf_sha256"] and str(Path(layout.get("rendered_pdf", "")).resolve()) == receipt["rendered_pdf"], "Layout review must bind actual current render/artifacts")
        import fitz
        with fitz.open(receipt["rendered_pdf"]) as pdf:
            evidence(layout.get("pages"), range(1, len(pdf)+1), "Word layout review")
        execute([sys.executable, "-m", "knowledge.knowledge_base_cli", "register", str(workspace)], deadline-time.monotonic())
        write(workspace / "layout-review.json", layout)
        files = hashes(workspace, ["knowledge_base.rag.json", "knowledge_base.vectors.jsonl", "layout-review.json"])
        require(all(files.values()), "Vector registration artifacts missing")
        registered_receipt = dict(artifact_sha256=state["artifact_sha256"], files=files)
        update_manifest(workspace, lambda m: m.__setitem__("registered", registered_receipt))
    include_geometry = bool(args.get("include_geometry", False))
    return dict(status="passed", stage=stage, workspace=str(workspace), state=snapshot(workspace, include_geometry=include_geometry)[0])


def run(args):
    workspace = Path(args["workspace"]).resolve()
    require((workspace / MANIFEST).is_file(), "Prepare the workspace first")
    attempt = dict(id=uuid.uuid4().hex, stage=args.get("stage"), pages=args.get("pages"), started_at=time.time(), status="running")
    journal = workspace / "chinese-attempts.jsonl"
    def append():
        with manifest_lock(workspace):
            with journal.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(attempt, ensure_ascii=False) + "\n")
    append()
    try:
        result = _run(args)
        attempt["status"] = "passed"
        return result
    except BaseException as exc:
        attempt.update(status="failed", error=str(exc))
        raise
    finally:
        attempt["finished_at"] = time.time()
        append()


def check_workspace(args):
    workspace = Path(args["workspace"]).resolve()
    require((workspace / MANIFEST).is_file(), "Prepare the workspace first")
    state, manifest, records = snapshot(workspace, include_geometry=False)
    require(state["source_current"], "Source PDF changed or missing")
    require(not state["issues"], "; ".join(state["issues"]))
    plan_path = Path(args.get("plan_file") or workspace / "reconstruction-plan.json").resolve()
    plan = read(plan_path)
    report = lint_plan(workspace, manifest, plan, records)
    return dict(
        status="passed" if report["ok"] else "blocked",
        workspace=str(workspace),
        plan_file=str(plan_path),
        low_confidence_count=len(state["low_confidence_lines"]),
        **report,
    )


def draft_workspace_plan(args):
    workspace = Path(args["workspace"]).resolve()
    require((workspace / MANIFEST).is_file(), "Prepare the workspace first")
    state, manifest, records = snapshot(workspace, include_geometry=False)
    require(state["source_current"], "Source PDF changed or missing")
    drafted = draft_plan(manifest, records, watermark_regex=args.get("watermark_regex"))
    output_path = Path(args.get("output_file") or workspace / "reconstruction-plan.draft.json").resolve()
    write(output_path, drafted["plan"])
    return dict(
        status="drafted",
        workspace=str(workspace),
        output_file=str(output_path),
        stats=drafted["stats"],
        diagnostics=drafted["diagnostics"],
    )


def run_ocr_batches(workspace: Path, pages: list[int], *, batch_size: int = 100, workers: int = 1, timeout_seconds: int = 3600):
    workspace = Path(workspace).resolve()
    manifest = read(workspace / MANIFEST)
    batches = chunk_pages(pages, manifest["page_count"], batch_size=batch_size)
    require(type(workers) is int and 1 <= workers <= 8, "workers must be 1..8")

    def run_one(batch_pages):
        return run(dict(workspace=str(workspace), stage="ocr", pages=batch_pages, timeout_seconds=timeout_seconds))

    if workers == 1 or len(batches) == 1:
        results = [run_one(batch) for batch in batches]
    else:
        with ThreadPoolExecutor(max_workers=min(workers, len(batches))) as pool:
            results = list(pool.map(run_one, batches))
    final_state = snapshot(workspace, include_geometry=False)[0]
    return dict(
        status="passed",
        stage="ocr",
        workspace=str(workspace),
        batches=len(batches),
        pages_requested=len(pages),
        state=final_state,
    )


def build_workspace(args):
    workspace = Path(args["workspace"]).resolve()
    check_result = check_workspace(args)
    if not check_result["ok"]:
        raise StageGateError(
            f"Pre-reconstruction lint found {check_result['issue_count']} issue(s): {check_result['summary']}",
            details=check_result,
        )
    timeout = args.get("timeout_seconds", 1800)
    reconstruct_args = dict(workspace=str(workspace), stage="reconstruct", timeout_seconds=timeout)
    if args.get("plan_file"):
        reconstruct_args["plan_file"] = args["plan_file"]
    if args.get("source_review_file"):
        reconstruct_args["source_review_file"] = args["source_review_file"]
    run(reconstruct_args)
    run(dict(workspace=str(workspace), stage="publish", timeout_seconds=timeout))
    stages = ["reconstruct", "publish"]
    if not args.get("skip_verify"):
        run(dict(workspace=str(workspace), stage="verify", timeout_seconds=timeout))
        stages.append("verify")
    return dict(
        status="passed",
        stages=stages,
        workspace=str(workspace),
        state=snapshot(workspace, include_geometry=False)[0],
    )


def dispatch(payload):
    command, args = payload.get("command"), payload.get("args", {})
    if command == "prepare": return prepare(args)
    if command == "status":
        geometry_pages = args.get("geometry_pages")
        include_geometry = bool(args.get("include_geometry", False)) or geometry_pages is not None
        return snapshot(Path(args["workspace"]).resolve(), include_geometry=include_geometry, geometry_pages=geometry_pages)[0]
    if command == "run": return run(args)
    if command == "check": return check_workspace(args)
    if command == "draft_plan": return draft_workspace_plan(args)
    if command == "build": return build_workspace(args)
    raise ValueError("Unknown command")


def _build_cli_parser():
    parser = argparse.ArgumentParser(prog="reader_ingest.py", description="Staged Chinese scanned-PDF body ingestion CLI")
    sub = parser.add_subparsers(dest="subcommand")

    p_prepare = sub.add_parser("prepare", help="Initialize workspace identity for a source PDF")
    p_prepare.add_argument("--source", required=True)
    p_prepare.add_argument("--workspace", required=True)
    p_prepare.add_argument("--title", required=True)
    p_prepare.add_argument("--author", required=True)

    p_status = sub.add_parser("status", help="Inspect workspace state and receipt validity")
    p_status.add_argument("workspace")
    p_status.add_argument("--include-geometry", action="store_true")
    p_status.add_argument("--pages", default=None, help="Optional page spec (e.g. 1-5,10) for partial geometry_review")

    p_ocr = sub.add_parser("ocr", help="Run exact-page or all-missing OCR in safe batches")
    p_ocr.add_argument("workspace")
    group = p_ocr.add_mutually_exclusive_group(required=True)
    group.add_argument("--pages", help="Exact pages/ranges, e.g. 2,8,19 or 1-200")
    group.add_argument("--all-missing", action="store_true", help="OCR only pages missing from workspace")
    p_ocr.add_argument("--batch-size", type=int, default=100)
    p_ocr.add_argument("--workers", type=int, default=1)
    p_ocr.add_argument("--timeout", type=int, default=3600)

    p_draft = sub.add_parser("draft-plan", help="Draft a reviewable page_defaults plan and lint report")
    p_draft.add_argument("workspace")
    p_draft.add_argument("--output", default=None)
    p_draft.add_argument("--watermark-regex", default=None)

    p_check = sub.add_parser("check", help="Run full-book pre-reconstruction lint without mutating artifacts")
    p_check.add_argument("workspace")
    p_check.add_argument("--plan", default=None)

    p_run = sub.add_parser("run", help="Run a single ingestion stage")
    p_run.add_argument("workspace")
    p_run.add_argument("stage", choices=["ocr", "reconstruct", "publish", "verify", "register"])
    p_run.add_argument("--pages", default=None)
    p_run.add_argument("--plan", default=None)
    p_run.add_argument("--source-review", default=None)
    p_run.add_argument("--layout-review", default=None)
    p_run.add_argument("--timeout", type=int, default=600)
    p_run.add_argument("--include-geometry", action="store_true")

    p_build = sub.add_parser("build", help="Run check -> reconstruct -> publish -> verify with fail-fast lint")
    p_build.add_argument("workspace")
    p_build.add_argument("--plan", default=None)
    p_build.add_argument("--source-review", default=None)
    p_build.add_argument("--timeout", type=int, default=1800)
    p_build.add_argument("--skip-verify", action="store_true")
    return parser


def _dispatch_cli(argv):
    parser = _build_cli_parser()
    parsed = parser.parse_args(argv)
    if parsed.subcommand == "prepare":
        return prepare(dict(source=parsed.source, workspace=parsed.workspace, title=parsed.title, author=parsed.author))
    if parsed.subcommand == "status":
        workspace = Path(parsed.workspace).resolve()
        geometry_pages = None
        if parsed.pages:
            manifest = read(workspace / MANIFEST)
            geometry_pages = parse_pages_spec(parsed.pages, manifest["page_count"])
        return dispatch(dict(command="status", args=dict(workspace=str(workspace), include_geometry=parsed.include_geometry, geometry_pages=geometry_pages)))
    if parsed.subcommand == "ocr":
        workspace = Path(parsed.workspace).resolve()
        state, manifest, _ = snapshot(workspace, include_geometry=False)
        require(state["source_current"], "Source PDF changed or missing")
        if parsed.all_missing:
            done_pages = set(state["ocr_pages"])
            target_pages = [page_num for page_num in range(1, manifest["page_count"] + 1) if page_num not in done_pages]
            if not target_pages:
                return dict(status="passed", stage="ocr", workspace=str(workspace), batches=0, pages_requested=0, state=state)
        else:
            target_pages = parse_pages_spec(parsed.pages, manifest["page_count"])
        return run_ocr_batches(workspace, target_pages, batch_size=parsed.batch_size, workers=parsed.workers, timeout_seconds=parsed.timeout)
    if parsed.subcommand == "draft-plan":
        return draft_workspace_plan(dict(workspace=parsed.workspace, output_file=parsed.output, watermark_regex=parsed.watermark_regex))
    if parsed.subcommand == "check":
        return check_workspace(dict(workspace=parsed.workspace, plan_file=parsed.plan))
    if parsed.subcommand == "run":
        args = dict(workspace=parsed.workspace, stage=parsed.stage, timeout_seconds=parsed.timeout, include_geometry=parsed.include_geometry)
        if parsed.pages:
            manifest = read(Path(parsed.workspace).resolve() / MANIFEST)
            args["pages"] = parse_pages_spec(parsed.pages, manifest["page_count"])
        if parsed.plan:
            args["plan_file"] = parsed.plan
        if parsed.source_review:
            args["source_review_file"] = parsed.source_review
        if parsed.layout_review:
            args["layout_review_file"] = parsed.layout_review
        return run(args)
    if parsed.subcommand == "build":
        args = dict(workspace=parsed.workspace, timeout_seconds=parsed.timeout, skip_verify=parsed.skip_verify)
        if parsed.plan:
            args["plan_file"] = parsed.plan
        if parsed.source_review:
            args["source_review_file"] = parsed.source_review
        return build_workspace(args)
    raise ValueError("Unknown CLI subcommand")


def main(argv=None):
    # The geometry receipt is large and holds Chinese text; a redirected stdout
    # inherits the Windows ANSI code page and would fail mid-write after the
    # stage already succeeded. Emit the result stream as UTF-8 regardless.
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    args_list = list(sys.argv[1:] if argv is None else argv)
    try:
        with contextlib.redirect_stdout(sys.stderr):
            if not args_list or args_list == ["--stdin-json"]:
                result = dispatch(json.load(sys.stdin))
            else:
                result = _dispatch_cli(args_list)
    except Exception as exc:
        result = dict(status="blocked" if isinstance(exc, (ValueError, KeyError, FileNotFoundError)) else "failed", error=str(exc))
        if isinstance(exc, StageGateError) and exc.details is not None:
            result["details"] = exc.details
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] in {"passed", "prepared", "inspected", "drafted"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
