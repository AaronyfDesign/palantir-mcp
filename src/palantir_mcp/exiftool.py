"""Fixed read-only ExifTool commands; never accept caller-supplied flags."""

import json
import os
import selectors
import subprocess
from pathlib import Path
from time import monotonic

from .curves import CURVE_NAME, CURVES, exiftool_curve
from .files import PinnedFile
from .params import CURVE_PARAMETERS, DEVELOP_NUMBER, PARAMETERS, finite

EXIF_TAGS = (
    "Make",
    "Model",
    "LensModel",
    "LensID",
    "ISO",
    "ExposureTime",
    "FNumber",
    "FocalLength",
    "FocalLengthIn35mmFormat",
    "DateTimeOriginal",
    "OffsetTimeOriginal",
    "ExposureCompensation",
    "ExposureProgram",
    "MeteringMode",
    "Flash",
    "WhiteBalance",
    "Orientation",
    "ImageWidth",
    "ImageHeight",
    "ColorSpace",
    "FileType",
    "MIMEType",
)
PREVIEW_TAGS = ("JpgFromRaw", "PreviewImage", "ThumbnailImage")
MAX_INPUT_BYTES = 512 * 1024 * 1024
# ExifTool tag names differ from the original CRS property for Temperature.
DEVELOP_TAGS = {
    "ColorTemperature" if name == "Temperature" else name: name
    for name in (
        *(parameter.xmp or parameter.name for parameter in PARAMETERS),
        "WhiteBalance", "ProcessVersion", "IncrementalTemperature", "IncrementalTint",
        *(parameter.xmp or parameter.name for parameter in CURVE_PARAMETERS), CURVE_NAME,
    )
}
# Compatibility alias for existing consumers; params owns the shared grammar.
_DEVELOP_NUMBER = DEVELOP_NUMBER


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"ExifTool JSON 含重复 key: {key}")
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    raise ValueError(f"ExifTool JSON 含非有限数字: {value}")


