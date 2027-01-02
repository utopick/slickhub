"""Safely repair known Hermes-to-Hub wiring using Hermes' native config writer."""
from __future__ import annotations

import os
import shutil
import time
from pathlib import Path

from hermes_cli.config import load_config, save_config
from hermes_cli.plugins_cmd import ensure_basic_auth_plugin_enabled_in_config

home = Path(os.environ.get("HERMES_HOME", "/opt/data"))
path = home / "config.yaml"
if not path.is_file():
    raise SystemExit("No Hermes config.yaml; repair will not create or replace a migrated config")
backup = path.with_name(f"config.yaml.before-repair-{time.time_ns()}")
shutil.copy2(path, backup)
config = load_config()

def rewrite(value):
    if isinstance(value, str):
        return value.replace("http://127.0.0.1:8765", "http://slickhub-hub:8765").replace(
            "http://localhost:8765", "http://slickhub-hub:8765")
    if isinstance(value, list):
        return [rewrite(item) for item in value]
    if isinstance(value, dict):
        return {key: rewrite(item) for key, item in value.items()}
    return value

config = rewrite(config)
ensure_basic_auth_plugin_enabled_in_config(config)
providers = config.setdefault("providers", {})
if not isinstance(providers, dict):
    raise SystemExit("Hermes providers config is not a mapping; refusing repair")
providers.setdefault("slickhub", {
    "base_url": "http://slickhub-hub:8765/v1",
    "key_env": "OPENAI_API_KEY", "transport": "chat_completions", "models": {},
})
mcp_servers = config.setdefault("mcp_servers", {})
if not isinstance(mcp_servers, dict):
    raise SystemExit("Hermes mcp_servers config is not a mapping; refusing repair")
mcp = mcp_servers.setdefault("slickhub_swarm", {
    "url": "http://slickhub-hub:8765/mcp", "headers": {},
})
if isinstance(mcp, dict):
    mcp.setdefault("url", "http://slickhub-hub:8765/mcp")
    if not isinstance(mcp.get("headers"), dict):
        mcp["headers"] = {}
    if os.environ.get("HUB_API_KEY"):
        mcp["headers"]["Authorization"] = "Bearer ${HUB_API_KEY}"
save_config(config)

def strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from strings(item)

hub_key = os.environ.get("HUB_API_KEY", "")
env_path = home / ".env"
if hub_key and any("WIZZA_API_KEY" in item for item in strings(config)):
    if env_path.exists():
        shutil.copy2(env_path, env_path.with_name(f".env.before-repair-{time.time_ns()}"))
    lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
    found = False
    output = []
    for line in lines:
        if line.startswith("WIZZA_API_KEY="):
            output.append("WIZZA_API_KEY=" + hub_key)
            found = True
        else:
            output.append(line)
    if not found:
        output.append("WIZZA_API_KEY=" + hub_key)
    env_path.write_text("\n".join(output) + "\n", encoding="utf-8")
    env_path.chmod(0o600)

hindsight = home / "hindsight" / "config.json"
if hindsight.is_file():
    text = hindsight.read_text(encoding="utf-8")
    fixed = text.replace("http://127.0.0.1:8765", "http://slickhub-hub:8765").replace(
        "http://localhost:8765", "http://slickhub-hub:8765")
    if fixed != text:
        side_backup = hindsight.with_name(hindsight.name + f".before-repair-{time.time_ns()}")
        shutil.copy2(hindsight, side_backup)
        hindsight.write_text(fixed, encoding="utf-8")
print("Hermes config repaired using native config writer; backup: " + backup.name)
