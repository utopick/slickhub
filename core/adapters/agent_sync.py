"""Outbound/background adapter for dynamic Pi & Hermes agent synchronization."""
from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any

from core.ports.swarm_mcp_port import AgentSyncPort


def upsert_hermes_mcp_server(
    text: str,
    *,
    server_name: str = "slickhub_swarm",
    url: str,
    timeout: int = 120,
    headers: dict[str, str] | None = None,
) -> str:
    """Insert or update `mcp_servers.<server_name>` in Hermes config.yaml cleanly."""
    lines = text.splitlines()
    entry_lines = [
        f"  {server_name}:",
        f'    url: "{url}"',
        f"    timeout: {int(timeout)}",
    ]
    if headers is not None:
        entry_lines.append("    headers:")
        entry_lines.extend(f"      {json.dumps(str(k))}: {json.dumps(str(v))}" for k, v in headers.items())

    # Locate top-level mcp_servers: section if it exists
    sec_start: int | None = None
    sec_end: int = len(lines)
    for idx, raw in enumerate(lines):
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if indent == 0:
            if sec_start is not None:
                sec_end = idx
                break
            if re.match(r"^mcp_servers:\s*(?:#.*)?$", stripped):
                sec_start = idx

    if sec_start is None:
        base = text.rstrip("\n")
        prefix = f"{base}\n\n" if base else ""
        return prefix + "\n".join(["mcp_servers:", *entry_lines]) + "\n"

    # Replace existing <server_name>: block inside mcp_servers:, or append to it
    child_start: int | None = None
    child_end: int = sec_end
    child_indent: int | None = None
    for idx in range(sec_start + 1, sec_end):
        raw = lines[idx]
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if child_indent is None or indent <= child_indent:
            child_indent = indent
            if child_start is not None:
                child_end = idx
                break
            if re.match(rf"^['\"]?{re.escape(server_name)}['\"]?:\s*(?:#.*)?$", stripped):
                child_start = idx

    if child_start is not None:
        # A topology sync must not silently remove a user's authentication headers.
        if headers is None:
            in_headers = False
            for raw in lines[child_start + 1:child_end]:
                stripped = raw.strip()
                indent = len(raw) - len(raw.lstrip(" "))
                if indent == 4:
                    in_headers = bool(re.match(r"^headers:", stripped))
                if in_headers:
                    entry_lines.append(raw)
        new_lines = lines[:child_start] + entry_lines + lines[child_end:]
    else:
        new_lines = lines[:sec_end] + entry_lines + lines[sec_end:]

    return "\n".join(new_lines) + "\n"


def upsert_pi_mcp_server(
    mcp_json_path: Path,
    *,
    server_name: str = "slickhub-swarm",
    url: str,
    headers: dict[str, str] | None = None,
) -> None:
    """Insert or update `<server_name>` inside Pi's ~/.pi/agent/mcp.json."""
    doc: dict[str, Any] = {"mcpServers": {}}
    if mcp_json_path.exists():
        try:
            loaded = json.loads(mcp_json_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                doc = loaded
        except Exception:
            pass
    servers = doc.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        servers = {}
        doc["mcpServers"] = servers
    existing = servers.get(server_name)
    entry = dict(existing) if isinstance(existing, dict) else {}
    entry["url"] = url
    if headers is not None:
        entry["headers"] = {str(k): str(v) for k, v in headers.items()}
    servers[server_name] = entry
    mcp_json_path.parent.mkdir(parents=True, exist_ok=True)
    mcp_json_path.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


async def swarm_autosync_loop(
    sync_port: AgentSyncPort,
    *,
    interval_s: float = 8.0,
) -> None:
    """Watch swarm topology and auto-sync proxy-configured agents when nodes/models change."""
    last_sig: str | None = None
    await asyncio.sleep(3.0)
    while True:
        try:
            sig = await sync_port.current_topology_signature()
            if last_sig is None:
                last_sig = sig
            elif sig != last_sig:
                last_sig = sig
                await sync_port.sync_active_agents()
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        await asyncio.sleep(interval_s)
