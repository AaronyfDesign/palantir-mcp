"""D6 MCP contracts, synthetic worker evidence and official in-memory transport only.

No Lightroom/UI, network, subprocess, XMP writer or metadata reread is permitted.
"""

import asyncio
import copy
import json
import os
import socket
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import httpx
import jsonschema
import pytest
from mcp.server.fastmcp.exceptions import ToolError
from mcp.shared.memory import create_connected_server_and_client_session
from test_bridge import INSTANCE, PORT, finish, poll, prepare, running

from palantir_mcp import masks
from palantir_mcp import server as server_module
from palantir_mcp.params import current_params, profile_observations
from palantir_mcp.settings import Level

READS = ("inspect", "result", "guide")
WRITES = ("create", "update", "xmp")
LOCAL = (
    "LocalExposure2012", "LocalContrast2012", "LocalHighlights2012", "LocalShadows2012",
    "LocalWhites2012", "LocalBlacks2012", "LocalClarity2012", "LocalDehaze", "LocalTexture",
    "LocalSaturation", "LocalTemperature", "LocalTint", "LocalSharpness",
    "LocalLuminanceNoise", "LocalMoire", "LocalDefringe",
)
TYPES = {"subject", "sky", "background", "objects", "people", "landscape",
         "radial", "linear", "brush", "color", "luminance", "depth"}
RID = "mask-operation-1"
TOKEN = "opaque-D3-token-not-a-native-mask-hash"
GROUPS = "MaskGroupBasedCorrections"
REJECTIONS = (jsonschema.ValidationError, ToolError)


@pytest.fixture(autouse=True)
def offline_only(monkeypatch):
    async_client = httpx.AsyncClient

    def forbidden(*args, **kwargs):
        pytest.fail("Mask contracts must not use network, processes, UI, XMP or reread")

    for owner, names in (
        (socket.socket, ("connect", "connect_ex")),
        (httpx, ("AsyncClient", "Client")),
        (subprocess, ("Popen", "run", "call", "check_call", "check_output")),
        (os, ("system",)),
        (server_module.Catalog, ("scan", "photo")),
        (server_module.LightroomRereader, ("reread",)),
        (server_module.XmpWriter, ("patch", "restore", "backup", "commit")),
        (server_module.FilePolicy, ("sidecar", "writable_sidecar")),
        (server_module.ExifTool, ("_run",)),
    ):
        for name in names:
            monkeypatch.setattr(owner, name, forbidden)
    monkeypatch.setattr(server_module.ExifTool, "version", lambda self: "offline")
    monkeypatch.setattr(server_module, "read_xmp", forbidden)
    return async_client  # Only explicit in-process ASGI transports may use this below.


@pytest.fixture
def photos(tmp_path):
    root = tmp_path / "photos"
    root.mkdir()
    photo, other, outside = root / "current.NEF", root / "other.NEF", tmp_path / "outside.NEF"
    for target in (photo, other, outside):
        target.write_bytes(b"synthetic photo; never opened by Lightroom")
    return SimpleNamespace(root=root, photo=photo, other=other, outside=outside)


@pytest.fixture
def bridge(monkeypatch):
    client = SimpleNamespace(call=AsyncMock())
    factory = Mock(return_value=client)
    monkeypatch.setattr(server_module, "BridgeClient", factory)
    return SimpleNamespace(factory=factory, call=client.call)


def configured(settings, photos, level=Level.PATCH, allowed=True):
    return server_module.create_server(replace(
        settings, level=level, allow_roots=(photos.root,) if allowed else (),
    ))


def arguments(action, photos, **overrides):
    result = {"action": action}
    if action != "guide":
        result["path"] = str(photos.photo)
    if action in ("create", "update", "result"):
        result["request_id"] = RID
    if action in ("create", "update"):
        result.update(expected_token=TOKEN, params={"LocalExposure2012": 0.25})
        result.update({"mask_type": "subject"} if action == "create" else
                      {"correction_id": "correction-1"})
    if action == "xmp":
        result.update(confirm_xmp_mode=True, source_is_master=True)
    return result | overrides


def capabilities(api=True, version="15.0-unverified-fixture"):
    return {"lr_version": version, "api_present": api, "host_verified": False,
            "types": {kind: {"status": "unprobed" if api else "unsupported",
                             "reason": "Host unverified; fixture only."} for kind in TYPES}}


def group(identifier="correction-1", **params):
    return {"CorrectionSyncID": identifier, "CorrectionName": "test mask",
            "CorrectionMasks": [{"What": "Mask/Image", "MaskID": "image-1",
                                 "MaskDigest": "opaque-fixture-digest",
                                 "WholeImageArea": [0, 0, 1, 1], "MaskActive": True,
                                 "ErrorReason": 0}], **params}


def success(action, photos, **overrides):
    args = arguments(action, photos, **overrides)
    written = action in ("create", "update")
    raw = {"Exposure2012": 0.5, "Temperature": 5500, "Tint": 0,
           "WhiteBalance": "Custom", "ToneCurve": [0, 0, 255, 255],
           "opaque": {"path": "relative/sdk/path", "request_id": 17,
                      "photo_id": {"curve": [None, True]}}}
    master = copy.deepcopy(raw)
    current = group(**(args["params"] if written else {"LocalExposure2012": 0.125}))
    if "name" in args:
        current["CorrectionName"] = args["name"]
    if action == "update":
        current["CorrectionSyncID"] = args["correction_id"]
    raw[GROUPS] = [current]
    snapshot = {"catalog_id": "catalog-1", "photo_id": "copy-1" if written else "master-1",
                "path": args["path"], "is_virtual_copy": written,
                "copy_name": "Palantir Work " + RID if written else "",
                "settings": raw, "params": {"Exposure2012": 0.5, "Temp": 5500, "Tint": 0},
                "expected_token": "returned-D3-token", "instance_id": "instance-1",
                "lastEditTime": 120.5, "editCount": 2}
    result = {"ok": True, "code": "ok", "path": args["path"], "request_id": RID,
              "snapshot": snapshot}
    if not written:
        snapshot["profile_observations"] = profile_observations(raw)
        result.update(capabilities=capabilities(), masks=[{
            "correction_id": "correction-1", "name": "test mask", "geometry_ready": True,
            "params": {"LocalExposure2012": 0.125},
        }])
        return result
    source = {"catalog_id": "catalog-1", "photo_id": "master-1" if action == "create"
              else "copy-1", "path": args["path"]}
    targets = []
    if action == "create":
        targets.append({"photo_id": "copy-1", "is_virtual_copy": True,
                        "operation": "createNewMask", "key": args["mask_type"]})
    targets.append({"photo_id": "copy-1", "is_virtual_copy": True,
                    "operation": "applyDevelopSettings", "key": GROUPS})
    result.update(changed=True, source=source, sdk_verified=True, history_verified=False,
                  preview_verified=False, backup_path="/bridge/backups/mask-operation.json",
                  evidence={"master": {"catalog_id": "catalog-1", "photo_id": "master-1",
                                       "path": args["path"], "before": master,
                                       "after": copy.deepcopy(master)}, "write_targets": targets},
                  mask={"correction_id": current["CorrectionSyncID"],
                        "type": args["mask_type"] if action == "create" else "existing",
                        "creation": "verified" if action == "create" else "not_requested",
                        "adjustment": "verified", "geometry_ready": True,
                        "panel_verified": False, "coverage_verified": False})
    return result


