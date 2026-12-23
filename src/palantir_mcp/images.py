"""Bounded in-memory previews, histograms and deterministic image diagnostics; no RAW renderer.

Diagnostics deliberately retain encoded RGB values, including tagged non-sRGB
values, for parity with the ``miril-diag-v1.2`` wire schema. ICC is inspected
but never silently applied. Callers must enforce their FilePolicy/allow-root
policy for BOTH file arguments.
"""

import base64
import math
import stat
import warnings
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageCms, UnidentifiedImageError

from .exiftool import PREVIEW_TAGS, ExifTool
from .files import PinnedFile, open_pinned_file

MAX_PAYLOAD_BYTES = 64 * 1024 * 1024
MAX_FILE_BYTES = 512 * 1024 * 1024  # NEF container; extracted JPEG has the smaller limit.
MAX_DECODE_PIXELS = 80_000_000
MAX_DECODE_EDGE = 65535
MAX_DECODE_BYTES = 320 * 1024 * 1024
MAX_ANALYSIS_EDGE = 2048
MAX_ICC_BYTES = 1024 * 1024
RASTER_FORMATS = {
    ".jpg": "JPEG", ".jpeg": "JPEG", ".png": "PNG", ".tif": "TIFF", ".tiff": "TIFF",
    ".webp": "WEBP", ".bmp": "BMP",
}

TRANSPOSE = {
    2: Image.Transpose.FLIP_LEFT_RIGHT,
    3: Image.Transpose.ROTATE_180,
    4: Image.Transpose.FLIP_TOP_BOTTOM,
    5: Image.Transpose.TRANSPOSE,
    6: Image.Transpose.ROTATE_270,
    7: Image.Transpose.TRANSVERSE,
    8: Image.Transpose.ROTATE_90,
}


def _jpeg_pixels(
    source, size: int, fallback_orientation: int = 1, fallback_color_space=None,
    *, diagnostic_meta: dict | None = None,
) -> tuple[Image.Image, str, bytes | None]:
    """Shared JPEG safety entry; diagnostics keep native code values, not ICC-converted ones."""
    if diagnostic_meta is not None:
        clean = _diagnostic_pixels(
            source, size, diagnostic_meta, {"JPEG"}, fallback_orientation, fallback_color_space,
        )
        return clean, diagnostic_meta["color_space"], None
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(source) as original:
            if original.format != "JPEG":
                raise ValueError("缩略图源不是 JPEG")
            if original.width * original.height > 80_000_000:
                raise ValueError("JPEG 像素超过 8000 万")
            exif = original.getexif()
            orientation = exif.get(274, fallback_orientation)
            color_space = exif.get_ifd(34665).get(40961, fallback_color_space)
            profile = original.info.get("icc_profile")
            # thumbnail uses JPEG draft decoding before load; rotate the small image.
            original.thumbnail((size, size), Image.Resampling.LANCZOS)
            oriented = (
                original.transpose(TRANSPOSE[orientation]) if orientation in TRANSPOSE else original
            )
            output_profile = None
            if profile:
                srgb = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB"))
                rgb = ImageCms.profileToProfile(
                    oriented,
                    ImageCms.ImageCmsProfile(BytesIO(profile)),
                    srgb,
                    outputMode="RGB",
                )
                output_profile = srgb.tobytes()
                color_status = "sRGB (converted from embedded ICC)"
            else:
                if oriented.mode not in {"RGB", "L"}:
                    raise ValueError("没有 ICC 的非 RGB/灰度 JPEG 不支持可靠颜色转换")
                rgb = oriented.convert("RGB")
                color_status = (
                    "sRGB (EXIF)" if color_space == 1 else "unknown (no ICC; pixels unchanged)"
                )
            # New image strips EXIF/XMP/IPTC/COM. Only a valid output ICC is retained.
            clean = Image.new("RGB", rgb.size)
            clean.paste(rgb)
            return clean, color_status, output_profile


def _jpeg_thumbnail(
    source, size: int, fallback_orientation: int = 1, fallback_color_space=None
) -> tuple[bytes, tuple, str]:
    clean, color_status, profile = _jpeg_pixels(source, size, fallback_orientation,
                                               fallback_color_space)
    with clean:
        output = BytesIO()
        clean.save(output, format="JPEG", quality=85, optimize=True, icc_profile=profile)
        return output.getvalue(), clean.size, color_status


def _preview_pixels(
    path: Path, size: int, exiftool: ExifTool, *, diagnostic_meta: dict | None = None,
    pinned: PinnedFile | None = None,
):
    options = {} if diagnostic_meta is None else {"diagnostic_meta": diagnostic_meta}
    if path.suffix.lower() == ".nef":
        metadata = (exiftool.metadata(path) if pinned is None
                    else exiftool.metadata_fd(pinned))["metadata"]
        orientation = metadata.get("IFD0:Orientation", 1)
        color_space = metadata.get("ExifIFD:ColorSpace")
        for tag in PREVIEW_TAGS:
            try:
                payload = (exiftool.preview(path, tag) if pinned is None
                           else exiftool.preview_fd(pinned, tag))
                if not payload:
                    continue
                if len(payload) > MAX_PAYLOAD_BYTES:
                    raise ValueError("内嵌 JPEG 超过载荷限制")
                clean, color_status, profile = _jpeg_pixels(
                    BytesIO(payload),
                    size,
                    orientation,
                    color_space,
                    **options,
                )
                source = f"embedded:{tag}"
                break
            except (
                UnidentifiedImageError,
                OSError,
                ValueError,
                ImageCms.PyCMSError,
                Image.DecompressionBombError,
                Image.DecompressionBombWarning,
            ):
                continue
        else:
            raise ValueError("NEF 没有安全可解码的内嵌 JPEG；M1 不执行 RAW 显影")
    else:
        if diagnostic_meta is None:
            clean, color_status, profile = _jpeg_pixels(path, size)
        else:
            clean, color_status, profile = _jpeg_pixels(
                BytesIO(_bounded_payload(path) if pinned is None
                        else pinned.read(MAX_PAYLOAD_BYTES)), size, **options,
            )
        source = "original_jpeg"
    return clean, color_status, profile, source


