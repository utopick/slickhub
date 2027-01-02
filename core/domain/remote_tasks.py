"""Authenticated, bounded inference-only tasks exchanged through the central hub.

This limits the protocol and request surface; it is not an OS sandbox for the local
model server, its plugins, or its process. Deployments must keep that runtime trusted.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import math
import re
import time
from collections import OrderedDict
from typing import Any

MAX_TASK_SECONDS = 180.0
MAX_BODY_BYTES = 256 * 1024
MAX_PROMPT_TOKENS = 32768
DEFAULT_TASK_TOKENS = 2048
MAX_TASK_TOKENS = 32768
MAX_CONCURRENT_PER_NODE = 2
MAX_QUEUED_PER_NODE = 8
_BODY_FIELDS = {"model", "messages", "stream", "max_tokens", "max_completion_tokens",
                "temperature", "top_p", "presence_penalty", "frequency_penalty", "seed", "stop",
                "tools", "tool_choice", "parallel_tool_calls", "response_format", "stream_options"}
_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$", re.ASCII)
_CALL_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$", re.ASCII)
_SCHEMA_KEYS = {"$schema", "title", "description", "type", "properties", "required", "items",
                "additionalProperties", "enum", "const", "default", "examples", "minimum", "maximum",
                "exclusiveMinimum", "exclusiveMaximum", "minLength", "maxLength", "pattern", "minItems",
                "maxItems", "uniqueItems", "minProperties", "maxProperties", "anyOf", "oneOf", "allOf"}


def _canonical(value: dict[str, Any]) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def sign_task(task: dict[str, Any], node_token: str) -> str:
    return hmac.new(node_token.encode(), _canonical(task), hashlib.sha256).hexdigest()


def verify_task(task: Any, signature: Any, node_token: str, *, now: float | None = None,
                expected_node_id: str | None = None) -> bool:
    if not isinstance(task, dict) or not isinstance(signature, str) or not node_token:
        return False
    try:
        issued = task["issued_at"]
        deadline = task["deadline"]
        now = time.time() if now is None else now
        if (isinstance(issued, bool) or not isinstance(issued, (int, float)) or not math.isfinite(issued) or
            isinstance(deadline, bool) or not isinstance(deadline, (int, float)) or not math.isfinite(deadline) or
            not isinstance(task.get("req_id"), str) or not task["req_id"] or
            issued > now + 5 or deadline <= now or deadline <= issued or deadline - issued > MAX_TASK_SECONDS or
            (expected_node_id is not None and task.get("node_id") != expected_node_id)):
            return False
        return hmac.compare_digest(sign_task(task, node_token), signature)
    except (KeyError, TypeError, ValueError, OverflowError):
        return False


def _valid_schema(schema: Any, *, depth: int = 0, budget: list[int] | None = None) -> bool:
    """Accept a bounded JSON Schema subset without references or extension keywords."""
    if budget is None:
        budget = [256]
    budget[0] -= 1
    if budget[0] < 0 or depth > 16 or not isinstance(schema, dict):
        return False
    if any(not isinstance(key, str) or key not in _SCHEMA_KEYS for key in schema):
        return False
    if "$ref" in schema or "$schema" in schema and not isinstance(schema["$schema"], str):
        return False
    if "type" in schema:
        types = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not types or any(t not in ("object", "array", "string", "number", "integer", "boolean", "null") for t in types):
            return False
    for key in ("title", "description"):
        if key in schema and (not isinstance(schema[key], str) or len(schema[key]) > 8192):
            return False
    if "properties" in schema:
        props = schema["properties"]
        if not isinstance(props, dict) or len(props) > 128 or any(not isinstance(k, str) or len(k) > 128 for k in props):
            return False
        if any(not _valid_schema(v, depth=depth + 1, budget=budget) for v in props.values()):
            return False
    if "required" in schema:
        required = schema["required"]
        if not isinstance(required, list) or len(required) > 128 or any(not isinstance(x, str) or len(x) > 128 for x in required):
            return False
        if len(set(required)) != len(required) or any(x not in schema.get("properties", {}) for x in required):
            return False
    for key in ("items", "additionalProperties"):
        if key in schema and not isinstance(schema[key], bool) and not _valid_schema(schema[key], depth=depth + 1, budget=budget):
            return False
    for key in ("anyOf", "oneOf", "allOf"):
        if key in schema and (not isinstance(schema[key], list) or not 1 <= len(schema[key]) <= 16 or
                              any(not _valid_schema(x, depth=depth + 1, budget=budget) for x in schema[key])):
            return False
    if "enum" in schema and (not isinstance(schema["enum"], list) or len(schema["enum"]) > 128):
        return False
    for key in ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"):
        if key in schema and (isinstance(schema[key], bool) or not isinstance(schema[key], (int, float)) or not math.isfinite(schema[key])):
            return False
    for key in ("minLength", "maxLength", "minItems", "maxItems", "minProperties", "maxProperties"):
        if key in schema and (isinstance(schema[key], bool) or not isinstance(schema[key], int) or not 0 <= schema[key] <= 100000):
            return False
    for key in ("pattern",):
        if key in schema and (not isinstance(schema[key], str) or len(schema[key]) > 512):
            return False
    for key in ("uniqueItems",):
        if key in schema and not isinstance(schema[key], bool):
            return False
    return True


def normalize_inference_body(body: Any) -> dict[str, Any] | None:
    """Return an allowlisted, bounded generation body or None for unsafe input."""
    if not isinstance(body, dict) or any(not isinstance(k, str) or k not in _BODY_FIELDS for k in body):
        return None
    try:
        if len(_canonical(body)) > MAX_BODY_BYTES:
            return None
    except (TypeError, ValueError, UnicodeError, RecursionError):
        return None
    if not isinstance(body.get("model"), str) or not body["model"].strip():
        return None
    tools: dict[str, dict[str, Any]] = {}
    if "tools" in body:
        raw_tools = body["tools"]
        if not isinstance(raw_tools, list) or len(raw_tools) > 64:
            return None
        clean_tools = []
        for tool in raw_tools:
            if not isinstance(tool, dict) or set(tool) != {"type", "function"} or tool.get("type") != "function":
                return None
            fn = tool["function"]
            if not isinstance(fn, dict) or set(fn) - {"name", "description", "parameters", "strict"} or "name" not in fn:
                return None
            name, desc, params = fn["name"], fn.get("description", ""), fn.get("parameters", {"type": "object", "properties": {}})
            if not isinstance(name, str) or not _NAME_RE.fullmatch(name) or name in tools:
                return None
            if not isinstance(desc, str) or len(desc) > 8192 or not _valid_schema(params):
                return None
            safe_fn = {"name": name, "description": desc, "parameters": params}
            if "strict" in fn:
                if not isinstance(fn["strict"], bool):
                    return None
                safe_fn["strict"] = fn["strict"]
            clean_tools.append({"type": "function", "function": safe_fn})
            tools[name] = safe_fn
    if "tool_choice" in body:
        choice = body["tool_choice"]
        if isinstance(choice, str):
            if choice not in ("none", "auto", "required") or choice == "required" and not tools:
                return None
        elif not (isinstance(choice, dict) and set(choice) == {"type", "function"} and choice.get("type") == "function" and
                  isinstance(choice.get("function"), dict) and set(choice["function"]) == {"name"} and
                  isinstance(choice["function"].get("name"), str) and choice["function"]["name"] in tools):
            return None
    if "parallel_tool_calls" in body and not isinstance(body["parallel_tool_calls"], bool):
        return None

    messages = body.get("messages")
    if not isinstance(messages, list) or not messages or len(messages) > 128:
        return None
    clean_messages: list[dict[str, Any]] = []
    pending: dict[str, str] = {}
    used_ids: set[str] = set()
    for message in messages:
        if not isinstance(message, dict):
            return None
        role = message.get("role")
        allowed = {"system", "developer", "user", "assistant", "tool"}
        if role not in allowed:
            return None
        if role == "tool":
            if set(message) - {"role", "content", "tool_call_id", "name"} or not {"role", "content", "tool_call_id"} <= set(message):
                return None
            call_id = message["tool_call_id"]
            if not isinstance(call_id, str) or not _CALL_ID_RE.fullmatch(call_id) or not isinstance(message["content"], str) or call_id not in pending:
                return None
            out = {"role": role, "content": message["content"], "tool_call_id": call_id}
            if "name" in message:
                if message["name"] != pending[call_id]:
                    return None
                out["name"] = message["name"]
            pending.pop(call_id)
            clean_messages.append(out)
            continue
        if pending or set(message) - {"role", "content", "name", "tool_calls"} or "content" not in message:
            return None
        content = message["content"]
        if "name" in message and (not isinstance(message["name"], str) or not _NAME_RE.fullmatch(message["name"])):
            return None
        out = {"role": role, "content": content}
        if "name" in message:
            out["name"] = message["name"]
        calls = message.get("tool_calls")
        if role == "assistant" and calls is not None:
            if not isinstance(calls, list) or not calls or len(calls) > 64 or content is not None and not isinstance(content, str):
                return None
            safe_calls = []
            for call in calls:
                if not isinstance(call, dict) or set(call) != {"id", "type", "function"} or call.get("type") != "function":
                    return None
                call_id, fn = call["id"], call["function"]
                if not isinstance(call_id, str) or not _CALL_ID_RE.fullmatch(call_id) or call_id in used_ids or not isinstance(fn, dict) or set(fn) != {"name", "arguments"}:
                    return None
                fn_name, arguments = fn.get("name"), fn.get("arguments")
                if not isinstance(fn_name, str) or fn_name not in tools or not isinstance(arguments, str):
                    return None
                try:
                    parsed_arguments = json.loads(arguments, parse_constant=lambda _value: (_ for _ in ()).throw(ValueError("invalid JSON constant")))
                except (TypeError, ValueError, RecursionError):
                    return None
                if not isinstance(parsed_arguments, dict):
                    return None
                used_ids.add(call_id)
                pending[call_id] = fn["name"]
                safe_calls.append({"id": call_id, "type": "function", "function": {"name": fn["name"], "arguments": fn["arguments"]}})
            out["tool_calls"] = safe_calls
        elif not isinstance(content, str) or "tool_calls" in message:
            return None
        clean_messages.append(out)
    if "stream" in body and not isinstance(body["stream"], bool):
        return None
    if "max_tokens" in body and "max_completion_tokens" in body and body["max_tokens"] != body["max_completion_tokens"]:
        return None
    raw_tokens = body.get("max_tokens", body.get("max_completion_tokens", DEFAULT_TASK_TOKENS))
    if isinstance(raw_tokens, bool) or not isinstance(raw_tokens, int) or not 1 <= raw_tokens <= MAX_TASK_TOKENS:
        return None
    clean: dict[str, Any] = {"model": body["model"], "messages": clean_messages,
                             "stream": body.get("stream", False), "max_tokens": raw_tokens}
    if "tools" in body: clean["tools"] = clean_tools
    if "tool_choice" in body: clean["tool_choice"] = body["tool_choice"]
    if "parallel_tool_calls" in body: clean["parallel_tool_calls"] = body["parallel_tool_calls"]
    numeric_bounds = {"temperature": (0.0, 2.0), "top_p": (0.0, 1.0), "presence_penalty": (-2.0, 2.0), "frequency_penalty": (-2.0, 2.0)}
    for key, (minimum, maximum) in numeric_bounds.items():
        if key in body:
            value = body[key]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not minimum <= value <= maximum:
                return None
            clean[key] = value
    if "seed" in body:
        value = body["seed"]
        if isinstance(value, bool) or not isinstance(value, int): return None
        clean["seed"] = value
    if "stop" in body:
        value = body["stop"]
        if not isinstance(value, str) and (not isinstance(value, list) or len(value) > 4 or any(not isinstance(x, str) for x in value)): return None
        clean["stop"] = value
    if "response_format" in body:
        fmt = body["response_format"]
        if not isinstance(fmt, dict) or fmt.get("type") not in ("json_object", "json_schema"): return None
        if fmt["type"] == "json_object":
            if set(fmt) != {"type"}: return None
        else:
            if set(fmt) != {"type", "json_schema"} or not isinstance(fmt["json_schema"], dict): return None
            spec = fmt["json_schema"]
            if set(spec) - {"name", "description", "schema", "strict"} or not {"name", "schema"} <= set(spec): return None
            if not isinstance(spec["name"], str) or not _NAME_RE.fullmatch(spec["name"]) or not _valid_schema(spec["schema"]): return None
            if "description" in spec and (not isinstance(spec["description"], str) or len(spec["description"]) > 2048): return None
            if "strict" in spec and not isinstance(spec["strict"], bool): return None
        clean["response_format"] = fmt
    if "stream_options" in body:
        options = body["stream_options"]
        if not isinstance(options, dict) or set(options) != {"include_usage"} or not isinstance(options["include_usage"], bool): return None
        clean["stream_options"] = options
    return clean


def inference_body_ok(body: Any) -> bool:
    return normalize_inference_body(body) is not None


class TaskLimiter:
    """FIFO admission gate with a hard bound on active plus waiting tasks."""
    def __init__(self, concurrent: int = MAX_CONCURRENT_PER_NODE, queued: int = MAX_QUEUED_PER_NODE):
        self._sem = asyncio.Semaphore(concurrent)
        self._lock = asyncio.Lock()
        self._waiting = 0
        self._queued_limit = queued
        self._token_window_started = time.monotonic()
        self._tokens_in_window = 0
        self._token_window_limit = 65536

    async def acquire(self, token_reservation: int = DEFAULT_TASK_TOKENS, *, deadline: float | None = None) -> bool:
        queued = False
        acquired = False
        async with self._lock:
            now = time.monotonic()
            if now - self._token_window_started >= 60:
                self._token_window_started = now
                self._tokens_in_window = 0
            reservation = max(1, min(MAX_TASK_TOKENS, int(token_reservation)))
            if self._tokens_in_window + reservation > self._token_window_limit:
                return False
            if self._sem.locked() and self._waiting >= self._queued_limit:
                return False
            if deadline is not None and deadline <= time.time():
                return False
            self._tokens_in_window += reservation
            reserved_window = self._token_window_started
            if not self._sem.locked():
                # Reserve immediately while holding the admission lock. Scheduling
                # wait_for here lets a burst observe the same free slots repeatedly.
                await self._sem.acquire()
                return True
            self._waiting += 1
            queued = True
        try:
            if deadline is None:
                await self._sem.acquire()
            else:
                remaining = deadline - time.time()
                if remaining <= 0:
                    return False
                try:
                    await asyncio.wait_for(self._sem.acquire(), remaining)
                except asyncio.TimeoutError:
                    return False
            acquired = True
            return True
        finally:
            if queued:
                async with self._lock:
                    self._waiting -= 1
                    if not acquired and self._token_window_started == reserved_window:
                        self._tokens_in_window = max(0, self._tokens_in_window - reservation)

    def release(self) -> None:
        self._sem.release()


class ReplayCache:
    def __init__(self, max_entries: int = 2048):
        self._seen: OrderedDict[str, float] = OrderedDict()
        self._max = max_entries

    def accept(self, req_id: str, deadline: float, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        for key, expiry in list(self._seen.items()):
            if expiry <= now:
                self._seen.pop(key, None)
        if (not req_id or isinstance(deadline, bool) or not isinstance(deadline, (int, float)) or
                not math.isfinite(deadline) or req_id in self._seen or deadline <= now or len(self._seen) >= self._max):
            return False
        self._seen[req_id] = deadline
        return True
