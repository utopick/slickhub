"""Stdlib checks for deploy/setup scripts; never starts Docker or changes a host."""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy/central-hub/deploy.sh"
SETUP = ROOT / "setup/setup.sh"


class DeploymentScriptTests(unittest.TestCase):
    def test_shell_syntax(self) -> None:
        for path in (DEPLOY, ROOT / "deploy/central-hub/migrate-hermes.sh", SETUP):
            with self.subTest(path=path):
                subprocess.run(["bash", "-n", str(path)], check=True)

    def test_help_is_non_destructive_and_does_not_print_secrets(self) -> None:
        result = subprocess.run([str(DEPLOY), "--help"], capture_output=True, text=True, check=True)
        self.assertIn("--doctor", result.stdout)
        self.assertNotIn("HUB_API_KEY=", result.stdout)

    def test_doctor_reports_actionable_hermes_problems_without_reading_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target = root / "deploy/central-hub"
            (target / "hermes-data").mkdir(parents=True)
            shutil.copy2(DEPLOY, target / "deploy.sh")
            (target / ".env").write_text("HUB_API_KEY=secret-value\nHUB_NODE_TOKEN=node-secret\n", encoding="utf-8")
            (target / "hermes-data/config.yaml").write_text(
                'url: "http://127.0.0.1:8765/mcp"\nkey: ${WIZZA_API_KEY}\npath: C:\\\\Users\\\\old\\\\data\n',
                encoding="utf-8",
            )
            fakebin = root / "bin"
            fakebin.mkdir()
            docker = fakebin / "docker"
            docker.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            docker.chmod(0o755)
            env = dict(os.environ, PATH=f"{fakebin}:{os.environ['PATH']}")
            result = subprocess.run([str(target / "deploy.sh"), "--doctor"], capture_output=True, text=True, env=env, check=True)
            combined = result.stdout + result.stderr
            self.assertIn("WIZZA_API_KEY", combined)
            self.assertIn("internal URL", combined)
            self.assertIn("Windows paths", combined)
            self.assertNotIn("secret-value", combined)
            self.assertNotIn("node-secret", combined)

    def test_macos_power_change_requires_explicit_flag(self) -> None:
        source = SETUP.read_text(encoding="utf-8")
        self.assertIn("--enable-wake", source)
        self.assertIn('if [ "$ENABLE_WAKE" -eq 1 ]; then', source)
        self.assertIn("sudo pmset -a autorestart 1", source)


if __name__ == "__main__":
    unittest.main()
