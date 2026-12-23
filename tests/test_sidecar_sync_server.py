"""D4 wiring contracts: temporary files, mocked synchronizer, in-memory ASGI only.

No Lightroom, AppleScript, ExifTool subprocess or real HTTP/socket is permitted.
The synchronizer's internal selection/evidence algorithm is tested in its own suite.
"""

import json
import os
import socket
import subprocess
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import FrozenInstanceError, replace
from hashlib import md5
from pathlib import Path
from threading import Event, get_ident
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import anyio
import httpx
import pytest
from jsonschema.exceptions import ValidationError
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import CallToolResult
from test_catalog_server import assert_m3_config, assert_m3_tool_surface
from test_server import assert_m2_tool_surface
from test_xmp import FOOTER, HEADER

from palantir_mcp import reread, sidecar_sync, transport
from palantir_mcp import server as server_module
from palantir_mcp.audit import request_id
from palantir_mcp.bridge import BridgeClient
from palantir_mcp.exiftool import ExifTool
from palantir_mcp.files import FilePolicy
from palantir_mcp.settings import Level, Settings
from palantir_mcp.transport import MAX_BODY_BYTES
from palantir_mcp.writes import XmpWriter, revision

HEADERS = {"X-Palantir-Client": "lightroom", "Content-Type": "application/json"}
EVIDENCE = ("catalog_verified", "sidecar_verified", "dispatched")
HTTP_RECEIPT_FIELDS = {"status", "reason", "completed", "gui_verified", "dispatched",
                       "catalog_verified", "sidecar_verified", "message"}
HTTP_OPTIONAL_FIELDS = {"dispatch_outcome", "elapsed_seconds"}
VERIFIED_MESSAGE = "侧载与 LR 目录参数核验一致；冲突图标及 Develop 界面仍需台前核对。"
CONTEXT = {"catalog_id": "private-catalog-id", "photo_id": "private-photo-id",
           "settings": {"Exposure2012": 0, "WhiteBalance": "As Shot"}}
VERIFIED = {
    "status": "parameters_verified", "catalog_verified": True, "sidecar_verified": True,
    "dispatched": True, "completed": False, "gui_verified": False,
    "reason": "gui_confirmation_pending", "message": "Parameters match; GUI unverified.",
}
MANUAL = {
    "status": "manual_sync_required", "catalog_verified": False, "sidecar_verified": False,
    "dispatched": False, "completed": False, "gui_verified": False,
    "reason": "selection_mismatch", "message": sidecar_sync.MANUAL,
}


def forbidden(*args, **kwargs):
    pytest.fail("D4 wiring tests must not reach a real process, synchronizer, HTTP or socket")


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    guards = []
    for owner, names in (
        (subprocess, ("run", "Popen", "call", "check_call", "check_output")),
        (os, ("system", "posix_spawn", "posix_spawnp")),
        (socket, ("create_connection", "getaddrinfo")),
        (socket.socket, ("connect", "connect_ex", "bind", "listen")),
        (httpx.HTTPTransport, ("handle_request",)),
        (httpx.AsyncHTTPTransport, ("handle_async_request",)),
        (BridgeClient, ("call",)),
        (ExifTool, ("_run",)),
        (reread, ("run_channel",)),
        (reread.LightroomRereader, ("reread",)),
        (sidecar_sync.SidecarSynchronizer, ("sync", "sync_plugin")),
    ):
        for name in names:
            guard = Mock(side_effect=forbidden)
            monkeypatch.setattr(owner, name, guard)
            guards.append(guard)
    monkeypatch.setattr(ExifTool, "version", Mock(return_value="offline-exiftool"))
    yield
    for guard in guards:
        guard.assert_not_called()


@pytest.fixture
def service_factory(tmp_path, settings, monkeypatch):
    root = (tmp_path / "photos").resolve()
    root.mkdir()

    def create(**overrides):
        config = replace(settings, **{
            "level": Level.FULL, "allow_roots": (root,),
            **overrides,
        })
        sync = SimpleNamespace(
            sync=AsyncMock(return_value=deepcopy(VERIFIED)),
            sync_plugin=AsyncMock(return_value=deepcopy(VERIFIED)),
        )
        factory = Mock(return_value=sync)
        monkeypatch.setattr(server_module, "SidecarSynchronizer", factory)
        server = server_module.create_server(config)
        factory.assert_called_once()
        assert factory.call_args.args[0] is config
        writer = factory.call_args.args[1]
        assert isinstance(writer, XmpWriter) and writer.audit is server.audit
        return SimpleNamespace(server=server, settings=config, sync=sync, writer=writer,
                               root=root, app=server.streamable_http_app())
    return create


@pytest.fixture
def service(service_factory):
    return service_factory()


def asset(service, name="sample", exposure=0):
    photo = service.root / (name + ".NEF")
    photo.write_bytes(b"synthetic RAW; never opened by Lightroom")
    xmp = photo.with_suffix(".xmp")
    xmp.write_text(HEADER + f'<rdf:Description c:Exposure2012="{exposure}"/>' + FOOTER)
    return SimpleNamespace(photo=photo, xmp=xmp, original=xmp.read_bytes())


def records(service):
    return [json.loads(line) for path in sorted(service.settings.log_dir.glob("*.jsonl"))
            for line in path.read_text().splitlines()]


def payload(result):
    if isinstance(result, CallToolResult):
        assert not result.isError
        return result.structuredContent
    return result[1]


async def patch(service, *assets, value=1):
    target = {"path": str(assets[0].xmp)} if len(assets) == 1 else {
        "paths": [str(item.xmp) for item in assets],
    }
    return payload(await service.server.call_tool("xmp", {
        "action": "patch", "params": {"Exposure2012": value}, **target,
    }))


def assert_manual(result, *, reason="sync_failed", dispatched=None):
    assert result["status"] == "manual_sync_required"
    assert result["reason"] == reason
    assert result["catalog_verified"] is False
    assert result["completed"] is False and result["gui_verified"] is False
    assert result["dispatched"] is dispatched
    assert "手动" in result["message"] and "勿重新应用" in result["message"]


def assert_verified(result):
    assert result["status"] == "parameters_verified"
    assert all(result[key] is True for key in EVIDENCE)
    assert result["completed"] is False and result["gui_verified"] is False


@asynccontextmanager
async def client(service, peer=("127.0.0.1", 12345), *, app=None):
    async with service.app.router.lifespan_context(service.app):
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{service.settings.port}", trust_env=False,
            transport=httpx.ASGITransport(app=app or service.app, client=peer),
        ) as connection:
            yield connection


def notification(item):
    return {"path": str(item.photo), "sidecar_md5": md5(item.xmp.read_bytes()).hexdigest(),
            "expected_context": deepcopy(CONTEXT)}


async def post(service, body, **kwargs):
    async with client(service) as connection:
        response = await connection.post("/sidecar/sync", json=body, headers=HEADERS, **kwargs)
    assert response.headers["cache-control"] == "no-store"
    assert "access-control-allow-origin" not in response.headers
    if response.status_code == 200:
        result = response.json()
        assert HTTP_RECEIPT_FIELDS <= result.keys() <= HTTP_RECEIPT_FIELDS | HTTP_OPTIONAL_FIELDS
        assert len(response.content) < 4096
        assert result["completed"] is result["gui_verified"] is False
        assert result["message"] == (VERIFIED_MESSAGE if result["status"] == "parameters_verified"
                                     else sidecar_sync.MANUAL)
    return response


@pytest.mark.parametrize("field,values", [
    ("auto_reread", [None, 0, 1, "true", "false", [], {}]),
    ("reread_delay", [None, True, False, "3", [], {}, -0.1, 30.1,
                      float("nan"), float("inf"), -float("inf"), 10**400]),
    ("reread_poll", [None, True, False, "0.5", [], {}, 0, 0.09, 5.01,
                     float("nan"), float("inf"), -float("inf"), 10**400]),
])
def test_settings_strict_boolean_and_finite_numeric_validation(field, values):
    for value in values:
        with pytest.raises(ValueError, match=field):
            Settings(**{field: value})


@pytest.mark.parametrize("delay,poll", [(0, 0.1), (30, 5), (3, 1), (3.0, 0.5)])
def test_settings_boundaries_and_startup_lock(delay, poll):
    config = Settings(reread_delay=delay, reread_poll=poll)
    for field in ("auto_reread", "reread_delay", "reread_poll"):
        with pytest.raises(FrozenInstanceError):
            setattr(config, field, False)
    assert config.reread_delay == delay and config.reread_poll == poll


