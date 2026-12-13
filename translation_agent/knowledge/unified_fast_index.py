from __future__ import annotations

import array
import hashlib
import json
import math
import os
import re
import sqlite3
import struct
import threading
import time
import unicodedata
import zlib
try:
    import fcntl
except ImportError:
    fcntl = None
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

import numpy as np

from translation_agent.knowledge import global_knowledge_base as gkb
from translation_agent.knowledge.qa_bundle import CLOUD_MIRROR_DB_NAME, resolve_multi_cache_dir
from translation_agent.knowledge.rag_knowledge_base import RagHit, load_metadata_sidecar, vector_index_path_for

UNIFIED_INDEX_VERSION = 7
UNIFIED_DB_NAME = f"unified_v{UNIFIED_INDEX_VERSION}.sqlite3"
UNIFIED_VEC_NAME = f"unified_vecs_v{UNIFIED_INDEX_VERSION}.f32"
UNIFIED_META_NAME = f"unified_meta_v{UNIFIED_INDEX_VERSION}.npz"
DEFAULT_UNIFIED_DB = Path("work/unified-cloud-kb/unified_knowledge_base.sqlite3")
DEFAULT_UPLOAD_LEDGER = Path("work/unified-cloud-kb/nmem-upload-ledger.json")
DEFAULT_VEC_RAM_LIMIT_MB = 512
EMBED_CIRCUIT_COOLDOWN_S = 300.0

_TOKEN_RE = re.compile(r"[a-z0-9]+|[\u3400-\u9fff\u3040-\u30ff]+")
_CLAUSE_RE = re.compile(r"[a-z0-9_]+|[\u3400-\u9fff]+|[\u3040-\u30ff]+|[\uac00-\ud7af]+")
_CJK_RE = re.compile(r"[\u3400-\u9fff\u3040-\u30ff]{2,}")
_COMPACT_WS_RE = re.compile(r"\s+")
_BOOK_NOISE_RE = re.compile(r"\s*\([^)]*z-lib(?:rary)?\.sk[^)]*\)", re.I)

_STOP_BIGRAMS = frozenset({
    "如何", "怎么", "怎样", "什么", "为什么", "哪些", "哪个", "多少", "是否", "可以",
    "关于", "讨论", "分析", "说明", "介绍", "结合", "以及", "还是", "或者", "如果",
    "因为", "所以", "但是", "然而", "而且", "并且", "一种", "一个", "这个", "那个",
    "他们", "我们", "你们", "自己", "其中", "之间", "之中", "之上", "之下", "方面",
    "问题", "概念", "理论", "相关", "本书", "书中",
})


def resolve_unified_source_db(explicit: Path | str | None = None) -> Path | None:
    if explicit:
        p = Path(explicit).expanduser().resolve()
        return p if p.is_file() else None
    env_p = os.getenv("UNIFIED_KB_DB", "").strip()
    if env_p:
        p = Path(env_p).expanduser().resolve()
        return p if p.is_file() else None
    repo_candidate = gkb.PROJECT_ROOT / DEFAULT_UNIFIED_DB
    if repo_candidate.is_file():
        return repo_candidate.resolve()
    cwd_candidate = DEFAULT_UNIFIED_DB.resolve()
    return cwd_candidate if cwd_candidate.is_file() else None


def resolve_upload_ledger_path() -> Path | None:
    env_p = os.getenv("UNIFIED_KB_LEDGER", "").strip()
    if env_p:
        p = Path(env_p).expanduser().resolve()
        return p if p.is_file() else None
    repo_candidate = gkb.PROJECT_ROOT / DEFAULT_UPLOAD_LEDGER
    if repo_candidate.is_file():
        return repo_candidate.resolve()
    cwd_candidate = DEFAULT_UPLOAD_LEDGER.resolve()
    return cwd_candidate if cwd_candidate.is_file() else None


def _norm_text(text: str, *, casefold: bool = True) -> str:
    base = unicodedata.normalize("NFKC", text or "")
    if casefold:
        base = base.casefold()
    t2s = gkb._T2S
    if t2s is not None and any("\u4e00" <= ch <= "\u9fff" for ch in base):
        return t2s.convert(base)
    return base


def _norm_book_key(name: str) -> str:
    cleaned = _BOOK_NOISE_RE.sub("", name or "")
    return "".join(ch for ch in _norm_text(cleaned) if ch.isalnum())


def _compact_from_norm(norm: str) -> str:
    return _COMPACT_WS_RE.sub("", norm)


def _tokenize_from_norm(norm: str) -> list[str]:
    out: list[str] = []
    for tok in _TOKEN_RE.findall(norm):
        if ord(tok[0]) < 128 or len(tok) == 1:
            out.append(tok)
        else:
            out.extend(tok[i : i + 2] for i in range(len(tok) - 1))
    return out


def _cjk_bigrams_from_norm(norm: str) -> set[str]:
    compact = _compact_from_norm(norm)
    out: set[str] = set()
    for run in _CJK_RE.findall(compact):
        for i in range(len(run) - 1):
            out.add(run[i : i + 2])
    return out


def _tokenize(text: str) -> list[str]:
    return _tokenize_from_norm(_norm_text(text))


def _cjk_bigrams(text: str) -> set[str]:
    return _cjk_bigrams_from_norm(_norm_text(text))


def _index_terms(book_tokens, title, content, doc_id, postings, bigrams):
    header = book_tokens + _tokenize_from_norm(title)
    body = _tokenize_from_norm(content)
    frequencies = Counter(body)
    for token in header:
        frequencies[token] += 3
    for token, count in frequencies.items():
        postings[token].append((doc_id, count))
    for pair in _cjk_bigrams_from_norm(f"{title}\n{content}"):
        bigrams[pair].append(doc_id)
    return max(1, len(body) + len(header))


def _pack_u32(values: Sequence[int]) -> bytes:
    if not values:
        return b""
    return array.array("I", values).tobytes()


def _unpack_u32(blob: bytes | memoryview) -> np.ndarray:
    if not blob:
        return np.empty(0, dtype=np.uint32)
    return np.frombuffer(blob, dtype=np.uint32)


def _pack_postings(pairs: Sequence[tuple[int, int]]) -> bytes:
    if not pairs:
        return b""
    buf = bytearray(len(pairs) * 6)
    pos = 0
    for doc_id, tf in pairs:
        struct.pack_into("<IH", buf, pos, doc_id, min(int(tf), 65535))
        pos += 6
    return bytes(buf)


def _unpack_postings(blob: bytes | memoryview) -> tuple[np.ndarray, np.ndarray]:
    if not blob:
        return np.empty(0, dtype=np.uint32), np.empty(0, dtype=np.uint16)
    dt = np.dtype([("doc_id", "<u4"), ("tf", "<u2")])
    arr = np.frombuffer(blob, dtype=dt)
    return arr["doc_id"], arr["tf"]


def _vec_ram_limit_bytes() -> int:
    raw = os.getenv("RAG_FAST_VEC_RAM_LIMIT_MB", "").strip()
    try:
        mb = int(raw) if raw else DEFAULT_VEC_RAM_LIMIT_MB
    except ValueError:
        mb = DEFAULT_VEC_RAM_LIMIT_MB
    return max(1, mb) * 1024 * 1024


