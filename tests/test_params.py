import json
import os
import re
import subprocess
from copy import deepcopy
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest
from conftest import REPOSITORY

from palantir_mcp.params import (
    ALL_PARAMETERS,
    CURVE_PARAMETERS,
    DEVELOP_NUMBER,
    MODE_PARAMETERS,
    PARAMETERS,
    RELATIVE_WB_PARAMETERS,
    Curve,
    current_params,
    current_value_valid,
    list_params,
    plan_check,
    profile_observations,
    profile_observations_valid,
    validate_targets,
)
from palantir_mcp.xmp import CRS, RDF, develop_params, parse_xmp

PROFILE_CASES = [
    {}, {"CameraProfile": "Adobe Color", "Look": "Unknown vendor look"},
    {"CameraProfile": "相机 配置", "Look": {"Name": "Look", "Amount": 0.75, "Id": "id-1",
                                       "vendor": {"on": True, "extra": [None, False, 1]}}},
    *[{"Look": value} for value in [None, True, 1, "", "bad\ntext", "x" * 1024, "x" * 1025,
                                    "色" * 341, "色" * 342, {}, [], [False] * 255,
                                    [False] * 256, {"x": {"x": {"x": {"x": 0}}}},
                                    {"x": {"x": {"x": {"x": {"x": 0}}}}},
                                    {str(i): "x" * 1024 for i in range(9)},
                                    {"unknown_vendor_key": "not a capability"}]],
    *[{"CameraProfile": value} for value in [None, False, 1, {}, [], "", " padded", "Name\n",
                                             "色" * 200, "x" * 201, "unknown vendor"]],
]


@pytest.mark.parametrize("raw", PROFILE_CASES)
def test_profile_observations_json_contract(raw):
    before = deepcopy(raw)
    observed = profile_observations(raw)
    assert observed.keys() == {"read_only", "host_verified", "CameraProfile", "Look"}
    assert observed["read_only"] is True and observed["host_verified"] is False
    assert profile_observations_valid(observed, raw)
    assert raw == before
    for name in ("CameraProfile", "Look"):
        entry = observed[name]
        assert entry["status"] in {"available", "unavailable", "unknown"}
        assert (entry["status"] == "unavailable") is (name not in raw)
        assert ("value" in entry) is (entry["status"] == "available")
        if "value" in entry:
            assert entry["value"] == raw[name]
    assert "Look" not in current_params(raw)
    assert "Look" not in {p.name for p in ALL_PARAMETERS}
    assert not plan_check({"Look": raw.get("Look")}, raw)["ok"]


def test_profile_observations_lua_python_runtime_parity():
    lua = os.environ.get("PALANTIR_LUA", "/opt/homebrew/bin/luajit")
    script = ("package.path='plugins/LRDevelopAgent.lrplugin/?.lua;'..package.path; "
              "local J,P=require 'Json',require 'Params'; local out=J.array(); "
              "for i,v in ipairs(J.decode(io.read('*a'))) do out[i]=P.profileObservations(v) end; "
              "io.write(J.encode(out))")
    completed = subprocess.run([lua, "-e", script], input=json.dumps(PROFILE_CASES),
                               capture_output=True, text=True, cwd=REPOSITORY, check=True)
    assert json.loads(completed.stdout) == [profile_observations(raw) for raw in PROFILE_CASES]


def test_profile_observations_unsafe_values_and_detached_nested_data():
    cycle = {}
    cycle["self"] = cycle
    for value in (cycle, b"bytes", {"raw": b"bytes"}, {"n": float("nan")},
                  {"n": float("inf")}, {"n": 10 ** 1000}, {1: "number-key"}, ("tuple",),
                  "\ud800", {"\ud800": "bad-key"}, {"raw": object()}):
        assert profile_observations({"Look": value})["Look"] == {"status": "unknown"}
    assert profile_observations({"CameraProfile": "\ud800"})["CameraProfile"] == {
        "status": "unknown"}
    raw = {"CameraProfile": "Vendor", "Look": {"Name": "X", "Amount": 1, "extra": [False]}}
    observed = profile_observations(raw)
    assert observed["Look"]["status"] == "available"
    observed["Look"]["value"]["extra"][0] = True
    assert raw["Look"]["extra"] == [False]
    assert not profile_observations_valid(observed, raw)
    assert validate_targets({"CameraProfile": "Next"}, raw) == {"CameraProfile": "Next"}
    assert [len(x) for x in (PARAMETERS, RELATIVE_WB_PARAMETERS, MODE_PARAMETERS,
                             CURVE_PARAMETERS)] == [111, 2, 4, 4]


@pytest.mark.parametrize("case", ["amount-bool", "flag-number", "extra", "fake-name",
                                 "wrong-status", "missing", "bytes", "depth", "readonly"])
def test_profile_observations_reject_forged_receipts(case):
    raw = {"CameraProfile": "Vendor", "Look": {"Name": "X", "Amount": 1, "flag": False}}
    observed = profile_observations(raw)
    if case == "amount-bool":
        observed["Look"]["value"]["Amount"] = True
    elif case == "flag-number":
        observed["Look"]["value"]["flag"] = 0
    elif case == "extra":
        observed["write_allowed"] = True
    elif case == "fake-name":
        observed["CameraProfile"]["value"] = "Invented"
    elif case == "wrong-status":
        observed["Look"] = {"status": "unavailable"}
    elif case == "missing":
        del observed["Look"]
    elif case == "bytes":
        observed["Look"]["value"]["Name"] = b"X"
    elif case == "depth":
        observed["Look"]["value"] = observed
    else:
        observed["read_only"] = 1
    assert not profile_observations_valid(observed, raw)


@pytest.mark.parametrize("validator", ["workbench", "mask", "timing"])
@pytest.mark.parametrize("legacy", [False, True])
def test_profile_observations_shared_snapshot_validators(validator, legacy):
    from palantir_mcp import bridge, masks, snapshot_timing_probe, workbench

    snapshot = {"catalog_id": "/synthetic/test.lrcat", "photo_id": "copy-1",
                "path": "/synthetic/photo.jpg", "is_virtual_copy": True, "copy_name": "work",
                "expected_token": "token", "instance_id": "instance",
                "settings": {"Exposure2012": 0, "Look": {"Name": "Vendor", "Amount": 1}},
                "params": {"Exposure2012": 0}}
    target = {k: snapshot[k] for k in ("catalog_id", "photo_id", "path")}
    job = {"path": snapshot["path"], "instance_id": snapshot["instance_id"], "target": target}
    validate = {"workbench": workbench.checked_snapshot, "mask": masks._snapshot,
                "timing": snapshot_timing_probe._snapshot}[validator]
    if not legacy:
        snapshot["profile_observations"] = profile_observations(snapshot["settings"])
    original = deepcopy(snapshot)
    validate(snapshot, job)
    assert snapshot == original
    snapshot["profile_observations"] = profile_observations(snapshot["settings"])
    snapshot["profile_observations"]["Look"]["value"]["Amount"] = True
    with pytest.raises(bridge.Failure):
        validate(snapshot, job)


def test_exact_lua_whitelist_parity():
    source = (REPOSITORY / "plugins/LRDevelopAgent.lrplugin/Params.lua").read_text()
    scalar_source = re.search(r"M\.list = \{(.*?)\n\}", source, re.S).group(1)
    rows = re.findall(r"\{name='[^']+'.*?\}", scalar_source)
    expected = []
    for row in rows:
        fields = {}
        for key, value in re.findall(r"(\w+)=('[^']*'|[-\d.]+)", row):
            fields[key] = value[1:-1] if value.startswith("'") else float(value)
        fields.setdefault("sdk", fields["name"])
        fields.setdefault("xmp", fields["name"])
        fields.setdefault("step", 1)
        fields.setdefault("unit", "滑块单位（非百分比）")
        # Add only the new group fields; every pre-existing Lua field remains exact.
        group = next(g for g, (_, names) in P6_GROUPS.items() if fields["name"] in names)
        fields.update(group=group, group_label=P6_GROUPS[group][0])
        expected.append(fields)
    actual = list_params()
    assert len(expected) == 111
    assert actual["parameters"] == expected
    editor = (REPOSITORY / "plugins/LRDevelopAgent.lrplugin/XmpEdit.lua").read_text()
    assert "Params.definition(edit.param)" in editor
    assert "return M.byName[name]" in source
    assert "{'Temp', 'Tint'}" in editor
    assert "settings.WhiteBalance = 'Custom'" in editor
    assert actual["semantics"]["supporting_fields"] == ["WhiteBalance", "ToneCurveName2012"]
    assert not actual["writes_enabled"]


