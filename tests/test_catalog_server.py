"""M3 tool contracts and fail-closed gates; no real Lightroom channel is called."""

import json
import os
import subprocess
from dataclasses import replace
from datetime import datetime
from unittest.mock import Mock

import pytest
from jsonschema.exceptions import ValidationError
from mcp.server.fastmcp.exceptions import ToolError

from palantir_mcp.audit import request_id
from palantir_mcp.server import create_server
from palantir_mcp.settings import Level

# Unknown-tool ValueError is not a valid permission rejection: catalog must exist.
REJECTIONS = (ValidationError, ToolError)
READY = {
    "status": "ready", "syntax_valid": True, "frontmost": True,
    "menu_enabled": True, "develop_settings_present": False, "modal_open": False,
    "menu_path": "Photo > Read Metadata from File", "ready_to_trigger": True,
}


def catalog_records(directory):
    return [json.loads(line) for path in sorted(directory.glob("audit-*.jsonl"))
            for line in path.read_text(encoding="utf-8").splitlines()]


def assert_m3_tool_surface(tools, level):
    """Shared by in-process tests and genuine MCP tools/list responses."""
    assert set(tools) == {
        "image", "xmp", "catalog", "config", "develop", "workbench", "mask", "lr_ops",
        "photoshop", "nx_studio",
    }
    assert tools["image"].inputSchema["properties"]["action"]["enum"] == [
        "exif", "develop_params", "thumbnail", "histogram", "analyze", "sample_region",
        "detect_dust",
    ]
    assert set(tools["image"].inputSchema["properties"]) == {
        "action", "path", "size", "display", "source", "reference_path",
        "include_skin", "include_full_hist", "region", "min_contrast_drop", "max_spots",
    }
    xmp_actions = [
        "read", "list_params", "plan_check", "compile_recipe_ir", "export_recipe_ir",
        "get_preset", "compare_preset",
    ]
    xmp_fields = {
        "action", "path", "params", "group", "target_path", "recipe", "current_relative_wb",
            "develop_settings", "source_type", "source_context", "xmp_text",
            "allow_approximate_curve_domain",
        }
    if level != Level.READ:
        xmp_actions += ["diff", "patch", "restore"]
        xmp_fields |= {"backup_path", "confirmed"}
    if level == Level.FULL:
        xmp_fields.add("paths")
    assert tools["xmp"].inputSchema["properties"]["action"]["enum"] == xmp_actions
    assert set(tools["xmp"].inputSchema["properties"]) == xmp_fields
    assert tools["develop"].inputSchema["properties"]["action"]["enum"] == (
        ["status", "snapshot", "result", "selection", "export_preview"]
        + ([] if level == Level.READ else ["apply"])
    )
    actions = ["list_photos", "find_photo", "list_presets"]
    fields = {"action", "directory", "query", "limit", "offset"}
    if level != Level.READ:
        actions.append("reread")
        fields |= {"path", "dry_run", "confirmed_selected_path"}
    schema = tools["catalog"].inputSchema
    assert schema["properties"]["action"]["enum"] == actions
    assert set(schema["properties"]) == fields
    assert schema["required"] == ["action"]
    for field, minimum, maximum in (("limit", 1, 500), ("offset", 0, 10_000)):
        variants = schema["properties"][field]["anyOf"]
        assert {v["type"] for v in variants} == {"integer", "null"}
        integer = next(v for v in variants if v["type"] == "integer")
        assert integer["minimum"] == minimum
        assert integer["maximum"] == maximum
    for field in fields - {"action", "limit", "offset"}:
        kind = "boolean" if field == "dry_run" else "string"
        assert {v["type"] for v in schema["properties"][field]["anyOf"]} == {kind, "null"}
        assert schema["properties"][field]["default"] is None
    for name, tool in tools.items():
        writable = name in (
            "catalog", "xmp", "develop", "workbench", "mask", "lr_ops", "photoshop",
            "nx_studio",
        ) and level != Level.READ
        assert tool.annotations.readOnlyHint is not writable
        assert tool.annotations.destructiveHint is writable
        assert tool.annotations.idempotentHint is (
            name not in {"catalog", "workbench", "lr_ops", "photoshop", "nx_studio"}
            or level == Level.READ
        )
        assert tool.annotations.openWorldHint is False
        assert tool.inputSchema["additionalProperties"] is False
        assert "level" not in tool.inputSchema["properties"]
    assert set(tools["config"].inputSchema["properties"]) == {"action"}
    assert tools["config"].inputSchema["properties"]["action"]["const"] == "get"


