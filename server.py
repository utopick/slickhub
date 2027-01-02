from __future__ import annotations

import asyncio
import json
import sqlite3
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import unquote, urlparse
from typing import Any

import httpx
import psutil
import anti_loop
import hermes_plugins
import swarm
from core.adapters.agent_sync import (
    swarm_autosync_loop,
    upsert_hermes_mcp_server,
    upsert_pi_mcp_server,
)
from core.adapters.hub_swarm_bridge import HubSwarmBridge
from core.adapters.hub_ws_client import CentralHubClient
from core.adapters.mcp_http import create_mcp_router
from core.adapters.os import get_os_adapter
from core.adapters.os._posix import ALLOWED_HUB_HOSTS, normalize_hub_host
from core.domain import hardware as hw_domain
from core.domain.node_model_selection import select_node_model
from core.adapters.model_scout import scout_models
from core.domain import proxy_guard
from core.domain.swarm_mcp import build_swarm_sync_provider

_os = get_os_adapter()
from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("HUB_DATA_DIR") or BASE_DIR).expanduser()
CONFIG_DIR = DATA_DIR / "config"
DB_DIR = DATA_DIR / "db"
CONFIG_DIR.mkdir(parents=True, exist_ok=True)
DB_DIR.mkdir(parents=True, exist_ok=True)
CONFIG_PATH = CONFIG_DIR / "config.json"
DOWNLOADS_PATH = CONFIG_DIR / "downloads.json"
STATIC_DIR = BASE_DIR / "static"

app = FastAPI(title="SlickHub", version="0.2.0")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

# State for delta-based IOPS and throughput metrics
_prev_disk_io: dict[str, Any] = {}
_prev_disk_ts: float = 0.0
_prev_net_io: Any = None
_prev_net_ts: float = 0.0

# In-memory active download tasks & pause signals
_downloads: dict[str, dict[str, Any]] = {}
_dl_tasks: dict[str, asyncio.Task[Any]] = {}
_dl_procs: dict[str, subprocess.Popen[Any]] = {}
_dl_logs: dict[str, list[str]] = {}


def _append_dl_log(dl_id: str, line: str) -> None:
    buf = _dl_logs.setdefault(dl_id, [])
    buf.append(line)
    if len(buf) > 80:
        del buf[:-80]
_dl_cancel_flags: dict[str, str] = {}  # id -> "pause" | "cancel"

# Known inference process patterns -> formula label
FORMULA_SIGNATURES = [
    ("basalt-ampere", ["basalt-ampere", "basalt_ampere"]),
    ("basalt-ada", ["basalt-ada", "basalt_ada"]),
    ("basalt", ["basalt"]),
    ("strata", ["strata"]),
    ("wizza", ["wizza-engine", "wizza_server", "wizza desktop", "wizza"]),
    ("qengine", ["qengine-serve", "qengine", "qwengine"]),
    ("tempest", ["tempest-desktop", "tempest.exe", "tempest"]),
    ("radiance", ["radiance-server", "radiance"]),
    ("ocak", ["ocakd", "ocak"]),
    ("unsloth", ["unsloth"]),
    ("llama-server", ["llama-server", "llama.cpp", "llama-cli"]),
    ("ollama", ["ollama"]),
    ("lmstudio", ["lm studio", "lmstudio", "lms.exe"]),
    ("mlx-vlm", ["mlx_vlm.server", "mlx-vlm", "mlx_vlm"]),
    ("mlx-lm", ["mlx_lm.server", "mlx-lm", "mlx_lm"]),
    ("vllm", ["vllm"]),
    ("sglang", ["sglang"]),
    ("koboldcpp", ["koboldcpp"]),
]

MODEL_EXT_FORMULA_HINT = {
    ".basalt": "basalt-ada / basalt-ampere / tempest / strata",
    ".gguf": "ocak / llama-server / ollama / unsloth / wizza",
    ".safetensors": "unsloth / vllm / sglang / mlx",
    ".onnx": "onnxruntime",
    ".pt": "pytorch / unsloth",
    ".pth": "pytorch / unsloth",
    ".bin": "transformers / llama.cpp",
}


def _load_dotenv(env_path: Path) -> None:
    if not env_path.exists():
        return
    try:
        for raw in env_path.read_text(encoding="utf-8-sig").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k:
                os.environ.setdefault(k, v)
    except Exception:
        pass


_load_dotenv(DATA_DIR / ".env")
if DATA_DIR != BASE_DIR:
    _load_dotenv(BASE_DIR / ".env")


def _default_engines_root() -> Path:
    env_dir = os.environ.get("HUB_ENGINES_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    return Path.home() / "AI"


def _default_download_dir() -> str:
    env_dl = os.environ.get("HUB_DOWNLOAD_DIR", "").strip()
    if env_dl:
        return env_dl
    return str(_default_engines_root() / "models")


def load_config() -> dict[str, Any]:
    if CONFIG_PATH.exists():
        with CONFIG_PATH.open("r", encoding="utf-8") as f:
            data = json.load(f)
        if not data.get("download_dir"):
            data["download_dir"] = _default_download_dir()
        return data
    dl_dir = _default_download_dir()
    return {
        "scan_paths": [dl_dir],
        "endpoints": [],
        "model_extensions": [".gguf", ".basalt", ".safetensors"],
        "download_dir": dl_dir,
        "hf_token": os.environ.get("HUB_HF_TOKEN", ""),
        "pirateface_enabled": True,
        "pirateface_hf_first": False,
        "pirateface_no_upload": False,
        "pirateface_max_upload_mbs": 0,
        "pirateface_max_download_mbs": 0,
        "max_concurrent_downloads": 2,
        "hub_host": "127.0.0.1",
        "central_hub_inference_enabled": True,
        "central_hub_allow_legacy_unsigned": False,
        "node_auto_model_selection": True,
        "node_auto_selected_engine": "",
        "node_auto_selected_model": "",
        "hub_port": 8765,
        "basalt_port": 8080,
    }


def save_config(cfg: dict[str, Any]) -> None:
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with CONFIG_PATH.open("w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)


def _get_hub_host(cfg: dict[str, Any] | None = None) -> str:
    cfg = cfg if cfg is not None else load_config()
    raw = str(cfg.get("hub_host") or "").strip()
    if raw in ALLOWED_HUB_HOSTS:
        return raw
    env_host = (os.environ.get("HUB_HOST") or "").strip()
    return normalize_hub_host(env_host)


def _valid_port(val: Any, default: int) -> int:
    try:
        p = int(val)
        return p if 1024 <= p <= 65535 else default
    except (TypeError, ValueError):
        return default


def _get_hub_port(cfg: dict[str, Any] | None = None) -> int:
    cfg = cfg if cfg is not None else load_config()
    if cfg.get("hub_port") is not None:
        return _valid_port(cfg.get("hub_port"), 8765)
    return _valid_port(os.environ.get("HUB_PORT"), 8765)


def _get_basalt_port(cfg: dict[str, Any] | None = None) -> int:
    cfg = cfg if cfg is not None else load_config()
    return _valid_port(cfg.get("basalt_port"), 8080)


def _get_hf_token(cfg: dict[str, Any] | None = None) -> str:
    cfg = cfg or load_config()
    return (cfg.get("hf_token") or os.environ.get("HF_TOKEN") or "").strip()


def load_downloads() -> None:
    global _downloads
    if not DOWNLOADS_PATH.exists():
        return
    try:
        data = json.loads(DOWNLOADS_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            for k, v in data.items():
                if v.get("status") == "downloading":
                    v["status"] = "queued"
                    v["speed_mbs"] = 0.0
                    v["eta_s"] = None
                    v["connections"] = 0
                v.setdefault("mode", "http")
                if v["mode"] == "http":
                    v.setdefault("http_bytes", int(v.get("downloaded_bytes") or 0))
                    v.setdefault("torrent_bytes", 0)
                else:
                    v.setdefault("http_bytes", 0)
                    v.setdefault("torrent_bytes", 0)
                v.setdefault("peers", 0)
                v["connections"] = 0
                _downloads[k] = v
    except Exception:
        pass


def save_downloads() -> None:
    try:
        DOWNLOADS_PATH.write_text(json.dumps(_downloads, indent=2, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


load_downloads()


# ===== Telemetría GPU (SQLite, stdlib) =====
TELEMETRY_PATH = DB_DIR / "telemetry.db"
_GPU_RANGES = {"1h": 3600, "6h": 21600, "24h": 86400, "7d": 604800, "all": 30 * 86400}
_gpu_temp_warned = False


def _telemetry_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(str(TELEMETRY_PATH), timeout=5)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _init_telemetry_db() -> None:
    with _telemetry_conn() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS gpu_samples (
                ts REAL NOT NULL, draw_w REAL, limit_w REAL, temp_c REAL, fan_pct REAL,
                util_gpu REAL, util_mem REAL, vram_used_mb REAL, vram_total_mb REAL,
                clk_core_mhz REAL, clk_mem_mhz REAL, pstate TEXT, active_model TEXT,
                tokens_per_s REAL);
            CREATE TABLE IF NOT EXISTS token_events (
                ts REAL NOT NULL, engine TEXT, model TEXT, prompt_tokens INTEGER,
                completion_tokens INTEGER, duration_s REAL, tok_s REAL, energy_wh REAL);
            CREATE TABLE IF NOT EXISTS gpu_logs (
                ts REAL NOT NULL, level TEXT, event TEXT, details TEXT);
            CREATE TABLE IF NOT EXISTS engine_status_snapshot (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                payload_json TEXT NOT NULL,
                updated_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS request_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL, agent TEXT, engine TEXT, model TEXT,
                ttft_ms REAL, duration_ms REAL, queue_ms REAL,
                prompt_tokens INTEGER, completion_tokens INTEGER, tok_s REAL,
                status TEXT, status_code INTEGER,
                prompt_preview TEXT, response_preview TEXT,
                vram_used_mb REAL, vram_total_mb REAL, ram_used_gb REAL,
                temp_c REAL, tok_per_w REAL);
            CREATE TABLE IF NOT EXISTS security_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL, ip TEXT, method TEXT, path TEXT,
                model TEXT, status INTEGER, action TEXT NOT NULL,
                matches_json TEXT, snippet TEXT, note TEXT);
            CREATE INDEX IF NOT EXISTS idx_gpu_samples_ts ON gpu_samples(ts);
            CREATE INDEX IF NOT EXISTS idx_token_events_ts ON token_events(ts);
            CREATE INDEX IF NOT EXISTS idx_gpu_logs_ts ON gpu_logs(ts);
            CREATE INDEX IF NOT EXISTS idx_request_events_ts ON request_events(ts);
            CREATE INDEX IF NOT EXISTS idx_security_events_ts ON security_events(ts);
        """)
        _prune_telemetry(conn)


def _prune_telemetry(conn: sqlite3.Connection) -> None:
    cutoff = time.time() - 30 * 86400
    for tbl in ("gpu_samples", "token_events", "gpu_logs", "request_events"):
        conn.execute(f"DELETE FROM {tbl} WHERE ts < ?", (cutoff,))
    conn.commit()


def _log_gpu(level: str, event: str, details: str = "") -> None:
    try:
        with _telemetry_conn() as conn:
            conn.execute("INSERT INTO gpu_logs(ts, level, event, details) VALUES (?, ?, ?, ?)",
                         (time.time(), level, event, details))
            conn.commit()
    except Exception:
        pass


def _num(v: str) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


_gpu_name_cache: str | None = None


def _is_apple_silicon() -> bool:
    return _os.is_apple_silicon()


def _detect_gpu_form_factor(name: str | None) -> str:
    low = (name or "").lower()
    if any(k in low for k in ("apple", "mlx", "metal")) or re.search(r"\bm[1-5]\b", low):
        return "mlx"
    if _is_apple_silicon() and not low:
        return "mlx"
    if any(k in low for k in ("laptop", "mobile", "max-q", "maxq")):
        return "laptop"
    try:
        if psutil.sensors_battery() is not None:
            return "laptop"
    except Exception:
        pass
    return "pcie"


def _sample_apple_gpu_sync() -> dict[str, Any] | None:
    global _gpu_name_cache
    sample = _os.sample_gpu()
    if sample and sample.get("name"):
        _gpu_name_cache = sample["name"]
    return sample


def _sample_gpu_sync() -> dict[str, Any] | None:
    global _gpu_name_cache
    try:
        res = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,power.draw,power.limit,temperature.gpu,fan.speed,utilization.gpu,utilization.memory,memory.used,memory.total,clocks.current.graphics,clocks.current.memory,pstate", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5)
    except Exception:
        return _sample_apple_gpu_sync()
    if res.returncode != 0 or not res.stdout.strip():
        return _sample_apple_gpu_sync()
    p = [x.strip() for x in res.stdout.strip().splitlines()[0].split(",")]
    if len(p) < 12:
        return _sample_apple_gpu_sync()
    if p[0]:
        _gpu_name_cache = p[0]
    return {"name": p[0], "draw_w": _num(p[1]), "limit_w": _num(p[2]), "temp_c": _num(p[3]),
            "fan_pct": _num(p[4]), "util_gpu": _num(p[5]), "util_mem": _num(p[6]),
            "vram_used_mb": _num(p[7]), "vram_total_mb": _num(p[8]),
            "clk_core_mhz": _num(p[9]), "clk_mem_mhz": _num(p[10]), "pstate": p[11]}


def _insert_gpu_sample(s: dict[str, Any]) -> None:
    with _telemetry_conn() as conn:
        conn.execute("INSERT INTO gpu_samples(ts, draw_w, limit_w, temp_c, fan_pct, util_gpu, util_mem, vram_used_mb, vram_total_mb, clk_core_mhz, clk_mem_mhz, pstate, active_model, tokens_per_s) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     (time.time(), s.get("draw_w"), s.get("limit_w"), s.get("temp_c"), s.get("fan_pct"), s.get("util_gpu"), s.get("util_mem"), s.get("vram_used_mb"), s.get("vram_total_mb"), s.get("clk_core_mhz"), s.get("clk_mem_mhz"), s.get("pstate"), None, None))
        conn.commit()


async def _gpu_sampler_loop() -> None:
    global _gpu_temp_warned
    while True:
        try:
            s = await asyncio.to_thread(_sample_gpu_sync)
            if s:
                await asyncio.to_thread(_insert_gpu_sample, s)
                t = s.get("temp_c")
                if t is not None and t > 80 and not _gpu_temp_warned:
                    _log_gpu("warn", "thermal_peak", f"Temperatura {t:.0f} °C > 80 °C")
                    _gpu_temp_warned = True
                elif t is not None and t < 75 and _gpu_temp_warned:
                    _log_gpu("info", "thermal_cooled", f"Temperatura bajó a {t:.0f} °C")
                    _gpu_temp_warned = False
        except Exception:
            pass
        await asyncio.sleep(5)


def human_bytes(n: int | float) -> str:
    units = ["B", "KB", "MB", "GB", "TB"]
    v = float(n)
    for u in units:
        if v < 1024 or u == units[-1]:
            return f"{v:.1f} {u}" if u != "B" else f"{int(v)} B"
        v /= 1024
    return f"{v:.1f} TB"


def detect_formula_from_text(text: str) -> str | None:
    low = text.lower()
    for formula, tokens in FORMULA_SIGNATURES:
        if any(t in low for t in tokens):
            return formula
    return None


def get_gpu_info() -> list[dict[str, Any]]:
    query = (
        "index,name,driver_version,utilization.gpu,utilization.memory,"
        "memory.used,memory.total,temperature.gpu,power.draw,power.limit"
    )
    try:
        out = subprocess.check_output(
            ["nvidia-smi", f"--query-gpu={query}", "--format=csv,noheader,nounits"],
            text=True,
            timeout=3,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        s = _os.sample_gpu()
        if not s:
            return []
        used = float(s.get("vram_used_mb") or 0.0)
        total = float(s.get("vram_total_mb") or 0.0)
        return [
            {
                "index": 0,
                "name": s.get("name") or "Apple Silicon",
                "driver": "Metal/MLX",
                "util_gpu": float(s.get("util_gpu") or 0.0),
                "util_mem": float(s.get("util_mem") or 0.0),
                "mem_used_mib": used,
                "mem_total_mib": total,
                "mem_pct": round((used / total) * 100, 1) if total else 0.0,
                "temp_c": s.get("temp_c"),
                "power_w": s.get("draw_w"),
                "power_limit_w": s.get("limit_w"),
            }
        ]

    gpus: list[dict[str, Any]] = []
    for line in out.strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 10:
            continue

        def _f(val: str) -> float | None:
            try:
                return float(val)
            except Exception:
                return None

        mem_used = _f(parts[5]) or 0.0
        mem_total = _f(parts[6]) or 1.0
        gpus.append(
            {
                "index": int(_f(parts[0]) or 0),
                "name": parts[1],
                "driver": parts[2],
                "util_gpu": _f(parts[3]) or 0.0,
                "util_mem": _f(parts[4]) or 0.0,
                "mem_used_mib": mem_used,
                "mem_total_mib": mem_total,
                "mem_pct": round((mem_used / mem_total) * 100, 1) if mem_total else 0.0,
                "temp_c": _f(parts[7]),
                "power_w": _f(parts[8]),
                "power_limit_w": _f(parts[9]),
            }
        )
    return gpus


def _is_hidden_mountpoint(mp: str) -> bool:
    if sys.platform == "darwin" and mp.startswith("/System/Volumes/"):
        return True

    if mp.startswith(("/snap/", "/boot/efi", "/run/", "/dev/")):
        return True

    return False


def get_disk_metrics() -> dict[str, Any]:
    global _prev_disk_io, _prev_disk_ts
    now = time.monotonic()
    dt = max(now - _prev_disk_ts, 1e-3) if _prev_disk_ts else 0.0

    # Disk space per mounted partition
    partitions = []
    for p in psutil.disk_partitions(all=False):
        if _is_hidden_mountpoint(p.mountpoint):
            continue
        try:
            u = psutil.disk_usage(p.mountpoint)
        except Exception:
            continue
        if u.total < 1 * (1024 ** 3):
            continue
        partitions.append(
            {
                "device": p.device,
                "mountpoint": p.mountpoint,
                "fstype": p.fstype,
                "total_bytes": u.total,
                "used_bytes": u.used,
                "free_bytes": u.free,
                "pct": round(u.percent, 1),
            }
        )

    # Real-time IOPS and MB/s per physical disk
    counters = psutil.disk_io_counters(perdisk=True) or {}
    io_stats = []
    total_read_iops = 0.0
    total_write_iops = 0.0
    total_read_mbs = 0.0
    total_write_mbs = 0.0

    for disk_name, c in counters.items():
        prev = _prev_disk_io.get(disk_name)
        if prev and dt > 0:
            r_iops = max(0.0, (c.read_count - prev.read_count) / dt)
            w_iops = max(0.0, (c.write_count - prev.write_count) / dt)
            r_mbs = max(0.0, (c.read_bytes - prev.read_bytes) / dt / (1024 * 1024))
            w_mbs = max(0.0, (c.write_bytes - prev.write_bytes) / dt / (1024 * 1024))
        else:
            r_iops = w_iops = r_mbs = w_mbs = 0.0

        total_read_iops += r_iops
        total_write_iops += w_iops
        total_read_mbs += r_mbs
        total_write_mbs += w_mbs

        io_stats.append(
            {
                "disk": disk_name,
                "read_iops": round(r_iops, 1),
                "write_iops": round(w_iops, 1),
                "total_iops": round(r_iops + w_iops, 1),
                "read_mbs": round(r_mbs, 2),
                "write_mbs": round(w_mbs, 2),
            }
        )

    _prev_disk_io = dict(counters)
    _prev_disk_ts = now

    return {
        "partitions": partitions,
        "io": io_stats,
        "totals": {
            "read_iops": round(total_read_iops, 1),
            "write_iops": round(total_write_iops, 1),
            "total_iops": round(total_read_iops + total_write_iops, 1),
            "read_mbs": round(total_read_mbs, 2),
            "write_mbs": round(total_write_mbs, 2),
        },
    }


_TELEMETRY_CACHE: dict[str, Any] | None = None
_TELEMETRY_CACHE_TS: float = 0.0
_TELEMETRY_TTL_S: float = 2.5


def _sample_processes(limit: int = 8) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Single-pass process scan returning (engines, top_processes)."""
    engines: list[dict[str, Any]] = []
    top_items: list[dict[str, Any]] = []
    for proc in psutil.process_iter(["pid", "name", "memory_info", "cpu_percent"]):
        try:
            name = proc.info.get("name") or "?"
            mem = proc.info.get("memory_info")
            rss_mb = round((mem.rss / (1024 * 1024)), 1) if mem else 0.0
            cpu_pct = round(proc.info.get("cpu_percent") or 0.0, 1)
            top_items.append({"pid": proc.info["pid"], "name": name, "ram_mb": rss_mb, "cpu_pct": cpu_pct})

            # Only fetch expensive cmdline for candidate names or small check
            low_name = name.lower()
            if any(k in low_name for k in ("basalt", "strata", "wizza", "qengine", "qwengine", "unsloth", "llama", "ollama", "lm studio", "lmstudio", "lms", "vllm", "sglang", "kobold", "python")):
                try:
                    cmdline = " ".join(proc.cmdline() or [])
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    cmdline = ""
                formula = detect_formula_from_text(f"{name} {cmdline}")
                if formula:
                    engines.append(
                        {
                            "pid": proc.info["pid"],
                            "name": name,
                            "formula": formula,
                            "ram_mb": rss_mb,
                            "cpu_pct": cpu_pct,
                            "cmdline": cmdline[:240],
                        }
                    )
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    top_items.sort(key=lambda x: (x["cpu_pct"], x["ram_mb"]), reverse=True)
    return engines, top_items[:limit]


def get_running_engines() -> list[dict[str, Any]]:
    engines, _ = _sample_processes(8)
    return engines


def get_top_processes(limit: int = 8) -> list[dict[str, Any]]:
    _, top_items = _sample_processes(limit)
    return top_items


def _collect_telemetry_sync() -> dict[str, Any]:
    global _prev_net_io, _prev_net_ts
    cpu_total = psutil.cpu_percent(interval=None)
    cpu_cores = psutil.cpu_percent(interval=None, percpu=True)
    cpu_freq = psutil.cpu_freq()
    vm = psutil.virtual_memory()
    swap = psutil.swap_memory()

    # Network throughput delta
    now = time.monotonic()
    net = psutil.net_io_counters()
    if _prev_net_io and _prev_net_ts:
        dt = max(now - _prev_net_ts, 1e-3)
        rx_mbs = max(0.0, (net.bytes_recv - _prev_net_io.bytes_recv) / dt / (1024 * 1024))
        tx_mbs = max(0.0, (net.bytes_sent - _prev_net_io.bytes_sent) / dt / (1024 * 1024))
    else:
        rx_mbs = tx_mbs = 0.0
    _prev_net_io = net
    _prev_net_ts = now

    engines, top_procs = _sample_processes(8)
    return {
        "ts": time.time(),
        "cpu": {
            "total_pct": round(cpu_total, 1),
            "cores_pct": [round(c, 1) for c in cpu_cores],
            "physical_cores": psutil.cpu_count(logical=False) or 0,
            "logical_cores": psutil.cpu_count(logical=True) or 0,
            "freq_mhz": round(cpu_freq.current, 0) if cpu_freq else None,
        },
        "ram": {
            "total_bytes": vm.total,
            "used_bytes": vm.used,
            "available_bytes": vm.available,
            "pct": round(vm.percent, 1),
            "swap_pct": round(swap.percent, 1),
        },
        "gpus": get_gpu_info(),
        "disk": get_disk_metrics(),
        "net": {"rx_mbs": round(rx_mbs, 2), "tx_mbs": round(tx_mbs, 2)},
        "engines": engines,
        "top_processes": top_procs,
    }


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/telemetry")
async def telemetry() -> dict[str, Any]:
    global _TELEMETRY_CACHE, _TELEMETRY_CACHE_TS
    now = time.monotonic()
    if _TELEMETRY_CACHE is not None and (now - _TELEMETRY_CACHE_TS) < _TELEMETRY_TTL_S:
        return _TELEMETRY_CACHE
    data = await asyncio.to_thread(_collect_telemetry_sync)
    _TELEMETRY_CACHE = data
    _TELEMETRY_CACHE_TS = time.monotonic()
    return data


_GGUF_SHARD_RE = re.compile(r"-(\d{5})-of-(\d{5})\.gguf$", re.I)
_GGUF_AUX_RE = re.compile(r"(^|[-_])(mmproj|dflash\d*|imatrix|mtp|lora)([-_.]|$)", re.I)


def _gguf_shard_parts(path: Path) -> tuple[int, int, str] | None:
    """Return (shard_index, shard_total, prefix) for split GGUFs, else None."""
    m = _GGUF_SHARD_RE.search(path.name)
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), path.name[: m.start()]


def _resolve_gguf_entrypoint(path: Path) -> Path:
    """If path is a secondary shard (e.g. 00002-of-00002), map to 00001-of-N when present."""
    parts = _gguf_shard_parts(path)
    if not parts:
        return path
    idx, total, prefix = parts
    if idx <= 1:
        return path
    first = path.with_name(f"{prefix}-00001-of-{total:05d}.gguf")
    return first if first.exists() else path


def _gguf_missing_shards(path: Path) -> list[str]:
    """Return names of missing sibling shards for a split GGUF."""
    parts = _gguf_shard_parts(path)
    if not parts:
        return []
    _idx, total, prefix = parts
    missing: list[str] = []
    for n in range(1, total + 1):
        part = path.with_name(f"{prefix}-{n:05d}-of-{total:05d}.gguf")
        if not part.is_file():
            missing.append(part.name)
    return missing


def _is_auxiliary_gguf(path: Path) -> bool:
    return bool(_GGUF_AUX_RE.search(path.name))


def _is_loadable_gguf(path: Path) -> bool:
    """True for a complete main GGUF or shard 00001 of a complete split GGUF."""
    if not path.is_file() or path.suffix.lower() != ".gguf":
        return False
    if _is_auxiliary_gguf(path):
        return False
    parts = _gguf_shard_parts(path)
    if parts:
        idx, _total, _prefix = parts
        if idx > 1:
            return False
        if _gguf_missing_shards(path):
            return False
    return True

def _is_complete_safetensors_dir(model_dir: Path) -> bool:
    """True when a local safetensors/MLX model folder has config.json and all required shards."""
    if not model_dir.is_dir() or not (model_dir / "config.json").is_file():
        return False
    files = {p.name for p in model_dir.iterdir() if p.is_file()}
    st_files = [f for f in files if f.lower().endswith(".safetensors")]
    if not st_files:
        return False
    idx_path = model_dir / "model.safetensors.index.json"
    if idx_path.is_file():
        try:
            wm = json.loads(idx_path.read_text(encoding="utf-8")).get("weight_map") or {}
            if not all(shard in files for shard in set(wm.values())):
                return False
        except Exception:
            return False
    shard_totals: dict[str, tuple[set[int], int]] = {}
    for name in st_files:
        m = re.match(r"^(.*)-(\d{5})-of-(\d{5})\.safetensors$", name, re.IGNORECASE)
        if m:
            prefix, idx, total = m.group(1), int(m.group(2)), int(m.group(3))
            seen, _ = shard_totals.setdefault(prefix, (set(), total))
            seen.add(idx)
    for seen, total in shard_totals.values():
        if total > 0 and len(seen) < total:
            return False
    return True



def scan_local_models(cfg: dict[str, Any]) -> dict[str, Any]:
    extensions = {e.lower() for e in cfg.get("model_extensions", [])}
    found: list[dict[str, Any]] = []
    seen: set[str] = set()
    scanned_roots: list[dict[str, Any]] = []

    raw_roots = list(cfg.get("scan_paths") or [])
    dl_dir = str(cfg.get("download_dir") or "").strip()
    if dl_dir and not any(str(Path(p)).lower() == str(Path(dl_dir)).lower() for p in raw_roots):
        raw_roots.insert(0, dl_dir)

    for raw_root in raw_roots:
        root = Path(raw_root)
        exists = root.exists()
        scanned_roots.append({"path": str(root), "exists": exists})
        if not exists:
            continue

        # Walk with reasonable depth limit to avoid slow scans on huge trees
        for dirpath, dirnames, filenames in os.walk(root):
            rel_depth = len(Path(dirpath).relative_to(root).parts)
            if rel_depth > 5:
                dirnames[:] = []
                continue
            for fname in filenames:
                fpath = Path(dirpath) / fname
                ext = fpath.suffix.lower()
                if ext not in extensions:
                    continue
                try:
                    stat = fpath.stat()
                except OSError:
                    continue
                # Ignore tiny metadata/tokenizer files (< 50 MB)
                if stat.st_size < 50 * 1024 * 1024:
                    continue

                is_aux = ext == ".gguf" and _is_auxiliary_gguf(fpath)
                shard_info = _gguf_shard_parts(fpath) if ext == ".gguf" else None
                shard_total = 1
                shard_index = 1
                complete_shards = True
                group_bytes = stat.st_size
                missing_shards: list[str] = []

                if shard_info:
                    shard_index, shard_total, prefix = shard_info
                    first_path = fpath.with_name(f"{prefix}-00001-of-{shard_total:05d}.gguf")
                    # Hide secondary shards when part 1 exists; fold their size into part 1.
                    if shard_index > 1 and first_path.is_file():
                        continue
                    missing_shards = _gguf_missing_shards(fpath)
                    complete_shards = not missing_shards
                    if shard_index == 1:
                        total_sz = 0
                        for n in range(1, shard_total + 1):
                            p_part = fpath.with_name(f"{prefix}-{n:05d}-of-{shard_total:05d}.gguf")
                            try:
                                if p_part.is_file():
                                    total_sz += p_part.stat().st_size
                            except OSError:
                                pass
                        if total_sz > 0:
                            group_bytes = total_sz

                key = str(fpath).lower()
                if key in seen:
                    continue
                seen.add(key)

                loadable = True
                if ext == ".gguf":
                    loadable = (not is_aux) and shard_index == 1 and complete_shards

                formula_hint = detect_formula_from_text(str(fpath)) or MODEL_EXT_FORMULA_HINT.get(ext, "desconocida")
                item: dict[str, Any] = {
                    "name": fname,
                    "path": str(fpath),
                    "dir": str(fpath.parent),
                    "ext": ext,
                    "size_bytes": group_bytes,
                    "size_human": human_bytes(group_bytes),
                    "modified": stat.st_mtime,
                    "formula_hint": formula_hint,
                    "is_auxiliary": is_aux,
                    "loadable": loadable,
                    "shard_index": shard_index,
                    "shard_total": shard_total,
                    "complete_shards": complete_shards,
                }
                if missing_shards:
                    item["missing_shards"] = missing_shards
                found.append(item)

    found.sort(key=lambda x: x["size_bytes"], reverse=True)
    total_bytes = sum(x["size_bytes"] for x in found)
    return {
        "models": found,
        "total_bytes": total_bytes,
        "total_human": human_bytes(total_bytes),
        "scanned_roots": scanned_roots,
    }


async def probe_endpoint(ep: dict[str, Any]) -> dict[str, Any]:
    url = ep.get("health_url") or (ep["base_url"].rstrip("/") + "/models")
    result = {
        "name": ep["name"],
        "formula": ep.get("formula", "custom"),
        "base_url": ep["base_url"],
        "online": False,
        "latency_ms": None,
        "models": [],
        "loaded_models": [],
        "error": None,
    }
    t0 = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=1.5) as client:
            r = await client.get(url)
        result["latency_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        if r.status_code == 200:
            result["online"] = True
            data = r.json()
            if isinstance(data, dict) and isinstance(data.get("data"), list):
                loaded_ids: list[str] = []
                other_ids: list[str] = []
                for m in data["data"]:
                    if not isinstance(m, dict):
                        continue
                    mid = m.get("id")
                    if not mid:
                        continue
                    raw_status = m.get("status")
                    status_val = (
                        str(raw_status.get("value") or raw_status.get("state") or "")
                        if isinstance(raw_status, dict)
                        else str(raw_status or m.get("state") or "")
                    ).strip().lower()
                    if status_val == "loaded":
                        loaded_ids.append(mid)
                    else:
                        other_ids.append(mid)
                result["loaded_models"] = loaded_ids
                result["models"] = loaded_ids + other_ids
            elif isinstance(data, dict) and isinstance(data.get("models"), list):
                result["models"] = [
                    m.get("name") or m.get("model")
                    for m in data["models"]
                    if isinstance(m, dict) and (m.get("name") or m.get("model"))
                ]
        else:
            result["error"] = f"HTTP {r.status_code}"
    except Exception as exc:
        result["error"] = type(exc).__name__
    return result


@app.get("/api/models")
async def models() -> dict[str, Any]:
    cfg = load_config()
    local_data = await asyncio.to_thread(scan_local_models, cfg)
    ep_results = await asyncio.gather(*(probe_endpoint(ep) for ep in cfg.get("endpoints", [])))
    loaded = []
    for ep in ep_results:
        if ep["online"]:
            for mid in ep["models"]:
                loaded.append(
                    {
                        "id": mid,
                        "endpoint_name": ep["name"],
                        "formula": ep["formula"],
                        "base_url": ep["base_url"],
                        "latency_ms": ep["latency_ms"],
                    }
                )
    return {
        "local": local_data,
        "endpoints": ep_results,
        "loaded": loaded,
    }


# ---------------------------------------------------------------------------
# Engine Manager (Install / Start / Stop) & Model Load / Unload
# ---------------------------------------------------------------------------

_install_jobs: dict[str, dict[str, Any]] = {}
_backup_all_state: dict[str, Any] = {
    "running": False,
    "current": None,
    "done": 0,
    "total": 0,
    "skipped": 0,
    "errors": [],
    "message": "",
}
_managed_procs: dict[str, subprocess.Popen[Any]] = {}

_BOOT_CFG = load_config()
_DEFAULT_ENGINES_ROOT = _default_engines_root()
ENGINES_DIR = Path(_BOOT_CFG.get("engines_dir") or os.environ.get("HUB_ENGINES_DIR") or _DEFAULT_ENGINES_ROOT)
TP_ROOT = Path(_BOOT_CFG.get("workspace_dir") or os.environ.get("HUB_WORKSPACE_DIR") or BASE_DIR.parent)

BASALT_ROOT = Path(_BOOT_CFG.get("basalt_root") or os.environ.get("HUB_BASALT_ROOT") or (ENGINES_DIR / "basalt-ada" / "basalt-v0.11.0-ada.3-windows-x64"))
BASALT_EXE = BASALT_ROOT / "bin" / "basalt.exe"
BASALT_AMPERE_ROOT = Path(_BOOT_CFG.get("basalt_ampere_root") or os.environ.get("HUB_BASALT_AMPERE_ROOT") or (ENGINES_DIR / "basalt-ampere" / "basalt-v0.11.0-ampere.4-windows-x64"))
BASALT_AMPERE_EXE = BASALT_AMPERE_ROOT / "bin" / "basalt.exe"
STRATA_DIR = Path(_BOOT_CFG.get("strata_dir") or os.environ.get("HUB_STRATA_DIR") or (ENGINES_DIR / "strata"))
STRATA_EXES = [
    STRATA_DIR / "strata.exe",
    STRATA_DIR / "Strata.exe",
    STRATA_DIR / "bin" / "strata.exe",
    Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Strata" / "Strata.exe",
    Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Strata" / "strata.exe",
    Path(os.environ.get("ProgramFiles", "C:\\Program Files")) / "Strata" / "Strata.exe",
]
_STRATA_DIR_PS = str(STRATA_DIR).replace("'", "''")
WIZZA_DIR = Path(_BOOT_CFG.get("wizza_dir") or os.environ.get("HUB_WIZZA_DIR") or (ENGINES_DIR / "wizza-engine"))
WIZZA_DESKTOP_EXE = WIZZA_DIR / "Wizza Desktop.exe"
WIZZA_CMD = WIZZA_DIR / "WIZZA.cmd"
QENGINE_DIR = Path(_BOOT_CFG.get("qengine_dir") or os.environ.get("HUB_QENGINE_DIR") or (ENGINES_DIR / "qengine"))
QENGINE_EXES = [
    QENGINE_DIR / "qengine-serve.exe",
    QENGINE_DIR / "qengine.exe",
    QENGINE_DIR / "QEngine.exe",
    QENGINE_DIR / "bin" / "qengine-serve.exe",
    QENGINE_DIR / "bin" / "qengine.exe",
    QENGINE_DIR / "bin" / "QEngine.exe",
    Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "QEngine" / "QEngine.exe",
    Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "QEngine" / "qengine-serve.exe",
    Path(os.environ.get("ProgramFiles", "C:\\Program Files")) / "QEngine" / "QEngine.exe",
]
UNSLOTH_EXE = Path(os.environ.get("LOCALAPPDATA", "")) / "Unsloth Studio (Desktop)" / "unsloth-studio.exe"
OCAK_DIR = Path(_BOOT_CFG.get("ocak_dir") or os.environ.get("HUB_OCAK_DIR") or (ENGINES_DIR / "ocak"))
OCAK_EXES = [
    OCAK_DIR / "ocakd.exe",
    OCAK_DIR / "ocakd",
    OCAK_DIR / "bin" / "ocakd.exe",
    Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Ocak" / "ocakd.exe",
    Path.home() / ".local" / "bin" / "ocakd",
]
LLAMA_DIR = Path(_BOOT_CFG.get("llama_dir") or os.environ.get("HUB_LLAMA_DIR") or (ENGINES_DIR / "llama-cpp"))
LLAMA_EXES = [
    LLAMA_DIR / "llama-server.exe",
    LLAMA_DIR / "llama-server",
    LLAMA_DIR / "bin" / "llama-server.exe",
    Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "llama.cpp" / "llama-server.exe",
    Path.home() / ".local" / "bin" / "llama-server",
]
TEMPEST_DIR = Path(_BOOT_CFG.get("tempest_dir") or os.environ.get("HUB_TEMPEST_DIR") or (ENGINES_DIR / "tempest"))
TEMPEST_EXES = [
    TEMPEST_DIR / "tempest.exe",
    TEMPEST_DIR / "tempest-desktop.exe",
    TEMPEST_DIR / "basalt.exe",
    TEMPEST_DIR / "tempest",
    Path.home() / ".local" / "bin" / "tempest",
]
RADIANCE_DIR = Path(_BOOT_CFG.get("radiance_dir") or os.environ.get("HUB_RADIANCE_DIR") or (ENGINES_DIR / "radiance"))
RADIANCE_EXES = [
    RADIANCE_DIR / "radiance",
    RADIANCE_DIR / "radiance-server",
    Path("/usr/bin/radiance"),
    Path("/usr/local/bin/radiance"),
    Path.home() / ".local" / "bin" / "radiance",
]
MIRROR_DIR = Path(_BOOT_CFG.get("mirror_dir") or os.environ.get("HUB_MIRROR_DIR") or (ENGINES_DIR / "_mirror"))
COMFYUI_DIR = Path(_BOOT_CFG.get("comfyui_dir") or os.environ.get("HUB_COMFYUI_DIR") or (ENGINES_DIR / "ComfyUI"))

_BASALT_PARENT_PS = str(BASALT_ROOT.parent).replace("'", "''")
_BASALT_ROOT_PS = str(BASALT_ROOT).replace("'", "''")
_BASALT_AMPERE_PARENT_PS = str(BASALT_AMPERE_ROOT.parent).replace("'", "''")
_BASALT_AMPERE_ROOT_PS = str(BASALT_AMPERE_ROOT).replace("'", "''")
_QENGINE_DIR_PS = str(QENGINE_DIR).replace("'", "''")
_WIZZA_DIR_PS = str(WIZZA_DIR).replace("'", "''")
_OCAK_DIR_PS = str(OCAK_DIR).replace("'", "''")
_LLAMA_DIR_PS = str(LLAMA_DIR).replace("'", "''")
_TEMPEST_DIR_PS = str(TEMPEST_DIR).replace("'", "''")

ENGINE_SPECS: dict[str, dict[str, Any]] = {
    "basalt-ada": {
        "name": "Basalt-Ada",
        "os": ["windows", "linux"],
        "category": "LLM / Visión (.basalt)",
        "desc": "Motor principal ultrarrápido para GPUs NVIDIA (Qwen4, Muse Glimmer, NemoChonk).",
        "port": 8080,
        "can_install": True,
        "install_cmd": [
            "powershell",
            "-NoProfile",
            "-Command",
            f"New-Item -ItemType Directory -Force -Path '{_BASALT_PARENT_PS}' | Out-Null; "
            f"$z='{_BASALT_PARENT_PS}\\basalt.zip'; "
            "Invoke-WebRequest -Uri 'https://github.com/KurrynDev13/Basalt-Ada/releases/download/v0.11.0-ada.3/basalt-v0.11.0-ada.3-windows-x64.zip' -OutFile $z -UseBasicParsing; "
            f"Expand-Archive -Path $z -DestinationPath '{_BASALT_PARENT_PS}' -Force; Remove-Item $z -Force; "
            f"Set-Location '{_BASALT_ROOT_PS}'; uv sync",
        ],
        "check_paths": [BASALT_EXE],
    },
    "basalt-ampere": {
        "name": "Basalt-Ampere",
        "os": ["windows", "linux"],
        "category": "LLM / Visión (.basalt · Ampere sm_86/sm_80)",
        "desc": "Fork de Basalt afinado para GPUs NVIDIA Ampere (RTX 30xx, A100, A6000/A4000) con kernels int8 NVFP4/MoE en :8083.",
        "port": 8083,
        "can_install": True,
        "install_cmd": [
            "powershell",
            "-NoProfile",
            "-Command",
            "$ErrorActionPreference='Stop'; "
            f"New-Item -ItemType Directory -Force -Path '{_BASALT_AMPERE_PARENT_PS}' | Out-Null; "
            f"$z='{_BASALT_AMPERE_PARENT_PS}\\basalt-v0.11.0-ampere.4-windows-x64.zip'; "
            "$u='https://github.com/dunkman/Basalt-Ampere/releases/download/v0.11.0-ampere.4/basalt-v0.11.0-ampere.4-windows-x64.zip'; "
            "Write-Host 'Descargando Basalt-Ampere (~88 MB)...'; "
            "if (Get-Command curl.exe -ErrorAction SilentlyContinue) { & curl.exe -L --fail --retry 3 -o $z $u; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE } } "
            "else { Invoke-WebRequest -Uri $u -OutFile $z -UseBasicParsing }; "
            "Write-Host 'Extrayendo Basalt-Ampere...'; "
            f"Expand-Archive -Path $z -DestinationPath '{_BASALT_AMPERE_PARENT_PS}' -Force; Remove-Item $z -Force; "
            f"$root='{_BASALT_AMPERE_ROOT_PS}'; "
            f"if (-not (Test-Path \"$root\\bin\\basalt.exe\")) {{ "
            f"  $sub = Get-ChildItem -Path '{_BASALT_AMPERE_PARENT_PS}' -Directory | Where-Object {{ Test-Path \"$($_.FullName)\\bin\\basalt.exe\" }} | Select-Object -First 1; "
            "  if ($sub) { $root = $sub.FullName } "
            "}; "
            "if (-not (Test-Path \"$root\\bin\\basalt.exe\")) { throw \"No se encontró bin\\basalt.exe tras extraer en $root\" }; "
            "Set-Location $root; "
            "if (Test-Path 'tools\\get-cublas.ps1') { Write-Host 'Descargando librerías cuBLAS CUDA 13...'; powershell -NoProfile -ExecutionPolicy Bypass -File 'tools\\get-cublas.ps1' }; "
            "if (Test-Path 'pyproject.toml') { uv sync }; "
            "Write-Host \"Basalt-Ampere instalado en $root\"",
        ],
        "check_paths": [BASALT_AMPERE_EXE],
    },
    "strata": {
        "name": "Strata",
        "os": ["windows", "linux", "macos"],
        "category": "LLM / MoE (Multiplataforma · CUDA / Metal / HIP)",
        "desc": "Motor upstream Niko1221/Strata con offloading VRAM/RAM/SSD para MoE grandes (Qwen, NemoChonk, etc.) en :8085.",
        "port": 8085,
        "can_install": True,
        "install_cmd": [
            "powershell",
            "-NoProfile",
            "-Command",
            "$ErrorActionPreference='Stop'; "
            f"$dest='{_STRATA_DIR_PS}'; "
            "New-Item -ItemType Directory -Force -Path $dest | Out-Null; "
            "$psUrl='https://github.com/Niko1221/Strata/releases/latest/download/install.ps1'; "
            "$psFile=Join-Path $dest 'install.ps1'; "
            "Write-Host 'Descargando instalador oficial de Strata...'; "
            "if (Get-Command curl.exe -ErrorAction SilentlyContinue) { & curl.exe -L --fail --retry 3 -o $psFile $psUrl; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE } } "
            "else { Invoke-WebRequest -Uri $psUrl -OutFile $psFile -UseBasicParsing }; "
            "powershell -NoProfile -ExecutionPolicy Bypass -File $psFile",
        ],
        "check_paths": STRATA_EXES,
    },
    "wizza": {
        "name": "Wizza Engine",
        "os": ["windows"],
        "category": "LLM / Visión (GGUF Auto Pack)",
        "desc": "Motor CUDA 12 con Auto Pack y AutoTune en :8090. No soporta arranque sin modelo (modo lazy): al iniciar carga el .gguf de download_dir (o wizza_model en config.json) y luego abre :8090 (log en wizza_hub.log).",
        "port": 8090,
        "can_install": True,
        "install_cmd": [
            "powershell",
            "-NoProfile",
            "-Command",
            "$ErrorActionPreference='Stop'; "
            f"New-Item -ItemType Directory -Force -Path '{_WIZZA_DIR_PS}' | Out-Null; "
            f"$p1='{_WIZZA_DIR_PS}\\wizza-engine-v2.5.19-windows-x64.7z.001'; "
            f"$p2='{_WIZZA_DIR_PS}\\wizza-engine-v2.5.19-windows-x64.7z.002'; "
            "Invoke-WebRequest -Uri 'https://github.com/siriwiz/wizza-engine/releases/download/v2.5.19/wizza-engine-v2.5.19-windows-x64.7z.001' -OutFile $p1 -UseBasicParsing; "
            "Invoke-WebRequest -Uri 'https://github.com/siriwiz/wizza-engine/releases/download/v2.5.19/wizza-engine-v2.5.19-windows-x64.7z.002' -OutFile $p2 -UseBasicParsing; "
            "$sz=if (Test-Path 'C:\\Program Files\\7-Zip\\7z.exe') {'C:\\Program Files\\7-Zip\\7z.exe'} else {'7z'}; "
            f"& $sz x $p1 '-o{WIZZA_DIR}' -y; "
            "if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; "
            "Remove-Item $p1,$p2 -Force",
        ],
        "check_paths": [WIZZA_DESKTOP_EXE, WIZZA_CMD],
    },
    "qengine": {
        "name": "QEngine (Blackwell)",
        "os": ["windows", "linux"],
        "category": "LLM / MoE (RTX 30/40/50 · Blackwell)",
        "desc": "Motor MIT optimizado para NVIDIA Blackwell (sm_120) y RTX 30/40/50 con API OpenAI y Anthropic en :8004. Instala el paquete portátil oficial win-x64 automáticamente.",
        "port": 8004,
        "can_install": True,
        "install_cmd": [
            "powershell",
            "-NoProfile",
            "-Command",
            "$ErrorActionPreference='Stop'; "
            f"$dest='{_QENGINE_DIR_PS}'; "
            "New-Item -ItemType Directory -Force -Path $dest | Out-Null; "
            "$fallback='https://github.com/bpx03/QEngine/releases/download/v2.7.2/QEngine-2.7.2-win-x64.zip'; "
            "$u=$fallback; $name='QEngine-2.7.2-win-x64.zip'; "
            "try { "
            "  $rel = Invoke-RestMethod -Uri 'https://api.github.com/repos/bpx03/QEngine/releases/latest' -Headers @{'User-Agent'='slickhub'} -TimeoutSec 20; "
            "  $asset = $rel.assets | Where-Object { $_.name -match 'win-x64\\.zip$' } | Select-Object -First 1; "
            "  if ($asset -and $asset.browser_download_url) { $u = $asset.browser_download_url; $name = $asset.name } "
            "} catch { Write-Host 'No se pudo consultar latest release; usando v2.7.2...' }; "
            "$z = Join-Path $dest $name; "
            "Write-Host \"Descargando $name (~700 MB)...\"; "
            "if (Get-Command curl.exe -ErrorAction SilentlyContinue) { & curl.exe -L --fail --retry 3 -o $z $u; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE } } "
            "else { Invoke-WebRequest -Uri $u -OutFile $z -UseBasicParsing }; "
            "Write-Host \"Extrayendo $name en $dest...\"; "
            "Expand-Archive -Path $z -DestinationPath $dest -Force; Remove-Item $z -Force; "
            "$exe = Get-ChildItem -Path $dest -Recurse -File -Include 'qengine-serve.exe','qengine.exe','QEngine.exe' | Select-Object -First 1; "
            "if (-not $exe) { throw \"No se encontró ejecutable de QEngine tras extraer en $dest\" }; "
            "Write-Host \"QEngine instalado: $($exe.FullName)\"",
        ],
        "check_paths": QENGINE_EXES,
    },
    "ocak": {
        "name": "Ocak (Vulkan)",
        "os": ["windows", "linux"],
        "category": "LLM / MoE (AMD · Vulkan)",
        "desc": "Motor Rust estilo Wizza con kernels Vulkan 1.3 propios, MoE y speculative decoding en :8091 (ideal para AMD Radeon RDNA 3/4).",
        "port": 8091,
        "can_install": sys.platform == "win32",
        "install_cmd": [
            "powershell",
            "-NoProfile",
            "-Command",
            "$ErrorActionPreference='Stop'; "
            f"$dest='{_OCAK_DIR_PS}'; "
            "New-Item -ItemType Directory -Force -Path $dest | Out-Null; "
            "$rel = Invoke-RestMethod -Uri 'https://api.github.com/repos/Mechres/ocak/releases/latest' -Headers @{'User-Agent'='slickhub'} -TimeoutSec 20; "
            "$asset = $rel.assets | Where-Object { $_.name -match 'windows.*\\.zip$|win.*\\.zip$' } | Select-Object -First 1; "
            "if (-not $asset -or -not $asset.browser_download_url) { throw 'No se encontró paquete Windows (.zip) en Mechres/ocak releases' }; "
            "$z = Join-Path $dest $asset.name; "
            "Write-Host \"Descargando $($asset.name)...\"; "
            "if (Get-Command curl.exe -ErrorAction SilentlyContinue) { & curl.exe -L --fail --retry 3 -o $z $asset.browser_download_url; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE } } "
            "else { Invoke-WebRequest -Uri $asset.browser_download_url -OutFile $z -UseBasicParsing }; "
            "Expand-Archive -Path $z -DestinationPath $dest -Force; Remove-Item $z -Force; "
            "$exe = Get-ChildItem -Path $dest -Recurse -File -Filter 'ocakd.exe' | Select-Object -First 1; "
            "if (-not $exe) { throw \"No se encontró ocakd.exe tras extraer en $dest\" }; "
            "Write-Host \"Ocak instalado: $($exe.FullName)\"",
        ],
        "check_paths": OCAK_EXES,
    },
    "llama-server": {
        "name": "llama-server (Vulkan)",
        "os": ["windows", "linux", "macos"],
        "category": "LLM (GGUF · Vulkan / CPU)",
        "desc": "Servidor oficial de llama.cpp compilado con Vulkan en :8081 (-fa on, KV cache Q4). Ideal para AMD Radeon RX 9070 XT y GPUs sin CUDA.",
        "port": 8081,
        "can_install": sys.platform == "win32",
        "install_cmd": [
            "powershell",
            "-NoProfile",
            "-Command",
            "$ErrorActionPreference='Stop'; "
            f"$dest='{_LLAMA_DIR_PS}'; "
            "New-Item -ItemType Directory -Force -Path $dest | Out-Null; "
            "$rel = Invoke-RestMethod -Uri 'https://api.github.com/repos/ggml-org/llama.cpp/releases/latest' -Headers @{'User-Agent'='slickhub'} -TimeoutSec 20; "
            "$asset = $rel.assets | Where-Object { $_.name -match 'bin-win-vulkan-x64\\.zip$' } | Select-Object -First 1; "
            "if (-not $asset -or -not $asset.browser_download_url) { throw 'No se encontró bin-win-vulkan-x64.zip en ggml-org/llama.cpp releases' }; "
            "$z = Join-Path $dest $asset.name; "
            "Write-Host \"Descargando $($asset.name)...\"; "
            "if (Get-Command curl.exe -ErrorAction SilentlyContinue) { & curl.exe -L --fail --retry 3 -o $z $asset.browser_download_url; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE } } "
            "else { Invoke-WebRequest -Uri $asset.browser_download_url -OutFile $z -UseBasicParsing }; "
            "Expand-Archive -Path $z -DestinationPath $dest -Force; Remove-Item $z -Force; "
            "$exe = Get-ChildItem -Path $dest -Recurse -File -Filter 'llama-server.exe' | Select-Object -First 1; "
            "if (-not $exe) { throw \"No se encontró llama-server.exe tras extraer en $dest\" }; "
            "Write-Host \"llama-server instalado: $($exe.FullName)\"",
        ],
        "check_paths": LLAMA_EXES,
    },
    "tempest": {
        "name": "Tempest (AMD HIP)",
        "os": ["windows", "linux"],
        "category": "LLM / Visión (.basalt · RDNA 2/3/4)",
        "desc": "Port nativo de Basalt/Caldera a AMD HIP/ROCm (rimuwu1/tempest) afinado para RX 9070 XT en :8092 (NVFP4, speculative decoding, contextos largos).",
        "port": 8092,
        "can_install": sys.platform == "win32",
        "install_cmd": [
            "powershell",
            "-NoProfile",
            "-Command",
            "$ErrorActionPreference='Stop'; "
            f"$dest='{_TEMPEST_DIR_PS}'; "
            "New-Item -ItemType Directory -Force -Path $dest | Out-Null; "
            "$rel = Invoke-RestMethod -Uri 'https://api.github.com/repos/rimuwu1/tempest/releases/latest' -Headers @{'User-Agent'='slickhub'} -TimeoutSec 20; "
            "$asset = $rel.assets | Where-Object { $_.name -match 'win.*\\.zip$|rdna.*\\.zip$|\\.zip$' } | Select-Object -First 1; "
            "if (-not $asset -or -not $asset.browser_download_url) { throw 'No se encontró paquete Windows (.zip) en rimuwu1/tempest releases' }; "
            "$z = Join-Path $dest $asset.name; "
            "Write-Host \"Descargando $($asset.name)...\"; "
            "if (Get-Command curl.exe -ErrorAction SilentlyContinue) { & curl.exe -L --fail --retry 3 -o $z $asset.browser_download_url; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE } } "
            "else { Invoke-WebRequest -Uri $asset.browser_download_url -OutFile $z -UseBasicParsing }; "
            "Expand-Archive -Path $z -DestinationPath $dest -Force; Remove-Item $z -Force; "
            "$exe = Get-ChildItem -Path $dest -Recurse -File -Include 'tempest.exe','tempest-desktop.exe','basalt.exe' | Select-Object -First 1; "
            "if (-not $exe) { throw \"No se encontró ejecutable de Tempest tras extraer en $dest\" }; "
            "Write-Host \"Tempest instalado: $($exe.FullName)\"",
        ],
        "check_paths": TEMPEST_EXES,
    },
    "radiance": {
        "name": "Radiance (ROCm/HIP)",
        "os": ["linux"],
        "category": "LLM / Multimodal (AMD Linux · libr4d)",
        "desc": "Motor C++20/HIP standalone (StillDeadcode/radiance) con kernels libr4d para RDNA4 (FP8/MXFP4) en :8093. Solo Linux nativo (o WSL2 en Windows).",
        "port": 8093,
        "can_install": False,
        "install_cmd": [],
        "check_paths": RADIANCE_EXES,
    },
    "unsloth": {
        "name": "Unsloth Desktop",
        "os": ["windows", "linux", "macos"],
        "category": "LLM / QLoRA (GGUF)",
        "desc": "App de escritorio con chat, API en :8888 y fine-tuning local.",
        "port": 8888,
        "can_install": True,
        "install_cmd": ["winget", "install", "--id", "UnslothAI.Unsloth", "-e", "--accept-source-agreements", "--accept-package-agreements"],
        "check_paths": [UNSLOTH_EXE],
    },
    "ollama": {
        "name": "Ollama",
        "os": ["windows", "linux", "macos"],
        "category": "LLM (GGUF fácil)",
        "desc": "Servidor CLI/API súper sencillo para modelos GGUF en :11434.",
        "port": 11434,
        "can_install": True,
        "install_cmd": (
            ["winget", "install", "--id", "Ollama.Ollama", "-e", "--accept-source-agreements", "--accept-package-agreements"]
            if sys.platform == "win32"
            else ["sh", "-c", "curl -fsSL https://ollama.com/install.sh | sh"]
        ),
        "check_paths": [Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Ollama" / "ollama.exe"],
    },
    "omlx": {
        "name": "oMLX",
        "os": ["macos"],
        "category": "LLM / Agentes (Apple Silicon · Metal)",
        "desc": "Servidor MLX de alto rendimiento con caché KV paginada en SSD NVMe, continuous batching, MTP y API OpenAI/Anthropic en :8000.",
        "port": 8000,
        "can_install": sys.platform == "darwin",
        "install_cmd": ["sh", "-c", "brew tap jundot/omlx https://github.com/jundot/omlx && brew trust --formula jundot/omlx/omlx && brew install omlx"],
        "check_paths": [Path("/Applications/oMLX.app")],
    },
    "splash": {
        "name": "Splash (Metal)",
        "os": ["macos"],
        "category": "LLM (Apple Silicon · Metal · macOS 26.4+)",
        "desc": "Motor nativo Metal/Apple Silicon de Inco AI orientado a máximo throughput (tok/s) y API OpenAI/Anthropic en :8005. Requiere macOS Tahoe 26.4+.",
        "port": 8005,
        "can_install": sys.platform == "darwin",
        "install_cmd": ["brew", "install", "incoai/tap/splash"],
        "check_paths": [],
    },
    "mtplx": {
        "name": "MTPLX (MTP)",
        "os": ["macos"],
        "category": "LLM / MTP (Apple Silicon · MLX)",
        "desc": "Runtime Apple Silicon con Multi-Token Prediction (MTP) nativo sobre MLX y perfiles térmicos en :8006.",
        "port": 8006,
        "can_install": sys.platform == "darwin",
        "install_cmd": ["uv", "pip", "install", "-U", "mtplx"],
        "check_paths": [],
    },
    "mlx-lm": {
        "name": "MLX LM Server",
        "os": ["macos"],
        "category": "LLM (Apple Silicon · MLX)",
        "desc": "Servidor OpenAI-compatible nativo para Apple Silicon (Metal/MLX) en :8082.",
        "port": 8082,
        "can_install": sys.platform == "darwin",
        "install_cmd": ["uv", "pip", "install", "mlx-lm"],
        "check_paths": [],
    },
    "mlx-vlm": {
        "name": "MLX VLM Server",
        "os": ["macos"],
        "category": "LLM / Visión (Apple Silicon · MLX)",
        "desc": "Servidor OpenAI-compatible multimodal (texto + visión) para Apple Silicon (Metal/MLX) en :8084.",
        "port": 8084,
        "can_install": sys.platform == "darwin",
        "install_cmd": ["uv", "pip", "install", "mlx-vlm"],
        "check_paths": [],
    },
    "comfyui": {
        "name": "ComfyUI",
        "os": ["windows", "linux", "macos"],
        "category": "Imagen / 3D (FLUX, TRELLIS.2)",
        "desc": "Interfaz por nodos ideal para FLUX.1 y TRELLIS.2.",
        "port": 8188,
        "can_install": True,
        "install_cmd": ["git", "clone", "--progress", "https://github.com/comfyanonymous/ComfyUI.git", str(COMFYUI_DIR)],
        "check_paths": [COMFYUI_DIR / "main.py", TP_ROOT / "ComfyUI" / "main.py"],
    },
    "acestep": {
        "name": "ACE-Step 1.5",
        "os": ["windows", "linux", "macos"],
        "category": "Música (< 4 GB VRAM)",
        "desc": "Generación musical rápida local detectada en tu workspace TP.",
        "port": None,
        "can_install": True,
        "install_cmd": ["git", "clone", "https://github.com/ACE-Music/ACE-Step-1.5.git", str(TP_ROOT / "ACE-Step-1.5")],
        "check_paths": [TP_ROOT / "ACE-Step-1.5"],
    },
    "heartmula": {
        "name": "HeartMuLa Lab",
        "os": ["windows", "linux", "macos"],
        "category": "Música + Letra",
        "desc": "Generación de canciones y covers detectada en tu workspace TP.",
        "port": None,
        "can_install": True,
        "install_cmd": ["git", "clone", "https://github.com/HeartMuLa/heartlib.git", str(TP_ROOT / "heartlib")],
        "check_paths": [TP_ROOT / "heartmula-lab", TP_ROOT / "heartlib"],
    },
    "hermes": {
        "name": "Hermes Agent (Gateway + Web :9120)",
        "os": ["windows", "linux", "macos"],
        "category": "Agente AI (Telegram / Webapp)",
        "desc": "Agente autónomo con gateway de Telegram y webapp integrada en :9120 (mismo proceso). Conéctalo a tu proxy :8765/v1.",
        "port": 9120,
        "can_install": True,
        "install_cmd": [
            "powershell",
            "-NoProfile",
            "-Command",
            "iex (irm https://hermesagent.com/install.ps1)",
        ],
        "check_paths": [
            Path(os.environ.get("LOCALAPPDATA", "")) / "hermes" / "bin" / "hermes.exe",
            Path.home() / ".hermes" / "bin" / "hermes.exe",
            Path.home() / ".local" / "bin" / "hermes.exe",
        ],
    },
}


def _which_tool(name: str) -> str | None:
    """Find an engine CLI across PATH, the active Python env, DATA_DIR/venv, and common macOS/Linux dirs."""
    import shutil
    hit = shutil.which(name)
    if hit:
        return hit
    is_win = os.name == "nt"
    cands: list[Path] = []
    sub_bins = ("Scripts",) if is_win else ("bin",)
    exe_names = (f"{name}.exe", name) if is_win else (name,)
    roots = [
        Path(sys.executable).parent,
        *(DATA_DIR / "venv" / sb for sb in sub_bins),
        *(BASE_DIR / ".venv" / sb for sb in sub_bins),
        *(ENGINES_DIR / "venv" / sb for sb in sub_bins),
        *(ENGINES_DIR / ".venv" / sb for sb in sub_bins),
    ]
    if not is_win:
        roots += [Path.home() / ".local" / "bin", Path("/opt/homebrew/bin"), Path("/usr/local/bin")]
    for root in roots:
        for exe in exe_names:
            p = root / exe
            if p.is_file() and (is_win or os.access(p, os.X_OK)):
                return str(p)
    return None


def _find_engine_path(eid: str) -> str | None:
    spec = ENGINE_SPECS[eid]
    for p in spec["check_paths"]:
        if p.exists():
            return str(p)
    if eid == "qengine" and QENGINE_DIR.exists():
        for pat in ("qengine-serve.exe", "qengine.exe", "QEngine.exe"):
            hit = next((p for p in QENGINE_DIR.rglob(pat) if p.is_file()), None)
            if hit:
                return str(hit)
    if eid == "ocak":
        if OCAK_DIR.exists():
            for pat in ("ocakd.exe", "ocakd"):
                hit = next((p for p in OCAK_DIR.rglob(pat) if p.is_file()), None)
                if hit:
                    return str(hit)
        import shutil
        return shutil.which("ocakd")
    if eid == "llama-server":
        if LLAMA_DIR.exists():
            for pat in ("llama-server.exe", "llama-server"):
                hit = next((p for p in LLAMA_DIR.rglob(pat) if p.is_file()), None)
                if hit:
                    return str(hit)
        import shutil
        return shutil.which("llama-server")
    if eid == "tempest":
        if TEMPEST_DIR.exists():
            for pat in ("tempest.exe", "tempest-desktop.exe", "basalt.exe", "tempest"):
                hit = next((p for p in TEMPEST_DIR.rglob(pat) if p.is_file()), None)
                if hit:
                    return str(hit)
        import shutil
        return shutil.which("tempest")
    if eid == "radiance":
        if RADIANCE_DIR.exists():
            for pat in ("radiance", "radiance-server"):
                hit = next((p for p in RADIANCE_DIR.rglob(pat) if p.is_file()), None)
                if hit:
                    return str(hit)
        import shutil
        return shutil.which("radiance") or shutil.which("radiance-server")
    if eid == "basalt-ampere" and BASALT_AMPERE_ROOT.parent.exists():
        hit = next((p for p in BASALT_AMPERE_ROOT.parent.rglob("basalt.exe") if p.is_file()), None)
        if hit:
            return str(hit)
    if eid in ("ollama", "hermes", "omlx", "splash", "mtplx"):
        return _which_tool(eid)
    if eid == "mlx-lm":
        import importlib.util
        return _which_tool("mlx_lm.server") or (str(Path(spec_path)) if (s := importlib.util.find_spec("mlx_lm")) and (spec_path := s.origin) else None)
    if eid == "mlx-vlm":
        import importlib.util
        return _which_tool("mlx_vlm.server") or (str(Path(spec_path)) if (s := importlib.util.find_spec("mlx_vlm")) and (spec_path := s.origin) else None)
    return None


def _engine_running_procs(eid: str) -> list[dict[str, Any]]:
    keys = {
        "basalt-ada": ["basalt.exe", "basalt-ada"],
        "basalt-ampere": ["basalt-ampere", "basalt_ampere"],
        "strata": ["strata.exe", "strata-control", "strata"],
        "wizza": ["wizza desktop", "wizza-engine", "wizza_server", "wizza_launcher"],
        "qengine": ["qengine-serve", "qengine.exe", "qengine", "qwengine"],
        "ocak": ["ocakd.exe", "ocakd"],
        "llama-server": ["llama-server.exe", "llama-server"],
        "tempest": ["tempest.exe", "tempest-desktop.exe", "tempest"],
        "radiance": ["radiance-server", "radiance"],
        "unsloth": ["unsloth-studio", "unsloth"],
        "ollama": ["ollama"],
        "omlx": ["omlx serve", "omlx.app", "omlx"],
        "splash": ["splash serve", "splash"],
        "mtplx": ["mtplx.server.openai", "mtplx serve", "mtplx start", "mtplx quickstart", "mtplx"],
        "mlx-lm": ["mlx_lm.server", "mlx_lm"],
        "mlx-vlm": ["mlx_vlm.server", "mlx_vlm"],
        "comfyui": ["comfyui"],
        "acestep": ["ace-step", "acestep"],
        "heartmula": ["heartmula"],
        "hermes": ["hermes.exe", "hermes_cli", "hermes-agent", "hermes_agent", "hermes gateway", "hermes dashboard", "hermes webapp"],
    }.get(eid, [eid])
    hits = []
    for p in psutil.process_iter(["pid", "name", "cmdline", "memory_info"]):
        try:
            text = f"{p.info.get('name') or ''} {' '.join(p.info.get('cmdline') or [])}".lower()
            if any(k in text for k in keys):
                # Avoid matching our own server.py or unrelated python check
                if "server:app" in text:
                    continue
                if eid == "basalt-ada" and ("basalt-ampere" in text or "basalt_ampere" in text):
                    continue
                hits.append({
                    "pid": p.info["pid"],
                    "name": p.info.get("name") or "",
                    "ram_mb": round((p.info["memory_info"].rss / (1024 * 1024)), 1) if p.info.get("memory_info") else 0.0,
                })
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return hits


def _detect_gpu_arch(name: str | None = None) -> dict[str, str]:
    return hw_domain.detect_gpu_arch(name or _gpu_name_cache or "")


def _engine_arch_compat(eid: str, gpu_arch: dict[str, str]) -> dict[str, Any]:
    return hw_domain.engine_arch_compat(eid, gpu_arch)


@app.get("/api/engines/{eid}/logs")
async def get_engine_logs(eid: str) -> dict[str, Any]:
    if eid not in ENGINE_SPECS:
        raise HTTPException(status_code=404, detail="Motor desconocido.")
    if eid == "basalt-ada":
        return await basalt_live()
    spec = ENGINE_SPECS[eid]
    lines: list[str] = []
    source = ""
    candidates: list[Path] = []
    if eid == "wizza":
        candidates.append(WIZZA_DIR / "wizza_hub.log")
    elif eid in ("omlx", "splash", "mtplx", "mlx-lm", "mlx-vlm"):
        candidates.append(DB_DIR / f"{eid}.log")
    elif eid == "basalt-ampere" and BASALT_AMPERE_ROOT.exists():
        candidates.extend(sorted(BASALT_AMPERE_ROOT.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)[:1])
    elif eid == "strata" and STRATA_DIR.exists():
        candidates.extend(sorted(STRATA_DIR.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)[:1])
    elif eid == "qengine" and QENGINE_DIR.exists():
        candidates.extend(sorted(QENGINE_DIR.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)[:1])

    for lp in candidates:
        if lp.exists() and lp.is_file():
            try:
                raw = lp.read_text(encoding="utf-8", errors="replace").splitlines()
                lines = raw[-120:]
                source = str(lp)
                break
            except Exception:
                pass

    if not lines:
        job = _install_jobs.get(eid)
        if job and job.get("log"):
            lines = [f"[install:{job.get('status')}] {x}" for x in list(job.get("log") or [])[-80:]]
            source = "install_job"
        else:
            ilog = DB_DIR / f"{eid}-install.log"
            if ilog.exists():
                try:
                    lines = ilog.read_text(encoding="utf-8", errors="replace").splitlines()[-80:]
                    source = ilog.name
                except Exception:
                    pass

    procs = _engine_running_procs(eid)
    if not lines:
        if procs:
            lines = [f"Proceso activo: PID {p['pid']} · {p['name']} · {(p['ram_mb']/1024):.2f} GB RAM" for p in procs]
            source = "process"
        else:
            found = _find_engine_path(eid)
            lines = [
                f"{spec['name']} está {'instalado en ' + found if found else 'no instalado'}.",
                "Sin archivo de log todavía.",
            ]
            source = "status"
    return {
        "engine_id": eid,
        "online": bool(procs),
        "source": source,
        "lines": lines,
        "ping_ms": None,
    }


_ENGINE_PROC_KEYS: dict[str, list[str]] = {
    "basalt-ada": ["basalt.exe", "basalt-ada"],
    "basalt-ampere": ["basalt-ampere", "basalt_ampere"],
    "strata": ["strata.exe", "strata-control", "strata"],
    "wizza": ["wizza desktop", "wizza-engine", "wizza_server", "wizza_launcher"],
    "qengine": ["qengine-serve", "qengine.exe", "qengine", "qwengine"],
    "ocak": ["ocakd.exe", "ocakd"],
    "llama-server": ["llama-server.exe", "llama-server"],
    "tempest": ["tempest.exe", "tempest-desktop.exe", "tempest"],
    "radiance": ["radiance-server", "radiance"],
    "unsloth": ["unsloth-studio", "unsloth"],
    "ollama": ["ollama"],
    "mlx-lm": ["mlx_lm.server", "mlx_lm"],
    "mlx-vlm": ["mlx_vlm.server", "mlx_vlm"],
    "comfyui": ["comfyui"],
    "acestep": ["ace-step", "acestep"],
    "heartmula": ["heartmula"],
    "hermes": ["hermes.exe", "hermes_cli", "hermes-agent", "hermes_agent", "hermes gateway", "hermes dashboard", "hermes webapp"],
}


def _scan_all_engine_procs(engine_ids: set[str] | frozenset[str] | None = None) -> dict[str, list[dict[str, Any]]]:
    """Single psutil process_iter pass for all requested engines."""
    ids = tuple(dict.fromkeys([*ENGINE_SPECS, *(engine_ids or ())]))
    hits: dict[str, list[dict[str, Any]]] = {eid: [] for eid in ids}
    for p in psutil.process_iter(["pid", "name", "cmdline", "memory_info"]):
        try:
            text = f"{p.info.get('name') or ''} {' '.join(p.info.get('cmdline') or [])}".lower()
            if "server:app" in text:
                continue
            info = None
            for eid in ids:
                keys = _ENGINE_PROC_KEYS.get(eid, [eid])
                if any(k in text for k in keys):
                    if eid == "basalt-ada" and ("basalt-ampere" in text or "basalt_ampere" in text):
                        continue
                    if info is None:
                        info = {
                            "pid": p.info["pid"],
                            "name": p.info.get("name") or "",
                            "ram_mb": round((p.info["memory_info"].rss / (1024 * 1024)), 1) if p.info.get("memory_info") else 0.0,
                        }
                    hits[eid].append(info)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return hits


def _engine_can_install(spec: dict[str, Any]) -> bool:
    if not spec.get("can_install"):
        return False
    cmd = spec.get("install_cmd") or []
    if not cmd:
        return False
    if sys.platform != "win32" and str(cmd[0]).lower() in ("powershell", "powershell.exe", "winget", "winget.exe", "cmd"):
        return False
    return True



def _refresh_engines_snapshot_sync() -> dict[str, Any]:
    if not _gpu_name_cache:
        _sample_gpu_sync()
    gpu_arch = _detect_gpu_arch(_gpu_name_cache)
    autostart_set = set(load_config().get("autostart_engines") or [])
    current_os = "windows" if sys.platform == "win32" else ("macos" if sys.platform == "darwin" else "linux")
    proc_map = _scan_all_engine_procs()
    out = []
    for eid, spec in ENGINE_SPECS.items():
        os_list = list(spec.get("os") or ["windows", "linux", "macos"])
        os_supported = current_os in os_list
        found_path = _find_engine_path(eid)
        procs = proc_map.get(eid, [])
        job = _install_jobs.get(eid)
        full_log = list(job.get("log") or []) if job else []
        if not full_log:
            ilog = DB_DIR / f"{eid}-install.log"
            if ilog.exists():
                try:
                    full_log = ilog.read_text(encoding="utf-8", errors="replace").splitlines()[-200:]
                except Exception:
                    pass
        out.append({
            "id": eid,
            "name": spec["name"],
            "category": spec["category"],
            "desc": spec["desc"],
            "port": spec["port"],
            "installed": bool(found_path),
            "path": found_path,
            "running": len(procs) > 0,
            "procs": procs,
            "can_install": _engine_can_install(spec),
            "can_start": bool(found_path) and eid in ("basalt-ada", "basalt-ampere", "strata", "wizza", "qengine", "ocak", "llama-server", "tempest", "radiance", "unsloth", "ollama", "omlx", "splash", "mtplx", "mlx-lm", "mlx-vlm", "acestep", "heartmula", "hermes"),
            "os": os_list,
            "os_supported": os_supported,
            "autostart": eid in autostart_set,
            "arch_compat": _engine_arch_compat(eid, gpu_arch),
            "install_status": job["status"] if job else None,
            "install_log": full_log[-8:],
            "install_log_full": full_log,
        })
    payload = {
        "engines": out,
        "gpu_arch": gpu_arch,
        "autostart_engines": sorted(autostart_set),
        "updated_at": time.time(),
    }
    try:
        with sqlite3.connect(TELEMETRY_PATH) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO engine_status_snapshot(id, payload_json, updated_at) VALUES (1, ?, ?)",
                (json.dumps(payload, ensure_ascii=False), payload["updated_at"]),
            )
    except Exception:
        pass
    return payload


def _read_engines_snapshot_sync() -> dict[str, Any] | None:
    try:
        with sqlite3.connect(TELEMETRY_PATH) as conn:
            row = conn.execute("SELECT payload_json FROM engine_status_snapshot WHERE id = 1").fetchone()
            if row and row[0]:
                return json.loads(row[0])
    except Exception:
        pass
    return None


async def _engines_monitor_loop() -> None:
    while True:
        try:
            await asyncio.to_thread(_refresh_engines_snapshot_sync)
        except Exception:
            pass
        await asyncio.sleep(5.0)


@app.on_event("startup")
async def _startup_engines_monitor() -> None:
    asyncio.create_task(_engines_monitor_loop())


@app.get("/api/engines/manage")
async def engines_manage_status() -> dict[str, Any]:
    snap = await asyncio.to_thread(_read_engines_snapshot_sync)
    if snap is not None:
        return snap
    return await asyncio.to_thread(_refresh_engines_snapshot_sync)


class AutostartEnginesRequest(BaseModel):
    engines: list[str]


@app.get("/api/engines/autostart")
async def get_autostart_engines() -> dict[str, Any]:
    cfg = load_config()
    cur = [e for e in (cfg.get("autostart_engines") or []) if e in ENGINE_SPECS]
    return {"autostart_engines": cur}


@app.post("/api/engines/autostart")
async def set_autostart_engines(req: AutostartEnginesRequest) -> dict[str, Any]:
    valid = []
    seen = set()
    for eid in req.engines:
        if eid in ENGINE_SPECS and eid not in seen:
            valid.append(eid)
            seen.add(eid)
    cfg = load_config()
    cfg["autostart_engines"] = valid
    save_config(cfg)
    return {"ok": True, "autostart_engines": valid, "message": f"Inicio automático actualizado ({len(valid)} motor/es)."}


async def _run_engine_install(eid: str, cmd: list[str]) -> None:
    job = _install_jobs[eid]
    job["status"] = "installing"
    job["log"].append("$ " + " ".join(cmd))

    def _run_sync() -> int:
        if eid == "comfyui":
            COMFYUI_DIR.parent.mkdir(parents=True, exist_ok=True)
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        assert proc.stdout is not None
        for raw_line in iter(proc.stdout.readline, b""):
            text = raw_line.decode("utf-8", errors="replace").strip()
            if text:
                job["log"].append(text)
                if len(job["log"]) > 200:
                    job["log"] = job["log"][-200:]
        return proc.wait()

    try:
        rc = await asyncio.to_thread(_run_sync)
        job["status"] = "done" if rc == 0 else "error"
        job["log"].append(f"[exit {rc}]")
    except Exception as exc:
        job["status"] = "error"
        job["log"].append(f"ERROR: {type(exc).__name__}: {exc}")
    finally:
        try:
            (DB_DIR / f"{eid}-install.log").write_text("\n".join(job["log"][-200:]), encoding="utf-8", errors="replace")
        except Exception:
            pass


@app.post("/api/engines/{eid}/install")
async def engine_install(eid: str) -> dict[str, Any]:
    spec = ENGINE_SPECS.get(eid)
    if not spec or not _engine_can_install(spec):
        raise HTTPException(status_code=400, detail="Este motor no tiene instalación automática configurada para tu SO.")
    if _install_jobs.get(eid, {}).get("status") == "installing":
        return {"ok": True, "status": "installing"}
    _install_jobs[eid] = {"status": "queued", "log": []}
    asyncio.create_task(_run_engine_install(eid, list(spec["install_cmd"])))
    return {"ok": True, "status": "queued"}


_ENGINE_MIRROR_SOURCES: list[dict[str, Any]] = [
    {"eid": "basalt-ada", "kind": "github_release", "repo": "KurrynDev13/Basalt-Ada", "pattern": r"\.(zip|tar\.gz|tar\.xz|7z\.\d+|exe|AppImage)$"},
    {"eid": "basalt-ampere", "kind": "github_release", "repo": "KurrynDev13/Basalt-Ampere", "pattern": r"\.(zip|tar\.gz|tar\.xz|7z\.\d+|exe|AppImage)$"},
    {"eid": "strata", "kind": "github_release", "repo": "Niko1221/Strata", "pattern": r"\.(zip|tar\.gz|tar\.xz|exe|dmg|AppImage|ps1|sh)$"},
    {"eid": "wizza", "kind": "github_release", "repo": "siriwiz/wizza-engine", "pattern": r"\.(zip|tar\.gz|7z\.\d+|exe)$"},
    {"eid": "qengine", "kind": "github_release", "repo": "bpx03/QEngine", "pattern": r"\.(zip|tar\.gz|tar\.xz|exe|AppImage)$"},
    {"eid": "ocak", "kind": "github_release", "repo": "Mechres/ocak", "pattern": r"\.(zip|tar\.gz|tar\.xz|txt)$"},
    {"eid": "llama-server", "kind": "github_release", "repo": "ggml-org/llama.cpp", "pattern": r"(win-vulkan-x64|win-cuda-12\.4-x64|ubuntu-vulkan-x64|macos-arm64)\.(zip|tar\.gz)$"},
    {"eid": "tempest", "kind": "github_release", "repo": "rimuwu1/tempest", "pattern": r"\.(zip|tar\.gz|tar\.xz|exe)$"},
    {"eid": "ollama", "kind": "github_release", "repo": "ollama/ollama", "pattern": r"(OllamaSetup\.exe|ollama-windows-amd64\.zip|ollama-linux-amd64\.tgz|Ollama-darwin\.zip)$"},
    {"eid": "radiance", "kind": "git_bundle", "url": "https://codeberg.org/StillDeadcode/radiance.git", "filename": "radiance.bundle"},
    {"eid": "comfyui", "kind": "git_bundle", "url": "https://github.com/comfyanonymous/ComfyUI.git", "filename": "ComfyUI.bundle"},
    {"eid": "acestep", "kind": "git_bundle", "url": "https://github.com/ACE-Music/ACE-Step-1.5.git", "filename": "ACE-Step-1.5.bundle"},
    {"eid": "heartmula", "kind": "git_bundle", "url": "https://github.com/HeartMuLa/heartlib.git", "filename": "heartlib.bundle"},
]


def _mirror_manifest_path() -> Path:
    return MIRROR_DIR / "manifest.json"


def _read_mirror_manifest() -> dict[str, Any]:
    mp = _mirror_manifest_path()
    if mp.exists():
        try:
            data = json.loads(mp.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {"mirror_dir": str(MIRROR_DIR), "updated_at": None, "files": []}


def _write_mirror_manifest(files: list[dict[str, Any]]) -> None:
    MIRROR_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "mirror_dir": str(MIRROR_DIR),
        "updated_at": time.time(),
        "files": files,
    }
    _mirror_manifest_path().write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")


async def _download_to_mirror(client: httpx.AsyncClient, url: str, dest: Path, expected_size: int = 0) -> int:
    if dest.exists() and expected_size > 0 and dest.stat().st_size == expected_size:
        return expected_size
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    async with client.stream("GET", url, follow_redirects=True) as resp:
        resp.raise_for_status()
        with open(tmp, "wb") as f:
            async for chunk in resp.aiter_bytes(chunk_size=1024 * 256):
                f.write(chunk)
    tmp.replace(dest)
    return dest.stat().st_size


async def _mirror_github_release(client: httpx.AsyncClient, src: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    eid = src["eid"]
    repo = src["repo"]
    pat = re.compile(src["pattern"], re.IGNORECASE)
    api_url = f"https://api.github.com/repos/{repo}/releases/latest"
    r = await client.get(api_url, headers={"User-Agent": "slickhub", "Accept": "application/vnd.github+json"})
    r.raise_for_status()
    rel = r.json()
    tag = str(rel.get("tag_name") or "")
    assets = [a for a in (rel.get("assets") or []) if pat.search(str(a.get("name") or ""))]
    saved: list[dict[str, Any]] = []
    errs: list[str] = []
    for asset in assets:
        name = str(asset["name"])
        dl_url = str(asset["browser_download_url"])
        exp_sz = int(asset.get("size") or 0)
        dest = MIRROR_DIR / eid / name
        try:
            sz = await _download_to_mirror(client, dl_url, dest, exp_sz)
            saved.append({
                "eid": eid,
                "tag": tag,
                "filename": name,
                "size_bytes": sz,
                "source": dl_url,
                "mirror_url": f"/api/mirror/engines/files/{eid}/{name}",
            })
        except Exception as exc:
            errs.append(f"{eid}/{name}: {exc}")
    return saved, errs


def _mirror_git_bundle_sync(src: dict[str, Any]) -> dict[str, Any]:
    eid = src["eid"]
    url = src["url"]
    fname = src["filename"]
    repo_dir = MIRROR_DIR / eid / "_git_bare"
    bundle_path = MIRROR_DIR / eid / fname
    repo_dir.parent.mkdir(parents=True, exist_ok=True)
    if (repo_dir / "HEAD").exists():
        subprocess.run(["git", "-C", str(repo_dir), "fetch", "--all", "--prune"], check=True, capture_output=True, text=True)
    else:
        subprocess.run(["git", "clone", "--mirror", url, str(repo_dir)], check=True, capture_output=True, text=True)
    subprocess.run(["git", "-C", str(repo_dir), "bundle", "create", str(bundle_path), "--all"], check=True, capture_output=True, text=True)
    return {
        "eid": eid,
        "tag": "git-mirror",
        "filename": fname,
        "size_bytes": bundle_path.stat().st_size,
        "source": url,
        "mirror_url": f"/api/mirror/engines/files/{eid}/{fname}",
    }


async def _run_backup_all_engines() -> None:
    total = len(_ENGINE_MIRROR_SOURCES)
    _backup_all_state.update({
        "running": True,
        "current": None,
        "done": 0,
        "total": total,
        "skipped": 0,
        "errors": [],
        "mirror_dir": str(MIRROR_DIR),
        "message": f"Creando mirror local de {total} motores (Windows + Linux + macOS)...",
    })
    all_files: list[dict[str, Any]] = []
    errors: list[str] = []
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, read=600.0)) as client:
            for idx, src in enumerate(_ENGINE_MIRROR_SOURCES, start=1):
                eid = src["eid"]
                _backup_all_state["current"] = eid
                _backup_all_state["message"] = f"[{idx}/{total}] Descargando mirror de {eid}..."
                try:
                    if src["kind"] == "github_release":
                        saved, errs = await _mirror_github_release(client, src)
                        all_files.extend(saved)
                        errors.extend(errs)
                    elif src["kind"] == "git_bundle":
                        item = await asyncio.to_thread(_mirror_git_bundle_sync, src)
                        all_files.append(item)
                except Exception as exc:
                    errors.append(f"{eid}: {exc}")
                _backup_all_state["done"] = idx
                _backup_all_state["errors"] = list(errors)
                _write_mirror_manifest(all_files)
        total_gb = round(sum(int(f.get("size_bytes") or 0) for f in all_files) / (1024 ** 3), 2)
        _backup_all_state["files_count"] = len(all_files)
        _backup_all_state["total_gb"] = total_gb
        if errors:
            _backup_all_state["message"] = (
                f"Mirror actualizado: {len(all_files)} archivos ({total_gb} GB) en {MIRROR_DIR}. "
                f"Avisos ({len(errors)}): {errors[0]}"
            )
        else:
            _backup_all_state["message"] = (
                f"Mirror completo: {len(all_files)} archivos ({total_gb} GB) listos en /api/mirror/engines."
            )
    finally:
        _backup_all_state["running"] = False
        _backup_all_state["current"] = None


@app.post("/api/engines/install-all")
async def engine_install_all() -> dict[str, Any]:
    if _backup_all_state.get("running"):
        return {"ok": True, "already_running": True, **_backup_all_state}
    asyncio.create_task(_run_backup_all_engines())
    return {"ok": True, "started": True, "total": len(_ENGINE_MIRROR_SOURCES), "mirror_dir": str(MIRROR_DIR)}


@app.get("/api/engines/backup-status")
async def engine_backup_status() -> dict[str, Any]:
    manifest = _read_mirror_manifest()
    files = manifest.get("files") or []
    total_gb = round(sum(int(f.get("size_bytes") or 0) for f in files) / (1024 ** 3), 2)
    return {
        "ok": True,
        "mirror_dir": str(MIRROR_DIR),
        "files_count": len(files),
        "total_gb": total_gb,
        **_backup_all_state,
    }


@app.get("/api/mirror/engines")
async def list_mirrored_engines() -> dict[str, Any]:
    """Serve the local engine mirror catalog (manifest + live disk scan)."""
    manifest = _read_mirror_manifest()
    by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for entry in manifest.get("files") or []:
        eid = str(entry.get("engine_id") or "")
        fname = str(entry.get("filename") or "")
        if eid and fname:
            by_key[(eid, fname)] = dict(entry)

    files: list[dict[str, Any]] = []
    if MIRROR_DIR.is_dir():
        for p in sorted(MIRROR_DIR.rglob("*")):
            if not p.is_file():
                continue
            rel = p.relative_to(MIRROR_DIR)
            parts = rel.parts
            if len(parts) < 2 or parts[0] == "_git_bare" or "_git_bare" in parts:
                continue
            if p.name == "manifest.json":
                continue
            eid = parts[0]
            fname = p.name
            try:
                st = p.stat()
            except OSError:
                continue
            low = fname.lower()
            if low.endswith(".bundle"):
                kind = "git-bundle"
            elif low.endswith((".zip", ".tar.gz", ".tgz", ".tar.xz", ".7z")):
                kind = "archive"
            elif low.endswith((".exe", ".dmg", ".appimage", ".whl")):
                kind = "binary"
            else:
                kind = "file"
            meta = by_key.get((eid, fname), {})
            files.append({
                "engine_id": eid,
                "filename": fname,
                "kind": meta.get("kind") or kind,
                "size_bytes": st.st_size,
                "mtime": st.st_mtime,
                "path": str(p.resolve()),
                "mirror_url": meta.get("mirror_url") or f"/api/mirror/engines/files/{eid}/{fname}",
            })
    files.sort(key=lambda x: (float(x.get("mtime") or 0), x["filename"]), reverse=True)
    total_gb = round(sum(int(f.get("size_bytes") or 0) for f in files) / (1024 ** 3), 2)
    return {
        "ok": True,
        "mirror_dir": str(MIRROR_DIR),
        "updated_at": manifest.get("updated_at"),
        "files_count": len(files),
        "total_gb": total_gb,
        "files": files,
    }


class MirrorOpenRequest(BaseModel):
    engine_id: str | None = None
    filename: str | None = None


@app.post("/api/mirror/engines/open")
async def open_mirrored_engine_path(payload: MirrorOpenRequest, req: Request) -> dict[str, Any]:
    """Open the mirror folder or reveal a specific downloaded file in Explorer/Finder."""
    if not _is_local_request(req):
        raise HTTPException(status_code=403, detail="Solo disponible desde el equipo local (127.0.0.1).")
    MIRROR_DIR.mkdir(parents=True, exist_ok=True)
    mirror_root = MIRROR_DIR.resolve()
    target = mirror_root
    if payload.engine_id and payload.filename:
        cand = (mirror_root / payload.engine_id / payload.filename).resolve()
        if mirror_root not in cand.parents or not cand.exists():
            raise HTTPException(status_code=404, detail="Archivo no encontrado en el mirror local.")
        target = cand
    elif payload.engine_id:
        cand = (mirror_root / payload.engine_id).resolve()
        if mirror_root not in cand.parents or not cand.exists():
            raise HTTPException(status_code=404, detail="Carpeta no encontrada en el mirror local.")
        target = cand
    try:
        if os.name == "nt":
            if target.is_file():
                subprocess.Popen(["explorer", "/select,", str(target)])
            else:
                subprocess.Popen(["explorer", str(target)])
        elif platform.system() == "Darwin":
            cmd = ["open", "-R", str(target)] if target.is_file() else ["open", str(target)]
            subprocess.Popen(cmd)
        else:
            subprocess.Popen(["xdg-open", str(target.parent if target.is_file() else target)])
        return {"ok": True, "path": str(target)}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.delete("/api/mirror/engines/files/{eid}/{filename}")
async def delete_mirrored_engine_file(eid: str, filename: str, req: Request) -> dict[str, Any]:
    """Delete a file from the local engine mirror and update manifest.json."""
    if not _is_local_request(req):
        raise HTTPException(status_code=403, detail="Solo disponible desde el equipo local (127.0.0.1).")
    base = (MIRROR_DIR / eid).resolve()
    mirror_root = MIRROR_DIR.resolve()
    if mirror_root not in base.parents:
        raise HTTPException(status_code=400, detail="Identificador de motor inválido.")
    target = (base / filename).resolve()
    if base not in target.parents or not target.is_file():
        raise HTTPException(status_code=404, detail="Archivo no encontrado en el mirror local.")
    try:
        target.unlink()
        if base.is_dir() and not any(base.iterdir()):
            base.rmdir()
        manifest = _read_mirror_manifest()
        kept = [
            f for f in (manifest.get("files") or [])
            if not (str(f.get("engine_id") or "") == eid and str(f.get("filename") or "") == filename)
        ]
        _write_mirror_manifest(kept)
        return {"ok": True, "deleted": f"{eid}/{filename}"}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/mirror/engines/files/{eid}/{filename}")
async def download_mirrored_engine_file(eid: str, filename: str) -> FileResponse:
    """Serve a mirrored engine archive/bundle over HTTP to other SlickHub instances."""
    base = (MIRROR_DIR / eid).resolve()
    target = (base / filename).resolve()
    if base not in target.parents or not target.is_file():
        raise HTTPException(status_code=404, detail="Archivo no encontrado en el mirror local.")
    return FileResponse(path=str(target), filename=target.name)


def _spawn_detached(cmd: list[str], *, console: bool = False, **kwargs: Any) -> subprocess.Popen[Any]:
    """Spawn an engine process detached from the Hub so restarting the Hub won't kill it."""
    if os.name == "nt":
        base_flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        base_flags |= getattr(subprocess, "CREATE_NEW_CONSOLE", 0) if console else getattr(subprocess, "CREATE_NO_WINDOW", 0)
        breakaway = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
        try:
            return subprocess.Popen(cmd, creationflags=base_flags | breakaway, **kwargs)
        except OSError:
            return subprocess.Popen(cmd, creationflags=base_flags, **kwargs)
    return subprocess.Popen(cmd, start_new_session=True, stdin=subprocess.DEVNULL, **kwargs)


@app.post("/api/engines/{eid}/start")
async def engine_start(eid: str) -> dict[str, Any]:
    if eid not in ENGINE_SPECS:
        raise HTTPException(status_code=404, detail="Motor desconocido.")
    if _engine_running_procs(eid):
        return {"ok": True, "already_running": True}

    try:
        if eid == "basalt-ada":
            if not BASALT_EXE.exists():
                raise HTTPException(status_code=404, detail="basalt.exe no encontrado.")
            for cp in BASALT_CONFIG_FILES:
                _sanitize_basalt_config_file(cp)
            cfg_file = BASALT_ROOT / "basalt_config_lan.json"
            proc = _spawn_detached(
                [str(BASALT_EXE), "serve", "--config", str(cfg_file)],
                console=True,
                cwd=str(BASALT_ROOT),
            )
            _managed_procs[eid] = proc
        elif eid == "basalt-ampere":
            if not BASALT_AMPERE_EXE.exists():
                raise HTTPException(status_code=404, detail=f"basalt.exe no encontrado en {BASALT_AMPERE_ROOT}.")
            cfg_candidates = [
                BASALT_AMPERE_ROOT / "basalt_config_lan.json",
                BASALT_AMPERE_ROOT / "basalt_config.json",
            ]
            cfg_file = next((p for p in cfg_candidates if p.exists()), None)
            cmd = [str(BASALT_AMPERE_EXE), "serve"]
            if cfg_file is not None:
                _sanitize_basalt_config_file(cfg_file)
                cmd += ["--config", str(cfg_file)]
            else:
                cmd += ["--port", "8083"]
            proc = _spawn_detached(
                cmd,
                console=True,
                cwd=str(BASALT_AMPERE_ROOT),
            )
            _managed_procs[eid] = proc
        elif eid == "strata":
            exe = next((p for p in STRATA_EXES if p.exists()), None)
            if not exe and STRATA_DIR.exists():
                exe = next((p for pat in ("strata.exe", "Strata.exe") for p in STRATA_DIR.rglob(pat) if p.is_file()), None)
            if not exe:
                raise HTTPException(status_code=404, detail=f"Strata no encontrado en {STRATA_DIR}. Pulsa Instalar en Motores.")
            proc = _spawn_detached(
                [str(exe)],
                console=True,
                cwd=str(exe.parent),
            )
            _managed_procs[eid] = proc
        elif eid == "wizza":
            wizza_py = WIZZA_DIR / "python" / "python.exe"
            wizza_srv = WIZZA_DIR / "server" / "wizza_server.py"
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            if wizza_py.exists() and wizza_srv.exists():
                cfg = load_config()
                model_arg = str(cfg.get("wizza_model") or "").strip()
                cmd = [str(wizza_py), str(wizza_srv), "--host", "0.0.0.0", "--port", "8090"]
                chosen_model: Path | None = None
                if model_arg:
                    cand = _resolve_gguf_entrypoint(Path(model_arg))
                    if _is_loadable_gguf(cand):
                        chosen_model = cand
                if chosen_model is not None:
                    cmd += ["--model", str(chosen_model)]
                else:
                    # Auto-pick a complete main .gguf or shard 00001 from download_dir (preferring Qwen4 / Muse-Glimmer)
                    dl_dir = Path(cfg.get("download_dir") or (ENGINES_DIR / "models"))
                    ggufs = [
                        p for p in (dl_dir.rglob("*.gguf") if dl_dir.exists() else [])
                        if _is_loadable_gguf(p)
                    ]
                    ggufs.sort(key=lambda p: (0 if "qwen4" in p.name.lower() else (1 if "muse" in p.name.lower() else 2), -p.stat().st_size))
                    if ggufs:
                        cmd += ["--model", str(ggufs[0])]
                    else:
                        default_cfg = WIZZA_DIR / "config" / "wizza-muse-glimmer-30b.json"
                        if default_cfg.exists():
                            cmd += ["--config", str(default_cfg)]
                env = dict(os.environ)
                env["PYTHONUTF8"] = "1"
                env["PYTHONIOENCODING"] = "utf-8"
                env["PYTHONUNBUFFERED"] = "1"
                env["PATH"] = f"{WIZZA_DIR / 'bin'};{env.get('PATH', '')}"
                log_f = open(WIZZA_DIR / "wizza_hub.log", "w", encoding="utf-8", errors="replace")
                proc = _spawn_detached(
                    cmd,
                    console=False,
                    cwd=str(WIZZA_DIR),
                    env=env,
                    stdout=log_f,
                    stderr=subprocess.STDOUT,
                )
            elif WIZZA_CMD.exists():
                proc = subprocess.Popen(
                    ["cmd", "/k", str(WIZZA_CMD)],
                    cwd=str(WIZZA_DIR),
                    creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
                )
            elif WIZZA_DESKTOP_EXE.exists():
                proc = subprocess.Popen([str(WIZZA_DESKTOP_EXE)], cwd=str(WIZZA_DIR))
            else:
                raise HTTPException(status_code=404, detail=f"WIZZA.cmd ni Wizza Desktop.exe encontrados en {WIZZA_DIR}.")
            _managed_procs[eid] = proc
        elif eid == "qengine":
            exe = next((p for p in QENGINE_EXES if p.exists()), None)
            if not exe and QENGINE_DIR.exists():
                found = next(
                    (
                        p for pat in ("qengine-serve.exe", "qengine.exe", "QEngine.exe")
                        for p in QENGINE_DIR.rglob(pat)
                        if p.is_file()
                    ),
                    None,
                )
                exe = found
            if not exe:
                raise HTTPException(
                    status_code=404,
                    detail=f"Binario de QEngine no encontrado en {QENGINE_DIR}. Pulsa Instalar en Motores.",
                )
            proc = subprocess.Popen(
                [str(exe)],
                cwd=str(exe.parent),
                creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
            )
            _managed_procs[eid] = proc
        elif eid == "ocak":
            exe = _find_engine_path("ocak")
            if not exe:
                raise HTTPException(
                    status_code=404,
                    detail=f"Binario de Ocak (ocakd) no encontrado en {OCAK_DIR}. Pulsa Instalar en Motores.",
                )
            cfg = load_config()
            dl_dir = Path(cfg.get("download_dir") or (ENGINES_DIR / "models"))
            dl_dir.mkdir(parents=True, exist_ok=True)
            exe_p = Path(exe)
            OCAK_DIR.mkdir(parents=True, exist_ok=True)
            log_f = open(OCAK_DIR / "ocak_hub.log", "w", encoding="utf-8", errors="replace")
            proc = _spawn_detached(
                [str(exe_p), "--models-dir", str(dl_dir), "--port", "8091"],
                console=False,
                cwd=str(exe_p.parent),
                stdout=log_f,
                stderr=subprocess.STDOUT,
            )
            _managed_procs[eid] = proc
        elif eid == "llama-server":
            exe = _find_engine_path("llama-server")
            if not exe:
                raise HTTPException(
                    status_code=404,
                    detail=f"Binario de llama-server no encontrado en {LLAMA_DIR}. Pulsa Instalar en Motores.",
                )
            cfg = load_config()
            model_arg = str(cfg.get("llama_model") or "").strip()
            chosen_model: Path | None = None
            if model_arg:
                cand = _resolve_gguf_entrypoint(Path(model_arg))
                if _is_loadable_gguf(cand):
                    chosen_model = cand
            if chosen_model is None:
                dl_dir = Path(cfg.get("download_dir") or (ENGINES_DIR / "models"))
                ggufs = [
                    p for p in (dl_dir.rglob("*.gguf") if dl_dir.exists() else [])
                    if _is_loadable_gguf(p)
                ]
                ggufs.sort(key=lambda p: -p.stat().st_size)
                if ggufs:
                    chosen_model = ggufs[0]
            if chosen_model is None:
                raise HTTPException(
                    status_code=400,
                    detail="No se encontró ningún modelo .gguf en download_dir. Descarga un GGUF primero o cárgalo desde Modelos.",
                )
            exe_p = Path(exe)
            LLAMA_DIR.mkdir(parents=True, exist_ok=True)
            log_f = open(LLAMA_DIR / "llama_hub.log", "w", encoding="utf-8", errors="replace")
            proc = _spawn_detached(
                [
                    str(exe_p),
                    "-m", str(chosen_model),
                    "--host", "0.0.0.0",
                    "--port", "8081",
                    "-ngl", "999",
                    "-fa", "on",
                    "-ctk", "q4_0",
                    "-ctv", "q4_0",
                    "-c", "16384",
                ],
                console=False,
                cwd=str(exe_p.parent),
                stdout=log_f,
                stderr=subprocess.STDOUT,
            )
            _managed_procs[eid] = proc
        elif eid == "tempest":
            exe = _find_engine_path("tempest")
            if not exe:
                raise HTTPException(
                    status_code=404,
                    detail=f"Binario de Tempest no encontrado en {TEMPEST_DIR}. Pulsa Instalar en Motores.",
                )
            exe_p = Path(exe)
            env = dict(os.environ)
            env["TEMPEST_PORT"] = "8092"
            TEMPEST_DIR.mkdir(parents=True, exist_ok=True)
            log_f = open(TEMPEST_DIR / "tempest_hub.log", "w", encoding="utf-8", errors="replace")
            proc = _spawn_detached(
                [str(exe_p)],
                console=False,
                cwd=str(exe_p.parent),
                env=env,
                stdout=log_f,
                stderr=subprocess.STDOUT,
            )
            _managed_procs[eid] = proc
        elif eid == "radiance":
            if not sys.platform.startswith("linux"):
                raise HTTPException(status_code=400, detail="Radiance solo tiene soporte nativo en Linux (ROCm/HIP).")
            exe = _find_engine_path("radiance")
            if not exe:
                raise HTTPException(status_code=404, detail="Binario de Radiance no encontrado en el sistema.")
            exe_p = Path(exe)
            RADIANCE_DIR.mkdir(parents=True, exist_ok=True)
            log_f = open(RADIANCE_DIR / "radiance_hub.log", "w", encoding="utf-8", errors="replace")
            proc = _spawn_detached(
                [str(exe_p), "--port", "8093"],
                console=False,
                cwd=str(exe_p.parent),
                stdout=log_f,
                stderr=subprocess.STDOUT,
            )
            _managed_procs[eid] = proc
        elif eid == "unsloth":
            if not UNSLOTH_EXE.exists():
                raise HTTPException(status_code=404, detail="unsloth-studio.exe no encontrado.")
            proc = subprocess.Popen([str(UNSLOTH_EXE)], cwd=str(UNSLOTH_EXE.parent))
            _managed_procs[eid] = proc
        elif eid == "ollama":
            exe = _find_engine_path("ollama")
            if not exe:
                raise HTTPException(status_code=404, detail="Ollama no está instalado.")
            env = dict(os.environ)
            env["OLLAMA_HOST"] = "0.0.0.0:11434"
            proc = subprocess.Popen(
                [exe, "serve"],
                env=env,
                creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
            )
            _managed_procs[eid] = proc
        elif eid == "acestep":
            ace_dir = TP_ROOT / "ACE-Step-1.5"
            ace_bat = ace_dir / "start_gradio_ui.bat"
            if not ace_bat.exists():
                raise HTTPException(status_code=404, detail="start_gradio_ui.bat no encontrado en ACE-Step-1.5.")
            proc = subprocess.Popen(
                ["cmd", "/c", str(ace_bat)],
                cwd=str(ace_dir),
                creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
            )
            _managed_procs[eid] = proc
        elif eid == "heartmula":
            hm_dir = TP_ROOT / "heartmula-lab"
            hm_cmd = hm_dir / "Start VocalAiD.cmd"
            hm_ps1 = hm_dir / "start-studio.ps1"
            if hm_cmd.exists():
                proc = subprocess.Popen(
                    ["cmd", "/c", str(hm_cmd)],
                    cwd=str(hm_dir),
                    creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
                )
            elif hm_ps1.exists():
                proc = subprocess.Popen(
                    ["powershell", "-ExecutionPolicy", "Bypass", "-File", str(hm_ps1)],
                    cwd=str(hm_dir),
                    creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
                )
            else:
                raise HTTPException(status_code=404, detail="No se encontró lanzador en heartmula-lab.")
            _managed_procs[eid] = proc
        elif eid == "omlx":
            exe = _find_engine_path("omlx")
            if not exe:
                raise HTTPException(status_code=404, detail="oMLX no está instalado (brew tap jundot/omlx https://github.com/jundot/omlx && brew install omlx).")
            env = dict(os.environ)
            env["OMLX_PORT"] = "8000"
            log_f = open(DB_DIR / "omlx.log", "w", encoding="utf-8", errors="replace")
            if exe.endswith(".app"):
                proc = subprocess.Popen(["open", exe], stdout=log_f, stderr=subprocess.STDOUT)
            else:
                proc = subprocess.Popen([exe, "serve"], env=env, stdout=log_f, stderr=subprocess.STDOUT, start_new_session=True)
            _managed_procs[eid] = proc
        elif eid == "splash":
            exe = _find_engine_path("splash")
            if not exe:
                raise HTTPException(status_code=404, detail="Splash no está instalado (brew install incoai/tap/splash).")
            cfg = load_config()
            model_arg = str(cfg.get("splash_model") or "").strip()
            cmd = [exe, "serve", "--port", "8005"]
            if model_arg:
                cmd += ["--model", model_arg]
            log_f = open(DB_DIR / "splash.log", "w", encoding="utf-8", errors="replace")
            proc = subprocess.Popen(cmd, stdout=log_f, stderr=subprocess.STDOUT, start_new_session=True)
            _managed_procs[eid] = proc
        elif eid == "mtplx":
            exe = _find_engine_path("mtplx")
            if not exe:
                raise HTTPException(status_code=404, detail="MTPLX no está instalado (uv pip install -U mtplx).")
            cfg = load_config()
            model_arg = str(cfg.get("mtplx_model") or "").strip()
            if model_arg and Path(model_arg).is_dir() and not _is_complete_safetensors_dir(Path(model_arg)):
                raise HTTPException(
                    status_code=400,
                    detail=f"El modelo configurado para MTPLX está incompleto (falta config.json o shards): {model_arg}",
                )
            if not model_arg:
                dl_dir = Path(cfg.get("download_dir") or (ENGINES_DIR / "models"))
                cands = []
                if dl_dir.exists():
                    for sub in dl_dir.iterdir():
                        if not _is_complete_safetensors_dir(sub):
                            continue
                        is_native_mtplx = "mtplx" in sub.name.lower() or "youssofal" in sub.name.lower()
                        has_mtp = is_native_mtplx or (sub / "mtp.safetensors").is_file()
                        sz = sum(p.stat().st_size for p in sub.iterdir() if p.is_file())
                        # Prefer native MTPLX folders, then mtp.safetensors, then smallest size (fits 16 GB better)
                        cands.append((0 if is_native_mtplx else 1, 0 if has_mtp else 1, sz, str(sub)))
                if cands:
                    cands.sort()
                    model_arg = cands[0][3]
            use_mtp = (
                bool(cfg.get("mtplx_mtp"))
                or ("mtplx" in model_arg.lower() or "youssofal" in model_arg.lower())
                or (bool(model_arg) and (Path(model_arg) / "mtp.safetensors").is_file())
            )
            mtp_flag = ["--generation-mode", "auto"] if use_mtp else ["--no-mtp"]
            cmd = (
                [exe, "serve", "--model", model_arg, "--host", "127.0.0.1", "--port", "8006", *mtp_flag, "--yes"]
                if model_arg
                else [exe, "quickstart", "--port", "8006"]
            )
            log_path = DB_DIR / "mtplx.log"
            log_f = open(log_path, "w", encoding="utf-8", errors="replace")
            proc = subprocess.Popen(cmd, stdout=log_f, stderr=subprocess.STDOUT, start_new_session=True)
            _managed_procs[eid] = proc
            await asyncio.sleep(0.8)
            rc = proc.poll()
            if rc is not None and rc != 0:
                log_f.close()
                tail = " | ".join(l.strip() for l in log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-5:] if l.strip())
                raise HTTPException(status_code=500, detail=f"MTPLX salió al arrancar (exit {rc}): {tail or 'revisa db/mtplx.log'}")
        elif eid in ("mlx-lm", "mlx-vlm"):
            mod = "mlx_lm.server" if eid == "mlx-lm" else "mlx_vlm.server"
            port = "8082" if eid == "mlx-lm" else "8084"
            cfg = load_config()
            model_arg = str(cfg.get("mlx_lm_model" if eid == "mlx-lm" else "mlx_vlm_model") or "").strip()
            if model_arg and Path(model_arg).is_dir() and not _is_complete_safetensors_dir(Path(model_arg)):
                raise HTTPException(
                    status_code=400,
                    detail=f"El modelo configurado para {eid} está incompleto (falta config.json o shards): {model_arg}",
                )
            exe = _find_engine_path(eid)
            if exe and Path(exe).is_file() and not exe.endswith(".py"):
                cmd = [exe, "--host", "127.0.0.1", "--port", port]
            else:
                cmd = [sys.executable, "-m", mod, "--host", "127.0.0.1", "--port", port]
            if model_arg:
                cmd += ["--model", model_arg]
            log_f = open(DB_DIR / f"{eid}.log", "w", encoding="utf-8", errors="replace")
            proc = subprocess.Popen(cmd, stdout=log_f, stderr=subprocess.STDOUT, start_new_session=True)
            _managed_procs[eid] = proc
        elif eid == "hermes":
            exe = _find_engine_path("hermes")
            if not exe:
                raise HTTPException(status_code=404, detail="Hermes Agent no está instalado.")
            proc = subprocess.Popen(
                [exe, "gateway", "run"],
                creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
            )
            _managed_procs[eid] = proc
        else:
            raise HTTPException(status_code=400, detail=f"Arranque directo aún no configurado para {eid}.")
        _log_gpu("info", "engine_start", f"Motor {eid} arrancado")
        return {"ok": True, "started": eid}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/engines/{eid}/stop")
async def engine_stop(eid: str) -> dict[str, Any]:
    procs = _engine_running_procs(eid)
    killed = 0
    for info in procs:
        try:
            psutil.Process(info["pid"]).terminate()
            killed += 1
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    _log_gpu("info", "engine_stop", f"Motor {eid}: {killed} proceso(s) detenido(s)")
    asyncio.create_task(asyncio.to_thread(_refresh_engines_snapshot_sync))
    return {"ok": True, "stopped": killed}


@app.post("/api/engines/{eid}/restart")
async def engine_restart(eid: str) -> dict[str, Any]:
    if eid not in ENGINE_SPECS:
        raise HTTPException(status_code=404, detail="Motor desconocido.")
    if eid == "hermes":
        exe = _find_engine_path("hermes")
        if not exe:
            raise HTTPException(status_code=404, detail="Hermes Agent no está instalado.")
        res = await asyncio.to_thread(
            subprocess.run,
            [exe, "-p", "default", "gateway", "restart"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        asyncio.create_task(asyncio.to_thread(_refresh_engines_snapshot_sync))
        return {"ok": res.returncode == 0, "restarted": eid, "output": (res.stdout or res.stderr or "")[:400]}
    await engine_stop(eid)
    await asyncio.sleep(1.0)
    res = await engine_start(eid)
    asyncio.create_task(asyncio.to_thread(_refresh_engines_snapshot_sync))
    return {"ok": True, "restarted": eid, "start": res}


class ModelLoadRequest(BaseModel):
    formula: str
    model: str = ""
    model_path: str = ""


def _suggest_basalt_alias(model_path: str) -> str:
    stem = Path(model_path).stem.lower()
    # Extract a short quant/variant suffix so multiple builds of the same family stay distinguishable
    quant = ""
    if "nvfp4" in stem:
        quant = "nvfp4"
    elif "mxfp4" in stem:
        quant = "mxfp4"
    elif "mxfp8" in stem:
        quant = "mxfp8"
    elif "stq" in stem:
        m = re.search(r"(\d+\.\d+)\s*bpw", stem)
        if m:
            bpw = f"{float(m.group(1)):.2f}"
            quant = f"stq-{bpw}"
        else:
            quant = "stq"
    else:
        m = re.search(r"(iq[1-4]_[a-z0-9]+|q[2-8]_k_[a-z0-9]+|q[2-8]_0)", stem)
        if m:
            quant = m.group(1).replace("_", "")
    unc = "-unc" if "uncensored" in stem else ""
    if "qwen4" in stem:
        return f"qwen4{unc}{f'-{quant}' if quant else ''}"
    if "muse" in stem and "glimmer" in stem:
        return f"muse{unc}{f'-{quant}' if quant else ''}"
    if "mistral" in stem:
        return f"mistral{unc}{f'-{quant}' if quant else ''}"
    cleaned = "".join(ch if (ch.isalnum() or ch == "-") else "-" for ch in stem)
    while "--" in cleaned:
        cleaned = cleaned.replace("--", "-")
    return cleaned.strip("-")[:28] or "local"


def _basalt_supports_qwen4_flags(model_path: str) -> bool:
    """Only Qwen4 models in Basalt-Ada currently support --ple-io / --drafter / --vision."""
    return "qwen4" in str(model_path or "").lower()


def _sanitize_basalt_entry(entry: dict[str, Any]) -> dict[str, Any]:
    item = dict(entry)
    mpath = str(item.get("model", ""))
    if not _basalt_supports_qwen4_flags(mpath):
        item.pop("ple-io", None)
        item.pop("drafter", None)
        item.pop("vision", None)
    return item


def _sanitize_basalt_config_file(cfg_path: Path) -> bool:
    if not cfg_path.exists():
        return False
    try:
        doc = json.loads(cfg_path.read_text(encoding="utf-8"))
    except Exception:
        return False
    models = doc.get("models")
    if not isinstance(models, list):
        return False
    changed = False
    new_models: list[dict[str, Any]] = []
    for m in models:
        if not isinstance(m, dict):
            continue
        cleaned = _sanitize_basalt_entry(m)
        if cleaned != m:
            changed = True
        new_models.append(cleaned)
    if changed:
        doc["models"] = new_models
        cfg_path.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return changed


def _build_basalt_models_list(
    primary_entry: dict[str, Any],
    existing_models: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    primary_entry = _sanitize_basalt_entry(primary_entry)
    primary_path = str(primary_entry.get("model", "")).strip()
    primary_key = primary_path.lower()
    result: list[dict[str, Any]] = [primary_entry]
    seen_paths: set[str] = {primary_key} if primary_key else set()
    seen_aliases: set[str] = {str(primary_entry.get("alias", "")).strip().lower()}

    def _add_entry(entry: dict[str, Any]) -> None:
        mpath = str(entry.get("model", "")).strip()
        if not mpath or mpath.lower() in seen_paths:
            return
        alias = str(entry.get("alias", "")).strip() or _suggest_basalt_alias(mpath)
        base_alias = alias
        n = 2
        while alias.lower() in seen_aliases:
            alias = f"{base_alias}-{n}"
            n += 1
        item = _sanitize_basalt_entry(entry)
        item["alias"] = alias
        result.append(item)
        seen_paths.add(mpath.lower())
        seen_aliases.add(alias.lower())

    for m in (existing_models or []):
        if isinstance(m, dict):
            _add_entry(m)

    try:
        scanned = scan_local_models(load_config())
        for m in scanned.get("models", []):
            if str(m.get("ext", "")).lower() == ".basalt":
                mpath = str(m["path"])
                if mpath.lower() in seen_paths:
                    continue
                template: dict[str, Any] = {
                    "model": mpath,
                    "alias": _suggest_basalt_alias(mpath),
                    "gpu": primary_entry.get("gpu", 0),
                    "kv": primary_entry.get("kv", "int8"),
                    "max-context": primary_entry.get("max-context", 131072),
                }
                if _basalt_supports_qwen4_flags(mpath):
                    template["ple-io"] = primary_entry.get("ple-io", "ram")
                    if "drafter" in primary_entry:
                        template["drafter"] = primary_entry["drafter"]
                    if "vision" in primary_entry:
                        template["vision"] = primary_entry["vision"]
                _add_entry(template)
    except Exception:
        pass

    return result


@app.post("/api/models/load")
async def load_model_action(req: ModelLoadRequest) -> dict[str, Any]:
    formula = req.formula.lower()
    if formula in ("basalt-ada", "basalt"):
        # If a specific .basalt path was passed, set it as primary while keeping all other .basalt models registered
        chosen_alias = req.model.strip()
        if req.model_path and req.model_path.lower().endswith(".basalt"):
            local_p, lan_p = BASALT_CONFIG_FILES
            suggested = _suggest_basalt_alias(req.model_path)
            if not chosen_alias or (chosen_alias.lower() == "qwen4" and not _basalt_supports_qwen4_flags(req.model_path)):
                chosen_alias = suggested
            for cp in (local_p, lan_p):
                if cp.exists():
                    doc = json.loads(cp.read_text(encoding="utf-8"))
                    existing = doc.get("models") or []
                    base = dict(existing[0]) if existing and isinstance(existing[0], dict) else {"gpu": 0, "kv": "int8", "max-context": 131072}
                    base["model"] = req.model_path
                    base["alias"] = chosen_alias
                    doc["models"] = _build_basalt_models_list(base, existing)
                    cp.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

        # Ensure Basalt-Ada is running; if already running, wake & warm up
        if not _engine_running_procs("basalt-ada"):
            await engine_start("basalt-ada")
            return {"ok": True, "message": "Iniciando Basalt-Ada en :8080 (modo lazy/arranque)..."}

        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                await client.post("http://127.0.0.1:8080/wake", json={})
                r = await client.post(
                    "http://127.0.0.1:8080/v1/chat/completions",
                    json={
                        "model": chosen_alias or "local",
                        "messages": [{"role": "user", "content": "ok"}],
                        "max_tokens": 1,
                    },
                )
            return {"ok": r.status_code == 200, "status_code": r.status_code, "message": "Petición de carga enviada a Basalt-Ada."}
        except Exception as exc:
            return {"ok": False, "message": f"No se pudo cargar en Basalt-Ada: {exc}"}

    if formula == "basalt-ampere":
        if not _engine_running_procs("basalt-ampere"):
            await engine_start("basalt-ampere")
            return {"ok": True, "message": "Iniciando Basalt-Ampere en :8083..."}
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                await client.post("http://127.0.0.1:8083/wake", json={})
                r = await client.post(
                    "http://127.0.0.1:8083/v1/chat/completions",
                    json={
                        "model": req.model.strip() or "local",
                        "messages": [{"role": "user", "content": "ok"}],
                        "max_tokens": 1,
                    },
                )
            return {"ok": r.status_code == 200, "status_code": r.status_code, "message": "Petición de carga enviada a Basalt-Ampere."}
        except Exception as exc:
            return {"ok": False, "message": f"No se pudo cargar en Basalt-Ampere: {exc}"}

    if formula in ("wizza", "wizza-engine"):
        target: Path | None = None
        if req.model_path and req.model_path.strip():
            raw_p = Path(req.model_path.strip())
            if raw_p.suffix.lower() != ".gguf":
                raise HTTPException(status_code=400, detail="Wizza Engine solo admite archivos .gguf.")
            target = _resolve_gguf_entrypoint(raw_p)
            if not target.is_file():
                raise HTTPException(status_code=404, detail=f"No se encuentra el archivo: {target}")
            if _is_auxiliary_gguf(target):
                raise HTTPException(status_code=400, detail=f"{target.name} es un archivo auxiliar (mmproj/dflash/mtp), no un modelo principal.")
            missing = _gguf_missing_shards(target)
            if missing:
                raise HTTPException(status_code=400, detail=f"Faltan partes del modelo: {', '.join(missing)}")
            cfg = load_config()
            cfg["wizza_model"] = str(target)
            save_config(cfg)

        was_running = bool(_engine_running_procs("wizza"))
        if was_running and target is not None:
            await engine_stop("wizza")
            for _ in range(25):
                if not _engine_running_procs("wizza"):
                    break
                await asyncio.sleep(0.2)
            await engine_start("wizza")
            return {"ok": True, "message": f"Reiniciando Wizza Engine (:8090) con {target.name}..."}
        if not was_running:
            await engine_start("wizza")
            label = target.name if target else "tu GGUF"
            return {"ok": True, "message": f"Iniciando Wizza Engine (:8090) con {label}..."}
        return {"ok": True, "message": "Wizza Engine ya está activo en :8090; selecciona el modelo GGUF en su interfaz Studio."}

    if formula in ("ocak", "ocakd"):
        if not _engine_running_procs("ocak"):
            await engine_start("ocak")
            return {"ok": True, "message": "Iniciando Ocak (:8091) con Vulkan..."}
        return {"ok": True, "message": "Ocak ya está activo en :8091."}

    if formula in ("llama-server", "llama.cpp", "llama"):
        target: Path | None = None
        if req.model_path and req.model_path.strip():
            raw_p = Path(req.model_path.strip())
            if raw_p.suffix.lower() != ".gguf":
                raise HTTPException(status_code=400, detail="llama-server solo admite archivos .gguf.")
            target = _resolve_gguf_entrypoint(raw_p)
            if not target.is_file():
                raise HTTPException(status_code=404, detail=f"No se encuentra el archivo: {target}")
            if _is_auxiliary_gguf(target):
                raise HTTPException(status_code=400, detail=f"{target.name} es un archivo auxiliar (mmproj/dflash/mtp), no un modelo principal.")
            missing = _gguf_missing_shards(target)
            if missing:
                raise HTTPException(status_code=400, detail=f"Faltan partes del modelo: {', '.join(missing)}")
            cfg = load_config()
            cfg["llama_model"] = str(target)
            save_config(cfg)

        was_running = bool(_engine_running_procs("llama-server"))
        if was_running and target is not None:
            await engine_stop("llama-server")
            for _ in range(25):
                if not _engine_running_procs("llama-server"):
                    break
                await asyncio.sleep(0.2)
            await engine_start("llama-server")
            return {"ok": True, "message": f"Reiniciando llama-server Vulkan (:8081) con {target.name}..."}
        if not was_running:
            await engine_start("llama-server")
            label = target.name if target else "tu GGUF"
            return {"ok": True, "message": f"Iniciando llama-server Vulkan (:8081) con {label}..."}
        return {"ok": True, "message": "llama-server ya está activo en :8081."}

    if formula in ("tempest", "tempest-hip"):
        if not _engine_running_procs("tempest"):
            await engine_start("tempest")
            return {"ok": True, "message": "Iniciando Tempest (:8092) con AMD HIP/ROCm..."}
        return {"ok": True, "message": "Tempest ya está activo en :8092."}

    if formula in ("unsloth", "gguf", "unsloth / gguf"):
        if not _find_engine_path("unsloth"):
            raise HTTPException(status_code=404, detail="Falta el motor requerido: Unsloth Desktop no está instalado. En Mac puedes usar llama-server, Ollama o LM Studio para modelos .gguf.")
        if not _engine_running_procs("unsloth"):
            await engine_start("unsloth")
            return {"ok": True, "message": "Abriendo Unsloth Desktop (:8888) para cargar tu GGUF..."}
        return {"ok": True, "message": "Unsloth Desktop ya está abierto en :8888; selecciona el archivo GGUF ahí."}

    if formula == "ollama":
        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                r = await client.post(
                    "http://127.0.0.1:11434/api/generate",
                    json={"model": req.model, "keep_alive": "15m"},
                )
            return {"ok": r.status_code == 200, "status_code": r.status_code, "message": f"Modelo {req.model} cargado en Ollama."}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc))

    raise HTTPException(status_code=400, detail=f"Carga remota no implementada para {formula}.")


class DeleteModelRequest(BaseModel):
    path: str


@app.post("/api/models/delete")
async def delete_local_model(req: DeleteModelRequest) -> dict[str, Any]:
    """Delete a model file inside configured download_dir or scan_paths."""
    raw = (req.path or "").strip()
    if not raw:
        raise HTTPException(status_code=400, detail="Ruta vacía.")
    target = Path(raw).resolve()
    if not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail=f"Archivo no encontrado: {target.name}")

    cfg = load_config()
    allowed_roots: list[Path] = []
    dl_dir = str(cfg.get("download_dir") or "").strip()
    if dl_dir:
        allowed_roots.append(Path(dl_dir).resolve())
    for p in cfg.get("scan_paths") or []:
        if str(p).strip():
            allowed_roots.append(Path(p).resolve())

    def _is_inside(child: Path, root: Path) -> bool:
        try:
            child.relative_to(root)
            return True

        except ValueError:
            return False

    if not any(_is_inside(target, r) for r in allowed_roots):
        raise HTTPException(status_code=403, detail="Ruta fuera de las carpetas de modelos configuradas.")

    allowed_exts = {e.lower() for e in (cfg.get("model_extensions") or [])} | {
        ".gguf", ".basalt", ".safetensors", ".bin", ".pt", ".pth", ".onnx", ".npz",
    }
    if target.suffix.lower() not in allowed_exts:
        raise HTTPException(status_code=400, detail=f"Extensión no permitida: {target.suffix}")

    size = target.stat().st_size
    parent = target.parent
    try:
        target.unlink()
        # Clean up empty immediate subfolder (e.g. org__repo) without touching the root itself
        if parent not in allowed_roots and any(_is_inside(parent, r) for r in allowed_roots):
            try:
                if not any(parent.iterdir()):
                    parent.rmdir()
            except OSError:
                pass
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"No se pudo eliminar: {exc}")

    _log_gpu("info", "model_delete", f"Modelo eliminado: {target.name} ({_human_bytes(size)})")
    return {
        "ok": True,
        "deleted": str(target),
        "name": target.name,
        "freed_bytes": size,
        "freed_human": _human_bytes(size),
        "message": f"Eliminado {target.name} ({_human_bytes(size)} liberados).",
    }


@app.post("/api/models/unload")
async def unload_model_action(req: ModelLoadRequest) -> dict[str, Any]:
    formula = req.formula.lower()
    if formula in ("basalt-ada", "basalt"):
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                r = await client.post("http://127.0.0.1:8080/pause", json={"unload": True})
            return {"ok": r.status_code == 200, "detail": r.text[:240], "message": "Orden de descarga de VRAM enviada a Basalt-Ada."}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Basalt-Ada no responde: {exc}")

    if formula == "basalt-ampere":
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                r = await client.post("http://127.0.0.1:8083/pause", json={"unload": True})
            return {"ok": r.status_code == 200, "detail": r.text[:240], "message": "Orden de descarga de VRAM enviada a Basalt-Ampere."}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Basalt-Ampere no responde: {exc}")

    if formula in ("wizza", "wizza-engine"):
        res = await engine_stop("wizza")
        return {"ok": True, "stopped": res.get("stopped", 0), "message": "Wizza Engine detenido para liberar VRAM."}

    if formula in ("unsloth", "gguf", "unsloth / gguf"):
        if not _find_engine_path("unsloth"):
            raise HTTPException(status_code=404, detail="Falta el motor requerido: Unsloth Desktop no está instalado. En Mac puedes usar llama-server, Ollama o LM Studio para modelos .gguf.")
        if not _engine_running_procs("unsloth"):
            await engine_start("unsloth")
            return {"ok": True, "message": "Abriendo Unsloth Desktop (:8888) para cargar tu GGUF..."}
        return {"ok": True, "message": "Unsloth Desktop ya está abierto en :8888; selecciona el archivo GGUF ahí."}

    if formula == "ollama":
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                r = await client.post(
                    "http://127.0.0.1:11434/api/generate",
                    json={"model": req.model, "keep_alive": 0},
                )
            return {"ok": r.status_code == 200, "message": f"Modelo {req.model} descargado de Ollama."}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc))

    raise HTTPException(status_code=400, detail=f"Usa 'Detener' en el gestor de motores para liberar VRAM de {formula}.")


# ---------------------------------------------------------------------------
# Basalt-Ada Live Status & Console Log Tail (for headless remote use)
# ---------------------------------------------------------------------------

def _read_basalt_engine_log(max_lines: int = 40) -> tuple[str | None, list[str]]:
    cache_root = Path.home() / ".cache" / "basalt"
    if not cache_root.exists():
        return None, []
    logs = sorted(cache_root.glob("*/engine.log"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not logs:
        return None, []
    log_file = logs[0]
    try:
        raw = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
        return str(log_file), raw[-max_lines:]
    except Exception:
        return str(log_file), []


@app.get("/api/basalt/live")
async def basalt_live() -> dict[str, Any]:
    out: dict[str, Any] = {
        "online": False,
        "loaded": False,
        "load_percent": None,
        "load_gib": None,
        "models": [],
        "api_logs": [],
        "engine_log_path": None,
        "engine_log_lines": [],
        "error": None,
    }
    try:
        async with httpx.AsyncClient(timeout=1.2) as client:
            h = await client.get("http://127.0.0.1:8080/health")
            out["online"] = h.status_code in (200, 503)
            if h.status_code in (200, 503):
                try:
                    hd = h.json()
                    out["loaded"] = bool(hd.get("loaded", False))
                    load_obj = hd.get("load") or {}
                    if isinstance(load_obj, dict):
                        out["load_percent"] = load_obj.get("percent")
                        out["load_gib"] = load_obj.get("gib")
                    elif hd.get("progress") is not None:
                        out["load_percent"] = round(float(hd["progress"]) * 100, 1)
                except Exception:
                    pass

            try:
                m = await client.get("http://127.0.0.1:8080/v1/models")
                if m.status_code == 200:
                    md = m.json()
                    for item in (md.get("data") or []):
                        if isinstance(item, dict):
                            out["models"].append({
                                "id": item.get("id", "?"),
                                "status": item.get("status", "unknown"),
                            })
            except Exception:
                pass

            try:
                lg = await client.get("http://127.0.0.1:8080/api/logs")
                if lg.status_code == 200:
                    ld = lg.json()
                    if isinstance(ld, dict) and isinstance(ld.get("lines"), list):
                        out["api_logs"] = [str(x) for x in ld["lines"][-40:]]
                    elif isinstance(ld, list):
                        out["api_logs"] = [str(x) for x in ld[-40:]]
            except Exception:
                pass
    except Exception as exc:
        out["error"] = type(exc).__name__

    log_path, log_lines = _read_basalt_engine_log(40)
    out["engine_log_path"] = log_path
    out["engine_log_lines"] = log_lines
    return out


# ---------------------------------------------------------------------------
# Basalt-Ada Micro-Configurations Editor
# ---------------------------------------------------------------------------

BASALT_CONFIG_FILES = [
    BASALT_ROOT / "basalt_config.json",
    BASALT_ROOT / "basalt_config_lan.json",
]


@app.get("/api/basalt/config")
async def get_basalt_config() -> dict[str, Any]:
    local_cfg_p, lan_cfg_p = BASALT_CONFIG_FILES
    if not lan_cfg_p.exists() and not local_cfg_p.exists():
        return {"exists": False, "settings": None, "files": [str(p) for p in BASALT_CONFIG_FILES]}

    src = lan_cfg_p if lan_cfg_p.exists() else local_cfg_p
    data = json.loads(src.read_text(encoding="utf-8"))
    models_list = data.get("models") or []
    model_entry = models_list[0] if models_list else {}
    model_path = str(model_entry.get("model", ""))
    supports_q4 = _basalt_supports_qwen4_flags(model_path)
    srv = data.get("server") or {}
    return {
        "exists": True,
        "files": [str(p) for p in BASALT_CONFIG_FILES],
        "models": [
            {
                "model": str(m.get("model", "")),
                "alias": str(m.get("alias") or _suggest_basalt_alias(str(m.get("model", "")))),
            }
            for m in models_list
            if isinstance(m, dict) and m.get("model")
        ],
        "settings": {
            "model": model_path,
            "alias": model_entry.get("alias") or _suggest_basalt_alias(model_path),
            "kv": model_entry.get("kv", "int8"),
            "max_context": int(model_entry.get("max-context", 131072)),
            "ple_io": model_entry.get("ple-io", "ram") if supports_q4 else "off",
            "drafter": model_entry.get("drafter", "mtp") if supports_q4 else "none",
            "vision": model_entry.get("vision", "off") if supports_q4 else "off",
            "supports_qwen4_flags": supports_q4,
            "lazy": bool(srv.get("lazy", True)),
            "port": int(srv.get("port", 8080)),
        },
    }


class BasaltConfigUpdate(BaseModel):
    model: str
    alias: str = ""
    kv: str = "int8"
    max_context: int = 131072
    ple_io: str = "ram"
    drafter: str = "mtp"
    vision: str = "dynamic"
    lazy: bool = True
    port: int = 8080


@app.post("/api/basalt/config")
async def save_basalt_config(req: BasaltConfigUpdate) -> dict[str, Any]:
    local_cfg_p, lan_cfg_p = BASALT_CONFIG_FILES
    if not local_cfg_p.parent.exists():
        raise HTTPException(status_code=404, detail="No se encontró la carpeta de Basalt-Ada.")

    mpath = req.model.strip()
    supports_q4 = _basalt_supports_qwen4_flags(mpath)
    alias = req.alias.strip() or _suggest_basalt_alias(mpath)
    model_entry: dict[str, Any] = {
        "model": mpath,
        "alias": alias,
        "gpu": 0,
        "kv": req.kv,
        "max-context": int(req.max_context),
    }
    if supports_q4:
        if req.ple_io and req.ple_io != "off":
            model_entry["ple-io"] = req.ple_io
        if req.drafter and req.drafter != "none":
            model_entry["drafter"] = req.drafter
        if req.vision and req.vision != "off":
            model_entry["vision"] = req.vision

    existing_models: list[dict[str, Any]] = []
    for cp in (lan_cfg_p, local_cfg_p):
        if cp.exists():
            try:
                existing_models = json.loads(cp.read_text(encoding="utf-8")).get("models") or []
                break
            except Exception:
                pass

    models_list = _build_basalt_models_list(model_entry, existing_models)
    primary = models_list[0]

    local_doc = {
        "version": 2,
        "models": models_list,
        "server": {
            "host": "127.0.0.1",
            "port": int(req.port),
            "lazy": bool(req.lazy),
        },
    }
    lan_doc = {
        "version": 2,
        "models": models_list,
        "server": {
            "host": "0.0.0.0",
            "port": int(req.port),
            "lazy": bool(req.lazy),
            "allowed-host": ["*"],
        },
    }
    local_cfg_p.write_text(json.dumps(local_doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    lan_cfg_p.write_text(json.dumps(lan_doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return {
        "ok": True,
        "files": [str(local_cfg_p), str(lan_cfg_p)],
        "models_count": len(models_list),
        "aliases": [m.get("alias") for m in models_list],
        "settings": {
            "model": primary.get("model", ""),
            "alias": primary.get("alias", alias),
            "kv": primary.get("kv", req.kv),
            "max_context": int(primary.get("max-context", req.max_context)),
            "ple_io": primary.get("ple-io", "off") if supports_q4 else "off",
            "drafter": primary.get("drafter", "none") if supports_q4 else "none",
            "vision": primary.get("vision", "off") if supports_q4 else "off",
            "supports_qwen4_flags": supports_q4,
            "lazy": bool(req.lazy),
            "port": int(req.port),
        },
    }


@app.get("/api/config/export")
async def export_config_backup(req: Request) -> dict[str, Any]:
    """Export local config bundle (config.json, swarm_peers.json, downloads.json) for backup/migration."""
    if not _is_local_request(req):
        raise HTTPException(status_code=403, detail="Solo disponible desde localhost.")
    bundle: dict[str, Any] = {
        "version": 1,
        "exported_at": time.time(),
        "config": load_config(),
    }
    peers_path = swarm.PEERS_PATH
    if peers_path.is_file():
        try:
            bundle["swarm_peers"] = json.loads(peers_path.read_text(encoding="utf-8"))
        except Exception:
            pass
    dl_path = CONFIG_PATH.parent / "downloads.json"
    if dl_path.is_file():
        try:
            bundle["downloads"] = json.loads(dl_path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return bundle


@app.post("/api/config/import")
async def import_config_backup(req: Request) -> dict[str, Any]:
    """Restore a previously exported config bundle (localhost only)."""
    if not _is_local_request(req):
        raise HTTPException(status_code=403, detail="Solo disponible desde localhost.")
    try:
        bundle = await req.json()
    except Exception:
        raise HTTPException(status_code=400, detail="JSON inválido.")
    if not isinstance(bundle, dict):
        raise HTTPException(status_code=400, detail="El backup debe ser un objeto JSON.")
    restored: list[str] = []
    cfg_data = bundle.get("config") if isinstance(bundle.get("config"), dict) else (bundle if "scan_paths" in bundle or "endpoints" in bundle else None)
    if isinstance(cfg_data, dict):
        if cfg_data.get("hub_host") is not None:
            cfg_data["hub_host"] = normalize_hub_host(str(cfg_data.get("hub_host")))
        if cfg_data.get("hub_port") is not None:
            cfg_data["hub_port"] = _valid_port(cfg_data.get("hub_port"), 8765)
        if cfg_data.get("basalt_port") is not None:
            cfg_data["basalt_port"] = _valid_port(cfg_data.get("basalt_port"), 8080)
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        save_config(cfg_data)
        restored.append("config.json")
    if isinstance(bundle.get("swarm_peers"), dict):
        swarm.PEERS_PATH.parent.mkdir(parents=True, exist_ok=True)
        swarm.PEERS_PATH.write_text(json.dumps(bundle["swarm_peers"], indent=2, ensure_ascii=False), encoding="utf-8")
        restored.append("swarm_peers.json")
    if isinstance(bundle.get("downloads"), (dict, list)):
        dl_path = CONFIG_PATH.parent / "downloads.json"
        dl_path.parent.mkdir(parents=True, exist_ok=True)
        dl_path.write_text(json.dumps(bundle["downloads"], indent=2, ensure_ascii=False), encoding="utf-8")
        restored.append("downloads.json")
    if not restored:
        raise HTTPException(status_code=400, detail="El archivo no contiene datos de configuración válidos.")
    return {"ok": True, "restored": restored}


@app.get("/api/config")
async def get_config() -> dict[str, Any]:
    cfg = load_config()
    # Include effective env-derived defaults so the Settings UI can show real placeholders
    # even when running as a self-contained app without a .env file.
    cfg["_defaults"] = {
        "engines_dir": str(ENGINES_DIR),
        "download_dir": _default_download_dir(),
        "workspace_dir": str(TP_ROOT),
        "basalt_root": str(BASALT_ROOT),
        "basalt_ampere_root": str(BASALT_AMPERE_ROOT),
        "strata_dir": str(STRATA_DIR),
        "wizza_dir": str(WIZZA_DIR),
        "qengine_dir": str(QENGINE_DIR),
        "ocak_dir": str(OCAK_DIR),
        "llama_dir": str(LLAMA_DIR),
        "tempest_dir": str(TEMPEST_DIR),
        "radiance_dir": str(RADIANCE_DIR),
        "mirror_dir": str(MIRROR_DIR),
        "comfyui_dir": str(COMFYUI_DIR),
    }
    return cfg


def _detect_lan_ip() -> str:
    import socket
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


class HubHostUpdate(BaseModel):
    hub_host: str
    hub_port: int | None = None
    basalt_port: int | None = None
    restart: bool = False


@app.get("/api/network")
async def get_network() -> dict[str, Any]:
    cfg = load_config()
    hub_host = _get_hub_host(cfg)
    hub_port = _get_hub_port(cfg)
    basalt_port = _get_basalt_port(cfg)
    return {
        "lan_ip": _detect_lan_ip(),
        "hub_port": hub_port,
        "hub_host": hub_host,
        "lan_enabled": hub_host == "0.0.0.0",
        "basalt_port": basalt_port,
    }


@app.post("/api/network/host")
async def update_hub_host(payload: HubHostUpdate, req: Request) -> dict[str, Any]:
    if not _is_local_request(req):
        raise HTTPException(
            status_code=403,
            detail="Solo se puede cambiar la interfaz o puertos desde el equipo local (127.0.0.1).",
        )
    raw = (payload.hub_host or "").strip()
    if raw not in ALLOWED_HUB_HOSTS:
        raise HTTPException(
            status_code=400,
            detail="Valor inválido para hub_host. Usa '127.0.0.1' (solo local) o '0.0.0.0' (LAN).",
        )
    cfg = load_config()
    hub_port = _get_hub_port(cfg) if payload.hub_port is None else payload.hub_port
    basalt_port = _get_basalt_port(cfg) if payload.basalt_port is None else payload.basalt_port
    if not (1024 <= int(hub_port) <= 65535) or not (1024 <= int(basalt_port) <= 65535):
        raise HTTPException(status_code=400, detail="Los puertos deben estar entre 1024 y 65535.")
    if int(hub_port) == int(basalt_port):
        raise HTTPException(status_code=400, detail="El puerto del hub y el puerto de Basalt-Ada no pueden ser iguales.")
    cfg["hub_host"] = raw
    cfg["hub_port"] = int(hub_port)
    cfg["basalt_port"] = int(basalt_port)
    save_config(cfg)
    result: dict[str, Any] = {
        "ok": True,
        "hub_host": raw,
        "hub_port": int(hub_port),
        "basalt_port": int(basalt_port),
        "lan_enabled": raw == "0.0.0.0",
        "restarted": False,
    }
    if payload.restart:
        result["restart"] = _os.restart_hub(os.getpid(), int(hub_port), BASE_DIR, sys.executable, host=raw)
        result["restarted"] = True
    return result


def _tcp_open(port: int, host: str = "127.0.0.1", timeout: float = 0.15) -> bool:
    import socket
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True

    except OSError:
        return False


@app.get("/api/frontends")
async def list_frontends() -> dict[str, Any]:
    catalog = [
        {"id": "hub", "name": "SlickHub", "category": "Panel", "desc": "Este panel de control local.", "port": 8765, "path": "/", "api_path": None, "engine_id": None},
        {"id": "hermes-web", "name": "Hermes Agent Webapp", "category": "Agente AI", "desc": "Interfaz web del gateway de Hermes Agent (además de Telegram).", "port": 9120, "path": "/", "api_path": None, "engine_id": "hermes"},
        {"id": "hermes-dash", "name": "Hermes Dashboard (legacy)", "category": "Agente AI", "desc": "Dashboard web clásico de Hermes Agent.", "port": 9119, "path": "/", "api_path": None, "engine_id": "hermes"},
        {"id": "basalt-ada", "name": "Basalt-Ada / Strata", "category": "LLM / Visión", "desc": "Motor principal para modelos .basalt (API OpenAI).", "port": 8080, "path": "/", "api_path": "/v1", "engine_id": "basalt-ada"},
        {"id": "basalt-ampere", "name": "Basalt-Ampere", "category": "LLM / Visión (Ampere)", "desc": "Motor .basalt optimizado para NVIDIA Ampere (RTX 30xx / A100 / A6000).", "port": 8083, "path": "/", "api_path": "/v1", "engine_id": "basalt-ampere"},
        {"id": "strata", "name": "Strata", "category": "LLM / MoE", "desc": "Motor multiplataforma Niko1221/Strata con offloading VRAM/RAM/SSD.", "port": 8085, "path": "/", "api_path": "/v1", "engine_id": "strata"},
        {"id": "wizza", "name": "Wizza Engine", "category": "LLM / Visión", "desc": "Motor GGUF CUDA con Auto Pack y AutoTune.", "port": 8090, "path": "/", "api_path": "/v1", "engine_id": "wizza"},
        {"id": "qengine", "name": "QEngine (Blackwell)", "category": "LLM / MoE", "desc": "Motor MIT para RTX 30/40/50 y Blackwell (API OpenAI + Anthropic).", "port": 8004, "path": "/", "api_path": "/v1", "engine_id": "qengine"},
        {"id": "ocak", "name": "Ocak (Vulkan)", "category": "LLM / MoE (Vulkan)", "desc": "Motor Rust con kernels Vulkan propios y speculative decoding.", "port": 8091, "path": "/", "api_path": "/v1", "engine_id": "ocak"},
        {"id": "tempest", "name": "Tempest (AMD HIP)", "category": "LLM / Visión (.basalt)", "desc": "Port de Basalt/Caldera a AMD HIP/ROCm (RX 9070 XT).", "port": 8092, "path": "/", "api_path": "/v1", "engine_id": "tempest"},
        {"id": "radiance", "name": "Radiance (ROCm)", "category": "LLM / Multimodal (Linux)", "desc": "Motor C++20/HIP standalone con libr4d para RDNA4 (solo Linux).", "port": 8093, "path": "/", "api_path": "/v1", "engine_id": "radiance"},
        {"id": "llama-server", "name": "llama-server (Vulkan)", "category": "LLM", "desc": "Interfaz web y API OpenAI de llama.cpp (Vulkan/CPU).", "port": 8081, "path": "/", "api_path": "/v1", "engine_id": "llama-server"},
        {"id": "unsloth", "name": "Unsloth Server", "category": "LLM / QLoRA", "desc": "Servidor y API de Unsloth Desktop.", "port": 8888, "path": "/", "api_path": "/v1", "engine_id": "unsloth"},
        {"id": "ollama", "name": "Ollama", "category": "LLM", "desc": "API local de modelos GGUF (Ollama).", "port": 11434, "path": "/", "api_path": "/v1", "engine_id": "ollama"},
        {"id": "omlx", "name": "oMLX", "category": "LLM / Agentes (Metal)", "desc": "Servidor MLX con caché KV en SSD, MTP y continuous batching.", "port": 8000, "path": "/", "api_path": "/v1", "engine_id": "omlx"},
        {"id": "splash", "name": "Splash (Metal)", "category": "LLM (Metal)", "desc": "Motor Metal/Apple Silicon orientado a máximo throughput (tok/s).", "port": 8005, "path": "/", "api_path": "/v1", "engine_id": "splash"},
        {"id": "mtplx", "name": "MTPLX (MTP)", "category": "LLM / MTP (MLX)", "desc": "Multi-Token Prediction (MTP) nativo sobre MLX en Apple Silicon.", "port": 8006, "path": "/", "api_path": "/v1", "engine_id": "mtplx"},
        {"id": "mlx-lm", "name": "MLX LM Server", "category": "LLM (MLX)", "desc": "Servidor OpenAI-compatible para Apple Silicon (Metal/MLX).", "port": 8082, "path": "/", "api_path": "/v1", "engine_id": "mlx-lm"},
        {"id": "mlx-vlm", "name": "MLX VLM Server", "category": "LLM / Visión (MLX)", "desc": "Servidor multimodal OpenAI-compatible para Apple Silicon (Metal/MLX).", "port": 8084, "path": "/", "api_path": "/v1", "engine_id": "mlx-vlm"},
        {"id": "lmstudio", "name": "LM Studio", "category": "LLM", "desc": "Servidor local OpenAI-compatible de LM Studio.", "port": 1234, "path": "/", "api_path": "/v1", "engine_id": "lmstudio"},
        {"id": "comfyui", "name": "ComfyUI", "category": "Imagen / 3D", "desc": "Interfaz web por nodos (FLUX, TRELLIS.2).", "port": 8188, "path": "/", "api_path": None, "engine_id": "comfyui"},
    ]

    if not _gpu_name_cache:
        await asyncio.to_thread(_sample_gpu_sync)
    gpu_arch = _detect_gpu_arch(_gpu_name_cache)

    def _probe_all() -> list[dict[str, Any]]:
        out = []
        for item in catalog:
            port = int(item["port"])
            online = True if item["id"] == "hub" else _tcp_open(port)
            eid = item["engine_id"]
            installed = bool(_find_engine_path(eid)) if eid and eid in ENGINE_SPECS else None
            can_start = bool(installed) and eid in ("basalt-ada", "basalt-ampere", "strata", "wizza", "qengine", "ocak", "llama-server", "tempest", "radiance", "unsloth", "ollama", "omlx", "splash", "mtplx", "mlx-lm", "mlx-vlm", "acestep", "heartmula", "hermes")
            arch_compat = _engine_arch_compat(eid, gpu_arch) if eid and eid in ENGINE_SPECS else None
            out.append({
                **item,
                "online": online,
                "installed": installed,
                "can_start": can_start,
                "arch_compat": arch_compat,
            })
        return out

    items = await asyncio.to_thread(_probe_all)
    return {"frontends": items, "lan_ip": _detect_lan_ip(), "gpu_arch": gpu_arch}


def _is_windows_admin() -> bool:
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _query_gpu_power() -> dict[str, Any]:
    res = subprocess.run(
        [
            "nvidia-smi",
            "--query-gpu=name,power.draw,power.limit,power.min_limit,power.default_limit,power.max_limit",
            "--format=csv,noheader,nounits",
        ],
        capture_output=True,
        text=True,
        timeout=5,
    )
    if res.returncode != 0 or not res.stdout.strip():
        raise RuntimeError(res.stderr.strip() or "nvidia-smi no devolvió datos")
    line = res.stdout.strip().splitlines()[0]
    parts = [p.strip() for p in line.split(",")]
    if len(parts) < 6:
        raise RuntimeError(f"Formato inesperado de nvidia-smi: {line}")
    return {
        "name": parts[0],
        "draw_w": round(float(parts[1]), 1),
        "limit_w": round(float(parts[2]), 1),
        "min_w": int(round(float(parts[3]))),
        "default_w": int(round(float(parts[4]))),
        "max_w": int(round(float(parts[5]))),
        "is_admin": _is_windows_admin(),
    }


@app.get("/api/gpu/power")
async def get_gpu_power() -> dict[str, Any]:
    if _is_apple_silicon():
        return {
            "name": _gpu_name_cache or "Apple Silicon",
            "supported": False,
            "draw_w": None,
            "limit_w": None,
            "min_w": None,
            "default_w": None,
            "max_w": None,
            "is_admin": False,
        }
    try:
        return await asyncio.to_thread(_query_gpu_power)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"No se pudo leer el Power Limit de la GPU: {exc}")


class GpuPowerRequest(BaseModel):
    limit_w: int


@app.post("/api/gpu/power")
async def set_gpu_power(req: GpuPowerRequest) -> dict[str, Any]:
    try:
        info = await asyncio.to_thread(_query_gpu_power)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"No se pudo consultar la GPU: {exc}")

    target = int(req.limit_w)
    if target < info["min_w"] or target > info["max_w"]:
        raise HTTPException(
            status_code=400,
            detail=f"El límite debe estar entre {info['min_w']} W y {info['max_w']} W.",
        )

    cmd = ["nvidia-smi", "-pl", str(target)]
    try:
        res = await asyncio.to_thread(
            lambda: subprocess.run(cmd, capture_output=True, text=True, timeout=5)
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))

    if res.returncode != 0:
        msg = (res.stdout + " " + res.stderr).strip()
        if "Insufficient Permissions" in msg or "permission" in msg.lower() or not info["is_admin"]:
            raise HTTPException(
                status_code=403,
                detail=f"Permisos insuficientes: ejecuta SlickHub como Administrador o lanza 'nvidia-smi -pl {target}' en una terminal Admin.",
            )
        raise HTTPException(status_code=500, detail=msg or f"nvidia-smi salió con código {res.returncode}")

    updated = await asyncio.to_thread(_query_gpu_power)
    _log_gpu("info", "power_limit", f"Power Limit {info['limit_w']:.0f} W -> {target} W")
    return {"ok": True, "gpu": updated, "message": f"Power Limit fijado en {target} W"}


@app.get("/api/gpu/status")
async def gpu_status() -> dict[str, Any]:
    row = None
    try:
        with _telemetry_conn() as conn:
            cur = conn.execute("SELECT * FROM gpu_samples ORDER BY ts DESC LIMIT 1")
            cols = [d[0] for d in cur.description] if cur.description else []
            r = cur.fetchone()
            if r:
                row = dict(zip(cols, r))
    except Exception:
        pass
    if not row or not _gpu_name_cache:
        s = await asyncio.to_thread(_sample_gpu_sync)
        if s:
            await asyncio.to_thread(_insert_gpu_sample, s)
            row = {"ts": time.time(), **s}
    gpu_name = (row or {}).get("name") or _gpu_name_cache
    return {
        **(row or {}),
        "name": gpu_name,
        "form_factor": _detect_gpu_form_factor(gpu_name),
        "is_admin": _is_windows_admin(),
    }


@app.get("/api/gpu/history")
async def gpu_history(rng: str = Query("1h", alias="range")) -> dict[str, Any]:
    span = _GPU_RANGES.get(rng, _GPU_RANGES["1h"])
    since = time.time() - span
    cols = "ts,draw_w,limit_w,temp_c,fan_pct,util_gpu,util_mem,vram_used_mb,vram_total_mb,clk_core_mhz,clk_mem_mhz,pstate,active_model,tokens_per_s"
    with _telemetry_conn() as conn:
        cur = conn.execute(f"SELECT {cols} FROM gpu_samples WHERE ts >= ? ORDER BY ts", (since,))
        names = [d[0] for d in cur.description]
        raw = [dict(zip(names, r)) for r in cur.fetchall()]
        cur = conn.execute("SELECT ts,engine,model,prompt_tokens,completion_tokens,duration_s,tok_s,energy_wh FROM token_events WHERE ts >= ? ORDER BY ts", (since,))
        ev_names = [d[0] for d in cur.description]
        events = [dict(zip(ev_names, r)) for r in cur.fetchall()]
    # Downsample to <=240 buckets, averaging numerics and keeping last non-null strings
    points: list[dict[str, Any]] = []
    if len(raw) > 240:
        bucket = span / 240
        groups: dict[int, list[dict[str, Any]]] = {}
        for r in raw:
            groups.setdefault(int((r["ts"] - since) // bucket), []).append(r)
        for k in sorted(groups):
            g = groups[k]
            avg: dict[str, Any] = {}
            for c in names:
                if c != "ts":
                    vals = [x[c] for x in g if x.get(c) is not None]
                    if not vals:
                        avg[c] = None
                    elif all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in vals):
                        avg[c] = sum(vals) / len(vals)
                    else:
                        avg[c] = vals[-1]
            points.append({"ts": sum(x["ts"] for x in g) / len(g), **avg})
    else:
        points = raw
    kwh = 0.0
    for i in range(1, len(raw)):
        w0, w1 = raw[i - 1].get("draw_w"), raw[i].get("draw_w")
        dt = raw[i]["ts"] - raw[i - 1]["ts"]
        if w0 is not None and w1 is not None and dt > 0:
            # Clamp large gaps (e.g. PC asleep/off) so phantom energy isn't added
            kwh += ((w0 + w1) * 0.5) * min(dt, 300.0) / 3.6e6
    return {"range": rng, "points": points, "token_events": events, "energy_kwh": round(kwh, 4)}


@app.get("/api/bench/efficiency")
async def bench_efficiency() -> dict[str, Any]:
    """Aggregate persistent token_events for engine/model efficiency comparison."""
    def _query() -> dict[str, Any]:
        with sqlite3.connect(TELEMETRY_PATH) as conn:
            lb_rows = conn.execute(
                """
                SELECT
                    COALESCE(engine, 'unknown') AS engine,
                    COALESCE(model, 'unknown') AS model,
                    COUNT(*) AS runs,
                    AVG(tok_s) AS avg_tok_s,
                    MAX(tok_s) AS max_tok_s,
                    SUM(COALESCE(completion_tokens, 0)) AS total_tokens,
                    SUM(COALESCE(energy_wh, 0)) AS total_energy_wh,
                    AVG(COALESCE(duration_s, 0)) AS avg_duration_s,
                    MAX(ts) AS last_ts
                FROM token_events
                GROUP BY engine, model
                ORDER BY COALESCE(AVG(tok_s), 0) DESC
                """
            ).fetchall()
            recent_rows = conn.execute(
                """
                SELECT ts, engine, model, prompt_tokens, completion_tokens, duration_s, tok_s, energy_wh
                FROM token_events
                ORDER BY ts DESC
                LIMIT 20
                """
            ).fetchall()
        leaderboard = []
        for r in lb_rows:
            tot_tok = int(r[5] or 0)
            tot_wh = float(r[6] or 0.0)
            avg_tpw = round(tot_tok / (tot_wh * 3600.0), 3) if tot_wh > 0 and tot_tok > 0 else None
            leaderboard.append({
                "engine": r[0],
                "model": r[1],
                "runs": int(r[2] or 0),
                "avg_tok_s": round(float(r[3] or 0.0), 1),
                "max_tok_s": round(float(r[4] or 0.0), 1),
                "avg_tok_per_w": avg_tpw,
                "total_tokens": tot_tok,
                "total_energy_wh": round(tot_wh, 5),
                "avg_duration_s": round(float(r[7] or 0.0), 2),
                "last_ts": float(r[8] or 0.0),
            })
        leaderboard.sort(key=lambda x: ((x["avg_tok_per_w"] or 0.0), x["avg_tok_s"]), reverse=True)
        recent = []
        for r in recent_rows:
            c_tok = int(r[4] or 0)
            e_wh = float(r[7]) if r[7] is not None else None
            tpw = round(c_tok / (e_wh * 3600.0), 3) if e_wh and e_wh > 0 and c_tok > 0 else None
            recent.append({
                "ts": float(r[0] or 0.0),
                "engine": r[1] or "unknown",
                "model": r[2] or "unknown",
                "prompt_tokens": int(r[3] or 0),
                "completion_tokens": c_tok,
                "duration_s": round(float(r[5] or 0.0), 2),
                "tok_s": round(float(r[6] or 0.0), 1),
                "energy_wh": round(e_wh, 5) if e_wh is not None else None,
                "tok_per_w": tpw,
            })
        return {"leaderboard": leaderboard, "recent": recent}

    return await asyncio.to_thread(_query)


@app.get("/api/gpu/logs")
async def gpu_logs(limit: int = Query(100)) -> dict[str, Any]:
    limit = max(1, min(int(limit), 500))
    with _telemetry_conn() as conn:
        cur = conn.execute("SELECT ts,level,event,details FROM gpu_logs ORDER BY ts DESC LIMIT ?", (limit,))
        return {"logs": [{"ts": r[0], "level": r[1], "event": r[2], "details": r[3]} for r in cur.fetchall()]}


class GpuTokenEvent(BaseModel):
    engine: str = ""
    model: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    duration_s: float = 0
    tok_s: float | None = None
    ttft_ms: float | None = None
    agent: str = "Benchmark"
    status: str = "OK"
    prompt_preview: str = ""
    response_preview: str = ""


def _record_request_event(
    *,
    agent: str = "API /v1",
    engine: str = "",
    model: str = "",
    ttft_ms: float | None = None,
    duration_ms: float | None = None,
    queue_ms: float | None = None,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    tok_s: float | None = None,
    status: str = "OK",
    status_code: int = 200,
    prompt_preview: str = "",
    response_preview: str = "",
) -> None:
    draw_w = vram_used_mb = vram_total_mb = temp_c = None
    try:
        with _telemetry_conn() as conn:
            r = conn.execute(
                "SELECT draw_w, vram_used_mb, vram_total_mb, temp_c FROM gpu_samples ORDER BY ts DESC LIMIT 1"
            ).fetchone()
            if r:
                draw_w, vram_used_mb, vram_total_mb, temp_c = r[0], r[1], r[2], r[3]
    except Exception:
        pass
    ram_used_gb = None
    try:
        ram_used_gb = round(psutil.virtual_memory().used / (1024 ** 3), 2)
    except Exception:
        pass
    tok_per_w = round(float(tok_s) / float(draw_w), 3) if tok_s and draw_w and draw_w > 0 else None
    try:
        with _telemetry_conn() as conn:
            conn.execute(
                """INSERT INTO request_events(
                    ts, agent, engine, model, ttft_ms, duration_ms, queue_ms,
                    prompt_tokens, completion_tokens, tok_s, status, status_code,
                    prompt_preview, response_preview, vram_used_mb, vram_total_mb,
                    ram_used_gb, temp_c, tok_per_w
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    time.time(),
                    (agent or "API /v1")[:64],
                    (engine or "")[:64],
                    (model or "")[:160],
                    round(float(ttft_ms), 1) if ttft_ms is not None else None,
                    round(float(duration_ms), 1) if duration_ms is not None else None,
                    round(float(queue_ms), 1) if queue_ms is not None else None,
                    int(prompt_tokens or 0),
                    int(completion_tokens or 0),
                    round(float(tok_s), 2) if tok_s is not None else None,
                    (status or "OK")[:24],
                    int(status_code or 200),
                    (prompt_preview or "")[:400],
                    (response_preview or "")[:400],
                    vram_used_mb,
                    vram_total_mb,
                    ram_used_gb,
                    temp_c,
                    tok_per_w,
                ),
            )
            conn.commit()
    except Exception:
        pass


def _record_token_event(engine: str, model: str, prompt_tokens: int, completion_tokens: int, duration_s: float, tok_s: float | None) -> dict[str, Any]:
    draw = None
    try:
        with _telemetry_conn() as conn:
            r = conn.execute("SELECT draw_w FROM gpu_samples ORDER BY ts DESC LIMIT 1").fetchone()
            draw = r[0] if r else None
    except Exception:
        pass
    energy_wh = (draw or 0.0) * duration_s / 3600
    with _telemetry_conn() as conn:
        conn.execute("INSERT INTO token_events(ts, engine, model, prompt_tokens, completion_tokens, duration_s, tok_s, energy_wh) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                     (time.time(), engine, model, prompt_tokens, completion_tokens, duration_s, tok_s, energy_wh))
        conn.commit()
    _log_gpu("info", "token_event", f"{model}: {completion_tokens} tokens en {duration_s:.1f}s ({(tok_s or 0):.1f} tok/s)")
    return {"tok_s": tok_s, "energy_wh": energy_wh}


@app.post("/api/gpu/token-event")
async def gpu_token_event(req: GpuTokenEvent) -> dict[str, Any]:
    tok_s = req.tok_s if req.tok_s is not None else (req.completion_tokens / req.duration_s if req.duration_s else 0.0)
    res = await asyncio.to_thread(_record_token_event, req.engine, req.model, req.prompt_tokens, req.completion_tokens, req.duration_s, tok_s)
    await asyncio.to_thread(
        _record_request_event,
        agent=req.agent or "Benchmark",
        engine=req.engine,
        model=req.model,
        ttft_ms=req.ttft_ms,
        duration_ms=req.duration_s * 1000.0 if req.duration_s else None,
        prompt_tokens=req.prompt_tokens,
        completion_tokens=req.completion_tokens,
        tok_s=tok_s,
        status=req.status or ("OK" if req.completion_tokens > 0 else "ERROR"),
        status_code=200 if (req.status or "OK") == "OK" else 500,
        prompt_preview=req.prompt_preview,
        response_preview=req.response_preview,
    )
    return {"ok": True, **res}


@app.get("/api/history/requests")
async def history_requests(
    rng: str = Query("24h", alias="range"),
    engine: str = Query(""),
    model: str = Query(""),
    q: str = Query(""),
    limit: int = Query(200),
) -> dict[str, Any]:
    """Return persistent per-request inference history with fallback to token_events."""
    span = _GPU_RANGES.get(rng, _GPU_RANGES["24h"])
    since = 0.0 if rng == "all" else (time.time() - span)
    limit = max(1, min(int(limit), 5000))

    def _query() -> dict[str, Any]:
        with _telemetry_conn() as conn:
            fetch_cap = max(limit, 5000)
            cur = conn.execute(
                """SELECT id, ts, agent, engine, model, ttft_ms, duration_ms, queue_ms,
                          prompt_tokens, completion_tokens, tok_s, status, status_code,
                          prompt_preview, response_preview, vram_used_mb, vram_total_mb,
                          ram_used_gb, temp_c, tok_per_w
                   FROM request_events WHERE ts >= ? ORDER BY ts DESC LIMIT ?""",
                (since, fetch_cap),
            )
            cols = [d[0] for d in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
            if not rows:
                # Fallback to historical token_events so existing telemetry is visible immediately
                tcur = conn.execute(
                    """SELECT ts, engine, model, prompt_tokens, completion_tokens, duration_s, tok_s, energy_wh
                       FROM token_events WHERE ts >= ? ORDER BY ts DESC LIMIT ?""",
                    (since, fetch_cap),
                )
                for idx, r in enumerate(tcur.fetchall()):
                    c_tok = int(r[4] or 0)
                    e_wh = float(r[7]) if r[7] is not None else None
                    tpw = round(c_tok / (e_wh * 3600.0), 3) if e_wh and e_wh > 0 and c_tok > 0 else None
                    rows.append({
                        "id": f"te-{idx}",
                        "ts": r[0],
                        "agent": "Benchmark / Hub",
                        "engine": r[1] or "local",
                        "model": r[2] or "unknown",
                        "ttft_ms": None,
                        "duration_ms": round(float(r[5] or 0.0) * 1000.0, 1),
                        "queue_ms": None,
                        "prompt_tokens": int(r[3] or 0),
                        "completion_tokens": c_tok,
                        "tok_s": round(float(r[6] or 0.0), 2) if r[6] is not None else None,
                        "status": "OK" if c_tok > 0 else "ERROR",
                        "status_code": 200 if c_tok > 0 else 500,
                        "prompt_preview": "",
                        "response_preview": "",
                        "vram_used_mb": None,
                        "vram_total_mb": None,
                        "ram_used_gb": None,
                        "temp_c": None,
                        "tok_per_w": tpw,
                    })

        engines = sorted({str(r.get("engine") or "") for r in rows if r.get("engine")})
        models = sorted({str(r.get("model") or "") for r in rows if r.get("model")})
        eng_f = engine.strip().lower()
        mod_f = model.strip().lower()
        q_f = q.strip().lower()
        filtered = []
        for r in rows:
            if eng_f and str(r.get("engine") or "").lower() != eng_f:
                continue
            if mod_f and str(r.get("model") or "").lower() != mod_f:
                continue
            if q_f:
                hay = " ".join(str(r.get(k) or "") for k in ("agent", "engine", "model", "prompt_preview", "response_preview", "status")).lower()
                if q_f not in hay:
                    continue
            filtered.append(r)

        tok_rates = [float(r["tok_s"]) for r in filtered if r.get("tok_s") is not None and float(r["tok_s"]) > 0]
        ttfts = sorted(float(r["ttft_ms"]) for r in filtered if r.get("ttft_ms") is not None and float(r["ttft_ms"]) > 0)
        effs = [float(r["tok_per_w"]) for r in filtered if r.get("tok_per_w") is not None and float(r["tok_per_w"]) > 0]
        median_ttft = round(ttfts[len(ttfts) // 2], 1) if ttfts else None
        # Build chronological chart_points across the full filtered range (downsampled to <= 240 buckets)
        chrono = sorted(
            (r for r in filtered if r.get("tok_s") is not None and float(r["tok_s"]) > 0),
            key=lambda r: float(r.get("ts") or 0),
        )
        chart_points: list[dict[str, Any]] = []
        if len(chrono) > 240:
            c_min = float(chrono[0]["ts"])
            c_span = max(1.0, float(chrono[-1]["ts"]) - c_min)
            bucket = c_span / 240.0
            groups: dict[int, list[dict[str, Any]]] = {}
            for r in chrono:
                groups.setdefault(int((float(r["ts"]) - c_min) // bucket), []).append(r)
            for k in sorted(groups):
                g = groups[k]
                chart_points.append({
                    "ts": sum(float(x["ts"]) for x in g) / len(g),
                    "tok_s": round(sum(float(x["tok_s"]) for x in g) / len(g), 2),
                })
        else:
            chart_points = [{"ts": float(r["ts"]), "tok_s": float(r["tok_s"])} for r in chrono]

        return {
            "range": rng,
            "requests": filtered[:limit],
            "chart_points": chart_points,
            "engines": engines,
            "models": models,
            "summary": {
                "total_requests": len(filtered),
                "avg_tok_s": round(sum(tok_rates) / len(tok_rates), 1) if tok_rates else None,
                "median_ttft_ms": median_ttft,
                "avg_eff_tpw": round(sum(effs) / len(effs), 2) if effs else None,
            },
        }

    return await asyncio.to_thread(_query)


# ==================== Swarm LAN ====================

def _is_local_request(req: Request) -> bool:
    return swarm.is_local_host(req.client.host if req.client else None)


def _public_peer(peer: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in peer.items() if k != "token"}


_SWARM_MODES = ("standalone", "adhoc", "hub")


def _get_swarm_mode_cfg(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    c = cfg if cfg is not None else load_config()
    mode = str(c.get("swarm_mode") or "adhoc").strip().lower()
    if mode not in _SWARM_MODES:
        mode = "adhoc"
    return {
        "swarm_mode": mode,
        "central_hub_url": str(c.get("central_hub_url") or "").strip(),
        "central_hub_token": str(c.get("central_hub_token") or "").strip(),
        "central_hub_inference_enabled": bool(c.get("central_hub_inference_enabled", True)),
        "central_hub_allow_legacy_unsigned": bool(c.get("central_hub_allow_legacy_unsigned", False)),
        "proxy_guard": proxy_guard.get_settings(c),
    }


async def _swarm_local_snapshot() -> dict[str, Any]:
    cfg = load_config()
    ep_results = await asyncio.gather(*(probe_endpoint(ep) for ep in cfg.get("endpoints", [])))
    models = []
    for ep in ep_results:
        if ep["online"]:
            loaded_set = {str(m).lower() for m in (ep.get("loaded_models") or [])}
            for mid in ep["models"]:
                models.append({
                    "id": mid,
                    "engine": ep.get("name"),
                    "loaded": str(mid).lower() in loaded_set,
                    "max_context": None,
                })
    models.sort(key=lambda m: (0 if m["loaded"] else 1))
    gpu: dict[str, Any] | None = None
    try:
        with _telemetry_conn() as conn:
            cur = conn.execute("SELECT draw_w, vram_used_mb, vram_total_mb FROM gpu_samples ORDER BY ts DESC LIMIT 1")
            if (r := cur.fetchone()):
                gpu = {"name": _gpu_name_cache, "used_gb": round((r[1] or 0) / 1024, 1), "total_gb": round((r[2] or 0) / 1024, 1)}
    except Exception:
        pass
    return {"models": models, "gpu": gpu}


def _save_central_hub_token(new_tok: str) -> None:
    cfg = load_config()
    cfg["central_hub_token"] = new_tok
    save_config(cfg)


async def _hub_node_meta() -> dict[str, Any]:
    me = swarm.self_info()
    snap = await _swarm_local_snapshot()
    return {
        "id": me["id"],
        "name": me["name"],
        "os": me["os"],
        "models": snap.get("models") or [],
        "gpu": snap.get("gpu"),
    }


_CENTRAL_HUB_CLIENT = CentralHubClient(
    get_node_meta=_hub_node_meta,
    get_local_chat_url=lambda: f"http://127.0.0.1:{_get_hub_port()}/v1/chat/completions",
    get_cfg=lambda: _get_swarm_mode_cfg(),
    save_token=_save_central_hub_token,
    log=_log_gpu,
)


_NODE_SELECTION_STATE: dict[str, Any] = {"last_status": "", "last_result": None, "last_error": ""}
_NODE_INFERENCE_ENGINE_IDS = frozenset({
    "basalt-ada", "basalt-ampere", "strata", "wizza", "qengine", "tempest", "radiance", "ocak",
    "llama-server", "unsloth", "ollama", "omlx", "splash", "mtplx", "mlx-lm", "mlx-vlm",
    "vllm", "sglang", "koboldcpp", "lmstudio",
})


def _active_inference_engines() -> set[str]:
    processes = _scan_all_engine_procs(_NODE_INFERENCE_ENGINE_IDS)
    return {eid for eid in _NODE_INFERENCE_ENGINE_IDS if processes.get(eid)}

_ONBOARDING_PREPARES: dict[str, dict[str, Any]] = {}
_ONBOARDING_PREPARE_TASKS: dict[str, asyncio.Task[Any]] = {}


def _node_selection_candidates(models: list[dict[str, Any]]) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    seen_folders: set[str] = set()
    for model in models:
        if str(model.get('ext') or '').lower() != '.safetensors':
            candidates.append(model)
            continue
        folder = Path(str(model.get('path') or '')).parent
        key = str(folder)
        if key in seen_folders or not _is_complete_safetensors_dir(folder):
            continue
        seen_folders.add(key)
        try:
            total = sum(path.stat().st_size for path in folder.glob('*.safetensors') if path.is_file())
        except OSError:
            continue
        candidates.append({**model, 'name': folder.name, 'path': key, 'size_bytes': total, 'loadable': True})
    return candidates


async def _run_node_auto_selection() -> dict[str, Any]:
    cfg = load_config()
    if not bool(cfg.get("node_auto_model_selection", True)):
        return {"ok": True, "action": "disabled"}
    dl_dir = Path(str(cfg.get("download_dir") or _default_download_dir()))
    hardware, local_data, live_data = await asyncio.gather(
        asyncio.to_thread(_detect_hw_profile, dl_dir),
        asyncio.to_thread(scan_local_models, cfg),
        models(),
    )
    local_data = {**local_data, 'models': await asyncio.to_thread(_node_selection_candidates, local_data.get('models', []))}
    loaded = [
        {"id": model_id, "formula": endpoint.get("formula", ""), "loaded": True}
        for endpoint in (live_data.get("endpoints") or [])
        for model_id in (endpoint.get("loaded_models") or [])
    ]
    safe_engines = {"llama-server", "mlx-lm"}
    running_all = await asyncio.to_thread(_active_inference_engines)
    running = running_all & safe_engines
    if loaded:
        choice = select_node_model(local_data.get("models", []), hardware, set(), running, loaded, str(cfg.get("node_onboarding_profile") or "balanced"))
    elif running_all:
        choice = {"action": "keep_running", "engine": sorted(running_all)[0], "model": "", "model_path": "", "reason": "A running inference engine is left untouched."}
    else:
        installed = await asyncio.to_thread(lambda: {eid for eid in safe_engines if _find_engine_path(eid)})
        choice = select_node_model(local_data.get("models", []), hardware, installed, running, [], str(cfg.get("node_onboarding_profile") or "balanced"))
    if not choice:
        result = {"ok": True, "action": "no_compatible_model", "hardware": hardware}
    elif choice["action"] == "start_engine":
        engine = str(choice["engine"])
        model_path = str(choice["model_path"])
        cfg = load_config()
        cfg["llama_model" if engine == "llama-server" else "mlx_lm_model"] = model_path
        cfg["node_auto_selected_engine"] = engine
        cfg["node_auto_selected_model"] = model_path
        save_config(cfg)
        try:
            started = await engine_start(engine)
            result = {"ok": True, "action": "started", "engine": engine, "model": model_path, "engine_result": started}
        except Exception as exc:
            result = {"ok": False, "action": "start_failed", "engine": engine, "model": model_path, "error": str(exc)}
    else:
        cfg["node_auto_selected_engine"] = str(choice.get("engine") or "")
        cfg["node_auto_selected_model"] = str(choice.get("model") or "")
        save_config(cfg)
        result = {"ok": True, **choice}
    _NODE_SELECTION_STATE["last_result"] = result
    _NODE_SELECTION_STATE["last_error"] = str(result.get("error") or "")
    return result


class OnboardingProfileRequest(BaseModel):
    profile: str


class OnboardingPrepareRequest(BaseModel):
    engine: str
    model_path: str


@app.get("/api/onboarding/status")
async def onboarding_status(profile: str = "balanced") -> dict[str, Any]:
    if profile not in {"speed", "balanced", "accuracy"}:
        profile = "balanced"
    cfg = load_config()
    dl_dir = Path(str(cfg.get("download_dir") or _default_download_dir()))
    hardware, local_data, live_data = await asyncio.gather(
        asyncio.to_thread(_detect_hw_profile, dl_dir),
        asyncio.to_thread(scan_local_models, cfg),
        models(),
    )
    try:
        disk_root = dl_dir if dl_dir.exists() else dl_dir.parent
        hardware["disk_free_gb"] = round(shutil.disk_usage(disk_root).free / (1024 ** 3), 1)
    except OSError:
        hardware["disk_free_gb"] = 0.0
    loaded = [
        {"id": model_id, "formula": endpoint.get("formula", ""), "loaded": True}
        for endpoint in (live_data.get("endpoints") or [])
        for model_id in (endpoint.get("loaded_models") or [])
    ]
    safe_engines = {"llama-server", "mlx-lm"}
    wizard_models = [m for m in local_data.get("models", []) if str(m.get("ext") or "").lower() == ".gguf"]
    active_engines = await asyncio.to_thread(_active_inference_engines)
    recommendation = (
        select_node_model(wizard_models, hardware, {"llama-server"}, set(), loaded, profile)
        if loaded else ({"action": "keep_running", "engine": sorted(active_engines)[0], "model": "", "model_path": ""} if active_engines else select_node_model(wizard_models, hardware, {"llama-server"}, set(), [], profile))
    )
    installed = await asyncio.to_thread(lambda: {eid for eid in safe_engines if _find_engine_path(eid)})
    return {
        "ok": True,
        "profile": profile,
        "hardware": hardware,
        "models": wizard_models,
        "recommendation": recommendation,
        "prepare": next(reversed(_ONBOARDING_PREPARES.values()), None) if _ONBOARDING_PREPARES else None,
        "installed_engines": sorted(installed),
        "download_dir": str(dl_dir),
        "downloads": [_serialize_download(x) for x in _downloads.values()],
    }


@app.post("/api/onboarding/profile")
async def onboarding_set_profile(req: OnboardingProfileRequest) -> dict[str, Any]:
    if req.profile not in {"speed", "balanced", "accuracy"}:
        raise HTTPException(status_code=400, detail="Perfil inválido.")
    cfg = load_config()
    cfg["node_onboarding_profile"] = req.profile
    save_config(cfg)
    return {"ok": True, "profile": req.profile}


async def _onboarding_prepare_worker(job_id: str) -> None:
    job = _ONBOARDING_PREPARES[job_id]
    engine = job["engine"]
    model_path = job["model_path"]
    try:
        active_engines = await asyncio.to_thread(_active_inference_engines)
        if "wizza" in active_engines or active_engines and engine not in active_engines:
            job.update(status="error", action="resource_busy", error=f"Hay motores activos ({', '.join(sorted(active_engines))}); se conservan sin cambios.", updated_at=time.time())
            return
        job["status"] = "installing_engine" if not _find_engine_path(engine) else "preparing"
        if not _find_engine_path(engine):
            install_status = _install_jobs.get(engine, {}).get("status")
            if install_status not in {"queued", "installing"}:
                await engine_install(engine)
            deadline = time.monotonic() + 1800
            while time.monotonic() < deadline and not _find_engine_path(engine):
                install_status = _install_jobs.get(engine, {}).get("status")
                if install_status == "error":
                    raise RuntimeError(f"Falló la instalación de {engine}.")
                await asyncio.sleep(2)
            if not _find_engine_path(engine):
                raise TimeoutError(f"La instalación de {engine} sigue pendiente.")
        if _engine_running_procs(engine):
            job.update(status="ready", action="kept_running", message="El motor ya estaba activo; no se reinició ni se cambió su modelo.", updated_at=time.time())
            return
        cfg = load_config()
        cfg["llama_model"] = model_path
        cfg["node_auto_selected_engine"] = engine
        cfg["node_auto_selected_model"] = model_path
        save_config(cfg)
        job["status"] = "launching"
        launch = await engine_start(engine)
        job.update(status="ready", launch=launch, updated_at=time.time())
    except Exception as exc:
        job.update(status="error", error=str(exc), updated_at=time.time())


@app.post("/api/onboarding/prepare")
async def onboarding_prepare(req: OnboardingPrepareRequest) -> dict[str, Any]:
    engine = req.engine.strip().lower()
    model_path = str(Path(req.model_path).resolve())
    if engine != "llama-server":
        raise HTTPException(status_code=400, detail="El asistente prepara modelos GGUF con llama-server; Wizza no se inicia ni se reinicia.")
    if Path(model_path).suffix.lower() != ".gguf":
        raise HTTPException(status_code=400, detail="El asistente requiere un archivo GGUF.")
    cfg = load_config()
    local = await asyncio.to_thread(scan_local_models, cfg)
    allowed = next((m for m in local.get("models", []) if str(Path(str(m.get("path") or "")).resolve()) == model_path and m.get("loadable") and str(m.get("ext") or "").lower() == ".gguf"), None)
    if allowed is None:
        raise HTTPException(status_code=400, detail="El modelo debe ser un archivo GGUF completo dentro de tus rutas locales.")
    hardware = await asyncio.to_thread(_detect_hw_profile, Path(str(cfg.get("download_dir") or _default_download_dir())))
    fit = _evaluate_model_fit({**allowed, "formula": "llama-server"}, hardware)
    if not fit.get("recommended"):
        raise HTTPException(status_code=400, detail=str(fit.get("reason") or "El modelo no cabe en este equipo."))
    active_engines = await asyncio.to_thread(_active_inference_engines)
    if "wizza" in active_engines or active_engines and engine not in active_engines:
        raise HTTPException(status_code=409, detail=f"Resource busy: active engine(s) {', '.join(sorted(active_engines))}; no se instalará ni iniciará otro motor.")
    job_id = uuid.uuid4().hex[:12]
    job = {"id": job_id, "status": "queued", "engine": engine, "model_path": model_path, "created_at": time.time()}
    _ONBOARDING_PREPARES[job_id] = job
    _ONBOARDING_PREPARE_TASKS[job_id] = asyncio.create_task(_onboarding_prepare_worker(job_id))
    return {"ok": True, "action": "prepare_started", "job": dict(job)}


class QuickLoadRequest(BaseModel):
    repo: str
    hf_path: str
    filename: str
    url: str
    expected_size: int
    engine: str = "llama-server"


_QUICK_LOADS: dict[str, dict[str, Any]] = {}
_QUICK_LOAD_TASKS: dict[str, asyncio.Task[Any]] = {}


_SCOUT_LOCK = asyncio.Lock()
_SCOUT_TASK: asyncio.Task[Any] | None = None


@app.get("/api/scout")
async def api_scout(refresh: bool = False) -> dict[str, Any]:
    cfg = load_config()
    profile = str(cfg.get("node_onboarding_profile") or "balanced")
    dl_dir = Path(str(cfg.get("download_dir") or _default_download_dir()))
    hw = await asyncio.to_thread(_detect_hw_profile, dl_dir)
    installed = await asyncio.to_thread(lambda: {eid for eid in {"llama-server"} if _find_engine_path(eid)})
    async with _SCOUT_LOCK:
        return await scout_models(hw, installed, DB_DIR / "model_scout_cache.json", profile=profile, refresh=refresh)


async def _model_scout_loop() -> None:
    # Metadata only, sequential requests, at most one scheduled refresh per six hours.
    await asyncio.sleep(30)
    while True:
        try:
            if load_config().get("model_scout_enabled", True):
                await api_scout()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _log_gpu("warn", "model_scout", f"Metadata refresh failed: {type(exc).__name__}")
        await asyncio.sleep(6 * 60 * 60)


@app.on_event("startup")
async def _startup_model_scout() -> None:
    global _SCOUT_TASK
    _SCOUT_TASK = asyncio.create_task(_model_scout_loop())


@app.on_event("shutdown")
async def _shutdown_model_scout() -> None:
    if _SCOUT_TASK is not None:
        _SCOUT_TASK.cancel()
        await asyncio.gather(_SCOUT_TASK, return_exceptions=True)


async def _quick_load_worker(job_id: str) -> None:
    job = _QUICK_LOADS[job_id]
    try:
        model_path = str(job.get("local_model_path") or "")
        if not model_path:
            job["status"] = "downloading"
            deadline = time.monotonic() + 24 * 60 * 60
            while time.monotonic() < deadline:
                item = _downloads.get(job["download_id"])
                if item is None:
                    raise RuntimeError("Descarga no encontrada.")
                job["download"] = _serialize_download(item)
                if item.get("status") == "completed":
                    break
                if item.get("status") in {"error", "paused", "cancelled"}:
                    raise RuntimeError(str(item.get("error") or f"Descarga {item.get('status')}"))
                await asyncio.sleep(1)
            else:
                raise TimeoutError("Tiempo de espera agotado para la descarga.")
            model_path = str(item.get("dest_path") or "")
        if not model_path or not Path(model_path).is_file():
            raise RuntimeError("La descarga terminó, pero el archivo no aparece en disco.")
        job.update(status="preparing", model_path=model_path)
        active_engines = await asyncio.to_thread(_active_inference_engines)
        if "wizza" in active_engines or active_engines and "llama-server" not in active_engines:
            raise RuntimeError(f"Resource busy: active engine(s) {', '.join(sorted(active_engines))}; no se instalará ni iniciará llama-server.")
        if not _find_engine_path("llama-server"):
            if _install_jobs.get("llama-server", {}).get("status") not in {"queued", "installing"}:
                await engine_install("llama-server")
            install_deadline = time.monotonic() + 1800
            while time.monotonic() < install_deadline and not _find_engine_path("llama-server"):
                install_status = _install_jobs.get("llama-server", {}).get("status")
                if install_status == "error":
                    raise RuntimeError("No se pudo instalar llama-server.")
                await asyncio.sleep(2)
            if not _find_engine_path("llama-server"):
                raise TimeoutError("La instalación de llama-server sigue pendiente.")
        model_result = await load_model_action(ModelLoadRequest(formula="llama-server", model=Path(model_path).stem, model_path=model_path))
        job.update(status="syncing", launch=model_result)
        sync_results: dict[str, Any] = {}
        for name, sync_fn in (("hermes", sync_hermes_models), ("pi", sync_pi_models)):
            try:
                sync_results[name] = await sync_fn(PiSyncRequest())
            except Exception as exc:
                sync_results[name] = {"ok": False, "error": str(exc)}
        job.update(status="completed", sync=sync_results, updated_at=time.time())
    except Exception as exc:
        job.update(status="error", error=str(exc), updated_at=time.time())


@app.post("/api/quick-load")
async def api_quick_load(req: QuickLoadRequest) -> dict[str, Any]:
    repo = req.repo.strip().strip("/")
    hf_path = req.hf_path.strip().lstrip("/")
    filename = Path(req.filename.strip()).name
    parsed_url = urlparse(req.url.strip())
    try:
        parsed_port = parsed_url.port
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid download URL port")
    if req.engine != "llama-server":
        raise HTTPException(status_code=400, detail="Quick Load currently supports llama-server only.")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        raise HTTPException(status_code=400, detail="Repositorio HF inválido.")
    if not hf_path or ".." in Path(hf_path).parts or Path(hf_path).name != filename or not filename.lower().endswith(".gguf"):
        raise HTTPException(status_code=400, detail="El archivo debe ser un GGUF válido del repositorio.")
    parsed_path = unquote(parsed_url.path)
    expected_prefix = f"/{repo}/resolve/"
    if (parsed_url.scheme != "https" or parsed_url.hostname != "huggingface.co"
            or parsed_url.username or parsed_url.password or parsed_port not in (None, 443)):
        raise HTTPException(status_code=400, detail="Quick Load solo acepta descargas HTTPS de Hugging Face.")
    if not parsed_path.startswith(expected_prefix) or not parsed_path.endswith("/" + hf_path):
        raise HTTPException(status_code=400, detail="La URL no coincide con el repositorio y archivo indicados.")
    if req.expected_size <= 0:
        raise HTTPException(status_code=400, detail="Falta el tamaño del archivo para validar que cabe en este equipo.")
    cfg = load_config()
    hw = await asyncio.to_thread(_detect_hw_profile, Path(str(cfg.get("download_dir") or _default_download_dir())))
    fit = _evaluate_model_fit({"repo": repo, "filename": filename, "size_bytes": req.expected_size, "formula": "llama-server"}, hw)
    if not fit.get("recommended"):
        raise HTTPException(status_code=400, detail=str(fit.get("reason") or "El modelo no cabe en este equipo."))
    active_engines = await asyncio.to_thread(_active_inference_engines)
    if "wizza" in active_engines or active_engines and "llama-server" not in active_engines:
        raise HTTPException(status_code=409, detail=f"Resource busy: active engine(s) {', '.join(sorted(active_engines))}; no se instalará ni iniciará llama-server.")
    for existing in _QUICK_LOADS.values():
        if existing.get("repo") == repo and existing.get("filename") == filename and existing.get("status") in {"queued", "downloading", "preparing", "syncing"}:
            return {"ok": True, "job": dict(existing), "download": dict(existing.get("download") or {})}
    dest_dir = Path(str(cfg.get("download_dir") or _default_download_dir())) / repo.replace("/", "__")
    existing_path = dest_dir / filename
    local_model_path = ""
    download_result: dict[str, Any] = {"download": {"status": "completed", "dest_path": str(existing_path)}}
    if existing_path.is_file() and abs(existing_path.stat().st_size - req.expected_size) <= max(2 * 1024**2, int(req.expected_size * 0.02)):
        local_model_path = str(existing_path.resolve())
    else:
        download_result = await start_download(DownloadStartRequest(
            url=req.url.strip(), filename=filename, repo=repo, hf_path=hf_path,
            expected_size=req.expected_size, mode="auto",
        ))
    dl = download_result.get("download") or {}
    dl_id = str(dl.get("id") or "")
    if not local_model_path and not dl_id:
        raise HTTPException(status_code=500, detail="El gestor de descargas no devolvió un identificador.")
    job_id = uuid.uuid4().hex[:12]
    _QUICK_LOADS[job_id] = {
        "id": job_id, "status": "queued", "download_id": dl_id,
        "local_model_path": local_model_path,
        "repo": repo, "filename": filename, "engine": "llama-server", "created_at": time.time(),
    }
    _QUICK_LOAD_TASKS[job_id] = asyncio.create_task(_quick_load_worker(job_id))
    return {"ok": True, "job": dict(_QUICK_LOADS[job_id]), "download": dl}


@app.get("/api/quick-load/{job_id}")
async def api_quick_load_status(job_id: str) -> dict[str, Any]:
    job = _QUICK_LOADS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Quick Load no encontrado.")
    return {"ok": True, "job": dict(job)}


@app.get("/api/node/model-selection")
async def get_node_model_selection() -> dict[str, Any]:
    cfg = load_config()
    dl_dir = Path(str(cfg.get("download_dir") or _default_download_dir()))
    hardware = await asyncio.to_thread(_detect_hw_profile, dl_dir)
    return {
        "ok": True,
        "enabled": bool(cfg.get("node_auto_model_selection", True)),
        "engine": str(cfg.get("node_auto_selected_engine") or ""),
        "model": str(cfg.get("node_auto_selected_model") or ""),
        "last_result": _NODE_SELECTION_STATE.get("last_result"),
        "last_error": _NODE_SELECTION_STATE.get("last_error", ""),
        "hardware": hardware,
    }


@app.post("/api/node/model-selection/run")
async def run_node_model_selection() -> dict[str, Any]:
    return await _run_node_auto_selection()


async def _node_selection_on_hub_join_loop() -> None:
    while True:
        try:
            status = str(_CENTRAL_HUB_CLIENT.snapshot().get("hub_status") or "disconnected")
            mode = _get_swarm_mode_cfg().get("swarm_mode")
            if mode != "hub":
                _NODE_SELECTION_STATE["last_status"] = ""
            elif status == "connected" and _NODE_SELECTION_STATE.get("last_status") != "connected":
                _NODE_SELECTION_STATE["last_status"] = "connected"
                await _run_node_auto_selection()
            else:
                _NODE_SELECTION_STATE["last_status"] = status
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _NODE_SELECTION_STATE["last_error"] = str(exc)
        await asyncio.sleep(2)


@app.on_event("startup")
async def _startup_node_model_selection() -> None:
    asyncio.create_task(_node_selection_on_hub_join_loop())


@app.on_event("startup")
async def _startup_central_hub_client() -> None:
    _CENTRAL_HUB_CLIENT.restart()


@app.get("/api/swarm/mode")
async def get_swarm_mode() -> dict[str, Any]:
    sm = _get_swarm_mode_cfg()
    return {
        "ok": True,
        "swarm_mode": sm["swarm_mode"],
        "central_hub_url": sm["central_hub_url"],
        "has_token": bool(sm["central_hub_token"]),
        "central_hub_inference_enabled": sm["central_hub_inference_enabled"],
        "branch_mode": sm["swarm_mode"] == "hub",
        **_CENTRAL_HUB_CLIENT.snapshot(),
    }


@app.post("/api/swarm/mode")
async def set_swarm_mode(req: Request) -> dict[str, Any]:
    if not _is_local_request(req):
        raise HTTPException(status_code=403, detail="Solo disponible desde localhost.")
    body = await req.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="JSON inválido.")
    mode = str(body.get("swarm_mode") or "adhoc").strip().lower()
    if mode not in _SWARM_MODES:
        raise HTTPException(status_code=400, detail="swarm_mode inválido (usa standalone, adhoc o hub).")
    cfg = load_config()
    cfg["swarm_mode"] = mode
    if "central_hub_url" in body:
        cfg["central_hub_url"] = str(body.get("central_hub_url") or "").strip()
    if "central_hub_token" in body and body.get("central_hub_token") is not None:
        cfg["central_hub_token"] = str(body.get("central_hub_token") or "").strip()
    if "central_hub_inference_enabled" in body:
        if not isinstance(body["central_hub_inference_enabled"], bool):
            raise HTTPException(status_code=400, detail="central_hub_inference_enabled debe ser booleano.")
        cfg["central_hub_inference_enabled"] = body["central_hub_inference_enabled"]
    save_config(cfg)
    _CENTRAL_HUB_CLIENT.restart()
    return {
        "ok": True,
        "swarm_mode": mode,
        "central_hub_url": cfg.get("central_hub_url", ""),
        "has_token": bool(cfg.get("central_hub_token")),
        "central_hub_inference_enabled": bool(cfg.get("central_hub_inference_enabled", True)),
        "branch_mode": mode == "hub",
        **_CENTRAL_HUB_CLIENT.snapshot(),
    }


@app.get("/api/swarm/status")
async def swarm_status() -> dict[str, Any]:
    peers = swarm.list_peers()
    live = await asyncio.gather(*(swarm.peer_live(p) for p in peers))
    paired = [{**_public_peer(p), "live": lv} for p, lv in zip(peers, live)]
    return {
        "self": swarm.self_info(),
        "pin_active": True,
        "discovered_peers": swarm.discovered_peers(),
        "paired_peers": paired,
    }


@app.get("/api/swarm/pin")
async def swarm_pin(req: Request) -> dict[str, Any]:
    if not _is_local_request(req):
        raise HTTPException(status_code=403, detail="El PIN solo es visible en el equipo servidor.")
    return swarm.pairing.snapshot()


@app.post("/api/swarm/pin/rotate")
async def swarm_pin_rotate(req: Request) -> dict[str, Any]:
    if not _is_local_request(req):
        raise HTTPException(status_code=403, detail="El PIN solo es visible en el equipo servidor.")
    return swarm.pairing.rotate()


class SwarmPairAccept(BaseModel):
    code: str = ""
    peer_id: str = ""
    peer_name: str = ""
    peer_os: str = ""
    peer_base_url: str = ""


@app.post("/api/swarm/pair/accept")
async def swarm_pair_accept(req: SwarmPairAccept) -> JSONResponse:
    peer_id = req.peer_id.strip()
    peer_url = req.peer_base_url.strip().rstrip("/")
    if not peer_id or not re.match(r"^https?://", peer_url, re.IGNORECASE):
        return JSONResponse(status_code=400, content={"ok": False, "error": "peer_id o peer_base_url inválido."})
    status, payload = swarm.pairing.attempt(req.code)
    if status != 200:
        return JSONResponse(status_code=status, content=payload)
    # Guardamos el peer con el token compartido que acabamos de generar.
    swarm.add_peer({
        "id": peer_id, "name": req.peer_name.strip() or peer_id, "os": req.peer_os.strip(),
        "base_url": peer_url, "token": payload["token"],
        "paired_at": time.time(), "enabled": True,
    })
    me = swarm.self_info()
    _log_gpu("info", "swarm_pair", f"Peer '{req.peer_name}' ({peer_url}) emparejado")
    return JSONResponse(status_code=200, content={
        "ok": True, "token": payload["token"],
        "node": {"id": me["id"], "name": me["name"], "os": me["os"]},
    })


class SwarmPairInitiate(BaseModel):
    target_url: str
    code: str


@app.post("/api/swarm/pair/initiate")
async def swarm_pair_initiate(req: SwarmPairInitiate, http_req: Request) -> Any:
    if not _is_local_request(http_req):
        raise HTTPException(status_code=403, detail="Solo disponible desde localhost.")
    me = swarm.self_info()
    target = req.target_url.strip().rstrip("/")
    if not re.match(r"^https?://", target, re.IGNORECASE):
        raise HTTPException(status_code=400, detail="target_url debe empezar por http:// o https://.")
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.post(f"{target}/api/swarm/pair/accept", json={
                "code": req.code, "peer_id": me["id"], "peer_name": me["name"],
                "peer_os": me["os"], "peer_base_url": swarm.lan_base_url(),
            })
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"No se pudo contactar {target}: {exc}")
    body = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {"error": resp.text[:200]}
    if resp.status_code != 200:
        return JSONResponse(status_code=resp.status_code, content=body)
    # Guardamos el peer remoto con el token que nos devolvió (mismo secreto compartido).
    swarm.add_peer({
        "id": (body.get("node") or {}).get("id", ""), "name": (body.get("node") or {}).get("name", ""),
        "os": (body.get("node") or {}).get("os", ""), "base_url": target,
        "token": body.get("token", ""), "paired_at": time.time(), "enabled": True,
    })
    _log_gpu("info", "swarm_pair", f"Peer emparejado en {target}")
    return {"ok": True, "node": body.get("node"), "peers": [_public_peer(p) for p in swarm.list_peers()]}


@app.delete("/api/swarm/peers/{peer_id}")
async def swarm_peer_delete(peer_id: str, http_req: Request) -> dict[str, Any]:
    if not _is_local_request(http_req):
        raise HTTPException(status_code=403, detail="Solo disponible desde localhost.")
    removed = swarm.remove_peer(peer_id)
    return {"ok": removed, "peers": [_public_peer(p) for p in swarm.list_peers()]}


@app.get("/api/swarm/info")
async def swarm_info(req: Request) -> dict[str, Any]:
    auth = req.headers.get("authorization", "")
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    if not swarm.verify_token(token):
        raise HTTPException(status_code=403, detail="Token de peer inválido")
    me = swarm.self_info()
    snap = await _swarm_local_snapshot()
    models = snap["models"]
    gpu = snap["gpu"]
    cfg = load_config()
    return {
        "id": me["id"],
        "name": me["name"],
        "os": me["os"],
        "online": True,
        "mac": swarm.get_local_mac(),
        "allow_remote_control": bool(cfg.get("allow_remote_control", False)),
        "models": models,
        "gpu": gpu,
    }


_SWARM_CONTROL_ACTIONS = frozenset({"status", "sleep", "restart_hub", "update_hub", "start_engine", "stop_engine"})


class SwarmControlRequest(BaseModel):
    action: str
    engine_id: str = ""


class SwarmWakeRequest(BaseModel):
    mac: str = ""
    broadcast: str = "255.255.255.255"
    port: int = 9


@app.post("/api/swarm/control")
async def swarm_control_inbound(payload: SwarmControlRequest, req: Request) -> dict[str, Any]:
    """Allowlisted remote management endpoint (strictly separate from /v1 inference).

    Requires a valid paired peer token AND explicit local opt-in (`allow_remote_control: true`).
    """
    auth = req.headers.get("authorization", "")
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    if not swarm.verify_token(token):
        raise HTTPException(status_code=403, detail="Token de peer inválido")
    action = (payload.action or "").strip().lower()
    if action not in _SWARM_CONTROL_ACTIONS:
        raise HTTPException(status_code=400, detail=f"Acción no permitida: {action}")
    cfg = load_config()
    if action != "status" and not bool(cfg.get("allow_remote_control", False)):
        raise HTTPException(
            status_code=403,
            detail="Control remoto desactivado en este nodo (activa 'allow_remote_control': true en config/config.json).",
        )
    if action == "status":
        me = swarm.self_info()
        return {"ok": True, "node": me, "mac": swarm.get_local_mac(), "allow_remote_control": bool(cfg.get("allow_remote_control", False))}
    if action == "sleep":
        _log_gpu("warn", "swarm_control", "Suspensión solicitada por peer autorizado")
        return await asyncio.to_thread(_os.sleep)
    if action == "restart_hub":
        _log_gpu("info", "swarm_control", "Reinicio de SlickHub solicitado por peer autorizado")
        return _os.restart_hub(os.getpid(), _get_hub_port(), BASE_DIR, sys.executable, host=_get_hub_host())
    if action == "update_hub":
        def _git_update() -> dict[str, Any]:
            r = subprocess.run(["git", "pull", "--ff-only"], cwd=str(BASE_DIR), capture_output=True, text=True, timeout=60)
            if r.returncode != 0:
                raise RuntimeError((r.stderr or r.stdout or "git pull falló").strip())
            return {"ok": True, "action": "update_hub", "output": (r.stdout or "").strip()}
        res = await asyncio.to_thread(_git_update)
        _log_gpu("info", "swarm_control", "Actualización git pull --ff-only completada por peer autorizado")
        return res
    if action in ("start_engine", "stop_engine"):
        eid = (payload.engine_id or "").strip()
        if not eid:
            raise HTTPException(status_code=400, detail="engine_id requerido")
        if action == "start_engine":
            return await start_engine(eid)
        return await stop_engine(eid)
    raise HTTPException(status_code=400, detail=f"Acción no soportada: {action}")


@app.post("/api/swarm/peers/{peer_id}/wake")
async def swarm_peer_wake(peer_id: str, http_req: Request, payload: SwarmWakeRequest | None = None) -> dict[str, Any]:
    if not _is_local_request(http_req):
        raise HTTPException(status_code=403, detail="Solo disponible desde localhost.")
    peer = next((p for p in swarm.list_peers() if p.get("id") == peer_id), None)
    if not peer:
        raise HTTPException(status_code=404, detail="Peer no encontrado.")
    req = payload or SwarmWakeRequest()
    mac = (req.mac or str(peer.get("mac") or "")).strip()
    if not mac:
        raise HTTPException(status_code=400, detail="Este peer no tiene dirección MAC registrada. Envíala en 'mac'.")
    try:
        res = swarm.send_wol(mac, broadcast=req.broadcast, port=req.port)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if req.mac:
        swarm.update_peer(peer_id, {"mac": res["mac"]})
    _log_gpu("info", "swarm_wol", f"Magic Packet enviado a {peer.get('name')} ({res['mac']})")
    return res


@app.post("/api/swarm/peers/{peer_id}/control")
async def swarm_peer_control(peer_id: str, payload: SwarmControlRequest, http_req: Request) -> dict[str, Any]:
    if not _is_local_request(http_req):
        raise HTTPException(status_code=403, detail="Solo disponible desde localhost.")
    peer = next((p for p in swarm.list_peers() if p.get("id") == peer_id), None)
    if not peer:
        raise HTTPException(status_code=404, detail="Peer no encontrado.")
    action = (payload.action or "").strip().lower()
    if action not in _SWARM_CONTROL_ACTIONS:
        raise HTTPException(status_code=400, detail=f"Acción no permitida: {action}")
    url = str(peer.get("base_url") or peer.get("url") or "").rstrip("/") + "/api/swarm/control"
    token = str(peer.get("token") or "")
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            r = await client.post(
                url,
                headers={"Authorization": f"Bearer {token}"},
                json={"action": action, "engine_id": payload.engine_id},
            )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"No se pudo contactar con {peer.get('name')}: {exc}")
    if r.status_code >= 400:
        detail = r.text[:300]
        try:
            detail = r.json().get("detail", detail)
        except Exception:
            pass
        raise HTTPException(status_code=r.status_code, detail=detail)
    return r.json()


_SWARM_MODELS_CACHE: dict[str, Any] = {"ts": 0.0, "items": []}


def _allowed_model_roots(cfg: dict[str, Any]) -> list[Path]:
    roots: list[Path] = []
    dl_dir = str(cfg.get("download_dir") or "").strip()
    if dl_dir:
        roots.append(Path(dl_dir).resolve())
    for p in cfg.get("scan_paths") or []:
        if str(p).strip():
            roots.append(Path(str(p).strip()).resolve())
    return roots


@app.get("/api/swarm/models")
async def swarm_list_models(req: Request) -> dict[str, Any]:
    auth = req.headers.get("authorization", "")
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    if not swarm.verify_token(token):
        raise HTTPException(status_code=403, detail="Token de peer inválido")
    me = swarm.self_info()
    cfg = load_config()
    scanned = await asyncio.to_thread(scan_local_models, cfg)
    out: list[dict[str, Any]] = []
    for m in scanned.get("models") or []:
        p = Path(str(m.get("path") or ""))
        parent_name = p.parent.name
        repo_hint = parent_name.replace("__", "/") if "__" in parent_name else ""
        out.append({
            "name": m.get("name") or p.name,
            "path": str(p),
            "ext": m.get("ext") or p.suffix.lower(),
            "size_bytes": int(m.get("size_bytes") or 0),
            "size_human": m.get("size_human") or "",
            "repo_hint": repo_hint,
        })
    return {"peer_id": me["id"], "peer_name": me["name"], "models": out}


@app.get("/api/swarm/models/file")
async def swarm_download_model_file(req: Request, path: str = Query(..., min_length=1)) -> FileResponse:
    auth = req.headers.get("authorization", "")
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    if not swarm.verify_token(token):
        raise HTTPException(status_code=403, detail="Token de peer inválido")
    cfg = load_config()
    target = Path(path).resolve()
    allowed = _allowed_model_roots(cfg)
    if not target.is_file() or not any(r in target.parents for r in allowed):
        raise HTTPException(status_code=404, detail="Modelo no encontrado en las rutas compartidas.")
    return FileResponse(path=str(target), filename=target.name)


async def _fetch_swarm_models_index(force: bool = False) -> list[dict[str, Any]]:
    now = time.time()
    if not force and (now - float(_SWARM_MODELS_CACHE.get("ts") or 0.0)) < 15.0:
        return list(_SWARM_MODELS_CACHE.get("items") or [])
    peers = swarm.list_peers()
    if not peers:
        _SWARM_MODELS_CACHE.update({"ts": now, "items": []})
        return []
    items: list[dict[str, Any]] = []
    async with httpx.AsyncClient(timeout=2.5) as client:
        async def _query_peer(peer: dict[str, Any]) -> None:
            url = str(peer.get("url") or "").rstrip("/")
            tok = str(peer.get("token") or "")
            if not url or not tok:
                return
            try:
                r = await client.get(f"{url}/api/swarm/models", headers={"Authorization": f"Bearer {tok}"})
                if r.status_code != 200:
                    return
                data = r.json()
                for m in data.get("models") or []:
                    items.append({
                        "peer_id": peer.get("id"),
                        "peer_name": data.get("peer_name") or peer.get("name") or url,
                        "peer_url": url,
                        "name": m.get("name") or "",
                        "path": m.get("path") or "",
                        "ext": m.get("ext") or "",
                        "size_bytes": int(m.get("size_bytes") or 0),
                        "size_human": m.get("size_human") or "",
                        "repo_hint": m.get("repo_hint") or "",
                    })
            except Exception:
                return
        await asyncio.gather(*(_query_peer(p) for p in peers))
    _SWARM_MODELS_CACHE.update({"ts": now, "items": items})
    return items


@app.get("/api/swarm/models/peers")
async def swarm_peers_models(force: bool = False) -> dict[str, Any]:
    items = await _fetch_swarm_models_index(force=force)
    return {"ok": True, "items": items}


class SwarmModelDownloadRequest(BaseModel):
    peer_id: str
    path: str
    filename: str = ""
    repo: str = ""
    expected_size: int = 0


@app.post("/api/swarm/models/download")
async def swarm_model_download(req: SwarmModelDownloadRequest) -> dict[str, Any]:
    peer = next((p for p in swarm.list_peers() if p.get("id") == req.peer_id), None)
    if not peer:
        raise HTTPException(status_code=404, detail="Peer de Swarm no encontrado.")
    import urllib.parse
    peer_url = str(peer.get("url") or "").rstrip("/")
    dl_url = f"{peer_url}/api/swarm/models/file?path={urllib.parse.quote(req.path)}"
    cfg = load_config()
    dest_dir = Path((cfg.get("download_dir") or "D:\\AI\\models").strip())
    fname = _safe_filename(req.filename or Path(req.path).name)
    if req.repo:
        dest_dir = dest_dir / req.repo.replace("/", "__")
    dest_path = dest_dir / fname
    part_path = dest_dir / (fname + ".part")
    dl_id = f"swarm_{int(time.time()*1000)}_{len(_downloads)}"
    item = {
        "id": dl_id,
        "filename": fname,
        "hf_path": fname,
        "repo": req.repo,
        "url": dl_url,
        "auth_bearer": str(peer.get("token") or ""),
        "dest_path": str(dest_path),
        "part_path": str(part_path),
        "total_bytes": int(req.expected_size or 0),
        "downloaded_bytes": 0,
        "http_bytes": 0,
        "torrent_bytes": 0,
        "speed_mbs": 0.0,
        "eta_s": None,
        "connections": 1,
        "sources": f"Swarm: {peer.get('name') or peer_url}",
        "mode": "http",
        "auto_fallback": False,
        "status": "queued",
        "error": None,
        "created_at": time.time(),
    }
    _downloads[dl_id] = item
    save_downloads()
    _pump_download_queue()
    return {"ok": True, "download": _serialize_download(item)}


# ==================== Live WebSocket Stream (/ws) ====================
_ws_clients: set[WebSocket] = set()


async def _build_ws_snapshot() -> dict[str, Any]:
    tel, dls = await asyncio.gather(telemetry(), list_downloads(), return_exceptions=True)
    return {
        "type": "snapshot",
        "telemetry": None if isinstance(tel, Exception) else tel,
        "downloads": None if isinstance(dls, Exception) else dls,
    }


async def _ws_broadcast_loop() -> None:
    while True:
        await asyncio.sleep(2.5)
        if not _ws_clients:
            continue
        try:
            payload = await _build_ws_snapshot()
        except Exception:
            continue
        dead: list[WebSocket] = []
        for ws in list(_ws_clients):
            try:
                await ws.send_json(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            _ws_clients.discard(ws)


@app.on_event("startup")
async def _startup_ws_broadcaster() -> None:
    asyncio.create_task(_ws_broadcast_loop())


@app.websocket("/ws")
async def live_ws(ws: WebSocket) -> None:
    await ws.accept()
    _ws_clients.add(ws)
    try:
        await ws.send_json(await _build_ws_snapshot())
        while True:
            # Wait for client keepalive/messages until disconnect
            await ws.receive_text()
    except (WebSocketDisconnect, Exception):
        pass
    finally:
        _ws_clients.discard(ws)


@app.on_event("startup")
async def _startup_swarm_beacon() -> None:
    asyncio.create_task(swarm.beacon_main())
    asyncio.create_task(swarm_autosync_loop(_swarm_bridge))


# ==================== Proxy OpenAI-compatible (/v1/*) ====================
# ponytail: sin auth en localhost; desde LAN solo con token de peer emparejado.

def _proxy_allowed(req: Request) -> bool:
    if _is_local_request(req):
        return True

    auth = req.headers.get("authorization", "")
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    return swarm.verify_token(token)


async def _online_endpoints() -> list[dict[str, Any]]:
    cfg = load_config()
    eps = await asyncio.gather(*(probe_endpoint(ep) for ep in cfg.get("endpoints", [])))
    return [ep for ep in eps if ep["online"]]


@app.get("/v1/models")
async def v1_models(req: Request) -> JSONResponse:
    if not _proxy_allowed(req):
        raise HTTPException(status_code=403, detail="Token de peer requerido fuera de localhost.")
    data: list[dict[str, Any]] = []
    for ep in await _online_endpoints():
        for mid in ep["models"]:
            data.append({"id": mid, "object": "model", "owned_by": ep["name"]})
    peers = swarm.list_peers()
    live = await asyncio.gather(*(swarm.peer_live(p) for p in peers))
    for p, lv in zip(peers, live):
        if not lv.get("online"):
            continue
        for m in lv.get("models") or []:
            mid = m.get("id") if isinstance(m, dict) else str(m)
            data.append({"id": f"{p['name']}/{mid}", "object": "model", "owned_by": p["name"]})
    return JSONResponse({"object": "list", "data": data})


_PROXY_TIMEOUT = httpx.Timeout(connect=5.0, read=300.0, write=30.0, pool=10.0)


@app.get("/api/anti-loop/config")
async def get_anti_loop_config() -> dict[str, Any]:
    return {"settings": anti_loop.get_settings(load_config())}


@app.post("/api/anti-loop/config")
async def save_anti_loop_config(req: Request) -> dict[str, Any]:
    if not _is_local_request(req):
        raise HTTPException(status_code=403, detail="Solo disponible desde localhost.")
    body = await req.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="JSON inválido")
    cfg = load_config()
    merged = anti_loop.get_settings({"anti_loop": {**anti_loop.get_settings(cfg), **body}})
    cfg["anti_loop"] = merged
    save_config(cfg)
    return {"ok": True, "settings": merged}


@app.post("/api/anti-loop/simulate")
async def simulate_anti_loop(req: Request) -> dict[str, Any]:
    """Dry-run anti_loop request guards and LoopMonitor with the provided (or saved) settings."""
    try:
        raw = await req.json()
    except Exception:
        raw = {}
    override = raw.get("settings") if isinstance(raw, dict) and isinstance(raw.get("settings"), dict) else None
    cfg = load_config()
    settings = anti_loop.get_settings({"anti_loop": override if override is not None else anti_loop.get_settings(cfg)})

    sample_body = {
        "model": "demo/model",
        "temperature": 0.0,
        "messages": [{"role": "user", "content": "Responde brevemente."}],
    }
    guarded = anti_loop.apply_request_guards(sample_body, settings)
    injected: dict[str, Any] = {}
    for k in ("presence_penalty", "temperature", "chat_template_kwargs"):
        if guarded.get(k) != sample_body.get(k):
            injected[k] = guarded.get(k)
    if len(guarded.get("messages") or []) > len(sample_body["messages"]):
        injected["system_hint"] = True

    # 1) Simulate repetition loop
    rep_mon = anti_loop.LoopMonitor(
        max_thinking_chars=settings["max_thinking_chars"],
        window_chars=settings["loop_window_chars"],
        min_chunk=settings["loop_min_chunk"],
        min_repeats=settings["loop_min_repeats"],
    )
    phrase = (
        "Estoy verificando de nuevo si el archivo de configuración coincide con lo anterior "
        "y voy a revisar otra vez cada parámetro antes de decidir la respuesta final. "
    )
    rep_reason: str | None = None
    rep_chunks = 0
    rep_chars = 0
    for i in range(1, 16):
        rep_chunks = i
        rep_chars += len(phrase)
        rep_reason = rep_mon.feed_content(phrase)
        if rep_reason:
            break

    # 2) Simulate long <think> block
    think_mon = anti_loop.LoopMonitor(
        max_thinking_chars=settings["max_thinking_chars"],
        window_chars=settings["loop_window_chars"],
        min_chunk=settings["loop_min_chunk"],
        min_repeats=settings["loop_min_repeats"],
    )
    think_reason: str | None = None
    think_chars = 0
    think_mon.feed_content("<think>")
    max_probe = max(20, (settings["max_thinking_chars"] // 500) + 5) if settings["max_thinking_chars"] else 20
    for i in range(1, min(max_probe, 200) + 1):
        # Texto único por paso para probar solo el tope de <think> sin disparar repetición
        think_chunk = " ".join(f"p{i}_{j}_{(i * 31 + j * 97) & 0xFFFF:04x}" for j in range(40)) + " "
        think_chars += len(think_chunk)
        think_reason = think_mon.feed_content(think_chunk)
        if think_reason:
            break

    return {
        "ok": True,
        "settings": settings,
        "request_guards": {
            "injected": injected,
            "messages_count": len(guarded.get("messages") or []),
        },
        "repetition_test": {
            "tripped": bool(rep_reason),
            "reason": rep_reason,
            "chunks_sent": rep_chunks,
            "chars_sent": rep_chars,
        },
        "think_budget_test": {
            "tripped": bool(think_reason),
            "reason": think_reason,
            "chars_sent": think_chars,
        },
    }


_CONN_MONITOR = proxy_guard.ConnectionMonitor(maxlen=250)


@app.get("/api/security/config")
async def get_security_config() -> dict[str, Any]:
    return {"settings": proxy_guard.get_settings(load_config()), "defaults": proxy_guard.DEFAULT_BLOCKED_PATTERNS}


@app.post("/api/security/config")
async def save_security_config(req: Request) -> dict[str, Any]:
    if not _is_local_request(req):
        raise HTTPException(status_code=403, detail="Solo disponible desde localhost.")
    body = await req.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="JSON inválido")
    cfg = load_config()
    cur = proxy_guard.get_settings(cfg)
    merged = proxy_guard.get_settings({"proxy_guard": {**cur, **body}})
    cfg["proxy_guard"] = merged
    save_config(cfg)
    return {"ok": True, "settings": merged}


@app.post("/api/security/test")
async def test_security_patterns(req: Request) -> dict[str, Any]:
    body = await req.json()
    text = str(body.get("text") or "") if isinstance(body, dict) else ""
    cfg_pg = proxy_guard.get_settings(load_config())
    patterns = body.get("patterns") if isinstance(body, dict) and isinstance(body.get("patterns"), list) else cfg_pg["patterns"]
    hits = proxy_guard.scan_text(text, [str(p) for p in patterns if str(p).strip()])
    return {"ok": True, "flagged": bool(hits), "mode": cfg_pg["mode"], "matches": hits}


@app.get("/api/security/connections")
async def get_security_connections(req: Request, limit: int = 100) -> dict[str, Any]:
    if not _is_local_request(req):
        raise HTTPException(status_code=403, detail="Solo disponible desde localhost.")
    return _CONN_MONITOR.snapshot(limit=limit)


def _persist_security_event(
    *,
    ts: float | None = None,
    ip: str,
    method: str,
    path: str,
    model: str = "",
    status: int = 200,
    action: str,
    matches: list[dict[str, str]] | None = None,
    snippet: str = "",
    note: str = "",
) -> None:
    if action not in ("flag", "block"):
        return
    try:
        hit_list = list(matches or [])
        snip = str(snippet or (hit_list[0].get("snippet") if hit_list else "") or "")[:400]
        with _telemetry_conn() as conn:
            conn.execute(
                """INSERT INTO security_events
                   (ts, ip, method, path, model, status, action, matches_json, snippet, note)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    float(ts or time.time()),
                    str(ip or "unknown"),
                    str(method or "POST").upper(),
                    str(path or ""),
                    str(model or ""),
                    int(status),
                    str(action),
                    json.dumps(hit_list, ensure_ascii=False),
                    snip,
                    str(note or "")[:200],
                ),
            )
    except Exception:
        pass


@app.get("/api/security/history")
async def get_security_history(req: Request, limit: int = 100) -> dict[str, Any]:
    if not _is_local_request(req):
        raise HTTPException(status_code=403, detail="Solo disponible desde localhost.")
    lim = max(1, min(500, int(limit or 100)))
    events: list[dict[str, Any]] = []
    with _telemetry_conn() as conn:
        rows = conn.execute(
            """SELECT id, ts, ip, method, path, model, status, action, matches_json, snippet, note
               FROM security_events ORDER BY ts DESC, id DESC LIMIT ?""",
            (lim,),
        ).fetchall()
    for r in rows:
        try:
            matches = json.loads(r[8]) if r[8] else []
        except Exception:
            matches = []
        events.append({
            "id": r[0], "ts": r[1], "ip": r[2], "method": r[3], "path": r[4],
            "model": r[5], "status": r[6], "action": r[7],
            "matches": matches, "snippet": r[9] or "", "note": r[10] or "",
        })
    return {"ok": True, "count": len(events), "events": events}


@app.post("/api/security/history/clear")
async def clear_security_history(req: Request) -> dict[str, Any]:
    if not _is_local_request(req):
        raise HTTPException(status_code=403, detail="Solo disponible desde localhost.")
    with _telemetry_conn() as conn:
        conn.execute("DELETE FROM security_events")
    return {"ok": True}


@app.post("/api/security/connections/clear")
async def clear_security_connections(req: Request) -> dict[str, Any]:
    if not _is_local_request(req):
        raise HTTPException(status_code=403, detail="Solo disponible desde localhost.")
    _CONN_MONITOR.clear()
    return {"ok": True}


_TASK_ENGINE_HINTS = (
    "llama-server", "llama-cli", "basalt", "wizza", "qengine", "ollama",
    "mlx_lm", "mtplx", "omlx", "unsloth", "rustup", "cargo",
)


def _list_managed_tasks() -> list[dict[str, Any]]:
    my_pid = os.getpid()
    try:
        my_ppid = psutil.Process(my_pid).ppid()
    except Exception:
        my_ppid = -1
    now = time.time()
    proc_map: dict[int, dict[str, Any]] = {}
    for p in psutil.process_iter(["pid", "ppid", "name", "exe", "cmdline", "create_time", "memory_info"]):
        try:
            info = p.info
            pid = int(info["pid"])
            proc_map[pid] = info
        except (psutil.NoSuchProcess, psutil.AccessDenied, TypeError, ValueError):
            continue

    def _is_hermes_related(pid: int) -> bool:
        seen: set[int] = set()
        cur = pid
        for _ in range(6):
            if cur in seen or cur <= 0:
                break
            seen.add(cur)
            info = proc_map.get(cur)
            if not info:
                break
            exe = str(info.get("exe") or "").lower()
            cmd = " ".join(str(x) for x in (info.get("cmdline") or [])).lower()
            name = str(info.get("name") or "").lower()
            if "hermes" in exe or "\\hermes\\" in exe or "/hermes/" in exe or "hermes" in name:
                return True
            if "hermes" in cmd and cur != pid:
                return True
            cur = int(info.get("ppid") or 0)
        return False

    out: list[dict[str, Any]] = []
    for pid, info in proc_map.items():
        if pid in (my_pid, my_ppid) or pid <= 4:
            continue
        name = str(info.get("name") or "")
        low_name = name.lower()
        exe = str(info.get("exe") or "")
        cmd_list = info.get("cmdline") or []
        cmdline = " ".join(str(x) for x in cmd_list).strip()
        low_cmd = cmdline.lower()
        ppid = int(info.get("ppid") or 0)
        parent_name = str((proc_map.get(ppid) or {}).get("name") or "")

        source = ""
        if _is_hermes_related(pid):
            source = "hermes"
        elif any(h in low_name or h in low_cmd for h in _TASK_ENGINE_HINTS):
            source = "engine"
        else:
            continue

        # Evitar ruido de procesos internos vacíos de Windows
        if not cmdline and not exe:
            continue
        cwd = ""
        try:
            cwd = psutil.Process(pid).cwd()
        except Exception:
            cwd = ""
        mem_info = info.get("memory_info")
        mem_mb = round((mem_info.rss / (1024 * 1024)), 1) if mem_info else 0.0
        ctime = float(info.get("create_time") or now)
        out.append({
            "pid": pid,
            "ppid": ppid,
            "name": name,
            "parent_name": parent_name,
            "source": source,
            "mem_mb": mem_mb,
            "age_s": max(0, int(now - ctime)),
            "cwd": cwd,
            "cmdline": cmdline[:400] or exe[:400],
        })

    out.sort(key=lambda x: (0 if x["source"] == "hermes" else 1, -x["mem_mb"], x["pid"]))
    return out[:80]


@app.get("/api/security/tasks")
async def get_security_tasks(req: Request) -> dict[str, Any]:
    if not _is_local_request(req):
        raise HTTPException(status_code=403, detail="Solo disponible desde localhost.")
    tasks = await asyncio.to_thread(_list_managed_tasks)
    vm = psutil.virtual_memory()
    total_mb = round(vm.total / (1024 * 1024), 1)
    used_mb = round(vm.used / (1024 * 1024), 1)
    free_mb = round(vm.available / (1024 * 1024), 1)
    engines_mb = round(sum(float(t.get("mem_mb") or 0) for t in tasks if t.get("source") == "engine"), 1)
    hermes_mb = round(sum(float(t.get("mem_mb") or 0) for t in tasks if t.get("source") == "hermes"), 1)
    managed_mb = round(min(total_mb, engines_mb + hermes_mb), 1)
    other_mb = round(max(0.0, used_mb - managed_mb), 1)
    return {
        "ok": True,
        "count": len(tasks),
        "tasks": tasks,
        "ram": {
            "total_mb": total_mb,
            "used_mb": used_mb,
            "free_mb": free_mb,
            "managed_mb": managed_mb,
            "engines_mb": engines_mb,
            "hermes_mb": hermes_mb,
            "other_mb": other_mb,
        },
    }


@app.post("/api/security/tasks/{pid}/kill")
async def kill_security_task(pid: int, req: Request) -> dict[str, Any]:
    if not _is_local_request(req):
        raise HTTPException(status_code=403, detail="Solo disponible desde localhost.")
    if pid <= 4 or pid == os.getpid():
        raise HTTPException(status_code=400, detail="No se puede matar ese proceso.")
    try:
        proc = psutil.Process(pid)
        name = proc.name()
        children = proc.children(recursive=True)
        for ch in children:
            try:
                ch.terminate()
            except Exception:
                pass
        proc.terminate()
        _, alive = psutil.wait_procs([proc, *children], timeout=1.0)
        for p in alive:
            try:
                p.kill()
            except Exception:
                pass
        _CONN_MONITOR.record(
            ip=req.client.host if req.client else "127.0.0.1",
            method="POST",
            path=f"/api/security/tasks/{pid}/kill",
            model=name,
            status=200,
            action="block",
            note=f"Task terminada: PID {pid} ({name}, +{len(children)} hijos)",
        )
        _log_gpu("warn", "security_tasks", f"Terminado PID {pid} ({name}) y {len(children)} hijo(s)")
        return {"ok": True, "pid": pid, "name": name, "children_killed": len(children)}
    except psutil.NoSuchProcess:
        raise HTTPException(status_code=404, detail=f"PID {pid} no existe o ya terminó.")
    except psutil.AccessDenied:
        raise HTTPException(status_code=403, detail=f"Sin permisos para matar PID {pid}.")
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/v1/chat/completions")
async def v1_chat(req: Request):
    client_ip = req.client.host if req.client else "unknown"
    t_conn = time.perf_counter()
    if not _proxy_allowed(req):
        _CONN_MONITOR.record(ip=client_ip, method="POST", path="/v1/chat/completions", status=403, latency_ms=(time.perf_counter() - t_conn) * 1000.0, action="block", note="Token de peer requerido")
        raise HTTPException(status_code=403, detail="Token de peer requerido fuera de localhost.")
    try:
        body = await req.json()
    except Exception:
        raise HTTPException(status_code=400, detail="JSON inválido")
    model = str(body.get("model") or "")
    stream = bool(body.get("stream"))
    cfg_now = load_config()
    pg_settings = proxy_guard.get_settings(cfg_now)
    pg_matches = proxy_guard.scan_messages(body.get("messages"), pg_settings["patterns"]) if pg_settings["enabled"] else []
    if pg_matches and pg_settings["mode"] == "block":
        summary = ", ".join(m["match"] for m in pg_matches)
        snip = str(pg_matches[0].get("snippet") or "")
        evt = _CONN_MONITOR.record(
            ip=client_ip, method="POST", path="/v1/chat/completions", model=model,
            status=403, latency_ms=(time.perf_counter() - t_conn) * 1000.0,
            action="block", matches=pg_matches, snippet=snip, note=f"Comando bloqueado: {summary}",
        )
        _persist_security_event(
            ts=evt["ts"], ip=client_ip, method="POST", path="/v1/chat/completions",
            model=model, status=403, action="block", matches=pg_matches,
            snippet=snip, note=f"Comando bloqueado: {summary}",
        )
        _log_gpu("warn", "proxy_guard", f"Bloqueado comando peligroso desde {client_ip} ({model}): {summary}")
        raise HTTPException(status_code=403, detail=f"Bloqueado por guard de comandos prohibidos: {summary}")
    if pg_matches:
        summary = ", ".join(m["match"] for m in pg_matches)
        snip = str(pg_matches[0].get("snippet") or "")
        evt = _CONN_MONITOR.record(
            ip=client_ip, method="POST", path="/v1/chat/completions", model=model,
            status=200, latency_ms=(time.perf_counter() - t_conn) * 1000.0,
            action="flag", matches=pg_matches, snippet=snip, note=f"Comando flageado: {summary}",
        )
        _persist_security_event(
            ts=evt["ts"], ip=client_ip, method="POST", path="/v1/chat/completions",
            model=model, status=200, action="flag", matches=pg_matches,
            snippet=snip, note=f"Comando flageado: {summary}",
        )
        _log_gpu("warn", "proxy_guard", f"Flageado comando peligroso desde {client_ip} ({model}): {summary}")
    else:
        _CONN_MONITOR.record(
            ip=client_ip, method="POST", path="/v1/chat/completions", model=model,
            status=200, latency_ms=(time.perf_counter() - t_conn) * 1000.0,
            action="allow", note="stream" if stream else "sync",
        )
    al_settings = anti_loop.get_settings(cfg_now)
    no_think_hdr = str(req.headers.get("x-hub-no-think") or "").strip().lower() in ("1", "true", "yes")
    peers = swarm.list_peers()
    peer, real_model = swarm.split_peer_prefix(model, peers)
    fwd = anti_loop.apply_request_guards({**body, "model": real_model}, al_settings, no_think_header=no_think_hdr)
    url: str | None = None
    engine_name = ""
    headers: dict[str, str] = {"Content-Type": "application/json"}
    if peer is not None:
        url = str(peer["base_url"]).rstrip("/") + "/v1/chat/completions"
        headers["Authorization"] = f"Bearer {peer.get('token') or ''}"
        engine_name = peer.get("name") or "swarm-peer"
    else:
        ep = None
        matched_model = real_model
        rm_low = real_model.lower()
        for e in await _online_endpoints():
            if real_model in e["models"]:
                ep = e
                matched_model = real_model
                break
            cand = next((m for m in e["models"] if m.lower() == rm_low or Path(m).stem.lower() == rm_low), None)
            if cand is not None:
                ep = e
                matched_model = cand
                break
        if ep is not None:
            fwd["model"] = matched_model
            url = ep["base_url"].rstrip("/") + "/chat/completions"
            headers["Authorization"] = "Bearer local"
            engine_name = ep.get("name") or "local"
        else:
            live = await asyncio.gather(*(swarm.peer_live(p) for p in peers))
            for p, lv in zip(peers, live):
                if not lv.get("online"):
                    continue
                ids = [(m.get("id") if isinstance(m, dict) else str(m)) for m in (lv.get("models") or [])]
                if real_model in ids:
                    url = str(p["base_url"]).rstrip("/") + "/v1/chat/completions"
                    headers["Authorization"] = f"Bearer {p.get('token') or ''}"
                    engine_name = p.get("name") or "swarm-peer"
                    break
    if url is None:
        raise HTTPException(status_code=404, detail=f"Modelo '{model}' no encontrado en local ni en peers emparejados.")
    agent_hdr = str(req.headers.get("x-hub-agent") or req.headers.get("user-agent") or "API /v1").strip()
    if len(agent_hdr) > 40:
        agent_hdr = agent_hdr.split("/")[0].split(" ")[0][:40] or "API /v1"
    msgs = body.get("messages") or []
    last_user_msg = ""
    if isinstance(msgs, list):
        for m in reversed(msgs):
            if isinstance(m, dict) and m.get("role") == "user":
                c = m.get("content")
                if isinstance(c, str):
                    last_user_msg = c[:400]
                break
    t_start = time.perf_counter()
    al_enabled = bool(al_settings.get("enabled", True))
    if stream:
        async def gen():
            monitor = anti_loop.LoopMonitor(
                max_thinking_chars=al_settings["max_thinking_chars"],
                window_chars=al_settings["loop_window_chars"],
                min_chunk=al_settings["loop_min_chunk"],
                min_repeats=al_settings["loop_min_repeats"],
            ) if al_enabled else None
            sse_buf = ""
            ttft_ms: float | None = None
            resp_parts: list[str] = []
            chunk_count = 0
            usage_prompt = 0
            usage_comp = 0
            req_status = "OK"
            req_code = 200
            allow_soft_steer = al_enabled and bool(al_settings.get("soft_steer", True))
            cur_fwd = fwd
            try:
                async with httpx.AsyncClient(timeout=_PROXY_TIMEOUT) as client:
                    for attempt in range(2 if allow_soft_steer else 1):
                        steered_reason: str | None = None
                        sse_buf = ""
                        async with client.stream("POST", url, headers=headers, json=cur_fwd) as resp:
                            req_code = resp.status_code
                            if resp.status_code != 200:
                                req_status = "ERROR"
                                err = (await resp.aread()).decode("utf-8", errors="replace")[:400]
                                resp_parts.append(err)
                                yield f"data: {json.dumps({'error': {'message': f'HTTP {resp.status_code}: {err}'}})}\n\n"
                                yield "data: [DONE]\n\n"
                                return
                            async for chunk in resp.aiter_bytes():
                                txt = chunk.decode("utf-8", errors="ignore")
                                sse_buf += txt
                                while "\n" in sse_buf:
                                    line, sse_buf = sse_buf.split("\n", 1)
                                    line = line.strip()
                                    if not line.startswith("data:") or line == "data: [DONE]":
                                        continue
                                    try:
                                        evt = json.loads(line[5:].strip())
                                        u = evt.get("usage")
                                        if isinstance(u, dict):
                                            usage_prompt = int(u.get("prompt_tokens") or usage_prompt)
                                            usage_comp = int(u.get("completion_tokens") or usage_comp)
                                        for ch in evt.get("choices") or []:
                                            delta = ch.get("delta") or {}
                                            rc = delta.get("reasoning_content")
                                            ct = delta.get("content")
                                            if (isinstance(ct, str) and ct) or (isinstance(rc, str) and rc):
                                                if ttft_ms is None:
                                                    ttft_ms = (time.perf_counter() - t_start) * 1000.0
                                                chunk_count += 1
                                                if isinstance(ct, str) and len("".join(resp_parts)) < 400:
                                                    resp_parts.append(ct)
                                            if monitor is not None:
                                                reason = monitor.feed_reasoning(rc) if isinstance(rc, str) else None
                                                if not reason and isinstance(ct, str):
                                                    reason = monitor.feed_content(ct)
                                                if reason:
                                                    if allow_soft_steer and attempt == 0:
                                                        steered_reason = reason
                                                        req_status = "STEERED"
                                                        _log_gpu("info", "anti_loop", f"Soft-steer en '{real_model}' por {reason} — reintentando sin <think>")
                                                        note = f"\n\n[SlickHub: bucle detectado ({reason}) — redirigiendo al modelo…]\n\n"
                                                        yield f"data: {json.dumps({'id': evt.get('id', 'hub-antiloop'), 'object': 'chat.completion.chunk', 'model': real_model, 'choices': [{'index': 0, 'delta': {'content': note}, 'finish_reason': None}]})}\n\n"
                                                        break
                                                    req_status = "LOOP_CUT"
                                                    _log_gpu("warn", "anti_loop", f"Cortado '{real_model}' por {reason} ({monitor.reasoning_chars} chars thinking)")
                                                    note = f"\n\n[SlickHub: generación cortada — {reason}]\n"
                                                    yield f"data: {json.dumps({'id': evt.get('id', 'hub-antiloop'), 'object': 'chat.completion.chunk', 'model': real_model, 'choices': [{'index': 0, 'delta': {'content': note}, 'finish_reason': 'stop'}]})}\n\n"
                                                    yield "data: [DONE]\n\n"
                                                    return
                                        if steered_reason:
                                            break
                                    except Exception:
                                        pass
                                if steered_reason:
                                    break
                                yield chunk
                        if not steered_reason:
                            break
                        cur_fwd = anti_loop.build_steer_retry_body(cur_fwd, al_settings, reason=steered_reason)
                        monitor = anti_loop.LoopMonitor(
                            max_thinking_chars=al_settings["max_thinking_chars"],
                            window_chars=al_settings["loop_window_chars"],
                            min_chunk=al_settings["loop_min_chunk"],
                            min_repeats=al_settings["loop_min_repeats"],
                        )
            except httpx.TimeoutException as exc:
                req_status = "TIMEOUT"
                req_code = 504
                resp_parts.append(str(exc))
                yield f"data: {json.dumps({'error': {'message': f'Timeout de conexión con backend: {exc}'}})}\n\n"
                yield "data: [DONE]\n\n"
            except httpx.HTTPError as exc:
                req_status = "ERROR"
                req_code = 502
                resp_parts.append(str(exc))
                yield f"data: {json.dumps({'error': {'message': f'Error de conexión con backend: {exc}'}})}\n\n"
                yield "data: [DONE]\n\n"
            finally:
                dur_s = max(0.001, time.perf_counter() - t_start)
                comp_toks = usage_comp or chunk_count
                decode_s = max(0.001, dur_s - ((ttft_ms or 0.0) / 1000.0))
                tok_s = round(comp_toks / decode_s, 2) if comp_toks > 0 else 0.0
                asyncio.create_task(asyncio.to_thread(
                    _record_request_event,
                    agent=agent_hdr, engine=engine_name, model=real_model,
                    ttft_ms=ttft_ms, duration_ms=dur_s * 1000.0,
                    prompt_tokens=usage_prompt, completion_tokens=comp_toks,
                    tok_s=tok_s, status=req_status, status_code=req_code,
                    prompt_preview=last_user_msg, response_preview="".join(resp_parts)[:400],
                ))
        return StreamingResponse(gen(), media_type="text/event-stream")
    try:
        async with httpx.AsyncClient(timeout=_PROXY_TIMEOUT) as client:
            resp = await client.post(url, headers=headers, json=fwd)
    except httpx.TimeoutException as exc:
        dur_ms = (time.perf_counter() - t_start) * 1000.0
        await asyncio.to_thread(
            _record_request_event,
            agent=agent_hdr, engine=engine_name, model=real_model,
            duration_ms=dur_ms, status="TIMEOUT", status_code=504,
            prompt_preview=last_user_msg, response_preview=str(exc)[:400],
        )
        raise HTTPException(status_code=504, detail=f"Timeout con backend: {exc}")
    except httpx.HTTPError as exc:
        dur_ms = (time.perf_counter() - t_start) * 1000.0
        await asyncio.to_thread(
            _record_request_event,
            agent=agent_hdr, engine=engine_name, model=real_model,
            duration_ms=dur_ms, status="ERROR", status_code=502,
            prompt_preview=last_user_msg, response_preview=str(exc)[:400],
        )
        raise HTTPException(status_code=502, detail=f"Error con backend: {exc}")
    try:
        content = resp.json()
    except Exception:
        content = {"error": {"message": resp.text[:400]}}
    resp_headers: dict[str, str] = {}
    req_status = "OK" if resp.status_code == 200 else "ERROR"
    resp_preview = ""
    if al_enabled and resp.status_code == 200 and isinstance(content, dict):
        monitor = anti_loop.LoopMonitor(
            max_thinking_chars=al_settings["max_thinking_chars"],
            window_chars=al_settings["loop_window_chars"],
            min_chunk=al_settings["loop_min_chunk"],
            min_repeats=al_settings["loop_min_repeats"],
        )
        for ch in content.get("choices") or []:
            msg = (ch.get("message") or {}) if isinstance(ch, dict) else {}
            rc = msg.get("reasoning_content")
            ct = msg.get("content")
            if isinstance(ct, str) and not resp_preview:
                resp_preview = ct[:400]
            reason = monitor.feed_reasoning(rc) if isinstance(rc, str) else None
            if not reason and isinstance(ct, str):
                reason = monitor.feed_content(ct)
            if reason:
                resp_headers["X-Hub-Loop-Cut"] = reason
                req_status = "LOOP_CUT"
                _log_gpu("warn", "anti_loop", f"Detectado {reason} en respuesta no-stream de '{real_model}'")
                break
    dur_s = max(0.001, time.perf_counter() - t_start)
    u = content.get("usage") if isinstance(content, dict) else None
    p_tok = int((u or {}).get("prompt_tokens") or 0)
    c_tok = int((u or {}).get("completion_tokens") or 0)
    tok_s = round(c_tok / dur_s, 2) if c_tok > 0 else 0.0
    await asyncio.to_thread(
        _record_request_event,
        agent=agent_hdr, engine=engine_name, model=real_model,
        ttft_ms=dur_s * 1000.0, duration_ms=dur_s * 1000.0,
        prompt_tokens=p_tok, completion_tokens=c_tok,
        tok_s=tok_s, status=req_status, status_code=resp.status_code,
        prompt_preview=last_user_msg, response_preview=resp_preview,
    )
    return JSONResponse(status_code=resp.status_code, content=content, headers=resp_headers)


PI_MODELS_PATH = Path.home() / ".pi" / "agent" / "models.json"


def _pi_exe_path() -> str | None:
    import shutil
    found = shutil.which("pi")
    if found:
        return found
    for cand in (
        Path.home() / ".pi" / "bin" / "pi.exe",
        Path.home() / ".local" / "bin" / "pi.exe",
        Path(os.environ.get("APPDATA", "")) / "npm" / "pi.cmd",
    ):
        if cand.exists():
            return str(cand)
    return None


def _collect_basalt_models_for_sync() -> tuple[list[dict[str, Any]], int]:
    local_cfg_p, lan_cfg_p = BASALT_CONFIG_FILES
    port = 8080
    entries: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for cp in (lan_cfg_p, local_cfg_p):
        if cp.exists():
            try:
                doc = json.loads(cp.read_text(encoding="utf-8"))
                port = int((doc.get("server") or {}).get("port", 8080))
                for m in (doc.get("models") or []):
                    if not isinstance(m, dict) or not m.get("model"):
                        continue
                    alias = str(m.get("alias") or _suggest_basalt_alias(str(m["model"]))).strip()
                    if alias.lower() in seen_ids:
                        continue
                    seen_ids.add(alias.lower())
                    entries.append({
                        "id": alias,
                        "name": f"{alias} (Basalt-Ada LAN)",
                        "type": "chat",
                        "maxContext": int(m.get("max-context", 131072)),
                    })
                break
            except Exception:
                pass

    # Fallback: include scanned .basalt models even if basalt_config isn't readable yet
    if not entries:
        try:
            scanned = scan_local_models(load_config())
            for m in scanned.get("models", []):
                if str(m.get("ext", "")).lower() != ".basalt":
                    continue
                alias = _suggest_basalt_alias(str(m["path"]))
                base_alias = alias
                n = 2
                while alias.lower() in seen_ids:
                    alias = f"{base_alias}-{n}"
                    n += 1
                seen_ids.add(alias.lower())
                entries.append({
                    "id": alias,
                    "name": f"{alias} (Basalt-Ada LAN)",
                    "type": "chat",
                    "maxContext": 131072,
                })
        except Exception:
            pass

    return entries, port


def _is_proxy_url(url: str) -> bool:
    u = str(url or "").strip().lower()
    if not u:
        return False
    return f":{swarm.HUB_PORT}/" in u or u.endswith(f":{swarm.HUB_PORT}")


async def _collect_sync_providers(
    host: str = "",
    api_key: str = "local",
    default_ctx: int = 131072,
    use_proxy: bool | None = None,
) -> dict[str, Any]:
    """Collect ONLY live/online engines and their active models (loaded models first)."""
    cfg = load_config()
    via_proxy = bool(cfg.get("sync_via_proxy", True)) if use_proxy is None else bool(use_proxy)
    detected_lan = _detect_lan_ip()
    raw_host = host.strip()
    lan_host = raw_host or detected_lan
    proxy_host = "127.0.0.1" if (not raw_host or raw_host == detected_lan or swarm.is_local_host(raw_host)) else raw_host
    proxy_base_url = f"http://{proxy_host}:{swarm.HUB_PORT}/v1"
    providers: dict[str, Any] = {}

    endpoints = cfg.get("endpoints") or []
    probed = await asyncio.gather(*(probe_endpoint(ep) for ep in endpoints))
    for ep, res in zip(endpoints, probed):
        if not res.get("online"):
            continue
        live_ids = [str(mid) for mid in (res.get("models") or []) if mid]
        if not live_ids:
            continue
        # Ensure loaded models always appear first within the active engine
        loaded_set = {str(mid).lower() for mid in (res.get("loaded_models") or []) if mid}
        ordered_ids = [mid for mid in live_ids if mid.lower() in loaded_set] + [
            mid for mid in live_ids if mid.lower() not in loaded_set
        ]
        formula = str(ep.get("formula") or "local").lower()
        pkey = "basalt-lan" if "basalt" in formula else f"{formula}-lan"
        base_url = proxy_base_url if via_proxy else str(ep.get("base_url") or "").replace("127.0.0.1", lan_host)
        label = "Basalt-Ada LAN" if "basalt" in formula else str(ep.get("name", formula))
        providers[pkey] = {
            "baseUrl": base_url,
            "api": "openai-completions",
            "apiKey": api_key or "local",
            "models": [
                {
                    "id": mid,
                    "name": f"{mid} ({label})",
                    "type": "chat",
                    "maxContext": int(default_ctx),
                    "loaded": mid.lower() in loaded_set,
                }
                for mid in ordered_ids
            ],
        }

    # Include paired Swarm LAN peer models (only online peers, always routed through Hub proxy)
    try:
        peers = swarm.list_peers()
        if peers:
            live = await asyncio.gather(*(swarm.peer_live(p) for p in peers))
            swarm_prov = build_swarm_sync_provider(
                peers_live=list(zip(peers, live)),
                proxy_base_url=proxy_base_url,
                api_key=api_key,
                default_ctx=default_ctx,
            )
            if swarm_prov:
                providers["swarm"] = swarm_prov
    except Exception:
        pass

    return providers


@app.get("/api/pi/status")
async def get_pi_status() -> dict[str, Any]:
    exe = _pi_exe_path()
    cfg_exists = PI_MODELS_PATH.exists()
    configured_providers: dict[str, list[str]] = {}
    provider_urls: dict[str, str] = {}
    cfg_error: str | None = None

    if cfg_exists:
        try:
            doc = json.loads(PI_MODELS_PATH.read_text(encoding="utf-8"))
            for pkey, pval in (doc.get("providers") or {}).items():
                if isinstance(pval, dict):
                    configured_providers[pkey] = [
                        str(m.get("id")) for m in (pval.get("models") or []) if isinstance(m, dict) and m.get("id")
                    ]
                    if pval.get("baseUrl"):
                        provider_urls[pkey] = str(pval["baseUrl"])
        except Exception as exc:
            cfg_error = str(exc)

    cfg = load_config()
    via_proxy_map = {pkey: _is_proxy_url(url) for pkey, url in provider_urls.items()}
    any_proxy = any(via_proxy_map.values())
    all_proxy = bool(via_proxy_map) and all(via_proxy_map.values())

    available_providers = await _collect_sync_providers()
    available_ids = {
        pkey: [m["id"] for m in pval.get("models") or []]
        for pkey, pval in available_providers.items()
    }

    want_proxy = bool(cfg.get("sync_via_proxy", True))
    in_sync = cfg_exists and not cfg_error and (not want_proxy or all_proxy) and all(
        set(mids).issubset(set(configured_providers.get(pkey, [])))
        for pkey, mids in available_ids.items()
    )

    return {
        "installed": bool(exe),
        "exe_path": exe,
        "config_path": str(PI_MODELS_PATH),
        "config_exists": cfg_exists,
        "config_error": cfg_error,
        "configured_providers": configured_providers,
        "provider_urls": provider_urls,
        "via_proxy_map": via_proxy_map,
        "via_proxy": all_proxy,
        "any_via_proxy": any_proxy,
        "sync_via_proxy": bool(cfg.get("sync_via_proxy", True)),
        "hub_port": swarm.HUB_PORT,
        "available_providers": available_ids,
        "in_sync": in_sync,
    }


class PiSyncRequest(BaseModel):
    host: str = ""
    api_key: str = "local"
    max_context: int = 131072
    use_proxy: bool | None = None


@app.post("/api/pi/sync-models")
async def sync_pi_models(req: PiSyncRequest) -> dict[str, Any]:
    if req.use_proxy is not None:
        cfg = load_config()
        cfg["sync_via_proxy"] = bool(req.use_proxy)
        save_config(cfg)
    new_providers = await _collect_sync_providers(
        host=req.host,
        api_key=req.api_key,
        default_ctx=req.max_context,
        use_proxy=req.use_proxy,
    )
    if not new_providers:
        raise HTTPException(status_code=400, detail="No se detectaron modelos locales ni endpoints activos para sincronizar.")

    existing_doc: dict[str, Any] = {
        "$schema": "https://pi.dev/schemas/models.schema.json",
        "providers": {},
    }
    if PI_MODELS_PATH.exists():
        try:
            loaded = json.loads(PI_MODELS_PATH.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing_doc = loaded
        except Exception:
            pass

    existing_doc.setdefault("$schema", "https://pi.dev/schemas/models.schema.json")
    prov_map = existing_doc.setdefault("providers", {})
    if not isinstance(prov_map, dict):
        prov_map = {}
        existing_doc["providers"] = prov_map

    synced_ids: list[str] = []
    for pkey, pval in new_providers.items():
        prov_map[pkey] = pval
        for m in pval.get("models") or []:
            synced_ids.append(f"{pkey}:{m['id']}")

    # Rewrite any legacy direct-port local providers (e.g. basalt-local -> :8080) to Hub proxy when use_proxy is enabled
    via_proxy = bool(load_config().get("sync_via_proxy", True)) if req.use_proxy is None else bool(req.use_proxy)
    if via_proxy:
        proxy_url = next((v.get("baseUrl") for v in new_providers.values() if v.get("baseUrl")), f"http://127.0.0.1:{swarm.HUB_PORT}/v1")
        for k, v in prov_map.items():
            if isinstance(v, dict) and v.get("baseUrl") and not _is_proxy_url(str(v["baseUrl"])):
                u = str(v["baseUrl"]).lower()
                if any(f":{p}" in u for p in (8080, 8081, 8083, 8090, 8091, 8092, 8093, 8004, 8888, 11434, 1234)):
                    v["baseUrl"] = proxy_url

    try:
        PI_MODELS_PATH.parent.mkdir(parents=True, exist_ok=True)
        PI_MODELS_PATH.write_text(json.dumps(existing_doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        upsert_pi_mcp_server(
            PI_MODELS_PATH.parent / "mcp.json",
            url=f"http://127.0.0.1:{swarm.HUB_PORT}/mcp",
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"No se pudo escribir {PI_MODELS_PATH}: {exc}")

    return {
        "ok": True,
        "config_path": str(PI_MODELS_PATH),
        "providers_updated": list(new_providers.keys()),
        "models_count": len(synced_ids),
        "models": synced_ids,
        "message": f"Pi actualizado ({len(synced_ids)} modelos en {len(new_providers)} proveedor/es).",
    }


def _resolve_hermes_config_path() -> Path:
    candidates = [
        Path(os.environ.get("LOCALAPPDATA", "")) / "Hermes" / "config.yaml",
        Path(os.environ.get("APPDATA", "")) / "Hermes" / "config.yaml",
        Path.home() / ".hermes" / "config.yaml",
    ]
    for p in candidates:
        if str(p) and p.exists():
            return p
    return Path.home() / ".hermes" / "config.yaml"


HERMES_CONFIG_PATH = _resolve_hermes_config_path()


def _update_hermes_model_base_url(text: str, new_base_url: str) -> str:
    """Update the active `base_url:` under top-level `model:` without disturbing comments."""
    lines = text.splitlines()
    in_model = False
    for i, raw in enumerate(lines):
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if indent == 0:
            in_model = bool(re.match(r"^model:\s*(?:#.*)?$", stripped))
            continue
        if in_model and re.match(r"^base_url:\s*", stripped):
            prefix = raw[:indent]
            lines[i] = f'{prefix}base_url: "{new_base_url}"'
            return "\n".join(lines) + ("\n" if text.endswith("\n") else "")
    return text


def _hermes_provider_key(pkey: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_]", "_", pkey).strip("_").lower() or "local"


def _hermes_key_env(hkey: str) -> str:
    stem = re.sub(r"_lan$", "", hkey, flags=re.IGNORECASE).upper()
    return f"{stem or 'LOCAL'}_API_KEY"


def _hermes_yaml_scalar(val: str) -> str:
    if val and re.fullmatch(r"[A-Za-z0-9_./:-]+", val):
        return val
    return json.dumps(val, ensure_ascii=False)


def _hermes_yaml_key(val: str) -> str:
    if val and re.fullmatch(r"[A-Za-z0-9_.-]+", val):
        return val
    return json.dumps(val, ensure_ascii=False)


def _split_yaml_top_sections(text: str) -> list[tuple[str | None, list[str]]]:
    """Split a YAML file into (top_level_key_or_None, lines) chunks without external deps."""
    sections: list[tuple[str | None, list[str]]] = []
    cur_key: str | None = None
    cur_lines: list[str] = []
    for line in text.splitlines():
        m = re.match(r"^([A-Za-z0-9_-]+):\s*(?:#.*)?$", line)
        if m:
            if cur_lines:
                sections.append((cur_key, cur_lines))
            cur_key = m.group(1)
            cur_lines = [line]
        else:
            if not sections and cur_key is None and not cur_lines and line.strip().startswith("#"):
                cur_lines.append(line)
            else:
                cur_lines.append(line)
    if cur_lines:
        sections.append((cur_key, cur_lines))
    return sections


def _parse_hermes_providers(text: str) -> dict[str, list[str]]:
    """Extract {provider_key: [model_id, ...]} from the top-level providers: section."""
    result: dict[str, list[str]] = {}
    in_providers = False
    cur_prov: str | None = None
    in_models = False
    prov_indent: int | None = None
    models_indent: int | None = None

    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if indent == 0:
            if re.match(r"^providers:\s*(?:#.*)?$", stripped):
                in_providers = True
                cur_prov = None
                in_models = False
                prov_indent = None
                models_indent = None
            else:
                in_providers = False
            continue
        if not in_providers:
            continue

        if prov_indent is None or indent == prov_indent:
            m = re.match(r"^['\"]?([^'\":]+)['\"]?:\s*(?:#.*)?$", stripped)
            if m:
                prov_indent = indent
                cur_prov = m.group(1).strip()
                result.setdefault(cur_prov, [])
                in_models = False
                models_indent = None
            continue

        if cur_prov is None:
            continue

        if indent > prov_indent and re.match(r"^models:\s*(?:#.*)?$", stripped):
            in_models = True
            models_indent = indent
            continue

        if in_models and models_indent is not None:
            if indent <= models_indent:
                in_models = False
                continue
            m = re.match(r"^['\"]?([^'\"]+?)['\"]?:\s*(?:\{\}|\S*)\s*(?:#.*)?$", stripped)
            if m:
                mid = m.group(1).strip()
                if mid and mid not in result[cur_prov]:
                    result[cur_prov].append(mid)
    return result


def _render_hermes_provider_block(hkey: str, pval: dict[str, Any]) -> list[str]:
    base_url = str(pval.get("baseUrl") or "").strip()
    key_env = _hermes_key_env(hkey)
    lines = [
        f"  {hkey}:",
        f"    base_url: {_hermes_yaml_scalar(base_url)}",
        f"    key_env: {key_env}",
        "    transport: chat_completions",
        "    models:",
    ]
    for m in pval.get("models") or []:
        mid = str(m.get("id") or "").strip()
        if not mid:
            continue
        lines.append(f"      {_hermes_yaml_key(mid)}: {{}}")
    return lines


def _extract_existing_provider_blocks(prov_lines: list[str]) -> dict[str, list[str]]:
    """Extract raw sub-blocks inside an existing top-level providers: section."""
    blocks: dict[str, list[str]] = {}
    cur_name: str | None = None
    cur_block: list[str] = []
    child_indent: int | None = None

    for raw in prov_lines[1:]:
        stripped = raw.strip()
        if not stripped:
            if cur_name is not None:
                cur_block.append(raw)
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if child_indent is None or indent == child_indent:
            m = re.match(r"^['\"]?([^'\":]+)['\"]?:\s*(?:#.*)?$", stripped)
            if m:
                if cur_name is not None:
                    blocks[cur_name] = cur_block
                child_indent = indent
                cur_name = m.group(1).strip()
                cur_block = [raw]
                continue
        if cur_name is not None:
            cur_block.append(raw)

    if cur_name is not None:
        blocks[cur_name] = cur_block
    return blocks


def _rewrite_hermes_block_proxy(lines: list[str], proxy_url: str) -> list[str]:
    out: list[str] = []
    for ln in lines:
        m = re.match(r"^(\s*base_url:\s*)(.+?)(\s*(?:#.*)?)$", ln)
        if m:
            raw_u = m.group(2).strip().strip("'\"")
            if not _is_proxy_url(raw_u) and any(f":{p}" in raw_u for p in (8080, 8081, 8083, 8090, 8091, 8092, 8093, 8004, 8888, 11434, 1234)):
                ln = f"{m.group(1)}{_hermes_yaml_scalar(proxy_url)}{m.group(3)}"
        out.append(ln)
    return out


def _is_hub_managed_hermes_provider(key: str) -> bool:
    """True for provider keys owned/synced by SlickHub (so stale offline ones are pruned)."""
    k = str(key or "").strip().lower()
    return k == "swarm" or k.endswith("_lan") or k.endswith("-lan")


def _merge_hermes_config(existing_text: str, new_providers: dict[str, Any], proxy_url: str | None = None) -> str:
    sections = _split_yaml_top_sections(existing_text) if existing_text.strip() else []
    has_header = False
    has_providers = False
    has_model = False
    out_sections: list[list[str]] = []

    for key, lines in sections:
        if key is None:
            has_header = True
            out_sections.append(lines)
        elif key == "providers":
            has_providers = True
            existing_blocks = _extract_existing_provider_blocks(lines)
            merged_lines = ["providers:"]
            for ek, elines in existing_blocks.items():
                if ek not in new_providers:
                    # Prune stale SlickHub-managed providers that are no longer online
                    if _is_hub_managed_hermes_provider(ek):
                        continue
                    merged_lines.extend(_rewrite_hermes_block_proxy(elines, proxy_url) if proxy_url else elines)
            for hkey, pval in new_providers.items():
                merged_lines.extend(_render_hermes_provider_block(hkey, pval))
            out_sections.append(merged_lines)
        elif key == "model":
            has_model = True
            out_sections.append(lines)
        else:
            out_sections.append(lines)

    if not has_header:
        out_sections.insert(0, ["# ~/.hermes/config.yaml — Hermes Agent (sincronizado por SlickHub)"])

    if not has_providers:
        prov_lines = ["providers:"]
        for hkey, pval in new_providers.items():
            prov_lines.extend(_render_hermes_provider_block(hkey, pval))
        out_sections.append(prov_lines)

    if not has_model and new_providers:
        first_pkey = next(iter(new_providers.keys()))
        first_models = new_providers[first_pkey].get("models") or []
        if first_models:
            first_mid = str(first_models[0].get("id") or "").strip()
            if first_mid:
                out_sections.append([
                    "model:",
                    f"  default: {_hermes_yaml_scalar(first_mid)}",
                    f"  provider: custom:{first_pkey}",
                ])

    return "\n\n".join("\n".join(s).rstrip() for s in out_sections if any(l.strip() for l in s)) + "\n"


def _parse_hermes_provider_urls(text: str) -> dict[str, str]:
    urls: dict[str, str] = {}
    in_providers = False
    cur_prov: str | None = None
    prov_indent: int | None = None
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if indent == 0:
            if re.match(r"^providers:\s*(?:#.*)?$", stripped):
                in_providers = True
                cur_prov = None
                prov_indent = None
            else:
                in_providers = False
            continue
        if not in_providers:
            continue
        if prov_indent is None or indent == prov_indent:
            m = re.match(r"^['\"]?([^'\":]+)['\"]?:\s*(?:#.*)?$", stripped)
            if m:
                prov_indent = indent
                cur_prov = m.group(1).strip()
            continue
        if cur_prov is not None and indent > prov_indent:
            m = re.match(r"^base_url:\s*(.+?)\s*(?:#.*)?$", stripped)
            if m:
                urls[cur_prov] = m.group(1).strip().strip("'\"")
    return urls


@app.get("/api/hermes/status")
async def get_hermes_status() -> dict[str, Any]:
    exe = _find_engine_path("hermes")
    cfg_exists = HERMES_CONFIG_PATH.exists()
    configured_providers: dict[str, list[str]] = {}
    provider_urls: dict[str, str] = {}
    cfg_error: str | None = None

    if cfg_exists:
        try:
            text = HERMES_CONFIG_PATH.read_text(encoding="utf-8")
            configured_providers = _parse_hermes_providers(text)
            provider_urls = _parse_hermes_provider_urls(text)
        except Exception as exc:
            cfg_error = str(exc)

    cfg = load_config()
    via_proxy_map = {hkey: _is_proxy_url(url) for hkey, url in provider_urls.items()}
    any_proxy = any(via_proxy_map.values())
    all_proxy = bool(via_proxy_map) and all(via_proxy_map.values())

    raw_available = await _collect_sync_providers()
    available_ids = {
        _hermes_provider_key(pkey): [m["id"] for m in pval.get("models") or []]
        for pkey, pval in raw_available.items()
    }

    want_proxy = bool(cfg.get("sync_via_proxy", True))
    configured_hub_keys = {k for k in configured_providers if _is_hub_managed_hermes_provider(k)}
    active_hub_keys = set(available_ids.keys())
    in_sync = (
        cfg_exists
        and not cfg_error
        and bool(available_ids)
        and (not want_proxy or all_proxy)
        and configured_hub_keys == active_hub_keys
        and all(
            list(configured_providers.get(hkey, [])) == list(mids)
            for hkey, mids in available_ids.items()
        )
    )

    return {
        "installed": bool(exe),
        "exe_path": exe,
        "config_path": str(HERMES_CONFIG_PATH),
        "config_exists": cfg_exists,
        "config_error": cfg_error,
        "configured_providers": configured_providers,
        "provider_urls": provider_urls,
        "via_proxy_map": via_proxy_map,
        "via_proxy": all_proxy,
        "any_via_proxy": any_proxy,
        "sync_via_proxy": bool(cfg.get("sync_via_proxy", True)),
        "hub_port": swarm.HUB_PORT,
        "available_providers": available_ids,
        "in_sync": in_sync,
    }


@app.post("/api/hermes/sync-models")
async def sync_hermes_models(req: PiSyncRequest) -> dict[str, Any]:
    if req.use_proxy is not None:
        cfg = load_config()
        cfg["sync_via_proxy"] = bool(req.use_proxy)
        save_config(cfg)
    raw_providers = await _collect_sync_providers(
        host=req.host,
        api_key=req.api_key,
        default_ctx=req.max_context,
        use_proxy=req.use_proxy,
    )
    if not raw_providers:
        raise HTTPException(
            status_code=400,
            detail="No se detectaron modelos locales ni endpoints activos para añadir a Hermes.",
        )

    hermes_providers: dict[str, Any] = {
        _hermes_provider_key(pkey): pval
        for pkey, pval in raw_providers.items()
    }

    existing_text = ""
    if HERMES_CONFIG_PATH.exists():
        try:
            existing_text = HERMES_CONFIG_PATH.read_text(encoding="utf-8")
        except Exception:
            existing_text = ""

    via_proxy = bool(load_config().get("sync_via_proxy", True)) if req.use_proxy is None else bool(req.use_proxy)
    proxy_url = next((v.get("baseUrl") for v in hermes_providers.values() if v.get("baseUrl")), f"http://127.0.0.1:{swarm.HUB_PORT}/v1") if via_proxy else None
    merged = _merge_hermes_config(existing_text, hermes_providers, proxy_url=proxy_url)

    if proxy_url:
        merged = _update_hermes_model_base_url(merged, proxy_url)
    merged = upsert_hermes_mcp_server(
        merged,
        url=f"http://127.0.0.1:{swarm.HUB_PORT}/mcp",
    )

    try:
        HERMES_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        HERMES_CONFIG_PATH.write_text(merged, encoding="utf-8")
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"No se pudo escribir {HERMES_CONFIG_PATH}: {exc}")

    synced_ids: list[str] = []
    for hkey, pval in hermes_providers.items():
        for m in pval.get("models") or []:
            synced_ids.append(f"{hkey}:{m['id']}")

    return {
        "ok": True,
        "config_path": str(HERMES_CONFIG_PATH),
        "providers_updated": list(hermes_providers.keys()),
        "models_count": len(synced_ids),
        "models": synced_ids,
        "message": f"Hermes actualizado ({len(synced_ids)} modelo/s en {len(hermes_providers)} proveedor/es).",
    }


def _is_pi_proxy_synced() -> bool:
    try:
        return PI_MODELS_PATH.exists() and f":{swarm.HUB_PORT}" in PI_MODELS_PATH.read_text(encoding="utf-8")
    except Exception:
        return False


def _is_hermes_proxy_synced() -> bool:
    try:
        return HERMES_CONFIG_PATH.exists() and f":{swarm.HUB_PORT}" in HERMES_CONFIG_PATH.read_text(encoding="utf-8")
    except Exception:
        return False


_swarm_bridge = HubSwarmBridge(
    get_online_endpoints=_online_endpoints,
    sync_pi_fn=lambda: sync_pi_models(PiSyncRequest(use_proxy=True)),
    sync_hermes_fn=lambda: sync_hermes_models(PiSyncRequest(use_proxy=True)),
    is_pi_proxy_synced=_is_pi_proxy_synced,
    is_hermes_proxy_synced=_is_hermes_proxy_synced,
)
app.include_router(create_mcp_router(_swarm_bridge, _proxy_allowed))


class HermesHindsightDeployRequest(BaseModel):
    mode: str = "local_embedded"
    bank_id: str = "hermes"
    api_url: str | None = None
    api_key: str | None = None
    install_plugin: bool = True
    deploy_container: bool = False
    llm_model: str | None = None
    llm_provider: str | None = None
    llm_base_url: str | None = None
    restart: bool = True
    memory_enabled: bool = True
    user_profile_enabled: bool = True


class HermesPluginDisableRequest(BaseModel):
    stop_container: bool = False


@app.get("/api/hermes/plugins/status")
async def get_hermes_plugins_status() -> dict[str, Any]:
    """Return installation and auto-config status for supported Hermes plugins."""
    exe = _find_engine_path("hermes")
    return await asyncio.to_thread(
        hermes_plugins.get_all_plugins_status,
        hermes_home=HERMES_CONFIG_PATH.parent,
        hermes_exe=exe,
    )


@app.post("/api/hermes/plugins/{plugin_id}/deploy")
async def deploy_hermes_plugin(plugin_id: str, req: HermesHindsightDeployRequest) -> dict[str, Any]:
    """Install, optionally deploy backend container, and auto-configure a Hermes plugin."""
    if plugin_id != "hindsight":
        raise HTTPException(status_code=404, detail=f"Plugin de Hermes no soportado: {plugin_id}")
    exe = _find_engine_path("hermes")
    try:
        return await asyncio.to_thread(
            hermes_plugins.deploy_hindsight,
            hermes_home=HERMES_CONFIG_PATH.parent,
            hermes_exe=exe,
            mode=req.mode,
            bank_id=req.bank_id,
            api_url=req.api_url,
            api_key=req.api_key,
            install_plugin=req.install_plugin,
            deploy_container=req.deploy_container,
                        llm_model=req.llm_model,
                        llm_provider=req.llm_provider,
                        llm_base_url=req.llm_base_url,
                        restart=req.restart,
                        hub_port=swarm.HUB_PORT,
            memory_enabled=req.memory_enabled,
            user_profile_enabled=req.user_profile_enabled,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/hermes/plugins/{plugin_id}/disable")
async def disable_hermes_plugin(plugin_id: str, req: HermesPluginDisableRequest) -> dict[str, Any]:
    """Disable an active Hermes plugin in config.yaml (and optionally stop its container)."""
    if plugin_id != "hindsight":
        raise HTTPException(status_code=404, detail=f"Plugin de Hermes no soportado: {plugin_id}")
    exe = _find_engine_path("hermes")
    return await asyncio.to_thread(
        hermes_plugins.disable_hindsight,
        hermes_home=HERMES_CONFIG_PATH.parent,
        hermes_exe=exe,
        stop_container=req.stop_container,
    )


@app.post("/api/hub/restart")
async def hub_restart() -> dict[str, Any]:
    """Restart the SlickHub uvicorn server cleanly in the background."""
    try:
        return _os.restart_hub(os.getpid(), _get_hub_port(), BASE_DIR, sys.executable, host=_get_hub_host())
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/system/shutdown")
async def system_shutdown() -> dict[str, Any]:
    try:
        return _os.shutdown(10)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/system/restart")
async def system_restart() -> dict[str, Any]:
    try:
        return _os.reboot(10)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/system/cancel-power")
async def system_cancel_power() -> dict[str, Any]:
    try:
        return _os.cancel_power()
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


_ENV_PATH_KEYS: dict[str, str] = {
    "engines_dir": "HUB_ENGINES_DIR",
    "workspace_dir": "HUB_WORKSPACE_DIR",
    "basalt_root": "HUB_BASALT_ROOT",
    "basalt_ampere_root": "HUB_BASALT_AMPERE_ROOT",
    "strata_dir": "HUB_STRATA_DIR",
    "wizza_dir": "HUB_WIZZA_DIR",
    "qengine_dir": "HUB_QENGINE_DIR",
    "ocak_dir": "HUB_OCAK_DIR",
    "llama_dir": "HUB_LLAMA_DIR",
    "tempest_dir": "HUB_TEMPEST_DIR",
    "radiance_dir": "HUB_RADIANCE_DIR",
    "mirror_dir": "HUB_MIRROR_DIR",
    "comfyui_dir": "HUB_COMFYUI_DIR",
}


class ConfigUpdate(BaseModel):
    scan_paths: list[str]
    endpoints: list[dict[str, str]]
    model_extensions: list[str] | None = None
    download_dir: str | None = None
    hf_token: str | None = None
    engines_dir: str | None = None
    workspace_dir: str | None = None
    basalt_root: str | None = None
    basalt_ampere_root: str | None = None
    strata_dir: str | None = None
    wizza_dir: str | None = None
    qengine_dir: str | None = None
    ocak_dir: str | None = None
    llama_dir: str | None = None
    tempest_dir: str | None = None
    radiance_dir: str | None = None
    mirror_dir: str | None = None
    comfyui_dir: str | None = None
    pirateface_enabled: bool | None = None
    pirateface_hf_first: bool | None = None
    pirateface_no_upload: bool | None = None
    pirateface_max_upload_mbs: float | None = None
    pirateface_max_download_mbs: float | None = None
    max_concurrent_downloads: int | None = None
    hub_host: str | None = None
    hub_port: int | None = None
    basalt_port: int | None = None


@app.post("/api/config")
async def update_config(payload: ConfigUpdate) -> dict[str, Any]:
    cfg = load_config()
    cfg["scan_paths"] = [p.strip() for p in payload.scan_paths if p.strip()]
    cfg["endpoints"] = payload.endpoints
    if payload.model_extensions:
        cfg["model_extensions"] = [e.strip().lower() for e in payload.model_extensions if e.strip()]
    if payload.download_dir is not None:
        cfg["download_dir"] = payload.download_dir.strip() or _default_download_dir()
    if payload.hf_token is not None:
        cfg["hf_token"] = payload.hf_token.strip()
    restart_required = False
    for key in _ENV_PATH_KEYS:
        val = getattr(payload, key, None)
        if val is not None:
            cleaned = val.strip()
            prev = str(cfg.get(key) or "").strip()
            if cleaned != prev:
                restart_required = True
            if cleaned:
                cfg[key] = cleaned
            else:
                cfg.pop(key, None)
    if payload.pirateface_enabled is not None:
        cfg["pirateface_enabled"] = bool(payload.pirateface_enabled)
    if payload.pirateface_hf_first is not None:
        cfg["pirateface_hf_first"] = bool(payload.pirateface_hf_first)
    if payload.pirateface_no_upload is not None:
        cfg["pirateface_no_upload"] = bool(payload.pirateface_no_upload)
    if payload.pirateface_max_upload_mbs is not None:
        cfg["pirateface_max_upload_mbs"] = max(0.0, float(payload.pirateface_max_upload_mbs))
    if payload.pirateface_max_download_mbs is not None:
        cfg["pirateface_max_download_mbs"] = max(0.0, float(payload.pirateface_max_download_mbs))
    if payload.max_concurrent_downloads is not None:
        cfg["max_concurrent_downloads"] = max(1, min(6, int(payload.max_concurrent_downloads)))
    if payload.hub_host is not None:
        raw_host = payload.hub_host.strip()
        if raw_host not in ALLOWED_HUB_HOSTS:
            raise HTTPException(status_code=400, detail="hub_host inválido: usa '127.0.0.1' o '0.0.0.0'.")
        cfg["hub_host"] = raw_host
    if payload.hub_port is not None:
        if not (1024 <= int(payload.hub_port) <= 65535):
            raise HTTPException(status_code=400, detail="hub_port inválido (1024–65535).")
        cfg["hub_port"] = int(payload.hub_port)
    if payload.basalt_port is not None:
        if not (1024 <= int(payload.basalt_port) <= 65535):
            raise HTTPException(status_code=400, detail="basalt_port inválido (1024–65535).")
        cfg["basalt_port"] = int(payload.basalt_port)
    save_config(cfg)
    _pump_download_queue()
    return {"ok": True, "config": cfg, "restart_required": restart_required}


# ---------------------------------------------------------------------------
# Curated Model Catalog (hardware fit evaluated dynamically per machine)
# ---------------------------------------------------------------------------

CURATED_CATALOG: list[dict[str, Any]] = [
    {
        "id": "qwen4-stq-12gb",
        "title": "Qwen4-35B-A3B · STQ 2.75 bpw",
        "badge": "RECOMENDADO",
        "badge_type": "ok",
        "repo": "florian862-art/Qwen4-35B-A3B-STQ-Basalt",
        "filename": "Qwen4-35B-A3B-STQ-2.750bpw-12GB.basalt",
        "size_human": "25.6 GiB",
        "size_bytes": 27509000000,
        "formula": "basalt-ada",
        "fit": "12 GB VRAM + RAM (PLE)",
        "ctx": "131K–1M",
        "desc": "MoE 35B (3B activos). El punto dulce para Pi y Hermes con 131K de contexto.",
    },
    {
        "id": "qwen4-stq-24gb",
        "title": "Qwen4-35B-A3B · STQ 4.00 bpw",
        "badge": "MÁX. CALIDAD",
        "badge_type": "formula",
        "repo": "florian862-art/Qwen4-35B-A3B-STQ-Basalt",
        "filename": "Qwen4-35B-A3B-STQ-4.000bpw-24GB.basalt",
        "size_human": "30.3 GiB",
        "size_bytes": 32534000000,
        "formula": "basalt-ada",
        "fit": "12 GB VRAM + 64 GB RAM",
        "ctx": "262K–1M",
        "desc": "Trellis 4 bpw para mejor tool-calling y código. Reparte expertos en tus 64 GB RAM.",
    },
    {
        "id": "qwen4-nvfp4",
        "title": "Qwen4-35B-A3B · NVFP4",
        "badge": "OFICIAL",
        "badge_type": "formula",
        "repo": "jesdga/Qwen4-35B-A3B-Basalt",
        "filename": "Qwen4-35B-A3B-NVFP4.basalt",
        "size_human": "~28 GiB",
        "size_bytes": 0,
        "formula": "basalt-ada",
        "fit": "12 GB VRAM + 64 GB RAM",
        "ctx": "262K–1M",
        "desc": "Pack oficial NVFP4 con DFlash 2, MTP y torre de visión integrada.",
    },
    {
        "id": "muse-stq-250",
        "title": "Muse Glimmer 1.5 · 30B (2.50 bpw)",
        "badge": "12 GB DENSO",
        "badge_type": "standby",
        "repo": "florian862-art/Muse-Glimmer-1.5-30B-STQ-Basalt",
        "filename": "Muse-Glimmer-1.5-30B-STQ-2.50bpw-Attn3.00.basalt",
        "size_human": "12.4 GiB",
        "size_bytes": 13303000000,
        "formula": "basalt-ada",
        "fit": "12 GB (--spec 0)",
        "ctx": "128K",
        "desc": "Supera al hack IQ3_XXS: texto + 128K KV en 12 GB con trellis rotado.",
    },
    {
        "id": "muse-stq-200",
        "title": "Muse Glimmer 1.5 · 30B (2.00 bpw)",
        "badge": "ALL-IN VISIÓN",
        "badge_type": "standby",
        "repo": "florian862-art/Muse-Glimmer-1.5-30B-STQ-Basalt",
        "filename": "Muse-Glimmer-1.5-30B-STQ-2.00bpw-Attn2.50.basalt",
        "size_human": "10.9 GiB",
        "size_bytes": 11736000000,
        "formula": "basalt-ada",
        "fit": "12 GB all-in",
        "ctx": "128K",
        "desc": "Cabe entero con DFlash 2 + Visión + 128K KV en GPUs de 12 GB VRAM.",
    },
    {
        "id": "nemochonk-95b",
        "title": "Mistral 5 Nano · NemoChonk 95B",
        "badge": "GIGANTE MoE",
        "badge_type": "strata",
        "repo": "jesdga/Mistral-5-Nano-Basalt",
        "filename": "Mistral-5-Nano-Preview-MXFP4.basalt",
        "size_human": "55.2 GiB",
        "size_bytes": 59217000000,
        "formula": "basalt-ada",
        "fit": "12 GB VRAM + 64 GB RAM",
        "ctx": "1M",
        "desc": "95B total / ~7B activos en MXFP4. Con visión y MTP; exprime tus 64 GB RAM.",
    },
    {
        "id": "unsloth-qwen4-gguf",
        "title": "Qwen4-35B-A3B · Dynamic GGUF",
        "badge": "UNSLOTH GGUF",
        "badge_type": "ok",
        "repo": "unsloth/Qwen4-35B-A3B-GGUF",
        "filename": "",
        "size_human": "Elegir quant",
        "size_bytes": 0,
        "formula": "unsloth / gguf",
        "fit": "12 GB VRAM + 64 GB RAM",
        "ctx": "1M",
        "desc": "GGUFs dinámicos oficiales de Unsloth (MTP y offloading). Sirve en Unsloth Desktop, Ollama o llama-server.",
    },
    {
        "id": "unsloth-muse-gguf",
        "title": "Muse Glimmer 1.5 · 30B GGUF",
        "badge": "UNSLOTH GGUF",
        "badge_type": "standby",
        "repo": "unsloth/Muse-Glimmer-1.5-30B-GGUF",
        "filename": "",
        "size_human": "Elegir quant",
        "size_bytes": 0,
        "formula": "unsloth / gguf",
        "fit": "12 GB (IQ3_XXS)",
        "ctx": "131K",
        "desc": "Repo oficial Unsloth de Muse Glimmer 1.5 (incluye los IQ3_XXS para 12 GB VRAM).",
    },
    {
        "id": "unsloth-qwen35-9b",
        "title": "Qwen3.5-9B · Dynamic GGUF",
        "badge": "100% VRAM",
        "badge_type": "ok",
        "repo": "unsloth/Qwen3.5-9B-GGUF",
        "filename": "",
        "size_human": "Elegir quant (~6–9 GB)",
        "size_bytes": 0,
        "formula": "unsloth / gguf",
        "fit": "12 GB VRAM puro",
        "ctx": "32K–64K",
        "desc": "Ultrarrápido 100% en 12 GB VRAM con margen para KV cache. Genial para Pi.",
    },
    {
        "id": "wizza-qwen4-uncensored",
        "title": "Qwen4-35B-A3B · Uncensored GGUF",
        "badge": "WIZZA · RECOM.",
        "badge_type": "ok",
        "repo": "AtomicChat/Qwen4-35B-A3B-Uncensored-GGUF",
        "filename": "",
        "size_human": "Elegir quant (AD-IQ4_XS)",
        "size_bytes": 0,
        "formula": "wizza",
        "fit": "12 GB VRAM + 64 GB RAM",
        "ctx": "128K–262K",
        "desc": "Recomendado para Wizza Engine (Auto Pack directo). Descarga las 2 partes de AD-IQ4_XS juntas.",
    },
    {
        "id": "wizza-muse-uncensored",
        "title": "Muse Glimmer 1.5 · 30B Uncensored",
        "badge": "WIZZA GGUF",
        "badge_type": "standby",
        "repo": "AtomicChat/Muse-Glimmer-1.5-30B-Uncensored-GGUF",
        "filename": "",
        "size_human": "Elegir quant (IQ2_S)",
        "size_bytes": 0,
        "formula": "wizza",
        "fit": "12 GB VRAM",
        "ctx": "128K",
        "desc": "Muse Glimmer 1.5 uncensored de AtomicChat para Wizza Engine (quant sugerido: IQ2_S).",
    },
    {
        "id": "wizza-nemochonk-uncensored",
        "title": "NemoChonk Nano 95B · Uncensored",
        "badge": "WIZZA · GIGANTE",
        "badge_type": "strata",
        "repo": "AtomicChat/NemoChonk-Nano-95B-A7B-Uncensored-GGUF",
        "filename": "",
        "size_human": "Elegir quant (IQ2_XXS)",
        "size_bytes": 0,
        "formula": "wizza",
        "fit": "12 GB VRAM + 64 GB RAM",
        "ctx": "128K–1M",
        "desc": "NemoChonk 95B A7B uncensored de AtomicChat para Wizza Engine (quant sugerido: IQ2_XXS).",
    },
    {
        "id": "wizza-qwen38-flash-next",
        "title": "Qwen3.8 Flash Next · Abliterated",
        "badge": "WIZZA GGUF",
        "badge_type": "formula",
        "repo": "SC117/Qwen3.8-Flash-Next-GSQ-RCO-abliterated-GGUF",
        "filename": "",
        "size_human": "Elegir quant (IQ2_XS)",
        "size_bytes": 0,
        "formula": "wizza",
        "fit": "12 GB VRAM + 64 GB RAM",
        "ctx": "128K",
        "desc": "Qwen3.8 Flash Next para Wizza Engine.",
    },
    {
        "id": "tempest-qwen4-nvfp4",
        "title": "Qwen4-35B-A3B · NVFP4 (AMD Tempest)",
        "badge": "TEMPEST · AMD",
        "badge_type": "ok",
        "repo": "jesdga/Qwen4-35B-A3B-Basalt",
        "filename": "Qwen4-35B-A3B-NVFP4.basalt",
        "size_human": "~28 GiB",
        "size_bytes": 0,
        "formula": "tempest",
        "fit": "16 GB VRAM + 32 GB RAM (HIP)",
        "ctx": "262K–512K",
        "desc": "Modelo estrella en benchmarks de Tempest para RX 9070 XT (~185–250 tok/s, picos >660 tok/s con speculative decoding).",
    },
    {
        "id": "tempest-muse-stq-250",
        "title": "Muse Glimmer 1.5 · 30B (AMD Tempest)",
        "badge": "TEMPEST · 16 GB",
        "badge_type": "ok",
        "repo": "florian862-art/Muse-Glimmer-1.5-30B-STQ-Basalt",
        "filename": "Muse-Glimmer-1.5-30B-STQ-2.50bpw-Attn3.00.basalt",
        "size_human": "12.4 GiB",
        "size_bytes": 13303000000,
        "formula": "tempest",
        "fit": "16 GB VRAM puro (HIP)",
        "ctx": "128K",
        "desc": "Entra entero en los 16 GB VRAM de una RX 9070 XT con margen para KV cache y speculative decoding en Tempest.",
    },
    {
        "id": "ocak-qwen3-30b-a3b",
        "title": "Qwen3-30B-A3B · Dynamic GGUF (Ocak)",
        "badge": "OCAK · VULKAN",
        "badge_type": "ok",
        "repo": "unsloth/Qwen3-30B-A3B-GGUF",
        "filename": "",
        "size_human": "Elegir quant (~18 GB Q4_K_M)",
        "size_bytes": 0,
        "formula": "ocak",
        "fit": "16 GB VRAM + 32 GB DDR5",
        "ctx": "32K–128K",
        "desc": "MoE 30B (~3.3B activos) ideal para Ocak Vulkan: rápido con offload ligero a 32 GB DDR5.",
    },
    {
        "id": "llama-qwen3-14b",
        "title": "Qwen3-14B · Dynamic GGUF (Vulkan)",
        "badge": "100% VRAM · AMD",
        "badge_type": "ok",
        "repo": "unsloth/Qwen3-14B-GGUF",
        "filename": "",
        "size_human": "Elegir quant (~9 GB Q4_K_M)",
        "size_bytes": 0,
        "formula": "llama-server",
        "fit": "16 GB VRAM puro (Vulkan)",
        "ctx": "32K–64K",
        "desc": "14B denso que cabe entero en 16 GB VRAM con KV cache Q4 y FlashAttention en llama-server Vulkan.",
    },
    {
        "id": "llama-mistral-small-24b",
        "title": "Mistral Small 3.1 · 24B GGUF (Vulkan)",
        "badge": "16 GB · VISIÓN",
        "badge_type": "formula",
        "repo": "unsloth/Mistral-Small-3.1-24B-Instruct-2503-GGUF",
        "filename": "",
        "size_human": "Elegir quant (~14 GB Q4_K_M)",
        "size_bytes": 0,
        "formula": "llama-server",
        "fit": "16 GB VRAM (contexto moderado)",
        "ctx": "16K–32K",
        "desc": "24B multimodal (texto + visión) Apache 2.0; Q4_K_M entra en 16 GB VRAM con llama-server Vulkan.",
    },
    {
        "id": "tempest-qwen4-abliterated",
        "title": "Qwen4-35B-A3B · Abliterated (Basalt/Tempest)",
        "badge": "QWEN4 · HIP/CUDA",
        "badge_type": "ok",
        "repo": "SC117/Qwen4-35B-A3B-abliterated-Basalt",
        "filename": "",
        "size_human": "Elegir pack .basalt",
        "size_bytes": 0,
        "formula": "tempest",
        "fit": "16 GB VRAM + 32 GB RAM",
        "ctx": "262K–512K",
        "desc": "Qwen4 35B-A3B abliterated en formato .basalt; compatible con Tempest (AMD HIP) y Basalt (NVIDIA).",
    },
    {
        "id": "tempest-qwen38-flash-next",
        "title": "Qwen3.8-Flash-Next · Basalt",
        "badge": "QWEN3.8 · NUEVO",
        "badge_type": "ok",
        "repo": "jesdga/Qwen3.8-Flash-Next-Basalt",
        "filename": "",
        "size_human": "Elegir pack .basalt",
        "size_bytes": 0,
        "formula": "tempest",
        "fit": "16 GB VRAM + 32 GB RAM",
        "ctx": "262K",
        "desc": "Qwen3.8 Flash Next MoE en .basalt (NVFP4 / UD / Q8_0) para Tempest (AMD) o Basalt.",
    },
    {
        "id": "ocak-qwen38-flash-next-gguf",
        "title": "Qwen3.8-Flash-Next · Dynamic GGUF",
        "badge": "OCAK · QWEN3.8",
        "badge_type": "ok",
        "repo": "unsloth/Qwen3.8-Flash-Next-GGUF",
        "filename": "",
        "size_human": "Elegir quant GGUF",
        "size_bytes": 0,
        "formula": "ocak",
        "fit": "16 GB VRAM + 32 GB DDR5",
        "ctx": "128K–262K",
        "desc": "GGUFs dinámicos de Unsloth para Qwen3.8 Flash Next; ideal para Ocak (Vulkan) y llama-server.",
    },
    {
        "id": "tempest-gemma4-basalt",
        "title": "Gemma 4 · Basalt Pack",
        "badge": "GEMMA 4 · NUEVO",
        "badge_type": "ok",
        "repo": "jesdga/Gemma-4-Basalt",
        "filename": "",
        "size_human": "Elegir pack .basalt",
        "size_bytes": 0,
        "formula": "tempest",
        "fit": "16 GB VRAM (AMD HIP)",
        "ctx": "128K",
        "desc": "Gemma 4 empaquetado en .basalt para Tempest (AMD) y Basalt (NVIDIA).",
    },
    {
        "id": "basalt-gemma4-pack",
        "title": "Gemma 4 · Basalt (Ada / Ampere)",
        "badge": "GEMMA 4 · BASALT",
        "badge_type": "ok",
        "repo": "jesdga/Gemma-4-Basalt",
        "filename": "",
        "size_human": "Elegir pack .basalt",
        "size_bytes": 0,
        "formula": "basalt-ada",
        "fit": "12–16 GB VRAM (NVIDIA)",
        "ctx": "128K",
        "desc": "Gemma 4 en formato .basalt para Basalt-Ada (RTX 40xx) y Basalt-Ampere (RTX 30xx).",
    },
    {
        "id": "wizza-gemma4-26b-a4b",
        "title": "Gemma 4 26B-A4B · Wizza GGUF",
        "badge": "WIZZA · GEMMA 4",
        "badge_type": "ok",
        "repo": "unsloth/gemma-4-26B-A4B-it-GGUF",
        "filename": "",
        "size_human": "Elegir quant GGUF",
        "size_bytes": 0,
        "formula": "wizza",
        "fit": "12–16 GB VRAM + RAM",
        "ctx": "128K",
        "desc": "Gemma 4 MoE (26B total / 4B activos) en GGUF para Wizza Engine (Auto Pack / AutoTune).",
    },
    {
        "id": "wizza-gemma4-12b-qat",
        "title": "Gemma 4 12B QAT · Wizza GGUF",
        "badge": "WIZZA · 12 GB",
        "badge_type": "ok",
        "repo": "google/gemma-4-12B-it-qat-q4_0-gguf",
        "filename": "",
        "size_human": "~7.5 GiB (Q4_0)",
        "size_bytes": 0,
        "formula": "wizza",
        "fit": "12 GB VRAM puro",
        "ctx": "128K",
        "desc": "Gemma 4 12B QAT oficial de Google (Q4_0); cabe entero en 12 GB VRAM en Wizza o llama-server.",
    },
    {
        "id": "ocak-gemma4-26b-a4b",
        "title": "Gemma 4 26B-A4B · Dynamic GGUF",
        "badge": "GEMMA 4 · MoE",
        "badge_type": "ok",
        "repo": "unsloth/gemma-4-26B-A4B-it-GGUF",
        "filename": "",
        "size_human": "Elegir quant (~14–16 GB Q4)",
        "size_bytes": 0,
        "formula": "ocak",
        "fit": "16 GB VRAM + 32 GB DDR5",
        "ctx": "128K",
        "desc": "Gemma 4 MoE (26B total / 4B activos): entra en 16 GB VRAM en Q4 y vuela en Ocak / llama-server Vulkan.",
    },
    {
        "id": "tempest-nemochonk-95b",
        "title": "Mistral 5 Nano · NemoChonk 95B (Tempest)",
        "badge": "MISTRAL 5 · 95B",
        "badge_type": "strata",
        "repo": "jesdga/Mistral-5-Nano-Basalt",
        "filename": "Mistral-5-Nano-Preview-MXFP4.basalt",
        "size_human": "55.2 GiB",
        "size_bytes": 59217000000,
        "formula": "tempest",
        "fit": "16 GB VRAM + 32–64 GB RAM",
        "ctx": "1M",
        "desc": "Mistral 5 Nano / NemoChonk 95B-A7B en MXFP4 (.basalt) con visión y MTP.",
    },
    {
        "id": "ocak-nemochonk-gguf",
        "title": "NemoChonk Nano 95B-A7B · Preview GGUF",
        "badge": "MISTRAL 5 · GGUF",
        "badge_type": "strata",
        "repo": "unsloth/NemoChonk-Nano-95B-A7B-Preview-GGUF",
        "filename": "",
        "size_human": "Elegir quant (IQ2/Q4)",
        "size_bytes": 0,
        "formula": "ocak",
        "fit": "16 GB VRAM + 32–64 GB RAM",
        "ctx": "128K–1M",
        "desc": "Mistral 5 Nano / NemoChonk 95B (~7B activos) en GGUF oficial de Unsloth para Ocak / llama-server / Strata.",
    },
    {
        "id": "tempest-muse-glimmer-official",
        "title": "Muse Glimmer 1.5 · 30B Basalt (+DFlash 2)",
        "badge": "MUSE 1.5 · DFLASH2",
        "badge_type": "ok",
        "repo": "jesdga/Muse-Glimmer-1.5-Basalt",
        "filename": "",
        "size_human": "Elegir pack .basalt",
        "size_bytes": 0,
        "formula": "tempest",
        "fit": "16 GB VRAM (AMD HIP)",
        "ctx": "128K",
        "desc": "Muse Glimmer 1.5 30B en .basalt con drafter DFlash 2 incluido para speculative decoding en Tempest / Basalt.",
    },
    {
        "id": "llama-muse-glimmer-meta-gguf",
        "title": "Muse Glimmer 1.5 · 30B (Meta GGUF)",
        "badge": "MUSE 1.5 · META",
        "badge_type": "formula",
        "repo": "meta-models/Muse-Glimmer-1.5-30B-GGUF",
        "filename": "",
        "size_human": "Elegir quant GGUF",
        "size_bytes": 0,
        "formula": "llama-server",
        "fit": "16 GB VRAM (IQ3/IQ4) + RAM",
        "ctx": "128K",
        "desc": "Repo oficial de Meta para Muse Glimmer 1.5 30B en GGUF (compatible con llama-server Vulkan y Ocak).",
    },
    {
        "id": "muse-glimmer-yuri-1m",
        "title": "Muse Glimmer 1.5 · 30B YURI-1M",
        "badge": "YURI · 1M VRAM",
        "badge_type": "ok",
        "repo": "nexuslink/Muse-Glimmer-1.5-30B-YURI-1M",
        "filename": "",
        "size_human": "Elegir quant (IQ2_XS–IQ4_XS)",
        "size_bytes": 0,
        "formula": "llama-server",
        "fit": "16 GB VRAM (14.34 GiB @ 1M)",
        "ctx": "1M",
        "desc": "Muse Glimmer 1.5 30B optimizado con KVQSA v2, INT8 Tensor Cores y DFlash-2: 1M de contexto en VRAM pura (~14.34 GiB en GPUs de 16 GB).",
    },
    # ---- Apple Silicon / MTPLX nativos (con cabezas MTP reales) ----
    {
        "id": "mtplx-qwen35-4b-v2",
        "title": "Qwen3.5-4B · MTPLX Optimized Speed V2",
        "badge": "MTPLX ★ 16GB",
        "badge_type": "ok",
        "repo": "Youssofal/Qwen3.5-4B-MTPLX-Optimized-Speed-V2",
        "filename": "",
        "size_human": "~3.5 GiB",
        "size_bytes": 0,
        "formula": "mtplx",
        "fit": "Mac ≥ 16 GB (M4 Air / Mini base)",
        "ctx": "32K–128K",
        "desc": "Cabeza MTP nativa real (V2) para MTPLX: aceleración especulativa en tu M4 sin modo AR lento.",
    },
    {
        "id": "mtplx-qwen35-9b",
        "title": "Qwen3.5-9B · MTPLX Optimized Speed",
        "badge": "MTPLX ★ 16GB",
        "badge_type": "ok",
        "repo": "Youssofal/Qwen3.5-9B-MTPLX-Optimized-Speed",
        "filename": "",
        "size_human": "~6.2 GiB",
        "size_bytes": 0,
        "formula": "mtplx",
        "fit": "Mac ≥ 16 GB (M4 Air / Mini base)",
        "ctx": "32K–128K",
        "desc": "9B con cabeza MTP nativa para MTPLX: el más potente con aceleración especulativa en 16 GB.",
    },
    {
        "id": "mtplx-mimo-v26-9b",
        "title": "MiMo-V2.6-Qwen-9B · MTPLX Speed",
        "badge": "MTPLX 16GB",
        "badge_type": "ok",
        "repo": "Youssofal/MiMo-V2.6-Qwen-9B-MTPLX-Optimized-Speed",
        "filename": "",
        "size_human": "~6.2 GiB",
        "size_bytes": 0,
        "formula": "mtplx",
        "fit": "Mac ≥ 16 GB (M4 Air / Mini base)",
        "ctx": "32K–128K",
        "desc": "MiMo V2.6 9B con MTP nativo optimizado para velocidad en Apple Silicon.",
    },
    # ---- Apple Silicon / MLX: 16 GB (M4 MacBook Air / Mac mini base) ----
    {
        "id": "mlx-gemma4-e4b-4bit",
        "title": "Gemma 4 E4B · MLX 4-bit",
        "badge": "MLX 16GB",
        "badge_type": "ok",
        "repo": "mlx-community/gemma-4-e4b-it-4bit",
        "filename": "",
        "size_human": "~3.5 GiB",
        "size_bytes": 0,
        "formula": "mlx-lm / omlx",
        "fit": "Mac ≥ 16 GB (M4 Air / Mini base)",
        "ctx": "32K–128K",
        "desc": "Ligero, muy rápido y cero swap en Macs de 16 GB con navegador + IDE abiertos. Ideal para Air sin ventilador.",
    },
    {
        "id": "mlx-ministral3-3b-4bit",
        "title": "Ministral 3 3B Instruct · MLX 4-bit",
        "badge": "MLX 16GB",
        "badge_type": "ok",
        "repo": "mlx-community/Ministral-3-3B-Instruct-2512-4bit",
        "filename": "",
        "size_human": "~2.2 GiB",
        "size_bytes": 0,
        "formula": "mlx-lm / omlx",
        "fit": "Mac ≥ 8–16 GB (M4 Air / Mini base)",
        "ctx": "32K–128K",
        "desc": "Ultrarrápido para tareas ágiles y resúmenes con mínimo consumo de memoria unificada.",
    },
    {
        "id": "mlx-qwen35-4b-optiq-4bit",
        "title": "Qwen3.5-4B · MLX OptiQ 4-bit",
        "badge": "MLX 16GB",
        "badge_type": "ok",
        "repo": "mlx-community/Qwen3.5-4B-OptiQ-4bit",
        "filename": "",
        "size_human": "~3.0 GiB",
        "size_bytes": 0,
        "formula": "mlx-lm / omlx / mtplx",
        "fit": "Mac ≥ 16 GB (M4 Air / Mini base)",
        "ctx": "32K–128K",
        "desc": "Cuantización mixta OptiQ para Apple Silicon: excelente velocidad y calidad sin presión de RAM.",
    },
    {
        "id": "mlx-qwen35-9b-optiq-4bit",
        "title": "Qwen3.5-9B · MLX OptiQ 4-bit",
        "badge": "MLX ★ 16GB",
        "badge_type": "ok",
        "repo": "mlx-community/Qwen3.5-9B-OptiQ-4bit",
        "filename": "",
        "size_human": "~6.0 GiB",
        "size_bytes": 0,
        "formula": "mlx-lm / omlx / mtplx",
        "fit": "Mac ≥ 16 GB (M4 Air / Mini base)",
        "ctx": "32K–128K",
        "desc": "Favorito para M4 Air / Mini 16 GB: gran equilibrio entre razonamiento, código y margen de memoria.",
    },
    {
        "id": "mlx-gemma4-12b-4bit",
        "title": "Gemma 4 12B · MLX 4-bit",
        "badge": "MLX 16GB+",
        "badge_type": "standby",
        "repo": "mlx-community/gemma-4-12B-4bit",
        "filename": "",
        "size_human": "~7.8 GiB",
        "size_bytes": 0,
        "formula": "mlx-lm / omlx",
        "fit": "Mac ≥ 16–24 GB (Air/Mini con ctx moderado)",
        "ctx": "32K–64K",
        "desc": "Muy capaz para redacción y chat general; en 16 GB conviene cerrar apps pesadas y moderar el contexto.",
    },
    {
        "id": "mlx-ministral3-14b-4bit",
        "title": "Ministral 3 14B Instruct · MLX 4-bit",
        "badge": "MLX 16GB+",
        "badge_type": "standby",
        "repo": "mlx-community/Ministral-3-14B-Instruct-2512-4bit",
        "filename": "",
        "size_human": "~8.8 GiB",
        "size_bytes": 0,
        "formula": "mlx-lm / omlx",
        "fit": "Mac ≥ 16–24 GB (justo en 16 GB)",
        "ctx": "32K",
        "desc": "Gran calidad de instrucciones y razonamiento en 14B. En 16 GB va justo; óptimo en 24 GB+.",
    },
    # ---- Apple Silicon / MLX: 24–32 GB (M4 Pro / Mac mini 24–32 GB) ----
    {
        "id": "mlx-gemma4-26b-a4b-4bit",
        "title": "Gemma 4 26B-A4B MoE · MLX 4-bit",
        "badge": "MLX 24GB+",
        "badge_type": "formula",
        "repo": "mlx-community/gemma-4-26b-a4b-it-4bit",
        "filename": "",
        "size_human": "~15.5 GiB",
        "size_bytes": 0,
        "formula": "mlx-lm / omlx",
        "fit": "Mac ≥ 24–32 GB (M4 Pro / Mini 24GB+)",
        "ctx": "32K–128K",
        "desc": "MoE rápido (4B activos) para Macs de 24–32 GB. Excede la memoria útil de un Air/Mini de 16 GB.",
    },
    {
        "id": "mlx-gemma4-31b-4bit",
        "title": "Gemma 4 31B · MLX 4-bit",
        "badge": "MLX ≥32GB",
        "badge_type": "formula",
        "repo": "mlx-community/gemma-4-31b-it-4bit",
        "filename": "",
        "size_human": "~18 GiB",
        "size_bytes": 0,
        "formula": "mlx-vlm / omlx",
        "fit": "Mac ≥ 32–64 GB (M4 Pro / Max)",
        "ctx": "128K",
        "desc": "Gemma 4 31B denso 4-bit para Apple Silicon (mlx-vlm / omlx).",
    },
    {
        "id": "mlx-qwen4-35b-a3b-3bit",
        "title": "Qwen4-35B-A3B · MLX 3-bit",
        "badge": "oMLX · 32GB",
        "badge_type": "ok",
        "repo": "mlx-community/Qwen4-35B-A3B-3bit",
        "filename": "",
        "size_human": "~25 GiB",
        "size_bytes": 0,
        "formula": "omlx / splash / mtplx",
        "fit": "Mac ≥ 32 GB (M4 Pro / Studio)",
        "ctx": "32K–128K",
        "desc": "Qwen4 MoE 35B (3B activos) en 3-bit para Macs de 32 GB con caché KV en SSD (oMLX) o Splash (macOS 26.4+).",
    },
    {
        "id": "mlx-qwen4-35b-a3b-4bit",
        "title": "Qwen4-35B-A3B · MLX 4-bit",
        "badge": "oMLX · 48GB",
        "badge_type": "ok",
        "repo": "mlx-community/Qwen4-35B-A3B-4bit",
        "filename": "",
        "size_human": "~32 GiB",
        "size_bytes": 0,
        "formula": "omlx / splash / mtplx",
        "fit": "Mac ≥ 48 GB (M4 Pro/Max / Studio)",
        "ctx": "32K–128K",
        "desc": "Qwen4 MoE 35B (3B activos) en 4-bit. Punto dulce para Macs Pro/Max/Studio con 48 GB+.",
    },
    {
        "id": "mlx-qwen3-30b-a3b",
        "title": "Qwen3-30B-A3B · MLX 4-bit",
        "badge": "MLX",
        "badge_type": "ok",
        "repo": "mlx-community/Qwen3-30B-A3B-4bit",
        "filename": "",
        "size_human": "~17 GiB",
        "size_bytes": 0,
        "formula": "mlx-lm",
        "fit": "Apple Silicon ≥ 24 GB",
        "ctx": "32K–128K",
        "desc": "MoE 30B (3B activos) en formato MLX 4-bit. Muy rápido en M2/M3/M4 Pro/Max para Swarm.",
    },
    {
        "id": "mlx-qwen25-32b",
        "title": "Qwen2.5-32B-Instruct · MLX 4-bit",
        "badge": "MLX",
        "badge_type": "formula",
        "repo": "mlx-community/Qwen2.5-32B-Instruct-4bit",
        "filename": "",
        "size_human": "~18 GiB",
        "size_bytes": 0,
        "formula": "mlx-lm",
        "fit": "Apple Silicon ≥ 32 GB",
        "ctx": "32K–128K",
        "desc": "Modelo denso de referencia para código y razonamiento en Mac con memoria unificada.",
    },
    {
        "id": "mlx-llama33-70b",
        "title": "Llama-3.3-70B-Instruct · MLX 4-bit",
        "badge": "MLX 70B",
        "badge_type": "formula",
        "repo": "mlx-community/Llama-3.3-70B-Instruct-4bit",
        "filename": "",
        "size_human": "~39 GiB",
        "size_bytes": 0,
        "formula": "mlx-lm",
        "fit": "Apple Silicon ≥ 64 GB",
        "ctx": "128K",
        "desc": "Modelo 70B en 4-bit para Mac Studio / Max con 64 GB+ de memoria unificada.",
    },
    {
        "id": "mlx-qwen25-vl-7b",
        "title": "Qwen2.5-VL-7B-Instruct · MLX 4-bit",
        "badge": "MLX VISIÓN",
        "badge_type": "standby",
        "repo": "mlx-community/Qwen2.5-VL-7B-Instruct-4bit",
        "filename": "",
        "size_human": "~5 GiB",
        "size_bytes": 0,
        "formula": "mlx-vlm",
        "fit": "Apple Silicon ≥ 16 GB",
        "ctx": "32K",
        "desc": "Modelo multimodal de visión compacto para servir con mlx-vlm en Mac.",
    },
]

SPECIALIST_CATALOG: list[dict[str, Any]] = [
    {
        "id": "flux-dev-q4",
        "title": "FLUX.1 Dev · Q4_K_M",
        "badge": "IMAGEN",
        "badge_type": "formula",
        "category": "Imagen",
        "repo": "city96/FLUX.1-dev-gguf",
        "filename": "flux1-dev-Q4_K_S.gguf",
        "size_human": "~6.8 GB",
        "size_bytes": 0,
        "formula": "ComfyUI / GGUF",
        "fit": "12 GB VRAM",
        "desc": "Referencia abierta en calidad y texto en imagen (1024×1024). Usar con T5-XXL Q5.",
    },
    {
        "id": "t5-xxl-q5",
        "title": "T5-XXL Encoder · Q5_K_M",
        "badge": "COMPLEMENTO",
        "badge_type": "standby",
        "category": "Imagen",
        "repo": "city96/t5-v1_1-xxl-encoder-gguf",
        "filename": "t5-v1_1-xxl-encoder-Q5_K_M.gguf",
        "size_human": "~3.4 GB",
        "size_bytes": 0,
        "formula": "ComfyUI / GGUF",
        "fit": "12 GB VRAM",
        "desc": "Text encoder cuantizado imprescindible para correr FLUX.1 en 12 GB sin OOM.",
    },
    {
        "id": "flux-schnell-q4",
        "title": "FLUX.1 Schnell · Q4_K_M",
        "badge": "4 STEPS",
        "badge_type": "ok",
        "category": "Imagen",
        "repo": "city96/FLUX.1-schnell-gguf",
        "filename": "flux1-schnell-Q4_K_S.gguf",
        "size_human": "~6.8 GB",
        "size_bytes": 0,
        "formula": "ComfyUI / GGUF",
        "fit": "12 GB VRAM",
        "desc": "Generación ultrarrápida en 4 pasos para bocetos e iteración instantánea.",
    },
    {
        "id": "trellis2-4b",
        "title": "TRELLIS.2 · 4B (Imagen → 3D)",
        "badge": "3D PBR",
        "badge_type": "strata",
        "category": "3D",
        "repo": "microsoft/TRELLIS.2-4B",
        "filename": "",
        "size_human": "Repo multi-archivo",
        "size_bytes": 0,
        "formula": "ComfyUI / Python",
        "fit": "10–12 GB (quant)",
        "desc": "Convierte imágenes en mallas 3D con materiales PBR (color, metallic, roughness).",
    },
    {
        "id": "ace-step-15",
        "title": "ACE-Step 1.5 (Música)",
        "badge": "MÚSICA",
        "badge_type": "ok",
        "category": "Música",
        "repo": "ACE-Music/Ace-Step1.5",
        "filename": "",
        "size_human": "Repo multi-archivo",
        "size_bytes": 0,
        "formula": "ACE-Step",
        "fit": "< 4 GB VRAM",
        "desc": "Generación musical ultrarrápida local. Encaja con tu carpeta ACE-Step-1.5.",
    },
    {
        "id": "heartmula-3b",
        "title": "HeartMuLa-oss-3B (Música)",
        "badge": "MÚSICA + LETRA",
        "badge_type": "formula",
        "category": "Música",
        "repo": "HeartMuLa/HeartMuLa-oss-3B",
        "filename": "",
        "size_human": "Repo multi-archivo",
        "size_bytes": 0,
        "formula": "HeartMuLa",
        "fit": "12 GB VRAM",
        "desc": "Canciones completas y covers con alineación de letra. Compatible con heartmula-lab.",
    },
    # ---- Voz / TTS / STT ----
    {
        "id": "spec-kokoro-82m",
        "title": "Kokoro-82M",
        "badge": "VOZ · TTS RÁPIDO",
        "badge_type": "ok",
        "category": "Voz / Audio",
        "repo": "hexgrad/Kokoro-82M",
        "filename": "",
        "size_human": "~0.35 GB",
        "size_bytes": 370000000,
        "formula": "TTS / ONNX / PyTorch",
        "fit": "CPU o < 2 GB VRAM",
        "desc": "TTS ultrarrápido y natural con excelentes reseñas. Ideal para asistentes de voz locales y diálogos de NPC en tiempo real.",
    },
    {
        "id": "spec-chatterbox",
        "title": "Chatterbox TTS",
        "badge": "VOZ · CLONACIÓN",
        "badge_type": "formula",
        "category": "Voz / Audio",
        "repo": "ResembleAI/chatterbox",
        "filename": "",
        "size_human": "Repo multi-archivo",
        "size_bytes": 0,
        "formula": "TTS / PyTorch",
        "fit": "6–8 GB VRAM",
        "desc": "Síntesis de voz expresiva con control emocional y clonación zero-shot open-source de Resemble AI.",
    },
    {
        "id": "spec-dia-16b",
        "title": "Dia-1.6B",
        "badge": "VOZ · DIÁLOGO",
        "badge_type": "formula",
        "category": "Voz / Audio",
        "repo": "nari-labs/Dia-1.6B",
        "filename": "",
        "size_human": "Repo multi-archivo",
        "size_bytes": 0,
        "formula": "TTS / PyTorch",
        "fit": "8–10 GB VRAM",
        "desc": "Genera conversaciones multi-hablante con entonación natural, pausas y risas a partir de un guion.",
    },
    {
        "id": "spec-whisper-v3-turbo",
        "title": "Whisper Large v3 Turbo",
        "badge": "VOZ · STT",
        "badge_type": "ok",
        "category": "Voz / Audio",
        "repo": "openai/whisper-large-v3-turbo",
        "filename": "",
        "size_human": "~1.6 GB",
        "size_bytes": 1700000000,
        "formula": "STT / Faster-Whisper",
        "fit": "4–6 GB VRAM",
        "desc": "Transcripción de voz a texto multilingüe muy rápida y precisa para dictado, subtítulos o entrada de agentes.",
    },
    # ---- Video ----
    {
        "id": "spec-wan21-13b",
        "title": "Wan 2.1 T2V 1.3B",
        "badge": "VIDEO · LIGERO",
        "badge_type": "ok",
        "category": "Video",
        "repo": "Wan-AI/Wan2.1-T2V-1.3B-Diffusers",
        "filename": "",
        "size_human": "Repo multi-archivo",
        "size_bytes": 0,
        "formula": "ComfyUI / Diffusers",
        "fit": "8 GB VRAM",
        "desc": "Generación de vídeo texto→vídeo muy bien valorada y optimizada para GPUs de consumo (8–12 GB VRAM).",
    },
    {
        "id": "spec-ltx-video",
        "title": "LTX-Video",
        "badge": "VIDEO · RÁPIDO",
        "badge_type": "formula",
        "category": "Video",
        "repo": "Lightricks/LTX-Video",
        "filename": "",
        "size_human": "Repo multi-archivo",
        "size_bytes": 0,
        "formula": "ComfyUI / Diffusers",
        "fit": "8–12 GB VRAM",
        "desc": "Generación rápida texto/imagen→vídeo con soporte nativo en ComfyUI para clips y prototipos visuales.",
    },
    {
        "id": "spec-hunyuan-video",
        "title": "HunyuanVideo",
        "badge": "VIDEO · CALIDAD PRO",
        "badge_type": "standby",
        "category": "Video",
        "repo": "tencent/HunyuanVideo",
        "filename": "",
        "size_human": "Repo multi-archivo",
        "size_bytes": 0,
        "formula": "ComfyUI (FP8/offload)",
        "fit": "12 GB VRAM + RAM",
        "desc": "Referente open-source en coherencia de movimiento y realismo (recomendado usar versión FP8/GGUF con offload).",
    },
    # ---- 3D / Edición 3D ----
    {
        "id": "spec-trellis-3d",
        "title": "TRELLIS (Image→3D)",
        "badge": "3D · PBR / GLB",
        "badge_type": "ok",
        "category": "3D / Edición",
        "repo": "microsoft/TRELLIS-image-large",
        "filename": "",
        "size_human": "Repo multi-archivo",
        "size_bytes": 0,
        "formula": "ComfyUI / PyTorch",
        "fit": "8–12 GB VRAM",
        "desc": "Convierte imágenes en assets 3D con malla limpia, texturas PBR y exportación GLB listos para Blender o Godot.",
    },
    {
        "id": "spec-hunyuan3d-2",
        "title": "Hunyuan3D-2",
        "badge": "3D · TEXTURIZADO",
        "badge_type": "formula",
        "category": "3D / Edición",
        "repo": "tencent/Hunyuan3D-2",
        "filename": "",
        "size_human": "Repo multi-archivo",
        "size_bytes": 0,
        "formula": "ComfyUI / PyTorch",
        "fit": "8–12 GB VRAM",
        "desc": "Generación y edición de mallas 3D de alta resolución con texturizado PBR muy valorado por artistas indie.",
    },
    {
        "id": "spec-triposr",
        "title": "TripoSR",
        "badge": "3D · INSTANTÁNEO",
        "badge_type": "ok",
        "category": "3D / Edición",
        "repo": "stabilityai/TripoSR",
        "filename": "",
        "size_human": "Repo multi-archivo",
        "size_bytes": 0,
        "formula": "ComfyUI / PyTorch",
        "fit": "6 GB VRAM",
        "desc": "Reconstrucción imagen→3D en menos de 1 segundo; ideal para blocking rápido y props de videojuegos.",
    },
    # ---- Juegos / SFX / NPC ----
    {
        "id": "spec-stable-audio-open",
        "title": "Stable Audio Open 1.0",
        "badge": "JUEGOS · SFX / FOLEY",
        "badge_type": "formula",
        "category": "Juegos",
        "repo": "stabilityai/stable-audio-open-1.0",
        "filename": "",
        "size_human": "Repo multi-archivo",
        "size_bytes": 0,
        "formula": "Diffusers / ComfyUI",
        "fit": "6–8 GB VRAM",
        "desc": "Genera efectos de sonido, impactos, pasos, ambientes y loops cortos estéreo para videojuegos y vídeo.",
    },
    {
        "id": "spec-qwen3-4b-npc",
        "title": "Qwen3-4B (NPC / Diálogo)",
        "badge": "JUEGOS · NPC",
        "badge_type": "ok",
        "category": "Juegos",
        "repo": "Qwen/Qwen3-4B-GGUF",
        "filename": "",
        "size_human": "~2.6 GB (Q4_K_M)",
        "size_bytes": 2800000000,
        "formula": "Ollama / llama-server / QEngine",
        "fit": "4–6 GB VRAM",
        "desc": "LLM compacto y muy ágil para diálogo de NPCs, misiones dinámicas y JSON estructurado en tiempo real dentro de juegos.",
    },
    # ---- Imagen extra (Generación y Edición) ----
    {
        "id": "spec-flux-schnell",
        "title": "FLUX.1 Schnell",
        "badge": "IMAGEN · 4 PASOS",
        "badge_type": "ok",
        "category": "Imagen",
        "repo": "black-forest-labs/FLUX.1-schnell",
        "filename": "",
        "size_human": "Repo multi-archivo",
        "size_bytes": 0,
        "formula": "ComfyUI / Diffusers",
        "fit": "8–12 GB VRAM (FP8)",
        "desc": "Generación en solo 4 pasos con licencia Apache 2.0. Ideal para iterar concepts y texturas rápido.",
    },
    {
        "id": "spec-flux-kontext-dev",
        "title": "FLUX.1 Kontext dev",
        "badge": "IMAGEN · EDICIÓN",
        "badge_type": "formula",
        "category": "Imagen",
        "repo": "black-forest-labs/FLUX.1-Kontext-dev",
        "filename": "",
        "size_human": "Repo multi-archivo",
        "size_bytes": 0,
        "formula": "ComfyUI / Diffusers",
        "fit": "12 GB VRAM (FP8)",
        "desc": "Edición guiada por instrucciones conservando personajes, estilo y composición. Top en consistencia visual.",
    },
    {
        "id": "spec-sd35-medium",
        "title": "Stable Diffusion 3.5 Medium",
        "badge": "IMAGEN · VERSÁTIL",
        "badge_type": "formula",
        "category": "Imagen",
        "repo": "stabilityai/stable-diffusion-3.5-medium",
        "filename": "",
        "size_human": "Repo multi-archivo",
        "size_bytes": 0,
        "formula": "ComfyUI / Diffusers",
        "fit": "8–10 GB VRAM",
        "desc": "Excelente equilibrio entre tipografía, anatomía y velocidad en GPUs de 8–12 GB.",
    },
    {
        "id": "spec-hidream-i1-fast",
        "title": "HiDream-I1-Fast",
        "badge": "IMAGEN · NUEVA CUÑA",
        "badge_type": "ok",
        "category": "Imagen",
        "repo": "HiDream-ai/HiDream-I1-Fast",
        "filename": "",
        "size_human": "Repo multi-archivo",
        "size_bytes": 0,
        "formula": "ComfyUI / Diffusers",
        "fit": "12 GB VRAM (FP8)",
        "desc": "Modelo moderno open-source con gran adherencia al prompt y generación rápida de alta calidad.",
    },
    {
        "id": "spec-omnigen2",
        "title": "OmniGen2",
        "badge": "IMAGEN · MULTIMODAL",
        "badge_type": "formula",
        "category": "Imagen",
        "repo": "OmniGen2/OmniGen2",
        "filename": "",
        "size_human": "Repo multi-archivo",
        "size_bytes": 0,
        "formula": "Diffusers / ComfyUI",
        "fit": "10–12 GB VRAM",
        "desc": "Edición unificada con referencias múltiples, inpainting y composición en un único modelo.",
    },
    # ---- Video extra ----
    {
        "id": "spec-wan21-i2v-14b",
        "title": "Wan 2.1 I2V 14B",
        "badge": "VIDEO · I2V TOP",
        "badge_type": "standby",
        "category": "Video",
        "repo": "Wan-AI/Wan2.1-I2V-14B-480P-Diffusers",
        "filename": "",
        "size_human": "Repo multi-archivo",
        "size_bytes": 0,
        "formula": "ComfyUI (FP8/GGUF)",
        "fit": "12 GB VRAM + RAM",
        "desc": "Anima cualquier imagen con excelente física y coherencia. Usa quant FP8/Q4 con offload para 12 GB.",
    },
    {
        "id": "spec-wan21-vace-13b",
        "title": "Wan 2.1 VACE 1.3B",
        "badge": "VIDEO · EDICIÓN",
        "badge_type": "ok",
        "category": "Video",
        "repo": "Wan-AI/Wan2.1-VACE-1.3B",
        "filename": "",
        "size_human": "Repo multi-archivo",
        "size_bytes": 0,
        "formula": "ComfyUI / Diffusers",
        "fit": "8 GB VRAM",
        "desc": "Edición de vídeo all-in-one (inpainting, extensión, control de pose/profundidad y referencias) muy ligera.",
    },
    {
        "id": "spec-cogvideox15-5b-i2v",
        "title": "CogVideoX 1.5 5B I2V",
        "badge": "VIDEO · I2V",
        "badge_type": "formula",
        "category": "Video",
        "repo": "zai-org/CogVideoX1.5-5B-I2V",
        "filename": "",
        "size_human": "Repo multi-archivo",
        "size_bytes": 0,
        "formula": "ComfyUI / Diffusers",
        "fit": "10–12 GB VRAM",
        "desc": "Clips de 5–10 s en mayor resolución a partir de un fotograma inicial con soporte en ComfyUI.",
    },
    {
        "id": "spec-skyreels-v2",
        "title": "SkyReels-V2 (Diffusion Forcing)",
        "badge": "VIDEO · LARGO",
        "badge_type": "standby",
        "category": "Video",
        "repo": "Skywork/SkyReels-V2-DF-1.3B-540P",
        "filename": "",
        "size_human": "Repo multi-archivo",
        "size_bytes": 0,
        "formula": "Diffusers / ComfyUI",
        "fit": "8–12 GB VRAM",
        "desc": "Variante 1.3B pensada para clips largos y narrativa secuencial sin disparar el uso de VRAM.",
    },
    # ---- Voz / Audio / Música extra ----
    {
        "id": "spec-f5-tts",
        "title": "F5-TTS",
        "badge": "VOZ · CLONACIÓN",
        "badge_type": "ok",
        "category": "Voz / Audio",
        "repo": "SWivid/F5-TTS",
        "filename": "",
        "size_human": "~1.3 GB",
        "size_bytes": 1400000000,
        "formula": "TTS / PyTorch",
        "fit": "4–6 GB VRAM",
        "desc": "Uno de los clonadores de voz zero-shot más valorados: natural, rápido y con gran comunidad.",
    },
    {
        "id": "spec-orpheus-3b-tts",
        "title": "Orpheus-3B TTS",
        "badge": "VOZ · EXPRESIVA",
        "badge_type": "formula",
        "category": "Voz / Audio",
        "repo": "canopylabs/orpheus-3b-0.1-ft",
        "filename": "",
        "size_human": "Repo multi-archivo",
        "size_bytes": 0,
        "formula": "TTS / vLLM / llama.cpp",
        "fit": "6–8 GB VRAM",
        "desc": "TTS basado en LLM con entonación muy humana y etiquetas de emoción para podcasts, vídeos y NPCs.",
    },
    {
        "id": "spec-spark-tts",
        "title": "Spark-TTS-0.5B",
        "badge": "VOZ · ULTRA LIGERO",
        "badge_type": "ok",
        "category": "Voz / Audio",
        "repo": "SparkAudio/Spark-TTS-0.5B",
        "filename": "",
        "size_human": "~1.0 GB",
        "size_bytes": 1100000000,
        "formula": "TTS / PyTorch",
        "fit": "2–4 GB VRAM",
        "desc": "Control fino de tono, velocidad y género con apenas VRAM. Muy útil para portátiles.",
    },
    {
        "id": "spec-parakeet-tdt-06b",
        "title": "Parakeet TDT 0.6B v2",
        "badge": "VOZ · STT NVIDIA",
        "badge_type": "ok",
        "category": "Voz / Audio",
        "repo": "nvidia/parakeet-tdt-0.6b-v2",
        "filename": "",
        "size_human": "~1.2 GB",
        "size_bytes": 1300000000,
        "formula": "NeMo / ONNX",
        "fit": "2–4 GB VRAM",
        "desc": "Transcripción ultrarrápida de NVIDIA con marcas de tiempo precisas y latencia mínima en GPU RTX.",
    },
    {
        "id": "spec-telegram-tinyasr",
        "title": "Telegram TinyASR",
        "badge": "VOZ · STT ULTRALIGERO",
        "badge_type": "ok",
        "category": "Voz / Audio",
        "repo": "TelegramMessenger/TinyASR",
        "filename": "",
        "size_human": "Variable (INT4/FP32)",
        "size_bytes": 0,
        "formula": "TinyASR / Safetensors / CPU",
        "fit": "CPU / On-device / Mac",
        "desc": "Reconocimiento de voz (ASR) multilingüe en streaming de Telegram Messenger, cuantizado a INT4 para ejecución ultraligera on-device (CPU o Apple Silicon).",
    },
    {
        "id": "spec-musicgen-medium",
        "title": "MusicGen Medium",
        "badge": "MÚSICA · LOOPS",
        "badge_type": "formula",
        "category": "Música",
        "repo": "facebook/musicgen-medium",
        "filename": "",
        "size_human": "~3.3 GB",
        "size_bytes": 3500000000,
        "formula": "Transformers / AudioCraft",
        "fit": "6–8 GB VRAM",
        "desc": "Bandas sonoras instrumentales, chiptune, synthwave y ambientes para prototipos de videojuegos.",
    },
    {
        "id": "spec-audioldm2",
        "title": "AudioLDM 2",
        "badge": "AUDIO · SFX",
        "badge_type": "formula",
        "category": "Voz / Audio",
        "repo": "cvssp/audioldm2",
        "filename": "",
        "size_human": "Repo multi-archivo",
        "size_bytes": 0,
        "formula": "Diffusers",
        "fit": "6–8 GB VRAM",
        "desc": "Genera efectos de sonido, foley y atmósferas a partir de descripciones de texto cortas.",
    },
    # ---- 3D / Visión Espacial / Edición ----
    {
        "id": "spec-instantmesh",
        "title": "InstantMesh",
        "badge": "3D · MULTIVISTA",
        "badge_type": "formula",
        "category": "3D / Edición",
        "repo": "TencentARC/InstantMesh",
        "filename": "",
        "size_human": "Repo multi-archivo",
        "size_bytes": 0,
        "formula": "PyTorch / ComfyUI",
        "fit": "8–12 GB VRAM",
        "desc": "Reconstruye mallas 3D coherentes a partir de una sola imagen usando difusión multivista.",
    },
    {
        "id": "spec-sf3d",
        "title": "Stable Fast 3D (SF3D)",
        "badge": "3D · GAME READY",
        "badge_type": "ok",
        "category": "3D / Edición",
        "repo": "stabilityai/stable-fast-3d",
        "filename": "",
        "size_human": "Repo multi-archivo",
        "size_bytes": 0,
        "formula": "PyTorch / ComfyUI",
        "fit": "6–8 GB VRAM",
        "desc": "Assets 3D con UV unwrapping, iluminación desenmarañada y materiales listos para motor de juegos en < 1 s.",
    },
    {
        "id": "spec-sam21-large",
        "title": "SAM 2.1 Hiera Large",
        "badge": "VISIÓN · SEGMENTACIÓN",
        "badge_type": "ok",
        "category": "3D / Edición",
        "repo": "facebook/sam2.1-hiera-large",
        "filename": "",
        "size_human": "~0.9 GB",
        "size_bytes": 950000000,
        "formula": "PyTorch / ComfyUI",
        "fit": "4–6 GB VRAM",
        "desc": "Segmentación y tracking de objetos en imagen y vídeo con precisión quirúrgica para VFX y máscaras.",
    },
    {
        "id": "spec-depth-anything-v2",
        "title": "Depth Anything V2 Large",
        "badge": "3D · PROFUNDIDAD",
        "badge_type": "ok",
        "category": "3D / Edición",
        "repo": "depth-anything/Depth-Anything-V2-Large-hf",
        "filename": "",
        "size_human": "~1.3 GB",
        "size_bytes": 1400000000,
        "formula": "Transformers / ComfyUI",
        "fit": "4–6 GB VRAM",
        "desc": "Mapas de profundidad de altísima nitidez para parallax, ControlNet, compositing y pipelines 3D.",
    },
    {
        "id": "spec-marigold-normals",
        "title": "Marigold Normals v1.1",
        "badge": "3D · PBR NORMALS",
        "badge_type": "formula",
        "category": "3D / Edición",
        "repo": "prs-eth/marigold-normals-v1-1",
        "filename": "",
        "size_human": "Repo multi-archivo",
        "size_bytes": 0,
        "formula": "Diffusers / ComfyUI",
        "fit": "6–8 GB VRAM",
        "desc": "Estima mapas de normales PBR para texturizado, relighting y assets de videojuegos desde fotos.",
    },
    {
        "id": "spec-birefnet",
        "title": "BiRefNet (Matting)",
        "badge": "EDICIÓN · RECORTE",
        "badge_type": "ok",
        "category": "3D / Edición",
        "repo": "ZhengPeng7/BiRefNet",
        "filename": "",
        "size_human": "~0.9 GB",
        "size_bytes": 950000000,
        "formula": "PyTorch / ComfyUI",
        "fit": "4 GB VRAM",
        "desc": "Eliminación de fondos de altísima precisión (cabello, transparencias, sprites y productos).",
    },
    # ---- Juegos / NPC / Código / RAG / OCR ----
    {
        "id": "spec-qwen3-8b-gguf",
        "title": "Qwen3-8B (NPC / Agentes)",
        "badge": "JUEGOS · 8B TOP",
        "badge_type": "ok",
        "category": "Juegos",
        "repo": "Qwen/Qwen3-8B-GGUF",
        "filename": "",
        "size_human": "~5.0 GB (Q4_K_M)",
        "size_bytes": 5400000000,
        "formula": "Ollama / llama-server / QEngine",
        "fit": "6–8 GB VRAM",
        "desc": "Excelente relación calidad/velocidad para NPCs complejos, narrativa ramificada y herramientas en el portátil.",
    },
    {
        "id": "spec-gemma3-4b-gguf",
        "title": "Gemma 3 4B IT (Visión/NPC)",
        "badge": "JUEGOS · MULTIMODAL",
        "badge_type": "formula",
        "category": "Juegos",
        "repo": "unsloth/gemma-3-4b-it-GGUF",
        "filename": "",
        "size_human": "~2.6 GB (Q4_K_M)",
        "size_bytes": 2800000000,
        "formula": "Ollama / llama-server",
        "fit": "4–6 GB VRAM",
        "desc": "Compacto, multimodal y rápido para asistentes in-game, lectura de capturas y diálogo ligero.",
    },
    {
        "id": "spec-qwen25-coder-7b",
        "title": "Qwen2.5-Coder-7B Instruct",
        "badge": "CÓDIGO · RÁPIDO",
        "badge_type": "ok",
        "category": "Código / Agentes",
        "repo": "Qwen/Qwen2.5-Coder-7B-Instruct-GGUF",
        "filename": "",
        "size_human": "~4.7 GB (Q4_K_M)",
        "size_bytes": 5000000000,
        "formula": "Ollama / llama-server / QEngine",
        "fit": "6–8 GB VRAM",
        "desc": "Uno de los modelos de programación local mejor valorados para autocompletado y scripts en 8 GB VRAM.",
    },
    {
        "id": "spec-phi4-mini",
        "title": "Phi-4-mini-instruct",
        "badge": "CÓDIGO · LIGERO",
        "badge_type": "ok",
        "category": "Código / Agentes",
        "repo": "bartowski/microsoft_Phi-4-mini-instruct-GGUF",
        "filename": "",
        "size_human": "~2.5 GB (Q4_K_M)",
        "size_bytes": 2700000000,
        "formula": "Ollama / llama-server",
        "fit": "4 GB VRAM",
        "desc": "Razonamiento rápido, lógica de juego y tool-calling en un tamaño mínimo ideal para portátil.",
    },
    {
        "id": "spec-bge-m3",
        "title": "BGE-M3 (Embeddings RAG)",
        "badge": "RAG · MULTILINGÜE",
        "badge_type": "formula",
        "category": "RAG / OCR",
        "repo": "BAAI/bge-m3",
        "filename": "",
        "size_human": "~2.3 GB",
        "size_bytes": 2400000000,
        "formula": "Ollama / Sentence-Transformers",
        "fit": "2–4 GB VRAM o CPU",
        "desc": "Embeddings densos y léxicos multilingües de referencia para memoria de agentes, lore de juegos y RAG.",
    },
    {
        "id": "spec-got-ocr2",
        "title": "GOT-OCR 2.0",
        "badge": "OCR · DOCUMENTOS",
        "badge_type": "formula",
        "category": "RAG / OCR",
        "repo": "stepfun-ai/GOT-OCR2_0",
        "filename": "",
        "size_human": "~1.4 GB",
        "size_bytes": 1500000000,
        "formula": "Transformers / PyTorch",
        "fit": "4–6 GB VRAM",
        "desc": "OCR unificado para PDFs, tablas, fórmulas, código y partituras con salida limpia en Markdown/LaTeX.",
    },
    {
        "id": "spec-pleias-ocr",
        "title": "Pleias-OCR (28M)",
        "badge": "OCR · ULTRALIGERO",
        "badge_type": "ok",
        "category": "RAG / OCR",
        "repo": "PleIAs/Pleias-OCR",
        "filename": "",
        "size_human": "~115 MB",
        "size_bytes": 120000000,
        "formula": "ONNX / PyTorch / CPU",
        "fit": "CPU / 1 GB VRAM / Mac",
        "desc": "OCR modular ultraligero (28.3M params) de alta precisión para documentos y texto impreso/manuscrito latino. Corre al instante en CPU o Apple Silicon.",
    },
    {
        "id": "spec-pleias-ocr-extended",
        "title": "Pleias-OCR Extended (60M)",
        "badge": "OCR · EXTENDED",
        "badge_type": "ok",
        "category": "RAG / OCR",
        "repo": "PleIAs/Pleias-OCR-Extended",
        "filename": "",
        "size_human": "~240 MB",
        "size_bytes": 250000000,
        "formula": "ONNX / PyTorch / CPU",
        "fit": "CPU / 1 GB VRAM / Mac",
        "desc": "Versión extendida (59.9M params) con lectores especialistas para manuscritos no latinos, partituras (OMR) y escritura histórica.",
    },
    # --- Indexación de texto / Embeddings & Reranking ---
    {
        "id": "spec-bge-reranker-v2-m3",
        "title": "BGE Reranker v2-M3",
        "badge": "RERANKER · RAG",
        "badge_type": "ok",
        "category": "Indexación / RAG",
        "repo": "BAAI/bge-reranker-v2-m3",
        "filename": "",
        "size_human": "~2.2 GB",
        "size_bytes": 2360000000,
        "formula": "Transformers / PyTorch",
        "fit": "2–4 GB VRAM o CPU",
        "desc": "Cross-encoder multilingüe para reordenar resultados de búsqueda/RAG y disparar la precisión de agentes.",
    },
    {
        "id": "spec-nomic-embed-v2-moe",
        "title": "Nomic Embed Text v2 MoE",
        "badge": "EMBEDDINGS · MoE",
        "badge_type": "ok",
        "category": "Indexación / RAG",
        "repo": "nomic-ai/nomic-embed-text-v2-moe",
        "filename": "",
        "size_human": "~1.9 GB",
        "size_bytes": 2040000000,
        "formula": "Sentence-Transformers / Ollama",
        "fit": "2–4 GB VRAM o CPU",
        "desc": "Embeddings MoE multilingües ligeros para indexación de documentos, wikis y memoria persistente.",
    },
    {
        "id": "spec-qwen3-embed-06b",
        "title": "Qwen3 Embedding 0.6B",
        "badge": "EMBEDDINGS · RÁPIDO",
        "badge_type": "ok",
        "category": "Indexación / RAG",
        "repo": "Qwen/Qwen3-Embedding-0.6B",
        "filename": "",
        "size_human": "~1.2 GB",
        "size_bytes": 1290000000,
        "formula": "Sentence-Transformers / llama-server",
        "fit": "1–2 GB VRAM o CPU",
        "desc": "Indexación semántica ultrarrápida para bases de conocimiento, código y búsquedas híbridas.",
    },
    # --- Clasificación / Guardrails / NLP ---
    {
        "id": "spec-deberta-nli",
        "title": "DeBERTa-v3 Zero-Shot NLI",
        "badge": "CLASIFICACIÓN",
        "badge_type": "standby",
        "category": "Clasificación / NLP",
        "repo": "MoritzLaurer/DeBERTa-v3-base-mnli-fever-anli",
        "filename": "",
        "size_human": "~0.7 GB",
        "size_bytes": 750000000,
        "formula": "Transformers / PyTorch",
        "fit": "< 2 GB VRAM o CPU",
        "desc": "Clasificación zero-shot, enrutamiento de intents, sentimiento y etiquetado automático sin reentrenar.",
    },
    {
        "id": "spec-prompt-injection",
        "title": "DeBERTa Prompt Injection Guard",
        "badge": "SEGURIDAD · GUARD",
        "badge_type": "standby",
        "category": "Clasificación / NLP",
        "repo": "protectai/deberta-v3-base-prompt-injection-v2",
        "filename": "",
        "size_human": "~0.7 GB",
        "size_bytes": 750000000,
        "formula": "Transformers / PyTorch",
        "fit": "< 2 GB VRAM o CPU",
        "desc": "Detector ligero de prompt injection para filtrar entradas de agentes, RAG y bots de Telegram.",
    },
    {
        "id": "spec-modernbert-base",
        "title": "ModernBERT Base",
        "badge": "CLASIFICACIÓN · 8K",
        "badge_type": "formula",
        "category": "Clasificación / NLP",
        "repo": "answerdotai/ModernBERT-base",
        "filename": "",
        "size_human": "~0.6 GB",
        "size_bytes": 640000000,
        "formula": "Transformers / PyTorch",
        "fit": "< 2 GB VRAM o CPU",
        "desc": "Encoder moderno con contexto de 8K para clasificación, extracción de entidades y fine-tuning rápido.",
    },
    # --- Desarrollo de Juegos (Assets, Sprites, NPCs) ---
    {
        "id": "spec-pixel-art-xl",
        "title": "Pixel Art XL (LoRA SDXL)",
        "badge": "GAMEDEV · SPRITES",
        "badge_type": "formula",
        "category": "Desarrollo de Juegos",
        "repo": "nerijs/pixel-art-xl",
        "filename": "",
        "size_human": "~0.2 GB",
        "size_bytes": 180000000,
        "formula": "ComfyUI / Diffusers",
        "fit": "8+ GB VRAM (con SDXL)",
        "desc": "LoRA para sprites, tilesets e iconos en pixel-art limpio para Godot, Unity o RPG Maker.",
    },
    {
        "id": "spec-triposg-3d",
        "title": "TripoSG (Image → 3D Mesh)",
        "badge": "GAMEDEV · 3D",
        "badge_type": "formula",
        "category": "Desarrollo de Juegos",
        "repo": "VAST-AI/TripoSG",
        "filename": "",
        "size_human": "~3.8 GB",
        "size_bytes": 4080000000,
        "formula": "ComfyUI / PyTorch",
        "fit": "8–12 GB VRAM",
        "desc": "Genera mallas 3D de alta geometría desde una sola imagen para prototipado rápido en Blender/Unreal/Godot.",
    },
    {
        "id": "spec-smollm2-17b-npc",
        "title": "SmolLM2 1.7B Instruct (NPC)",
        "badge": "GAMEDEV · NPC",
        "badge_type": "ok",
        "category": "Desarrollo de Juegos",
        "repo": "HuggingFaceTB/SmolLM2-1.7B-Instruct-GGUF",
        "filename": "",
        "size_human": "~1.1 GB",
        "size_bytes": 1180000000,
        "formula": "llama-server / Ollama",
        "fit": "2 GB VRAM o CPU",
        "desc": "Diálogos y barks ultrarrápidos para NPCs locales en tiempo real sin robar VRAM al render del juego.",
    },
]


_PF_CATALOG_CACHE: dict[str, dict[str, Any]] = {}
_PF_CATALOG_CHECKED_AT: float = 0.0
_PF_CHECK_LOCK = asyncio.Lock()


async def _fetch_pf_repo_status(client: httpx.AsyncClient, repo: str) -> tuple[str, dict[str, Any]]:
    now = time.time()
    try:
        resp = await client.get(f"https://pirateface.co/api/models/{repo}")
        if resp.status_code != 200:
            return repo, {"available": False, "seeders": 0, "leechers": 0, "infohash": "", "checked_at": now}
        data = resp.json()
        torrent = data.get("torrent") if isinstance(data, dict) else None
        if not torrent:
            return repo, {"available": False, "seeders": 0, "leechers": 0, "infohash": "", "checked_at": now}
        return repo, {
            "available": True,
            "seeders": int(torrent.get("seeders") or 0),
            "leechers": int(torrent.get("leechers") or 0),
            "infohash": str(torrent.get("infohash") or torrent.get("infohashV2") or ""),
            "checked_at": now,
        }
    except Exception:
        prev = _PF_CATALOG_CACHE.get(repo)
        if prev:
            return repo, prev
        return repo, {"available": False, "seeders": 0, "leechers": 0, "infohash": "", "error": True, "checked_at": now}


async def _refresh_pirateface_catalog_status() -> dict[str, dict[str, Any]]:
    global _PF_CATALOG_CHECKED_AT
    async with _PF_CHECK_LOCK:
        repos = sorted({e["repo"] for e in (*CURATED_CATALOG, *SPECIALIST_CATALOG) if e.get("repo")})
        async with httpx.AsyncClient(timeout=10.0, headers={"User-Agent": "LocalAIHub/0.2"}) as client:
            results = await asyncio.gather(*(_fetch_pf_repo_status(client, r) for r in repos))
        for repo, info in results:
            _PF_CATALOG_CACHE[repo] = info
        _PF_CATALOG_CHECKED_AT = time.time()
        return _PF_CATALOG_CACHE


@app.on_event("startup")
async def _startup_telemetry() -> None:
    _init_telemetry_db()
    asyncio.create_task(_gpu_sampler_loop())


@app.on_event("startup")
async def _startup_check_pirateface() -> None:
    if load_config().get("pirateface_enabled", True):
        asyncio.create_task(_refresh_pirateface_catalog_status())


@app.on_event("startup")
async def _startup_autostart_engines() -> None:
    async def _boot() -> None:
        await asyncio.sleep(2.0)
        cfg = load_config()
        eids = [e for e in (cfg.get("autostart_engines") or []) if e in ENGINE_SPECS]
        for eid in eids:
            try:
                if not _find_engine_path(eid):
                    continue
                if _engine_running_procs(eid):
                    continue
                await engine_start(eid)
                _log_gpu("info", "autostart", f"Motor '{eid}' arrancado automáticamente.")
            except Exception as exc:
                _log_gpu("warn", "autostart", f"No se pudo auto-arrancar '{eid}': {exc}")

    asyncio.create_task(_boot())


@app.on_event("startup")
async def _startup_resume_downloads() -> None:
    async def _resume() -> None:
        await asyncio.sleep(1.0)
        pending = sum(1 for v in _downloads.values() if v.get("status") == "queued")
        if pending:
            _pump_download_queue()
            _log_gpu("info", "downloads", f"Auto-reanudando cola de descargas ({pending} pendiente/s).")

    asyncio.create_task(_resume())


@app.get("/api/pirateface/status")
async def get_pirateface_status() -> dict[str, Any]:
    cfg = load_config()
    enabled = bool(cfg.get("pirateface_enabled", True))
    checked = len(_PF_CATALOG_CACHE)
    available = sum(1 for v in _PF_CATALOG_CACHE.values() if isinstance(v, dict) and v.get("available"))
    return {
        "ok": True,
        "enabled": enabled,
        "checked_at": _PF_CATALOG_CHECKED_AT,
        "repos_checked": checked,
        "repos_available": available,
    }


@app.post("/api/pirateface/check-catalog")
async def check_pirateface_catalog() -> dict[str, Any]:
    await _refresh_pirateface_catalog_status()
    return {
        "ok": True,
        "checked_at": _PF_CATALOG_CHECKED_AT,
        "repos": _PF_CATALOG_CACHE,
    }


_DISK_SPEED_CACHE: dict[str, tuple[float, float | None]] = {}
_SIZE_HUMAN_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(GiB|GB|MiB|MB)", re.IGNORECASE)
_MOE_HINT_RE = re.compile(r"\b(moe|a3b|a2b|a4b|a17b|30b-a3b|35b-a3b|8x\d+b)\b", re.IGNORECASE)


def _probe_disk_speed_mb_s(dl_dir: Path) -> float | None:
    """Quick 8 MB sequential read/write probe cached per drive root for 1 hour."""
    try:
        key = str(dl_dir.anchor or dl_dir).lower()
    except Exception:
        key = str(dl_dir).lower()
    now = time.time()
    cached = _DISK_SPEED_CACHE.get(key)
    if cached and (now - cached[0]) < 3600.0:
        return cached[1]
    speed: float | None = None
    probe_dir = dl_dir if dl_dir.exists() else dl_dir.parent
    if probe_dir.exists():
        tmp = probe_dir / ".hub_disk_probe.tmp"
        try:
            payload = os.urandom(8 * 1024 * 1024)
            t0 = time.perf_counter()
            with open(tmp, "wb") as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            t1 = time.perf_counter()
            with open(tmp, "rb") as f:
                _ = f.read()
            t2 = time.perf_counter()
            read_dt = max(t2 - t1, 1e-4)
            write_dt = max(t1 - t0, 1e-4)
            read_mbs = 8.0 / read_dt
            write_mbs = 8.0 / write_dt
            speed = round((read_mbs * 0.7 + write_mbs * 0.3), 1)
        except Exception:
            speed = None
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass
    _DISK_SPEED_CACHE[key] = (now, speed)
    return speed


def _detect_hw_profile(dl_dir: Path) -> dict[str, Any]:
    sample = _sample_gpu_sync()
    gpu_name = (sample or {}).get("name") or _gpu_name_cache or ""
    gpu_arch = _detect_gpu_arch(gpu_name)
    vram_total_mb = (sample or {}).get("vram_total_mb")
    if not vram_total_mb:
        try:
            with sqlite3.connect(TELEMETRY_PATH) as conn:
                row = conn.execute(
                    "SELECT vram_total_mb FROM gpu_samples WHERE vram_total_mb > 0 ORDER BY ts DESC LIMIT 1"
                ).fetchone()
                if row:
                    vram_total_mb = float(row[0])
        except Exception:
            vram_total_mb = None
    vram_gb = round(float(vram_total_mb) / 1024.0, 1) if vram_total_mb else 0.0
    ram_gb = round(psutil.virtual_memory().total / (1024 ** 3), 1)
    disk_mb_s = _probe_disk_speed_mb_s(dl_dir)
    if disk_mb_s is None:
        disk_tier, disk_label = "unknown", "Disco ?"
    elif disk_mb_s >= 1000.0:
        disk_tier, disk_label = "nvme", "NVMe"
    elif disk_mb_s >= 250.0:
        disk_tier, disk_label = "ssd", "SSD"
    else:
        disk_tier, disk_label = "hdd", "HDD"
    return {
        "gpu_name": gpu_name or gpu_arch["label"],
        "gpu_arch": gpu_arch,
        "vram_gb": vram_gb,
        "ram_gb": ram_gb,
        "disk_mb_s": disk_mb_s,
        "disk_tier": disk_tier,
        "disk_label": disk_label,
    }


def _parse_entry_size_gb(entry: dict[str, Any]) -> float:
    return hw_domain.parse_entry_size_gb(entry)


def _evaluate_model_fit(entry: dict[str, Any], hw: dict[str, Any]) -> dict[str, Any]:
    return hw_domain.evaluate_model_fit(entry, hw)


def _hydrate_catalog_item(
    entry: dict[str, Any],
    dl_dir: Path,
    hw: dict[str, Any] | None = None,
    swarm_index: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    fname = entry.get("filename") or ""
    if fname:
        url = f"https://huggingface.co/{entry['repo']}/resolve/main/{fname}?download=true"
        dest_path = dl_dir / entry["repo"].replace("/", "__") / fname
        installed = dest_path.exists()
        dl_match = next(
            (v for v in _downloads.values() if v.get("dest_path", "").lower() == str(dest_path).lower()),
            None,
        )
    else:
        url = ""
        dest_path = dl_dir / entry["repo"].replace("/", "__")
        weight_exts = {".gguf", ".basalt", ".safetensors", ".bin", ".pt", ".pth", ".onnx", ".npz"}
        installed = dest_path.exists() and any(
            p.is_file() and p.suffix.lower() in weight_exts and p.stat().st_size > 1024 * 1024
            for p in dest_path.rglob("*")
        )
        dl_match = None

    repo_low = str(entry.get("repo") or "").lower()
    repo_slug = repo_low.replace("/", "__")
    fname_low = fname.lower()
    swarm_sources: list[dict[str, Any]] = []
    for si in swarm_index or []:
        si_name = str(si.get("name") or "").lower()
        si_repo = str(si.get("repo_hint") or "").lower()
        si_path = str(si.get("path") or "").lower()
        if fname_low:
            matched = si_name == fname_low
        else:
            matched = bool(repo_low) and (si_repo == repo_low or (repo_slug and repo_slug in si_path))
        if matched:
            swarm_sources.append({
                "peer_id": si["peer_id"],
                "peer_name": si["peer_name"],
                "name": si["name"],
                "path": si["path"],
                "size_bytes": si["size_bytes"],
                "size_human": si["size_human"],
            })

    return {
        **entry,
        "url": url,
        "dest_path": str(dest_path),
        "installed": installed,
        "download": _serialize_download(dl_match) if dl_match else None,
        "pirateface": _PF_CATALOG_CACHE.get(entry["repo"]),
        "swarm_sources": swarm_sources,
        "hw_fit": _evaluate_model_fit(entry, hw) if hw is not None else None,
    }


@app.get("/api/catalog")
async def get_catalog() -> dict[str, Any]:
    cfg = load_config()
    dl_dir = Path((cfg.get("download_dir") or "D:\\AI\\models").strip())
    hw, swarm_index = await asyncio.gather(
        asyncio.to_thread(_detect_hw_profile, dl_dir),
        _fetch_swarm_models_index(),
    )
    return {
        "catalog": [_hydrate_catalog_item(e, dl_dir, hw, swarm_index) for e in CURATED_CATALOG],
        "specialists": [_hydrate_catalog_item(e, dl_dir, hw, swarm_index) for e in SPECIALIST_CATALOG],
        "download_dir": str(dl_dir),
        "pf_checked_at": _PF_CATALOG_CHECKED_AT,
        "hw_profile": hw,
    }


# ---------------------------------------------------------------------------
# HuggingFace Explorer & Resumable Download Manager
# ---------------------------------------------------------------------------

def _safe_filename(name: str) -> str:
    return Path(name).name.replace(":", "_").replace("..", "_")


@app.get("/api/hf/files")
async def hf_list_files(repo: str = Query(..., min_length=2), revision: str = "main") -> dict[str, Any]:
    repo = repo.strip().strip("/")
    cfg = load_config()
    token = _get_hf_token(cfg)
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    api_url = f"https://huggingface.co/api/models/{repo}/tree/{revision}?recursive=true"

    try:
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
            resp = await client.get(api_url, headers=headers)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Error conectando con HuggingFace: {exc}")

    if resp.status_code == 401 or resp.status_code == 403:
        raise HTTPException(status_code=resp.status_code, detail="Repo privado o gated: añade tu HF Token en Configuración.")
    if resp.status_code == 404:
        raise HTTPException(status_code=404, detail=f"No se encontró el repo '{repo}' (revisión '{revision}').")
    if resp.status_code != 200:
        raise HTTPException(status_code=resp.status_code, detail=f"HuggingFace devolvió HTTP {resp.status_code}")

    entries = resp.json()
    exts = {e.lower() for e in cfg.get("model_extensions", [".gguf", ".basalt", ".safetensors", ".bin"])}
    files: list[dict[str, Any]] = []
    for item in entries:
        if item.get("type") != "file":
            continue
        p = item.get("path") or ""
        ext = Path(p).suffix.lower()
        size = int(item.get("size") or (item.get("lfs") or {}).get("size") or 0)
        if ext not in exts:
            continue
        files.append(
            {
                "path": p,
                "name": Path(p).name,
                "ext": ext,
                "size_bytes": size,
                "size_human": human_bytes(size),
                "url": f"https://huggingface.co/{repo}/resolve/{revision}/{p}?download=true",
                "formula_hint": detect_formula_from_text(f"{repo}/{p}") or MODEL_EXT_FORMULA_HINT.get(ext, "gguf/hf"),
            }
        )
    files.sort(key=lambda x: x["size_bytes"], reverse=True)
    return {"repo": repo, "revision": revision, "files": files}


class DownloadStartRequest(BaseModel):
    url: str = ""
    filename: str | None = None
    repo: str = ""
    hf_path: str = ""
    dest_dir: str | None = None
    expected_size: int = 0
    mode: str = "auto"  # "auto" (hybrid PF+HF with HTTP fallback) | "pirateface" | "http"


_PF_PCT_RE = re.compile(r"(\d{1,3}(?:\.\d+)?)\s*%")
_PF_SPEED_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(GB|MB|KB|GiB|MiB|KiB|B)/s", re.IGNORECASE)
_PF_PEERS_RE = re.compile(r"(\d+)\s*(?:peers?|seed(?:er)?s?)", re.IGNORECASE)
_PF_SOURCES_RE = re.compile(r"(web seed\s*\+\s*\d+\s*peers?|web seed|\d+\s*peers?|finding sources…|finding sources\.\.\.)", re.IGNORECASE)


def _is_magnet_or_infohash(value: str) -> bool:
    v = value.strip()
    if v.lower().startswith("magnet:?"):
        return True

    return bool(re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", v))


def _pirateface_cmd() -> list[str] | None:
    pf_exe = shutil.which("pf")
    if pf_exe:
        return [pf_exe]
    uvx_exe = shutil.which("uvx")
    if uvx_exe:
        return [uvx_exe, "--python", "3.13", "--from", "pirateface", "pf"]
    return None


def _speed_to_mbs(val: float, unit: str) -> float:
    u = unit.lower()
    if u in ("gb", "gib"):
        return val * 1024.0
    if u in ("mb", "mib"):
        return val
    if u in ("kb", "kib"):
        return val / 1024.0
    return val / (1024.0 * 1024.0)


def _dir_size_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    if path.is_file():
        try:
            return path.stat().st_size
        except OSError:
            return 0
    total = 0
    try:
        for p in path.rglob("*"):
            if p.is_file():
                try:
                    total += p.stat().st_size
                except OSError:
                    pass
    except OSError:
        pass
    return total


def _terminate_proc(proc: subprocess.Popen[Any] | None) -> None:
    if not proc or proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
    except (OSError, subprocess.SubprocessError):
        try:
            proc.kill()
        except OSError:
            pass


@app.get("/api/pirateface/status")
async def pirateface_status() -> dict[str, Any]:
    cfg = load_config()
    cmd = _pirateface_cmd()
    mode = "pf" if (cmd and Path(cmd[0]).stem.lower() == "pf") else ("uvx" if cmd else "missing")
    return {
        "available": cmd is not None,
        "runner": mode,
        "command": " ".join(cmd) if cmd else None,
        "enabled": bool(cfg.get("pirateface_enabled", True)),
        "hf_first": bool(cfg.get("pirateface_hf_first", False)),
        "no_upload": bool(cfg.get("pirateface_no_upload", False)),
        "max_upload_mbs": float(cfg.get("pirateface_max_upload_mbs") or 0),
        "max_download_mbs": float(cfg.get("pirateface_max_download_mbs") or 0),
    }


_PF_STALE_RE = re.compile(
    r"\bstale\b.*?revision\s+([0-9a-f]{7,40}).*?(?:newer one,?\s*|vs\.?\s*)([0-9a-f]{7,40})",
    re.IGNORECASE,
)


async def _run_pirateface_download(dl_id: str) -> None:
    item = _downloads.get(dl_id)
    if not item:
        return

    base_cmd = _pirateface_cmd()
    if not base_cmd:
        item["status"] = "error"
        item["error"] = "No se encontró 'pf' ni 'uvx' en PATH para ejecutar Pirate Face."
        save_downloads()
        return

    cfg = load_config()
    if not cfg.get("pirateface_enabled", True):
        item["status"] = "error"
        item["error"] = "Pirate Face está desactivado en Configuración."
        save_downloads()
        return

    target = (item.get("repo") or item.get("url") or "").strip()
    if not target:
        item["status"] = "error"
        item["error"] = "Falta repo HuggingFace, magnet:? o infohash para Pirate Face."
        save_downloads()
        return

    dest_path = Path(item["dest_path"])
    is_magnet = _is_magnet_or_infohash(target)
    local_dir = dest_path if is_magnet or not item.get("filename") else dest_path.parent
    local_dir.mkdir(parents=True, exist_ok=True)

    cmd = [*base_cmd, "download", target, "--local-dir", str(local_dir)]
    hf_path = (item.get("hf_path") or item.get("filename") or "").strip()
    if not is_magnet and hf_path:
        cmd.extend(["--file", hf_path])
    if not is_magnet and cfg.get("pirateface_hf_first", False):
        cmd.append("--hf-first")
    if cfg.get("pirateface_no_upload", False):
        cmd.append("--no-upload")
    max_up = float(cfg.get("pirateface_max_upload_mbs") or 0)
    if max_up > 0:
        cmd.extend(["--max-upload-rate", str(max_up)])
    max_down = float(cfg.get("pirateface_max_download_mbs") or 0)
    if max_down > 0:
        cmd.extend(["--max-download-rate", str(max_down)])

    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"
    token = _get_hf_token(cfg)
    if token:
        env["HF_TOKEN"] = token

    item["status"] = "downloading"
    item["error"] = None
    item["connections"] = 0
    item["source_msg"] = "Conectando al swarm Pirate Face..."
    save_downloads()

    def _run_blocking() -> tuple[int, str]:
        last_err = ""
        t_last = time.perf_counter()
        prev_bytes = _dir_size_bytes(local_dir)
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            bufsize=1,
            creationflags=creationflags,
        )
        _dl_procs[dl_id] = proc
        try:
            assert proc.stdout is not None
            for raw_line in proc.stdout:
                flag = _dl_cancel_flags.get(dl_id)
                if flag in ("pause", "cancel"):
                    _terminate_proc(proc)
                    return -999, ""

                line = raw_line.strip().replace("\r", " ")
                if not line:
                    continue

                item["source_msg"] = line[:180]
                _append_dl_log(dl_id, line[:300])
                m_stale = _PF_STALE_RE.search(line)
                if m_stale or ("stale " in line.lower() and "revision" in line.lower()):
                    t_rev = m_stale.group(1) if m_stale else ""
                    hf_rev = m_stale.group(2) if m_stale else ""
                    item["stale_warning"] = {
                        "message": line[:220],
                        "torrent_rev": t_rev,
                        "hf_rev": hf_rev,
                    }
                    if not item.get("allow_stale"):
                        item["stale_choice_required"] = True
                        item["source_msg"] = (
                            f"Torrent desactualizado (rev {t_rev or '?'} vs HF {hf_rev or '?'}). "
                            "Elige Usar Torrent o Usar HTTP (HF)."
                        )
                        _terminate_proc(proc)
                        return -998, ""
                old_dl = int(item.get("downloaded_bytes") or 0)
                m_pct = _PF_PCT_RE.search(line)
                if m_pct:
                    pct = float(m_pct.group(1))
                    if 0.0 <= pct <= 100.0:
                        item["pf_pct"] = pct
                        tot = item.get("total_bytes") or 0
                        if tot > 0:
                            item["downloaded_bytes"] = max(old_dl, int(tot * (pct / 100.0)))

                m_spd = _PF_SPEED_RE.search(line)
                if m_spd:
                    spd = _speed_to_mbs(float(m_spd.group(1)), m_spd.group(2))
                    item["speed_mbs"] = round(spd, 2)
                    tot = item.get("total_bytes") or 0
                    dl_b = item.get("downloaded_bytes") or 0
                    if tot > 0 and spd > 0 and tot > dl_b:
                        item["eta_s"] = int((tot - dl_b) / (spd * 1024 * 1024))

                m_peers = _PF_PEERS_RE.search(line)
                if m_peers:
                    item["peers"] = int(m_peers.group(1))

                m_src = _PF_SOURCES_RE.search(line)
                if m_src:
                    src_txt = m_src.group(1).strip()
                    item["sources"] = src_txt
                    src_low = src_txt.lower()
                    has_ws = "web seed" in src_low
                    p_cnt = int(item.get("peers") or 0)
                    item["connections"] = p_cnt + (1 if has_ws else 0)

                # Attribute newly received bytes between HTTP (web seed) and BitTorrent (peers)
                now = time.perf_counter()
                if now - t_last >= 1.0:
                    cur_bytes = _dir_size_bytes(local_dir)
                    if cur_bytes > old_dl:
                        item["downloaded_bytes"] = cur_bytes
                    delta = max(0, int(item.get("downloaded_bytes") or 0) - old_dl)
                    if delta > 0:
                        src_low = (item.get("sources") or "").lower()
                        has_ws = "web seed" in src_low
                        p_cnt = int(item.get("peers") or 0)
                        if has_ws and p_cnt > 0:
                            # Split proportionally when pf reports combined web seed + peers
                            http_share = 1.0 / (p_cnt + 1.0)
                            item["http_bytes"] = int(item.get("http_bytes") or 0) + int(delta * http_share)
                            item["torrent_bytes"] = int(item.get("torrent_bytes") or 0) + (delta - int(delta * http_share))
                        elif has_ws:
                            item["http_bytes"] = int(item.get("http_bytes") or 0) + delta
                        else:
                            item["torrent_bytes"] = int(item.get("torrent_bytes") or 0) + delta
                    if not m_spd and cur_bytes > prev_bytes:
                        bps = (cur_bytes - prev_bytes) / (now - t_last)
                        item["speed_mbs"] = round(bps / (1024 * 1024), 2)
                    prev_bytes = cur_bytes
                    t_last = now

                if any(tok in line.lower() for tok in ("error", "failed", "403", "404", "exception", "traceback")):
                    last_err = line[:300]

            return proc.wait(), last_err
        finally:
            _dl_procs.pop(dl_id, None)

    try:
        rc, last_err = await asyncio.to_thread(_run_blocking)
        flag = _dl_cancel_flags.get(dl_id)
        if rc == -998:
            item["status"] = "paused"
            item["speed_mbs"] = 0.0
            item["eta_s"] = None
            item["error"] = None
            save_downloads()
            return
        if flag == "pause" or rc == -999:
            item["status"] = "paused" if flag == "pause" else "canceled"
            item["speed_mbs"] = 0.0
            item["eta_s"] = None
            save_downloads()
            return
        if rc == 0:
            item["status"] = "completed"
            final_size = dest_path.stat().st_size if dest_path.is_file() else _dir_size_bytes(local_dir)
            item["downloaded_bytes"] = final_size
            item["total_bytes"] = max(item.get("total_bytes") or 0, final_size)
            item["pf_pct"] = 100.0
            item["speed_mbs"] = 0.0
            item["eta_s"] = 0
            item["source_msg"] = "Completado via Pirate Face / HF (verificado)"
            save_downloads()
        elif item.get("auto_fallback") and item.get("url") and not is_magnet:
            # Seamless fallback to direct resumable HTTP download when auto mode is active
            item["mode"] = "http"
            item["sources"] = "HF HTTP (respaldo)"
            item["source_msg"] = f"Swarm no disponible ({last_err or f'código {rc}'}), continuando por HTTP directo..."
            item["error"] = None
            save_downloads()
            await _run_download(dl_id)
            return
        else:
            item["status"] = "error"
            item["speed_mbs"] = 0.0
            item["eta_s"] = None
            item["error"] = last_err or f"pf download salió con código {rc}"
            save_downloads()
    except asyncio.CancelledError:
        _terminate_proc(_dl_procs.get(dl_id))
        item["status"] = "paused"
        item["speed_mbs"] = 0.0
        save_downloads()
        raise
    except Exception as exc:
        item["status"] = "error"
        item["error"] = str(exc)
        item["speed_mbs"] = 0.0
        save_downloads()
    finally:
        item["connections"] = 0
        _dl_cancel_flags.pop(dl_id, None)
        _dl_tasks.pop(dl_id, None)
        _pump_download_queue()


def _start_download_task(dl_id: str) -> asyncio.Task[Any]:
    item = _downloads[dl_id]
    if item.get("mode") == "pirateface":
        return asyncio.create_task(_run_pirateface_download(dl_id))
    return asyncio.create_task(_run_download(dl_id))


def _max_concurrent_downloads() -> int:
    try:
        return max(1, min(6, int(load_config().get("max_concurrent_downloads") or 2)))
    except Exception:
        return 2


def _pump_download_queue() -> None:
    """Start waiting queued downloads up to max_concurrent_downloads."""
    limit = _max_concurrent_downloads()
    active_ids = [
        k for k, v in _downloads.items()
        if v.get("status") == "downloading" and k in _dl_tasks and not _dl_tasks[k].done()
    ]
    slots = limit - len(active_ids)
    if slots <= 0:
        return
    queued = [
        (k, v) for k, v in _downloads.items()
        if v.get("status") == "queued" and (k not in _dl_tasks or _dl_tasks[k].done())
    ]
    queued.sort(key=lambda pair: pair[1].get("created_at", 0))
    for k, v in queued[:slots]:
        _dl_cancel_flags.pop(k, None)
        v["status"] = "downloading"
        _dl_tasks[k] = _start_download_task(k)
    if queued[:slots]:
        save_downloads()


async def _run_download(dl_id: str) -> None:
    item = _downloads.get(dl_id)
    if not item:
        return

    cfg = load_config()
    token = _get_hf_token(cfg)
    headers = {"User-Agent": "LocalAIHub/0.2"}
    if token and "huggingface.co" in item["url"]:
        headers["Authorization"] = f"Bearer {token}"
    if item.get("auth_bearer"):
        headers["Authorization"] = f"Bearer {item['auth_bearer']}"

    dest_path = Path(item["dest_path"])
    part_path = Path(item["part_path"])
    dest_path.parent.mkdir(parents=True, exist_ok=True)

    # Check already downloaded bytes to support resume
    existing = part_path.stat().st_size if part_path.exists() else 0
    if existing > 0:
        headers["Range"] = f"bytes={existing}-"

    item["status"] = "downloading"
    item["error"] = None
    item["downloaded_bytes"] = existing
    item["http_bytes"] = existing
    item["torrent_bytes"] = int(item.get("torrent_bytes") or 0)
    item["connections"] = 1
    item["sources"] = item.get("sources") or "HF HTTP"
    save_downloads()

    t_last = time.perf_counter()
    bytes_since = 0

    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(connect=20.0, read=120.0, write=60.0, pool=20.0), follow_redirects=True) as client:
            async with client.stream("GET", item["url"], headers=headers) as resp:
                if resp.status_code == 416:
                    # Range not satisfiable: file may already be complete
                    if part_path.exists() and (item.get("total_bytes") or 0) > 0 and existing >= item["total_bytes"]:
                        _replace_with_retry(part_path, dest_path)
                        item["status"] = "completed"
                        item["speed_mbs"] = 0.0
                        item["eta_s"] = 0
                        save_downloads()
                        return
                if resp.status_code not in (200, 206):
                    err = (await resp.aread()).decode("utf-8", errors="replace")[:300]
                    item["status"] = "error"
                    item["error"] = f"HTTP {resp.status_code}: {err}"
                    item["speed_mbs"] = 0.0
                    save_downloads()
                    return

                # If server ignored Range and returned 200, restart from 0
                if resp.status_code == 200 and existing > 0:
                    existing = 0
                    mode = "wb"
                else:
                    mode = "ab" if existing > 0 else "wb"

                # Parse total size
                content_range = resp.headers.get("Content-Range")
                if content_range and "/" in content_range:
                    total_str = content_range.rsplit("/", 1)[-1].strip()
                    if total_str.isdigit():
                        item["total_bytes"] = int(total_str)
                elif resp.headers.get("Content-Length", "").isdigit():
                    cl = int(resp.headers["Content-Length"])
                    item["total_bytes"] = existing + cl if resp.status_code == 206 else cl

                item["downloaded_bytes"] = existing
                save_downloads()

                with part_path.open(mode) as fh:
                    async for chunk in resp.aiter_bytes(chunk_size=1024 * 1024):
                        flag = _dl_cancel_flags.get(dl_id)
                        if flag == "pause":
                            item["status"] = "paused"
                            item["speed_mbs"] = 0.0
                            item["eta_s"] = None
                            save_downloads()
                            return
                        if flag == "cancel":
                            item["status"] = "canceled"
                            item["speed_mbs"] = 0.0
                            item["eta_s"] = None
                            save_downloads()
                            return

                        fh.write(chunk)
                        n = len(chunk)
                        existing += n
                        bytes_since += n
                        item["downloaded_bytes"] = existing
                        item["http_bytes"] = int(item.get("http_bytes") or 0) + n
                        item["connections"] = 1

                        now = time.perf_counter()
                        dt = now - t_last
                        if dt >= 0.5:
                            speed_bps = bytes_since / dt
                            item["speed_mbs"] = round(speed_bps / (1024 * 1024), 2)
                            total = item.get("total_bytes") or 0
                            if total > 0 and speed_bps > 0:
                                item["eta_s"] = int(max(0, (total - existing) / speed_bps))
                            else:
                                item["eta_s"] = None
                            t_last = now
                            bytes_since = 0

        # Finished cleanly -> atomic rename (retry: Windows can hold a
        # just-written multi-GB file briefly and flip a complete download
        # to error on the rename alone)
        if part_path.exists():
            _replace_with_retry(part_path, dest_path)
        item["status"] = "completed"
        item["downloaded_bytes"] = dest_path.stat().st_size if dest_path.exists() else existing
        if not item.get("total_bytes"):
            item["total_bytes"] = item["downloaded_bytes"]
        item["speed_mbs"] = 0.0
        item["eta_s"] = 0
        save_downloads()
    except asyncio.CancelledError:
        item["status"] = "paused"
        item["speed_mbs"] = 0.0
        save_downloads()
        raise
    except Exception as exc:
        item["status"] = "error"
        item["error"] = str(exc)
        item["speed_mbs"] = 0.0
        save_downloads()
    finally:
        item["connections"] = 0
        _dl_cancel_flags.pop(dl_id, None)
        _dl_tasks.pop(dl_id, None)
        _pump_download_queue()


def _replace_with_retry(src: Path, dst: Path, attempts: int = 6, delay: float = 2.0) -> None:
    """os.replace with backoff: on Windows a just-written multi-GB file can be
    held briefly (WinError 32 — Defender scan, indexer, or the downloader's own
    handle), and a 100%-complete download must not flip to error on the rename
    alone. The .part data is already on disk; retry the rename instead."""
    last: OSError | None = None
    for i in range(attempts):
        try:
            os.replace(src, dst)
            return
        except OSError as exc:
            last = exc
            time.sleep(delay * (i + 1))
    raise last  # type: ignore[misc]


def _serialize_download(item: dict[str, Any]) -> dict[str, Any]:
    dl = int(item.get("downloaded_bytes") or 0)
    tot = int(item.get("total_bytes") or 0)
    if tot > 0:
        pct = round((dl / tot) * 100, 1)
    elif item.get("pf_pct") is not None:
        pct = round(float(item["pf_pct"]), 1)
    else:
        pct = 0.0

    mode = item.get("mode") or "http"
    http_b = int(item.get("http_bytes") or 0)
    tor_b = int(item.get("torrent_bytes") or 0)
    if mode == "http" and http_b == 0 and tor_b == 0 and dl > 0:
        http_b = dl
    denom = tot if tot > 0 else max(dl, http_b + tor_b)
    http_pct = round((http_b / denom) * 100, 1) if denom > 0 else 0.0
    tor_pct = round((tor_b / denom) * 100, 1) if denom > 0 else 0.0

    peers = int(item.get("peers") or 0)
    st = item.get("status") or ""
    conns = int(item.get("connections") or 0)
    if st == "downloading" and conns == 0 and mode == "http":
        conns = 1

    out = dict(item)
    out["mode"] = mode
    out["pct"] = min(100.0, pct)
    out["downloaded_human"] = human_bytes(dl)
    out["total_human"] = human_bytes(tot) if tot > 0 else "?"
    out["http_bytes"] = http_b
    out["http_human"] = human_bytes(http_b)
    out["http_pct"] = min(100.0, http_pct)
    out["torrent_bytes"] = tor_b
    out["torrent_human"] = human_bytes(tor_b)
    out["torrent_pct"] = min(100.0, tor_pct)
    out["peers"] = peers
    out["connections"] = conns
    return out


_DL_SPEED_HISTORY: list[dict[str, float]] = []
_DL_SPEED_MAX_SAMPLES = 90
_DL_PREV_SRC_BYTES: dict[str, tuple[int, int]] = {}
_DL_PREV_HIST_TS: float = 0.0


def _sample_download_speeds(active: list[dict[str, Any]]) -> tuple[float, float, list[dict[str, float]]]:
    global _DL_PREV_HIST_TS
    now = time.monotonic()
    dt = (now - _DL_PREV_HIST_TS) if _DL_PREV_HIST_TS > 0 else 0.0
    http_bps = 0.0
    tor_bps = 0.0
    seen_ids: set[str] = set()

    for x in active:
        did = str(x.get("id") or "")
        seen_ids.add(did)
        h_now = int(x.get("http_bytes") or 0)
        t_now = int(x.get("torrent_bytes") or 0)
        prev = _DL_PREV_SRC_BYTES.get(did)
        _DL_PREV_SRC_BYTES[did] = (h_now, t_now)
        if prev is not None and dt >= 0.4:
            dh = max(0, h_now - prev[0])
            dtor = max(0, t_now - prev[1])
            http_bps += dh / dt
            tor_bps += dtor / dt
        elif x.get("speed_mbs"):
            # Fallback to reported instantaneous speed on the very first sample
            spd_b = float(x.get("speed_mbs") or 0.0) * (1024 * 1024)
            if x.get("mode") == "pirateface":
                src_low = (x.get("sources") or "").lower()
                p_cnt = int(x.get("peers") or 0)
                if "web seed" in src_low and p_cnt > 0:
                    share = 1.0 / (p_cnt + 1.0)
                    http_bps += spd_b * share
                    tor_bps += spd_b * (1.0 - share)
                elif "web seed" in src_low:
                    http_bps += spd_b
                else:
                    tor_bps += spd_b
            else:
                http_bps += spd_b

    for old_id in list(_DL_PREV_SRC_BYTES.keys()):
        if old_id not in seen_ids:
            _DL_PREV_SRC_BYTES.pop(old_id, None)

    http_mbs = round(http_bps / (1024 * 1024), 2)
    tor_mbs = round(tor_bps / (1024 * 1024), 2)

    if _DL_PREV_HIST_TS == 0.0 or dt >= 1.5:
        _DL_PREV_HIST_TS = now
        _DL_SPEED_HISTORY.append({"t": round(time.time(), 1), "http": http_mbs, "torrent": tor_mbs})
        if len(_DL_SPEED_HISTORY) > _DL_SPEED_MAX_SAMPLES:
            del _DL_SPEED_HISTORY[:-_DL_SPEED_MAX_SAMPLES]
    elif _DL_SPEED_HISTORY:
        http_mbs = _DL_SPEED_HISTORY[-1]["http"]
        tor_mbs = _DL_SPEED_HISTORY[-1]["torrent"]

    return http_mbs, tor_mbs, _DL_SPEED_HISTORY


@app.get("/api/downloads")
async def list_downloads() -> dict[str, Any]:
    items = [_serialize_download(v) for v in _downloads.values()]
    items.sort(key=lambda x: x.get("created_at", 0), reverse=True)
    active = [x for x in items if x.get("status") == "downloading"]
    queued = [x for x in items if x.get("status") == "queued"]
    paused = [x for x in items if x.get("status") == "paused"]
    completed = [x for x in items if x.get("status") == "completed"]
    http_mbs, tor_mbs, history = _sample_download_speeds(active)
    summary = {
        "active_count": len(active),
        "queued_count": len(queued),
        "paused_count": len(paused),
        "completed_count": len(completed),
        "total_speed_mbs": round(sum(float(x.get("speed_mbs") or 0) for x in active), 2),
        "total_http_speed_mbs": http_mbs,
        "total_torrent_speed_mbs": tor_mbs,
        "total_http_bytes": sum(int(x.get("http_bytes") or 0) for x in active),
        "total_torrent_bytes": sum(int(x.get("torrent_bytes") or 0) for x in active),
        "total_connections": sum(int(x.get("connections") or 0) for x in active),
        "total_peers": sum(int(x.get("peers") or 0) for x in active),
    }
    return {
        "downloads": items,
        "download_dir": load_config().get("download_dir", "D:\\AI\\models"),
        "max_concurrent_downloads": _max_concurrent_downloads(),
        "summary": summary,
        "speed_history": history,
    }


@app.post("/api/downloads/start")
async def start_download(req: DownloadStartRequest) -> dict[str, Any]:
    cfg = load_config()
    dest_dir = Path((req.dest_dir or cfg.get("download_dir") or "D:\\AI\\models").strip())
    req_mode = (req.mode or "auto").strip().lower()
    if req_mode not in ("auto", "http", "pirateface"):
        req_mode = "auto"

    raw_target = (req.repo or req.url or "").strip()
    is_magnet = _is_magnet_or_infohash(raw_target)
    pf_ready = bool(cfg.get("pirateface_enabled", True)) and (_pirateface_cmd() is not None)

    if is_magnet:
        mode = "pirateface"
        auto_fallback = False
    elif req_mode == "auto":
        if pf_ready and req.repo.strip():
            mode = "pirateface"
            auto_fallback = bool(req.url.strip())
        else:
            mode = "http"
            auto_fallback = False
    else:
        mode = req_mode
        auto_fallback = False

    if mode == "pirateface" and is_magnet:
        short_id = re.sub(r"[^a-zA-Z0-9]+", "_", raw_target[:24]).strip("_") or "magnet"
        m_dn = re.search(r"[?&]dn=([^&]+)", raw_target)
        label_name = _safe_filename(m_dn.group(1).replace("+", " ")) if m_dn else f"torrent_{short_id}"
        dest_path = dest_dir / label_name
        part_path = dest_path
        fname = label_name
    elif mode == "pirateface" and not req.filename:
        repo_clean = raw_target.strip("/")
        dest_path = dest_dir / repo_clean.replace("/", "__")
        part_path = dest_path
        fname = repo_clean
    else:
        fname = _safe_filename(req.filename or req.url.split("?")[0].rstrip("/").split("/")[-1] or "model.gguf")
        if req.repo:
            # Keep repo subfolder tidy, e.g. D:\AI\models\org__repo\file.gguf
            dest_dir = dest_dir / req.repo.replace("/", "__")
        dest_path = dest_dir / fname
        part_path = dest_dir / (fname + ".part")

    # Reuse existing entry for same dest_path if paused/error
    for dl_id, existing in _downloads.items():
        if existing.get("dest_path", "").lower() == str(dest_path).lower():
            if existing.get("status") == "downloading":
                return {"ok": True, "download": _serialize_download(existing)}
            existing["url"] = req.url or existing.get("url", "")
            existing["repo"] = req.repo or existing.get("repo", "")
            existing["hf_path"] = req.hf_path or existing.get("hf_path", "")
            existing["mode"] = mode
            existing["auto_fallback"] = auto_fallback
            existing["status"] = "queued"
            if req.expected_size and not existing.get("total_bytes"):
                existing["total_bytes"] = req.expected_size
            _dl_cancel_flags.pop(dl_id, None)
            save_downloads()
            _pump_download_queue()
            return {"ok": True, "download": _serialize_download(existing)}

    dl_id = str(uuid.uuid4())[:8]
    item = {
        "id": dl_id,
        "repo": req.repo,
        "hf_path": req.hf_path,
        "filename": fname,
        "url": req.url,
        "mode": mode,
        "auto_fallback": auto_fallback,
        "sources": "PF + HF (híbrido)" if (mode == "pirateface" and not is_magnet) else ("PF torrent" if mode == "pirateface" else "HF HTTP"),
        "dest_path": str(dest_path),
        "part_path": str(part_path),
        "status": "queued",
        "downloaded_bytes": part_path.stat().st_size if (mode == "http" and part_path.exists()) else 0,
        "http_bytes": part_path.stat().st_size if (mode == "http" and part_path.exists()) else 0,
        "torrent_bytes": 0,
        "peers": 0,
        "connections": 0,
        "total_bytes": req.expected_size or 0,
        "speed_mbs": 0.0,
        "eta_s": None,
        "error": None,
        "created_at": time.time(),
    }
    _downloads[dl_id] = item
    save_downloads()
    _pump_download_queue()
    return {"ok": True, "download": _serialize_download(item)}


class ConcurrencyUpdate(BaseModel):
    max_concurrent_downloads: int


@app.post("/api/downloads/concurrency")
async def update_download_concurrency(payload: ConcurrencyUpdate) -> dict[str, Any]:
    cfg = load_config()
    cfg["max_concurrent_downloads"] = max(1, min(6, int(payload.max_concurrent_downloads)))
    save_config(cfg)
    _pump_download_queue()
    return {"ok": True, "max_concurrent_downloads": cfg["max_concurrent_downloads"]}


@app.post("/api/downloads/{dl_id}/start-now")
async def start_download_now(dl_id: str) -> dict[str, Any]:
    item = _downloads.get(dl_id)
    if not item:
        raise HTTPException(status_code=404, detail="Descarga no encontrada")
    if dl_id in _dl_tasks and not _dl_tasks[dl_id].done():
        return {"ok": True, "download": _serialize_download(item)}
    _dl_cancel_flags.pop(dl_id, None)
    item["status"] = "downloading"
    item["error"] = None
    _dl_tasks[dl_id] = _start_download_task(dl_id)
    save_downloads()
    return {"ok": True, "download": _serialize_download(item)}


@app.post("/api/downloads/{dl_id}/pause")
async def pause_download(dl_id: str) -> dict[str, Any]:
    item = _downloads.get(dl_id)
    if not item:
        raise HTTPException(status_code=404, detail="Descarga no encontrada")
    _dl_cancel_flags[dl_id] = "pause"
    item["status"] = "paused"
    item["speed_mbs"] = 0.0
    item["connections"] = 0
    _terminate_proc(_dl_procs.get(dl_id))
    save_downloads()
    _pump_download_queue()
    return {"ok": True, "download": _serialize_download(item)}


class ChooseSourceRequest(BaseModel):
    choice: str  # "torrent" | "http"


@app.get("/api/downloads/{dl_id}/details")
async def download_details(dl_id: str) -> dict[str, Any]:
    item = _downloads.get(dl_id)
    if not item:
        raise HTTPException(status_code=404, detail="Descarga no encontrada")
    return {
        "download": _serialize_download(item),
        "logs": list(_dl_logs.get(dl_id) or []),
    }


@app.post("/api/downloads/{dl_id}/choose-source")
async def choose_download_source(dl_id: str, payload: ChooseSourceRequest) -> dict[str, Any]:
    item = _downloads.get(dl_id)
    if not item:
        raise HTTPException(status_code=404, detail="Descarga no encontrada")
    choice = (payload.choice or "").strip().lower()
    if choice not in ("torrent", "http"):
        raise HTTPException(status_code=400, detail="choice debe ser 'torrent' o 'http'")
    if dl_id in _dl_tasks and not _dl_tasks[dl_id].done():
        _dl_cancel_flags[dl_id] = "pause"
        _terminate_proc(_dl_procs.get(dl_id))
        await asyncio.sleep(0.15)
    item["stale_choice_required"] = False
    item["error"] = None
    item["speed_mbs"] = 0.0
    item["eta_s"] = None
    if choice == "torrent":
        item["mode"] = "pirateface"
        item["allow_stale"] = True
        item["auto_fallback"] = False
        rev = (item.get("stale_warning") or {}).get("torrent_rev") or ""
        item["sources"] = f"PF torrent{f' ({rev[:8]})' if rev else ''}"
        item["source_msg"] = "Continuando por torrent (revisión del swarm)..."
    else:
        item["mode"] = "http"
        item["allow_stale"] = False
        item["auto_fallback"] = False
        rev = (item.get("stale_warning") or {}).get("hf_rev") or ""
        item["sources"] = f"HF HTTP{f' ({rev[:8]})' if rev else ''}"
        item["source_msg"] = "Cambiado a HTTP directo (última revisión de HuggingFace)..."
    item["status"] = "queued"
    save_downloads()
    _pump_download_queue()
    return {"ok": True, "download": _serialize_download(item)}


@app.post("/api/downloads/{dl_id}/resume")
async def resume_download(dl_id: str) -> dict[str, Any]:
    item = _downloads.get(dl_id)
    if not item:
        raise HTTPException(status_code=404, detail="Descarga no encontrada")
    if dl_id in _dl_tasks and not _dl_tasks[dl_id].done():
        return {"ok": True, "download": _serialize_download(item)}
    _dl_cancel_flags.pop(dl_id, None)
    item["status"] = "queued"
    item["error"] = None
    save_downloads()
    _pump_download_queue()
    return {"ok": True, "download": _serialize_download(item)}


@app.delete("/api/downloads/{dl_id}")
async def delete_download(dl_id: str, delete_file: bool = False) -> dict[str, Any]:
    item = _downloads.get(dl_id)
    if not item:
        raise HTTPException(status_code=404, detail="Descarga no encontrada")
    _dl_cancel_flags[dl_id] = "cancel"
    _terminate_proc(_dl_procs.get(dl_id))
    task = _dl_tasks.get(dl_id)
    if task and not task.done():
        task.cancel()
        try:
            await task
        except Exception:
            pass
    if delete_file:
        part_p = Path(item["part_path"])
        if part_p.exists() and part_p.is_file():
            try:
                part_p.unlink()
            except OSError:
                pass
    _downloads.pop(dl_id, None)
    save_downloads()
    return {"ok": True}


class TestPromptRequest(BaseModel):
    base_url: str
    model: str
    prompt: str
    formula: str = "custom"
    max_tokens: int = 256
    temperature: float = 0.2
    api_key: str = "local"


@app.post("/api/test")
async def test_model(req: TestPromptRequest) -> StreamingResponse:
    url = req.base_url.rstrip("/") + "/chat/completions"
    headers = {"Authorization": f"Bearer {req.api_key or 'local'}"}
    body = {
        "model": req.model,
        "messages": [{"role": "user", "content": req.prompt}],
        "max_tokens": req.max_tokens,
        "temperature": req.temperature,
        "stream": True,
    }

    async def gen():
        t_start = time.perf_counter()
        t_first: float | None = None
        chunks = 0
        chars = 0
        full_text = []

        try:
            async with httpx.AsyncClient(timeout=120.0) as client:
                async with client.stream("POST", url, headers=headers, json=body) as resp:
                    if resp.status_code != 200:
                        err_body = (await resp.aread()).decode("utf-8", errors="replace")
                        yield json.dumps({"type": "error", "message": f"HTTP {resp.status_code}: {err_body[:400]}"}) + "\n"
                        return

                    async for line in resp.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        raw = line[5:].strip()
                        if raw == "[DONE]":
                            break
                        try:
                            pkt = json.loads(raw)
                        except json.JSONDecodeError:
                            continue
                        delta = ""
                        choices = pkt.get("choices") or []
                        if choices:
                            d = choices[0].get("delta") or {}
                            delta = d.get("content") or d.get("reasoning_content") or ""
                        if delta:
                            if t_first is None:
                                t_first = time.perf_counter()
                            chunks += 1
                            chars += len(delta)
                            full_text.append(delta)
                            yield json.dumps({"type": "delta", "text": delta}) + "\n"

            t_end = time.perf_counter()
            total_s = max(t_end - t_start, 1e-4)
            ttft_ms = round(((t_first or t_end) - t_start) * 1000, 1)
            gen_s = max((t_end - (t_first or t_start)), 1e-4)
            approx_tokens = max(chunks, round(chars / 4))
            tps = round(approx_tokens / gen_s, 1) if approx_tokens else 0.0
            # ponytail: reuse the token-event path so the GPU tab efficiency chart gets data
            await asyncio.to_thread(_record_token_event, req.formula or "hub", req.model, 0, approx_tokens, gen_s, tps)
            await asyncio.to_thread(
                _record_request_event,
                agent="Benchmark",
                engine=req.formula or "hub",
                model=req.model,
                ttft_ms=ttft_ms,
                duration_ms=total_s * 1000.0,
                prompt_tokens=0,
                completion_tokens=approx_tokens,
                tok_s=tps,
                status="OK" if approx_tokens > 0 else "ERROR",
                status_code=200,
                prompt_preview=req.prompt[:400],
                response_preview="".join(full_text)[:400],
            )
            yield json.dumps(
                {
                    "type": "done",
                    "formula": req.formula,
                    "model": req.model,
                    "ttft_ms": ttft_ms,
                    "total_ms": round(total_s * 1000, 1),
                    "tokens": approx_tokens,
                    "tok_per_s": tps,
                }
            ) + "\n"
        except Exception as exc:
            yield json.dumps({"type": "error", "message": str(exc)}) + "\n"

    return StreamingResponse(gen(), media_type="application/x-ndjson")


# ==================== Migración de almacenamiento de modelos ====================
_storage_job_lock = threading.Lock()
_storage_job: dict[str, Any] = {
    "running": False,
    "status": "idle",  # idle | scanning | copying | verifying | linking | done | error
    "mode": "copy",
    "src": "",
    "dst": "",
    "total_bytes": 0,
    "copied_bytes": 0,
    "files_total": 0,
    "files_done": 0,
    "current_file": "",
    "message": "",
    "error": None,
}


def _dir_stats(path: Path) -> tuple[int, int]:
    total = 0
    count = 0
    if not path.exists():
        return 0, 0
    for root, _, files in os.walk(path):
        for f in files:
            try:
                fp = Path(root) / f
                if not fp.is_symlink():
                    total += fp.stat().st_size
                    count += 1
            except OSError:
                pass
    return total, count


def _update_basalt_configs_path(old_prefix: str, new_prefix: str) -> int:
    changed = 0
    old_norm = str(Path(old_prefix)).rstrip("\\/")
    new_norm = str(Path(new_prefix)).rstrip("\\/")
    for cp in BASALT_CONFIG_FILES:
        if not cp.exists():
            continue
        try:
            doc = json.loads(cp.read_text(encoding="utf-8"))
            dirty = False
            for m in doc.get("models") or []:
                if not isinstance(m, dict):
                    continue
                for k in ("model", "mmproj", "drafter", "vision"):
                    v = m.get(k)
                    if not isinstance(v, str) or not v.strip():
                        continue
                    v_norm = str(Path(v))
                    if v_norm.lower().startswith(old_norm.lower() + os.sep) or v_norm.lower() == old_norm.lower():
                        rel = v_norm[len(old_norm):].lstrip("\\/")
                        m[k] = str(Path(new_norm) / rel) if rel else new_norm
                        dirty = True
            if dirty:
                cp.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                changed += 1
        except Exception:
            pass
    return changed


def _run_storage_migration(src: Path, dst: Path, mode: str, update_basalt: bool) -> None:
    def _set(**kw: Any) -> None:
        with _storage_job_lock:
            _storage_job.update(kw)

    try:
        _set(running=True, status="scanning", mode=mode, src=str(src), dst=str(dst),
             total_bytes=0, copied_bytes=0, files_total=0, files_done=0,
             current_file="", message="Calculando tamaño…", error=None)

        files: list[tuple[Path, Path, int]] = []
        total_bytes = 0
        for root, _, names in os.walk(src):
            for name in names:
                sp = Path(root) / name
                if sp.is_symlink():
                    continue
                rel = sp.relative_to(src)
                dp = dst / rel
                sz = sp.stat().st_size
                files.append((sp, dp, sz))
                total_bytes += sz

        dst.mkdir(parents=True, exist_ok=True)
        drive_anchor = dst.anchor or str(dst)
        free_bytes = shutil.disk_usage(drive_anchor).free
        if total_bytes > 0 and free_bytes < int(total_bytes * 1.02):
            raise RuntimeError(
                f"Espacio insuficiente en {drive_anchor}: se necesitan {total_bytes / 1e9:.1f} GB y hay {free_bytes / 1e9:.1f} GB libres."
            )

        _set(status="copying", total_bytes=total_bytes, files_total=len(files),
             message=f"Copiando {len(files)} archivos ({total_bytes / 1e9:.2f} GB)…")

        copied = 0
        buf_size = 8 * 1024 * 1024
        for idx, (sp, dp, sz) in enumerate(files, 1):
            dp.parent.mkdir(parents=True, exist_ok=True)
            _set(current_file=str(sp.relative_to(src)))
            # Skip already-identical destination file
            if dp.exists() and dp.stat().st_size == sz:
                copied += sz
                _set(copied_bytes=copied, files_done=idx)
                continue
            tmp = dp.with_suffix(dp.suffix + ".hubtmp")
            with open(sp, "rb") as fin, open(tmp, "wb") as fout:
                while True:
                    chunk = fin.read(buf_size)
                    if not chunk:
                        break
                    fout.write(chunk)
                    copied += len(chunk)
                    _set(copied_bytes=copied)
            shutil.copystat(sp, tmp)
            if tmp.stat().st_size != sz:
                tmp.unlink(missing_ok=True)
                raise RuntimeError(f"Verificación de tamaño fallida para {sp.name}")
            os.replace(tmp, dp)
            _set(files_done=idx)

        _set(status="verifying", current_file="", message="Verificando copia…")
        for sp, dp, sz in files:
            if not dp.exists() or dp.stat().st_size != sz:
                raise RuntimeError(f"Archivo ausente o incompleto en destino: {dp}")

        # Update config.json
        cfg = load_config()
        cfg["download_dir"] = str(dst)
        scan_paths = list(cfg.get("scan_paths") or [])
        if not any(str(Path(p)).lower() == str(dst).lower() for p in scan_paths):
            scan_paths.insert(0, str(dst))
        cfg["scan_paths"] = scan_paths
        save_config(cfg)

        basalt_updated = _update_basalt_configs_path(str(src), str(dst)) if update_basalt else 0

        if mode in ("move", "link"):
            _set(message="Eliminando archivos originales tras verificación…")
            for sp, _, _ in files:
                try:
                    sp.unlink(missing_ok=True)
                except OSError:
                    pass
            # Remove empty subdirectories inside src
            for root, dirs, names in os.walk(src, topdown=False):
                rp = Path(root)
                if rp != src and not names and not dirs:
                    try:
                        rp.rmdir()
                    except OSError:
                        pass
            if mode == "link":
                _set(status="linking", message="Creando junction NTFS…")
                try:
                    if src.exists() and not any(src.iterdir()):
                        src.rmdir()
                    if not src.exists():
                        res = subprocess.run(
                            ["cmd", "/c", "mklink", "/J", str(src), str(dst)],
                            capture_output=True, text=True, timeout=15,
                        )
                        if res.returncode != 0:
                            raise RuntimeError((res.stderr or res.stdout or "mklink /J falló").strip())
                except Exception as exc:
                    raise RuntimeError(f"Datos movidos y verificados, pero no se pudo crear la junction: {exc}")

        extra = f" · basalt_config actualizado ({basalt_updated})" if basalt_updated else ""
        mode_lbl = {"copy": "Copiado", "move": "Movido", "link": "Movido + Junction"}.get(mode, "Listo")
        _set(running=False, status="done", current_file="",
             copied_bytes=total_bytes, files_done=len(files),
             message=f"{mode_lbl}: {len(files)} archivos ({total_bytes / 1e9:.2f} GB) → {dst}{extra}")
    except Exception as exc:
        _set(running=False, status="error", error=str(exc), message=f"Error: {exc}")


class StorageMigrateRequest(BaseModel):
    target_dir: str
    mode: str = "copy"  # copy | move | link
    update_basalt: bool = True


class PickFolderRequest(BaseModel):
    initial_dir: str = ""
    title: str = "Seleccionar carpeta"


def _pick_folder_native(initial_dir: str = "", title: str = "Seleccionar carpeta") -> dict[str, Any]:
    return _os.pick_folder(initial_dir, title)


@app.post("/api/system/pick-folder")
async def pick_folder(req: PickFolderRequest | None = None) -> dict[str, Any]:
    r = req or PickFolderRequest()
    try:
        return await asyncio.to_thread(_pick_folder_native, r.initial_dir, r.title)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/storage/info")
async def storage_info() -> dict[str, Any]:
    cfg = load_config()
    cur_dir = Path(cfg.get("download_dir") or (ENGINES_DIR / "models"))

    def _collect() -> dict[str, Any]:
        drives = []
        for p in psutil.disk_partitions(all=False):
            if _is_hidden_mountpoint(p.mountpoint):
                continue
            try:
                u = psutil.disk_usage(p.mountpoint)
                if u.total < 1 * (1024 ** 3):
                    continue
                drives.append({
                    "root": p.mountpoint,
                    "fstype": p.fstype,
                    "total_gb": round(u.total / (1024 ** 3), 1),
                    "used_gb": round(u.used / (1024 ** 3), 1),
                    "free_gb": round(u.free / (1024 ** 3), 1),
                    "pct": round(u.percent, 1),
                })
            except OSError:
                continue
        cur_bytes, cur_files = _dir_stats(cur_dir)
        with _storage_job_lock:
            job = dict(_storage_job)
        return {
            "download_dir": str(cur_dir),
            "exists": cur_dir.exists(),
            "is_link": cur_dir.is_symlink() or (hasattr(os.path, "isjunction") and os.path.isjunction(cur_dir)),
            "current_gb": round(cur_bytes / (1024 ** 3), 2),
            "current_files": cur_files,
            "drives": drives,
            "migration": job,
        }

    return await asyncio.to_thread(_collect)


@app.post("/api/storage/migrate")
async def storage_migrate(req: StorageMigrateRequest) -> dict[str, Any]:
    with _storage_job_lock:
        if _storage_job.get("running"):
            raise HTTPException(status_code=409, detail="Ya hay una migración de almacenamiento en curso.")

    mode = req.mode.strip().lower()
    if mode not in ("copy", "move", "link"):
        raise HTTPException(status_code=400, detail="Modo inválido (usa copy, move o link).")

    cfg = load_config()
    src = Path(cfg.get("download_dir") or (ENGINES_DIR / "models")).resolve()
    dst_raw = req.target_dir.strip()
    if not dst_raw:
        raise HTTPException(status_code=400, detail="Indica una carpeta de destino.")
    dst = Path(dst_raw).resolve()

    if not src.exists():
        raise HTTPException(status_code=404, detail=f"La carpeta origen no existe: {src}")
    if src == dst:
        raise HTTPException(status_code=400, detail="La carpeta de destino es igual a la actual.")
    try:
        dst.relative_to(src)
        raise HTTPException(status_code=400, detail="El destino no puede estar dentro de la carpeta origen.")
    except ValueError:
        pass

    t = threading.Thread(target=_run_storage_migration, args=(src, dst, mode, req.update_basalt), daemon=True)
    t.start()
    return {"ok": True, "message": f"Iniciando migración ({mode}) hacia {dst}…"}