# Independent oracle from Params.lua:4-16, including the default step at line 21.
# Do not derive validation expectations from the Python implementation's catalog.
LUA_RANGES = [
    ("Exposure2012", -5, 5, 0.01),
    ("Contrast2012", -100, 100, 1),
    ("Highlights2012", -100, 100, 1),
    ("Shadows2012", -100, 100, 1),
    ("Whites2012", -100, 100, 1),
    ("Blacks2012", -100, 100, 1),
    ("Clarity2012", -100, 100, 1),
    ("Sharpness", 0, 150, 1),
    ("Temp", 2000, 50000, 1),
    ("Tint", -150, 150, 1),
    ("Vibrance", -100, 100, 1),
    ("Saturation", -100, 100, 1),
    ("Texture", -100, 100, 1),
]
# A-batch specification oracle: explicit names/ranges, independent of PARAMETERS,
# Lua source parsing, ExifTool and all production-derived schemas/tables.
A_RANGES = [
    ("Dehaze", -100, 100, 1),
    ("HueAdjustmentRed", -100, 100, 1),
    ("HueAdjustmentOrange", -100, 100, 1),
    ("HueAdjustmentYellow", -100, 100, 1),
    ("HueAdjustmentGreen", -100, 100, 1),
    ("HueAdjustmentAqua", -100, 100, 1),
    ("HueAdjustmentBlue", -100, 100, 1),
    ("HueAdjustmentPurple", -100, 100, 1),
    ("HueAdjustmentMagenta", -100, 100, 1),
    ("SaturationAdjustmentRed", -100, 100, 1),
    ("SaturationAdjustmentOrange", -100, 100, 1),
    ("SaturationAdjustmentYellow", -100, 100, 1),
    ("SaturationAdjustmentGreen", -100, 100, 1),
    ("SaturationAdjustmentAqua", -100, 100, 1),
    ("SaturationAdjustmentBlue", -100, 100, 1),
    ("SaturationAdjustmentPurple", -100, 100, 1),
    ("SaturationAdjustmentMagenta", -100, 100, 1),
    ("LuminanceAdjustmentRed", -100, 100, 1),
    ("LuminanceAdjustmentOrange", -100, 100, 1),
    ("LuminanceAdjustmentYellow", -100, 100, 1),
    ("LuminanceAdjustmentGreen", -100, 100, 1),
    ("LuminanceAdjustmentAqua", -100, 100, 1),
    ("LuminanceAdjustmentBlue", -100, 100, 1),
    ("LuminanceAdjustmentPurple", -100, 100, 1),
    ("LuminanceAdjustmentMagenta", -100, 100, 1),
    ("SplitToningShadowHue", 0, 360, 1),
    ("SplitToningShadowSaturation", 0, 100, 1),
    ("SplitToningHighlightHue", 0, 360, 1),
    ("SplitToningHighlightSaturation", 0, 100, 1),
    ("SplitToningBalance", -100, 100, 1),
    ("ColorGradeMidtoneHue", 0, 360, 1),
    ("ColorGradeMidtoneSat", 0, 100, 1),
    ("ColorGradeMidtoneLum", -100, 100, 1),
    ("ColorGradeShadowLum", -100, 100, 1),
    ("ColorGradeHighlightLum", -100, 100, 1),
    ("ColorGradeGlobalHue", 0, 360, 1),
    ("ColorGradeGlobalSat", 0, 100, 1),
    ("ColorGradeGlobalLum", -100, 100, 1),
    ("ColorGradeBlending", 0, 100, 1),
    ("PostCropVignetteAmount", -100, 100, 1),
    ("PostCropVignetteMidpoint", 0, 100, 1),
    ("PostCropVignetteFeather", 0, 100, 1),
    ("PostCropVignetteRoundness", -100, 100, 1),
    ("PostCropVignetteStyle", 0, 2, 1),
    ("PostCropVignetteHighlightContrast", 0, 100, 1),
]
# C-batch specification oracle: 46 promoted sidecar candidates plus seven
# manual perspective sliders. These are Palantir write bounds, not F4 evidence.
C_RANGES = [
    ("ParametricShadows", -100, 100, 1),
    ("ParametricDarks", -100, 100, 1),
    ("ParametricLights", -100, 100, 1),
    ("ParametricHighlights", -100, 100, 1),
    ("ParametricShadowSplit", 0, 255, 1),
    ("ParametricMidtoneSplit", 0, 255, 1),
    ("ParametricHighlightSplit", 0, 255, 1),
    ("SharpenRadius", 0.5, 3, 0.1),
    ("SharpenDetail", 0, 100, 1),
    ("SharpenEdgeMasking", 0, 100, 1),
    ("LuminanceSmoothing", 0, 100, 1),
    ("LuminanceNoiseReductionDetail", 0, 100, 1),
    ("LuminanceNoiseReductionContrast", 0, 100, 1),
    ("ColorNoiseReduction", 0, 100, 1),
    ("ColorNoiseReductionDetail", 0, 100, 1),
    ("ColorNoiseReductionSmoothness", 0, 100, 1),
    ("LensManualDistortionAmount", -100, 100, 1),
    ("VignetteAmount", -100, 100, 1),
    ("VignetteMidpoint", 0, 100, 1),
    ("DefringePurpleAmount", 0, 20, 1),
    ("DefringePurpleHueLo", 0, 100, 1),
    ("DefringePurpleHueHi", 0, 100, 1),
    ("DefringeGreenAmount", 0, 20, 1),
    ("DefringeGreenHueLo", 0, 100, 1),
    ("DefringeGreenHueHi", 0, 100, 1),
    ("LensProfileDistortionScale", 0, 200, 1),
    ("LensProfileVignettingScale", 0, 200, 1),
    ("GrainAmount", 0, 100, 1),
    ("GrainSize", 0, 100, 1),
    ("GrainFrequency", 0, 100, 1),
    ("ShadowTint", -100, 100, 1),
    ("RedHue", -100, 100, 1),
    ("RedSaturation", -100, 100, 1),
    ("GreenHue", -100, 100, 1),
    ("GreenSaturation", -100, 100, 1),
    ("BlueHue", -100, 100, 1),
    ("BlueSaturation", -100, 100, 1),
    ("GrayMixerRed", -100, 100, 1),
    ("GrayMixerOrange", -100, 100, 1),
    ("GrayMixerYellow", -100, 100, 1),
    ("GrayMixerGreen", -100, 100, 1),
    ("GrayMixerAqua", -100, 100, 1),
    ("GrayMixerBlue", -100, 100, 1),
    ("GrayMixerPurple", -100, 100, 1),
    ("GrayMixerMagenta", -100, 100, 1),
    ("CurveRefineSaturation", 0, 100, 1),
    ("PerspectiveVertical", -100, 100, 1),
    ("PerspectiveHorizontal", -100, 100, 1),
    ("PerspectiveRotate", -10, 10, 0.1),
    ("PerspectiveAspect", -100, 100, 1),
    ("PerspectiveScale", 85, 115, 1),
    ("PerspectiveX", -100, 100, 1),
    ("PerspectiveY", -100, 100, 1),
]
A_NAMES = tuple(row[0] for row in A_RANGES)
C_NAMES = tuple(row[0] for row in C_RANGES)
EXCLUDED_NAMES = (
    "ColorGradeShadowHue",
    "ColorGradeShadowSat", "ColorGradeHighlightHue", "ColorGradeHighlightSat",
    "CropTop", "CropLeft", "CropBottom", "CropRight", "CropAngle", "CropConstrainToWarp",
    "PerspectiveUpright", "Look", "PointColors", "ColorVariance",
)
BAD_NUMERIC_STRINGS = (
    "", " ", " 1", "1 ", "1\n", "1\t", "1\x00", "1_000", "1,000", "0x10",
    "１", "١", "1 EV", "true", ".", "+", "1e", "1/2", "--1",
    "NaN", "Inf", "+Infinity", "-inf", "1e999", "-1e999",
)
PARAMETER_NAMES = [row[0] for row in LUA_RANGES]
NON_WB_RANGES = [row for row in LUA_RANGES if row[0] not in ("Temp", "Tint")]
WB_MODES = ("As Shot", "Auto", "Custom")
EXPECTED_CURRENT = {
    "Exposure2012": 0.25,
    "Contrast2012": -12,
    "Highlights2012": -23,
    "Shadows2012": 24,
    "Whites2012": 15,
    "Blacks2012": -16,
    "Clarity2012": 17,
    "Sharpness": 40,
    "Temp": 5500,
    "Tint": 10,
    "Vibrance": 18,
    "Saturation": -19,
    "Texture": 20,
}


@pytest.fixture
def raw():
    """Scalar values as read from XMP, not already-decoded SDK numbers."""
    return {
        "Exposure2012": "+0.25",
        "Contrast2012": "-12",
        "Highlights2012": "-23",
        "Shadows2012": "+24",
        "Whites2012": "15",
        "Blacks2012": "-16",
        "Clarity2012": "17",
        "Sharpness": "40",
        "Temperature": "5500",
        "Tint": "+10",
        "Vibrance": "18",
        "Saturation": "-19",
        "Texture": "20",
        "WhiteBalance": "As Shot",
        "ProcessVersion": "15.4",
    }


@pytest.fixture(params=PARAMETER_NAMES)
def name(request):
    return request.param


@pytest.fixture(params=WB_MODES)
def wb_mode(request):
    return request.param


def expected_single_change(name, value):
    # XmpEdit.toSettings:45-68 maps Temp and locks the unchanged WB companion.
    if name == "Temp":
        return {"Temperature": value, "Tint": 10, "WhiteBalance": "Custom"}
    if name == "Tint":
        return {"Temperature": 5500, "Tint": value, "WhiteBalance": "Custom"}
    return {name: value}


def test_current_decodes_all_13_xmp_fields_without_metadata_or_mutation(raw):
    before = raw.copy()
    raw["UnknownParameter"] = "123"
    assert current_params(raw) == EXPECTED_CURRENT
    assert raw == {**before, "UnknownParameter": "123"}


@pytest.mark.parametrize(
    "raw",
    [
        {},
        {"WhiteBalance": "Auto", "ProcessVersion": "15.4", "UnknownParameter": "1"},
        {"Temp": "5500", "Tint": "10"},  # Temp is public vocabulary, not an XMP key.
    ],
    ids=["empty", "metadata-only", "public-temp-is-not-xmp-temperature"],
)
def test_current_does_not_synthesize_missing_values(raw):
    assert current_params(raw) == {}


def test_missing_current_parameter_is_neither_defaulted_nor_editable(raw, name):
    raw.pop("Temperature" if name == "Temp" else name)
    unavailable = ("Temp", "Tint") if name in ("Temp", "Tint") else (name,)
    expected = {key: value for key, value in EXPECTED_CURRENT.items() if key not in unavailable}
    assert current_params(raw) == expected
    for key in unavailable:
        with pytest.raises(ValueError):
            validate_targets({key: EXPECTED_CURRENT[key]}, raw)


@pytest.mark.parametrize(
    "value",
    ["", "not-a-number", "NaN", "Inf", "-Inf", True, False, None],
    ids=["empty", "text", "nan", "inf", "negative-inf", "true", "false", "null"],
)
def test_unreadable_current_parameter_is_neither_defaulted_nor_editable(raw, name, value):
    raw["Temperature" if name == "Temp" else name] = value
    unavailable = ("Temp", "Tint") if name in ("Temp", "Tint") else (name,)
    expected = {key: value for key, value in EXPECTED_CURRENT.items() if key not in unavailable}
    assert current_params(raw) == expected
    for key in unavailable:
        with pytest.raises(ValueError):
            validate_targets({key: EXPECTED_CURRENT[key]}, raw)


@pytest.mark.parametrize("name,minimum,maximum,step", NON_WB_RANGES)
@pytest.mark.parametrize("position", ["below-min", "above-max", "off-step"])
def test_finite_non_wb_current_values_are_not_range_or_step_filtered(
    raw, name, minimum, maximum, step, position
):
    # Params.current:27-38 checks only finiteness for non-WB current values.
    value = {
        "below-min": minimum - step,
        "above-max": maximum + step,
        "off-step": minimum + step / 2,
    }[position]
    raw[name] = str(value)
    assert current_params(raw) == {**EXPECTED_CURRENT, name: value}
    # XmpEdit.validate checks targets before dropping no-ops: an unchanged but
    # invalid target must still be rejected, not silently accepted as a no-op.
    with pytest.raises(ValueError):
        validate_targets({name: value}, raw)
    assert validate_targets({name: EXPECTED_CURRENT[name]}, raw) == {name: EXPECTED_CURRENT[name]}


