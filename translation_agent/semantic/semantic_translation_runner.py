"""Concurrent, hash-bound DeepSeek runner for semantic EPUB units."""

from __future__ import annotations


def _ensure_checkout_importable() -> None:
    """Let `python path/to/entry.py` import this package from a checkout."""
    import sys
    from pathlib import Path

    here = Path(__file__).resolve()
    for candidate in here.parents:
        if (candidate / "pyproject.toml").is_file() and (
            candidate / "translation_agent" / "__init__.py"
        ).is_file():
            root = str(candidate)
            if root not in sys.path:
                sys.path.insert(0, root)
            return


_ensure_checkout_importable()


import argparse
from concurrent.futures import CancelledError, FIRST_COMPLETED, ThreadPoolExecutor, wait
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Iterable, Mapping
import urllib.error
import urllib.parse
import urllib.request

from translation_agent.runtime.product_paths import dotenv_path
from translation_agent.runtime.pipeline_profiles import (
    REASONING_EFFORT_VALUES,
    THINKING_VALUES,
    ModelProfile,
    load_pipeline_profiles,
)
from translation_agent.semantic.semantic_apply import SemanticApplyError, validate_translation_pair
from translation_agent.semantic.semantic_ir import SemanticContractError, normalize_translation_unit_record


RUNNER_VERSION = "semantic-provider-batch-v4"
SYSTEM_PROMPT = "你是严谨的英译中学术图书译者，必须完整保留输入的语义和结构契约。"
USER_PROMPT_TEMPLATE = (
    "将以下英文图书 Markdown 完整、忠实地翻译为{target_language}，采用严谨、流畅的学术出版文体。\n"
    "不得摘要、删节、扩写或评论；正文、引文、标题、表格、图注和脚注都必须逐项翻译。\n"
    "只输出由 UNIT 标记包围的译文，不要代码围栏、说明、译者按或其他附加文字。\n"
    "UNIT 标记、SEMANTIC_TOKEN 占位符、标题层级、强调、列表、表格、链接和脚注结构必须原样且顺序不变。\n"
    "保持每个 UNIT 独立，不得跨 UNIT 合并、拆分或移动内容。修复明显的电子书断词或字母间误空格，但不猜改含义。\n"
    "书目与脚注引文中的作者名、原文书名/篇名、期刊名、出版信息和页码须准确保留；其解释性文字仍须翻译。\n"
    "索引概念词可翻译，人名、原文书名和定位页码须保持可识别且不得遗漏。\n"
    "使用中国大陆通行的简体字、中文标点和既定学术译名；同一术语和人名在全书中保持一致。\n"
    "术语表：\n{terms}\n\n{sections}"
)
PROMPT_CONTRACT_SHA256 = hashlib.sha256(
    f"{SYSTEM_PROMPT}\0{USER_PROMPT_TEMPLATE}".encode()
).hexdigest()

JAPANESE_SYSTEM_PROMPT = "你是严谨的日译中学术图书译者，必须完整保留输入的语义和结构契约。"
JAPANESE_USER_PROMPT_TEMPLATE = (
    "将以下日文图书 Markdown 完整、忠实地翻译为{target_language}，采用严谨、流畅的学术出版文体。\n"
    "不得摘要、删节、扩写或评论；正文、引文、标题、表格、图注和脚注都必须逐项翻译。\n"
    "只输出由 UNIT 标记包围的译文，不要代码围栏、说明、译者按或其他附加文字。\n"
    "UNIT 标记、SEMANTIC_TOKEN 占位符、标题层级、强调、列表、表格、链接和脚注结构必须原样且顺序不变。\n"
    "保持每个 UNIT 独立，不得跨 UNIT 合并、拆分或移动内容。修复跨页断句、日文断词与字母间误空格，但不猜改含义。\n"
    "日文汉字词须译为中国大陆通行译名；确实需要保留原词时，只在括号内保留必要术语。\n"
    "译文正文不得残留日文平假名或片假名句子；人名、机构名、原文书名与页码须可识别且不得遗漏。\n"
    "使用中国大陆通行的简体字与中文标点；同一术语和人名在全书中保持一致。\n"
    "术语表：\n{terms}\n\n{sections}"
)
JAPANESE_PROMPT_CONTRACT_SHA256 = hashlib.sha256(
    f"{PROMPT_CONTRACT_SHA256}\0ja\0{JAPANESE_SYSTEM_PROMPT}\0"
    f"{JAPANESE_USER_PROMPT_TEMPLATE}".encode()
).hexdigest()

