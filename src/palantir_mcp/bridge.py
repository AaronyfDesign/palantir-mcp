"""Loopback LR SDK bridge. Local processes are trusted; client labels are not auth.

Claims are durable before delivery except ephemeral P7b reads; none is delivered
twice in one process. Unknown jobs retain their slot until a result or a new plugin
generation; restart never requeues.
"""

import argparse
import asyncio
import base64
import copy
import errno
import hashlib
import ipaddress
import json
import os
import re
import socket
import stat
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from time import monotonic
from typing import Any
from uuid import uuid4

import httpx
import uvicorn
from PIL import Image
from starlette.applications import Starlette
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from . import (
    lr_ops,
    masks,
    snapshot_archive,
    snapshot_timing_bridge,
    snapshot_timing_probe,
    snapshot_write_probe,
)
from ._compat import (
    IS_WINDOWS,
    LOCK_EX,
    LOCK_NB,
    O_DIRECTORY,
    O_NOFOLLOW,
    O_NONBLOCK,
    fchmod,
    flock,
    fsync_directory,
    private_directory_info,
    private_regular,
)
from .audit import AuditLog
from .curves import (
    CURVE_ENABLE,
    CURVE_NAME,
    CURVES,
    CurveError,
    scope_equal,
    sdk_curve,
    write_curve,
)
from .files import FilePolicy
from .params import (
    ALL_PARAMETERS,
    CURVE_PARAMETERS,
    MAX_PLAN_ITEMS,
    MODE_PARAMETERS,
    PARAMETERS,
    RELATIVE_WB_NAMES,
    RELATIVE_WB_PARAMETERS,
    Curve,
    Mode,
    current_params,
    current_value_valid,
    finite,
    mode_value_valid,
    profile_observations_valid,
    validate_targets,
    validate_wb_request,
)
from .settings import Level, Settings

MAX_BODY = 1024 * 1024
# Wire contract shared with Bridge.lua / BridgeCommands.lua: root=0, keys and
# scalar values count as children too. D5 reserves 16 KiB per full settings copy.
WIRE_DEPTH = 40
WORK_SETTINGS_RESERVE = 16 * 1024
MAX_RECORD_BYTES = 4 * MAX_BODY
MAX_STORED = MAX_RECORD_BYTES
MAX_JOBS = 4096
MAX_STORAGE_BYTES = 256 * 1024 * 1024
JOB_RESERVE_BYTES = 2 * MAX_RECORD_BYTES + MAX_BODY
STORAGE_DEPTH = 64
DEFAULT_STATE = Path.home() / ".local/state/palantir-mcp/bridge"
ENDPOINT_FILENAME = "endpoint.json"
MAX_ENDPOINT_BYTES = 4096
_PORT_CONFLICT_ERRNOS = frozenset(
    code for code in (errno.EADDRINUSE, errno.EACCES, 10048, 10013) if code is not None
)


def is_port_bind_conflict(exc: OSError) -> bool:
    winerror = getattr(exc, "winerror", None)
    return exc.errno in _PORT_CONFLICT_ERRNOS or winerror in {10048, 10013}


def bind_loopback_socket(
    preferred_port: int, *, allow_fallback: bool = True
) -> tuple[socket.socket, int]:
    """Bind a loopback IPv4 TCP socket on preferred_port, falling back to OS port 0 on conflict."""
    if type(preferred_port) is not int or not 1 <= preferred_port <= 65535:
        raise ValueError("invalid port")

    def _open_and_bind(port: int) -> tuple[socket.socket, int]:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            # Never set SO_REUSEADDR on Windows (it allows port hijacking there).
            if not IS_WINDOWS:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", port))
            sock.listen(128)
            sock.setblocking(False)
            return sock, int(sock.getsockname()[1])
        except BaseException:
            sock.close()
            raise

    try:
        return _open_and_bind(preferred_port)
    except OSError as exc:
        if not allow_fallback or not is_port_bind_conflict(exc):
            raise
        return _open_and_bind(0)


def write_endpoint_file(
    state_dir: Path, *, port: int, epoch: str, pid: int | None = None
) -> Path:
    """Atomically publish the active loopback bridge endpoint inside the private state directory."""
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("invalid port")
    if not isinstance(epoch, str) or not epoch.strip():
        raise ValueError("invalid epoch")
    actual_pid = os.getpid() if pid is None else pid
    if type(actual_pid) is not int or actual_pid <= 0:
        raise ValueError("invalid pid")

    root = private_directory(Path(state_dir))
    payload = {
        "protocol": 1,
        "host": "127.0.0.1",
        "port": port,
        "pid": actual_pid,
        "epoch": epoch,
        "started_at": datetime.now(UTC).isoformat(),
    }
    raw = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
    tmp_path = root / f".endpoint-{uuid4().hex}.tmp"
    target = root / ENDPOINT_FILENAME
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | O_NOFOLLOW
    fd = os.open(tmp_path, flags, 0o600)
    try:
        fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_path, target)
        sync_directory(root)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


def read_endpoint_file(state_dir: Path = DEFAULT_STATE) -> dict[str, Any] | None:
    """Read and strictly validate endpoint.json; returns None on missing/invalid data."""
    target = Path(state_dir).expanduser() / ENDPOINT_FILENAME
    try:
        flags = os.O_RDONLY | O_NOFOLLOW
        fd = os.open(target, flags)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_ENDPOINT_BYTES:
                return None
            raw = os.read(fd, MAX_ENDPOINT_BYTES + 1)
        finally:
            os.close(fd)
    except OSError:
        return None
    if len(raw) > MAX_ENDPOINT_BYTES:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("protocol") != 1 or data.get("host") != "127.0.0.1":
        return None
    port = data.get("port")
    pid = data.get("pid")
    epoch = data.get("epoch")
    if type(port) is not int or not 1 <= port <= 65535:
        return None
    if type(pid) is not int or pid <= 0:
        return None
    if not isinstance(epoch, str) or not epoch.strip():
        return None
    return data


def cleanup_endpoint_file(state_dir: Path, *, epoch: str) -> None:
    """Remove endpoint.json only if it still belongs to this bridge epoch."""
    try:
        current = read_endpoint_file(state_dir)
        if current is None or current.get("epoch") != epoch:
            return
        target = Path(state_dir).expanduser() / ENDPOINT_FILENAME
        target.unlink(missing_ok=True)
    except OSError:
        pass
PHOTO_TYPES = {
    ".nef", ".nrw", ".cr3", ".cr2", ".arw", ".raf", ".dng",
    ".rw2", ".orf", ".pef", ".srw", ".3fr", ".fff", ".iiq", ".rwl",
    ".jpg", ".jpeg", ".png", ".tif", ".tiff",
}
REQUEST_ID = re.compile(r"[a-zA-Z0-9_-]{1,80}\Z")
SDK_NAMES = {p.name: p.sdk or p.name for p in ALL_PARAMETERS}
CONTROLLER_PARAMETERS = (*PARAMETERS, *RELATIVE_WB_PARAMETERS, *MODE_PARAMETERS)
SDK_MODES = {p.sdk or p.name: p for p in MODE_PARAMETERS}
WB_FAMILIES = ({"Temperature", "Tint"}, set(RELATIVE_WB_NAMES))
SNAPSHOT_KEYS = set("catalog_id photo_id path is_virtual_copy copy_name settings params "
                    "expected_token instance_id".split())
REVISION_KEYS = {"lastEditTime", "editCount"}
SNAPSHOT_OPTIONAL_KEYS = REVISION_KEYS | {"profile_observations"}
SIDECAR_TYPES = {".nef", ".cr3"}
SIDECAR_KEYS = {"ok", "code", "may_have_written", "photos", "primary_photo_id", "instance_id"}
SIDECAR_PHOTO_KEYS = {"catalog_id", "photo_id", "path", "is_virtual_copy", "settings",
                      "metadata_status"}
ENVELOPE = {"protocol", "instance_id", "server_epoch", "request_id"}
MASK_CLAIM_WAIT = 25  # D6's in-request wait AFTER durable claim.
APPLY_CLAIM_WAIT = 10  # D3/D5 only; neither budget renews the 5s generation lease.
PREVIEW_CLAIM_WAIT = 40  # Fits queue admission + export within the client's 45s budget.
LIVE_READ_ACTIONS = frozenset({"live_selection", "export_preview"})
MAX_PREVIEW_BYTES = 512 * 1024
MAX_EPHEMERAL_JOBS = 32  # Includes active jobs and callers still waiting for their response.
EPHEMERAL_TTL = 60  # Completed/abandoned reads; duplicate ACKs never renew this TTL.
SELECTION_PHOTO_KEYS = {"photo_id", "path", "file_format", "is_virtual_copy", "copy_name"}
SELECTION_KEYS = {"catalog_id", "instance_id", "has_primary", "primary", "selection_count",
                  "truncated", "selected_photos", "active_sources", "read_only"}
PREVIEW_KEYS = {"catalog_id", "photo_id", "path", "is_virtual_copy", "copy_name", "mime_type",
                "width", "height", "size_bytes", "max_edge", "base64", "rendered_by", "xmp_applied"}
# Additive P0-1 receipt: accept legacy P7b unchanged, but never accept a partial
# provenance bundle or synthesize one for an old worker. Not an Apply capability.
PREVIEW_PROVENANCE_KEYS = {"rendered_by_lr", "color_space", "snapshot_token"}
PREVIEW_TOKEN = re.compile(r"preview:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\Z")
APPLY_ACTIONS = frozenset({"apply", "work_apply"})
APPLY_PREFLIGHT_ERRORS = frozenset({"raw_vc_controller_write_blocked"})
WRITE_ACTIONS = APPLY_ACTIONS | masks.WRITE_ACTIONS
# B1 is a side effect, but not an Apply/token/prepare operation.
PROBE_WRITE_ACTIONS = snapshot_write_probe.ACTIONS
WRITE_PROBE_ERRORS = snapshot_write_probe.ERRORS
TIMING_ACTIONS = snapshot_timing_probe.ACTIONS
LR_OPS_ACTIONS = lr_ops.ACTIONS
LR_OPS_WRITE_ACTIONS = lr_ops.WRITE_ACTIONS
LR_OPS_TOKEN_ACTIONS = lr_ops.TOKEN_ACTIONS
# Selection is a side effect too, but must not acquire write/prepare semantics.
SIDE_EFFECT_ACTIONS = (WRITE_ACTIONS | LR_OPS_WRITE_ACTIONS | PROBE_WRITE_ACTIONS
                       | TIMING_ACTIONS | {"work_snapshot"})
SNAPSHOT_ACTIONS = {"snapshot", "work_snapshot", "mask_snapshot"}
ACTIONS = (WRITE_ACTIONS | LR_OPS_ACTIONS | PROBE_WRITE_ACTIONS | TIMING_ACTIONS
           | SNAPSHOT_ACTIONS | {"sidecar_snapshot", "snapshot_probe"} | LIVE_READ_ACTIONS)
# Journal-only action: never a worker protocol command or ownership creation.
LOCAL_ACTIONS = {"work_resolve", snapshot_archive.LOCAL_ACTION}
WORKFLOW_ID = re.compile(r"[a-z0-9_-]{1,40}\Z", re.ASCII)
SHORT_COPY_NAME = re.compile(r"Palantir [A-Za-z0-9_-]{1,24}\Z", re.ASCII)
PROTECTED_NAMES = ("保护", "锁定", "勿改", "只读", "留档", "protected", "locked",
                   "readonly", "do-not-edit")
# A2 gate version 2 (versioned review approved 2026-11-22): only the four documented
# public photo methods decide capability. Receipts without probe.gate_version keep the
# frozen v1 six-member semantics; historical records are never rewritten.
PROBE_GATE_METHODS = ("createDevelopSnapshot", "getDevelopSnapshots", "applyDevelopSnapshot",
                      "deleteDevelopSnapshot")
PROBE_METHODS = PROBE_GATE_METHODS + ("copySettingsForSnapshot", "snapshotName")
PROBE_ERRORS = frozenset({"snapshot_probe_disabled", "snapshot_api_unavailable",
                          "snapshot_probe_failed"})
PROBE_MEMBER_TYPES = frozenset({"nil", "boolean", "number", "string", "table", "function",
                                "userdata", "thread", "lookup_error"})
WORKER_ERRORS = set("sdk_error sdk_unavailable snapshot_invalid snapshot_unstable protected_photo "
                    "cancelled token_expired no_catalog no_selection selection_ambiguous "
                    "multiple_selection file_unavailable stale_snapshot invalid_job "
                    "instance_mismatch target_mismatch invalid_params param_unavailable "
                    "backup_failed virtual_copy_failed module_not_ready readback_mismatch "
                    "busy invalid_context stale_token async_required result_invalid ownership_lost "
                    "immutable_version master_changed export_failed export_too_large "
                    "export_cleanup_failed".split()) | masks.ERRORS | lr_ops.ERRORS | (
                        APPLY_PREFLIGHT_ERRORS | PROBE_ERRORS - {"snapshot_probe_disabled"})
# Public protocol codes, not arbitrary exception/SDK strings (even snake_case ones).
BRIDGE_ERRORS = (WORKER_ERRORS | PROBE_ERRORS | WRITE_PROBE_ERRORS
                 | snapshot_timing_probe.ERRORS | snapshot_archive.ERRORS) | frozenset(
    "invalid_request invalid_path forbidden payload_too_large confirmation_required "
    "level_denied root_required not_found method_not_allowed request_id_conflict session_busy "
    "session_mismatch not_claimed result_conflict false_noop invalid_result queue_capacity "
    "pending expired unknown_outcome storage_failed version_not_found version_drift source_drift "
    "session_blocked session_exists source_same_session candidate_exists version_limit "
    "inspection_unbound inspection_binding_invalid bridge_internal_error bridge_protocol_error "
    "resolution_not_allowed resolution_evidence_invalid resolution_conflict master_drift".split())
CLIENT_ERRORS = frozenset({"bridge_timeout", "bridge_unavailable", "bridge_invalid_response",
                           "bridge_target_mismatch", "bridge_internal_error"})
KNOWN_ERRORS = BRIDGE_ERRORS | CLIENT_ERRORS
UNCERTAIN_ERRORS = CLIENT_ERRORS | {"unknown_outcome"}


class Failure(Exception):
    def __init__(self, code, status=400, **details):
        self.code, self.status, self.details = code, status, details
        super().__init__(code)


class BridgeError(Failure):
    """Public validator failure; the fixed message is diagnostic, never worker-provided."""

    def __init__(self, code: str, message: str):
        super().__init__(code)
        self.message = message


def _protocol(condition):
    if not condition:
        raise BridgeError("bridge_protocol_error", "Invalid read-only bridge payload")


def _read_fields(value, required, optional=frozenset()):
    _protocol(type(value) is dict and required <= value.keys()
              and value.keys() <= required | optional)


def _read_text(value, limit=4096, *, empty=False):
    return (type(value) is str and len(value) <= limit and (empty or bool(value.strip()))
            and not any(ord(c) < 32 or 127 <= ord(c) <= 159 or 0xD800 <= ord(c) <= 0xDFFF
                        for c in value))


def _read_path(value):
    return (_read_text(value) and Path(value).is_absolute() and ".." not in Path(value).parts)


def _read_photo(value, *, selected=False):
    _read_fields(value, SELECTION_PHOTO_KEYS | ({"is_primary"} if selected else set()))
    _protocol(_read_text(value["photo_id"]) and _read_path(value["path"])
              and _read_text(value["file_format"], 80)
              and type(value["is_virtual_copy"]) is bool
              and (value["copy_name"] is None or _read_text(value["copy_name"], empty=True)))
    if selected:
        _protocol(type(value["is_primary"]) is bool)


