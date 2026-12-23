"""D5 MCP contract: mock boundaries, official memory transport and actual ASGI journals.

All photos and worker observations are synthetic. The shared offline fixture forbids
sockets, subprocesses, local catalog/XMP writes and GUI; only ASGI is admitted below.
"""

import asyncio
import copy
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import httpx
import jsonschema
import pytest
from mcp.server.fastmcp.exceptions import ToolError
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import CallToolResult
from test_bridge import PORT, finish, poll, prepare, running, snapshot
from test_bridge_server import audit_records, configured_server, job_response
from test_bridge_server import offline_only as offline_only
from test_bridge_server import photos as photos
from test_params import A_RANGES, B_BAD_TARGETS, B_LINEAR, B_NAMES, B_NONEDITABLE_CURVES, B_TARGET
from test_workflow_bridge import observe
from test_workflow_bridge import outcome as worker_outcome

from palantir_mcp import server as server_module
from palantir_mcp.audit import request_id, safe_arguments
from palantir_mcp.params import PARAMETERS, current_params, profile_observations
from palantir_mcp.settings import Level

READS = ("get", "diff", "result", "archives")
SDK_WRITES = ("start", "inspect", "edit", "version", "candidate", "replay")
WRITES = (*SDK_WRITES, "archive_plan")
ACTIONS = (*WRITES, *READS)
DISCOVERY_ACTIONS = (*SDK_WRITES, "resolve_inspect", "resolve", "archive_plan", *READS)
REJECTIONS = (jsonschema.ValidationError, ToolError, ValueError)
REQUIRED = {
    "start": {"path", "session_id", "mode", "request_id", "expected_token"},
    "inspect": {"path", "session_id", "candidate_id"},
    "edit": {"path", "session_id", "candidate_id", "request_id", "expected_token", "params"},
    "version": {"path", "session_id", "candidate_id", "request_id", "expected_token"},
    "candidate": {
        "path",
        "session_id",
        "candidate_id",
        "request_id",
        "expected_token",
        "source_candidate_id",
        "source_version",
    },
    "replay": {
        "path",
        "session_id",
        "candidate_id",
        "request_id",
        "expected_token",
        "source_candidate_id",
        "source_version",
    },
    "get": {"path", "session_id"},
    "diff": {
        "path",
        "session_id",
        "left_candidate_id",
        "left_version",
        "right_candidate_id",
        "right_version",
    },
    "result": {"path", "request_id"},
    "archive_plan": {"path", "session_id", "request_id", "apply_request_id"},
    "archives": {"path", "session_id", "limit", "offset"},
}
OPTIONAL = {"inspect": {"version"}, "edit": {"confirmed"},
            "archives": {"apply_request_id", "name", "target"}}
TOKEN = "private-workbench-token"


def opaque_sdk():
    """SDK-owned names have no relationship to the bridge's protocol identity fields."""
    return {
        "MaskPayload": {
            "photo_id": "mask-reference-17",
            "catalog_id": "mask-catalog-reference",
            "request_id": "render-request-reference",
            "session_id": None,
            "candidate_id": ["mask-candidate", None],
        },
        "Nested": {
            "path": "relative/model/key",
            "layers": [
                None,
                True,
                17,
                1.5,
                {
                    "photo_id": None,
                    "catalog_id": True,
                    "request_id": 17,
                    "path": ["relative/array/key", None],
                    "session_id": {"candidate_id": "not-a-workbench-candidate"},
                },
            ],
        },
        "path": "relative/top-level/key",
        "request_id": [None, {"path": "relative/request/key"}],
    }


def arguments(action, photos, **overrides):
    defaults = {
        "path": str(photos.photo),
        "session_id": "s",
        "candidate_id": "main",
        "mode": "working",
        "request_id": "operation-1",
        "expected_token": TOKEN,
        "apply_request_id": "parent-apply",
        "limit": 10,
        "offset": 0,
        "params": {"Exposure2012": 0.75},
        "source_candidate_id": "main",
        "source_version": 0,
        "left_candidate_id": "main",
        "left_version": 0,
        "right_candidate_id": "main",
        "right_version": 1,
    }
    if action in {"candidate", "replay"}:
        defaults["candidate_id"] = "branch"
    return {"action": action, **{k: defaults[k] for k in REQUIRED[action]}, **overrides}


def metadata(operation="start", *, kind="working", cid="main", version=None):
    if version is None:
        version = 1 if operation in {"edit", "version"} else 0
    return {
        "session_id": "s",
        "candidate_id": cid,
        "version": version,
        "kind": kind,
        "immutable": kind == "episode" or operation == "version",
        "operation": operation,
    }


def entry(path, operation="start", *, kind="episode", cid="main", version=None):
    meta = metadata(operation, kind=kind, cid=cid, version=version)
    identity = f"{cid}-{meta['version']}"
    return {
        **meta,
        "request_id": "job-" + identity,
        "target": {"catalog_id": "catalog-1", "photo_id": "copy-" + identity, "path": path},
    }


def archive_record(photos, *, planned=True):
    """Independent local archive contract: no snapshot/SDK proof/ownership by name."""
    return {
        "session_id": "s", "candidate_id": "main", "version": 1, "kind": "working",
        "immutable": False, "operation": "edit", "apply_request_id": "parent-apply",
        "archive_request_id": "operation-1" if planned else None,
        "parent_job_checksum": "a" * 64,
        "target": {"catalog_id": "catalog-1", "photo_id": "copy-1",
                   "path": str(photos.photo.resolve())},
        "name": "PLNT|s|main:v000001|Exposure2012=0.75", "summary": "Exposure2012=0.75",
        "recorded_at": "2026-11-20T00:00:00+00:00" if planned else None,
        "dispatch_state": "not_dispatched", "blockers": ["blocked_on_probe"],
        "catalog_write_performed": False, "content_verified": False,
        "creation_authorized": False, "ownership_granted": False,
    }


def success(action, photos, *, kind="working", job_action="start", **overrides):
    """Independent complete public protocol fixtures, not partial ok=true responses."""
    path = str(photos.photo.resolve())
    if action == "archive_plan" or action == "result" and job_action == "archive_plan":
        result = {"ok": True, "code": "ok", "path": path, "request_id": "operation-1",
                  "archive": archive_record(photos)}
    elif action == "archives":
        result = {"ok": True, "code": "ok", "path": path, "session_id": "s",
                  "archives": [archive_record(photos, planned=False)], "total": 1,
                  "limit": 10, "offset": 0, "catalog_observed": False}
    elif action == "get":
        head = entry(path, kind=kind)
        result = {
            "ok": True,
            "code": "ok",
            "path": path,
            "session": {
                "session_id": "s",
                "mode": kind,
                "source": {"catalog_id": "catalog-1", "photo_id": "master-1", "path": path},
                "blocked": False,
                "pending": [],
                "resolutions": [],
                "status": "ready",
                "candidates": {
                    "main": {
                        "kind": kind,
                        "head": head,
                        "versions": [copy.deepcopy(head)] if kind == "episode" else [],
                    }
                },
            },
        }
    elif action == "diff":
        result = {
            "ok": True,
            "code": "ok",
            "path": path,
            "session_id": "s",
            "left": entry(path),
            "right": entry(path, "edit"),
            "differences": [
                {
                    "path": "/Exposure2012",
                    "left_exists": True,
                    "right_exists": True,
                    "left": 0,
                    "right": 0.75,
                }
            ],
        }
    else:
        op = job_action if action == "result" else action
        cid = "branch" if op in {"candidate", "replay"} else "main"
        if op == "replay":
            kind = "working"
        meta = metadata(op, kind=kind, cid=cid)
        result = job_response(
            "apply", path=path, request_id="operation-1", params={"Exposure2012": 0.75}
        )
        snap = result["snapshot"]
        version = meta["version"] if meta["immutable"] else 0
        snap["copy_name"] = f"PLNT|s|{cid}|v{version:06d}|" + (
            "protected" if meta["immutable"] else "work"
        )
        result["source"]["photo_id"] = (
            snap["photo_id"] if op == "edit" and kind == "working" else "original-1"
        )
        setters = (
            [
                {
                    "photo_id": snap["photo_id"],
                    "is_virtual_copy": True,
                    "operation": "setValue",
                    "key": "Exposure2012",
                }
            ]
            if op == "edit"
            else []
        )
        if meta["immutable"]:
            setters.append(
                {
                    "photo_id": snap["photo_id"],
                    "is_virtual_copy": True,
                    "operation": "setRawMetadata",
                    "key": "copyName",
                }
            )
        result["evidence"] = {
            "master": {
                "catalog_id": "catalog-1",
                "photo_id": "master-1",
                "path": path,
                "before": {"FullSDK": {"curve": [None, True, 1]}},
                "after": {"FullSDK": {"curve": [None, True, 1]}},
            },
            "write_targets": setters,
        }
        if op == "inspect":
            snap["profile_observations"] = profile_observations(snap["settings"])
            result = {
                k: v
                for k, v in result.items()
                if k in {"ok", "code", "path", "request_id", "snapshot"}
            }
        result["workbench"] = meta
    return result | overrides


@pytest.mark.anyio
@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("forged", [False, True])
async def test_p21_workbench_shared_profile_observations(settings, photos, bridge, legacy, forged):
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
    result = await configured_server(settings, photos).call_tool(
        "workbench", arguments("inspect", photos))
    if forged and not legacy:
        assert result.isError and result.structuredContent["code"] == "bridge_invalid_response"
    else:
        assert not result.isError, result.content
        assert result.structuredContent["snapshot"]["profile_observations"] == expected
    assert payload == original


def b_curve_success(action, photos, name, values, *, kind="working", changed=True):
    payload = success(action, photos, kind=kind, job_action="edit")
    snap = payload["snapshot"]
    snap["settings"].update({name: list(values), "ToneCurveName2012": "Custom"})
    snap["params"][name] = list(values)
    if action != "inspect":
        if not changed:
            payload = {key: value for key, value in payload.items() if key in {
                "ok", "code", "path", "request_id", "snapshot", "workbench"}} | {"changed": False}
        else:
            setter = {"photo_id": snap["photo_id"], "is_virtual_copy": True,
                      "operation": "applyDevelopSettings"}
            payload["evidence"]["write_targets"] = [
                {**setter, "key": name}, {**setter, "key": "ToneCurveName2012"},
            ] + ([{**setter, "operation": "setRawMetadata", "key": "copyName"}]
                 if kind == "episode" else [])
    return payload


@pytest.mark.anyio
@pytest.mark.parametrize("name", B_NAMES)
@pytest.mark.parametrize("observed", [B_LINEAR, B_TARGET, *B_NONEDITABLE_CURVES])
async def test_b_workbench_inspect_preserves_curved_snapshot(
    settings, photos, bridge, name, observed,
):
    payload = b_curve_success("inspect", photos, name, observed)
    bridge.call.return_value = payload
    result = await configured_server(settings, photos).call_tool(
        "workbench", arguments("inspect", photos))
    assert_result(result, payload)
    assert set(result.structuredContent["snapshot"]["params"]) & set(B_NAMES) == {name}
    bridge.call.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("name", B_NAMES)
@pytest.mark.parametrize("kind,changed,reverse_keys", [
    ("working", True, False), ("episode", True, False), ("working", False, False),
    ("working", True, True), ("episode", True, True),
])
async def test_b_workbench_curve_mutations_and_result_are_accepted(
    settings, photos, bridge, name, kind, changed, reverse_keys,
):
    payload = b_curve_success("edit", photos, name, B_TARGET, kind=kind, changed=changed)
    if reverse_keys:
        # One SDK curve patch uses Lua pairs(); only its internal key order is unspecified.
        setters = payload["evidence"]["write_targets"]
        setters[:2] = reversed(setters[:2])
    args = arguments("edit", photos, params={name: B_TARGET}, confirmed=True)
    bridge.call.return_value = copy.deepcopy(payload)
    server = configured_server(settings, photos)
    async with create_connected_server_and_client_session(server) as session:
        result = await session.call_tool("workbench", args)
        assert_result(result, payload)
        bridge.call.assert_awaited_once_with("workbench", operation="edit",
                                            **{k: v for k, v in args.items() if k != "action"})
        fetched = await session.call_tool("workbench", arguments("result", photos))
        assert_result(fetched, payload)
    assert bridge.call.await_count == 2


@pytest.mark.anyio
@pytest.mark.parametrize("name", B_NAMES)
@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.parametrize("case", ["wrong-target", "missing-raw", "missing-param", "param-disagrees",
                                  "noncustom-name", "missing-name", "bad-array"])
