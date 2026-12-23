import copy
import json
import math
import os
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from palantir_mcp.audit import AuditLog
from palantir_mcp.interop_ir import (
    InteropError,
    compile_ir,
    validate_ir,
)
from palantir_mcp.interop_ir import (
    export_ir as interop_export,
)
from palantir_mcp.params import validate_wb_request
from palantir_mcp.settings import Level
from palantir_mcp.writes import XmpWriter
from palantir_mcp.xmp import CRS, RDF

_FIXTURE_ENV = os.environ.get("NT_INTEROP_FIXTURE_ROOT", "").strip()
FIXTURE_ROOT = Path(_FIXTURE_ENV) if _FIXTURE_ENV else Path("/nonexistent-interop-fixtures")
GOLDEN_NAMES = ("z6iii-2500k-raw", "d65-portrait-adl", "jpg-relative-wb")
_NKSC_ENV = os.environ.get("NT_BRIDGE_FIXTURE_ROOT", "").strip()
NKSC_FIXTURE_ROOT = Path(_NKSC_ENV) if _NKSC_ENV else Path("/nonexistent-nksc-fixtures")
_CLI_ENV = os.environ.get("NT_INTEROP_CLI", "").strip()
NT_INTEROP_CLI = Path(_CLI_ENV) if _CLI_ENV else Path("/nonexistent-interop-cli")

pytestmark = pytest.mark.skipif(
    not (_FIXTURE_ENV and FIXTURE_ROOT.is_dir()),
    reason="Cross-engine golden fixtures are not configured (set NT_INTEROP_FIXTURE_ROOT)",
)


def load_recipe(name):
    return json.loads((FIXTURE_ROOT / f"{name}.ir.json").read_text(encoding="utf-8"))


def opaque_xml(data):
    root = ET.fromstring(data)
    description = root.find(f".//{{{RDF}}}Description")
    assert description is not None
    description.attrib.pop(f"{{{CRS}}}Exposure2012")
    return ET.tostring(root)


def test_z6iii_golden_uses_declared_2500k_and_preserves_green_energy_without_dcp_relaxation():
    source = load_recipe("z6iii-2500k-raw")
    with pytest.raises(InteropError) as excinfo:
        compile_ir(source)
    assert excinfo.value.code == "DCP_DIGEST_REQUIRED"

    # The upstream fixture intentionally omits a DCP digest. Keep that hard failure above;
    # compile its independent WB/tone view without inventing a profile digest or calibration.
    source["semantic"].pop("color_base")
    original = copy.deepcopy(source)
    plan = compile_ir(source)
    assert source == original
    assert plan["edits"] == {
        "Temp": 2500,
        "Tint": 0,
        "Exposure2012": 0.05,
        "Contrast2012": 5.0,
        "Whites2012": 3.0,
        "Blacks2012": -2.0,
    }
    wb = plan["white_balance"]
    assert wb["cct_source"] == "declared_cct_duv_with_camera_neutral"
    assert wb["physical_green_gain"] == pytest.approx(0.868)
    assert wb["exposure_compensation_requested_ev"] == pytest.approx(math.log2(0.868))
    assert wb["exposure_compensation_applied_ev"] == -0.2
    assert wb["exposure_ev_before_wb"] == 0.25
    assert wb["exposure_ev_after_wb"] == 0.05
    assert any(row["code"] == "WB_EXPOSURE_COMPENSATION_QUANTIZED" for row in plan["degradations"])
    assert not {"IncrementalTemperature", "IncrementalTint"} & plan["edits"].keys()
    validate_wb_request(plan["edits"])


def test_d19_golden_never_impersonates_global_shadows_and_preserves_native_payload():
    plan = compile_ir(load_recipe("d65-portrait-adl"))

    assert plan["edits"]["Temp"] == 6504
    assert plan["edits"]["Exposure2012"] == 0.35
    assert "Shadows2012" not in plan["edits"]
    assert "Highlights2012" not in plan["edits"]
    degradation = next(
        row for row in plan["degradations"] if row["code"] == "ACTIVE_D_LIGHTING_SPATIAL"
    )
    assert degradation["tier"] == "unsupported_passthrough"
    assert degradation["action"] == "preserved_without_emitting_a_target"
    assert plan["passthrough"]["xmp_unknown_crs_tags"]["nt:D19SpatialTone"] == (
        '{"mode":"high","strength":75,"source":"NX-D19"}'
    )


