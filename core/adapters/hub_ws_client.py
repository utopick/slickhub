"""Cliente WebSocket saliente para conectar un nodo rama al SlickHub Central Hub.

- Cero puertos abiertos en el equipo local: solo una conexión saliente hacia WS/WSS.
- Soporta aprobación sin tokens: si no hay token, entra en `pending` y al ser aprobado
  en el panel web del Hub recibe y persiste su token único automáticamente.
- Solo ejecuta inferencia de texto/JSON (reenvía `infer` al endpoint local /v1/chat/completions).
"""
from __future__ import annotations

import asyncio
import json
from typing import Any, Awaitable, Callable
import time

from core.domain.remote_tasks import ReplayCache, inference_body_ok, verify_task

import httpx


class CentralHubClient:
    def __init__(
        self,
        *,
        get_node_meta: Callable[[], Awaitable[dict[str, Any]]],
        get_local_chat_url: Callable[[], str],
        get_cfg: Callable[[], dict[str, Any]],
        save_token: Callable[[str], None],
        log: Callable[[str, str, str], None] | None = None,
    ) -> None:
        self._get_node_meta = get_node_meta
        self._get_local_chat_url = get_local_chat_url
        self._get_cfg = get_cfg
        self._save_token = save_token
        self._log = log
        self._task: asyncio.Task[Any] | None = None
        self.status: str = "disconnected"
        self.last_error: str = ""
        self.url: str = ""
        self._active: dict[str, asyncio.Task[Any]] = {}
        self._replays = ReplayCache()

    def snapshot(self) -> dict[str, Any]:
        return {
            "hub_status": self.status,
            "hub_error": self.last_error,
            "hub_url": self.url,
        }

    def _emit(self, level: str, msg: str) -> None:
        if self._log is not None:
            try:
                self._log(level, "central_hub", msg)
            except Exception:
                pass

    def restart(self) -> None:
        self.stop()
        cfg = self._get_cfg()
        if cfg.get("swarm_mode") == "hub" and cfg.get("central_hub_url"):
            self.url = str(cfg["central_hub_url"]).strip()
            self._task = asyncio.create_task(self._run_loop())
        else:
            self.status = "disconnected"
            self.last_error = ""
            self.url = ""

    def stop(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
        self._task = None
        self.status = "disconnected"

    async def _handle_infer(self, ws: Any, send_lock: asyncio.Lock, msg: dict[str, Any], token: str) -> None:
        req_id = str(msg.get("req_id") or "")
        stream = bool(msg.get("stream", False))
        body = msg.get("body") if isinstance(msg.get("body"), dict) else {}
        envelope = msg.get("envelope")
        deadline = time.time() + 180.0
        if isinstance(envelope, dict):
            task = envelope.get("task")
            if not verify_task(task, envelope.get("signature"), token) or task.get("req_id") != req_id:
                return
            if not self._replays.accept(req_id, float(task["deadline"])):
                return
            deadline = float(task["deadline"])
            body = task.get("body") if isinstance(task.get("body"), dict) else {}
            stream = bool(task.get("stream", False))
        if not inference_body_ok(body):
            await ws.send(json.dumps({"type": "infer_error", "req_id": req_id, "error": "Only bounded text inference is permitted"}))
            return
        cfg = self._get_cfg()
        if cfg.get("central_hub_inference_enabled", True) is False:
            await ws.send(json.dumps({"type": "infer_error", "req_id": req_id, "error": "Remote inference is disabled on this node"}))
            return
        from core.domain.proxy_guard import get_settings, scan_messages
        guard = get_settings(cfg)
        hits = scan_messages(body.get("messages"), guard["patterns"]) if guard["enabled"] else []
        action = "block" if hits and guard["mode"] == "block" else ("flag" if hits else "allow")
        if hits:
            async with send_lock:
                await ws.send(json.dumps({"type": "proxy_guard_event", "action": action, "event_id": req_id,
                                         "patterns_count": len(hits)}))
        if action == "block":
            async with send_lock:
                await ws.send(json.dumps({"type": "infer_error", "req_id": req_id, "error": "Request blocked by proxy_guard"}))
            return
        chat_url = self._get_local_chat_url()

        async def _send(payload: dict[str, Any]) -> None:
            async with send_lock:
                await ws.send(json.dumps(payload))

        try:
            remaining = max(0.1, deadline - time.time())
            async with asyncio.timeout(remaining):
                async with httpx.AsyncClient(timeout=remaining) as client:
                    if stream:
                        async with client.stream("POST", chat_url, json={**body, "stream": True}) as resp:
                            if resp.status_code != 200:
                                err = (await resp.aread()).decode("utf-8", errors="replace")[:300]
                                await _send({"type": "infer_error", "req_id": req_id, "error": f"HTTP {resp.status_code}: {err}"})
                                return
                            async for line in resp.aiter_lines():
                                line = line.strip()
                                if not line:
                                    continue
                                if line == "data: [DONE]":
                                    break
                                await _send({"type": "infer_chunk", "req_id": req_id, "data": line + "\n\n"})
                            await _send({"type": "infer_done", "req_id": req_id})
                    else:
                        r = await client.post(chat_url, json={**body, "stream": False})
                        if r.status_code != 200:
                            await _send({"type": "infer_error", "req_id": req_id, "error": f"HTTP {r.status_code}: {r.text[:300]}"})
                            return
                        await _send({"type": "infer_result", "req_id": req_id, "data": r.json()})
        except Exception as exc:
            try:
                await _send({"type": "infer_error", "req_id": req_id, "error": str(exc)[:300]})
            except Exception:
                pass

    async def _run_loop(self) -> None:
        try:
            import websockets
        except ImportError:
            self.status = "error"
            self.last_error = "Falta la librería websockets"
            return

        backoff = 2.0
        while True:
            cfg = self._get_cfg()
            if cfg.get("swarm_mode") != "hub":
                self.status = "disconnected"
                return
            url = str(cfg.get("central_hub_url") or "").strip()
            if not url:
                self.status = "disconnected"
                return
            self.url = url
            self.status = "connecting"
            self.last_error = ""
            token = str(cfg.get("central_hub_token") or "").strip()
            send_lock = asyncio.Lock()
            heartbeat_task: asyncio.Task[Any] | None = None
            try:
                async with websockets.connect(url, open_timeout=10, ping_interval=None) as ws:
                    meta = await self._get_node_meta()
                    reg: dict[str, Any] = {
                        "type": "register",
                        "node_id": meta["id"],
                        "name": meta["name"],
                        "os": meta["os"],
                        "models": meta.get("models") or [],
                        "gpu": meta.get("gpu"),
                        "capabilities": {
                            "remote_task_protocol": "hmac-sha256-v1",
                            "remote_execution": "text-inference-only",
                            "inference_enabled": cfg.get("central_hub_inference_enabled", True) is not False,
                            "max_concurrent": 2,
                            "max_queued": 8,
                            "token_quota_per_minute": 65536,
                            "max_tokens_per_task": 32768,
                        },
                    }
                    if token:
                        reg["token"] = token
                    await ws.send(json.dumps(reg))

                    # Esperar registered / pending / approved / rejected
                    while True:
                        raw = await asyncio.wait_for(ws.recv(), timeout=310.0)
                        pkt = json.loads(raw)
                        ptype = pkt.get("type")
                        if ptype == "pending":
                            self.status = "pending"
                            self._emit("info", f"Esperando aprobación en el Hub ({url})")
                            continue
                        if ptype == "approved":
                            new_tok = str(pkt.get("token") or "").strip()
                            if new_tok:
                                self._save_token(new_tok)
                                token = new_tok
                            self._emit("info", "Nodo aprobado por el Hub central")
                            continue
                        if ptype == "rejected":
                            self.status = "rejected"
                            self.last_error = str(pkt.get("reason") or "Rechazado por el admin")
                            self._emit("warn", f"Rechazado por el Hub: {self.last_error}")
                            return
                        if ptype == "registered":
                            self.status = "connected"
                            self.last_error = ""
                            backoff = 2.0
                            self._emit("info", f"Conectado al Hub central ({url})")
                            break

                    async def _heartbeat() -> None:
                        while True:
                            await asyncio.sleep(15.0)
                            m = await self._get_node_meta()
                            async with send_lock:
                                await ws.send(json.dumps({"type": "ping"}))
                                await ws.send(json.dumps({
                                    "type": "models_update",
                                    "models": m.get("models") or [],
                                    "gpu": m.get("gpu"),
                                }))

                    heartbeat_task = asyncio.create_task(_heartbeat())
                    async for raw in ws:
                        try:
                            pkt = json.loads(raw)
                        except Exception:
                            continue
                        if not isinstance(pkt, dict):
                            continue
                        if pkt.get("type") == "infer":
                            rid = str(pkt.get("req_id") or "")
                            task = asyncio.create_task(self._handle_infer(ws, send_lock, pkt, token))
                            self._active[rid] = task
                            task.add_done_callback(lambda _t, key=rid: self._active.pop(key, None))
                        elif pkt.get("type") == "infer_cancel":
                            task = self._active.pop(str(pkt.get("req_id") or ""), None)
                            if task is not None:
                                task.cancel()
            except asyncio.CancelledError:
                self.status = "disconnected"
                raise
            except Exception as exc:
                self.status = "error"
                self.last_error = str(exc)[:180]
                self._emit("warn", f"Desconectado del Hub ({self.last_error}); reintentando en {int(backoff)}s")
            finally:
                for active in list(self._active.values()):
                    active.cancel()
                self._active.clear()
                if heartbeat_task is not None and not heartbeat_task.done():
                    heartbeat_task.cancel()
            await asyncio.sleep(backoff)
            backoff = min(15.0, backoff * 1.6)
