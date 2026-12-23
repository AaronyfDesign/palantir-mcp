"""Local regular-file checks and RAW/RGB sidecar naming rules."""

import os
import stat
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from ._compat import (
    IS_WINDOWS,
    O_CLOEXEC,
    O_DIRECTORY,
    O_NOFOLLOW,
    O_NONBLOCK,
    pread,
)
from .settings import Level, Settings

IMAGE_SUFFIXES = {".nef", ".jpg", ".jpeg"}
ANALYSIS_SUFFIXES = IMAGE_SUFFIXES | {".png", ".tif", ".tiff", ".webp", ".bmp"}


@dataclass(frozen=True)
class PinnedFile:
    """Borrowed descriptor, valid only inside open_pinned_file's context.

    Paths are metadata only. All reads (including ExifTool stdin) use pread on this
    descriptor, never reopen a filename. Each pass is bounded by the authorized size.
    """

    path: Path
    fd: int
    info: os.stat_result
    max_bytes: int

    def check(self, limit: int) -> None:
        current = os.fstat(self.fd)
        if (not stat.S_ISREG(current.st_mode)
                or not 0 < current.st_size <= min(limit, self.max_bytes)):
            raise ValueError("图像必须是非空普通文件且不超过允许的文件大小/载荷限制")
        if (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns) != (
            self.info.st_dev, self.info.st_ino, self.info.st_size, self.info.st_mtime_ns
        ):
            raise ValueError("图像在授权读取期间被修改")

    def chunks(self, limit: int):
        self.check(limit)
        offset = 0
        while offset < self.info.st_size:
            chunk = pread(self.fd, min(65536, self.info.st_size - offset), offset)
            if not chunk:
                raise ValueError("图像在授权读取期间被截断")
            offset += len(chunk)
            yield chunk
        # Check growth without ever allocating/reading past the authorized byte budget + 1.
        if pread(self.fd, 1, offset):
            raise ValueError("图像超过授权读取载荷限制")
        self.check(limit)

    def read(self, limit: int) -> bytes:
        return b"".join(self.chunks(limit))


@contextmanager
def open_pinned_file(path: Path, max_bytes: int):
    """Open a canonical path without following symlinks at ANY component.

    The caller authorizes the canonical spelling before this call. Walking from /
    with held directory descriptors makes renames safe and symlink swaps fail closed.
    No descriptor escapes the context, including on cancellation/BaseException.
    """
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("安全读取需要规范的本地绝对文件路径")
    flags = os.O_RDONLY | O_CLOEXEC | O_NOFOLLOW
    directory = None
    fd = None
    try:
        if IS_WINDOWS:
            if path.is_symlink():
                raise ValueError("安全读取不接受符号链接")
            fd = os.open(path, flags | O_NONBLOCK)
        else:
            directory = os.open(path.anchor, flags | O_DIRECTORY)
            for component in path.parts[1:-1]:
                child = os.open(component, flags | O_DIRECTORY, dir_fd=directory)
                os.close(directory)
                directory = child
            fd = os.open(path.name or ".", flags | O_NONBLOCK, dir_fd=directory)
        pinned = PinnedFile(path, fd, os.fstat(fd), max_bytes)
        pinned.check(max_bytes)
        yield pinned
    finally:
        if fd is not None:
            os.close(fd)
        if directory is not None:
            os.close(directory)


