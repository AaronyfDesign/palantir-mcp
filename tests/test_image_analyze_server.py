"""P0-1 MCP integration using synthetic pixels and a mocked, checked P7b transport only."""

import base64
import json
import os
import subprocess
import threading
import weakref
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import replace
from functools import partial
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import anyio
import httpx
import jsonschema
import pytest
from mcp.server.fastmcp.exceptions import ToolError
from mcp.shared.memory import create_connected_server_and_client_session
from PIL import Image

from palantir_mcp import images
from palantir_mcp import server as server_module
from palantir_mcp.audit import safe_arguments
from palantir_mcp.bridge import MAX_PREVIEW_BYTES, BridgeError
from palantir_mcp.files import FilePolicy, PinnedFile
from palantir_mcp.settings import Level

TOKEN = "preview:12345678-1234-1234-1234-123456789abc"
NEW_FIELDS = {"source": "file", "reference_path": "/not-opened.png",
              "include_skin": False, "include_full_hist": True}
ERRORS = (jsonschema.ValidationError, ValueError, ToolError, OSError)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    forbidden = Mock(side_effect=AssertionError("No host, network, catalog or subprocess access"))
    for owner, names in (
        (subprocess, ("Popen", "run")),
        (httpx.AsyncClient, ("send",)),
        (httpx.Client, ("send",)),
        (server_module.ExifTool, ("metadata", "preview", "metadata_fd", "preview_fd")),
        (server_module.LightroomRereader, ("reread",)),
        (server_module.Catalog, ("entries", "photo", "scan")),
    ):
        for name in names:
            monkeypatch.setattr(owner, name, forbidden)
    monkeypatch.setattr(server_module.ExifTool, "version", lambda self: "offline-exiftool")
    client = Mock()
    client.call = AsyncMock(side_effect=AssertionError("Unexpected bridge call"))
    monkeypatch.setattr(server_module, "BridgeClient", Mock(return_value=client))
    return client.call


def save_image(path, color=(210, 160, 130)):
    with Image.new("RGB", (32, 24), color) as image:
        image.save(path)
    return path


def preview(path, edge=1024):
    buffer = BytesIO()
    with Image.new("RGB", (32, 24), (110, 120, 130)) as image:
        image.save(buffer, "JPEG")
    payload = buffer.getvalue()
    return {"ok": True, "code": "ok", "may_have_written": False,
            "request_id": "offline-preview", "path": str(path), "preview": {
                "catalog_id": "synthetic-catalog", "photo_id": "synthetic-photo",
                "path": str(path), "is_virtual_copy": False, "copy_name": "",
                "mime_type": "image/jpeg", "rendered_by": "lightroom_export_session",
                "xmp_applied": True, "max_edge": edge, "width": 32, "height": 24,
                "size_bytes": len(payload), "base64": base64.b64encode(payload).decode(),
                "rendered_by_lr": True, "color_space": "sRGB", "snapshot_token": TOKEN,
            }}


@pytest.fixture
def env(tmp_path, settings):
    root = tmp_path / "allowed"
    root.mkdir()
    photo = save_image(root / "photo.jpg")
    reference = save_image(root / "reference.png", (50, 60, 70))
    return SimpleNamespace(root=root, photo=photo, reference=reference,
                           settings=replace(settings, allow_roots=(root,), auto_reread=False))


def records(settings):
    return [json.loads(line) for path in settings.log_dir.glob("*.jsonl")
            for line in path.read_text().splitlines()]


def diagnosis(result):
    assert not result.isError
    assert len(result.content) == 1 and result.content[0].type == "text"
    data = result.structuredContent
    assert json.loads(result.content[0].text) == data
    assert data["schema_version"] == "miril-diag-v1.2"
    assert "oklab_continuity" in data
    assert "base64" not in result.model_dump_json()
    json.dumps(data, allow_nan=False)
    return data


@pytest.mark.anyio
@pytest.mark.parametrize("level", list(Level))
async def test_discovery_and_config_agree_without_bridge(env, offline, level):
    server = server_module.create_server(replace(env.settings, level=level))
    async with create_connected_server_and_client_session(server) as session:
        tools = {tool.name: tool for tool in (await session.list_tools()).tools}
        schema = tools["image"].inputSchema
        assert schema["properties"]["action"]["enum"] == [
            "exif", "develop_params", "thumbnail", "histogram", "analyze", "sample_region",
            "detect_dust"]
        assert len(schema["oneOf"]) == 7
        assert tools["image"].annotations.readOnlyHint is True
        assert tools["image"].annotations.destructiveHint is False
        config = (await session.call_tool("config", {"action": "get"})).structuredContent
        assert config["actions"]["image"] == schema["properties"]["action"]["enum"]
        for source, size in (("file", 1), ("file", 2048), ("lr_preview", 256),
                             ("lr_preview", 1280)):
            jsonschema.validate({"action": "analyze", "path": str(env.photo),
                                 "source": source, "size": size}, schema)
    offline.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("source", ["file", "lr_preview"])
