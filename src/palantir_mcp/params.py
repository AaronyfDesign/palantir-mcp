"""Exact portable snapshot of Params.lua, consumed by XmpEdit.lua.

The regression test compares every field with Lua. No Lua runtime or plugin
loading is needed by the installed server. Validation follows XmpEdit.validate
and Params.current; the MCP dictionary contract rejects the whole invalid patch.
"""

import math
import re
from dataclasses import asdict, dataclass

from .curves import (
    CURVE_NAME,
    CURVE_NAMES,
    CURVES,
    MAX_POINTS,
    MIN_POINTS,
    CurveError,
    read_curve,
    scope_equal,
    sdk_curve,
    write_curve,
)

# Shared XMP/ExifTool ASCII decimal grammar; fullmatch only, never strip/coerce
# whitespace, Unicode digits, separators, units, booleans or nonfinite values.
DEVELOP_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")


# Stable MCP groups mirror App.lua's UI prefixes; its three core sections are basic.
GROUPS = (
    ("basic", "基础", ("Exposure2012", "Contrast2012", "Highlights2012", "Shadows2012",
                     "Whites2012", "Blacks2012", "Clarity2012", "Sharpness", "Temp", "Tint",
                     "Vibrance", "Saturation", "Texture", "Dehaze",
                     "IncrementalTemperature", "IncrementalTint")),
    ("hsl_hue", "HSL · 色相", ("HueAdjustment",)),
    ("hsl_saturation", "HSL · 饱和度", ("SaturationAdjustment",)),
    ("hsl_luminance", "HSL · 明亮度", ("LuminanceAdjustment",)),
    ("split_toning", "分离色调", ("SplitToning",)),
    ("color_grade", "调色", ("ColorGrade",)),
    ("vignette", "裁剪后暗角", ("PostCropVignette",)),
    ("parametric_curve", "参数曲线", ("Parametric",)),
    ("detail", "细节与降噪", ("Sharpen", "LuminanceSmoothing", "LuminanceNoiseReduction",
                             "ColorNoiseReduction")),
    ("lens", "镜头与去边", ("LensManualDistortion", "Vignette", "Defringe", "LensProfile",
                            "AutoLateralCA")),
    ("grain", "颗粒", ("Grain",)),
    ("calibration", "校准", ("ShadowTint", "RedHue", "RedSaturation", "GreenHue",
                             "GreenSaturation", "BlueHue", "BlueSaturation", "CameraProfile")),
    ("gray_mixer", "黑白混色", ("GrayMixer",)),
    ("curve_refine", "曲线微调", ("CurveRefineSaturation",)),
    ("perspective", "透视", ("Perspective",)),
    ("tone_curve", "四通道曲线", CURVE_NAMES),
    ("bw", "黑白模式", ("ConvertToGrayscale",)),
)
GROUP_LABELS = {identifier: label for identifier, label, _ in GROUPS}
MAX_PLAN_ITEMS = 64


def parameter_group(name: str) -> str:
    for identifier, _, prefixes in GROUPS:
        if (name in prefixes if identifier in {"basic", "tone_curve"}
                else name.startswith(prefixes)):
            return identifier
    raise ValueError(f"参数没有分组：{name}")


class GroupedParameter:
    @property
    def group(self) -> str:
        return parameter_group(self.name)

    @property
    def group_label(self) -> str:
        return GROUP_LABELS[self.group]


@dataclass(frozen=True)
class Parameter(GroupedParameter):
    name: str
    label: str
    min: int | float
    max: int | float
    step: int | float = 1
    unit: str = "滑块单位（非百分比）"
    sdk: str = ""
    xmp: str = ""

    def accepts_step(self, value: int | float) -> bool:
        if self.name == "PostCropVignetteStyle":
            return value == round(value)
        scaled = value / self.step
        return abs(scaled - math.floor(scaled + 0.5)) <= 0.000001

    def target_schema(self) -> dict:
        return {
            "type": "integer" if self.name == "PostCropVignetteStyle" else "number",
            "minimum": self.min, "maximum": self.max,
        }

    def public(self) -> dict:
        result = asdict(self)
        result["sdk"] = self.sdk or self.name
        result["xmp"] = self.xmp or self.name
        result.update(group=self.group, group_label=self.group_label)
        return result


