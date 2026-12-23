"""Tests for Adobe Photoshop MCP operations (ps_ops), loopback bridge, and MCP tool surface."""

from __future__ import annotations

import base64
import json
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from mcp.types import CallToolResult, ImageContent

from palantir_mcp import ps_bridge_server, ps_ops, server
from palantir_mcp.settings import Level, Settings

TINY_JPEG_B64 = base64.b64encode(b"\xff\xd8\xff\xe0" + b"\x00" * 32 + b"\xff\xd9").decode("ascii")


# ---------------------------------------------------------------------------
# 1. ps_ops parameter validation & export sandbox
# ---------------------------------------------------------------------------


def test_ps_ops_read_actions_validation():
    assert ps_ops.validate_ops("status", None) == {}
    assert ps_ops.validate_ops("doc_info", {}) == {}
    assert ps_ops.validate_ops("history_list", None) == {}
    assert ps_ops.validate_ops("selection_info", None) == {}
    assert ps_ops.validate_ops("result", None) == {}

    with pytest.raises(ps_ops.PSOpsValidationError):
        ps_ops.validate_ops("doc_info", {"unexpected": 1})

    assert ps_ops.validate_ops("layer_tree", {"include_hidden": False, "max_depth": 8}) == {
        "include_hidden": False,
        "max_depth": 8,
    }
    with pytest.raises(ps_ops.PSOpsValidationError):
        ps_ops.validate_ops("layer_tree", {"max_depth": 0})

    assert ps_ops.validate_ops("export_preview", None) == {"max_edge": 1024, "quality": 85}
    assert ps_ops.validate_ops("export_preview", {"max_edge": 1280, "quality": 90}) == {
        "max_edge": 1280,
        "quality": 90,
    }
    with pytest.raises(ps_ops.PSOpsValidationError):
        ps_ops.validate_ops("export_preview", {"max_edge": 2048})


@pytest.mark.parametrize(
    ("adj_type", "params"),
    [
        ("curves", {"composite": [[0, 0], [128, 140], [255, 255]], "blue": [[0, 10], [255, 245]]}),
        ("levels", {"composite": {"input_black": 8, "input_white": 248, "gamma": 1.08}}),
        ("exposure", {"exposure": 0.45, "offset": -0.01, "gamma": 1.0}),
        ("hue_saturation", {"hue": -6, "saturation": 12, "lightness": 4, "colorize": False}),
        (
            "color_balance",
            {"shadows": [-4, 0, 6], "highlights": [5, 2, -4], "preserve_luminosity": True},
        ),
        ("selective_color", {"method": "relative", "colors": {"reds": {"cyan": -10, "yellow": 8}}}),
        ("vibrance", {"vibrance": 18, "saturation": -4}),
        ("black_and_white", {"red": 45, "yellow": 60, "blue": 20, "tint": False}),
        ("photo_filter", {"preset": "warming_85", "density": 25, "preserve_luminosity": True}),
        ("photo_filter", {"preset": "custom", "color_rgb": [236, 138, 0], "density": 20}),
        ("brightness_contrast", {"brightness": 12, "contrast": 18, "use_legacy": False}),
    ],
)
def test_ps_ops_all_ten_adjustment_types_valid(adj_type: str, params: dict[str, Any]):
    created = ps_ops.validate_ops(
        "adjustment_create",
        {
            "adjustment_type": adj_type,
            "params": params,
            "name": f"Palantir {adj_type}",
            "opacity": 85,
            "blend_mode": "normal",
            "clip_to_below": False,
        },
    )
    assert created["adjustment_type"] == adj_type
    assert created["opacity"] == 85.0

    updated = ps_ops.validate_ops(
        "adjustment_update",
        {"layer_id": 42, "adjustment_type": adj_type, "params": params},
    )
    assert updated["layer_id"] == 42