@pytest.mark.anyio
@pytest.mark.parametrize("level", list(Level))
@pytest.mark.parametrize("allowed", [False, True])
async def test_config_permissions_schema_and_d4_discovery(service_factory, level, allowed):
    options = {} if allowed else {"allow_roots": ()}
    service = service_factory(level=level, **options)
    tools = {tool.name: tool for tool in await service.server.list_tools()}
    assert_m2_tool_surface(tools, level)
    assert_m3_tool_surface(tools, level)
    config = payload(await service.server.call_tool("config", {"action": "get"}))
    assert_m3_config(config, level, service.settings.allow_roots)
    auto = config["auto_sync"]
    assert auto["auto_reread"] is True
    assert auto["reread_delay"] == 3.0 and auto["reread_poll"] == 0.5
    assert auto["permission_granted"] is (allowed and level != Level.READ)
    assert auto["startup_only"] is True and auto["deadline_seconds"] == 60
    assert auto["auto_replay"] is auto["gui_verified"] is auto["completion_verified"] is False
    assert "尚未实测" in auto["delay_note"]
    assert "可映射标量" in auto["preflight_policy"]
    assert "未知/结构设置拒绝重读" in auto["preflight_policy"]
    assert "不宣称消冲突" in auto["preflight_policy"]
    assert "expected_context" in auto["plugin_context_policy"]
    assert "0.1s" in auto["disconnect_policy"]
    instructions = service.server.instructions
    assert all(word in instructions for word in (
        "默认自动", "--no-auto-reread", "只读 SDK", "完整选区", "GUI",
        "catalog_verified", "sidecar_verified", "dispatched",
    ))
    if level != Level.READ:
        description = tools["xmp"].description
        assert all(word in description for word in (
            "automatically", "--no-auto-reread", "read-only SDK", "full current",
            "selection", "GUI", "unverified", "catalog_verified/sidecar_verified/dispatched",
        ))
    for arguments in ({"action": "get", "auto_reread": False},
                      {"action": "get", "reread_delay": 0},
                      {"action": "get", "reread_poll": 0.1}):
        with pytest.raises(ValidationError):
            await service.server.call_tool("config", arguments)
    service.sync.sync.assert_not_called()
    service.sync.sync_plugin.assert_not_called()


@pytest.mark.parametrize("argv,automatic,delay,poll,transport", [
    ([], True, 3.0, 0.5, "stdio"),
    (["--no-auto-reread"], False, 3.0, 0.5, "stdio"),
    (["--reread-delay", "0", "--reread-poll", "0.1"], True, 0, 0.1, "stdio"),
    (["--transport", "http", "--reread-delay", "30", "--reread-poll", "5"],
     True, 30, 5, "streamable-http"),
])
def test_cli_defaults_and_overrides(monkeypatch, argv, automatic, delay, poll, transport):
    run = Mock()
    create = Mock(return_value=SimpleNamespace(run=run))
    monkeypatch.setattr(server_module, "create_server", create)
    server_module.main(argv)
    config = create.call_args.args[0]
    assert config.auto_reread is automatic
    assert config.reread_delay == delay and config.reread_poll == poll
    assert config.level == Level.READ and not config.allow_roots
    run.assert_called_once_with(transport=transport)


@pytest.mark.parametrize("option,values", [
    ("--reread-delay", ["-0.01", "30.01", "nan", "inf", "-inf", "true", "1e999"]),
    ("--reread-poll", ["0", "0.09", "5.01", "nan", "inf", "false", "1e999"]),
    ("--no-auto-reread", ["true", "false", "0", "1"]),
])
def test_cli_rejects_invalid_values_before_server(monkeypatch, capsys, option, values):
    create = Mock(side_effect=forbidden)
    monkeypatch.setattr(server_module, "create_server", create)
    for value in values:
        with pytest.raises(SystemExit) as error:
            server_module.main([f"{option}={value}"])
        assert error.value.code == 2
        stderr = capsys.readouterr().err.replace("-", "_")
        assert option.removeprefix("--").replace("-", "_") in stderr
    create.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("level", [Level.PATCH, Level.FULL])
async def test_single_patch_restore_only_sync_after_commit(service_factory, monkeypatch, level):
    service = service_factory(level=level)
    item = asset(service)
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(server_module, "monotonic", lambda: clock.now)
    append = service.server.audit.append
    seen = []

    def audit(record):
        append(record)
        if record.get("event") == "xmp/write" and record["status"] == "committed":
            clock.now += 4

    async def sync(writes, *, started):
        assert started == clock.now - 4  # Budget starts before the worker/file commit.
        assert len(writes) == 1
        receipt = writes[0]
        assert receipt["changed"] is True and "sync" not in receipt
        assert revision(item.xmp.read_bytes()) == receipt["after_revision"]
        assert Path(receipt["backup_path"]).is_file()
        assert records(service)[-1]["status"] == "committed"
        assert records(service)[-1]["request_id"] == request_id.get()
        seen.append((writes, request_id.get()))
        return {**VERIFIED, "completed": True, "gui_verified": True}

    monkeypatch.setattr(service.server.audit, "append", audit)
    service.sync.sync.side_effect = sync
    token = request_id.set("parent-context")
    try:
        result = await patch(service, item)
        assert request_id.get() == "parent-context"
        saved = item.xmp.read_bytes()
        assert saved != item.original
        assert Path(result["backup_path"]).read_bytes() == item.original
        assert_verified(result["sync"])
        restored = payload(await service.server.call_tool("xmp", {
            "action": "restore", "path": str(item.xmp), "backup_path": result["backup_path"],
        }))
        assert request_id.get() == "parent-context"
        assert item.xmp.read_bytes() == item.original
        assert Path(restored["backup_path"]).read_bytes() == saved
        assert restored["restored_from"] == result["backup_path"]
        assert_verified(restored["sync"])
    finally:
        request_id.reset(token)
    assert service.sync.sync.await_count == 2
    assert len({rid for _, rid in seen}) == 2
    assert all("sync" not in rows[0] for rows, _ in seen)
    assert all(UUID(rid).version == 4 for _, rid in seen)
    service.sync.sync_plugin.assert_not_called()


@pytest.mark.anyio
async def test_noop_patch_restore_and_read_actions_never_sync(service):
    item = asset(service)
    result = await patch(service, item, value=0)
    assert result["changed"] is False and result["backup_path"] is None
    assert result["sync"]["status"] == "unchanged"
    assert result["sync"]["dispatched"] is False
    changed = service.writer.patch(str(item.xmp), {"Exposure2012": 1})
    service.writer.restore(str(item.xmp), changed["backup_path"])
    restored = payload(await service.server.call_tool("xmp", {
        "action": "restore", "path": str(item.xmp), "backup_path": changed["backup_path"],
    }))
    assert restored["changed"] is False and restored["backup_path"] is None
    assert restored["sync"]["status"] == "unchanged"
    for arguments in ({"action": "read", "path": str(item.xmp)},
                      {"action": "list_params"},
                      {"action": "diff", "path": str(item.xmp), "params": {"Exposure2012": 2}}):
        assert "sync" not in payload(await service.server.call_tool("xmp", arguments))
    assert item.xmp.read_bytes() == item.original
    service.sync.sync.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["patch", "restore"])
@pytest.mark.parametrize("phase", ["prepared", "committed"])
async def test_unconfirmed_write_never_syncs(service, monkeypatch, action, phase):
    item = asset(service)
    backup = service.writer.patch(str(item.xmp), {"Exposure2012": 1})["backup_path"]
    before = item.xmp.read_bytes()
    append = service.server.audit.append

    def audit(record):
        if record.get("event") == "xmp/write" and record["status"] == phase:
            raise OSError("injected write audit failure")
        append(record)

    monkeypatch.setattr(service.server.audit, "append", audit)
    arguments = {"action": action, "path": str(item.xmp)}
    arguments.update({"params": {"Exposure2012": 2}} if action == "patch"
                     else {"backup_path": backup})
    with pytest.raises(ToolError):
        await service.server.call_tool("xmp", arguments)
    assert (item.xmp.read_bytes() != before) is (phase == "committed")
    service.sync.sync.assert_not_called()
    assert request_id.get() is None


@pytest.mark.anyio
@pytest.mark.parametrize("level,allowed", [
    (Level.READ, False), (Level.READ, True), (Level.PATCH, False), (Level.FULL, False),
])
async def test_write_permission_failure_never_syncs(service_factory, level, allowed):
    service = service_factory(level=level, **({} if allowed else {"allow_roots": ()}))
    item = asset(service)
    with pytest.raises((ValidationError, ToolError)):
        await patch(service, item)
    assert item.xmp.read_bytes() == item.original
    assert not list(service.root.rglob("*.bak"))
    service.sync.sync.assert_not_called()


@pytest.mark.anyio
async def test_five_batches_of_five_call_sync_once_each(service):
    items = [asset(service, f"photo-{i}") for i in range(5)]
    for operation in range(5):
        before = [item.xmp.read_bytes() for item in items]
        result = await patch(service, *items, value=operation + 1)
        assert service.sync.sync.await_count == operation + 1
        receipt = service.sync.sync.await_args.args[0]
        assert len(receipt) == 5 and all(row["changed"] is True for row in receipt)
        assert [row["path"] for row in receipt] == [str(item.xmp) for item in items]
        assert all("sync" not in row for row in receipt)
        assert result["succeeded"] == result["catalog_verified"] == 5
        assert result["failed"] == 0
        assert_verified(result["sync"])
        for row, item, original in zip(result["results"], items, before, strict=True):
            assert row["status"] == "ok" and row["changed"] is True
            assert Path(row["backup_path"]).read_bytes() == original
            assert row["after_revision"] == revision(item.xmp.read_bytes())
            assert_verified(row["sync"])
    service.sync.sync_plugin.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["partial", "noop"])
