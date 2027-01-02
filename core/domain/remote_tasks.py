"""Authenticated, bounded inference-only tasks exchanged through the central hub.

This limits the protocol and request surface; it is not an OS sandbox for the local
model server, its plugins, or its process. Deployments must keep that runtime trusted.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
from collections import OrderedDict
from typing import Any

MAX_TASK_SECONDS = 180.0
MAX_BODY_BYTES = 256 * 1024
MAX_PROMPT_TOKENS = 32768
MAX_CONCURRENT_PER_NODE = 2
MAX_QUEUED_PER_NODE = 8


def _canonical(value: dict[str, Any]) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def sign_task(task: dict[str, Any], node_token: str) -> str:
    return hmac.new(node_token.encode(), _canonical(task), hashlib.sha256).hexdigest()


def verify_task(task: Any, signature: Any, node_token: str, *, now: float | None = None) -> bool:
    if not isinstance(task, dict) or not isinstance(signature, str) or not node_token:
        return False
    try:
        issued = float(task["issued_at"])
        deadline = float(task["deadline"])
        now = time.time() if now is None else now
        if not task.get("req_id") or issued > now + 5 or deadline <= now or deadline - issued > MAX_TASK_SECONDS:
            return False
        return hmac.compare_digest(sign_task(task, node_token), signature)
    except (KeyError, TypeError, ValueError):
        return False


def inference_body_ok(body: Any) -> bool:
    """Allow only bounded OpenAI chat text payloads; explicitly reject tool execution fields."""
    if not isinstance(body, dict) or len(_canonical(body)) > MAX_BODY_BYTES:
        return False
    if any(k in body for k in ("tools", "tool_choice", "functions", "function_call", "response_format")):
        return False
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages or len(messages) > 128:
        return False
    if any(not isinstance(m, dict) or m.get("role") not in ("system", "user", "assistant") or
           not isinstance(m.get("content"), (str, list)) or
           any(k in m for k in ("tool_calls", "function_call", "function")) for m in messages):
        return False
    try:
        max_tokens = int(body.get("max_tokens", body.get("max_completion_tokens", 2048)))
    except (TypeError, ValueError):
        return False
    return 1 <= max_tokens <= MAX_PROMPT_TOKENS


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

    async def acquire(self, token_reservation: int = 2048) -> bool:
        queued = False
        async with self._lock:
            now = time.monotonic()
            if now - self._token_window_started >= 60:
                self._token_window_started = now
                self._tokens_in_window = 0
            reservation = max(1, min(MAX_PROMPT_TOKENS, int(token_reservation)))
            if self._tokens_in_window + reservation > self._token_window_limit:
                return False
            if self._sem.locked() and self._waiting >= self._queued_limit:
                return False
            self._tokens_in_window += reservation
            if self._sem.locked():
                self._waiting += 1
                queued = True
        try:
            await self._sem.acquire()
            return True
        finally:
            if queued:
                async with self._lock:
                    self._waiting -= 1

    def release(self) -> None:
        self._sem.release()


class ReplayCache:
    def __init__(self, max_entries: int = 2048):
        self._seen: OrderedDict[str, float] = OrderedDict()
        self._max = max_entries

    def accept(self, req_id: str, deadline: float, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        while self._seen and next(iter(self._seen.values())) <= now:
            self._seen.popitem(last=False)
        if not req_id or req_id in self._seen or deadline <= now:
            return False
        self._seen[req_id] = deadline
        while len(self._seen) > self._max:
            self._seen.popitem(last=False)
        return True
