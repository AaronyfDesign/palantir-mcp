"""Static contract, fail-closed validation, and safe .nksc sidecar session for Nikon NX Studio.

Aligned with ``ps_ops.py`` and ``lr_ops.py`` so downstream contract sync tools
can statically extract all Nikon NX Studio actions, parameter bounds, and safety
constants via pure AST inspection.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import secrets
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .nx_sidecar import NXSidecarError, read_nx_sidecar, sidecar_path, write_nx_sidecar

CONTRACT_VERSION: str = "palantir-nx-contract-v1"
HOST_ID: str = "nx-studio"
DEFAULT_NX_BRIDGE_PORT: int = 8769

# Pure static literal action tuples (AST-extractable with zero runtime imports)
READ_ACTIONS: tuple[str, ...] = (
    "status",
    "list_params",
    "selection",
    "snapshot",
    "export_preview",
    "result",
)
WRITE_ACTIONS: tuple[str, ...] = (
    "apply",
    "revert_last",
)
ACTIONS: tuple[str, ...] = (
    "status",
    "list_params",
    "selection",
    "snapshot",
    "export_preview",
    "result",
    "apply",
    "revert_last",
)

CHANNELS: frozenset[str] = frozenset({"bridge", "sidecar"})

# Pure static literal bounds for the 11 native Nikon NX Studio parameters.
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

# Bridge-mode extended range when NX Studio WB slider is in non-Kelvin fine-tune mode.
NX_BRIDGE_EXTENDED_BOUNDS: dict[str, tuple[float, float]] = {
    "WhiteBalanceAdjust": (-10000.0, 20000.0),
}

NX_RAW_ONLY_PARAMS: frozenset[str] = frozenset({
    "Exposure",
    "WhiteBalanceAdjust",
    "WhiteBalanceTint",
})

NX_POSITIVE_ONLY_PARAMS: frozenset[str] = frozenset({
    "HighlightProtection",
    "ShadowProtection",
    "DLightingHS",
    "ColorBooster",
})

NX_INTEGER_PARAMS: frozenset[str] = frozenset({"Dehaze"})

NX_SUPPORTED_SUFFIXES: frozenset[str] = frozenset({
    ".nef",
    ".nrw",
    ".jpg",
    ".jpeg",
    ".tif",
    ".tiff",
    ".nksc",
})

MIN_PREVIEW_EDGE: int = 256
MAX_PREVIEW_EDGE: int = 1280
MAX_PREVIEW_BYTES: int = 524288
TOKEN_TTL_SECONDS: float = 30.0
READBACK_TOLERANCE: float = 1e-5
MAX_JOURNAL_ENTRIES: int = 512

CONTRACT_SPEC: dict[str, Any] = {
    "contract_version": "palantir-nx-contract-v1",
    "host_id": "nx-studio",
    "default_bridge_port": 8769,
    "read_actions": (
        "status",
        "list_params",
        "selection",
        "snapshot",
        "export_preview",
        "result",
    ),
    "write_actions": ("apply", "revert_last"),
    "actions": (
        "status",
        "list_params",
        "selection",
        "snapshot",
        "export_preview",
        "result",
        "apply",
        "revert_last",
    ),
    "channels": ("bridge", "sidecar"),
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
    "bridge_extended_bounds": {
        "WhiteBalanceAdjust": (-10000.0, 20000.0),
    },
    "raw_only_params": ("Exposure", "WhiteBalanceAdjust", "WhiteBalanceTint"),
    "positive_only_params": (
        "HighlightProtection",
        "ShadowProtection",
        "DLightingHS",
        "ColorBooster",
    ),
    "integer_params": ("Dehaze",),
    "supported_suffixes": (
        ".nef",
        ".nrw",
        ".jpg",
        ".jpeg",
        ".tif",
        ".tiff",
        ".nksc",
    ),
    "preview_limits": {
        "min_edge": 256,
        "max_edge": 1280,
        "max_bytes": 524288,
    },
    "token_ttl_seconds": 30.0,
    "readback_tolerance": 1e-5,
    "backup_suffix": ".palantir.bak",
}

ERRORS: frozenset[str] = frozenset({
    "invalid_params",
    "level_denied",
    "write_denied",
    "path_denied",
    "symlink_rejected",
    "file_not_found",
    "invalid_sidecar",
    "stale_token",
    "path_mismatch",
    "request_id_conflict",
    "readback_mismatch",
    "bridge_unavailable",
    "bridge_timeout",
    "unknown_outcome",
})

CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")


class NXOpsValidationError(ValueError):
    """Structured fail-closed validation error with stable machine code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _fail(message: str, code: str = "invalid_params") -> None:
    raise NXOpsValidationError(code, message)


