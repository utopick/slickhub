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


def test_relay_rejects_bad_body_normalizes_tokens_and_cleans_cancelled_request() -> None:
    class _BlockingWS:
        def __init__(self) -> None:
            self.infer_started = asyncio.Event()
            self.cancel_seen = asyncio.Event()
            self.infer: dict[str, Any] | None = None

        async def send_json(self, payload: dict[str, Any]) -> None:
            if payload.get("type") == "infer":
                self.infer = payload
                self.infer_started.set()
                return
            if payload.get("type") == "infer_cancel":
                self.cancel_seen.set()

    async def _run() -> None:
        import httpx
        fake = _BlockingWS()
        node = hub_central.ConnectedNode(
            node_id="bounded-node", name="bounded", os_name="test", ws=fake,  # type: ignore[arg-type]
            models=[{"id": "model"}], node_token="node-key",
        )
        hub_central._nodes[node.node_id] = node
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=hub_central.app), base_url="http://test") as ac:
                invalid = await ac.post("/v1/chat/completions", headers=AUTH, json={
                    "model": "bounded/model", "messages": [{"role": "user", "content": [{"type": "image_url", "url": "https://bad"}]}],
                })
                assert invalid.status_code == 400

                request = asyncio.create_task(ac.post("/v1/chat/completions", headers=AUTH, json={
                    "model": "bounded/model", "messages": [{"role": "user", "content": "ok"}],
                }))
                await asyncio.wait_for(fake.infer_started.wait(), 1)
                assert fake.infer is not None
                task = fake.infer["envelope"]["task"]
                assert fake.infer["body"]["max_tokens"] == 2048
                assert task["node_id"] == node.node_id
                assert hub_central._req_owners[task["req_id"]] is node
                assert hub_central._req_owners[task["req_id"]] is not hub_central.ConnectedNode(
                    node_id=node.node_id, name="impostor", os_name="test", ws=fake,  # type: ignore[arg-type]
                )
                request.cancel()
                try:
                    await request
                except asyncio.CancelledError:
                    pass
                await asyncio.wait_for(fake.cancel_seen.wait(), 1)
                assert task["req_id"] not in hub_central._pending_reqs
                assert task["req_id"] not in hub_central._req_owners
                limiter = hub_central._node_task_limiters[node.node_id]
                assert not limiter._sem.locked()
        finally:
            hub_central._nodes.pop(node.node_id, None)
            hub_central._node_task_limiters.pop(node.node_id, None)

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




def test_websocket_result_ownership_capabilities_and_private_guard_alerts() -> None:
    async def run():
        import httpx
        from types import SimpleNamespace
        class Socket:
            def __init__(self):
                self.client = SimpleNamespace(host='127.0.0.1')
                self.headers = {}
                self.incoming, self.outgoing = asyncio.Queue(), asyncio.Queue()
            async def accept(self):
                pass
            async def receive_json(self):
                message = await self.incoming.get()
                if message is None:
                    raise hub_central.WebSocketDisconnect()
                return message
            async def send_json(self, message):
                await self.outgoing.put(message)
            async def close(self, **_kwargs):
                pass
            async def recv(self):
                return await asyncio.wait_for(self.outgoing.get(), 2)
        first, second = Socket(), Socket()
        workers = [asyncio.create_task(hub_central.ws_node(socket)) for socket in (first, second)]
        try:
            for socket, node_id in ((first, 'owner-a'), (second, 'owner-b')):
                await socket.incoming.put({'type': 'register', 'token': 'node-secret-test', 'node_id': node_id,
                    'name': node_id, 'os': 'test', 'models': [{'id': 'test-model'}],
                    'capabilities': {'remote_execution': 'text-inference-only', 'inference_enabled': True,
                                     'max_concurrent': 2, 'private_test_secret': 'do-not-publish'}})
                assert (await socket.recv())['type'] == 'registered'
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=hub_central.app), base_url='http://test') as client:
                response = asyncio.create_task(client.post('/v1/chat/completions', headers=AUTH,
                    json={'model': 'owner-a/test-model', 'messages': [{'role': 'user', 'content': 'test'}]}))
                task = await first.recv()
                await second.incoming.put({'type': 'infer_result', 'req_id': task['req_id'],
                    'data': {'choices': [{'message': {'content': 'forged'}}]}})
                await second.incoming.put({'type': 'ping'})
                assert (await second.recv())['type'] == 'pong'
                await first.incoming.put({'type': 'infer_result', 'req_id': task['req_id'],
                    'data': {'choices': [{'message': {'content': 'legitimate'}}]}})
                result = await asyncio.wait_for(response, 2)
                assert result.json()['choices'][0]['message']['content'] == 'legitimate'
                assert (await first.recv())['type'] == 'infer_cancel'
                await first.incoming.put({'type': 'proxy_guard_event', 'action': 'block', 'event_id': 'safe-event',
                                  'patterns_count': 2, 'snippet': 'PRIVATE-UNTRUSTED-PROMPT'})
                await first.incoming.put({'type': 'ping'})
                assert (await first.recv())['type'] == 'pong'
                record = next(n for n in (await client.get('/api/nodes', headers=AUTH)).json()['nodes'] if n['id'] == 'owner-a')
                assert record['capabilities']['max_concurrent'] == 2
                assert 'private_test_secret' not in record['capabilities']
                alerts = (await client.get('/api/audit', headers=AUTH)).json()['events']
                alert = next(a for a in alerts if a.get('event_id') == 'safe-event')
                assert alert['patterns_count'] == 2 and 'PRIVATE-UNTRUSTED-PROMPT' not in str(alert)
                assert any(e['action'] == 'block' and e['target'] == 'proxy_guard'
                           for e in (await client.get('/api/traffic', headers=AUTH)).json()['events'])
        finally:
            for socket in (first, second):
                await socket.incoming.put(None)
            await asyncio.wait_for(asyncio.gather(*workers), 2)
            for node_id in ('owner-a', 'owner-b'):
                hub_central._node_task_limiters.pop(node_id, None)
    asyncio.run(run())


