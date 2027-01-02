import asyncio
import time
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.domain.remote_tasks import (
    DEFAULT_TASK_TOKENS, MAX_TASK_TOKENS, ReplayCache, TaskLimiter, inference_body_ok,
    normalize_inference_body, sign_task, verify_task,
)
from core.adapters.hub_ws_client import CentralHubClient


def test_signed_task_expiry_tamper_and_node_scope():
    now = time.time()
    task = {"req_id": "r1", "node_id": "node-a", "issued_at": now, "deadline": now + 30,
            "body": {"model": "local"}}
    signature = sign_task(task, "node-key")
    assert verify_task(task, signature, "node-key", now=now, expected_node_id="node-a")
    assert not verify_task(task, signature, "other-key", now=now)
    assert not verify_task(task, signature, "node-key", now=now, expected_node_id="node-b")
    assert not verify_task({**task, "issued_at": float("nan")}, signature, "node-key", now=now)
    assert not verify_task({**task, "deadline": float("inf")}, signature, "node-key", now=now)
    assert not verify_task({**task, "deadline": now + 181}, signature, "node-key", now=now)
    changed = {**task, "deadline": now + 31}
    assert not verify_task(changed, signature, "node-key", now=now)
    assert not verify_task(task, signature, "node-key", now=now + 31)


def test_replay_cache_rejects_duplicate_and_never_evicts_live_entries():
    cache = ReplayCache(max_entries=2)
    assert cache.accept("x", 20, now=10)
    assert not cache.accept("x", 20, now=10)
    assert cache.accept("y", 40, now=10)
    assert not cache.accept("z", 50, now=10)
    assert cache.accept("z", 50, now=21)
    assert not cache.accept("y", 40, now=21)


def test_inference_allowlist_rejects_unknown_multimedia_and_unsafe_scalars():
    good = {"model": "local", "messages": [{"role": "user", "content": "hello"}], "max_tokens": 30}
    assert inference_body_ok(good)
    normalized = normalize_inference_body({"model": "local", "messages": good["messages"]})
    assert normalized["max_tokens"] == DEFAULT_TASK_TOKENS
    assert not inference_body_ok({**good, "tools": [{"type": "function"}]})
    assert not inference_body_ok({**good, "runtime": {"shell": True}})
    assert not inference_body_ok({"model": "local", "messages": [{"role": "assistant", "content": [{"type": "image_url", "image_url": "https://bad"}]}]})
    assert not inference_body_ok({"model": "local", "messages": [{"role": "user", "content": "x", "image": "https://bad"}]})
    assert not inference_body_ok({**good, "max_tokens": 80, "max_completion_tokens": 81})
    assert not inference_body_ok({**good, "max_tokens": True})
    assert not inference_body_ok({**good, "temperature": float("nan")})
    assert not inference_body_ok({**good, "top_p": "0.5"})
    assert not inference_body_ok({"model": "local", "messages": [{"role": "user", "content": "x"}], "stream": 1})
    assert not inference_body_ok({"model": "local", "messages": [{"role": "user", "content": "x"}], "max_tokens": MAX_TASK_TOKENS + 1})


def test_worker_requires_signed_tasks_by_default_and_reports_invalid_signatures():
    class _WS:
        def __init__(self):
            self.sent = []

        async def send(self, raw):
            self.sent.append(__import__("json").loads(raw))

    async def run():
        client = CentralHubClient(
            get_node_meta=lambda: _meta(), get_local_chat_url=lambda: "http://unused",
            get_cfg=lambda: {"swarm_mode": "hub"}, save_token=lambda _token: None,
        )
        ws = _WS()
        lock = asyncio.Lock()
        await client._handle_infer(ws, lock, {"type": "infer", "req_id": "unsigned", "body": {
            "model": "local", "messages": [{"role": "user", "content": "x"}],
        }}, "key")
        assert ws.sent[-1]["error"] == "Unsigned remote tasks are disabled"
        await client._handle_infer(ws, lock, {"type": "infer", "req_id": "bad-signature", "envelope": {
            "task": {"req_id": "bad-signature"}, "signature": "invalid",
        }}, "key")
        assert ws.sent[-1]["error"] == "Invalid signed task"

    async def _meta():
        return {"id": "worker-one"}

    asyncio.run(run())


def test_limiter_caps_active_queue_quota_timeout_and_cancellation():

    async def run():
        limiter = TaskLimiter(concurrent=1, queued=1)
        assert await limiter.acquire(32768)
        waiting = asyncio.create_task(limiter.acquire(32768))
        await asyncio.sleep(0)
        assert not await limiter.acquire(1)
        waiting.cancel()
        try:
            await waiting
        except asyncio.CancelledError:
            pass
        limiter.release()

        cancel_limiter = TaskLimiter(concurrent=1, queued=2)
        assert await cancel_limiter.acquire(1)
        cancelled = asyncio.create_task(cancel_limiter.acquire(1))
        await asyncio.sleep(0)
        cancelled.cancel()
        try:
            await cancelled
        except asyncio.CancelledError:
            pass
        cancel_limiter.release()
        assert await cancel_limiter.acquire(1)
        cancel_limiter.release()

        deadline_limiter = TaskLimiter(concurrent=1, queued=2)
        assert await deadline_limiter.acquire(1)
        assert not await deadline_limiter.acquire(1, deadline=time.time() + 0.02)
        deadline_limiter.release()

    asyncio.run(run())


def test_limiter_bounds_simultaneous_burst_before_wait_for_schedules():
    async def run():
        limiter = TaskLimiter(concurrent=2, queued=3)
        tasks = [asyncio.create_task(limiter.acquire(1, deadline=time.time() + 1)) for _ in range(30)]
        await asyncio.sleep(.01)
        assert limiter._waiting == 3
        assert sum(t.done() and t.result() is False for t in tasks) == 25
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        assert limiter._waiting == 0
        assert limiter._tokens_in_window == 2
        limiter.release()
        limiter.release()
        assert limiter._sem._value == 2
    asyncio.run(run())


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok  {name}")
