"""Client-side privacy sanitization gate, EXIF whitelist, and Tier 0/1/2 state machine.

Enforces the local privacy boundary before any outbound data leaves the device:
- Tier 0 (local-only): blocks all outbound image/text payloads
- Tier 1 (preview + whitelisted EXIF): strips GPS/serial/owner/IPTC/XMP and caps pixels
- Tier 2 (session-scoped high-res opt-in): bounded explicit high-res allowance

Every outbound request MUST pass through this module before any transport can
serialize or transmit data.
"""

from __future__ import annotations

import base64
import binascii
import math
import re
import threading
import uuid
from dataclasses import dataclass
from enum import IntEnum
from io import BytesIO
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageCms, ImageOps

PRIVACY_SPEC_VERSION: str = "1.0.0"
CONSENT_VERSION_CURRENT: str = "v1.0"

SANITIZE_MAX_EDGE: int = 1536
SANITIZE_MIN_EDGE: int = 64
SANITIZE_MAX_QUALITY: int = 82
SANITIZE_MIN_QUALITY: int = 50
SANITIZE_MAX_BYTES: int = 800 * 1024  # 800 KiB hard ceiling

# Strictly whitelisted photographic EXIF keys allowed in outbound metadata JSON.
# Camera serial numbers, lens serials, GPS coordinates, author/copyright, software
# build paths, and original filenames are unconditionally excluded.
EXIF_WHITELIST: frozenset[str] = frozenset({
    "iso",
    "shutter_speed",
    "aperture",
    "focal_length",
    "exposure_bias",
    "white_balance_mode",
    "color_space",
    "aspect_ratio",
})

# Keys that must NEVER appear anywhere in a Tier 1 (STATS_ONLY) outbound payload.
FORBIDDEN_IMAGE_PAYLOAD_KEYS: frozenset[str] = frozenset({
    "jpeg_base64",
    "image_base64",
    "image_url",
    "reference_jpeg_base64",
    "reference_base64",
    "raw_bytes",
    "sanitized_image",
    "sanitized_reference",
})

# JPEG markers carrying metadata that MUST NOT exist in sanitized outbound JPEGs:
# APP1 (0xE1: EXIF/XMP), APP2 (0xE2: ICC_PROFILE/MPF), APP3..APP15 (0xE3..0xEF:
# IPTC/Photoshop APP13, Adobe APP14, MakerNotes, etc.), COM (0xFE: comments).
FORBIDDEN_JPEG_MARKERS: frozenset[int] = frozenset(
    list(range(0xE1, 0xF0)) + [0xFE]
)

# Error codes for fail-closed privacy gate rejections.
PRIVACY_ERROR_CODES: frozenset[str] = frozenset({
    "offline_mode_denied",
    "tier_payload_violation",
    "consent_required",
    "consent_version_outdated",
    "sanitization_gate_rejected",
    "path_leak_detected",
})

_DATA_URI_PREFIX_RE = re.compile(r"^data:image/[a-zA-Z0-9.+-]+;base64,", re.IGNORECASE)
_IMAGE_DATA_URI_RE = re.compile(r"data:image/", re.IGNORECASE)
_SAFE_EXIF_STR_RE = re.compile(r"^[A-Za-z0-9 _./:+-]{1,64}$")


class PrivacyTier(IntEnum):
    """Graduated privacy tiers aligned with SPEC-USER-PRIVACY-CONSENT-001."""

    TIER_0_OFFLINE = 0
    TIER_1_STATS_ONLY = 1
    TIER_2_VISUAL_SANITIZED = 2


_TIER_ALIASES: dict[str, PrivacyTier] = {
    "0": PrivacyTier.TIER_0_OFFLINE,
    "tier0": PrivacyTier.TIER_0_OFFLINE,
    "tier_0": PrivacyTier.TIER_0_OFFLINE,
    "offline": PrivacyTier.TIER_0_OFFLINE,
    "1": PrivacyTier.TIER_1_STATS_ONLY,
    "tier1": PrivacyTier.TIER_1_STATS_ONLY,
    "tier_1": PrivacyTier.TIER_1_STATS_ONLY,
    "stats_only": PrivacyTier.TIER_1_STATS_ONLY,
    "2": PrivacyTier.TIER_2_VISUAL_SANITIZED,
    "tier2": PrivacyTier.TIER_2_VISUAL_SANITIZED,
    "tier_2": PrivacyTier.TIER_2_VISUAL_SANITIZED,
    "visual_sanitized": PrivacyTier.TIER_2_VISUAL_SANITIZED,
}


