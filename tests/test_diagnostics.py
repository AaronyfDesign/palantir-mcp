"""Offline synthetic contracts; only optional differential tests read the owner's script."""

import base64
import importlib.util
import json
import os
import struct
import sys
import zlib
from io import BytesIO
from pathlib import Path

import numpy as np
import pytest
from PIL import Image, ImageCms, ImageOps, PngImagePlugin

from palantir_mcp import diagnostics, images

METRICS = (
    "tone_profile",
    "channel_bias",
    "clipping_and_meltdown",
    "hsb_order",
    "oklab_continuity",
    "skin_vitals",
    "histograms_256",
    "diagnostic_alerts",
)


def diagnose(arr, **kwargs):
    return diagnostics.analyze_rgb(
        arr, {"filename": "synthetic.png", "source_kind": "raster"}, **kwargs
    )


def solid(rgb, shape=(20, 20)):
    return np.full((*shape, 3), rgb, dtype=np.uint8)


def save(tmp_path, arr, name="sample.png", **kwargs):
    path = tmp_path / name
    with Image.fromarray(arr) as image:
        image.save(path, **kwargs)
    return path


def preview_bytes(arr, fmt="PNG", **kwargs):
    buffer = BytesIO()
    with Image.fromarray(arr) as image:
        image.save(buffer, fmt, **kwargs)
    return {
        "base64": base64.b64encode(buffer.getvalue()).decode("ascii"),
        "width": arr.shape[1],
        "height": arr.shape[0],
        "color_space": "sRGB",
        "snapshot_token": "preview:offline-synthetic",
        "rendered_by_lr": True,
    }


def assert_metrics(actual, expected):
    for key in METRICS:
        assert actual.get(key) == expected.get(key), key
    json.dumps(actual, allow_nan=False)


def assert_reference_metrics(actual, expected):
    """Require the complete Miril v1.2 contract, including Oklab and its alerts."""
    assert actual["schema_version"] == "miril-diag-v1.2"
    assert expected["schema_version"] == "miril-diag-v1.2"
    assert_metrics(actual, expected)


def synthetic_cases():
    gradient = np.repeat(np.arange(256, dtype=np.uint8)[None, :, None], 3, axis=2)
    bimodal = solid((0, 0, 0))
    bimodal[5:15, 5:15] = 255
    skin = solid((210, 160, 130))
    skin[:10] = (150, 90, 65)
    gap = np.concatenate((gradient[:, :80], gradient[:, 150:]), axis=1)
    return [
        solid((0, 0, 0), (1, 1)),
        solid((255, 255, 255)),
        gradient,
        bimodal,
        solid((255, 0, 0)),
        solid((0, 0, 255)),
        solid((255, 255, 0)),
        solid((130, 145, 80)),
        solid((0, 41, 44)),
        skin,
        gap,
        np.random.default_rng(20261204).integers(0, 256, (57, 81, 3), dtype=np.uint8),
    ]


@pytest.fixture(scope="module")
def reference_script():
    env_path = os.environ.get("PALANTIR_DIAG_REFERENCE_SCRIPT", "").strip()
    path = Path(env_path) if env_path else None
    if path is None or not path.is_file():
        pytest.skip("Optional differential parity test requires PALANTIR_DIAG_REFERENCE_SCRIPT")
    spec = importlib.util.spec_from_file_location("external_reference_diagnostic", path)
    module = importlib.util.module_from_spec(spec)
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = previous
    return module


@pytest.mark.parametrize("shade", [0, 1, 2, 3, 25, 26, 75, 76, 180, 181, 230, 231, 245, 253, 255])
def test_tone_zones_clipping_and_finite_one_pixel(shade):
    result = diagnose(solid((shade,) * 3, (1, 1)), include_skin=True)
    tone = result["tone_profile"]
    assert tone["median_luma"] == shade
    assert tone["mean_luma"] == shade
    assert tone["recommended_curve_pivot"] == shade
    assert set(tone["quantiles"].values()) == {shade}
    expected_zone = next(
        name
        for lo, hi, name in (
            (0, 25, "blacks_0_25"),
            (26, 75, "shadows_26_75"),
            (76, 180, "midtones_76_180"),
            (181, 230, "highlights_181_230"),
            (231, 255, "whites_231_255"),
        )
        if lo <= shade <= hi
    )
    assert tone["five_zones_ratio"][expected_zone] == 1
    assert sum(tone["five_zones_ratio"].values()) == 1
    assert tone["black_clip_le_2_ratio"] == (shade <= 2)
    assert tone["white_clip_ge_253_ratio"] == (shade >= 253)
    assert result["hsb_order"]["dominant_hue_bucket"] == "Achromatic"
    assert result["hsb_order"]["center_vs_border"]["b_diff_center_minus_border"] == 0
    assert result["skin_vitals"]["detected_skin_pixel_ratio"] == 0
    assert "warning" in result["skin_vitals"]
    for counts in result["histograms_256"].values():
        assert len(counts) == 256 and sum(counts) == 1 and counts[shade] == 1
    json.dumps(result, allow_nan=False)