async def test_partial_and_noop_selection_conservatively_degrades(service, kind):
    first, second = asset(service, "first"), asset(service, "second", exposure=1)
    if kind == "partial":
        second.xmp.write_bytes(b"<invalid-xmp>")
    before = second.xmp.read_bytes()

    async def full_selection_check(writes, *, started):
        # Mock the service's complete SDK selection: the second selected file was
        # not changed successfully, so the changed-only targets cannot cover it.
        assert [row["path"] for row in writes] == [str(first.xmp)]
        assert first.xmp.read_bytes() != first.original
        assert second.xmp.read_bytes() == before
        return deepcopy(MANUAL)

    service.sync.sync.side_effect = full_selection_check
    result = await patch(service, first, second)
    service.sync.sync.assert_awaited_once()
    assert result["succeeded"] == (1 if kind == "partial" else 2)
    assert result["failed"] == (1 if kind == "partial" else 0)
    assert result["catalog_verified"] == 0
    assert_manual(result["sync"], reason="selection_mismatch", dispatched=False)
    good, other = result["results"]
    assert good["status"] == "ok" and good["changed"] is True
    assert Path(good["backup_path"]).read_bytes() == first.original
    assert good["sync"] == result["sync"]
    assert other["sync"]["status"] == ("not_attempted" if kind == "partial" else "unchanged")
    assert other["sync"]["dispatched"] is False


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["noop", "error"])
async def test_batch_without_successful_changes_never_syncs(service, kind):
    items = [asset(service, f"photo-{i}") for i in range(5)]
    if kind == "error":
        for item in items:
            item.xmp.write_bytes(b"<invalid-xmp>")
    result = await patch(service, *items, value=0)
    assert result["succeeded"] == (5 if kind == "noop" else 0)
    assert result["failed"] == (0 if kind == "noop" else 5)
    assert result["catalog_verified"] == 0
    assert result["sync"]["status"] == ("unchanged" if kind == "noop" else "not_attempted")
    service.sync.sync.assert_not_called()


@pytest.mark.anyio
async def test_partial_batch_audit_failure_keeps_committed_backup_and_stops(service, monkeypatch):
    items = [asset(service, f"photo-{i}") for i in range(3)]
    append = service.server.audit.append
    failed = False

    def audit(record):
        nonlocal failed
        if record.get("path") == str(items[1].xmp) and record["status"] == "prepared":
            failed = True
        if failed:
            raise OSError("audit disk down")
        append(record)

    service.sync.sync.return_value = deepcopy(MANUAL)
    monkeypatch.setattr(service.server.audit, "append", audit)
    response = await service.server.call_tool("xmp", {
        "action": "patch", "paths": [str(item.xmp) for item in items],
        "params": {"Exposure2012": 1},
    })
    assert response.isError and response.structuredContent["audit_status"] == "completion_failed"
    result = response.structuredContent["result"]
    assert [row["status"] for row in result["results"]] == ["ok", "error", "not_attempted"]
    assert result["succeeded"] == 1 and result["failed"] == 2
    assert Path(result["results"][0]["backup_path"]).read_bytes() == items[0].original
    assert items[0].xmp.read_bytes() != items[0].original
    assert all(item.xmp.read_bytes() == item.original for item in items[1:])
    service.sync.sync.assert_awaited_once()
    assert len(service.sync.sync.await_args.args[0]) == 1


INVALID_RESULTS = [
    pytest.param(None, id="null"), pytest.param([], id="array"),
    pytest.param({}, id="empty"), pytest.param({"status": "completed"}, id="completed"),
    pytest.param({"status": "parameters_verified"}, id="status-alone"),
    pytest.param({key: True for key in EVIDENCE}, id="evidence-without-status"),
    *[pytest.param({k: v for k, v in VERIFIED.items() if k != field}, id=f"missing-{field}")
      for field in EVIDENCE],
    *[pytest.param({**VERIFIED, field: value}, id=f"{field}-{value!r}")
      for field in EVIDENCE for value in (False, None, 1, 0, "true", [], {})],
    *[pytest.param({**VERIFIED, "status": status}, id=f"inconsistent-{status}")
      for status in ("manual_sync_required", "disabled", "unchanged")],
    pytest.param({**MANUAL, "sidecar_verified": 1}, id="manual-numeric-evidence"),
    pytest.param({**MANUAL, "dispatched": "false"}, id="manual-string-dispatch"),
    pytest.param({**MANUAL, "status": "disabled", "dispatched": True}, id="disabled-dispatch"),
]


@pytest.mark.anyio
@pytest.mark.parametrize("via", ["single", "batch", "http"])
@pytest.mark.parametrize("outcome", INVALID_RESULTS)
async def test_incomplete_or_forged_sync_evidence_cannot_promote_success(service, via, outcome):
    items = [asset(service, "first"), asset(service, "second")]
    source = deepcopy(outcome)
    if via == "http":
        service.sync.sync_plugin.return_value = source
        response = await post(service, notification(items[0]))
        assert response.status_code == 200
        sync = response.json()
        service.sync.sync_plugin.assert_awaited_once()
        assert all(item.xmp.read_bytes() == item.original for item in items)
        assert records(service)[-1]["catalog_verified"] is False
    else:
        service.sync.sync.return_value = source
        result = await patch(service, *(items if via == "batch" else items[:1]))
        sync = result["sync"]
        rows = result["results"] if via == "batch" else [result]
        if via == "batch":
            assert result["succeeded"] == 2 and result["failed"] == result["catalog_verified"] == 0
        for row, item in zip(rows, items[:len(rows)], strict=True):
            assert row["changed"] is True
            assert Path(row["backup_path"]).read_bytes() == item.original
            assert item.xmp.read_bytes() != item.original
            assert_manual(row["sync"])
        service.sync.sync.assert_awaited_once()
    assert source == outcome  # Validation never mutates the synchronizer's receipt.
    assert_manual(sync)


@pytest.mark.anyio
@pytest.mark.parametrize("via", ["single", "restore", "batch", "http"])
@pytest.mark.parametrize("failure", [TimeoutError, RuntimeError, OSError])
async def test_sync_exception_never_retries_or_undoes_files(service, via, failure):
    items = [asset(service, "first"), asset(service, "second")]
    error = failure("private sync error marker")
    if via == "http":
        service.sync.sync_plugin.side_effect = error
        response = await post(service, notification(items[0]))
        assert response.status_code == 200
        result = response.json()
        service.sync.sync_plugin.assert_awaited_once()
        assert all(item.xmp.read_bytes() == item.original for item in items)
    else:
        service.sync.sync.side_effect = error
        if via == "restore":
            receipt = service.writer.patch(str(items[0].xmp), {"Exposure2012": 2})
            before = items[0].xmp.read_bytes()
            result = payload(await service.server.call_tool("xmp", {
                "action": "restore", "path": str(items[0].xmp),
                "backup_path": receipt["backup_path"],
            }))
            assert Path(result["backup_path"]).read_bytes() == before
            assert items[0].xmp.read_bytes() == items[0].original
        else:
            result = await patch(service, *(items if via == "batch" else items[:1]))
            rows = result["results"] if via == "batch" else [result]
            for row, item in zip(rows, items[:len(rows)], strict=True):
                assert row["changed"] is True
                assert Path(row["backup_path"]).read_bytes() == item.original
                assert item.xmp.read_bytes() != item.original
            if via == "batch":
                assert result["succeeded"] == 2 and result["failed"] == 0
                assert result["catalog_verified"] == 0
        service.sync.sync.assert_awaited_once()
        result = result["sync"]
    assert_manual(result)
    assert "private sync error marker" not in json.dumps(result)


@pytest.mark.anyio
@pytest.mark.parametrize("via", ["single", "http"])
async def test_disabled_auto_followup_is_reported_without_gui_claim(service_factory, via):
    service = service_factory(auto_reread=False)
    item = asset(service)
    disabled = {**MANUAL, "status": "disabled", "reason": "auto_reread_disabled"}
    service.sync.sync.return_value = disabled
    service.sync.sync_plugin.return_value = disabled
    if via == "single":
        result = await patch(service, item)
        assert result["changed"] is True
        assert Path(result["backup_path"]).read_bytes() == item.original
        result = result["sync"]
    else:
        result = (await post(service, notification(item))).json()
        assert item.xmp.read_bytes() == item.original
    assert result == disabled
    assert service.writer.settings.auto_reread is False


@pytest.mark.anyio
@pytest.mark.parametrize("via", ["single", "http"])
async def test_cancellation_propagates_and_restores_request_context(service, via):
    item = asset(service)

    async def cancel(*args, **kwargs):
        assert request_id.get() != "caller"
        raise anyio.get_cancelled_exc_class()()

    service.sync.sync.side_effect = service.sync.sync_plugin.side_effect = cancel
    token = request_id.set("caller")
    try:
        with pytest.raises(anyio.get_cancelled_exc_class()):
            if via == "single":
                await patch(service, item)
            else:
                await post(service, notification(item))
        assert request_id.get() == "caller"
        assert (item.xmp.read_bytes() != item.original) is (via == "single")
    finally:
        request_id.reset(token)


@pytest.fixture
def no_http_file_access(service, monkeypatch):
    check = Mock(side_effect=forbidden)
    monkeypatch.setattr(transport, "FilePolicy", check)
    yield
    check.assert_not_called()
    service.sync.sync.assert_not_called()
    service.sync.sync_plugin.assert_not_called()


