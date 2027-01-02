"""Mocked Quick Load pipeline test; no downloads, installs, or engines are run."""
from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from unittest.mock import patch

import server


def test_quick_load_pipeline_reuses_download_launch_and_sync_apis() -> None:
    state = {"download_dir": tempfile.gettempdir(), "node_onboarding_profile": "balanced"}
    tmp = Path(tempfile.gettempdir()) / "slickhub-quick-load-mock.gguf"
    tmp.write_bytes(b"mock model")
    download_id = "mock-dl"
    server._downloads[download_id] = {"id": download_id, "status": "completed", "dest_path": str(tmp), "downloaded_bytes": 2 * 1024**3, "total_bytes": 2 * 1024**3}
    calls: list[str] = []

    async def fake_download(_req):
        calls.append("download")
        return {"ok": True, "download": {"id": download_id, "status": "completed"}}

    async def fake_load(req):
        calls.append(f"launch:{req.formula}")
        assert req.model_path == str(tmp)
        return {"ok": True, "message": "loaded"}

    async def fake_sync(_req):
        calls.append("sync")
        return {"ok": True}

    async def run() -> None:
        with patch.object(server, "load_config", side_effect=lambda: dict(state)), \
             patch.object(server, "_detect_hw_profile", return_value={"gpu_arch": {"arch": "ada", "label": "Ada"}, "vram_gb": 12, "ram_gb": 32}), \
             patch.object(server, "_active_inference_engines", return_value=set()), \
             patch.object(server, "start_download", side_effect=fake_download), \
             patch.object(server, "_find_engine_path", return_value="mock llama-server"), \
             patch.object(server, "load_model_action", side_effect=fake_load), \
             patch.object(server, "sync_hermes_models", side_effect=fake_sync), \
             patch.object(server, "sync_pi_models", side_effect=fake_sync):
            response = await server.api_quick_load(server.QuickLoadRequest(
                repo="example/test-model", hf_path="model-Q4.gguf", filename="model-Q4.gguf",
                url="https://huggingface.co/example/test-model/resolve/main/model-Q4.gguf?download=true",
                expected_size=2 * 1024**3,
            ))
            await server._QUICK_LOAD_TASKS[response["job"]["id"]]
            job = server._QUICK_LOADS[response["job"]["id"]]
        assert job["status"] == "completed"
        assert calls == ["download", "launch:llama-server", "sync", "sync"]

    try:
        asyncio.run(run())
    finally:
        server._downloads.pop(download_id, None)
        for key in [k for k, v in server._QUICK_LOADS.items() if v.get("download_id") == download_id]:
            server._QUICK_LOADS.pop(key, None)
            server._QUICK_LOAD_TASKS.pop(key, None)
        tmp.unlink(missing_ok=True)


def test_quick_load_rejects_non_huggingface_urls_before_download() -> None:
    async def run() -> None:
        with patch.object(server, "start_download") as download:
            try:
                await server.api_quick_load(server.QuickLoadRequest(
                    repo="example/model", hf_path="model.gguf", filename="model.gguf",
                    url="https://attacker.invalid/model.gguf", expected_size=2 * 1024**3,
                ))
            except server.HTTPException as exc:
                assert exc.status_code == 400
            else:
                raise AssertionError("unsafe source was accepted")
            download.assert_not_called()

    asyncio.run(run())


def test_quick_load_reports_wizza_resource_busy_before_downloading() -> None:
    async def run() -> None:
        with patch.object(server, "load_config", return_value={"download_dir": tempfile.gettempdir()}), \
             patch.object(server, "_detect_hw_profile", return_value={"gpu_arch": {"arch": "ada", "label": "Ada"}, "vram_gb": 12, "ram_gb": 32}), \
             patch.object(server, "_active_inference_engines", return_value={"wizza"}), \
             patch.object(server, "start_download") as download:
            try:
                await server.api_quick_load(server.QuickLoadRequest(
                    repo="example/model", hf_path="model.gguf", filename="model.gguf",
                    url="https://huggingface.co/example/model/resolve/main/model.gguf", expected_size=2 * 1024**3,
                ))
            except server.HTTPException as exc:
                assert exc.status_code == 409 and "wizza" in str(exc.detail)
            else:
                raise AssertionError("Quick Load ignored active Wizza")
            download.assert_not_called()
    asyncio.run(run())
