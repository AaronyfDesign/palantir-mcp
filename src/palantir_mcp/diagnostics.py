"""Deterministic RGB8 image diagnostic metrics (wire schema ``miril-diag-v1.2``).

Self-contained NumPy implementation: no external subprocesses, image I/O, or
third-party AGPL code. Preserves float32 operations, NumPy linear percentiles,
round-to-even, and Oklab continuity thresholds. Rec.709 here is NOT linear-light
scene luminance.
"""

import base64
import binascii
import math
import re
from io import BytesIO
from typing import Any

import numpy as np

DIAGNOSIS_SCHEMA_VERSION = "miril-diag-v1.2"
DEFAULT_DIAGNOSIS_MAX_EDGE = 1280
MAX_ANALYSIS_PIXELS = 2048 * 2048

_DATA_URI_PREFIX_RE = re.compile(r"^data:image/[a-zA-Z0-9.+-]+;base64,", re.IGNORECASE)


def infer_shadow_cast(p_low: dict[str, float]) -> dict[str, Any]:
    """Infer missing-channel complementary color at the shadow endpoint."""
    r, g, b = p_low["R"], p_low["G"], p_low["B"]
    mean_v = (r + g + b) / 3.0
    diffs = {"R": round(r - mean_v, 2), "G": round(g - mean_v, 2), "B": round(b - mean_v, 2)}
    ordered = sorted(diffs.items(), key=lambda kv: kv[1])
    lowest_ch, lowest_val = ordered[0]
    second_ch, second_val = ordered[1]
    spread = ordered[2][1] - lowest_val
    if spread < 3.0:
        cast = "neutral"
        explanation = "三通道在阴影左端接近对齐，无明显暗部偏色"
    elif lowest_ch == "R":
        if second_ch == "G" and second_val < -1.5:
            cast = "cyan_blue"
            explanation = "红通道最左突出且绿通道偏低（缺红少绿），阴影呈青蓝色"
        elif diffs["G"] > 1.5:
            cast = "blue_cyan_green"
            explanation = "红通道最左突出而绿通道较高（缺红多绿），阴影呈清冷青绿/蓝青"
        else:
            cast = "cyan"
            explanation = "红通道最左突出（阴影缺红），阴影呈青色"
    elif lowest_ch == "B":
        if second_ch == "R" and second_val < -1.5:
            cast = "olive_yellow_green"
            explanation = "蓝通道最左突出且红通道偏低（缺蓝少红），阴影呈橄榄黄绿色"
        else:
            cast = "warm_yellow"
            explanation = "蓝通道最左突出（阴影缺蓝），阴影呈暖黄色"
    else:
        cast = "magenta_warm"
        explanation = "绿通道最左突出（阴影缺绿），阴影呈品红/暖紫色"
    return {
        "p02_rgb": p_low,
        "deviation_from_mean": diffs,
        "leftmost_missing_channel": lowest_ch,
        "spread": round(float(spread), 2),
        "inferred_cast": cast,
        "explanation": explanation,
    }


def infer_highlight_cast(p_high: dict[str, float]) -> dict[str, Any]:
    """Infer the directly dominant channel at the highlight endpoint."""
    r, g, b = p_high["R"], p_high["G"], p_high["B"]
    mean_v = (r + g + b) / 3.0
    diffs = {"R": round(r - mean_v, 2), "G": round(g - mean_v, 2), "B": round(b - mean_v, 2)}
    ordered = sorted(diffs.items(), key=lambda kv: kv[1], reverse=True)
    top_ch, top_val = ordered[0]
    second_ch, second_val = ordered[1]
    spread = top_val - ordered[2][1]
    if spread < 3.0:
        cast = "neutral_white"
        explanation = "三通道在高光右端接近对齐，高光呈中性白"
    elif top_ch == "R":
        if second_ch == "G" and second_val > 0.5:
            cast = "amber_warm_yellow"
            explanation = "红通道最右突出且绿通道靠右，高光呈琥珀暖黄/米白"
        else:
            cast = "warm_red_orange"
            explanation = "红通道最右突出，高光偏暖橙红"
    elif top_ch == "B":
        if second_ch == "G" and second_val > 0.5:
            cast = "cool_cyan_white"
            explanation = "蓝与绿通道靠右，高光呈清冷青白"
        else:
            cast = "cool_blue"
            explanation = "蓝通道最右突出，高光偏冷蓝"
    else:
        cast = "green_tint"
        explanation = "绿通道最右突出，高光偏绿"
    return {
        "p98_rgb": p_high,
        "deviation_from_mean": diffs,
        "rightmost_dominant_channel": top_ch,
        "spread": round(float(spread), 2),
        "inferred_cast": cast,
        "explanation": explanation,
    }


def detect_histogram_gaps(hist: np.ndarray, total: int) -> list[dict[str, int]]:
    nz = np.where(hist > total * 0.0005)[0]
    if len(nz) < 2:
        return []
    lo, hi = int(nz[0]), int(nz[-1])
    if hi - lo < 40:
        return []
    kernel = np.ones(5, dtype=np.float64) / 5.0
    smooth = np.convolve(hist.astype(np.float64), kernel, mode="same")
    active = smooth[lo : hi + 1]
    # Ignore empty bins so a two-peak histogram cannot produce a zero median.
    positive_active = active[active > 0]
    if positive_active.size == 0:
        return []
    threshold = float(np.percentile(positive_active, 50)) * 0.12
    gaps: list[dict[str, int]] = []
    in_gap = False
    start = 0
    for idx in range(lo + 10, hi - 9):
        if smooth[idx] < threshold:
            if not in_gap:
                in_gap = True
                start = idx
        elif in_gap:
            if idx - start >= 12:
                gaps.append({"start": start, "end": idx - 1, "width": idx - start})
            in_gap = False
    if in_gap and (hi - 9 - start) >= 12:
        gaps.append({"start": start, "end": hi - 10, "width": hi - 9 - start})
    return gaps


