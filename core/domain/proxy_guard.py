"""Guard de comandos prohibidos/flageados y monitor de conexiones para el proxy.

Reglas puras (sin FastAPI ni efectos secundarios de red/disco).
"""
from __future__ import annotations

import re
import threading
import time
from collections import deque
from typing import Any

DEFAULT_BLOCKED_PATTERNS: list[str] = [
    r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*f?\b",
    r"\brm\s+-[a-zA-Z]*f[a-zA-Z]*r\b",
    r"\bdel\s+/[fqsa]\b",
    r"\berase\s+/[fqsa]\b",
    r"\b(rd|rmdir)\s+/[sq]\b",
    r"\bRemove-Item\b.*-(Recurse|Force)\b",
    r"\bformat\s+[a-zA-Z]:",
    r"\bmkfs(\.[a-z0-9]+)?\b",
    r"\bdiskpart\b",
    r"\bdd\s+if=",
    r"\bshutdown\b",
    r"\breboot\b",
    r"\b(curl|wget)\b.*\|\s*(sh|bash|zsh|pwsh|powershell)\b",
    r"\b(iwr|Invoke-WebRequest|irm|Invoke-RestMethod)\b.*\|\s*(iex|Invoke-Expression)\b",
    r"\bchmod\s+-R\s+777\b",
    r"\bchown\s+-R\b",
]

ALLOWED_MODES = ("flag", "block")

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "mode": "flag",
    "patterns": list(DEFAULT_BLOCKED_PATTERNS),
}


def get_settings(cfg: dict[str, Any] | None) -> dict[str, Any]:
    raw = (cfg or {}).get("proxy_guard")
    out: dict[str, Any] = {
        "enabled": bool(DEFAULTS["enabled"]),
        "mode": str(DEFAULTS["mode"]),
        "patterns": list(DEFAULT_BLOCKED_PATTERNS),
    }
    if isinstance(raw, dict):
        if "enabled" in raw and raw["enabled"] is not None:
            out["enabled"] = bool(raw["enabled"])
        mode = str(raw.get("mode") or "").strip().lower()
        if mode in ALLOWED_MODES:
            out["mode"] = mode
        pats = raw.get("patterns")
        if isinstance(pats, list):
            cleaned = [str(p).strip() for p in pats if str(p).strip()]
            out["patterns"] = cleaned
    return out


def _match_pattern(pattern: str, text: str) -> tuple[str, str] | None:
    try:
        m = re.search(pattern, text, re.IGNORECASE)
        if not m:
            return None
        s, e = m.start(), m.end()
        matched = m.group(0)[:80]
    except re.error:
        idx = text.lower().find(pattern.lower())
        if idx < 0:
            return None
        s, e = idx, idx + len(pattern)
        matched = text[s : s + min(len(pattern), 80)]
    lo = max(0, s - 80)
    hi = min(len(text), e + 120)
    snippet = re.sub(r"\s+", " ", text[lo:hi]).strip()[:260]
    return matched, snippet


def scan_text(text: str | None, patterns: list[str] | None = None) -> list[dict[str, str]]:
    """Devuelve lista de coincidencias [{pattern, match, snippet}] (máx. 5)."""
    if not text:
        return []
    pats = patterns if patterns is not None else DEFAULT_BLOCKED_PATTERNS
    hits: list[dict[str, str]] = []
    seen: set[str] = set()
    for pat in pats:
        p = str(pat or "").strip()
        if not p:
            continue
        res = _match_pattern(p, text)
        if res and p not in seen:
            matched, snippet = res
            seen.add(p)
            hits.append({"pattern": p, "match": matched, "snippet": snippet})
            if len(hits) >= 5:
                break
    return hits


def scan_messages(messages: Any, patterns: list[str] | None = None) -> list[dict[str, str]]:
    """Escanea mensajes OpenAI (content texto/partes y tool_calls.arguments)."""
    if not isinstance(messages, list):
        return []
    chunks: list[str] = []
    for m in messages:
        if not isinstance(m, dict):
            continue
        content = m.get("content")
        if isinstance(content, str):
            chunks.append(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    chunks.append(part["text"])
        tcs = m.get("tool_calls")
        if isinstance(tcs, list):
            for tc in tcs:
                if isinstance(tc, dict):
                    fn = tc.get("function") or {}
                    if isinstance(fn, dict) and fn.get("arguments"):
                        chunks.append(str(fn.get("arguments")))
    return scan_text("\n".join(chunks), patterns)


class ConnectionMonitor:
    """Buffer circular thread-safe de conexiones del proxy/swarm (estilo knock-knock-tango)."""

    def __init__(self, maxlen: int = 250) -> None:
        self._lock = threading.Lock()
        self._events: deque[dict[str, Any]] = deque(maxlen=max(20, int(maxlen)))
        self._seq = 0
        self._total = 0
        self._flagged = 0
        self._blocked = 0

    def record(
        self,
        *,
        ip: str,
        method: str,
        path: str,
        model: str = "",
        status: int = 200,
        latency_ms: float | None = None,
        action: str = "allow",
        matches: list[dict[str, str]] | None = None,
        snippet: str = "",
        note: str = "",
    ) -> dict[str, Any]:
        norm_action = action if action in ("allow", "flag", "block") else "allow"
        hit_list = list(matches or [])
        snip = str(snippet or (hit_list[0].get("snippet") if hit_list else "") or "")[:300]
        with self._lock:
            self._seq += 1
            self._total += 1
            if norm_action == "flag":
                self._flagged += 1
            elif norm_action == "block":
                self._blocked += 1
            evt: dict[str, Any] = {
                "id": self._seq,
                "ts": time.time(),
                "ip": str(ip or "unknown"),
                "method": str(method or "POST").upper(),
                "path": str(path or ""),
                "model": str(model or ""),
                "status": int(status),
                "latency_ms": round(float(latency_ms), 1) if latency_ms is not None else None,
                "action": norm_action,
                "matches": hit_list,
                "snippet": snip,
                "note": str(note or "")[:200],
            }
            self._events.appendleft(evt)
            return dict(evt)

    def snapshot(self, limit: int = 100) -> dict[str, Any]:
        lim = max(1, min(250, int(limit or 100)))
        with self._lock:
            events = [dict(e) for e in list(self._events)[:lim]]
            unique_ips = sorted({str(e.get("ip") or "") for e in self._events if e.get("ip")})
            return {
                "events": events,
                "stats": {
                    "total": self._total,
                    "flagged": self._flagged,
                    "blocked": self._blocked,
                    "buffered": len(self._events),
                    "unique_ips": len(unique_ips),
                    "ips": unique_ips[:20],
                },
            }

    def clear(self) -> None:
        with self._lock:
            self._events.clear()
            self._total = 0
            self._flagged = 0
            self._blocked = 0