PARAMETERS = (
    Parameter("Exposure2012", "曝光", -5, 5, step=0.01, unit="EV"),
    Parameter("Contrast2012", "对比度", -100, 100),
    Parameter("Highlights2012", "高光", -100, 100),
    Parameter("Shadows2012", "阴影", -100, 100),
    Parameter("Whites2012", "白色色阶", -100, 100),
    Parameter("Blacks2012", "黑色色阶", -100, 100),
    Parameter("Clarity2012", "清晰度", -100, 100),
    Parameter("Sharpness", "锐化量", 0, 150),
    Parameter("Temp", "色温", 2000, 50000, unit="K（绝对开尔文）",
              sdk="Temperature", xmp="Temperature"),
    Parameter("Tint", "色调（绿到洋红）", -150, 150),
    Parameter("Vibrance", "自然饱和度", -100, 100),
    Parameter("Saturation", "饱和度", -100, 100),
    Parameter("Texture", "纹理", -100, 100),
    Parameter("Dehaze", "去朦胧", -100, 100),
    Parameter("HueAdjustmentRed", "Red色相", -100, 100),
    Parameter("HueAdjustmentOrange", "Orange色相", -100, 100),
    Parameter("HueAdjustmentYellow", "Yellow色相", -100, 100),
    Parameter("HueAdjustmentGreen", "Green色相", -100, 100),
    Parameter("HueAdjustmentAqua", "Aqua色相", -100, 100),
    Parameter("HueAdjustmentBlue", "Blue色相", -100, 100),
    Parameter("HueAdjustmentPurple", "Purple色相", -100, 100),
    Parameter("HueAdjustmentMagenta", "Magenta色相", -100, 100),
    Parameter("SaturationAdjustmentRed", "Red饱和度", -100, 100),
    Parameter("SaturationAdjustmentOrange", "Orange饱和度", -100, 100),
    Parameter("SaturationAdjustmentYellow", "Yellow饱和度", -100, 100),
    Parameter("SaturationAdjustmentGreen", "Green饱和度", -100, 100),
    Parameter("SaturationAdjustmentAqua", "Aqua饱和度", -100, 100),
    Parameter("SaturationAdjustmentBlue", "Blue饱和度", -100, 100),
    Parameter("SaturationAdjustmentPurple", "Purple饱和度", -100, 100),
    Parameter("SaturationAdjustmentMagenta", "Magenta饱和度", -100, 100),
    Parameter("LuminanceAdjustmentRed", "Red明亮度", -100, 100),
    Parameter("LuminanceAdjustmentOrange", "Orange明亮度", -100, 100),
    Parameter("LuminanceAdjustmentYellow", "Yellow明亮度", -100, 100),
    Parameter("LuminanceAdjustmentGreen", "Green明亮度", -100, 100),
    Parameter("LuminanceAdjustmentAqua", "Aqua明亮度", -100, 100),
    Parameter("LuminanceAdjustmentBlue", "Blue明亮度", -100, 100),
    Parameter("LuminanceAdjustmentPurple", "Purple明亮度", -100, 100),
    Parameter("LuminanceAdjustmentMagenta", "Magenta明亮度", -100, 100),
    Parameter("SplitToningShadowHue", "阴影色相", 0, 360),
    Parameter("SplitToningShadowSaturation", "阴影饱和度", 0, 100),
    Parameter("SplitToningHighlightHue", "高光色相", 0, 360),
    Parameter("SplitToningHighlightSaturation", "高光饱和度", 0, 100),
    Parameter("SplitToningBalance", "分离色调平衡", -100, 100),
    Parameter("ColorGradeMidtoneHue", "中间调色相", 0, 360),
    Parameter("ColorGradeMidtoneSat", "中间调饱和度", 0, 100),
    Parameter("ColorGradeMidtoneLum", "中间调明亮度", -100, 100),
    Parameter("ColorGradeShadowLum", "阴影明亮度", -100, 100),
    Parameter("ColorGradeHighlightLum", "高光明亮度", -100, 100),
    Parameter("ColorGradeGlobalHue", "全局色相", 0, 360),
    Parameter("ColorGradeGlobalSat", "全局饱和度", 0, 100),
    Parameter("ColorGradeGlobalLum", "全局明亮度", -100, 100),
    Parameter("ColorGradeBlending", "调色混合", 0, 100),
    Parameter("PostCropVignetteAmount", "暗角量", -100, 100),
    Parameter("PostCropVignetteMidpoint", "暗角中点", 0, 100),
    Parameter("PostCropVignetteFeather", "暗角羽化", 0, 100),
    Parameter("PostCropVignetteRoundness", "暗角圆度", -100, 100),
    Parameter("PostCropVignetteStyle", "暗角样式", 0, 2),
    Parameter("PostCropVignetteHighlightContrast", "暗角高光对比", 0, 100),
    Parameter("ParametricShadows", "参数曲线阴影", -100, 100),
    Parameter("ParametricDarks", "参数曲线暗部", -100, 100),
    Parameter("ParametricLights", "参数曲线亮部", -100, 100),
    Parameter("ParametricHighlights", "参数曲线高光", -100, 100),
    Parameter("ParametricShadowSplit", "参数曲线阴影分裂点", 0, 255),
    Parameter("ParametricMidtoneSplit", "参数曲线中间调分裂点", 0, 255),
    Parameter("ParametricHighlightSplit", "参数曲线高光分裂点", 0, 255),
    Parameter("SharpenRadius", "锐化半径", 0.5, 3, step=0.1),
    Parameter("SharpenDetail", "锐化细节", 0, 100),
    Parameter("SharpenEdgeMasking", "锐化蒙版", 0, 100),
    Parameter("LuminanceSmoothing", "明亮度降噪", 0, 100),
    Parameter("LuminanceNoiseReductionDetail", "明亮度降噪细节", 0, 100),
    Parameter("LuminanceNoiseReductionContrast", "明亮度降噪对比度", 0, 100),
    Parameter("ColorNoiseReduction", "颜色降噪", 0, 100),
    Parameter("ColorNoiseReductionDetail", "颜色降噪细节", 0, 100),
    Parameter("ColorNoiseReductionSmoothness", "颜色降噪平滑度", 0, 100),
    Parameter("LensManualDistortionAmount", "镜头扭曲度", -100, 100),
    Parameter("VignetteAmount", "镜头暗角量", -100, 100),
    Parameter("VignetteMidpoint", "镜头暗角中点", 0, 100),
    Parameter("DefringePurpleAmount", "紫色去边量", 0, 20),
    Parameter("DefringePurpleHueLo", "紫色去边色相下限", 0, 100),
    Parameter("DefringePurpleHueHi", "紫色去边色相上限", 0, 100),
    Parameter("DefringeGreenAmount", "绿色去边量", 0, 20),
    Parameter("DefringeGreenHueLo", "绿色去边色相下限", 0, 100),
    Parameter("DefringeGreenHueHi", "绿色去边色相上限", 0, 100),
    Parameter("LensProfileDistortionScale", "镜头配置扭曲缩放", 0, 200),
    Parameter("LensProfileVignettingScale", "镜头配置暗角缩放", 0, 200),
    Parameter("GrainAmount", "颗粒量", 0, 100),
    Parameter("GrainSize", "颗粒大小", 0, 100),
    Parameter("GrainFrequency", "颗粒粗糙度", 0, 100),
    Parameter("ShadowTint", "校准阴影色调", -100, 100),
    Parameter("RedHue", "红原色色相", -100, 100),
    Parameter("RedSaturation", "红原色饱和度", -100, 100),
    Parameter("GreenHue", "绿原色色相", -100, 100),
    Parameter("GreenSaturation", "绿原色饱和度", -100, 100),
    Parameter("BlueHue", "蓝原色色相", -100, 100),
    Parameter("BlueSaturation", "蓝原色饱和度", -100, 100),
    Parameter("GrayMixerRed", "黑白混色红色", -100, 100),
    Parameter("GrayMixerOrange", "黑白混色橙色", -100, 100),
    Parameter("GrayMixerYellow", "黑白混色黄色", -100, 100),
    Parameter("GrayMixerGreen", "黑白混色绿色", -100, 100),
    Parameter("GrayMixerAqua", "黑白混色浅绿色", -100, 100),
    Parameter("GrayMixerBlue", "黑白混色蓝色", -100, 100),
    Parameter("GrayMixerPurple", "黑白混色紫色", -100, 100),
    Parameter("GrayMixerMagenta", "黑白混色洋红色", -100, 100),
    Parameter("CurveRefineSaturation", "曲线饱和度微调", 0, 100),
    Parameter("PerspectiveVertical", "透视垂直", -100, 100),
    Parameter("PerspectiveHorizontal", "透视水平", -100, 100),
    Parameter("PerspectiveRotate", "透视旋转", -10, 10, step=0.1, unit="度"),
    Parameter("PerspectiveAspect", "透视长宽比", -100, 100),
    Parameter("PerspectiveScale", "透视缩放（100=原始）", 85, 115),
    Parameter("PerspectiveX", "透视水平偏移", -100, 100),
    Parameter("PerspectiveY", "透视垂直偏移", -100, 100),
)


