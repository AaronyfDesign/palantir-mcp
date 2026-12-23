"""Offline D4 contract tests: real temporary XMP/writer/locks, no host or network.

The clock fixture owns all time substitution. Its anyio facade is local to
sidecar_sync, so bridge/event-loop sleeps are never replaced process-wide.
ExifTool evidence is an independent fixture table, not the writer's XML parser.
"""

import fcntl
import hashlib
import json
import os
import socket
import subprocess
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from threading import Event, get_ident
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from xml.etree import ElementTree as ET

import anyio
import httpx
import pytest
from test_params import (
    A_NAMES,
    B_LINEAR,
    B_NAMES,
    B_NONEDITABLE_CURVES,
    B_TARGET,
    BAD_NUMERIC_STRINGS,
    EXCLUDED_NAMES,
    b_curve_xml,
)
from test_xmp import FOOTER, HEADER, SYNTHETIC_RICH_XMP

import palantir_mcp.sidecar_sync as sync_module
from palantir_mcp.audit import AuditLog, request_id
from palantir_mcp.settings import Level
from palantir_mcp.sidecar_sync import (
    SidecarSynchronizer,
    SyncFailure,
    equal_value,
    reload_scope,
    state_key,
)
from palantir_mcp.transport import HttpFailure
from palantir_mcp.writes import XmpWriter, revision
from palantir_mcp.xmp import CRS, RDF, develop_params, parse_xmp

READY = {
    "status": "ready", "syntax_valid": True, "frontmost": True,
    "menu_enabled": True, "modal_open": False, "ready_to_trigger": True,
    "menu_path": "Metadata > Read Metadata from File",
}
DISPATCHED = {"status": "dispatched", "syntax_valid": True}
PARAMS = {
    "Exposure2012": 0.0, "Contrast2012": 0, "Highlights2012": -2,
    "Shadows2012": 3, "Whites2012": 0, "Blacks2012": 0, "Clarity2012": 5,
    "Sharpness": 40, "Temperature": 5500, "Tint": 10, "Vibrance": 0,
    "Saturation": 0, "Texture": 0,
}


def simple_xmp(params, *, attributes="", children=""):
    fields = " ".join(f'c:{key}="{value}"' for key, value in params.items())
    return (HEADER + f'<rdf:Description rdf:about="" {fields} {attributes}>'
            + children + "</rdf:Description>" + FOOTER).encode()


def minimal_receipt(asset):
    return {key: deepcopy(asset.write[key])
            for key in ("path", "after_revision", "before", "after")}


def plugin_context(asset):
    return {"catalog_id": "offline-catalog", "photo_id": asset.photo_id,
            "settings": deepcopy(asset.expected)}


def forbidden(*args, **kwargs):
    pytest.fail("Offline sidecar sync test reached a real process, HTTP, or socket")


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    # Exercise real coordination locks without contending with a user's live MCP.
    monkeypatch.setattr(sync_module.reread, "_LOCK_ROOT", tmp_path.resolve())
    guards = []
    for owner, names in (
        (subprocess, ("run", "Popen", "call", "check_call", "check_output")),
        (os, ("system", "posix_spawn", "posix_spawnp")),
        (socket, ("create_connection", "getaddrinfo")),
        (socket.socket, ("connect", "connect_ex")),
        (httpx.HTTPTransport, ("handle_request",)),
        (httpx.AsyncHTTPTransport, ("handle_async_request",)),
        (sync_module.reread, ("run_channel",)),
        (sync_module, ("BridgeClient", "ExifTool")),
    ):
        for name in names:
            guard = Mock(side_effect=forbidden)
            monkeypatch.setattr(owner, name, guard)
            guards.append(guard)
    # Do not modify the process-wide sys.platform used by pytest/anyio.
    monkeypatch.setattr(sync_module, "sys", SimpleNamespace(platform="darwin"))
    yield
    for guard in guards:
        guard.assert_not_called()


class Clock:
    def __init__(self):
        self.now = 100.0
        self.events = []
        self.sleeps = []

    def monotonic(self):
        return self.now

    def advance(self, seconds):
        assert seconds >= 0
        self.now += seconds

    async def sleep(self, seconds):
        assert 0 < seconds <= 60
        self.events.append("sleep")
        self.sleeps.append((self.now, seconds))
        self.advance(seconds)
        await anyio.lowlevel.checkpoint()


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(sync_module, "monotonic", clock.monotonic)
    # Patching sync_module.anyio.sleep directly would mutate the shared module.
    # Delegate lazy anyio exports (not all of them appear in vars(anyio)).
    class TimedAnyio:
        sleep = staticmethod(clock.sleep)

        def __getattr__(self, name):
            return getattr(anyio, name)

    monkeypatch.setattr(sync_module, "anyio", TimedAnyio())
    return clock


class Harness:
    def __init__(self, settings, clock):
        self.settings, self.clock = settings, clock
        self.events = clock.events
        self.writer = XmpWriter(settings, AuditLog(settings.log_dir))
        self.sync = SidecarSynchronizer(settings, self.writer)
        self.assets = []
        self.selection = []
        self.dispatched = False
        self.probed = False
        self.before_count = self.after_count = 0
        self.snapshot_hook = None
        self.exif_hook = None
        self.channel_hook = None
        self.exif_calls = []
        self.channel_calls = []

    def add(self, name="sample", *, exposure=1.25, suffix=".NEF", params=None,
            xmp_attributes="", xmp_children="", sdk_extra=None, exif_extra=None):
        photo = self.settings.allow_roots[0] / (name + suffix)
        photo.write_bytes(b"offline original stub; never decoded or opened by Lightroom")
        xmp = (photo.with_suffix(".xmp") if suffix.lower() in {".nef", ".cr3"}
               else photo.with_name(photo.name + ".xmp"))
        params = deepcopy(PARAMS if params is None else params)
        xmp.write_bytes(simple_xmp(params, attributes=xmp_attributes, children=xmp_children))
        original = xmp.read_bytes()
        write = self.writer.patch(str(xmp), {"Exposure2012": exposure})
        assert write["changed"] is True
        self.events.append("writer:committed")
        asset = SimpleNamespace(
            photo=photo, xmp=xmp, original=original, saved=xmp.read_bytes(),
            write=write, before=deepcopy(params),
            expected={**params, "Exposure2012": exposure}, sdk_extra=deepcopy(sdk_extra or {}),
            exif_extra=deepcopy(exif_extra or {}),
            photo_id=f"photo-{len(self.assets) + 1}",
        )
        self.assets.append(asset)
        self.selection.append(asset)
        return asset

    def snapshot(self):
        return {
            "ok": True, "code": "ok", "may_have_written": False,
            "instance_id": "offline-plugin-instance",
            "primary_photo_id": self.selection[0].photo_id,
            "photos": [
                {"path": str(asset.photo), "catalog_id": "offline-catalog",
                 "photo_id": asset.photo_id, "is_virtual_copy": False,
                 "metadata_status": "opaque SDK metadataStatus; not a GUI badge",
                 "settings": {**deepcopy(asset.expected if self.dispatched else asset.before),
                              **deepcopy(asset.sdk_extra)}}
                for asset in self.selection
            ],
        }

    async def observe(self, action, **kwargs):
        assert action == "sidecar_snapshot", "sync may not apply, select, or launch via SDK"
        assert kwargs == {"path": str(self.selection[0].photo)}
        if self.dispatched:
            self.after_count += 1
            phase = "after"
        else:
            self.before_count += 1
            phase = "guard" if self.probed else "before"
        self.events.append("sdk:" + phase)
        value = self.snapshot()
        if self.snapshot_hook:
            return self.snapshot_hook(value, phase)
        return value

    def exif(self, path):
        assert isinstance(path, Path) and path.suffix.lower() == ".xmp"
        assert path in {asset.xmp for asset in self.assets}, "ExifTool must read XMP, not RAW/LRCAT"
        self.events.append("exif")
        self.exif_calls.append(path)
        asset = next(asset for asset in self.assets if asset.xmp == path)
        actual = {**deepcopy(asset.expected), **deepcopy(asset.exif_extra)}
        return self.exif_hook(actual, path) if self.exif_hook else actual

    def channel(self, probe, timeout, *, deadline):
        assert type(probe) is bool and 0 < timeout <= 10
        assert self.clock.now < deadline and timeout <= deadline - self.clock.now
        self.events.append("probe" if probe else "trigger")
        self.channel_calls.append((probe, timeout, self.clock.now))
        if self.channel_hook:
            value = self.channel_hook(probe)
            if value is not None:
                return value
        if probe:
            self.probed = True
            return dict(READY)
        assert not self.dispatched, "one operation must never retry the menu"
        for asset in self.selection:
            with (self.writer.storage(asset.xmp) / "write.lock").open("r+b") as stream:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.dispatched = True
        return dict(DISPATCHED)

    async def run(self, writes=None, **kwargs):
        if writes is None:
            # Pass the real writer receipt, including pre-write revision and authorization.
            writes = [deepcopy(asset.write) for asset in self.assets]
        return await self.sync.sync(writes, **kwargs)

    def records(self):
        return [json.loads(line) for path in sorted(self.settings.log_dir.glob("*.jsonl"))
                for line in path.read_text().splitlines()]

    def sync_records(self):
        return [row for row in self.records() if row["event"] == "sidecar/sync"]

    def assert_saved(self):
        for asset in self.assets:
            assert asset.xmp.read_bytes() == asset.saved, "sync overwrote or rolled back saved XMP"
            assert Path(asset.write["backup_path"]).read_bytes() == asset.original
        assert not list(self.settings.allow_roots[0].rglob(".palantir-*.tmp"))

    def triggers(self):
        return sum(not probe for probe, _, _ in self.channel_calls)


@pytest.fixture
def harness(settings, tmp_path, clock, monkeypatch, offline):
    root = (tmp_path / "photos").resolve()
    root.mkdir()
    # Use the real frozen Settings fields, never structural extensions or fallback defaults.
    config = replace(settings, level=Level.FULL, allow_roots=(root,),
                     exiftool=str(tmp_path / "must-not-execute-exiftool"))
    harness = Harness(config, clock)
    client = SimpleNamespace(call=AsyncMock(side_effect=harness.observe))
    engine = SimpleNamespace(develop=Mock(side_effect=harness.exif))
    harness.bridge = Mock(return_value=client)
    harness.exiftool = Mock(return_value=engine)
    monkeypatch.setattr(sync_module, "BridgeClient", harness.bridge)
    monkeypatch.setattr(sync_module, "ExifTool", harness.exiftool)
    monkeypatch.setattr(sync_module.reread, "run_channel", Mock(side_effect=harness.channel))
    append = harness.writer.audit.append
    read = sync_module.read_snapshot

    def audit(record):
        append(record)
        if record["event"] == "sidecar/sync":
            harness.events.append("audit:" + record["status"])

    def snapshot(*args):
        harness.events.append("file")
        return read(*args)

    monkeypatch.setattr(harness.writer.audit, "append", Mock(side_effect=audit))
    monkeypatch.setattr(sync_module, "read_snapshot", Mock(side_effect=snapshot))
    yield harness
    assert not sync_module._SERIAL.locked(), "D4 serial lock leaked after the operation"
    assert not sync_module.reread._LIVE_LEASES, "D4 menu lease leaked after the operation"


@pytest.fixture
def blocked_audit(harness, monkeypatch):
    """Pause a real audit append in its worker, without blocking the event loop."""
    append = harness.writer.audit.append
    gates = []

    def install(status):
        loop_thread = get_ident()
        gate = SimpleNamespace(entered=anyio.Event(), release=Event(), exited=Event(), attempts=[])
        gates.append(gate)

        def audit(record):
            if record["event"] != "sidecar/sync":
                return append(record)
            assert get_ident() != loop_thread, "sync audit must not block the event loop"
            gate.attempts.append(deepcopy(record))
            if record["status"] != status:
                return append(record)
            harness.events.append(f"audit:{status}:blocked")
            anyio.from_thread.run_sync(gate.entered.set)
            try:
                assert gate.release.wait(5), "test did not release the audit worker"
                return append(record)
            finally:
                gate.exited.set()

        monkeypatch.setattr(harness.writer.audit, "append", Mock(side_effect=audit))
        return gate

    yield install
    for gate in gates:
        gate.release.set()


@pytest.fixture
def written(harness):
    return harness.add()


@pytest.fixture
def plugin_written(written):
    # Lua has already applied the authorized settings to LR before notifying MCP.
    written.before = deepcopy(written.expected)
    return written


@pytest.fixture
def rich_written(harness):
    return harness.add(
        xmp_attributes='xmlns:u="urn:offline" u:keep="unchanged"',
        xmp_children='<c:ToneCurvePV2012><rdf:Seq><rdf:li>0, 0</rdf:li>'
                     '<rdf:li>255, 255</rdf:li></rdf:Seq></c:ToneCurvePV2012>',
        sdk_extra={"ToneCurvePV2012": [[0, 0], [255, 255]]},
        exif_extra={"ToneCurvePV2012": [0, 0, 255, 255]},
    )


def manual(result, *, reason=None, dispatched=False):
    assert result["status"] == "manual_sync_required", json.dumps({
        key: value for key, value in result.items() if key != "observations"
    }, ensure_ascii=False)
    assert result["completed"] is False
    assert result["catalog_verified"] is False
    assert result.get("gui_verified", False) is False
    assert result["dispatched"] is dispatched
    assert "已写入" in result["message"] and "手动" in result["message"]
    assert "勿重新应用" in result["message"]
    if reason is not None:
        assert result["reason"] == reason


def verified(result):
    assert result["status"] == "parameters_verified", json.dumps({
        key: value for key, value in result.items() if key != "observations"
    }, ensure_ascii=False)
    assert result["sidecar_verified"] is True and result["catalog_verified"] is True
    assert result["completed"] is False and result["gui_verified"] is False
    assert result["dispatched"] is True and result["mismatches"] == {}
    assert result["dispatch_outcome"] == "dispatched"
    assert result["reason"] == "gui_confirmation_pending"
    assert result["conflict_observed_seconds"] is None
    assert result["conflict_cleared_seconds"] is None


@pytest.mark.anyio
async def test_default_order_real_writer_independent_evidence_guard_and_two_readbacks(
    harness, written, clock,
):
    assert harness.settings.auto_reread is True
    assert harness.settings.reread_delay == 3.0
    assert sync_module.anyio.sleep is not anyio.sleep
    token = request_id.set("offline-d4-success")
    try:
        result = await harness.run()
    finally:
        request_id.reset(token)

    verified(result)
    harness.assert_saved()
    events = harness.events
    trigger = events.index("trigger")
    probe = events.index("probe")
    assert events.index("writer:committed") < events.index("exif") < events.index("sdk:before")
    assert events.index("sdk:before") < events.index("audit:prepared") < events.index("sleep")
    assert events.index("sleep") < probe < events.index("sdk:guard")
    assert "file" in events[events.index("sdk:guard") + 1:trigger]
    # Durable intent may yield on fsync, so both final guards must follow it.
    assert events[:trigger + 1] == [
        "writer:committed", "file", "exif", "file", "sdk:before", "audit:prepared",
        *[event for _ in range(6) for event in ("sleep", "sdk:before")],
        "probe", "audit:dispatch_intent", "sdk:guard", "file", "trigger",
    ]
    # Both probe yields require a file recheck; the final one also requires a
    # fresh SDK snapshot and another file guard before any success/audit.
    assert events[trigger + 1:] == [
        "sleep", "sdk:after", "exif", "file", "probe", "file",
        "sleep", "sdk:after", "exif", "file", "probe", "file",
        "sdk:after", "file", "audit:parameters_verified",
    ]
    assert harness.before_count == 8 and harness.after_count == 3
    assert harness.triggers() == 1
    assert [probe for probe, _, _ in harness.channel_calls] == [True, False, True, True]
    assert harness.channel_calls[1][2] - 100.0 == pytest.approx(3.0)
    assert result["dispatch_seconds"] == 3.0
    assert result["elapsed_seconds"] == pytest.approx(3 + 2 * harness.settings.reread_poll)
    assert result["evidence_elapsed_seconds"] == result["elapsed_seconds"]
    assert all(0 < delay <= harness.settings.reread_poll for _, delay in clock.sleeps)
    assert len(harness.exif_calls) == 3
    for call in harness.exiftool.call_args_list:
        assert call.args[0] == harness.settings.exiftool and 0 < call.args[1] <= 5
    records = harness.sync_records()
    assert [row["status"] for row in records] == ["prepared", "dispatch_intent",
                                                "parameters_verified"]
    assert all(row["request_id"] == "offline-d4-success" for row in records)
    assert all(row["level"] == "full" for row in records)
    assert records[0]["revisions"] == {str(written.photo): written.write["after_revision"]}
    assert records[0]["delay_seconds"] == 3.0
    assert len(result["observations"]) == harness.before_count + 3
    assert [row["seconds"] for row in result["observations"][-3:]] == [3.5, 4.0, 4.0]
    assert len(PARAMS) == 13
    assert result["verified_fields"] == {str(written.photo): sorted(PARAMS)}
    assert records[1]["catalog_before"] == {str(written.photo): written.before}


