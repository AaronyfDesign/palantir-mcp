"""Manifest/compilation and offline tool discovery contracts; no SDK or GUI calls."""

import copy
import json
import re
import subprocess
import sys
from importlib import resources
from types import SimpleNamespace
from unittest.mock import Mock
from zipfile import ZipFile

import pytest

from palantir_mcp import bridge, prompt, workbench
from palantir_mcp.settings import Level, Settings

SECTION_IDS = ("core", "safety", "workflow", "evidence", "failure-recovery")
LEVELS = ("read", "patch", "full")

CORE_TERMS = (
    "纯本地、无损",
    "10 个",
    "SDK",
    "工作副本",
    "catalog",
    "不自行选图",
    "不启动 LR",
    "Local",
    "原生存储单位",
    "面板",
    "未验",
    "native-mask-md5-v1",
    "File write is not Catalog application",
    "1..1024 UTF-8 bytes",
    "已处于 Develop，不自动切换模块",
    "持久确认 owned",
    "当前 generation",
    "已有 virtual copy 的 create 和所有 update",
    "fresh inspect 不能重新授予所有权",
    "不自动重试",
    "默认自动",
    "--no-auto-reread",
    "只读 SDK",
    "完整选区",
    "GUI",
    "catalog_verified",
    "sidecar_verified",
    "dispatched",
    "workbench",
    "episode",
    "inspect",
    "get/diff/result",
    "unknown",
)

FAILURE_CODES = (
    "confirmation_required",
    "session_blocked",
    "stale_token",
    "token_expired",
    "stale_snapshot",
    "readback_mismatch",
    "unknown_outcome",
    "archive_not_allowed",
    "archive_conflict",
)

FORBIDDEN_INTERNAL_TERMS = (
    "lr-develop-agent",
    "/Users/",
    "D3 ",
    "D4 ",
    "D9 ",
    "M5",
    "B1 ",
    "B2 ",
)


@pytest.fixture
def manifest():
    return prompt.load_manifest()


@pytest.fixture
def manifest_file(tmp_path, monkeypatch):
    directory = tmp_path / "prompts"
    directory.mkdir()
    lookup = Mock(return_value=SimpleNamespace(joinpath=lambda *parts: tmp_path.joinpath(*parts)))
    monkeypatch.setattr(prompt.resources, "files", lookup)
    return directory / "manifest.json", lookup


@pytest.mark.parametrize("level", LEVELS)
def test_exact_compilation_and_public_terms(manifest, level):
    compiled = prompt.compile_instructions(level, manifest)
    assert compiled.startswith(f"权限启动锁定为 {level}。\n\n## core\n")
    for term in CORE_TERMS:
        assert term in compiled, f"Missing expected public instruction term: {term!r}"


def test_manifest_has_no_internal_codenames_or_private_paths(manifest):
    compiled = prompt.compile_instructions("read", manifest)
    raw = json.dumps(manifest, ensure_ascii=False)
    for forbidden in FORBIDDEN_INTERNAL_TERMS:
        assert forbidden not in compiled, f"Internal term leaked into instructions: {forbidden!r}"
        assert forbidden not in raw, f"Internal term leaked into manifest.json: {forbidden!r}"


def test_five_ordered_sections_and_owned_required_fragments(manifest):
    assert [section["id"] for section in manifest["sections"]] == list(SECTION_IDS)
    for section in manifest["sections"]:
        assert section["required_fragments"], section["id"]
        for fragment in section["required_fragments"]:
            assert fragment in section["body"], (section["id"], fragment)


def test_failure_codes_remain_required_without_fixed_http_status_mapping(manifest):
    recovery = next(s for s in manifest["sections"] if s["id"] == "failure-recovery")
    for code in FAILURE_CODES:
        assert code in recovery["body"]
        assert code in recovery["required_fragments"]
    # Codes describe business outcomes, not fixed transport statuses.
    assert not re.search(r"\b(?:404|409|500|503)\b", recovery["body"])


def test_unscoped_legacy_guidance_is_absent(manifest):
    forbidden = {
        "safety": ("全局显影仅接受 58 项标量白名单", "expected_token 是插件端单次消费"),
        "workflow": ("HTTP 必须提供 expected_context",),
        "failure-recovery": ("遇到 unknown、unknown_outcome 或 may_have_written=true",),
    }
    for section in manifest["sections"]:
        for phrase in forbidden.get(section["id"], ()):
            assert phrase not in section["body"]
            assert phrase not in section["required_fragments"]


