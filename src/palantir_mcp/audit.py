"""Append-only JSONL, with intent and completion records even for reads."""

import json
import os
import re
import stat
import threading
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path

from ._compat import LOCK_EX, O_NOFOLLOW, O_NONBLOCK, flock, pread
from .params import MODE_PARAMETERS, PARAMETERS, RELATIVE_WB_PARAMETERS, finite, mode_value_valid

request_id: ContextVar[str | None] = ContextVar("audit_request_id", default=None)


class AuditLog:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self._lock = threading.Lock()

    def append(self, record: dict) -> None:
        now = datetime.now(UTC)
        payload = {
            "timestamp": now.isoformat(),
            **record,
        }
        encoded = (json.dumps(payload, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
        with self._lock:
            os.makedirs(self.directory, mode=0o700, exist_ok=True)
            path = self.directory / f"audit-{now.date().isoformat()}.jsonl"
            flags = os.O_RDWR | os.O_CREAT | os.O_APPEND | O_NOFOLLOW | O_NONBLOCK
            fd = os.open(path, flags, 0o600)
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode) or os.fstat(fd).st_nlink != 1:
                    raise OSError("审计目标必须是无硬链接的普通文件")
                flock(fd, LOCK_EX)
                length = os.fstat(fd).st_size
                if length and pread(fd, 1, length - 1) != b"\n":
                    raise OSError("审计日志尾记录不完整；需人工核对，拒绝继续追加或执行")
                view = memoryview(encoded)
                while view:
                    written = os.write(fd, view)
                    if written <= 0:
                        raise OSError("审计记录追加失败")
                    view = view[written:]
                os.fsync(fd)
            finally:
                os.close(fd)


def safe_arguments(arguments: dict | None, *, tool: str | None = None) -> dict:
    """Never log image bytes, returned metadata, or arbitrary injected fields."""
    result = {}
    for key in ("action", "path", "size", "backup_path", "directory", "query", "limit", "offset",
                "dry_run", "confirmed_selected_path"):
        value = (arguments or {}).get(key)
        if isinstance(value, str):
            result[key] = value[:4096]
        elif isinstance(value, (int, bool)) or value is None:
            result[key] = value
        else:
            result[key] = "<invalid type>"
    if tool == "image" and (arguments or {}).get("action") in {
        "analyze", "sample_region", "detect_dust"
    }:
        source = arguments.get("source", "file")
        result["source"] = (source if isinstance(source, str)
                            and source in {"file", "lr_preview"} else "<invalid type>")
        if arguments.get("action") == "analyze":
            if "reference_path" in arguments:
                reference = arguments["reference_path"]
                result["reference_path"] = (reference[:4096] if isinstance(reference, str)
                                            else "<invalid type>")
            for key, default in (("include_skin", False), ("include_full_hist", True)):
                value = arguments.get(key, default)
                result[key] = value if type(value) is bool else "<invalid type>"
        elif "region" in arguments:
            region = arguments["region"]
            if region is None:
                result["region"] = None
            elif isinstance(region, dict) and region.get("mode") in {"point", "box"}:
                safe_region = {"mode": region["mode"]}
                for field in ("x", "y", "x1", "y1", "x2", "y2", "sample_size"):
                    if field in region:
                        val = region[field]
                        safe_region[field] = (val if type(val) in (int, float) and finite(val)
                                              else "<invalid type>")
                result["region"] = safe_region
            else:
                result["region"] = "<invalid type>"
        if arguments.get("action") == "detect_dust":
            for field in ("min_contrast_drop", "max_spots"):
                if field in arguments:
                    val = arguments[field]
                    result[field] = (val if type(val) in (int, float) and finite(val)
                                     else "<invalid type>")
    if "request_id" in (arguments or {}):
        operation_id = arguments["request_id"]
        result["operation_id"] = (operation_id[:80] if isinstance(operation_id, str)
                                  else "<invalid type>")
    if tool == "workbench":
        for key, pattern in (("session_id", r"[a-z0-9_-]{1,40}"),
                             ("apply_request_id", r"[a-zA-Z0-9_-]{1,80}"),
                             ("name", r"[^\x00-\x1f\x7f-\x9f\ud800-\udfff]{1,4096}")):
            if key in (arguments or {}):
                value = arguments[key]
                result[key] = (value if isinstance(value, str) and re.fullmatch(pattern, value)
                               else "<invalid type>")
        if "target" in (arguments or {}):
            target = arguments["target"]
            result["target"] = ({
                key: value if isinstance(value, str) and re.fullmatch(
                    r"[^\x00-\x1f\x7f-\x9f\ud800-\udfff]{1,4096}", value) else "<invalid type>"
                for key in ("catalog_id", "photo_id", "path") if key in target
                for value in (target[key],)
            } if isinstance(target, dict) and {"catalog_id", "photo_id", "path"} <= target.keys()
                else "<invalid type>")
    paths = (arguments or {}).get("paths")
    if isinstance(paths, list):
        result["paths"] = [p[:4096] if isinstance(p, str) else "<invalid type>"
                           for p in paths[:100]]
    targets = (arguments or {}).get("params")
    if isinstance(targets, dict):
        scalars = {p.name for p in PARAMETERS}
        relatives = {p.name for p in RELATIVE_WB_PARAMETERS}
        modes = {p.name: p for p in MODE_PARAMETERS}
        allowed = scalars | relatives | modes.keys()
        summary = {}
        for name, value in targets.items():
            if name not in allowed:
                continue
            if name in modes:
                valid = mode_value_valid(modes[name], value)
                # Never emit malformed Unicode or controls into an audit record,
                # even when the original request will subsequently be rejected.
                if name == "CameraProfile" and valid:
                    valid = not any(0x80 <= ord(char) <= 0x9f
                                    or 0xd800 <= ord(char) <= 0xdfff for char in value)
            elif name in relatives:
                valid = type(value) is int and -100 <= value <= 100
            else:
                valid = finite(value)
            summary[name] = value if valid else "<invalid type>"
        result["params"] = summary
        result["unknown_parameter_count"] = sum(k not in allowed for k in targets)
    return result
