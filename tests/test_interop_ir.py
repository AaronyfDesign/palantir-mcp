import copy
import json
import math

import pytest

from palantir_mcp import interop_ir
from palantir_mcp.interop_ir import (
    FIDELITY_TIERS,
    InteropError,
    WBCalibration,
    compile_ir,
    export_ir,
    parse_ir,
    validate_ir,
)
from palantir_mcp.params import plan_check, validate_wb_request

IDENTITY = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0)
D65_NEUTRAL = (0.9504559270516716, 1.0, 1.0890577507598784)


def recipe(source_format="raw", white_balance=None, tone=None):
    return {
        "schema_version": "nt-recipe-ir-v1",
        "pipeline_mode": "acr_compat",
        "source_context": {"source_format": source_format, "origin_engine": "nt_studio"},
        "semantic": {
            "white_balance": white_balance or {"mode": "as_shot"},
            "tone_linear": tone or {},
        },
        "fidelity_ledger": [],
    }


def failure(excinfo, code):
    assert excinfo.value.code == code
    payload = excinfo.value.as_dict()
    assert payload["code"] == code and payload["path"]
    json.dumps(payload, allow_nan=False)


def test_tone_and_free_endpoint_curves_compile_without_write_authorization():
    source = recipe(
        tone={
            "exposure_ev": 0.25,
            "contrast": 20,
            "whites": -10,
            "blacks": 5,
            "curves": {
                "rgb": [[0, 20], [128, 130], [255, 230]],
                "blue": [[0, 0], [255, 255]],
            },
        },
    )
    original = copy.deepcopy(source)
    plan = compile_ir(source)
    assert source == original
    assert plan["edits"] == {
        "Exposure2012": 0.25,
        "Contrast2012": 20,
        "Whites2012": -10,
        "Blacks2012": 5,
        "ToneCurvePV2012": [0, 20, 128, 130, 255, 230],
        "ToneCurvePV2012Blue": [0, 0, 255, 255],
    }
    assert plan["requires_human_confirmation"] is True
    assert len(plan["confirmation_reasons"]) == 2
    assert "confirmed" not in plan
    assert plan["read_only"] is True and plan["writes_performed"] is False
    assert plan_check(plan["edits"])["ok"]


def test_non_acr_curve_domain_is_passthrough_not_relabelled():
    source = recipe(tone={"contrast": 10, "tone_curve_domain": "display_srgb_gamma"})
    source["semantic"]["tone_linear"]["curves"] = {"rgb": [[0, 0], [255, 255]]}
    plan = compile_ir(source)
    assert plan["edits"] == {"Contrast2012": 10}
    assert plan["requires_human_confirmation"] is False
    (degradation,) = plan["degradations"]
    assert degradation["code"] == "CURVE_DOMAIN_NOT_ACR_PV2012"
    assert degradation["tier"] == "unsupported_passthrough"


@pytest.mark.parametrize(
    "mutate,code",
    [
        (lambda value: value.update(schema_version="v2"), "IR_SCHEMA_VALIDATION_FAILED"),
        (lambda value: value.update(unknown=True), "IR_SCHEMA_VALIDATION_FAILED"),
        (lambda value: value["semantic"].pop("tone_linear"), "IR_SCHEMA_VALIDATION_FAILED"),
        (lambda value: value.pop("source_context"), "SOURCE_FORMAT_REQUIRED"),
    ],
)
def test_schema_and_source_context_fail_closed(mutate, code):
    source = recipe(tone={"contrast": 1})
    mutate(source)
    with pytest.raises(InteropError) as excinfo:
        compile_ir(source)
    failure(excinfo, code)


def test_json_duplicate_keys_and_nonfinite_numbers_are_rejected():
    payload = b'{"schema_version":"nt-recipe-ir-v1","schema_version":"duplicate"}'
    with pytest.raises(InteropError) as excinfo:
        parse_ir(payload)
    failure(excinfo, "DUPLICATE_JSON_KEY")
    source = recipe(tone={"exposure_ev": float("nan")})
    with pytest.raises(InteropError) as excinfo:
        compile_ir(source)
    failure(excinfo, "NON_FINITE_NUMBER")


def test_packaged_schema_is_the_v1_draft_and_validation_returns_detached_input():
    schema = json.loads(interop_ir.SCHEMA_PATH.read_text(encoding="utf-8"))
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert schema["properties"]["schema_version"]["const"] == "nt-recipe-ir-v1"
    source = recipe()
    validated = validate_ir(json.dumps(source))
    assert validated == source and validated is not source


def test_raw_cct_duv_maps_to_absolute_pair_and_explicit_exposure_sum():
    source = recipe(
        white_balance={
            "mode": "cie_xy",
            "cct_k": 5500,
            "duv": 0.01,
            "exposure_compensation_from_wb_ev": 0.12,
        },
        tone={"exposure_ev": 0.2},
    )
    calibration = WBCalibration(IDENTITY, tint_per_duv=3000)
    plan = compile_ir(source, calibration=calibration)
    assert plan["edits"]["Temp"] == 5500
    assert plan["edits"]["Tint"] == -30
    assert plan["edits"]["Exposure2012"] == pytest.approx(0.32)
    assert not {"IncrementalTemperature", "IncrementalTint"} & plan["edits"].keys()
    validate_wb_request(plan["edits"])
    wb = plan["white_balance"]
    assert wb["physical_green_gain"] == pytest.approx(2**0.12)
    assert wb["exposure_compensation_applied_ev"] == 0.12
    assert wb["exposure_ev_after_wb"] == pytest.approx(0.32)
    assert any(row["tier"] == "parametric_approx" for row in plan["fidelity_ledger"])


