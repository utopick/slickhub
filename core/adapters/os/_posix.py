from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any


ALLOWED_HUB_HOSTS = ("127.0.0.1", "0.0.0.0")


def normalize_hub_host(host: str | None) -> str:
    val = (host or "").strip()
    return val if val in ALLOWED_HUB_HOSTS else "127.0.0.1"


def restart_hub_posix(pid: int, port: int, base_dir: Path, python_exe: str, host: str = "127.0.0.1") -> dict[str, Any]:
    """Detach a small Python supervisor that stops the current PID and restarts uvicorn."""
    safe_host = normalize_hub_host(host)
    helper = (
        "import os, signal, socket, subprocess, time\n"
        f"pid, port, host, cwd, py = {int(pid)}, {int(port)}, {safe_host!r}, {str(base_dir)!r}, {str(python_exe)!r}\n"
        "time.sleep(0.6)\n"
        "for sig in (signal.SIGTERM, signal.SIGKILL):\n"
        "    try:\n"
        "        os.kill(pid, sig)\n"
        "    except OSError:\n"
        "        break\n"
        "    for _ in range(10):\n"
        "        time.sleep(0.1)\n"
        "        try:\n"
        "            os.kill(pid, 0)\n"
        "        except OSError:\n"
        "            break\n"
        "for _ in range(20):\n"
        "    with socket.socket() as s:\n"
        "        if s.connect_ex(('127.0.0.1', port)) != 0:\n"
        "            break\n"
        "    time.sleep(0.2)\n"
        "env = dict(os.environ)\n"
        "env['HUB_PORT'] = str(port)\n"
        "env['HUB_HOST'] = host\n"
        "data_dir = os.path.expanduser(env.get('HUB_DATA_DIR') or cwd)\n"
        "os.makedirs(os.path.join(data_dir, 'db'), exist_ok=True)\n"
        "log = open(os.path.join(data_dir, 'db', 'hub.log'), 'a', encoding='utf-8', errors='replace')\n"
        "subprocess.Popen(\n"
        "    [py, '-I', '-B', '-m', 'uvicorn', 'server:app', '--host', host, '--port', str(port)],\n"
        "    cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, start_new_session=True,\n"
        ")\n"
    )
    subprocess.Popen(
        [python_exe, "-c", helper],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )
    return {"ok": True, "action": "hub_restart", "pid": pid, "host": safe_host}


def normalize_initial_dir(initial_dir: str) -> str:
    init = (initial_dir or "").strip()
    if init and not os.path.isdir(init):
        parent = os.path.dirname(init)
        init = parent if parent and os.path.isdir(parent) else ""
    return init
