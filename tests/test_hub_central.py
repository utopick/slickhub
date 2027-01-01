"""Chequeos end-to-end del Hub Central (hub_central.py). Run: uv run python tests/test_hub_central.py"""
import asyncio
import os
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

os.environ["HUB_NODE_TOKEN"] = "node-secret-test"
os.environ["HUB_API_KEY"] = "api-secret-test"

from fastapi.testclient import TestClient  # noqa: E402
import hub_central  # noqa: E402

AUTH = {"Authorization": "Bearer api-secret-test"}


def test_health_and_auth() -> None:
    client = TestClient(hub_central.app)
    r = client.get("/health")
    assert r.status_code == 200 and r.json()["ok"] is True
    assert client.get("/api/nodes").status_code == 401
    assert client.get("/v1/models").status_code == 401
    assert client.get("/api/nodes", headers=AUTH).status_code == 200


def test_ws_node_auth_reject_and_register() -> None:
    client = TestClient(hub_central.app)

    # Worker con token malo -> rechazado
    with client.websocket_connect("/ws/node") as bad_ws:
        bad_ws.send_json({"type": "register", "token": "wrong", "node_id": "bad1", "name": "evil", "os": "linux"})
        try:
            bad_ws.receive_json()
            assert False, "should have closed"
        except Exception:
            pass

    # Worker legítimo conectado hacia fuera
    with client.websocket_connect("/ws/node") as ws:
        ws.send_json({
            "type": "register",
            "token": "node-secret-test",
            "node_id": "win1",
            "name": "win-rtx",
            "os": "windows",
            "models": [{"id": "qwen4-35b", "loaded": True}],
            "gpu": {"name": "RTX 4070 Ti", "vram_gb": 12},
        })
        ack = ws.receive_json()
        assert ack["type"] == "registered" and ack["ok"] is True

        ws.send_json({"type": "ping"})
        assert ws.receive_json()["type"] == "pong"

        nodes = client.get("/api/nodes", headers=AUTH).json()
        assert nodes["count"] == 1 and nodes["nodes"][0]["name"] == "win-rtx"
        models = client.get("/v1/models", headers=AUTH).json()
        assert any(m["id"] == "win-rtx/qwen4-35b" for m in models["data"])

    assert client.get("/api/nodes", headers=AUTH).json()["count"] == 0


def test_resolve_and_relay_dispatch() -> None:
    class _FakeWS:
        def __init__(self) -> None:
            self.sent: list[dict[str, Any]] = []

        async def send_json(self, payload: dict[str, Any]) -> None:
            self.sent.append(payload)
            if payload.get("type") == "infer":
                q = hub_central._pending.get(payload["req_id"])
                assert q is not None
                await q.put({
                    "type": "infer_result",
                    "req_id": payload["req_id"],
                    "data": {"choices": [{"message": {"content": "hola desde worker"}}]},
                })

    async def _run() -> None:
        fake = _FakeWS()
        node = hub_central.ConnectedNode(
            node_id="mac1", name="mac-m4", os_name="macos", ws=fake,  # type: ignore[arg-type]
            models=[{"id": "mlx-qwen", "loaded": True}],
        )
        hub_central._nodes["mac1"] = node
        try:
            target, real = hub_central._resolve_target("mac-m4/mlx-qwen")
            assert target is node and real == "mlx-qwen"
            target2, real2 = hub_central._resolve_target("mlx-qwen")
            assert target2 is node and real2 == "mlx-qwen"

            import httpx
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=hub_central.app), base_url="http://test") as ac:
                resp = await ac.post(
                    "/v1/chat/completions",
                    headers=AUTH,
                    json={"model": "mac-m4/mlx-qwen", "messages": [{"role": "user", "content": "hi"}], "stream": False},
                )
            assert resp.status_code == 200
            assert resp.json()["choices"][0]["message"]["content"] == "hola desde worker"
            assert fake.sent[0]["body"]["model"] == "mlx-qwen"
        finally:
            hub_central._nodes.pop("mac1", None)

    asyncio.run(_run())


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok  {name}")
    print("hub_central: todos los chequeos pasan")
