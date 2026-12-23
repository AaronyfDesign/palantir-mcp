"""Offline prompt/discovery contracts and opt-in image disclosure boundaries.

Only the public contract is fixed here: discover every tool at every startup level,
use generated photos, and exercise the real audited dispatch and MCP transport.
"""

import base64
import copy
import json
import re
import socket
import sys
from contextlib import asynccontextmanager
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import anyio
import httpx
import jsonschema
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import CallToolResult, ImageContent, Tool, ToolAnnotations
from PIL import Image

from palantir_mcp import server as server_module
from palantir_mcp.exiftool import ExifTool
from palantir_mcp.settings import Level, Settings

PROJECT = Path(__file__).resolve().parents[1]
SECTIONS = ("Routing", "Preconditions", "Failures", "Limits")
HINTS = ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")
HEADINGS = re.compile(r"\b(Routing|Preconditions|Failures|Limits):")
INVALID_DISPLAYS = (None, "false", "true", "", 0, 1, 0.0, 1.0, [], {})
DISPLAY_CASES = (
    pytest.param({}, id="omitted"),
    pytest.param({"display": False}, id="false"),
    pytest.param({"display": True}, id="true"),
)
PRIVATE_METADATA = "prompt-contract-private-source-metadata"
READ_DESCRIPTION = """Routing: Default: inspect local metadata. Non-default: no write route.
Preconditions: a local absolute path within configured read roots; no write token is required.
Failures: audit failure is fail-closed before access; no write-result recovery is provided.
Limits: local metadata only; no Lightroom state or rendered-preview verification.
"""
SDK_DESCRIPTION = """Routing: Default: query the original SDK operation's result.
Non-default: a new authorized edit is a separate operation, never a recovery retry.
Preconditions: result requires the original absolute path and request_id within read roots.
Failures: audit/persistence is fail-closed. For unknown or may_have_written=true, stop writes
and query result with the same path and request_id before deciding; never replay or change IDs.
Limits: SDK readback is not GUI verification, file recovery or rollback.
"""
SESSION_DESCRIPTION = SDK_DESCRIPTION.replace(
    "within read roots.",
    "within read roots. Session actions require session_id; mutations require a single-use "
    "30s expected_token. Eligible resolve requires explicit human confirmation.",
).replace(
    "never replay or change IDs.",
    "never replay or change IDs. session_blocked is fail-closed. "
    "An uncertain terminal failed session can only resume through eligible HUMAN resolve; "
    "queued/claimed/unknown cannot resolve.",
)


RAW_VC_CONTRACT_TERMS = {
    "Failures": (
        "raw_vc_controller_write_blocked", "may_have_written=false", "apply/work_apply only",
        "creating a new RAW/DNG VC", "nonempty actual controller writes",
        "before any SDK side effects", "not a readback timeout",
        "Never automatically split a request to bypass this refusal",
    ),
    "Limits": (
        "allows empty/same-value clones where the schema permits",
        "owned is not proof of controller readiness",
        "apply/work_apply readback may converge early",
        "4s", "at most 81-poll budget", "not a fixed sleep or <=2s guarantee",
    ),
}


def _actions(schema):
    action = schema.get("properties", {}).get("action", {})
    return set(action.get("enum", [action["const"]] if "const" in action else []))


def _schema_fields(value):
    """Include discriminated branches and definitions, not a fixed tool-name table."""
    fields = set()
    if isinstance(value, dict):
        fields.update(value.get("properties", {}))
        for child in value.values():
            fields.update(_schema_fields(child))
    elif isinstance(value, list):
        for child in value:
            fields.update(_schema_fields(child))
    return fields


def _mentions(text, identifier):
    return re.search(
        r"(?<![A-Za-z0-9_-])" + re.escape(identifier) + r"(?![A-Za-z0-9_-])", text,
    ) is not None


def _sections(tool):
    description = tool.description or ""
    headings = list(HEADINGS.finditer(description))
    for section in SECTIONS:
        assert sum(match[1] == section for match in headings) == 1, (
            f"{tool.name}: requires exactly one {section}: section"
        )
    bodies = {}
    for index, match in enumerate(headings):
        end = headings[index + 1].start() if index + 1 < len(headings) else len(description)
        body = description[match.end():end].strip()
        assert re.search(r"[\w\u4e00-\u9fff]", body), f"{tool.name}: empty {match[1]}: section"
        bodies[match[1]] = body
    return bodies


