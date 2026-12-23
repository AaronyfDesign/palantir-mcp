import copy
from dataclasses import replace
from unittest.mock import Mock

import jsonschema
import pytest
from jsonschema.exceptions import ValidationError
from mcp.server.fastmcp.exceptions import ToolError

from palantir_mcp import interop_ir
from palantir_mcp import server as server_module
from palantir_mcp.server import create_server
from palantir_mcp.settings import Level


def recipe(source_format="raw"):
    return {
        "schema_version": "nt-recipe-ir-v1",
        "pipeline_mode": "acr_compat",
        "source_context": {"source_format": source_format, "origin_engine": "nt_studio"},
        "semantic": {
            "white_balance": {"mode": "as_shot"},
            "tone_linear": {
                "contrast": 12,
                "curves": {"rgb": [[0, 10], [128, 140], [255, 245]]},
            },
        },
        "fidelity_ledger": [],
    }


def payload(result):
    return result[1] if isinstance(result, tuple) else result.structuredContent


def forbid_side_effects(service, monkeypatch):
    forbidden = Mock(side_effect=AssertionError("read-only compilation attempted a side effect"))
    monkeypatch.setattr(service.audit, "append", forbidden)
    for method in ("diff", "patch", "restore"):
        monkeypatch.setattr(server_module.XmpWriter, method, forbidden)
    monkeypatch.setattr(server_module.SidecarSynchronizer, "sync", forbidden)
    monkeypatch.setattr(server_module.BridgeClient, "call", forbidden)
    monkeypatch.setattr(server_module.FilePolicy, "sidecar", forbidden)
    monkeypatch.setattr(server_module.FilePolicy, "image", forbidden)
    return forbidden


@pytest.mark.anyio
@pytest.mark.parametrize("level", list(Level))
async def test_compile_recipe_ir_is_disk_free_and_never_calls_write_or_bridge_paths(
    settings, tmp_path, monkeypatch, level
):
    service = create_server(replace(settings, level=level))
    forbidden = forbid_side_effects(service, monkeypatch)
    source = recipe()
    original = copy.deepcopy(source)

    plan = payload(
        await service.call_tool(
            "xmp",
            {
                "action": "compile_recipe_ir",
                "recipe": source,
            },
        )
    )

    assert source == original
    assert plan["schema_version"] == "palantir-interop-plan-v1"
    assert plan["edits"] == {"Contrast2012": 12, "ToneCurvePV2012": [0, 10, 128, 140, 255, 245]}
    assert plan["requires_human_confirmation"] is True
    assert plan["confirmation_reasons"]
    assert plan["max_plan_items"] == 64
    assert plan["read_only"] is True and plan["writes_performed"] is False
    assert not {"confirmed", "expected_token", "request_id", "write_authorized"} & plan.keys()
    assert not settings.log_dir.exists()
    assert list(tmp_path.iterdir()) == []
    forbidden.assert_not_called()


@pytest.mark.anyio
async def test_compile_recipe_ir_schema_is_strict_and_does_not_widen_legacy_actions(
    settings, monkeypatch
):
    service = create_server(settings)
    tools = {tool.name: tool for tool in await service.list_tools()}
    schema = tools["xmp"].inputSchema
    jsonschema.Draft202012Validator.check_schema(schema)
    assert "compile_recipe_ir" in schema["properties"]["action"]["enum"]
    forbidden = forbid_side_effects(service, monkeypatch)

    for extra in (
        {"path": "/not-opened.NEF"},
        {"params": {"Exposure2012": 1}},
        {"confirmed": True},
        {"expected_token": "not-authorization"},
        {"request_id": "not-authorization"},
    ):
        with pytest.raises(ValidationError):
            await service.call_tool(
                "xmp",
                {
                    "action": "compile_recipe_ir",
                    "recipe": recipe(),
                    **extra,
                },
            )
    for field, value in (("recipe", recipe()), ("current_relative_wb", {})):
        with pytest.raises(ValidationError):
            await service.call_tool(
                "xmp",
                {
                    "action": "plan_check",
                    "params": {},
                    field: value,
                },
            )
    with pytest.raises(ValidationError):
        await service.call_tool(
            "xmp",
            {
                "action": "compile_recipe_ir",
                "recipe": '{"schema_version":"nt-recipe-ir-v1"}',
            },
        )
    forbidden.assert_not_called()