def validate_selection(value: Any) -> dict:
    """Validate the inner selection object, without filesystem access or token effects."""
    _read_fields(value, SELECTION_KEYS)
    _protocol(_read_text(value["catalog_id"]) and _read_text(value["instance_id"], 160)
              and type(value["has_primary"]) is bool and type(value["truncated"]) is bool
              and value["read_only"] is True
              and type(value["selection_count"]) is int
              and 0 <= value["selection_count"] <= 2**31 - 1)
    photos, sources = value["selected_photos"], value["active_sources"]
    count = value["selection_count"]
    _protocol(type(photos) is list and len(photos) == min(count, 100)
              and type(sources) is list and len(sources) <= 20
              and value["truncated"] is (count > 100))
    primary = value["primary"]
    if value["has_primary"]:
        _read_photo(primary)
    else:
        _protocol(primary is None and count == 0 and photos == [] and not value["truncated"])
    ids = set()
    for photo in photos:
        _read_photo(photo, selected=True)
        _protocol(photo["photo_id"] not in ids)
        ids.add(photo["photo_id"])
        is_primary = primary is not None and photo["photo_id"] == primary["photo_id"]
        _protocol(photo["is_primary"] is is_primary)
        if is_primary:
            _protocol({k: photo[k] for k in SELECTION_PHOTO_KEYS} == primary)
    # Lightroom may retain a primary with a stable empty getTargetPhotos() result.
    # Nonempty, uncapped selections must include it and never mislabel another photo.
    _protocol(primary is None or not photos or value["truncated"] or primary["photo_id"] in ids)
    for source in sources:
        _read_fields(source, {"name", "kind", "path"})
        _protocol((source["name"] is None or _read_text(source["name"]))
                  and (source["kind"] is None or _read_text(source["kind"], 80))
                  and (source["path"] is None or _read_path(source["path"])))
    return value


def validate_preview(value: Any, *, path: str, max_edge: int) -> dict:
    """Validate the inner preview, including bounded decoding and actual JPEG pixels."""
    _read_fields(value, PREVIEW_KEYS, PREVIEW_PROVENANCE_KEYS)
    if value.keys() & PREVIEW_PROVENANCE_KEYS:
        _protocol(PREVIEW_PROVENANCE_KEYS <= value.keys())
        _protocol(value["rendered_by_lr"] is True and type(value["color_space"]) is str
                  and value["color_space"] == "sRGB"
                  and type(value["snapshot_token"]) is str
                  and PREVIEW_TOKEN.fullmatch(value["snapshot_token"]) is not None)
    _protocol(_read_path(path) and type(max_edge) is int and 256 <= max_edge <= 1280
              and _read_text(value["catalog_id"]) and _read_text(value["photo_id"])
              and _read_path(value["path"]) and value["path"] == path
              and type(value["is_virtual_copy"]) is bool
              and (value["copy_name"] is None or _read_text(value["copy_name"], empty=True))
              and type(value["mime_type"]) is str and value["mime_type"] == "image/jpeg"
              and type(value["rendered_by"]) is str
              and value["rendered_by"] == "lightroom_export_session"
              and value["xmp_applied"] is True
              and type(value["max_edge"]) is int and value["max_edge"] == max_edge
              and all(type(value[k]) is int and 1 <= value[k] <= max_edge
                      for k in ("width", "height"))
              and type(value["size_bytes"]) is int and 1 <= value["size_bytes"] <= MAX_PREVIEW_BYTES
              and type(value["base64"]) is str
              and 0 < len(value["base64"]) <= 4 * ((MAX_PREVIEW_BYTES + 2) // 3))
    try:
        raw = base64.b64decode(value["base64"], validate=True)
        _protocol(len(raw) == value["size_bytes"] and len(raw) <= MAX_PREVIEW_BYTES
                  and raw.startswith(b"\xff\xd8\xff"))
        with Image.open(BytesIO(raw)) as image:
            _protocol(image.format == "JPEG" and image.size == (value["width"], value["height"]))
            image.verify()
        # JPEG verify() alone does not decode the entropy stream or detect truncation.
        with Image.open(BytesIO(raw)) as image:
            image.load()
    except (ValueError, OSError, SyntaxError, Image.DecompressionBombError):
        raise BridgeError("bridge_protocol_error", "Invalid JPEG preview") from None
    return value


def _live_read_request(body):
    action = body["action"]
    fields(body, {"action"} if action == "live_selection" else {"action", "path"},
           {"max_edge"} if action == "export_preview" else set())
    if action == "export_preview":
        require(_read_path(body["path"]), "invalid_path")
        require(type(body.get("max_edge", 1024)) is int
                and 256 <= body.get("max_edge", 1024) <= 1280)


def _live_read_result(job, result, *, errors=WORKER_ERRORS):
    key = "selection" if job["action"] == "live_selection" else "preview"
    _read_fields(result, {"ok", "code", "may_have_written"}, {key})
    _protocol(type(result["ok"]) is bool and _read_text(result["code"], 80)
              and result["may_have_written"] is False)
    if result["ok"]:
        _protocol(result["code"] == "ok" and key in result)
        if key == "selection":
            selection = validate_selection(result[key])
            if "instance_id" in job:
                _protocol(selection["instance_id"] == job["instance_id"])
        else:
            validate_preview(result[key], path=job["path"], max_edge=job.get("max_edge", 1024))
    else:
        _protocol(key not in result and result["code"] in errors - APPLY_PREFLIGHT_ERRORS)
    return result


def require(condition, code="invalid_request", status=400):
    if not condition:
        raise Failure(code, status)


def fields(value, required, optional=frozenset()):
    require(isinstance(value, dict) and required <= value.keys()
            and value.keys() <= required | optional)


def text(value, limit=4096, empty=False):
    return isinstance(value, str) and (empty or bool(value)) and len(value) <= limit


def validate_workflow(value):
    fields(value, {"mode", "session_id", "candidate_id", "version"}, {"copy_name"})
    require(isinstance(value["mode"], str)
            and value["mode"] in {"work", "continue", "version", "replay"})
    require(all(isinstance(value[k], str) and WORKFLOW_ID.fullmatch(value[k])
                for k in ("session_id", "candidate_id")))
    require(type(value["version"]) is int and 0 <= value["version"] <= 999999)
    if "copy_name" in value:
        require(isinstance(value["copy_name"], str)
                and bool(SHORT_COPY_NAME.fullmatch(value["copy_name"]))
                and not protected_name(value["copy_name"]))
    return value


def protected_name(name):
    return isinstance(name, str) and any(word in name.lower() for word in PROTECTED_NAMES)


def work_name(workflow):
    custom = workflow.get("copy_name")
    if custom:
        return f"{custom} (protected)" if workflow["mode"] == "version" else custom
    suffix = "protected" if workflow["mode"] == "version" else "work"
    return (f"PLNT|{workflow['session_id']}|{workflow['candidate_id']}|"
            f"v{workflow['version']:06d}|{suffix}")


def target_of(snapshot):
    return {k: snapshot[k] for k in ("catalog_id", "photo_id", "path")}


def error(code, written=False, **extra):
    return {"ok": False, "code": code, "may_have_written": written, **extra}


def failure_payload(exc, *, details=None):
    """Only declared failures cross the HTTP/MCP boundary; never stringify an exception."""
    if (not isinstance(exc.code, str) or exc.code not in BRIDGE_ERRORS
            or exc.code == "bridge_internal_error"
            or type(exc.status) is not int or not 400 <= exc.status <= 599):
        return error("bridge_internal_error", written=True), 500
    # These fields are produced by the bridge's bound journal/projection paths.
    # Do not serialize ad-hoc message, SDK exception, traceback or arbitrary kwargs.
    public = {k: v for k, v in (exc.details if details is None else details).items() if k in {
        "written", "path", "request_id", "backup_path", "durable", "observed_result"}}
    return error(exc.code, **public), exc.status


def bridge_exception(exc):
    """Classify call failures without conflating programming/storage errors with transport."""
    if isinstance(exc, Failure):
        return failure_payload(exc)[0]
    if isinstance(exc, httpx.TimeoutException):
        return error("bridge_timeout", written=True)
    if isinstance(exc, httpx.TransportError):
        return error("bridge_unavailable", written=True)
    return error("bridge_internal_error", written=True)


def apply_preflight_result(action, result, *, context=frozenset()):
    """This refusal is apply-only, before SDK side effects; never uncertain evidence."""
    if isinstance(result.get("code"), str) and result["code"] in APPLY_PREFLIGHT_ERRORS:
        fields(result, {"ok", "code", "may_have_written"}, context)
        require(action in APPLY_ACTIONS and result["ok"] is False
                and result["may_have_written"] is False)


def snapshot_params(params, settings):
    """Exact shared current projection, with native SDK types on both sides (no coercion)."""
    return (isinstance(params, dict) and isinstance(settings, dict)
            and all(current_value_valid(k, v)
                    and current_value_valid(k, settings.get(SDK_NAMES[k]))
                    for k, v in params.items())
            and params == current_params(settings))


def sdk_value_equal(name, expected, observed):
    """Native SDK readback: never apply XMP lexeme decoding or numeric coercion."""
    if name in CURVES or name == CURVE_NAME:
        return scope_equal(name, expected, observed)
    if name == CURVE_ENABLE:
        return type(expected) is bool and type(observed) is bool and observed is expected
    if name in SDK_MODES:
        return (mode_value_valid(SDK_MODES[name], expected)
                and type(observed) is type(expected) and observed == expected)
    if name in RELATIVE_WB_NAMES:
        return finite(expected) and finite(observed) and abs(expected - observed) <= 0.000001
    # Preserve the legacy scalar exact comparison and supporting-field contract.
    return observed == expected and (not finite(expected) or finite(observed))


def prepared_fields(params, settings):
    """Validate one write batch, then apply the SDK-only relative WB no-op tolerance."""
    # Count requested items, including no-ops, before deriving WB/curve supporting fields.
    # Read-only plan_check remains free to validate larger plans and suggest batches.
    if not isinstance(params, dict) or len(params) > MAX_PLAN_ITEMS:
        raise ValueError(f"SDK writes require a parameter dict with at most {MAX_PLAN_ITEMS} items")
    if not snapshot_params(current_params(settings), settings):
        raise ValueError("SDK settings require native readable parameter types")
    changes = validate_targets(params, settings)
    if settings.get(CURVE_ENABLE) is False and CURVES.intersection(params):
        for name, value in params.items():
            if name in CURVES:
                changes[name] = write_curve(value)
        changes[CURVE_NAME] = "Custom"
        changes[CURVE_ENABLE] = True
    relative = {name: value for name, value in params.items() if name in RELATIVE_WB_NAMES}
    if relative and all(sdk_value_equal(name, value, settings.get(SDK_NAMES[name]))
                        for name, value in relative.items()):
        for name in (*RELATIVE_WB_NAMES, "WhiteBalance"):
            changes.pop(name, None)
    return changes


def curve_confirmation(body, changes):
    # Explicit admission evidence, not a Lua field, inferred consent or replay permission.
    if CURVE_NAME in changes:
        require(body.get("confirmed") is True, "confirmation_required", 409)


def mutation_targets(changes, workflow):
    """Curve patch (unordered internally), then the unchanged scalar/seal sequence."""
    curves = [("applyDevelopSettings", p.sdk or p.name) for p in CURVE_PARAMETERS
              if (p.sdk or p.name) in changes]
    if CURVE_NAME in changes:
        curves.append(("applyDevelopSettings", CURVE_NAME))
    if CURVE_ENABLE in changes:
        curves.append(("applyDevelopSettings", CURVE_ENABLE))
    rest = [("setValue", SDK_NAMES[p.name]) for p in CONTROLLER_PARAMETERS
            if SDK_NAMES[p.name] in changes]
    if workflow["mode"] == "version":
        rest.append(("setRawMetadata", "copyName"))
    return curves, rest


def readback_diagnostics(result, *, goals=None, params=None):
    """Apply-only diagnostics, not an arbitrary SDK exception/JSON container.

    ACK binds expected to the durable Lua plan (requested goals plus WB/curve support).
    MCP result lookups have no baseline: recheck the schema/domain independently;
    direct applies additionally bind requested values. Never coerce actual: Lua may
    honestly read a nonnumeric scalar, null, or omit actual for a missing setting.
    """
    require(result.get("ok") is False and result.get("code") == "readback_mismatch")
    value = result["readback_mismatches"]
    definitions = {SDK_NAMES[p.name]: p for p in ALL_PARAMETERS}
    require(isinstance(value, dict) and bool(value)
            and value.keys() <= definitions.keys() | {"WhiteBalance", CURVE_NAME, CURVE_ENABLE})
    require(params is None or isinstance(params, dict) and params.keys() <= SDK_NAMES.keys())
    if params is not None:
        try:
            validate_wb_request(params)
        except ValueError:
            raise Failure("invalid_request") from None
    requested = None if params is None else {SDK_NAMES[k]: v for k, v in params.items()}
    for key, pair in value.items():
        fields(pair, {"expected"}, {"actual"})
        expected = pair["expected"]
        if key in {"WhiteBalance", CURVE_NAME}:
            require(expected == "Custom")
        elif key == CURVE_ENABLE:
            require(expected is True)
        elif isinstance(definitions[key], Curve):
            try:
                write_curve(expected)
            except CurveError:
                raise Failure("invalid_request") from None
        elif isinstance(definitions[key], Mode):
            require(mode_value_valid(definitions[key], expected))
        else:
            definition = definitions[key]
            require(finite(expected) and definition.min <= expected <= definition.max)
            # WB's paired goal can be an unchanged SDK baseline, not a quantized input.
            if not any(key in family for family in WB_FAMILIES):
                require(definition.accepts_step(expected))
        if goals is not None:
            require(key in goals and expected == goals[key]
                    and (key not in SDK_MODES or type(expected) is type(goals[key])))
        if requested is not None:
            if key in requested:
                require(expected == requested[key]
                        and (key not in SDK_MODES or type(expected) is type(requested[key]))
                        and (key not in RELATIVE_WB_NAMES
                             or type(expected) is type(requested[key]) is int))
            else:
                require(any(key in family | {"WhiteBalance"} and bool(requested.keys() & family)
                            for family in WB_FAMILIES)
                        or key in {CURVE_NAME, CURVE_ENABLE} and bool(requested.keys() & CURVES))
        if "actual" in pair:
            actual = pair["actual"]
            if key in CURVES and isinstance(actual, list):
                try:
                    sdk_curve(actual)  # Read representation, not monotone/end-point policy.
                except CurveError:
                    raise Failure("invalid_request") from None
            else:
                require(actual is None or type(actual) is bool or finite(actual)
                        or isinstance(actual, str))
    # Keep the existing JSON size/Unicode boundary, not a new string-content filter.
    try:
        require(len(encoded(value)) <= MAX_STORED)
    except (UnicodeError, ValueError):
        raise Failure("invalid_request") from None
    return value


def job_diagnostics(job, result):
    require(job.get("action") in {"apply", "work_apply"})
    goals = {SDK_NAMES[k]: v for k, v in job["params"].items()} | job["changes"]
    return readback_diagnostics(result, goals=goals, params=job["params"])


def public_job_result(job, result):
    # Do not rewrite historical receipts (including F5 evidence). A legacy invalid
    # diagnostic must not leak through result/observed_result or be logged again.
    if job.get("action") in LIVE_READ_ACTIONS:
        try:
            _live_read_result(job, result, errors=KNOWN_ERRORS)
        except BridgeError:
            return error("bridge_protocol_error")
    if job.get("action") == "snapshot_probe":
        try:
            snapshot_probe_result(job, result, errors=WORKER_ERRORS | {
                "pending", "expired", "unknown_outcome"})
        except (Failure, KeyError, TypeError, ValueError, RecursionError):
            return error("result_invalid")
    if job.get("action") in PROBE_WRITE_ACTIONS:
        try:
            snapshot_write_probe.validate_result(job, result, errors=WORKER_ERRORS
                                                 | WRITE_PROBE_ERRORS | {
                                                     "pending", "expired", "unknown_outcome"})
        except (Failure, KeyError, TypeError, ValueError, RecursionError):
            return error("result_invalid", written=True)
    if job.get("action") in TIMING_ACTIONS:
        try:
            snapshot_timing_probe.validate_result(job, result, errors=BRIDGE_ERRORS | CLIENT_ERRORS)
        except (Failure, KeyError, TypeError, ValueError, RecursionError):
            return error("result_invalid", written=True)
    if "readback_mismatches" in result:
        try:
            job_diagnostics(job, result)
        except Failure:
            return {k: v for k, v in result.items() if k != "readback_mismatches"}
    return result


def encoded(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":")).encode("utf-8")


def digest(value):
    return hashlib.sha256(encoded(value)).hexdigest()


def filename(request_id):
    """Case-sensitive IDs remain distinct even on case-insensitive macOS volumes."""
    return hashlib.sha256(request_id.encode("utf-8")).hexdigest() + ".json"


def decode(data, limit=MAX_BODY, max_depth=WIRE_DEPTH):
    def pairs(items):
        obj = {}
        for key, value in items:
            if key in obj:
                raise ValueError("duplicate key")
            obj[key] = value
        return obj

    if len(data) > limit:
        raise ValueError("oversized JSON")
    value = json.loads(data.decode("utf-8"), object_pairs_hook=pairs)
    stack = [(value, 0)]
    while stack:
        item, depth = stack.pop()
        if depth > max_depth or (type(item) in (int, float) and not finite(item)):
            raise ValueError("unbounded JSON")
        if isinstance(item, str):
            item.encode("utf-8")
        elif isinstance(item, dict):
            stack.extend((v, depth + 1) for v in (*item.keys(), *item.values()))
        elif isinstance(item, list):
            stack.extend((v, depth + 1) for v in item)
    if not isinstance(value, dict):
        raise ValueError("object required")
    return value


def probe_wire(value):
    """Strict JSON, including opaque SDK settings; never coerce handles or table keys."""
    stack, count = [(value, 0)], 0
    while stack:
        item, depth = stack.pop()
        count += 1
        require(depth <= WIRE_DEPTH and count <= MAX_BODY)
        if isinstance(item, dict):
            require(all(isinstance(key, str) for key in item))
            stack.extend((child, depth + 1) for child in (*item.keys(), *item.values()))
        elif isinstance(item, list):
            stack.extend((child, depth + 1) for child in item)
        else:
            require(item is None or type(item) is bool or isinstance(item, str) or finite(item))
    try:
        require(len(encoded(value)) <= MAX_BODY)
    except (ValueError, TypeError, RecursionError):
        raise Failure("invalid_request") from None


def snapshot_probe_request(body):
    fields(body, {"action", "path", "request_id", "target"})
    require(body["action"] == "snapshot_probe")
    require(text(body["request_id"], 80) and REQUEST_ID.fullmatch(body["request_id"]))
    target = body["target"]
    fields(target, {"catalog_id", "photo_id", "path"})
    require(all(text(v) and v.strip() and not any(ord(c) < 32 or 127 <= ord(c) <= 159
                                                for c in v) for v in target.values()))
    require(text(body["path"]) and target["path"] == body["path"], "target_mismatch", 409)
    for value in (target["catalog_id"], target["path"]):
        path = Path(value)
        require(path.is_absolute() and str(path) == value and ".." not in path.parts,
                "invalid_path")
    probe_wire(body)


def snapshot_probe_path(policy, value, suffixes):
    """Explicit disposable roots only; the normal Lightroom library is never a probe target."""
    require(bool(policy.settings.allow_roots), "root_required", 403)
    require(text(value) and "\x00" not in value and Path(value).is_absolute(), "invalid_path")
    try:
        path = Path(value)
        resolved = policy.check(value, suffixes)
        require(not path.is_symlink() and str(resolved) == value, "invalid_path")
        info = resolved.stat()
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "invalid_path")
        protected = Path.home() / "Pictures" / "Lightroom"
        for root in (protected, protected.resolve()):
            prefix = tuple(part.casefold() for part in root.parts)
            require(tuple(part.casefold() for part in resolved.parts[:len(prefix)]) != prefix,
                    "forbidden", 403)
    except (OSError, ValueError, RuntimeError):
        raise Failure("invalid_path") from None
    return str(resolved)


