"""M5 develop wiring contracts: synthetic files, mocked bridge, no Lightroom or GUI."""

import asyncio
import base64
import copy
import hashlib
import json
import os
import socket
import subprocess
from dataclasses import FrozenInstanceError, replace
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import httpx
import jsonschema
import pytest
from mcp.server.fastmcp.exceptions import ToolError
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import CallToolResult, ImageContent, TextContent
from PIL import Image
from test_bridge import (
    P8_BAD_TARGETS,
    P8_MODES,
    P8_TARGETS,
    PORT,
    PREVIEW_PROVENANCE,
    PREVIEW_PROVENANCE_FORGERIES,
    finish,
    p8_snapshot,
    p8_success,
    poll,
    prepare,
    running,
    seed_p8,
    terminal_apply,
)
from test_params import (
    A_RANGES,
    B_BAD_TARGETS,
    B_LINEAR,
    B_NAMES,
    B_NONEDITABLE_CURVES,
    B_TARGET,
    C_RANGES,
    LUA_RANGES,
)

from palantir_mcp import server as server_module
from palantir_mcp.audit import request_id, safe_arguments
from palantir_mcp.bridge import (
    MAX_PREVIEW_BYTES,
    PHOTO_TYPES,
    BridgeError,
    validate_preview,
    validate_selection,
)
from palantir_mcp.params import PARAMETERS, current_params, profile_observations
from palantir_mcp.settings import Level, Settings

REJECTIONS = (jsonschema.ValidationError, ToolError)
TOKEN = "private-snapshot-token"
OPERATION = "apply_operation-1"


@pytest.fixture(autouse=True)
def offline_only(monkeypatch):
    async_client = httpx.AsyncClient

    def forbidden(*args, **kwargs):
        pytest.fail("Bridge wiring tests must never use real HTTP, processes, or GUI")

    for owner, names in (
        (socket.socket, ("connect", "connect_ex")),
        (httpx, ("AsyncClient", "Client")),
        (subprocess, ("Popen", "run", "call", "check_call", "check_output")),
        (os, ("system",)),
        (server_module.Catalog, ("scan", "photo")),
        (server_module.LightroomRereader, ("reread",)),
        (server_module.ExifTool, ("_run",)),
        (server_module.XmpWriter, ("patch", "restore", "backup", "commit")),
    ):
        for name in names:
            monkeypatch.setattr(owner, name, forbidden)
    monkeypatch.setattr(server_module.ExifTool, "version", lambda self: "offline-exiftool")
    return async_client  # ASGI-only tests can inject a transport; sockets remain forbidden.


def job_response(action, *, path=None, request_id=None, params=None, expected_token=None,
                 changed=True, job_action="snapshot"):
    """Complete protocol fixtures; no partial ok=true mocks outside rejection tests."""
    if action == "status":
        return {"ok": True, "code": "ok", "protocol": 1, "server_epoch": "epoch-1",
                "level": "patch", "instance_id": "instance-1", "connected": True,
                "busy": False, "storage_healthy": True}
    applied = action == "apply" or (action == "result" and job_action == "apply")
    path = str(Path(path).resolve())
    targets = {p.name: 0 for p in PARAMETERS} | {"Temp": 5500, "Tint": 5}
    if applied:
        targets.update(params or {"Exposure2012": 0.75})
    raw = {p.sdk or p.name: targets[p.name] for p in PARAMETERS}
    raw.update(WhiteBalance="Custom", ToneCurve=[0, 0, 255, 255], AutoLateralCA=True)
    snapshot = {
        "catalog_id": "catalog-1", "photo_id": "copy-1" if applied and changed else "original-1",
        "path": path, "is_virtual_copy": applied and changed,
        "copy_name": "working copy" if applied and changed else "",
        "settings": raw, "params": targets, "expected_token": "returned-token",
        "instance_id": "instance-1", "lastEditTime": 100.5, "editCount": 2,
    }
    if not applied:
        snapshot["profile_observations"] = profile_observations(raw)
    result = {"ok": True, "code": "ok", "path": path,
              "request_id": request_id or "snapshot_generated-1", "snapshot": snapshot}
    if applied:
        result["changed"] = changed
        if changed:
            result.update(source={"catalog_id": "catalog-1", "photo_id": "original-1",
                                  "path": path}, backup_path="/bridge/backups/operation.json",
                          sdk_verified=True, history_verified=False, preview_verified=False)
    return result


@pytest.mark.anyio
@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("raw", [{}, {"CameraProfile": "Vendor", "Look": "Unknown Look"},
                                 {"CameraProfile": "Vendor", "Look": {"Name": "X", "Amount": 1}},
                                 {"CameraProfile": None, "Look": False},
                                 {"Look": "x" * 1025}])
async def test_p21_snapshot_optional_observations_and_legacy_projection(
    settings, photos, bridge, legacy, raw,
):
    payload = job_response("snapshot", path=photos.photo)
    snap = payload["snapshot"]
    snap["settings"].update(raw)
    snap["params"] = current_params(snap["settings"])
    expected = profile_observations(snap["settings"])
    if legacy:
        snap.pop("profile_observations")
    else:
        snap["profile_observations"] = expected
    original = copy.deepcopy(payload)
    bridge.call.return_value = payload
    result = await configured_server(settings, photos).call_tool(
        "develop", arguments("snapshot", photos))
    assert not result.isError, result.content
    assert result.structuredContent["snapshot"] == {**snap, "profile_observations": expected}
    assert payload == original  # Projection never backfills/mutates the receipt.
    assert "Look" not in result.structuredContent["snapshot"]["params"]
    bridge.call.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["bool-number", "injected", "unknown-value", "missing",
                                 "bytes", "deep", "wrong-profile", "false-verification"])
async def test_p21_snapshot_refuses_forged_observations(settings, photos, bridge, case):
    payload = job_response("snapshot", path=photos.photo)
    snap = payload["snapshot"]
    snap["settings"].update(CameraProfile="Vendor", Look={"Name": "X", "Amount": 1})
    snap["params"] = current_params(snap["settings"])
    block = snap["profile_observations"] = profile_observations(snap["settings"])
    if case == "bool-number":
        block["Look"]["value"]["Amount"] = True
    elif case == "injected":
        block["Look"]["writable"] = True
    elif case == "unknown-value":
        block["Look"]["status"] = "unknown"
    elif case == "missing":
        del block["CameraProfile"]
    elif case == "bytes":
        block["Look"]["value"]["Name"] = b"X"
    elif case == "deep":
        deep = block["Look"]["value"]
        for _ in range(70):
            deep["next"] = {}
            deep = deep["next"]
    elif case == "wrong-profile":
        block["CameraProfile"]["value"] = "Invented"
    else:
        block["host_verified"] = True
    bridge.call.return_value = payload
    result = await configured_server(settings, photos).call_tool(
        "develop", arguments("snapshot", photos))
    assert result.isError and result.structuredContent["code"] == "bridge_invalid_response"
    assert result.structuredContent["may_have_written"] is False
    assert "snapshot" not in result.structuredContent


def b_curved_response(action, photos, name, values, *, params=None, mode="Custom", changed=True):
    payload = job_response(action, path=photos.photo, request_id=OPERATION,
                           params=params, job_action="apply" if action == "result" else "snapshot",
                           changed=changed)
    payload["snapshot"]["settings"].update({name: list(values), "ToneCurveName2012": mode})
    payload["snapshot"]["params"][name] = list(values)
    return payload


@pytest.mark.anyio
@pytest.mark.parametrize("name", B_NAMES)
@pytest.mark.parametrize("observed", [B_LINEAR, B_TARGET, *B_NONEDITABLE_CURVES])
async def test_b_public_develop_snapshot_keeps_structural_readonly_curves(
    settings, photos, bridge, name, observed,
):
    server = configured_server(settings, photos)
    payload = b_curved_response("snapshot", photos, name, observed, mode="Linear")
    bridge.call.return_value = copy.deepcopy(payload)
    async with create_connected_server_and_client_session(server) as session:
        result = await session.call_tool("develop", arguments("snapshot", photos))
    assert not result.isError, result.content
    assert result.structuredContent == payload
    assert set(result.structuredContent["snapshot"]["params"]) & set(B_NAMES) == {name}
    bridge.call.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("name", B_NAMES)
@pytest.mark.parametrize("changed", [False, True])
async def test_b_public_develop_confirmed_apply_and_result_preserve_curve_readback(
    settings, photos, bridge, name, changed,
):
    server = configured_server(settings, photos)
    params = {name: list(B_TARGET), "Dehaze": 10}
    args = {**arguments("apply", photos), "params": params, "confirmed": True}
    payload = b_curved_response("apply", photos, name, B_TARGET, params=params, changed=changed)
    bridge.call.return_value = copy.deepcopy(payload)
    async with create_connected_server_and_client_session(server) as session:
        result = await session.call_tool("develop", args)
        assert not result.isError, result.content
        assert result.structuredContent == payload
        bridge.call.assert_awaited_once_with("apply", path=str(photos.photo), request_id=OPERATION,
                                            expected_token=TOKEN, params=params, confirmed=True)
        fetched = await session.call_tool("develop", arguments("result", photos))
        assert not fetched.isError and fetched.structuredContent == payload
    assert bridge.call.await_count == 2
    assert TOKEN not in json.dumps(audit_records(settings))


@pytest.mark.anyio
@pytest.mark.parametrize("name", B_NAMES)
@pytest.mark.parametrize("case", ["wrong-target", "missing-raw", "missing-param", "param-disagrees",
                                  "noncustom-name", "missing-name", "bad-array"])
@pytest.mark.parametrize("changed", [False, True])
async def test_b_public_develop_curve_bad_readback_is_uncertain_not_success(
    settings, photos, bridge, name, case, changed,
):
    args = {**arguments("apply", photos), "params": {name: B_TARGET}, "confirmed": True}
    payload = b_curved_response("apply", photos, name, B_TARGET, changed=changed)
    snap = payload["snapshot"]
    if case == "wrong-target":
        snap["settings"][name] = snap["params"][name] = list(B_LINEAR)
    elif case == "missing-raw":
        snap["settings"].pop(name)
    elif case == "missing-param":
        snap["params"].pop(name)
    elif case == "param-disagrees":
        snap["params"][name] = list(B_LINEAR)
    elif case == "noncustom-name":
        snap["settings"]["ToneCurveName2012"] = "Linear"
    elif case == "missing-name":
        snap["settings"].pop("ToneCurveName2012")
    else:
        snap["params"][name] = snap["settings"][name] = [0, False, 255, 255]
    bridge.call.return_value = payload
    result = await configured_server(settings, photos).call_tool("develop", args)
    assert result.isError and result.structuredContent["code"] == "bridge_invalid_response"
    assert result.structuredContent["may_have_written"] is True
    assert "snapshot" not in result.structuredContent
    bridge.call.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("name", B_NAMES)
@pytest.mark.parametrize("confirmation", [
    {}, {"confirmed": False}, {"confirmed": None},
    {"confirmed": 0}, {"confirmed": 1}, {"confirmed": "true"}])
async def test_b_develop_requires_explicit_true_before_any_dispatch(
    settings, photos, bridge, name, confirmation,
):
    server = configured_server(settings, photos)
    async with create_connected_server_and_client_session(server) as session:
        result = await session.call_tool("develop", {**arguments("apply", photos),
            "params": {name: B_TARGET, "Dehaze": 10}, **confirmation})
        assert result.isError
        if not confirmation:
            assert "confirmation_required" in result.content[0].text
    bridge.factory.assert_not_called()
    bridge.call.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("name", B_NAMES)
@pytest.mark.parametrize("value", B_BAD_TARGETS)
async def test_b_develop_invalid_curve_fails_closed_even_when_confirmed(
    settings, photos, bridge, name, value,
):
    with pytest.raises((*REJECTIONS, ValueError)):
        await configured_server(settings, photos).call_tool("develop", {
            **arguments("apply", photos), "confirmed": True, "params": {"Dehaze": 10, name: value}})
    bridge.factory.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("name,minimum,maximum,step", A_RANGES)
async def test_b_develop_scalar_regression_with_curved_snapshot(settings, photos, bridge,
                                                              name, minimum, maximum, step):
    params = {name: maximum}
    server = configured_server(settings, photos)
    payload = b_curved_response("apply", photos, B_NAMES[0], B_LINEAR, params=params, mode="Linear")
    bridge.call.return_value = payload
    args = {**arguments("apply", photos), "params": params}
    async with create_connected_server_and_client_session(server) as session:
        for confirmation in (True, False, None):
            assert (await session.call_tool("develop", {**args, "confirmed": confirmation})).isError
        assert (await session.call_tool("develop", {**args, "params": {
            name: minimum + step / 2, B_NAMES[0]: B_TARGET}, "confirmed": True})).isError
        bridge.factory.assert_not_called()
        result = await session.call_tool("develop", args)
        assert not result.isError and result.structuredContent == payload
    bridge.call.assert_awaited_once_with("apply", path=str(photos.photo), request_id=OPERATION,
                                        expected_token=TOKEN, params=params)


def job_error(path, code="unknown_outcome", *, written=True, **extra):
    return {"ok": False, "code": code, "path": str(Path(path).resolve()),
            "request_id": OPERATION, "may_have_written": written, **extra}


@pytest.fixture
def bridge(monkeypatch):
    client = SimpleNamespace(call=AsyncMock(wraps=job_response))
    factory = Mock(return_value=client)
    monkeypatch.setattr(server_module, "BridgeClient", factory)
    return SimpleNamespace(factory=factory, call=client.call)


@pytest.fixture
def photos(tmp_path):
    root = tmp_path / "photos"
    root.mkdir()
    photo, other, outside = root / "current.NEF", root / "other.NEF", tmp_path / "outside.NEF"
    for path in (photo, other, outside):
        path.write_bytes(b"synthetic photo; never opened by Lightroom")
    return SimpleNamespace(root=root, photo=photo, other=other, outside=outside)


def arguments(action, photos):
    result = {"action": action}
    if action not in {"status", "selection"}:
        result["path"] = str(photos.photo)
    if action in {"result", "apply"}:
        result["request_id"] = OPERATION
    if action == "apply":
        result.update(expected_token=TOKEN, params={"Exposure2012": 0.75})
    return result


def audit_records(settings):
    return [json.loads(line) for path in settings.log_dir.glob("*.jsonl")
            for line in path.read_text().splitlines()]


def configured_server(settings, photos, level=Level.PATCH, allowed=True):
    return server_module.create_server(replace(
        settings, level=level, allow_roots=(photos.root,) if allowed else (),
    ))