def _load_ledger_source_ids(ledger_path: Path | None) -> dict[str, list[str]]:
    if ledger_path is None or not ledger_path.is_file():
        return {}
    try:
        data = json.loads(ledger_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    artifacts = data.get("artifacts") if isinstance(data, dict) else None
    if not isinstance(artifacts, dict):
        return {}
    by_ws: dict[str, list[tuple[int, str]]] = defaultdict(list)
    for info in artifacts.values():
        if not isinstance(info, dict):
            continue
        ws = str(info.get("workspace") or "").strip()
        sid = str(info.get("source_id") or "").strip()
        vol = int(info.get("vol_index") or 1)
        if ws and sid:
            by_ws[ws].append((vol, sid))
    return {ws: [sid for _, sid in sorted(items)] for ws, items in by_ws.items()}


def _discover_extra_outputs(outputs_root: Path | None, covered_norm_books: set[str]) -> list[tuple[str, Path, int, int]]:
    if outputs_root is None or not outputs_root.is_dir():
        return []
    found: list[tuple[str, Path, int, int]] = []
    for entry in sorted(outputs_root.iterdir(), key=lambda p: p.name):
        if entry.name.startswith(".") or entry.name == "archive" or not entry.is_dir():
            continue
        if ".before-" in entry.name or entry.name.endswith("-local") or entry.name.endswith(".bak"):
            continue
        if _norm_book_key(entry.name) in covered_norm_books:
            continue
        kb = entry / "knowledge_base.jsonl"
        if kb.is_file():
            st = kb.stat()
            vec = vector_index_path_for(kb)
            v_sig = vec.stat().st_mtime_ns if vec.is_file() else 0
            found.append((entry.name, kb.resolve(), st.st_mtime_ns ^ v_sig, st.st_size))
    return found


@dataclass(frozen=True)
class UnifiedSearchResult:
    doc_id: int
    hit: RagHit
    kind: str
    book_id: int
    source_id: str
    sha256: str


class UnifiedFastIndex:
    _circuit_lock = threading.Lock()
    _circuit_until: dict[str, float] = {}

    def __init__(
        self,
        *,
        cache_dir: Path,
        unified_db: Path | None = None,
        mirror_db: Path | None = None,
        outputs_root: Path | None = None,
        ledger_path: Path | None = None,
        prefer_ram_vecs: bool = True,
    ) -> None:
        self.cache_dir = cache_dir.expanduser().resolve()
        self.unified_db = unified_db.expanduser().resolve() if unified_db else None
        self.mirror_db = (mirror_db.expanduser().resolve() if mirror_db else (self.cache_dir / CLOUD_MIRROR_DB_NAME))
        self.outputs_root = outputs_root.expanduser().resolve() if outputs_root else None
        self.ledger_path = ledger_path.expanduser().resolve() if ledger_path else resolve_upload_ledger_path()
        self.prefer_ram_vecs = prefer_ram_vecs
        self.db_path = self.cache_dir / UNIFIED_DB_NAME
        self.vec_path = self.cache_dir / UNIFIED_VEC_NAME
        self.meta_path = self.cache_dir / UNIFIED_META_NAME
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self._book_id_arr = np.empty(0, dtype=np.int32)
        self._doc_len_arr = np.empty(0, dtype=np.float32)
        self._app_weight_arr = np.ones(0, dtype=np.float32)
        self._has_vec_arr = np.empty(0, dtype=np.bool_)
        self._kind_arr = np.empty(0, dtype=np.uint8)
        self._book_names: list[str] = []
        self._book_norm_names: list[str] = []
        self._book_chunk_counts: list[int] = []
        self._book_card_counts: list[int] = []
        self._book_source_ids: list[str] = []
        self._vecs: np.ndarray | None = None
        self._vec_is_memmap = False
        self._vec_dim = 0
        self._avg_dl = 1.0
        self._total_docs = 0
        self._postings_cache: dict[str, tuple[np.ndarray, np.ndarray]] = {}
        self._bigrams_cache: dict[str, np.ndarray] = {}
        self._source_fp = ""

    @classmethod
    def open_or_build(
        cls,
        *,
        cache_dir: Path | str | None = None,
        unified_db: Path | str | None = None,
        mirror_db: Path | str | None = None,
        outputs_root: Path | str | None = None,
        ledger_path: Path | str | None = None,
        prefer_ram_vecs: bool = True,
        force_rebuild: bool = False,
    ) -> "UnifiedFastIndex":
        cdir = Path(cache_dir).expanduser().resolve() if cache_dir is not None else resolve_multi_cache_dir()
        udb = Path(unified_db).expanduser().resolve() if unified_db is not None else resolve_unified_source_db()
        mdb = Path(mirror_db).expanduser().resolve() if mirror_db is not None else (cdir / CLOUD_MIRROR_DB_NAME)
        oroot = Path(outputs_root).expanduser().resolve() if outputs_root is not None else None
        lpath = Path(ledger_path).expanduser().resolve() if ledger_path is not None else resolve_upload_ledger_path()
        inst = cls(
            cache_dir=cdir,
            unified_db=udb,
            mirror_db=mdb,
            outputs_root=oroot,
            ledger_path=lpath,
            prefer_ram_vecs=prefer_ram_vecs,
        )
        inst.ensure_current(force=force_rebuild)
        return inst

    def _compute_source_fp(self, *, include_mirror: bool = True) -> str:
        parts: dict[str, Any] = {"v": UNIFIED_INDEX_VERSION}
        if self.unified_db and self.unified_db.is_file():
            st = self.unified_db.stat()
            parts["udb"] = [str(self.unified_db), st.st_mtime_ns, st.st_size]
        if include_mirror and self.mirror_db and self.mirror_db.is_file():
            st = self.mirror_db.stat()
            parts["mdb"] = [st.st_mtime_ns, st.st_size]
            try:
                with sqlite3.connect(f"{self.mirror_db.as_uri()}?mode=ro", uri=True, timeout=5.0) as mc:
                    tbls = {r[0] for r in mc.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                    if "cards" in tbls:
                        parts["mdb_cards"] = mc.execute("SELECT count(*), max(updated_at) FROM cards").fetchone()
                    if "mirror_meta" in tbls:
                        parts["mdb_meta"] = sorted(mc.execute("SELECT key, value FROM mirror_meta").fetchall())
            except sqlite3.Error:
                pass
        if self.ledger_path and self.ledger_path.is_file():
            st = self.ledger_path.stat()
            parts["ledger"] = [st.st_mtime_ns, st.st_size]
        if self.outputs_root and self.outputs_root.is_dir() and not (self.unified_db and self.unified_db.is_file()):
            extras = []
            for entry in sorted(self.outputs_root.iterdir(), key=lambda p: p.name):
                if entry.name.startswith(".") or entry.name == "archive" or not entry.is_dir():
                    continue
                kb = entry / "knowledge_base.jsonl"
                if kb.is_file():
                    kst = kb.stat()
                    extras.append([entry.name, kst.st_mtime_ns, kst.st_size])
            parts["outputs"] = extras
        return hashlib.sha256(json.dumps(parts, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:32]

    def _get_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(f"{self.db_path.as_uri()}?mode=ro", uri=True, timeout=30.0, check_same_thread=False)
            self._conn = conn
        return self._conn

    def _close_memmap(self) -> None:
        if self._vec_is_memmap and self._vecs is not None:
            mm = getattr(self._vecs, "_mmap", None)
            self._vecs, self._vec_is_memmap = None, False
            if mm is not None:
                try:
                    mm.close()
                except OSError:
                    pass

    def close(self) -> None:
        with self._lock:
            self._close_memmap()
            self._vecs = None
            if self._conn is not None:
                try:
                    self._conn.close()
                except sqlite3.Error:
                    pass
                self._conn = None
            self._postings_cache.clear()
            self._bigrams_cache.clear()
            self._source_fp = ""

    def _load_vectors(self, n_docs: int, dim: int) -> None:
        self._close_memmap()
        needed = n_docs * dim * 4
        if n_docs == 0 or dim <= 0 or not self.vec_path.is_file() or self.vec_path.stat().st_size < needed:
            self._vecs, self._vec_is_memmap = None, False
            return
        if self.prefer_ram_vecs and needed <= _vec_ram_limit_bytes():
            self._vecs = np.ascontiguousarray(np.fromfile(self.vec_path, dtype=np.float32, count=n_docs * dim).reshape(n_docs, dim))
            self._vec_is_memmap = False
        else:
            self._vecs = np.memmap(self.vec_path, dtype=np.float32, mode="r", shape=(n_docs, dim))
            self._vec_is_memmap = True

    def _load_runtime(self) -> bool:
        if not self.db_path.is_file() or not self.meta_path.is_file():
            return False
        conn = self._get_conn()
        if conn.execute("PRAGMA user_version").fetchone()[0] != UNIFIED_INDEX_VERSION:
            return False
        with np.load(self.meta_path, allow_pickle=False) as z:
            self._book_id_arr = z["book_id_arr"]
            self._doc_len_arr = z["doc_len_arr"]
            self._app_weight_arr = z["app_weight_arr"]
            self._has_vec_arr = z["has_vec_arr"]
            self._kind_arr = z["kind_arr"]
        base_count = len(self._book_id_arr)
        meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
        self._total_docs = int(meta["total_docs"])
        if base_count > self._total_docs:
            return False
        if base_count < self._total_docs:
            added = conn.execute("SELECT book_id, doc_len, app_weight FROM docs WHERE doc_id>=? AND kind='card' "
                                 "ORDER BY doc_id", (base_count,)).fetchall()
            if len(added) != self._total_docs - base_count:
                return False
            bids, lengths, weights = zip(*added)
            self._book_id_arr = np.concatenate((self._book_id_arr, np.asarray(bids, dtype=np.int32)))
            self._doc_len_arr = np.concatenate((self._doc_len_arr, np.asarray(lengths, dtype=np.float32)))
            self._app_weight_arr = np.concatenate((self._app_weight_arr, np.asarray(weights, dtype=np.float32)))
            self._has_vec_arr = np.concatenate((self._has_vec_arr, np.zeros(len(added), dtype=np.bool_)))
            self._kind_arr = np.concatenate((self._kind_arr, np.ones(len(added), dtype=np.uint8)))
        self._vec_dim = int(meta.get("vec_dim") or 0)
        self._avg_dl = float(meta.get("avg_dl") or 1.0)
        self._source_fp = str(meta.get("source_fp") or "")
        books = conn.execute(
            "SELECT book_id, name, norm_name, chunk_count, card_count, source_ids FROM books ORDER BY book_id"
        ).fetchall()
        nb = len(books)
        self._book_names = [""] * nb
        self._book_norm_names = [""] * nb
        self._book_chunk_counts = [0] * nb
        self._book_card_counts = [0] * nb
        self._book_source_ids = [""] * nb
        for bid, bname, bnorm, nch, ncd, sids in books:
            self._book_names[bid] = bname
            self._book_norm_names[bid] = bnorm
            self._book_chunk_counts[bid] = int(nch)
            self._book_card_counts[bid] = int(ncd)
            self._book_source_ids[bid] = sids
        self._postings_cache.clear()
        self._bigrams_cache.clear()
        self._load_vectors(base_count, self._vec_dim)
        return True

    def _try_load_if_matching(self, fp: str) -> dict[str, Any] | None:
        if self.db_path.is_file() and self.meta_path.is_file():
            try:
                conn = self._get_conn()
                if conn.execute("PRAGMA user_version").fetchone()[0] == UNIFIED_INDEX_VERSION:
                    row = conn.execute("SELECT value FROM meta WHERE key='source_fp'").fetchone()
                    if row and row[0] == fp and self._load_runtime():
                        return self.stats()
            except (sqlite3.Error, OSError, ValueError):
                pass
        return None

    def ensure_current(self, *, force: bool = False) -> dict[str, Any]:
        with self._lock:
            fp = self._compute_source_fp()
            if not force and self._source_fp == fp and self._total_docs > 0:
                return self.stats()
            if not force:
                loaded = self._try_load_if_matching(fp)
                if loaded is not None:
                    return loaded
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            lock_path = self.cache_dir / f".unified_v{UNIFIED_INDEX_VERSION}.build.lock"
            with open(lock_path, "a+", encoding="utf-8") as lf:
                if fcntl is not None:
                    fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
                try:
                    if not force:
                        self.close()
                        fp = self._compute_source_fp()
                        loaded = self._try_load_if_matching(fp)
                        if loaded is not None:
                            return loaded
                        self.close()
                        if self._append_new_cards(fp) and self._load_runtime():
                            return self.stats()
                    self._build(fp)
                    self._load_runtime()
                    return self.stats()
                finally:
                    if fcntl is not None:
                        fcntl.flock(lf.fileno(), fcntl.LOCK_UN)

    def stats(self) -> dict[str, Any]:
        return {
            "version": UNIFIED_INDEX_VERSION,
            "books": len(self._book_names),
            "total_docs": self._total_docs,
            "chunks": int((self._kind_arr == 0).sum()) if len(self._kind_arr) else 0,
            "cards": int((self._kind_arr == 1).sum()) if len(self._kind_arr) else 0,
            "vectors": int(self._has_vec_arr.sum()) if len(self._has_vec_arr) else 0,
            "vec_dim": self._vec_dim,
            "vec_in_ram": bool(self._vecs is not None and not self._vec_is_memmap),
            "source_fp": self._source_fp,
        }

    def _build(self, source_fp: str) -> None:
        self.close()
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        tag = f"{os.getpid()}.{threading.get_ident()}"
        tmp_db = self.cache_dir / f".{UNIFIED_DB_NAME}.{tag}.tmp"
        tmp_vec = self.cache_dir / f".{UNIFIED_VEC_NAME}.{tag}.tmp"
        tmp_meta = self.cache_dir / f".{UNIFIED_META_NAME}.{tag}.tmp"
        for p in (tmp_db, tmp_vec, tmp_meta):
            if p.exists():
                p.unlink()
        try:
            self._build_impl(source_fp, tmp_db, tmp_vec, tmp_meta)
        finally:
            for p in (tmp_db, tmp_vec, tmp_meta, Path(f"{tmp_db}-wal"), Path(f"{tmp_db}-shm")):
                if p.exists():
                    try:
                        p.unlink()
                    except OSError:
                        pass

    def _append_new_cards(self, source_fp: str) -> bool:
        if not self.db_path.is_file() or not self.meta_path.is_file() or not self.mirror_db.is_file():
            return False
        try:
            with closing(sqlite3.connect(self.db_path, timeout=15)) as db, db:
                if db.execute("PRAGMA user_version").fetchone()[0] != UNIFIED_INDEX_VERSION:
                    return False
                meta = dict(db.execute("SELECT key, value FROM meta"))
                if meta.get("base_fp") != self._compute_source_fp(include_mirror=False):
                    return False
                with closing(sqlite3.connect(f"{self.mirror_db.as_uri()}?mode=ro", uri=True)) as mirror:
                    pending = {mid: (book or title, title, prose.strip(), sid)
                               for mid, book, title, prose, sid in mirror.execute(
                                   "SELECT id, book, title, prose, source_ids FROM cards ORDER BY book, id")
                               if prose.strip()}
                if not pending:
                    return False
                for mid, book, title, blob, sid in db.execute(
                        "SELECT chunk_id, book, title, payload_zlib, source_id FROM docs WHERE doc_id>=?",
                        (int(meta["first_card"]),)):
                    value = pending.pop(mid, None)
                    if not value or (value[1], value[2], value[3]) != (title, zlib.decompress(blob).decode(), sid):
                        return False
                    if book != value[0] and _norm_book_key(book) != _norm_book_key(value[0]):
                        return False
                existing = {row[0] for row in db.execute("SELECT norm_name FROM books")}
                if any(_norm_book_key(value[0]) in existing for value in pending.values()):
                    return False
                postings, bigrams = defaultdict(list), defaultdict(list)
                books, docs = {}, []
                doc_id = int(meta["total_docs"])
                ledger = _load_ledger_source_ids(self.ledger_path)
                for mid, (name, title, prose, sid) in pending.items():
                    norm = _norm_book_key(name) or name.casefold()
                    if norm not in books:
                        display = _BOOK_NOISE_RE.sub("", name).strip() or name
                        books[norm] = (len(existing) + len(books), display, _tokenize(display), set(ledger.get(name, [])))
                    bid, display, tokens, sources = books[norm]
                    sources.update(part.strip() for part in sid.split(",") if part.strip())
                    length = _index_terms(tokens, _norm_text(title), _norm_text(prose), doc_id, postings, bigrams)
                    overview = mid.startswith("kb-book-")
                    docs.append((doc_id, bid, "card", display, "card-overview" if overview else "card-section",
                                 0 if overview else 99999, title, mid, "", sid or ",".join(sorted(sources)), length,
                                 .92 if overview else .96, 0, zlib.compress(prose.encode(), level=1)))
                    doc_id += 1
                if self._compute_source_fp() != source_fp:
                    return False
                counts = Counter(row[1] for row in docs)
                db.executemany("INSERT INTO books VALUES (?, ?, ?, 0, ?, ?)",
                               [(bid, name, norm, counts[bid], ",".join(sorted(sids)))
                                for norm, (bid, name, _, sids) in books.items()])
                db.executemany("INSERT INTO docs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", docs)
                db.executemany("INSERT INTO postings VALUES (?, ?) ON CONFLICT(token) DO UPDATE "
                               "SET data=CAST(postings.data || excluded.data AS BLOB)",
                               ((token, _pack_postings(values)) for token, values in postings.items()))
                db.executemany("INSERT INTO bigrams VALUES (?, ?) ON CONFLICT(bg) DO UPDATE "
                               "SET data=CAST(bigrams.data || excluded.data AS BLOB)",
                               ((pair, _pack_u32(values)) for pair, values in bigrams.items()))
                length_sum = int(meta["length_sum"]) + sum(row[10] for row in docs)
                db.executemany("UPDATE meta SET value=? WHERE key=?", [
                    (source_fp, "source_fp"), (str(doc_id), "total_docs"), (f"{length_sum/doc_id:.6f}", "avg_dl"),
                    (str(length_sum), "length_sum"),
                    (str(len(existing) + len(books)), "book_count")])
                return True
        except (sqlite3.Error, OSError, zlib.error):
            return False

    def _build_impl(self, source_fp: str, tmp_db: Path, tmp_vec: Path, tmp_meta: Path) -> None:

        ledger_sids = _load_ledger_source_ids(self.ledger_path)
        book_index: dict[str, int] = {}
        book_names: list[str] = []
        book_norms: list[str] = []
        book_sids: list[set[str]] = []
        book_chunks: list[int] = []
        book_cards: list[int] = []

        def ensure_book(raw_name: str, sid_hint: str = "") -> int:
            norm = _norm_book_key(raw_name) or raw_name.casefold()
            if norm not in book_index:
                bid = len(book_names)
                book_index[norm] = bid
                display = _BOOK_NOISE_RE.sub("", raw_name or "").strip() or raw_name
                book_names.append(display)
                book_norms.append(norm)
                sids = set(ledger_sids.get(raw_name, []))
                if sid_hint:
                    sids.update(s.strip() for s in sid_hint.split(",") if s.strip())
                book_sids.append(sids)
                book_chunks.append(0)
                book_cards.append(0)
                return bid
            bid = book_index[norm]
            if sid_hint:
                book_sids[bid].update(s.strip() for s in sid_hint.split(",") if s.strip())
            return bid

        postings_acc: dict[str, list[tuple[int, int]]] = defaultdict(list)
        bigrams_acc: dict[str, list[int]] = defaultdict(list)
        doc_rows: list[tuple[int, int, str, str, str, int, str, str, str, str, int, float, int, bytes]] = []
        book_id_list: list[int] = []
        doc_len_list: list[float] = []
        app_w_list: list[float] = []
        has_vec_list: list[bool] = []
        kind_list: list[int] = []
        vecs_list: list[tuple[int, np.ndarray]] = []
        vec_dim = 0
        seen_chunk_hashes: set[str] = set()
        doc_id = 0
        book_hdr_tok_cache: dict[int, list[str]] = {}

        def add_doc(
            *,
            book_name: str,
            kind: str,
            chapter_id: str,
            chapter_order: int,
            title: str,
            chunk_id: str,
            sha256: str,
            source_id: str,
            content: str,
            app_weight: float,
            vec: np.ndarray | None,
            norm_title: str | None = None,
            norm_content: str | None = None,
        ) -> None:
            nonlocal doc_id, vec_dim
            bid = ensure_book(book_name, source_id)
            if kind == "chunk":
                book_chunks[bid] += 1
            else:
                book_cards[bid] += 1
            if bid not in book_hdr_tok_cache:
                book_hdr_tok_cache[bid] = _tokenize(book_names[bid])
            ntitle = norm_title.casefold() if norm_title is not None else _norm_text(title)
            ncontent = norm_content.casefold() if norm_content is not None else _norm_text(content)
            dlen = _index_terms(book_hdr_tok_cache[bid], ntitle, ncontent, doc_id, postings_acc, bigrams_acc)
            has_v = False
            if vec is not None and len(vec) > 0:
                if vec_dim == 0:
                    vec_dim = int(vec.shape[0])
                if int(vec.shape[0]) == vec_dim:
                    vecs_list.append((doc_id, vec))
                    has_v = True
            blob = zlib.compress(content.encode("utf-8"), level=1)
            eff_sid = source_id or ",".join(sorted(book_sids[bid]))
            doc_rows.append((
                doc_id, bid, kind, book_names[bid], chapter_id, int(chapter_order), title,
                chunk_id, sha256, eff_sid, dlen, float(app_weight), int(has_v), blob,
            ))
            book_id_list.append(bid)
            doc_len_list.append(float(dlen))
            app_w_list.append(float(app_weight))
            has_vec_list.append(has_v)
            kind_list.append(0 if kind == "chunk" else 1)
            doc_id += 1

        if self.unified_db and self.unified_db.is_file():
            with sqlite3.connect(f"{self.unified_db.as_uri()}?mode=ro", uri=True, timeout=30.0) as uconn:
                dim_row = uconn.execute("SELECT value FROM meta WHERE key='vector_dimensions'").fetchone()
                if dim_row and str(dim_row[0]).isdigit():
                    vec_dim = int(dim_row[0])
                norm_mode_row = uconn.execute("SELECT value FROM meta WHERE key='search_normalization'").fetchone()
                has_pre_norm = bool(norm_mode_row and "t2s" in str(norm_mode_row[0]))
                if has_pre_norm:
                    q = (
                        "SELECT c.id, c.workspace, c.chapter_id, c.chapter_order, c.title, c.content, "
                        "c.content_sha256, c.apparatus_weight, v.vector, f.title, f.content "
                        "FROM chunks c LEFT JOIN chunk_vectors v ON v.content_sha256 = c.content_sha256 "
                        "LEFT JOIN reader_fts f ON f.rowid = c.seq "
                        "WHERE c.kind IN ('knowledge_base', 'chapter_fallback') "
                        "ORDER BY c.workspace, c.chapter_order, c.seq"
                    )
                else:
                    q = (
                        "SELECT c.id, c.workspace, c.chapter_id, c.chapter_order, c.title, c.content, "
                        "c.content_sha256, c.apparatus_weight, v.vector, NULL, NULL "
                        "FROM chunks c LEFT JOIN chunk_vectors v ON v.content_sha256 = c.content_sha256 "
                        "WHERE c.kind IN ('knowledge_base', 'chapter_fallback') "
                        "ORDER BY c.workspace, c.chapter_order, c.seq"
                    )
                for cid, ws, ch_id, ch_ord, title, content, sha, app_w, vblob, ftitle, fcontent in uconn.execute(q):
                    seen_chunk_hashes.add(str(sha))
                    v_arr = None
                    if vblob is not None and (vec_dim == 0 or len(vblob) == vec_dim * 4):
                        v_arr = np.frombuffer(vblob, dtype="<f4").copy()
                        nrm = float(np.linalg.norm(v_arr))
                        if nrm > 0.0:
                            v_arr /= nrm
                    sids = ",".join(ledger_sids.get(ws, []))
                    add_doc(
                        book_name=str(ws),
                        kind="chunk",
                        chapter_id=str(ch_id or ""),
                        chapter_order=int(ch_ord or 0),
                        title=str(title or ""),
                        chunk_id=str(cid),
                        sha256=str(sha or ""),
                        source_id=sids,
                        content=str(content or ""),
                        app_weight=float(app_w if app_w is not None else 1.0),
                        vec=v_arr,
                        norm_title=str(ftitle) if ftitle is not None else None,
                        norm_content=str(fcontent) if fcontent is not None else None,
                    )

        extra_sources = (
            []
            if (self.unified_db and self.unified_db.is_file())
            else _discover_extra_outputs(self.outputs_root, set(book_index))
        )
        for ws_name, kb_path, _, _ in extra_sources:
            sidecar = load_metadata_sidecar(kb_path)
            app_path = kb_path.parent / "knowledge_base.apparatus.json"
            app_weights: dict[str, float] = {}
            if app_path.is_file():
                try:
                    adata = json.loads(app_path.read_text(encoding="utf-8"))
                    for cid_k, info in (adata.get("annotations") or {}).items():
                        if isinstance(info, dict) and info.get("is_apparatus"):
                            w = info.get("default_weight")
                            if isinstance(w, (int, float)) and 0 <= w <= 1:
                                app_weights[str(cid_k)] = float(w)
                except (OSError, ValueError):
                    pass
            local_vecs: dict[str, np.ndarray] = {}
            vpath = vector_index_path_for(kb_path)
            if vpath.is_file():
                for line in vpath.read_text(encoding="utf-8").splitlines():
                    if not line.strip():
                        continue
                    item = json.loads(line)
                    vr = item.get("embedding") if "embedding" in item else item.get("vector")
                    if vr is None or "id" not in item:
                        continue
                    arr = np.asarray(vr, dtype=np.float32)
                    if vec_dim > 0 and arr.shape[0] != vec_dim:
                        continue
                    nrm = float(np.linalg.norm(arr))
                    if nrm > 0.0:
                        arr /= nrm
                    local_vecs[str(item["id"])] = arr
            for raw in kb_path.read_text(encoding="utf-8").splitlines():
                if not raw.strip():
                    continue
                row = json.loads(raw)
                cid = str(row["id"])
                content = str(row.get("content") or "")
                sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
                if sha in seen_chunk_hashes:
                    continue
                meta = sidecar.get(cid, {})
                btitle = str(meta.get("book_title") or ws_name)
                add_doc(
                    book_name=btitle,
                    kind="chunk",
                    chapter_id=str(row.get("chapter_id") or ""),
                    chapter_order=int(row.get("chapter_order") or 0),
                    title=str(row.get("title") or ""),
                    chunk_id=cid,
                    sha256=sha,
                    source_id="",
                    content=content,
                    app_weight=float(app_weights.get(cid, 1.0)),
                    vec=local_vecs.get(cid),
                )

        first_card = doc_id
        if self.mirror_db and self.mirror_db.is_file():
            try:
                with sqlite3.connect(f"{self.mirror_db.as_uri()}?mode=ro", uri=True, timeout=15.0) as mconn:
                    has_cards = mconn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='cards'").fetchone()
                    if has_cards:
                        for mid, book, title, prose, sid, _score in mconn.execute(
                            "SELECT id, book, title, prose, source_ids, score FROM cards ORDER BY book, id"
                        ):
                            prose_s = str(prose or "").strip()
                            if not prose_s:
                                continue
                            is_overview = str(mid).startswith("kb-book-")
                            add_doc(
                                book_name=str(book or title),
                                kind="card",
                                chapter_id="card-overview" if is_overview else "card-section",
                                chapter_order=0 if is_overview else 99999,
                                title=str(title or ""),
                                chunk_id=str(mid),
                                sha256="",
                                source_id=str(sid or ""),
                                content=prose_s,
                                app_weight=0.92 if is_overview else 0.96,
                                vec=None,
                            )
            except sqlite3.Error:
                pass

        conn = sqlite3.connect(str(tmp_db), timeout=30.0)
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("PRAGMA synchronous=OFF")
        conn.executescript(
            "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
            "CREATE TABLE books (book_id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, norm_name TEXT NOT NULL,"
            " chunk_count INTEGER NOT NULL, card_count INTEGER NOT NULL, source_ids TEXT NOT NULL);"
            "CREATE TABLE docs (doc_id INTEGER PRIMARY KEY, book_id INTEGER NOT NULL, kind TEXT NOT NULL,"
            " book TEXT NOT NULL, chapter_id TEXT NOT NULL, chapter_order INTEGER NOT NULL, title TEXT NOT NULL,"
            " chunk_id TEXT NOT NULL, sha256 TEXT NOT NULL, source_id TEXT NOT NULL,"
            " doc_len INTEGER NOT NULL, app_weight REAL NOT NULL, has_vec INTEGER NOT NULL, payload_zlib BLOB NOT NULL);"
            "CREATE TABLE postings (token TEXT PRIMARY KEY, data BLOB NOT NULL);"
            "CREATE TABLE bigrams (bg TEXT PRIMARY KEY, data BLOB NOT NULL);"
            "CREATE TABLE query_vec_cache (qhash TEXT PRIMARY KEY, vec BLOB NOT NULL, created_at REAL NOT NULL);"
        )
        book_rows = [
            (bid, book_names[bid], book_norms[bid], book_chunks[bid], book_cards[bid], ",".join(sorted(book_sids[bid])))
            for bid in range(len(book_names))
        ]
        conn.executemany("INSERT INTO books VALUES (?, ?, ?, ?, ?, ?)", book_rows)
        conn.executemany("INSERT INTO docs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", doc_rows)
        conn.executemany("INSERT INTO postings VALUES (?, ?)", [(t, _pack_postings(p)) for t, p in postings_acc.items()])
        conn.executemany("INSERT INTO bigrams VALUES (?, ?)", [(b, _pack_u32(ids)) for b, ids in bigrams_acc.items()])
        avg_dl = float(sum(doc_len_list) / len(doc_len_list)) if doc_len_list else 1.0
        conn.executemany("INSERT INTO meta VALUES (?, ?)", [
            ("vec_dim", str(vec_dim)),
            ("avg_dl", f"{avg_dl:.6f}"),
            ("source_fp", source_fp),
            ("base_fp", self._compute_source_fp(include_mirror=False)),
            ("first_card", str(first_card)),
            ("length_sum", str(int(sum(doc_len_list)))),
            ("book_count", str(len(book_names))),
            ("total_docs", str(doc_id)),
        ])
        conn.execute(f"PRAGMA user_version = {UNIFIED_INDEX_VERSION}")
        conn.commit()
        conn.close()

        if vec_dim > 0 and doc_id > 0:
            mat = np.zeros((doc_id, vec_dim), dtype=np.float32)
            for did, v in vecs_list:
                mat[did] = v
            mat.tofile(tmp_vec)
            os.replace(tmp_vec, self.vec_path)
        elif self.vec_path.exists():
            self.vec_path.unlink()

        with open(tmp_meta, "wb") as fh:
            np.savez(
                fh,
                book_id_arr=np.asarray(book_id_list, dtype=np.int32),
                doc_len_arr=np.asarray(doc_len_list, dtype=np.float32),
                app_weight_arr=np.asarray(app_w_list, dtype=np.float32),
                has_vec_arr=np.asarray(has_vec_list, dtype=np.bool_),
                kind_arr=np.asarray(kind_list, dtype=np.uint8),
            )
        os.replace(tmp_meta, self.meta_path)
        os.replace(tmp_db, self.db_path)
        for suf in ("-wal", "-shm"):
            side = Path(f"{tmp_db}{suf}")
            if side.exists():
                side.unlink()

    def _get_posting(self, conn: sqlite3.Connection, token: str) -> tuple[np.ndarray, np.ndarray]:
        cached = self._postings_cache.get(token)
        if cached is not None:
            return cached
        row = conn.execute("SELECT data FROM postings WHERE token = ?", (token,)).fetchone()
        res = _unpack_postings(row[0]) if row else (np.empty(0, dtype=np.uint32), np.empty(0, dtype=np.uint16))
        if len(self._postings_cache) < 8192:
            self._postings_cache[token] = res
        return res

    def _get_bigram(self, conn: sqlite3.Connection, bg: str) -> np.ndarray:
        cached = self._bigrams_cache.get(bg)
        if cached is not None:
            return cached
        row = conn.execute("SELECT data FROM bigrams WHERE bg = ?", (bg,)).fetchone()
        res = _unpack_u32(row[0]) if row else np.empty(0, dtype=np.uint32)
        if len(self._bigrams_cache) < 8192:
            self._bigrams_cache[bg] = res
        return res

    def _compact_phrase_mask(self, conn: sqlite3.Connection, query: str) -> np.ndarray | None:
        bgs = sorted(_cjk_bigrams(query))
        if not bgs:
            return None
        cand: np.ndarray | None = None
        for bg in bgs:
            ids = self._get_bigram(conn, bg)
            if len(ids) == 0:
                return None
            cand = np.unique(ids) if cand is None else np.intersect1d(cand, ids, assume_unique=False)
            if len(cand) == 0:
                return None
        mask = np.zeros(self._total_docs, dtype=np.bool_)
        valid = cand[cand < self._total_docs]
        mask[valid] = True
        return mask

    def _match_book_ids(self, book_filters: Sequence[str] | None) -> set[int] | None:
        if not book_filters:
            return None
        normed = [_norm_book_key(f) for f in book_filters if _norm_book_key(f)]
        if not normed:
            return None
        matched: set[int] = set()
        for bid, bnorm in enumerate(self._book_norm_names):
            bname_norm = _norm_text(self._book_names[bid])
            if any(flt in bnorm or flt in bname_norm for flt in normed):
                matched.add(bid)
        return matched

    def catalog(self, filter_query: str | None = None, *, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            self.ensure_current()
            flt = _norm_book_key(filter_query or "")
            raw_flt = _norm_text(filter_query or "") if filter_query and filter_query.strip() != "*" else ""
            out: list[dict[str, Any]] = []
            for bid, name in enumerate(self._book_names):
                if flt and flt not in self._book_norm_names[bid] and raw_flt not in _norm_text(name):
                    continue
                out.append({
                    "book_id": bid,
                    "book": name,
                    "chunks": self._book_chunk_counts[bid],
                    "cards": self._book_card_counts[bid],
                    "source_ids": self._book_source_ids[bid],
                })
                if len(out) >= limit:
                    break
            return out

    def get_chunk_context(self, doc_id: int, *, window: int = 1) -> list[dict[str, Any]]:
        if window <= 0:
            return []
        with self._lock:
            self.ensure_current()
            if doc_id < 0 or doc_id >= self._total_docs:
                return []
            bid = int(self._book_id_arr[doc_id])
            conn = self._get_conn()
            lo = max(0, int(doc_id) - window)
            hi = min(self._total_docs - 1, int(doc_id) + window)
            rows = conn.execute(
                "SELECT doc_id, title, chapter_id, chapter_order, chunk_id, payload_zlib "
                "FROM docs WHERE doc_id BETWEEN ? AND ? AND book_id = ? AND doc_id != ? ORDER BY doc_id",
                (lo, hi, bid, int(doc_id)),
            ).fetchall()
            return [
                {
                    "doc_id": int(did),
                    "title": t,
                    "chapter_id": chid,
                    "chapter_order": int(cord),
                    "chunk_id": cid,
                    "content": zlib.decompress(blob).decode("utf-8"),
                }
                for did, t, chid, cord, cid, blob in rows
            ]

    def _query_embedding_with_cache(self, query: str, provider: Any) -> np.ndarray | None:
        if provider is None or self._vec_dim <= 0:
            return None
        ckey = hashlib.sha256(f"{getattr(provider, 'model', '')}:{query}".encode("utf-8")).hexdigest()
        conn = self._get_conn()
        row = conn.execute("SELECT vec FROM query_vec_cache WHERE qhash = ?", (ckey,)).fetchone()
        if row and len(row[0]) == self._vec_dim * 4:
            return np.frombuffer(row[0], dtype="<f4").copy()
        pkey = f"{getattr(provider, 'provider_name', '')}:{getattr(provider, 'model', '')}"
        now = time.monotonic()
        with self._circuit_lock:
            if now < self._circuit_until.get(pkey, 0.0):
                return None
        try:
            qv = np.asarray(provider.embed_query(query), dtype=np.float32)
            nrm = float(np.linalg.norm(qv))
            if nrm <= 0.0 or qv.shape[0] != self._vec_dim:
                return None
            qv = (qv / nrm).astype("<f4", copy=False)
            try:
                with sqlite3.connect(str(self.db_path), timeout=2.0) as wconn:
                    wconn.execute(
                        "INSERT OR REPLACE INTO query_vec_cache VALUES (?, ?, ?)",
                        (ckey, qv.tobytes(), time.time()),
                    )
                    wconn.commit()
            except sqlite3.Error:
                pass
            return qv
        except Exception:
            with self._circuit_lock:
                self._circuit_until[pkey] = time.monotonic() + EMBED_CIRCUIT_COOLDOWN_S
            return None

    def _fetch_docs(self, conn: sqlite3.Connection, doc_ids: Sequence[int]) -> dict[int, dict[str, Any]]:
        if not doc_ids:
            return {}
        placeholders = ",".join("?" for _ in doc_ids)
        rows = conn.execute(
            f"SELECT doc_id, book_id, kind, book, chapter_id, chapter_order, title, chunk_id, sha256, source_id, payload_zlib "
            f"FROM docs WHERE doc_id IN ({placeholders})",
            tuple(int(i) for i in doc_ids),
        ).fetchall()
        out: dict[int, dict[str, Any]] = {}
        for did, bid, kind, book, chid, cord, title, cid, sha, sid, blob in rows:
            out[int(did)] = {
                "doc_id": int(did),
                "book_id": int(bid),
                "kind": str(kind),
                "book": str(book),
                "chapter_id": str(chid),
                "chapter_order": int(cord),
                "title": str(title),
                "chunk_id": str(cid),
                "sha256": str(sha),
                "source_id": str(sid),
                "content": zlib.decompress(blob).decode("utf-8"),
            }
        return out

    def search_detailed(
        self,
        query: str,
        *,
        top_k: int = 8,
        candidate_depth: int = 60,
        per_book_cap: int | None = 3,
        book_filters: Sequence[str] | None = None,
        include_cards: bool = True,
        embedding_provider: Any = None,
        use_prf: bool = True,
    ) -> list[UnifiedSearchResult]:
        if not query.strip() or top_k < 1:
            return []
        with self._lock:
            self.ensure_current()
            n = self._total_docs
            if n == 0:
                return []
            conn = self._get_conn()
            allowed_bids = self._match_book_ids(book_filters)
            if allowed_bids is not None and not allowed_bids:
                return []
            if allowed_bids is not None:
                live_mask = np.isin(self._book_id_arr, list(allowed_bids))
            else:
                live_mask = np.ones(n, dtype=np.bool_)
            if not include_cards:
                live_mask &= (self._kind_arr == 0)

            book_bonus_bids = self._match_book_ids([query]) if allowed_bids is None else None

            lex_scores = np.zeros(n, dtype=np.float32)
            toks = list(dict.fromkeys(_tokenize(query)))
            k1, b_param = 1.5, 0.75
            live_count = float(max(1, int(live_mask.sum())))
            for tok in toks:
                if tok in _STOP_BIGRAMS:
                    continue
                dids, tfs = self._get_posting(conn, tok)
                if len(dids) == 0:
                    continue
                valid = dids < n
                dids, tfs = dids[valid], tfs[valid]
                alive = live_mask[dids]
                dids, tfs = dids[alive], tfs[alive].astype(np.float32)
                if len(dids) == 0:
                    continue
                df = float(len(dids))
                idf = math.log(1.0 + max(0.0, n - df + 0.5) / (df + 0.5))
                dl = self._doc_len_arr[dids]
                denom = tfs + k1 * (1.0 - b_param + b_param * (dl / max(self._avg_dl, 1.0)))
                np.add.at(lex_scores, dids, idf * (tfs * (k1 + 1.0) / denom))

            if len(toks) > 0 and lex_scores.max() == 0.0:
                for tok in toks:
                    dids, tfs = self._get_posting(conn, tok)
                    if len(dids) == 0:
                        continue
                    valid = dids < n
                    dids, tfs = dids[valid], tfs[valid]
                    alive = live_mask[dids]
                    dids, tfs = dids[alive], tfs[alive].astype(np.float32)
                    if len(dids) == 0:
                        continue
                    df = float(len(dids))
                    idf = math.log(1.0 + max(0.0, n - df + 0.5) / (df + 0.5))
                    dl = self._doc_len_arr[dids]
                    denom = tfs + k1 * (1.0 - b_param + b_param * (dl / max(self._avg_dl, 1.0)))
                    np.add.at(lex_scores, dids, idf * (tfs * (k1 + 1.0) / denom))

            phrase_mask = self._compact_phrase_mask(conn, query)
            if phrase_mask is not None:
                lex_scores[phrase_mask & live_mask] *= 1.20
            if book_bonus_bids:
                bmask = np.isin(self._book_id_arr, list(book_bonus_bids)) & live_mask & (lex_scores > 0.0)
                lex_scores[bmask] *= 1.35

            if float(lex_scores.max()) > 0.0:
                lex_scores[live_mask] *= self._app_weight_arr[live_mask]
            depth = max(top_k * 4, candidate_depth)
            lex_nz = np.flatnonzero(lex_scores > 0.0)
            if len(lex_nz) > depth:
                sub = np.argpartition(lex_scores[lex_nz], -depth)[-depth:]
                lex_top = lex_nz[sub]
            else:
                lex_top = lex_nz
            lex_top = lex_top[np.argsort(-lex_scores[lex_top])]

            qvec: np.ndarray | None = None
            sem_channel = ""
            if self._vecs is not None and self._vec_dim > 0:
                qvec = self._query_embedding_with_cache(query, embedding_provider)
                if qvec is not None:
                    sem_channel = "semantic"
                elif use_prf and len(lex_top) >= 1:
                    seeds = [int(i) for i in lex_top[:6] if self._has_vec_arr[i]][:3]
                    if seeds:
                        ws = np.asarray([lex_scores[i] for i in seeds], dtype=np.float32)
                        ws_sum = float(ws.sum())
                        if ws_sum > 0:
                            ws /= ws_sum
                            centroid = (self._vecs[seeds] * ws[:, None]).sum(axis=0)
                            cn = float(np.linalg.norm(centroid))
                            if cn > 0.0:
                                qvec = centroid / cn
                                sem_channel = "prf_semantic"

            sem_top = np.empty(0, dtype=np.int64)
            if qvec is not None and self._vecs is not None:
                sims = np.zeros(n, dtype=np.float32)
                sims[:len(self._vecs)] = self._vecs @ qvec
                sims[~(live_mask & self._has_vec_arr)] = -1e9
                k_sem = min(depth, int(live_count))
                if k_sem > 0:
                    cand_sem = np.argpartition(sims, -k_sem)[-k_sem:]
                    cand_sem = cand_sem[np.argsort(-sims[cand_sem])]
                    sem_top = cand_sem[sims[cand_sem] > 0.0]

            rrf_k = 60.0
            fused: dict[int, float] = {}
            channels: dict[int, list[str]] = defaultdict(list)
            for rank, idx in enumerate(lex_top, start=1):
                ii = int(idx)
                fused[ii] = fused.get(ii, 0.0) + 1.0 / (rrf_k + rank)
                channels[ii].append("lexical")
            for rank, idx in enumerate(sem_top, start=1):
                ii = int(idx)
                w_sem = 1.0 if sem_channel == "semantic" else 0.35
                fused[ii] = fused.get(ii, 0.0) + w_sem / (rrf_k + rank)
                channels[ii].append(sem_channel)

            for ii in list(fused):
                fused[ii] *= float(self._app_weight_arr[ii])
                if self._kind_arr[ii] == 0:
                    fused[ii] *= 1.05

            ranked_ids = sorted(fused, key=lambda did: (-fused[did], did))
            selected: list[int] = []
            book_counts: dict[int, int] = defaultdict(int)
            seen_ch_orders: dict[tuple[int, int], str] = {}
            eff_cap = None if (per_book_cap is None or per_book_cap <= 0 or allowed_bids is not None and len(allowed_bids) == 1) else per_book_cap
            fetch_ids = ranked_ids[: max(top_k * 6, 48)]
            docs_map = self._fetch_docs(conn, fetch_ids)

            for did in fetch_ids:
                doc = docs_map.get(did)
                if not doc:
                    continue
                bid = doc["book_id"]
                if eff_cap is not None and book_counts[bid] >= eff_cap:
                    continue
                dedup_key = (bid, doc["chapter_order"])
                if doc["kind"] == "card" and dedup_key in seen_ch_orders:
                    continue
                book_counts[bid] += 1
                if doc["kind"] == "chunk":
                    seen_ch_orders[dedup_key] = doc["title"]
                selected.append(did)
                if len(selected) >= top_k:
                    break

            mode_label = "hybrid" if sem_channel else "lexical"
            out: list[UnifiedSearchResult] = []
            for did in selected:
                doc = docs_map[did]
                ch = "+".join(dict.fromkeys(channels[did]))
                out.append(UnifiedSearchResult(
                    doc_id=did,
                    hit=RagHit(
                        id=doc["chunk_id"],
                        title=doc["title"],
                        chapter_id=doc["chapter_id"],
                        chapter_order=doc["chapter_order"],
                        content=doc["content"],
                        score=round(float(fused[did]), 6),
                        retrieval_mode=mode_label,
                        book=doc["book"],
                        channels=ch,
                    ),
                    kind=doc["kind"],
                    book_id=doc["book_id"],
                    source_id=doc["source_id"],
                    sha256=doc["sha256"],
                ))
            return out

    def batch_search(
        self,
        queries: Sequence[str],
        *,
        top_k: int = 12,
        per_query: int = 0,
        per_book_cap: int = 3,
        book_filters: Sequence[str] | None = None,
        context_window: int = 0,
        embedding_provider: Any = None,
    ) -> list[dict[str, Any]]:
        parsed: list[tuple[list[str], str]] = []
        for raw in queries:
            q = raw.strip()
            if not q:
                continue
            if "::" in q:
                bf, subq = q.split("::", 1)
                bfs = [b.strip() for b in bf.split(",") if b.strip()]
                if book_filters:
                    bfs = list(book_filters) + bfs
                parsed.append((bfs, subq.strip() or q))
            else:
                parsed.append((list(book_filters or []), q))

        merged: dict[int, tuple[set[int], str, UnifiedSearchResult, float]] = {}
        per_q_selected: list[UnifiedSearchResult] = []
        per_q_seen: set[int] = set()

        for q_idx, (bfs, qtext) in enumerate(parsed):
            take = max(per_query, 3) if per_query > 0 else max(top_k, 8)
            res = self.search_detailed(
                qtext,
                top_k=take,
                candidate_depth=max(60, take * 4),
                per_book_cap=per_book_cap,
                book_filters=bfs or None,
                embedding_provider=embedding_provider,
            )
            if per_query > 0:
                added = 0
                for item in res:
                    if item.doc_id in per_q_seen:
                        continue
                    per_q_seen.add(item.doc_id)
                    per_q_selected.append(item)
                    merged[item.doc_id] = ({q_idx}, qtext, item, item.hit.score)
                    added += 1
                    if added >= per_query:
                        break
            else:
                for item in res:
                    if item.doc_id not in merged:
                        merged[item.doc_id] = ({q_idx}, qtext, item, item.hit.score)
                    else:
                        qset, best_q, best_item, best_sc = merged[item.doc_id]
                        qset.add(q_idx)
                        if item.hit.score > best_sc:
                            merged[item.doc_id] = (qset, qtext, item, item.hit.score)
                        else:
                            merged[item.doc_id] = (qset, best_q, best_item, best_sc)

        if per_query > 0:
            eff_cap = max(top_k, per_query * len(parsed))
            ordered = [(merged[item.doc_id][1], item) for item in per_q_selected[:eff_cap]]
        else:
            ranked = sorted(merged.values(), key=lambda x: (-len(x[0]), -x[3], x[2].doc_id))
            ordered = [(qtxt, item) for _, qtxt, item, _ in ranked[:top_k]]

        results: list[dict[str, Any]] = []
        for qtxt, item in ordered:
            row = {
                "doc_id": item.doc_id,
                "id": item.hit.id,
                "book": item.hit.book,
                "title": item.hit.title,
                "chapter_id": item.hit.chapter_id,
                "chapter_order": item.hit.chapter_order,
                "kind": item.kind,
                "source_id": item.source_id,
                "sha256": item.sha256,
                "score": item.hit.score,
                "channels": item.hit.channels,
                "matched_query": qtxt,
                "content": item.hit.content,
            }
            if context_window > 0 and item.kind == "chunk":
                row["neighbors"] = self.get_chunk_context(item.doc_id, window=context_window)
            results.append(row)
        return results
