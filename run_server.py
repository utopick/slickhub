"""Entrypoint CLI de SlickHub para modo headless (servidor) y sidecar de Tauri.

Ejemplos:
    uv run python run_server.py --headless
    uv run python run_server.py --headless --host 0.0.0.0 --port 8765
    uv run python run_server.py --open-browser
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import socket
import subprocess
import sys
import threading
import webbrowser
from pathlib import Path


def _default_data_dir() -> Path:
    """Persistent user data directory when running as a frozen PyInstaller binary."""
    if os.name == "nt":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / "SlickHub"
    if platform.system() == "Darwin":
        return Path.home() / "Library" / "Application Support" / "SlickHub"
    xdg = os.environ.get("XDG_DATA_HOME")
    return (Path(xdg) if xdg else Path.home() / ".local" / "share") / "slickhub"


if getattr(sys, "frozen", False) and not os.environ.get("HUB_DATA_DIR"):
    _data_dir = _default_data_dir()
    (_data_dir / "config").mkdir(parents=True, exist_ok=True)
    (_data_dir / "db").mkdir(parents=True, exist_ok=True)
    os.environ["HUB_DATA_DIR"] = str(_data_dir)

def _configure_frozen_streams() -> None:
    """Windowless PyInstaller launchers have no stdout/stderr; logging still needs streams."""
    if not getattr(sys, 'frozen', False) or (sys.stdout is not None and sys.stderr is not None):
        return
    log_dir = Path(os.environ.get('HUB_DATA_DIR') or _default_data_dir()) / 'logs'
    log_dir.mkdir(parents=True, exist_ok=True)
    stream = (log_dir / 'sidecar.log').open('a', encoding='utf-8', buffering=1)
    if sys.stdout is None:
        sys.stdout = stream
    if sys.stderr is None:
        sys.stderr = stream


_configure_frozen_streams()

# Evita que nvidia-smi / powershell / cmd abran ventanas negras flash al correr
# como sidecar compilado con PyInstaller --noconsole en Windows.
if os.name == "nt" and not getattr(subprocess.Popen, "_slickhub_no_window", False):
    _orig_popen = subprocess.Popen
    _CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    _CREATE_NEW_CONSOLE = getattr(subprocess, "CREATE_NEW_CONSOLE", 0x00000010)
    _DETACHED_PROCESS = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)

    class _NoWindowPopen(_orig_popen):  # type: ignore[misc,valid-type]
        _slickhub_no_window = True

        def __init__(self, *args, **kwargs):
            flags = int(kwargs.get("creationflags") or 0)
            if not (flags & (_CREATE_NEW_CONSOLE | _DETACHED_PROCESS)):
                kwargs["creationflags"] = flags | _CREATE_NO_WINDOW
            super().__init__(*args, **kwargs)

    subprocess.Popen = _NoWindowPopen  # type: ignore[misc]

from core.adapters.os._posix import ALLOWED_HUB_HOSTS, normalize_hub_host

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("HUB_DATA_DIR") or BASE_DIR).expanduser()
CONFIG_PATH = DATA_DIR / "config" / "config.json"


def _load_network_defaults() -> tuple[str, int]:
    """Read hub_host and hub_port from config/config.json with safe defaults."""
    host = "127.0.0.1"
    port = 8765
    try:
        if CONFIG_PATH.is_file():
            cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(cfg, dict):
                raw_host = str(cfg.get("hub_host") or "").strip()
                if raw_host in ALLOWED_HUB_HOSTS:
                    host = raw_host
                raw_port = cfg.get("hub_port")
                if raw_port is not None:
                    p = int(raw_port)
                    if 1024 <= p <= 65535:
                        port = p
    except Exception:
        pass
    env_host = (os.environ.get("HUB_HOST") or "").strip()
    if env_host in ALLOWED_HUB_HOSTS and host == "127.0.0.1":
        host = normalize_hub_host(env_host)
    env_port = os.environ.get("HUB_PORT")
    if env_port and port == 8765:
        try:
            p = int(env_port)
            if 1024 <= p <= 65535:
                port = p
        except ValueError:
            pass
    return host, port


def _detect_lan_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    cfg_host, cfg_port = _load_network_defaults()
    parser = argparse.ArgumentParser(description="SlickHub server launcher (headless or Tauri sidecar)")
    parser.add_argument("--headless", action="store_true", help="Ejecuta solo el servidor HTTP sin GUI ni navegador.")
    parser.add_argument("--host", default=cfg_host, choices=list(ALLOWED_HUB_HOSTS), help=f"Interfaz de escucha (por defecto: {cfg_host}).")
    parser.add_argument("--port", type=int, default=cfg_port, help=f"Puerto HTTP (por defecto: {cfg_port}).")
    parser.add_argument("--open-browser", action="store_true", help="Abre la UI en el navegador tras arrancar.")
    parser.add_argument("--reload", action="store_true", help="Activa recarga automática en desarrollo.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    host = normalize_hub_host(args.host)
    port = int(args.port)
    if not (1024 <= port <= 65535):
        raise SystemExit(f"Puerto inválido: {port} (usa 1024–65535).")

    os.environ["HUB_HOST"] = host
    os.environ["HUB_PORT"] = str(port)

    local_url = f"http://127.0.0.1:{port}"
    mode = "headless" if args.headless else "server"
    print(f"[SlickHub] Modo: {mode} · Escuchando en {host}:{port}")
    print(f"[SlickHub] Local: {local_url}")
    if host == "0.0.0.0":
        print(f"[SlickHub] LAN:   http://{_detect_lan_ip()}:{port}")

    if args.open_browser and not args.headless:
        def _open() -> None:
            threading.Event().wait(1.2)
            webbrowser.open(local_url)
        threading.Thread(target=_open, daemon=True).start()

    import uvicorn
    uvicorn.run("server:app", host=host, port=port, reload=bool(args.reload))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
