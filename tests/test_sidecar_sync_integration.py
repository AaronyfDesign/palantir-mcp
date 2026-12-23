"""Real file writes -> D4 -> TCP Bridge -> Lua SDK simulator -> real ExifTool.

Both /mcp and /sidecar/sync use real loopback HTTP listeners, not ASGITransport.
Only run_channel supplies fake product results: a menu click signals the existing
Lua fixture to read committed XMP bytes itself. Process/network wrappers are
allow-list guards which execute the real operations; locks and clocks stay real.
The fixture is NOT Lightroom: no Adobe SDK, AppleScript, GUI, preview or conflict
badge is tested, and parameters_verified must never imply completed/gui_verified.
"""

import fcntl
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from contextlib import ExitStack, asynccontextmanager, contextmanager
from copy import deepcopy
from dataclasses import replace
from hashlib import md5
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from xml.sax.saxutils import quoteattr

import anyio
import httpx
import pytest
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from test_bridge_integration import DUMMY, LUA_FIXTURE, REPOSITORY, ObservedHTTP, Runtime
from test_xmp import FOOTER, HEADER

from palantir_mcp import bridge, reread, server, sidecar_sync
from palantir_mcp.audit import request_id
from palantir_mcp.exiftool import DEVELOP_TAGS, ExifTool
from palantir_mcp.settings import Level, Settings
from palantir_mcp.writes import XmpWriter, revision

pytestmark = [pytest.mark.integration, pytest.mark.anyio,
              pytest.mark.skipif(sys.platform != "darwin", reason="D4 requires macOS")]
TIMEOUT = 60


@contextmanager
def serving(app, listener):
    """Use a pre-bound ephemeral socket and always join the real Uvicorn thread."""
    port = listener.getsockname()[1]
    instance = uvicorn.Server(uvicorn.Config(
        app, host="127.0.0.1", port=port, loop="asyncio", http="h11", ws="none",
        lifespan="on", log_config=None, log_level="warning", access_log=False,
        proxy_headers=False, timeout_graceful_shutdown=1,
    ))
    errors = []

    def run():
        try:
            instance.run(sockets=[listener])
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=run, name=f"sidecar-integration-{port}", daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 4
        while not instance.started and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(.01)
        assert instance.started and not errors, errors
        yield instance
    finally:
        instance.should_exit = True
        thread.join(timeout=2)
        if thread.is_alive():
            instance.force_exit = True
            thread.join(timeout=2)
        assert not thread.is_alive(), "HTTP server thread leaked"
        assert not errors, errors


def records(runtime):
    return [json.loads(line) for path in sorted(runtime.settings.log_dir.glob("*.jsonl"))
            for line in path.read_text().splitlines()]


def bridge_results(runtime, entries=None):
    return [entry["request"]["result"] for entry in (
        runtime.http.entries if entries is None else entries
    ) if entry["route"] == "/bridge/result" and entry["status"] == 200]


