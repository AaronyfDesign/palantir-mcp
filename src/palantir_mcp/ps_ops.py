"""Adobe Photoshop MCP operations: strict parameter validation and export path sandbox.

All write operations are non-destructive by default:
- Color/tone edits target adjustment layers or Camera Raw Smart Filters on Smart Objects.
- Original pixel/background layers are never directly destructively flattened or deleted.
- Export targets must resolve strictly inside configured allow_roots without symlink escapes
  and refuse overwriting existing files unless explicitly confirmed.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
from pathlib import Path
from typing import Any

from ._compat import IS_WINDOWS

CONTRACT_VERSION: str = "palantir-ps-contract-v1"
HOST_ID: str = "photoshop"
DEFAULT_PS_BRIDGE_PORT: int = 8770

READ_ACTIONS: tuple[str, ...] = (
    "status",
    "doc_info",
    "layer_tree",
    "history_list",
    "selection_info",
    "export_preview",
    "result",
)

WRITE_ACTIONS: tuple[str, ...] = (
    "adjustment_create",
    "adjustment_update",
    "layer_to_smart_object",
    "acr_filter_apply",
    "layer_manage",
    "selection_op",
    "mask_op",
    "canvas_transform",
    "history_snapshot",
    "spot_heal_spots",
    "export_document",
)

ACTIONS: tuple[str, ...] = (
    "status",
    "doc_info",
    "layer_tree",
    "history_list",
    "selection_info",
    "export_preview",
    "result",
    "adjustment_create",
    "adjustment_update",
    "layer_to_smart_object",
    "acr_filter_apply",
    "layer_manage",
    "selection_op",
    "mask_op",
    "canvas_transform",
    "history_snapshot",
    "spot_heal_spots",
    "export_document",
)
TOKEN_ACTIONS: frozenset[str] = frozenset(WRITE_ACTIONS)
WORKER_READ_ACTIONS: frozenset[str] = frozenset(
    a for a in READ_ACTIONS if a not in {"status", "result"}
)

REQUEST_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,80}$")
CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")

BLEND_MODES: frozenset[str] = frozenset({
    "normal",
    "passThrough",
    "multiply",
    "screen",
    "overlay",
    "softLight",
    "hardLight",
    "darken",
    "lighten",
    "colorDodge",
    "colorBurn",
    "linearDodge",
    "linearBurn",
    "linearLight",
    "vividLight",
    "pinLight",
    "difference",
    "exclusion",
    "hue",
    "saturation",
    "color",
    "luminosity",
})

ADJUSTMENT_TYPES: tuple[str, ...] = (
    "curves",
    "levels",
    "exposure",
    "hue_saturation",
    "color_balance",
    "selective_color",
    "vibrance",
    "black_and_white",
    "photo_filter",
    "brightness_contrast",
    "gradient_map",
)

ADJUSTMENT_TYPE_SET: frozenset[str] = frozenset(ADJUSTMENT_TYPES)

CURVE_CHANNELS: frozenset[str] = frozenset({"composite", "red", "green", "blue"})
LEVELS_CHANNELS: frozenset[str] = frozenset({"composite", "red", "green", "blue"})
SELECTIVE_COLOR_RANGES: frozenset[str] = frozenset({
    "reds", "yellows", "greens", "cyans", "blues", "magentas", "whites", "neutrals", "blacks",
})
BW_CHANNELS: tuple[str, ...] = ("red", "yellow", "green", "cyan", "blue", "magenta")
PHOTO_FILTER_PRESETS: frozenset[str] = frozenset({
    "warming_85", "warming_lba", "warming_81",
    "cooling_80", "cooling_lbb", "cooling_82",
    "red", "orange", "yellow", "green", "cyan", "blue", "violet", "magenta",
    "sepia", "deep_red", "deep_blue", "deep_emerald", "deep_yellow", "underwater",
    "custom",
})

# Bounded Camera Raw Smart Filter parameter ranges (strict numeric targets, no bool).
ACR_PARAM_BOUNDS: dict[str, tuple[float, float]] = {
    "Exposure": (-5.0, 5.0),
    "Contrast": (-100.0, 100.0),
    "Highlights": (-100.0, 100.0),
    "Shadows": (-100.0, 100.0),
    "Whites": (-100.0, 100.0),
    "Blacks": (-100.0, 100.0),
    "Texture": (-100.0, 100.0),
    "Clarity": (-100.0, 100.0),
    "Dehaze": (-100.0, 100.0),
    "Vibrance": (-100.0, 100.0),
    "Saturation": (-100.0, 100.0),
    "Temperature": (-100.0, 100.0),
    "Tint": (-100.0, 100.0),
    "Sharpness": (0.0, 150.0),
    "SharpenRadius": (0.5, 3.0),
    "SharpenDetail": (0.0, 100.0),
    "SharpenEdgeMasking": (0.0, 100.0),
    "LuminanceSmoothing": (0.0, 100.0),
    "ColorNoiseReduction": (0.0, 100.0),
    "GrainAmount": (0.0, 100.0),
    "GrainSize": (0.0, 100.0),
    "GrainFrequency": (0.0, 100.0),
    "PostCropVignetteAmount": (-100.0, 100.0),
}

LAYER_MANAGE_OPS: frozenset[str] = frozenset({
    "create_empty",
    "duplicate",
    "rename",
    "set_visibility",
    "set_opacity",
    "set_blend_mode",
    "set_blend_if",
    "group",
    "reorder",
})

BLEND_IF_CHANNELS: frozenset[str] = frozenset({"gray", "red", "green", "blue"})

SELECTION_OPS: frozenset[str] = frozenset({
    "select_subject",
    "select_sky",
    "select_color_range",
    "feather",
    "expand",
    "contract",
    "invert",
    "deselect",
})

COLOR_RANGE_MODES: frozenset[str] = frozenset({"skin_tones", "sampled_color"})

MASK_OPS: frozenset[str] = frozenset({
    "add_reveal_all",
    "add_hide_all",
    "add_from_selection",
    "invert",
    "set_enabled",
    "set_density_feather",
    "linear_gradient",
    "radial_gradient",
    "paint_dabs",
})

CANVAS_TRANSFORM_OPS: frozenset[str] = frozenset({
    "crop",
    "straighten",
    "rotate_90_cw",
    "rotate_90_ccw",
    "rotate_180",
    "flip_horizontal",
    "flip_vertical",
})

HISTORY_SNAPSHOT_OPS: frozenset[str] = frozenset({"create", "revert"})

EXPORT_FORMAT_SUFFIXES: dict[str, frozenset[str]] = {
    "psd": frozenset({".psd"}),
    "jpeg": frozenset({".jpg", ".jpeg"}),
    "png": frozenset({".png"}),
    "tiff": frozenset({".tif", ".tiff"}),
}

EXPORT_COLOR_PROFILES: frozenset[str] = frozenset({
    "srgb", "display_p3", "adobe_rgb", "preserve",
})

MAX_PREVIEW_EDGE = 1280
MIN_PREVIEW_EDGE = 256
MAX_PREVIEW_BYTES = 524288

# Pure static literal contract metadata (AST-extractable via ast.literal_eval
# with zero runtime imports for downstream contract sync tools).
CONTRACT_SPEC: dict[str, Any] = {
    "contract_version": "palantir-ps-contract-v1",
    "host_id": "photoshop",
    "default_bridge_port": 8770,
    "non_destructive_default": True,
    "read_actions": (
        "status",
        "doc_info",
        "layer_tree",
        "history_list",
        "selection_info",
        "export_preview",
        "result",
    ),
    "write_actions": (
        "adjustment_create",
        "adjustment_update",
        "layer_to_smart_object",
        "acr_filter_apply",
        "layer_manage",
        "selection_op",
        "mask_op",
        "canvas_transform",
        "history_snapshot",
        "spot_heal_spots",
        "export_document",
    ),
    "actions": (
        "status",
        "doc_info",
        "layer_tree",
        "history_list",
        "selection_info",
        "export_preview",
        "result",
        "adjustment_create",
        "adjustment_update",
        "layer_to_smart_object",
        "acr_filter_apply",
        "layer_manage",
        "selection_op",
        "mask_op",
        "canvas_transform",
        "history_snapshot",
        "spot_heal_spots",
        "export_document",
    ),
    "adjustment_types": (
        "curves",
        "levels",
        "exposure",
        "hue_saturation",
        "color_balance",
        "selective_color",
        "vibrance",
        "black_and_white",
        "photo_filter",
        "brightness_contrast",
        "gradient_map",
    ),
    "blend_modes": (
        "normal",
        "passThrough",
        "multiply",
        "screen",
        "overlay",
        "softLight",
        "hardLight",
        "darken",
        "lighten",
        "colorDodge",
        "colorBurn",
        "linearDodge",
        "linearBurn",
        "linearLight",
        "vividLight",
        "pinLight",
        "difference",
        "exclusion",
        "hue",
        "saturation",
        "color",
        "luminosity",
    ),
    "curve_channels": ("composite", "red", "green", "blue"),
    "levels_channels": ("composite", "red", "green", "blue"),
    "selective_color_ranges": (
        "reds",
        "yellows",
        "greens",
        "cyans",
        "blues",
        "magentas",
        "whites",
        "neutrals",
        "blacks",
    ),
    "bw_channels": ("red", "yellow", "green", "cyan", "blue", "magenta"),
    "photo_filter_presets": (
        "warming_85",
        "warming_lba",
        "warming_81",
        "cooling_80",
        "cooling_lbb",
        "cooling_82",
        "red",
        "orange",
        "yellow",
        "green",
        "cyan",
        "blue",
        "violet",
        "magenta",
        "sepia",
        "deep_red",
        "deep_blue",
        "deep_emerald",
        "deep_yellow",
        "underwater",
        "custom",
    ),
    "acr_param_bounds": {
        "Exposure": (-5.0, 5.0),
        "Contrast": (-100.0, 100.0),
        "Highlights": (-100.0, 100.0),
        "Shadows": (-100.0, 100.0),
        "Whites": (-100.0, 100.0),
        "Blacks": (-100.0, 100.0),
        "Texture": (-100.0, 100.0),
        "Clarity": (-100.0, 100.0),
        "Dehaze": (-100.0, 100.0),
        "Vibrance": (-100.0, 100.0),
        "Saturation": (-100.0, 100.0),
        "Temperature": (-100.0, 100.0),
        "Tint": (-100.0, 100.0),
        "Sharpness": (0.0, 150.0),
        "SharpenRadius": (0.5, 3.0),
        "SharpenDetail": (0.0, 100.0),
        "SharpenEdgeMasking": (0.0, 100.0),
        "LuminanceSmoothing": (0.0, 100.0),
        "ColorNoiseReduction": (0.0, 100.0),
        "GrainAmount": (0.0, 100.0),
        "GrainSize": (0.0, 100.0),
        "GrainFrequency": (0.0, 100.0),
        "PostCropVignetteAmount": (-100.0, 100.0),
    },
    "layer_manage_ops": (
        "create_empty",
        "duplicate",
        "rename",
        "set_visibility",
        "set_opacity",
        "set_blend_mode",
        "set_blend_if",
        "group",
        "reorder",
    ),
    "selection_ops": (
        "select_subject",
        "select_sky",
        "select_color_range",
        "feather",
        "expand",
        "contract",
        "invert",
        "deselect",
    ),
    "mask_ops": (
        "add_reveal_all",
        "add_hide_all",
        "add_from_selection",
        "invert",
        "set_enabled",
        "set_density_feather",
        "linear_gradient",
        "radial_gradient",
        "paint_dabs",
    ),
    "canvas_transform_ops": (
        "crop",
        "straighten",
        "rotate_90_cw",
        "rotate_90_ccw",
        "rotate_180",
        "flip_horizontal",
        "flip_vertical",
    ),
    "history_snapshot_ops": ("create", "revert"),
    "export_format_suffixes": {
        "psd": (".psd",),
        "jpeg": (".jpg", ".jpeg"),
        "png": (".png",),
        "tiff": (".tif", ".tiff"),
    },
    "export_color_profiles": ("srgb", "display_p3", "adobe_rgb", "preserve"),
    "preview_limits": {
        "min_edge": 256,
        "max_edge": 1280,
        "max_bytes": 524288,
    },
}


class PSOpsValidationError(ValueError):
    """Structured fail-closed validation error with stable machine code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _fail(message: str, code: str = "invalid_params") -> None:
    raise PSOpsValidationError(code, message)