GENERIC_SYSTEM_PROMPT = "你是严谨的学术图书译者，必须完整保留输入的语义和结构契约。"
GENERIC_USER_PROMPT_TEMPLATE = (
    "将以下图书 Markdown 完整、忠实地翻译为{target_language}，采用严谨、流畅的学术出版文体。\n"
    "不得摘要、删节、扩写或评论；正文、引文、标题、表格、图注和脚注都必须逐项翻译。\n"
    "只输出由 UNIT 标记包围的译文，不要代码围栏、说明、译者按或其他附加文字。\n"
    "UNIT 标记、SEMANTIC_TOKEN 占位符、标题层级、强调、列表、表格、链接和脚注结构必须原样且顺序不变。\n"
    "保持每个 UNIT 独立，不得跨 UNIT 合并、拆分或移动内容。修复明显的断词或字母间误空格，但不猜改含义。\n"
    "人名、原文书名、期刊名、出版信息和页码须准确保留；其解释性文字仍须翻译。\n"
    "使用中国大陆通行的简体字、中文标点和既定学术译名；同一术语和人名在全书中保持一致。\n"
    "术语表：\n{terms}\n\n{sections}"
)
GENERIC_PROMPT_CONTRACT_SHA256 = hashlib.sha256(
    f"{PROMPT_CONTRACT_SHA256}\0generic\0{GENERIC_SYSTEM_PROMPT}\0"
    f"{GENERIC_USER_PROMPT_TEMPLATE}".encode()
).hexdigest()

_HIRAGANA = re.compile(r"[\u3040-\u309f]")
_KATAKANA = re.compile(r"[\u30a0-\u30ff]")
_LATIN_LETTER = re.compile(r"[A-Za-z]")
_CJK_IDEOGRAPH = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
TOKEN_PATTERN = re.compile(
    r"\[\^[^\]\s]+\]"
    r"|\[\[[A-Z]+:[^\]]+\]\]"
    r"|(?<=\]\()[^)\s]+(?=\))"
    r"|</?[A-Za-z][^>]*>"
)
UNIT_START = "⟦UNIT:{unit_id}:START⟧"
UNIT_END = "⟦UNIT:{unit_id}:END⟧"


class SemanticTranslationError(ValueError):
    pass


class SemanticRequestError(SemanticTranslationError):
    def __init__(self, message: str, *, retryable: bool, status_code: int | None = None):
        super().__init__(message)
        self.retryable = retryable
        self.status_code = status_code


class SemanticOutputError(SemanticTranslationError):
    """Model content violates the translation contract; smaller batches may help."""


_LANGUAGE_ALIASES = {
    "": "auto",
    "auto": "auto",
    "ja": "ja",
    "jp": "ja",
    "jpn": "ja",
    "japanese": "ja",
    "日文": "ja",
    "日语": "ja",
    "日本語": "ja",
    "en": "en",
    "eng": "en",
    "english": "en",
    "英文": "en",
    "英语": "en",
    "zh": "zh",
    "zh-cn": "zh",
    "zh-hans": "zh",
    "chs": "zh",
    "中文": "zh",
    "简体中文": "zh",
    "chinese": "zh",
}


def normalize_source_language(value: str | None) -> str:
    if value is None:
        return "auto"
    key = str(value).strip().lower()
    return _LANGUAGE_ALIASES.get(key, key or "auto")


def detect_units_source_language(units: Iterable[Mapping[str, Any]]) -> str:
    kana = 0
    latin = 0
    cjk = 0
    for unit in units:
        text = str(unit.get("source_markdown") or "")
        kana += len(_HIRAGANA.findall(text)) + len(_KATAKANA.findall(text))
        latin += len(_LATIN_LETTER.findall(text))
        cjk += len(_CJK_IDEOGRAPH.findall(text))
    total = kana + cjk + latin
    if kana >= 12 or (kana >= 4 and total and kana / total >= 0.05):
        return "ja"
    if cjk >= 12 and kana < 4 and cjk > latin:
        return "zh"
    if latin >= 12:
        return "en"
    return "other"


def _prompt_family(source_language: str) -> str:
    return normalize_source_language(source_language)


def system_prompt_for_language(
    source_language: str,
    target_language: str = "简体中文",
) -> str:
    _ = target_language
    family = _prompt_family(source_language)
    if family == "ja":
        return JAPANESE_SYSTEM_PROMPT
    if family == "en":
        return SYSTEM_PROMPT
    return GENERIC_SYSTEM_PROMPT


def user_prompt_template_for_language(source_language: str) -> str:
    family = _prompt_family(source_language)
    if family == "ja":
        return JAPANESE_USER_PROMPT_TEMPLATE
    if family == "en":
        return USER_PROMPT_TEMPLATE
    return GENERIC_USER_PROMPT_TEMPLATE