def test_ps_ops_adjustment_rejects_bad_inputs():
    # Non-increasing curve x
    with pytest.raises(ps_ops.PSOpsValidationError):
        ps_ops.validate_ops(
            "adjustment_create",
            {
                "adjustment_type": "curves",
                "params": {"composite": [[0, 0], [100, 100], [100, 120]]},
            },
        )
    # Bool passed as numeric
    with pytest.raises(ps_ops.PSOpsValidationError):
        ps_ops.validate_ops(
            "adjustment_create",
            {"adjustment_type": "exposure", "params": {"exposure": True}},
        )
    # Levels black >= white - 1
    with pytest.raises(ps_ops.PSOpsValidationError):
        ps_ops.validate_ops(
            "adjustment_create",
            {
                "adjustment_type": "levels",
                "params": {"composite": {"input_black": 200, "input_white": 200}},
            },
        )
    # Unknown blend_mode
    with pytest.raises(ps_ops.PSOpsValidationError):
        ps_ops.validate_ops(
            "adjustment_create",
            {
                "adjustment_type": "vibrance",
                "params": {"vibrance": 10},
                "blend_mode": "bogusMode",
            },
        )


def test_ps_ops_smart_object_acr_layers_selection_mask_canvas_history():
    so = ps_ops.validate_ops("layer_to_smart_object", {"layer_id": 5, "name": "Base SO"})
    assert so == {"layer_id": 5, "name": "Base SO"}
    with pytest.raises(ps_ops.PSOpsValidationError):
        ps_ops.validate_ops("layer_to_smart_object", {"layer_id": 5, "layer_ids": [5]})
    with pytest.raises(ps_ops.PSOpsValidationError):
        ps_ops.validate_ops("layer_to_smart_object", {"layer_ids": [2, 2]})

    acr = ps_ops.validate_ops(
        "acr_filter_apply",
        {"layer_id": 5, "params": {"Exposure": 0.35, "Highlights": -25, "Clarity": 10}},
    )
    assert acr["params"]["Exposure"] == 0.35
    with pytest.raises(ps_ops.PSOpsValidationError):
        ps_ops.validate_ops("acr_filter_apply", {"layer_id": 5, "params": {"Exposure": True}})
    with pytest.raises(ps_ops.PSOpsValidationError):
        ps_ops.validate_ops("acr_filter_apply", {"layer_id": 5, "params": {"UnknownSlider": 1}})

    # Non-destructive layer_manage rejects destructive ops like delete/flatten
    renamed = ps_ops.validate_ops("layer_manage", {"op": "rename", "layer_id": 2, "name": "Skin"})
    assert renamed["name"] == "Skin"
    assert ps_ops.validate_ops(
        "layer_manage",
        {"op": "reorder", "layer_id": 3, "target_layer_id": 2, "placement": "placeBefore"},
    )["placement"] == "placeBefore"
    with pytest.raises(ps_ops.PSOpsValidationError):
        ps_ops.validate_ops("layer_manage", {"op": "delete", "layer_id": 2})

    assert ps_ops.validate_ops("selection_op", {"op": "select_subject"}) == {"op": "select_subject"}
    assert ps_ops.validate_ops("selection_op", {"op": "feather", "radius": 3.5}) == {
        "op": "feather",
        "radius": 3.5,
    }
    with pytest.raises(ps_ops.PSOpsValidationError):
        ps_ops.validate_ops("selection_op", {"op": "feather"})

    assert ps_ops.validate_ops(
        "mask_op", {"op": "set_density_feather", "layer_id": 4, "density": 80, "feather": 2.5}
    )["density"] == 80.0
    assert ps_ops.validate_ops(
        "mask_op",
        {"op": "linear_gradient", "layer_id": 4, "start": [0.5, 0.0], "end": [0.5, 0.7]},
    )["midpoint"] == 50
    assert ps_ops.validate_ops(
        "mask_op",
        {
            "op": "radial_gradient",
            "layer_id": 4,
            "center": [0.5, 0.5],
            "edge": [0.9, 0.5],
            "invert": True,
        },
    )["invert"] is True
    assert ps_ops.validate_ops(
        "mask_op",
        {
            "op": "paint_dabs",
            "layer_id": 4,
            "dabs": [{"x": 0.35, "y": 0.36, "radius": 0.02, "opacity": 25, "color": "white"}],
        },
    )["dabs"][0]["opacity"] == 25.0
    with pytest.raises(ps_ops.PSOpsValidationError):
        ps_ops.validate_ops("mask_op", {"op": "paint_dabs", "layer_id": 4, "dabs": []})
    with pytest.raises(ps_ops.PSOpsValidationError):
        ps_ops.validate_ops(
            "mask_op",
            {"op": "linear_gradient", "layer_id": 4, "start": [0.5, 0.5], "end": [0.5, 0.5]},
        )
    with pytest.raises(ps_ops.PSOpsValidationError):
        ps_ops.validate_ops("mask_op", {"op": "set_density_feather", "layer_id": 4})

    crop = ps_ops.validate_ops(
        "canvas_transform",
        {"op": "crop", "bounds": {"left": 0.1, "top": 0.1, "right": 0.9, "bottom": 0.9}},
    )
    assert crop["delete_cropped_pixels"] is False
    assert crop["unit"] == "normalized"
    with pytest.raises(ps_ops.PSOpsValidationError):
        ps_ops.validate_ops(
            "canvas_transform",
            {"op": "crop", "bounds": {"left": 0.8, "top": 0.1, "right": 0.2, "bottom": 0.9}},
        )

    assert ps_ops.validate_ops("history_snapshot", {"op": "create", "name": "Before Grade"}) == {
        "op": "create",
        "name": "Before Grade",
    }
    assert ps_ops.validate_ops("history_snapshot", {"op": "revert", "state_index": 3}) == {
        "op": "revert",
        "state_index": 3,
    }


