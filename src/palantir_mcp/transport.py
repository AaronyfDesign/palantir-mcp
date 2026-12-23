"""Loopback-only privileged plugin endpoints, separate from the MCP protocol."""

import ipaddress
import json
import logging
import re
from pathlib import Path
from threading import Lock
from time import monotonic
from uuid import uuid4

import anyio
import mcp.shared.session
from starlette.requests import Request
from starlette.responses import JSONResponse

from .audit import request_id
from .catalog import RAW_SIDECAR_SUFFIXES, Catalog
from .files import FilePolicy
from .params import finite
from .settings import Level, Settings
from .sidecar_sync import MANUAL

MAX_BODY_BYTES = 64 * 1024
MAX_SYNC_SETTINGS_DEPTH = 64


class _SessionValidationLogFilter(logging.Filter):
    """Keep SDK validation diagnostics, never their raw request or exception data."""

    def filter(self, record: logging.LogRecord) -> bool:
        # This SDK logs via logging.warning/debug (root), not a named logger.
        # Match the actual source module as well as the specific diagnostics.
        if (record.pathname == mcp.shared.session.__file__
                and isinstance(record.msg, str)
                and record.msg.startswith(("Failed to validate request:",
                                           "Message that failed validation:"))):
            record.msg = "MCP request validation failed; request details redacted"
            record.args = ()
            record.exc_info = None
            record.exc_text = None
            record.stack_info = None
            record.__dict__.pop("message", None)
        return True


_session_log_filter = _SessionValidationLogFilter()
_session_log_filter_lock = Lock()


def install_session_log_filter() -> None:
    """Idempotent for both stdio and HTTP; leave all unrelated logging intact."""
    with _session_log_filter_lock:
        logging.getLogger().addFilter(_session_log_filter)
        logging.getLogger("mcp.shared.session").addFilter(_session_log_filter)


class HttpFailure(Exception):
    def __init__(self, code: str, status: int = 400):
        self.code, self.status = code, status
        super().__init__(code)


def _json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _invalid_constant(_):
    raise ValueError("nonfinite number")


async def plugin_body(request: Request, settings: Settings) -> dict:
    """Bound the stream before parsing; no CORS/Origin or browser fetch callers."""
    if (request.headers.get("host") != f"127.0.0.1:{settings.port}"
            or "origin" in request.headers or request.url.query
            or any(name.startswith("sec-fetch-") for name in request.headers)
            or request.headers.get("x-palantir-client") != "lightroom"):
        raise HttpFailure("forbidden", 403)
    try:
        if request.client is None or not ipaddress.ip_address(request.client.host).is_loopback:
            raise ValueError
    except ValueError:
        raise HttpFailure("forbidden", 403) from None
    if (request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            != "application/json"
            or request.headers.get("content-encoding", "identity") != "identity"):
        raise HttpFailure("invalid_request", 415)
    length = request.headers.get("content-length")
    if length is not None:
        if not length.isascii() or not length.isdigit():
            raise HttpFailure("invalid_request")
        if len(length) > 10 or int(length) > MAX_BODY_BYTES:
            raise HttpFailure("payload_too_large", 413)
    data = bytearray()
    try:
        with anyio.fail_after(10):
            async for chunk in request.stream():
                if len(data) + len(chunk) > MAX_BODY_BYTES:
                    raise HttpFailure("payload_too_large", 413)
                data.extend(chunk)
        body = json.loads(data.decode("utf-8"), object_pairs_hook=_json_object,
                          parse_constant=_invalid_constant)
        if not isinstance(body, dict):
            raise ValueError
    except (ValueError, RecursionError, TimeoutError):
        raise HttpFailure("invalid_request") from None
    return body


def _response(payload: dict, status: int = 200) -> JSONResponse:
    return JSONResponse(payload, status_code=status, headers={"Cache-Control": "no-store"})


_HTTP_ERROR_MESSAGES = {
    "invalid_request": "本地请求参数无效，请检查请求格式与参数。",
    "forbidden": "本地服务拒绝访问，请检查客户端标识及回环访问配置。",
    "payload_too_large": "本地请求体积过大，已拒绝处理。",
}


def _error(code: str, status: int) -> JSONResponse:
    return _response(
        {"error": {"code": code, "message": _HTTP_ERROR_MESSAGES.get(code, code)}},
        status,
    )


def manual_sync_result(reason: str, *, dispatched: bool | None = None) -> dict:
    """Keep committed writes intact; an exception may leave menu dispatch unknown."""
    return {"status": "manual_sync_required", "reason": reason, "completed": False,
            "dispatched": dispatched, "catalog_verified": False, "sidecar_verified": False,
            "gui_verified": False, "message": MANUAL}