def assert_tool_contract(tool):
    sections = _sections(tool)
    routing = sections["Routing"]
    routes = list(re.finditer(r"(?<![\w-])(Default|Non-default):", routing))
    for route in ("Default", "Non-default"):
        assert sum(match[1] == route for match in routes) == 1, (
            f"{tool.name}: Routing requires {route}:"
        )
    for index, match in enumerate(routes):
        end = routes[index + 1].start() if index + 1 < len(routes) else len(routing)
        assert re.search(r"\w", routing[match.end():end]), (
            f"{tool.name}: empty Routing {match[1]}:"
        )

    annotations = tool.annotations
    assert annotations is not None, f"{tool.name}: all four hints must be explicit"
    explicit = annotations.model_dump(exclude_unset=True)
    for hint in HINTS:
        assert hint in explicit and type(explicit[hint]) is bool, (
            f"{tool.name}: {hint} must be explicitly set, not an SDK default"
        )

    fields = _schema_fields(tool.inputSchema)
    preconditions = sections["Preconditions"]
    for field in sorted(fields):
        if field in {"token", "request_id", "session_id"} or field.endswith("_token"):
            assert _mentions(preconditions, field), (
                f"{tool.name}: Preconditions requires schema field {field}"
            )
    if "expected_token" in fields:
        for term in ("single-use", "30s"):
            assert _mentions(preconditions, term), (
                f"{tool.name}: Preconditions requires {term} for expected_token"
            )

    failures = sections["Failures"]
    assert "fail-closed" in failures, f"{tool.name}: Failures requires fail-closed"
    assert re.search(r"audit|审计", failures, re.IGNORECASE), (
        f"{tool.name}: Failures must explain audit failure, not just say fail-closed"
    )
    actions = _actions(tool.inputSchema)
    result_lookup = "result" in actions and {"path", "request_id"} <= fields
    if result_lookup:
        for term in ("may_have_written", "result", "path", "request_id"):
            assert _mentions(failures, term), f"{tool.name}: Failures requires {term} recovery"
        # Deliberately small, documented vocabulary, not a natural-language parser:
        # query result + same path/request_id + before deciding, in a single clause.
        normalized = " ".join(failures.split())
        clauses = re.split(r"[.;。；]", normalized)
        assert any(all(_mentions(clause, term) for term in (
            "query result", "same", "path", "request_id", "before deciding",
        )) for clause in clauses), f"{tool.name}: Failures requires query-first decision"
        assert _mentions(normalized, "never replay"), (
            f"{tool.name}: Failures requires never replay"
        )
        # Supports 'never change IDs', 'never replay/change IDs', and the existing
        # 'never replay or change IDs' / 'never replay, switch IDs' forms.
        assert re.search(
            r"\bnever (?:replay(?:/| or |,\s*))?(?:change|switch) IDs\b", normalized,
        ), f"{tool.name}: Failures requires prohibition on changing IDs"
    elif annotations.readOnlyHint or not annotations.destructiveHint:
        # No job/result endpoint: explicitly deny write-result recovery. Accept either
        # Chinese or English prose without prescribing one entire sentence.
        clauses = re.split(r"[。.;；\n]", failures)
        denial = (
            r"\b(?:no|without)\s+(?:write[- ]results?\s+|writes?\s+|results?\s+)?"
            r"(?:recover\w*|restor\w*)\b"
            r"|\b(?:not|cannot)\b.{0,40}\b(?:provid\w*|support\w*|recover\w*|restor\w*)\b"
            r".{0,60}\b(?:recover\w*|restor\w*|results?)\b"
            r"|\b(?:recover\w*|restor\w*)\b.{0,60}\b(?:unavailable|unsupported)\b"
            r"|(?:不提供|不支持|无法|不能|无需|没有|无).{0,60}(?:写入?结果|恢复|回滚)"
        )
        assert any(re.search(denial, clause, re.IGNORECASE) for clause in clauses), (
            f"{tool.name}: Failures must explicitly deny write-result recovery"
        )
    if "session_id" in fields and "resolve" in actions:
        for term in ("session_blocked", "fail-closed", "HUMAN", "resolve"):
            assert _mentions(failures, term), f"{tool.name}: Failures requires {term} boundary"
        normalized = " ".join(failures.split())
        clauses = re.split(r"[.;。；]", normalized)
        assert any(_mentions(clause, "session_blocked") and _mentions(clause, "fail-closed")
                   for clause in clauses), (
            f"{tool.name}: Failures requires session_blocked fail-closed"
        )
        # 'only resume' and 'HUMAN resolve' must form one decision, not a keyword
        # list scattered across unrelated failure cases or other sections.
        assert any(_mentions(clause, "only resume") and _mentions(clause, "HUMAN resolve")
                   for clause in clauses), (
            f"{tool.name}: Failures requires HUMAN-only resolve decision"
        )
        for state in ("queued", "claimed", "unknown"):
            assert any(_mentions(clause, state) and _mentions(clause, "cannot resolve")
                       for clause in clauses), (
                f"{tool.name}: Failures requires {state} cannot resolve"
            )
    if "reread" in actions:
        for term in ("reread", "dry_run", "confirmed_selected_path"):
            assert _mentions(tool.description, term), (
                f"{tool.name}: reread requires {term} guidance"
            )
        for term in ("dispatched", "completed"):
            assert _mentions(sections["Limits"] + failures, term), (
                f"{tool.name}: distinguish reread dispatched from completed"
            )


def assert_tool_contracts(tools):
    assert tools, "tools/list must not be empty"
    for tool in tools:
        assert_tool_contract(tool)


def _controller_write_tools(tools):
    # Discover Lightroom RAW VC controller write capabilities, not a fixed name/count.
    return {tool.name: tool for tool in tools if (
        ("apply" in _actions(tool.inputSchema)
         and "params" in _schema_fields(tool.inputSchema))
        or ("edit" in _actions(tool.inputSchema)
            and "session_id" in _schema_fields(tool.inputSchema))
    )}


def assert_raw_vc_controller_contract(tool):
    # Deployment-specific guidance belongs on real discovery results, not generic probes.
    sections = _sections(tool)
    for section, terms in RAW_VC_CONTRACT_TERMS.items():
        normalized = " ".join(sections[section].split())
        for term in terms:
            assert _mentions(normalized, term), f"{tool.name}: {section} requires {term}"


def _probe_tool(*, description=READ_DESCRIPTION, annotations=None, fields=None, actions=None):
    return Tool(
        name="future_contract_probe", description=description,
        inputSchema={"type": "object", "properties": {
            "action": {"type": "string", "enum": actions or ["inspect"]},
            **dict.fromkeys(fields or ["path"], {"type": "string"}),
        }},
        annotations=annotations if annotations is not None else ToolAnnotations(
            readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False,
        ),
    )


