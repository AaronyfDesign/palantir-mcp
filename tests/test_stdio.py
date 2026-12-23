import base64
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from contextlib import asynccontextmanager, contextmanager
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape, quoteattr

import anyio
import httpx
import pytest
import uvicorn
from conftest import PROJECT
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from PIL import Image
from test_params import A_RANGES, B_NAMES, B_TARGET, C_RANGES, LUA_RANGES
from test_server import (
    B_XML_NS,
    P7B_INSTANCE,
    P7B_PHOTO_SUFFIXES,
    P8_GROUPS,
    P8_RELATIVE_NAMES,
    P8_TARGETS,
    assert_m2_tool_surface,
    m2_invalid_batch_arguments,
    m2_invalid_xmp_arguments,
    p7a_assert_schema,
    p7a_call,
    p7a_invalid_envelopes,
    p7a_requests,
    p7a_tree_snapshot,
    p7a_xmp_tree,
    p7b_assert_preview,
    p7b_assert_schema,
    p7b_assert_selection,
    p7b_invalid_arguments,
    p7b_photos,
    p7b_preview,
    p7b_selection,
    p8_assert_list_params,
    p8_assert_parameter_schemas,
    p8_invalid_targets,
    p8_write_arguments,
    records,
)

from palantir_mcp import bridge as bridge_module
from palantir_mcp.settings import Level, Settings


@pytest.mark.anyio
@pytest.mark.integration
@pytest.mark.stdio
async def test_real_stdio_client_all_read_actions(local_fixtures, tmp_path):
    logs = tmp_path / "audit"
    parameters = StdioServerParameters(
        command=sys.executable,
        args=[
            "-m",
            "palantir_mcp.server",
            "--level",
            "read",
            "--exiftool",
            local_fixtures["exiftool"],
            "--log-dir",
            str(logs),
            "--allow-root",
            str(local_fixtures["root"]),
        ],
    )
    with anyio.fail_after(60):
        async with stdio_client(parameters) as (reader, writer):
            async with ClientSession(reader, writer) as client:
                initialized = await client.initialize()
                assert initialized.serverInfo.name == "palantir-mcp"
                tools = await client.list_tools()
                assert {tool.name for tool in tools.tools} == {
                    "image", "xmp", "catalog", "config",
                    "develop", "workbench", "mask", "lr_ops", "photoshop", "nx_studio",
                }
                assert_m2_tool_surface({tool.name: tool for tool in tools.tools}, Level.READ)
                exif = await client.call_tool(
                    "image",
                    {
                        "action": "exif",
                        "path": str(local_fixtures["nef"]),
                    },
                )
                assert not exif.isError
                assert exif.structuredContent["metadata"]["ExifIFD:ISO"] == 200
                xmp = await client.call_tool(
                    "xmp",
                    {
                        "action": "read",
                        "path": str(local_fixtures["preset"]),
                    },
                )
                assert not xmp.isError
                assert xmp.structuredContent["descriptions"]
                develop = await client.call_tool(
                    "image",
                    {
                        "action": "develop_params",
                        "path": str(local_fixtures["preset"]),
                    },
                )
                assert not develop.isError
                assert develop.structuredContent["params"]["Highlights2012"] == "-10"
                params = await client.call_tool("xmp", {"action": "list_params"})
                assert len(params.structuredContent["parameters"]) == 111
                config = await client.call_tool("config", {"action": "get"})
                assert config.structuredContent["version"] == "0.1.0"
                assert config.structuredContent["milestone"] == "M5"
                assert config.structuredContent["transport"] == "stdio"
                assert config.structuredContent["actions"] == {
                    "image": [
                        "exif", "develop_params", "thumbnail", "histogram", "analyze",
                        "sample_region", "detect_dust",
                    ],
                    "xmp": [
                        "read", "list_params", "plan_check", "compile_recipe_ir",
                        "export_recipe_ir", "get_preset", "compare_preset",
                    ],
                    "catalog": ["list_photos", "find_photo", "list_presets"],
                    "config": ["get"],
                    "develop": ["status", "snapshot", "result", "selection", "export_preview"],
                    "workbench": ["get", "diff", "result", "archives"],
                    "mask": ["inspect", "result", "guide"],
                    "lr_ops": ["preset_list", "vc_list"],
                    "photoshop": [
                        "status", "doc_info", "layer_tree", "history_list",
                        "selection_info", "export_preview", "result",
                    ],
                    "nx_studio": [
                        "status", "list_params", "selection", "snapshot",
                        "export_preview", "result",
                    ],
                }
                assert config.structuredContent["level"] == "read"
                assert not config.structuredContent["writes_enabled"]
                result = await client.call_tool(
                    "image",
                    {
                        "action": "thumbnail",
                        "path": str(local_fixtures["nef"]),
                        "size": 640,
                        "display": True,
                    },
                )
                assert not result.isError
                visual = next(block for block in result.content if block.type == "image")
                assert visual.data == result.structuredContent["base64"]
                with Image.open(BytesIO(base64.b64decode(visual.data, validate=True))) as image:
                    image.load()
                    assert image.size == (640, 427)
                    assert image.format == "JPEG"
                for tool, args in [
                    ("xmp", {"action": "patch"}),
                    ("config", {"action": "get", "level": "full"}),
                    ("image", {"action": "exif", "path": "/outside.nef"}),
                ]:
                    denied = await client.call_tool(tool, args)
                    assert denied.isError
    data = records(logs)
    completions = [r for r in data if r["event"] == "tools/call" and r["status"] != "started"]
    assert len(completions) == 9
    assert sum(r["status"] == "ok" for r in completions) == 6
    assert sum(r["status"] == "error" for r in completions) == 3
    assert "base64" not in json.dumps(data)
    # Opt-in delivery artifact: real protocol audit, append-only, paths redacted.
    if os.environ.get("PALANTIR_RECORD_ACCEPTANCE") == "1":
        destination = PROJECT / "logs/m1-acceptance.jsonl"
        destination.parent.mkdir(exist_ok=True)
        with destination.open("a", encoding="utf-8") as stream:
            for record in data:
                text = json.dumps(record, ensure_ascii=False)
                text = text.replace(str(local_fixtures["root"]), "${FIXTURE_ROOT}")
                stream.write(text + "\n")


# These ten absolute targets exist in local_fixtures["preset"]. Temperature and
# Texture are absent; do not invent defaults or treat Tint alone as a safe WB pair.
M2_TARGETS = {
    "Exposure2012": 0.75,
    "Contrast2012": 12,
    "Highlights2012": -25,
    "Shadows2012": 23,
    "Whites2012": 14,
    "Blacks2012": -12,
    "Clarity2012": 9,
    "Sharpness": 45,
    "Vibrance": 17,
    "Saturation": -6,
}
CRS_NAMESPACE = "http://ns.adobe.com/camera-raw-settings/1.0/"


@asynccontextmanager
async def m2_client(local_fixtures, logs, level, roots=()):
    args = ["-m", "palantir_mcp.server", "--level", level.value,
            "--exiftool", local_fixtures["exiftool"], "--log-dir", str(logs)]
    for root in roots:
        args.extend(["--allow-root", str(root)])
    parameters = StdioServerParameters(command=sys.executable, args=args)
    with anyio.fail_after(90):
        async with stdio_client(parameters) as streams:
            async with ClientSession(*streams) as client:
                initialized = await client.initialize()
                assert initialized.serverInfo.name == "palantir-mcp"
                tools = await client.list_tools()
                assert_m2_tool_surface({tool.name: tool for tool in tools.tools}, level)
                yield client


async def m2_call(client, tool, arguments):
    result = await client.call_tool(tool, arguments)
    assert not result.isError, result.content
    assert result.structuredContent is not None
    return result.structuredContent


async def m2_read_params(client, path):
    document = await m2_call(client, "xmp", {"action": "read", "path": str(path)})
    prefix = f"{{{CRS_NAMESPACE}}}"
    properties = [prop for description in document["descriptions"]
                  for prop in description["properties"] if prop["name"].startswith(prefix)]
    raw = {prop["name"][len(prefix):]: prop["value"] for prop in properties}
    assert len(raw) == len(properties), "duplicate CRS fields must not disappear in a dict"
    developed = await m2_call(client, "image", {"action": "develop_params", "path": str(path)})
    assert developed["params"] == raw
    assert developed["namespace"] == CRS_NAMESPACE
    assert document["path"] == developed["path"] == str(path.resolve())
    return raw