def assert_http_error(response, service, status=400, code="invalid_request"):
    assert response.status_code == status
    assert response.json()["error"]["code"] == code
    assert response.headers["cache-control"] == "no-store"
    assert "access-control-allow-origin" not in response.headers
    row = records(service)[-1]
    assert row["event"] == "http/rejected" and row["code"] == code
    assert row["operation"] == "sidecar/sync" and row["status"] == "error"
    assert UUID(row["request_id"]).version == 4
    assert request_id.get() is None
    assert "path" not in row and "sidecar_md5" not in row and "body" not in row


@pytest.mark.anyio
@pytest.mark.parametrize("headers,query", [
    ({"Host": "localhost:8765"}, ""), ({"Host": "127.0.0.1"}, ""),
    ({"Host": "127.0.0.1:8766"}, ""), ({"Host": "127.0.0.1:8765.evil.invalid"}, ""),
    ({"Host": "evil.invalid:8765"}, ""), ({"Host": "[::1]:8765"}, ""),
    ({"Origin": "null"}, ""), ({"Origin": ""}, ""),
    ({"Origin": "http://127.0.0.1:8765"}, ""),
    ({"Sec-Fetch-Site": "same-origin"}, ""), ({"Sec-Fetch-Mode": "cors"}, ""),
    ({"Sec-Fetch-Dest": "empty"}, ""), ({"Sec-Fetch-Custom": ""}, ""),
    ({"X-Palantir-Client": "browser"}, ""), ({"X-Palantir-Client": ""}, ""),
    ({"X-Palantir-Client": None}, ""), ({}, "?level=full"),
])
async def test_http_strict_host_browser_and_client_gates(
    service, no_http_file_access, headers, query,
):
    actual = {k: v for k, v in {**HEADERS, **headers}.items() if v is not None}
    async with client(service) as connection:
        response = await connection.post("/sidecar/sync" + query, headers=actual, json={})
    assert_http_error(response, service, 403, "forbidden")


@pytest.mark.anyio
@pytest.mark.parametrize("peer", [None, ("192.0.2.1", 1), ("10.0.0.1", 1),
                                 ("::", 1), ("localhost", 1), ("invalid", 1)])
async def test_http_requires_real_loopback_peer(service, no_http_file_access, peer):
    async with client(service, peer=peer) as connection:
        response = await connection.post("/sidecar/sync", json={}, headers={
            **HEADERS, "Forwarded": "for=127.0.0.1", "X-Forwarded-For": "127.0.0.1",
        })
    assert_http_error(response, service, 403, "forbidden")


@pytest.mark.anyio
@pytest.mark.parametrize("headers,status,code", [
    ({"Content-Type": "text/plain"}, 415, "invalid_request"),
    ({"Content-Type": "application/jsonp"}, 415, "invalid_request"),
    ({"Content-Type": ""}, 415, "invalid_request"),
    ({"Content-Encoding": "gzip"}, 415, "invalid_request"),
    ({"Content-Encoding": "br"}, 415, "invalid_request"),
    *[({"Content-Length": value}, 400, "invalid_request")
      for value in ("-1", "+1", "1.5", "oops", "１２", " 1")],
    ({"Content-Length": str(MAX_BODY_BYTES + 1)}, 413, "payload_too_large"),
    ({"Content-Length": "9" * 30}, 413, "payload_too_large"),
])
async def test_http_encoding_and_declared_size_gates_before_body(
    service, no_http_file_access, headers, status, code,
):
    reads = []

    async def body():
        reads.append(True)
        yield b"{}"

    async with client(service) as connection:
        # Byte headers allow exercising non-ASCII lengths without HTTPX validation.
        actual = [(key.encode(), value.encode()) for key, value in {**HEADERS, **headers}.items()]
        response = await connection.post("/sidecar/sync", content=body(), headers=actual)
    assert not reads
    assert_http_error(response, service, status, code)


@pytest.mark.anyio
@pytest.mark.parametrize("declared", [None, "1"])
async def test_http_bounds_stream_without_trusting_declared_length(
    service, no_http_file_access, declared,
):
    reads = []

    async def body():
        for chunk in (b" " * MAX_BODY_BYTES, b"x", b"must-not-read"):
            reads.append(len(chunk))
            yield chunk

    headers = {**HEADERS, **({"Content-Length": declared} if declared is not None else {})}
    async with client(service) as connection:
        response = await connection.post("/sidecar/sync", content=body(), headers=headers)
    assert reads == [MAX_BODY_BYTES, 1]
    assert_http_error(response, service, 413, "payload_too_large")


@pytest.mark.anyio
@pytest.mark.parametrize("raw", [
    b"", b"not-json", b"\xff", b"{} trailing", b"[]", b"null", b"true", b"1", b'"text"',
    b'{"path":"/a.NEF","path":"/b.NEF"}',
    b'{"nested":{"x":1,"x":2}}', b'{"x":NaN}', b'{"x":Infinity}', b'{"x":-Infinity}',
    b"[" * 1200 + b"0" + b"]" * 1200,
])
async def test_http_rejects_malformed_or_ambiguous_json(service, no_http_file_access, raw):
    async with client(service) as connection:
        response = await connection.post("/sidecar/sync", content=raw, headers=HEADERS)
    assert_http_error(response, service)


@pytest.mark.anyio
@pytest.mark.parametrize("field,value", [
    *[("path", value) for value in (
        None, True, 1, [], {}, "", "relative.NEF", "~/.NEF", "/nul\x00.NEF", "/line\n.NEF",
        "/del\x7f.NEF", "/" + "x" * 4096,
    )],
    *[("sidecar_md5", value) for value in (None, True, 1, [], {}, "", "0" * 31, "0" * 33,
                                           "A" * 32, "g" * 32, "0" * 32 + "\n")],
    ("level", "full"), ("allow_roots", ["/"]), ("auto_reread", True),
    ("request_id", "caller-controlled"), ("unknown", "private-body-marker"),
])
async def test_http_exact_body_schema_and_no_escalation(
    service, no_http_file_access, field, value,
):
    body = {"path": "/private-target.NEF", "sidecar_md5": "0" * 32,
            "expected_context": deepcopy(CONTEXT), field: value}
    response = await post(service, body)
    assert_http_error(response, service)
    text = response.text + json.dumps(records(service))
    assert "private-target" not in text and "private-body-marker" not in text


@pytest.mark.anyio
@pytest.mark.parametrize("missing", ["path", "sidecar_md5", "expected_context"])
async def test_http_requires_all_three_fields(service, no_http_file_access, missing):
    body = {"path": "/private-target.NEF", "sidecar_md5": "0" * 32,
            "expected_context": deepcopy(CONTEXT)}
    body.pop(missing)
    assert_http_error(await post(service, body), service)


@pytest.mark.anyio
@pytest.mark.parametrize("method", ["GET", "PUT", "DELETE", "OPTIONS"])
async def test_http_only_post_without_cors_preflight(service, no_http_file_access, method):
    async with client(service) as connection:
        response = await connection.request(method, "/sidecar/sync", headers=HEADERS)
    assert response.status_code == 405
    assert "access-control-allow-origin" not in response.headers


@pytest.mark.anyio
@pytest.mark.parametrize("level,allowed", [
    (Level.READ, False), (Level.READ, True), (Level.PATCH, False), (Level.FULL, False),
])
async def test_http_permission_gate_precedes_files_and_injected_service(
    service_factory, monkeypatch, level, allowed,
):
    service = service_factory(level=level, **({} if allowed else {"allow_roots": ()}))
    check = Mock(side_effect=forbidden)
    monkeypatch.setattr(transport, "FilePolicy", check)
    response = await post(service, {"path": "/must-not-inspect.NEF", "sidecar_md5": "0" * 32,
                                    "expected_context": deepcopy(CONTEXT)})
    assert response.status_code == 200
    assert_manual(response.json(), reason="permission_required", dispatched=False)
    check.assert_not_called()
    service.sync.sync_plugin.assert_not_called()
    assert [row["status"] for row in records(service)] == ["prepared", "manual_sync_required"]


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["outside", "photo-symlink", "photo-hardlink", "sidecar-symlink",
                                 "sidecar-hardlink", "missing-photo", "missing-sidecar", "jpeg",
                                 "directory", "xmp"])
async def test_http_target_gate_cannot_be_bypassed_by_mock_service(service, kind):
    item = asset(service)
    path = item.photo
    if kind == "outside":
        path = service.root.parent / "outside.NEF"
        path.write_bytes(item.photo.read_bytes())
        path.with_suffix(".xmp").write_bytes(item.original)
    elif kind in {"photo-symlink", "photo-hardlink"}:
        path = service.root / "alias.NEF"
        if kind == "photo-symlink":
            path.symlink_to(item.photo)
        else:
            path.hardlink_to(item.photo)
    elif kind in {"sidecar-symlink", "sidecar-hardlink"}:
        other = service.root / "elsewhere.xmp"
        if kind == "sidecar-symlink":
            item.xmp.rename(other)
            item.xmp.symlink_to(other)
        else:
            other.hardlink_to(item.xmp)
    elif kind == "missing-photo":
        path = service.root / "missing.NEF"
    elif kind == "missing-sidecar":
        item.xmp.unlink()
    elif kind == "jpeg":
        path = service.root / "sample.JPG"
        path.write_bytes(b"not an importable RAW")
        path.with_name(path.name + ".xmp").write_bytes(item.original)
    elif kind == "directory":
        path = service.root
    else:
        path = item.xmp
    response = await post(service, {"path": str(path), "sidecar_md5": "0" * 32,
                                    "expected_context": deepcopy(CONTEXT)})
    assert_manual(response.json(), reason="invalid_target", dispatched=False)
    service.sync.sync_plugin.assert_not_called()
    assert not list(service.root.rglob("*.bak"))