def _replace_in_section(tool, section, old, new):
    body = _sections(tool)[section]
    assert old in body and old != new, "negative test must actually change its target section"
    return tool.model_copy(update={"description": tool.description.replace(
        body, body.replace(old, new), 1,
    )})


def _sdk_probe(*, session=False):
    return _probe_tool(
        description=SESSION_DESCRIPTION if session else SDK_DESCRIPTION,
        fields=["path", "request_id", "session_id", "expected_token"] if session else [
            "path", "request_id",
        ],
        actions=["result", "resolve"] if session else ["result"],
        annotations=ToolAnnotations(
            readOnlyHint=not session, destructiveHint=session,
            idempotentHint=not session, openWorldHint=False,
        ),
    )


@pytest.fixture(autouse=True)
def offline_contract(monkeypatch, tmp_path):
    """Never reach Lightroom, AppleScript, network or the machine's ExifTool."""
    monkeypatch.setenv("HOME", str(tmp_path))

    def forbidden(*args, **kwargs):
        pytest.fail("Host/network access forbidden in prompt contract tests")

    async def forbidden_async(*args, **kwargs):
        forbidden()

    real_connect = socket.socket.connect

    def connect(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            forbidden()
        return real_connect(sock, address)

    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbidden_async)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden)
    monkeypatch.setattr(ExifTool, "_run", forbidden)
    monkeypatch.setattr(ExifTool, "version", lambda self: "offline-contract")
    monkeypatch.setattr(server_module.BridgeClient, "call", forbidden_async)
    monkeypatch.setattr(server_module.LightroomRereader, "reread", forbidden)
    monkeypatch.setattr("palantir_mcp.reread.run_channel", forbidden)


@pytest.fixture
def contract_settings(tmp_path):
    return Settings(
        log_dir=tmp_path / "audit",
        allow_roots=(tmp_path,), exiftool=str(tmp_path / "no-host-exiftool"),
        auto_reread=False, bridge_port=1,
    )


@pytest.mark.anyio
@pytest.mark.parametrize("level", list(Level))
async def test_all_discovered_tools_have_prompt_contracts(contract_settings, level):
    server = server_module.create_server(replace(contract_settings, level=level))
    # No expected name set or tool count: config and future tools are covered too.
    assert_tool_contracts(await server.list_tools())


@pytest.mark.anyio
@pytest.mark.parametrize("level", [Level.PATCH, Level.FULL])
async def test_discovered_controller_write_tools_have_raw_vc_contracts(contract_settings, level):
    server = server_module.create_server(replace(contract_settings, level=level))
    tools = _controller_write_tools(await server.list_tools())
    assert tools, "write-capable discovery must exercise the RAW VC contract"
    for tool in tools.values():
        assert_raw_vc_controller_contract(tool)


@pytest.mark.anyio
@pytest.mark.parametrize("level", [Level.PATCH, Level.FULL])
async def test_read_level_retains_same_controller_write_guidance(contract_settings, level):
    writable = server_module.create_server(replace(contract_settings, level=level))
    write_tools = _controller_write_tools(await writable.list_tools())
    assert write_tools, "read-level coverage must come from actual write-capable schemas"
    readonly = server_module.create_server(replace(contract_settings, level=Level.READ))
    read_tools = {tool.name: tool for tool in await readonly.list_tools()}
    assert not _controller_write_tools(read_tools.values())
    for name, tool in write_tools.items():
        assert read_tools[name].description == tool.description
        assert_raw_vc_controller_contract(read_tools[name])


@pytest.mark.anyio
@pytest.mark.parametrize("level", [Level.PATCH, Level.FULL])
@pytest.mark.parametrize("section,term", [
    (section, term) for section, terms in RAW_VC_CONTRACT_TERMS.items() for term in terms
])
async def test_discovered_raw_vc_contract_rejects_removed_guidance(
    contract_settings, level, section, term,
):
    server = server_module.create_server(replace(contract_settings, level=level))
    tools = _controller_write_tools(await server.list_tools())
    assert tools, "negative tests must exercise actual write-capable tools"
    for tool in tools.values():
        assert_raw_vc_controller_contract(tool)
        changed = _replace_in_section(tool, section, term, "")
        # The generic contract still holds; this must fail the new guidance check.
        assert_tool_contract(changed)
        with pytest.raises(AssertionError, match=re.escape(f"{section} requires {term}")):
            assert_raw_vc_controller_contract(changed)


@pytest.mark.anyio
@pytest.mark.parametrize("level", list(Level))
async def test_b_curve_write_guidance_retains_scalar_and_confirmation_boundaries(
    contract_settings, level,
):
    server = server_module.create_server(replace(contract_settings, level=level))
    tools = {tool.name: tool for tool in await server.list_tools()}
    for name in ("xmp", "develop", "workbench"):
        description = tools[name].description
        for term in ("111", "4", "curves require human confirmation", "ToneCurveName2012=Custom"):
            assert term.lower() in description.lower(), (name, term)
    text = server.instructions
    for term in ("曲线写入必须人工确认（confirmed=true），不自动绕过",
                 "未请求字段保持不变",
                 "当前/历史曲线只做严格表示读取，不自动修复",
                 "只有目标曲线必须满足保守写入约束",
                 "ToneCurveName2012 只读，曲线写入固定派生 Custom",
                 "111 项数字标量"):
        assert term in text


