from __future__ import annotations

import platform
import re
import subprocess
from pathlib import Path
from typing import Any

import psutil

from ._posix import normalize_initial_dir, restart_hub_posix


class DarwinAdapter:
    """macOS (Apple Silicon / Intel) OS adapter."""

    name = "darwin"

    def is_apple_silicon(self) -> bool:
        return platform.machine().lower() in ("arm64", "aarch64")

    def pick_folder(self, initial_dir: str = "", title: str = "Seleccionar carpeta") -> dict[str, Any]:
        init = normalize_initial_dir(initial_dir)
        safe_title = (title or "Seleccionar carpeta").replace('"', "'")
        script = f'POSIX path of (choose folder with prompt "{safe_title}"'
        if init:
            safe_init = init.replace('"', '\\"')
            script += f' default location (POSIX file "{safe_init}")'
        script += ")"
        r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=120)
        if r.returncode != 0:
            err = (r.stderr or "").strip()
            if "-128" in err or "User canceled" in err:
                return {"ok": False, "cancelled": True, "path": ""}
            raise RuntimeError(err or "No se pudo abrir el selector de carpetas")
        chosen = (r.stdout or "").strip().rstrip("/")
        return {"ok": bool(chosen), "cancelled": not bool(chosen), "path": chosen or ""}

    def restart_hub(self, pid: int, port: int, base_dir: Path, python_exe: str, host: str = "127.0.0.1") -> dict[str, Any]:
        return restart_hub_posix(pid, port, base_dir, python_exe, host=host)

    def shutdown(self, delay_s: int = 10) -> dict[str, Any]:
        raise RuntimeError("Apagar el Mac desde el Hub requiere privilegios de administrador.")

    def reboot(self, delay_s: int = 10) -> dict[str, Any]:
        raise RuntimeError("Reiniciar el Mac desde el Hub requiere privilegios de administrador.")

    def cancel_power(self) -> dict[str, Any]:
        return {"ok": True, "action": "canceled"}

    def sleep(self) -> dict[str, Any]:
        r = subprocess.run(["pmset", "sleepnow"], capture_output=True, text=True, timeout=5)
        if r.returncode != 0:
            raise RuntimeError((r.stderr or r.stdout or "pmset sleepnow falló").strip())
        return {"ok": True, "action": "sleep"}

    def sample_gpu(self) -> dict[str, Any] | None:
        if not self.is_apple_silicon():
            return None
        name = "Apple Silicon"
        try:
            r = subprocess.run(["sysctl", "-n", "machdep.cpu.brand_string"], capture_output=True, text=True, timeout=2)
            if r.returncode == 0 and r.stdout.strip():
                name = r.stdout.strip()
        except Exception:
            pass
        vram_total_mb: float | None = None
        try:
            r = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=2)
            if r.returncode == 0 and r.stdout.strip().isdigit():
                vram_total_mb = round(int(r.stdout.strip()) / (1024 * 1024), 1)
        except Exception:
            pass
        vm = psutil.virtual_memory()
        if vram_total_mb is None:
            vram_total_mb = round(vm.total / (1024 * 1024), 1)
        vram_used_mb = round(vm.used / (1024 * 1024), 1)
        util_gpu: float | None = None
        try:
            r = subprocess.run(
                ["ioreg", "-r", "-d", "1", "-w", "0", "-c", "IOAccelerator"],
                capture_output=True, text=True, timeout=2,
            )
            if r.returncode == 0 and r.stdout:
                m = re.search(r'"PerformanceStatistics"\s*=\s*\{([^}]*)\}', r.stdout)
                if m:
                    stats = m.group(1)
                    mu = (
                        re.search(r'"Device Utilization %"\s*=\s*(\d+(?:\.\d+)?)', stats)
                        or re.search(r'"Renderer Utilization %"\s*=\s*(\d+(?:\.\d+)?)', stats)
                    )
                    if mu:
                        util_gpu = float(mu.group(1))
        except Exception:
            pass
        util_mem = round((vram_used_mb / vram_total_mb) * 100.0, 1) if vram_total_mb else None
        return {
            "name": name,
            "draw_w": None,
            "limit_w": None,
            "temp_c": None,
            "fan_pct": None,
            "util_gpu": util_gpu,
            "util_mem": util_mem,
            "vram_used_mb": vram_used_mb,
            "vram_total_mb": vram_total_mb,
            "clk_core_mhz": None,
            "clk_mem_mhz": None,
            "pstate": "MLX",
        }
