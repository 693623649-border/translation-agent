from __future__ import annotations

import os
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

CLOUD_MIRROR_DB_NAME = "cloud_mirror.sqlite3"
_CARD_LINE = re.compile(r"^\[([^\]\n]+)\][ \t]*(.*)$", re.MULTILINE)
_CARD_FIELDS = {"类型", "书名", "来源", "全文 Artifact", "章节目录", "章节", "chunk_id", "开篇导读"}


def resolve_multi_cache_dir(root: Path | str | None = None) -> Path:
    override = os.getenv("RAG_FAST_CACHE_DIR", "").strip()
    if override: return Path(override).expanduser().resolve()
    base = Path(root).expanduser().resolve() if root is not None else Path("outputs").resolve()
    if base.is_file(): base = base.parent
    return base / ".rag_fast_cache"


def _parse_memory_card(mem: dict[str, Any]) -> tuple[str, str, str, str, str, float, float]:
    content = str(mem.get("content") or "")
    title = str(mem.get("title") or "")
    fields = dict(_CARD_LINE.findall(content))
    book = fields.get("书名") or title.partition("》")[0].removeprefix("《")
    prose = _CARD_LINE.sub(lambda m: "" if m[1] in _CARD_FIELDS else m[0], content).strip()
    mid = str(mem.get("id") or title)
    sid = fields.get("全文 Artifact", "")
    sec_title = fields.get("章节") or title
    score = float(mem.get("score") or 0.0)
    updated_raw = str(mem.get("updated_at") or mem.get("created_at") or "")
    updated_at = time.time()
    if updated_raw:
        try:
            from datetime import datetime
            updated_at = datetime.fromisoformat(updated_raw.replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
    return mid, book, sec_title, prose, sid, score, updated_at


class CloudMirrorCache:
    def __init__(self, cache_dir: Path | None = None) -> None:
        base = cache_dir.expanduser().resolve() if cache_dir else resolve_multi_cache_dir()
        self.db_path = base / CLOUD_MIRROR_DB_NAME
        self._lock = threading.Lock()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS cards (
                id TEXT PRIMARY KEY, book TEXT NOT NULL, title TEXT NOT NULL,
                prose TEXT NOT NULL, source_ids TEXT NOT NULL, score REAL NOT NULL, updated_at REAL NOT NULL
            );
            CREATE VIRTUAL TABLE IF NOT EXISTS cards_fts USING fts5(id UNINDEXED, book, title, prose, tokenize='trigram');
            CREATE TABLE IF NOT EXISTS query_cache (
                qkey TEXT PRIMARY KEY, payload TEXT NOT NULL, cached_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS mirror_meta (
                key TEXT PRIMARY KEY, value TEXT NOT NULL
            );
        """)
        return conn


    def upsert_cards(self, memories: list[dict[str, Any]], *, meta_updates: dict[str, str] | None = None) -> int:
        if not memories and not meta_updates:
            return 0
        with self._lock:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                changed = False
                for mem in memories:
                    mid, book, sec_title, prose, sid, score, updated_at = _parse_memory_card(mem)
                    raw_title = str(mem.get("title") or sec_title)
                    current = conn.execute("SELECT book, title, prose, source_ids, score FROM cards WHERE id = ?", (mid,)).fetchone()
                    if current == (book, sec_title, prose, sid, score):
                        stored = conn.execute("SELECT title FROM cards_fts WHERE id = ?", (mid,)).fetchone()
                        if stored == (raw_title,):
                            continue
                    if current:
                        conn.execute("DELETE FROM cards_fts WHERE id = ?", (mid,))
                    changed = True
                    conn.execute(
                        "INSERT OR REPLACE INTO cards VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (mid, book, sec_title, prose, sid, score, updated_at),
                    )
                    conn.execute("INSERT INTO cards_fts VALUES (?, ?, ?, ?)", (mid, book, raw_title, prose))
                if changed:
                    conn.execute("DELETE FROM query_cache")
                    conn.execute("INSERT OR REPLACE INTO mirror_meta VALUES ('cards_updated_ns', ?)", (str(time.time_ns()),))
                if meta_updates:
                    conn.executemany("INSERT OR REPLACE INTO mirror_meta VALUES (?, ?)", list(meta_updates.items()))
                conn.commit()
        return len(memories)
