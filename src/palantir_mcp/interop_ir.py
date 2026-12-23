"""Fail-closed compiler for canonical ``nt-recipe-ir-v1`` cross-engine recipes.

The compiler is a pure, read-only adapter. It emits Palantir absolute target
values, never executes them and never sets the curve confirmation flag. Native
operators without a calibrated Lightroom equivalent stay in an explicit
five-tier fidelity ledger instead of being clipped or silently discarded.
"""

from __future__ import annotations

import copy
import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path
from typing import Any

import jsonschema

from .params import MAX_PLAN_ITEMS, plan_check

SCHEMA_VERSION = "nt-recipe-ir-v1"
PLAN_SCHEMA_VERSION = "palantir-interop-plan-v1"
SCHEMA_PATH = Path(__file__).with_name("nt-recipe-ir-v1.schema.json")
RECIPE_IR_SCHEMA = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
FIDELITY_TIERS = frozenset(
    {
        "exact",
        "compiled_dcp",
        "parametric_approx",
        "baked_linear_dng",
        "unsupported_passthrough",
    }
)
RAW_FORMATS = frozenset({"raw", "dng"})
RGB_FORMATS = frozenset({"jpg", "tiff"})
ABSOLUTE_WB_FIELDS = frozenset({"camera_neutral", "cie_xy_dng", "cct_k", "duv"})
RELATIVE_WB_FIELDS = frozenset({"relative_temp_delta", "relative_tint_delta"})
FORBIDDEN_COLOR_GRADE_KEYS = frozenset(
    {
        "ColorGradeShadowHue",
        "ColorGradeShadowSat",
        "ColorGradeHighlightHue",
        "ColorGradeHighlightSat",
    }
)
CURVE_TARGETS = {
    "rgb": "ToneCurvePV2012",
    "red": "ToneCurvePV2012Red",
    "green": "ToneCurvePV2012Green",
    "blue": "ToneCurvePV2012Blue",
}
CURVE_DOMAIN_APPROXIMATION = "CURVE_DOMAIN_APPROXIMATED"
CURVE_DOMAIN_APPROXIMATION_NOTE = (
    "Explicit opt-in read-only preview: display-referred sRGB output anchors are "
    "decoded with the IEC 61966-2-1 EOTF; input anchors stay unchanged. This bounded "
    "monotone surrogate is not a color-managed or pixel-equivalent PV2012 conversion."
)


def _approximate_display_srgb_curve(points: list, path: str) -> list[float | int]:
    """Map only sRGB output anchors; let the authoritative curve contract validate."""

    mapped = []
    for x, y in points:
        normalized = y / 255
        linear = (
            normalized / 12.92
            if normalized <= 0.04045
            else ((normalized + 0.055) / 1.055) ** 2.4
        )
        mapped.extend((x, round(255 * linear, 6)))
    checked = plan_check({"ToneCurvePV2012": mapped})
    if not checked["ok"]:
        raise InteropError(
            "CURVE_APPROXIMATION_INVALID",
            path,
            "Approximate curve anchors do not satisfy the Palantir curve contract; "
            "refusing to reorder, clamp or repair the source",
            rejected=checked["rejected"],
        )
    return mapped


DIRECT_TONE_TARGETS = {
    "exposure_ev": "Exposure2012",
    "contrast": "Contrast2012",
    "whites": "Whites2012",
    "blacks": "Blacks2012",
}
LOCAL_TONE_TARGETS = {
    "highlights": "Highlights2012",
    "shadows": "Shadows2012",
    "clarity": "Clarity2012",
    "texture": "Texture",
    "dehaze": "Dehaze",
}
CALIBRATION_TARGETS = {
    "shadow_tint": "ShadowTint",
    "red_hue": "RedHue",
    "red_saturation": "RedSaturation",
    "green_hue": "GreenHue",
    "green_saturation": "GreenSaturation",
    "blue_hue": "BlueHue",
    "blue_saturation": "BlueSaturation",
}
GRADING_TARGETS = {
    "midtone_hue": "ColorGradeMidtoneHue",
    "midtone_saturation": "ColorGradeMidtoneSat",
    "midtone_luminance": "ColorGradeMidtoneLum",
    "shadow_luminance": "ColorGradeShadowLum",
    "highlight_luminance": "ColorGradeHighlightLum",
    "global_hue": "ColorGradeGlobalHue",
    "global_saturation": "ColorGradeGlobalSat",
    "global_luminance": "ColorGradeGlobalLum",
    "blending": "ColorGradeBlending",
    # Lightroom 15.4.1 cannot verify the four ColorGrade shadow/highlight
    # hue/sat keys. These are explicitly labelled split-toning surrogates.
    "shadow_hue": "SplitToningShadowHue",
    "shadow_saturation": "SplitToningShadowSaturation",
    "highlight_hue": "SplitToningHighlightHue",
    "highlight_saturation": "SplitToningHighlightSaturation",
    "balance": "SplitToningBalance",
}


def _hsl_targets() -> dict[str, str]:
    result: dict[str, str] = {}
    for color in ("Red", "Orange", "Yellow", "Green", "Aqua", "Blue", "Purple", "Magenta"):
        for suffix, prefix in (
            ("hue", "HueAdjustment"),
            ("saturation", "SaturationAdjustment"),
            ("luminance", "LuminanceAdjustment"),
        ):
            result[f"{color.lower()}_{suffix}"] = f"{prefix}{color}"
            result[f"{prefix}{color}"] = f"{prefix}{color}"
    return result