def test_jpg_golden_emits_only_relative_wb_targets():
    plan = compile_ir(
        load_recipe("jpg-relative-wb"),
        current_relative_wb={"IncrementalTemperature": 3, "IncrementalTint": -2},
    )

    assert plan["edits"] == {
        "IncrementalTemperature": 15,
        "IncrementalTint": -9,
        "Exposure2012": 0.15,
        "Contrast2012": 4.0,
    }
    assert not {"Temp", "Tint"} & plan["edits"].keys()
    assert plan["white_balance"]["path"] == "relative_rgb"
    validate_wb_request(plan["edits"])


@pytest.mark.parametrize("name", GOLDEN_NAMES)
def test_golden_xmp_nt_namespace_survives_controlled_patch_and_byte_exact_restore(
    settings, tmp_path, name
):
    fixture = FIXTURE_ROOT / f"{name}.xmp"
    fixture_bytes = fixture.read_bytes()
    path = tmp_path / fixture.name
    shutil.copyfile(fixture, path)
    original = path.read_bytes()
    config = replace(settings, level=Level.PATCH, allow_roots=(tmp_path,))
    writer = XmpWriter(config, AuditLog(config.log_dir))

    result = writer.patch(str(path), {"Exposure2012": 0.5})
    updated = path.read_bytes()

    assert opaque_xml(updated) == opaque_xml(original)
    assert b'xmlns:nt="https://miril.local/ns/nt/1.0/"' in updated
    assert b"nt:RecipeIR=" in updated
    if name == "d65-portrait-adl":
        assert b"nt:D19SpatialTone=" in updated
        assert b"crs:Shadows2012=" not in updated
    assert Path(result["backup_path"]).read_bytes() == original
    writer.restore(str(path), result["backup_path"])
    assert path.read_bytes() == original
    assert fixture.read_bytes() == fixture_bytes


@pytest.mark.parametrize("name", GOLDEN_NAMES)
def test_golden_xmp_export_preserves_physical_semantics_and_nt_metadata(name):
    source = load_recipe(name)
    fixture = FIXTURE_ROOT / f"{name}.xmp"
    before = fixture.read_bytes()

    result = interop_export(
        source_type=source["source_context"]["source_format"], xmp_text=before.decode()
    )
    recipe = result["recipe_ir"]

    assert validate_ir(recipe) == recipe
    assert recipe["pipeline_mode"] == source["pipeline_mode"]
    assert recipe["semantic"]["white_balance"] == source["semantic"]["white_balance"]
    assert recipe["semantic"]["tone_linear"] == source["semantic"]["tone_linear"]
    assert json.loads(result["preserved_nt_metadata"]["nt:RecipeIR"]) == source
    assert fixture.read_bytes() == before
    if name == "z6iii-2500k-raw":
        assert "color_base" not in recipe["semantic"], "Do not invent a DCP from nt:RecipeIR"
    if name == "d65-portrait-adl":
        assert recipe["semantic"]["spatial_tone"] == source["semantic"]["spatial_tone"]
        assert recipe["semantic"]["color_manifold"] == source["semantic"]["color_manifold"]
        assert (
            recipe["passthrough"]["xmp_unknown_crs_tags"]["nt:D19SpatialTone"]
            == (source["passthrough"]["xmp_unknown_crs_tags"]["nt:D19SpatialTone"])
        )
        assert "Shadows2012" not in recipe["semantic"]["tone_linear"]
    if name == "jpg-relative-wb":
        assert not {"cct_k", "duv", "camera_neutral"} & recipe["semantic"]["white_balance"].keys()


