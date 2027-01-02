import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.adapters import hub_ws_client
from core.adapters.hub_ws_client import CentralHubClient


def test_worker_forwards_unbounded_chat_body_unchanged_to_local_endpoint():
    captured = []

    class Response:
        status_code = 200
        text = ""
        def json(self): return {"choices": []}

    class AsyncClient:
        def __init__(self, **_kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *_args): pass
        async def post(self, url, json):
            captured.append((url, json))
            return Response()

    class WS:
        def __init__(self): self.sent = []
        async def send(self, raw): self.sent.append(json.loads(raw))

    original_client = hub_ws_client.httpx.AsyncClient
    hub_ws_client.httpx.AsyncClient = AsyncClient
    body = {
        "model": "local",
        "messages": [
            {"role": "user", "content": "x" * (300 * 1024)},
            {"role": "assistant", "content": "prior", "reasoning": "provider metadata"},
        ],
        "reasoning_effort": "high",
        "vendor_option": {"keep": True},
        "stream": False,
    }
    client = CentralHubClient(
        get_node_meta=lambda: _meta(),
        get_local_chat_url=lambda: "http://127.0.0.1:8000/v1/chat/completions",
        get_cfg=lambda: {"swarm_mode": "hub", "central_hub_allow_legacy_unsigned": True},
        save_token=lambda _token: None,
    )
    ws = WS()

    async def _meta(): return {"id": "worker"}
    async def run():
        await client._handle_infer(ws, asyncio.Lock(), {"type": "infer", "req_id": "r1", "body": body}, "key")

    try:
        asyncio.run(run())
    finally:
        hub_ws_client.httpx.AsyncClient = original_client
    assert captured[0][0].endswith("/v1/chat/completions")
    assert captured[0][1] == body
    assert ws.sent[-1]["type"] == "infer_result"
