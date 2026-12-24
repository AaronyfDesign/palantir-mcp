"""Read and update the documented Nikon NX Studio ``.nksc`` sidecar subset.

NX Studio stores adjustments as escaped XML in ``nine:NineEdits``.  This module
changes only that element, preserves the rest of the sidecar bytes, and always
writes a timestamped backup before replacement.  It dynamically inspects which
filter blocks are present in each ``.nksc`` (supporting both RAW ``.NEF``/``.NRW``
and raster ``.JPG``/``.TIFF`` files), reports available vs. unsupported parameters,
and filters out unsupported writes without corrupting existing XML structure.
"""

from __future__ import annotations

import base64
import binascii
import html
import os
import re
import struct
from datetime import datetime
from pathlib import Path
from typing import Any
from xml.etree.ElementTree import Element, tostring

from defusedxml.ElementTree import fromstring as safe_fromstring

NINE_EDITS_RE = re.compile(
    r"(<(?:[A-Za-z_][\w.-]*:)?NineEdits\b[^>]*>)(.*?)(</(?:[A-Za-z_][\w.-]*:)?NineEdits\s*>)",
    re.DOTALL,
)
MAX_NKSC_BYTES = 16 * 1024 * 1024

ALL_NX_PARAMS: tuple[str, ...] = (
    "Exposure",
    "WhiteBalanceAdjust",
    "WhiteBalanceTint",
    "Brightness",
    "Contrast",
    "HighlightProtection",
    "ShadowProtection",
    "DLightingHS",
    "Saturation",
    "Dehaze",
    "ColorBooster",
)
RAW_ONLY_PARAMS: tuple[str, ...] = (
    "Exposure",
    "WhiteBalanceAdjust",
    "WhiteBalanceTint",
)
RAW_EXTENSIONS: frozenset[str] = frozenset({".nef", ".nrw"})
RASTER_EXTENSIONS: frozenset[str] = frozenset({".jpg", ".jpeg", ".tif", ".tiff", ".png"})


class NXSidecarError(ValueError):
    pass


class NXSidecarReadResult(tuple):
    """2-tuple ``(params, sidecar_path)`` carrying dynamic format and capability metadata.

    Preserves ``params, path = read_nx_sidecar(photo)`` tuple unpacking while exposing
    ``.params``, ``.path``, ``.file_format``, ``.available_params``, and
    ``.unsupported_params``.
    """

    params: dict[str, float]
    path: Path
    file_format: str
    available_params: tuple[str, ...]
    unsupported_params: tuple[str, ...]

    def __new__(
        cls,
        params: dict[str, float],
        path: Path,
        *,
        file_format: str,
        available_params: tuple[str, ...],
        unsupported_params: tuple[str, ...],
    ) -> NXSidecarReadResult:
        inst = super().__new__(cls, (params, path))
        inst.params = params
        inst.path = path
        inst.file_format = file_format
        inst.available_params = available_params
        inst.unsupported_params = unsupported_params
        return inst

    def to_dict(self) -> dict[str, Any]:
        return {
            "params": dict(self.params),
            "sidecar_path": str(self.path),
            "file_format": self.file_format,
            "available_params": list(self.available_params),
            "unsupported_params": list(self.unsupported_params),
        }


def sidecar_path(photo_path: Path) -> Path:
    return photo_path.parent / "NKSC_PARAM" / f"{photo_path.name}.nksc"


def _find_filter(root: Element, filter_id: str) -> Element | None:
    for node in root.findall("filter"):
        if node.get("id") == filter_id:
            return node
    return None


def _find_params(filter_node: Element | None) -> Element | None:
    if filter_node is None:
        return None
    return filter_node.find("parameters")


def _find_named(params: Element | None, tag: str, name: str) -> Element | None:
    if params is None:
        return None
    for node in params.findall(tag):
        if node.get("name") == name:
            return node
    return None


def _find_plain(params: Element | None, tag: str) -> Element | None:
    if params is None:
        return None
    return params.find(tag)


def _text(node: Element) -> str:
    return (node.text or "").strip()


def _number(node: Element) -> float:
    try:
        return float(_text(node))
    except ValueError:
        raise NXSidecarError(f"NKSC 参数 {node.tag} 不是数字") from None


def _set_text(node: Element, value: float) -> None:
    node.text = str(int(value)) if float(value).is_integer() else str(float(value))


def _set_active(filter_node: Element) -> None:
    active = filter_node.find("active")
    if active is not None:
        active.text = "true"


