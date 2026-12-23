"""Built-in loopback HTTP queue bridge for Nikon NX Studio (PalantirNX.dylib).

Structurally aligned with `NX-plugin/bridge/nx_bridge.py` and packaged inside
`palantir-sidecar` so the single unified `Palantír Studio.app` can talk to both
Lightroom Classic (:8766) and Nikon NX Studio (:8769) out of the box.
"""

from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import math
import os
import re
import threading
import time
import uuid
from datetime import UTC, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx

from .nx_host import DEFAULT_NX_BRIDGE_PORT, NX_PARAM_BY_NAME, NX_PARAMETERS

DEFAULT_STATE_DIR = Path.home() / ".local" / "state" / "palantir-nx" / "bridge"
MAX_BODY_BYTES = 4 * 1024 * 1024
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")

READ_ACTIONS = frozenset({"live_selection", "export_preview", "snapshot"})
WRITE_ACTIONS = frozenset({"apply", "revert_last"})
ALL_ACTIONS = READ_ACTIONS | WRITE_ACTIONS


def _iso_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _is_finite_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and type(val) is not bool and math.isfinite(float(val))


class NXBridgeFailure(Exception):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


class _JobSlot:
    def __init__(self, payload: dict[str, Any], *, fingerprint: str = ""):
        self.request_id: str = payload["request_id"]
        self.action: str = payload["action"]
        self.payload: dict[str, Any] = payload
        self.fingerprint: str = fingerprint
        self.state: str = "queued"
        self.claimed_by: str | None = None
        self.prepared_backup: str | None = None
        self.result: dict[str, Any] | None = None
        self.event = threading.Event()


def _job_fingerprint(job: dict[str, Any]) -> str:
    canonical = {
        k: v
        for k, v in job.items()
        if k not in ("protocol", "server_epoch", "instance_id")
    }
    raw = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    return hashlib.sha256(raw).hexdigest()


