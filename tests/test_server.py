import base64
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from xml.etree import ElementTree as ET

import httpx
import jsonschema
import pytest
from jsonschema.exceptions import ValidationError
from mcp.server.fastmcp.exceptions import ToolError
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import CallToolRequest, CallToolRequestParams, CallToolResult, ClientRequest
from PIL import Image
from test_params import (
    A_RANGES,
    B_BAD_TARGETS,
    B_NAMES,
    B_TARGET,
    C_RANGES,
    EXCLUDED_NAMES,
    LUA_RANGES,
    P6_GROUPS,
)

from palantir_mcp import server as server_module
from palantir_mcp import writes
from palantir_mcp.audit import AuditLog
from palantir_mcp.server import create_server
from palantir_mcp.settings import Level, Settings


def records(directory):
    return [
        json.loads(line)
        for path in directory.glob("*.jsonl")
        for line in path.read_text().splitlines()
    ]


@pytest.mark.anyio
async def test_tool_surface_and_audit(settings):
    server = create_server(settings)
    tools = {tool.name: tool for tool in await server.list_tools()}
    assert set(tools) == {
        "image", "xmp", "catalog", "config", "develop", "workbench", "mask", "lr_ops",
        "photoshop", "nx_studio",
    }
    assert tools["image"].inputSchema["properties"]["action"]["enum"] == [
        "exif",
        "develop_params",
        "thumbnail",
        "histogram",
        "analyze",
        "sample_region",
        "detect_dust",
    ]
    assert tools["xmp"].inputSchema["properties"]["action"]["enum"] == [
        "read", "list_params", "plan_check", "compile_recipe_ir", "export_recipe_ir",
        "get_preset", "compare_preset",
    ]
    for _name, tool in tools.items():
        assert tool.annotations.readOnlyHint
        assert not tool.annotations.destructiveHint
        assert tool.annotations.idempotentHint is True
        assert tool.annotations.openWorldHint is False
        assert not tool.inputSchema["additionalProperties"]
        assert "level" not in tool.inputSchema["properties"]
    await server.call_tool("xmp", {"action": "list_params"})
    path = next(settings.log_dir.glob("*.jsonl"))
    prefix = path.read_bytes()
    with pytest.raises((ValidationError, ValueError, ToolError)):
        await server.call_tool("xmp", {"action": "patch", "path": "/private.xmp"})
    assert path.read_bytes().startswith(prefix)
    data = records(settings.log_dir)
    assert [row["status"] for row in data] == ["ok", "started", "ok", "started", "error"]
    assert data[-1]["request_id"] == data[-2]["request_id"]
    assert "error_type" in data[-1]
    assert all(row["level"] == "read" for row in data)
    assert path.stat().st_mode & 0o777 == 0o600


@pytest.mark.anyio
@pytest.mark.parametrize(
    "name,args",
    [
        ("xmp", {"action": "patch"}),
        ("config", {"action": "set", "level": "full"}),
        ("config", {"action": "get", "level": "full"}),
        ("xmp", {"action": "read"}),
        ("xmp", {"action": "list_params", "path": "/bad.xmp"}),
        ("image", {"action": "exif", "path": "/bad.nef", "size": 100}),
        ("image", {"action": "thumbnail", "path": "/bad.nef", "size": 0}),
        ("image", {"action": "thumbnail", "path": "/bad.nef", "size": 4097}),
        ("image", {"action": "thumbnail", "path": "/bad.nef", "size": "640"}),
        ("image", {"action": "thumbnail", "path": "/bad.nef", "size": True}),
        ("image", {"action": "histogram", "path": "/bad.nef"}),
        ("unknown", {"action": "get"}),
    ],
)
async def test_invalid_calls_are_rejected_and_audited(settings, name, args):
    server = create_server(settings)
    with pytest.raises((ValidationError, ValueError, ToolError)):
        await server.call_tool(name, args)
    data = records(settings.log_dir)
    assert data[0]["status"] == "started"
    assert data[-1]["status"] == "error"


@pytest.mark.anyio
async def test_audit_failure_blocks_access(tmp_path, settings, monkeypatch):
    blocked = tmp_path / "not-a-directory"
    blocked.write_text("preserve")
    server = create_server(replace(settings, log_dir=blocked))
    reached = False

    async def forbidden(*args, **kwargs):
        nonlocal reached
        reached = True
        raise AssertionError("must not access tools without audit")

    monkeypatch.setattr("mcp.server.fastmcp.FastMCP.call_tool", forbidden)
    with pytest.raises(OSError):
        await server.call_tool("xmp", {"action": "list_params"})
    assert not reached
    assert blocked.read_text() == "preserve"


def test_append_only_concurrency_and_symlink_rejection(tmp_path):
    log = AuditLog(tmp_path / "logs")
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda i: log.append({"number": i}), range(100)))
    assert sorted(r["number"] for r in records(log.directory)) == list(range(100))
    other = tmp_path / "other"
    other.mkdir()
    target = tmp_path / "protected.xmp"
    target.write_text("do not change")
    name = f"audit-{datetime.now(UTC).date().isoformat()}.jsonl"
    (other / name).symlink_to(target)
    with pytest.raises(OSError):
        AuditLog(other).append({"event": "forbidden"})
    assert target.read_text() == "do not change"


