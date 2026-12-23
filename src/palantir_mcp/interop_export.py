"""Pure in-memory Lightroom/XMP to ``nt-recipe-ir-v1`` reverse adapter."""

from __future__ import annotations

import copy
import json
import math
from collections.abc import Mapping
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path
from typing import Any

import jsonschema

from .interop_ir import (
    CALIBRATION_TARGETS,
    CURVE_TARGETS,
    DIRECT_TONE_TARGETS,
    FORBIDDEN_COLOR_GRADE_KEYS,
    HSL_TARGETS,
    LOCAL_TONE_TARGETS,
    RAW_FORMATS,
    RECIPE_IR_SCHEMA,
    RGB_FORMATS,
    SCHEMA_VERSION,
    InteropError,
    WBCalibration,
    _json_object,
    _neutral_to_xy,
    _strict_finite_tree,
    xy_to_cct_duv,
)
from .params import DEVELOP_NUMBER
from .xmp import RDF, develop_params, parse_xmp

EXPORT_SCHEMA_VERSION = "palantir-interop-export-v1"
NT = "https://miril.local/ns/nt/1.0/"
MAX_XMP_TEXT_BYTES = 16 * 1024 * 1024
SOURCE_TYPE_ALIASES = {
    "raw": "raw",
    "dng": "dng",
    "rgb": "jpg",
    "jpg": "jpg",
    "jpeg": "jpg",
    "tiff": "tiff",
    "tif": "tiff",
}
PIPELINE_MODES = frozenset({"nx_exact", "acr_compat", "hybrid_nikon_base"})
WB_MODES = frozenset({"as_shot", "camera_neutral", "cie_xy", "relative_rgb"})
KNOWN_NT_FIELDS = frozenset(
    {
        "RecipeIR",
        "PipelineMode",
        "WhiteBalanceMode",
        "SourceFormat",
        "AsShotNeutral",
        "CCT",
        "Duv",
        "ExposureCompensationFromWbEv",
        "GreenGain",
        "D19SpatialTone",
    }
)
ABSOLUTE_LR_WB = frozenset({"Temperature", "Tint"})
RELATIVE_LR_WB = frozenset({"IncrementalTemperature", "IncrementalTint"})
CONTEXT_FIELDS = frozenset(
    {
        "camera_make",
        "camera_model",
        "color_space",
        "as_shot_neutral",
        "dng_matrices",
        "exposure_compensation_from_wb_ev",
        "current_relative_wb",
        "exposure_includes_wb_compensation",
        "diagnosis_schema",
    }
)
REVERSE_GRADING = {
    "ColorGradeMidtoneHue": "midtone_hue",
    "ColorGradeMidtoneSat": "midtone_saturation",
    "ColorGradeMidtoneLum": "midtone_luminance",
    "ColorGradeShadowLum": "shadow_luminance",
    "ColorGradeHighlightLum": "highlight_luminance",
    "ColorGradeGlobalHue": "global_hue",
    "ColorGradeGlobalSat": "global_saturation",
    "ColorGradeGlobalLum": "global_luminance",
    "ColorGradeBlending": "blending",
    "SplitToningShadowHue": "shadow_hue",
    "SplitToningShadowSaturation": "shadow_saturation",
    "SplitToningHighlightHue": "highlight_hue",
    "SplitToningHighlightSaturation": "highlight_saturation",
    "SplitToningBalance": "balance",
}
ADL_MODES = frozenset({"off", "low", "normal", "high", "extra_high", "auto"})


def _clone_json(value: Any, path: str = "$") -> Any:
    """Detach JSON-like input and reject values which cannot be represented honestly."""

    if value is None or type(value) in (str, bool, int):
        return value
    if type(value) is float:
        if not math.isfinite(value):
            raise InteropError("NON_FINITE_NUMBER", path, "Export numbers must be finite")
        return value
    if isinstance(value, Mapping):
        result = {}
        for key, child in value.items():
            if not isinstance(key, str):
                raise InteropError(
                    "EXPORT_KEY_NOT_STRING", path, "JSON object keys must be strings"
                )
            result[key] = _clone_json(child, f"{path}.{key}")
        return result
    if isinstance(value, (list, tuple)):
        return [_clone_json(child, f"{path}[{index}]") for index, child in enumerate(value)]
    raise InteropError(
        "EXPORT_VALUE_NOT_JSON", path, f"Unsupported input value type: {type(value).__name__}"
    )


def _number_from_text(value: str, path: str) -> float:
    if not DEVELOP_NUMBER.fullmatch(value):
        raise InteropError(
            "EXPORT_NUMBER_INVALID", path, "XMP number must match the strict ASCII decimal grammar"
        )
    result = float(value)
    if not math.isfinite(result):
        raise InteropError("NON_FINITE_NUMBER", path, "Export numbers must be finite")
    return result


def _numeric_equivalent(first: Any, second: Any) -> bool:
    def convert(value):
        if type(value) in (int, float) and math.isfinite(value):
            return Decimal(str(value))
        if isinstance(value, str) and DEVELOP_NUMBER.fullmatch(value):
            return Decimal(value)
        return None

    left, right = convert(first), convert(second)
    return left is not None and right is not None and left == right


def _canonical_name(name: str) -> str:
    if name.startswith("crs:"):
        name = name[4:]
    return "Temperature" if name == "Temp" else name