def failure(photos, code="mask_geometry_pending", written=True, **extra):
    return {"ok": False, "code": code, "path": str(photos.photo), "request_id": RID,
            "may_have_written": written, **extra}


def public_expected(expected):
    result = copy.deepcopy(expected)
    api = expected.get("capabilities", {}).get("api_present")
    result.update(host_verified=False, boundary_v2=masks.capability_boundary(api))
    if "capabilities" in result:
        result["capabilities"]["boundary_v2"] = masks.capability_boundary(api)
    return result


def assert_result(result, expected):
    assert result.isError is (expected["ok"] is not True)
    assert result.structuredContent == json.loads(result.content[0].text)
    assert result.structuredContent == public_expected(expected)


@pytest.mark.anyio
@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("forged", [False, True])
async def test_p21_mask_inspect_shared_profile_observations(
    settings, photos, bridge, legacy, forged,
):
    payload = success("inspect", photos)
    snap = payload["snapshot"]
    snap["settings"].update(CameraProfile="Vendor", Look={"Name": "X", "Amount": 1})
    snap["params"] = current_params(snap["settings"])
    expected = profile_observations(snap["settings"])
    if legacy:
        snap.pop("profile_observations")
    else:
        snap["profile_observations"] = copy.deepcopy(expected)
        if forged:
            snap["profile_observations"]["Look"]["value"]["Amount"] = True
    original = copy.deepcopy(payload)
    bridge.call.return_value = payload
    result = await configured(settings, photos).call_tool("mask", arguments("inspect", photos))
    if forged and not legacy:
        assert result.isError and result.structuredContent["code"] == "bridge_invalid_response"
    else:
        assert not result.isError, result.content
        assert result.structuredContent["snapshot"]["profile_observations"] == expected
    assert payload == original


@pytest.mark.anyio
@pytest.mark.parametrize("level", list(Level))
async def test_official_memory_surface_schema_config_instructions(settings, photos, bridge, level):
    server = configured(settings, photos, level)
    async with create_connected_server_and_client_session(server) as session:
        tools = {t.name: t for t in (await session.list_tools()).tools}
        assert set(tools) == {"image", "xmp", "catalog", "config", "develop",
                              "workbench", "mask", "lr_ops", "photoshop", "nx_studio"}
        schema = tools["mask"].inputSchema
        actions = READS + (() if level == Level.READ else WRITES)
        assert schema["properties"]["action"]["enum"] == list(actions)
        assert len(schema["oneOf"]) == len(actions)
        assert schema["additionalProperties"] is False
        for action, branch in zip(actions, schema["oneOf"], strict=True):
            assert branch["properties"]["action"] == {"const": action}
            assert branch["additionalProperties"] is False
            jsonschema.validate(arguments(action, photos), schema)
        if level != Level.READ:
            params = schema["properties"]["params"]
            assert tuple(params["properties"]) == LOCAL == masks.LOCAL_PARAMS
            assert params["maxProperties"] == 16 and params["minProperties"] == 1
            assert params["additionalProperties"] is False
            assert all(prop == {"type": "number"} for prop in params["properties"].values())
            assert set(schema["properties"]["mask_type"]["enum"]) == TYPES
            token_schema = schema["properties"]["expected_token"]
            assert token_schema["type"] == "string"
            assert token_schema["minLength"] == 1 and token_schema["maxLength"] == 1024
            assert "1..1024 UTF-8 bytes" in token_schema["description"]
            # The mask-only limit must not change the older D3 discovery contract.
            assert tools["develop"].inputSchema["properties"]["expected_token"] == {
                "type": "string", "minLength": 1, "maxLength": 4096,
            }
        else:
            assert set(schema["properties"]) == {"action", "path", "request_id"}
        annotation = tools["mask"].annotations
        assert annotation.readOnlyHint is (level == Level.READ)
        assert annotation.destructiveHint is (level != Level.READ)
        assert annotation.idempotentHint is True and annotation.openWorldHint is False
        description = tools["mask"].description
        for term in ("already in Develop", "never switch modules automatically",
                     "create on an existing virtual copy", "all update operations",
                     "durably confirmed as owned", "current bridge/executor generation",
                     "server epoch + plugin instance", "readback failure or restart",
                     "fresh inspect cannot grant or regrant ownership", "no automatic retry",
                     "same request_id", "1..1024 UTF-8 bytes", "boundary_v2",
                     "api_missing", "host_unverified", "not_expressed",
                     "lightroom_manual_refinement", "auto_execute: false", "LocalGrain"):
            assert term in description
        assert "may select it/switch Develop" not in description
        config = (await session.call_tool("config", {"action": "get"})).structuredContent
        assert config["actions"]["mask"] == list(actions)
    for term in ("10", "Local", "原生存储单位", "面板", "未验", "native-mask-md5-v1",
                 "File write is not Catalog application", "1..1024 UTF-8 bytes",
                 "已处于 Develop，不自动切换模块", "持久确认 owned", "当前 generation",
                 "已有 virtual copy 的 create 和所有 update", "fresh inspect 不能重新授予所有权",
                 "不自动重试"):
        assert term in server.instructions
    bridge.factory.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("action", READS + WRITES)
async def test_action_branches_reject_missing_null_extra_before_bridge(
    settings, photos, bridge, action,
):
    server = configured(settings, photos)
    schema = next(t.inputSchema for t in await server.list_tools() if t.name == "mask")
    valid = arguments(action, photos)
    invalid = []
    for field in valid:
        invalid.extend([{k: v for k, v in valid.items() if k != field}, {**valid, field: None}])
    for field in set(schema["properties"]) - valid.keys():
        invalid.append({**valid, field: None})
    invalid.extend(valid | extra for extra in (
        {"level": "full"}, {"allow_roots": ["/"]}, {"paths": [str(photos.photo)]},
        {"action": "status"}, {"action": "CREATE"}, {"mask": {"type": "subject"}},
        {"geometry": {"fake": True}}, {"gui": True}, {"fallback": "xmp"},
        {"range": {}}, {"Add": True}, {"Subtract": True}, {"Intersect": True},
        {"capabilities": {}}, {"boundary_v2": {}}, {"host_verified": True},
    ))
    async with create_connected_server_and_client_session(server) as session:
        for value in invalid:
            with pytest.raises(jsonschema.ValidationError):
                jsonschema.validate(value, schema)
            assert (await session.call_tool("mask", value)).isError
    bridge.factory.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("level,allowed", [
    (Level.READ, False), (Level.READ, True), (Level.PATCH, False), (Level.FULL, False),
])
@pytest.mark.parametrize("action", WRITES)
async def test_write_gates_precede_path_access(settings, photos, bridge, monkeypatch,
                                              level, allowed, action):
    server = configured(settings, photos, level, allowed)
    check = Mock(side_effect=AssertionError("gate must precede filesystem access"))
    monkeypatch.setattr(server_module.FilePolicy, "check", check)
    with pytest.raises(REJECTIONS):
        await server.call_tool("mask", arguments(action, photos))
    check.assert_not_called()
    bridge.factory.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["inspect", "create", "update"])