def _strict_bool(value: Any, name: str) -> bool:
    if type(value) is not bool:
        _fail(f"{name} 必须是布尔值")
    return value


def _strict_int(value: Any, name: str, lo: int, hi: int) -> int:
    if type(value) is not int or not (lo <= value <= hi):
        _fail(f"{name} 必须是 {lo}..{hi} 之间的整数")
    return value


def _strict_number(value: Any, name: str, lo: float, hi: float) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):
        _fail(f"{name} 必须是有限数字")
    fval = float(value)
    if fval < lo or fval > hi:
        _fail(f"{name} 超出允许范围 [{lo}, {hi}]")
    return fval


def _strict_text(value: Any, name: str, *, max_len: int = 120) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > max_len:
        _fail(f"{name} 必须是 1..{max_len} 字符的非空字符串")
    if CONTROL_CHAR_RE.search(value):
        _fail(f"{name} 不能包含控制字符")
    return value


def _strict_dict(value: Any, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        _fail(f"{name} 必须是 JSON 对象")
    return value


def _reject_extra_keys(data: dict[str, Any], allowed: set[str] | frozenset[str], ctx: str) -> None:
    extra = set(data.keys()) - set(allowed)
    if extra:
        _fail(f"{ctx} 包含未允许字段: {', '.join(sorted(extra))}")


def _validate_curve_points(value: Any, name: str) -> list[list[float]]:
    """Accept 2..64 [x, y] pairs in [0, 255] with strictly increasing x."""
    if not isinstance(value, list) or not (2 <= len(value) <= 64):
        _fail(f"{name} 必须包含 2..64 个 [x, y] 锚点")
    cleaned: list[list[float]] = []
    prev_x = -1.0
    for idx, pt in enumerate(value):
        if not isinstance(pt, list) or len(pt) != 2:
            _fail(f"{name}[{idx}] 必须是二元数组 [x, y]")
        x = _strict_number(pt[0], f"{name}[{idx}].x", 0.0, 255.0)
        y = _strict_number(pt[1], f"{name}[{idx}].y", 0.0, 255.0)
        if x <= prev_x:
            _fail(f"{name} 锚点 x 必须严格递增")
        prev_x = x
        cleaned.append([x, y])
    return cleaned


def _validate_adjustment_params(adj_type: str, params: dict[str, Any]) -> dict[str, Any]:
    if not params:
        _fail(f"{adj_type} 的 params 不能为空")

    if adj_type == "curves":
        _reject_extra_keys(params, CURVE_CHANNELS, "curves.params")
        return {ch: _validate_curve_points(pts, f"curves.{ch}") for ch, pts in params.items()}

    if adj_type == "levels":
        _reject_extra_keys(params, LEVELS_CHANNELS, "levels.params")
        out: dict[str, Any] = {}
        for ch, raw in params.items():
            cfg = _strict_dict(raw, f"levels.{ch}")
            _reject_extra_keys(
                cfg,
                {"input_black", "input_white", "gamma", "output_black", "output_white"},
                f"levels.{ch}",
            )
            if not cfg:
                _fail(f"levels.{ch} 不能为空")
            item: dict[str, Any] = {}
            if "input_black" in cfg:
                item["input_black"] = _strict_int(cfg["input_black"], "input_black", 0, 253)
            if "input_white" in cfg:
                item["input_white"] = _strict_int(cfg["input_white"], "input_white", 2, 255)
            if (
                "input_black" in item
                and "input_white" in item
                and item["input_black"] >= item["input_white"] - 1
            ):
                _fail("levels input_black 必须小于 input_white - 1")
            if "gamma" in cfg:
                item["gamma"] = _strict_number(cfg["gamma"], "gamma", 0.1, 9.99)
            if "output_black" in cfg:
                item["output_black"] = _strict_int(cfg["output_black"], "output_black", 0, 255)
            if "output_white" in cfg:
                item["output_white"] = _strict_int(cfg["output_white"], "output_white", 0, 255)
            out[ch] = item
        return out

    if adj_type == "exposure":
        _reject_extra_keys(params, {"exposure", "offset", "gamma"}, "exposure.params")
        out = {}
        if "exposure" in params:
            out["exposure"] = _strict_number(params["exposure"], "exposure", -20.0, 20.0)
        if "offset" in params:
            out["offset"] = _strict_number(params["offset"], "offset", -0.5, 0.5)
        if "gamma" in params:
            out["gamma"] = _strict_number(params["gamma"], "gamma", 0.01, 9.99)
        return out

    if adj_type == "hue_saturation":
        _reject_extra_keys(
            params, {"hue", "saturation", "lightness", "colorize"}, "hue_saturation.params"
        )
        out = {}
        if "hue" in params:
            out["hue"] = _strict_int(params["hue"], "hue", -180, 180)
        if "saturation" in params:
            out["saturation"] = _strict_int(params["saturation"], "saturation", -100, 100)
        if "lightness" in params:
            out["lightness"] = _strict_int(params["lightness"], "lightness", -100, 100)
        if "colorize" in params:
            out["colorize"] = _strict_bool(params["colorize"], "colorize")
        return out

    if adj_type == "color_balance":
        _reject_extra_keys(
            params,
            {"shadows", "midtones", "highlights", "preserve_luminosity"},
            "color_balance.params",
        )
        out = {}
        for tone in ("shadows", "midtones", "highlights"):
            if tone in params:
                triple = params[tone]
                if not isinstance(triple, list) or len(triple) != 3:
                    _fail(
                        f"color_balance.{tone} 必须是 3 元素数组 "
                        "[cyan_red, magenta_green, yellow_blue]"
                    )
                out[tone] = [
                    _strict_int(triple[0], f"{tone}[0]", -100, 100),
                    _strict_int(triple[1], f"{tone}[1]", -100, 100),
                    _strict_int(triple[2], f"{tone}[2]", -100, 100),
                ]
        if "preserve_luminosity" in params:
            out["preserve_luminosity"] = _strict_bool(
                params["preserve_luminosity"], "preserve_luminosity"
            )
        if not out:
            _fail("color_balance.params 至少需要一项调整")
        return out

    if adj_type == "selective_color":
        _reject_extra_keys(params, {"method", "colors"}, "selective_color.params")
        out = {}
        method = params.get("method", "relative")
        if method not in {"relative", "absolute"}:
            _fail("selective_color.method 仅支持 relative 或 absolute")
        out["method"] = method
        raw_colors = _strict_dict(params.get("colors"), "selective_color.colors")
        if not raw_colors:
            _fail("selective_color.colors 不能为空")
        _reject_extra_keys(raw_colors, SELECTIVE_COLOR_RANGES, "selective_color.colors")
        colors_out: dict[str, dict[str, int]] = {}
        for color_name, raw_cmyk in raw_colors.items():
            cmyk = _strict_dict(raw_cmyk, f"selective_color.colors.{color_name}")
            _reject_extra_keys(
                cmyk, {"cyan", "magenta", "yellow", "black"}, f"selective_color.{color_name}"
            )
            if not cmyk:
                _fail(f"selective_color.colors.{color_name} 不能为空")
            colors_out[color_name] = {
                k: _strict_int(v, f"{color_name}.{k}", -100, 100) for k, v in cmyk.items()
            }
        out["colors"] = colors_out
        return out

    if adj_type == "vibrance":
        _reject_extra_keys(params, {"vibrance", "saturation"}, "vibrance.params")
        out = {}
        if "vibrance" in params:
            out["vibrance"] = _strict_int(params["vibrance"], "vibrance", -100, 100)
        if "saturation" in params:
            out["saturation"] = _strict_int(params["saturation"], "saturation", -100, 100)
        return out

    if adj_type == "black_and_white":
        _reject_extra_keys(
            params,
            set(BW_CHANNELS) | {"tint", "tint_hue", "tint_saturation"},
            "black_and_white.params",
        )
        out = {}
        for ch in BW_CHANNELS:
            if ch in params:
                out[ch] = _strict_int(params[ch], ch, -200, 300)
        if "tint" in params:
            out["tint"] = _strict_bool(params["tint"], "tint")
        if "tint_hue" in params:
            out["tint_hue"] = _strict_int(params["tint_hue"], "tint_hue", 0, 360)
        if "tint_saturation" in params:
            out["tint_saturation"] = _strict_int(
                params["tint_saturation"], "tint_saturation", 0, 100
            )
        return out

    if adj_type == "photo_filter":
        _reject_extra_keys(
            params, {"preset", "color_rgb", "density", "preserve_luminosity"}, "photo_filter.params"
        )
        out = {}
        preset = params.get("preset", "warming_85")
        if not isinstance(preset, str) or preset not in PHOTO_FILTER_PRESETS:
            _fail(f"不支持的 photo_filter.preset: {preset!r}")
        out["preset"] = preset
        if preset == "custom" or "color_rgb" in params:
            rgb = params.get("color_rgb")
            if not isinstance(rgb, list) or len(rgb) != 3:
                _fail("photo_filter.color_rgb 必须是 [r, g, b] 整数数组（0..255）")
            out["color_rgb"] = [
                _strict_int(c, f"color_rgb[{i}]", 0, 255) for i, c in enumerate(rgb)
            ]
        if "density" in params:
            out["density"] = _strict_int(params["density"], "density", 1, 100)
        if "preserve_luminosity" in params:
            out["preserve_luminosity"] = _strict_bool(
                params["preserve_luminosity"], "preserve_luminosity"
            )
        return out

    if adj_type == "brightness_contrast":
        _reject_extra_keys(
            params, {"brightness", "contrast", "use_legacy"}, "brightness_contrast.params"
        )
        out = {}
        if "brightness" in params:
            out["brightness"] = _strict_int(params["brightness"], "brightness", -150, 150)
        if "contrast" in params:
            out["contrast"] = _strict_int(params["contrast"], "contrast", -50, 100)
        if "use_legacy" in params:
            out["use_legacy"] = _strict_bool(params["use_legacy"], "use_legacy")
        return out

    if adj_type == "gradient_map":
        _reject_extra_keys(params, {"stops", "dither", "reverse"}, "gradient_map.params")
        raw_stops = params.get("stops")
        if not isinstance(raw_stops, list) or not (2 <= len(raw_stops) <= 12):
            _fail("gradient_map.stops 必须是包含 2..12 个色标的列表")
        cleaned_stops: list[dict[str, Any]] = []
        prev_loc = -1.0
        for i, item in enumerate(raw_stops):
            stop = _strict_dict(item, f"gradient_map.stops[{i}]")
            _reject_extra_keys(stop, {"location", "color", "midpoint"}, f"gradient_map.stops[{i}]")
            loc = _strict_number(stop.get("location"), f"stops[{i}].location", 0.0, 100.0)
            if loc <= prev_loc:
                _fail("gradient_map.stops 的 location 必须严格递增")
            prev_loc = loc
            rgb = stop.get("color")
            if not isinstance(rgb, list) or len(rgb) != 3:
                _fail(f"stops[{i}].color 必须是 [r, g, b] 整数数组（0..255）")
            entry: dict[str, Any] = {
                "location": loc,
                "color": [
                    _strict_int(c, f"stops[{i}].color[{j}]", 0, 255) for j, c in enumerate(rgb)
                ],
            }
            if "midpoint" in stop:
                entry["midpoint"] = _strict_int(stop["midpoint"], f"stops[{i}].midpoint", 13, 87)
            cleaned_stops.append(entry)
        out = {"stops": cleaned_stops}
        if "dither" in params:
            out["dither"] = _strict_bool(params["dither"], "dither")
        if "reverse" in params:
            out["reverse"] = _strict_bool(params["reverse"], "reverse")
        return out

    _fail(f"不支持的调整图层类型: {adj_type!r}")
    return {}


def _check_no_symlink_components(path: Path) -> None:
    """Walk every existing ancestor and target itself, rejecting any symlink component."""
    if ".." in path.parts:
        _fail("路径禁止包含 '..' 父目录跳转", "path_outside_allow_root")
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current = current / part
        if current.is_symlink():
            _fail(f"拒绝经过或写入符号链接路径: {current}", "symlink_rejected")


def _check_no_symlink_under_root(raw_path: Path, allow_roots: tuple[Path, ...]) -> Path:
    """Reject symlink components inside allow_roots while permitting OS aliases like /tmp."""
    if ".." in raw_path.parts:
        _fail("路径禁止包含 '..' 父目录跳转", "path_outside_allow_root")

    canonical_roots = {r.resolve() for r in allow_roots}
    parts = raw_path.parts
    matched_idx: int | None = None
    matched_canonical_root: Path | None = None

    # Find the deepest prefix of raw_path whose resolved location equals an allowed root.
    prefix = Path(parts[0])
    for idx in range(1, len(parts) + 1):
        if idx > 1:
            prefix = prefix / parts[idx - 1]
        if prefix.exists():
            try:
                resolved = prefix.resolve(strict=True)
            except OSError:
                continue
            if resolved in canonical_roots:
                matched_idx = idx
                matched_canonical_root = resolved

    if matched_idx is None or matched_canonical_root is None:
        _fail("路径不在 --allow-root 授权范围内", "path_outside_allow_root")

    current = matched_canonical_root
    for part in parts[matched_idx:]:
        current = current / part
        if current.is_symlink():
            _fail(f"拒绝经过或写入符号链接路径: {current}", "symlink_rejected")
    return current


def validate_export_path(
    output_path: Any,
    *,
    allow_roots: tuple[Path, ...],
    fmt: str,
    overwrite: bool = False,
) -> str:
    """Strictly validate an export target path inside allow_roots with symlink & overwrite guard."""
    if not allow_roots:
        _fail("导出文件需要显式配置 --allow-root 授权目录", "write_denied")
    if not isinstance(output_path, str) or not output_path or "\x00" in output_path:
        _fail("output_path 必须是非空本地绝对路径")
    if CONTROL_CHAR_RE.search(output_path):
        _fail("output_path 不能包含控制字符")
    raw = Path(output_path).expanduser()
    if not raw.is_absolute():
        _fail("output_path 必须是本地绝对路径")
    if ".." in raw.parts:
        _fail("output_path 禁止包含 '..'", "path_outside_allow_root")
    suffix = raw.suffix.lower()
    expected_suffixes = EXPORT_FORMAT_SUFFIXES.get(fmt)
    if not expected_suffixes or suffix not in expected_suffixes:
        _fail(f"format={fmt} 要求扩展名为 {', '.join(sorted(expected_suffixes or ()))}")

    # Check symlink components inside allow_roots BEFORE resolving so symlinks cannot escape.
    checked = _check_no_symlink_under_root(raw, allow_roots)

    parent = checked.parent
    if not parent.exists() or not parent.is_dir():
        _fail("导出目标父目录不存在或不是目录")

    canonical_parent = parent.resolve(strict=True)
    canonical_target = canonical_parent / checked.name
    canonical_roots = tuple(r.resolve() for r in allow_roots)
    if not any(canonical_target.is_relative_to(root) for root in canonical_roots):
        _fail("导出路径不在 --allow-root 授权范围内", "path_outside_allow_root")

    if canonical_target.exists() or canonical_target.is_symlink():
        if canonical_target.is_symlink():
            _fail("拒绝覆盖符号链接目标", "symlink_rejected")
        st = os.lstat(canonical_target)
        if not stat.S_ISREG(st.st_mode):
            _fail("导出目标已存在且不是普通文件")
        if not overwrite:
            _fail(
                "导出目标文件已存在；默认拒绝覆盖，需显式设置 overwrite=true",
                "export_target_exists",
            )
        if not IS_WINDOWS and st.st_nlink != 1:
            _fail("拒绝覆盖带硬链接的文件", "symlink_rejected")

    return str(canonical_target)


def validate_optional_doc_path(path: Any, *, allow_roots: tuple[Path, ...] = ()) -> str | None:
    """Validate optional document identity path (used to pin active document or query result)."""
    if path is None:
        return None
    if not isinstance(path, str) or not path or "\x00" in path or CONTROL_CHAR_RE.search(path):
        _fail("path 必须是非空本地绝对路径且不含控制字符")
    raw = Path(path).expanduser()
    if not raw.is_absolute() or ".." in raw.parts:
        _fail("path 必须是规范的本地绝对路径")
    if raw.exists() or raw.is_symlink():
        _check_no_symlink_components(raw)
        resolved = raw.resolve(strict=True)
        if allow_roots and not any(resolved.is_relative_to(r.resolve()) for r in allow_roots):
            _fail("文档路径不在 --allow-root 授权范围内", "path_outside_allow_root")
        return str(resolved)
    # Allow canonical spelling even if the file is unsaved/virtual or not yet flushed locally,
    # as long as allow_roots permits the target location when configured.
    if allow_roots:
        parent = raw.parent
        if parent.exists():
            _check_no_symlink_components(parent)
            resolved_parent = parent.resolve(strict=True)
            candidate = resolved_parent / raw.name
            if not any(candidate.is_relative_to(r.resolve()) for r in allow_roots):
                _fail("文档路径不在 --allow-root 授权范围内", "path_outside_allow_root")
            return str(candidate)
        _fail("文档路径不在 --allow-root 授权范围内", "path_outside_allow_root")
    return str(raw)


def validate_ops(
    action: str,
    ops: dict[str, Any] | None,
    *,
    allow_roots: tuple[Path, ...] = (),
) -> dict[str, Any]:
    """Validate and normalize action-specific ops dict (fail-closed)."""
    if action not in ACTIONS:
        _fail(f"未知的 photoshop action: {action!r}")

    data = {} if ops is None else _strict_dict(ops, "ops")

    if action in {"status", "doc_info", "history_list", "selection_info", "result"}:
        if data:
            _fail(f"{action} 不接受 ops 参数")
        return {}

    if action == "layer_tree":
        _reject_extra_keys(data, {"include_hidden", "max_depth"}, "layer_tree.ops")
        out: dict[str, Any] = {}
        if "include_hidden" in data:
            out["include_hidden"] = _strict_bool(data["include_hidden"], "include_hidden")
        if "max_depth" in data:
            out["max_depth"] = _strict_int(data["max_depth"], "max_depth", 1, 32)
        return out

    if action == "export_preview":
        _reject_extra_keys(data, {"max_edge", "quality"}, "export_preview.ops")
        out = {}
        out["max_edge"] = _strict_int(
            data.get("max_edge", 1024), "max_edge", MIN_PREVIEW_EDGE, MAX_PREVIEW_EDGE
        )
        out["quality"] = _strict_int(data.get("quality", 85), "quality", 40, 100)
        return out

    if action == "adjustment_create":
        _reject_extra_keys(
            data,
            {"adjustment_type", "params", "name", "opacity", "blend_mode", "clip_to_below"},
            "adjustment_create.ops",
        )
        adj_type = data.get("adjustment_type")
        if not isinstance(adj_type, str) or adj_type not in ADJUSTMENT_TYPE_SET:
            _fail(f"不支持的 adjustment_type: {adj_type!r}")
        params = _validate_adjustment_params(adj_type, _strict_dict(data.get("params"), "params"))
        out = {"adjustment_type": adj_type, "params": params}
        if "name" in data:
            out["name"] = _strict_text(data["name"], "name", max_len=120)
        if "opacity" in data:
            out["opacity"] = _strict_number(data["opacity"], "opacity", 0.0, 100.0)
        if "blend_mode" in data:
            bm = data["blend_mode"]
            if not isinstance(bm, str) or bm not in BLEND_MODES:
                _fail(f"不支持的 blend_mode: {bm!r}")
            out["blend_mode"] = bm
        if "clip_to_below" in data:
            out["clip_to_below"] = _strict_bool(data["clip_to_below"], "clip_to_below")
        return out

    if action == "adjustment_update":
        _reject_extra_keys(
            data,
            {"layer_id", "adjustment_type", "params", "opacity", "blend_mode"},
            "adjustment_update.ops",
        )
        layer_id = _strict_int(data.get("layer_id"), "layer_id", 1, 2**31 - 1)
        adj_type = data.get("adjustment_type")
        if not isinstance(adj_type, str) or adj_type not in ADJUSTMENT_TYPE_SET:
            _fail(f"不支持的 adjustment_type: {adj_type!r}")
        params = _validate_adjustment_params(adj_type, _strict_dict(data.get("params"), "params"))
        out = {"layer_id": layer_id, "adjustment_type": adj_type, "params": params}
        if "opacity" in data:
            out["opacity"] = _strict_number(data["opacity"], "opacity", 0.0, 100.0)
        if "blend_mode" in data:
            bm = data["blend_mode"]
            if not isinstance(bm, str) or bm not in BLEND_MODES:
                _fail(f"不支持的 blend_mode: {bm!r}")
            out["blend_mode"] = bm
        return out

    if action == "layer_to_smart_object":
        _reject_extra_keys(data, {"layer_id", "layer_ids", "name"}, "layer_to_smart_object.ops")
        has_single = "layer_id" in data
        has_multi = "layer_ids" in data
        if has_single == has_multi:
            _fail("layer_to_smart_object 需要提供 layer_id 或 layer_ids（二选一）")
        out = {}
        if has_single:
            out["layer_id"] = _strict_int(data["layer_id"], "layer_id", 1, 2**31 - 1)
        else:
            raw_ids = data["layer_ids"]
            if not isinstance(raw_ids, list) or not (1 <= len(raw_ids) <= 64):
                _fail("layer_ids 必须是 1..64 个正整数的列表")
            ids = [
                _strict_int(item, f"layer_ids[{i}]", 1, 2**31 - 1)
                for i, item in enumerate(raw_ids)
            ]
            if len(set(ids)) != len(ids):
                _fail("layer_ids 不能包含重复 ID")
            out["layer_ids"] = ids
        if "name" in data:
            out["name"] = _strict_text(data["name"], "name", max_len=120)
        return out

    if action == "acr_filter_apply":
        _reject_extra_keys(data, {"layer_id", "params"}, "acr_filter_apply.ops")
        layer_id = _strict_int(data.get("layer_id"), "layer_id", 1, 2**31 - 1)
        raw_params = _strict_dict(data.get("params"), "params")
        if not raw_params:
            _fail("acr_filter_apply.params 不能为空")
        _reject_extra_keys(raw_params, set(ACR_PARAM_BOUNDS.keys()), "acr_filter_apply.params")
        cleaned: dict[str, float] = {}
        for key, val in raw_params.items():
            lo, hi = ACR_PARAM_BOUNDS[key]
            cleaned[key] = _strict_number(val, f"acr.{key}", lo, hi)
        return {"layer_id": layer_id, "params": cleaned}

    if action == "layer_manage":
        op = data.get("op")
        if not isinstance(op, str) or op not in LAYER_MANAGE_OPS:
            _fail(f"不支持的 layer_manage.op: {op!r}")
        if op == "create_empty":
            _reject_extra_keys(data, {"op", "name", "opacity", "blend_mode"}, "layer_manage")
            out = {"op": op}
            if "name" in data:
                out["name"] = _strict_text(data["name"], "name", max_len=120)
            if "opacity" in data:
                out["opacity"] = _strict_number(data["opacity"], "opacity", 0.0, 100.0)
            if "blend_mode" in data:
                bm = data["blend_mode"]
                if not isinstance(bm, str) or bm not in BLEND_MODES:
                    _fail(f"不支持的 blend_mode: {bm!r}")
                out["blend_mode"] = bm
            return out
        if op == "duplicate":
            _reject_extra_keys(data, {"op", "layer_id", "name"}, "layer_manage")
            out = {
                "op": op,
                "layer_id": _strict_int(data.get("layer_id"), "layer_id", 1, 2**31 - 1),
            }
            if "name" in data:
                out["name"] = _strict_text(data["name"], "name", max_len=120)
            return out
        if op == "rename":
            _reject_extra_keys(data, {"op", "layer_id", "name"}, "layer_manage")
            return {
                "op": op,
                "layer_id": _strict_int(data.get("layer_id"), "layer_id", 1, 2**31 - 1),
                "name": _strict_text(data.get("name"), "name", max_len=120),
            }
        if op == "set_visibility":
            _reject_extra_keys(data, {"op", "layer_id", "visible"}, "layer_manage")
            return {
                "op": op,
                "layer_id": _strict_int(data.get("layer_id"), "layer_id", 1, 2**31 - 1),
                "visible": _strict_bool(data.get("visible"), "visible"),
            }
        if op == "set_opacity":
            _reject_extra_keys(data, {"op", "layer_id", "opacity"}, "layer_manage")
            return {
                "op": op,
                "layer_id": _strict_int(data.get("layer_id"), "layer_id", 1, 2**31 - 1),
                "opacity": _strict_number(data.get("opacity"), "opacity", 0.0, 100.0),
            }
        if op == "set_blend_mode":
            _reject_extra_keys(data, {"op", "layer_id", "blend_mode"}, "layer_manage")
            bm = data.get("blend_mode")
            if not isinstance(bm, str) or bm not in BLEND_MODES:
                _fail(f"不支持的 blend_mode: {bm!r}")
            return {
                "op": op,
                "layer_id": _strict_int(data.get("layer_id"), "layer_id", 1, 2**31 - 1),
                "blend_mode": bm,
            }
        if op == "set_blend_if":
            _reject_extra_keys(
                data,
                {"op", "layer_id", "channel", "this_layer", "underlying_layer"},
                "layer_manage",
            )
            channel = data.get("channel", "gray")
            if not isinstance(channel, str) or channel not in BLEND_IF_CHANNELS:
                _fail(f"set_blend_if.channel 仅支持 {', '.join(sorted(BLEND_IF_CHANNELS))}")
            if "this_layer" not in data and "underlying_layer" not in data:
                _fail("set_blend_if 至少需要提供 this_layer 或 underlying_layer")

            def _blend_band(raw: Any, label: str) -> dict[str, int]:
                band = _strict_dict(raw, label)
                _reject_extra_keys(
                    band, {"black_min", "black_max", "white_min", "white_max"}, label
                )
                bmin = _strict_int(band.get("black_min", 0), f"{label}.black_min", 0, 255)
                bmax = _strict_int(band.get("black_max", bmin), f"{label}.black_max", 0, 255)
                wmax = _strict_int(band.get("white_max", 255), f"{label}.white_max", 0, 255)
                wmin = _strict_int(band.get("white_min", wmax), f"{label}.white_min", 0, 255)
                if not (bmin <= bmax <= wmin <= wmax):
                    _fail(f"{label} 必须满足 black_min <= black_max <= white_min <= white_max")
                return {
                    "black_min": bmin, "black_max": bmax,
                    "white_min": wmin, "white_max": wmax,
                }

            out = {
                "op": op,
                "layer_id": _strict_int(data.get("layer_id"), "layer_id", 1, 2**31 - 1),
                "channel": channel,
            }
            if "this_layer" in data:
                out["this_layer"] = _blend_band(data["this_layer"], "this_layer")
            if "underlying_layer" in data:
                out["underlying_layer"] = _blend_band(data["underlying_layer"], "underlying_layer")
            return out
        if op == "group":
            _reject_extra_keys(data, {"op", "layer_ids", "name"}, "layer_manage")
            raw_ids = data.get("layer_ids")
            if not isinstance(raw_ids, list) or not (1 <= len(raw_ids) <= 64):
                _fail("group.layer_ids 必须是 1..64 个正整数列表")
            ids = [
                _strict_int(item, f"layer_ids[{i}]", 1, 2**31 - 1)
                for i, item in enumerate(raw_ids)
            ]
            if len(set(ids)) != len(ids):
                _fail("group.layer_ids 不能包含重复 ID")
            out = {"op": op, "layer_ids": ids}
            if "name" in data:
                out["name"] = _strict_text(data["name"], "name", max_len=120)
            return out
        if op == "reorder":
            _reject_extra_keys(
                data, {"op", "layer_id", "target_layer_id", "placement"}, "layer_manage"
            )
            placement = data.get("placement")
            if placement not in {"placeBefore", "placeAfter", "placeInside"}:
                _fail("reorder.placement 仅支持 placeBefore、placeAfter 或 placeInside")
            layer_id = _strict_int(data.get("layer_id"), "layer_id", 1, 2**31 - 1)
            target_layer_id = _strict_int(
                data.get("target_layer_id"), "target_layer_id", 1, 2**31 - 1
            )
            if layer_id == target_layer_id:
                _fail("layer_id 与 target_layer_id 不能相同")
            return {
                "op": op,
                "layer_id": layer_id,
                "target_layer_id": target_layer_id,
                "placement": placement,
            }

    if action == "selection_op":
        op = data.get("op")
        if not isinstance(op, str) or op not in SELECTION_OPS:
            _fail(f"不支持的 selection_op.op: {op!r}")
        if op == "select_color_range":
            _reject_extra_keys(
                data, {"op", "mode", "fuzziness", "sampled_rgb", "detect_faces"}, "selection_op"
            )
            mode = data.get("mode")
            if not isinstance(mode, str) or mode not in COLOR_RANGE_MODES:
                _fail(f"select_color_range.mode 仅支持 {', '.join(sorted(COLOR_RANGE_MODES))}")
            fuzziness = _strict_int(data.get("fuzziness", 40), "fuzziness", 0, 200)
            out = {"op": op, "mode": mode, "fuzziness": fuzziness}
            if mode == "skin_tones":
                if "sampled_rgb" in data:
                    _fail("mode=skin_tones 不接受 sampled_rgb")
                if "detect_faces" in data:
                    out["detect_faces"] = _strict_bool(data["detect_faces"], "detect_faces")
                return out
            if "detect_faces" in data:
                _fail("mode=sampled_color 不接受 detect_faces")
            rgb = data.get("sampled_rgb")
            if not isinstance(rgb, list) or len(rgb) != 3:
                _fail("mode=sampled_color 必须提供 sampled_rgb=[r, g, b]（0..255）")
            out["sampled_rgb"] = [
                _strict_int(c, f"sampled_rgb[{i}]", 0, 255) for i, c in enumerate(rgb)
            ]
            return out
        if op in {"feather", "expand", "contract"}:
            _reject_extra_keys(data, {"op", "radius"}, "selection_op")
            return {"op": op, "radius": _strict_number(data.get("radius"), "radius", 0.1, 250.0)}
        _reject_extra_keys(data, {"op"}, "selection_op")
        return {"op": op}

    if action == "mask_op":
        op = data.get("op")
        if not isinstance(op, str) or op not in MASK_OPS:
            _fail(f"不支持的 mask_op.op: {op!r}")
        layer_id = _strict_int(data.get("layer_id"), "layer_id", 1, 2**31 - 1)
        if op in {"add_reveal_all", "add_hide_all", "add_from_selection", "invert"}:
            _reject_extra_keys(data, {"op", "layer_id"}, "mask_op")
            return {"op": op, "layer_id": layer_id}
        if op == "set_enabled":
            _reject_extra_keys(data, {"op", "layer_id", "enabled"}, "mask_op")
            return {
                "op": op,
                "layer_id": layer_id,
                "enabled": _strict_bool(data.get("enabled"), "enabled"),
            }
        if op == "set_density_feather":
            _reject_extra_keys(data, {"op", "layer_id", "density", "feather"}, "mask_op")
            out = {"op": op, "layer_id": layer_id}
            if "density" in data:
                out["density"] = _strict_number(data["density"], "density", 0.0, 100.0)
            if "feather" in data:
                out["feather"] = _strict_number(data["feather"], "feather", 0.0, 250.0)
            if "density" not in out and "feather" not in out:
                _fail("set_density_feather 至少需要 density 或 feather")
            return out
        if op == "linear_gradient":
            _reject_extra_keys(
                data, {"op", "layer_id", "start", "end", "invert", "midpoint"}, "mask_op"
            )
            start = data.get("start")
            end = data.get("end")
            if not isinstance(start, list) or len(start) != 2:
                _fail("linear_gradient.start 必须是归一化二元数组 [x, y]")
            if not isinstance(end, list) or len(end) != 2:
                _fail("linear_gradient.end 必须是归一化二元数组 [x, y]")
            sx = _strict_number(start[0], "start[0]", 0.0, 1.0)
            sy = _strict_number(start[1], "start[1]", 0.0, 1.0)
            ex = _strict_number(end[0], "end[0]", 0.0, 1.0)
            ey = _strict_number(end[1], "end[1]", 0.0, 1.0)
            if abs(sx - ex) < 1e-4 and abs(sy - ey) < 1e-4:
                _fail("linear_gradient 的 start 与 end 不能重合")
            return {
                "op": op,
                "layer_id": layer_id,
                "start": [sx, sy],
                "end": [ex, ey],
                "invert": _strict_bool(data.get("invert", False), "invert"),
                "midpoint": _strict_int(data.get("midpoint", 50), "midpoint", 5, 95),
            }
        if op == "radial_gradient":
            _reject_extra_keys(
                data, {"op", "layer_id", "center", "edge", "invert", "midpoint"}, "mask_op"
            )
            center = data.get("center")
            edge = data.get("edge")
            if not isinstance(center, list) or len(center) != 2:
                _fail("radial_gradient.center 必须是归一化二元数组 [x, y]")
            if not isinstance(edge, list) or len(edge) != 2:
                _fail("radial_gradient.edge 必须是归一化二元数组 [x, y]")
            cx = _strict_number(center[0], "center[0]", 0.0, 1.0)
            cy = _strict_number(center[1], "center[1]", 0.0, 1.0)
            ex = _strict_number(edge[0], "edge[0]", 0.0, 1.0)
            ey = _strict_number(edge[1], "edge[1]", 0.0, 1.0)
            if abs(cx - ex) < 1e-4 and abs(cy - ey) < 1e-4:
                _fail("radial_gradient 的 center 与 edge 不能重合")
            return {
                "op": op,
                "layer_id": layer_id,
                "center": [cx, cy],
                "edge": [ex, ey],
                "invert": _strict_bool(data.get("invert", False), "invert"),
                "midpoint": _strict_int(data.get("midpoint", 50), "midpoint", 5, 95),
            }
        if op == "paint_dabs":
            _reject_extra_keys(data, {"op", "layer_id", "dabs"}, "mask_op")
            raw_dabs = data.get("dabs")
            if not isinstance(raw_dabs, list) or not (1 <= len(raw_dabs) <= 40):
                _fail("paint_dabs.dabs 必须是包含 1..40 个光斑的列表")
            cleaned_dabs: list[dict[str, Any]] = []
            for idx, raw in enumerate(raw_dabs):
                dab = _strict_dict(raw, f"dabs[{idx}]")
                _reject_extra_keys(dab, {"x", "y", "radius", "opacity", "color"}, f"dabs[{idx}]")
                color = dab.get("color", "white")
                if color not in {"white", "black"}:
                    _fail(f"dabs[{idx}].color 仅支持 white 或 black")
                cleaned_dabs.append({
                    "x": _strict_number(dab.get("x"), f"dabs[{idx}].x", 0.0, 1.0),
                    "y": _strict_number(dab.get("y"), f"dabs[{idx}].y", 0.0, 1.0),
                    "radius": _strict_number(dab.get("radius"), f"dabs[{idx}].radius", 0.002, 0.5),
                    "opacity": _strict_number(
                        dab.get("opacity", 25.0), f"dabs[{idx}].opacity", 1.0, 100.0
                    ),
                    "color": color,
                })
            return {"op": op, "layer_id": layer_id, "dabs": cleaned_dabs}

    if action == "canvas_transform":
        op = data.get("op")
        if not isinstance(op, str) or op not in CANVAS_TRANSFORM_OPS:
            _fail(f"不支持的 canvas_transform.op: {op!r}")
        if op == "crop":
            _reject_extra_keys(
                data, {"op", "bounds", "unit", "delete_cropped_pixels"}, "canvas_transform.crop"
            )
            unit = data.get("unit", "normalized")
            if unit not in {"normalized", "pixels"}:
                _fail("crop.unit 仅支持 normalized 或 pixels")
            raw_bounds = _strict_dict(data.get("bounds"), "crop.bounds")
            _reject_extra_keys(raw_bounds, {"left", "top", "right", "bottom"}, "crop.bounds")
            hi = 1.0 if unit == "normalized" else 300000.0
            left = _strict_number(raw_bounds.get("left"), "bounds.left", 0.0, hi)
            top = _strict_number(raw_bounds.get("top"), "bounds.top", 0.0, hi)
            right = _strict_number(raw_bounds.get("right"), "bounds.right", 0.0, hi)
            bottom = _strict_number(raw_bounds.get("bottom"), "bounds.bottom", 0.0, hi)
            if left >= right or top >= bottom:
                _fail("crop.bounds 必须满足 left < right 且 top < bottom")
            delete_pixels = _strict_bool(
                data.get("delete_cropped_pixels", False), "delete_cropped_pixels"
            )
            return {
                "op": op,
                "unit": unit,
                "bounds": {"left": left, "top": top, "right": right, "bottom": bottom},
                "delete_cropped_pixels": delete_pixels,
            }
        if op == "straighten":
            _reject_extra_keys(data, {"op", "angle"}, "canvas_transform.straighten")
            return {"op": op, "angle": _strict_number(data.get("angle"), "angle", -45.0, 45.0)}
        _reject_extra_keys(data, {"op"}, "canvas_transform")
        return {"op": op}

    if action == "history_snapshot":
        op = data.get("op")
        if not isinstance(op, str) or op not in HISTORY_SNAPSHOT_OPS:
            _fail(f"不支持的 history_snapshot.op: {op!r}")
        if op == "create":
            _reject_extra_keys(data, {"op", "name"}, "history_snapshot.create")
            return {"op": op, "name": _strict_text(data.get("name"), "name", max_len=120)}
        _reject_extra_keys(data, {"op", "name", "state_index"}, "history_snapshot.revert")
        has_name = "name" in data
        has_idx = "state_index" in data
        if has_name == has_idx:
            _fail("history_snapshot.revert 需要提供 name 或 state_index（二选一）")
        if has_name:
            return {"op": op, "name": _strict_text(data["name"], "name", max_len=120)}
        return {"op": op, "state_index": _strict_int(data["state_index"], "state_index", 0, 10000)}

    if action == "spot_heal_spots":
        _reject_extra_keys(
            data, {"spots", "layer_name", "feather_px", "mode"}, "spot_heal_spots.ops"
        )
        raw_spots = data.get("spots")
        if not isinstance(raw_spots, list) or not (1 <= len(raw_spots) <= 50):
            _fail("spot_heal_spots.spots 必须是包含 1..50 个污点坐标的列表")
        cleaned_spots: list[dict[str, float]] = []
        for i, item in enumerate(raw_spots):
            spot = _strict_dict(item, f"spots[{i}]")
            _reject_extra_keys(spot, {"x", "y", "radius"}, f"spots[{i}]")
            cleaned_spots.append({
                "x": _strict_number(spot.get("x"), f"spots[{i}].x", 0.0, 1.0),
                "y": _strict_number(spot.get("y"), f"spots[{i}].y", 0.0, 1.0),
                "radius": _strict_number(
                    spot.get("radius", 0.01), f"spots[{i}].radius", 0.001, 0.1
                ),
            })
        mode = data.get("mode", "content_aware")
        if mode != "content_aware":
            _fail("spot_heal_spots.mode 当前仅支持 content_aware")
        out = {
            "spots": cleaned_spots,
            "mode": mode,
            "feather_px": _strict_number(data.get("feather_px", 2.0), "feather_px", 0.0, 20.0),
        }
        if "layer_name" in data:
            out["layer_name"] = _strict_text(data["layer_name"], "layer_name", max_len=120)
        return out

    if action == "export_document":
        _reject_extra_keys(
            data,
            {
                "output_path", "format", "quality", "color_profile",
                "embed_profile", "max_edge", "overwrite",
            },
            "export_document.ops",
        )
        fmt = data.get("format")
        if not isinstance(fmt, str) or fmt not in EXPORT_FORMAT_SUFFIXES:
            _fail(f"export_document.format 仅支持 {', '.join(sorted(EXPORT_FORMAT_SUFFIXES))}")
        overwrite = _strict_bool(data.get("overwrite", False), "overwrite")
        canonical_out = validate_export_path(
            data.get("output_path"), allow_roots=allow_roots, fmt=fmt, overwrite=overwrite
        )
        out = {
            "output_path": canonical_out,
            "format": fmt,
            "overwrite": overwrite,
        }
        if "quality" in data:
            out["quality"] = _strict_int(data["quality"], "quality", 1, 100)
        if "color_profile" in data:
            cp = data["color_profile"]
            if not isinstance(cp, str) or cp not in EXPORT_COLOR_PROFILES:
                _fail(f"不支持的 color_profile: {cp!r}")
            out["color_profile"] = cp
        if "embed_profile" in data:
            out["embed_profile"] = _strict_bool(data["embed_profile"], "embed_profile")
        if "max_edge" in data and data["max_edge"] is not None:
            out["max_edge"] = _strict_int(data["max_edge"], "max_edge", 64, 16384)
        return out

    _fail(f"未处理的 photoshop action: {action!r}")
    return {}


def compute_doc_state_digest(doc_state: dict[str, Any]) -> str:
    """Compute a stable SHA-256 fingerprint for optimistic concurrency token binding."""
    canonical = {
        "doc_id": doc_state.get("doc_id"),
        "history_index": doc_state.get("history_index"),
        "history_name": doc_state.get("history_name"),
        "layer_digest": doc_state.get("layer_digest"),
        "layer_count": doc_state.get("layer_count"),
    }
    raw = json.dumps(canonical, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def request_fingerprint(action: str, path: str | None, ops: dict[str, Any]) -> str:
    """Deterministic fingerprint for idempotent request_id deduplication."""
    raw = json.dumps(
        {"action": action, "path": path, "ops": ops},
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()