def classify_tone(
    median_luma: float, p02: float, p98: float, zones: dict[str, float]
) -> dict[str, str]:
    span = p98 - p02
    dark_share = zones["blacks_0_25"] + zones["shadows_26_75"]
    bright_share = zones["highlights_181_230"] + zones["whites_231_255"]
    if span < 145 and p02 > 18 and p98 < 230:
        return {
            "tone_class": "flat_gray_low_contrast",
            "label": "松散灰片 / 低反差",
            "guidance": "两端大量留空、动态范围松散；宜先立黑白场边界与中位数支点曲线，再释放色彩",
        }
    if median_luma < 105:
        if p98 >= 215 or bright_share >= 0.08:
            return {
                "tone_class": "low_long_key",
                "label": "低长调",
                "guidance": "主体偏暗但具备强高光峰，戏剧反差大；严禁绕 128 中心拉传统 S 曲线，"
                "应锁定低位中位数 M 为支点",
            }
        return {
            "tone_class": "low_medium_key",
            "label": "低中调 / 电影哑光感",
            "guidance": "整体偏暗且白点收敛；保持内敛暗部与温和冷暖对冲，避免硬拉白场破坏氛围",
        }
    if median_luma > 165 and bright_share >= 0.35:
        return {
            "tone_class": "high_key_airy",
            "label": "通透高调",
            "guidance": "像素重心偏右；重点守护单通道 255 熔断余量，暗部少量收实透气",
        }
    if dark_share > 0.45 and bright_share > 0.25:
        return {
            "tone_class": "high_dynamic_range_split",
            "label": "大光比双端拥挤",
            "guidance": "暗部与高光同时堆积；一级先适度降 Contrast 做灰保留全频段信息，"
            "再分层重建反差",
        }
    return {
        "tone_class": "balanced_mid_key",
        "label": "中中调 / 平衡影调",
        "guidance": "亮度分布均衡；围绕中位数 M 建立温和主反差，把重心放在色彩秩序与空间层次",
    }


