"""Swarm LAN: emparejamiento por PIN, descubrimiento UDP y registro de peers.

Sin brokers externos: los nodos se descubren con un
beacon UDP broadcast en el puerto 47831 y se emparejan con un código de 4
cifras que rota cada 10 s (máx. 5 fallos por ventana).

# ponytail: sin zeroconf/mDNS (el beacon UDP ya da nombre+IP:puerto en LAN);
# añadir `zeroconf` solo si hiciera falta resolución .local.
"""
from __future__ import annotations

import asyncio
import json
import os
import platform
import re
import secrets
import socket
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("HUB_DATA_DIR") or BASE_DIR).expanduser()
PEERS_PATH = DATA_DIR / "config" / "swarm_peers.json"

PIN_TTL_SECONDS = 10
MAX_FAILED_ATTEMPTS = 5
BEACON_PORT = 47831
BEACON_INTERVAL_S = 5
PEER_EXPIRE_S = 25
INFO_CACHE_S = 5
HUB_PORT = int(os.environ.get("HUB_PORT") or 8765)


def _os_name() -> str:
    return {"Windows": "windows", "Darwin": "macos"}.get(platform.system(), "linux")


def is_local_host(host: str | None) -> bool:
    return (host or "") in ("127.0.0.1", "::1", "localhost")