def test_oklab_tiny_extreme_and_low_saturation_images_are_finite_and_deterministic():
    expected_keys = {
        "mean_L",
        "mean_a",
        "mean_b",
        "mean_chroma",
        "chroma_weighted_mean_hue_deg",
        "mean_hue_valid",
        "midtone_mean_chroma",
        "highlight_mean_chroma",
        "highlight_to_midtone_chroma_ratio",
        "highlight_high_chroma_piling_ratio",
        "srgb_boundary_chromatic_piling_ratio",
        "max_highlight_hue_drift_deg",
        "highlight_hue_drift_by_sector",
        "shadow_L_le_028_pixel_ratio",
        "shadow_local_chroma_noise_mad",
        "shadow_local_chroma_noise_p90",
        "shadow_local_chroma_noise_ratio",
    }
    for shape in ((1, 1), (1, 2), (2, 1), (2, 2)):
        for rgb in ((0, 0, 0), (255, 255, 255), (128, 128, 128), (12, 14, 13), (255, 0, 0)):
            arr = solid(rgb, shape)
            result = diagnose(arr)
            assert result["schema_version"] == "miril-diag-v1.2"
            assert result == diagnose(arr)
            oklab = result["oklab_continuity"]
            assert set(oklab) == expected_keys
            assert type(oklab["mean_hue_valid"]) is bool
            if rgb == (0, 0, 0):
                assert oklab["mean_hue_valid"] is False
            elif rgb == (255, 0, 0):
                assert oklab["mean_hue_valid"] is True
            assert 0 <= oklab["mean_L"] <= 1
            assert oklab["mean_chroma"] >= 0
            assert oklab["shadow_local_chroma_noise_mad"] == 0
            assert oklab["shadow_local_chroma_noise_p90"] == 0
            json.dumps(result, allow_nan=False)


def test_luma_is_float32_rint_even_not_legacy_histogram_half_up():
    result = diagnose(solid((0, 41, 44), (1, 1)))
    assert result["tone_profile"]["median_luma"] == 32
    assert result["tone_profile"]["mean_luma"] == 32.5
    assert result["histograms_256"]["luma"][32] == 1


def test_linear_quantile_span_floor_and_bimodal_roi():
    result = diagnose(np.array([[[0, 0, 0], [255, 255, 255]]], dtype=np.uint8))
    assert result["tone_profile"]["quantiles"]["p02"] == 5.1
    assert result["tone_profile"]["quantiles"]["p98"] == 249.9
    assert result["tone_profile"]["median_luma"] == 127.5
    roi = diagnose(synthetic_cases()[3])["tone_profile"]["bimodal_analysis"]
    assert roi == {
        "bimodal_detected": True,
        "dual_peak_mid_valley": True,
        "center_roi_median_luma": 255.0,
        "median_gap_abs": 255.0,
        "recommended_subject_roi_pivot": 255,
        "recommended_pivot_strategy": "subject_roi_median",
    }
    flat = diagnose(solid((100, 100, 100)))["channel_bias"]
    assert flat["span_ratios_vs_R"] == {"R": 1.0, "G": 0.0, "B": 0.0}


@pytest.mark.parametrize(
    "median,p02,p98,dark,bright,expected",
    [
        (120, 30, 170, 0.1, 0.1, "flat_gray_low_contrast"),
        (104, 0, 215, 0.6, 0.08, "low_long_key"),
        (104, 0, 214, 0.6, 0.0799, "low_medium_key"),
        (166, 0, 255, 0.1, 0.35, "high_key_airy"),
        (165, 0, 255, 0.1, 0.35, "balanced_mid_key"),
        (120, 0, 255, 0.4501, 0.2501, "high_dynamic_range_split"),
        (120, 0, 255, 0.45, 0.25, "balanced_mid_key"),
    ],
)
def test_tone_classification_thresholds(median, p02, p98, dark, bright, expected):
    zones = dict(blacks_0_25=dark, shadows_26_75=0, highlights_181_230=bright, whites_231_255=0)
    assert diagnostics.classify_tone(median, p02, p98, zones)["tone_class"] == expected


@pytest.mark.parametrize(
    "rgb,shadow,highlight",
    [
        ((100, 100, 100), "neutral", "neutral_white"),
        ((10, 20, 30), "cyan", "cool_blue"),
        ((10, 11, 30), "cyan_blue", "cool_blue"),
        ((10, 40, 20), "blue_cyan_green", "green_tint"),
        ((30, 20, 10), "warm_yellow", "warm_red_orange"),
        ((11, 30, 10), "olive_yellow_green", "green_tint"),
        ((30, 10, 20), "magenta_warm", "warm_red_orange"),
        ((30, 29, 10), "warm_yellow", "amber_warm_yellow"),
        ((10, 29, 30), "blue_cyan_green", "cool_cyan_white"),
    ],
)
def test_channel_casts(rgb, shadow, highlight):
    channel = diagnose(solid(rgb))["channel_bias"]
    assert channel["shadow_left_end"]["inferred_cast"] == shadow
    assert channel["highlight_right_end"]["inferred_cast"] == highlight
    assert channel["shadow_left_end"]["p02_rgb"] == dict(zip("RGB", rgb, strict=True))


@pytest.mark.parametrize("rgb,luma_glare", [((255, 0, 0), 0), ((0, 0, 255), 0), ((255, 255, 0), 1)])
def test_channel_ceiling_is_not_perceptual_glare(rgb, luma_glare):
    result = diagnose(solid(rgb))
    clipping = result["clipping_and_meltdown"]
    assert clipping["high_b_high_s_meltdown_ratio"] == 1
    assert clipping["perceptual_glare_vs_channel_clip"] == {
        "channel_max_ceiling_ge_245_ratio": 1.0,
        "perceptual_high_luma_high_sat_ratio": float(luma_glare),
        "raw_preview_clip_caveat": False,
    }
    assert any("降明度 → 偏邻近色 → 最后减饱和" in a for a in result["diagnostic_alerts"])