@pytest.mark.anyio
@pytest.mark.parametrize("level", list(Level))
async def test_surface_schema_and_no_bridge_calls_during_creation_or_discovery(
    settings, photos, bridge, level,
):
    server = configured_server(settings, photos, level)
    tools = {tool.name: tool for tool in await server.list_tools()}
    assert set(tools) == {
        "image", "xmp", "catalog", "config", "develop", "workbench", "mask", "lr_ops",
        "photoshop", "nx_studio",
    }
    tool = tools["develop"]
    schema = tool.inputSchema
    actions = ["status", "snapshot", "result", "selection", "export_preview"]
    if level != Level.READ:
        actions.append("apply")
    assert schema["properties"]["action"]["enum"] == actions
    fields = {"action", "path", "request_id", "max_edge", "display"}
    if level != Level.READ:
        fields |= {"params", "expected_token", "confirmed"}
    assert set(schema["properties"]) == fields
    assert schema["additionalProperties"] is False
    assert tool.annotations.readOnlyHint is (level == Level.READ)
    assert tool.annotations.destructiveHint is (level != Level.READ)
    assert tool.annotations.idempotentHint is True
    assert tool.annotations.openWorldHint is False
    for action in actions:
        jsonschema.validate(arguments(action, photos), schema)
    _, config = await server.call_tool("config", {"action": "get"})
    assert config["milestone"] == "M5"
    assert config["actions"]["develop"] == actions
    bridge.call.assert_not_called()
    bridge.factory.assert_not_called()
    if level == Level.READ:
        assert "expected_token" not in json.dumps(schema) and "params" not in json.dumps(schema)
    else:
        params = schema["properties"]["params"]
        assert params["additionalProperties"] is False
        assert params["minProperties"] == 1 and params["maxProperties"] == 121
        assert set(params["properties"]) == {
            row[0] for row in LUA_RANGES + A_RANGES + C_RANGES} | set(B_NAMES) | set(P8_TARGETS)
        assert schema["properties"]["confirmed"] == {"type": "boolean", "const": True}


@pytest.mark.anyio
async def test_instructions_distinguish_sdk_copy_selection_from_catalog(settings, bridge):
    server = server_module.create_server(settings)
    instructions = server.instructions
    assert "SDK" in instructions and "工作副本" in instructions
    assert "catalog" in instructions and "不自行选图" in instructions
    assert "不启动 LR" in instructions
    tool = next(t for t in await server.list_tools() if t.name == "develop")
    for term in ("snapshot", "expected_token", "request_id", "virtual copy", "unknown",
                 "history", "preview", "GUI"):
        assert term in tool.description
    bridge.call.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("level", list(Level))
@pytest.mark.parametrize("action", ["status", "snapshot", "result", "apply"])
async def test_exactly_one_call_with_canonical_path_and_no_local_catalog_lookup(
    settings, photos, bridge, level, action,
):
    if level == Level.READ and action == "apply":
        return
    server = configured_server(settings, photos, level)
    args = arguments(action, photos)
    if action != "status":
        subdir = photos.root / "subdir"
        subdir.mkdir()
        args["path"] = str(subdir / ".." / photos.photo.name)
    outcome = job_response(**args)
    bridge.call.return_value = outcome
    result = await server.call_tool("develop", args)
    assert isinstance(result, CallToolResult) and not result.isError
    assert result.structuredContent == outcome
    assert json.loads(result.content[0].text) == outcome
    expected = {k: v for k, v in args.items() if k != "action"}
    if action != "status":
        expected["path"] = str(photos.photo.resolve())
    bridge.call.assert_awaited_once_with(action, **expected)
    assert bridge.factory.call_args.args[0].level == level
    assert photos.photo.read_bytes() == b"synthetic photo; never opened by Lightroom"


@pytest.mark.anyio
@pytest.mark.parametrize("level", list(Level))
@pytest.mark.parametrize("action", ["status", "snapshot", "result", "selection",
                                  "export_preview", "apply"])
async def test_action_specific_schema_rejects_missing_extra_and_null_fields(
    settings, photos, bridge, level, action,
):
    server = configured_server(settings, photos, level)
    tool = next(t for t in await server.list_tools() if t.name == "develop")
    valid = arguments(action, photos)
    invalid = []
    for field in valid:
        invalid.append({k: v for k, v in valid.items() if k != field})
        invalid.append({**valid, field: None})
    for field in {"path", "request_id", "params", "expected_token", "confirmed",
                  "max_edge", "display"} - valid.keys():
        invalid.append({**valid, field: None})
    for extra in ({"level": "full"}, {"allow_roots": ["/"]}, {"bridge_port": 1},
                  {"dry_run": False}, {"paths": [str(photos.photo)]}, {"query": "current"},
                  {"action": "find_photo"}, {"action": "APPLY"}):
        invalid.append({**valid, **extra})
    for args in invalid:
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(args, tool.inputSchema)
        with pytest.raises(REJECTIONS):
            await server.call_tool("develop", args)
    bridge.call.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("level,allowed", [
    (Level.READ, False), (Level.READ, True), (Level.PATCH, False), (Level.FULL, False),
])
async def test_apply_permission_is_intersection_and_gates_precede_path_access(
    settings, photos, bridge, monkeypatch, level, allowed,
):
    server = configured_server(settings, photos, level, allowed)
    inspect = Mock(side_effect=AssertionError("permission must be checked before files"))
    monkeypatch.setattr(server_module.FilePolicy, "check", inspect)
    with pytest.raises(REJECTIONS):
        await server.call_tool("develop", arguments("apply", photos))
    inspect.assert_not_called()
    bridge.call.assert_not_called()
    assert server.permission_level == level.value


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["snapshot", "result", "apply"])
@pytest.mark.parametrize("case", [
    "outside", "relative", "empty", "nul", "missing", "directory", "xmp", "symlink",
    "hardlink", "ancestor-escape", "url",
])
async def test_file_policy_precedes_http_including_result_path_binding(
    settings, photos, bridge, action, case,
):
    server = configured_server(settings, photos, Level.READ if action != "apply" else Level.PATCH)
    target = photos.root / "unsafe.NEF"
    if case == "symlink":
        target.symlink_to(photos.photo)
    elif case == "hardlink":
        target.hardlink_to(photos.photo)
    elif case == "directory":
        target.mkdir()
    elif case == "xmp":
        target = photos.root / "sidecar.xmp"
        target.write_text("not a photo")
    elif case == "ancestor-escape":
        directory = photos.root / "escape"
        directory.symlink_to(photos.outside.parent, target_is_directory=True)
        target = directory / photos.outside.name
    else:
        target = {"outside": photos.outside, "relative": "relative.NEF", "empty": "",
                  "nul": "/invalid\x00.NEF", "missing": target,
                  "url": "https://not-local.invalid/photo.NEF"}[case]
    with pytest.raises(REJECTIONS):
        await server.call_tool("develop", {**arguments(action, photos), "path": str(target)})
    bridge.call.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("suffix", [".nef", ".CR3", ".jpg", ".JPEG", ".dng", ".tif", ".TIFF"])
@pytest.mark.parametrize("action", ["snapshot", "result", "apply"])
async def test_all_bridge_photo_types_without_sidecar(settings, photos, bridge, suffix, action):
    photo = photos.root / ("supported" + suffix)
    photo.write_bytes(b"synthetic")
    server = configured_server(settings, photos)
    result = await server.call_tool("develop", {**arguments(action, photos), "path": str(photo)})
    assert not result.isError
    assert bridge.call.await_args.kwargs["path"] == str(photo.resolve())


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["snapshot", "result"])
async def test_read_without_roots_preserves_existing_local_read_policy(
    settings, photos, bridge, action,
):
    server = configured_server(settings, photos, Level.READ, allowed=False)
    result = await server.call_tool("develop", {
        **arguments(action, photos), "path": str(photos.outside),
    })
    assert not result.isError
    assert bridge.call.await_args.kwargs["path"] == str(photos.outside.resolve())


@pytest.mark.anyio
@pytest.mark.parametrize("params", [
    {}, {"Temperature": 5500}, {"WhiteBalance": "Custom"}, {"Exposure2012": True},
    {"Exposure2012": "1"}, {"Exposure2012": None}, {"Exposure2012": float("nan")},
    {"Exposure2012": float("inf")}, {"Exposure2012": float("-inf")},
    {"Exposure2012": 10**400}, {"Exposure2012": 5.01}, {"Exposure2012": 0.001},
    {"Texture": 1.5}, {"Sharpness": -1}, {"Temp": 1999}, {"Tint": 151},
    {"Exposure2012": {"delta": 1}}, {"Exposure2012": 1, "not_allowed": 1},
    [{"param": "Exposure2012", "value": 1}],
])
async def test_invalid_absolute_targets_never_reach_http(settings, photos, bridge, params):
    server = configured_server(settings, photos)
    with pytest.raises(REJECTIONS):
        await server.call_tool("develop", {**arguments("apply", photos), "params": params})
    bridge.call.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("bound", ["min", "max"])
async def test_all_thirteen_absolute_target_names_forwarded_unchanged(
    settings, photos, bridge, bound,
):
    assert len(PARAMETERS) == 111
    batches = (PARAMETERS[:64], PARAMETERS[64:])
    assert [len(batch) for batch in batches] == [64, 47]
    server = configured_server(settings, photos)
    token, observed, expected_calls = TOKEN, {}, []
    for index, batch in enumerate(batches):
        params = {p.name: getattr(p, bound) for p in batch}
        args = {**arguments("apply", photos), "params": params,
                "request_id": f"{OPERATION}-{bound}-{index}", "expected_token": token}
        result = await server.call_tool("develop", args)
        assert not result.isError, result.content
        assert bridge.call.await_args.kwargs["params"] == params
        assert "Temperature" not in bridge.call.await_args.kwargs["params"]
        expected_calls.append(call("apply", **{k: v for k, v in args.items() if k != "action"}))
        assert bridge.call.await_args_list == expected_calls
        snap = result.structuredContent["snapshot"]
        for definition in batch:
            target = params[definition.name]
            assert snap["params"][definition.name] == target
            assert snap["settings"][definition.sdk or definition.name] == target
            observed[definition.name] = snap["params"][definition.name]
        token = snap["expected_token"]
    assert bridge.call.await_count == 2
    assert observed == {p.name: getattr(p, bound) for p in PARAMETERS}


@pytest.mark.anyio
@pytest.mark.parametrize("field,value", [
    ("request_id", ""), ("request_id", "x" * 81), ("request_id", "id\n"),
    ("request_id", "id/other"), ("request_id", True), ("request_id", 1),
    ("expected_token", ""), ("expected_token", "x" * 4097), ("expected_token", True),
])
async def test_invalid_identity_and_token_never_reach_http(settings, photos, bridge, field, value):
    server = configured_server(settings, photos)
    with pytest.raises(REJECTIONS):
        await server.call_tool("develop", {**arguments("apply", photos), field: value})
    bridge.call.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["snapshot", "result", "apply"])
@pytest.mark.parametrize("location", ["path", "snapshot", "source"])
@pytest.mark.parametrize("mismatch", ["outside", "other", "missing", "invalid-type"])
@pytest.mark.parametrize("ok", [False, True])
async def test_response_photo_paths_are_revalidated_without_disclosing_other_photos(
    settings, photos, bridge, action, location, mismatch, ok,
):
    server = configured_server(settings, photos)
    path = str(photos.outside if mismatch == "outside" else photos.other)
    nested = {"path": path, "private": "must-not-leak-photo-metadata"}
    if mismatch == "missing":
        nested.pop("path")
    elif mismatch == "invalid-type":
        nested["path"] = 123
    payload = (job_response(**arguments(action, photos)) if ok else job_error(photos.photo))
    payload[location] = nested.get("path") if location == "path" else nested
    bridge.call.return_value = payload
    result = await server.call_tool("develop", arguments(action, photos))
    assert isinstance(result, CallToolResult) and result.isError
    assert result.structuredContent["ok"] is False
    assert result.structuredContent["code"] == "bridge_target_mismatch"
    assert result.structuredContent["may_have_written"] is (
        action in {"apply", "result"} or not ok
    )
    public = result.model_dump_json()
    assert path not in public and "must-not-leak-photo-metadata" not in public
    assert bridge.call.await_count == 1


@pytest.mark.anyio
async def test_result_error_context_is_bound_in_query_and_preserved(
    settings, photos, bridge,
):
    server = configured_server(settings, photos, Level.READ)
    payload = job_error(photos.photo)
    bridge.call.return_value = payload
    result = await server.call_tool("develop", arguments("result", photos))
    bridge.call.assert_awaited_once_with("result", path=str(photos.photo.resolve()),
                                        request_id=OPERATION)
    assert result.isError and result.structuredContent == payload


@pytest.mark.anyio
async def test_status_never_exposes_photo_details(settings, bridge):
    server = server_module.create_server(settings)
    public = job_response("status")
    bridge.call.return_value = {**public, "snapshot": {"path": "/private/photo.NEF"},
                               "path": "/private/photo.NEF", "source": {"photo_id": "private"},
                               "params": {"Exposure2012": 1}, "copy_name": "private"}
    result = await server.call_tool("develop", {"action": "status"})
    assert not result.isError and result.structuredContent == public


@pytest.mark.anyio
@pytest.mark.parametrize("code", ["unknown_outcome", "pending", "bridge_timeout",
                                  "bridge_unavailable", "level_denied", "root_required",
                                  "stale_token", "request_id_conflict", "queue_capacity"])
async def test_bridge_failure_is_error_not_success_and_never_replayed(
    settings, photos, bridge, code,
):
    server = configured_server(settings, photos)
    payload = job_error(photos.photo, code)
    bridge.call.return_value = payload
    result = await server.call_tool("develop", arguments("apply", photos))
    assert isinstance(result, CallToolResult) and result.isError
    assert result.structuredContent == json.loads(result.content[0].text) == payload
    bridge.call.assert_awaited_once()
    assert [r["status"] for r in audit_records(settings)] == ["started", "error"]


@pytest.mark.anyio
async def test_same_operation_identity_forwarded_for_idempotent_bridge_and_distinct_audits(
    settings, photos, bridge,
):
    server = configured_server(settings, photos)
    args = arguments("apply", photos)
    for _ in range(2):
        await server.call_tool("develop", args)
    expected = {k: v for k, v in args.items() if k != "action"}
    expected["path"] = str(photos.photo.resolve())
    assert bridge.call.await_args_list == [call("apply", **expected)] * 2
    rows = audit_records(settings)
    assert [r["status"] for r in rows] == ["started", "ok", "started", "ok"]
    assert rows[0]["request_id"] != rows[2]["request_id"]
    for row in rows:
        assert row["arguments"]["operation_id"] == OPERATION
        assert row["request_id"] != OPERATION
        assert "request_id" not in row["arguments"]
    assert TOKEN not in json.dumps(rows)
    assert request_id.get() is None


@pytest.mark.anyio
async def test_result_never_falls_back_to_legacy_unbound_query(settings, photos, bridge):
    server = configured_server(settings, photos, Level.READ)
    bridge.call.return_value = {"ok": False, "code": "invalid_request", "may_have_written": False}
    result = await server.call_tool("develop", arguments("result", photos))
    assert result.isError and result.structuredContent["code"] == "invalid_request"
    bridge.call.assert_awaited_once_with("result", request_id=OPERATION,
                                        path=str(photos.photo.resolve()))