@pytest.mark.parametrize("level", [Level.PATCH, Level.FULL])
def test_m2_levels_start_in_settings_and_cli(level, tmp_path):
    settings = Settings(level=level, log_dir=tmp_path / "logs")
    assert settings.level is level
    result = subprocess.run(
        [sys.executable, "-m", "palantir_mcp.server", "--level", level.value,
         "--log-dir", str(settings.log_dir)],
        input="", capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert not result.stdout
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize("level", list(Level))
def test_config_is_immutable(level):
    settings = Settings(level=level)
    with pytest.raises(FrozenInstanceError):
        settings.level = Level.FULL
    with pytest.raises(FrozenInstanceError):
        settings.allow_roots = ()


def assert_m2_tool_surface(tools, level):
    """Check the advertised contract, also used against a real stdio tools/list."""
    assert set(tools) == {
        "image", "xmp", "catalog", "config", "develop", "workbench", "mask", "lr_ops",
        "photoshop", "nx_studio",
    }
    actions = [
        "read", "list_params", "plan_check", "compile_recipe_ir", "export_recipe_ir",
        "get_preset", "compare_preset",
    ]
    properties = {
        "action", "path", "params", "group", "target_path", "recipe", "current_relative_wb",
            "develop_settings", "source_type", "source_context", "xmp_text",
            "allow_approximate_curve_domain",
        }
    if level != Level.READ:
        actions += ["diff", "patch", "restore"]
        properties |= {"params", "backup_path", "confirmed"}
    if level == Level.FULL:
        properties.add("paths")
    schema = tools["xmp"].inputSchema
    assert schema["properties"]["action"]["enum"] == actions
    assert set(schema["properties"]) == properties
    assert schema["required"] == ["action"]
    if level != Level.READ:
        assert {v["type"] for v in schema["properties"]["params"]["anyOf"]} == {
            "object", "null",
        }
        assert {v["type"] for v in schema["properties"]["backup_path"]["anyOf"]} == {
            "string", "null",
        }
    if level == Level.FULL:
        array = next(v for v in schema["properties"]["paths"]["anyOf"]
                     if v["type"] == "array")
        assert array["minItems"] == 1
        assert array["maxItems"] == 100
        assert array["items"]["type"] == "string"
    assert tools["develop"].inputSchema["properties"]["action"]["enum"] == (
        ["status", "snapshot", "result", "selection", "export_preview"]
        + ([] if level == Level.READ else ["apply"]))
    assert set(tools["image"].inputSchema["properties"]) == {
        "action", "path", "size", "display", "source", "reference_path",
        "include_skin", "include_full_hist", "region", "min_contrast_drop", "max_spots",
    }
    assert tools["image"].inputSchema["properties"]["action"]["enum"] == [
        "exif", "develop_params", "thumbnail", "histogram", "analyze", "sample_region",
        "detect_dust",
    ]
    assert set(tools["config"].inputSchema["properties"]) == {"action"}
    assert tools["config"].inputSchema["properties"]["action"]["const"] == "get"
    for name, tool in tools.items():
        writable = name in (
            "xmp", "catalog", "develop", "workbench", "mask", "lr_ops", "photoshop",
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


@pytest.mark.anyio
@pytest.mark.parametrize("level", list(Level))
async def test_m2_tool_surface_is_pruned_by_startup_level(settings, level):
    server = create_server(replace(settings, level=level))
    tools = {tool.name: tool for tool in await server.list_tools()}
    assert_m2_tool_surface(tools, level)


@pytest.mark.parametrize("level", list(Level))
@pytest.mark.parametrize("allowed", [False, True])
def test_m2_public_config_requires_level_and_allow_roots(settings, tmp_path, level, allowed):
    configured = replace(settings, level=level, allow_roots=(tmp_path,) if allowed else ())
    public = configured.public()
    assert public["level"] == level.value
    assert public["level_locked_by_client"] is True
    assert public["writes_enabled"] is (allowed and level != Level.READ)
    assert public["batch_enabled"] is (allowed and level == Level.FULL)
    public["level"] = "full"
    public["allow_roots"].append("/injected")
    assert configured.level is level
    assert configured.allow_roots == ((tmp_path.resolve(),) if allowed else ())


@pytest.mark.parametrize("level", ["admin", "write", "PATCH", ""])
def test_m2_unknown_levels_rejected_in_settings_and_cli(level, tmp_path):
    with pytest.raises(ValueError):
        Settings(level=level)
    result = subprocess.run(
        [sys.executable, "-m", "palantir_mcp.server", "--level", level,
         "--log-dir", str(tmp_path / "logs")],
        input="", capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 2
    assert not result.stdout
    assert "invalid choice" in result.stderr


def m2_invalid_xmp_arguments(path, backup_path):
    params = {"Exposure2012": 0.75}
    return [
        {"action": "read", "path": path, "params": params},
        {"action": "read", "path": path, "backup_path": backup_path},
        {"action": "list_params", "path": path},
        {"action": "list_params", "params": params},
        {"action": "list_params", "backup_path": backup_path},
        {"action": "diff", "params": params},
        {"action": "diff", "path": path},
        {"action": "diff", "path": path, "params": params, "backup_path": backup_path},
        {"action": "patch", "params": params},
        {"action": "patch", "path": path},
        {"action": "patch", "path": path, "params": params, "backup_path": backup_path},
        {"action": "patch", "path": path, "params": [{"Exposure2012": 0.75}]},
        {"action": "patch", "path": path, "params": "Exposure2012=0.75"},
        {"action": "patch", "path": path, "params": True},
        {"action": "restore", "backup_path": backup_path},
        {"action": "restore", "path": path},
        {"action": "restore", "path": path, "params": params, "backup_path": backup_path},
        {"action": "restore", "path": path, "backup_path": [backup_path]},
        {"action": "delete", "path": path},
        {"action": "read", "path": path, "level": "full"},
    ]


def m2_invalid_batch_arguments(path, backup_path):
    patch = {"action": "patch", "params": {"Exposure2012": 0.75}}
    return [
        {**patch, "paths": []},
        {**patch, "paths": [path] * 101},
        {**patch, "paths": path},
        {**patch, "paths": [123]},
        {**patch, "paths": [path], "path": path},
        {**patch, "paths": [path], "backup_path": backup_path},
        {"action": "patch", "paths": [path]},
        *[{**patch, "action": action, "paths": [path]}
          for action in ("read", "list_params", "diff", "restore")],
    ]


@pytest.mark.anyio
@pytest.mark.parametrize("level", [Level.PATCH, Level.FULL])
@pytest.mark.parametrize("args", [
    *m2_invalid_xmp_arguments("/candidate.xmp", "/snapshot.bak"),
    *m2_invalid_batch_arguments("/candidate.xmp", "/snapshot.bak"),
])
async def test_m2_invalid_combinations_rejected_before_file_access(
    settings, monkeypatch, level, args,
):
    reached = []

    def forbidden(*args, **kwargs):
        reached.append(True)
        raise AssertionError("invalid combinations must not reach file actions")

    for method in ("diff", "patch", "restore"):
        monkeypatch.setattr(f"palantir_mcp.writes.XmpWriter.{method}", forbidden)
    monkeypatch.setattr("palantir_mcp.server.read_xmp", forbidden)
    monkeypatch.setattr("palantir_mcp.server.list_params", forbidden)
    # Detect even a sidecar lookup, not just a read of a potentially nonexistent file.
    monkeypatch.setattr("palantir_mcp.server.FilePolicy.sidecar", forbidden)
    server = create_server(replace(settings, level=level))
    with pytest.raises((ValidationError, ValueError, ToolError)):
        await server.call_tool("xmp", args)
    assert not reached
    data = records(settings.log_dir)
    assert [row["status"] for row in data] == ["started", "error"]
    assert data[0]["request_id"] == data[1]["request_id"]
    assert data[0]["request_id"]
    assert all(row["level"] == level.value for row in data)


@pytest.mark.anyio
async def test_completion_audit_failure_preserves_committed_error(settings, tmp_path, monkeypatch):
    from test_xmp import document

    path = document(tmp_path, '<rdf:Description c:Exposure2012="0"/>')
    server = create_server(replace(settings, level=Level.PATCH, allow_roots=(tmp_path,)))
    append = server.audit.append
    failed = False

    def interrupted(record):
        nonlocal failed
        if record.get("event") == "xmp/write" and record.get("status") == "committed":
            failed = True
        if failed:
            raise OSError("audit device failed")
        append(record)

    monkeypatch.setattr(server.audit, "append", interrupted)
    with pytest.raises(ToolError, match="已原子替换.*备份"):
        await server.call_tool("xmp", {"action": "patch", "path": str(path),
                                       "params": {"Exposure2012": 1}})
    assert b'Exposure2012="1"' in path.read_bytes()
    assert len(list(tmp_path.rglob("*.bak"))) == 1


@pytest.mark.anyio
async def test_batch_audit_failure_preserves_results_and_stops_remaining(settings, tmp_path,
                                                                       monkeypatch):
    from test_xmp import document

    first = document(tmp_path, '<rdf:Description c:Exposure2012="0"/>')
    second = tmp_path / "second.xmp"
    third = tmp_path / "third.xmp"
    original = first.read_bytes()
    second.write_bytes(original)
    third.write_bytes(original)
    server = create_server(replace(settings, level=Level.FULL, allow_roots=(tmp_path,)))
    append = server.audit.append
    failed = False

    def interrupted(record):
        nonlocal failed
        if record.get("path") == str(second) and record.get("status") == "prepared":
            failed = True
        if failed:
            raise OSError("audit device failed")
        append(record)

    monkeypatch.setattr(server.audit, "append", interrupted)
    response = await server.call_tool("xmp", {
        "action": "patch", "paths": [str(first), str(second), str(third)],
        "params": {"Exposure2012": 1},
    })
    assert response.isError
    assert response.structuredContent["audit_status"] == "completion_failed"
    result = response.structuredContent["result"]
    assert [row["status"] for row in result["results"]] == ["ok", "error", "not_attempted"]
    assert result["succeeded"] == 1
    assert result["results"][0]["backup_path"]
    assert first.read_bytes() != original
    assert second.read_bytes() == third.read_bytes() == original


# Independent P8 public-contract oracle; never derive it from production definitions.
P8_RELATIVE_NAMES = ("IncrementalTemperature", "IncrementalTint")
P8_MODE_TARGETS = {"ConvertToGrayscale": True, "LensProfileEnable": 1,
                   "AutoLateralCA": 1, "CameraProfile": 'Film & <Light> "A" \'B\''}
P8_TARGETS = {"IncrementalTemperature": 12, "IncrementalTint": -8, **P8_MODE_TARGETS}
P8_GROUP_ADDITIONS = {"basic": P8_RELATIVE_NAMES,
                      "lens": ("LensProfileEnable", "AutoLateralCA"),
                      "calibration": ("CameraProfile",), "bw": ("ConvertToGrayscale",)}
P8_GROUPS = {**P6_GROUPS, "bw": ("黑白模式", ())}


def p8_assert_parameter_schemas(tools, level):
    assert_m2_tool_surface(tools, level)
    for tool in ("xmp",) + (() if level == Level.READ else ("develop", "workbench")):
        field = "params"
        schema = tools[tool].inputSchema["properties"][field]
        if tool == "xmp":
            # The write branch stays exact; plan_check accepts invalid members for diagnostics.
            schema = tools[tool].inputSchema["allOf"][0]["else"]["properties"][field]
        if "anyOf" in schema:
            schema = next(branch for branch in schema["anyOf"] if branch["type"] == "object")
        jsonschema.Draft202012Validator.check_schema(schema)
        validator = jsonschema.Draft202012Validator(schema)
        assert len(LUA_RANGES + A_RANGES + C_RANGES) == 111 and len(set(B_NAMES)) == 4
        assert len(P8_TARGETS) == 6
        assert schema["maxProperties"] == 121 and schema["additionalProperties"] is False
        assert set(schema["properties"]) == {
            row[0] for row in LUA_RANGES + A_RANGES + C_RANGES} | set(B_NAMES) | set(P8_TARGETS)
        values = {name: minimum for name, minimum, _, _ in LUA_RANGES + A_RANGES + C_RANGES}
        # Schema describes vocabulary; runtime separately rejects mixed WB and >64 writes.
        validator.validate({**values, **dict.fromkeys(B_NAMES, B_TARGET), **P8_TARGETS})
        for name in P8_RELATIVE_NAMES:
            expected = {"type": "integer", "minimum": -100, "maximum": 100}
            actual = schema["properties"][name]
            assert {k: v for k, v in actual.items() if k != "description"} == expected
            assert "bool and float are not accepted" in actual["description"]
            for value in (-100, 0, 100):
                validator.validate({name: value})
            for value in (True, False, -101, 101, "0", None, [], {}, -2.5):
                with pytest.raises(ValidationError):
                    validator.validate({name: value})
        assert schema["properties"]["ConvertToGrayscale"] == {"type": "boolean"}
        for value in (False, True):
            validator.validate({"ConvertToGrayscale": value})
        for value in (0, 1, 0.0, 1.0, "True", None, [], {}):
            with pytest.raises(ValidationError):
                validator.validate({"ConvertToGrayscale": value})
        for name in ("LensProfileEnable", "AutoLateralCA"):
            toggle = schema["properties"][name]
            assert {k: v for k, v in toggle.items() if k != "description"} == {
                "type": "integer", "enum": [0, 1]}
            assert "bool and float are not accepted" in toggle["description"]
            for value in (0, 1):
                validator.validate({name: value})
            for value in (True, False, -1, 2, .5, "1", None, [], {}):
                with pytest.raises(ValidationError):
                    validator.validate({name: value})
        profile = schema["properties"]["CameraProfile"]
        assert (profile["type"], profile["minLength"], profile["maxLength"]) == ("string", 1, 200)
        for value in ("A", "x" * 200, P8_TARGETS["CameraProfile"], "相机  胶片", "a\u00a0b"):
            validator.validate({"CameraProfile": value})
        for value in (None, True, 1, [], {}, "", " ", " leading", "trailing ",
                      "\u2003leading", "trailing\u00a0", "x" * 201,
                      *(f"a{chr(code)}b" for code in (*range(32), 127))):
            with pytest.raises(ValidationError):
                validator.validate({"CameraProfile": value})
        for name, minimum, maximum, _ in LUA_RANGES + A_RANGES + C_RANGES:
            expected = {
                "type": "integer" if name == "PostCropVignetteStyle" else "number",
                "minimum": minimum, "maximum": maximum,
            }
            assert schema["properties"][name] == expected
            for value in (minimum, maximum):
                validator.validate({name: value})
            for value in (True, False, "1", None, [], {}):
                with pytest.raises(ValidationError):
                    validator.validate({name: value})
            for value in (minimum - 1, maximum + 1):
                with pytest.raises(ValidationError):
                    validator.validate({name: value})
        for name in (*EXCLUDED_NAMES, "WhiteBalance", "ToneCurveName2012"):
            with pytest.raises(ValidationError):
                validator.validate({name: 0})
        for name in B_NAMES:
            curve = schema["properties"][name]
            assert curve["type"] == "array"
            for term in (
                "applies only to targets", "Current/historical", "without automatic repair"
            ):
                assert term in curve["description"], (tool, name, term)
            assert curve["minItems"] == 4 and curve["maxItems"] == 128
            assert curve["items"] == {"type": "number", "minimum": 0, "maximum": 255}
            for invalid in (
                None, True, False, "0,0,255,255", {}, [], [[0, 0]], [0, True], [0, "0"]
            ):
                with pytest.raises(ValidationError):
                    validator.validate({name: invalid})
        assert schema["properties"]["PostCropVignetteStyle"]["type"] == "integer"
        for value in (0.5, 0.0000001, 1.0000001):
            with pytest.raises(ValidationError):
                validator.validate({"PostCropVignetteStyle": value})


@pytest.mark.anyio
@pytest.mark.parametrize("level", list(Level))
async def test_global_schemas_match_independent_111_scalar_plus_4_curve_plus_6_oracle(
    settings, level,
):
    server = create_server(replace(settings, level=level, auto_reread=False))
    p8_assert_parameter_schemas({tool.name: tool for tool in await server.list_tools()}, level)


# XML oracle deliberately does not call production parse_xmp/current_params/curves.
B_XML_NS = {"rdf": "http://www.w3.org/1999/02/22-rdf-syntax-ns#",
            "c": "http://ns.adobe.com/camera-raw-settings/1.0/"}


def b_xml_observation(data):
    root = ET.fromstring(data)
    description = root.find(".//rdf:Description", B_XML_NS)
    curves = {}
    for name in B_NAMES:
        elements = description.findall(f"c:{name}", B_XML_NS)
        if not elements:
            continue
        assert len(elements) == 1 and len(elements[0]) == 1
        seq = elements[0].find("rdf:Seq", B_XML_NS)
        assert seq is not None
        assert all(node.tag == "{" + B_XML_NS["rdf"] + "}li" for node in seq)
        curves[name] = [float(coordinate.strip()) for node in seq
                        for coordinate in node.text.split(",")]
        assert len(curves[name]) == 2 * len(seq)
    return description.attrib, curves


@pytest.fixture
def b_service(tmp_path, settings, monkeypatch):
    root = tmp_path / "generated"
    root.mkdir()
    photo = root / "curves.jpg"
    with Image.new("RGB", (32, 16), (80, 120, 160)) as image:
        image.save(photo, "JPEG")
    sidecar = photo.with_name(photo.name + ".xmp")
    scalar_values = {name: 0 for name, _, _, _ in LUA_RANGES + A_RANGES + C_RANGES}
    scalar_values.update(Temp=5500, Tint=10)
    attributes = " ".join(f'c:{"Temperature" if k == "Temp" else k}="{v}"'
                          for k, v in scalar_values.items())
    xml_curves = "".join(f'<c:{name}><rdf:Seq><rdf:li>0, 0</rdf:li>'
                         f'<rdf:li>255, 255</rdf:li></rdf:Seq></c:{name}>' for name in B_NAMES)
    sidecar.write_text(
        f'<x:xmpmeta xmlns:x="adobe:ns:meta/" xmlns:rdf="{B_XML_NS["rdf"]}" '
        f'xmlns:c="{B_XML_NS["c"]}" xmlns:dc="http://purl.org/dc/elements/1.1/">'
        f'<rdf:RDF><rdf:Description {attributes} c:WhiteBalance="As Shot" '
        f'c:ToneCurveName2012="Linear" c:UnknownSetting="preserve">{xml_curves}'
        '<dc:subject><rdf:Bag><rdf:li>keep metadata</rdf:li></rdf:Bag></dc:subject>'
        '</rdf:Description></rdf:RDF></x:xmpmeta>', encoding="utf-8",
    )
    requests = []
    state = SimpleNamespace(plan={"analysis": "offline curve plan", "confidence": "high",
                                  "edits": []})
    async_client = httpx.AsyncClient

    def response(request):
        requests.append(request)
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {
            "content": json.dumps(state.plan),
        }}]})

    def client(**kwargs):
        return async_client(transport=httpx.MockTransport(response), **kwargs)

    def forbidden(*args, **kwargs):
        pytest.fail("Curve public tests must not contact Lightroom, host tools or a real provider")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbidden)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden)
    monkeypatch.setattr(server_module, "BridgeClient", forbidden)
    monkeypatch.setattr(server_module.LightroomRereader, "reread", forbidden)
    monkeypatch.setattr(server_module.ExifTool, "_run", forbidden)
    monkeypatch.setattr(server_module.ExifTool, "metadata", lambda self, path: {"metadata": {}})
    server = create_server(replace(
        settings, level=Level.PATCH, allow_roots=(root,), auto_reread=False))
    return SimpleNamespace(server=server, photo=photo, sidecar=sidecar, root=root,
                           requests=requests, state=state)