def _encode_array(arr: np.ndarray, fmt: str = "PNG") -> bytes:
    from io import BytesIO

    from PIL import Image

    buf = BytesIO()
    img = Image.fromarray(arr, mode="RGB")
    if fmt.upper() == "JPEG":
        img.save(buf, format="JPEG", quality=92)
    else:
        img.save(buf, format="PNG")
    return buf.getvalue()


def test_diagnose_image_bytes_accepts_png_jpeg_base64_and_has_zero_disk_paths():
    import base64

    from palantir_mcp.privacy import PrivacyGateError, compute_local_diagnosis

    arr = synthetic_cases()[0]
    png_bytes = _encode_array(arr, "PNG")
    jpg_bytes = _encode_array(arr, "JPEG")
    png_b64 = base64.b64encode(png_bytes).decode("ascii")
    data_uri = f"data:image/png;base64,{png_b64}"

    from_png = diagnostics.diagnose_image_bytes(png_bytes)
    from_b64 = diagnostics.diagnose_image_bytes(png_b64)
    from_uri = diagnostics.diagnose_image_bytes(data_uri)
    from_privacy = compute_local_diagnosis(png_b64)
    from_jpg = diagnostics.diagnose_image_bytes(jpg_bytes)

    assert from_png == from_b64 == from_uri == from_privacy
    assert from_png["schema_version"] == diagnostics.DIAGNOSIS_SCHEMA_VERSION == "miril-diag-v1.2"
    assert from_png["ok"] is True
    assert from_png["image_meta"] == {
        "source": "memory",
        "orig_size": [arr.shape[1], arr.shape[0]],
        "analyzed_size": [arr.shape[1], arr.shape[0]],
        "color_space": "sRGB",
    }
    assert "filename" not in from_png["image_meta"]
    assert "path" not in from_png["image_meta"]
    assert "histograms_256" not in from_png  # compact default

    hist = from_png["luminance_histogram_256"]
    assert isinstance(hist, list) and len(hist) == 256
    assert abs(sum(hist) - 1.0) < 1e-3

    # Exact parity with analyze_rgb on lossless PNG
    direct = diagnostics.analyze_rgb(arr, dict(from_png["image_meta"]), include_full_hist=False)
    comparable = {k: v for k, v in from_png.items() if k != "luminance_histogram_256"}
    assert comparable == direct

    # Lossy JPEG produces consistent schema & close median luma
    assert from_jpg["schema_version"] == "miril-diag-v1.2"
    assert abs(
        from_jpg["tone_profile"]["median_luma"] - from_png["tone_profile"]["median_luma"]
    ) <= 2.0

    # Downsampling respects max_edge strictly in memory
    big = np.full((48, 64, 3), (120, 140, 160), dtype=np.uint8)
    resized = diagnostics.diagnose_image_bytes(_encode_array(big, "PNG"), max_edge=32)
    assert resized["image_meta"]["analyzed_size"] == [32, 24]
    assert resized["image_meta"]["orig_size"] == [64, 48]

    # Fail-closed on invalid inputs
    for bad in (b"", "", "not-valid-base64!!!", b"not an image"):
        with pytest.raises(ValueError):
            diagnostics.diagnose_image_bytes(bad)
        with pytest.raises(PrivacyGateError) as exc:
            compute_local_diagnosis(bad)
        assert exc.value.code == "sanitization_gate_rejected"


def test_diagnose_image_bytes_anti_drift_numerical_baselines():
    """Lock key miril-diag-v1.2 metrics on deterministic synthetic images to prevent drift."""
    # 1. Neutral mid-gray: exact median 128, zero clipping, neutral shadow/highlight cast
    mid = diagnostics.diagnose_image_bytes(_encode_array(solid((128, 128, 128), (32, 32))))
    assert mid["tone_profile"]["median_luma"] == 128.0
    assert mid["tone_profile"]["black_clip_le_2_ratio"] == 0.0
    assert mid["tone_profile"]["white_clip_ge_253_ratio"] == 0.0
    assert mid["channel_bias"]["shadow_left_end"]["inferred_cast"] == "neutral"
    assert mid["channel_bias"]["highlight_right_end"]["inferred_cast"] == "neutral_white"
    assert mid["oklab_continuity"]["srgb_boundary_chromatic_piling_ratio"] == 0.0
    assert mid["luminance_histogram_256"][128] == 1.0

    # 2. High-key clipped warm highlight + deep cool shadow split image
    split = np.zeros((32, 32, 3), dtype=np.uint8)
    split[:16, :, :] = (255, 255, 240)  # Rec.709 luma ~253.9 -> 50% highlight clip (>=253)
    split[16:, :, :] = (0, 2, 12)  # Rec.709 luma ~2.3 -> rint 2 -> 50% shadow clip (<=2)
    diag_split = diagnostics.diagnose_image_bytes(_encode_array(split))
    assert diag_split["tone_profile"]["white_clip_ge_253_ratio"] == 0.5
    assert diag_split["tone_profile"]["black_clip_le_2_ratio"] == 0.5
    assert diag_split["channel_bias"]["shadow_left_end"]["inferred_cast"] in {
        "cyan_blue",
        "cyan",
        "blue_cyan_green",
    }
    assert diag_split["channel_bias"]["highlight_right_end"]["inferred_cast"] in {
        "amber_warm_yellow",
        "warm_red_orange",
    }

    # 3. Saturated sRGB-boundary chromatic piling triggers Oklab continuity alert
    sat = diagnostics.diagnose_image_bytes(_encode_array(solid((255, 0, 0), (32, 32))))
    assert sat["oklab_continuity"]["srgb_boundary_chromatic_piling_ratio"] == 1.0
    assert any("Oklab" in alert and "色域边界" in alert for alert in sat["diagnostic_alerts"])
    json.dumps(sat, allow_nan=False)