def assert_m2_audit(data, level):
    assert data and all(row["level"] == level.value for row in data)
    calls = [row for row in data if row["event"] == "tools/call"]
    starts = [row for row in calls if row["status"] == "started"]
    assert starts
    assert len({row["request_id"] for row in starts}) == len(starts)
    for start in starts:
        request = start["request_id"]
        assert request
        group = [row for row in data if row.get("request_id") == request]
        assert group[0] == start
        assert group[-1]["event"] == "tools/call"
        assert group[-1]["status"] in ("ok", "error")
        assert len([row for row in group if row["event"] == "tools/call"]) == 2
        assert group[-1]["tool"] == start["tool"]
        assert group[-1]["arguments"] == start["arguments"]
        if group[-1]["status"] == "error":
            assert group[-1]["error_type"]
    assert len(calls) == 2 * len(starts)
    for row in data:
        if row["event"] != "xmp/write":
            continue
        start = next(s for s in starts if s["request_id"] == row["request_id"])
        assert start["tool"] == "xmp"
        assert start["arguments"]["action"] == row["action"]
        paths = start["arguments"].get("paths", [start["arguments"].get("path")])
        assert row["path"] in paths
        if row["status"] == "failed":
            assert isinstance(row["error_type"], str) and row["error_type"]
            continue  # Rejection may precede reading a snapshot or creating a backup.
        assert isinstance(row["before"], dict)
        assert isinstance(row["after"], dict)
        assert row["parameter_source"]
        assert "backup_path" in row
        if row["status"] == "noop":
            assert row["changed"] is False
            assert row["backup_path"] is None
            assert row["before_revision"] == row["after_revision"]
        else:
            assert row["status"] in ("prepared", "committed")
            assert row["changed"] is True
            assert Path(row["backup_path"]).is_file()
        if row["status"] == "committed":
            prepared = next(p for p in data if p["event"] == "xmp/write"
                            and p["request_id"] == row["request_id"]
                            and p["path"] == row["path"] and p["status"] == "prepared")
            for key in ("before", "after", "backup_path", "parameter_source",
                        "before_revision", "after_revision"):
                assert prepared[key] == row[key]


def record_m2_acceptance(logs, local_fixtures, tmp_path, level):
    """Only validated real stdio audit rows; never touch the M1 delivery artifact."""
    data = records(logs)
    assert_m2_audit(data, level)
    if os.environ.get("PALANTIR_RECORD_M2_ACCEPTANCE") != "1":
        return
    # Redact values before JSON serialization, including escaped path characters.
    replacements = [(str(root), marker) for root, marker in (
        (tmp_path, "${M2_TEMP_ROOT}"), (tmp_path.resolve(), "${M2_TEMP_ROOT}"),
        (local_fixtures["root"], "${FIXTURE_ROOT}"),
        (local_fixtures["root"].resolve(), "${FIXTURE_ROOT}"),
    )]

    def redact(value):
        if isinstance(value, str):
            for root, marker in sorted(replacements, key=lambda item: len(item[0]), reverse=True):
                value = value.replace(root, marker)
            return value
        if isinstance(value, list):
            return [redact(item) for item in value]
        if isinstance(value, dict):
            return {key: redact(item) for key, item in value.items()}
        return value

    destination = PROJECT / "logs/m2-acceptance.jsonl"
    destination.parent.mkdir(exist_ok=True)
    prefix = destination.read_bytes() if destination.exists() else b""
    with destination.open("a", encoding="utf-8") as stream:
        for row in data:
            stream.write(json.dumps(redact(row), ensure_ascii=False, allow_nan=False) + "\n")
    assert destination.read_bytes().startswith(prefix)


@pytest.mark.anyio
@pytest.mark.integration
@pytest.mark.stdio
@pytest.mark.parametrize("level", list(Level))
@pytest.mark.parametrize("allowed", [False, True])
async def test_m2_stdio_startup_schema_config_and_permission_gates(
    local_fixtures, tmp_path, level, allowed,
):
    logs = tmp_path / "audit"
    target = tmp_path / "preset.xmp"
    shutil.copy2(local_fixtures["preset"], target)
    original = target.read_bytes()
    roots = (tmp_path,) if allowed else ()
    async with m2_client(local_fixtures, logs, level, roots) as client:
        config = await m2_call(client, "config", {"action": "get"})
        assert config["level"] == level.value
        assert config["milestone"] == "M5"
        assert config["version"] == "0.1.0"
        assert config["transport"] == "stdio"
        assert config["actions"] == {
            "image": [
                "exif", "develop_params", "thumbnail", "histogram", "analyze", "sample_region",
                "detect_dust",
            ],
            "xmp": [
                "read", "list_params", "plan_check", "compile_recipe_ir", "export_recipe_ir",
                "get_preset", "compare_preset",
            ]
            + ([] if level == Level.READ else ["diff", "patch", "restore"]),
            "catalog": ["list_photos", "find_photo", "list_presets"]
            + ([] if level == Level.READ else ["reread"]),
            "config": ["get"],
            "develop": ["status", "snapshot", "result", "selection", "export_preview"]
            + ([] if level == Level.READ else ["apply"]),
            "workbench": (["get", "diff", "result", "archives"] if level == Level.READ else
                          ["start", "inspect", "edit", "version", "candidate", "replay",
                           "resolve_inspect", "resolve", "archive_plan",
                           "get", "diff", "result", "archives"]),
            "mask": ["inspect", "result", "guide"]
            + ([] if level == Level.READ else ["create", "update", "xmp"]),
            "lr_ops": (["preset_list", "vc_list"] if level == Level.READ else [
                "preset_list", "vc_list", "crop_apply", "profile_apply", "preset_apply",
                "metadata_set", "export_image", "mask_edit", "mask_delete", "mask_geom_create",
                "wb_preset", "auto_tone", "reset_develop", "rotate_flip", "upright_apply",
                "panel_toggle", "hdr_apply", "vc_rename", "sync_settings", "result",
            ]),
            "photoshop": [
                "status", "doc_info", "layer_tree", "history_list",
                "selection_info", "export_preview", "result",
            ] + ([] if level == Level.READ else [
                "adjustment_create", "adjustment_update", "layer_to_smart_object",
                "acr_filter_apply", "layer_manage", "selection_op", "mask_op",
                "canvas_transform", "history_snapshot", "spot_heal_spots", "export_document",
            ]),
            "nx_studio": [
                "status", "list_params", "selection", "snapshot",
                "export_preview", "result",
            ] + ([] if level == Level.READ else ["apply", "revert_last"]),
        }
        assert config["level_locked_by_client"] is True
        assert config["writes_enabled"] is (allowed and level != Level.READ)
        assert config["batch_enabled"] is (allowed and level == Level.FULL)
        assert config["allow_roots"] == [str(root.resolve()) for root in roots]
        params = await m2_call(client, "xmp", {"action": "list_params"})
        assert len(params["parameters"]) == 111
        assert params["writes_enabled"] is config["writes_enabled"]
        assert params["semantics"]["values"] == "absolute targets, not deltas"
        assert (await m2_read_params(client, target))["Highlights2012"] == "-10"
        if not allowed:
            await m2_call(client, "xmp", {"action": "read", "path": str(local_fixtures["preset"])})
        for tool, action in (("image", "develop_params"), ("xmp", "read"), ("config", "get")):
            arguments = {"action": action, "level": "full"}
            if tool != "config":
                arguments["path"] = str(target)
            assert (await client.call_tool(tool, arguments)).isError
        for arguments in ({"action": "set", "level": "full"},
                          {"action": "get", "writes_enabled": True},
                          {"action": "get", "allow_roots": [str(tmp_path)]}):
            assert (await client.call_tool("config", arguments)).isError
        patch = {"action": "patch", "path": str(target), "params": M2_TARGETS}
        if level == Level.READ:
            denied_arguments = [patch, {**patch, "action": "diff"},
                                {"action": "restore", "path": str(target),
                                 "backup_path": str(tmp_path / "explicit.bak")}]
            denied_arguments += [{"action": "read", "path": str(target), field: value}
                                 for field, value in (("params", {}), ("paths", [str(target)]),
                                                      ("backup_path", "explicit.bak"))]
            for arguments in denied_arguments:
                assert (await client.call_tool("xmp", arguments)).isError
        else:
            diff = await m2_call(client, "xmp", {**patch, "action": "diff"})
            assert diff["target"] == M2_TARGETS
            if not allowed:
                for arguments in (patch, {"action": "restore", "path": str(target),
                                          "backup_path": str(tmp_path / "explicit.bak")}):
                    denied = await client.call_tool("xmp", arguments)
                    assert denied.isError
                    assert "allow-root" in str(denied.content)
            if level == Level.PATCH:
                assert (await client.call_tool("xmp", {
                    "action": "patch", "paths": [str(target)], "params": M2_TARGETS,
                })).isError
            elif not allowed:
                batch = await m2_call(client, "xmp", {
                    "action": "patch", "paths": [str(target)], "params": M2_TARGETS,
                })
                assert (batch["succeeded"], batch["failed"]) == (0, 1)
                assert batch["results"][0]["status"] == "error"
                assert "allow-root" in batch["results"][0]["error"]
        assert await m2_call(client, "config", {"action": "get"}) == config
    assert target.read_bytes() == original
    assert not list(tmp_path.rglob(".palantir-backups"))
    data = records(logs)
    writes = [row for row in data if row["event"] == "xmp/write"]
    if level == Level.FULL and not allowed:
        assert [(row["path"], row["status"]) for row in writes] == [(str(target), "failed")]
        start = next(row for row in data if row["event"] == "tools/call"
                     and row["status"] == "started"
                     and row["request_id"] == writes[0]["request_id"])
        assert start["arguments"]["paths"] == [str(target)]
    else:
        assert not writes
    record_m2_acceptance(logs, local_fixtures, tmp_path, level)


