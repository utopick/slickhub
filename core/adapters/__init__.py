"""Adapters layer.

Inbound adapters:
  - FastAPI HTTP/SSE routes in `server.py`
  - Web UI in `static/index.html`
  - Windows systray launcher in `setup/start-tray.ps1`

Outbound adapters:
  - Local inference engines (Basalt-Ada, Basalt-Ampere, QEngine, Wizza, llama-server, Ollama, Unsloth, MLX)
  - Swarm LAN peer discovery & pairing (`swarm.py`)
  - Pirate Face (BitTorrent) & HuggingFace HTTP downloads (`server.py`)
  - SQLite telemetry (`telemetry.db`) & JSON config (`config.json`, `downloads.json`)
"""