@pytest.mark.anyio
@pytest.mark.parametrize("peer", [("127.0.0.1", 1), ("127.0.0.2", 1), ("::1", 1)])
async def test_http_success_context_audit_and_no_second_writer(service, monkeypatch, peer):
    item = asset(service)
    body = notification(item)
    seen = []
    guards = []
    for method in ("patch", "restore", "backup", "commit"):
        guard = Mock(side_effect=forbidden)
        monkeypatch.setattr(service.writer, method, guard)
        guards.append(guard)
    check = FilePolicy.check

    def checked(policy, *args):
        assert records(service)[-1]["status"] == "prepared"
        assert records(service)[-1]["request_id"] == request_id.get()
        return check(policy, *args)

    async def sync(path, digest, *, expected_context, started):
        assert expected_context == body["expected_context"]
        assert type(started) is float and started <= transport.monotonic()
        assert path == body["path"] and digest == body["sidecar_md5"]
        assert records(service)[-1]["status"] == "prepared"
        seen.append(request_id.get())
        return {**VERIFIED, "completed": True, "gui_verified": True}

    monkeypatch.setattr(FilePolicy, "check", checked)
    service.sync.sync_plugin.side_effect = sync
    token = request_id.set("parent-http-request")
    try:
        async with client(service, peer=peer) as connection:
            for _ in range(2):
                response = await connection.post("/sidecar/sync", json=body, headers=HEADERS)
                assert response.status_code == 200
                assert_verified(response.json())
                assert request_id.get() == "parent-http-request"
    finally:
        request_id.reset(token)
    assert len(set(seen)) == service.sync.sync_plugin.await_count == 2
    assert all(UUID(rid).version == 4 for rid in seen)
    rows = records(service)
    for rid in seen:
        group = [row for row in rows if row["request_id"] == rid]
        assert [row["status"] for row in group] == ["prepared", "parameters_verified"]
        assert group[-1]["catalog_verified"] is True
    assert body["path"] not in json.dumps(rows) and body["sidecar_md5"] not in json.dumps(rows)
    assert CONTEXT["catalog_id"] not in json.dumps(rows)
    assert CONTEXT["photo_id"] not in json.dumps(rows)
    assert "expected_context" not in json.dumps(rows) and "WhiteBalance" not in json.dumps(rows)
    assert item.xmp.read_bytes() == item.original
    service.sync.sync.assert_not_called()
    for guard in guards:
        guard.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("outcome", [
    {**VERIFIED, "dispatch_outcome": "dispatched"},
    {**MANUAL, "reason": "deadline_exceeded", "dispatched": True,
     "sidecar_verified": True, "dispatch_outcome": "unknown_outcome"},
    {**MANUAL, "status": "disabled", "reason": "auto_reread_disabled",
     "dispatch_outcome": "not_attempted"},
    {**MANUAL, "status": "unchanged", "reason": "no_file_change"},
])
async def test_http_large_observations_stay_in_sync_audit_not_receipt(service, outcome):
    directory = service.root.joinpath(*["private-evidence-" + "x" * 85] * 7)
    directory.mkdir(parents=True)
    item = asset(service, str(directory.relative_to(service.root) / "sample"))
    path = str(item.photo)
    assert 700 < len(path) <= 4096
    detailed = {
        **deepcopy(outcome), "elapsed_seconds": 59.75, "path": path, "paths": [path],
        "message": "private-message-" + path, "expected_context": deepcopy(CONTEXT),
        "observations": [{"seconds": i * 0.5, "metadata_status": {path: "has been changed"}}
                         for i in range(90)],
        "mismatches": {path: {"Exposure2012": {"sidecar": 1, "catalog": 0}}},
        "verified_fields": {path: ["Exposure2012"]},
        "future_private_field": {"backup_path": str(item.xmp) + ".bak"},
    }
    original = deepcopy(detailed)
    assert len(json.dumps(detailed, ensure_ascii=False).encode()) > MAX_BODY_BYTES

    async def sync(*args, **kwargs):
        # Model the synchronizer's own durable detailed record, not route-owned evidence.
        await anyio.to_thread.run_sync(service.server.audit.append, {
            "event": "sidecar/sync", "request_id": request_id.get(),
            "level": service.settings.level.value, **detailed,
        }, abandon_on_cancel=False)
        return detailed

    service.sync.sync_plugin.side_effect = sync
    response = await post(service, notification(item))
    result = response.json()
    expected = {key: outcome[key] for key in HTTP_RECEIPT_FIELDS}
    expected.update(message=VERIFIED_MESSAGE if outcome["status"] == "parameters_verified"
                    else sidecar_sync.MANUAL, elapsed_seconds=59.75)
    if "dispatch_outcome" in outcome:
        expected["dispatch_outcome"] = outcome["dispatch_outcome"]
    assert result == expected
    assert len(response.content) < 4096
    assert path not in response.text and CONTEXT["catalog_id"] not in response.text
    assert detailed == original  # Projection must not prune the service's audit evidence.
    rows = records(service)
    sync_record = next(row for row in rows if row["event"] == "sidecar/sync")
    assert {key: sync_record[key] for key in detailed} == detailed
    route_records = [row for row in rows if row["event"] == "http/sidecar/sync"]
    assert [row["status"] for row in route_records] == ["prepared", outcome["status"]]
    common = {"timestamp", "event", "operation", "request_id", "level", "status"}
    assert route_records[0].keys() == common
    assert route_records[1].keys() == common | {"catalog_verified"}
    assert route_records[1]["catalog_verified"] is outcome["catalog_verified"]
    assert len({row["request_id"] for row in rows}) == 1
    assert item.xmp.read_bytes() == item.original
    service.sync.sync_plugin.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("outcome", [VERIFIED, MANUAL,
                                     {**MANUAL, "status": "disabled",
                                      "reason": "auto_reread_disabled"}])
@pytest.mark.parametrize("message", [None, True, float("nan"), {}, [], "/private/path" * 8192],
                         ids=["null", "bool", "nan", "object", "array", "oversized-path"])
async def test_http_unknown_fields_and_arbitrary_messages_never_pass_through(
    service, outcome, message,
):
    private = object()  # The receipt must not even serialize unknown/non-JSON detail.
    source = {**outcome, "message": message, "completed": True, "gui_verified": True,
              "observations": private, "mismatches": private, "expected_context": private,
              "verified_fields": private, "path": private, "unknown_field": private}
    service.sync.sync_plugin.return_value = source
    result = (await post(service, notification(asset(service)))).json()
    expected = {key: outcome[key] for key in HTTP_RECEIPT_FIELDS}
    expected["message"] = (VERIFIED_MESSAGE if outcome["status"] == "parameters_verified"
                           else sidecar_sync.MANUAL)
    assert result == expected
    assert source["unknown_field"] is source["observations"] is private
    assert source["message"] is message
    assert source["completed"] is source["gui_verified"] is True


@pytest.mark.anyio
@pytest.mark.parametrize("value,allowed", [
    *[(value, True) for value in ("dispatched", "blocked", "unknown", "unknown_outcome",
                                  "not_attempted")],
    *[(value, False) for value in (None, True, 1, {}, [], "", "DISPATCHED", "completed",
                                   "/private/path")],
    pytest.param("unknown" * 8192, False, id="oversized"),
])
async def test_http_dispatch_outcome_allowlist(service, value, allowed):
    service.sync.sync_plugin.return_value = {**MANUAL, "dispatch_outcome": value}
    result = (await post(service, notification(asset(service)))).json()
    assert result == {**MANUAL, **({"dispatch_outcome": value} if allowed else {})}


@pytest.mark.anyio
@pytest.mark.parametrize("value,allowed", [
    *[(value, True) for value in (0, 1, 59.75, -0.5, 1e308, 10**308)],
    *[(value, False) for value in (None, True, False, "1.5", {}, [], float("nan"),
                                   float("inf"), -float("inf"), 10**400)],
])
async def test_http_elapsed_seconds_is_optional_finite_number_not_bool(service, value, allowed):
    service.sync.sync_plugin.return_value = {**VERIFIED, "elapsed_seconds": value}
    result = (await post(service, notification(asset(service)))).json()
    assert result == {**VERIFIED, "message": VERIFIED_MESSAGE,
                      **({"elapsed_seconds": value} if allowed else {})}


