from __future__ import annotations

from pathlib import Path
from typing import Any, Protocol


class OSAdapter(Protocol):
    """Port for OS-specific operations (hub lifecycle, folder picker, power, GPU fallback)."""

    name: str

    def is_apple_silicon(self) -> bool:
        ...

    def pick_folder(self, initial_dir: str = "", title: str = "Seleccionar carpeta") -> dict[str, Any]:
        ...

    def restart_hub(self, pid: int, port: int, base_dir: Path, python_exe: str, host: str = "127.0.0.1") -> dict[str, Any]:
        ...

    def shutdown(self, delay_s: int = 10) -> dict[str, Any]:
        ...

    def reboot(self, delay_s: int = 10) -> dict[str, Any]:
        ...

    def cancel_power(self) -> dict[str, Any]:
        ...

    def sleep(self) -> dict[str, Any]:
        ...

    def sample_gpu(self) -> dict[str, Any] | None:
        ...