@pytest.mark.parametrize("level", list(Level))
async def test_mcp_diagnosis_reference_options_and_read_only(env, offline, source, level):
    receipt = preview(env.photo)
    offline.side_effect = None
    offline.return_value = receipt
    original_receipt = deepcopy(receipt)
    before = {path: path.read_bytes() for path in env.root.iterdir()}
    server = server_module.create_server(replace(env.settings, level=level))
    args = {"action": "analyze", "path": str(env.photo), "source": source,
            "reference_path": str(env.reference), "include_skin": True, "include_full_hist": False}
    async with create_connected_server_and_client_session(server) as session:
        data = diagnosis(await session.call_tool("image", args))
    assert "skin_vitals" in data and "histograms_256" not in data
    assert "reference_delta" in data and "reference_diagnosis_summary" in data
    assert data["reference_diagnosis_summary"]["image_meta"]["path"] == str(env.reference)
    expected = (images.analyze(env.photo, 1024, None, include_skin=True,
                               include_full_hist=False, reference=env.reference)
                if source == "file" else images.analyze_rendered_preview(
                    receipt["preview"], 1024, None, include_skin=True,
                    include_full_hist=False, reference=env.reference))
    assert {k: v for k, v in data.items() if k != "image_meta"} == {
        k: v for k, v in expected.items() if k != "image_meta"}
    assert data["image_meta"]["rendered_by_lr"] is (source == "lr_preview")
    if source == "lr_preview":
        offline.assert_awaited_once_with("export_preview", path=str(env.photo), max_edge=1024)
        assert data["image_meta"]["snapshot_token"] == TOKEN
        assert data["image_meta"]["render_provenance"] == "checked_bridge_export_preview"
        assert data["image_meta"]["color_space"] == "sRGB"
        assert data["image_meta"]["xmp_applied"] is True
        for key in ("width", "height"):
            assert data["image_meta"][key] == receipt["preview"][key]
        assert receipt["preview"]["base64"] not in json.dumps(data)
    else:
        offline.assert_not_awaited()
    assert receipt == original_receipt
    assert before == {path: path.read_bytes() for path in env.root.iterdir()}
    audit = records(env.settings)
    calls = [row for row in audit if row["event"] == "tools/call"]
    assert [row["status"] for row in calls] == ["started", "ok"]
    assert all(row["tool"] == "image" and row["level"] == level.value for row in calls)
    assert all(row["arguments"]["source"] == source for row in calls)
    assert all(row["arguments"]["reference_path"] == str(env.reference) for row in calls)
    assert all(row["arguments"]["include_skin"] is True for row in calls)
    assert all(row["arguments"]["include_full_hist"] is False for row in calls)
    assert all(row["event"] == "tools/list" and row["status"] == "ok"
               for row in audit if row not in calls)
    serialized = json.dumps(audit)
    for secret in (TOKEN, receipt["preview"]["base64"], "histograms_256", "skin_vitals"):
        assert secret not in serialized


@pytest.mark.anyio
@pytest.mark.parametrize("suffix", ["jpg", "jpeg", "png", "tif", "tiff", "webp", "bmp"])
async def test_analyze_raster_formats_defaults_and_legacy_scope(env, offline, suffix):
    photo = save_image(env.root / f"source.{suffix}")
    server = server_module.create_server(env.settings)
    data = diagnosis(await server.call_tool("image", {"action": "analyze", "path": str(photo)}))
    assert "histograms_256" in data and "skin_vitals" not in data
    assert "reference_delta" not in data
    assert data["image_meta"]["requested_long_edge"] == 1024
    if suffix not in {"jpg", "jpeg"}:
        for method in (FilePolicy(env.settings).image, FilePolicy(env.settings).sidecar):
            with pytest.raises(ValueError, match="文件类型"):
                method(str(photo))
    offline.assert_not_awaited()


@pytest.mark.anyio
async def test_nef_embedded_preview_and_raster_reference(env, offline, monkeypatch):
    nef = env.root / "synthetic.NEF"
    nef.write_bytes(b"synthetic NEF container")

    def metadata_fd(self, pinned):
        assert pinned.read(images.MAX_FILE_BYTES) == b"synthetic NEF container"
        return {"metadata": {}}

    monkeypatch.setattr(server_module.ExifTool, "metadata_fd", metadata_fd)
    monkeypatch.setattr(server_module.ExifTool, "preview_fd", lambda *args: env.photo.read_bytes())
    result = await server_module.create_server(env.settings).call_tool("image", {
        "action": "analyze", "path": str(nef), "reference_path": str(env.reference)})
    data = diagnosis(result)
    assert data["image_meta"]["source_kind"] == "nef_embedded_preview"
    assert data["image_meta"]["xmp_applied"] is False
    offline.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["exif", "develop_params", "thumbnail", "histogram"])
@pytest.mark.parametrize("field", list(NEW_FIELDS))
async def test_new_fields_never_widen_legacy_actions(env, offline, monkeypatch, action, field):
    access = Mock(side_effect=AssertionError("Schema must reject before file access"))
    monkeypatch.setattr(FilePolicy, "resolve", access)
    server = server_module.create_server(env.settings)
    schema = next(t for t in await server.list_tools() if t.name == "image").inputSchema
    args = {"action": action, "path": str(env.photo), field: NEW_FIELDS[field]}
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(args, schema)
    with pytest.raises(ERRORS):
        await server.call_tool("image", args)
    access.assert_not_called()
    offline.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("extra", [
    {"size": 0}, {"size": 2049}, {"size": 4097}, {"size": True}, {"size": "256"},
    {"size": 256.0}, {"size": None}, {"include_skin": 1}, {"include_skin": None},
    {"include_full_hist": "false"}, {"source": "url"}, {"source": None},
    {"reference_path": None}, {"display": True}, {"base64": "sensitive-client-pixels"},
    {"snapshot_token": "sensitive-client-token"}, {"expected_token": "sensitive-client-token"},
    {"rendered_by_lr": True}, {"preview": {"base64": "sensitive-client-pixels"}},
    {"color_space": "sRGB"}, {"max_edge": 256},
    {"source": "lr_preview", "size": 255}, {"source": "lr_preview", "size": 1281},
])
async def test_invalid_envelopes_rejected_before_access(env, offline, monkeypatch, extra):
    access = Mock(side_effect=AssertionError("Schema must reject before file access"))
    monkeypatch.setattr(FilePolicy, "resolve", access)
    with pytest.raises(ERRORS):
        await server_module.create_server(env.settings).call_tool("image", {
            "action": "analyze", "path": str(env.photo), **extra})
    access.assert_not_called()
    offline.assert_not_awaited()
    assert "sensitive-client" not in json.dumps(records(env.settings))