@pytest.mark.anyio
@pytest.mark.parametrize("outcome,fallback", [
    (VERIFIED, "gui_confirmation_pending"), (MANUAL, "sync_failed"),
    ({**MANUAL, "status": "disabled"}, "auto_reread_disabled"),
    ({**MANUAL, "status": "unchanged"}, "no_file_change"),
])
@pytest.mark.parametrize("reason", [None, True, {}, [], "/private/path", "secret " * 16384,
                                    "reason\nprivate", "a" * 129],
                         ids=["null", "bool", "object", "array", "path", "oversized", "newline",
                              "over-code-limit"])
async def test_http_reason_is_a_bounded_code_not_freeform_detail(
    service, outcome, fallback, reason,
):
    service.sync.sync_plugin.return_value = {**outcome, "reason": reason}
    result = (await post(service, notification(asset(service)))).json()
    assert result["reason"] == fallback
    assert all(result[key] is outcome[key] for key in EVIDENCE)
    assert result["status"] == outcome["status"]


@pytest.mark.anyio
@pytest.mark.parametrize("reason", ["a", "a" * 128, "catalog_sidecar_conflict_outside_write"])
async def test_http_reason_valid_code_boundary(service, reason):
    service.sync.sync_plugin.return_value = {**MANUAL, "reason": reason}
    result = (await post(service, notification(asset(service)))).json()
    assert result == {**MANUAL, "reason": reason}


@pytest.mark.anyio
@pytest.mark.parametrize("extra", [0, 1])
async def test_http_exact_body_limit(service, extra):
    item = asset(service)
    body = json.dumps(notification(item)).encode()
    body += b" " * (MAX_BODY_BYTES + extra - len(body))
    async with client(service) as connection:
        response = await connection.post("/sidecar/sync", content=body, headers=HEADERS)
    if extra:
        assert_http_error(response, service, 413, "payload_too_large")
        service.sync.sync_plugin.assert_not_called()
    else:
        assert response.status_code == 200
        assert_verified(response.json())
        service.sync.sync_plugin.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("phase", ["rejected", "prepared", "completion"])
@pytest.mark.parametrize("error", [OSError, RuntimeError])
async def test_http_audit_failure_fail_closed_and_no_success(service, monkeypatch, phase, error):
    item = asset(service)
    append = service.server.audit.append
    attempts = []
    loop_thread = get_ident()

    def audit(record):
        assert get_ident() != loop_thread
        attempts.append(record)
        assert record["request_id"] == request_id.get()
        should_fail = ((phase == "rejected" and record["event"] == "http/rejected")
                       or (phase == "prepared" and record["status"] == "prepared")
                       or (phase == "completion" and record["status"] == "parameters_verified"))
        if should_fail:
            raise error("private-audit-failure-marker")
        append(record)

    monkeypatch.setattr(service.server.audit, "append", audit)
    check = (Mock(wraps=transport.FilePolicy) if phase == "completion"
             else Mock(side_effect=forbidden))
    monkeypatch.setattr(transport, "FilePolicy", check)
    token = request_id.set("parent-audit-request")
    try:
        async with client(service) as connection:
            response = await connection.post("/sidecar/sync", json=notification(item), headers={
                **HEADERS, **({"Origin": "null"} if phase == "rejected" else {}),
            })
        assert request_id.get() == "parent-audit-request"
    finally:
        request_id.reset(token)
    assert response.status_code == 200
    reason = {"rejected": "rejection_audit_failed", "prepared": "prepared_audit_failed",
              "completion": "completion_audit_failed"}[phase]
    assert_manual(response.json(), reason=reason, dispatched=phase == "completion")
    assert service.sync.sync_plugin.await_count == (1 if phase == "completion" else 0)
    if phase != "completion":
        check.assert_not_called()
    assert len({row["request_id"] for row in attempts}) == 1
    assert item.xmp.read_bytes() == item.original
    assert "private-audit-failure-marker" not in response.text + json.dumps(records(service))


@pytest.mark.anyio
async def test_http_body_timeout_rejects_without_file_access(service, no_http_file_access):
    async def body():
        yield b"{"
        raise TimeoutError("private stream timeout")

    async with client(service) as connection:
        response = await connection.post("/sidecar/sync", content=body(), headers=HEADERS)
    assert_http_error(response, service)
    assert "private stream timeout" not in response.text + json.dumps(records(service))


@pytest.mark.anyio
@pytest.mark.parametrize("via", ["single", "http"])
async def test_manual_result_preserves_dispatch_and_independent_file_evidence(service, via):
    item = asset(service)
    manual = {**MANUAL, "dispatched": True, "sidecar_verified": True,
              "reason": "deadline_exceeded"}
    service.sync.sync.return_value = service.sync.sync_plugin.return_value = manual
    if via == "single":
        result = (await patch(service, item))["sync"]
    else:
        result = (await post(service, notification(item))).json()
    assert_manual(result, reason="deadline_exceeded", dispatched=True)
    assert result["sidecar_verified"] is True
    assert result == manual


@pytest.mark.anyio
@pytest.mark.parametrize("phase", ["started", "ok"])
async def test_tool_audit_failure_preserves_write_outcome_without_retry(
    service, monkeypatch, phase,
):
    item = asset(service)
    append = service.server.audit.append

    def audit(record):
        if record.get("event") == "tools/call" and record["status"] == phase:
            raise OSError("audit unavailable")
        append(record)

    monkeypatch.setattr(service.server.audit, "append", audit)
    if phase == "started":
        with pytest.raises(OSError):
            await patch(service, item)
        service.sync.sync.assert_not_called()
        assert item.xmp.read_bytes() == item.original
        assert not list(service.root.rglob("*.bak"))
    else:
        response = await service.server.call_tool("xmp", {
            "action": "patch", "path": str(item.xmp), "params": {"Exposure2012": 1},
        })
        assert response.isError
        assert response.structuredContent["audit_status"] == "completion_failed"
        result = response.structuredContent["result"]
        assert result["changed"] is True
        assert Path(result["backup_path"]).read_bytes() == item.original
        assert result["after_revision"] == revision(item.xmp.read_bytes())
        service.sync.sync.assert_awaited_once()
    assert request_id.get() is None


@pytest.mark.anyio
@pytest.mark.parametrize("automatic", [True, False])
async def test_m3_explicit_reread_keeps_default_dry_run_independent_of_d4(
    service_factory, monkeypatch, automatic,
):
    service = service_factory(auto_reread=automatic)
    item = asset(service)
    rereader = Mock(return_value={"status": "dry_run", "completed": False})
    monkeypatch.setattr(reread.LightroomRereader, "reread", rereader)
    result = payload(await service.server.call_tool("catalog", {
        "action": "reread", "path": str(item.photo),
    }))
    assert result == {"status": "dry_run", "completed": False}
    rereader.assert_called_once_with(str(item.photo), True, None)
    service.sync.sync.assert_not_called()
    service.sync.sync_plugin.assert_not_called()
    assert item.xmp.read_bytes() == item.original


def test_cli_help_describes_conservative_preflight(monkeypatch, capsys):
    create = Mock(side_effect=forbidden)
    monkeypatch.setattr(server_module, "create_server", create)
    with pytest.raises(SystemExit) as error:
        server_module.main(["--help"])
    assert error.value.code == 0
    output = capsys.readouterr().out
    assert "可映射标量" in output and "未知/结构设置拒绝重读" in output
    assert "不宣称消冲突" in output
    create.assert_not_called()


@pytest.mark.anyio
async def test_http_old_two_field_body_rejected_before_sdk_state(service, no_http_file_access):
    item = asset(service)
    body = notification(item)
    body.pop("expected_context")
    response = await post(service, body)
    assert_http_error(response, service)
    assert item.xmp.read_bytes() == item.original
    assert len(records(service)) == 1  # Rejected, not prepared or SDK-observed.


@pytest.mark.anyio
@pytest.mark.parametrize("context", [
    None, True, False, 0, "context", [], {},
    *[{k: v for k, v in CONTEXT.items() if k != missing}
      for missing in ("catalog_id", "photo_id", "settings")],
    {**CONTEXT, "path": "/injected.NEF"}, {**CONTEXT, "instance_id": "injected"},
    {**CONTEXT, "extra": "private-marker"},
])
async def test_http_context_exact_schema(service, no_http_file_access, context):
    item = asset(service)
    body = {**notification(item), "expected_context": context}
    response = await post(service, body)
    assert_http_error(response, service)
    assert CONTEXT["catalog_id"] not in json.dumps(records(service))


@pytest.mark.anyio
@pytest.mark.parametrize("field", ["catalog_id", "photo_id"])
@pytest.mark.parametrize("value", [
    None, True, False, 0, 1, 1.0, [], {}, "", "x" * 4097, "id\x00", "id\n", "id\x7f",
])
async def test_http_context_identity_requires_bounded_nonempty_strings(
    service, no_http_file_access, field, value,
):
    body = notification(asset(service))
    body["expected_context"][field] = value
    assert_http_error(await post(service, body), service)


@pytest.mark.anyio
@pytest.mark.parametrize("value", [None, True, False, 0, 1, "settings", [], [0]])
async def test_http_context_settings_requires_object(service, no_http_file_access, value):
    body = notification(asset(service))
    body["expected_context"]["settings"] = value
    assert_http_error(await post(service, body), service)