async def test_one_call_canonical_path_worker_spec_and_result(settings, photos, bridge, action):
    server = configured(settings, photos)
    args = arguments(action, photos)
    if action != "inspect":
        args["name"] = "局部调整"
    payload = success(action, photos, **{k: v for k, v in args.items() if k != "action"})
    bridge.call.return_value = payload
    subdir = photos.root / "subdir"
    subdir.mkdir()
    args["path"] = str(subdir / ".." / photos.photo.name)
    async with create_connected_server_and_client_session(server) as session:
        assert_result(await session.call_tool("mask", args), payload)
        assert_result(await session.call_tool("mask", arguments("result", photos)), payload)
    expected = {k: v for k, v in args.items() if k not in {"action", "name", "mask_type",
                                                        "correction_id"}}
    expected["path"] = str(photos.photo)
    if action != "inspect":
        expected["mask"] = {"name": "局部调整", **({"type": "subject"} if action == "create"
                                              else {"correction_id": "correction-1"})}
    primitive = "mask_snapshot" if action == "inspect" else "mask_" + action
    assert bridge.call.await_args_list == [call(primitive, **expected),
                                          call("result", path=str(photos.photo), request_id=RID)]
    assert photos.photo.read_bytes() == b"synthetic photo; never opened by Lightroom"


@pytest.mark.anyio
@pytest.mark.parametrize("params", [
    {}, True, [], [{"LocalExposure2012": 1}], {"LocalExposure2012": True},
    {"LocalExposure2012": "1"}, {"LocalExposure2012": None},
    {"LocalExposure2012": float("inf")}, {"LocalExposure2012": float("nan")},
    {"LocalExposure2012": float("-inf")}, {"LocalExposure2012": 10**400},
    {"LocalExposure2012": {"delta": 1}}, {"Exposure2012": 1},
    {"LocalExposure2012": 0.5, "Exposure2012": 1}, {"LocalTemperature": 0.2, "Temp": 5500},
    {"MaskGroupBasedCorrections": []}, {"LocalUnknown": 1}, {"LocalGrain": .1},
])
@pytest.mark.parametrize("action", ["create", "update"])
async def test_invalid_local_params_global_mix_and_nonfinite_never_dispatch(
    settings, photos, bridge, action, params,
):
    with pytest.raises(REJECTIONS):
        await configured(settings, photos).call_tool(
            "mask", arguments(action, photos, params=params),
        )
    bridge.factory.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("field,value", [
    ("name", ""), ("name", "   "), ("name", "a\n"), ("name", "a\x00b"),
    ("name", "a\x7fb"), ("name", "a\x85b"), ("name", "a" * 129),
    ("name", "蒙" * 43), ("name", "\ud800"), ("name", False),
    ("mask_type", "aiSelection"), ("mask_type", "unknown"), ("mask_type", True),
    ("request_id", "id\n"), ("request_id", "id/other"), ("request_id", "a" * 81),
    ("expected_token", ""), ("expected_token", "x" * 4097), ("expected_token", True),
])
async def test_names_ids_tokens_and_types_are_strict(settings, photos, bridge, field, value):
    with pytest.raises(REJECTIONS):
        await configured(settings, photos).call_tool("mask", arguments("create", photos,
                                                                      **{field: value}))
    bridge.factory.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["create", "update"])
@pytest.mark.parametrize("token", [
    "", " ", " " * 1024, "\t\n\v\f\r", "prefix\x00suffix", "prefix\n", "prefix\r",
    "prefix\x1fsuffix", "prefix\x7fsuffix", "prefix\x85suffix", "prefix\x9fsuffix",
    True, False, None, "x" * 1025, "é" * 513, "蒙" * 342, "\U00010000" * 257,
    "\ud800", "token\udfff",
])
@pytest.mark.parametrize("via", ["mcp", "runtime"])
async def test_expected_token_rejects_invalid_bytes_before_path_or_bridge(
    settings, photos, bridge, monkeypatch, action, token, via,
):
    server = configured(settings, photos)
    check = Mock(side_effect=AssertionError("invalid token must precede path access"))
    monkeypatch.setattr(server_module.FilePolicy, "check", check)
    args = arguments(action, photos, expected_token=token)
    if via == "mcp":
        async with create_connected_server_and_client_session(server) as session:
            assert (await session.call_tool("mask", args)).isError
    else:
        # Bypass discovery/Pydantic to prove runtime enforces bytes and types too.
        handler = server._tool_manager.get_tool("mask").fn
        with pytest.raises(ValueError, match="1..1024 UTF-8 bytes"):
            await handler(**args)
    check.assert_not_called()
    bridge.factory.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["create", "update"])
@pytest.mark.parametrize("token", [
    "t", "x" * 1024, "é" * 512, "蒙" * 341 + "a", "\U00010000" * 256,
    " leading and trailing ", "\u00a0",  # Opaque: match Lua ASCII-blank rules, never strip.
])
async def test_expected_token_valid_utf8_boundaries_forward_without_normalization(
    settings, photos, bridge, action, token,
):
    payload = success(action, photos)
    bridge.call.return_value = payload
    server = configured(settings, photos)
    async with create_connected_server_and_client_session(server) as session:
        result = await session.call_tool("mask", arguments(action, photos, expected_token=token))
        assert_result(result, payload)
    bridge.call.assert_awaited_once()
    assert bridge.call.await_args.kwargs["expected_token"] == token


@pytest.mark.anyio
@pytest.mark.parametrize("token", [
    "", " ", "\t", "token\n", "token\x00", "token\x1f", "token\x7f", "token\x9f",
    None, True, False, "x" * 1025,
])
async def test_expected_token_schema_rejects_blank_controls_bool_and_character_overflow(
    settings, photos, bridge, token,
):
    schema = next(t.inputSchema for t in await configured(settings, photos).list_tools()
                  if t.name == "mask")
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(arguments("create", photos, expected_token=token), schema)
    bridge.factory.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["create", "update"])