@pytest.mark.anyio
@pytest.mark.parametrize("source,size,maximum", [
    ("file", 1, 4096), ("file", 2048, 4096), ("file", 64, 64), ("file", None, 64),
    ("lr_preview", 256, 4096), ("lr_preview", 1280, 4096), ("lr_preview", None, 512),
])
async def test_exact_size_forwarding_without_clamping(env, offline, source, size, maximum):
    edge = min(1024, maximum) if size is None else size
    offline.side_effect = None
    offline.return_value = preview(env.photo, edge)
    server = server_module.create_server(replace(env.settings, max_thumbnail_size=maximum))
    args = {"action": "analyze", "path": str(env.photo), "source": source}
    if size is not None:
        args["size"] = size
    data = diagnosis(await server.call_tool("image", args))
    assert data["image_meta"]["requested_long_edge"] == edge
    if source == "lr_preview":
        offline.assert_awaited_once_with("export_preview", path=str(env.photo), max_edge=edge)
    else:
        offline.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("source,size,maximum", [
    ("file", 65, 64), ("lr_preview", 513, 512), ("lr_preview", None, 128),
    ("lr_preview", 256, 128),
])
async def test_configured_size_limits_fail_without_bridge(env, offline, source, size, maximum):
    args = {"action": "analyze", "path": str(env.photo), "source": source}
    if size is not None:
        args["size"] = size
    with pytest.raises(ERRORS):
        await server_module.create_server(replace(env.settings, max_thumbnail_size=maximum)
                                          ).call_tool("image", args)
    offline.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("source", ["file", "lr_preview"])
@pytest.mark.parametrize("case", ["outside", "escape", "large", "no-root", "relative",
                                  "url", "missing", "directory", "unsupported"])
async def test_reference_policy_before_any_decode_or_bridge(
    env, offline, monkeypatch, source, case,
):
    reference = env.reference
    settings = env.settings
    if case in {"outside", "escape"}:
        outside = save_image(env.root.parent / "outside.png")
        if case == "escape":
            reference = env.root / "escape.png"
            reference.symlink_to(outside)
        else:
            reference = outside
    elif case == "large":
        settings = replace(settings, max_image_bytes=env.reference.stat().st_size - 1)
    elif case == "no-root":
        settings = replace(settings, allow_roots=())
    elif case in {"relative", "url"}:
        reference = "relative.png" if case == "relative" else "https://example.com/ref.png"
    elif case == "missing":
        reference = env.root / "missing.png"
    elif case == "directory":
        reference = env.root
    elif case == "unsupported":
        reference = env.root / "reference.txt"
        reference.write_text("not an image")
    decode = Mock(side_effect=AssertionError("Rejected reference must not reach decoder"))
    monkeypatch.setattr(server_module, "analyze", decode)
    monkeypatch.setattr(server_module, "analyze_rendered_preview", decode)
    with pytest.raises(ERRORS):
        await server_module.create_server(settings).call_tool("image", {
            "action": "analyze", "path": str(env.photo), "source": source,
            "reference_path": str(reference)})
    decode.assert_not_called()
    offline.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["no-root", "outside", "symlink", "hardlink"])
async def test_lr_retains_p7b_path_gates(env, offline, case):
    path, settings = env.photo, env.settings
    if case == "no-root":
        settings = replace(settings, allow_roots=())
    elif case == "outside":
        path = save_image(env.root.parent / "outside.jpg")
    elif case == "symlink":
        path = env.root / "alias.jpg"
        path.symlink_to(env.photo)
    else:
        path = env.root / "alias.jpg"
        path.hardlink_to(env.photo)
    with pytest.raises(ERRORS):
        await server_module.create_server(settings).call_tool("image", {
            "action": "analyze", "path": str(path), "source": "lr_preview"})
    offline.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("case", [
    "legacy", "missing-color", "missing-token", "missing-render", "false-render",
    "bad-token", "bad-color",
    "mismatch", "payload", "dimensions", "extra", "write", "empty", "bad-base64",
])
async def test_lr_rejects_untrusted_or_incomplete_receipts(env, offline, monkeypatch, case):
    receipt = preview(env.photo)
    inner = receipt["preview"]
    if case == "legacy":
        for key in ("rendered_by_lr", "color_space", "snapshot_token"):
            inner.pop(key)
    elif case.startswith("missing-"):
        inner.pop({"missing-color": "color_space", "missing-token": "snapshot_token",
                   "missing-render": "rendered_by_lr"}[case])
    elif case == "false-render":
        inner["rendered_by_lr"] = False
    elif case == "bad-token":
        inner["snapshot_token"] = "sensitive-token"
    elif case == "bad-color":
        inner["color_space"] = "Display P3"
    elif case == "mismatch":
        inner["path"] = str(env.reference)
    elif case == "payload":
        inner["size_bytes"] = MAX_PREVIEW_BYTES + 1
        inner["base64"] = base64.b64encode(b"x" * (MAX_PREVIEW_BYTES + 1)).decode()
    elif case == "dimensions":
        inner["width"] += 1
    elif case == "extra":
        inner["secret"] = "sensitive-extra-field"
    elif case == "write":
        receipt["may_have_written"] = True
    elif case == "empty":
        inner["base64"] = ""
    else:
        inner["base64"] = "invalid!"
    offline.side_effect = None
    offline.return_value = receipt
    decode = Mock(side_effect=AssertionError("Invalid bridge receipt must not reach analyzer"))
    monkeypatch.setattr(server_module, "analyze_rendered_preview", decode)
    result = await server_module.create_server(env.settings).call_tool("image", {
        "action": "analyze", "path": str(env.photo), "source": "lr_preview"})
    assert result.isError and result.structuredContent["code"] == "bridge_invalid_response"
    assert result.structuredContent["may_have_written"] is False
    assert "preview" not in result.structuredContent
    assert all(item.type == "text" for item in result.content)
    assert "sensitive" not in result.model_dump_json()
    decode.assert_not_called()
    offline.assert_awaited_once_with("export_preview", path=str(env.photo), max_edge=1024)
    assert "base64" not in json.dumps(records(env.settings))