@pytest.mark.parametrize("count", [1, 2, 3, 4])
def test_hard_clip_and_left_clip_alert_thresholds(count):
    arr = solid((128, 128, 128), (10, 20))
    arr.reshape(-1, 3)[:count] = (255, 0, 0)
    alerts = diagnose(arr)["diagnostic_alerts"]
    assert any("R 通道已存在" in a for a in alerts) == (count >= 3)
    arr.reshape(-1, 3)[:count] = (0, 128, 128)
    alerts = diagnose(arr)["diagnostic_alerts"]
    assert any("红通道暗部左剪裁" in a for a in alerts) == (count >= 4)


def test_hsb_competing_hues_mud_and_border_warning():
    arr = np.array([[(255, 0, 0), (0, 255, 0), (0, 0, 255)]], dtype=np.uint8)
    hsb = diagnose(arr)["hsb_order"]
    assert hsb["competing_major_hues_ge_12pct"] == ["Red", "Green", "Blue"]
    assert not hsb["single_dominant_hue_ok"]
    assert hsb["dominant_hue_bucket"] == "Red"
    muddy = diagnose(solid((130, 145, 80)))
    assert muddy["hsb_order"]["muddy_yellow_green_ratio"] == 1
    assert any("浊黄绿" in a for a in muddy["diagnostic_alerts"])
    border = solid((255, 0, 0))
    border[5:15, 5:15] = (100, 100, 100)
    assert diagnose(border)["hsb_order"]["center_vs_border"]["border_distraction_warning"]


def test_skin_threshold_and_opt_out():
    arr = solid((0, 0, 0), (10, 20))
    arr[0, 0] = (210, 160, 130)
    skin = diagnose(arr, include_skin=True)["skin_vitals"]
    assert skin["detected_skin_pixel_ratio"] == 0.005
    assert skin["mean_skin_rgb"] == [210.0, 160.0, 130.0]
    assert skin["highlight_skin_luma_255"] == 168.5
    assert skin["highlight_skin_sat"] == 0.381
    below = np.concatenate((arr, np.zeros((1, 20, 3), dtype=np.uint8)))
    assert "warning" in diagnose(below, include_skin=True)["skin_vitals"]
    assert "skin_vitals" not in diagnose(arr)
    assert "histograms_256" not in diagnose(arr, include_full_hist=False)


def test_histogram_gaps_and_raw_caveat_alerts():
    gap = diagnose(synthetic_cases()[10])
    assert gap["tone_profile"]["histogram_gaps"] == [{"start": 82, "end": 147, "width": 66}]
    assert any("过渡凹陷" in a for a in gap["diagnostic_alerts"])
    result = diagnostics.analyze_rgb(solid((255, 0, 0)), {"source_kind": "nef_embedded_preview"})
    glare = result["clipping_and_meltdown"]["perceptual_glare_vs_channel_clip"]
    assert glare["raw_preview_clip_caveat"]
    assert any("预览压缩假溢出" in a for a in result["diagnostic_alerts"])
    black = diagnose(solid((0, 0, 0)))
    assert any("红通道暗部左剪裁" in a for a in black["diagnostic_alerts"])
    assert any("死黑" in a for a in black["diagnostic_alerts"])


@pytest.mark.parametrize(
    "metric,below,above,fragment",
    [
        (
            "srgb_boundary_chromatic_piling_ratio",
            0.0149,
            0.015,
            "高彩度像素紧贴 sRGB 0/255 色域边界",
        ),
        ("max_highlight_hue_drift_deg", 11.99, 12.0, "高光相对中间调色相漂移达 12.0°"),
        ("shadow_local_chroma_noise_p90", 0.0249, 0.025, "暗部局部 Oklab 色度噪声"),
    ],
)
def test_oklab_alert_thresholds_have_positive_and_negative_cases(
    monkeypatch, metric, below, above, fragment
):
    oklab = diagnostics.compute_oklab_continuity(solid((128, 128, 128)))
    if metric == "shadow_local_chroma_noise_p90":
        oklab["shadow_L_le_028_pixel_ratio"] = 0.10
    oklab[metric] = below
    monkeypatch.setattr(diagnostics, "compute_oklab_continuity", lambda arr: oklab)
    below_alerts = diagnose(solid((128, 128, 128)))["diagnostic_alerts"]
    assert not any(fragment in alert for alert in below_alerts)
    oklab[metric] = above
    above_alerts = diagnose(solid((128, 128, 128)))["diagnostic_alerts"]
    assert any(fragment in alert for alert in above_alerts)