def test_ps_ops_export_sandbox_blocks_escape_symlink_and_overwrite(tmp_path: Path):
    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()

    out_jpg = allowed / "graded.jpg"
    res = ps_ops.validate_ops(
        "export_document",
        {"output_path": str(out_jpg), "format": "jpeg", "quality": 92, "color_profile": "srgb"},
        allow_roots=(allowed,),
    )
    assert res["output_path"] == str(out_jpg.resolve())
    assert res["overwrite"] is False

    # Missing allow_roots fails closed
    with pytest.raises(ps_ops.PSOpsValidationError) as exc:
        ps_ops.validate_ops(
            "export_document",
            {"output_path": str(out_jpg), "format": "jpeg"},
            allow_roots=(),
        )
    assert exc.value.code == "write_denied"

    # Outside allow_roots
    with pytest.raises(ps_ops.PSOpsValidationError) as exc:
        ps_ops.validate_ops(
            "export_document",
            {"output_path": str(outside / "escape.jpg"), "format": "jpeg"},
            allow_roots=(allowed,),
        )
    assert exc.value.code == "path_outside_allow_root"

    # Symlink directory escape inside allow_roots
    symlink_dir = allowed / "link_out"
    symlink_dir.symlink_to(outside)
    with pytest.raises(ps_ops.PSOpsValidationError) as exc:
        ps_ops.validate_ops(
            "export_document",
            {"output_path": str(symlink_dir / "escape.jpg"), "format": "jpeg"},
            allow_roots=(allowed,),
        )
    assert exc.value.code == "symlink_rejected"

    # Format / extension mismatch
    with pytest.raises(ps_ops.PSOpsValidationError):
        ps_ops.validate_ops(
            "export_document",
            {"output_path": str(allowed / "mismatch.png"), "format": "jpeg"},
            allow_roots=(allowed,),
        )

    # Default refuse overwrite
    out_jpg.write_bytes(b"existing")
    with pytest.raises(ps_ops.PSOpsValidationError) as exc:
        ps_ops.validate_ops(
            "export_document",
            {"output_path": str(out_jpg), "format": "jpeg"},
            allow_roots=(allowed,),
        )
    assert exc.value.code == "export_target_exists"

    # Explicit overwrite=True permitted on regular non-hardlinked file
    ok_ow = ps_ops.validate_ops(
        "export_document",
        {"output_path": str(out_jpg), "format": "jpeg", "overwrite": True},
        allow_roots=(allowed,),
    )
    assert ok_ow["overwrite"] is True