@dataclass(frozen=True)
class RelativeWB(Parameter):
    """Relative slider targets, not arithmetic deltas or Kelvin conversions."""

    kind: str = "relative_wb"

    def target_schema(self) -> dict:
        return {"type": "integer", "minimum": self.min, "maximum": self.max,
                "description": "Strict integer target; bool and float are not accepted."}

    def public(self) -> dict:
        return {**super().public(), "target_schema": self.target_schema()}


@dataclass(frozen=True)
class Mode(GroupedParameter):
    name: str
    label: str
    kind: str
    sdk: str = ""
    xmp: str = ""

    def target_schema(self) -> dict:
        if self.kind == "boolean":
            return {"type": "boolean"}
        if self.kind == "toggle":
            return {"type": "integer", "enum": [0, 1],
                    "description": "Strict integer 0 or 1; bool and float are not accepted."}
        return {"type": "string", "minLength": 1, "maxLength": 200,
                "pattern": (r"^[^\s\x00-\x1f\x7f](?:[^\x00-\x1f\x7f]*"
                            r"[^\s\x00-\x1f\x7f])?(?![\s\S])"),
                "description": "Verbatim profile name; no leading/trailing whitespace or controls."}

    def public(self) -> dict:
        return {**asdict(self), "sdk": self.sdk or self.name, "xmp": self.xmp or self.name,
                "target_schema": self.target_schema(),
                "group": self.group, "group_label": self.group_label}


