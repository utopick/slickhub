"""Pure selection rules for safe, on-disk node model auto-selection."""
from __future__ import annotations

from typing import Any

from core.domain.hardware import engine_arch_compat, evaluate_model_fit


def profile_size_rank(size_gb: float, hardware: dict[str, Any], profile: str) -> float:
    if profile == 'accuracy':
        return -size_gb
    if profile == 'speed':
        return size_gb
    memory = float(hardware.get('vram_gb') or hardware.get('ram_gb') or 0)
    return abs(size_gb - max(1.0, memory * 0.5))


def select_node_model(
    models: list[dict[str, Any]],
    hardware: dict[str, Any],
    installed_engines: set[str],
    running_engines: set[str],
    loaded_models: list[dict[str, Any]],
    profile: str = "balanced",
) -> dict[str, Any] | None:
    """Prefer an already-loaded model; otherwise choose a fit model/engine that is safe to start.

    Wizza is deliberately excluded: its model change path restarts the :8090 process.
    Existing active engines are never restarted by this selector.
    """
    if loaded_models:
        active = sorted(loaded_models, key=lambda x: (not bool(x.get("loaded", True)), str(x.get("id") or "")))[0]
        return {
            "action": "keep_loaded",
            "engine": str(active.get("formula") or active.get("engine") or ""),
            "model": str(active.get("id") or active.get("model") or ""),
            "model_path": "",
        }

    arch = str((hardware.get("gpu_arch") or {}).get("arch") or "")
    choices: list[tuple[tuple[int, float, int, str], dict[str, Any]]] = []
    for model in models:
        if not model.get("loadable"):
            continue
        ext = str(model.get("ext") or "").lower()
        size_gb = float(model.get("size_bytes") or 0) / (1024 ** 3)
        if ext == ".gguf":
            engines = ["llama-server"]
        elif ext == ".safetensors" and arch == "mlx":
            engines = ["mlx-lm"]
        else:
            continue
        fit = evaluate_model_fit({**model, "formula": engines[0]}, hardware)
        if not fit.get("recommended"):
            continue
        for engine in engines:
            if engine not in installed_engines or engine in running_engines:
                continue
            compat = engine_arch_compat(engine, hardware.get("gpu_arch") or {"arch": arch, "label": arch})
            if compat.get("status") == "off":
                continue
            # Prefer fitting entirely in VRAM/unified memory, then tight, then RAM offload.
            tier_rank = {"vram": 0, "tight": 1, "ram_offload": 2}.get(str(fit.get("tier")), 3)
            item = {
                "action": "start_engine",
                "engine": engine,
                "model": str(model.get("name") or ""),
                "model_path": str(model.get("path") or ""),
                "fit": fit,
            }
            size_rank = profile_size_rank(size_gb, hardware, profile)
            choices.append(((tier_rank, size_rank, -int(model.get("modified") or 0), engine), item))
    if not choices:
        return None
    choices.sort(key=lambda pair: pair[0])
    return choices[0][1]
