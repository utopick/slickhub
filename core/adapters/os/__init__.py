from __future__ import annotations

import sys

from core.ports.os_port import OSAdapter

from .darwin import DarwinAdapter
from .linux import LinuxAdapter
from .windows import WindowsAdapter


def get_os_adapter() -> OSAdapter:
    """Return the concrete OSAdapter implementation for the current platform."""
    if sys.platform == "darwin":
        return DarwinAdapter()
    if sys.platform == "win32":
        return WindowsAdapter()
    return LinuxAdapter()


__all__ = ["OSAdapter", "DarwinAdapter", "WindowsAdapter", "LinuxAdapter", "get_os_adapter"]
