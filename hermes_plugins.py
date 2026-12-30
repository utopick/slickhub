"""Autoconfiguración y despliegue de plugins de Hermes Agent (empezando por Hindsight)."""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


HINDSIGHT_DEFAULT_URL = "http://127.0.0.1:8888"
HINDSIGHT_CLOUD_URL = "https://api.hindsight.vectorize.io"
HINDSIGHT_DOCKER_IMAGE = "ghcr.io/vectorize-io/hindsight:latest"
HINDSIGHT_CONTAINER_NAME = "slickhub-hindsight"

HERMES_PLUGINS_CATALOG: list[dict[str, Any]] = [
    {
        "id": "hindsight",
        "name": "Hindsight Memory",
        "category": "memory",
        "install_name": "hindsight",
        "modes": ["local_embedded", "local_external", "cloud"],
        "default_mode": "local_embedded",
        "default_port": 8888,
        "docker_image": HINDSIGHT_DOCKER_IMAGE,
        "container_name": HINDSIGHT_CONTAINER_NAME,
    }
]


def resolve_hermes_home(config_path: Path | None = None) -> Path:
    """Resolve the active Hermes home directory (~/.hermes or platform equivalent)."""
    env_home = os.environ.get("HERMES_HOME", "").strip()
    if env_home:
        return Path(env_home)
    if config_path is not None:
        return config_path.parent
    candidates = [
        Path(os.environ.get("LOCALAPPDATA", "")) / "Hermes" / "config.yaml",
        Path(os.environ.get("APPDATA", "")) / "Hermes" / "config.yaml",
        Path.home() / ".hermes" / "config.yaml",
    ]
    for p in candidates:
        if str(p) and p.exists():
            return p.parent
    return Path.home() / ".hermes"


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
            cur_lines.append(line)
    if cur_lines:
        sections.append((cur_key, cur_lines))
    return sections


def parse_hermes_memory_section(text: str) -> dict[str, Any]:
    """Extract memory.* keys from Hermes config.yaml."""
    out: dict[str, Any] = {}
    in_memory = False
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if indent == 0:
            in_memory = bool(re.match(r"^memory:\s*(?:#.*)?$", stripped))
            continue
        if not in_memory:
            continue
        m = re.match(r"^([A-Za-z0-9_]+):\s*(.*?)\s*(?:#.*)?$", stripped)
        if not m:
            continue
        key, val = m.group(1), m.group(2).strip().strip("\"'")
        low = val.lower()
        if low == "true":
            out[key] = True
        elif low == "false":
            out[key] = False
        elif low in ("null", "~", ""):
            out[key] = None
        else:
            out[key] = val
    return out


def upsert_hermes_memory_section(
    text: str,
    *,
    provider: str | None,
    memory_enabled: bool = True,
    user_profile_enabled: bool = True,
) -> str:
    """Update or insert the top-level `memory:` section in Hermes config.yaml.

    Preserves all other sections, comments, and any extra keys already inside `memory:`.
    When `provider` is None, removes `provider:` if present (to disable an exclusive provider).
    """
    desired_ordered: list[tuple[str, str | None]] = [
        ("provider", provider),
        ("memory_enabled", "true" if memory_enabled else "false"),
        ("user_profile_enabled", "true" if user_profile_enabled else "false"),
    ]
    desired_keys = {k for k, _ in desired_ordered}

    sections = _split_yaml_top_sections(text) if text.strip() else []
    new_sections: list[tuple[str | None, list[str]]] = []
    found_memory = False

    for skey, slines in sections:
        if skey != "memory":
            new_sections.append((skey, slines))
            continue

        found_memory = True
        extra_lines: list[str] = []
        for raw in slines[1:]:
            stripped = raw.strip()
            if not stripped or stripped.startswith("#"):
                extra_lines.append(raw)
                continue
            m = re.match(r"^([A-Za-z0-9_]+):", stripped)
            if m and m.group(1) in desired_keys:
                continue
            extra_lines.append(raw)

        rebuilt = [slines[0]]
        for k, v in desired_ordered:
            if v is not None:
                rebuilt.append(f"  {k}: {v}")
        rebuilt.extend(extra_lines)
        new_sections.append(("memory", rebuilt))

    if not found_memory:
        rebuilt = ["memory:"]
        for k, v in desired_ordered:
            if v is not None:
                rebuilt.append(f"  {k}: {v}")
        new_sections.append(("memory", rebuilt))

    chunks = ["\n".join(lines) for _, lines in new_sections]
    out = "\n".join(chunks)
    if out and not out.endswith("\n"):
        out += "\n"
    return out


