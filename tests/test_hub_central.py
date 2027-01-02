"""Chequeos end-to-end del Hub Central (hub_central.py). Run: uv run python tests/test_hub_central.py"""
import asyncio
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

os.environ["HUB_NODE_TOKEN"] = "node-secret-test"
os.environ["HUB_API_KEY"] = "api-secret-test"
_TEST_DATA_DIR = tempfile.TemporaryDirectory(prefix="slickhub-hub-test-")
os.environ["HUB_DATA_DIR"] = _TEST_DATA_DIR.name

from fastapi.testclient import TestClient  # noqa: E402
import hub_central  # noqa: E402

AUTH = {"Authorization": "Bearer api-secret-test"}


def test_health_dashboard_and_auth() -> None:
    client = TestClient(hub_central.app)
    r = client.get("/health")
    assert r.status_code == 200 and r.json()["ok"] is True
    html = client.get("/")
    assert html.status_code == 200 and "SlickHub Central Hub" in html.text
    assert client.get("/manifest.webmanifest").status_code == 200
    assert client.get("/icon.svg").status_code == 200
    assert client.get("/sw.js").status_code == 200
    assert client.get("/api/nodes").status_code == 401
    assert client.get("/api/qr").status_code == 401
    assert client.get("/v1/models").status_code == 401
    assert client.get("/api/nodes", headers=AUTH).status_code == 200


def test_ws_node_auth_reject_and_register() -> None:
    client = TestClient(hub_central.app)

    # Worker con token explícito inválido -> rechazado
    with client.websocket_connect("/ws/node") as bad_ws:
        bad_ws.send_json({"type": "register", "token": "wrong", "node_id": "bad1", "name": "evil", "os": "linux"})
        try:
            bad_ws.receive_json()
            assert False, "should have closed"
        except Exception:
            pass

    # Worker legítimo conectado hacia fuera con token maestro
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


def test_pending_approval_flow() -> None:
    async def _run() -> None:
        # Verificar lógica de aprobación / rechazo usando PendingNode directo
        class _DummyWS:
            pass

        pend = hub_central.PendingNode(node_id="new-mac", name="mac-mini-m4", os_name="macos", ws=_DummyWS(), ip="192.168.100.55")  # type: ignore[arg-type]
        hub_central._pending_nodes["new-mac"] = pend
        try:
            import httpx
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=hub_central.app), base_url="http://test") as ac:
                nd = (await ac.get("/api/nodes", headers=AUTH)).json()
                assert len(nd["pending"]) == 1 and nd["pending"][0]["name"] == "mac-mini-m4"
                ar = await ac.post("/api/nodes/new-mac/approve", headers=AUTH)
                assert ar.status_code == 200 and ar.json()["ok"] is True
                dec = pend.decision.get_nowait()
                assert dec["action"] == "approve" and len(dec["token"]) >= 32
                assert hub_central._is_valid_node_token("new-mac", dec["token"]) is True
                rv = await ac.post("/api/nodes/new-mac/revoke", headers=AUTH)
                assert rv.status_code == 200
                assert hub_central._is_valid_node_token("new-mac", dec["token"]) is False
        finally:
            hub_central._pending_nodes.pop("new-mac", None)

    asyncio.run(_run())


def test_resolve_and_relay_dispatch() -> None:
    class _FakeWS:
        def __init__(self) -> None:
            self.sent: list[dict[str, Any]] = []

        async def send_json(self, payload: dict[str, Any]) -> None:
            self.sent.append(payload)
            if payload.get("type") == "infer":
                q = hub_central._pending_reqs.get(payload["req_id"])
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
            import httpx
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=hub_central.app), base_url="http://test") as ac:
                resp = await ac.post(
                    "/v1/chat/completions",
                    headers=AUTH,
                    json={"model": "mac-m4/mlx-qwen", "messages": [{"role": "user", "content": "hi"}], "stream": False},
                )
            assert resp.status_code == 200
            assert resp.json()["choices"][0]["message"]["content"] == "hola desde worker"
        finally:
            hub_central._nodes.pop("mac1", None)

    asyncio.run(_run())


