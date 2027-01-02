import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_updater_configuration_fails_closed_without_trusted_key() -> None:
    config = json.loads((ROOT / "src-tauri/tauri.conf.json").read_text())
    updater = config["plugins"]["updater"]
    assert updater["pubkey"] == ""
    assert updater["endpoints"] == [
        "https://github.com/utopick/slickhub/releases/latest/download/latest.json"
    ]
    assert updater["windows"]["installMode"] == "passive"
    assert updater["requireSignedVersion"] is True


def test_signed_updater_requires_secret_and_real_public_key() -> None:
    build = (ROOT / "src-tauri/build.rs").read_text()
    main = (ROOT / "src-tauri/src/main.rs").read_text()
    workflow = (ROOT / ".github/workflows/release.yml").read_text()

    assert 'TAURI_SIGNING_PRIVATE_KEY' in build
    assert 'plugins/updater/pubkey' in build
    assert 'if private_key_present && configured_pubkey' in build
    assert '#[cfg(slickhub_signed_updater)]' in main
    assert 'check_and_install_update(app.clone())' in main
    assert "steps.updater.outputs.enabled == 'true'" in workflow
    assert "steps.updater.outputs.enabled != 'true'" in workflow
    assert 'secrets.TAURI_SIGNING_PRIVATE_KEY' in workflow
    assert 'TAURI_SIGNING_PRIVATE_KEY' not in workflow.split('Build & publish unsigned Tauri installers')[1]


def test_docs_disclose_unsigned_release_and_manual_key_prerequisite() -> None:
    docs = (ROOT / "docs/updater.md").read_text()
    assert 'no unsigned update fallback' in docs
    assert 'TAURI_SIGNING_PRIVATE_KEY' in docs
    assert 'trusted public key' in docs
    assert 'fail-closed' in docs