HSL_TARGETS = _hsl_targets()
CALIBRATION_TARGETS.update({name: name for name in tuple(CALIBRATION_TARGETS.values())})
GRADING_TARGETS.update({name: name for name in tuple(GRADING_TARGETS.values())})


class InteropError(ValueError):
    """A structured compilation failure; no partial target plan is returned."""

    def __init__(self, code: str, path: str, message: str, **detail: Any) -> None:
        super().__init__(message)
        self.code = code
        self.path = path
        self.message = message
        self.detail = detail

    def as_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "path": self.path,
            "message": self.message,
            "detail": copy.deepcopy(self.detail),
        }


@dataclass(frozen=True)
class WBCalibration:
    """Camera DNG XYZ->camera matrices and a declared local Duv/Tint slope.

    Color matrices follow the DNG convention. One matrix gives a single-
    illuminant approximation; two are inverse-interpolated in reciprocal CCT.
    ``tint_per_duv`` is deliberately mandatory for non-zero Duv because there
    is no universal camera-independent Lightroom Tint conversion constant.
    """

    color_matrix_1: tuple[float, ...] | list[float]
    color_matrix_2: tuple[float, ...] | list[float] | None = None
    illuminant_temp_1: float = 2856.0
    illuminant_temp_2: float = 6504.0
    tint_per_duv: float | None = None

    def __post_init__(self) -> None:
        _matrix(self.color_matrix_1, "calibration.color_matrix_1")
        if self.color_matrix_2 is not None:
            _matrix(self.color_matrix_2, "calibration.color_matrix_2")
        if not (
            0 < self.illuminant_temp_1 < self.illuminant_temp_2
            and math.isfinite(self.illuminant_temp_2)
        ):
            raise InteropError(
                "WB_CALIBRATION_INVALID",
                "calibration.illuminant_temp",
                "DNG illuminant temperatures must be finite and strictly increasing",
            )
        if self.tint_per_duv is not None and (
            not math.isfinite(self.tint_per_duv) or self.tint_per_duv <= 0
        ):
            raise InteropError(
                "WB_CALIBRATION_INVALID",
                "calibration.tint_per_duv",
                "tint_per_duv must be a finite positive calibration slope",
            )


def _matrix(values: tuple[float, ...] | list[float], path: str) -> tuple[float, ...]:
    if (
        not isinstance(values, (tuple, list))
        or len(values) != 9
        or not all(type(value) in (int, float) and math.isfinite(value) for value in values)
    ):
        raise InteropError(
            "WB_CALIBRATION_INVALID", path, "A DNG color matrix must contain nine finite numbers"
        )
    return tuple(float(value) for value in values)


def _inverse_matrix(values: tuple[float, ...] | list[float], path: str) -> tuple[float, ...]:
    m = _matrix(values, path)
    a, b, c, d, e, f, g, h, i = m
    cofactors = (
        e * i - f * h,
        c * h - b * i,
        b * f - c * e,
        f * g - d * i,
        a * i - c * g,
        c * d - a * f,
        d * h - e * g,
        b * g - a * h,
        a * e - b * d,
    )
    determinant = a * cofactors[0] + b * cofactors[3] + c * cofactors[6]
    if abs(determinant) < 1e-12:
        raise InteropError("WB_CALIBRATION_INVALID", path, "DNG color matrix is singular")
    return tuple(value / determinant for value in cofactors)


def _mat_vec(matrix: tuple[float, ...], vector: tuple[float, float, float]) -> tuple[float, ...]:
    return tuple(sum(matrix[row * 3 + col] * vector[col] for col in range(3)) for row in range(3))


def _xy_from_xyz(xyz: tuple[float, ...], path: str) -> tuple[float, float]:
    if not all(math.isfinite(value) and value > 0 for value in xyz):
        raise InteropError(
            "WB_NEUTRAL_NOT_PHYSICAL", path, "Camera neutral did not produce positive finite XYZ"
        )
    total = sum(xyz)
    return xyz[0] / total, xyz[1] / total


def _planckian_xy(cct: float, path: str) -> tuple[float, float]:
    if not 1667.0 <= cct <= 25000.0:
        raise InteropError(
            "WB_CHROMATICITY_APPROXIMATION_RANGE",
            path,
            "Planckian chromaticity approximation supports 1667..25000 K",
            cct_k=cct,
        )
    if cct <= 4000.0:
        x = -0.2661239e9 / cct**3 - 0.2343580e6 / cct**2 + 0.8776956e3 / cct + 0.179910
        if cct <= 2222.0:
            y = -1.1063814 * x**3 - 1.34811020 * x**2 + 2.18555832 * x - 0.20219683
        else:
            y = -0.9549476 * x**3 - 1.37418593 * x**2 + 2.09137015 * x - 0.16748867
    else:
        x = -3.0258469e9 / cct**3 + 2.1070379e6 / cct**2 + 0.2226347e3 / cct + 0.240390
        y = 3.0817580 * x**3 - 5.87338670 * x**2 + 3.75112997 * x - 0.37001483
    return x, y


def _uv_1960(x: float, y: float) -> tuple[float, float]:
    denominator = -2.0 * x + 12.0 * y + 3.0
    return 4.0 * x / denominator, 6.0 * y / denominator