@pytest.mark.anyio
@pytest.mark.integration
@pytest.mark.stdio
@pytest.mark.parametrize("level", [Level.PATCH, Level.FULL])
async def test_m2_stdio_patch_ten_existing_params_readback_and_restore(
    local_fixtures, tmp_path, level,
):
    logs = tmp_path / "audit"
    target = tmp_path / "preset.xmp"
    shutil.copy2(local_fixtures["preset"], target)
    original = target.read_bytes()
    expected = {name: str(value) for name, value in M2_TARGETS.items()}
    patch_args = {"action": "patch", "path": str(target), "params": M2_TARGETS}
    async with m2_client(local_fixtures, logs, level, (tmp_path,)) as client:
        before = await m2_read_params(client, target)
        assert set(M2_TARGETS) <= before.keys()
        assert all(float(before[name]) != value for name, value in M2_TARGETS.items())
        diff = await m2_call(client, "xmp", {**patch_args, "action": "diff"})
        assert diff["current"] == {name: float(before[name]) for name in M2_TARGETS}
        assert diff["target"] == M2_TARGETS
        assert diff["before"] == {name: before[name] for name in M2_TARGETS}
        assert diff["after"] == expected
        assert diff["changed"] is True
        assert len(diff["changes"]) == 10
        assert all(change["source"] == "request.params" for change in diff["changes"])
        assert target.read_bytes() == original
        assert not list(tmp_path.rglob(".palantir-backups"))
        patched = await m2_call(client, "xmp", patch_args)
        for key in ("before", "after", "current", "target", "changes", "parameter_source"):
            assert patched[key] == diff[key]
        backup = Path(patched["backup_path"])
        assert backup.is_relative_to(tmp_path)
        assert backup.read_bytes() == original
        assert backup.stat().st_mode & 0o777 == 0o600
        updated = target.read_bytes()
        assert updated != original
        assert patched["before_revision"] == sha256(original).hexdigest()
        assert patched["after_revision"] == sha256(updated).hexdigest()
        assert await m2_read_params(client, target) == {**before, **expected}
        independent = subprocess.run(
            [local_fixtures["exiftool"], "-config", "", "-s", "-j", "-n", str(target)],
            capture_output=True, text=True, timeout=30, check=True,
        )
        metadata = {key.replace(" ", ""): value for key, value
                    in json.loads(independent.stdout)[0].items()}
        assert {name: float(metadata[name]) for name in M2_TARGETS} == M2_TARGETS
        same = await m2_call(client, "xmp", patch_args)
        assert same["changed"] is False
        assert same["backup_path"] is None
        assert target.read_bytes() == updated
        assert list(tmp_path.rglob("*.bak")) == [backup]
        same_diff = await m2_call(client, "xmp", {**patch_args, "action": "diff"})
        assert same_diff["changed"] is False
        assert same_diff["changes"] == []
        restore_args = {"action": "restore", "path": str(target), "backup_path": str(backup)}
        restored = await m2_call(client, "xmp", restore_args)
        assert restored["changed"] is True
        assert restored["restored_from"] == str(backup)
        assert {name: restored["before"][name] for name in M2_TARGETS} == expected
        assert {name: restored["after"][name] for name in M2_TARGETS} == diff["before"]
        assert restored["before_revision"] == patched["after_revision"]
        assert restored["after_revision"] == patched["before_revision"]
        assert Path(restored["backup_path"]).read_bytes() == updated
        assert target.read_bytes() == original
        assert await m2_read_params(client, target) == before
        backups = set(tmp_path.rglob("*.bak"))
        noop = await m2_call(client, "xmp", restore_args)
        assert noop["changed"] is False
        assert noop["backup_path"] is None
        assert target.read_bytes() == original
        assert set(tmp_path.rglob("*.bak")) == backups
        assert backup.read_bytes() == original
    assert local_fixtures["preset"].read_bytes() == original
    data = records(logs)
    writes = [row for row in data if row["event"] == "xmp/write"]
    assert [(row["action"], row["status"]) for row in writes] == [
        ("patch", "prepared"), ("patch", "committed"), ("patch", "noop"),
        ("restore", "prepared"), ("restore", "committed"), ("restore", "noop"),
    ]
    for action, result in (("patch", patched), ("restore", restored)):
        row = next(row for row in writes
                   if row["action"] == action and row["status"] == "committed")
        for key in ("before", "after", "backup_path", "parameter_source"):
            assert row[key] == result[key]
        start = next(candidate for candidate in data
                     if candidate.get("request_id") == row["request_id"]
                     and candidate["event"] == "tools/call" and candidate["status"] == "started")
        if action == "patch":
            assert start["arguments"]["params"] == M2_TARGETS
        else:
            assert start["arguments"]["backup_path"] == str(backup)
    record_m2_acceptance(logs, local_fixtures, tmp_path, level)


@pytest.mark.anyio
@pytest.mark.integration
@pytest.mark.stdio
@pytest.mark.parametrize("level", [Level.PATCH, Level.FULL])
async def test_m2_stdio_invalid_action_arguments_leave_sample_unchanged(
    local_fixtures, tmp_path, level,
):
    logs = tmp_path / "audit"
    target = tmp_path / "preset.xmp"
    shutil.copy2(local_fixtures["preset"], target)
    original = target.read_bytes()
    invalid = [*m2_invalid_xmp_arguments(str(target), str(tmp_path / "explicit.bak")),
               *m2_invalid_batch_arguments(str(target), str(tmp_path / "explicit.bak"))]
    async with m2_client(local_fixtures, logs, level, (tmp_path,)) as client:
        for arguments in invalid:
            denied = await client.call_tool("xmp", arguments)
            assert denied.isError, arguments
            assert target.read_bytes() == original
    data = records(logs)
    assert len([row for row in data if row["status"] == "error"]) == len(invalid)
    assert not any(row["event"] == "xmp/write" for row in data)
    assert not list(tmp_path.rglob(".palantir-backups"))
    record_m2_acceptance(logs, local_fixtures, tmp_path, level)


@pytest.mark.anyio
@pytest.mark.integration
@pytest.mark.stdio
async def test_m2_stdio_full_batch_mixed_results_continue_per_file(local_fixtures, tmp_path):
    logs = tmp_path / "audit"
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    first, last = allowed / "first.xmp", allowed / "last.xmp"
    outside = tmp_path / "outside.xmp"
    for target in (first, last, outside):
        shutil.copy2(local_fixtures["preset"], target)
    original = first.read_bytes()
    missing = allowed / "missing.xmp"
    malformed = allowed / "malformed.xmp"
    malformed.write_bytes(b"<not-valid-xmp>")
    targets = [first, missing, outside, malformed, last]
    async with m2_client(local_fixtures, logs, Level.FULL, (allowed,)) as client:
        batch = await m2_call(client, "xmp", {
            "action": "patch", "paths": [str(path) for path in targets], "params": M2_TARGETS,
        })
        assert (batch["succeeded"], batch["failed"]) == (2, 3)
        assert [row["path"] for row in batch["results"]] == [str(path) for path in targets]
        assert [row["status"] for row in batch["results"]] == [
            "ok", "error", "error", "error", "ok",
        ]
        for row in batch["results"]:
            if row["status"] == "error":
                assert row["error"]
                assert not row.get("backup_path")
        successful = [row for row in batch["results"] if row["status"] == "ok"]
        for row in successful:
            assert row["target"] == M2_TARGETS
            assert Path(row["backup_path"]).read_bytes() == original
            actual = await m2_read_params(client, Path(row["path"]))
            assert {name: float(actual[name]) for name in M2_TARGETS} == M2_TARGETS
        assert first.read_bytes() != original
        assert last.read_bytes() != original
        assert outside.read_bytes() == original
        assert not missing.exists()
        assert malformed.read_bytes() == b"<not-valid-xmp>"
        assert len(list(tmp_path.rglob("*.bak"))) == 2
        for row in successful:
            await m2_call(client, "xmp", {"action": "restore", "path": row["path"],
                                         "backup_path": row["backup_path"]})
    assert first.read_bytes() == last.read_bytes() == original
    assert local_fixtures["preset"].read_bytes() == original
    data = records(logs)
    batch_call = next(row for row in data if row["event"] == "tools/call"
                      and row["status"] == "started" and row["arguments"].get("paths"))
    group = [row for row in data if row.get("request_id") == batch_call["request_id"]]
    assert group[-1]["status"] == "ok"  # Partial failures are per-item, not a failed RPC.
    writes = [row for row in group if row["event"] == "xmp/write"]
    assert [(row["path"], row["status"]) for row in writes] == [
        (str(first), "prepared"), (str(first), "committed"),
        (str(missing), "failed"), (str(outside), "failed"), (str(malformed), "failed"),
        (str(last), "prepared"), (str(last), "committed"),
    ]
    assert all(row["after"] == {name: str(value) for name, value in M2_TARGETS.items()}
               for row in writes if row["status"] != "failed")
    record_m2_acceptance(logs, local_fixtures, tmp_path, Level.FULL)


