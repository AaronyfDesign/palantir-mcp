"""Offline tests for the Nikon NX Studio MCP aggregated tool (`nx_studio`),
`nx_ops` validation/sidecar session, and `NXBridgeCore` idempotency/result lookup."""

from __future__ import annotations

import base64
import struct
import threading
import time
from io import BytesIO
from pathlib import Path
from xml.etree.ElementTree import Element, SubElement, tostring

import pytest
from mcp.types import CallToolResult, ImageContent
from PIL import Image

from palantir_mcp import nx_host, nx_ops
from palantir_mcp.nx_bridge_server import NXBridgeClient, NXBridgeCore, NXBridgeFailure
from palantir_mcp.nx_sidecar import sidecar_path
from palantir_mcp.server import create_server
from palantir_mcp.settings import Level, Settings


def _make_sample_nksc(photo: Path) -> Path:
    def _flt(root: Element, fid: str) -> Element:
        node = SubElement(root, "filter", {"id": fid})
        SubElement(node, "active").text = "false"
        return SubElement(node, "parameters")

    root = Element("userData")
    _flt(root, "nikon::ColorShift")
    exposure = _flt(root, "nikon::ExposureSettings")
    SubElement(exposure, "ApplyGain").text = "false"
    SubElement(exposure, "Gain").text = "0"
    SubElement(exposure, "SaturationAdjustment").text = "0"

    wb = _flt(root, "nikon::WhiteBalance")
    blob = bytearray(57)
    struct.pack_into("<i", blob, 24, 5400)
    SubElement(wb, "integer", {"name": "version"}).text = "9"
    SubElement(wb, "binary", {"name": "Data"}).text = base64.b64encode(blob).decode("ascii")

    brightness = _flt(root, "nikon::Brightness")
    SubElement(brightness, "brightness").text = "0"
    contrast = _flt(root, "nikon::QuickFixContrast")
    SubElement(contrast, "integer", {"name": "QuickFixContrast"}).text = "0"
    active = _flt(root, "nikon::ActiveDLighting")
    SubElement(active, "integer", {"name": "HighlightProtection"}).text = "0"
    SubElement(active, "integer", {"name": "ShadowProtection"}).text = "0"
    dlighting = _flt(root, "nikon::DLightingHS")
    SubElement(dlighting, "shadowAdjustment").text = "0"
    dehaze = _flt(root, "nikon::Dehaze")
    SubElement(dehaze, "level").text = "5"
    booster = _flt(root, "nikon::ColorBooster")
    SubElement(booster, "integer", {"name": "ColorBooster.active"}).text = "0"
    SubElement(booster, "integer", {"name": "ColorBooster.slLevel"}).text = "0"

    inner = tostring(root, encoding="unicode")
    escaped = inner.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    outer = (
        '<?xpacket begin="\ufeff" id="W5M0MpCehiHzreSzNTczkc9d"?>\n'
        '<x:xmpmeta xmlns:x="adobe:ns:meta/">'
        '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
        '<rdf:Description xmlns:nine="http://ns.nikon.com/nine/1.0/">'
        f"<nine:NineEdits>{escaped}</nine:NineEdits>"
        "</rdf:Description></rdf:RDF></x:xmpmeta>"
    )
    sc = sidecar_path(photo)
    sc.parent.mkdir(parents=True, exist_ok=True)
    sc.write_text(outer, encoding="utf-8")
    return sc