@pytest.mark.anyio
@pytest.mark.parametrize("code", [
    "multiple_selection", "level_denied", "root_required", "forbidden", "target_mismatch",
    "export_too_large", "export_cleanup_failed", "bridge_unavailable",
])
async def test_bridge_failures_are_read_only_no_retry_no_file_fallback(
    env, offline, monkeypatch, code,
):
    if code == "bridge_unavailable":
        # The real BridgeClient converts transport failures into a read-only envelope.
        offline.side_effect = None
        offline.return_value = {"ok": False, "code": code, "may_have_written": False}
    else:
        offline.side_effect = BridgeError(code, "sensitive-internal-details")
    decode = Mock(side_effect=AssertionError("No fallback or partial diagnosis"))
    monkeypatch.setattr(server_module, "analyze", decode)
    monkeypatch.setattr(server_module, "analyze_rendered_preview", decode)
    result = await server_module.create_server(env.settings).call_tool("image", {
        "action": "analyze", "path": str(env.photo), "source": "lr_preview"})
    assert result.isError and result.structuredContent["code"] == code
    assert result.structuredContent["may_have_written"] is False
    assert "sensitive" not in result.model_dump_json()
    decode.assert_not_called()
    offline.assert_awaited_once()
    assert [row["status"] for row in records(env.settings)] == ["started", "error"]


@pytest.mark.anyio
@pytest.mark.parametrize("source", ["file", "lr_preview"])
@pytest.mark.parametrize("failure", ["intent", "completion"])
async def test_audit_failure_is_closed_and_never_leaks_pixels(
    env, offline, monkeypatch, source, failure,
):
    offline.side_effect = None
    offline.return_value = preview(env.photo)
    server = server_module.create_server(env.settings)
    append = server.audit.append

    def fail(record):
        if record["status"] == ("started" if failure == "intent" else "ok"):
            raise OSError("synthetic audit unavailable")
        append(record)

    monkeypatch.setattr(server.audit, "append", fail)
    args = {"action": "analyze", "path": str(env.photo), "source": source}
    if failure == "intent":
        access = Mock(side_effect=AssertionError("No unaudited file access"))
        monkeypatch.setattr(FilePolicy, "pin_analysis", access)
        with pytest.raises(OSError):
            await server.call_tool("image", args)
        access.assert_not_called()
        offline.assert_not_awaited()
    else:
        result = await server.call_tool("image", args)
        assert result.isError and result.structuredContent["audit_status"] == "completion_failed"
        assert "base64" not in result.model_dump_json()
        assert all(item.type == "text" for item in result.content)


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["outside", "escape", "large", "directory", "unsupported"])
async def test_file_target_policy_precedes_decoder(env, offline, monkeypatch, case):
    path, settings = env.photo, env.settings
    if case in {"outside", "escape"}:
        outside = save_image(env.root.parent / "outside.png")
        path = outside
        if case == "escape":
            path = env.root / "escape.png"
            path.symlink_to(outside)
    elif case == "large":
        settings = replace(settings, max_image_bytes=path.stat().st_size - 1)
    elif case == "directory":
        path = env.root
    else:
        path = env.root / "source.gif"
        path.write_bytes(b"not supported")
    decode = Mock(side_effect=AssertionError("No decode before target policy"))
    monkeypatch.setattr(server_module, "analyze", decode)
    with pytest.raises(ERRORS):
        await server_module.create_server(settings).call_tool("image", {
            "action": "analyze", "path": str(path)})
    decode.assert_not_called()
    offline.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("source", ["file", "lr_preview"])
