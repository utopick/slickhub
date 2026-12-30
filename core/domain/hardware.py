"""Pure domain rules for GPU architecture detection, engine compatibility, and model fit."""
from __future__ import annotations

import platform
import re
import sys
from typing import Any

SIZE_HUMAN_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(GiB|GB|MiB|MB)", re.IGNORECASE)
MOE_HINT_RE = re.compile(r"\b(moe|a3b|a2b|a4b|a17b|30b-a3b|35b-a3b|8x\d+b)\b", re.IGNORECASE)


def detect_gpu_arch(name: str | None = None) -> dict[str, str]:
    nm = (name or "").lower()
    if any(k in nm for k in ("apple", "mlx", "metal", "m1 ", "m2 ", "m3 ", "m4 ", "m5 ")) or (
        not nm and sys.platform == "darwin" and platform.machine().lower() == "arm64"
    ):
        return {"arch": "mlx", "sm": "metal", "label": "Apple Silicon (MLX)"}
    if not nm:
        return {"arch": "cpu", "sm": "cpu", "label": "CPU / sin NVIDIA"}
    if any(
        k in nm
        for k in (
            "blackwell",
            "rtx 50",
            "rtx pro 6000",
            "rtx pro 4500",
            "rtx pro 4000",
            "rtx pro 2000",
            "rtx pro 1000",
            "rtx pro 500",
            "b100",
            "b200",
            "gb10",
        )
    ):
        return {"arch": "blackwell", "sm": "sm_120", "label": "Blackwell (sm_120)"}
    if any(k in nm for k in ("rtx 40", "l40", "l4", "ada", "rtx 6000 ada", "rtx 5000 ada", "rtx 4000 ada", "rtx 2000 ada")):
        return {"arch": "ada", "sm": "sm_89", "label": "Ada (sm_89)"}
    if any(k in nm for k in ("rtx 30", "a100", "a6000", "a5000", "a4000", "a2000", "a10", "a40")):
        return {"arch": "ampere", "sm": "sm_86", "label": "Ampere (sm_86)"}
    if any(k in nm for k in ("rtx 20", "gtx 16", "t4", "titan rtx")):
        return {"arch": "turing", "sm": "sm_75", "label": "Turing (sm_75)"}
    if any(k in nm for k in ("rx 90", "9070", "9060", "rdna 4", "rdna4", "gfx12")):
        return {"arch": "rdna4", "sm": "vulkan/rocm", "label": "AMD RDNA 4 (gfx12)"}
    if any(k in nm for k in ("rx 79", "rx 78", "rx 77", "rx 76", "7900", "7800", "7700", "7600", "rdna 3", "rdna3", "gfx11")):
        return {"arch": "rdna3", "sm": "vulkan/rocm", "label": "AMD RDNA 3 (gfx11)"}
    if any(k in nm for k in ("radeon", "amd ")):
        return {"arch": "amd", "sm": "vulkan", "label": "AMD Radeon (Vulkan)"}
    return {"arch": "nvidia", "sm": "cuda", "label": "NVIDIA CUDA"}