def _wb_blob(params: Element) -> tuple[Element, bytearray, int] | None:
    version_node = _find_named(params, "integer", "version")
    binary_node = _find_named(params, "binary", "Data")
    if version_node is None or binary_node is None:
        return None
    try:
        version = int(_text(version_node))
        raw = base64.b64decode("".join(_text(binary_node).split()), validate=True)
    except (ValueError, binascii.Error):
        raise NXSidecarError("NKSC 白平衡数据损坏") from None
    expected = {8: 51, 9: 57}.get(version)
    if expected is None or len(raw) != expected:
        raise NXSidecarError("不支持当前 NKSC 白平衡二进制版本")
    return binary_node, bytearray(raw), version


def detect_file_format(
    photo_path: Path | None,
    *,
    has_raw_blocks: bool | None = None,
) -> str:
    """Classify a photo as ``RAW`` (NEF/NRW) or ``RASTER`` (JPG/TIFF/PNG)."""
    if photo_path is not None:
        suffix = photo_path.suffix.lower()
        if suffix in RAW_EXTENSIONS:
            return "RAW"
        if suffix in RASTER_EXTENSIONS:
            return "RASTER"
    if has_raw_blocks is not None:
        return "RAW" if has_raw_blocks else "RASTER"
    return "RAW"


def _inspect_params(
    root: Element,
    *,
    photo_path: Path | None = None,
) -> tuple[dict[str, float], str, tuple[str, ...], tuple[str, ...]]:
    """Dynamically read only the filter blocks present in ``root``."""
    raw_found: dict[str, float] = {}

    exposure = _find_params(_find_filter(root, "nikon::ExposureSettings"))
    if exposure is not None:
        gain = _find_plain(exposure, "Gain")
        if gain is not None:
            raw_found["Exposure"] = _number(gain)
        sat = _find_plain(exposure, "SaturationAdjustment")
        if sat is not None:
            raw_found["Saturation"] = _number(sat)

    wb = _find_params(_find_filter(root, "nikon::WhiteBalance"))
    if wb is not None:
        wb_parsed = _wb_blob(wb)
        if wb_parsed is not None:
            _, blob, _ = wb_parsed
            raw_found["WhiteBalanceAdjust"] = float(struct.unpack_from("<i", blob, 24)[0])
            raw_found["WhiteBalanceTint"] = float(struct.unpack_from("<d", blob, 41)[0])

    brightness = _find_plain(_find_params(_find_filter(root, "nikon::Brightness")), "brightness")
    if brightness is not None:
        raw_found["Brightness"] = _number(brightness)

    contrast = _find_named(
        _find_params(_find_filter(root, "nikon::QuickFixContrast")),
        "integer",
        "QuickFixContrast",
    )
    if contrast is not None:
        raw_found["Contrast"] = _number(contrast)

    dlighting = _find_params(_find_filter(root, "nikon::ActiveDLighting"))
    if dlighting is not None:
        hi = _find_named(dlighting, "integer", "HighlightProtection")
        if hi is not None:
            raw_found["HighlightProtection"] = _number(hi)
        sh = _find_named(dlighting, "integer", "ShadowProtection")
        if sh is not None:
            raw_found["ShadowProtection"] = _number(sh)

    dlighting_hs = _find_params(_find_filter(root, "nikon::DLightingHS"))
    if dlighting_hs is not None:
        dlighting_hs_value = dlighting_hs.find("shadowAdjustment")
        if dlighting_hs_value is None:
            dlighting_hs_value = dlighting_hs.find("highlightAdjustment")
        if dlighting_hs_value is not None:
            raw_found["DLightingHS"] = _number(dlighting_hs_value)

    dehaze = _find_plain(_find_params(_find_filter(root, "nikon::Dehaze")), "level")
    if dehaze is not None:
        raw_found["Dehaze"] = _number(dehaze)

    booster = _find_named(
        _find_params(_find_filter(root, "nikon::ColorBooster")),
        "integer",
        "ColorBooster.slLevel",
    )
    if booster is not None:
        raw_found["ColorBooster"] = _number(booster)

    has_raw_blocks = any(k in raw_found for k in RAW_ONLY_PARAMS)
    file_format = detect_file_format(photo_path, has_raw_blocks=has_raw_blocks)

    if file_format == "RASTER":
        params = {k: v for k, v in raw_found.items() if k not in RAW_ONLY_PARAMS}
    else:
        params = dict(raw_found)

    available = tuple(name for name in ALL_NX_PARAMS if name in params)
    unsupported = tuple(name for name in ALL_NX_PARAMS if name not in params)
    return params, file_format, available, unsupported


def _read_params(root: Element, *, photo_path: Path | None = None) -> dict[str, float]:
    params, _, _, _ = _inspect_params(root, photo_path=photo_path)
    return params