def assert_m3_config(config, level, roots):
    enabled = level != Level.READ and bool(roots)
    assert config["milestone"] == "M5"
    assert config["version"] == "0.1.0"
    assert config["level"] == level.value
    assert config["level_locked_by_client"] is True
    assert config["transport"] == "stdio"
    assert config["allow_roots"] == [str(root.resolve()) for root in roots]
    assert config["writes_enabled"] is enabled
    assert config["batch_enabled"] is (level == Level.FULL and bool(roots))
    assert config["path_policy"] == ("allowed roots" if roots else "all local absolute paths")
    assert set(config["actions"]) == {
        "image", "xmp", "catalog", "config", "develop", "workbench", "mask", "lr_ops",
        "photoshop", "nx_studio",
    }
    assert config["actions"]["image"] == [
        "exif", "develop_params", "thumbnail", "histogram", "analyze", "sample_region",
        "detect_dust",
    ]
    assert config["actions"]["xmp"] == (
        [
            "read", "list_params", "plan_check", "compile_recipe_ir", "export_recipe_ir",
            "get_preset", "compare_preset",
        ]
        + ([] if level == Level.READ else ["diff", "patch", "restore"])
    )
    assert "model" not in config["actions"]
    assert config["actions"]["develop"] == (
        ["status", "snapshot", "result", "selection", "export_preview"]
        + ([] if level == Level.READ else ["apply"])
    )
    assert config["actions"]["workbench"] == (
        ["get", "diff", "result", "archives"] if level == Level.READ else
        ["start", "inspect", "edit", "version", "candidate", "replay",
         "resolve_inspect", "resolve", "archive_plan", "get", "diff", "result", "archives"]
    )
    assert config["actions"]["catalog"] == (
        ["list_photos", "find_photo", "list_presets"]
        + ([] if level == Level.READ else ["reread"])
    )
    assert config["actions"]["config"] == ["get"]
    assert config["reread"] == {
        "channel": "applescript", "default_dry_run": True, "permission_granted": enabled,
        "requires": ["macOS", "existing Lightroom process", "Accessibility permission",
                     "foreground and human-confirmed single original for actual dispatch"],
        "selection_verified": False, "completion_verified": False,
        "starts_or_activates_lightroom": False,
    }


def assert_m3_audit(data, level):
    """Validate raw intent/completion pairs, including context copied to workers."""
    assert data and all(row["level"] == level.value for row in data)
    assert all(datetime.fromisoformat(row["timestamp"]).tzinfo is not None for row in data)
    assert not any(row["event"] == "xmp/write" for row in data)
    calls = [row for row in data if row["event"] == "tools/call"]
    starts = [row for row in calls if row["status"] == "started"]
    assert starts
    assert len({row["request_id"] for row in starts}) == len(starts)
    assert len(calls) == 2 * len(starts)
    for start in starts:
        assert start["request_id"]
        group = [row for row in data if row.get("request_id") == start["request_id"]]
        assert group[0] == start
        completion = group[-1]
        assert completion["event"] == "tools/call"
        assert completion["status"] in ("ok", "error")
        assert completion["tool"] == start["tool"]
        assert completion["arguments"] == start["arguments"]
        assert completion["duration_ms"] >= 0
        assert sum(row["event"] == "tools/call" for row in group) == 2
        if completion["status"] == "error":
            assert completion["error_type"]
        for row in group[1:-1]:
            assert row["event"] == "catalog/reread"
            assert start["tool"] == "catalog"
            assert start["arguments"]["action"] == row["action"] == "reread"
            assert row["status"] == "dry_run"
            assert row["dry_run"] is True
            assert row["selection_verified"] is False
            assert row["completed"] is False
            assert completion["status"] == "ok"
    assert "base64" not in json.dumps(data)