def engine_arch_compat(eid: str, gpu_arch: dict[str, str]) -> dict[str, Any]:
    arch = gpu_arch["arch"]
    lbl = gpu_arch["label"]
    if eid in ("mlx-lm", "mlx-vlm", "omlx", "splash", "mtplx"):
        if arch == "mlx":
            if eid == "splash":
                import platform
                mac_v = platform.mac_ver()[0]
                try:
                    parts = [int(x) for x in mac_v.split(".")[:2]]
                    ver_ok = len(parts) >= 2 and (parts[0] > 26 or (parts[0] == 26 and parts[1] >= 4))
                except Exception:
                    ver_ok = False
                if not ver_ok:
                    return {
                        "status": "warn",
                        "recommended": False,
                        "label": "Requiere macOS 26.4+",
                        "tooltip": f"Splash (Inco AI) requiere macOS Tahoe 26.4 o superior (detectado: {mac_v or 'desconocido'}). En Sequoia usa oMLX, MTPLX o MLX LM.",
                    }
            desc = {
                "omlx": "oMLX añade caché KV en dos niveles (RAM + SSD NVMe), continuous batching y soporte MTP nativo en Apple Silicon.",
                "splash": "Splash (Inco AI) está optimizado para máximo throughput Metal/Apple Silicon en M3/M4/M5 (macOS 26.4+).",
                "mtplx": "MTPLX ejecuta Multi-Token Prediction (MTP) nativo sobre MLX en Apple Silicon.",
            }.get(eid, "MLX está diseñado nativamente para Apple Silicon (Metal / memoria unificada).")
            return {"status": "ok", "recommended": True, "label": f"Óptimo · {lbl}", "tooltip": desc}
        return {"status": "off", "recommended": False, "label": "Requiere Apple Silicon", "tooltip": f"{eid} solo funciona en macOS con chips Apple Silicon. Usa un nodo Mac en Swarm."}
    if arch == "mlx":
        if eid in ("ollama", "hermes"):
            return {"status": "ok", "recommended": False, "label": f"Compatible · {lbl}", "tooltip": f"{eid} funciona nativamente en macOS Apple Silicon."}
        if eid in ("basalt-ada", "basalt-ampere", "qengine", "wizza"):
            return {"status": "off", "recommended": False, "label": "Requiere NVIDIA", "tooltip": "Este motor usa kernels CUDA de NVIDIA. En Mac usa MLX LM/VLM u Ollama."}
        if eid in ("tempest", "radiance"):
            return {"status": "off", "recommended": False, "label": "Requiere AMD Radeon", "tooltip": "Motor específico para GPUs AMD Radeon (HIP/ROCm). En Mac usa MLX LM/VLM."}
        return {"status": "warn", "recommended": False, "label": f"Revisar · {lbl}", "tooltip": f"Verifica soporte MPS/Metal en macOS para {eid}."}
    if arch in ("rdna4", "rdna3", "amd"):
        if eid == "tempest":
            return {
                "status": "ok",
                "recommended": True,
                "label": f"Óptimo · {lbl}",
                "tooltip": "Tempest (rimuwu1/tempest) ejecuta .basalt con HIP/ROCm nativo, atención pipelined RDNA 4 y speculative decoding.",
            }
        if eid == "radiance":
            is_linux = sys.platform.startswith("linux")
            return {
                "status": "ok" if is_linux else "off",
                "recommended": is_linux,
                "label": (f"Óptimo · {lbl}" if is_linux else "Solo Linux (o WSL2)"),
                "tooltip": (
                    "Radiance (C++20/HIP) usa kernels libr4d/libhalo nativos en Linux ROCm."
                    if is_linux
                    else "Radiance no tiene build nativo para Windows (.exe); en Windows requiere WSL2 o usa Tempest/Ocak."
                ),
            }
        if eid == "ocak":
            return {
                "status": "ok",
                "recommended": True,
                "label": f"Óptimo · {lbl}",
                "tooltip": "Ocak (Rust) usa kernels Vulkan propios, soporte MoE/híbridos y speculative decoding ideal para Radeon RDNA 3/4.",
            }
        if eid == "llama-server":
            return {
                "status": "ok",
                "recommended": True,
                "label": f"Óptimo · {lbl}",
                "tooltip": "llama-server con backend Vulkan aprovecha directamente la VRAM de tu Radeon con FlashAttention (-fa on) y KV cache Q4.",
            }
        if eid in ("basalt-ada", "basalt-ampere", "qengine", "wizza"):
            return {
                "status": "off",
                "recommended": False,
                "label": "Requiere NVIDIA",
                "tooltip": "Este motor usa kernels CUDA exclusivos de NVIDIA. En AMD Radeon usa Ocak o llama-server (Vulkan).",
            }
        if eid in ("strata", "ollama", "hermes", "unsloth"):
            return {
                "status": "ok",
                "recommended": False,
                "label": f"Compatible · {lbl}",
                "tooltip": f"{eid} soporta aceleración AMD (Vulkan/ROCm) o CPU.",
            }
        return {"status": "warn", "recommended": False, "label": f"Revisar · {lbl}", "tooltip": f"Verifica soporte Vulkan/ROCm para {eid} en {lbl}."}
    if arch == "cpu":
        if eid in ("ollama", "hermes", "llama-server"):
            return {"status": "ok", "recommended": True, "label": "CPU OK", "tooltip": f"{eid} funciona en CPU sin GPU dedicada (más lento)."}
        if eid == "ocak":
            return {"status": "warn", "recommended": False, "label": "Requiere GPU Vulkan", "tooltip": "Ocak está optimizado para GPUs Vulkan 1.3 (aunque tiene fallback --backend cpu)."}
        return {"status": "off", "recommended": False, "label": "Requiere NVIDIA", "tooltip": "No se detectó GPU dedicada. Este motor necesita GPU para rendir correctamente."}
    if eid in ("tempest", "radiance"):
        return {"status": "off", "recommended": False, "label": "Requiere AMD Radeon", "tooltip": f"{eid} usa kernels HIP/ROCm exclusivos para GPUs AMD Radeon."}
    if eid == "ocak":
        return {"status": "ok", "recommended": False, "label": f"Compatible · {lbl}", "tooltip": "Ocak usa kernels Vulkan 1.3 (también compatible con NVIDIA) y speculative decoding."}
    if eid == "llama-server":
        return {"status": "ok", "recommended": False, "label": f"Compatible · {lbl}", "tooltip": "llama-server soporta GGUF por Vulkan/CUDA en cualquier GPU moderna."}
    if eid == "basalt-ada":
        if arch == "ada":
            return {"status": "ok", "recommended": True, "label": f"Óptimo · {lbl}", "tooltip": "Basalt-Ada está compilado y afinado específicamente para arquitectura Ada Lovelace (sm_89, RTX 40xx)."}
        if arch == "blackwell":
            return {"status": "warn", "recommended": False, "label": f"Revisar · {lbl}", "tooltip": "Basalt-Ada está orientado a Ada (sm_89). En Blackwell (sm_120) puede fallar o rendir menos; prueba QEngine o llama-server."}
        return {"status": "warn", "recommended": False, "label": f"Parcial · {lbl}", "tooltip": "Basalt-Ada está afinado para RTX 40xx (sm_89). En otras generaciones puede requerir compilación específica."}
    if eid == "basalt-ampere":
        if arch == "ampere":
            return {"status": "ok", "recommended": True, "label": f"Óptimo · {lbl}", "tooltip": "Basalt-Ampere está compilado y afinado específicamente para arquitectura Ampere (sm_86/sm_80, RTX 30xx / A100 / A6000)."}
        if arch in ("ada", "blackwell"):
            return {"status": "warn", "recommended": False, "label": f"Revisar · {lbl}", "tooltip": "Basalt-Ampere está orientado a Ampere (sm_86/sm_80). En Ada usa Basalt-Ada; en Blackwell usa QEngine."}
        return {"status": "warn", "recommended": False, "label": f"Parcial · {lbl}", "tooltip": "Basalt-Ampere está afinado para RTX 30xx / A100 (sm_86/sm_80). Verifica soporte CUDA en tu GPU."}
    if eid == "qengine":
        if arch == "blackwell":
            return {"status": "ok", "recommended": True, "label": f"Óptimo · {lbl}", "tooltip": "QEngine está optimizado nativamente para Blackwell (sm_120) con kernels de alto rendimiento y API OpenAI/Anthropic."}
        if arch in ("ada", "ampere"):
            return {"status": "ok", "recommended": False, "label": f"Compatible · {lbl}", "tooltip": "QEngine soporta RTX 3000/4000/5000 (Ampere, Ada y Blackwell)."}
        return {"status": "warn", "recommended": False, "label": f"Revisar · {lbl}", "tooltip": "QEngine está pensado para RTX 30/40/50 (sm_80+). Verifica compatibilidad CUDA en tu GPU."}
    if eid == "wizza":
        if arch in ("ada", "ampere"):
            return {"status": "ok", "recommended": False, "label": f"Compatible · {lbl}", "tooltip": "Wizza Engine usa CUDA 12 con Auto Pack y AutoTune; compatible con Ampere y Ada."}
        if arch == "blackwell":
            return {"status": "warn", "recommended": False, "label": f"Revisar · {lbl}", "tooltip": "Wizza Engine usa binarios CUDA 12; en Blackwell (sm_120) comprueba que la release incluya kernels sm_120."}
        return {"status": "warn", "recommended": False, "label": f"Parcial · {lbl}", "tooltip": "Comprueba que la versión de CUDA de Wizza soporte tu arquitectura."}
    if eid == "strata":
        if arch in ("ada", "ampere", "blackwell", "mlx"):
            return {"status": "ok", "recommended": False, "label": f"Compatible · {lbl}", "tooltip": "Strata (Niko1221/Strata) soporta CUDA, Metal y offloading híbrido VRAM/RAM/SSD para MoE grandes."}
        return {"status": "ok", "recommended": False, "label": f"Multiplataforma · {lbl}", "tooltip": "Strata soporta NVIDIA, AMD, Intel y CPU con offloading inteligente."}
    if eid in ("ollama", "hermes"):
        return {"status": "ok", "recommended": False, "label": f"Compatible · {lbl}", "tooltip": "Funciona tanto en GPU NVIDIA moderna como con offloading a RAM/CPU."}
    return {"status": "ok", "recommended": False, "label": f"Compatible · {lbl}", "tooltip": f"Compatible con {lbl} mediante PyTorch/CUDA (ajusta el tamaño del modelo a tu VRAM)."}


