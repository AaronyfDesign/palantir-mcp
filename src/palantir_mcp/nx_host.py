"""Nikon NX Studio native parameter contract and pure host helpers for palantir-mcp.

Contains zero LLM/model dependencies and zero Studio UI session logic. Exposes the
pure-AST-extractable static contract (`CONTRACT_VERSION`, `HOST_ID`, `NX_PARAM_BOUNDS`,
`NX_PARAM_SPECS`, `CONTRACT_SPEC`), validation, and read-only projection helpers.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from .nx_sidecar import (
    ALL_NX_PARAMS,
    RASTER_EXTENSIONS,
    RAW_EXTENSIONS,
    RAW_ONLY_PARAMS,
    NXSidecarError,
    NXSidecarReadResult,
    detect_file_format,
    inspect_nx_sidecar,
    read_nx_sidecar,
    sidecar_path,
    write_nx_sidecar,
)

CONTRACT_VERSION: str = "palantir-nx-contract-v1"
HOST_ID: str = "nx-studio"
DEFAULT_NX_BRIDGE_PORT = 8769
DEFAULT_NX_STUDIO_PORT = 8768


@dataclass(frozen=True)
class NXParameter:
    name: str
    label: str
    group: str
    group_label: str
    min: float
    max: float
    step: float
    unit: str
    raw_only: bool = False
    note: str = ""


NX_GROUPS: tuple[tuple[str, str], ...] = (
    ("nx_exposure", "曝光补偿"),
    ("nx_wb", "白平衡"),
    ("nx_tone", "亮度与色彩"),
    ("nx_enhance", "去雾与色彩增强"),
)

# Pure static literal parameter specs & bounds (AST-extractable via ast.literal_eval
# with zero runtime imports for downstream contract synchronization).
NX_PARAM_BOUNDS: dict[str, tuple[float, float]] = {
    "Exposure": (-5.0, 5.0),
    "WhiteBalanceAdjust": (2500.0, 10000.0),
    "WhiteBalanceTint": (-12.0, 12.0),
    "Brightness": (-100.0, 100.0),
    "Contrast": (-100.0, 100.0),
    "HighlightProtection": (0.0, 100.0),
    "ShadowProtection": (0.0, 100.0),
    "DLightingHS": (0.0, 100.0),
    "Saturation": (-100.0, 100.0),
    "Dehaze": (1.0, 9.0),
    "ColorBooster": (0.0, 100.0),
}

NX_PARAM_SPECS: tuple[dict[str, Any], ...] = (
    {
        "name": "Exposure",
        "label": "曝光补偿",
        "group": "nx_exposure",
        "group_label": "曝光补偿",
        "min": -5.0,
        "max": 5.0,
        "step": 0.05,
        "unit": "EV",
        "raw_only": True,
        "note": "RAW 曝光补偿，正值变亮、负值变暗。",
    },
    {
        "name": "WhiteBalanceAdjust",
        "label": "色温 / 微调",
        "group": "nx_wb",
        "group_label": "白平衡",
        "min": 2500.0,
        "max": 10000.0,
        "step": 10.0,
        "unit": "K",
        "raw_only": True,
        "note": "动态读取 NX 当前滑块范围（色温模式常见 2500..10000K，数值越高画面越暖）。",
    },
    {
        "name": "WhiteBalanceTint",
        "label": "色调（绿–洋红）",
        "group": "nx_wb",
        "group_label": "白平衡",
        "min": -12.0,
        "max": 12.0,
        "step": 0.05,
        "unit": "",
        "raw_only": True,
        "note": "NX 原生色调标尺 -12..+12。",
    },
    {
        "name": "Brightness",
        "label": "亮度",
        "group": "nx_tone",
        "group_label": "亮度与色彩",
        "min": -100.0,
        "max": 100.0,
        "step": 1.0,
        "unit": "",
        "raw_only": False,
        "note": "",
    },
    {
        "name": "Contrast",
        "label": "对比度",
        "group": "nx_tone",
        "group_label": "亮度与色彩",
        "min": -100.0,
        "max": 100.0,
        "step": 1.0,
        "unit": "",
        "raw_only": False,
        "note": "",
    },
    {
        "name": "HighlightProtection",
        "label": "高光保护",
        "group": "nx_tone",
        "group_label": "亮度与色彩",
        "min": 0.0,
        "max": 100.0,
        "step": 1.0,
        "unit": "",
        "raw_only": False,
        "note": "NX 专有正向保护：0 为关闭，数值越大（0..100）拉回高光越多，禁止输出负数。",
    },
    {
        "name": "ShadowProtection",
        "label": "阴影保护",
        "group": "nx_tone",
        "group_label": "亮度与色彩",
        "min": 0.0,
        "max": 100.0,
        "step": 1.0,
        "unit": "",
        "raw_only": False,
        "note": "NX 专有正向保护：0 为关闭，数值越大（0..100）提亮阴影越多，禁止输出负数。",
    },
    {
        "name": "DLightingHS",
        "label": "D-Lighting HS",
        "group": "nx_tone",
        "group_label": "亮度与色彩",
        "min": 0.0,
        "max": 100.0,
        "step": 1.0,
        "unit": "",
        "raw_only": False,
        "note": "尼康动态暗部/高光平衡：0..100 正向增强，禁止输出负数。",
    },
    {
        "name": "Saturation",
        "label": "饱和度",
        "group": "nx_tone",
        "group_label": "亮度与色彩",
        "min": -100.0,
        "max": 100.0,
        "step": 1.0,
        "unit": "",
        "raw_only": False,
        "note": "",
    },
    {
        "name": "Dehaze",
        "label": "去雾",
        "group": "nx_enhance",
        "group_label": "去雾与色彩增强",
        "min": 1.0,
        "max": 9.0,
        "step": 1.0,
        "unit": "档",
        "raw_only": False,
        "note": "NX 实机范围为整数 1..9；不需要开启去雾时请勿输出该参数。",
    },
    {
        "name": "ColorBooster",
        "label": "色彩增强",
        "group": "nx_enhance",
        "group_label": "去雾与色彩增强",
        "min": 0.0,
        "max": 100.0,
        "step": 1.0,
        "unit": "",
        "raw_only": False,
        "note": "尼康鲜艳度增强 0..100（类似自然饱和度，但仅正向 0..100）。",
    },
)

CONTRACT_SPEC: dict[str, Any] = {
    "contract_version": "palantir-nx-contract-v1",
    "host_id": "nx-studio",
    "default_bridge_port": 8769,
    "groups": (
        ("nx_exposure", "曝光补偿"),
        ("nx_wb", "白平衡"),
        ("nx_tone", "亮度与色彩"),
        ("nx_enhance", "去雾与色彩增强"),
    ),
    "param_bounds": {
        "Exposure": (-5.0, 5.0),
        "WhiteBalanceAdjust": (2500.0, 10000.0),
        "WhiteBalanceTint": (-12.0, 12.0),
        "Brightness": (-100.0, 100.0),
        "Contrast": (-100.0, 100.0),
        "HighlightProtection": (0.0, 100.0),
        "ShadowProtection": (0.0, 100.0),
        "DLightingHS": (0.0, 100.0),
        "Saturation": (-100.0, 100.0),
        "Dehaze": (1.0, 9.0),
        "ColorBooster": (0.0, 100.0),
    },
    "raw_only_params": ("Exposure", "WhiteBalanceAdjust", "WhiteBalanceTint"),
    "positive_only_params": (
        "HighlightProtection",
        "ShadowProtection",
        "DLightingHS",
        "ColorBooster",
    ),
    "integer_params": ("Dehaze",),
}

NX_PARAMETERS: tuple[NXParameter, ...] = tuple(NXParameter(**spec) for spec in NX_PARAM_SPECS)
NX_PARAM_BY_NAME: dict[str, NXParameter] = {p.name: p for p in NX_PARAMETERS}


def _finite_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and type(val) is not bool and math.isfinite(float(val))


def _nx_param_equal(a: Any, b: Any) -> bool:
    if _finite_number(a) and _finite_number(b):
        return abs(float(a) - float(b)) <= 1e-6
    return a == b


def _dynamic_bounds(param: NXParameter, detail: dict[str, Any] | None) -> tuple[float, float]:
    if isinstance(detail, dict):
        lo = detail.get("min")
        hi = detail.get("max")
        if _finite_number(lo) and _finite_number(hi) and float(lo) < float(hi):
            return float(lo), float(hi)
    return param.min, param.max


def validate_nx_targets(
    raw_targets: dict[str, Any],
    current_settings: dict[str, Any] | None = None,
) -> dict[str, float]:
    """Validate targets against the live Nikon NX Studio 11-slider contract."""
    if not isinstance(raw_targets, dict):
        raise ValueError("目标参数必须是对象。")
    raw_details = (
        current_settings.get("params_detail") if isinstance(current_settings, dict) else None
    )
    details = raw_details if isinstance(raw_details, dict) else {}
    cleaned: dict[str, float] = {}
    for name, value in raw_targets.items():
        spec = NX_PARAM_BY_NAME.get(name)
        if spec is None:
            raise ValueError(
                f"参数 {name!r} 不在 NX Studio 11 项原生词表内（请勿输出 Lightroom 参数名）。"
            )
        if not _finite_number(value):
            raise ValueError(f"NX 参数 {name} 必须是有限数字。")
        fval = float(value)
        d = details.get(name) if isinstance(details, dict) else None
        if isinstance(d, dict):
            if d.get("found") is False:
                raise ValueError(f"NX 参数 {name} 对应的面板当前未在窗口中加载。")
            if d.get("initialized") is False:
                raise ValueError(f"NX 参数 {name} 面板尚未初始化，请先在 NX 右侧展开该面板。")
            if d.get("enabled") is False:
                raise ValueError(f"NX 参数 {name} 当前处于禁用状态（可能非 RAW 或模式受限）。")
        lo, hi = _dynamic_bounds(spec, d)
        if fval < lo - 1e-6 or fval > hi + 1e-6:
            raise ValueError(f"NX 参数 {name}={fval} 超出当前滑块范围 [{lo}, {hi}]。")
        cleaned[name] = round(fval) if spec.step >= 1.0 else round(fval, 2)
    return cleaned


def project_nx_readonly_params(
    baseline_params: dict[str, Any],
    current_params: dict[str, Any],
    current_settings: dict[str, Any],
) -> dict[str, Any]:
    """Build read-only parameter projection aligned 1:1 with Nikon NX Studio."""
    raw_details = (
        current_settings.get("params_detail") if isinstance(current_settings, dict) else None
    )
    details = raw_details if isinstance(raw_details, dict) else {}
    items: list[dict[str, Any]] = []
    changed_count = 0
    for p in NX_PARAMETERS:
        if p.name not in current_params and p.name not in baseline_params:
            continue
        d = details.get(p.name) if isinstance(details, dict) else None
        lo, hi = _dynamic_bounds(p, d)
        base_v = baseline_params.get(p.name)
        cur_v = current_params.get(p.name)
        changed = not _nx_param_equal(base_v, cur_v)
        if changed:
            changed_count += 1
        items.append(
            {
                "name": p.name,
                "label": p.label,
                "group": p.group,
                "group_label": p.group_label,
                "kind": "scalar",
                "min": lo,
                "max": hi,
                "step": p.step,
                "unit": p.unit,
                "baseline": base_v,
                "current": cur_v,
                "changed": changed,
                "enabled": d.get("enabled", True) if isinstance(d, dict) else True,
                "initialized": d.get("initialized", True) if isinstance(d, dict) else True,
            }
        )
    return {
        "readonly": True,
        "host": "nx-studio",
        "changed_count": changed_count,
        "groups": [{"id": gid, "label": glabel} for gid, glabel in NX_GROUPS],
        "items": items,
        "curves": [],
        "curve_panel": {"enabled": None, "mode": "NX 暂未开放点曲线"},
    }


__all__ = [
    "ALL_NX_PARAMS",
    "CONTRACT_SPEC",
    "CONTRACT_VERSION",
    "DEFAULT_NX_BRIDGE_PORT",
    "DEFAULT_NX_STUDIO_PORT",
    "HOST_ID",
    "NXParameter",
    "NXSidecarError",
    "NXSidecarReadResult",
    "NX_GROUPS",
    "NX_PARAMETERS",
    "NX_PARAM_BOUNDS",
    "NX_PARAM_BY_NAME",
    "NX_PARAM_SPECS",
    "RASTER_EXTENSIONS",
    "RAW_EXTENSIONS",
    "RAW_ONLY_PARAMS",
    "_dynamic_bounds",
    "_finite_number",
    "_nx_param_equal",
    "detect_file_format",
    "inspect_nx_sidecar",
    "project_nx_readonly_params",
    "read_nx_sidecar",
    "sidecar_path",
    "validate_nx_targets",
    "write_nx_sidecar",
]
