from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from orchestration.env import load_env_file, load_project_env


class EnvLoaderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_loads_bom_export_quotes_and_keeps_existing_values(self) -> None:
        path = self.root / ".env"
        path.write_text(
            "\ufeff# comment\n"
            "export FRESH_VALUE=\"from export\"\n"
            "QUOTED_VALUE='single quoted'\n"
            "KEEP_VALUE=ignored\n"
            "not a key=ignored\n"
            "NO_EQUALS\n",
            encoding="utf-8",
        )
        old = os.environ.get("KEEP_VALUE")
        os.environ["KEEP_VALUE"] = "existing"
        self.addCleanup(self._restore, "KEEP_VALUE", old)
        self.addCleanup(os.environ.pop, "FRESH_VALUE", None)
        self.addCleanup(os.environ.pop, "QUOTED_VALUE", None)

        load_env_file(path)

        self.assertEqual(os.environ["FRESH_VALUE"], "from export")
        self.assertEqual(os.environ["QUOTED_VALUE"], "single quoted")
        self.assertEqual(os.environ["KEEP_VALUE"], "existing")
        self.assertNotIn("not a key", os.environ)

    def test_project_env_loads_only_once_per_path(self) -> None:
        path = self.root / ".env"
        path.write_text("PROJECT_VALUE=first\n", encoding="utf-8")
        self.addCleanup(os.environ.pop, "PROJECT_VALUE", None)

        load_project_env(self.root)
        path.write_text("PROJECT_VALUE=second\n", encoding="utf-8")
        load_project_env(self.root)

        self.assertEqual(os.environ["PROJECT_VALUE"], "first")

    def test_plugin_entrypoints_import_the_shared_project_loader(self) -> None:
        root = Path(__file__).resolve().parents[1]
        for relative in (
            "tools/kb_qa_plugin/kb_qa.py",
            "tools/kb_ingest_plugin/kb_ingest.py",
        ):
            with self.subTest(relative=relative):
                source = (root / relative).read_text(encoding="utf-8")
                self.assertIn(
                    "from orchestration.env import load_project_env",
                    source,
                )
                self.assertNotIn("def load_project_env", source)

    @staticmethod
    def _restore(key: str, value: str | None) -> None:
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


if __name__ == "__main__":
    unittest.main()
