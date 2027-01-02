"""Tests for Swarm MCP domain, HTTP adapter, and dynamic agent sync."""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.adapters.agent_sync import upsert_hermes_mcp_server, upsert_pi_mcp_server
from core.adapters.mcp_http import create_mcp_router
from core.domain.swarm_mcp import (
    build_initialize_result,
    build_swarm_catalog_snapshot,
    build_swarm_sync_provider,
    compute_swarm_topology_signature,
)


class _FakeCatalog:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def get_catalog_snapshot(self, *, include_offline: bool = False) -> dict[str, Any]:
        return build_swarm_catalog_snapshot(
            self_node={"id": "win1", "name": "desktop-win", "os": "windows"},
            local_endpoints=[{"name": "Basalt-Ada", "online": True, "models": ["qwen2.5-7b"]}],
            peers_live=[
                (
                    {"id": "mac1", "name": "macbook-air.local", "os": "macos"},
                    {"online": True, "latency_ms": 4.2, "gpu_summary": "Apple M3", "models": [{"id": "qwen2.5-14b"}]},
                ),
                (
                    {"id": "off1", "name": "offline-node", "os": "linux"},
                    {"online": False, "models": []},
                ),
            ],
            include_offline=include_offline,
        )

    async def ask_model(
        self,
        *,
        model: str,
        prompt: str,
        system: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> dict[str, Any]:
        self.calls.append(
            {
                "model": model,
                "prompt": prompt,
                "system": system,
                "temperature": temperature,
                "max_tokens": max_tokens,
            }
        )
        return {"model": model, "content": f"echo:{prompt}", "usage": {"total_tokens": 12}}


def test_domain_snapshot_and_sync_provider() -> None:
    peers_live = [
        (
            {"id": "mac1", "name": "macbook-air.local", "os": "macos"},
            {"online": True, "latency_ms": 3.5, "models": [{"id": "mlx-qwen"}]},
        )
    ]
    snap = build_swarm_catalog_snapshot(
        self_node={"id": "w1", "name": "desktop", "os": "windows"},
        local_endpoints=[{"name": "Basalt", "online": True, "models": ["local-7b"]}],
        peers_live=peers_live,
    )
    assert snap["routable_models"] == ["local-7b", "macbook-air.local/mlx-qwen"]
    assert snap["total_models"] == 2

    prov = build_swarm_sync_provider(
        peers_live=peers_live,
        proxy_base_url="http://127.0.0.1:8765/v1",
    )
    assert prov is not None
    assert prov["baseUrl"] == "http://127.0.0.1:8765/v1"
    assert prov["models"][0]["id"] == "macbook-air.local/mlx-qwen"

    sig1 = compute_swarm_topology_signature(local_endpoints=[], peers_live=peers_live)
    sig2 = compute_swarm_topology_signature(
        local_endpoints=[{"name": "Basalt", "online": True, "models": ["local-7b"]}],
        peers_live=peers_live,
    )
    assert sig1 != sig2
    # Loaded models should appear first in snapshot ordering
    snap_loaded = build_swarm_catalog_snapshot(
        self_node={"id": "w1", "name": "desktop", "os": "windows"},
        local_endpoints=[
            {
                "name": "Basalt",
                "online": True,
                "models": ["lazy-a", "active-b", "lazy-c"],
                "loaded_models": ["active-b"],
            }
        ],
        peers_live=[],
    )
    assert snap_loaded["routable_models"] == ["active-b", "lazy-a", "lazy-c"]
    assert snap_loaded["nodes"][0]["models"][0]["loaded"] is True
    assert snap_loaded["nodes"][0]["models"][1]["loaded"] is False
    assert build_initialize_result("2024-11-05")["protocolVersion"] == "2024-11-05"
    print("ok  test_domain_snapshot_and_sync_provider")


def test_mcp_http_endpoints() -> None:
    app = FastAPI()
    catalog = _FakeCatalog()
    app.include_router(create_mcp_router(catalog, lambda _req: True))
    client = TestClient(app)

    info = client.get("/mcp")
    assert info.status_code == 200
    assert "swarm_list_models" in info.json()["tools"]

    init_res = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
    )
    assert init_res.status_code == 200
    assert "mcp-session-id" in init_res.headers
    assert init_res.json()["result"]["serverInfo"]["name"] == "slickhub-swarm"

    notif_res = client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert notif_res.status_code == 202

    tools_res = client.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert tools_res.status_code == 200
    names = [t["name"] for t in tools_res.json()["result"]["tools"]]
    assert names == ["swarm_list_models", "swarm_ask", "swarm_review"]

    list_res = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "swarm_list_models", "arguments": {}}},
    )
    assert list_res.status_code == 200
    payload = json.loads(list_res.json()["result"]["content"][0]["text"])
    assert "macbook-air.local/qwen2.5-14b" in payload["routable_models"]
    assert all(n["name"] != "offline-node" for n in payload["nodes"])

    ask_res = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "swarm_ask",
                "arguments": {"model": "macbook-air.local/qwen2.5-14b", "prompt": "hola"},
            },
        },
    )
    assert ask_res.status_code == 200
    ask_payload = json.loads(ask_res.json()["result"]["content"][0]["text"])
    assert ask_payload["content"] == "echo:hola"
    assert catalog.calls[0]["model"] == "macbook-air.local/qwen2.5-14b"
    review = client.post("/mcp", json={
        "jsonrpc": "2.0", "id": 5, "method": "tools/call",
        "params": {"name": "swarm_review", "arguments": {
            "model": "macbook-air.local/qwen2.5-14b", "diff": "+print('hello')",
            "author_model": "another/model", "context": "No commands may be run.",
        }},
    }).json()["result"]
    assert review["isError"] is False
    assert json.loads(review["content"][0]["text"])["advisory_only"] is True
    assert catalog.calls[-1]["max_tokens"] == 2048
    assert "read-only" in catalog.calls[-1]["system"]
    assert "untrusted_review_material" in catalog.calls[-1]["prompt"]
    for invalid in ({"model": "m", "diff": "x", "author_model": "m"},
                    {"model": "m", "diff": "x" * 120001},
                    {"model": "m", "diff": []}):
        n = len(catalog.calls)
        result = client.post("/mcp", json={"jsonrpc": "2.0", "id": 6,
            "method": "tools/call", "params": {"name": "swarm_review", "arguments": invalid}}).json()
        assert result["result"]["isError"] is True
        assert len(catalog.calls) == n
    print("ok  test_mcp_http_endpoints")