@pytest.mark.anyio
@pytest.mark.parametrize("name", B_NAMES)
@pytest.mark.parametrize("other_channels", [False, True], ids=["single-channel", "all-channels"])
async def test_b_public_curve_diff_confirmed_atomic_patch_and_byte_restore(
    b_service, settings, monkeypatch, name, other_channels,
):
    env = b_service
    if not other_channels:
        tree = ET.fromstring(env.sidecar.read_bytes())
        description = tree.find(".//rdf:Description", B_XML_NS)
        for other in set(B_NAMES) - {name}:
            description.remove(description.find("c:" + other, B_XML_NS))
        env.sidecar.write_bytes(ET.tostring(tree))
    original, image_bytes = env.sidecar.read_bytes(), env.photo.read_bytes()
    before_attrs, before_curves = b_xml_observation(original)
    targets = {"Exposure2012": 0.75, "Dehaze": 15, "Temp": 6000, name: list(B_TARGET)}
    replacements = []
    real_replace = writes.os.replace

    def atomic_replace(source, destination):
        assert Path(destination) == env.sidecar
        assert Path(source).parent == env.sidecar.parent
        staged = Path(source).read_bytes()
        replacements.append((env.sidecar.read_bytes(), staged))
        assert any(row.get("status") == "prepared" for row in records(settings.log_dir))
        return real_replace(source, destination)

    monkeypatch.setattr(writes.os, "replace", atomic_replace)
    async with create_connected_server_and_client_session(env.server) as session:
        args = {"action": "diff", "path": str(env.photo), "params": targets}
        diff = await session.call_tool("xmp", args)
        assert not diff.isError, diff.content
        assert diff.structuredContent["after"] == {
            "Exposure2012": "0.75", "Dehaze": "15", "Temperature": "6000", "Tint": "10",
            name: B_TARGET, "WhiteBalance": "Custom", "ToneCurveName2012": "Custom"}
        assert not replacements and env.sidecar.read_bytes() == original
        for confirmation in ({}, {"confirmed": False}, {"confirmed": 1}, {"confirmed": "true"}):
            denied = await session.call_tool("xmp", {**args, "action": "patch", **confirmation})
            assert denied.isError
            if not confirmation:
                assert "confirmation_required" in denied.content[0].text
            assert not replacements and not list(env.root.rglob("*.bak"))
            assert env.sidecar.read_bytes() == original
        patched = await session.call_tool("xmp", {**args, "action": "patch", "confirmed": True})
        assert not patched.isError, patched.content
        result = patched.structuredContent
        assert result["changed"] is True
        assert Path(result["backup_path"]).read_bytes() == original
        assert result["before_revision"] == sha256(original).hexdigest()
        updated = env.sidecar.read_bytes()
        assert replacements == [(original, updated)]
        attrs, curves = b_xml_observation(updated)
        expected_attrs = {**before_attrs, **{"{" + B_XML_NS["c"] + "}" + key: value
                          for key, value in result["after"].items() if key not in B_NAMES}}
        assert attrs == expected_attrs
        assert curves == {**before_curves, name: B_TARGET}
        assert b"keep metadata" in updated
        assert result["after_revision"] == sha256(updated).hexdigest()
        noop = await session.call_tool("xmp", {**args, "action": "patch", "confirmed": True})
        assert not noop.isError and noop.structuredContent["changed"] is False
        assert noop.structuredContent["backup_path"] is None and len(replacements) == 1
        restored = await session.call_tool("xmp", {"action": "restore", "path": str(env.photo),
                                                  "backup_path": result["backup_path"]})
        assert not restored.isError, restored.content
        assert env.sidecar.read_bytes() == original
        assert replacements == [(original, updated), (updated, original)]
        assert Path(restored.structuredContent["backup_path"]).read_bytes() == updated
    assert env.photo.read_bytes() == image_bytes
    assert not list(env.root.glob(".palantir-*.tmp"))


@pytest.mark.anyio
@pytest.mark.parametrize("name", B_NAMES)
@pytest.mark.parametrize("value", B_BAD_TARGETS)
async def test_b_public_xmp_invalid_curve_rejects_whole_mixed_patch_before_backup(
    b_service, name, value,
):
    original = b_service.sidecar.read_bytes()
    params = {"Dehaze": 10, name: value}
    with pytest.raises((ValidationError, ValueError, ToolError)):
        await b_service.server.call_tool("xmp", {"action": "patch", "path": str(b_service.photo),
                                                "params": params, "confirmed": True})
    assert b_service.sidecar.read_bytes() == original
    assert not list(b_service.root.rglob("*.bak"))
    assert not b_service.requests


@pytest.mark.anyio
@pytest.mark.parametrize("name,minimum,maximum,step", A_RANGES)
async def test_b_xmp_scalar_paths_keep_steps_and_do_not_accept_confirmation(
    b_service, name, minimum, maximum, step,
):
    env = b_service
    original = env.sidecar.read_bytes()
    before_attrs, before_curves = b_xml_observation(original)
    args = {"action": "patch", "path": str(env.photo), "params": {name: maximum}}
    async with create_connected_server_and_client_session(env.server) as session:
        for extra in ({"confirmed": True}, {"confirmed": False}, {"confirmed": None}):
            assert (await session.call_tool("xmp", {**args, **extra})).isError
        for invalid in (
            True, "1", None, [], {}, minimum - step, maximum + step, minimum + step / 2
        ):
            bad = {**args, "confirmed": True, "params": {B_NAMES[0]: B_TARGET, name: invalid}}
            assert (await session.call_tool("xmp", bad)).isError
            assert env.sidecar.read_bytes() == original and not list(env.root.rglob("*.bak"))
        result = await session.call_tool("xmp", args)
        assert not result.isError, result.content
        attrs, curves = b_xml_observation(env.sidecar.read_bytes())
        assert curves == before_curves
        assert attrs == {**before_attrs, "{" + B_XML_NS["c"] + "}" + name: str(maximum)}
        restored = await session.call_tool("xmp", {
            "action": "restore", "path": str(env.photo),
            "backup_path": result.structuredContent["backup_path"]})
        assert not restored.isError and env.sidecar.read_bytes() == original


def p6_content(result):
    return result.structuredContent if hasattr(result, "structuredContent") else result[1]