def snapshot_probe_result(job, result, *, errors=WORKER_ERRORS):
    """Capability observations only: callable members are not verified snapshot content."""
    fields(result, {"ok", "code", "may_have_written"}, {"probe"})
    require(type(result["ok"]) is bool and isinstance(result["code"], str)
            and result["may_have_written"] is False)
    if "probe" not in result:
        require(result["ok"] is False
                and result["code"] in errors - PROBE_ERRORS - APPLY_PREFLIGHT_ERRORS)
    else:
        probe = result["probe"]
        fields(probe, {"phase", "target", "members", "listing", "settings",
                       "mutation_performed", "content_verified"}, {"gate_version"})
        gate_version = probe.get("gate_version")
        require(gate_version is None or (type(gate_version) is int and gate_version == 2))
        require(probe["phase"] == "capability" and probe["mutation_performed"] is False
                and probe["content_verified"] is False and isinstance(probe["settings"], dict))
        fields(probe["target"], {"catalog_id", "photo_id", "path"})
        require(probe["target"] == job["target"], "target_mismatch", 409)
        members = probe["members"]
        fields(members, set(PROBE_METHODS))
        require(all(isinstance(v, str) and v in PROBE_MEMBER_TYPES for v in members.values()))
        listing = probe["listing"]
        fields(listing, {"status", "return_count", "types", "values"})
        require(isinstance(listing["status"], str)
                and listing["status"] in {"not_callable", "call_error", "returned"}
                and type(listing["return_count"]) is int
                and isinstance(listing["types"], list) and isinstance(listing["values"], list))
        require((listing["status"] == "not_callable")
                == (members["getDevelopSnapshots"] != "function"))
        count = listing["return_count"]
        if listing["status"] == "returned":
            require(0 <= count <= 8 and len(listing["types"]) == len(listing["values"]) == count)
            for kind, value in zip(listing["types"], listing["values"], strict=True):
                require(isinstance(kind, str) and (
                    kind == "nil" and value is None
                    or kind == "boolean" and type(value) is bool
                    or kind == "number" and finite(value)
                    or kind == "string" and isinstance(value, str)
                    or kind == "table" and isinstance(value, (dict, list))))
        else:
            require(count == 0 and listing["types"] == [] and listing["values"] == [])
        # v1 (no gate_version) freezes the legacy six-member semantics. v2 gates on
        # the four documented public methods only; the two observed non-method names
        # record their type without ever failing the probe.
        gate_values = list(members.values() if gate_version is None
                           else (members[name] for name in PROBE_GATE_METHODS))
        failed = "lookup_error" in gate_values or listing["status"] == "call_error"
        available = all(v == "function" for v in gate_values)
        code = "snapshot_probe_failed" if failed else (
            "ok" if available else "snapshot_api_unavailable")
        require(result["code"] == code and result["ok"] is (code == "ok"))
    probe_wire({**{k: job[k] for k in ENVELOPE if k in job}, "result": result})
    return result


def snapshot_probe_job(job):
    """Recheck persisted requests and receipts without executing or renewing anything."""
    fields(job, ENVELOPE | {"action", "path", "target", "request", "fingerprint", "state",
                           "claimed", "response", "baseline", "changes", "token_expires",
                           "deadline"})
    snapshot_probe_request(job["request"])
    require(all(job[k] == v for k, v in job["request"].items()))
    require(type(job["protocol"]) is int and job["protocol"] == 1
            and text(job["server_epoch"]) and finite(job["deadline"])
            and (text(job["instance_id"], 160) or job["instance_id"] is None
                 and not job["claimed"]))
    require(job["baseline"] is None and job["changes"] == {} and job["token_expires"] is None)
    if job["state"] == "done":
        require(job["claimed"] is True)
        snapshot_probe_result(job, job["response"])
    elif job["state"] in {"unknown", "expired"}:
        code = "unknown_outcome" if job["state"] == "unknown" else "expired"
        require(job["response"] == error(code))
        snapshot_probe_result(job, job["response"], errors={code})
        require(job["state"] != "expired" or job["claimed"] is False)
    else:
        require(job["response"] is None and job["claimed"] is (job["state"] == "claimed"))


def work_envelope(baseline, workflow, changes, master_settings):
    """Conservative final D5 POST shape, not a transmitted or truncated snapshot.

    Unknown IDs/tokens and backup paths allow 4096 characters. NUL costs six
    UTF-8 JSON bytes, worse than any Unicode scalar. Include both optional
    revisions, every possible current param and every planned setter target.
    """
    unknown = "\x00" * 4096
    number = -1.7976931348623157e308  # 24 bytes, the finite-double wire maximum.
    target = target_of(baseline)
    snap = target | {"photo_id": unknown, "is_virtual_copy": True,
                     "copy_name": baseline["copy_name"] if workflow["mode"] == "continue"
                     else work_name(workflow), "instance_id": baseline["instance_id"],
                     "expected_token": unknown, "lastEditTime": number, "editCount": number,
                     "settings": baseline["settings"] | changes,
                     "params": {p.name: number for p in (*PARAMETERS, *RELATIVE_WB_PARAMETERS)}}
    snap["params"].update({k: v for k, v in current_params(snap["settings"]).items()
                           if k in CURVES or k in SDK_MODES})
    curves, rest = mutation_targets(changes, workflow)
    targets = [{"photo_id": unknown, "is_virtual_copy": True,
                "operation": operation, "key": key} for operation, key in curves + rest]
    return {"protocol": 1, "instance_id": baseline["instance_id"],
            "server_epoch": unknown, "request_id": "x" * 80,
            "result": {"ok": True, "code": "ok", "changed": True, "snapshot": snap,
                       "source": target, "sdk_verified": True, "history_verified": False,
                       "preview_verified": False, "backup_path": unknown,
                       "evidence": {"master": target | {"photo_id": unknown,
                                    "before": master_settings, "after": master_settings},
                                    "write_targets": targets}}}


def work_budget(baseline, workflow, changes, master_settings):
    envelope = work_envelope(baseline, workflow, changes, master_settings)
    try:
        data = encoded(envelope)
        decode(data)  # Same complete shape/depth as the worker POST, including master.
        # Lua uses %.17g, not Python's shortest round-trip number representation.
        # Reserve the maximum finite-double spelling for EVERY numeric occurrence.
        size, stack = len(data) + 3 * WORK_SETTINGS_RESERVE, [envelope]
        while stack:
            item = stack.pop()
            if isinstance(item, dict):
                stack.extend(item.values())
            elif isinstance(item, list):
                stack.extend(item)
            elif type(item) in (int, float):
                size += max(0, 24 - len(encoded(item)))
        require(size <= MAX_BODY, "result_invalid", 409)
    except (ValueError, TypeError, RecursionError, UnicodeError):
        raise Failure("result_invalid", 409) from None


def mask_budget(baseline, action, spec, params, master_settings):
    """Conservative Lua maskBudget forecast; unknown AI growth is rechecked by Lua."""
    settings = copy.deepcopy(baseline["settings"])
    ids, groups = masks._index(settings, True)
    if action == "mask_create":
        group = {"CorrectionSyncID": "\x00" * 4096, "CorrectionName": "\x00" * 4096}
        groups = list(groups) + [group]
        settings[masks.GROUPS] = groups
    else:
        require(spec["correction_id"] in ids, "mask_not_found", 409)
        group = groups[ids[spec["correction_id"]]]
        require(masks._geometry(group), "mask_geometry_pending", 409)
    group.update(params)
    if "name" in spec:
        group["CorrectionName"] = spec["name"]
    workflow = {"mode": "work", "session_id": "mask", "candidate_id": "mask", "version": 0}
    payload = work_envelope(baseline, workflow, {}, master_settings)
    unknown = "\x00" * 4096
    payload["request_id"] = "x" * 256
    result = payload["result"]
    result["snapshot"].update(settings=settings, copy_name=unknown)
    targets = result["evidence"]["write_targets"] = []
    if action == "mask_create":
        targets.append({"photo_id": unknown, "is_virtual_copy": True,
                        "operation": "createNewMask", "key": spec["type"]})
    targets.append({"photo_id": unknown, "is_virtual_copy": True,
                    "operation": "applyDevelopSettings", "key": masks.GROUPS})
    result["mask"] = {"correction_id": unknown, "type": spec.get("type", "existing"),
                      "creation": "not_requested", "adjustment": "verified",
                      "geometry_ready": True, "panel_verified": False, "coverage_verified": False}
    try:
        data = encoded(payload)
        decode(data)
        size, stack = len(data) + 3 * WORK_SETTINGS_RESERVE, [payload]
        while stack:
            item = stack.pop()
            if isinstance(item, dict):
                stack.extend(item.values())
            elif isinstance(item, list):
                stack.extend(item)
            elif type(item) in (int, float):
                size += max(0, 24 - len(encoded(item)))
        require(size <= MAX_BODY, "result_invalid", 409)
    except (ValueError, TypeError, RecursionError, UnicodeError):
        raise Failure("result_invalid", 409) from None


def sidecar_photo(policy, value):
    """Read policy, not write authorization; reject symlinks in every path component."""
    require(text(value) and Path(value).is_absolute(), "invalid_path")
    try:
        path = Path(value)
        if any(p.is_symlink() for p in (path, *path.parents)):
            raise ValueError
        resolved = policy.check(value, SIDECAR_TYPES)
        if path.suffix.lower() not in SIDECAR_TYPES or resolved.stat().st_nlink != 1:
            raise ValueError
    except (OSError, ValueError):
        raise Failure("invalid_path") from None
    return resolved


def sidecar_snapshot(value, path, instance, policy):
    """Exact, bounded worker schema shared by acceptance, durable reads and client."""
    fields(value, SIDECAR_KEYS)
    require(value["ok"] is True and value["code"] == "ok"
            and value["may_have_written"] is False)
    require(text(value["instance_id"], 160) and value["instance_id"] == instance,
            "target_mismatch", 409)
    photos = value["photos"]
    require(isinstance(photos, list) and 1 <= len(photos) <= 100, "snapshot_invalid", 409)
    ids, paths, files, catalogs = set(), set(), set(), set()
    for photo in photos:
        fields(photo, SIDECAR_PHOTO_KEYS)
        require(all(text(photo[k]) for k in ("catalog_id", "photo_id", "path"))
                and photo["is_virtual_copy"] is False and isinstance(photo["settings"], dict)
                and text(photo["metadata_status"], 80), "snapshot_invalid", 409)
        require(photo["photo_id"] not in ids and photo["path"] not in paths,
                "snapshot_invalid", 409)
        resolved = sidecar_photo(policy, photo["path"])
        try:
            info = resolved.stat()
        except OSError:
            raise Failure("invalid_path") from None
        identity = (info.st_dev, info.st_ino)
        require(identity not in files, "snapshot_invalid", 409)
        ids.add(photo["photo_id"])
        paths.add(photo["path"])
        files.add(identity)
        catalogs.add(photo["catalog_id"])
    require(len(catalogs) == 1 and text(value["primary_photo_id"])
            and value["primary_photo_id"] in ids and path in paths, "target_mismatch", 409)
    # Never filter/flatten settings. Reject non-JSON keys/types and non-finite values,
    # even when called directly rather than via the already-strict HTTP decoder.
    stack, budget = [(value, 1)], MAX_BODY  # depth relative to the result POST envelope
    while stack:
        item, depth = stack.pop()
        budget -= 1 + (len(item) if isinstance(item, str) else 0)
        require(depth <= 40 and budget >= 0, "snapshot_invalid", 409)
        if isinstance(item, dict):
            require(all(isinstance(k, str) for k in item), "snapshot_invalid", 409)
            stack.extend((v, depth + 1) for v in item.values())
        elif isinstance(item, list):
            stack.extend((v, depth + 1) for v in item)
        else:
            require(item is None or type(item) in (str, bool)
                    or (type(item) in (int, float) and finite(item)), "snapshot_invalid", 409)
    try:
        decode(encoded({"result": value}))
    except (ValueError, RecursionError, UnicodeError):
        raise Failure("snapshot_invalid", 409) from None
    return value


def regular(info):
    if IS_WINDOWS:
        if not private_regular(info):
            raise OSError("private unlinked regular file required")
        return
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600):
        raise OSError("private unlinked regular file required")


def sync_directory(path):
    if IS_WINDOWS:
        return
    fd = os.open(path, os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW)
    try:
        fsync_directory(fd)
    finally:
        os.close(fd)


def private_directory(path):
    path = path.expanduser().absolute()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = path.parent.resolve() / path.name
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if IS_WINDOWS:
        if not private_directory_info(info):
            raise OSError("private directory required")
        return path
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise OSError("private directory required")
    sync_directory(path.parent)
    return path