def xy_to_cct_duv(
    x: float, y: float, *, path: str = "semantic.white_balance"
) -> tuple[float, float]:
    """Approximate CIE 1931 xy -> CCT/Duv, explicitly a parametric operation."""

    if not (math.isfinite(x) and math.isfinite(y) and 0 < x < 1 and 0 < y < 1 and x + y < 1):
        raise InteropError(
            "WB_CHROMATICITY_INVALID", path, "CIE xy must be a physical finite xyY chromaticity"
        )
    n = (x - 0.3320) / (0.1858 - y)
    cct = 449.0 * n**3 + 3525.0 * n**2 + 6823.3 * n + 5520.33
    if not math.isfinite(cct) or not 1500.0 <= cct <= 50000.0:
        raise InteropError(
            "WB_CCT_OUT_OF_RANGE", path, "Computed CCT is outside 1500..50000 K", cct_k=cct
        )
    bx, by = _planckian_xy(cct, path)
    u, v = _uv_1960(x, y)
    bu, bv = _uv_1960(bx, by)
    distance = math.hypot(u - bu, v - bv)
    return cct, math.copysign(distance, v - bv)


def _neutral_to_xy(
    neutral: tuple[float, float, float], calibration: WBCalibration
) -> tuple[float, float]:
    path = "semantic.white_balance.camera_neutral"
    green = neutral[1]
    normalized = tuple(value / green for value in neutral)
    if calibration.color_matrix_2 is None:
        inverse = _inverse_matrix(calibration.color_matrix_1, "calibration.color_matrix_1")
        return _xy_from_xyz(_mat_vec(inverse, normalized), path)

    cct = 6504.0
    xy = (0.0, 0.0)
    for _ in range(40):
        span = 1.0 / calibration.illuminant_temp_1 - 1.0 / calibration.illuminant_temp_2
        weight = (1.0 / calibration.illuminant_temp_1 - 1.0 / cct) / span
        # DNG dual-illuminant inversion may extrapolate (for example 2500 K
        # below StdA). Keep that honest parametric approximation; never clamp
        # the physical CCT or the interpolation weight silently.
        first = _matrix(calibration.color_matrix_1, "calibration.color_matrix_1")
        second = _matrix(calibration.color_matrix_2, "calibration.color_matrix_2")
        mixed = tuple((1.0 - weight) * a + weight * b for a, b in zip(first, second, strict=True))
        xy = _xy_from_xyz(_mat_vec(_inverse_matrix(mixed, "calibration.mixed"), normalized), path)
        updated, _ = xy_to_cct_duv(*xy, path=path)
        if abs(updated - cct) <= 1e-7:
            cct = updated
            break
        cct = updated
    else:
        raise InteropError(
            "WB_DUAL_ILLUMINANT_NOT_CONVERGED",
            path,
            "Dual-illuminant neutral inversion did not converge",
        )
    return xy


def _strict_finite_tree(value: Any, path: str = "$") -> None:
    if type(value) is float and not math.isfinite(value):
        raise InteropError("NON_FINITE_NUMBER", path, "IR numbers must be finite")
    if isinstance(value, Mapping):
        for key, child in value.items():
            _strict_finite_tree(child, f"{path}.{key}")
    elif isinstance(value, list):
        for index, child in enumerate(value):
            _strict_finite_tree(child, f"{path}[{index}]")


