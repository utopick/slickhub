from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from ._posix import normalize_initial_dir


class WindowsAdapter:
    """Windows OS adapter (PowerShell dialogs, hub lifecycle, shutdown)."""

    name = "win32"

    def is_apple_silicon(self) -> bool:
        return False

    def pick_folder(self, initial_dir: str = "", title: str = "Seleccionar carpeta") -> dict[str, Any]:
        init = normalize_initial_dir(initial_dir)
        ps_init = init.replace("'", "''")
        ps_title = (title or "Seleccionar carpeta").replace('"', "'").replace("'", "''")
        ps = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "$d = New-Object System.Windows.Forms.FolderBrowserDialog; "
            f"$d.Description = '{ps_title}'; "
            "$d.ShowNewFolderButton = $true; "
            + (f"$d.SelectedPath = '{ps_init}'; " if ps_init else "")
            + "if ($d.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $d.SelectedPath }"
        )
        r = subprocess.run(["powershell", "-NoProfile", "-STA", "-Command", ps], capture_output=True, text=True, timeout=120)
        chosen = (r.stdout or "").strip()
        return {"ok": bool(chosen), "cancelled": not bool(chosen), "path": chosen}

    def restart_hub(self, pid: int, port: int, base_dir: Path, python_exe: str) -> dict[str, Any]:
        py_exe = str(python_exe).replace("'", "''")
        cwd = str(base_dir).replace("'", "''")
        ps_script = (
            f"Start-Sleep -Milliseconds 600; "
            f"Get-NetTCPConnection -LocalPort {int(port)} -State Listen -ErrorAction SilentlyContinue | "
            f"Select-Object -ExpandProperty OwningProcess -Unique | "
            f"ForEach-Object {{ Stop-Process -Id $_ -Force -ErrorAction SilentlyContinue }}; "
            f"Stop-Process -Id {int(pid)} -Force -ErrorAction SilentlyContinue; "
            f"for ($i=0; $i -lt 20; $i++) {{ "
            f"  if (-not (Get-NetTCPConnection -LocalPort {int(port)} -State Listen -ErrorAction SilentlyContinue)) {{ break }}; "
            f"  Start-Sleep -Milliseconds 250 "
            f"}}; "
            f"Start-Process -FilePath '{py_exe}' "
            f"-ArgumentList '-m','uvicorn','server:app','--host','0.0.0.0','--port','{int(port)}' "
            f"-WorkingDirectory '{cwd}' -WindowStyle Hidden"
        )
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        subprocess.Popen(
            ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_script],
            creationflags=flags,
            close_fds=True,
        )
        return {"ok": True, "action": "hub_restart", "pid": pid}

    def shutdown(self, delay_s: int = 10) -> dict[str, Any]:
        subprocess.Popen(["shutdown", "/s", "/t", str(int(delay_s)), "/c", "Apagado solicitado desde click-click-chat"])
        return {"ok": True, "action": "shutdown", "delay_s": delay_s}

    def reboot(self, delay_s: int = 10) -> dict[str, Any]:
        subprocess.Popen(["shutdown", "/r", "/t", str(int(delay_s)), "/c", "Reinicio solicitado desde click-click-chat"])
        return {"ok": True, "action": "restart", "delay_s": delay_s}

    def cancel_power(self) -> dict[str, Any]:
        subprocess.run(["shutdown", "/a"], check=False, capture_output=True)
        return {"ok": True, "action": "canceled"}

    def sample_gpu(self) -> dict[str, Any] | None:
        return None