def test_cancel_during_websocket_send_releases_all_accounting() -> None:
    async def run():
        import httpx
        class BlockedWS:
            def __init__(self):
                self.started = asyncio.Event()
                self.request_id = ''
            async def send_json(self, payload):
                self.request_id = payload['req_id']
                self.started.set()
                await asyncio.Event().wait()
        fake = BlockedWS()
        node = hub_central.ConnectedNode(node_id='cancel-send', name='cancel-send', os_name='test', ws=fake,
                                          models=[{'id': 'model'}])
        hub_central._nodes[node.node_id] = node
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=hub_central.app), base_url='http://test') as client:
                request = asyncio.create_task(client.post('/v1/chat/completions', headers=AUTH,
                    json={'model': 'cancel-send/model', 'messages': [{'role': 'user', 'content': 'test'}]}))
                await asyncio.wait_for(fake.started.wait(), 1)
                request.cancel()
                await asyncio.gather(request, return_exceptions=True)
                assert fake.request_id not in hub_central._pending_reqs
                assert fake.request_id not in hub_central._req_owners
                assert hub_central._node_task_limiters[node.node_id]._sem._value == 2
        finally:
            hub_central._nodes.pop(node.node_id, None)
            hub_central._node_task_limiters.pop(node.node_id, None)
    asyncio.run(run())