@pytest.mark.anyio
@pytest.mark.integration
@pytest.mark.stdio
@pytest.mark.parametrize("count", [1, 100])
async def test_m2_stdio_full_batch_accepts_inclusive_size_limits(local_fixtures, tmp_path, count):
    logs = tmp_path / "audit"
    target = tmp_path / "preset.xmp"
    shutil.copy2(local_fixtures["preset"], target)
    original = target.read_bytes()
    # Repeated targets expose sequential semantics: one commit followed by no-ops.
    async with m2_client(local_fixtures, logs, Level.FULL, (tmp_path,)) as client:
        batch = await m2_call(client, "xmp", {
            "action": "patch", "paths": [str(target)] * count, "params": M2_TARGETS,
        })
        assert (batch["succeeded"], batch["failed"]) == (count, 0)
        assert len(batch["results"]) == count
        assert all(row["status"] == "ok" and row["path"] == str(target)
                   for row in batch["results"])
        assert [row["changed"] for row in batch["results"]] == [True] + [False] * (count - 1)
        backup = batch["results"][0]["backup_path"]
        assert Path(backup).read_bytes() == original
        assert all(row["backup_path"] is None for row in batch["results"][1:])
        await m2_call(client, "xmp", {
            "action": "restore", "path": str(target), "backup_path": backup,
        })
    assert target.read_bytes() == original
    record_m2_acceptance(logs, local_fixtures, tmp_path, Level.FULL)


@pytest.mark.anyio
@pytest.mark.stdio
@pytest.mark.parametrize("level", [Level.READ, Level.PATCH])
async def test_p6_offline_stdio_histogram_groups_plan_check(tmp_path, level):
    from test_images import assert_histogram_counts
    from test_params import B_LINEAR

    photo = tmp_path / "synthetic.jpg"
    Image.new("RGB", (32, 16), (127, 127, 127)).save(photo, "JPEG", quality=100)
    sidecar = photo.with_suffix(".jpg.xmp")
    sidecar.write_text(
        f'<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" '
        f'xmlns:c="{CRS_NAMESPACE}"><rdf:Description c:Exposure2012="0" '
        'c:Temperature="5500" c:Tint="10" c:IncrementalTint="0"/></rdf:RDF>')
    original = {path.name: (path.read_bytes(), path.stat().st_mtime_ns)
                for path in (photo, sidecar)}
    logs = tmp_path / "audit"
    parameters = StdioServerParameters(
        command=sys.executable,
        args=["-B", "-m", "palantir_mcp.server", "--level", level.value,
              "--log-dir", str(logs), "--exiftool", str(tmp_path / "no-exiftool"),
              "--no-auto-reread"],
        env={"PYTHONPATH": str(PROJECT / "src"), "PYTHONDONTWRITEBYTECODE": "1",
             "HOME": str(tmp_path)},
        cwd=str(PROJECT),
    )
    with anyio.fail_after(90):
        async with stdio_client(parameters) as streams:
            async with ClientSession(*streams) as client:
                await client.initialize()
                tools = {tool.name: tool for tool in (await client.list_tools()).tools}
                assert_m2_tool_surface(tools, level)
                result = await client.call_tool(
                    "image", {"action": "histogram", "path": str(photo)})
                assert not result.isError
                assert_histogram_counts(result.structuredContent)
                assert result.structuredContent["luma_stats"]["mean"] == 127
                assert all(block.type == "text" for block in result.content)
                for extra in ({"display": True}, {"size": 0}, {"size": 4097}, {"size": True}):
                    assert (await client.call_tool("image", {
                        "action": "histogram", "path": str(photo), **extra})).isError
                for group in P8_GROUPS:
                    grouped = await m2_call(
                        client, "xmp", {"action": "list_params", "group": group})
                    p8_assert_list_params(grouped, group)
                    assert not grouped["writes_enabled"]
                assert (await client.call_tool(
                    "xmp", {"action": "list_params", "group": "bad"})).isError
                audit_before = {path.name: path.read_bytes() for path in logs.iterdir()}
                targets = {name: minimum
                           for name, minimum, _, _ in LUA_RANGES + A_RANGES + C_RANGES}
                targets.update({name: list(B_LINEAR) for name in B_NAMES})
                checked = await m2_call(client, "xmp", {"action": "plan_check", "params": targets})
                assert checked["ok"] and checked["read_only"] and not checked["writes_performed"]
                assert checked["needs_batching"] and checked["max_plan_items"] == 64
                assert [len(batch) for batch in checked["batches"]] == [64, 51]
                assert checked["requires_human_confirmation"]
                assert len(checked["confirmation_reasons"]) == 4
                bad = await m2_call(client, "xmp", {"action": "plan_check", "params": {
                    "Exposure2012": 1, "Contrast2012": True, "Highlights2012": 101,
                    "Shadows2012": .5, B_NAMES[0]: [0, 0, 255], "WhiteBalance": "Custom",
                    "ToneCurveName2012": "Custom", "unknown": 1}})
                assert not bad["ok"] and [p["param"] for p in bad["valid"]] == ["Exposure2012"]
                assert len(bad["rejected"]) == 7
                current = await m2_call(client, "xmp", {"action": "plan_check", "path": str(photo),
                    "params": {"Exposure2012": 1, "Temp": 6000, "Tint": 10}})
                assert not current["ok"]
                assert current["valid"] == [{"param": "Exposure2012", "group": "basic",
                    "kind": "scalar", "target": 1, "current": 0, "changed": True}]
                assert [p["param"] for p in current["rejected"]] == ["Temp", "Tint"]
                for extra in ({"backup_path": "bad"}, {"paths": []}, {"confirmed": True}):
                    assert (await client.call_tool("xmp", {
                        "action": "plan_check", "params": targets, **extra})).isError
                assert {path.name: path.read_bytes() for path in logs.iterdir()} == audit_before
                if level == Level.READ:
                    for args in ({"action": "patch", "path": str(sidecar), "params": targets},
                                 {"action": "restore", "path": str(sidecar), "backup_path": "bad"}):
                        assert (await client.call_tool("xmp", args)).isError
    assert {path.name: (path.read_bytes(), path.stat().st_mtime_ns)
            for path in (photo, sidecar)} == original
    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "audit", "synthetic.jpg", "synthetic.jpg.xmp"]


@asynccontextmanager
async def p7a_client(env, level, logs, roots=()):
    args = ["-B", "-m", "palantir_mcp.server", "--level", level.value,
            "--log-dir", str(logs), "--exiftool", str(env.base / "no-exiftool"),
            "--no-auto-reread"]
    for root in roots:
        args.extend(["--allow-root", str(root)])
    # Reserve a non-listening loopback endpoint: a validation regression must not
    # reach the user's real Lightroom Bridge, even before it fails this test.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as blocked_bridge:
        blocked_bridge.bind(("127.0.0.1", 0))
        port = blocked_bridge.getsockname()[1]
        assert port != 8766
        args.extend(["--bridge-port", str(port)])
        parameters = StdioServerParameters(
            command=sys.executable,
            args=args, cwd=str(PROJECT),
            env={"PYTHONPATH": str(PROJECT / "src"), "PYTHONDONTWRITEBYTECODE": "1",
                 "HOME": str(env.base), "NO_PROXY": "*", "no_proxy": "*"},
        )
        with anyio.fail_after(180):
            async with stdio_client(parameters) as streams:
                async with ClientSession(*streams) as client:
                    initialized = await client.initialize()
                    assert initialized.serverInfo.name == "palantir-mcp"
                    yield client


@pytest.mark.anyio
@pytest.mark.stdio
@pytest.mark.parametrize("level", list(Level))
@pytest.mark.parametrize("allowed", [False, True])
async def test_p7a_offline_stdio_presets_schema_reads_rejections_and_zero_writes(
    tmp_path, settings, level, allowed,
):
    from dataclasses import replace

    from palantir_mcp.presets import Presets

    env = p7a_xmp_tree(tmp_path)
    roots = (env.base,) if allowed else ()
    logs = env.base / "audit"
    alias = env.base / "alias"
    alias.symlink_to(env.root, target_is_directory=True)
    linked = env.root / "linked.xmp"
    linked.symlink_to(env.preset)
    broken = env.root / "broken.xmp"
    broken.write_text("<broken")
    service = Presets(replace(settings, level=level, allow_roots=roots))
    async with p7a_client(env, level, logs, roots) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        p7a_assert_schema(tools, level)
        before = p7a_tree_snapshot(env.base)
        for tool, args in p7a_requests(env):
            if tool == "catalog":
                expected = service.scan(args["directory"], args.get("query"),
                                        args.get("limit", 100), args.get("offset", 0))
            elif args["action"] == "get_preset":
                expected = service.get(args["path"])
            else:
                expected = service.compare(args["path"], args["target_path"])
            result = await client.call_tool(tool, args)
            assert not result.isError, result.content
            assert result.structuredContent == expected
            assert p7a_tree_snapshot(env.base) == before
        invalid = p7a_invalid_envelopes() + [
            ("catalog", {"action": "list_presets", "directory": str(env.root), "limit": 1.0}),
            ("catalog", {"action": "list_presets", "directory": str(env.root), "offset": 0.0}),
            ("catalog", {"action": "list_presets", "directory": str(alias)}),
            ("catalog", {"action": "list_presets", "directory": "relative"}),
            ("catalog", {"action": "list_presets", "directory": str(env.base / "missing")}),
            *[("xmp", {"action": "get_preset", "path": str(path)}) for path in (
                linked, alias / env.preset.name, broken, env.root / "missing.xmp")],
            *[("xmp", {"action": "compare_preset", "path": str(env.preset),
                       "target_path": str(path)}) for path in (
                linked, alias / env.preset.name, broken, env.base / "missing.xmp")],
        ]
        if allowed:
            invalid.append(("catalog", {"action": "list_presets",
                                        "directory": str(env.base.parent)}))
        for tool, args in invalid:
            denied = await client.call_tool(tool, args)
            assert denied.isError, args
            assert p7a_tree_snapshot(env.base) == before
        assert [row["event"] for row in records(logs)] == ["tools/list"]
        if level == Level.READ:
            for action in ("diff", "patch", "restore"):
                args = {"action": action, "path": str(env.target)}
                args.update({"backup_path": str(env.preset)} if action == "restore"
                            else {"params": {"Exposure2012": 1}})
                assert (await client.call_tool("xmp", args)).isError
            calls = [row for row in records(logs) if row["event"] == "tools/call"]
            assert [row["status"] for row in calls] == ["started", "error"] * 3
            # Legacy denials are still audited, but cannot create backups or alter input bytes.
            def without_logs(snapshot):
                return {k: v for k, v in snapshot.items()
                        if k != "audit" and not k.startswith("audit/")}
            assert without_logs(p7a_tree_snapshot(env.base)) == without_logs(before)
        else:
            assert p7a_tree_snapshot(env.base) == before


