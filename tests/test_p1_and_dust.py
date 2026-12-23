"""Unit and MCP tests for P1 PS primitives and sensor dust detection/healing."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
from mcp.shared.memory import create_connected_server_and_client_session
from PIL import Image

from palantir_mcp import ps_ops
from palantir_mcp import server as server_module
from palantir_mcp.images import detect_dust_rgb
from palantir_mcp.ps_ops import PSOpsValidationError, validate_ops
from palantir_mcp.settings import Level, Settings


def _make_sky_with_dust(path: Path) -> Path:
    """Create a 200x200 smooth bright sky image with 2 isolated dark dust spots
    and 1 thin horizontal wire (which should be rejected by aspect-ratio guard)."""
    arr = np.full((200, 200, 3), (185, 205, 230), dtype=np.uint8)
    yy, xx = np.ogrid[:200, :200]
    spot1 = (xx - 50) ** 2 + (yy - 60) ** 2 <= 4**2
    spot2 = (xx - 140) ** 2 + (yy - 80) ** 2 <= 3**2
    arr[spot1] = (145, 165, 190)
    arr[spot2] = (150, 170, 195)
    # Thin horizontal power line across bottom (high aspect ratio -> ignored)
    arr[160:162, 20:180] = (110, 120, 130)
    Image.fromarray(arr, mode="RGB").save(path, format="PNG")
    return path


def test_detect_dust_rgb_finds_spots_and_ignores_wire():
    arr = np.full((200, 200, 3), (185, 205, 230), dtype=np.uint8)
    yy, xx = np.ogrid[:200, :200]
    arr[(xx - 50) ** 2 + (yy - 60) ** 2 <= 4**2] = (145, 165, 190)
    arr[(xx - 140) ** 2 + (yy - 80) ** 2 <= 3**2] = (150, 170, 195)
    arr[160:162, 20:180] = (110, 120, 130)

    res = detect_dust_rgb(arr, {"source_kind": "test"}, min_contrast_drop=10.0, max_spots=10)
    assert res["schema_version"] == "palantir-detect-dust-v1"
    assert res["spot_count"] == 2
    xs = sorted(s["x"] for s in res["spots"])
    assert abs(xs[0] - 50 / 199) < 0.02
    assert abs(xs[1] - 140 / 199) < 0.02

    # Restricting ROI to left half finds only spot1
    roi_res = detect_dust_rgb(
        arr,
        {"source_kind": "test"},
        region={"mode": "box", "x1": 0.0, "y1": 0.0, "x2": 0.5, "y2": 0.6},
        min_contrast_drop=10.0,
    )
    assert roi_res["spot_count"] == 1
    assert abs(roi_res["spots"][0]["x"] - 50 / 199) < 0.02


def test_ps_ops_gradient_map_validation():
    out = validate_ops(
        "adjustment_create",
        {
            "adjustment_type": "gradient_map",
            "name": "Lab Skin 3-Point",
            "blend_mode": "color",
            "params": {
                "stops": [
                    {"location": 13, "color": [50, 32, 26]},
                    {"location": 51, "color": [194, 148, 124]},
                    {"location": 91, "color": [248, 234, 224]},
                ],
                "dither": True,
            },
        },
    )
    assert out["adjustment_type"] == "gradient_map"
    assert len(out["params"]["stops"]) == 3

    with pytest.raises(PSOpsValidationError):
        validate_ops(
            "adjustment_create",
            {
                "adjustment_type": "gradient_map",
                "params": {"stops": [{"location": 50, "color": [100, 100, 100]}]},
            },
        )
    with pytest.raises(PSOpsValidationError):
        validate_ops(
            "adjustment_create",
            {
                "adjustment_type": "gradient_map",
                "params": {
                    "stops": [
                        {"location": 60, "color": [0, 0, 0]},
                        {"location": 40, "color": [255, 255, 255]},
                    ]
                },
            },
        )


def test_ps_ops_set_blend_if_validation():
    out = validate_ops(
        "layer_manage",
        {
            "op": "set_blend_if",
            "layer_id": 5,
            "channel": "gray",
            "underlying_layer": {
                "black_min": 0,
                "black_max": 35,
                "white_min": 210,
                "white_max": 245,
            },
        },
    )
    assert out["op"] == "set_blend_if"
    assert out["underlying_layer"]["white_min"] == 210

    with pytest.raises(PSOpsValidationError):
        validate_ops("layer_manage", {"op": "set_blend_if", "layer_id": 5})
    with pytest.raises(PSOpsValidationError):
        validate_ops(
            "layer_manage",
            {
                "op": "set_blend_if",
                "layer_id": 5,
                "underlying_layer": {
                    "black_min": 50, "black_max": 20, "white_min": 200, "white_max": 255
                },
            },
        )


def test_ps_ops_select_color_range_validation():
    skin = validate_ops(
        "selection_op",
        {"op": "select_color_range", "mode": "skin_tones", "fuzziness": 45, "detect_faces": True},
    )
    assert skin["mode"] == "skin_tones"

    sampled = validate_ops(
        "selection_op",
        {
            "op": "select_color_range",
            "mode": "sampled_color",
            "fuzziness": 30,
            "sampled_rgb": [210, 160, 130],
        },
    )
    assert sampled["sampled_rgb"] == [210, 160, 130]

    with pytest.raises(PSOpsValidationError):
        validate_ops(
            "selection_op",
            {"op": "select_color_range", "mode": "skin_tones", "sampled_rgb": [1, 2, 3]},
        )
    with pytest.raises(PSOpsValidationError):
        validate_ops(
            "selection_op",
            {"op": "select_color_range", "mode": "sampled_color", "fuzziness": 30},
        )


def test_ps_ops_spot_heal_spots_validation():
    assert "spot_heal_spots" in ps_ops.WRITE_ACTIONS
    out = validate_ops(
        "spot_heal_spots",
        {
            "spots": [{"x": 0.25, "y": 0.3, "radius": 0.01}],
            "layer_name": "Dust Clean",
            "feather_px": 2.5,
        },
    )
    assert out["mode"] == "content_aware"
    assert len(out["spots"]) == 1

    with pytest.raises(PSOpsValidationError):
        validate_ops("spot_heal_spots", {"spots": []})
    with pytest.raises(PSOpsValidationError):
        validate_ops("spot_heal_spots", {"spots": [{"x": 1.5, "y": 0.5, "radius": 0.01}]})


@pytest.mark.anyio
async def test_mcp_image_detect_dust_end_to_end(tmp_path):
    photo = _make_sky_with_dust(tmp_path / "sky.png")
    settings = Settings(level=Level.READ, allow_roots=(tmp_path,), log_dir=tmp_path / "audit")
    server = server_module.create_server(settings)

    async with create_connected_server_and_client_session(server) as session:
        res = await session.call_tool(
            "image",
            {
                "action": "detect_dust",
                "path": str(photo),
                "min_contrast_drop": 10.0,
                "max_spots": 10,
            },
        )
        assert not res.isError
        payload = res.structuredContent
        assert payload["schema_version"] == "palantir-detect-dust-v1"
        assert payload["spot_count"] == 2
        # Output spots can be passed directly to ps_ops.spot_heal_spots
        ps_payload = validate_ops(
            "spot_heal_spots",
            {
                "spots": [
                    {"x": s["x"], "y": s["y"], "radius": s["radius"]} for s in payload["spots"]
                ]
            },
        )
        assert len(ps_payload["spots"]) == 2