async def test_b_workbench_bad_curve_readback_never_publishes_success(
    settings, photos, bridge, name, changed, case,
):
    payload = b_curve_success("edit", photos, name, B_TARGET, changed=changed)
    snap = payload["snapshot"]
    if case == "wrong-target":
        snap["params"][name] = snap["settings"][name] = list(B_LINEAR)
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
    result = await configured_server(settings, photos).call_tool("workbench", arguments(
        "edit", photos, params={name: B_TARGET}, confirmed=True))
    assert result.isError and result.structuredContent["may_have_written"] is True
    assert result.structuredContent["code"] == "bridge_invalid_response"
    assert "snapshot" not in result.structuredContent
    bridge.call.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("enabled,valid", [(True, True), (False, False)])
async def test_b_workbench_curve_enable_tone_curve_target_and_readback(
    settings, photos, bridge, enabled, valid,
):
    payload = b_curve_success("edit", photos, "ToneCurvePV2012", B_TARGET)
    snap = payload["snapshot"]
    snap["settings"]["EnableToneCurve"] = enabled
    payload["evidence"]["write_targets"].insert(1, {
        "photo_id": snap["photo_id"], "is_virtual_copy": True,
        "operation": "applyDevelopSettings", "key": "EnableToneCurve",
    })
    bridge.call.return_value = payload
    result = await configured_server(settings, photos).call_tool("workbench", arguments(
        "edit", photos, params={"ToneCurvePV2012": B_TARGET}, confirmed=True))
    if valid:
        assert_result(result, payload)
    else:
        assert result.isError and result.structuredContent["code"] == "bridge_invalid_response"
        assert result.structuredContent["may_have_written"] is True
    bridge.call.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("name", B_NAMES)
@pytest.mark.parametrize("case", ["missing-name", "missing-curve", "duplicate", "unrequested",
                                  "scalar-setter", "name-setter", "scalar-before-curve"])
async def test_b_workbench_curve_mutation_evidence_is_exact(settings, photos, bridge, name, case):
    payload = b_curve_success("edit", photos, name, B_TARGET)
    setters = payload["evidence"]["write_targets"]
    if case == "missing-name":
        setters.pop()
    elif case == "missing-curve":
        setters.pop(0)
    elif case == "duplicate":
        setters.append(dict(setters[0]))
    elif case == "unrequested":
        setters.insert(0, {**setters[0], "key": next(other for other in B_NAMES if other != name)})
    elif case == "scalar-setter":
        setters[0]["operation"] = "setValue"
    elif case == "name-setter":
        setters[1]["operation"] = "setValue"
    else:
        # Scalar setters must follow the curve patch; reversing curve keys alone is valid.
        setters.insert(0, {**setters[0], "operation": "setValue", "key": "Exposure2012"})
    params = {name: B_TARGET}
    if case == "scalar-before-curve":
        params["Exposure2012"] = payload["snapshot"]["params"]["Exposure2012"]
    bridge.call.return_value = payload
    result = await configured_server(settings, photos).call_tool("workbench", arguments(
        "edit", photos, params=params, confirmed=True))
    assert result.isError and result.structuredContent["may_have_written"] is True
    bridge.call.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("name", B_NAMES)
@pytest.mark.parametrize("confirmation", [
    {}, {"confirmed": False}, {"confirmed": None},
    {"confirmed": 0}, {"confirmed": 1}, {"confirmed": "true"}])
async def test_b_workbench_curve_confirmation_required_before_dispatch(
    settings, photos, bridge, name, confirmation,
):
    server = configured_server(settings, photos)
    async with create_connected_server_and_client_session(server) as session:
        result = await session.call_tool("workbench", arguments(
            "edit", photos, params={name: B_TARGET, "Dehaze": 10}, **confirmation))
        assert result.isError
        if not confirmation:
            assert "confirmation_required" in result.content[0].text
    bridge.factory.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("name", B_NAMES)
@pytest.mark.parametrize("value", B_BAD_TARGETS)
async def test_b_workbench_invalid_curve_rejects_entire_request(
    settings, photos, bridge, name, value,
):
    with pytest.raises(REJECTIONS):
        await configured_server(settings, photos).call_tool("workbench", arguments(
            "edit", photos, params={name: value, "Dehaze": 10}, confirmed=True))
    bridge.factory.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("name,minimum,maximum,step", A_RANGES)
async def test_b_workbench_scalar_regression_with_curved_snapshot(
    settings, photos, bridge, name, minimum, maximum, step,
):
    payload = success("edit", photos)
    snap = payload["snapshot"]
    snap["settings"].update({
        B_NAMES[0]: list(B_LINEAR), "ToneCurveName2012": "Linear", name: maximum})
    snap["params"].update({B_NAMES[0]: list(B_LINEAR), name: maximum})
    payload["evidence"]["write_targets"][0]["key"] = name
    bridge.call.return_value = payload
    server = configured_server(settings, photos)
    args = arguments("edit", photos, params={name: maximum})
    async with create_connected_server_and_client_session(server) as session:
        for confirmation in (True, False, None):
            assert (await session.call_tool(
                "workbench", {**args, "confirmed": confirmation})).isError
        for invalid in (
            True, "1", None, [], {}, minimum - step, maximum + step, minimum + step / 2
        ):
            assert (await session.call_tool("workbench", {**args, "confirmed": True, "params": {
                name: invalid, B_NAMES[0]: B_TARGET}})).isError
        bridge.factory.assert_not_called()
        result = await session.call_tool("workbench", args)
        assert_result(result, payload)
    bridge.call.assert_awaited_once_with("workbench", operation="edit",
                                        **{k: v for k, v in args.items() if k != "action"})


def failure(photos, code="sdk_error", written=False, **overrides):
    return {
        "ok": False,
        "code": code,
        "path": str(photos.photo.resolve()),
        "request_id": "operation-1",
        "may_have_written": written,
        **overrides,
    }


@pytest.fixture
def bridge(monkeypatch):
    client = SimpleNamespace(call=AsyncMock())
    factory = Mock(return_value=client)
    monkeypatch.setattr(server_module, "BridgeClient", factory)
    return SimpleNamespace(factory=factory, call=client.call)


def assert_result(result, payload):
    assert isinstance(result, CallToolResult)
    assert result.isError is (payload["ok"] is not True)
    assert result.structuredContent == json.loads(result.content[0].text) == payload


@pytest.mark.anyio
@pytest.mark.parametrize("level", list(Level))
async def test_exact_discovery_schema_config_and_annotations(settings, photos, bridge, level):
    server = configured_server(settings, photos, level)
    tools = {t.name: t for t in await server.list_tools()}
    assert set(tools) == {
        "image", "xmp", "catalog", "config", "develop", "workbench", "mask", "lr_ops",
        "photoshop", "nx_studio",
    }
    schema = tools["workbench"].inputSchema
    actions = READS if level == Level.READ else ACTIONS
    discovered = READS if level == Level.READ else DISCOVERY_ACTIONS
    assert schema["properties"]["action"]["enum"] == list(discovered)
    assert schema["required"] == ["action", "path"]
    assert schema["additionalProperties"] is False
    exposed = {"action"}.union(*(REQUIRED[a] | OPTIONAL.get(a, set()) for a in actions))
    if level != Level.READ:
        exposed.update({"version", "failed_request_id", "scope", "master_probe_request_id",
                        "source_probe_request_id", "disposition", "confirmed", "confirmed_by",
                        "note"})
    assert schema["properties"].keys() == exposed
    assert len(schema["oneOf"]) == len(actions) + (3 if level != Level.READ else 0)
    legacy_branches = [b for b in schema["oneOf"]
                       if b["properties"]["action"]["const"] in ACTIONS]
    for branch, action in zip(legacy_branches, actions, strict=True):
        required = REQUIRED[action] | {"action"}
        assert set(branch["required"]) == required
        assert branch["additionalProperties"] is False
        assert branch["properties"].keys() == required | OPTIONAL.get(action, set())
        assert branch["properties"]["action"] == {"const": action}
        jsonschema.validate(arguments(action, photos), schema)
    annotations = tools["workbench"].annotations
    assert annotations.readOnlyHint is (level == Level.READ)
    assert annotations.destructiveHint is (level != Level.READ)
    assert annotations.idempotentHint is (level == Level.READ)
    assert annotations.openWorldHint is False
    _, config = await server.call_tool("config", {"action": "get"})
    assert config["actions"]["workbench"] == list(discovered)
    for term in ("workbench", "episode", "inspect", "get/diff/result", "unknown"):
        assert term in server.instructions
    bridge.factory.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("level", list(Level))
@pytest.mark.parametrize("action", ACTIONS)
async def test_one_dispatch_canonical_path_unchanged_options(
    settings, photos, bridge, level, action
):
    server = configured_server(settings, photos, level)
    args = arguments(action, photos)
    if level == Level.READ and action in WRITES:
        with pytest.raises(REJECTIONS):
            await server.call_tool("workbench", args)
        bridge.factory.assert_not_called()
        return
    directory = photos.root / "nested"
    directory.mkdir()
    args["path"] = str(directory / ".." / photos.photo.name)
    payload = success(action, photos)
    bridge.call.return_value = copy.deepcopy(payload)
    assert_result(await server.call_tool("workbench", args), payload)
    expected = {k: v for k, v in args.items() if k != "action"}
    expected["path"] = str(photos.photo.resolve())
    bridge.call.assert_awaited_once_with("workbench", operation=action, **expected)
    assert bridge.factory.call_args.args[0].level == level
    assert photos.photo.read_bytes() == b"synthetic photo; never opened by Lightroom"


@pytest.mark.anyio
@pytest.mark.parametrize("action", ACTIONS)
async def test_missing_extra_cross_action_and_null_rejected_before_io(
    settings,
    photos,
    bridge,
    monkeypatch,
    action,
):
    server = configured_server(settings, photos)
    schema = next(t.inputSchema for t in await server.list_tools() if t.name == "workbench")
    args = arguments(action, photos)
    invalid = []
    for key in args:
        invalid += [{k: v for k, v in args.items() if k != key}, args | {key: None}]
    allowed = args.keys() | OPTIONAL.get(action, set())
    for key in set(schema["properties"]) - allowed:
        invalid.append(args | {key: None})
    for extra in (
        "level",
        "allow_roots",
        "operation",
        "target",
        "workflow",
        "settings",
        "dry_run",
        "paths",
        "bridge_port",
        "shell",
        "output_path",
    ):
        invalid.append(args | {extra: "private-injection"})
    guard = Mock(side_effect=AssertionError("invalid arguments accessed files"))
    monkeypatch.setattr(server_module.FilePolicy, "check", guard)
    for value in invalid:
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(value, schema)
        with pytest.raises(REJECTIONS):
            await server.call_tool("workbench", value)
    guard.assert_not_called()
    bridge.factory.assert_not_called()
    assert TOKEN not in json.dumps(audit_records(settings))
    assert all(
        "shell" not in row.get("arguments", {}) and "output_path" not in row.get("arguments", {})
        for row in audit_records(settings)
    )
    assert request_id.get() is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    "action,key",
    [
        ("start", "session_id"),
        ("edit", "candidate_id"),
        ("candidate", "source_candidate_id"),
        ("diff", "left_candidate_id"),
        ("diff", "right_candidate_id"),
        ("start", "request_id"),
    ],
)
@pytest.mark.parametrize("value", [None, True, 1, [], "", "../id", "id\n", "a|b", "中文", "a" * 81])
async def test_invalid_ids(settings, photos, bridge, action, key, value):
    with pytest.raises(REJECTIONS):
        await configured_server(settings, photos).call_tool(
            "workbench", arguments(action, photos, **{key: value})
        )
    bridge.factory.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "action,key",
    [
        ("inspect", "version"),
        ("candidate", "source_version"),
        ("replay", "source_version"),
        ("diff", "left_version"),
        ("diff", "right_version"),
    ],
)
@pytest.mark.parametrize("value", [None, True, False, -1, 1.0, "0", [], {}])
async def test_versions_reject_coercion_including_integral_float(
    settings,
    photos,
    bridge,
    action,
    key,
    value,
):
    with pytest.raises(REJECTIONS):
        await configured_server(settings, photos).call_tool(
            "workbench", arguments(action, photos, **{key: value})
        )
    bridge.factory.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("value", [0, 999999, 1000000])