@pytest.mark.anyio
async def test_unmodified_writer_result_uses_after_revision_not_prewrite_revision(harness, written):
    assert written.write["revision"] == revision(written.original)
    assert written.write["after_revision"] == revision(written.saved)
    assert written.write["revision"] != written.write["after_revision"]
    result = await harness.run([deepcopy(written.write)])
    harness.assert_saved()
    verified(result)
    assert harness.triggers() == 1


@pytest.mark.anyio
async def test_only_consecutive_readbacks_count_and_process_version_is_not_a_slider(harness):
    written = harness.add(params={**PARAMS, "WhiteBalance": "Custom", "ProcessVersion": "11.0"})

    def snapshots(value, phase):
        if phase == "after":
            settings = value["photos"][0]["settings"]
            settings["ProcessVersion"] = "SDK-opaque-version"
            if harness.after_count == 2:
                settings["Exposure2012"] = -2.0
        return value

    harness.snapshot_hook = snapshots
    result = await harness.run()
    verified(result)
    assert harness.after_count == 5  # matching, mismatch (reset), matching, matching, final guard
    assert result["verified_fields"] == {str(written.photo): sorted([*PARAMS, "WhiteBalance"])}
    assert len(harness.exif_calls) == 5
    assert harness.triggers() == 1
    harness.assert_saved()


@pytest.mark.anyio
@pytest.mark.parametrize("count", [1, 5], ids=["five-single-requests", "five-batches-of-five"])
async def test_five_consecutive_operations_dispatch_once_per_operation(harness, count):
    for index in range(count):
        harness.add(f"photo-{index}", exposure=1.25 + index / 10)
    for operation in range(5):
        if operation:
            for asset in harness.assets:
                asset.before = deepcopy(asset.expected)
                asset.expected["Exposure2012"] = round(asset.expected["Exposure2012"] + 0.1, 2)
                asset.write = harness.writer.patch(
                    str(asset.xmp), {"Exposure2012": asset.expected["Exposure2012"]},
                )
                asset.original = Path(asset.write["backup_path"]).read_bytes()
                asset.saved = asset.xmp.read_bytes()
        harness.dispatched = harness.probed = False
        before = len(harness.channel_calls)
        result = await harness.run()
        verified(result)
        assert sum(not call[0] for call in harness.channel_calls[before:]) == 1
        assert len(result["observations"][-1]["metadata_status"]) == count
        harness.assert_saved()
    assert harness.triggers() == 5
    assert len(harness.exif_calls) == 5 * count * 3


@pytest.mark.anyio
async def test_empty_writes_never_inspect_files_sdk_or_menu(harness, written, monkeypatch):
    noop = harness.writer.patch(str(written.xmp), {"Exposure2012": 1.25})
    assert noop["changed"] is False and noop["after_revision"] == revision(written.saved)
    monkeypatch.setattr(harness.sync, "targets", Mock(side_effect=forbidden))
    # The caller submits only committed changes, not unchanged writer results.
    result = await harness.run([item for item in [noop] if item["changed"]])
    assert result["status"] == "unchanged" and result["reason"] == "no_file_change"
    assert result["completed"] is False and result["dispatched"] is False
    harness.bridge.assert_not_called()
    harness.exiftool.assert_not_called()
    assert harness.channel_calls == [] and harness.clock.sleeps == []
    harness.assert_saved()


@pytest.mark.anyio
async def test_disabled_auto_reread_does_not_call_any_dependency(harness, written, monkeypatch):
    harness.sync.settings = replace(harness.settings, auto_reread=False)
    monkeypatch.setattr(harness.sync, "targets", Mock(side_effect=forbidden))
    result = await harness.run()
    assert result["status"] == "disabled" and result["reason"] == "auto_reread_disabled"
    assert result["dispatched"] is False and result["completed"] is False
    assert "已写入" in result["message"]
    harness.bridge.assert_not_called()
    harness.exiftool.assert_not_called()
    assert harness.channel_calls == [] and harness.clock.sleeps == []
    harness.assert_saved()


@pytest.mark.anyio
@pytest.mark.parametrize("gate", ["read-level", "no-roots", "platform"])
async def test_permission_and_platform_fail_closed_after_saved_write(harness, written,
                                                                   monkeypatch, gate):
    if gate == "platform":
        monkeypatch.setattr(sync_module, "sys", SimpleNamespace(platform="linux"))
    else:
        harness.sync.settings = replace(
            harness.settings, **({"level": Level.READ} if gate == "read-level"
                                 else {"allow_roots": ()}),
        )
    result = await harness.run()
    manual(result, reason="macos_required" if gate == "platform" else "permission_required")
    harness.bridge.assert_not_called()
    harness.exiftool.assert_not_called()
    assert harness.channel_calls == []
    harness.assert_saved()


@pytest.mark.anyio
@pytest.mark.parametrize("phase", ["probe", "trigger", "readback"])
@pytest.mark.parametrize("reason", [
    "not_running", "not_frontmost", "ambiguous_process", "menu_unavailable",
    "ambiguous_menu", "menu_disabled", "accessibility_unavailable", "modal_open",
    "unconfirmed_channel_result", "osascript_failed_or_timed_out",
])
async def test_channel_failures_are_manual_without_retry(harness, written, phase, reason):
    def channel(probe):
        fail = ((phase == "probe" and probe and not harness.dispatched)
                or (phase == "trigger" and not probe)
                or (phase == "readback" and harness.dispatched))
        if fail:
            return {"status": "blocked" if probe else "unknown_outcome", "reason": reason,
                    "syntax_valid": True, "ready_to_trigger": False}
        return None

    harness.channel_hook = channel
    result = await harness.run()
    manual(result, reason=reason, dispatched=phase == "readback")
    assert harness.triggers() == (0 if phase == "probe" else 1)
    assert harness.after_count == (1 if phase == "readback" else 0)
    assert result.get("dispatch_attempted", False) is (phase != "probe")
    if phase == "trigger":
        assert result["dispatch_outcome"] == "unknown_outcome"
    elif phase == "readback":
        assert result["dispatch_outcome"] == "dispatched"
    else:
        assert "dispatch_outcome" not in result
    harness.assert_saved()


@pytest.mark.anyio
@pytest.mark.parametrize("phase", ["probe", "trigger"])
@pytest.mark.parametrize("failure", [
    RuntimeError("AppleScript 编译失败；未执行宿主操作"),
    subprocess.TimeoutExpired("offline-command", 10),
    OSError("offline channel unavailable"),
], ids=["compile-error", "timeout", "missing-channel"])
async def test_channel_exceptions_preserve_original_write(harness, written, phase, failure):
    def channel(probe):
        if probe == (phase == "probe"):
            raise failure
        return None

    harness.channel_hook = channel
    result = await harness.run()
    manual(result)
    assert result["error_type"] == type(failure).__name__
    assert harness.triggers() == (phase == "trigger")
    assert result.get("dispatch_attempted", False) is (phase == "trigger")
    if phase == "trigger":
        assert result["dispatch_outcome"] == "unknown"
    else:
        assert "dispatch_outcome" not in result
    harness.assert_saved()


@pytest.mark.anyio
@pytest.mark.parametrize("phase", ["before", "after"])
@pytest.mark.parametrize("code", [
    "bridge_unavailable", "bridge_timeout", "busy", "snapshot_unstable", "target_mismatch",
    "protected_photo", "sdk_unavailable", "no_catalog", "no_selection",
])
async def test_sdk_missing_or_failed_observation_never_promotes_success(
    harness, written, phase, code,
):
    def snapshots(value, observed_phase):
        if observed_phase == phase:
            return {"ok": False, "code": code, "may_have_written": False}
        return value

    harness.snapshot_hook = snapshots
    result = await harness.run()
    reason = ("sdk_observation_unavailable" if code in {
        "sdk_unavailable", "no_catalog", "no_selection",
    } else code)
    manual(result, reason=reason, dispatched=phase == "after")
    assert harness.triggers() == (phase == "after")
    harness.assert_saved()


@pytest.mark.anyio
@pytest.mark.parametrize("phase", ["wait", "guard", "after"])
@pytest.mark.parametrize("change", ["selection", "catalog", "instance", "primary", "photo-id"])
async def test_identity_drift_at_every_yield_boundary_is_manual(harness, phase, change):
    first = harness.add("first")
    second = harness.add("second", suffix=".CR3")
    outsider = first.photo.with_name("not-written.NEF")
    outsider.write_bytes(b"unwritten other original")
    outsider.with_suffix(".xmp").write_bytes(first.saved)

    def snapshots(value, observed_phase):
        should_change = (harness.before_count == 2 if phase == "wait"
                         else observed_phase == phase)
        if should_change:
            if change == "selection":
                value["photos"][1]["path"] = str(outsider)
            elif change == "catalog":
                for photo in value["photos"]:
                    photo["catalog_id"] = "different-catalog"
            elif change == "instance":
                value["instance_id"] = "different-plugin-instance"
            elif change == "primary":
                value["primary_photo_id"] = second.photo_id
            else:
                value["photos"][1]["photo_id"] = "different-photo-id"
        return value

    harness.snapshot_hook = snapshots
    result = await harness.run()
    manual(result, dispatched=phase == "after")
    assert result["reason"] in {"selection_changed", "selection_mismatch"}
    assert harness.triggers() == (phase == "after")
    harness.assert_saved()


@pytest.mark.anyio
@pytest.mark.parametrize("phase", ["wait", "guard"])
@pytest.mark.parametrize("parameter", ["Exposure2012", "ToneCurvePV2012", "unknown-setting"])
async def test_entire_sdk_settings_are_guarded_before_dispatch(harness, written, phase, parameter):
    def snapshots(value, observed_phase):
        if ((phase == "wait" and harness.before_count == 2)
                or observed_phase == phase):
            value["photos"][0]["settings"][parameter] = 42
        return value

    harness.snapshot_hook = snapshots
    result = await harness.run()
    manual(result, reason="catalog_changed_before_dispatch")
    assert harness.triggers() == 0
    harness.assert_saved()


@pytest.mark.anyio
@pytest.mark.parametrize("phase", ["before", "after"])
async def test_extra_selected_original_is_not_silently_filtered(harness, written, phase):
    extra = written.photo.with_name("extra-selected.NEF")
    extra.write_bytes(b"must not receive a menu action")
    extra.with_suffix(".xmp").write_bytes(written.saved)

    def snapshots(value, observed_phase):
        if observed_phase == phase:
            photo = deepcopy(value["photos"][0])
            photo.update(path=str(extra), photo_id="extra-photo")
            value["photos"].append(photo)
        return value

    harness.snapshot_hook = snapshots
    result = await harness.run()
    manual(result, reason="selection_mismatch", dispatched=phase == "after")
    assert harness.triggers() == (phase == "after")
    harness.assert_saved()


@pytest.mark.anyio
@pytest.mark.parametrize("phase", ["before", "after"])
@pytest.mark.parametrize("forgery", [
    "not-object", "ok-integer", "virtual-copy", "virtual-copy-integer", "missing-settings",
    "empty-photos", "duplicate-photo", "missing-instance", "wrong-code", "may-have-written",
    "non-durable", "observed-result", "unknown-photo-field", "invalid-primary", "nonfinite",
])
async def test_forged_or_incomplete_sdk_response_is_not_evidence(harness, written, phase, forgery):
    def snapshots(value, observed_phase):
        if observed_phase != phase:
            return value
        photo = value["photos"][0]
        if forgery == "not-object":
            return [value]
        if forgery == "ok-integer":
            value["ok"] = 1
        elif forgery in {"virtual-copy", "virtual-copy-integer"}:
            photo["is_virtual_copy"] = True if forgery == "virtual-copy" else 0
        elif forgery == "missing-settings":
            photo.pop("settings")
        elif forgery == "empty-photos":
            value["photos"] = []
        elif forgery == "duplicate-photo":
            value["photos"].append(deepcopy(photo))
        elif forgery == "missing-instance":
            value.pop("instance_id")
        elif forgery == "wrong-code":
            value["code"] = "not-ok"
        elif forgery == "may-have-written":
            value["may_have_written"] = True
        elif forgery == "non-durable":
            value["durable"] = False
        elif forgery == "observed-result":
            value["observed_result"] = deepcopy(value)
        elif forgery == "unknown-photo-field":
            photo["sdk_verified"] = True
        elif forgery == "invalid-primary":
            value["primary_photo_id"] = "not-selected"
        elif forgery == "nonfinite":
            photo["settings"]["Exposure2012"] = float("nan")
        return value

    harness.snapshot_hook = snapshots
    result = await harness.run()
    manual(result, dispatched=phase == "after")
    assert harness.triggers() == (phase == "after")
    assert (harness.before_count if phase == "before" else harness.after_count) == 1
    harness.assert_saved()


@pytest.mark.anyio
@pytest.mark.parametrize("phase", ["before", "after"])
@pytest.mark.parametrize("corruption", ["mismatch", "missing", "extra", "bool", "exception"])
async def test_exiftool_evidence_must_match_all_present_xmp_fields(harness, written,
                                                                phase, corruption):
    def evidence(actual, path):
        if harness.dispatched != (phase == "after"):
            return actual
        if corruption == "exception":
            raise RuntimeError("offline ExifTool read failure")
        if corruption == "missing":
            actual.pop("Exposure2012")
        elif corruption == "extra":
            actual["IncrementalTint"] = 0
        elif corruption == "bool":
            actual["Contrast2012"] = False  # False must not compare equal to XMP zero.
        else:
            actual["Exposure2012"] = -3.0
        return actual

    harness.exif_hook = evidence
    result = await harness.run()
    manual(result, reason="sync_failed" if corruption == "exception" else "exiftool_mismatch",
           dispatched=phase == "after")
    assert harness.triggers() == (phase == "after")
    if phase == "before":
        harness.bridge.assert_not_called()
        assert harness.channel_calls == []
    harness.assert_saved()


@pytest.mark.anyio
async def test_xmp_without_numeric_evidence_cannot_trigger(harness, written):
    written.saved = (HEADER + '<rdf:Description c:WhiteBalance="Custom" '
                     'c:ProcessVersion="11.0"/>' + FOOTER).encode()
    written.xmp.write_bytes(written.saved)
    written.write["after_revision"] = revision(written.saved)
    written.expected = {"WhiteBalance": "Custom", "ProcessVersion": "11.0"}
    result = await harness.run()
    manual(result, reason="no_verifiable_parameters")
    harness.bridge.assert_not_called()
    assert harness.channel_calls == []
    harness.assert_saved()


@pytest.mark.anyio
@pytest.mark.parametrize("bad_value", [None, False, True, [], {}, "not-a-number", -4.0],
                         ids=["missing", "false", "true", "list", "object", "text", "mismatch"])