def test_reference_delta_and_alerts_are_preserved(tmp_path):
    src = save(tmp_path, solid((0, 0, 0)))
    ref = save(tmp_path, solid((255, 255, 255)), "reference.tiff")
    result = images.analyze(src, 64, None, reference=ref, include_skin=True)
    delta = result["reference_delta"]
    assert delta["reference_image"] == "reference.tiff"
    assert delta["median_luma_delta_ref_minus_src"] == 255
    assert delta["shadow_p02_rgb_delta_ref_minus_src"] == dict.fromkeys("RGB", 255.0)
    assert delta["five_zones_delta_ref_minus_src"] == {
        "blacks_0_25": -1.0,
        "shadows_26_75": 0.0,
        "midtones_76_180": 0.0,
        "highlights_181_230": 0.0,
        "whites_231_255": 1.0,
    }
    assert delta["mean_s_delta_ref_minus_src"] == 0
    assert len(result["reference_diagnosis_summary"]["diagnostic_alerts"]) == 3
    assert len(result["diagnostic_alerts"]) == 3


@pytest.mark.parametrize("case", range(12))
@pytest.mark.parametrize("include_skin,include_full_hist", [(False, False), (True, True)])
def test_differential_all_metrics_and_alerts(
    tmp_path, reference_script, case, include_skin, include_full_hist
):
    path = save(tmp_path, synthetic_cases()[case])
    expected = reference_script.analyze_single(path, 2048, include_skin, include_full_hist)
    actual = images.analyze(
        path, 2048, None, include_skin=include_skin, include_full_hist=include_full_hist
    )
    assert_reference_metrics(actual, expected)


@pytest.mark.parametrize(
    "name", ["photo.jpg", "photo.png", "photo.tiff", "photo.bmp", "photo.webp"]
)
@pytest.mark.parametrize("size", [1, 17, 2048])
def test_differential_decoding_orientation_downsampling(tmp_path, reference_script, name, size):
    arr = synthetic_cases()[-1]
    exif = Image.Exif()
    exif[274] = 6
    path = save(tmp_path, arr, name, exif=exif)
    actual = images.analyze(path, size, None, include_skin=True)
    expected = reference_script.analyze_single(path, size, True, True)
    assert_reference_metrics(actual, expected)
    assert actual["image_meta"]["downsampled"] == (size < max(arr.shape[:2]))


def test_differential_reference_delta(tmp_path, reference_script):
    src = save(tmp_path, synthetic_cases()[-1])
    ref = save(tmp_path, synthetic_cases()[9], "reference.png")
    actual = images.analyze(src, 17, None, reference=ref, include_skin=True)
    expected_src = reference_script.analyze_single(src, 17, True, True)
    expected_ref = reference_script.analyze_single(ref, 17, False, False)
    assert_reference_metrics(actual, expected_src)
    assert actual["reference_delta"] == reference_script.compute_reference_delta(
        expected_src, expected_ref
    )


