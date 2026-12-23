"""Unit and MCP server tests for read-only image.sample_region."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest
from mcp.shared.memory import create_connected_server_and_client_session
from PIL import Image

from palantir_mcp import server as server_module
from palantir_mcp.exiftool import ExifTool
from palantir_mcp.images import sample_region, sample_rgb_region, validate_sample_region
from palantir_mcp.settings import Level, Settings


def _make_split_image(path: Path) -> Path:
    """Create a deterministic 100x100 PNG with four known quadrants:
    top-left: pure white (255,255,255)
    top-right: pure red (255,0,0)
    bottom-left: mid-gray (128,128,128)
    bottom-right: warm skin-like tone (220,170,140)
    """
    arr = np.zeros((100, 100, 3), dtype=np.uint8)
    arr[0:50, 0:50] = (255, 255, 255)
    arr[0:50, 50:100] = (255, 0, 0)
    arr[50:100, 0:50] = (128, 128, 128)
    arr[50:100, 50:100] = (220, 170, 140)
    Image.fromarray(arr, mode="RGB").save(path, format="PNG")
    return path


def test_sample_rgb_region_point_modes():
    arr = np.zeros((100, 100, 3), dtype=np.uint8)
    arr[0:50, 0:50] = (255, 255, 255)
    arr[0:50, 50:100] = (255, 0, 0)
    arr[50:100, 0:50] = (128, 128, 128)
    arr[50:100, 50:100] = (0, 0, 0)

    white = sample_rgb_region(arr, {"source_kind": "test"}, {"mode": "point", "x": 0.2, "y": 0.2})
    assert white["schema_version"] == "palantir-sample-region-v1"
    assert white["rgb"]["mean"] == {"R": 255.0, "G": 255.0, "B": 255.0}
    assert white["rgb"]["hex"] == "#FFFFFF"
    assert white["lab"]["mean_from_rgb"] == {"L": 100.0, "a": 0.0, "b": 0.0}
    assert white["hsb"]["dominant_hue_sector"] == "neutral"
    assert white["wb_neutrality"]["is_near_neutral"] is True
    assert white["region"]["pixel_bounds"]["pixel_count"] == 25

    red = sample_rgb_region(
        arr, {"source_kind": "test"}, {"mode": "point", "x": 0.75, "y": 0.25, "sample_size": 3}
    )
    assert red["rgb"]["mean"] == {"R": 255.0, "G": 0.0, "B": 0.0}
    assert red["rgb"]["hex"] == "#FF0000"
    assert red["hsb"]["dominant_hue_sector"] == "red"
    assert red["wb_neutrality"]["rg_ratio"] is None
    assert red["wb_neutrality"]["is_near_neutral"] is False
    assert red["region"]["pixel_bounds"]["pixel_count"] == 9

    gray = sample_rgb_region(arr, {"source_kind": "test"}, {"mode": "point", "x": 0.2, "y": 0.8})
    assert gray["rgb"]["mean"] == {"R": 128.0, "G": 128.0, "B": 128.0}
    assert abs(gray["lab"]["mean_from_rgb"]["L"] - 53.59) < 0.05
    assert gray["wb_neutrality"]["rg_ratio"] == 1.0
    assert gray["wb_neutrality"]["bg_ratio"] == 1.0

    black = sample_rgb_region(arr, {"source_kind": "test"}, {"mode": "point", "x": 0.8, "y": 0.8})
    assert black["lab"]["mean_from_rgb"] == {"L": 0.0, "a": 0.0, "b": 0.0}


def test_sample_rgb_region_box_quantiles():
    arr = np.zeros((100, 100, 3), dtype=np.uint8)
    arr[20:40, 20:80] = (40, 80, 120)
    arr[40:80, 20:80] = (200, 180, 160)

    box = sample_rgb_region(
        arr,
        {"source_kind": "test"},
        {"mode": "box", "x1": 0.2, "y1": 0.2, "x2": 0.8, "y2": 0.8},
    )
    assert box["rgb"]["p02"] == {"R": 40.0, "G": 80.0, "B": 120.0}
    assert box["rgb"]["p98"] == {"R": 200.0, "G": 180.0, "B": 160.0}
    assert box["rgb"]["min"] == {"R": 40, "G": 80, "B": 120}
    assert box["rgb"]["max"] == {"R": 200, "G": 180, "B": 160}
    assert box["region"]["pixel_bounds"]["pixel_count"] == 60 * 60


@pytest.mark.parametrize(
    "bad_region",
    [
        None,
        "point",
        {},
        {"mode": "circle", "x": 0.5, "y": 0.5},
        {"mode": "point", "x": -0.1, "y": 0.5},
        {"mode": "point", "x": 1.1, "y": 0.5},
        {"mode": "point", "x": True, "y": 0.5},
        {"mode": "point", "x": 0.5, "y": 0.5, "sample_size": 0},
        {"mode": "point", "x": 0.5, "y": 0.5, "sample_size": 66},
        {"mode": "point", "x": 0.5, "y": 0.5, "sample_size": 5.0},
        {"mode": "point", "x": 0.5, "y": 0.5, "sample_size": True},
        {"mode": "point", "x": 0.5, "y": 0.5, "extra": 1},
        {"mode": "box", "x1": 0.6, "y1": 0.2, "x2": 0.4, "y2": 0.8},
        {"mode": "box", "x1": 0.2, "y1": 0.8, "x2": 0.8, "y2": 0.8},
        {"mode": "box", "x1": 0.2, "y1": 0.2, "x2": 1.2, "y2": 0.8},
    ],
)
def test_validate_sample_region_rejects_invalid(bad_region):
    with pytest.raises(ValueError):
        validate_sample_region(bad_region)


def test_sample_region_file_standalone(tmp_path):
    photo = _make_split_image(tmp_path / "quad.png")
    res = sample_region(
        photo,
        100,
        ExifTool("exiftool", 5.0),
        region={"mode": "point", "x": 0.75, "y": 0.75, "sample_size": 5},
    )
    assert res["rgb"]["mean"] == {"R": 220.0, "G": 170.0, "B": 140.0}
    assert res["rgb"]["hex"] == "#DCAA8C"
    assert res["hsb"]["dominant_hue_sector"] == "orange"


@pytest.mark.anyio
async def test_mcp_image_sample_region_end_to_end(tmp_path):
    photo = _make_split_image(tmp_path / "quad.png")
    logs = tmp_path / "audit"
    settings = Settings(level=Level.READ, allow_roots=(tmp_path,), log_dir=logs)
    server = server_module.create_server(settings)

    async with create_connected_server_and_client_session(server) as session:
        res = await session.call_tool(
            "image",
            {
                "action": "sample_region",
                "path": str(photo),
                "region": {"mode": "point", "x": 0.75, "y": 0.75, "sample_size": 5},
            },
        )
        assert not res.isError
        assert len(res.content) == 1
        assert res.content[0].type == "text"
        payload = res.structuredContent
        assert payload["schema_version"] == "palantir-sample-region-v1"
        assert "base64" not in payload
        assert payload["rgb"]["mean"] == {"R": 220.0, "G": 170.0, "B": 140.0}
        assert payload["hsb"]["dominant_hue_sector"] == "orange"

        # Box mode on full image captures min/max across quadrants
        box_res = await session.call_tool(
            "image",
            {
                "action": "sample_region",
                "path": str(photo),
                "region": {"mode": "box", "x1": 0.0, "y1": 0.0, "x2": 1.0, "y2": 1.0},
            },
        )
        assert not box_res.isError
        assert box_res.structuredContent["rgb"]["max"]["R"] == 255
        assert box_res.structuredContent["rgb"]["min"]["G"] == 0

        # Reject display=true on sample_region
        bad_display = await session.call_tool(
            "image",
            {
                "action": "sample_region",
                "path": str(photo),
                "display": True,
                "region": {"mode": "point", "x": 0.5, "y": 0.5},
            },
        )
        assert bad_display.isError

        # Reject region passed to exif
        bad_exif = await session.call_tool(
            "image",
            {
                "action": "exif",
                "path": str(photo),
                "region": {"mode": "point", "x": 0.5, "y": 0.5},
            },
        )
        assert bad_exif.isError

        # Reject missing region on sample_region
        missing_region = await session.call_tool(
            "image",
            {"action": "sample_region", "path": str(photo)},
        )
        assert missing_region.isError

    audit_files = list(logs.glob("audit-*.jsonl"))
    assert audit_files
    records = [json.loads(line) for line in audit_files[0].read_text(encoding="utf-8").splitlines()]
    assert any(
        r.get("tool") == "image"
        and r.get("arguments", {}).get("action") == "sample_region"
        and r.get("arguments", {}).get("region", {}).get("mode") == "point"
        and r.get("status") == "ok"
        for r in records
    )
