"""FastAPI inbound adapter for MCP StreamableHTTP (/mcp)."""
from __future__ import annotations

import json
import secrets
from typing import Any, Callable

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from core.domain.swarm_mcp import (
    MCP_PROTOCOL_VERSION,
    SERVER_INFO,
    SWARM_TOOLS,
    build_initialize_result,
    build_review_request,
    jsonrpc_error,
    jsonrpc_result,
    mcp_text_result,
)
from core.ports.swarm_mcp_port import SwarmCatalogPort


async def _dispatch_single_rpc(
    msg: Any,
    catalog: SwarmCatalogPort,
) -> dict[str, Any] | None:
    """Process one JSON-RPC 2.0 message; return None for notifications."""
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
        req_id = msg.get("id") if isinstance(msg, dict) else None
        return jsonrpc_error(req_id, -32600, "Invalid JSON-RPC 2.0 request")

    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

    # Notifications have no 'id' (e.g. notifications/initialized, notifications/cancelled)
    if req_id is None:
        return None

    if not isinstance(method, str) or not method:
        return jsonrpc_error(req_id, -32600, "Missing method")

    if method == "initialize":
        req_ver = params.get("protocolVersion")
        return jsonrpc_result(req_id, build_initialize_result(req_ver if isinstance(req_ver, str) else None))

    if method == "ping":
        return jsonrpc_result(req_id, {})

    if method == "tools/list":
        return jsonrpc_result(req_id, {"tools": SWARM_TOOLS})

    if method == "tools/call":
        name = str(params.get("name") or "").strip()
        args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        if name == "swarm_list_models":
            include_offline = bool(args.get("include_offline", False))
            snapshot = await catalog.get_catalog_snapshot(include_offline=include_offline)
            return jsonrpc_result(
                req_id,
                mcp_text_result(json.dumps(snapshot, indent=2, ensure_ascii=False)),
            )

        if name == "swarm_review":
            try:
                request = build_review_request(args)
                reply = await catalog.ask_model(**request)
                return jsonrpc_result(req_id, mcp_text_result(json.dumps({
                    "role": "reviewer", "advisory_only": True, "review": reply,
                }, ensure_ascii=False)))
            except Exception as exc:
                return jsonrpc_result(req_id, mcp_text_result(f"Review failed: {exc}", is_error=True))

        if name == "swarm_ask":
            model = str(args.get("model") or "").strip()
            prompt = str(args.get("prompt") or "").strip()
            if not model or not prompt:
                return jsonrpc_result(
                    req_id,
                    mcp_text_result("Both 'model' and 'prompt' are required.", is_error=True),
                )
            system = args.get("system")
            temperature = args.get("temperature")
            max_tokens = args.get("max_tokens")
            try:
                reply = await catalog.ask_model(
                    model=model,
                    prompt=prompt,
                    system=str(system) if system is not None else None,
                    temperature=float(temperature) if temperature is not None else None,
                    max_tokens=int(max_tokens) if max_tokens is not None else None,
                )
                return jsonrpc_result(
                    req_id,
                    mcp_text_result(json.dumps(reply, indent=2, ensure_ascii=False)),
                )
            except Exception as exc:
                return jsonrpc_result(
                    req_id,
                    mcp_text_result(f"Swarm call failed: {exc}", is_error=True),
                )

        return jsonrpc_error(req_id, -32601, f"Unknown tool: {name}")

    return jsonrpc_error(req_id, -32601, f"Method not found: {method}")


def create_mcp_router(
    catalog: SwarmCatalogPort,
    is_allowed: Callable[[Request], bool],
) -> APIRouter:
    """Create a FastAPI router exposing /mcp (StreamableHTTP JSON-RPC 2.0)."""
    router = APIRouter()

    @router.get("/mcp")
    async def mcp_info(req: Request) -> JSONResponse:
        if not is_allowed(req):
            raise HTTPException(status_code=403, detail="Token de peer requerido fuera de localhost.")
        return JSONResponse(
            {
                "name": SERVER_INFO["name"],
                "version": SERVER_INFO["version"],
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "transport": "streamable-http",
                "tools": [t["name"] for t in SWARM_TOOLS],
            }
        )

    @router.post("/mcp")
    async def mcp_endpoint(req: Request) -> Response:
        if not is_allowed(req):
            raise HTTPException(status_code=403, detail="Token de peer requerido fuera de localhost.")
        try:
            body = await req.json()
        except Exception:
            return JSONResponse(jsonrpc_error(None, -32700, "Parse error"), status_code=400)

        headers: dict[str, str] = {}
        if isinstance(body, dict) and body.get("method") == "initialize":
            headers["Mcp-Session-Id"] = secrets.token_hex(16)
        elif req.headers.get("mcp-session-id"):
            headers["Mcp-Session-Id"] = req.headers["mcp-session-id"]

        if isinstance(body, list):
            if not body:
                return JSONResponse(jsonrpc_error(None, -32600, "Empty batch"), status_code=400)
            results = []
            for item in body:
                res = await _dispatch_single_rpc(item, catalog)
                if res is not None:
                    results.append(res)
            if not results:
                return Response(status_code=202, headers=headers)
            return JSONResponse(results, headers=headers)

        res = await _dispatch_single_rpc(body, catalog)
        if res is None:
            return Response(status_code=202, headers=headers)
        return JSONResponse(res, headers=headers)

    return router
