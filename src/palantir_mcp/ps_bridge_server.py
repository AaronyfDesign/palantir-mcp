"""Palantír built-in Adobe Photoshop loopback bridge server and async client.

Default loopback endpoint: http://127.0.0.1:8770

Routes:
  GET  /bridge/health        -> bridge & UXP worker liveness + permission summary
  POST /bridge/worker/poll   -> long-poll claim (X-Palantir-Client: photoshop-uxp, 8s lease)
  POST /bridge/worker/ack    -> complete claimed job with readback verification
  POST /bridge/call          -> MCP / Studio client RPC entry point

Security guarantees:
- Loopback-only binding (refuses non-loopback hosts).
- Write operations require both startup level != read and explicit --allow-root.
- Every write requires a single-use 30s expected_token issued by doc_info, bound to
  server_epoch, active worker instance_id, doc_id, history_index, and layer_digest.
- Durable idempotent request_id journal (jobs.json, 0600); never replays interrupted
  in-flight jobs across restarts (converted to unknown_outcome).
- Write acks without readback_verified=true fail closed as readback_mismatch.
- Append-only JSONL audit log (0600) never records base64 image payloads or raw tokens.
"""

from __future__ import annotations

import argparse
import base64
import ipaddress
import json
import os
import secrets
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx

from ._compat import IS_WINDOWS
from .audit import AuditLog
from .ps_ops import (
    ACTIONS,
    MAX_PREVIEW_BYTES,
    REQUEST_ID_RE,
    TOKEN_ACTIONS,
    WORKER_READ_ACTIONS,
    WRITE_ACTIONS,
    PSOpsValidationError,
    compute_doc_state_digest,
    request_fingerprint,
    validate_ops,
    validate_optional_doc_path,
)
from .settings import Level, Settings

DEFAULT_PS_BRIDGE_PORT = 8770
HEARTBEAT_LEASE_SECONDS = 8.0
TOKEN_TTL_SECONDS = 30.0
DEFAULT_CALL_TIMEOUT_SECONDS = 25.0
MAX_QUEUE_DEPTH = 16
MAX_BODY_BYTES = 2 * 1024 * 1024


def default_state_dir() -> Path:
    if IS_WINDOWS:
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local"))
        return base / "palantir-ps" / "bridge"
    return Path.home() / ".local" / "state" / "palantir-ps" / "bridge"


def _iso_now() -> str:
    return datetime.now(UTC).isoformat()


class PSBridgeFailure(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        status: int = 400,
        *,
        may_have_written: bool = False,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.may_have_written = may_have_written
        self.extra = extra or {}

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": False,
            "code": self.code,
            "message": self.message,
            "may_have_written": self.may_have_written,
        }
        if self.extra:
            payload.update(self.extra)
        return payload


@dataclass
class _IssuedToken:
    token: str
    server_epoch: str
    instance_id: str
    doc_id: Any
    doc_path: str | None
    history_index: Any
    layer_digest: str
    state_digest: str
    issued_mono: float
    expires_mono: float
    consumed: bool = False

    def expected_state(self) -> dict[str, Any]:
        return {
            "doc_id": self.doc_id,
            "doc_path": self.doc_path,
            "history_index": self.history_index,
            "layer_digest": self.layer_digest,
            "state_digest": self.state_digest,
        }