@pytest.mark.anyio
@pytest.mark.stdio
@pytest.mark.parametrize("level", list(Level))
async def test_p7a_stdio_reads_work_even_when_audit_location_is_not_writable(tmp_path, level):
    env = p7a_xmp_tree(tmp_path)
    blocked = env.base / "audit-is-a-file"
    blocked.write_text("preserve")
    before = p7a_tree_snapshot(env.base)
    # No tools/list: that legacy RPC intentionally retains its audit contract.
    async with p7a_client(env, level, blocked) as client:
        for tool, args in p7a_requests(env):
            result = await p7a_call(client, tool, args)
            assert not result.isError, result.content
            assert result.structuredContent is not None
        for tool, args in (
            ("catalog", {"action": "list_presets"}),
            ("xmp", {"action": "get_preset", "path": str(env.base / "missing.xmp")}),
            ("xmp", {"action": "compare_preset", "path": str(env.preset),
                     "target_path": str(env.base / "missing.xmp")}),
        ):
            assert (await p7a_call(client, tool, args)).isError
        assert p7a_tree_snapshot(env.base) == before


def p8_assert_no_sync(receipt, *, changed):
    sync = receipt["sync"]
    assert sync["status"] == ("disabled" if changed else "unchanged")
    assert sync["reason"] == ("auto_reread_disabled" if changed else "no_file_change")
    for field in ("completed", "dispatched", "catalog_verified", "sidecar_verified",
                  "gui_verified"):
        assert sync[field] is False
    if changed:
        assert sync["observations"] == []
    else:
        assert "observations" not in sync


def p8_document(path, values, form="attribute"):
    attributes = " ".join(f'c:{name}={quoteattr(str(value))}' for name, value in values.items())
    children = "".join(f'<c:{name}>{escape(str(value))}</c:{name}>'
                       for name, value in values.items())
    path.write_text(
        f'<rdf:RDF xmlns:rdf="{B_XML_NS["rdf"]}" xmlns:c="{CRS_NAMESPACE}" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/">'
        f'<rdf:Description {attributes if form == "attribute" else ""}>'
        f'{children if form == "element" else ""}'
        '<c:Look><rdf:Description c:CameraProfile="Nested profile" c:Amount="0.5"/></c:Look>'
        '<dc:subject><rdf:Bag><rdf:li>keep &amp; metadata</rdf:li></rdf:Bag></dc:subject>'
        '</rdf:Description></rdf:RDF>', encoding="utf-8")
    return path


@pytest.mark.anyio
@pytest.mark.stdio
@pytest.mark.parametrize("level", list(Level))
async def test_p8_stdio_schema_groups_types_and_mixed_wb(tmp_path, level):
    env = SimpleNamespace(base=tmp_path.resolve())
    path = p8_document(env.base / "synthetic.xmp", {
        "Exposure2012": 0, "IncrementalTemperature": 0, "IncrementalTint": 0,
        "ConvertToGrayscale": False, "LensProfileEnable": 0, "AutoLateralCA": 0,
        "CameraProfile": "Adobe Color"})
    original = path.read_bytes(), path.stat().st_mtime_ns
    async with p7a_client(env, level, env.base / "audit", (env.base,)) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        p8_assert_parameter_schemas(tools, level)
        for group in (None, *P8_GROUPS):
            args = {"action": "list_params"}
            if group is not None:
                args["group"] = group
            params = await m2_call(client, "xmp", args)
            p8_assert_list_params(params, group)
            assert params["writes_enabled"] is (level != Level.READ)
        before = p7a_tree_snapshot(env.base)
        checked = await m2_call(client, "xmp", {
            "action": "plan_check", "path": str(path), "params": P8_TARGETS})
        assert checked["ok"] and checked["rejected"] == []
        assert [item["param"] for item in checked["valid"]] == list(P8_TARGETS)
        assert [item["kind"] for item in checked["valid"]] == [
            "relative_wb", "relative_wb", "boolean", "toggle", "toggle", "string"]
        assert checked["batches"] == [list(P8_TARGETS)]
        assert not checked["requires_human_confirmation"]
        assert checked["read_only"] and checked["writes_performed"] is False
        mixed = {"Temp": 5500, "IncrementalTint": 0, "Exposure2012": 1}
        rejected = await m2_call(client, "xmp", {"action": "plan_check", "params": mixed})
        assert rejected["ok"] is False
        assert [item["param"] for item in rejected["rejected"]] == ["Temp", "IncrementalTint"]
        assert all("互斥冲突" in item["reason"] for item in rejected["rejected"])
        assert rejected["batches"] == [["Exposure2012"]]
        assert p7a_tree_snapshot(env.base) == before
        if level == Level.READ:
            for tool in ("xmp", "develop", "workbench"):
                denied = await client.call_tool(tool, p8_write_arguments(tool, path, P8_TARGETS))
                assert denied.isError
        else:
            for tool in ("xmp", "develop", "workbench"):
                for targets in p8_invalid_targets() + [mixed]:
                    result = await client.call_tool(tool, p8_write_arguments(tool, path, targets))
                    assert result.isError, (tool, targets)
                    # A bad envelope, missing bridge or file error is not proof of typed rejection.
                    bad_name = next(key for key in targets if key != "Exposure2012")
                    assert bad_name in result.content[0].text
                    if targets == mixed:
                        assert "互斥冲突" in result.content[0].text
                    assert (path.read_bytes(), path.stat().st_mtime_ns) == original
    assert not list(env.base.rglob("*.bak"))
    assert (path.read_bytes(), path.stat().st_mtime_ns) == original


@pytest.mark.anyio
@pytest.mark.stdio
@pytest.mark.parametrize("form", ["attribute", "element"])
async def test_p8_stdio_six_field_patch_pair_noop_xml_escaping_and_restore(tmp_path, form):
    env = SimpleNamespace(base=tmp_path.resolve())
    photo = env.base / "synthetic.jpg"
    Image.new("RGB", (16, 8), (30, 90, 150)).save(photo, "JPEG")
    path = p8_document(photo.with_name(photo.name + ".xmp"), {
        "Exposure2012": 0, "IncrementalTemperature": 0, "IncrementalTint": -2.5,
        "ConvertToGrayscale": False, "LensProfileEnable": 0, "AutoLateralCA": 0,
        "CameraProfile": "Adobe Color", "WhiteBalance": "Auto"}, form)
    original, photo_bytes = path.read_bytes(), photo.read_bytes()
    original_tree = ET.fromstring(original)
    nested = ET.tostring(original_tree.find(".//c:Look", B_XML_NS))
    async with p7a_client(env, Level.PATCH, env.base / "audit", (env.base,)) as client:
        before = await m2_read_params(client, path)
        same = await m2_call(client, "xmp", {
            "action": "patch", "path": str(photo), "params": {"IncrementalTemperature": 0}})
        assert same["changed"] is False and same["backup_path"] is None
        assert path.read_bytes() == original and not list(env.base.rglob("*.bak"))
        paired = await m2_call(client, "xmp", {
            "action": "patch", "path": str(photo), "params": {"IncrementalTemperature": 12}})
        assert paired["after"] == {"IncrementalTemperature": "12", "IncrementalTint": "-2.5",
                                    "WhiteBalance": "Custom"}
        assert Path(paired["backup_path"]).read_bytes() == original
        p8_assert_no_sync(paired, changed=True)
        args = {"action": "patch", "path": str(photo), "params": P8_TARGETS}
        diff = await m2_call(client, "xmp", {**args, "action": "diff"})
        expected = {name: str(value) for name, value in P8_TARGETS.items()}
        expected["WhiteBalance"] = "Custom"
        assert diff["after"] == expected
        paired_bytes = path.read_bytes()
        patched = await m2_call(client, "xmp", args)
        assert patched["changed"] is True
        p8_assert_no_sync(patched, changed=True)
        assert Path(patched["backup_path"]).read_bytes() == paired_bytes
        assert patched["before_revision"] == sha256(paired_bytes).hexdigest()
        updated = path.read_bytes()
        assert patched["after_revision"] == sha256(updated).hexdigest()
        assert await m2_read_params(client, path) == {**before, **expected}
        tree = ET.fromstring(updated)
        description = tree.find("rdf:Description", B_XML_NS)
        for name, value in expected.items():
            key = "{" + CRS_NAMESPACE + "}" + name
            nodes = description.findall("c:" + name, B_XML_NS)
            assert int(key in description.attrib) + len(nodes) == 1
            actual = description.attrib[key] if key in description.attrib else nodes[0].text
            assert actual == value
        assert ET.tostring(tree.find(".//c:Look", B_XML_NS)) == nested  # F4: no flattening.
        assert b"&amp;" in updated and b"&lt;Light&gt;" in updated
        backups = set(env.base.rglob("*.bak"))
        noop = await m2_call(client, "xmp", args)
        assert noop["changed"] is False and noop["backup_path"] is None
        p8_assert_no_sync(noop, changed=False)
        assert path.read_bytes() == updated and set(env.base.rglob("*.bak")) == backups
        restored = await m2_call(client, "xmp", {
            "action": "restore", "path": str(photo), "backup_path": paired["backup_path"]})
        assert restored["changed"] is True
        p8_assert_no_sync(restored, changed=True)
        assert Path(restored["backup_path"]).read_bytes() == updated
        assert path.read_bytes() == original
    assert photo.read_bytes() == photo_bytes
    assert not list(env.base.rglob(".palantir-*.tmp"))