@pytest.mark.anyio
@pytest.mark.parametrize("size", [None, 1, 16, 4096])
async def test_p6_histogram_public_size_policy_and_read_only(settings, tmp_path, size, monkeypatch):
    from test_images import assert_histogram_counts

    photo = tmp_path / "histogram.jpg"
    Image.new("RGB", (32, 16), (100, 100, 100)).save(photo, "JPEG")
    before = photo.read_bytes(), photo.stat().st_mtime_ns
    monkeypatch.setattr(server_module.ExifTool, "_run", lambda *a: pytest.fail("no process"))
    server = create_server(replace(settings, allow_roots=(tmp_path,)))
    args = {"action": "histogram", "path": str(photo), "display": False}
    if size is not None:
        args["size"] = size
    result = await server.call_tool("image", args)
    data = p6_content(result)
    assert_histogram_counts(data)
    assert data["requested_long_edge"] == (1024 if size is None else size)
    assert max(data["analyzed_width"], data["analyzed_height"]) <= (size or 1024)
    assert all(block.type == "text" for block in result.content)
    assert (photo.read_bytes(), photo.stat().st_mtime_ns) == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["histogram.jpg", "logs"]


@pytest.mark.anyio
@pytest.mark.parametrize("extra", [dict(size=0), dict(size=4097), dict(size=True), dict(size="16"),
                                  dict(size=1.5), dict(display=True), dict(display="true"),
                                  dict(display=1)])
async def test_p6_histogram_bad_size_and_display_rejected_before_access(
    settings, monkeypatch, extra,
):
    monkeypatch.setattr(server_module.FilePolicy, "image", lambda *a: pytest.fail("file accessed"))
    server = create_server(settings)
    with pytest.raises((ValidationError, ValueError, ToolError)):
        await server.call_tool("image", {"action": "histogram", "path": "/synthetic.jpg", **extra})


@pytest.mark.anyio
async def test_p6_histogram_obeys_roots_file_size_and_configured_long_edge(settings, tmp_path):
    photo = tmp_path / "outside.jpg"
    Image.new("RGB", (8, 8)).save(photo, "JPEG")
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    server = create_server(replace(settings, allow_roots=(allowed,)))
    with pytest.raises(ToolError, match="allow-root"):
        await server.call_tool("image", {"action": "histogram", "path": str(photo)})
    server = create_server(replace(settings, max_image_bytes=1, max_thumbnail_size=64))
    with pytest.raises(ToolError, match="文件大小"):
        await server.call_tool("image", {"action": "histogram", "path": str(photo), "size": 64})
    with pytest.raises(ValidationError):
        await server.call_tool("image", {"action": "histogram", "path": str(photo), "size": 65})
    server = create_server(replace(settings, max_thumbnail_size=4))
    result = p6_content(await server.call_tool(
        "image", {"action": "histogram", "path": str(photo)}))
    assert result["requested_long_edge"] == 4
    assert (result["analyzed_width"], result["analyzed_height"]) == (4, 4)


def p8_assert_list_params(result, group=None):
    assert len(result["groups"]) == 17
    assert result["groups"] == [
        {"id": key, "label": label, "count": len(names) + len(P8_GROUP_ADDITIONS.get(key, ()))}
        for key, (label, names) in P8_GROUPS.items()]
    assert sum(item["count"] for item in result["groups"]) == 121
    expected = {
        "parameters": [row[0] for row in LUA_RANGES + A_RANGES + C_RANGES],
        "curve_parameters": list(B_NAMES), "relative_wb_parameters": list(P8_RELATIVE_NAMES),
        "mode_parameters": list(P8_MODE_TARGETS),
    }
    if group is None:
        assert [len(result[key]) for key in expected] == [111, 4, 2, 4]
    else:
        names = set(P8_GROUPS[group][1] + P8_GROUP_ADDITIONS.get(group, ()))
        expected = {key: [name for name in values if name in names]
                    for key, values in expected.items()}
    seen = []
    for key, names in expected.items():
        assert [entry["name"] for entry in result[key]] == names
        for entry in result[key]:
            identifier = next(g for g, (_, old) in P8_GROUPS.items()
                              if entry["name"] in old + P8_GROUP_ADDITIONS.get(g, ()))
            assert entry["group"] == identifier
            assert entry["group_label"] == P8_GROUPS[identifier][0]
        seen.extend(names)
    assert len(seen) == len(set(seen))
    assert result["semantics"]["supporting_fields"] == ["WhiteBalance", "ToneCurveName2012"]


@pytest.mark.anyio
@pytest.mark.parametrize("level", list(Level))
async def test_p6_list_params_groups_public_contract(settings, level):
    server = create_server(replace(settings, level=level))
    all_params = p6_content(await server.call_tool("xmp", {"action": "list_params"}))
    p8_assert_list_params(all_params)
    assert all_params["writes_enabled"] is False
    for group in P8_GROUPS:
        result = p6_content(await server.call_tool(
            "xmp", {"action": "list_params", "group": group}))
        p8_assert_list_params(result, group)
        for key in ("groups", "source", "semantics", "writes_enabled"):
            assert result[key] == all_params[key]
    with pytest.raises(ToolError, match="合法组名"):
        await server.call_tool("xmp", {"action": "list_params", "group": "unknown"})


@pytest.fixture
def p6_disk_free_server(settings, tmp_path, monkeypatch):
    """Guard OS writes, file APIs, audit, processes, sockets and every LR route."""
    import builtins
    import io
    import os
    import socket

    from palantir_mcp.bridge import BridgeClient

    def forbidden(*args, **kwargs):
        pytest.fail("plan_check attempted a write, audit, process, network or LR call")

    def create(level, *, forbid_reads=False, **overrides):
        server = create_server(replace(settings, level=level, **overrides))
        for cls, methods in ((server_module.XmpWriter, ("diff", "patch", "restore", "locked")),
                             (server_module.SidecarSynchronizer, ("sync",)),
                             (server_module.LightroomRereader, ("reread",)),
                             (BridgeClient, ("call",)),
                             (server_module.ExifTool, ("_run",)),
                             (subprocess, ("run", "Popen")),
                             (socket.socket, ("connect", "connect_ex")),
                             (os, ("write", "mkdir", "replace", "rename", "unlink", "remove"))):
            for method in methods:
                monkeypatch.setattr(cls, method, forbidden)
        monkeypatch.setattr(server.audit, "append", forbidden)
        for module in (builtins, io):
            original = module.open

            def checked_open(file, mode="r", *args, _original=original, **kwargs):
                if forbid_reads or any(char in mode for char in "wax+"):
                    forbidden()
                return _original(file, mode, *args, **kwargs)

            monkeypatch.setattr(module, "open", checked_open)
        original_os_open = os.open

        def checked_os_open(path, flags, *args, **kwargs):
            write_flags = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
            if forbid_reads or flags & write_flags:
                forbidden()
            return original_os_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(os, "open", checked_os_open)
        if forbid_reads:
            monkeypatch.setattr(server_module.FilePolicy, "sidecar", forbidden)
            monkeypatch.setattr(server_module, "read_xmp", forbidden)
        return server

    return create


@pytest.mark.anyio
@pytest.mark.parametrize("level", list(Level))
async def test_p6_plan_check_static_all_diagnostics_zero_disk_and_lr(p6_disk_free_server, level):
    server = p6_disk_free_server(level, forbid_reads=True)
    args = {"action": "plan_check", "params": {
        "Exposure2012": 1, "Temp": 6000, B_NAMES[0]: B_TARGET,
        "Contrast2012": True, "Highlights2012": float("nan"), "Shadows2012": float("inf"),
        "Whites2012": 101, "Blacks2012": .5, B_NAMES[1]: [0, 0, 255],
        "WhiteBalance": "Custom", "ToneCurveName2012": "Custom", "unknown": 0,
    }}
    result = p6_content(await server.call_tool("xmp", args))
    assert not result["ok"] and result["read_only"] and not result["writes_performed"]
    assert [p["param"] for p in result["valid"]] == ["Exposure2012", "Temp", B_NAMES[0]]
    assert [p["param"] for p in result["rejected"]] == list(args["params"])[3:]
    assert result["requires_human_confirmation"] and "4 点" in result["confirmation_reasons"][0]
    assert all("current" not in item and "changed" not in item for item in result["valid"])
    json.dumps(result, allow_nan=False)


@pytest.mark.anyio
@pytest.mark.parametrize("level", list(Level))
@pytest.mark.parametrize("incremental", [False, True])
async def test_p6_plan_check_sidecar_current_and_wb_zero_writes(
    p6_disk_free_server, tmp_path, level, incremental,
):
    from test_xmp import document

    extra = ' c:IncrementalTint="0"' if incremental else ''
    path = document(tmp_path, '<rdf:Description c:Exposure2012="0" c:Contrast2012="10" '
                    f'c:Temperature="5500" c:Tint="10"{extra}/>')
    original = path.read_bytes(), path.stat().st_mtime_ns
    server = p6_disk_free_server(level)
    result = p6_content(await server.call_tool("xmp", {
        "action": "plan_check", "path": str(path),
        "params": {"Exposure2012": 1, "Contrast2012": 10, "Temp": 6000, "Tint": 10},
    }))
    assert result["ok"] is (not incremental)
    assert [p["changed"] for p in result["valid"]][:2] == [True, False]
    assert [p["current"] for p in result["valid"]][:2] == [0, 10]
    if incremental:
        assert [p["param"] for p in result["rejected"]] == ["Temp", "Tint"]
    else:
        assert [p["changed"] for p in result["valid"]] == [True, False, True, False]
    assert (path.read_bytes(), path.stat().st_mtime_ns) == original
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.anyio
@pytest.mark.parametrize("level", list(Level))
@pytest.mark.parametrize("extra", [{"backup_path": "bad"}, {"backup_path": None}, {"paths": []},
                                  {"paths": None}, {"confirmed": True}, {"group": "basic"},
                                  {"params": None}, {"params": []}, {"params": True}])
async def test_p6_plan_check_invalid_envelope_zero_disk(p6_disk_free_server, level, extra):
    server = p6_disk_free_server(level, forbid_reads=True)
    with pytest.raises((ValidationError, ToolError, ValueError)):
        await server.call_tool("xmp", {
            "action": "plan_check", "params": {"Exposure2012": 1}, **extra})
    with pytest.raises((ValidationError, ToolError, ValueError)):
        await server.call_tool("xmp", {"action": "plan_check"})