@pytest.mark.anyio
@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity", "1e999", "-1e999", "9" * 400])
@pytest.mark.parametrize("nested", [False, True])
async def test_http_context_rejects_nonfinite_at_every_depth(
    service, no_http_file_access, value, nested,
):
    body = notification(asset(service))
    body["expected_context"]["settings"] = {"private-numeric-field": (
        [{"value": "NONFINITE"}] if nested else "NONFINITE"
    )}
    raw = json.dumps(body).replace('"NONFINITE"', value).encode()
    async with client(service) as connection:
        response = await connection.post("/sidecar/sync", content=raw, headers=HEADERS)
    assert_http_error(response, service)
    assert "private-numeric-field" not in response.text + json.dumps(records(service))


@pytest.mark.anyio
@pytest.mark.parametrize("duplicate", ["catalog_id", "photo_id", "settings", "Exposure2012"])
async def test_http_context_duplicate_fields_never_reach_preflight(
    service, no_http_file_access, duplicate,
):
    raw = json.dumps(notification(asset(service)))
    key = json.dumps(duplicate)
    raw = raw.replace(key + ":", key + ': null, ' + key + ":", 1)
    async with client(service) as connection:
        response = await connection.post("/sidecar/sync", content=raw.encode(), headers=HEADERS)
    assert_http_error(response, service)


@pytest.mark.anyio
@pytest.mark.parametrize("field", ["catalog_id", "photo_id", "settings-key", "settings-value"])
async def test_http_context_rejects_unpaired_unicode_surrogates(
    service, no_http_file_access, field,
):
    body = notification(asset(service))
    if field in {"catalog_id", "photo_id"}:
        body["expected_context"][field] = "\ud800"
    else:
        body["expected_context"]["settings"] = (
            {"\ud800": 0} if field == "settings-key" else {"value": "\ud800"}
        )
    async with client(service) as connection:
        response = await connection.post("/sidecar/sync", content=json.dumps(body).encode(),
                                         headers=HEADERS)
    assert_http_error(response, service)


def nested_settings(depth, kind):
    value = 0
    for _ in range(depth - 1):
        value = {"value": value} if kind == "dict" else [value]
    return {"nested": value}


@pytest.mark.anyio
@pytest.mark.parametrize("depth", [63, 64, 65])
@pytest.mark.parametrize("kind", ["dict", "list"])
async def test_http_context_settings_depth_boundary(service, depth, kind):
    body = notification(asset(service))
    body["expected_context"]["settings"] = nested_settings(depth, kind)
    # Bounded JSON can reach the service, but structured SDK settings are not
    # thereby approved for reread. The service owns that conservative preflight.
    service.sync.sync_plugin.return_value = {**MANUAL, "reason": "unsupported_settings"}
    response = await post(service, body)
    if depth > 64:
        assert_http_error(response, service)
        service.sync.sync_plugin.assert_not_called()
    else:
        assert_manual(response.json(), reason="unsupported_settings", dispatched=False)
        service.sync.sync_plugin.assert_awaited_once()
        assert service.sync.sync_plugin.await_args.kwargs["expected_context"] == (
            body["expected_context"]
        )


@pytest.mark.anyio
@pytest.mark.parametrize("sdk_settings", [{}, {
    "Exposure2012": 0.5, "integer": -1, "null": None, "boolean": False,
    "unicode": "测试", "array": [True, 0, "value"], "object": {"key": 1},
}])
async def test_http_context_passed_whole_without_filtering_or_coercion(service, sdk_settings):
    body = notification(asset(service))
    body["expected_context"] = {"catalog_id": "c" * 4096, "photo_id": "p" * 4096,
                                "settings": sdk_settings}
    service.sync.sync_plugin.return_value = {**MANUAL, "reason": "unsupported_settings"}
    response = await post(service, body)
    assert_manual(response.json(), reason="unsupported_settings", dispatched=False)
    context = service.sync.sync_plugin.await_args.kwargs["expected_context"]
    assert context == body["expected_context"]
    if sdk_settings:
        assert type(context["settings"]["boolean"]) is bool
        assert type(context["settings"]["integer"]) is int
    assert "expected_context" not in json.dumps(records(service))


@pytest.mark.anyio
@pytest.mark.parametrize("extra", [0, 1])
async def test_http_context_counts_toward_whole_64k_limit(service, extra):
    body = notification(asset(service))
    body["expected_context"]["settings"] = {"opaque": ""}
    size = len(json.dumps(body).encode())
    body["expected_context"]["settings"]["opaque"] = "x" * (MAX_BODY_BYTES - size + extra)
    raw = json.dumps(body).encode()
    assert len(raw) == MAX_BODY_BYTES + extra
    service.sync.sync_plugin.return_value = {**MANUAL, "reason": "unsupported_settings"}
    async with client(service) as connection:
        response = await connection.post("/sidecar/sync", content=raw, headers=HEADERS)
    if extra:
        assert_http_error(response, service, 413, "payload_too_large")
        service.sync.sync_plugin.assert_not_called()
    else:
        assert_manual(response.json(), reason="unsupported_settings", dispatched=False)
        service.sync.sync_plugin.assert_awaited_once()


@pytest.mark.anyio
async def test_http_started_budget_includes_body_validation_and_file_gate(service, monkeypatch):
    item = asset(service)
    body = notification(item)
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(transport, "monotonic", lambda: clock.now)
    validate = transport.checked_sync_context
    check = FilePolicy.check

    def validate_context(context):
        clock.now += 2
        return validate(context)

    def check_file(policy, *args):
        clock.now += 1
        return check(policy, *args)

    async def chunks():
        clock.now += 5
        yield json.dumps(body).encode()

    async def sync(path, digest, *, expected_context, started):
        assert started == 100.0 and clock.now >= 108.0
        assert path == str(item.photo) and digest == body["sidecar_md5"]
        assert expected_context == body["expected_context"]
        return deepcopy(VERIFIED)

    monkeypatch.setattr(transport, "checked_sync_context", validate_context)
    monkeypatch.setattr(FilePolicy, "check", check_file)
    service.sync.sync_plugin.side_effect = sync
    async with client(service) as connection:
        response = await connection.post("/sidecar/sync", content=chunks(), headers=HEADERS)
    assert_verified(response.json())
    service.sync.sync_plugin.assert_awaited_once()


class DisconnectASGI:
    """Inject actual ASGI disconnect messages, not a mocked Request predicate."""

    def __init__(self, app):
        self.app = app
        self.disconnected = False
        self.body_complete = False
        self.polls = 0
        self.delivered = anyio.Event()
        self.polled_three_times = anyio.Event()

    async def __call__(self, scope, receive, send):
        async def messages():
            if self.body_complete:
                self.polls += 1
                if self.polls >= 3:
                    self.polled_three_times.set()
                if self.disconnected:
                    self.delivered.set()
                    return {"type": "http.disconnect"}
            message = await receive()
            if message["type"] == "http.request" and not message.get("more_body", False):
                self.body_complete = True
            return message

        await self.app(scope, messages, send)


@pytest.mark.anyio
async def test_http_already_disconnected_does_not_start_files_or_sync(
    service, no_http_file_access,
):
    app = DisconnectASGI(service.app)
    app.disconnected = True
    async with client(service, app=app) as connection:
        response = await connection.post("/sidecar/sync", json=notification(asset(service)),
                                         headers=HEADERS)
    assert app.delivered.is_set()
    assert_manual(response.json(), reason="client_disconnected", dispatched=False)
    assert records(service)[-1]["catalog_verified"] is False
    assert request_id.get() is None


@pytest.mark.anyio
async def test_http_disconnect_cancels_pre_dispatch_and_preserves_context(service):
    item = asset(service)
    app = DisconnectASGI(service.app)
    entered, cancelled, done = anyio.Event(), anyio.Event(), anyio.Event()
    dispatch = Mock(side_effect=forbidden)
    responses, identifiers = [], []

    async def sync(path, digest, *, expected_context, started):
        identifiers.append(request_id.get())
        entered.set()
        try:
            await anyio.sleep_forever()  # The bounded pre-dispatch wait being cancelled.
            dispatch()
        except anyio.get_cancelled_exc_class():
            cancelled.set()
            raise
        return deepcopy(VERIFIED)

    async def run(connection):
        token = request_id.set("disconnect-caller")
        try:
            responses.append(await connection.post("/sidecar/sync", json=notification(item),
                                                   headers=HEADERS))
            assert request_id.get() == "disconnect-caller"
        finally:
            request_id.reset(token)
            done.set()

    service.sync.sync_plugin.side_effect = sync
    with anyio.fail_after(5):
        async with client(service, app=app) as connection, anyio.create_task_group() as tasks:
            tasks.start_soon(run, connection)
            await entered.wait()
            app.disconnected = True
            await app.delivered.wait()
            await done.wait()
    assert cancelled.is_set()
    dispatch.assert_not_called()
    service.sync.sync_plugin.assert_awaited_once()
    assert_manual(responses[0].json(), reason="client_disconnected")
    assert item.xmp.read_bytes() == item.original
    assert all(row["request_id"] == identifiers[0] for row in records(service))
    assert records(service)[-1]["status"] == "manual_sync_required"