@pytest.mark.anyio
@pytest.mark.stdio
async def test_p8_stdio_unreadable_or_mixed_current_rejects_entire_patch(tmp_path):
    env = SimpleNamespace(base=tmp_path.resolve())
    cases = []
    for name in P8_RELATIVE_NAMES:
        companion = next(key for key in P8_RELATIVE_NAMES if key != name)
        for case in ("missing", "invalid", "mixed"):
            values = {"Exposure2012": 0, name: 0, companion: 0}
            if case == "missing":
                del values[companion]
            elif case == "invalid":
                values[companion] = "NaN"
            else:
                values["Tint"] = ""  # Even malformed absolute presence blocks relative WB.
            path = p8_document(env.base / f"{name}-{case}.xmp", values)
            cases.append((path, name, 0))  # No-op targets do not bypass the pair guard.
    for name, value in (("ConvertToGrayscale", "true"), ("LensProfileEnable", "1.0"),
                        ("AutoLateralCA", "True"), ("CameraProfile", " Leading")):
        path = p8_document(env.base / f"{name}.xmp", {"Exposure2012": 0, name: value})
        cases.append((path, name, P8_TARGETS[name]))
    async with p7a_client(env, Level.PATCH, env.base / "audit", (env.base,)) as client:
        for path, name, value in cases:
            original = path.read_bytes(), path.stat().st_mtime_ns
            targets = {"Exposure2012": 1, name: value}
            checked = await m2_call(client, "xmp", {
                "action": "plan_check", "path": str(path), "params": targets})
            assert checked["ok"] is False
            assert [item["param"] for item in checked["valid"]] == ["Exposure2012"]
            assert [item["param"] for item in checked["rejected"]] == [name]
            assert "无法安全读取" in checked["rejected"][0]["reason"]
            for action in ("diff", "patch"):
                denied = await client.call_tool("xmp", {
                    "action": action, "path": str(path), "params": targets})
                assert denied.isError and "无法安全读取" in denied.content[0].text
                assert (path.read_bytes(), path.stat().st_mtime_ns) == original
                assert not list(env.base.rglob("*.bak"))


@pytest.mark.anyio
@pytest.mark.stdio
async def test_p8_stdio_all_111_scalars_in_64_item_batches_and_65_rejected(tmp_path):
    env = SimpleNamespace(base=tmp_path.resolve())
    ranges = LUA_RANGES + A_RANGES + C_RANGES
    current = {"Temperature" if name == "Temp" else name: low for name, low, _, _ in ranges}
    current["WhiteBalance"] = "As Shot"
    path = p8_document(env.base / "all-scalars.xmp", current)
    original = path.read_bytes()
    targets = {name: high for name, _, high, _ in ranges}
    assert len(targets) == 111
    async with p7a_client(env, Level.PATCH, env.base / "audit", (env.base,)) as client:
        oversized = dict(list(targets.items())[:65])
        assert len(oversized) == 65
        for tool in ("xmp", "develop", "workbench"):
            denied = await client.call_tool(tool, p8_write_arguments(tool, path, oversized))
            assert denied.isError and "64" in denied.content[0].text
            assert path.read_bytes() == original and not list(env.base.rglob("*.bak"))
        plan = await m2_call(client, "xmp", {"action": "plan_check", "path": str(path),
                                               "params": targets})
        assert plan["ok"] and plan["needs_batching"] and plan["max_plan_items"] == 64
        assert [len(batch) for batch in plan["batches"]] == [64, 47]
        covered, first_backup = [], None
        for names in plan["batches"]:
            assert 1 <= len(names) <= 64
            batch = {name: targets[name] for name in names}
            result = await m2_call(client, "xmp", {
                "action": "patch", "path": str(path), "params": batch})
            assert result["changed"] and result["target"] == batch
            first_backup = first_backup or result["backup_path"]
            covered.extend(names)
        assert covered == list(targets) and len(set(covered)) == 111
        raw = await m2_read_params(client, path)
        assert {name: float(raw["Temperature" if name == "Temp" else name])
                for name in targets} == targets
        assert raw["WhiteBalance"] == "Custom"
        assert len(list(env.base.rglob("*.bak"))) == 2
        await m2_call(client, "xmp", {"action": "restore", "path": str(path),
                                      "backup_path": first_backup})
        assert path.read_bytes() == original


@pytest.mark.anyio
@pytest.mark.stdio
@pytest.mark.parametrize("suffix", [".NEF", ".CR3", ".dng", ".jpg", ".tiff"])
async def test_p8_stdio_curve_confirmation_and_sidecar_suffixes_stay_safe(tmp_path, suffix):
    env = SimpleNamespace(base=tmp_path.resolve())
    photo = env.base / ("synthetic" + suffix)
    photo.write_bytes(b"synthetic photo, never decoded or sent to Lightroom")
    sidecar = (photo.with_suffix(".xmp") if suffix in (".NEF", ".CR3")
               else photo.with_name(photo.name + ".xmp"))
    p8_document(sidecar, {"ToneCurveName2012": "Linear", "ConvertToGrayscale": False})
    tree = ET.parse(sidecar)
    description = tree.getroot().find("rdf:Description", B_XML_NS)
    for name in B_NAMES:
        seq = ET.SubElement(ET.SubElement(description, "{" + CRS_NAMESPACE + "}" + name),
                            "{" + B_XML_NS["rdf"] + "}Seq")
        for point in ("0, 0", "255, 255"):
            ET.SubElement(seq, "{" + B_XML_NS["rdf"] + "}li").text = point
    tree.write(sidecar, encoding="utf-8")
    original, photo_bytes = sidecar.read_bytes(), photo.read_bytes()
    async with p7a_client(env, Level.PATCH, env.base / "audit", (env.base,)) as client:
        args = {"action": "patch", "path": str(photo),
                "params": {B_NAMES[0]: B_TARGET, "ConvertToGrayscale": True}}
        for confirmation in ({}, {"confirmed": False}, {"confirmed": 1}, {"confirmed": "true"}):
            result = await client.call_tool("xmp", {**args, **confirmation})
            assert result.isError
            if not confirmation:
                assert "confirmation_required" in result.content[0].text
            assert sidecar.read_bytes() == original and not list(env.base.rglob("*.bak"))
        if suffix in (".CR3", ".dng", ".tiff"):
            # The file-layer image entry remains NEF/JPEG only; do not widen it to
            # the live SDK's PHOTO_TYPES or imply embedded RAW/DNG writes.
            denied = await client.call_tool("xmp", {**args, "confirmed": True})
            assert denied.isError and "不支持此文件类型" in denied.content[0].text
            assert sidecar.read_bytes() == original and not list(env.base.rglob("*.bak"))
            args["path"] = str(sidecar)  # An explicit sidecar is a separate supported target.
        patched = await m2_call(client, "xmp", {**args, "confirmed": True})
        assert patched["path"] == str(sidecar)
        assert patched["after"] == {B_NAMES[0]: B_TARGET, "ConvertToGrayscale": "True",
                                    "ToneCurveName2012": "Custom"}
        p8_assert_no_sync(patched, changed=True)
        changed_tree = ET.fromstring(sidecar.read_bytes())
        for name in B_NAMES[1:]:
            assert ET.tostring(changed_tree.find(".//c:" + name, B_XML_NS)) == ET.tostring(
                tree.getroot().find(".//c:" + name, B_XML_NS))
        restored = await m2_call(client, "xmp", {"action": "restore", "path": args["path"],
                                                 "backup_path": patched["backup_path"]})
        p8_assert_no_sync(restored, changed=True)
        assert sidecar.read_bytes() == original
    assert photo.read_bytes() == photo_bytes