RELATIVE_WB_PARAMETERS = (
    RelativeWB("IncrementalTemperature", "相对色温增量", -100, 100),
    RelativeWB("IncrementalTint", "相对色调增量", -100, 100),
)
MODE_PARAMETERS = (
    Mode("ConvertToGrayscale", "转换为黑白", "boolean"),
    Mode("LensProfileEnable", "启用镜头配置", "toggle"),
    Mode("AutoLateralCA", "移除色差", "toggle"),
    Mode("CameraProfile", "相机配置文件", "string"),
)
ABSOLUTE_WB_NAMES = ("Temp", "Tint")
RELATIVE_WB_NAMES = tuple(p.name for p in RELATIVE_WB_PARAMETERS)


@dataclass(frozen=True)
class Curve(GroupedParameter):
    """Independent curve definition; never part of the numeric PARAMETERS tuple."""

    name: str
    label: str
    sdk: str = ""
    xmp: str = ""

    def target_schema(self) -> dict:
        return {
            "type": "array", "items": {"type": "number", "minimum": 0, "maximum": 255},
            "minItems": MIN_POINTS * 2, "maxItems": MAX_POINTS * 2,
            "description": "Flat [x0, y0, ...] finite non-bool numbers; even length; "
                           "x0=0, xn=255; free endpoint y in 0..255; strictly increasing x, "
                           "nondecreasing y. Palantir conservative write policy "
                           "applies only to targets, "
                           "not official Lightroom limits; enforced by validate_targets. "
                           "Current/historical curves use strict SDK/XMP representation reads "
                           "without automatic repair.",
        }

    def public(self) -> dict:
        return {**asdict(self), "sdk": self.sdk or self.name, "xmp": self.xmp or self.name,
                "target_schema": self.target_schema(),
                "group": self.group, "group_label": self.group_label}


