"""Bounded, offline preset discovery and comparison; never applies or writes settings."""

import json
import os
import stat
from decimal import Decimal, InvalidOperation
from pathlib import Path
from xml.etree.ElementTree import ParseError

from defusedxml.common import DefusedXmlException

from . import params
from .catalog import MAX_DIRECTORY_ENTRIES, MAX_PAGE_SIZE, MAX_RESPONSE_BYTES, timestamp
from .curves import CURVES, xmp_curve
from .files import FilePolicy
from .settings import Settings
from .xmp import CRS, RDF, develop_params, read_xmp

MAX_DEPTH = 4
MAX_INVALID_FILES = 50
SOURCE = "preset xmp file (read-only; not applied to Lightroom or any photo)"
SCAN_SOURCE = "preset directory scan (read-only; not Lightroom catalog state)"
# Only packaging/version metadata is excluded. Rendering/supporting fields such as
# Look, WhiteBalance and ToneCurveName2012 remain explicitly unsupported.
META_FIELDS = frozenset({
    "Name", "Group", "UUID", "PresetType", "SupportsAmount", "SupportsColor",
    "SupportsMonochrome", "SortName", "ShortName", "Description", "Cluster", "HasSettings",
    "ProcessVersion",
    "Version", "CompatibleVersion", "SupportsHighDynamicRange", "SupportsNormalDynamicRange",
    "SupportsSceneReferred", "SupportsOutputReferred", "CameraModelRestriction",
})
DEFINITIONS = params.ALL_PARAMETERS
WRITABLE_CRS = frozenset(p.xmp or p.name for p in DEFINITIONS)
XML_LANG = "{http://www.w3.org/XML/1998/namespace}lang"


def _text(value):
    """Preserve strings verbatim; prefer x-default, otherwise the first nonempty Alt."""
    if isinstance(value, str):
        return value if value.strip() else None
    if not isinstance(value, dict):
        return None
    for child in value.get("children", []):
        if child["tag"] != f"{{{RDF}}}Alt":
            continue
        items = [item for item in child["children"]
                 if item["tag"] == f"{{{RDF}}}li" and not item["children"]
                 and isinstance(item["text"], str) and item["text"].strip()]
        default = next((item for item in items
                        if item["attributes"].get(XML_LANG) == "x-default"), None)
        if items:
            return (default if default is not None else items[0])["text"]
    return None


def _look_name(value):
    if not isinstance(value, dict):
        return None
    name = _text(value.get("attributes", {}).get(f"{{{CRS}}}Name"))
    if name is not None:
        return name
    for child in value.get("children", []):
        name = (_text(child["text"] if not child["children"] else child)
                if child["tag"] == f"{{{CRS}}}Name" else _look_name(child))
        if name is not None:
            return name
    return None


def _metadata(raw, path, fallback_group):
    return {
        "name": _text(raw.get("Name")) or path.stem,
        "group": _text(raw.get("Group")) or fallback_group,
        "uuid": _text(raw.get("UUID")),
        "preset_type": _text(raw.get("PresetType")),
        "supports_amount": _text(raw.get("SupportsAmount")),
        "supports_color": _text(raw.get("SupportsColor")),
        "supports_monochrome": _text(raw.get("SupportsMonochrome")),
        "process_version": _text(raw.get("ProcessVersion")),
        "camera_profile": _text(raw.get("CameraProfile")),
        "look_name": _look_name(raw.get("Look")),
    }


def _decode(raw):
    candidates, errors = {}, {}
    try:
        params.validate_wb_request({p.name: raw[p.xmp or p.name] for p in DEFINITIONS
                                    if (p.xmp or p.name) in raw})
    except ValueError as exc:
        errors.update({name: str(exc) for name in (*params.ABSOLUTE_WB_NAMES,
                                                  *params.RELATIVE_WB_NAMES)
                       if ("Temperature" if name == "Temp" else name) in raw})
    for definition in DEFINITIONS:
        name, key = definition.name, definition.xmp or definition.name
        if key not in raw or name in errors:
            continue
        value = raw[key]
        try:
            if name in CURVES:
                candidates[name] = xmp_curve(key, value)
            elif isinstance(definition, params.Mode):
                candidates[name] = params.read_mode(definition, value)
            else:
                if not isinstance(value, str) or not params.DEVELOP_NUMBER.fullmatch(value):
                    raise ValueError("需要合法的有限数字字符串，不接受结构、布尔或隐式类型转换")
                if isinstance(definition, params.RelativeWB):
                    # Check exact XMP decimals before converting to int: float rounding
                    # must not turn a fractional/out-of-range preset into a legal target.
                    number = Decimal(value)
                    if not -100 <= number <= 100 or number != number.to_integral_value():
                        raise ValueError("相对白平衡预设必须是 -100..100 整数，不修复或取整")
                    candidates[name] = int(number)
                else:
                    candidates[name] = params.read_number(value)
        except (ValueError, OverflowError, InvalidOperation) as exc:
            errors[name] = str(exc)
    checked = params.plan_check(candidates)
    errors.update({item["param"]: item["reason"] for item in checked["rejected"]})
    valid = {item["param"]: item["target"] for item in checked["valid"]}
    invalid = [{"name": p.name, "raw_value": raw[p.xmp or p.name], "reason": errors[p.name]}
               for p in DEFINITIONS if p.name in errors]
    return valid, invalid