def parse_privacy_tier(value: PrivacyTier | int | str) -> PrivacyTier:
    """Parse an integer or alias into a PrivacyTier (fail-closed on unknown values)."""
    if isinstance(value, PrivacyTier):
        return value
    if type(value) is int:
        try:
            return PrivacyTier(value)
        except ValueError as exc:
            raise PrivacyGateError("tier_payload_violation", f"无效的隐私档位: {value}") from exc
    if isinstance(value, str):
        key = value.strip().lower().replace("-", "_")
        if key in _TIER_ALIASES:
            return _TIER_ALIASES[key]
    raise PrivacyGateError("tier_payload_violation", f"无效的隐私档位: {value!r}")


class PrivacyGateError(RuntimeError):
    """Fail-closed error raised whenever an outbound request violates privacy rules."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class PrivacyPolicy:
    """Runtime privacy policy controlling the local BrainTransport gate."""

    tier: PrivacyTier = PrivacyTier.TIER_2_VISUAL_SANITIZED
    consent_accepted: bool = False
    consent_version: str | None = None
    require_tier2_consent: bool = False
    required_consent_version: str = CONSENT_VERSION_CURRENT
    max_edge: int = 1024
    jpeg_quality: int = 80
    max_bytes: int = SANITIZE_MAX_BYTES

    def validate_for_outbound(self) -> None:
        """Enforce Tier 0 block and Tier 2 consent gate before any transport runs."""
        if self.tier == PrivacyTier.TIER_0_OFFLINE:
            raise PrivacyGateError(
                "offline_mode_denied",
                "当前处于 Tier 0（纯离线）模式，已阻止所有外发模型请求。",
            )
        if self.tier == PrivacyTier.TIER_2_VISUAL_SANITIZED and self.require_tier2_consent:
            if not self.consent_accepted:
                raise PrivacyGateError(
                    "consent_required",
                    "Tier 2（脱敏视觉分析）需要先同意当前用户隐私协议，"
                    "或降级为 Tier 1（仅直方图与白名单 EXIF）。",
                )
            if self.consent_version != self.required_consent_version:
                raise PrivacyGateError(
                    "consent_version_outdated",
                    f"已签署的隐私协议版本（{self.consent_version!r}）与当前要求版本"
                    f"（{self.required_consent_version!r}）不一致，需要重新确认。",
                )

    def effective_max_edge(self) -> int:
        if type(self.max_edge) is not int or self.max_edge < SANITIZE_MIN_EDGE:
            return SANITIZE_MIN_EDGE
        return min(self.max_edge, SANITIZE_MAX_EDGE)

    def effective_quality(self) -> int:
        if type(self.jpeg_quality) is not int or self.jpeg_quality < SANITIZE_MIN_QUALITY:
            return SANITIZE_MIN_QUALITY
        return min(self.jpeg_quality, SANITIZE_MAX_QUALITY)

    def effective_max_bytes(self) -> int:
        if type(self.max_bytes) is not int or self.max_bytes <= 0:
            return SANITIZE_MAX_BYTES
        return min(self.max_bytes, SANITIZE_MAX_BYTES)

    def headers(self) -> dict[str, str]:
        """Build standard privacy governance HTTP/WSS headers."""
        hdrs = {
            "X-Palantir-Privacy-Tier": f"tier{int(self.tier)}",
            "X-Palantir-Privacy-Spec": PRIVACY_SPEC_VERSION,
        }
        if self.tier == PrivacyTier.TIER_2_VISUAL_SANITIZED and self.consent_accepted:
            hdrs["X-Palantir-Consent-Version"] = self.consent_version or ""
        return hdrs


@dataclass(frozen=True)
class SanitizedImage:
    """Verified, metadata-stripped, bounded sRGB 8-bit JPEG ready for Tier 2 outbound."""

    jpeg_bytes: bytes
    jpeg_base64: str
    width: int
    height: int
    byte_size: int
    quality: int
    color_space: str = "sRGB"
    bit_depth: int = 8


class PhotoTokenRegistry:
    """Session-scoped path anonymizer mapping local file paths to opaque UUIDv4 tokens.

    The mapping stays strictly in local memory and is never serialized outbound.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._path_to_token: dict[str, str] = {}
        self._token_to_path: dict[str, str] = {}

    def tokenize(self, raw_path: str | Path | None) -> str:
        """Return a stable session-scoped UUIDv4 token for a local photo path."""
        if raw_path is None:
            return f"ptk_{uuid.uuid4().hex}"
        key = str(raw_path).strip()
        if not key:
            return f"ptk_{uuid.uuid4().hex}"
        with self._lock:
            existing = self._path_to_token.get(key)
            if existing is not None:
                return existing
            token = f"ptk_{uuid.uuid4().hex}"
            self._path_to_token[key] = token
            self._token_to_path[token] = key
            return token

    def resolve(self, token: str) -> str | None:
        """Resolve a local session token back to its original path (local use only)."""
        with self._lock:
            return self._token_to_path.get(token)

    def known_paths(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._path_to_token.keys())

    def clear(self) -> None:
        with self._lock:
            self._path_to_token.clear()
            self._token_to_path.clear()