@pytest.mark.parametrize("name", ["a" * 128, "蒙" * 42 + "ab"])
async def test_native_units_all_sixteen_forward_unchanged_and_name_byte_boundary(
    settings, photos, bridge, action, name,
):
    params = {key: (i - 8) * 0.000123 for i, key in enumerate(LOCAL)}
    params["LocalExposure2012"] = 1234.56789  # Finite native unit, not a guessed UI range.
    payload = success(action, photos, params=params, name=name)
    bridge.call.return_value = payload
    result = await configured(settings, photos).call_tool(
        "mask", arguments(action, photos, params=params, name=name),
    )
    assert_result(result, payload)
    assert bridge.call.await_args.kwargs["params"] == params
    assert bridge.call.await_args.kwargs["expected_token"] == TOKEN
    assert bridge.call.await_args.kwargs["mask"]["name"] == name


@pytest.mark.anyio
@pytest.mark.parametrize("mask_type", sorted(masks.AI_TYPES))
async def test_all_types_forward_without_inventing_host_support(
    settings, photos, bridge, mask_type,
):
    payload = failure(photos, "mask_unsupported", written=False, capabilities=capabilities(False))
    bridge.call.return_value = payload
    result = await configured(settings, photos).call_tool(
        "mask", arguments("create", photos, mask_type=mask_type),
    )
    assert_result(result, payload)
    bridge.call.assert_awaited_once()
    assert bridge.call.await_args.kwargs["mask"] == {"type": mask_type}


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["inspect", "result", "create", "update", "xmp"])
@pytest.mark.parametrize("case", ["outside", "relative", "missing", "directory", "xmp",
                                  "symlink", "hardlink", "ancestor-escape"])
async def test_paths_are_bound_before_dispatch(settings, photos, bridge, action, case):
    target = photos.root / "unsafe.NEF"
    if case == "symlink":
        target.symlink_to(photos.photo)
    elif case == "hardlink":
        target.hardlink_to(photos.photo)
    elif case == "directory":
        target.mkdir()
    elif case == "ancestor-escape":
        directory = photos.root / "escape"
        directory.symlink_to(photos.outside.parent, target_is_directory=True)
        target = directory / photos.outside.name
    elif case == "xmp":
        target = photos.root / "photo.xmp"
        target.write_text("not a photo")
    elif case == "outside":
        target = photos.outside
    elif case == "relative":
        target = Path("relative.NEF")
    with pytest.raises(REJECTIONS):
        await configured(settings, photos).call_tool("mask", arguments(action, photos,
                                                                      path=str(target)))
    bridge.factory.assert_not_called()


@pytest.mark.anyio
async def test_read_without_roots_and_plain_guide_no_file_or_bridge(settings, photos, bridge,
                                                                  monkeypatch):
    server = configured(settings, photos, Level.READ, allowed=False)
    payload = success("inspect", photos, path=str(photos.outside))
    bridge.call.return_value = payload
    assert_result(await server.call_tool("mask", arguments("inspect", photos,
                                                          path=str(photos.outside))), payload)
    check = Mock(side_effect=AssertionError("guide must not inspect files"))
    monkeypatch.setattr(server_module.FilePolicy, "check", check)
    bridge.factory.reset_mock()
    result = await server.call_tool("mask", {"action": "guide"})
    assert not result.isError
    assert result.structuredContent["steps"]
    assert result.structuredContent["catalog_applied"] is False
    assert result.structuredContent["file_written"] is False
    assert result.structuredContent["panel_verified"] is False
    assert "手动" in result.model_dump_json()
    check.assert_not_called()
    bridge.factory.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("suffix", [".NEF", ".nef", ".CR3", ".cr3"])
@pytest.mark.parametrize("level", [Level.PATCH, Level.FULL])
async def test_xmp_explicit_raw_master_reports_unavailable_without_writes(
    settings, photos, bridge, suffix, level,
):
    target = photos.root / ("source" + suffix)
    target.write_bytes(b"RAW fixture")
    sidecar = target.with_suffix(".xmp")
    sidecar.write_text("preserved sidecar")
    server = configured(settings, photos, level)
    async with create_connected_server_and_client_session(server) as session:
        result = await session.call_tool("mask", arguments("xmp", photos, path=str(target)))
    public = result.structuredContent
    assert result.isError and public["code"] == "xmp_mask_generation_unavailable"
    assert public["catalog_applied"] is public["file_written"] is False
    assert public["may_have_written"] is False
    assert "File write is not Catalog application" in public["message"]
    assert "目前不能合成蒙版" in public["reason"] and "几何" in public["reason"]
    assert target.read_bytes() == b"RAW fixture"
    assert sidecar.read_text() == "preserved sidecar"
    assert not list(photos.root.rglob("*.bak"))
    bridge.factory.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("field,value", [
    ("confirm_xmp_mode", False), ("source_is_master", False),
    ("confirm_xmp_mode", "true"), ("source_is_master", 1),
    ("confirm_xmp_mode", None), ("source_is_master", None),
])
async def test_xmp_requires_literal_true_before_path_access(settings, photos, bridge, monkeypatch,
                                                           field, value):
    check = Mock(side_effect=AssertionError("no path check without explicit confirmation"))
    monkeypatch.setattr(server_module.FilePolicy, "check", check)
    with pytest.raises(REJECTIONS):
        await configured(settings, photos).call_tool("mask", arguments("xmp", photos,
                                                                      **{field: value}))
    check.assert_not_called()
    bridge.factory.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("suffix", [".jpg", ".JPEG", ".dng", ".tif", ".TIFF", ".xmp"])
async def test_xmp_rejects_non_raw_even_with_master_confirmation(settings, photos, bridge, suffix):
    path = photos.root / ("not-raw" + suffix)
    path.write_bytes(b"unchanged")
    with pytest.raises(REJECTIONS):
        await configured(settings, photos).call_tool("mask", arguments("xmp", photos,
                                                                      path=str(path)))
    assert path.read_bytes() == b"unchanged"
    bridge.factory.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("origin", ["inspect", "create", "update"])
@pytest.mark.parametrize("missing", ["path", "request_id", "snapshot", "snapshot.settings",
                                      "snapshot.params", "snapshot.expected_token",
                                      "snapshot.catalog_id", "snapshot.photo_id",
                                      "snapshot.instance_id", "snapshot.copy_name",
                                      "snapshot.is_virtual_copy"])
async def test_success_requires_complete_d3_envelope_and_snapshot(
    settings, photos, bridge, origin, missing,
):
    payload = success(origin, photos)
    owner = payload
    parts = missing.split(".")
    for part in parts[:-1]:
        owner = owner[part]
    del owner[parts[-1]]
    bridge.call.return_value = payload
    server = configured(settings, photos)
    for action in (origin, "result"):
        result = await server.call_tool("mask", arguments(action, photos))
        assert result.isError and result.structuredContent["code"] == "bridge_invalid_response"
        assert "snapshot" not in result.structuredContent
        assert result.structuredContent["may_have_written"] is (action != "inspect")