@pytest.mark.parametrize("bad_reference", [False, True])
async def test_decode_errors_are_not_successful_partial_diagnostics(
    env, offline, source, bad_reference,
):
    offline.side_effect = None
    offline.return_value = preview(env.photo)
    if bad_reference:
        env.reference.write_bytes(b"broken PNG")
    elif source == "file":
        env.photo.write_bytes(b"broken JPEG")
    else:
        payload = b"\xff\xd8\xffbroken JPEG"
        offline.return_value["preview"].update(
            base64=base64.b64encode(payload).decode(), size_bytes=len(payload))
    async with create_connected_server_and_client_session(
        server_module.create_server(env.settings)
    ) as session:
        result = await session.call_tool("image", {
            "action": "analyze", "path": str(env.photo), "source": source,
            "reference_path": str(env.reference)})
    assert result.isError
    assert "miril-diag-v1" not in result.model_dump_json()
    assert "base64" not in result.model_dump_json()
    assert all(item.type == "text" for item in result.content)
    if source == "lr_preview" and not bad_reference:
        offline.assert_awaited_once()
    else:
        # A bad reference now fails before LR export, not after its async wait.
        offline.assert_not_awaited()


@pytest.mark.anyio
async def test_lr_keeps_p7b_photo_types_without_widening_file_reads(env, offline):
    path = env.root / "synthetic.dng"
    path.write_bytes(b"synthetic DNG container; only exported pixels will be decoded")
    offline.side_effect = None
    offline.return_value = preview(path)
    data = diagnosis(await server_module.create_server(env.settings).call_tool("image", {
        "action": "analyze", "path": str(path), "source": "lr_preview"}))
    assert data["image_meta"]["rendered_by_lr"] is True
    offline.assert_awaited_once_with("export_preview", path=str(path), max_edge=1024)
    policy = FilePolicy(env.settings)
    for check in (policy.image, policy.sidecar, policy.analysis_image):
        with pytest.raises(ValueError, match="文件类型"):
            check(str(path))


def assert_closed(fd):
    with pytest.raises(OSError):
        os.fstat(fd)


def replace_with_outside(path, outside, kind):
    if kind == "file":
        path.unlink()
        path.symlink_to(outside / path.name)
    else:
        parent = path.parent
        parent.rename(parent.with_name(parent.name + "-held"))
        parent.symlink_to(outside, target_is_directory=True)


@pytest.mark.anyio
@pytest.mark.parametrize("role", ["source", "reference"])
@pytest.mark.parametrize("kind", ["file", "parent"])
@pytest.mark.parametrize("suffix", [".jpg", ".png", ".tiff", ".nef"])
async def test_pinned_source_and_reference_survive_path_swap(
    env, offline, monkeypatch, role, kind, suffix,
):
    folder = env.root / "replaceable"
    folder.mkdir()
    target = folder / ("input" + suffix)
    outside = env.root.parent / "outside"
    outside.mkdir()
    raw = b"authorized synthetic NEF"
    if suffix == ".nef":
        target.write_bytes(raw)
        (outside / target.name).write_bytes(b"forbidden NEF")
        jpeg = env.photo.read_bytes()

        def metadata(self, pinned):
            assert pinned.read(images.MAX_FILE_BYTES) == raw
            return {"metadata": {}}

        def embedded(self, pinned, tag):
            assert pinned.read(images.MAX_FILE_BYTES) == raw
            return jpeg

        monkeypatch.setattr(server_module.ExifTool, "metadata_fd", metadata)
        monkeypatch.setattr(server_module.ExifTool, "preview_fd", embedded)
    else:
        save_image(target, (20, 40, 60))
        save_image(outside / target.name, (250, 240, 230))
    engine = server_module.ExifTool("unused", 1)
    expected = images.analyze(target, 1024, engine)
    prepare = server_module.prepare_analysis
    descriptors = []

    def racing_prepare(pinned, size, exiftool):
        descriptors.append(pinned.fd)
        if pinned.path == target:
            replace_with_outside(target, outside, kind)
        return prepare(pinned, size, exiftool)

    monkeypatch.setattr(server_module, "prepare_analysis", racing_prepare)
    args = {"action": "analyze", "path": str(target if role == "source" else env.photo)}
    if role == "reference":
        args["reference_path"] = str(target)
    data = diagnosis(await server_module.create_server(env.settings).call_tool("image", args))
    actual = data if role == "source" else data["reference_diagnosis_summary"]
    assert actual["image_meta"]["path"] == str(target)
    for key in ("tone_profile", "channel_bias", "hsb_order"):
        assert actual[key] == expected[key]
    for fd in descriptors:
        assert_closed(fd)
    offline.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["file", "parent", "inplace"])
@pytest.mark.parametrize("suffix", [".png", ".nef"])
async def test_lr_wait_uses_preloaded_reference_only(env, offline, monkeypatch, kind, suffix):
    folder = env.root / "reference-dir"
    folder.mkdir()
    ref = folder / ("reference" + suffix)
    outside = env.root.parent / "outside"
    outside.mkdir()
    raw = b"authorized synthetic NEF"
    if suffix == ".nef":
        ref.write_bytes(raw)
        (outside / ref.name).write_bytes(b"forbidden NEF")
        jpeg = env.photo.read_bytes()
        monkeypatch.setattr(server_module.ExifTool, "metadata_fd", lambda *args: {"metadata": {}})
        monkeypatch.setattr(server_module.ExifTool, "preview_fd", lambda *args: jpeg)
    else:
        save_image(ref, (20, 40, 60))
        save_image(outside / ref.name, (250, 240, 230))
    expected = images.analyze(ref, 1024, server_module.ExifTool("unused", 1))
    prepare = server_module.prepare_analysis
    descriptors = []

    def track(pinned, *args):
        descriptors.append(pinned.fd)
        return prepare(pinned, *args)

    monkeypatch.setattr(server_module, "prepare_analysis", track)

    async def export(action, **kwargs):
        assert action == "export_preview"
        assert descriptors
        for fd in descriptors:
            assert_closed(fd)
        if kind == "inplace":
            ref.write_bytes(b"changed after authorization")
        else:
            replace_with_outside(ref, outside, kind)
        await anyio.sleep(0)  # Deterministic async boundary, no timing-dependent race.
        return preview(env.photo)

    offline.side_effect = export
    data = diagnosis(await server_module.create_server(env.settings).call_tool("image", {
        "action": "analyze", "path": str(env.photo), "source": "lr_preview",
        "reference_path": str(ref)}))
    actual = data["reference_diagnosis_summary"]
    assert actual["image_meta"]["path"] == str(ref)
    assert actual["tone_profile"] == expected["tone_profile"]
    assert actual["channel_bias"] == expected["channel_bias"]
    offline.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("phase", ["loading", "lr_wait", "analyze_error", "prepare_error"])
