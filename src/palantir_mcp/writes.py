"""Offline XMP transactions: bounded snapshots, stable flock, backups, atomic replace.

Advisory locks coordinate this server, not Lightroom or hostile local processes.
Backups are private, content-addressed, never automatically pruned or overwritten.
"""

import hashlib
import os
import re
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path
from xml.dom import Node
from xml.etree.ElementTree import ParseError

from defusedxml import minidom as SafeDOM
from defusedxml.common import DefusedXmlException

from ._compat import (
    IS_WINDOWS,
    LOCK_EX,
    LOCK_NB,
    O_DIRECTORY,
    O_NOFOLLOW,
    O_NONBLOCK,
    fchmod,
    flock,
    private_directory_info,
)
from ._compat import (
    fsync_directory as _fsync_directory,
)
from .audit import AuditLog, request_id
from .curves import CURVE_NAME, CURVES, CurveError, read_curve, scope_equal, write_curve, xmp_curve
from .files import FilePolicy
from .params import ALL_PARAMETERS, current_params, validate_targets
from .settings import Settings
from .xmp import CRS, RDF, develop_params, parse_xmp

PARAM_SOURCE = "LRDevelopAgent.lrplugin/Params.lua + XmpEdit.lua"
XMLNS = "http://www.w3.org/2000/xmlns/"
AUDITED_FIELDS = {p.xmp or p.name for p in ALL_PARAMETERS} | {"WhiteBalance", CURVE_NAME}


def receipt_fields(raw: dict) -> dict:
    """Describe a backup without making its curves pass an editing prerequisite.

    Mappable curves use SDK arrays. Unmappable values stay raw: byte restoration
    must work, while reload_scope still rejects evidence it cannot compare.
    """
    result = {}
    for name, value in raw.items():
        if name not in AUDITED_FIELDS:
            continue
        if name in CURVES:
            try:
                value = read_curve(name, value)
            except CurveError:
                pass  # Preserve the original representation, never invent a valid curve.
        result[name] = value
    return result