def checked_sync_result(outcome: dict) -> dict:
    """A status label alone is not evidence of a dispatched, verified D4 operation."""
    if not isinstance(outcome, dict) or outcome.get("status") not in {
        "manual_sync_required", "parameters_verified", "disabled", "unchanged",
    }:
        raise ValueError("invalid_sync_result")
    for key in ("catalog_verified", "sidecar_verified"):
        if key in outcome and type(outcome[key]) is not bool:
            raise ValueError("invalid_sync_result")
    if outcome.get("dispatched") is not None and type(outcome["dispatched"]) is not bool:
        raise ValueError("invalid_sync_result")
    if outcome["status"] == "parameters_verified":
        if not all(outcome.get(key) is True for key in (
            "catalog_verified", "sidecar_verified", "dispatched",
        )):
            raise ValueError("invalid_sync_result")
    elif outcome.get("catalog_verified") is True:
        raise ValueError("invalid_sync_result")
    if outcome["status"] in {"disabled", "unchanged"} and (
        outcome.get("dispatched") is not False or outcome.get("sidecar_verified") is True
    ):
        raise ValueError("invalid_sync_result")
    return {"catalog_verified": False, "sidecar_verified": False, "dispatched": None,
            **outcome, "completed": False, "gui_verified": False}


def http_sync_result(outcome: dict) -> dict:
    """A bounded plugin receipt; detailed evidence stays in the synchronizer's audit."""
    checked = checked_sync_result(outcome)
    verified = checked["status"] == "parameters_verified"
    reason = checked.get("reason")
    # Reasons are bounded machine codes, not exception messages, paths or SDK data.
    if not isinstance(reason, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,127}", reason):
        reason = {"parameters_verified": "gui_confirmation_pending",
                  "disabled": "auto_reread_disabled", "unchanged": "no_file_change"}.get(
                      checked["status"], "sync_failed")
    result = {"status": checked["status"], "reason": reason,
              "completed": False, "gui_verified": False,
              "dispatched": checked["dispatched"],
              "catalog_verified": checked["catalog_verified"],
              "sidecar_verified": checked["sidecar_verified"],
              "message": ("侧载与 LR 目录参数核验一致；"
                          "冲突图标及 Develop 界面仍需台前核对。" if verified else MANUAL)}
    dispatch_outcome = checked.get("dispatch_outcome")
    if isinstance(dispatch_outcome, str) and dispatch_outcome in {
        "dispatched", "blocked", "unknown", "unknown_outcome", "not_attempted",
    }:
        result["dispatch_outcome"] = dispatch_outcome
    if finite(checked.get("elapsed_seconds")):
        result["elapsed_seconds"] = checked["elapsed_seconds"]
    return result


def checked_sync_context(context: dict) -> None:
    """Validate the caller's expected identity/settings, never infer them from SDK state.

    This is a JSON envelope check, not permission to reread structured/unknown
    settings: the synchronizer owns the conservative scalar-mapping preflight.
    The whole HTTP body is already limited to 64 KiB by plugin_body.
    """
    if (not isinstance(context, dict)
            or context.keys() != {"catalog_id", "photo_id", "settings"}
            or not isinstance(context["settings"], dict)):
        raise HttpFailure("invalid_request")
    for key in ("catalog_id", "photo_id"):
        value = context[key]
        if (not isinstance(value, str) or not 1 <= len(value) <= 4096
                or any(ord(c) < 32 or ord(c) == 127 for c in value)):
            raise HttpFailure("invalid_request")
        value.encode("utf-8")
    # Match the SDK JSON convention: settings root is depth 0, keys/values add 1.
    stack = [(context["settings"], 0)]
    while stack:
        value, depth = stack.pop()
        if depth > MAX_SYNC_SETTINGS_DEPTH:
            raise HttpFailure("invalid_request")
        if isinstance(value, dict):
            if not all(isinstance(key, str) for key in value):
                raise HttpFailure("invalid_request")
            stack.extend((item, depth + 1) for item in (*value.keys(), *value.values()))
        elif isinstance(value, list):
            stack.extend((item, depth + 1) for item in value)
        elif isinstance(value, str):
            value.encode("utf-8")
        elif value is not None and type(value) is not bool and not finite(value):
            raise HttpFailure("invalid_request")