async def test_missing_or_non_numeric_catalog_parameters_reach_bounded_manual_result(
    harness, written, clock, bad_value,
):
    def snapshots(value, phase):
        if phase == "after":
            fields = value["photos"][0]["settings"]
            if bad_value is None:
                fields.pop("Contrast2012")
            else:
                fields["Contrast2012"] = bad_value
        return value

    harness.snapshot_hook = snapshots
    result = await harness.run()
    manual(result, reason="deadline_exceeded", dispatched=True)
    assert result["mismatches"][str(written.photo)]["Contrast2012"] == {
        "sidecar": 0, "catalog": bad_value,
    }
    assert result["sidecar_verified"] is True
    assert result["elapsed_seconds"] == 60.0 and clock.now == 160.0
    assert harness.triggers() == 1
    harness.assert_saved()


@pytest.mark.anyio
@pytest.mark.parametrize("phase", ["wait", "guard"])
async def test_numeric_to_boolean_catalog_drift_must_block_dispatch(harness, written, phase):
    def snapshots(value, observed_phase):
        if ((phase == "wait" and harness.before_count == 2) or observed_phase == phase):
            value["photos"][0]["settings"]["Contrast2012"] = False
        return value

    harness.snapshot_hook = snapshots
    result = await harness.run()
    harness.assert_saved()
    manual(result, reason="catalog_changed_before_dispatch")
    assert harness.triggers() == 0


@pytest.mark.parametrize(("left", "right", "expected"), [
    ("+1.2500", 1.25, True), (0, "-0.000", True), (1, 1.0000005, True),
    (1, 1.000002, False), ("Custom", "Custom", True), ("Custom", "As Shot", False),
    (False, 0, False), (True, 1, False), (False, False, False), (True, "1", False),
    (None, 0, False), ([], 0, False), ({}, 0, False), ("NaN", 0, False),
    (float("inf"), 0, False), (float("nan"), 0, False), ("1e999", 1, False),
])
def test_value_comparison_never_accepts_bool_as_numeric(left, right, expected):
    assert equal_value(left, right) is expected


@pytest.mark.anyio
@pytest.mark.parametrize("binding", ["after_revision", "sidecar_md5"])
@pytest.mark.parametrize("phase", ["initial", "exif", "probe", "after", "final-probe", "final-sdk"])
async def test_sidecar_byte_drift_invalidates_revision_and_plugin_md5(
    harness, written, binding, phase,
):
    digest = (revision(written.saved) if binding == "after_revision"
              else hashlib.md5(written.saved).hexdigest())
    receipt = minimal_receipt(written)
    receipt.pop("after_revision")
    receipt[binding] = digest
    mutated = False

    def mutate():
        nonlocal mutated
        if not mutated:
            # Same develop values, distinct bytes: parameter equality cannot replace hashes.
            written.saved += b"\n<!-- external metadata save -->\n"
            written.xmp.write_bytes(written.saved)
            mutated = True

    if phase == "initial":
        mutate()
    elif phase == "exif":
        def evidence(actual, path):
            mutate()
            return actual
        harness.exif_hook = evidence
    elif phase in {"probe", "final-probe"}:
        def channel(probe):
            if probe and (phase == "probe" or harness.after_count == 2):
                mutate()
            return None
        harness.channel_hook = channel
    else:
        def snapshots(value, observed_phase):
            if observed_phase == "after" and (phase == "after" or harness.after_count == 3):
                mutate()
            return value
        harness.snapshot_hook = snapshots
    result = await harness.run([receipt])
    harness.assert_saved()  # Do not undo the external write either.
    dispatched = phase in {"after", "final-probe", "final-sdk"}
    manual(result, reason="sidecar_changed", dispatched=dispatched)
    assert mutated and harness.triggers() == dispatched
    if phase == "final-sdk":
        assert harness.after_count == 3


@pytest.mark.anyio
@pytest.mark.parametrize("outcome", ["blocked", "unknown_outcome"])
async def test_dispatch_refusal_and_unknown_outcome_are_not_conflated(harness, written, outcome):
    def channel(probe):
        if not probe:
            return {"status": outcome, "reason": "offline-dispatch-result", "syntax_valid": True}
        return None

    harness.channel_hook = channel
    result = await harness.run()
    manual(result, reason="offline-dispatch-result")
    assert result["dispatch_attempted"] is True and result["dispatch_outcome"] == outcome
    assert harness.triggers() == 1 and harness.after_count == 0
    assert [call[0] for call in harness.channel_calls] == [True, False]
    harness.assert_saved()


@pytest.mark.anyio
async def test_plugin_md5_notification_is_read_only_and_verifies(
    harness, plugin_written, monkeypatch,
):
    written = plugin_written
    for name in ("patch", "restore", "commit", "backup"):
        monkeypatch.setattr(harness.writer, name, Mock(side_effect=forbidden))
    result = await harness.sync.sync_plugin(
        str(written.photo), hashlib.md5(written.saved).hexdigest(),
        expected_context=plugin_context(written),
    )
    verified(result)
    assert harness.triggers() == 1
    assert harness.after_count == 3
    assert result["verified_fields"] == {str(written.photo): sorted(PARAMS)}
    harness.assert_saved()


@pytest.mark.anyio
@pytest.mark.parametrize("md5", [None, True, "", "0" * 31, "0" * 33, "G" * 32, "A" * 32])
async def test_invalid_plugin_notification_does_not_start_sync(harness, written, md5):
    with pytest.raises(ValueError, match="invalid sidecar sync notification"):
        await harness.sync.sync_plugin(str(written.photo), md5,
                                       expected_context=plugin_context(written))
    harness.bridge.assert_not_called()
    harness.exiftool.assert_not_called()
    assert harness.channel_calls == []
    harness.assert_saved()


@pytest.mark.anyio
async def test_valid_but_wrong_plugin_md5_is_manual_without_trigger(harness, written):
    result = await harness.sync.sync_plugin(str(written.photo), "0" * 32,
                                           expected_context=plugin_context(written))
    manual(result, reason="sidecar_changed")
    assert harness.channel_calls == []
    harness.assert_saved()


@pytest.mark.anyio
async def test_plugin_missing_photo_reports_saved_write_manual(harness, written):
    result = await harness.sync.sync_plugin(
        str(written.photo.with_name("missing.NEF")), hashlib.md5(written.saved).hexdigest(),
        expected_context=plugin_context(written),
    )
    manual(result, reason="invalid_target")
    harness.bridge.assert_not_called()
    assert harness.channel_calls == []
    harness.assert_saved()


@pytest.mark.anyio
@pytest.mark.parametrize("explicit", [False, True], ids=["inferred", "explicit-photo"])
async def test_jpeg_sidecar_is_saved_but_never_reread(harness, explicit):
    asset = harness.add(suffix=".JPG")
    receipt = minimal_receipt(asset)
    if explicit:
        receipt["photo_path"] = str(asset.photo)
    result = await harness.run([receipt])
    manual(result)
    assert harness.channel_calls == []
    harness.exiftool.assert_not_called()
    harness.bridge.assert_not_called()
    harness.assert_saved()


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["no-raw", "same-stem-nef-cr3"])
async def test_raw_resolution_must_have_exactly_one_original(harness, written, case):
    if case == "no-raw":
        written.photo.unlink()
    else:
        written.photo.with_suffix(".CR3").write_bytes(b"ambiguous original with same stem")
    result = await harness.run()
    manual(result, reason="raw_target_ambiguous_or_unsupported")
    assert harness.channel_calls == []
    harness.exiftool.assert_not_called()
    harness.assert_saved()


@pytest.mark.anyio
async def test_unrelated_raw_without_sidecar_must_not_poison_target_resolution(harness, written):
    written.photo.with_name("unrelated-no-sidecar.NEF").write_bytes(b"unrelated original")
    result = await harness.run()
    harness.assert_saved()
    verified(result)
    assert harness.triggers() == 1


@pytest.mark.anyio
@pytest.mark.parametrize("target", ["photo", "sidecar"])
@pytest.mark.parametrize("link", ["hardlink", "symlink"])
async def test_linked_original_or_sidecar_blocks_menu(harness, written, target, link):
    path = written.photo if target == "photo" else written.xmp
    alias = path.with_name("alias" + path.suffix)
    if link == "hardlink":
        alias.hardlink_to(path)
    else:
        path.rename(alias)
        path.symlink_to(alias)
    result = await harness.run([{
        **minimal_receipt(written), "photo_path": str(written.photo),
    }])
    manual(result)
    assert harness.channel_calls == []
    harness.exiftool.assert_not_called()
    harness.assert_saved()


@pytest.mark.anyio
async def test_symlink_alias_to_an_otherwise_valid_sidecar_is_rejected(harness, written):
    alias = written.xmp.with_name("incoming-alias.xmp")
    alias.symlink_to(written.xmp)
    result = await harness.run([{
        **minimal_receipt(written), "path": str(alias), "photo_path": str(written.photo),
    }])
    harness.assert_saved()
    manual(result)
    assert harness.triggers() == 0


@pytest.mark.anyio
async def test_explicit_photo_cannot_point_at_another_sidecar(harness, written):
    other = harness.add("other")
    result = await harness.run([{**minimal_receipt(written), "photo_path": str(other.photo)}])
    manual(result, reason="sidecar_target_mismatch")
    assert harness.channel_calls == []
    harness.assert_saved()


@pytest.mark.anyio
async def test_duplicate_targets_are_rejected_before_locking_or_dispatch(harness, written):
    receipt = minimal_receipt(written)
    result = await harness.run([receipt, dict(receipt)])
    manual(result, reason="duplicate_target")
    assert harness.channel_calls == []
    harness.assert_saved()


@pytest.mark.anyio
async def test_oversized_batch_is_rejected_before_dependencies(harness, written):
    result = await harness.run([{"path": str(written.xmp)}] * 101)
    manual(result, reason="invalid_batch")
    harness.bridge.assert_not_called()
    harness.exiftool.assert_not_called()
    assert harness.channel_calls == []
    harness.assert_saved()


@pytest.mark.anyio
@pytest.mark.parametrize("lock", ["serial", "writer"])
async def test_busy_lock_is_nonblocking_and_does_not_dispatch(harness, written, lock):
    if lock == "serial":
        assert sync_module._SERIAL.acquire(blocking=False)
        try:
            result = await harness.run()
            assert sync_module._SERIAL.locked(), "contender released another operation's lock"
        finally:
            sync_module._SERIAL.release()
    else:
        with harness.writer.locked(written.xmp):
            result = await harness.run()
    manual(result, reason="sync_busy" if lock == "serial" else "sync_failed")
    harness.bridge.assert_not_called()
    harness.exiftool.assert_not_called()
    assert harness.channel_calls == [] and harness.clock.sleeps == []
    harness.assert_saved()
    with harness.writer.locked(written.xmp, blocking=False):
        pass


@pytest.mark.anyio
@pytest.mark.parametrize("phase", ["prepared", "dispatch_intent", "parameters_verified"])
async def test_audit_failures_never_dispatch_unaudited_or_report_success(
    harness, written, monkeypatch, phase,
):
    append = harness.writer.audit.append
    attempted = []

    def audit(record):
        if record["event"] == "sidecar/sync":
            attempted.append(record["status"])
        if record["event"] == "sidecar/sync" and record["status"] == phase:
            raise OSError("offline injected audit storage failure")
        append(record)

    monkeypatch.setattr(harness.writer.audit, "append", Mock(side_effect=audit))
    result = await harness.run()
    manual(result, reason="completion_audit_failed" if phase == "parameters_verified"
           else "sync_failed", dispatched=phase == "parameters_verified")
    assert harness.triggers() == (phase == "parameters_verified")
    assert attempted.count(phase) == 1, "audit failure branch was not exercised exactly once"
    assert all(row["status"] != "parameters_verified" for row in harness.sync_records())
    if phase == "prepared":
        assert harness.channel_calls == []
    harness.assert_saved()
    with harness.writer.locked(written.xmp, blocking=False):
        pass


@pytest.mark.anyio
@pytest.mark.parametrize("change", ["photo-id", "settings"])
async def test_dispatch_intent_audit_wait_precedes_final_sdk_guard(
    harness, written, clock, blocked_audit, change,
):
    gate = blocked_audit("dispatch_intent")
    done = anyio.Event()
    outcomes = []
    original_id = written.photo_id

    async def synchronize():
        try:
            outcomes.append(await harness.run())
        finally:
            done.set()

    with anyio.fail_after(5):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(synchronize)
            try:
                await gate.entered.wait()
                # The initial SDK snapshot and six settle polls are complete, but
                # the final SDK guard must wait for durable dispatch intent.
                assert harness.before_count == 7 and harness.after_count == 0
                assert harness.events[-2:] == ["probe", "audit:dispatch_intent:blocked"]
                assert not done.is_set() and not gate.exited.is_set()
                assert harness.triggers() == 0
                if change == "photo-id":
                    written.photo_id = "changed-during-audit"
                else:
                    written.before["Contrast2012"] = 42
                clock.advance(0.75)
            finally:
                gate.release.set()
            await done.wait()

    assert gate.exited.is_set() and len(outcomes) == 1
    reason = "selection_changed" if change == "photo-id" else "catalog_changed_before_dispatch"
    manual(outcomes[0], reason=reason)
    assert not outcomes[0].get("dispatch_attempted", False)
    assert "dispatch_outcome" not in outcomes[0]
    assert outcomes[0]["observations"][-1]["seconds"] == 3.75
    assert harness.before_count == 8 and harness.after_count == 0
    assert [call[0] for call in harness.channel_calls] == [True]
    assert harness.events[harness.events.index("probe"):] == [
        "probe", "audit:dispatch_intent:blocked", "audit:dispatch_intent",
        "sdk:guard", "audit:manual_sync_required",
    ]
    records = harness.sync_records()
    assert [row["status"] for row in records] == [
        "prepared", "dispatch_intent", "manual_sync_required",
    ]
    # Intent records the old identity/settings, not the concurrently changed SDK.
    assert records[1]["selection"][1] == original_id
    assert records[1]["catalog_before"][str(written.photo)]["Contrast2012"] == 0
    harness.assert_saved()


@pytest.mark.anyio
async def test_completion_audit_delay_is_in_total_elapsed_not_evidence_time(
    harness, written, clock, blocked_audit,
):
    gate = blocked_audit("parameters_verified")
    done = anyio.Event()
    outcomes = []

    async def synchronize():
        try:
            outcomes.append(await harness.run())
        finally:
            done.set()

    with anyio.fail_after(5):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(synchronize)
            try:
                await gate.entered.wait()
                assert not done.is_set() and not gate.exited.is_set()
                assert harness.after_count == 3 and harness.triggers() == 1
                verified(gate.attempts[-1])
                assert gate.attempts[-1]["evidence_elapsed_seconds"] == 4.0
                assert clock.now == 104.0
                # Durable completion is not abortable at the evidence deadline.
                clock.advance(60)
            finally:
                gate.release.set()
            await done.wait()

    assert gate.exited.is_set() and len(outcomes) == 1
    result = outcomes[0]
    verified(result)
    assert result["evidence_elapsed_seconds"] == 4.0
    assert result["elapsed_seconds"] == 64.0
    assert result["elapsed_seconds"] - result["evidence_elapsed_seconds"] == 60.0
    assert result["observations"][-1]["seconds"] == 4.0
    assert result["dispatch_seconds"] == 3.0
    assert harness.before_count == 8 and harness.after_count == 3
    assert harness.triggers() == 1 and len(harness.exif_calls) == 3
    assert harness.events[-4:] == [
        "sdk:after", "file", "audit:parameters_verified:blocked", "audit:parameters_verified",
    ]
    records = harness.sync_records()
    assert [row["status"] for row in records] == [
        "prepared", "dispatch_intent", "parameters_verified",
    ]
    assert records[-1]["evidence_elapsed_seconds"] == 4.0
    harness.assert_saved()