@pytest.mark.anyio
@pytest.mark.parametrize("location", ["path", "request_id", "snapshot.path", "source.path",
                                       "evidence.master.path", "evidence.master.catalog_id",
                                       "evidence.write_targets"])
async def test_explicit_wrong_identity_discards_private_evidence(
    settings, photos, bridge, location,
):
    payload = success("create", photos)
    if location == "evidence.write_targets":
        payload["evidence"]["write_targets"][0]["photo_id"] = "private-other-photo"
    else:
        owner = payload
        parts = location.split(".")
        for part in parts[:-1]:
            owner = owner[part]
        owner[parts[-1]] = str(photos.outside) if parts[-1] == "path" else "private-other-id"
    bridge.call.return_value = payload
    result = await configured(settings, photos).call_tool("mask", arguments("create", photos))
    assert result.isError and result.structuredContent["code"] == "bridge_target_mismatch"
    assert result.structuredContent["may_have_written"] is True
    assert not {"snapshot", "backup_path", "evidence"} & result.structuredContent.keys()
    public = result.model_dump_json()
    assert str(photos.outside) not in public
    assert "private-other" not in public


@pytest.mark.anyio
@pytest.mark.parametrize("case", [
    "changed-false", "changed-number", "nonvirtual", "sdk-number", "history-true", "preview-true",
    "source-catalog", "relative-backup", "missing-mask", "missing-evidence", "extra-success",
    "params-bool", "params-mismatch", "settings-infinite", "snapshot-extra",
    "mask-id", "mask-type", "mask-creation", "mask-adjustment", "mask-panel", "mask-coverage",
    "mask-geometry", "wrong-local", "missing-local", "duplicate-correction", "wrong-correction",
    "global-write", "global-readback", "master-changed", "setter-order", "setter-duplicate",
])
async def test_transport_ok_is_not_mask_success(settings, photos, bridge, case):
    payload = success("create", photos)
    snap = payload["snapshot"]
    current = snap["settings"][GROUPS][0]
    simple = {
        "changed-false": (payload, "changed", False),
        "changed-number": (payload, "changed", 1),
        "nonvirtual": (snap, "is_virtual_copy", False),
        "sdk-number": (payload, "sdk_verified", 1),
        "history-true": (payload, "history_verified", True),
        "preview-true": (payload, "preview_verified", True),
        "source-catalog": (payload["source"], "catalog_id", "wrong-catalog"),
        "relative-backup": (payload, "backup_path", "relative.json"),
        "params-bool": (snap["params"], "Exposure2012", True),
        "params-mismatch": (snap["params"], "Exposure2012", 99),
        "settings-infinite": (snap["settings"], "curve", [float("inf")]),
        "snapshot-extra": (snap, "unsupported", True),
        "mask-id": (payload["mask"], "correction_id", "wrong-id"),
        "mask-type": (payload["mask"], "type", "sky"),
        "mask-creation": (payload["mask"], "creation", "not_requested"),
        "mask-adjustment": (payload["mask"], "adjustment", "requested"),
        "mask-panel": (payload["mask"], "panel_verified", True),
        "mask-coverage": (payload["mask"], "coverage_verified", True),
        "mask-geometry": (payload["mask"], "geometry_ready", 1),
        "wrong-local": (current, "LocalExposure2012", 0.75),
        "wrong-correction": (current, "CorrectionSyncID", "other-correction"),
        "extra-success": (payload, "unverified", "private-sdk-exception"),
    }
    if case in simple:
        owner, key, value = simple[case]
        owner[key] = value
    elif case in ("missing-mask", "missing-evidence"):
        payload.pop(case.removeprefix("missing-"))
    elif case == "missing-local":
        del current["LocalExposure2012"]
        snap["settings"]["LocalExposure2012"] = 0.25  # Not a correction-local value.
    elif case == "duplicate-correction":
        snap["settings"][GROUPS].append(copy.deepcopy(current))
    elif case == "global-write":
        payload["evidence"]["write_targets"][-1].update(operation="setValue", key="Exposure2012")
    elif case == "global-readback":
        snap["settings"]["Exposure2012"] = snap["params"]["Exposure2012"] = 0.75
    elif case == "master-changed":
        payload["evidence"]["master"]["after"]["Exposure2012"] = 0.75
    elif case == "setter-order":
        payload["evidence"]["write_targets"].reverse()
    elif case == "setter-duplicate":
        payload["evidence"]["write_targets"] *= 2
    bridge.call.return_value = payload
    result = await configured(settings, photos).call_tool("mask", arguments("create", photos))
    assert result.isError and result.structuredContent["may_have_written"] is True
    assert "snapshot" not in result.structuredContent
    assert "private-sdk-exception" not in result.model_dump_json()
    bridge.call.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("component,value", [
    ("What", "Mask/Gradient"), ("What", "Mask/Brush"), ("MaskID", ""),
    ("MaskDigest", None), ("WholeImageArea", []), ("WholeImageArea", ""),
    ("MaskActive", False), ("ErrorReason", 1), ("ErrorReason", False),
])
async def test_wrong_geometry_cannot_be_overridden_by_verified_flag(
    settings, photos, bridge, component, value,
):
    payload = success("create", photos)
    payload["snapshot"]["settings"][GROUPS][0]["CorrectionMasks"][0][component] = value
    bridge.call.return_value = payload
    server = configured(settings, photos)
    for action in ("create", "result"):
        assert (await server.call_tool("mask", arguments(action, photos))).isError


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["radial", "linear", "brush", "color", "luminance", "depth"])
async def test_ai_geometry_does_not_establish_interactive_type_support(
    settings, photos, bridge, kind,
):
    bridge.call.return_value = success("create", photos, mask_type=kind)
    with pytest.raises(REJECTIONS):
        await configured(settings, photos).call_tool(
            "mask", arguments("create", photos, mask_type=kind),
        )
    bridge.call.assert_not_called()


@pytest.mark.anyio
async def test_update_matches_requested_correction_not_another_valid_group(
    settings, photos, bridge,
):
    payload = success("update", photos, correction_id="another-valid-correction")
    payload["snapshot"]["settings"][GROUPS].append(group(LocalExposure2012=0.25))
    bridge.call.return_value = payload
    result = await configured(settings, photos).call_tool("mask", arguments("update", photos))
    assert result.isError
    bridge.call.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["develop-snapshot", "develop-apply", "workbench"])
async def test_mask_result_never_returns_non_mask_job_success(settings, photos, bridge, case):
    payload = success("inspect" if case == "develop-snapshot" else "create", photos)
    for key in ("mask", "masks", "capabilities", "evidence"):
        payload.pop(key, None)
    if case == "workbench":
        payload["workbench"] = {"operation": "edit", "session_id": "private-workbench"}
    bridge.call.return_value = payload
    result = await configured(settings, photos, Level.READ).call_tool(
        "mask", arguments("result", photos),
    )
    assert result.isError and result.structuredContent["may_have_written"] is True
    assert "snapshot" not in result.structuredContent
    assert "private-workbench" not in result.model_dump_json()
    bridge.call.assert_awaited_once_with("result", path=str(photos.photo), request_id=RID)