@pytest.mark.parametrize("name", GOLDEN_NAMES)
def test_golden_compile_export_roundtrip_recovers_supported_wb_and_tone(name):
    source = load_recipe(name)
    # The z6iii DCP lacks its required digest by fixture design. Its independent WB/tone
    # view is the round-trip target; no profile or digest is synthesized here.
    source["semantic"].pop("color_base", None)
    current = {"IncrementalTemperature": 3, "IncrementalTint": -2}
    plan = compile_ir(source, current_relative_wb=current if name == "jpg-relative-wb" else None)
    wb = source["semantic"]["white_balance"]
    context = {}
    if "camera_neutral" in wb:
        context["as_shot_neutral"] = wb["camera_neutral"]
    if "exposure_compensation_from_wb_ev" in wb:
        context["exposure_compensation_from_wb_ev"] = wb["exposure_compensation_from_wb_ev"]
    if name == "jpg-relative-wb":
        context["current_relative_wb"] = current

    result = interop_export(
        plan["edits"], source["source_context"]["source_format"], source_context=context
    )
    recipe = result["recipe_ir"]

    assert validate_ir(recipe) == recipe
    assert recipe["semantic"]["white_balance"] == wb
    assert recipe["semantic"]["tone_linear"] == source["semantic"]["tone_linear"]
    assert result["read_only"] is True and result["writes_performed"] is False


def test_golden_xmp_export_preserves_injected_unknown_crs_and_nt_without_fixture_mutation():
    fixture = FIXTURE_ROOT / "z6iii-2500k-raw.xmp"
    before = fixture.read_bytes()
    text = before.decode().replace(
        "/></rdf:RDF>",
        ' nt:Future="keep-nt" crs:FutureOpaque="keep-crs"/></rdf:RDF>',
    )

    result = interop_export(source_type="raw", xmp_text=text)
    passthrough = result["recipe_ir"]["passthrough"]["xmp_unknown_crs_tags"]

    assert passthrough["nt:Future"] == "keep-nt"
    assert passthrough["FutureOpaque"] == "keep-crs"
    assert result["preserved_nt_metadata"]["nt:Future"] == "keep-nt"
    assert fixture.read_bytes() == before


@pytest.mark.skipif(
    not NT_INTEROP_CLI.is_file() or not NKSC_FIXTURE_ROOT.is_dir(),
    reason="NT-studio NKSC CLI or Track 3-C golden fixtures are unavailable",
)
@pytest.mark.parametrize(
    "fixture_name", ["nx-z6iii-wb-v9-adl.nksc", "nx-curve-srgb-tone.nksc"]
)
def test_real_nksc_ir_compile_export_triangle_is_read_only_and_schema_valid(fixture_name):
    fixture = NKSC_FIXTURE_ROOT / fixture_name
    if not fixture.is_file():
        pytest.skip(f"optional NKSC golden fixture is unavailable: {fixture_name}")
    original_bytes = fixture.read_bytes()
    completed = subprocess.run(
        [str(NT_INTEROP_CLI), "inspect-nksc", str(fixture)],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    source, _ = json.JSONDecoder().raw_decode(completed.stdout.lstrip())
    assert validate_ir(source) == source
    original_source = copy.deepcopy(source)

    strict_plan = compile_ir(source)
    strict_export = interop_export(strict_plan["edits"], "raw")
    preview_plan = compile_ir(source, allow_approximate_curve_domain=True)
    preview_export = interop_export(preview_plan["edits"], "raw")

    assert source == original_source
    assert strict_plan["passthrough"] == source["passthrough"]
    assert preview_plan["passthrough"] == source["passthrough"]
    assert validate_ir(strict_export["recipe_ir"]) == strict_export["recipe_ir"]
    assert validate_ir(preview_export["recipe_ir"]) == preview_export["recipe_ir"]
    assert strict_export["writes_performed"] is False
    assert preview_export["writes_performed"] is False
    assert fixture.read_bytes() == original_bytes

    if fixture_name != "nx-curve-srgb-tone.nksc":
        return
    assert "ToneCurvePV2012" not in strict_plan["edits"]
    assert any(
        row["code"] == "CURVE_DOMAIN_NOT_ACR_PV2012"
        for row in strict_plan["degradations"]
    )
    generated = next(
        row
        for row in preview_plan["fidelity_ledger"]
        if row.get("surrogate") == "ToneCurvePV2012"
    )
    assert generated["tier"] == "parametric_approx"
    assert preview_plan["requires_human_confirmation"] is True
    exported_curve = next(
        row
        for row in preview_export["fidelity_ledger"]
        if row["op"] == "lightroom.ToneCurvePV2012"
    )
    assert "no pixel-equivalence claim" in exported_curve["note"]
