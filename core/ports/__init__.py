"""Port contracts (Protocols) decoupling core domain logic from adapters."""
from __future__ import annotations

from typing import Any, Protocol


class HardwareProbePort(Protocol):
    def get_hardware_profile(self) -> dict[str, Any]:
        """Return detected gpu_name, gpu_arch, vram_gb, ram_gb, disk_mb_s, disk_tier."""
        ...


class EngineManagerPort(Protocol):
    def list_engines(self) -> list[dict[str, Any]]:
        """Return installed/running status and architecture compatibility per engine."""
        ...

    def start_engine(self, engine_id: str) -> dict[str, Any]:
        ...

    def stop_engine(self, engine_id: str) -> dict[str, Any]:
        ...


class ChatProxyPort(Protocol):
    async def forward_completion(self, body: dict[str, Any], *, no_think: bool = False) -> Any:
        """Forward an OpenAI-compatible /v1/chat/completions request with anti-loop guards."""
        ...


class DownloadPort(Protocol):
    def start_download(self, req: dict[str, Any]) -> dict[str, Any]:
        ...

    def choose_source(self, dl_id: str, choice: str) -> dict[str, Any]:
        """Switch a stale torrent download between 'torrent' and 'http'."""
        ...