@pytest.mark.anyio
@pytest.mark.parametrize("api", [False, True])
@pytest.mark.parametrize("version", ["1.0", "15.0", "999.0"])
async def test_inspect_preserves_unprobed_host_independent_of_version(
    settings, photos, bridge, api, version,
):
    payload = success("inspect", photos)
    payload["capabilities"] = capabilities(api, version)
    bridge.call.return_value = payload
    assert_result(await configured(settings, photos, Level.READ).call_tool(
        "mask", arguments("inspect", photos),
    ), payload)
    bridge.call.assert_awaited_once_with("mask_snapshot", path=str(photos.photo))


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["valid", "legacy", "invalid-source", "limited-source",
                                   "forged", "extra", "partial", "bool-number"])
async def test_component_summary_extension_has_end_to_end_mcp_validation(
    settings, photos, bridge, mode,
):
    payload = success("inspect", photos)
    group = payload["snapshot"]["settings"][GROUPS][0]
    if mode == "invalid-source":
        group["CorrectionMasks"][0]["WholeImageArea"] = {"private": "not projected"}
    elif mode == "limited-source":
        group["CorrectionMasks"] *= 33
    group["CorrectionMasks"][0]["MaskSubType"] = "subject"
    payload["masks"] = masks.summary(payload["snapshot"]["settings"])
    row = payload["masks"][0]
    if mode == "legacy":
        del row["components"], row["components_status"]
    elif mode == "forged":
        row["components"][0]["mask_id"] = "private-forged-id"
    elif mode == "extra":
        row["components"][0]["Segmentation"] = "private-forged-data"
    elif mode == "partial":
        del row["components_status"]
    elif mode == "bool-number":
        row["components"][0]["active"] = 1
    bridge.call.return_value = payload
    server = configured(settings, photos, Level.READ)
    for action in ("inspect", "result"):
        result = await server.call_tool("mask", arguments(action, photos))
        if mode in {"forged", "extra", "partial", "bool-number"}:
            assert result.isError and result.structuredContent["code"] == "bridge_invalid_response"
            assert "snapshot" not in result.structuredContent
            assert "private-forged" not in result.model_dump_json()
        else:
            assert_result(result, payload)
    assert bridge.call.await_count == 2


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["supported", "host", "api-number", "type-missing",
                                  "wrong-summary", "wrong-geometry", "summary-bool"])
async def test_inspect_rejects_forged_capabilities_and_summary(settings, photos, bridge, case):
    payload = success("inspect", photos)
    if case == "supported":
        payload["capabilities"]["types"]["subject"]["status"] = "supported"
    elif case == "host":
        payload["capabilities"]["host_verified"] = True
    elif case == "api-number":
        payload["capabilities"]["api_present"] = 1
    elif case == "type-missing":
        del payload["capabilities"]["types"]["sky"]
    elif case == "wrong-summary":
        payload["masks"][0]["correction_id"] = "another-id"
    elif case == "wrong-geometry":
        payload["snapshot"]["settings"][GROUPS][0]["CorrectionMasks"] = []
    elif case == "summary-bool":
        payload["masks"][0]["geometry_ready"] = 1
    bridge.call.return_value = payload
    result = await configured(settings, photos, Level.READ).call_tool(
        "mask", arguments("inspect", photos),
    )
    assert result.isError and "snapshot" not in result.structuredContent


@pytest.mark.anyio
@pytest.mark.parametrize("code", ["mask_unsupported", "mask_ambiguous", "mask_not_found",
                                  "mask_geometry_pending", "mask_readback_mismatch", "sdk_error",
                                  "stale_token", "pending", "queue_capacity", "unknown_outcome",
                                  "bridge_unavailable", "bridge_timeout", "not_found",
                                  "ownership_lost", "module_not_ready"])
@pytest.mark.parametrize("action", ["create", "update"])
async def test_errors_no_automatic_fallback_or_id_replay(settings, photos, bridge, code, action):
    payload = failure(photos, code)
    bridge.call.return_value = payload
    server = configured(settings, photos)
    assert_result(await server.call_tool("mask", arguments(action, photos)), payload)
    bridge.call.assert_awaited_once()
    assert bridge.call.await_args.args == ("mask_" + action,)
    assert bridge.call.await_args.kwargs["request_id"] == RID
    assert_result(await server.call_tool("mask", arguments("result", photos)), payload)
    assert bridge.call.await_count == 2
    assert bridge.call.await_args_list[-1] == call("result", path=str(photos.photo), request_id=RID)


@pytest.mark.anyio
async def test_failed_stage_capabilities_and_bound_backup_retained_without_sdk_exception(
    settings, photos, bridge,
):
    stage = {"phase": "create_requested", "type": "subject", "creation": "requested",
             "adjustment": "not_requested", "geometry_ready": False, "panel_verified": False,
             "coverage_verified": False, "correction_id": "correction-1"}
    expected = failure(photos, mask=stage, capabilities=capabilities(),
                       backup_path="/bridge/backups/mask.json")
    bridge.call.return_value = {**expected, "message": "private-sdk-exception",
                               "sdk_exception": "private-sdk-stack",
                               "readback_mismatches": {"secret": "private-sdk-stack"}}
    result = await configured(settings, photos).call_tool("mask", arguments("create", photos))
    assert_result(result, expected)
    assert "private-sdk" not in result.model_dump_json()


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["unbound", "wrong-id", "wrong-path", "undurable",
                                  "invalid-stage", "invalid-capabilities", "raw-exception"])
async def test_untrusted_errors_do_not_disclose_stage_or_backup(settings, photos, bridge, case):
    payload = failure(photos, backup_path="/private/backup.json",
                      mask={"phase": "private-sdk-exception"})
    if case == "unbound":
        del payload["path"]
    elif case == "wrong-id":
        payload["request_id"] = "private-other-id"
    elif case == "wrong-path":
        payload["path"] = str(photos.outside)
    elif case == "undurable":
        payload.update(durable=False, observed_result=success("create", photos))
    elif case == "invalid-capabilities":
        payload.pop("mask")
        payload["capabilities"] = capabilities()
        payload["capabilities"]["host_verified"] = True
    elif case == "raw-exception":
        bridge.call.side_effect = RuntimeError("private-sdk-exception")
    bridge.call.return_value = payload
    result = await configured(settings, photos, Level.READ).call_tool(
        "mask", arguments("result", photos),
    )
    assert result.isError and result.structuredContent["may_have_written"] is True
    assert not {"mask", "capabilities", "observed_result", "snapshot"} & (
        result.structuredContent.keys())
    assert "private-sdk" not in result.model_dump_json()
    if case != "undurable":
        assert "backup_path" not in result.structuredContent
    bridge.call.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("payload", [None, [], {"ok": True, "code": "ok"},
                                      {"ok": 1, "code": "ok"}, {"ok": False, "code": "ok"},
                                      {"ok": False, "code": "SDK failure private text"},
                                      {"ok": False, "code": "sdk_error", "may_have_written": 1}])