# ---------------------------------------------------------------------------
# 2. PSBridgeCore + HTTP loopback server with mock UXP worker
# ---------------------------------------------------------------------------


class _MockUXPWorker:
    """Background thread speaking the exact PalantirPS UXP HTTP poll/ack protocol."""

    def __init__(self, base_url: str, *, instance_id: str = "uxp-test-1", handler=None) -> None:
        self.base_url = base_url
        self.instance_id = instance_id
        self.handler = handler or self._default_handler
        self._stop = threading.Event()
        self.seen_jobs: list[dict[str, Any]] = []
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _default_handler(self, job: dict[str, Any]) -> dict[str, Any]:
        action = job["action"]
        if action == "doc_info":
            return {
                "ok": True,
                "data": {
                    "doc_id": 101,
                    "name": "portrait.psd",
                    "path": job.get("path"),
                    "width": 4000,
                    "height": 6000,
                    "resolution": 300,
                    "color_mode": "RGBColorMode",
                    "bit_depth": 16,
                    "history_index": 4,
                    "history_name": "Open",
                    "layer_count": 2,
                    "layer_digest": "abc123",
                },
            }
        if action == "export_preview":
            return {
                "ok": True,
                "data": {
                    "width": 640,
                    "height": 960,
                    "mime_type": "image/jpeg",
                    "base64": TINY_JPEG_B64,
                },
            }
        if action == "layer_tree":
            return {
                "ok": True,
                "data": {
                    "doc_id": 101,
                    "layers": [
                        {
                            "id": 1, "name": "Background", "kind": "pixel",
                            "visible": True, "opacity": 100,
                        }
                    ],
                },
            }
        return {
            "ok": True,
            "readback_verified": True,
            "data": {
                "action": action,
                "created_layer_id": 12,
                "history_index": 5,
            },
        }

    def start(self) -> None:
        self._thread.start()
        # Wait until bridge reports worker_online
        deadline = time.monotonic() + 5.0
        with httpx.Client(base_url=self.base_url, trust_env=False) as client:
            while time.monotonic() < deadline:
                r = client.get("/bridge/health")
                if r.status_code == 200 and r.json().get("worker_online"):
                    return
                time.sleep(0.02)
        raise RuntimeError("Mock UXP worker failed to register")

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2.0)

    def _run(self) -> None:
        headers = {"X-Palantir-Client": "photoshop-uxp"}
        with httpx.Client(base_url=self.base_url, timeout=5.0, trust_env=False) as client:
            while not self._stop.is_set():
                try:
                    resp = client.post(
                        "/bridge/worker/poll",
                        headers=headers,
                        json={
                            "protocol": 1,
                            "instance_id": self.instance_id,
                            "ready": True,
                            "wait_ms": 150,
                            "meta": {"ps_version": "26.0.0", "platform": "darwin"},
                        },
                    )
                    if resp.status_code != 200:
                        time.sleep(0.05)
                        continue
                    payload = resp.json()
                    job = payload.get("job")
                    if not job:
                        continue
                    self.seen_jobs.append(job)
                    result = self.handler(job)
                    if result is None:
                        # Simulate dropped worker without ack
                        continue
                    client.post(
                        "/bridge/worker/ack",
                        headers=headers,
                        json={
                            "protocol": 1,
                            "server_epoch": payload["server_epoch"],
                            "instance_id": self.instance_id,
                            "request_id": job["request_id"],
                            "result": result,
                        },
                    )
                except Exception:
                    time.sleep(0.05)


