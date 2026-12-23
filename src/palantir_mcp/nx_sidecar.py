"""Read and update the documented Nikon NX Studio ``.nksc`` sidecar subset.

NX Studio stores adjustments as escaped XML in ``nine:NineEdits``.  This module
changes only that element, preserves the rest of the sidecar bytes, and always
writes a timestamped backup before replacement.  It is a local acceptance tool,
not a Nikon SDK replacement; unsupported or ambiguous files fail closed.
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
from xml.etree.ElementTree import Element, tostring

from defusedxml.ElementTree import fromstring as safe_fromstring

NINE_EDITS_RE = re.compile(
    r"(<(?:[A-Za-z_][\w.-]*:)?NineEdits\b[^>]*>)(.*?)(</(?:[A-Za-z_][\w.-]*:)?NineEdits\s*>)",
    re.DOTALL,
)
MAX_NKSC_BYTES = 16 * 1024 * 1024


class NXSidecarError(ValueError):
    pass


def sidecar_path(photo_path: Path) -> Path:
    return photo_path.parent / "NKSC_PARAM" / f"{photo_path.name}.nksc"


def _filter(root: Element, filter_id: str) -> Element:
    for node in root.findall("filter"):
        if node.get("id") == filter_id:
            return node
    raise NXSidecarError(f"NKSC 缺少 {filter_id}，无法安全修改")


def _params(filter_node: Element) -> Element:
    node = filter_node.find("parameters")
    if node is None:
        raise NXSidecarError(f"NKSC 过滤器 {filter_node.get('id')} 缺少 parameters")
    return node


def _named(params: Element, tag: str, name: str) -> Element:
    for node in params.findall(tag):
        if node.get("name") == name:
            return node
    raise NXSidecarError(f"NKSC 缺少参数 {name}")


def _plain(params: Element, tag: str) -> Element:
    node = params.find(tag)
    if node is None:
        raise NXSidecarError(f"NKSC 缺少参数 {tag}")
    return node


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


def _wb_blob(params: Element) -> tuple[Element, bytearray, int]:
    version_node = _named(params, "integer", "version")
    binary_node = _named(params, "binary", "Data")
    try:
        version = int(_text(version_node))
        raw = base64.b64decode("".join(_text(binary_node).split()), validate=True)
    except (ValueError, binascii.Error):
        raise NXSidecarError("NKSC 白平衡数据损坏") from None
    expected = {8: 51, 9: 57}.get(version)
    if expected is None or len(raw) != expected:
        raise NXSidecarError("不支持当前 NKSC 白平衡二进制版本")
    return binary_node, bytearray(raw), version


def _read_params(root: Element) -> dict[str, float]:
    result: dict[str, float] = {}

    exposure = _params(_filter(root, "nikon::ExposureSettings"))
    result["Exposure"] = _number(_plain(exposure, "Gain"))
    result["Saturation"] = _number(_plain(exposure, "SaturationAdjustment"))

    wb = _params(_filter(root, "nikon::WhiteBalance"))
    _, blob, _ = _wb_blob(wb)
    result["WhiteBalanceAdjust"] = float(struct.unpack_from("<i", blob, 24)[0])
    result["WhiteBalanceTint"] = float(struct.unpack_from("<d", blob, 41)[0])

    result["Brightness"] = _number(
        _plain(_params(_filter(root, "nikon::Brightness")), "brightness")
    )
    result["Contrast"] = _number(
        _named(_params(_filter(root, "nikon::QuickFixContrast")), "integer", "QuickFixContrast")
    )

    dlighting = _params(_filter(root, "nikon::ActiveDLighting"))
    result["HighlightProtection"] = _number(_named(dlighting, "integer", "HighlightProtection"))
    result["ShadowProtection"] = _number(_named(dlighting, "integer", "ShadowProtection"))
    dlighting_hs = _params(_filter(root, "nikon::DLightingHS"))
    dlighting_hs_value = dlighting_hs.find("shadowAdjustment")
    if dlighting_hs_value is None:
        dlighting_hs_value = dlighting_hs.find("highlightAdjustment")
    if dlighting_hs_value is None:
        raise NXSidecarError("NKSC 缺少 D-Lighting HS 调整参数")
    result["DLightingHS"] = _number(dlighting_hs_value)

    dehaze = _params(_filter(root, "nikon::Dehaze"))
    result["Dehaze"] = _number(_plain(dehaze, "level"))

    booster = _params(_filter(root, "nikon::ColorBooster"))
    result["ColorBooster"] = _number(_named(booster, "integer", "ColorBooster.slLevel"))
    return result


def read_nx_sidecar(photo_path: Path) -> tuple[dict[str, float], Path]:
    path = sidecar_path(photo_path)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raise NXSidecarError(
            f"未找到 {path}。请先在 NX Studio 中打开并保存一次这张照片。"
        ) from None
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
    return _read_params(inner), path


def _write_params(root: Element, targets: dict[str, float]) -> None:
    exposure = _params(_filter(root, "nikon::ExposureSettings"))
    if "Exposure" in targets:
        _set_text(_plain(exposure, "Gain"), targets["Exposure"])
        apply_gain = _plain(exposure, "ApplyGain")
        apply_gain.text = "true"
        _set_active(root.find("filter[@id='nikon::ExposureSettings']"))  # type: ignore[arg-type]
    if "Saturation" in targets:
        _set_text(_plain(exposure, "SaturationAdjustment"), targets["Saturation"])
        _set_active(root.find("filter[@id='nikon::ExposureSettings']"))  # type: ignore[arg-type]

    if "WhiteBalanceAdjust" in targets or "WhiteBalanceTint" in targets:
        wb_filter = _filter(root, "nikon::WhiteBalance")
        wb = _params(wb_filter)
        binary_node, blob, _ = _wb_blob(wb)
        if "WhiteBalanceAdjust" in targets:
            struct.pack_into("<i", blob, 24, int(round(targets["WhiteBalanceAdjust"])))
        if "WhiteBalanceTint" in targets:
            struct.pack_into("<d", blob, 41, float(targets["WhiteBalanceTint"]))
        struct.pack_into("<i", blob, 16, 2)
        binary_node.text = base64.b64encode(blob).decode("ascii")
        for node in wb.findall("data"):
            if node.get("id") == "app:WB_method":
                node.text = "NKD_WB_RECORDED_AND_EDIT"
        _set_active(wb_filter)

    if "Brightness" in targets:
        node = _filter(root, "nikon::Brightness")
        _set_text(_plain(_params(node), "brightness"), targets["Brightness"])
        _set_active(node)

    if "Contrast" in targets:
        node = _filter(root, "nikon::QuickFixContrast")
        _set_text(
            _named(_params(node), "integer", "QuickFixContrast"), targets["Contrast"]
        )
        _set_active(node)

    dlighting_targets = {
        key: targets[key]
        for key in ("HighlightProtection", "ShadowProtection")
        if key in targets
    }
    if dlighting_targets:
        node = _filter(root, "nikon::ActiveDLighting")
        params = _params(node)
        for key, value in dlighting_targets.items():
            _set_text(_named(params, "integer", key), value)
        _set_active(node)

    if "DLightingHS" in targets:
        node = _filter(root, "nikon::DLightingHS")
        params = _params(node)
        value_node = params.find("shadowAdjustment")
        if value_node is None:
            value_node = params.find("highlightAdjustment")
        if value_node is None:
            raise NXSidecarError("NKSC 缺少 D-Lighting HS 调整参数")
        _set_text(value_node, targets["DLightingHS"])
        _set_active(node)

    if "Dehaze" in targets:
        node = _filter(root, "nikon::Dehaze")
        _set_text(_plain(_params(node), "level"), targets["Dehaze"])
        _set_active(node)

    if "ColorBooster" in targets:
        node = _filter(root, "nikon::ColorBooster")
        params = _params(node)
        _set_text(_named(params, "integer", "ColorBooster.active"), 1)
        _set_text(_named(params, "integer", "ColorBooster.slLevel"), targets["ColorBooster"])
        _set_active(node)


def write_nx_sidecar(photo_path: Path, targets: dict[str, float]) -> dict[str, object]:
    if not targets:
        return {
            "changed": False,
            "backup_path": None,
            "sidecar_path": str(sidecar_path(photo_path)),
        }
    current, path = read_nx_sidecar(photo_path)
    raw = path.read_bytes()
    text = raw.decode("utf-8-sig")
    match = NINE_EDITS_RE.search(text)
    if match is None:
        raise NXSidecarError("NKSC NineEdits 缺失")
    try:
        inner = safe_fromstring(html.unescape(match.group(2)))
    except Exception:
        raise NXSidecarError("NKSC XML 损坏") from None
    _write_params(inner, targets)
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
        return {"changed": False, "backup_path": None, "sidecar_path": str(path)}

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
        "requires_nx_reload": True,
    }