@pytest.mark.anyio
@pytest.mark.parametrize("level", LEVELS)
@pytest.mark.parametrize("probe_action", sorted(
    {"snapshot_probe"} | bridge.PROBE_WRITE_ACTIONS | bridge.TIMING_ACTIONS
    | {"snapshot_catalog_probe", "capability_diagnostic", "work_archive_intent"},
))
async def test_snapshot_probe_is_not_exposed_by_any_mcp_tool(
    tmp_path, monkeypatch, level, probe_action,
):
    from palantir_mcp import server as server_module

    # Discover real schemas in memory; never start a server or dispatch a tool/bridge call.
    monkeypatch.setenv("HOME", str(tmp_path))
    forbidden = Mock(side_effect=AssertionError("discovery must not access host services"))
    monkeypatch.setattr(bridge.BridgeClient, "call", forbidden)
    monkeypatch.setattr(server_module.ExifTool, "_run", forbidden)
    monkeypatch.setattr(server_module.LightroomRereader, "reread", forbidden)
    settings = Settings(
        level=Level(level), log_dir=tmp_path / "audit", allow_roots=(tmp_path,),
        exiftool=str(tmp_path / "no-exiftool"), auto_reread=False,
    )
    tools = await server_module.create_server(settings).list_tools()
    assert len(tools) == 10
    for tool in tools:
        assert tool.name != probe_action
        assert tool.name != "model"
        # The serialized schema includes nested branches/definitions, not only the top enum.
        assert probe_action not in json.dumps(tool.inputSchema), tool.name
    forbidden.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("level", LEVELS)
async def test_archive_actions_are_workbench_only_with_startup_permissions(
    tmp_path, monkeypatch, manifest, level,
):
    from palantir_mcp import server as server_module

    monkeypatch.setenv("HOME", str(tmp_path))
    forbidden = Mock(side_effect=AssertionError("schema inspection must not dispatch"))
    monkeypatch.setattr(bridge.BridgeClient, "call", forbidden)
    monkeypatch.setattr(server_module.ExifTool, "_run", forbidden)
    monkeypatch.setattr(server_module.LightroomRereader, "reread", forbidden)
    settings = Settings(
        level=Level(level), log_dir=tmp_path / "audit", allow_roots=(tmp_path,),
        exiftool=str(tmp_path / "no-exiftool"), auto_reread=False,
    )
    tools = await server_module.create_server(settings).list_tools()
    assert {tool.name for tool in tools} == {
        "image", "xmp", "catalog", "develop", "workbench", "mask", "config", "lr_ops",
        "photoshop", "nx_studio",
    }
    for tool in tools:
        if tool.name != "workbench":
            assert "archive_plan" not in json.dumps(tool.inputSchema)
            assert "archives" not in json.dumps(tool.inputSchema)
    schema = next(tool.inputSchema for tool in tools if tool.name == "workbench")
    properties = schema["properties"]
    actions = set(properties["action"]["enum"])
    assert "archives" in actions
    assert ("archive_plan" in actions) is (level != "read")
    assert "archives" in server_module.WORKBENCH_READS
    assert "archive_plan" in server_module.WORKBENCH_WRITES
    assert not {"work_archive_intent", "capability_diagnostic"} & actions
    assert properties["limit"] == {"type": "integer", "minimum": 1, "maximum": 100}
    assert properties["offset"] == {"type": "integer", "minimum": 0, "maximum": 4096}
    for action in {"archive_plan", "archives"} & actions:
        branch = next(item for item in schema["oneOf"]
                      if item["properties"]["action"] == {"const": action})
        assert set(branch["required"]) == (workbench.FIELDS[action] - {"operation"}) | {"action"}
        assert set(branch["properties"]) == set(branch["required"]) | workbench.OPTIONAL[action]
        assert branch["additionalProperties"] is False
    forbidden.assert_not_called()


@pytest.mark.parametrize("level", LEVELS)
@pytest.mark.parametrize("section_index", range(len(SECTION_IDS)), ids=SECTION_IDS)
def test_every_paragraph_is_live_and_emitted_verbatim_once(manifest, level, section_index):
    original = prompt.compile_instructions(level, manifest)
    section = manifest["sections"][section_index]
    previous_body = section["body"]
    paragraphs = previous_body.split("\n\n")
    markers = [f"[[{section['id']}:paragraph:{index}]]" for index in range(len(paragraphs))]
    section["body"] = "\n\n".join(
        marker + paragraph for marker, paragraph in zip(markers, paragraphs, strict=True)
    )
    compiled = prompt.compile_instructions(level, manifest)
    assert compiled == original.replace(previous_body, section["body"], 1)
    assert compiled.count(section["body"]) == 1
    for marker, paragraph in zip(markers, paragraphs, strict=True):
        assert compiled.count(marker + paragraph) == 1