@pytest.mark.anyio
async def test_compile_recipe_ir_compiles_jpg_relative_wb_without_mixing_wb_families(
    settings, monkeypatch
):
    service = create_server(settings)
    forbidden = forbid_side_effects(service, monkeypatch)
    source = recipe("jpg")
    source["semantic"]["white_balance"] = {
        "mode": "relative_rgb",
        "relative_temp_delta": -20,
        "relative_tint_delta": 10,
    }
    source["semantic"]["tone_linear"] = {"contrast": 5}

    plan = payload(
        await service.call_tool(
            "xmp",
            {
                "action": "compile_recipe_ir",
                "recipe": source,
                "current_relative_wb": {"IncrementalTemperature": 10, "IncrementalTint": -5},
            },
        )
    )

    assert plan["edits"] == {
        "Contrast2012": 5,
        "IncrementalTemperature": -10,
        "IncrementalTint": 5,
    }
    assert not {"Temp", "Tint"} & plan["edits"].keys()
    assert plan["white_balance"]["path"] == "relative_rgb"
    forbidden.assert_not_called()


@pytest.mark.anyio
async def test_compile_recipe_ir_errors_are_fail_closed_and_also_skip_error_audit(
    settings, monkeypatch
):
    service = create_server(settings)
    forbidden = forbid_side_effects(service, monkeypatch)
    source = recipe()
    source["semantic"]["color_manifold"] = {
        "color_grading_3way": {"ColorGradeShadowHue": 10},
    }

    with pytest.raises((ValueError, ToolError), match="remains blocked"):
        await service.call_tool("xmp", {"action": "compile_recipe_ir", "recipe": source})
    with pytest.raises(ValidationError, match="pipeline_mode"):
        await service.call_tool(
            "xmp",
            {
                "action": "compile_recipe_ir",
                "recipe": {"schema_version": "nt-recipe-ir-v1"},
            },
        )
    assert not settings.log_dir.exists()
    forbidden.assert_not_called()


@pytest.mark.anyio
async def test_compile_recipe_ir_enforces_shared_batch_limit_without_partial_plan(
    settings, monkeypatch
):
    monkeypatch.setattr(interop_ir, "MAX_PLAN_ITEMS", 2)
    service = create_server(settings)
    forbidden = forbid_side_effects(service, monkeypatch)
    source = recipe()
    source["semantic"]["tone_linear"] = {"contrast": 1, "whites": 2, "blacks": 3}

    with pytest.raises((ValueError, ToolError), match="at most 2"):
        await service.call_tool("xmp", {"action": "compile_recipe_ir", "recipe": source})
    assert not settings.log_dir.exists()
    forbidden.assert_not_called()


def forbid_all_path_io(monkeypatch, forbidden):
    from pathlib import Path

    for method in ("open", "read_text", "read_bytes", "write_text", "write_bytes"):
        monkeypatch.setattr(Path, method, forbidden)


@pytest.mark.anyio
@pytest.mark.parametrize("level", list(Level))
async def test_export_recipe_ir_all_levels_are_disk_free_and_fail_closed_without_audit(
    settings, tmp_path, monkeypatch, level
):
    service = create_server(replace(settings, level=level))
    forbidden = forbid_side_effects(service, monkeypatch)
    forbid_all_path_io(monkeypatch, forbidden)
    settings_input = {
        "Temperature": 4000,
        "Tint": 0,
        "Exposure2012": 0.2,
        "Dehaze": 8,
        "FutureOpaque": {"keep": [1, 2]},
    }
    original = copy.deepcopy(settings_input)

    result = payload(
        await service.call_tool(
            "xmp",
            {
                "action": "export_recipe_ir",
                "source_type": "raw",
                "develop_settings": settings_input,
            },
        )
    )

    assert settings_input == original
    assert result["read_only"] is True and result["writes_performed"] is False
    jsonschema.validate(result["recipe_ir"], server_module.RECIPE_IR_SCHEMA)
    assert result["recipe_ir"]["passthrough"]["xmp_unknown_crs_tags"]["FutureOpaque"] == {
        "keep": [1, 2]
    }
    assert (
        next(row for row in result["fidelity_ledger"] if row["op"] == "lightroom.Dehaze")["tier"]
        == "parametric_approx"
    )
    with pytest.raises((ValueError, ToolError)):
        await service.call_tool(
            "xmp",
            {
                "action": "export_recipe_ir",
                "source_type": "jpg",
                "develop_settings": {"Temperature": 5000, "Tint": 0},
            },
        )
    assert not settings.log_dir.exists()
    assert list(tmp_path.iterdir()) == []
    forbidden.assert_not_called()