def revision(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def scalar(value: int | float | str | bool) -> str:
    if type(value) is bool:
        return "True" if value else "False"
    if isinstance(value, str):
        return value
    return str(int(value)) if value == int(value) else str(value)


def read_snapshot(path: Path, limit: int) -> tuple[bytes, os.stat_result]:
    fd = os.open(path, os.O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("写入/备份目标必须是无硬链接的普通文件")
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("XMP 超过允许的文件大小")
    return data, info


def merge_fields(data: bytes, fields: dict) -> bytes:
    """DOM keeps unknown namespaces (including QName values), comments and PIs.

    Attribute and simple-element scalars and strict curve rdf:Seq are supported.
    No global namespace registry is mutated, so transactions cannot corrupt prefixes.
    """
    curve_fields = {name: write_curve(value) for name, value in fields.items() if name in CURVES}
    if curve_fields:
        raw = develop_params(parse_xmp(data, Path("memory.xmp"), len(data)))["params"]
        for name in curve_fields:
            # Current points need only be losslessly readable; policy applies to targets.
            xmp_curve(name, raw.get(name))
    dom = SafeDOM.parseString(data, forbid_dtd=True, forbid_entities=True, forbid_external=True)
    try:
        descriptions = [
            node for node in dom.getElementsByTagNameNS(RDF, "Description")
            if node.parentNode.namespaceURI == RDF and node.parentNode.localName == "RDF"
            and (node.parentNode.parentNode is dom.documentElement
                 or node.parentNode is dom.documentElement)
        ]
        owners = [node for node in descriptions if (
            any(attr.namespaceURI == CRS for attr in node.attributes.values())
            or any(child.namespaceURI == CRS for child in node.childNodes)
        )]
        if not owners:
            raise ValueError("未找到可编辑的 CRS Description")
        prefixes = {attr.localName for node in dom.getElementsByTagName("*")
                    for attr in node.attributes.values() if attr.namespaceURI == XMLNS}
        prefix = "palantircrs"
        while prefix in prefixes:
            prefix += "_"
        rdf_prefix = "palantirrdf"
        while rdf_prefix in prefixes:
            rdf_prefix += "_"
        for name, value in fields.items():
            if name in curve_fields:
                child = next(c for owner in owners for c in owner.childNodes
                             if c.namespaceURI == CRS and c.localName == name)
                sequence = dom.createElementNS(RDF, f"{rdf_prefix}:Seq")
                sequence.setAttributeNS(XMLNS, f"xmlns:{rdf_prefix}", RDF)
                points = curve_fields[name]
                for index in range(0, len(points), 2):
                    item = dom.createElementNS(RDF, f"{rdf_prefix}:li")
                    item.appendChild(dom.createTextNode(
                        f"{scalar(points[index])}, {scalar(points[index + 1])}"))
                    sequence.appendChild(item)
                old = next(c for c in child.childNodes if c.nodeType == Node.ELEMENT_NODE)
                child.replaceChild(sequence, old)
                old.unlink()
                continue
            text = scalar(value)
            found = False
            for owner in owners:
                attribute = owner.getAttributeNodeNS(CRS, name)
                if attribute is not None:
                    attribute.value = text
                    found = True
                    break
                child = next((c for c in owner.childNodes
                              if c.namespaceURI == CRS and c.localName == name), None)
                if child is not None:
                    if child.attributes.length or any(c.nodeType == Node.ELEMENT_NODE
                                                      for c in child.childNodes):
                        raise ValueError(f"拒绝将复合 CRS 字段 {name} 改为标量")
                    for item in list(child.childNodes):
                        if item.nodeType in (Node.TEXT_NODE, Node.CDATA_SECTION_NODE):
                            child.removeChild(item)
                            item.unlink()
                    child.appendChild(dom.createTextNode(text))
                    found = True
                    break
            if not found:
                owner = owners[0]
                owner.setAttributeNS(XMLNS, f"xmlns:{prefix}", CRS)
                owner.setAttributeNS(CRS, f"{prefix}:{name}", text)
        # DOM emits decoded CR as a literal; XML reparsing would normalize it
        # to LF. Preserve character-reference semantics in all unknown content.
        return dom.toxml(encoding="UTF-8").replace(b"\r", b"&#13;")
    finally:
        dom.unlink()


def fsync_directory(path: Path) -> None:
    if IS_WINDOWS:
        return
    fd = os.open(path, os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW)
    try:
        _fsync_directory(fd)
    finally:
        os.close(fd)


def private_directory(path: Path) -> None:
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if IS_WINDOWS:
        if not private_directory_info(info):
            raise ValueError("备份目录必须是当前用户的真实目录")
        return
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o022):
        raise ValueError("备份目录必须是当前用户拥有且不可被其他用户写入的真实目录")


@contextmanager
def staged_file(directory: Path, data: bytes, mode: int):
    fd, name = tempfile.mkstemp(prefix=".palantir-", suffix=".tmp", dir=directory)
    path = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
        yield path
    finally:
        path.unlink(missing_ok=True)


class XmpWriter:
    def __init__(self, settings: Settings, audit: AuditLog) -> None:
        self.settings = settings
        self.policy = FilePolicy(settings)
        self.audit = audit

    def raw_params(self, data: bytes, path: Path) -> dict:
        return develop_params(parse_xmp(data, path, self.settings.max_xmp_bytes))["params"]

    def plan(self, path: Path, data: bytes, targets: dict) -> tuple[dict, dict]:
        raw = self.raw_params(data, path)
        fields = validate_targets(targets, raw)
        current = current_params(raw)
        names = {p.name: p.xmp or p.name for p in ALL_PARAMETERS}
        requested = {names[name] for name in targets}
        changes = [{"param": name,
                    "before": xmp_curve(name, raw[name]) if name in CURVES else raw.get(name),
                    "after": list(value) if name in CURVES else scalar(value),
                    "source": "request.params" if name in requested else
                              "curve_name" if name == CURVE_NAME else "white_balance_pairing"}
                   for name, value in fields.items()]
        return fields, {
            "path": str(path), "revision": revision(data),
            "current": {name: current[name] for name in targets}, "target": targets,
            "before": {row["param"]: row["before"] for row in changes},
            "after": {row["param"]: row["after"] for row in changes},
            "changes": changes, "changed": bool(fields),
            "differences": [row for row in changes if row["before"] != row["after"]],
            "parameter_source": PARAM_SOURCE,
            "source": "sidecar (not Lightroom catalog or a rendered image)",
        }

    def diff(self, value: str, targets: dict) -> dict:
        path = self.policy.sidecar(value)
        data, _ = read_snapshot(path, self.settings.max_xmp_bytes)
        return self.plan(path, data, targets)[1]

    def storage(self, path: Path) -> Path:
        # Filename directories inherit the volume's case sensitivity. Unlike a
        # hash of the path string, case aliases on macOS share the same lock.
        return path.parent / ".palantir-backups" / path.name

    @contextmanager
    def locked(self, path: Path, *, blocking: bool = True):
        directory = self.storage(path)
        private_directory(directory.parent)
        private_directory(directory)
        fd = os.open(directory / "write.lock", os.O_CREAT | os.O_RDWR | O_NOFOLLOW
                     | O_NONBLOCK, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("锁目标必须是无硬链接的普通文件")
            # Never unlink this lock: os.replace changes the sidecar's inode.
            flock(fd, LOCK_EX | (0 if blocking else LOCK_NB))
            self.policy.writable_sidecar(str(path))
            yield directory
        finally:
            os.close(fd)

    def backup(self, directory: Path, data: bytes) -> Path:
        destination = directory / f"{revision(data)}.bak"
        # Caller holds the stable per-file lock. Publish by rename rather than
        # hardlink: SIGKILL must never leave a two-link backup rejected on retry.
        if destination.exists() or destination.is_symlink():
            existing, _ = read_snapshot(destination, self.settings.max_xmp_bytes)
            if existing != data:
                raise ValueError("备份已损坏；拒绝覆盖备份或写入边车")
        else:
            with staged_file(directory, data, 0o600) as temp:
                os.rename(temp, destination)
        fsync_directory(directory)
        fsync_directory(directory.parent)
        fsync_directory(directory.parent.parent)
        return destination

    def record(self, action: str, status: str, result: dict) -> None:
        self.audit.append({
            "event": "xmp/write", "request_id": request_id.get(),
            "action": action, "level": self.settings.level.value, "status": status,
            **result,
        })

    def commit(self, action: str, path: Path, original: bytes, updated: bytes,
               info: os.stat_result, directory: Path, result: dict) -> dict:
        result = {**result, "before_revision": revision(original),
                  "after_revision": revision(updated), "backup_path": None}
        if original == updated:
            result["changed"] = False
            self.record(action, "noop", result)
            return result
        backup = self.backup(directory, original)
        result["backup_path"] = str(backup)
        # Durable write-ahead evidence before even publishing the new sidecar.
        self.record(action, "prepared", result)
        committed = False
        try:
            with staged_file(path.parent, updated, stat.S_IMODE(info.st_mode)) as temp:
                self.policy.writable_sidecar(str(path))
                latest, latest_info = read_snapshot(path, self.settings.max_xmp_bytes)
                if (latest != original or (latest_info.st_dev, latest_info.st_ino,
                                          latest_info.st_mtime_ns) !=
                        (info.st_dev, info.st_ino, info.st_mtime_ns)):
                    raise ValueError("边车已被其他写入者修改；未覆盖，请重新 diff/patch")
                os.replace(temp, path)
                committed = True
                fsync_directory(path.parent)
            self.record(action, "committed", result)
        except Exception as exc:
            # A completion-audit/fsync failure after replace must not look like
            # a clean rollback. The durable prepared record carries both hashes.
            try:
                self.record(action, "error", {**result, "committed": committed,
                                               "error_type": type(exc).__name__})
            except OSError:
                pass
            if committed:
                raise RuntimeError(
                    f"边车已原子替换，但持久化/审计确认失败；备份：{backup}"
                ) from exc
            raise
        return result

    def patch(self, value: str, targets: dict) -> dict:
        path = self.policy.writable_sidecar(value)
        with self.locked(path) as directory:
            original, info = read_snapshot(path, self.settings.max_xmp_bytes)
            fields, result = self.plan(path, original, targets)
            updated = merge_fields(original, fields) if fields else original
            after = self.raw_params(updated, path)
            before = self.raw_params(original, path)
            if ({k: v for k, v in before.items() if k not in fields}
                    != {k: v for k, v in after.items() if k not in fields}):
                raise ValueError("内存 XMP 未请求字段发生变化；未写入")
            if any(not scope_equal(name, xmp_curve(name, after.get(name)), value)
                   if name in CURVES else after.get(name) != scalar(value)
                   for name, value in fields.items()):
                raise ValueError("内存 XMP 读回校验失败；未写入")
            return self.commit("patch", path, original, updated, info, directory, result)

    def restore(self, value: str, backup_path: str) -> dict:
        path = self.policy.writable_sidecar(value)
        with self.locked(path) as directory:
            source = Path(backup_path)
            if (not source.is_absolute() or not re.fullmatch(r"[0-9a-f]{64}\.bak", source.name)
                    or not source.parent.samefile(directory)
                    or source.parent.is_symlink()):
                raise ValueError("只能恢复该边车专属目录内的显式备份路径")
            updated, _ = read_snapshot(source, self.settings.max_xmp_bytes)
            if revision(updated) != source.stem:
                raise ValueError("备份摘要校验失败；未恢复")
            after = receipt_fields(self.raw_params(updated, path))
            original, info = read_snapshot(path, self.settings.max_xmp_bytes)
            before_error = None
            try:
                before = receipt_fields(self.raw_params(original, path))
            except (ValueError, ParseError, DefusedXmlException) as exc:
                before, before_error = {}, type(exc).__name__
            result = {
                "path": str(path), "restored_from": str(source), "changed": original != updated,
                "before": before, "after": after,
                "before_parse_error": before_error,
                "parameter_source": "backup snapshot (full byte-for-byte restore)",
            }
            return self.commit("restore", path, original, updated, info, directory, result)
