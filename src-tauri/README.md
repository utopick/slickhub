# SlickHub Desktop (Tauri v2) + Modo Headless

Esqueleto para empaquetar SlickHub como app nativa (`.app`/`.dmg` en macOS, `.exe`/`.msi` en Windows) con **el mismo backend Python (`server.py`)** como *sidecar*, manteniendo el **modo headless** para servidores.

## 1. Modo Headless (sin Tauri, funciona hoy)

Ejecuta solo el servidor HTTP y accede desde cualquier navegador:

```bash
# Usa hub_host / hub_port de config/config.json (default seguro: 127.0.0.1:8765)
uv run python run_server.py --headless

# Forzar LAN para Swarm o acceso remoto
uv run python run_server.py --headless --host 0.0.0.0 --port 8765

# Abrir automáticamente en el navegador
uv run python run_server.py --open-browser
```

## 2. Compilar Desktop con Tauri v2 (cuando instales Rust)

Requisitos:
- Rust (`rustup`) + `@tauri-apps/cli` (`npm i -D @tauri-apps/cli` o `cargo install tauri-cli`).
- Binario del sidecar `slickhub-server` generado con PyInstaller/Nuitka en `src-tauri/binaries/slickhub-server-<target-triple>[.exe]`.
- Clave pública de `tauri-plugin-updater` configurada en `src-tauri/tauri.conf.json` (y URL real de `<OWNER>/<REPO>` en `releases/latest/download/latest.json`).
- Iconos en `src-tauri/icons/` (generables con `tauri icon static/slickhub-logo.png`).

Comandos:
```bash
cargo tauri dev
cargo tauri build
```

## 3. Releases automáticas (GitHub Actions)

Configurar un workflow con matriz `macos-latest` (Apple Silicon) + `windows-latest` que:
1. Empaquete el sidecar `run_server.py` → `slickhub-server`.
2. Ejecute `tauri build` con la clave de firma del updater.
3. Publique los instaladores (`.dmg`/`.app`, `.exe`/`.msi`), el binario headless y `latest.json` en la Release de GitHub.
