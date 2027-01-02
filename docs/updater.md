# Tauri signed updater

SlickHub's updater is fail-closed. Development builds and release installers built without a signing secret keep updater artifacts and the updater plugin disabled. There is no unsigned update fallback.

The release workflow uses the Tauri updater endpoint at `https://github.com/utopick/slickhub/releases/latest/download/latest.json`. When signing is enabled, `tauri-action` signs the platform update artifacts and publishes the manifest and signatures alongside the installers. The tray command checks the manifest, verifies the update through `tauri-plugin-updater`, installs it, and restarts SlickHub. This is a user-initiated operation. Tray labels follow the system locale and are shown in English or Spanish.

## Enabling signed updates

The only manual setup is adding the long-lived Tauri updater private key contents as the GitHub Actions secret `TAURI_SIGNING_PRIVATE_KEY`. If the key is password-protected, also set `TAURI_SIGNING_PRIVATE_KEY_PASSWORD`. The workflow uses a small Rust helper built against minisign to decode the same base64 key format used by Tauri CLI, decrypt it if needed, and derive its public key. It writes that public key into the build configuration in the runner before enabling updater artifacts; no public key needs to be copied into the repository. The helper prints only the derived public key and emits a generic error if parsing or decryption fails. If a signing secret is present but invalid, the step fails and does not fall back to an unsigned build. If the secret is absent, updater signing remains disabled.

Use a stable, protected production key and limit access to the release workflow. The workflow creates draft releases, so an operator must review and publish a signed release before the `/latest/download/latest.json` endpoint can serve it. Do not publish a release built with updater signing disabled as an updater-ready production release.

## Validation

Run `python3 -m unittest tests/test_tauri_updater.py` to check configuration, workflow gating, and the fixture key's sign/verify round trip. Run `cargo check --manifest-path src-tauri/Cargo.toml` to check the Tauri source; it does not build the PyInstaller sidecar or produce installers. A real signed release integration test is unavailable without the maintainer's production key and release environment; no production key is generated or stored by these tests.
