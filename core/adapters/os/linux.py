from __future__ import annotations

import os
import shutil
import glob
import subprocess
from pathlib import Path
from typing import Any

from ._posix import normalize_initial_dir, restart_hub_posix


class LinuxAdapter:
    """Linux OS adapter (zenity/kdialog picker, POSIX hub restart, shutdown)."""

    name = "linux"

    def is_apple_silicon(self) -> bool:
        return False

    def pick_folder(self, initial_dir: str = "", title: str = "Seleccionar carpeta") -> dict[str, Any]:
        init = normalize_initial_dir(initial_dir)
        safe_title = (title or "Seleccionar carpeta").replace('"', "'")
        if shutil.which("zenity"):
            cmd = ["zenity", "--file-selection", "--directory", f"--title={safe_title}"]
            if init:
                cmd.append(f"--filename={init.rstrip('/')}/")
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            chosen = (r.stdout or "").strip()
            return {"ok": bool(chosen), "cancelled": not bool(chosen), "path": chosen}
        if shutil.which("kdialog"):
            cmd = ["kdialog", "--getexistingdirectory", init or os.path.expanduser("~"), "--title", safe_title]
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            chosen = (r.stdout or "").strip()
            return {"ok": bool(chosen), "cancelled": not bool(chosen), "path": chosen}
        raise RuntimeError("No hay selector nativo de carpetas disponible en este sistema")

    def restart_hub(self, pid: int, port: int, base_dir: Path, python_exe: str, host: str = "127.0.0.1") -> dict[str, Any]:
        return restart_hub_posix(pid, port, base_dir, python_exe, host=host)

    def shutdown(self, delay_s: int = 10) -> dict[str, Any]:
        mins = max(1, (int(delay_s) + 59) // 60)
        subprocess.Popen(["shutdown", "-h", f"+{mins}", "Apagado solicitado desde SlickHub"])
        return {"ok": True, "action": "shutdown", "delay_s": mins * 60}

    def reboot(self, delay_s: int = 10) -> dict[str, Any]:
        mins = max(1, (int(delay_s) + 59) // 60)
        subprocess.Popen(["shutdown", "-r", f"+{mins}", "Reinicio solicitado desde SlickHub"])
        return {"ok": True, "action": "restart", "delay_s": mins * 60}

    def cancel_power(self) -> dict[str, Any]:
        subprocess.run(["shutdown", "-c"], check=False, capture_output=True)
        return {"ok": True, "action": "canceled"}

    def sleep(self) -> dict[str, Any]:
        r = subprocess.run(["systemctl", "suspend"], capture_output=True, text=True, timeout=5)
        if r.returncode != 0:
            raise RuntimeError((r.stderr or r.stdout or "systemctl suspend falló").strip())
        return {"ok": True, "action": "sleep"}

    def sample_gpu(self) -> dict[str, Any] | None:
        # Check sysfs for AMD/DRM discrete GPUs (fast, no subprocess)
        for vram_path in sorted(glob.glob("/sys/class/drm/card*/device/mem_info_vram_total")):
            try:
                dev_dir = vram_path.rsplit("/", 1)[0]
                vram_total_mb = round(int(open(vram_path, encoding="utf-8").read().strip()) / (1024 * 1024), 1)
                vram_used_mb = None
                used_p = f"{dev_dir}/mem_info_vram_used"
                try:
                    vram_used_mb = round(int(open(used_p, encoding="utf-8").read().strip()) / (1024 * 1024), 1)
                except Exception:
                    pass
                util_gpu = None
                busy_p = f"{dev_dir}/gpu_busy_percent"
                try:
                    util_gpu = float(open(busy_p, encoding="utf-8").read().strip())
                except Exception:
                    pass
                temp_c = None
                for tp in glob.glob(f"{dev_dir}/hwmon/hwmon*/temp1_input"):
                    try:
                        temp_c = round(int(open(tp, encoding="utf-8").read().strip()) / 1000.0, 1)
                        break
                    except Exception:
                        pass
                name = "AMD Radeon GPU"
                try:
                    uevent = open(f"{dev_dir}/uevent", encoding="utf-8").read()
                    for line in uevent.splitlines():
                        if line.startswith("PCI_SLOT_NAME="):
                            slot = line.split("=", 1)[1].strip()
                            lp = subprocess.run(["lspci", "-s", slot], capture_output=True, text=True, timeout=2)
                            if lp.returncode == 0 and lp.stdout.strip():
                                name = lp.stdout.strip().split(": ", 1)[-1].strip()
                            break
                except Exception:
                    pass
                return {
                    "name": name,
                    "draw_w": None,
                    "limit_w": None,
                    "temp_c": temp_c,
                    "fan_pct": None,
                    "util_gpu": util_gpu,
                    "util_mem": None,
                    "vram_used_mb": vram_used_mb,
                    "vram_total_mb": vram_total_mb,
                    "clk_core_mhz": None,
                    "clk_mem_mhz": None,
                    "pstate": None,
                }
            except Exception:
                continue
        return None
