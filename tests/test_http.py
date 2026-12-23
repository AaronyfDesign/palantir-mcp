"""HTTP transport security & Streamable MCP surface tests (pure local, zero /model routes)."""

import json
import logging
import socket
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import httpx
import mcp.shared.session
import pytest
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from palantir_mcp import server as server_module
from palantir_mcp import transport
from palantir_mcp.settings import Level, Settings

EXPECTED_TOOLS = {
    "image", "xmp", "catalog", "config", "develop", "workbench",
    "mask", "lr_ops", "photoshop", "nx_studio",
}


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def records(log_dir: Path) -> list[dict]:
    return [
        json.loads(line)
        for path in log_dir.glob("*.jsonl")
        for line in path.read_text(encoding="utf-8").splitlines()
    ]


@pytest.fixture(autouse=True)
def offline_exiftool(monkeypatch):
    monkeypatch.setattr(server_module.ExifTool, "version", lambda self: "offline-test")


@pytest.fixture
def media(tmp_path):
    root = tmp_path.resolve() / "photos"
    root.mkdir()
    photo = root / "sample.nef"
    photo.write_bytes(b"RAW-PLACEHOLDER")
    sidecar = photo.with_suffix(".xmp")
    sidecar.write_text(
        '<x:xmpmeta xmlns:x="adobe:ns:meta/" '
        'xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" '
        'xmlns:crs="http://ns.adobe.com/camera-raw-settings/1.0/">'
        '<rdf:RDF><rdf:Description crs:Exposure2012="+0.50" crs:Contrast2012="10"/>'
        "</rdf:RDF></x:xmpmeta>",
        encoding="utf-8",
    )
    return root, photo, sidecar


@asynccontextmanager
async def live_http_server(tmp_path: Path, media_root: Path, level: Level = Level.READ):
    port = free_port()
    settings = Settings(
        level=level,
        transport="http",
        port=port,
        allow_roots=(media_root,),
        log_dir=tmp_path / "audit",
        exiftool=str(tmp_path / "no-exiftool"),
        auto_reread=False,
        bridge_port=1,
    )
    mcp_server = server_module.create_server(settings)
    app = mcp_server.streamable_http_app()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    uv = uvicorn.Server(config)
    uv.install_signal_handlers = lambda: None
    async with anyio.create_task_group() as tg:
        tg.start_soon(uv.serve)
        for _ in range(100):
            if uv.started:
                break
            await anyio.sleep(0.05)
        assert uv.started
        try:
            yield settings, f"http://127.0.0.1:{port}"
        finally:
            uv.should_exit = True


@pytest.mark.anyio
@pytest.mark.parametrize("level", list(Level))
async def test_streamable_http_mcp_surface_is_pure_10_tool_local(tmp_path, media, level):
    root, _photo, sidecar = media
    async with live_http_server(tmp_path, root, level=level) as (settings, base_url):
        async with httpx.AsyncClient(base_url=base_url) as client:
            async with streamable_http_client(f"{base_url}/mcp", http_client=client) as (r, w, _):
                async with ClientSession(r, w) as session:
                    initialized = await session.initialize()
                    assert initialized.serverInfo.name == "palantir-mcp"
                    tools = {t.name: t for t in (await session.list_tools()).tools}
                    assert set(tools) == EXPECTED_TOOLS
                    assert "model" not in tools

                    cfg = (await session.call_tool("config", {"action": "get"})).structuredContent
                    assert cfg["transport"] == "http"
                    assert cfg["level"] == level.value
                    assert cfg["http"]["mcp_path"] == "/mcp"
                    assert "model_path" not in cfg["http"]
                    assert "model" not in cfg["actions"]

                    params = (await session.call_tool("xmp", {"action": "list_params"}))
                    assert not params.isError
                    assert len(params.structuredContent["parameters"]) == 111

                    xmp = await session.call_tool("xmp", {"action": "read", "path": str(sidecar)})
                    assert not xmp.isError
                    assert xmp.structuredContent["descriptions"]