@pytest.fixture
def runtime(request, tmp_path, monkeypatch):
    """Reuse the bridge runner's process/evidence lifecycle, without its no-XMP guards."""
    mode = request.param
    count = 1 if mode == "scalar-single" else 5
    lua, curl, exiftool = (shutil.which(name) for name in ("luajit", "curl", "exiftool"))
    assert lua and curl and exiftool, "Required dependencies: luajit, curl, exiftool"
    root = tmp_path.resolve() / "sidecar integration's runtime"
    root.mkdir(mode=0o700)
    for directory in ("photos", "lua", "home", "locks"):
        (root / directory).mkdir(mode=0o700)
    paths = [root / "photos/dummy photo.NEF"] + [
        root / f"photos/selected-{index}.CR3" for index in range(2, count + 1)
    ]
    for path in paths:
        path.write_bytes(DUMMY)
    for name in tuple(os.environ):
        if (name.startswith(("PALANTIR_", "OPENAI_", "ANTHROPIC_", "PERL"))
                or "proxy" in name.lower()):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(root / "home"))
    monkeypatch.setenv("TMPDIR", str(root))
    monkeypatch.setattr(reread, "_LOCK_ROOT", root / "locks")

    with ExitStack() as stack:
        # Registered first so files are removed only AFTER both services/sockets close,
        # including failures during service startup before the fixture can yield.
        stack.callback(shutil.rmtree, root)
        listeners = [stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_STREAM))
                     for _ in range(2)]
        for listener in listeners:
            listener.bind(("127.0.0.1", 0))
            listener.listen(128)
        bridge_port, mcp_port = [listener.getsockname()[1] for listener in listeners]
        assert len({bridge_port, mcp_port, 8765, 8766}) == 4
        settings = Settings(
            level=Level.FULL, transport="http", port=mcp_port, bridge_port=bridge_port,
            allow_roots=(root / "photos",), exiftool=exiftool, log_dir=root / "mcp-logs",
            reread_delay=.1, reread_poll=.1,
        )
        child_env = {
            "PATH": "/usr/bin:/bin", "HOME": str(root / "home"), "TMPDIR": str(root),
            "LC_ALL": "C", "NO_PROXY": "*", "no_proxy": "*",
            "PALANTIR_INTEGRATION_ROOT": str(root), "PALANTIR_INTEGRATION_PHOTO": str(paths[0]),
            "PALANTIR_INTEGRATION_PORT": str(bridge_port), "PALANTIR_INTEGRATION_CURL": curl,
            "PALANTIR_INTEGRATION_SIDECAR": "five" if mode == "rich-five" else mode,
        }
        processes, connections = [], []
        real_popen = subprocess.Popen
        real_connect, real_connect_ex = socket.socket.connect, socket.socket.connect_ex
        real_resolve = socket.getaddrinfo
        allowed = {("127.0.0.1", bridge_port), ("127.0.0.1", mcp_port)}

        def check_address(address):
            assert address in allowed, f"non-fixture connection: {address!r}"

        def connect(sock, address):
            if sock.family in (socket.AF_INET, socket.AF_INET6):
                check_address(address)
                connections.append(address)
            return real_connect(sock, address)

        def connect_ex(sock, address):
            if sock.family in (socket.AF_INET, socket.AF_INET6):
                check_address(address)
                connections.append(address)
            return real_connect_ex(sock, address)

        def resolve(host, service, *args, **kwargs):
            check_address((host, service))
            return real_resolve(host, service, *args, **kwargs)

        def popen(args, *positional, **kwargs):
            assert not kwargs.get("shell")
            assert kwargs.get("stdin") == subprocess.DEVNULL
            if args == [lua, str(LUA_FIXTURE)]:
                assert kwargs["env"] == child_env
                assert kwargs["cwd"] == REPOSITORY and kwargs["start_new_session"]
            else:
                # Only fixed read-only ExifTool invocations, never RAW/LRCAT reads,
                # osascript/osacompile/open, a helper script or a second interpreter.
                assert args[:3] == [exiftool, "-config", ""], args
                if args[3:] != ["-ver"]:
                    assert args[3:-1] == [
                        "-j", "-n", "-G1", *[f"-XMP-crs:{tag}" for tag in DEVELOP_TAGS],
                    ]
                    assert Path(args[-1]) in {path.with_suffix(".xmp") for path in paths}
                assert kwargs["stdout"] == kwargs["stderr"] == subprocess.PIPE
            process = real_popen(args, *positional, **kwargs)
            processes.append({"args": list(args), "process": process,
                              "request_id": request_id.get(), "time": time.monotonic()})
            return process

        def forbidden(*args, **kwargs):
            pytest.fail("unexpected host shell/spawn operation")

        monkeypatch.setattr(socket.socket, "connect", connect)
        monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
        monkeypatch.setattr(socket, "getaddrinfo", resolve)
        monkeypatch.setattr(subprocess, "Popen", popen)
        for name in ("system", "posix_spawn", "posix_spawnp"):
            monkeypatch.setattr(os, name, forbidden)

        observed = ObservedHTTP(bridge.create_app(
            replace(settings, level=Level.READ, log_dir=root / "bridge-logs"),
            state_dir=root / "state", port=bridge_port,
        ), lost_acks=0)
        bridge_server = stack.enter_context(serving(observed, listeners[0]))
        host = Runtime(root, paths[0], settings, observed, bridge_server,
                       time.monotonic() + TIMEOUT)
        host.worker_command, host.worker_env = [lua, str(LUA_FIXTURE)], child_env
        host.paths, host.assets = paths, []
        host.processes, host.connections = processes, connections
        host.mcp = server.create_server(settings)
        host.writer = XmpWriter(settings, host.mcp.audit)
        host.menu_calls = []

        def menu(probe, timeout, *, deadline):
            assert type(probe) is bool and 0 < timeout <= 10
            assert time.monotonic() < deadline
            call = {"probe": probe, "time": time.monotonic(), "request_id": request_id.get(),
                    "wire_index": len(observed.entries)}
            host.menu_calls.append(call)
            if probe:
                return {"status": "ready", "ready_to_trigger": True}
            assert host.assets
            assert not (root / "menu-reload").exists(), "menu must never retry pending reload"
            intent = records(host)[-1]
            assert intent["event"] == "sidecar/sync" and intent["status"] == "dispatch_intent"
            assert intent["request_id"] == call["request_id"]
            assert set(intent["paths"]) == {str(asset.photo) for asset in host.assets}
            for asset in host.assets:
                with (host.writer.storage(asset.xmp) / "write.lock").open("r+b") as lock:
                    with pytest.raises(BlockingIOError):
                        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            # No SDK values in this control file; Lua reads the actual XMP files.
            (root / "menu-reload").touch()
            return {"status": "dispatched"}

        host.menu = Mock(side_effect=menu)
        monkeypatch.setattr(reread, "run_channel", host.menu)
        stack.enter_context(serving(host.mcp.streamable_http_app(), listeners[1]))
        watchdog = threading.Timer(TIMEOUT, host.expire)
        watchdog.daemon = True
        watchdog.start()
        try:
            host.start_worker()
            yield host
        finally:
            try:
                if host.process is not None and host.process.poll() is None:
                    host.stop()
            finally:
                host.kill_worker(signal.SIGKILL)
                for item in processes:
                    process = item["process"]
                    if process.poll() is None:
                        process.kill()
                    process.wait(timeout=1)
                watchdog.cancel()
                watchdog.join(timeout=1)
                assert not host.timed_out.is_set(), "integration exceeded 60 seconds"
                assert all(item["process"].returncode == 0 for item in processes)
                assert all(path.read_bytes() == DUMMY for path in paths)
                assert not sidecar_sync._SERIAL.locked() and not reread._LIVE_LEASES
                assert not list(root.rglob(".palantir-*.tmp"))


