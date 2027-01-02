"""Authenticated inference tasks exchanged through the central Hub.

The Hub signs tasks and workers verify their origin and deadline. Request bodies
are forwarded to the local OpenAI-compatible engine without payload normalization.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import math
import time
from collections import OrderedDict
from typing import Any

MAX_TASK_SECONDS = 180.0
DEFAULT_TASK_TOKENS = 2048
MAX_TASK_TOKENS = 32768
MAX_CONCURRENT_PER_NODE = 2
MAX_QUEUED_PER_NODE = 8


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


def token_reservation(body: Any) -> int:
    """Choose a safe quota reservation without changing or rejecting the request body."""
    value = body.get("max_tokens", body.get("max_completion_tokens", DEFAULT_TASK_TOKENS)) if isinstance(body, dict) else DEFAULT_TASK_TOKENS
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return DEFAULT_TASK_TOKENS
    return min(MAX_TASK_TOKENS, value)


class TaskLimiter:
    """FIFO admission gate with a hard bound on active plus waiting requests."""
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
