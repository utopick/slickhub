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
    def test_hub_image_contains_remote_task_validation(self) -> None:
        dockerfile = (ROOT / 'deploy/central-hub/Dockerfile').read_text()
        self.assertIn('COPY core/domain/remote_tasks.py /app/core/domain/remote_tasks.py', dockerfile)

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

    def test_native_repair_preserves_config_and_repairs_hub_references(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "hermes-data"
            home.mkdir()
            config = home / "config.yaml"
            config.write_text(
                '{"plugins":{"disabled":["basic"]},"mcp_servers":{"slickhub_swarm":{"url":"http://127.0.0.1:8765/mcp","headers":{}}},"route":"http://localhost:8765/v1","key":"${WIZZA_API_KEY}"}',
                encoding="utf-8",
            )
            hindsight = home / "hindsight/config.json"
            hindsight.parent.mkdir()
            hindsight.write_text('{"url":"http://127.0.0.1:8765"}', encoding="utf-8")
            package = root / "stubs/hermes_cli"
            package.mkdir(parents=True)
            (package / "__init__.py").write_text("", encoding="utf-8")
            (package / "config.py").write_text(
                "import json, os\nfrom pathlib import Path\np=Path(os.environ['HERMES_HOME'])/'config.yaml'\ndef load_config(): return json.loads(p.read_text())\ndef save_config(c): p.write_text(json.dumps(c))\n",
                encoding="utf-8",
            )
            plugins = root / "stubs/hermes_cli/plugins_cmd.py"
            plugins.write_text(
                "def ensure_basic_auth_plugin_enabled_in_config(c):\n c['plugins']['disabled'] = [x for x in c['plugins']['disabled'] if x != 'basic']\n return True\n",
                encoding="utf-8",
            )
            env = dict(os.environ, HERMES_HOME=str(home), HUB_API_KEY="private-key-value", PYTHONPATH=str(root / "stubs"))
            helper = ROOT / "deploy/central-hub/repair-hermes.py"
            result = subprocess.run(["python3", str(helper)], capture_output=True, text=True, env=env, check=True)
            repaired = __import__("json").loads(config.read_text(encoding="utf-8"))
            self.assertEqual(repaired["plugins"]["disabled"], [])
            self.assertEqual(repaired["mcp_servers"]["slickhub_swarm"]["headers"]["Authorization"], "Bearer ${HUB_API_KEY}")
            self.assertIn("slickhub-hub:8765", repaired["route"])
            self.assertIn("WIZZA_API_KEY=private-key-value", (home / ".env").read_text(encoding="utf-8"))
            self.assertEqual((home / ".env").stat().st_mode & 0o777, 0o600)
            self.assertIn("slickhub-hub:8765", hindsight.read_text(encoding="utf-8"))
            self.assertTrue(list(home.glob("config.yaml.before-repair-*")))
            self.assertNotIn("private-key-value", result.stdout + result.stderr)

    def test_remote_update_uses_fixed_command_and_rejects_shell_text(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            capture = Path(td) / "ssh-args"
            fakebin = Path(td) / "bin"
            fakebin.mkdir()
            ssh = fakebin / "ssh"
            ssh.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$@\" > '{capture}'\n", encoding="utf-8")
            ssh.chmod(0o755)
            env = dict(os.environ, PATH=f"{fakebin}:{os.environ['PATH']}")
            subprocess.run([str(DEPLOY), "--remote-update", "ops@mac-mini.local"], env=env, check=True)
            args = capture.read_text(encoding="utf-8")
            self.assertIn("ops@mac-mini.local", args)
            self.assertIn("git pull --rebase", args)
            self.assertNotIn("wizza", args.lower())
            invalid = subprocess.run([str(DEPLOY), "--remote-update", "ops@host;touch /tmp/pwned"], env=env, capture_output=True, text=True)
            self.assertNotEqual(invalid.returncode, 0)

    def test_macos_power_change_requires_explicit_flag(self) -> None:
        source = SETUP.read_text(encoding="utf-8")
        self.assertIn("--enable-wake", source)
        self.assertIn('if [ "$ENABLE_WAKE" -eq 1 ]; then', source)
        self.assertIn("sudo pmset -a autorestart 1 womp 1", source)
        self.assertIn("plistlib.dump", source)
        self.assertIn("launchctl bootstrap", source)


if __name__ == "__main__":
    unittest.main()
