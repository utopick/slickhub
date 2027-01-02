"""Coverage for node UI wiring that does not launch engines or contact services."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import server  # noqa: E402



def test_remote_inference_switch_is_persisted_and_backward_compatible() -> None:
    state: dict[str, Any] = {"swarm_mode": "adhoc", "central_hub_url": "", "central_hub_token": ""}

    async def run() -> None:
        import httpx
        with patch.object(server, "load_config", side_effect=lambda: dict(state)), \
             patch.object(server, "save_config", side_effect=lambda cfg: state.update(cfg)), \
             patch.object(server._CENTRAL_HUB_CLIENT, "restart", return_value=None):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://127.0.0.1") as client:
                before = await client.get("/api/swarm/mode")
                assert before.status_code == 200
                assert before.json()["central_hub_inference_enabled"] is True
                saved = await client.post("/api/swarm/mode", json={
                    "swarm_mode": "hub",
                    "central_hub_url": "ws://hub.example:8765/ws/node",
                    "central_hub_inference_enabled": False,
                })
                assert saved.status_code == 200
                assert saved.json()["central_hub_inference_enabled"] is False
                assert state["central_hub_inference_enabled"] is False
                invalid = await client.post("/api/swarm/mode", json={
                    "swarm_mode": "hub", "central_hub_inference_enabled": "false",
                })
                assert invalid.status_code == 400

    asyncio.run(run())


def test_remote_inference_switch_is_exposed_to_hub_client_config() -> None:
    with patch.object(server, "load_config", return_value={"swarm_mode": "hub"}):
        cfg = server._get_swarm_mode_cfg()
        assert cfg["central_hub_inference_enabled"] is True
    with patch.object(server, "load_config", return_value={
        "swarm_mode": "hub", "central_hub_inference_enabled": False,
        "proxy_guard": {"enabled": False, "mode": "block", "patterns": ["test"]},
    }):
        cfg = server._get_swarm_mode_cfg()
        assert cfg["central_hub_inference_enabled"] is False
        assert cfg["central_hub_allow_legacy_unsigned"] is False
        assert cfg["proxy_guard"]["enabled"] is False
        assert cfg["proxy_guard"]["mode"] == "block"
        assert cfg["proxy_guard"]["patterns"] == ["test"]


if __name__ == "__main__":
    for test_name, test in sorted(globals().copy().items()):
        if test_name.startswith("test_") and callable(test):
            test()
            print(f"ok  {test_name}")
