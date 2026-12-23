"""Opt-in macOS menu dispatch; never launch, activate, select photos or auto-confirm.

A pathname cannot prove Lightroom's selection through this channel. A human must
select exactly one original and confirm it. Success means dispatched, not loaded.
"""

import os
import stat
import subprocess
import sys
import tempfile
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from pathlib import Path
from threading import Lock, current_thread
from time import monotonic

from anyio import NoEventLoopError, from_thread, get_current_task

from ._compat import LOCK_EX, LOCK_NB, flock
from .audit import request_id
from .catalog import RAW_SIDECAR_SUFFIXES, Catalog
from .settings import Level
from .writes import XmpWriter, read_snapshot, revision

# Fixed source only; no user path interpolation. Probe returns before click.
APPLESCRIPT = '''on run argv
    if (count of argv) is not 1 then error "Expected probe or trigger"
    set operation to item 1 of argv
    if operation is not "probe" and operation is not "trigger" then error "Invalid operation"
    set attempted to false
    try
        tell application "System Events"
            set lrProcesses to every application process whose ¬
                bundle identifier is "com.adobe.LightroomClassicCC7"
            if (count of lrProcesses) is 0 then return "not_running"
            if (count of lrProcesses) is not 1 then return "ambiguous_process"
            if UI elements enabled is false then return "accessibility_unavailable"
            set lrProcess to item 1 of lrProcesses
            tell lrProcess
                if not (exists menu bar 1) then return "menu_unavailable"
                set isFront to frontmost
                set modalOpen to false
                repeat with w in windows
                    if (count of sheets of w) > 0 then set modalOpen to true
                    if exists attribute "AXModal" of w then
                        if value of attribute "AXModal" of w is true then set modalOpen to true
                    end if
                end repeat
                set topNames to {"修改照片设置", "修改照片", "Develop", ¬
                    "照片", "Photo", "元数据", "Metadata"}
                set groupNames to {"修改照片设置", "Develop Settings"}
                set readNames to {"从磁盘读取设置", "从文件中读取元数据", "Read Metadata from File"}
                set foundItems to {}
                set foundPaths to {}
                set groupPresent to false
                repeat with topName in topNames
                    if exists menu bar item (contents of topName) of menu bar 1 then
                        set topItem to menu bar item (contents of topName) of menu bar 1
                        if groupNames contains (contents of topName) then set groupPresent to true
                        if exists menu 1 of topItem then
                            set topMenu to menu 1 of topItem
                            repeat with readName in readNames
                                if exists menu item (contents of readName) of topMenu then
                                    set end of foundItems to ¬
                                        menu item (contents of readName) of topMenu
                                    set end of foundPaths to ¬
                                        (contents of topName) & " > " & (contents of readName)
                                end if
                            end repeat
                            repeat with groupName in groupNames
                                if exists menu item (contents of groupName) of topMenu then
                                    set groupPresent to true
                                    set groupItem to menu item (contents of groupName) of topMenu
                                    if exists menu 1 of groupItem then
                                        set subMenu to menu 1 of groupItem
                                        repeat with readName in readNames
                                            if exists menu item ¬
                                                (contents of readName) of subMenu then
                                                set end of foundItems to ¬
                                                    menu item (contents of readName) of subMenu
                                                set end of foundPaths to (contents of topName) ¬
                                                    & " > " & (contents of groupName) ¬
                                                    & " > " & (contents of readName)
                                            end if
                                        end repeat
                                    end if
                                end if
                            end repeat
                        end if
                    end if
                end repeat
                if (count of foundItems) is 0 then return "menu_unavailable"
                if (count of foundItems) is not 1 then return "ambiguous_menu"
                set targetItem to item 1 of foundItems
                set targetPath to item 1 of foundPaths
                set menuEnabled to enabled of targetItem
                if operation is "probe" then
                    return "ready" & tab & (isFront as text) & tab & (menuEnabled as text) ¬
                        & tab & (groupPresent as text) & tab & (modalOpen as text) ¬
                        & tab & targetPath
                end if
                if not isFront or not frontmost then return "not_frontmost"
                if modalOpen then return "modal_open"
                if not menuEnabled then return "menu_disabled"
                set attempted to true
                click targetItem
                return "dispatched"
            end tell
        end tell
    on error
        if attempted then return "unknown_outcome"
        return "probe_failed"
    end try
end run
'''

BLOCKED = {"not_running", "ambiguous_process", "accessibility_unavailable", "menu_unavailable",
           "ambiguous_menu", "not_frontmost", "modal_open", "menu_disabled", "probe_failed"}
WARNING = ("AppleScript 仅作用于 LR 当前选区；path 未与宿主绑定。必须人工只选该原片（非虚拟副本），"
           "避免同时操作 LR。重读可能覆盖未保存的目录编辑；菜单发送不代表完成，弹窗需人工处理。")


