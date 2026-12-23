"""Adobe Photoshop pure host parameter specifications and helpers for palantir-mcp.

Contains zero LLM/model dependencies and zero Studio UI session logic. Re-exports
the local loopback UXP bridge client alongside pure Photoshop parameter specs,
validation, and read-only projection helpers.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from .ps_bridge_server import DEFAULT_PS_BRIDGE_PORT, PSBridgeClient
from .ps_ops import ACTIONS as PS_ACTIONS
from .ps_ops import WRITE_ACTIONS as PS_WRITE_ACTIONS

DEFAULT_PS_STUDIO_PORT = 8767


@dataclass(frozen=True)
class PSParamSpec:
    name: str
    label: str
    group: str
    group_label: str
    min: float
    max: float
    step: float
    default: float
    unit: str = ""
    layer_kind: str = "adjustment"  # adjustment | acr


PS_GROUPS: tuple[tuple[str, str], ...] = (
    ("ps_tone", "影调调整图层"),
    ("ps_color", "色彩调整图层"),
    ("ps_acr", "Camera Raw 质感与细节"),
)

PS_PARAMETERS: tuple[PSParamSpec, ...] = (
    PSParamSpec(
        "Exposure", "曝光度", "ps_tone", "影调调整图层", -4.0, 4.0, 0.05, 0.0, "EV", "adjustment"
    ),
    PSParamSpec("Brightness", "亮度", "ps_tone", "影调调整图层", -150, 150, 1, 0, "", "adjustment"),
    PSParamSpec("Contrast", "对比度", "ps_tone", "影调调整图层", -50, 100, 1, 0, "", "adjustment"),
    PSParamSpec("Highlights", "高光", "ps_tone", "影调调整图层", -100, 100, 1, 0, "", "acr"),
    PSParamSpec("Shadows", "阴影", "ps_tone", "影调调整图层", -100, 100, 1, 0, "", "acr"),
    PSParamSpec("Whites", "白色色阶", "ps_tone", "影调调整图层", -100, 100, 1, 0, "", "acr"),
    PSParamSpec("Blacks", "黑色色阶", "ps_tone", "影调调整图层", -100, 100, 1, 0, "", "acr"),
    PSParamSpec("Temperature", "色温偏移", "ps_color", "色彩调整图层", -100, 100, 1, 0, "", "acr"),
    PSParamSpec("Tint", "色调偏移", "ps_color", "色彩调整图层", -100, 100, 1, 0, "", "acr"),
    PSParamSpec(
        "Vibrance", "自然饱和度", "ps_color", "色彩调整图层", -100, 100, 1, 0, "", "adjustment"
    ),
    PSParamSpec(
        "Saturation", "饱和度", "ps_color", "色彩调整图层", -100, 100, 1, 0, "", "adjustment"
    ),
    PSParamSpec("Hue", "色相偏移", "ps_color", "色彩调整图层", -180, 180, 1, 0, "°", "adjustment"),
    PSParamSpec("Texture", "纹理", "ps_acr", "Camera Raw 质感与细节", -100, 100, 1, 0, "", "acr"),
    PSParamSpec("Clarity", "清晰度", "ps_acr", "Camera Raw 质感与细节", -100, 100, 1, 0, "", "acr"),
    PSParamSpec("Dehaze", "去薄雾", "ps_acr", "Camera Raw 质感与细节", -100, 100, 1, 0, "", "acr"),
)

PS_PARAM_BY_NAME: dict[str, PSParamSpec] = {p.name: p for p in PS_PARAMETERS}


def default_ps_params() -> dict[str, float]:
    return {p.name: float(p.default) for p in PS_PARAMETERS}


def _ps_param_equal(a: Any, b: Any) -> bool:
    if a is None and b is None:
        return True
    if type(a) in (int, float) and type(b) in (int, float):
        return abs(float(a) - float(b)) < 1e-4
    return a == b


def validate_ps_targets(
    raw_targets: dict[str, Any],
    current_settings: dict[str, Any] | None = None,
) -> dict[str, float]:
    """Validate absolute target values against PS_PARAMETERS bounds (fail-closed)."""
    del current_settings
    if not isinstance(raw_targets, dict):
        raise ValueError("Photoshop 目标参数必须是对象")
    cleaned: dict[str, float] = {}
    for key, value in raw_targets.items():
        spec = PS_PARAM_BY_NAME.get(key)
        if spec is None:
            raise ValueError(f"不支持的 Photoshop 参数名: {key!r}")
        if type(value) not in (int, float) or not math.isfinite(float(value)):
            raise ValueError(f"Photoshop 参数 {key} 必须是有限数字")
        fval = float(value)
        if fval < spec.min or fval > spec.max:
            raise ValueError(f"Photoshop 参数 {key} 超出范围 [{spec.min}, {spec.max}]")
        cleaned[key] = round(fval, 3) if spec.step < 1 else float(round(fval))
    return cleaned


def project_ps_params(
    baseline_params: dict[str, Any],
    current_params: dict[str, Any],
    current_settings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build read-only parameter projection for Photoshop host."""
    settings = current_settings or {}
    items: list[dict[str, Any]] = []
    changed_count = 0
    for p in PS_PARAMETERS:
        base_v = baseline_params.get(p.name, p.default)
        cur_v = current_params.get(p.name, p.default)
        changed = not _ps_param_equal(base_v, cur_v)
        if changed:
            changed_count += 1
        items.append(
            {
                "name": p.name,
                "label": p.label,
                "group": p.group,
                "group_label": p.group_label,
                "kind": "scalar",
                "min": p.min,
                "max": p.max,
                "step": p.step,
                "unit": p.unit,
                "baseline": base_v,
                "current": cur_v,
                "changed": changed,
                "enabled": True,
                "initialized": True,
            }
        )
    return {
        "readonly": True,
        "host": "photoshop",
        "changed_count": changed_count,
        "groups": [{"id": gid, "label": glabel} for gid, glabel in PS_GROUPS],
        "items": items,
        "curves": [],
        "curve_panel": {"enabled": True, "mode": "非破坏性曲线调整图层"},
        "ps_doc": settings.get("ps_doc") or {},
        "ps_layers": settings.get("ps_layers") or [],
        "ps_history": settings.get("ps_history") or [],
    }


def _find_first_smart_object_id(layers: list[dict[str, Any]]) -> int | None:
    for node in layers:
        if node.get("is_smart_object") or node.get("kind") == "smartobject":
            return int(node["id"])
        children = node.get("children")
        if isinstance(children, list):
            found = _find_first_smart_object_id(children)
            if found is not None:
                return found
    return None


__all__ = [
    "DEFAULT_PS_BRIDGE_PORT",
    "DEFAULT_PS_STUDIO_PORT",
    "PSBridgeClient",
    "PSParamSpec",
    "PS_ACTIONS",
    "PS_GROUPS",
    "PS_PARAMETERS",
    "PS_PARAM_BY_NAME",
    "PS_WRITE_ACTIONS",
    "_find_first_smart_object_id",
    "_ps_param_equal",
    "default_ps_params",
    "project_ps_params",
    "validate_ps_targets",
]