def test_raw_planckian_cct_needs_no_tint_scale_and_both_temp_boundaries_pass():
    for cct in (2000, 5500, 50000):
        source = recipe(white_balance={"mode": "cie_xy", "cct_k": cct, "duv": 0})
        plan = compile_ir(source)
        assert plan["edits"]["Temp"] == cct and plan["edits"]["Tint"] == 0


def test_raw_low_temperature_and_tint_overflow_are_never_clipped():
    source = recipe(white_balance={"mode": "cie_xy", "cct_k": 1500, "duv": 0})
    with pytest.raises(InteropError) as excinfo:
        compile_ir(source)
    failure(excinfo, "LR_TEMP_OUT_OF_RANGE")

    source = recipe(white_balance={"mode": "cie_xy", "cct_k": 4000, "duv": 0.05})
    with pytest.raises(InteropError) as excinfo:
        compile_ir(source, calibration=WBCalibration(IDENTITY, tint_per_duv=4000))
    failure(excinfo, "LR_TINT_OUT_OF_RANGE")


def test_nonzero_duv_without_declared_tint_calibration_is_not_faked():
    source = recipe(
        white_balance={
            "mode": "cie_xy",
            "cct_k": 4000,
            "duv": 0.01,
            "exposure_compensation_from_wb_ev": 0.2,
        }
    )
    plan = compile_ir(source)
    assert "Temp" not in plan["edits"] and "Tint" not in plan["edits"]
    assert "Exposure2012" not in plan["edits"]
    assert plan["white_balance"]["status"] == "unsupported_passthrough"
    assert plan["degradations"][0]["code"] == "WB_TINT_CALIBRATION_REQUIRED"


def test_cie_xy_chromaticity_is_explicit_parametric_approximation():
    source = recipe(white_balance={"mode": "cie_xy", "cie_xy_dng": [0.3457, 0.3585]})
    plan = compile_ir(source, calibration=WBCalibration(IDENTITY, tint_per_duv=3000))
    assert 4500 <= plan["edits"]["Temp"] <= 5500
    assert plan["white_balance"]["computed_duv"] != 0
    assert any(row["tier"] == "parametric_approx" for row in plan["fidelity_ledger"])


def test_jpg_relative_deltas_require_current_pair_and_emit_absolute_slider_targets():
    source = recipe(
        "jpg",
        {"mode": "relative_rgb", "relative_temp_delta": -20, "relative_tint_delta": 10},
        {"contrast": 5},
    )
    current = {"IncrementalTemperature": 10, "IncrementalTint": -5}
    plan = compile_ir(source, current_relative_wb=current)
    assert current == {"IncrementalTemperature": 10, "IncrementalTint": -5}
    assert plan["edits"]["IncrementalTemperature"] == -10
    assert plan["edits"]["IncrementalTint"] == 5
    assert not {"Temp", "Tint"} & plan["edits"].keys()
    assert plan["white_balance"]["path"] == "relative_rgb"
    validate_wb_request(plan["edits"])
    assert plan_check(plan["edits"])["ok"]


@pytest.mark.parametrize("source_format", ["jpg", "tiff"])
@pytest.mark.parametrize("mode", ["camera_neutral", "cie_xy"])
def test_rgb_absolute_wb_is_rejected_before_any_cross_type_disguise(source_format, mode):
    wb = {"mode": mode}
    if mode == "camera_neutral":
        wb["camera_neutral"] = [0.5, 1.0, 0.6]
    else:
        wb["cct_k"] = 5500
    with pytest.raises(InteropError) as excinfo:
        compile_ir(recipe(source_format, wb))
    failure(excinfo, "ABSOLUTE_WB_ON_RGB")


def test_raw_relative_wb_and_physical_compensation_on_rgb_are_rejected():
    with pytest.raises(InteropError) as excinfo:
        compile_ir(recipe("raw", {"mode": "relative_rgb"}), current_relative_wb={})
    failure(excinfo, "RELATIVE_WB_ON_RAW")

    source = recipe("jpg", {"mode": "relative_rgb", "exposure_compensation_from_wb_ev": 0.1})
    with pytest.raises(InteropError) as excinfo:
        compile_ir(source, current_relative_wb={"IncrementalTemperature": 0, "IncrementalTint": 0})
    failure(excinfo, "WB_COMPENSATION_REQUIRES_PHYSICAL_RAW")


def test_relative_wb_missing_current_fractional_target_and_range_fail_closed():
    source = recipe("jpg", {"mode": "relative_rgb", "relative_temp_delta": 1})
    with pytest.raises(InteropError) as excinfo:
        compile_ir(source)
    failure(excinfo, "RELATIVE_WB_CURRENT_REQUIRED")

    current = {"IncrementalTemperature": 0.5, "IncrementalTint": 0}
    with pytest.raises(InteropError) as excinfo:
        compile_ir(source, current_relative_wb=current)
    failure(excinfo, "RELATIVE_WB_TARGET_NOT_INTEGER")

    current = {"IncrementalTemperature": 100, "IncrementalTint": 0}
    with pytest.raises(InteropError) as excinfo:
        compile_ir(source, current_relative_wb=current)
    failure(excinfo, "PALANTIR_TARGET_REJECTED")