@pytest.mark.parametrize("temperature", ["2000", "50000"])
@pytest.mark.parametrize("tint", ["-150", "0", "150"])
def test_current_accepts_inclusive_absolute_wb_boundaries(raw, temperature, tint):
    raw.update(Temperature=temperature, Tint=tint)
    assert current_params(raw) == {
        **EXPECTED_CURRENT,
        "Temp": float(temperature),
        "Tint": float(tint),
    }


def test_current_does_not_apply_target_step_rules_to_absolute_wb(raw):
    raw.update(Temperature="5500.5", Tint="10.5")
    assert current_params(raw) == {**EXPECTED_CURRENT, "Temp": 5500.5, "Tint": 10.5}
    for name, value in (("Temp", 5500.5), ("Tint", 10.5)):
        with pytest.raises(ValueError):
            validate_targets({name: value}, raw)


@pytest.mark.parametrize(
    "field,value",
    [
        ("Temperature", "1999.99"),
        ("Temperature", "50000.01"),
        ("Tint", "-150.01"),
        ("Tint", "150.01"),
    ],
)
def test_out_of_range_absolute_wb_disables_both_components(raw, field, value):
    raw[field] = value
    assert current_params(raw) == {
        key: value for key, value in EXPECTED_CURRENT.items() if key not in ("Temp", "Tint")
    }
    for name in ("Temp", "Tint"):
        with pytest.raises(ValueError):
            validate_targets({name: EXPECTED_CURRENT[name]}, raw)


@pytest.mark.parametrize(
    "relative_fields",
    [
        ("IncrementalTemperature",),
        ("IncrementalTint",),
        ("IncrementalTemperature", "IncrementalTint"),
    ],
    ids=["temperature", "tint", "both"],
)
@pytest.mark.parametrize("value", ["0", "25", "", "NaN"])
@pytest.mark.parametrize("has_absolute", [True, False], ids=["with-absolute", "relative-only"])
def test_incremental_field_presence_disables_both_wb_components(
    raw, relative_fields, value, has_absolute
):
    # Params.current:36 tests presence, not truthiness or numerical validity.
    if not has_absolute:
        raw.pop("Temperature")
        raw.pop("Tint")
    raw.update(dict.fromkeys(relative_fields, value))
    expected = {
        key: value for key, value in EXPECTED_CURRENT.items() if key not in ("Temp", "Tint")
    }
    if not has_absolute and len(relative_fields) == 2 and value in ("0", "25"):
        expected.update(dict.fromkeys(relative_fields, float(value)))
    assert current_params(raw) == expected
    for name in ("Temp", "Tint"):
        with pytest.raises(ValueError):
            validate_targets({name: EXPECTED_CURRENT[name]}, raw)


@pytest.mark.parametrize("name,minimum,maximum,step", LUA_RANGES)
@pytest.mark.parametrize("position", ["min", "min-plus-step", "max-minus-step", "max"])
def test_all_13_target_ranges_accept_boundaries_and_whole_steps(
    raw, name, minimum, maximum, step, position
):
    value = {
        "min": minimum,
        "min-plus-step": minimum + step,
        "max-minus-step": maximum - step,
        "max": maximum,
    }[position]
    assert validate_targets({name: value}, raw) == expected_single_change(name, value)


@pytest.mark.parametrize("name,minimum,maximum,step", LUA_RANGES)
@pytest.mark.parametrize("position", ["below-min", "above-max", "half-step-low", "half-step-high"])
def test_all_13_target_ranges_reject_out_of_range_and_fractional_steps(
    raw, name, minimum, maximum, step, position
):
    value = {
        "below-min": minimum - step,
        "above-max": maximum + step,
        "half-step-low": minimum + step / 2,
        "half-step-high": maximum - step / 2,
    }[position]
    with pytest.raises(ValueError):
        validate_targets({name: value}, raw)


@pytest.mark.parametrize("name,minimum,maximum,step", LUA_RANGES)
@pytest.mark.parametrize(
    "scaled_offset,accepted",
    [(-0.0000005, True), (0.0000005, True), (-0.000002, False), (0.000002, False)],
    ids=["within-negative", "within-positive", "outside-negative", "outside-positive"],
)
def test_step_tolerance_matches_lua_without_rounding_targets(
    raw, name, minimum, maximum, step, scaled_offset, accepted
):
    # XmpEdit.validate:27 uses a 1e-6 tolerance in value / step, not value units.
    value = minimum + step + scaled_offset * step
    assert minimum < value < maximum
    if accepted:
        assert validate_targets({name: value}, raw) == expected_single_change(name, value)
    else:
        with pytest.raises(ValueError):
            validate_targets({name: value}, raw)


@pytest.mark.parametrize("value", [-0.29, -0.07, 0.07, 0.29, 0.1 + 0.2])
def test_exposure_decimal_steps_tolerate_binary_float_representation(raw, value):
    assert validate_targets({"Exposure2012": value}, raw) == {"Exposure2012": value}


@pytest.mark.parametrize(
    "value",
    [True, False, None, "not-a-number", float("nan"), float("inf"), -float("inf"), [], {}],
    ids=["true", "false", "null", "text", "nan", "inf", "negative-inf", "list", "dict"],
)
def test_all_13_targets_require_finite_numbers_not_bool_or_other_types(raw, name, value):
    with pytest.raises(ValueError):
        validate_targets({name: value}, raw)


def test_numeric_xmp_strings_are_readable_but_not_accepted_as_targets(raw, name):
    value = raw["Temperature" if name == "Temp" else name]
    assert current_params(raw)[name] == EXPECTED_CURRENT[name]
    with pytest.raises(ValueError):
        validate_targets({name: value}, raw)


@pytest.mark.parametrize(
    "unknown",
    [
        "Temperature",
        "WhiteBalance",
        "ProcessVersion",
        "exposure2012",
        "UnknownParameter",
        "",
    ],
)
def test_unknown_targets_report_the_complete_available_public_vocabulary(raw, unknown):
    with pytest.raises(ValueError) as error:
        validate_targets({unknown: 0}, raw)
    message = str(error.value)
    assert "可用参数" in message
    for name in PARAMETER_NAMES:
        assert re.search(rf"\b{re.escape(name)}\b", message), message


@pytest.mark.parametrize("targets", [None, [], [{"Temp": 6000}], "{}", 42, True])
def test_target_container_must_be_a_dictionary(raw, targets):
    with pytest.raises(ValueError):
        validate_targets(targets, raw)


@pytest.mark.parametrize("raw", [{}, {"Temperature": "5500", "Tint": "10"}])
def test_empty_patch_is_a_noop_even_without_current_parameters(raw):
    assert validate_targets({}, raw) == {}


def test_each_unchanged_parameter_is_a_noop(raw, name):
    assert validate_targets({name: EXPECTED_CURRENT[name]}, raw) == {}


@pytest.mark.parametrize("name", ["Exposure2012", "Tint"])
@pytest.mark.parametrize("value", [0, 0.0, -0.0])
def test_signed_zero_is_not_a_change(raw, name, value):
    raw[name] = "-0.00"
    assert validate_targets({name: value}, raw) == {}


@pytest.mark.parametrize(
    "targets,expected",
    [
        ({"Temp": 6000}, {"Temperature": 6000, "Tint": 10, "WhiteBalance": "Custom"}),
        ({"Tint": -20}, {"Temperature": 5500, "Tint": -20, "WhiteBalance": "Custom"}),
        ({"Tint": 0}, {"Temperature": 5500, "Tint": 0, "WhiteBalance": "Custom"}),
        (
            {"Temp": 6000, "Tint": -20},
            {"Temperature": 6000, "Tint": -20, "WhiteBalance": "Custom"},
        ),
        (
            {"Temp": 5500, "Tint": -20},
            {"Temperature": 5500, "Tint": -20, "WhiteBalance": "Custom"},
        ),
        (
            {"Temp": 6000, "Tint": 10},
            {"Temperature": 6000, "Tint": 10, "WhiteBalance": "Custom"},
        ),
        (
            {"Temp": 6000, "Exposure2012": 1.25},
            {"Temperature": 6000, "Tint": 10, "WhiteBalance": "Custom", "Exposure2012": 1.25},
        ),
    ],
    ids=[
        "temp-only",
        "tint-only",
        "tint-zero",
        "both",
        "temp-noop",
        "tint-noop",
        "wb-and-exposure",
    ],
)
def test_changed_wb_maps_to_xmp_and_locks_the_companion(raw, wb_mode, targets, expected):
    raw["WhiteBalance"] = wb_mode
    before_raw, before_targets = raw.copy(), targets.copy()
    assert validate_targets(targets, raw) == expected
    assert raw == before_raw
    assert targets == before_targets


@pytest.mark.parametrize(
    "targets",
    [{"Temp": 5500}, {"Tint": 10}, {"Temp": 5500, "Tint": 10}, EXPECTED_CURRENT],
    ids=["temp-only", "tint-only", "both", "all-13"],
)
def test_unchanged_wb_never_switches_mode_or_adds_supporting_fields(raw, wb_mode, targets):
    raw["WhiteBalance"] = wb_mode
    assert validate_targets(targets, raw) == {}


@pytest.mark.parametrize(
    "companion,value,targets,expected",
    [
        (
            "Tint",
            "10.5",
            {"Temp": 6000},
            {"Temperature": 6000, "Tint": 10.5, "WhiteBalance": "Custom"},
        ),
        (
            "Temperature",
            "5500.5",
            {"Tint": -20},
            {"Temperature": 5500.5, "Tint": -20, "WhiteBalance": "Custom"},
        ),
    ],
    ids=["fractional-tint", "fractional-temperature"],
)
def test_supporting_wb_companion_is_preserved_not_rounded_or_step_validated(
    raw, companion, value, targets, expected
):
    raw[companion] = value
    assert validate_targets(targets, raw) == expected


def test_readable_absolute_wb_does_not_require_whitebalance_mode_metadata(raw):
    raw.pop("WhiteBalance")
    assert current_params(raw) == EXPECTED_CURRENT
    assert validate_targets({"Temp": 6000}, raw) == {
        "Temperature": 6000,
        "Tint": 10,
        "WhiteBalance": "Custom",
    }


@pytest.mark.parametrize("wb_state", ["complete", "missing", "incomplete", "relative"])
def test_non_wb_changes_do_not_touch_white_balance(raw, wb_mode, wb_state):
    raw["WhiteBalance"] = wb_mode
    if wb_state == "missing":
        raw.pop("Temperature")
        raw.pop("Tint")
    elif wb_state == "incomplete":
        raw.pop("Tint")
    elif wb_state == "relative":
        raw["IncrementalTemperature"] = "0"
    targets = {"Exposure2012": 1.25, "Texture": 21}
    assert validate_targets(targets, raw) == {"Exposure2012": 1.25, "Texture": 21}


