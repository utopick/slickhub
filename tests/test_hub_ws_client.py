import asyncio
import json

from core.adapters.hub_ws_client import CentralHubClient


class FakeWS:
    def __init__(self):
        self.sent = []

    async def send(self, value):
        self.sent.append(json.loads(value))


def make_client(cfg):
    async def meta():
        return {"id": "n", "name": "node", "os": "test"}
    return CentralHubClient(get_node_meta=meta, get_local_chat_url=lambda: "http://127.0.0.1:1/v1/chat/completions",
                            get_cfg=lambda: cfg, save_token=lambda _t: None)


def test_local_kill_switch_rejects_remote_inference():
    async def run():
        ws = FakeWS()
        client = make_client({"central_hub_inference_enabled": False})
        await client._handle_infer(ws, asyncio.Lock(), {"type": "infer", "req_id": "x", "body": {
            "messages": [{"role": "user", "content": "hello"}] }}, "key")
        assert ws.sent[0]["type"] == "infer_error"
        assert "disabled" in ws.sent[0]["error"]
    asyncio.run(run())


def test_proxy_guard_block_reports_only_sanitized_metadata():
    async def run():
        ws = FakeWS()
        client = make_client({"proxy_guard": {"enabled": True, "mode": "block", "patterns": ["sensitive"]}})
        content = "sensitive SECRET-CONTENT"
        await client._handle_infer(ws, asyncio.Lock(), {"type": "infer", "req_id": "r-id", "body": {
            "messages": [{"role": "user", "content": content}]}}, "key")
        event = ws.sent[0]
        assert event == {"type": "proxy_guard_event", "action": "block", "event_id": "r-id", "patterns_count": 1}
        assert content not in json.dumps(event)
        assert ws.sent[1]["type"] == "infer_error"
    asyncio.run(run())