def _parse_xmp_text(xmp_text: str) -> tuple[dict[str, Any], dict[str, Any]]:
    if not isinstance(xmp_text, str) or not xmp_text:
        raise InteropError("XMP_TEXT_INVALID", "$.xmp_text", "xmp_text must be nonempty UTF-8 text")
    try:
        data = xmp_text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise InteropError("XMP_TEXT_INVALID", "$.xmp_text", "xmp_text is not valid UTF-8") from exc
    if len(data) > MAX_XMP_TEXT_BYTES:
        raise InteropError("XMP_TEXT_TOO_LARGE", "$.xmp_text", "xmp_text exceeds 16 MiB")
    try:
        document = parse_xmp(data, Path("<memory>"), MAX_XMP_TEXT_BYTES)
        crs = develop_params(document)["params"]
    except (ValueError, TypeError) as exc:
        raise InteropError("XMP_PARSE_FAILED", "$.xmp_text", str(exc)) from exc
    nt = {}
    for description in document["descriptions"]:
        for prop in description["properties"]:
            name = prop["name"]
            if not name.startswith(f"{{{NT}}}"):
                continue
            key = f"nt:{name.split('}', 1)[1]}"
            value = _clone_json(prop["value"], f"$.xmp_text.{key}")
            if key in nt and nt[key] != value:
                raise InteropError("XMP_DUPLICATE_NT_FIELD", key, "Conflicting nt:* properties")
            nt[key] = value
    return _clone_json(crs, "$.xmp_text.crs"), nt


def _curve_points(raw: Any, origin: str, path: str) -> list[list[float | int]]:
    """Normalize SDK arrays, XMP attributes, or strict rdf:Seq/rdf:li curves."""

    value = raw
    if isinstance(raw, dict) and isinstance(raw.get("children"), list):
        if raw.get("attributes") or (raw.get("text") or "").strip():
            raise InteropError(
                "EXPORT_CURVE_INVALID",
                path,
                "Unknown curve attributes/mixed text are not discarded",
            )
        children = raw["children"]
        if len(children) == 1 and children[0].get("tag") == f"{{{RDF}}}Seq":
            sequence = children[0]
            if sequence.get("attributes") or (sequence.get("text") or "").strip():
                raise InteropError(
                    "EXPORT_CURVE_INVALID",
                    path,
                    "Unknown rdf:Seq attributes/text are not discarded",
                )
            children = sequence.get("children")
        if (
            not isinstance(children, list)
            or not children
            or any(
                not isinstance(child, dict)
                or child.get("tag") != f"{{{RDF}}}li"
                or child.get("attributes")
                or child.get("children")
                for child in children
            )
        ):
            raise InteropError(
                "EXPORT_CURVE_INVALID", path, "Expected one strict rdf:Seq of rdf:li points"
            )
        value = [child.get("text", "") for child in children]
    if isinstance(value, str):
        text = value.replace("(", " ").replace(")", " ").replace(",", " ")
        parts = text.split()
        if not parts or any(not DEVELOP_NUMBER.fullmatch(part) for part in parts):
            raise InteropError("EXPORT_CURVE_INVALID", path, "Invalid XMP curve coordinate list")
        value = [_number_from_text(part, path) for part in parts]
    if not isinstance(value, list):
        raise InteropError("EXPORT_CURVE_INVALID", path, "Curve must be a flat list or point list")
    if value and all(isinstance(item, str) for item in value):
        points = []
        for item in value:
            parts = item.replace("(", " ").replace(")", " ").replace(",", " ").split()
            if len(parts) != 2 or any(not DEVELOP_NUMBER.fullmatch(part) for part in parts):
                raise InteropError("EXPORT_CURVE_INVALID", path, "Invalid curve rdf:li point")
            points.append([_number_from_text(part, path) for part in parts])
    elif value and all(isinstance(item, list) for item in value):
        points = value
    else:
        if len(value) % 2:
            raise InteropError("EXPORT_CURVE_INVALID", path, "Flat curve requires even length")
        points = [value[index : index + 2] for index in range(0, len(value), 2)]
    if not 2 <= len(points) <= 64:
        raise InteropError("EXPORT_CURVE_INVALID", path, "Curve requires 2..64 points")
    result = []
    for point in points:
        if len(point) != 2:
            raise InteropError(
                "EXPORT_CURVE_INVALID", path, "Each curve point needs two coordinates"
            )
        converted = []
        for coordinate in point:
            if isinstance(coordinate, str) and origin == "xmp":
                coordinate = _number_from_text(coordinate, path)
            if type(coordinate) not in (int, float) or not math.isfinite(coordinate):
                raise InteropError(
                    "EXPORT_CURVE_INVALID", path, "Curve coordinates must be numeric"
                )
            if not 0 <= coordinate <= 255:
                raise InteropError("EXPORT_CURVE_INVALID", path, "Curve coordinates must be 0..255")
            converted.append(coordinate)
        result.append(converted)
    return result