@dataclass
class _JobRecord:
    request_id: str
    action: str
    path: str | None
    ops: dict[str, Any]
    fingerprint: str
    is_write: bool
    state: str = "queued"  # queued | claimed | done | expired | unknown_outcome
    claimed_by: str | None = None
    expected_state: dict[str, Any] | None = None
    result: dict[str, Any] | None = None
    created_at: str = field(default_factory=_iso_now)
    updated_at: str = field(default_factory=_iso_now)
    event: threading.Event = field(default_factory=threading.Event, repr=False)

    def to_wire_job(self, instance_id: str, server_epoch: str) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "protocol": 1,
            "server_epoch": server_epoch,
            "instance_id": instance_id,
            "request_id": self.request_id,
            "action": self.action,
            "ops": self.ops,
        }
        if self.path is not None:
            payload["path"] = self.path
        if self.expected_state is not None:
            payload["expected_state"] = self.expected_state
        return payload

    def to_persisted(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "action": self.action,
            "path": self.path,
            "ops": self.ops,
            "fingerprint": self.fingerprint,
            "is_write": self.is_write,
            "state": self.state,
            "claimed_by": self.claimed_by,
            "expected_state": self.expected_state,
            "result": _redact_for_persistence(self.result),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_persisted(cls, raw: dict[str, Any]) -> _JobRecord:
        rec = cls(
            request_id=str(raw["request_id"]),
            action=str(raw["action"]),
            path=raw.get("path"),
            ops=dict(raw.get("ops") or {}),
            fingerprint=str(raw["fingerprint"]),
            is_write=bool(raw.get("is_write", False)),
            state=str(raw.get("state", "unknown_outcome")),
            claimed_by=raw.get("claimed_by"),
            expected_state=raw.get("expected_state"),
            result=raw.get("result"),
            created_at=str(raw.get("created_at") or _iso_now()),
            updated_at=str(raw.get("updated_at") or _iso_now()),
        )
        rec.event.set()
        return rec


def _redact_for_persistence(result: dict[str, Any] | None) -> dict[str, Any] | None:
    """Strip ephemeral base64 previews and raw tokens before persisting to disk."""
    if not isinstance(result, dict):
        return result
    cleaned = dict(result)
    cleaned.pop("expected_token", None)
    data = cleaned.get("data")
    if isinstance(data, dict) and "base64" in data:
        data_copy = dict(data)
        data_copy.pop("base64", None)
        data_copy["base64_redacted"] = True
        cleaned["data"] = data_copy
    return cleaned


class PSBridgeCore:
    """Thread-safe Photoshop UXP job queue, single-use token issuer, and durable journal."""

    def __init__(
        self,
        *,
        state_dir: Path | None = None,
        level: Level = Level.READ,
        allow_roots: tuple[Path, ...] = (),
        allow_interactive_grant: bool = False,
        clock: Any = time.monotonic,
    ) -> None:
        self.state_dir = (state_dir or default_state_dir()).expanduser().resolve()
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not IS_WINDOWS:
            try:
                os.chmod(self.state_dir, 0o700)
            except OSError:
                pass
        self.level = Level(level)
        self.allow_roots = tuple(p.expanduser().resolve() for p in allow_roots)
        self.allow_interactive_grant = bool(allow_interactive_grant)
        self._clock = clock
        self.server_epoch = f"ps-{uuid.uuid4().hex[:12]}"
        self.jobs_file = self.state_dir / "jobs.json"
        self.audit = AuditLog(self.state_dir)

        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._active_instance_id: str | None = None
        self._worker_meta: dict[str, Any] = {}
        self._last_heartbeat_mono: float = 0.0
        self._inflight_request_id: str | None = None
        self._queue: list[str] = []
        self._jobs: dict[str, _JobRecord] = {}
        self._active_token: _IssuedToken | None = None
        self._last_doc_summary: dict[str, Any] | None = None

        self._load_persisted_jobs()

    @property
    def writes_enabled(self) -> bool:
        return self.level != Level.READ and bool(self.allow_roots)

    @property
    def interactive_writes_enabled(self) -> bool:
        """Desktop interactive mode allows non-destructive in-document layer writes.

        Filesystem writes (export_document) and path-bound writes still strictly
        require explicit allow_roots (either at startup or via authorize_root).
        """
        return self.level != Level.READ and (
            bool(self.allow_roots) or self.allow_interactive_grant
        )

    def _audit_event(self, event: str, detail: dict[str, Any]) -> None:
        # Never leak raw expected_token or base64 previews into audit records.
        safe = {
            k: v
            for k, v in detail.items()
            if k not in {"expected_token", "base64"}
        }
        self.audit.append({
            "host": "photoshop",
            "server_epoch": self.server_epoch,
            "event": event,
            **safe,
        })

    def _load_persisted_jobs(self) -> None:
        if not self.jobs_file.exists():
            return
        try:
            raw = json.loads(self.jobs_file.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(raw, dict) or not isinstance(raw.get("jobs"), dict):
            return
        changed = False
        for req_id, item in raw["jobs"].items():
            if not isinstance(item, dict):
                continue
            rec = _JobRecord.from_persisted(item)
            # Never auto-replay interrupted queued or claimed jobs across restarts.
            if rec.state in {"queued", "claimed"}:
                was_claimed = rec.state == "claimed"
                rec.state = "unknown_outcome"
                rec.updated_at = _iso_now()
                rec.result = {
                    "ok": False,
                    "code": "unknown_outcome",
                    "message": (
                        "Bridge 重启前任务未收到最终回执，已冻结为 unknown_outcome 且不重投递"
                    ),
                    "may_have_written": bool(was_claimed and rec.is_write),
                }
                changed = True
            self._jobs[req_id] = rec
        if changed:
            self._persist_jobs_locked()

    def _persist_jobs_locked(self) -> None:
        persisted = {
            "schema_version": 1,
            "server_epoch": self.server_epoch,
            "updated_at": _iso_now(),
            "jobs": {
                req_id: rec.to_persisted()
                for req_id, rec in self._jobs.items()
                if rec.is_write or rec.state == "unknown_outcome"
            },
        }
        encoded = json.dumps(
            persisted, ensure_ascii=False, indent=2, allow_nan=False
        ).encode("utf-8")
        tmp_path = self.state_dir / f".jobs.{os.getpid()}.{threading.get_ident()}.tmp"
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            view = memoryview(encoded)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError("jobs.json 写入失败")
                view = view[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp_path, self.jobs_file)

    def _worker_online_locked(self) -> bool:
        if not self._active_instance_id:
            return False
        return (self._clock() - self._last_heartbeat_mono) <= HEARTBEAT_LEASE_SECONDS

    def health(self) -> dict[str, Any]:
        with self._lock:
            online = self._worker_online_locked()
            age = None if not self._active_instance_id else round(
                max(0.0, self._clock() - self._last_heartbeat_mono), 3
            )
            return {
                "ok": True,
                "host": "photoshop",
                "protocol": 1,
                "server_epoch": self.server_epoch,
                "level": self.level.value,
                "writes_enabled": self.writes_enabled,
                "interactive_writes_enabled": self.interactive_writes_enabled,
                "allow_interactive_grant": self.allow_interactive_grant,
                "allow_roots": [str(p) for p in self.allow_roots],
                "worker_online": online,
                "active_instance_id": self._active_instance_id if online else None,
                "worker_meta": dict(self._worker_meta) if online else {},
                "heartbeat_age_sec": age,
                "heartbeat_lease_sec": HEARTBEAT_LEASE_SECONDS,
                "queue_depth": len(self._queue),
                "inflight": self._inflight_request_id is not None,
                "active_doc_summary": (
                    dict(self._last_doc_summary) if self._last_doc_summary else None
                ),
            }

    def _issue_token_locked(self, instance_id: str, doc_data: dict[str, Any]) -> _IssuedToken:
        now = self._clock()
        doc_path = doc_data.get("path") if isinstance(doc_data.get("path"), str) else None
        digest = compute_doc_state_digest(doc_data)
        tok = _IssuedToken(
            token=f"ps_tok_{secrets.token_urlsafe(24)}",
            server_epoch=self.server_epoch,
            instance_id=instance_id,
            doc_id=doc_data.get("doc_id"),
            doc_path=doc_path,
            history_index=doc_data.get("history_index"),
            layer_digest=str(doc_data.get("layer_digest") or ""),
            state_digest=digest,
            issued_mono=now,
            expires_mono=now + TOKEN_TTL_SECONDS,
            consumed=False,
        )
        # Refreshing doc_info immediately invalidates any prior token.
        self._active_token = tok
        self._last_doc_summary = {
            "doc_id": doc_data.get("doc_id"),
            "name": doc_data.get("name"),
            "path": doc_path,
            "width": doc_data.get("width"),
            "height": doc_data.get("height"),
            "color_mode": doc_data.get("color_mode"),
            "bit_depth": doc_data.get("bit_depth"),
            "history_index": doc_data.get("history_index"),
            "layer_count": doc_data.get("layer_count"),
        }
        return tok

    def _consume_token_locked(
        self, expected_token: Any, requested_path: str | None
    ) -> dict[str, Any]:
        if not isinstance(expected_token, str) or not expected_token.strip():
            raise PSBridgeFailure("invalid_params", "写操作必须提供非空 expected_token", 400)
        tok = self._active_token
        if tok is None or tok.token != expected_token:
            raise PSBridgeFailure(
                "stale_token", "expected_token 无效或已被更新的 doc_info 覆盖", 409
            )
        if tok.consumed:
            raise PSBridgeFailure(
                "stale_token", "expected_token 已单次消费，请重新调用 doc_info", 409
            )
        if self._clock() > tok.expires_mono:
            tok.consumed = True
            raise PSBridgeFailure(
                "stale_token", "expected_token 已超过 30 秒有效期，请重新调用 doc_info", 409
            )
        if tok.instance_id != self._active_instance_id:
            tok.consumed = True
            raise PSBridgeFailure(
                "stale_token", "Photoshop 插件实例已切换，请重新调用 doc_info", 409
            )
        if requested_path and tok.doc_path:
            try:
                norm_req = str(Path(requested_path).expanduser().resolve(strict=False))
                norm_tok = str(Path(tok.doc_path).expanduser().resolve(strict=False))
            except OSError:
                norm_req, norm_tok = requested_path, tok.doc_path
            if norm_req != norm_tok:
                raise PSBridgeFailure(
                    "path_mismatch",
                    "请求 path 与当前活动文档路径不一致，拒绝写入",
                    409,
                )
        tok.consumed = True
        return tok.expected_state()

    def _lookup_result(self, body: dict[str, Any]) -> dict[str, Any]:
        req_id = body.get("request_id")
        if not isinstance(req_id, str) or not REQUEST_ID_RE.fullmatch(req_id):
            raise PSBridgeFailure("invalid_params", "result 查询需要合法的 request_id", 400)
        req_path = validate_optional_doc_path(body.get("path"), allow_roots=self.allow_roots)
        with self._lock:
            rec = self._jobs.get(req_id)
            if rec is None:
                raise PSBridgeFailure("result_not_found", f"未找到 request_id={req_id} 的记录", 404)
            if req_path and rec.path and req_path != rec.path:
                raise PSBridgeFailure("path_mismatch", "result 查询 path 与原记录不一致", 409)
            return {
                "ok": True,
                "request_id": rec.request_id,
                "action": rec.action,
                "state": rec.state,
                "path": rec.path,
                "created_at": rec.created_at,
                "updated_at": rec.updated_at,
                "server_epoch": self.server_epoch,
                "result": rec.result,
            }

    def handle_call(self, body: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(body, dict):
            raise PSBridgeFailure("invalid_request", "请求体必须是 JSON 对象", 400)
        action = body.get("action")
        if action == "authorize_root":
            if not self.allow_interactive_grant:
                raise PSBridgeFailure(
                    "forbidden",
                    "当前 Photoshop Bridge 未开启界面授权模式（需 --allow-interactive-grant）",
                    403,
                )
            raw_root = body.get("root")
            if (
                not isinstance(raw_root, str)
                or not raw_root.strip()
                or len(raw_root) > 1024
                or not os.path.isabs(raw_root)
                or not os.path.isdir(raw_root)
                or os.path.islink(raw_root)
            ):
                raise PSBridgeFailure("invalid_path", "授权目录无效或不存在", 400)
            resolved = Path(raw_root).resolve()
            if resolved == Path(resolved.anchor) or resolved == Path.home().resolve():
                raise PSBridgeFailure(
                    "invalid_path",
                    "拒绝授权系统根目录或用户主目录，请授权具体的照片文件夹",
                    400,
                )
            with self._cond:
                updated = tuple(dict.fromkeys((*self.allow_roots, resolved)))
                self.allow_roots = updated
            self._audit_event("authorize_root", {"root": str(resolved)})
            return {
                "ok": True,
                "code": "ok",
                "root": str(resolved),
                "allow_roots": [str(r) for r in updated],
            }
        if not isinstance(action, str) or action not in ACTIONS:
            raise PSBridgeFailure("invalid_params", f"未知的 action: {action!r}", 400)

        if action == "status":
            return {"ok": True, "action": "status", "bridge": self.health()}

        if action == "result":
            try:
                return self._lookup_result(body)
            except PSOpsValidationError as exc:
                raise PSBridgeFailure(exc.code, exc.message, 400) from exc

        is_write = action in WRITE_ACTIONS
        timeout_raw = body.get("timeout_sec", DEFAULT_CALL_TIMEOUT_SECONDS)
        if type(timeout_raw) not in (int, float) or not (1.0 <= float(timeout_raw) <= 60.0):
            raise PSBridgeFailure("invalid_params", "timeout_sec 必须在 1..60 秒之间", 400)
        timeout_sec = float(timeout_raw)

        try:
            checked_path = validate_optional_doc_path(
                body.get("path"), allow_roots=self.allow_roots
            )
            norm_ops = validate_ops(action, body.get("ops"), allow_roots=self.allow_roots)
        except PSOpsValidationError as exc:
            denied_codes = {"write_denied", "path_outside_allow_root", "symlink_rejected"}
            status = 403 if exc.code in denied_codes else 400
            if exc.code == "export_target_exists":
                status = 409
            raise PSBridgeFailure(exc.code, exc.message, status) from exc

        if is_write:
            req_id = body.get("request_id")
            if not isinstance(req_id, str) or not REQUEST_ID_RE.fullmatch(req_id):
                raise PSBridgeFailure(
                    "invalid_params", "写操作必须提供 1..80 位字母数字/_/- 的 request_id", 400
                )
        else:
            req_id = body.get("request_id")
            if req_id is None:
                req_id = f"ps_read_{uuid.uuid4().hex[:16]}"
            elif not isinstance(req_id, str) or not REQUEST_ID_RE.fullmatch(req_id):
                raise PSBridgeFailure("invalid_params", "request_id 格式非法", 400)

        fp = request_fingerprint(action, checked_path, norm_ops)

        with self._cond:
            existing = self._jobs.get(req_id)
            if existing is not None:
                if existing.fingerprint != fp:
                    raise PSBridgeFailure(
                        "request_id_conflict",
                        f"request_id={req_id} 已用于不同参数请求，拒绝覆盖或重放",
                        409,
                    )
                if existing.state in {"done", "expired", "unknown_outcome"}:
                    return {
                        "ok": bool((existing.result or {}).get("ok")),
                        "request_id": existing.request_id,
                        "action": existing.action,
                        "state": existing.state,
                        "replayed_cached_result": True,
                        "server_epoch": self.server_epoch,
                        "result": existing.result,
                    }
                # Still in-flight with identical intent: wait on existing event.
                rec = existing
            else:
                if is_write:
                    needs_disk_root = action == "export_document" or checked_path is not None
                    permitted = (
                        self.writes_enabled if needs_disk_root else self.interactive_writes_enabled
                    )
                    if not permitted:
                        raise PSBridgeFailure(
                            "write_denied",
                            "Photoshop Bridge 当前未授权写入（需 patch/full 与 --allow-root）",
                            403,
                        )
                if not self._worker_online_locked():
                    raise PSBridgeFailure(
                        "bridge_unavailable",
                        "未检测到在线的 PalantirPS UXP 插件连接（请先在 Photoshop 中启用插件）",
                        503,
                    )
                if len(self._queue) >= MAX_QUEUE_DEPTH:
                    raise PSBridgeFailure("queue_capacity", "Photoshop Bridge 任务队列已满", 429)

                expected_state = None
                if action in TOKEN_ACTIONS:
                    expected_state = self._consume_token_locked(
                        body.get("expected_token"), checked_path
                    )

                rec = _JobRecord(
                    request_id=req_id,
                    action=action,
                    path=checked_path,
                    ops=norm_ops,
                    fingerprint=fp,
                    is_write=is_write,
                    expected_state=expected_state,
                )
                self._jobs[req_id] = rec
                self._queue.append(req_id)
                if is_write:
                    self._persist_jobs_locked()
                self._cond.notify_all()
                self._audit_event("call_queued", {
                    "request_id": req_id,
                    "action": action,
                    "is_write": is_write,
                    "path": checked_path,
                })

        finished = rec.event.wait(timeout=timeout_sec)
        with self._lock:
            if not finished:
                if rec.state == "queued":
                    rec.state = "expired"
                    rec.updated_at = _iso_now()
                    rec.result = {
                        "ok": False,
                        "code": "bridge_timeout",
                        "message": "等待 Photoshop UXP 插件领取任务超时",
                        "may_have_written": False,
                    }
                    if req_id in self._queue:
                        self._queue.remove(req_id)
                    if rec.is_write:
                        self._persist_jobs_locked()
                    self._audit_event("call_timeout_queued", {
                        "request_id": req_id, "action": action, "may_have_written": False,
                    })
                    raise PSBridgeFailure(
                        "bridge_timeout",
                        "等待 Photoshop UXP 插件领取任务超时",
                        504,
                        may_have_written=False,
                        extra={"request_id": req_id},
                    )
                rec.state = "unknown_outcome"
                rec.updated_at = _iso_now()
                rec.result = {
                    "ok": False,
                    "code": "unknown_outcome",
                    "message": (
                        "UXP 插件已领取任务但超时未回执，请用同一 request_id 查询 result，禁止重放"
                    ),
                    "may_have_written": rec.is_write,
                }
                if rec.is_write:
                    self._persist_jobs_locked()
                self._audit_event("call_unknown_outcome", {
                    "request_id": req_id, "action": action, "may_have_written": rec.is_write,
                })
                raise PSBridgeFailure(
                    "unknown_outcome",
                    "UXP 插件已领取任务但超时未回执，请用同一 request_id 查询 result，禁止重放",
                    504,
                    may_have_written=rec.is_write,
                    extra={"request_id": req_id},
                )
            final_result = dict(rec.result or {"ok": False, "code": "bridge_internal_error"})
            final_state = rec.state
            if not rec.is_write and rec.state == "done":
                # Keep memory bounded for ephemeral read calls; keep write jobs in durable store.
                self._jobs.pop(req_id, None)

        self._audit_event("call_completed", {
            "request_id": req_id,
            "action": action,
            "ok": bool(final_result.get("ok")),
            "code": final_result.get("code"),
            "state": final_state,
            "may_have_written": bool(final_result.get("may_have_written", False)),
        })
        return {
            "ok": bool(final_result.get("ok")),
            "request_id": req_id,
            "action": action,
            "state": final_state,
            "server_epoch": self.server_epoch,
            "result": final_result,
        }

    def handle_worker_poll(self, body: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(body, dict) or body.get("protocol") != 1:
            raise PSBridgeFailure("invalid_request", "protocol 必须等于 1", 400)
        instance_id = body.get("instance_id")
        if not isinstance(instance_id, str) or not instance_id.strip() or len(instance_id) > 160:
            raise PSBridgeFailure("invalid_request", "instance_id 无效", 400)
        ready = body.get("ready", True)
        if type(ready) is not bool:
            raise PSBridgeFailure("invalid_request", "ready 必须是布尔值", 400)
        wait_ms = body.get("wait_ms", 0)
        if type(wait_ms) is not int or not (0 <= wait_ms <= 5000):
            raise PSBridgeFailure("invalid_request", "wait_ms 必须是 0..5000 的整数", 400)
        meta = body.get("meta")
        if meta is not None and not isinstance(meta, dict):
            raise PSBridgeFailure("invalid_request", "meta 必须是对象", 400)

        deadline = self._clock() + (wait_ms / 1000.0)
        with self._cond:
            prev_instance = self._active_instance_id
            self._active_instance_id = instance_id
            self._last_heartbeat_mono = self._clock()
            if isinstance(meta, dict):
                self._worker_meta = {
                    k: str(v)[:120]
                    for k, v in meta.items()
                    if (
                        isinstance(k, str)
                        and len(k) <= 40
                        and isinstance(v, (str, int, float, bool))
                    )
                }
            # If a new plugin generation replaced a timed-out worker, freeze any stuck inflight job.
            if (
                prev_instance
                and prev_instance != instance_id
                and self._inflight_request_id is not None
            ):
                stuck = self._jobs.get(self._inflight_request_id)
                if stuck is not None and stuck.state == "claimed":
                    stuck.state = "unknown_outcome"
                    stuck.updated_at = _iso_now()
                    stuck.result = {
                        "ok": False,
                        "code": "unknown_outcome",
                        "message": "原 UXP 插件实例失联并被新实例接管，任务结果未知且不重投递",
                        "may_have_written": stuck.is_write,
                    }
                    if stuck.is_write:
                        self._persist_jobs_locked()
                    stuck.event.set()
                self._inflight_request_id = None

            while ready and self._inflight_request_id is None and not self._queue:
                remaining = deadline - self._clock()
                if remaining <= 0:
                    break
                self._cond.wait(timeout=remaining)
                self._last_heartbeat_mono = self._clock()

            if ready and self._inflight_request_id is None and self._queue:
                next_id = self._queue.pop(0)
                rec = self._jobs[next_id]
                rec.state = "claimed"
                rec.claimed_by = instance_id
                rec.updated_at = _iso_now()
                self._inflight_request_id = next_id
                if rec.is_write:
                    self._persist_jobs_locked()
                return {
                    "protocol": 1,
                    "server_epoch": self.server_epoch,
                    "job": rec.to_wire_job(instance_id, self.server_epoch),
                }
            return {
                "protocol": 1,
                "server_epoch": self.server_epoch,
                "job": None,
            }

    def handle_worker_ack(self, body: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(body, dict) or body.get("protocol") != 1:
            raise PSBridgeFailure("invalid_request", "protocol 必须等于 1", 400)
        if body.get("server_epoch") != self.server_epoch:
            raise PSBridgeFailure("session_mismatch", "server_epoch 不匹配", 409)
        instance_id = body.get("instance_id")
        req_id = body.get("request_id")
        if not isinstance(instance_id, str) or not isinstance(req_id, str):
            raise PSBridgeFailure("invalid_request", "缺少 instance_id 或 request_id", 400)
        raw_result = body.get("result")
        if not isinstance(raw_result, dict) or type(raw_result.get("ok")) is not bool:
            raise PSBridgeFailure("invalid_result", "result 必须是包含布尔 ok 字段的对象", 400)

        with self._cond:
            self._last_heartbeat_mono = self._clock()
            rec = self._jobs.get(req_id)
            if (
                rec is None
                or rec.claimed_by != instance_id
                or rec.state not in {"claimed", "unknown_outcome"}
            ):
                raise PSBridgeFailure("not_claimed", "任务未处于该实例已领取状态", 409)

            result = dict(raw_result)
            if rec.action == "export_preview" and result.get("ok"):
                data = result.get("data")
                if not isinstance(data, dict) or not isinstance(data.get("base64"), str):
                    result = {
                        "ok": False,
                        "code": "invalid_preview",
                        "message": "export_preview 回执缺少 base64 数据",
                        "may_have_written": False,
                    }
                else:
                    try:
                        decoded = base64.b64decode(data["base64"], validate=True)
                    except Exception:
                        decoded = b""
                    if not decoded or len(decoded) > MAX_PREVIEW_BYTES:
                        result = {
                            "ok": False,
                            "code": "preview_too_large",
                            "message": f"预览图载荷无效或超过 {MAX_PREVIEW_BYTES} 字节限制",
                            "may_have_written": False,
                        }
                    else:
                        data = dict(data)
                        data["byte_length"] = len(decoded)
                        result["data"] = data

            if rec.is_write and result.get("ok") is True:
                if result.get("readback_verified") is not True:
                    result = {
                        "ok": False,
                        "code": "readback_mismatch",
                        "message": "写操作缺少 readback_verified=true 写后回读校验，已按失败拦截",
                        "may_have_written": True,
                        "raw_data": result.get("data"),
                    }
                else:
                    result.setdefault("may_have_written", True)
            elif rec.is_write and result.get("ok") is False:
                result.setdefault("may_have_written", result.get("code") != "stale_token")

            if rec.action == "doc_info" and result.get("ok") is True:
                doc_data = result.get("data")
                if not isinstance(doc_data, dict) or "doc_id" not in doc_data:
                    result = {
                        "ok": False,
                        "code": "invalid_doc_info",
                        "message": "doc_info 回执缺少 doc_id",
                        "may_have_written": False,
                    }
                else:
                    issued = self._issue_token_locked(instance_id, doc_data)
                    result["expected_token"] = issued.token
                    result["token_expires_in_seconds"] = int(TOKEN_TTL_SECONDS)
                    result["state_digest"] = issued.state_digest

            rec.result = result
            rec.state = "done"
            rec.updated_at = _iso_now()
            if self._inflight_request_id == req_id:
                self._inflight_request_id = None
            if rec.is_write:
                self._persist_jobs_locked()
            rec.event.set()
            self._cond.notify_all()
            return {"ok": True}


def _make_handler(core: PSBridgeCore):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            del format, args

        def _send_json(self, status: int, obj: dict[str, Any]) -> None:
            raw = json.dumps(obj, ensure_ascii=False, allow_nan=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict[str, Any]:
            length_hdr = self.headers.get("Content-Length")
            if length_hdr is None:
                raise PSBridgeFailure("invalid_request", "缺少 Content-Length 头", 400)
            try:
                length = int(length_hdr)
            except ValueError as exc:
                raise PSBridgeFailure("invalid_request", "Content-Length 非法", 400) from exc
            if length < 0 or length > MAX_BODY_BYTES:
                raise PSBridgeFailure("payload_too_large", "请求体超过大小限制", 413)
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except Exception as exc:
                raise PSBridgeFailure("invalid_request", f"JSON 解析失败: {exc}", 400) from exc
            if not isinstance(parsed, dict):
                raise PSBridgeFailure("invalid_request", "JSON 根节点必须是对象", 400)
            return parsed

        def do_GET(self) -> None:
            if self.path == "/bridge/health":
                self._send_json(HTTPStatus.OK, core.health())
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "code": "not_found"})

        def do_POST(self) -> None:
            try:
                if self.path in ("/bridge/worker/poll", "/bridge/worker/ack"):
                    if self.headers.get("X-Palantir-Client", "") != "photoshop-uxp":
                        raise PSBridgeFailure(
                            "forbidden",
                            "缺少 X-Palantir-Client: photoshop-uxp 请求头",
                            403,
                        )
                body = self._read_json()
                if self.path == "/bridge/worker/poll":
                    resp = core.handle_worker_poll(body)
                elif self.path == "/bridge/worker/ack":
                    resp = core.handle_worker_ack(body)
                elif self.path == "/bridge/call":
                    resp = core.handle_call(body)
                else:
                    raise PSBridgeFailure("not_found", f"未知路由: {self.path}", 404)
                self._send_json(HTTPStatus.OK, resp)
            except PSBridgeFailure as fail:
                self._send_json(fail.status, fail.to_payload())
            except Exception as exc:
                self._send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {
                        "ok": False,
                        "code": "bridge_internal_error",
                        "message": str(exc),
                        "may_have_written": False,
                    },
                )

    return Handler


def start_server(
    *,
    host: str = "127.0.0.1",
    port: int = DEFAULT_PS_BRIDGE_PORT,
    state_dir: Path | None = None,
    level: Level = Level.READ,
    allow_roots: tuple[Path, ...] = (),
    allow_interactive_grant: bool = False,
) -> tuple[ThreadingHTTPServer, PSBridgeCore]:
    if not ipaddress.ip_address(host).is_loopback:
        raise ValueError(f"拒绝监听非本地回环地址: {host}")
    core = PSBridgeCore(
        state_dir=state_dir,
        level=level,
        allow_roots=allow_roots,
        allow_interactive_grant=allow_interactive_grant,
    )
    httpd = ThreadingHTTPServer((host, port), _make_handler(core))
    httpd.daemon_threads = True
    return httpd, core


class PSBridgeClient:
    """Async loopback HTTP client used by MCP Server and Palantír Studio."""

    def __init__(self, settings: Settings | None = None, *, port: int | None = None) -> None:
        resolved_port = port if port is not None else (
            settings.ps_bridge_port if settings is not None else DEFAULT_PS_BRIDGE_PORT
        )
        self.base_url = f"http://127.0.0.1:{resolved_port}"

    async def call(
        self,
        action: str,
        *,
        path: str | None = None,
        request_id: str | None = None,
        expected_token: str | None = None,
        ops: dict[str, Any] | None = None,
        timeout_sec: float = DEFAULT_CALL_TIMEOUT_SECONDS,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"action": action}
        if path is not None:
            payload["path"] = path
        if request_id is not None:
            payload["request_id"] = request_id
        if expected_token is not None:
            payload["expected_token"] = expected_token
        if ops is not None:
            payload["ops"] = ops
        if action in WORKER_READ_ACTIONS or action in WRITE_ACTIONS:
            payload["timeout_sec"] = timeout_sec

        is_write = action in WRITE_ACTIONS
        http_timeout = httpx.Timeout(
            connect=5.0,
            write=10.0,
            pool=10.0,
            read=timeout_sec + 5.0,
        )
        try:
            async with httpx.AsyncClient(
                base_url=self.base_url,
                timeout=http_timeout,
                trust_env=False,
            ) as client:
                response = await client.post(
                    "/bridge/call",
                    json=payload,
                    headers={"X-Palantir-Client": "mcp"},
                )
        except httpx.TimeoutException:
            return {
                "ok": False,
                "code": "unknown_outcome" if is_write else "bridge_timeout",
                "message": (
                    "Photoshop Bridge 响应超时，写结果未知，请用同一 request_id 查 result，勿重放"
                    if is_write
                    else "Photoshop Bridge 读取超时"
                ),
                "may_have_written": is_write,
                **({"request_id": request_id} if request_id else {}),
            }
        except httpx.HTTPError as exc:
            return {
                "ok": False,
                "code": "bridge_unavailable",
                "message": f"无法连接本地 Photoshop Bridge ({self.base_url}): {exc}",
                "may_have_written": False,
            }

        try:
            data = response.json()
        except Exception:
            return {
                "ok": False,
                "code": "bridge_invalid_response",
                "message": f"Photoshop Bridge 返回非 JSON 响应 (HTTP {response.status_code})",
                "may_have_written": is_write,
            }
        if not isinstance(data, dict):
            return {
                "ok": False,
                "code": "bridge_invalid_response",
                "message": "Photoshop Bridge 响应格式非法",
                "may_have_written": is_write,
            }
        return data


    async def authorize_root(self, root: str) -> dict[str, Any]:
        """Request interactive directory authorization on a loopback PS bridge."""
        try:
            async with httpx.AsyncClient(
                base_url=self.base_url,
                timeout=httpx.Timeout(connect=5.0, write=5.0, pool=5.0, read=10.0),
                trust_env=False,
            ) as client:
                response = await client.post(
                    "/bridge/call",
                    json={"action": "authorize_root", "root": root},
                    headers={"X-Palantir-Client": "mcp"},
                )
        except httpx.HTTPError as exc:
            return {
                "ok": False,
                "code": "bridge_unavailable",
                "message": f"无法连接本地 Photoshop Bridge ({self.base_url}): {exc}",
            }
        try:
            data = response.json()
        except Exception:
            return {
                "ok": False,
                "code": "bridge_invalid_response",
                "message": f"Photoshop Bridge 返回非 JSON 响应 (HTTP {response.status_code})",
            }
        return data if isinstance(data, dict) else {"ok": False, "code": "bridge_invalid_response"}


PS_BRIDGE_PORT_POOL: tuple[int, ...] = tuple(range(8770, 8780))


def start_server_with_fallback(
    *,
    host: str = "127.0.0.1",
    preferred_port: int = DEFAULT_PS_BRIDGE_PORT,
    state_dir: Path | None = None,
    level: Level = Level.READ,
    allow_roots: tuple[Path, ...] = (),
    allow_interactive_grant: bool = False,
    allow_fallback: bool = True,
) -> tuple[Any, Any, int]:
    """Start PS bridge on preferred_port, falling back across 8770..8779 on port conflict."""
    candidates = [preferred_port]
    if allow_fallback:
        for p in PS_BRIDGE_PORT_POOL:
            if p != preferred_port:
                candidates.append(p)
    last_exc: OSError | None = None
    for port in candidates:
        try:
            httpd, service = start_server(
                host=host,
                port=port,
                state_dir=state_dir,
                level=level,
                allow_roots=allow_roots,
                allow_interactive_grant=allow_interactive_grant,
            )
            return httpd, service, int(httpd.server_address[1])
        except OSError as exc:
            last_exc = exc
            if not allow_fallback:
                raise
    assert last_exc is not None
    raise last_exc


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Palantír built-in Adobe Photoshop loopback bridge"
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("PALANTIR_PS_BRIDGE_PORT", DEFAULT_PS_BRIDGE_PORT)),
    )
    parser.add_argument(
        "--port-auto",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Fall back across 8770-8779 if --port is unavailable",
    )
    parser.add_argument("--state-dir", type=Path, default=default_state_dir())
    parser.add_argument("--level", choices=list(Level), default="read")
    parser.add_argument("--allow-root", type=Path, action="append", default=[])
    parser.add_argument(
        "--allow-interactive-grant",
        action="store_true",
        default=False,
        help="Allow desktop Studio UI to authorize photo folders and non-destructive layer writes",
    )
    args = parser.parse_args(argv)
    httpd, _, _ = start_server_with_fallback(
        host=args.host,
        preferred_port=args.port,
        state_dir=args.state_dir,
        level=Level(args.level),
        allow_roots=tuple(args.allow_root),
        allow_interactive_grant=args.allow_interactive_grant,
        allow_fallback=args.port_auto,
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
