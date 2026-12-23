"""Small cross-platform helpers for the Windows portable test build.

POSIX keeps its original descriptor-based security checks.  Windows uses the
same validation where the runtime supports it, but cannot provide dir_fd,
O_NOFOLLOW, POSIX ownership bits or flock.  The fallback is intentionally
limited to a trusted, single-user local test bundle; it is not a replacement
for a hardened Windows ACL implementation.
"""

from __future__ import annotations

import os
import stat

IS_WINDOWS = os.name == "nt"

O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)

if IS_WINDOWS:
    import msvcrt as _msvcrt

    LOCK_SH = 1
    LOCK_EX = 2
    LOCK_NB = 4
    LOCK_UN = 8

    def flock(fd: int, operation: int) -> None:
        """Best-effort local byte lock matching the flock call sites used here."""
        if operation & LOCK_UN:
            os.lseek(fd, 0, os.SEEK_SET)
            _msvcrt.locking(fd, _msvcrt.LK_UNLCK, 1)
            return
        # LockFile/_locking permits a one-byte region beyond EOF, so empty lock
        # files and empty audit logs remain unmodified.
        os.lseek(fd, 0, os.SEEK_SET)
        mode = _msvcrt.LK_NBLCK if operation & LOCK_NB else _msvcrt.LK_LOCK
        if operation & LOCK_SH:
            mode = _msvcrt.LK_NBRLCK if operation & LOCK_NB else _msvcrt.LK_RLCK
        _msvcrt.locking(fd, mode, 1)

else:
    import fcntl as _fcntl

    LOCK_SH = _fcntl.LOCK_SH
    LOCK_EX = _fcntl.LOCK_EX
    LOCK_NB = _fcntl.LOCK_NB
    LOCK_UN = _fcntl.LOCK_UN
    def flock(fd: int, operation: int) -> None:
        _fcntl.flock(fd, operation)


def current_uid() -> int:
    return os.getuid() if hasattr(os, "getuid") else 0


def private_regular(info: os.stat_result, mode: int = 0o600) -> bool:
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        return False
    return IS_WINDOWS or (
        info.st_uid == current_uid() and stat.S_IMODE(info.st_mode) == mode
    )


def private_directory_info(info: os.stat_result) -> bool:
    if not stat.S_ISDIR(info.st_mode):
        return False
    return IS_WINDOWS or (
        info.st_uid == current_uid() and stat.S_IMODE(info.st_mode) == 0o700
    )


def pread(fd: int, size: int, offset: int) -> bytes:
    if hasattr(os, "pread"):
        return os.pread(fd, size, offset)
    os.lseek(fd, offset, os.SEEK_SET)
    return os.read(fd, size)


def fchmod(fd: int, mode: int) -> None:
    if hasattr(os, "fchmod"):
        os.fchmod(fd, mode)


def fsync_directory(fd: int) -> None:
    # Windows cannot fsync a directory handle through os.fsync.
    if not IS_WINDOWS:
        os.fsync(fd)
