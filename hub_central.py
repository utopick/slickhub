"""SlickHub Central Hub (sin GPU, Hub & Spoke sobre WebSocket saliente).

Los nodos rama (Windows / Mac / Linux) abren únicamente una conexión saliente
hacia `WS /ws/node` — cero puertos abiertos en los equipos domésticos.

Clientes como Hermes Central, Pi o Antigravity hablan con:
  - GET  /health
  - GET  /api/nodes              (Bearer HUB_API_KEY)
  - GET  /v1/models              (Bearer HUB_API_KEY)
  - POST /v1/chat/completions    (Bearer HUB_API_KEY, streaming SSE y sync)

Variables de entorno:
  HUB_NODE_TOKEN   Token obligatorio para que los nodos se registren en /ws/node.
  HUB_API_KEY      Token obligatorio para clientes de /v1/* y /api/nodes.
                   Si se deja vacío, se permite acceso solo sin auth (útil en LAN/dev).
  HUB_INFER_TIMEOUT_S  Timeout por petición de inferencia en segundos (default 180).
"""
from __future__ import annotations

import asyncio
import json
import os
import secrets
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, StreamingResponse

HUB_NODE_TOKEN = (os.environ.get("HUB_NODE_TOKEN") or "").strip()
HUB_API_KEY = (os.environ.get("HUB_API_KEY") or "").strip()
HUB_INFER_TIMEOUT_S = float(os.environ.get("HUB_INFER_TIMEOUT_S") or "180")

app = FastAPI(title="SlickHub Central Hub", version="0.2.2")


@dataclass
class ConnectedNode:
    node_id: str
    name: str
    os_name: str
    ws: WebSocket
    models: list[dict[str, Any]] = field(default_factory=list)
    gpu: dict[str, Any] | None = None
    connected_at: float = field(default_factory=time.time)
    last_seen: float = field(default_factory=time.time)
    requests_served: int = 0
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def send_json(self, payload: dict[str, Any]) -> None:
        async with self.send_lock:
            await self.ws.send_json(payload)

    def public(self) -> dict[str, Any]:
        return {
            "id": self.node_id,
            "name": self.name,
            "os": self.os_name,
            "models": self.models,
            "gpu": self.gpu,
            "connected_at": self.connected_at,
            "last_seen": self.last_seen,
            "requests_served": self.requests_served,
            "online": True,
        }


_nodes: dict[str, ConnectedNode] = {}
_pending: dict[str, asyncio.Queue[dict[str, Any]]] = {}
_audit_log: list[dict[str, Any]] = []
_AUDIT_MAX = 200


def _record_audit(event: str, **fields: Any) -> None:
    _audit_log.insert(0, {"ts": time.time(), "event": event, **fields})
    if len(_audit_log) > _AUDIT_MAX:
        del _audit_log[_AUDIT_MAX:]


def _extract_bearer(header: str | None) -> str:
    raw = (header or "").strip()
    if raw.lower().startswith("bearer "):
        return raw[7:].strip()
    return raw


def _check_api_key(req: Request) -> None:
    if not HUB_API_KEY:
        return
    tok = _extract_bearer(req.headers.get("authorization"))
    if not tok or not secrets.compare_digest(tok, HUB_API_KEY):
        raise HTTPException(status_code=401, detail="Invalid or missing HUB_API_KEY")


def _check_node_token(token: str) -> bool:
    if not HUB_NODE_TOKEN:
        return True
    return bool(token) and secrets.compare_digest(token, HUB_NODE_TOKEN)


def _resolve_target(model: str) -> tuple[ConnectedNode | None, str]:
    """Enruta 'node_name/model_id' o busca el primer nodo online que tenga `model`."""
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


@app.get("/health")
async def health() -> dict[str, Any]:
    return {
        "ok": True,
        "role": "central-hub",
        "nodes_online": len(_nodes),
        "auth_node_required": bool(HUB_NODE_TOKEN),
        "auth_api_required": bool(HUB_API_KEY),
    }


@app.get("/api/nodes")
async def api_nodes(req: Request) -> dict[str, Any]:
    _check_api_key(req)
    return {
        "ok": True,
        "count": len(_nodes),
        "nodes": [n.public() for n in sorted(_nodes.values(), key=lambda x: x.name)],
    }