@pytest.mark.anyio
async def test_cancellation_during_prepared_audit_awaits_worker_and_records_reason(
    harness, written, blocked_audit,
):
    gate = blocked_audit("prepared")
    done = anyio.Event()
    outcomes, errors = [], []
    cancelled = anyio.get_cancelled_exc_class()

    async def synchronize(*, task_status=anyio.TASK_STATUS_IGNORED):
        try:
            with anyio.CancelScope() as scope:
                task_status.started(scope)
                try:
                    outcomes.append(await harness.run())
                except cancelled as exc:
                    errors.append(exc)
                    raise
        finally:
            done.set()

    with anyio.fail_after(5):
        async with anyio.create_task_group() as tasks:
            scope = await tasks.start(synchronize)
            try:
                await gate.entered.wait()
                scope.cancel()
                await anyio.wait_all_tasks_blocked()
                assert not done.is_set() and not gate.exited.is_set()
                assert harness.before_count == 1 and harness.channel_calls == []
            finally:
                gate.release.set()
            await done.wait()

    assert gate.exited.is_set() and not outcomes and len(errors) == 1
    records = harness.sync_records()
    assert [row["status"] for row in records] == ["prepared", "manual_sync_required"]
    manual(records[-1], reason="cancelled")
    assert not records[-1].get("dispatch_attempted", False)
    assert "dispatch_outcome" not in records[-1]
    assert harness.channel_calls == [] and harness.after_count == 0
    harness.assert_saved()
    with harness.writer.locked(written.xmp, blocking=False):
        pass


@pytest.mark.anyio
async def test_postdispatch_cancellation_shields_completion_audit_and_preserves_reason(
    harness, written, blocked_audit, monkeypatch,
):
    gate = blocked_audit("manual_sync_required")
    reading = anyio.Event()
    done = anyio.Event()
    outcomes, errors = [], []
    cancelled = anyio.get_cancelled_exc_class()

    async def observe(action, **kwargs):
        value = await harness.observe(action, **kwargs)
        if harness.dispatched:
            reading.set()
            await anyio.sleep_forever()
        return value

    monkeypatch.setattr(harness.bridge.return_value, "call", AsyncMock(side_effect=observe))

    async def synchronize(*, task_status=anyio.TASK_STATUS_IGNORED):
        token = request_id.set("offline-d4-cancelled")
        try:
            with anyio.CancelScope() as scope:
                task_status.started(scope)
                try:
                    outcomes.append(await harness.run())
                except cancelled as exc:
                    errors.append(exc)
                    raise
        finally:
            request_id.reset(token)
            done.set()

    with anyio.fail_after(5):
        async with anyio.create_task_group() as tasks:
            scope = await tasks.start(synchronize)
            try:
                await reading.wait()
                scope.cancel()
                # This worker can start only if completion audit is shielded from
                # the already-cancelled scope; it must finish before cancellation escapes.
                await gate.entered.wait()
                assert not done.is_set() and not gate.exited.is_set() and not errors
                manual(gate.attempts[-1], reason="cancelled", dispatched=True)
                assert gate.attempts[-1]["dispatch_outcome"] == "dispatched"
                assert harness.triggers() == 1
            finally:
                gate.release.set()
            await done.wait()

    assert gate.exited.is_set() and not outcomes and len(errors) == 1
    records = harness.sync_records()
    assert [row["status"] for row in records] == [
        "prepared", "dispatch_intent", "manual_sync_required",
    ]
    assert all(row["request_id"] == "offline-d4-cancelled" for row in records)
    manual(records[-1], reason="cancelled", dispatched=True)
    assert records[-1]["dispatch_attempted"] is True
    assert records[-1]["dispatch_outcome"] == "dispatched"
    assert records[-1]["evidence_elapsed_seconds"] == 3.5
    assert harness.after_count == 1 and len(harness.exif_calls) == 1
    assert [call[0] for call in harness.channel_calls] == [True, False]
    harness.assert_saved()
    with harness.writer.locked(written.xmp, blocking=False):
        pass


@pytest.mark.anyio
async def test_total_audit_failure_still_returns_manual_and_preserves_file(harness, written,
                                                                        monkeypatch):
    monkeypatch.setattr(harness.writer.audit, "append", Mock(side_effect=OSError("audit down")))
    result = await harness.run()
    manual(result, reason="completion_audit_failed")
    assert harness.channel_calls == []
    harness.assert_saved()


@pytest.mark.anyio
@pytest.mark.parametrize("phase", ["before-work", "exif", "probe", "guard"])
async def test_deadline_includes_prior_writer_work_and_prevents_late_trigger(
    harness, written, clock, phase,
):
    started = clock.now
    if phase == "before-work":
        clock.advance(60)
    elif phase == "exif":
        def evidence(actual, path):
            clock.advance(60)
            return actual
        harness.exif_hook = evidence
    elif phase == "probe":
        def channel(probe):
            if probe:
                clock.advance(60)
            return None
        harness.channel_hook = channel
    else:
        def snapshots(value, observed_phase):
            if observed_phase == "guard":
                clock.advance(60)
            return value
        harness.snapshot_hook = snapshots
    result = await harness.run(started=started)
    manual(result, reason="deadline_exceeded")
    assert result["elapsed_seconds"] >= 60
    assert harness.triggers() == 0
    harness.assert_saved()


@pytest.mark.anyio
async def test_dispatched_reply_at_exact_deadline_preserves_outcome_before_expiry(
    harness, written, clock,
):
    started = clock.now

    def channel(probe):
        if not probe:
            clock.advance(started + 60.0 - clock.now)
        # Keep the harness's real lock assertions and its dispatched side effect.
        return None

    harness.channel_hook = channel
    result = await harness.run(started=started)
    manual(result, reason="deadline_exceeded", dispatched=True)
    assert harness.dispatched and harness.triggers() == 1
    assert result["dispatch_attempted"] is True and result["dispatch_outcome"] == "dispatched"
    assert result["dispatch_seconds"] == 60.0
    assert result["evidence_elapsed_seconds"] == result["elapsed_seconds"] == 60.0
    assert clock.now == started + 60.0
    assert result["sidecar_verified"] is False and "verified_fields" not in result
    assert harness.before_count == 8 and harness.after_count == 0
    assert harness.exif_calls == [written.xmp]
    assert [call[0] for call in harness.channel_calls] == [True, False]
    assert harness.events[harness.events.index("trigger"):] == [
        "trigger", "audit:manual_sync_required",
    ]
    records = harness.sync_records()
    assert [row["status"] for row in records] == [
        "prepared", "dispatch_intent", "manual_sync_required",
    ]
    manual(records[-1], reason="deadline_exceeded", dispatched=True)
    assert records[-1]["dispatch_outcome"] == "dispatched"
    harness.assert_saved()


@pytest.mark.anyio
async def test_single_matching_readback_before_deadline_is_not_verification(
    harness, written, clock,
):
    harness.sync.settings = replace(harness.settings, reread_delay=0)
    result = await harness.run(started=clock.now - 59.25)
    manual(result, reason="deadline_exceeded", dispatched=True)
    assert harness.after_count == 1
    assert result["sidecar_verified"] is True and result["catalog_verified"] is False
    assert harness.triggers() == 1 and result["elapsed_seconds"] == 60
    harness.assert_saved()


@pytest.mark.anyio
@pytest.mark.parametrize("phase", ["probe", "trigger"])
@pytest.mark.parametrize("reply", [{}, [], False, "dispatched", {"ready_to_trigger": 1}])
async def test_unconfirmed_or_malformed_channel_reply_is_manual(harness, written, phase, reply):
    def channel(probe):
        if probe == (phase == "probe"):
            return deepcopy(reply)
        return None

    harness.channel_hook = channel
    result = await harness.run()
    manual(result)
    assert harness.triggers() == (phase == "trigger")
    assert len(harness.channel_calls) == (1 if phase == "probe" else 2)
    harness.assert_saved()


@pytest.mark.anyio
async def test_batch_requires_parameters_from_every_selected_photo(harness):
    harness.add("first")
    second = harness.add("second", suffix=".CR3")

    def snapshots(value, phase):
        if phase == "after":
            value["photos"][1]["settings"].pop("Temperature")
        return value

    harness.snapshot_hook = snapshots
    result = await harness.run()
    manual(result, reason="deadline_exceeded", dispatched=True)
    assert result["mismatches"] == {
        str(second.photo): {"Temperature": {"sidecar": 5500, "catalog": None}},
    }
    assert harness.triggers() == 1
    harness.assert_saved()


@pytest.mark.anyio
async def test_missing_selected_batch_member_blocks_dispatch(harness):
    harness.add("first")
    harness.add("second", suffix=".CR3")

    def snapshots(value, phase):
        value["photos"].pop()
        return value

    harness.snapshot_hook = snapshots
    result = await harness.run()
    manual(result, reason="selection_mismatch")
    assert harness.channel_calls == []
    harness.assert_saved()


@pytest.mark.anyio
@pytest.mark.parametrize("data", [
    b"<broken>", b"<not-xmp/>",
    b"<!DOCTYPE x [<!ENTITY y SYSTEM 'file:///forbidden'>]><x>&y;</x>",
    (HEADER + '<rdf:Description c:Exposure2012="1"><c:Exposure2012>2</c:Exposure2012>'
     '</rdf:Description>' + FOOTER).encode(),
], ids=["malformed", "wrong-root", "external-entity", "duplicate-parameter"])
async def test_invalid_xmp_snapshot_blocks_all_external_evidence(harness, written, data):
    written.xmp.write_bytes(data)
    written.saved = data
    written.write["after_revision"] = revision(data)
    result = await harness.run()
    manual(result)
    harness.exiftool.assert_not_called()
    harness.bridge.assert_not_called()
    assert harness.channel_calls == []
    harness.assert_saved()


@pytest.mark.anyio
async def test_oversized_xmp_snapshot_blocks_all_external_evidence(harness, written):
    harness.sync.settings = replace(harness.settings, max_xmp_bytes=len(written.saved) - 1)
    result = await harness.run()
    manual(result)
    harness.exiftool.assert_not_called()
    harness.bridge.assert_not_called()
    assert harness.channel_calls == []
    harness.assert_saved()


def scope_rejected(harness, result, *, reason="unverifiable_reload_scope", before=1):
    manual(result)
    assert harness.triggers() == 0 and harness.channel_calls == []
    assert harness.before_count == before and harness.after_count == 0
    assert harness.exif_calls == [asset.xmp for asset in harness.assets]
    assert harness.clock.sleeps == []
    assert [row["status"] for row in harness.sync_records()] == ["manual_sync_required"]
    harness.assert_saved()
    assert result["reason"] == reason


@pytest.mark.anyio
async def test_original_rich_fixture_is_rejected_without_dispatch(harness, rich_written):
    assert b'u:keep="unchanged"' in rich_written.saved
    assert b"ToneCurvePV2012" in rich_written.saved
    assert "ToneCurvePV2012" in harness.snapshot()["photos"][0]["settings"]
    scope_rejected(harness, await harness.run())


UNCLASSIFIED_RICH_FIELDS = ["Look", "PointColors", "rich-crs"]
CLASSIFIED_RELOAD_FIELDS = [
    "ToneCurveName2012", "ToneCurvePV2012", "ToneCurvePV2012Red",
    "ToneCurvePV2012Green", "ToneCurvePV2012Blue", "PerspectiveUpright",
    "PerspectiveVertical", "PerspectiveHorizontal", "PerspectiveRotate",
    "PerspectiveAspect", "PerspectiveScale", "PerspectiveX", "PerspectiveY",
]


def synthetic_rich_shape(field):
    """Independent synthetic XML/SDK shapes, never a claimed equivalent mapping."""
    data = SYNTHETIC_RICH_XMP.read_bytes()
    assert b"SYNTHETIC" in data and b"NOT an SDK write" in data
    description = ET.fromstring(data).find(f"{{{RDF}}}RDF/{{{RDF}}}Description")
    assert description is not None
    # SDK-shaped values are hand-authored, NOT computed by converting parsed XMP.
    # In particular {} PointColors must not authorize a sentinel sequence reload.
    sdk = {
        "Look": {
            "Name": "Synthetic look", "Amount": 1, "UUID": "synthetic-look-id",
            "SupportsAmount": False, "SupportsMonochrome": False,
            "SupportsOutputReferred": False, "Copyright": "Synthetic test data",
            "Group": {"x-default": "Synthetic profiles"},
            "Parameters": {
                "Version": "18.4", "ProcessVersion": "15.4", "ConvertToGrayscale": False,
                "CameraProfile": "Synthetic profile", "LookTable": "synthetic-look-table-id",
                "FilterList": {}, "ToneCurveName2012": "",
                "ToneCurvePV2012": [0, 0, 32, 24, 224, 232, 255, 255],
                "ToneCurvePV2012Red": [0, 0, 255, 255],
                "ToneCurvePV2012Green": [0, 0, 255, 255],
                "ToneCurvePV2012Blue": [0, 0, 255, 255],
            },
        },
        "ToneCurveName2012": "Custom",
        "ToneCurvePV2012": [0, 0, 64, 48, 255, 255],
        "ToneCurvePV2012Red": [0, 0, 96, 80, 255, 255],
        "ToneCurvePV2012Green": [0, 0, 128, 136, 255, 255],
        "ToneCurvePV2012Blue": [0, 0, 192, 208, 255, 255],
        "PerspectiveUpright": 0, "PerspectiveVertical": 0, "PerspectiveHorizontal": 0,
        "PerspectiveRotate": 0, "PerspectiveAspect": 0, "PerspectiveScale": 100,
        "PerspectiveX": 0, "PerspectiveY": 0, "PointColors": {},
    }
    keys = set(sdk) | {"ColorVariance"} if field == "rich-crs" else {field}
    attributes = " ".join(f'c:{key}="{value}"' for name, value in description.attrib.items()
                          if (key := name.removeprefix(f"{{{CRS}}}")) in keys)
    children = "".join(ET.tostring(node, encoding="unicode") for node in description
                       if node.tag.removeprefix(f"{{{CRS}}}") in keys)
    return SimpleNamespace(attributes=attributes, children=children,
                           sdk={key: value for key, value in sdk.items() if key in keys})


async def run_synthetic_rich(harness, shape, side, entrypoint):
    written = harness.add(
        params={**PARAMS, "WhiteBalance": "Custom", "ProcessVersion": "15.4"},
        xmp_attributes=shape.attributes if side != "sdk-only" else "",
        xmp_children=shape.children if side != "sdk-only" else "",
        sdk_extra=shape.sdk if side != "xmp-only" else {},
        exif_extra={k: v for k, v in shape.sdk.items()
                    if k in sync_module.NUMERIC or k in (*B_NAMES, "ToneCurveName2012")}
        if side != "sdk-only" else {},
    )
    # The writer may change the authorized scalar, but must preserve all rich XML.
    before_raw = develop_params(parse_xmp(written.original, written.xmp, 16384))["params"]
    after_raw = develop_params(parse_xmp(written.saved, written.xmp, 16384))["params"]
    assert after_raw == {**before_raw, "Exposure2012": "1.25"}
    assert written.write["before"] == {"Exposure2012": "0.0"}
    assert written.write["after"] == {"Exposure2012": "1.25"}
    if entrypoint == "plugin":
        written.before = deepcopy(written.expected)
    snapshot = harness.snapshot()
    if entrypoint == "plugin":
        context = plugin_context(written)
        context["settings"].update(deepcopy(written.sdk_extra))
        assert context["settings"] == snapshot["photos"][0]["settings"]
        result = await harness.sync.sync_plugin(
            str(written.photo), hashlib.md5(written.saved).hexdigest(), expected_context=context,
        )
    else:
        result = await harness.run()
    return SimpleNamespace(written=written, snapshot=snapshot, result=result)


@pytest.mark.anyio
@pytest.mark.parametrize("field", UNCLASSIFIED_RICH_FIELDS)
@pytest.mark.parametrize("side", ["xmp-only", "sdk-only", "both"])
@pytest.mark.parametrize("entrypoint", ["mcp", "plugin"])
async def test_synthetic_lr15_unclassified_rich_shapes_remain_blocked_without_roundtrip_evidence(
    harness, field, side, entrypoint,
):
    run = await run_synthetic_rich(harness, synthetic_rich_shape(field), side, entrypoint)
    scope_rejected(harness, run.result)
    assert harness.snapshot() == run.snapshot, "blocked sync changed the mock catalog"
    assert run.result["sidecar_verified"] is False
    assert not run.result.get("dispatch_attempted", False) and "dispatch_outcome" not in run.result
    assert "verified_fields" not in run.result
    assert run.result["conflict_observed_seconds"] is None
    assert run.result["conflict_cleared_seconds"] is None