def thumbnail(path: Path, size: int, exiftool: ExifTool) -> dict:
    clean, color_status, profile, source = _preview_pixels(path, size, exiftool)
    with clean:
        output = BytesIO()
        clean.save(output, format="JPEG", quality=85, optimize=True, icc_profile=profile)
        encoded, dimensions = output.getvalue(), clean.size
    return {
        "path": str(path),
        "mime_type": "image/jpeg",
        "base64": base64.b64encode(encoded).decode("ascii"),
        "width": dimensions[0],
        "height": dimensions[1],
        "bytes": len(encoded),
        "requested_long_edge": size,
        "upscaled": False,
        "source": source,
        "color_space": color_status,
        "xmp_applied": False,
        "warning": "原 JPEG/相机内嵌预览，不代表当前 Lightroom 或 XMP 显影效果",
    }


def histogram(path: Path, size: int, exiftool: ExifTool) -> dict:
    """Count decoded RGB pixels before JPEG re-encoding; O(size**2), no disk output.

    Luma is rounded half-up Rec.709 on the 8-bit RGB values (not linear light).
    Percentiles use the nearest-rank convention; std is population deviation.
    """
    rgb, color_status, _, source = _preview_pixels(path, size, exiftool)
    with rgb:
        width, height = rgb.size
        count = width * height
        channels = rgb.histogram()
        histograms = {name: channels[index * 256:(index + 1) * 256]
                      for index, name in enumerate(("r", "g", "b"))}
        luma = [0] * 256
        pixels = rgb.tobytes()
        for index in range(0, len(pixels), 3):
            r, g, b = pixels[index:index + 3]
            # Exact integer form avoids binary-float ties and implements half-up.
            value = (2126 * r + 7152 * g + 722 * b + 5000) // 10000
            luma[max(0, min(255, value))] += 1
        histograms["luma"] = luma
    mean = sum(value * amount for value, amount in enumerate(luma)) / count
    stats = {
        "mean": mean,
        "std": math.sqrt(sum((value - mean) ** 2 * amount
                             for value, amount in enumerate(luma)) / count),
    }
    for percentile in (1, 5, 25, 50, 75, 95, 99):
        rank = (percentile * count + 99) // 100
        cumulative = 0
        for value, amount in enumerate(luma):
            cumulative += amount
            if cumulative >= rank:
                stats[f"p{percentile}"] = value
                break
    stats.update(shadow_clip_ratio=sum(luma[:2]) / count,
                 highlight_clip_ratio=sum(luma[254:]) / count,
                 dynamic_range_p99_p1=stats["p99"] - stats["p1"])
    means = {name: sum(value * amount for value, amount in enumerate(histograms[name])) / count
             for name in ("r", "g", "b")}
    means.update(r_minus_g=means["r"] - means["g"], b_minus_g=means["b"] - means["g"])
    return {
        "path": str(path), "analyzed_width": width, "analyzed_height": height,
        "pixel_count": count, "requested_long_edge": size, "source": source,
        "color_space": color_status, "xmp_applied": False,
        "warning": "原 JPEG/相机内嵌预览，不代表当前 Lightroom 或 XMP 显影效果",
        "histograms": histograms, "luma_stats": stats, "channel_means": means,
    }


def _validate_options(size: int, include_skin: bool, include_full_hist: bool) -> None:
    if type(size) is not int or not 1 <= size <= MAX_ANALYSIS_EDGE:
        raise ValueError(f"size 必须为 1..{MAX_ANALYSIS_EDGE} 的整数")
    if type(include_skin) is not bool or type(include_full_hist) is not bool:
        raise ValueError("include_skin/include_full_hist 必须是 bool")


def _check_dimensions(width: int, height: int) -> None:
    if (type(width) is not int or type(height) is not int or min(width, height) < 1
            or max(width, height) > MAX_DECODE_EDGE or width * height > MAX_DECODE_PIXELS):
        raise ValueError("图像尺寸/像素超过安全限制")


def _checked_path(path: Path) -> Path:
    if not isinstance(path, Path) or not path.is_absolute():
        raise ValueError("需要本地绝对 Path；调用方须先校验 allow-root")
    if path.suffix.lower() not in RASTER_FORMATS and path.suffix.lower() != ".nef":
        raise ValueError("不支持此图像格式")
    path = path.resolve(strict=True)
    if path.suffix.lower() not in RASTER_FORMATS and path.suffix.lower() != ".nef":
        raise ValueError("解析后的图像格式不支持")
    info = path.stat()
    limit = MAX_FILE_BYTES if path.suffix.lower() == ".nef" else MAX_PAYLOAD_BYTES
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= limit:
        raise ValueError("图像必须是非空普通文件且不超过载荷限制")
    return path


def _bounded_payload(path: Path) -> bytes:
    with open_pinned_file(path, MAX_PAYLOAD_BYTES) as pinned:
        return pinned.read(MAX_PAYLOAD_BYTES)


def _icc_metadata(image: Image.Image) -> dict:
    profile = image.info.get("icc_profile")
    result = {"present": bool(profile), "applied": False, "policy": "preserve_encoded_values"}
    if profile:
        if len(profile) > MAX_ICC_BYTES:
            raise ValueError("ICC 超过安全大小限制")
        try:
            parsed = ImageCms.ImageCmsProfile(BytesIO(profile))
            result["description"] = ImageCms.getProfileDescription(parsed).strip()[:256]
            result["valid"] = True
        except (OSError, ValueError, ImageCms.PyCMSError):
            result["valid"] = False
            result["warning"] = "无效 ICC；仍仅诊断原始编码值，不声称颜色已校准"
    return result


