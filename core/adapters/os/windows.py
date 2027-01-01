from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from ._posix import normalize_hub_host, normalize_initial_dir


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

    def restart_hub(self, pid: int, port: int, base_dir: Path, python_exe: str, host: str = "127.0.0.1") -> dict[str, Any]:
        safe_host = normalize_hub_host(host)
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
            f"$env:HUB_HOST='{safe_host}'; $env:HUB_PORT='{int(port)}'; "
            f"Start-Process -FilePath '{py_exe}' "
            f"-ArgumentList '-m','uvicorn','server:app','--host','{safe_host}','--port','{int(port)}' "
            f"-WorkingDirectory '{cwd}' -WindowStyle Hidden"
        )
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        subprocess.Popen(
            ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_script],
            creationflags=flags,
            close_fds=True,
        )
        return {"ok": True, "action": "hub_restart", "pid": pid, "host": safe_host}

    def shutdown(self, delay_s: int = 10) -> dict[str, Any]:
        subprocess.Popen(["shutdown", "/s", "/t", str(int(delay_s)), "/c", "Apagado solicitado desde SlickHub"])
        return {"ok": True, "action": "shutdown", "delay_s": delay_s}

    def reboot(self, delay_s: int = 10) -> dict[str, Any]:
        subprocess.Popen(["shutdown", "/r", "/t", str(int(delay_s)), "/c", "Reinicio solicitado desde SlickHub"])
        return {"ok": True, "action": "restart", "delay_s": delay_s}

    def cancel_power(self) -> dict[str, Any]:
        subprocess.run(["shutdown", "/a"], check=False, capture_output=True)
        return {"ok": True, "action": "canceled"}

    def sleep(self) -> dict[str, Any]:
        subprocess.Popen(["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"])
        return {"ok": True, "action": "sleep"}

    def sample_gpu(self) -> dict[str, Any] | None:
        cached = getattr(self, "_cached_gpu", _SENTINEL := object())
        if cached is not _SENTINEL:
            return dict(cached) if cached else None
        ps_script = (
            "$g = Get-CimInstance Win32_VideoController | "
            "Where-Object { $_.Name -and $_.Name -notmatch 'Microsoft|Basic Display|Virtual|Parsec|RDP|Remote' } | "
            "Sort-Object { if ($_.Name -match 'Radeon|RX |NVIDIA|GeForce|Arc ') { 0 } else { 1 } } | "
            "Select-Object -First 1 Name, AdapterRAM; "
            "if (-not $g) { return }; "
            "$vram = 0; "
            "try { "
            "  $reg = Get-ItemProperty 'HKLM:\\SYSTEM\\CurrentControlSet\\Control\\Class\\{4d36e968-e325-11ce-bfc1-08002be10318}\\0*' -ErrorAction SilentlyContinue | "
            "    Where-Object { $_.'DriverDesc' -eq $g.Name -and $_.'HardwareInformation.qwMemorySize' } | Select-Object -First 1; "
            "  if ($reg) { $vram = [math]::Round([double]$reg.'HardwareInformation.qwMemorySize' / 1MB) } "
            "} catch {}; "
            "if (-not $vram -and $g.AdapterRAM) { $vram = [math]::Round([double]$g.AdapterRAM / 1MB) }; "
            "@{ name = [string]$g.Name; vram_total_mb = if ($vram -gt 0) { $vram } else { $null } } | ConvertTo-Json -Compress"
        )
        try:
            res = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_script],
                capture_output=True,
                text=True,
                timeout=6,
            )
            if res.returncode == 0 and res.stdout.strip():
                data = json.loads(res.stdout.strip())
                if isinstance(data, dict) and data.get("name"):
                    self._cached_gpu = {
                        "name": str(data["name"]).strip(),
                        "draw_w": None,
                        "limit_w": None,
                        "temp_c": None,
                        "fan_pct": None,
                        "util_gpu": None,
                        "util_mem": None,
                        "vram_used_mb": None,
                        "vram_total_mb": data.get("vram_total_mb"),
                        "clk_core_mhz": None,
                        "clk_mem_mhz": None,
                        "pstate": None,
                    }
                    return dict(self._cached_gpu)
        except Exception:
            pass
        self._cached_gpu = None
        return None
