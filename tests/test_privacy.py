"""Tests for the client-side privacy sanitization gate, EXIF whitelist, and Tier 0/1/2 policy."""

from __future__ import annotations

import base64
from io import BytesIO

import numpy as np
import pytest
from PIL import Image, ImageCms

from palantir_mcp.privacy import (
    CONSENT_VERSION_CURRENT,
    EXIF_WHITELIST,
    SANITIZE_MAX_BYTES,
    SANITIZE_MAX_EDGE,
    SANITIZE_MAX_QUALITY,
    PhotoTokenRegistry,
    PrivacyGateError,
    PrivacyPolicy,
    PrivacyTier,
    assert_no_local_path_leak,
    assert_tier1_zero_image_fields,
    compute_local_image_stats,
    filter_exif_whitelist,
    parse_privacy_tier,
    sanitize_image_for_outbound,
    verify_jpeg_sanitized,
)


def _inject_jpeg_segment(jpeg_bytes: bytes, marker_byte: int, payload: bytes) -> bytes:
    assert jpeg_bytes[:2] == b"\xff\xd8"
    seg_len = len(payload) + 2
    segment = bytes([0xFF, marker_byte, (seg_len >> 8) & 0xFF, seg_len & 0xFF]) + payload
    return jpeg_bytes[:2] + segment + jpeg_bytes[2:]


def _make_dirty_jpeg(width: int = 2200, height: int = 1400, *, noisy: bool = False) -> bytes:
    if noisy:
        rng = np.random.default_rng(42)
        arr = rng.integers(0, 256, size=(height, width, 3), dtype=np.uint8)
        im = Image.fromarray(arr, mode="RGB")
    else:
        im = Image.new("RGB", (width, height), color=(110, 145, 190))

    exif = im.getexif()
    exif[271] = "NIKON CORPORATION"
    exif[272] = "NIKON Z8"
    exif[315] = "SECRET_AUTHOR_SAMPLE"
    exif[33432] = "COPYRIGHT_PRIVATE_STUDIO"
    exif[42033] = "BODY_SERIAL_99887766"
    exif[274] = 6  # Orientation = Rotate 90 CW

    icc_bytes = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    buf = BytesIO()
    im.save(buf, format="JPEG", quality=96, exif=exif.tobytes(), icc_profile=icc_bytes)
    raw = buf.getvalue()

    xmp_payload = (
        b"http://ns.adobe.com/xap/1.0/\x00"
        b"<x:xmpmeta><rdf:RDF><exif:GPSLatitude>39.9042N</exif:GPSLatitude>"
        b"<aux:SerialNumber>LENS_SN_123456</aux:SerialNumber></rdf:RDF></x:xmpmeta>"
    )
    iptc_payload = b"Photoshop 3.0\x008BIM_SECRET_IPTC_CREDIT"
    com_payload = b"LOCAL_COMMENT_/photos/private_shoot/RAW_001.NEF"

    raw = _inject_jpeg_segment(raw, 0xE1, xmp_payload)
    raw = _inject_jpeg_segment(raw, 0xED, iptc_payload)
    raw = _inject_jpeg_segment(raw, 0xFE, com_payload)
    return raw


def _make_clean_b64(width: int = 320, height: int = 240) -> str:
    buf = BytesIO()
    Image.new("RGB", (width, height), color=(90, 120, 160)).save(buf, format="JPEG", quality=80)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def test_sanitization_gate_strips_all_metadata_and_clamps_bounds():
    dirty = _make_dirty_jpeg(width=2200, height=1400)
    assert b"SECRET_AUTHOR_SAMPLE" in dirty
    assert b"BODY_SERIAL_99887766" in dirty
    assert b"39.9042N" in dirty
    assert b"8BIM_SECRET_IPTC_CREDIT" in dirty
    assert b"LOCAL_COMMENT_" in dirty

    sanitized = sanitize_image_for_outbound(
        dirty, max_edge=4096, quality=99, max_bytes=2 * 1024 * 1024
    )
    assert max(sanitized.width, sanitized.height) <= SANITIZE_MAX_EDGE
    assert sanitized.height > sanitized.width  # Orientation=6 rotated to portrait
    assert sanitized.quality <= SANITIZE_MAX_QUALITY
    assert sanitized.byte_size <= SANITIZE_MAX_BYTES
    assert sanitized.color_space == "sRGB"
    assert sanitized.bit_depth == 8

    out = sanitized.jpeg_bytes
    for secret in (
        b"SECRET_AUTHOR_SAMPLE",
        b"COPYRIGHT_PRIVATE_STUDIO",
        b"BODY_SERIAL_99887766",
        b"LENS_SN_123456",
        b"39.9042N",
        b"8BIM_SECRET_IPTC_CREDIT",
        b"LOCAL_COMMENT_",
        b"http://ns.adobe.com/xap/",
        b"ICC_PROFILE",
        b"Exif\x00\x00",
    ):
        assert secret not in out, f"Leaked metadata marker: {secret!r}"

    w, h = verify_jpeg_sanitized(out)
    assert (w, h) == (sanitized.width, sanitized.height)
    with pytest.raises(PrivacyGateError) as exc_info:
        verify_jpeg_sanitized(dirty)
    assert exc_info.value.code == "sanitization_gate_rejected"