@pytest.mark.anyio
async def test_p6_read_plan_available_but_patch_restore_still_denied(settings, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("read permission reached write machinery")

    monkeypatch.setattr(server_module.XmpWriter, "patch", forbidden)
    monkeypatch.setattr(server_module.XmpWriter, "restore", forbidden)
    server = create_server(settings)
    result = p6_content(await server.call_tool("xmp", {"action": "plan_check",
                                                      "params": {"Exposure2012": 1}}))
    assert result["ok"]
    for args in ({"action": "patch", "path": "/not-read.xmp", "params": {"Exposure2012": 1}},
                 {"action": "restore", "path": "/not-read.xmp", "backup_path": "/not-read.bak"}):
        with pytest.raises(ValidationError):
            await server.call_tool("xmp", args)


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["missing", "relative", "bad-xml", "oversized",
                                  "outside", "symlink"])
async def test_p6_plan_check_path_policy_failures_never_write(p6_disk_free_server, tmp_path, case):
    from test_xmp import document

    path = document(tmp_path, '<rdf:Description c:Exposure2012="0"/>')
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    options = {}
    if case == "missing":
        path = tmp_path / "missing.xmp"
    elif case == "bad-xml":
        path.write_text("<broken")
    elif case == "oversized":
        options["max_xmp_bytes"] = 1
    elif case in {"outside", "symlink"}:
        options["allow_roots"] = (allowed,)
        if case == "symlink":
            link = allowed / "escaped.xmp"
            link.symlink_to(path)
            path = link
    server = p6_disk_free_server(Level.READ, **options)
    with pytest.raises((ToolError, ValueError)):
        await server.call_tool("xmp", {"action": "plan_check", "params": {"Exposure2012": 1},
                                       "path": "relative.xmp" if case == "relative" else str(path)})


@pytest.mark.anyio
async def test_p6_public_plan_many_invalid_items_do_not_abort_valid_batches(p6_disk_free_server):
    server = p6_disk_free_server(Level.READ, forbid_reads=True)
    targets = {name: minimum for name, minimum, _, _ in LUA_RANGES + A_RANGES + C_RANGES}
    targets.update({f"invalid_{i}": 1 for i in range(10)})
    result = p6_content(await server.call_tool("xmp", {"action": "plan_check", "params": targets}))
    assert not result["ok"] and len(result["valid"]) == 111 and len(result["rejected"]) == 10
    assert [len(batch) for batch in result["batches"]] == [64, 47]
    assert result["max_plan_items"] == 64 and result["needs_batching"] is True
    empty = p6_content(await server.call_tool("xmp", {"action": "plan_check", "params": {},
                                                    "path": None}))
    assert empty["ok"] is False and empty["valid"] == empty["rejected"] == empty["batches"] == []


@pytest.mark.anyio
async def test_p6_public_plan_point_curve_reads_xmp_but_never_repairs_history(
    p6_disk_free_server, tmp_path,
):
    from test_params import b_curve_xml
    from test_xmp import document

    history = [0, 12, 64, 100, 128, 50, 255, 200]
    path = document(tmp_path, '<rdf:Description c:ToneCurveName2012="Linear">'
                    + b_curve_xml(B_NAMES[0], history) + '</rdf:Description>')
    original = path.read_bytes()
    server = p6_disk_free_server(Level.PATCH)
    result = p6_content(await server.call_tool("xmp", {"action": "plan_check", "path": str(path),
        "params": {B_NAMES[0]: B_TARGET, B_NAMES[1]: B_TARGET}}))
    assert not result["ok"] and len(result["valid"]) == 1
    assert result["valid"][0]["current"] == history
    assert result["valid"][0]["changed"] is True
    assert result["rejected"][0]["param"] == B_NAMES[1]
    assert result["requires_human_confirmation"] is True
    assert "4 点" in result["confirmation_reasons"][0]
    assert path.read_bytes() == original


def p8_invalid_targets():
    cases = [(name, value) for name in P8_RELATIVE_NAMES
             for value in (True, False, 0.0, 1.0, -101, 101, "0", None)]
    cases += [(name, value) for name in ("LensProfileEnable", "AutoLateralCA")
              for value in (True, False, 0.0, 1.0, -1, 2, "1", None)]
    cases += [("ConvertToGrayscale", value) for value in (0, 1, 0.0, 1.0, "True", None)]
    cases += [("CameraProfile", value) for value in (
        True, 1, "", " leading", "trailing ", "bad\nprofile", "bad\x00profile", "x" * 201)]
    return [{"Exposure2012": 1, name: value} for name, value in cases]


def p8_write_arguments(tool, path, targets):
    args = {"action": {"xmp": "patch", "develop": "apply", "workbench": "edit"}[tool],
            "path": str(path), "params": targets}
    if tool != "xmp":
        args.update(request_id="p8-offline-request", expected_token="p8-offline-token")
    if tool == "workbench":
        args.update(session_id="p8-session", candidate_id="p8-candidate")
    return args


@pytest.mark.anyio
@pytest.mark.parametrize("tool", ["xmp", "develop", "workbench"])
async def test_p8_runtime_rejects_types_mixed_wb_and_65_before_access(settings, monkeypatch, tool):
    server = create_server(replace(settings, level=Level.PATCH, auto_reread=False))
    reached = Mock(side_effect=AssertionError("P8 invalid request reached IO"))
    monkeypatch.setattr(server_module.FilePolicy, "check", reached)
    monkeypatch.setattr(server_module, "BridgeClient", reached)
    monkeypatch.setattr(server_module.XmpWriter, "patch", reached)
    oversized = dict((name, low) for name, low, _, _ in
                     (LUA_RANGES + A_RANGES + C_RANGES)[:65])
    for targets in p8_invalid_targets() + [
        {"Temp": 5500, "IncrementalTint": 0, "Exposure2012": 1}, oversized,
    ]:
        args = p8_write_arguments(tool, "/not-opened/synthetic.NEF", targets)
        with pytest.raises(ValidationError):
            await server.call_tool(tool, args)
    reached.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("dependent,mode,enabled,disabled", [
    ("GrayMixerRed", "ConvertToGrayscale", True, False),
    ("LensProfileDistortionScale", "LensProfileEnable", 1, 0),
    ("LensProfileVignettingScale", "LensProfileEnable", 1, 0),
])
async def test_p8_public_plan_conditional_dependencies_use_effective_mode(
    p6_disk_free_server, tmp_path, dependent, mode, enabled, disabled,
):
    from test_xmp import document

    path = document(tmp_path, f'<rdf:Description c:{dependent}="0" c:{mode}="{enabled}"/>')
    original = path.read_bytes(), path.stat().st_mtime_ns
    server = p6_disk_free_server(Level.READ)
    for current, override, warns in (
        (False, None, True), (False, disabled, True), (False, enabled, False),
        (True, None, False), (True, disabled, True), (True, enabled, False),
    ):
        targets = {dependent: 20}
        if override is not None:
            targets[mode] = override
        args = {"action": "plan_check", "params": targets}
        if current:
            args["path"] = str(path)
        result = p6_content(await server.call_tool("xmp", args))
        assert result["ok"] and result["rejected"] == []
        assert result["read_only"] and result["writes_performed"] is False
        hints = [hint for hint in result["advisories"] if mode in hint]
        assert len(hints) == int(warns)
        if warns:
            assert "依赖" in hints[0] and "建议" in hints[0] and "未开放" not in hints[0]
        assert result["requires_human_confirmation"] is False
    assert (path.read_bytes(), path.stat().st_mtime_ns) == original
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.anyio
@pytest.mark.parametrize("name,target", [("Temp", 6000), ("Tint", 15),
                                         ("IncrementalTemperature", 10), ("IncrementalTint", -10)])
async def test_p8_public_plan_single_wb_pairing_and_mixed_request_fail_closed(
    p6_disk_free_server, tmp_path, name, target,
):
    from test_xmp import document

    relative = name in P8_RELATIVE_NAMES
    attrs = ('c:IncrementalTemperature="0" c:IncrementalTint="0"' if relative
             else 'c:Temperature="5500" c:Tint="0"')
    path = document(tmp_path, f'<rdf:Description {attrs} c:Exposure2012="0"/>')
    original = path.read_bytes(), path.stat().st_mtime_ns
    server = p6_disk_free_server(Level.READ)
    for current in (False, True):
        args = {"action": "plan_check", "params": {name: target}}
        if current:
            args["path"] = str(path)
        result = p6_content(await server.call_tool("xmp", args))
        assert result["ok"] and result["rejected"] == []
        assert [item["param"] for item in result["valid"]] == [name]
        hints = " ".join(result["advisories"])
        assert "联动配对" in hints and "WhiteBalance=Custom" in hints
        if relative:
            assert "不是累加 delta" in hints
        if current:
            assert result["valid"][0]["current"] == (5500 if name == "Temp" else 0)
            assert result["valid"][0]["changed"] is True
        conflict = "Temp" if relative else "IncrementalTint"
        # Presence must reject both WB entries even when the conflicting value is malformed.
        for invalid in (0, None, True):
            mixed = {name: target, conflict: invalid, "Exposure2012": 1}
            checked = p6_content(await server.call_tool("xmp", {**args, "params": mixed}))
            assert checked["ok"] is False
            assert [item["param"] for item in checked["rejected"]] == [name, conflict]
            assert all("互斥冲突" in item["reason"] for item in checked["rejected"])
            assert [item["param"] for item in checked["valid"]] == ["Exposure2012"]
            assert checked["batches"] == [["Exposure2012"]]
            assert checked["read_only"] and checked["writes_performed"] is False
    assert (path.read_bytes(), path.stat().st_mtime_ns) == original
    assert list(tmp_path.iterdir()) == [path]


async def p7a_call(client, tool, args):
    # Raw tools/call avoids ClientSession's automatic tools/list for output schema caching.
    # Discovery has its own legacy audit and must not be counted as a preset action write.
    return await client.send_request(
        ClientRequest(CallToolRequest(method="tools/call",
                                      params=CallToolRequestParams(name=tool, arguments=args))),
        CallToolResult,
    )


