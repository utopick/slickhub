import asyncio
import time

from core.domain.remote_tasks import ReplayCache, TaskLimiter, inference_body_ok, sign_task, verify_task


def test_signed_task_expiry_and_tamper():
    now = time.time()
    task = {"req_id": "r1", "issued_at": now, "deadline": now + 30, "body": {}}
    signature = sign_task(task, "node-key")
    assert verify_task(task, signature, "node-key", now=now)
    assert not verify_task(task, signature, "other-key", now=now)
    changed = {**task, "deadline": now + 31}
    assert not verify_task(changed, signature, "node-key", now=now)
    assert not verify_task(task, signature, "node-key", now=now + 31)


def test_replay_cache_rejects_duplicate_and_expires():
    cache = ReplayCache()
    assert cache.accept("x", 20, now=10)
    assert not cache.accept("x", 20, now=10)
    assert cache.accept("x", 40, now=21)


def test_inference_allowlist_rejects_tools_and_bounds_payload():
    good = {"model": "local", "messages": [{"role": "user", "content": "hello"}], "max_tokens": 30}
    assert inference_body_ok(good)
    assert not inference_body_ok({**good, "tools": [{"type": "function"}]})
    assert not inference_body_ok({"messages": [{"role": "assistant", "content": "x", "tool_calls": []}]})
    assert not inference_body_ok({"messages": [{"role": "user", "content": "x"}], "max_tokens": 999999})


def test_task_limiter_caps_active_and_waiting():
    async def run():
        limiter = TaskLimiter(concurrent=1, queued=1)
        assert await limiter.acquire()
        waiting = asyncio.create_task(limiter.acquire())
        await asyncio.sleep(0)
        assert not await limiter.acquire()
        limiter.release()
        assert await waiting
        limiter.release()
    asyncio.run(run())