def register_http_routes(
    server, settings: Settings, sync_service=None,
) -> None:
    """Fixed loopback-only plugin endpoints, separate from MCP discovery."""
    def sync_target(path: str) -> None:
        # Defense in depth: even an injected service must not bypass the HTTP root gate.
        policy = FilePolicy(settings)
        if Path(path).is_symlink():
            raise ValueError("unsafe_target")
        target = policy.check(path, RAW_SIDECAR_SUFFIXES)
        if target.stat().st_nlink != 1:
            raise ValueError("unsafe_target")
        photo = Catalog(settings).photo(str(target))
        policy.writable_sidecar(photo["sidecar"]["path"])

    async def sync_connected(request: Request, body: dict, started: float) -> dict:
        disconnected = False
        sync_started = False
        outcome = manual_sync_result("sync_unavailable", dispatched=False)
        # Start only after consuming the whole body: no competing ASGI receive calls.
        async with anyio.create_task_group() as tasks:
            async def watchdog(*, task_status=anyio.TASK_STATUS_IGNORED):
                nonlocal disconnected
                # Check once before file access, then every 100ms during the operation.
                # is_disconnected is nonblocking: ASGITransport without a disconnect
                # message must not be mistaken for a closed connection.
                disconnected = await request.is_disconnected()
                if disconnected:
                    tasks.cancel_scope.cancel()
                task_status.started()
                while not disconnected:
                    await anyio.sleep(0.1)
                    disconnected = await request.is_disconnected()
                    if disconnected:
                        tasks.cancel_scope.cancel()

            await tasks.start(watchdog)
            try:
                await anyio.to_thread.run_sync(sync_target, body["path"], abandon_on_cancel=False)
            except (OSError, ValueError):
                outcome = manual_sync_result("invalid_target", dispatched=False)
            else:
                # A cancelled worker is awaited, not abandoned; checkpoint before SDK/UI work.
                await anyio.lowlevel.checkpoint()
                if sync_service is not None:
                    sync_started = True
                    outcome = await sync_service.sync_plugin(
                        body["path"], body["sidecar_md5"],
                        expected_context=body["expected_context"], started=started,
                    )
                    await anyio.lowlevel.checkpoint()
            # Normal completion stops the watcher. Exceptions/external cancellation
            # leave via TaskGroup and propagate; never turn them into verified results.
            tasks.cancel_scope.cancel()
        if disconnected:
            return manual_sync_result("client_disconnected",
                                      dispatched=None if sync_started else False)
        return outcome

    @server.custom_route("/sidecar/sync", methods=["POST"])
    async def plugin_sync(request: Request):
        started = monotonic()  # Body transfer, validation and file gates share the sync budget.
        token = request_id.set(str(uuid4()))
        event = {"event": "http/sidecar/sync", "operation": "sidecar/sync",
                 "request_id": request_id.get(), "level": settings.level.value}
        try:
            try:
                body = await plugin_body(request, settings)
                if (body.keys() != {"path", "sidecar_md5", "expected_context"}
                        or not isinstance(body["path"], str)
                        or not 1 <= len(body["path"]) <= 4096
                        or any(ord(c) < 32 or ord(c) == 127 for c in body["path"])
                        or not Path(body["path"]).is_absolute()
                        or not isinstance(body["sidecar_md5"], str)
                        or not re.fullmatch(r"[0-9a-f]{32}", body["sidecar_md5"])):
                    raise HttpFailure("invalid_request")
                checked_sync_context(body["expected_context"])
            except Exception as exc:
                code = exc.code if isinstance(exc, HttpFailure) else "invalid_request"
                status = exc.status if isinstance(exc, HttpFailure) else 400
                try:
                    await anyio.to_thread.run_sync(
                        server.audit.append, {**event, "event": "http/rejected",
                                              "status": "error", "code": code},
                        abandon_on_cancel=False,
                    )
                    await anyio.lowlevel.checkpoint()
                except Exception:
                    return _response(manual_sync_result("rejection_audit_failed", dispatched=False))
                return _error(code, status)

            # Persist intent before file access or any possible UI action. Never log body.
            try:
                await anyio.to_thread.run_sync(
                    server.audit.append, {**event, "status": "prepared"}, abandon_on_cancel=False,
                )
                # A cancelled audit worker is awaited, never followed by new file/UI work.
                await anyio.lowlevel.checkpoint()
            except Exception:
                return _response(manual_sync_result("prepared_audit_failed", dispatched=False))
            outcome = manual_sync_result("permission_required", dispatched=False)
            try:
                if settings.level != Level.READ and settings.allow_roots:
                    # The service still owns auto-reread, selection and dispatch gates.
                    outcome = await sync_connected(request, body, started)
                outcome = http_sync_result(outcome)
                response = _response(outcome)
            except Exception:
                outcome = manual_sync_result("sync_failed")
                response = _response(outcome)
            try:
                await anyio.to_thread.run_sync(
                    server.audit.append,
                    {**event, "status": outcome["status"],
                     "catalog_verified": outcome.get("catalog_verified") is True},
                    abandon_on_cancel=False,
                )
                await anyio.lowlevel.checkpoint()
            except Exception:
                # Dispatch may already have happened; no retry and no success without audit.
                dispatched = outcome.get("dispatched")
                return _response(manual_sync_result(
                    "completion_audit_failed",
                    dispatched=dispatched if type(dispatched) is bool else None,
                ))
            return response
        finally:
            request_id.reset(token)