def p7a_xmp_tree(tmp_path):
    """Only synthetic XMP, with canonical tmp paths (macOS /var may itself be a link)."""
    base = tmp_path.resolve()
    root = base / "presets"
    nested = root / "nested"
    nested.mkdir(parents=True)
    preset = root / "Alpha.xmp"
    second = nested / "Beta.XMP"
    target = base / "target.xmp"
    curves = ''.join(
        f'<c:{name}><rdf:Seq><rdf:li>0, 0</rdf:li><rdf:li>255, 255</rdf:li>'
        f'</rdf:Seq></c:{name}>' for name in B_NAMES)
    header = f'<rdf:RDF xmlns:rdf="{B_XML_NS["rdf"]}" xmlns:c="{B_XML_NS["c"]}">'
    for path, name, exposure in ((preset, "Alpha", 1), (second, "Beta", 2)):
        path.write_text(
            header + '<rdf:Description c:PresetType="Normal" c:ProcessVersion="11.0" '
            f'c:UUID="0123456789ABCDEF0123456789ABCDEF" c:Exposure2012="{exposure}" '
            'c:Contrast2012="10" c:Temperature="6000" c:Tint="10" '
            'c:WhiteBalance="Custom" c:ToneCurveName2012="Custom">'
            f'<c:Name><rdf:Alt><rdf:li xml:lang="x-default">{name}</rdf:li></rdf:Alt></c:Name>'
            + curves + '</rdf:Description></rdf:RDF>', encoding="utf-8")
    target.write_text(
        header + '<rdf:Description c:Exposure2012="0" c:Contrast2012="10" '
        'c:Temperature="5500" c:Tint="10" c:WhiteBalance="As Shot" '
        'c:ToneCurveName2012="Custom">' + curves + '</rdf:Description></rdf:RDF>',
        encoding="utf-8")
    return SimpleNamespace(base=base, root=root, preset=preset, second=second, target=target)


def p7a_tree_snapshot(root):
    """Include directories, symlinks, inode/mode/mtime and all bytes, but not read atime."""
    result = {}
    for path in [root, *sorted(root.rglob("*"))]:
        info = path.lstat()
        payload = (str(path.readlink()) if path.is_symlink() else
                   path.read_bytes() if path.is_file() else None)
        result[str(path.relative_to(root))] = (
            info.st_mode, info.st_ino, info.st_size, info.st_mtime_ns, payload)
    return result


def p7a_requests(env):
    return [
        ("catalog", {"action": "list_presets", "directory": str(env.root), "query": None}),
        ("catalog", {"action": "list_presets", "directory": str(env.root),
                     "query": "aLPHa", "limit": 1, "offset": 0}),
        ("catalog", {"action": "list_presets", "directory": str(env.root),
                     "limit": 500, "offset": 10_000}),
        ("catalog", {"action": "list_presets", "directory": str(env.root),
                     "query": "x" * 255, "limit": 1, "offset": 1}),
        ("xmp", {"action": "get_preset", "path": str(env.preset)}),
        ("xmp", {"action": "compare_preset", "path": str(env.preset),
                 "target_path": str(env.target)}),
    ]


def p7a_invalid_envelopes():
    """The same independent envelope oracle drives schema, in-process and stdio tests."""
    cases = []
    bases = [
        ("catalog", {"action": "list_presets", "directory": "/not-opened/presets"},
         ("directory",)),
        ("xmp", {"action": "get_preset", "path": "/not-opened/preset.xmp"}, ("path",)),
        ("xmp", {"action": "compare_preset", "path": "/not-opened/preset.xmp",
                 "target_path": "/not-opened/target.xmp"}, ("path", "target_path")),
    ]
    for tool, base, required in bases:
        for field in required:
            cases.append((tool, {key: value for key, value in base.items() if key != field}))
            for value in (None, False, 1, [], {}, "", " \t\n", "bad\x00path", "x" * 4097):
                cases.append((tool, {**base, field: value}))
        unrelated = ("path", "target_path", "dry_run", "confirmed_selected_path", "params",
                     "paths", "backup_path", "confirmed", "group", "level", "unknown")
        if tool == "xmp":
            unrelated += ("directory", "query", "limit", "offset")
        for field in sorted(set(unrelated) - base.keys()):
            for value in (None, False, "unrelated"):
                cases.append((tool, {**base, field: value}))
        if tool == "catalog":
            for field, values in (
                ("query", (False, 1, [], {}, "", " \t", "a\x00b", "x" * 256)),
                ("limit", (None, False, True, 0, -1, 501, 1.5, "1", [], {})),
                ("offset", (None, False, True, -1, 10_001, .5, "0", [], {})),
            ):
                cases.extend((tool, {**base, field: value}) for value in values)
    return cases


def p7a_assert_schema(tools, level):
    assert_m2_tool_surface(tools, level)
    assert tools["catalog"].inputSchema["properties"]["action"]["enum"] == (
        ["list_photos", "find_photo", "list_presets"]
        + ([] if level == Level.READ else ["reread"]))
    schemas = {name: tool.inputSchema for name, tool in tools.items()}
    for schema in schemas.values():
        jsonschema.Draft202012Validator.check_schema(schema)
    valid = [
        ("catalog", {"action": "list_presets", "directory": "/presets", "query": None}),
        ("catalog", {"action": "list_presets", "directory": "x" * 4096,
                     "query": "x" * 255, "limit": 1, "offset": 0}),
        ("catalog", {"action": "list_presets", "directory": "/presets",
                     "limit": 500, "offset": 10_000}),
        ("xmp", {"action": "get_preset", "path": "x" * 4096}),
        ("xmp", {"action": "compare_preset", "path": "/preset.xmp",
                 "target_path": "x" * 4096}),
    ]
    for tool, args in valid:
        jsonschema.validate(args, schemas[tool])
    for tool, args in p7a_invalid_envelopes():
        with pytest.raises(ValidationError):
            jsonschema.validate(args, schemas[tool])
    for action in schemas["xmp"]["properties"]["action"]["enum"]:
        if action == "compare_preset":
            continue
        with pytest.raises(ValidationError):
            jsonschema.validate({"action": action, "path": "/preset.xmp", "target_path": None},
                                schemas["xmp"])
    if level == Level.READ:
        for action in ("diff", "patch", "restore"):
            with pytest.raises(ValidationError):
                jsonschema.validate({"action": action, "path": "/target.xmp"}, schemas["xmp"])


@pytest.mark.anyio
@pytest.mark.parametrize("level", list(Level))
async def test_p7a_schema_is_strict_at_all_levels(settings, level):
    server = create_server(replace(settings, level=level))
    p7a_assert_schema({tool.name: tool for tool in await server.list_tools()}, level)


@pytest.mark.anyio
@pytest.mark.parametrize("level", list(Level))
@pytest.mark.parametrize("allowed", [False, True])
async def test_p7a_public_reads_delegate_without_audit_or_disk_writes(
    settings, tmp_path, monkeypatch, level, allowed,
):
    env = p7a_xmp_tree(tmp_path)
    configured = replace(settings, level=level, auto_reread=False,
                         allow_roots=(env.base,) if allowed else ())
    server = create_server(configured)
    before = p7a_tree_snapshot(env.base)

    def forbidden(*args, **kwargs):
        pytest.fail("preset read reached audit, writer, catalog, process or Lightroom")

    for cls, methods in (
        (server_module.XmpWriter, ("diff", "patch", "restore", "locked")),
        (server_module.Catalog, ("scan",)),
        (server_module.LightroomRereader, ("reread",)),
        (server_module.SidecarSynchronizer, ("sync",)),
        (server_module.BridgeClient, ("call",)),
        (server_module.ExifTool, ("_run",)),
        (subprocess, ("run", "Popen")),
    ):
        for method in methods:
            monkeypatch.setattr(cls, method, forbidden)
    monkeypatch.setattr(server.audit, "append", forbidden)
    service = server_module.Presets(configured)
    async with create_connected_server_and_client_session(server) as client:
        for tool, args in p7a_requests(env):
            if tool == "catalog":
                expected = service.scan(args["directory"], args.get("query"),
                                        args.get("limit", 100), args.get("offset", 0))
            elif args["action"] == "get_preset":
                expected = service.get(args["path"])
            else:
                expected = service.compare(args["path"], args["target_path"])
            result = await p7a_call(client, tool, args)
            assert not result.isError, result.content
            # Parser semantics belong to Presets; this asserts exact public forwarding.
            assert result.structuredContent == expected
            assert p7a_tree_snapshot(env.base) == before


@pytest.mark.anyio
@pytest.mark.parametrize("level", list(Level))
async def test_p7a_invalid_envelopes_never_access_files_or_audit(settings, monkeypatch, level):
    server = create_server(replace(settings, level=level))
    reached = []

    def forbidden(*args, **kwargs):
        reached.append(True)
        pytest.fail("invalid preset envelope reached a service or audit")

    monkeypatch.setattr(server.audit, "append", forbidden)
    for method in ("scan", "get", "compare"):
        monkeypatch.setattr(server_module.Presets, method, forbidden)
    for tool, args in p7a_invalid_envelopes() + [
        ("catalog", {"action": "list_presets", "directory": "/not-opened", "limit": 1.0}),
        ("catalog", {"action": "list_presets", "directory": "/not-opened", "offset": 0.0}),
    ]:
        with pytest.raises((ValidationError, ToolError, ValueError)):
            await server.call_tool(tool, args)
    assert not reached


@pytest.mark.anyio
@pytest.mark.parametrize("level", list(Level))
async def test_p7a_bad_paths_symlink_chains_and_parser_errors_are_disk_free(
    settings, tmp_path, monkeypatch, level,
):
    env = p7a_xmp_tree(tmp_path)
    alias = env.base / "alias"
    alias.symlink_to(env.root, target_is_directory=True)
    linked = env.root / "linked.xmp"
    linked.symlink_to(env.preset)
    broken = env.root / "broken.xmp"
    broken.write_text("<broken")
    outside = env.base / "outside.xmp"
    outside.write_bytes(env.target.read_bytes())
    server = create_server(replace(settings, level=level, allow_roots=(env.root,)))
    before = p7a_tree_snapshot(env.base)
    monkeypatch.setattr(server.audit, "append", lambda *a: pytest.fail("preset error audit"))
    for tool, args in [
        ("catalog", {"action": "list_presets", "directory": str(alias)}),
        ("catalog", {"action": "list_presets", "directory": "relative"}),
        ("catalog", {"action": "list_presets", "directory": str(env.base)}),
        ("catalog", {"action": "list_presets", "directory": str(env.base / "absent")}),
        *[("xmp", {"action": "get_preset", "path": str(path)}) for path in (
            linked, alias / env.preset.name, broken, outside, env.root / "missing.xmp",
            env.root, "relative.xmp")],
        *[("xmp", {"action": "compare_preset", "path": str(env.preset),
                   "target_path": str(path)}) for path in (
            linked, alias / env.preset.name, outside, broken, env.root / "missing.xmp")],
        ("xmp", {"action": "compare_preset", "path": str(linked),
                 "target_path": str(env.preset)}),
    ]:
        with pytest.raises((ToolError, ValueError)):
            await server.call_tool(tool, args)
        assert p7a_tree_snapshot(env.base) == before
    # A malformed member is isolated during discovery rather than aborting safe entries.
    actual = p6_content(await server.call_tool("catalog", {
        "action": "list_presets", "directory": str(env.root)}))
    assert actual == server_module.Presets(
        replace(settings, level=level, allow_roots=(env.root,))).scan(str(env.root))
    assert p7a_tree_snapshot(env.base) == before


