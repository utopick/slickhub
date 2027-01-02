use std::{env, fs, path::Path};

fn main() {
    println!("cargo:rustc-check-cfg=cfg(slickhub_signed_updater)");
    println!("cargo:rerun-if-env-changed=TAURI_SIGNING_PRIVATE_KEY");
    println!("cargo:rerun-if-changed=tauri.conf.json");

    let config_path = Path::new("tauri.conf.json");
    let configured_pubkey = fs::read_to_string(config_path)
        .ok()
        .and_then(|contents| serde_json::from_str::<serde_json::Value>(&contents).ok())
        .and_then(|config| {
            config
                .pointer("/plugins/updater/pubkey")?
                .as_str()
                .map(str::to_owned)
        })
        .is_some_and(|key| !key.trim().is_empty());
    let private_key_present =
        env::var_os("TAURI_SIGNING_PRIVATE_KEY").is_some_and(|key| !key.is_empty());

    if private_key_present && configured_pubkey {
        println!("cargo:rustc-cfg=slickhub_signed_updater");
    } else {
        println!("cargo:warning=Signed updater disabled: both TAURI_SIGNING_PRIVATE_KEY and a real plugins.updater.pubkey are required");
    }

    tauri_build::build()
}