def test_non_wb_change_with_explicit_unchanged_wb_does_not_trigger_coupling(raw, wb_mode):
    raw["WhiteBalance"] = wb_mode
    targets = {"Exposure2012": 0.25, "Contrast2012": 13, "Temp": 5500, "Tint": 10}
    assert validate_targets(targets, raw) == {"Contrast2012": 13}


def test_all_13_changed_targets_produce_only_requested_xmp_and_wb_supporting_fields(raw):
    targets = {name: minimum for name, minimum, _, _ in LUA_RANGES}
    expected = {
        "Exposure2012": -5,
        "Contrast2012": -100,
        "Highlights2012": -100,
        "Shadows2012": -100,
        "Whites2012": -100,
        "Blacks2012": -100,
        "Clarity2012": -100,
        "Sharpness": 0,
        "Temperature": 2000,
        "Tint": -150,
        "Vibrance": -100,
        "Saturation": -100,
        "Texture": -100,
        "WhiteBalance": "Custom",
    }
    assert validate_targets(targets, raw) == expected


@pytest.mark.parametrize(
    "invalid_name,invalid_value,missing_current",
    [
        ("UnknownParameter", 1, False),
        ("WhiteBalance", "Custom", False),
        ("Contrast2012", True, False),
        ("Contrast2012", "20", False),
        ("Contrast2012", float("nan"), False),
        ("Contrast2012", float("inf"), False),
        ("Contrast2012", -float("inf"), False),
        ("Contrast2012", 101, False),
        ("Contrast2012", -101, False),
        ("Contrast2012", 20.5, False),
        ("Contrast2012", 20, True),
        ("Tint", 150.5, False),
    ],
    ids=[
        "unknown",
        "readonly-wb",
        "bool",
        "string",
        "nan",
        "inf",
        "negative-inf",
        "above-max",
        "below-min",
        "off-step",
        "unavailable",
        "invalid-wb-companion",
    ],
)
@pytest.mark.parametrize("invalid_first", [False, True], ids=["invalid-last", "invalid-first"])
def test_invalid_member_rejects_whole_patch_without_partial_acceptance_or_mutation(
    raw, invalid_name, invalid_value, missing_current, invalid_first
):
    # This is the MCP dictionary contract. Lua XmpEdit.validate instead returns
    # accepted edits plus warnings, so do not port its partial-acceptance behavior.
    if missing_current:
        raw.pop(invalid_name)
    items = [("Exposure2012", 1.25), ("Temp", 6000), (invalid_name, invalid_value)]
    targets = dict(reversed(items) if invalid_first else items)
    before_raw, before_targets = raw.copy(), targets.copy()
    with pytest.raises(ValueError):
        validate_targets(targets, raw)
    assert raw == before_raw
    assert targets == before_targets
    assert validate_targets({"Exposure2012": 1.25}, raw) == {"Exposure2012": 1.25}


@pytest.mark.parametrize(
    "missing_field,overrides",
    [
        ("Temperature", {}),
        ("Tint", {}),
        (None, {"Temperature": "1999"}),
        (None, {"Tint": "151"}),
        (None, {"IncrementalTemperature": "0"}),
        (None, {"IncrementalTint": "0"}),
    ],
    ids=[
        "missing-temp",
        "missing-tint",
        "invalid-temp",
        "invalid-tint",
        "relative-temp",
        "relative-tint",
    ],
)
@pytest.mark.parametrize(
    "wb_targets",
    [
        {"Temp": 6000},
        {"Tint": -20},
        {"Temp": 6000, "Tint": -20},
        {"Temp": 5500, "Tint": 10},
    ],
    ids=["change-temp", "change-tint", "change-both", "unchanged-both"],
)
@pytest.mark.parametrize("wb_first", [False, True], ids=["wb-last", "wb-first"])
def test_unavailable_wb_rejects_entire_mixed_patch_even_if_targets_match_raw(
    raw, missing_field, overrides, wb_targets, wb_first
):
    if missing_field is not None:
        raw.pop(missing_field)
    raw.update(overrides)
    valid = {"Exposure2012": 1.25}
    targets = {**wb_targets, **valid} if wb_first else {**valid, **wb_targets}
    before_raw, before_targets = raw.copy(), targets.copy()
    with pytest.raises(ValueError):
        validate_targets(targets, raw)
    assert raw == before_raw
    assert targets == before_targets
    assert validate_targets(valid, raw) == valid


def test_catalog_matches_independent_111_scalar_oracle():
    public = list_params()["parameters"]
    expected = LUA_RANGES + A_RANGES + C_RANGES
    assert len(A_RANGES) == len(set(A_NAMES)) == 45
    assert len(C_RANGES) == len(set(C_NAMES)) == 53
    assert len(public) == 111
    assert [(p["name"], p["min"], p["max"], p["step"]) for p in public] == expected
    assert not set(EXCLUDED_NAMES) & {p["name"] for p in public}
    for p in public[13:]:
        assert p["sdk"] == p["xmp"] == p["name"]
        assert p["unit"] == ("度" if p["name"] == "PerspectiveRotate"
                             else "滑块单位（非百分比）")


@pytest.mark.parametrize("name,minimum,maximum,step", A_RANGES)
def test_a_each_key_current_boundaries_noop_missing_and_unrequested(
    raw, name, minimum, maximum, step,
):
    original = raw.copy()
    raw[name] = "+001.0"
    assert current_params(raw) == {**EXPECTED_CURRENT, name: 1}
    assert validate_targets({name: 1}, raw) == {}
    for target in (minimum, minimum + step, maximum - step, maximum):
        assert validate_targets({name: target}, raw) == ({} if target == 1 else {name: target})
    assert validate_targets({"Exposure2012": 1}, raw) == {"Exposure2012": 1}
    assert raw == {**original, name: "+001.0"}
    assert current_params(original) == EXPECTED_CURRENT
    with pytest.raises(ValueError, match="无法安全读取"):
        validate_targets({name: 0}, original)


@pytest.mark.parametrize("name,minimum,maximum,step", A_RANGES)
@pytest.mark.parametrize("position", ["low", "high", "half-low", "half-high"])
def test_a_each_key_rejects_invalid_targets_but_preserves_finite_current(
    raw, name, minimum, maximum, step, position,
):
    value = {"low": minimum - step, "high": maximum + step,
             "half-low": minimum + step / 2, "half-high": maximum - step / 2}[position]
    raw[name] = str(value)
    assert current_params(raw) == {**EXPECTED_CURRENT, name: value}
    with pytest.raises(ValueError):
        validate_targets({"Exposure2012": 1, name: value}, raw)
    assert validate_targets({name: 0}, raw) == {name: 0}


@pytest.mark.parametrize("name", PARAMETER_NAMES + list(A_NAMES) + list(C_NAMES))
@pytest.mark.parametrize("value", [*BAD_NUMERIC_STRINGS, True, False, None, [], {},
                                   float("nan"), float("inf"), -float("inf"), 10**400])
def test_all_111_current_share_strict_ascii_numeric_grammar(raw, name, value):
    from palantir_mcp.exiftool import _DEVELOP_NUMBER

    assert _DEVELOP_NUMBER is DEVELOP_NUMBER
    key = "Temperature" if name == "Temp" else name
    raw[key] = value
    current = current_params(raw)
    assert name not in current
    if name in {"Temp", "Tint"}:
        assert "Temp" not in current and "Tint" not in current
    with pytest.raises(ValueError):
        validate_targets({"Exposure2012": 1, name: 0}, raw)


@pytest.mark.parametrize("name", A_NAMES)
@pytest.mark.parametrize("value", [True, False, None, "1", "NaN", [], {},
                                   float("nan"), float("inf"), -float("inf"), 10**400])
def test_a_each_key_rejects_malformed_targets_without_mutating(raw, name, value):
    raw[name] = "0"
    before = raw.copy()
    targets = {"Exposure2012": 1, name: value}
    with pytest.raises(ValueError):
        validate_targets(targets, raw)
    assert raw == before
    assert targets[name] is value


@pytest.mark.parametrize("name", A_NAMES)
@pytest.mark.parametrize("text", ["-0.00", "+001.25", ".5", "1.", "1E+2", "-1e-2"])
def test_a_current_accepts_ascii_decimal_without_target_filter(name, text):
    assert current_params({name: text}) == {name: float(text)}


@pytest.mark.parametrize("name,minimum,maximum,step", C_RANGES)
def test_c_each_key_current_boundaries_noop_missing_and_unrequested(
    raw, name, minimum, maximum, step,
):
    original = raw.copy()
    unchanged = minimum if minimum > 0 else 0
    raw[name] = str(unchanged)
    assert current_params(raw) == {**EXPECTED_CURRENT, name: unchanged}
    assert validate_targets({name: unchanged}, raw) == {}
    for target in (minimum, minimum + step, maximum - step, maximum):
        assert validate_targets({name: target}, raw) == (
            {} if target == unchanged else {name: target})
    assert validate_targets({"Exposure2012": 1}, raw) == {"Exposure2012": 1}
    assert raw == {**original, name: str(unchanged)}
    assert current_params(original) == EXPECTED_CURRENT
    with pytest.raises(ValueError, match="无法安全读取"):
        validate_targets({name: unchanged}, original)


@pytest.mark.parametrize("name,minimum,maximum,step", C_RANGES)
@pytest.mark.parametrize("position", ["low", "high", "half-low", "half-high"])
def test_c_each_key_rejects_invalid_targets_but_preserves_finite_current(
    raw, name, minimum, maximum, step, position,
):
    value = {"low": minimum - step, "high": maximum + step,
             "half-low": minimum + step / 2, "half-high": maximum - step / 2}[position]
    raw[name] = str(value)
    assert current_params(raw) == {**EXPECTED_CURRENT, name: value}
    with pytest.raises(ValueError):
        validate_targets({"Exposure2012": 1, name: value}, raw)
    valid = minimum if minimum > 0 else 0
    assert validate_targets({name: valid}, raw) == {name: valid}


@pytest.mark.parametrize("name", C_NAMES)
@pytest.mark.parametrize("value", [True, False, None, "1", "NaN", [], {},
                                   float("nan"), float("inf"), -float("inf"), 10**400])
def test_c_each_key_rejects_malformed_targets_without_mutating(raw, name, value):
    raw[name] = "0"
    before = raw.copy()
    targets = {"Exposure2012": 1, name: value}
    with pytest.raises(ValueError):
        validate_targets(targets, raw)
    assert raw == before
    assert targets[name] is value


@pytest.mark.parametrize("name", C_NAMES)
@pytest.mark.parametrize("text", ["-0.00", "+001.25", ".5", "1.", "1E+2", "-1e-2"])
def test_c_current_accepts_ascii_decimal_without_target_filter(name, text):
    assert current_params({name: text}) == {name: float(text)}