def assert_rejection_audit(logs, level):
    data = catalog_records(logs)
    assert_m3_audit(data, level)
    assert [(row["event"], row["status"]) for row in data] == [
        ("tools/call", "started"), ("tools/call", "error"),
    ]
    assert request_id.get() is None
    return data


def _forbidden(*args, **kwargs):
    pytest.fail("Catalog contract tests must reject before the host channel or external process")


@pytest.fixture(autouse=True)
def offline_catalog(monkeypatch):
    channel = Mock(side_effect=_forbidden)
    monkeypatch.setattr("palantir_mcp.reread.run_channel", channel)
    guards = []
    for name in ("Popen", "run", "call", "check_call", "check_output"):
        guard = Mock(side_effect=_forbidden)
        monkeypatch.setattr(subprocess, name, guard)
        guards.append(guard)
    system = Mock(side_effect=_forbidden)
    monkeypatch.setattr(os, "system", system)
    guards.append(system)
    for name in ("patch", "restore", "backup", "commit"):
        guard = Mock(side_effect=_forbidden)
        monkeypatch.setattr(f"palantir_mcp.server.XmpWriter.{name}", guard)
        guards.append(guard)
    yield channel
    for guard in guards:
        guard.assert_not_called()


@pytest.fixture
def catalog_sample(tmp_path):
    root = tmp_path / "photos"
    root.mkdir()
    paths = {"photo": root / "sample.NEF", "other": root / "other.NEF",
             "jpeg": root / "sample.JPG", "outside": tmp_path / "outside.NEF"}
    for path in paths.values():
        path.write_bytes(b"synthetic photo, not a real original")
    sidecar = root / "sample.xmp"
    sidecar.write_text(
        '<x:xmpmeta xmlns:x="adobe:ns:meta/">'
        '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
        '<rdf:Description xmlns:c="http://ns.adobe.com/camera-raw-settings/1.0/" '
        'c:Exposure2012="0"/></rdf:RDF></x:xmpmeta>', encoding="utf-8",
    )
    return {"root": root, "sidecar": sidecar, **paths}


def sample_state(sample):
    return {key: (path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_ino)
            for key, path in sample.items() if path.is_file()}


@pytest.mark.anyio
@pytest.mark.parametrize("level", list(Level))
@pytest.mark.parametrize("allowed", [False, True])
async def test_m3_schema_config_and_startup_lock(settings, tmp_path, monkeypatch,
                                                offline_catalog, level, allowed):
    version = Mock(return_value="test-exiftool-version")
    monkeypatch.setattr("palantir_mcp.server.ExifTool.version", version)
    roots = (tmp_path,) if allowed else ()
    server = create_server(replace(settings, level=level, allow_roots=roots))
    assert_m3_tool_surface({tool.name: tool for tool in await server.list_tools()}, level)
    _, config = await server.call_tool("config", {"action": "get"})
    assert_m3_config(config, level, roots)
    assert config["exiftool_version"] == "test-exiftool-version"
    for arguments in (
        {"action": "set", "level": "full"}, {"action": "get", "level": "full"},
        {"action": "get", "allow_roots": [str(tmp_path)]},
        {"action": "get", "reread": {"permission_granted": True}},
    ):
        with pytest.raises(ValidationError):
            await server.call_tool("config", arguments)
    assert (await server.call_tool("config", {"action": "get"}))[1] == config
    offline_catalog.assert_not_called()
    assert_m3_audit(catalog_records(settings.log_dir), level)