class FilePolicy:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def resolve(self, value: str) -> Path:
        """Resolve an existing local path and enforce the shared read-root policy."""
        if not value or "\x00" in value:
            raise ValueError("需要有效的本地绝对文件路径")
        path = Path(value).expanduser()
        if not path.is_absolute():
            raise ValueError("仅接受本地绝对文件路径")
        path = path.resolve(strict=True)
        if self.settings.allow_roots and not any(
            any(parent.samefile(root) for parent in (path, *path.parents) if root.exists())
            for root in self.settings.allow_roots
        ):
            raise ValueError("文件不在客户端配置的 --allow-root 范围内")
        return path

    def directory(self, value: str) -> Path:
        path = self.resolve(value)
        if not path.is_dir():
            raise ValueError("路径不是目录")
        return path

    def check(self, value: str, suffixes: set[str]) -> Path:
        path = self.resolve(value)
        if not path.is_file():
            raise ValueError("路径不是普通文件")
        if path.suffix.lower() not in suffixes:
            raise ValueError(f"不支持此文件类型；支持：{', '.join(sorted(suffixes))}")
        return path

    def writable_sidecar(self, value: str) -> Path:
        if self.settings.level == Level.READ:
            raise ValueError("read 级不允许写入；需启动时指定 --level patch/full")
        if not self.settings.allow_roots:
            raise ValueError("需 --allow-root 指定可写目录")
        if any(part.casefold() == ".palantir-backups" for part in Path(value).parts):
            raise ValueError("备份存储不可作为写入目标")
        path = self.sidecar(value)
        if any(part.casefold() == ".palantir-backups" for part in path.parts):
            raise ValueError("备份存储不可作为写入目标")
        if path.stat().st_nlink != 1:
            raise ValueError("写入目标必须是无硬链接的普通文件")
        return path

    def image(self, value: str) -> Path:
        path = self.check(value, IMAGE_SUFFIXES)
        if path.stat().st_size > self.settings.max_image_bytes:
            raise ValueError("图像超过允许的文件大小")
        return path

    def analysis_image(self, value: str) -> Path:
        """Diagnostic-only formats; never widen the legacy image/sidecar routes."""
        path = self.check(value, ANALYSIS_SUFFIXES)
        if path.stat().st_size > self.settings.max_image_bytes:
            raise ValueError("图像超过允许的文件大小")
        return path

    def analysis_reference(self, value: str) -> Path:
        if not self.settings.allow_roots:
            raise ValueError("分析参考图需显式 --allow-root 授权本地目录")
        return self.analysis_image(value)

    @contextmanager
    def pin_analysis(self, value: str, *, reference: bool = False):
        """Authorize AND pin analysis input; legacy Path checks are not a read capability."""
        if reference and not self.settings.allow_roots:
            raise ValueError("分析参考图需显式 --allow-root 授权本地目录")
        if not isinstance(value, str) or not value or "\x00" in value:
            raise ValueError("需要有效的本地绝对文件路径")
        path = Path(value).expanduser()
        if not path.is_absolute():
            raise ValueError("仅接受本地绝对文件路径")
        path = path.resolve(strict=True)
        # Never samefile() an allowed root here: an attacker could replace that root
        # with a symlink too. Canonical spelling + nofollow traversal is the authority.
        if self.settings.allow_roots and not any(
            path.is_relative_to(root) for root in self.settings.allow_roots
        ):
            raise ValueError("文件不在客户端配置的 --allow-root 范围内")
        if path.suffix.lower() not in ANALYSIS_SUFFIXES:
            raise ValueError("不支持此分析文件类型")
        with open_pinned_file(path, self.settings.max_image_bytes) as pinned:
            yield pinned

    def sidecar(self, value: str) -> Path:
        path = self.check(value, IMAGE_SUFFIXES | {".xmp"})
        if path.suffix.lower() == ".xmp":
            return path
        # Match Sidecar.lua: JPEG keeps its extension, NEF replaces it.
        stem = path.stem if path.suffix.lower() == ".nef" else path.name
        candidates = []
        for extension in (".xmp", ".XMP"):
            candidate = path.parent / (stem + extension)
            if candidate.exists() and not any(candidate.samefile(p) for p in candidates):
                candidates.append(candidate)
        if len(candidates) > 1:
            raise ValueError("同时存在 .xmp 与 .XMP 边车，拒绝猜测")
        if not candidates:
            raise FileNotFoundError(f"未找到边车：{stem}.xmp；不读取目录内状态或嵌入 XMP")
        return self.check(str(candidates[0]), {".xmp"})