def _uint16_rgb_tiff(image: Image.Image, source: BytesIO) -> Image.Image:
    """Lossless uint16 reading for a deliberately narrow TIFF subset, before quantization.

    Pillow's RGB TIFF loader drops low bytes. Decode only unsigned, chunky,
    uncompressed RGB strips here; reject tiled/planar/compressed RGB16 explicitly.
    Tags are parsed by Pillow. No private decoder or external codec dependency.
    """
    import numpy as np

    tags = image.tag_v2
    if (tags.get(259, 1) != 1 or tags.get(284, 1) != 1 or tags.get(262) != 2
            or tags.get(277) != 3 or 322 in tags or 323 in tags or tags.get(317, 1) != 1):
        raise ValueError("16-bit RGB TIFF 仅支持无压缩、chunky RGB strips")
    offsets, counts = tags.get(273, ()), tags.get(279, ())
    width, height = tags[256], tags[257]  # Pillow's .size may already be oriented.
    rows = tags.get(278, height)
    if not isinstance(rows, int) or rows <= 0:
        raise ValueError("无效 TIFF RowsPerStrip")
    strip_count = (height + rows - 1) // rows
    if len(offsets) != strip_count or len(counts) != strip_count:
        raise ValueError("无效 TIFF strip 数量")
    view = source.getbuffer()
    try:
        endian = "<u2" if bytes(view[:2]) == b"II" else ">u2"
        arr = np.empty((height, width, 3), dtype=np.uint8)
        for index, (offset, count) in enumerate(zip(offsets, counts, strict=True)):
            y = index * rows
            strip_height = min(rows, height - y)
            expected = strip_height * width * 6
            if (count != expected or offset < 8 or offset + count > len(view)):
                raise ValueError("TIFF strip 越界或长度不匹配")
            # Normalize row-wise to keep uint32 scratch memory bounded even for one huge strip.
            for row in range(strip_height):
                samples = np.frombuffer(view, dtype=endian, count=width * 3,
                                        offset=offset + row * width * 6)
                arr[y + row] = ((samples.astype(np.uint32) + 128) // 257).astype(
                    np.uint8).reshape(width, 3)
        return Image.fromarray(arr)
    finally:
        view.release()


