"""Bounded directory inventory, not a reader of the Lightroom catalog database."""

import json
import os
import stat
from datetime import UTC, datetime
from pathlib import Path

from .files import FilePolicy
from .settings import Settings

PHOTO_SUFFIXES = {".nef", ".cr3", ".jpg", ".jpeg", ".dng", ".tif", ".tiff"}
RAW_SIDECAR_SUFFIXES = {".nef", ".cr3"}
MAX_DIRECTORY_ENTRIES = 10_000
MAX_PAGE_SIZE = 500
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
SOURCE = "directory scan (not Lightroom catalog state; no embedded metadata read)"


def timestamp(info: os.stat_result) -> dict:
    return {"mtime_ns": info.st_mtime_ns,
            "mtime": datetime.fromtimestamp(info.st_mtime, UTC).isoformat()}


class Catalog:
    def __init__(self, settings: Settings) -> None:
        self.policy = FilePolicy(settings)

    def entries(self, directory: Path) -> list[Path]:
        paths = []
        with os.scandir(directory) as entries:
            for entry in entries:
                if len(paths) >= MAX_DIRECTORY_ENTRIES:
                    raise ValueError("目录超过 10000 项；请指定更小的目录")
                paths.append(Path(entry.path))
        return sorted(paths, key=lambda p: (p.name.casefold(), p.name))

    def photo(self, value: str, entries: list[Path] | None = None) -> dict:
        path = self.policy.check(value, PHOTO_SUFFIXES)
        entries = self.entries(path.parent) if entries is None else entries
        # resolve() on case-insensitive volumes can preserve the caller's spelling.
        # Recover the actual directory entry before deriving its sidecar name.
        if not any(entry.name == path.name for entry in entries):
            aliases = [entry for entry in entries
                       if entry.name.casefold() == path.name.casefold() and entry.samefile(path)]
            if len(aliases) == 1:
                path = aliases[0]
        info = path.stat()
        raw = path.suffix.lower() in RAW_SIDECAR_SUFFIXES
        base = path.stem if raw else path.name
        candidates = []
        for candidate in entries:
            if candidate.suffix.lower() != ".xmp":
                continue
            expected = path.parent / (base + candidate.suffix)
            if candidate.stem != base and not (
                candidate.stem.casefold() == base.casefold()
                and expected.exists() and candidate.exists() and candidate.samefile(expected)
            ):
                continue
            if candidate.is_symlink():
                raise ValueError("catalog 不接受符号链接边车")
            checked = self.policy.check(str(candidate), {".xmp"})
            if not any(checked.samefile(other) for other in candidates):
                candidates.append(checked)
        if len(candidates) > 1:
            raise ValueError("存在多个大小写不同的 XMP 边车，拒绝猜测")
        sidecar = {"path": str(candidates[0] if candidates else path.parent / (base + ".xmp")),
                   "exists": bool(candidates), "mtime": None, "mtime_ns": None,
                   "relative_to_photo": "missing", "lightroom_reads_sidecar": raw}
        if candidates:
            side_info = candidates[0].stat()
            delta = side_info.st_mtime_ns - info.st_mtime_ns
            sidecar.update(timestamp(side_info))
            sidecar["relative_to_photo"] = (
                "newer" if delta > 0 else "older" if delta < 0 else "same"
            )
        return {"path": str(path), "name": path.name, "size_bytes": info.st_size,
                **timestamp(info), "sidecar": sidecar}

    def scan(self, directory: str, query: str | None = None,
             limit: int = 100, offset: int = 0) -> dict:
        if type(limit) is not int or not 1 <= limit <= MAX_PAGE_SIZE:
            raise ValueError("limit 必须为 1..500 的整数")
        if type(offset) is not int or not 0 <= offset <= MAX_DIRECTORY_ENTRIES:
            raise ValueError("offset 必须为 0..10000 的整数")
        if query is not None and (not isinstance(query, str) or not query.strip()
                                  or len(query) > 255 or "\x00" in query):
            raise ValueError("query 必须为非空文件名子串（最多 255 字符）")
        root = self.policy.directory(directory)
        entries = self.entries(root)
        photos = []
        skipped_links = 0
        for path in entries:
            if path.suffix.lower() not in PHOTO_SUFFIXES:
                continue
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode):
                skipped_links += 1
            elif stat.S_ISREG(info.st_mode):
                photos.append(path)
        matches = [p for p in photos if query is None or query.casefold() in p.name.casefold()]
        page = [self.photo(str(p), entries) for p in matches[offset:offset + limit]]
        result = {"directory": str(root), "source": SOURCE, "recursive": False,
                  "query": query, "photo_count": len(photos), "total": len(matches),
                  "offset": offset, "limit": limit, "returned": len(page),
                  "next_offset": offset + len(page) if offset + len(page) < len(matches) else None,
                  "skipped_symlinks": skipped_links, "photos": page}
        if len(json.dumps(result, ensure_ascii=False).encode("utf-8")) > MAX_RESPONSE_BYTES:
            raise ValueError("catalog 响应超过 2 MiB；请减小 limit")
        return result
