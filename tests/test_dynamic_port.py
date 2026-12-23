"""Tests for dynamic loopback port fallback, endpoint.json discovery, and PS port pool."""

from __future__ import annotations

import json
import socket
import stat
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from palantir_mcp import bridge, ps_bridge_server
from palantir_mcp._compat import IS_WINDOWS


def _occupy_loopback_port() -> tuple[socket.socket, int]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(5)
    return sock, int(sock.getsockname()[1])


def test_bind_loopback_socket_falls_back_when_preferred_port_occupied():
    blocker, busy_port = _occupy_loopback_port()
    try:
        sock, actual_port = bridge.bind_loopback_socket(busy_port, allow_fallback=True)
        try:
            assert actual_port != busy_port
            assert 1 <= actual_port <= 65535
            assert sock.getsockname() == ("127.0.0.1", actual_port)
        finally:
            sock.close()

        with pytest.raises(OSError):
            bridge.bind_loopback_socket(busy_port, allow_fallback=False)
    finally:
        blocker.close()


def test_endpoint_file_roundtrip_strict_validation_and_epoch_cleanup(tmp_path: Path):
    state_dir = tmp_path / "bridge-state"
    path = bridge.write_endpoint_file(state_dir, port=54321, epoch="epoch-a", pid=4242)
    assert path.is_file()
    if not IS_WINDOWS:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600

    loaded = bridge.read_endpoint_file(state_dir)
    assert loaded is not None
    assert loaded["protocol"] == 1
    assert loaded["host"] == "127.0.0.1"
    assert loaded["port"] == 54321
    assert loaded["pid"] == 4242
    assert loaded["epoch"] == "epoch-a"

    # Mismatched epoch must NOT remove endpoint.json.
    bridge.cleanup_endpoint_file(state_dir, epoch="other-epoch")
    assert path.exists()

    # Matching epoch removes endpoint.json cleanly.
    bridge.cleanup_endpoint_file(state_dir, epoch="epoch-a")
    assert not path.exists()


@pytest.mark.parametrize(
    "bad_payload",
    [
        {"protocol": 2, "host": "127.0.0.1", "port": 8766, "pid": 1, "epoch": "e"},
        {"protocol": 1, "host": "0.0.0.0", "port": 8766, "pid": 1, "epoch": "e"},
        {"protocol": 1, "host": "127.0.0.1", "port": 0, "pid": 1, "epoch": "e"},
        {"protocol": 1, "host": "127.0.0.1", "port": 70000, "pid": 1, "epoch": "e"},
        {"protocol": 1, "host": "127.0.0.1", "port": 8766, "pid": 0, "epoch": "e"},
        {"protocol": 1, "host": "127.0.0.1", "port": 8766, "pid": 1, "epoch": "   "},
    ],
)
def test_read_endpoint_file_rejects_invalid_records(tmp_path: Path, bad_payload: dict):
    state_dir = tmp_path / "bad-state"
    state_dir.mkdir(mode=0o700)
    (state_dir / bridge.ENDPOINT_FILENAME).write_text(json.dumps(bad_payload), encoding="utf-8")
    assert bridge.read_endpoint_file(state_dir) is None


def test_bridge_lifespan_publishes_and_cleans_endpoint_json(tmp_path: Path):
    state_dir = tmp_path / "live-state"
    dynamic_port = 51876
    app = bridge.create_app(state_dir=state_dir, port=dynamic_port, write_endpoint=True)
    with TestClient(
        app, base_url=f"http://127.0.0.1:{dynamic_port}", client=("127.0.0.1", 50000)
    ) as client:
        ep = bridge.read_endpoint_file(state_dir)
        assert ep is not None
        assert ep["port"] == dynamic_port
        assert ep["host"] == "127.0.0.1"
        resp = client.post(
            "/bridge/call",
            json={"action": "status"},
            headers={"X-Palantir-Client": "mcp"},
        )
        assert resp.status_code == 200
        assert resp.json()["ok"] is True
    # Cleaned up on graceful shutdown.
    assert bridge.read_endpoint_file(state_dir) is None


def test_ps_bridge_start_server_with_fallback_skips_occupied_port(tmp_path: Path):
    blocker, busy_port = _occupy_loopback_port()
    try:
        httpd, _service, actual_port = ps_bridge_server.start_server_with_fallback(
            preferred_port=busy_port,
            state_dir=tmp_path / "ps-state",
            allow_fallback=True,
        )
        try:
            assert actual_port != busy_port
            assert actual_port in ps_bridge_server.PS_BRIDGE_PORT_POOL
        finally:
            httpd.server_close()
    finally:
        blocker.close()