def _make_sample_jpeg_b64() -> str:
    img = Image.new("RGB", (64, 48), (120, 140, 160))
    buf = BytesIO()
    img.save(buf, format="JPEG", quality=80)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def test_nx_ops_validate_params_and_bounds():
    cleaned = nx_ops.validate_nx_params(
        {"Exposure": 0.35, "Contrast": 15, "WhiteBalanceAdjust": 5800},
        channel="sidecar",
    )
    assert cleaned == {
        "Exposure": 0.35,
        "Contrast": 15.0,
        "WhiteBalanceAdjust": 5800.0,
    }

    with pytest.raises(nx_ops.NXOpsValidationError) as exc_unknown:
        nx_ops.validate_nx_params({"Exposure2012": 0.5})
    assert exc_unknown.value.code == "invalid_params"

    with pytest.raises(nx_ops.NXOpsValidationError):
        nx_ops.validate_nx_params({"Exposure": True})

    with pytest.raises(nx_ops.NXOpsValidationError):
        nx_ops.validate_nx_params({"Exposure": float("nan")})

    with pytest.raises(nx_ops.NXOpsValidationError):
        nx_ops.validate_nx_params({"Exposure": 9.9})

    # Sidecar enforces WB [2500, 10000], bridge allows wider [-10000, 20000]
    with pytest.raises(nx_ops.NXOpsValidationError):
        nx_ops.validate_nx_params({"WhiteBalanceAdjust": -150}, channel="sidecar")
    assert nx_ops.validate_nx_params({"WhiteBalanceAdjust": -150}, channel="bridge") == {
        "WhiteBalanceAdjust": -150.0
    }


def test_nx_ops_path_and_symlink_fail_closed(tmp_path: Path):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    photo_in = allowed / "DSC_0001.NEF"
    photo_in.write_bytes(b"raw")
    photo_out = outside / "DSC_0002.NEF"
    photo_out.write_bytes(b"raw")

    assert nx_ops.validate_nx_path(str(photo_in), allow_roots=(allowed,)) == photo_in.resolve()

    with pytest.raises(nx_ops.NXOpsValidationError) as exc_rel:
        nx_ops.validate_nx_path("relative/DSC_0001.NEF", allow_roots=(allowed,))
    assert exc_rel.value.code == "invalid_params"

    with pytest.raises(nx_ops.NXOpsValidationError) as exc_out:
        nx_ops.validate_nx_path(str(photo_out), allow_roots=(allowed,))
    assert exc_out.value.code == "path_denied"

    # Symlink file pointing inside allowed is still rejected
    link = allowed / "link.NEF"
    link.symlink_to(photo_in)
    with pytest.raises(nx_ops.NXOpsValidationError) as exc_sym:
        nx_ops.validate_nx_path(str(link), allow_roots=(allowed,))
    assert exc_sym.value.code == "symlink_rejected"

    # Empty allow_roots with enforce_allow_roots=True fails closed
    with pytest.raises(nx_ops.NXOpsValidationError) as exc_write:
        nx_ops.validate_nx_path(str(photo_in), allow_roots=(), enforce_allow_roots=True)
    assert exc_write.value.code == "write_denied"