async def snapshot(runtime):
    client = bridge.BridgeClient(runtime.settings)
    while not (await client.call("status"))["connected"]:
        assert runtime.process.poll() is None, runtime.output()
        await anyio.sleep(.02)
    value = await client.call("sidecar_snapshot", path=str(runtime.photo))
    assert value["ok"] and value["may_have_written"] is False, value
    assert value["photos"] and {p["path"] for p in value["photos"]} == {
        str(path) for path in runtime.paths
    }
    assert value["primary_photo_id"] == "master-1"
    assert value["instance_id"] and "snapshot" not in value
    return value


def sidecars(runtime, observed, *, plugin_applied=False, rich=False):
    """Seed XMP fixture files using an actual Lua observation, never replace SDK replies."""
    for photo in observed["photos"]:
        fields = {key: value for key, value in photo["settings"].items()
                  if not isinstance(value, (dict, list))}
        if plugin_applied:
            fields["Exposure2012"] = -.5  # SDK is already at zero; the file is still behind.
        attributes = " ".join(f"c:{key}={quoteattr(str(value))}" for key, value in fields.items())
        children = ""
        if rich:
            points = "".join(f"<rdf:li>{x}, {y}</rdf:li>"
                             for x, y in photo["settings"]["ToneCurvePV2012"])
            children = f"<c:ToneCurvePV2012><rdf:Seq>{points}</rdf:Seq></c:ToneCurvePV2012>"
        path = Path(photo["path"])
        xmp = path.with_suffix(".xmp")
        xmp.write_text(HEADER + f'<rdf:Description rdf:about="" {attributes}>'
                       + children + "</rdf:Description>" + FOOTER)
        runtime.assets.append(SimpleNamespace(photo=path, xmp=xmp))


@asynccontextmanager
async def mcp_session(runtime):
    async with httpx.AsyncClient(trust_env=False, timeout=runtime.remaining()) as http:
        async with streamable_http_client(
            f"http://127.0.0.1:{runtime.settings.port}/mcp", http_client=http,
        ) as (receive, send, _), ClientSession(receive, send) as session:
            await session.initialize()
            yield session