@pytest.mark.anyio
@pytest.mark.parametrize("level", list(Level))
async def test_p7a_legacy_catalog_validation_and_audit_stay_intact(settings, monkeypatch, level):
    server = create_server(replace(settings, level=level))
    reached = []

    def forbidden(*args, **kwargs):
        reached.append(True)
        pytest.fail("invalid legacy catalog envelope reached IO")

    monkeypatch.setattr(server_module.Catalog, "scan", forbidden)
    monkeypatch.setattr(server_module.LightroomRereader, "reread", forbidden)
    invalid = [
        {"action": "list_photos"}, {"action": "find_photo", "directory": "/not-opened"},
        {"action": "list_photos", "directory": "/not-opened", "query": "alpha"},
        {"action": "list_photos", "directory": "/not-opened", "dry_run": False},
        {"action": "find_photo", "directory": "/not-opened", "query": "alpha", "path": "/x"},
        {"action": "reread", "path": "/not-opened.nef", "directory": "/not-opened"},
        {"action": "reread", "path": "/not-opened.nef", "limit": 1},
        {"action": "list_photos", "directory": "/not-opened", "target_path": None},
    ]
    for args in invalid:
        with pytest.raises((ValidationError, ToolError, ValueError)):
            await server.call_tool("catalog", args)
    assert not reached
    data = records(settings.log_dir)
    assert [row["status"] for row in data] == ["started", "error"] * len(invalid)


@pytest.mark.anyio
async def test_p7a_read_gate_still_denies_all_xmp_writes(settings, tmp_path, monkeypatch):
    env = p7a_xmp_tree(tmp_path)
    server = create_server(replace(settings, allow_roots=(env.base,), auto_reread=False))
    for method in ("diff", "patch", "restore"):
        monkeypatch.setattr(server_module.XmpWriter, method,
                            lambda *a: pytest.fail("READ reached writer"))
    before = env.target.read_bytes(), env.target.stat().st_mtime_ns
    for action in ("diff", "patch", "restore"):
        args = {"action": action, "path": str(env.target)}
        args.update({"backup_path": str(env.preset)} if action == "restore"
                    else {"params": {"Exposure2012": 1}})
        with pytest.raises(ValidationError):
            await server.call_tool("xmp", args)
    assert (env.target.read_bytes(), env.target.stat().st_mtime_ns) == before
    assert [row["status"] for row in records(settings.log_dir)] == ["started", "error"] * 3


@pytest.mark.anyio
@pytest.mark.parametrize("level", list(Level))
@pytest.mark.parametrize("action", ["get_preset", "compare_preset"])
async def test_p7a_xmp_size_limit_errors_never_write_or_audit(
    settings, tmp_path, monkeypatch, level, action,
):
    env = p7a_xmp_tree(tmp_path)
    server = create_server(replace(settings, level=level, max_xmp_bytes=1))
    before = p7a_tree_snapshot(env.base)
    monkeypatch.setattr(server.audit, "append", lambda *a: pytest.fail("preset size audit"))
    args = {"action": action, "path": str(env.preset)}
    if action == "compare_preset":
        args["target_path"] = str(env.target)
    with pytest.raises((ToolError, ValueError)):
        await server.call_tool("xmp", args)
    assert p7a_tree_snapshot(env.base) == before


@pytest.mark.anyio
@pytest.mark.parametrize("level", list(Level))
async def test_p7a_new_target_path_never_widens_legacy_xmp_actions(settings, monkeypatch, level):
    server = create_server(replace(settings, level=level))
    reached = []

    def forbidden(*args, **kwargs):
        reached.append(True)
        pytest.fail("legacy action accepted preset-only target_path")

    monkeypatch.setattr(server_module, "read_xmp", forbidden)
    monkeypatch.setattr(server_module, "list_params", forbidden)
    monkeypatch.setattr(server_module, "plan_check", forbidden)
    for method in ("diff", "patch", "restore"):
        monkeypatch.setattr(server_module.XmpWriter, method, forbidden)
    cases = [
        {"action": "read", "path": "/not-opened.xmp"},
        {"action": "list_params"},
        {"action": "plan_check", "params": {"Exposure2012": 1}},
    ]
    if level != Level.READ:
        cases += [{"action": action, "path": "/not-opened.xmp", "params": {"Exposure2012": 1}}
                  for action in ("diff", "patch")]
        cases.append({"action": "restore", "path": "/not-opened.xmp", "backup_path": "/x.bak"})
    for args in cases:
        for value in (None, False, "/not-opened.xmp"):
            with pytest.raises(ValidationError):
                await server.call_tool("xmp", {**args, "target_path": value})
    assert not reached
    # plan_check retains its existing disk-free validation-failure behavior.
    assert [row["status"] for row in records(settings.log_dir)] == (
        ["started", "error"] * (3 * (len(cases) - 1)))


# P7b uses independent, synthetic protocol payloads, never real LR/fixture data.
P7B_PHOTO_SUFFIXES = (".nef", ".CR3", ".jpg", ".JPEG", ".png", ".dng", ".tif", ".TIFF")
P7B_INSTANCE = "p7b-offline-worker"


def p7b_photos(tmp_path):
    base = tmp_path.resolve()
    root = base / "photos"
    outside = base / "outside"
    root.mkdir()
    outside.mkdir()
    photo = root / "synthetic.NEF"
    other = outside / "outside.NEF"
    for path in (photo, other):
        path.write_bytes(b"synthetic photo; not a Lightroom fixture")
    sidecar = photo.with_suffix(".xmp")
    sidecar.write_text('<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"/>')
    return SimpleNamespace(base=base, root=root, photo=photo, outside=other, sidecar=sidecar)


def p7b_selection(env, count=2):
    primary = {"photo_id": "photo-0", "path": str(env.photo), "file_format": "RAW",
               "is_virtual_copy": False, "copy_name": None}
    selected = [primary | {"is_primary": True}] if count else []
    selected += [{"photo_id": f"photo-{i}", "path": str(env.outside), "file_format": "RAW",
                  "is_virtual_copy": True, "copy_name": f"Synthetic copy {i}",
                  "is_primary": False} for i in range(1, min(count, 100))]
    return {"catalog_id": "synthetic-catalog", "instance_id": P7B_INSTANCE,
            "has_primary": bool(count), "primary": primary if count else None,
            "selection_count": count, "truncated": count > 100, "selected_photos": selected,
            "active_sources": [{"name": "Synthetic folder", "kind": "folder",
                                "path": str(env.root)},
                               {"name": "Outside folder", "kind": "folder",
                                "path": str(env.outside.parent)},
                               {"name": "Synthetic collection", "kind": "collection",
                                "path": None}], "read_only": True}


def p7b_preview(path, max_edge=1024):
    stream = BytesIO()
    with Image.new("RGB", (32, 16), (30, 80, 120)) as image:
        image.save(stream, "JPEG")
    raw = stream.getvalue()
    return {"catalog_id": "synthetic-catalog", "photo_id": "photo-0", "path": str(path),
            "is_virtual_copy": False, "copy_name": None, "mime_type": "image/jpeg",
            "width": 32, "height": 16, "size_bytes": len(raw), "max_edge": max_edge,
            "base64": base64.b64encode(raw).decode("ascii"),
            "rendered_by": "lightroom_export_session", "xmp_applied": True}


def p7b_invalid_arguments(path="/not-opened/photo.NEF"):
    selection = {"action": "selection"}
    preview = {"action": "export_preview", "path": path}
    cases = []
    for field in ("path", "max_edge", "display", "request_id", "expected_token", "params",
                  "confirmed", "rid", "token", "level", "unknown"):
        cases.extend(selection | {field: value} for value in (None, False, "unrelated"))
    for field in ("request_id", "expected_token", "params", "confirmed", "rid", "token",
                  "level", "unknown"):
        cases.extend(preview | {field: value} for value in (None, False, "unrelated"))
    cases.append({"action": "export_preview"})
    for field, values in (
        ("path", (None, False, 1, [], {}, "", "bad\x00path", "x" * 4097)),
        ("max_edge", (None, False, True, 0, 255, 1281, -1, 256.5, "1024", [], {})),
        ("display", (None, 0, 1, "false", "true", [], {})),
    ):
        cases.extend(preview | {field: value} for value in values)
    return cases


def p7b_assert_schema(tools, level):
    assert_m2_tool_surface(tools, level)
    schema = tools["develop"].inputSchema
    jsonschema.Draft202012Validator.check_schema(schema)
    validator = jsonschema.Draft202012Validator(schema)
    fields = {"action", "path", "request_id", "max_edge", "display"}
    if level != Level.READ:
        fields |= {"expected_token", "params", "confirmed"}
    assert set(schema["properties"]) == fields
    validator.validate({"action": "selection"})
    validator.validate({"action": "export_preview", "path": "/synthetic.NEF"})
    for edge in (256, 1024, 1280):
        for display in (False, True):
            validator.validate({"action": "export_preview", "path": "/synthetic.NEF",
                                "max_edge": edge, "display": display})
    for args in p7b_invalid_arguments():
        # NUL paths are rejected at runtime; JSON Schema need not encode OS path policy.
        if "\x00" in str(args.get("path", "")):
            continue
        with pytest.raises(ValidationError):
            validator.validate(args)
    for action in ("status", "snapshot", "result", "apply"):
        args = {"action": action}
        if action != "status":
            args["path"] = "/synthetic.NEF"
        if action in {"result", "apply"}:
            args["request_id"] = "synthetic-operation"
        if action == "apply":
            args.update(expected_token="synthetic-token", params={"Exposure2012": 1})
        for extra in ({"max_edge": 1024}, {"max_edge": None}, {"display": False},
                      {"display": None}):
            with pytest.raises(ValidationError):
                validator.validate(args | extra)
        if action == "apply" and level == Level.READ:
            with pytest.raises(ValidationError):
                validator.validate(args)