def test_camera_neutral_without_matrices_is_preserved_and_compensation_not_applied():
    source = recipe(
        white_balance={
            "mode": "camera_neutral",
            "camera_neutral": list(D65_NEUTRAL),
            "exposure_compensation_from_wb_ev": 0.2,
        },
        tone={"exposure_ev": 0.3},
    )
    plan = compile_ir(source)
    assert plan["white_balance"]["camera_neutral"] == list(D65_NEUTRAL)
    assert plan["white_balance"]["status"] == "unsupported_passthrough"
    assert not {"Temp", "Tint"} & plan["edits"].keys()
    assert plan["edits"]["Exposure2012"] == 0.3
    assert plan["degradations"][0]["code"] == "WB_CALIBRATION_REQUIRED"


@pytest.mark.parametrize("dual", [False, True], ids=["single-matrix", "dual-illuminant"])
def test_camera_neutral_with_dng_matrices_maps_to_absolute_raw_pair(dual):
    source = recipe(
        white_balance={"mode": "camera_neutral", "camera_neutral": list(D65_NEUTRAL)},
        tone={"exposure_ev": 0.1},
    )
    calibration = WBCalibration(
        IDENTITY,
        color_matrix_2=IDENTITY if dual else None,
        tint_per_duv=3000,
    )
    plan = compile_ir(source, calibration=calibration)
    assert 6000 <= plan["edits"]["Temp"] <= 7000
    assert isinstance(plan["edits"]["Tint"], int)
    assert plan["white_balance"]["normalized_camera_neutral"] == pytest.approx(D65_NEUTRAL)
    assert plan["edits"]["Exposure2012"] == 0.1


def test_unnormalized_neutral_recovers_green_gain_and_quantizes_explicitly():
    green_gain = 0.868
    source = recipe(
        white_balance={
            "mode": "camera_neutral",
            "camera_neutral": [value * green_gain for value in D65_NEUTRAL],
        },
        tone={"exposure_ev": 0.1},
    )
    plan = compile_ir(source, calibration=WBCalibration(IDENTITY, tint_per_duv=3000))
    wb = plan["white_balance"]
    assert wb["physical_green_gain"] == pytest.approx(green_gain)
    assert wb["exposure_compensation_requested_ev"] == pytest.approx(math.log2(green_gain))
    assert wb["exposure_compensation_applied_ev"] == -0.2
    assert plan["edits"]["Exposure2012"] == pytest.approx(-0.1)
    assert any(row["code"] == "WB_EXPOSURE_COMPENSATION_QUANTIZED" for row in plan["degradations"])


def test_conflicting_green_gain_compensation_and_combined_exposure_overflow_fail():
    source = recipe(
        white_balance={
            "mode": "camera_neutral",
            "camera_neutral": [0.4, 0.868, 0.5],
            "exposure_compensation_from_wb_ev": 0.1,
        }
    )
    with pytest.raises(InteropError) as excinfo:
        compile_ir(source, calibration=WBCalibration(IDENTITY, tint_per_duv=3000))
    failure(excinfo, "WB_GREEN_GAIN_CONFLICT")

    source = recipe(
        white_balance={"mode": "as_shot", "exposure_compensation_from_wb_ev": 0.2},
        tone={"exposure_ev": 4.9},
    )
    with pytest.raises(InteropError) as excinfo:
        compile_ir(source)
    failure(excinfo, "COMBINED_EXPOSURE_OUT_OF_RANGE")


def test_all_five_fidelity_tiers_survive_one_compilation():
    source = recipe(tone={"contrast": 5})
    source["fidelity_ledger"] = [{"op": "upstream.linear_dng", "tier": "baked_linear_dng"}]
    source["semantic"]["color_base"] = {
        "kind": "dcp_dual_illuminant",
        "profile_id": "Nikon Z6 III compiled",
        "dcp_sha256": "a" * 64,
    }
    source["semantic"]["spatial_tone"] = {
        "local_laplacian": {"shadows": 20},
        "active_d_lighting": {"mode": "high", "strength": 70, "export_policy": "parametric_approx"},
    }
    source["passthrough"] = {"xmp_unknown_crs_tags": {"nt:Future": {"keep": [1, 2]}}}
    plan = compile_ir(source)
    assert {row["tier"] for row in plan["fidelity_ledger"]} == FIDELITY_TIERS
    assert plan["edits"]["CameraProfile"] == "Nikon Z6 III compiled"
    assert plan["edits"]["Shadows2012"] == 20
    assert "Highlights2012" not in plan["edits"]
    assert plan["passthrough"] == source["passthrough"]
    assert plan["passthrough"] is not source["passthrough"]