def verified(result, expected):
    assert result["status"] == "parameters_verified", result
    assert result["catalog_verified"] is result["sidecar_verified"] is result["dispatched"] is True
    assert result["completed"] is result["gui_verified"] is False
    assert result["reason"] == "gui_confirmation_pending" and result["mismatches"] == {}
    assert result["conflict_observed_seconds"] is result["conflict_cleared_seconds"] is None
    assert result["verified_fields"] == {
        path: sorted(fields.keys() - {"ProcessVersion"}) for path, fields in expected.items()
    }


def assert_wire_and_sdk(runtime, expected, reload_count):
    evidence = runtime.stop()
    assert evidence["sets"] == [] and evidence["copies"] == evidence["prepare_acks"] == 0
    assert evidence["module"] == "library" and not evidence["restored"]
    assert len(evidence["reloads"]) == reload_count
    assert {p["path"]: p["settings"] for p in evidence["selection"]} == expected
    assert [(p["path"], p["photo_id"]) for p in evidence["selection"]] == [
        (p["path"], p["photo_id"]) for p in evidence["initial_selection"]
    ]
    assert all(p["is_virtual_copy"] is False for p in evidence["selection"])
    service = runtime.http.app.state.bridge
    assert service.cache is None and not list(service.store.backups.iterdir())
    claims = [e["response"]["job"] for e in runtime.http.entries
              if e["route"] == "/bridge/poll" and e["response"].get("job")]
    assert claims and {job["action"] for job in claims} == {"sidecar_snapshot"}
    assert len({job["request_id"] for job in claims}) == len(claims)
    assert not any(e["route"] == "/bridge/prepare" for e in runtime.http.entries)
    lua_results = [h for h in evidence["http"] if h["route"] == "result"]
    assert len(lua_results) == len(claims) == len(bridge_results(runtime))
    # Each response contains the real executor's two getter reads separated by SETTLE.
    previous = 0
    for posted in lua_results:
        assert posted["status"] == 200 and posted["request"]["result"]["ok"]
        for photo in posted["request"]["result"]["photos"]:
            reads = [r for r in evidence["reads"] if previous < r["seq"] < posted["seq"]
                     and r["photo_id"] == photo["photo_id"]]
            assert len(reads) == 2 and all(r["settings"] == photo["settings"] for r in reads)
            assert any(reads[0]["seq"] < s["seq"] < reads[1]["seq"] and s["seconds"] == .05
                       for s in evidence["sleeps"])
        previous = posted["seq"]
    assert set(runtime.connections) == {
        ("127.0.0.1", runtime.settings.port), ("127.0.0.1", runtime.settings.bridge_port),
    }
    return evidence


@pytest.mark.parametrize("runtime", ["scalar-single", "scalar-five"], indirect=True,
                         ids=["single", "five-batches-of-five"])