class Store:
    """One private JSON tombstone per ID; no cleanup or automatic recovery/replay."""

    def __init__(self, directory):
        self.root = private_directory(directory)
        self.lock = os.open(self.root / "service.lock", os.O_RDWR | os.O_CREAT |
                            O_NOFOLLOW | O_NONBLOCK, 0o600)
        try:
            regular(os.fstat(self.lock))
            flock(self.lock, LOCK_EX | LOCK_NB)
            self.jobs = private_directory(self.root / "jobs")
            self.backups = private_directory(self.root / "backups")
            os.fsync(self.lock)
            sync_directory(self.root)
            self.identities = {p: (p.stat().st_dev, p.stat().st_ino)
                               for p in (self.root, self.jobs, self.backups)}
        except BaseException:
            self.close()
            raise

    def close(self):
        os.close(self.lock)

    def check(self):
        for path, identity in self.identities.items():
            info = path.lstat()
            if IS_WINDOWS:
                if not stat.S_ISDIR(info.st_mode) or (info.st_dev, info.st_ino) != identity:
                    raise OSError("storage directory replaced")
            elif (not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700
                    or (info.st_dev, info.st_ino) != identity):
                raise OSError("storage directory replaced")
        info = (self.root / "service.lock").lstat()
        regular(info)
        locked = os.fstat(self.lock)
        if (info.st_dev, info.st_ino) != (locked.st_dev, locked.st_ino):
            raise OSError("service lock replaced")

    def read(self, path):
        self.check()
        fd = os.open(path, os.O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
        try:
            regular(os.fstat(fd))
            with os.fdopen(fd, "rb", closefd=False) as stream:
                return decode(stream.read(MAX_RECORD_BYTES + 1), MAX_RECORD_BYTES, STORAGE_DEPTH)
        except (ValueError, RecursionError) as exc:
            raise OSError("invalid journal") from exc
        finally:
            os.close(fd)

    def usage(self):
        """Bound file enumeration before loading JSON; include crash-left temporary files."""
        self.check()
        total, jobs = 0, 0
        for directory in (self.jobs, self.backups):
            count, temporary = 0, 0
            with os.scandir(directory) as entries:
                for entry in entries:
                    info = entry.stat(follow_symlinks=False)
                    regular(info)
                    total += info.st_size
                    if re.fullmatch(r"\.tmp-[0-9a-f]{32}", entry.name):
                        temporary += 1
                    elif re.fullmatch(r"[0-9a-f]{64}\.json", entry.name):
                        count += 1
                    else:
                        raise OSError("invalid_storage_filename")
                    if (count > MAX_JOBS or temporary > 1 or total > MAX_STORAGE_BYTES
                            or info.st_size > MAX_RECORD_BYTES):
                        raise OSError("storage_capacity")
            if directory == self.jobs:
                jobs = count
        return jobs, total

    def admit(self):
        jobs, total = self.usage()
        # One active job: reserve both old/new journal versions and its full SDK backup.
        backups = sum(1 for path in self.backups.iterdir() if not path.name.startswith(".tmp-"))
        require(jobs < MAX_JOBS and backups < MAX_JOBS
                and total + JOB_RESERVE_BYTES <= MAX_STORAGE_BYTES, "queue_capacity", 409)

    def atomic(self, path, value, *, before_replace=None):
        try:
            data = encoded(value)
            if len(data) > MAX_RECORD_BYTES:
                raise OSError("journal_too_large")
            decode(data, MAX_RECORD_BYTES, STORAGE_DEPTH)
        except (ValueError, RecursionError) as exc:
            raise OSError("invalid_journal") from exc
        _, total = self.usage()
        if total + len(data) > MAX_STORAGE_BYTES:
            raise OSError("storage_capacity")
        if path.is_symlink() or path.exists():
            regular(path.lstat())
        temporary = path.parent / (".tmp-" + uuid4().hex)
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(fd, "wb", closefd=False) as stream:
                stream.write(data)
                stream.flush()
                os.fsync(fd)
            if before_replace is not None:
                before_replace()  # F5 expiry guard after slow IO, before the linearization point.
            os.replace(temporary, path)
            sync_directory(path.parent)
        finally:
            os.close(fd)
            temporary.unlink(missing_ok=True)

    def save(self, job, *, before_replace=None):
        if job["action"] in LIVE_READ_ACTIONS:
            return  # Ephemeral reads: never persist selection metadata or JPEG/base64.
        value = {"version": 1, "job": job, "checksum": digest(job)}
        options = {"before_replace": before_replace} if before_replace is not None else {}
        self.atomic(self.jobs / filename(job["request_id"]), value, **options)

    def backup(self, job, before):
        path = self.backups / filename(job["request_id"])
        if path.exists() or path.is_symlink():
            if digest(self.read(path)) != digest(before):
                raise OSError("backup conflict")
        else:
            if "backup_path" in job:
                raise OSError("prepared backup missing")
            self.atomic(path, before)
        return str(path)

    def load(self, *, with_ledger=False, require_archive_history=False):
        """Read once; optionally return the same fully checked workbench projection."""
        self.usage()
        result = {}
        for path in self.jobs.iterdir():
            regular(path.lstat())
            if path.name.startswith(".tmp-"):
                continue  # interrupted atomic replace: never dispatch temporary content
            record = self.read(path)
            try:
                job = record["job"]
                valid = (record["version"] == 1 and record["checksum"] == digest(job)
                         and REQUEST_ID.fullmatch(job["request_id"])
                         and path.name == filename(job["request_id"])
                         and ("backup_path" not in job or job["backup_path"] == str(
                             self.backups / filename(job["request_id"])))
                         and job["fingerprint"] == digest(job["request"])
                         and job["state"] in {"queued", "claimed", "unknown", "expired", "done"}
                         and job["action"] in (ACTIONS | LOCAL_ACTIONS) - LIVE_READ_ACTIONS
                         and type(job["claimed"]) is bool and "response" in job
                         and job["request_id"] not in result)
                if not valid:
                    raise ValueError
                if "apply_deadline" in job:
                    # Optional for old journals. Monotonic deadlines never authorize replay
                    # across restarts, so validate shape, not against the new process clock.
                    require(job["action"] in (APPLY_ACTIONS | LR_OPS_TOKEN_ACTIONS)
                            and job["request"]["action"] == job["action"]
                            and job["claimed"] is True
                            and job["state"] in {"claimed", "unknown", "done"}
                            and finite(job["apply_deadline"]))
                if isinstance(job["response"], dict) and job["action"] not in TIMING_ACTIONS:
                    apply_preflight_result(job["action"], job["response"])
                if (job["action"] in TIMING_ACTIONS or "create_job" in job
                        or isinstance(job["request"], dict)
                        and job["request"].get("action") in TIMING_ACTIONS):
                    fields(record, {"version", "checksum", "job"})
                    require(type(record["version"]) is int and record["version"] == 1)
                    snapshot_timing_probe.validate_job(job)
                if (job["action"] in LOCAL_ACTIONS or "resolve_probe" in job
                        or isinstance(job.get("intent"), dict)
                        and job["intent"].get("operation") == "resolve_inspect"):
                    fields(record, {"version", "checksum", "job"})
                    require(type(record["version"]) is int and record["version"] == 1)
                if (job["action"] == "snapshot_probe"
                        or isinstance(job["request"], dict)
                        and job["request"].get("action") == "snapshot_probe"):
                    fields(record, {"version", "checksum", "job"})
                    require(type(record["version"]) is int and record["version"] == 1)
                    snapshot_probe_job(job)
                if (job["action"] in PROBE_WRITE_ACTIONS
                        or isinstance(job["request"], dict)
                        and job["request"].get("action") in PROBE_WRITE_ACTIONS
                        or "permit" in job or "capability_request_id" in job
                        or isinstance(job["response"], dict) and "write_probe" in job["response"]):
                    fields(record, {"version", "checksum", "job"})
                    require(type(record["version"]) is int and record["version"] == 1)
                    snapshot_write_probe.validate_job(job)
                if snapshot_archive.is_record(job):
                    # Check independent sentinels too: changing action must not hide an intent.
                    fields(record, {"version", "checksum", "job"})
                    require(type(record["version"]) is int and record["version"] == 1)
                    snapshot_archive.validate_job(job)
                elif job["action"] in LOCAL_ACTIONS:
                    from .workbench import validate_local_job
                    validate_local_job(job)
                if job["action"] in {"work_snapshot", "work_apply"}:
                    require(job["request"]["action"] == job["action"])
                    fields(job["target"], {"catalog_id", "photo_id", "path"})
                    require(all(text(v) for v in job["target"].values())
                            and job["target"]["path"] == job["path"])
                if job["action"] == "work_apply":
                    validate_workflow(job["workflow"])
                    require(job["workflow"] == job["request"]["workflow"]
                            and isinstance(job["params"], dict)
                            and job["params"] == job["request"]["params"])
                if job["action"] in masks.ACTIONS:
                    request = job["request"]
                    required = {"action", "path"}
                    if job["action"] in masks.WRITE_ACTIONS:
                        required |= {"request_id", "expected_token", "params", "mask"}
                    fields(request, required)
                    require(all(job[k] == request[k] for k in request))
                    if job["action"] in masks.WRITE_ACTIONS:
                        masks.validate_spec(job["action"], job["params"], job["mask"])
                        require(masks._text(job["expected_token"], 1024)
                                and job["target"] == target_of(job["baseline"])
                                and job["expected_token"] == job["baseline"]["expected_token"])
                    if job["state"] == "done":
                        if job["response"]["ok"]:
                            masks.validate_success(job, job["response"])
                        else:
                            masks.validate_error(job["response"])
            except (KeyError, TypeError, ValueError, Failure, RecursionError) as exc:
                raise OSError("invalid tombstone") from exc
            result[job["request_id"]] = job
        ledger = None
        if with_ledger or require_archive_history or any(
               j["action"] in LOCAL_ACTIONS or "resolve_probe" in j
               or isinstance(j.get("intent"), dict)
               and j["intent"].get("operation") == "resolve_inspect"
               for j in result.values()):
            from .workbench import Ledger
            try:
                ledger = Ledger(result, require_archive_history=require_archive_history)
                # Default standalone loads still check all local references and ancestors.
            except (Failure, KeyError, TypeError, ValueError, AttributeError,
                    IndexError, RecursionError) as exc:
                raise OSError("invalid resolution journal") from exc
        try:
            for job in result.values():
                if job["action"] in PROBE_WRITE_ACTIONS:
                    snapshot_write_probe.validate_references(
                        job, result, job["server_epoch"], job["instance_id"])
                if job["action"] in TIMING_ACTIONS:
                    snapshot_timing_probe.validate_references(
                        job, result, job["server_epoch"], job["instance_id"])
        except (Failure, KeyError, TypeError, ValueError, RecursionError) as exc:
            raise OSError("invalid write probe references") from exc
        return ledger if with_ledger else result


class Bridge:
    def __init__(self, settings, directory, wait_seconds, clock, *, snapshot_probe_catalog=None,
                 snapshot_write_probe_allow=(), snapshot_timing_probe_enabled=False,
                 allow_interactive_grant=False):
        self.settings, self.policy = settings, FilePolicy(settings)
        self.allow_interactive_grant = bool(allow_interactive_grant)
        self.snapshot_probe_catalog = snapshot_probe_catalog
        self.snapshot_write_probe_allow = tuple(sorted(set(snapshot_write_probe_allow)))
        self.snapshot_timing_probe_enabled = snapshot_timing_probe_enabled
        self.wait_seconds, self.clock = wait_seconds, clock
        self.epoch, self.instance, self.seen = str(uuid4()), None, 0
        self.cache, self.active, self.failed = None, None, False
        self.cache_request_id = None  # Provenance, not another token or durable store.
        self.events, self.observed, self.failed_context = {}, {}, {}
        self.ephemeral_jobs = {}  # Never part of the durable journal/ownership ledger.
        self._ephemeral_timer = None
        self.mask_capabilities = None
        self.journal_revision = 0  # Main-loop only; advance after every successful persist.
        self.journal_read_task = None  # One detached read, including cancelled callers.
        self.journal_read_lock = asyncio.Lock()
        self.journal_read_waiters = 0
        self.closing = False
        self.store = Store(directory)
        try:
            self.audit = AuditLog(private_directory(settings.log_dir))
            self.jobs = self.store.load()
            # Normalize groups before individual children; a partial claim may
            # conservatively claim the parent, but never produces an unreadable
            # unclaimed unknown receipt or requeues work after restart.
            for parent in snapshot_timing_bridge.parents(self.jobs):
                if parent["state"] not in {"done", "expired"}:
                    snapshot_timing_bridge.transition(self, parent, "unknown")
            for job in list(self.jobs.values()):
                job = self.jobs[job["request_id"]]
                if job["state"] not in {"done", "expired"}:
                    self.transition(job, "unknown")
                if (job["action"] in masks.WRITE_ACTIONS | PROBE_WRITE_ACTIONS | TIMING_ACTIONS
                        and job["claimed"]
                        and job["state"] not in {"done", "expired"}):
                    # Restart cannot prove an old SDK call stopped. No generation takeover,
                    # no automatic replay/recovery; the old epoch also cannot authorize writes.
                    parent = snapshot_timing_bridge.parent_for(self.jobs, job["request_id"])
                    blocker = (parent if parent and parent["state"] not in {"done", "expired"}
                               else job)
                    self.active, self.instance = blocker["request_id"], blocker["instance_id"]
            for parent in snapshot_timing_bridge.parents(self.jobs):
                if snapshot_timing_probe.lifecycle_unfinished(parent.get("response") or {}):
                    self.active, self.instance = parent["request_id"], parent["instance_id"]
        except BaseException:
            self.store.close()
            raise

    def tick_ephemeral(self, *, reserve=0):
        """Bound retained read receipts, without evicting active jobs or HTTP waiters."""
        if self._ephemeral_timer is not None:
            self._ephemeral_timer.cancel()
            self._ephemeral_timer = None
        now = self.clock()
        candidates = [rid for rid, job in self.ephemeral_jobs.items()
                      if rid != self.active and rid not in self.events
                      and "ephemeral_expires" in job]
        for rid in candidates:
            if (self.ephemeral_jobs[rid]["ephemeral_expires"] <= now
                    or len(self.ephemeral_jobs) + reserve > MAX_EPHEMERAL_JOBS):
                del self.ephemeral_jobs[rid]
        deadlines = [job["ephemeral_expires"] for rid, job in self.ephemeral_jobs.items()
                     if rid != self.active and rid not in self.events
                     and "ephemeral_expires" in job]
        if deadlines and not self.closing:
            self._ephemeral_timer = asyncio.get_running_loop().call_later(
                max(0, min(deadlines) - now), self.tick_ephemeral)

    def lookup_job(self, request_id):
        """Only dispatch/ACK paths see transient reads; journal consumers see self.jobs."""
        self.tick_ephemeral()
        if request_id in self.jobs:
            return self.jobs[request_id]
        return self.ephemeral_jobs.get(request_id)

    async def _drain_journal_reads(self):
        if self.journal_read_task is not None:
            await self.journal_read_task  # Includes a reader whose HTTP caller was cancelled.
        # Readers queued before closing must leave the lock without starting disk IO.
        async with self.journal_read_lock:
            pass

    async def close(self):
        self.closing = True  # No new reads, including existing lock waiters or read projections.
        try:
            if not self.failed and self.active:
                self.transition(self.lookup_job(self.active), "unknown")
        finally:
            drain = asyncio.create_task(self._drain_journal_reads())
            cancellation = None
            try:
                while not drain.done():
                    try:
                        await asyncio.shield(drain)
                    except asyncio.CancelledError as exc:
                        # Shield alone only protects the child. Retain the real Store
                        # lock through repeated outer cancellation until the read stops.
                        cancellation = exc
                drain.result()
            finally:
                if self._ephemeral_timer is not None:
                    self._ephemeral_timer.cancel()
                    self._ephemeral_timer = None
                if self.active in self.ephemeral_jobs:
                    self.active = None
                self.ephemeral_jobs.clear()
                self.store.close()
            if cancellation is not None:
                raise cancellation

    def storage_failure(self, job=None):
        context = self.failed_context if job is None else {
            k: job[k] for k in ("request_id", "path", "backup_path") if k in job}
        if context.get("request_id") == self.failed_context.get("request_id"):
            context = self.failed_context | context
        details = {**context, "durable": False}
        source = job if job is not None else self.lookup_job(context.get("request_id"))
        if context.get("request_id") in self.observed:
            details["observed_result"] = public_job_result(
                source or {}, self.observed[context["request_id"]])
        action = (source or {}).get("action", getattr(self, "failed_action", None))
        if (action in {"snapshot_probe"} | PROBE_WRITE_ACTIONS | TIMING_ACTIONS
                and "observed_result" in details):
            try:
                self.probe_policy(source, admission=False)
            except (Failure, OSError):
                details.pop("observed_result")
        if action == "sidecar_snapshot" and details.get("observed_result", {}).get("ok"):
            try:
                value = details["observed_result"]
                sidecar_snapshot(value, context["path"], (source or {}).get("instance_id",
                                 value["instance_id"]), self.policy)
            except (Failure, OSError):
                details.pop("observed_result")  # Do not disclose now-disallowed photo paths.
        historical_write = (action == "mask_snapshot"
                            and details.get("observed_result", {}).get("may_have_written") is True)
        return Failure("storage_failed", 503,
                       written=historical_write or action not in {
                           "sidecar_snapshot", "work_snapshot", "mask_snapshot", "snapshot_probe"}
                       | LIVE_READ_ACTIONS,
                       **details)

    def poison(self, job):
        self.failed = True
        self.failed_action = job["action"]
        self.failed_context = {k: job[k] for k in ("request_id", "path", "backup_path") if k in job}
        for event in self.events.values():
            event.set()

    def healthy(self, job=None):
        if self.failed:
            raise self.storage_failure({} if job is None else job)

    def record(self, job, status):
        before = job.get("baseline") or {}
        outcome = public_job_result(job, job["response"]) if job.get("response") else {}
        details = {k: outcome[k] for k in ("sdk_verified", "history_verified", "preview_verified",
                                          "changed", "code", "may_have_written",
                                          "readback_mismatches", "evidence", "mask",
                                          "capabilities", "masks", "probe", "write_probe",
                                          "timing_probe")
                   if k in outcome}
        if job["action"] == snapshot_archive.LOCAL_ACTION:
            details["archive"] = outcome["archive"]  # Unsent intention, never SDK success evidence.
        elif job["action"] in LOCAL_ACTIONS:
            details["resolution"] = outcome["resolution"]  # No token or full settings in JSONL.
        if "mask" in job:
            details["mask_spec"] = job["mask"]
        if "mask_capabilities" in job and "capabilities" not in details:
            details["capabilities"] = job["mask_capabilities"]
        if "workflow" in job:
            details["workflow"] = job["workflow"]
        if "ops" in job:
            details["ops"] = job["ops"]
        for extra in (
            "crop", "profile", "preset", "metadata", "output_path", "count",
            "copies", "mask", "wb", "tone", "reset", "transform",
            "upright", "panels", "hdr", "copy", "sync",
        ):
            if extra in outcome:
                details[extra] = outcome[extra]
        if "snapshot" in outcome:
            details["actual_target"] = {k: outcome["snapshot"][k]
                                        for k in ("catalog_id", "photo_id", "path",
                                                  "is_virtual_copy", "copy_name")}
        if "backup_path" in job:
            details["backup_path"] = job["backup_path"]
        private_directory(self.audit.directory)
        for path in self.audit.directory.glob("audit-*.jsonl"):
            regular(path.lstat())
        self.audit.append({"event": "bridge", "status": status,
                           "request_id": job["request_id"], "server_epoch": self.epoch,
                           "action": job["action"], "catalog": before.get("catalog_id"),
                           "photo": before.get("photo_id"), "path": job.get("path"),
                           "params": {"before": before.get("params", {}),
                                      "after": job.get("params", {})}, **details})
        sync_directory(self.audit.directory)

    def persist(self, job, status=None, *, before_replace=None):
        if job["action"] in LIVE_READ_ACTIONS:
            rid = job["request_id"]
            require(rid not in self.jobs, "request_id_conflict", 409)
            if rid not in self.ephemeral_jobs:
                self.tick_ephemeral(reserve=1)
                require(len(self.ephemeral_jobs) < MAX_EPHEMERAL_JOBS, "queue_capacity", 409)
                self.ephemeral_jobs[rid] = job
            else:
                # A waiting call holds this stable object, even during expiry/eviction/close.
                self.ephemeral_jobs[rid].update(job)
            current = self.ephemeral_jobs[rid]
            if job["state"] in {"done", "expired", "unknown"}:
                current["ephemeral_expires"] = self.clock() + EPHEMERAL_TTL
            return
        try:
            if status:
                self.record(job, status)
            options = {"before_replace": before_replace} if before_replace is not None else {}
            self.store.save(job, **options)
        except OSError:
            self.poison(job)
            raise
        self.jobs[job["request_id"]] = job
        self.journal_revision += 1

    def transition(self, job, state):
        if job["action"] in TIMING_ACTIONS:
            return snapshot_timing_bridge.transition(self, job, state)
        if job["state"] in {"done", "expired", state}:
            return job  # Terminal outcomes and repeated unknowns must not be rewritten.
        job = {**job, "state": state, "response": error(
            "expired" if state == "expired" else "unknown_outcome",
            (job["action"] in (WRITE_ACTIONS | LR_OPS_WRITE_ACTIONS | PROBE_WRITE_ACTIONS
                               | TIMING_ACTIONS)
             and job["claimed"])
            or (job["action"] == "work_apply" and state == "unknown"))}
        self.persist(job, "expired" if state == "expired" else "unknown")
        if job["request_id"] in self.events:
            self.events[job["request_id"]].set()
        if state == "expired":
            self.active = None
        return job

    def photo(self, value):
        require(text(value) and Path(value).is_absolute(), "invalid_path")
        try:
            path = Path(value)
            if path.is_symlink():
                raise ValueError
            resolved = self.policy.check(value, PHOTO_TYPES)
            if resolved.stat().st_nlink != 1:
                raise ValueError
        except (OSError, ValueError):
            raise Failure("invalid_path") from None
        return value  # preserve SDK spelling, not a caller-supplied replacement identity

    def export_photo(self, value):
        """Explicit read roots; reject outside paths before any caller-controlled stat.

        Walk from the filesystem root through each ancestor using no-follow directory
        descriptors. A symlink at the allow-root, above it or below it cannot cause a
        later leaf stat to escape the lexical allow-root. Never resolve the input first.
        """
        require(bool(self.settings.allow_roots), "root_required", 403)
        require(_read_path(value), "invalid_path")
        path = Path(value)
        require(path.suffix.lower() in PHOTO_TYPES
                and any(path.is_relative_to(root) for root in self.settings.allow_roots),
                "invalid_path")
        fd = None
        try:
            if IS_WINDOWS:
                info = path.lstat()
            else:
                flags = os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW
                fd = os.open(path.anchor, flags)
                for name in path.parts[1:-1]:
                    child = os.open(name, flags, dir_fd=fd)
                    os.close(fd)
                    fd = child
                info = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "invalid_path")
        except (OSError, ValueError):
            raise Failure("invalid_path") from None
        finally:
            if fd is not None:
                os.close(fd)
        return value

    def probe_policy(self, job, *, admission=True):
        if admission:
            require(self.snapshot_probe_catalog is not None, "snapshot_probe_disabled", 403)
        target = job["target"]
        fields(target, {"catalog_id", "photo_id", "path"})
        require(target["path"] == job["path"], "target_mismatch", 409)
        if admission:
            # The current opt-in binds new work, not receipts from a previous catalog.
            require(target["catalog_id"] == self.snapshot_probe_catalog, "target_mismatch", 409)
        snapshot_probe_path(self.policy, target["catalog_id"], {".lrcat"})
        snapshot_probe_path(self.policy, job["path"], PHOTO_TYPES)

    def write_probe_policy(self, job):
        require(self.snapshot_probe_catalog is not None and bool(self.snapshot_write_probe_allow),
                "snapshot_write_probe_disabled", 403)
        self.gate()
        require(job["operation"] in self.snapshot_write_probe_allow,
                "snapshot_write_probe_forbidden", 403)
        require(job["target"]["catalog_id"] == self.snapshot_probe_catalog,
                "snapshot_write_probe_scope_mismatch", 409)
        self.probe_policy(job, admission=False)
        # Durable identity survives renames/restarts; no SDK settings or token needed.
        # The worker still checks the actual copy name before any snapshot mutation.
        self.writable(job["target"] | {"copy_name": ""})
        permit = {"catalog_id": self.snapshot_probe_catalog,
                  "allow_roots": sorted({str(root) for root in self.settings.allow_roots}),
                  "operations": list(self.snapshot_write_probe_allow)}
        return snapshot_write_probe.validate_permit(permit, job)

    def write_probe_references(self, job):
        # Read durable evidence again at admission AND immediately before claim.
        durable = self.store.load()
        if "permit" in job:
            require(job["request_id"] in durable
                    and digest(durable[job["request_id"]]) == digest(job),
                    "snapshot_write_probe_scope_mismatch", 409)
        snapshot_write_probe.validate_references(job, durable, self.epoch, self.instance)

    def gate(self):
        require(self.settings.level != Level.READ, "level_denied", 403)
        require(bool(self.settings.allow_roots), "root_required", 403)

    def snapshot(self, value, job):
        fields(value, SNAPSHOT_KEYS, SNAPSHOT_OPTIONAL_KEYS)
        require(all(text(value[k]) for k in ("catalog_id", "photo_id", "expected_token")))
        require(type(value["is_virtual_copy"]) is bool and text(value["copy_name"], empty=True))
        require(isinstance(value["settings"], dict) and isinstance(value["params"], dict))
        require(all(finite(value[k]) for k in REVISION_KEYS & value.keys()))
        require(value["instance_id"] == job["instance_id"] and value["path"] == job["path"],
                "target_mismatch", 409)
        self.photo(value["path"])
        require(snapshot_params(value["params"], value["settings"]), "snapshot_invalid", 409)
        require("profile_observations" not in value or profile_observations_valid(
            value["profile_observations"], value["settings"]), "snapshot_invalid", 409)
        return value

    def reply(self, job):
        if job["action"] == "export_preview" and (job.get("response") or {}).get("ok"):
            self.export_photo(job["path"])
        if job["action"] in {"snapshot_probe"} | PROBE_WRITE_ACTIONS | TIMING_ACTIONS:
            self.probe_policy(job, admission=False)
        if job["action"] == "sidecar_snapshot" and (job.get("response") or {}).get("ok"):
            sidecar_snapshot(job["response"], job["path"], job["instance_id"], self.policy)
        if self.failed and (job["state"] not in {"done", "expired"}
                            or job["request_id"] in self.observed):
            raise self.storage_failure(job)
        pending = error("pending", job["claimed"] and job["action"] in (
            WRITE_ACTIONS | LR_OPS_WRITE_ACTIONS | PROBE_WRITE_ACTIONS | TIMING_ACTIONS))
        context = {k: job[k] for k in ("request_id", "path", "backup_path") if k in job}
        return {**public_job_result(job, job["response"] or pending), **context}

    def creation(self, snapshot):
        """Durable creation ledger; names never confer ownership or undo sealing."""
        for job in self.jobs.values():
            outcome = job.get("response") or {}
            created = (job["action"] == "work_apply" and job["workflow"]["mode"] != "continue"
                       or job["action"] == "mask_create" and outcome.get("ok") is True
                       and outcome["snapshot"]["photo_id"] != job["baseline"]["photo_id"])
            if (created and outcome.get("ok") is True
                    and outcome.get("changed") is True
                    and all(outcome["snapshot"][k] == snapshot[k]
                            for k in ("catalog_id", "photo_id"))):
                return job
        return None

    def mask_owned(self, snapshot):
        """Only a successful creation in this executor epoch can establish ownership.

        D3-created copies count too; names, observations and historical D5 ledgers
        do not regrant the Lua executor's private ownedCopies after a restart.
        """
        if not snapshot["is_virtual_copy"]:
            return False
        for job in self.jobs.values():
            result = job.get("response") or {}
            if (job["action"] in {"apply", "work_apply", "mask_create"}
                    and job["state"] == "done" and result.get("ok") is True
                    and result.get("changed") is True
                    and job["server_epoch"] == self.epoch and job["instance_id"] == self.instance
                    and result["snapshot"]["photo_id"] != job["baseline"]["photo_id"]
                    and target_of(result["snapshot"]) == target_of(snapshot)):
                return True
        return False

    def writable(self, baseline, workflow=None):
        created = self.creation(baseline)
        require(not created or created.get("workflow", {}).get("mode") != "version",
                "immutable_version", 409)
        require(not protected_name(baseline["copy_name"]), "protected_photo", 409)
        if workflow is not None:
            require(baseline["is_virtual_copy"] and created is not None
                    and created["action"] == "work_apply"
                    and created["response"]["snapshot"]["path"] == baseline["path"]
                    and created["server_epoch"] == self.epoch
                    and created["instance_id"] == self.instance
                    and all(created["workflow"][k] == workflow[k]
                            for k in ("session_id", "candidate_id")), "ownership_lost", 409)

    def work_result(self, job, result):
        snap, baseline, workflow = result["snapshot"], job["baseline"], job["workflow"]
        continuing = workflow["mode"] == "continue"
        require((snap["photo_id"] == baseline["photo_id"]) is continuing,
                "invalid_result", 409)
        require(snap["copy_name"] == (baseline["copy_name"] if continuing else work_name(workflow)),
                "invalid_result", 409)
        if continuing:
            self.writable(baseline, workflow)
        else:
            require(self.creation(snap) is None, "invalid_result", 409)
        if workflow["mode"] == "replay":
            require(digest(snap["settings"]) == digest(baseline["settings"]),
                    "readback_mismatch", 409)
        evidence = result["evidence"]
        fields(evidence, {"master", "write_targets"})
        master = evidence["master"]
        fields(master, {"catalog_id", "photo_id", "path", "before", "after"})
        require(all(text(master[k]) for k in ("catalog_id", "photo_id", "path"))
                and isinstance(master["before"], dict) and isinstance(master["after"], dict)
                and digest(master["before"]) == digest(master["after"])
                and master["photo_id"] != snap["photo_id"]
                and master["catalog_id"] == snap["catalog_id"]
                and master["path"] == snap["path"], "invalid_result", 409)
        if not baseline["is_virtual_copy"]:
            require(target_of(master) == target_of(baseline)
                    and digest(master["before"]) == digest(baseline["settings"]),
                    "invalid_result", 409)
        else:
            require(master["photo_id"] != baseline["photo_id"], "invalid_result", 409)
            created = self.creation(baseline)
            if created:
                require(target_of(master) == target_of(created["response"]["evidence"]["master"]),
                        "invalid_result", 409)
        targets = evidence["write_targets"]
        require(isinstance(targets, list), "invalid_result", 409)
        actual = []
        for item in targets:
            fields(item, {"photo_id", "is_virtual_copy", "operation", "key"})
            require(item["photo_id"] == snap["photo_id"] and item["is_virtual_copy"] is True
                    and isinstance(item["operation"], str)
                    and item["operation"] in {"setValue", "setRawMetadata", "applyDevelopSettings"}
                    and text(item["key"], 80), "invalid_result", 409)
            actual.append((item["operation"], item["key"]))
        curves, rest = mutation_targets(job["changes"], workflow)
        # Lua pairs(patch) has no key order. Only that exact prefix is unordered;
        # reject duplicates, unrelated keys/APIs and scalar/seal reordering as before.
        require(len(actual) == len(curves) + len(rest)
                and set(actual[:len(curves)]) == set(curves)
                and actual[len(curves):] == rest, "invalid_result", 409)

    async def call(self, body, request, *, intent=None, inspection_entry_id=None,
                   resolve_probe=None):
        action = body.get("action")
        self.tick_ephemeral()
        if action != "result" and isinstance(body.get("request_id"), str):
            require(body["request_id"] not in self.ephemeral_jobs, "request_id_conflict", 409)
        if action == snapshot_timing_probe.ACTION:
            return await snapshot_timing_bridge.dispatch(self, body, request)
        if action == "workbench":
            if isinstance(body.get("request_id"), str) and body.get("operation") != "result":
                snapshot_timing_bridge.reserved(self, body["request_id"])
            from .workbench import dispatch
            return await dispatch(self, body, request)
        required = {"status": {"action"}, "result": {"action", "request_id", "path"},
                    "authorize_root": {"action", "root"},
                    "live_selection": {"action"}, "export_preview": {"action", "path"},
                    "snapshot": {"action", "path"}, "sidecar_snapshot": {"action", "path"},
                    "snapshot_probe": {"action", "path", "request_id", "target"},
                    "snapshot_write_probe": snapshot_write_probe.REQUEST_FIELDS,
                    "mask_snapshot": {"action", "path"},
                    "mask_create": {"action", "path", "request_id", "expected_token",
                                    "params", "mask"},
                    "mask_update": {"action", "path", "request_id", "expected_token",
                                    "params", "mask"},
                    "apply": {"action", "path", "request_id", "expected_token", "params"},
                    "work_snapshot": {"action", "path", "target"},
                    "work_apply": {"action", "path", "request_id", "expected_token", "params",
                                   "workflow"},
                    "preset_list": {"action"},
                    "vc_list": {"action", "path"},
                    "export_image": {"action", "path", "request_id", "ops"},
                    "auto_tone": {"action", "path", "request_id", "expected_token"},
                    "reset_develop": {"action", "path", "request_id", "expected_token"},
                    **{
                        act: {"action", "path", "request_id", "expected_token", "ops"}
                        for act in (LR_OPS_TOKEN_ACTIONS - {"auto_tone", "reset_develop"})
                    }}
        require(isinstance(action, str) and action in required)
        optional = ({"confirmed"} if action in APPLY_ACTIONS else
                    {"max_edge"} if action == "export_preview" else
                    {"ops"} if action in {"preset_list", "vc_list", "auto_tone", "reset_develop"}
                    else set())
        fields(body, required[action], optional)
        if action in LIVE_READ_ACTIONS:
            _live_read_request(body)
            if action == "export_preview":
                body = {**body, "max_edge": body.get("max_edge", 1024)}
        if "confirmed" in body:
            require(body["confirmed"] is True and isinstance(body.get("params"), dict)
                    and bool(body["params"].keys() & CURVES))
        if action == "snapshot_probe":
            snapshot_probe_request(body)
            if body["request_id"] not in self.jobs:
                self.probe_policy(body)  # Idempotent history is checked by reply(), not admitted.
        if action in PROBE_WRITE_ACTIONS:
            snapshot_write_probe.validate_request(body)
            permit = self.write_probe_policy(body)  # Cached calls still need startup permission.
        workflow = validate_workflow(body["workflow"]) if action == "work_apply" else None
        if action == "work_snapshot":
            fields(body["target"], {"catalog_id", "photo_id", "path"})
            require(all(text(v) for v in body["target"].values())
                    and body["target"]["path"] == body["path"], "target_mismatch", 409)
        if "request_id" in body:
            require(text(body["request_id"], 80) and REQUEST_ID.fullmatch(body["request_id"]))
        if action == "status":
            return {"ok": True, "code": "ok", "protocol": 1, "server_epoch": self.epoch,
                    "level": self.settings.level.value, "instance_id": self.instance,
                    "connected": self.instance is not None and self.clock() - self.seen <= 5,
                    "busy": self.active is not None, "storage_healthy": not self.failed}
        if action == "authorize_root":
            require(self.allow_interactive_grant, "forbidden", 403)
            raw_root = body["root"]
            require(text(raw_root, 1024) and os.path.isabs(raw_root) and os.path.isdir(raw_root),
                    "invalid_path")
            resolved = Path(raw_root).resolve()
            require(resolved != Path(resolved.anchor) and resolved != Path.home().resolve(),
                    "invalid_path")
            existing = tuple(self.settings.allow_roots)
            updated = tuple(dict.fromkeys((*existing, resolved)))
            self.settings = Settings(
                level=self.settings.level,
                allow_roots=updated,
                log_dir=self.settings.log_dir,
                bridge_port=self.settings.bridge_port,
            )
            self.policy = FilePolicy(self.settings)
            return {"ok": True, "code": "ok", "root": str(resolved),
                    "allow_roots": [str(r) for r in updated]}
        if action in SIDE_EFFECT_ACTIONS:
            self.gate()  # Startup authorization applies even to cached/durable replies.
        queried = self.lookup_job(body["request_id"]) if action == "result" else None
        if action == "sidecar_snapshot":
            sidecar_photo(self.policy, body["path"])
        elif action == "export_preview" or (queried or {}).get("action") == "export_preview":
            self.export_photo(body["path"])
        elif action not in {"live_selection", "preset_list"}:
            self.photo(body["path"])
        if action == "result":
            rid = body["request_id"]
            if queried is None and rid == self.failed_context.get("request_id"):
                require(body["path"] == self.failed_context["path"], "target_mismatch", 409)
                raise self.storage_failure()
            require(queried is not None, "not_found", 404)
            job = queried
            require(body["path"] == job.get("path"), "target_mismatch", 409)
            if job["action"] in LOCAL_ACTIONS or "resolve_probe" in job:
                from .workbench import load_async, project
                ledger, _ = await load_async(self)
                self.photo(body["path"])
                require(body["path"] == ledger.jobs[rid]["path"], "target_mismatch", 409)
                return project(self, ledger, ledger.jobs[rid])
            return self.reply(job)
        rid = body.get("request_id", str(uuid4()))
        snapshot_timing_bridge.reserved(self, rid)
        prior = self.lookup_job(rid)
        if prior is not None:
            job = prior
            require(job["fingerprint"] == digest(body)
                    and (intent is None or digest(job.get("intent")) == digest(intent)),
                    "request_id_conflict", 409)
            self.healthy(job)
            return self.reply(job)
        self.healthy({**body, "request_id": rid})
        if workflow is not None and workflow["mode"] != "continue":
            # Only NEW requests: preserve uncertain outcomes from older executors.
            # Version is sealed only AFTER editing; validate its intermediate work name.
            require(not protected_name(work_name(workflow | {"mode": "work"})),
                    "protected_photo", 409)
        if action in masks.ACTIONS:
            require(masks._text(body["path"], 4096), "invalid_path")
        if action in masks.WRITE_ACTIONS:
            masks.validate_spec(action, body["params"], body["mask"])
            require(masks._text(body["expected_token"], 1024), "invalid_job")
        if action in PROBE_WRITE_ACTIONS:
            self.write_probe_references(body)
        if action in LR_OPS_ACTIONS:
            try:
                norm_ops = lr_ops.validate_ops(
                    action, body.get("ops"), allow_roots=self.settings.allow_roots
                )
            except ValueError as exc:
                code = str(exc) if str(exc) in KNOWN_ERRORS else "invalid_params"
                raise Failure(code, 403 if code == "root_required" else 400) from None
            if norm_ops or "ops" in body:
                body = {**body, "ops": norm_ops}
        baseline, changes, expires = None, {}, None
        if action in LR_OPS_TOKEN_ACTIONS:
            require(text(body["expected_token"]), "invalid_params")
            require(self.cache is not None, "stale_token", 409)
            baseline, expires = self.cache
            require(self.clock() < expires and self.clock() - self.seen <= 5
                    and baseline["instance_id"] == self.instance
                    and body["expected_token"] == baseline["expected_token"]
                    and body["path"] == baseline["path"], "stale_token", 409)
            self.writable(baseline)
        if action in WRITE_ACTIONS:
            require(text(body["expected_token"]) and isinstance(body["params"], dict)
                    and (bool(body["params"]) or workflow is not None
                         and workflow["mode"] != "continue"), "invalid_params")
            require(workflow is None or workflow["mode"] != "replay" or not body["params"],
                    "invalid_params")
            require(self.cache is not None, "stale_token", 409)
            baseline, expires = self.cache
            require(self.clock() < expires and self.clock() - self.seen <= 5
                    and baseline["instance_id"] == self.instance
                    and body["expected_token"] == baseline["expected_token"]
                    and body["path"] == baseline["path"], "stale_token", 409)
            if workflow is None or workflow["mode"] == "continue":
                self.writable(baseline, workflow)
            if action in masks.WRITE_ACTIONS:
                # Lua may already own a copy left by a failed create and reuse it.
                # Without durable proof, reject before enqueue/prepare, not after a write.
                # No arbitrary/failed virtual-copy continuation or automatic clone/retry:
                # manually verify and select the master or a confirmed owned work copy.
                require((action == "mask_create" and not baseline["is_virtual_copy"])
                        or self.mask_owned(baseline), "ownership_lost", 409)
                created = self.creation(baseline)
                master = (created["response"]["evidence"]["master"]["after"] if created
                          else baseline["settings"])
                mask_budget(baseline, action, body["mask"], body["params"], master)
            else:
                try:
                    changes = prepared_fields(body["params"], baseline["settings"])
                except ValueError:
                    raise Failure("invalid_params") from None
                curve_confirmation(body, changes)
            if workflow is not None and (changes or workflow["mode"] != "continue"):
                # A virtual source's master may differ; this is only an early forecast.
                # Lua must budget the freshly read real master before any SDK side effect.
                created = self.creation(baseline) if baseline["is_virtual_copy"] else None
                master = (created["response"]["evidence"]["master"]["after"] if created
                          else baseline["settings"])
                work_budget(baseline, workflow, changes, master)
        require(self.active is None, "busy", 409)
        job = {**body, "protocol": 1, "server_epoch": self.epoch, "request_id": rid,
               "instance_id": self.instance, "request": body, "fingerprint": digest(body),
               "state": "queued", "claimed": False, "response": None, "baseline": baseline,
               "changes": changes, "token_expires": expires,
               "deadline": monotonic() + self.wait_seconds}
        if action in masks.ACTIONS and self.mask_capabilities is not None:
            job["mask_capabilities"] = copy.deepcopy(self.mask_capabilities)
        if intent is not None:
            job["intent"] = copy.deepcopy(intent)  # Journal checksum, never a Lua envelope field.
        if inspection_entry_id is not None:
            job["inspection_entry_id"] = inspection_entry_id  # Internal journal binding only.
        if resolve_probe is not None:
            require(action == "work_snapshot" and inspection_entry_id is None
                    and (intent or {}).get("operation") == "resolve_inspect")
            job["resolve_probe"] = copy.deepcopy(resolve_probe)
        if baseline:
            job["target"] = {k: baseline[k] for k in ("catalog_id", "photo_id", "path")}
        if action in PROBE_WRITE_ACTIONS:
            job["permit"] = copy.deepcopy(permit)
            snapshot_write_probe.validate_job(job)
        if action in LIVE_READ_ACTIONS:
            self.persist(job)
        else:
            require(len(self.jobs) < MAX_JOBS, "queue_capacity", 409)
            try:
                self.store.admit()
                self.persist(job, "started")
            except OSError:
                self.poison(job)
                raise
        self.active = rid
        if action not in (
            {"sidecar_snapshot", "preset_list", "vc_list", "export_image"} | LIVE_READ_ACTIONS
        ):
            self.cache = None
        if action in {"snapshot_probe"} | PROBE_WRITE_ACTIONS | TIMING_ACTIONS:
            self.cache_request_id, self.mask_capabilities = None, None
        event = self.events[rid] = asyncio.Event()
        try:
            while not event.is_set():
                current = job if action in LIVE_READ_ACTIONS else self.jobs[rid]
                deadline = job["deadline"]
                if action in {"export_preview", "export_image", "sync_settings"}:
                    deadline = current.get("preview_deadline", deadline)
                elif action in APPLY_ACTIONS or action in LR_OPS_TOKEN_ACTIONS:
                    deadline = current.get("apply_deadline", deadline)
                elif action in masks.WRITE_ACTIONS:
                    deadline = current.get("mask_deadline", deadline)
                remaining = deadline - monotonic()
                if remaining <= 0 or await request.is_disconnected():
                    break
                try:
                    await asyncio.wait_for(event.wait(), min(remaining, 0.025))
                except TimeoutError:
                    pass
        finally:
            # Synchronous durable transition also runs during task cancellation.
            try:
                current = job if action in LIVE_READ_ACTIONS else self.jobs[rid]
                if not self.failed and current["state"] in {"queued", "claimed"}:
                    self.transition(current, "unknown" if current["claimed"] else "expired")
            except OSError:
                # persist poisoned the service; report below with this job's backup/context.
                pass
            finally:
                self.events.pop(rid, None)
                self.tick_ephemeral()
        if self.failed:
            raise self.storage_failure(current)
        return self.reply(job if action in LIVE_READ_ACTIONS else self.jobs[rid])

    def poll(self, body):
        self.tick_ephemeral()
        fields(body, {"protocol", "instance_id"}, {"ready"})
        require(type(body["protocol"]) is int and body["protocol"] == 1
                and text(body["instance_id"], 160) and type(body.get("ready", True)) is bool)
        self.healthy()
        instance = body["instance_id"]
        if self.instance is not None and instance != self.instance:
            require(self.clock() - self.seen > 5, "session_busy", 409)
            if self.active:
                pending = self.lookup_job(self.active)
                unfinished = snapshot_timing_probe.lifecycle_unfinished(
                    pending.get("response") or {}) if pending["action"] in TIMING_ACTIONS else False
                require(not unfinished,
                        "session_busy", 409)
                require(not (pending["action"] in (
                    masks.WRITE_ACTIONS | PROBE_WRITE_ACTIONS | TIMING_ACTIONS)
                             and pending["claimed"]
                             and pending["state"] not in {"done", "expired"}),
                        "session_busy", 409)
            if self.active:
                self.transition(self.lookup_job(self.active), "unknown")
            self.active, self.cache = None, None
        self.instance, self.seen = instance, self.clock()
        self.tick_ephemeral()
        if not body.get("ready", True):
            return {"protocol": 1, "server_epoch": self.epoch, "job": False}
        offered = False
        if self.active:
            job = self.lookup_job(self.active)
            if job["state"] == "queued":
                if (monotonic() >= job["deadline"] or (
                        job["action"] in (WRITE_ACTIONS | LR_OPS_TOKEN_ACTIONS)
                        and self.clock() >= job["token_expires"])):
                    self.transition(job, "expired")
                elif job["instance_id"] in {None, instance}:
                    if job["action"] in TIMING_ACTIONS:
                        offered = snapshot_timing_bridge.claim(self, job)
                        return {"protocol": 1, "server_epoch": self.epoch, "job": offered}
                    if job["action"] == "snapshot_probe":
                        self.probe_policy(job)
                    if job["action"] in PROBE_WRITE_ACTIONS:
                        snapshot_write_probe.validate_job(job)
                        current_permit = self.write_probe_policy(job)
                        require(current_permit == job["permit"],
                                "snapshot_write_probe_scope_mismatch", 409)
                        self.write_probe_references(job)
                    if job["action"] == "sidecar_snapshot":
                        sidecar_photo(self.policy, job["path"])
                    elif job["action"] == "export_preview":
                        self.export_photo(job["path"])
                    elif job["action"] not in {"live_selection", "preset_list"}:
                        self.photo(job["path"])
                    job = {**job, "state": "claimed", "claimed": True, "instance_id": instance}
                    if job["action"] in masks.WRITE_ACTIONS:
                        job["mask_deadline"] = monotonic() + MASK_CLAIM_WAIT
                    elif job["action"] in {"export_preview", "export_image", "sync_settings"}:
                        job["preview_deadline"] = monotonic() + PREVIEW_CLAIM_WAIT
                    elif job["action"] in (APPLY_ACTIONS | LR_OPS_TOKEN_ACTIONS):
                        job["apply_deadline"] = monotonic() + APPLY_CLAIM_WAIT
                    self.persist(job)  # Durable actions must fsync before delivery.
                    if monotonic() >= job["deadline"]:
                        self.transition(job, "unknown")  # Slow disk must not deliver late.
                    else:
                        keys = ENVELOPE | {"action", "path", "params", "expected_token",
                                           "target", "workflow", "mask", "ops"}
                        if job["action"] in LIVE_READ_ACTIONS:
                            keys = ENVELOPE | {"action"}
                            if job["action"] == "export_preview":
                                keys |= {"path", "max_edge"}
                        if job["action"] in LR_OPS_ACTIONS:
                            keys = ENVELOPE | {"action", "ops"}
                            if job["action"] != "preset_list":
                                keys |= {"path"}
                            if job["action"] in LR_OPS_TOKEN_ACTIONS:
                                keys |= {"expected_token"}
                        if job["action"] in PROBE_WRITE_ACTIONS:
                            keys = ENVELOPE | snapshot_write_probe.REQUEST_FIELDS | {"permit"}
                        if job["action"] in masks.ACTIONS:
                            keys -= {"target"}  # Lua binds masks to its private token baseline.
                        offered = {k: job[k] for k in keys if k in job}
        self.tick_ephemeral()
        return {"protocol": 1, "server_epoch": self.epoch, "job": offered}

    def bound(self, body, payload):
        fields(body, ENVELOPE | {payload})
        require(type(body["protocol"]) is int and body["protocol"] == 1)
        require(text(body["request_id"], 80) and REQUEST_ID.fullmatch(body["request_id"])
                and text(body["instance_id"], 160) and text(body["server_epoch"]))
        job = self.lookup_job(body["request_id"])
        require(job is not None and job["claimed"] and body["server_epoch"] == self.epoch
                and job["server_epoch"] == self.epoch
                and body["instance_id"] == self.instance == job["instance_id"],
                "session_mismatch", 409)
        self.healthy(job)
        self.seen = self.clock()
        return job

    def prepare(self, body):
        job = self.bound(body, "before")
        if job["action"] in TIMING_ACTIONS:
            return snapshot_timing_bridge.prepare(self, job, body["before"])
        require(snapshot_timing_bridge.parent_for(self.jobs, job["request_id"]) is None,
                "not_claimed", 409)
        require(self.active == job["request_id"] and job["action"] in WRITE_ACTIONS
                and job["state"] in {"claimed", "unknown"}, "not_claimed", 409)
        self.gate()
        require(self.clock() < job["token_expires"], "stale_token", 409)
        before = body["before"]
        require(digest(before) == digest(job["baseline"]), "stale_snapshot", 409)
        self.snapshot(before, job)
        workflow = job.get("workflow")
        if workflow is None or workflow["mode"] == "continue":
            self.writable(before, workflow)
        try:
            backup_path = self.store.backup(job, before)
            if "backup_path" not in job:
                job = {**job, "backup_path": backup_path}
                self.persist(job, "prepared")
        except OSError:
            self.poison(job)
            raise
        return {"ok": True, "backup_path": backup_path}

    def result(self, body):
        job = self.bound(body, "result")
        if job["action"] in TIMING_ACTIONS:
            return snapshot_timing_bridge.result(self, job, body["result"])
        require(snapshot_timing_bridge.parent_for(self.jobs, job["request_id"]) is None,
                "not_claimed", 409)
        result = body["result"]
        if job["action"] in LIVE_READ_ACTIONS:
            _live_read_result(job, result)
            if job["action"] == "export_preview" and result["ok"]:
                self.export_photo(job["path"])
        require(isinstance(result, dict))
        apply_preflight_result(job["action"], result)
        if job["action"] == "snapshot_probe":
            self.probe_policy(job, admission=False)
            snapshot_probe_result(job, result)
        if job["action"] in PROBE_WRITE_ACTIONS:
            self.probe_policy(job, admission=False)
            snapshot_write_probe.validate_job(job)
            snapshot_write_probe.validate_result_origin(job, result, self.store.load())
        if job["state"] == "done":
            require(digest(result) == digest(job["response"]), "result_conflict", 409)
            return {"ok": True}
        require(self.active == job["request_id"] and job["state"] in {"claimed", "unknown"},
                "not_claimed", 409)
        if job["action"] in ({"snapshot_probe"} | PROBE_WRITE_ACTIONS | TIMING_ACTIONS
                             | LIVE_READ_ACTIONS):
            pass  # Validated independently; never enter snapshot/token or write contracts.
        elif job["action"] == "sidecar_snapshot":
            fields(result, {"ok", "code", "may_have_written"},
                   {"photos", "primary_photo_id", "instance_id"})
            require(result["may_have_written"] is False)
        elif job["action"] in LR_OPS_ACTIONS:
            fields(result, {"ok", "code"}, {
                "may_have_written", "presets", "count", "copies", "output_path", "format",
                "bytes", "changed", "sdk_verified", "crop", "profile", "preset", "metadata",
                "mask", "wb", "tone", "reset", "transform", "upright", "panels", "hdr",
                "copy", "sync", "snapshot",
            })
        else:
            fields(result, {"ok", "code"}, {"snapshot", "changed", "source", "sdk_verified",
                   "history_verified", "preview_verified", "backup_path", "may_have_written",
                   "readback_mismatches", "evidence"} | (
                       {"mask", "capabilities", "masks"}
                       if job["action"] in masks.ACTIONS else set()))
        require(type(result["ok"]) is bool and text(result["code"], 80))
        if job["action"] in ({"snapshot_probe"} | PROBE_WRITE_ACTIONS | TIMING_ACTIONS
                             | LIVE_READ_ACTIONS):
            pass
        elif not result["ok"]:
            if job["action"] in masks.ACTIONS:
                masks.validate_error(result)
                require("backup_path" not in result
                        or result["backup_path"] == job.get("backup_path"), "invalid_result", 409)
                if "mask" in result:
                    require(job["action"] in masks.WRITE_ACTIONS
                            and result["mask"]["type"] == job["mask"].get("type", "existing")
                            and (job["action"] != "mask_update"
                                 or "correction_id" not in result["mask"]
                                 or result["mask"]["correction_id"]
                                 == job["mask"]["correction_id"]),
                            "invalid_result", 409)
            else:
                fields(result, {"ok", "code", "may_have_written"}, {"readback_mismatches"})
            require(result["code"] in WORKER_ERRORS and type(result["may_have_written"]) is bool)
            if "readback_mismatches" in result:
                job_diagnostics(job, result)
            require(job["action"] in (WRITE_ACTIONS | LR_OPS_WRITE_ACTIONS)
                    or not result["may_have_written"]
                    or job["action"] == "mask_snapshot"
                    and result["code"] in masks.REPLAY_ERRORS)
        elif job["action"] in LR_OPS_ACTIONS:
            try:
                lr_ops.validate_result(job["action"], result)
            except ValueError:
                raise Failure("invalid_result", 409) from None
            if job["action"] in LR_OPS_TOKEN_ACTIONS:
                snap = self.snapshot(result["snapshot"], job)
                job = {**job, "baseline": job["baseline"] or snap}
        elif job["action"] == "sidecar_snapshot":
            sidecar_snapshot(result, job["path"], job["instance_id"], self.policy)
        elif job["action"] in masks.ACTIONS:
            masks.validate_success(job, result)
            snap = self.snapshot(result["snapshot"], job)
            if job["action"] in masks.WRITE_ACTIONS:
                self.writable(job["baseline"])
                created = self.creation(job["baseline"])
                if snap["photo_id"] == job["baseline"]["photo_id"]:
                    require(self.mask_owned(job["baseline"]), "ownership_lost", 409)
                if snap["photo_id"] != job["baseline"]["photo_id"]:
                    require(self.creation(snap) is None, "invalid_result", 409)
                if created:
                    require(target_of(result["evidence"]["master"]) == target_of(
                        created["response"]["evidence"]["master"]), "invalid_result", 409)
            job = {**job, "baseline": job["baseline"] or snap}
        else:
            require(result["code"] == "ok")
            snap = self.snapshot(result.get("snapshot"), job)
            if job["action"] in SNAPSHOT_ACTIONS:
                fields(result, {"ok", "code", "snapshot"})
                if job["action"] == "work_snapshot":
                    require(target_of(snap) == job["target"], "target_mismatch", 409)
            elif result.get("changed") is False:
                fields(result, {"ok", "code", "snapshot", "changed"})
                baseline = job["baseline"] | {"expected_token": snap["expected_token"]}
                require((job["action"] == "apply" or job["workflow"]["mode"] == "continue")
                        and not job["changes"] and digest(snap) == digest(baseline),
                        "false_noop", 409)
            else:
                fields(result, {"ok", "code", "snapshot", "changed", "source", "sdk_verified",
                                "history_verified", "preview_verified", "backup_path"}
                       | ({"evidence"} if job["action"] == "work_apply" else set()))
                require(result["changed"] is True and result["sdk_verified"] is True
                        and result["history_verified"] is False
                        and result["preview_verified"] is False
                        and "backup_path" in job and result["backup_path"] == job["backup_path"]
                        and result["source"] == job["target"]
                        and (bool(job["changes"]) or job["action"] == "work_apply"
                             and job["workflow"]["mode"] != "continue")
                        and snap["is_virtual_copy"]
                        and snap["catalog_id"] == job["target"]["catalog_id"]
                        and (job["baseline"]["is_virtual_copy"]
                             or snap["photo_id"] != job["target"]["photo_id"]),
                        "invalid_result", 409)
                goals = {SDK_NAMES[k]: v for k, v in job["params"].items()} | job["changes"]
                require(all(sdk_value_equal(k, v, snap["settings"].get(k))
                            for k, v in goals.items()),
                        "readback_mismatch", 409)
                if CURVE_NAME in job["changes"]:
                    # A partial photo patch must preserve every non-goal setting,
                    # including unreadable/unrequested channels and opaque SDK data.
                    require(digest({k: v for k, v in snap["settings"].items() if k not in goals})
                            == digest({k: v for k, v in job["baseline"]["settings"].items()
                                       if k not in goals}), "readback_mismatch", 409)
                if job["action"] == "work_apply":
                    self.work_result(job, result)
            job = {**job, "baseline": job["baseline"] or snap}
        if (job["action"] == "snapshot_probe" and "probe" in result
                or job["action"] in PROBE_WRITE_ACTIONS and "write_probe" in result):
            status = "observed"
        elif not result["ok"]:
            status = "unknown" if result["may_have_written"] else "failed"
        elif job["action"] in (
            {"sidecar_snapshot", "mask_snapshot", "preset_list", "vc_list"} | LIVE_READ_ACTIONS
        ):
            status = "observed"
        elif result.get("changed") is False:
            status = "noop"
        else:
            status = "committed"
        if "resolve_probe" in job:
            job = {**job, "resolve_probe": job["resolve_probe"] | {"completed_at": self.clock()}}
        if job["action"] in LIVE_READ_ACTIONS:
            self.persist({**job, "state": "done", "response": result})
        else:
            self.observed[job["request_id"]] = copy.deepcopy(result)
            self.persist({**job, "state": "done", "response": result}, status)
            self.observed.pop(job["request_id"])
        self.active = None
        if event := self.events.get(job["request_id"]):
            event.set()
        if result["ok"] and job["action"] not in {
                "sidecar_snapshot", "snapshot_probe", "preset_list", "vc_list", "export_image",
        } | PROBE_WRITE_ACTIONS | LIVE_READ_ACTIONS:
            self.cache = (result["snapshot"], self.clock() + 30)
            self.cache_request_id = job["request_id"]
            self.mask_capabilities = result.get("capabilities", job.get("mask_capabilities"))
        self.tick_ephemeral()
        return {"ok": True}