def invalid_catalog_arguments(directory, path):
    listing = {"action": "list_photos", "directory": directory}
    finding = {"action": "find_photo", "directory": directory, "query": "sample"}
    reread = {"action": "reread", "path": path}
    cases = [
        ("missing-action", {}), ("unknown-action", {**listing, "action": "delete"}),
        ("action-case", {**listing, "action": "REREAD"}),
        ("missing-directory-list", {"action": "list_photos"}),
        ("missing-directory-find", {"action": "find_photo", "query": "sample"}),
        ("missing-query", {"action": "find_photo", "directory": directory}),
        ("list-query", {**listing, "query": "sample"}),
        ("missing-reread-path", {"action": "reread"}),
    ]
    for field, value in (("level", "full"), ("shell", "PRIVATE-INJECTED-COMMAND"),
                         ("output_path", path), ("paths", [path])):
        cases.append((f"extra-{field}", {**listing, field: value}))
    for label, arguments in (("list", listing), ("find", finding)):
        for field, value in (("path", path), ("dry_run", False),
                             ("confirmed_selected_path", path)):
            cases.append((f"{label}-cross-{field}", {**arguments, field: value}))
    for field, value in (("directory", directory), ("query", "sample"),
                         ("limit", 1), ("offset", 0)):
        cases.append((f"reread-cross-{field}", {**reread, field: value}))
    for field, values in (("limit", [True, False, 0, -1, 501, "1", 1.5]),
                          ("offset", [True, False, -1, 10_001, "0", 0.5])):
        for value in values:
            cases.append((f"{field}-{value!r}", {**listing, field: value}))
    for value in (0, 1, "false", [], {}):
        cases.append((f"dry-run-{value!r}", {**reread, "dry_run": value}))
    return cases


@pytest.mark.anyio
@pytest.mark.parametrize("level", list(Level))
@pytest.mark.parametrize("arguments", [
    pytest.param(arguments, id=label)
    for label, arguments in invalid_catalog_arguments("/not-opened/photos", "/not-opened/a.NEF")
])
async def test_invalid_catalog_arguments_rejected_before_services(
    settings, tmp_path, monkeypatch, offline_catalog, level, arguments,
):
    services = []
    for name in ("Catalog.scan", "Catalog.photo", "LightroomRereader.reread"):
        guard = Mock(side_effect=_forbidden)
        monkeypatch.setattr(f"palantir_mcp.server.{name}", guard)
        services.append(guard)
    server = create_server(replace(settings, level=level, allow_roots=(tmp_path,)))
    with pytest.raises(REJECTIONS):
        await server.call_tool("catalog", arguments)
    for guard in services:
        guard.assert_not_called()
    offline_catalog.assert_not_called()
    data = assert_rejection_audit(settings.log_dir, level)
    for key in ("level", "shell", "output_path"):
        assert key not in data[0]["arguments"]
    assert "PRIVATE-INJECTED-COMMAND" not in json.dumps(data)


@pytest.mark.anyio
@pytest.mark.parametrize("level,allowed", [
    (Level.READ, False), (Level.READ, True), (Level.PATCH, False), (Level.FULL, False),
])
@pytest.mark.parametrize("dry_run", [True, False])
async def test_reread_permission_gates_precede_photo_and_channel(
    settings, tmp_path, monkeypatch, offline_catalog, level, allowed, dry_run,
):
    inspect = Mock(side_effect=_forbidden)
    monkeypatch.setattr("palantir_mcp.server.Catalog.photo", inspect)
    server = create_server(replace(settings, level=level,
                                   allow_roots=(tmp_path,) if allowed else ()))
    path = str(tmp_path / "not-opened.NEF")
    arguments = {"action": "reread", "path": path, "dry_run": dry_run}
    if not dry_run:
        arguments["confirmed_selected_path"] = path
    with pytest.raises(REJECTIONS, match=None if level == Level.READ else "allow-root"):
        await server.call_tool("catalog", arguments)
    inspect.assert_not_called()
    offline_catalog.assert_not_called()
    assert_rejection_audit(settings.log_dir, level)