def test_ps_bridge_token_idempotency_readback_and_restart(tmp_path: Path):
    state_dir = tmp_path / "ps_state"
    allow_dir = tmp_path / "photos"
    allow_dir.mkdir()
    doc_file = allow_dir / "portrait.psd"
    doc_file.write_bytes(b"8BPS")

    httpd, core = ps_bridge_server.start_server(
        host="127.0.0.1",
        port=0,
        state_dir=state_dir,
        level=Level.PATCH,
        allow_roots=(allow_dir,),
    )
    port = httpd.server_address[1]
    base_url = f"http://127.0.0.1:{port}"
    srv_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    srv_thread.start()

    fail_readback = False

    def custom_handler(job: dict[str, Any]) -> dict[str, Any]:
        if job["action"] == "adjustment_create" and fail_readback:
            # Missing readback_verified=True must be downgraded to readback_mismatch!
            return {"ok": True, "data": {"created_layer_id": 99}}
        return worker._default_handler(job)

    worker = _MockUXPWorker(base_url, handler=custom_handler)
    try:
        # Missing client header rejected on worker poll
        with httpx.Client(base_url=base_url, trust_env=False) as client:
            forbidden = client.post(
                "/bridge/worker/poll",
                json={"protocol": 1, "instance_id": "bad", "ready": True, "wait_ms": 0},
            )
            assert forbidden.status_code == 403

        worker.start()

        with httpx.Client(base_url=base_url, timeout=10.0, trust_env=False) as client:
            # 1. doc_info issues single-use expected_token
            r1 = client.post(
                "/bridge/call",
                json={"action": "doc_info", "path": str(doc_file)},
            )
            assert r1.status_code == 200
            d1 = r1.json()
            assert d1["ok"] is True
            tok1 = d1["result"]["expected_token"]
            assert tok1.startswith("ps_tok_")
            assert d1["result"]["token_expires_in_seconds"] == 30

            # 2. Refreshing doc_info invalidates tok1
            r2 = client.post("/bridge/call", json={"action": "doc_info", "path": str(doc_file)})
            tok2 = r2.json()["result"]["expected_token"]
            assert tok2 != tok1

            stale = client.post(
                "/bridge/call",
                json={
                    "action": "adjustment_create",
                    "path": str(doc_file),
                    "request_id": "req-stale-1",
                    "expected_token": tok1,
                    "ops": {"adjustment_type": "vibrance", "params": {"vibrance": 15}},
                },
            )
            assert stale.status_code == 409
            assert stale.json()["code"] == "stale_token"

            # 3. Valid write with tok2 succeeds and carries expected_state to worker
            w1 = client.post(
                "/bridge/call",
                json={
                    "action": "adjustment_create",
                    "path": str(doc_file),
                    "request_id": "req-write-1",
                    "expected_token": tok2,
                    "ops": {"adjustment_type": "vibrance", "params": {"vibrance": 15}},
                },
            )
            assert w1.status_code == 200
            assert w1.json()["ok"] is True
            assert worker.seen_jobs[-1]["expected_state"]["doc_id"] == 101

            # 4. Reusing same request_id with identical params returns cached result (no replay!)
            job_count_before = len(worker.seen_jobs)
            w1_dup = client.post(
                "/bridge/call",
                json={
                    "action": "adjustment_create",
                    "path": str(doc_file),
                    "request_id": "req-write-1",
                    "expected_token": tok2,
                    "ops": {"adjustment_type": "vibrance", "params": {"vibrance": 15}},
                },
            )
            assert w1_dup.status_code == 200
            assert w1_dup.json()["replayed_cached_result"] is True
            assert len(worker.seen_jobs) == job_count_before

            # 5. Reusing same request_id with different params -> request_id_conflict
            w1_conflict = client.post(
                "/bridge/call",
                json={
                    "action": "adjustment_create",
                    "path": str(doc_file),
                    "request_id": "req-write-1",
                    "expected_token": tok2,
                    "ops": {"adjustment_type": "vibrance", "params": {"vibrance": 20}},
                },
            )
            assert w1_conflict.status_code == 409
            assert w1_conflict.json()["code"] == "request_id_conflict"

            # 6. Missing readback_verified downgraded to readback_mismatch
            tok3 = client.post(
                "/bridge/call", json={"action": "doc_info", "path": str(doc_file)}
            ).json()["result"]["expected_token"]
            fail_readback = True
            w_rb = client.post(
                "/bridge/call",
                json={
                    "action": "adjustment_create",
                    "path": str(doc_file),
                    "request_id": "req-rb-1",
                    "expected_token": tok3,
                    "ops": {"adjustment_type": "vibrance", "params": {"vibrance": 10}},
                },
            )
            assert w_rb.status_code == 200
            assert w_rb.json()["ok"] is False
            assert w_rb.json()["result"]["code"] == "readback_mismatch"
            assert w_rb.json()["result"]["may_have_written"] is True

            # 7. Audit log never leaks raw tokens or base64 previews
            client.post("/bridge/call", json={"action": "export_preview"})
            audit_files = list(state_dir.glob("audit-*.jsonl"))
            assert audit_files
            audit_text = audit_files[0].read_text(encoding="utf-8")
            assert tok1 not in audit_text
            assert tok2 not in audit_text
            assert TINY_JPEG_B64 not in audit_text
    finally:
        worker.stop()
        httpd.shutdown()
        httpd.server_close()

    # 8. Simulate interrupted claimed job persisted on disk -> reload freezes to unknown_outcome
    jobs_file = state_dir / "jobs.json"
    saved = json.loads(jobs_file.read_text(encoding="utf-8"))
    saved["jobs"]["req-interrupted"] = {
        "request_id": "req-interrupted",
        "action": "adjustment_create",
        "path": str(doc_file.resolve()),
        "ops": {"adjustment_type": "vibrance", "params": {"vibrance": 5}},
        "fingerprint": "deadbeef",
        "is_write": True,
        "state": "claimed",
        "claimed_by": "old-uxp",
        "expected_state": None,
        "result": None,
        "created_at": "2026-12-16T00:00:00+00:00",
        "updated_at": "2026-12-16T00:00:00+00:00",
    }
    jobs_file.write_text(json.dumps(saved), encoding="utf-8")

    reloaded = ps_bridge_server.PSBridgeCore(
        state_dir=state_dir, level=Level.PATCH, allow_roots=(allow_dir,)
    )
    res_lookup = reloaded.handle_call({"action": "result", "request_id": "req-interrupted"})
    assert res_lookup["state"] == "unknown_outcome"
    assert res_lookup["result"]["code"] == "unknown_outcome"
    assert res_lookup["result"]["may_have_written"] is True


