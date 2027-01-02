import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.adapters import hub_ws_client
from core.adapters.hub_ws_client import CentralHubClient
from core.domain.remote_tasks import normalize_inference_body


def _tool(name="lookup"):
    return {"type": "function", "function": {"name": name, "description": "Look up a value", "parameters": {
        "type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"], "additionalProperties": False,
    }}}


def test_normalizes_hermes_tool_conversation_without_executing_tools():
    body = {"model": "local", "tools": [_tool()], "tool_choice": "auto", "parallel_tool_calls": False,
        "messages": [
            {"role": "developer", "content": "Use tools when needed", "name": "policy"},
            {"role": "user", "content": "Find this"},
            {"role": "assistant", "content": None, "tool_calls": [{"id": "call_1", "type": "function",
                "function": {"name": "lookup", "arguments": "{\"query\":\"x\"}"}}]},
            {"role": "tool", "tool_call_id": "call_1", "name": "lookup", "content": "result"},
            {"role": "assistant", "content": "Done"},
        ]}
    clean = normalize_inference_body(body)
    assert clean is not None
    assert clean["tools"] == body["tools"]
    assert clean["messages"] == body["messages"]
    assert clean["tool_choice"] == "auto" and clean["parallel_tool_calls"] is False


def test_rejects_malformed_tool_declarations_schemas_and_call_history():
    base = {"model": "local", "messages": [{"role": "user", "content": "hello"}], "tools": [_tool()]}
    bad = [
        {**base, "tools": [{"type": "computer", "function": _tool()["function"]}]},
        {**base, "tools": [{"type": "function", "function": {**_tool()["function"], "exec": "shell"}}]},
        {**base, "tools": [_tool("non-ascii-é")]},
        {**base, "tools": [{"type": "function", "function": {"name": "lookup", "parameters": {"$ref": "https://evil/schema"}}}]},
        {**base, "tools": [_tool()], "tool_choice": {"type": "function", "function": {"name": "missing"}}},
        {**base, "tools": [_tool()], "tool_choice": "automatic"},
        {**base, "tools": [_tool()], "parallel_tool_calls": 1},
        {"model": "local", "messages": [{"role": "assistant", "content": None}]},
        {"model": "local", "messages": [{"role": "tool", "content": "x", "tool_call_id": "unknown"}]},
        {"model": "local", "tools": [_tool()], "messages": [{"role": "assistant", "content": None, "tool_calls": [{"id": "c", "type": "function", "function": {"name": "lookup", "arguments": "not-json"}}]}]},
        {"model": "local", "messages": [{"role": "assistant", "content": None, "tool_calls": [{"id": "c", "type": "function", "function": {"name": "x", "arguments": "{}"}}]}]},
        {"model": "local", "messages": [{"role": "user", "content": "x"}], "runtime": {"execute": True}},
        {**base, "response_format": {"type": "json_schema", "json_schema": {"name": "x", "schema": {"$ref": "file:///etc/passwd"}}}},
    ]
    assert all(normalize_inference_body(item) is None for item in bad)


def test_worker_forwards_tool_json_only_to_local_inference_endpoint():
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
        async def send(self, raw): self.sent.append(json_module.loads(raw))

    import json as json_module
    original_client = hub_ws_client.httpx.AsyncClient
    hub_ws_client.httpx.AsyncClient = AsyncClient
    body = {"model": "local", "messages": [{"role": "user", "content": "use lookup"}], "tools": [_tool()], "tool_choice": "auto"}
    client = CentralHubClient(get_node_meta=lambda: _meta(), get_local_chat_url=lambda: "http://127.0.0.1:8000/v1/chat/completions",
        get_cfg=lambda: {"swarm_mode": "hub", "central_hub_allow_legacy_unsigned": True}, save_token=lambda _token: None)
    ws = WS()
    async def run():
        await client._handle_infer(ws, asyncio.Lock(), {"type": "infer", "req_id": "r1", "body": body}, "key")
    async def _meta(): return {"id": "worker"}
    try:
        asyncio.run(run())
    finally:
        hub_ws_client.httpx.AsyncClient = original_client
    assert captured[0][0].endswith("/v1/chat/completions")
    assert captured[0][1]["tools"] == body["tools"]
    assert captured[0][1]["tool_choice"] == "auto"
    assert ws.sent[-1]["type"] == "infer_result"
    assert not hasattr(client, "execute_tool")


def test_standard_empty_schemas_optional_parameters_and_strict_flags():
    base = {"model": "local", "messages": [{"role": "user", "content": "test"}]}
    for function in ({"name": "empty"}, {"name": "empty", "parameters": {}},
                     {"name": "empty", "parameters": {"type": "object", "properties": {"anything": {}}}, "strict": False}):
        body = {**base, "tools": [{"type": "function", "function": function}], "tool_choice": "auto"}
        assert normalize_inference_body(body) is not None
    assert normalize_inference_body({**base, "tools": [], "tool_choice": "auto"}) is not None
    assert normalize_inference_body({**base, "tools": [], "tool_choice": "required"}) is None
    malformed = {**base, "tools": [{"type": "function", "function": {"name": "x", "strict": "false"}}]}
    assert normalize_inference_body(malformed) is None