def test_mcp_info_tools_and_ask() -> None:
    class _FakeWS:
        async def send_json(self, payload: dict[str, Any]) -> None:
            if payload.get("type") == "infer":
                q = hub_central._pending_reqs.get(payload["req_id"])
                assert q is not None
                await q.put({
                    "type": "infer_result",
                    "req_id": payload["req_id"],
                    "data": {"choices": [{"message": {"content": "review ok"}}]},
                })

    async def _run() -> None:
        import httpx
        node = hub_central.ConnectedNode(
            node_id="mcp1", name="win-rtx", os_name="windows", ws=_FakeWS(),  # type: ignore[arg-type]
            models=[{"id": "qwen4-35b", "loaded": True}],
        )
        hub_central._nodes["mcp1"] = node
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=hub_central.app), base_url="http://test") as ac:
                assert (await ac.get("/mcp")).status_code == 403
                info = await ac.get("/mcp", headers=AUTH)
                assert info.status_code == 200
                assert "swarm_list_models" in info.json()["tools"]
                assert "swarm_ask" in info.json()["tools"]

                lst = await ac.post("/mcp", headers=AUTH, json={
                    "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {"name": "swarm_list_models", "arguments": {}},
                })
                assert lst.status_code == 200
                assert "win-rtx/qwen4-35b" in lst.json()["result"]["content"][0]["text"]

                ask = await ac.post("/mcp", headers=AUTH, json={
                    "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                    "params": {"name": "swarm_ask", "arguments": {"model": "win-rtx/qwen4-35b", "prompt": "check"}},
                })
                assert ask.status_code == 200
                assert "review ok" in ask.json()["result"]["content"][0]["text"]
        finally:
            hub_central._nodes.pop("mcp1", None)

    asyncio.run(_run())


def test_sqlite_history_persistence() -> None:
    hub_central._record_audit("node_test_evt", node="win-rtx", ok=True)
    hub_central._record_traffic(ip="192.168.100.49", target="win-rtx/qwen4-35b", node="win-rtx", action="flag", note="test")
    assert hub_central.HISTORY_DB_PATH.is_file()
    hub_central._audit_log.clear()
    hub_central._traffic_log.clear()
    hub_central._load_history()
    assert any(e.get("event") == "node_test_evt" for e in hub_central._audit_log)
    assert any(e.get("action") == "flag" and e.get("note") == "test" for e in hub_central._traffic_log)




def test_first_user_bootstrap_sessions_and_lockout() -> None:
    client = TestClient(hub_central.app)
    path = hub_central.AUTH_PATH
    path.unlink(missing_ok=True)
    hub_central._AUTH_STATE.clear()
    hub_central._SESSIONS.clear()

    def captcha() -> tuple[str, str]:
        data = client.get('/auth/challenge').json()
        return data['challenge'], data['sigil'].replace(' ', '')

    challenge, answer = captcha()
    setup = client.post('/auth/setup', json={
        'user': 'admin', 'password': 'long-test-password', 'bootstrap_key': 'api-secret-test',
        'challenge': challenge, 'captcha': answer,
    })
    assert setup.status_code == 200
    assert setup.cookies.get('slickhub_session')
    persisted = path.read_text()
    assert 'long-test-password' not in persisted and 'api-secret-test' not in persisted
    cookie = setup.cookies.get('slickhub_session')
    assert 'HttpOnly' in setup.headers['set-cookie']
    assert client.get('/api/nodes').status_code == 200
    assert client.post('/api/nodes/missing/revoke', headers={'Origin': 'https://evil.invalid'}).status_code == 403
    assert client.post('/auth/setup', json={}).status_code == 409

    # A separate client checks password login and that API-key-free cookies authorize the UI.
    anon = TestClient(hub_central.app)
    challenge, answer = captcha()
    login = anon.post('/auth/login', json={'user': 'admin', 'password': 'long-test-password', 'challenge': challenge, 'captcha': answer})
    assert login.status_code == 200
    assert anon.get('/api/nodes').status_code == 200
    assert anon.post('/auth/logout', headers={'Origin': 'http://testserver'}).status_code == 200
    assert anon.get('/api/nodes').status_code == 401
    assert client.post('/v1/chat/completions', headers=AUTH, json={'model': 'none'}).status_code == 404
    for _ in range(8):
        challenge, _answer = captcha()
        failed = client.post('/auth/login', json={'user': 'admin', 'password': 'wrong-password', 'challenge': challenge, 'captcha': 'xxxx'})
        assert failed.status_code == 400
    challenge, answer = captcha()
    locked = client.post('/auth/login', json={'user': 'admin', 'password': 'long-test-password', 'challenge': challenge, 'captcha': answer})
    assert locked.status_code == 429
    path.unlink(missing_ok=True)
    hub_central._AUTH_STATE.clear()
    hub_central._SESSIONS.pop(cookie, None)

if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok  {name}")
    print("hub_central: todos los chequeos pasan")