@pytest.mark.anyio
@pytest.mark.parametrize("level", list(Level))
async def test_p8_discovery_preserves_typed_targets_and_read_only_boundaries(
    contract_settings, level,
):
    server = server_module.create_server(replace(contract_settings, level=level))
    tools = {tool.name: tool for tool in await server.list_tools()}
    assert set(tools) == {
        "image", "xmp", "catalog", "develop", "workbench", "mask", "config", "lr_ops",
        "photoshop", "nx_studio",
    }
    assert_tool_contracts(list(tools.values()))
    text = server.instructions
    safety = text.split("## safety\n", 1)[1].split("\n\n## workflow\n", 1)[0]
    workflow = text.split("## workflow\n", 1)[1].split("\n\n## evidence\n", 1)[0]
    evidence = text.split("## evidence\n", 1)[1].split("\n\n## failure-recovery\n", 1)[0]
    for term in (
        "111 项数字标量",
        "4 项独立曲线",
        "2 项相对白平衡（IncrementalTemperature、IncrementalTint）",
        "4 项模式/配置（ConvertToGrayscale、LensProfileEnable、AutoLateralCA、CameraProfile）",
        "strict int",
        "-100..100",
        "用于非 RAW 相对坐标目标值",
        "同请求绝对互斥",
        "两分量不变不写、不切换模式",
        "ConvertToGrayscale 为 strict bool",
        "LensProfileEnable/AutoLateralCA 为 strict int 0/1",
        "CameraProfile 为 strict str（1..200 字符、无前后空白或控制符）",
        "缺失或非法均 fail-closed",
        "全类型合计每次写入方案最多 64 项",
        "不按类型分别计额",
    ):
        assert term in safety, term
    for term in (
        "xmp.list_params 独立返回 parameters=111、curve_parameters=4、"
        "relative_wb_parameters=2、mode_parameters=4",
        "xmp.get_preset/compare_preset 识别新增 6 项合法值",
        "Look/WhiteBalance/ToneCurveName2012/PointColors/ColorVariance/"
        "LensProfileSetup/LensProfileName 仍为 unsupported",
        "GrayMixer* 建议 ConvertToGrayscale=true",
        "LensProfile*Scale 建议 LensProfileEnable=1",
        "零磁盘写入，不替代曲线人工确认",
    ):
        assert term in workflow, term
    assert "没有当次证据就标未验" in evidence
    assert "不能把离线测试、工具成功响应或 HTTP 200 当作真机验收" in evidence
    actions = _actions(tools["xmp"].inputSchema)
    assert {"list_params", "plan_check", "get_preset", "compare_preset"} <= actions
    write_actions = {"diff", "patch", "restore"}
    assert write_actions & actions == (set() if level == Level.READ else write_actions)
    if level == Level.READ:
        assert not _controller_write_tools(tools.values())


@pytest.mark.anyio
@pytest.mark.parametrize("level", list(Level))
async def test_server_instructions_equal_compiled_prompt(contract_settings, level):
    # Local import keeps unrelated display tests collectable while the loader lands.
    from palantir_mcp.prompt import compile_instructions

    expected = compile_instructions(level.value)
    assert isinstance(expected, str) and expected.strip()
    server = server_module.create_server(replace(contract_settings, level=level))
    assert server.instructions == expected


@pytest.mark.anyio
async def test_validator_catches_a_future_unreviewed_tool_from_dynamic_list():
    server = FastMCP("contract-validator-probe")

    async def probe() -> str:
        return "not invoked"

    server.add_tool(probe, name="future_reviewed", description=READ_DESCRIPTION,
                    annotations=_probe_tool().annotations)
    assert_tool_contracts(await server.list_tools())
    server.add_tool(probe, name="future_unreviewed", description="An undocumented future tool.")
    with pytest.raises(AssertionError, match="future_unreviewed.*Routing"):
        assert_tool_contracts(await server.list_tools())


@pytest.mark.parametrize("section", SECTIONS)
@pytest.mark.parametrize("mutation", ["removed", "empty"])
def test_validator_rejects_removed_or_empty_contract_section(section, mutation):
    tool = _probe_tool()
    assert_tool_contracts([tool])
    body = _sections(tool)[section]
    replacement = "" if mutation == "removed" else section + ":"
    changed = tool.model_copy(update={
        "description": tool.description.replace(section + ": " + body, replacement),
    })
    with pytest.raises(AssertionError, match=section):
        assert_tool_contracts([changed])


@pytest.mark.parametrize("hint", HINTS)
def test_validator_does_not_accept_implicit_hint_defaults(hint):
    explicit = _probe_tool().annotations.model_dump(exclude_unset=True)
    del explicit[hint]
    with pytest.raises(AssertionError, match=hint):
        assert_tool_contracts([_probe_tool(annotations=ToolAnnotations(**explicit))])


@pytest.mark.parametrize("route", ["Default", "Non-default"])
def test_validator_requires_both_routing_decisions(route):
    description = READ_DESCRIPTION.replace(route + ":", route + " omitted:")
    with pytest.raises(AssertionError, match=re.escape(route)):
        assert_tool_contracts([_probe_tool(description=description)])


@pytest.mark.parametrize("field", ["token", "expected_token", "request_id", "session_id"])
def test_validator_infers_preconditions_from_schema(field):
    requirement = f"requires {field}" + (" (single-use, 30s)" if field == "expected_token" else "")
    description = READ_DESCRIPTION.replace("no write token is required", requirement)
    tool = _probe_tool(description=description, fields=["path", field])
    assert_tool_contracts([tool])
    changed = _replace_in_section(tool, "Preconditions", field, "undocumented_input")
    with pytest.raises(AssertionError, match=f"Preconditions requires schema field {field}"):
        assert_tool_contracts([changed])