@pytest.mark.anyio
@pytest.mark.parametrize("route", ["/model", "/model/config"])
async def test_removed_model_http_routes_return_404(tmp_path, media, route):
    root, _photo, _sidecar = media
    async with live_http_server(tmp_path, root, level=Level.PATCH) as (settings, base_url):
        headers = {
            "Host": f"127.0.0.1:{settings.port}",
            "X-Palantir-Client": "lightroom",
            "Content-Type": "application/json",
        }
        async with httpx.AsyncClient(base_url=base_url) as client:
            resp = await client.post(route, json={"hello": "world"}, headers=headers)
            assert resp.status_code == 404


@pytest.mark.anyio
@pytest.mark.parametrize(
    "bad_headers,query,expected_status,expected_code",
    [
        ({"X-Palantir-Client": "wrong"}, "", 403, "forbidden"),
        ({"Origin": "https://evil.example"}, "", 403, "forbidden"),
        ({"Sec-Fetch-Site": "cross-site"}, "", 403, "forbidden"),
        ({}, "?x=1", 403, "forbidden"),
        ({"Content-Type": "text/plain"}, "", 415, "invalid_request"),
        ({"Content-Encoding": "gzip"}, "", 415, "invalid_request"),
    ],
)
async def test_sidecar_sync_route_enforces_loopback_plugin_guards(
    tmp_path, media, bad_headers, query, expected_status, expected_code,
):
    root, _photo, _sidecar = media
    async with live_http_server(tmp_path, root, level=Level.PATCH) as (settings, base_url):
        headers = {
            "Host": f"127.0.0.1:{settings.port}",
            "X-Palantir-Client": "lightroom",
            "Content-Type": "application/json",
            **bad_headers,
        }
        async with httpx.AsyncClient(base_url=base_url) as client:
            resp = await client.post(
                f"/sidecar/sync{query}",
                content=b'{"path":"/tmp/x.nef","sidecar_md5":"' + b"0" * 32 + b'"}',
                headers=headers,
            )
            assert resp.status_code == expected_status
            assert resp.json()["error"]["code"] == expected_code
            assert resp.headers.get("cache-control") == "no-store"


@pytest.mark.anyio
async def test_sidecar_sync_rejects_oversized_or_malformed_body(tmp_path, media):
    root, _photo, _sidecar = media
    async with live_http_server(tmp_path, root, level=Level.PATCH) as (settings, base_url):
        headers = {
            "Host": f"127.0.0.1:{settings.port}",
            "X-Palantir-Client": "lightroom",
            "Content-Type": "application/json",
        }
        async with httpx.AsyncClient(base_url=base_url) as client:
            big = await client.post(
                "/sidecar/sync",
                content=b"{" + b" " * (transport.MAX_BODY_BYTES + 16) + b"}",
                headers=headers,
            )
            assert big.status_code == 413
            assert big.json()["error"]["code"] == "payload_too_large"

            dup = await client.post(
                "/sidecar/sync",
                content=b'{"path":"/a.nef","path":"/b.nef"}',
                headers=headers,
            )
            assert dup.status_code == 400
            assert dup.json()["error"]["code"] == "invalid_request"

            nan = await client.post(
                "/sidecar/sync",
                content=b'{"x":NaN}',
                headers=headers,
            )
            assert nan.status_code == 400
            assert nan.json()["error"]["code"] == "invalid_request"


def test_session_validation_log_filter_redacts_sensitive_payload():
    filt = transport._SessionValidationLogFilter()
    rec = logging.LogRecord(
        name="mcp.shared.session",
        level=logging.WARNING,
        pathname=mcp.shared.session.__file__,
        lineno=1,
        msg="Failed to validate request: %s",
        args=("secret-token-value",),
        exc_info=None,
    )
    assert filt.filter(rec) is True
    assert "secret-token-value" not in rec.getMessage()
    assert "redacted" in rec.msg


def test_cli_http_main_binds_loopback_only(tmp_path, monkeypatch):
    seen = {}
    real_create = server_module.create_server

    def fake_create(settings):
        srv = real_create(settings)
        seen["host"] = srv.settings.host
        seen["port"] = srv.settings.port
        srv.run = lambda transport=None: seen.update(transport=transport)
        return srv

    monkeypatch.setattr(server_module, "create_server", fake_create)
    server_module.main([
        "--transport", "http", "--port", "9876",
        "--log-dir", str(tmp_path / "logs"),
    ])
    assert seen["host"] == "127.0.0.1"
    assert seen["port"] == 9876
    assert seen["transport"] == "streamable-http"
