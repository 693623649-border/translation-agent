from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import tempfile
import types
import unittest
import weakref
from unittest.mock import Mock, patch

from PIL import Image

from translation_agent.ocr.paddle_vl import (
    BACKEND,
    DEFAULT_MLX_DIR_NAME,
    LAYOUT_FILES,
    LAYOUT_MODEL_NAME,
    MODEL_NAME,
    PaddleVLOptions,
    PaddleVLOCR,
    extract_page_text,
    model_identity,
    readiness,
)
from translation_agent.pipeline.graph.core import OutputDirectoryLock


class PaddleVLTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.home = patch("pathlib.Path.home", return_value=self.root)
        self.home.start()
        self.addCleanup(self.home.stop)
        self.options = PaddleVLOptions(models_dir=self.root / "vl-models")
        self.options.layout_dir.mkdir(parents=True)
        for name in LAYOUT_FILES:
            (self.options.layout_dir / name).write_text("layout-fixture", encoding="utf-8")
        self.options.vlm_dir.mkdir(parents=True)
        for name in ("config.json", "model.safetensors.index.json", "tokenizer.json"):
            (self.options.vlm_dir / name).write_text("{}", encoding="utf-8")
        (self.options.vlm_dir / "model.safetensors").write_bytes(b"weights")
        self.image = self.root / "page.png"
        Image.new("RGB", (1200, 1800), "white").save(self.image)

    def _fake_find_spec(self, name: str):
        return object()

    def _backend(self) -> PaddleVLOCR:
        with patch("translation_agent.ocr.paddle_vl.readiness", return_value=(True, "ready")):
            return PaddleVLOCR(self.options, model_id=model_identity(self.options))

    def test_options_validation_rejects_invalid_values(self) -> None:
        for changes in (
            {"vl_backend": "invalid"},
            {"threads": 0},
            {"threads": 12},
            {"reading_direction": "diagonal"},
            {"server_timeout": 3},
        ):
            with self.assertRaises(ValueError):
                replace(self.options, **changes)

    def test_readiness_checks_packages_version_and_weight_files(self) -> None:
        with (
            patch("translation_agent.ocr.paddle_vl.importlib.util.find_spec", side_effect=self._fake_find_spec),
            patch("translation_agent.ocr.paddle_vl.importlib.metadata.version", return_value="3.8.0"),
        ):
            self.assertTrue(readiness(self.options)[0])
        with (
            patch("translation_agent.ocr.paddle_vl.importlib.util.find_spec", side_effect=self._fake_find_spec),
            patch("translation_agent.ocr.paddle_vl.importlib.metadata.version", return_value="3.7.0"),
        ):
            ok, msg = readiness(self.options)
            self.assertFalse(ok)
            self.assertIn("3.8", msg)
        (self.options.layout_dir / "inference.pdiparams").unlink()
        with (
            patch("translation_agent.ocr.paddle_vl.importlib.util.find_spec", side_effect=self._fake_find_spec),
            patch("translation_agent.ocr.paddle_vl.importlib.metadata.version", return_value="3.8.0"),
        ):
            self.assertFalse(readiness(self.options)[0])

    def test_model_identity_changes_with_weights_and_options(self) -> None:
        base = model_identity(self.options)
        self.assertTrue(base.startswith(f"{BACKEND}/{MODEL_NAME}/"))
        self.assertEqual(base, model_identity(self.options))
        for changes in (
            {"use_layout_deform": False},
            {"threads": 2},
            {"reading_direction": "vertical"},
            {"vl_backend": "llama-cpp-server"},
        ):
            self.assertNotEqual(base, model_identity(replace(self.options, **changes)))
        self.assertNotEqual(base, model_identity(self.options, dpi=300))
        (self.options.layout_dir / "inference.yml").write_text("changed", encoding="utf-8")
        self.assertNotEqual(base, model_identity(self.options))

    def test_extract_page_text_strips_img_tags_and_falls_back_to_blocks(self) -> None:
        res = types.SimpleNamespace(
            markdown={
                "markdown_texts": '第一段文字\n\n<div style="text-align: center;"><img src="imgs/a.jpg" width="50%" /></div>\n\n第二段文字'
            }
        )
        self.assertEqual(extract_page_text(res), "第一段文字\n\n第二段文字")

        blocks = {
            "parsing_res_list": [
                {"block_label": "image", "block_content": "ignore"},
                {"block_label": "vertical_text", "block_content": "右列内容"},
                {"block_label": "footnote", "block_content": "[1] 脚注保留"},
            ]
        }
        self.assertEqual(extract_page_text(blocks), "右列内容\n\n[1] 脚注保留")

    def test_engine_lifecycle_terminates_subprocess_and_releases_lease(self) -> None:
        events: list[str] = []
        engines: list[weakref.ref] = []

        class FakeEngine:
            def __init__(self, **kwargs):
                self.kwargs = kwargs
                engines.append(weakref.ref(self, lambda _ref: events.append("engine-freed")))

            def predict(self, array, **_kwargs):
                return [types.SimpleNamespace(markdown={"markdown_texts": "识别文本"}, parsing_res_list=[])]

            def close(self):
                events.append("engine-closed")

        fake_proc = Mock()
        fake_proc.poll.return_value = None
        fake_proc.returncode = 0

        from translation_agent.runtime import model_lease

        real_release = model_lease.release_heavy_model_lease

        def release(purpose, lock):
            events.append("lease-released")
            real_release(purpose, lock)

        backend = self._backend()
        with (
            patch.object(backend, "_start_vlm_server", return_value=("http://127.0.0.1:9999/v1", "mock-vl")) as start_srv,
            patch.dict("sys.modules", {"paddleocr": types.SimpleNamespace(PaddleOCRVL=FakeEngine)}),
            patch.object(model_lease, "release_heavy_model_lease", release),
        ):
            backend._server_proc = fake_proc
            text, tag = backend.ocr_image(self.image)
            self.assertEqual(text, "识别文本")
            self.assertEqual(tag, "paddleocr-vl/mlx-vlm-server")
            self.assertEqual(backend.ocr_image(self.image)[0], "识别文本")
            self.assertEqual(start_srv.call_count, 1)
            backend.close()

        fake_proc.terminate.assert_called_once()
        self.assertIsNone(engines[0]())
        self.assertEqual(events, ["engine-closed", "engine-freed", "lease-released"])
        self.assertIsNone(backend._process_lock)

    def test_unreadable_image_never_starts_server_or_takes_lease(self) -> None:
        backend = self._backend()
        with patch.object(backend, "_start_vlm_server", side_effect=AssertionError("must not start")):
            with self.assertRaises(FileNotFoundError):
                backend.ocr_image(self.root / "missing.png")
        lock = OutputDirectoryLock(self.root / ".translation-agent/paddleocr/cpu.lock")
        lock.acquire()
        lock.release()
        backend.close()

    def test_load_failure_releases_lease_and_cleans_subprocess(self) -> None:
        from translation_agent.runtime import model_lease

        events: list[str] = []
        fake_proc = Mock()
        fake_proc.poll.return_value = None

        class BrokenEngine:
            def __init__(self, **_kwargs):
                raise RuntimeError("layout init failed")

        real_release = model_lease.release_heavy_model_lease

        def release(purpose, lock):
            events.append("lease-released")
            real_release(purpose, lock)

        backend = self._backend()

        def fake_start():
            backend._server_proc = fake_proc
            return "http://127.0.0.1:9999/v1", "mock-vl"

        with (
            patch.object(backend, "_start_vlm_server", side_effect=fake_start),
            patch.dict("sys.modules", {"paddleocr": types.SimpleNamespace(PaddleOCRVL=BrokenEngine)}),
            patch.object(model_lease, "release_heavy_model_lease", release),
        ):
            with self.assertRaisesRegex(RuntimeError, "layout init failed"):
                backend.ocr_image(self.image)

        fake_proc.terminate.assert_called_once()
        self.assertIsNone(backend._process_lock)
        self.assertEqual(events, ["lease-released"])