def test_adl_off_is_noop_but_active_adl_is_never_fake_global_shadows():
    off = recipe()
    off["semantic"]["spatial_tone"] = {"active_d_lighting": {"mode": "off", "strength": 0}}
    assert compile_ir(off)["degradations"] == []

    active = recipe()
    active["semantic"]["spatial_tone"] = {
        "active_d_lighting": {"mode": "auto", "strength": 80, "export_policy": "bake_linear_dng"}
    }
    plan = compile_ir(active)
    assert plan["edits"] == {}
    assert plan["degradations"][0]["code"] == "ACTIVE_D_LIGHTING_SPATIAL"
    assert not any(row["tier"] == "baked_linear_dng" for row in plan["fidelity_ledger"])


def test_nx_display_geometry_and_vcrt_are_opaque_not_substituted():
    source = recipe()
    source["semantic"]["spatial_tone"] = {"nx_display_adjust": {"brightness": 20, "saturation": 10}}
    source["semantic"]["geometry"] = {"angle_deg": 5, "orientation": 1}
    source["semantic"]["vcrt_output"] = {"target_gamut": "DisplayP3"}
    plan = compile_ir(source)
    assert plan["edits"] == {}
    assert {row["code"] for row in plan["degradations"]} == {
        "NX_DISPLAY_REFERRED_OPERATORS",
        "GEOMETRY_NOT_WRITABLE",
        "VCRT_OUTPUT_NOT_WRITABLE",
    }


def test_hsl_calibration_and_grading_mapping_including_explicit_surrogates():
    source = recipe()
    source["semantic"]["color_manifold"] = {
        "vibrance": 10,
        "saturation": -5,
        "calibration_primaries": {"red_hue": 2, "BlueSaturation": 3},
        "hsl_8band": {"red_hue": 4, "LuminanceAdjustmentBlue": -6},
        "color_grading_3way": {
            "midtone_hue": 120,
            "shadow_hue": 220,
            "shadow_saturation": 8,
            "highlight_luminance": -3,
        },
    }
    plan = compile_ir(source)
    assert plan["edits"] == {
        "Vibrance": 10,
        "Saturation": -5,
        "RedHue": 2,
        "BlueSaturation": 3,
        "HueAdjustmentRed": 4,
        "LuminanceAdjustmentBlue": -6,
        "ColorGradeMidtoneHue": 120,
        "SplitToningShadowHue": 220,
        "SplitToningShadowSaturation": 8,
        "ColorGradeHighlightLum": -3,
    }
    surrogates = [
        row for row in plan["fidelity_ledger"] if row.get("surrogate", "").startswith("SplitToning")
    ]
    assert len(surrogates) == 2
    assert all(row["tier"] == "parametric_approx" for row in surrogates)


@pytest.mark.parametrize(
    "key",
    [
        "ColorGradeShadowHue",
        "ColorGradeShadowSat",
        "ColorGradeHighlightHue",
        "ColorGradeHighlightSat",
    ],
)
def test_forbidden_color_grade_keys_remain_hard_blocked(key):
    source = recipe()
    source["semantic"]["color_manifold"] = {"color_grading_3way": {key: 10}}
    with pytest.raises(InteropError) as excinfo:
        compile_ir(source)
    failure(excinfo, "FORBIDDEN_COLOR_GRADE_KEY")


def test_unknown_open_vocabularies_and_rgb_shadow_tint_are_explicit_passthrough():
    source = recipe("jpg")
    source["semantic"]["color_manifold"] = {
        "calibration_primaries": {"shadow_tint": 5, "future": 9},
        "hsl_8band": {"future_band": 4},
        "point_colors": [],
    }
    plan = compile_ir(source)
    assert plan["edits"] == {}
    assert {row["code"] for row in plan["degradations"]} == {
        "SHADOW_TINT_RAW_ONLY",
        "UNKNOWN_CALIBRATION_KEY",
        "UNKNOWN_HSL_KEY",
        "POINT_COLORS_NOT_WRITABLE",
    }


def test_conflicting_targets_fail_and_identical_targets_are_reported_not_duplicated():
    source = recipe()
    source["semantic"]["color_manifold"] = {"hsl_8band": {"red_hue": 5, "HueAdjustmentRed": 6}}
    with pytest.raises(InteropError) as excinfo:
        compile_ir(source)
    failure(excinfo, "TARGET_CONFLICT")

    source["semantic"]["color_manifold"]["hsl_8band"]["HueAdjustmentRed"] = 5
    plan = compile_ir(source)
    assert plan["edits"] == {"HueAdjustmentRed": 5}
    assert plan["conflicts"][0]["code"] == "IDENTICAL_TARGET_DEDUPLICATED"


def test_invalid_direct_steps_and_out_of_range_grading_are_not_auto_corrected():
    source = recipe(tone={"exposure_ev": 0.001})
    with pytest.raises(InteropError) as excinfo:
        compile_ir(source)
    failure(excinfo, "PALANTIR_TARGET_REJECTED")

    source = recipe()
    source["semantic"]["color_manifold"] = {"color_grading_3way": {"midtone_hue": 1000}}
    with pytest.raises(InteropError) as excinfo:
        compile_ir(source)
    failure(excinfo, "PALANTIR_TARGET_REJECTED")