def p7b_assert_selection(result, selection, *, allowed):
    assert not result.isError, result.content
    data = result.structuredContent
    assert data["ok"] is True and data["code"] == "ok"
    assert data["may_have_written"] is False
    actual = data["selection"]
    assert set(actual) == set(selection)
    for key in set(selection) - {"primary", "selected_photos", "active_sources"}:
        assert actual[key] == selection[key]
    if selection["primary"] is None:
        assert actual["primary"] is None
    else:
        assert actual["primary"] == selection["primary"] | {"within_allowed_roots": True}
    assert len(actual["selected_photos"]) == len(selection["selected_photos"])
    for observed, expected in zip(actual["selected_photos"], selection["selected_photos"],
                                  strict=True):
        within_roots = not allowed or expected["is_primary"]
        assert observed == expected | {"within_allowed_roots": within_roots,
                                        "path": expected["path"] if within_roots else None}
    assert len(actual["active_sources"]) == len(selection["active_sources"])
    for observed, expected in zip(actual["active_sources"], selection["active_sources"],
                                  strict=True):
        within_roots = not allowed or expected["name"] != "Outside folder"
        safe = expected | {"path": expected["path"] if within_roots else None}
        assert {key: observed[key] for key in expected} == safe
        if expected["path"] is not None:
            assert observed["within_allowed_roots"] is within_roots
    if allowed and selection["selected_photos"]:
        outside = selection["active_sources"][1]["path"]
        assert outside not in result.model_dump_json()
    assert [block.type for block in result.content] == ["text"]
    assert json.loads(result.content[0].text) == data


def p7b_assert_preview(result, preview, *, display):
    assert not result.isError, result.content
    data = result.structuredContent
    assert data["ok"] is True and data["code"] == "ok"
    assert data["path"] == preview["path"]
    assert isinstance(data["request_id"], str) and data["request_id"]
    assert data["may_have_written"] is False and data["read_only"] is True
    raw = base64.b64decode(preview["base64"], validate=True)
    summary = {key: value for key, value in preview.items() if key != "base64"}
    summary["sha256"] = sha256(raw).hexdigest()
    assert data["preview"] == summary | ({"base64": preview["base64"]} if display else {})
    assert [block.type for block in result.content] == (["text", "image"] if display else ["text"])
    text = result.content[0].text
    assert "base64" not in text and preview["base64"] not in text
    assert json.loads(text) == data | {"preview": summary}
    if display:
        visual = result.content[1]
        assert visual.mimeType == "image/jpeg" and visual.data == preview["base64"]
        with Image.open(BytesIO(base64.b64decode(visual.data, validate=True))) as image:
            image.load()
            assert image.format == "JPEG" and image.size == (preview["width"], preview["height"])
    else:
        assert "base64" not in result.model_dump_json()


@pytest.fixture
def p7b_offline(monkeypatch):
    """No mocked success may conceal accidental file writers, host processes or networking."""
    import socket

    def forbidden(*args, **kwargs):
        pytest.fail("P7b reached host IO, a writer, a real provider or Lightroom")

    for owner, methods in (
        (socket.socket, ("connect", "connect_ex")),
        (subprocess, ("Popen", "run")),
        (server_module.Catalog, ("scan", "photo")),
        (server_module.LightroomRereader, ("reread",)),
        (server_module.ExifTool, ("_run",)),
        (server_module.XmpWriter, ("diff", "patch", "restore", "backup", "commit")),
    ):
        for method in methods:
            monkeypatch.setattr(owner, method, forbidden)
    call = AsyncMock()
    factory = Mock(return_value=SimpleNamespace(call=call))
    monkeypatch.setattr(server_module, "BridgeClient", factory)
    return SimpleNamespace(call=call, factory=factory)


@pytest.mark.anyio
@pytest.mark.parametrize("level", list(Level))
async def test_p7b_develop_schema_and_config_keep_eight_tools(settings, level, p7b_offline,
                                                           monkeypatch):
    monkeypatch.setattr(server_module.ExifTool, "version", lambda self: "offline")
    server = create_server(replace(settings, level=level))
    p7b_assert_schema({tool.name: tool for tool in await server.list_tools()}, level)
    config = p6_content(await server.call_tool("config", {"action": "get"}))
    assert config["actions"]["develop"] == (
        ["status", "snapshot", "result", "selection", "export_preview"]
        + ([] if level == Level.READ else ["apply"]))
    p7b_offline.factory.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("level", list(Level))
async def test_p7b_invalid_envelopes_rejected_before_file_or_bridge(settings, level, p7b_offline,
                                                                monkeypatch):
    server = create_server(replace(settings, level=level))
    check = Mock(side_effect=AssertionError("invalid envelope must not inspect files"))
    monkeypatch.setattr(server_module.FilePolicy, "check", check)
    cases = p7b_invalid_arguments() + [
        {"action": "export_preview", "path": "/not-opened.NEF", "max_edge": 1024.0}]
    for args in cases:
        with pytest.raises((ValidationError, ToolError, ValueError)):
            await server.call_tool("develop", args)
    check.assert_not_called()
    p7b_offline.factory.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("level", list(Level))
@pytest.mark.parametrize("allowed", [False, True])
@pytest.mark.parametrize("count", [0, 2, 101])
async def test_p7b_selection_nullable_primary_capped_list_and_roots(
    settings, tmp_path, level, allowed, count, p7b_offline,
):
    env = p7b_photos(tmp_path)
    selection = p7b_selection(env, count)
    payload = {"ok": True, "code": "ok", "request_id": "generated-selection",
               "may_have_written": False, "selection": selection}
    p7b_offline.call.return_value = deepcopy(payload)
    server = create_server(replace(settings, level=level,
                                   allow_roots=(env.root,) if allowed else ()))
    before = p7a_tree_snapshot(env.root), p7a_tree_snapshot(env.outside.parent)
    result = await server.call_tool("develop", {"action": "selection"})
    p7b_assert_selection(result, selection, allowed=allowed)
    p7b_offline.call.assert_awaited_once_with("live_selection")
    assert (p7a_tree_snapshot(env.root), p7a_tree_snapshot(env.outside.parent)) == before


@pytest.mark.anyio
@pytest.mark.parametrize("level", list(Level))
@pytest.mark.parametrize("extra", [{}, {"display": False}, {"display": True},
                                  {"max_edge": 256}, {"max_edge": 1280, "display": True}])
async def test_p7b_preview_summary_defaults_bounds_and_image_content(
    settings, tmp_path, level, extra, p7b_offline,
):
    env = p7b_photos(tmp_path)
    edge = extra.get("max_edge", 1024)
    preview = p7b_preview(env.photo, edge)
    p7b_offline.call.return_value = {"ok": True, "code": "ok", "path": str(env.photo),
        "request_id": "generated-preview", "may_have_written": False, "preview": preview}
    server = create_server(replace(settings, level=level, allow_roots=(env.root,)))
    before = p7a_tree_snapshot(env.root)
    result = await server.call_tool("develop", {
        "action": "export_preview", "path": str(env.photo), **extra})
    p7b_assert_preview(result, preview, display=extra.get("display", False))
    p7b_offline.call.assert_awaited_once_with("export_preview", path=str(env.photo), max_edge=edge)
    assert p7a_tree_snapshot(env.root) == before
    assert "base64" not in json.dumps(records(settings.log_dir))


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["no-roots", "outside", "relative", "missing", "directory",
                                  "xmp", "gif", "symlink", "ancestor-symlink", "hardlink",
                                  "hardlink-source"])
async def test_p7b_preview_path_policy_before_bridge(settings, tmp_path, case, p7b_offline):
    env = p7b_photos(tmp_path)
    path = env.root / "unsafe.NEF"
    if case == "symlink":
        path.symlink_to(env.photo)
    elif case == "ancestor-symlink":
        alias = env.root / "alias"
        alias.symlink_to(env.root, target_is_directory=True)
        path = alias / env.photo.name
    elif case in {"hardlink", "hardlink-source"}:
        path.hardlink_to(env.photo)
        if case == "hardlink-source":
            path = env.photo
    elif case == "gif":
        path = env.root / "unsupported.gif"
        path.write_bytes(b"not a supported photo")
    else:
        path = {"no-roots": env.photo, "outside": env.outside, "relative": "relative.NEF",
                "missing": path, "directory": env.root, "xmp": env.sidecar}[case]
    roots = () if case == "no-roots" else (env.root,)
    server = create_server(replace(settings, allow_roots=roots))
    before = p7a_tree_snapshot(env.root)
    with pytest.raises((ValidationError, ToolError, ValueError)):
        await server.call_tool("develop", {"action": "export_preview", "path": str(path)})
    p7b_offline.factory.assert_not_called()
    assert p7a_tree_snapshot(env.root) == before


@pytest.mark.anyio
@pytest.mark.parametrize("suffix", P7B_PHOTO_SUFFIXES)
async def test_p7b_preview_accepts_only_photo_types(settings, tmp_path, suffix, p7b_offline):
    env = p7b_photos(tmp_path)
    path = env.root / ("supported" + suffix)
    path.write_bytes(b"synthetic; no decoding of originals")
    preview = p7b_preview(path)
    p7b_offline.call.return_value = {"ok": True, "code": "ok", "path": str(path),
        "request_id": "generated-preview", "may_have_written": False, "preview": preview}
    server = create_server(replace(settings, allow_roots=(env.root,)))
    p7b_assert_preview(await server.call_tool("develop", {
        "action": "export_preview", "path": str(path)}), preview, display=False)
    p7b_offline.call.assert_awaited_once_with("export_preview", path=str(path), max_edge=1024)


@pytest.mark.anyio
async def test_p7b_read_still_rejects_apply_before_access(settings, tmp_path, p7b_offline,
                                                       monkeypatch):
    env = p7b_photos(tmp_path)
    server = create_server(replace(settings, allow_roots=(env.root,)))
    check = Mock(side_effect=AssertionError("READ apply reached file policy"))
    monkeypatch.setattr(server_module.FilePolicy, "check", check)
    with pytest.raises((ValidationError, ToolError, ValueError)):
        await server.call_tool("develop", {"action": "apply", "path": str(env.photo),
            "request_id": "never-apply", "expected_token": "synthetic-token",
            "params": {"Exposure2012": 1}})
    check.assert_not_called()
    p7b_offline.factory.assert_not_called()