@pytest.mark.parametrize("level", LEVELS)
def test_only_runtime_permission_line_changes_and_braces_are_literal(manifest, level):
    literal = '\n\n {level} {settings.level.value} {{literal}} {"params": {"Exposure2012": 0}} \n'
    for section in manifest["sections"]:
        section["body"] += literal
    compiled = prompt.compile_instructions(level, manifest)
    permission, body = compiled.split("\n", 1)
    assert permission == f"权限启动锁定为 {level}。"
    assert body == prompt.compile_instructions("read", manifest).split("\n", 1)[1]
    assert compiled.count(literal) == len(SECTION_IDS)


@pytest.mark.parametrize("level", [None, True, 1, "", "READ", "admin", "read\nfull", [], {}])
def test_invalid_level_fails_before_loading(monkeypatch, level):
    load = Mock(side_effect=AssertionError("invalid level must not load instructions"))
    monkeypatch.setattr(prompt, "load_manifest", load)
    with pytest.raises(ValueError, match="Permission level"):
        prompt.compile_instructions(level)
    load.assert_not_called()


@pytest.mark.parametrize("value", [None, [], {}, True, "instructions", 1])
def test_invalid_manifest_root_fails_for_loader_and_explicit_compile(
    manifest_file, monkeypatch, value,
):
    path, _ = manifest_file
    path.write_text(json.dumps(value), encoding="utf-8")
    with pytest.raises(ValueError):
        prompt.load_manifest()
    # None intentionally selects the loader; falsey explicit values must not do so.
    if value is not None:
        load = Mock(side_effect=AssertionError("explicit manifests must not fall back"))
        monkeypatch.setattr(prompt, "load_manifest", load)
    with pytest.raises(ValueError):
        prompt.compile_instructions("read", value)
    if value is not None:
        load.assert_not_called()


@pytest.mark.parametrize("version", [None, True, 1.0, "1", 0, 2])
def test_invalid_schema_version(manifest, version):
    manifest["schema_version"] = version
    with pytest.raises(ValueError, match="schema_version"):
        prompt.compile_instructions("read", manifest)


@pytest.mark.parametrize("key", ["schema_version", "sections"])
def test_missing_top_level_fields(manifest, key):
    del manifest[key]
    with pytest.raises(ValueError):
        prompt.compile_instructions("read", manifest)


@pytest.mark.parametrize("sections", [None, {}, "core", [], [None] * 5])
def test_malformed_sections(manifest, sections):
    manifest["sections"] = sections
    with pytest.raises(ValueError):
        prompt.compile_instructions("read", manifest)


@pytest.mark.parametrize("section_index", range(len(SECTION_IDS)), ids=SECTION_IDS)
def test_missing_sections_never_fall_back(manifest, monkeypatch, section_index):
    del manifest["sections"][section_index]
    load = Mock(side_effect=AssertionError("explicit manifests must not fall back"))
    monkeypatch.setattr(prompt, "load_manifest", load)
    with pytest.raises(ValueError):
        prompt.compile_instructions("read", manifest)
    load.assert_not_called()


@pytest.mark.parametrize("change", ["reverse", "duplicate", "extra", "unknown"])
def test_section_identity_order_and_count_are_strict(manifest, change):
    sections = manifest["sections"]
    if change == "reverse":
        sections.reverse()
    elif change == "duplicate":
        sections[1] = copy.deepcopy(sections[0])
    elif change == "extra":
        sections.append(copy.deepcopy(sections[0]))
    else:
        sections[1]["id"] = "saftey"
    with pytest.raises(ValueError):
        prompt.compile_instructions("read", manifest)


@pytest.mark.parametrize("key", ["id", "body", "required_fragments"])
@pytest.mark.parametrize("section_index", [1, 4], ids=["safety", "failure-recovery"])
def test_safety_and_failure_recovery_fields_are_required(manifest, key, section_index):
    del manifest["sections"][section_index][key]
    with pytest.raises(ValueError):
        prompt.compile_instructions("read", manifest)


@pytest.mark.parametrize("value", [None, True, 1, [], {}, "", " \n\t"])
def test_invalid_body(manifest, value):
    manifest["sections"][1]["body"] = value
    with pytest.raises(ValueError, match="body"):
        prompt.compile_instructions("read", manifest)


@pytest.mark.parametrize("value", [None, {}, "SDK", [], [None], [True], [1], [""], [" \n"]])
def test_invalid_required_fragments(manifest, value):
    manifest["sections"][1]["required_fragments"] = value
    with pytest.raises(ValueError, match="required_fragments"):
        prompt.compile_instructions("read", manifest)