@pytest.mark.parametrize("raw", [False, True])
def test_differential_normalized16_and_raw_warning(reference_script, monkeypatch, raw):
    arr16 = np.random.default_rng(7).integers(0, 65536, (41, 57, 3), dtype=np.uint16)
    arr = solid((255, 0, 0)) if raw else ((arr16.astype(np.uint32) + 128) // 257).astype(np.uint8)
    meta = {"source_kind": "nef_embedded_preview" if raw else "raster", "filename": "synthetic"}
    # Compare canonical RGB8 metrics, not the script's buggy uint16 loader.
    monkeypatch.setattr(reference_script, "load_rgb_image", lambda *a, **k: (arr, meta))
    expected = reference_script.analyze_single(Path("unused"), 2048, True, True)
    assert_reference_metrics(diagnostics.analyze_rgb(arr, meta, include_skin=True), expected)


@pytest.mark.parametrize("orientation", range(1, 9))
@pytest.mark.parametrize("name", ["image.png", "image.tiff", "image.jpg"])
def test_orientation_and_no_reencoding(tmp_path, monkeypatch, orientation, name):
    exif = Image.Exif()
    exif[274] = orientation
    path = save(tmp_path, synthetic_cases()[-1], name, exif=exif)
    before = path.read_bytes(), path.stat().st_mtime_ns
    with Image.open(path) as original:
        expected = ImageOps.exif_transpose(original).convert("RGB")
        expected.thumbnail((30, 30), Image.Resampling.LANCZOS)
        expected_result = diagnose(np.asarray(expected))
    monkeypatch.setattr(Image.Image, "save", lambda *a, **k: pytest.fail("must not reencode"))
    actual = images.analyze(path, 30, None)
    assert_metrics(actual, expected_result)
    meta = actual["image_meta"]
    assert meta["exif_orientation"] == orientation
    assert meta["orientation_applied"] == (orientation != 1)
    assert meta["analyzed_pixels"] <= 900 and meta["downsampled"]
    assert not meta["upscaled"] and meta["analysis_bit_depth"] == 8
    assert meta["numeric_domain"] == "encoded_RGB8_not_linear_light"
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("profile", [None, b"bad ICC", "srgb"])
def test_icc_is_explicitly_unapplied_for_reference_parity(tmp_path, profile):
    if profile == "srgb":
        profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    arr = synthetic_cases()[-1]
    path = save(tmp_path, arr, icc_profile=profile)
    result = images.analyze(path, 1024, None)
    assert_metrics(result, diagnose(arr))
    icc = result["image_meta"]["icc"]
    assert not icc["applied"] and icc["present"] == bool(profile)
    if profile:
        assert icc["valid"] == (profile != b"bad ICC")


@pytest.mark.parametrize(
    "name,dtype", [("gray.png", "<u2"), ("gray.tif", "<u2"), ("gray.tiff", ">u2")]
)
@pytest.mark.parametrize("orientation", [1, 6])
def test_gray16_full_range_never_saturates_at_255(tmp_path, name, dtype, orientation):
    values = [0, 128, 129, 255, 256, 257, 32767, 32768, 65278, 65535]
    arr = np.array([values, values[::-1]], dtype=dtype)
    exif = Image.Exif()
    exif[274] = orientation
    path = save(tmp_path, arr, name, exif=exif)
    normalized = ((arr.astype(np.uint32) + 128) // 257).astype(np.uint8)
    rgb = np.repeat(normalized[:, :, None], 3, axis=2)
    if orientation == 6:
        rgb = np.rot90(rgb, -1)
    result = images.analyze(path, 1024, None, include_skin=True)
    assert_metrics(result, diagnose(rgb, include_skin=True))
    meta = result["image_meta"]
    assert meta["source_bit_depth"] == 16
    assert meta["quantization"] == "uint16_full_range_round_nearest_div257"
    assert "high_bit_warning" in meta
    assert result["clipping_and_meltdown"]["per_channel"]["R"]["hard_clip_eq_255_ratio"] == 0.1


def rgb16_tiff(arr, endian="<", orientation=1, compression=1, offset_override=None):
    """Minimal deterministic TIFF fixture; each row is a separate strip."""
    height, width, _ = arr.shape
    entries = 11
    extra_start = 8 + 2 + entries * 12 + 4
    bits_offset = extra_start
    offsets_offset = bits_offset + 6
    counts_offset = offsets_offset + height * 4
    pixels_offset = counts_offset + height * 4
    row_bytes = width * 6
    offsets = [pixels_offset + y * row_bytes for y in range(height)]
    if offset_override is not None:
        offsets[0] = offset_override
    tags = [
        (256, 4, 1, width),
        (257, 4, 1, height),
        (258, 3, 3, bits_offset),
        (259, 3, 1, compression),
        (262, 3, 1, 2),
        (273, 4, height, offsets_offset if height > 1 else offsets[0]),
        (274, 3, 1, orientation),
        (277, 3, 1, 3),
        (278, 4, 1, 1),
        (279, 4, height, counts_offset if height > 1 else row_bytes),
        (284, 3, 1, 1),
    ]
    payload = (b"II" if endian == "<" else b"MM") + struct.pack(endian + "HIH", 42, 8, entries)
    for tag, kind, count, value in tags:
        inline = (
            struct.pack(endian + "H", value) + b"\0\0"
            if kind == 3 and count == 1
            else struct.pack(endian + "I", value)
        )
        payload += struct.pack(endian + "HHI", tag, kind, count) + inline
    payload += struct.pack(endian + "IHHH", 0, 16, 16, 16)
    payload += struct.pack(endian + "I" * height, *offsets)
    payload += struct.pack(endian + "I" * height, *([row_bytes] * height))
    return payload + arr.astype(endian + "u2").tobytes()


@pytest.mark.parametrize("endian", ["<", ">"])
@pytest.mark.parametrize("orientation", range(1, 9))
def test_rgb16_tiff_preserves_low_bytes_and_orientation(tmp_path, endian, orientation):
    arr = np.array(
        [
            [[255, 32768, 65535], [129, 128, 65278], [257, 257, 257]],
            [[65000, 1000, 128], [30000, 20000, 10000], [0, 0, 0]],
        ],
        dtype=np.uint16,
    )
    path = tmp_path / "rgb16.tif"
    path.write_bytes(rgb16_tiff(arr, endian, orientation))
    normalized = ((arr.astype(np.uint32) + 128) // 257).astype(np.uint8)
    expected = Image.fromarray(normalized)
    if orientation in images.TRANSPOSE:
        expected = expected.transpose(images.TRANSPOSE[orientation])
    result = images.analyze(path, 1024, None, include_skin=True)
    assert_metrics(result, diagnose(np.asarray(expected), include_skin=True))
    meta = result["image_meta"]
    assert meta["source_bit_depth"] == 16
    assert (meta["encoded_width"], meta["encoded_height"]) == (3, 2)


def test_rgb16_tiff_rejects_unsupported_compression_and_bad_offsets(tmp_path):
    path = tmp_path / "unsafe.tif"
    arr = np.full((2, 3, 3), 32768, dtype=np.uint16)
    path.write_bytes(rgb16_tiff(arr, compression=5))
    with pytest.raises(ValueError, match="无压缩"):
        images.analyze(path, 1024, None)
    path.write_bytes(rgb16_tiff(arr, offset_override=999999))
    with pytest.raises(ValueError, match="strip"):
        images.analyze(path, 1024, None)


def test_rgb16_png_is_rejected_not_silently_truncated(tmp_path):
    def chunk(kind, data):
        return (
            struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        )

    path = tmp_path / "rgb16.png"
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 16, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(b"\0" + struct.pack(">HHH", 32768, 129, 65535)))
        + chunk(b"IEND", b"")
    )
    with pytest.raises(ValueError, match="16-bit 多通道 PNG"):
        images.analyze(path, 64, None)


@pytest.mark.parametrize("dtype", [np.float32, np.int32])
def test_float_or_signed_tiff_rejected(tmp_path, dtype):
    path = save(tmp_path, np.full((4, 4), 1, dtype=dtype), "float.tif")
    with pytest.raises(ValueError, match="浮点/有符号"):
        images.analyze(path, 64, None)


def test_nef_safe_preview_fallback_source_and_raw_alerts(tmp_path):
    path = tmp_path / "synthetic.nef"
    path.write_bytes(b"synthetic raw container; never rendered")
    data = base64.b64decode(preview_bytes(solid((255, 0, 0)), "JPEG")["base64"])
    calls = []

    class FakeExifTool:
        def metadata_fd(self, pinned):
            assert pinned.read(images.MAX_FILE_BYTES) == path.read_bytes()
            return {"metadata": {"IFD0:Orientation": 6, "ExifIFD:ColorSpace": 1}}

        def preview_fd(self, pinned, tag):
            calls.append(tag)
            return b"corrupt" if tag == "JpgFromRaw" else data

    result = images.analyze(path, 64, FakeExifTool())
    assert calls == ["JpgFromRaw", "PreviewImage"]
    meta = result["image_meta"]
    assert meta["source_kind"] == "nef_embedded_preview"
    assert meta["source"] == "embedded:PreviewImage"
    assert meta["exif_orientation"] == 6 and meta["color_space"] == "sRGB (EXIF)"
    assert meta["xmp_applied"] is False and meta["rendered_by_lr"] is False
    assert result["clipping_and_meltdown"]["perceptual_glare_vs_channel_clip"][
        "raw_preview_clip_caveat"
    ]


@pytest.mark.parametrize("fmt", ["JPEG", "PNG"])
def test_rendered_preview_in_memory_with_reference(tmp_path, monkeypatch, fmt):
    arr = synthetic_cases()[-1]
    preview = preview_bytes(arr, fmt)
    ref = save(tmp_path, solid((100, 100, 100)))
    before = dict(preview)
    with Image.open(BytesIO(base64.b64decode(preview["base64"]))) as decoded:
        expected = diagnose(np.asarray(decoded.convert("RGB")), include_skin=True)
    monkeypatch.setattr(Image.Image, "save", lambda *a, **k: pytest.fail("must not write image"))
    result = images.analyze_rendered_preview(preview, 1024, None, include_skin=True, reference=ref)
    assert_metrics(result, expected)
    assert preview == before
    meta = result["image_meta"]
    assert meta["snapshot_token"] == preview["snapshot_token"]
    assert meta["rendered_by_lr"] is True and meta["source_kind"] == "lr_rendered_preview"
    assert meta["declared_color_space"] == "sRGB" and meta["xmp_applied"] is None
    assert "base64" not in json.dumps(result)
    assert "reference_delta" in result
    assert list(tmp_path.iterdir()) == [ref]


def test_rendered_gray16_and_orientation(tmp_path):
    arr = np.array([[0, 128, 129, 32768, 65535], [65535, 32768, 129, 128, 0]], dtype=np.uint16)
    exif = Image.Exif()
    exif[274] = 6
    path = save(tmp_path, arr, exif=exif)
    preview = preview_bytes(arr, exif=exif)
    result = images.analyze_rendered_preview(preview, 3, None)
    assert_metrics(result, images.analyze(path, 3, None))
    assert result["image_meta"]["source_bit_depth"] == 16
    assert result["image_meta"]["exif_orientation"] == 6
    assert result["image_meta"]["downsampled"]


@pytest.mark.parametrize(
    "key,value",
    [
        ("base64", "!not-base64"),
        ("base64", "你好"),
        ("base64", ""),
        ("base64", None),
        ("width", True),
        ("height", 0),
        ("width", 999999),
        ("width", 3),
        ("rendered_by_lr", False),
        ("rendered_by_lr", 1),
        ("snapshot_token", ""),
        ("snapshot_token", {}),
        ("color_space", None),
        ("color_space", "x" * 4097),
    ],
)
def test_invalid_render_receipts_rejected(key, value):
    preview = preview_bytes(solid((20, 30, 40)))
    preview[key] = value
    with pytest.raises(ValueError):
        images.analyze_rendered_preview(preview, 64, None)


@pytest.mark.parametrize("size", [0, -1, 2049, True, 1.5, "64", None])
def test_invalid_sizes_rejected_before_read(tmp_path, size):
    with pytest.raises(ValueError, match="size"):
        images.analyze(tmp_path / "missing.png", size, None)
    with pytest.raises(ValueError, match="size"):
        images.analyze_rendered_preview({}, size, None)


@pytest.mark.parametrize("option", ["include_skin", "include_full_hist"])
def test_boolean_options_not_coerced(tmp_path, option):
    with pytest.raises(ValueError, match="bool"):
        images.analyze(tmp_path / "missing.png", 64, None, **{option: 1})
    with pytest.raises(ValueError, match="bool"):
        images.analyze_rendered_preview({}, 64, None, **{option: 1})
    with pytest.raises(ValueError, match="bool"):
        diagnose(solid((0, 0, 0)), **{option: 1})


@pytest.mark.parametrize(
    "arr",
    [
        np.empty((0, 3, 3), dtype=np.uint8),
        np.zeros((3, 3), dtype=np.uint8),
        np.zeros((1, 1, 4), dtype=np.uint8),
        np.zeros((1, 1, 3), dtype=np.uint16),
        np.zeros((1, 1, 3), dtype=np.float32),
        None,
    ],
)
def test_core_rejects_implicit_dtype_or_shape_conversion(arr):
    with pytest.raises(ValueError, match="uint8"):
        diagnose(arr)


def test_core_analysis_pixel_limit(monkeypatch):
    monkeypatch.setattr(diagnostics, "MAX_ANALYSIS_PIXELS", 1)
    with pytest.raises(ValueError, match="有界"):
        diagnose(solid((0, 0, 0), (1, 2)))


@pytest.mark.parametrize("limit", ["MAX_DECODE_PIXELS", "MAX_DECODE_EDGE", "MAX_DECODE_BYTES"])
def test_predecode_limits(tmp_path, monkeypatch, limit):
    path = save(tmp_path, solid((10, 20, 30)))
    monkeypatch.setattr(images, limit, 10)
    monkeypatch.setattr(Image.Image, "convert", lambda *a, **k: pytest.fail("decoded oversized"))
    monkeypatch.setattr(
        PngImagePlugin.PngImageFile, "load", lambda *a, **k: pytest.fail("loaded oversized PNG")
    )
    with pytest.raises(ValueError, match="限制"):
        images.analyze(path, 64, None)


def test_payload_and_bomb_limits(tmp_path, monkeypatch):
    path = save(tmp_path, solid((10, 20, 30)))
    preview = preview_bytes(solid((10, 20, 30)))
    with monkeypatch.context() as patch:
        patch.setattr(images, "MAX_PAYLOAD_BYTES", 10)
        with pytest.raises(ValueError, match="载荷"):
            images.analyze(path, 64, None)
        with pytest.raises(ValueError, match="载荷"):
            images.analyze_rendered_preview(preview, 64, None)
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 250)
    with pytest.raises(Image.DecompressionBombWarning):
        images.analyze(path, 64, None)