def _parse(document, fallback_group=""):
    raw = develop_params(document)["params"]
    valid, invalid = _decode(raw)
    return {
        "path": document["path"], "metadata": _metadata(
            raw, Path(document["path"]), fallback_group),
        "supported_params": {name: value for name, value in valid.items() if name not in CURVES},
        "supported_curves": {name: value for name, value in valid.items() if name in CURVES},
        "invalid_supported_fields": invalid,
        "unsupported_crs_fields": sorted(raw.keys() - WRITABLE_CRS - META_FIELDS),
        "meta_fields": sorted(raw.keys() & META_FIELDS),
        "applicable_params": valid, "plan_check": params.plan_check(valid),
        "read_only": True, "writes_performed": False, "source": SOURCE,
    }, raw


def _no_symlinks(value):
    if not isinstance(value, str) or not value or "\x00" in value:
        raise ValueError("需要有效的本地绝对路径")
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise ValueError("仅接受本地绝对路径")
    # Inspect the lexical chain BEFORE resolve(), including links in parent directories.
    if any(part.is_symlink() for part in (path, *path.parents)):
        raise ValueError("预设读取不接受符号链接（包括父目录）")
    return path


class Presets:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.policy = FilePolicy(settings)

    def _path(self, value):
        _no_symlinks(value)
        return self.policy.check(value, {".xmp"})

    def _read(self, path):
        return read_xmp(path, self.settings.max_xmp_bytes)

    def get(self, path: str) -> dict:
        result, _ = _parse(self._read(self._path(path)))
        return result

    def compare(self, path: str, target_path: str) -> dict:
        # Validate both paths before opening either document.
        preset_path, target = self._path(path), self._path(target_path)
        preset, preset_raw = _parse(self._read(preset_path))
        target_raw = develop_params(self._read(target))["params"]
        current = params.current_params(target_raw)
        # Original scalar values must also be within the static Palantir contract.
        # Curves and relative WB retain readable-current semantics, not target-only
        # curve policy or integer checks; a fractional WB companion is preserved.
        read_only_values = CURVES | set(params.RELATIVE_WB_NAMES)
        checked = params.plan_check({k: v for k, v in current.items() if k not in read_only_values})
        current_valid = {item["param"]: item["target"] for item in checked["valid"]}
        current_valid.update({k: v for k, v in current.items() if k in read_only_values})
        invalid = {item["name"]: item for item in preset["invalid_supported_fields"]}
        changes, curve_changes, applicable = [], [], {}
        counts = dict.fromkeys(("changed", "unchanged", "current_missing", "current_invalid",
                                "preset_invalid"), 0)
        for definition in DEFINITIONS:
            name, key = definition.name, definition.xmp or definition.name
            if key not in preset_raw:
                continue
            item = {"name": name, "label": definition.label, "group": definition.group,
                    "current": current_valid.get(name),
                    "preset": preset["applicable_params"].get(name, preset_raw[key])}
            if name not in CURVES:
                item["delta"] = None
            if name in invalid:
                status = "preset_invalid"
                item["reason"] = invalid[name]["reason"]
            elif key not in target_raw:
                status = "current_missing"
            elif name not in current_valid:
                status = "current_invalid"
                item["current_raw"] = target_raw[key]
                item["reason"] = "当前值不可解析或不满足 Palantir 当前值/范围/步长及白平衡契约"
            elif current_valid[name] == item["preset"]:
                status = "unchanged"
            else:
                status = "changed"
                if isinstance(definition, params.Parameter):
                    item["delta"] = round(item["preset"] - current_valid[name], 6)
            item["status"] = status
            counts[status] += 1
            (curve_changes if name in CURVES else changes).append(item)
            if status in {"changed", "current_missing", "current_invalid"}:
                applicable[name] = item["preset"]
        unsupported = preset["unsupported_crs_fields"]
        return {
            "path": str(preset_path), "target_path": str(target),
            "metadata": preset["metadata"], "changes": changes, "curve_changes": curve_changes,
            "summary": {**{f"{key}_count": value for key, value in counts.items()},
                        "unsupported_crs_count": len(unsupported),
                        "applicable_count": len(applicable)},
            "unsupported_crs_fields": unsupported, "meta_fields": preset["meta_fields"],
            "applicable_params": applicable,
            "plan_check": params.plan_check(applicable, raw=target_raw),
            "read_only": True, "writes_performed": False, "source": SOURCE,
        }

    def scan(self, directory: str, query: str | None = None,
             limit: int = 100, offset: int = 0) -> dict:
        if type(limit) is not int or not 1 <= limit <= MAX_PAGE_SIZE:
            raise ValueError("limit 必须为 1..500 的整数")
        if type(offset) is not int or not 0 <= offset <= MAX_DIRECTORY_ENTRIES:
            raise ValueError("offset 必须为 0..10000 的整数")
        if query is not None and (not isinstance(query, str) or not query.strip()
                                  or len(query) > 255 or "\x00" in query):
            raise ValueError("query 必须为非空子串（最多 255 字符，不含 NUL）")
        _no_symlinks(directory)
        root = self.policy.directory(directory)
        records, invalid_files = [], []
        scanned = skipped_links = invalid_count = 0

        def visit(folder, depth):
            nonlocal scanned, skipped_links, invalid_count
            paths = []
            # Bound the entire traversal, including non-XMP files and directories;
            # filtering, offset and page size cannot evade the enumeration budget.
            _no_symlinks(str(folder))
            self.policy.directory(str(folder))
            with os.scandir(folder) as entries:
                for entry in entries:
                    scanned += 1
                    if scanned > MAX_DIRECTORY_ENTRIES:
                        raise ValueError("预设目录扫描超过 10000 项；请指定更小的目录")
                    paths.append(Path(entry.path))
            for candidate in sorted(paths, key=lambda p: (p.name.casefold(), p.name)):
                info = candidate.lstat()
                if stat.S_ISLNK(info.st_mode):
                    skipped_links += 1
                elif stat.S_ISDIR(info.st_mode):
                    if depth < MAX_DEPTH:
                        visit(candidate, depth + 1)
                elif stat.S_ISREG(info.st_mode) and candidate.suffix.lower() == ".xmp":
                    try:
                        checked = self._path(str(candidate))
                        document = self._read(checked)
                        relative = candidate.parent.relative_to(root)
                        fallback = "" if relative == Path(".") else relative.as_posix()
                        preset, _ = _parse(document, fallback)
                        meta = preset["metadata"]
                        records.append({
                            "path": str(checked),
                            **{key: meta[key] for key in ("name", "group", "uuid", "preset_type")},
                            "supported_param_count": len(preset["supported_params"]),
                            "supported_curve_count": len(preset["supported_curves"]),
                            "unsupported_crs_count": len(preset["unsupported_crs_fields"]),
                            "has_curves": bool(preset["supported_curves"]),
                            "size_bytes": document["bytes"], **timestamp(info),
                        })
                    except (OSError, ValueError, ParseError, DefusedXmlException) as exc:
                        invalid_count += 1
                        if len(invalid_files) < MAX_INVALID_FILES:
                            invalid_files.append({"path": str(candidate),
                                                  "error": " ".join(str(exc).split())[:240]})

        visit(root, 0)
        matches = [record for record in records if query is None or any(
            query.casefold() in text.casefold()
            for text in (record["name"], record["group"], Path(record["path"]).name))]
        matches.sort(key=lambda item: (
            item["group"].casefold(), item["name"].casefold(), item["path"]))
        page = matches[offset:offset + limit]
        result = {
            "directory": str(root), "source": SCAN_SOURCE, "recursive": True,
            "max_depth": MAX_DEPTH, "query": query, "preset_count": len(records),
            "total": len(matches), "offset": offset, "limit": limit, "returned": len(page),
            "next_offset": offset + len(page) if offset + len(page) < len(matches) else None,
            "skipped_symlinks": skipped_links, "invalid_count": invalid_count,
            "invalid_files": invalid_files, "presets": page,
        }
        if len(json.dumps(result, ensure_ascii=False).encode("utf-8")) > MAX_RESPONSE_BYTES:
            raise ValueError("预设 catalog 响应超过 2 MiB；请减小 limit")
        return result