def test_batch_limit_is_fail_closed_not_silent_truncation(monkeypatch):
    monkeypatch.setattr(interop_ir, "MAX_PLAN_ITEMS", 2)
    source = recipe(tone={"contrast": 1, "whites": 2, "blacks": 3})
    with pytest.raises(InteropError) as excinfo:
        compile_ir(source)
    failure(excinfo, "MAX_PLAN_ITEMS_EXCEEDED")
    assert excinfo.value.detail == {"count": 3, "limit": 2}


def test_export_ir_full_mapping_is_deterministic_schema_valid_and_honest():
    settings = {
        "Temperature": 4000,
        "Tint": 0,
        "Exposure2012": 0.25,
        "Contrast2012": 10,
        "Highlights2012": -5,
        "Shadows2012": 7,
        "Whites2012": 2,
        "Blacks2012": -3,
        "Clarity2012": 8,
        "Texture": 4,
        "Dehaze": 6,
        "Vibrance": 10,
        "Saturation": -2,
        "ToneCurvePV2012": [0, 20, 128, 130, 255, 230],
        "ToneCurvePV2012Red": [[0, 0], [80, 90], [255, 255]],
        "HueAdjustmentRed": 5,
        "RedHue": 2,
        "ColorGradeMidtoneHue": 120,
        "SplitToningShadowHue": 220,
        "GrainAmount": 20,
        "Look": {"Amount": 40},
        "MaskGroupBasedCorrections": [{"What": "Mask/CircularGradient"}],
        "FutureCRS": {"opaque": [1, 2]},
    }
    original = copy.deepcopy(settings)

    result = export_ir(settings, "raw")
    recipe = result["recipe_ir"]

    assert settings == original
    assert result == export_ir(dict(reversed(list(settings.items()))), "raw")
    assert validate_ir(recipe) == recipe
    assert result["fidelity_ledger"] == recipe["fidelity_ledger"]
    assert result["read_only"] is True and result["writes_performed"] is False
    assert recipe["semantic"]["tone_linear"]["curves"] == {
        "rgb": [[0, 20], [128, 130], [255, 230]],
        "red": [[0, 0], [80, 90], [255, 255]],
    }
    assert recipe["semantic"]["tone_linear"]["tone_curve_domain"] == "acr_pv2012_rgb_tone"
    assert recipe["semantic"]["color_manifold"]["hsl_8band"] == {"HueAdjustmentRed": 5}
    assert recipe["semantic"]["color_manifold"]["calibration_primaries"] == {"RedHue": 2}
    assert recipe["semantic"]["color_manifold"]["color_grading_3way"] == {
        "midtone_hue": 120,
        "shadow_hue": 220,
    }
    passthrough = recipe["passthrough"]["xmp_unknown_crs_tags"]
    for name in (
        "Temperature",
        "Tint",
        "Highlights2012",
        "Shadows2012",
        "Clarity2012",
        "Texture",
        "Dehaze",
        "SplitToningShadowHue",
        "GrainAmount",
        "Look",
        "MaskGroupBasedCorrections",
        "FutureCRS",
    ):
        assert passthrough[name] == settings[name]
    for name in ("Clarity2012", "Texture", "Dehaze", "MaskGroupBasedCorrections", "GrainAmount"):
        rows = [row for row in recipe["fidelity_ledger"] if row["op"] == f"lightroom.{name}"]
        assert rows and all(row["tier"] != "exact" for row in rows)
    assert all("reason" in row for row in result["diagnostics"])


@pytest.mark.parametrize(
    "source_type,settings,code",
    [
        ("jpg", {"Temperature": 5000, "Tint": 0}, "ABSOLUTE_WB_ON_RGB"),
        ("tiff", {"Temp": 5000, "Tint": 0}, "ABSOLUTE_WB_ON_RGB"),
        ("raw", {"IncrementalTemperature": 1}, "RELATIVE_WB_ON_RAW"),
        (
            "raw",
            {"Temperature": 5000, "Tint": 0, "IncrementalTint": 1},
            "WB_FAMILY_CONFLICT",
        ),
    ],
)
def test_export_ir_white_balance_families_fail_closed(source_type, settings, code):
    with pytest.raises(InteropError) as excinfo:
        export_ir(settings, source_type)
    failure(excinfo, code)


def test_export_ir_raw_wb_is_approximate_and_rgb_never_invents_absolute_kelvin():
    raw = export_ir({"Temperature": 2800, "Tint": 0}, "raw")["recipe_ir"]
    wb = raw["semantic"]["white_balance"]
    assert wb == {"mode": "cie_xy", "cct_k": 2800, "duv": 0.0}
    assert (
        next(row for row in raw["fidelity_ledger"] if row["op"] == "$.semantic.white_balance")[
            "tier"
        ]
        == "parametric_approx"
    )

    rgb = export_ir({"IncrementalTemperature": 12, "IncrementalTint": -7}, "jpeg")
    wb = rgb["recipe_ir"]["semantic"]["white_balance"]
    assert wb == {"mode": "relative_rgb", "relative_temp_delta": 12, "relative_tint_delta": -7}
    assert not {"cct_k", "duv", "camera_neutral", "cie_xy_dng"} & wb.keys()
    assert rgb["recipe_ir"]["source_context"]["source_format"] == "jpg"