def test_ps_bridge_token_expiry_30s(tmp_path: Path):
    now = [1000.0]
    core = ps_bridge_server.PSBridgeCore(
        state_dir=tmp_path / "state",
        level=Level.PATCH,
        allow_roots=(tmp_path,),
        clock=lambda: now[0],
    )
    poll_req = {"protocol": 1, "instance_id": "uxp-clock", "ready": True, "wait_ms": 0}
    core.handle_worker_poll(poll_req)
    with core._lock:
        tok = core._issue_token_locked(
            "uxp-clock", {"doc_id": 7, "history_index": 1, "layer_digest": "x"}
        )

    # Advance past 30s TTL while keeping worker lease alive
    now[0] += 31.0
    core.handle_worker_poll(poll_req)

    with pytest.raises(ps_bridge_server.PSBridgeFailure) as exc:
        core.handle_call({
            "action": "adjustment_create",
            "request_id": "req-expired",
            "expected_token": tok.token,
            "ops": {"adjustment_type": "vibrance", "params": {"vibrance": 10}},
        })
    assert exc.value.code == "stale_token"


# ---------------------------------------------------------------------------
# 3. MCP Server photoshop tool end-to-end surface & display=false boundary
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_mcp_server_photoshop_surface_and_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(server.ExifTool, "version", lambda self: "12.99-mock")
    state_dir = tmp_path / "ps_state"
    allow_dir = tmp_path / "photos"
    allow_dir.mkdir()
    doc_file = allow_dir / "portrait.psd"
    doc_file.write_bytes(b"8BPS")

    httpd, _core = ps_bridge_server.start_server(
        host="127.0.0.1",
        port=0,
        state_dir=state_dir,
        level=Level.PATCH,
        allow_roots=(allow_dir,),
    )
    port = httpd.server_address[1]
    base_url = f"http://127.0.0.1:{port}"
    srv_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    srv_thread.start()
    worker = _MockUXPWorker(base_url)

    try:
        worker.start()

        # READ level: exposes only 7 read actions, readOnlyHint=True
        read_settings = Settings(
            level=Level.READ,
            log_dir=tmp_path / "logs_read",
            ps_bridge_port=port,
        )
        read_srv = server.create_server(read_settings)
        read_tools = {t.name: t for t in await read_srv.list_tools()}
        ps_read_tool = read_tools["photoshop"]
        assert ps_read_tool.inputSchema["properties"]["action"]["enum"] == list(ps_ops.READ_ACTIONS)
        assert ps_read_tool.inputSchema["additionalProperties"] is False
        assert "level" not in ps_read_tool.inputSchema["properties"]
        assert ps_read_tool.annotations.readOnlyHint is True
        assert ps_read_tool.annotations.destructiveHint is False

        # Status call at READ level
        r_status = await read_srv.call_tool("photoshop", {"action": "status"})
        assert isinstance(r_status, CallToolResult)
        assert r_status.isError is False
        assert r_status.structuredContent["ok"] is True
        assert r_status.structuredContent["bridge"]["worker_online"] is True

        # export_preview default display=false strips base64 and returns no ImageContent
        r_hidden = await read_srv.call_tool("photoshop", {"action": "export_preview"})
        assert isinstance(r_hidden, CallToolResult)
        assert not any(isinstance(block, ImageContent) for block in r_hidden.content)
        assert "base64" not in r_hidden.structuredContent["result"]["data"]
        assert r_hidden.structuredContent["result"]["data"]["width"] == 640

        # export_preview explicit display=true returns ImageContent
        res_shown = await read_srv.call_tool(
            "photoshop", {"action": "export_preview", "display": True}
        )
        assert isinstance(res_shown, CallToolResult)
        assert any(isinstance(block, ImageContent) for block in res_shown.content)
        assert res_shown.structuredContent["result"]["data"]["base64"] == TINY_JPEG_B64

        # PATCH level with allow_roots: full 17 actions + end-to-end doc_info -> write -> result
        patch_settings = Settings(
            level=Level.PATCH,
            log_dir=tmp_path / "logs_patch",
            allow_roots=(allow_dir,),
            ps_bridge_port=port,
        )
        patch_srv = server.create_server(patch_settings)
        patch_tools = {t.name: t for t in await patch_srv.list_tools()}
        ps_patch_tool = patch_tools["photoshop"]
        assert ps_patch_tool.inputSchema["properties"]["action"]["enum"] == list(ps_ops.ACTIONS)
        assert ps_patch_tool.annotations.readOnlyHint is False
        assert ps_patch_tool.annotations.destructiveHint is True

        # config.get advertises photoshop actions and ps_bridge config
        _cc, cfg = await patch_srv.call_tool("config", {"action": "get"})
        assert cfg["actions"]["photoshop"] == list(ps_ops.ACTIONS)
        assert cfg["ps_bridge"]["port"] == port

        r_doc = await patch_srv.call_tool(
            "photoshop", {"action": "doc_info", "path": str(doc_file)}
        )
        token = r_doc.structuredContent["result"]["expected_token"]

        r_write = await patch_srv.call_tool(
            "photoshop",
            {
                "action": "adjustment_create",
                "path": str(doc_file),
                "request_id": "mcp-ps-write-1",
                "expected_token": token,
                "ops": {
                    "adjustment_type": "curves",
                    "name": "S-Curve",
                    "params": {"composite": [[0, 0], [64, 56], [192, 204], [255, 255]]},
                },
            },
        )
        assert r_write.isError is False
        assert r_write.structuredContent["ok"] is True
        assert r_write.structuredContent["result"]["readback_verified"] is True

        r_lookup = await patch_srv.call_tool(
            "photoshop",
            {"action": "result", "path": str(doc_file), "request_id": "mcp-ps-write-1"},
        )
        assert r_lookup.isError is False
        assert r_lookup.structuredContent["ok"] is True
        assert r_lookup.structuredContent["state"] == "done"
    finally:
        worker.stop()
        httpd.shutdown()
        httpd.server_close()