def test_nx_sidecar_session_apply_idempotency_token_backup_and_revert(tmp_path: Path):
    root = tmp_path / "photos"
    root.mkdir()
    photo = root / "DSC_1001.NEF"
    photo.write_bytes(b"fake-nef")
    nksc = _make_sample_nksc(photo)
    original_bytes = nksc.read_bytes()

    session = nx_ops.NXSidecarSession(tmp_path / "logs")

    # 1. Read-only snapshot does not issue write token
    snap_ro = session.snapshot_sidecar(str(photo), allow_roots=(root,), issue_token=False)
    assert snap_ro["ok"] is True
    assert snap_ro["expected_token"] is None
    assert snap_ro["params"]["WhiteBalanceAdjust"] == 5400.0

    # 2. Writable snapshot issues single-use token
    snap = session.snapshot_sidecar(str(photo), allow_roots=(root,), issue_token=True)
    token = snap["expected_token"]
    assert isinstance(token, str) and token.startswith("nxs_")

    # 3. Apply writes .palantir.bak, updates .nksc, verifies readback
    applied = session.apply_sidecar(
        str(photo),
        request_id="nx-req-001",
        expected_token=token,
        params={"Exposure": 0.5, "Contrast": 18, "Dehaze": 7},
        allow_roots=(root,),
    )
    assert applied["ok"] is True
    assert applied["readback_verified"] is True
    assert applied["replayed"] is False
    backup = Path(applied["backup_path"])
    assert backup.is_file()
    assert backup.name.endswith(".palantir.bak")
    assert backup.read_bytes() == original_bytes
    assert applied["params"]["Exposure"] == 0.5
    assert applied["params"]["Contrast"] == 18.0
    assert applied["params"]["Dehaze"] == 7.0

    # 4. Same request_id + same params replays idempotently without re-consuming token
    replayed = session.apply_sidecar(
        str(photo),
        request_id="nx-req-001",
        expected_token=token,
        params={"Exposure": 0.5, "Contrast": 18, "Dehaze": 7},
        allow_roots=(root,),
    )
    assert replayed["ok"] is True
    assert replayed["replayed"] is True
    assert replayed["backup_path"] == applied["backup_path"]

    # 5. Same request_id + different params -> request_id_conflict
    with pytest.raises(nx_ops.NXOpsValidationError) as exc_conflict:
        session.apply_sidecar(
            str(photo),
            request_id="nx-req-001",
            expected_token=token,
            params={"Exposure": 1.0},
            allow_roots=(root,),
        )
    assert exc_conflict.value.code == "request_id_conflict"

    # 6. Reusing the single-use token on a new request_id -> stale_token
    with pytest.raises(nx_ops.NXOpsValidationError) as exc_stale:
        session.apply_sidecar(
            str(photo),
            request_id="nx-req-002",
            expected_token=token,
            params={"Contrast": 5},
            allow_roots=(root,),
        )
    assert exc_stale.value.code == "stale_token"

    # 7. lookup_result finds persisted record and checks path identity
    found = session.lookup_result("nx-req-001", raw_path=str(photo), allow_roots=(root,))
    assert found is not None and found["ok"] is True and found["request_id"] == "nx-req-001"
    other = root / "DSC_OTHER.NEF"
    other.write_bytes(b"other")
    with pytest.raises(nx_ops.NXOpsValidationError) as exc_mismatch:
        session.lookup_result("nx-req-001", raw_path=str(other), allow_roots=(root,))
    assert exc_mismatch.value.code == "path_mismatch"

    # 8. Revert via fresh token + .palantir.bak restores original bytes
    snap2 = session.snapshot_sidecar(str(photo), allow_roots=(root,), issue_token=True)
    reverted = session.revert_sidecar(
        str(photo),
        request_id="nx-req-revert-001",
        expected_token=snap2["expected_token"],
        backup_path=str(backup),
        allow_roots=(root,),
    )
    assert reverted["ok"] is True
    assert reverted["readback_verified"] is True
    assert nksc.read_bytes() == original_bytes


def test_nx_sidecar_readback_mismatch_fails_closed(tmp_path: Path, monkeypatch):
    root = tmp_path / "photos"
    root.mkdir()
    photo = root / "DSC_2001.NEF"
    photo.write_bytes(b"fake")
    nksc = _make_sample_nksc(photo)
    original_bytes = nksc.read_bytes()

    session = nx_ops.NXSidecarSession(tmp_path / "logs")
    snap = session.snapshot_sidecar(str(photo), allow_roots=(root,), issue_token=True)

    # Simulate drifted readback after write
    real_read = nx_ops.read_nx_sidecar

    def _drifted_read(p: Path):
        data, raw_tags = real_read(p)
        data["Exposure"] = -2.5
        return data, raw_tags

    monkeypatch.setattr(nx_ops, "read_nx_sidecar", _drifted_read)
    with pytest.raises(nx_ops.NXOpsValidationError) as exc:
        session.apply_sidecar(
            str(photo),
            request_id="nx-req-drift",
            expected_token=snap["expected_token"],
            params={"Exposure": 0.75},
            allow_roots=(root,),
        )
    assert exc.value.code == "readback_mismatch"
    assert "已自动回滚至备份" in str(exc.value)
    # File on disk must be restored to pre-write bytes
    assert nksc.read_bytes() == original_bytes


def test_nx_sidecar_readback_error_rolls_back_to_backup(tmp_path: Path, monkeypatch):
    root = tmp_path / "photos"
    root.mkdir()
    photo = root / "DSC_2002.NEF"
    photo.write_bytes(b"fake")
    nksc = _make_sample_nksc(photo)
    original_bytes = nksc.read_bytes()

    session = nx_ops.NXSidecarSession(tmp_path / "logs")
    snap = session.snapshot_sidecar(str(photo), allow_roots=(root,), issue_token=True)

    def _broken_read(p: Path):
        raise nx_ops.NXSidecarError("corrupted xml")

    monkeypatch.setattr(nx_ops, "read_nx_sidecar", _broken_read)
    with pytest.raises(nx_ops.NXOpsValidationError) as exc:
        session.apply_sidecar(
            str(photo),
            request_id="nx-req-broken-readback",
            expected_token=snap["expected_token"],
            params={"Exposure": 0.5},
            allow_roots=(root,),
        )
    assert exc.value.code == "readback_mismatch"
    assert "已自动回滚至备份" in str(exc.value)
    assert nksc.read_bytes() == original_bytes