@pytest.mark.anyio
@pytest.mark.parametrize("phase", ["file-gate", "sync-worker"])
async def test_http_disconnect_waits_for_thread_then_blocks_new_work(service, monkeypatch, phase):
    item = asset(service)
    app = DisconnectASGI(service.app)
    entered, done = anyio.Event(), anyio.Event()
    release, exited = Event(), Event()
    dispatch = Mock(side_effect=forbidden)
    responses = []

    def worker():
        anyio.from_thread.run_sync(entered.set)
        try:
            assert release.wait(timeout=5), "test worker was not released"
        finally:
            exited.set()

    if phase == "file-gate":
        def policy(config):
            worker()
            return FilePolicy(config)
        monkeypatch.setattr(transport, "FilePolicy", policy)
    else:
        async def sync(*args, **kwargs):
            await anyio.to_thread.run_sync(worker, abandon_on_cancel=False)
            await anyio.lowlevel.checkpoint()
            dispatch()
            return deepcopy(VERIFIED)
        service.sync.sync_plugin.side_effect = sync

    async def run(connection):
        try:
            responses.append(await connection.post("/sidecar/sync", json=notification(item),
                                                   headers=HEADERS))
        finally:
            done.set()

    with anyio.fail_after(5):
        async with client(service, app=app) as connection, anyio.create_task_group() as tasks:
            tasks.start_soon(run, connection)
            try:
                await entered.wait()
                app.disconnected = True
                await app.delivered.wait()
                await anyio.sleep(0.05)
                assert not done.is_set() and not exited.is_set()  # Never abandon the worker.
            finally:
                release.set()
            await done.wait()
    assert exited.is_set()
    dispatch.assert_not_called()
    assert service.sync.sync_plugin.await_count == (0 if phase == "file-gate" else 1)
    assert_manual(responses[0].json(), reason="client_disconnected",
                  dispatched=False if phase == "file-gate" else None)
    assert item.xmp.read_bytes() == item.original


@pytest.mark.anyio
@pytest.mark.parametrize("phase", ["rejected", "prepared", "completion"])
async def test_http_audit_worker_is_awaited_on_external_cancel(service, monkeypatch, phase):
    item = asset(service)
    entered, done = anyio.Event(), anyio.Event()
    release, exited = Event(), Event()
    scopes, cancelled, attempts = [], [], []
    append = service.server.audit.append
    loop_thread = get_ident()

    def audit(record):
        assert get_ident() != loop_thread
        assert record["request_id"] == request_id.get() != "audit-caller"
        attempts.append(record)
        if (record["event"] == "http/rejected" if phase == "rejected" else
                record["status"] == ("prepared" if phase == "prepared" else "parameters_verified")):
            anyio.from_thread.run_sync(entered.set)
            try:
                assert release.wait(timeout=5), "test audit worker was not released"
                append(record)
            finally:
                exited.set()
        else:
            append(record)

    async def run(connection):
        token = request_id.set("audit-caller")
        try:
            with anyio.CancelScope() as scope:
                scopes.append(scope)
                try:
                    await connection.post("/sidecar/sync", json=notification(item), headers={
                        **HEADERS, **({"Origin": "null"} if phase == "rejected" else {}),
                    })
                except anyio.get_cancelled_exc_class():
                    cancelled.append(True)
                    raise
                pytest.fail("cancelled audit must not return a success or start later work")
            assert request_id.get() == "audit-caller"
        finally:
            request_id.reset(token)
            done.set()

    monkeypatch.setattr(service.server.audit, "append", audit)
    with anyio.fail_after(5):
        async with client(service) as connection, anyio.create_task_group() as tasks:
            tasks.start_soon(run, connection)
            try:
                await entered.wait()
                scopes[0].cancel()
                await anyio.sleep(0.05)
                assert not done.is_set() and not exited.is_set()
            finally:
                release.set()
            await done.wait()
    assert cancelled == [True] and exited.is_set()
    assert service.sync.sync_plugin.await_count == (1 if phase == "completion" else 0)
    assert len(attempts) == (2 if phase == "completion" else 1)
    assert len({row["request_id"] for row in attempts}) == 1
    assert request_id.get() is None
    assert item.xmp.read_bytes() == item.original


@pytest.mark.anyio
async def test_http_disconnect_during_prepared_audit_blocks_file_and_sync_work(
    service, no_http_file_access, monkeypatch,
):
    item = asset(service)
    app = DisconnectASGI(service.app)
    entered, done = anyio.Event(), anyio.Event()
    release, exited = Event(), Event()
    responses = []
    append = service.server.audit.append

    def audit(record):
        if record["status"] == "prepared":
            anyio.from_thread.run_sync(entered.set)
            try:
                assert release.wait(timeout=5), "test audit worker was not released"
                append(record)
            finally:
                exited.set()
        else:
            append(record)

    async def run(connection):
        try:
            responses.append(await connection.post("/sidecar/sync", json=notification(item),
                                                   headers=HEADERS))
        finally:
            done.set()

    monkeypatch.setattr(service.server.audit, "append", audit)
    with anyio.fail_after(5):
        async with client(service, app=app) as connection, anyio.create_task_group() as tasks:
            tasks.start_soon(run, connection)
            try:
                await entered.wait()
                app.disconnected = True
                await anyio.sleep(0.05)
                assert not done.is_set() and not exited.is_set()
            finally:
                release.set()
            await done.wait()
    assert exited.is_set() and app.delivered.is_set()
    assert_manual(responses[0].json(), reason="client_disconnected", dispatched=False)
    assert [row["status"] for row in records(service)] == ["prepared", "manual_sync_required"]


@pytest.mark.anyio
@pytest.mark.parametrize("phase", ["prepared", "completion"])
async def test_http_blocked_audit_does_not_starve_another_requests_watchdog(
    service, monkeypatch, phase,
):
    item = asset(service)
    watched = DisconnectASGI(service.app)
    sync_entered, sync_cancelled, audit_entered = anyio.Event(), anyio.Event(), anyio.Event()
    release, audit_exited = Event(), Event()
    done = [anyio.Event(), anyio.Event()]
    identifiers, responses = {}, {}
    dispatch = Mock(side_effect=forbidden)
    append = service.server.audit.append

    def audit(record):
        is_blocked_request = ("watched" in identifiers
                              and record["request_id"] != identifiers["watched"])
        if is_blocked_request and record["status"] == (
            "prepared" if phase == "prepared" else "parameters_verified"
        ):
            anyio.from_thread.run_sync(audit_entered.set)
            try:
                assert release.wait(timeout=5), "test audit worker was not released"
                append(record)
            finally:
                audit_exited.set()
        else:
            append(record)

    async def sync(*args, **kwargs):
        if "watched" in identifiers:
            return deepcopy(VERIFIED)  # Second request stalls only at the chosen audit.
        identifiers["watched"] = request_id.get()
        sync_entered.set()
        try:
            await anyio.sleep_forever()
            dispatch()
        except anyio.get_cancelled_exc_class():
            sync_cancelled.set()
            raise

    async def run(connection, index):
        try:
            responses[index] = await connection.post("/sidecar/sync", json=notification(item),
                                                      headers=HEADERS)
        finally:
            done[index].set()

    monkeypatch.setattr(service.server.audit, "append", audit)
    service.sync.sync_plugin.side_effect = sync
    with anyio.fail_after(5):
        async with client(service, app=watched) as first, httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{service.settings.port}", trust_env=False,
            transport=httpx.ASGITransport(app=service.app),
        ) as second, anyio.create_task_group() as tasks:
            tasks.start_soon(run, first, 0)
            await sync_entered.wait()
            tasks.start_soon(run, second, 1)
            try:
                await audit_entered.wait()
                watched.disconnected = True
                await watched.delivered.wait()
                await sync_cancelled.wait()
                await done[0].wait()
                assert not done[1].is_set() and not audit_exited.is_set()
            finally:
                release.set()
            await done[1].wait()
    assert audit_exited.is_set()
    dispatch.assert_not_called()
    assert_manual(responses[0].json(), reason="client_disconnected")
    assert_verified(responses[1].json())
    assert service.sync.sync_plugin.await_count == 2
    watched_records = [row for row in records(service)
                       if row["request_id"] == identifiers["watched"]]
    assert [row["status"] for row in watched_records] == ["prepared", "manual_sync_required"]
    assert watched_records[-1]["catalog_verified"] is False


@pytest.mark.anyio
async def test_http_no_disconnect_message_does_not_cancel_and_stops_watchdog(service):
    item = asset(service)
    app = DisconnectASGI(service.app)
    cancelled = []

    async def sync(*args, **kwargs):
        try:
            await app.polled_three_times.wait()  # Normal ASGI receive remains pending.
        except anyio.get_cancelled_exc_class():
            cancelled.append(True)
            raise
        return deepcopy(VERIFIED)

    service.sync.sync_plugin.side_effect = sync
    with anyio.fail_after(5):
        async with client(service, app=app) as connection:
            response = await connection.post("/sidecar/sync", json=notification(item),
                                             headers=HEADERS)
    assert_verified(response.json())
    assert not cancelled and not app.delivered.is_set()
    assert app.polls >= 3
    polls = app.polls
    await anyio.sleep(0.15)
    assert app.polls == polls  # No leaked task observing the completed response as disconnect.
    service.sync.sync_plugin.assert_awaited_once()