def parse_entry_size_gb(entry: dict[str, Any]) -> float:
    sb = entry.get("size_bytes") or 0
    if sb and sb > 0:
        return round(float(sb) / (1024 ** 3), 1)
    m = SIZE_HUMAN_RE.search(str(entry.get("size_human") or ""))
    if not m:
        return 0.0
    val = float(m.group(1))
    unit = m.group(2).lower()
    if unit in ("mib", "mb"):
        return round(val / 1024.0, 1)
    return round(val, 1)


def evaluate_model_fit(entry: dict[str, Any], hw: dict[str, Any]) -> dict[str, Any]:
    vram = float(hw.get("vram_gb") or 0.0)
    ram = float(hw.get("ram_gb") or 0.0)
    disk_tier = str(hw.get("disk_tier") or "unknown")
    disk_mbs = hw.get("disk_mb_s")
    arch = str((hw.get("gpu_arch") or {}).get("arch") or "")
    formula = str(entry.get("formula") or "").lower()
    text = f"{entry.get('title','')} {entry.get('desc','')} {entry.get('repo','')} {entry.get('filename','')}"
    is_moe = bool(MOE_HINT_RE.search(text))
    size_gb = parse_entry_size_gb(entry)

    disk_note = ""
    if disk_tier == "nvme":
        disk_note = f"NVMe ({disk_mbs:.0f} MB/s) · carga rápida"
    elif disk_tier == "ssd":
        disk_note = f"SSD ({disk_mbs:.0f} MB/s) · carga media"
    elif disk_tier == "hdd":
        disk_note = f"⚠ HDD ({disk_mbs:.0f} MB/s) · carga lenta"

    if any(k in formula for k in ("mlx-lm", "mlx-vlm", "omlx", "mtplx", "splash")) and arch != "mlx":
        return {
            "tier": "incompatible",
            "recommended": False,
            "label": "Solo Apple Silicon",
            "color": "off",
            "disk_note": disk_note,
            "size_gb": size_gb,
            "is_moe": is_moe,
            "reason": "Modelo MLX exclusivo para macOS Apple Silicon (Metal / memoria unificada).",
        }

    fn_low = str(entry.get("filename") or "").lower()
    is_cuda_only = (
        fn_low.endswith(".basalt")
        or any(k in formula for k in ("basalt", "wizza", "qengine", "vllm", "sglang"))
    )
    if arch == "mlx" and is_cuda_only:
        return {
            "tier": "incompatible",
            "recommended": False,
            "label": "Solo NVIDIA CUDA",
            "color": "off",
            "disk_note": disk_note,
            "size_gb": size_gb,
            "is_moe": is_moe,
            "reason": "Formato o motor exclusivo para GPUs NVIDIA CUDA (no funciona en Apple Silicon / MLX).",
        }
    is_nvidia_only_on_amd = any(k in formula for k in ("basalt-ada", "basalt-ampere", "wizza", "qengine"))
    if arch in ("rdna4", "rdna3", "amd") and is_nvidia_only_on_amd:
        return {
            "tier": "incompatible",
            "recommended": False,
            "label": "Solo NVIDIA CUDA",
            "color": "off",
            "disk_note": disk_note,
            "size_gb": size_gb,
            "is_moe": is_moe,
            "reason": "Motor exclusivo para GPUs NVIDIA CUDA (en AMD usa Tempest para .basalt u Ocak/llama-server para .gguf).",
        }

    if size_gb <= 0:
        return {
            "tier": "variable",
            "recommended": False,
            "label": "Tamaño variable",
            "color": "formula",
            "disk_note": disk_note,
            "size_gb": 0.0,
            "is_moe": is_moe,
            "reason": "El repo contiene varios cuantizados; elige uno según tu VRAM y RAM.",
        }

    eff_vram = ram * 0.75 if arch == "mlx" else vram
    mem_pool_moe = ram * 0.75 if arch == "mlx" else (vram * 0.75 + ram * 0.75)
    mem_pool_slow = ram * 0.85 if arch == "mlx" else (vram * 0.6 + ram * 0.75)

    if eff_vram > 0 and size_gb <= eff_vram * 0.85:
        return {
            "tier": "vram",
            "recommended": True,
            "label": "⚡ Cabe en memoria unificada" if arch == "mlx" else "⚡ Cabe en VRAM",
            "color": "ok",
            "disk_note": disk_note,
            "size_gb": size_gb,
            "is_moe": is_moe,
            "reason": f"~{size_gb} GB cabe cómodamente en {eff_vram:.1f} GB {'de memoria unificada útil' if arch == 'mlx' else 'de VRAM disponible'}. {disk_note}".strip(),
        }
    if eff_vram > 0 and size_gb <= eff_vram * 1.05:
        return {
            "tier": "tight",
            "recommended": True,
            "label": "⚠ Justo en memoria" if arch == "mlx" else "⚠ Justo en VRAM",
            "color": "standby",
            "disk_note": disk_note,
            "size_gb": size_gb,
            "is_moe": is_moe,
            "reason": f"~{size_gb} GB entra muy justo en {eff_vram:.1f} GB {'de memoria unificada útil' if arch == 'mlx' else 'de VRAM'} (usa KV cache int8/q8 y contexto moderado). {disk_note}".strip(),
        }
    if is_moe and size_gb <= mem_pool_moe:
        return {
            "tier": "ram_offload",
            "recommended": True,
            "label": "🧠 MoE + RAM",
            "color": "formula",
            "disk_note": disk_note,
            "size_gb": size_gb,
            "is_moe": True,
            "reason": f"MoE (~{size_gb} GB) usable con offload de expertos a {ram:.0f} GB RAM + {vram:.0f} GB VRAM. {disk_note}".strip(),
        }
    if size_gb <= mem_pool_slow:
        return {
            "tier": "ram_slow",
            "recommended": False,
            "label": "🐢 Offload RAM",
            "color": "standby",
            "disk_note": disk_note,
            "size_gb": size_gb,
            "is_moe": is_moe,
            "reason": f"Modelo denso (~{size_gb} GB) excede {vram:.0f} GB VRAM; funcionará lento repartiendo capas en {ram:.0f} GB RAM. {disk_note}".strip(),
        }
    return {
        "tier": "too_big",
        "recommended": False,
        "label": "✕ Excede RAM/VRAM",
        "color": "off",
        "disk_note": disk_note,
        "size_gb": size_gb,
        "is_moe": is_moe,
        "reason": f"~{size_gb} GB supera la capacidad práctica de {vram:.0f} GB VRAM + {ram:.0f} GB RAM.",
    }
