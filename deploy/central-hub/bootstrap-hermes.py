#!/opt/hermes/.venv/bin/python
"""Create a secure first-run Hermes config using Hermes' own config and auth APIs."""
from __future__ import annotations

import json
import os
import secrets
import sys
from pathlib import Path


home = Path(os.environ.get("HERMES_HOME", "/opt/data"))
config_path = home / "config.yaml"

if config_path.exists():
    if os.environ.get("HERMES_BOOTSTRAP_ONLY") == "1":
        raise SystemExit("Refusing bootstrap: config.yaml already exists")
else:
    existing = list(home.iterdir()) if home.is_dir() else []
    if existing:
        raise SystemExit("Hermes data exists without config.yaml; refusing clean bootstrap over possible migrated data")
    username = os.environ.get("HERMES_BOOTSTRAP_USERNAME", "").strip() or "admin"
    password = os.environ.get("HERMES_BOOTSTRAP_PASSWORD", "")
    generated_password = not password
    if generated_password:
        password = secrets.token_urlsafe(24)
    from hermes_cli.config import load_config, save_config
    from hermes_cli.plugins_cmd import ensure_basic_auth_plugin_enabled_in_config
    from plugins.dashboard_auth.basic import hash_password

    config = load_config()
    config.setdefault("webapp", {}).update({"enabled": True, "host": "0.0.0.0", "port": 9120})
    dashboard = config.setdefault("dashboard", {}).setdefault("basic_auth", {})
    dashboard.update({"username": username, "password_hash": hash_password(password), "password": ""})
    if not dashboard.get("secret"):
        dashboard["secret"] = secrets.token_urlsafe(48)
    ensure_basic_auth_plugin_enabled_in_config(config)
    config.setdefault("providers", {}).setdefault("slickhub", {
        "name": "SlickHub Central Hub",
        "base_url": "http://slickhub-hub:8765/v1",
        "key_env": "OPENAI_API_KEY",
        "transport": "chat_completions",
        "models": {},
    })
    config["model"] = {
        "provider": "custom:slickhub", "base_url": "http://slickhub-hub:8765/v1",
        "default": os.environ.get("SLICKHUB_DEFAULT_MODEL", ""),
    }
    config.setdefault("mcp_servers", {}).setdefault("slickhub_swarm", {
        "url": "http://slickhub-hub:8765/mcp",
        "headers": {"Authorization": "Bearer ${HUB_API_KEY}"},
    })
    home.mkdir(parents=True, exist_ok=True)
    # The first-run directory is expected to be empty. Restrict its owner/mode for Hermes.
    if os.geteuid() == 0:
        try:
            os.chown(home, 10000, 10000)
        except OSError as exc:
            raise SystemExit(f"Could not set Hermes data directory ownership: {exc}") from exc
        os.chmod(home, 0o700)
    save_config(config)
    if os.geteuid() == 0:
        os.chown(config_path, 10000, 10000)
    os.chmod(config_path, 0o600)
    if generated_password:
        credentials = home / "bootstrap-credentials.json"
        fd = os.open(credentials, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump({"username": username, "password": password}, stream)
        if os.geteuid() == 0:
            os.chown(credentials, 10000, 10000)
        print("Hermes first-run credentials were saved privately in /opt/data/bootstrap-credentials.json; no password is printed.", flush=True)

# Credentials are bootstrap-only. Do not pass them to Hermes' long-running gateway.
os.environ.pop("HERMES_BOOTSTRAP_USERNAME", None)
os.environ.pop("HERMES_BOOTSTRAP_PASSWORD", None)
if os.environ.get("HERMES_BOOTSTRAP_ONLY") == "1":
    raise SystemExit(0)
os.environ.pop("HERMES_BOOTSTRAP_ONLY", None)
os.execv("/opt/hermes/docker/entrypoint-dispatch.sh", ["/opt/hermes/docker/entrypoint-dispatch.sh", *sys.argv[1:]])