def compute_hsb_and_order(arr: np.ndarray, include_skin: bool) -> tuple[dict, dict | None]:
    f = arr.astype(np.float32) / 255.0
    r, g, b = f[:, :, 0], f[:, :, 1], f[:, :, 2]
    cmax = np.maximum(np.maximum(r, g), b)
    cmin = np.minimum(np.minimum(r, g), b)
    delta = cmax - cmin
    hue = np.zeros_like(cmax)
    nz = delta > 1e-6
    r_dom = nz & (cmax == r)
    g_dom = nz & (cmax == g) & (~r_dom)
    b_dom = nz & (~r_dom) & (~g_dom)
    hue[r_dom] = (60.0 * (((g[r_dom] - b[r_dom]) / delta[r_dom]) % 6.0)) % 360.0
    hue[g_dom] = (60.0 * (((b[g_dom] - r[g_dom]) / delta[g_dom]) + 2.0)) % 360.0
    hue[b_dom] = (60.0 * (((r[b_dom] - g[b_dom]) / delta[b_dom]) + 4.0)) % 360.0
    sat = np.zeros_like(cmax)
    pos_max = cmax > 1e-6
    sat[pos_max] = delta[pos_max] / cmax[pos_max]
    bri = cmax
    buckets = [
        ("Red", lambda h: (h >= 345) | (h < 15)),
        ("Orange", lambda h: (h >= 15) & (h < 45)),
        ("Yellow", lambda h: (h >= 45) & (h < 75)),
        ("Green", lambda h: (h >= 75) & (h < 155)),
        ("Aqua", lambda h: (h >= 155) & (h < 195)),
        ("Blue", lambda h: (h >= 195) & (h < 255)),
        ("Purple", lambda h: (h >= 255) & (h < 295)),
        ("Magenta", lambda h: (h >= 295) & (h < 345)),
    ]
    chromatic = (sat >= 0.12) & (bri >= 0.08)
    total_px = float(arr.shape[0] * arr.shape[1])
    chromatic_ratio = float(np.mean(chromatic))
    clusters: list[dict[str, Any]] = []
    for name, fn in buckets:
        mask = chromatic & fn(hue)
        cnt = int(np.sum(mask))
        share = cnt / total_px
        if share < 0.01:
            continue
        mean_rgb = [round(float(np.mean(arr[:, :, i][mask])), 1) for i in range(3)]
        mean_cmin = round(float(np.mean(cmin[mask]) * 255.0), 1)
        mean_sat = round(float(np.mean(sat[mask])), 3)
        mean_bri = round(float(np.mean(bri[mask])), 3)
        risk = "high" if mean_cmin >= 45 else ("moderate" if mean_cmin >= 18 else "low")
        clusters.append(
            {
                "hue_bucket": name,
                "pixel_ratio": round(share, 4),
                "mean_rgb": mean_rgb,
                "mean_s_formula": mean_sat,
                "mean_b": mean_bri,
                "mean_channel_min_255": mean_cmin,
                "hsl_luminance_drop_desat_risk": risk,
            }
        )
    clusters.sort(key=lambda x: x["pixel_ratio"], reverse=True)
    muddy_yg_mask = (
        (hue >= 50)
        & (hue <= 115)
        & (sat >= 0.18)
        & (sat <= 0.62)
        & (bri >= 0.18)
        & (bri <= 0.72)
        & (arr[:, :, 0].astype(np.float32) >= arr[:, :, 1].astype(np.float32) * 0.62)
        & (arr[:, :, 2].astype(np.float32) >= 35)
    )
    muddy_ratio = round(float(np.mean(muddy_yg_mask)), 4)
    h_px, w_px = arr.shape[:2]
    y0, y1 = h_px // 4, max((3 * h_px) // 4, (h_px // 4) + 1)
    x0, x1 = w_px // 4, max((3 * w_px) // 4, (w_px // 4) + 1)
    center_mask = np.zeros((h_px, w_px), dtype=bool)
    center_mask[y0:y1, x0:x1] = True
    border_mask = ~center_mask
    center_b = round(float(np.mean(bri[center_mask])), 3)
    border_b = round(float(np.mean(bri[border_mask])), 3) if np.any(border_mask) else center_b
    center_s = round(float(np.mean(sat[center_mask])), 3)
    border_s = round(float(np.mean(sat[border_mask])), 3) if np.any(border_mask) else center_s
    meltdown_mask = (bri >= 0.85) & (sat >= 0.75)
    meltdown_ratio = round(float(np.mean(meltdown_mask)), 4)
    dominant_hue = clusters[0]["hue_bucket"] if clusters else "Achromatic"
    competing_hues = [c["hue_bucket"] for c in clusters if c["pixel_ratio"] >= 0.12]
    hsb_order = {
        "chromatic_pixel_ratio": round(chromatic_ratio, 4),
        "global_mean_s_formula": round(float(np.mean(sat)), 3),
        "global_mean_b": round(float(np.mean(bri)), 3),
        "dominant_hue_bucket": dominant_hue,
        "competing_major_hues_ge_12pct": competing_hues,
        "single_dominant_hue_ok": len(competing_hues) <= 2,
        "hue_clusters": clusters,
        "muddy_yellow_green_ratio": muddy_ratio,
        "meltdown_high_b_high_s_ratio": meltdown_ratio,
        "center_vs_border": {
            "center_mean_b": center_b,
            "border_mean_b": border_b,
            "b_diff_center_minus_border": round(center_b - border_b, 3),
            "center_mean_s": center_s,
            "border_mean_s": border_s,
            "s_diff_center_minus_border": round(center_s - border_s, 3),
            "border_distraction_warning": bool(
                border_s - center_s > 0.08 or border_b - center_b > 0.12
            ),
        },
    }
    skin_vitals = None
    if include_skin:
        skin_mask = (
            (hue >= 5)
            & (hue <= 42)
            & (sat >= 0.12)
            & (sat <= 0.65)
            & (bri >= 0.25)
            & (arr[:, :, 0] > arr[:, :, 1])
            & (arr[:, :, 1] > arr[:, :, 2])
        )
        skin_ratio = float(np.mean(skin_mask))
        if skin_ratio >= 0.005:
            skin_rgb = arr[skin_mask]
            skin_b, skin_s = bri[skin_mask], sat[skin_mask]
            hi_thresh = float(np.percentile(skin_b, 85))
            hi_mask = skin_b >= hi_thresh
            hi_rgb = skin_rgb[hi_mask]
            hi_luma_255 = round(
                float(
                    np.mean(0.2126 * hi_rgb[:, 0] + 0.7152 * hi_rgb[:, 1] + 0.0722 * hi_rgb[:, 2])
                ),
                1,
            )
            lo_thresh = float(np.percentile(skin_b, 30))
            lo_sat = round(float(np.mean(skin_s[skin_b <= lo_thresh])), 3)
            hi_sat = round(float(np.mean(skin_s[hi_mask])), 3)
            skin_vitals = {
                "detected_skin_pixel_ratio": round(skin_ratio, 4),
                "mean_skin_rgb": [round(float(np.mean(skin_rgb[:, i])), 1) for i in range(3)],
                "highlight_skin_mean_rgb": [
                    round(float(np.mean(hi_rgb[:, i])), 1) for i in range(3)
                ],
                "highlight_skin_luma_255": hi_luma_255,
                "target_airy_luma_band": [210, 230],
                "highlight_skin_sat": hi_sat,
                "shadow_transition_skin_sat": lo_sat,
                "suggest_sat_down_vibrance_up_hedge": bool(
                    lo_sat - hi_sat >= 0.08 or lo_sat >= 0.42
                ),
            }
        else:
            skin_vitals = {
                "detected_skin_pixel_ratio": round(skin_ratio, 4),
                "warning": "未检测到显著肤色像素集群，请确认是否为人像或光线存在严重偏色",
            }
    return hsb_order, skin_vitals