async def test_real_mcp_patch_writer_sync_lua_exiftool(runtime):
    with anyio.fail_after(runtime.remaining()):
        before = await snapshot(runtime)
        sidecars(runtime, before)
        expected = {p["path"]: deepcopy(p["settings"]) for p in before["photos"]}
        operations = 1 if len(runtime.assets) == 1 else 5
        async with mcp_session(runtime) as session:
            for operation in range(operations):
                originals = {asset.xmp: asset.xmp.read_bytes() for asset in runtime.assets}
                start = len(runtime.menu_calls)
                params = {"Exposure2012": .75 + operation / 4,
                          "Highlights2012": -20 - operation, "Temp": 6000 + operation * 100}
                targets = ({"path": str(runtime.assets[0].xmp)} if len(runtime.assets) == 1 else
                           {"paths": [str(asset.xmp) for asset in runtime.assets]})
                response = await session.call_tool("xmp", {"action": "patch", "params": params,
                                                           **targets})
                assert not response.isError, response
                payload = response.structuredContent
                assert payload == json.loads(response.content[0].text)
                for fields in expected.values():
                    fields.update(Exposure2012=params["Exposure2012"],
                                  Highlights2012=params["Highlights2012"],
                                  Temperature=params["Temp"], WhiteBalance="Custom")
                verified(payload["sync"], expected)
                calls = runtime.menu_calls[start:]
                assert [call["probe"] for call in calls] == [True, False, True, True]
                trigger = calls[1]
                after = bridge_results(runtime, runtime.http.entries[trigger["wire_index"]:])
                assert len(after) == 3  # Two consecutive observations plus final SDK guard.
                assert all({p["path"]: p["settings"] for p in value["photos"]} == expected
                           for value in after)
                rows = payload.get("results", [payload])
                assert len(rows) == len(runtime.assets)
                if len(rows) > 1:
                    assert payload["succeeded"] == payload["catalog_verified"] == len(rows)
                    assert payload["failed"] == 0
                for row, asset in zip(rows, runtime.assets, strict=True):
                    assert row["changed"] is True and row["sync"] == payload["sync"]
                    assert Path(row["backup_path"]).read_bytes() == originals[asset.xmp]
                    assert row["after_revision"] == revision(asset.xmp.read_bytes())
                    assert row["after_revision"] != revision(originals[asset.xmp])
                group = [r for r in records(runtime)
                         if r.get("request_id") == trigger["request_id"]]
                commits = [r for r in group if r["event"] == "xmp/write"
                           and r["status"] == "committed"]
                assert len(commits) == len(runtime.assets)
                prepared = next(r for r in group if r["event"] == "sidecar/sync"
                                and r["status"] == "prepared")
                assert all(group.index(row) < group.index(prepared) for row in commits)
                exif = [p for p in runtime.processes if p["args"][0] == runtime.settings.exiftool
                        and p["request_id"] == trigger["request_id"]]
                assert len(exif) == 3 * len(runtime.assets)
                assert sum(p["time"] < trigger["time"] for p in exif) == len(runtime.assets)
                assert all(p["process"].poll() == 0 for p in exif)
        evidence = assert_wire_and_sdk(runtime, expected, operations)
        assert all(event["photos"] for event in evidence["reloads"])
        assert len({call["request_id"] for call in runtime.menu_calls}) == operations


@pytest.mark.parametrize("runtime", ["scalar-single"], indirect=True)
async def test_real_http_plugin_sync_uses_lua_context_without_second_write(runtime):
    with anyio.fail_after(runtime.remaining()):
        # Plugin-already-applied scenario: current SDK is ahead of the old file.
        # Its context is the unfiltered, genuine Lua Bridge output, not a Python mock.
        before = await snapshot(runtime)
        sidecars(runtime, before, plugin_applied=True)
        photo = before["photos"][0]
        context = {key: photo[key] for key in ("catalog_id", "photo_id", "settings")}
        asset = runtime.assets[0]
        original = asset.xmp.read_bytes()
        receipt = runtime.writer.patch(str(asset.xmp), {"Exposure2012": 0})
        assert receipt["changed"] and Path(receipt["backup_path"]).read_bytes() == original
        saved, info = asset.xmp.read_bytes(), asset.xmp.stat()
        backup_paths = set(runtime.writer.storage(asset.xmp).iterdir())
        body = {"path": str(asset.photo), "sidecar_md5": md5(saved).hexdigest(),
                "expected_context": context}
        async with httpx.AsyncClient(trust_env=False, timeout=runtime.remaining()) as client:
            response = await client.post(
                f"http://127.0.0.1:{runtime.settings.port}/sidecar/sync", json=body,
                headers={"X-Palantir-Client": "lightroom"},
            )
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "no-store"
        assert "access-control-allow-origin" not in response.headers
        expected = {str(asset.photo): photo["settings"]}
        # HTTP carries only a bounded receipt; detailed parameter evidence stays in audit.
        result = response.json()
        assert set(result) == {
            "status", "reason", "completed", "gui_verified", "dispatched",
            "catalog_verified", "sidecar_verified", "message", "dispatch_outcome",
            "elapsed_seconds",
        }
        assert result["status"] == "parameters_verified"
        assert result["catalog_verified"] is result["sidecar_verified"] is True
        assert result["dispatched"] is True and result["dispatch_outcome"] == "dispatched"
        assert result["completed"] is result["gui_verified"] is False
        assert result["reason"] == "gui_confirmation_pending"
        assert isinstance(result["message"], str) and result["message"]
        assert type(result["elapsed_seconds"]) in (int, float)
        assert 0 <= result["elapsed_seconds"] < TIMEOUT
        assert [call["probe"] for call in runtime.menu_calls] == [True, False, True, True]
        assert asset.xmp.read_bytes() == saved and asset.xmp.stat().st_mtime_ns == info.st_mtime_ns
        assert set(runtime.writer.storage(asset.xmp).iterdir()) == backup_paths
        assert len([r for r in records(runtime) if r["event"] == "xmp/write"
                    and r["status"] == "committed"]) == 1
        http_records = [r for r in records(runtime) if r["event"] == "http/sidecar/sync"]
        assert [r["status"] for r in http_records] == ["prepared", "parameters_verified"]
        assert http_records[0]["request_id"] == http_records[1]["request_id"]
        assert "expected_context" not in json.dumps(http_records)
        operation_id = http_records[-1]["request_id"]
        assert operation_id
        assert {call["request_id"] for call in runtime.menu_calls} == {operation_id}
        sync_records = [r for r in records(runtime)
                        if r["event"] == "sidecar/sync" and r["request_id"] == operation_id]
        assert [r["status"] for r in sync_records] == [
            "prepared", "dispatch_intent", "parameters_verified",
        ]
        final_sync = sync_records[-1]
        verified(final_sync, expected)
        assert final_sync["observations"]
        assert set(final_sync["observations"][-1]["metadata_status"]) == set(expected)
        assert all(result[key] == final_sync[key] for key in result if key != "elapsed_seconds")
        # The durable record measures evidence completion; the returned total also
        # includes that record's fsync. Millisecond rounding must not hide the boundary.
        assert final_sync["elapsed_seconds"] == final_sync["evidence_elapsed_seconds"]
        assert result["elapsed_seconds"] >= final_sync["evidence_elapsed_seconds"]
        exif = [p for p in runtime.processes if p["args"][0] == runtime.settings.exiftool]
        assert len(exif) == 3 and all(p["process"].poll() == 0 for p in exif)
        assert {p["request_id"] for p in exif} == {operation_id}
        assert_wire_and_sdk(runtime, expected, 1)