async def test_query_version_has_no_invented_upper_bound(settings, photos, bridge, value):
    bridge.call.return_value = failure(photos, "version_not_found")
    args = arguments("inspect", photos, version=value)
    result = await configured_server(settings, photos).call_tool("workbench", args)
    assert result.isError and result.structuredContent["code"] == "version_not_found"
    assert bridge.call.await_args.kwargs["version"] == value


@pytest.mark.anyio
@pytest.mark.parametrize(
    "key,value",
    [
        ("mode", "version"),
        ("mode", []),
        ("mode", True),
        ("expected_token", ""),
        ("expected_token", True),
        ("expected_token", "x" * 4097),
        ("expected_token", "nul\x00token"),
        ("session_id", "UPPER"),
        ("session_id", "x" * 41),
    ],
)
async def test_mode_token_and_workflow_id_limits(settings, photos, bridge, key, value):
    with pytest.raises(REJECTIONS):
        await configured_server(settings, photos).call_tool(
            "workbench", arguments("start", photos, **{key: value})
        )
    bridge.factory.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "params",
    [
        {},
        None,
        [],
        {"Exposure2012": True},
        {"Exposure2012": "1"},
        {"Exposure2012": None},
        {"Exposure2012": float("nan")},
        {"Exposure2012": float("inf")},
        {"Exposure2012": float("-inf")},
        {"Exposure2012": 10**400},
        {"Exposure2012": {"delta": 1}},
        {"Temperature": 6000},
        {"WhiteBalance": "Custom"},
        {"Exposure2012": 1, "not_allowed": 0},
    ],
)
async def test_invalid_params_never_construct_bridge(settings, photos, bridge, params):
    with pytest.raises(REJECTIONS):
        await configured_server(settings, photos).call_tool(
            "workbench", arguments("edit", photos, params=params)
        )
    bridge.factory.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("definition", PARAMETERS, ids=lambda p: p.name)
async def test_all_parameter_bounds_steps_and_sdk_mapping(settings, photos, bridge, definition):
    server = configured_server(settings, photos)
    for value in (
        definition.min - definition.step,
        definition.max + definition.step,
        definition.min + definition.step / 2,
    ):
        with pytest.raises(REJECTIONS):
            await server.call_tool(
                "workbench", arguments("edit", photos, params={definition.name: value})
            )
    bridge.factory.assert_not_called()
    # No snapshot is fetched to check availability; that remains the bridge's job.
    bridge.call.return_value = failure(photos, "stale_token")
    for value in (definition.min, definition.max, definition.min + definition.step):
        result = await server.call_tool(
            "workbench", arguments("edit", photos, params={definition.name: value})
        )
        assert result.structuredContent["code"] == "stale_token"
        assert bridge.call.await_args.kwargs["params"] == {definition.name: value}
    assert bridge.call.await_count == 3


@pytest.mark.anyio
@pytest.mark.parametrize("action", WRITES)
@pytest.mark.parametrize(
    "level,allowed",
    [(Level.READ, False), (Level.READ, True), (Level.PATCH, False), (Level.FULL, False)],
)
async def test_write_and_inspect_gate_before_any_path_access(
    settings,
    photos,
    bridge,
    monkeypatch,
    action,
    level,
    allowed,
):
    server = configured_server(settings, photos, level, allowed)
    guard = Mock(side_effect=AssertionError("gate must precede path access"))
    # Audit may touch its own directory, but cannot touch any photo through these methods.
    for name in ("is_symlink", "stat", "resolve"):
        monkeypatch.setattr(Path, name, guard)
    with pytest.raises(REJECTIONS):
        await server.call_tool("workbench", arguments(action, photos))
    guard.assert_not_called()
    bridge.factory.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("action", READS)
async def test_read_without_roots_and_config_cannot_escalate(settings, photos, bridge, action):
    server = configured_server(settings, photos, Level.READ, allowed=False)
    outside = SimpleNamespace(photo=photos.outside)
    bridge.call.return_value = success(action, outside)
    assert_result(
        await server.call_tool("workbench", arguments(action, outside)), bridge.call.return_value
    )
    _, config = await server.call_tool("config", {"action": "get"})
    config["level"] = "full"
    config["allow_roots"].append(str(photos.root))
    config["actions"]["workbench"].extend(WRITES)
    for op in WRITES:
        with pytest.raises(REJECTIONS):
            await server.call_tool("workbench", arguments(op, photos))
    assert bridge.call.await_count == 1


@pytest.mark.anyio
@pytest.mark.parametrize("action", ACTIONS)
@pytest.mark.parametrize(
    "case",
    [
        "outside",
        "missing",
        "relative",
        "empty",
        "nul",
        "directory",
        "symlink",
        "hardlink",
        "ancestor-escape",
        "xmp",
        "url",
    ],
)
async def test_photo_policy_before_dispatch(settings, photos, bridge, action, case):
    target = photos.root / "unsafe.NEF"
    if case == "symlink":
        target.symlink_to(photos.photo)
    elif case == "hardlink":
        target.hardlink_to(photos.photo)
    elif case == "directory":
        target.mkdir()
    elif case == "ancestor-escape":
        target.symlink_to(photos.outside.parent, target_is_directory=True)
        target /= photos.outside.name
    elif case == "xmp":
        target = target.with_suffix(".xmp")
        target.touch()
    else:
        target = {
            "outside": photos.outside,
            "missing": target,
            "relative": "relative.NEF",
            "empty": "",
            "nul": "/invalid\x00.NEF",
            "url": "https://not-local.invalid/a.NEF",
        }[case]
    with pytest.raises(REJECTIONS):
        await configured_server(settings, photos).call_tool(
            "workbench", arguments(action, photos, path=str(target))
        )
    bridge.factory.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("suffix", [".NEF", ".cr3", ".JPG", ".jpeg", ".DNG", ".TIF", ".tiff"])
async def test_supported_photo_types_need_no_sidecar(settings, photos, bridge, suffix):
    photo = photos.root / ("supported" + suffix)
    photo.touch()
    sample = SimpleNamespace(photo=photo)
    bridge.call.return_value = success("get", sample)
    result = await configured_server(settings, photos).call_tool(
        "workbench", arguments("get", sample)
    )
    assert_result(result, bridge.call.return_value)


@pytest.mark.anyio
@pytest.mark.parametrize("action", ACTIONS)
@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        {"ok": True, "code": "ok"},
        {"ok": 1, "code": "ok"},
        {"ok": "true", "code": "ok"},
        {"ok": False, "code": []},
        {"ok": False, "code": "ok"},
        {"ok": False, "code": "sdk_error", "may_have_written": 1},
    ],
)
async def test_malformed_results_are_fixed_errors(settings, photos, bridge, action, payload):
    bridge.call.return_value = payload
    result = await configured_server(settings, photos).call_tool(
        "workbench", arguments(action, photos)
    )
    assert result.isError and result.structuredContent["code"] in {
        "bridge_invalid_response",
        "bridge_target_mismatch",
    }
    assert "snapshot" not in result.structuredContent
    bridge.call.assert_awaited_once()


def success_corruptions():
    cases = []
    required = {
        "start": [
            "request_id",
            "path",
            "changed",
            "snapshot",
            "source",
            "backup_path",
            "sdk_verified",
            "history_verified",
            "preview_verified",
            "evidence",
            "workbench",
        ],
        "get": ["path", "session"],
        "diff": ["path", "session_id", "left", "right", "differences"],
    }
    for action, keys in required.items():
        for key in keys:
            cases.append((action, (key,), "delete", None))
    for key in ("session_id", "candidate_id", "version", "kind", "immutable", "operation"):
        cases.append(("start", ("workbench", key), "delete", None))
    for key in (
        "catalog_id",
        "photo_id",
        "path",
        "is_virtual_copy",
        "copy_name",
        "settings",
        "params",
        "expected_token",
        "instance_id",
    ):
        cases.append(("start", ("snapshot", key), "delete", None))
    for path, value in [
        (("code",), "sdk_error"),
        (("changed",), 1),
        (("changed",), False),
        (("sdk_verified",), 1),
        (("sdk_verified",), False),
        (("history_verified",), True),
        (("preview_verified",), True),
        (("backup_path",), "relative.json"),
        (("snapshot", "is_virtual_copy"), False),
        (("snapshot", "params"), {}),
        (("snapshot", "params", "Exposure2012"), True),
        (("snapshot", "settings", "Exposure2012"), "0.75"),
        (("snapshot", "settings", "ToneCurve"), [float("inf")]),
        (("snapshot", "lastEditTime"), True),
        (("snapshot", "editCount"), "2"),
        (("snapshot", "instance_id"), ""),
        (("snapshot", "expected_token"), ""),
        (("snapshot", "copy_name"), "PLNT|other|main|v000000|work"),
        (("workbench", "version"), True),
        (("workbench", "version"), 1.0),
        (("workbench", "version"), -1),
        (("workbench", "version"), 1000000),
        (("workbench", "session_id"), "other"),
        (("workbench", "candidate_id"), "other"),
        (("workbench", "kind"), "episode"),
        (("workbench", "immutable"), 0),
        (("workbench", "operation"), "inspect"),
        (("evidence", "master", "after"), {"FullSDK": {"curve": [None, 1, 1]}}),
        (("evidence", "master", "photo_id"), "copy-1"),
        (("evidence", "master", "catalog_id"), "other"),
        (("evidence", "write_targets"), [{}]),
        (("evidence", "extra"), "private"),
        (("gui_verified",), True),
    ]:
        cases.append(("start", path, "set", value))
    for path, value in [
        (("session", "session_id"), "other"),
        (("session", "mode"), "invalid"),
        (("session", "source"), None),
        (("session", "blocked"), 0),
        (("session", "blocked"), True),
        (("session", "status"), "blocked"),
        (("session", "candidates"), {}),
        (("session", "pending"), {}),
        (("session", "candidates", "main", "kind"), "episode"),
        (("session", "candidates", "main", "head", "version"), True),
        (("session", "candidates", "main", "head", "target", "photo_id"), "master-1"),
        (("session", "candidates", "main", "head", "target", "catalog_id"), "other"),
        (("session", "settings"), {"private": "must-not-leak"}),
    ]:
        cases.append(("get", path, "set", value))
    for path, value in [
        (("session_id",), "other"),
        (("left", "immutable"), False),
        (("right", "version"), 0),
        (("right", "candidate_id"), "other"),
        (("right", "request_id"), "job-main-0"),
        (("right", "target", "photo_id"), "copy-main-0"),
        (("differences",), {}),
        (("differences", 0, "path"), "relative"),
        (("differences", 0, "path"), "/bad~2pointer"),
        (("differences", 0, "left_exists"), 1),
        (("differences", 0, "left_exists"), False),
        (("differences", 0, "right"), 0),
        (("differences", 0, "right"), float("nan")),
        (("differences", 0, "extra"), "private"),
    ]:
        cases.append(("diff", path, "set", value))
    return cases


@pytest.mark.anyio
@pytest.mark.parametrize("action,path,method,value", success_corruptions())
async def test_complete_success_revalidated(settings, photos, bridge, action, path, method, value):
    payload = success(action, photos)
    parent = payload
    for key in path[:-1]:
        parent = parent[key]
    if method == "delete":
        del parent[path[-1]]
    else:
        parent[path[-1]] = value
    bridge.call.return_value = payload
    result = await configured_server(settings, photos).call_tool(
        "workbench", arguments(action, photos)
    )
    assert result.isError, payload
    assert result.structuredContent["code"] in {"bridge_invalid_response", "bridge_target_mismatch"}
    assert not {"snapshot", "session", "evidence", "differences", "backup_path"} & (
        result.structuredContent.keys()
    )
    bridge.call.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "action", ["start", "inspect", "edit", "version", "candidate", "replay", "result"]
)
@pytest.mark.parametrize("kind", ["working", "episode"])
async def test_valid_projection_and_result_query_each_job(settings, photos, bridge, action, kind):
    server = configured_server(settings, photos)
    payload = success(action, photos, kind=kind)
    bridge.call.return_value = copy.deepcopy(payload)
    args = arguments(action, photos, **({"mode": kind} if action == "start" else {}))
    assert_result(await server.call_tool("workbench", args), payload)
    assert_result(await server.call_tool("workbench", arguments("result", photos)), payload)
    assert bridge.call.await_count == 2


