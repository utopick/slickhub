"""Cached, hardware-filtered public model scouting (Hugging Face and Reddit)."""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

import httpx

from core.domain.hardware import engine_arch_compat, evaluate_model_fit
from core.domain.node_model_selection import profile_size_rank

CACHE_TTL_S = 6 * 60 * 60
HF_API = "https://huggingface.co/api"
REDDIT_URL = "https://www.reddit.com/r/LocalLLaMA+MLX/search.json"


def _fingerprint(hw: dict[str, Any], engines: set[str], profile: str) -> dict[str, Any]:
    return {
        "arch": str((hw.get("gpu_arch") or {}).get("arch") or ""),
        "vram_gb": float(hw.get("vram_gb") or 0),
        "ram_gb": float(hw.get("ram_gb") or 0),
        "engines": sorted(engines),
        "profile": profile,
    }


def _load_cache(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else None
    except (OSError, ValueError):
        return None


def _save_cache(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _repo_id(item: dict[str, Any]) -> str:
    return str(item.get("id") or item.get("modelId") or "").strip().strip("/")


def _reddit_mentions(data: dict[str, Any]) -> list[dict[str, str]]:
    posts: list[dict[str, str]] = []
    for child in (data.get("data") or {}).get("children", []):
        item = child.get("data") or {}
        title = str(item.get("title") or "")[:240]
        permalink = str(item.get("permalink") or "")
        if title:
            posts.append({"title": title, "url": "https://www.reddit.com" + permalink if permalink.startswith("/") else ""})
    return posts[:30]


def _model_entries(repo: str, tree: list[dict[str, Any]], hw: dict[str, Any], profile: str) -> list[dict[str, Any]]:
    arch = str((hw.get("gpu_arch") or {}).get("arch") or "")
    engine = "llama-server"
    compat = engine_arch_compat(engine, hw.get("gpu_arch") or {"arch": arch, "label": arch})
    if compat.get("status") == "off":
        return []
    found = []
    for item in tree:
        name = str(item.get("path") or "")
        if not name.lower().endswith(".gguf"):
            continue
        size = int(item.get("size") or (item.get("lfs") or {}).get("size") or 0)
        if size <= 0:
            continue
        entry = {"repo": repo, "filename": Path(name).name, "hf_path": name, "size_bytes": size, "expected_size": size, "formula": engine}
        fit = evaluate_model_fit(entry, hw)
        if not fit.get("recommended"):
            continue
        found.append({
            **entry,
            "engine": engine,
            "url": f"https://huggingface.co/{quote(repo, safe='/')}/resolve/main/{quote(name, safe='/')}?download=true",
            "size_human": _human_size(size),
            "fit": fit,
            "profile": profile,
        })
    found.sort(key=lambda x: (profile_size_rank(float(x['size_bytes']) / 1024**3, hw, profile), x['filename'].lower()))
    return found[:3]


def _human_size(size: int) -> str:
    return f"{size / (1024 ** 3):.1f} GB"


async def scout_models(
    hw: dict[str, Any],
    installed_engines: set[str],
    cache_path: Path,
    *,
    profile: str = "balanced",
    refresh: bool = False,
    client_factory: Callable[..., Any] = httpx.AsyncClient,
) -> dict[str, Any]:
    fingerprint = _fingerprint(hw, installed_engines, profile)
    cached = _load_cache(cache_path)
    if cached and cached.get("fingerprint") == fingerprint and not refresh and time.time() - float(cached.get("fetched_at") or 0) < CACHE_TTL_S:
        return {**cached, "cached": True}

    headers = {"User-Agent": "SlickHub/0.3 model scout"}
    suggestions: list[dict[str, Any]] = []
    reddit: list[dict[str, str]] = []
    sources = {"huggingface": "ok", "reddit": "unavailable"}
    try:
        async with client_factory(timeout=12.0, follow_redirects=True, headers=headers) as client:
            hf_response = await client.get(f"{HF_API}/models", params={"filter": "gguf", "pipeline_tag": "text-generation", "sort": "downloads", "direction": "-1", "limit": 6})
            hf_response.raise_for_status()
            repos = [_repo_id(x) for x in hf_response.json() if isinstance(x, dict)]
            for repo in [x for x in repos if x][:6]:
                tree_response = await client.get(f"{HF_API}/models/{quote(repo, safe='/')}/tree/main", params={"recursive": "true", "expand": "true"})
                if tree_response.status_code != 200:
                    continue
                tree = tree_response.json()
                suggestions.extend(_model_entries(repo, tree if isinstance(tree, list) else [], hw, profile))
            reddit_response = await client.get(REDDIT_URL, params={"q": "GGUF local model", "restrict_sr": "on", "sort": "new", "limit": 30})
            if reddit_response.status_code == 200:
                reddit = _reddit_mentions(reddit_response.json())
                sources['reddit'] = 'ok'
            else:
                sources['reddit'] = f'HTTP {reddit_response.status_code}'
    except (httpx.HTTPError, ValueError, TypeError) as exc:
        if cached and cached.get("fingerprint") == fingerprint:
            return {**cached, "cached": True, "stale": True, "refresh_error": str(exc)[:240]}
        return {"ok": False, "cached": False, "fingerprint": fingerprint, "suggestions": [], "reddit": [], "error": str(exc)[:240]}

    reddit_text = " ".join(x["title"].lower() for x in reddit)
    for suggestion in suggestions:
        repo_text = str(suggestion["repo"]).lower()
        model_text = Path(suggestion["filename"]).stem.lower().replace("-", " ").replace("_", " ")
        suggestion["reddit_mentions"] = int(repo_text in reddit_text) + int(bool(model_text and model_text in reddit_text))
    suggestions.sort(key=lambda x: (int(x.get("reddit_mentions") or 0) * -1,
                                    profile_size_rank(float(x['size_bytes']) / 1024**3, hw, profile)))
    payload = {
        "ok": True,
        "cached": False,
        "fetched_at": time.time(),
        "fingerprint": fingerprint,
        "suggestions": suggestions[:12],
        "reddit": reddit,
        "sources": sources,
    }
    try:
        _save_cache(cache_path, payload)
    except OSError:
        pass
    return payload