@pytest.mark.parametrize("name", EXCLUDED_NAMES)
def test_a_does_not_admit_invalid_colorgrade_crop_or_other_excluded_fields(raw, name):
    raw[name] = "0"
    assert name not in current_params(raw)
    with pytest.raises(ValueError, match="111 项标量白名单"):
        validate_targets({name: 0}, raw)


@pytest.mark.parametrize("value", [0.0000001, 0.9999999, 1.0000001, 1.9999999])
def test_vignette_style_requires_integer_even_inside_slider_tolerance(value):
    with pytest.raises(ValueError, match="步长"):
        validate_targets({"PostCropVignetteStyle": value}, {"PostCropVignetteStyle": "0"})


# Explicit four-channel oracle, deliberately not derived from the production table.
B_NAMES = ("ToneCurvePV2012", "ToneCurvePV2012Red", "ToneCurvePV2012Green", "ToneCurvePV2012Blue")
B_LINEAR = [0, 0, 255, 255]
B_TARGET = [0, 0, 32.5, 12.25, 128, 160, 255, 255]
B_BAD_TARGETS = [
    None, True, False, 0, "0, 0, 255, 255", {}, (), [], [0, 0], [0, 0, 255],
    [[0, 0], [255, 255]], [0, "0", 255, 255], [0, False, 255, 255],
    [0, None, 255, 255], [0, {}, 255, 255], [0, float("nan"), 255, 255],
    [0, float("inf"), 255, 255], [0, -float("inf"), 255, 255], [0, 10**400, 255, 255],
    [0, 0, -1, 20, 255, 255], [0, 0, 128, 256, 255, 255],
    [1, 0, 255, 255], [0, 0, 254, 255],
    [0, -1, 255, 230], [0, 24, 255, 256], [0, 24, 255, 23],
    [0, 256, 255, 255], [0, 0, 255, -1],
    [0.0000005, 24, 255, 230], [0, 24, 254.9999995, 230],
    [0, -0.0000005, 255, 230], [0, 24, 255, 255.0000005],
    [0, 24, 128, 23.9999995, 255, 230], [0, 24, 255, 23.9999995],
    [0, 0, 0, 1, 255, 255], [0, 0, 128, 50, 64, 100, 255, 255],
    [0, 0, 64, 100, 128, 50, 255, 255],
    [n for i in range(65) for n in (i * 255 / 64, i * 255 / 64)],
]


def b_curve_xml(name, values):
    points = "".join(f"<rdf:li>{x}, {y}</rdf:li>"
                     for x, y in zip(values[::2], values[1::2], strict=True))
    return f"<c:{name}><rdf:Seq>{points}</rdf:Seq></c:{name}>"


def b_raw(name, values, *, mode="Linear"):
    xml = (f'<rdf:RDF xmlns:rdf="{RDF}" xmlns:c="{CRS}">'
           f'<rdf:Description c:ToneCurveName2012="{mode}">'
           + b_curve_xml(name, values) + '</rdf:Description></rdf:RDF>').encode()
    return develop_params(parse_xmp(xml, Path("unused.xmp"), 16384))["params"]


def test_b_curve_names_and_labels_match_separate_lua_vocabulary():
    source = (REPOSITORY / "plugins/LRDevelopAgent.lrplugin/Params.lua").read_text()
    curve_source = re.search(r"M\.curves = \{(.*?)\n\}", source, re.S).group(1)
    expected = re.findall(r"\{name='([^']+)', label='([^']+)'\}", curve_source)
    assert [(p.name, p.label) for p in CURVE_PARAMETERS] == expected
    assert len(expected) == 4


def test_b_curve_definitions_are_independent_frozen_and_schema_is_public():
    assert len(PARAMETERS) == 111
    assert tuple(p.name for p in CURVE_PARAMETERS) == B_NAMES
    assert not set(B_NAMES) & {p.name for p in PARAMETERS}
    assert "ToneCurveName2012" not in {p.name for p in (*PARAMETERS, *CURVE_PARAMETERS)}
    assert list_params()["curve_parameters"] == [p.public() for p in CURVE_PARAMETERS]
    for definition in CURVE_PARAMETERS:
        assert isinstance(definition, Curve)
        with pytest.raises(FrozenInstanceError):
            definition.name = "mutated"
        public = definition.public()
        assert public["sdk"] == public["xmp"] == public["name"]
        schema = definition.target_schema()
        assert public["target_schema"] == schema
        assert schema["type"] == "array" and schema["minItems"] == 4 and schema["maxItems"] == 128
        assert schema["items"] == {"type": "number", "minimum": 0, "maximum": 255}
        for term in ("not official Lightroom", "applies only to targets",
                     "Current/historical", "strict SDK/XMP representation reads",
                     "without automatic repair"):
            assert term in schema["description"]
        schema["items"]["maximum"] = 999
        assert definition.target_schema()["items"]["maximum"] == 255


@pytest.mark.parametrize("writes_enabled", [False, True])
def test_b_public_curve_policy_keeps_reading_separate_from_target_validation(writes_enabled):
    policy = list_params(writes_enabled)["semantics"]["curve_write_policy"]
    assert "仅目标曲线需符合" in policy
    assert "当前/历史曲线只做严格 SDK/XMP 表示读取，不自动修复" in policy
    assert "2..64 点" in policy and "非 Lightroom 官方限制" in policy


@pytest.mark.parametrize("name", B_NAMES)
@pytest.mark.parametrize("representation", ["xmp", "sdk"])
def test_b_each_channel_read_and_write_without_synthesizing_others(name, representation):
    raw = b_raw(name, B_LINEAR) if representation == "xmp" else {
        name: list(B_LINEAR), "ToneCurveName2012": "Linear"}
    before = deepcopy(raw)
    assert current_params(raw) == {name: B_LINEAR}
    assert validate_targets({name: B_TARGET}, raw) == {
        name: B_TARGET, "ToneCurveName2012": "Custom"}
    assert raw == before
    result = current_params(raw)
    result[name][0] = 100
    assert current_params(raw)[name] == B_LINEAR


# Former Y-only negative cases are now positive; illegal X cases remain above.
B_FREE_Y = [
    [0, 1, 255, 255], [0, 0, 255, 254], [0, 12, 255, 255], [0, 0, 255, 200],
    [0, 24, 64, 64, 255, 255], [0, 0, 192, 180, 255, 230],
    [0, 24, 128, 140, 255, 255], [0, 24, 128, 140, 255, 230],
    [0, 0, 128, 100, 255, 230], [0, 255, 255, 255], [0, 0, 255, 0],
    [0, 24.5, 128.5, 100.25, 255, 230.5],
]


@pytest.mark.parametrize("name", B_NAMES)
@pytest.mark.parametrize("values", B_FREE_Y)
def test_free_y_targets_preserve_input_and_other_channels(name, values):
    raw = {key: list(B_LINEAR) for key in B_NAMES}
    raw.update(ToneCurveName2012="Linear", Unknown={"keep": [True, 1]}, Exposure2012=0)
    before, target = deepcopy(raw), list(values)
    assert validate_targets({name: target}, raw) == {
        name: values, "ToneCurveName2012": "Custom"}
    checked = plan_check({name: target}, raw)
    assert checked["ok"] and checked["requires_human_confirmation"]
    assert len(checked["confirmation_reasons"]) == 1
    assert raw == before and target == values
    assert current_params(b_raw(name, values))[name] == values


B_RGB_SUBTRACTIVE = {
    "ToneCurvePV2012Red": [0, 0, 128, 100, 255, 230],
    "ToneCurvePV2012Green": [0, 0, 128, 110, 255, 235],
    "ToneCurvePV2012Blue": [0, 0, 128, 115, 255, 240],
}


@pytest.mark.parametrize("with_composite", [False, True])
def test_free_y_rgb_mix_requires_each_channel_confirmation_without_filling(with_composite):
    targets = deepcopy(B_RGB_SUBTRACTIVE)
    if with_composite:
        targets["ToneCurvePV2012"] = [0, 24, 128, 140, 255, 255]
    raw = {name: list(B_LINEAR) for name in B_NAMES}
    raw.update(ToneCurveName2012="Linear", Exposure2012=0, Unknown={"keep": [True, 1]})
    before = deepcopy(raw), deepcopy(targets)
    assert validate_targets(targets, raw) == {**targets, "ToneCurveName2012": "Custom"}
    result = plan_check(targets, raw)
    assert result["ok"] and result["requires_human_confirmation"]
    assert [item["param"] for item in result["valid"]] == list(targets)
    assert len(result["confirmation_reasons"]) == len(targets)
    for name, reason in zip(targets, result["confirmation_reasons"], strict=True):
        assert name in reason and "3 点" in reason
    assert (raw, targets) == before


@pytest.mark.parametrize("coordinate", range(6))
@pytest.mark.parametrize("bad", [True, False, None, "24", [], {}, float("nan"), float("inf"),
                                -float("inf"), 10**400, -0.0000005, 255.0000005])
def test_free_y_invalid_coordinate_never_coerced_clamped_or_mutated(coordinate, bad):
    from palantir_mcp.curves import CurveError, write_curve

    target = [0, 24, 128, 140, 255, 230]
    target[coordinate] = bad
    before = list(target)
    with pytest.raises(CurveError):
        write_curve(target)
    assert all(a is b for a, b in zip(target, before, strict=True))
    result = plan_check({name: target for name in B_NAMES})
    assert not result["ok"] and not result["valid"]
    assert len(result["rejected"]) == 4
    assert all(a is b for a, b in zip(target, before, strict=True))


@pytest.mark.parametrize("name", B_NAMES)
@pytest.mark.parametrize("coordinate", range(6))
@pytest.mark.parametrize("delta,equal", [(0.0000005, True), (0.000002, False)])
def test_free_y_d31_tolerance_is_per_coordinate_not_a_target_repair(name, coordinate, delta, equal):
    from palantir_mcp.curves import scope_equal

    target = [0, 24, 128, 140, 255, 230]
    observed = list(target)
    observed[coordinate] += delta
    assert scope_equal(name, target, observed) is equal
    assert scope_equal(name, observed, target) is equal
    assert not scope_equal(name, target, B_LINEAR)
    assert not scope_equal(name, target, target[:-2])


@pytest.mark.parametrize("name", B_NAMES)
@pytest.mark.parametrize("value", B_BAD_TARGETS)
def test_b_malformed_target_rejects_entire_request(name, value):
    raw = {**b_raw(name, B_LINEAR), "Exposure2012": "0"}
    before = deepcopy(raw)
    with pytest.raises(ValueError, match="可用参数"):
        validate_targets({"Exposure2012": 1, name: value}, raw)
    assert raw == before


