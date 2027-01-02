# Tauri signed updater

SlickHub has a fail-closed Tauri updater scaffold. Normal development builds and release installers still build without a signing secret, but they do not register the updater plugin, expose a working update command, or claim to be production-update-ready. There is no unsigned update fallback.

The release workflow uses the Tauri updater endpoint at `https://github.com/utopick/slickhub/releases/latest/download/latest.json`. When signing is enabled, `tauri-action` signs the platform update artifacts and publishes the manifest and signatures alongside the installers. The tray command **Buscar e instalar actualización firmada** checks the manifest, verifies the signed update through `tauri-plugin-updater`, installs it, and restarts SlickHub. This is a user-initiated operation.

## Enabling signed updates

The trusted public key is deliberately empty in `src-tauri/tauri.conf.json`. Do not fill it with a sample key, generate a one-off key in CI, or use a key that is not paired with the long-lived release signing key. A trusted public key must come from the actual Tauri updater keypair intended for SlickHub. The maintainer must first securely establish that keypair and verify its public half; only then should the public key be set at `/plugins/updater/pubkey`.

After that, add the matching private-key contents as the GitHub Actions secret `TAURI_SIGNING_PRIVATE_KEY`. If the private key is password-protected, set `TAURI_SIGNING_PRIVATE_KEY_PASSWORD` too. The workflow never prints these values. The build script registers the signed updater only when both the private-key secret and a non-empty public key are present. Until those prerequisites are met, release builds stay unsigned and the tray update item is disabled. A private-key secret without a trusted public key is not enough to enable updates.

The workflow creates draft releases, so an operator must review and publish a signed release before the `/latest/download/latest.json` endpoint can serve it. Do not publish a release built with updater signing disabled as an updater-ready production release.

## Validation

Run `uv run pytest -q tests/test_tauri_updater.py` to check the configuration, release gating, and Rust registration invariants. `cargo check --manifest-path src-tauri/Cargo.toml` checks the Tauri source; it does not build the PyInstaller sidecar or produce installers. A real update round-trip still requires the maintainer's trusted signing keypair and a published release.
