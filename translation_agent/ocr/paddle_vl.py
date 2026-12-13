from __future__ import annotations

import sys as _sys
from pathlib import Path as _P
for _c in _P(__file__).resolve().parents:
    if (_c / "pyproject.toml").is_file() and (_c / "translation_agent" / "__init__.py").is_file():
        if str(_c) not in _sys.path: _sys.path.insert(0, str(_c))
        break

import argparse
from dataclasses import dataclass
from functools import lru_cache
import gc
import hashlib
import importlib.metadata
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
from typing import Any

BACKEND = "paddleocr-vl"
MODEL_NAME = "PaddleOCR-VL-1.8"
LAYOUT_MODEL_NAME = "PP-DocLayoutV4"
LAYOUT_MODEL_URL = (
    "https://paddle-model-ecology.bj.bcebos.com/paddlex/"
    "official_inference_model/paddle3.0.0/PP-DocLayoutV4_infer.tar"
)
LAYOUT_FILES = ("inference.json", "inference.pdiparams", "inference.yml")
DEFAULT_MLX_REPO = "mlx-community/PaddleOCR-VL-1.8-8bit"
DEFAULT_MLX_DIR_NAME = "PaddleOCR-VL-1.8-8bit"
DEFAULT_GGUF_REPO = "PaddlePaddle/PaddleOCR-VL-1.8-GGUF"
DEFAULT_GGUF_DIR_NAME = "PaddleOCR-VL-1.8-GGUF"
DEFAULT_VL_BACKEND = "mlx-vlm-server"
SUPPORTED_VL_BACKENDS = ("mlx-vlm-server", "llama-cpp-server")
DEFAULT_IGNORE_LABELS = ("image", "header_image", "footer_image")
_IMAGE_HTML_RE = re.compile(r"(?:<div\b[^>]*>\s*)?<img\b[^>]*>(?:\s*</div>)?", re.IGNORECASE)


def default_models_dir() -> Path:
    return Path.home() / ".translation-agent" / "paddleocr" / "vl-1.8"


def _default_llama_server_bin() -> str | None:
    resolved = shutil.which("llama-server")
    if resolved:
        return resolved
    bundled = Path.home() / ".translation-agent" / "local-llm" / "runtime" / "llama-b12202" / "llama-server"
    if bundled.is_file() and os.access(bundled, os.X_OK):
        return str(bundled)
    return None


def add_vl_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--paddle-vl-models-dir", type=Path, default=None)
    parser.add_argument("--paddle-vl-backend", choices=SUPPORTED_VL_BACKENDS, default=None)
    parser.add_argument(
        "--paddle-vl-layout-deform",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable PP-DocLayoutV4 perspective/warp rectification (default: enabled).",
    )
    parser.add_argument("--paddle-vl-threads", type=int, default=4)


@dataclass(frozen=True)
class PaddleVLOptions:
    models_dir: Path | None = None
    vl_backend: str = DEFAULT_VL_BACKEND
    use_layout_deform: bool = True
    threads: int = 4
    reading_direction: str = "horizontal"
    server_timeout: int = 120

    def __post_init__(self) -> None:
        if self.vl_backend not in SUPPORTED_VL_BACKENDS:
            raise ValueError(f"paddleocr-vl backend must be one of {SUPPORTED_VL_BACKENDS}")
        if not 1 <= self.threads <= 8:
            raise ValueError("--paddle-vl-threads must be between 1 and 8")
        if self.reading_direction not in {"horizontal", "vertical"}:
            raise ValueError("unsupported PaddleOCR-VL reading direction")
        if self.server_timeout < 10:
            raise ValueError("PaddleOCR-VL server_timeout must be >= 10s")
        object.__setattr__(
            self,
            "models_dir",
            Path(self.models_dir or default_models_dir()).expanduser().resolve(),
        )

    @property
    def layout_dir(self) -> Path:
        return self.models_dir / LAYOUT_MODEL_NAME

    @property
    def vlm_dir(self) -> Path:
        name = DEFAULT_MLX_DIR_NAME if self.vl_backend == "mlx-vlm-server" else DEFAULT_GGUF_DIR_NAME
        return self.models_dir / name