@pytest.mark.anyio
async def test_ps_bridge_interactive_grant_and_export_sandbox(tmp_path: Path):
    """Desktop --allow-interactive-grant allows in-document layer writes & safe folder grant."""
    state_dir = tmp_path / "ps_interactive_state"
    photos_dir = tmp_path / "photos"
    photos_dir.mkdir()
    doc_file = photos_dir / "AYF_5242.JPG"
    doc_file.write_bytes(b"\xff\xd8\xff\xd9")

    httpd, core = ps_bridge_server.start_server(
        host="127.0.0.1",
        port=0,
        state_dir=state_dir,
        level=Level.PATCH,
        allow_roots=(),
        allow_interactive_grant=True,
    )
    port = httpd.server_address[1]
    srv_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    srv_thread.start()
    worker = _MockUXPWorker(f"http://127.0.0.1:{port}", instance_id="uxp-interactive")
    worker.start()
    client = ps_bridge_server.PSBridgeClient(port=port)
    try:
        health = core.health()
        assert health["writes_enabled"] is False
        assert health["interactive_writes_enabled"] is True
        assert health["allow_interactive_grant"] is True

        # 1. In-document adjustment layer write works without pre-configured disk allow_roots
        r_doc = await client.call("doc_info")
        tok = r_doc["result"]["expected_token"]
        r_adj = await client.call(
            "adjustment_create",
            request_id="interactive-adj-1",
            expected_token=tok,
            ops={
                "adjustment_type": "exposure",
                "name": "Palantir Exposure",
                "params": {"exposure": 0.25},
            },
        )
        assert r_adj["ok"] is True
        assert r_adj["result"]["readback_verified"] is True

        # 2. Disk export_document still fails closed before authorize_root
        r_doc2 = await client.call("doc_info")
        tok2 = r_doc2["result"]["expected_token"]
        r_exp_denied = await client.call(
            "export_document",
            request_id="interactive-exp-denied",
            expected_token=tok2,
            ops={"format": "jpeg", "output_path": str(photos_dir / "out.jpg")},
        )
        assert r_exp_denied["ok"] is False
        assert r_exp_denied["code"] == "write_denied"

        # 3. authorize_root rejects home/root directory and accepts real photo folder
        r_home = await client.authorize_root(str(Path.home()))
        assert r_home["ok"] is False
        assert r_home["code"] == "invalid_path"

        r_grant = await client.authorize_root(str(photos_dir))
        assert r_grant["ok"] is True
        assert str(photos_dir.resolve()) in r_grant["allow_roots"]
        assert core.writes_enabled is True
    finally:
        worker.stop()
        httpd.shutdown()
        httpd.server_close()