@app.get("/api/audit")
async def api_audit(req: Request, limit: int = 50) -> dict[str, Any]:
    _check_api_key(req)
    return {"ok": True, "events": _audit_log[: max(1, min(_AUDIT_MAX, int(limit or 50)))]}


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
    model = str(body.get("model") or "").strip()
    stream = bool(body.get("stream", False))
    node, real_model = _resolve_target(model)
    if node is None:
        raise HTTPException(status_code=404, detail=f"No online node serves model '{model}'")

    req_id = uuid.uuid4().hex
    q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    _pending[req_id] = q
    node.requests_served += 1
    fwd_body = {**body, "model": real_model}
    _record_audit(
        "infer_dispatch",
        req_id=req_id[:8],
        node=node.name,
        model=real_model,
        stream=stream,
        client=req.client.host if req.client else "unknown",
    )

    try:
        await node.send_json({"type": "infer", "req_id": req_id, "stream": stream, "body": fwd_body})
    except Exception as exc:
        _pending.pop(req_id, None)
        raise HTTPException(status_code=502, detail=f"Failed to reach node '{node.name}': {exc}")

    if stream:
        async def sse_gen():
            try:
                while True:
                    try:
                        msg = await asyncio.wait_for(q.get(), timeout=HUB_INFER_TIMEOUT_S)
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
                _pending.pop(req_id, None)

        return StreamingResponse(sse_gen(), media_type="text/event-stream")

    try:
        while True:
            try:
                msg = await asyncio.wait_for(q.get(), timeout=HUB_INFER_TIMEOUT_S)
            except asyncio.TimeoutError:
                raise HTTPException(status_code=504, detail=f"Node '{node.name}' timed out")
            mtype = msg.get("type")
            if mtype == "infer_result":
                return JSONResponse(msg.get("data") or {})
            if mtype == "infer_error":
                raise HTTPException(status_code=502, detail=str(msg.get("error") or "node error"))
            if mtype == "infer_done":
                return JSONResponse(msg.get("data") or {})
    finally:
        _pending.pop(req_id, None)


@app.websocket("/ws/node")
async def ws_node(ws: WebSocket) -> None:
    await ws.accept()
    node: ConnectedNode | None = None
    try:
        # El primer mensaje debe ser `register`
        reg = await asyncio.wait_for(ws.receive_json(), timeout=15.0)
        if not isinstance(reg, dict) or reg.get("type") != "register":
            await ws.close(code=4001, reason="Expected register message")
            return
        hdr_tok = _extract_bearer(ws.headers.get("authorization"))
        tok = str(reg.get("token") or hdr_tok or "").strip()
        if not _check_node_token(tok):
            _record_audit("node_auth_failed", node=str(reg.get("name") or reg.get("node_id") or "?"))
            await ws.close(code=4003, reason="Invalid HUB_NODE_TOKEN")
            return
        node_id = str(reg.get("node_id") or uuid.uuid4().hex[:8]).strip()
        name = str(reg.get("name") or node_id).strip()
        os_name = str(reg.get("os") or "unknown").strip()
        models = reg.get("models") if isinstance(reg.get("models"), list) else []
        gpu = reg.get("gpu") if isinstance(reg.get("gpu"), dict) else None

        node = ConnectedNode(node_id=node_id, name=name, os_name=os_name, ws=ws, models=models, gpu=gpu)
        _nodes[node_id] = node
        _record_audit("node_connected", node=name, node_id=node_id, os=os_name, models=len(models))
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
            elif mtype in ("infer_chunk", "infer_result", "infer_done", "infer_error"):
                req_id = str(msg.get("req_id") or "")
                q = _pending.get(req_id)
                if q is not None:
                    await q.put(msg)
    except (WebSocketDisconnect, asyncio.TimeoutError):
        pass
    except Exception:
        pass
    finally:
        if node is not None and _nodes.get(node.node_id) is node:
            del _nodes[node.node_id]
            _record_audit("node_disconnected", node=node.name, node_id=node.node_id)
            # Desbloquear cualquier petición pendiente de ese nodo
            for req_id, q in list(_pending.items()):
                try:
                    q.put_nowait({"type": "infer_error", "req_id": req_id, "error": f"Node '{node.name}' disconnected"})
                except Exception:
                    pass