@pytest.mark.parametrize("name", B_NAMES)
@pytest.mark.parametrize("case", ["missing-channel", "missing-name", "empty-name", "name-bool",
                                  "name-number", "name-object", "empty", "odd", "nested"])
def test_b_missing_or_malformed_current_never_authorizes_noop_or_write(name, case):
    raw = {name: list(B_LINEAR), "ToneCurveName2012": "Custom"}
    if case == "missing-channel":
        del raw[name]
    elif case == "missing-name":
        del raw["ToneCurveName2012"]
    elif case.startswith("name-") or case == "empty-name":
        raw["ToneCurveName2012"] = {"empty-name": " ", "name-bool": True,
                                    "name-number": 1, "name-object": {}}[case]
    else:
        raw[name] = {"empty": [], "odd": [0, 0, 255], "nested": [[0, 0], [255, 255]]}[case]
    for target in (B_LINEAR, B_TARGET):
        with pytest.raises(ValueError, match="无法安全读取"):
            validate_targets({name: target}, raw)


@pytest.mark.parametrize("name", B_NAMES)
@pytest.mark.parametrize("values", [B_TARGET, [0, 24, 128, 140, 255, 255],
                                    [0, 0, 128, 100, 255, 230]])
def test_b_same_curve_keeps_requested_channel_unless_already_custom(name, values):
    raw = b_raw(name, values)
    assert validate_targets({name: values}, raw) == {
        name: values, "ToneCurveName2012": "Custom"}
    raw["ToneCurveName2012"] = "Custom"
    target = list(values)
    target[3] += 0.0000005
    assert validate_targets({name: target}, raw) == {}
    target[3] += 0.000002
    assert validate_targets({name: target}, raw) == {name: target, "ToneCurveName2012": "Custom"}
    with pytest.raises(ValueError):
        validate_targets({"ToneCurveName2012": "Custom"}, raw)


@pytest.mark.parametrize("name", B_NAMES)
@pytest.mark.parametrize("count", [2, 3, 64])
def test_b_point_limits_and_nondecreasing_plateau_accepted(name, count):
    values = [n for i in range(count) for n in (i * 255 / (count - 1), 0 if i < count - 1 else 255)]
    assert validate_targets({name: values}, b_raw(name, B_TARGET)) == {
        name: values, "ToneCurveName2012": "Custom"}


B_NONEDITABLE_CURVES = [
    [0, 0],
    [n for i in range(65) for n in (i * 255 / 64, i * 255 / 64)],
    [0, 0, 128, 256, 255, 255],
    [1, 12, 255, 255],
    [0, 0, 254, 200],
    [0, 0, 0, 1, 255, 255],
    [0, 0, 128, 50, 64, 100, 255, 255],
    [0, 0, 64, 100, 128, 50, 255, 255],
]


@pytest.mark.parametrize("name", B_NAMES)
@pytest.mark.parametrize("values", B_NONEDITABLE_CURVES)
def test_b_read_mapping_is_not_the_conservative_write_policy(name, values):
    # Historical observations need only be readable; policy constrains new targets.
    raw = {**b_raw(name, values), "Exposure2012": "0"}
    assert current_params(raw) == {name: values, "Exposure2012": 0}
    assert current_value_valid(name, values)
    assert validate_targets({"Exposure2012": 1}, raw) == {"Exposure2012": 1}
    with pytest.raises(ValueError):
        validate_targets({"Exposure2012": 1, name: values}, raw)
    assert validate_targets({"Exposure2012": 1, name: B_LINEAR}, raw) == {
        "Exposure2012": 1, name: B_LINEAR, "ToneCurveName2012": "Custom"}


@pytest.mark.parametrize("name", PARAMETER_NAMES + list(A_NAMES) + list(C_NAMES))
def test_b_snapshot_value_validator_keeps_scalar_finiteness_separate(name):
    for value in (0, -0.0, 1.25, 10**6):
        assert current_value_valid(name, value)
    for value in (True, False, None, "1", [], {}, B_LINEAR,
                  float("nan"), float("inf"), 10**400):
        assert not current_value_valid(name, value)


@pytest.mark.parametrize("name", B_NAMES)
def test_b_snapshot_curve_validator_is_sdk_mapping_not_write_policy(name):
    assert current_value_valid(name, B_TARGET)
    assert current_value_valid(name, [0, 0])
    assert not current_value_valid(name, b_raw(name, B_LINEAR)[name])
    for value in ([], [0, 0, 255], [[0, 0], [255, 255]], [0, True, 255, 255],
                  [0, "0", 255, 255], [0, float("nan"), 255, 255], [0, 10**400]):
        raw = {"Exposure2012": "0", name: value}
        assert not current_value_valid(name, value)
        assert current_params(raw) == {"Exposure2012": 0}
        assert validate_targets({"Exposure2012": 1}, raw) == {"Exposure2012": 1}


@pytest.mark.parametrize("name", ["Unknown", "ToneCurveName2012", "WhiteBalance", "Temperature"])
def test_b_snapshot_value_validator_does_not_expand_public_parameter_names(name):
    assert not current_value_valid(name, 1)
    assert not current_value_valid(name, B_LINEAR)


def test_b_mixed_scalars_and_curves_keep_unrequested_fields_and_wb_independent():
    raw = {name: list(B_LINEAR) for name in B_NAMES}
    raw.update(ToneCurveName2012="Linear", Exposure2012="0", Temperature="5500", Tint="10")
    expected = {B_NAMES[0]: B_TARGET, B_NAMES[3]: B_TARGET, "ToneCurveName2012": "Custom",
                "Temperature": 6000, "Tint": 10, "WhiteBalance": "Custom", "Exposure2012": 1}
    assert validate_targets({B_NAMES[0]: B_TARGET, B_NAMES[3]: B_TARGET,
                             "Temp": 6000, "Exposure2012": 1}, raw) == expected
    assert validate_targets({"Exposure2012": 1}, raw) == {"Exposure2012": 1}


# Independent UI/document oracle: Sharpness stays in basic, not Sharpen* detail.
P6_COLORS = ("Red", "Orange", "Yellow", "Green", "Aqua", "Blue", "Purple", "Magenta")
P6_GROUPS = {
    "basic": ("基础", tuple(row[0] for row in LUA_RANGES) + ("Dehaze",)),
    "hsl_hue": ("HSL · 色相", tuple("HueAdjustment" + c for c in P6_COLORS)),
    "hsl_saturation": ("HSL · 饱和度", tuple("SaturationAdjustment" + c for c in P6_COLORS)),
    "hsl_luminance": ("HSL · 明亮度", tuple("LuminanceAdjustment" + c for c in P6_COLORS)),
    "split_toning": ("分离色调", ("SplitToningShadowHue", "SplitToningShadowSaturation",
                                 "SplitToningHighlightHue", "SplitToningHighlightSaturation",
                                 "SplitToningBalance")),
    "color_grade": ("调色", ("ColorGradeMidtoneHue", "ColorGradeMidtoneSat", "ColorGradeMidtoneLum",
                            "ColorGradeShadowLum", "ColorGradeHighlightLum", "ColorGradeGlobalHue",
                            "ColorGradeGlobalSat", "ColorGradeGlobalLum", "ColorGradeBlending")),
    "vignette": ("裁剪后暗角", ("PostCropVignetteAmount", "PostCropVignetteMidpoint",
                               "PostCropVignetteFeather", "PostCropVignetteRoundness",
                               "PostCropVignetteStyle", "PostCropVignetteHighlightContrast")),
    "parametric_curve": ("参数曲线", tuple(row[0] for row in C_RANGES[:7])),
    "detail": ("细节与降噪", tuple(row[0] for row in C_RANGES[7:16])),
    "lens": ("镜头与去边", tuple(row[0] for row in C_RANGES[16:27])),
    "grain": ("颗粒", ("GrainAmount", "GrainSize", "GrainFrequency")),
    "calibration": ("校准", ("ShadowTint", "RedHue", "RedSaturation", "GreenHue", "GreenSaturation",
                            "BlueHue", "BlueSaturation")),
    "gray_mixer": ("黑白混色", tuple("GrayMixer" + c for c in P6_COLORS)),
    "curve_refine": ("曲线微调", ("CurveRefineSaturation",)),
    "perspective": ("透视", ("PerspectiveVertical", "PerspectiveHorizontal", "PerspectiveRotate",
                             "PerspectiveAspect", "PerspectiveScale",
                             "PerspectiveX", "PerspectiveY")),
    "tone_curve": ("四通道曲线", B_NAMES),
}


def test_p6_groups_keep_111_plus_4_and_count_p8_types_without_duplicates():
    all_params = list_params(True)
    assert len(all_params["parameters"]) == 111 and len(all_params["curve_parameters"]) == 4
    additions = {"basic": ("IncrementalTemperature", "IncrementalTint"),
                 "lens": ("LensProfileEnable", "AutoLateralCA"),
                 "calibration": ("CameraProfile",), "bw": ("ConvertToGrayscale",)}
    groups = {**P6_GROUPS, "bw": ("黑白模式", ())}
    assert all_params["groups"] == [dict(id=g, label=label,
                                        count=len(names) + len(additions.get(g, ())))
                                    for g, (label, names) in groups.items()]
    assert len(all_params["groups"]) == 17
    seen = []
    for group, (label, names) in groups.items():
        result = list_params(True, group)
        original = result["parameters"] + result["curve_parameters"]
        assert [p["name"] for p in original] == list(names)
        new = result["relative_wb_parameters"] + result["mode_parameters"]
        assert [p["name"] for p in new] == list(additions.get(group, ()))
        entries = original + new
        assert all(p["group"] == group and p["group_label"] == label for p in entries)
        assert result["writes_enabled"] is True
        for key in ("source", "semantics", "groups"):
            assert result[key] == all_params[key]
        seen.extend(p["name"] for p in entries)
    assert len(seen) == len(set(seen)) == 121
    assert set(seen) == {p.name for p in ALL_PARAMETERS}
    for p in ALL_PARAMETERS:
        assert p.public()["group"] == p.group
        assert p.public()["group_label"] == p.group_label


@pytest.mark.parametrize("group", ["", "Basic", "unknown", "Sharpness"])
def test_p6_unknown_groups_list_all_legal_names(group):
    with pytest.raises(ValueError, match="未知 group") as error:
        list_params(group=group)
    assert all(name in str(error.value) for name in P6_GROUPS)