async def test_malformed_results_become_fixed_safe_errors(settings, photos, bridge, payload):
    bridge.call.return_value = payload
    result = await configured(settings, photos).call_tool("mask", arguments("create", photos))
    assert result.isError and result.structuredContent == {
        "ok": False, "code": "bridge_invalid_response", "path": str(photos.photo),
        "request_id": RID, "may_have_written": True,
        "host_verified": False, "boundary_v2": masks.capability_boundary(),
    }


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["inspect", "create", "update", "result"])
@pytest.mark.parametrize("mode", ["legacy", "v2", "missing-api", "transport", "unbound",
                                  "host-true", "bool-number", "supported", "handoff-true",
                                  "extra", "partial", "top-level"])
async def test_mask_error_boundary_is_complete_conservative_and_not_client_controlled(
    settings, photos, bridge, action, mode,
):
    caps = capabilities(api=mode != "missing-api")
    if mode != "legacy":
        caps["boundary_v2"] = masks.capability_boundary(caps["api_present"])
    payload = failure(photos, "sdk_error", written=action != "inspect", capabilities=caps)
    if mode == "transport":
        bridge.call.side_effect = RuntimeError("private-sdk-stack")
    elif mode == "unbound":
        del payload["path"]
    elif mode == "host-true":
        caps["boundary_v2"]["host_verified"] = True
    elif mode == "bool-number":
        caps["boundary_v2"]["types"]["subject"]["host_verified"] = 0
    elif mode == "supported":
        caps["boundary_v2"]["range"]["support_state"] = "supported"
    elif mode == "handoff-true":
        caps["boundary_v2"]["boolean_operations"]["Intersect"]["fallback_handoff"][
            "auto_execute"] = True
    elif mode == "extra":
        caps["boundary_v2"]["local_params"]["LocalGrain"]["client_extension"] = "private-sdk"
    elif mode == "partial":
        del caps["boundary_v2"]["geometry"]
    elif mode == "top-level":
        payload["boundary_v2"] = masks.capability_boundary()
    bridge.call.return_value = payload
    original = copy.deepcopy(payload)
    result = await configured(settings, photos).call_tool("mask", arguments(action, photos))
    public = result.structuredContent
    assert result.isError and public["host_verified"] is False
    assert public == json.loads(result.content[0].text)
    if mode in {"legacy", "v2", "missing-api"}:
        assert public == public_expected(payload)
    else:
        assert public["boundary_v2"] == masks.capability_boundary()
        assert not {"capabilities", "snapshot", "mask"} & public.keys()
        if mode not in {"transport", "unbound"}:
            assert public["code"] == "bridge_invalid_response"
    assert payload == original and "private-sdk" not in result.model_dump_json()
    bridge.call.assert_awaited_once()


@pytest.mark.anyio
async def test_guide_and_disabled_xmp_have_static_boundary_without_api_claim(
    settings, photos, bridge,
):
    server = configured(settings, photos)
    for action in ("guide", "xmp"):
        result = await server.call_tool("mask", arguments(action, photos))
        public = result.structuredContent
        assert public["host_verified"] is False
        assert public["boundary_v2"] == masks.capability_boundary()
        assert "capabilities" not in public and "api_present" not in public
    bridge.factory.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("origin", ["inspect", "create", "update"])
async def test_success_boundary_does_not_promote_host_or_mutate_worker(
    settings, photos, bridge, origin,
):
    payload = success(origin, photos)
    if origin == "inspect":
        payload["capabilities"]["boundary_v2"] = masks.capability_boundary(True)
    before = copy.deepcopy(payload)
    bridge.call.return_value = payload
    server = configured(settings, photos)
    for action in (origin, "result"):
        result = await server.call_tool("mask", arguments(action, photos))
        assert_result(result, payload)
        assert payload == before
        assert result.structuredContent["host_verified"] is False


@pytest.mark.anyio
async def test_opaque_sdk_keys_never_get_path_or_job_semantics(settings, photos, bridge):
    payload = success("update", photos)
    opaque = {"path": "relative/private/sdk/key", "request_id": {"curve": [1, None]},
              "photo_id": False, "instance_id": 17}
    payload["snapshot"]["settings"][GROUPS][0]["opaque"] = opaque
    for field in ("before", "after"):
        payload["evidence"]["master"][field]["opaque"] = copy.deepcopy(opaque)
    bridge.call.return_value = payload
    server = configured(settings, photos)
    for action in ("update", "result"):
        assert_result(await server.call_tool("mask", arguments(action, photos)), payload)


@pytest.mark.anyio
async def test_same_requested_id_only_explicit_repetition_and_private_audit(
    settings, photos, bridge,
):
    server = configured(settings, photos)
    bridge.call.return_value = success("create", photos)
    for _ in range(2):
        await server.call_tool("mask", arguments("create", photos))
    assert bridge.call.await_count == 2
    assert bridge.call.await_args_list[0] == bridge.call.await_args_list[1]
    rows = [json.loads(line) for path in settings.log_dir.glob("*.jsonl")
            for line in path.read_text().splitlines()]
    assert [row["status"] for row in rows] == ["started", "ok", "started", "ok"]
    assert rows[0]["request_id"] != rows[2]["request_id"]
    assert all(row["arguments"]["operation_id"] == RID for row in rows)
    assert TOKEN not in json.dumps(rows)


@pytest.mark.anyio
async def test_audit_start_blocks_bridge_and_completion_retains_only_validated_outcome(
    settings, photos, bridge, monkeypatch,
):
    server = configured(settings, photos)
    append = server.audit.append
    monkeypatch.setattr(server.audit, "append", Mock(side_effect=OSError("audit unavailable")))
    with pytest.raises(OSError):
        await server.call_tool("mask", arguments("create", photos))
    bridge.factory.assert_not_called()

    def completion_fails(row):
        if row["status"] != "started":
            raise OSError("completion unavailable")
        append(row)

    monkeypatch.setattr(server.audit, "append", completion_fails)
    payload = success("create", photos)
    bridge.call.return_value = payload
    result = await server.call_tool("mask", arguments("create", photos))
    assert result.isError and result.structuredContent["audit_status"] == "completion_failed"
    assert result.structuredContent["result"] == public_expected(payload)
    payload["mask"]["panel_verified"] = True
    result = await server.call_tool("mask", arguments("create", photos))
    assert result.isError and result.structuredContent["result"]["ok"] is False
    assert "snapshot" not in result.structuredContent["result"]