def lan_base_url(port: int = HUB_PORT) -> str:
    """IP LAN de este nodo (truco del UDP connect: no envía ningún paquete)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return f"http://{s.getsockname()[0]}:{port}"
    except OSError:
        return f"http://127.0.0.1:{port}"
    finally:
        s.close()


# ---------------------------------------------------------------------------
# Persistencia (swarm_peers.json)
# ---------------------------------------------------------------------------

_store_lock = threading.Lock()


def _read_store() -> dict[str, Any]:
    try:
        data = json.loads(PEERS_PATH.read_text(encoding="utf-8"))
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    self_ = data.get("self")
    if not isinstance(self_, dict) or not self_.get("id"):
        self_ = {"id": uuid.uuid4().hex[:8], "name": socket.gethostname().lower(), "os": _os_name()}
        data["self"] = self_
    if not isinstance(data.get("peers"), list):
        data["peers"] = []
    return data


def _write_store(data: dict[str, Any]) -> None:
    PEERS_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = PEERS_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(PEERS_PATH)


def self_info() -> dict[str, Any]:
    with _store_lock:
        data = _read_store()
        if not PEERS_PATH.exists():
            _write_store(data)  # persiste el id generado en el primer arranque
        return dict(data["self"])


def list_peers() -> list[dict[str, Any]]:
    with _store_lock:
        return [dict(p) for p in _read_store().get("peers", [])]


def add_peer(peer: dict[str, Any]) -> None:
    with _store_lock:
        data = _read_store()
        data["peers"] = [p for p in data.get("peers", []) if p.get("id") != peer.get("id")]
        data["peers"].append(peer)
        _write_store(data)


def remove_peer(peer_id: str) -> bool:
    with _store_lock:
        data = _read_store()
        peers = data.get("peers", [])
        kept = [p for p in peers if p.get("id") != peer_id]
        if len(kept) == len(peers):
            return False
        data["peers"] = kept
        _write_store(data)
        return True


def update_peer(peer_id: str, fields: dict[str, Any]) -> dict[str, Any] | None:
    """Merge non-sensitive fields (e.g. mac, enabled) into an existing peer record."""
    with _store_lock:
        data = _read_store()
        for p in data.get("peers", []):
            if p.get("id") == peer_id:
                p.update(fields)
                _write_store(data)
                return dict(p)
        return None


def normalize_mac(mac: str) -> str:
    """Validate and normalize a MAC address into XX:XX:XX:XX:XX:XX format."""
    cleaned = re.sub(r"[^0-9A-Fa-f]", "", str(mac or ""))
    if len(cleaned) != 12:
        raise ValueError(f"MAC inválida: {mac!r} (se esperaban 12 dígitos hexadecimales)")
    return ":".join(cleaned[i : i + 2].upper() for i in range(0, 12, 2))


def build_magic_packet(mac: str) -> bytes:
    """Build a standard 102-byte Wake-on-LAN magic packet."""
    norm = normalize_mac(mac)
    mac_bytes = bytes.fromhex(norm.replace(":", ""))
    return b"\xff" * 6 + mac_bytes * 16


def send_wol(mac: str, broadcast: str = "255.255.255.255", port: int = 9) -> dict[str, Any]:
    """Send a Wake-on-LAN UDP magic packet (cross-platform: Windows, macOS, Linux)."""
    norm = normalize_mac(mac)
    packet = build_magic_packet(norm)
    target = (broadcast or "255.255.255.255").strip()
    udp_port = int(port or 9)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.sendto(packet, (target, udp_port))
    return {"ok": True, "mac": norm, "broadcast": target, "port": udp_port, "bytes": len(packet)}


def get_local_mac() -> str | None:
    """Best-effort detection of the primary physical LAN MAC address."""
    try:
        import psutil
        addrs = psutil.net_if_addrs()
        stats = psutil.net_if_stats()
        candidates: list[tuple[int, str]] = []
        for ifname, addr_list in addrs.items():
            low = ifname.lower()
            if any(skip in low for skip in ("loopback", "lo", "awdl", "llw", "utun", "tun", "tap", "docker", "veth", "br-")):
                continue
            st = stats.get(ifname)
            if st and not st.isup:
                continue
            for a in addr_list:
                if getattr(a, "family", None) == getattr(psutil, "AF_LINK", -1) or str(getattr(a, "family", "")).endswith("AF_PACKET") or str(getattr(a, "family", "")).endswith("AF_LINK"):
                    raw = str(a.address or "").strip()
                    try:
                        norm = normalize_mac(raw)
                    except ValueError:
                        continue
                    if norm in ("00:00:00:00:00:00", "FF:FF:FF:FF:FF:FF"):
                        continue
                    # Prefer wired Ethernet names (en0, eth0, ethernet)
                    prio = 0 if any(k in low for k in ("ethernet", "eth", "en0", "eno", "enp")) else 1
                    candidates.append((prio, norm))
        if candidates:
            candidates.sort(key=lambda x: x[0])
            return candidates[0][1]
    except Exception:
        pass
    try:
        node = uuid.getnode()
        if (node >> 40) & 1:
            return None  # multicast/random fallback MAC
        return normalize_mac(f"{node:012x}")
    except Exception:
        return None


def verify_token(token: str) -> bool:
    if not token:
        return False
    return any(secrets.compare_digest(token, str(p.get("token") or "")) for p in list_peers())


def split_peer_prefix(model: str, peers: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, str]:
    """'mac/qwen4' -> (peer, 'qwen4'). Sin peer con ese nombre -> (None, model)."""
    for p in peers:
        name = str(p.get("name") or "")
        if name and model.startswith(name + "/"):
            return p, model[len(name) + 1:]
    return None, model


# ---------------------------------------------------------------------------
# Emparejamiento: PIN de 4 cifras, rotación 10 s, máx. 5 fallos por ventana
# ---------------------------------------------------------------------------

@dataclass
class PairingState:
    code: str
    window_id: int = 0
    expires_at: float = 0.0
    failed_attempts: int = 0
    locked: bool = False


class Pairing:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._state: PairingState | None = None

    def _fresh(self, now: float, window_id: int) -> PairingState:
        return PairingState(code=f"{secrets.randbelow(10000):04d}", window_id=window_id,
                            expires_at=now + PIN_TTL_SECONDS)

    def _current(self, now: float) -> PairingState:
        s = self._state
        if s is None or now >= s.expires_at:
            self._state = self._fresh(now, (s.window_id + 1) if s else 0)
        return self._state

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            now = time.time()
            s = self._current(now)
            return {"code": s.code, "window_id": s.window_id,
                    "expires_in_s": round(max(0.0, s.expires_at - now), 1),
                    "failed_attempts": s.failed_attempts, "max_attempts": MAX_FAILED_ATTEMPTS,
                    "locked": s.locked}

    def rotate(self) -> dict[str, Any]:
        with self._lock:
            self._state = None
            return self.snapshot()

    def attempt(self, code: str | None) -> tuple[int, dict[str, Any]]:
        """Devuelve (http_status, payload). Un código inválido cuenta como fallo."""
        with self._lock:
            now = time.time()
            s = self._current(now)
            retry = {"retry_after_s": max(0.1, round(s.expires_at - now, 1))}
            if s.locked:
                return 429, {"ok": False, "error": "Demasiados intentos fallidos. Espera al siguiente código.",
                             "attempts_left": 0, **retry}
            valid_fmt = isinstance(code, str) and re.fullmatch(r"\d{4}", code) is not None
            if not valid_fmt or not secrets.compare_digest(code, s.code):  # type: ignore[arg-type]
                s.failed_attempts += 1
                s.locked = s.failed_attempts >= MAX_FAILED_ATTEMPTS
                return (429 if s.locked else 403), {
                    "ok": False,
                    "error": "Código incorrecto" if valid_fmt else "Código inválido (se esperaban 4 dígitos).",
                    "attempts_left": max(0, MAX_FAILED_ATTEMPTS - s.failed_attempts),
                    "locked": s.locked, **retry}
            # Éxito: rotar ya el código (uso único) e emitir token compartido.
            self._state = self._fresh(now, s.window_id + 1)
            return 200, {"ok": True, "token": secrets.token_hex(32)}


pairing = Pairing()


# ---------------------------------------------------------------------------
# Descubrimiento: beacon UDP broadcast (:47831)
# ---------------------------------------------------------------------------

_discovered: dict[str, dict[str, Any]] = {}


def _handle_beacon(raw: bytes, addr: tuple[str, int], self_id: str) -> dict[str, Any] | None:
    try:
        pkt = json.loads(raw.decode("utf-8"))
    except Exception:
        return None
    if not isinstance(pkt, dict) or pkt.get("type") != "local-ai-hub-beacon" or pkt.get("ver") != 1:
        return None
    pid = str(pkt.get("id") or "")
    if not pid or pid == self_id:
        return None
    entry = {"id": pid, "name": str(pkt.get("name") or pid), "os": str(pkt.get("os") or ""),
             "port": pkt.get("port"), "base_url": f"http://{addr[0]}:{pkt.get('port')}",
             "last_seen": time.time()}
    _discovered[pid] = entry
    return entry


def discovered_peers() -> list[dict[str, Any]]:
    now = time.time()
    paired_ids = {str(p.get("id")) for p in list_peers()}
    return sorted((p for p in _discovered.values()
                  if now - p["last_seen"] <= PEER_EXPIRE_S and str(p["id"]) not in paired_ids),
                  key=lambda p: p["name"])


async def beacon_main() -> None:
    """Emite un beacon cada BEACON_INTERVAL_S y recoge los de otros nodos."""
    me = self_info()
    msg = json.dumps({"type": "local-ai-hub-beacon", "id": me["id"], "name": me["name"],
                      "os": me["os"], "port": HUB_PORT, "ver": 1}).encode()
    tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    tx.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    rx: socket.socket | None = None
    try:
        rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        rx.bind(("0.0.0.0", BEACON_PORT))
        rx.setblocking(False)
    except OSError:
        if rx is not None:
            rx.close()
            rx = None
    try:
        while True:
            try:
                tx.sendto(msg, ("255.255.255.255", BEACON_PORT))
            except OSError:
                pass
            if rx is not None:
                for _ in range(64):
                    try:
                        data, addr = rx.recvfrom(2048)
                    except (BlockingIOError, OSError):
                        break
                    _handle_beacon(data, addr, me["id"])
            await asyncio.sleep(BEACON_INTERVAL_S)
    finally:
        tx.close()
        if rx is not None:
            rx.close()


# ---------------------------------------------------------------------------
# Estado en vivo de peers emparejados (cache 5 s, timeout 2 s por peer)
# ---------------------------------------------------------------------------

_live_cache: dict[str, tuple[float, dict[str, Any]]] = {}


async def peer_live(peer: dict[str, Any]) -> dict[str, Any]:
    pid = str(peer.get("id") or "")
    now = time.time()
    hit = _live_cache.get(pid)
    if hit and now - hit[0] < INFO_CACHE_S:
        return hit[1]
    out: dict[str, Any] = {"online": False, "latency_ms": None, "models": [], "gpu": None}
    try:
        t0 = time.perf_counter()
        async with httpx.AsyncClient(timeout=2.0) as client:
            r = await client.get(str(peer.get("base_url", "")).rstrip("/") + "/api/swarm/info",
                                 headers={"Authorization": f"Bearer {peer.get('token') or ''}"})
        if r.status_code == 200:
            d = r.json()
            mac = d.get("mac")
            out = {"online": True, "latency_ms": round((time.perf_counter() - t0) * 1000),
                   "models": d.get("models") or [], "gpu": d.get("gpu"),
                   "mac": mac, "allow_remote_control": bool(d.get("allow_remote_control", False))}
            if mac and not peer.get("mac"):
                try:
                    update_peer(pid, {"mac": normalize_mac(mac)})
                except Exception:
                    pass
    except Exception:
        pass
    _live_cache[pid] = (now, out)
    return out