def _parse_nksc_bytes(raw: bytes) -> tuple[str, re.Match[str], Element]:
    if not raw or len(raw) > MAX_NKSC_BYTES:
        raise NXSidecarError("NKSC 文件为空或超过允许大小")
    text = raw.decode("utf-8-sig")
    matches = list(NINE_EDITS_RE.finditer(text))
    if len(matches) != 1:
        raise NXSidecarError("NKSC 中 NineEdits 元素不唯一或缺失")
    try:
        outer = safe_fromstring(text)
        inner = safe_fromstring(html.unescape(matches[0].group(2)))
    except Exception:
        raise NXSidecarError("NKSC XML 损坏") from None
    if outer.find(".//{*}NineEdits") is None or inner.tag != "userData":
        raise NXSidecarError("NKSC 结构不是受支持的 NineEdits/userData")
    return text, matches[0], inner


def read_nx_sidecar(photo_path: Path) -> NXSidecarReadResult:
    path = sidecar_path(photo_path)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raise NXSidecarError(
            f"未找到 {path}。请先在 NX Studio 中打开并保存一次这张照片。"
        ) from None
    _, _, inner = _parse_nksc_bytes(raw)
    params, file_format, available, unsupported = _inspect_params(inner, photo_path=photo_path)
    return NXSidecarReadResult(
        params,
        path,
        file_format=file_format,
        available_params=available,
        unsupported_params=unsupported,
    )


def inspect_nx_sidecar(photo_path: Path) -> dict[str, Any]:
    """Read an ``.nksc`` sidecar and return params, file format, and capability lists."""
    return read_nx_sidecar(photo_path).to_dict()


def _write_params(
    root: Element,
    targets: dict[str, float],
    *,
    photo_path: Path | None = None,
) -> dict[str, Any]:
    _, file_format, available, unsupported = _inspect_params(root, photo_path=photo_path)
    available_set = set(available)

    applied: list[str] = []
    skipped: dict[str, str] = {}

    allowed_targets: dict[str, float] = {}
    for key, value in targets.items():
        if file_format == "RASTER" and key in RAW_ONLY_PARAMS:
            skipped[key] = "当前为 RASTER（非 RAW）照片，不支持 RAW 专属参数"
            continue
        if key not in available_set:
            skipped[key] = "当前 .nksc 侧载文件不包含该参数对应的滤镜块"
            continue
        allowed_targets[key] = value

    if "Exposure" in allowed_targets or "Saturation" in allowed_targets:
        exp_filter = _find_filter(root, "nikon::ExposureSettings")
        exposure = _find_params(exp_filter)
        if exp_filter is not None and exposure is not None:
            if "Exposure" in allowed_targets:
                gain = _find_plain(exposure, "Gain")
                if gain is not None:
                    _set_text(gain, allowed_targets["Exposure"])
                    apply_gain = _find_plain(exposure, "ApplyGain")
                    if apply_gain is not None:
                        apply_gain.text = "true"
                    _set_active(exp_filter)
                    applied.append("Exposure")
            if "Saturation" in allowed_targets:
                sat = _find_plain(exposure, "SaturationAdjustment")
                if sat is not None:
                    _set_text(sat, allowed_targets["Saturation"])
                    _set_active(exp_filter)
                    applied.append("Saturation")

    if "WhiteBalanceAdjust" in allowed_targets or "WhiteBalanceTint" in allowed_targets:
        wb_filter = _find_filter(root, "nikon::WhiteBalance")
        wb = _find_params(wb_filter)
        if wb_filter is not None and wb is not None:
            wb_parsed = _wb_blob(wb)
            if wb_parsed is not None:
                binary_node, blob, _ = wb_parsed
                if "WhiteBalanceAdjust" in allowed_targets:
                    struct.pack_into(
                        "<i", blob, 24, int(round(allowed_targets["WhiteBalanceAdjust"]))
                    )
                    applied.append("WhiteBalanceAdjust")
                if "WhiteBalanceTint" in allowed_targets:
                    struct.pack_into("<d", blob, 41, float(allowed_targets["WhiteBalanceTint"]))
                    applied.append("WhiteBalanceTint")
                struct.pack_into("<i", blob, 16, 2)
                binary_node.text = base64.b64encode(blob).decode("ascii")
                for node in wb.findall("data"):
                    if node.get("id") == "app:WB_method":
                        node.text = "NKD_WB_RECORDED_AND_EDIT"
                _set_active(wb_filter)

    if "Brightness" in allowed_targets:
        node = _find_filter(root, "nikon::Brightness")
        val_node = _find_plain(_find_params(node), "brightness")
        if node is not None and val_node is not None:
            _set_text(val_node, allowed_targets["Brightness"])
            _set_active(node)
            applied.append("Brightness")

    if "Contrast" in allowed_targets:
        node = _find_filter(root, "nikon::QuickFixContrast")
        val_node = _find_named(_find_params(node), "integer", "QuickFixContrast")
        if node is not None and val_node is not None:
            _set_text(val_node, allowed_targets["Contrast"])
            _set_active(node)
            applied.append("Contrast")

    dlighting_targets = {
        key: allowed_targets[key]
        for key in ("HighlightProtection", "ShadowProtection")
        if key in allowed_targets
    }
    if dlighting_targets:
        node = _find_filter(root, "nikon::ActiveDLighting")
        params = _find_params(node)
        if node is not None and params is not None:
            for key, value in dlighting_targets.items():
                val_node = _find_named(params, "integer", key)
                if val_node is not None:
                    _set_text(val_node, value)
                    applied.append(key)
            _set_active(node)

    if "DLightingHS" in allowed_targets:
        node = _find_filter(root, "nikon::DLightingHS")
        params = _find_params(node)
        if node is not None and params is not None:
            value_node = params.find("shadowAdjustment")
            if value_node is None:
                value_node = params.find("highlightAdjustment")
            if value_node is not None:
                _set_text(value_node, allowed_targets["DLightingHS"])
                _set_active(node)
                applied.append("DLightingHS")

    if "Dehaze" in allowed_targets:
        node = _find_filter(root, "nikon::Dehaze")
        val_node = _find_plain(_find_params(node), "level")
        if node is not None and val_node is not None:
            _set_text(val_node, allowed_targets["Dehaze"])
            _set_active(node)
            applied.append("Dehaze")

    if "ColorBooster" in allowed_targets:
        node = _find_filter(root, "nikon::ColorBooster")
        params = _find_params(node)
        if node is not None and params is not None:
            active_node = _find_named(params, "integer", "ColorBooster.active")
            level_node = _find_named(params, "integer", "ColorBooster.slLevel")
            if level_node is not None:
                if active_node is not None:
                    _set_text(active_node, 1)
                _set_text(level_node, allowed_targets["ColorBooster"])
                _set_active(node)
                applied.append("ColorBooster")

    return {
        "applied": applied,
        "skipped": skipped,
        "file_format": file_format,
        "available_params": list(available),
        "unsupported_params": list(unsupported),
    }