@pytest.mark.anyio
@pytest.mark.stdio
@pytest.mark.parametrize("level", list(Level))
async def test_p8_stdio_presets_six_fields_supported_typed_and_read_only(tmp_path, level):
    env = SimpleNamespace(base=tmp_path.resolve())
    root = env.base / "presets"
    root.mkdir()
    preset = p8_document(root / "typed.xmp", P8_TARGETS)
    target = p8_document(env.base / "target.xmp", {
        "IncrementalTemperature": 0, "IncrementalTint": 0, "ConvertToGrayscale": False,
        "LensProfileEnable": 0, "AutoLateralCA": 0, "CameraProfile": "Adobe Color"})
    async with p7a_client(env, level, env.base / "audit", (env.base,)) as client:
        await client.list_tools()
        before = p7a_tree_snapshot(env.base)
        result = await m2_call(client, "xmp", {"action": "get_preset", "path": str(preset)})
        assert result["supported_params"] == result["applicable_params"] == P8_TARGETS
        assert all(type(result["supported_params"][key]) is type(value)
                   for key, value in P8_TARGETS.items())
        assert result["invalid_supported_fields"] == [] and result["supported_curves"] == {}
        assert result["unsupported_crs_fields"] == ["Look"]
        assert result["plan_check"]["ok"]
        assert result["plan_check"]["requires_human_confirmation"] is False
        compared = await m2_call(client, "xmp", {
            "action": "compare_preset", "path": str(preset), "target_path": str(target)})
        assert compared["applicable_params"] == P8_TARGETS and compared["plan_check"]["ok"]
        assert compared["summary"]["changed_count"] == 6
        changes = {item["name"]: item for item in compared["changes"]}
        assert set(changes) == set(P8_TARGETS)
        for name, value in P8_TARGETS.items():
            assert changes[name]["preset"] == value
            assert type(changes[name]["preset"]) is type(value)
            assert changes[name]["delta"] == (value if name in P8_RELATIVE_NAMES else None)
        scanned = await m2_call(client, "catalog", {
            "action": "list_presets", "directory": str(root)})
        assert len(scanned["presets"]) == 1
        assert scanned["presets"][0]["supported_param_count"] == 6
        assert scanned["presets"][0]["supported_curve_count"] == 0
        assert scanned["presets"][0]["unsupported_crs_count"] == 1
        assert p7a_tree_snapshot(env.base) == before