CURVE_PARAMETERS = tuple(Curve(name, label) for name, label in zip(
    CURVE_NAMES, ("复合曲线", "红通道曲线", "绿通道曲线", "蓝通道曲线"), strict=True))
ALL_PARAMETERS = (*PARAMETERS, *CURVE_PARAMETERS, *RELATIVE_WB_PARAMETERS, *MODE_PARAMETERS)


def finite(value: object) -> bool:
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def mode_value_valid(definition: Mode, value: object) -> bool:
    """Strict decoded SDK/request types; never coerce or repair a profile name."""
    if definition.kind == "boolean":
        return type(value) is bool
    if definition.kind == "toggle":
        return type(value) is int and value in (0, 1)
    return (type(value) is str and 1 <= len(value) <= 200 and value == value.strip()
            and all(ord(char) >= 32 and ord(char) != 127 for char in value))


def read_mode(definition: Mode, value: object):
    """Decode only strict SDK types or the fixed XMP True/False and 0/1 lexemes."""
    if type(value) is str:
        if definition.kind == "boolean" and value in ("True", "False"):
            value = value == "True"
        elif definition.kind == "toggle" and value in ("0", "1"):
            value = int(value)
    if not mode_value_valid(definition, value):
        raise ValueError(f"{definition.name}: 非法 {definition.kind} 值；不允许隐式转换或修复")
    return value


def read_number(value: object):
    """Decode the shared ASCII numeric grammar without target range/step filtering."""
    if isinstance(value, str):
        if not DEVELOP_NUMBER.fullmatch(value):
            raise ValueError("需要合法的有限数字字符串，不接受结构、布尔或隐式类型转换")
        try:
            value = float(value)
        except (ValueError, OverflowError) as exc:
            raise ValueError("需要合法的有限数字") from exc
    if not finite(value):
        raise ValueError("需要合法的有限数字")
    return value


def validate_wb_request(targets: dict) -> None:
    """Reject mixed WB vocabularies by key presence, even for invalid/no-op targets."""
    if any(name in targets for name in ABSOLUTE_WB_NAMES) and any(
        name in targets for name in RELATIVE_WB_NAMES
    ):
        raise ValueError("同一请求绝对白平衡 Temp/Tint 与相对白平衡 "
                         "IncrementalTemperature/IncrementalTint 互斥冲突")


def current_value_valid(name: str, value: object) -> bool:
    """Check a decoded snapshot value, not whether it is a safe write target.

    Original scalars remain finite numbers; relative WB additionally requires
    -100..100 (not integer targets). Modes require strict decoded SDK types.
    Curves use D31 SDK representation without endpoint/count/monotonicity policy.
    Unknown/supporting names fail; WB pair availability is checked by current_params.
    """
    if name in CURVES:
        try:
            sdk_curve(value)
        except CurveError:
            return False
        return True
    if name in RELATIVE_WB_NAMES:
        return finite(value) and -100 <= value <= 100
    for definition in MODE_PARAMETERS:
        if definition.name == name:
            return mode_value_valid(definition, value)
    return any(definition.name == name for definition in PARAMETERS) and finite(value)


def current_params(raw: dict) -> dict:
    """Readable projection with scalar XMP decoding, no defaults or curve write policy."""
    current = {}
    for definition in (*PARAMETERS, *RELATIVE_WB_PARAMETERS):
        try:
            current[definition.name] = read_number(raw.get(definition.xmp or definition.name))
        except ValueError:
            continue
    if (not 2000 <= current.get("Temp", 0) <= 50000
            or not -150 <= current.get("Tint", float("inf")) <= 150
            or "IncrementalTemperature" in raw or "IncrementalTint" in raw):
        current.pop("Temp", None)
        current.pop("Tint", None)
    if ("Temperature" in raw or "Tint" in raw
            or not all(name in current and -100 <= current[name] <= 100
                       for name in RELATIVE_WB_NAMES)):
        for name in RELATIVE_WB_NAMES:
            current.pop(name, None)
    for definition in MODE_PARAMETERS:
        try:
            current[definition.name] = read_mode(
                definition, raw.get(definition.xmp or definition.name))
        except ValueError:
            continue
    for definition in CURVE_PARAMETERS:
        name = definition.xmp or definition.name
        if name in raw:
            try:
                current[definition.name] = read_curve(name, raw[name])
            except CurveError:
                continue  # Unreadable channels are never defaulted or made editable.
    return current