def _json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise InteropError("DUPLICATE_JSON_KEY", "$", f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def parse_ir(payload: Mapping[str, Any] | str | bytes) -> dict[str, Any]:
    """Parse JSON or detach a mapping, rejecting duplicate keys and non-finite values."""

    if isinstance(payload, (str, bytes)):
        try:
            value = json.loads(payload, object_pairs_hook=_json_object)
        except InteropError:
            raise
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise InteropError("IR_INVALID_JSON", "$", f"Invalid recipe JSON: {exc}") from exc
    elif isinstance(payload, Mapping):
        value = copy.deepcopy(dict(payload))
    else:
        raise InteropError("IR_NOT_OBJECT", "$", "Recipe IR must be a JSON object")
    if not isinstance(value, dict):
        raise InteropError("IR_NOT_OBJECT", "$", "Recipe IR top level must be an object")
    _strict_finite_tree(value)
    return value


def validate_ir(
    payload: Mapping[str, Any] | str | bytes, *, schema_path: Path = SCHEMA_PATH
) -> dict:
    recipe = parse_ir(payload)
    try:
        schema = (
            RECIPE_IR_SCHEMA
            if schema_path == SCHEMA_PATH
            else json.loads(schema_path.read_text(encoding="utf-8"))
        )
    except (OSError, json.JSONDecodeError) as exc:
        raise InteropError("IR_SCHEMA_UNAVAILABLE", "$", f"Cannot load IR schema: {exc}") from exc
    validator = jsonschema.Draft202012Validator(schema)
    errors = sorted(validator.iter_errors(recipe), key=lambda error: list(error.absolute_path))
    if errors:
        error = errors[0]
        path = "$" + "".join(
            f"[{part}]" if isinstance(part, int) else f".{part}" for part in error.absolute_path
        )
        raise InteropError(
            "IR_SCHEMA_VALIDATION_FAILED",
            path,
            error.message,
            validator=error.validator,
        )
    return recipe


class _Compiler:
    def __init__(
        self,
        recipe: dict,
        calibration: WBCalibration | None,
        allow_approximate_curve_domain: bool,
    ) -> None:
        self.recipe = recipe
        self.calibration = calibration
        self.allow_approximate_curve_domain = allow_approximate_curve_domain
        self.edits: dict[str, Any] = {}
        self.origins: dict[str, str] = {}
        self.ledger: list[dict[str, Any]] = copy.deepcopy(recipe["fidelity_ledger"])
        self.degradations: list[dict[str, Any]] = []
        self.conflicts: list[dict[str, Any]] = []
        self.source_format = recipe.get("source_context", {}).get("source_format")
        if self.source_format not in RAW_FORMATS | RGB_FORMATS:
            raise InteropError(
                "SOURCE_FORMAT_REQUIRED",
                "$.source_context.source_format",
                "Compilation requires raw/dng or jpg/tiff source_format for WB isolation",
            )

    def put(self, name: str, value: Any, path: str, tier: str = "exact", note: str = "") -> None:
        if tier not in FIDELITY_TIERS:
            raise AssertionError(f"Unknown fidelity tier: {tier}")
        if name == "ShadowTint" and self.source_format not in RAW_FORMATS:
            self.unsupported(
                path, "SHADOW_TINT_RAW_ONLY", "ShadowTint is not executable on RGB sources"
            )
            return
        if name in self.edits:
            if self.edits[name] != value:
                raise InteropError(
                    "TARGET_CONFLICT",
                    path,
                    f"Multiple semantic operators map to different {name} targets",
                    existing=self.edits[name],
                    requested=value,
                    existing_path=self.origins[name],
                )
            self.conflicts.append(
                {
                    "code": "IDENTICAL_TARGET_DEDUPLICATED",
                    "path": path,
                    "target": name,
                    "existing_path": self.origins[name],
                    "action": "kept_one_identical_target",
                }
            )
            return
        self.edits[name] = value
        self.origins[name] = path
        entry: dict[str, Any] = {"op": path, "tier": tier, "surrogate": name}
        if note:
            entry["note"] = note
        self.ledger.append(entry)

    def unsupported(self, path: str, code: str, note: str) -> None:
        self.ledger.append(
            {
                "op": path,
                "tier": "unsupported_passthrough",
                "surrogate": "passthrough",
                "note": f"{code}: {note}",
            }
        )
        self.degradations.append(
            {
                "code": code,
                "path": path,
                "tier": "unsupported_passthrough",
                "action": "preserved_without_emitting_a_target",
                "note": note,
            }
        )

    def approximate(self, path: str, code: str, note: str, surrogate: str) -> None:
        self.ledger.append(
            {
                "op": path,
                "tier": "parametric_approx",
                "surrogate": surrogate,
                "note": f"{code}: {note}",
            }
        )
        self.degradations.append(
            {
                "code": code,
                "path": path,
                "tier": "parametric_approx",
                "surrogate": surrogate,
                "note": note,
            }
        )

    def compile_color_base(self) -> None:
        base = self.recipe["semantic"].get("color_base")
        if not base:
            return
        path = "$.semantic.color_base"
        kind = base.get("kind")
        if not kind:
            raise InteropError(
                "COLOR_BASE_KIND_REQUIRED", path, "color_base.kind is required when present"
            )
        policy = base.get("hue_path_policy", "acr_max_min_mid")
        if policy != "acr_max_min_mid":
            self.unsupported(
                f"{path}.hue_path_policy",
                "HUE_PATH_NOT_LIGHTROOM",
                f"No verified Palantir mapping for {policy}",
            )
        profile = base.get("profile_id")
        if kind in {"adobe_standard", "dcp_dual_illuminant", "enhanced_xmp_profile"}:
            if not profile:
                raise InteropError("PROFILE_ID_REQUIRED", path, f"{kind} requires profile_id")
            tier = "exact" if kind == "adobe_standard" else "compiled_dcp"
            if kind == "dcp_dual_illuminant":
                digest = base.get("dcp_sha256", "")
                if not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
                    raise InteropError(
                        "DCP_DIGEST_REQUIRED", path, "Dual-illuminant DCP requires a SHA-256 digest"
                    )
            self.put("CameraProfile", profile, f"{path}.profile_id", tier)
        else:
            self.unsupported(
                path,
                "NIKON_COLOR_BASE_NOT_COMPILED",
                "Nikon PC/NP3 requires an upstream compiled DCP; no slider impersonation",
            )

    def _wb_tint(self, duv: float) -> float:
        if abs(duv) <= 1e-12:
            return 0.0
        if self.calibration is None or self.calibration.tint_per_duv is None:
            raise InteropError(
                "WB_TINT_CALIBRATION_REQUIRED",
                "$.semantic.white_balance.duv",
                (
                    "Non-zero Duv requires WBCalibration.tint_per_duv; "
                    "no universal Tint constant exists"
                ),
            )
        # Positive Duv is green; correction is negative (magenta) Lightroom Tint.
        return -duv * self.calibration.tint_per_duv

    def _wb_compensation(
        self, wb: dict, neutral: tuple[float, float, float] | None
    ) -> tuple[float, str]:
        supplied = wb.get("exposure_compensation_from_wb_ev")
        path = "$.semantic.white_balance.exposure_compensation_from_wb_ev"
        if neutral is not None and neutral[1] != 1.0:
            derived = math.log2(neutral[1])
            if supplied is not None and not math.isclose(supplied, derived, abs_tol=1e-6):
                raise InteropError(
                    "WB_GREEN_GAIN_CONFLICT",
                    path,
                    "Supplied WB exposure compensation disagrees with log2(camera_neutral[1])",
                    supplied_ev=supplied,
                    derived_ev=derived,
                )
            compensation, source = derived, "log2(camera_neutral[1])"
        elif supplied is not None:
            compensation, source = float(supplied), "explicit IR exposure_compensation_from_wb_ev"
        else:
            return 0.0, "normalized neutral or absent compensation"
        if not -3.0 <= compensation <= 3.0:
            raise InteropError(
                "WB_EXPOSURE_COMPENSATION_OUT_OF_RANGE",
                path,
                "Physical WB green-gain compensation exceeds the IR -3..3 EV contract",
                compensation_ev=compensation,
            )
        return compensation, source

    def compile_white_balance(self) -> tuple[dict[str, Any], float, str]:
        wb = self.recipe["semantic"]["white_balance"]
        mode = wb["mode"]
        path = "$.semantic.white_balance"
        allowed = {
            "as_shot": {"mode", "exposure_compensation_from_wb_ev"},
            "camera_neutral": {
                "mode", "camera_neutral", "cct_k", "duv", "exposure_compensation_from_wb_ev",
            },
            "cie_xy": {
                "mode",
                "cie_xy_dng",
                "cct_k",
                "duv",
                "exposure_compensation_from_wb_ev",
            },
            "relative_rgb": {
                "mode",
                "relative_temp_delta",
                "relative_tint_delta",
                "exposure_compensation_from_wb_ev",
            },
        }[mode]
        extras = sorted(set(wb) - allowed)
        if extras:
            raise InteropError(
                "WB_MODE_FIELD_CONFLICT",
                path,
                "Fields do not belong to the selected WB mode",
                fields=extras,
            )
        if self.source_format in RGB_FORMATS and mode in {"camera_neutral", "cie_xy"}:
            raise InteropError(
                "ABSOLUTE_WB_ON_RGB",
                path,
                (
                    "JPG/RGB recipes must use relative_rgb; absolute Kelvin is never "
                    "disguised as relative WB"
                ),
            )
        if self.source_format in RAW_FORMATS and mode == "relative_rgb":
            raise InteropError(
                "RELATIVE_WB_ON_RAW",
                path,
                "RAW recipes must use as_shot/camera_neutral/cie_xy absolute physical WB",
            )

        info: dict[str, Any] = {
            "mode": mode,
            "source_format": self.source_format,
            "path": "absolute_raw" if self.source_format in RAW_FORMATS else "relative_rgb",
            "status": "compiled",
        }
        if mode == "relative_rgb":
            if wb.get("exposure_compensation_from_wb_ev", 0.0) != 0.0:
                raise InteropError(
                    "WB_COMPENSATION_REQUIRES_PHYSICAL_RAW",
                    path,
                    "Relative RGB slider edits cannot carry a physical RAW green-gain compensation",
                )
            return info, 0.0, "not_applicable"
        neutral = tuple(wb["camera_neutral"]) if mode == "camera_neutral" else None
        compensation, gain_source = self._wb_compensation(wb, neutral)
        info["exposure_compensation_source"] = gain_source
        if mode == "as_shot":
            self.ledger.append(
                {"op": path, "tier": "exact", "note": "No absolute WB target emitted"}
            )
            return info, compensation, gain_source

        if mode == "camera_neutral":
            info["camera_neutral"] = list(neutral)
            info["normalized_camera_neutral"] = [value / neutral[1] for value in neutral]
            if "cct_k" in wb:
                # NT producers may carry explicit physical CCT/Duv beside the normalized
                # neutral. Use those fields directly instead of a second approximate inversion.
                cct = float(wb["cct_k"])
                duv = float(wb.get("duv", 0.0))
                tier = "exact" if duv == 0.0 else "parametric_approx"
                info["cct_source"] = "declared_cct_duv_with_camera_neutral"
            elif self.calibration is None:
                self.unsupported(
                    path,
                    "WB_CALIBRATION_REQUIRED",
                    (
                        "AsShotNeutral was preserved; camera DNG matrices are required for "
                        "Temp/Tint inversion"
                    ),
                )
                info["status"] = "unsupported_passthrough"
                return info, 0.0, gain_source
            else:
                xy = _neutral_to_xy(neutral, self.calibration)
                cct, duv = xy_to_cct_duv(*xy, path=path)
                tier = "parametric_approx"
                info["cct_source"] = "camera_neutral_matrix_inversion"
        else:
            if ("cie_xy_dng" in wb) == ("cct_k" in wb):
                raise InteropError(
                    "WB_CHROMATICITY_SOURCE_AMBIGUOUS",
                    path,
                    "cie_xy requires exactly one of cie_xy_dng or cct_k",
                )
            if "cct_k" in wb:
                cct = float(wb["cct_k"])
                duv = float(wb.get("duv", 0.0))
                tier = "exact" if duv == 0.0 else "parametric_approx"
            else:
                xy = tuple(wb["cie_xy_dng"])
                cct, duv = xy_to_cct_duv(*xy, path=path)
                tier = "parametric_approx"
        try:
            tint = self._wb_tint(duv)
        except InteropError as exc:
            if exc.code != "WB_TINT_CALIBRATION_REQUIRED":
                raise
            self.unsupported(path, exc.code, exc.message)
            info["status"] = "unsupported_passthrough"
            return info, 0.0, gain_source
        if not 2000.0 <= cct <= 50000.0:
            raise InteropError(
                "LR_TEMP_OUT_OF_RANGE",
                path,
                "Computed absolute temperature is outside Palantir 2000..50000 K; refusing to clip",
                cct_k=cct,
            )
        if not -150.0 <= tint <= 150.0:
            raise InteropError(
                "LR_TINT_OUT_OF_RANGE",
                path,
                "Computed Tint is outside Palantir -150..150; refusing to clip",
                tint=tint,
            )
        temp_target = int(Decimal(str(cct)).quantize(Decimal("1"), rounding=ROUND_HALF_EVEN))
        tint_target = int(Decimal(str(tint)).quantize(Decimal("1"), rounding=ROUND_HALF_EVEN))
        if temp_target != cct:
            self.approximate(
                path,
                "WB_TEMP_QUANTIZED",
                f"Physical CCT {cct} K quantized to {temp_target} K",
                "Temp",
            )
        if tint_target != tint:
            self.approximate(
                path,
                "WB_TINT_QUANTIZED",
                f"Physical Tint {tint} quantized to {tint_target}",
                "Tint",
            )
        self.put("Temp", temp_target, path, tier, "Physical RAW WB; no relative Kelvin conversion")
        self.put("Tint", tint_target, path, tier, "Paired absolute RAW WB target")
        info.update(
            computed_cct_k=cct,
            computed_duv=duv,
            temp_target=temp_target,
            tint_target=tint_target,
        )
        return info, compensation, gain_source

    def compile_relative_white_balance(self, current: Mapping[str, Any] | None, info: dict) -> None:
        wb = self.recipe["semantic"]["white_balance"]
        if wb["mode"] != "relative_rgb":
            return
        path = "$.semantic.white_balance"
        if current is None:
            raise InteropError(
                "RELATIVE_WB_CURRENT_REQUIRED",
                path,
                "IR deltas require both current IncrementalTemperature/IncrementalTint values",
            )
        targets = {}
        for name, delta_name in (
            ("IncrementalTemperature", "relative_temp_delta"),
            ("IncrementalTint", "relative_tint_delta"),
        ):
            baseline = current.get(name)
            if type(baseline) not in (int, float) or not math.isfinite(baseline):
                raise InteropError(
                    "RELATIVE_WB_CURRENT_INVALID", path, f"Current {name} must be a finite number"
                )
            target = baseline + wb.get(delta_name, 0)
            if not math.isfinite(target) or target != math.floor(target):
                raise InteropError(
                    "RELATIVE_WB_TARGET_NOT_INTEGER",
                    path,
                    f"Relative {name} target is not an integer; refusing to round",
                    current=baseline,
                    delta=wb.get(delta_name, 0),
                    target=target,
                )
            targets[name] = int(target)
        for name, target in targets.items():
            self.put(
                name, target, path, "exact", "IR delta plus declared current target; not Kelvin"
            )
        info.update(current_relative_wb=dict(current), relative_targets=targets)

    def apply_wb_exposure(self, compensation: float, source: str, info: dict) -> None:
        if info["mode"] == "relative_rgb" or info["status"] != "compiled":
            info["exposure_compensation_applied_ev"] = 0.0
            return
        tone = self.recipe["semantic"]["tone_linear"]
        base = tone.get("exposure_ev", 0.0)
        physical_green_gain = 2.0**compensation
        quantized = Decimal(str(compensation)).quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)
        if quantized != Decimal(str(compensation)):
            self.approximate(
                "$.semantic.white_balance.exposure_compensation_from_wb_ev",
                "WB_EXPOSURE_COMPENSATION_QUANTIZED",
                f"{compensation} EV quantized to {float(quantized)} EV for Exposure2012 step 0.01",
                "Exposure2012",
            )
        total = Decimal(str(base)) + quantized
        if not Decimal(-5) <= total <= Decimal(5):
            raise InteropError(
                "COMBINED_EXPOSURE_OUT_OF_RANGE",
                "$.semantic.tone_linear.exposure_ev",
                "Tone exposure plus physical WB compensation exceeds -5..5 EV; refusing to clip",
                base_ev=base,
                wb_compensation_ev=float(quantized),
                total_ev=float(total),
            )
        if compensation != 0.0 or "exposure_ev" in tone:
            path = "$.semantic.white_balance.exposure_compensation_from_wb_ev"
            if "Exposure2012" in self.edits:
                # compile_tone already emitted the base value. Replace it with
                # the explicitly accounted sum rather than treating the two
                # semantic contributions as an ambiguous target collision.
                if self.origins["Exposure2012"] != "$.semantic.tone_linear.exposure_ev":
                    raise InteropError(
                        "TARGET_CONFLICT",
                        path,
                        "Unexpected Exposure2012 producer before WB compensation",
                    )
                self.edits["Exposure2012"] = float(total)
                self.ledger.append(
                    {
                        "op": path,
                        "tier": "exact",
                        "surrogate": "Exposure2012",
                        "note": (
                            f"Explicitly combined with tone exposure; green gain source: {source}"
                        ),
                    }
                )
            else:
                self.put(
                    "Exposure2012",
                    float(total),
                    path,
                    "exact",
                    (f"Explicitly combined with tone exposure; green gain source: {source}"),
                )
        info.update(
            physical_green_gain=physical_green_gain,
            exposure_compensation_requested_ev=compensation,
            exposure_compensation_applied_ev=float(quantized),
            exposure_ev_before_wb=base,
            exposure_ev_after_wb=float(total),
        )

    def compile_tone(self) -> None:
        tone = self.recipe["semantic"]["tone_linear"]
        path = "$.semantic.tone_linear"
        for source, target in DIRECT_TONE_TARGETS.items():
            if source in tone:
                self.put(target, tone[source], f"{path}.{source}")
        if "baseline_exposure_ev" in tone:
            self.unsupported(
                f"{path}.baseline_exposure_ev",
                "BASELINE_EXPOSURE_NOT_WRITABLE",
                "BaselineExposure is not added to Exposure2012 or otherwise guessed",
            )
        curves = tone.get("curves", {})
        domain = tone.get("tone_curve_domain", "acr_pv2012_rgb_tone")
        for channel, points in curves.items():
            curve_path = f"{path}.curves.{channel}"
            if domain != "acr_pv2012_rgb_tone":
                if domain == "display_srgb_gamma" and self.allow_approximate_curve_domain:
                    flat = _approximate_display_srgb_curve(points, curve_path)
                    target = CURVE_TARGETS[channel]
                    self.put(
                        target,
                        flat,
                        curve_path,
                        "parametric_approx",
                        CURVE_DOMAIN_APPROXIMATION_NOTE,
                    )
                    self.degradations.append(
                        {
                            "code": CURVE_DOMAIN_APPROXIMATION,
                            "path": curve_path,
                            "tier": "parametric_approx",
                            "surrogate": target,
                            "action": "emitted_read_only_approximate_preview",
                            "source_domain": domain,
                            "target_domain": "acr_pv2012_rgb_tone",
                            "note": CURVE_DOMAIN_APPROXIMATION_NOTE,
                        }
                    )
                    continue
                self.unsupported(
                    curve_path,
                    "CURVE_DOMAIN_NOT_ACR_PV2012",
                    f"{domain} points are not relabelled as ACR PV2012 RGB",
                )
                continue
            flat = [coordinate for point in points for coordinate in point]
            self.put(CURVE_TARGETS[channel], flat, curve_path)

    def compile_spatial(self) -> None:
        spatial = self.recipe["semantic"].get("spatial_tone", {})
        path = "$.semantic.spatial_tone"
        local = spatial.get("local_laplacian", {})
        for source, target in LOCAL_TONE_TARGETS.items():
            if source in local:
                self.put(
                    target,
                    local[source],
                    f"{path}.local_laplacian.{source}",
                    "parametric_approx",
                    "Same-range parametric surrogate; not pixel-equivalent spatial conversion",
                )
        adl = spatial.get("active_d_lighting")
        if adl is not None:
            if adl.get("mode") == "off" or adl.get("strength") == 0:
                self.ledger.append(
                    {"op": f"{path}.active_d_lighting", "tier": "exact", "note": "Disabled/no-op"}
                )
            else:
                policy = adl.get("export_policy", "unspecified")
                self.unsupported(
                    f"{path}.active_d_lighting",
                    "ACTIVE_D_LIGHTING_SPATIAL",
                    (
                        f"No calibrated spatial proxy or baked DNG supplied "
                        f"(requested policy: {policy}); "
                        "no Shadows/Highlights clipping or invented mapping"
                    ),
                )
        nx = spatial.get("nx_display_adjust")
        if nx is not None:
            if all(value == 0 for value in nx.values()):
                self.ledger.append(
                    {"op": f"{path}.nx_display_adjust", "tier": "exact", "note": "All-zero/no-op"}
                )
            else:
                self.unsupported(
                    f"{path}.nx_display_adjust",
                    "NX_DISPLAY_REFERRED_OPERATORS",
                    (
                        "Display-referred NX controls are not relabelled as Lightroom "
                        "scene/local controls"
                    ),
                )

    def compile_color(self) -> None:
        color = self.recipe["semantic"].get("color_manifold", {})
        path = "$.semantic.color_manifold"
        for source, target in (("vibrance", "Vibrance"), ("saturation", "Saturation")):
            if source in color:
                self.put(target, color[source], f"{path}.{source}")
        for key, value in color.get("calibration_primaries", {}).items():
            target = CALIBRATION_TARGETS.get(key)
            if target is None:
                self.unsupported(
                    f"{path}.calibration_primaries.{key}",
                    "UNKNOWN_CALIBRATION_KEY",
                    "No canonical calibration primary mapping",
                )
            else:
                self.put(target, value, f"{path}.calibration_primaries.{key}")
        for key, value in color.get("hsl_8band", {}).items():
            target = HSL_TARGETS.get(key)
            if target is None:
                self.unsupported(
                    f"{path}.hsl_8band.{key}",
                    "UNKNOWN_HSL_KEY",
                    "Expected an explicit 8-band hue/saturation/luminance key",
                )
            else:
                self.put(target, value, f"{path}.hsl_8band.{key}")
        if "point_colors" in color:
            self.unsupported(
                f"{path}.point_colors",
                "POINT_COLORS_NOT_WRITABLE",
                "Look/PointColors remains opaque passthrough and is never flattened to HSL",
            )
        for key, value in color.get("color_grading_3way", {}).items():
            if key in FORBIDDEN_COLOR_GRADE_KEYS:
                raise InteropError(
                    "FORBIDDEN_COLOR_GRADE_KEY",
                    f"{path}.color_grading_3way.{key}",
                    f"{key} remains blocked; use an explicitly labelled split-toning surrogate",
                )
            target = GRADING_TARGETS.get(key)
            if target is None:
                self.unsupported(
                    f"{path}.color_grading_3way.{key}",
                    "UNKNOWN_COLOR_GRADING_KEY",
                    "No verified Palantir color grading target",
                )
                continue
            tier = "parametric_approx" if target.startswith("SplitToning") else "exact"
            self.put(target, value, f"{path}.color_grading_3way.{key}", tier)

    def compile_opaque_sections(self) -> None:
        semantic = self.recipe["semantic"]
        for section in ("geometry", "vcrt_output"):
            if section in semantic:
                self.unsupported(
                    f"$.semantic.{section}",
                    f"{section.upper()}_NOT_WRITABLE",
                    (
                        "Section is preserved for another host; no unrelated Palantir "
                        "parameter is substituted"
                    ),
                )

    def finish(self, wb_info: dict) -> dict[str, Any]:
        if len(self.edits) > MAX_PLAN_ITEMS:
            raise InteropError(
                "MAX_PLAN_ITEMS_EXCEEDED",
                "$.semantic",
                (
                    f"Compiled {len(self.edits)} targets; one Palantir plan permits "
                    f"at most {MAX_PLAN_ITEMS}"
                ),
                count=len(self.edits),
                limit=MAX_PLAN_ITEMS,
            )
        checked = plan_check(self.edits)
        if self.edits and not checked["ok"]:
            raise InteropError(
                "PALANTIR_TARGET_REJECTED",
                "$.semantic",
                "Compiled targets failed the authoritative Palantir static contract",
                rejected=checked["rejected"],
            )
        handoff = list(self.recipe.get("handoff_guide", []))
        handoff.extend(f"{item['code']}: {item['path']}" for item in self.degradations)
        approximate_curve_paths = [
            item["path"]
            for item in self.degradations
            if item["code"] == CURVE_DOMAIN_APPROXIMATION
        ]
        confirmation_reasons = list(checked["confirmation_reasons"])
        if approximate_curve_paths:
            warning = (
                f"{CURVE_DOMAIN_APPROXIMATION}: human review is mandatory for "
                f"{', '.join(approximate_curve_paths)}; {CURVE_DOMAIN_APPROXIMATION_NOTE}"
            )
            confirmation_reasons.append(warning)
            handoff.append(warning)
        return {
            "schema_version": PLAN_SCHEMA_VERSION,
            "source_schema_version": SCHEMA_VERSION,
            "pipeline_mode": self.recipe["pipeline_mode"],
            "source_format": self.source_format,
            "edits": self.edits,
            "fidelity_ledger": self.ledger,
            "conflicts": self.conflicts,
            "degradations": self.degradations,
            "complete": not self.degradations and not self.conflicts,
            "white_balance": wb_info,
            "passthrough": copy.deepcopy(self.recipe.get("passthrough", {})),
            "handoff_guide": handoff,
            "requires_human_confirmation": (
                checked["requires_human_confirmation"] or bool(approximate_curve_paths)
            ),
            "confirmation_reasons": confirmation_reasons,
            "max_plan_items": MAX_PLAN_ITEMS,
            "read_only": True,
            "writes_performed": False,
            "advisories": checked["advisories"],
        }