def compute_oklab_continuity(arr: np.ndarray) -> dict[str, Any]:
    """Measure highlight roll-off, gamut piling, hue drift and shadow chroma noise."""
    f = arr.astype(np.float32) / 255.0
    # Exact sRGB EOTF -> linear RGB.
    lin = np.where(f <= 0.04045, f / 12.92, np.power((f + 0.055) / 1.055, 2.4)).astype(np.float32)
    r, g, b = lin[:, :, 0], lin[:, :, 1], lin[:, :, 2]

    # Björn Ottosson (2020) linear sRGB -> LMS -> Oklab.
    l_cone = 0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b
    m_cone = 0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b
    s_cone = 0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b
    l_c = np.cbrt(np.maximum(l_cone, 0.0))
    m_c = np.cbrt(np.maximum(m_cone, 0.0))
    s_c = np.cbrt(np.maximum(s_cone, 0.0))
    ok_l = 0.2104542553 * l_c + 0.7936177850 * m_c - 0.0040720468 * s_c
    ok_a = 1.9779984951 * l_c - 2.4285922050 * m_c + 0.4505937099 * s_c
    ok_b = 0.0259040371 * l_c + 0.7827717662 * m_c - 0.8086757660 * s_c
    ok_c = np.hypot(ok_a, ok_b)
    ok_h = (np.degrees(np.arctan2(ok_b, ok_a)) + 360.0) % 360.0

    # Highlight chromaticity roll-off vs midtone chroma.
    mid_mask = (ok_l >= 0.35) & (ok_l <= 0.72)
    hi_mask = ok_l >= 0.82
    mid_mean_c = round(float(np.mean(ok_c[mid_mask])), 4) if np.any(mid_mask) else 0.0
    hi_mean_c = round(float(np.mean(ok_c[hi_mask])), 4) if np.any(hi_mask) else 0.0
    hi_to_mid_c_ratio = round(hi_mean_c / max(mid_mean_c, 1e-4), 3) if np.any(hi_mask) else 0.0
    hi_high_c_piling = round(float(np.mean((ok_l >= 0.82) & (ok_c >= 0.14))), 4)

    # High chroma pressed against the encoded sRGB 0/255 gamut wall.
    max_u8 = np.maximum(np.maximum(arr[:, :, 0], arr[:, :, 1]), arr[:, :, 2])
    min_u8 = np.minimum(np.minimum(arr[:, :, 0], arr[:, :, 1]), arr[:, :, 2])
    boundary_piling = round(float(np.mean((ok_c >= 0.14) & ((max_u8 >= 250) | (min_u8 <= 3)))), 4)

    # Highlight-vs-midtone Oklab hue drift across six perceptual sectors.
    sectors = [
        ("Red_Orange_0_60", 0.0, 60.0),
        ("Yellow_Green_60_120", 60.0, 120.0),
        ("Green_Cyan_120_180", 120.0, 180.0),
        ("Cyan_Blue_180_240", 180.0, 240.0),
        ("Blue_Purple_240_300", 240.0, 300.0),
        ("Purple_Magenta_300_360", 300.0, 360.0),
    ]
    total_px = float(ok_l.size)
    sector_drifts: list[dict[str, Any]] = []
    max_drift = 0.0
    for name, lo_deg, hi_deg in sectors:
        in_sec = (ok_h >= lo_deg) & (ok_h < hi_deg)
        m_sec = in_sec & (ok_l >= 0.35) & (ok_l <= 0.72) & (ok_c >= 0.06)
        h_sec = in_sec & (ok_l >= 0.80) & (ok_c >= 0.05)
        m_share = float(np.sum(m_sec)) / total_px
        h_share = float(np.sum(h_sec)) / total_px
        if m_share < 0.005 or h_share < 0.002:
            continue
        m_ang = np.radians(ok_h[m_sec])
        h_ang = np.radians(ok_h[h_sec])
        m_mean = float(
            np.degrees(np.arctan2(np.mean(np.sin(m_ang)), np.mean(np.cos(m_ang)))) % 360.0
        )
        h_mean = float(
            np.degrees(np.arctan2(np.mean(np.sin(h_ang)), np.mean(np.cos(h_ang)))) % 360.0
        )
        signed_diff = ((h_mean - m_mean + 180.0) % 360.0) - 180.0
        abs_diff = round(abs(signed_diff), 2)
        if abs_diff > max_drift:
            max_drift = abs_diff
        sector_drifts.append(
            {
                "sector": name,
                "midtone_mean_hue_deg": round(m_mean, 1),
                "highlight_mean_hue_deg": round(h_mean, 1),
                "signed_drift_deg": round(signed_diff, 2),
                "abs_drift_deg": abs_diff,
            }
        )

    # 3x3 local Oklab a,b deviation for L <= 0.28; tiny images have no interior.
    shadow_mask = ok_l <= 0.28
    shadow_share = round(float(np.mean(shadow_mask)), 4)
    shadow_chroma_mad = 0.0
    shadow_chroma_p90 = 0.0
    if ok_a.shape[0] >= 3 and ok_a.shape[1] >= 3 and np.any(shadow_mask[1:-1, 1:-1]):

        def _box3(mat: np.ndarray) -> np.ndarray:
            return (
                mat[:-2, :-2]
                + mat[:-2, 1:-1]
                + mat[:-2, 2:]
                + mat[1:-1, :-2]
                + mat[1:-1, 1:-1]
                + mat[1:-1, 2:]
                + mat[2:, :-2]
                + mat[2:, 1:-1]
                + mat[2:, 2:]
            ) / 9.0

        da = ok_a[1:-1, 1:-1] - _box3(ok_a)
        db = ok_b[1:-1, 1:-1] - _box3(ok_b)
        chroma_dev = np.hypot(da, db)[shadow_mask[1:-1, 1:-1]]
        shadow_chroma_mad = round(float(np.median(chroma_dev)), 5)
        shadow_chroma_p90 = round(float(np.percentile(chroma_dev, 90)), 5)

    # v1.2 residual aggregate: preserve the exact operation and rounding
    # order of the authoritative diagnostic, including achromatic hue validity.
    chroma_sum = float(np.sum(ok_c))
    if chroma_sum > 1e-8:
        hue_rad = np.radians(ok_h)
        mean_hue = float(
            np.degrees(
                np.arctan2(
                    np.sum(np.sin(hue_rad) * ok_c),
                    np.sum(np.cos(hue_rad) * ok_c),
                )
            )
            % 360.0
        )
    else:
        mean_hue = 0.0
    mean_chroma = float(np.mean(ok_c))

    return {
        "mean_L": round(float(np.mean(ok_l)), 5),
        "mean_a": round(float(np.mean(ok_a)), 5),
        "mean_b": round(float(np.mean(ok_b)), 5),
        "mean_chroma": round(mean_chroma, 5),
        "chroma_weighted_mean_hue_deg": round(mean_hue, 2),
        "mean_hue_valid": bool(chroma_sum > 1e-8),
        "midtone_mean_chroma": mid_mean_c,
        "highlight_mean_chroma": hi_mean_c,
        "highlight_to_midtone_chroma_ratio": hi_to_mid_c_ratio,
        "highlight_high_chroma_piling_ratio": hi_high_c_piling,
        "srgb_boundary_chromatic_piling_ratio": boundary_piling,
        "max_highlight_hue_drift_deg": round(max_drift, 2),
        "highlight_hue_drift_by_sector": sector_drifts,
        "shadow_L_le_028_pixel_ratio": shadow_share,
        "shadow_local_chroma_noise_mad": shadow_chroma_mad,
        "shadow_local_chroma_noise_p90": shadow_chroma_p90,
        "shadow_local_chroma_noise_ratio": round(shadow_chroma_p90 / max(mean_chroma, 0.01), 5),
    }