def checkpoint() -> None:
    """Cooperative cancellation before dispatch, also callable outside AnyIO workers."""
    try:
        from_thread.check_cancelled()
    except NoEventLoopError:
        pass


# Deliberately independent of HOME, TMPDIR, settings and audit/log directories.
# macOS /tmp is a symlink; use its fixed physical system directory instead.
_LOCK_ROOT = Path("/private/tmp" if sys.platform == "darwin" else "/tmp")
_LOCK_NAME = "menu.lock"
_OWNER = ContextVar("reread_lease_owner", default=None)
_WORKER = ContextVar("reread_lease_worker", default=None)
_LIVE_LEASES = {}


class RereadCoordinationError(RuntimeError):
    """Fail closed before a menu operation; reason is safe for MCP results."""


def _execution_identity():
    try:
        task = get_current_task().id
    except NoEventLoopError:
        task = None
    return current_thread(), task


def _inode(info):
    return info.st_dev, info.st_ino


def _check_directory(fd, name, *, parent=None, private=False):
    opened = os.fstat(fd)
    named = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if (not stat.S_ISDIR(opened.st_mode) or _inode(opened) != _inode(named)
            or (private and (opened.st_uid != os.getuid()
                             or stat.S_IMODE(opened.st_mode) != 0o700))
            or (not private and (opened.st_uid not in {0, os.getuid()}
                or (opened.st_mode & 0o022 and not (
                    opened.st_uid == 0 and opened.st_mode & stat.S_ISVTX))))):
        raise RereadCoordinationError("unsafe_reread_lock")


class _RereadLease:
    def __init__(self, stack, root, directory, fd, name):
        self.stack, self.root, self.directory, self.fd = stack, root, directory, fd
        self.name, self.pid, self.uid = name, os.getpid(), os.getuid()
        self.owner = _execution_identity()
        self.identities = tuple(_inode(os.fstat(f)) for f in (root, directory, fd))
        self.active = True
        self.dispatching = False
        self.guard = Lock()

    def _validate(self):
        if (self.pid != os.getpid() or not self.active
                or _LIVE_LEASES.get(id(self)) is not self):
            raise RereadCoordinationError("invalid_reread_lease")
        try:
            opened = tuple(os.fstat(f) for f in (self.root, self.directory, self.fd))
            named = (_LOCK_ROOT.lstat(),
                     os.stat(self.name, dir_fd=self.root, follow_symlinks=False),
                     os.stat(_LOCK_NAME, dir_fd=self.directory, follow_symlinks=False))
            if (tuple(map(_inode, opened)) != self.identities
                    or tuple(map(_inode, named)) != self.identities
                    or not stat.S_ISDIR(opened[0].st_mode)
                    or opened[0].st_uid not in {0, self.uid}
                    or (opened[0].st_mode & 0o022 and not (
                        opened[0].st_uid == 0 and opened[0].st_mode & stat.S_ISVTX))
                    or not stat.S_ISDIR(opened[1].st_mode)
                    or opened[1].st_uid != self.uid
                    or stat.S_IMODE(opened[1].st_mode) != 0o700
                    or not stat.S_ISREG(opened[2].st_mode)
                    or opened[2].st_uid != self.uid or opened[2].st_nlink != 1
                    or stat.S_IMODE(opened[2].st_mode) != 0o600):
                raise RereadCoordinationError("unsafe_reread_lock")
        except OSError as exc:
            raise RereadCoordinationError("unsafe_reread_lock") from exc

    def verify(self):
        if self.pid != os.getpid():
            raise RereadCoordinationError("invalid_reread_lease")
        # Keep close/fd reuse from racing validation in an abandoned worker.
        with self.guard:
            self._verify()

    def _verify(self):
        self._validate()
        try:
            flock(self.fd, LOCK_EX | LOCK_NB)
        except BlockingIOError as exc:
            raise RereadCoordinationError("reread_busy") from exc
        except OSError as exc:
            raise RereadCoordinationError("unsafe_reread_lock") from exc
        self._validate()  # Detect unlink/replacement racing the flock syscall, too.

    def enter_channel(self):
        # Check PID before touching a threading lock possibly inherited by fork.
        if self.pid != os.getpid():
            raise RereadCoordinationError("invalid_reread_lease")
        with self.guard:
            self._verify()
            identity = _execution_identity()
            worker = _WORKER.get()
            if (_OWNER.get() is not self or (identity != self.owner and not (
                    isinstance(worker, _WorkerPermit) and worker.lease is self and worker.active
                    and worker.identity == identity))):
                raise RereadCoordinationError("invalid_reread_lease")
            if self.dispatching:
                raise RereadCoordinationError("reread_busy")
            self.dispatching = True

    def leave_channel(self):
        with self.guard:
            self.dispatching = False
            if not self.active:
                self._close()

    def finish(self):
        if self.pid != os.getpid():
            # A fork child must never LOCK_UN the parent's shared description.
            self.stack.close()
            return
        with self.guard:
            self.active = False
            if not self.dispatching:
                self._close()

    def _close(self):
        _LIVE_LEASES.pop(id(self), None)
        # Closing (not unlinking) retains one stable inode across every process.
        self.stack.close()