def _observation_value(value):
    """Detached bounded JSON; identical to Params.lua observationValue, no coercion."""
    nodes, text_bytes = 0, 0

    def visit(item, depth):
        nonlocal nodes, text_bytes
        nodes += 1
        if depth > 4 or nodes > 256:
            raise ValueError("observation budget")
        if type(item) is str:
            if len(item) > 1024 or any(ord(c) < 32 or ord(c) == 127 for c in item):
                raise ValueError("unsafe text")
            size = len(item.encode("utf-8"))
            text_bytes += size
            if size > 1024 or text_bytes > 8192:
                raise ValueError("text budget")
            return item
        if item is None or type(item) is bool or finite(item):
            return item
        if type(item) is list and len(item) <= 256:
            return [visit(child, depth + 1) for child in item]
        if type(item) is dict and len(item) <= 256:
            result = {}
            for key, child in item.items():
                if type(key) is not str:
                    raise ValueError("invalid key")
                result[visit(key, depth + 1)] = visit(child, depth + 1)
            return result
        raise ValueError("unsafe structure")

    return visit(value, 0)


def profile_observations(settings: dict) -> dict:
    """Observation only, not write availability or proof of host support.

    Missing keys are unavailable; present null/malformed/over-budget values are
    unknown without a value. Unknown vendor names/keys remain verbatim JSON data.
    """
    result = {"read_only": True, "host_verified": False}
    for name in ("CameraProfile", "Look"):
        value = settings.get(name)
        entry = {"status": "unknown" if name in settings else "unavailable"}
        candidate = (mode_value_valid(MODE_PARAMETERS[3], value) if name == "CameraProfile"
                     else type(value) in (dict, list) or type(value) is str and bool(value))
        if candidate:
            try:
                observed = _observation_value(value)
            except (ValueError, RecursionError):
                pass
            else:
                entry.update(status="available", value=observed)
        result[name] = entry
    return result


def profile_observations_valid(observed, settings: dict) -> bool:
    """Exact optional receipt block; bool != number, no extra keys or hidden values."""
    def equal(actual, expected):
        if finite(expected):
            return finite(actual) and actual == expected
        if type(actual) is not type(expected):
            return False
        if type(expected) is dict:
            return actual.keys() == expected.keys() and all(
                equal(actual[k], v) for k, v in expected.items())
        if type(expected) is list:
            return len(actual) == len(expected) and all(
                equal(a, b) for a, b in zip(actual, expected, strict=True))
        return actual == expected

    # Recurse only over the trusted bounded projection, never the supplied tree.
    return equal(observed, profile_observations(settings))


def _validate_target(definition: Parameter | Curve | Mode, value: object):
    """One authoritative static target contract, shared by writes and dry runs."""
    name = definition.name
    if isinstance(definition, Curve):
        try:
            return write_curve(value)
        except CurveError as exc:
            raise ValueError(f"{name}: 无效曲线：{exc}") from exc
    if isinstance(definition, Mode):
        if not mode_value_valid(definition, value):
            raise ValueError(f"{name}: value 必须符合严格 {definition.kind} 类型及范围")
        return value
    if isinstance(definition, RelativeWB) and type(value) is not int:
        raise ValueError(f"{name}: value 必须是 -100..100 的严格整数（不接受 bool/float）")
    if not finite(value):
        raise ValueError(f"{name}: value 必须是有限数字")
    if not definition.min <= value <= definition.max:
        raise ValueError(f"{name}: 超出范围 {definition.min}..{definition.max}")
    if not definition.accepts_step(value):
        raise ValueError(f"{name}: 不符合步长 {definition.step}")
    return value


