"""Port contracts (Protocols) for Swarm MCP and dynamic agent synchronization."""
from __future__ import annotations

from typing import Any, Protocol


class SwarmCatalogPort(Protocol):
    async def get_catalog_snapshot(self, *, include_offline: bool = False) -> dict[str, Any]:
        """Return live self + paired peer models in normalized swarm format."""
        ...

    async def ask_model(
        self,
        *,
        model: str,
        prompt: str,
        system: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> dict[str, Any]:
        """Execute a chat completion against a local or peer-routed model."""
        ...


class AgentSyncPort(Protocol):
    async def current_topology_signature(self) -> str:
        """Return deterministic signature of currently reachable swarm models."""
        ...

    async def sync_active_agents(self) -> dict[str, Any]:
        """Re-sync agents (Pi / Hermes) that are configured to use the Hub proxy."""
        ...