@pytest.mark.anyio
@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.parametrize("definition", PARAMETERS, ids=lambda p: p.name)
async def test_edit_readback_every_target_and_noop(settings, photos, bridge, definition, changed):
    payload = success("edit", photos)
    snap = payload["snapshot"]
    snap["settings"][definition.sdk or definition.name] = definition.min
    snap["params"] = current_params(snap["settings"])
    if not changed:
        payload = {
            k: v
            for k, v in payload.items()
            if k in {"ok", "code", "path", "request_id", "snapshot", "workbench"}
        } | {"changed": False}
    else:
        setter = payload["evidence"]["write_targets"][0]
        setter["key"] = definition.sdk or definition.name
        if definition.name in {"Temp", "Tint"}:
            payload["evidence"]["write_targets"] = [
                setter | {"key": key} for key in ("Temperature", "Tint")
            ]
    bridge.call.return_value = payload
    server = configured_server(settings, photos)
    args = arguments("edit", photos, params={definition.name: definition.min})
    assert_result(await server.call_tool("workbench", args), payload)
    # Self-consistent snapshot, but not the requested absolute target.
    snap["settings"][definition.sdk or definition.name] = definition.max
    snap["params"] = current_params(snap["settings"])
    result = await server.call_tool("workbench", args)
    assert result.isError and result.structuredContent["may_have_written"] is True


@pytest.mark.anyio
@pytest.mark.parametrize(
    "case",
    [
        "wrong-photo",
        "not-virtual",
        "unsupported",
        "duplicate",
        "wrong-order",
        "unrequested",
        "missing",
        "white-balance-pair",
        "white-balance-unpaired",
        "white-balance-not-custom",
    ],
)
async def test_write_target_evidence(settings, photos, bridge, case):
    payload = success("edit", photos)
    targets = payload["evidence"]["write_targets"]
    args = arguments("edit", photos)
    if case == "wrong-photo":
        targets[0]["photo_id"] = "master-1"
    elif case == "not-virtual":
        targets[0]["is_virtual_copy"] = 1
    elif case == "unsupported":
        targets[0]["operation"] = "applyDevelopSettings"
    elif case == "duplicate":
        targets.append(copy.deepcopy(targets[0]))
    elif case == "missing":
        targets.clear()
    elif case == "unrequested":
        targets[0]["key"] = "Texture"
    else:
        targets[:] = [targets[0] | {"key": k} for k in ("Temperature", "Tint")]
        snap = payload["snapshot"]
        snap["settings"].update(Temperature=6000, Tint=5, WhiteBalance="Custom")
        snap["params"] = current_params(snap["settings"])
        args["params"] = {"Temp": 6000}
        if case == "wrong-order":
            targets.reverse()
        elif case == "white-balance-unpaired":
            targets.pop()
        elif case == "white-balance-not-custom":
            snap["settings"]["WhiteBalance"] = "As Shot"
    bridge.call.return_value = payload
    result = await configured_server(settings, photos).call_tool("workbench", args)
    assert result.isError is (case != "white-balance-pair")


@pytest.mark.anyio
@pytest.mark.parametrize(
    "action,location",
    [
        ("start", ("path",)),
        ("start", ("snapshot", "path")),
        ("start", ("source", "path")),
        ("start", ("evidence", "master", "path")),
        ("get", ("session", "source", "path")),
        ("get", ("session", "candidates", "main", "head", "target", "path")),
        ("diff", ("left", "target", "path")),
        ("diff", ("right", "target", "path")),
    ],
)
@pytest.mark.parametrize("outside", [False, True])
async def test_explicit_protocol_cross_path_never_disclosed(
    settings, photos, bridge, action, location, outside
):
    payload = success(action, photos)
    bad_path = str(photos.outside if outside else photos.other)
    parent = payload
    for key in location[:-1]:
        parent = parent[key]
    parent[location[-1]] = bad_path
    bridge.call.return_value = payload
    async with create_connected_server_and_client_session(
        configured_server(settings, photos)
    ) as session:
        result = await session.call_tool("workbench", arguments(action, photos))
    assert result.isError and result.structuredContent["code"] == "bridge_target_mismatch"
    assert bad_path not in result.model_dump_json()
    assert "backup_path" not in result.structuredContent


@pytest.mark.anyio
@pytest.mark.parametrize(
    "code",
    [
        "sdk_error",
        "expired",
        "stale_token",
        "result_invalid",
        "source_drift",
        "version_drift",
        "immutable_version",
        "ownership_lost",
        "session_blocked",
        "request_id_conflict",
    ],
)
@pytest.mark.parametrize("bound", [False, True])
async def test_result_safe_errors_require_bound_job(settings, photos, bridge, code, bound):
    payload = failure(photos, code)
    if not bound:
        payload = {k: v for k, v in payload.items() if k not in {"path", "request_id"}}
        payload["backup_path"] = "/private/unbound.json"
    bridge.call.return_value = payload
    result = await configured_server(settings, photos, Level.READ).call_tool(
        "workbench", arguments("result", photos)
    )
    expected = failure(photos, code, written=not bound)
    assert_result(result, expected)
    bridge.call.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("action", ACTIONS)
@pytest.mark.parametrize("code", ["unknown_outcome", "bridge_timeout", "bridge_unavailable"])
async def test_unknown_never_becomes_safe_or_replayed(settings, photos, bridge, action, code):
    payload = failure(photos, code)
    if action in {"get", "diff", "archives"}:
        payload.pop("request_id")
    bridge.call.return_value = payload
    result = await configured_server(settings, photos).call_tool(
        "workbench", arguments(action, photos)
    )
    assert result.isError and result.structuredContent["may_have_written"] is True
    bridge.call.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["start", "inspect", "result", "get", "diff"])
async def test_internal_exception_sanitized_without_retry(settings, photos, bridge, action):
    bridge.call.side_effect = RuntimeError("private-sdk-response /private/photo.NEF")
    result = await configured_server(settings, photos).call_tool(
        "workbench", arguments(action, photos)
    )
    assert result.isError and result.structuredContent["code"] == "bridge_internal_error"
    assert "private-sdk-response" not in result.model_dump_json()
    assert "/private/photo.NEF" not in result.model_dump_json()
    bridge.call.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("ok", [False, True])
@pytest.mark.parametrize("identity", ["path", "request_id", "session_id", "candidate_id"])
async def test_error_or_success_wrong_identity_discards_backup(
    settings, photos, bridge, ok, identity
):
    payload = success("edit", photos) if ok else failure(photos)
    if identity in {"session_id", "candidate_id"}:
        payload.setdefault("workbench", metadata("edit"))[identity] = "private-other-id"
    else:
        payload[identity] = str(photos.other) if identity == "path" else "private-other-id"
    payload["backup_path"] = "/private/other-backup.json"
    bridge.call.return_value = payload
    result = await configured_server(settings, photos).call_tool(
        "workbench", arguments("edit", photos)
    )
    assert result.isError and result.structuredContent["may_have_written"] is True
    assert "private-other-id" not in result.model_dump_json()
    assert "other-backup" not in result.model_dump_json()


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["start", "edit", "inspect", "result", "get", "diff"])
@pytest.mark.parametrize("ok", [False, True])
async def test_undurable_observations_never_exposed(settings, photos, bridge, action, ok):
    payload = success(action, photos) if ok else failure(photos, "storage_failed", written=True)
    if action in {"get", "diff"}:
        payload.pop("request_id", None)
    payload.update(
        durable=False,
        observed_result={
            "ok": True,
            "path": str(photos.other),
            "private": "private-sdk-observation",
        },
    )
    bridge.call.return_value = payload
    result = await configured_server(settings, photos).call_tool(
        "workbench", arguments(action, photos)
    )
    assert result.isError and result.structuredContent["durable"] is False
    assert result.structuredContent["may_have_written"] is True
    assert not {"observed_result", "snapshot", "session", "workbench", "evidence"} & (
        result.structuredContent.keys()
    )
    assert "private-sdk-observation" not in result.model_dump_json()
    assert str(photos.other) not in result.model_dump_json()


@pytest.mark.anyio
@pytest.mark.parametrize("action", ACTIONS)
async def test_path_rechecked_after_bridge_await(settings, photos, bridge, action):
    payload = success(action, photos)

    async def removed(*args, **kwargs):
        photos.photo.unlink()
        return payload

    bridge.call.side_effect = removed
    result = await configured_server(settings, photos).call_tool(
        "workbench", arguments(action, photos)
    )
    assert result.isError and result.structuredContent["code"] == "bridge_target_mismatch"
    assert (
        "snapshot" not in result.structuredContent and "backup_path" not in result.structuredContent
    )
    bridge.call.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "case",
    ["mismatched-head", "missing-version", "duplicate-version", "claimed-safe", "unknown-safe"],
)
async def test_get_rejects_inconsistent_ledger_projection(settings, photos, bridge, case):
    payload = success("get", photos, kind="episode")
    session = payload["session"]
    candidate = session["candidates"]["main"]
    if case == "mismatched-head":
        candidate["head"]["request_id"] = "other-job"
        candidate["head"]["target"]["photo_id"] = "other-photo"
    elif case == "missing-version":
        candidate["versions"].clear()
    elif case == "duplicate-version":
        candidate["versions"].append(copy.deepcopy(candidate["head"]))
    else:
        session.update(
            blocked=True,
            status="pending" if case == "claimed-safe" else "blocked",
            pending=[
                {
                    "request_id": "pending-job",
                    "operation": "edit",
                    "state": "claimed" if case == "claimed-safe" else "unknown",
                    "code": "pending" if case == "claimed-safe" else "unknown_outcome",
                    "may_have_written": False,
                }
            ],
        )
    bridge.call.return_value = payload
    result = await configured_server(settings, photos).call_tool(
        "workbench", arguments("get", photos)
    )
    assert result.isError


@pytest.mark.anyio
@pytest.mark.parametrize(
    "state,written",
    [("queued", False), ("claimed", True), ("unknown", True), ("done", True), ("expired", True)],
)
@pytest.mark.parametrize("created", [False, True])
async def test_get_blocked_sessions_are_not_sdk_success(
    settings, photos, bridge, state, written, created
):
    payload = success("get", photos)
    session = payload["session"]
    session.update(
        blocked=True,
        status="pending" if state in {"queued", "claimed"} else "blocked",
        pending=[
            {
                "request_id": "pending-job",
                "operation": "edit" if created else "start",
                "state": state,
                "code": "pending" if state in {"queued", "claimed"} else "unknown_outcome",
                "may_have_written": written,
            }
        ],
    )
    if not created:
        session.update(mode=None, source=None, candidates={})
    bridge.call.return_value = payload
    assert_result(
        await configured_server(settings, photos).call_tool("workbench", arguments("get", photos)),
        payload,
    )


@pytest.mark.anyio
async def test_diff_preserves_pointer_missing_null_boolean_numeric_and_array(
    settings, photos, bridge
):
    payload = success("diff", photos)
    payload["differences"] = [
        {"path": "/a~1b~0/arr/0", "left_exists": True, "right_exists": False, "left": None},
        {"path": "/added", "left_exists": False, "right_exists": True, "right": None},
        {"path": "/bool", "left_exists": True, "right_exists": True, "left": True, "right": 1},
        {"path": "/float", "left_exists": True, "right_exists": True, "left": 1, "right": 1.0},
        {"path": "/", "left_exists": True, "right_exists": True, "left": {}, "right": []},
    ]
    bridge.call.return_value = payload
    server = configured_server(settings, photos)
    assert_result(await server.call_tool("workbench", arguments("diff", photos)), payload)
    payload["differences"].append(copy.deepcopy(payload["differences"][0]))
    assert (await server.call_tool("workbench", arguments("diff", photos))).isError
    payload["right"] = copy.deepcopy(payload["left"])
    payload["differences"] = []
    assert_result(
        await server.call_tool("workbench", arguments("diff", photos, right_version=0)), payload
    )