def test_export_ir_matrix_verification_remains_parametric_not_fake_exact():
    result = export_ir(
        {"Temperature": 6505, "Tint": -10},
        "raw",
        source_context={
            "as_shot_neutral": list(D65_NEUTRAL),
            "dng_matrices": {"color_matrix_1": IDENTITY, "tint_per_duv": 3000},
        },
    )
    wb = result["recipe_ir"]["semantic"]["white_balance"]
    assert wb["mode"] == "camera_neutral"
    assert wb["camera_neutral"] == pytest.approx(D65_NEUTRAL)
    assert wb["cct_k"] == 6505
    assert (
        next(row for row in result["fidelity_ledger"] if row["op"] == "$.semantic.white_balance")[
            "tier"
        ]
        == "parametric_approx"
    )


def test_export_ir_compile_roundtrip_recovers_raw_exposure_and_rgb_baseline():
    raw = recipe(
        white_balance={
            "mode": "camera_neutral",
            "camera_neutral": [1.0341278260078697, 1.0, 0.5296458791063388],
            "cct_k": 2500,
            "duv": 0,
            "exposure_compensation_from_wb_ev": -0.20423305221760774,
        },
        tone={"exposure_ev": 0.25},
    )
    plan = compile_ir(raw)
    exported = export_ir(
        plan["edits"],
        "raw",
        source_context={
            "as_shot_neutral": raw["semantic"]["white_balance"]["camera_neutral"],
            "exposure_compensation_from_wb_ev": -0.20423305221760774,
        },
    )["recipe_ir"]
    assert exported["semantic"]["tone_linear"]["exposure_ev"] == pytest.approx(0.25)
    assert exported["semantic"]["white_balance"] == raw["semantic"]["white_balance"]

    rgb = recipe(
        "jpg",
        {"mode": "relative_rgb", "relative_temp_delta": 12, "relative_tint_delta": -7},
    )
    current = {"IncrementalTemperature": 3, "IncrementalTint": -2}
    plan = compile_ir(rgb, current_relative_wb=current)
    exported = export_ir(plan["edits"], "jpg", source_context={"current_relative_wb": current})
    assert exported["recipe_ir"]["semantic"]["white_balance"] == rgb["semantic"]["white_balance"]


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), "0.1", True])
def test_export_ir_rejects_nonfinite_and_wrongly_typed_recognized_values(bad):
    with pytest.raises(InteropError) as excinfo:
        export_ir({"Exposure2012": bad}, "raw")
    assert excinfo.value.code in {"NON_FINITE_NUMBER", "EXPORT_NUMBER_INVALID"}
    json.dumps(excinfo.value.as_dict(), allow_nan=False)


def test_export_ir_forbidden_grading_is_passthrough_not_a_write_semantic():
    result = export_ir({"ColorGradeShadowHue": 10}, "raw")["recipe_ir"]
    assert "color_manifold" not in result["semantic"]
    assert result["passthrough"]["xmp_unknown_crs_tags"]["ColorGradeShadowHue"] == 10
    row = next(
        row for row in result["fidelity_ledger"] if row["op"].endswith("ColorGradeShadowHue")
    )
    assert row["tier"] == "unsupported_passthrough"


def test_export_ir_rejects_unknown_context_and_empty_input():
    with pytest.raises(InteropError) as excinfo:
        export_ir({}, "raw", source_context={"unknown": 1})
    failure(excinfo, "SOURCE_CONTEXT_INVALID")
    with pytest.raises(InteropError) as excinfo:
        export_ir(source_type="raw")
    failure(excinfo, "EXPORT_INPUT_REQUIRED")


def test_export_ir_nonzero_tint_without_duv_fails_closed_before_zero_tint_roundtrip():
    with pytest.raises(InteropError) as excinfo:
        export_ir({"Temperature": 5000, "Tint": 20}, "raw")
    failure(excinfo, "WB_TINT_CALIBRATION_REQUIRED")


def test_export_ir_standard_rdf_curve_and_equivalent_dual_input_are_normalized():
    xmp_text = (
        '<x:xmpmeta xmlns:x="adobe:ns:meta/" '
        'xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" '
        'xmlns:crs="http://ns.adobe.com/camera-raw-settings/1.0/"><rdf:RDF>'
        "<rdf:Description><crs:ToneCurvePV2012><rdf:Seq>"
        "<rdf:li>0, 0</rdf:li><rdf:li>128, 140</rdf:li><rdf:li>255, 255</rdf:li>"
        "</rdf:Seq></crs:ToneCurvePV2012></rdf:Description></rdf:RDF></x:xmpmeta>"
    )
    expected = [[0, 0], [128, 140], [255, 255]]
    from_xmp = export_ir(source_type="raw", xmp_text=xmp_text)
    merged = export_ir(
        {"ToneCurvePV2012": [0, 0, 128, 140, 255, 255]},
        "raw",
        xmp_text=xmp_text,
    )
    assert from_xmp["recipe_ir"]["semantic"]["tone_linear"]["curves"]["rgb"] == expected
    assert merged["recipe_ir"]["semantic"]["tone_linear"]["curves"]["rgb"] == expected


