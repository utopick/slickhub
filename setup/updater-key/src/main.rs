use base64::{engine::general_purpose::STANDARD, Engine as _};
use minisign::{PublicKey, SecretKeyBox};
use std::{
    env,
    io::{self, Write},
};

fn public_key(
    private_key: &str,
    password: Option<String>,
) -> Result<String, Box<dyn std::error::Error>> {
    let decoded = STANDARD.decode(private_key.trim())?;
    let boxed = std::str::from_utf8(&decoded)?;
    let boxed = SecretKeyBox::from_string(boxed)?;
    let secret = match boxed.clone().into_unencrypted_secret_key() {
        Ok(secret) => secret,
        Err(_) => boxed.into_secret_key(Some(password.unwrap_or_default()))?,
    };
    let public = PublicKey::from_secret_key(&secret)?;
    Ok(STANDARD.encode(public.to_box()?.to_string()))
}

fn main() {
    let result = env::var("TAURI_SIGNING_PRIVATE_KEY")
        .map_err(|_| "TAURI_SIGNING_PRIVATE_KEY is missing".into())
        .and_then(|private| {
            public_key(
                &private,
                env::var("TAURI_SIGNING_PRIVATE_KEY_PASSWORD").ok(),
            )
        });
    match result {
        Ok(key) => {
            // stdout contains only the derived public key, suitable for tauri.conf.json.
            println!("{key}");
        }
        Err(_) => {
            let _ = writeln!(
                io::stderr(),
                "Unable to derive Tauri updater public key from configured signing secret."
            );
            std::process::exit(1);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use minisign::{sign, verify, KeyPair};
    use std::io::Cursor;

    #[test]
    fn derived_public_key_verifies_signature() {
        let pair = KeyPair::generate_unencrypted_keypair(minisign::KeyAlgorithm::Ed25519).unwrap();
        let private = STANDARD.encode(pair.sk.to_box(None).unwrap().to_string());
        let derived = public_key(&private, None).unwrap();
        let decoded = STANDARD.decode(derived).unwrap();
        let public_box =
            minisign::PublicKeyBox::from_string(std::str::from_utf8(&decoded).unwrap()).unwrap();
        let public = PublicKey::from_box(public_box).unwrap();
        let payload = b"temporary updater fixture";
        let signature = sign(Some(&pair.pk), &pair.sk, Cursor::new(payload), None, None).unwrap();
        verify(
            &public,
            &signature,
            Cursor::new(payload),
            true,
            false,
            false,
        )
        .unwrap();
    }

    #[test]
    fn malformed_secret_is_rejected() {
        assert!(public_key("not base64", None).is_err());
        assert!(public_key("", None).is_err());
    }
}