@pytest.mark.anyio
async def test_audit_idempotency_intent_failure_and_completion_failure(
    settings, photos, bridge, monkeypatch
):
    server = configured_server(settings, photos)
    args = arguments("start", photos)
    payload = success("start", photos)
    bridge.call.return_value = payload
    for _ in range(2):
        assert_result(await server.call_tool("workbench", args), payload)
    expected = {k: v for k, v in args.items() if k != "action"}
    assert bridge.call.await_args_list == [call("workbench", operation="start", **expected)] * 2
    rows = audit_records(settings)
    assert [r["status"] for r in rows] == ["started", "ok", "started", "ok"]
    assert rows[0]["request_id"] != rows[2]["request_id"]
    assert all(r["arguments"]["operation_id"] == "operation-1" for r in rows)
    assert TOKEN not in json.dumps(rows)
    append = server.audit.append

    def fail_completion(record):
        if record["status"] != "started":
            raise OSError("audit unavailable")
        append(record)

    monkeypatch.setattr(server.audit, "append", fail_completion)
    payload["snapshot"]["path"] = str(photos.other)
    result = await server.call_tool("workbench", args)
    assert result.isError and result.structuredContent["audit_status"] == "completion_failed"
    assert result.structuredContent["result"]["code"] == "bridge_target_mismatch"
    assert "snapshot" not in result.structuredContent["result"]
    assert str(photos.other) not in result.model_dump_json()
    monkeypatch.setattr(server.audit, "append", Mock(side_effect=OSError("audit unavailable")))
    guard = Mock(side_effect=AssertionError("no file access before audit"))
    monkeypatch.setattr(server_module.FilePolicy, "check", guard)
    with pytest.raises(OSError):
        await server.call_tool("workbench", args)
    guard.assert_not_called()
    assert bridge.call.await_count == 3
    assert request_id.get() is None


@pytest.mark.anyio
@pytest.mark.parametrize("level", list(Level))
async def test_official_mcp_memory_schema_success_failure_and_precoercion(
    settings, photos, bridge, level
):
    server = configured_server(settings, photos, level)
    async with create_connected_server_and_client_session(server) as session:
        tools = {t.name: t for t in (await session.list_tools()).tools}
        assert len(tools) == 10  # Pure local 10-tool surface without model.
        actions = READS if level == Level.READ else ACTIONS
        discovered = READS if level == Level.READ else DISCOVERY_ACTIONS
        assert tools["workbench"].inputSchema["properties"]["action"]["enum"] == list(discovered)
        for action in actions:
            payload = success(action, photos)
            bridge.call.return_value = payload
            assert_result(await session.call_tool("workbench", arguments(action, photos)), payload)
        bridge.call.return_value = failure(photos, "unknown_outcome", written=True)
        assert_result(
            await session.call_tool("workbench", arguments("result", photos)),
            bridge.call.return_value,
        )
        count = bridge.call.await_count
        for args in (
            {"action": "result", "request_id": "operation-1"},
            arguments("get", photos, level="full"),
            arguments("diff", photos, left_version=True),
            arguments("diff", photos, left_version=1.0),
            arguments("inspect", photos, version=None),
            arguments("edit", photos, params={"Texture": 0.5}),
        ):
            assert (await session.call_tool("workbench", args)).isError
        assert bridge.call.await_count == count


@pytest.fixture
def asgi_bridge(monkeypatch, offline_only):
    state = SimpleNamespace(env=None, requests=[])

    async def record(request):
        assert request.url.path == "/bridge/call"
        state.requests.append(json.loads(request.content))

    def client(**kwargs):
        if "transport" not in kwargs:
            assert kwargs["trust_env"] is False and kwargs["follow_redirects"] is False
            kwargs.update(
                transport=httpx.ASGITransport(app=state.env.app), event_hooks={"request": [record]}
            )
        assert isinstance(kwargs["transport"], httpx.ASGITransport)
        return offline_only(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    return state


def real_server(env, tmp_path, level=Level.PATCH, roots=True):
    return server_module.create_server(
        replace(
            env.settings,
            level=level,
            allow_roots=env.settings.allow_roots if roots else (),
            bridge_port=PORT,
            log_dir=tmp_path / "mcp-logs",
        )
    )


async def worker_call(
    session, state, tool, args, before, *, noop=False, error=None, master=None, sdk_update=None
):
    """MCP owns the request; worker only polls/prepares/acks actual durable Bridge jobs."""
    env = state.env
    env.service.clock.now += 0.01
    await poll(env)
    count = len(state.requests)
    task = asyncio.create_task(session.call_tool(tool, args))
    try:
        async with asyncio.timeout(3):
            while True:
                job = (await poll(env)).json()["job"]
                if job:
                    break
                if task.done():
                    pytest.fail(f"MCP request rejected before worker claim: {task.result()}")
                await asyncio.sleep(0.001)
            assert len(state.requests) == count + 1
            body = state.requests[-1]
            assert body == (
                args
                if tool == "develop"
                else {**args, "action": "workbench", "operation": args["action"]}
            )
            stored = env.service.store.load()[job["request_id"]]
            if tool == "workbench":
                assert stored["intent"] == body and "intent" not in job
            if job["action"] == "work_snapshot":
                assert job["target"] == {k: before[k] for k in ("catalog_id", "photo_id", "path")}
            if error is not None:
                reply = error
            elif job["action"] in {"snapshot", "work_snapshot"} or noop:
                reply = {
                    "ok": True,
                    "code": "ok",
                    "snapshot": copy.deepcopy(before)
                    | {"expected_token": "fresh-" + job["request_id"]},
                }
                if noop:
                    reply["changed"] = False
                else:
                    snap = reply["snapshot"]
                    snap["profile_observations"] = profile_observations(snap["settings"])
            else:
                assert job["action"] == "work_apply"
                prepared = (await prepare(env, job, before)).json()
                assert prepared["ok"] and Path(prepared["backup_path"]).is_file()
                assert json.loads(Path(prepared["backup_path"]).read_text()) == before
                reply = worker_outcome(
                    env,
                    job,
                    before,
                    prepared["backup_path"],
                    photo="copy-" + job["request_id"],
                    master=master,
                )
                if sdk_update is not None:
                    reply["snapshot"]["settings"].update(copy.deepcopy(sdk_update))
            assert (await finish(env, job, reply)).json() == {"ok": True}
            result = await task
            assert result.isError is (reply["ok"] is not True), result
            assert result.structuredContent == json.loads(result.content[0].text)
            public = result.structuredContent
            assert {k: public[k] for k in reply} == reply
            assert len(state.requests) == count + 1
            assert "workbench" not in env.service.store.load()[job["request_id"]]["response"]
            return public
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["working", "episode"])
async def test_official_mcp_actual_asgi_complete_workbench_lifecycle(tmp_path, asgi_bridge, mode):
    replies = {}
    async with running(tmp_path, wait=1) as env:
        asgi_bridge.env = env
        sample = SimpleNamespace(photo=Path(env.path))
        server = real_server(env, tmp_path)
        original = Path(env.path).read_bytes()
        async with create_connected_server_and_client_session(server) as session:
            initial = await worker_call(
                session,
                asgi_bridge,
                "develop",
                {"action": "snapshot", "path": env.path},
                snapshot(env),
            )

            async def change(action, before, rid, **kwargs):
                args = arguments(
                    action,
                    sample,
                    request_id=rid,
                    expected_token=before["expected_token"],
                    **kwargs,
                )
                result = await worker_call(session, asgi_bridge, "workbench", args, before)
                replies[rid] = result
                return result

            first = await change("start", initial["snapshot"], "start", mode=mode)
            edited = await change(
                "edit", first["snapshot"], "edit", params={"Exposure2012": 1, "Temp": 6000}
            )
            assert edited["workbench"]["version"] == 1
            assert (edited["snapshot"]["photo_id"] == first["snapshot"]["photo_id"]) is (
                mode == "working"
            )
            sealed = await change("version", edited["snapshot"], "version")
            assert sealed["workbench"]["version"] == 2 and sealed["workbench"]["immutable"]
            fork = await change(
                "candidate",
                sealed["snapshot"],
                "candidate",
                candidate_id="branch",
                source_version=2,
            )
            assert fork["workbench"]["kind"] == mode
            inspected = await worker_call(
                session,
                asgi_bridge,
                "workbench",
                arguments("inspect", sample, version=2),
                sealed["snapshot"],
            )
            replies[inspected["request_id"]] = inspected
            replayed = await change(
                "replay",
                inspected["snapshot"],
                "replay",
                candidate_id="recovered",
                source_version=2,
            )
            assert replayed["workbench"]["kind"] == "working"
            assert replayed["snapshot"]["settings"] == sealed["snapshot"]["settings"]
            assert env.service.jobs["replay"]["params"] == {}
            changed = await change(
                "edit",
                replayed["snapshot"],
                "recovered-edit",
                candidate_id="recovered",
                params={"Exposure2012": 2},
            )
            assert changed["snapshot"]["photo_id"] == replayed["snapshot"]["photo_id"]
            noop_args = arguments(
                "edit",
                sample,
                request_id="noop",
                candidate_id="recovered",
                expected_token=changed["snapshot"]["expected_token"],
                params={"Exposure2012": 2},
            )
            noop = await worker_call(
                session, asgi_bridge, "workbench", noop_args, changed["snapshot"], noop=True
            )
            replies["noop"] = noop
            assert noop["workbench"]["version"] == 2 and not noop["changed"]
            assert "backup_path" not in noop
            recovered_archive = await change(
                "version", noop["snapshot"], "recovered-version", candidate_id="recovered"
            )
            assert recovered_archive["workbench"]["version"] == 3
            head_read = await worker_call(
                session,
                asgi_bridge,
                "workbench",
                arguments("inspect", sample, candidate_id="recovered"),
                noop["snapshot"],
            )
            replies[head_read["request_id"]] = head_read
            assert head_read["workbench"]["version"] == 2
            count = len(env.service.jobs)
            overview = await session.call_tool("workbench", arguments("get", sample))
            assert not overview.isError, overview
            candidates = overview.structuredContent["session"]["candidates"]
            assert set(candidates) == {"main", "branch", "recovered"}
            assert candidates["main"]["head"]["version"] == (1 if mode == "working" else 2)
            assert candidates["recovered"]["head"]["version"] == 2
            difference_args = arguments(
                "diff", sample, left_version=2, right_candidate_id="recovered", right_version=3
            )
            difference = await session.call_tool("workbench", difference_args)
            assert not difference.isError, difference
            assert difference.structuredContent["differences"] == [
                {
                    "path": "/Exposure2012",
                    "left_exists": True,
                    "right_exists": True,
                    "left": 1,
                    "right": 2,
                }
            ]
            for rid, reply in replies.items():
                assert_result(
                    await session.call_tool(
                        "workbench", arguments("result", sample, request_id=rid)
                    ),
                    reply,
                )
            # Same ID, token and intent returns the durable job; no second worker command.
            assert_result(
                await session.call_tool(
                    "workbench",
                    arguments(
                        "start",
                        sample,
                        request_id="start",
                        mode=mode,
                        expected_token=initial["snapshot"]["expected_token"],
                    ),
                ),
                first,
            )
            assert len(env.service.jobs) == count
            assert (await poll(env)).json()["job"] is False
            assert Path(env.path).read_bytes() == original
            persisted = {p.name: p.read_bytes() for p in env.service.store.jobs.iterdir()}
    # Restart in read mode without a connected worker/cache; all reads use the actual journal.
    async with running(tmp_path, level=Level.READ, roots=False) as env:
        asgi_bridge.env = env
        server = real_server(env, tmp_path, Level.READ, roots=False)
        async with create_connected_server_and_client_session(server) as session:
            assert_result(
                await session.call_tool("workbench", arguments("get", sample)),
                overview.structuredContent,
            )
            assert_result(
                await session.call_tool("workbench", difference_args), difference.structuredContent
            )
            for rid, reply in replies.items():
                assert_result(
                    await session.call_tool(
                        "workbench", arguments("result", sample, request_id=rid)
                    ),
                    reply,
                )
            other = Path(env.path).with_name("other.NEF")
            other.touch()
            denied = await session.call_tool(
                "workbench", arguments("result", sample, request_id="start", path=str(other))
            )
            assert denied.isError and denied.structuredContent["code"] == "target_mismatch"
            assert denied.structuredContent["may_have_written"] is True
            assert "snapshot" not in denied.structuredContent
            count = len(asgi_bridge.requests)
            for action in WRITES:
                assert (await session.call_tool("workbench", arguments(action, sample))).isError
            assert len(asgi_bridge.requests) == count
        assert {p.name: p.read_bytes() for p in env.service.store.jobs.iterdir()} == persisted
        assert env.service.cache is None and env.service.instance is None