def test_payload_postdecode_limit_before_image_open(monkeypatch):
    monkeypatch.setattr(images, "MAX_PAYLOAD_BYTES", 4)
    preview = dict(
        width=1,
        height=1,
        base64=base64.b64encode(b"12345").decode(),
        rendered_by_lr=True,
        color_space="sRGB",
        snapshot_token="offline",
    )
    monkeypatch.setattr(Image, "open", lambda *a, **k: pytest.fail("opened oversized payload"))
    with pytest.raises(ValueError, match="解码载荷"):
        images.analyze_rendered_preview(preview, 64, None)


def test_invalid_orientation_icc_size_cmyk_and_bad_reference(tmp_path, monkeypatch):
    exif = Image.Exif()
    exif[274] = 9
    path = save(tmp_path, solid((12, 34, 56)), exif=exif)
    with pytest.raises(ValueError, match="方向"):
        images.analyze(path, 64, None)
    path = save(tmp_path, solid((12, 34, 56)), icc_profile=b"invalid-profile")
    with monkeypatch.context() as patch:
        patch.setattr(images, "MAX_ICC_BYTES", 2)
        with pytest.raises(ValueError, match="ICC"):
            images.analyze(path, 64, None)
    cmyk = tmp_path / "cmyk.jpg"
    Image.new("CMYK", (3, 4)).save(cmyk)
    with pytest.raises(ValueError, match="非 RGB"):
        images.analyze(cmyk, 64, None)
    with pytest.raises(FileNotFoundError):
        images.analyze(path, 64, None, reference=tmp_path / "missing.png")