async def test_pinned_descriptors_close_on_cancel_and_exceptions(env, offline, monkeypatch, phase):
    descriptors = []
    prepare = server_module.prepare_analysis
    entered, release = threading.Event(), threading.Event()

    def track(pinned, *args):
        descriptors.append(pinned.fd)
        if phase == "prepare_error":
            raise ValueError("synthetic decoder error")
        if phase == "loading":
            entered.set()
            assert release.wait(5)
        return prepare(pinned, *args)

    monkeypatch.setattr(server_module, "prepare_analysis", track)
    if phase == "analyze_error":
        monkeypatch.setattr(server_module, "analyze",
                            Mock(side_effect=ValueError("analysis failed")))
    server = server_module.create_server(env.settings)
    args = {"action": "analyze", "path": str(env.photo), "reference_path": str(env.reference)}
    if phase in {"prepare_error", "analyze_error"}:
        with pytest.raises(ERRORS):
            await server.call_tool("image", args)
    else:
        bridge_entered = anyio.Event()

        async def export(*args, **kwargs):
            for fd in descriptors:
                assert_closed(fd)
            bridge_entered.set()
            await anyio.sleep_forever()

        async def invoke():
            await server.call_tool("image", args)

        if phase == "lr_wait":
            args["source"] = "lr_preview"
            offline.side_effect = export
        with anyio.fail_after(10):
            async with anyio.create_task_group() as group:
                group.start_soon(invoke)
                if phase == "loading":
                    assert await anyio.to_thread.run_sync(entered.wait, 5)
                else:
                    await bridge_entered.wait()
                group.cancel_scope.cancel()
                release.set()
    assert descriptors
    for fd in descriptors:
        assert_closed(fd)


@pytest.mark.anyio
@pytest.mark.parametrize("role", ["source", "reference"])
@pytest.mark.parametrize("suffix,limit", [(".png", 64 * 1024 * 1024),
                                         (".nef", 512 * 1024 * 1024)])
async def test_analysis_hard_file_budgets_before_decoder(
    env, offline, monkeypatch, role, suffix, limit,
):
    path = env.root / ("oversized" + suffix)
    with path.open("wb") as stream:
        stream.truncate(limit + 1)  # Sparse synthetic file, no large allocation or real RAW.
    decoder = Mock(side_effect=AssertionError("must reject before pixel decode"))
    monkeypatch.setattr(images, "_diagnostic_pixels", decoder)
    settings = replace(env.settings, max_image_bytes=1024 * 1024 * 1024)
    args = {"action": "analyze", "path": str(path if role == "source" else env.photo)}
    if role == "reference":
        args.update(source="lr_preview", reference_path=str(path))
    with pytest.raises(ERRORS):
        await server_module.create_server(settings).call_tool("image", args)
    decoder.assert_not_called()
    offline.assert_not_awaited()


@pytest.mark.anyio
async def test_both_source_and_reference_are_bytes_before_analysis(env, offline, monkeypatch):
    expected = images.analyze(env.photo, 1024, None, reference=env.reference)
    analyze = server_module.analyze
    outside = env.root.parent / "outside"
    outside.mkdir()
    for path in (env.photo, env.reference):
        save_image(outside / path.name, (255, 255, 255))

    def swap_both(source, size, engine, **options):
        assert isinstance(source, images.PreparedImage)
        assert isinstance(options["reference"], images.PreparedImage)
        for path in (env.photo, env.reference):
            replace_with_outside(path, outside, "file")
        return analyze(source, size, engine, **options)

    monkeypatch.setattr(server_module, "analyze", swap_both)
    data = diagnosis(await server_module.create_server(env.settings).call_tool("image", {
        "action": "analyze", "path": str(env.photo), "reference_path": str(env.reference)}))
    assert data == expected
    offline.assert_not_awaited()