def read_env_keys(env_path: Path) -> set[str]:
    """Return non-empty key names defined in a .env file."""
    if not env_path.exists():
        return set()
    keys: set[str] = set()
    try:
        for raw in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
            stripped = raw.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            k, v = stripped.split("=", 1)
            k = k.strip()
            v = v.strip().strip("\"'")
            if k and v:
                keys.add(k)
    except OSError:
        pass
    return keys


def upsert_env_file(env_path: Path, updates: dict[str, str]) -> None:
    """Safely update or append KEY=VALUE entries in a .env file without clobbering others."""
    clean_updates = {k.strip(): str(v).strip() for k, v in updates.items() if k.strip() and v is not None}
    if not clean_updates:
        return

    existing_lines: list[str] = []
    if env_path.exists():
        existing_lines = env_path.read_text(encoding="utf-8", errors="replace").splitlines()

    seen: set[str] = set()
    out_lines: list[str] = []
    for raw in existing_lines:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            out_lines.append(raw)
            continue
        k, _ = stripped.split("=", 1)
        k_clean = k.strip()
        if k_clean in clean_updates:
            val = clean_updates[k_clean]
            out_lines.append(f"{k_clean}={val}")
            seen.add(k_clean)
        else:
            out_lines.append(raw)

    for k, val in clean_updates.items():
        if k not in seen:
            out_lines.append(f"{k}={val}")

    env_path.parent.mkdir(parents=True, exist_ok=True)
    env_path.write_text("\n".join(out_lines) + "\n", encoding="utf-8")


