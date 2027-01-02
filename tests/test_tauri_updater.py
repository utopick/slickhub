import json
import os
import tempfile
import subprocess
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class TauriUpdaterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.build_dir = tempfile.TemporaryDirectory(prefix="slickhub-updater-tests-")
        cls.env = os.environ | {"CARGO_TARGET_DIR": cls.build_dir.name}

    @classmethod
    def tearDownClass(cls) -> None:
        cls.build_dir.cleanup()

    def test_updater_configuration_defaults_disabled_without_secret(self) -> None:
        config = json.loads((ROOT / "src-tauri/tauri.conf.json").read_text())
        updater = config["plugins"]["updater"]
        self.assertEqual(updater["pubkey"], "")
        self.assertFalse(config["bundle"]["createUpdaterArtifacts"])
        self.assertEqual(updater["endpoints"], [
            "https://github.com/utopick/slickhub/releases/latest/download/latest.json"
        ])
        self.assertEqual(updater["windows"]["installMode"], "passive")
        self.assertNotIn("requireSignedVersion", updater)

    def test_workflow_derives_key_before_gate_and_rejects_bad_secret(self) -> None:
        workflow = (ROOT / ".github/workflows/release.yml").read_text()
        helper = (ROOT / "setup/updater-key/src/main.rs").read_text()
        self.assertLess(workflow.index('cargo run --quiet --locked --manifest-path setup/updater-key/Cargo.toml'), workflow.index('echo "enabled=true"'))
        self.assertIn(".bundle.createUpdaterArtifacts = true", workflow)
        self.assertIn(".bundle.createUpdaterArtifacts = false", workflow)
        self.assertIn("PublicKey::from_secret_key(&secret)", helper)
        self.assertIn('println!("{key}")', helper)
        self.assertIn("Err(_) =>", helper)

    def test_helper_fixture_sign_verify(self) -> None:
        subprocess.run(
            ["cargo", "test", "--locked", "--manifest-path", "setup/updater-key/Cargo.toml"],
            cwd=ROOT,
            env=self.env,
            check=True,
        )

    def test_malformed_configured_secret_fails_closed(self) -> None:
        import os

        env = self.env | {"TAURI_SIGNING_PRIVATE_KEY": "invalid-fixture"}
        result = subprocess.run(
            ["cargo", "run", "--quiet", "--locked", "--manifest-path", "setup/updater-key/Cargo.toml"],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertNotIn("invalid-fixture", result.stderr)

    def test_docs_explain_only_secret_is_manual(self) -> None:
        docs = (ROOT / "docs/updater.md").read_text()
        self.assertIn("TAURI_SIGNING_PRIVATE_KEY", docs)
        self.assertIn("derived", docs)
        self.assertIn("no unsigned update fallback", docs)


if __name__ == "__main__":
    unittest.main()