@pytest.mark.parametrize("name,minimum,maximum,step", LUA_RANGES + A_RANGES + C_RANGES)
def test_p6_plan_check_all_scalars_share_authoritative_range_step_rules(
    name, minimum, maximum, step,
):
    for target in (minimum, maximum, minimum + step):
        result = plan_check({name: target})
        assert result["ok"] and not result["rejected"]
        assert result["valid"] == [{"param": name, "group": next(
            g for g, (_, names) in P6_GROUPS.items() if name in names),
            "kind": "scalar", "target": target}]
    for target in (minimum - step, maximum + step, minimum + step / 2, True, False, "1",
                   None, float("nan"), float("inf"), -float("inf"), 10**400):
        result = plan_check({name: target})
        assert result["ok"] is False and not result["valid"]
        assert result["rejected"][0]["param"] == name and result["rejected"][0]["reason"]


@pytest.mark.parametrize("name", B_NAMES)
@pytest.mark.parametrize("target", B_BAD_TARGETS)
def test_p6_plan_check_malformed_curves_preserve_other_diagnostics(name, target):
    result = plan_check({name: target, "Exposure2012": 1, "Unknown": 0,
                         "WhiteBalance": "Custom", "ToneCurveName2012": "Custom"})
    assert not result["ok"]
    assert [item["param"] for item in result["valid"]] == ["Exposure2012"]
    assert [item["param"] for item in result["rejected"]] == [
        name, "Unknown", "WhiteBalance", "ToneCurveName2012"]
    assert not result["requires_human_confirmation"] and result["confirmation_reasons"] == []
    assert result["read_only"] is True and result["writes_performed"] is False


@pytest.mark.parametrize("count", [2, 3, 64])
def test_p6_plan_check_all_four_curves_require_named_point_count_confirmation(count):
    curve = [n for i in range(count) for n in (i * 255 / (count - 1), i * 255 / (count - 1))]
    targets = {name: list(curve) for name in B_NAMES}
    before = deepcopy(targets)
    result = plan_check(targets)
    assert result["ok"] and result["requires_human_confirmation"]
    assert all(item["kind"] == "curve" and item["group"] == "tone_curve"
               and item["target"] == curve for item in result["valid"])
    assert len(result["confirmation_reasons"]) == 4
    for name, reason in zip(B_NAMES, result["confirmation_reasons"], strict=True):
        assert name in reason and f"{count} 点" in reason
    result["valid"][0]["target"][1] = 999
    assert targets == before


@pytest.mark.parametrize("count", [0, 1, 64, 65, 111, 115])
def test_p6_plan_check_deterministic_64_item_batches(count):
    targets = {name: minimum for name, minimum, _, _ in LUA_RANGES + A_RANGES + C_RANGES}
    targets.update({name: list(B_LINEAR) for name in B_NAMES})
    targets = dict(list(targets.items())[:count])
    result = plan_check(targets)
    assert result["ok"] is bool(count)
    assert result["max_plan_items"] == 64 and result["needs_batching"] is (count > 64)
    assert result["batches"] == [list(targets)[i:i + 64] for i in range(0, count, 64)]
    assert all(1 <= len(batch) <= 64 for batch in result["batches"])
    assert result == plan_check(targets)


@pytest.mark.parametrize("params", [None, [], True, "{}", 1])
def test_p6_plan_check_requires_dict(params):
    with pytest.raises(ValueError, match="字典"):
        plan_check(params)


def test_p6_plan_check_current_comparison_and_missing_values(raw):
    raw.update({B_NAMES[0]: B_LINEAR, "ToneCurveName2012": "Linear"})
    targets = {"Exposure2012": .25, "Contrast2012": 20, "Temp": 6000, B_NAMES[0]: B_LINEAR,
               "Dehaze": 10}
    before = deepcopy(raw), deepcopy(targets)
    result = plan_check(targets, raw)
    assert not result["ok"]
    assert [item["changed"] for item in result["valid"]] == [False, True, True, True]
    assert [item["current"] for item in result["valid"]] == [.25, -12, 5500, B_LINEAR]
    assert result["rejected"][0]["param"] == "Dehaze"
    assert "无法安全读取" in result["rejected"][0]["reason"]
    assert (raw, targets) == before
    raw["ToneCurveName2012"] = "Custom"
    assert plan_check({B_NAMES[0]: B_LINEAR}, raw)["valid"][0]["changed"] is False
    assert plan_check({"Temp": 6000}, {})["ok"] is False


@pytest.mark.parametrize("field", ["IncrementalTemperature", "IncrementalTint"])
@pytest.mark.parametrize("value", ["0", "", "NaN"])
def test_p6_plan_check_incremental_wb_conflicts_preserve_non_wb(raw, field, value):
    raw[field] = value
    result = plan_check({"Temp": 6000, "Tint": 10, "Exposure2012": 1}, raw)
    assert not result["ok"]
    assert [item["param"] for item in result["valid"]] == ["Exposure2012"]
    assert [item["param"] for item in result["rejected"]] == ["Temp", "Tint"]
    assert all("冲突" in item["reason"] and "Incremental" in item["reason"]
               for item in result["rejected"])


@pytest.mark.parametrize("wb", ["Temp", "Tint"])
def test_p6_plan_check_nonblocking_advisories(wb):
    targets = {"GrayMixerRed": 1, "LensProfileDistortionScale": 100, "ParametricShadows": 20,
               B_NAMES[0]: B_LINEAR, wb: 6000 if wb == "Temp" else 10}
    result = plan_check(targets)
    assert result["ok"]
    advisories = " ".join(result["advisories"])
    for term in ("ConvertToGrayscale", "LensProfileEnable", "叠加效应", "Temp/Tint", "联动配对"):
        assert term in advisories
    assert "联动配对" not in " ".join(plan_check({"Temp": 6000, "Tint": 10})["advisories"])
    assert "ConvertToGrayscale" not in " ".join(plan_check({"GrayMixerRed": True})["advisories"])


# Independent P8 oracle: do not derive request types or ranges from the implementation.
P8_RELATIVE = ("IncrementalTemperature", "IncrementalTint")
P8_MODES = (
    ("ConvertToGrayscale", "boolean", "bw", False, True),
    ("LensProfileEnable", "toggle", "lens", 0, 1),
    ("AutoLateralCA", "toggle", "lens", 0, 1),
    ("CameraProfile", "string", "calibration", "Adobe Color", "Camera Neutral"),
)
P8_INVALID_PROFILE = [None, True, False, 1, 1.0, [], {}, "", " ", " Leading", "Trailing ",
                      "\u2003Leading", "Trailing\u00a0", "x" * 201,
                      *(f"a{chr(code)}b" for code in (*range(32), 127))]


def test_p8_independent_frozen_vocabularies_schemas_and_unchanged_scalar_table():
    assert len(PARAMETERS) == 111 and len(CURVE_PARAMETERS) == 4
    assert tuple(p.name for p in RELATIVE_WB_PARAMETERS) == P8_RELATIVE
    assert [(p.name, p.kind, p.group) for p in MODE_PARAMETERS] == [row[:3] for row in P8_MODES]
    assert len(ALL_PARAMETERS) == 121
    assert not set(P8_RELATIVE) & {p.name for p in PARAMETERS}
    for definition, label in zip(RELATIVE_WB_PARAMETERS,
                                 ("相对色温增量", "相对色调增量"), strict=True):
        assert (definition.label, definition.min, definition.max, definition.step,
                definition.group, definition.kind) == (label, -100, 100, 1, "basic", "relative_wb")
        assert definition.target_schema()["type"] == "integer"
        assert definition.target_schema()["minimum"] == -100
        assert definition.target_schema()["maximum"] == 100
    for definition in (*RELATIVE_WB_PARAMETERS, *MODE_PARAMETERS):
        with pytest.raises(FrozenInstanceError):
            definition.name = "mutated"
        public = definition.public()
        assert public["sdk"] == public["xmp"] == public["name"]
        assert public["target_schema"] == definition.target_schema()
        public["target_schema"]["type"] = "mutated"
        assert definition.target_schema()["type"] != "mutated"
    assert MODE_PARAMETERS[0].target_schema() == {"type": "boolean"}
    assert MODE_PARAMETERS[1].target_schema()["enum"] == [0, 1]
    assert MODE_PARAMETERS[2].target_schema()["enum"] == [0, 1]
    assert MODE_PARAMETERS[3].target_schema()["minLength"] == 1
    assert MODE_PARAMETERS[3].target_schema()["maxLength"] == 200


@pytest.mark.parametrize("name", P8_RELATIVE)
@pytest.mark.parametrize("target", [-100, -99, -1, 0, 1, 99, 100])
def test_p8_relative_integer_targets_pair_companion_and_noop(name, target):
    raw = dict.fromkeys(P8_RELATIVE, "0")
    raw["WhiteBalance"] = "Auto"
    before = raw.copy()
    expected = {} if target == 0 else {**dict.fromkeys(P8_RELATIVE, 0), name: target,
                                      "WhiteBalance": "Custom"}
    assert validate_targets({name: target}, raw) == expected
    static = plan_check({name: target})
    assert static["ok"] and static["valid"] == [
        {"param": name, "target": target, "kind": "relative_wb", "group": "basic"}]
    assert "WhiteBalance=Custom" in " ".join(static["advisories"])
    assert "联动配对" in " ".join(static["advisories"])
    checked = plan_check({name: target}, raw)
    assert checked["ok"] and checked["valid"][0]["changed"] is (target != 0)
    assert raw == before


@pytest.mark.parametrize("name", P8_RELATIVE)
@pytest.mark.parametrize("value", [-101, 101, True, False, 0.0, 1.0, -100.0, 100.0, 1.5,
                                   float("nan"), float("inf"), -float("inf"), 10**400,
                                   "0", None, [], {}])
def test_p8_relative_targets_reject_all_non_int_or_out_of_bounds(name, value):
    raw = {**dict.fromkeys(P8_RELATIVE, 0), "Exposure2012": 0}
    targets = {"Exposure2012": 1, name: value}
    with pytest.raises(ValueError):
        validate_targets(targets, raw)
    checked = plan_check(targets)
    assert not checked["ok"]
    assert [item["param"] for item in checked["rejected"]] == [name]
    assert [item["param"] for item in checked["valid"]] == ["Exposure2012"]
    assert targets[name] is value


@pytest.mark.parametrize("name", P8_RELATIVE)
@pytest.mark.parametrize("value", [-100, 100, -12.5, 0.5, "-100", "100", "+1.25", "1e1"])
def test_p8_relative_current_reads_finite_pair_without_target_integer_filter(name, value):
    raw = dict.fromkeys(P8_RELATIVE, "0")
    raw[name] = value
    current = {**dict.fromkeys(P8_RELATIVE, 0), name: float(value)}
    assert current_params(raw) == current
    assert current_value_valid(name, float(value))
    companion = next(key for key in P8_RELATIVE if key != name)
    assert validate_targets({companion: 10}, raw) == {
        **current, companion: 10, "WhiteBalance": "Custom"}