def analyze_rgb(
    arr: np.ndarray, meta: dict, *, include_skin: bool = False, include_full_hist: bool = True
) -> dict:
    """Analyze already oriented/normalized RGB; never silently coerce high-bit input."""
    if (
        not isinstance(arr, np.ndarray)
        or arr.dtype != np.uint8
        or arr.ndim != 3
        or arr.shape[2] != 3
        or not 0 < arr.shape[0] * arr.shape[1] <= MAX_ANALYSIS_PIXELS
    ):
        raise ValueError("诊断需要非空、有界的 uint8 H×W×3 RGB 数组")
    if type(include_skin) is not bool or type(include_full_hist) is not bool:
        raise ValueError("include_skin/include_full_hist 必须是 bool")
    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    luma_f = (
        0.2126 * r.astype(np.float32)
        + 0.7152 * g.astype(np.float32)
        + 0.0722 * b.astype(np.float32)
    )
    luma_u8 = np.clip(np.rint(luma_f), 0, 255).astype(np.uint8)
    total = int(luma_u8.size)
    luma_hist = np.bincount(luma_u8.ravel(), minlength=256)
    r_hist = np.bincount(r.ravel(), minlength=256)
    g_hist = np.bincount(g.ravel(), minlength=256)
    b_hist = np.bincount(b.ravel(), minlength=256)
    median_luma = round(float(np.median(luma_u8)), 2)
    mean_luma = round(float(np.mean(luma_f)), 2)
    p005, p02, p10, p25, p50, p75, p90, p98, p995 = [
        round(float(x), 2) for x in np.percentile(luma_u8, [0.5, 2, 10, 25, 50, 75, 90, 98, 99.5])
    ]
    zones = {
        "blacks_0_25": round(float(np.sum(luma_hist[0:26])) / total, 4),
        "shadows_26_75": round(float(np.sum(luma_hist[26:76])) / total, 4),
        "midtones_76_180": round(float(np.sum(luma_hist[76:181])) / total, 4),
        "highlights_181_230": round(float(np.sum(luma_hist[181:231])) / total, 4),
        "whites_231_255": round(float(np.sum(luma_hist[231:256])) / total, 4),
    }
    gaps = detect_histogram_gaps(luma_hist, total)
    tone_class = classify_tone(median_luma, p02, p98, zones)
    h_img, w_img = luma_u8.shape
    roi_y0, roi_y1 = h_img // 4, max(h_img // 4 + 1, (3 * h_img) // 4)
    roi_x0, roi_x1 = w_img // 4, max(w_img // 4 + 1, (3 * w_img) // 4)
    center_roi_median = round(float(np.median(luma_u8[roi_y0:roi_y1, roi_x0:roi_x1])), 2)
    median_gap_abs = round(abs(center_roi_median - median_luma), 2)
    dark_mass = zones["blacks_0_25"] + zones["shadows_26_75"]
    bright_mass = zones["highlights_181_230"] + zones["whites_231_255"]
    mid_mass = zones["midtones_76_180"]
    dual_peak_valley = bool(dark_mass >= 0.25 and bright_mass >= 0.20 and mid_mass <= 0.35)
    bimodal_detected = bool(
        dual_peak_valley or (median_gap_abs >= 30.0 and (dark_mass >= 0.30 or bright_mass >= 0.25))
    )
    bimodal_analysis = {
        "bimodal_detected": bimodal_detected,
        "dual_peak_mid_valley": dual_peak_valley,
        "center_roi_median_luma": center_roi_median,
        "median_gap_abs": median_gap_abs,
        "recommended_subject_roi_pivot": int(round(center_roi_median)),
        "recommended_pivot_strategy": "subject_roi_median" if bimodal_detected else "global_median",
    }
    ch_stats: dict[str, dict[str, float]] = {}
    for ch_name, ch_arr in (("R", r), ("G", g), ("B", b)):
        qs = np.percentile(ch_arr, [0.5, 2, 50, 98, 99.5])
        ch_stats[ch_name] = {
            "p005": round(float(qs[0]), 2),
            "p02": round(float(qs[1]), 2),
            "p50": round(float(qs[2]), 2),
            "p98": round(float(qs[3]), 2),
            "p995": round(float(qs[4]), 2),
            "span_p02_p98": round(float(qs[3] - qs[1]), 2),
        }
    r_span = max(ch_stats["R"]["span_p02_p98"], 1.0)
    span_ratios = {
        "R": 1.0,
        "G": round(ch_stats["G"]["span_p02_p98"] / r_span, 3),
        "B": round(ch_stats["B"]["span_p02_p98"] / r_span, 3),
    }
    shadow_bias = infer_shadow_cast({k: ch_stats[k]["p02"] for k in ("R", "G", "B")})
    highlight_bias = infer_highlight_cast({k: ch_stats[k]["p98"] for k in ("R", "G", "B")})
    clipping = {}
    for ch_name, ch_arr in (("R", r), ("G", g), ("B", b)):
        clipping[ch_name] = {
            "left_clip_le_2_ratio": round(float(np.mean(ch_arr <= 2)), 4),
            "near_white_ge_245_ratio": round(float(np.mean(ch_arr >= 245)), 4),
            "hard_clip_eq_255_ratio": round(float(np.mean(ch_arr == 255)), 4),
        }
    max_rgb_u8 = np.maximum(np.maximum(r, g), b)
    min_rgb_u8 = np.minimum(np.minimum(r, g), b)
    max_rgb_f = max_rgb_u8.astype(np.float32)
    sat_ratio_f = np.where(
        max_rgb_u8 > 0,
        (max_rgb_f - min_rgb_u8.astype(np.float32)) / np.maximum(max_rgb_f, 1.0),
        0.0,
    )
    raw_preview_clip_caveat = bool(str(meta.get("source_kind", "")).endswith("_embedded_preview"))
    perceptual_glare_vs_channel_clip = {
        "channel_max_ceiling_ge_245_ratio": round(float(np.mean(max_rgb_u8 >= 245)), 4),
        "perceptual_high_luma_high_sat_ratio": round(
            float(np.mean((luma_f >= 210.0) & (sat_ratio_f >= 0.70))), 4
        ),
        "raw_preview_clip_caveat": raw_preview_clip_caveat,
    }
    hsb_order, skin_vitals = compute_hsb_and_order(arr, include_skin=include_skin)
    oklab_continuity = compute_oklab_continuity(arr)
    alerts: list[str] = []
    if bimodal_detected:
        alerts.append(
            f"直方图呈强双峰或中心/全局明显分离（全局 M={median_luma}，"
            f"中心主体 ROI 中位数={center_roi_median}），切忌机械用全图 M 拉单条全局对比曲线，"
            "建议改用主体 ROI 中位数或蒙版分区控光"
        )
    elif median_luma < 110:
        alerts.append(
            f"像素亮度中位数偏低（M={median_luma}），建立主对比曲线时应锚定 "
            f"({int(round(median_luma))}, {int(round(median_luma))}) 支点，"
            "禁止直接绕 128 中心拉 S 曲线"
        )
    if clipping["R"]["left_clip_le_2_ratio"] >= 0.02:
        alerts.append(
            f"红通道暗部左剪裁已达 {clipping['R']['left_clip_le_2_ratio'] * 100:.2f}%，"
            "阴影区谨慎继续注入青色以防红通道彻底撞 0"
        )
    any_hard_clip = False
    for ch_name in ("R", "G", "B"):
        if clipping[ch_name]["hard_clip_eq_255_ratio"] >= 0.015:
            any_hard_clip = True
            alerts.append(
                f"{ch_name} 通道已存在 {clipping[ch_name]['hard_clip_eq_255_ratio'] * 100:.2f}% "
                "硬溢出（=255），高光区严控饱和度防止视觉熔断"
            )
    if raw_preview_clip_caveat and any_hard_clip:
        alerts.append(
            "当前诊断基于 RAW 机内 8-bit 嵌入预览，右端 =255 溢出可能包含预览压缩假溢出，"
            "14-bit RAW 在 Lightroom 16-bit 线性空间中通常仍保留高光余量"
        )
    if hsb_order["meltdown_high_b_high_s_ratio"] >= 0.01:
        glare_ratio = perceptual_glare_vs_channel_clip["perceptual_high_luma_high_sat_ratio"]
        alerts.append(
            f"高明度×高饱和过载像素占 {hsb_order['meltdown_high_b_high_s_ratio'] * 100:.2f}%"
            "（Rec.709 真实高光刺眼占比 "
            f"{glare_ratio * 100:.2f}%），"
            "治理刺眼色请严格按「降明度 → 偏邻近色 → 最后减饱和」执行"
        )
    if hsb_order["muddy_yellow_green_ratio"] >= 0.05:
        alerts.append(
            f"检测到 {hsb_order['muddy_yellow_green_ratio'] * 100:.2f}% 浊黄绿通道拉扯区，"
            "切忌一刀切全局降温，宜用校准与 HSL 色相归拢清理干扰通道"
        )
    if gaps:
        alerts.append(
            f"直方图存在 {len(gaps)} 处明显过渡凹陷区间，避免单一全局对比硬拉，"
            "可结合局部渐变或区域曲线补齐过渡"
        )
    if zones["blacks_0_25"] >= 0.15 and p02 <= 4:
        alerts.append(
            "暗部大面积逼近死黑（p02<=4），死黑区域无法精准承接阴影着色，若需暗部染色须预留亮度余量"
        )
    if oklab_continuity["srgb_boundary_chromatic_piling_ratio"] >= 0.015:
        piling = oklab_continuity["srgb_boundary_chromatic_piling_ratio"]
        alerts.append(
            f"Oklab 检测到 {piling * 100:.2f}% 高彩度像素紧贴 sRGB 0/255 色域边界，"
            "继续拉饱和度易产生硬截断色块与塑料感"
        )
    if oklab_continuity["max_highlight_hue_drift_deg"] >= 12.0:
        drift = oklab_continuity["max_highlight_hue_drift_deg"]
        alerts.append(
            f"Oklab 检测到主色区高光相对中间调色相漂移达 {drift}°，"
            "存在 Abney/通道截断导致的亮部偏色撕裂风险"
        )
    if (
        oklab_continuity["shadow_L_le_028_pixel_ratio"] >= 0.10
        and oklab_continuity["shadow_local_chroma_noise_p90"] >= 0.025
    ):
        noise = oklab_continuity["shadow_local_chroma_noise_p90"]
        alerts.append(
            f"暗部局部 Oklab 色度噪声离散度较高（p90={noise}），"
            "提亮阴影或加色彩密度前应先在 RAW 马赛克域降噪"
        )
    result = {
        "schema_version": "miril-diag-v1.2",
        "ok": True,
        "image_meta": dict(meta),
        "tone_profile": {
            "median_luma": median_luma,
            "mean_luma": mean_luma,
            "recommended_curve_pivot": int(round(median_luma)),
            "bimodal_analysis": bimodal_analysis,
            "quantiles": dict(
                zip(
                    ("p005", "p02", "p10", "p25", "p50", "p75", "p90", "p98", "p995"),
                    (p005, p02, p10, p25, p50, p75, p90, p98, p995),
                    strict=True,
                )
            ),
            "five_zones_ratio": zones,
            "black_clip_le_2_ratio": round(float(np.mean(luma_u8 <= 2)), 4),
            "white_clip_ge_253_ratio": round(float(np.mean(luma_u8 >= 253)), 4),
            "histogram_gaps": gaps,
            "tone_classification": tone_class,
        },
        "channel_bias": {
            "channel_quantiles": ch_stats,
            "span_ratios_vs_R": span_ratios,
            "blue_low_contrast_cool_warm_skeleton": bool(span_ratios["B"] <= 0.88),
            "shadow_left_end": shadow_bias,
            "highlight_right_end": highlight_bias,
        },
        "clipping_and_meltdown": {
            "per_channel": clipping,
            "high_b_high_s_meltdown_ratio": hsb_order["meltdown_high_b_high_s_ratio"],
            "perceptual_glare_vs_channel_clip": perceptual_glare_vs_channel_clip,
        },
        "hsb_order": hsb_order,
        "oklab_continuity": oklab_continuity,
        "diagnostic_alerts": alerts,
    }
    if include_full_hist:
        result["histograms_256"] = {
            "luma": luma_hist.tolist(),
            "R": r_hist.tolist(),
            "G": g_hist.tolist(),
            "B": b_hist.tolist(),
        }
    if skin_vitals is not None:
        result["skin_vitals"] = skin_vitals
    return result