@pytest.mark.parametrize("term", ["may_have_written", "result", "path", "request_id"])
def test_validator_requires_specific_sdk_failure_recovery(term):
    tool = _sdk_probe()
    assert_tool_contracts([tool])
    # Keep request_id in Preconditions; moving recovery words into Limits must
    # still fail the Failures-specific assertion, not the precondition assertion.
    changed = _replace_in_section(tool, "Failures", term, "omitted")
    changed.description += f" {term} is described outside Failures."
    with pytest.raises(AssertionError, match=f"Failures requires {term}"):
        assert_tool_contracts([changed])


@pytest.mark.parametrize("field", [
    "token", "expected_token", "request_id", "session_id", "future_token",
])
@pytest.mark.parametrize("elsewhere", ["Routing", "Failures", "Limits"])
def test_validator_rejects_safety_fields_only_outside_preconditions(field, elsewhere):
    requirement = f"requires {field}" + (" (single-use, 30s)" if field == "expected_token" else "")
    tool = _probe_tool(
        description=READ_DESCRIPTION.replace("no write token is required", requirement),
        fields=["path", field],
    )
    assert_tool_contracts([tool])
    changed = _replace_in_section(tool, "Preconditions", field, "undocumented_input")
    changed.description = changed.description.replace(elsewhere + ":", elsewhere + f": {field};")
    assert _mentions(changed.description, field)
    assert not _mentions(_sections(changed)["Preconditions"], field)
    with pytest.raises(AssertionError, match=f"Preconditions requires schema field {field}"):
        assert_tool_contracts([changed])


@pytest.mark.parametrize("term", ["single-use", "30s"])
@pytest.mark.parametrize("mutation", ["removed", "moved", "weakened"])
def test_validator_requires_token_lifetime_in_preconditions(term, mutation):
    tool = _sdk_probe(session=True)
    assert_tool_contracts([tool])
    replacement = {"single-use": "multi-use", "30s": "300s"}[term] if mutation == "weakened" else ""
    changed = _replace_in_section(tool, "Preconditions", term, replacement)
    if mutation == "moved":
        changed.description += f" Token constraint: {term}."
    with pytest.raises(AssertionError, match=f"Preconditions requires {term}"):
        assert_tool_contracts([changed])


@pytest.mark.parametrize("old,new,decision", [
    ("query result", "inspect result", "query-first decision"),
    ("same path", "new path", "query-first decision"),
    ("before deciding", "after deciding", "query-first decision"),
    ("before deciding", "", "query-first decision"),
    ("before deciding", "; before deciding", "query-first decision"),
    ("never replay", "replay", "never replay"),
    ("never replay or change IDs", "never replay; change IDs", "changing IDs"),
    ("never replay or change IDs", "never replay", "changing IDs"),
])
def test_validator_rejects_weakened_sdk_recovery_decisions(old, new, decision):
    tool = _sdk_probe()
    assert_tool_contracts([tool])
    changed = _replace_in_section(tool, "Failures", old, new)
    # Preserving the original words in Limits cannot rescue an unsafe Failures section.
    changed.description += f" Original decision: {old}."
    with pytest.raises(AssertionError, match=f"Failures requires .*{decision}"):
        assert_tool_contracts([changed])


@pytest.mark.parametrize("prohibition", [
    "never replay/change IDs", "never replay, switch IDs", "never replay; never change IDs",
])
def test_validator_accepts_documented_sdk_replay_prohibition_forms(prohibition):
    tool = _replace_in_section(
        _sdk_probe(), "Failures", "never replay or change IDs", prohibition,
    )
    assert_tool_contracts([tool])


@pytest.mark.parametrize("term", ["session_blocked", "fail-closed", "HUMAN", "resolve"])
def test_validator_rejects_missing_session_failure_boundaries(term):
    tool = _sdk_probe(session=True)
    assert_tool_contracts([tool])
    changed = _replace_in_section(tool, "Failures", term, "omitted")
    changed.description += f" Original boundary: {term}."
    with pytest.raises(AssertionError, match=f"Failures requires {term}"):
        assert_tool_contracts([changed])


@pytest.mark.parametrize("old,new,decision", [
    ("session_blocked is fail-closed", "session_blocked is advisory",
     "session_blocked fail-closed"),
    ("can only resume", "can resume", "HUMAN-only resolve decision"),
    ("HUMAN resolve", "HUMAN review then automatic resolve", "HUMAN-only resolve decision"),
    ("HUMAN resolve", "; HUMAN resolve", "HUMAN-only resolve decision"),
])
def test_validator_rejects_weakened_session_unlock_decisions(old, new, decision):
    tool = _sdk_probe(session=True)
    assert_tool_contracts([tool])
    changed = _replace_in_section(tool, "Failures", old, new)
    changed.description += f" Original boundary: {old}."
    with pytest.raises(AssertionError, match=f"Failures requires {decision}"):
        assert_tool_contracts([changed])


@pytest.mark.parametrize("state", ["queued", "claimed", "unknown"])
@pytest.mark.parametrize("mutation", ["removed", "allowed", "detached"])
def test_validator_rejects_resolve_for_nonterminal_or_unknown_states(state, mutation):
    tool = _sdk_probe(session=True)
    assert_tool_contracts([tool])
    remaining = "/".join(value for value in ("queued", "claimed", "unknown") if value != state)
    replacement = remaining + " cannot resolve"
    if mutation == "allowed":
        replacement += f"; {state} can resolve"
    elif mutation == "detached":
        replacement += f"; {state}; cannot resolve"
    changed = _replace_in_section(
        tool, "Failures", "queued/claimed/unknown cannot resolve", replacement,
    )
    changed.description += f" Original boundary: {state} cannot resolve."
    with pytest.raises(AssertionError, match=f"Failures requires {state} cannot resolve"):
        assert_tool_contracts([changed])