class NXBridgeCore:
    def __init__(
        self,
        *,
        state_dir: Path = DEFAULT_STATE_DIR,
        allow_write: bool = False,
        worker_lease_sec: float = 8.0,
    ):
        self.state_dir = state_dir
        self.state_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.state_dir, 0o700)
        self.prepares_dir = self.state_dir / "prepares"
        self.prepares_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.prepares_dir, 0o700)
        self.audit_path = self.state_dir / "audit.jsonl"

        self.allow_write = allow_write
        self.worker_lease_sec = worker_lease_sec
        self.server_epoch = str(uuid.uuid4())
        self.started_at = _iso_now()

        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._active_instance_id: str | None = None
        self._last_heartbeat_mono: float = 0.0
        self._jobs: dict[str, _JobSlot] = {}
        self._queue: list[str] = []
        self._inflight_request_id: str | None = None

    def _audit(self, kind: str, data: dict[str, Any]) -> None:
        rec = {"timestamp": _iso_now(), "server_epoch": self.server_epoch, "kind": kind, **data}
        line = json.dumps(rec, ensure_ascii=False) + "\n"
        fd = os.open(self.audit_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line.encode("utf-8"))
        finally:
            os.close(fd)

    def _worker_online_locked(self) -> bool:
        if not self._active_instance_id:
            return False
        return (time.monotonic() - self._last_heartbeat_mono) <= self.worker_lease_sec

    def health(self) -> dict[str, Any]:
        with self._lock:
            online = self._worker_online_locked()
            age = (
                round(time.monotonic() - self._last_heartbeat_mono, 3)
                if self._last_heartbeat_mono > 0
                else None
            )
            return {
                "ok": True,
                "protocol": 1,
                "host": "nx-studio",
                "server_epoch": self.server_epoch,
                "started_at": self.started_at,
                "allow_write": self.allow_write,
                "worker_online": online,
                "active_instance_id": self._active_instance_id if online else None,
                "last_heartbeat_age_sec": age,
                "queued_jobs": len(self._queue),
                "inflight_request_id": self._inflight_request_id,
                "contract_version": "palantir-nx-contract-v1",
                "parameter_count": len(NX_PARAMETERS),
            }

    def validate_call(self, body: dict[str, Any]) -> tuple[str, dict[str, Any], float]:
        if not isinstance(body, dict):
            raise NXBridgeFailure("invalid_request", "Request body must be a JSON object")
        action = body.get("action")
        if not isinstance(action, str) or action not in ALL_ACTIONS:
            raise NXBridgeFailure("invalid_request", f"Unsupported action: {action!r}")
        if action in WRITE_ACTIONS and not self.allow_write:
            raise NXBridgeFailure(
                "level_denied",
                "NX Bridge is in read-only mode; restart with --allow-write to permit writes",
                status=403,
            )
        request_id = body.get("request_id") or f"nx-{uuid.uuid4().hex[:16]}"
        if not isinstance(request_id, str) or not REQUEST_ID_RE.match(request_id):
            raise NXBridgeFailure("invalid_request", "Invalid request_id")
        timeout_sec = body.get("timeout_sec", 20.0)
        if not _is_finite_number(timeout_sec) or float(timeout_sec) <= 0 or float(timeout_sec) > 60:
            raise NXBridgeFailure("invalid_request", "timeout_sec must be within (0, 60]")

        job: dict[str, Any] = {
            "protocol": 1,
            "server_epoch": self.server_epoch,
            "request_id": request_id,
            "action": action,
        }
        if action == "export_preview":
            max_edge = body.get("max_edge", 1024)
            bad_edge = (
                not isinstance(max_edge, int)
                or type(max_edge) is bool
                or not (256 <= max_edge <= 1280)
            )
            if bad_edge:
                raise NXBridgeFailure(
                    "invalid_request", "max_edge must be an integer in [256, 1280]"
                )
            job["max_edge"] = max_edge
        elif action == "apply":
            expected_token = body.get("expected_token")
            if not isinstance(expected_token, str) or not expected_token.strip():
                raise NXBridgeFailure("invalid_request", "apply requires non-empty expected_token")
            params = body.get("params")
            if not isinstance(params, dict) or len(params) == 0:
                raise NXBridgeFailure("invalid_params", "apply requires non-empty params object")
            if len(params) > len(NX_PARAMETERS):
                raise NXBridgeFailure("invalid_params", "Too many NX parameters in one apply")
            cleaned: dict[str, float] = {}
            for key, value in params.items():
                spec = NX_PARAM_BY_NAME.get(key)
                if spec is None:
                    raise NXBridgeFailure("invalid_params", f"Unknown NX parameter: {key}")
                if not _is_finite_number(value):
                    raise NXBridgeFailure(
                        "invalid_params", f"Parameter {key} must be a finite number"
                    )
                fval = float(value)
                # WhiteBalanceAdjust can span wider custom ranges depending on WB mode.
                lo = -10000.0 if key == "WhiteBalanceAdjust" else spec.min
                hi = 20000.0 if key == "WhiteBalanceAdjust" else spec.max
                if fval < lo or fval > hi:
                    raise NXBridgeFailure(
                        "invalid_params",
                        f"Parameter {key}={fval} outside bounds [{lo}, {hi}]",
                    )
                cleaned[key] = fval
            job["expected_token"] = expected_token
            job["params"] = cleaned
        elif action == "revert_last":
            expected_token = body.get("expected_token")
            if expected_token is not None:
                if not isinstance(expected_token, str) or not expected_token.strip():
                    raise NXBridgeFailure("invalid_request", "expected_token must be non-empty")
                job["expected_token"] = expected_token

        return request_id, job, float(timeout_sec)

    def handle_lookup_result(self, body: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(body, dict):
            raise NXBridgeFailure("invalid_request", "Request body must be a JSON object")
        request_id = body.get("request_id")
        if not isinstance(request_id, str) or not REQUEST_ID_RE.match(request_id):
            raise NXBridgeFailure("invalid_request", "Invalid request_id")
        with self._lock:
            slot = self._jobs.get(request_id)
            if slot is None:
                raise NXBridgeFailure("not_found", f"Unknown request_id: {request_id}", 404)
            return {
                "ok": True,
                "request_id": request_id,
                "server_epoch": self.server_epoch,
                "action": slot.action,
                "state": slot.state,
                "prepared_backup": slot.prepared_backup,
                "result": slot.result,
            }

    def handle_call(self, body: dict[str, Any]) -> dict[str, Any]:
        if isinstance(body, dict) and body.get("action") == "result":
            return self.handle_lookup_result(body)
        request_id, job_payload, timeout_sec = self.validate_call(body)
        fp = _job_fingerprint(job_payload)
        with self._cond:
            existing = self._jobs.get(request_id)
            if existing is not None:
                if (
                    existing.fingerprint == fp
                    and existing.state == "done"
                    and existing.result is not None
                ):
                    return {
                        "ok": True,
                        "request_id": request_id,
                        "server_epoch": self.server_epoch,
                        "idempotent_replay": True,
                        "result": existing.result,
                    }
                raise NXBridgeFailure(
                    "request_id_conflict", f"Duplicate request_id: {request_id}", 409
                )
            if not self._worker_online_locked():
                raise NXBridgeFailure(
                    "bridge_unavailable", "No active PalantirNX plugin connected", 503
                )
            if len(self._queue) >= 16:
                raise NXBridgeFailure("queue_capacity", "Bridge queue is full", 429)
            slot = _JobSlot(job_payload, fingerprint=fp)
            self._jobs[request_id] = slot
            self._queue.append(request_id)
            self._cond.notify_all()

        self._audit("call_queued", {"request_id": request_id, "action": slot.action})
        finished = slot.event.wait(timeout=timeout_sec)
        with self._lock:
            if not finished:
                if slot.state == "queued":
                    slot.state = "expired"
                    if request_id in self._queue:
                        self._queue.remove(request_id)
                    raise NXBridgeFailure(
                        "bridge_timeout", "Timed out waiting for PalantirNX plugin", 504
                    )
                raise NXBridgeFailure("unknown_outcome", "Plugin claimed job but timed out", 504)
            result = slot.result or {"ok": False, "code": "bridge_internal_error"}
        self._audit(
            "call_completed",
            {"request_id": request_id, "action": slot.action, "ok": result.get("ok")},
        )
        return {
            "ok": bool(result.get("ok")),
            "request_id": request_id,
            "server_epoch": self.server_epoch,
            "prepared_backup": slot.prepared_backup,
            "result": result,
        }

    def handle_poll(self, body: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(body, dict) or body.get("protocol") != 1:
            raise NXBridgeFailure("invalid_request", "protocol must equal 1")
        instance_id = body.get("instance_id")
        if not isinstance(instance_id, str) or not instance_id.strip() or len(instance_id) > 160:
            raise NXBridgeFailure("invalid_request", "Invalid instance_id")
        ready = body.get("ready", True)
        if type(ready) is not bool:
            raise NXBridgeFailure("invalid_request", "ready must be boolean")
        wait_ms = body.get("wait_ms", 0)
        if not isinstance(wait_ms, int) or type(wait_ms) is bool or not (0 <= wait_ms <= 5000):
            raise NXBridgeFailure("invalid_request", "wait_ms must be integer in [0, 5000]")

        deadline = time.monotonic() + (wait_ms / 1000.0)
        with self._cond:
            self._active_instance_id = instance_id
            self._last_heartbeat_mono = time.monotonic()
            while ready and self._inflight_request_id is None and not self._queue:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(timeout=remaining)
                self._last_heartbeat_mono = time.monotonic()
            if ready and self._inflight_request_id is None and self._queue:
                next_id = self._queue.pop(0)
                slot = self._jobs[next_id]
                slot.state = "claimed"
                slot.claimed_by = instance_id
                self._inflight_request_id = next_id
                delivered = dict(slot.payload)
                delivered["instance_id"] = instance_id
                return {"protocol": 1, "server_epoch": self.server_epoch, "job": delivered}
            return {"protocol": 1, "server_epoch": self.server_epoch, "job": False}

    def _validate_envelope_locked(self, body: dict[str, Any]) -> _JobSlot:
        if not isinstance(body, dict) or body.get("protocol") != 1:
            raise NXBridgeFailure("invalid_request", "protocol must equal 1")
        if body.get("server_epoch") != self.server_epoch:
            raise NXBridgeFailure("session_mismatch", "server_epoch mismatch", 409)
        instance_id = body.get("instance_id")
        request_id = body.get("request_id")
        if not isinstance(instance_id, str) or not isinstance(request_id, str):
            raise NXBridgeFailure("invalid_request", "Missing instance_id or request_id")
        slot = self._jobs.get(request_id)
        if not slot or slot.state != "claimed" or slot.claimed_by != instance_id:
            raise NXBridgeFailure("not_claimed", "Job is not actively claimed", 409)
        self._last_heartbeat_mono = time.monotonic()
        return slot

    def handle_prepare(self, body: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            slot = self._validate_envelope_locked(body)
            if slot.action not in WRITE_ACTIONS:
                raise NXBridgeFailure("invalid_request", "prepare only allowed for write actions")
            before = body.get("before")
            if not isinstance(before, dict):
                raise NXBridgeFailure("invalid_request", "before snapshot object required")
            backup_file = self.prepares_dir / f"{slot.request_id}.before.json"
            payload = {
                "timestamp": _iso_now(),
                "request_id": slot.request_id,
                "action": slot.action,
                "before": before,
            }
            fd = os.open(backup_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd, json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"))
            finally:
                os.close(fd)
            slot.prepared_backup = str(backup_file)
            return {"ok": True, "backup_path": str(backup_file)}

    def handle_result(self, body: dict[str, Any]) -> dict[str, Any]:
        with self._cond:
            slot = self._validate_envelope_locked(body)
            result = body.get("result")
            if not isinstance(result, dict) or type(result.get("ok")) is not bool:
                raise NXBridgeFailure("invalid_result", "result must be object with boolean ok")
            slot.result = result
            slot.state = "done"
            if self._inflight_request_id == slot.request_id:
                self._inflight_request_id = None
            slot.event.set()
            self._cond.notify_all()
            return {"ok": True}


def _make_handler(core: NXBridgeCore):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            del format, args

        def _send_json(self, status: int, obj: dict[str, Any]) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict[str, Any]:
            length_hdr = self.headers.get("Content-Length")
            if length_hdr is None:
                raise NXBridgeFailure("invalid_request", "Missing Content-Length")
            try:
                length = int(length_hdr)
            except ValueError as exc:
                raise NXBridgeFailure("invalid_request", "Invalid Content-Length") from exc
            if length < 0 or length > MAX_BODY_BYTES:
                raise NXBridgeFailure("payload_too_large", "Payload too large", 413)
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except Exception as exc:
                raise NXBridgeFailure("invalid_request", f"Malformed JSON: {exc}") from exc
            if not isinstance(parsed, dict):
                raise NXBridgeFailure("invalid_request", "JSON root must be object")
            return parsed

        def do_GET(self) -> None:
            if self.path == "/bridge/health":
                self._send_json(HTTPStatus.OK, core.health())
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "code": "not_found"})

        def do_POST(self) -> None:
            try:
                if self.path in ("/bridge/poll", "/bridge/prepare", "/bridge/result"):
                    if self.headers.get("X-Palantir-Client", "") != "nx-studio":
                        raise NXBridgeFailure(
                            "forbidden", "Expected X-Palantir-Client: nx-studio", 403
                        )
                body = self._read_json()
                if self.path == "/bridge/poll":
                    resp = core.handle_poll(body)
                elif self.path == "/bridge/prepare":
                    resp = core.handle_prepare(body)
                elif self.path == "/bridge/result":
                    resp = core.handle_result(body)
                elif self.path == "/bridge/call":
                    resp = core.handle_call(body)
                else:
                    raise NXBridgeFailure("not_found", f"Unknown route: {self.path}", 404)
                self._send_json(HTTPStatus.OK, resp)
            except NXBridgeFailure as fail:
                self._send_json(
                    fail.status, {"ok": False, "code": fail.code, "message": fail.message}
                )
            except Exception as exc:
                self._send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"ok": False, "code": "bridge_internal_error", "message": str(exc)},
                )

    return Handler