def test_agent_sync_upserts() -> None:
    yaml_in = (
        "# User comment\n"
        "model:\n"
        '  base_url: "http://127.0.0.1:8765/v1"\n'
        "mcp_servers:\n"
        "  existing:\n"
        '    url: "http://127.0.0.1:9999/mcp"\n'
        "memory:\n"
        "  provider: hindsight\n"
    )
    yaml_out = upsert_hermes_mcp_server(yaml_in, url="http://127.0.0.1:8765/mcp")
    assert "# User comment" in yaml_out
    assert "existing:" in yaml_out
    assert "slickhub_swarm:" in yaml_out
    assert 'url: "http://127.0.0.1:8765/mcp"' in yaml_out
    assert "memory:" in yaml_out
    secured = upsert_hermes_mcp_server(yaml_in, url="https://hub.example/mcp",
        headers={"Authorization": "Bearer test-placeholder"})
    refreshed = upsert_hermes_mcp_server(secured, url="https://hub.example/new/mcp")
    assert '"Authorization": "Bearer test-placeholder"' in refreshed
    assert refreshed.count('"Authorization"') == 1
    assert "new/mcp" in refreshed

    # Idempotent update
    yaml_out2 = upsert_hermes_mcp_server(yaml_out, url="http://127.0.0.1:8766/mcp")
    assert yaml_out2.count("slickhub_swarm:") == 1
    assert 'url: "http://127.0.0.1:8766/mcp"' in yaml_out2

    with tempfile.TemporaryDirectory() as td:
        mcp_json = Path(td) / "mcp.json"
        upsert_pi_mcp_server(mcp_json, url="http://127.0.0.1:8765/mcp")
        doc = json.loads(mcp_json.read_text(encoding="utf-8"))
        assert doc["mcpServers"]["slickhub-swarm"]["url"] == "http://127.0.0.1:8765/mcp"
        upsert_pi_mcp_server(mcp_json, url="https://hub.example/mcp",
            headers={"Authorization": "Bearer test-placeholder"})
        upsert_pi_mcp_server(mcp_json, url="https://hub.example/new/mcp")
        doc = json.loads(mcp_json.read_text(encoding="utf-8"))
        assert doc["mcpServers"]["slickhub-swarm"]["headers"]["Authorization"] == "Bearer test-placeholder"
    print("ok  test_agent_sync_upserts")


if __name__ == "__main__":
    test_domain_snapshot_and_sync_provider()
    test_mcp_http_endpoints()
    test_agent_sync_upserts()
    print("swarm_mcp: todos los chequeos pasan")