@pytest.mark.anyio
@pytest.mark.parametrize("origin", ["create", "update"])
async def test_verified_native_values_need_not_issue_redundant_local_setter(
    settings, photos, bridge, origin,
):
    payload = success(origin, photos)
    payload["evidence"]["write_targets"] = payload["evidence"]["write_targets"][:-1]
    bridge.call.return_value = payload
    server = configured(settings, photos)
    for action in (origin, "result"):
        assert_result(await server.call_tool("mask", arguments(action, photos)), payload)


@pytest.mark.anyio
async def test_lua_number_equality_does_not_promote_booleans(settings, photos, bridge):
    payload = success("create", photos)
    payload["evidence"]["master"]["after"]["Tint"] = 0.0
    payload["snapshot"]["settings"]["Tint"] = 0.0
    bridge.call.return_value = payload
    server = configured(settings, photos)
    assert_result(await server.call_tool("mask", arguments("create", photos)), payload)
    payload["evidence"]["master"]["after"]["Tint"] = False
    assert (await server.call_tool("mask", arguments("create", photos))).isError


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["controls", "blank", "oversized", "null"])
async def test_update_correction_id_is_not_coerced(settings, photos, bridge, case):
    value = {"controls": "id\x85", "blank": " ", "oversized": "蒙" * 1366, "null": None}[case]
    with pytest.raises(REJECTIONS):
        await configured(settings, photos).call_tool(
            "mask", arguments("update", photos, correction_id=value),
        )
    bridge.factory.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["name", "source", "new-mask", "wrong-local"])
async def test_update_readback_and_write_targets_bound_to_requested_job(
    settings, photos, bridge, case,
):
    payload = success("update", photos, name="requested name")
    if case == "name":
        payload["snapshot"]["settings"][GROUPS][0]["CorrectionName"] = "different name"
    elif case == "source":
        payload["source"]["photo_id"] = "master-1"
    elif case == "new-mask":
        payload["evidence"]["write_targets"].insert(0, {
            "photo_id": "copy-1", "is_virtual_copy": True,
            "operation": "createNewMask", "key": "subject",
        })
    elif case == "wrong-local":
        payload["snapshot"]["settings"][GROUPS][0]["LocalExposure2012"] = -0.25
    bridge.call.return_value = payload
    assert (await configured(settings, photos).call_tool(
        "mask", arguments("update", photos, name="requested name"),
    )).isError


@pytest.mark.anyio
async def test_official_memory_through_real_asgi_bridge_create_update_and_offline_result(
    tmp_path, monkeypatch, offline_only,
):
    def asgi_only(**kwargs):
        assert isinstance(kwargs.get("transport"), httpx.ASGITransport)
        return offline_only(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", asgi_only)
    replies = []
    async with running(tmp_path, wait=1) as env:
        sample = SimpleNamespace(photo=Path(env.path))
        requests = []

        async def record(request):
            requests.append(json.loads(request.content))

        def client(**kwargs):
            return asgi_only(**kwargs, transport=httpx.ASGITransport(app=env.app),
                             event_hooks={"request": [record]})

        monkeypatch.setattr(httpx, "AsyncClient", client)
        server = server_module.create_server(replace(
            env.settings, bridge_port=PORT, log_dir=tmp_path / "mcp-logs",
        ))
        await poll(env)
        baseline = success("inspect", sample)["snapshot"]
        baseline["instance_id"] = INSTANCE
        baseline["settings"][GROUPS] = []
        master_settings = copy.deepcopy(baseline["settings"])
        async with create_connected_server_and_client_session(server) as session:
            for action in ("inspect", "create", "update"):
                args = arguments(action, sample)
                if action != "inspect":
                    args["expected_token"] = baseline["expected_token"]
                if action == "update":
                    args.update(request_id="update-1", params={"LocalExposure2012": 0.5})
                task = asyncio.create_task(session.call_tool("mask", args))
                try:
                    for _ in range(200):
                        await asyncio.sleep(0.002)
                        job = (await poll(env)).json()["job"]
                        if job:
                            break
                        if task.done():
                            pytest.fail(f"Rejected before claim: {task.result()}")
                    else:
                        pytest.fail("No synthetic worker job offered")
                    assert job["action"] == ("mask_snapshot" if action == "inspect" else
                                             "mask_" + action)
                    if action == "inspect":
                        worker = {"ok": True, "code": "ok", "snapshot": baseline,
                                  "capabilities": capabilities(), "masks": []}
                    else:
                        prepared = (await prepare(env, job, baseline)).json()
                        assert prepared["ok"] is True
                        public = success(action, sample, params=args["params"])
                        worker = {k: v for k, v in public.items()
                                  if k not in {"path", "request_id"}}
                        worker["backup_path"] = prepared["backup_path"]
                        worker["snapshot"]["instance_id"] = INSTANCE
                        worker["snapshot"]["expected_token"] = "after-" + args["request_id"]
                        worker["evidence"]["master"]["before"] = copy.deepcopy(master_settings)
                        worker["evidence"]["master"]["after"] = copy.deepcopy(master_settings)
                        assert Path(prepared["backup_path"]).is_file()
                    ack = await finish(env, job, worker)
                    assert ack.json() == {"ok": True}
                    result = await task
                    public = {**worker, "path": env.path, "request_id": job["request_id"]}
                    assert_result(result, public)
                    replies.append(public)
                    baseline = result.structuredContent["snapshot"]
                finally:
                    if not task.done():
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
            assert [body["action"] for body in requests] == [
                "mask_snapshot", "mask_create", "mask_update",
            ]
            jobs_before = json.dumps(env.service.jobs, sort_keys=True)
            for public in replies:
                query = {"action": "result", "path": env.path, "request_id": public["request_id"]}
                assert_result(await session.call_tool("mask", query), public)
            assert json.dumps(env.service.jobs, sort_keys=True) == jobs_before
            assert env.service.active is None
            assert Path(env.path).read_bytes() == b""

    # No connected worker after restart: READ-level result retrieves durable jobs only.
    monkeypatch.setattr(httpx, "AsyncClient", asgi_only)
    async with running(tmp_path, level=Level.READ) as env:
        def restarted_client(**kwargs):
            return asgi_only(**kwargs, transport=httpx.ASGITransport(app=env.app))

        monkeypatch.setattr(httpx, "AsyncClient", restarted_client)
        server = server_module.create_server(replace(
            env.settings, bridge_port=PORT, log_dir=tmp_path / "mcp-restarted-logs",
        ))
        assert env.service.instance is None
        async with create_connected_server_and_client_session(server) as session:
            for public in replies:
                query = {"action": "result", "path": env.path, "request_id": public["request_id"]}
                assert_result(await session.call_tool("mask", query), public)
        assert env.service.active is None