def compile_ir(
    payload: Mapping[str, Any] | str | bytes,
    *,
    current_relative_wb: Mapping[str, Any] | None = None,
    calibration: WBCalibration | None = None,
    allow_approximate_curve_domain: bool = False,
    schema_path: Path = SCHEMA_PATH,
) -> dict[str, Any]:
    """Compile one recipe into an unexecuted, statically validated Palantir plan."""

    if type(allow_approximate_curve_domain) is not bool:
        raise InteropError(
            "CURVE_DOMAIN_OPT_IN_NOT_BOOLEAN",
            "$.allow_approximate_curve_domain",
            "allow_approximate_curve_domain must be a boolean; omission means false",
        )
    recipe = validate_ir(payload, schema_path=schema_path)
    compiler = _Compiler(recipe, calibration, allow_approximate_curve_domain)
    compiler.compile_color_base()
    wb_info, compensation, gain_source = compiler.compile_white_balance()
    compiler.compile_relative_white_balance(current_relative_wb, wb_info)
    compiler.compile_tone()
    compiler.apply_wb_exposure(compensation, gain_source, wb_info)
    compiler.compile_spatial()
    compiler.compile_color()
    compiler.compile_opaque_sections()
    return compiler.finish(wb_info)


def export_ir(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """Decompile Lightroom/XMP settings in memory; implemented in the reverse adapter."""

    from .interop_export import export_ir as _export_ir

    return _export_ir(*args, **kwargs)