def _diagnostic_pixels(
    source: BytesIO, size: int, meta: dict, formats: set[str],
    fallback_orientation: int = 1, fallback_color_space=None,
) -> Image.Image:
    """Bounded full decode -> orientation -> RGB8 -> LANCZOS, matching the reference.

    No JPEG draft decoding or ICC transform: both change miril-diag-v1.2 numbers.
    Grayscale PNG/TIFF uint16 and uncompressed RGB16 TIFF are normalized over
    0..65535 to 0..255. Other high-bit modes are rejected, not silently clipped.
    Transparency follows reference convert('RGB'): alpha discarded, no composite.
    """
    import numpy as np

    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(source) as original:
            if original.format not in formats:
                raise ValueError("图像实际格式与入口/扩展名不符")
            width, height = (
                (original.tag_v2[256], original.tag_v2[257])
                if original.format == "TIFF" else original.size
            )
            _check_dimensions(width, height)
            if original.format == "TIFF":
                animated = original.is_animated
            else:
                animated = getattr(original, "is_animated", False)
            if animated:
                raise ValueError("不支持多帧/动画参考图")
            original_mode = original.mode
            bit_depth = 8
            if original.format == "PNG":
                source.seek(24)  # IHDR bit depth/color type, before Pillow loses RGB16 low bytes.
                bit_depth, color_type = source.read(2)
                if bit_depth == 16 and color_type != 0:
                    raise ValueError("16-bit 多通道 PNG 不支持无损解码；请提供 RGB16 TIFF")
            elif original.format == "TIFF":
                bits = original.tag_v2.get(258, (1,))
                if isinstance(bits, int):
                    bits = (bits,)
                sample_format = original.tag_v2.get(339, (1,))
                if isinstance(sample_format, int):
                    sample_format = (sample_format,)
                if len(set(bits)) != 1 or any(value != 1 for value in sample_format):
                    raise ValueError("不支持浮点/有符号/混合位深 TIFF")
                bit_depth = bits[0]
            if bit_depth not in {1, 2, 4, 8, 16}:
                raise ValueError("不支持此源位深")
            channels = len(original.getbands())
            if width * height * max(4, channels * ((bit_depth + 7) // 8)) > MAX_DECODE_BYTES:
                raise ValueError("像素解码字节数超过限制")
            # PNG getexif() may load pixels to find a trailing eXIf chunk: bounds first.
            exif = original.getexif()
            orientation = exif.get(274, fallback_orientation)
            if type(orientation) is not int or orientation not in range(1, 9):
                raise ValueError("无效 EXIF 方向")
            exif_color = exif.get_ifd(34665).get(40961, fallback_color_space)
            icc = _icc_metadata(original)
            alpha = "A" in original.getbands() or "transparency" in original.info
            manual_tiff = original.format == "TIFF" and bit_depth == 16 and channels > 1
            if manual_tiff:
                rgb = _uint16_rgb_tiff(original, source)
            elif bit_depth == 16:
                original.load()
                samples = np.asarray(original)
                if samples.ndim != 2 or samples.dtype.kind != "u" or samples.dtype.itemsize != 2:
                    raise ValueError("解码器未保留无符号 16-bit 灰度")
                # Row-wise normalization bounds scratch memory even on large images.
                normalized = np.empty(samples.shape, dtype=np.uint8)
                for y in range(samples.shape[0]):
                    normalized[y] = ((samples[y].astype(np.uint32) + 128) // 257).astype(np.uint8)
                with Image.fromarray(normalized) as gray:
                    rgb = gray.convert("RGB")
            else:
                if original.mode not in {"1", "L", "LA", "P", "RGB", "RGBA"}:
                    raise ValueError("不支持可靠数值诊断的非 RGB/灰度模式")
                rgb = original.convert("RGB")
            # Pillow TIFF load already applies EXIF orientation and removes tag 274.
            already_oriented = (original.format == "TIFF" and not manual_tiff
                                and 274 not in original.getexif())
            if orientation in TRANSPOSE and not already_oriented:
                oriented = rgb.transpose(TRANSPOSE[orientation])
                rgb.close()
                rgb = oriented
            oriented_size = rgb.size
            rgb.thumbnail((size, size), Image.Resampling.LANCZOS)
            color_space = (
                "embedded ICC (not applied; encoded values)" if icc["present"] else
                "sRGB (EXIF)" if exif_color == 1 else
                "sRGB (PNG tag)" if "srgb" in original.info else
                "unknown (encoded values unchanged)"
            )
            meta.update({
                "format": original.format, "encoded_width": width, "encoded_height": height,
                "original_width": oriented_size[0], "original_height": oriented_size[1],
                "original_mode": original_mode, "source_bit_depth": bit_depth,
                "analysis_bit_depth": 8,
                "quantization": "uint16_full_range_round_nearest_div257" if bit_depth == 16
                                else "Pillow_RGB8",
                "numeric_domain": "encoded_RGB8_not_linear_light",
                "luma_semantics": "Rec709_float32_numpy_rint_ties_to_even",
                "percentile_method": "numpy_linear", "icc": icc, "color_space": color_space,
                "exif_orientation": orientation, "orientation_applied": orientation != 1,
                "alpha_policy": "discard_without_compositing" if alpha else "none",
                "requested_long_edge": size, "downsampled": rgb.size != oriented_size,
                "resampling": "Pillow_LANCZOS_after_full_decode_and_orientation",
                "upscaled": False, "analyzed_width": rgb.width, "analyzed_height": rgb.height,
                "analyzed_pixels": rgb.width * rgb.height,
            })
            if bit_depth == 16:
                meta["high_bit_warning"] = (
                    "先按完整 0..65535 量程映射到 RGB8；剪裁率为量化后指标，非原生 16-bit 剪裁率")
            return rgb


@dataclass(frozen=True)
class PreparedImage:
    """Bounded RGB8 snapshot, no live paths/FDs; metadata path is never reopened."""

    pixels: bytes
    width: int
    height: int
    size: int
    meta: dict


def prepare_analysis(pinned: PinnedFile, size: int, exiftool: ExifTool) -> PreparedImage:
    """Decode while the authorized descriptor is held; reusable across an async LR wait."""
    _validate_options(size, False, True)
    path = pinned.path
    ext = path.suffix.lower()
    if ext not in RASTER_FORMATS and ext != ".nef":
        raise ValueError("不支持此图像格式")
    limit = MAX_FILE_BYTES if ext == ".nef" else MAX_PAYLOAD_BYTES
    pinned.check(limit)
    meta = {
        "path": str(path), "filename": path.name, "extension": ext,
        "source_kind": "nef_embedded_preview" if ext == ".nef" else "raster",
        "rendered_by_lr": False, "xmp_applied": False if ext == ".nef" else None,
        "warning": "原 JPEG/光栅文件或相机内嵌预览，不代表当前 Lightroom 或 XMP 显影效果",
    }
    if ext in {".jpg", ".jpeg", ".nef"}:
        rgb, _, _, source = _preview_pixels(path, size, exiftool,
                                            diagnostic_meta=meta, pinned=pinned)
        meta["source"] = source
    else:
        rgb = _diagnostic_pixels(BytesIO(pinned.read(MAX_PAYLOAD_BYTES)), size, meta,
                                 {RASTER_FORMATS[ext]})
        meta["source"] = "original_raster"
    with rgb:
        pinned.check(limit)
        return PreparedImage(rgb.tobytes(), rgb.width, rgb.height, size, meta)


def _analyze_file(path: Path | PreparedImage, size: int, exiftool: ExifTool,
                  include_skin: bool, include_full_hist: bool) -> dict:
    import numpy as np

    from .diagnostics import analyze_rgb

    if isinstance(path, PreparedImage):
        prepared = path
    else:
        path = _checked_path(path)
        limit = MAX_FILE_BYTES if path.suffix.lower() == ".nef" else MAX_PAYLOAD_BYTES
        with open_pinned_file(path, limit) as pinned:
            prepared = prepare_analysis(pinned, size, exiftool)
    if prepared.size != size:
        raise ValueError("固定图像的分析尺寸与请求不符")
    arr = np.frombuffer(prepared.pixels, dtype=np.uint8).reshape(
        prepared.height, prepared.width, 3)
    return analyze_rgb(arr, dict(prepared.meta), include_skin=include_skin,
                       include_full_hist=include_full_hist)


def _with_reference(result: dict, reference: Path | PreparedImage | None,
                    size: int, exiftool: ExifTool) -> dict:
    from .diagnostics import compute_reference_delta

    if reference is not None:
        ref = _analyze_file(reference, size, exiftool, False, False)
        result["reference_delta"] = compute_reference_delta(result, ref)
        result["reference_diagnosis_summary"] = {
            key: ref[key] for key in (
                "image_meta", "tone_profile", "channel_bias", "clipping_and_meltdown",
                "hsb_order", "diagnostic_alerts",
            )
        }
    return result


def analyze(path: Path | PreparedImage, size: int, exiftool: ExifTool, *,
            include_skin: bool = False, include_full_hist: bool = True,
            reference: Path | PreparedImage | None = None) -> dict:
    """miril-diag-v1.2; optional skin/reference keys follow the original script.

    size is 1..2048; sources <=80M pixels, raster payload <=64 MiB, NEF <=512 MiB.
    Path API is retained for standalone callers (who own root authorization).
    MCP uses prepare_analysis with FilePolicy-pinned descriptors, never delayed paths.
    No writes, RAW rendering, XMP application, ICC transform or external skill access.
    Errors are exceptions (ValueError/OSError), never a fabricated partial diagnosis.
    """
    _validate_options(size, include_skin, include_full_hist)
    return _with_reference(
        _analyze_file(path, size, exiftool, include_skin, include_full_hist),
        reference, size, exiftool,
    )


def analyze_rendered_preview(preview: dict, size: int, exiftool: ExifTool, *,
                             include_skin: bool = False, include_full_hist: bool = True,
                             reference: Path | PreparedImage | None = None) -> dict:
    """Analyze caller-supplied LR JPEG/PNG bytes entirely in memory.

    rendered_by_lr is a caller assertion, NOT authenticated here. Carry its opaque
    snapshot token without claiming freshness or inferring whether XMP was applied.
    Width/height describe the encoded payload, before EXIF orientation.
    """
    import numpy as np

    from .diagnostics import analyze_rgb

    _validate_options(size, include_skin, include_full_hist)
    if not isinstance(preview, dict) or preview.get("rendered_by_lr") is not True:
        raise ValueError("预览必须明确 rendered_by_lr=true")
    _check_dimensions(preview.get("width"), preview.get("height"))
    for key in ("color_space", "snapshot_token"):
        value = preview.get(key)
        if not isinstance(value, str) or not value.strip() or len(value) > 4096:
            raise ValueError(f"无效预览 {key}")
    encoded = preview.get("base64")
    if (not isinstance(encoded, str) or not encoded
            or len(encoded) > 4 * ((MAX_PAYLOAD_BYTES + 2) // 3)):
        raise ValueError("预览 base64 载荷超过限制或为空")
    try:
        payload = base64.b64decode(encoded, validate=True)
    except (ValueError, UnicodeError) as exc:
        raise ValueError("无效预览 base64") from exc
    if len(payload) > MAX_PAYLOAD_BYTES:
        raise ValueError("预览解码载荷超过限制")
    # Header size agreement is checked BEFORE pixel decoding.
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(BytesIO(payload)) as header:
            if header.size != (preview["width"], preview["height"]):
                raise ValueError("预览声明尺寸与载荷不符")
    meta = {
        "path": None, "filename": "rendered_preview", "extension": None,
        "source_kind": "lr_rendered_preview", "source": "lr_rendered_preview",
        "rendered_by_lr": True, "render_provenance": "caller_asserted_not_authenticated",
        "snapshot_token": preview["snapshot_token"], "xmp_applied": None,
        "declared_color_space": preview["color_space"],
    }
    with _diagnostic_pixels(BytesIO(payload), size, meta, {"JPEG", "PNG"}) as rgb:
        result = analyze_rgb(np.asarray(rgb, dtype=np.uint8), meta,
                             include_skin=include_skin, include_full_hist=include_full_hist)
    return _with_reference(result, reference, size, exiftool)


MAX_POINT_SAMPLE_SIZE = 65


def _strict_unit_number(value: object, name: str) -> float:
    if type(value) not in (int, float):
        raise ValueError(f"{name} 必须为有限数字，不接受 bool/字符串")
    number = float(value)
    if not (0.0 <= number <= 1.0):
        raise ValueError(f"{name} 必须在 0..1 之间")
    return number


def validate_sample_region(region: object) -> dict:
    """Validate normalized point or box sampling region (fail-closed)."""
    if not isinstance(region, dict):
        raise ValueError("region 必须为对象")
    mode = region.get("mode")
    if mode == "point":
        allowed = {"mode", "x", "y", "sample_size"}
        extra = set(region) - allowed
        if extra:
            raise ValueError(f"point region 包含不支持字段：{sorted(extra)}")
        x = _strict_unit_number(region.get("x"), "region.x")
        y = _strict_unit_number(region.get("y"), "region.y")
        sample_size = region.get("sample_size", 5)
        if type(sample_size) is not int or not (1 <= sample_size <= MAX_POINT_SAMPLE_SIZE):
            raise ValueError(f"region.sample_size 必须为 1..{MAX_POINT_SAMPLE_SIZE} 的整数")
        return {"mode": "point", "x": x, "y": y, "sample_size": sample_size}
    if mode == "box":
        allowed = {"mode", "x1", "y1", "x2", "y2"}
        extra = set(region) - allowed
        if extra:
            raise ValueError(f"box region 包含不支持字段：{sorted(extra)}")
        x1 = _strict_unit_number(region.get("x1"), "region.x1")
        y1 = _strict_unit_number(region.get("y1"), "region.y1")
        x2 = _strict_unit_number(region.get("x2"), "region.x2")
        y2 = _strict_unit_number(region.get("y2"), "region.y2")
        if not (x1 < x2 and y1 < y2):
            raise ValueError("box region 必须满足 x1 < x2 且 y1 < y2")
        return {"mode": "box", "x1": x1, "y1": y1, "x2": x2, "y2": y2}
    raise ValueError("region.mode 仅支持 point 或 box")


def _srgb_to_lab_d65(r: float, g: float, b: float) -> dict[str, float]:
    def _lin(channel: float) -> float:
        c = max(0.0, min(1.0, channel / 255.0))
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    rl, gl, bl = _lin(r), _lin(g), _lin(b)
    x = (0.4124564 * rl + 0.3575761 * gl + 0.1804375 * bl) / 0.95047
    y = (0.2126729 * rl + 0.7151522 * gl + 0.0721750 * bl) / 1.00000
    z = (0.0193339 * rl + 0.1191920 * gl + 0.9503041 * bl) / 1.08883

    delta = 6.0 / 29.0
    cube = delta ** 3
    denom = 3.0 * (delta ** 2)

    def _f(t: float) -> float:
        return t ** (1.0 / 3.0) if t > cube else (t / denom) + (4.0 / 29.0)

    fx, fy, fz = _f(x), _f(y), _f(z)
    return {
        "L": round(116.0 * fy - 16.0, 2),
        "a": round(500.0 * (fx - fy), 2),
        "b": round(200.0 * (fy - fz), 2),
    }


def _srgb_to_hsb(r: float, g: float, b: float) -> tuple[dict[str, float], str]:
    rn = max(0.0, min(1.0, r / 255.0))
    gn = max(0.0, min(1.0, g / 255.0))
    bn = max(0.0, min(1.0, b / 255.0))
    mx = max(rn, gn, bn)
    mn = min(rn, gn, bn)
    diff = mx - mn
    if diff == 0.0:
        hue = 0.0
    elif mx == rn:
        hue = (60.0 * ((gn - bn) / diff)) % 360.0
    elif mx == gn:
        hue = (60.0 * ((bn - rn) / diff) + 120.0) % 360.0
    else:
        hue = (60.0 * ((rn - gn) / diff) + 240.0) % 360.0
    sat = (diff / mx * 100.0) if mx > 0.0 else 0.0
    bri = mx * 100.0
    if sat < 8.0 or bri < 5.0:
        sector = "neutral"
    elif hue < 15.0 or hue >= 345.0:
        sector = "red"
    elif hue < 45.0:
        sector = "orange"
    elif hue < 75.0:
        sector = "yellow"
    elif hue < 165.0:
        sector = "green"
    elif hue < 200.0:
        sector = "cyan"
    elif hue < 255.0:
        sector = "blue"
    elif hue < 295.0:
        sector = "purple"
    else:
        sector = "magenta"
    return {"H": round(hue, 2), "S": round(sat, 2), "B": round(bri, 2)}, sector


def sample_rgb_region(arr, meta: dict, region: dict) -> dict:
    """Deterministic local eyedropper / ROI pixel statistics on uint8 RGB array."""
    import numpy as np

    validated = validate_sample_region(region)
    height, width = int(arr.shape[0]), int(arr.shape[1])
    if height < 1 or width < 1:
        raise ValueError("图像尺寸无效")
    if validated["mode"] == "point":
        cx = min(width - 1, max(0, round(validated["x"] * (width - 1))))
        cy = min(height - 1, max(0, round(validated["y"] * (height - 1))))
        half = validated["sample_size"] // 2
        x_min = max(0, cx - half)
        y_min = max(0, cy - half)
        x_max = min(width, x_min + validated["sample_size"])
        y_max = min(height, y_min + validated["sample_size"])
        x_min = max(0, x_max - validated["sample_size"])
        y_min = max(0, y_max - validated["sample_size"])
    else:
        x_min = min(width - 1, max(0, int(validated["x1"] * width)))
        y_min = min(height - 1, max(0, int(validated["y1"] * height)))
        x_max = min(width, max(x_min + 1, int(round(validated["x2"] * width))))
        y_max = min(height, max(y_min + 1, int(round(validated["y2"] * height))))

    patch = arr[y_min:y_max, x_min:x_max, :].astype(np.float32)
    flat = patch.reshape(-1, 3)
    pixel_count = int(flat.shape[0])
    if pixel_count < 1:
        raise ValueError("采样区域不包含任何像素")

    r_vals, g_vals, b_vals = flat[:, 0], flat[:, 1], flat[:, 2]
    luma = 0.2126 * r_vals + 0.7152 * g_vals + 0.0722 * b_vals

    def _chan_stats(pct: float) -> dict[str, float]:
        return {
            "R": round(float(np.percentile(r_vals, pct)), 2),
            "G": round(float(np.percentile(g_vals, pct)), 2),
            "B": round(float(np.percentile(b_vals, pct)), 2),
        }

    mean_r = round(float(np.mean(r_vals)), 2)
    mean_g = round(float(np.mean(g_vals)), 2)
    mean_b = round(float(np.mean(b_vals)), 2)
    hr = min(255, max(0, round(mean_r)))
    hg = min(255, max(0, round(mean_g)))
    hb = min(255, max(0, round(mean_b)))
    hex_color = f"#{hr:02X}{hg:02X}{hb:02X}"
    hsb_mean, hue_sector = _srgb_to_hsb(mean_r, mean_g, mean_b)
    lab_mean = _srgb_to_lab_d65(mean_r, mean_g, mean_b)
    spread = round(max(mean_r, mean_g, mean_b) - min(mean_r, mean_g, mean_b), 2)

    return {
        "schema_version": "palantir-sample-region-v1",
        "image_meta": {**dict(meta), "sampled_width": width, "sampled_height": height},
        "region": {
            **validated,
            "pixel_bounds": {
                "x_min": int(x_min), "y_min": int(y_min),
                "x_max": int(x_max), "y_max": int(y_max),
                "pixel_count": pixel_count,
            },
        },
        "rgb": {
            "mean": {"R": mean_r, "G": mean_g, "B": mean_b},
            "median": _chan_stats(50),
            "p02": _chan_stats(2),
            "p98": _chan_stats(98),
            "min": {"R": int(np.min(r_vals)), "G": int(np.min(g_vals)), "B": int(np.min(b_vals))},
            "max": {"R": int(np.max(r_vals)), "G": int(np.max(g_vals)), "B": int(np.max(b_vals))},
            "hex": hex_color,
        },
        "luma_rec709": {
            "mean": round(float(np.mean(luma)), 2),
            "p02": round(float(np.percentile(luma, 2)), 2),
            "p50": round(float(np.percentile(luma, 50)), 2),
            "p98": round(float(np.percentile(luma, 98)), 2),
            "min": round(float(np.min(luma)), 2),
            "max": round(float(np.max(luma)), 2),
        },
        "hsb": {
            "mean_from_rgb": hsb_mean,
            "dominant_hue_sector": hue_sector,
        },
        "lab": {
            "mean_from_rgb": lab_mean,
        },
        "wb_neutrality": {
            "rg_ratio": round(mean_r / mean_g, 4) if mean_g > 0.0 else None,
            "bg_ratio": round(mean_b / mean_g, 4) if mean_g > 0.0 else None,
            "max_channel_spread": spread,
            "is_near_neutral": spread <= 3.0,
        },
    }


def sample_region(path: Path | PreparedImage, size: int, exiftool: ExifTool, *,
                  region: dict) -> dict:
    """Read-only local point/box RGB+Lab+HSB+Luma sampler on an authorized image."""
    import numpy as np

    _validate_options(size, False, False)
    validated = validate_sample_region(region)
    if isinstance(path, PreparedImage):
        prepared = path
    else:
        path = _checked_path(path)
        limit = MAX_FILE_BYTES if path.suffix.lower() == ".nef" else MAX_PAYLOAD_BYTES
        with open_pinned_file(path, limit) as pinned:
            prepared = prepare_analysis(pinned, size, exiftool)
    if prepared.size != size:
        raise ValueError("固定图像的分析尺寸与请求不符")
    arr = np.frombuffer(prepared.pixels, dtype=np.uint8).reshape(
        prepared.height, prepared.width, 3)
    return sample_rgb_region(arr, dict(prepared.meta), validated)


def sample_rendered_preview_region(preview: dict, size: int, exiftool: ExifTool, *,
                                   region: dict) -> dict:
    """Sample a normalized point/box on caller-supplied LR JPEG/PNG preview in memory."""
    import numpy as np

    _validate_options(size, False, False)
    validated = validate_sample_region(region)
    if not isinstance(preview, dict) or preview.get("rendered_by_lr") is not True:
        raise ValueError("预览必须明确 rendered_by_lr=true")
    _check_dimensions(preview.get("width"), preview.get("height"))
    for key in ("color_space", "snapshot_token"):
        value = preview.get(key)
        if not isinstance(value, str) or not value.strip() or len(value) > 4096:
            raise ValueError(f"无效预览 {key}")
    encoded = preview.get("base64")
    if (not isinstance(encoded, str) or not encoded
            or len(encoded) > 4 * ((MAX_PAYLOAD_BYTES + 2) // 3)):
        raise ValueError("预览 base64 载荷超过限制或为空")
    try:
        payload = base64.b64decode(encoded, validate=True)
    except (ValueError, UnicodeError) as exc:
        raise ValueError("无效预览 base64") from exc
    if len(payload) > MAX_PAYLOAD_BYTES:
        raise ValueError("预览解码载荷超过限制")
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(BytesIO(payload)) as header:
            if header.size != (preview["width"], preview["height"]):
                raise ValueError("预览声明尺寸与载荷不符")
    meta = {
        "path": None, "filename": "rendered_preview", "extension": None,
        "source_kind": "lr_rendered_preview", "source": "lr_rendered_preview",
        "rendered_by_lr": True, "render_provenance": "caller_asserted_not_authenticated",
        "snapshot_token": preview["snapshot_token"], "xmp_applied": None,
        "declared_color_space": preview["color_space"],
    }
    with _diagnostic_pixels(BytesIO(payload), size, meta, {"JPEG", "PNG"}) as rgb:
        return sample_rgb_region(np.asarray(rgb, dtype=np.uint8), meta, validated)


MAX_DUST_SPOTS = 50


def _box_mean_2d(grid, radius: int):
    import numpy as np

    h, w = grid.shape
    pad = np.pad(grid, ((radius, radius), (radius, radius)), mode="edge")
    cs = np.pad(pad, ((1, 0), (1, 0)), mode="constant").cumsum(axis=0).cumsum(axis=1)
    side = 2 * radius + 1
    sums = (
        cs[side : side + h, side : side + w]
        - cs[0:h, side : side + w]
        - cs[side : side + h, 0:w]
        + cs[0:h, 0:w]
    )
    return sums / float(side * side)


def detect_dust_rgb(
    arr,
    meta: dict,
    *,
    region: dict | None = None,
    min_contrast_drop: float = 8.0,
    max_spots: int = 25,
) -> dict:
    """Detect isolated dark sensor-dust spots on smooth bright/midtone backgrounds."""
    import math
    from collections import deque

    import numpy as np

    if type(min_contrast_drop) not in (int, float) or not (3.0 <= float(min_contrast_drop) <= 60.0):
        raise ValueError("min_contrast_drop 必须在 3.0..60.0 之间")
    if type(max_spots) is not int or not (1 <= max_spots <= MAX_DUST_SPOTS):
        raise ValueError(f"max_spots 必须为 1..{MAX_DUST_SPOTS} 的整数")
    validated_roi = None
    if region is not None:
        validated_roi = validate_sample_region(region)
        if validated_roi["mode"] != "box":
            raise ValueError("detect_dust 的 region 仅支持 box 模式")

    height, width = int(arr.shape[0]), int(arr.shape[1])
    if height < 16 or width < 16:
        raise ValueError("图像尺寸过小，无法执行污点检测")

    rgb = arr.astype(np.float32)
    luma = 0.2126 * rgb[:, :, 0] + 0.7152 * rgb[:, :, 1] + 0.0722 * rgb[:, :, 2]

    bg_radius = max(7, min(25, round(min(height, width) * 0.03)))
    bg_mean = _box_mean_2d(luma, bg_radius)
    bg_sq = _box_mean_2d(luma * luma, bg_radius)
    bg_std = np.sqrt(np.maximum(0.0, bg_sq - bg_mean * bg_mean))

    drop = bg_mean - luma
    smooth_bright = (bg_mean >= 90.0) & (bg_std <= 22.0)
    cand = smooth_bright & (drop >= float(min_contrast_drop))

    if validated_roi is not None:
        x_min = min(width - 1, max(0, int(validated_roi["x1"] * width)))
        y_min = min(height - 1, max(0, int(validated_roi["y1"] * height)))
        x_max = min(width, max(x_min + 1, int(round(validated_roi["x2"] * width))))
        y_max = min(height, max(y_min + 1, int(round(validated_roi["y2"] * height))))
        roi_mask = np.zeros((height, width), dtype=bool)
        roi_mask[y_min:y_max, x_min:x_max] = True
        cand &= roi_mask

    # Exclude 2px outer border artifacts.
    cand[:2, :] = False
    cand[-2:, :] = False
    cand[:, :2] = False
    cand[:, -2:] = False

    max_radius_px = max(12.0, min(height, width) * 0.03)
    max_area = int(math.pi * max_radius_px * max_radius_px)
    visited = np.zeros((height, width), dtype=bool)
    ys, xs = np.nonzero(cand)
    spots: list[dict] = []

    for sy, sx in zip(ys.tolist(), xs.tolist(), strict=True):
        if visited[sy, sx]:
            continue
        queue = deque([(sy, sx)])
        visited[sy, sx] = True
        pixels_y: list[int] = []
        pixels_x: list[int] = []
        while queue:
            cy, cx = queue.popleft()
            pixels_y.append(cy)
            pixels_x.append(cx)
            if len(pixels_y) > max_area + 1:
                continue
            for ny, nx in ((cy - 1, cx), (cy + 1, cx), (cy, cx - 1), (cy, cx + 1)):
                if 0 <= ny < height and 0 <= nx < width and cand[ny, nx] and not visited[ny, nx]:
                    visited[ny, nx] = True
                    queue.append((ny, nx))
        area = len(pixels_y)
        if area < 4 or area > max_area:
            continue
        min_x, max_x = min(pixels_x), max(pixels_x)
        min_y, max_y = min(pixels_y), max(pixels_y)
        bw = max_x - min_x + 1
        bh = max_y - min_y + 1
        aspect = bw / float(bh)
        fill = area / float(bw * bh)
        if not (0.45 <= aspect <= 2.2) or fill < 0.35:
            continue
        py_arr = np.array(pixels_y, dtype=np.intp)
        px_arr = np.array(pixels_x, dtype=np.intp)
        peak_drop = float(np.max(drop[py_arr, px_arr]))
        mean_bg = float(np.mean(bg_mean[py_arr, px_arr]))
        cx_f = float(np.mean(px_arr))
        cy_f = float(np.mean(py_arr))
        rad_px = max(2.0, math.sqrt(area / math.pi) * 1.45)
        rad_norm = min(0.1, max(0.001, rad_px / float(max(width, height))))
        conf = min(0.99, round(0.45 + min(0.35, peak_drop / 60.0) + min(0.19, fill * 0.25), 3))
        spots.append({
            "x": round(cx_f / float(width - 1), 4),
            "y": round(cy_f / float(height - 1), 4),
            "radius": round(rad_norm, 4),
            "radius_px": round(rad_px, 2),
            "contrast_drop": round(peak_drop, 2),
            "bg_luma": round(mean_bg, 2),
            "area_px": int(area),
            "confidence": conf,
        })

    spots.sort(key=lambda s: (s["confidence"], s["contrast_drop"]), reverse=True)
    spots = spots[:max_spots]
    return {
        "schema_version": "palantir-detect-dust-v1",
        "image_meta": {**dict(meta), "sampled_width": width, "sampled_height": height},
        "options": {
            "min_contrast_drop": float(min_contrast_drop),
            "max_spots": max_spots,
            "region": validated_roi,
        },
        "spot_count": len(spots),
        "spots": spots,
    }


def detect_dust(
    path: Path | PreparedImage,
    size: int,
    exiftool: ExifTool,
    *,
    region: dict | None = None,
    min_contrast_drop: float = 8.0,
    max_spots: int = 25,
) -> dict:
    """Read-only sensor dust spot detection on an authorized local image."""
    import numpy as np

    _validate_options(size, False, False)
    if isinstance(path, PreparedImage):
        prepared = path
    else:
        path = _checked_path(path)
        limit = MAX_FILE_BYTES if path.suffix.lower() == ".nef" else MAX_PAYLOAD_BYTES
        with open_pinned_file(path, limit) as pinned:
            prepared = prepare_analysis(pinned, size, exiftool)
    if prepared.size != size:
        raise ValueError("固定图像的分析尺寸与请求不符")
    arr = np.frombuffer(prepared.pixels, dtype=np.uint8).reshape(
        prepared.height, prepared.width, 3)
    return detect_dust_rgb(
        arr,
        dict(prepared.meta),
        region=region,
        min_contrast_drop=min_contrast_drop,
        max_spots=max_spots,
    )


def detect_dust_rendered_preview(
    preview: dict,
    size: int,
    exiftool: ExifTool,
    *,
    region: dict | None = None,
    min_contrast_drop: float = 8.0,
    max_spots: int = 25,
) -> dict:
    """Read-only sensor dust detection on caller-supplied LR preview in memory."""
    import numpy as np

    _validate_options(size, False, False)
    if not isinstance(preview, dict) or preview.get("rendered_by_lr") is not True:
        raise ValueError("预览必须明确 rendered_by_lr=true")
    _check_dimensions(preview.get("width"), preview.get("height"))
    for key in ("color_space", "snapshot_token"):
        value = preview.get(key)
        if not isinstance(value, str) or not value.strip() or len(value) > 4096:
            raise ValueError(f"无效预览 {key}")
    encoded = preview.get("base64")
    if (not isinstance(encoded, str) or not encoded
            or len(encoded) > 4 * ((MAX_PAYLOAD_BYTES + 2) // 3)):
        raise ValueError("预览 base64 载荷超过限制或为空")
    try:
        payload = base64.b64decode(encoded, validate=True)
    except (ValueError, UnicodeError) as exc:
        raise ValueError("无效预览 base64") from exc
    if len(payload) > MAX_PAYLOAD_BYTES:
        raise ValueError("预览解码载荷超过限制")
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(BytesIO(payload)) as header:
            if header.size != (preview["width"], preview["height"]):
                raise ValueError("预览声明尺寸与载荷不符")
    meta = {
        "path": None, "filename": "rendered_preview", "extension": None,
        "source_kind": "lr_rendered_preview", "source": "lr_rendered_preview",
        "rendered_by_lr": True, "render_provenance": "caller_asserted_not_authenticated",
        "snapshot_token": preview["snapshot_token"], "xmp_applied": None,
        "declared_color_space": preview["color_space"],
    }
    with _diagnostic_pixels(BytesIO(payload), size, meta, {"JPEG", "PNG"}) as rgb:
        return detect_dust_rgb(
            np.asarray(rgb, dtype=np.uint8),
            meta,
            region=region,
            min_contrast_drop=min_contrast_drop,
            max_spots=max_spots,
        )