@pytest.mark.parametrize("removed", ["fail-closed", "no write-result recovery is provided"])
def test_validator_rejects_weakened_read_failure_contract(removed):
    with pytest.raises(AssertionError, match="Failures"):
        assert_tool_contracts([_probe_tool(description=READ_DESCRIPTION.replace(removed, ""))])


@pytest.mark.parametrize("recovery", [
    "no automatic retry; query result to recover writes",
    "write-result recovery is provided",
])
def test_validator_rejects_recovery_claims_for_side_effect_free_tools(recovery):
    description = READ_DESCRIPTION.replace("no write-result recovery is provided", recovery)
    with pytest.raises(AssertionError, match="deny write-result recovery"):
        assert_tool_contracts([_probe_tool(description=description)])


def test_validator_does_not_require_tokens_for_read_only_tools():
    description = READ_DESCRIPTION.replace("; no write token is required", "")
    assert "token" not in description
    assert_tool_contracts([_probe_tool(description=description)])


def _disk_snapshot(root):
    return {str(path.relative_to(root)): sha256(path.read_bytes()).hexdigest()
            for path in root.rglob("*") if path.is_file()
            and not (path.parent == root / "audit"
                     and re.fullmatch(r"audit-\d{4}-\d{2}-\d{2}\.jsonl", path.name))}


@pytest.fixture
def media(tmp_path):
    root = tmp_path / "photos"
    root.mkdir()
    photos = []
    for name, color in (("first", (220, 30, 20)), ("second", (20, 160, 40))):
        path = root / (name + ".jpg")
        exif = Image.Exif()
        exif[0x010E] = PRIVATE_METADATA
        with Image.new("RGB", (48, 24), color) as image:
            image.save(path, "JPEG", exif=exif, comment=PRIVATE_METADATA.encode())
        photos.append(path)
    raw = root / "embedded.NEF"
    raw.write_bytes(b"Offline NEF placeholder; only ExifTool preview is mocked.")
    for photo in (*photos, raw):
        sidecar = (photo.with_suffix(".xmp") if photo == raw
                   else photo.with_name(photo.name + ".xmp"))
        sidecar.write_text(
            '<x:xmpmeta xmlns:x="adobe:ns:meta/">'
            '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
            '<rdf:Description xmlns:c="http://ns.adobe.com/camera-raw-settings/1.0/" '
            'c:Exposure2012="0.25"/></rdf:RDF></x:xmpmeta>', encoding="utf-8",
        )
    before = _disk_snapshot(tmp_path)
    yield SimpleNamespace(root=root, photo=photos[0], other=photos[1], raw=raw)
    assert _disk_snapshot(tmp_path) == before, "source changed or an output file was created"


def _records(settings):
    return [json.loads(line) for path in sorted(settings.log_dir.glob("*.jsonl"))
            for line in path.read_text().splitlines()]


def _assert_no_image_payload(value, *private_images):
    if hasattr(value, "model_dump"):
        value = value.model_dump(mode="json", by_alias=True)
    serialized = json.dumps(value, ensure_ascii=False)
    for forbidden in ('"base64"', '"blob"', "data:image/", "/9j/", *private_images):
        assert forbidden not in serialized, "public data contains an image payload"

    def visit(item):
        if isinstance(item, dict):
            assert not {"base64", "blob"} & item.keys(), "nested image payload is forbidden"
            assert item.get("type") not in {"image", "resource", "resource_link", "audio"}
            for child in item.values():
                visit(child)
        elif isinstance(item, list):
            for child in item:
                visit(child)
        elif isinstance(item, str):
            # TextContent can serialize JSON, including error/result wrappers.
            # Check that JSON too, not only structuredContent or top-level blocks.
            try:
                nested = json.loads(item)
            except (ValueError, RecursionError):
                return
            if isinstance(nested, (dict, list)):
                visit(nested)

    visit(value)


@pytest.mark.parametrize("payload", [
    {"structuredContent": {"result": {"base64": "opaque"}}},
    {"content": [{"type": "text", "text": '{"result":{"base64":"opaque"}}'}]},
    {"content": [{"type": "image", "data": "opaque", "mimeType": "image/jpeg"}]},
    {"content": [{"type": "resource", "resource": {"uri": "memory://image"}}]},
    {"content": [{"type": "resource_link", "uri": "file:///private/image.jpg"}]},
    {"_meta": {"blob": "opaque"}},
])
def test_payload_validator_rejects_nested_or_alternative_image_delivery(payload):
    with pytest.raises(AssertionError):
        _assert_no_image_payload(payload)


def _assert_metadata_only(result, expected=None):
    assert isinstance(result, CallToolResult), "image must return a public CallToolResult"
    assert not result.isError, result.content
    assert isinstance(result.structuredContent, dict) and result.structuredContent
    assert result.content and all(block.type == "text" for block in result.content)
    _assert_no_image_payload(result)
    if expected is not None:
        for key, value in expected.items():
            if key != "base64":
                assert result.structuredContent[key] == value, key