def options_from_args(args: Any, profile: Any = None) -> PaddleVLOptions:
    deform = getattr(args, "paddle_vl_layout_deform", None)
    vl_backend = getattr(args, "paddle_vl_backend", None)
    reading_direction = (
        getattr(args, "ocr_reading_direction", None)
        or getattr(profile, "reading_direction", None)
        or "horizontal"
    )
    return PaddleVLOptions(
        models_dir=getattr(args, "paddle_vl_models_dir", None),
        vl_backend=vl_backend or DEFAULT_VL_BACKEND,
        use_layout_deform=True if deform is None else bool(deform),
        threads=int(getattr(args, "paddle_vl_threads", 4) or 4),
        reading_direction=reading_direction,
    )


def _paddleocr_version_tuple() -> tuple[int, int] | None:
    try:
        raw = importlib.metadata.version("paddleocr")
    except importlib.metadata.PackageNotFoundError:
        return None
    parts = []
    for token in raw.split(".")[:2]:
        digits = "".join(ch for ch in token if ch.isdigit())
        if not digits:
            return None
        parts.append(int(digits))
    return (parts[0], parts[1]) if len(parts) >= 2 else None


def readiness(options: PaddleVLOptions) -> tuple[bool, str]:
    missing = [name for name in ("paddle", "paddleocr", "paddlex", "openai", "bs4", "einops", "ftfy", "tiktoken")
               if importlib.util.find_spec(name) is None]
    if missing:
        return False, '缺少 PaddleOCR-VL 依赖，请安装：uv pip install -e ".[web,paddle]"'
    version = _paddleocr_version_tuple()
    if version is not None and version < (3, 8):
        return False, f"PaddleOCR-VL-1.8 需要 paddleocr >= 3.8（当前 {version[0]}.{version[1]}）"
    for filename in LAYOUT_FILES:
        path = options.layout_dir / filename
        if not path.is_file() or not path.stat().st_size:
            return False, (
                f"缺少 {LAYOUT_MODEL_NAME} 权重；运行 "
                f"translation-agent-paddle-vl setup --models-dir {options.models_dir}"
            )
    if options.vl_backend == "mlx-vlm-server":
        if importlib.util.find_spec("mlx_vlm") is None or importlib.util.find_spec("mlx") is None:
            return False, "缺少 Apple Silicon MLX 推理依赖 mlx-vlm；请安装 mlx-vlm>=0.8"
        required = ("config.json", "model.safetensors.index.json", "tokenizer.json")
        if not all((options.vlm_dir / f).is_file() and (options.vlm_dir / f).stat().st_size for f in required):
            return False, (
                f"缺少 {MODEL_NAME} MLX 权重；运行 "
                f"translation-agent-paddle-vl setup --models-dir {options.models_dir}"
            )
        has_weights = any(options.vlm_dir.glob("*.safetensors"))
        if not has_weights:
            return False, f"缺少 {MODEL_NAME} safetensors 权重文件：{options.vlm_dir}"
        return True, f"{MODEL_NAME} · Apple Silicon Metal (mlx-vlm) · 已就绪"

    if _default_llama_server_bin() is None:
        return False, "未找到 llama-server；请安装 llama.cpp 或切换到 mlx-vlm-server"
    gguf_files = ("PaddleOCR-VL-1.8-GGUF.gguf", "PaddleOCR-VL-1.8-GGUF-mmproj.gguf")
    if not all((options.vlm_dir / f).is_file() and (options.vlm_dir / f).stat().st_size for f in gguf_files):
        return False, f"缺少 {MODEL_NAME} GGUF 权重：{options.vlm_dir}"
    return True, f"{MODEL_NAME} · llama.cpp Metal · 已就绪"