@pytest.mark.anyio
@pytest.mark.parametrize("level", list(Level))
@pytest.mark.parametrize("ok", [False, True])
async def test_official_sdk_preserves_bridge_outcome_and_action_contract(
    settings, photos, bridge, level, ok,
):
    server = configured_server(settings, photos, level)
    action = "snapshot" if level == Level.READ else "apply"
    payload = (job_response(**arguments(action, photos)) if ok else job_error(photos.photo))
    bridge.call.return_value = payload
    async with create_connected_server_and_client_session(server) as session:
        tools = {tool.name: tool for tool in (await session.list_tools()).tools}
        assert len(tools) == 10  # Pure local 10-tool surface without model.
        assert tools["develop"].annotations.idempotentHint is True
        result = await session.call_tool("develop", arguments(action, photos))
        assert result.isError is (not ok)
        assert result.structuredContent == json.loads(result.content[0].text) == payload
        fetched = await session.call_tool("develop", {
            **arguments("result", photos), "request_id": payload["request_id"],
        })
        assert fetched.isError is (not ok) and fetched.structuredContent == payload
        assert bridge.call.await_args.kwargs["path"] == str(photos.photo.resolve())
        count = bridge.call.await_count
        for invalid in ({"action": "result", "request_id": OPERATION},
                        {"action": "status", "level": "full"},
                        {**arguments("snapshot", photos), "params": {}}):
            assert (await session.call_tool("develop", invalid)).isError
        assert bridge.call.await_count == count


@pytest.mark.anyio
async def test_returned_config_cannot_escalate_startup_gate(settings, photos, bridge):
    server = configured_server(settings, photos, Level.READ, allowed=False)
    _, config = await server.call_tool("config", {"action": "get"})
    config["level"] = "full"
    config["allow_roots"].append(str(photos.root))
    config["bridge"]["permission_granted"] = True
    config["actions"]["develop"].append("apply")
    with pytest.raises(REJECTIONS):
        await server.call_tool("develop", arguments("apply", photos))
    assert server.permission_level == "read"
    bridge.call.assert_not_called()


def test_safe_arguments_records_only_bounded_operation_id_and_not_tokens():
    safe = safe_arguments({"request_id": "x" * 100, "expected_token": TOKEN,
                           "params": {"Exposure2012": True, "not_allowed": "private"}})
    assert safe["operation_id"] == "x" * 80
    assert "request_id" not in safe and "expected_token" not in safe
    assert safe["params"] == {"Exposure2012": "<invalid type>"}
    assert safe["unknown_parameter_count"] == 1
    assert safe_arguments({"request_id": {"secret": TOKEN}})["operation_id"] == "<invalid type>"
    assert "operation_id" not in safe_arguments({})


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["status", "snapshot", "result", "apply"])
async def test_start_audit_failure_prevents_http_and_file_access(
    settings, photos, bridge, monkeypatch, action,
):
    server = configured_server(settings, photos)
    monkeypatch.setattr(server.audit, "append", Mock(side_effect=OSError("audit unavailable")))
    inspect = Mock(side_effect=AssertionError("no file access before intent is persisted"))
    monkeypatch.setattr(server_module.FilePolicy, "check", inspect)
    with pytest.raises(OSError, match="audit unavailable"):
        await server.call_tool("develop", arguments(action, photos))
    inspect.assert_not_called()
    bridge.call.assert_not_called()
    assert request_id.get() is None


@pytest.mark.anyio
@pytest.mark.parametrize("ok", [False, True])
async def test_completion_audit_failure_preserves_actual_bridge_result_and_backup(
    settings, photos, bridge, monkeypatch, ok,
):
    server = configured_server(settings, photos)
    append = server.audit.append

    def fail_completion(record):
        if record["status"] != "started":
            raise OSError("audit unavailable")
        append(record)

    monkeypatch.setattr(server.audit, "append", fail_completion)
    payload = (job_response(**arguments("apply", photos)) if ok else job_error(
        photos.photo, backup_path="/bridge/backups/operation.json",
    ))
    bridge.call.return_value = payload
    result = await server.call_tool("develop", arguments("apply", photos))
    assert isinstance(result, CallToolResult) and result.isError
    assert result.structuredContent["audit_status"] == "completion_failed"
    assert result.structuredContent["result"] == payload
    assert result.structuredContent["request_id"] != OPERATION
    assert json.loads(result.content[0].text)["result"]["backup_path"] == payload["backup_path"]
    bridge.call.assert_awaited_once()
    assert request_id.get() is None


@pytest.mark.anyio
async def test_error_audit_failure_does_not_replace_original_error_or_retry(
    settings, photos, bridge, monkeypatch,
):
    server = configured_server(settings, photos)
    append = server.audit.append

    def fail_error(record):
        if record["status"] == "error":
            raise OSError("completion unavailable")
        append(record)

    monkeypatch.setattr(server.audit, "append", fail_error)
    bridge.call.side_effect = RuntimeError("bridge failed before response")
    result = await server.call_tool("develop", arguments("apply", photos))
    assert result.isError and result.structuredContent["audit_status"] == "completion_failed"
    assert result.structuredContent["result"]["code"] == "bridge_internal_error"
    assert "bridge failed before response" not in result.model_dump_json()
    bridge.call.assert_awaited_once()
    assert request_id.get() is None


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["status", "snapshot", "apply", "result"])
@pytest.mark.parametrize("case", ["partial", "error-code", "ok-number", "ok-string"])
async def test_incomplete_or_contradictory_success_is_never_accepted(
    settings, photos, bridge, action, case,
):
    server = configured_server(settings, photos)
    payload = job_response(**arguments(action, photos))
    if case == "partial":
        payload = {"ok": True, "code": "ok"}
    elif case == "error-code":
        payload["code"] = "sdk_error"
    else:
        payload["ok"] = 1 if case == "ok-number" else "true"
    bridge.call.return_value = payload
    result = await server.call_tool("develop", arguments(action, photos))
    assert result.isError and result.structuredContent["ok"] is False
    assert result.structuredContent["may_have_written"] is (action in {"apply", "result"})
    bridge.call.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["snapshot", "apply", "result"])
@pytest.mark.parametrize("missing", ["path", "request_id", "snapshot"])
async def test_success_requires_job_envelope_and_snapshot(
    settings, photos, bridge, action, missing,
):
    server = configured_server(settings, photos)
    payload = job_response(**arguments(action, photos))
    del payload[missing]
    bridge.call.return_value = payload
    result = await server.call_tool("develop", arguments(action, photos))
    assert result.isError and result.structuredContent["ok"] is False


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["apply", "result"])
@pytest.mark.parametrize("ok", [False, True])
async def test_same_path_wrong_job_id_never_discloses_backup(settings, photos, bridge, action, ok):
    server = configured_server(settings, photos)
    payload = job_response(**arguments(action, photos)) if ok else job_error(photos.photo)
    payload.update(request_id="other-private-job", backup_path="/private/other-job-backup.json")
    bridge.call.return_value = payload
    result = await server.call_tool("develop", arguments(action, photos))
    assert result.isError and result.structuredContent["may_have_written"] is True
    assert result.structuredContent["request_id"] == OPERATION
    assert "other-private-job" not in result.model_dump_json()
    assert "other-job-backup" not in result.model_dump_json()


@pytest.mark.anyio
@pytest.mark.parametrize("rid", [None, "", "bad/id", "id\n", "x" * 81, True, 123])
async def test_snapshot_success_requires_valid_generated_id(settings, photos, bridge, rid):
    server = configured_server(settings, photos)
    payload = job_response("snapshot", path=photos.photo)
    payload["request_id"] = rid
    bridge.call.return_value = payload
    assert (await server.call_tool("develop", arguments("snapshot", photos))).isError


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["snapshot", "result", "apply"])
@pytest.mark.parametrize("missing", ["catalog_id", "photo_id", "path", "is_virtual_copy",
                                      "copy_name", "settings", "params", "expected_token",
                                      "instance_id"])
async def test_complete_snapshot_keys_required(settings, photos, bridge, action, missing):
    server = configured_server(settings, photos)
    payload = job_response(**arguments(action, photos))
    del payload["snapshot"][missing]
    bridge.call.return_value = payload
    assert (await server.call_tool("develop", arguments(action, photos))).isError


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["snapshot", "result", "apply"])
@pytest.mark.parametrize("field,value", [
    ("catalog_id", ""), ("photo_id", False), ("instance_id", None), ("instance_id", ""),
    ("expected_token", ""), ("is_virtual_copy", 1), ("copy_name", None),
    ("settings", []), ("params", []), ("lastEditTime", True), ("editCount", float("nan")),
])
async def test_snapshot_scalar_types_are_strict(settings, photos, bridge, action, field, value):
    server = configured_server(settings, photos)
    payload = job_response(**arguments(action, photos))
    payload["snapshot"][field] = value
    bridge.call.return_value = payload
    assert (await server.call_tool("develop", arguments(action, photos))).isError


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["snapshot", "result", "apply"])
@pytest.mark.parametrize("case", ["bool-param", "string-sdk", "missing-param", "extra-param",
                                  "different-value", "nan-sdk", "infinite-curve"])
async def test_snapshot_params_match_numeric_sdk_settings(settings, photos, bridge, action, case):
    server = configured_server(settings, photos)
    payload = job_response(**arguments(action, photos))
    snap = payload["snapshot"]
    if case == "bool-param":
        snap["params"]["Exposure2012"] = True
    elif case == "string-sdk":
        snap["settings"]["Exposure2012"] = str(snap["params"]["Exposure2012"])
    elif case == "missing-param":
        snap["params"].pop("Texture")
    elif case == "extra-param":
        snap["params"]["Temperature"] = 5500
    elif case == "different-value":
        snap["params"]["Exposure2012"] = 2
    elif case == "nan-sdk":
        snap["settings"]["Exposure2012"] = float("nan")
    else:
        snap["settings"]["ToneCurve"] = [float("inf")]
    bridge.call.return_value = payload
    result = await server.call_tool("develop", arguments(action, photos))
    assert result.isError
    assert "snapshot" not in result.structuredContent


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["apply", "result"])
@pytest.mark.parametrize("case", ["no-changed", "changed-string", "changed-number", "no-source",
                                  "no-backup", "relative-backup", "empty-backup", "no-sdk",
                                  "sdk-false", "sdk-number", "no-history", "history-true",
                                  "history-number", "no-preview", "preview-true", "preview-number",
                                  "nonvirtual", "source-catalog", "source-photo"])
async def test_apply_success_requires_complete_copy_evidence(
    settings, photos, bridge, action, case,
):
    server = configured_server(settings, photos)
    payload = job_response(**arguments(action, photos), job_action="apply")
    missing = {"no-changed": "changed", "no-source": "source", "no-backup": "backup_path",
               "no-sdk": "sdk_verified", "no-history": "history_verified",
               "no-preview": "preview_verified"}
    if case in missing:
        payload.pop(missing[case])
    elif case.startswith("changed-"):
        payload["changed"] = "true" if case == "changed-string" else 1
    elif case.endswith("backup"):
        payload["backup_path"] = "relative.json" if case == "relative-backup" else ""
    elif case.startswith("sdk-"):
        payload["sdk_verified"] = False if case == "sdk-false" else 1
    elif case.startswith("history-"):
        payload["history_verified"] = True if case == "history-true" else 0
    elif case.startswith("preview-"):
        payload["preview_verified"] = True if case == "preview-true" else 0
    elif case == "nonvirtual":
        payload["snapshot"]["is_virtual_copy"] = False
    elif case == "source-catalog":
        payload["source"]["catalog_id"] = "other-catalog"
    else:
        payload["source"]["photo_id"] = ""
    bridge.call.return_value = payload
    result = await server.call_tool("develop", arguments(action, photos))
    assert result.isError and result.structuredContent["may_have_written"] is True
    assert "snapshot" not in result.structuredContent


@pytest.mark.anyio
@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.parametrize("name", [p.name for p in PARAMETERS])
async def test_apply_readback_must_match_every_requested_target(
    settings, photos, bridge, changed, name,
):
    server = configured_server(settings, photos)
    definition = next(p for p in PARAMETERS if p.name == name)
    args = {**arguments("apply", photos), "params": {name: definition.min}}
    payload = job_response(**args, changed=changed)
    # A self-consistent snapshot of the wrong target must still fail apply validation.
    payload["snapshot"]["params"][name] = definition.max
    payload["snapshot"]["settings"][definition.sdk or name] = definition.max
    bridge.call.return_value = payload
    result = await server.call_tool("develop", args)
    assert result.isError and result.structuredContent["may_have_written"] is True


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["apply", "result"])
@pytest.mark.parametrize("changed", [False, True])
async def test_result_accepts_noop_or_reused_virtual_copy_without_invented_constraints(
    settings, photos, bridge, action, changed,
):
    server = configured_server(settings, photos)
    payload = job_response(**arguments(action, photos), changed=changed, job_action="apply")
    if changed:
        payload["snapshot"]["photo_id"] = payload["source"]["photo_id"]
    else:
        payload["backup_path"] = None
    bridge.call.return_value = payload
    result = await server.call_tool("develop", arguments(action, photos))
    assert not result.isError and result.structuredContent == payload


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["apply", "result"])
async def test_noop_cannot_claim_a_backup(settings, photos, bridge, action):
    server = configured_server(settings, photos)
    payload = job_response(**arguments(action, photos), changed=False, job_action="apply")
    payload["backup_path"] = "/bridge/backups/false-noop.json"
    bridge.call.return_value = payload
    assert (await server.call_tool("develop", arguments(action, photos))).isError


@pytest.mark.anyio
async def test_snapshot_cannot_return_apply_success_shape(settings, photos, bridge):
    server = configured_server(settings, photos)
    bridge.call.return_value = job_response(**arguments("apply", photos))
    assert (await server.call_tool("develop", arguments("snapshot", photos))).isError


@pytest.mark.anyio
async def test_unavailable_parameters_need_not_be_in_snapshot(settings, photos, bridge):
    server = configured_server(settings, photos)
    payload = job_response("snapshot", path=photos.photo)
    snap = payload["snapshot"]
    snap["params"] = {"Exposure2012": 0}
    snap["settings"] = {"Exposure2012": 0, "IncrementalTemperature": 0.2,
                        "AutoLateralCA": True, "ToneCurve": [0, 255]}
    snap.pop("lastEditTime")
    snap.pop("editCount")
    bridge.call.return_value = payload
    result = await server.call_tool("develop", arguments("snapshot", photos))
    assert not result.isError and result.structuredContent == payload


@pytest.mark.anyio
@pytest.mark.parametrize("missing", ["protocol", "server_epoch", "level", "instance_id",
                                      "connected", "busy"])
