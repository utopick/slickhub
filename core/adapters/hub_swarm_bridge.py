"""Hexagonal bridge connecting SwarmCatalogPort & AgentSyncPort to SlickHub runtime."""
from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable

import httpx

import swarm
from core.domain.swarm_mcp import (
    build_swarm_catalog_snapshot,
    compute_swarm_topology_signature,
)


class HubSwarmBridge:
    """Implements SwarmCatalogPort and AgentSyncPort without bloating server.py."""

    def __init__(
        self,
        *,
        get_online_endpoints: Callable[[], Awaitable[list[dict[str, Any]]]],
        sync_pi_fn: Callable[[], Awaitable[Any]],
        sync_hermes_fn: Callable[[], Awaitable[Any]],
        is_pi_proxy_synced: Callable[[], bool],
        is_hermes_proxy_synced: Callable[[], bool],
        hub_port: int | None = None,
    ) -> None:
        self._get_online_endpoints = get_online_endpoints
        self._sync_pi_fn = sync_pi_fn
        self._sync_hermes_fn = sync_hermes_fn
        self._is_pi_proxy_synced = is_pi_proxy_synced
        self._is_hermes_proxy_synced = is_hermes_proxy_synced
        self._hub_port = int(hub_port or swarm.HUB_PORT)

    async def _probe_all(self) -> tuple[list[dict[str, Any]], list[tuple[dict[str, Any], dict[str, Any]]]]:
        peers = swarm.list_peers()
        local_eps, live_results = await asyncio.gather(
            self._get_online_endpoints(),
            asyncio.gather(*(swarm.peer_live(p) for p in peers)),
        )
        return local_eps, list(zip(peers, live_results))

    async def get_catalog_snapshot(self, *, include_offline: bool = False) -> dict[str, Any]:
        local_eps, peers_live = await self._probe_all()
        return build_swarm_catalog_snapshot(
            self_node=swarm.self_info(),
            local_endpoints=local_eps,
            peers_live=peers_live,
            include_offline=include_offline,
        )

    async def ask_model(
        self,
        *,
        model: str,
        prompt: str,
        system: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> dict[str, Any]:
        messages: list[dict[str, Any]] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})

        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": False,
        }
        if temperature is not None:
            payload["temperature"] = temperature
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens

        url = f"http://127.0.0.1:{self._hub_port}/v1/chat/completions"
        async with httpx.AsyncClient(timeout=httpx.Timeout(connect=5.0, read=300.0, write=30.0, pool=10.0)) as client:
            resp = await client.post(url, json=payload)
            if resp.status_code >= 400:
                raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:300]}")
            data = resp.json()

        choices = data.get("choices") or []
        content = ""
        if choices and isinstance(choices[0], dict):
            msg = choices[0].get("message") or {}
            content = str(msg.get("content") or "")
        return {
            "model": data.get("model") or model,
            "content": content,
            "usage": data.get("usage"),
        }

    async def current_topology_signature(self) -> str:
        local_eps, peers_live = await self._probe_all()
        return compute_swarm_topology_signature(
            local_endpoints=local_eps,
            peers_live=peers_live,
        )

    async def sync_active_agents(self) -> dict[str, Any]:
        synced: list[str] = []
        if self._is_pi_proxy_synced():
            try:
                await self._sync_pi_fn()
                synced.append("pi")
            except Exception:
                pass
        if self._is_hermes_proxy_synced():
            try:
                await self._sync_hermes_fn()
                synced.append("hermes")
            except Exception:
                pass
        return {"synced": synced}