def compute_reference_delta(src: dict, ref: dict) -> dict:
    st, rt = src["tone_profile"], ref["tone_profile"]
    sc, rc = src["channel_bias"], ref["channel_bias"]
    zone_delta = {
        k: round(rt["five_zones_ratio"][k] - st["five_zones_ratio"][k], 4)
        for k in st["five_zones_ratio"]
    }
    shadow_rgb_delta = {
        ch: round(rc["shadow_left_end"]["p02_rgb"][ch] - sc["shadow_left_end"]["p02_rgb"][ch], 2)
        for ch in ("R", "G", "B")
    }
    highlight_rgb_delta = {
        ch: round(
            rc["highlight_right_end"]["p98_rgb"][ch] - sc["highlight_right_end"]["p98_rgb"][ch], 2
        )
        for ch in ("R", "G", "B")
    }
    return {
        "reference_image": ref["image_meta"].get(
            "filename", ref["image_meta"].get("source", "memory")
        ),
        "median_luma_delta_ref_minus_src": round(rt["median_luma"] - st["median_luma"], 2),
        "p02_black_floor_delta_ref_minus_src": round(
            rt["quantiles"]["p02"] - st["quantiles"]["p02"], 2
        ),
        "p98_white_ceiling_delta_ref_minus_src": round(
            rt["quantiles"]["p98"] - st["quantiles"]["p98"], 2
        ),
        "five_zones_delta_ref_minus_src": zone_delta,
        "source_tone_class": st["tone_classification"]["tone_class"],
        "reference_tone_class": rt["tone_classification"]["tone_class"],
        "source_shadow_cast": sc["shadow_left_end"]["inferred_cast"],
        "reference_shadow_cast": rc["shadow_left_end"]["inferred_cast"],
        "source_highlight_cast": sc["highlight_right_end"]["inferred_cast"],
        "reference_highlight_cast": rc["highlight_right_end"]["inferred_cast"],
        "shadow_p02_rgb_delta_ref_minus_src": shadow_rgb_delta,
        "highlight_p98_rgb_delta_ref_minus_src": highlight_rgb_delta,
        "reference_blue_span_ratio": rc["span_ratios_vs_R"]["B"],
        "reference_dominant_hue": ref["hsb_order"]["dominant_hue_bucket"],
        "reference_mean_s": ref["hsb_order"]["global_mean_s_formula"],
        "mean_s_delta_ref_minus_src": round(
            ref["hsb_order"]["global_mean_s_formula"] - src["hsb_order"]["global_mean_s_formula"], 3
        ),
        "requires_black_lift_or_white_drop_endpoints": bool(
            rt["quantiles"]["p02"] >= 14 or rt["quantiles"]["p98"] <= 228
        ),
    }