@pytest.mark.parametrize("runtime", ["rich-five"], indirect=True)
async def test_real_rich_lua_fixture_refuses_reload_without_dispatch(runtime):
    with anyio.fail_after(runtime.remaining()):
        before = await snapshot(runtime)
        assert all(p["settings"]["Nested"]["masks"][0]["amount"] == 7 for p in before["photos"])
        assert all(p["settings"]["ToneCurvePV2012"] == [[0, 0], [128, 120], [255, 255]]
                   for p in before["photos"])
        sidecars(runtime, before, rich=True)
        originals = [asset.xmp.read_bytes() for asset in runtime.assets]
        async with mcp_session(runtime) as session:
            response = await session.call_tool("xmp", {
                "action": "patch", "paths": [str(asset.xmp) for asset in runtime.assets],
                "params": {"Exposure2012": 1.25},
            })
        assert not response.isError, response
        payload = response.structuredContent
        result = payload["sync"]
        assert result["status"] == "manual_sync_required", result
        assert result["reason"] == "unverifiable_reload_scope"
        assert result["dispatched"] is result["catalog_verified"] is False
        assert result["completed"] is result["gui_verified"] is False
        assert not result.get("dispatch_attempted")
        assert payload["succeeded"] == 5 and payload["failed"] == payload["catalog_verified"] == 0
        runtime.menu.assert_not_called()
        assert not (runtime.root / "menu-reload").exists()
        assert len(bridge_results(runtime)) == 2  # Fixture discovery + unfiltered D4 preflight.
        exif = [p for p in runtime.processes if p["args"][0] == runtime.settings.exiftool]
        assert len(exif) == 5 and all(p["process"].poll() == 0 for p in exif)
        for row, asset, original in zip(payload["results"], runtime.assets, originals, strict=True):
            assert row["changed"] and Path(row["backup_path"]).read_bytes() == original
            assert asset.xmp.read_bytes() != original
            assert b"ToneCurvePV2012" in asset.xmp.read_bytes()
            actual = ExifTool(runtime.settings.exiftool, 5).develop(asset.xmp)
            assert float(actual["Exposure2012"]) == 1.25
        evidence = assert_wire_and_sdk(
            runtime, {p["path"]: p["settings"] for p in before["photos"]}, 0,
        )
        assert evidence["selection"] == evidence["initial_selection"]
        assert [r["status"] for r in records(runtime) if r["event"] == "sidecar/sync"] == [
            "manual_sync_required",
        ]
