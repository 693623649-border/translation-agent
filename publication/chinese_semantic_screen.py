"""Optional Chinese plausibility screen for reader-facing publication.

The model behind this screen is ``pinyin-ime-reranker-25M`` (or its 4M
sibling): a mean-log-probability *scorer* trained to rerank Chinese IME
candidates.  It is deliberately not used here as a rewriter.  It cannot check
fidelity against the source text, and absolute scores depend on genre, sentence
length and punctuation.  What it can do cheaply is answer "is this sentence an
unusually implausible outlier compared with the rest of this book?".

The screen therefore:

* extracts reader-facing Chinese prose from the compiled chapter bundle,
* scores sentences through the local reranker HTTP service,
* flags within-book outliers (robust median/MAD) and optional absolute-floor
  hits,
* writes an audit report, and
* only blocks publication in explicitly selected ``strict`` mode.

It never edits, drops or reorders a single character.  Run ``warn`` first and
calibrate the thresholds against a book whose quality has been reviewed by a
human.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import os
import re
import tomllib
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

SCHEMA_VERSION = 1
REPORT_RELATIVE_PATH = Path("audit/chinese-semantic-screen.json")
MARKDOWN_RELATIVE_PATH = Path("audit/chinese-semantic-screen.md")
DEFAULT_URL = "http://127.0.0.1:8088/rerank"
DEFAULT_MODEL = "25M"
MODES = frozenset({"off", "warn", "strict"})
FIELD_NAMES = frozenset(
    {
        "mode",
        "url",
        "model",
        "timeout",
        "max_sentences",
        "min_chars",
        "z_threshold",
        "absolute_floor",
        "max_flagged_ratio",
    }
)
_SENTENCE_ENDINGS = "。！？!?；;"
_CLOSING_MARKS = "”’」』）】》〉〕】\"'"
_HAN_RANGE = ("\u4e00", "\u9fff")
_FOOTNOTE_DEFINITION = re.compile(r"^\[\^[^\]]+\]:")
_INLINE_FOOTNOTE = re.compile(r"\[\^[^\]]+\]")
_MARKDOWN_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_HTML_COMMENT = re.compile(r"<!--.*?-->")
_HTML_TAG = re.compile(r"<[^>]+>")
_LIST_MARKER = re.compile(r"^(?:[-*+]\s+|\d+[.)]\s+)")
_BLOCKQUOTE_MARKER = re.compile(r"^(?:>\s*)+")
_HORIZONTAL_RULE = re.compile(r"^[-*_]{3,}$")

LIMITATIONS = (
    "模型是候选打分器而非生成器；本检查只读文本，不修改正文，也不判断译文是否忠实于原文。",
    "绝对分数受文体、句长和标点影响；主要信号是本书内部相对离群，而非跨书统一质量分。",
    "模型上下文上限 128 字；超长句按中文标点切分后逐段打分。",
    "抽检有采样上限；未抽到的句子不代表已通过语义检查。",
    "strict 模式应先用 warn 模式在目标书上校准阈值，不能把它当作自动清洗器。",
)


class SemanticScreenError(RuntimeError):
    """Base error for the optional semantic screen."""


class SemanticScreenConfigError(SemanticScreenError, ValueError):
    """The ``[semantic_screen]`` section is malformed or out of range."""


class SemanticScreenUnavailable(SemanticScreenError):
    """The local reranker service could not score the requested text."""


class SemanticScreenBlocked(SemanticScreenError):
    """Strict mode found enough low-plausibility text to block publication."""


@dataclass(frozen=True)
class SemanticScreenConfig:
    mode: str = "off"
    url: str = DEFAULT_URL
    model: str = DEFAULT_MODEL
    timeout: float = 10.0
    max_sentences: int = 600
    min_chars: int = 12
    z_threshold: float = 3.0
    absolute_floor: float | None = None
    max_flagged_ratio: float = 0.05

    @property
    def enabled(self) -> bool:
        return self.mode != "off"

    @property
    def digest(self) -> str:
        payload = {
            "mode": self.mode,
            "url": self.url,
            "model": self.model,
            "timeout": self.timeout,
            "max_sentences": self.max_sentences,
            "min_chars": self.min_chars,
            "z_threshold": self.z_threshold,
            "absolute_floor": self.absolute_floor,
            "max_flagged_ratio": self.max_flagged_ratio,
        }
        encoded = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def public_summary(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "url": _safe_url(self.url),
            "model": self.model,
            "max_sentences": self.max_sentences,
            "min_chars": self.min_chars,
            "z_threshold": self.z_threshold,
            "absolute_floor": self.absolute_floor,
            "max_flagged_ratio": self.max_flagged_ratio,
        }



@dataclass(frozen=True)
class SentenceRef:
    chapter_id: str
    chapter_title: str
    line: int
    text: str
    context: str = ""


def load_semantic_screen_config(path: str | Path | None) -> SemanticScreenConfig:
    """Load ``[semantic_screen]`` from the pipeline TOML.

    Missing config or missing section means ``off``; this keeps every existing
    workspace byte-for-byte unchanged until an operator explicitly opts in.
    """

    if path is None:
        return SemanticScreenConfig()
    config_path = Path(path).expanduser()
    if not config_path.is_file():
        raise SemanticScreenConfigError(f"Pipeline config not found: {config_path}")
    try:
        with config_path.open("rb") as handle:
            payload = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise SemanticScreenConfigError(
            f"Cannot read pipeline config {config_path}: {exc}"
        ) from exc
    raw = payload.get("semantic_screen")
    if raw is None:
        return SemanticScreenConfig()
    if not isinstance(raw, dict):
        raise SemanticScreenConfigError("[semantic_screen] must be a TOML table.")
    unknown = sorted(set(raw) - FIELD_NAMES)
    if unknown:
        raise SemanticScreenConfigError(
            f"[semantic_screen] has unknown fields: {unknown}"
        )
    mode = str(raw.get("mode", "off")).strip().lower()
    if mode not in MODES:
        raise SemanticScreenConfigError(
            "semantic_screen.mode must be one of off, warn, strict."
        )
    url = str(raw.get("url", DEFAULT_URL)).strip()
    if not re.match(r"^https?://[^\s]+$", url):
        raise SemanticScreenConfigError(
            "semantic_screen.url must be an http:// or https:// endpoint."
        )
    model = str(raw.get("model", DEFAULT_MODEL)).strip().upper()
    if model not in {"25M", "4M"}:
        raise SemanticScreenConfigError("semantic_screen.model must be '25M' or '4M'.")
    try:
        timeout = float(raw.get("timeout", 10.0))
        max_sentences = int(raw.get("max_sentences", 600))
        min_chars = int(raw.get("min_chars", 12))
        z_threshold = float(raw.get("z_threshold", 3.0))
        max_flagged_ratio = float(raw.get("max_flagged_ratio", 0.05))
        absolute_floor_value = raw.get("absolute_floor")
        absolute_floor = (
            None
            if absolute_floor_value is None
            else float(absolute_floor_value)
        )
    except (TypeError, ValueError) as exc:
        raise SemanticScreenConfigError(
            f"[semantic_screen] contains a non-numeric value: {exc}"
        ) from exc
    if not math.isfinite(timeout) or timeout <= 0:
        raise SemanticScreenConfigError("semantic_screen.timeout must be positive.")
    if max_sentences < 1:
        raise SemanticScreenConfigError(
            "semantic_screen.max_sentences must be at least 1."
        )
    if min_chars < 2:
        raise SemanticScreenConfigError("semantic_screen.min_chars must be at least 2.")
    if not math.isfinite(z_threshold) or z_threshold <= 0:
        raise SemanticScreenConfigError(
            "semantic_screen.z_threshold must be positive."
        )
    if not 0.0 <= max_flagged_ratio <= 1.0:
        raise SemanticScreenConfigError(
            "semantic_screen.max_flagged_ratio must be between 0 and 1."
        )
    if absolute_floor is not None and not math.isfinite(absolute_floor):
        raise SemanticScreenConfigError(
            "semantic_screen.absolute_floor must be finite or omitted."
        )
    return SemanticScreenConfig(
        mode=mode,
        url=url,
        model=model,
        timeout=timeout,
        max_sentences=max_sentences,
        min_chars=min_chars,
        z_threshold=z_threshold,
        absolute_floor=absolute_floor,
        max_flagged_ratio=max_flagged_ratio,
    )


def semantic_screen_config_digest(path: str | Path | None) -> str:
    """Return a cache-relevant digest, or an empty string when disabled."""

    config = load_semantic_screen_config(path)
    return config.digest if config.enabled else ""


def _safe_url(value: str) -> str:
    """Keep the endpoint in reports while dropping userinfo and query strings."""

    value = value.strip()
    match = re.match(r"^(https?)://([^/?#]*)([^?#]*)", value)
    if match is None:
        return value
    authority = match.group(2).split("@")[-1]
    return f"{match.group(1)}://{authority}{match.group(3)}"


class RerankerClient:
    """Minimal client for ``POST /rerank`` from chinese-ime-lm's API server."""

    def __init__(self, config: SemanticScreenConfig) -> None:
        self.config = config

    def score(self, context: str, text: str) -> float:
        payload = json.dumps(
            {
                "context": context,
                "candidates": [text],
                "model_type": self.config.model,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        request = urllib.request.Request(
            self.config.url,
            data=payload,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(
                request,
                timeout=self.config.timeout,
            ) as response:
                body = response.read()
                status = int(getattr(response, "status", 200))
        except urllib.error.HTTPError as exc:
            detail = exc.read(512).decode("utf-8", errors="replace")
            raise SemanticScreenUnavailable(
                f"reranker HTTP {exc.code} at {_safe_url(self.config.url)}: "
                f"{detail.strip() or exc.reason}"
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise SemanticScreenUnavailable(
                f"reranker unavailable at {_safe_url(self.config.url)}: {exc}"
            ) from exc
        if status != 200:
            raise SemanticScreenUnavailable(
                f"reranker returned HTTP {status} at {_safe_url(self.config.url)}."
            )
        try:
            decoded = json.loads(body.decode("utf-8"))
            result = decoded["results"][0]
            score = float(result["score"])
        except (KeyError, IndexError, TypeError, ValueError, UnicodeError) as exc:
            raise SemanticScreenUnavailable(
                "reranker response did not contain a numeric result score."
            ) from exc
        if not math.isfinite(score):
            raise SemanticScreenUnavailable("reranker returned a non-finite score.")
        return score


def _prose_blocks(markdown: str) -> list[tuple[int, str]]:
    """Join soft-wrapped Markdown prose into paragraphs with a source line.

    Compiled chapters normally put one paragraph on one line, but reviewed
    Markdown can be hard-wrapped.  Scoring a wrapped fragment as a sentence
    would create false outliers, so continuous prose lines are joined until a
    blank line or a structural block (heading, table, code, image) appears.
    """

    blocks: list[tuple[int, str]] = []
    buffer: list[str] = []
    start_line = 0
    in_fence = False

    def flush() -> None:
        nonlocal buffer, start_line
        if buffer:
            blocks.append((start_line, "".join(buffer)))
            buffer = []
            start_line = 0

    for line_number, raw_line in enumerate(markdown.splitlines(), start=1):
        stripped = raw_line.strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            flush()
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if not stripped:
            flush()
            continue
        structural = (
            _HORIZONTAL_RULE.fullmatch(stripped) is not None
            or stripped.startswith("#")
            or stripped.startswith("|")
            or stripped.count("|") >= 2
            or stripped.startswith("![")
            or _FOOTNOTE_DEFINITION.match(stripped) is not None
            or (
                stripped.startswith("<!--")
                and stripped.endswith("-->")
            )
        )
        if structural:
            flush()
            continue
        text = _HTML_COMMENT.sub("", stripped)
        text = _HTML_TAG.sub("", text)
        text = _BLOCKQUOTE_MARKER.sub("", text)
        text = _LIST_MARKER.sub("", text)
        text = _INLINE_FOOTNOTE.sub("", text)
        text = _MARKDOWN_LINK.sub(r"\1", text)
        text = text.strip()
        if not text:
            flush()
            continue
        if not buffer:
            start_line = line_number
        buffer.append(text)
    flush()
    return blocks


def extract_sentences_from_markdown(
    markdown: str,
    *,
    chapter_id: str,
    chapter_title: str,
    min_chars: int = 12,
) -> tuple[list[SentenceRef], dict[str, int]]:
    """Extract scoreable prose sentences with source line numbers.

    Markdown headings, tables, images, code, HTML comments, footnote
    definitions and inline footnote references are intentionally skipped: they
    are not continuous reader-facing prose and would inflate false positives.
    """

    sentences: list[SentenceRef] = []
    skipped_short = 0
    split_long = 0
    previous = ""
    for line_number, paragraph in _prose_blocks(markdown):
        for unit in _split_units(paragraph):
            chunks = _split_long_unit(unit)
            if len(chunks) > 1:
                split_long += 1
            for chunk in chunks:
                chunk = chunk.strip()
                if not chunk:
                    continue
                if _han_count(chunk) < min_chars:
                    skipped_short += 1
                    if _han_count(chunk) > 0:
                        previous = chunk
                    continue
                sentences.append(
                    SentenceRef(
                        chapter_id=chapter_id,
                        chapter_title=chapter_title,
                        line=line_number,
                        text=chunk,
                        context=previous[-40:],
                    )
                )
                previous = chunk
    return sentences, {
        "skipped_short": skipped_short,
        "split_long": split_long,
    }


def collect_sentences(
    chapter_dir: Path,
    manifest: Sequence[Mapping[str, Any]],
    *,
    min_chars: int = 12,
    max_sentences: int = 600,
) -> tuple[list[SentenceRef], dict[str, Any]]:
    """Collect sentences across a reader chapter bundle and cap the sample."""

    all_sentences: list[SentenceRef] = []
    skipped_short = 0
    split_long = 0
    for item in manifest:
        filename = str(item.get("filename") or "")
        if not filename:
            raise SemanticScreenError("Chapter manifest entry has no filename.")
        path = chapter_dir / filename
        if not path.is_file():
            raise SemanticScreenError(f"Reader chapter file not found: {path}")
        try:
            markdown = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise SemanticScreenError(
                f"Cannot read reader chapter {path}: {exc}"
            ) from exc
        chapter_id = str(item.get("id") or filename)
        chapter_title = (
            str(item.get("display_title") or "").strip()
            or str(item.get("title") or "").strip()
            or Path(filename).stem
        )
        extracted, stats = extract_sentences_from_markdown(
            markdown,
            chapter_id=chapter_id,
            chapter_title=chapter_title,
            min_chars=min_chars,
        )
        all_sentences.extend(extracted)
        skipped_short += stats["skipped_short"]
        split_long += stats["split_long"]
    sampled, is_sample = _evenly_sample(all_sentences, max_sentences)
    return sampled, {
        "chapter_count": len(manifest),
        "sentence_count": len(all_sentences),
        "scored_count": len(sampled),
        "sampled": is_sample,
        "skipped_short": skipped_short,
        "split_long": split_long,
    }


def screen_sentences(
    sentences: Sequence[SentenceRef],
    client: Any,
    config: SemanticScreenConfig,
) -> dict[str, Any]:
    """Score sentences and build the audit payload (without file I/O)."""

    started = dt.datetime.now(dt.timezone.utc)
    scored: list[tuple[SentenceRef, float]] = []
    for sentence in sentences:
        scored.append((sentence, float(client.score(sentence.context, sentence.text))))
    scores = [score for _, score in scored]
    statistics = _score_statistics(scores)
    flagged: list[dict[str, Any]] = []
    for sentence, score in scored:
        robust_z = _robust_z(score, statistics)
        reasons: list[str] = []
        if statistics["scale"] > 0 and robust_z <= -config.z_threshold:
            reasons.append("relative_outlier")
        if config.absolute_floor is not None and score <= config.absolute_floor:
            reasons.append("absolute_floor")
        if not reasons:
            continue
        severity = (
            "severe"
            if (
                (
                    statistics["scale"] > 0
                    and robust_z <= -(config.z_threshold + 1.5)
                )
                or "absolute_floor" in reasons
            )
            else "warning"
        )
        flagged.append(
            {
                "chapter_id": sentence.chapter_id,
                "chapter_title": sentence.chapter_title,
                "line": sentence.line,
                "text": sentence.text,
                "score": round(score, 6),
                "robust_z": round(robust_z, 3),
                "severity": severity,
                "reasons": reasons,
            }
        )
    flagged.sort(key=lambda item: (item["score"], item["chapter_id"], item["line"]))
    flag_count = len(flagged)
    scored_count = len(scored)
    flagged_ratio = flag_count / scored_count if scored_count else 0.0
    severe_count = sum(1 for item in flagged if item["severity"] == "severe")
    would_block = bool(
        severe_count
        or flagged_ratio > config.max_flagged_ratio
    )
    notes: list[str] = []
    if scored_count < 10:
        notes.append(
            "有效句少于 10 条，稳健离群检测不启用，仅应用 absolute_floor（如已配置）。"
        )
    if statistics["scale"] <= 0 and config.absolute_floor is None:
        notes.append("句分数没有足够离散度，本次没有可用的离群判定。")
    status = "warned" if flagged else "passed"
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": started.isoformat().replace("+00:00", "Z"),
        "status": status,
        "would_block": would_block,
        "mode": config.mode,
        "model": {
            "service": _safe_url(config.url),
            "model_type": config.model,
            "name": f"pinyin-ime-reranker-{config.model}",
        },
        "statistics": {
            **statistics,
            "min": round(min(scores), 6) if scores else None,
            "max": round(max(scores), 6) if scores else None,
        },
        "thresholds": {
            "z_threshold": config.z_threshold,
            "absolute_floor": config.absolute_floor,
            "max_flagged_ratio": config.max_flagged_ratio,
            "min_chars": config.min_chars,
        },
        "scored_count": scored_count,
        "flag_count": flag_count,
        "flagged_ratio": round(flagged_ratio, 6),
        "severe_count": severe_count,
        "flagged": flagged[:200],
        "flagged_truncated": max(0, flag_count - 200),
        "notes": notes,
        "limitations": list(LIMITATIONS),
    }


def enforce_semantic_screen(
    output_dir: Path,
    chapter_dir: Path,
    manifest: Sequence[Mapping[str, Any]],
    chapters_sha256: str,
    config: SemanticScreenConfig,
    *,
    client_factory: Callable[[SemanticScreenConfig], Any] | None = None,
) -> dict[str, Any]:
    """Run the screen before a publisher lands reader-facing files.

    ``warn`` records findings and lets the publisher continue.  ``strict``
    raises after writing the report when the calibrated block condition is met
    or when the scorer cannot be reached.
    """

    if not config.enabled:
        return {"status": "disabled", "mode": "off"}
    report_path = output_dir / REPORT_RELATIVE_PATH
    cached = _read_cached_report(report_path, chapters_sha256, config.digest)
    if cached is not None:
        _raise_if_blocked(cached, report_path, config)
        return cached

    sentences, extraction = collect_sentences(
        chapter_dir,
        manifest,
        min_chars=config.min_chars,
        max_sentences=config.max_sentences,
    )
    input_summary = {
        "chapters_sha256": chapters_sha256,
        "config_digest": config.digest,
        **extraction,
    }
    started = dt.datetime.now(dt.timezone.utc)
    if not sentences:
        report: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "generated_at": started.isoformat().replace("+00:00", "Z"),
            "status": "passed",
            "would_block": False,
            "mode": config.mode,
            "model": {
                "service": _safe_url(config.url),
                "model_type": config.model,
                "name": f"pinyin-ime-reranker-{config.model}",
            },
            "statistics": {
                "median": None,
                "mad": None,
                "scale": 0.0,
                "p10": None,
                "p90": None,
                "min": None,
                "max": None,
            },
            "thresholds": {
                "z_threshold": config.z_threshold,
                "absolute_floor": config.absolute_floor,
                "max_flagged_ratio": config.max_flagged_ratio,
                "min_chars": config.min_chars,
            },
            "scored_count": 0,
            "flag_count": 0,
            "flagged_ratio": 0.0,
            "severe_count": 0,
            "flagged": [],
            "flagged_truncated": 0,
            "notes": ["没有提取到可评分的中文正文句子。"],
            "limitations": list(LIMITATIONS),
            "input": input_summary,
            "config": config.public_summary(),
        }
        _write_reports(output_dir, report)
        return report

    factory = client_factory or RerankerClient
    try:
        client = factory(config)
        report = screen_sentences(sentences, client, config)
    except SemanticScreenUnavailable as exc:
        report = {
            "schema_version": SCHEMA_VERSION,
            "generated_at": started.isoformat().replace("+00:00", "Z"),
            "status": "unavailable",
            "would_block": False,
            "mode": config.mode,
            "model": {
                "service": _safe_url(config.url),
                "model_type": config.model,
                "name": f"pinyin-ime-reranker-{config.model}",
            },
            "statistics": {
                "median": None,
                "mad": None,
                "scale": 0.0,
                "p10": None,
                "p90": None,
                "min": None,
                "max": None,
            },
            "thresholds": {
                "z_threshold": config.z_threshold,
                "absolute_floor": config.absolute_floor,
                "max_flagged_ratio": config.max_flagged_ratio,
                "min_chars": config.min_chars,
            },
            "scored_count": 0,
            "flag_count": 0,
            "flagged_ratio": 0.0,
            "severe_count": 0,
            "flagged": [],
            "flagged_truncated": 0,
            "notes": [str(exc)],
            "limitations": list(LIMITATIONS),
            "input": input_summary,
            "config": config.public_summary(),
        }
        _write_reports(output_dir, report)
        if config.mode == "strict":
            raise
        return report
    report["input"] = input_summary
    report["config"] = config.public_summary()
    if config.mode == "strict" and report.get("would_block"):
        report["status"] = "blocked"
    report["elapsed_ms"] = round(
        (dt.datetime.now(dt.timezone.utc) - started).total_seconds() * 1000,
        2,
    )
    _write_reports(output_dir, report)
    _raise_if_blocked(report, report_path, config)
    return report


def summary_for_node(report: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Return the small metadata fragment publishers expose on graph nodes."""

    if not report or report.get("status") == "disabled":
        return None
    return {
        "status": report.get("status"),
        "would_block": bool(report.get("would_block")),
        "scored_count": report.get("scored_count", 0),
        "flag_count": report.get("flag_count", 0),
        "flagged_ratio": report.get("flagged_ratio", 0.0),
        "model": (report.get("model") or {}).get("name"),
        "report": str(REPORT_RELATIVE_PATH).replace("\\", "/"),
    }


def render_markdown_report(report: Mapping[str, Any]) -> str:
    status = str(report.get("status") or "unknown")
    model = report.get("model") or {}
    stats = report.get("statistics") or {}
    thresholds = report.get("thresholds") or {}
    lines = [
        "# 中文语义合理度抽检",
        "",
        f"- 状态：`{status}`",
        f"- 模型：`{model.get('name', '')}` @ `{model.get('service', '')}`",
        f"- 模式：`{report.get('mode', '')}`",
        f"- 评分句数：{report.get('scored_count', 0)}",
        f"- 命中句数：{report.get('flag_count', 0)}（{float(report.get('flagged_ratio') or 0):.2%}）",
        f"- 严格模式将阻断：{'是' if report.get('would_block') else '否'}",
        f"- 中位数：{stats.get('median')}，MAD：{stats.get('mad')}，尺度：{stats.get('scale')}",
        (
            f"- 阈值：z ≤ -{thresholds.get('z_threshold')}；"
            f"absolute_floor={thresholds.get('absolute_floor')}；"
            f"最大命中率={thresholds.get('max_flagged_ratio')}"
        ),
        "",
    ]
    if report.get("notes"):
        lines.extend(["## 说明", ""])
        lines.extend(f"- {note}" for note in report.get("notes") or [])
        lines.append("")
    flagged = list(report.get("flagged") or [])
    if flagged:
        lines.extend(
            [
                "## 命中句（按分数升序）",
                "",
                "| 章节 | 行 | 分数 | 稳健 z | 级别 | 原因 | 原文 |",
                "| --- | ---: | ---: | ---: | --- | --- | --- |",
            ]
        )
        for item in flagged[:100]:
            text = str(item.get("text") or "").replace("|", "\\|").replace("\n", " ")
            reasons = ", ".join(str(reason) for reason in item.get("reasons") or [])
            lines.append(
                f"| {item.get('chapter_title', '')} | {item.get('line', '')} | "
                f"{item.get('score')} | {item.get('robust_z')} | "
                f"{item.get('severity')} | {reasons} | {text} |"
            )
        if len(flagged) > 100:
            lines.append("")
            lines.append(f"仅展示前 100 条；完整命中列表见 JSON 报告。")
        lines.append("")
    lines.extend(["## 限制", ""])
    lines.extend(f"- {item}" for item in report.get("limitations") or [])
    lines.append("")
    return "\n".join(lines)


def _raise_if_blocked(
    report: Mapping[str, Any],
    report_path: Path,
    config: SemanticScreenConfig,
) -> None:
    if config.mode != "strict" or not report.get("would_block"):
        return
    raise SemanticScreenBlocked(
        "中文语义合理度抽检达到 strict 阻断条件："
        f"命中 {report.get('flag_count')} / {report.get('scored_count')} 句，"
        f"严重 {report.get('severe_count')} 句。报告：{report_path}"
    )


def _read_cached_report(
    path: Path,
    chapters_sha256: str,
    config_digest: str,
) -> dict[str, Any] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("status") == "unavailable":
        return None
    input_summary = payload.get("input")
    if not isinstance(input_summary, dict):
        return None
    if input_summary.get("chapters_sha256") != chapters_sha256:
        return None
    if input_summary.get("config_digest") != config_digest:
        return None
    return payload


def _write_reports(output_dir: Path, report: Mapping[str, Any]) -> None:
    json_path = output_dir / REPORT_RELATIVE_PATH
    markdown_path = output_dir / MARKDOWN_RELATIVE_PATH
    _atomic_write_text(
        json_path,
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
    )
    _atomic_write_text(markdown_path, render_markdown_report(report))


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        temporary.write_text(text, encoding="utf-8", newline="\n")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _split_units(text: str) -> list[str]:
    units: list[str] = []
    start = 0
    index = 0
    while index < len(text):
        if text[index] in _SENTENCE_ENDINGS:
            end = index + 1
            while end < len(text) and text[end] in _CLOSING_MARKS:
                end += 1
            unit = text[start:end].strip()
            if unit:
                units.append(unit)
            start = end
            index = end
            continue
        index += 1
    tail = text[start:].strip()
    if tail:
        units.append(tail)
    return units


def _split_long_unit(text: str, limit: int = 80) -> list[str]:
    if len(text) <= limit:
        return [text]
    parts = re.split(r"(?<=[，、：:])", text)
    chunks: list[str] = []
    buffer = ""
    for part in parts:
        if not part:
            continue
        if len(buffer) + len(part) <= limit:
            buffer += part
            continue
        if buffer:
            chunks.append(buffer)
            buffer = ""
        while len(part) > limit:
            chunks.append(part[:limit])
            part = part[limit:]
        buffer = part
    if buffer:
        chunks.append(buffer)
    return chunks or [text]


def _evenly_sample(
    items: Sequence[SentenceRef],
    limit: int,
) -> tuple[list[SentenceRef], bool]:
    if len(items) <= limit:
        return list(items), False
    if limit == 1:
        return [items[len(items) // 2]], True
    indices = sorted(
        {
            round(index * (len(items) - 1) / (limit - 1))
            for index in range(limit)
        }
    )
    return [items[index] for index in indices], True


def _han_count(text: str) -> int:
    return sum(1 for character in text if _HAN_RANGE[0] <= character <= _HAN_RANGE[1])


def _score_statistics(scores: Sequence[float]) -> dict[str, Any]:
    if not scores:
        return {
            "median": None,
            "mad": None,
            "scale": 0.0,
            "p10": None,
            "p90": None,
        }
    ordered = sorted(scores)
    median = _median(ordered)
    mad = _median([abs(value - median) for value in ordered])
    scale = 1.4826 * mad
    if scale < 0.02:
        mean = sum(scores) / len(scores)
        variance = sum((value - mean) ** 2 for value in scores) / len(scores)
        scale = math.sqrt(variance)
    if len(scores) < 10:
        scale = 0.0
    return {
        "median": round(median, 6),
        "mad": round(mad, 6),
        "scale": round(scale, 6),
        "p10": round(_percentile(ordered, 0.10), 6),
        "p90": round(_percentile(ordered, 0.90), 6),
    }


def _median(values: Sequence[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2


def _percentile(ordered: Sequence[float], fraction: float) -> float:
    if not ordered:
        return 0.0
    position = (len(ordered) - 1) * fraction
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    weight = position - lower
    return ordered[lower] * (1 - weight) + ordered[upper] * weight


def _robust_z(score: float, statistics: Mapping[str, Any]) -> float:
    scale = float(statistics.get("scale") or 0.0)
    median = statistics.get("median")
    if scale <= 0 or median is None:
        return 0.0
    return (score - float(median)) / scale