@pytest.mark.anyio
@pytest.mark.parametrize("field", CLASSIFIED_RELOAD_FIELDS)
@pytest.mark.parametrize("side", ["xmp-only", "sdk-only", "both"])
@pytest.mark.parametrize("entrypoint", ["mcp", "plugin"])
async def test_synthetic_lr15_classified_reload_fields_verify_only_with_both_sides_equal(
    harness, field, side, entrypoint,
):
    """Classified numeric/rich fields require equal XMP and SDK representations.

    Manual perspective sliders now use NUMERIC validation; curves, their name
    and PerspectiveUpright retain their separate rich-field adapters.
    """
    run = await run_synthetic_rich(harness, synthetic_rich_shape(field), side, entrypoint)
    if side == "both":
        verified(run.result)
        assert harness.triggers() == 1
    else:
        scope_rejected(harness, run.result)
        assert harness.snapshot() == run.snapshot, "blocked sync changed the mock catalog"
    harness.assert_saved()


RICH_SCOPE_POINTS = {
    "ToneCurvePV2012": [(0, 0), (64, 48), (255, 255)],
    "ToneCurvePV2012Red": [(0, 0), (96, 80), (255, 255)],
    "ToneCurvePV2012Green": [(0, 0), (128, 136), (255, 255)],
    "ToneCurvePV2012Blue": [(0, 0), (192, 208), (255, 255)],
}


def scope_document(*names):
    return {"descriptions": [{"about": None, "properties": [
        {"name": f"{{{CRS}}}{name}", "value": "", "form": "attribute"} for name in names]}]}


@pytest.mark.parametrize("name", A_NAMES)
def test_a_each_reload_scalar_is_verifiable_without_broadening_unknowns(name):
    raw, sdk = {name: "+001.0"}, {name: 1}
    reload_scope(raw, scope_document(name), sdk, {})
    reload_scope({name: "2"}, scope_document(name), sdk,
                 {"before": {name: "1"}, "after": {name: "2"}})
    with pytest.raises(SyncFailure, match="catalog_sidecar_conflict_outside_write"):
        reload_scope(raw, scope_document(name), {name: 0}, {})
    for left, right in (({}, sdk), (raw, {})):
        with pytest.raises(SyncFailure, match="unverifiable_reload_scope"):
            reload_scope(left, scope_document(*left), right, {})


SCOPE_NUMERIC_FIELDS = sorted(sync_module.NUMERIC | sync_module.RICH_NUMBERS)
BAD_SCOPE_XMP_NUMBERS = [
    *BAD_NUMERIC_STRINGS, "−1", "＋1", "1\u00a0", "1e１", "1.٢", "1\n0",
    True, False, None, [], {}, (), 1, 1.0, float("nan"), float("inf"), -float("inf"),
]
BAD_SCOPE_SDK_NUMBERS = [
    "1", True, False, None, [], {}, (), float("nan"), float("inf"), -float("inf"),
    pytest.param(10**400, id="overflow-integer"),
]


@pytest.mark.parametrize("name", SCOPE_NUMERIC_FIELDS)
@pytest.mark.parametrize("value", BAD_SCOPE_XMP_NUMBERS)
def test_reload_scope_each_numeric_rejects_malformed_xmp_even_if_equal(name, value):
    # A valid SDK number must not hide a missing XMP grammar check. Also guard
    # equal_value's identical-string fast path with equally malformed inputs.
    for observed in (1, value):
        with pytest.raises(SyncFailure, match="^unverifiable_reload_scope$"):
            reload_scope({name: value}, scope_document(name), {name: observed}, {})


@pytest.mark.parametrize("name", SCOPE_NUMERIC_FIELDS)
@pytest.mark.parametrize("value", BAD_SCOPE_SDK_NUMBERS)
def test_reload_scope_each_numeric_requires_finite_non_bool_sdk_value(name, value):
    with pytest.raises(SyncFailure, match="^unverifiable_reload_scope$"):
        reload_scope({name: "1"}, scope_document(name), {name: value}, {})


@pytest.mark.parametrize("name", SCOPE_NUMERIC_FIELDS)
@pytest.mark.parametrize(("text", "number"), [
    ("+001.0", 1), ("-0.00", 0), (".5", 0.5), ("1.", 1.0), ("-12.5e-1", -1.25),
])
def test_reload_scope_each_numeric_preserves_ascii_decimal_grammar_and_tolerance(
    name, text, number,
):
    reload_scope({name: text}, scope_document(name), {name: number}, {})
    reload_scope({name: text}, scope_document(name), {name: number + 0.0000005}, {})
    with pytest.raises(SyncFailure, match="^catalog_sidecar_conflict_outside_write$"):
        reload_scope({name: text}, scope_document(name), {name: number + 0.000002}, {})


@pytest.mark.parametrize("name", SCOPE_NUMERIC_FIELDS)
@pytest.mark.parametrize("before", [" 1", "１", "1_0", 1, True])
def test_reload_scope_numeric_receipt_cannot_replace_strict_xmp_with_malformed_before(name, before):
    with pytest.raises(SyncFailure, match="^unverifiable_reload_scope$"):
        reload_scope({name: "2"}, scope_document(name), {name: 1},
                     {"before": {name: before}, "after": {name: "2"}})


@pytest.mark.parametrize("name", SCOPE_NUMERIC_FIELDS)
@pytest.mark.parametrize("value", [" 1", "１", "1_0", 1, True, None,
                                   float("nan"), float("inf")])
@pytest.mark.parametrize("side", ["before", "after"])
def test_reload_scope_numeric_receipt_validates_both_sides_before_equality(name, value, side):
    # Equal numeric spellings and unchanged receipts must not skip validation.
    receipt = {"before": {name: "1"}, "after": {name: "1"}}
    receipt[side][name] = value
    with pytest.raises(SyncFailure, match="^unverifiable_reload_scope$"):
        reload_scope({name: "1"}, scope_document(name), {name: 1}, receipt)


@pytest.mark.parametrize("name", SCOPE_NUMERIC_FIELDS)
def test_reload_scope_numeric_receipt_preserves_valid_prewrite_and_unchanged_values(name):
    receipt = {"before": {name: "+001.0"}, "after": {name: "2e0"}}
    reload_scope({name: "2e0"}, scope_document(name), {name: 1}, receipt)
    with pytest.raises(SyncFailure, match="^catalog_sidecar_conflict_outside_write$"):
        reload_scope({name: "2e0"}, scope_document(name), {name: 2}, receipt)
    receipt["after"][name] = "1e0"
    reload_scope({name: "1"}, scope_document(name), {name: 1}, receipt)


@pytest.mark.parametrize("name", (*EXCLUDED_NAMES[2:], "UnknownParameter", "Look",
                                   "PointColors", "ColorVariance"))
@pytest.mark.parametrize("value", ["1", {}, []])
def test_a_new_fields_do_not_admit_other_unknown_or_structured_scope(name, value):
    with pytest.raises(SyncFailure, match="unverifiable_reload_scope"):
        reload_scope({"Dehaze": "1", name: value}, scope_document("Dehaze", name),
                     {"Dehaze": 1, name: value}, {})


@pytest.mark.anyio
@pytest.mark.parametrize("name", A_NAMES)
async def test_a_each_key_independent_sync_evidence_and_no_gui_claim(harness, name):
    asset = harness.add(params={**PARAMS, name: 1})
    result = await harness.run()
    verified(result)
    assert name in result["verified_fields"][str(asset.photo)]
    assert harness.triggers() == 1
    harness.assert_saved()


def b_written(harness, name, *, same_value=False, curves_only=False):
    channels = {key: list(B_LINEAR) for key in B_NAMES}
    asset = harness.add(params={**PARAMS, "ToneCurveName2012": "Linear"},
                        xmp_children=''.join(b_curve_xml(k, v) for k, v in channels.items()))
    scalars = {} if curves_only else {**PARAMS, "Exposure2012": 1.25}
    asset.original = simple_xmp({**scalars, "ToneCurveName2012": "Linear"}, children=''.join(
        b_curve_xml(k, v) for k, v in channels.items()))
    asset.xmp.write_bytes(asset.original)
    target = B_LINEAR if same_value else B_TARGET
    asset.before = {**scalars, **channels, "ToneCurveName2012": "Linear"}
    asset.expected = {**deepcopy(asset.before), name: list(target), "ToneCurveName2012": "Custom"}
    asset.write = harness.writer.patch(str(asset.xmp), {name: target})
    asset.saved = asset.xmp.read_bytes()
    return asset


@pytest.mark.anyio
@pytest.mark.parametrize("name", B_NAMES)
@pytest.mark.parametrize("same_value,curves_only", [(False, False), (True, False), (False, True)])
async def test_b_curve_and_derived_name_receipts_sync_and_restore(
    harness, name, same_value, curves_only,
):
    asset = b_written(harness, name, same_value=same_value, curves_only=curves_only)
    assert set(asset.write["after"]) == {name, "ToneCurveName2012"}
    verified(await harness.run())
    assert harness.triggers() == 1
    harness.assert_saved()
    # A full backup restore must carry flat before/after curve evidence as well.
    old_expected = deepcopy(asset.expected)
    restored = harness.writer.restore(str(asset.xmp), asset.write["backup_path"])
    raw = harness.writer.raw_params(asset.xmp.read_bytes(), asset.xmp)
    doc = parse_xmp(asset.xmp.read_bytes(), asset.xmp, 16384)
    reload_scope(raw, doc, old_expected, restored)


@pytest.mark.anyio
@pytest.mark.parametrize("name", B_NAMES)
@pytest.mark.parametrize("field", ["channel", "name"])
@pytest.mark.parametrize("fault", ["missing", "different", "malformed"])
async def test_b_independent_curve_and_name_mismatch_blocks_dispatch(harness, name, field, fault):
    b_written(harness, name)
    key = name if field == "channel" else "ToneCurveName2012"

    def corrupt(actual, path):
        if fault == "missing":
            actual.pop(key)
        else:
            actual[key] = ([] if field == "channel" else None) if fault == "malformed" else (
                B_LINEAR if field == "channel" else "Linear")
        return actual

    harness.exif_hook = corrupt
    result = await harness.run()
    manual(result, reason="exiftool_mismatch")
    assert harness.before_count == 0 and harness.triggers() == 0
    harness.assert_saved()


@pytest.mark.anyio
@pytest.mark.parametrize("name", B_NAMES)
@pytest.mark.parametrize("field", ["channel", "name"])
@pytest.mark.parametrize("fault", ["missing", "different", "malformed"])
async def test_b_final_sdk_curve_and_name_mismatch_never_verifies(harness, name, field, fault):
    asset = b_written(harness, name)
    key = name if field == "channel" else "ToneCurveName2012"

    def corrupt(value, phase):
        if phase == "after":
            observed = value["photos"][0]["settings"]
            if fault == "missing":
                observed.pop(key)
            else:
                observed[key] = ([] if field == "channel" else None) if fault == "malformed" else (
                    B_LINEAR if field == "channel" else "Linear")
        return value

    harness.snapshot_hook = corrupt
    # End promptly after recording one mismatch instead of simulating sixty seconds of polls.
    harness.channel_hook = lambda probe: ({"ready_to_trigger": False, "reason": "offline-stop"}
                                         if probe and harness.dispatched else None)
    result = await harness.run()
    manual(result, dispatched=True, reason="offline-stop")
    assert key in result["mismatches"][str(asset.photo)]
    assert harness.triggers() == 1 and not result["catalog_verified"]
    harness.assert_saved()


@pytest.mark.parametrize("name", B_NAMES)
@pytest.mark.parametrize("field", ["channel", "name"])
@pytest.mark.parametrize("side", ["xmp", "sdk"])
def test_b_reload_missing_channel_or_name_is_not_defaulted(name, field, side):
    raw, doc, sdk = rich_scope_sides()
    key = name if field == "channel" else "ToneCurveName2012"
    (raw if side == "xmp" else sdk).pop(key)
    with pytest.raises(SyncFailure, match="unverifiable_reload_scope"):
        reload_scope(raw, doc, sdk, {})


@pytest.mark.parametrize("name", B_NAMES)
def test_b_reload_receipt_uses_curve_semantics_and_requires_exact_prewrite_state(name, monkeypatch):
    raw = {name: curve_element(name, list(zip(B_TARGET[::2], B_TARGET[1::2], strict=True))),
           "ToneCurveName2012": "Custom"}
    sdk = {name: B_LINEAR, "ToneCurveName2012": "Linear"}
    receipt = {"before": deepcopy(sdk), "after": {name: B_TARGET, "ToneCurveName2012": "Custom"}}
    comparison = Mock(wraps=sync_module.scope_equal)
    monkeypatch.setattr(sync_module, "scope_equal", comparison)
    reload_scope(raw, scope_document(*raw), sdk, receipt)
    comparison.assert_any_call(name, B_LINEAR, B_TARGET)
    with pytest.raises(SyncFailure, match="catalog_sidecar_conflict_outside_write"):
        reload_scope(raw, scope_document(*raw), receipt["after"], receipt)
    receipt["after"][name] = B_LINEAR
    receipt["before"][name] = B_TARGET
    with pytest.raises(SyncFailure, match="unverifiable_reload_scope"):
        reload_scope(raw, scope_document(*raw), sdk, receipt)


@pytest.mark.parametrize("name", B_NAMES)
@pytest.mark.parametrize("bad", [[0, 0, 255], [[0, 0], [255, 255]],
                                [0, False, 255, 255], [0, "0", 255, 255],
                                [0, float("nan"), 255, 255], [0, 10**400, 255, 255]])
def test_b_shared_d31_sdk_and_comparison_fail_closed_even_for_identical_bad_shapes(name, bad):
    from palantir_mcp import curves

    assert sync_module.CURVES is curves.CURVES
    assert sync_module.scope_equal is curves.scope_equal
    assert not sync_module.scope_equal(name, bad, bad)
    with pytest.raises(SyncFailure, match="unverifiable_reload_scope"):
        sync_module.sdk_curve(bad)
    raw = {name: curve_element(name, [(0, 0), (255, 255)])}
    for position in ("before", "after"):
        receipt = {"before": {name: B_LINEAR}, "after": {name: B_TARGET}}
        receipt[position][name] = bad
        with pytest.raises(SyncFailure, match="unverifiable_reload_scope"):
            reload_scope(raw, scope_document(name), {name: B_LINEAR}, receipt)


@pytest.mark.parametrize("name", B_NAMES)
@pytest.mark.parametrize("case", ["missing-children", "dict-children", "null-children",
                                  "missing-li-children", "li-tail", "seq-tail", "curve-tail",
                                  "wrong-tag", "wrong-namespace", "nontext", "bool-text"])
def test_b_shared_d31_xmp_adapter_rejects_all_unmappable_shapes(name, case):
    node = curve_element(name, [(0, 0), (255, 255)])
    sequence = node["children"][0]
    if case == "missing-children":
        sequence.pop("children")
    elif case == "dict-children":
        sequence["children"] = {}
    elif case == "null-children":
        sequence["children"] = None
    elif case == "missing-li-children":
        sequence["children"][0].pop("children")
    elif case.endswith("tail"):
        target = {"li-tail": sequence["children"][0],
                  "seq-tail": sequence, "curve-tail": node}[case]
        target["tail"] = "unmapped payload"
    elif case == "wrong-tag":
        node["tag"] = f"{{{CRS}}}Unknown"
    elif case == "wrong-namespace":
        sequence["children"][0]["tag"] = "{urn:fake}li"
    else:
        sequence["children"][0]["text"] = 1 if case == "nontext" else False
    with pytest.raises(SyncFailure, match="unverifiable_reload_scope"):
        sync_module.xmp_curve(name, node)
    with pytest.raises(SyncFailure, match="unverifiable_reload_scope"):
        reload_scope({name: node}, scope_document(name), {name: B_LINEAR}, {})