@contextmanager
def reread_lease():
    """Nonblocking per-user lease for a whole D4 sync or one standalone M3 channel.

    Only its owning execution context can delegate a worker. A copied ContextVar
    alone does not authorize an unrelated task/thread, or survive lease teardown.
    """
    stack = ExitStack()
    lease = None
    try:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        root = os.open(_LOCK_ROOT, flags)
        stack.callback(os.close, root)
        _check_directory(root, _LOCK_ROOT)
        name = f"palantir-reread-{os.getuid()}"
        try:
            os.mkdir(name, 0o700, dir_fd=root)
        except FileExistsError:
            pass
        directory = os.open(name, flags, dir_fd=root)
        stack.callback(os.close, directory)
        _check_directory(directory, name, parent=root, private=True)
        fd = os.open(_LOCK_NAME, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW
                     | os.O_CLOEXEC | os.O_NONBLOCK, 0o600, dir_fd=directory)
        stack.callback(os.close, fd)
        lease = _RereadLease(stack, root, directory, fd, name)
        _LIVE_LEASES[id(lease)] = lease
        lease.verify()
    except OSError as exc:
        if lease is not None:
            _LIVE_LEASES.pop(id(lease), None)
        stack.close()
        raise RereadCoordinationError("unsafe_reread_lock") from exc
    except BaseException:
        if lease is not None:
            _LIVE_LEASES.pop(id(lease), None)
        stack.close()
        raise
    token = _OWNER.set(lease)
    try:
        yield lease
    finally:
        _OWNER.reset(token)
        lease.finish()


class _WorkerPermit:
    def __init__(self, lease):
        self.lease = lease
        self.identity = _execution_identity()
        self.active = True


def reread_worker(fn):
    """Bind one awaited worker on the lease's owner, before to_thread copies context."""
    lease = _OWNER.get()
    if (not isinstance(lease, _RereadLease) or lease.pid != os.getpid()
            or lease.owner != _execution_identity()):
        raise RereadCoordinationError("invalid_reread_lease")
    lease.verify()
    claimed = Lock()

    def execute():
        if lease.pid != os.getpid() or not claimed.acquire(blocking=False):
            raise RereadCoordinationError("invalid_reread_lease")
        lease.verify()
        permit = _WorkerPermit(lease)
        token = _WORKER.set(permit)
        try:
            return fn()
        finally:
            permit.active = False
            _WORKER.reset(token)

    return execute


@contextmanager
def _channel_lease():
    with ExitStack() as stack:
        lease = _OWNER.get()
        if lease is None:
            lease = stack.enter_context(reread_lease())
        if not isinstance(lease, _RereadLease):
            raise RereadCoordinationError("invalid_reread_lease")
        lease.enter_channel()
        stack.callback(lease.leave_channel)
        yield lease


def run_channel(dry_run: bool, timeout: float, *, deadline: float | None = None) -> dict:
    if sys.platform != "darwin":
        return {"status": "blocked", "reason": "macos_required", "syntax_valid": False}
    checkpoint()
    syntax_valid = False
    try:
        with _channel_lease() as lease, tempfile.TemporaryDirectory(
            prefix="palantir-reread-",
        ) as directory:
            compiled = Path(directory) / "reread.scpt"
            started = monotonic()
            budget = timeout if deadline is None else min(timeout, deadline - started)
            expires = started + budget
            if budget <= 0:
                return {"status": "blocked", "reason": "deadline_before_dispatch",
                        "syntax_valid": False}
            try:
                subprocess.run(["/usr/bin/osacompile", "-o", str(compiled), "-"],
                               input=APPLESCRIPT, text=True, capture_output=True,
                               check=True, timeout=budget)
            except (OSError, subprocess.SubprocessError) as exc:
                raise RuntimeError("AppleScript 编译失败；未执行宿主操作") from exc
            syntax_valid = True
            checkpoint()
            lease.verify()
            remaining = expires - monotonic()
            if remaining <= 0:
                return {"status": "blocked", "reason": "deadline_before_dispatch",
                        "syntax_valid": True}
            try:
                result = subprocess.run(
                    ["/usr/bin/osascript", str(compiled), "probe" if dry_run else "trigger"],
                    capture_output=True, text=True, check=True, timeout=remaining,
                )
            except (OSError, subprocess.SubprocessError):
                return {"status": "blocked" if dry_run else "unknown_outcome",
                        "reason": "osascript_failed_or_timed_out", "syntax_valid": True}
    except RereadCoordinationError as exc:
        return {"status": "blocked", "reason": str(exc), "syntax_valid": syntax_valid}
    fields = result.stdout.strip().split("\t")
    status = fields[0]
    if dry_run and status == "ready" and len(fields) == 6 and all(
        value in ("true", "false") for value in fields[1:5]
    ):
        front, enabled, group, modal = [value == "true" for value in fields[1:5]]
        return {"status": "ready", "syntax_valid": True, "frontmost": front,
                "menu_enabled": enabled, "develop_settings_present": group,
                "modal_open": modal, "menu_path": fields[5],
                "ready_to_trigger": front and enabled and not modal}
    if status in BLOCKED and len(fields) == 1:
        return {"status": "blocked", "reason": status, "syntax_valid": True}
    if not dry_run and fields == ["dispatched"]:
        return {"status": "dispatched", "syntax_valid": True}
    return {"status": "blocked" if dry_run else "unknown_outcome",
            "reason": "unconfirmed_channel_result", "syntax_valid": True}