def prompt_contract_sha256_for_language(
    source_language: str,
    target_language: str = "简体中文",
) -> str:
    _ = target_language
    family = _prompt_family(source_language)
    if family == "en":
        return PROMPT_CONTRACT_SHA256
    if family == "ja":
        return hashlib.sha256(
            f"{PROMPT_CONTRACT_SHA256}\0ja\0{JAPANESE_SYSTEM_PROMPT}\0"
            f"{JAPANESE_USER_PROMPT_TEMPLATE}".encode()
        ).hexdigest()
    if family == "zh":
        return hashlib.sha256(f"{PROMPT_CONTRACT_SHA256}\0zh".encode()).hexdigest()
    return hashlib.sha256(
        f"{PROMPT_CONTRACT_SHA256}\0generic\0{GENERIC_SYSTEM_PROMPT}\0"
        f"{GENERIC_USER_PROMPT_TEMPLATE}".encode()
    ).hexdigest()


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError as exc:
            raise SemanticTranslationError(f"invalid JSONL at {path}:{line_number}: {exc}") from exc
        if not isinstance(item, dict):
            raise SemanticTranslationError(f"unit must be an object: {path}:{line_number}")
        records.append(item)
    return records


def _atomic_text(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(value); handle.flush(); os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def load_env_file(path: Path) -> None:
    """Load simple KEY=VALUE secrets without executing the file as shell code."""
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        key, value = line.split("=", 1)
        key = key.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            continue
        value = value.strip().strip('"').strip("'")
        if key not in os.environ:
            os.environ[key] = value


def load_glossary(path: Path | None) -> dict[str, str]:
    if path is None:
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or not all(isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip() for k, v in value.items()):
        raise SemanticTranslationError("glossary must be a string-to-string JSON object")
    return {k.strip(): v.strip() for k, v in value.items()}


def protect_tokens(markdown: str) -> tuple[str, tuple[str, ...]]:
    tokens: list[str] = []

    def replace(match: re.Match[str]) -> str:
        tokens.append(match.group(0))
        return f"⟦SEMANTIC_TOKEN_{len(tokens) - 1:04d}⟧"

    return TOKEN_PATTERN.sub(replace, markdown), tuple(tokens)


def restore_tokens(value: str, tokens: Iterable[str]) -> str:
    result = value.strip()
    fenced = re.fullmatch(r"```(?:markdown|md)?\s*\n(?P<body>[\s\S]*?)\n```", result, flags=re.I)
    if fenced:
        result = fenced.group("body").strip()
    token_list = tuple(tokens)
    found = re.findall(r"⟦SEMANTIC_TOKEN_(\d{4})⟧", result)
    expected = [f"{index:04d}" for index in range(len(token_list))]
    if found != expected:
        raise SemanticOutputError(f"model changed protected token order/count: expected={expected}, actual={found}")
    for index, token in enumerate(token_list):
        result = result.replace(f"⟦SEMANTIC_TOKEN_{index:04d}⟧", token)
    return result.strip()


def _validate_units(units: list[dict[str, Any]]) -> None:
    seen: set[str] = set()
    closed_chapters: set[str] = set()
    current_chapter = ""
    expected_sequence = 0
    for position, unit in enumerate(units, 1):
        try:
            canonical = normalize_translation_unit_record(unit)
        except (SemanticContractError, TypeError, ValueError) as exc:
            raise SemanticTranslationError(
                f"invalid source translation unit at position {position}: {exc}"
            ) from exc
        if canonical.id in seen:
            raise SemanticTranslationError(
                f"duplicate translation unit id: {canonical.id!r}"
            )
        if canonical.chapter_id != current_chapter:
            if canonical.chapter_id in closed_chapters:
                raise SemanticTranslationError(
                    f"chapter units are not contiguous: {canonical.chapter_id}"
                )
            if current_chapter:
                closed_chapters.add(current_chapter)
            current_chapter = canonical.chapter_id
            expected_sequence = 1
        else:
            expected_sequence += 1
        if canonical.sequence != expected_sequence:
            raise SemanticTranslationError(
                "non-contiguous chapter units: "
                f"{canonical.chapter_id} expected={expected_sequence} "
                f"actual={canonical.sequence}"
            )
        seen.add(canonical.id)


def batch_units(units: list[dict[str, Any]], *, max_chars: int = 9000) -> list[list[dict[str, Any]]]:
    if max_chars < 1:
        raise SemanticTranslationError("max_chars must be positive")
    _validate_units(units)
    batches: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    current_chars = 0
    for unit in units:
        size = len(str(unit["source_markdown"])) + len(str(unit["id"])) * 2 + 64
        if current and (str(unit["chapter_id"]) != str(current[-1]["chapter_id"]) or current_chars + size > max_chars):
            batches.append(current); current = []; current_chars = 0
        current.append(unit); current_chars += size
    if current:
        batches.append(current)
    return batches


def build_prompt(
    batch: list[dict[str, Any]],
    *,
    target_language: str,
    glossary: dict[str, str],
    source_language: str = "en",
) -> tuple[str, list[tuple[str, tuple[str, ...]]]]:
    sections: list[str] = []
    protected: list[tuple[str, tuple[str, ...]]] = []
    for unit in batch:
        unit_id = str(unit["id"])
        body, tokens = protect_tokens(str(unit["source_markdown"]))
        protected.append((unit_id, tokens))
        sections.append(f"{UNIT_START.format(unit_id=unit_id)}\n{body}\n{UNIT_END.format(unit_id=unit_id)}")
    terms = "\n".join(f"- {a} => {b}" for a, b in glossary.items()) or "- 无"
    return (
        user_prompt_template_for_language(source_language).format(
            target_language=target_language,
            terms=terms,
            sections="\n\n".join(sections),
        ),
        protected,
    )


def _batch_key(
    batch: list[dict[str, Any]],
    *,
    model: str,
    target_language: str,
    glossary: dict[str, str],
    provider: str = "custom",
    base_url: str = "",
    prompt_profile: str = RUNNER_VERSION,
    thinking: str = "disabled",
    temperature: float = 0.0,
    source_language: str = "en",
) -> str:
    prompt, _protected = build_prompt(
        batch,
        target_language=target_language,
        glossary=glossary,
        source_language=source_language,
    )
    payload = {
        "runner": RUNNER_VERSION,
        "prompt_contract_sha256": prompt_contract_sha256_for_language(
            source_language, target_language
        ),
        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        "units": [(u["id"], u["source_sha256"]) for u in batch],
        "provider": provider.strip().lower(),
        "base_url": base_url.rstrip("/"),
        "model": model,
        "target": target_language,
        "source_language": normalize_source_language(source_language),
        "prompt_profile": prompt_profile,
        "thinking": thinking,
        "temperature": temperature,
        "glossary": glossary,
    }
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


UNIT_CACHE_DIRNAME = "units"


def _unit_cache_path(cache_dir: Path, unit_key: str) -> Path:
    return cache_dir / UNIT_CACHE_DIRNAME / f"{unit_key}.json"


def _unit_cache_key(
    unit: Mapping[str, Any],
    *,
    model: str,
    target_language: str,
    glossary: dict[str, str],
    provider: str = "custom",
    base_url: str = "",
    prompt_profile: str = RUNNER_VERSION,
    thinking: str = "disabled",
    temperature: float = 0.0,
    source_language: str = "en",
) -> str:
    payload = {
        "runner": RUNNER_VERSION,
        "prompt_contract_sha256": prompt_contract_sha256_for_language(
            source_language, target_language
        ),
        "unit": str(unit.get("id") or ""),
        "source_sha256": str(unit.get("source_sha256") or ""),
        "provider": provider.strip().lower(),
        "base_url": base_url.rstrip("/"),
        "model": model,
        "target": target_language,
        "source_language": normalize_source_language(source_language),
        "prompt_profile": prompt_profile,
        "thinking": thinking,
        "temperature": temperature,
        "glossary": glossary,
    }
    return hashlib.sha256(
        json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode()
    ).hexdigest()


def _parse_batch(
    raw: str,
    protected: list[tuple[str, tuple[str, ...]]],
    batch: list[dict[str, Any]],
    *,
    target_language: str,
    glossary: dict[str, str] | None = None,
) -> list[str]:
    cursor = 0
    values: list[str] = []
    for (unit_id, tokens), unit in zip(protected, batch):
        start = UNIT_START.format(unit_id=unit_id); end = UNIT_END.format(unit_id=unit_id)
        start_at = raw.find(start, cursor)
        if start_at < 0 or raw.find(start, start_at + len(start)) >= 0:
            raise SemanticOutputError(f"missing or duplicate UNIT start marker: {unit_id}")
        end_at = raw.find(end, start_at + len(start))
        if end_at < 0:
            raise SemanticOutputError(f"missing UNIT end marker: {unit_id}")
        value = restore_tokens(raw[start_at + len(start):end_at], tokens)
        source = str(unit["source_markdown"])
        if not value or len(value) < max(1, int(len(source) * 0.12)) or len(value) > max(300, int(len(source) * 4.5)):
            raise SemanticOutputError(f"implausible translated length: {unit_id}")
        try:
            validate_translation_pair(
                source,
                value,
                unit_id=unit_id,
                target_language=target_language,
                glossary=glossary or {},
            )
        except SemanticApplyError as exc:
            raise SemanticOutputError(str(exc)) from exc
        values.append(value); cursor = end_at + len(end)
    if re.search(r"⟦UNIT:[^:]+:(?:START|END)⟧", raw[cursor:]):
        raise SemanticOutputError("unexpected trailing UNIT marker")
    return values


def translate_units(
    units_path: Path,
    output_path: Path,
    *,
    target_language: str = "简体中文",
    glossary: dict[str, str] | None = None,
    model: str = "deepseek-v4-flash",
    provider: str = "custom",
    base_url: str = "",
    prompt_profile: str = RUNNER_VERSION,
    thinking: str = "disabled",
    temperature: float = 0.0,
    cache_dir: Path | None = None,
    request: Callable[[str], str] | None = None,
    max_chars: int = 9000,
    concurrency: int = 16,
    retries: int = 3,
    source_language: str = "en",
    progress: Callable[[int, int, bool], None] | None = None,
) -> dict[str, Any]:
    if not provider.strip() or not prompt_profile.strip():
        raise SemanticTranslationError("provider and prompt_profile must not be empty")
    if thinking not in THINKING_VALUES:
        raise SemanticTranslationError(
            f"thinking must be one of {', '.join(THINKING_VALUES)}"
        )
    if not 0.0 <= temperature <= 2.0:
        raise SemanticTranslationError("temperature must be between 0 and 2")
    glossary = glossary or {}; units = _read_jsonl(units_path)
    requested_language = normalize_source_language(source_language)
    if requested_language == "auto":
        detected = detect_units_source_language(units)
        effective_language = "en" if detected == "other" else detected
    else:
        effective_language = requested_language
    batches = batch_units(units, max_chars=max_chars)
    prepared = []
    for index, batch in enumerate(batches):
        prompt, protected = build_prompt(
            batch,
            target_language=target_language,
            glossary=glossary,
            source_language=effective_language,
        )
        key = _batch_key(
            batch,
            model=model,
            target_language=target_language,
            glossary=glossary,
            provider=provider,
            base_url=base_url,
            prompt_profile=prompt_profile,
            thinking=thinking,
            temperature=temperature,
            source_language=effective_language,
        )
        prepared.append((index, batch, prompt, protected, key))
    if request is None:
        rows = [
            {
                "batch": index + 1,
                "unit_ids": [unit["id"] for unit in batch],
                "provider": provider,
                "base_url": base_url.rstrip("/"),
                "model": model,
                "target_language": target_language,
                "source_language": effective_language,
                "prompt_profile": prompt_profile,
                "thinking": thinking,
                "temperature": temperature,
                "prompt": prompt,
                "cache_key": key,
            }
            for index, batch, prompt, _, key in prepared
        ]
        _atomic_text(output_path, "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows))
        return {"status": "passed", "mode": "prepare", "unit_count": len(units), "batch_count": len(batches), "cache_hits": 0, "source_language": effective_language, "output": str(output_path.resolve())}

    if retries < 1:
        raise SemanticTranslationError("retries must be positive")
    stopped = threading.Event()

    def _row(unit: Mapping[str, Any], value: str, cache_key: str) -> dict[str, Any]:
        return {
            "schema_version": unit.get("schema_version", 1),
            "id": unit["id"],
            "chapter_id": unit["chapter_id"],
            "sequence": unit["sequence"],
            "source_sha256": unit["source_sha256"],
            "translated_markdown": value,
            "translation_provider": provider,
            "translation_base_url": base_url.rstrip("/"),
            "translation_model": model,
            "translation_prompt_profile": prompt_profile,
            "translation_source_language": effective_language,
            "translation_thinking": thinking,
            "translation_temperature": temperature,
            "translation_cache_key": cache_key,
        }

    def _unit_cache_hits(
        batch: list[dict[str, Any]],
    ) -> list[dict[str, Any]] | None:
        if cache_dir is None:
            return None
        rows: list[dict[str, Any]] = []
        for unit in batch:
            unit_key = _unit_cache_key(
                unit,
                model=model,
                target_language=target_language,
                glossary=glossary,
                provider=provider,
                base_url=base_url,
                prompt_profile=prompt_profile,
                thinking=thinking,
                temperature=temperature,
                source_language=effective_language,
            )
            path = _unit_cache_path(cache_dir, unit_key)
            if not path.is_file():
                return None
            try:
                value = str(
                    json.loads(path.read_text(encoding="utf-8"))["translated_markdown"]
                )
            except (OSError, UnicodeError, json.JSONDecodeError, KeyError, TypeError):
                return None
            try:
                validate_translation_pair(
                    str(unit["source_markdown"]),
                    value,
                    unit_id=str(unit["id"]),
                    target_language=target_language,
                    glossary=glossary,
                )
            except SemanticApplyError:
                return None
            rows.append(_row(unit, value, unit_key))
        return rows

    def _write_unit_cache(batch: list[dict[str, Any]], values: list[str]) -> None:
        if cache_dir is None:
            return
        for unit, value in zip(batch, values):
            unit_key = _unit_cache_key(
                unit,
                model=model,
                target_language=target_language,
                glossary=glossary,
                provider=provider,
                base_url=base_url,
                prompt_profile=prompt_profile,
                thinking=thinking,
                temperature=temperature,
                source_language=effective_language,
            )
            cache_path = _unit_cache_path(cache_dir, unit_key)
            if cache_path.is_file():
                continue
            _atomic_text(
                cache_path,
                json.dumps(
                    {
                        "cache_key": unit_key,
                        "unit_id": unit["id"],
                        "source_sha256": unit["source_sha256"],
                        "translated_markdown": value,
                    },
                    ensure_ascii=False,
                )
                + "\n",
            )

    def execute(item: tuple[int, list[dict[str, Any]], str, list[tuple[str, tuple[str, ...]]], str]) -> tuple[int, list[dict[str, Any]], bool]:
        index, batch, prompt, protected, key = item

        def run_batch(
            current_batch: list[dict[str, Any]],
            current_prompt: str,
            current_protected: list[tuple[str, tuple[str, ...]]],
            current_key: str,
        ) -> tuple[list[dict[str, Any]], bool]:
            cache_path = cache_dir / f"{current_key}.json" if cache_dir else None
            cached = bool(cache_path and cache_path.is_file())
            if not cached:
                unit_rows = _unit_cache_hits(current_batch)
                if unit_rows is not None:
                    if cache_path is not None:
                        _atomic_text(
                            cache_path,
                            json.dumps(
                                {"cache_key": current_key, "unit_cache": True},
                                ensure_ascii=False,
                            )
                            + "\n",
                        )
                    return unit_rows, True
            last_error: Exception | None = None
            for attempt in range(1, retries + 1):
                if stopped.is_set():
                    raise CancelledError("translation stopped after another batch failed")
                try:
                    if cached:
                        payload = json.loads(cache_path.read_text(encoding="utf-8"))
                        if payload.get("unit_cache") is True:
                            rows = _unit_cache_hits(current_batch)
                            if rows is None:
                                raise SemanticOutputError(
                                    f"invalid batch cache {current_key}: unit cache is incomplete"
                                )
                            return rows, True
                        raw = str(payload["model_output"])
                    else:
                        raw = request(current_prompt)
                    values = _parse_batch(
                        raw,
                        current_protected,
                        current_batch,
                        target_language=target_language,
                        glossary=glossary,
                    )
                    if cache_path and not cached:
                        _atomic_text(cache_path, json.dumps({"cache_key": current_key, "model_output": raw}, ensure_ascii=False) + "\n")
                    _write_unit_cache(current_batch, values)
                    rows = [
                        _row(unit, value, current_key)
                        for unit, value in zip(current_batch, values)
                    ]
                    return rows, cached
                except Exception as exc:
                    last_error = exc
                    if cached:
                        raise SemanticTranslationError(f"invalid batch cache {current_key}: {exc}") from exc
                    if not isinstance(exc, (SemanticRequestError, SemanticOutputError)):
                        raise
                    if isinstance(exc, SemanticRequestError) and not exc.retryable:
                        raise
                    if attempt < retries:
                        time.sleep(min(0.25 * (2 ** (attempt - 1)), 1.0))

            if len(current_batch) > 1 and isinstance(last_error, SemanticOutputError):
                midpoint = len(current_batch) // 2
                split_rows: list[dict[str, Any]] = []
                split_cached = True
                for child in (current_batch[:midpoint], current_batch[midpoint:]):
                    child_prompt, child_protected = build_prompt(
                        child,
                        target_language=target_language,
                        glossary=glossary,
                        source_language=effective_language,
                    )
                    child_key = _batch_key(
                        child,
                        model=model,
                        target_language=target_language,
                        glossary=glossary,
                        provider=provider,
                        base_url=base_url,
                        prompt_profile=prompt_profile,
                        thinking=thinking,
                        temperature=temperature,
                        source_language=effective_language,
                    )
                    child_rows, child_cached = run_batch(child, child_prompt, child_protected, child_key)
                    split_rows.extend(child_rows)
                    split_cached = split_cached and child_cached
                return split_rows, split_cached
            if isinstance(last_error, SemanticRequestError):
                raise SemanticRequestError(
                    f"batch failed after {retries} attempts: {last_error}",
                    retryable=last_error.retryable,
                    status_code=last_error.status_code,
                ) from last_error
            raise SemanticOutputError(f"batch failed after {retries} attempts: {last_error}") from last_error

        try:
            rows, cached = run_batch(batch, prompt, protected, key)
        except Exception:
            stopped.set()
            raise
        return index, rows, cached

    completed: dict[int, list[dict[str, Any]]] = {}; cache_hits = 0
    executor = ThreadPoolExecutor(max_workers=max(1, concurrency))
    pending = iter(prepared)
    futures = set()
    try:
        for _ in range(max(1, concurrency)):
            item = next(pending, None)
            if item is None or stopped.is_set():
                break
            futures.add(executor.submit(execute, item))
        while futures:
            done, futures = wait(futures, return_when=FIRST_COMPLETED)
            # Observe every completed failure before submitting more work.
            for future in done:
                if future.exception() is not None and not isinstance(future.exception(), CancelledError):
                    future.result()
            for future in done:
                if isinstance(future.exception(), CancelledError):
                    continue
                index, rows, cached = future.result(); completed[index] = rows; cache_hits += int(cached)
                if progress is not None:
                    progress(len(completed), len(batches), cached)
            for _ in done:
                item = next(pending, None)
                if item is None or stopped.is_set():
                    break
                futures.add(executor.submit(execute, item))
    finally:
        stopped.set()
        # urllib calls already in flight finish under their transport timeout;
        # join them so successful cache writes finish before returning the error.
        executor.shutdown(wait=True, cancel_futures=True)
    results = [row for index in range(len(batches)) for row in completed[index]]
    _atomic_text(output_path, "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in results))
    return {"status": "passed", "mode": "run", "unit_count": len(results), "batch_count": len(batches), "cache_hits": cache_hits, "output": str(output_path.resolve())}


def _read_chat_payload(response: Any, *, stream: bool) -> Any:
    if not stream:
        return json.loads(response.read().decode("utf-8"))

    ordinary_lines: list[str] = []
    content: list[str] = []
    saw_event = False
    finished = False
    for raw in response:
        line = raw.decode("utf-8").strip()
        if not line.startswith("data:"):
            if not saw_event and line and not line.startswith(":"):
                ordinary_lines.append(line)
            continue
        saw_event = True
        data = line[5:].strip()
        if data == "[DONE]":
            finished = True
            break
        if not data:
            continue
        event = json.loads(data)
        if not isinstance(event, dict):
            raise SemanticRequestError("OpenAI-compatible stream returned an invalid event", retryable=True)
        error = event.get("error")
        if error:
            code = error.get("code") if isinstance(error, dict) else None
            status = error.get("status") if isinstance(error, dict) else None
            raw_status = code if code is not None else status
            status_code = (
                raw_status if isinstance(raw_status, int)
                else int(raw_status) if isinstance(raw_status, str) and raw_status.isdigit()
                else None
            )
            error_type = str(error.get("type") or "").casefold() if isinstance(error, dict) else ""
            permanent_type = error_type in {"authentication_error", "permission_error", "invalid_request_error"}
            retryable = not permanent_type and (
                status_code is None or status_code in (408, 409, 425, 429) or 500 <= status_code < 600
            )
            detail = str(error.get("message") or error)[:400] if isinstance(error, dict) else str(error)[:400]
            raise SemanticRequestError(
                f"OpenAI-compatible stream returned an error event: {detail}",
                retryable=retryable,
                status_code=status_code,
            )
        choices = event.get("choices")
        if not isinstance(choices, list) or not choices:
            continue
        choice = choices[0]
        if not isinstance(choice, dict):
            raise SemanticRequestError("OpenAI-compatible stream returned an invalid choice", retryable=True)
        reason = choice.get("finish_reason")
        if reason == "length":
            raise SemanticOutputError("OpenAI-compatible stream reached its output limit")
        if reason == "stop":
            finished = True
        delta = choice.get("delta")
        value = delta.get("content") if isinstance(delta, dict) else None
        if isinstance(value, str) and value:
            content.append(value)

    if not saw_event:
        return json.loads("\n".join(ordinary_lines))
    if not finished:
        raise SemanticRequestError("OpenAI-compatible stream ended before completion", retryable=True)
    return {"choices": [{"message": {"content": "".join(content)}}]}


def build_openai_chat_request(
    *,
    api_key: str,
    base_url: str,
    model: str,
    timeout: int,
    thinking: str = "disabled",
    temperature: float = 0.0,
    max_tokens: int = 32768,
    system_prompt: str | None = None,
    stream: bool = False,
) -> Callable[[str], str]:
    """Build the explicit OpenAI-compatible transport used by product callers."""

    prompt_system = system_prompt or SYSTEM_PROMPT

    def request(prompt: str) -> str:
        payload: dict[str, Any] = {
            "model": model,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "messages": [
                {
                    "role": "system",
                    "content": prompt_system,
                },
                {"role": "user", "content": prompt},
            ],
        }
        if stream:
            payload["stream"] = True
        if thinking in REASONING_EFFORT_VALUES:
            # OpenAI-style reasoning dial.  DeepSeek exposes ``low``/``high``/
            # ``max`` through ``reasoning_effort``; its default level is already
            # ``high`` but sending the level keeps the choice explicit and part
            # of the recorded request identity.
            payload["reasoning_effort"] = thinking
        elif thinking != "omit":
            payload["thinking"] = {"type": thinking}
        endpoint = f"{base_url.rstrip('/')}/chat/completions"
        http_request = urllib.request.Request(
            endpoint,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            hostname = urllib.parse.urlparse(endpoint).hostname or ""
            if hostname in {"127.0.0.1", "localhost", "::1", "0.0.0.0"}:
                opener = urllib.request.build_opener(
                    urllib.request.ProxyHandler({})
                )
                with opener.open(http_request, timeout=timeout) as response:
                    response_payload = _read_chat_payload(response, stream=stream)
            else:
                with urllib.request.urlopen(http_request, timeout=timeout) as response:
                    response_payload = _read_chat_payload(response, stream=stream)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:1200]
            raise SemanticRequestError(
                f"OpenAI-compatible HTTP {exc.code}: {detail}",
                retryable=exc.code in (408, 409, 425, 429) or 500 <= exc.code < 600,
                status_code=exc.code,
            ) from exc
        except (OSError, http.client.HTTPException, json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise SemanticRequestError(f"OpenAI-compatible request failed: {exc}", retryable=True) from exc
        try:
            value = response_payload["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise SemanticRequestError("OpenAI-compatible response has no message content", retryable=False) from exc
        if not isinstance(value, str):
            raise SemanticRequestError("OpenAI-compatible message content is not text", retryable=False)
        if not value.strip():
            raise SemanticOutputError("OpenAI-compatible endpoint returned empty content")
        return value
    return request




def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Batch translate semantic Markdown with protected structure.")
    parser.add_argument("command", choices=("prepare", "run")); parser.add_argument("units"); parser.add_argument("-o", "--output", required=True)
    parser.add_argument("--target-language", default="简体中文"); parser.add_argument("--glossary")
    parser.add_argument(
        "--source-language",
        default="auto",
        help="source language tag (en/ja/zh/auto) used to select the prompt contract",
    )
    parser.add_argument("--config"); parser.add_argument("--translation-profile")
    parser.add_argument("--model", default=None); parser.add_argument("--cache-dir", default=".translation-cache")
    parser.add_argument("--api-key-env", default=None); parser.add_argument("--api-base", default=None)
    parser.add_argument("--provider", default=None); parser.add_argument("--prompt-profile", default=None)
    parser.add_argument("--thinking", choices=THINKING_VALUES, default=None)
    parser.add_argument("--temperature", type=float, default=0.0)
    parser.add_argument("--env-file", default=str(dotenv_path()))
    parser.add_argument("--max-chars", type=int, default=9000); parser.add_argument("--concurrency", type=int, default=None); parser.add_argument("--retries", type=int, default=3)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv); profile: ModelProfile | None = None
    load_env_file(Path(args.env_file).expanduser())
    if args.config:
        profile = load_pipeline_profiles(args.config).for_stage("translation", args.translation_profile)
    model = args.model or (profile.model if profile else "deepseek-v4-flash")
    base_url = args.api_base or (profile.base_url if profile else "https://api.deepseek.com")
    provider = args.provider or (profile.provider if profile else "deepseek")
    prompt_profile = args.prompt_profile or (profile.name if profile else RUNNER_VERSION)
    thinking = args.thinking or (profile.thinking if profile else "disabled")
    credential_env = args.api_key_env or (profile.credential_env if profile else "DEEPSEEK_API_KEY")
    concurrency = args.concurrency or (profile.concurrency if profile else 16)
    max_chars = args.max_chars
    source_language = normalize_source_language(
        getattr(args, "source_language", None)
        or (getattr(profile, "source_language", None) if profile is not None else None)
    )
    request = None
    local_request = None
    if profile is not None and profile.local is not None:
        from translation_agent.runtime.local_llm_server import LocalSemanticRequest

        identity = profile.identity(target_language=args.target_language, prompt_version=RUNNER_VERSION)
        base_url, model, concurrency = identity.base_url, identity.model, 1
        max_chars = min(max_chars, profile.local.max_input_chars)
        args.temperature = profile.local.temperature  # sampling is fixed by the profile
        if args.command == "run":
            # The server starts on the first uncached batch and is unloaded below.
            request = local_request = LocalSemanticRequest(
                profile,
                system_prompt=system_prompt_for_language(source_language),
            )
    elif args.command == "run":
        api_key = os.getenv(credential_env, "")
        if not api_key:
            raise SystemExit(f"missing credential environment variable: {credential_env}")
        request = build_openai_chat_request(
            api_key=api_key,
            base_url=base_url,
            model=model,
            timeout=profile.timeout if profile else 120,
            thinking=thinking,
            temperature=args.temperature,
            system_prompt=system_prompt_for_language(source_language),
        )
    try:
        result = _run_units(args, request, model=model, provider=provider, base_url=base_url,
                            prompt_profile=prompt_profile, thinking=thinking,
                            max_chars=max_chars, concurrency=concurrency,
                            source_language=source_language)
    finally:
        if local_request is not None:
            local_request.close()
    print(json.dumps(result, ensure_ascii=False, indent=2)); return 0


def _run_units(args: argparse.Namespace, request: Callable[[str], str] | None, *, model: str, provider: str,
               base_url: str, prompt_profile: str, thinking: str, max_chars: int, concurrency: int,
               source_language: str = "en") -> dict[str, Any]:
    return translate_units(
        Path(args.units).expanduser(),
        Path(args.output).expanduser(),
        target_language=args.target_language,
        glossary=load_glossary(Path(args.glossary).expanduser() if args.glossary else None),
        model=model,
        provider=provider,
        base_url=base_url,
        prompt_profile=prompt_profile,
        thinking=thinking,
        temperature=args.temperature,
        cache_dir=Path(args.cache_dir).expanduser(),
        request=request,
        max_chars=max_chars,
        concurrency=concurrency,
        retries=args.retries,
        source_language=source_language,
        progress=(lambda done, total, cached: print(f"[semantic-translate] {done}/{total} batches ({'cache' if cached else 'model'})", file=sys.stderr, flush=True)) if args.command == "run" else None,
    )


if __name__ == "__main__":
    raise SystemExit(main())
