from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch
import urllib.error

from translation.semantic_translation_runner import (
    SemanticTranslationError,
    SemanticRequestError,
    SemanticResponseTruncatedError,
    _deepseek_request,
    build_prompt,
    main,
    protect_tokens,
    restore_tokens,
    batch_units,
    translate_units,
)


class SemanticTranslationRunnerTests(unittest.TestCase):
    def test_magpie_profile_sends_reasoning_effort_and_separates_cache(self) -> None:
        config = Path(__file__).resolve().parents[1] / "pipeline.toml"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = "A complete English sentence."
            units = root / "units.jsonl"
            units.write_text(json.dumps({
                "id": "c-1", "chapter_id": "c", "sequence": 1,
                "source_sha256": hashlib.sha256(source.encode()).hexdigest(),
                "source_markdown": source,
            }) + "\n", encoding="utf-8")
            output = root / "out.jsonl"
            response = MagicMock()
            content = json.dumps({"translations": [
                {"id": "c-1", "translated_markdown": "一句完整的英语句子。"},
            ]}, ensure_ascii=False)
            response.__enter__.return_value.read.return_value = json.dumps({
                "choices": [{"message": {"content": content}}],
            }).encode()
            args = [
                str(units), "-o", str(output),
                "--env-file", str(root / ".env"),
                "--cache-dir", str(root / "cache"),
            ]
            with patch("urllib.request.urlopen", return_value=response) as http:
                self.assertEqual(main(["run", *args, "--config", str(config)]), 0)
            request = http.call_args.args[0]
            self.assertEqual(request.full_url, "http://127.0.0.1:3425/v1/chat/completions")
            payload = json.loads(request.data)
            self.assertEqual(payload["model"], "cursor/grok-4.7@500k")
            self.assertEqual(payload["reasoning_effort"], "low")
            self.assertNotIn("thinking", payload)
            translated = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(translated["translation_reasoning_effort"], "low")
            no_effort_config = root / "pipeline.toml"
            no_effort_config.write_text(
                config.read_text(encoding="utf-8").replace('reasoning_effort = "low"\n', ""),
                encoding="utf-8",
            )
            self.assertEqual(main(["prepare", *args, "--config", str(no_effort_config)]), 0)
            prepared = json.loads(output.read_text(encoding="utf-8"))
            self.assertNotEqual(prepared["cache_key"], translated["translation_cache_key"])

    def test_prepare_is_network_free_and_contains_glossary(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = "# Heading\n\nBody[^n]."
            unit = {"id": "c-u1", "chapter_id": "c", "sequence": 1, "source_sha256": hashlib.sha256(source.encode()).hexdigest(), "source_markdown": source}
            units = root / "units.jsonl"
            units.write_text(json.dumps(unit) + "\n", encoding="utf-8")
            output = root / "prepared.jsonl"

            report = translate_units(units, output, glossary={"power": "权力"})
            prepared = json.loads(output.read_text(encoding="utf-8"))

            self.assertEqual(report["mode"], "prepare")
            self.assertIn("power => 权力", prepared["prompt"])
            self.assertIn("⟦SEMANTIC_TOKEN_0000⟧", prepared["prompt"])

    def test_prompt_requires_complete_academic_translation_and_protects_link_target(self) -> None:
        source = "See [morality](part0015.html#id_705)."
        unit = {
            "id": "index-u1",
            "chapter_id": "index",
            "sequence": 1,
            "source_sha256": hashlib.sha256(source.encode()).hexdigest(),
            "source_markdown": source,
        }

        prompt, protected = build_prompt([unit], target_language="简体中文", glossary={})

        self.assertIn("不得摘要、删节、扩写", prompt)
        self.assertNotIn("part0015.html#id_705", prompt)
        self.assertEqual(protected[0][1], ("part0015.html#id_705",))

    def test_runner_restores_markers_and_uses_cache(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = "Text[^n].\n\n[^n]: Note."
            unit = {"id": "c-u1", "chapter_id": "c", "sequence": 1, "source_sha256": hashlib.sha256(source.encode()).hexdigest(), "source_markdown": source}
            units = root / "units.jsonl"
            units.write_text(json.dumps(unit) + "\n", encoding="utf-8")
            calls = []

            def request(prompt: str) -> str:
                calls.append(prompt)
                return (
                    "⟦UNIT:c-u1:START⟧\n"
                    "译文⟦SEMANTIC_TOKEN_0000⟧。\n\n"
                    "⟦SEMANTIC_TOKEN_0001⟧: 注释。\n"
                    "⟦UNIT:c-u1:END⟧"
                )

            first = translate_units(units, root / "one.jsonl", cache_dir=root / "cache", request=request)
            second = translate_units(units, root / "two.jsonl", cache_dir=root / "cache", request=request)
            result = json.loads((root / "two.jsonl").read_text(encoding="utf-8"))

            self.assertEqual(len(calls), 1)
            self.assertEqual(first["cache_hits"], 0)
            self.assertEqual(second["cache_hits"], 1)
            self.assertIn("[^n]", result["translated_markdown"])
            self.assertFalse(result["translated_markdown"].startswith("```"))

    def test_batching_stays_inside_chapters_and_honors_max_chars(self) -> None:
        units = []
        for chapter, sequence, text in (
            ("a", 1, "one"), ("a", 2, "two"), ("a", 3, "x" * 100),
            ("b", 1, "three"),
        ):
            units.append({"id": f"{chapter}-{sequence}", "chapter_id": chapter, "sequence": sequence, "source_sha256": hashlib.sha256(text.encode()).hexdigest(), "source_markdown": text})

        batches = batch_units(units, max_chars=150)

        self.assertTrue(all(len({unit["chapter_id"] for unit in batch}) == 1 for batch in batches))
        self.assertGreaterEqual(len(batches), 3)

    def test_batches_run_concurrently_and_retry_failed_batch(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            units = []
            for chapter in ("a", "b"):
                source = f"English sentence for {chapter}."
                units.append({"id": f"{chapter}-1", "chapter_id": chapter, "sequence": 1, "source_sha256": hashlib.sha256(source.encode()).hexdigest(), "source_markdown": source})
            path = root / "units.jsonl"
            path.write_text("".join(json.dumps(unit) + "\n" for unit in units))
            barrier = threading.Barrier(2)
            counts = {"a-1": 0, "b-1": 0}

            def request(prompt: str) -> str:
                unit_id = "a-1" if "⟦UNIT:a-1:START⟧" in prompt else "b-1"
                counts[unit_id] += 1
                if counts[unit_id] == 1:
                    barrier.wait(timeout=2)
                if unit_id == "a-1" and counts[unit_id] == 1:
                    return "broken"
                return f"⟦UNIT:{unit_id}:START⟧\n中文译文。\n⟦UNIT:{unit_id}:END⟧"

            report = translate_units(path, root / "out.jsonl", request=request, concurrency=2, retries=2)

            self.assertEqual(report["batch_count"], 2)
            self.assertEqual(counts, {"a-1": 2, "b-1": 1})

    def test_persistent_failure_does_not_write_output(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = "Long English source sentence."
            unit = {"id": "c-1", "chapter_id": "c", "sequence": 1, "source_sha256": hashlib.sha256(source.encode()).hexdigest(), "source_markdown": source}
            path = root / "units.jsonl"; path.write_text(json.dumps(unit) + "\n")
            output = root / "out.jsonl"

            with self.assertRaises(SemanticTranslationError):
                translate_units(path, output, request=lambda _: "invalid", retries=2)
            self.assertFalse(output.exists())

    def test_structurally_bad_batch_is_split_without_losing_unit_order(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            units = []
            for sequence in (1, 2):
                source = f"Long English source sentence {sequence}."
                units.append({"id": f"c-{sequence}", "chapter_id": "c", "sequence": sequence, "source_sha256": hashlib.sha256(source.encode()).hexdigest(), "source_markdown": source})
            path = root / "units.jsonl"
            path.write_text("".join(json.dumps(unit) + "\n" for unit in units))
            calls = []

            def request(prompt: str) -> str:
                calls.append(prompt)
                if "⟦UNIT:c-1:START⟧" in prompt and "⟦UNIT:c-2:START⟧" in prompt:
                    return "malformed combined response"
                unit_id = "c-1" if "⟦UNIT:c-1:START⟧" in prompt else "c-2"
                return f"⟦UNIT:{unit_id}:START⟧\n中文译文。\n⟦UNIT:{unit_id}:END⟧"

            report = translate_units(path, root / "out.jsonl", request=request, retries=3)
            rows = [
                json.loads(line)
                for line in (root / "out.jsonl")
                .read_text(encoding="utf-8")
                .splitlines()
            ]

            self.assertEqual(report["unit_count"], 2)
            self.assertEqual([row["id"] for row in rows], ["c-1", "c-2"])
            self.assertEqual(len(calls), 3)
            self.assertEqual(report["model_requests"], 3)
            self.assertEqual(report["retry_requests"], 0)
            self.assertEqual(report["split_batches"], 1)

    def test_legacy_descendant_caches_resume_without_parent_requests(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            units = []
            for sequence in range(1, 5):
                source = f"A complete English source sentence {sequence}."
                units.append({"id": f"c-{sequence}", "chapter_id": "c", "sequence": sequence, "source_sha256": hashlib.sha256(source.encode()).hexdigest(), "source_markdown": source})
            path = root / "units.jsonl"
            path.write_text("".join(json.dumps(unit) + "\n" for unit in units))

            def request(prompt: str) -> str:
                unit_id = next(unit["id"] for unit in units if f"⟦UNIT:{unit['id']}:START⟧" in prompt)
                return f"⟦UNIT:{unit_id}:START⟧\n完整的中文译文。\n⟦UNIT:{unit_id}:END⟧"

            translate_units(path, root / "before.jsonl", cache_dir=root / "cache", request=request, max_chars=1)
            no_request = MagicMock(side_effect=AssertionError("cached units must not call the model"))
            report = translate_units(path, root / "after.jsonl", cache_dir=root / "cache", request=no_request)
            no_request.assert_not_called()
            self.assertEqual((root / "before.jsonl").read_bytes(), (root / "after.jsonl").read_bytes())
            self.assertEqual(report["model_requests"], 0)
            self.assertEqual(report["cache_hits"], 1)

            # A changed source hash invalidates only its own leaf cache.
            units[-1]["source_markdown"] += " More context."
            units[-1]["source_sha256"] = hashlib.sha256(units[-1]["source_markdown"].encode()).hexdigest()
            path.write_text("".join(json.dumps(unit) + "\n" for unit in units))
            one_request = MagicMock(wraps=request)
            report = translate_units(path, root / "changed.jsonl", cache_dir=root / "cache", request=one_request)
            self.assertEqual(report["model_requests"], 1)
            self.assertIn("⟦UNIT:c-4:START⟧", one_request.call_args.args[0])

    def test_interrupted_split_resumes_only_missing_child(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            units = []
            for sequence in (1, 2):
                source = f"A complete English source sentence {sequence}."
                units.append({"id": f"c-{sequence}", "chapter_id": "c", "sequence": sequence, "source_sha256": hashlib.sha256(source.encode()).hexdigest(), "source_markdown": source})
            path = root / "units.jsonl"
            path.write_text("".join(json.dumps(unit) + "\n" for unit in units))

            def request(prompt: str) -> str:
                if prompt.count(":START⟧") > 1:
                    return "broken combined response"
                if "⟦UNIT:c-2:START⟧" in prompt:
                    raise SemanticRequestError("service unavailable", retryable=False)
                return "⟦UNIT:c-1:START⟧\n完整的中文译文。\n⟦UNIT:c-1:END⟧"

            with self.assertRaisesRegex(SemanticRequestError, "service unavailable"):
                translate_units(path, root / "out.jsonl", cache_dir=root / "cache", request=request)
            self.assertFalse((root / "out.jsonl").exists())
            resume = MagicMock(return_value="⟦UNIT:c-2:START⟧\n第二段中文译文。\n⟦UNIT:c-2:END⟧")
            report = translate_units(path, root / "out.jsonl", cache_dir=root / "cache", request=resume)
            self.assertEqual(report["model_requests"], 1)
            self.assertNotIn("⟦UNIT:c-1:START⟧", resume.call_args.args[0])

    def test_transport_failures_do_not_expand_into_split_requests(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            units = []
            for sequence in (1, 2):
                source = f"English source sentence {sequence}."
                units.append({"id": f"c-{sequence}", "chapter_id": "c", "sequence": sequence, "source_sha256": hashlib.sha256(source.encode()).hexdigest(), "source_markdown": source})
            path = root / "units.jsonl"
            path.write_text("".join(json.dumps(unit) + "\n" for unit in units))
            request = MagicMock(side_effect=SemanticRequestError("connection failed"))
            with patch("translation.semantic_translation_runner.time.sleep"):
                with self.assertRaisesRegex(SemanticTranslationError, "after 3 attempts"):
                    translate_units(path, root / "out.jsonl", request=request, retries=3)
            self.assertEqual(request.call_count, 3)
            self.assertFalse((root / "out.jsonl").exists())

    def test_permanent_http_error_fails_once_without_splitting(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = "A complete English sentence."
            unit = {"id": "c-1", "chapter_id": "c", "sequence": 1, "source_sha256": hashlib.sha256(source.encode()).hexdigest(), "source_markdown": source}
            path = root / "units.jsonl"
            path.write_text(json.dumps(unit) + "\n")
            request = _deepseek_request(api_key="local", base_url="http://localhost/v1", model="test", timeout=1)
            failure = urllib.error.HTTPError("http://localhost/v1", 400, "bad request", {}, io.BytesIO(b"invalid token budget"))
            with patch("urllib.request.urlopen", side_effect=failure) as http:
                with self.assertRaisesRegex(SemanticRequestError, "HTTP 400"):
                    translate_units(path, root / "out.jsonl", request=request)
            self.assertEqual(http.call_count, 1)

    def test_token_limit_finish_is_rejected_even_with_complete_markers(self) -> None:
        response = MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps({"choices": [{"finish_reason": "length", "message": {"content": "⟦UNIT:c-1:START⟧\n中文译文。\n⟦UNIT:c-1:END⟧"}}]}).encode()
        request = _deepseek_request(api_key="local", base_url="http://localhost/v1", model="test", timeout=1)
        with patch("urllib.request.urlopen", return_value=response):
            with self.assertRaisesRegex(SemanticResponseTruncatedError, "finish_reason=length"):
                request("source")

    def test_changed_marker_order_is_rejected(self) -> None:
        protected, tokens = protect_tokens("A[^a] B[^b]")
        self.assertIn("SEMANTIC_TOKEN", protected)
        with self.assertRaises(SemanticTranslationError):
            restore_tokens("⟦SEMANTIC_TOKEN_0001⟧ ⟦SEMANTIC_TOKEN_0000⟧", tokens)

    def test_source_as_translation_is_rejected_before_cache_write(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = "A complete English sentence must be translated."
            unit = {
                "id": "c-1",
                "chapter_id": "c",
                "sequence": 1,
                "source_sha256": hashlib.sha256(source.encode()).hexdigest(),
                "source_markdown": source,
            }
            units = root / "units.jsonl"
            units.write_text(json.dumps(unit) + "\n", encoding="utf-8")

            with self.assertRaisesRegex(SemanticTranslationError, "unchanged source"):
                translate_units(
                    units,
                    root / "translated.jsonl",
                    cache_dir=root / "cache",
                    request=lambda _: (
                        "⟦UNIT:c-1:START⟧\n"
                        f"{source}\n"
                        "⟦UNIT:c-1:END⟧"
                    ),
                    retries=1,
                )

            self.assertFalse((root / "translated.jsonl").exists())
            self.assertFalse((root / "cache").exists())

    def test_cache_write_failure_after_valid_response_is_not_retried(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = "A complete English sentence."
            unit = {
                "id": "c-1",
                "chapter_id": "c",
                "sequence": 1,
                "source_sha256": hashlib.sha256(source.encode()).hexdigest(),
                "source_markdown": source,
            }
            units = root / "units.jsonl"
            units.write_text(json.dumps(unit) + "\n", encoding="utf-8")
            request = MagicMock(return_value="⟦UNIT:c-1:START⟧\n完整的中文译文。\n⟦UNIT:c-1:END⟧")

            with patch(
                "translation.semantic_translation_runner._atomic_text",
                side_effect=PermissionError("cache is read-only"),
            ):
                with self.assertRaisesRegex(PermissionError, "cache is read-only"):
                    translate_units(
                        units,
                        root / "out.jsonl",
                        cache_dir=root / "cache",
                        request=request,
                        retries=3,
                    )

            self.assertEqual(request.call_count, 1)

    def test_internal_parse_assertion_propagates_without_retry(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = "A complete English sentence."
            unit = {
                "id": "c-1",
                "chapter_id": "c",
                "sequence": 1,
                "source_sha256": hashlib.sha256(source.encode()).hexdigest(),
                "source_markdown": source,
            }
            units = root / "units.jsonl"
            units.write_text(json.dumps(unit) + "\n", encoding="utf-8")
            request = MagicMock(return_value="unused")

            with patch(
                "translation.semantic_translation_runner._parse_batch",
                side_effect=AssertionError("internal invariant"),
            ):
                with self.assertRaisesRegex(AssertionError, "internal invariant"):
                    translate_units(units, root / "out.jsonl", request=request, retries=3)

            self.assertEqual(request.call_count, 1)

    def test_cache_identity_includes_provider_endpoint_and_prompt_settings(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = "A complete English sentence."
            unit = {
                "id": "c-1",
                "chapter_id": "c",
                "sequence": 1,
                "source_sha256": hashlib.sha256(source.encode()).hexdigest(),
                "source_markdown": source,
            }
            units = root / "units.jsonl"
            units.write_text(json.dumps(unit) + "\n", encoding="utf-8")

            translate_units(
                units,
                root / "one.jsonl",
                provider="provider-a",
                base_url="https://one.example/v1",
                prompt_profile="academic-v1",
                thinking="disabled",
                temperature=0.0,
            )
            translate_units(
                units,
                root / "two.jsonl",
                provider="provider-a",
                base_url="https://two.example/v1",
                prompt_profile="academic-v2",
                thinking="enabled",
                temperature=0.2,
            )
            one = json.loads((root / "one.jsonl").read_text(encoding="utf-8"))
            two = json.loads((root / "two.jsonl").read_text(encoding="utf-8"))

            self.assertNotEqual(one["cache_key"], two["cache_key"])


if __name__ == "__main__":
    unittest.main()