def test_duplicate_required_fragments_are_rejected(manifest):
    fragments = manifest["sections"][1]["required_fragments"]
    fragments.append(fragments[0])
    with pytest.raises(ValueError, match="duplicate required_fragments"):
        prompt.compile_instructions("read", manifest)


@pytest.mark.parametrize("section_index", range(len(SECTION_IDS)), ids=SECTION_IDS)
def test_fragment_elsewhere_cannot_satisfy_own_section(manifest, section_index):
    section = manifest["sections"][section_index]
    fragment = "required-fragment-only-in-another-section"
    section["required_fragments"].append(fragment)
    manifest["sections"][(section_index + 1) % len(SECTION_IDS)]["body"] += fragment
    with pytest.raises(ValueError, match="missing required fragment"):
        prompt.compile_instructions("read", manifest)


@pytest.mark.parametrize("section_index", range(len(SECTION_IDS)), ids=SECTION_IDS)
def test_declared_required_fragment_cannot_be_deleted(manifest, section_index):
    section = manifest["sections"][section_index]
    fragment = section["required_fragments"][0]
    section["body"] = section["body"].replace(fragment, "")
    with pytest.raises(ValueError, match="missing required fragment"):
        prompt.compile_instructions("read", manifest)


@pytest.mark.parametrize("scope", ["root", "section"])
def test_unknown_fields_cannot_hide_dead_instructions(manifest, scope):
    target = manifest if scope == "root" else manifest["sections"][0]
    target["unused_instructions"] = "This content would never be compiled"
    with pytest.raises(ValueError):
        prompt.compile_instructions("read", manifest)


def test_loader_uses_package_resource_and_returns_fresh_data(manifest, manifest_file):
    path, lookup = manifest_file
    path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    loaded = prompt.load_manifest()
    lookup.assert_called_once_with("palantir_mcp")
    assert loaded == manifest
    loaded["sections"][0]["body"] = "changed in memory"
    assert prompt.load_manifest() == manifest


@pytest.mark.parametrize("payload", [
    b"", b"{", b"\xff", b'{"schema_version": 1,}',
    b'{"schema_version": 1, "schema_version": 1, "sections": []}',
    b'{"schema_version": 1, "sections": [], "sections": []}',
])
def test_bad_resource_fails_loading_and_default_compilation(manifest_file, payload):
    path, _ = manifest_file
    path.write_bytes(payload)
    for call in (prompt.load_manifest, lambda: prompt.compile_instructions("read")):
        with pytest.raises(ValueError):
            call()


def test_duplicate_nested_json_keys_fail(manifest, manifest_file):
    path, _ = manifest_file
    raw = json.dumps(manifest).replace('"id": "safety"', '"id": "safety", "id": "safety"', 1)
    path.write_text(raw, encoding="utf-8")
    with pytest.raises(ValueError, match="Duplicate manifest key: id"):
        prompt.load_manifest()


def test_missing_resource_fails_without_cached_or_embedded_fallback(manifest, manifest_file):
    path, _ = manifest_file
    assert not path.exists()
    with pytest.raises(FileNotFoundError):
        prompt.load_manifest()
    with pytest.raises(FileNotFoundError):
        prompt.compile_instructions("patch")
    # An explicitly supplied valid manifest is the only no-IO compilation path.
    assert prompt.compile_instructions("patch", manifest).startswith("权限启动锁定为 patch。")


def test_invalid_resource_after_success_is_not_cached(manifest, manifest_file):
    path, _ = manifest_file
    path.write_text(json.dumps(manifest), encoding="utf-8")
    prompt.compile_instructions("read")
    path.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError):
        prompt.compile_instructions("read")


def test_resources_compile_from_zip_without_filesystem_package(tmp_path, manifest):
    """Exercise Traversable/zipimport rather than Path(__file__) or source-tree IO."""
    archive = tmp_path / "package.zip"
    package = resources.files("palantir_mcp")
    with ZipFile(archive, "w") as zipped:
        for relative in ("__init__.py", "prompt.py", "prompts/manifest.json"):
            zipped.writestr("palantir_mcp/" + relative, package.joinpath(relative).read_bytes())
    code = (
        "import json, sys; sys.path.insert(0, sys.argv[1]); "
        "from palantir_mcp import prompt; "
        "assert prompt.__file__.startswith(sys.argv[1]); "
        "print(json.dumps([prompt.load_manifest(), prompt.compile_instructions('full')]))"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-c", code, str(archive)], cwd=tmp_path,
        capture_output=True, text=True, check=True, timeout=10,
    )
    assert json.loads(result.stdout) == [manifest, prompt.compile_instructions("full", manifest)]