@pytest.mark.anyio
async def test_export_recipe_ir_schema_is_strict_and_does_not_widen_legacy_actions(
    settings, monkeypatch
):
    service = create_server(settings)
    tools = {tool.name: tool for tool in await service.list_tools()}
    schema = tools["xmp"].inputSchema
    jsonschema.Draft202012Validator.check_schema(schema)
    assert "export_recipe_ir" in schema["properties"]["action"]["enum"]
    forbidden = forbid_side_effects(service, monkeypatch)
    valid = {
        "action": "export_recipe_ir",
        "source_type": "raw",
        "develop_settings": {},
    }
    for extra in (
        {"path": "/not-opened.NEF"},
        {"params": {"Exposure2012": 1}},
        {"confirmed": True},
        {"recipe": recipe()},
        {"unknown": True},
        {"source_context": {"unknown": 1}},
        {"develop_settings": "not-an-object"},
    ):
        with pytest.raises(ValidationError):
            await service.call_tool("xmp", {**valid, **extra})
    with pytest.raises(ValidationError):
        await service.call_tool(
            "xmp",
            {
                "action": "plan_check",
                "params": {},
                "source_type": "raw",
            },
        )
    with pytest.raises(ValidationError):
        await service.call_tool(
            "xmp",
            {
                "action": "export_recipe_ir",
                "develop_settings": {},
            },
        )
    forbidden.assert_not_called()


@pytest.mark.anyio
async def test_export_recipe_ir_xmp_text_is_in_memory_and_preserves_nt_verbatim(
    settings, tmp_path, monkeypatch
):
    service = create_server(settings)
    forbidden = forbid_side_effects(service, monkeypatch)
    forbid_all_path_io(monkeypatch, forbidden)
    xmp_text = (
        '<x:xmpmeta xmlns:x="adobe:ns:meta/" '
        'xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" '
        'xmlns:crs="http://ns.adobe.com/camera-raw-settings/1.0/" '
        'xmlns:nt="https://miril.local/ns/nt/1.0/"><rdf:RDF><rdf:Description '
        'crs:Temperature="5000" crs:Exposure2012="0.2" '
        'nt:RecipeIR="{&quot;keep&quot;:true}" nt:Future="opaque"/>'
        "</rdf:RDF></x:xmpmeta>"
    )

    result = payload(
        await service.call_tool(
            "xmp",
            {
                "action": "export_recipe_ir",
                "source_type": "raw",
                "xmp_text": xmp_text,
            },
        )
    )

    assert result["recipe_ir"]["semantic"]["tone_linear"]["exposure_ev"] == 0.2
    assert result["preserved_nt_metadata"]["nt:RecipeIR"] == '{"keep":true}'
    assert result["preserved_nt_metadata"]["nt:Future"] == "opaque"
    assert result["recipe_ir"]["passthrough"]["xmp_unknown_crs_tags"]["nt:Future"] == "opaque"
    jsonschema.validate(result["recipe_ir"], server_module.RECIPE_IR_SCHEMA)
    assert not settings.log_dir.exists()
    assert list(tmp_path.iterdir()) == []
    forbidden.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("level", list(Level))
async def test_compile_recipe_ir_curve_opt_in_all_levels_is_disk_free_and_fail_closed(
    settings, tmp_path, monkeypatch, level
):
    service = create_server(replace(settings, level=level))
    forbidden = forbid_side_effects(service, monkeypatch)
    forbid_all_path_io(monkeypatch, forbidden)
    source = recipe()
    source["semantic"]["tone_linear"] = {
        "tone_curve_domain": "display_srgb_gamma",
        "curves": {"rgb": [[0.0, 0.0], [63.75, 51.0], [127.5, 153.0], [255.0, 255.0]]},
    }

    async def compile_source(**extra):
        return payload(
            await service.call_tool(
                "xmp", {"action": "compile_recipe_ir", "recipe": source, **extra}
            )
        )

    baseline = await compile_source()
    explicit_false = await compile_source(allow_approximate_curve_domain=False)
    assert baseline == explicit_false
    assert "ToneCurvePV2012" not in baseline["edits"]
    assert baseline["degradations"][0]["tier"] == "unsupported_passthrough"

    plan = await compile_source(allow_approximate_curve_domain=True)
    assert plan["edits"]["ToneCurvePV2012"] == [
        0.0, 0.0, 63.75, 8.441715, 127.5, 81.229428, 255.0, 255.0
    ]
    assert plan["requires_human_confirmation"] is True
    assert any(
        row["tier"] == "parametric_approx" and row["surrogate"] == "ToneCurvePV2012"
        for row in plan["fidelity_ledger"]
    )
    assert plan["read_only"] is True and plan["writes_performed"] is False
    assert not {"confirmed", "expected_token", "request_id", "write_authorized"} & plan.keys()

    for invalid in ("true", 1, None):
        with pytest.raises(ValidationError):
            await compile_source(allow_approximate_curve_domain=invalid)
    assert not settings.log_dir.exists()
    assert list(tmp_path.iterdir()) == []
    forbidden.assert_not_called()