def _is_finite_number(val: Any) -> bool:
    return type(val) in (int, float) and math.isfinite(float(val))


def _check_no_symlink_in_chain(raw_path: Path) -> None:
    """Reject symlinks on the target path or any parent component inside the chain."""
    if raw_path.is_symlink():
        _fail(f"拒绝符号链接路径：{raw_path}", code="symlink_rejected")
    # Walk every existing prefix to prevent directory symlink escape.
    cur = Path(raw_path.anchor) if raw_path.anchor else Path("/")
    for part in raw_path.parts[1:]:
        cur = cur / part
        if cur.is_symlink():
            _fail(f"拒绝包含符号链接的路径：{raw_path}", code="symlink_rejected")


def _within_allow_roots(resolved: Path, allow_roots: tuple[Path, ...]) -> bool:
    for root in allow_roots:
        try:
            resolved.relative_to(root.resolve())
            return True
        except ValueError:
            continue
    return False


def validate_nx_path(
    raw_path: str | None,
    *,
    allow_roots: tuple[Path, ...],
    required: bool = False,
    require_exists: bool = False,
    enforce_allow_roots: bool = False,
) -> Path | None:
    """Validate a local photo or .nksc sidecar path with symlink & allow-root enforcement."""
    if raw_path is None:
        if required:
            _fail("该操作必须提供本地照片或 .nksc 侧载的绝对路径 path。")
        return None
    if not isinstance(raw_path, str) or not raw_path.strip() or len(raw_path) > 4096:
        _fail("path 必须是 1..4096 字符的非空字符串。")
    if CONTROL_CHAR_RE.search(raw_path):
        _fail("path 不能包含控制字符。")
    p = Path(raw_path)
    if not p.is_absolute():
        _fail("path 必须是本地绝对路径。")
    if ".." in p.parts:
        _fail("path 不能包含 .. 路径遍历段。")
    _check_no_symlink_in_chain(p)
    resolved = p.resolve()
    if enforce_allow_roots or allow_roots:
        if not allow_roots:
            _fail("该操作需要启动时显式指定 --allow-root。", code="write_denied")
        if not _within_allow_roots(resolved, allow_roots):
            _fail(f"路径不在授权目录 --allow-root 范围内：{resolved}", code="path_denied")
    if require_exists and not resolved.is_file():
        _fail(f"目标文件不存在：{resolved}", code="file_not_found")
    if resolved.suffix.lower() not in NX_SUPPORTED_SUFFIXES:
        _fail(f"不支持的文件扩展名：{resolved.suffix or '(无)'}")
    return resolved


def resolve_nksc_target(photo_or_nksc: Path, *, allow_roots: tuple[Path, ...]) -> Path:
    """Resolve the corresponding .nksc sidecar path and verify symlink & allow-root safety."""
    target = (
        photo_or_nksc
        if photo_or_nksc.suffix.lower() == ".nksc"
        else sidecar_path(photo_or_nksc)
    )
    _check_no_symlink_in_chain(target)
    resolved = target.resolve()
    if allow_roots and not _within_allow_roots(resolved, allow_roots):
        _fail(f".nksc 侧载路径越出授权目录：{resolved}", code="path_denied")
    return resolved


