"""SlickHub Central Hub (sin GPU, Hub & Spoke sobre WebSocket saliente).

Características:
  - Frontal web integrado en `GET /` (mismo estilo flat dark de SlickHub):
      * Solicitudes de adhesión pendientes -> Aprobar / Rechazar en 1 clic.
      * Nodos aprobados (online/offline), GPU, modelos, latencia y Revocar.
      * Registro de auditoría en tiempo real.
  - Dos modos de conexión para nodos rama (`WS /ws/node`):
      1) Con token válido (`HUB_NODE_TOKEN` maestro o token individual ya aprobado) -> online directo.
      2) Sin token -> entra en cola `pending` y espera a que el admin pulse Aprobar en `GET /`.
         Al aprobar, el Hub genera un token único, se lo envía por el mismo WS y lo persiste.
  - API compatible con OpenAI para Hermes Central / Pi / Antigravity:
      * GET  /v1/models
      * POST /v1/chat/completions (sync y streaming SSE)

Variables de entorno:
  HUB_NODE_TOKEN       Token maestro opcional (si coincide, auto-aprueba al nodo).
  HUB_API_KEY          Token para /v1/* y panel admin (si vacío, sin auth).
  HUB_DATA_DIR         Carpeta persistente para hub_state.json (default ./data).
  HUB_INFER_TIMEOUT_S  Timeout de inferencia en segundos (default 180).
"""
from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import os
import secrets
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse

HUB_NODE_TOKEN = (os.environ.get("HUB_NODE_TOKEN") or "").strip()
HUB_API_KEY = (os.environ.get("HUB_API_KEY") or "").strip()
HUB_INFER_TIMEOUT_S = float(os.environ.get("HUB_INFER_TIMEOUT_S") or "180")
HUB_DATA_DIR = Path(os.environ.get("HUB_DATA_DIR") or "./data")
STATE_PATH = HUB_DATA_DIR / "hub_state.json"
HISTORY_DB_PATH = HUB_DATA_DIR / "hub_history.db"
AUTH_PATH = HUB_DATA_DIR / "hub_auth.json"
SESSION_TTL_S = 43200
_AUTH_LOCK = threading.Lock()
_AUTH_STATE: dict[str, Any] = {}
_SESSIONS: dict[str, float] = {}
_CAPTCHAS: dict[str, tuple[str, float]] = {}
_AUTH_FAILURES: dict[str, list[float]] = {}
_AUTH_CHALLENGE_HITS: dict[str, list[float]] = {}
_AUTH_MAX_BODY = 8192
_AUTH_MAX_TRACKED = 4096
_AUTH_WINDOW_S = 900
_PAIR_TOKENS: dict[str, float] = {}
_PAIR_TTL_S = 120
_SETUP_TOKENS: dict[str, float] = {}
_SETUP_TTL_S = 900

app = FastAPI(title="SlickHub Central Hub", version="0.2.2")
try:
    _loaded_auth = json.loads(AUTH_PATH.read_text(encoding="utf-8"))
    if isinstance(_loaded_auth, dict) and all(isinstance(_loaded_auth.get(k), str) for k in ("user", "salt", "hash")):
        _AUTH_STATE.update(_loaded_auth)
except Exception:
    pass


# ---------------------------------------------------------------------------
# Persistencia de nodos aprobados (hub_state.json)
# ---------------------------------------------------------------------------

def _load_approved() -> dict[str, dict[str, Any]]:
    try:
        if STATE_PATH.is_file():
            raw = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("approved"), dict):
                return raw["approved"]
    except Exception:
        pass
    return {}


def _save_approved() -> None:
    try:
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps({"approved": _approved}, indent=2), encoding="utf-8")
        tmp.replace(STATE_PATH)
    except Exception:
        pass


_approved: dict[str, dict[str, Any]] = _load_approved()


@dataclass
class ConnectedNode:
    node_id: str
    name: str
    os_name: str
    ws: WebSocket
    ip: str = ""
    models: list[dict[str, Any]] = field(default_factory=list)
    gpu: dict[str, Any] | None = None
    connected_at: float = field(default_factory=time.time)
    last_seen: float = field(default_factory=time.time)
    requests_served: int = 0
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    node_token: str = ""
    capabilities: dict[str, Any] = field(default_factory=dict)

    async def send_json(self, payload: dict[str, Any]) -> None:
        async with self.send_lock:
            await self.ws.send_json(payload)

    def public(self) -> dict[str, Any]:
        return {
            "id": self.node_id,
            "name": self.name,
            "os": self.os_name,
            "ip": self.ip,
            "models": self.models,
            "gpu": self.gpu,
            "connected_at": self.connected_at,
            "last_seen": self.last_seen,
            "requests_served": self.requests_served,
            "capabilities": self.capabilities,
            "online": True,
        }


@dataclass
class PendingNode:
    node_id: str
    name: str
    os_name: str
    ws: WebSocket
    ip: str = ""
    models: list[dict[str, Any]] = field(default_factory=list)
    gpu: dict[str, Any] | None = None
    requested_at: float = field(default_factory=time.time)
    decision: asyncio.Queue[dict[str, Any]] = field(default_factory=asyncio.Queue)

    def public(self) -> dict[str, Any]:
        return {
            "id": self.node_id,
            "name": self.name,
            "os": self.os_name,
            "ip": self.ip,
            "models_count": len(self.models),
            "gpu": self.gpu,
            "requested_at": self.requested_at,
        }


_nodes: dict[str, ConnectedNode] = {}
_pending_nodes: dict[str, PendingNode] = {}
_pending_reqs: dict[str, asyncio.Queue[dict[str, Any]]] = {}
_req_owners: dict[str, ConnectedNode] = {}
_node_task_limiters: dict[str, Any] = {}
_audit_log: list[dict[str, Any]] = []
_traffic_log: list[dict[str, Any]] = []
_token_stats: dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "total_requests": 0}
_AUDIT_MAX = 500
_TRAFFIC_MAX = 500
_DB_KEEP_MAX = 10000


def _history_conn() -> sqlite3.Connection:
    HISTORY_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(HISTORY_DB_PATH), timeout=5.0)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS audit_events ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, event TEXT NOT NULL, detail_json TEXT NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS traffic_events ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, ip TEXT NOT NULL, target TEXT NOT NULL, "
        "node TEXT NOT NULL, action TEXT NOT NULL, note TEXT NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS stats_kv (k TEXT PRIMARY KEY, v INTEGER NOT NULL)"
    )
    return conn


def _record_tokens(usage: Any, *, inc_req: bool = True) -> None:
    if inc_req:
        _token_stats["total_requests"] += 1
    if isinstance(usage, dict):
        pt = int(usage.get("prompt_tokens") or 0)
        ct = int(usage.get("completion_tokens") or 0)
        tt = int(usage.get("total_tokens") or (pt + ct))
        _token_stats["prompt_tokens"] += max(0, pt)
        _token_stats["completion_tokens"] += max(0, ct)
        _token_stats["total_tokens"] += max(0, tt)
    try:
        with _history_conn() as conn:
            for k, v in _token_stats.items():
                conn.execute("INSERT INTO stats_kv (k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v", (k, int(v)))
    except Exception:
        pass


def _load_history() -> None:
    try:
        with _history_conn() as conn:
            audit_rows = conn.execute(
                "SELECT ts, event, detail_json FROM audit_events ORDER BY id DESC LIMIT ?", (_AUDIT_MAX,)
            ).fetchall()
            traffic_rows = conn.execute(
                "SELECT ts, ip, target, node, action, note FROM traffic_events ORDER BY id DESC LIMIT ?", (_TRAFFIC_MAX,)
            ).fetchall()
        _audit_log.clear()
        for ts, event, detail_json in audit_rows:
            try:
                detail = json.loads(detail_json) if detail_json else {}
            except Exception:
                detail = {}
            _audit_log.append({"ts": float(ts), "event": str(event), **(detail if isinstance(detail, dict) else {})})
        _traffic_log.clear()
        for ts, ip, target, node, action, note in traffic_rows:
            _traffic_log.append({
                "ts": float(ts),
                "ip": str(ip),
                "target": str(target),
                "node": str(node),
                "action": str(action),
                "note": str(note),
            })
        with _history_conn() as conn:
            for k, v in conn.execute("SELECT k, v FROM stats_kv").fetchall():
                if k in _token_stats:
                    _token_stats[k] = int(v)
    except Exception:
        pass


_load_history()


def _record_audit(event: str, **fields: Any) -> None:
    ts = time.time()
    rec = {"ts": ts, "event": event, **fields}
    _audit_log.insert(0, rec)
    if len(_audit_log) > _AUDIT_MAX:
        del _audit_log[_AUDIT_MAX:]
    try:
        with _history_conn() as conn:
            conn.execute(
                "INSERT INTO audit_events (ts, event, detail_json) VALUES (?, ?, ?)",
                (ts, event, json.dumps(fields, ensure_ascii=False)),
            )
            if len(_audit_log) % 100 == 0:
                conn.execute(
                    "DELETE FROM audit_events WHERE id NOT IN (SELECT id FROM audit_events ORDER BY id DESC LIMIT ?)",
                    (_DB_KEEP_MAX,),
                )
    except Exception:
        pass


def _record_traffic(ip: str, target: str, node: str, action: str = "allow", note: str = "") -> None:
    ts = time.time()
    rec = {
        "ts": ts,
        "ip": str(ip or "unknown"),
        "target": str(target or "hub"),
        "node": str(node or ""),
        "action": action if action in ("allow", "flag", "block") else "allow",
        "note": str(note or "")[:120],
    }
    _traffic_log.insert(0, rec)
    if len(_traffic_log) > _TRAFFIC_MAX:
        del _traffic_log[_TRAFFIC_MAX:]
    try:
        with _history_conn() as conn:
            conn.execute(
                "INSERT INTO traffic_events (ts, ip, target, node, action, note) VALUES (?, ?, ?, ?, ?, ?)",
                (ts, rec["ip"], rec["target"], rec["node"], rec["action"], rec["note"]),
            )
            if len(_traffic_log) % 100 == 0:
                conn.execute(
                    "DELETE FROM traffic_events WHERE id NOT IN (SELECT id FROM traffic_events ORDER BY id DESC LIMIT ?)",
                    (_DB_KEEP_MAX,),
                )
    except Exception:
        pass


def _extract_bearer(header: str | None) -> str:
    raw = (header or "").strip()
    if raw.lower().startswith("bearer "):
        return raw[7:].strip()
    return raw


def _secure_equal(left: str, right: str) -> bool:
    """Use byte comparison so valid Unicode passwords do not raise TypeError."""
    try:
        return secrets.compare_digest(left.encode("utf-8"), right.encode("utf-8"))
    except UnicodeEncodeError:
        return False


def _session_ok(req: Request) -> bool:
    token = req.cookies.get("slickhub_session", "")
    exp = _SESSIONS.get(token, 0)
    if exp < time.time():
        _SESSIONS.pop(token, None)
        return False
    return bool(token)


def _check_api_key(req: Request) -> None:
    tok = _extract_bearer(req.headers.get("authorization"))
    if HUB_API_KEY and tok and _secure_equal(tok, HUB_API_KEY):
        return
    if _session_ok(req):
        if req.method not in ("GET", "HEAD", "OPTIONS"):
            origin = req.headers.get("origin")
            if not origin or origin.rstrip("/") != str(req.base_url).rstrip("/"):
                raise HTTPException(status_code=403, detail="Cross-site request denied")
        return
    raise HTTPException(status_code=401, detail="Authentication required")


def _new_captcha_answer() -> str:
    return "".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(4))


_CAPTCHA_GLYPHS = {
    "A": ("0E", "11", "11", "1F", "11", "11", "11"), "B": ("1E", "11", "11", "1E", "11", "11", "1E"),
    "C": ("0F", "10", "10", "10", "10", "10", "0F"), "D": ("1E", "11", "11", "11", "11", "11", "1E"),
    "E": ("1F", "10", "10", "1E", "10", "10", "1F"), "F": ("1F", "10", "10", "1E", "10", "10", "10"),
    "G": ("0F", "10", "10", "13", "11", "11", "0F"), "H": ("11", "11", "11", "1F", "11", "11", "11"),
    "J": ("07", "02", "02", "02", "02", "12", "0C"), "K": ("11", "12", "14", "18", "14", "12", "11"),
    "L": ("10", "10", "10", "10", "10", "10", "1F"), "M": ("11", "1B", "15", "15", "11", "11", "11"),
    "N": ("11", "19", "15", "13", "11", "11", "11"), "P": ("1E", "11", "11", "1E", "10", "10", "10"),
    "Q": ("0E", "11", "11", "11", "15", "12", "0D"), "R": ("1E", "11", "11", "1E", "14", "12", "11"),
    "S": ("0F", "10", "10", "0E", "01", "01", "1E"), "T": ("1F", "04", "04", "04", "04", "04", "04"),
    "U": ("11", "11", "11", "11", "11", "11", "0E"), "V": ("11", "11", "11", "11", "11", "0A", "04"),
    "W": ("11", "11", "11", "15", "15", "15", "0A"), "X": ("11", "11", "0A", "04", "0A", "11", "11"),
    "Y": ("11", "11", "0A", "04", "04", "04", "04"), "Z": ("1F", "01", "02", "04", "08", "10", "1F"),
    "2": ("0E", "11", "01", "02", "04", "08", "1F"), "3": ("1E", "01", "01", "0E", "01", "01", "1E"),
    "4": ("02", "06", "0A", "12", "1F", "02", "02"), "5": ("1F", "10", "10", "1E", "01", "01", "1E"),
    "6": ("0E", "10", "10", "1E", "11", "11", "0E"), "7": ("1F", "01", "02", "04", "08", "08", "08"),
    "8": ("0E", "11", "11", "0E", "11", "11", "0E"), "9": ("0E", "11", "11", "0F", "01", "01", "0E"),
}


def _captcha_image(answer: str) -> str:
    """Return a self-contained, font-free bitmap-style SVG data URI."""
    parts = ['<svg xmlns="http://www.w3.org/2000/svg" width="168" height="48" viewBox="0 0 168 48"><rect width="168" height="48" fill="#07110e"/>']
    for _ in range(22):
        x, y = secrets.randbelow(168), secrets.randbelow(48)
        parts.append(f'<path d="M{x} {y}h2v1h-2z" fill="#246047"/>')
    for index, char in enumerate(answer):
        ox, oy = 10 + index * 39 + secrets.randbelow(5), 10 + secrets.randbelow(5)
        rows = _CAPTCHA_GLYPHS[char]
        for row, bits in enumerate(rows):
            value = int(bits, 16)
            for col in range(5):
                if value & (1 << (4 - col)):
                    parts.append(f'<path d="M{ox + col * 4} {oy + row * 4}h3v3h-3z" fill="#8dffc0"/>')
    parts.append('</svg>')
    import base64
    return 'data:image/svg+xml;base64,' + base64.b64encode(''.join(parts).encode('ascii')).decode('ascii')


def _verify_captcha(body: dict[str, Any]) -> bool:
    saved = _CAPTCHAS.pop(str(body.get("challenge") or ""), None)
    return bool(saved and saved[1] >= time.time() and _secure_equal(str(body.get("captcha") or "").replace(" ", "").upper(), saved[0]))


def _prune_auth_state(now: float | None = None) -> None:
    now = time.time() if now is None else now
    for token, expiry in list(_SESSIONS.items()):
        if expiry <= now:
            _SESSIONS.pop(token, None)
    for key, (_answer, expiry) in list(_CAPTCHAS.items()):
        if expiry <= now:
            _CAPTCHAS.pop(key, None)
    for table in (_AUTH_FAILURES, _AUTH_CHALLENGE_HITS):
        for ip, hits in list(table.items()):
            recent = [stamp for stamp in hits if now - stamp < _AUTH_WINDOW_S]
            if recent:
                table[ip] = recent[-(30 if table is _AUTH_CHALLENGE_HITS else 8):]
            else:
                table.pop(ip, None)
    for table in (_SESSIONS, _CAPTCHAS, _AUTH_FAILURES, _AUTH_CHALLENGE_HITS):
        while len(table) > _AUTH_MAX_TRACKED:
            table.pop(next(iter(table)))


def _auth_fail(ip: str) -> None:
    now = time.time()
    _prune_auth_state(now)
    _AUTH_FAILURES[ip] = (_AUTH_FAILURES.get(ip, []) + [now])[-8:]
    _prune_auth_state(now)


def _auth_limited(ip: str) -> bool:
    return len([t for t in _AUTH_FAILURES.get(ip, []) if time.time() - t < _AUTH_WINDOW_S]) >= 8


def _check_same_origin(req: Request) -> None:
    origin = req.headers.get("origin")
    if origin and origin.rstrip("/") != str(req.base_url).rstrip("/"):
        raise HTTPException(403, "Cross-origin request denied")


async def _read_auth_body(req: Request) -> dict[str, Any]:
    if req.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise HTTPException(400, "Expected application/json")
    _check_same_origin(req)
    chunks: list[bytes] = []
    size = 0
    async for chunk in req.stream():
        size += len(chunk)
        if size > _AUTH_MAX_BODY:
            raise HTTPException(413, "Authentication request too large")
        chunks.append(chunk)
    try:
        body = json.loads(b"".join(chunks))
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(400, "Invalid JSON body")
    if not isinstance(body, dict):
        raise HTTPException(400, "JSON body must be an object")
    return body


def _password_hash(password: str, salt: bytes) -> bytes:
    try:
        encoded = password.encode("utf-8")
    except UnicodeEncodeError:
        raise HTTPException(400, "Invalid password encoding")
    return hashlib.scrypt(encoded, salt=salt, n=2**15, r=8, p=1, dklen=32, maxmem=64 * 1024 * 1024)


def _issue_session(user: str, *, secure: bool = False) -> JSONResponse:
    _prune_auth_state()
    while len(_SESSIONS) >= _AUTH_MAX_TRACKED:
        _SESSIONS.pop(next(iter(_SESSIONS)))
    token = secrets.token_urlsafe(32)
    _SESSIONS[token] = time.time() + SESSION_TTL_S
    response = JSONResponse({"ok": True, "user": user, "expires_in": SESSION_TTL_S})
    response.set_cookie("slickhub_session", token, max_age=SESSION_TTL_S, httponly=True, secure=secure, samesite="strict", path="/")
    return response


def _is_valid_node_token(node_id: str, token: str) -> bool:
    if not token:
        return False
    if HUB_NODE_TOKEN and _secure_equal(token, HUB_NODE_TOKEN):
        return True
    rec = _approved.get(node_id)
    if rec and rec.get("token"):
        return _secure_equal(token, str(rec["token"]))
    return False


def _resolve_target(model: str) -> tuple[ConnectedNode | None, str]:
    nodes = list(_nodes.values())
    if "/" in model:
        prefix, rest = model.split("/", 1)
        for n in nodes:
            if n.name == prefix or n.node_id == prefix:
                return n, rest
    for n in nodes:
        for m in n.models:
            if str(m.get("id") or "") == model:
                return n, model
    return None, model


# ---------------------------------------------------------------------------
# Frontal Web integrado (GET /)
# ---------------------------------------------------------------------------