@pytest.mark.anyio
@pytest.mark.parametrize("level", [Level.PATCH, Level.FULL])
@pytest.mark.parametrize("mode", ["missing-confirm", "null-confirm", "dry-with-confirm"])
async def test_confirmation_gates_precede_photo_lookup(
    settings, tmp_path, monkeypatch, offline_catalog, level, mode,
):
    inspect = Mock(side_effect=_forbidden)
    monkeypatch.setattr("palantir_mcp.server.Catalog.photo", inspect)
    server = create_server(replace(settings, level=level, allow_roots=(tmp_path,)))
    path = str(tmp_path / "not-opened.NEF")
    arguments = {"action": "reread", "path": path, "dry_run": mode == "dry-with-confirm"}
    if mode != "missing-confirm":
        arguments["confirmed_selected_path"] = path if mode == "dry-with-confirm" else None
    with pytest.raises(ToolError, match="确认"):
        await server.call_tool("catalog", arguments)
    inspect.assert_not_called()
    offline_catalog.assert_not_called()
    assert_rejection_audit(settings.log_dir, level)


@pytest.mark.anyio
@pytest.mark.parametrize("level", [Level.PATCH, Level.FULL])
@pytest.mark.parametrize("case", [
    "empty-confirm", "relative-confirm", "wrong-confirm-type", "different-photo",
    "outside-confirm", "outside-photo", "non-raw", "xmp-target", "missing-photo",
    "missing-sidecar", "relative-photo", "empty-photo", "nul-photo", "malformed-sidecar",
])
async def test_actual_reread_invalid_targets_never_reach_channel(
    settings, catalog_sample, offline_catalog, level, case,
):
    sample = catalog_sample
    arguments = {"action": "reread", "path": str(sample["photo"]), "dry_run": False,
                 "confirmed_selected_path": str(sample["photo"])}
    expected = {
        "empty-confirm": "有效", "relative-confirm": "绝对", "wrong-confirm-type": None,
        "different-photo": "不一致", "outside-confirm": "范围", "outside-photo": "范围",
        "non-raw": "仅支持 NEF/CR3", "xmp-target": "文件类型", "missing-photo": "No such file",
        "missing-sidecar": "已有 XMP", "relative-photo": "绝对", "empty-photo": "有效",
        "nul-photo": "有效", "malformed-sidecar": None,
    }[case]
    if case in ("empty-confirm", "relative-confirm", "wrong-confirm-type"):
        arguments["confirmed_selected_path"] = {
            "empty-confirm": "", "relative-confirm": sample["photo"].name,
            "wrong-confirm-type": True,
        }[case]
    elif case in ("different-photo", "outside-confirm"):
        arguments["confirmed_selected_path"] = str(
            sample["other" if case == "different-photo" else "outside"]
        )
    elif case in ("outside-photo", "non-raw", "xmp-target", "missing-sidecar"):
        key = {"outside-photo": "outside", "non-raw": "jpeg", "xmp-target": "sidecar",
               "missing-sidecar": "other"}[case]
        arguments["path"] = arguments["confirmed_selected_path"] = str(sample[key])
    elif case == "missing-photo":
        arguments["path"] = str(sample["root"] / "absent.NEF")
    elif case in ("relative-photo", "empty-photo", "nul-photo"):
        arguments["path"] = {"relative-photo": "sample.NEF", "empty-photo": "",
                             "nul-photo": "/invalid\x00.NEF"}[case]
    elif case == "malformed-sidecar":
        sample["sidecar"].write_bytes(b"<broken>")
    before = sample_state(sample)
    server = create_server(replace(settings, level=level, allow_roots=(sample["root"],)))
    with pytest.raises(REJECTIONS, match=expected):
        await server.call_tool("catalog", arguments)
    offline_catalog.assert_not_called()
    assert sample_state(sample) == before
    assert not list(sample["root"].rglob("*.bak"))
    assert_rejection_audit(settings.log_dir, level)