@pytest.mark.anyio
async def test_actual_asgi_unknown_blocks_session_late_ack_resolves_without_retry(
    tmp_path, asgi_bridge, monkeypatch
):
    # Exercise the unchanged unknown/late-ACK contract without a real 10s claim wait.
    monkeypatch.setattr("palantir_mcp.bridge.APPLY_CLAIM_WAIT", 0.08)
    async with running(tmp_path, wait=0.08) as env:
        asgi_bridge.env = env
        sample = SimpleNamespace(photo=Path(env.path))
        async with create_connected_server_and_client_session(
            real_server(env, tmp_path)
        ) as session:
            observed = await worker_call(
                session,
                asgi_bridge,
                "develop",
                {"action": "snapshot", "path": env.path},
                snapshot(env),
            )
            before = observed["snapshot"]
            args = arguments("start", sample, expected_token=before["expected_token"])
            task = asyncio.create_task(session.call_tool("workbench", args))
            try:
                async with asyncio.timeout(3):
                    while not (job := (await poll(env)).json()["job"]):
                        assert not task.done(), task.result()
                        await asyncio.sleep(0.001)
                    backup = (await prepare(env, job, before)).json()["backup_path"]
                    unknown = await task
                assert unknown.isError and unknown.structuredContent["code"] == "unknown_outcome"
                assert unknown.structuredContent["may_have_written"] is True
                assert_result(
                    await session.call_tool("workbench", arguments("result", sample)),
                    unknown.structuredContent,
                )
                overview = await session.call_tool("workbench", arguments("get", sample))
                assert not overview.isError and overview.structuredContent["session"]["blocked"]
                count = len(env.service.jobs)
                assert_result(await session.call_tool("workbench", args), unknown.structuredContent)
                assert len(env.service.jobs) == count and (await poll(env)).json()["job"] is False
                reply = worker_outcome(env, job, before, backup)
                assert (await finish(env, job, reply)).json() == {"ok": True}
                recovered = await session.call_tool("workbench", arguments("result", sample))
                assert not recovered.isError, recovered
                assert recovered.structuredContent["workbench"]["version"] == 0
                assert len(env.service.jobs) == count
            finally:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "level,roots,code", [(Level.READ, True, "level_denied"), (Level.PATCH, False, "root_required")]
)
@pytest.mark.parametrize("action", ["start", "archive_plan"])
async def test_actual_bridge_startup_gate_cannot_be_escalated_by_mcp(
    tmp_path,
    asgi_bridge,
    level,
    roots,
    code,
    action,
):
    async with running(tmp_path, level=level, roots=roots) as env:
        asgi_bridge.env = env
        sample = SimpleNamespace(photo=Path(env.path))
        configured = replace(
            env.settings,
            level=Level.FULL,
            allow_roots=(Path(env.path).parent,),
            bridge_port=PORT,
            log_dir=tmp_path / "mcp-logs",
        )
        async with create_connected_server_and_client_session(
            server_module.create_server(configured)
        ) as session:
            result = await session.call_tool("workbench", arguments(action, sample))
            assert result.isError and result.structuredContent["code"] == code
            assert result.structuredContent["may_have_written"] is False
            assert len(asgi_bridge.requests) == 1
            assert not env.service.jobs


@pytest.mark.anyio
async def test_actual_safe_failed_job_query_and_rejection_do_not_rewrite_history(
    tmp_path, asgi_bridge
):
    async with running(tmp_path, wait=1) as env:
        asgi_bridge.env = env
        sample = SimpleNamespace(photo=Path(env.path))
        async with create_connected_server_and_client_session(
            real_server(env, tmp_path)
        ) as session:
            initial = await worker_call(
                session,
                asgi_bridge,
                "develop",
                {"action": "snapshot", "path": env.path},
                snapshot(env),
            )
            args = arguments("start", sample, expected_token=initial["snapshot"]["expected_token"])
            reply = await worker_call(
                session,
                asgi_bridge,
                "workbench",
                args,
                initial["snapshot"],
                error={"ok": False, "code": "sdk_error", "may_have_written": False},
            )
            assert not reply["ok"] and reply["may_have_written"] is False
            assert_result(await session.call_tool("workbench", arguments("result", sample)), reply)
            count = len(env.service.jobs)
            other = Path(env.path).with_name("other.NEF")
            other.touch()
            denied = await session.call_tool(
                "workbench", arguments("result", sample, path=str(other))
            )
            assert denied.structuredContent["code"] == "target_mismatch"
            assert denied.structuredContent["may_have_written"] is True
            assert_result(await session.call_tool("workbench", arguments("result", sample)), reply)
            assert len(env.service.jobs) == count


@pytest.mark.anyio
async def test_cancellation_propagates_and_is_never_retried(settings, photos, bridge):
    bridge.call.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await configured_server(settings, photos).call_tool("workbench", arguments("start", photos))
    bridge.call.assert_awaited_once()
    assert request_id.get() is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    "identity", ["path", "request_id", "session_id", "candidate_id", "catalog_id", "photo_id"]
)
async def test_bound_error_diagnostics_reject_arbitrary_nested_identity_named_values(
    settings,
    photos,
    bridge,
    identity,
):
    reference = "relative/model/key" if identity == "path" else "mask-reference-17"
    payload = failure(
        photos,
        "readback_mismatch",
        written=True,
        readback_mismatches={
            "MaskPayload": {
                "expected": {identity: reference},
                "actual": {identity: [None, reference]},
            }
        },
    )
    bridge.call.return_value = payload
    async with create_connected_server_and_client_session(
        configured_server(settings, photos)
    ) as session:
        result = await session.call_tool("workbench", arguments("result", photos))
        assert_result(result, {k: v for k, v in payload.items() if k != "readback_mismatches"})
        assert reference not in result.model_dump_json()
        # An unbound error is still not evidence belonging to this requested job.
        bridge.call.return_value = {k: v for k, v in payload.items() if k != "path"}
        result = await session.call_tool("workbench", arguments("result", photos))
        assert result.isError and result.structuredContent["may_have_written"] is True
        assert "readback_mismatches" not in result.structuredContent


@pytest.mark.anyio
async def test_result_preserves_bound_diagnostics_and_backup(settings, photos, bridge):
    payload = failure(
        photos,
        "readback_mismatch",
        written=True,
        backup_path="/bridge/backups/operation-1.json",
        readback_mismatches={"Exposure2012": {"expected": 0.75, "actual": 0.5}},
    )
    bridge.call.return_value = payload
    assert_result(
        await configured_server(settings, photos).call_tool(
            "workbench", arguments("result", photos)
        ),
        payload,
    )


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["non-json", "unicode", "too-deep", "too-large", "nan", "inf"])
@pytest.mark.parametrize("location", ["settings", "master", "diff", "diagnostics"])
async def test_opaque_sdk_structure_is_bounded_finite_json(
    settings, photos, bridge, case, location
):
    action = "diff" if location == "diff" else "result" if location == "diagnostics" else "start"
    payload = (
        failure(photos, written=True) if location == "diagnostics" else success(action, photos)
    )
    if case == "non-json":
        nested = {"not-json"}
    elif case == "unicode":
        nested = "\ud800"
    elif case == "too-large":
        nested = "x" * (server_module.MAX_STORED + 1)
    elif case in {"nan", "inf"}:
        nested = float(case)
    else:
        nested = None
        for _ in range(server_module.STORAGE_DEPTH + 1):
            nested = [nested]
    if location == "settings":
        payload["snapshot"]["settings"]["private-structure"] = nested
    elif location == "master":
        for side in ("before", "after"):
            payload["evidence"]["master"][side]["private-structure"] = nested
    elif location == "diff":
        payload["differences"][0]["right"] = {"private-structure": nested}
    else:
        payload["readback_mismatches"] = {"private-structure": nested}
    bridge.call.return_value = payload
    result = await configured_server(settings, photos).call_tool(
        "workbench", arguments(action, photos)
    )
    assert result.isError and result.structuredContent["may_have_written"] is True
    assert "private-structure" not in result.model_dump_json()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "action,location",
    [
        (action, location)
        for action in SDK_WRITES
        for location in ("settings", "master")
        if action != "inspect" or location == "settings"
    ],
)
@pytest.mark.parametrize("kind", ["working", "episode"])
async def test_official_mcp_preserves_opaque_sdk_not_protocol_identity(
    settings,
    photos,
    bridge,
    monkeypatch,
    action,
    location,
    kind,
):
    payload = success(action, photos, kind=kind)
    opaque = opaque_sdk() | {"ExternalReference": {"path": str(photos.outside)}}
    if location == "settings":
        payload["snapshot"]["settings"].update(copy.deepcopy(opaque))
    else:
        for side in ("before", "after"):
            payload["evidence"]["master"][side].update(copy.deepcopy(opaque))
    bridge.call.return_value = payload
    server = configured_server(settings, photos)
    check = server_module.FilePolicy.check

    def protocol_photo_only(policy, value, *args, **kwargs):
        assert str(value) == str(photos.photo.resolve()), "opaque value reached file policy"
        return check(policy, value, *args, **kwargs)

    monkeypatch.setattr(server_module.FilePolicy, "check", protocol_photo_only)
    args = arguments(action, photos, **({"mode": kind} if action == "start" else {}))
    async with create_connected_server_and_client_session(server) as session:
        for value in (args, arguments("result", photos)):
            result = await session.call_tool("workbench", value)
            assert_result(result, payload)
            assert json.dumps(result.structuredContent, sort_keys=True) == json.dumps(
                payload, sort_keys=True
            )
    expected = {k: v for k, v in args.items() if k != "action"}
    assert bridge.call.await_args_list == [
        call("workbench", operation=action, **expected),
        call("workbench", operation="result", path=str(photos.photo), request_id="operation-1"),
    ]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "key", ["photo_id", "path", "catalog_id", "request_id", "session_id", "candidate_id"]
)
@pytest.mark.parametrize(
    "value",
    [
        None,
        True,
        17,
        "relative/model/key",
        [None, {"photo_id": "mask-reference-17", "path": "relative/key"}],
        {"Nested": {"request_id": None, "path": "relative/key"}},
    ],
)
async def test_official_mcp_diff_identity_named_leaf_is_opaque(
    settings,
    photos,
    bridge,
    key,
    value,
):
    payload = success("diff", photos)
    payload["differences"] = [
        {
            "path": "/MaskPayload/" + key,
            "left_exists": False,
            "right_exists": True,
            "right": value,
        }
    ]
    bridge.call.return_value = payload
    async with create_connected_server_and_client_session(
        configured_server(settings, photos)
    ) as session:
        assert_result(await session.call_tool("workbench", arguments("diff", photos)), payload)
    bridge.call.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("level", list(Level))
@pytest.mark.parametrize("filter_kind", ["none", "apply", "name-target"])
@pytest.mark.parametrize("planned", [False, True])
async def test_archive_query_filters_projection_and_one_dispatch(
    settings, photos, bridge, monkeypatch, level, filter_kind, planned
):
    record = archive_record(photos, planned=planned)
    filters = ({"apply_request_id": record["apply_request_id"]} if filter_kind == "apply" else
               {"name": record["name"], "target": record["target"]}
               if filter_kind == "name-target" else {})
    args = arguments("archives", photos, **filters)
    payload = success("archives", photos, archives=[record])
    bridge.call.return_value = payload
    validator = Mock(wraps=server_module.snapshot_archive.validate_response)
    monkeypatch.setattr(server_module.snapshot_archive, "validate_response", validator)
    async with create_connected_server_and_client_session(
        configured_server(settings, photos, level)
    ) as session:
        assert_result(await session.call_tool("workbench", args), payload)
    expected = {k: v for k, v in args.items() if k != "action"}
    bridge.call.assert_awaited_once_with("workbench", operation="archives", **expected)
    validator.assert_called_once_with({"operation": "archives", **expected}, payload)


@pytest.mark.anyio
@pytest.mark.parametrize("level", [Level.PATCH, Level.FULL])
async def test_archive_plan_and_read_level_child_result(settings, photos, bridge, level):
    payload = success("archive_plan", photos)
    bridge.call.return_value = payload
    args = arguments("archive_plan", photos)
    assert_result(await configured_server(settings, photos, level).call_tool("workbench", args),
                  payload)
    assert_result(await configured_server(settings, photos, Level.READ).call_tool(
        "workbench", arguments("result", photos)), payload)
    assert bridge.call.await_args_list == [
        call("workbench", operation="archive_plan", path=str(photos.photo), session_id="s",
             request_id="operation-1", apply_request_id="parent-apply"),
        call("workbench", operation="result", path=str(photos.photo), request_id="operation-1"),
    ]
    assert "archive_plan" not in server_module.WORKBENCH_MUTATIONS
    assert "archive_plan" in server_module.WORKBENCH_WRITES