_DASHBOARD_HTML = """<!doctype html>
<html lang="es">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover" />
<meta name="theme-color" content="#05080a" />
<meta name="apple-mobile-web-app-capable" content="yes" />
<meta name="mobile-web-app-capable" content="yes" />
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent" />
<meta name="apple-mobile-web-app-title" content="SlickHub" />
<link rel="manifest" href="/manifest.webmanifest" />
<link rel="icon" type="image/svg+xml" href="/icon.svg" />
<link rel="apple-touch-icon" href="/icon.svg" />
<title>SlickHub Central Hub</title>
<style>
  :root {
    --bg: #05080a; --panel: #0a1114; --deep: #040709;
    --border: #1c4634; --text: #8dffc0; --muted: #3d8a66;
    --mint: #8dffc0; --cy: #5ef2ff; --amber: #ffb000; --red: #ff3d81;
    --radius: 0px; --radius-sm: 0px;
    --mono: ui-monospace, "SF Mono", "Cascadia Mono", Menlo, Consolas, "DejaVu Sans Mono", monospace;
    --glow: 0 0 6px color-mix(in srgb, var(--text) 30%, transparent);
    --font: var(--mono);
  }
  [data-theme="amber"] {
    --bg: #0a0600; --panel: #140c02; --deep: #070400;
    --border: #4a3208; --text: #ffb000; --muted: #8a5f10;
    --mint: #ffb000; --cy: #ffd866; --amber: #fff0b0; --red: #ff5a1f;
  }
  [data-theme="ice"] {
    --bg: #04070d; --panel: #0a1220; --deep: #03050a;
    --border: #1b3550; --text: #a8d8ff; --muted: #4a7396;
    --mint: #a8d8ff; --cy: #ffffff; --amber: #7df9ff; --red: #5e8bff;
  }
  [data-theme="synth"] {
    --bg: #0b0414; --panel: #150a24; --deep: #07020e;
    --border: #3f1f5c; --text: #ff9be8; --muted: #8a4f9c;
    --mint: #3df5ff; --cy: #3df5ff; --amber: #ffe14d; --red: #ff7a3d;
  }
  [data-theme="red"] {
    --bg: #0a0303; --panel: #160707; --deep: #060202;
    --border: #4d1915; --text: #ff6b5e; --muted: #8f3a33;
    --mint: #ff6b5e; --cy: #ffc2b0; --amber: #ffb000; --red: #ffffff;
  }
  [data-theme="mono"] {
    --bg: #060606; --panel: #101010; --deep: #040404;
    --border: #333333; --text: #d8d8d8; --muted: #777777;
    --mint: #d8d8d8; --cy: #ffffff; --amber: #ffffff; --red: #9a9a9a;
  }
  [data-theme="classic"] {
    --bg: #0b0b0c; --panel: #141416; --deep: #0e0e10;
    --border: rgba(255,255,255,0.08); --text: #ededed; --muted: #8e8e93;
    --mint: #3ce5b4; --cy: #3ce5b4; --amber: #e5a93b; --red: #f87171;
    --radius: 10px; --radius-sm: 6px; --glow: none;
    --font: system-ui, -apple-system, "Segoe UI", sans-serif;
  }
  * { box-sizing: border-box; }
  html, body { height: 100%; }
  body {
    margin: 0; font-family: var(--font); background: var(--bg); color: var(--text);
    text-shadow: var(--glow); font-size: 13px;
    display: grid; grid-template-rows: auto auto minmax(0, 1fr);
    height: 100dvh; overflow: hidden;
  }
  @media (max-width: 960px) {
    html, body { height: auto; }
    body { display: block; overflow: auto; }
  }
  body.crt::after {
    content: ""; position: fixed; inset: 0; pointer-events: none; z-index: 99;
    background:
      repeating-linear-gradient(0deg, rgba(0,0,0,.20) 0 1px, transparent 1px 3px),
      radial-gradient(ellipse at center, transparent 58%, rgba(0,0,0,.48));
  }
  [data-theme="classic"].crt::after { display: none; }
  header {
    display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap;
    padding: 12px 20px; background: var(--panel); border-bottom: 1px solid var(--border);
  }
  h1 {
    font-size: 15px; margin: 0; font-weight: 600; display: flex; align-items: center; gap: 10px;
    letter-spacing: .22em; color: var(--cy); text-transform: uppercase;
    text-shadow: 2px 0 color-mix(in srgb, var(--red) 75%, transparent), -1px 0 color-mix(in srgb, var(--cy) 50%, transparent);
  }
  [data-theme="classic"] h1 { letter-spacing: 0; text-transform: none; color: var(--text); text-shadow: none; }
  h1 .cur { color: var(--red); animation: hubBlink 1.1s steps(1) infinite; margin-left: -6px; }
  [data-theme="classic"] h1 .cur { display: none; }
  @keyframes hubBlink { 50% { opacity: 0; } }
  .pill {
    font-family: var(--mono); font-size: 10.5px; letter-spacing: .08em; padding: 3px 8px;
    border-radius: var(--radius-sm); border: 1px solid var(--border);
    color: var(--mint); background: color-mix(in srgb, var(--mint) 8%, transparent);
    text-shadow: none;
  }
  .pill.warn { color: var(--amber); background: color-mix(in srgb, var(--amber) 10%, transparent); border-color: color-mix(in srgb, var(--amber) 50%, transparent); }
  .hdr-clock { font-family: var(--mono); font-size: 11px; color: var(--muted); }
  .wrap {
    width: 100%; height: 100%; min-height: 0;
    padding: 10px clamp(12px, 1.8vw, 24px) calc(12px + env(safe-area-inset-bottom));
    display: grid; grid-template-rows: auto minmax(0, 1fr); gap: 10px;
    overflow: hidden;
  }
  @media (max-width: 640px) {
    header { padding: calc(10px + env(safe-area-inset-top)) 12px 10px; gap: 8px; }
    h1 { font-size: 13px; letter-spacing: .12em; }
    #apiKeyInput { width: 100% !important; flex: 1 1 100%; }
    header .row { width: 100%; justify-content: space-between; }
    .tabs { grid-template-columns: repeat(2, minmax(0, 1fr)); padding: 8px 10px 0; gap: 5px; }
    .tab { padding: 9px 8px; font-size: 10.5px; }
    .kpis { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    #wyTopGrid, #hpane-stats > div { grid-template-columns: 1fr !important; }
    .insp-grid { grid-template-columns: 1fr 1fr; }
    .card { padding: 10px; }
    button, select, input { min-height: 36px; }
  }
  .wrap:has(.err-box[style*="block"]) { grid-template-rows: auto auto minmax(0, 1fr); }
  @media (max-width: 960px) { .wrap { height: auto; display: grid; grid-template-rows: none; overflow: visible; } }
  .kpis { display: grid; grid-template-columns: repeat(8, minmax(0, 1fr)); gap: 6px; }
  @media (max-width: 1180px) { .kpis { grid-template-columns: repeat(4, minmax(0, 1fr)); } }
  @media (max-width: 640px) { .kpis { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
  .kpi { background: var(--panel); border: 1px solid var(--border); border-radius: var(--radius); padding: 6px 10px; display: flex; align-items: baseline; justify-content: space-between; gap: 6px; min-width: 0; }
  .kpi span { display: block; font-size: 9.5px; color: var(--muted); letter-spacing: .08em; text-transform: uppercase; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .kpi b { display: block; font-family: var(--mono); font-size: 15px; color: var(--cy); white-space: nowrap; }
  [data-theme="classic"] .kpi span { letter-spacing: 0; text-transform: none; }
  [data-theme="classic"] .kpi b { color: var(--text); }
  .card { background: var(--panel); border: 1px solid var(--border); border-radius: var(--radius); padding: 12px 14px; overflow-x: auto; display: flex; flex-direction: column; min-width: 0; }
  .card-title {
    font-size: 11.5px; font-weight: 600; margin-bottom: 10px; letter-spacing: .14em; text-transform: uppercase;
    color: var(--cy); display: flex; justify-content: space-between; align-items: center;
    padding-bottom: 6px; border-bottom: 1px dashed color-mix(in srgb, var(--border) 80%, transparent);
  }
  [data-theme="classic"] .card-title { letter-spacing: 0; text-transform: none; color: var(--text); border-bottom: none; padding-bottom: 0; }
  table { width: 100%; border-collapse: collapse; font-size: 12px; }
  th, td { text-align: left; padding: 7px 6px; border-bottom: 1px solid color-mix(in srgb, var(--border) 70%, transparent); }
  th { font-size: 10.5px; color: var(--amber); font-weight: 500; letter-spacing: .1em; text-transform: uppercase; }
  [data-theme="classic"] th { color: var(--muted); letter-spacing: 0; text-transform: none; }
  tr:last-child td { border-bottom: none; }
  .mono { font-family: var(--mono); }
  .muted { color: var(--muted); }
  .badge {
    font-family: var(--mono); font-size: 10px; padding: 2px 7px; border-radius: var(--radius-sm);
    border: 1px solid var(--border); display: inline-block; letter-spacing: .06em; text-shadow: none;
  }
  .badge.ok { color: var(--mint); border-color: color-mix(in srgb, var(--mint) 55%, transparent); background: color-mix(in srgb, var(--mint) 10%, transparent); }
  .badge.off { color: var(--muted); background: var(--deep); }
  .badge.warn { color: var(--amber); border-color: color-mix(in srgb, var(--amber) 55%, transparent); background: color-mix(in srgb, var(--amber) 10%, transparent); }
  .badge.err { color: var(--red); border-color: color-mix(in srgb, var(--red) 55%, transparent); background: color-mix(in srgb, var(--red) 10%, transparent); }
  button, select {
    font-family: var(--mono); font-size: 11.5px; padding: 5px 10px; border-radius: var(--radius-sm); cursor: pointer;
    background: var(--deep); color: var(--text); border: 1px solid var(--border); text-shadow: none;
  }
  button:hover, select:hover { border-color: var(--cy); color: var(--cy); }
  button.ok { color: var(--mint); border-color: color-mix(in srgb, var(--mint) 55%, transparent); background: color-mix(in srgb, var(--mint) 10%, transparent); }
  button.danger { color: var(--red); border-color: color-mix(in srgb, var(--red) 55%, transparent); background: color-mix(in srgb, var(--red) 10%, transparent); }
  button.on-toggle { color: var(--cy); border-color: var(--cy); box-shadow: inset 0 0 10px color-mix(in srgb, var(--cy) 20%, transparent); }
  select option { background: var(--panel); color: var(--text); }
  input {
    background: var(--deep); color: var(--text); border: 1px solid var(--border);
    border-radius: var(--radius-sm); padding: 5px 9px; font-family: var(--mono); font-size: 11.5px;
    caret-color: var(--red);
  }
  input:focus, select:focus, button:focus-visible { outline: 0; border-color: var(--cy); }
  .row { display: flex; gap: 6px; align-items: center; flex-wrap: wrap; }
  .err-box { color: var(--red); font-size: 12px; font-family: var(--mono); display: none; border: 1px solid var(--red); padding: 6px 10px; background: color-mix(in srgb, var(--red) 8%, transparent); }
  .tabs {
    display: grid; grid-template-columns: repeat(6, minmax(0, 1fr)); gap: 6px;
    padding: 10px clamp(12px, 1.8vw, 24px) 0; width: 100%;
  }
  @media (max-width: 1020px) { .tabs { grid-template-columns: repeat(3, minmax(0, 1fr)); } }
  @media (max-width: 600px) { .tabs { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
  .tab {
    background: var(--panel); color: var(--text); border: 1px solid var(--border);
    border-radius: var(--radius-sm); padding: 8px 10px; font-size: 11.5px; font-weight: 500;
    cursor: pointer; display: flex; align-items: center; gap: 6px; text-align: left;
    letter-spacing: .08em; text-transform: uppercase;
  }
  .tab .tidx { color: var(--muted); }
  .tab .tled { margin-left: auto; color: var(--muted); font-size: 10px; }
  .tab.led-ok .tled { color: var(--mint); }
  .tab.led-warn .tled { color: var(--amber); }
  .tab.led-err .tled { color: var(--red); }
  .tab:hover { border-color: var(--cy); color: var(--cy); }
  .tab.active {
    color: var(--cy); border-color: var(--cy);
    box-shadow: inset 0 0 14px color-mix(in srgb, var(--cy) 18%, transparent);
  }
  [data-theme="classic"] .tab { letter-spacing: 0; text-transform: none; }
  [data-theme="classic"] .tab .tidx, [data-theme="classic"] .tab .tled { display: none; }
  .pane { display: none; gap: 10px; min-height: 0; height: 100%; overflow: hidden; }
  .pane.active { display: grid; }
  #hpane-swarm.active { grid-template-rows: minmax(0, 1fr) minmax(0, auto); }
  #hpane-swarm > .card { max-height: 22vh; overflow-y: auto; }
  #hpane-traffic.active { grid-template-rows: minmax(0, 1fr); }
  #hpane-nodes.active, #hpane-mcp.active, #hpane-security.active, #hpane-stats.active { overflow-y: auto; align-content: start; }
  @media (max-width: 960px) {
    .pane { height: auto; overflow: visible; }
    #hpane-swarm > .card { max-height: none; }
  }
  .split { display: grid; grid-template-columns: minmax(0, 1.85fr) minmax(300px, 0.75fr); gap: 10px; align-items: stretch; min-height: 0; height: 100%; }
  @media (max-width: 960px) { .split { grid-template-columns: 1fr; height: auto; } }
  .viz-wrap {
    background: var(--deep); border: 1px solid var(--border); border-radius: var(--radius-sm);
    overflow: hidden; min-height: 0; height: 100%; flex: 1; position: relative;
  }
  .viz-wrap svg { width: 100%; height: 100%; display: block; }
  @media (max-width: 960px) { .viz-wrap { min-height: 340px; } .viz-wrap svg { min-height: 340px; } }
  @keyframes hubPulse { 0% { stroke-dashoffset: 36; opacity: 0.95; } 100% { stroke-dashoffset: 0; opacity: 0.45; } }
  .hub-edge-anim { stroke-dasharray: 6 6; animation: hubPulse 1.15s linear infinite; }
  .feed-list { display: flex; flex-direction: column; gap: 6px; min-height: 0; overflow-y: auto; flex: 1; }
  .feed-item { background: var(--deep); border: 1px solid var(--border); border-radius: var(--radius-sm); padding: 7px 9px; font-size: 11.5px; }
  .insp-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-top: 10px; }
  .insp-box { background: var(--deep); border: 1px solid var(--border); border-radius: var(--radius-sm); padding: 8px 10px; }
  .insp-box span { display: block; font-size: 10px; color: var(--muted); }
  .insp-box b { font-family: var(--mono); font-size: 13px; }
</style>
</head>
<body class="crt">
<header>
  <h1>SlickHub Central Hub<span class="cur">█</span> <span class="pill" id="hdrStatus">online</span></h1>
  <div class="row">
    <span class="hdr-clock" id="hdrClock">--:--:--</span>
    <button onclick="hubLogout()" id="btnLogout" style="display:none">Log out</button>
    <button onclick="openQrModal()" id="btnQr" title="QR Mobile Login">QR</button>
    <select id="themeSel" onchange="setTheme(this.value)" title="Theme">
      <option value="phosphor">PHOSPHOR</option>
      <option value="amber">AMBER</option>
      <option value="ice">ICE</option>
      <option value="synth">SYNTH</option>
      <option value="red">RED</option>
      <option value="mono">MONO</option>
      <option value="classic">CLASSIC</option>
    </select>
    <button onclick="toggleCrt()" id="btnCrt" class="on-toggle">CRT</button>
    <button onclick="toggleLang()" id="btnLang">EN</button>
    <button onclick="refresh()">↻</button>
  </div>
</header>
<nav class="tabs">
  <button class="tab active" data-htab="stats" onclick="setTab('stats')"><span class="tidx">[01]</span><span id="tabStats">Stats</span><span class="tled">●</span></button>
  <button class="tab" data-htab="swarm" onclick="setTab('swarm')"><span class="tidx">[02]</span><span id="tabSwarm">Swarm Map</span><span class="tled">●</span></button>
  <button class="tab" data-htab="traffic" onclick="setTab('traffic')"><span class="tidx">[03]</span><span id="tabTraffic">Traffic Monitor</span><span class="tled">●</span></button>
  <button class="tab" data-htab="nodes" onclick="setTab('nodes')"><span class="tidx">[04]</span><span id="tabNodes">Nodes &amp; Network</span><span class="tled">●</span></button>
  <button class="tab" data-htab="mcp" onclick="setTab('mcp')"><span class="tidx">[05]</span><span id="tabMcp">MCP</span><span class="tled">●</span></button>
  <button class="tab" data-htab="security" onclick="setTab('security')"><span class="tidx">[06]</span><span id="tabSecurity">Flags &amp; Audit</span><span class="tled">●</span></button>
</nav>
<div class="wrap">
  <div class="err-box" id="errBox"></div>
  <div class="kpis">
    <div class="kpi"><span id="lblKOnline">Nodes online</span><b id="kOnline">0</b></div>
    <div class="kpi"><span id="lblKPending">Pending</span><b id="kPending" style="color:var(--amber)">0</b></div>
    <div class="kpi"><span id="lblKModels">Models</span><b id="kModels">0</b></div>
    <div class="kpi"><span id="lblKReqs">Requests</span><b id="kReqs">0</b></div>
    <div class="kpi"><span>Tokens</span><b id="wyTokens">0</b></div>
    <div class="kpi"><span>Served</span><b id="wyReqs">0</b></div>
    <div class="kpi"><span>VRAM</span><b id="wyVram">--</b></div>
    <div class="kpi"><span id="lblStAudit">Audit</span><b id="stAudit">0</b></div>
  </div>

  <div class="pane" id="hpane-nodes">
    <div class="card">
      <div class="card-title"><span id="lblPendTitle">Pending join requests</span><span class="badge warn" id="pendBadge">0</span></div>
      <table>
        <thead><tr><th id="thPNode">Node</th><th>OS</th><th>IP</th><th>GPU</th><th id="thPModels">Models</th><th style="text-align:right" id="thPDec">Decision</th></tr></thead>
        <tbody id="pendingBody"><tr><td colspan="6" class="muted" id="emptyPend">No pending requests.</td></tr></tbody>
      </table>
    </div>

    <div class="card">
      <div class="card-title"><span id="lblNodesTitle">Swarm nodes</span><span class="mono muted" id="nodesMeta" style="font-size:11px">WS /ws/node</span></div>
      <table>
        <thead><tr><th id="thNNode">Node</th><th id="thNState">Status</th><th>OS / IP</th><th>GPU</th><th id="thNModels">Models</th><th>Reqs</th><th style="text-align:right" id="thNAction">Action</th></tr></thead>
        <tbody id="nodesBody"><tr><td colspan="7" class="muted" id="emptyNodes">No nodes connected yet.</td></tr></tbody>
      </table>
    </div>
  </div>

  <div class="pane" id="hpane-swarm">
    <div class="split">
      <div class="card">
        <div class="card-title"><span id="lblHexTitle">Swarm hexagonal map</span><span class="badge ok" id="hexBadge">LIVE</span></div>
        <div class="viz-wrap"><svg id="hubHexSvg" viewBox="0 0 860 440" preserveAspectRatio="xMidYMid meet"></svg></div>
      </div>
      <div class="card">
        <div class="card-title"><span id="lblInspTitle">Tactical inspector</span><span class="badge ok" id="inspBadge">HUB</span></div>
        <div class="mono" style="font-size:14px;font-weight:600" id="inspName">CENTRAL HUB</div>
        <div class="mono muted" style="font-size:11.5px;margin-top:2px" id="inspSub">WS /ws/node · /v1/chat/completions</div>
        <div class="insp-grid">
          <div class="insp-box"><span id="lblInsOnline">Online</span><b id="insM1">0</b></div>
          <div class="insp-box"><span id="lblInsPending">Pending</span><b id="insM2" style="color:var(--amber)">0</b></div>
          <div class="insp-box"><span id="lblInsModels">Models</span><b id="insM3">0</b></div>
          <div class="insp-box"><span id="lblInsReqs">Requests</span><b id="insM4">0</b></div>
        </div>
        <div class="row" style="margin-top:12px" id="inspActions"></div>
        <div style="margin-top:12px;padding-top:10px;border-top:1px dashed var(--border);display:grid;gap:6px">
          <div class="mono" style="font-size:10.5px;color:var(--cy);letter-spacing:.1em;text-transform:uppercase" id="lblQuickTest">Swarm Quick Test</div>
          <select id="qtModel" style="width:100%"><option value="">-- model --</option></select>
          <div class="row" style="flex-wrap:nowrap">
            <input id="qtPrompt" type="text" value="Reply with: SWARM OK" style="flex:1;min-width:0" />
            <button class="ok" onclick="runSwarmQuickTest()" id="btnQtRun">Run</button>
            <button onclick="runSwarmMeshTest('qtOut')" id="btnQtMesh" title="Dialog across all online nodes">Mesh</button>
            <button onclick="openSwarmTestModal()" id="btnQtModal" title="Open full Swarm test modal">Modal</button>
          </div>
          <pre class="mono" id="qtOut" style="margin:0;background:var(--deep);border:1px solid var(--border);padding:7px 9px;font-size:10.5px;max-height:92px;overflow:auto;white-space:pre-wrap;color:var(--muted)">--</pre>
        </div>
      </div>
    </div>
    <div class="card">
      <div class="card-title"><span id="lblSwarmModels">Aggregated Swarm models (/v1/models)</span><span class="mono muted" id="swarmModelsCount" style="font-size:11px">0</span></div>
      <table>
        <thead><tr><th id="thSMId">Model ID</th><th id="thSMNode">Node</th><th>OS</th><th id="thSMState">State</th></tr></thead>
        <tbody id="swarmModelsBody"><tr><td colspan="4" class="muted" id="emptySM">No models online.</td></tr></tbody>
      </table>
    </div>
  </div>

  <div class="pane" id="hpane-traffic">
    <div class="split">
      <div class="card">
        <div class="card-title"><span id="lblTrafficTitle">Live graphical connection monitor</span><span class="mono muted" id="trSync" style="font-size:11px">--</span></div>
        <div class="viz-wrap"><svg id="hubTrafficSvg" viewBox="0 0 860 440" preserveAspectRatio="xMidYMid meet"></svg></div>
        <div class="row muted mono" style="margin-top:8px;font-size:11px;gap:14px">
          <span><i style="display:inline-block;width:9px;height:9px;border-radius:50%;background:var(--mint);margin-right:5px"></i>OK / allow</span>
          <span><i style="display:inline-block;width:9px;height:9px;border-radius:50%;background:var(--amber);margin-right:5px"></i>FLAG</span>
          <span><i style="display:inline-block;width:9px;height:9px;border-radius:50%;background:var(--red);margin-right:5px"></i>BLOCK</span>
        </div>
      </div>
      <div class="card">
        <div class="card-title"><span id="lblFeedTitle">Recent activity</span><span class="mono muted" id="feedCount" style="font-size:11px">0</span></div>
        <div class="feed-list" id="hubTrafficFeed"><div class="muted" style="font-size:12px">No traffic recorded yet.</div></div>
      </div>
    </div>
  </div>

  <div class="pane" id="hpane-mcp">
    <div class="card">
      <div class="card-title"><span id="lblMcpTitle">MCP Server (StreamableHTTP · JSON-RPC 2.0)</span><span class="badge ok" id="mcpBadge">/mcp</span></div>
      <div class="row" style="justify-content:space-between;flex-wrap:wrap;margin-bottom:10px">
        <div class="mono" style="font-size:12px"><span class="muted" id="lblMcpEndpoint">Endpoint:</span> <b id="mcpUrlTxt">/mcp</b></div>
        <div class="row">
          <button onclick="mcpTestInfo()" id="btnMcpInfo">Test GET /mcp</button>
          <button class="ok" onclick="mcpListModels()" id="btnMcpList">Run swarm_list_models</button>
        </div>
      </div>
      <pre class="mono" id="mcpOut" style="background:var(--deep);border:1px solid var(--border);border-radius:7px;padding:10px;font-size:11px;max-height:220px;overflow:auto;white-space:pre-wrap;color:var(--muted)">--</pre>
    </div>
    <div class="card">
      <div class="card-title"><span id="lblMcpTools">Available tools</span><span class="mono muted" style="font-size:11px">3</span></div>
      <table>
        <thead><tr><th>Tool</th><th id="thMcpDesc">Description</th></tr></thead>
        <tbody>
          <tr><td class="mono"><b>swarm_list_models</b></td><td class="muted" id="mcpToolListDesc">Live catalog of online/offline Swarm nodes and models.</td></tr>
          <tr><td class="mono"><b>swarm_ask</b></td><td class="muted" id="mcpToolAskDesc">Send a one-shot prompt to any model in the Swarm (e.g. reviewer role).</td></tr>
          <tr><td class="mono"><b>swarm_review</b></td><td class="muted" id="mcpToolReviewDesc">Review a change or proposal with a Swarm model.</td></tr>
        </tbody>
      </table>
    </div>
    <div class="card">
      <div class="card-title"><span id="lblMcpCfg">Hermes configuration snippet</span><button onclick="mcpCopyCfg()" id="btnMcpCopy">Copy YAML</button></div>
      <pre class="mono" id="mcpCfgPre" style="background:var(--deep);border:1px solid var(--border);border-radius:7px;padding:10px;font-size:11.5px;overflow:auto"></pre>
    </div>
  </div>

  <div class="pane" id="hpane-security">
    <div class="card">
      <div class="card-title"><span id="lblAuditTitle">Recent audit &amp; flags</span><span class="mono muted" id="auditMeta" style="font-size:11px">--</span></div>
      <table>
        <thead><tr><th id="thATime">Time</th><th id="thAEvt">Event</th><th id="thADetail">Detail</th></tr></thead>
        <tbody id="auditBody"><tr><td colspan="3" class="muted" id="emptyAudit">No events.</td></tr></tbody>
      </table>
    </div>
  </div>

  <div class="pane active" id="hpane-stats">
    <div style="display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px;align-items:stretch;min-height:0" id="wyTopGrid">
      <div class="card" style="justify-content:space-between">
        <div class="card-title"><span id="lblWyCond">MU-TH-UR 6000 // SWARM STATUS</span><span class="badge ok" id="wyCondBadge">NOMINAL</span></div>
        <svg id="wyGaugesSvg" viewBox="0 0 600 185" style="width:100%;flex:1;min-height:155px;display:block"></svg>
        <div class="row mono" id="wyVramLegend" style="justify-content:center;gap:12px;font-size:10.5px;padding:4px 6px;margin-top:2px;border-top:1px dashed var(--border);flex-wrap:wrap"></div>
      </div>
      <div class="card">
        <div class="card-title"><span id="lblStBarTitle">SIGNAL TELEMETRY // ALLOW · FLAG · BLOCK</span><span class="mono muted" id="stBarMeta" style="font-size:10.5px">hub_history.db</span></div>
        <svg id="wyHistSvg" viewBox="0 0 600 175" style="width:100%;height:auto;display:block;background:var(--deep);border:1px solid var(--border);flex:1"></svg>
        <div style="display:flex;height:10px;width:100%;border:1px solid var(--border);background:var(--deep);overflow:hidden;margin-top:8px">
          <div id="stSegAllow" style="background:var(--mint);width:0%;transition:width .25s"></div>
          <div id="stSegFlag" style="background:var(--amber);width:0%;transition:width .25s"></div>
          <div id="stSegBlock" style="background:var(--red);width:0%;transition:width .25s"></div>
        </div>
        <div class="row mono" style="justify-content:space-between;margin-top:5px;font-size:10.5px">
          <span style="color:var(--mint)"><span id="lblStAllow">Allowed</span>: <b id="stAllow">0</b></span>
          <span style="color:var(--amber)"><span id="lblStFlag">Flagged</span>: <b id="stFlag">0</b></span>
          <span style="color:var(--red)"><span id="lblStBlock">Blocked</span>: <b id="stBlock">0</b></span>
        </div>
      </div>
    </div>
    <div style="display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px;align-items:stretch;min-height:0">
      <div class="card">
        <div class="card-title"><span id="lblDiagTitle">Diagnostics &amp; Smoke Tests</span><span class="badge ok" id="diagBadge">READY</span></div>
        <div class="row" style="margin-bottom:8px">
          <button onclick="diagCheck('/health','GET /health')" id="btnDiagHealth">Test /health</button>
          <button onclick="diagCheck('/v1/models','GET /v1/models')" id="btnDiagModels">Test /v1/models</button>
          <button onclick="diagCheck('/mcp','GET /mcp')" id="btnDiagMcp">Test /mcp</button>
          <button class="ok" onclick="runSwarmQuickTest('diagOut')" id="btnDiagInfer">Test Inference</button>
          <button onclick="runSwarmMeshTest('diagOut')" id="btnDiagMesh">Test Mesh (All Nodes)</button>
        </div>
        <pre class="mono" id="diagOut" style="margin:0;background:var(--deep);border:1px solid var(--border);padding:8px 10px;font-size:11px;min-height:84px;max-height:140px;overflow:auto;white-space:pre-wrap;color:var(--muted)">--</pre>
      </div>
      <div class="card">
        <div class="card-title"><span id="lblStNodes">Per-node telemetry</span><span class="mono muted" id="stNodesCount" style="font-size:11px">0</span></div>
        <table>
          <thead><tr><th>Node</th><th>Status</th><th>GPU / VRAM</th><th>Models</th><th>Reqs</th></tr></thead>
          <tbody id="stNodesBody"><tr><td colspan="5" class="muted">No nodes.</td></tr></tbody>
        </table>
      </div>
    </div>
    <div style="display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px;align-items:stretch;min-height:0;flex:1">
      <div class="card">
        <div class="card-title"><span>SWARM TOPOLOGY // RADAR</span><span class="badge ok">LIVE</span></div>
        <svg id="wyMiniSwarmSvg" viewBox="0 0 600 175" style="width:100%;height:100%;min-height:150px;display:block;background:var(--deep);border:1px solid var(--border)"></svg>
      </div>
      <div class="card">
        <div class="card-title"><span>LIVE UPLINK // NETWORK FLOW</span><span class="mono muted" id="wyNetMeta" style="font-size:10.5px">0 LINKS</span></div>
        <svg id="wyMiniNetSvg" viewBox="0 0 600 175" style="width:100%;height:100%;min-height:150px;display:block;background:var(--deep);border:1px solid var(--border)"></svg>
      </div>
    </div>
  </div>
</div>
<div id="qrModal" style="display:none;position:fixed;inset:0;z-index:130;background:rgba(0,0,0,0.78);align-items:center;justify-content:center;padding:16px" onclick="if(event.target===this)closeQrModal()">
  <div class="card" style="width:min(360px,94vw);display:grid;gap:10px;text-align:center;border-color:var(--cy);box-shadow:0 0 28px color-mix(in srgb,var(--cy) 22%,transparent)">
    <div class="card-title">
      <span>MOBILE QR // AUTO-LOGIN</span>
      <button class="danger" onclick="closeQrModal()">CLOSE</button>
    </div>
    <div id="qrBox" style="background:var(--deep);border:1px solid var(--border);padding:14px;display:grid;place-items:center;min-height:220px">Loading QR...</div>
    <div class="muted mono" style="font-size:10.5px">Scan to sign in once within two minutes. / Escanea para iniciar sesión una vez en dos minutos.</div>
  </div>
</div>
<div id="swarmTestModal" style="display:none;position:fixed;inset:0;z-index:120;background:rgba(0,0,0,0.72);align-items:center;justify-content:center;padding:16px" onclick="if(event.target===this)closeSwarmTestModal()">
  <div class="card" style="width:min(760px,96vw);max-height:86vh;display:grid;gap:10px;border-color:var(--cy);box-shadow:0 0 28px color-mix(in srgb,var(--cy) 22%,transparent)">
    <div class="card-title">
      <span>SWARM TEST CONSOLE // DIRECT &amp; INTERNODE MESH</span>
      <button class="danger" onclick="closeSwarmTestModal()">CLOSE [ESC]</button>
    </div>
    <div class="row" style="flex-wrap:wrap">
      <select id="qtModalModel" style="flex:1;min-width:220px"></select>
      <button class="ok" onclick="runSwarmQuickTest('qtModalOut','qtModalModel','qtModalPrompt')">Direct Test (1 Node)</button>
      <button onclick="runSwarmMeshTest('qtModalOut')">Mesh Dialog (All Nodes)</button>
    </div>
    <input id="qtModalPrompt" type="text" value="Reply with: SWARM OK" style="width:100%" />
    <pre class="mono" id="qtModalOut" style="margin:0;background:var(--deep);border:1px solid var(--border);padding:10px;font-size:11.5px;min-height:220px;max-height:48vh;overflow:auto;white-space:pre-wrap;color:var(--muted)">Ready. Choose Direct Test or Mesh Dialog.</pre>
  </div>
</div>
<script>
  const I18N = {
    es: {
      tab_nodes: 'Red y Nodos', tab_swarm: 'Mapa Swarm', tab_traffic: 'Monitor Tráfico', tab_mcp: 'MCP', tab_security: 'Flags y Auditoría', tab_stats: 'Stats',
      qt_title: 'Swarm Quick Test', qt_run: 'Probar', st_allow: 'Permitidas', st_flag: 'Flagged', st_block: 'Bloqueadas', st_audit: 'Eventos audit',
      st_bar: 'Reparto de tráfico (SQLite persistente)', diag_title: 'Diagnóstico y smoke tests', st_nodes: 'Estadísticas por nodo',
      mcp_title: 'Servidor MCP (StreamableHTTP · JSON-RPC 2.0)', mcp_endpoint: 'Endpoint:',
      mcp_info_btn: 'Probar GET /mcp', mcp_list_btn: 'Ejecutar swarm_list_models',
      mcp_tools: 'Herramientas disponibles', mcp_desc: 'Descripción',
      mcp_list_desc: 'Catálogo en vivo de nodos y modelos online/offline del Swarm.',
      mcp_ask_desc: 'Envía un prompt puntual a cualquier modelo del Swarm (p. ej. rol reviewer).', mcp_review_desc: 'Revisa un cambio o propuesta con un modelo del Swarm.',
      mcp_cfg: 'Snippet de configuración para Hermes', mcp_copy: 'Copiar YAML', mcp_copied: 'Copiado',
      hex_title: 'Mapa hexagonal del Swarm', insp_title: 'Inspector táctico', traffic_title: 'Monitor gráfico de conexiones en vivo',
      feed_title: 'Actividad reciente', traffic_empty: 'Sin tráfico registrado todavía.',
      swarm_models: 'Modelos agregados del Swarm (/v1/models)', swarm_empty: 'Sin modelos online.',
      th_sm_id: 'Model ID', th_sm_node: 'Nodo', th_sm_state: 'Estado', loaded: 'CARGADO', ready: 'DISPONIBLE',
      key_ph: 'HUB_API_KEY (si aplica)', save_key: 'Guardar key',
      k_online: 'Nodos online', k_pending: 'Pendientes', k_models: 'Modelos', k_reqs: 'Peticiones',
      pend_title: 'Solicitudes pendientes de adhesión', pend_empty: 'Sin solicitudes pendientes.',
      nodes_title: 'Nodos del enjambre', nodes_empty: 'Ningún nodo conectado todavía.',
      audit_title: 'Auditoría reciente', audit_empty: 'Sin eventos.',
      th_node: 'Nodo', th_models: 'Modelos', th_dec: 'Decisión', th_state: 'Estado',
      th_action: 'Acción', th_time: 'Hora', th_evt: 'Evento', th_detail: 'Detalle',
      approve: 'Aprobar', reject: 'Rechazar', revoke: 'Revocar',
      pending_pill: (n) => `${n} pendiente(s)`,
      auth_err: 'Inicia sesión para ver y gestionar nodos.',
      logout: 'Cerrar sesión',
      err_http: (s) => `Error ${s}`,
    },
    en: {
      tab_nodes: 'Nodes & Network', tab_swarm: 'Swarm Map', tab_traffic: 'Traffic Monitor', tab_mcp: 'MCP', tab_security: 'Flags & Audit', tab_stats: 'Stats',
      qt_title: 'Swarm Quick Test', qt_run: 'Run', st_allow: 'Allowed', st_flag: 'Flagged', st_block: 'Blocked', st_audit: 'Audit Events',
      st_bar: 'Traffic breakdown (persisted SQLite)', diag_title: 'Diagnostics & Smoke Tests', st_nodes: 'Per-node statistics',
      mcp_title: 'MCP Server (StreamableHTTP · JSON-RPC 2.0)', mcp_endpoint: 'Endpoint:',
      mcp_info_btn: 'Test GET /mcp', mcp_list_btn: 'Run swarm_list_models',
      mcp_tools: 'Available tools', mcp_desc: 'Description',
      mcp_list_desc: 'Live catalog of online/offline Swarm nodes and models.',
      mcp_ask_desc: 'Send a one-shot prompt to any model in the Swarm (e.g. reviewer role).', mcp_review_desc: 'Review a change or proposal with a Swarm model.',
      mcp_cfg: 'Hermes configuration snippet', mcp_copy: 'Copy YAML', mcp_copied: 'Copied',
      hex_title: 'Swarm hexagonal map', insp_title: 'Tactical inspector', traffic_title: 'Live graphical connection monitor',
      feed_title: 'Recent activity', traffic_empty: 'No traffic recorded yet.',
      swarm_models: 'Aggregated Swarm models (/v1/models)', swarm_empty: 'No models online.',
      th_sm_id: 'Model ID', th_sm_node: 'Node', th_sm_state: 'State', loaded: 'LOADED', ready: 'AVAILABLE',
      key_ph: 'HUB_API_KEY (if set)', save_key: 'Save key',
      k_online: 'Nodes online', k_pending: 'Pending', k_models: 'Models', k_reqs: 'Requests',
      pend_title: 'Pending join requests', pend_empty: 'No pending requests.',
      nodes_title: 'Swarm nodes', nodes_empty: 'No nodes connected yet.',
      audit_title: 'Recent audit', audit_empty: 'No events.',
      th_node: 'Node', th_models: 'Models', th_dec: 'Decision', th_state: 'Status',
      th_action: 'Action', th_time: 'Time', th_evt: 'Event', th_detail: 'Detail',
      approve: 'Approve', reject: 'Reject', revoke: 'Revoke',
      pending_pill: (n) => `${n} pending`,
      auth_err: 'Sign in to view and manage nodes.',
      logout: 'Log out',
      err_http: (s) => `Error ${s}`,
    },
  };
  let lang = localStorage.getItem('slickhub_hub_lang') || ((navigator.language || '').toLowerCase().startsWith('es') ? 'es' : 'en');
  function t() { return I18N[lang] || I18N.en; }
  function setTab(id) {
    document.querySelectorAll('.tab').forEach(b => b.classList.toggle('active', b.dataset.htab === id));
    document.querySelectorAll('.pane').forEach(p => p.classList.toggle('active', p.id === 'hpane-' + id));
    localStorage.setItem('slickhub_hub_tab', id);
  }
  function applyLang() {
    const d = t();
    document.documentElement.lang = lang;
    document.getElementById('tabNodes').textContent = d.tab_nodes;
    document.getElementById('tabMcp').textContent = d.tab_mcp;
    document.getElementById('tabSwarm').textContent = d.tab_swarm;
    document.getElementById('tabTraffic').textContent = d.tab_traffic;
    document.getElementById('tabSecurity').textContent = d.tab_security;
    document.getElementById('tabStats').textContent = d.tab_stats;
    document.getElementById('lblQuickTest').textContent = d.qt_title;
    document.getElementById('btnQtRun').textContent = d.qt_run;
    document.getElementById('lblStAllow').textContent = d.st_allow;
    document.getElementById('lblStFlag').textContent = d.st_flag;
    document.getElementById('lblStBlock').textContent = d.st_block;
    document.getElementById('lblStAudit').textContent = d.st_audit;
    document.getElementById('lblStBarTitle').textContent = d.st_bar;
    document.getElementById('lblDiagTitle').textContent = d.diag_title;
    document.getElementById('lblStNodes').textContent = d.st_nodes;
    document.getElementById('lblMcpTitle').textContent = d.mcp_title;
    document.getElementById('lblMcpEndpoint').textContent = d.mcp_endpoint;
    document.getElementById('btnMcpInfo').textContent = d.mcp_info_btn;
    document.getElementById('btnMcpList').textContent = d.mcp_list_btn;
    document.getElementById('lblMcpTools').textContent = d.mcp_tools;
    document.getElementById('thMcpDesc').textContent = d.mcp_desc;
    document.getElementById('mcpToolListDesc').textContent = d.mcp_list_desc;
    document.getElementById('mcpToolAskDesc').textContent = d.mcp_ask_desc;
    document.getElementById('mcpToolReviewDesc').textContent = d.mcp_review_desc;
    document.getElementById('lblMcpCfg').textContent = d.mcp_cfg;
    document.getElementById('btnMcpCopy').textContent = d.mcp_copy;
    const mcpUrl = location.origin + '/mcp';
    document.getElementById('mcpUrlTxt').textContent = mcpUrl;
    document.getElementById('mcpCfgPre').textContent =
`mcp_servers:\n  slickhub_swarm:\n    url: "${mcpUrl}"\n    timeout: 120\n    headers:\n      Authorization: "Bearer <HUB_API_KEY>"`;
    document.getElementById('lblHexTitle').textContent = d.hex_title;
    document.getElementById('lblInspTitle').textContent = d.insp_title;
    document.getElementById('lblTrafficTitle').textContent = d.traffic_title;
    document.getElementById('lblFeedTitle').textContent = d.feed_title;
    document.getElementById('lblSwarmModels').textContent = d.swarm_models;
    document.getElementById('thSMId').textContent = d.th_sm_id;
    document.getElementById('thSMNode').textContent = d.th_sm_node;
    document.getElementById('thSMState').textContent = d.th_sm_state;
    document.getElementById('btnLang').textContent = lang.toUpperCase();
    document.getElementById('btnLogout').textContent = d.logout;
    document.getElementById('lblKOnline').textContent = d.k_online;
    document.getElementById('lblKPending').textContent = d.k_pending;
    document.getElementById('lblKModels').textContent = d.k_models;
    document.getElementById('lblKReqs').textContent = d.k_reqs;
    document.getElementById('lblPendTitle').textContent = d.pend_title;
    document.getElementById('lblNodesTitle').textContent = d.nodes_title;
    document.getElementById('lblAuditTitle').textContent = d.audit_title;
    document.getElementById('thPNode').textContent = d.th_node;
    document.getElementById('thPModels').textContent = d.th_models;
    document.getElementById('thPDec').textContent = d.th_dec;
    document.getElementById('thNNode').textContent = d.th_node;
    document.getElementById('thNState').textContent = d.th_state;
    document.getElementById('thNModels').textContent = d.th_models;
    document.getElementById('thNAction').textContent = d.th_action;
    document.getElementById('thATime').textContent = d.th_time;
    document.getElementById('thAEvt').textContent = d.th_evt;
    document.getElementById('thADetail').textContent = d.th_detail;
  }
  function toggleLang() {
    lang = lang === 'es' ? 'en' : 'es';
    localStorage.setItem('slickhub_hub_lang', lang);
    applyLang();
    refresh();
  }
  let legacyBootstrapKey = (new URLSearchParams(location.search).get('key') || localStorage.getItem('slickhub_hub_api_key') || '').trim();
  if (new URLSearchParams(location.search).has('key')) history.replaceState(null, '', location.pathname + location.hash);
  let hubAuthenticated = false;
  let hubRefreshPending = false;
  applyLang();
  const savedTab = localStorage.getItem('slickhub_hub_tab');
  if (savedTab && document.getElementById('hpane-' + savedTab)) setTab(savedTab);
  async function consumePairing() {
    const token = new URLSearchParams(location.hash.slice(1)).get('pair');
    if (!token) return;
    history.replaceState(null, '', location.pathname + location.search);
    await fetch('/auth/pair/consume', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({token})});
  }
  function hdrs() { return { 'Content-Type': 'application/json' }; }
  function esc(s) { return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
  async function decide(id, action) {
    const r = await fetch(`/api/nodes/${encodeURIComponent(id)}/${action}`, { method: 'POST', headers: hdrs() });
    if (!r.ok) showErr(t().err_http(r.status));
    refresh();
  }
  function showErr(m) {
    const b = document.getElementById('errBox');
    b.style.display = m ? 'block' : 'none';
    b.textContent = m || '';
  }
  async function refresh() {
    if (!hubAuthenticated || hubRefreshPending) return;
    hubRefreshPending = true;
    const d = t();
    try {
      const [nRes, aRes, mRes, tRes] = await Promise.all([
        fetch('/api/nodes', { headers: hdrs() }),
        fetch('/api/audit?limit=40', { headers: hdrs() }),
        fetch('/v1/models', { headers: hdrs() }),
        fetch('/api/traffic?limit=60', { headers: hdrs() }),
      ]);
      if (nRes.status === 401) { hubAuthenticated = false; window.showAuthGate?.(); return; }
      if (!nRes.ok) { showErr(d.err_http(nRes.status)); return; }
      showErr('');
      const nd = await nRes.json();
      const ad = aRes.ok ? await aRes.json() : { events: [] };
      const md = mRes.ok ? await mRes.json() : { data: [] };
      const td = tRes.ok ? await tRes.json() : { events: [] };
      const smList = md.data || [];
      document.getElementById('swarmModelsCount').textContent = smList.length;
      const smb = document.getElementById('swarmModelsBody');
      smb.innerHTML = smList.length ? smList.map(m => `<tr>
        <td class="mono">${esc(m.id)}</td>
        <td class="mono muted">${esc(m.owned_by || '--')}</td>
        <td class="mono muted">${esc(m.node_os || '--')}</td>
        <td><span class="badge ${m.loaded ? 'ok' : 'off'}">${esc(m.loaded ? d.loaded : d.ready)}</span></td>
      </tr>`).join('') : `<tr><td colspan="4" class="muted">${esc(d.swarm_empty)}</td></tr>`;
      const online = (nd.nodes || []).filter(n => n.online);
      const pending = nd.pending || [];
      const modelsCount = online.reduce((a, n) => a + (n.models || []).length, 0);
      const reqsCount = online.reduce((a, n) => a + (n.requests_served || 0), 0);
      document.getElementById('kOnline').textContent = online.length;
      document.getElementById('kPending').textContent = pending.length;
      document.getElementById('kModels').textContent = modelsCount;
      document.getElementById('kReqs').textContent = reqsCount;
      document.getElementById('pendBadge').textContent = pending.length;
      const hdr = document.getElementById('hdrStatus');
      hdr.textContent = pending.length ? d.pending_pill(pending.length) : `${online.length} online`;
      hdr.className = 'pill' + (pending.length ? ' warn' : '');

      const pb = document.getElementById('pendingBody');
      pb.innerHTML = pending.length ? pending.map(p => `<tr>
        <td class="mono"><b>${esc(p.name)}</b><div class="muted" style="font-size:10px">${esc(p.id)}</div></td>
        <td>${esc(p.os)}</td>
        <td class="mono muted">${esc(p.ip || '--')}</td>
        <td class="mono muted">${esc(p.gpu?.name || '--')}</td>
        <td class="mono">${p.models_count || 0}</td>
        <td style="text-align:right">
          <button class="ok" onclick="decide(${esc(JSON.stringify(p.id))},'approve')">${esc(d.approve)}</button>
          <button class="danger" onclick="decide(${esc(JSON.stringify(p.id))},'reject')">${esc(d.reject)}</button>
        </td>
      </tr>`).join('') : `<tr><td colspan="6" class="muted">${esc(d.pend_empty)}</td></tr>`;

      const allNodes = nd.nodes || [];
      const nb = document.getElementById('nodesBody');
      nb.innerHTML = allNodes.length ? allNodes.map(n => {
        const mlist = (n.models || []).map(m => m.id).slice(0, 3).join(', ') + ((n.models || []).length > 3 ? '…' : '');
        return `<tr>
          <td class="mono"><b>${esc(n.name)}</b><div class="muted" style="font-size:10px">${esc(n.id)}</div></td>
          <td><span class="badge ${n.online ? 'ok' : 'off'}">${n.online ? 'ONLINE' : 'OFFLINE'}</span></td>
          <td class="mono muted">${esc(n.os)} · ${esc(n.ip || '--')}</td>
          <td class="mono muted">${esc(n.gpu?.name || '--')}</td>
          <td class="mono" title="${esc((n.models || []).map(m => m.id).join(', '))}">${esc(mlist || '--')}</td>
          <td class="mono">${n.requests_served || 0}</td>
          <td style="text-align:right"><button class="danger" onclick="decide(${esc(JSON.stringify(n.id))},'revoke')">${esc(d.revoke)}</button></td>
        </tr>`;
      }).join('') : `<tr><td colspan="7" class="muted">${esc(d.nodes_empty)}</td></tr>`;

      const ab = document.getElementById('auditBody');
      const evts = ad.events || [];
      document.getElementById('auditMeta').textContent = new Date().toLocaleTimeString();
      ab.innerHTML = evts.length ? evts.map(e => {
        const ts = e.ts ? new Date(e.ts * 1000).toLocaleTimeString() : '--';
        const { ts: _t, event, ...rest } = e;
        const cls = event.includes('fail') || event.includes('reject') || event.includes('revoke') ? 'err' : (event.includes('pending') ? 'warn' : 'ok');
        return `<tr><td class="mono muted">${esc(ts)}</td><td><span class="badge ${cls}">${esc(event)}</span></td><td class="mono muted" style="font-size:11px">${esc(JSON.stringify(rest))}</td></tr>`;
      }).join('') : `<tr><td colspan="3" class="muted">${esc(d.audit_empty)}</td></tr>`;

      // Update Inspector KPIs & Hexagonal Swarm SVG
      document.getElementById('insM1').textContent = online.length;
      document.getElementById('insM2').textContent = pending.length;
      document.getElementById('insM3').textContent = modelsCount;
      document.getElementById('insM4').textContent = reqsCount;
      renderHexMap(allNodes, pending);
      renderTrafficViz(td.events || [], d);
      // Dynamic LED indicators on tabs
      const led = (tab, cls) => {
        const b = document.querySelector(`.tab[data-htab="${tab}"]`);
        if (!b) return;
        b.classList.remove('led-ok', 'led-warn', 'led-err');
        if (cls) b.classList.add(cls);
      };
      led('swarm', online.length ? 'led-ok' : '');
      led('nodes', pending.length ? 'led-warn' : (online.length ? 'led-ok' : ''));
      led('traffic', (td.events || []).some(e => e.action === 'block') ? 'led-err' : ((td.events || []).length ? 'led-ok' : ''));
      led('mcp', 'led-ok');
      // Populate Quick Test model selector without losing selection
      const qtSel = document.getElementById('qtModel');
      const qtMSel = document.getElementById('qtModalModel');
      [qtSel, qtMSel].forEach(sel => {
        if (!sel) return;
        const prev = sel.value;
        sel.innerHTML = smList.length
          ? smList.map(m => `<option value="${esc(m.id)}">${esc(m.id)}</option>`).join('')
          : '<option value="">-- no models online --</option>';
        if (prev && smList.some(m => m.id === prev)) sel.value = prev;
      });
      // Update Stats tab (Weyland-Yutani telemetry)
      const trEvts = td.events || [];
      const nAllow = trEvts.filter(e => e.action === 'allow').length;
      const nFlag = trEvts.filter(e => e.action === 'flag').length;
      const nBlock = trEvts.filter(e => e.action === 'block').length;
      const nTot = Math.max(1, nAllow + nFlag + nBlock);
      document.getElementById('stAllow').textContent = nAllow;
      document.getElementById('stFlag').textContent = nFlag;
      document.getElementById('stBlock').textContent = nBlock;
      document.getElementById('stAudit').textContent = evts.length;
      document.getElementById('stSegAllow').style.width = ((nAllow / nTot) * 100).toFixed(1) + '%';
      document.getElementById('stSegFlag').style.width = ((nFlag / nTot) * 100).toFixed(1) + '%';
      document.getElementById('stSegBlock').style.width = ((nBlock / nTot) * 100).toFixed(1) + '%';
      const gpuTot = (g) => Number(g?.total_gb ?? g?.vram_gb ?? 0);
      const gpuUsed = (g) => Number(g?.used_gb ?? g?.vram_used_gb ?? 0);
      const totalVram = online.reduce((a, n) => a + gpuTot(n.gpu), 0);
      const usedVram = online.reduce((a, n) => a + gpuUsed(n.gpu), 0);
      const linkPct = allNodes.length ? (online.length / allNodes.length) * 100 : 0;
      const vramPct = totalVram > 0 ? Math.min(100, (usedVram / totalVram) * 100) : 0;
      const intPct = (nAllow / nTot) * 100;
      const stData = await fetch('/api/stats', { headers: hdrs() }).then(r => r.ok ? r.json() : {}).catch(() => ({}));
      const tokTot = Number(stData.total_tokens || 0);
      document.getElementById('wyTokens').textContent = tokTot >= 1000 ? (tokTot / 1000).toFixed(1) + 'k' : tokTot;
      document.getElementById('wyReqs').textContent = Number(stData.total_requests || reqsCount);
      document.getElementById('wyVram').textContent = totalVram > 0 ? `${usedVram.toFixed(1)}/${totalVram.toFixed(0)}G` : '--';
      const condBadge = document.getElementById('wyCondBadge');
      if (condBadge) {
        if (!online.length) { condBadge.className = 'badge err'; condBadge.textContent = 'OFFLINE'; }
        else if (nBlock > 0 || pending.length > 0) { condBadge.className = 'badge warn'; condBadge.textContent = 'CAUTION'; }
        else { condBadge.className = 'badge ok'; condBadge.textContent = 'NOMINAL'; }
      }
      renderWyGauges(linkPct, vramPct, intPct, online, allNodes.length, totalVram, usedVram);
      renderWyHist(trEvts);
      renderWyMiniSwarm(allNodes, pending);
      renderWyMiniNet(trEvts);
      document.getElementById('stNodesCount').textContent = allNodes.length;
      document.getElementById('stNodesBody').innerHTML = allNodes.length ? allNodes.map(n => {
        const gt = gpuTot(n.gpu), gu = gpuUsed(n.gpu);
        const vg = gt > 0 ? `${gu.toFixed(1)}/${gt.toFixed(0)} GB` : '--';
        return `<tr>
          <td class="mono"><b>${esc(n.name)}</b></td>
          <td><span class="badge ${n.online ? 'ok' : 'off'}">${n.online ? 'ONLINE' : 'OFFLINE'}</span></td>
          <td class="mono muted">${esc(n.gpu?.name || '--')} · ${esc(vg)}</td>
          <td class="mono">${(n.models || []).length}</td>
          <td class="mono">${n.requests_served || 0}</td>
        </tr>`;
      }).join('') : '<tr><td colspan="5" class="muted">No nodes.</td></tr>';
      led('stats', online.length ? 'led-ok' : '');
      led('security', evts.some(e => e.event && (e.event.includes('fail') || e.event.includes('reject') || e.event.includes('revoke'))) ? 'led-err' : (evts.length ? 'led-ok' : ''));
    } catch (e) { showErr(e.message); }
    finally { hubRefreshPending = false; }
  }
  function hexPts(cx, cy, r) {
    const pts = [];
    for (let i = 0; i < 6; i++) {
      const a = Math.PI / 3 * i - Math.PI / 6;
      pts.push(`${(cx + r * Math.cos(a)).toFixed(1)},${(cy + r * Math.sin(a)).toFixed(1)}`);
    }
    return pts.join(' ');
  }
  function renderHexMap(nodes, pending) {
    const svg = document.getElementById('hubHexSvg');
    if (!svg) return;
    const W = 860, H = 440, cx = W / 2, cy = H / 2;
    const items = [
      ...nodes.map(n => ({ ...n, kind: n.online ? 'online' : 'offline' })),
      ...pending.map(p => ({ ...p, kind: 'pending', models: Array(p.models_count || 0) })),
    ];
    const parts = [
      '<defs><pattern id="hxGrid" width="52" height="45" patternUnits="userSpaceOnUse"><polygon points="26,0 52,11.2 52,33.8 26,45 0,33.8 0,11.2" fill="none" stroke="rgba(255,255,255,0.035)" stroke-width="1"/></pattern></defs>',
      `<rect width="${W}" height="${H}" fill="url(#hxGrid)"/>`,
    ];
    items.forEach((it, idx) => {
      const ang = (Math.PI * 2 * idx) / Math.max(1, items.length) - Math.PI / 2;
      const rx = 250, ry = 148;
      const nx = cx + rx * Math.cos(ang), ny = cy + ry * Math.sin(ang);
      const col = it.kind === 'online' ? cssVar('--mint', '#8dffc0') : (it.kind === 'pending' ? cssVar('--amber', '#ffb000') : cssVar('--muted', '#64748b'));
      parts.push(`<line x1="${cx}" y1="${cy}" x2="${nx}" y2="${ny}" stroke="${col}" stroke-opacity="0.32" stroke-width="1.6"/>`);
      if (it.kind === 'online' || it.kind === 'pending') {
        parts.push(`<line class="hub-edge-anim" x1="${cx}" y1="${cy}" x2="${nx}" y2="${ny}" stroke="${col}" stroke-width="1.4"/>`);
      }
      parts.push(`<polygon points="${hexPts(nx, ny, 58)}" fill="${cssVar('--panel', '#0a1114')}" stroke="${col}" stroke-width="1.8" stroke-opacity="0.85"/>`);
      const nm = String(it.name || it.id).slice(0, 16);
      parts.push(`<text x="${nx}" y="${ny - 6}" text-anchor="middle" fill="${cssVar('--text', '#8dffc0')}" font-family="var(--mono)" font-size="9.5" font-weight="600">${esc(nm)}</text>`);
      parts.push(`<text x="${nx}" y="${ny + 10}" text-anchor="middle" fill="${cssVar('--muted', '#3d8a66')}" font-family="var(--mono)" font-size="8.5">${esc(it.os || '')}</text>`);
      parts.push(`<text x="${nx}" y="${ny + 24}" text-anchor="middle" fill="${col}" font-family="var(--mono)" font-size="8.5">${it.kind.toUpperCase()}</text>`);
    });
    const hubCol = cssVar('--cy', '#5ef2ff');
    parts.push(`<polygon points="${hexPts(cx, cy, 64)}" fill="${hubCol}" fill-opacity="0.06" stroke="${hubCol}" stroke-opacity="0.28" stroke-width="1.5"/>`);
    parts.push(`<polygon points="${hexPts(cx, cy, 56)}" fill="${cssVar('--deep', '#040709')}" stroke="${hubCol}" stroke-width="2"/>`);
    parts.push(`<text x="${cx}" y="${cy - 6}" text-anchor="middle" fill="${cssVar('--text', '#8dffc0')}" font-family="var(--mono)" font-weight="600" font-size="11.5">HUB ROUTER</text>`);
    parts.push(`<text x="${cx}" y="${cy + 11}" text-anchor="middle" fill="${hubCol}" font-family="var(--mono)" font-size="10">:8765 /v1</text>`);
    svg.innerHTML = parts.join('');
  }
  function renderTrafficViz(events, d) {
    const svg = document.getElementById('hubTrafficSvg');
    const feed = document.getElementById('hubTrafficFeed');
    document.getElementById('feedCount').textContent = events.length;
    document.getElementById('trSync').textContent = new Date().toLocaleTimeString();
    if (!svg || !feed) return;
    const W = 860, H = 440, cx = W / 2, cy = H / 2;
    const byIp = new Map(), byTgt = new Map();
    events.forEach(e => {
      const colRank = e.action === 'block' ? 3 : (e.action === 'flag' ? 2 : 1);
      const im = byIp.get(e.ip) || { count: 0, rank: 1, action: 'allow' };
      im.count++; if (colRank >= im.rank) { im.rank = colRank; im.action = e.action; }
      byIp.set(e.ip, im);
      const tm = byTgt.get(e.target) || { count: 0, rank: 1, action: 'allow' };
      tm.count++; if (colRank >= tm.rank) { tm.rank = colRank; tm.action = e.action; }
      byTgt.set(e.target, tm);
    });
    const cFor = a => a === 'block' ? cssVar('--red', '#ff3d81') : (a === 'flag' ? cssVar('--amber', '#ffb000') : cssVar('--mint', '#8dffc0'));
    const ips = Array.from(byIp.entries()).slice(0, 8);
    const tgts = Array.from(byTgt.entries()).slice(0, 8);
    const parts = [
      '<defs><pattern id="trDots" width="28" height="28" patternUnits="userSpaceOnUse"><circle cx="2" cy="2" r="0.8" fill="rgba(255,255,255,0.06)"/></pattern></defs>',
      `<rect width="${W}" height="${H}" fill="url(#trDots)"/>`,
    ];
    ips.forEach(([ip, m], i) => {
      const y = ips.length === 1 ? cy : 60 + (i * (H - 120)) / (ips.length - 1);
      const col = cFor(m.action);
      parts.push(`<path d="M 176 ${y} C ${cx - 110} ${y}, ${cx - 100} ${cy}, ${cx - 56} ${cy}" fill="none" stroke="${col}" stroke-opacity="0.28" stroke-width="2"/>`);
      parts.push(`<path class="hub-edge-anim" d="M 176 ${y} C ${cx - 110} ${y}, ${cx - 100} ${cy}, ${cx - 56} ${cy}" fill="none" stroke="${col}" stroke-width="1.5"/>`);
      parts.push(`<rect x="28" y="${y - 18}" width="148" height="36" fill="${cssVar('--panel', '#0a1114')}" stroke="${col}" stroke-opacity="0.7"/>`);
      parts.push(`<text x="102" y="${y - 2}" text-anchor="middle" fill="${cssVar('--text', '#8dffc0')}" font-family="var(--mono)" font-size="11">${esc(ip)}</text>`);
      parts.push(`<text x="102" y="${y + 12}" text-anchor="middle" fill="${col}" font-family="var(--mono)" font-size="9.5">${m.count} req</text>`);
    });
    tgts.forEach(([tgt, m], i) => {
      const y = tgts.length === 1 ? cy : 60 + (i * (H - 120)) / (tgts.length - 1);
      const col = cFor(m.action);
      const lbl = tgt.length > 22 ? tgt.slice(0, 21) + '…' : tgt;
      parts.push(`<path d="M ${cx + 56} ${cy} C ${cx + 100} ${cy}, ${cx + 110} ${y}, 656 ${y}" fill="none" stroke="${col}" stroke-opacity="0.28" stroke-width="2"/>`);
      parts.push(`<path class="hub-edge-anim" d="M ${cx + 56} ${cy} C ${cx + 100} ${cy}, ${cx + 110} ${y}, 656 ${y}" fill="none" stroke="${col}" stroke-width="1.5"/>`);
      parts.push(`<rect x="656" y="${y - 18}" width="176" height="36" fill="${cssVar('--panel', '#0a1114')}" stroke="${col}" stroke-opacity="0.7"/>`);
      parts.push(`<text x="744" y="${y - 2}" text-anchor="middle" fill="${cssVar('--text', '#8dffc0')}" font-family="var(--mono)" font-size="10.5">${esc(lbl)}</text>`);
      parts.push(`<text x="744" y="${y + 12}" text-anchor="middle" fill="${col}" font-family="var(--mono)" font-size="9.5">${m.count} hits</text>`);
    });
    const hubCy = cssVar('--cy', '#5ef2ff');
    parts.push(`<circle cx="${cx}" cy="${cy}" r="54" fill="${cssVar('--deep', '#040709')}" stroke="${hubCy}" stroke-width="2"/>`);
    parts.push(`<text x="${cx}" y="${cy - 5}" text-anchor="middle" fill="${cssVar('--text', '#8dffc0')}" font-family="var(--mono)" font-weight="600" font-size="12">SlickHub</text>`);
    parts.push(`<text x="${cx}" y="${cy + 12}" text-anchor="middle" fill="${hubCy}" font-family="var(--mono)" font-size="10">:8765 /v1</text>`);
    if (!events.length) parts.push(`<text x="${cx}" y="${cy + 96}" text-anchor="middle" fill="${cssVar('--muted', '#3d8a66')}" font-family="var(--mono)" font-size="12">${esc(d.traffic_empty)}</text>`);
    svg.innerHTML = parts.join('');
    feed.innerHTML = events.length ? events.slice(0, 40).map(e => {
      const ts = e.ts ? new Date(e.ts * 1000).toLocaleTimeString() : '--';
      const cls = e.action === 'block' ? 'err' : (e.action === 'flag' ? 'warn' : 'ok');
      return `<div class="feed-item"><div class="row" style="justify-content:space-between"><span class="mono">${esc(e.ip)}</span><span class="badge ${cls}">${esc(e.action.toUpperCase())}</span></div><div class="mono muted" style="font-size:10.5px;margin-top:2px">${esc(ts)} · ${esc(e.target)}</div></div>`;
    }).join('') : `<div class="muted" style="font-size:12px">${esc(d.traffic_empty)}</div>`;
  }
  async function mcpTestInfo() {
    const out = document.getElementById('mcpOut');
    const b = document.getElementById('mcpBadge');
    try {
      const r = await fetch('/mcp', { headers: hdrs() });
      const txt = await r.text();
      b.className = 'badge ' + (r.ok ? 'ok' : 'err');
      b.textContent = r.ok ? 'OK · ' + r.status : 'ERR · ' + r.status;
      out.style.color = r.ok ? 'var(--text)' : 'var(--red)';
      out.textContent = txt;
    } catch (e) { out.style.color = 'var(--red)'; out.textContent = e.message; }
  }
  async function mcpListModels() {
    const out = document.getElementById('mcpOut');
    const b = document.getElementById('mcpBadge');
    try {
      const r = await fetch('/mcp', {
        method: 'POST',
        headers: { ...hdrs(), 'Content-Type': 'application/json' },
        body: JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'tools/call', params: { name: 'swarm_list_models', arguments: { include_offline: true } } }),
      });
      const txt = await r.text();
      b.className = 'badge ' + (r.ok ? 'ok' : 'err');
      b.textContent = r.ok ? 'OK · ' + r.status : 'ERR · ' + r.status;
      out.style.color = r.ok ? 'var(--text)' : 'var(--red)';
      try {
        const j = JSON.parse(txt);
        out.textContent = j.result?.content?.[0]?.text || JSON.stringify(j, null, 2);
      } catch { out.textContent = txt; }
    } catch (e) { out.style.color = 'var(--red)'; out.textContent = e.message; }
  }
  function mcpCopyCfg() {
    navigator.clipboard?.writeText(document.getElementById('mcpCfgPre').textContent || '');
    const btn = document.getElementById('btnMcpCopy');
    btn.textContent = t().mcp_copied;
    setTimeout(() => { btn.textContent = t().mcp_copy; }, 1400);
  }
  function closeQrModal() {
    const m = document.getElementById('qrModal');
    if (m) m.style.display = 'none';
  }
  async function openQrModal() {
    const m = document.getElementById('qrModal');
    const box = document.getElementById('qrBox');
    if (!m || !box) return;
    m.style.display = 'flex';
    box.innerHTML = '<span class="muted mono">Generating QR...</span>';
    try {
      const r = await fetch(`/api/qr?origin=${encodeURIComponent(location.origin)}`, { headers: hdrs() });
      if (!r.ok) {
        const j = await r.json().catch(() => ({}));
        box.innerHTML = `<span class="mono" style="color:var(--red);font-size:11px">ERR ${r.status}: ${esc(j.detail || 'Set a valid HUB_API_KEY first')}</span>`;
        return;
      }
      box.innerHTML = await r.text();
    } catch (e) {
      box.innerHTML = `<span class="mono" style="color:var(--red);font-size:11px">${esc(e.message)}</span>`;
    }
  }
  function openSwarmTestModal() {
    const m = document.getElementById('swarmTestModal');
    if (m) m.style.display = 'flex';
  }
  function closeSwarmTestModal() {
    const m = document.getElementById('swarmTestModal');
    if (m) m.style.display = 'none';
  }
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape') { closeSwarmTestModal(); closeQrModal(); } });
  async function runSwarmQuickTest(outId, modelId, promptId) {
    const out = document.getElementById(outId || 'qtOut');
    const model = (document.getElementById(modelId || 'qtModel')?.value || '').trim();
    const prompt = (document.getElementById(promptId || 'qtPrompt')?.value || 'Reply with: SWARM OK').trim();
    if (!model) { out.style.color = 'var(--amber)'; out.textContent = 'No online model selected.'; return; }
    out.style.color = 'var(--cy)';
    out.textContent = `Testing ${model}...`;
    const t0 = performance.now();
    try {
      const r = await fetch('/v1/chat/completions', {
        method: 'POST',
        headers: { ...hdrs(), 'Content-Type': 'application/json' },
        body: JSON.stringify({ model, messages: [{ role: 'user', content: prompt }], max_tokens: 256, stream: false }),
      });
      const ms = Math.round(performance.now() - t0);
      const j = await r.json().catch(() => ({}));
      if (!r.ok) { out.style.color = 'var(--red)'; out.textContent = `ERR ${r.status} (${ms}ms): ${j.detail || JSON.stringify(j)}`; return; }
      const msg = j.choices?.[0]?.message || {};
      const txt = (msg.content || '').trim() || (msg.reasoning_content ? `[thinking] ${msg.reasoning_content.trim()}` : '(empty reply)');
      const tok = j.usage?.total_tokens ? ` · ${j.usage.total_tokens} tok` : '';
      out.style.color = 'var(--mint)';
      out.textContent = `[OK · ${ms}ms${tok}] ${txt}`;
    } catch (e) { out.style.color = 'var(--red)'; out.textContent = e.message; }
  }
  async function runSwarmMeshTest(outId) {
    const out = document.getElementById(outId || 'qtOut');
    const sel = document.getElementById('qtModel');
    const models = sel ? Array.from(sel.options).map(o => o.value).filter(Boolean) : [];
    if (!models.length) { out.style.color = 'var(--amber)'; out.textContent = 'No online models to mesh-test.'; return; }
    // Pick one model per unique node prefix so every online node participates
    const byNode = new Map();
    models.forEach(m => { const k = m.includes('/') ? m.split('/')[0] : m; if (!byNode.has(k)) byNode.set(k, m); });
    const targets = Array.from(byNode.entries());
    out.style.color = 'var(--cy)';
    const lines = [`[MESH] Running dialog across ${targets.length} node(s)...`];
    out.textContent = lines.join('\\n');
    let relay = 'SWARM-PING';
    let okCount = 0;
    for (let i = 0; i < targets.length; i++) {
      const [nodeName, model] = targets[i];
      const prompt = i === 0
        ? `Reply briefly with "${nodeName} READY" and a short greeting.`
        : `Previous node said: "${relay.slice(0, 180)}". Reply briefly confirming "${nodeName} RECEIVED".`;
      const t0 = performance.now();
      const idxLabel = `[${i + 1}/${targets.length}] ${nodeName}`;
      lines.push(`${idxLabel} waiting via WS tunnel...`);
      out.textContent = lines.join('\\n');
      const ac = new AbortController();
      const timer = setTimeout(() => ac.abort(), 45000);
      try {
        const r = await fetch('/v1/chat/completions', {
          method: 'POST',
          headers: { ...hdrs(), 'Content-Type': 'application/json' },
          body: JSON.stringify({ model, messages: [{ role: 'user', content: prompt }], max_tokens: 256, stream: false }),
          signal: ac.signal,
        });
        const ms = Math.round(performance.now() - t0);
        const j = await r.json().catch(() => ({}));
        if (!r.ok) {
          lines[lines.length - 1] = `${idxLabel} ERR ${r.status} (${ms}ms)`;
        } else {
          const msg = j.choices?.[0]?.message || {};
          const txt = ((msg.content || '').trim() || (msg.reasoning_content || '').trim() || '(empty)').replace(/\\s+/g, ' ').slice(0, 140);
          const tok = j.usage?.total_tokens ? ` · ${j.usage.total_tokens} tok` : '';
          relay = txt;
          okCount++;
          lines[lines.length - 1] = `${idxLabel} OK (${ms}ms${tok}) -> ${txt}`;
        }
      } catch (e) {
        const ms = Math.round(performance.now() - t0);
        lines[lines.length - 1] = e.name === 'AbortError'
          ? `${idxLabel} TIMEOUT (${ms}ms)`
          : `${idxLabel} FAIL: ${e.message}`;
      } finally {
        clearTimeout(timer);
      }
      out.textContent = lines.join('\\n');
    }
    out.style.color = okCount === targets.length ? 'var(--mint)' : (okCount > 0 ? 'var(--amber)' : 'var(--red)');
    lines.push(`[MESH DONE] ${okCount}/${targets.length} nodes responded.`);
    out.textContent = lines.join('\\n');
  }
  async function diagCheck(path, label) {
    const out = document.getElementById('diagOut');
    const b = document.getElementById('diagBadge');
    const t0 = performance.now();
    try {
      const r = await fetch(path, { headers: hdrs() });
      const ms = Math.round(performance.now() - t0);
      const txt = await r.text();
      b.textContent = r.ok ? `OK · ${ms}ms` : `ERR ${r.status}`;
      out.style.color = r.ok ? 'var(--mint)' : 'var(--red)';
      out.textContent = `${label} -> HTTP ${r.status} (${ms}ms)\n${txt.slice(0, 600)}`;
    } catch (e) { b.textContent = 'ERR'; out.style.color = 'var(--red)'; out.textContent = e.message; }
  }
  function renderWyGauges(linkPct, vramPct, intPct, onlineNodes, tot, totalVram, usedVram) {
    const svg = document.getElementById('wyGaugesSvg');
    const leg = document.getElementById('wyVramLegend');
    if (!svg) return;
    const on = onlineNodes.length;
    const fg = cssVar('--mint', '#8dffc0'), cy = cssVar('--cy', '#5ef2ff'), amb = cssVar('--amber', '#ffb000'), red = cssVar('--red', '#ff3d81'), line = cssVar('--border', '#1c4634'), txt = cssVar('--text', '#8dffc0'), mut = cssVar('--muted', '#3d8a66');
    const pal = ['#5ef2ff', '#8dffc0', '#ffb000', '#ff3d81', '#a78bfa', '#38bdf8', '#fb923c'];
    const gauge = (cx, pct, col, title, sub) => {
      const r = 50, C = 2 * Math.PI * r, off = C * (1 - Math.max(0, Math.min(100, pct)) / 100);
      return `<circle cx="${cx}" cy="84" r="${r}" fill="none" stroke="${line}" stroke-width="10"/>` +
             `<circle cx="${cx}" cy="84" r="${r}" fill="none" stroke="${col}" stroke-width="10" stroke-dasharray="${C.toFixed(1)}" stroke-dashoffset="${off.toFixed(1)}" transform="rotate(-90 ${cx} 84)"/>` +
             `<circle cx="${cx}" cy="84" r="37" fill="none" stroke="${line}" stroke-dasharray="3 4" stroke-width="1"/>` +
             `<text x="${cx}" y="82" text-anchor="middle" fill="${txt}" font-family="var(--mono)" font-size="18" font-weight="600">${Math.round(pct)}%</text>` +
             `<text x="${cx}" y="99" text-anchor="middle" fill="${col}" font-family="var(--mono)" font-size="9">${esc(sub)}</text>` +
             `<text x="${cx}" y="160" text-anchor="middle" fill="${mut}" font-family="var(--mono)" font-size="10" letter-spacing="1.2">${esc(title)}</text>`;
    };
    // Concentric VRAM gauge: inner solid = total % used; outer multi-color = per-node VRAM contribution (hover tooltips)
    const vx = 300, vy = 84, rIn = 40, CIn = 2 * Math.PI * rIn, offIn = CIn * (1 - Math.max(0, Math.min(100, vramPct)) / 100);
    const vCol = vramPct > 90 ? red : (vramPct > 70 ? amb : cy);
    let vSvg = `<circle cx="${vx}" cy="${vy}" r="${rIn}" fill="none" stroke="${line}" stroke-width="10"/>` +
               `<circle cx="${vx}" cy="${vy}" r="${rIn}" fill="none" stroke="${vCol}" stroke-width="10" stroke-dasharray="${CIn.toFixed(1)}" stroke-dashoffset="${offIn.toFixed(1)}" transform="rotate(-90 ${vx} ${vy})"><title>Total VRAM: ${usedVram.toFixed(1)} / ${totalVram.toFixed(1)} GB (${Math.round(vramPct)}%)</title></circle>`;
    const rOut = 54, COut = 2 * Math.PI * rOut;
    vSvg += `<circle cx="${vx}" cy="${vy}" r="${rOut}" fill="none" stroke="${line}" stroke-width="6" opacity="0.5"/>`;
    let offset = 0;
    const legItems = [];
    onlineNodes.forEach((n, idx) => {
      const nt = Number(n.gpu?.total_gb ?? n.gpu?.vram_gb ?? 0);
      const nu = Number(n.gpu?.used_gb ?? n.gpu?.vram_used_gb ?? 0);
      if (nt <= 0 || totalVram <= 0) return;
      const frac = nu / totalVram;
      const len = Math.max(0, frac * COut);
      const col = pal[idx % pal.length];
      if (len > 0.5) {
        const segLen = Math.max(1, len - (onlineNodes.length > 1 ? 2.5 : 0));
        const pctLocal = Math.round((nu / nt) * 100);
        const hoverIn = `onmouseenter="document.getElementById('wyVramMain').textContent='${pctLocal}%';document.getElementById('wyVramSub').textContent='${esc(n.name).slice(0, 12)}';this.setAttribute('stroke-width','9')"`;
        const hoverOut = `onmouseleave="document.getElementById('wyVramMain').textContent='${Math.round(vramPct)}%';document.getElementById('wyVramSub').textContent='${usedVram.toFixed(1)}/${totalVram.toFixed(0)}G';this.setAttribute('stroke-width','6')"`;
        vSvg += `<circle cx="${vx}" cy="${vy}" r="${rOut}" fill="none" stroke="${col}" stroke-width="6" stroke-dasharray="${segLen.toFixed(1)} ${COut.toFixed(1)}" stroke-dashoffset="${(-offset).toFixed(1)}" transform="rotate(-90 ${vx} ${vy})" style="cursor:pointer;transition:stroke-width .15s" ${hoverIn} ${hoverOut}><title>${esc(n.name)}: ${nu.toFixed(1)} / ${nt.toFixed(1)} GB (${pctLocal}% local)</title></circle>`;
        offset += len;
      }
      legItems.push(`<span style="color:${col};display:inline-flex;align-items:center;gap:4px" title="${esc(n.name)}: ${nu.toFixed(1)} / ${nt.toFixed(1)} GB"><i style="display:inline-block;width:8px;height:8px;background:${col}"></i>[${idx + 1}] ${esc(n.name)} <b>${nu.toFixed(1)}/${nt.toFixed(0)}G</b></span>`);
    });
    vSvg += `<text id="wyVramMain" x="${vx}" y="82" text-anchor="middle" fill="${txt}" font-family="var(--mono)" font-size="16" font-weight="600">${totalVram > 0 ? Math.round(vramPct) + '%' : '--'}</text>` +
            `<text id="wyVramSub" x="${vx}" y="99" text-anchor="middle" fill="${vCol}" font-family="var(--mono)" font-size="8.5">${totalVram > 0 ? `${usedVram.toFixed(1)}/${totalVram.toFixed(0)}G` : 'NO GPU'}</text>` +
            `<text x="${vx}" y="160" text-anchor="middle" fill="${mut}" font-family="var(--mono)" font-size="10" letter-spacing="1.2">VRAM POOL</text>`;
    if (leg) leg.innerHTML = legItems.join('');
    const iCol = intPct < 80 ? amb : fg;
    svg.innerHTML =
      gauge(100, linkPct, on ? fg : red, 'SWARM LINK', `${on}/${tot} ON`) +
      vSvg +
      gauge(500, intPct, iCol, 'INTEGRITY', 'ALLOW %');
  }
  function renderWyHist(events) {
    const svg = document.getElementById('wyHistSvg');
    if (!svg) return;
    const fg = cssVar('--mint', '#8dffc0'), amb = cssVar('--amber', '#ffb000'), red = cssVar('--red', '#ff3d81'), line = cssVar('--border', '#1c4634'), mut = cssVar('--muted', '#3d8a66');
    const bins = Array.from({ length: 24 }, () => ({ a: 0, f: 0, b: 0 }));
    const now = Date.now() / 1000;
    events.forEach(e => {
      const ageMin = Math.floor((now - Number(e.ts || now)) / 60);
      if (ageMin >= 0 && ageMin < 24) {
        const idx = 23 - ageMin;
        if (e.action === 'block') bins[idx].b++;
        else if (e.action === 'flag') bins[idx].f++;
        else bins[idx].a++;
      }
    });
    const maxV = Math.max(1, ...bins.map(x => x.a + x.f + x.b));
    let out = '';
    for (let y = 25; y <= 145; y += 30) {
      out += `<line x1="20" y1="${y}" x2="580" y2="${y}" stroke="${line}" stroke-dasharray="2 4" stroke-width="1"/>`;
    }
    const bw = 18, gap = 5.2;
    bins.forEach((b, i) => {
      const x = 22 + i * (bw + gap);
      const ha = (b.a / maxV) * 116, hf = (b.f / maxV) * 116, hb = (b.b / maxV) * 116;
      let y = 145;
      if (ha > 0) { y -= ha; out += `<rect x="${x}" y="${y.toFixed(1)}" width="${bw}" height="${ha.toFixed(1)}" fill="${fg}" opacity="0.88"/>`; }
      if (hf > 0) { y -= hf; out += `<rect x="${x}" y="${y.toFixed(1)}" width="${bw}" height="${hf.toFixed(1)}" fill="${amb}"/>`; }
      if (hb > 0) { y -= hb; out += `<rect x="${x}" y="${y.toFixed(1)}" width="${bw}" height="${hb.toFixed(1)}" fill="${red}"/>`; }
    });
    out += `<text x="22" y="164" fill="${mut}" font-family="var(--mono)" font-size="9">-24m</text>` +
           `<text x="580" y="164" text-anchor="end" fill="${mut}" font-family="var(--mono)" font-size="9">NOW</text>`;
    svg.innerHTML = out;
  }
  function renderWyMiniSwarm(nodes, pending) {
    const svg = document.getElementById('wyMiniSwarmSvg');
    if (!svg) return;
    const fg = cssVar('--mint', '#8dffc0'), cy = cssVar('--cy', '#5ef2ff'), amb = cssVar('--amber', '#ffb000'), line = cssVar('--border', '#1c4634'), txt = cssVar('--text', '#8dffc0'), mut = cssVar('--muted', '#3d8a66');
    const W = 600, H = 175, cx = W / 2, cy0 = H / 2;
    const items = [
      ...nodes.map(n => ({ name: n.name || n.id, kind: n.online ? 'online' : 'offline' })),
      ...pending.map(p => ({ name: p.name || p.id, kind: 'pending' })),
    ];
    const parts = [
      `<circle cx="${cx}" cy="${cy0}" r="74" fill="none" stroke="${line}" stroke-dasharray="3 5" stroke-width="1"/>`,
      `<circle cx="${cx}" cy="${cy0}" r="46" fill="none" stroke="${line}" stroke-width="1"/>`,
      `<line x1="20" y1="${cy0}" x2="${W - 20}" y2="${cy0}" stroke="${line}" stroke-opacity="0.5" stroke-width="1"/>`,
      `<line x1="${cx}" y1="12" x2="${cx}" y2="${H - 12}" stroke="${line}" stroke-opacity="0.5" stroke-width="1"/>`,
    ];
    items.forEach((it, idx) => {
      const ang = (Math.PI * 2 * idx) / Math.max(1, items.length) - Math.PI / 4;
      const rx = 185, ry = 56;
      const nx = cx + rx * Math.cos(ang), ny = cy0 + ry * Math.sin(ang);
      const col = it.kind === 'online' ? fg : (it.kind === 'pending' ? amb : mut);
      parts.push(`<line x1="${cx}" y1="${cy0}" x2="${nx}" y2="${ny}" stroke="${col}" stroke-opacity="0.35" stroke-width="1.3"/>`);
      if (it.kind !== 'offline') parts.push(`<line class="hub-edge-anim" x1="${cx}" y1="${cy0}" x2="${nx}" y2="${ny}" stroke="${col}" stroke-width="1.3"/>`);
      parts.push(`<polygon points="${hexPts(nx, ny, 16)}" fill="${cssVar('--panel', '#0a1114')}" stroke="${col}" stroke-width="1.5"/>`);
      parts.push(`<text x="${nx}" y="${ny + 28}" text-anchor="middle" fill="${txt}" font-family="var(--mono)" font-size="9">${esc(String(it.name).slice(0, 14))}</text>`);
    });
    parts.push(`<polygon points="${hexPts(cx, cy0, 22)}" fill="${cssVar('--deep', '#040709')}" stroke="${cy}" stroke-width="2"/>`);
    parts.push(`<text x="${cx}" y="${cy0 + 3}" text-anchor="middle" fill="${cy}" font-family="var(--mono)" font-size="8.5" font-weight="600">HUB</text>`);
    if (!items.length) parts.push(`<text x="${cx}" y="${H - 12}" text-anchor="middle" fill="${mut}" font-family="var(--mono)" font-size="9">NO CONTACTS</text>`);
    svg.innerHTML = parts.join('');
  }
  function renderWyMiniNet(events) {
    const svg = document.getElementById('wyMiniNetSvg');
    const meta = document.getElementById('wyNetMeta');
    if (!svg) return;
    const fg = cssVar('--mint', '#8dffc0'), cy = cssVar('--cy', '#5ef2ff'), amb = cssVar('--amber', '#ffb000'), red = cssVar('--red', '#ff3d81'), line = cssVar('--border', '#1c4634'), txt = cssVar('--text', '#8dffc0'), mut = cssVar('--muted', '#3d8a66');
    const cFor = a => a === 'block' ? red : (a === 'flag' ? amb : fg);
    const byIp = new Map(), byTgt = new Map();
    events.slice(0, 60).forEach(e => {
      const rank = e.action === 'block' ? 3 : (e.action === 'flag' ? 2 : 1);
      const im = byIp.get(e.ip) || { c: 0, r: 1, a: 'allow' };
      im.c++; if (rank >= im.r) { im.r = rank; im.a = e.action; } byIp.set(e.ip, im);
      const tm = byTgt.get(e.target) || { c: 0, r: 1, a: 'allow' };
      tm.c++; if (rank >= tm.r) { tm.r = rank; tm.a = e.action; } byTgt.set(e.target, tm);
    });
    const ips = Array.from(byIp.entries()).slice(0, 4);
    const tgts = Array.from(byTgt.entries()).slice(0, 4);
    if (meta) meta.textContent = `${ips.length} SRC · ${tgts.length} DST`;
    const W = 600, H = 175, cx = W / 2, cy0 = H / 2;
    const parts = [
      `<line x1="${cx}" y1="10" x2="${cx}" y2="${H - 10}" stroke="${line}" stroke-dasharray="2 4" stroke-width="1"/>`,
    ];
    ips.forEach(([ip, m], i) => {
      const y = ips.length === 1 ? cy0 : 28 + (i * (H - 56)) / (ips.length - 1);
      const col = cFor(m.a);
      parts.push(`<path d="M 134 ${y} C ${cx - 80} ${y}, ${cx - 70} ${cy0}, ${cx - 26} ${cy0}" fill="none" stroke="${col}" stroke-opacity="0.3" stroke-width="1.5"/>`);
      parts.push(`<path class="hub-edge-anim" d="M 134 ${y} C ${cx - 80} ${y}, ${cx - 70} ${cy0}, ${cx - 26} ${cy0}" fill="none" stroke="${col}" stroke-width="1.3"/>`);
      parts.push(`<rect x="16" y="${y - 11}" width="118" height="22" fill="${cssVar('--panel', '#0a1114')}" stroke="${col}" stroke-width="1"/>`);
      parts.push(`<text x="75" y="${y + 3}" text-anchor="middle" fill="${txt}" font-family="var(--mono)" font-size="9">${esc(ip)}</text>`);
    });
    tgts.forEach(([tgt, m], i) => {
      const y = tgts.length === 1 ? cy0 : 28 + (i * (H - 56)) / (tgts.length - 1);
      const col = cFor(m.a);
      const lbl = tgt.length > 18 ? tgt.slice(0, 17) + '…' : tgt;
      parts.push(`<path d="M ${cx + 26} ${cy0} C ${cx + 70} ${cy0}, ${cx + 80} ${y}, 452 ${y}" fill="none" stroke="${col}" stroke-opacity="0.3" stroke-width="1.5"/>`);
      parts.push(`<path class="hub-edge-anim" d="M ${cx + 26} ${cy0} C ${cx + 70} ${cy0}, ${cx + 80} ${y}, 452 ${y}" fill="none" stroke="${col}" stroke-width="1.3"/>`);
      parts.push(`<rect x="452" y="${y - 11}" width="132" height="22" fill="${cssVar('--panel', '#0a1114')}" stroke="${col}" stroke-width="1"/>`);
      parts.push(`<text x="518" y="${y + 3}" text-anchor="middle" fill="${txt}" font-family="var(--mono)" font-size="8.5">${esc(lbl)}</text>`);
    });
    parts.push(`<circle cx="${cx}" cy="${cy0}" r="24" fill="${cssVar('--deep', '#040709')}" stroke="${cy}" stroke-width="2"/>`);
    parts.push(`<text x="${cx}" y="${cy0 + 3}" text-anchor="middle" fill="${cy}" font-family="var(--mono)" font-size="8" font-weight="600">:8765</text>`);
    if (!events.length) parts.push(`<text x="${cx}" y="${H - 12}" text-anchor="middle" fill="${mut}" font-family="var(--mono)" font-size="9">AWAITING TELEMETRY</text>`);
    svg.innerHTML = parts.join('');
  }
  function cssVar(name, fallback) {
    return getComputedStyle(document.documentElement).getPropertyValue(name).trim() || fallback;
  }
  function setTheme(name) {
    const tname = name || 'phosphor';
    document.documentElement.setAttribute('data-theme', tname);
    localStorage.setItem('slickhub_hub_theme', tname);
    const sel = document.getElementById('themeSel');
    if (sel) sel.value = tname;
    refresh();
  }
  function toggleCrt() {
    const on = document.body.classList.toggle('crt');
    localStorage.setItem('slickhub_hub_crt', on ? '1' : '0');
    const b = document.getElementById('btnCrt');
    if (b) b.classList.toggle('on-toggle', on);
  }
  function updateClock() {
    const el = document.getElementById('hdrClock');
    if (el) el.textContent = new Date().toLocaleTimeString([], { hour12: false });
  }
  setTheme(localStorage.getItem('slickhub_hub_theme') || 'phosphor');
  if (localStorage.getItem('slickhub_hub_crt') === '0') {
    document.body.classList.remove('crt');
    const b = document.getElementById('btnCrt');
    if (b) b.classList.remove('on-toggle');
  }
  updateClock();
  setInterval(updateClock, 1000);
  if ('serviceWorker' in navigator) {
    navigator.serviceWorker.register('/sw.js').catch(() => {});
  }
  refresh();
  setInterval(refresh, 2000);
</script>
</body>
</html>
"""