def _decode_in_memory_image_bytes(image_input: bytes | str) -> bytes:
    """Decode JPEG/PNG raw bytes or Base64 string strictly in memory."""
    if isinstance(image_input, (bytes, bytearray)):
        raw = bytes(image_input)
        if not raw:
            raise ValueError("empty image bytes")
        return raw
    if isinstance(image_input, str):
        text = image_input.strip()
        if not text:
            raise ValueError("empty image base64 string")
        text = _DATA_URI_PREFIX_RE.sub("", text, count=1)
        try:
            raw = base64.b64decode(text, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("invalid base64 image payload") from exc
        if not raw:
            raise ValueError("decoded image payload is empty")
        return raw
    raise TypeError("image_input must be bytes or base64 str")


def diagnose_image_bytes(
    image_input: bytes | str,
    *,
    max_edge: int = DEFAULT_DIAGNOSIS_MAX_EDGE,
    include_skin: bool = False,
    include_full_hist: bool = False,
) -> dict[str, Any]:
    """Pure in-memory, zero-disk-path entrypoint producing ``miril-diag-v1.2`` JSON.

    Accepts JPEG/PNG raw ``bytes`` or a Base64 string (raw or ``data:image/...`` URI),
    decodes to sRGB RGB8 strictly in memory without touching local paths or filenames,
    runs :func:`analyze_rgb`, and attaches a compact normalized ``luminance_histogram_256``.
    """
    if type(max_edge) is not int or max_edge < 32:
        raise ValueError("max_edge must be an integer >= 32")

    raw = _decode_in_memory_image_bytes(image_input)

    from PIL import Image, ImageCms, ImageOps

    try:
        with Image.open(BytesIO(raw)) as src:
            src.load()
            img = ImageOps.exif_transpose(src)
            icc_bytes = img.info.get("icc_profile")
            if img.mode not in ("RGB", "RGBA"):
                img = img.convert("RGB")
            if icc_bytes:
                try:
                    src_profile = ImageCms.ImageCmsProfile(BytesIO(icc_bytes))
                    dst_profile = ImageCms.createProfile("sRGB")
                    converted = ImageCms.profileToProfile(
                        img,
                        src_profile,
                        dst_profile,
                        renderingIntent=ImageCms.Intent.PERCEPTUAL,
                        outputMode="RGB",
                    )
                    if converted is not None:
                        img = converted
                except Exception:
                    img = img.convert("RGB")
            elif img.mode != "RGB":
                img = img.convert("RGB")

            orig_w, orig_h = img.size
            if orig_w <= 0 or orig_h <= 0:
                raise ValueError("invalid image dimensions")

            long_edge = max(orig_w, orig_h)
            if long_edge > max_edge:
                scale = max_edge / float(long_edge)
                new_w = max(1, int(round(orig_w * scale)))
                new_h = max(1, int(round(orig_h * scale)))
                img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)

            w, h = img.size
            if w * h > MAX_ANALYSIS_PIXELS:
                scale = math.sqrt(MAX_ANALYSIS_PIXELS / float(w * h))
                new_w = max(1, int(w * scale))
                new_h = max(1, int(h * scale))
                img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
                w, h = img.size

            arr = np.asarray(img, dtype=np.uint8)
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"failed to decode in-memory image: {exc}") from exc

    meta = {
        "source": "memory",
        "orig_size": [int(orig_w), int(orig_h)],
        "analyzed_size": [int(w), int(h)],
        "color_space": "sRGB",
    }
    diag = analyze_rgb(
        arr,
        meta,
        include_skin=include_skin,
        include_full_hist=True,
    )
    luma_counts = diag["histograms_256"]["luma"]
    total = float(sum(luma_counts)) if luma_counts else 1.0
    if total <= 0.0:
        total = 1.0
    diag["luminance_histogram_256"] = [round(float(c) / total, 6) for c in luma_counts]
    if not include_full_hist:
        diag.pop("histograms_256", None)
    return diag
