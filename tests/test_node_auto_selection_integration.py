"""Mocked API-level coverage for the automatic join selector (no engine launches)."""
from __future__ import annotations

import asyncio
from unittest.mock import patch

import server

HW = {"gpu_arch": {"arch": "ada", "label": "Ada"}, "vram_gb": 12, "ram_gb": 32}


def test_join_selection_starts_only_safe_engine_with_local_model() -> None:
    state = {"download_dir": "/mock/models", "node_auto_model_selection": True}
    starts: list[str] = []

    async def fake_models():
        return {"endpoints": []}

    def fake_scan(_cfg):
        return {"models": [{"name": "chat.gguf", "path": "/mock/models/chat.gguf", "ext": ".gguf", "size_bytes": 2 * 1024**3, "loadable": True}]}

    async def fake_start(eid: str):
        starts.append(eid)
        return {"ok": True}

    async def run() -> None:
        with patch.object(server, "load_config", side_effect=lambda: dict(state)), \
             patch.object(server, "save_config", side_effect=lambda cfg: state.update(cfg)), \
             patch.object(server, "models", side_effect=fake_models), \
             patch.object(server, "scan_local_models", side_effect=fake_scan), \
             patch.object(server, "_detect_hw_profile", return_value=HW), \
             patch.object(server, "_engine_running_procs", return_value=[]), \
             patch.object(server, "_find_engine_path", return_value="mock-bin"), \
             patch.object(server, "engine_start", side_effect=fake_start):
            result = await server._run_node_auto_selection()
        assert result["action"] == "started"
        assert starts == ["llama-server"]
        assert state["llama_model"] == "/mock/models/chat.gguf"
        assert "wizza" not in starts

    asyncio.run(run())


def test_loaded_model_is_kept_without_engine_restart() -> None:
    state = {"download_dir": "/mock/models", "node_auto_model_selection": True}
    starts: list[str] = []

    async def fake_models():
        return {"endpoints": [{"formula": "ollama", "loaded_models": ["already-hot"]}]}

    def fake_scan(_cfg):
        return {"models": []}

    async def fake_start(eid: str):
        starts.append(eid)
        return {"ok": True}

    async def run() -> None:
        with patch.object(server, "load_config", side_effect=lambda: dict(state)), \
             patch.object(server, "save_config", side_effect=lambda cfg: state.update(cfg)), \
             patch.object(server, "models", side_effect=fake_models), \
             patch.object(server, "scan_local_models", side_effect=fake_scan), \
             patch.object(server, "_detect_hw_profile", return_value=HW), \
             patch.object(server, "_engine_running_procs", return_value=[]), \
             patch.object(server, "_find_engine_path", return_value=None), \
             patch.object(server, "engine_start", side_effect=fake_start):
            result = await server._run_node_auto_selection()
        assert result["action"] == "keep_loaded"
        assert result["model"] == "already-hot"
        assert starts == []

    asyncio.run(run())


def test_wizza_process_blocks_auto_start_when_model_health_is_empty() -> None:
    state = {"download_dir": "/mock/models", "node_auto_model_selection": True}
    starts: list[str] = []

    async def no_models():
        return {"endpoints": []}

    def running(eid: str):
        return [{"pid": 900}] if eid == "wizza" else []

    async def fake_start(eid: str):
        starts.append(eid)
        return {"ok": True}

    async def run() -> None:
        with patch.object(server, "load_config", side_effect=lambda: dict(state)), \
             patch.object(server, "save_config", side_effect=lambda cfg: state.update(cfg)), \
             patch.object(server, "models", side_effect=no_models), \
             patch.object(server, "scan_local_models", return_value={"models": [{"name": "chat.gguf", "path": "/mock/chat.gguf", "ext": ".gguf", "size_bytes": 2 * 1024**3, "loadable": True}]}), \
             patch.object(server, "_detect_hw_profile", return_value=HW), \
             patch.object(server, "_engine_running_procs", side_effect=running), \
             patch.object(server, "_find_engine_path", return_value="mock-bin"), \
             patch.object(server, "engine_start", side_effect=fake_start):
            result = await server._run_node_auto_selection()
        assert result["action"] == "keep_running"
        assert result["engine"] == "wizza"
        assert starts == []

    asyncio.run(run())