@app.get("/auth/challenge")
async def auth_challenge(req: Request) -> JSONResponse:
    now = time.time()
    _prune_auth_state(now)
    ip = req.client.host if req.client else "unknown"
    hits = [stamp for stamp in _AUTH_CHALLENGE_HITS.get(ip, []) if now - stamp < _AUTH_WINDOW_S]
    if len(hits) >= 30:
        raise HTTPException(429, "Too many CAPTCHA requests")
    _AUTH_CHALLENGE_HITS[ip] = (hits + [now])[-30:]
    _prune_auth_state(now)
    while len(_CAPTCHAS) >= _AUTH_MAX_TRACKED:
        _CAPTCHAS.pop(next(iter(_CAPTCHAS)))
    key = secrets.token_urlsafe(24)
    answer = _new_captcha_answer()
    _CAPTCHAS[key] = (answer, now + 180)
    return JSONResponse({"challenge": key, "image": _captcha_image(answer)}, headers={'Cache-Control': 'no-store'})


@app.get("/auth/status")
async def auth_status(req: Request) -> JSONResponse:
    return JSONResponse({"configured": bool(_AUTH_STATE), "authenticated": _session_ok(req), "bootstrap_required": bool(HUB_API_KEY)},
                        headers={'Cache-Control': 'no-store'})