def test_first_user_bootstrap_sessions_and_lockout() -> None:
    client = TestClient(hub_central.app)
    path = hub_central.AUTH_PATH
    original_key = hub_central.HUB_API_KEY
    path.unlink(missing_ok=True)
    hub_central._AUTH_STATE.clear()
    hub_central._SESSIONS.clear()
    hub_central._AUTH_FAILURES.clear()
    hub_central._AUTH_CHALLENGE_HITS.clear()
    hub_central._CAPTCHAS.clear()

    def captcha(target: TestClient = client) -> tuple[str, str]:
        data = target.get('/auth/challenge').json()
        challenge = data['challenge']
        answer = hub_central._CAPTCHAS[challenge][0]
        assert len(answer) == 4 and set(answer) <= set(hub_central._CAPTCHA_GLYPHS)
        assert 'sigil' not in data and answer not in str(data)
        assert data['image'].startswith('data:image/svg+xml;base64,')
        svg = __import__('base64').b64decode(data['image'].split(',', 1)[1]).decode('ascii')
        assert '<text' not in svg and answer not in svg
        return challenge, answer

    try:
        challenge, answer = captcha()
        wrong_key = client.post('/auth/setup', json={
            'user': 'admin', 'password': 'long-test-password', 'bootstrap_key': 'wrong',
            'challenge': challenge, 'captcha': answer,
        })
        assert wrong_key.status_code == 401
        challenge, answer = captcha()
        bad_captcha = client.post('/auth/setup', json={
            'user': 'admin', 'password': 'long-test-password', 'bootstrap_key': 'api-secret-test',
            'challenge': challenge, 'captcha': 'xxxx',
        })
        assert bad_captcha.status_code == 400
        assert client.post('/auth/setup', content=b'{', headers={'Content-Type': 'application/json'}).status_code == 400
        assert client.post('/auth/login', content=b'{', headers={'Content-Type': 'application/json'}).status_code == 400
        assert client.post('/auth/setup', data='{}', headers={'Content-Type': 'text/plain'}).status_code == 400
        assert client.post('/auth/setup', json=[]).status_code == 400
        assert client.post('/auth/setup', content=b' ' * 8193, headers={'Content-Type': 'application/json'}).status_code == 413
        challenge, answer = captcha()
        cross_origin = client.post('/auth/setup', json={
            'user': 'admin', 'password': 'long-test-password', 'bootstrap_key': 'api-secret-test',
            'challenge': challenge, 'captcha': answer,
        }, headers={'Origin': 'https://evil.invalid'})
        assert cross_origin.status_code == 403

        challenge, answer = captcha()
        setup = client.post('/auth/setup', json={
            'user': 'admin', 'password': 'long-test-password', 'bootstrap_key': 'api-secret-test',
            'challenge': challenge, 'captcha': answer,
        })
        assert setup.status_code == 200
        assert setup.cookies.get('slickhub_session')
        assert 'HttpOnly' in setup.headers['set-cookie']
        persisted = path.read_text()
        assert 'long-test-password' not in persisted and 'api-secret-test' not in persisted
        session = setup.cookies.get('slickhub_session')
        assert client.get('/api/nodes').status_code == 200
        replay = client.post('/auth/login', json={'user': 'admin', 'password': 'long-test-password', 'challenge': challenge, 'captcha': answer})
        assert replay.status_code == 400  # bootstrap CAPTCHA challenge was consumed once
        assert client.post('/api/nodes/missing/revoke', headers={'Origin': 'https://evil.invalid'}).status_code == 403
        assert client.post('/auth/setup', json={}).status_code == 409

        anon = TestClient(hub_central.app)
        challenge, answer = captcha(anon)
        login = anon.post('/auth/login', json={'user': 'admin', 'password': 'long-test-password', 'challenge': challenge, 'captcha': answer})
        assert login.status_code == 200
        assert anon.get('/api/nodes').status_code == 200
        challenge, answer = captcha(anon)
        cross_login = anon.post('/auth/login', json={'user': 'admin', 'password': 'long-test-password', 'challenge': challenge, 'captcha': answer}, headers={'Origin': 'https://evil.invalid'})
        assert cross_login.status_code == 403
        challenge, answer = captcha(anon)
        assert anon.post('/auth/login', json={'user': 'admin', 'password': 'x' * 1025, 'challenge': challenge, 'captcha': answer}).status_code == 400
        assert anon.post('/auth/logout', headers={'Origin': 'http://testserver'}).status_code == 200
        assert anon.get('/api/nodes').status_code == 401
        anon.cookies.set('slickhub_session', 'tampered-token')
        assert anon.get('/api/nodes').status_code == 401
        hub_central._SESSIONS[session] = hub_central.time.time() - 1
        client.cookies.set('slickhub_session', session)
        assert client.get('/api/nodes').status_code == 401
        assert client.get('/v1/models', headers=AUTH).status_code == 200

        hub_central._AUTH_FAILURES.clear()
        for _ in range(8):
            challenge, _answer = captcha()
            failed = client.post('/auth/login', json={'user': 'admin', 'password': 'wrong-password', 'challenge': challenge, 'captcha': 'xxxx'})
            assert failed.status_code == 400
        challenge, answer = captcha()
        locked = client.post('/auth/login', json={'user': 'admin', 'password': 'long-test-password', 'challenge': challenge, 'captcha': answer})
        assert locked.status_code == 429
        hub_central._AUTH_CHALLENGE_HITS['testclient'] = [hub_central.time.time()] * 30
        assert client.get('/auth/challenge').status_code == 429
        old_cap = hub_central._AUTH_MAX_TRACKED
        try:
            hub_central._AUTH_MAX_TRACKED = 4
            now = hub_central.time.time()
            hub_central._SESSIONS.update({f's{i}': now + 100 for i in range(8)})
            hub_central._CAPTCHAS.update({f'c{i}': ('ABCD', now + 100) for i in range(8)})
            hub_central._AUTH_FAILURES.update({f'f{i}': [now] for i in range(8)})
            hub_central._AUTH_CHALLENGE_HITS.update({f'h{i}': [now] for i in range(8)})
            hub_central._prune_auth_state(now)
            assert all(len(table) <= 4 for table in (hub_central._SESSIONS, hub_central._CAPTCHAS, hub_central._AUTH_FAILURES, hub_central._AUTH_CHALLENGE_HITS))
        finally:
            hub_central._AUTH_MAX_TRACKED = old_cap
            hub_central._SESSIONS.clear()
            hub_central._CAPTCHAS.clear()
            hub_central._AUTH_FAILURES.clear()
            hub_central._AUTH_CHALLENGE_HITS.clear()

        # First setup without HUB_API_KEY is local-only, and Origin checks apply before that exception.
        path.unlink(missing_ok=True)
        hub_central._AUTH_STATE.clear()
        hub_central._AUTH_FAILURES.clear()
        hub_central.HUB_API_KEY = ''
        import httpx
        local = TestClient(hub_central.app, client=('127.0.0.1', 12345))
        challenge, answer = captcha(local)
        remote_origin = local.post('/auth/setup', json={'user': 'local', 'password': 'different-password', 'challenge': challenge, 'captcha': answer}, headers={'Origin': 'https://evil.invalid'})
        assert remote_origin.status_code == 403
        challenge, answer = captcha(local)
        local_setup = local.post('/auth/setup', json={'user': 'local', 'password': 'different-password', 'challenge': challenge, 'captcha': answer})
        assert local_setup.status_code == 200
    finally:
        hub_central.HUB_API_KEY = original_key
        path.unlink(missing_ok=True)
        hub_central._AUTH_STATE.clear()
        hub_central._SESSIONS.clear()
        hub_central._CAPTCHAS.clear()
        hub_central._AUTH_FAILURES.clear()
        hub_central._AUTH_CHALLENGE_HITS.clear()