class LightroomRereader:
    def __init__(self, catalog: Catalog, writer: XmpWriter) -> None:
        self.catalog, self.writer = catalog, writer
        self.settings = writer.settings

    def record(self, status: str, result: dict) -> None:
        self.writer.audit.append({"event": "catalog/reread", "action": "reread",
                                  "request_id": request_id.get(),
                                  "level": self.settings.level.value, **result, "status": status})

    def reread(self, path: str, dry_run: bool = True,
               confirmed_selected_path: str | None = None) -> dict:
        if self.settings.level == Level.READ:
            raise ValueError("reread 需要 patch/full 级别")
        if not self.settings.allow_roots:
            raise ValueError("reread 需要显式 --allow-root")
        if type(dry_run) is not bool:
            raise ValueError("dry_run 必须是布尔值")
        if dry_run and confirmed_selected_path is not None:
            raise ValueError("dry-run 不接受选区确认")
        if not dry_run and confirmed_selected_path is None:
            raise ValueError("实际重读需要人工确认只选中目标原片，并提供 confirmed_selected_path")
        checkpoint()
        photo = self.catalog.photo(path)
        if Path(photo["path"]).suffix.lower() not in RAW_SIDECAR_SUFFIXES:
            raise ValueError("reread 仅支持 NEF/CR3；LR 不保证读取 JPEG/DNG/TIFF 附加边车")
        base = {"path": photo["path"], "sidecar": photo["sidecar"], "dry_run": dry_run,
                "channel": "applescript", "selection_verified": False,
                "completed": False, "warning": WARNING}
        if dry_run:
            result = {**base, **run_channel(True, self.settings.timeout_seconds)}
            result["ready_to_trigger"] = (result.get("ready_to_trigger", False)
                                           and photo["sidecar"]["exists"])
            self.record("dry_run", result)
            return result
        selected = self.catalog.policy.check(confirmed_selected_path, RAW_SIDECAR_SUFFIXES)
        if not selected.samefile(photo["path"]):
            raise ValueError("confirmed_selected_path 与 path 不一致；未触发")
        if selected.stat().st_nlink != 1:
            raise ValueError("reread 原片不可为硬链接，避免同 inode 不同边车的选区歧义")
        if not photo["sidecar"]["exists"]:
            raise ValueError("重读需要已有 XMP 边车；未触发")
        sidecar = self.writer.policy.writable_sidecar(photo["sidecar"]["path"])
        # Do not queue a UI action behind a long M2 write: the user's selection
        # could change while waiting. Existing patch/restore retain blocking locks.
        with self.writer.locked(sidecar, blocking=False):
            checkpoint()
            data, _ = read_snapshot(sidecar, self.settings.max_xmp_bytes)
            self.writer.raw_params(data, sidecar)
            base["sidecar_revision"] = revision(data)
            self.record("prepared", base)
            try:
                checkpoint()
                result = {**base, **run_channel(False, self.settings.timeout_seconds)}
            except BaseException as exc:
                try:
                    self.record("not_dispatched", {**base, "error_type": type(exc).__name__})
                except OSError:
                    pass
                raise
            try:
                self.record(result["status"], result)
            except OSError as exc:
                raise RuntimeError(
                    "重读可能已发送，但审计确认失败；勿盲目重试，请人工核对 LR"
                ) from exc
            if result["status"] != "dispatched":
                raise RuntimeError(f"reread {result['status']}: {result.get('reason')}；"
                                   "若结果未知请人工核对 LR，勿自动重试")
            return result