def _merge_settings(
    develop_settings: Mapping[str, Any] | None,
    xmp_text: str | None,
    source_format: str,
) -> tuple[dict[str, Any], dict[str, str], dict[str, str], dict[str, Any]]:
    direct = {} if develop_settings is None else _clone_json(develop_settings, "$.develop_settings")
    if not isinstance(direct, dict):
        raise InteropError(
            "DEVELOP_SETTINGS_NOT_OBJECT",
            "$.develop_settings",
            "develop_settings must be an object",
        )
    xmp, nt = ({}, {}) if xmp_text is None else _parse_xmp_text(xmp_text)
    if source_format in RGB_FORMATS and nt.get("nt:WhiteBalanceMode") == "relative_rgb":
        # Track B's legacy XMP spelling is explicitly declared relative by nt:*.
        # Plain develop_settings Temperature/Tint never receives this exception.
        for old, new in (("Temperature", "IncrementalTemperature"), ("Tint", "IncrementalTint")):
            if old in xmp:
                if new in xmp and not _numeric_equivalent(xmp[old], xmp[new]):
                    raise InteropError(
                        "WB_FAMILY_CONFLICT", old, "Conflicting relative WB spellings"
                    )
                xmp[new] = xmp.pop(old)

    values: dict[str, Any] = {}
    origins: dict[str, str] = {}
    original_names: dict[str, str] = {}
    for source, origin in ((xmp, "xmp"), (direct, "develop_settings")):
        for supplied_name, value in source.items():
            if not supplied_name:
                raise InteropError(
                    "EXPORT_FIELD_INVALID", origin, "LR field names must be nonempty"
                )
            name = _canonical_name(supplied_name)
            equivalent = name in values and (
                values[name] == value or _numeric_equivalent(values[name], value)
            )
            if name in values and name in CURVE_TARGETS.values() and not equivalent:
                equivalent = _curve_points(values[name], origins[name], name) == _curve_points(
                    value, origin, name
                )
            if name in values and not equivalent:
                raise InteropError(
                    "EXPORT_SETTING_CONFLICT",
                    name,
                    "develop_settings and XMP contain conflicting values",
                    existing=values[name],
                    requested=value,
                )
            # Explicit numeric SDK values win over their string XMP representation.
            values[name] = value
            origins[name] = origin
            original_names[name] = supplied_name
    return values, origins, original_names, nt


def _neutral(value: Any, path: str) -> list[float]:
    if isinstance(value, str):
        parts = [part for part in value.replace(",", " ").split() if part]
        values = [_number_from_text(part, path) for part in parts]
    elif isinstance(value, list):
        values = value
    else:
        raise InteropError("WB_NEUTRAL_INVALID", path, "AsShotNeutral must be three numbers")
    if len(values) != 3 or any(
        type(item) not in (int, float) or not math.isfinite(item) for item in values
    ):
        raise InteropError("WB_NEUTRAL_INVALID", path, "AsShotNeutral must be three finite numbers")
    if any(item <= 0 for item in values):
        raise InteropError("WB_NEUTRAL_INVALID", path, "AsShotNeutral entries must be positive")
    return [float(item) for item in values]


def _calibration(value: Any) -> WBCalibration | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise InteropError(
            "WB_CALIBRATION_INVALID",
            "$.source_context.dng_matrices",
            "dng_matrices must be an object",
        )
    allowed = {
        "color_matrix_1",
        "color_matrix_2",
        "illuminant_temp_1",
        "illuminant_temp_2",
        "tint_per_duv",
    }
    extras = sorted(set(value) - allowed)
    if extras or "color_matrix_1" not in value:
        raise InteropError(
            "WB_CALIBRATION_INVALID",
            "$.source_context.dng_matrices",
            "DNG matrices require color_matrix_1 and reject unknown fields",
            fields=extras,
        )
    for name in ("illuminant_temp_1", "illuminant_temp_2", "tint_per_duv"):
        if name in value and (
            type(value[name]) not in (int, float) or not math.isfinite(value[name])
        ):
            raise InteropError(
                "WB_CALIBRATION_INVALID",
                f"$.source_context.dng_matrices.{name}",
                "Calibration numbers must be finite and non-boolean",
            )
    return WBCalibration(**value)