async def test_status_requires_complete_health_fields(settings, bridge, missing):
    server = server_module.create_server(settings)
    payload = job_response("status")
    del payload[missing]
    bridge.call.return_value = payload
    assert (await server.call_tool("develop", {"action": "status"})).isError


@pytest.mark.anyio
@pytest.mark.parametrize("field,value", [
    ("protocol", True), ("protocol", 2), ("server_epoch", ""), ("level", "admin"),
    ("instance_id", {}), ("connected", 1), ("busy", "false"), ("storage_healthy", 0),
])
async def test_status_health_field_types(settings, bridge, field, value):
    server = server_module.create_server(settings)
    payload = job_response("status")
    payload[field] = value
    bridge.call.return_value = payload
    assert (await server.call_tool("develop", {"action": "status"})).isError


@pytest.mark.anyio
@pytest.mark.parametrize("healthy", [False, True])
async def test_disconnected_status_and_storage_health(settings, bridge, healthy):
    server = server_module.create_server(settings)
    payload = {**job_response("status"), "instance_id": None, "connected": False,
               "storage_healthy": healthy}
    bridge.call.return_value = payload
    result = await server.call_tool("develop", {"action": "status"})
    assert not result.isError and result.structuredContent == payload


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["status", "snapshot", "apply", "result"])
@pytest.mark.parametrize("code", ["bridge_timeout", "bridge_unavailable", "invalid_request"])
async def test_pre_job_errors_fill_request_context_without_claiming_no_write(
    settings, photos, bridge, action, code,
):
    server = configured_server(settings, photos)
    bridge.call.return_value = {"ok": False, "code": code, "may_have_written": False}
    result = await server.call_tool("develop", arguments(action, photos))
    assert result.isError and result.structuredContent["code"] == code
    assert result.structuredContent["may_have_written"] is (action in {"apply", "result"})
    if action in {"apply", "result"}:
        assert result.structuredContent["request_id"] == OPERATION
        assert result.structuredContent["path"] == str(photos.photo.resolve())
    bridge.call.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("identity", ["neither", "path-only", "id-only", "null-id"])
@pytest.mark.parametrize("code", [
    "target_mismatch", "invalid_path", "not_found", "invalid_request", "forbidden",
    "method_not_allowed", "payload_too_large", "queue_capacity", "invalid_params",
    "stale_token", "sdk_error", "expired", "future_error",
])
async def test_any_unbound_result_error_overrides_false_before_filling_caller_identity(
    settings, photos, bridge, identity, code,
):
    server = configured_server(settings, photos, Level.READ)
    payload = {"ok": False, "code": code, "may_have_written": False}
    if identity == "path-only":
        payload["path"] = str(photos.photo.resolve())
    elif identity == "id-only":
        payload["request_id"] = OPERATION
    elif identity == "null-id":
        payload.update(path=str(photos.photo.resolve()), request_id=None)
    payload["backup_path"] = "/private/unbound-backup.json"
    bridge.call.return_value = payload
    result = await server.call_tool("develop", arguments("result", photos))
    assert result.isError
    # Unknown protocol codes are not public diagnostics, even when they look like machine codes.
    expected_code = "bridge_invalid_response" if code == "future_error" else code
    assert result.structuredContent == {
        "ok": False, "code": expected_code, "may_have_written": True,
        "path": str(photos.photo.resolve()), "request_id": OPERATION,
    }
    assert "unbound-backup" not in result.model_dump_json()
    assert json.loads(result.content[0].text) == result.structuredContent
    bridge.call.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("field,value", [
    ("request_id", "another-private-job"), ("request_id", "../invalid"),
    ("request_id", 7), ("path", None),
])
async def test_mismatched_result_error_identity_cannot_retain_false(
    settings, photos, bridge, field, value,
):
    server = configured_server(settings, photos, Level.READ)
    bridge.call.return_value = job_error(
        photos.photo, "sdk_error", written=False, backup_path="/private/other-backup.json",
    ) | {field: value}
    result = await server.call_tool("develop", arguments("result", photos))
    assert result.isError and result.structuredContent == {
        "ok": False, "code": "bridge_target_mismatch", "may_have_written": True,
        "path": str(photos.photo.resolve()), "request_id": OPERATION,
    }


@pytest.mark.anyio
@pytest.mark.parametrize("code", ["sdk_error", "expired", "stale_token", "result_invalid"])
async def test_bound_safe_result_errors_preserve_false(settings, photos, bridge, code):
    server = configured_server(settings, photos, Level.READ)
    payload = job_error(photos.photo, code, written=False)
    bridge.call.return_value = payload
    result = await server.call_tool("develop", arguments("result", photos))
    assert result.isError and result.structuredContent == payload
    bridge.call.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("response_kind", ["success", "safe_failure", "unbound_error"])
async def test_result_photo_removed_during_request_does_not_claim_no_write(
    settings, photos, bridge, response_kind,
):
    server = configured_server(settings, photos, Level.READ)
    payload = job_response(**arguments("result", photos), job_action="apply")
    if response_kind == "safe_failure":
        payload = job_error(photos.photo, "sdk_error", written=False)
    elif response_kind == "unbound_error":
        payload = {"ok": False, "code": "invalid_path", "may_have_written": False}

    async def removed(action, **kwargs):
        photos.photo.unlink()
        return payload

    bridge.call.side_effect = removed
    result = await server.call_tool("develop", arguments("result", photos))
    assert result.isError and result.structuredContent["may_have_written"] is True
    assert result.structuredContent["code"] == (
        "invalid_path" if response_kind == "unbound_error" else "bridge_target_mismatch")
    assert "snapshot" not in result.structuredContent
    assert "backup_path" not in result.structuredContent
    bridge.call.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("outcome", ["changed", "safe_failure", "expired"])
async def test_mcp_result_reads_real_durable_job_but_not_wrong_path_or_missing_file(
    tmp_path, monkeypatch, offline_only, outcome,
):
    def asgi_client(**kwargs):
        assert isinstance(kwargs.get("transport"), httpx.ASGITransport)
        return offline_only(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", asgi_client)
    async with running(tmp_path) as env:
        reply = await terminal_apply(env, outcome)
        original_jobs = json.dumps(env.service.jobs, sort_keys=True)
        requests = []

        async def record(request):
            requests.append(json.loads(request.content))

        def bridge_client(**kwargs):
            return asgi_client(**kwargs, transport=httpx.ASGITransport(app=env.app),
                               event_hooks={"request": [record]})

        monkeypatch.setattr(httpx, "AsyncClient", bridge_client)
        server = server_module.create_server(replace(
            env.settings, level=Level.READ, bridge_port=PORT, log_dir=tmp_path / "mcp-logs",
        ))
        query = {"action": "result", "path": env.path, "request_id": reply["request_id"]}
        other = Path(env.path).with_name("other.NEF")
        other.touch()
        async with create_connected_server_and_client_session(server) as session:
            result = await session.call_tool("develop", query)
            assert result.structuredContent == reply
            assert result.isError is (outcome != "changed")
            for update, code in [({"path": str(other)}, "target_mismatch"),
                                 ({"request_id": "nonexistent-job"}, "not_found")]:
                args = query | update
                denied = await session.call_tool("develop", args)
                assert denied.isError and denied.structuredContent == {
                    "ok": False, "code": code, "may_have_written": True,
                    "path": args["path"], "request_id": args["request_id"],
                }
            # A failed query did not mutate the cached known-false or done-write result.
            assert (await session.call_tool("develop", query)).structuredContent == reply
            count = len(requests)
            for update in ({"request_id": "../invalid"}, {"request_id": None},
                           {"path": env.path + ".missing.NEF"}):
                rejected = await session.call_tool("develop", query | update)
                assert rejected.isError and rejected.structuredContent is None
                assert "may_have_written" not in rejected.model_dump_json()
            Path(env.path).unlink()
            rejected = await session.call_tool("develop", query)
            assert rejected.isError and rejected.structuredContent is None
            assert "may_have_written" not in rejected.model_dump_json()
            assert len(requests) == count == 4  # Preflight is not a lookup of the old job.
            assert all(request["action"] == "result" for request in requests)
        assert json.dumps(env.service.jobs, sort_keys=True) == original_jobs
        assert env.service.active is None


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["apply", "result"])
@pytest.mark.parametrize("code", ["bridge_timeout", "bridge_unavailable"])
async def test_bound_network_unknown_remains_conservatively_writable(
    settings, photos, bridge, action, code,
):
    server = configured_server(settings, photos)
    bridge.call.return_value = job_error(photos.photo, code, written=False)
    result = await server.call_tool("develop", arguments(action, photos))
    assert result.isError and result.structuredContent["may_have_written"] is True


@pytest.mark.anyio
@pytest.mark.parametrize("written", [False, True])
@pytest.mark.parametrize("bound", [False, True])
@pytest.mark.parametrize("code", ["queue_capacity", "invalid_params", "stale_token"])
async def test_preflight_errors_preserve_explicit_bridge_write_evidence(
    settings, photos, bridge, written, bound, code,
):
    server = configured_server(settings, photos)
    payload = job_error(photos.photo, code, written=written)
    bridge.call.return_value = (payload if bound else {
        k: v for k, v in payload.items() if k not in {"path", "request_id"}
    })
    result = await server.call_tool("develop", arguments("apply", photos))
    assert result.isError and result.structuredContent == payload


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["apply", "result"])
@pytest.mark.parametrize("ok", [False, True])
@pytest.mark.parametrize("nested", ["other-path", "other-id", "valid", "arbitrary"])
async def test_unpersisted_observations_never_leak_or_become_success(
    settings, photos, bridge, action, ok, nested,
):
    server = configured_server(settings, photos)
    observed = job_response(**arguments("apply", photos))
    if nested == "other-path":
        observed["snapshot"]["path"] = str(photos.outside)
    elif nested == "other-id":
        observed["request_id"] = "other-private-id"
    elif nested == "arbitrary":
        observed = {"nested": [{"path": str(photos.outside), "secret": "private-SDK-marker"}]}
    payload = (job_response(**arguments(action, photos), job_action="apply") if ok else
               job_error(photos.photo, "storage_failed"))
    payload.update(durable=False, observed_result=observed,
                   backup_path="/bridge/backups/operation.json")
    bridge.call.return_value = payload
    result = await server.call_tool("develop", arguments(action, photos))
    public = result.structuredContent
    assert result.isError and public["ok"] is False and public["durable"] is False
    assert public["may_have_written"] is True and public["outcome_state"] == "unknown"
    assert public["path"] == str(photos.photo.resolve()) and public["request_id"] == OPERATION
    assert public["backup_path"] == payload["backup_path"]
    assert "observed_result" not in public and "snapshot" not in public
    assert str(photos.outside) not in result.model_dump_json()
    assert "other-private-id" not in result.model_dump_json()
    assert "private-SDK-marker" not in result.model_dump_json()


@pytest.mark.anyio
@pytest.mark.parametrize("nested", ["other-path", "other-id", "nan"])
async def test_nested_error_readback_diagnostics_are_bound_and_finite(
    settings, photos, bridge, nested,
):
    server = configured_server(settings, photos)
    details = {"private": {"path": str(photos.outside)}} if nested == "other-path" else (
        {"private": {"request_id": "other-private-id"}} if nested == "other-id" else
        {"Exposure2012": float("nan")}
    )
    bridge.call.return_value = job_error(photos.photo, readback_mismatches=details)
    result = await server.call_tool("develop", arguments("result", photos))
    assert result.isError and result.structuredContent["may_have_written"] is True
    assert "readback_mismatches" not in result.structuredContent
    assert "other-private-id" not in result.model_dump_json()
    assert str(photos.outside) not in result.model_dump_json()


@pytest.mark.anyio
@pytest.mark.parametrize("field", ["path", "request_id"])
async def test_nested_success_identity_mismatch_discards_evidence_and_backup(
    settings, photos, bridge, field,
):
    server = configured_server(settings, photos)
    payload = job_response(**arguments("apply", photos))
    payload["snapshot"]["settings"]["nested"] = {
        field: str(photos.outside) if field == "path" else "other-private-id",
    }
    bridge.call.return_value = payload
    result = await server.call_tool("develop", arguments("result", photos))
    assert result.isError and result.structuredContent["code"] == "bridge_target_mismatch"
    assert result.structuredContent["may_have_written"] is True
    assert "backup_path" not in result.structuredContent
    assert "snapshot" not in result.structuredContent


@pytest.mark.anyio
@pytest.mark.parametrize("phase", ["success", "error", "observed"])
async def test_completion_audit_failure_preserves_only_validated_response(
    settings, photos, bridge, monkeypatch, phase,
):
    server = configured_server(settings, photos)
    payload = job_error(
        photos.photo, "storage_failed", backup_path="/bridge/backups/operation.json",
    )
    if phase == "success":
        payload = job_response(**arguments("apply", photos))
        payload["snapshot"]["settings"]["Exposure2012"] = 99
    elif phase == "error":
        payload["request_id"] = "other-private-id"
    else:
        payload.update(durable=False, observed_result={"path": str(photos.outside)})
    bridge.call.return_value = payload
    append = server.audit.append

    def fail_completion(record):
        if record["status"] != "started":
            raise OSError("completion unavailable")
        append(record)

    monkeypatch.setattr(server.audit, "append", fail_completion)
    result = await server.call_tool("develop", arguments("apply", photos))
    assert result.isError and result.structuredContent["audit_status"] == "completion_failed"
    validated = result.structuredContent["result"]
    assert validated["ok"] is False and validated["may_have_written"] is True
    assert "snapshot" not in validated and "observed_result" not in validated
    if phase == "observed":
        assert validated["durable"] is False and validated["backup_path"] == payload["backup_path"]
    assert "other-private-id" not in result.model_dump_json()
    assert str(photos.outside) not in result.model_dump_json()
    bridge.call.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["snapshot", "apply", "result"])
@pytest.mark.parametrize("payload", [None, [], {"ok": False, "code": []},
                                      {"ok": False, "code": "ok"},
                                      {"ok": False, "code": "sdk_error", "may_have_written": 1}])
async def test_malformed_errors_are_fixed_safe_tool_errors(
    settings, photos, bridge, action, payload,
):
    server = configured_server(settings, photos)
    bridge.call.return_value = payload
    result = await server.call_tool("develop", arguments(action, photos))
    assert result.isError and result.structuredContent["code"] == "bridge_invalid_response"
    assert result.structuredContent["may_have_written"] is (action in {"apply", "result"})


@pytest.mark.anyio
@pytest.mark.parametrize("tool,action", [("develop", "apply"), ("workbench", "start"),
                                        ("mask", "create"), ("workbench", "get"),
                                        ("mask", "inspect"), ("develop", "status")])