@pytest.fixture
def analysis_probe(env, monkeypatch):
    """Count request lifetimes and real snapshots without retaining their pixels ourselves."""
    identity = ContextVar("analysis_test_request")
    lock = threading.Lock()
    probe = SimpleNamespace(active=set(), peak_frames=0, peak_snapshots=0, snapshots=[],
                            pins=[], reads=[], outcomes={}, errors={}, finished=set())
    run_sync = anyio.to_thread.run_sync
    pin = FilePolicy.pin_analysis
    read = PinnedFile.read
    prepare = server_module.prepare_analysis

    async def track_worker(func, *args, **kwargs):
        if isinstance(func, partial) and func.func.__name__ == "analysis_arguments":
            probe.active.add(identity.get())
            probe.peak_frames = max(probe.peak_frames, len(probe.active))
        return await run_sync(func, *args, **kwargs)

    @contextmanager
    def track_pin(policy, *args, **kwargs):
        with pin(policy, *args, **kwargs) as pinned:
            with lock:
                probe.pins.append((identity.get(), pinned.fd))
            yield pinned

    def track_read(pinned, limit):
        with lock:
            probe.reads.append(identity.get())
        return read(pinned, limit)

    def track_prepare(*args):
        prepared = prepare(*args)
        with lock:
            probe.snapshots.append(weakref.ref(prepared))
            probe.peak_snapshots = max(probe.peak_snapshots, sum(
                ref() is not None for ref in probe.snapshots))
        return prepared

    async def invoke(server, index, source, *, task_status=anyio.TASK_STATUS_IGNORED):
        token = identity.set(index)
        try:
            with anyio.CancelScope() as scope:
                task_status.started(scope)
                try:
                    probe.outcomes[index] = await server.call_tool("image", {
                        "action": "analyze", "path": str(env.photo), "source": source,
                        "reference_path": str(env.reference), "include_full_hist": False})
                except BaseException as exc:
                    # Keep exceptions/tracebacks alive: cleanup must not depend on caller GC.
                    probe.errors[index] = exc
                finally:
                    probe.active.discard(index)
                    probe.finished.add(index)
        finally:
            identity.reset(token)

    probe.invoke = invoke
    monkeypatch.setattr(anyio.to_thread, "run_sync", track_worker)
    monkeypatch.setattr(FilePolicy, "pin_analysis", track_pin)
    monkeypatch.setattr(PinnedFile, "read", track_read)
    monkeypatch.setattr(server_module, "prepare_analysis", track_prepare)
    return probe


def assert_analysis_released(probe):
    assert not probe.active
    assert all(ref() is None for ref in probe.snapshots)
    for _, fd in probe.pins:
        assert_closed(fd)
    assert probe.peak_frames <= 2
    assert probe.peak_snapshots <= 4


