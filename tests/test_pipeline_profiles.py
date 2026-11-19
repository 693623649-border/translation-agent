import re
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from orchestration.pipeline_profiles import ModelProfile, PipelineProfiles, load_pipeline_profiles
from ingestion.book_pipeline import (
    TRANSLATION_PROMPT_VERSION,
    build_parser,
    build_proofread_client,
    build_translation_client,
    resolve_translation_api_key,
    resolve_translation_identity,
)


class PipelineProfileTests(unittest.TestCase):
    def test_project_translation_profile_routes_to_local_magpie(self) -> None:
        config_path = Path(__file__).resolve().parents[1] / "pipeline.toml"
        loaded = load_pipeline_profiles(config_path)
        translation = loaded.for_stage("translation")
        assert translation is not None
        self.assertEqual(translation.name, "grok_magpie")
        self.assertEqual(translation.provider, "local")
        self.assertEqual(translation.thinking, "omit")
        self.assertEqual(translation.model, "cursor/grok-4.7@500k")
        self.assertEqual(translation.reasoning_effort, "low")
        self.assertEqual(translation.base_url, "http://127.0.0.1:3425/v1")
        self.assertEqual(loaded.proofread_profile, "grok_magpie")
        self.assertEqual(loaded.for_stage("proofread"), translation)
        # The offline vLLM profile stays in the file as a one-line fallback.
        self.assertEqual(loaded.get("local_llm").base_url, "http://127.0.0.1:8010/v1")
        self.assertEqual(loaded.ocr_profile, "paddleocr_local")
        self.assertEqual(loaded.toc_profile, "")
        self.assertNotIn("glm_vision", loaded.profiles)
        self.assertNotIn("glm_toc", loaded.profiles)
        ocr = loaded.for_stage("ocr")
        assert ocr is not None
        self.assertEqual(ocr.adapter, "paddleocr-local")
        self.assertEqual(ocr.model, "PP-OCRv6-medium")
        flash = loaded.get("deepseek_flash")
        self.assertEqual(flash.provider, "deepseek")
        self.assertEqual(flash.thinking, "enabled")

    def test_magpie_clients_send_configured_reasoning_effort(self) -> None:
        config_path = Path(__file__).resolve().parents[1] / "pipeline.toml"
        loaded = load_pipeline_profiles(config_path)
        args = build_parser().parse_args(["book.pdf"])
        for stage, build_client in (
            ("translation", build_translation_client),
            ("proofread", build_proofread_client),
        ):
            with self.subTest(stage=stage), patch.dict("os.environ", {}, clear=True):
                options = {
                    "glm_api_base": "https://unused.example.invalid",
                    "profile": loaded.for_stage(stage),
                }
                client = build_client(args, **options)
                assert client is not None
                response = {"choices": [{"message": {"content": "ok"}}]}
                with patch.object(client, "_post", return_value=response) as post:
                    self.assertEqual(client.chat_text("sample", system="system"), "ok")
                endpoint, payload = post.call_args.args
                self.assertEqual(endpoint, "chat/completions")
                self.assertEqual(payload["model"], "cursor/grok-4.7@500k")
                self.assertEqual(payload["reasoning_effort"], "low")
                self.assertNotIn("thinking", payload)
                self.assertEqual(
                    client.model_identity(
                        target_language=args.target_language,
                        prompt_version=TRANSLATION_PROMPT_VERSION,
                    ),
                    resolve_translation_identity(args, **options),
                )

    def test_example_config_defaults_to_deepseek_flash(self) -> None:
        config_path = Path(__file__).resolve().parents[1] / "pipeline.example.toml"
        loaded = load_pipeline_profiles(config_path)

        self.assertEqual(loaded.translation_profile, "deepseek_flash")
        self.assertEqual(loaded.proofread_profile, "deepseek_flash")
        self.assertEqual(loaded.ocr_profile, "paddleocr_local")
        self.assertEqual(loaded.toc_profile, "")
        self.assertNotIn("glm_vision", loaded.profiles)
        self.assertNotIn("glm_toc", loaded.profiles)
        self.assertEqual(
            loaded.for_stage("proofread").name,
            "deepseek_flash",
        )
        translation = loaded.for_stage("translation")
        assert translation is not None
        # Kept in lockstep with the committed deepseek_flash model rename.
        self.assertEqual(translation.model, "deepseek-flash")
        self.assertEqual(loaded.get("deepseek_pro").model, "deepseek-v4-pro")
        self.assertEqual(loaded.schema_version, 1)

    def test_profile_schema_rejects_unknown_fields_and_versions(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "pipeline.toml"
            path.write_text(
                "schema_version=1\n"
                "[profiles.model]\n"
                "adapter='openai-chat'\nprovider='test'\nmodel='x'\n"
                "tempertaure=0\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "unknown fields.*tempertaure"):
                load_pipeline_profiles(path)

            path.write_text("schema_version=2\n[profiles]\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "schema_version=2"):
                load_pipeline_profiles(path)

    def test_raw_secret_is_rejected_as_credential_environment_name(self) -> None:
        with self.assertRaisesRegex(ValueError, "environment variable name"):
            ModelProfile(
                name="unsafe",
                adapter="coding-plan-mcp",
                provider="zhipu",
                model="glm-4.6v",
                credential_env="raw.secret-value",
            )

    def test_profile_credential_does_not_fall_back_to_another_provider_key(self) -> None:
        profile = ModelProfile(
            name="custom",
            adapter="openai-chat",
            provider="custom",
            base_url="https://gateway.example.invalid",
            model="custom-model",
            credential_env="CUSTOM_TRANSLATION_KEY",
        )
        args = build_parser().parse_args(["book.pdf"])
        with patch.dict(
            "os.environ",
            {
                "GLM_CODING_API_KEY": "must-not-be-reused",
                "DEEPSEEK_API_KEY": "must-not-be-reused-either",
            },
            clear=True,
        ):
            self.assertEqual(resolve_translation_api_key(args, profile), "")

    def test_deepseek_client_preserves_profile_adapter_identity(self) -> None:
        profile = ModelProfile(
            name="deepseek-compatible",
            adapter="glm-chat",
            provider="deepseek",
            base_url="https://gateway.example.invalid",
            model="deepseek-v4-pro",
            credential_env="CUSTOM_DEEPSEEK_KEY",
        )
        args = build_parser().parse_args(["book.pdf"])
        with patch.dict(
            "os.environ",
            {"CUSTOM_DEEPSEEK_KEY": "unit-test-key"},
            clear=True,
        ):
            client = build_translation_client(
                args,
                glm_api_base="https://unused.example.invalid",
                profile=profile,
            )
        assert client is not None
        identity = client.model_identity(
            target_language="简体中文",
            prompt_version=TRANSLATION_PROMPT_VERSION,
        )
        self.assertEqual(identity.adapter, "glm-chat")

    def test_loads_model_profiles_and_pipeline_stage_selection(self) -> None:
        config = """
[profiles.glm_vision]
adapter = "coding-plan-mcp"
provider = "zhipu"
base_url = "https://open.bigmodel.cn/api/coding/paas/v4"
model = "glm-4.6v-vision-mcp"
credential_env = "GLM_TEST_API_KEY"
timeout = 180
concurrency = 4
thinking = "omit"
reading_direction = "vertical"

[profiles.glm_toc]
adapter = "openai-chat"
provider = "zhipu"
base_url = "https://open.bigmodel.cn/api/coding/paas/v4"
model = "glm-5.2"
credential_env = "GLM_TEST_API_KEY"
timeout = 120
concurrency = 2
thinking = "disabled"

[profiles.deepseek_pro]
adapter = "openai-chat"
provider = "deepseek"
base_url = "https://api.deepseek.com"
model = "deepseek-v4-pro"
credential_env = "DEEPSEEK_TEST_API_KEY"
timeout = 240
concurrency = 16
thinking = "disabled"

[pipeline]
ocr_profile = "glm_vision"
toc_profile = "glm_toc"
translation_profile = "deepseek_pro"
"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "pipeline.toml"
            path.write_text(config, encoding="utf-8")
            loaded = load_pipeline_profiles(path)

        self.assertIsInstance(loaded, PipelineProfiles)
        self.assertEqual(loaded.ocr_profile, "glm_vision")
        self.assertEqual(loaded.toc_profile, "glm_toc")
        self.assertEqual(loaded.translation_profile, "deepseek_pro")

        translation = loaded.for_stage("translation")
        self.assertIsInstance(translation, ModelProfile)
        assert translation is not None
        self.assertEqual(translation.name, "deepseek_pro")
        self.assertEqual(translation.adapter, "openai-chat")
        self.assertEqual(translation.provider, "deepseek")
        self.assertEqual(translation.base_url, "https://api.deepseek.com")
        self.assertEqual(translation.model, "deepseek-v4-pro")
        self.assertEqual(translation.credential_env, "DEEPSEEK_TEST_API_KEY")
        self.assertEqual(translation.timeout, 240)
        self.assertEqual(translation.concurrency, 16)
        self.assertEqual(translation.thinking, "disabled")
        self.assertEqual(loaded.for_stage("ocr"), loaded.get("glm_vision"))
        self.assertEqual(loaded.get("glm_vision").reading_direction, "vertical")
        self.assertEqual(loaded.for_stage("toc"), loaded.get("glm_toc"))
        self.assertEqual(
            loaded.for_stage("proofread"),
            loaded.get("deepseek_pro"),
        )

    def test_credential_is_resolved_from_environment_and_redacted(self) -> None:
        profile = ModelProfile(
            name="translation",
            adapter="openai-chat",
            provider="deepseek",
            base_url="https://api.deepseek.com",
            model="deepseek-v4-pro",
            credential_env="PIPELINE_PROFILE_TEST_TOKEN",
        )
        fake_secret = "unit-test-secret-value"

        with patch.dict(
            "os.environ",
            {"PIPELINE_PROFILE_TEST_TOKEN": fake_secret},
            clear=True,
        ):
            credential = profile.resolve_credential()

        self.assertEqual(credential.get_secret_value(), fake_secret)
        self.assertNotIn(fake_secret, repr(credential))
        self.assertNotIn(fake_secret, str(credential))
        self.assertNotIn(fake_secret, repr(profile))

    def test_model_identity_fingerprint_tracks_cache_relevant_inputs_only(self) -> None:
        fake_secret = "another-unit-test-secret"
        profile = ModelProfile(
            name="translation",
            adapter="openai-chat",
            provider="deepseek",
            base_url="https://api.deepseek.com",
            model="deepseek-v4-pro",
            credential_env="PIPELINE_PROFILE_TEST_TOKEN",
        )
        identity = profile.identity(
            target_language="简体中文",
            prompt_version="translation-v2",
        )
        fingerprint = identity.fingerprint

        self.assertRegex(fingerprint, re.compile(r"^[0-9a-f]{64}$"))
        self.assertNotIn("PIPELINE_PROFILE_TEST_TOKEN", fingerprint)
        with patch.dict(
            "os.environ",
            {"PIPELINE_PROFILE_TEST_TOKEN": fake_secret},
            clear=True,
        ):
            profile.resolve_credential()
        self.assertNotIn(fake_secret, fingerprint)
        self.assertNotIn(fake_secret, repr(identity))
        for changed in (
            replace(identity, model="deepseek-v4-flash"),
            replace(identity, base_url="https://gateway.example.invalid/deepseek"),
            replace(identity, target_language="繁体中文"),
            replace(identity, prompt_version="translation-v3"),
            replace(identity, thinking="enabled"),
        ):
            self.assertNotEqual(changed.fingerprint, fingerprint)


if __name__ == "__main__":
    unittest.main()