def _tcp_reachable(url: str, timeout: float = 0.6) -> bool:
    """Quick TCP reachability check for an HTTP/HTTPS URL."""
    try:
        parsed = urlparse(url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _hub_first_model(hub_port: int, timeout: float = 3.0) -> str | None:
    """First model id served by the SlickHub proxy (/v1/models), or None."""
    url = f"http://127.0.0.1:{hub_port}/v1/models"
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        models = data.get("data") or []
        first = models[0].get("id") if models and isinstance(models[0], dict) else None
        return str(first).strip() if first else None
    except Exception:
        return None


def _docker_container_status(name: str) -> dict[str, Any]:
    """Check whether Docker is available and if the named container exists/runs."""
    docker_bin = shutil.which("docker")
    if not docker_bin:
        return {"docker_available": False, "container_exists": False, "container_running": False, "status": None}
    try:
        res = subprocess.run(
            [docker_bin, "ps", "-a", "--filter", f"name=^/{name}$", "--format", "{{.State}}|{{.Status}}"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        line = (res.stdout or "").strip().splitlines()[0] if (res.stdout or "").strip() else ""
        if not line:
            return {"docker_available": True, "container_exists": False, "container_running": False, "status": None}
        state, _, status = line.partition("|")
        return {
            "docker_available": True,
            "container_exists": True,
            "container_running": state.strip().lower() == "running",
            "status": status.strip() or state.strip(),
        }
    except Exception:
        return {"docker_available": True, "container_exists": False, "container_running": False, "status": None}


def get_hindsight_status(
    *,
    hermes_home: Path | None = None,
    hermes_exe: str | None = None,
    check_runtime: bool = True,
) -> dict[str, Any]:
    """Inspect current Hindsight plugin installation, config, and runtime readiness."""
    home = hermes_home or resolve_hermes_home()
    config_yaml = home / "config.yaml"
    hindsight_cfg_path = home / "hindsight" / "config.json"
    plugin_dir = home / "plugins" / "hindsight"
    env_path = home / ".env"

    plugin_installed = plugin_dir.exists()
    memory_cfg: dict[str, Any] = {}
    if config_yaml.exists():
        try:
            memory_cfg = parse_hermes_memory_section(config_yaml.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            memory_cfg = {}

    hindsight_cfg: dict[str, Any] = {}
    hindsight_cfg_error: str | None = None
    if hindsight_cfg_path.exists():
        try:
            hindsight_cfg = json.loads(hindsight_cfg_path.read_text(encoding="utf-8"))
        except Exception as exc:
            hindsight_cfg_error = str(exc)

    env_keys = read_env_keys(env_path)
    has_api_key = ("HINDSIGHT_API_KEY" in env_keys) or bool(os.environ.get("HINDSIGHT_API_KEY", "").strip())

    mode = str(hindsight_cfg.get("mode") or "local_embedded")
    api_url = str(hindsight_cfg.get("api_url") or (HINDSIGHT_CLOUD_URL if mode == "cloud" else HINDSIGHT_DEFAULT_URL))
    bank_id = str(hindsight_cfg.get("bank_id") or "hermes")

    docker_info = _docker_container_status(HINDSIGHT_CONTAINER_NAME) if check_runtime else {
        "docker_available": shutil.which("docker") is not None,
        "container_exists": False,
        "container_running": False,
        "status": None,
    }
    uvx_available = bool(shutil.which("uvx") or shutil.which("uv"))
    service_online = False
    if check_runtime:
        if mode == "local_external":
            service_online = _tcp_reachable(api_url)
        elif mode == "local_embedded":
            service_online = _tcp_reachable(str(hindsight_cfg.get("api_url") or HINDSIGHT_DEFAULT_URL))

    active = memory_cfg.get("provider") == "hindsight"
    configured = bool(active and hindsight_cfg_path.exists() and not hindsight_cfg_error)

    return {
        "id": "hindsight",
        "name": "Hindsight Memory",
        "category": "memory",
        "hermes_installed": bool(hermes_exe),
        "plugin_installed": plugin_installed,
        "plugin_dir": str(plugin_dir),
        "active": active,
        "configured": configured,
        "memory_provider": memory_cfg.get("provider"),
        "memory_enabled": bool(memory_cfg.get("memory_enabled", True)),
        "user_profile_enabled": bool(memory_cfg.get("user_profile_enabled", True)),
        "config_path": str(hindsight_cfg_path),
        "config_exists": hindsight_cfg_path.exists(),
        "config_error": hindsight_cfg_error,
        "mode": mode,
        "bank_id": bank_id,
        "api_url": api_url,
        "llm_provider": hindsight_cfg.get("llm_provider"),
        "llm_base_url": hindsight_cfg.get("llm_base_url"),
        "llm_model": hindsight_cfg.get("llm_model"),
        "has_api_key": has_api_key,
        "uvx_available": uvx_available,
        "service_online": service_online,
        **docker_info,
    }


def deploy_hindsight(
    *,
    hermes_home: Path | None = None,
    hermes_exe: str | None = None,
    mode: str = "local_embedded",
    bank_id: str = "hermes",
    api_url: str | None = None,
    api_key: str | None = None,
    install_plugin: bool = True,
    deploy_container: bool = False,
    llm_model: str | None = None,
    llm_provider: str | None = None,
    llm_base_url: str | None = None,
    restart: bool = True,
    hub_port: int = 8765,
    memory_enabled: bool = True,
    user_profile_enabled: bool = True,
) -> dict[str, Any]:
    """Install, deploy (optional Docker), and auto-configure Hindsight for Hermes."""
    valid_modes = {"local_embedded", "local_external", "cloud"}
    if mode not in valid_modes:
        raise ValueError(f"Modo inválido '{mode}'. Usa uno de: {', '.join(sorted(valid_modes))}.")

    clean_bank = re.sub(r"[^a-zA-Z0-9._-]", "-", (bank_id or "hermes").strip()) or "hermes"
    home = hermes_home or resolve_hermes_home()
    home.mkdir(parents=True, exist_ok=True)
    steps: list[str] = []
    warnings: list[str] = []

    plugin_dir = home / "plugins" / "hindsight"
    if install_plugin and not plugin_dir.exists():
        if hermes_exe:
            res = subprocess.run(
                [hermes_exe, "plugins", "install", "hindsight"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=90,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if res.returncode != 0:
                detail = (res.stderr or res.stdout or "").strip()[:300]
                raise RuntimeError(f"Error instalando plugin hindsight via Hermes CLI: {detail}")
            steps.append("Plugin 'hindsight' instalado en Hermes.")
        else:
            warnings.append("Hermes CLI no detectado; se escribió la configuración pero falta ejecutar 'hermes plugins install hindsight'.")

    resolved_url = (api_url or "").strip()
    if mode == "local_external" and not resolved_url:
        resolved_url = HINDSIGHT_DEFAULT_URL
    elif mode == "cloud" and not resolved_url:
        resolved_url = HINDSIGHT_CLOUD_URL

    if deploy_container and mode == "local_external":
        docker_bin = shutil.which("docker")
        if not docker_bin:
            raise RuntimeError("Docker no está instalado o no está en el PATH.")
        parsed = urlparse(resolved_url)
        host_port = parsed.port or 8888
        cinfo = _docker_container_status(HINDSIGHT_CONTAINER_NAME)
        if cinfo["container_exists"]:
            if not cinfo["container_running"]:
                r_start = subprocess.run(
                    [docker_bin, "start", HINDSIGHT_CONTAINER_NAME],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=30,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                if r_start.returncode != 0:
                    raise RuntimeError(f"No se pudo arrancar el contenedor {HINDSIGHT_CONTAINER_NAME}: {(r_start.stderr or r_start.stdout).strip()[:300]}")
                steps.append(f"Contenedor Docker '{HINDSIGHT_CONTAINER_NAME}' iniciado.")
            else:
                steps.append(f"Contenedor Docker '{HINDSIGHT_CONTAINER_NAME}' ya estaba activo.")
        else:
            cmd = [
                docker_bin, "run", "-d",
                "--name", HINDSIGHT_CONTAINER_NAME,
                "-p", f"{host_port}:8888",
                "-e", "HINDSIGHT_API_LLM_PROVIDER=openai",
                "-e", f"HINDSIGHT_API_LLM_BASE_URL=http://host.docker.internal:{hub_port}/v1",
                "-e", "HINDSIGHT_API_LLM_API_KEY=local",
                "-v", "slickhub-hindsight-data:/home/hindsight/.pg0",
            ]
            if llm_model and llm_model.strip():
                cmd += ["-e", f"HINDSIGHT_API_LLM_MODEL={llm_model.strip()}"]
            cmd.append(HINDSIGHT_DOCKER_IMAGE)
            r_run = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if r_run.returncode != 0:
                raise RuntimeError(f"Error desplegando contenedor Hindsight: {(r_run.stderr or r_run.stdout).strip()[:300]}")
            steps.append(f"Contenedor Docker '{HINDSIGHT_CONTAINER_NAME}' desplegado en :{host_port} (conectado al proxy :{hub_port}/v1).")

    hindsight_cfg: dict[str, Any] = {
        "mode": mode,
        "bank_id": clean_bank,
    }
    if mode in ("local_external", "cloud") and resolved_url:
        hindsight_cfg["api_url"] = resolved_url

    if mode == "local_embedded":
        lp = (llm_provider or "").strip() or "openai_compatible"
        lb = (llm_base_url or "").strip() or f"http://127.0.0.1:{hub_port}/v1"
        lm = (llm_model or "").strip() or _hub_first_model(hub_port) or ""
        hindsight_cfg["llm_provider"] = lp
        hindsight_cfg["llm_base_url"] = lb
        if lm:
            hindsight_cfg["llm_model"] = lm
        else:
            warnings.append(
                "El proxy del hub no expuso ningún modelo; fija llm_model en hindsight/config.json "
                "para que el daemon pueda extraer memoria."
            )
        steps.append(f"LLM del daemon: provider={lp}, base_url={lb}" + (f", modelo={lm}" if lm else ""))

    hindsight_cfg_path = home / "hindsight" / "config.json"
    hindsight_cfg_path.parent.mkdir(parents=True, exist_ok=True)
    hindsight_cfg_path.write_text(json.dumps(hindsight_cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    steps.append(f"Escrito {hindsight_cfg_path} (modo={mode}, bank_id={clean_bank}).")

    if api_key and api_key.strip():
        upsert_env_file(home / ".env", {"HINDSIGHT_API_KEY": api_key.strip()})
        steps.append("HINDSIGHT_API_KEY guardada en ~/.hermes/.env.")

    config_yaml = home / "config.yaml"
    existing_yaml = config_yaml.read_text(encoding="utf-8", errors="replace") if config_yaml.exists() else ""
    updated_yaml = upsert_hermes_memory_section(
        existing_yaml,
        provider="hindsight",
        memory_enabled=memory_enabled,
        user_profile_enabled=user_profile_enabled,
    )
    config_yaml.write_text(updated_yaml, encoding="utf-8")
    steps.append(f"Activado memory.provider=hindsight en {config_yaml}.")

    if restart and hermes_exe:
        try:
            r_gw = subprocess.run(
                [hermes_exe, "gateway", "restart"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=90,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if r_gw.returncode == 0:
                steps.append("Gateway de Hermes reiniciado — la config surte efecto de inmediato.")
            else:
                warnings.append(
                    f"El gateway no respondió al reinicio: {(r_gw.stderr or r_gw.stdout).strip()[:200]} "
                    "— ejecuta 'hermes gateway restart' a mano."
                )
        except Exception as exc:
            warnings.append(
                f"No se pudo reiniciar el gateway automáticamente ({str(exc)[:160]}); "
                "ejecuta 'hermes gateway restart' a mano."
            )

    status = get_hindsight_status(hermes_home=home, hermes_exe=hermes_exe, check_runtime=True)
    return {
        "ok": True,
        "plugin": "hindsight",
        "steps": steps,
        "warnings": warnings,
        "status": status,
        "message": f"Hindsight autoconfigurado ({mode}) en {home}.",
    }


def disable_hindsight(
    *,
    hermes_home: Path | None = None,
    hermes_exe: str | None = None,
    stop_container: bool = False,
) -> dict[str, Any]:
    """Disable Hindsight as the active memory provider in Hermes config.yaml."""
    home = hermes_home or resolve_hermes_home()
    config_yaml = home / "config.yaml"
    steps: list[str] = []

    if config_yaml.exists():
        existing_yaml = config_yaml.read_text(encoding="utf-8", errors="replace")
        mem = parse_hermes_memory_section(existing_yaml)
        if mem.get("provider") == "hindsight":
            updated_yaml = upsert_hermes_memory_section(
                existing_yaml,
                provider=None,
                memory_enabled=bool(mem.get("memory_enabled", True)),
                user_profile_enabled=bool(mem.get("user_profile_enabled", True)),
            )
            config_yaml.write_text(updated_yaml, encoding="utf-8")
            steps.append("Eliminado memory.provider=hindsight de config.yaml.")

    if stop_container:
        docker_bin = shutil.which("docker")
        if docker_bin:
            cinfo = _docker_container_status(HINDSIGHT_CONTAINER_NAME)
            if cinfo["container_running"]:
                subprocess.run(
                    [docker_bin, "stop", HINDSIGHT_CONTAINER_NAME],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                steps.append(f"Contenedor Docker '{HINDSIGHT_CONTAINER_NAME}' detenido.")

    status = get_hindsight_status(hermes_home=home, hermes_exe=hermes_exe, check_runtime=True)
    return {
        "ok": True,
        "plugin": "hindsight",
        "steps": steps,
        "status": status,
        "message": "Hindsight desactivado en Hermes.",
    }


def get_all_plugins_status(*, hermes_home: Path | None = None, hermes_exe: str | None = None) -> dict[str, Any]:
    """Return status for all supported Hermes plugins in the catalog."""
    home = hermes_home or resolve_hermes_home()
    plugins = [
        get_hindsight_status(hermes_home=home, hermes_exe=hermes_exe, check_runtime=True),
    ]
    return {
        "hermes_home": str(home),
        "hermes_installed": bool(hermes_exe),
        "plugins": plugins,
    }