def validate_nx_params(
    raw_params: Any,
    *,
    channel: str = "bridge",
) -> dict[str, float]:
    """Validate Nikon NX Studio native 11-parameter absolute targets."""
    if not isinstance(raw_params, dict) or not raw_params:
        _fail("params 必须是非空对象。")
    if len(raw_params) > len(NX_PARAM_BOUNDS):
        _fail("单次写入参数数量超出 NX 词表上限。")
    cleaned: dict[str, float] = {}
    for key, value in raw_params.items():
        if key not in NX_PARAM_BOUNDS:
            _fail(f"未知的 NX Studio 参数：{key!r}（仅支持 11 项 NX 原生参数）。")
        if not _is_finite_number(value):
            _fail(f"参数 {key} 必须是有限数字，不能是布尔或 NaN。")
        fval = float(value)
        if channel == "bridge" and key in NX_BRIDGE_EXTENDED_BOUNDS:
            lo, hi = NX_BRIDGE_EXTENDED_BOUNDS[key]
        else:
            lo, hi = NX_PARAM_BOUNDS[key]
        if fval < lo or fval > hi:
            _fail(f"参数 {key}={fval} 超出允许范围 [{lo}, {hi}]。")
        if key in NX_INTEGER_PARAMS and abs(fval - round(fval)) > 1e-6:
            _fail(f"参数 {key} 必须是整数（1..9）。")
        cleaned[key] = float(round(fval)) if key in NX_INTEGER_PARAMS else fval
    return cleaned


def validate_backup_path(
    raw_backup: Any,
    target_nksc: Path,
    *,
    allow_roots: tuple[Path, ...],
) -> Path:
    """Validate that backup_path is a genuine .palantir.bak for target_nksc inside allow_roots."""
    if not isinstance(raw_backup, str) or not raw_backup.strip() or len(raw_backup) > 4096:
        _fail("backup_path 必须是非空绝对路径字符串。")
    if CONTROL_CHAR_RE.search(raw_backup):
        _fail("backup_path 不能包含控制字符。")
    bp = Path(raw_backup)
    if not bp.is_absolute() or ".." in bp.parts:
        _fail("backup_path 必须是无路径遍历的绝对路径。")
    _check_no_symlink_in_chain(bp)
    resolved = bp.resolve()
    if not allow_roots or not _within_allow_roots(resolved, allow_roots):
        _fail("backup_path 不在授权目录 --allow-root 内。", code="path_denied")
    if not resolved.is_file():
        _fail(f"备份文件不存在：{resolved}", code="file_not_found")
    expected_prefix = f".{target_nksc.name}."
    if not (resolved.name.startswith(expected_prefix) and resolved.name.endswith(".palantir.bak")):
        _fail("backup_path 必须是对应 .nksc 侧载的 .palantir.bak 备份文件。")
    if resolved.parent != target_nksc.parent:
        _fail("backup_path 必须位于目标 .nksc 侧载同一目录内。")
    return resolved