def test_sanitization_gate_adaptive_size_cap_and_corrupt_rejection():
    noisy_dirty = _make_dirty_jpeg(width=1800, height=1200, noisy=True)
    sanitized = sanitize_image_for_outbound(noisy_dirty)
    assert sanitized.byte_size <= SANITIZE_MAX_BYTES
    assert max(sanitized.width, sanitized.height) <= SANITIZE_MAX_EDGE

    with pytest.raises(PrivacyGateError) as exc_cap:
        sanitize_image_for_outbound(noisy_dirty, max_bytes=1024)
    assert exc_cap.value.code == "sanitization_gate_rejected"

    for bad in ("", "not-valid-base64!!!", b"", b"not-an-image"):
        with pytest.raises(PrivacyGateError) as exc_bad:
            sanitize_image_for_outbound(bad)
        assert exc_bad.value.code == "sanitization_gate_rejected"


def test_exif_whitelist_and_photo_token_registry():
    raw_exif = {
        "iso": 400,
        "shutter_speed": "1/250",
        "aperture": 2.8,
        "focal_length": 50.0,
        "exposure_bias": -0.33,
        "white_balance_mode": "Daylight",
        "color_space": "sRGB",
        "aspect_ratio": "3:2",
        "camera_serial": "SN-999999",
        "lens_serial": "LENS-8888",
        "gps_latitude": 39.9042,
        "gps_longitude": 116.4074,
        "artist": "Private Photographer",
        "copyright": "All Rights Reserved",
        "file_path": "/photos/client_wedding/DSC_0001.NEF",
        "software": "Nikon NX Studio 1.10.1",
    }
    filtered = filter_exif_whitelist(raw_exif)
    assert set(filtered.keys()) == EXIF_WHITELIST
    assert filtered["iso"] == 400
    assert filtered["aperture"] == 2.8
    assert "camera_serial" not in filtered
    assert "gps_latitude" not in filtered
    assert "artist" not in filtered

    reg = PhotoTokenRegistry()
    p1 = "/photos/client_wedding/DSC_0001.NEF"
    p2 = "/photos/client_wedding/DSC_0002.NEF"
    t1 = reg.tokenize(p1)
    assert t1.startswith("ptk_") and len(t1) == 36
    assert reg.tokenize(p1) == t1
    assert reg.tokenize(p2) != t1
    assert reg.resolve(t1) == p1
    assert reg.resolve("ptk_unknown") is None

    with pytest.raises(PrivacyGateError) as exc_leak:
        assert_no_local_path_leak({"note": f"editing {p1}"}, reg.known_paths())
    assert exc_leak.value.code == "path_leak_detected"


def test_parse_privacy_tier_policy_and_tier1_guard():
    assert parse_privacy_tier(0) == PrivacyTier.TIER_0_OFFLINE
    assert parse_privacy_tier("tier1") == PrivacyTier.TIER_1_STATS_ONLY
    assert parse_privacy_tier("visual_sanitized") == PrivacyTier.TIER_2_VISUAL_SANITIZED
    with pytest.raises(PrivacyGateError) as exc_bad:
        parse_privacy_tier("tier99")
    assert exc_bad.value.code == "tier_payload_violation"

    stats = compute_local_image_stats(_make_clean_b64(160, 120))
    assert len(stats["luminance_histogram_256"]) == 256
    assert abs(sum(stats["luminance_histogram_256"]) - 1.0) < 1e-3
    assert stats["aspect_ratio"] == pytest.approx(160 / 120, abs=1e-3)
    assert "jpeg_base64" not in stats

    # Tier 0 must block all outbound calls.
    with pytest.raises(PrivacyGateError) as exc_t0:
        PrivacyPolicy(tier=PrivacyTier.TIER_0_OFFLINE).validate_for_outbound()
    assert exc_t0.value.code == "offline_mode_denied"

    # Tier 2 with require_tier2_consent must require matching consent version.
    with pytest.raises(PrivacyGateError) as exc_c1:
        PrivacyPolicy(
            tier=PrivacyTier.TIER_2_VISUAL_SANITIZED,
            require_tier2_consent=True,
            consent_accepted=False,
        ).validate_for_outbound()
    assert exc_c1.value.code == "consent_required"

    with pytest.raises(PrivacyGateError) as exc_c2:
        PrivacyPolicy(
            tier=PrivacyTier.TIER_2_VISUAL_SANITIZED,
            require_tier2_consent=True,
            consent_accepted=True,
            consent_version="v0.1",
        ).validate_for_outbound()
    assert exc_c2.value.code == "consent_version_outdated"

    PrivacyPolicy(
        tier=PrivacyTier.TIER_2_VISUAL_SANITIZED,
        require_tier2_consent=True,
        consent_accepted=True,
        consent_version=CONSENT_VERSION_CURRENT,
    ).validate_for_outbound()

    # Tier 1 rejects any image payload key or data:image/ URI recursively.
    assert_tier1_zero_image_fields({"messages": [{"role": "user", "content": "histogram only"}]})
    with pytest.raises(PrivacyGateError) as exc_img:
        assert_tier1_zero_image_fields({"nested": {"jpeg_base64": "AAAA"}})
    assert exc_img.value.code == "tier_payload_violation"
    with pytest.raises(PrivacyGateError) as exc_uri:
        assert_tier1_zero_image_fields({"text": "data:image/jpeg;base64,AAAA"})
    assert exc_uri.value.code == "tier_payload_violation"