def _assert_displayed(result):
    assert isinstance(result, CallToolResult) and not result.isError
    images = [block for block in result.content if isinstance(block, ImageContent)]
    assert len(images) == 1
    assert all(block.type in {"text", "image"} for block in result.content)
    image = images[0]
    assert image.mimeType == "image/jpeg"
    assert image.data == result.structuredContent["base64"]
    with Image.open(BytesIO(base64.b64decode(image.data, validate=True))) as decoded:
        decoded.load()
        assert decoded.format == "JPEG"
        assert decoded.size == (
            result.structuredContent["width"], result.structuredContent["height"],
        )
        assert not decoded.getexif() and "comment" not in decoded.info
    for block in result.content:
        if block.type == "text":
            _assert_no_image_payload(block)


@pytest.fixture
def image_service(contract_settings, media, monkeypatch):
    rendered = []
    real_thumbnail = server_module.thumbnail

    def thumbnail(*args, **kwargs):
        result = real_thumbnail(*args, **kwargs)
        rendered.append(copy.deepcopy(result))
        return result

    renderer = Mock(side_effect=thumbnail)
    metadata = Mock(side_effect=lambda path: {
        "path": str(path), "metadata": {"IFD0:Orientation": 1},
    })
    preview = Mock(return_value=media.photo.read_bytes())
    monkeypatch.setattr(server_module, "thumbnail", renderer)
    monkeypatch.setattr(ExifTool, "metadata", lambda self, path: metadata(path))
    monkeypatch.setattr(ExifTool, "preview", lambda self, path, tag: preview(path, tag))
    return SimpleNamespace(
        server=server_module.create_server(contract_settings), settings=contract_settings,
        renderer=renderer, rendered=rendered, metadata=metadata, preview=preview,
    )


@pytest.mark.anyio
@pytest.mark.parametrize("level", list(Level))
async def test_display_is_strict_opt_in(contract_settings, level):
    server = server_module.create_server(replace(contract_settings, level=level))
    tools = {tool.name: tool for tool in await server.list_tools()}
    schema = tools["image"].inputSchema
    assert schema["properties"]["display"]["type"] == "boolean"
    assert schema["properties"]["display"]["default"] is False
    assert "display" not in schema.get("required", [])
    assert "model" not in tools
    for arguments in ({}, {"display": False}, {"display": True}):
        jsonschema.validate({"action": "thumbnail", "path": "/unused.jpg", **arguments}, schema)
    for invalid in INVALID_DISPLAYS:
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate({"action": "thumbnail", "path": "/unused.jpg", "display": invalid},
                                schema)


@pytest.mark.anyio
@pytest.mark.parametrize("display", DISPLAY_CASES)
@pytest.mark.parametrize("source", ["photo", "raw"])
async def test_thumbnail_display_boundary_and_no_output(image_service, media, source, display):
    service = image_service
    path = getattr(media, source)
    result = await service.server.call_tool("image", {
        "action": "thumbnail", "path": str(path), "size": 24, **display,
    })
    assert len(service.rendered) == 1
    expected = service.rendered[0]
    assert (expected["width"], expected["height"]) == (24, 12)
    if display.get("display") is True:
        _assert_displayed(result)
        assert result.structuredContent["base64"] == expected["base64"]
    else:
        _assert_metadata_only(result, expected)
    assert service.preview.call_count == (1 if source == "raw" else 0)
    rows = _records(service.settings)
    assert [row["status"] for row in rows] == ["started", "ok"]
    assert rows[0]["request_id"] == rows[1]["request_id"]
    _assert_no_image_payload(rows, expected["base64"])


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["exif", "develop_params"])
@pytest.mark.parametrize("display", DISPLAY_CASES[:2])
async def test_non_thumbnail_accepts_false_and_omission(image_service, media, action, display):
    result = await image_service.server.call_tool("image", {
        "action": action, "path": str(media.photo), **display,
    })
    _assert_metadata_only(result)
    if action == "exif":
        assert "metadata" in result.structuredContent
    else:
        assert result.structuredContent["params"]["Exposure2012"] == "0.25"
    image_service.renderer.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("invalid", INVALID_DISPLAYS)
async def test_invalid_display_is_schema_rejected_before_file_access(
    image_service, media, monkeypatch, invalid,
):
    reached = Mock(side_effect=AssertionError("schema rejection must precede file access"))
    monkeypatch.setattr(server_module.FilePolicy, "image", reached)
    monkeypatch.setattr(server_module.FilePolicy, "sidecar", reached)
    for action in ("thumbnail", "exif", "develop_params"):
        with pytest.raises(jsonschema.ValidationError):
            await image_service.server.call_tool("image", {
                "action": action, "path": str(media.photo), "display": invalid,
            })
    reached.assert_not_called()
    image_service.renderer.assert_not_called()
    image_service.metadata.assert_not_called()
    rows = _records(image_service.settings)
    assert [row["status"] for row in rows] == ["started", "error"] * 3
    assert all(row["error_type"] == "ValidationError" for row in rows[1::2])


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["exif", "develop_params"])
async def test_non_thumbnail_true_is_rejected_before_file_access(
    image_service, media, monkeypatch, action,
):
    reached = Mock(side_effect=AssertionError("invalid action/display must not read files"))
    monkeypatch.setattr(server_module.FilePolicy, "image", reached)
    monkeypatch.setattr(server_module.FilePolicy, "sidecar", reached)
    with pytest.raises((jsonschema.ValidationError, ValueError, ToolError)):
        await image_service.server.call_tool("image", {
            "action": action, "path": str(media.photo), "display": True,
        })
    reached.assert_not_called()
    image_service.renderer.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("display", DISPLAY_CASES[:2])
