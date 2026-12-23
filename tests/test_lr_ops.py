"""Tests for Lightroom Classic SDK foundation operations (lr_ops)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from PIL import Image

from palantir_mcp import bridge, lr_ops, server
from palantir_mcp.settings import Level, Settings


def _make_photo(directory: Path, name: str = "DSC_0001.jpg") -> Path:
    photo = directory / name
    Image.new("RGB", (64, 64), (120, 140, 160)).save(photo, format="JPEG")
    return photo


def _snapshot_payload(photo: Path, instance: str, token: str, *, is_vc: bool = True,
                      extra_settings: dict | None = None) -> dict:
    settings = {"Exposure2012": 0.0, "Contrast2012": 0, **(extra_settings or {})}
    return {
        "catalog_id": "/tmp/Accept.lrcat",
        "photo_id": "photo-vc-1" if is_vc else "photo-master-1",
        "path": str(photo),
        "is_virtual_copy": is_vc,
        "copy_name": "Palantir Ops r1" if is_vc else "",
        "settings": settings,
        "params": {"Exposure2012": 0.0, "Contrast2012": 0},
        "expected_token": token,
        "instance_id": instance,
    }


def test_validate_ops_covers_all_six_actions_and_rejects_bad_inputs(tmp_path):
    allowed = tmp_path / "out"
    allowed.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    symlink_dir = allowed / "escape"
    symlink_dir.symlink_to(outside)

    assert lr_ops.validate_ops("preset_list", None) == {}
    assert lr_ops.validate_ops("preset_list", {"query": "portra", "limit": 10}) == {
        "query": "portra", "limit": 10,
    }
    with pytest.raises(ValueError, match="invalid_params"):
        lr_ops.validate_ops("preset_list", {"limit": 0})

    assert lr_ops.validate_ops("crop_apply", {"reset": True}) == {"reset": True}
    crop = lr_ops.validate_ops("crop_apply", {
        "CropTop": 0.1, "CropBottom": 0.9, "CropLeft": 0.05, "CropRight": 0.95,
        "CropAngle": -2.5, "CropConstrainToWarp": True,
    })
    assert crop["CropConstrainToWarp"] == 1 and crop["CropAngle"] == -2.5
    for bad in (
        {"CropTop": 0.8, "CropBottom": 0.2},
        {"CropAngle": 60},
        {"reset": True, "CropAngle": 1},
    ):
        with pytest.raises(ValueError, match="invalid_params"):
            lr_ops.validate_ops("crop_apply", bad)

    prof = lr_ops.validate_ops("profile_apply", {
        "CameraProfile": "Adobe Portrait", "Look": {"Name": "Modern 04", "Amount": 120},
    })
    assert prof["Look"] == {"Name": "Modern 04", "Amount": 120.0}
    with pytest.raises(ValueError, match="invalid_params"):
        lr_ops.validate_ops("profile_apply", {"Look": {"Name": "X", "Amount": 250}})

    assert lr_ops.validate_ops("preset_apply", {"name": "Portra 400"}) == {"name": "Portra 400"}
    with pytest.raises(ValueError, match="invalid_params"):
        lr_ops.validate_ops("preset_apply", {})

    meta = lr_ops.validate_ops("metadata_set", {
        "rating": 5, "pickStatus": 1, "colorNameForLabel": "green",
    })
    assert meta == {"rating": 5, "pickStatus": 1, "colorNameForLabel": "green"}
    for bad in ({"rating": 6}, {"pickStatus": 2}, {"colorNameForLabel": "cyan"}):
        with pytest.raises(ValueError, match="invalid_params"):
            lr_ops.validate_ops("metadata_set", bad)

    exp = lr_ops.validate_ops("export_image", {
        "output_dir": str(allowed), "filename_stem": "final_01",
        "format": "JPEG", "quality": 0.92, "color_space": "DisplayP3", "max_edge": 2048,
    }, allow_roots=(allowed,))
    assert exp["output_dir"] == str(allowed.resolve())
    with pytest.raises(ValueError, match="invalid_path"):
        lr_ops.validate_ops("export_image", {
            "output_dir": str(outside), "filename_stem": "a", "format": "JPEG",
        }, allow_roots=(allowed,))
    with pytest.raises(ValueError, match="invalid_path"):
        lr_ops.validate_ops("export_image", {
            "output_dir": str(symlink_dir), "filename_stem": "a", "format": "JPEG",
        }, allow_roots=(allowed,))
    with pytest.raises(ValueError, match="invalid_params"):
        lr_ops.validate_ops("export_image", {
            "output_dir": str(allowed), "filename_stem": "../escape", "format": "JPEG",
        }, allow_roots=(allowed,))


@pytest.mark.anyio
async def test_bridge_lr_ops_full_roundtrip_and_permission_gates(tmp_path):
    photos = tmp_path / "photos"
    photos.mkdir()
    photo = _make_photo(photos)
    out_dir = photos / "exports"
    out_dir.mkdir()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()

    now = [100.0]
    settings = Settings(
        level=Level.PATCH,
        allow_roots=(photos,),
        log_dir=tmp_path / "audit",
        bridge_port=8766,
    )
    app = bridge.create_app(
        settings, state_dir=tmp_path / "bridge-state", port=8766, clock=lambda: now[0]
    )

    async def post(client, path, payload, who="mcp"):
        return await client.post(
            path, json=payload,
            headers={"Host": "127.0.0.1:8766", "X-Palantir-Client": who},
        )

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8766"
        ) as client:
            # Register plugin instance
            poll0 = await post(
                client, "/bridge/poll", {"protocol": 1, "instance_id": "lr-1"}, "lightroom"
            )
            assert poll0.status_code == 200
            epoch = poll0.json()["server_epoch"]

            async def run_job(call_body, worker_result_fn):
                call_task = asyncio.create_task(post(client, "/bridge/call", call_body, "mcp"))
                await asyncio.sleep(0.03)
                polled = await post(
                    client, "/bridge/poll", {"protocol": 1, "instance_id": "lr-1"}, "lightroom"
                )
                job = polled.json()["job"]
                assert job and job["action"] == call_body["action"]
                ack = await post(client, "/bridge/result", {
                    "protocol": 1, "instance_id": "lr-1", "server_epoch": epoch,
                    "request_id": job["request_id"], "result": worker_result_fn(job),
                }, "lightroom")
                assert ack.status_code == 200
                return (await call_task).json()

            # 1. preset_list (no path, no token)
            res_list = await run_job(
                {"action": "preset_list", "ops": {"query": "portra"}},
                lambda _j: {"ok": True, "code": "ok", "count": 1,
                            "presets": [{"folder": "Film", "name": "Portra 400", "uuid": "u1"}]},
            )
            assert res_list["ok"] and res_list["count"] == 1

            # 2. Seed baseline token via snapshot
            snap = await run_job(
                {"action": "snapshot", "path": str(photo)},
                lambda _j: {"ok": True, "code": "ok",
                            "snapshot": _snapshot_payload(photo, "lr-1", "tok:1", is_vc=True)},
            )
            assert snap["ok"] and snap["snapshot"]["expected_token"] == "tok:1"

            # 3. crop_apply consumes tok:1 and issues tok:2
            res_crop = await run_job(
                {"action": "crop_apply", "path": str(photo), "request_id": "crop-1",
                 "expected_token": "tok:1",
                 "ops": {"CropTop": 0.1, "CropBottom": 0.9, "CropAngle": 1.2}},
                lambda _j: {"ok": True, "code": "ok", "changed": True, "sdk_verified": True,
                            "crop": {"HasCrop": True, "CropTop": 0.1, "CropBottom": 0.9,
                                     "CropAngle": 1.2},
                            "snapshot": _snapshot_payload(photo, "lr-1", "tok:2", is_vc=True)},
            )
            assert res_crop["ok"] and res_crop["crop"]["HasCrop"] is True
            assert res_crop["snapshot"]["expected_token"] == "tok:2"

            # 4. Chained profile_apply uses tok:2 and issues tok:3
            res_prof = await run_job(
                {"action": "profile_apply", "path": str(photo), "request_id": "prof-1",
                 "expected_token": "tok:2", "ops": {"CameraProfile": "Adobe Portrait"}},
                lambda _j: {"ok": True, "code": "ok", "changed": True, "sdk_verified": True,
                            "profile": {"CameraProfile": "Adobe Portrait"},
                            "snapshot": _snapshot_payload(photo, "lr-1", "tok:3", is_vc=True)},
            )
            assert res_prof["ok"] and res_prof["profile"]["CameraProfile"] == "Adobe Portrait"

            # 5. export_image succeeds within allow_roots, refuses outside allow_roots
            bad_exp = await post(client, "/bridge/call", {
                "action": "export_image", "path": str(photo), "request_id": "exp-bad",
                "ops": {"output_dir": str(outside_dir), "filename_stem": "x", "format": "JPEG"},
            }, "mcp")
            assert bad_exp.status_code == 400 and bad_exp.json()["code"] == "invalid_path"

            res_exp = await run_job(
                {"action": "export_image", "path": str(photo), "request_id": "exp-1",
                 "ops": {"output_dir": str(out_dir), "filename_stem": "final", "format": "JPEG"}},
                lambda _j: {"ok": True, "code": "ok", "output_path": str(out_dir / "final.jpg"),
                            "format": "JPEG", "bytes": 4096},
            )
            assert res_exp["ok"] and res_exp["bytes"] == 4096

    # Restart Bridge against the SAME state_dir to verify persisted lr_ops tombstones reload cleanly
    app_restarted = bridge.create_app(
        settings, state_dir=tmp_path / "bridge-state", port=8766, clock=lambda: now[0]
    )
    async with app_restarted.router.lifespan_context(app_restarted):
        assert "crop-1" in app_restarted.state.bridge.jobs
        assert "exp-1" in app_restarted.state.bridge.jobs


@pytest.mark.anyio
async def test_mcp_server_lr_ops_surface_and_dispatch(tmp_path, monkeypatch):
    photos = tmp_path / "photos"
    photos.mkdir()
    photo = _make_photo(photos)
    fake_call = AsyncMock(return_value={"ok": True, "code": "ok", "count": 0, "presets": []})
    monkeypatch.setattr(bridge.BridgeClient, "call", fake_call)

    # Read level exposes preset_list + vc_list
    read_srv = server.create_server(Settings(
        level=Level.READ, allow_roots=(photos,), log_dir=tmp_path / "audit-r",
    ))
    read_tools = {t.name: t for t in await read_srv.list_tools()}
    assert set(read_tools["lr_ops"].inputSchema["properties"]["action"]["enum"]) == {
        "preset_list", "vc_list",
    }
    assert read_tools["lr_ops"].annotations.readOnlyHint is True
    _content, structured = await read_srv.call_tool(
        "lr_ops", {"action": "preset_list", "ops": {"query": "bw"}}
    )
    assert structured["ok"] is True
    fake_call.assert_awaited_with("preset_list", ops={"query": "bw"})

    # Patch level exposes all 19 ops + result
    patch_srv = server.create_server(Settings(
        level=Level.PATCH, allow_roots=(photos,), log_dir=tmp_path / "audit-p",
    ))
    patch_tools = {t.name: t for t in await patch_srv.list_tools()}
    assert set(patch_tools["lr_ops"].inputSchema["properties"]["action"]["enum"]) == (
        set(lr_ops.ACTIONS) | {"result"}
    )
    assert patch_tools["lr_ops"].annotations.destructiveHint is True
    _content2, structured2 = await patch_srv.call_tool("lr_ops", {
        "action": "metadata_set", "path": str(photo), "request_id": "m1",
        "expected_token": "tok:1", "ops": {"rating": 4, "pickStatus": 1},
    })
    assert structured2["ok"] is True
    fake_call.assert_awaited_with(
        "metadata_set", path=str(photo), request_id="m1",
        ops={"rating": 4, "pickStatus": 1}, expected_token="tok:1",
    )


def test_validate_ops_phase1_phase3_hdr_and_brush_mask_editing(tmp_path):
    allowed = tmp_path / "photos"
    allowed.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    p1 = _make_photo(allowed, "A.jpg")
    p_out = _make_photo(outside, "B.jpg")

    # Brush / existing mask editing
    me = lr_ops.validate_ops("mask_edit", {
        "correction_id": "brush-1", "name": "皮肤提亮画笔",
        "active": True, "invert": True,
        "params": {"LocalExposure2012": 0.35, "LocalClarity2012": -0.15},
    })
    assert me["correction_id"] == "brush-1" and me["invert"] is True
    with pytest.raises(ValueError, match="invalid_params"):
        lr_ops.validate_ops("mask_edit", {"correction_id": "brush-1"})

    assert lr_ops.validate_ops("mask_delete", {"correction_id": "m1"}) == {"correction_id": "m1"}

    # Linear, radial, luminance, color + boolean sub-mask
    mg = lr_ops.validate_ops("mask_geom_create", {
        "mask_type": "linear_gradient", "name": "天空渐变",
        "geometry": {"ZeroX": 0.5, "ZeroY": 0.45, "FullX": 0.5, "FullY": 0.05},
        "params": {"LocalExposure2012": -0.4},
    })
    assert mg["mask_type"] == "linear_gradient"
    sub = lr_ops.validate_ops("mask_geom_create", {
        "mask_type": "luminance_range", "sub_op": "subtract",
        "target_correction_id": "c1",
        "geometry": {"low": 0.0, "high": 0.3, "low_feather": 0.0, "high_feather": 0.4},
    })
    assert sub["sub_op"] == "subtract"

    # Quick ops & HDR
    assert lr_ops.validate_ops("wb_preset", {"WhiteBalance": "Daylight"}) == {
        "WhiteBalance": "Daylight",
    }
    assert lr_ops.validate_ops("auto_tone", None) == {}
    assert lr_ops.validate_ops("reset_develop", {}) == {}
    assert lr_ops.validate_ops("rotate_flip", {"op": "rotate_right"}) == {"op": "rotate_right"}
    assert lr_ops.validate_ops("upright_apply", {
        "PerspectiveUpright": 1, "CropConstrainToWarp": True,
    }) == {"PerspectiveUpright": 1, "CropConstrainToWarp": 1}
    assert lr_ops.validate_ops("panel_toggle", {"EnableToneCurve": False}) == {
        "EnableToneCurve": False,
    }
    hdr = lr_ops.validate_ops("hdr_apply", {
        "HDREditMode": True, "HDRMaxValue": 2.5, "SDRContrast": 15,
    })
    assert hdr == {"HDREditMode": 1, "HDRMaxValue": 2.5, "SDRContrast": 15.0}
    with pytest.raises(ValueError, match="invalid_params"):
        lr_ops.validate_ops("hdr_apply", {"HDRMaxValue": 9.0})

    # Phase 3: VC management & batch sync_settings allow_roots enforcement
    assert lr_ops.validate_ops("vc_list", None) == {}
    assert lr_ops.validate_ops("vc_rename", {"copy_name": "暖调 v2"}) == {"copy_name": "暖调 v2"}
    synced = lr_ops.validate_ops("sync_settings", {
        "target_paths": [str(p1)], "modules": ["basic", "hdr"], "copy_prefix": "Sync 1",
    }, allow_roots=(allowed,))
    assert synced["target_paths"] == [str(p1.resolve())]
    with pytest.raises(ValueError, match="invalid_path"):
        lr_ops.validate_ops("sync_settings", {
            "target_paths": [str(p_out)], "modules": ["basic"],
        }, allow_roots=(allowed,))