class ExifTool:
    def __init__(self, executable: str, timeout: float) -> None:
        self.executable = executable
        self.timeout = timeout

    def _run(
        self, flags: list[str], path: Path | None = None, *, reject_stderr: bool = False,
        pinned: PinnedFile | None = None,
    ) -> bytes:
        # Disable user Perl config, avoid shell parsing, and use absolute filenames.
        command = [self.executable, "-config", "", *flags]
        if pinned is not None:
            if path is not None:
                raise ValueError("固定文件输入不可同时使用路径")
            pinned.check(MAX_INPUT_BYTES)
            command.append("-")  # stdin only; no /dev/fd, pathname or inherited input FD.
        elif path is not None:
            command.append(str(path))
        try:
            process = subprocess.Popen(
                command,
                stdin=subprocess.PIPE if pinned is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except FileNotFoundError as exc:
            raise RuntimeError("找不到 ExifTool；请在客户端设置 --exiftool 绝对路径") from exc
        limit = 64 * 1024 * 1024 if "-b" in flags else 2 * 1024 * 1024
        output = bytearray()
        stderr_bytes = 0
        try:
            deadline = monotonic() + self.timeout
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ, "stdout")
                selector.register(process.stderr, selectors.EVENT_READ, "stderr")
                if pinned is not None:
                    # Concurrent bounded input/output avoids pipe deadlocks. Never buffer RAW.
                    chunks = pinned.chunks(MAX_INPUT_BYTES)
                    pending = memoryview(b"")
                    os.set_blocking(process.stdin.fileno(), False)
                    selector.register(process.stdin, selectors.EVENT_WRITE, "stdin")
                while selector.get_map():
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        raise RuntimeError("ExifTool 读取超时")
                    for key, _ in selector.select(remaining):
                        if key.data == "stdin":
                            if not pending:
                                pending = memoryview(next(chunks, b""))
                            if not pending:
                                selector.unregister(process.stdin)
                                process.stdin.close()
                                continue
                            try:
                                written = os.write(process.stdin.fileno(), pending[:65536])
                            except BlockingIOError:
                                continue
                            except BrokenPipeError:
                                # Do not accept a partial parse after the consumer stopped early.
                                raise ValueError("ExifTool 未完整读取授权输入") from None
                            if written <= 0:
                                raise ValueError("ExifTool 输入写入失败")
                            pending = pending[written:]
                            continue
                        chunk = os.read(key.fileobj.fileno(), 65536)
                        if not chunk:
                            selector.unregister(key.fileobj)
                        elif key.data == "stdout":
                            if len(output) + len(chunk) > limit:
                                raise ValueError("ExifTool 输出超过安全大小限制")
                            output.extend(chunk)
                        else:
                            stderr_bytes += len(chunk)
                            if stderr_bytes > 65536:
                                raise ValueError("ExifTool 错误输出过长")
            try:
                returncode = process.wait(timeout=max(0.001, deadline - monotonic()))
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError("ExifTool 读取超时") from exc
            if returncode:
                raise RuntimeError(f"ExifTool 读取失败（exit={returncode}），请检查文件")
            if reject_stderr and stderr_bytes:
                raise ValueError("ExifTool 显影读取含 stderr 诊断信息，拒绝使用结果")
            if pinned is not None:
                pinned.check(MAX_INPUT_BYTES)
            return bytes(output)
        finally:
            try:
                if process.poll() is None:
                    process.kill()
                process.wait()
            finally:
                process.stdout.close()
                process.stderr.close()
                if pinned is not None:
                    process.stdin.close()

    def metadata(self, path: Path) -> dict:
        payload = self._run(["-j", "-n", "-G1", *[f"-{tag}" for tag in EXIF_TAGS]], path)
        return self._metadata_result(payload, path)

    def metadata_fd(self, pinned: PinnedFile) -> dict:
        payload = self._run(["-j", "-n", "-G1", *[f"-{tag}" for tag in EXIF_TAGS]], pinned=pinned)
        return self._metadata_result(payload, pinned.path)

    @staticmethod
    def _metadata_result(payload: bytes, path: Path) -> dict:
        documents = json.loads(payload)
        if len(documents) != 1 or not isinstance(documents[0], dict):
            raise ValueError("ExifTool 返回了非单文件元数据")
        metadata = documents[0]
        if any(key.split(":")[-1] == "Error" for key in metadata):
            raise ValueError("ExifTool 无法解析此图像")
        # ExifTool 13.55 Exif.pm may classify NEF as NRW when IFD0 has JPEG
        # compression. Both are Nikon RAW; preserve its original reported type.
        expected_types = {"NEF", "NRW"} if path.suffix.lower() == ".nef" else {"JPEG"}
        actual_type = metadata.get("File:FileType")
        if actual_type not in expected_types:
            raise ValueError(f"图像实际文件类型 {actual_type} 与扩展名不符")
        metadata.pop("SourceFile", None)
        return {"path": str(path), "numeric": True, "metadata": metadata}

    def develop(self, path: Path) -> dict:
        r"""Read only an absolute .xmp file, never a Lightroom .lrcat or live settings.

        Return present CRS names (Temperature, not Temp/ColorTemperature), with
        no defaults or range/step filtering. Incremental WB fields remain present
        even at zero so callers can detect unsafe absolute white balance.

        Numeric fields accept finite int/float or ASCII decimal strings matching
        [+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)? in full:
        no whitespace, separators, units, NaN or Infinity. Strings are validated
        but preserved, including leading zeros/signs. WhiteBalance is nonempty
        text; ProcessVersion is nonempty opaque text or a finite JSON number.
        Curve sequences are decoded to flat numeric SDK arrays with the shared
        D31 point adapter; write-policy limits do not filter read observations.
        ToneCurveName2012 is nonempty text, never a caller-writable target.
        Only SourceFile and the explicitly requested XMP-crs tags are accepted.
        """
        if (not isinstance(path, Path) or not path.is_absolute()
                or path.suffix.lower() != ".xmp" or path.is_dir()):
            raise ValueError("ExifTool 显影读取只允许绝对 .xmp 文件路径")
        payload = self._run(
            ["-j", "-n", "-G1", *[f"-XMP-crs:{tag}" for tag in DEVELOP_TAGS]],
            path, reject_stderr=True,
        )
        try:
            documents = json.loads(
                payload.decode("utf-8"),
                object_pairs_hook=_unique_object, parse_constant=_reject_constant,
            )
        except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
            raise ValueError("ExifTool 返回了无效的显影 JSON") from exc
        if (not isinstance(documents, list) or len(documents) != 1
                or not isinstance(documents[0], dict)):
            raise ValueError("ExifTool 返回了非单文件显影参数对象")
        params = {}
        for key, value in documents[0].items():
            if key.rsplit(":", 1)[-1] in ("Error", "Warning"):
                raise ValueError("ExifTool 显影读取含 Error/Warning，拒绝使用结果")
            if key == "SourceFile":
                if not isinstance(value, str) or value != str(path):
                    raise ValueError("ExifTool SourceFile 与请求的 XMP 路径不符")
                continue
            group, separator, tag = key.partition(":")
            if group != "XMP-crs" or not separator or tag not in DEVELOP_TAGS:
                raise ValueError(f"ExifTool 返回了未请求的显影字段: {key}")
            name = DEVELOP_TAGS[tag]
            if name in CURVES:
                params[name] = exiftool_curve(value)
                continue
            if isinstance(value, str):
                if name in ("WhiteBalance", "ProcessVersion", CURVE_NAME):
                    valid = bool(value.strip())
                else:
                    valid = bool(_DEVELOP_NUMBER.fullmatch(value)) and finite(float(value))
            else:
                valid = name not in ("WhiteBalance", CURVE_NAME) and finite(value)
            if not valid:
                raise ValueError(f"ExifTool 显影字段 {name} 不是有效的有限标量")
            params[name] = value
        return params

    def preview(self, path: Path, tag: str) -> bytes:
        if tag not in PREVIEW_TAGS:
            raise ValueError("不支持的内嵌预览标签")
        payload = self._run(["-b", f"-{tag}"], path)
        if len(payload) > 64 * 1024 * 1024:
            raise ValueError("内嵌 JPEG 超过 64 MiB")
        return payload

    def preview_fd(self, pinned: PinnedFile, tag: str) -> bytes:
        if tag not in PREVIEW_TAGS:
            raise ValueError("不支持的内嵌预览标签")
        return self._run(["-b", f"-{tag}"], pinned=pinned)

    def version(self) -> str:
        return self._run(["-ver"]).decode("ascii").strip()