@contextmanager
def p7b_bridge(env, level, roots):
    """Real loopback HTTP Bridge; only the Lightroom worker is synthetic.

    No scripts/processes/GUI are launched here. Both threads have bounded shutdown,
    and only this test-owned ephemeral port is ever passed to the MCP subprocess.
    """
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(128)
    port = listener.getsockname()[1]
    assert port != 8766, "never use the real Lightroom bridge port"
    settings = Settings(level=level, allow_roots=roots, bridge_port=port,
                        log_dir=env.base / "bridge-audit", auto_reread=False,
                        exiftool="forbidden-exiftool")
    app = bridge_module.create_app(settings, port=port, state_dir=env.base / "bridge-state")
    runtime = SimpleNamespace(port=port, app=app, calls=[], jobs=[], results=[], errors=[],
                              selection_count=2, code=None)

    async def observed(scope, receive, send):
        body = bytearray()

        async def incoming():
            message = await receive()
            if scope.get("path") == "/bridge/call" and message["type"] == "http.request":
                body.extend(message.get("body", b""))
                if not message.get("more_body", False):
                    runtime.calls.append(json.loads(body))
            return message

        await app(scope, incoming, send)

    server = uvicorn.Server(uvicorn.Config(
        observed, host="127.0.0.1", port=port, loop="asyncio", http="h11", ws="none",
        lifespan="on", log_config=None, log_level="warning", access_log=False,
        proxy_headers=False, timeout_graceful_shutdown=1))
    stop, ready = threading.Event(), threading.Event()

    def serve():
        try:
            server.run(sockets=[listener])
        except BaseException as exc:
            runtime.errors.append(exc)

    def work():
        try:
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=2,
                              headers={"X-Palantir-Client": "lightroom"}) as client:
                while not stop.is_set():
                    reply = client.post("/bridge/poll", json={"protocol": 1,
                                                             "instance_id": P7B_INSTANCE})
                    assert reply.status_code == 200, reply.text
                    job = reply.json()["job"]
                    ready.set()
                    if not job:
                        stop.wait(.01)
                        continue
                    runtime.jobs.append(job)
                    assert job["action"] in {"live_selection", "export_preview"}, job
                    envelope = {key: job[key] for key in (
                        "protocol", "instance_id", "server_epoch", "request_id")}
                    expected = set(envelope) | {"action"}
                    if job["action"] == "export_preview":
                        expected |= {"path", "max_edge"}
                    assert set(job) == expected, job
                    if runtime.code is not None:
                        result = {"ok": False, "code": runtime.code, "may_have_written": False}
                    else:
                        key, value = (
                            ("selection", p7b_selection(env, runtime.selection_count))
                            if job["action"] == "live_selection" else
                            ("preview", p7b_preview(job["path"], job["max_edge"])))
                        result = {"ok": True, "code": "ok", "may_have_written": False, key: value}
                    runtime.results.append(result)
                    ack = client.post("/bridge/result", json=envelope | {"result": result})
                    assert ack.status_code == 200 and ack.json() == {"ok": True}, ack.text
        except BaseException as exc:
            runtime.errors.append(exc)
            ready.set()

    thread = threading.Thread(target=serve, name="p7b-bridge", daemon=True)
    worker = threading.Thread(target=work, name="p7b-fake-worker", daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 5
        while not server.started and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(.01)
        assert server.started and not runtime.errors, runtime.errors
        worker.start()
        assert ready.wait(5) and not runtime.errors, runtime.errors
        yield runtime
    finally:
        stop.set()
        if worker.ident is not None:
            worker.join(timeout=3)
        server.should_exit = True
        thread.join(timeout=3)
        if thread.is_alive():
            server.force_exit = True
            thread.join(timeout=2)
        listener.close()
        assert not worker.is_alive() and not thread.is_alive(), "P7b leaked a thread"
        assert not runtime.errors, runtime.errors


# Run the real server CLI, not a fake tools/call handler. Guards exist in the CHILD:
# parent monkeypatches cannot prevent a subprocess from reaching host APIs.
P7B_STDIO_BOOTSTRAP = """
import os
import socket
import subprocess
import sys
from palantir_mcp import server

port = int(sys.argv[sys.argv.index('--bridge-port') + 1])
assert port != 8766

def forbidden(*args, **kwargs):
    raise AssertionError('P7b forbids host processes, GUI, writers and providers')

original_connect = socket.socket.connect
original_connect_ex = socket.socket.connect_ex

def connect(sock, address):
    if sock.family in (socket.AF_INET, socket.AF_INET6):
        assert address[:2] == ('127.0.0.1', port), address
    return original_connect(sock, address)

def connect_ex(sock, address):
    if sock.family in (socket.AF_INET, socket.AF_INET6):
        assert address[:2] == ('127.0.0.1', port), address
    return original_connect_ex(sock, address)

socket.socket.connect = connect
socket.socket.connect_ex = connect_ex
for owner, names in (
    (subprocess, ('Popen', 'run', 'call', 'check_call', 'check_output')),
    (os, ('system',)),
    (server.Catalog, ('scan', 'photo')),
    (server.LightroomRereader, ('reread',)),
    (server.ExifTool, ('_run',)),
    (server.XmpWriter, ('diff', 'patch', 'restore', 'backup', 'commit')),
    (server, ('thumbnail', 'read_xmp', 'develop_params')),
):
    for name in names:
        setattr(owner, name, forbidden)
server.ExifTool.version = lambda self: 'offline-exiftool'
server.main()
"""


@asynccontextmanager
async def p7b_client(env, runtime, level, roots):
    args = ["-B", "-c", P7B_STDIO_BOOTSTRAP, "--level", level.value,
            "--bridge-port", str(runtime.port), "--log-dir", str(env.base / "mcp-audit"),
            "--exiftool", str(env.base / "no-exiftool"), "--no-auto-reread"]
    for root in roots:
        args.extend(["--allow-root", str(root)])
    parameters = StdioServerParameters(
        command=sys.executable, args=args, cwd=str(PROJECT),
        env={"PYTHONPATH": str(PROJECT / "src"), "PYTHONDONTWRITEBYTECODE": "1",
             "PALANTIR_FIXTURE_ROOT": "/tmp/palantir-p7b-no-fixtures",
             "HOME": str(env.base), "NO_PROXY": "*", "no_proxy": "*"})
    with anyio.fail_after(90):
        async with stdio_client(parameters) as streams:
            async with ClientSession(*streams) as client:
                initialized = await client.initialize()
                assert initialized.serverInfo.name == "palantir-mcp"
                yield client


@pytest.mark.anyio
async def test_p7b_real_bridge_worker_harness_without_mcp(tmp_path):
    """Validate the TCP/worker harness even before the new MCP handlers are implemented."""
    env = p7b_photos(tmp_path)
    with p7b_bridge(env, Level.READ, (env.root,)) as runtime:
        client = bridge_module.BridgeClient(Settings(bridge_port=runtime.port))
        state_before = p7a_tree_snapshot(env.base / "bridge-state")
        for count in (0, 2, 101):
            runtime.selection_count = count
            selection = await client.call("live_selection")
            assert selection["ok"] is True, selection
            assert selection["selection"] == p7b_selection(env, count)
        runtime.selection_count = 1
        for edge in (256, 1024, 1280):
            preview = await client.call("export_preview", path=str(env.photo), max_edge=edge)
            assert preview["ok"] is True, preview
            assert preview["preview"] == p7b_preview(env.photo, edge)
        assert [job["action"] for job in runtime.jobs] == ["live_selection"] * 3 + [
            "export_preview"] * 3
        assert p7a_tree_snapshot(env.base / "bridge-state") == state_before


@pytest.mark.anyio
@pytest.mark.stdio
@pytest.mark.parametrize("level", list(Level))
@pytest.mark.parametrize("allowed", [False, True])
async def test_p7b_stdio_tools_list_config_and_invalid_envelopes(tmp_path, level, allowed):
    env = p7b_photos(tmp_path)
    roots = (env.root,) if allowed else ()
    with p7b_bridge(env, level, roots) as runtime:
        async with p7b_client(env, runtime, level, roots) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            p7b_assert_schema(tools, level)
            config = await m2_call(client, "config", {"action": "get"})
            assert config["actions"]["develop"] == (
                ["status", "snapshot", "result", "selection", "export_preview"]
                + ([] if level == Level.READ else ["apply"]))
            assert config["level"] == level.value
            assert not runtime.calls and not runtime.jobs
            before = p7a_tree_snapshot(env.root)
            for args in p7b_invalid_arguments(str(env.photo)) + [
                {"action": "export_preview", "path": str(env.photo), "max_edge": 1024.0},
            ]:
                rejected = await client.call_tool("develop", args)
                assert rejected.isError, args
            if level == Level.READ:
                denied = await client.call_tool("develop", {
                    "action": "apply", "path": str(env.photo), "request_id": "never-apply",
                    "expected_token": "synthetic-token", "params": {"Exposure2012": 1}})
                assert denied.isError
            assert not runtime.calls and not runtime.jobs
            assert p7a_tree_snapshot(env.root) == before


@pytest.mark.anyio
@pytest.mark.stdio
@pytest.mark.parametrize("level", list(Level))
@pytest.mark.parametrize("allowed", [False, True])
async def test_p7b_stdio_selection_and_preview_real_bridge_roundtrip(tmp_path, level, allowed):
    env = p7b_photos(tmp_path)
    roots = (env.root,) if allowed else ()
    before = p7a_tree_snapshot(env.root), p7a_tree_snapshot(env.outside.parent)
    with p7b_bridge(env, level, roots) as runtime:
        state_before = p7a_tree_snapshot(env.base / "bridge-state")
        async with p7b_client(env, runtime, level, roots) as client:
            tools = (await client.list_tools()).tools
            assert {tool.name for tool in tools} == {
                "image", "xmp", "catalog", "config",
                "develop", "workbench", "mask", "lr_ops", "photoshop", "nx_studio"}
            expected_calls = []
            for count in (0, 2, 101):
                runtime.selection_count = count
                selected = await client.call_tool("develop", {"action": "selection"})
                p7b_assert_selection(selected, p7b_selection(env, count), allowed=allowed)
                expected_calls.append({"action": "live_selection"})
            runtime.selection_count = 1
            for extra in ({}, {"display": False}, {"display": True}, {"max_edge": 256},
                          {"max_edge": 1280, "display": True}):
                args = {"action": "export_preview", "path": str(env.photo), **extra}
                result = await client.call_tool("develop", args)
                if not allowed:
                    # selection is rootless observation, not permission to export.
                    assert result.isError
                    assert runtime.calls == expected_calls
                    continue
                edge = extra.get("max_edge", 1024)
                p7b_assert_preview(result, p7b_preview(env.photo, edge),
                                   display=extra.get("display", False))
                expected_calls.append({"action": "export_preview", "path": str(env.photo),
                                       "max_edge": edge})
            assert runtime.calls == expected_calls
            assert len(runtime.jobs) == len(expected_calls)
            assert len({job["request_id"] for job in runtime.jobs}) == len(expected_calls)
            assert [job["action"] for job in runtime.jobs] == [r["action"] for r in expected_calls]
            service = runtime.app.state.bridge
            assert service.cache is None and service.cache_request_id is None
            assert service.active is None
            assert p7a_tree_snapshot(env.base / "bridge-state") == state_before
            if level == Level.READ:
                assert (await client.call_tool("develop", {
                    "action": "apply", "path": str(env.photo), "request_id": "never-apply",
                    "expected_token": "synthetic-token", "params": {"Exposure2012": 1},
                })).isError
                assert runtime.calls == expected_calls
    assert (p7a_tree_snapshot(env.root), p7a_tree_snapshot(env.outside.parent)) == before
    for logs in (env.base / "bridge-audit", env.base / "mcp-audit"):
        assert "base64" not in json.dumps(records(logs))
        assert p7b_preview(env.photo)["base64"] not in json.dumps(records(logs))


@pytest.mark.anyio
@pytest.mark.stdio
@pytest.mark.parametrize("level", list(Level))
async def test_p7b_stdio_preview_file_policy_and_photo_types(tmp_path, level):
    env = p7b_photos(tmp_path)
    supported = []
    for suffix in P7B_PHOTO_SUFFIXES:
        path = env.root / ("supported" + suffix)
        path.write_bytes(b"synthetic photo")
        supported.append(path)
    linked = env.root / "linked.NEF"
    linked.symlink_to(env.photo)
    alias = env.root / "alias"
    alias.symlink_to(env.outside.parent, target_is_directory=True)
    original_link = env.root / "hardlink-source.NEF"
    original_link.write_bytes(b"synthetic hardlink source")
    hardlink = env.root / "hardlink.NEF"
    hardlink.hardlink_to(original_link)
    unsupported = env.root / "unsupported.png"
    unsupported.write_bytes(b"not PHOTO_TYPES")
    before = p7a_tree_snapshot(env.root), p7a_tree_snapshot(env.outside.parent)
    with p7b_bridge(env, level, (env.root,)) as runtime:
        async with p7b_client(env, runtime, level, (env.root,)) as client:
            await client.list_tools()
            for path in (env.outside, linked, alias / env.outside.name, hardlink, original_link,
                         env.sidecar, unsupported, env.root, env.root / "missing.NEF",
                         "relative.NEF", "/invalid\x00.NEF"):
                result = await client.call_tool("develop", {"action": "export_preview",
                                                            "path": str(path)})
                assert result.isError, path
            assert runtime.calls == [] and runtime.jobs == []
            for path in supported:
                result = await client.call_tool("develop", {"action": "export_preview",
                                                            "path": str(path)})
                p7b_assert_preview(result, p7b_preview(path), display=False)
            assert runtime.calls == [{"action": "export_preview", "path": str(path),
                                      "max_edge": 1024} for path in supported]
    assert (p7a_tree_snapshot(env.root), p7a_tree_snapshot(env.outside.parent)) == before


@pytest.mark.anyio
@pytest.mark.stdio
@pytest.mark.parametrize("level", list(Level))
async def test_p7b_stdio_worker_errors_are_read_only_and_never_retried(tmp_path, level):
    env = p7b_photos(tmp_path)
    with p7b_bridge(env, level, (env.root,)) as runtime:
        async with p7b_client(env, runtime, level, (env.root,)) as client:
            await client.list_tools()
            cases = [("selection", "no_catalog"), ("selection", "no_selection"),
                     ("export_preview", "export_failed"), ("export_preview", "export_too_large"),
                     ("export_preview", "export_cleanup_failed")]
            for action, code in cases:
                runtime.code = code
                args = {"action": action}
                if action == "export_preview":
                    args.update(path=str(env.photo), display=True)
                result = await client.call_tool("develop", args)
                assert result.isError
                data = result.structuredContent
                assert data is not None, result.content
                assert data["ok"] is False and data["code"] == code
                assert data["may_have_written"] is False
                assert "selection" not in data and "preview" not in data
                assert [block.type for block in result.content] == ["text"]
                assert json.loads(result.content[0].text) == data
            assert len(runtime.calls) == len(runtime.jobs) == len(cases)


@pytest.mark.anyio
@pytest.mark.stdio
@pytest.mark.parametrize("allowed", [False, True])
async def test_p7b_stdio_read_apply_gate_without_new_handler_dependency(tmp_path, allowed):
    env = p7b_photos(tmp_path)
    roots = (env.root,) if allowed else ()
    before = p7a_tree_snapshot(env.root)
    with p7b_bridge(env, Level.READ, roots) as runtime:
        async with p7b_client(env, runtime, Level.READ, roots) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            assert len(tools) == 10
            assert "apply" not in tools["develop"].inputSchema["properties"]["action"]["enum"]
            for extra in ({}, {"confirmed": True}):
                result = await client.call_tool("develop", {
                    "action": "apply", "path": str(env.photo), "request_id": "never-apply",
                    "expected_token": "synthetic-token", "params": {"Exposure2012": 1}, **extra})
                assert result.isError
            assert runtime.calls == [] and runtime.jobs == []
    assert p7a_tree_snapshot(env.root) == before