@pytest.mark.parametrize("kind,expected", [
    ("known", "version_not_found"), ("unknown-code", "bridge_internal_error"),
    ("runtime", "bridge_internal_error"), ("os", "bridge_internal_error"),
    ("transport", "bridge_unavailable"), ("timeout", "bridge_timeout"),
    ("cancel", None), ("unknown-payload", "bridge_invalid_response"),
])
async def test_all_mcp_bridge_boundaries_preserve_known_codes_and_hide_internals(
    settings, photos, bridge, tool, action, kind, expected,
):
    import asyncio

    from test_masks_server import arguments as mask_args
    from test_workbench_server import arguments as workbench_args

    from palantir_mcp.bridge import Failure

    secret = "private-sdk-exception /private/catalog.NEF"
    args = {"develop": arguments, "workbench": workbench_args, "mask": mask_args}[tool](
        action, photos)
    if kind == "unknown-payload":
        bridge.call.return_value = {"ok": False, "code": "private_sdk_exception",
                                    "message": secret, "may_have_written": False}
    else:
        bridge.call.side_effect = {
            "known": Failure("version_not_found", 404, message=secret, sdk_exception=secret),
            "unknown-code": Failure("private_sdk_exception", 409, message=secret),
            "runtime": RuntimeError(secret), "os": OSError(secret),
            "transport": httpx.ConnectError(secret), "timeout": httpx.ReadTimeout(secret),
            "cancel": asyncio.CancelledError(),
        }[kind]
    server = configured_server(settings, photos)
    if kind == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await server.call_tool(tool, args)
    else:
        async with create_connected_server_and_client_session(server) as session:
            result = await session.call_tool(tool, args)
        assert result.isError and result.structuredContent["code"] == expected
        assert result.structuredContent == json.loads(result.content[0].text)
        assert secret not in result.model_dump_json()
        assert "private_sdk_exception" not in result.model_dump_json()
        assert secret not in json.dumps(audit_records(settings))
    bridge.call.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("tool,action", [
    ("develop", "apply"), ("develop", "result"), ("develop", "snapshot"),
    ("workbench", "edit"), ("workbench", "result"), ("workbench", "resolve_inspect"),
    ("mask", "result"),
])
@pytest.mark.parametrize("code", ["sdk_error", "readback_mismatch", "cancelled", "protected_photo"])
async def test_f2_mcp_diagnostic_contract_independent_of_ack_preserves_code(
    settings, photos, bridge, tool, action, code,
):
    from test_masks_server import arguments as mask_args
    from test_masks_server import public_expected
    from test_workbench_server import arguments as workbench_args

    secret = "private-sdk-exception /private/catalog/internal.NEF"
    args = ({"action": "resolve_inspect", "path": str(photos.photo), "session_id": "s",
             "failed_request_id": "failed", "scope": "master"} if action == "resolve_inspect"
            else {"develop": arguments, "workbench": workbench_args, "mask": mask_args}[tool](
                action, photos))
    clean = job_error(photos.photo, code, written=False)
    clean["request_id"] = args.get("request_id", "probe-job")
    expected = public_expected(clean) if tool == "mask" else clean
    server = configured_server(settings, photos)
    async with create_connected_server_and_client_session(server) as session:
        for diagnostics in (
            {"sdk_exception": secret},
            {"MaskPayload": {"expected": 1, "actual": secret}},
            {"Exposure2012": {"expected": 0.75, "actual": {"sdk_exception": secret}}},
            {"Exposure2012": {"expected": secret, "actual": 0}},
            {"Exposure2012": {"expected": 0.755, "actual": secret}},
            {"Exposure2012": {"expected": True, "actual": secret}},
            {"Exposure2012": {"expected": 0.75, "actual": [secret]}},
            {"Exposure2012": {"expected": 0.75, "actual": 0, "message": secret}},
            {"WhiteBalance": {"expected": secret, "actual": "As Shot"}},
        ):
            bridge.call.return_value = clean | {"readback_mismatches": diagnostics}
            result = await session.call_tool(tool, args)
            assert result.isError and result.structuredContent == expected
            assert result.structuredContent == json.loads(result.content[0].text)
            assert secret not in result.model_dump_json()
    if code != "readback_mismatch" or action in {"snapshot", "resolve_inspect"} or tool == "mask":
        # A valid-looking SDK scalar is still forbidden on other codes/read-only actions.
        bridge.call.return_value = clean | {"readback_mismatches": {
            "Exposure2012": {"expected": 0.75, "actual": secret}}}
        result = await server.call_tool(tool, args)
        assert result.structuredContent == expected and secret not in result.model_dump_json()
    assert secret not in json.dumps(audit_records(settings))


@pytest.mark.anyio
@pytest.mark.parametrize("tool", ["develop", "workbench"])
@pytest.mark.parametrize("actual", ["not numeric", "", None, False, 0.5,
                                    pytest.param("x" * 4097, id="long-sdk-scalar"),
                                    pytest.param("raw\x00value", id="sdk-nul-scalar")])
async def test_f2_mcp_preserves_honest_readback_scalars(settings, photos, bridge, tool, actual):
    from test_workbench_server import arguments as workbench_args

    args = (arguments if tool == "develop" else workbench_args)("result", photos)
    diagnostic = {"Exposure2012": {"expected": 0.75, "actual": actual},
                  "Temperature": {"expected": 5500.5, "actual": "not numeric"},
                  "WhiteBalance": {"expected": "Custom", "actual": "As Shot"},
                  "Tint": {"expected": 2.5}}
    payload = job_error(photos.photo, "readback_mismatch", readback_mismatches=diagnostic)
    payload["request_id"] = args["request_id"]
    bridge.call.return_value = payload
    result = await configured_server(settings, photos).call_tool(tool, args)
    assert result.isError and result.structuredContent == payload
    assert result.structuredContent["readback_mismatches"]["Exposure2012"]["actual"] == actual


@pytest.mark.anyio
@pytest.mark.parametrize("tool,action", [("develop", "apply"), ("workbench", "edit")])
async def test_f2_mcp_direct_apply_binds_expected_to_requested_goals(
    settings, photos, bridge, tool, action,
):
    from test_workbench_server import arguments as workbench_args

    args = (arguments if tool == "develop" else workbench_args)(action, photos)
    clean = job_error(photos.photo, "readback_mismatch") | {"request_id": args["request_id"]}
    server = configured_server(settings, photos)
    for key, expected in (("Exposure2012", 2), ("Contrast2012", 0), ("WhiteBalance", "Custom")):
        bridge.call.return_value = clean | {"readback_mismatches": {
            key: {"expected": expected, "actual": "not numeric"}}}
        result = await server.call_tool(tool, args)
        assert result.structuredContent == clean
    diagnostic = {"Exposure2012": {"expected": args["params"]["Exposure2012"],
                                    "actual": "not numeric"}}
    bridge.call.return_value = clean | {"readback_mismatches": diagnostic}
    result = await server.call_tool(tool, args)
    assert result.structuredContent == bridge.call.return_value


@pytest.mark.anyio
@pytest.mark.parametrize("tool", ["develop", "workbench"])
@pytest.mark.parametrize("evidence", ["unbound", "undurable", "observed"])
async def test_f2_diagnostics_require_bound_durable_result(
    settings, photos, bridge, tool, evidence,
):
    from test_workbench_server import arguments as workbench_args

    args = (arguments if tool == "develop" else workbench_args)("result", photos)
    payload = job_error(photos.photo, "readback_mismatch", readback_mismatches={
        "Exposure2012": {"expected": 0.75, "actual": "not numeric"}})
    payload["request_id"] = args["request_id"]
    if evidence == "unbound":
        payload.pop("path")
    elif evidence == "undurable":
        payload["durable"] = False
    else:
        payload["observed_result"] = {"sdk_exception": "private-sdk-exception"}
    bridge.call.return_value = payload
    result = await configured_server(settings, photos).call_tool(tool, args)
    assert result.isError and result.structuredContent["code"] == "readback_mismatch"
    assert result.structuredContent["may_have_written"] is True
    assert "readback_mismatches" not in result.structuredContent
    assert "private-sdk-exception" not in result.model_dump_json()
    assert "private-sdk-exception" not in json.dumps(audit_records(settings))


@pytest.mark.anyio
async def test_error_can_preserve_safe_readback_diagnostics(settings, photos, bridge):
    server = configured_server(settings, photos)
    payload = job_error(photos.photo, "readback_mismatch", readback_mismatches={
        "Exposure2012": {"expected": 0.75, "actual": 0.5},
    })
    bridge.call.return_value = payload
    result = await server.call_tool("develop", arguments("result", photos))
    assert result.isError and result.structuredContent == payload


@pytest.mark.anyio
@pytest.mark.parametrize("name,minimum,maximum,step", A_RANGES)
@pytest.mark.parametrize("tool,action", [("develop", "apply"), ("workbench", "edit")])
async def test_a_each_key_readback_mismatch_evidence_survives_mcp(
    settings, photos, bridge, name, minimum, maximum, step, tool, action,
):
    from test_workbench_server import arguments as workbench_args

    from palantir_mcp.bridge import Failure, job_diagnostics, public_job_result

    args = (arguments if tool == "develop" else workbench_args)(action, photos)
    args["params"] = {name: maximum}
    diagnostic = {name: {"expected": maximum, "actual": minimum}}
    payload = job_error(photos.photo, "readback_mismatch", readback_mismatches=diagnostic)
    payload["request_id"] = args["request_id"]
    job = {"action": "apply" if tool == "develop" else "work_apply",
           "params": args["params"], "changes": args["params"]}
    assert job_diagnostics(job, payload) == diagnostic
    assert public_job_result(job, payload) == payload
    bridge.call.return_value = payload
    result = await configured_server(settings, photos).call_tool(tool, args)
    assert result.isError and result.structuredContent == payload
    assert bridge.call.await_count == 1  # No retry or fallback on readback failure.
    assert bridge.call.call_args.kwargs["params"] == args["params"]
    assert audit_records(settings)[0]["arguments"]["params"] == args["params"]
    diagnostic[name].pop("actual")  # Missing readback stays absent, never filled with zero.
    assert job_diagnostics(job, payload) == diagnostic
    result = await configured_server(settings, photos).call_tool(tool, args)
    assert result.isError and result.structuredContent == payload
    invalid = {**payload, "readback_mismatches": {name: {"expected": minimum, "actual": maximum}}}
    with pytest.raises(Failure):
        job_diagnostics(job, invalid)
    assert "readback_mismatches" not in public_job_result(job, invalid)


@pytest.mark.anyio
async def test_minimal_status_error_needs_no_health_fields(settings, bridge):
    server = server_module.create_server(settings)
    bridge.call.return_value = {"ok": False, "code": "bridge_unavailable"}
    result = await server.call_tool("develop", {"action": "status"})
    assert result.isError and result.structuredContent == bridge.call.return_value


@pytest.mark.anyio
async def test_sdk_curves_at_supported_bridge_depth_are_not_rejected(settings, photos, bridge):
    server = configured_server(settings, photos)
    payload = job_response("snapshot", path=photos.photo)
    nested = {"enabled": True}
    for _ in range(45):
        nested = {"curve": nested}
    payload["snapshot"]["settings"]["extra"] = nested
    bridge.call.return_value = payload
    result = await server.call_tool("develop", arguments("snapshot", photos))
    assert not result.isError and result.structuredContent == payload


@pytest.mark.parametrize("port", [True, False, None, 0, -1, 65536, 8766.0, "8766"])
def test_invalid_bridge_port_rejected(port):
    with pytest.raises(ValueError, match="bridge_port"):
        Settings(bridge_port=port)


@pytest.mark.parametrize("port", [1, 8766, 65535])
def test_bridge_port_valid_boundaries_and_startup_immutability(port):
    settings = Settings(bridge_port=port)
    assert settings.bridge_port == port
    with pytest.raises(FrozenInstanceError):
        settings.bridge_port = 1234


@pytest.mark.parametrize("level", list(Level))
@pytest.mark.parametrize("allowed", [False, True])
def test_public_bridge_config_explicit_limits(settings, photos, level, allowed):
    settings = replace(settings, level=level, allow_roots=(photos.root,) if allowed else ())
    config = settings.public()["bridge"]
    assert config["host"] == "127.0.0.1" and config["port"] == 8766
    assert config["loopback_only"] is True and config["copy_only"] is True
    assert config["permission_granted"] is (allowed and level != Level.READ)
    assert config["requires_bridge_permission"] is True
    assert config["auto_replay"] is False
    assert all(config[key] is False for key in (
        "history_verified", "preview_verified", "gui_verified",
    ))
    assert config["starts_lightroom"] is config["clicks_menus"] is False
    config["port"] = 1
    assert settings.public()["bridge"]["port"] == 8766


@pytest.mark.parametrize("argv,transport,port", [
    ([], "stdio", 8766), (["--bridge-port", "9234"], "stdio", 9234),
    (["--transport", "http", "--port", "9233", "--bridge-port", "9234"],
     "streamable-http", 9234),
])
def test_cli_bridge_port_mapping(monkeypatch, tmp_path, argv, transport, port):
    run = Mock()
    create = Mock(return_value=SimpleNamespace(run=run))
    monkeypatch.setattr(server_module, "create_server", create)
    server_module.main([*argv, "--log-dir", str(tmp_path / "logs")])
    assert create.call_args.args[0].bridge_port == port
    run.assert_called_once_with(transport=transport)


@pytest.mark.parametrize("port", ["0", "-1", "65536", "1.5", "bad"])
def test_cli_invalid_bridge_port_never_starts(monkeypatch, capsys, port):
    create = Mock()
    monkeypatch.setattr(server_module, "create_server", create)
    with pytest.raises(SystemExit) as error:
        server_module.main(["--bridge-port", port])
    assert error.value.code == 2
    assert "unrecognized arguments" not in capsys.readouterr().err
    create.assert_not_called()


@pytest.fixture
def p7b_selection(photos):
    primary = {"photo_id": "p7b-private-primary", "path": str(photos.photo),
               "file_format": "RAW", "is_virtual_copy": False, "copy_name": None}
    selected = [primary | {"is_primary": True}]
    for name, path in (("outside", photos.outside), ("allowed", photos.other),
                       ("missing", photos.root / "missing.NEF"),
                       ("prefix", photos.root.with_name("photos-private") / "private.NEF")):
        selected.append(primary | {"photo_id": f"p7b-{name}", "path": str(path),
                                   "is_primary": False})
    selection = {
        "catalog_id": "p7b-private-catalog", "instance_id": "p7b-instance",
        "has_primary": True, "primary": primary, "selection_count": len(selected),
        "truncated": False, "selected_photos": selected, "read_only": True,
        "active_sources": [
            {"name": "Allowed folder", "kind": "folder", "path": str(photos.root)},
            {"name": "Outside folder", "kind": "folder",
             "path": str(photos.root.parent / "outside-folder")},
            {"name": "All Photos", "kind": "catalog", "path": None},
        ],
    }
    assert validate_selection(selection) is selection
    return {"ok": True, "code": "ok", "request_id": "p7b-selection-1",
            "may_have_written": False, "selection": selection}