@pytest.mark.parametrize("name", B_NAMES)
def test_b_public_nonempty_curves_and_d31_empty_reload_are_explicitly_separate(name):
    from palantir_mcp import curves

    empty = curve_element(name, [])
    with pytest.raises(curves.CurveError, match="^unverifiable_reload_scope$"):
        curves.sdk_curve([])
    with pytest.raises(curves.CurveError, match="^unverifiable_reload_scope$"):
        curves.xmp_curve(name, empty)
    with pytest.raises(curves.CurveError, match="^unverifiable_reload_scope$"):
        curves.read_curve(name, [])
    assert curves.reload_sdk_curve([]) == []
    assert curves.reload_xmp_curve(name, empty) == []
    assert curves.reload_curve(name, []) == []
    assert sync_module.sdk_curve([]) == []
    assert sync_module.xmp_curve(name, empty) == []
    assert sync_module.scope_equal(name, [], [])
    reload_scope({name: empty}, scope_document(name), {name: []}, {})


@pytest.mark.parametrize("name", B_NAMES)
@pytest.mark.parametrize("delta,equal", [(0.0000005, True), (0.000002, False)])
def test_b_scope_comparison_uses_same_coordinate_tolerance_for_all_channels(name, delta, equal):
    changed = list(B_TARGET)
    changed[3] += delta
    assert sync_module.scope_equal(name, B_TARGET, changed) is equal
    raw = {name: curve_element(name, list(zip(B_TARGET[::2], B_TARGET[1::2], strict=True)))}
    if equal:
        reload_scope(raw, scope_document(name), {name: changed}, {})
    else:
        with pytest.raises(SyncFailure, match="catalog_sidecar_conflict_outside_write"):
            reload_scope(raw, scope_document(name), {name: changed}, {})


@pytest.mark.anyio
@pytest.mark.parametrize("name", B_NAMES)
async def test_b_sync_accepts_subtolerance_independent_and_sdk_curve_readback(harness, name):
    asset = b_written(harness, name)

    def exif(actual, path):
        actual[name][3] += 0.0000003
        return actual

    def sdk(value, phase):
        if phase == "after":
            value["photos"][0]["settings"][name][3] += 0.0000005
        return value

    harness.exif_hook, harness.snapshot_hook = exif, sdk
    result = await harness.run()
    verified(result)
    assert name in result["verified_fields"][str(asset.photo)]
    assert "ToneCurveName2012" in result["verified_fields"][str(asset.photo)]


@pytest.mark.anyio
@pytest.mark.parametrize("name", B_NAMES)
@pytest.mark.parametrize("field", ["channel", "name"])
async def test_b_final_independent_readback_mismatch_fails_even_after_dispatch(
    harness, name, field,
):
    b_written(harness, name)
    key = name if field == "channel" else "ToneCurveName2012"

    def corrupt(actual, path):
        if harness.dispatched:
            actual.pop(key)
        return actual

    harness.exif_hook = corrupt
    result = await harness.run()
    manual(result, reason="exiftool_mismatch", dispatched=True)
    assert harness.triggers() == 1 and not result["catalog_verified"]


@pytest.mark.parametrize("name", B_NAMES)
@pytest.mark.parametrize("values", B_NONEDITABLE_CURVES)
def test_b_reload_mapping_does_not_impose_curve_write_policy(name, values):
    raw = {name: curve_element(name, list(zip(values[::2], values[1::2], strict=True)))}
    reload_scope(raw, scope_document(name), {name: values}, {})


@pytest.mark.anyio
@pytest.mark.parametrize("name", B_NAMES)
async def test_b_restore_malformed_curve_is_byte_recovery_not_sync_authorization(harness, name):
    asset = harness.add(xmp_children=(
        f'<c:{name}><rdf:Bag><rdf:li>0, 0</rdf:li></rdf:Bag></c:{name}>'))
    original = asset.original
    restored = harness.writer.restore(str(asset.xmp), asset.write["backup_path"])
    assert asset.xmp.read_bytes() == original
    assert isinstance(restored["after"][name], dict)
    result = await harness.run([restored])
    manual(result, reason="unverifiable_reload_scope")
    assert harness.channel_calls == [] and harness.triggers() == 0
    assert asset.xmp.read_bytes() == original


def test_b_curve_name_comparison_is_exact_text_not_numeric_tolerance():
    assert not sync_module.scope_equal("ToneCurveName2012", "1", "1.0")
    assert not sync_module.scope_equal("ToneCurveName2012", "1", 1)


def curve_element(name, points):
    return {"tag": f"{{{CRS}}}{name}", "attributes": {}, "text": None, "tail": None,
            "children": [{"tag": f"{{{RDF}}}Seq", "attributes": {}, "text": None, "tail": None,
                          "children": [{"tag": f"{{{RDF}}}li", "attributes": {},
                                        "text": f"{x}, {y}", "tail": None, "children": []}
                                       for x, y in points]}]}


def rich_scope_sides():
    """The full whitelisted rich set on both sides; tests mutate the returned trio."""
    xmp = {"ToneCurveName2012": "Custom",
           "PerspectiveUpright": "0", "PerspectiveVertical": "0",
           "PerspectiveHorizontal": "0", "PerspectiveRotate": "0.0",
           "PerspectiveAspect": "0", "PerspectiveScale": "100",
           "PerspectiveX": "+0.00", "PerspectiveY": "-0.00",
           **{name: curve_element(name, points) for name, points in RICH_SCOPE_POINTS.items()}}
    sdk = {"ToneCurveName2012": "Custom",
           "PerspectiveUpright": 0, "PerspectiveVertical": 0,
           "PerspectiveHorizontal": 0, "PerspectiveRotate": 0,
           "PerspectiveAspect": 0, "PerspectiveScale": 100,
           "PerspectiveX": 0, "PerspectiveY": 0,
           **{name: [n for point in points for n in point]
              for name, points in RICH_SCOPE_POINTS.items()}}
    raw = {"Exposure2012": "1.25", "ProcessVersion": "15.4", "WhiteBalance": "Custom", **xmp}
    return raw, scope_document(*raw), {"Exposure2012": 1.25, "ProcessVersion": "15.4",
                                       "WhiteBalance": "Custom", **sdk}


def test_reload_scope_whitelists_matching_rich_shapes_at_scalar_tolerance():
    raw, document, sdk = rich_scope_sides()
    reload_scope(raw, document, sdk, {})  # Does not raise.
    # The same 1e-6 scalar tolerance applies to curve coordinates and rich numbers.
    raw["PerspectiveScale"] = "100.000000"
    raw["ToneCurvePV2012"] = curve_element("ToneCurvePV2012",
                                           [(0, 0), ("64.000000", "48.0"), (255, 255)])
    reload_scope(raw, document, sdk, {})


def test_reload_scope_rich_field_missing_from_either_side_is_never_defaulted():
    raw, document, sdk = rich_scope_sides()
    del raw["ToneCurvePV2012"]
    with pytest.raises(SyncFailure, match="unverifiable_reload_scope"):
        reload_scope(raw, scope_document(*raw), sdk, {})
    raw, document, sdk = rich_scope_sides()
    del sdk["PerspectiveScale"]
    with pytest.raises(SyncFailure, match="unverifiable_reload_scope"):
        reload_scope(raw, document, sdk, {})


@pytest.mark.parametrize("li_text", ["0", "0, 0, 0", "a, b", "0, 1e999", "＋0, 0", "  "],
                         ids=["arity1", "arity3", "non-numeric", "overflow", "unicode-minus",
                              "blank"])
def test_reload_scope_rejects_malformed_xmp_curve_point_text(li_text):
    raw, document, sdk = rich_scope_sides()
    raw["ToneCurvePV2012"]["children"][0]["children"][0]["text"] = li_text
    with pytest.raises(SyncFailure, match="unverifiable_reload_scope"):
        reload_scope(raw, document, sdk, {})


CURVE_BASE = curve_element("ToneCurvePV2012", [(0, 0)])
SEQ_BASE = {"tag": f"{{{RDF}}}Seq", "attributes": {}, "text": None, "tail": None,
            "children": [{"tag": f"{{{RDF}}}li", "attributes": {}, "text": "0, 0",
                          "tail": None, "children": []}]}


@pytest.mark.parametrize("malformed", [
    "0, 0",
    {**CURVE_BASE, "attributes": {f"{{{RDF}}}parseType": "Resource"}},
    {**CURVE_BASE, "text": "0, 0"},
    {**CURVE_BASE, "children": []},
    {**CURVE_BASE, "children": CURVE_BASE["children"] * 2},
    {**CURVE_BASE, "children": [{**SEQ_BASE, "tag": f"{{{RDF}}}Bag"}]},
    {**CURVE_BASE, "children": [{**SEQ_BASE, "attributes": {f"{{{RDF}}}parseType": "Collection"}}]},
    {**CURVE_BASE, "children": [{**SEQ_BASE, "text": "0, 0"}]},
    {**CURVE_BASE, "children": [{**SEQ_BASE, "children": [
        {**SEQ_BASE["children"][0],
         "attributes": {"{http://www.w3.org/XML/1998/namespace}lang": "en"}}]}]},
    {**CURVE_BASE, "children": [{**SEQ_BASE, "children": [
        {**SEQ_BASE["children"][0],
         "children": [{"tag": "x", "attributes": {}, "text": None, "tail": None,
                       "children": []}]}]}]},
    {**CURVE_BASE, "children": [{**SEQ_BASE, "children": [
        {**SEQ_BASE["children"][0], "text": None}]}]},
], ids=["attribute-form", "parse-type", "curve-text", "no-seq", "two-seqs", "bag", "seq-attr",
        "seq-text", "li-attr", "li-children", "li-null"])
def test_reload_scope_rejects_malformed_xmp_curve_structure(malformed):
    raw, document, sdk = rich_scope_sides()
    raw["ToneCurvePV2012"] = malformed
    with pytest.raises(SyncFailure, match="unverifiable_reload_scope"):
        reload_scope(raw, document, sdk, {})


@pytest.mark.parametrize("name", sorted(sync_module.CURVES))
@pytest.mark.parametrize("level", ["curve", "seq", "li"])
@pytest.mark.parametrize(("key", "replacement"), [
    ("children", None), ("children", False), ("children", 0), ("children", ""),
    ("children", "invalid"), ("children", {}), ("children", ()),
    ("attributes", None), ("attributes", []), ("attributes", {"extra": "content"}),
    ("tag", None), ("tag", f"{{{RDF}}}Bag"),
    ("text", False), ("text", 0), ("text", []), ("text", {}),
    ("tail", False), ("tail", 0), ("tail", []), ("tail", {}),
    ("tail", "nonempty mixed content"), ("tail", "\u00a0"),
    ("unexpected", "content"),
], ids=["null-children", "bool-children", "number-children", "empty-text-children",
        "text-children", "object-children", "tuple-children", "null-attributes",
        "list-attributes", "extra-attribute", "null-tag", "wrong-tag", "bool-text",
        "number-text", "list-text", "object-text", "bool-tail", "number-tail", "list-tail",
        "object-tail", "mixed-tail", "unicode-space-tail", "extra-content"])
def test_reload_scope_rejects_curve_node_contract(name, level, key, replacement):
    curve = curve_element(name, [(0, 0)])
    node = curve if level == "curve" else curve["children"][0]
    if level == "li":
        node = node["children"][0]
    node[key] = replacement
    with pytest.raises(SyncFailure, match="^unverifiable_reload_scope$"):
        sync_module.xmp_curve(name, curve)
    with pytest.raises(SyncFailure, match="^unverifiable_reload_scope$"):
        reload_scope({name: curve}, scope_document(name), {name: [0, 0]}, {})


@pytest.mark.parametrize("name", sorted(sync_module.CURVES))
@pytest.mark.parametrize("level", ["curve", "seq", "li"])
@pytest.mark.parametrize("key", ["children", "attributes", "tag", "text", "tail"])
def test_reload_scope_rejects_missing_curve_node_members(name, level, key):
    curve = curve_element(name, [(0, 0)])
    node = curve if level == "curve" else curve["children"][0]
    if level == "li":
        node = node["children"][0]
    del node[key]
    with pytest.raises(SyncFailure, match="^unverifiable_reload_scope$"):
        sync_module.xmp_curve(name, curve)
    with pytest.raises(SyncFailure, match="^unverifiable_reload_scope$"):
        reload_scope({name: curve}, scope_document(name), {name: [0, 0]}, {})


@pytest.mark.parametrize("name", sorted(sync_module.CURVES))
@pytest.mark.parametrize("level", ["curve", "seq", "li"])
@pytest.mark.parametrize("value", [None, False, 0, "", [], ()])
def test_reload_scope_rejects_non_object_curve_nodes(name, level, value):
    curve = curve_element(name, [(0, 0)])
    if level == "curve":
        curve = value
    elif level == "seq":
        curve["children"][0] = value
    else:
        curve["children"][0]["children"][0] = value
    with pytest.raises(SyncFailure, match="^unverifiable_reload_scope$"):
        sync_module.xmp_curve(name, curve)
    with pytest.raises(SyncFailure, match="^unverifiable_reload_scope$"):
        reload_scope({name: curve}, scope_document(name), {name: [0, 0]}, {})


@pytest.mark.parametrize("name", sorted(sync_module.CURVES))
@pytest.mark.parametrize("points", [[], [(0, 0)], [(0, 0), (255, 255)]],
                         ids=["empty", "one-point", "two-points"])
def test_reload_scope_preserves_curve_empty_arrays_and_xml_whitespace(name, points):
    curve = curve_element(name, points)
    sequence = curve["children"][0]
    for node in (curve, sequence):
        node.update(text=" \t\r\n", tail="\n  ")
    for item in sequence["children"]:
        item.update(text=f" \t{item['text']}\r\n", tail="\n  ")
    numbers = [n for point in points for n in point]
    assert sync_module.xmp_curve(name, curve) == numbers
    assert sync_module.sdk_curve(numbers) == numbers
    reload_scope({name: curve}, scope_document(name), {name: numbers}, {})


@pytest.mark.parametrize("name", sorted(sync_module.CURVES))
def test_reload_scope_preserves_parsed_empty_seq_but_not_an_empty_element(name):
    for content, accepted in (("<rdf:Seq/>", True), ("", False)):
        document = parse_xmp(simple_xmp({}, children=f"<c:{name}>{content}</c:{name}>"),
                             Path("offline.xmp"), 16384)
        raw = develop_params(document)["params"]
        if accepted:
            reload_scope(raw, document, {name: []}, {})
        else:
            with pytest.raises(SyncFailure, match="^unverifiable_reload_scope$"):
                reload_scope(raw, document, {name: []}, {})


@pytest.mark.parametrize("name", sorted(sync_module.CURVES))
@pytest.mark.parametrize(("points", "numbers"), [([], [0, 0]), ([(0, 0)], [])])
def test_reload_scope_empty_curve_never_defaults_the_other_side(name, points, numbers):
    with pytest.raises(SyncFailure, match="^catalog_sidecar_conflict_outside_write$"):
        reload_scope({name: curve_element(name, points)}, scope_document(name), {name: numbers}, {})


@pytest.mark.parametrize("name", sorted(sync_module.CURVES))
@pytest.mark.parametrize("coordinate", [
    "1_000", "１", "١", "−1", "＋1", "NaN", "Inf", "-Infinity", "1e999", "1\u00a0",
])
@pytest.mark.parametrize("axis", [0, 1], ids=["x", "y"])
def test_reload_scope_curve_coordinates_require_finite_ascii_decimals(name, coordinate, axis):
    point = ["0", "0"]
    point[axis] = coordinate
    with pytest.raises(SyncFailure, match="^unverifiable_reload_scope$"):
        reload_scope({name: curve_element(name, [point])}, scope_document(name), {name: [0, 0]}, {})