def validate_targets(targets: dict, raw: dict) -> dict:
    """Return explicit XMP writes, including Lua's white-balance supporting fields.

    MCP receives a target dictionary, not an AI analysis/confidence/edits plan.
    An invalid member rejects the entire request (never silently applies a subset).
    """
    available = ", ".join(p.name for p in ALL_PARAMETERS)

    def reject(reason: str) -> None:
        raise ValueError(f"{reason}；可用参数：{available}")

    if not isinstance(targets, dict):
        reject("params 必须是目标参数字典")
    try:
        validate_wb_request(targets)
    except ValueError as exc:
        reject(str(exc))
    definitions = {p.name: p for p in ALL_PARAMETERS}
    current = current_params(raw)
    fields = {}
    for name, value in targets.items():
        definition = definitions.get(name)
        if definition is None:
            reject(f"参数不在 {len(PARAMETERS)} 项标量白名单、4 项曲线、"
                   "2 项相对白平衡或 4 项模式白名单内")
        try:
            target = _validate_target(definition, value)
        except ValueError as exc:
            reject(str(exc))
        if isinstance(definition, Curve):
            numbers = target
            if name not in current:
                reject(f"{name}: 当前照片无法安全读取此曲线")
            curve_name = raw.get(CURVE_NAME)
            if not isinstance(curve_name, str) or not curve_name.strip():
                reject(f"{name}: 当前照片无法安全读取 {CURVE_NAME}")
            if not scope_equal(name, numbers, current[name]) or curve_name != "Custom":
                # Keep the requested channel even for a name-only semantic change,
                # just like Lua's accepted edit / toSettings fields and SDK receipt.
                fields[definition.xmp or name] = numbers
                fields[CURVE_NAME] = "Custom"
            continue
        if name not in current:
            reject(f"{name}: 当前照片无法安全读取此参数（白平衡必须为完整且不混合的同类配对）")
        if value != current[name]:
            fields[definition.xmp or name] = value
    if "Temperature" in fields or "Tint" in fields:
        fields.setdefault("Temperature", current["Temp"])
        fields.setdefault("Tint", current["Tint"])
        fields["WhiteBalance"] = "Custom"
    if any(name in fields for name in RELATIVE_WB_NAMES):
        for name in RELATIVE_WB_NAMES:
            fields.setdefault(name, current[name])
        fields["WhiteBalance"] = "Custom"
    return fields


def plan_check(params: dict, raw: dict | None = None) -> dict:
    """Offline diagnostics only: no file access, write authorization or LR observation.

    With a sidecar snapshot, also require the existing write validator's readable
    current values. Without one, validate only targets; never synthesize a snapshot.
    """
    if not isinstance(params, dict):
        raise ValueError("params 必须是目标参数字典")
    definitions = {p.name: p for p in ALL_PARAMETERS}
    current = current_params(raw) if raw is not None else None
    valid, rejected, confirmations = [], [], []
    wb_error = None
    try:
        validate_wb_request(params)
    except ValueError as exc:
        wb_error = str(exc)
    for name, value in params.items():
        definition = definitions.get(name)
        try:
            if definition is None:
                if name in {"WhiteBalance", CURVE_NAME}:
                    raise ValueError("辅助支持字段不可直接写入；由合法目标派生")
                raise ValueError("未知参数；仅接受 111 项标量、4 项曲线、"
                                 "2 项相对白平衡与 4 项模式白名单")
            if wb_error and name in (*ABSOLUTE_WB_NAMES, *RELATIVE_WB_NAMES):
                raise ValueError(wb_error)
            target = _validate_target(definition, value)
            if raw is not None:
                if name in {"Temp", "Tint"} and any(
                    key in raw for key in ("IncrementalTemperature", "IncrementalTint")
                ):
                    raise ValueError("绝对白平衡与 IncrementalTemperature/IncrementalTint 冲突")
                fields = validate_targets({name: target}, raw)
        except ValueError as exc:
            rejected.append({"param": name, "reason": str(exc)})
            continue
        curve = isinstance(definition, Curve)
        item = {"param": name, "group": definition.group,
                "kind": "curve" if curve else getattr(definition, "kind", "scalar"),
                "target": target}
        if current is not None:
            item.update(current=current[name], changed=(definition.xmp or name) in fields)
        valid.append(item)
        if curve:
            confirmations.append(f"{name}（{definition.label}）：{len(target) // 2} 点，需人工确认")
    names = [item["param"] for item in valid]
    advisories = []
    effective = {**(current or {}), **{item["param"]: item["target"] for item in valid}}
    if (any(name.startswith("GrayMixer") for name in names)
            and effective.get("ConvertToGrayscale") is not True):
        advisories.append("GrayMixer* 依赖黑白模式；建议 ConvertToGrayscale=true")
    if (any(name.startswith("LensProfile") and name.endswith("Scale") for name in names)
            and effective.get("LensProfileEnable") != 1):
        advisories.append("LensProfile*Scale 依赖镜头配置启用；建议 LensProfileEnable=1")
    if confirmations and any(name.startswith("Parametric") for name in names):
        advisories.append("Parametric* 与点曲线同时使用会产生叠加效应，请核对最终影调")
    if len({"Temp", "Tint"}.intersection(names)) == 1:
        advisories.append("Temp/Tint 白平衡联动配对：实际变化时固定另一分量"
                          "并派生 WhiteBalance=Custom")
    if len(set(RELATIVE_WB_NAMES).intersection(names)) == 1:
        advisories.append("IncrementalTemperature/IncrementalTint 白平衡联动配对："
                          "实际变化时固定另一分量并派生 WhiteBalance=Custom；不是累加 delta")
    if raw is None:
        advisories.append("仅静态契约预检；未读取当前值，实际写入仍须校验当前参数可读性与白平衡状态")
    return {
        "ok": not rejected and bool(valid), "read_only": True, "writes_performed": False,
        "valid": valid, "rejected": rejected,
        "requires_human_confirmation": bool(confirmations), "confirmation_reasons": confirmations,
        "max_plan_items": MAX_PLAN_ITEMS, "needs_batching": len(valid) > MAX_PLAN_ITEMS,
        "batches": [names[index:index + MAX_PLAN_ITEMS]
                    for index in range(0, len(names), MAX_PLAN_ITEMS)],
        "advisories": advisories,
    }