def test_nx_sidecar_apply_skips_raster_raw_only_without_false_readback_mismatch(tmp_path: Path):
    root = tmp_path / "photos"
    root.mkdir()
    photo = root / "DSC_2003.JPG"
    photo.write_bytes(b"fake-jpg")
    _make_sample_nksc(photo)

    session = nx_ops.NXSidecarSession(tmp_path / "logs")
    snap = session.snapshot_sidecar(str(photo), allow_roots=(root,), issue_token=True)

    # Exposure is RAW-only and skipped on JPG; Contrast is supported and applied.
    res = session.apply_sidecar(
        str(photo),
        request_id="nx-req-raster-partial",
        expected_token=snap["expected_token"],
        params={"Exposure": 0.5, "Contrast": 22},
        allow_roots=(root,),
    )
    assert res["ok"] is True
    assert res["readback_verified"] is True
    assert res["applied_params"] == ["Contrast"]
    assert "Exposure" in res["skipped_params"]
    assert res["params"]["Contrast"] == 22.0


def test_nx_bridge_core_idempotent_replay_and_result_lookup(tmp_path: Path):
    core = NXBridgeCore(state_dir=tmp_path / "nx-bridge", allow_write=True)
    # Register worker online via initial poll heartbeat
    core.handle_poll({"protocol": 1, "instance_id": "nx-worker-1", "ready": True, "wait_ms": 0})

    result_box: dict[str, dict] = {}

    def _caller():
        result_box["res"] = core.handle_call({
            "action": "apply",
            "request_id": "nx-bridge-idem-1",
            "expected_token": "tok-live-1",
            "params": {"Exposure": 0.3, "Contrast": 10},
        })

    t = threading.Thread(target=_caller)
    t.start()
    time.sleep(0.05)

    claimed = core.handle_poll(
        {"protocol": 1, "instance_id": "nx-worker-1", "ready": True, "wait_ms": 200}
    )
    assert claimed["job"] is not None
    assert claimed["job"]["request_id"] == "nx-bridge-idem-1"
    core.handle_prepare({
        "protocol": 1,
        "server_epoch": core.server_epoch,
        "instance_id": "nx-worker-1",
        "request_id": "nx-bridge-idem-1",
        "before": {"Exposure": 0.0, "Contrast": 0.0},
    })
    core.handle_result({
        "protocol": 1,
        "server_epoch": core.server_epoch,
        "instance_id": "nx-worker-1",
        "request_id": "nx-bridge-idem-1",
        "result": {"ok": True, "applied": {"Exposure": 0.3, "Contrast": 10.0}},
    })
    t.join(timeout=2.0)

    first = result_box["res"]
    assert first["ok"] is True
    assert first["prepared_backup"] is not None

    # Idempotent replay returns same result without requiring another worker claim
    replay = core.handle_call({
        "action": "apply",
        "request_id": "nx-bridge-idem-1",
        "expected_token": "tok-live-1",
        "params": {"Exposure": 0.3, "Contrast": 10},
    })
    assert replay["ok"] is True
    assert replay["idempotent_replay"] is True

    # Conflicting payload with same request_id raises 409
    with pytest.raises(NXBridgeFailure) as exc_conf:
        core.handle_call({
            "action": "apply",
            "request_id": "nx-bridge-idem-1",
            "expected_token": "tok-live-1",
            "params": {"Exposure": 0.9},
        })
    assert exc_conf.value.code == "request_id_conflict"
    assert exc_conf.value.status == 409

    # Result lookup returns stored job
    looked = core.handle_call({"action": "result", "request_id": "nx-bridge-idem-1"})
    assert looked["ok"] is True
    assert looked["state"] == "done"

    with pytest.raises(NXBridgeFailure) as exc_nf:
        core.handle_call({"action": "result", "request_id": "nx-nonexistent"})
    assert exc_nf.value.code == "not_found"


