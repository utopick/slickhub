"""Mocked wizard prepare lifecycle; no engine install or process is launched."""
from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from unittest.mock import patch

import server

HW = {"gpu_arch": {"arch": "ada", "label": "Ada"}, "vram_gb": 12, "ram_gb": 32}


def test_prepare_tracks_and_starts_selected_local_model() -> None:
    model = Path(tempfile.gettempdir()) / "slickhub-onboarding-mock.gguf"
    model.write_bytes(b"mock")
    cfg = {"download_dir": tempfile.gettempdir()}

    async def start(engine):
        return {"ok": engine == "llama-server"}

    async def run() -> None:
        with patch.object(server, "load_config", side_effect=lambda: dict(cfg)), \
             patch.object(server, "save_config", side_effect=lambda value: cfg.update(value)), \
             patch.object(server, "scan_local_models", return_value={"models": [{"path": str(model), "name": model.name, "ext": ".gguf", "size_bytes": 2 * 1024**3, "loadable": True}]}), \
             patch.object(server, "_detect_hw_profile", return_value=HW), \
             patch.object(server, "_active_inference_engines", return_value=set()), \
             patch.object(server, "_find_engine_path", return_value="mock executable"), \
             patch.object(server, "_engine_running_procs", return_value=[]), \
             patch.object(server, "engine_start", side_effect=start):
            response = await server.onboarding_prepare(server.OnboardingPrepareRequest(engine="llama-server", model_path=str(model)))
            job_id = response["job"]["id"]
            await server._ONBOARDING_PREPARE_TASKS[job_id]
        assert server._ONBOARDING_PREPARES[job_id]["status"] == "ready"
        assert cfg["llama_model"] == str(model.resolve())

    try:
        asyncio.run(run())
    finally:
        model.unlink(missing_ok=True)
        for job_id in list(server._ONBOARDING_PREPARES):
            if server._ONBOARDING_PREPARES[job_id].get("model_path") == str(model.resolve()):
                server._ONBOARDING_PREPARES.pop(job_id, None)
                server._ONBOARDING_PREPARE_TASKS.pop(job_id, None)


def test_prepare_leaves_existing_engine_untouched() -> None:
    model = Path(tempfile.gettempdir()) / "slickhub-onboarding-running.gguf"
    model.write_bytes(b"mock")
    cfg = {"download_dir": tempfile.gettempdir()}
    starts: list[str] = []

    async def run() -> None:
        with patch.object(server, "load_config", side_effect=lambda: dict(cfg)), \
             patch.object(server, "save_config", side_effect=lambda value: cfg.update(value)), \
             patch.object(server, "scan_local_models", return_value={"models": [{"path": str(model), "name": model.name, "ext": ".gguf", "size_bytes": 2 * 1024**3, "loadable": True}]}), \
             patch.object(server, "_detect_hw_profile", return_value=HW), \
             patch.object(server, "_active_inference_engines", return_value={"llama-server"}), \
             patch.object(server, "_find_engine_path", return_value="mock executable"), \
             patch.object(server, "_engine_running_procs", return_value=[{"pid": 1}]), \
             patch.object(server, "engine_start", side_effect=lambda engine: starts.append(engine)):
            response = await server.onboarding_prepare(server.OnboardingPrepareRequest(engine="llama-server", model_path=str(model)))
            job_id = response["job"]["id"]
            await server._ONBOARDING_PREPARE_TASKS[job_id]
        job = server._ONBOARDING_PREPARES[job_id]
        assert job["status"] == "ready" and job["action"] == "kept_running"
        assert starts == [] and "llama_model" not in cfg

    try:
        asyncio.run(run())
    finally:
        model.unlink(missing_ok=True)
        for job_id in list(server._ONBOARDING_PREPARES):
            if server._ONBOARDING_PREPARES[job_id].get("model_path") == str(model.resolve()):
                server._ONBOARDING_PREPARES.pop(job_id, None)
                server._ONBOARDING_PREPARE_TASKS.pop(job_id, None)