def decode_image_input(raw_or_b64: bytes | str) -> bytes:
    """Decode raw bytes or a (possibly data-URI-prefixed) base64 string."""
    if isinstance(raw_or_b64, bytes):
        if not raw_or_b64:
            raise PrivacyGateError("sanitization_gate_rejected", "输入图像为空。")
        return raw_or_b64
    if not isinstance(raw_or_b64, str) or not raw_or_b64.strip():
        raise PrivacyGateError("sanitization_gate_rejected", "输入图像 base64 缺失或无效。")
    cleaned = _DATA_URI_PREFIX_RE.sub("", raw_or_b64.strip())
    try:
        decoded = base64.b64decode(cleaned, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise PrivacyGateError(
            "sanitization_gate_rejected", "输入图像 base64 解码失败。"
        ) from exc
    if not decoded:
        raise PrivacyGateError("sanitization_gate_rejected", "解码后的图像内容为空。")
    return decoded


def _convert_to_clean_srgb_rgb(im: Image.Image) -> Image.Image:
    """Apply EXIF orientation, convert ICC profile to sRGB if present, and drop all metadata."""
    oriented = ImageOps.exif_transpose(im)
    icc_bytes = oriented.info.get("icc_profile")
    rgb = oriented.convert("RGB")
    if isinstance(icc_bytes, bytes) and icc_bytes:
        try:
            src_profile = ImageCms.ImageCmsProfile(BytesIO(icc_bytes))
            dst_profile = ImageCms.createProfile("sRGB")
            converted = ImageCms.profileToProfile(
                rgb, src_profile, dst_profile, outputMode="RGB"
            )
            if converted is not None:
                rgb = converted
        except Exception:
            # If the embedded ICC profile is malformed or unsupported, fall back
            # to clean 8-bit RGB pixel copy without keeping the raw ICC bytes.
            pass
    # Build a brand-new pixel-only Image so zero info/exif/xmp/icc dicts can survive.
    clean = Image.new("RGB", rgb.size)
    clean.paste(rgb)
    return clean


def _scan_jpeg_markers(raw: bytes) -> list[int]:
    """Parse JPEG segment markers up to SOS (0xDA) and return all marker codes found."""
    if len(raw) < 4 or raw[0] != 0xFF or raw[1] != 0xD8:
        raise PrivacyGateError("sanitization_gate_rejected", "输出不是合法的 JPEG SOI 文件头。")
    markers: list[int] = []
    pos = 2
    n = len(raw)
    while pos < n:
        if raw[pos] != 0xFF:
            raise PrivacyGateError("sanitization_gate_rejected", "JPEG 段结构损坏。")
        while pos < n and raw[pos] == 0xFF:
            pos += 1
        if pos >= n:
            break
        marker = raw[pos]
        pos += 1
        if marker == 0xD9:  # EOI
            break
        if marker == 0x00 or (0xD0 <= marker <= 0xD7) or marker == 0x01:
            continue
        markers.append(marker)
        if marker == 0xDA:  # Start of Scan: entropy-coded data follows
            break
        if pos + 2 > n:
            raise PrivacyGateError("sanitization_gate_rejected", "JPEG 段长度截断。")
        seg_len = (raw[pos] << 8) | raw[pos + 1]
        if seg_len < 2 or pos + seg_len > n:
            raise PrivacyGateError("sanitization_gate_rejected", "JPEG 段长度非法。")
        pos += seg_len
    return markers


def verify_jpeg_sanitized(
    raw: bytes,
    *,
    max_edge: int = SANITIZE_MAX_EDGE,
    max_bytes: int = SANITIZE_MAX_BYTES,
) -> tuple[int, int]:
    """Independently verify that a JPEG meets all client-side sanitization invariants."""
    effective_edge = min(max_edge, SANITIZE_MAX_EDGE)
    effective_bytes = min(max_bytes, SANITIZE_MAX_BYTES)
    if not raw or len(raw) > effective_bytes:
        raise PrivacyGateError(
            "sanitization_gate_rejected",
            f"脱敏后图像体积超限（{len(raw)} > {effective_bytes} bytes）。",
        )
    markers = _scan_jpeg_markers(raw)
    leaked = [m for m in markers if m in FORBIDDEN_JPEG_MARKERS]
    if leaked:
        hex_list = ", ".join(f"0xFF{m:02X}" for m in leaked)
        raise PrivacyGateError(
            "sanitization_gate_rejected",
            f"脱敏自检发现残留元数据段（{hex_list}），已强制拦截外发。",
        )
    try:
        with Image.open(BytesIO(raw)) as check_im:
            if check_im.format != "JPEG" or check_im.mode != "RGB":
                raise PrivacyGateError(
                    "sanitization_gate_rejected",
                    "脱敏后图像格式或色彩模式非法"
                    f"（format={check_im.format}, mode={check_im.mode}）。",
                )
            w, h = check_im.size
            if max(w, h) > effective_edge:
                raise PrivacyGateError(
                    "sanitization_gate_rejected",
                    f"脱敏后长边超限（{max(w, h)} > {effective_edge}）。",
                )
            if len(check_im.getexif()) > 0:
                raise PrivacyGateError(
                    "sanitization_gate_rejected", "脱敏自检发现残留 EXIF 标签。"
                )
            for forbidden_info in ("exif", "icc_profile", "xmp", "photoshop", "comment"):
                if check_im.info.get(forbidden_info):
                    raise PrivacyGateError(
                        "sanitization_gate_rejected",
                        f"脱敏自检发现残留 info 字段：{forbidden_info}",
                    )
            return w, h
    except PrivacyGateError:
        raise
    except Exception as exc:
        raise PrivacyGateError(
            "sanitization_gate_rejected", "脱敏后图像无法通过解码自检。"
        ) from exc


def sanitize_image_for_outbound(
    raw_or_b64: bytes | str,
    *,
    max_edge: int = SANITIZE_MAX_EDGE,
    quality: int = SANITIZE_MAX_QUALITY,
    max_bytes: int = SANITIZE_MAX_BYTES,
) -> SanitizedImage:
    """Non-bypassable local image sanitization gate for Tier 2 outbound requests.

    Guarantees:
    - sRGB 8-bit RGB baseline JPEG re-encoded from fresh pixel buffer
    - max(width, height) <= min(max_edge, 1536)
    - JPEG quality <= min(quality, 82)
    - byte length <= min(max_bytes, 800 KiB)
    - zero EXIF / IPTC / XMP / MakerNotes / GPS / ICC / comments (verified post-encode)
    """
    raw_in = decode_image_input(raw_or_b64)
    clamped_edge = max(SANITIZE_MIN_EDGE, min(int(max_edge), SANITIZE_MAX_EDGE))
    clamped_quality = max(SANITIZE_MIN_QUALITY, min(int(quality), SANITIZE_MAX_QUALITY))
    clamped_bytes = max(1024, min(int(max_bytes), SANITIZE_MAX_BYTES))

    try:
        with Image.open(BytesIO(raw_in)) as src:
            src.load()
            clean = _convert_to_clean_srgb_rgb(src)
    except PrivacyGateError:
        raise
    except Exception as exc:
        raise PrivacyGateError(
            "sanitization_gate_rejected", "无法解码输入图像，已拒绝外发。"
        ) from exc

    if max(clean.size) > clamped_edge:
        clean.thumbnail((clamped_edge, clamped_edge), Image.Resampling.LANCZOS)

    # Adaptive compression loop within spec quality and byte ceilings.
    quality_steps: list[int] = [clamped_quality]
    for q in (76, 68, 60, SANITIZE_MIN_QUALITY):
        if q < clamped_quality:
            quality_steps.append(q)

    current_img = clean
    encoded_bytes: bytes | None = None
    used_quality = clamped_quality

    for _scale_attempt in range(5):
        for q in quality_steps:
            buf = BytesIO()
            current_img.save(
                buf,
                format="JPEG",
                quality=q,
                optimize=True,
                subsampling="4:2:0",
            )
            candidate = buf.getvalue()
            if len(candidate) <= clamped_bytes:
                encoded_bytes = candidate
                used_quality = q
                break
        if encoded_bytes is not None:
            break
        w, h = current_img.size
        next_w = max(SANITIZE_MIN_EDGE, int(w * 0.85))
        next_h = max(SANITIZE_MIN_EDGE, int(h * 0.85))
        if (next_w, next_h) == (w, h):
            break
        current_img = current_img.resize((next_w, next_h), Image.Resampling.LANCZOS)

    if encoded_bytes is None:
        raise PrivacyGateError(
            "sanitization_gate_rejected",
            f"图像在降至最低画质与尺寸后仍超过体积上限（{clamped_bytes} bytes），已拒绝外发。",
        )

    verified_w, verified_h = verify_jpeg_sanitized(
        encoded_bytes, max_edge=clamped_edge, max_bytes=clamped_bytes
    )
    b64 = base64.b64encode(encoded_bytes).decode("ascii")
    return SanitizedImage(
        jpeg_bytes=encoded_bytes,
        jpeg_base64=b64,
        width=verified_w,
        height=verified_h,
        byte_size=len(encoded_bytes),
        quality=used_quality,
    )


def filter_exif_whitelist(raw_exif: dict[str, Any] | None) -> dict[str, Any]:
    """Filter EXIF metadata down to the strict 8-key photographic whitelist."""
    if not isinstance(raw_exif, dict):
        return {}
    clean: dict[str, Any] = {}
    for key, value in raw_exif.items():
        if key not in EXIF_WHITELIST or value is None:
            continue
        if type(value) is bool:
            continue
        if type(value) in (int, float):
            if math.isfinite(value):
                clean[key] = value
        elif isinstance(value, str):
            stripped = value.strip()
            if stripped and _SAFE_EXIF_STR_RE.fullmatch(stripped):
                clean[key] = stripped
    return clean


def compute_local_image_stats(raw_or_b64: bytes | str) -> dict[str, Any]:
    """Compute local-only 256-bin luminance histogram and RGB/clipping stats (zero pixels)."""
    raw_in = decode_image_input(raw_or_b64)
    try:
        with Image.open(BytesIO(raw_in)) as src:
            src.load()
            rgb = _convert_to_clean_srgb_rgb(src)
    except PrivacyGateError:
        raise
    except Exception as exc:
        raise PrivacyGateError(
            "sanitization_gate_rejected", "本地统计特征提取失败：输入图像无法解码。"
        ) from exc

    w, h = rgb.size
    arr = np.asarray(rgb, dtype=np.float32)
    # Rec.709 sRGB relative luminance in 0..255
    luma = 0.2126 * arr[:, :, 0] + 0.7152 * arr[:, :, 1] + 0.0722 * arr[:, :, 2]
    luma_u8 = np.clip(np.rint(luma), 0, 255).astype(np.uint8)
    hist_counts = np.bincount(luma_u8.ravel(), minlength=256)
    total = float(luma_u8.size) if luma_u8.size else 1.0
    hist_norm = [round(float(c) / total, 6) for c in hist_counts.tolist()]

    shadow_clip_pct = round(float(np.mean(luma_u8 <= 4)) * 100.0, 3)
    highlight_clip_pct = round(float(np.mean(luma_u8 >= 251)) * 100.0, 3)

    return {
        "aspect_ratio": round(w / h, 4) if h else 1.0,
        "luma_mean": round(float(np.mean(luma)), 2),
        "luma_median": round(float(np.median(luma)), 2),
        "luma_std": round(float(np.std(luma)), 2),
        "rgb_mean": [round(float(np.mean(arr[:, :, c])), 2) for c in range(3)],
        "shadow_clip_pct": shadow_clip_pct,
        "highlight_clip_pct": highlight_clip_pct,
        "luminance_histogram_256": hist_norm,
    }


def compute_local_diagnosis(
    raw_or_b64: bytes | str,
    *,
    max_edge: int = 1280,
    include_skin: bool = False,
    include_full_hist: bool = False,
) -> dict[str, Any]:
    """Compute local-only ``miril-diag-v1.2`` structured diagnosis strictly in memory."""
    from .diagnostics import diagnose_image_bytes

    try:
        return diagnose_image_bytes(
            raw_or_b64,
            max_edge=max_edge,
            include_skin=include_skin,
            include_full_hist=include_full_hist,
        )
    except PrivacyGateError:
        raise
    except Exception as exc:
        raise PrivacyGateError(
            "sanitization_gate_rejected", "本地影像诊断提取失败：输入图像无法解码。"
        ) from exc


def assert_tier1_zero_image_fields(obj: Any, *, path: str = "$") -> None:
    """Recursively verify a Tier 1 outbound object contains zero image fields or data URIs."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            key_str = str(k)
            if key_str in FORBIDDEN_IMAGE_PAYLOAD_KEYS:
                raise PrivacyGateError(
                    "tier_payload_violation",
                    f"Tier 1（仅统计特征）外发负载禁止包含图像字段：{path}.{key_str}",
                )
            if key_str == "type" and v == "image_url":
                raise PrivacyGateError(
                    "tier_payload_violation",
                    f"Tier 1（仅统计特征）外发负载禁止包含 image_url 内容块：{path}",
                )
            assert_tier1_zero_image_fields(v, path=f"{path}.{key_str}")
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            assert_tier1_zero_image_fields(item, path=f"{path}[{idx}]")
    elif isinstance(obj, str):
        if _IMAGE_DATA_URI_RE.search(obj):
            raise PrivacyGateError(
                "tier_payload_violation",
                f"Tier 1（仅统计特征）外发负载检测到图像 data URI：{path}",
            )


def _expand_path_needles(
    forbidden_paths: tuple[str, ...] | list[str],
) -> tuple[str, ...]:
    """Expand forbidden local paths with both '/' and '\\' separator variants."""
    variants: set[str] = set()
    for p in forbidden_paths:
        if not isinstance(p, str) or len(p) < 4:
            continue
        variants.add(p)
        fwd = p.replace("\\", "/")
        bwd = p.replace("/", "\\")
        if len(fwd) >= 4:
            variants.add(fwd)
        if len(bwd) >= 4:
            variants.add(bwd)
    return tuple(variants)


def assert_no_local_path_leak(
    obj: Any,
    forbidden_paths: tuple[str, ...] | list[str],
    *,
    path: str = "$",
) -> None:
    """Verify none of the registered raw local file paths appear in an outbound payload.

    Scans both dict keys and values, and normalizes '/' vs '\\' path separators bidirectionally.
    """
    needles = _expand_path_needles(forbidden_paths)
    if not needles:
        return

    def _check_str(value: str, loc: str) -> None:
        normalized_fwd = value.replace("\\", "/")
        normalized_bwd = value.replace("/", "\\")
        for needle in needles:
            if needle in value or needle in normalized_fwd or needle in normalized_bwd:
                raise PrivacyGateError(
                    "path_leak_detected",
                    f"外发负载在 {loc} 泄露了本地原始文件路径，已强制拦截。",
                )

    def _walk(node: Any, loc: str) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                if isinstance(k, str):
                    _check_str(k, f"{loc}.<key:{k}>")
                _walk(v, f"{loc}.{k}")
        elif isinstance(node, (list, tuple)):
            for idx, item in enumerate(node):
                _walk(item, f"{loc}[{idx}]")
        elif isinstance(node, str):
            _check_str(node, loc)

    _walk(obj, path)
