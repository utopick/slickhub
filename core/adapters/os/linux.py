from __future__ import annotations

import os
import shutil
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

    def restart_hub(self, pid: int, port: int, base_dir: Path, python_exe: str) -> dict[str, Any]:
        return restart_hub_posix(pid, port, base_dir, python_exe)

    def shutdown(self, delay_s: int = 10) -> dict[str, Any]:
        mins = max(1, (int(delay_s) + 59) // 60)
        subprocess.Popen(["shutdown", "-h", f"+{mins}", "Apagado solicitado desde click-click-chat"])
        return {"ok": True, "action": "shutdown", "delay_s": mins * 60}

    def reboot(self, delay_s: int = 10) -> dict[str, Any]:
        mins = max(1, (int(delay_s) + 59) // 60)
        subprocess.Popen(["shutdown", "-r", f"+{mins}", "Reinicio solicitado desde click-click-chat"])
        return {"ok": True, "action": "restart", "delay_s": mins * 60}

    def cancel_power(self) -> dict[str, Any]:
        subprocess.run(["shutdown", "-c"], check=False, capture_output=True)
        return {"ok": True, "action": "canceled"}

    def sample_gpu(self) -> dict[str, Any] | None:
        return None