async def read_body(request, port, client):
    headers = request.headers
    require(headers.getlist("host") == [f"127.0.0.1:{port}"]
            and headers.getlist("x-palantir-client") == [client]
            and "origin" not in headers and not request.scope.get("query_string")
            and not any(k.startswith("sec-fetch-") for k in headers), "forbidden", 403)
    try:
        local = request.client and ipaddress.ip_address(request.client.host).is_loopback
    except ValueError:
        local = False
    require(local and request.url.scheme == "http", "forbidden", 403)
    require(len(headers.getlist("content-type")) == 1
            and headers["content-type"].split(";", 1)[0].strip().lower() == "application/json"
            and "content-encoding" not in headers, "invalid_request", 415)
    lengths = headers.getlist("content-length")
    require(len(lengths) <= 1 and not (lengths and "transfer-encoding" in headers))
    if lengths:
        require(lengths[0].isascii() and lengths[0].isdigit())
        require(len(lengths[0]) <= 10 and int(lengths[0]) <= MAX_BODY, "payload_too_large", 413)
    data = bytearray()
    try:
        async with asyncio.timeout(10):
            async for chunk in request.stream():
                require(len(data) + len(chunk) <= MAX_BODY, "payload_too_large", 413)
                data.extend(chunk)
        require(not lengths or int(lengths[0]) == len(data))
        return decode(data)
    except (ValueError, RecursionError, TimeoutError, ClientDisconnect):
        raise Failure("invalid_request") from None