class _Exporter:
    def __init__(
        self,
        settings: dict[str, Any],
        origins: dict[str, str],
        original_names: dict[str, str],
        source_format: str,
        source_context: dict[str, Any],
        nt: dict[str, Any],
        diagnostics: list[dict[str, Any]],
    ) -> None:
        self.settings = settings
        self.origins = origins
        self.original_names = original_names
        self.source_format = source_format
        self.context = source_context
        self.nt = nt
        self.diagnostics = diagnostics
        self.passthrough: dict[str, Any] = {}
        self.ledger: list[dict[str, Any]] = []
        self.semantic: dict[str, Any] = {"white_balance": {}, "tone_linear": {}}
        self.consumed: set[str] = set()

    def number(
        self, name: str, *, minimum: float | None = None, maximum: float | None = None
    ) -> float | int:
        value = self.settings[name]
        path = f"$.develop_settings.{name}"
        if self.origins[name] == "xmp" and isinstance(value, str):
            result = _number_from_text(value, path)
        elif type(value) in (int, float) and math.isfinite(value):
            result = value
        else:
            raise InteropError("EXPORT_NUMBER_INVALID", path, f"{name} must be a finite number")
        if minimum is not None and result < minimum or maximum is not None and result > maximum:
            raise InteropError(
                "EXPORT_NUMBER_OUT_OF_RANGE",
                path,
                f"{name} is outside its supported range",
                minimum=minimum,
                maximum=maximum,
                value=result,
            )
        return result

    def exact(self, name: str, semantic_path: str, value: Any) -> None:
        self.ledger.append(
            {
                "op": f"lightroom.{name}",
                "tier": "exact",
                "surrogate": semantic_path,
                "note": "Lossless parametric field mapping; no pixel-equivalence claim",
            }
        )
        self.consumed.add(name)

    def preserve(
        self,
        name: str,
        code: str,
        reason: str,
        *,
        tier: str = "unsupported_passthrough",
        surrogate: str | None = None,
        value: Any = None,
    ) -> None:
        output_name = self.original_names.get(name, name)
        raw = copy.deepcopy(self.settings.get(name) if value is None else value)
        self.passthrough[output_name] = raw
        path = f"passthrough.xmp_unknown_crs_tags.{output_name}"
        entry = {
            "op": f"lightroom.{name}",
            "tier": tier,
            "surrogate": surrogate or path,
            "note": f"{code}: {reason}",
        }
        self.ledger.append(entry)
        self.diagnostics.append(
            {"code": code, "path": f"lightroom.{name}", "tier": tier, "reason": reason}
        )
        self.consumed.add(name)

    def _nt_number(self, field: str) -> float:
        value = self.nt[f"nt:{field}"]
        path = f"$.xmp_text.nt:{field}"
        if isinstance(value, str):
            return _number_from_text(value, path)
        if type(value) in (int, float) and math.isfinite(value):
            return float(value)
        raise InteropError("NT_PHYSICAL_FIELD_INVALID", path, f"nt:{field} must be numeric")

    def _declared_physical(self, field: str) -> float | None:
        return self._nt_number(field) if f"nt:{field}" in self.nt else None

    def white_balance(self) -> None:
        absolute = sorted(ABSOLUTE_LR_WB & self.settings.keys())
        relative = sorted(RELATIVE_LR_WB & self.settings.keys())
        path = "$.semantic.white_balance"
        if (absolute or "AsShotNeutral" in self.settings) and relative:
            raise InteropError("WB_FAMILY_CONFLICT", path, "Absolute and relative LR WB cannot mix")
        if self.source_format in RGB_FORMATS and (absolute or "AsShotNeutral" in self.settings):
            raise InteropError(
                "ABSOLUTE_WB_ON_RGB",
                path,
                "RGB sources accept only IncrementalTemperature/IncrementalTint",
            )
        if self.source_format in RAW_FORMATS and relative:
            raise InteropError(
                "RELATIVE_WB_ON_RAW", path, "RAW sources cannot use relative RGB WB sliders"
            )
        neutral_value = self.context.get("as_shot_neutral")
        if "AsShotNeutral" in self.settings:
            xmp_neutral = self.settings["AsShotNeutral"]
            if neutral_value is not None and _neutral(neutral_value, path) != _neutral(
                xmp_neutral, "AsShotNeutral"
            ):
                raise InteropError("WB_PHYSICAL_CONFLICT", path, "Conflicting AsShotNeutral values")
            neutral_value = xmp_neutral
            self.consumed.add("AsShotNeutral")
        calibration_value = self.context.get("dng_matrices")
        if self.source_format in RGB_FORMATS and (
            neutral_value is not None or calibration_value is not None
        ):
            raise InteropError(
                "ABSOLUTE_WB_ON_RGB", path, "RGB sources cannot carry AsShotNeutral or DNG matrices"
            )
        compensation = self.context.get("exposure_compensation_from_wb_ev")
        if self.source_format in RGB_FORMATS:
            if compensation not in (None, 0, 0.0):
                raise InteropError(
                    "WB_COMPENSATION_REQUIRES_PHYSICAL_RAW",
                    path,
                    "RGB relative WB cannot carry physical green-gain compensation",
                )
            baseline = self.context.get("current_relative_wb")
            if baseline is not None:
                self.diagnostics.append(
                    {
                        "code": "RELATIVE_WB_BASELINE_SUBTRACTED",
                        "path": path,
                        "tier": "exact",
                        "reason": "Compiled slider targets minus the declared pre-compile baseline",
                    }
                )
            else:
                self.diagnostics.append(
                    {
                        "code": "RELATIVE_WB_ZERO_BASELINE",
                        "path": path,
                        "tier": "exact",
                        "reason": "No prior baseline; IR deltas use neutral zero sliders",
                    }
                )
            wb = {"mode": "relative_rgb"}
            for name, target in (
                ("IncrementalTemperature", "relative_temp_delta"),
                ("IncrementalTint", "relative_tint_delta"),
            ):
                value = self.number(name, minimum=-100, maximum=100) if name in self.settings else 0
                if baseline is not None:
                    value -= baseline[name]
                wb[target] = value
                if name in self.settings:
                    self.exact(name, f"{path}.{target}", value)
            if not relative:
                self.ledger.append(
                    {"op": path, "tier": "exact", "note": "No RGB WB edit; zero relative deltas"}
                )
            self.semantic["white_balance"] = wb
            self.consumed.update(RELATIVE_LR_WB)
            return

        declared_cct = self._declared_physical("CCT")
        declared_duv = self._declared_physical("Duv")
        temp = (
            self.number("Temperature", minimum=1500, maximum=50000)
            if "Temperature" in self.settings
            else None
        )
        tint = self.number("Tint", minimum=-150, maximum=150) if "Tint" in self.settings else None
        if (
            temp is not None
            and declared_cct is not None
            and not math.isclose(temp, declared_cct, abs_tol=1e-9)
        ):
            raise InteropError(
                "WB_PHYSICAL_CONFLICT", path, "crs Temperature disagrees with nt:CCT"
            )
        cct = temp if temp is not None else declared_cct
        neutral = (
            _neutral(neutral_value, "$.source_context.as_shot_neutral") if neutral_value else None
        )
        calibration = _calibration(calibration_value)
        derived_cct = derived_duv = None
        if neutral is not None and calibration is not None:
            xy = _neutral_to_xy(tuple(neutral), calibration)
            derived_cct, derived_duv = xy_to_cct_duv(*xy, path=path)
            if cct is not None and not math.isclose(cct, derived_cct, abs_tol=1.0):
                raise InteropError(
                    "WB_CALIBRATION_MISMATCH",
                    path,
                    "Temperature disagrees with AsShotNeutral/DNG matrix inversion",
                    declared_cct_k=cct,
                    derived_cct_k=derived_cct,
                )
            if cct is None:
                cct = derived_cct
            if declared_duv is not None and not math.isclose(
                declared_duv, derived_duv, abs_tol=1e-6
            ):
                raise InteropError(
                    "WB_CALIBRATION_MISMATCH", path, "nt:Duv disagrees with matrix inversion"
                )
        duv = declared_duv if declared_duv is not None else derived_duv
        if tint is not None and calibration is not None and calibration.tint_per_duv is not None:
            expected_tint = -(duv or 0.0) * calibration.tint_per_duv
            if not math.isclose(tint, expected_tint, abs_tol=1.0):
                raise InteropError(
                    "WB_CALIBRATION_MISMATCH", path, "Tint disagrees with declared Duv calibration"
                )
        if tint not in (None, 0) and not duv:
            raise InteropError(
                "WB_TINT_CALIBRATION_REQUIRED",
                path,
                "Nonzero Tint needs Duv calibration; refusing a zero-Tint round-trip",
            )
        if duv is None and tint == 0:
            # Explicitly an approximation: zero ACR Tint is not a calibration proof.
            duv = 0.0
        if neutral is not None:
            wb: dict[str, Any] = {"mode": "camera_neutral", "camera_neutral": neutral}
        elif cct is not None:
            wb = {"mode": "cie_xy"}
        else:
            if tint is not None or declared_duv is not None:
                raise InteropError("WB_PAIR_REQUIRED", path, "Duv/Tint require absolute RAW CCT")
            wb = {"mode": "as_shot"}
        if cct is not None:
            if not 1500 <= cct <= 50000:
                raise InteropError("WB_CCT_OUT_OF_RANGE", path, "CCT is outside 1500..50000 K")
            wb["cct_k"] = cct
        if duv is not None:
            if not -0.05 <= duv <= 0.05:
                raise InteropError("WB_DUV_OUT_OF_RANGE", path, "Duv is outside -0.05..0.05")
            wb["duv"] = duv
        if compensation is not None:
            wb["exposure_compensation_from_wb_ev"] = compensation
        self.semantic["white_balance"] = wb
        if wb["mode"] == "as_shot":
            self.ledger.append(
                {"op": path, "tier": "exact", "note": "No absolute WB target; AsShot is preserved"}
            )
        else:
            reason = (
                "RAW LR Temp/Tint is parametric; explicit neutral and camera matrices are required "
                "for physical verification and no exact pixel equivalence is claimed"
            )
            self.ledger.append({"op": path, "tier": "parametric_approx", "note": reason})
            self.diagnostics.append(
                {
                    "code": "RAW_WB_PARAMETRIC",
                    "path": path,
                    "tier": "parametric_approx",
                    "reason": reason,
                }
            )
            for name in absolute:
                self.preserve(
                    name,
                    "RAW_WB_PARAMETRIC",
                    "Original LR absolute WB retained beside the approximate physical IR fields",
                    tier="parametric_approx",
                    surrogate=path,
                )
        self.consumed.update(ABSOLUTE_LR_WB)

    def tone(self) -> None:
        tone = self.semantic["tone_linear"]
        compensation = self.context.get("exposure_compensation_from_wb_ev")
        for semantic_name, name in DIRECT_TONE_TARGETS.items():
            if name not in self.settings:
                continue
            value = self.number(name)
            if name == "Exposure2012":
                minimum, maximum = -5, 5
                includes_wb = self.context.get("exposure_includes_wb_compensation")
                if includes_wb is None:
                    includes_wb = self.origins[name] == "develop_settings"
                if compensation is not None and includes_wb:
                    quantized = Decimal(str(compensation)).quantize(
                        Decimal("0.01"), rounding=ROUND_HALF_EVEN
                    )
                    value = float(Decimal(str(value)) - quantized)
                    self.ledger.append(
                        {
                            "op": "lightroom.Exposure2012",
                            "tier": "parametric_approx",
                            "surrogate": "semantic.tone_linear.exposure_ev",
                            "note": "Subtracted quantized WB compensation",
                        }
                    )
                    self.consumed.add(name)
                else:
                    self.exact(name, "semantic.tone_linear.exposure_ev", value)
            else:
                self.exact(name, f"semantic.tone_linear.{semantic_name}", value)
                minimum, maximum = -100, 100
            if not minimum <= value <= maximum:
                raise InteropError(
                    "EXPORT_NUMBER_OUT_OF_RANGE",
                    f"$.develop_settings.{name}",
                    f"Recovered {semantic_name} is outside {minimum}..{maximum}",
                )
            tone[semantic_name] = value
        tone["tone_curve_domain"] = "acr_pv2012_rgb_tone"
        for channel, name in CURVE_TARGETS.items():
            if name not in self.settings:
                continue
            points = self.curve(name)
            tone.setdefault("curves", {})[channel] = points
            self.exact(name, f"semantic.tone_linear.curves.{channel}", points)

    def curve(self, name: str) -> list[list[float | int]]:
        return _curve_points(self.settings[name], self.origins[name], f"$.develop_settings.{name}")

    def spatial_and_color(self) -> None:
        local_path = "semantic.spatial_tone.local_laplacian"
        for semantic_name, name in LOCAL_TONE_TARGETS.items():
            if name not in self.settings:
                continue
            value = self.number(name, minimum=-100, maximum=100)
            self.semantic.setdefault("spatial_tone", {}).setdefault("local_laplacian", {})[
                semantic_name
            ] = value
            self.preserve(
                name,
                "SPATIAL_OPERATOR_APPROXIMATION",
                "Same-range ACR spatial surrogate; original LR value retained, never exact",
                tier="parametric_approx",
                surrogate=f"{local_path}.{semantic_name}",
            )
        color = self.semantic.setdefault("color_manifold", {})
        for semantic_name, name in (("vibrance", "Vibrance"), ("saturation", "Saturation")):
            if name in self.settings:
                value = self.number(name, minimum=-100, maximum=100)
                color[semantic_name] = value
                self.exact(name, f"semantic.color_manifold.{semantic_name}", value)
        calibration = {}
        hsl = {}
        grading = {}
        for name in sorted(self.settings):
            value = None
            if name == "ShadowTint" and self.source_format in RGB_FORMATS:
                self.preserve(
                    name, "SHADOW_TINT_RAW_ONLY", "ShadowTint has no executable RGB mapping"
                )
            elif name in CALIBRATION_TARGETS.values():
                value = self.number(name, minimum=-100, maximum=100)
                calibration[name] = value
                self.exact(name, f"semantic.color_manifold.calibration_primaries.{name}", value)
            elif name in HSL_TARGETS.values():
                value = self.number(name, minimum=-100, maximum=100)
                hsl[name] = value
                self.exact(name, f"semantic.color_manifold.hsl_8band.{name}", value)
            elif name in FORBIDDEN_COLOR_GRADE_KEYS:
                self.preserve(
                    name,
                    "FORBIDDEN_COLOR_GRADE_KEY",
                    "Read/preserved only; existing Palantir write prohibition remains unchanged",
                )
            elif name in REVERSE_GRADING:
                semantic_name = REVERSE_GRADING[name]
                bounds = (
                    (0, 360)
                    if semantic_name.endswith("_hue")
                    else (0, 100)
                    if semantic_name.endswith("_saturation") or semantic_name == "blending"
                    else (-100, 100)
                )
                value = self.number(name, minimum=bounds[0], maximum=bounds[1])
                grading[semantic_name] = value
                if name.startswith("SplitToning"):
                    self.preserve(
                        name,
                        "SPLIT_TONING_SURROGATE",
                        "Split-toning fields are not modern ColorGrade shadow/highlight keys",
                        tier="parametric_approx",
                        surrogate=f"semantic.color_manifold.color_grading_3way.{semantic_name}",
                    )
                else:
                    self.exact(
                        name, f"semantic.color_manifold.color_grading_3way.{semantic_name}", value
                    )
        if calibration:
            color["calibration_primaries"] = calibration
        if hsl:
            color["hsl_8band"] = hsl
        if grading:
            color["color_grading_3way"] = grading
        if not color:
            self.semantic.pop("color_manifold")

    def camera_profile(self) -> None:
        name = "CameraProfile"
        if name not in self.settings:
            return
        profile = self.settings[name]
        if not isinstance(profile, str) or not profile:
            raise InteropError(
                "CAMERA_PROFILE_INVALID", name, "CameraProfile must be nonempty text"
            )
        if profile == "Adobe Standard":
            self.semantic["color_base"] = {
                "kind": "adobe_standard",
                "profile_id": profile,
                "hue_path_policy": "acr_max_min_mid",
            }
            self.exact(name, "semantic.color_base", profile)
        else:
            self.preserve(
                name,
                "CAMERA_PROFILE_OPAQUE",
                "Profile kind/digest cannot be inferred from a name; no DCP identity is fabricated",
            )

    def active_d_lighting(self) -> None:
        key = "nt:D19SpatialTone"
        if key not in self.nt:
            return
        raw = self.nt[key]
        try:
            value = json.loads(raw, object_pairs_hook=_json_object) if isinstance(raw, str) else raw
        except (json.JSONDecodeError, InteropError) as exc:
            raise InteropError("NT_D19_INVALID", key, "D19 payload must be valid JSON") from exc
        if not isinstance(value, dict) or not set(value) <= {"mode", "strength", "source"}:
            raise InteropError("NT_D19_INVALID", key, "D19 payload has unknown or invalid fields")
        mode, strength = value.get("mode"), value.get("strength")
        if mode not in ADL_MODES or type(strength) is not int or not 0 <= strength <= 100:
            raise InteropError("NT_D19_INVALID", key, "D19 mode/strength is invalid")
        _strict_finite_tree(value, key)
        self.semantic.setdefault("spatial_tone", {})["active_d_lighting"] = {
            "mode": mode,
            "strength": strength,
            "export_policy": "parametric_approx",
        }
        self.passthrough[key] = copy.deepcopy(raw)
        self.ledger.extend(
            [
                {
                    "op": "semantic.spatial_tone.active_d_lighting",
                    "tier": "parametric_approx",
                    "surrogate": "host-specific spatial approximation outside global Shadows",
                    "note": "NT_D19_SPATIAL: no global Shadows/Highlights substitution",
                },
                {
                    "op": key,
                    "tier": "unsupported_passthrough",
                    "surrogate": f"passthrough.xmp_unknown_crs_tags.{key}",
                    "note": "NT_D19_SPATIAL: original native payload retained verbatim as text",
                },
            ]
        )
        self.diagnostics.append(
            {
                "code": "NT_D19_SPATIAL",
                "path": key,
                "tier": "parametric_approx",
                "reason": "Native spatial payload retained; no global tone impersonation",
            }
        )

    def preserve_remaining(self) -> None:
        for name in sorted(self.settings):
            if name in self.consumed:
                continue
            self.preserve(
                name,
                "UNSUPPORTED_LR_FIELD",
                "No lossless nt-recipe-ir-v1 operator; original value retained without flattening",
            )
        for key in sorted(self.nt):
            field = key[3:]
            if field in KNOWN_NT_FIELDS:
                continue
            self.passthrough[key] = copy.deepcopy(self.nt[key])
            self.ledger.append(
                {
                    "op": key,
                    "tier": "unsupported_passthrough",
                    "surrogate": f"passthrough.xmp_unknown_crs_tags.{key}",
                    "note": "UNKNOWN_NT_FIELD: transparent preservation without semantic guessing",
                }
            )
            self.diagnostics.append(
                {
                    "code": "UNKNOWN_NT_FIELD",
                    "path": key,
                    "tier": "unsupported_passthrough",
                    "reason": "Unknown nt:* metadata preserved without interpretation",
                }
            )

    def finish(self, pipeline_mode: str) -> dict[str, Any]:
        source_context = {"source_format": self.source_format, "origin_engine": "palantir_lr"}
        for name in ("camera_make", "camera_model", "diagnosis_schema"):
            if name in self.context:
                source_context[name] = self.context[name]
        recipe = {
            "schema_version": SCHEMA_VERSION,
            "pipeline_mode": pipeline_mode,
            "source_context": source_context,
            "semantic": self.semantic,
            "fidelity_ledger": self.ledger,
        }
        if self.passthrough:
            recipe["passthrough"] = {
                "xmp_unknown_crs_tags": {
                    key: self.passthrough[key] for key in sorted(self.passthrough)
                }
            }
        recipe["handoff_guide"] = [
            "ACR curves are explicitly acr_pv2012_rgb_tone, never display_srgb_gamma.",
            "RGB WB is relative only; RAW physical WB remains parametrically calibrated.",
            "Passthrough and fidelity_ledger are loss disclosures, not write authorization.",
        ]
        errors = sorted(
            jsonschema.Draft202012Validator(RECIPE_IR_SCHEMA).iter_errors(recipe),
            key=lambda error: list(error.absolute_path),
        )
        if errors:
            error = errors[0]
            path = "$" + "".join(
                f"[{part}]" if isinstance(part, int) else f".{part}" for part in error.absolute_path
            )
            raise InteropError(
                "EXPORT_SCHEMA_VALIDATION_FAILED", path, error.message, validator=error.validator
            )
        result = {
            "schema_version": EXPORT_SCHEMA_VERSION,
            "recipe_ir": recipe,
            "fidelity_ledger": copy.deepcopy(recipe["fidelity_ledger"]),
            "diagnostics": self.diagnostics,
            "preserved_nt_metadata": copy.deepcopy(self.nt),
            "read_only": True,
            "writes_performed": False,
        }
        json.dumps(result, allow_nan=False)
        return result