@pytest.fixture
def p7b_preview(photos):
    with BytesIO() as stream:
        Image.new("RGB", (32, 24), (20, 40, 60)).save(stream, format="JPEG")
        raw = stream.getvalue()
    preview = {
        "catalog_id": "p7b-private-catalog", "photo_id": "p7b-private-primary",
        "path": str(photos.photo), "is_virtual_copy": False, "copy_name": None,
        "mime_type": "image/jpeg", "width": 32, "height": 24, "size_bytes": len(raw),
        "max_edge": 1024, "base64": base64.b64encode(raw).decode("ascii"),
        "rendered_by": "lightroom_export_session", "xmp_applied": True,
    }
    assert validate_preview(preview, path=str(photos.photo), max_edge=1024) is preview
    return {"ok": True, "code": "ok", "request_id": "p7b-preview-1",
            "path": str(photos.photo), "may_have_written": False, "preview": preview}


def p7b_block_path_queries(monkeypatch, paths):
    """Detect stat/lstat, including pathlib symlink checks, on forbidden payload paths."""
    forbidden = {Path(path) for path in paths if path is not None}
    inspected = Mock(side_effect=AssertionError("P7b must not inspect this path"))

    def guard(original):
        def checked(path, *args, **kwargs):
            if isinstance(path, (str, Path)) and Path(path) in forbidden:
                inspected(path)
            return original(path, *args, **kwargs)
        return checked

    for name in ("stat", "lstat"):
        monkeypatch.setattr(os, name, guard(getattr(os, name)))
    return inspected


def p7b_assert_read_error(result, *, path=None, request_id=None,
                          code="bridge_invalid_response"):
    expected = {"ok": False, "code": code, "may_have_written": False}
    if path is not None:
        expected["path"] = str(path)
    if request_id is not None:
        expected["request_id"] = request_id
    assert isinstance(result, CallToolResult) and result.isError
    assert result.structuredContent == expected
    assert len(result.content) == 1 and isinstance(result.content[0], TextContent)
    assert json.loads(result.content[0].text) == expected


@pytest.mark.anyio
@pytest.mark.parametrize("primary_index", [0, 1, 3])
async def test_p7b_selection_filters_paths_before_outside_stat(
    settings, photos, bridge, monkeypatch, p7b_selection, primary_index,
):
    server = configured_server(settings, photos)
    selection = p7b_selection["selection"]
    for index, photo in enumerate(selection["selected_photos"]):
        photo["is_primary"] = index == primary_index
    selection["primary"] = {k: v for k, v in selection["selected_photos"][primary_index].items()
                            if k != "is_primary"}
    assert validate_selection(selection) is selection
    original = copy.deepcopy(p7b_selection)
    outside = {selection["selected_photos"][i]["path"] for i in (1, 4)}
    outside.add(selection["active_sources"][1]["path"])
    inspect = p7b_block_path_queries(monkeypatch, outside)
    bridge.call.return_value = p7b_selection
    result = await server.call_tool("develop", {"action": "selection"})
    assert not result.isError
    expected = copy.deepcopy(original)
    public = expected["selection"]
    records = [public["primary"], *public["selected_photos"], *public["active_sources"]]
    for record in records:
        within = record["path"] is not None and record["path"] not in outside
        record.update(path=record["path"] if within else None, within_allowed_roots=within)
    assert result.structuredContent == expected
    assert json.loads(result.content[0].text) == expected
    assert public["selected_photos"][3]["path"] == str(photos.root / "missing.NEF")
    assert public["selected_photos"][3]["within_allowed_roots"] is True
    assert p7b_selection == original  # Redaction must not mutate the bridge's observation.
    for path in outside:
        assert path not in result.model_dump_json()
        assert path not in json.dumps(audit_records(settings))
    inspect.assert_not_called()
    bridge.call.assert_awaited_once_with("live_selection")


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["photo-inside", "photo-outside", "folder-inside",
                                  "folder-outside", "ancestor"])
async def test_p7b_selection_redacts_symlinks_even_when_target_is_allowed(
    settings, photos, bridge, p7b_selection, kind,
):
    link = photos.root / "link"
    directory = kind.startswith("folder") or kind == "ancestor"
    target = (photos.root if kind in {"folder-inside", "ancestor"} else
              photos.outside.parent if directory else
              photos.photo if kind == "photo-inside" else photos.outside)
    link.symlink_to(target, target_is_directory=directory)
    path = str(link / photos.photo.name if directory else link)
    selection = p7b_selection["selection"]
    selection["primary"]["path"] = selection["selected_photos"][0]["path"] = path
    selection["active_sources"][0]["path"] = str(link)
    assert validate_selection(selection) is selection
    bridge.call.return_value = p7b_selection
    result = await configured_server(settings, photos).call_tool("develop", {"action": "selection"})
    assert not result.isError
    public = result.structuredContent["selection"]
    for record in (public["primary"], public["selected_photos"][0], public["active_sources"][0]):
        assert record["path"] is None and record["within_allowed_roots"] is False
    assert public["selected_photos"][2]["path"] == str(photos.other)
    assert public["selected_photos"][2]["within_allowed_roots"] is True
    assert path not in result.model_dump_json()
    bridge.call.assert_awaited_once_with("live_selection")


@pytest.mark.anyio
@pytest.mark.parametrize("symlink", [False, True])
async def test_p7b_selection_without_roots_keeps_absolute_paths_without_stat(
    settings, photos, bridge, monkeypatch, p7b_selection, symlink,
):
    if symlink:
        link = photos.root / "linked.NEF"
        link.symlink_to(photos.outside)
        p7b_selection["selection"]["primary"]["path"] = str(link)
        p7b_selection["selection"]["selected_photos"][0]["path"] = str(link)
    server = configured_server(settings, photos, Level.READ, allowed=False)
    expected = copy.deepcopy(p7b_selection)
    selection = expected["selection"]
    records = [selection["primary"], *selection["selected_photos"], *selection["active_sources"]]
    inspect = p7b_block_path_queries(monkeypatch, [record["path"] for record in records])
    for record in records:
        record["within_allowed_roots"] = record["path"] is not None
    bridge.call.return_value = p7b_selection
    result = await server.call_tool("develop", {"action": "selection"})
    assert not result.isError and result.structuredContent == expected
    assert json.loads(result.content[0].text) == expected
    inspect.assert_not_called()
    bridge.call.assert_awaited_once_with("live_selection")


@pytest.mark.anyio
@pytest.mark.parametrize("allowed", [False, True])
async def test_p7b_selection_without_primary_preserves_sources(
    settings, photos, bridge, p7b_selection, allowed,
):
    selection = p7b_selection["selection"]
    selection.update(has_primary=False, primary=None, selection_count=0, selected_photos=[])
    assert validate_selection(selection) is selection
    bridge.call.return_value = p7b_selection
    result = await configured_server(settings, photos, allowed=allowed).call_tool(
        "develop", {"action": "selection"})
    assert not result.isError
    public = result.structuredContent["selection"]
    assert public["has_primary"] is False and public["primary"] is None
    assert public["selection_count"] == 0 and public["selected_photos"] == []
    assert public["truncated"] is False and public["read_only"] is True
    assert public["active_sources"] == [
        selection["active_sources"][0] | {"within_allowed_roots": True},
        selection["active_sources"][1] | {
            "path": None if allowed else selection["active_sources"][1]["path"],
            "within_allowed_roots": not allowed},
        selection["active_sources"][2] | {"within_allowed_roots": False},
    ]
    bridge.call.assert_awaited_once_with("live_selection")


@pytest.mark.anyio
@pytest.mark.parametrize("keys,value", [
    (("has_primary",), 1), (("has_primary",), False), (("primary",), None),
    (("selection_count",), True), (("selection_count",), 0), (("truncated",), True),
    (("read_only",), False), (("selected_photos",), {}), (("active_sources",), None),
    (("primary", "path"), "relative.NEF"), (("primary", "path"), "/private/../photo.NEF"),
    (("primary", "is_virtual_copy"), 0), (("primary", "copy_name"), []),
    (("selected_photos", 1, "is_primary"), True),
    (("selected_photos", 1, "photo_id"), "p7b-private-primary"),
    (("selected_photos", 0, "copy_name"), "does-not-match-primary"),
    (("active_sources", 0, "path"), "relative-folder"),
    (("active_sources", 0, "kind"), False), (("instance_id",), ""),
])
async def test_p7b_selection_malformed_structure_never_leaks_payload(
    settings, photos, bridge, p7b_selection, keys, value,
):
    selection = p7b_selection["selection"]
    target = selection
    for key in keys[:-1]:
        target = target[key]
    target[keys[-1]] = value
    with pytest.raises(BridgeError):
        validate_selection(selection)
    bridge.call.return_value = p7b_selection
    result = await configured_server(settings, photos).call_tool("develop", {"action": "selection"})
    p7b_assert_read_error(result, request_id=p7b_selection["request_id"])
    assert "p7b-private" not in result.model_dump_json()
    assert "p7b-private" not in json.dumps(audit_records(settings))
    bridge.call.assert_awaited_once_with("live_selection")


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["missing-source-path", "extra-photo-field", "too-many-sources",
                                  "missing-selected-photo", "extra-selection-field"])
async def test_p7b_selection_rejects_incomplete_or_extra_records(
    settings, photos, bridge, p7b_selection, case,
):
    selection = p7b_selection["selection"]
    if case == "missing-source-path":
        selection["active_sources"][2].pop("path")  # Explicit null is required, not omission.
    elif case == "extra-photo-field":
        selection["selected_photos"][1]["expected_token"] = TOKEN
    elif case == "too-many-sources":
        selection["active_sources"] = [selection["active_sources"][0]] * 21
    elif case == "missing-selected-photo":
        selection["selected_photos"].pop()
    else:
        selection["settings"] = {"private": TOKEN}
    with pytest.raises(BridgeError):
        validate_selection(selection)
    bridge.call.return_value = p7b_selection
    result = await configured_server(settings, photos).call_tool("develop", {"action": "selection"})
    p7b_assert_read_error(result, request_id=p7b_selection["request_id"])
    assert TOKEN not in result.model_dump_json()
    bridge.call.assert_awaited_once_with("live_selection")


@pytest.mark.anyio
@pytest.mark.parametrize("display", [pytest.param(None, id="default"), False, True])
@pytest.mark.parametrize("extended", [False, True], ids=["legacy-p7b", "p0-1"])
async def test_p7b_preview_display_controls_binary_but_never_text(
    settings, photos, bridge, p7b_preview, display, extended,
):
    if extended:
        p7b_preview["preview"].update(PREVIEW_PROVENANCE)
    server = configured_server(settings, photos)
    original = copy.deepcopy(p7b_preview)
    preview = original["preview"]
    encoded = preview["base64"]
    raw = base64.b64decode(encoded, validate=True)
    with Image.open(BytesIO(raw)) as image:
        image.load()
        assert image.format == "JPEG" and image.size == (32, 24)
    digest = hashlib.sha256(raw).hexdigest()
    summary = original | {"read_only": True, "preview": {
        k: v for k, v in (preview | {"sha256": digest}).items() if k != "base64"}}
    args = arguments("export_preview", photos)
    if display is not None:
        args["display"] = display
    bridge.call.return_value = p7b_preview
    async with create_connected_server_and_client_session(server) as session:
        result = await session.call_tool("develop", args)
    assert not result.isError
    text = [item for item in result.content if isinstance(item, TextContent)]
    images = [item for item in result.content if isinstance(item, ImageContent)]
    assert len(text) == 1 and json.loads(text[0].text) == summary
    assert "base64" not in text[0].text and encoded not in text[0].text
    if display is True:
        expected = summary | {"preview": preview | {"sha256": digest}}
        assert result.structuredContent == expected
        assert len(result.content) == 2 and len(images) == 1
        assert images[0].mimeType == "image/jpeg" and images[0].data == encoded
        assert base64.b64decode(images[0].data, validate=True) == raw
        assert hashlib.sha256(base64.b64decode(images[0].data)).hexdigest() == digest
    else:
        assert result.structuredContent == summary
        assert len(result.content) == 1 and images == []
        assert "base64" not in result.model_dump_json() and encoded not in result.model_dump_json()
    assert result.structuredContent["preview"]["sha256"] == digest
    assert p7b_preview == original
    assert encoded not in json.dumps(audit_records(settings))
    bridge.call.assert_awaited_once_with("export_preview", path=str(photos.photo), max_edge=1024)


@pytest.mark.anyio
@pytest.mark.parametrize("max_edge", [256, 1024, 1280])
async def test_p7b_preview_forwards_exact_edge_without_display_to_bridge(
    settings, photos, bridge, p7b_preview, max_edge,
):
    p7b_preview["preview"]["max_edge"] = max_edge
    bridge.call.return_value = p7b_preview
    result = await configured_server(settings, photos).call_tool("develop", {
        **arguments("export_preview", photos), "max_edge": max_edge, "display": True})
    assert not result.isError and result.structuredContent["preview"]["max_edge"] == max_edge
    assert result.structuredContent["preview"]["base64"] == p7b_preview["preview"]["base64"]
    bridge.call.assert_awaited_once_with(
        "export_preview", path=str(photos.photo), max_edge=max_edge)


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["bad-jpeg", "truncated", "png", "fake-width", "fake-height",
                                  "over-512-kib", "wrong-size", "invalid-base64"])
async def test_p7b_preview_rejects_invalid_pixels_and_sizes_without_payload_leak(
    settings, photos, bridge, p7b_preview, case,
):
    preview = p7b_preview["preview"]
    raw = base64.b64decode(preview["base64"], validate=True)
    if case == "bad-jpeg":
        raw = b"\xff\xd8\xffp7b-private-fake-jpeg\xff\xd9"
    elif case == "truncated":
        raw = raw[:-2]  # Valid headers/dimensions; only full pixel decoding catches missing EOI.
        with Image.open(BytesIO(raw)) as image:
            assert image.size == (preview["width"], preview["height"])
            image.verify()
        with Image.open(BytesIO(raw)) as image, pytest.raises(OSError):
            image.load()
    elif case == "png":
        with BytesIO() as stream:
            Image.new("RGB", (32, 24), (20, 40, 60)).save(stream, format="PNG")
            raw = stream.getvalue()
    elif case == "over-512-kib":
        assert MAX_PREVIEW_BYTES == 512 * 1024
        raw += b"\x00" * (MAX_PREVIEW_BYTES + 1 - len(raw))
        assert len(raw) == 512 * 1024 + 1
        with Image.open(BytesIO(raw)) as image:
            image.load()  # A decodable JPEG still must not bypass the byte cap.
    preview.update(base64=base64.b64encode(raw).decode("ascii"), size_bytes=len(raw))
    if case in {"fake-width", "fake-height"}:
        preview[case.removeprefix("fake-")] += 1
    elif case == "wrong-size":
        preview["size_bytes"] += 1
    elif case == "invalid-base64":
        preview["base64"] = "!" + preview["base64"][1:]
    with pytest.raises(BridgeError):
        validate_preview(preview, path=str(photos.photo), max_edge=1024)
    bridge.call.return_value = p7b_preview
    result = await configured_server(settings, photos).call_tool("develop", {
        **arguments("export_preview", photos), "display": True})
    p7b_assert_read_error(result, path=photos.photo, request_id=p7b_preview["request_id"])
    for secret in (preview["base64"], "p7b-private-catalog", "p7b-private-primary"):
        assert secret not in result.model_dump_json()
        assert secret not in json.dumps(audit_records(settings))
    bridge.call.assert_awaited_once_with("export_preview", path=str(photos.photo), max_edge=1024)