def test_unicode_passwords_and_invalid_unicode_input() -> None:
    old_path = hub_central.AUTH_PATH
    old_state = dict(hub_central._AUTH_STATE)
    with tempfile.TemporaryDirectory(prefix="slickhub-unicode-auth-") as directory:
        hub_central.AUTH_PATH = Path(directory) / "hub_auth.json"
        hub_central._AUTH_STATE.clear()
        hub_central._AUTH_FAILURES.clear()
        hub_central._AUTH_CHALLENGE_HITS.clear()
        client = TestClient(hub_central.app)
        def payload(password="contraseña-segura-123"):
            challenge = client.get("/auth/challenge").json()
            answer = hub_central._CAPTCHAS[challenge["challenge"]][0]
            assert "sigil" not in challenge and answer not in str(challenge)
            return {"user": "administración", "password": password,
                    "bootstrap_key": "api-secret-test", "challenge": challenge["challenge"],
                    "captcha": answer}
        try:
            bad = payload()
            bad["captcha"] = "ññññ"
            assert client.post("/auth/setup", json=bad).status_code == 400
            bad = payload()
            bad["bootstrap_key"] = "contraseña incorrecta"
            assert client.post("/auth/setup", json=bad).status_code == 401
            assert client.post("/auth/setup", json=payload()).status_code == 200
            assert client.post("/auth/login", json=payload()).status_code == 200
            assert client.post("/auth/login", content=__import__('json').dumps(payload("\ud800")),
                               headers={"Content-Type": "application/json"}).status_code == 400
        finally:
            hub_central.AUTH_PATH = old_path
            hub_central._AUTH_STATE.clear()
            hub_central._AUTH_STATE.update(old_state)
            hub_central._SESSIONS.clear()
            hub_central._AUTH_FAILURES.clear()
            hub_central._AUTH_CHALLENGE_HITS.clear()