def _source_context(
    source_context: Mapping[str, Any] | None,
    nt: dict[str, Any],
    source_format: str,
) -> dict[str, Any]:
    context = {} if source_context is None else _clone_json(source_context, "$.source_context")
    if not isinstance(context, dict) or set(context) - CONTEXT_FIELDS:
        raise InteropError(
            "SOURCE_CONTEXT_INVALID",
            "$.source_context",
            "Unknown source_context fields or non-object context",
            fields=sorted(set(context) - CONTEXT_FIELDS) if isinstance(context, dict) else [],
        )
    for name in ("camera_make", "camera_model", "color_space", "diagnosis_schema"):
        if name in context and not isinstance(context[name], str):
            raise InteropError("SOURCE_CONTEXT_INVALID", name, f"{name} must be a string")
    if "exposure_compensation_from_wb_ev" in context:
        value = context["exposure_compensation_from_wb_ev"]
        if type(value) not in (int, float) or not math.isfinite(value) or not -3 <= value <= 3:
            raise InteropError(
                "SOURCE_CONTEXT_INVALID",
                "exposure_compensation_from_wb_ev",
                "WB exposure compensation must be finite and within -3..3 EV",
            )
    if (
        "exposure_includes_wb_compensation" in context
        and type(context["exposure_includes_wb_compensation"]) is not bool
    ):
        raise InteropError(
            "SOURCE_CONTEXT_INVALID", "exposure_includes_wb_compensation", "Expected a boolean"
        )
    if "current_relative_wb" in context:
        baseline = context["current_relative_wb"]
        if (
            source_format not in RGB_FORMATS
            or not isinstance(baseline, dict)
            or set(baseline) != {"IncrementalTemperature", "IncrementalTint"}
        ):
            raise InteropError(
                "SOURCE_CONTEXT_INVALID",
                "current_relative_wb",
                "RGB baseline requires exactly IncrementalTemperature/IncrementalTint",
            )
        for name, value in baseline.items():
            if (
                type(value) not in (int, float)
                or not math.isfinite(value)
                or not -100 <= value <= 100
            ):
                raise InteropError(
                    "SOURCE_CONTEXT_INVALID",
                    f"current_relative_wb.{name}",
                    "Relative WB baseline must contain finite values within -100..100",
                )

    nt_context = {
        "as_shot_neutral": "AsShotNeutral",
        "exposure_compensation_from_wb_ev": "ExposureCompensationFromWbEv",
    }
    for context_name, nt_name in nt_context.items():
        key = f"nt:{nt_name}"
        if key not in nt:
            continue
        value = nt[key]
        if context_name == "exposure_compensation_from_wb_ev":
            if isinstance(value, str):
                value = _number_from_text(value, key)
            if type(value) not in (int, float) or not math.isfinite(value) or not -3 <= value <= 3:
                raise InteropError(
                    "NT_PHYSICAL_FIELD_INVALID", key, "WB compensation is outside -3..3"
                )
        if context_name in context:
            left = context[context_name]
            equal = (
                _neutral(left, context_name) == _neutral(value, key)
                if context_name == "as_shot_neutral"
                else _numeric_equivalent(left, value)
            )
            if not equal:
                raise InteropError(
                    "NT_PHYSICAL_CONFLICT", key, "Explicit context conflicts with nt:*"
                )
        else:
            context[context_name] = value
    if "nt:AsShotNeutral" in nt and source_format in RGB_FORMATS:
        raise InteropError(
            "ABSOLUTE_WB_ON_RGB", "nt:AsShotNeutral", "RGB cannot carry physical neutral"
        )
    if "nt:GreenGain" in nt:
        if isinstance(nt["nt:GreenGain"], str):
            gain = _number_from_text(nt["nt:GreenGain"], "nt:GreenGain")
        else:
            gain = nt["nt:GreenGain"]
        if type(gain) not in (int, float) or not math.isfinite(gain) or gain <= 0:
            raise InteropError(
                "NT_PHYSICAL_FIELD_INVALID", "nt:GreenGain", "Green gain must be positive"
            )
        if source_format in RGB_FORMATS:
            raise InteropError("ABSOLUTE_WB_ON_RGB", "nt:GreenGain", "RGB cannot carry green gain")
        derived = math.log2(gain)
        supplied = context.get("exposure_compensation_from_wb_ev")
        if supplied is not None and not math.isclose(supplied, derived, abs_tol=1e-6):
            raise InteropError(
                "WB_GREEN_GAIN_CONFLICT",
                "nt:GreenGain",
                "Green gain conflicts with WB compensation",
            )
        context.setdefault("exposure_compensation_from_wb_ev", derived)
    return context