@pytest.mark.anyio
@pytest.mark.parametrize("key,value", [
    ("expected_token", TOKEN), ("name", "PLNT|s|main:v000001|noop"),
    ("target", {"catalog_id": "catalog", "photo_id": "copy", "path": "/fake.NEF"}),
    ("limit", 10), ("offset", 0), ("candidate_id", "main"), ("version", 1),
])
async def test_archive_plan_client_cannot_inject_derived_or_sdk_fields(
    settings, photos, bridge, key, value
):
    with pytest.raises(REJECTIONS):
        await configured_server(settings, photos).call_tool(
            "workbench", arguments("archive_plan", photos, **{key: value}))
    bridge.factory.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("limit", [0, 101])
async def test_archive_limit_bounds(settings, photos, bridge, limit):
    with pytest.raises(REJECTIONS):
        await configured_server(settings, photos).call_tool(
            "workbench", arguments("archives", photos, limit=limit))
    bridge.factory.assert_not_called()


@pytest.mark.anyio
async def test_archive_query_filter_combinations_are_exact_before_io(
    settings, photos, bridge, monkeypatch
):
    server = configured_server(settings, photos)
    schema = next(t.inputSchema for t in await server.list_tools() if t.name == "workbench")
    record = archive_record(photos)
    args = arguments("archives", photos)
    guard = Mock(side_effect=AssertionError("invalid filters accessed photos"))
    monkeypatch.setattr(server_module.FilePolicy, "check", guard)
    filters = {k: record[k] for k in ("apply_request_id", "name", "target")}
    invalid = [
        {"name": filters["name"]}, {"target": filters["target"]}, filters,
        {"apply_request_id": "parent-apply", "name": filters["name"]},
        {"apply_request_id": "parent-apply", "target": filters["target"]},
        *[{k: None} for k in filters],
        *[{"name": filters["name"], "target": filters["target"] | {k: value}}
          for k, value in (("settings", {"private": TOKEN}), ("snapshot_id", "invented"))],
        *[{"name": filters["name"], "target": {k: v for k, v in filters["target"].items()
                                               if k != omitted}}
          for omitted in filters["target"]],
    ]
    for extra in invalid:
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(args | extra, schema)
        with pytest.raises(REJECTIONS):
            await server.call_tool("workbench", args | extra)
    guard.assert_not_called()
    bridge.factory.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("key", ["limit", "offset"])
@pytest.mark.parametrize("value", [None, True, False, 1.0, "1", [], {}, -1, 4097])
async def test_archive_pagination_strict_python_integer(settings, photos, bridge, key, value):
    with pytest.raises(REJECTIONS):
        await configured_server(settings, photos).call_tool(
            "workbench", arguments("archives", photos, **{key: value}))
    bridge.factory.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("limit,offset", [(1, 0), (100, 4096)])
async def test_archive_pagination_edges_and_empty_page(settings, photos, bridge, limit, offset):
    payload = success("archives", photos, archives=[], total=0, limit=limit, offset=offset)
    bridge.call.return_value = payload
    assert_result(await configured_server(settings, photos).call_tool(
        "workbench", arguments("archives", photos, limit=limit, offset=offset)), payload)
    bridge.call.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("action,key", [
    ("archive_plan", "apply_request_id"), ("archive_plan", "session_id"),
    ("archive_plan", "request_id"), ("archives", "apply_request_id"),
    ("archives", "session_id"), ("archives", "name"), ("archives", "target"),
])
@pytest.mark.parametrize("value", [None, True, False, 1, [], {}, "", "bad\x00value"])
async def test_archive_argument_field_types(settings, photos, bridge, action, key, value):
    options = {key: value}
    if key == "name":
        options["target"] = archive_record(photos)["target"]
    if key == "target":
        options["name"] = archive_record(photos)["name"]
    with pytest.raises(REJECTIONS):
        await configured_server(settings, photos).call_tool(
            "workbench", arguments(action, photos, **options))
    bridge.factory.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("key", ["catalog_id", "photo_id", "path"])
@pytest.mark.parametrize("value", [None, True, 1, [], {}, "", "bad\x00value"])
async def test_archive_target_field_types(settings, photos, bridge, key, value):
    record = archive_record(photos)
    with pytest.raises(REJECTIONS):
        await configured_server(settings, photos).call_tool("workbench", arguments(
            "archives", photos, name=record["name"], target=record["target"] | {key: value}))
    bridge.factory.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["archive_plan", "archives", "result"])
@pytest.mark.parametrize("key", [
    "session_id", "candidate_id", "version", "kind", "immutable", "operation",
    "apply_request_id", "archive_request_id", "parent_job_checksum", "target", "name", "summary",
    "recorded_at", "dispatch_state", "blockers", "catalog_write_performed", "content_verified",
    "creation_authorized", "ownership_granted",
])
@pytest.mark.parametrize("value", [None, True, 1, [], {}])
async def test_archive_record_every_field_type_is_checked(
    settings, photos, bridge, action, key, value
):
    payload = success(action, photos, job_action="archive_plan")
    record = archive_record(photos)
    record[key] = 1.0 if key == "version" and type(value) is int else value
    payload.update({"archives": [record]} if action == "archives" else {"archive": record})
    bridge.call.return_value = payload
    result = await configured_server(settings, photos).call_tool(
        "workbench", arguments(action, photos))
    assert result.isError, (key, value)
    assert not {"archive", "archives", "snapshot", "backup_path"} & result.structuredContent.keys()
    bridge.call.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["immutable", "protected", "noop"])
async def test_archive_candidate_blockers_remain_non_authorizing(settings, photos, bridge, case):
    record = archive_record(photos, planned=False)
    if case == "immutable":
        record.update(immutable=True, kind="episode")
        record["blockers"].append("immutable_version")
    elif case == "protected":
        record["blockers"].append("protected_photo")
    else:
        record["summary"] = "noop"
        record["name"] = "PLNT|s|main:v000001|noop"
        record["blockers"].append("noop_evidence_required")
    payload = success("archives", photos, archives=[record])
    bridge.call.return_value = payload
    assert_result(await configured_server(settings, photos, Level.READ).call_tool(
        "workbench", arguments("archives", photos)), payload)
    bridge.call.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["archive_plan", "archives", "result"])
async def test_archive_required_fields_and_target_shape(settings, photos, bridge, action):
    server = configured_server(settings, photos)
    record = archive_record(photos)
    malformed = [{k: v for k, v in record.items() if k != missing} for missing in record]
    malformed += [record | {"target": record["target"] | {key: value}}
                  for key in record["target"] for value in (None, True, 1, {}, [])]
    for item in malformed:
        payload = success(action, photos, job_action="archive_plan")
        payload.update({"archives": [item]} if action == "archives" else {"archive": item})
        bridge.call.return_value = payload
        result = await server.call_tool("workbench", arguments(action, photos))
        assert result.isError and not {"archive", "archives"} & result.structuredContent.keys()
    assert bridge.call.await_count == len(malformed)


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["archive_plan", "archives", "result"])
@pytest.mark.parametrize("exception", [server_module.Failure, ValueError])
async def test_archive_core_validator_is_required_and_failure_sanitized(
    settings, photos, bridge, monkeypatch, action, exception
):
    payload = success(action, photos, job_action="archive_plan")
    bridge.call.return_value = payload
    validator = Mock(side_effect=exception("private-invalid-archive"))
    monkeypatch.setattr(server_module.snapshot_archive, "validate_response", validator)
    result = await configured_server(settings, photos).call_tool(
        "workbench", arguments(action, photos))
    assert result.isError and result.structuredContent["code"] == "bridge_invalid_response"
    assert "private-invalid-archive" not in result.model_dump_json()
    validator.assert_called_once()
    bridge.call.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["archive_plan", "archives", "result"])
@pytest.mark.parametrize("case", [
    "missing-record-field", "missing-envelope-field", "cross-path", "cross-session", "wrong-name",
    "wrong-version", "wrong-parent", "wrong-child", "bad-checksum", "naive-time", "bad-time",
    "dispatch", "no-blockers", "snapshot-id", "sdk-flag", "fake-sdk-success", "token",
    "durable-false", "durable-true", "observed-result", "extra-top-level", "extra-target",
    "cross-envelope-path", "wrong-envelope-id", "float-version", "version-overflow",
])
async def test_archive_response_contradictions_never_project_success(
    settings, photos, bridge, action, case
):
    payload = success(action, photos, job_action="archive_plan")
    record = archive_record(photos)
    if action == "archives":
        payload["archives"] = [record]
    else:
        payload["archive"] = record
    args = arguments(action, photos)
    if case == "cross-envelope-path":
        payload["path"] = str(photos.other)
    elif case == "wrong-envelope-id":
        payload["request_id"] = "other-child"
    elif case == "float-version":
        record["version"] = 1.0
    elif case == "version-overflow":
        record["version"] = 1000000
    elif case == "cross-session" and action == "result":
        record["session_id"] = "INVALID"
    elif case == "cross-session":
        record["session_id"] = "other"
    elif case == "cross-path":
        record["target"]["path"] = str(photos.other)
    elif case == "missing-record-field":
        del record["ownership_granted"]
    elif case == "missing-envelope-field":
        del payload["path"]
    elif case == "wrong-name":
        record["name"] = record["name"].replace("main:v", "other:v")
    elif case == "wrong-version":
        record["version"] = 2
    elif case == "wrong-parent":
        record["apply_request_id"] = record["archive_request_id"]
    elif case == "wrong-child":
        record["archive_request_id"] = None
    elif case == "bad-checksum":
        record["parent_job_checksum"] = "not-a-checksum"
    elif case in {"bad-time", "naive-time"}:
        record["recorded_at"] = "bad-time" if case == "bad-time" else "2026-11-20T00:00:00"
    elif case == "dispatch":
        record["dispatch_state"] = "done"
    elif case == "no-blockers":
        record["blockers"] = []
    elif case == "snapshot-id":
        record["snapshot_id"] = "invented-snapshot"
    elif case == "sdk-flag":
        record["sdk_verified"] = True
    elif case == "fake-sdk-success":
        payload.update(changed=True, sdk_verified=True,
                       snapshot=success("edit", photos)["snapshot"])
    elif case == "token":
        record["expected_token"] = TOKEN
    elif case.startswith("durable-"):
        payload["durable"] = case == "durable-true"
    elif case == "observed-result":
        payload["observed_result"] = {"ok": True, "private": TOKEN}
    elif case == "extra-target":
        record["target"]["settings"] = {"private": TOKEN}
    else:
        payload["private"] = TOKEN
    bridge.call.return_value = payload
    result = await configured_server(settings, photos).call_tool("workbench", args)
    assert result.isError, case
    assert result.structuredContent["code"] in {"bridge_invalid_response", "bridge_target_mismatch"}
    assert not {"archive", "archives", "snapshot", "observed_result"} & (
        result.structuredContent.keys())
    assert TOKEN not in result.model_dump_json()
    bridge.call.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("key,value", [
    ("total", True), ("total", 1.0), ("total", -1), ("total", 0),
    ("limit", True), ("limit", 101), ("limit", 1), ("offset", True), ("offset", 1),
    ("catalog_observed", True), ("catalog_observed", 0), ("session_id", "other"),
    ("archives", {}), ("archives", None),
])
async def test_archive_query_envelope_types_and_pagination_binding(
    settings, photos, bridge, key, value
):
    bridge.call.return_value = success("archives", photos, **{key: value})
    result = await configured_server(settings, photos).call_tool(
        "workbench", arguments("archives", photos))
    assert result.isError
    assert "archives" not in result.structuredContent


@pytest.mark.anyio
@pytest.mark.parametrize("key", ["catalog_id", "photo_id", "name", "apply_request_id"])
async def test_archive_response_binds_exact_query_not_just_file_path(settings, photos, bridge, key):
    record = archive_record(photos)
    filters = ({"apply_request_id": "other-apply"} if key == "apply_request_id" else
               {"name": record["name"], "target": copy.deepcopy(record["target"])})
    if key in {"catalog_id", "photo_id"}:
        filters["target"][key] = "other"
    elif key == "name":
        filters["name"] = record["name"].replace("0.75", "1")
    bridge.call.return_value = success("archives", photos, archives=[record])
    result = await configured_server(settings, photos).call_tool(
        "workbench", arguments("archives", photos, **filters))
    assert result.isError and "archives" not in result.structuredContent
    bridge.call.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["archive_plan", "archives", "result"])