def test_qr_pairing_is_one_use_expiring_and_never_exposes_master_key() -> None:
    from types import SimpleNamespace
    from unittest.mock import patch
    from urllib.parse import urlparse, parse_qs
    import time
    captured = []
    def make_qr(target, **_kwargs):
        captured.append(target)
        return SimpleNamespace(svg_inline=lambda **_kw: '<svg xmlns="http://www.w3.org/2000/svg"/>')
    state = dict(hub_central._AUTH_STATE)
    hub_central._AUTH_STATE.update({'user': 'pair-test'})
    try:
        admin = TestClient(hub_central.app)
        phone = TestClient(hub_central.app)
        with patch.dict(sys.modules, {'segno': SimpleNamespace(make=make_qr)}):
            assert phone.get('/api/qr').status_code == 401
            assert admin.get('/api/qr?origin=https://other.invalid', headers=AUTH).status_code == 400
            image = admin.get('/api/qr?origin=http://testserver', headers=AUTH)
            assert image.status_code == 200 and image.headers['cache-control'] == 'no-store'
            assert 'api-secret-test' not in captured[-1] and '?key=' not in captured[-1]
            token = parse_qs(urlparse(captured[-1]).fragment)['pair'][0]
            assert phone.post('/auth/pair/consume', json={'token': token}, headers={'Origin': 'https://other.invalid'}).status_code == 403
            consumed = phone.post('/auth/pair/consume', json={'token': token}, headers={'Origin': 'http://testserver'})
            assert consumed.status_code == 200 and 'HttpOnly' in consumed.headers['set-cookie']
            assert phone.get('/api/nodes').status_code == 200
            assert phone.post('/auth/pair/consume', json={'token': token}).status_code == 401
            hub_central._PAIR_TOKENS['expired-fixture'] = time.time() - 1
            assert phone.post('/auth/pair/consume', json={'token': 'expired-fixture'}).status_code == 401
    finally:
        hub_central._AUTH_STATE.clear()
        hub_central._AUTH_STATE.update(state)
        hub_central._PAIR_TOKENS.clear()
        hub_central._SESSIONS.clear()
        hub_central._AUTH_FAILURES.clear()


def test_first_account_link_requires_operator_auth_and_does_not_consume_on_form_error() -> None:
    import time
    old_path, old_state = hub_central.AUTH_PATH, dict(hub_central._AUTH_STATE)
    with tempfile.TemporaryDirectory(prefix='slickhub-setup-link-test-') as directory:
        hub_central.AUTH_PATH = Path(directory) / 'hub_auth.json'
        hub_central._AUTH_STATE.clear()
        hub_central._AUTH_FAILURES.clear()
        hub_central._AUTH_CHALLENGE_HITS.clear()
        operator, browser = TestClient(hub_central.app), TestClient(hub_central.app)
        def form(token, password='setup-link-test-password'):
            challenge = browser.get('/auth/challenge').json()['challenge']
            return {'user': 'owner', 'password': password, 'challenge': challenge,
                    'captcha': hub_central._CAPTCHAS[challenge][0], 'setup_token': token}
        try:
            assert browser.post('/auth/setup-link', json={}).status_code == 401
            issued = operator.post('/auth/setup-link', headers=AUTH, json={})
            assert issued.status_code == 200 and issued.headers['cache-control'] == 'no-store'
            token = issued.json()['setup_token']
            assert token != hub_central.HUB_API_KEY and issued.json()['expires_in'] == 900
            hub_central._SETUP_TOKENS['expired-fixture'] = time.time() - 1
            assert browser.post('/auth/setup', json=form('expired-fixture')).status_code == 401
            assert browser.post('/auth/setup', json=form(token, 'short')).status_code == 400
            assert token in hub_central._SETUP_TOKENS
            assert browser.post('/auth/setup', json=form(token), headers={'Origin': 'https://other.invalid'}).status_code == 403
            assert token in hub_central._SETUP_TOKENS
            completed = browser.post('/auth/setup', json=form(token), headers={'Origin': 'http://testserver'})
            assert completed.status_code == 200 and 'HttpOnly' in completed.headers['set-cookie']
            assert browser.get('/api/nodes').status_code == 200
            assert token not in hub_central.AUTH_PATH.read_text()
            assert not hub_central._SETUP_TOKENS
            assert operator.post('/auth/setup-link', headers=AUTH, json={}).status_code == 409
            assert operator.post('/auth/setup', headers=AUTH, json={}).status_code == 409
        finally:
            hub_central.AUTH_PATH = old_path
            hub_central._AUTH_STATE.clear()
            hub_central._AUTH_STATE.update(old_state)
            hub_central._SETUP_TOKENS.clear()
            hub_central._SESSIONS.clear()
            hub_central._AUTH_FAILURES.clear()
            hub_central._AUTH_CHALLENGE_HITS.clear()


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok  {name}")
    print("hub_central: todos los chequeos pasan")