def write_nx_sidecar(photo_path: Path, targets: dict[str, float]) -> dict[str, Any]:
    if not targets:
        return {
            "changed": False,
            "backup_path": None,
            "sidecar_path": str(sidecar_path(photo_path)),
            "applied_params": [],
            "skipped_params": {},
        }
    read_info = read_nx_sidecar(photo_path)
    current, path = read_info.params, read_info.path
    raw = path.read_bytes()
    text, match, inner = _parse_nksc_bytes(raw)

    report = _write_params(inner, targets, photo_path=photo_path)
    if not report["applied"]:
        return {
            "changed": False,
            "backup_path": None,
            "sidecar_path": str(path),
            "params": current,
            "applied_params": [],
            "skipped_params": report["skipped"],
            "file_format": report["file_format"],
            "available_params": report["available_params"],
            "unsupported_params": report["unsupported_params"],
            "requires_nx_reload": False,
        }

    inner_text = tostring(inner, encoding="unicode", short_empty_elements=True)
    escaped = (
        inner_text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("\r", "&#13;")
        .replace("\n", "&#10;")
    )
    updated_text = text[: match.start(2)] + escaped + text[match.end(2) :]
    updated = updated_text.encode("utf-8")
    if raw.startswith(b"\xef\xbb\xbf"):
        updated = b"\xef\xbb\xbf" + updated
    if updated == raw:
        return {
            "changed": False,
            "backup_path": None,
            "sidecar_path": str(path),
            "params": current,
            "applied_params": report["applied"],
            "skipped_params": report["skipped"],
            "file_format": report["file_format"],
            "available_params": report["available_params"],
            "unsupported_params": report["unsupported_params"],
            "requires_nx_reload": False,
        }

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    backup = path.with_name(f".{path.name}.{stamp}.palantir.bak")
    backup.write_bytes(raw)
    temporary = path.with_name(f".{path.name}.{stamp}.tmp")
    try:
        temporary.write_bytes(updated)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return {
        "changed": True,
        "backup_path": str(backup),
        "sidecar_path": str(path),
        "params": current,
        "applied_params": report["applied"],
        "skipped_params": report["skipped"],
        "file_format": report["file_format"],
        "available_params": report["available_params"],
        "unsupported_params": report["unsupported_params"],
        "requires_nx_reload": True,
    }