def test_export_ir_compiled_xmp_uses_explicit_exposure_compensation_convention():
    xmp_text = (
        '<x:xmpmeta xmlns:x="adobe:ns:meta/" '
        'xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" '
        'xmlns:crs="http://ns.adobe.com/camera-raw-settings/1.0/" '
        'xmlns:nt="https://miril.local/ns/nt/1.0/"><rdf:RDF><rdf:Description '
        'nt:AsShotNeutral="1.0341278260078697,1.0,0.5296458791063388" '
        'nt:CCT="2500" nt:Duv="0" nt:ExposureCompensationFromWbEv="-0.20423305221760774" '
        'crs:Temperature="2500" crs:Exposure2012="0.05"/></rdf:RDF></x:xmpmeta>'
    )
    native = export_ir(source_type="raw", xmp_text=xmp_text)
    compiled = export_ir(
        source_type="raw",
        xmp_text=xmp_text,
        source_context={"exposure_includes_wb_compensation": True},
    )
    assert native["recipe_ir"]["semantic"]["tone_linear"]["exposure_ev"] == 0.05
    assert compiled["recipe_ir"]["semantic"]["tone_linear"]["exposure_ev"] == pytest.approx(0.25)


@pytest.mark.parametrize("field,value", [("CCT", "5000"), ("Duv", "0.01")])
def test_export_ir_rgb_rejects_nt_absolute_physical_wb(field, value):
    xmp_text = (
        '<x:xmpmeta xmlns:x="adobe:ns:meta/" '
        'xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" '
        'xmlns:nt="https://miril.local/ns/nt/1.0/"><rdf:RDF>'
        f'<rdf:Description nt:{field}="{value}" nt:WhiteBalanceMode="relative_rgb"/>'
        "</rdf:RDF></x:xmpmeta>"
    )
    with pytest.raises(InteropError) as excinfo:
        export_ir(source_type="jpg", xmp_text=xmp_text)
    failure(excinfo, "ABSOLUTE_WB_ON_RGB")


def test_export_ir_direct_api_rejects_boolean_dng_calibration_numbers():
    with pytest.raises(InteropError) as excinfo:
        export_ir(
            {"Temperature": 6505, "Tint": -10},
            "raw",
            source_context={
                "as_shot_neutral": list(D65_NEUTRAL),
                "dng_matrices": {
                    "color_matrix_1": IDENTITY,
                    "illuminant_temp_1": True,
                    "tint_per_duv": 3000,
                },
            },
        )
    failure(excinfo, "WB_CALIBRATION_INVALID")


def test_export_ir_zero_duv_does_not_mask_nonzero_tint():
    xmp_text = (
        '<x:xmpmeta xmlns:x="adobe:ns:meta/" '
        'xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" '
        'xmlns:crs="http://ns.adobe.com/camera-raw-settings/1.0/" '
        'xmlns:nt="https://miril.local/ns/nt/1.0/"><rdf:RDF><rdf:Description '
        'nt:Duv="0" crs:Temperature="5000" crs:Tint="20"/></rdf:RDF></x:xmpmeta>'
    )
    with pytest.raises(InteropError) as excinfo:
        export_ir(source_type="raw", xmp_text=xmp_text)
    failure(excinfo, "WB_TINT_CALIBRATION_REQUIRED")


def test_export_ir_curve_unknown_xml_attributes_fail_closed_not_exact():
    xmp_text = (
        '<x:xmpmeta xmlns:x="adobe:ns:meta/" '
        'xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" '
        'xmlns:crs="http://ns.adobe.com/camera-raw-settings/1.0/"><rdf:RDF>'
        '<rdf:Description><crs:ToneCurvePV2012 crs:Future="keep"><rdf:Seq>'
        "<rdf:li>0, 0</rdf:li><rdf:li>255, 255</rdf:li>"
        "</rdf:Seq></crs:ToneCurvePV2012></rdf:Description></rdf:RDF></x:xmpmeta>"
    )
    with pytest.raises(InteropError) as excinfo:
        export_ir(source_type="raw", xmp_text=xmp_text)
    failure(excinfo, "EXPORT_CURVE_INVALID")


def test_export_ir_color_space_is_returned_in_diagnostics_without_vcrt_guessing():
    result = export_ir({}, "jpg", source_context={"color_space": "DisplayP3"})
    diagnostic = next(
        row for row in result["diagnostics"] if row["code"] == "SOURCE_COLOR_SPACE_PRESERVED"
    )
    assert diagnostic["value"] == "DisplayP3"
    assert "vcrt_output" not in result["recipe_ir"]["semantic"]