def test_bounded_file_rechecks_descriptor(tmp_path, monkeypatch):
    path = tmp_path / "sample.png"
    path.write_bytes(b"abcde")
    monkeypatch.setattr(images, "MAX_PAYLOAD_BYTES", 4)
    with pytest.raises(ValueError, match="载荷"):
        images._bounded_payload(path)


def test_resolved_suffix_is_checked(tmp_path):
    target = tmp_path / "not-image.txt"
    target.write_bytes(b"not an image")
    link = tmp_path / "image.png"
    link.symlink_to(target)
    with pytest.raises(ValueError, match="解析后"):
        images.analyze(link, 64, None)


def test_corrupt_mismatched_animated_and_unsafe_paths(tmp_path):
    path = tmp_path / "bad.png"
    path.write_bytes(b"broken")
    with pytest.raises(OSError):
        images.analyze(path, 64, None)
    Image.new("RGB", (2, 2)).save(path, "JPEG")
    with pytest.raises(ValueError, match="格式"):
        images.analyze(path, 64, None)
    Image.new("RGB", (2, 2)).save(
        path, "PNG", save_all=True, append_images=[Image.new("RGB", (2, 2), "red")]
    )
    with pytest.raises(ValueError, match="多帧"):
        images.analyze(path, 64, None)
    with pytest.raises(ValueError, match="绝对"):
        images.analyze(Path("relative.png"), 64, None)
    with pytest.raises(ValueError, match="格式"):
        images.analyze(tmp_path / "catalog.lrcat", 64, None)
    directory = tmp_path / "directory.png"
    directory.mkdir()
    with pytest.raises(ValueError, match="普通文件"):
        images.analyze(directory, 64, None)


def test_alpha_discard_is_explicit_and_deterministic(tmp_path):
    arr = np.array([[[255, 0, 0, 0], [0, 255, 0, 128]]], dtype=np.uint8)
    path = save(tmp_path, arr)
    result = images.analyze(path, 64, None)
    assert_metrics(result, diagnose(arr[:, :, :3]))
    assert result["image_meta"]["alpha_policy"] == "discard_without_compositing"