class ClaimResponse(JSONResponse):
    def __init__(self, payload, service):
        super().__init__(payload, headers={"Cache-Control": "no-store"})
        self.service, self.job = service, payload["job"]

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        except BaseException:
            job = self.service.lookup_job(self.job["request_id"])
            if job is not None and not self.service.failed and job["state"] == "claimed":
                self.service.transition(job, "unknown")
            raise


def response(payload, status=200):
    return JSONResponse(payload, status_code=status, headers={"Cache-Control": "no-store"})


def create_app(settings=None, *, state_dir=DEFAULT_STATE, port=8766, wait_seconds=3,
               clock=monotonic, snapshot_probe_catalog=None, snapshot_write_probe_allow=(),
               snapshot_timing_probe_enabled=False, allow_interactive_grant=False,
               write_endpoint=False):
    settings = copy.deepcopy(settings or Settings())
    if type(port) is not int or not 1 <= port <= 65535 or not 0 < wait_seconds <= 3:
        raise ValueError("invalid port or wait limit")

    if type(snapshot_timing_probe_enabled) is not bool:
        raise ValueError("invalid snapshot timing probe flag")
    if (not isinstance(snapshot_write_probe_allow, (tuple, list))
            or not all(isinstance(op, str) and op in snapshot_write_probe.METHODS
                       for op in snapshot_write_probe_allow)):
        raise ValueError("invalid snapshot write probe operations")
    snapshot_write_probe_allow = tuple(sorted(set(snapshot_write_probe_allow)))
    if snapshot_probe_catalog is not None:
        try:
            snapshot_probe_catalog = snapshot_probe_path(
                FilePolicy(settings), os.fspath(snapshot_probe_catalog), {".lrcat"})
        except (Failure, TypeError) as exc:
            raise ValueError("invalid snapshot probe catalog policy") from exc

    @asynccontextmanager
    async def lifespan(app):
        service = app.state.bridge = Bridge(
            settings, Path(state_dir), wait_seconds, clock,
            snapshot_probe_catalog=snapshot_probe_catalog,
            snapshot_write_probe_allow=snapshot_write_probe_allow,
            snapshot_timing_probe_enabled=snapshot_timing_probe_enabled,
            allow_interactive_grant=allow_interactive_grant,
        )
        if write_endpoint:
            write_endpoint_file(Path(state_dir), port=port, epoch=service.epoch)
        try:
            yield
        finally:
            if write_endpoint:
                cleanup_endpoint_file(Path(state_dir), epoch=service.epoch)
            await service.close()

    async def dispatch_request(request: Request):
        service = request.app.state.bridge
        operation = request.url.path.rsplit("/", 1)[-1]
        body = None
        try:
            body = await read_body(request, port, "mcp" if operation == "call" else "lightroom")
            rid = body.get("request_id")
            bound_job = service.lookup_job(rid) if isinstance(rid, str) else None
            request.state.live_read = (
                operation == "call" and isinstance(body.get("action"), str)
                and body["action"] in LIVE_READ_ACTIONS
                or operation in {"prepare", "result"} and bound_job is not None
                and bound_job["action"] in LIVE_READ_ACTIONS)
            result = (await service.call(body, request) if operation == "call"
                      else getattr(service, operation)(body))
            if operation == "poll" and result["job"]:
                return ClaimResponse(result, service)
            return response(result)
        except Failure as exc:
            details = exc.details
            # A rejected lookup says nothing about the old job's writes. Only reply(job)
            # after identity/path binding may retain a durable safe failure or expiration.
            # Before parsing succeeds, even the action is unknown: it may be result.
            if operation == "call" and (body is None or body.get("action") == "result"):
                # Only a bound D4 storage failure can prove this query did not write.
                readonly = exc.code == "storage_failed" and details.get("written") is False
                details = {**details, "written": not readonly}
            if (operation == "call" and body is not None
                    and isinstance(body.get("action"), str) and body["action"] in {
                        "sidecar_snapshot", "work_snapshot", "mask_snapshot",
                        "snapshot_probe", "preset_list", "vc_list"}):
                historical = (body["action"] == "mask_snapshot" and exc.code == "storage_failed"
                              and details.get("written") is True)
                details = {**details, "written": historical}
            if (operation == "call" and isinstance(body, dict)
                    and isinstance(body.get("action"), str)
                    and body["action"] in PROBE_WRITE_ACTIONS | TIMING_ACTIONS):
                rid = body.get("request_id")
                prior = service.lookup_job(rid) if isinstance(rid, str) else None
                # Rejected re-submission/conflict cannot assert an older claim was unwritten.
                if prior is not None and prior["claimed"]:
                    details = {**details, "written": True}
            if operation in {"prepare", "result"}:
                rid = body.get("request_id") if isinstance(body, dict) else None
                job = service.lookup_job(rid) if isinstance(rid, str) else None
                if (job is None or job["action"] in (
                    masks.WRITE_ACTIONS | LR_OPS_WRITE_ACTIONS | PROBE_WRITE_ACTIONS
                    | TIMING_ACTIONS)
                        or job["action"] == "mask_snapshot"
                        and (job.get("response") or {}).get("may_have_written") is True):
                    # Even malformed/unbound ACKs cannot prove a past write did not occur.
                    details = {**details, "written": True}
            payload, status = failure_payload(exc, details=details)
            if getattr(request.state, "live_read", False):
                payload["may_have_written"] = False
            return response(payload, status)
        except OSError:
            payload, status = failure_payload(service.storage_failure())
            if getattr(request.state, "live_read", False):
                payload["may_have_written"] = False
            return response(payload, status)

    async def handle(request: Request):
        try:
            return await dispatch_request(request)
        except Exception:
            # Also covers failures while serializing a known error, not only dispatch.
            # No raw SDK/internal exception reaches Starlette's 500 body or traceback logger.
            # Cancellation and process-control BaseExceptions must still propagate.
            return response(error("bridge_internal_error", written=not getattr(
                request.state, "live_read", False)), 500)

    async def http_error(request, exc):
        # No job lookup occurred; a routing error cannot prove an old result was unwritten.
        return response(error("method_not_allowed" if exc.status_code == 405 else "not_found",
                              written=True), exc.status_code)

    app = Starlette(routes=[Route("/bridge/" + name, handle, methods=["POST"])
                            for name in ("call", "poll", "prepare", "result")],
                    lifespan=lifespan, exception_handlers={404: http_error, 405: http_error})
    app.router.redirect_slashes = False
    return app


