"""F5 strict MCP schemas and hostile response validation; all host access forbidden."""

import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import jsonschema
import pytest
from mcp.shared.memory import create_connected_server_and_client_session
from test_bridge_server import configured_server, job_response
from test_bridge_server import offline_only as offline_only
from test_bridge_server import photos as photos

from palantir_mcp import server as server_module
from palantir_mcp import workbench
from palantir_mcp.settings import Level


def args(photos, action="resolve", **kwargs):
    common = {"action": action, "path": str(photos.photo), "session_id": "s",
              "failed_request_id": "failed"}
    if action == "resolve":
        common.update(request_id="resolve-1", master_probe_request_id="master-probe",
                      source_probe_request_id="source-probe", expected_token="source-token",
                      disposition="baseline_verified", confirmed=True,
                      confirmed_by="Fixture human", note="Manually restored full baselines.")
    else:
        common["scope"] = "master"
    return common | kwargs


def receipt(photos):
    return {"ok": True, "code": "ok", "path": str(photos.photo), "request_id": "resolve-1",
            "resolution": {"session_id": "s", "candidate_id": "main",
                "failed_request_id": "failed", "master_probe_request_id": "master-probe",
                "source_probe_request_id": "source-probe", "source_entry_request_id": "start",
                "master_reference_request_id": "start", "disposition": "baseline_verified",
                "confirmed_by": "Fixture human", "note": "Manually restored full baselines.",
                "resolved_at": "2026-11-15T08:00:00+00:00", "original_code": "sdk_error",
                "original_may_have_written": True, "catalog_write_performed": False,
                "ownership_granted": False}}


def probe_receipt(photos, scope):
    result = job_response("snapshot", path=str(photos.photo), request_id=scope + "-probe")
    result["snapshot"]["is_virtual_copy"] = scope == "source"
    result["resolve_probe"] = {"session_id": "s", "failed_request_id": "failed", "scope": scope,
                               "source_entry_request_id": "start",
                               "master_reference_request_id": "start"}
    if scope == "source":
        result["resolve_probe"]["master_probe_request_id"] = "master-probe"
    return result


def mocked(monkeypatch, payload):
    client = SimpleNamespace(call=AsyncMock(return_value=payload))
    monkeypatch.setattr(server_module, "BridgeClient", Mock(return_value=client))
    return client


@pytest.mark.anyio
@pytest.mark.parametrize("level", list(Level))
async def test_resolution_discovery_schema_exact_branches(settings, photos, level):
    server = configured_server(settings, photos, level)
    tool = next(t for t in await server.list_tools() if t.name == "workbench")
    schema = tool.inputSchema
    for value in (args(photos), args(photos, "resolve_inspect"), args(
            photos, "resolve_inspect", scope="source", master_probe_request_id="master-probe")):
        if level == Level.READ:
            with pytest.raises(jsonschema.ValidationError):
                jsonschema.validate(value, schema)
            continue
        jsonschema.validate(value, schema)
        wire = value | {"action": "workbench", "operation": value["action"]}
        workbench.validate_request(wire)
        for key in value:
            with pytest.raises(jsonschema.ValidationError):
                jsonschema.validate({k: v for k, v in value.items() if k != key}, schema)
        for key in ("target", "settings", "workflow", "server_epoch", "ownership", "resolve_probe"):
            with pytest.raises(jsonschema.ValidationError):
                jsonschema.validate(value | {key: {}}, schema)
        for key in value.keys() - {"action"}:
            with pytest.raises(jsonschema.ValidationError):
                jsonschema.validate(value | {key: None}, schema)
    if level == Level.READ:
        assert not {"confirmed", "scope", "failed_request_id"} & schema["properties"].keys()
    else:
        for value in (args(photos, confirmed=1), args(photos, confirmed=False),
                      args(photos, confirmed_by=" \n"), args(photos, note=""),
                      args(photos, disposition="accept_current"),
                      args(photos, "resolve_inspect", master_probe_request_id="unexpected"),
                      args(photos, "resolve_inspect", scope="source")):
            with pytest.raises(jsonschema.ValidationError):
                jsonschema.validate(value, schema)