@lru_cache(maxsize=64)
def _file_hash(path: str, size: int, modified: int) -> str:
    del size, modified
    with open(path, "rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _identity_file(path: Path) -> str:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return "missing"
    return _file_hash(str(path), stat.st_size, stat.st_mtime_ns)


def _vlm_weight_manifest(vlm_dir: Path) -> dict[str, Any]:
    meta: dict[str, Any] = {}
    for name in ("config.json", "model.safetensors.index.json", "tokenizer.json"):
        meta[name] = _identity_file(vlm_dir / name)
    shards = []
    if vlm_dir.is_dir():
        for path in sorted(vlm_dir.iterdir()):
            if path.suffix in {".safetensors", ".gguf"} and path.is_file():
                stat = path.stat()
                shards.append([path.name, stat.st_size, stat.st_mtime_ns])
    meta["shards"] = shards
    return meta


def model_identity(options: PaddleVLOptions, *, dpi: int = 200, max_side: int = 3000, quality: int = 90) -> str:
    versions: dict[str, str] = {}
    for name in ("paddlepaddle", "paddleocr", "paddlex", "mlx-vlm", "mlx"):
        try:
            versions[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            versions[name] = "missing"
    payload = {
        "version": 1,
        "model": MODEL_NAME,
        "layout": LAYOUT_MODEL_NAME,
        "vl_backend": options.vl_backend,
        "use_layout_deform": options.use_layout_deform,
        "threads": options.threads,
        "direction": options.reading_direction,
        "render": [dpi, max_side, quality],
        "packages": versions,
        "layout_weights": {file: _identity_file(options.layout_dir / file) for file in LAYOUT_FILES},
        "vlm_weights": _vlm_weight_manifest(options.vlm_dir),
    }
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()
    return f"{BACKEND}/{MODEL_NAME}/{digest}"


def identity_from_args(args: Any, profile: Any = None) -> str:
    return model_identity(
        options_from_args(args, profile),
        dpi=args.dpi,
        max_side=args.max_image_side,
        quality=args.jpeg_quality,
    )


def extract_page_text(result: Any) -> str:
    markdown_text = ""
    markdown_attr = getattr(result, "markdown", None)
    if isinstance(markdown_attr, dict):
        markdown_text = str(markdown_attr.get("markdown_texts") or "")
    elif isinstance(result, dict):
        markdown_text = str(result.get("markdown_texts") or "")

    if not markdown_text.strip():
        blocks = None
        try:
            blocks = result["parsing_res_list"]
        except (KeyError, TypeError, IndexError):
            blocks = getattr(result, "parsing_res_list", None)
        if blocks:
            parts: list[str] = []
            for block in blocks:
                if isinstance(block, dict):
                    label = str(block.get("block_label") or block.get("label") or "")
                    content = str(block.get("block_content") or block.get("content") or "").strip()
                else:
                    label = str(getattr(block, "label", "") or "")
                    content = str(getattr(block, "content", "") or "").strip()
                if label in DEFAULT_IGNORE_LABELS or not content:
                    continue
                parts.append(content)
            markdown_text = "\n\n".join(parts)

    cleaned = _IMAGE_HTML_RE.sub("", markdown_text)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    lines = [line.rstrip() for line in cleaned.splitlines()]
    return "\n".join(lines).strip()


def _drop_model_frame_locals(exc: BaseException) -> None:
    seen: set[int] = set()
    pending: list[BaseException | None] = [exc]
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        traceback.clear_frames(current.__traceback__)
        pending.extend((current.__cause__, current.__context__))


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class PaddleVLOCR:

    def __init__(self, options: PaddleVLOptions, *, model_id: str) -> None:
        ready, detail = readiness(options)
        if not ready:
            raise RuntimeError(detail)
        self.options = options
        self.ocr_model = model_id
        self._engine: Any = None
        self._server_proc: subprocess.Popen[bytes] | None = None
        self._server_log: Any = None
        self._server_url: str | None = None
        self._served_model: str | None = None
        self._mutex = threading.Lock()
        self._closed = threading.Event()
        self._process_lock: Any = None

    def _start_vlm_server(self) -> tuple[str, str]:
        port = _pick_free_port()
        log_dir = self.options.models_dir
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / f"vl-server-{os.getpid()}.log"
        self._server_log = log_path.open("w", encoding="utf-8", errors="replace")

        if self.options.vl_backend == "mlx-vlm-server":
            model_arg = str(self.options.vlm_dir)
            cmd = [
                sys.executable,
                "-m",
                "mlx_vlm.server",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--model",
                model_arg,
                "--trust-remote-code",
                "--max-num-seqs",
                "1",
            ]
        else:
            llama_bin = _default_llama_server_bin()
            if not llama_bin:
                raise RuntimeError("llama-server binary not found")
            model_arg = MODEL_NAME
            cmd = [
                llama_bin,
                "--model",
                str(self.options.vlm_dir / "PaddleOCR-VL-1.8-GGUF.gguf"),
                "--mmproj",
                str(self.options.vlm_dir / "PaddleOCR-VL-1.8-GGUF-mmproj.gguf"),
                "--alias",
                MODEL_NAME,
                "--n-gpu-layers",
                "99",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--ctx-size",
                "16384",
                "--parallel",
                "1",
            ]

        self._server_proc = subprocess.Popen(
            cmd,
            stdout=self._server_log,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
        )
        base_url = f"http://127.0.0.1:{port}/v1"
        deadline = time.monotonic() + float(self.options.server_timeout)
        while time.monotonic() < deadline:
            if self._closed.is_set():
                raise RuntimeError("PaddleOCR-VL cancelled while starting VLM server")
            if self._server_proc.poll() is not None:
                tail = ""
                try:
                    self._server_log.flush()
                    tail = log_path.read_text(encoding="utf-8", errors="replace")[-1200:]
                except OSError:
                    pass
                raise RuntimeError(
                    f"VLM server ({self.options.vl_backend}) exited with code "
                    f"{self._server_proc.returncode}: {tail}"
                )
            try:
                if self.options.vl_backend == "mlx-vlm-server":
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as resp:
                        health = json.loads(resp.read().decode("utf-8"))
                    if health.get("preload_failures"):
                        raise RuntimeError(f"mlx_vlm preload failed: {health['preload_failures']}")
                    if health.get("status") == "healthy" and health.get("model_ready") is True:
                        return base_url, str(health.get("loaded_model") or model_arg)
                else:
                    with urllib.request.urlopen(f"{base_url}/models", timeout=2) as resp:
                        if resp.status == 200:
                            return base_url, model_arg
            except (OSError, urllib.error.URLError, ValueError):
                pass
            self._closed.wait(0.25)

        raise RuntimeError(f"Timed out after {self.options.server_timeout}s waiting for {self.options.vl_backend}")

    def _ensure_engine(self) -> Any:
        if self._engine is not None:
            return self._engine
        from translation_agent.runtime.model_lease import (
            HeavyModelLeaseCancelled,
            acquire_heavy_model_lease,
            lease_log,
        )

        try:
            lock = acquire_heavy_model_lease(BACKEND, cancelled=self._closed)
        except HeavyModelLeaseCancelled as exc:
            raise RuntimeError("PaddleOCR-VL cancelled") from exc
        lease_log(BACKEND, f"loading {MODEL_NAME} ({self.options.vl_backend})")
        self._process_lock = lock
        try:
            os.environ.setdefault("PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK", "True")
            os.environ.setdefault("OMP_NUM_THREADS", str(self.options.threads))
            server_url, served_model = self._start_vlm_server()
            self._server_url = server_url
            self._served_model = served_model
            from paddleocr import PaddleOCRVL

            self._engine = PaddleOCRVL(
                pipeline_version="v1.8",
                device="cpu",
                layout_detection_model_name=LAYOUT_MODEL_NAME,
                layout_detection_model_dir=str(self.options.layout_dir),
                vl_rec_backend=self.options.vl_backend,
                vl_rec_server_url=server_url,
                vl_rec_api_model_name=served_model,
                vl_rec_max_concurrency=1,
                use_doc_orientation_classify=False,
                use_doc_unwarping=False,
                use_layout_deform=self.options.use_layout_deform,
                use_queues=False,
                markdown_ignore_labels=list(DEFAULT_IGNORE_LABELS),
            )
            return self._engine
        except BaseException as exc:
            _drop_model_frame_locals(exc)
            self._cleanup()
            raise

    def ocr_image(self, image_path: Path) -> tuple[str, str]:
        with self._mutex:
            if self._closed.is_set():
                raise RuntimeError("PaddleOCR-VL cancelled")
            try:
                import numpy as np
                from PIL import Image

                with Image.open(image_path) as source:
                    image = source.convert("RGB")
                    image.thumbnail((3000, 3000))
                    array = np.asarray(image)[:, :, ::-1].copy()
                try:
                    engine = self._ensure_engine()
                    results = list(engine.predict(array, use_layout_deform=self.options.use_layout_deform))
                    if len(results) != 1:
                        raise RuntimeError("PaddleOCR-VL returned an unexpected number of pages")
                    text = extract_page_text(results[0])
                except BaseException as exc:
                    _drop_model_frame_locals(exc)
                    raise
                if not text:
                    from translation_agent.pipeline.book_pipeline import is_visually_blank_page

                    if not is_visually_blank_page(image_path)[0]:
                        raise RuntimeError(
                            "PaddleOCR-VL detected no text on a nonblank page; try a different OCR backend"
                        )
                if self._closed.is_set():
                    raise RuntimeError("PaddleOCR-VL cancelled")
                return text, f"{BACKEND}/{self.options.vl_backend}"
            finally:
                if self._closed.is_set():
                    self._cleanup()

    def _cleanup(self) -> None:
        loaded = self._engine is not None or self._server_proc is not None
        engine = self._engine
        self._engine = None
        if engine is not None and hasattr(engine, "close"):
            try:
                engine.close()
            except Exception:
                pass
        del engine
        proc = self._server_proc
        self._server_proc = None
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        log_handle = self._server_log
        self._server_log = None
        if log_handle is not None:
            try:
                log_handle.close()
            except OSError:
                pass
        log_file = self.options.models_dir / f"vl-server-{os.getpid()}.log"
        log_file.unlink(missing_ok=True)
        self._server_url = None
        self._served_model = None
        gc.collect()
        if self._process_lock is not None:
            from translation_agent.runtime.model_lease import lease_log, release_heavy_model_lease

            if loaded:
                lease_log(BACKEND, "unloaded")
            release_heavy_model_lease(BACKEND, self._process_lock)
            self._process_lock = None

    def close(self) -> None:
        self._closed.set()
        if self._mutex.acquire(blocking=False):
            try:
                self._cleanup()
            finally:
                self._mutex.release()


def setup_models(options: PaddleVLOptions) -> None:
    from translation_agent.pipeline.graph.core import OutputDirectoryLock

    options.models_dir.mkdir(parents=True, exist_ok=True)
    with OutputDirectoryLock(options.models_dir / "setup.lock"):
        layout_target = options.layout_dir
        if all((layout_target / f).is_file() and (layout_target / f).stat().st_size for f in LAYOUT_FILES):
            print(f"[cached] {LAYOUT_MODEL_NAME}")
        else:
            with tempfile.TemporaryDirectory(dir=options.models_dir) as folder:
                temporary = Path(folder)
                archive = temporary / "layout.tar"
                with urllib.request.urlopen(LAYOUT_MODEL_URL, timeout=180) as response, archive.open("wb") as out:
                    shutil.copyfileobj(response, out)
                extracted = temporary / "extracted"
                with tarfile.open(archive) as bundle:
                    bundle.extractall(extracted, filter="data")
                roots = list(extracted.iterdir())
                if len(roots) != 1 or not all((roots[0] / f).is_file() and (roots[0] / f).stat().st_size for f in LAYOUT_FILES):
                    raise RuntimeError(f"Invalid layout model archive: {LAYOUT_MODEL_NAME}")
                if layout_target.exists():
                    raise RuntimeError(f"Incomplete layout directory: {layout_target}")
                roots[0].rename(layout_target)
                print(f"[installed] {LAYOUT_MODEL_NAME}")

        from huggingface_hub import snapshot_download

        if options.vl_backend == "mlx-vlm-server":
            vlm_target = options.vlm_dir
            if all((vlm_target / f).is_file() and (vlm_target / f).stat().st_size for f in (
                "config.json", "model.safetensors.index.json", "tokenizer.json"
            )) and any(vlm_target.glob("*.safetensors")):
                print(f"[cached] {DEFAULT_MLX_DIR_NAME}")
            else:
                snapshot_download(DEFAULT_MLX_REPO, local_dir=str(vlm_target))
                print(f"[installed] {DEFAULT_MLX_DIR_NAME}")
        else:
            vlm_target = options.vlm_dir
            gguf_files = ("PaddleOCR-VL-1.8-GGUF.gguf", "PaddleOCR-VL-1.8-GGUF-mmproj.gguf")
            if all((vlm_target / f).is_file() and (vlm_target / f).stat().st_size for f in gguf_files):
                print(f"[cached] {DEFAULT_GGUF_DIR_NAME}")
            else:
                snapshot_download(DEFAULT_GGUF_REPO, local_dir=str(vlm_target), allow_patterns=list(gguf_files) + ["*.json", "*.jinja"])
                print(f"[installed] {DEFAULT_GGUF_DIR_NAME}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Install/check local PaddleOCR-VL-1.8 models.")
    parser.add_argument("command", choices=("setup", "status"))
    parser.add_argument("--backend", choices=SUPPORTED_VL_BACKENDS, default=DEFAULT_VL_BACKEND)
    parser.add_argument("--models-dir", type=Path)
    args = parser.parse_args(argv)
    options = PaddleVLOptions(vl_backend=args.backend, models_dir=args.models_dir)
    if args.command == "setup":
        setup_models(options)
    ready, detail = readiness(options)
    print(detail)
    return 0 if ready else 1


if __name__ == "__main__":
    raise SystemExit(main())