@pytest.mark.parametrize("name", sorted(sync_module.CURVES))
@pytest.mark.parametrize("slot", ["curve-text", "seq-text", "li-tail", "seq-tail", "curve-tail"])
@pytest.mark.parametrize("content", ["not-whitespace", "\u00a0"], ids=["text", "unicode-space"])
def test_reload_scope_rejects_parsed_curve_mixed_content(name, slot, content):
    slots = dict.fromkeys(["curve-text", "seq-text", "li-tail", "seq-tail", "curve-tail"], "")
    slots[slot] = content
    children = (f"<c:{name}>{slots['curve-text']}<rdf:Seq>{slots['seq-text']}"
                f"<rdf:li>0, 0</rdf:li>{slots['li-tail']}</rdf:Seq>"
                f"{slots['seq-tail']}</c:{name}>{slots['curve-tail']}")
    document = parse_xmp(simple_xmp({}, children=children), Path("offline.xmp"), 16384)
    raw = develop_params(document)["params"]
    with pytest.raises(SyncFailure, match="^unverifiable_reload_scope$"):
        reload_scope(raw, document, {name: [0, 0]}, {})


@pytest.mark.parametrize("name", ["UnknownCurve", "Look", "ToneCurveName2012",
                                  None, True, 0, [], {}, ()])
def test_xmp_curve_adapter_cannot_expand_curve_whitelist(name):
    with pytest.raises(SyncFailure, match="^unverifiable_reload_scope$"):
        sync_module.xmp_curve(name, curve_element(name, [(0, 0)]))


@pytest.mark.parametrize("name", sorted(sync_module.CURVES))
@pytest.mark.parametrize("sdk_value", [
    [[0, 0], [255, 255]], [0, 0, 255], [0, True, 255, 255], [0, "64", 255, 255],
    [0, None, 255, 255], {"points": [0, 0, 255, 255]},
    None, False, "", (), [0, False], [0, float("nan")], [0, float("inf")],
    [0, -float("inf")], [0, 10**400], [0, {}],
], ids=["nested-pairs", "odd-length", "bool", "text", "null", "object", "null-array",
        "bool-array", "text-array", "tuple-array", "false", "nan", "inf", "negative-inf",
        "overflow-integer", "object-point"])
def test_reload_scope_rejects_malformed_sdk_curve_shape(name, sdk_value):
    raw, document, sdk = rich_scope_sides()
    sdk[name] = sdk_value
    with pytest.raises(SyncFailure, match="^unverifiable_reload_scope$"):
        sync_module.sdk_curve(sdk_value)
    with pytest.raises(SyncFailure, match="^unverifiable_reload_scope$"):
        reload_scope(raw, document, sdk, {})


@pytest.mark.parametrize(("field", "xmp_value", "sdk_value"), [
    ("PerspectiveScale", "abc", 100), ("PerspectiveScale", 100, 100),
    ("PerspectiveScale", "100", True), ("PerspectiveScale", "100", None),
    ("PerspectiveScale", "100", "100"), ("ToneCurveName2012", 5, "Custom"),
    ("ToneCurveName2012", "Custom", 5),
], ids=["xmp-text", "xmp-number", "sdk-bool", "sdk-null", "sdk-text",
        "xmp-number-name", "sdk-number-name"])
def test_reload_scope_rejects_unmappable_rich_scalar_representations(field, xmp_value, sdk_value):
    raw, document, sdk = rich_scope_sides()
    raw[field], sdk[field] = xmp_value, sdk_value
    with pytest.raises(SyncFailure, match="unverifiable_reload_scope"):
        reload_scope(raw, document, sdk, {})


@pytest.mark.parametrize("name", sorted(sync_module.RICH_NUMBERS))
@pytest.mark.parametrize("value", BAD_SCOPE_XMP_NUMBERS)
def test_xmp_rich_numeric_adapter_rejects_malformed_values_directly(name, value):
    with pytest.raises(SyncFailure, match="^unverifiable_reload_scope$"):
        sync_module.xmp_rich_scalar(name, value)


@pytest.mark.parametrize("name", sorted(sync_module.RICH_NUMBERS))
@pytest.mark.parametrize("value", BAD_SCOPE_SDK_NUMBERS)
def test_sdk_rich_numeric_adapter_rejects_malformed_values_directly(name, value):
    with pytest.raises(SyncFailure, match="^unverifiable_reload_scope$"):
        sync_module.sdk_rich_scalar(name, value)


@pytest.mark.parametrize("adapter", [sync_module.xmp_rich_scalar, sync_module.sdk_rich_scalar],
                         ids=["xmp", "sdk"])
@pytest.mark.parametrize("name", [
    "", "UnknownParameter", "Look", "PointColors", "ColorVariance", "ToneCurveName",
    "ToneCurveName2012Red", "toneCurveName2012", "Exposure2012", *sorted(sync_module.CURVES),
    None, True, 0, [], {}, (),
])
def test_rich_scalar_adapters_reject_unclassified_names_instead_of_text_fallback(adapter, name):
    with pytest.raises(SyncFailure, match="^unverifiable_reload_scope$"):
        adapter(name, "Custom")


@pytest.mark.parametrize(("xmp_value", "sdk_value", "matches"), [
    ("1", "1.0", False), ("01", "1", False), ("1e0", "1", False),
    ("1", " 1", False), ("0", "-0", False), ("1", "1.0000005", False),
    ("Custom", "custom", False), ("Custom", "Custom ", False),
    ("１", "1", False), ("Custom", "Custom", True), ("1", "1", True),
    ("", "", True), ("NaN", "NaN", True),
])
def test_tone_curve_name_uses_exact_string_equality(xmp_value, sdk_value, matches):
    name = "ToneCurveName2012"
    assert sync_module.scope_equal(name, xmp_value, sdk_value) is matches
    if matches:
        reload_scope({name: xmp_value}, scope_document(name), {name: sdk_value}, {})
    else:
        with pytest.raises(SyncFailure, match="^catalog_sidecar_conflict_outside_write$"):
            reload_scope({name: xmp_value}, scope_document(name), {name: sdk_value}, {})


@pytest.mark.parametrize("value", [None, True, False, 1, 1.0, [], {}, ()])
@pytest.mark.parametrize("side", ["xmp", "sdk"])
def test_tone_curve_name_requires_string_on_each_side(value, side):
    name = "ToneCurveName2012"
    xmp_value, sdk_value = (value, "1") if side == "xmp" else ("1", value)
    assert sync_module.scope_equal(name, value, value) is False
    adapter = sync_module.xmp_rich_scalar if side == "xmp" else sync_module.sdk_rich_scalar
    with pytest.raises(SyncFailure, match="^unverifiable_reload_scope$"):
        adapter(name, value)
    with pytest.raises(SyncFailure, match="^unverifiable_reload_scope$"):
        reload_scope({name: xmp_value}, scope_document(name), {name: sdk_value}, {})


@pytest.mark.parametrize(("before", "after"), [
    ("1", "1.0"), ("01", "1"), ("1e0", "1"), ("0", "-0"),
    ("1", "1.0000005"), ("Custom", "Custom "),
])
@pytest.mark.parametrize("observed_side", ["before", "after"])
def test_tone_curve_name_receipt_uses_exact_prewrite_string(before, after, observed_side):
    name = "ToneCurveName2012"
    receipt = {"before": {name: before}, "after": {name: after}}
    sdk = receipt[observed_side]
    if observed_side == "before":
        reload_scope({name: after}, scope_document(name), sdk, receipt)
    else:
        with pytest.raises(SyncFailure, match="^catalog_sidecar_conflict_outside_write$"):
            reload_scope({name: after}, scope_document(name), sdk, receipt)


@pytest.mark.parametrize("value", [None, True, False, 1, 1.0, [], {}, ()])
@pytest.mark.parametrize("side", ["before", "after"])
def test_tone_curve_name_receipt_requires_strings_before_equality(value, side):
    name = "ToneCurveName2012"
    receipt = {"before": {name: "1"}, "after": {name: "1"}}
    receipt[side][name] = value
    with pytest.raises(SyncFailure, match="^unverifiable_reload_scope$"):
        reload_scope({name: "1"}, scope_document(name), {name: "1"}, receipt)


SENTINEL_SEQ = {"tag": f"{{{RDF}}}Seq", "attributes": {}, "text": None, "tail": None,
                "children": [{"tag": f"{{{RDF}}}li", "attributes": {},
                              "text": ", ".join(["-1.000000"] * 19), "tail": None,
                              "children": []}]}


@pytest.mark.parametrize(("key", "xmp_value", "sdk_value"), [
    ("PointColors", {"tag": f"{{{CRS}}}PointColors", "attributes": {}, "text": None,
                     "tail": None, "children": [SENTINEL_SEQ]}, {}),
    ("ColorVariance", {"tag": f"{{{CRS}}}ColorVariance", "attributes": {}, "text": None,
                       "tail": None, "children": [{**SENTINEL_SEQ, "children": [
                           {**SENTINEL_SEQ["children"][0], "text": "-50.000000"}]}]}, -50.0),
    ("Look", {"tag": f"{{{CRS}}}Look", "attributes": {}, "text": None, "tail": None,
              "children": []}, {"Name": "Synthetic look", "Amount": 1}),
    ("CropTop", "0.1", 0.1),
], ids=["point-colors", "color-variance", "look", "unclassified-scalar"])
def test_reload_scope_keeps_unclassified_rich_fields_conservatively_rejected(
    key, xmp_value, sdk_value,
):
    """Both sides are present with equally intended values; only classification is
    missing, so the conservative rejection must stand (zero protection relaxation)."""
    raw, document, sdk = rich_scope_sides()
    raw[key], sdk[key] = xmp_value, sdk_value
    with pytest.raises(SyncFailure, match="unverifiable_reload_scope"):
        reload_scope(raw, document, sdk, {})


@pytest.mark.parametrize(("field", "sdk_value"), [
    ("ToneCurvePV2012", [0, 0, 64.4, 48, 255, 255]),
    ("PerspectiveScale", 99),
    ("ToneCurveName2012", "Linear"),
], ids=["curve-point", "perspective-number", "curve-name"])
def test_reload_scope_rich_conflicts_block_outside_the_authorized_write(field, sdk_value):
    raw, document, sdk = rich_scope_sides()
    sdk[field] = sdk_value
    with pytest.raises(SyncFailure, match="catalog_sidecar_conflict_outside_write"):
        reload_scope(raw, document, sdk, {})


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["numeric-curve-name", "curve-mixed-tail"])
async def test_rich_contract_failures_block_sync_before_menu(harness, case):
    if case == "numeric-curve-name":
        harness.add(xmp_attributes='c:ToneCurveName2012="1"',
                    sdk_extra={"ToneCurveName2012": "1.0"},
                    exif_extra={"ToneCurveName2012": "1"})
        reason = "catalog_sidecar_conflict_outside_write"
    else:
        harness.add(xmp_children='<c:ToneCurvePV2012><rdf:Seq><rdf:li>0, 0</rdf:li>'
                                 'mixed</rdf:Seq></c:ToneCurvePV2012>',
                    sdk_extra={"ToneCurvePV2012": [0, 0]})
        reason = "unverifiable_reload_scope"
    result = await harness.run()
    scope_rejected(harness, result, reason=reason,
                   before=0 if case == "curve-mixed-tail" else 1)
    assert result["error_type"] == "SyncFailure"
    assert not result.get("dispatch_attempted", False)


@pytest.mark.parametrize("gate", ["unknown", "non-crs", "missing-xmp", "missing-sdk"])
def test_reload_scope_keeps_independent_scope_gates_before_rich_adapters(monkeypatch, gate):
    raw, document, sdk = rich_scope_sides()
    if gate == "unknown":
        raw["UnknownParameter"] = sdk["UnknownParameter"] = "same"
    elif gate == "non-crs":
        document["descriptions"][0]["properties"].append(
            {"name": "{urn:offline}keep", "value": "same", "form": "attribute"})
    elif gate == "missing-xmp":
        del raw["ToneCurveName2012"]
    else:
        del sdk["ToneCurveName2012"]
    for name in ("xmp_curve", "sdk_curve", "xmp_rich_scalar", "sdk_rich_scalar"):
        monkeypatch.setattr(sync_module, name, Mock(side_effect=forbidden))
    with pytest.raises(SyncFailure, match="^unverifiable_reload_scope$"):
        reload_scope(raw, document, sdk, {})


@pytest.mark.anyio
@pytest.mark.parametrize(("attributes", "children"), [
    ('c:CropTop="0.1"', ""),
    ('c:UnknownScalar="1"', ""),
    ('xmlns:u="urn:offline" u:keep="unchanged"', ""),
    ('xmlns:xmp="http://ns.adobe.com/xap/1.0/" xmp:Rating="5"', ""),
    ("", '<c:ToneCurvePV2012><rdf:Seq><rdf:li>0, 0</rdf:li></rdf:Seq></c:ToneCurvePV2012>'),
    ("", '<c:MaskGroupBasedCorrections><rdf:Seq><rdf:li rdf:parseType="Resource">'
         '<c:What>Mask</c:What></rdf:li></rdf:Seq></c:MaskGroupBasedCorrections>'),
    ('xmlns:dc="http://purl.org/dc/elements/1.1/"',
     '<dc:subject><rdf:Bag><rdf:li>unsaved keyword</rdf:li></rdf:Bag></dc:subject>'),
    ('xmlns:lr="http://ns.adobe.com/lightroom/1.0/"',
     '<lr:hierarchicalSubject><rdf:Bag><rdf:li>People|Friend</rdf:li>'
     '</rdf:Bag></lr:hierarchicalSubject>'),
], ids=["crop", "unknown-crs", "non-crs", "rating", "curve", "mask", "keywords", "hierarchy"])
async def test_rich_xmp_scope_cannot_be_authorized_by_scalar_receipt(harness, attributes, children):
    harness.add(xmp_attributes=attributes, xmp_children=children,
                exif_extra={"ToneCurvePV2012": [0, 0]} if "ToneCurvePV2012" in children else {})
    scope_rejected(harness, await harness.run())


@pytest.mark.anyio
@pytest.mark.parametrize(("key", "value"), [
    ("UnknownSetting", 1), ("CropTop", 0.1), ("ToneCurvePV2012", [[0, 0], [255, 255]]),
    ("MaskGroupBasedCorrections", [{"What": "Mask"}]), ("Keywords", ["private keyword"]),
    ("Texture", {"value": 0}), ("Texture", [0]),
], ids=["unknown", "crop", "curve", "mask", "keywords", "known-object", "known-list"])
async def test_unverifiable_sdk_scope_is_rejected_before_menu(harness, written, key, value):
    written.sdk_extra[key] = deepcopy(value)
    scope_rejected(harness, await harness.run())


@pytest.mark.anyio
@pytest.mark.parametrize("missing_from", ["xmp", "sdk"])
async def test_missing_scope_field_is_not_defaulted_or_assumed_safe(harness, written, missing_from):
    if missing_from == "xmp":
        written.expected.pop("Texture")
        written.saved = simple_xmp(written.expected)
        written.xmp.write_bytes(written.saved)
        written.write["after_revision"] = revision(written.saved)
    else:
        written.before.pop("Texture")
    scope_rejected(harness, await harness.run())


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["missing-xmp", "missing-sdk", "mismatch"])
async def test_process_version_must_be_present_and_equal_in_preflight(harness, case):
    params = PARAMS if case == "missing-xmp" else {**PARAMS, "ProcessVersion": "11.0"}
    written = harness.add(params=params)
    if case == "missing-xmp":
        written.before["ProcessVersion"] = "11.0"
    elif case == "missing-sdk":
        written.before.pop("ProcessVersion")
    else:
        written.before["ProcessVersion"] = "10.0"
    # A post-readback non-slider exemption must never authorize a whole-file
    # reload with missing or conflicting processing semantics at preflight.
    reason = ("catalog_sidecar_conflict_outside_write" if case == "mismatch"
              else "unverifiable_reload_scope")
    result = await harness.run()
    scope_rejected(harness, result, reason=reason)
    assert not result.get("dispatch_attempted", False) and "dispatch_outcome" not in result
    assert "ProcessVersion" not in written.write["after"]


