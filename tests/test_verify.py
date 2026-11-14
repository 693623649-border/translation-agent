from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from orchestration.verify import run_verification


class VerifyTests(unittest.TestCase):
    def test_quick_verification_reports_each_gate(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            def fake_run(command, **kwargs):
                return subprocess.CompletedProcess(command, 0, "ok\n", "")

            with patch("orchestration.verify.subprocess.run", side_effect=fake_run):
                report = run_verification(root, include_tests=False)

        self.assertEqual(report["status"], "passed")
        self.assertEqual(
            [step["name"] for step in report["steps"]],
            ["repository_guard", "compile"],
        )
        self.assertTrue(all(step["returncode"] == 0 for step in report["steps"]))

    def test_failed_step_fails_the_verification(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            def fake_run(command, **kwargs):
                code = 1 if "orchestration.repository_guard" in command else 0
                return subprocess.CompletedProcess(command, code, "", "guard failed\n")

            with patch("orchestration.verify.subprocess.run", side_effect=fake_run):
                report = run_verification(root, include_tests=False)

        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["steps"][0]["stderr_tail"], "guard failed\n")


if __name__ == "__main__":
    unittest.main()