@pytest.mark.parametrize("code", ["archive_not_allowed", "archive_conflict"])
async def test_archive_original_errors_survive(settings, photos, bridge, action, code):
    payload = failure(photos, code)
    if action == "archives":
        payload.pop("request_id")
    bridge.call.return_value = payload
    result = await configured_server(settings, photos).call_tool(
        "workbench", arguments(action, photos))
    assert result.isError and result.structuredContent["code"] == code
    bridge.call.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["archive_plan", "archives", "result", "edit"])
@pytest.mark.parametrize("key", ["archive", "archives"])
@pytest.mark.parametrize("undurable", [False, True])
async def test_archive_error_domain_evidence_cannot_be_filtered_away(
    settings, photos, bridge, action, key, undurable
):
    record = archive_record(photos)
    payload = failure(photos, "archive_conflict", **{key: record if key == "archive" else [record]})
    if action == "archives":
        payload.pop("request_id")
    if undurable:
        payload.update(durable=False, observed_result={"ok": True, "private": TOKEN})
    bridge.call.return_value = payload
    result = await configured_server(settings, photos).call_tool(
        "workbench", arguments(action, photos))
    assert result.isError and result.structuredContent["code"] == "bridge_invalid_response"
    assert not {"archive", "archives", "observed_result"} & result.structuredContent.keys()
    assert TOKEN not in result.model_dump_json()


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["archive_plan", "archives"])
@pytest.mark.parametrize("key,value", [
    ("sdk_verified", True), ("content_verified", True), ("snapshot_id", "fake"),
    ("catalog_write_performed", False), ("may_have_written", 0), ("durable", 0),
])
async def test_archive_error_fields_are_exact(settings, photos, bridge, action, key, value):
    payload = failure(photos, "archive_not_allowed")
    if action == "archives":
        payload.pop("request_id")
    payload[key] = value
    bridge.call.return_value = payload
    result = await configured_server(settings, photos).call_tool(
        "workbench", arguments(action, photos))
    assert result.isError and result.structuredContent["code"] == "bridge_invalid_response"


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["archive_plan", "archives", "result"])
async def test_archive_unpersisted_error_never_leaks_observation(settings, photos, bridge, action):
    payload = failure(photos, "storage_failed", written=True, durable=False,
                      observed_result=success("archive_plan", photos))
    if action == "archives":
        payload.pop("request_id")
    bridge.call.return_value = payload
    result = await configured_server(settings, photos).call_tool(
        "workbench", arguments(action, photos))
    assert result.isError and result.structuredContent["durable"] is False
    assert result.structuredContent["may_have_written"] is True
    assert not {"archive", "archives", "observed_result"} & result.structuredContent.keys()


@pytest.mark.anyio
async def test_archive_audit_restricted_identity_and_no_credentials(settings, photos, bridge):
    plan_args = arguments("archive_plan", photos)
    bridge.call.return_value = success("archive_plan", photos)
    assert_result(await configured_server(settings, photos).call_tool("workbench", plan_args),
                  bridge.call.return_value)
    rows = audit_records(settings)
    assert all(row["arguments"]["operation_id"] == "operation-1" for row in rows)
    assert all(row["arguments"]["session_id"] == "s" and
               row["arguments"]["apply_request_id"] == "parent-apply" for row in rows)
    assert all(row["request_id"] != "operation-1" for row in rows)
    record = archive_record(photos)
    args = arguments("archives", photos, name=record["name"], target=record["target"] | {
        "credentials": TOKEN, "settings": {"secret": TOKEN}, "arbitrary": {"secret": TOKEN}})
    args.update(expected_token=TOKEN, settings={"secret": TOKEN}, credentials=TOKEN)
    safe = safe_arguments(args, tool="workbench")
    assert safe["target"] == record["target"] and safe["name"] == record["name"]
    assert TOKEN not in json.dumps(safe)
    assert not {"session_id", "apply_request_id", "name", "target"} & safe_arguments(args).keys()
    for key in ("session_id", "apply_request_id", "name", "target"):
        assert safe_arguments({key: {"secret": TOKEN}}, tool="workbench")[key] == "<invalid type>"
    assert TOKEN not in json.dumps(safe_arguments({"target": {"photo_id": {"secret": TOKEN}}},
                                                tool="workbench"))


@pytest.mark.anyio
async def test_archive_actual_asgi_local_job_only_and_read_restart(
    tmp_path, asgi_bridge, monkeypatch
):
    async with running(tmp_path, wait=1) as env:
        asgi_bridge.env = env
        sample = SimpleNamespace(photo=Path(env.path))
        master = snapshot(env)
        await observe(env, master)
        async with create_connected_server_and_client_session(
            real_server(env, tmp_path)
        ) as session:
            first = await worker_call(session, asgi_bridge, "workbench", arguments(
                "start", sample, request_id="start", expected_token=master["expected_token"]),
                master)
            await worker_call(session, asgi_bridge, "workbench", arguments(
                "edit", sample, request_id="parent-apply",
                expected_token=first["snapshot"]["expected_token"]), first["snapshot"])
            persisted = {p.name: p.read_bytes() for p in env.service.store.jobs.iterdir()}
            cache = copy.deepcopy(env.service.cache)
            primitive = AsyncMock(side_effect=AssertionError("archive must not enqueue SDK work"))
            dispatch = env.service.call

            async def local_only(body, request, **kwargs):
                if body["action"] == "workbench":
                    return await dispatch(body, request, **kwargs)
                return await primitive(body, request, **kwargs)

            monkeypatch.setattr(env.service, "call", local_only)
            count = len(asgi_bridge.requests)
            query = arguments("archives", sample, apply_request_id="parent-apply")
            candidate = await session.call_tool("workbench", query)
            assert not candidate.isError, candidate
            assert candidate.structuredContent["catalog_observed"] is False
            assert candidate.structuredContent["total"] == 1
            record = candidate.structuredContent["archives"][0]
            assert record["archive_request_id"] is record["recorded_at"] is None
            plan_args = arguments("archive_plan", sample)
            planned = await session.call_tool("workbench", plan_args)
            assert not planned.isError, planned
            child = planned.structuredContent["archive"]
            assert child["archive_request_id"] == "operation-1"
            assert child["recorded_at"] is not None
            assert child["dispatch_state"] == "not_dispatched"
            assert child["blockers"] == ["blocked_on_probe"]
            assert all(child[k] is False for k in ("catalog_write_performed", "content_verified",
                                                  "creation_authorized", "ownership_granted"))
            inherited = record.keys() - {"archive_request_id", "recorded_at"}
            assert {k: child[k] for k in inherited} == {k: record[k] for k in inherited}
            assert_result(await session.call_tool("workbench", plan_args),
                          planned.structuredContent)
            assert_result(await session.call_tool("workbench", arguments("result", sample)),
                          planned.structuredContent)
            filtered = arguments("archives", sample, name=child["name"], target=child["target"])
            queried = await session.call_tool("workbench", filtered)
            assert not queried.isError, queried
            assert queried.structuredContent["archives"] == [child]
            assert len(asgi_bridge.requests) == count + 5
            primitive.assert_not_awaited()
            assert env.service.cache == cache
            assert (await poll(env)).json()["job"] is False
            after = {p.name: p.read_bytes() for p in env.service.store.jobs.iterdir()}
            assert len(after) == len(persisted) + 1
            assert all(after[name] == content for name, content in persisted.items())
    async with running(tmp_path, level=Level.READ, roots=False) as env:
        asgi_bridge.env = env
        async with create_connected_server_and_client_session(
            real_server(env, tmp_path, Level.READ, roots=False)
        ) as session:
            assert_result(await session.call_tool("workbench", filtered), queried.structuredContent)
            assert_result(await session.call_tool("workbench", arguments("result", sample)),
                          planned.structuredContent)
        assert env.service.instance is None and env.service.cache is None
        assert {p.name: p.read_bytes() for p in env.service.store.jobs.iterdir()} == after


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["working", "episode"])
async def test_official_mcp_asgi_opaque_snapshot_edit_version_replay_diff(
    tmp_path, asgi_bridge, mode
):
    async with running(tmp_path, wait=1) as env:
        asgi_bridge.env = env
        sample = SimpleNamespace(photo=Path(env.path))
        master = snapshot(env)
        master["settings"].update(opaque_sdk())
        # Seed via the worker protocol: D3 develop.snapshot deliberately retains its old contract.
        # All subsequent D5 snapshots/mutations/queries traverse the real MCP and BridgeClient.
        await observe(env, master)
        replies = []
        async with create_connected_server_and_client_session(
            real_server(env, tmp_path)
        ) as session:

            async def change(action, source, rid, *, sdk_update=None, **options):
                result = await worker_call(
                    session,
                    asgi_bridge,
                    "workbench",
                    arguments(
                        action,
                        sample,
                        request_id=rid,
                        expected_token=source["expected_token"],
                        **options,
                    ),
                    source,
                    master=master,
                    sdk_update=sdk_update,
                )
                replies.append(result)
                assert result["evidence"]["master"]["before"] == master["settings"]
                assert result["evidence"]["master"]["after"] == master["settings"]
                return result

            first = await change("start", master, "opaque-start", mode=mode)
            assert first["snapshot"]["settings"] == master["settings"]
            archive0 = await change("version", first["snapshot"], "opaque-before")
            selected = await worker_call(
                session,
                asgi_bridge,
                "workbench",
                arguments("inspect", sample),
                (first if mode == "working" else archive0)["snapshot"],
            )
            replies.append(selected)
            updated = opaque_sdk()
            updated["MaskPayload"]["photo_id"] = "mask-reference-18"
            updated["MaskPayload"]["session_id"] = [None, "mask-session-reference"]
            updated["Nested"]["path"] = "relative/model/updated"
            updated["Nested"]["layers"].append({"catalog_id": "render-catalog", "path": None})
            edited = await change(
                "edit",
                selected["snapshot"],
                "opaque-edit",
                params={"Exposure2012": 1},
                sdk_update=updated,
            )
            assert edited["snapshot"]["settings"] == master["settings"] | updated | {
                "Exposure2012": 1
            }
            archive1 = await change("version", edited["snapshot"], "opaque-after")
            inspected = await worker_call(
                session,
                asgi_bridge,
                "workbench",
                arguments("inspect", sample, version=1),
                archive0["snapshot"],
            )
            replies.append(inspected)
            replayed = await change(
                "replay",
                inspected["snapshot"],
                "opaque-replay",
                candidate_id="recovered",
                source_version=1,
            )
            assert replayed["snapshot"]["settings"] == archive0["snapshot"]["settings"]
            assert env.service.jobs["opaque-replay"]["params"] == {}
            count = len(env.service.jobs)
            query = arguments(
                "diff", sample, left_version=1, right_version=archive1["workbench"]["version"]
            )
            difference = await session.call_tool("workbench", query)
            assert not difference.isError, difference
            assert difference.structuredContent["differences"] == [
                {
                    "path": "/Exposure2012",
                    "left_exists": True,
                    "right_exists": True,
                    "left": 0,
                    "right": 1,
                },
                {
                    "path": "/MaskPayload/photo_id",
                    "left_exists": True,
                    "right_exists": True,
                    "left": "mask-reference-17",
                    "right": "mask-reference-18",
                },
                {
                    "path": "/MaskPayload/session_id",
                    "left_exists": True,
                    "right_exists": True,
                    "left": None,
                    "right": [None, "mask-session-reference"],
                },
                {
                    "path": "/Nested/layers/5",
                    "left_exists": False,
                    "right_exists": True,
                    "right": {"catalog_id": "render-catalog", "path": None},
                },
                {
                    "path": "/Nested/path",
                    "left_exists": True,
                    "right_exists": True,
                    "left": "relative/model/key",
                    "right": "relative/model/updated",
                },
            ]
            for reply in replies:
                assert_result(
                    await session.call_tool(
                        "workbench", arguments("result", sample, request_id=reply["request_id"])
                    ),
                    reply,
                )
            assert len(env.service.jobs) == count
            persisted = {p.name: p.read_bytes() for p in env.service.store.jobs.iterdir()}
    async with running(tmp_path, level=Level.READ, roots=False) as env:
        asgi_bridge.env = env
        async with create_connected_server_and_client_session(
            real_server(env, tmp_path, Level.READ, roots=False)
        ) as session:
            assert_result(await session.call_tool("workbench", query), difference.structuredContent)
            for reply in replies:
                assert_result(
                    await session.call_tool(
                        "workbench", arguments("result", sample, request_id=reply["request_id"])
                    ),
                    reply,
                )
        assert {p.name: p.read_bytes() for p in env.service.store.jobs.iterdir()} == persisted