@pytest.mark.anyio
@pytest.mark.parametrize("field", ["Contrast2012", "Temperature", "Exposure2012"])
async def test_unapproved_catalog_scalar_difference_blocks_whole_file_reload(
    harness, written, field,
):
    assert written.write["after"] == {"Exposure2012": "1.25"}
    written.before[field] += 1
    # Even the authorized slider must equal its true pre-write baseline, not a new edit.
    scope_rejected(harness, await harness.run(), reason="catalog_sidecar_conflict_outside_write")


@pytest.mark.anyio
@pytest.mark.parametrize("authorization", ["complete", "no-before", "no-after", "empty"])
async def test_minimal_receipt_must_authorize_the_prewrite_catalog_difference(
    harness, written, authorization,
):
    receipt = minimal_receipt(written)
    if authorization == "no-before":
        receipt.pop("before")
    elif authorization == "no-after":
        receipt.pop("after")
    elif authorization == "empty":
        receipt.update(before={}, after={})
    result = await harness.run([receipt])
    if authorization == "complete":
        verified(result)
        assert harness.triggers() == 1
    else:
        scope_rejected(harness, result, reason="catalog_sidecar_conflict_outside_write")
    harness.assert_saved()


@pytest.mark.anyio
async def test_mcp_receipt_does_not_treat_postwrite_sdk_as_prewrite_authorization(harness, written):
    written.before = deepcopy(written.expected)
    scope_rejected(harness, await harness.run(), reason="catalog_sidecar_conflict_outside_write")


@pytest.mark.anyio
@pytest.mark.parametrize("change", ["catalog_id", "photo_id", "settings", "bool-settings"])
async def test_plugin_expected_context_must_match_catalog_photo_and_typed_settings(
    harness, plugin_written, change,
):
    written = plugin_written
    context = plugin_context(written)
    if change in {"catalog_id", "photo_id"}:
        context[change] = "other-identity"
    elif change == "settings":
        context["settings"]["Exposure2012"] -= 0.5
    else:
        context["settings"]["Contrast2012"] = False
    result = await harness.sync.sync_plugin(
        str(written.photo), hashlib.md5(written.saved).hexdigest(), expected_context=context,
    )
    scope_rejected(harness, result, reason="expected_context_changed")


@pytest.mark.anyio
async def test_plugin_matching_context_still_cannot_authorize_unrelated_catalog_edits(
    harness, plugin_written,
):
    written = plugin_written
    written.before["Contrast2012"] = 33
    context = plugin_context(written)
    context["settings"] = deepcopy(written.before)
    result = await harness.sync.sync_plugin(
        str(written.photo), hashlib.md5(written.saved).hexdigest(), expected_context=context,
    )
    scope_rejected(harness, result, reason="catalog_sidecar_conflict_outside_write")


@pytest.mark.anyio
async def test_matching_rich_plugin_context_does_not_bypass_reload_scope(harness, rich_written):
    written = rich_written
    written.before = deepcopy(written.expected)
    context = plugin_context(written)
    context["settings"].update(written.sdk_extra)
    result = await harness.sync.sync_plugin(
        str(written.photo), hashlib.md5(written.saved).hexdigest(), expected_context=context,
    )
    scope_rejected(harness, result)


@pytest.mark.anyio
@pytest.mark.parametrize("invalid", [
    "omitted", "null", "empty", "missing-id", "nontext-id", "control-id",
    "extra-key", "settings-list", "settings-nonfinite", "nontext-setting-key",
])
async def test_plugin_old_or_invalid_context_is_rejected_before_file_access(
    harness, written, monkeypatch, invalid,
):
    context = plugin_context(written)
    kwargs = {"expected_context": context}
    if invalid == "omitted":
        kwargs = {}
    elif invalid == "null":
        kwargs["expected_context"] = None
    elif invalid == "empty":
        kwargs["expected_context"] = {}
    elif invalid == "missing-id":
        context.pop("photo_id")
    elif invalid == "nontext-id":
        context["photo_id"] = 42
    elif invalid == "control-id":
        context["catalog_id"] = "invalid\nidentity"
    elif invalid == "extra-key":
        context["instance_id"] = "caller-must-not-extend-schema"
    elif invalid == "settings-list":
        context["settings"] = []
    elif invalid == "settings-nonfinite":
        context["settings"]["Exposure2012"] = float("nan")
    else:
        context["settings"][1] = 0
    inspect = Mock(side_effect=forbidden)
    monkeypatch.setattr(harness.sync.catalog, "photo", inspect)
    with pytest.raises(HttpFailure, match="invalid_request"):
        await harness.sync.sync_plugin(str(written.photo), hashlib.md5(written.saved).hexdigest(),
                                       **kwargs)
    inspect.assert_not_called()
    harness.bridge.assert_not_called()
    harness.exiftool.assert_not_called()
    assert harness.channel_calls == [] and harness.sync_records() == []
    harness.assert_saved()


@pytest.mark.anyio
async def test_plugin_started_includes_time_already_spent_before_notification(
    harness, plugin_written, clock,
):
    written = plugin_written
    started = clock.now
    clock.advance(60)
    result = await harness.sync.sync_plugin(
        str(written.photo), hashlib.md5(written.saved).hexdigest(),
        expected_context=plugin_context(written), started=started,
    )
    manual(result, reason="deadline_exceeded")
    assert result["elapsed_seconds"] == 60
    harness.bridge.assert_not_called()
    harness.exiftool.assert_not_called()
    assert harness.channel_calls == []
    harness.assert_saved()


@pytest.mark.anyio
@pytest.mark.parametrize("change", [
    "catalog", "photo", "instance", "primary", "selection", "settings", "bool", "mask",
])
async def test_sdk_drift_during_final_probe_is_rechecked_before_success(harness, change):
    first = harness.add("first")
    second = harness.add("second", suffix=".CR3")
    stale = False

    def channel(probe):
        nonlocal stale
        if probe and harness.after_count == 2:
            stale = True
        return None

    def snapshots(value, phase):
        if not stale:
            return value
        assert phase == "after" and harness.after_count == 3
        if change == "catalog":
            for photo in value["photos"]:
                photo["catalog_id"] = "new-catalog"
        elif change == "photo":
            value["photos"][1]["photo_id"] = "new-photo"
        elif change == "instance":
            value["instance_id"] = "new-instance"
        elif change == "primary":
            value["primary_photo_id"] = second.photo_id
        elif change == "selection":
            value["photos"].pop()
        elif change == "settings":
            value["photos"][0]["settings"]["Exposure2012"] += 1
        elif change == "bool":
            value["photos"][0]["settings"]["Contrast2012"] = False
        else:
            value["photos"][0]["settings"]["MaskGroupBasedCorrections"] = [{"What": "Mask"}]
        return value

    harness.channel_hook = channel
    harness.snapshot_hook = snapshots
    result = await harness.run()
    reason = ("catalog_changed_after_readback" if change in {"settings", "bool", "mask"}
              else "selection_mismatch" if change == "selection" else "selection_changed")
    manual(result, reason=reason, dispatched=True)
    assert stale and harness.after_count == 3
    assert harness.triggers() == 1 and result["dispatch_outcome"] == "dispatched"
    assert [row["status"] for row in harness.sync_records()] == [
        "prepared", "dispatch_intent", "manual_sync_required",
    ]
    assert harness.exif_calls == [first.xmp, second.xmp] * 3
    harness.assert_saved()


@pytest.mark.parametrize(("before", "after", "equal"), [
    (0, 0.0, True), (False, 0, False), (True, 1, False), ("1", 1, False),
    ({"nested": [0, {"v": 1}]}, {"nested": [False, {"v": 1}]}, False),
    ({"a": 0, "b": [1]}, {"b": [1.0], "a": 0.0}, True),
])
def test_catalog_state_equality_preserves_json_types(before, after, equal):
    assert (state_key(before) == state_key(after)) is equal


@pytest.fixture
def queued_work(harness, monkeypatch):
    """Queue the real work closure, never replace its deadline/cancellation guards."""
    runner = anyio.to_thread.run_sync

    def install(phase):
        limiter = anyio.CapacityLimiter(1)
        gate = SimpleNamespace(queued=anyio.Event(), executed=0, limiter=limiter, armed=True)

        async def run_sync(fn, *args, **kwargs):
            # Intent now precedes the final file worker; intercept only the next
            # worker AFTER that file guard, which is the actual trigger channel.
            at_phase = phase == "initial" or harness.events[-2:] == ["sdk:guard", "file"]
            if not gate.armed or not at_phase:
                return await runner(fn, *args, **kwargs)
            gate.armed = False
            gate.queued.set()

            def execute():
                gate.executed += 1
                return fn(*args)

            return await runner(execute, limiter=limiter, **kwargs)

        gate.runner = AsyncMock(side_effect=run_sync)
        # Local facade only; the test task and other modules keep the actual runner.
        monkeypatch.setattr(sync_module.anyio, "to_thread", SimpleNamespace(run_sync=gate.runner))
        return gate

    return install


@pytest.mark.anyio
@pytest.mark.parametrize("phase", ["initial", "trigger"])
async def test_thread_pool_queue_consumes_deadline_before_worker_side_effect(
    harness, written, clock, queued_work, phase,
):
    gate = queued_work(phase)
    borrower = object()
    gate.limiter.acquire_on_behalf_of_nowait(borrower)
    outcomes = []
    done = anyio.Event()

    async def synchronize():
        try:
            outcomes.append(await harness.run())
        finally:
            done.set()

    with anyio.fail_after(5):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(synchronize)
            try:
                await gate.queued.wait()
                await anyio.wait_all_tasks_blocked()
                assert gate.limiter.statistics().tasks_waiting == 1
                assert not done.is_set() and gate.executed == 0
                assert harness.triggers() == 0
                clock.advance(60)
            finally:
                gate.limiter.release_on_behalf_of(borrower)
            await done.wait()

    assert gate.executed == 1, "test must execute the queued closure after its deadline"
    assert len(outcomes) == 1
    manual(outcomes[0], reason="deadline_exceeded")
    assert harness.triggers() == 0
    if phase == "initial":
        assert harness.channel_calls == []
        harness.bridge.assert_not_called()
        harness.exiftool.assert_not_called()
    else:
        assert [call[0] for call in harness.channel_calls] == [True]
        assert outcomes[0]["dispatch_outcome"] == "unknown"
    harness.assert_saved()
    with harness.writer.locked(written.xmp, blocking=False):
        pass


@pytest.mark.anyio
async def test_channel_relative_budget_is_recomputed_after_thread_queue(
    harness, written, clock, queued_work,
):
    gate = queued_work("trigger")
    borrower = object()
    gate.limiter.acquire_on_behalf_of_nowait(borrower)
    outcomes = []

    async def synchronize():
        outcomes.append(await harness.run())

    with anyio.fail_after(5):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(synchronize)
            try:
                await gate.queued.wait()
                await anyio.wait_all_tasks_blocked()
                assert gate.limiter.statistics().tasks_waiting == 1
                assert clock.now == 103.0
                clock.advance(54)  # Only three seconds of the whole-operation budget remain.
            finally:
                gate.limiter.release_on_behalf_of(borrower)

    assert gate.executed == 1
    verified(outcomes[0])
    assert harness.channel_calls[1] == (False, 3.0, 157.0)
    assert outcomes[0]["dispatch_seconds"] == 57.0
    assert outcomes[0]["elapsed_seconds"] == 58.0
    assert harness.after_count == 3 and harness.triggers() == 1
    harness.assert_saved()


@pytest.mark.anyio
@pytest.mark.parametrize("phase", ["initial", "trigger"])
async def test_cancellation_while_waiting_for_thread_pool_never_dispatches(
    harness, written, queued_work, phase,
):
    gate = queued_work(phase)
    borrower = object()
    gate.limiter.acquire_on_behalf_of_nowait(borrower)
    cancelled = anyio.get_cancelled_exc_class()
    outcomes, errors = [], []
    done = anyio.Event()

    async def synchronize(*, task_status=anyio.TASK_STATUS_IGNORED):
        try:
            with anyio.CancelScope() as scope:
                task_status.started(scope)
                try:
                    outcomes.append(await harness.run())
                except cancelled as exc:
                    errors.append(exc)
                    raise
        finally:
            done.set()

    with anyio.fail_after(5):
        async with anyio.create_task_group() as tasks:
            scope = await tasks.start(synchronize)
            try:
                await gate.queued.wait()
                await anyio.wait_all_tasks_blocked()
                assert gate.limiter.statistics().tasks_waiting == 1 and gate.executed == 0
                scope.cancel()
                await done.wait()
                assert gate.executed == 0, "cancelled queued work must not enter its worker"
            finally:
                gate.limiter.release_on_behalf_of(borrower)

    assert not outcomes and len(errors) == 1
    assert harness.triggers() == 0 and harness.after_count == 0
    assert [call[0] for call in harness.channel_calls] == ([] if phase == "initial" else [True])
    records = harness.sync_records()
    assert records[-1]["status"] == "manual_sync_required"
    assert records[-1]["catalog_verified"] is False and records[-1]["completed"] is False
    assert records[-1]["reason"] == "cancelled"
    assert records[-1]["dispatched"] is False
    if phase == "trigger":
        assert records[-1]["dispatch_attempted"] is True
        assert records[-1]["dispatch_outcome"] == "unknown"
    harness.assert_saved()
    with harness.writer.locked(written.xmp, blocking=False):
        pass


@pytest.mark.anyio
async def test_cancelled_started_thread_checks_cancellation_before_trigger(
    harness, written, monkeypatch,
):
    runner = anyio.to_thread.run_sync
    entered = anyio.Event()
    release = Event()
    exited = Event()
    intercepted = False
    outcomes, errors = [], []
    cancelled = anyio.get_cancelled_exc_class()
    done = anyio.Event()
    checkpoint = Mock(wraps=sync_module.reread.checkpoint)
    monkeypatch.setattr(sync_module.reread, "checkpoint", checkpoint)

    async def run_sync(fn, *args, **kwargs):
        nonlocal intercepted
        # The trigger is queued after BOTH the durable intent and final file guard.
        if intercepted or harness.events[-2:] != ["sdk:guard", "file"]:
            return await runner(fn, *args, **kwargs)
        intercepted = True

        def worker():
            anyio.from_thread.run_sync(entered.set)
            try:
                assert release.wait(5), "test did not release the already-started worker"
                return fn(*args)  # Real work.execute must call the real cancellation checkpoint.
            finally:
                exited.set()

        return await runner(worker, **kwargs)

    monkeypatch.setattr(sync_module.anyio, "to_thread", SimpleNamespace(run_sync=run_sync))

    async def synchronize(*, task_status=anyio.TASK_STATUS_IGNORED):
        try:
            with anyio.CancelScope() as scope:
                task_status.started(scope)
                try:
                    outcomes.append(await harness.run())
                except cancelled as exc:
                    errors.append(exc)
                    raise
        finally:
            done.set()

    with anyio.fail_after(5):
        async with anyio.create_task_group() as tasks:
            scope = await tasks.start(synchronize)
            try:
                await entered.wait()
                before = checkpoint.call_count
                scope.cancel()
                await anyio.wait_all_tasks_blocked()
                assert not done.is_set(), "sync abandoned the active worker before it exited"
                assert not exited.is_set() and harness.triggers() == 0
            finally:
                release.set()
                with anyio.CancelScope(shield=True):
                    assert await runner(exited.wait, 5), "active worker did not terminate"
            await done.wait()

    assert intercepted and exited.is_set()
    assert checkpoint.call_count == before + 1
    assert not outcomes and len(errors) == 1
    assert [call[0] for call in harness.channel_calls] == [True]
    assert harness.triggers() == 0 and harness.after_count == 0
    record = harness.sync_records()[-1]
    assert record["status"] == "manual_sync_required" and record["reason"] == "cancelled"
    assert record["dispatch_attempted"] is True and record["dispatch_outcome"] == "unknown"
    assert record["dispatched"] is False
    harness.assert_saved()
    with harness.writer.locked(written.xmp, blocking=False):
        pass