def test_display_srgb_curve_domain_requires_explicit_opt_in_and_is_never_exact():
    source = recipe(
        tone={
            "tone_curve_domain": "display_srgb_gamma",
            "curves": {
                "rgb": [[0.0, 0.0], [63.75, 51.0], [127.5, 153.0], [255.0, 255.0]],
                "red": [[0, 0], [128, 128], [255, 255]],
            },
        }
    )
    original = copy.deepcopy(source)

    baseline = compile_ir(source)
    explicit_false = compile_ir(source, allow_approximate_curve_domain=False)
    assert baseline == explicit_false
    assert not set(baseline["edits"]) & set(interop_ir.CURVE_TARGETS.values())
    curve_rows = [
        row for row in baseline["fidelity_ledger"] if ".curves." in row["op"]
    ]
    assert len(curve_rows) == 2
    assert {row["tier"] for row in curve_rows} == {"unsupported_passthrough"}

    plan = compile_ir(source, allow_approximate_curve_domain=True)
    assert source == original
    assert plan == compile_ir(source, allow_approximate_curve_domain=True)
    assert plan["edits"]["ToneCurvePV2012"] == [
        0.0, 0.0, 63.75, 8.441715, 127.5, 81.229428, 255.0, 255.0
    ]
    assert plan_check(plan["edits"])["ok"]
    for name in ("ToneCurvePV2012", "ToneCurvePV2012Red"):
        flat = plan["edits"][name]
        points = list(zip(flat[::2], flat[1::2], strict=True))
        assert points[0][0] == 0 and points[-1][0] == 255
        assert all(0 <= coordinate <= 255 for point in points for coordinate in point)
        assert all(left[0] < right[0] for left, right in zip(points, points[1:], strict=False))
        assert all(left[1] <= right[1] for left, right in zip(points, points[1:], strict=False))
        row = next(row for row in plan["fidelity_ledger"] if row.get("surrogate") == name)
        assert row["tier"] == "parametric_approx"
        assert row["tier"] != "exact"
    assert plan["requires_human_confirmation"] is True
    assert any(
        interop_ir.CURVE_DOMAIN_APPROXIMATION in reason
        for reason in plan["confirmation_reasons"]
    )
    assert any(
        "not a color-managed or pixel-equivalent" in item for item in plan["handoff_guide"]
    )
    assert {row["code"] for row in plan["degradations"]} == {
        interop_ir.CURVE_DOMAIN_APPROXIMATION
    }


@pytest.mark.parametrize("value", ["true", "false", 1, 0, None, [], {}])
def test_approximate_curve_domain_opt_in_rejects_every_non_boolean(value):
    with pytest.raises(InteropError) as excinfo:
        compile_ir(recipe(), allow_approximate_curve_domain=value)
    failure(excinfo, "CURVE_DOMAIN_OPT_IN_NOT_BOOLEAN")


def test_opt_in_does_not_widen_to_other_domains_or_repair_invalid_anchors():
    scene = recipe(
        tone={
            "tone_curve_domain": "scene_prophoto_linear",
            "curves": {"rgb": [[0, 0], [255, 255]]},
        }
    )
    plan = compile_ir(scene, allow_approximate_curve_domain=True)
    assert plan["edits"] == {}
    assert plan["degradations"][0]["code"] == "CURVE_DOMAIN_NOT_ACR_PV2012"

    scene["semantic"]["tone_linear"]["tone_curve_domain"] = "display_srgb_gamma"
    scene["semantic"]["tone_linear"]["curves"]["rgb"] = [[0, 0], [128, 200], [255, 100]]
    with pytest.raises(InteropError) as excinfo:
        compile_ir(scene, allow_approximate_curve_domain=True)
    failure(excinfo, "CURVE_APPROXIMATION_INVALID")


@pytest.mark.parametrize("opt_in", [False, True], ids=["strict", "explicit-preview"])
def test_self_contained_nksc_ir_compile_export_triangle_is_schema_valid(opt_in):
    source = recipe(
        tone={
            "tone_curve_domain": "display_srgb_gamma",
            "curves": {
                "rgb": [[0.0, 0.0], [63.75, 51.0], [127.5, 153.0], [255.0, 255.0]]
            },
        }
    )
    source["pipeline_mode"] = "nx_exact"
    source["source_context"]["origin_engine"] = "nx_studio"
    source["passthrough"] = {
        "nksc_raw_tlv_chunks": {
            "filter:nikon::QuickFixToneCurve": "<filter>opaque native bytes</filter>",
            "outer:245:vendor:CurveNote": "vendor:CurveNote=\"untouched\"",
        }
    }
    source["fidelity_ledger"] = [
        {"op": "semantic.tone_linear.curves.rgb", "tier": "exact"},
        {"op": "nksc.outer_metadata", "tier": "unsupported_passthrough"},
    ]
    original = copy.deepcopy(source)

    plan = compile_ir(source, allow_approximate_curve_domain=opt_in)
    exported = export_ir(plan["edits"], "raw")

    assert source == original
    assert validate_ir(exported["recipe_ir"]) == exported["recipe_ir"]
    assert plan["passthrough"] == source["passthrough"]
    assert exported["read_only"] is True and exported["writes_performed"] is False
    if not opt_in:
        assert "curves" not in exported["recipe_ir"]["semantic"]["tone_linear"]
        assert any(
            row["code"] == "CURVE_DOMAIN_NOT_ACR_PV2012" for row in plan["degradations"]
        )
        return
    generated = next(
        row for row in plan["fidelity_ledger"] if row.get("surrogate") == "ToneCurvePV2012"
    )
    assert generated["tier"] == "parametric_approx"
    tone = exported["recipe_ir"]["semantic"]["tone_linear"]
    assert tone["tone_curve_domain"] == "acr_pv2012_rgb_tone"
    assert tone["curves"]["rgb"] == [
        [0.0, 0.0], [63.75, 8.441715], [127.5, 81.229428], [255.0, 255.0]
    ]
    exported_curve = next(
        row
        for row in exported["fidelity_ledger"]
        if row["op"] == "lightroom.ToneCurvePV2012"
    )
    assert "no pixel-equivalence claim" in exported_curve["note"]