@pytest.mark.anyio
@pytest.mark.parametrize("field,value", [
    ("width", True), ("height", 24.0), ("size_bytes", False), ("max_edge", 1024.0),
    ("max_edge", 256), ("xmp_applied", False), ("xmp_applied", 1),
    ("mime_type", "image/png"), ("rendered_by", "embedded_thumbnail"),
    ("is_virtual_copy", 0), ("copy_name", []), ("base64", None),
])
async def test_p7b_preview_rejects_forged_metadata(
    settings, photos, bridge, p7b_preview, field, value,
):
    p7b_preview["preview"][field] = value
    with pytest.raises(BridgeError):
        validate_preview(p7b_preview["preview"], path=str(photos.photo), max_edge=1024)
    bridge.call.return_value = p7b_preview
    result = await configured_server(settings, photos).call_tool("develop", {
        **arguments("export_preview", photos), "display": True})
    p7b_assert_read_error(result, path=photos.photo, request_id=p7b_preview["request_id"])
    bridge.call.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("field,value", PREVIEW_PROVENANCE_FORGERIES)
async def test_p0_1_develop_rejects_invalid_provenance_without_leaking_preview(
    settings, photos, bridge, p7b_preview, field, value,
):
    p7b_preview["preview"].update(PREVIEW_PROVENANCE | {field: value})
    bridge.call.return_value = p7b_preview
    result = await configured_server(settings, photos).call_tool("develop", {
        **arguments("export_preview", photos), "display": True})
    p7b_assert_read_error(result, path=photos.photo, request_id=p7b_preview["request_id"])
    assert not any(isinstance(item, ImageContent) for item in result.content)
    for secret in (p7b_preview["preview"]["base64"], "snapshot_token", "p7b-private-catalog"):
        assert secret not in result.model_dump_json()
        assert secret not in json.dumps(audit_records(settings))
    bridge.call.assert_awaited_once_with("export_preview", path=str(photos.photo), max_edge=1024)


@pytest.mark.anyio
@pytest.mark.parametrize("location", ["envelope", "preview"])
@pytest.mark.parametrize("other", ["other", "outside"])
async def test_p7b_preview_rejects_path_mismatch_without_inspecting_or_disclosing_it(
    settings, photos, bridge, monkeypatch, p7b_preview, location, other,
):
    server = configured_server(settings, photos)
    path = str(getattr(photos, other))
    target = p7b_preview if location == "envelope" else p7b_preview["preview"]
    target["path"] = path
    inspect = p7b_block_path_queries(monkeypatch, [path])
    bridge.call.return_value = p7b_preview
    result = await server.call_tool("develop", {
        **arguments("export_preview", photos), "display": True})
    p7b_assert_read_error(
        result, path=photos.photo, request_id=p7b_preview["request_id"],
        code="bridge_target_mismatch" if location == "envelope" else "bridge_invalid_response")
    assert path not in result.model_dump_json()
    assert p7b_preview["preview"]["base64"] not in result.model_dump_json()
    inspect.assert_not_called()
    bridge.call.assert_awaited_once_with("export_preview", path=str(photos.photo), max_edge=1024)


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["selection", "export_preview"])
@pytest.mark.parametrize("ok", [False, True])
@pytest.mark.parametrize("written", [True, None, 0, 1, "false"])
async def test_p7b_live_reads_reject_nonfalse_write_evidence(
    settings, photos, bridge, p7b_selection, p7b_preview, action, ok, written,
):
    payload = copy.deepcopy(p7b_selection if action == "selection" else p7b_preview)
    if not ok:
        payload.pop("selection" if action == "selection" else "preview")
        payload.update(ok=False, code="sdk_error")
    payload["may_have_written"] = written
    bridge.call.return_value = payload
    args = arguments(action, photos)
    if action == "export_preview":
        args["display"] = True
    result = await configured_server(settings, photos).call_tool("develop", args)
    p7b_assert_read_error(result, path=photos.photo if action == "export_preview" else None)
    assert "p7b-private" not in result.model_dump_json()
    assert "p7b-private" not in json.dumps(audit_records(settings))
    bridge.call.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["selection", "export_preview"])
@pytest.mark.parametrize("case", ["missing-write-evidence", "extra-token", "error-with-payload",
                                  "missing-payload", "invalid-request-id"])
async def test_p7b_live_reads_reject_invalid_envelopes_without_payload_leak(
    settings, photos, bridge, p7b_selection, p7b_preview, action, case,
):
    payload = copy.deepcopy(p7b_selection if action == "selection" else p7b_preview)
    key = "selection" if action == "selection" else "preview"
    rid = payload["request_id"]
    if case == "missing-write-evidence":
        payload.pop("may_have_written")
    elif case == "extra-token":
        payload["expected_token"] = TOKEN
    elif case == "error-with-payload":
        payload.update(ok=False, code="sdk_error")
    elif case == "missing-payload":
        payload.pop(key)
    else:
        payload["request_id"] = "p7b-private/invalid-id"
    bridge.call.return_value = payload
    result = await configured_server(settings, photos).call_tool(
        "develop", arguments(action, photos))
    p7b_assert_read_error(
        result, path=photos.photo if action == "export_preview" else None,
        request_id=rid if case in {"error-with-payload", "missing-payload"} else None)
    assert TOKEN not in result.model_dump_json() and "p7b-private" not in result.model_dump_json()
    bridge.call.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("action,code", [
    ("selection", "no_catalog"), ("selection", "bridge_timeout"),
    ("export_preview", "export_failed"), ("export_preview", "export_too_large"),
    ("export_preview", "export_cleanup_failed"),
])
async def test_p7b_live_read_failures_preserve_safe_code_without_retry(
    settings, photos, bridge, action, code,
):
    bridge.call.return_value = {"ok": False, "code": code, "may_have_written": False}
    result = await configured_server(settings, photos).call_tool(
        "develop", arguments(action, photos))
    p7b_assert_read_error(result, path=photos.photo if action == "export_preview" else None,
                          code=code)
    assert [row["status"] for row in audit_records(settings)] == ["started", "error"]
    bridge.call.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("level", list(Level))
async def test_p7b_public_action_surface_matches_config_and_permission_level(
    settings, photos, bridge, level,
):
    server = configured_server(settings, photos, level)
    expected = ["status", "snapshot", "result", "selection", "export_preview"]
    if level != Level.READ:
        expected.append("apply")
    async with create_connected_server_and_client_session(server) as session:
        tools = (await session.list_tools()).tools
        develop = next(tool for tool in tools if tool.name == "develop")
        assert len(tools) == 10
        schema = develop.inputSchema
        assert schema["properties"]["action"]["enum"] == expected
        assert schema["properties"]["max_edge"] == {
            "type": "integer", "minimum": 256, "maximum": 1280, "default": 1024}
        assert schema["properties"]["display"] == {"type": "boolean", "default": False}
        assert schema["additionalProperties"] is False
        assert develop.annotations.readOnlyHint is (level == Level.READ)
        for action in expected:
            jsonschema.validate(arguments(action, photos), schema)
        config = await session.call_tool("config", {"action": "get"})
        assert not config.isError and config.structuredContent["actions"]["develop"] == expected
    bridge.factory.assert_not_called()
    bridge.call.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("level", list(Level))
@pytest.mark.parametrize("action", ["status", "snapshot", "result", "selection", "export_preview"])
async def test_p7b_read_actions_work_at_all_levels_without_local_writes(
    settings, photos, bridge, p7b_selection, p7b_preview, level, action,
):
    server = configured_server(settings, photos, level)
    args = arguments(action, photos)
    payload = (p7b_selection if action == "selection" else
               p7b_preview if action == "export_preview" else job_response(**args))
    before = {path: path.read_bytes() for path in photos.root.iterdir()}
    bridge.call.return_value = payload
    result = await server.call_tool("develop", args)
    assert not result.isError and result.structuredContent["ok"] is True
    if action == "selection":
        assert result.structuredContent["selection"]["read_only"] is True
        expected = call("live_selection")
    elif action == "export_preview":
        assert result.structuredContent["read_only"] is True
        assert result.structuredContent["may_have_written"] is False
        expected = call("export_preview", path=str(photos.photo), max_edge=1024)
    else:
        assert result.structuredContent == payload
        expected = call(action, **{k: v for k, v in args.items() if k != "action"})
    assert bridge.call.await_args_list == [expected]
    assert bridge.factory.call_args.args[0].level == level
    assert {path: path.read_bytes() for path in photos.root.iterdir()} == before


@pytest.mark.anyio
async def test_p7b_read_level_still_rejects_apply_before_file_access(
    settings, photos, bridge, monkeypatch,
):
    server = configured_server(settings, photos, Level.READ)
    inspect = Mock(side_effect=AssertionError("read level must reject apply before file access"))
    monkeypatch.setattr(server_module.FilePolicy, "check", inspect)
    async with create_connected_server_and_client_session(server) as session:
        result = await session.call_tool("develop", arguments("apply", photos))
    assert result.isError and result.structuredContent is None
    inspect.assert_not_called()
    bridge.factory.assert_not_called()
    bridge.call.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("level", list(Level))
async def test_p7b_preview_requires_explicit_roots_before_file_access(
    settings, photos, bridge, monkeypatch, level,
):
    server = configured_server(settings, photos, level, allowed=False)
    inspect = Mock(side_effect=AssertionError("missing roots must fail before file access"))
    monkeypatch.setattr(server_module.FilePolicy, "check", inspect)
    with pytest.raises(ToolError, match="allow-root"):
        await server.call_tool("develop", arguments("export_preview", photos))
    inspect.assert_not_called()
    bridge.factory.assert_not_called()
    bridge.call.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["outside", "relative", "empty", "nul", "missing", "directory",
                                  "xmp", "symlink", "hardlink", "ancestor-escape", "url"])
async def test_p7b_preview_file_policy_rejects_unsafe_request_before_bridge(
    settings, photos, bridge, case,
):
    target = photos.root / "unsafe.NEF"
    if case == "symlink":
        target.symlink_to(photos.photo)
    elif case == "hardlink":
        target.hardlink_to(photos.photo)
    elif case == "ancestor-escape":
        directory = photos.root / "escape"
        directory.symlink_to(photos.outside.parent, target_is_directory=True)
        target = directory / photos.outside.name
    elif case == "directory":
        target.mkdir()
    elif case == "xmp":
        target = photos.root / "sidecar.xmp"
        target.write_text("not a photo")
    else:
        target = {"outside": photos.outside, "relative": "relative.NEF", "empty": "",
                  "nul": "/invalid\x00.NEF", "missing": target,
                  "url": "https://not-local.invalid/photo.NEF"}[case]
    server = configured_server(settings, photos, Level.READ)
    with pytest.raises(REJECTIONS):
        await server.call_tool("develop", {"action": "export_preview", "path": str(target)})
    bridge.factory.assert_not_called()
    bridge.call.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("suffix", sorted(PHOTO_TYPES))
async def test_p7b_preview_accepts_supported_photo_paths_without_sidecars(
    settings, photos, bridge, p7b_preview, suffix,
):
    path = photos.root / ("p7b-supported" + suffix.upper())
    path.write_bytes(b"synthetic photo; mocked export only")
    p7b_preview["path"] = p7b_preview["preview"]["path"] = str(path)
    bridge.call.return_value = p7b_preview
    result = await configured_server(settings, photos, Level.READ).call_tool(
        "develop", {"action": "export_preview", "path": str(path)})
    assert not result.isError
    assert result.structuredContent["path"] == str(path)
    assert result.structuredContent["preview"]["path"] == str(path)
    assert not path.with_suffix(".xmp").exists()
    bridge.call.assert_awaited_once_with("export_preview", path=str(path), max_edge=1024)


@pytest.mark.anyio
@pytest.mark.parametrize("action,field", [
    (action, field)
    for action, fields in (
        ("status", ("path", "request_id", "params", "expected_token", "confirmed",
                    "max_edge", "display")),
        ("snapshot", ("request_id", "params", "expected_token", "confirmed",
                      "max_edge", "display")),
        ("result", ("params", "expected_token", "confirmed", "max_edge", "display")),
        ("selection", ("path", "request_id", "params", "expected_token", "confirmed",
                       "max_edge", "display")),
        ("export_preview", ("request_id", "params", "expected_token", "confirmed")),
        ("apply", ("max_edge", "display")),
    )
    for field in fields
])
@pytest.mark.parametrize("value", [None, False])
async def test_p7b_unrelated_fields_reject_null_and_false_before_dispatch(
    settings, photos, bridge, monkeypatch, action, field, value,
):
    server = configured_server(settings, photos)
    schema = next(tool.inputSchema for tool in await server.list_tools() if tool.name == "develop")
    args = arguments(action, photos) | {field: value}
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(args, schema)
    inspect = Mock(side_effect=AssertionError("invalid fields must fail before file access"))
    monkeypatch.setattr(server_module.FilePolicy, "check", inspect)
    with pytest.raises(jsonschema.ValidationError):
        await server.call_tool("develop", args)
    inspect.assert_not_called()
    bridge.factory.assert_not_called()
    bridge.call.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("level", list(Level))
@pytest.mark.parametrize("max_edge", [1024.0, 256.0, 1280.0, 1024.5, True, False, None,
                                      "1024", 255, 1281])
async def test_p7b_max_edge_rejects_float_bool_and_invalid_values_before_coercion(
    settings, photos, bridge, monkeypatch, level, max_edge,
):
    server = configured_server(settings, photos, level)
    inspect = Mock(side_effect=AssertionError("invalid max_edge must fail before file access"))
    monkeypatch.setattr(server_module.FilePolicy, "check", inspect)
    error = ValueError if type(max_edge) is float and max_edge.is_integer() else (
        jsonschema.ValidationError)
    with pytest.raises(error):
        await server.call_tool("develop", {
            **arguments("export_preview", photos), "max_edge": max_edge})
    inspect.assert_not_called()
    bridge.factory.assert_not_called()
    bridge.call.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("display", [None, 0, 1, "false", "true", [], {}])
async def test_p7b_display_rejects_null_and_nonboolean_types_before_dispatch(
    settings, photos, bridge, monkeypatch, display,
):
    server = configured_server(settings, photos)
    inspect = Mock(side_effect=AssertionError("invalid display must fail before file access"))
    monkeypatch.setattr(server_module.FilePolicy, "check", inspect)
    with pytest.raises(jsonschema.ValidationError):
        await server.call_tool("develop", {
            **arguments("export_preview", photos), "display": display})
    inspect.assert_not_called()
    bridge.factory.assert_not_called()
    bridge.call.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("nested", [False, True])