def test_prepare_rejects_wizza_incompatible_models_and_oversized_models() -> None:
    async def run() -> None:
        request = lambda engine, path: server.OnboardingPrepareRequest(engine=engine, model_path=path)
        for engine, path in (("wizza", "/tmp/model.gguf"), ("llama-server", "/tmp/model.safetensors")):
            try:
                await server.onboarding_prepare(request(engine, path))
            except server.HTTPException as exc:
                assert exc.status_code == 400
            else:
                raise AssertionError(f"Unsupported request accepted: {engine} {path}")

        model = Path(tempfile.gettempdir()) / "slickhub-onboarding-too-big.gguf"
        model.write_bytes(b"mock")
        try:
            with patch.object(server, "load_config", return_value={"download_dir": tempfile.gettempdir()}), \
                 patch.object(server, "scan_local_models", return_value={"models": [{"path": str(model), "name": model.name, "ext": ".gguf", "size_bytes": 100 * 1024**3, "loadable": True}]}), \
                 patch.object(server, "_detect_hw_profile", return_value={"gpu_arch": {"arch": "ada", "label": "Ada"}, "vram_gb": 4, "ram_gb": 8}), \
                 patch.object(server, "engine_install") as install:
                try:
                    await server.onboarding_prepare(request("llama-server", str(model)))
                except server.HTTPException as exc:
                    assert exc.status_code == 400
                else:
                    raise AssertionError("Oversized model accepted")
                install.assert_not_called()
        finally:
            model.unlink(missing_ok=True)

    asyncio.run(run())


def test_onboarding_profile_and_status_are_persisted_and_mockable() -> None:
    cfg = {"download_dir": tempfile.gettempdir()}

    async def empty_models():
        return {"endpoints": []}

    async def run() -> None:
        with patch.object(server, "load_config", side_effect=lambda: dict(cfg)), \
             patch.object(server, "save_config", side_effect=lambda value: cfg.update(value)), \
             patch.object(server, "_detect_hw_profile", return_value=HW), \
             patch.object(server, "scan_local_models", return_value={"models": []}), \
             patch.object(server, "models", side_effect=empty_models), \
             patch.object(server, "_active_inference_engines", return_value=set()), \
             patch.object(server, "_find_engine_path", return_value=None):
            saved = await server.onboarding_set_profile(server.OnboardingProfileRequest(profile="accuracy"))
            status = await server.onboarding_status(profile="accuracy")
            assert saved["profile"] == "accuracy"
            assert status["profile"] == "accuracy"
            assert status["models"] == []
            assert status["hardware"]["gpu_arch"]["arch"] == "ada"
            assert cfg["node_onboarding_profile"] == "accuracy"
            try:
                await server.onboarding_set_profile(server.OnboardingProfileRequest(profile="fast"))
            except server.HTTPException as exc:
                assert exc.status_code == 400
            else:
                raise AssertionError("Invalid profile accepted")
    asyncio.run(run())


def test_prepare_reports_resource_busy_when_wizza_is_running() -> None:
    model = Path(tempfile.gettempdir()) / "slickhub-onboarding-wizza-busy.gguf"
    model.write_bytes(b"mock")
    async def run() -> None:
        with patch.object(server, "load_config", return_value={"download_dir": tempfile.gettempdir()}), \
             patch.object(server, "scan_local_models", return_value={"models": [{"path": str(model), "name": model.name, "ext": ".gguf", "size_bytes": 2 * 1024**3, "loadable": True}]}), \
             patch.object(server, "_detect_hw_profile", return_value=HW), \
             patch.object(server, "_active_inference_engines", return_value={"wizza"}), \
             patch.object(server, "engine_install") as install:
            try:
                await server.onboarding_prepare(server.OnboardingPrepareRequest(engine="llama-server", model_path=str(model)))
            except server.HTTPException as exc:
                assert exc.status_code == 409 and "wizza" in str(exc.detail)
            else:
                raise AssertionError("Prepare did not report Wizza resource busy")
            install.assert_not_called()
    try:
        asyncio.run(run())
    finally:
        model.unlink(missing_ok=True)