@pytest.mark.anyio
@pytest.mark.parametrize("operation", ["resolve", "result", "master", "source"])
async def test_resolution_single_dispatch_official_mcp_session(settings, photos, monkeypatch,
                                                             operation):
    payload = receipt(photos) if operation in {"resolve", "result"} else probe_receipt(
        photos, operation)
    client = mocked(monkeypatch, payload)
    server = configured_server(settings, photos)
    value = args(photos)
    if operation == "result":
        value = {"action": "result", "path": str(photos.photo), "request_id": "resolve-1"}
    elif operation in {"master", "source"}:
        value = args(photos, "resolve_inspect", scope=operation, **(
            {"master_probe_request_id": "master-probe"} if operation == "source" else {}))
    async with create_connected_server_and_client_session(server) as session:
        result = await session.call_tool("workbench", value)
        assert not result.isError, result
        assert result.structuredContent == payload == json.loads(result.content[0].text)
    client.call.assert_awaited_once_with("workbench", operation=value["action"], **{
        k: v for k, v in value.items() if k != "action"})


@pytest.mark.anyio
@pytest.mark.parametrize("field", list(receipt(SimpleNamespace(photo="/fake"))["resolution"]))
@pytest.mark.parametrize("mutation", ["missing", "wrong_type"])
async def test_every_resolution_field_is_required_and_typed(settings, photos, monkeypatch,
                                                          field, mutation):
    payload = receipt(photos)
    if mutation == "missing":
        del payload["resolution"][field]
    else:
        payload["resolution"][field] = []
    mocked(monkeypatch, payload)
    result = await configured_server(settings, photos).call_tool("workbench", args(photos))
    assert result.isError and result.structuredContent["code"] in {
        "bridge_invalid_response", "bridge_target_mismatch"}
    assert "resolution" not in result.structuredContent


@pytest.mark.anyio
@pytest.mark.parametrize("field,value", [("session_id", "other"), ("failed_request_id", "other"),
    ("source_probe_request_id", "other"), ("master_probe_request_id", "other"),
    ("confirmed_by", "Different human"), ("note", "Different note"),
    ("original_may_have_written", False), ("catalog_write_performed", True),
    ("ownership_granted", True), ("original_code", "private_exception"),
    ("resolved_at", "2026-11-15T08:00:00"), ("extra", True)])
async def test_resolution_contradictions_and_extra_fields_rejected(settings, photos, monkeypatch,
                                                                 field, value):
    payload = receipt(photos)
    payload["resolution"][field] = value
    mocked(monkeypatch, payload)
    result = await configured_server(settings, photos).call_tool("workbench", args(photos))
    assert result.isError and "resolution" not in result.structuredContent


@pytest.mark.anyio
@pytest.mark.parametrize("scope", ["master", "source"])
@pytest.mark.parametrize("field", ["session_id", "failed_request_id", "scope",
    "source_entry_request_id", "master_reference_request_id", "snapshot", "request_id"])
async def test_probe_success_cannot_omit_binding_or_snapshot(settings, photos, monkeypatch,
                                                         scope, field):
    payload = probe_receipt(photos, scope)
    if field in {"snapshot", "request_id"}:
        del payload[field]
    else:
        del payload["resolve_probe"][field]
    mocked(monkeypatch, payload)
    value = args(photos, "resolve_inspect", scope=scope, **(
        {"master_probe_request_id": "master-probe"} if scope == "source" else {}))
    result = await configured_server(settings, photos).call_tool("workbench", value)
    assert result.isError and "snapshot" not in result.structuredContent


@pytest.mark.anyio
@pytest.mark.parametrize("code", ["resolution_not_allowed", "resolution_evidence_invalid",
                                 "resolution_conflict", "master_drift", "source_drift"])
async def test_f2_machine_codes_retained_for_resolution(settings, photos, monkeypatch, code):
    payload = {"ok": False, "code": code, "may_have_written": False}
    mocked(monkeypatch, payload)
    result = await configured_server(settings, photos).call_tool("workbench", args(photos))
    assert result.isError and result.structuredContent["code"] == code


@pytest.mark.anyio
async def test_undurable_resolution_never_presents_success(settings, photos, monkeypatch):
    payload = copy.deepcopy(receipt(photos)) | {"durable": False}
    mocked(monkeypatch, payload)
    result = await configured_server(settings, photos).call_tool("workbench", args(photos))
    assert result.isError and result.structuredContent["may_have_written"] is True
    assert "resolution" not in result.structuredContent