class NXBridgeClient:
    """Async loopback HTTP client used by MCP `nx_studio` tool."""

    def __init__(self, settings: Any = None, *, port: int | None = None) -> None:
        if port is not None:
            self.port = port
        elif settings is not None and hasattr(settings, "nx_bridge_port"):
            self.port = int(settings.nx_bridge_port)
        else:
            self.port = DEFAULT_NX_BRIDGE_PORT
        self.base_url = f"http://127.0.0.1:{self.port}"

    async def call(
        self,
        action: str,
        *,
        request_id: str | None = None,
        expected_token: str | None = None,
        params: dict[str, Any] | None = None,
        max_edge: int | None = None,
        timeout_sec: float = 20.0,
    ) -> dict[str, Any]:
        is_write = action in WRITE_ACTIONS
        timeout = httpx.Timeout(
            connect=5.0,
            write=10.0,
            read=max(timeout_sec + 5.0, 25.0),
            pool=5.0,
        )
        try:
            async with httpx.AsyncClient(
                base_url=self.base_url,
                timeout=timeout,
                trust_env=False,
            ) as client:
                if action == "status":
                    resp = await client.get("/bridge/health")
                    data = resp.json()
                    return {"ok": bool(data.get("ok")), "bridge": data}

                body: dict[str, Any] = {"action": action, "timeout_sec": timeout_sec}
                if request_id is not None:
                    body["request_id"] = request_id
                if expected_token is not None:
                    body["expected_token"] = expected_token
                if params is not None:
                    body["params"] = params
                if max_edge is not None:
                    body["max_edge"] = max_edge
                resp = await client.post("/bridge/call", json=body)
                data = resp.json()
                if resp.status_code >= 400 or not isinstance(data, dict):
                    return {
                        "ok": False,
                        "code": (
                            data.get("code")
                            if isinstance(data, dict)
                            else "bridge_unavailable"
                        ),
                        "message": (
                            data.get("message")
                            if isinstance(data, dict)
                            else f"HTTP {resp.status_code}"
                        ),
                        "may_have_written": is_write and resp.status_code in (500, 504),
                    }
                return data
        except httpx.TimeoutException:
            return {
                "ok": False,
                "code": "unknown_outcome" if is_write else "bridge_timeout",
                "message": "等待 Nikon NX Studio Bridge 响应超时。",
                "may_have_written": is_write,
            }
        except (httpx.ConnectError, httpx.HTTPError, ValueError):
            return {
                "ok": False,
                "code": "bridge_unavailable",
                "message": f"无法连接本地 NX Bridge（{self.base_url}）。",
                "may_have_written": False,
            }


def start_server(
    host: str = "127.0.0.1",
    port: int = DEFAULT_NX_BRIDGE_PORT,
    state_dir: Path = DEFAULT_STATE_DIR,
    allow_write: bool = True,
) -> tuple[ThreadingHTTPServer, NXBridgeCore]:
    if not ipaddress.ip_address(host).is_loopback:
        raise ValueError(f"Refusing non-loopback host: {host}")
    core = NXBridgeCore(state_dir=state_dir, allow_write=allow_write)
    httpd = ThreadingHTTPServer((host, port), _make_handler(core))
    httpd.daemon_threads = True
    return httpd, core


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Palantír built-in Nikon NX loopback bridge")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=DEFAULT_NX_BRIDGE_PORT)
    parser.add_argument("--state-dir", type=Path, default=DEFAULT_STATE_DIR)
    parser.add_argument("--allow-write", action="store_true")
    args = parser.parse_args(argv)
    httpd, _ = start_server(
        host=args.host,
        port=args.port,
        state_dir=args.state_dir,
        allow_write=args.allow_write,
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
