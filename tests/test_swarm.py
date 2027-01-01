"""Chequeos rápidos del módulo swarm. Run: python tests/test_swarm.py"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import swarm


def _force_expire(p: swarm.Pairing) -> None:
    with p._lock:
        if p._state:
            p._state.expires_at = time.time() - 1


def test_rotation_and_window_reset() -> None:
    p = swarm.Pairing()
    s1 = p.snapshot()
    assert len(s1["code"]) == 4 and s1["code"].isdigit()
    assert s1["expires_in_s"] <= swarm.PIN_TTL_SECONDS
    wrong = "9999" if s1["code"] != "9999" else "8888"
    for _ in range(3):
        p.attempt(wrong)  # acumula fallos sin tocar el código actual
    _force_expire(p)
    s2 = p.snapshot()
    assert s2["window_id"] == s1["window_id"] + 1
    assert s2["failed_attempts"] == 0 and s2["locked"] is False


def test_lockout_after_5_failures() -> None:
    p = swarm.Pairing()
    code = p.snapshot()["code"]
    wrong = "0000" if code != "0000" else "1111"
    for i in range(4):
        st, body = p.attempt(wrong)
        assert st == 403 and body["attempts_left"] == 4 - i
    st, body = p.attempt(wrong)  # 5º fallo -> locked
    assert st == 429 and body["locked"] is True
    st, body = p.attempt(code)  # incluso el código correcto está bloqueado
    assert st == 429
    _force_expire(p)
    st, _ = p.attempt(p.snapshot()["code"])  # ventana nueva: funciona
    assert st == 200


def test_single_use_and_token() -> None:
    p = swarm.Pairing()
    code = p.snapshot()["code"]
    st, body = p.attempt(code)
    assert st == 200 and len(body["token"]) == 64
    st2, _ = p.attempt(code)  # el código ya rotó: no reutilizable
    assert st2 != 200


def test_invalid_codes_count_as_failures() -> None:
    p = swarm.Pairing()
    for bad in ("", "123", "12345", "abcd"):
        st, body = p.attempt(bad)
        assert st == 403 and not body["ok"]
    assert p.snapshot()["failed_attempts"] == 4


def test_peers_persistence(tmp_path=None) -> None:
    import pathlib
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        swarm.PEERS_PATH = pathlib.Path(td) / "swarm_peers.json"
        me1 = swarm.self_info()
        assert len(me1["id"]) == 8
        me2 = swarm.self_info()
        assert me1["id"] == me2["id"]  # id persistente entre lecturas
        swarm.add_peer({"id": "p1", "name": "mac", "os": "macos", "base_url": "http://x:8000", "token": "t0", "paired_at": 0.0, "enabled": True})
        swarm.add_peer({"id": "p1", "name": "mac2", "os": "macos", "base_url": "http://y:8000", "token": "t1", "paired_at": 0.0, "enabled": True})
        peers = swarm.list_peers()
        assert len(peers) == 1 and peers[0]["name"] == "mac2"  # re-emparejar reemplaza
        assert swarm.verify_token("t1") and not swarm.verify_token("t2")
        assert swarm.remove_peer("p1") is True and swarm.remove_peer("p1") is False


def test_beacon_parsing() -> None:
    swarm._discovered.clear()
    pkt = b'{"type":"local-ai-hub-beacon","id":"abc","name":"mac","os":"macos","port":8000,"ver":1}'
    assert swarm._handle_beacon(pkt, ("10.0.0.5", 51234), "selfid") is not None
    assert swarm._handle_beacon(pkt, ("10.0.0.5", 51234), "abc") is None  # propio: ignorado
    assert swarm._handle_beacon(b"garbage", ("10.0.0.5", 1), "selfid") is None
    swarm._discovered["old"] = {"id": "old", "name": "x", "os": "", "port": 1, "base_url": "", "last_seen": time.time() - 99}
    assert all(d["id"] != "old" for d in swarm.discovered_peers())  # caduca a los 25 s


def test_split_peer_prefix() -> None:
    peers = [{"id": "p1", "name": "mac"}, {"id": "p2", "name": "mac studio"}]
    assert swarm.split_peer_prefix("mac/qwen4", peers)[1] == "qwen4"
    peer, real = swarm.split_peer_prefix("mac/qwen4", peers)
    assert peer is not None and peer["id"] == "p1"
    # sin peer con ese nombre: el modelo pasa intacto (p.ej. "org/modelo")
    assert swarm.split_peer_prefix("org/modelo", peers) == (None, "org/modelo")
    assert swarm.split_peer_prefix("qwen4", peers) == (None, "qwen4")


def test_wol_and_update_peer() -> None:
    import pathlib
    import tempfile
    from unittest.mock import MagicMock, patch

    assert swarm.normalize_mac("aa-bb-cc-dd-ee-ff") == "AA:BB:CC:DD:EE:FF"
    pkt = swarm.build_magic_packet("aa:bb:cc:dd:ee:ff")
    assert len(pkt) == 102
    assert pkt[:6] == b"\xff" * 6
    assert pkt[6:12] == bytes.fromhex("aabbccddeeff")
    assert pkt[6:] == bytes.fromhex("aabbccddeeff") * 16

    try:
        swarm.normalize_mac("bad-mac")
        raise AssertionError("Expected ValueError for invalid MAC")
    except ValueError:
        pass

    fake_sock = MagicMock()
    fake_sock.__enter__.return_value = fake_sock
    with patch.object(swarm.socket, "socket", return_value=fake_sock):
        res = swarm.send_wol("aa-bb-cc-dd-ee-ff", broadcast="192.168.1.255", port=9)
    assert res["ok"] is True and res["mac"] == "AA:BB:CC:DD:EE:FF" and res["bytes"] == 102
    fake_sock.sendto.assert_called_once_with(pkt, ("192.168.1.255", 9))

    with tempfile.TemporaryDirectory() as td:
        swarm.PEERS_PATH = pathlib.Path(td) / "swarm_peers.json"
        swarm.add_peer({"id": "m4", "name": "mac-mini-1", "os": "macos", "base_url": "http://192.168.1.20:8765", "token": "tok"})
        updated = swarm.update_peer("m4", {"mac": "AA:BB:CC:DD:EE:FF"})
        assert updated is not None and updated["mac"] == "AA:BB:CC:DD:EE:FF"
        assert swarm.list_peers()[0]["mac"] == "AA:BB:CC:DD:EE:FF"
        assert swarm.update_peer("nonexistent", {"mac": "00:11:22:33:44:55"}) is None


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok  {name}")
    print("swarm: todos los chequeos pasan")