@pytest.mark.anyio
@pytest.mark.parametrize("source", ["file", "lr_preview"])
@pytest.mark.parametrize("completion", ["success", "cancel_waiters", "cancel_holders"])
async def test_analysis_request_lifetime_bounds_16_requests(
    env, offline, monkeypatch, analysis_probe, source, completion,
):
    probe = analysis_probe
    server = server_module.create_server(env.settings)
    entered, release = anyio.Event(), anyio.Event()
    waiting = 0

    async def hold():
        nonlocal waiting
        waiting += 1
        if waiting == 2:
            entered.set()
        await release.wait()

    run_sync = anyio.to_thread.run_sync

    async def hold_analysis(func, *args, **kwargs):
        if isinstance(func, partial) and func.func is server_module.analyze:
            # Hold after preloading but before the final worker gets its thread token.
            # Thread-only limiting would let all 16 requests retain 32 snapshots here.
            await hold()
        return await run_sync(func, *args, **kwargs)

    async def export(*args, **kwargs):
        await hold()
        return preview(env.photo)

    if source == "file":
        monkeypatch.setattr(anyio.to_thread, "run_sync", hold_analysis)
    else:
        offline.side_effect = export
    scopes = []
    with anyio.fail_after(15):
        async with anyio.create_task_group() as group:
            try:
                for index in range(16):
                    scopes.append(await group.start(probe.invoke, server, index, source))
                await entered.wait()
                await anyio.wait_all_tasks_blocked()
                assert len(probe.active) == probe.peak_frames == waiting == 2
                holders = set(probe.active)
                assert {index for index, _ in probe.pins} == holders
                assert set(probe.reads) == holders
                expected = 4 if source == "file" else 2
                assert len(probe.snapshots) == expected
                assert sum(ref() is not None for ref in probe.snapshots) == expected
                assert len(probe.pins) == expected
                for _, fd in probe.pins:
                    assert_closed(fd)
                if source == "lr_preview":
                    assert offline.await_count == 2
                    # LR waits must NOT occupy the existing thread limiter.
                    result = await server.call_tool("image", {
                        "action": "histogram", "path": str(env.photo), "size": 32})
                    assert not result.isError
                if completion == "cancel_waiters":
                    for index in set(range(16)) - holders:
                        scopes[index].cancel()
                    await anyio.wait_all_tasks_blocked()
                    assert probe.finished == set(range(16)) - holders
                    assert len(probe.pins) == len(probe.reads) == expected
                    assert len(probe.snapshots) == expected
                elif completion == "cancel_holders":
                    for index in holders:
                        scopes[index].cancel()
            finally:
                release.set()
    assert len(probe.finished) == 16
    cancelled = {"success": 0, "cancel_waiters": 14, "cancel_holders": 2}[completion]
    assert len(probe.outcomes) == 16 - cancelled
    assert len(probe.errors) == cancelled
    assert all(isinstance(exc, anyio.get_cancelled_exc_class()) for exc in probe.errors.values())
    for result in probe.outcomes.values():
        diagnosis(result)
    assert_analysis_released(probe)
    # A cancelled queue must not consume capacity or leave the server unable to recover.
    with anyio.fail_after(5):
        await probe.invoke(server, 16, source)
    diagnosis(probe.outcomes[16])
    assert_analysis_released(probe)
    if source == "file":
        offline.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("phase", [
    "prepare", "source_prepare", "analysis", "bridge", "receipt", "rendered",
])
@pytest.mark.parametrize("failure", ["error", "chained_error", "cancel"])
async def test_analysis_request_holders_release_and_recover(
    env, offline, monkeypatch, analysis_probe, phase, failure,
):
    probe = analysis_probe
    source = "file" if phase in {"prepare", "source_prepare", "analysis"} else "lr_preview"
    server = server_module.create_server(env.settings)
    entered, release = anyio.Event(), threading.Event()
    arrivals = 0
    failing = True

    def arrive():
        nonlocal arrivals
        arrivals += 1
        if arrivals == 2:
            entered.set()

    def nested_error(payload):
        # A wrapped decoder error can retain pixels in a distinct cause/context frame.
        raise OSError("synthetic inner decoder failure")

    def wait_worker(payload=None):
        anyio.from_thread.run_sync(arrive)
        assert release.wait(10)
        if failing and failure == "error":
            raise ValueError("synthetic analysis failure")
        if failing and failure == "chained_error":
            try:
                nested_error(payload)
            except OSError as exc:
                raise ValueError("synthetic wrapped decoder failure") from exc

    prepare = server_module.prepare_analysis
    analyze = server_module.analyze
    rendered = server_module.analyze_rendered_preview

    def fail_prepare(pinned, *args):
        # Fail after allocating pixels, while the pinned FD is still held.
        prepared = prepare(pinned, *args)
        if phase == "prepare" or pinned.path == env.photo:
            wait_worker(prepared)
        return prepared

    def fail_analyze(*args, **kwargs):
        wait_worker((args, kwargs))
        return analyze(*args, **kwargs)

    def fail_rendered(*args, **kwargs):
        wait_worker((args, kwargs))
        return rendered(*args, **kwargs)

    async def export(*args, **kwargs):
        if phase == "bridge":
            arrive()
            if failing and failure == "cancel":
                await anyio.sleep_forever()
            else:
                await bridge_release.wait()
                if failing:
                    raise BridgeError("bridge_unavailable", "synthetic transport failure")
        return preview(env.photo)

    bridge_release = anyio.Event()
    offline.side_effect = export
    if phase in {"prepare", "source_prepare"}:
        monkeypatch.setattr(server_module, "prepare_analysis", fail_prepare)
    elif phase == "analysis":
        monkeypatch.setattr(server_module, "analyze", fail_analyze)
    elif phase == "rendered":
        monkeypatch.setattr(server_module, "analyze_rendered_preview", fail_rendered)
    elif phase == "receipt":
        validate = server_module.validate_preview

        def fail_receipt(*args, **kwargs):
            wait_worker()
            return validate(*args, **kwargs)

        monkeypatch.setattr(server_module, "validate_preview", fail_receipt)

    scopes = []
    with anyio.fail_after(15):
        async with anyio.create_task_group() as group:
            try:
                for index in range(2):
                    scopes.append(await group.start(probe.invoke, server, index, source))
                await entered.wait()
                await anyio.wait_all_tasks_blocked()
                assert len(probe.active) == 2
                assert 2 <= sum(ref() is not None for ref in probe.snapshots) <= 4
                if failure == "cancel":
                    for scope in scopes:
                        scope.cancel()
                    if phase != "bridge":
                        # Non-abandoning run_sync must keep both permits until workers exit.
                        await anyio.wait_all_tasks_blocked()
                        assert len(probe.active) == 2
                        assert not probe.finished
            finally:
                release.set()
                bridge_release.set()
    assert probe.finished == {0, 1}
    if failure != "cancel":
        if phase in {"bridge", "receipt"}:
            assert all(result.isError for result in probe.outcomes.values())
            assert len(probe.outcomes) == 2
        else:
            assert len(probe.errors) == 2
            assert all(isinstance(exc, ToolError) for exc in probe.errors.values())
    else:
        assert len(probe.errors) == 2
        assert all(isinstance(exc, anyio.get_cancelled_exc_class())
                   for exc in probe.errors.values())
    assert_analysis_released(probe)
    # Exercise both permits again, while the first failures/tracebacks remain retained.
    failing = False
    arrivals = 0
    entered, release, bridge_release = anyio.Event(), threading.Event(), anyio.Event()
    with anyio.fail_after(15):
        async with anyio.create_task_group() as group:
            try:
                for index in (2, 3):
                    group.start_soon(probe.invoke, server, index, source)
                await entered.wait()
                await anyio.wait_all_tasks_blocked()
                assert probe.active == {2, 3}
            finally:
                release.set()
                bridge_release.set()
    for index in (2, 3):
        diagnosis(probe.outcomes[index])
    assert_analysis_released(probe)


def test_audit_only_accepts_bounded_analysis_whitelist():
    args = {"action": "analyze", "source": {"private": "sensitive"},
            "reference_path": {"base64": "sensitive"}, "include_skin": "sensitive",
            "include_full_hist": ["sensitive"], "base64": "sensitive", "snapshot_token": TOKEN,
            "secret": "sensitive", "preview": {"base64": "sensitive"}}
    safe = safe_arguments(args, tool="image")
    assert all(safe[key] == "<invalid type>" for key in NEW_FIELDS)
    assert "sensitive" not in json.dumps(safe) and TOKEN not in json.dumps(safe)
    assert safe_arguments({"action": "analyze"}, tool="image")["source"] == "file"
    assert safe_arguments({"action": "analyze", "reference_path": "x" * 5000},
                          tool="image")["reference_path"] == "x" * 4096
    assert not set(NEW_FIELDS).intersection(safe_arguments(args, tool="develop"))
    assert not set(NEW_FIELDS).intersection(safe_arguments(
        {**args, "action": "histogram"}, tool="image"))
