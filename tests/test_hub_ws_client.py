"""Exercise the worker boundary with signed tasks and an in-memory HTTP engine."""
import asyncio
import json
import sys
import time
from pathlib import Path
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core.adapters.hub_ws_client import CentralHubClient
from core.domain.remote_tasks import sign_task


class FakeWS:
    def __init__(self):
        self.sent = []

    async def send(self, value):
        self.sent.append(json.loads(value))


def make_client(cfg, url="http://127.0.0.1:8765/v1/chat/completions"):
    async def meta():
        return {"id": "n", "name": "node", "os": "test"}
    return CentralHubClient(get_node_meta=meta, get_local_chat_url=lambda: url,
                            get_cfg=lambda: cfg, save_token=lambda _t: None)


def signed_request(rid="request", content="hello", **extra):
    now = time.time()
    body = {"model": "local-test-model", "messages": [{"role": "user", "content": content}], **extra}
    task = {"req_id": rid, "node_id": "n", "issued_at": now, "deadline": now + 30,
            "body": body, "stream": False}
    return {"type": "infer", "req_id": rid, "envelope": {"task": task, "signature": sign_task(task, "key")}}


def test_local_kill_switch_rejects_signed_remote_inference():
    async def run():
        ws = FakeWS()
        client = make_client({"central_hub_inference_enabled": False})
        await client._handle_infer(ws, asyncio.Lock(), signed_request(), "key")
        assert ws.sent[0]["type"] == "infer_error"
        assert "disabled" in ws.sent[0]["error"]
        assert client._limiter._sem._value == 2
    asyncio.run(run())


def test_proxy_guard_block_reports_only_sanitized_metadata():
    async def run():
        ws = FakeWS()
        client = make_client({"proxy_guard": {"enabled": True, "mode": "block", "patterns": ["sensitive"]}})
        content = "sensitive PRIVATE-TEST-CONTENT"
        await client._handle_infer(ws, asyncio.Lock(), signed_request("r-id", content), "key")
        event = ws.sent[0]
        assert event == {"type": "proxy_guard_event", "action": "block", "event_id": "r-id", "patterns_count": 1}
        assert content not in json.dumps(event)
        assert ws.sent[1]["type"] == "infer_error"
        assert client._limiter._sem._value == 2
    asyncio.run(run())


def test_worker_preserves_request_body_and_blocks_nonlocal_endpoints():
    async def run():
        ws = FakeWS()
        captured = []
        async def engine(request):
            captured.append(json.loads(request.content))
            return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})
        original = httpx.AsyncClient
        with patch("core.adapters.hub_ws_client.httpx.AsyncClient",
                   side_effect=lambda **kw: original(transport=httpx.MockTransport(engine), **kw)):
            client = make_client({})
            await client._handle_infer(ws, asyncio.Lock(), signed_request(), "key")
            assert captured[0] == {"model": "local-test-model", "messages": [{"role": "user", "content": "hello"}], "stream": False}
            assert ws.sent[-1]["type"] == "infer_result"
            bad = make_client({}, "http://remote.example/v1/chat/completions")
            await bad._handle_infer(ws, asyncio.Lock(), signed_request("outside"), "key")
            assert "local inference endpoint" in ws.sent[-1]["error"]
            assert len(captured) == 1
    asyncio.run(run())


def test_worker_enforces_concurrency_queue_and_queued_kill_switch():
    async def run():
        ws = FakeWS()
        cfg = {}
        client = make_client(cfg)
        gate = asyncio.Event()
        running = 0
        high_water = 0
        async def engine(_request):
            nonlocal running, high_water
            running += 1
            high_water = max(high_water, running)
            try:
                await gate.wait()
                return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})
            finally:
                running -= 1
        original = httpx.AsyncClient
        with patch("core.adapters.hub_ws_client.httpx.AsyncClient",
                   side_effect=lambda **kw: original(transport=httpx.MockTransport(engine), **kw)):
            lock = asyncio.Lock()
            tasks = [asyncio.create_task(client._handle_infer(ws, lock, signed_request(str(i)), "key")) for i in range(10)]
            try:
                for _ in range(100):
                    if running == 2 and client._limiter._waiting == 8:
                        break
                    await asyncio.sleep(.001)
                assert running == 2 and client._limiter._waiting == 8
                await client._handle_infer(ws, lock, signed_request("overflow"), "key")
                assert ws.sent[-1]["error"] == "Node task queue or token quota is full"
                cfg["central_hub_inference_enabled"] = False
                gate.set()
                await asyncio.gather(*tasks)
                assert high_water == 2
                assert sum(m.get("type") == "infer_result" for m in ws.sent) == 2
                assert sum("disabled" in m.get("error", "") for m in ws.sent) == 8
                assert client._limiter._sem._value == 2
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    asyncio.run(run())


def test_stop_cancels_active_local_inference_and_releases_capacity():
    async def run():
        client = make_client({})
        started = asyncio.Event()
        async def engine(_request):
            started.set()
            await asyncio.Event().wait()
        original = httpx.AsyncClient
        with patch("core.adapters.hub_ws_client.httpx.AsyncClient",
                   side_effect=lambda **kw: original(transport=httpx.MockTransport(engine), **kw)):
            task = asyncio.create_task(client._handle_infer(FakeWS(), asyncio.Lock(), signed_request(), "key"))
            client._active["request"] = task
            await asyncio.wait_for(started.wait(), 1)
            client.stop()
            await asyncio.gather(task, return_exceptions=True)
            assert task.cancelled()
            assert client._limiter._sem._value == 2
    asyncio.run(run())


if __name__ == "__main__":
    for name, function in list(globals().items()):
        if name.startswith("test_") and callable(function):
            function()
            print("ok ", name)