class BridgeClient:
    def __init__(self, settings):
        self.port = getattr(settings, "bridge_port", 8766)
        self.policy = FilePolicy(Settings(allow_roots=tuple(getattr(settings, "allow_roots", ()))))
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise ValueError("invalid bridge port")

    def mask_response(self, action, arguments, payload):
        """Client-side binding/summary checks; full write baseline lives in the bridge."""
        context = {"path", "request_id"}
        if "path" in payload:
            require(payload["path"] == arguments.get("path"))
        if "request_id" in payload:
            require(text(payload["request_id"], 80) and REQUEST_ID.fullmatch(payload["request_id"])
                    and (action == "mask_snapshot"
                         or payload["request_id"] == arguments.get("request_id")))
        if not payload["ok"]:
            require(type(payload.get("may_have_written")) is bool
                    and (action != "mask_snapshot" or payload["may_have_written"] is False
                         or payload["code"] in masks.REPLAY_ERRORS
                         or payload["code"] == "storage_failed"
                         and payload.get("durable") is False))
            fields(payload, {"ok", "code", "may_have_written"}, context | {
                "backup_path", "mask", "capabilities", "readback_mismatches",
                "durable", "observed_result"})
            if "mask" in payload or "capabilities" in payload:
                masks.validate_error({k: v for k, v in payload.items()
                                      if k not in context | {"durable", "observed_result"}})
            if "backup_path" in payload:
                require(text(payload["backup_path"]))
            if "durable" in payload:
                require(payload["durable"] is False)
            if "observed_result" in payload:
                require(payload["code"] == "storage_failed" and payload.get("durable") is False
                        and context <= payload.keys()
                        and isinstance(payload["observed_result"], dict))
                self.mask_response(action, arguments, payload["observed_result"] | {
                    k: payload[k] for k in context})
            return
        require(context <= payload.keys())
        result = {k: v for k, v in payload.items() if k not in context}
        require(isinstance(result.get("snapshot"), dict))
        snap = result["snapshot"]
        job = {"action": action, "path": arguments.get("path"),
               "instance_id": snap.get("instance_id")}
        if action == "mask_snapshot":
            masks.validate_success(job, result)
        else:
            fields(result, {"ok", "code", "snapshot", "changed", "source", "sdk_verified",
                            "history_verified", "preview_verified", "backup_path",
                            "evidence", "mask"})
            masks._wire({"result": result})
            masks._snapshot(snap, job)
            fields(result["mask"], {"correction_id", "type", "creation", "adjustment",
                                    "geometry_ready", "panel_verified", "coverage_verified"})
            mask = result["mask"]
            require(result["code"] == "ok" and result["changed"] is True
                    and result["sdk_verified"] is True and result["history_verified"] is False
                    and result["preview_verified"] is False and snap["is_virtual_copy"] is True
                    and text(result["backup_path"]) and masks._text(mask["correction_id"], 4096)
                    and mask["geometry_ready"] is True and mask["panel_verified"] is False
                    and mask["coverage_verified"] is False and mask["adjustment"] == "verified")
            found = [g for g in masks.summary(snap["settings"])
                     if g["correction_id"] == mask["correction_id"]]
            require(len(found) == 1 and found[0]["geometry_ready"])
            fields(result["source"], {"catalog_id", "photo_id", "path"})
            require(result["source"]["path"] == snap["path"]
                    and result["source"]["catalog_id"] == snap["catalog_id"])
            spec, params = arguments.get("mask"), arguments.get("params")
            masks.validate_spec(action, params, spec)
            require(mask["type"] == spec.get("type", "existing")
                    and mask["creation"] == (
                        "verified" if action == "mask_create" else "not_requested")
                    and (action != "mask_create" or mask["type"] in masks.AI_TYPES)
                    and (action != "mask_update" or mask["correction_id"] == spec["correction_id"])
                    and ("name" not in spec or found[0]["name"] == spec["name"])
                    and all(finite(found[0]["params"].get(k))
                            and abs(found[0]["params"][k] - v) <= 1e-6 for k, v in params.items()))
        try:
            self.policy.check(snap["path"], PHOTO_TYPES)
        except (ValueError, OSError):
            raise Failure("invalid_path") from None

    def probe_response(self, action, arguments, payload):
        context = {"path", "request_id"}
        fields(payload, {"ok", "code", "may_have_written"},
               context | {"probe", "durable", "observed_result"})
        for key in context & payload.keys():
            require(payload[key] == arguments.get(key), "target_mismatch", 409)
        require(payload["may_have_written"] is False)
        if "durable" in payload:
            require(payload["durable"] is False)
        if "probe" in payload or payload["ok"]:
            require(context <= payload.keys() and isinstance(payload.get("probe"), dict))
            target = arguments.get("target") if action == "snapshot_probe" else (
                payload["probe"].get("target"))
            request = {"action": "snapshot_probe", "path": payload["path"],
                       "request_id": payload["request_id"], "target": target}
            snapshot_probe_request(request)
            snapshot_probe_path(self.policy, target["catalog_id"], {".lrcat"})
            snapshot_probe_path(self.policy, target["path"], PHOTO_TYPES)
            snapshot_probe_result(request, {k: v for k, v in payload.items()
                                           if k not in context | {"durable", "observed_result"}})
        else:
            require(payload["ok"] is False and payload["code"] in KNOWN_ERRORS
                    - (PROBE_ERRORS - {"snapshot_probe_disabled"}) - APPLY_PREFLIGHT_ERRORS)
        if "observed_result" in payload:
            require(payload["code"] == "storage_failed" and payload.get("durable") is False
                    and context <= payload.keys())
            fields(payload["observed_result"], {"ok", "code", "may_have_written"}, {"probe"})
            self.probe_response(action, arguments, payload["observed_result"] | {
                k: payload[k] for k in context})

    def live_read_response(self, action, arguments, payload):
        context = {"request_id"} | ({"path"} if action == "export_preview" else set())
        key = "selection" if action == "live_selection" else "preview"
        _read_fields(payload, {"ok", "code", "may_have_written"},
                     context | {key, "durable", "observed_result"})
        if "request_id" in payload:
            _protocol(_read_text(payload["request_id"], 80)
                      and REQUEST_ID.fullmatch(payload["request_id"]))
        if "path" in payload:
            _protocol(payload["path"] == arguments.get("path"))
        if payload["ok"] is True:
            _protocol(context <= payload.keys() and "durable" not in payload
                      and "observed_result" not in payload)
        if "durable" in payload or "observed_result" in payload:
            _protocol(payload["ok"] is False and payload["code"] == "storage_failed"
                      and payload.get("durable") is False)
        job = {"action": action, **arguments}
        _live_read_result(job, {k: v for k, v in payload.items()
                               if k not in context | {"durable", "observed_result"}},
                          errors=KNOWN_ERRORS)
        if "observed_result" in payload:
            _protocol(context <= payload.keys())
            _live_read_result(job, payload["observed_result"], errors=WORKER_ERRORS)

    async def call(self, action, **kwargs) -> dict:
        if action in LIVE_READ_ACTIONS:
            try:
                _live_read_request({"action": action, **kwargs})
            except Failure as exc:
                return error(exc.code)
        try:
            apply_mutation = action in APPLY_ACTIONS or action == "workbench" and (
                kwargs.get("operation") in ("start", "edit", "version", "candidate", "replay"))
            timeout = 45 if action in masks.ACTIONS | TIMING_ACTIONS | {
                "export_preview", "export_image", "sync_settings"} else httpx.Timeout(
                15, read=20 if (apply_mutation or action in LR_OPS_TOKEN_ACTIONS) else 15)
            async with httpx.AsyncClient(
                    trust_env=False, timeout=timeout, follow_redirects=False) as client:
                async with client.stream("POST", f"http://127.0.0.1:{self.port}/bridge/call",
                                         headers={"X-Palantir-Client": "mcp",
                                                  "Accept-Encoding": "identity"},
                                         json={"action": action, **kwargs}) as result:
                    if (300 <= result.status_code < 400
                            or result.headers.get("content-encoding", "identity") != "identity"):
                        raise ValueError("invalid bridge response")
                    data = bytearray()
                    async for chunk in result.aiter_bytes():
                        if len(data) + len(chunk) > MAX_STORED:
                            raise ValueError("bridge response too large")
                        data.extend(chunk)
                    payload = decode(data, MAX_STORED, STORAGE_DEPTH)
                    if type(payload.get("ok")) is not bool or not text(payload.get("code"), 80):
                        raise ValueError("invalid bridge response")
                    if not 200 <= result.status_code < 300 and payload["ok"]:
                        raise ValueError("unsuccessful HTTP response")
                    require(payload["code"] == "ok" if payload["ok"]
                            else payload["code"] in KNOWN_ERRORS)
                    if action in LIVE_READ_ACTIONS:
                        self.live_read_response(action, kwargs, payload)
                        return payload
                    if action == "authorize_root" and payload["ok"]:
                        return payload
                    if payload["code"] == "bridge_internal_error":
                        # No response evidence is trustworthy after an internal failure.
                        return error("bridge_internal_error", written=True)
                    observed = payload.get("observed_result")
                    # Lookups lack worker-action provenance; the journal checks that binding.
                    # Direct D6/D9/read calls cannot borrow an apply-only zero-write refusal.
                    lookup = action == "result" or action == "workbench" and (
                        kwargs.get("operation") == "result")
                    refusal_action = "apply" if apply_mutation or lookup else action
                    timed = action in TIMING_ACTIONS or lookup and (
                        "timing_probe" in payload
                        or isinstance(observed, dict) and "timing_probe" in observed)
                    if not timed:
                        apply_preflight_result(refusal_action, payload,
                                               context={"path", "request_id", "backup_path"})
                        if isinstance(observed, dict):
                            apply_preflight_result(refusal_action, observed)
                    if timed:
                        snapshot_timing_probe.client_response(self, action, kwargs, payload)
                    # Result lookups have no action provenance: a shared code is not evidence.
                    if action == "snapshot_probe" or action == "result" and (
                            "probe" in payload
                            or isinstance(observed, dict) and "probe" in observed):
                        self.probe_response(action, kwargs, payload)
                    if action in PROBE_WRITE_ACTIONS or action == "result" and (
                            "write_probe" in payload
                            or isinstance(observed, dict) and "write_probe" in observed):
                        snapshot_write_probe.client_response(self, action, kwargs, payload)
                    for diagnostic in (payload, observed):
                        if isinstance(diagnostic, dict) and "readback_mismatches" in diagnostic:
                            require(apply_mutation or lookup)
                            readback_diagnostics(diagnostic, params=(
                                kwargs.get("params", {}) if apply_mutation else None))
                    if action in masks.ACTIONS:
                        self.mask_response(action, kwargs, payload)
                    if action == "work_snapshot" and not payload["ok"]:
                        require(payload.get("may_have_written") is False)
                    if action in {"work_apply", "result"} and not payload["ok"]:
                        # Bare lookups lack action provenance, but every failure must
                        # state a strict write flag; shared codes cannot identify B1.
                        require(type(payload.get("may_have_written")) is bool)
                    if action == "sidecar_snapshot":
                        require(payload.get("may_have_written") is False)
                        if payload["ok"]:
                            fields(payload, SIDECAR_KEYS | {"path", "request_id"})
                            require(payload["path"] == kwargs.get("path")
                                    and text(payload["request_id"], 80)
                                    and REQUEST_ID.fullmatch(payload["request_id"]))
                            sidecar_snapshot({k: payload[k] for k in SIDECAR_KEYS},
                                             kwargs.get("path"), payload["instance_id"],
                                             self.policy)
                        else:
                            fields(payload, {"ok", "code", "may_have_written"},
                                   {"path", "request_id", "durable", "observed_result"})
                            if "path" in payload:
                                require(payload["path"] == kwargs.get("path"))
                            if "request_id" in payload:
                                require(text(payload["request_id"], 80)
                                        and REQUEST_ID.fullmatch(payload["request_id"]))
                            if "durable" in payload:
                                require(payload["durable"] is False)
                            if "observed_result" in payload:
                                require(payload["code"] == "storage_failed"
                                        and payload.get("durable") is False
                                        and {"path", "request_id"} <= payload.keys())
                                observed = payload["observed_result"]
                                require(isinstance(observed, dict))
                                if observed.get("ok") is True:
                                    sidecar_snapshot(observed, kwargs.get("path"),
                                                     observed.get("instance_id"), self.policy)
                                else:
                                    fields(observed, {"ok", "code", "may_have_written"})
                                    require(observed["ok"] is False
                                            and observed["may_have_written"] is False
                                            and text(observed["code"], 80)
                                            and observed["code"] in WORKER_ERRORS)
                    return payload
        except httpx.TimeoutException:
            code = "bridge_timeout"
        except httpx.TransportError:
            code = "bridge_unavailable"
        except BridgeError:
            code = "bridge_protocol_error"
        except (httpx.HTTPError, ValueError, TypeError, RecursionError, Failure):
            code = ("bridge_protocol_error" if action in LIVE_READ_ACTIONS
                    else "bridge_invalid_response")
        except Exception:
            code = "bridge_internal_error"
        context = {"request_id": kwargs["request_id"]} if "request_id" in kwargs else {}
        return error(code, action not in LIVE_READ_ACTIONS and (
                     code == "bridge_internal_error"
                     or action in (WRITE_ACTIONS | LR_OPS_WRITE_ACTIONS | PROBE_WRITE_ACTIONS
                                   | TIMING_ACTIONS | {"result", "workbench"})),
                     **context)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Palantir local LR SDK bridge")
    parser.add_argument("--level", choices=list(Level), default="read")
    parser.add_argument("--allow-root", type=Path, action="append", default=[])
    parser.add_argument("--state-dir", type=Path, default=DEFAULT_STATE)
    parser.add_argument("--log-dir", type=Path, default=DEFAULT_STATE / "logs")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--port-auto", action=argparse.BooleanOptionalAction, default=True,
                        help="Fall back to an OS-assigned loopback port if --port is unavailable")
    parser.add_argument("--snapshot-probe-catalog", default=None)
    parser.add_argument("--snapshot-timing-probe", action="store_true", default=False)
    parser.add_argument("--snapshot-write-probe-allow",
                        choices=sorted(snapshot_write_probe.METHODS), action="append", default=[])
    parser.add_argument("--allow-interactive-grant", action="store_true", default=False)
    args = parser.parse_args(argv)
    try:
        settings = Settings(level=Level(args.level), allow_roots=tuple(args.allow_root),
                            log_dir=args.log_dir)
        sock, actual_port = bind_loopback_socket(args.port, allow_fallback=args.port_auto)
    except ValueError as exc:
        parser.error(str(exc))
    try:
        try:
            app = create_app(settings, state_dir=args.state_dir, port=actual_port,
                             snapshot_probe_catalog=args.snapshot_probe_catalog,
                             snapshot_write_probe_allow=args.snapshot_write_probe_allow,
                             snapshot_timing_probe_enabled=args.snapshot_timing_probe,
                             allow_interactive_grant=args.allow_interactive_grant,
                             write_endpoint=True)
        except ValueError as exc:
            parser.error(str(exc))
        config = uvicorn.Config(
            app, host="127.0.0.1", port=actual_port, proxy_headers=False,
            access_log=False, workers=1,
        )
        server = uvicorn.Server(config)
        server.run(sockets=[sock])
    finally:
        sock.close()


if __name__ == "__main__":
    # -m executes this file as __main__. Run the canonical module's entry point so
    # workbench/masks and the HTTP handlers share ONE Failure class and module state.
    from palantir_mcp.bridge import main as bridge_main

    bridge_main()