@pytest.mark.anyio
@pytest.mark.parametrize("level", [Level.PATCH, Level.FULL])
@pytest.mark.parametrize("dry_arguments", [{}, {"dry_run": True}, {"dry_run": None}],
                         ids=["default", "explicit-true", "null-default"])
@pytest.mark.parametrize("sidecar_exists", [False, True])
@pytest.mark.parametrize("channel_result", [READY, {
    "status": "blocked", "reason": "not_running", "syntax_valid": True,
}], ids=["ready", "not-running"])
async def test_mock_dry_run_records_result_without_selection_or_write(
    settings, catalog_sample, monkeypatch, offline_catalog, level, dry_arguments,
    sidecar_exists, channel_result,
):
    sample = catalog_sample
    if not sidecar_exists:
        sample["sidecar"].unlink()  # Only the synthetic tmp_path fixture.
    before = sample_state(sample)
    guards = []
    for name in ("XmpWriter.locked", "XmpWriter.raw_params"):
        guard = Mock(side_effect=_forbidden)
        monkeypatch.setattr(f"palantir_mcp.server.{name}", guard)
        guards.append(guard)
    offline_catalog.side_effect = None
    offline_catalog.return_value = dict(channel_result)
    configured = replace(settings, level=level, allow_roots=(sample["root"],), timeout_seconds=0.5)
    server = create_server(configured)
    _, result = await server.call_tool("catalog", {
        "action": "reread", "path": str(sample["photo"]), **dry_arguments,
    })
    offline_catalog.assert_called_once_with(True, configured.timeout_seconds)
    for guard in guards:
        guard.assert_not_called()
    assert result["status"] == channel_result["status"]
    assert result["path"] == str(sample["photo"].resolve())
    assert result["sidecar"]["exists"] is sidecar_exists
    assert result["dry_run"] is True
    assert result["ready_to_trigger"] is (sidecar_exists and channel_result["status"] == "ready")
    assert result["selection_verified"] is False
    assert result["completed"] is False
    assert result["channel"] == "applescript"
    assert "path 未与宿主绑定" in result["warning"]
    assert "sidecar_revision" not in result
    assert sample_state(sample) == before
    assert not list(sample["root"].rglob(".palantir-backups"))
    data = catalog_records(settings.log_dir)
    assert_m3_audit(data, level)
    assert [(row["event"], row["status"]) for row in data] == [
        ("tools/call", "started"), ("catalog/reread", "dry_run"), ("tools/call", "ok"),
    ]
    assert data[1] == {"timestamp": data[1]["timestamp"], "event": "catalog/reread",
                       "action": "reread", "request_id": data[0]["request_id"],
                       "level": level.value, **result, "status": "dry_run"}
    assert request_id.get() is None


@pytest.mark.anyio
async def test_reread_intent_audit_failure_prevents_all_access(
    settings, tmp_path, monkeypatch, offline_catalog,
):
    server = create_server(replace(settings, level=Level.PATCH, allow_roots=(tmp_path,)))
    monkeypatch.setattr(server.audit, "append", Mock(side_effect=OSError("audit unavailable")))
    inspect = Mock(side_effect=_forbidden)
    monkeypatch.setattr("palantir_mcp.server.Catalog.photo", inspect)
    path = str(tmp_path / "must-not-open.NEF")
    with pytest.raises(OSError, match="audit unavailable"):
        await server.call_tool("catalog", {"action": "reread", "path": path, "dry_run": False,
                                           "confirmed_selected_path": path})
    inspect.assert_not_called()
    offline_catalog.assert_not_called()
    assert catalog_records(settings.log_dir) == []
    assert request_id.get() is None