def validate_ops(
    action: str,
    ops: dict[str, Any] | None,
    *,
    allow_roots: tuple[Path, ...] = (),
) -> dict[str, Any]:
    """Fail-closed validation for nx_studio MCP tool ops payload."""
    del allow_roots
    if action not in ACTIONS:
        _fail(f"不支持的 nx_studio 动作：{action!r}")

    if ops is None:
        ops_dict: dict[str, Any] = {}
    elif isinstance(ops, dict):
        ops_dict = ops
    else:
        _fail("ops 必须是 JSON 对象或省略。")

    if action in ("status", "list_params", "selection", "result"):
        if ops_dict:
            _fail(f"{action} 不接受额外的 ops 字段。")
        return {}

    if action == "export_preview":
        allowed = {"max_edge"}
        extra = set(ops_dict) - allowed
        if extra:
            _fail(f"export_preview 包含未支持字段：{sorted(extra)}")
        max_edge = ops_dict.get("max_edge", 1024)
        if type(max_edge) is not int or not (MIN_PREVIEW_EDGE <= max_edge <= MAX_PREVIEW_EDGE):
            _fail(f"max_edge 必须是 {MIN_PREVIEW_EDGE}..{MAX_PREVIEW_EDGE} 之间的整数。")
        return {"max_edge": max_edge}

    if action == "snapshot":
        allowed = {"channel"}
        extra = set(ops_dict) - allowed
        if extra:
            _fail(f"snapshot 包含未支持字段：{sorted(extra)}")
        channel = ops_dict.get("channel", "bridge")
        if channel not in CHANNELS:
            _fail("channel 仅支持 bridge 或 sidecar。")
        return {"channel": channel}

    if action == "apply":
        allowed = {"channel", "params"}
        extra = set(ops_dict) - allowed
        if extra:
            _fail(f"apply 包含未支持字段：{sorted(extra)}")
        channel = ops_dict.get("channel", "bridge")
        if channel not in CHANNELS:
            _fail("channel 仅支持 bridge 或 sidecar。")
        params = validate_nx_params(ops_dict.get("params"), channel=channel)
        return {"channel": channel, "params": params}

    if action == "revert_last":
        allowed = {"channel", "backup_path"}
        extra = set(ops_dict) - allowed
        if extra:
            _fail(f"revert_last 包含未支持字段：{sorted(extra)}")
        channel = ops_dict.get("channel", "bridge")
        if channel not in CHANNELS:
            _fail("channel 仅支持 bridge 或 sidecar。")
        out: dict[str, Any] = {"channel": channel}
        if channel == "sidecar":
            bp = ops_dict.get("backup_path")
            if not isinstance(bp, str) or not bp.strip():
                _fail("sidecar 通道的 revert_last 必须提供 backup_path。")
            out["backup_path"] = bp
        elif "backup_path" in ops_dict:
            _fail("bridge 通道的 revert_last 不接受 backup_path。")
        return out

    return {}


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _canonical_fingerprint(data: dict[str, Any]) -> str:
    raw = json.dumps(
        data, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _sidecar_photo_key(photo: Path, nksc: Path) -> Path:
    """Resolve the photo path argument expected by ``nx_sidecar.read/write_nx_sidecar``.

    ``nx_sidecar.sidecar_path(p)`` maps ``p`` -> ``p.parent / 'NKSC_PARAM' / f'{p.name}.nksc'``.
    When the caller passes a ``.nksc`` file directly inside ``NKSC_PARAM/``, invert the mapping
    so ``nx_sidecar`` targets ``nksc`` rather than nesting a second ``NKSC_PARAM`` directory.
    """
    if photo.suffix.lower() == ".nksc" and photo.parent.name == "NKSC_PARAM":
        return photo.parent.parent / photo.name[:-5]
    return photo


class NXSidecarSession:
    """Single-use token issuer, idempotent journal, and verified writer for .nksc sidecars."""

    def __init__(self, journal_dir: Path, *, token_ttl_sec: float = TOKEN_TTL_SECONDS) -> None:
        self._lock = threading.Lock()
        self._token_ttl_sec = token_ttl_sec
        self._tokens: dict[str, dict[str, Any]] = {}
        self._journal_path = journal_dir / "nx_sidecar_journal.json"
        self._journal: dict[str, dict[str, Any]] = self._load_journal()

    def _load_journal(self) -> dict[str, dict[str, Any]]:
        if not self._journal_path.is_file():
            return {}
        try:
            data = json.loads(self._journal_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {str(k): v for k, v in data.items() if isinstance(v, dict)}
        except Exception:
            pass
        return {}

    def _save_journal_locked(self) -> None:
        if len(self._journal) > MAX_JOURNAL_ENTRIES:
            keys = list(self._journal.keys())[-MAX_JOURNAL_ENTRIES:]
            self._journal = {k: self._journal[k] for k in keys}
        self._journal_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._journal_path.with_suffix(".tmp")
        payload = json.dumps(self._journal, ensure_ascii=False, indent=2).encode("utf-8")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, payload)
        finally:
            os.close(fd)
        os.replace(tmp, self._journal_path)

    def _prune_expired_tokens_locked(self, now: float) -> None:
        expired = [tok for tok, meta in self._tokens.items() if meta["expires_mono"] <= now]
        for tok in expired:
            del self._tokens[tok]

    def snapshot_sidecar(
        self,
        raw_path: str,
        *,
        allow_roots: tuple[Path, ...],
        issue_token: bool = True,
    ) -> dict[str, Any]:
        photo = validate_nx_path(
            raw_path, allow_roots=allow_roots, required=True, require_exists=True
        )
        assert photo is not None
        nksc = resolve_nksc_target(photo, allow_roots=allow_roots)
        if not nksc.is_file():
            _fail(f"未找到对应的 .nksc 侧载文件：{nksc}", code="file_not_found")
        photo_key = _sidecar_photo_key(photo, nksc)
        try:
            params, _resolved_nksc = read_nx_sidecar(photo_key)
        except NXSidecarError as exc:
            _fail(str(exc), code="invalid_sidecar")

        digest = _sha256_file(nksc)
        stat_info = nksc.stat()
        token: str | None = None
        if issue_token:
            token = f"nxs_{secrets.token_urlsafe(24)}"
            now = time.monotonic()
            with self._lock:
                self._prune_expired_tokens_locked(now)
                self._tokens[token] = {
                    "sidecar_path": str(nksc),
                    "sha256": digest,
                    "expires_mono": now + self._token_ttl_sec,
                    "used": False,
                }

        return {
            "ok": True,
            "channel": "sidecar",
            "host": HOST_ID,
            "path": str(photo),
            "sidecar_path": str(nksc),
            "sidecar_sha256": digest,
            "sidecar_size": stat_info.st_size,
            "params": params,
            "expected_token": token,
            "token_ttl_sec": self._token_ttl_sec if token else None,
        }

    def _consume_token_locked(
        self, expected_token: str, nksc: Path, current_sha256: str
    ) -> None:
        now = time.monotonic()
        self._prune_expired_tokens_locked(now)
        meta = self._tokens.get(expected_token)
        if meta is None or meta["used"] or meta["expires_mono"] <= now:
            _fail(
                "expected_token 已过期、无效或已被单次消费，请重新 snapshot。",
                code="stale_token",
            )
        if meta["sidecar_path"] != str(nksc):
            _fail("expected_token 与目标 .nksc 侧载路径不匹配。", code="path_mismatch")
        if meta["sha256"] != current_sha256:
            meta["used"] = True
            _fail(
                "目标 .nksc 侧载自 snapshot 以来已发生变化，请重新 snapshot。",
                code="stale_token",
            )
        meta["used"] = True

    def apply_sidecar(
        self,
        raw_path: str,
        *,
        request_id: str,
        expected_token: str,
        params: dict[str, float],
        allow_roots: tuple[Path, ...],
    ) -> dict[str, Any]:
        photo = validate_nx_path(
            raw_path,
            allow_roots=allow_roots,
            required=True,
            require_exists=True,
            enforce_allow_roots=True,
        )
        assert photo is not None
        nksc = resolve_nksc_target(photo, allow_roots=allow_roots)
        if not nksc.is_file():
            _fail(f"未找到对应的 .nksc 侧载文件：{nksc}", code="file_not_found")
        photo_key = _sidecar_photo_key(photo, nksc)
        cleaned = validate_nx_params(params, channel="sidecar")
        fingerprint = _canonical_fingerprint({
            "action": "apply",
            "channel": "sidecar",
            "sidecar_path": str(nksc),
            "params": cleaned,
        })

        with self._lock:
            existing = self._journal.get(request_id)
            if existing is not None:
                if existing.get("fingerprint") != fingerprint:
                    _fail(
                        f"request_id 冲突（{request_id} 已绑定不同参数或路径）。",
                        code="request_id_conflict",
                    )
                return {**dict(existing["response"]), "replayed": True}

            before_sha = _sha256_file(nksc)
            self._consume_token_locked(expected_token, nksc, before_sha)

            try:
                write_res = write_nx_sidecar(photo_key, cleaned)
            except NXSidecarError as exc:
                _fail(str(exc), code="invalid_sidecar")

            backup_path = write_res.get("backup_path")
            raw_applied = write_res.get("applied_params")
            skipped_params = dict(write_res.get("skipped_params") or {})
            if isinstance(raw_applied, list):
                expected_applied = {
                    k: cleaned[k] for k in raw_applied if k in cleaned
                }
            else:
                expected_applied = dict(cleaned)

            def _rollback_from_backup() -> bool:
                if not isinstance(backup_path, str) or not backup_path:
                    return False
                bak = Path(backup_path)
                if not bak.is_file():
                    return False
                tmp = nksc.with_name(f".{nksc.name}.{secrets.token_hex(4)}.rollback.tmp")
                try:
                    tmp.write_bytes(bak.read_bytes())
                    os.replace(tmp, nksc)
                    return True
                except OSError:
                    return False
                finally:
                    tmp.unlink(missing_ok=True)

            # Mandatory post-write readback verification (fail-closed with atomic rollback).
            try:
                readback_params, _ = read_nx_sidecar(photo_key)
            except NXSidecarError as exc:
                rolled_back = _rollback_from_backup()
                suffix = "（已自动回滚至备份）" if rolled_back else ""
                _fail(f"写后回读校验失败{suffix}：{exc}", code="readback_mismatch")

            mismatches: dict[str, dict[str, Any]] = {}
            for k, expected_v in expected_applied.items():
                actual_v = readback_params.get(k)
                if (
                    actual_v is None
                    or abs(float(actual_v) - float(expected_v)) > READBACK_TOLERANCE
                ):
                    mismatches[k] = {"expected": expected_v, "actual": actual_v}
            if mismatches:
                rolled_back = _rollback_from_backup()
                suffix = "（已自动回滚至备份）" if rolled_back else ""
                _fail(
                    f".nksc 写后回读不一致{suffix}：{json.dumps(mismatches, ensure_ascii=False)}",
                    code="readback_mismatch",
                )

            after_sha = _sha256_file(nksc)
            response = {
                "ok": True,
                "code": "ok",
                "channel": "sidecar",
                "host": HOST_ID,
                "request_id": request_id,
                "path": str(photo),
                "sidecar_path": str(nksc),
                "changed": bool(write_res.get("changed")),
                "backup_path": backup_path,
                "before_sha256": before_sha,
                "after_sha256": after_sha,
                "readback_verified": True,
                "replayed": False,
                "params": readback_params,
                "applied_params": list(expected_applied.keys()),
                "skipped_params": skipped_params,
                "requires_nx_reload": bool(write_res.get("requires_nx_reload", False)),
            }
            self._journal[request_id] = {
                "request_id": request_id,
                "action": "apply",
                "sidecar_path": str(nksc),
                "path": str(photo),
                "state": "done",
                "fingerprint": fingerprint,
                "timestamp": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "response": response,
            }
            self._save_journal_locked()
            return dict(response)

    def revert_sidecar(
        self,
        raw_path: str,
        *,
        request_id: str,
        expected_token: str,
        backup_path: str,
        allow_roots: tuple[Path, ...],
    ) -> dict[str, Any]:
        photo = validate_nx_path(
            raw_path,
            allow_roots=allow_roots,
            required=True,
            require_exists=True,
            enforce_allow_roots=True,
        )
        assert photo is not None
        nksc = resolve_nksc_target(photo, allow_roots=allow_roots)
        if not nksc.is_file():
            _fail(f"未找到对应的 .nksc 侧载文件：{nksc}", code="file_not_found")
        photo_key = _sidecar_photo_key(photo, nksc)
        backup = validate_backup_path(backup_path, nksc, allow_roots=allow_roots)
        backup_bytes = backup.read_bytes()
        backup_sha = hashlib.sha256(backup_bytes).hexdigest()

        fingerprint = _canonical_fingerprint({
            "action": "revert_last",
            "channel": "sidecar",
            "sidecar_path": str(nksc),
            "backup_path": str(backup),
        })

        with self._lock:
            existing = self._journal.get(request_id)
            if existing is not None:
                if existing.get("fingerprint") != fingerprint:
                    _fail(
                        f"request_id 冲突（{request_id} 已绑定不同参数或路径）。",
                        code="request_id_conflict",
                    )
                return {**dict(existing["response"]), "replayed": True}

            before_bytes = nksc.read_bytes()
            before_sha = hashlib.sha256(before_bytes).hexdigest()
            self._consume_token_locked(expected_token, nksc, before_sha)

            # Always preserve a fresh pre-revert .palantir.bak snapshot before restoring.
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
            pre_revert_bak = nksc.with_name(f".{nksc.name}.{stamp}.palantir.bak")
            pre_revert_bak.write_bytes(before_bytes)
            tmp = nksc.with_name(f".{nksc.name}.{stamp}.tmp")
            try:
                tmp.write_bytes(backup_bytes)
                os.replace(tmp, nksc)
            finally:
                tmp.unlink(missing_ok=True)

            # Verify restored bytes & XML parseability (fail-closed).
            after_sha = _sha256_file(nksc)
            if after_sha != backup_sha:
                _fail("恢复后 .nksc 字节校验与备份不一致。", code="readback_mismatch")
            try:
                restored_params, _ = read_nx_sidecar(photo_key)
            except NXSidecarError as exc:
                _fail(f"恢复后 .nksc 解析失败：{exc}", code="readback_mismatch")

            response = {
                "ok": True,
                "code": "ok",
                "channel": "sidecar",
                "host": HOST_ID,
                "request_id": request_id,
                "replayed": False,
                "path": str(photo),
                "sidecar_path": str(nksc),
                "restored_from": str(backup),
                "pre_revert_backup_path": str(pre_revert_bak),
                "before_sha256": before_sha,
                "after_sha256": after_sha,
                "readback_verified": True,
                "params": restored_params,
                "requires_nx_reload": True,
            }
            self._journal[request_id] = {
                "request_id": request_id,
                "action": "revert_last",
                "sidecar_path": str(nksc),
                "path": str(photo),
                "state": "done",
                "fingerprint": fingerprint,
                "timestamp": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "response": response,
            }
            self._save_journal_locked()
            return dict(response)

    def lookup_result(
        self,
        request_id: str,
        *,
        raw_path: str | None = None,
        allow_roots: tuple[Path, ...] = (),
    ) -> dict[str, Any] | None:
        checked_photo = (
            validate_nx_path(raw_path, allow_roots=allow_roots, required=False)
            if raw_path is not None
            else None
        )
        with self._lock:
            rec = self._journal.get(request_id)
            if rec is None:
                return None
            if checked_photo is not None:
                nksc = resolve_nksc_target(checked_photo, allow_roots=allow_roots)
                if rec.get("sidecar_path") != str(nksc) and rec.get("path") != str(checked_photo):
                    _fail("查询路径与已记录作业的目标路径不匹配。", code="path_mismatch")
            return {
                "ok": True,
                "channel": "sidecar",
                "request_id": request_id,
                "state": rec.get("state", "done"),
                "action": rec.get("action"),
                "timestamp": rec.get("timestamp"),
                "result": rec.get("response"),
            }