def list_params(writes_enabled: bool = False, group: str | None = None) -> dict:
    if group is not None and group not in GROUP_LABELS:
        raise ValueError(f"未知 group：{group}；合法组名：{', '.join(GROUP_LABELS)}")
    return {
        "source": "LRDevelopAgent.lrplugin/Params.lua (XmpEdit.lua uses Params.definition)",
        "parameters": [p.public() for p in PARAMETERS if group is None or p.group == group],
        "curve_parameters": [p.public() for p in CURVE_PARAMETERS
                             if group is None or p.group == group],
        "relative_wb_parameters": [p.public() for p in RELATIVE_WB_PARAMETERS
                                   if group is None or p.group == group],
        "mode_parameters": [p.public() for p in MODE_PARAMETERS
                            if group is None or p.group == group],
        "groups": [{"id": identifier, "label": label,
                    "count": sum(p.group == identifier for p in ALL_PARAMETERS)}
                   for identifier, label, _ in GROUPS],
        "writes_enabled": writes_enabled,
        "semantics": {
            "values": "absolute targets, not deltas",
            "white_balance": "Temp/Tint 实际变化时配对固定，并联动 WhiteBalance=Custom；同值不写入",
            "relative_white_balance": "IncrementalTemperature/IncrementalTint 为 -100..100 "
                                      "严格整数目标（非累加 delta），不换算为绝对开尔文；"
                                      "实际变化时配对固定并派生 WhiteBalance=Custom，同值不写；"
                                      "请求及当前值均不允许与绝对白平衡混合",
            "modes": "ConvertToGrayscale 为严格 bool；LensProfileEnable/AutoLateralCA "
                     "为严格整数 0/1；CameraProfile 为原样的 1..200 字符非空字符串，"
                     "无前后空白或控制字符；均要求当前值可读，不补默认值",
            "supporting_fields": ["WhiteBalance", CURVE_NAME],
            "curves": "四通道独立 flat 数组；保留未请求通道；曲线变化或同值但名称非 Custom 时"
                      "保留请求通道并派生 ToneCurveName2012=Custom，名称不可直接请求写入",
            "curve_write_policy": "Palantir 保守约束（非 Lightroom 官方限制）：2..64 点，"
                                  "0..255，首末 x 固定 0/255、端点 y 自由，x 严格递增、y 非递减；"
                                  "仅目标曲线需符合；"
                                  "当前/历史曲线只做严格 SDK/XMP 表示读取，不自动修复",
        },
    }
