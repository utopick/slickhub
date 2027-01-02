"""Mocked source/cache tests for hardware-aware HF and Reddit scouting."""
from __future__ import annotations

import asyncio
from pathlib import Path

import httpx

from core.adapters.model_scout import scout_models

HW = {"gpu_arch": {"arch": "ada", "label": "Ada"}, "vram_gb": 12, "ram_gb": 32, "disk_tier": "ssd", "disk_mb_s": 600}


def _handler(request: httpx.Request) -> httpx.Response:
    if request.url.path.endswith("/api/models"):
        return httpx.Response(200, json=[{"id": "example/friendly-model", "downloads": 20}])
    if request.url.path.endswith("/tree/main"):
        return httpx.Response(200, json=[
            {"type": "file", "path": "friendly-model-Q4_K_M.gguf", "size": 2 * 1024**3},
            {"type": "file", "path": "friendly-model-Q8_0.gguf", "size": 80 * 1024**3},
            {"type": "file", "path": "README.md", "size": 1000},
        ])
    if request.url.host == "www.reddit.com":
        return httpx.Response(200, json={"data": {"children": [{"data": {"title": "example/friendly-model is a useful local GGUF", "permalink": "/r/LocalLLaMA/comments/example/"}}]}})
    return httpx.Response(404)


def test_scout_filters_models_to_hardware_and_caches_results(tmp_path: Path) -> None:
    calls: list[str] = []
    transport = httpx.MockTransport(lambda req: (calls.append(req.url.path) or _handler(req)))
    factory = lambda **kwargs: httpx.AsyncClient(transport=transport, **kwargs)

    async def run() -> None:
        cache = tmp_path / "scout.json"
        fresh = await scout_models(HW, {"llama-server"}, cache, client_factory=factory)
        assert fresh["ok"] is True and fresh["cached"] is False
        assert [x["filename"] for x in fresh["suggestions"]] == ["friendly-model-Q4_K_M.gguf"]
        assert fresh["suggestions"][0]["reddit_mentions"] == 1
        count = len(calls)
        cached = await scout_models(HW, {"llama-server"}, cache, client_factory=lambda **_kw: (_ for _ in ()).throw(AssertionError("cache miss")))
        assert cached["cached"] is True
        assert len(calls) == count

    asyncio.run(run())


def test_scout_uses_matching_stale_cache_when_refresh_fails(tmp_path: Path) -> None:
    transport = httpx.MockTransport(_handler)
    factory = lambda **kwargs: httpx.AsyncClient(transport=transport, **kwargs)

    def fail_factory(**_kwargs):
        raise httpx.ConnectError("offline")

    async def run() -> None:
        cache = tmp_path / "scout.json"
        await scout_models(HW, {"llama-server"}, cache, client_factory=factory)
        stale = await scout_models(HW, {"llama-server"}, cache, refresh=True, client_factory=fail_factory)
        assert stale["cached"] is True
        assert stale["stale"] is True
        assert stale["suggestions"]

    asyncio.run(run())


def test_scout_can_recommend_download_even_before_engine_install(tmp_path: Path) -> None:
    transport = httpx.MockTransport(_handler)
    factory = lambda **kwargs: httpx.AsyncClient(transport=transport, **kwargs)

    async def run() -> None:
        result = await scout_models(HW, {"wizza"}, tmp_path / "scout.json", client_factory=factory)
        assert result["suggestions"]
        assert result["suggestions"][0]["engine"] == "llama-server"
    asyncio.run(run())