@app.post('/auth/setup-link')
async def create_setup_link(req: Request) -> JSONResponse:
    """An authenticated operator can authorize first setup without sharing the master key."""
    _check_api_key(req)
    if _AUTH_STATE or AUTH_PATH.exists():
        raise HTTPException(status_code=409, detail='Hub is already configured')
    now = time.time()
    for token, expiry in list(_SETUP_TOKENS.items()):
        if expiry <= now:
            _SETUP_TOKENS.pop(token, None)
    while len(_SETUP_TOKENS) >= 8:
        _SETUP_TOKENS.pop(next(iter(_SETUP_TOKENS)))
    token = secrets.token_urlsafe(32)
    _SETUP_TOKENS[token] = now + _SETUP_TTL_S
    return JSONResponse({'setup_token': token, 'expires_in': _SETUP_TTL_S},
                        headers={'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'})


@app.post("/auth/setup")
async def auth_setup(req: Request) -> JSONResponse:
    body = await _read_auth_body(req)
    ip = req.client.host if req.client else "unknown"
    if _auth_limited(ip):
        raise HTTPException(429, "Too many attempts")
    with _AUTH_LOCK:
        if _AUTH_STATE or AUTH_PATH.exists():
            raise HTTPException(409, "Hub is already configured")
        setup_token = body.get('setup_token')
        token_ok = (isinstance(setup_token, str) and len(setup_token) <= 128
                    and _SETUP_TOKENS.get(setup_token, 0) > time.time())
        if not token_ok:
            if HUB_API_KEY:
                bootstrap_key = body.get("bootstrap_key")
                if not isinstance(bootstrap_key, str) or not _secure_equal(bootstrap_key, HUB_API_KEY):
                    _auth_fail(ip)
                    raise HTTPException(401, 'Invalid or expired setup link' if setup_token else 'Invalid bootstrap key')
            else:
                try:
                    if not req.client or not ipaddress.ip_address(req.client.host).is_loopback or req.headers.get("x-forwarded-for"):
                        raise HTTPException(403, "Initial setup is restricted to loopback")
                except ValueError:
                    raise HTTPException(403, "Initial setup is restricted to loopback")
        if not _verify_captcha(body):
            _auth_fail(ip)
            raise HTTPException(400, "Invalid CAPTCHA")
        user, password = body.get("user"), body.get("password")
        if not isinstance(user, str) or not isinstance(password, str):
            raise HTTPException(400, "Username and password must be strings")
        user = user.strip()
        if not user or len(user) > 80 or not 12 <= len(password) <= 1024 or (HUB_API_KEY and _secure_equal(password, HUB_API_KEY)):
            raise HTTPException(400, "Choose a distinct password of at least 12 characters")
        salt = secrets.token_bytes(16)
        state = {"user": user, "salt": salt.hex(), "hash": _password_hash(password, salt).hex()}
        AUTH_PATH.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(AUTH_PATH, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            raise HTTPException(409, "Hub is already configured")
        with os.fdopen(fd, "w", encoding="utf-8") as account_file:
            account_file.write(json.dumps(state))
            account_file.flush()
            os.fsync(account_file.fileno())
        _AUTH_STATE.update(state)
        _SETUP_TOKENS.clear()
    _AUTH_FAILURES.pop(ip, None)
    return _issue_session(user, secure=req.url.scheme == "https")


@app.post("/auth/login")
async def auth_login(req: Request) -> JSONResponse:
    body = await _read_auth_body(req)
    ip = req.client.host if req.client else "unknown"
    if _auth_limited(ip):
        raise HTTPException(429, "Too many attempts")
    if not _verify_captcha(body):
        _auth_fail(ip)
        raise HTTPException(400, "Invalid CAPTCHA")
    user, password = body.get("user"), body.get("password")
    if not isinstance(user, str) or not isinstance(password, str) or not 1 <= len(password) <= 1024 or len(user) > 80:
        _auth_fail(ip)
        raise HTTPException(400, "Invalid username or password")
    salt = bytes.fromhex(_AUTH_STATE.get("salt", "00" * 16))
    candidate = _password_hash(password, salt).hex()
    if not _AUTH_STATE or user != _AUTH_STATE.get("user") or not secrets.compare_digest(candidate, _AUTH_STATE.get("hash", "")):
        _auth_fail(ip)
        raise HTTPException(401, "Invalid credentials")
    _AUTH_FAILURES.pop(ip, None)
    return _issue_session(str(_AUTH_STATE["user"]), secure=req.url.scheme == "https")


@app.post("/auth/logout")
async def auth_logout(req: Request) -> JSONResponse:
    origin = req.headers.get("origin")
    if not origin or origin.rstrip("/") != str(req.base_url).rstrip("/"): raise HTTPException(403, "Cross-site request denied")
    _SESSIONS.pop(req.cookies.get("slickhub_session", ""), None)
    response = JSONResponse({"ok": True}); response.delete_cookie("slickhub_session", path="/"); return response


@app.get("/", response_class=HTMLResponse)
async def dashboard() -> HTMLResponse:
    gate = r'''<style>
#gate{position:fixed;inset:0;z-index:200;background:var(--bg);color:var(--text);display:grid;place-items:center;font:14px ui-monospace,monospace;overflow:auto;padding:16px}
.gatebox{width:min(460px,100%);padding:24px;border:1px solid var(--border);background:var(--panel);box-shadow:0 0 42px #164c35}
.gatebox pre{font-size:10px;overflow:hidden;color:var(--cy);background:linear-gradient(90deg,#0d241b,#102035,#220d26);padding:10px}
.gatebox input{display:block;width:100%;margin:5px 0 12px;padding:10px}.gatebox label{font-size:12px}.gatebox button{padding:10px}
.gateerr{color:var(--red);min-height:24px;white-space:pre-wrap;margin:10px 0}.gatehelp{font-size:12px;color:var(--muted);overflow-wrap:anywhere;line-height:1.5}
</style>
<section id="gate"><form class="gatebox" id="gateform">
<pre>╔══════════════════════════════════╗
║  SLICKHUB // CENTRAL MAINFRAME  ║
║  AUTHENTICATED CONTROL CHANNEL  ║
╚══════════════════════════════════╝</pre>
<h2 id="gt">Hub access</h2><p id="gd"></p>
<label id="gul" for="gu">USER</label><input id="gu" name="username" autocomplete="username" required maxlength="80">
<label id="gpl" for="gp">PASSWORD</label><input id="gp" name="password" type="password" autocomplete="current-password" required maxlength="1024">
<label id="gkl" for="gk" style="display:none">HUB_API_KEY</label><input id="gk" type="password" autocomplete="off" style="display:none">
<button type="button" id="gUseKey" style="display:none"></button><p class="gatehelp" id="ghelp"></p>
<div style="display:flex;align-items:center;gap:8px"><img id="gsigil" width="168" height="48" alt="Visual challenge"><button type="button" id="gr">↻</button></div>
<input id="gc" autocomplete="off" required maxlength="16"><div class="gateerr" id="ge" role="alert" aria-live="polite"></div>
<button id="gb" type="submit" disabled>Continue / Continuar</button><button type="button" id="gl">EN / ES</button>
</form></section>
<script>
(() => {
  const $ = id => document.getElementById(id);
  let es = lang === 'es', setup = false, bootstrapRequired = false, ch = '', ready = false, submitting = false;
  let setupToken = new URLSearchParams(location.hash.slice(1)).get('setup') || '';
  function localizeGate() {
    const needsKey = setup && bootstrapRequired && !setupToken;
    $('gt').textContent = setup ? (es ? 'Crear administrador' : 'Create administrator') : (es ? 'Acceso al Hub' : 'Hub access');
    $('gd').textContent = !setup ? (es ? 'Inicia sesión para continuar.' : 'Sign in to continue.')
      : setupToken ? (es ? 'Este enlace autoriza el primer registro. Elige tu usuario y una contraseña nueva de al menos 12 caracteres.' : 'This link authorizes initial setup. Choose your username and a new password of at least 12 characters.')
      : (es ? 'Elige tu usuario y una contraseña nueva de al menos 12 caracteres. La clave de instalación es distinta de esa contraseña.' : 'Choose your username and a new password of at least 12 characters. The installation key is separate from that password.');
    $('gul').textContent = es ? 'USUARIO' : 'USER';
    $('gpl').textContent = es ? 'CONTRASEÑA' : 'PASSWORD';
    $('gu').placeholder = es ? 'Tu usuario' : 'Your username';
    $('gp').placeholder = es ? 'Tu contraseña' : 'Your password';
    $('gp').autocomplete = setup ? 'new-password' : 'current-password';
    $('gkl').textContent = es ? 'CLAVE DE INSTALACIÓN — HUB_API_KEY' : 'INSTALLATION KEY — HUB_API_KEY';
    $('gkl').style.display = $('gk').style.display = needsKey ? 'block' : 'none';
    $('gk').placeholder = es ? 'HUB_API_KEY configurada en el servidor' : 'HUB_API_KEY configured on the server';
    $('ghelp').textContent = needsKey ? (es
      ? 'No escribas aquí tu nueva contraseña. Usa la HUB_API_KEY de la instalación o pide un enlace temporal a quien administra el servidor. Puede generarlo por SSH con: '
      : 'Do not enter your new password here. Use the installation HUB_API_KEY or ask the server operator for a temporary setup link. They can generate one over SSH with: ')
      + './deploy/central-hub/deploy.sh --setup-link ' + location.origin : '';
    $('gUseKey').style.display = setup && setupToken ? 'block' : 'none';
    $('gUseKey').textContent = es ? 'Usar una clave de instalación en vez del enlace' : 'Use an installation key instead of this link';
    $('gUseKey').title = $('gUseKey').textContent;
    $('gc').placeholder = es ? 'Escribe los cuatro sigilos' : 'Enter the four sigils';
    $('gsigil').alt = es ? 'Reto visual: lee los cuatro sigilos' : 'Visual challenge: read the four sigils';
    $('gr').title = es ? 'Cargar otro reto o reintentar la conexión' : 'Load another challenge or retry the connection';
    $('gb').textContent = setup ? (es ? 'Crear usuario' : 'Create account') : (es ? 'Entrar' : 'Sign in');
    $('gb').title = $('gb').textContent;
    $('gl').title = es ? 'Cambiar idioma' : 'Switch language';
  }
  async function challenge() {
    ch = ''; $('gb').disabled = true;
    try {
      const response = await fetch('/auth/challenge', {cache:'no-store'});
      if (!response.ok) throw new Error('challenge');
      const data = await response.json();
      ch = data.challenge; $('gsigil').src = data.image; $('gc').value = '';
      $('gb').disabled = false;
      return true;
    } catch (_) {
      $('ge').textContent = es ? 'No se pudo cargar el reto. Si has hecho muchos intentos, espera unos minutos y pulsa ↻.' : 'Could not load the challenge. After many attempts, wait a few minutes and press ↻.';
      return false;
    }
  }
  function explainError(status, detail) {
    if (status === 401 && setup) return setupToken
      ? (es ? 'El enlace de configuración ha caducado o ya no es válido. Pide otro enlace o usa la clave de instalación.' : 'This setup link has expired or is invalid. Request another link or use the installation key.')
      : (es ? 'La clave de instalación no coincide. Introduce la HUB_API_KEY del servidor, no tu nueva contraseña, o abre un enlace temporal autorizado.' : 'The installation key does not match. Enter the server HUB_API_KEY, not your new password, or open an authorized temporary setup link.');
    if (status === 401) return es ? 'Usuario o contraseña incorrectos.' : 'Incorrect username or password.';
    if (status === 409) return es ? 'Ya existe un usuario. Inicia sesión con esa cuenta.' : 'An account already exists. Sign in with that account.';
    if (status === 429) return es ? 'Demasiados intentos. Espera 15 minutos antes de volver a probar.' : 'Too many attempts. Wait 15 minutes before trying again.';
    if (status === 400 && /captcha/i.test(detail)) return es ? 'Los sigilos no coinciden. Prueba con el nuevo reto.' : 'The sigils do not match. Try the new challenge.';
    if (status === 400 && /password/i.test(detail)) return es ? 'Usa una contraseña de al menos 12 caracteres y distinta de la clave de instalación.' : 'Use a password of at least 12 characters, different from the installation key.';
    if (status === 403) return es ? 'Esta configuración necesita un enlace autorizado o acceso directo desde el servidor.' : 'This setup needs an authorized link or direct access from the server.';
    return (es ? 'No se pudo completar el acceso. ' : 'Could not complete sign-in. ') + 'HTTP ' + status;
  }
  function clearLegacyKey() {
    legacyBootstrapKey = ''; localStorage.removeItem('slickhub_hub_api_key'); $('gk').value = '';
  }
  function clearSetupFragment() {
    setupToken = '';
    const url = new URL(location.href);
    if (new URLSearchParams(url.hash.slice(1)).has('setup') || url.searchParams.has('setup')) {
      url.searchParams.delete('setup'); history.replaceState(null, '', url.pathname + url.search);
    }
  }
  async function initializeGate() {
    setupToken = new URLSearchParams(location.hash.slice(1)).get('setup') || '';
    ready = false; hubAuthenticated = false;
    try {
      await consumePairing();
      const response = await fetch('/auth/status', {cache:'no-store'});
      if (!response.ok) throw new Error('status');
      const state = await response.json();
      setup = !state.configured; bootstrapRequired = state.bootstrap_required;
      if (!setup) { clearLegacyKey(); clearSetupFragment(); }
      else if (!$('gk').value) $('gk').value = legacyBootstrapKey;
      ready = true; localizeGate();
      if (state.authenticated) {
        hubAuthenticated = true; $('gate').style.display = 'none'; $('btnLogout').style.display = '';
        refresh();
      } else {
        $('gate').style.display = 'grid'; $('btnLogout').style.display = 'none';
        await challenge();
      }
    } catch (_) {
      $('ge').textContent = es ? 'No se pudo conectar con el Hub. Pulsa ↻ para reintentar.' : 'Could not connect to the Hub. Press ↻ to retry.';
    }
  }
  window.showAuthGate = () => {
    hubAuthenticated = false;
    if ($('gate').style.display !== 'none') return;
    $('gate').style.display = 'grid'; $('btnLogout').style.display = 'none';
    localizeGate(); challenge();
  };
  $('gr').onclick = () => ready ? challenge() : initializeGate();
  $('gl').onclick = () => { es = !es; lang = es ? 'es' : 'en'; localStorage.setItem('slickhub_hub_lang', lang); applyLang(); localizeGate(); };
  $('gUseKey').onclick = () => { clearSetupFragment(); localizeGate(); };
  window.addEventListener('hashchange', () => { if (!submitting) initializeGate(); });
  $('gateform').onsubmit = async event => {
    event.preventDefault();
    if (!ready || !ch || submitting) return;
    submitting = true; $('gb').disabled = true;
    const body = {user:$('gu').value,password:$('gp').value,challenge:ch,captcha:$('gc').value,
                  bootstrap_key:setup && !setupToken ? $('gk').value : '',setup_token:setupToken};
    try {
      const response = await fetch(setup ? '/auth/setup' : '/auth/login', {
        method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
      if (!response.ok) {
        const data = await response.json().catch(() => ({}));
        const message = explainError(response.status, String(data.detail || ''));
        if (response.status === 409 && setup) await initializeGate();
        else await challenge();
        $('ge').textContent = message;
        return;
      }
      setup = false; clearLegacyKey(); clearSetupFragment(); $('gp').value = ''; $('ge').textContent = '';
      hubAuthenticated = true; $('gate').style.display = 'none'; $('btnLogout').style.display = '';
      refresh();
    } catch (_) {
      $('ge').textContent = es ? 'No se pudo enviar el formulario. Comprueba la conexión y vuelve a probar.' : 'Could not submit the form. Check the connection and try again.';
    } finally { submitting = false; $('gb').disabled = !ch; }
  };
  localizeGate(); initializeGate();
})();
async function hubLogout() {
  hubAuthenticated = false;
  try { await fetch('/auth/logout', {method:'POST',credentials:'same-origin'}); }
  finally { location.reload(); }
}
</script>'''
    return HTMLResponse(_DASHBOARD_HTML.replace("</body>", gate + "</body>"), headers={"Cache-Control": "no-store"})


_ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128">
  <rect width="128" height="128" fill="#05080a"/>
  <polygon points="64,12 110,38 110,90 64,116 18,90 18,38" fill="#0a1114" stroke="#5ef2ff" stroke-width="5"/>
  <polygon points="64,28 96,46 96,82 64,100 32,82 32,46" fill="none" stroke="#8dffc0" stroke-width="3" stroke-dasharray="6 4"/>
  <circle cx="64" cy="64" r="14" fill="#05080a" stroke="#ff3d81" stroke-width="4"/>
  <circle cx="64" cy="64" r="5" fill="#8dffc0"/>
</svg>"""

_MANIFEST_JSON = {
    "name": "SlickHub Central Hub",
    "short_name": "SlickHub",
    "description": "MAINFRAME CRT control plane for SlickHub Swarm",
    "start_url": "/",
    "display": "standalone",
    "background_color": "#05080a",
    "theme_color": "#05080a",
    "orientation": "any",
    "icons": [
        {"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any maskable"},
    ],
}

_SW_JS = """const CACHE = 'slickhub-hub-shell-v1';
const SHELL = ['/icon.svg', '/manifest.webmanifest'];
self.addEventListener('install', (e) => {
  e.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL)).then(() => self.skipWaiting()));
});
self.addEventListener('activate', (e) => {
  e.waitUntil(self.clients.claim());
});
self.addEventListener('fetch', (e) => {
  const u = new URL(e.request.url);
  if (SHELL.includes(u.pathname)) {
    e.respondWith(caches.match(e.request).then((r) => r || fetch(e.request)));
    return;
  }
});
"""


@app.get("/icon.svg")
async def pwa_icon() -> HTMLResponse:
    return HTMLResponse(_ICON_SVG, media_type="image/svg+xml")


@app.get("/manifest.webmanifest")
async def pwa_manifest() -> JSONResponse:
    return JSONResponse(_MANIFEST_JSON, media_type="application/manifest+json")


@app.get("/sw.js")
async def pwa_sw() -> HTMLResponse:
    return HTMLResponse(_SW_JS, media_type="application/javascript")


# ---------------------------------------------------------------------------
# API de salud, nodos, aprobación/rechazo y auditoría
# ---------------------------------------------------------------------------

@app.get("/health")
async def health() -> dict[str, Any]:
    return {
        "ok": True,
        "role": "central-hub",
        "nodes_online": len(_nodes),
        "pending_count": len(_pending_nodes),
        "auth_node_required": bool(HUB_NODE_TOKEN),
        "auth_api_required": bool(HUB_API_KEY),
    }


@app.get("/api/nodes")
async def api_nodes(req: Request) -> dict[str, Any]:
    _check_api_key(req)
    online_ids = set(_nodes.keys())
    all_list = [n.public() for n in sorted(_nodes.values(), key=lambda x: x.name)]
    for nid, rec in sorted(_approved.items(), key=lambda kv: str(kv[1].get("name") or kv[0])):
        if nid not in online_ids:
            all_list.append({
                "id": nid,
                "name": str(rec.get("name") or nid),
                "os": str(rec.get("os") or "unknown"),
                "ip": str(rec.get("last_ip") or ""),
                "models": [],
                "gpu": None,
                "online": False,
                "requests_served": 0,
            })
    return {
        "ok": True,
        "count": len(_nodes),
        "nodes": all_list,
        "pending": [p.public() for p in sorted(_pending_nodes.values(), key=lambda x: x.requested_at)],
    }


@app.post("/api/nodes/{node_id}/approve")
async def approve_node(node_id: str, req: Request) -> dict[str, Any]:
    _check_api_key(req)
    pend = _pending_nodes.get(node_id)
    if pend is None:
        raise HTTPException(status_code=404, detail="No hay solicitud pendiente con ese ID")
    new_token = secrets.token_hex(24)
    _approved[node_id] = {
        "name": pend.name,
        "os": pend.os_name,
        "last_ip": pend.ip,
        "token": new_token,
        "approved_at": time.time(),
    }
    _save_approved()
    await pend.decision.put({"action": "approve", "token": new_token})
    _record_audit("node_approved", node=pend.name, node_id=node_id, ip=pend.ip)
    return {"ok": True, "node_id": node_id, "name": pend.name}


@app.post("/api/nodes/{node_id}/reject")
async def reject_node(node_id: str, req: Request) -> dict[str, Any]:
    _check_api_key(req)
    pend = _pending_nodes.get(node_id)
    if pend is None:
        raise HTTPException(status_code=404, detail="No hay solicitud pendiente con ese ID")
    await pend.decision.put({"action": "reject"})
    _record_audit("node_rejected", node=pend.name, node_id=node_id, ip=pend.ip)
    return {"ok": True, "node_id": node_id, "name": pend.name}


@app.post("/api/nodes/{node_id}/revoke")
async def revoke_node(node_id: str, req: Request) -> dict[str, Any]:
    _check_api_key(req)
    removed = _approved.pop(node_id, None) is not None
    _save_approved()
    live = _nodes.pop(node_id, None)
    if live is not None:
        try:
            await live.ws.close(code=4003, reason="Node revoked by admin")
        except Exception:
            pass
    if not removed and live is None:
        raise HTTPException(status_code=404, detail="Nodo no encontrado")
    _record_audit("node_revoked", node_id=node_id)
    return {"ok": True, "node_id": node_id, "revoked": True}


@app.get("/api/audit")
async def api_audit(req: Request, limit: int = 50) -> dict[str, Any]:
    _check_api_key(req)
    return {"ok": True, "events": _audit_log[: max(1, min(_AUDIT_MAX, int(limit or 50)))]}


@app.get("/api/traffic")
async def api_traffic(req: Request, limit: int = 60) -> dict[str, Any]:
    _check_api_key(req)
    return {"ok": True, "events": _traffic_log[: max(1, min(_TRAFFIC_MAX, int(limit or 60)))]}


@app.get("/api/qr")
async def api_qr(req: Request, origin: str = "") -> HTMLResponse:
    _check_api_key(req)
    if not _AUTH_STATE:
        raise HTTPException(status_code=409, detail="Create the administrator account before pairing")
    base = str(req.base_url).rstrip('/')
    if origin and origin.rstrip('/') != base:
        raise HTTPException(status_code=400, detail="Pairing origin must match this Hub")
    try:
        import segno
    except ImportError:
        raise HTTPException(status_code=501, detail="segno is not installed")
    now = time.time()
    for key, expiry in list(_PAIR_TOKENS.items()):
        if expiry <= now:
            _PAIR_TOKENS.pop(key, None)
    while len(_PAIR_TOKENS) >= 64:
        _PAIR_TOKENS.pop(next(iter(_PAIR_TOKENS)))
    token = secrets.token_urlsafe(32)
    _PAIR_TOKENS[token] = now + _PAIR_TTL_S
    target = f'{base}/#pair={token}'
    svg = segno.make(target, error="m").svg_inline(scale=5, border=2, dark="#05080a", light="#8dffc0")
    return HTMLResponse(svg, media_type="image/svg+xml", headers={'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'})


@app.post('/auth/pair/consume')
async def consume_pair(req: Request) -> JSONResponse:
    body = await _read_auth_body(req)
    ip = req.client.host if req.client else 'unknown'
    if _auth_limited(ip):
        raise HTTPException(status_code=429, detail='Too many attempts')
    token = body.get('token')
    expiry = _PAIR_TOKENS.pop(token, 0) if isinstance(token, str) and len(token) <= 128 else 0
    if not _AUTH_STATE or expiry <= time.time():
        _auth_fail(ip)
        raise HTTPException(status_code=401, detail='Pairing expired or already used')
    return _issue_session(_AUTH_STATE['user'], secure=req.url.scheme == 'https')


@app.get("/api/stats")
async def api_stats(req: Request) -> dict[str, Any]:
    _check_api_key(req)
    online = list(_nodes.values())
    total_vram = sum(float((n.gpu or {}).get("total_gb") or (n.gpu or {}).get("vram_gb") or 0.0) for n in online)
    used_vram = sum(float((n.gpu or {}).get("used_gb") or (n.gpu or {}).get("vram_used_gb") or 0.0) for n in online)
    return {
        "ok": True,
        **_token_stats,
        "nodes_online": len(online),
        "nodes_total": len(set(_nodes.keys()) | set(_approved.keys())),
        "pending_count": len(_pending_nodes),
        "total_vram_gb": round(total_vram, 2),
        "used_vram_gb": round(used_vram, 2),
        "allow_count": sum(1 for e in _traffic_log if e.get("action") == "allow"),
        "flag_count": sum(1 for e in _traffic_log if e.get("action") == "flag"),
        "block_count": sum(1 for e in _traffic_log if e.get("action") == "block"),
        "audit_count": len(_audit_log),
    }


# ---------------------------------------------------------------------------
# API compatible con OpenAI (/v1/*)
# ---------------------------------------------------------------------------

async def _finish_remote_request(node: ConnectedNode, req_id: str, limiter: Any, deadline: float) -> None:
    # Release local accounting before any I/O, including cancellation during cleanup.
    _pending_reqs.pop(req_id, None)
    _req_owners.pop(req_id, None)
    limiter.release()
    remaining = min(2.0, deadline - time.time())
    if remaining > 0:
        try:
            await asyncio.wait_for(node.send_json({"type": "infer_cancel", "req_id": req_id}), remaining)
        except Exception:
            pass


@app.get("/v1/models")
async def v1_models(req: Request) -> dict[str, Any]:
    _check_api_key(req)
    data: list[dict[str, Any]] = []
    for n in sorted(_nodes.values(), key=lambda x: x.name):
        for m in n.models:
            mid = str(m.get("id") or "").strip()
            if not mid:
                continue
            data.append({
                "id": f"{n.name}/{mid}",
                "object": "model",
                "owned_by": n.name,
                "loaded": bool(m.get("loaded", False)),
                "node_id": n.node_id,
                "node_os": n.os_name,
            })
    return {"object": "list", "data": data}


@app.post("/v1/chat/completions")
async def v1_chat_completions(req: Request):
    _check_api_key(req)
    try:
        body = await req.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Invalid JSON body")
    model = str(body.get("model") or "").strip()
    stream = bool(body.get("stream", False))
    node, real_model = _resolve_target(model)
    if node is None:
        raise HTTPException(status_code=404, detail=f"No online node serves model '{model}'")

    from core.domain.remote_tasks import TaskLimiter, normalize_inference_body, sign_task
    normalized = normalize_inference_body(body)
    if normalized is None:
        raise HTTPException(status_code=400, detail="Only bounded text inference requests are accepted")
    limiter = _node_task_limiters.setdefault(node.node_id, TaskLimiter())
    fwd_body = {**normalized, "model": real_model}
    issued_at = time.time()
    deadline = issued_at + min(180.0, max(1.0, HUB_INFER_TIMEOUT_S))
    token_reservation = fwd_body["max_tokens"]
    if not await limiter.acquire(token_reservation, deadline=deadline):
        raise HTTPException(status_code=429, detail="Node task queue or token quota is full")
    req_id = uuid.uuid4().hex
    q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=32)
    _pending_reqs[req_id] = q
    _req_owners[req_id] = node
    node.requests_served += 1
    task = {"req_id": req_id, "node_id": node.node_id, "issued_at": issued_at, "deadline": deadline, "body": fwd_body, "stream": stream}
    envelope = {"task": task, "signature": sign_task(task, node.node_token)}
    _record_audit(
        "infer_dispatch",
        req_id=req_id[:8],
        node=node.name,
        model=real_model,
        stream=stream,
        client=req.client.host if req.client else "unknown",
    )
    _record_traffic(
        ip=req.client.host if req.client else "unknown",
        target=f"{node.name}/{real_model}",
        node=node.name,
        action="allow",
        note="stream" if stream else "sync",
    )

    try:
        remaining = deadline - time.time()
        if remaining <= 0:
            raise asyncio.TimeoutError
        await asyncio.wait_for(node.send_json({"type": "infer", "req_id": req_id, "stream": stream, "body": fwd_body, "envelope": envelope}), remaining)
    except BaseException as exc:
        _pending_reqs.pop(req_id, None)
        _req_owners.pop(req_id, None)
        limiter.release()
        if isinstance(exc, asyncio.CancelledError):
            raise
        raise HTTPException(status_code=502, detail=f"Failed to reach node '{node.name}': {exc}")

    if stream:
        async def sse_gen():
            try:
                while True:
                    try:
                        msg = await asyncio.wait_for(q.get(), timeout=max(0.0, deadline - time.time()))
                    except asyncio.TimeoutError:
                        yield f"data: {json.dumps({'error': {'message': 'Node inference timeout'}})}\n\n"
                        yield "data: [DONE]\n\n"
                        break
                    mtype = msg.get("type")
                    if mtype == "infer_chunk":
                        chunk = msg.get("data")
                        if isinstance(chunk, str):
                            if not chunk.startswith("data:") and chunk.strip():
                                yield f"data: {chunk}\n\n"
                            else:
                                yield chunk if chunk.endswith("\n") else (chunk + "\n\n")
                        else:
                            yield f"data: {json.dumps(chunk)}\n\n"
                    elif mtype == "infer_error":
                        yield f"data: {json.dumps({'error': {'message': str(msg.get('error') or 'node error')}})}\n\n"
                        yield "data: [DONE]\n\n"
                        break
                    elif mtype == "infer_done":
                        yield "data: [DONE]\n\n"
                        break
            finally:
                await _finish_remote_request(node, req_id, limiter, deadline)

        return StreamingResponse(sse_gen(), media_type="text/event-stream")

    try:
        while True:
            try:
                msg = await asyncio.wait_for(q.get(), timeout=max(0.0, deadline - time.time()))
            except asyncio.TimeoutError:
                raise HTTPException(status_code=504, detail=f"Node '{node.name}' timed out")
            mtype = msg.get("type")
            if mtype == "infer_result":
                data = msg.get("data") or {}
                _record_tokens(data.get("usage") if isinstance(data, dict) else None)
                return JSONResponse(data)
            if mtype == "infer_error":
                raise HTTPException(status_code=502, detail=str(msg.get("error") or "node error"))
            if mtype == "infer_done":
                return JSONResponse(msg.get("data") or {})
    finally:
        await _finish_remote_request(node, req_id, limiter, deadline)


# ---------------------------------------------------------------------------
# WebSocket saliente desde nodos rama (/ws/node)
# ---------------------------------------------------------------------------

def _public_capabilities(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    result: dict[str, Any] = {}
    for key in ("remote_task_protocol", "remote_execution"):
        if isinstance(raw.get(key), str):
            result[key] = raw[key][:64]
    if isinstance(raw.get("inference_enabled"), bool):
        result["inference_enabled"] = raw["inference_enabled"]
    for key in ("max_concurrent", "max_queued", "token_quota_per_minute", "max_tokens_per_task"):
        value = raw.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 1000000:
            result[key] = value
    return result


@app.websocket("/ws/node")
async def ws_node(ws: WebSocket) -> None:
    await ws.accept()
    ip = ws.client.host if ws.client else ""
    node: ConnectedNode | None = None
    pend: PendingNode | None = None
    try:
        reg = await asyncio.wait_for(ws.receive_json(), timeout=15.0)
        if not isinstance(reg, dict) or reg.get("type") != "register":
            await ws.close(code=4001, reason="Expected register message")
            return
        node_id = str(reg.get("node_id") or uuid.uuid4().hex[:8]).strip()
        if not node_id or len(node_id) > 128 or node_id in _nodes or node_id in _pending_nodes:
            await ws.close(code=4009, reason="Duplicate or invalid node id")
            return
        name = str(reg.get("name") or node_id).strip()
        os_name = str(reg.get("os") or "unknown").strip()
        models = reg.get("models") if isinstance(reg.get("models"), list) else []
        gpu = reg.get("gpu") if isinstance(reg.get("gpu"), dict) else None
        hdr_tok = _extract_bearer(ws.headers.get("authorization"))
        tok = str(reg.get("token") or hdr_tok or "").strip()

        # Modo 1: ya tiene token válido (maestro HUB_NODE_TOKEN o previamente aprobado)
        # Modo 2: solicitud de adhesión sin token -> espera aprobación en el frontal GET /
        if not _is_valid_node_token(node_id, tok):
            if tok and reg.get("require_approval") is not True:
                # Si envió explícitamente un token inválido (y no pidió enrollment), rechazar directo
                _record_audit("node_auth_failed", node=name, node_id=node_id, ip=ip)
                await ws.close(code=4003, reason="Invalid token")
                return
            pend = PendingNode(node_id=node_id, name=name, os_name=os_name, ws=ws, ip=ip, models=models, gpu=gpu)
            _pending_nodes[node_id] = pend
            _record_audit("node_pending", node=name, node_id=node_id, os=os_name, ip=ip)
            await ws.send_json({"type": "pending", "node_id": node_id, "message": "Esperando aprobación en el Hub central."})
            try:
                dec = await asyncio.wait_for(pend.decision.get(), timeout=300.0)
            except asyncio.TimeoutError:
                await ws.close(code=4008, reason="Approval timeout")
                return
            finally:
                if _pending_nodes.get(node_id) is pend:
                    del _pending_nodes[node_id]
                pend = None
            if dec.get("action") != "approve":
                await ws.send_json({"type": "rejected", "reason": "Rejected by admin"})
                await ws.close(code=4003, reason="Rejected by admin")
                return
            issued_token = str(dec.get("token") or "")
            tok = issued_token
            await ws.send_json({"type": "approved", "node_id": node_id, "token": issued_token})

        if node_id in _nodes:
            await ws.close(code=4009, reason="Duplicate node id")
            return
        node = ConnectedNode(node_id=node_id, name=name, os_name=os_name, ws=ws, ip=ip, models=models, gpu=gpu, node_token=tok,
                             capabilities=_public_capabilities(reg.get("capabilities")))
        _nodes[node_id] = node
        if node_id in _approved:
            _approved[node_id]["last_ip"] = ip
            _approved[node_id]["name"] = name
            _save_approved()
        _record_audit("node_connected", node=name, node_id=node_id, os=os_name, ip=ip, models=len(models))
        await node.send_json({"type": "registered", "ok": True, "node_id": node_id})

        while True:
            msg = await ws.receive_json()
            if not isinstance(msg, dict):
                continue
            node.last_seen = time.time()
            mtype = msg.get("type")
            if mtype == "ping":
                await node.send_json({"type": "pong", "ts": time.time()})
            elif mtype == "models_update":
                if isinstance(msg.get("models"), list):
                    node.models = msg["models"]
                if isinstance(msg.get("gpu"), dict):
                    node.gpu = msg["gpu"]
                if isinstance(msg.get("capabilities"), dict):
                    node.capabilities = _public_capabilities(msg["capabilities"])
            elif mtype == "proxy_guard_event":
                action = str(msg.get("action") or "")
                if action in ("flag", "block"):
                    _record_audit("proxy_guard_alert", node=node.name, node_id=node.node_id,
                                  action=action, event_id=str(msg.get("event_id") or "")[:64],
                                  patterns_count=min(5, max(0, int(msg.get("patterns_count") or 0))))
                    _record_traffic(ip=node.ip, target="proxy_guard", node=node.name, action=action, note="worker policy alert")
            elif mtype in ("infer_chunk", "infer_result", "infer_done", "infer_error"):
                req_id = str(msg.get("req_id") or "")
                q = _pending_reqs.get(req_id)
                if q is not None and _req_owners.get(req_id) is node:
                    try:
                        q.put_nowait(msg)
                    except asyncio.QueueFull:
                        while not q.empty():
                            q.get_nowait()
                        q.put_nowait({"type": "infer_error", "req_id": req_id,
                                      "error": "Node response queue overflow"})
    except (WebSocketDisconnect, asyncio.TimeoutError):
        pass
    except Exception:
        pass
    finally:
        if pend is not None and _pending_nodes.get(pend.node_id) is pend:
            del _pending_nodes[pend.node_id]
        if node is not None and _nodes.get(node.node_id) is node:
            del _nodes[node.node_id]
            _record_audit("node_disconnected", node=node.name, node_id=node.node_id)
            for req_id, q in list(_pending_reqs.items()):
                if _req_owners.get(req_id) is not node:
                    continue
                try:
                    q.put_nowait({"type": "infer_error", "req_id": req_id, "error": f"Node '{node.name}' disconnected"})
                except Exception:
                    pass


# ---------------------------------------------------------------------------
# MCP StreamableHTTP (/mcp) — slickhub_swarm tools (swarm_list_models, swarm_ask)
# ---------------------------------------------------------------------------

class _CentralSwarmCatalog:
    """SwarmCatalogPort adapter over hub_central's live WebSocket node registry."""

    async def get_catalog_snapshot(self, *, include_offline: bool = False) -> dict[str, Any]:
        online_ids = set(_nodes.keys())
        nodes_out: list[dict[str, Any]] = []
        models_out: list[dict[str, Any]] = []
        for n in sorted(_nodes.values(), key=lambda x: x.name):
            n_models = []
            for m in n.models:
                mid = str(m.get("id") or "").strip()
                if not mid:
                    continue
                full_id = f"{n.name}/{mid}"
                entry = {
                    "id": full_id,
                    "node": n.name,
                    "node_id": n.node_id,
                    "os": n.os_name,
                    "loaded": bool(m.get("loaded", False)),
                }
                n_models.append(entry)
                models_out.append(entry)
            nodes_out.append({
                "id": n.node_id,
                "name": n.name,
                "os": n.os_name,
                "online": True,
                "gpu": n.gpu,
                "models": n_models,
            })
        if include_offline:
            for nid, rec in sorted(_approved.items(), key=lambda kv: str(kv[1].get("name") or kv[0])):
                if nid not in online_ids:
                    nodes_out.append({
                        "id": nid,
                        "name": str(rec.get("name") or nid),
                        "os": str(rec.get("os") or "unknown"),
                        "online": False,
                        "gpu": None,
                        "models": [],
                    })
        return {"role": "central-hub", "nodes": nodes_out, "models": models_out}

    async def ask_model(
        self,
        *,
        model: str,
        prompt: str,
        system: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> dict[str, Any]:
        node, real_model = _resolve_target(model)
        if node is None:
            raise RuntimeError(f"No online node serves model '{model}'")
        messages: list[dict[str, str]] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
        fwd_body: dict[str, Any] = {"model": real_model, "messages": messages, "stream": False}
        if temperature is not None:
            fwd_body["temperature"] = temperature
        if max_tokens is not None:
            fwd_body["max_tokens"] = max_tokens

        from core.domain.remote_tasks import TaskLimiter, normalize_inference_body, sign_task
        normalized = normalize_inference_body(fwd_body)
        if normalized is None:
            raise RuntimeError("Only bounded text inference requests are accepted")
        fwd_body = normalized
        limiter = _node_task_limiters.setdefault(node.node_id, TaskLimiter())
        token_reservation = fwd_body["max_tokens"]
        issued_at = time.time()
        deadline = issued_at + min(180.0, max(1.0, HUB_INFER_TIMEOUT_S))
        if not await limiter.acquire(token_reservation, deadline=deadline):
            raise RuntimeError("Node task queue or token quota is full")
        req_id = uuid.uuid4().hex
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=32)
        _pending_reqs[req_id] = q
        _req_owners[req_id] = node
        node.requests_served += 1
        _record_audit("mcp_swarm_ask", req_id=req_id[:8], node=node.name, model=real_model)
        _record_traffic(ip="mcp", target=f"{node.name}/{real_model}", node=node.name, action="allow", note="mcp")
        try:
            task = {"req_id": req_id, "node_id": node.node_id, "issued_at": issued_at, "deadline": deadline, "body": fwd_body, "stream": False}
            envelope = {"task": task, "signature": sign_task(task, node.node_token)}
            remaining = deadline - time.time()
            if remaining <= 0:
                raise asyncio.TimeoutError
            await asyncio.wait_for(node.send_json({"type": "infer", "req_id": req_id, "stream": False, "body": fwd_body, "envelope": envelope}), remaining)
            while True:
                msg = await asyncio.wait_for(q.get(), timeout=max(0.0, deadline - time.time()))
                mtype = msg.get("type")
                if mtype in ("infer_result", "infer_done"):
                    data = msg.get("data") or {}
                    _record_tokens(data.get("usage") if isinstance(data, dict) else None)
                    choices = data.get("choices") or []
                    content = ""
                    if choices and isinstance(choices[0], dict):
                        content = str((choices[0].get("message") or {}).get("content") or "")
                    return {"model": f"{node.name}/{real_model}", "node": node.name, "content": content, "raw": data}
                if mtype == "infer_error":
                    raise RuntimeError(str(msg.get("error") or "node error"))
        finally:
            await _finish_remote_request(node, req_id, limiter, deadline)


def _mcp_is_allowed(req: Request) -> bool:
    tok = _extract_bearer(req.headers.get("authorization")) or req.headers.get("x-api-key", "").strip()
    if HUB_API_KEY and tok and _secure_equal(tok, HUB_API_KEY):
        return True
    if not _session_ok(req):
        return False
    if req.method not in ("GET", "HEAD", "OPTIONS"):
        origin = req.headers.get("origin")
        if not origin or origin.rstrip("/") != str(req.base_url).rstrip("/"):
            return False
    return True


from core.adapters.mcp_http import create_mcp_router  # noqa: E402

app.include_router(create_mcp_router(_CentralSwarmCatalog(), _mcp_is_allowed))