@pytest.mark.parametrize("name", P8_RELATIVE)
@pytest.mark.parametrize("value", [*BAD_NUMERIC_STRINGS, True, False, None, [], {}, -100.01,
                                   100.01, float("nan"), float("inf"), 10**400])
def test_p8_relative_bad_current_disables_both_components(name, value):
    raw = {**dict.fromkeys(P8_RELATIVE, 0), name: value, "Exposure2012": 0}
    assert current_params(raw) == {"Exposure2012": 0}
    for key in P8_RELATIVE:
        with pytest.raises(ValueError, match="无法安全读取"):
            validate_targets({key: 0}, raw)
        assert not plan_check({key: 0}, raw)["ok"]
    assert validate_targets({"Exposure2012": 1}, raw) == {"Exposure2012": 1}


@pytest.mark.parametrize("missing", P8_RELATIVE)
def test_p8_missing_relative_companion_never_defaulted(missing):
    raw = dict.fromkeys(P8_RELATIVE, 0)
    del raw[missing]
    assert current_params(raw) == {}
    for name in P8_RELATIVE:
        with pytest.raises(ValueError):
            validate_targets({name: 0}, raw)


@pytest.mark.parametrize("absolute", ["Temperature", "Tint"])
@pytest.mark.parametrize("value", [None, "", "NaN", True, "5500", "0"])
def test_p8_presence_of_any_absolute_key_disables_relative_even_if_invalid(absolute, value):
    raw = {**dict.fromkeys(P8_RELATIVE, 0), absolute: value}
    assert current_params(raw) == {}
    for name in P8_RELATIVE:
        with pytest.raises(ValueError):
            validate_targets({name: 10}, raw)


@pytest.mark.parametrize("absolute", ["Temp", "Tint"])
@pytest.mark.parametrize("relative", P8_RELATIVE)
@pytest.mark.parametrize("raw", [None, {}, {"Temperature": 5500, "Tint": 0},
                                 dict.fromkeys(P8_RELATIVE, 0)])
@pytest.mark.parametrize("reverse", [False, True])
def test_p8_request_wb_mutual_exclusion_precedes_noop_or_current_checks(
    absolute, relative, raw, reverse,
):
    targets = {absolute: 5500 if absolute == "Temp" else 0, relative: 0, "Exposure2012": 1}
    if reverse:
        targets = dict(reversed(list(targets.items())))
    snapshot = {**(raw or {}), "Exposure2012": 0}
    with pytest.raises(ValueError, match="互斥冲突"):
        validate_targets(targets, snapshot)
    checked = plan_check(targets, None if raw is None else snapshot)
    assert not checked["ok"]
    assert {item["param"] for item in checked["rejected"]} == {absolute, relative}
    assert all("互斥冲突" in item["reason"] for item in checked["rejected"])
    assert [item["param"] for item in checked["valid"]] == ["Exposure2012"]
    assert checked["batches"] == [["Exposure2012"]]


@pytest.mark.parametrize("mode", [None, "As Shot", "Auto", "Custom"])
def test_p8_relative_two_targets_noop_support_fields_and_unrelated_change(mode):
    raw = {"IncrementalTemperature": 10, "IncrementalTint": -20, "Exposure2012": 0}
    if mode is not None:
        raw["WhiteBalance"] = mode
    targets = {"IncrementalTemperature": 10, "IncrementalTint": -20}
    assert validate_targets(targets, raw) == {}
    assert validate_targets({**targets, "Exposure2012": 1}, raw) == {"Exposure2012": 1}
    assert validate_targets({**targets, "IncrementalTemperature": 15}, raw) == {
        "IncrementalTemperature": 15, "IncrementalTint": -20, "WhiteBalance": "Custom"}
    assert "联动配对" not in " ".join(plan_check(targets)["advisories"])


@pytest.mark.parametrize("name,kind,group,old,new", P8_MODES)
@pytest.mark.parametrize("xmp", [False, True])
def test_p8_mode_sdk_and_fixed_xmp_lexemes_and_target_kinds(name, kind, group, old, new, xmp):
    raw = {name: str(old) if xmp else old}
    assert current_params(raw) == {name: old}
    assert type(current_params(raw)[name]) is type(old)
    assert current_value_valid(name, old)
    assert validate_targets({name: old}, raw) == {}
    assert validate_targets({name: new}, raw) == {name: new}
    assert validate_targets({name: old}, {name: str(new) if xmp else new}) == {name: old}
    assert plan_check({name: new})["valid"] == [
        {"param": name, "target": new, "kind": kind, "group": group}]
    assert plan_check({name: new}, raw)["valid"][0]["changed"] is True
    assert plan_check({name: old}, raw)["valid"][0]["changed"] is False
    with pytest.raises(ValueError, match="无法安全读取"):
        validate_targets({name: new}, {})
    assert current_params({}) == {}


P8_BAD_MODE_VALUES = [
    ("ConvertToGrayscale", value) for value in [0, 1, 0.0, 1.0, "true", "false", "TRUE",
                                               "0", "1", " True", "False ", "True\n",
                                               None, [], {}, float("nan"), float("inf")]
] + [(name, value) for name in ("LensProfileEnable", "AutoLateralCA")
     for value in [True, False, 0.0, 1.0, -1, 2, "01", "+1", "1.0", "1e0", "True", "False",
                   " 1", "1 ", "1\n", "１", None, [], {}, float("nan"), float("inf")]]
P8_BAD_MODE_VALUES += [("CameraProfile", value) for value in P8_INVALID_PROFILE]


@pytest.mark.parametrize("name,value", P8_BAD_MODE_VALUES)
def test_p8_invalid_modes_never_read_or_written_or_defaulted(name, value):
    target = next(row[4] for row in P8_MODES if row[0] == name)
    assert not current_value_valid(name, value)
    assert current_params({name: value}) == {}
    assert not plan_check({name: value})["ok"]
    for targets, raw in (({name: value}, {name: target}), ({name: target}, {name: value})):
        with pytest.raises(ValueError):
            validate_targets({"Exposure2012": 1, **targets}, {"Exposure2012": 0, **raw})
        assert not plan_check(targets, raw)["ok"]


@pytest.mark.parametrize("name,value", [("ConvertToGrayscale", "True"),
                                        ("ConvertToGrayscale", "False"),
                                        ("LensProfileEnable", "0"),
                                        ("LensProfileEnable", "1"),
                                        ("AutoLateralCA", "0"), ("AutoLateralCA", "1")])
def test_p8_xmp_mode_lexemes_not_valid_requests_or_decoded_snapshot_values(name, value):
    assert name in current_params({name: value})
    assert not current_value_valid(name, value)
    with pytest.raises(ValueError):
        validate_targets({name: value}, {name: value})
    assert not plan_check({name: value})["ok"]


@pytest.mark.parametrize("profile", ["A", "x" * 200, 'Film & <Light> "A" \'B\'',
                                     "相机 胶片", "two  spaces", "a\u00a0b"])
def test_p8_profiles_preserve_original_text_without_xml_or_whitespace_repair(profile):
    assert current_params({"CameraProfile": profile}) == {"CameraProfile": profile}
    assert validate_targets({"CameraProfile": profile}, {"CameraProfile": "Old"}) == {
        "CameraProfile": profile}
    assert plan_check({"CameraProfile": profile})["ok"]


@pytest.mark.parametrize("dependent,mode,enabled,disabled", [
    ("GrayMixerRed", "ConvertToGrayscale", True, False),
    ("LensProfileDistortionScale", "LensProfileEnable", 1, 0),
    ("LensProfileVignettingScale", "LensProfileEnable", 1, 0),
])
def test_p8_dependency_advisories_use_requested_state_before_current(
    dependent, mode, enabled, disabled,
):
    targets = {dependent: 20}
    for raw in (None, {dependent: 0}, {dependent: 0, mode: disabled}):
        checked = plan_check(targets, raw)
        assert checked["ok"] and any(mode in message for message in checked["advisories"])
        assert "未开放" not in " ".join(checked["advisories"])
    for raw in (None, {dependent: 0, mode: disabled}):
        checked = plan_check({**targets, mode: enabled}, raw)
        assert checked["ok"] and not any(mode in message for message in checked["advisories"])
    raw = {dependent: 0, mode: enabled}
    assert not any(mode in message for message in plan_check(targets, raw)["advisories"])
    assert any(mode in message for message in plan_check(
        {**targets, mode: disabled}, raw)["advisories"])


def test_p8_all_types_batching_and_curve_confirmation_remain_64():
    targets = {name: low for name, low, _, _ in LUA_RANGES + A_RANGES + C_RANGES
               if name not in {"Temp", "Tint"}}
    targets.update(dict.fromkeys(P8_RELATIVE, 10))
    targets.update({row[0]: row[4] for row in P8_MODES})
    targets.update({name: B_LINEAR for name in B_NAMES})
    checked = plan_check(targets)
    assert checked["ok"] and checked["needs_batching"] and checked["max_plan_items"] == 64
    assert [len(batch) for batch in checked["batches"]] == [64, 55]
    assert [name for batch in checked["batches"] for name in batch] == list(targets)
    assert checked["requires_human_confirmation"] and len(checked["confirmation_reasons"]) == 4
    assert {item["kind"] for item in checked["valid"]} == {
        "scalar", "relative_wb", "boolean", "toggle", "string", "curve"}


@pytest.mark.parametrize("value", [*P8_INVALID_PROFILE, "Name\n", "Name\r", "Name\u2028"])
def test_p8_profile_schema_rejects_invalid_text_including_final_newline(value):
    from jsonschema import ValidationError, validate

    with pytest.raises(ValidationError):
        validate(value, MODE_PARAMETERS[3].target_schema())


@pytest.mark.parametrize("profile", ["A", "x" * 200, "相机 配置", 'A & <B> "C"', "a\u2028b"])
def test_p8_profile_schema_accepts_exact_valid_text(profile):
    from jsonschema import validate

    validate(profile, MODE_PARAMETERS[3].target_schema())
    assert plan_check({"CameraProfile": profile})["ok"]


def test_p8_strict_request_types_reject_int_and_str_subclasses():
    integer = type("Integer", (int,), {})(1)
    profile = type("Profile", (str,), {})("Adobe Color")
    for name, value in [(name, integer) for name in (*P8_RELATIVE, "LensProfileEnable",
                                                    "AutoLateralCA")
                        ] + [("CameraProfile", profile)]:
        assert not plan_check({name: value})["ok"]
        raw = {**dict.fromkeys(P8_RELATIVE, 0), name: "Adobe Neutral" if name == "CameraProfile"
               else 0}
        with pytest.raises(ValueError):
            validate_targets({name: value}, raw)