async def test_completion_audit_failure_cannot_recover_hidden_image(
    image_service, media, monkeypatch, caplog, capsys, display,
):
    server = image_service.server
    append = server.audit.append
    failures = []

    def interrupted(record):
        if record.get("tool") == "image" and record["status"] == "ok":
            failures.append(record)
            raise OSError("offline completion audit failed")
        return append(record)

    monkeypatch.setattr(server.audit, "append", interrupted)
    result = await server.call_tool("image", {
        "action": "thumbnail", "path": str(media.photo), **display,
    })
    assert len(failures) == 1, "must reach completion audit, not reject display as an unknown field"
    assert image_service.renderer.call_count == 1
    assert isinstance(result, CallToolResult) and result.isError
    private = image_service.rendered[0]["base64"]
    _assert_no_image_payload(result, private)
    captured = capsys.readouterr()
    _assert_no_image_payload(_records(image_service.settings), private)
    assert private not in caplog.text + captured.out + captured.err


@asynccontextmanager
async def _stdio_client(settings, tmp_path):
    # Clean child environment and a nonexistent ExifTool: these protocol tests
    # operate on generated JPEG/XMP only and must not inherit provider credentials.
    parameters = StdioServerParameters(
        command=sys.executable, cwd=str(PROJECT),
        args=["-m", "palantir_mcp.server", "--transport", "stdio",
              "--level", settings.level.value, "--log-dir", str(settings.log_dir),
              "--exiftool", settings.exiftool,
              "--allow-root", str(tmp_path), "--no-auto-reread", "--bridge-port", "1"],
        # Bind the clean subprocess to THIS checkout, not the interpreter's editable install.
        env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8",
             "TMPDIR": str(tmp_path), "PYTHONDONTWRITEBYTECODE": "1",
             "PYTHONPATH": str(PROJECT / "src")},
    )
    with anyio.fail_after(30):
        async with stdio_client(parameters) as streams, ClientSession(*streams) as client:
            initialized = await client.initialize()
            assert initialized.serverInfo.name == "palantir-mcp"
            yield client, initialized


@pytest.mark.anyio
@pytest.mark.stdio
@pytest.mark.parametrize("level", list(Level))
async def test_real_stdio_initialize_exact_prompt_and_dynamic_contracts(
    contract_settings, tmp_path, level,
):
    from palantir_mcp.prompt import compile_instructions

    settings = replace(contract_settings, level=level)
    expected = compile_instructions(level.value)
    assert isinstance(expected, str) and expected.strip()
    async with _stdio_client(settings, tmp_path) as (client, initialized):
        assert initialized.instructions == expected
        tools = (await client.list_tools()).tools
        assert_tool_contracts(tools)
        if level == Level.READ:
            writable = server_module.create_server(replace(settings, level=Level.FULL))
            write_tools = _controller_write_tools(await writable.list_tools())
            read_tools = {tool.name: tool for tool in tools}
            assert write_tools, "stdio read-level guidance needs write-capable peers"
            for name, tool in write_tools.items():
                assert read_tools[name].description == tool.description
                assert_raw_vc_controller_contract(read_tools[name])
        else:
            write_tools = _controller_write_tools(tools)
            assert write_tools, "stdio tools/list must expose controller-write guidance"
            for tool in write_tools.values():
                assert_raw_vc_controller_contract(tool)


@pytest.mark.anyio
@pytest.mark.stdio
@pytest.mark.parametrize("level", list(Level))
@pytest.mark.parametrize("display", DISPLAY_CASES)
async def test_real_stdio_thumbnail_display(contract_settings, media, tmp_path, level, display):
    settings = replace(contract_settings, level=level)
    expected = server_module.thumbnail(media.photo, 24, None)
    async with _stdio_client(settings, tmp_path) as (client, _):
        result = await client.call_tool("image", {
            "action": "thumbnail", "path": str(media.photo), "size": 24, **display,
        })
        if display.get("display") is True:
            _assert_displayed(result)
            assert result.structuredContent["base64"] == expected["base64"]
        else:
            _assert_metadata_only(result, expected)
        # Omission/false is also legal for non-thumbnail metadata actions.
        for option in ({}, {"display": False}):
            metadata = await client.call_tool("image", {
                "action": "develop_params", "path": str(media.photo), **option,
            })
            _assert_metadata_only(metadata)
            assert metadata.structuredContent["params"]["Exposure2012"] == "0.25"
    _assert_no_image_payload(_records(settings), expected["base64"])


@pytest.mark.anyio
@pytest.mark.stdio
async def test_real_stdio_rejects_invalid_display_and_output_paths(
    contract_settings, media, tmp_path,
):
    arguments = [
        {"action": action, "path": str(media.photo), "display": value}
        for action in ("thumbnail", "exif", "develop_params") for value in INVALID_DISPLAYS
    ]
    invalid_type_count = len(arguments)
    arguments += [{"action": action, "path": str(media.photo), "display": True}
                  for action in ("exif", "develop_params")]
    arguments.append({"action": "thumbnail", "path": str(media.photo), "display": False,
                      "output_path": str(media.root / "must-not-exist.jpg")})
    async with _stdio_client(contract_settings, tmp_path) as (client, _):
        for args in arguments:
            result = await client.call_tool("image", args)
            assert result.isError, args
            _assert_no_image_payload(result)
        # The session remains usable after validation errors.
        result = await client.call_tool("image", {
            "action": "thumbnail", "path": str(media.photo), "display": False,
        })
        _assert_metadata_only(result)
    errors = [row for row in _records(contract_settings) if row.get("status") == "error"]
    assert len(errors) == len(arguments)
    assert all(row["error_type"] == "ValidationError" for row in errors[:invalid_type_count])