def export_ir(
    develop_settings: Mapping[str, Any] | None = None,
    source_type: str | None = None,
    *,
    source_context: Mapping[str, Any] | None = None,
    xmp_text: str | None = None,
) -> dict[str, Any]:
    """Deterministically decompile LR settings/XMP without any file or bridge access."""

    if not isinstance(source_type, str) or source_type not in SOURCE_TYPE_ALIASES:
        raise InteropError(
            "SOURCE_TYPE_INVALID", "$.source_type", "Expected raw/dng/rgb/jpg/jpeg/tiff/tif"
        )
    source_format = SOURCE_TYPE_ALIASES[source_type]
    if develop_settings is None and xmp_text is None:
        raise InteropError(
            "EXPORT_INPUT_REQUIRED", "$", "Provide develop_settings and/or in-memory xmp_text"
        )
    settings, origins, original_names, nt = _merge_settings(
        develop_settings, xmp_text, source_format
    )
    diagnostics: list[dict[str, Any]] = []
    if source_type != source_format:
        diagnostics.append(
            {
                "code": "SOURCE_TYPE_NORMALIZED",
                "path": "$.source_type",
                "tier": "exact",
                "reason": f"{source_type} normalized to {source_format}",
            }
        )
    declared_format = nt.get("nt:SourceFormat")
    if declared_format is not None:
        if not isinstance(declared_format, str) or declared_format not in SOURCE_TYPE_ALIASES:
            raise InteropError(
                "NT_SOURCE_FORMAT_INVALID", "nt:SourceFormat", "Unknown source format"
            )
        if SOURCE_TYPE_ALIASES[declared_format] != source_format:
            raise InteropError(
                "SOURCE_FORMAT_CONFLICT", "nt:SourceFormat", "XMP and source_type disagree"
            )
    declared_wb_mode = nt.get("nt:WhiteBalanceMode")
    if declared_wb_mode is not None:
        if not isinstance(declared_wb_mode, str) or declared_wb_mode not in WB_MODES:
            raise InteropError("NT_WB_MODE_INVALID", "nt:WhiteBalanceMode", "Unknown WB mode")
        if source_format in RGB_FORMATS and declared_wb_mode != "relative_rgb":
            raise InteropError(
                "ABSOLUTE_WB_ON_RGB", "nt:WhiteBalanceMode", "RGB requires relative_rgb"
            )
        if source_format in RAW_FORMATS and declared_wb_mode == "relative_rgb":
            raise InteropError(
                "RELATIVE_WB_ON_RAW", "nt:WhiteBalanceMode", "RAW cannot be relative_rgb"
            )
    pipeline_mode = nt.get("nt:PipelineMode", "acr_compat")
    if not isinstance(pipeline_mode, str) or pipeline_mode not in PIPELINE_MODES:
        raise InteropError("NT_PIPELINE_MODE_INVALID", "nt:PipelineMode", "Unknown pipeline mode")
    if "nt:RecipeIR" in nt:
        diagnostics.append(
            {
                "code": "NT_RECIPE_IR_PRESERVED",
                "path": "nt:RecipeIR",
                "tier": "unsupported_passthrough",
                "reason": "Original recipe returned verbatim; it never replaces LR decompilation",
            }
        )
    for field in ("CCT", "Duv"):
        key = f"nt:{field}"
        if key not in nt:
            continue
        value = nt[key]
        if isinstance(value, str):
            _number_from_text(value, key)
        elif type(value) not in (int, float) or not math.isfinite(value):
            raise InteropError("NT_PHYSICAL_FIELD_INVALID", key, f"nt:{field} must be numeric")
        if source_format in RGB_FORMATS:
            raise InteropError("ABSOLUTE_WB_ON_RGB", key, "RGB cannot carry absolute CCT/Duv")
    context = _source_context(source_context, nt, source_format)
    if "color_space" in context:
        diagnostics.append(
            {
                "code": "SOURCE_COLOR_SPACE_PRESERVED",
                "path": "$.source_context.color_space",
                "tier": "exact",
                "reason": "Color space returned without inferring VCRT output",
                "value": context["color_space"],
            }
        )
    exporter = _Exporter(settings, origins, original_names, source_format, context, nt, diagnostics)
    exporter.white_balance()
    exporter.tone()
    exporter.spatial_and_color()
    exporter.camera_profile()
    exporter.active_d_lighting()
    exporter.preserve_remaining()
    return exporter.finish(pipeline_mode)