@pytest.mark.anyio
async def test_mcp_nx_studio_read_and_patch_e2e(tmp_path: Path, monkeypatch):
    root = tmp_path / "workspace"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    photo = root / "DSC_9001.NEF"
    photo.write_bytes(b"raw")
    nksc = _make_sample_nksc(photo)
    orig_bytes = nksc.read_bytes()
    outside_photo = outside / "SECRET.NEF"
    outside_photo.write_bytes(b"secret")

    jpeg_b64 = _make_sample_jpeg_b64()
    bridge_calls: list[tuple[str, dict]] = []

    async def fake_bridge_call(self, action: str, **payload):
        bridge_calls.append((action, dict(payload)))
        if action == "status":
            return {"ok": True, "host": "nx-studio", "worker_online": True, "allow_write": True}
        if action == "live_selection":
            return {"ok": True, "result": {"path": str(outside_photo), "name": "SECRET.NEF"}}
        if action == "snapshot":
            return {
                "ok": True,
                "result": {"path": str(photo), "expected_token": "tok-bridge-1", "params": {}},
            }
        if action == "export_preview":
            return {
                "ok": True,
                "result": {
                    "width": 64,
                    "height": 48,
                    "mime_type": "image/jpeg",
                    "jpeg_base64": jpeg_b64,
                },
            }
        if action == "apply":
            return {
                "ok": True,
                "request_id": payload["request_id"],
                "result": {"ok": True, "params": payload["params"], "readback_verified": True},
            }
        if action == "revert_last":
            return {"ok": True, "request_id": payload["request_id"], "result": {"ok": True}}
        return {"ok": False, "code": "not_found", "message": "not found"}

    monkeypatch.setattr(NXBridgeClient, "call", fake_bridge_call)

    # 1. READ level exposes only 6 read actions
    read_settings = Settings(
        level=Level.READ,
        log_dir=tmp_path / "logs-read",
        allow_roots=(root,),
        auto_reread=False,
    )
    read_srv = create_server(read_settings)
    read_tools = {t.name: t for t in await read_srv.list_tools()}
    assert "nx_studio" in read_tools
    nx_read_schema = read_tools["nx_studio"].inputSchema
    assert nx_read_schema["properties"]["action"]["enum"] == list(nx_ops.READ_ACTIONS)
    assert nx_read_schema["additionalProperties"] is False

    # list_params returns 11 native NX parameters
    r_lp = await read_srv.call_tool("nx_studio", {"action": "list_params"})
    assert isinstance(r_lp, CallToolResult)
    assert r_lp.isError is False
    assert r_lp.structuredContent["ok"] is True
    assert r_lp.structuredContent["parameter_count"] == len(nx_host.NX_PARAMETERS) == 11

    # selection redacts path outside allow_roots
    r_sel = await read_srv.call_tool("nx_studio", {"action": "selection"})
    assert isinstance(r_sel, CallToolResult)
    assert r_sel.structuredContent["ok"] is True
    assert r_sel.structuredContent["result"]["path"] is None
    assert r_sel.structuredContent["result"]["path_redacted"] is True

    # export_preview hides base64 by default (display=False)
    r_hidden = await read_srv.call_tool("nx_studio", {"action": "export_preview"})
    assert isinstance(r_hidden, CallToolResult)
    assert r_hidden.structuredContent["ok"] is True
    assert "jpeg_base64" not in r_hidden.structuredContent["result"]
    assert not any(isinstance(b, ImageContent) for b in r_hidden.content)

    # export_preview with display=True returns ImageContent
    r_shown = await read_srv.call_tool(
        "nx_studio", {"action": "export_preview", "display": True}
    )
    assert isinstance(r_shown, CallToolResult)
    assert any(isinstance(b, ImageContent) for b in r_shown.content)

    # 2. PATCH without allow_roots fails closed on write
    no_root_settings = Settings(
        level=Level.PATCH,
        log_dir=tmp_path / "logs-noroot",
        allow_roots=(),
        auto_reread=False,
    )
    no_root_srv = create_server(no_root_settings)
    r_nr = await no_root_srv.call_tool(
        "nx_studio",
        {
            "action": "apply",
            "path": str(photo),
            "request_id": "nx-noroot-1",
            "expected_token": "tok-1",
            "ops": {"channel": "sidecar", "params": {"Contrast": 10}},
        },
    )
    assert isinstance(r_nr, CallToolResult)
    assert r_nr.isError is True
    assert r_nr.structuredContent["code"] == "write_denied"

    # 3. PATCH with explicit allow_roots completes sidecar snapshot -> apply -> result -> revert
    patch_settings = Settings(
        level=Level.PATCH,
        log_dir=tmp_path / "logs-patch",
        allow_roots=(root,),
        auto_reread=False,
    )
    patch_srv = create_server(patch_settings)
    patch_tools = {t.name: t for t in await patch_srv.list_tools()}
    assert patch_tools["nx_studio"].inputSchema["properties"]["action"]["enum"] == list(
        nx_ops.ACTIONS
    )

    _, cfg = await patch_srv.call_tool("config", {"action": "get"})
    assert cfg["actions"]["nx_studio"] == list(nx_ops.ACTIONS)
    assert cfg["nx_bridge"]["port"] == 8769

    r_snap = await patch_srv.call_tool(
        "nx_studio",
        {"action": "snapshot", "path": str(photo), "ops": {"channel": "sidecar"}},
    )
    assert r_snap.isError is False
    tok = r_snap.structuredContent["expected_token"]

    r_apply = await patch_srv.call_tool(
        "nx_studio",
        {
            "action": "apply",
            "path": str(photo),
            "request_id": "nx-mcp-sc-1",
            "expected_token": tok,
            "ops": {
                "channel": "sidecar",
                "params": {"Exposure": 0.4, "Saturation": 12},
            },
        },
    )
    assert r_apply.isError is False
    sc_apply = r_apply.structuredContent
    assert sc_apply["ok"] is True
    assert sc_apply["readback_verified"] is True
    assert Path(sc_apply["backup_path"]).is_file()

    r_res = await patch_srv.call_tool(
        "nx_studio",
        {"action": "result", "request_id": "nx-mcp-sc-1", "path": str(photo)},
    )
    assert r_res.isError is False
    assert r_res.structuredContent["ok"] is True
    assert r_res.structuredContent["request_id"] == "nx-mcp-sc-1"

    # Revert sidecar
    r_snap2 = await patch_srv.call_tool(
        "nx_studio",
        {"action": "snapshot", "path": str(photo), "ops": {"channel": "sidecar"}},
    )
    r_rev = await patch_srv.call_tool(
        "nx_studio",
        {
            "action": "revert_last",
            "path": str(photo),
            "request_id": "nx-mcp-sc-rev-1",
            "expected_token": r_snap2.structuredContent["expected_token"],
            "ops": {"channel": "sidecar", "backup_path": sc_apply["backup_path"]},
        },
    )
    assert r_rev.isError is False
    assert r_rev.structuredContent["ok"] is True
    assert nksc.read_bytes() == orig_bytes

    # 4. Bridge channel path_mismatch fails closed
    other_in_root = root / "OTHER.NEF"
    other_in_root.write_bytes(b"other")
    r_mm = await patch_srv.call_tool(
        "nx_studio",
        {"action": "snapshot", "path": str(other_in_root), "ops": {"channel": "bridge"}},
    )
    assert r_mm.isError is True
    assert r_mm.structuredContent["code"] == "path_mismatch"

    # 5. Bridge channel apply succeeds when allow_roots & params valid
    r_br = await patch_srv.call_tool(
        "nx_studio",
        {
            "action": "apply",
            "path": str(photo),
            "request_id": "nx-mcp-br-1",
            "expected_token": "tok-bridge-1",
            "ops": {"channel": "bridge", "params": {"Exposure": 0.25}},
        },
    )
    assert r_br.isError is False
    assert r_br.structuredContent["ok"] is True
    assert any(act == "apply" for act, _ in bridge_calls)