async def test_p7b_review_selection_stops_before_stat_below_outside_symlink(
    settings, photos, bridge, monkeypatch, p7b_selection, nested,
):
    link = photos.root / "p7b-outside-link"
    link.symlink_to(photos.outside.parent, target_is_directory=True)
    parent = link / "private-folder" / "nested" if nested else link
    selection = p7b_selection["selection"]
    selection["primary"]["path"] = str(parent / photos.outside.name)
    selection["selected_photos"][0]["path"] = selection["primary"]["path"]
    selection["selected_photos"][2]["path"] = str(parent / "other.NEF")
    selection["active_sources"][0]["path"] = str(parent / "source-folder")
    assert validate_selection(selection) is selection
    original = copy.deepcopy(p7b_selection)
    server = configured_server(settings, photos)
    bridge.call.return_value = p7b_selection
    forbidden = Mock(side_effect=AssertionError("must not stat/lstat below an outside symlink"))
    inspected_link = Mock()

    def guard(original_method):
        def checked(path, *args, **kwargs):
            if isinstance(path, (str, Path)):
                candidate = Path(path)
                if candidate != link and candidate.is_relative_to(link):
                    forbidden(candidate)
                if candidate == link:
                    inspected_link(candidate)
            return original_method(path, *args, **kwargs)
        return checked

    # Block pathlib and OS queries: Python 3.14 is_symlink() can use os.lstat directly.
    with monkeypatch.context() as patch:
        for owner in (Path, os):
            for name in ("stat", "lstat"):
                patch.setattr(owner, name, guard(getattr(owner, name)))
        result = await server.call_tool("develop", {"action": "selection"})
    assert not result.isError
    public = result.structuredContent["selection"]
    for actual, source in (
        (public["primary"], selection["primary"]),
        (public["selected_photos"][0], selection["selected_photos"][0]),
        (public["selected_photos"][2], selection["selected_photos"][2]),
        (public["active_sources"][0], selection["active_sources"][0]),
    ):
        assert actual == source | {"path": None, "within_allowed_roots": False}
        assert source["path"] not in result.model_dump_json()
    assert public["selected_photos"][3] == (
        selection["selected_photos"][3] | {"within_allowed_roots": True})
    assert json.loads(result.content[0].text) == result.structuredContent
    assert p7b_selection == original
    forbidden.assert_not_called()
    inspected_link.assert_called_with(link)
    bridge.call.assert_awaited_once_with("live_selection")


@pytest.mark.anyio
@pytest.mark.parametrize("display", [False, True])
async def test_p7b_review_preview_completion_audit_failure_removes_binary(
    settings, photos, bridge, monkeypatch, p7b_preview, display,
):
    server = configured_server(settings, photos)
    original = copy.deepcopy(p7b_preview)
    encoded = original["preview"]["base64"]
    digest = hashlib.sha256(base64.b64decode(encoded, validate=True)).hexdigest()
    expected = original | {"read_only": True, "preview": {
        k: v for k, v in (original["preview"] | {"sha256": digest}).items() if k != "base64"}}
    bridge.call.return_value = p7b_preview
    append = server.audit.append

    def fail_completion(record):
        if record["status"] == "started":
            append(record)
            return
        assert record["status"] == "ok"  # The export succeeded before completion auditing failed.
        bridge.call.assert_awaited_once_with(
            "export_preview", path=str(photos.photo), max_edge=1024)
        raise OSError("p7b completion audit unavailable")

    audit = Mock(side_effect=fail_completion)
    monkeypatch.setattr(server.audit, "append", audit)
    async with create_connected_server_and_client_session(server) as session:
        result = await session.call_tool("develop", {
            **arguments("export_preview", photos), "display": display})
    assert result.isError
    public = result.structuredContent
    assert public["audit_status"] == "completion_failed"
    assert public["result"] == expected
    assert public["result"]["may_have_written"] is False
    assert public["result"]["preview"]["sha256"] == digest
    assert len(result.content) == 1 and isinstance(result.content[0], TextContent)
    assert not any(isinstance(item, ImageContent) for item in result.content)
    assert json.loads(result.content[0].text) == public
    for serialized in (result.content[0].text, json.dumps(public), result.model_dump_json()):
        assert "base64" not in serialized and encoded not in serialized
    assert [entry.args[0]["status"] for entry in audit.call_args_list] == ["started", "ok"]
    records = audit_records(settings)
    assert [record["status"] for record in records] == ["started"]
    assert public["request_id"] == records[0]["request_id"] != original["request_id"]
    assert encoded not in json.dumps(records)
    assert p7b_preview == original
    bridge.call.assert_awaited_once_with("export_preview", path=str(photos.photo), max_edge=1024)
    assert request_id.get() is None


@pytest.mark.anyio
@pytest.mark.parametrize("display", [False, True])
async def test_p7b_review_preview_start_audit_failure_prevents_dispatch(
    settings, photos, bridge, monkeypatch, p7b_preview, display,
):
    server = configured_server(settings, photos)
    bridge.call.return_value = p7b_preview
    audit = Mock(side_effect=OSError("p7b start audit unavailable"))
    inspect = Mock(side_effect=AssertionError("no file access before start audit"))
    monkeypatch.setattr(server.audit, "append", audit)
    monkeypatch.setattr(server_module.FilePolicy, "check", inspect)
    with pytest.raises(OSError, match="p7b start audit unavailable"):
        await server.call_tool("develop", {
            **arguments("export_preview", photos), "display": display})
    audit.assert_called_once()
    assert audit.call_args.args[0]["status"] == "started"
    inspect.assert_not_called()
    bridge.factory.assert_not_called()
    bridge.call.assert_not_awaited()
    assert request_id.get() is None


def p8_response(photos, *, action="snapshot", params=None, changed=True):
    payload = job_response(action, path=photos.photo, request_id=OPERATION,
                           params={"Exposure2012": 0}, changed=changed)
    snap = p8_snapshot(SimpleNamespace(path=str(photos.photo)))
    if action == "apply":
        snap.update(photo_id="copy-1" if changed else "original-1",
                    is_virtual_copy=changed, copy_name="working copy" if changed else "")
        snap["settings"].update(params or {})
        if changed and set(params or {}) & {"IncrementalTemperature", "IncrementalTint"}:
            snap["settings"]["WhiteBalance"] = "Custom"
        snap["params"] = current_params(snap["settings"])
    if action == "snapshot":
        snap["profile_observations"] = profile_observations(snap["settings"])
    payload["snapshot"] = snap
    return payload


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["snapshot", "result", "apply"])
@pytest.mark.parametrize("name,value", list(P8_TARGETS.items()))
async def test_p8_public_develop_native_types_survive_snapshot_apply_result(
    settings, photos, bridge, action, name, value,
):
    args = arguments(action, photos)
    if action == "apply":
        args["params"] = {name: value}
    payload = p8_response(photos, action="apply" if action != "snapshot" else action,
                          params={name: value})
    bridge.call.return_value = payload
    server = configured_server(settings, photos)
    async with create_connected_server_and_client_session(server) as session:
        result = await session.call_tool("develop", args)
    assert not result.isError, result.content
    assert result.structuredContent == payload
    if action != "snapshot":
        observed = result.structuredContent["snapshot"]["params"][name]
        assert observed == value and type(observed) is type(value)
    bridge.call.assert_awaited_once_with(action, **{k: v for k, v in args.items() if k != "action"})


@pytest.mark.anyio
@pytest.mark.parametrize("name,value", P8_BAD_TARGETS)
async def test_p8_public_develop_bad_targets_rejected_before_bridge(
    settings, photos, bridge, name, value,
):
    async with create_connected_server_and_client_session(configured_server(settings, photos)) as s:
        result = await s.call_tool("develop", {**arguments("apply", photos),
                                              "params": {"Exposure2012": 1, name: value}})
    assert result.isError
    bridge.factory.assert_not_called()
    bridge.call.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("absolute", ["Temp", "Tint"])
@pytest.mark.parametrize("relative", ["IncrementalTemperature", "IncrementalTint"])
async def test_p8_public_develop_mixed_wb_rejected_before_bridge(
    settings, photos, bridge, absolute, relative,
):
    args = arguments("apply", photos) | {"params": {
        absolute: 5500 if absolute == "Temp" else 0, relative: 0}}
    async with create_connected_server_and_client_session(configured_server(settings, photos)) as s:
        result = await s.call_tool("develop", args)
    assert result.isError
    bridge.factory.assert_not_called()
    bridge.call.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("name,value", list(P8_TARGETS.items()))
@pytest.mark.parametrize("case", ["missing-param", "missing-raw", "wrong", "coerced"])
async def test_p8_public_develop_rejects_missing_mismatched_or_coerced_readback(
    settings, photos, bridge, name, value, case,
):
    args = arguments("apply", photos) | {"params": {name: value}}
    payload = p8_response(photos, action="apply", params={name: value})
    snap = payload["snapshot"]
    if case == "missing-param":
        snap["params"].pop(name)
    elif case == "missing-raw":
        snap["settings"].pop(name)
    else:
        bad = (P8_MODES.get(name, 0) if case == "wrong"
               else 1 if type(value) is bool else "1" if type(value) is int else 1)
        snap["settings"][name] = bad
        snap["params"] = current_params(snap["settings"])
    bridge.call.return_value = payload
    result = await configured_server(settings, photos).call_tool("develop", args)
    assert result.isError and result.structuredContent["code"] == "bridge_invalid_response"
    assert result.structuredContent["may_have_written"] is True
    assert "snapshot" not in result.structuredContent
    assert "backup_path" not in result.structuredContent
    bridge.call.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("delta,ok", [(0.0, True), (0.0000005, True), (0.000002, False)])
@pytest.mark.parametrize("changed", [False, True])
async def test_p8_public_develop_relative_readback_tolerance(
    settings, photos, bridge, delta, ok, changed,
):
    params = {"IncrementalTemperature": 20}
    payload = p8_response(photos, action="apply", params=params, changed=changed)
    snap = payload["snapshot"]
    snap["settings"]["IncrementalTemperature"] += delta
    snap["params"] = current_params(snap["settings"])
    bridge.call.return_value = payload
    result = await configured_server(settings, photos).call_tool(
        "develop", arguments("apply", photos) | {"params": params})
    assert result.isError is (not ok), result.content
    if ok:
        assert result.structuredContent == payload
    else:
        assert result.structuredContent["may_have_written"] is True
        assert result.structuredContent["code"] == "bridge_invalid_response"


@pytest.mark.anyio
@pytest.mark.parametrize("tool,action", [("develop", "apply"), ("develop", "result"),
                                        ("workbench", "edit"), ("workbench", "result")])
async def test_p8_public_diagnostics_preserve_types_and_pair_support(
    settings, photos, bridge, tool, action,
):
    from test_workbench_server import arguments as workbench_args

    args = (arguments if tool == "develop" else workbench_args)(action, photos)
    if action in {"apply", "edit"}:
        args["params"] = {k: v for k, v in P8_TARGETS.items() if k != "IncrementalTint"}
    diagnostics = {k: {"expected": v, "actual": None} for k, v in P8_TARGETS.items()}
    diagnostics["IncrementalTint"]["expected"] = -0.25
    diagnostics["WhiteBalance"] = {"expected": "Custom", "actual": "As Shot"}
    payload = job_error(photos.photo, "readback_mismatch", readback_mismatches=diagnostics)
    payload["request_id"] = args["request_id"]
    bridge.call.return_value = payload
    result = await configured_server(settings, photos).call_tool(tool, args)
    assert result.isError and result.structuredContent == payload
    assert result.structuredContent["may_have_written"] is True
    assert "snapshot" not in result.structuredContent
    assert TOKEN not in json.dumps(audit_records(settings))


@pytest.mark.anyio
@pytest.mark.parametrize("with_curve", [False, True])
@pytest.mark.parametrize("changed", [False, True])
async def test_p8_public_mcp_to_real_bridge_asgi_prepare_commit_result(
    tmp_path, monkeypatch, offline_only, with_curve, changed,
):
    # Only ASGI transports; the autouse guard still forbids sockets, processes and GUI.
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: offline_only(**kw)
                        if isinstance(kw.get("transport"), httpx.ASGITransport)
                        else pytest.fail("non-ASGI client"))
    async with running(tmp_path, wait=2) as env:
        before = await seed_p8(env)
        sent = []

        async def record(request):
            sent.append(json.loads(request.content))

        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: offline_only(
            **kw, transport=httpx.ASGITransport(app=env.app), event_hooks={"request": [record]}))
        server = server_module.create_server(replace(
            env.settings, bridge_port=PORT, log_dir=tmp_path / "mcp-logs"))
        params = dict(P8_TARGETS) if changed else P8_MODES | {"IncrementalTemperature": 0}
        changes = params | {"WhiteBalance": "Custom"} if changed else {}
        args = {"action": "apply", "path": env.path, "request_id": "p8-mcp",
                "expected_token": before["expected_token"], "params": params}
        if with_curve:
            params["ToneCurvePV2012"] = list(B_TARGET if changed else before["params"][B_NAMES[0]])
            args["confirmed"] = True
            if changed:
                changes.update(ToneCurvePV2012=list(B_TARGET), ToneCurveName2012="Custom")
        async with create_connected_server_and_client_session(server) as session:
            task = asyncio.create_task(session.call_tool("develop", args))
            try:
                deadline = asyncio.get_running_loop().time() + 2
                while env.service.active is None:
                    if task.done():
                        pytest.fail(f"P8 public admission rejected: {(await task).content}")
                    assert asyncio.get_running_loop().time() < deadline
                    await asyncio.sleep(0.001)
                job = (await poll(env)).json()["job"]
                assert job["params"] == params and "confirmed" not in job
                assert env.service.jobs[job["request_id"]]["changes"] == changes
                if changed:
                    backup = (await prepare(env, job, before)).json()["backup_path"]
                    worker_result = p8_success(job, before, backup, changes)
                else:
                    worker_result = {"ok": True, "code": "ok", "changed": False,
                                     "snapshot": before | {"expected_token": "p8-mcp-noop"}}
                assert (await finish(env, job, worker_result)).json() == {"ok": True}
                response = await task
                assert not response.isError, response.content
                assert response.structuredContent["changed"] is changed
                query = {"action": "result", "path": env.path, "request_id": "p8-mcp"}
                assert (await session.call_tool("develop", query)).structuredContent == (
                    response.structuredContent)
                assert (await session.call_tool("develop", args)).structuredContent == (
                    response.structuredContent)
                assert [item["action"] for item in sent] == ["apply", "result", "apply"]
                assert (await poll(env)).json()["job"] is False
                assert len(list(env.service.store.backups.iterdir())) == int(changed)
                assert Path(env.path).read_bytes() == b""
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
