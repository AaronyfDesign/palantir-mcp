"""Offline reread tests: temporary photo stubs only, never a real host dispatch.

Rereader calls are mocked at run_channel; channel-unit tests call the original
function only behind mocked subprocess.run and a fail-closed Popen guard.
"""

import fcntl
import hashlib
import json
import os
import re
import subprocess
from dataclasses import replace
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import Mock
from xml.etree.ElementTree import ParseError

import anyio
import pytest
from defusedxml.common import DefusedXmlException
from test_xmp import FOOTER, HEADER, document

import palantir_mcp.reread as reread_module
from palantir_mcp.audit import AuditLog, request_id
from palantir_mcp.catalog import Catalog
from palantir_mcp.reread import APPLESCRIPT, LightroomRereader, run_channel
from palantir_mcp.settings import Level
from palantir_mcp.writes import XmpWriter

READY = {
    "status": "ready", "syntax_valid": True, "frontmost": True,
    "menu_enabled": True, "develop_settings_present": True, "modal_open": False,
    "menu_path": "照片 > 修改照片设置 > 从磁盘读取设置", "ready_to_trigger": True,
}
DISPATCHED = {"status": "dispatched", "syntax_valid": True}


def _forbidden(*args, **kwargs):
    pytest.fail("Offline reread tests must not invoke an unmocked channel or external process")


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    channel = Mock(side_effect=_forbidden)
    process = Mock(side_effect=_forbidden)
    monkeypatch.setattr(reread_module, "run_channel", channel)
    monkeypatch.setattr(subprocess, "run", process)
    guards = []
    for name in ("Popen", "call", "check_call", "check_output"):
        guard = Mock(side_effect=_forbidden)
        monkeypatch.setattr(subprocess, name, guard)
        guards.append(guard)
    system = Mock(side_effect=_forbidden)
    monkeypatch.setattr(os, "system", system)
    yield SimpleNamespace(channel=channel, process=process)
    for guard in [*guards, system]:
        guard.assert_not_called()


def _make_rereader(settings):
    return LightroomRereader(Catalog(settings), XmpWriter(settings, AuditLog(settings.log_dir)))


@pytest.fixture
def rereader(settings, tmp_path):
    root = tmp_path / "photos"
    root.mkdir()
    config = replace(settings, level=Level.PATCH, allow_roots=(root,), timeout_seconds=0.75,
                     exiftool=str(tmp_path / "must-not-run-exiftool"))
    return _make_rereader(config)


@pytest.fixture
def pair(rereader):
    root = rereader.settings.allow_roots[0]
    photo = root / "sample.NEF"
    photo.write_bytes(b"offline photo stub; not a real RAW file")
    sidecar = document(root, '<rdf:Description rdf:about="" c:Exposure2012="0.00" '
                       'c:ProcessVersion="11.0" c:Tint="10"/>')
    return photo, sidecar


def _records(rereader):
    return [json.loads(line) for path in sorted(rereader.settings.log_dir.glob("*.jsonl"))
            for line in path.read_text().splitlines()]


def _state(*paths):
    result = {}
    for path in paths:
        info = path.stat()
        result[path] = (path.read_bytes(), info.st_ino, info.st_mtime_ns,
                        info.st_size, info.st_mode, info.st_nlink)
    return result


def _assert_lock_released(rereader, sidecar):
    with (rereader.writer.storage(sidecar) / "write.lock").open("r+b") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


@pytest.mark.parametrize(("level", "empty_roots", "dry_run", "message"), [
    (Level.READ, False, True, "patch/full"),
    (Level.READ, False, False, "patch/full"),
    (Level.PATCH, True, True, "显式 --allow-root"),
    (Level.FULL, True, False, "显式 --allow-root"),
])
def test_permissions_fail_before_catalog_or_channel(
    rereader, pair, offline, monkeypatch, level, empty_roots, dry_run, message,
):
    config = replace(rereader.settings, level=level,
                     allow_roots=() if empty_roots else rereader.settings.allow_roots)
    candidate = _make_rereader(config)
    inspect = Mock(side_effect=_forbidden)
    monkeypatch.setattr(candidate.catalog, "photo", inspect)
    with pytest.raises(ValueError, match=message):
        candidate.reread(str(pair[0]), dry_run=dry_run,
                         confirmed_selected_path=None if dry_run else str(pair[0]))
    inspect.assert_not_called()
    offline.channel.assert_not_called()
    assert _records(candidate) == []
    assert not candidate.writer.storage(pair[1]).parent.exists()


@pytest.mark.parametrize("dry_run", [None, 0, 1, "false", [], {}])
def test_dry_run_requires_a_plain_boolean(rereader, pair, offline, dry_run):
    with pytest.raises(ValueError, match="dry_run.*布尔"):
        rereader.reread(str(pair[0]), dry_run=dry_run)
    offline.channel.assert_not_called()
    assert not rereader.writer.storage(pair[1]).parent.exists()


@pytest.mark.parametrize("dry_run", [True, False])
def test_confirmation_must_be_absent_for_dry_run_and_present_for_actual(
    rereader, pair, offline, dry_run,
):
    with pytest.raises(ValueError, match="dry-run 不接受|实际重读需要人工确认"):
        rereader.reread(str(pair[0]), dry_run=dry_run,
                       confirmed_selected_path=str(pair[0]) if dry_run else None)
    offline.channel.assert_not_called()
    assert _records(rereader) == []
    assert not rereader.writer.storage(pair[1]).parent.exists()


@pytest.mark.parametrize("escape", ["prefix-sibling", "dot-dot", "symlink"])
def test_photo_root_escape_is_rejected(rereader, tmp_path, offline, escape):
    outside = tmp_path / "photos-not-allowed"
    outside.mkdir()
    photo = outside / "outside.NEF"
    photo.write_bytes(b"outside photo stub")
    root = rereader.settings.allow_roots[0]
    path = photo
    if escape == "dot-dot":
        path = root / ".." / outside.name / photo.name
    elif escape == "symlink":
        path = root / "escape.NEF"
        path.symlink_to(photo)
    with pytest.raises(ValueError, match="allow-root.*范围"):
        rereader.reread(str(path))
    offline.channel.assert_not_called()
    assert not list(tmp_path.rglob(".palantir-backups"))


@pytest.mark.parametrize("confirmation", [
    "different-photo", "outside-root", "relative", "empty", "non-raw",
])
def test_actual_confirmation_must_identify_the_same_allowed_raw(
    rereader, pair, tmp_path, offline, confirmation,
):
    photo, sidecar = pair
    if confirmation in ("different-photo", "outside-root", "non-raw"):
        root = tmp_path if confirmation == "outside-root" else photo.parent
        other = root / ("other.JPG" if confirmation == "non-raw" else "other.NEF")
        other.write_bytes(photo.read_bytes())  # Equal bytes do not establish file identity.
        selected = str(other)
    else:
        selected = photo.name if confirmation == "relative" else ""
    before = _state(*pair)
    with pytest.raises(ValueError, match="不一致|范围|绝对|有效|文件类型"):
        rereader.reread(str(photo), dry_run=False, confirmed_selected_path=selected)
    offline.channel.assert_not_called()
    assert _state(*pair) == before
    assert not rereader.writer.storage(sidecar).parent.exists()
    assert _records(rereader) == []


@pytest.mark.parametrize("suffix", [".JPG", ".jpeg", ".DNG", ".tif", ".TIFF", ".xmp"])
def test_non_raw_formats_are_rejected_before_any_probe(rereader, offline, suffix):
    photo = rereader.settings.allow_roots[0] / ("unsupported" + suffix)
    photo.write_bytes(b"not a supported reread original")
    with pytest.raises(ValueError, match="仅支持 NEF/CR3|文件类型"):
        rereader.reread(str(photo))
    offline.channel.assert_not_called()
    assert _records(rereader) == []


def test_default_dry_run_is_probe_only_without_writer_storage(
    rereader, pair, offline, monkeypatch,
):
    photo, sidecar = pair
    before = _state(*pair)
    offline.channel.side_effect = None
    offline.channel.return_value = dict(READY)
    for name in ("locked", "raw_params", "backup", "commit"):
        monkeypatch.setattr(rereader.writer, name, Mock(side_effect=_forbidden))
    monkeypatch.setattr(reread_module, "read_snapshot", Mock(side_effect=_forbidden))

    result = rereader.reread(str(photo))

    offline.channel.assert_called_once_with(True, rereader.settings.timeout_seconds)
    offline.process.assert_not_called()
    assert result["dry_run"] is True and result["ready_to_trigger"] is True
    assert result["path"] == str(photo) and result["sidecar"]["path"] == str(sidecar)
    assert result["channel"] == "applescript"
    assert result["selection_verified"] is False and result["completed"] is False
    assert "sidecar_revision" not in result
    assert "path 未与宿主绑定" in result["warning"] and "弹窗需人工处理" in result["warning"]
    assert _state(*pair) == before
    assert not rereader.writer.storage(sidecar).parent.exists()
    events = _records(rereader)
    assert len(events) == 1
    assert events[0]["event"] == "catalog/reread" and events[0]["action"] == "reread"
    assert events[0]["status"] == "dry_run"  # Audit phase must not be replaced by "ready".


def test_missing_sidecar_disables_dry_readiness_and_blocks_actual(rereader, pair, offline):
    photo, sidecar = pair
    sidecar.unlink()
    before = _state(photo)
    offline.channel.side_effect = None
    offline.channel.return_value = dict(READY)
    result = rereader.reread(str(photo))
    assert result["status"] == "ready" and result["ready_to_trigger"] is False
    assert result["sidecar"]["exists"] is False
    offline.channel.assert_called_once_with(True, rereader.settings.timeout_seconds)
    offline.channel.reset_mock()
    with pytest.raises(ValueError, match="已有 XMP 边车"):
        rereader.reread(str(photo), dry_run=False, confirmed_selected_path=str(photo))
    offline.channel.assert_not_called()
    assert not sidecar.exists()
    assert not rereader.writer.storage(sidecar).parent.exists()
    assert _state(photo) == before
    assert [row["status"] for row in _records(rereader)] == ["dry_run"]


@pytest.mark.parametrize("channel_result", [
    {**READY, "ready_to_trigger": False, "frontmost": False},
    {"status": "blocked", "reason": "not_running", "syntax_valid": True},
])
def test_dry_run_does_not_promote_channel_failures(rereader, pair, offline, channel_result):
    offline.channel.side_effect = None
    offline.channel.return_value = channel_result
    result = rereader.reread(str(pair[0]))
    assert result["status"] == channel_result["status"]
    assert result["ready_to_trigger"] is False and result["completed"] is False
    offline.channel.assert_called_once_with(True, rereader.settings.timeout_seconds)
    assert not rereader.writer.storage(pair[1]).parent.exists()


@pytest.mark.parametrize("data", [
    b"<broken>",
    b"<!DOCTYPE foo [<!ENTITY secret SYSTEM 'file:///must-not-read'>]><foo>&secret;</foo>",
    b"<not-xmp/>",
    (HEADER + '<rdf:Description c:Tint="1"><c:Tint>2</c:Tint></rdf:Description>'
     + FOOTER).encode(),
], ids=["malformed", "external-entity", "not-xmp", "ambiguous-crs"])
def test_actual_rejects_unsafe_xml_before_prepared_or_channel(rereader, pair, offline, data):
    photo, sidecar = pair
    sidecar.write_bytes(data)
    before = _state(*pair)
    with pytest.raises((ValueError, ParseError, DefusedXmlException)):
        rereader.reread(str(photo), dry_run=False, confirmed_selected_path=str(photo))
    offline.channel.assert_not_called()
    assert _records(rereader) == []
    assert _state(*pair) == before
    assert not list(rereader.writer.storage(sidecar).glob("*.bak"))
    _assert_lock_released(rereader, sidecar)


def test_actual_enforces_bounded_snapshot_size(rereader, pair, offline):
    photo, sidecar = pair
    limited = _make_rereader(replace(rereader.settings,
                                    max_xmp_bytes=sidecar.stat().st_size - 1))
    before = _state(*pair)
    with pytest.raises(ValueError, match="文件大小"):
        limited.reread(str(photo), dry_run=False, confirmed_selected_path=str(photo))
    offline.channel.assert_not_called()
    assert _records(limited) == []
    assert _state(*pair) == before


@pytest.mark.parametrize("confirm_alias", [False, True], ids=["same-path", "hardlink-alias"])
def test_hardlinked_original_is_rejected_even_with_samefile_confirmation(
    rereader, pair, offline, monkeypatch, confirm_alias,
):
    photo, sidecar = pair
    alias = photo.with_name("different-selection.NEF")
    alias.hardlink_to(photo)
    alias_sidecar = alias.with_suffix(".xmp")
    alias_sidecar.write_bytes(sidecar.read_bytes().replace(b'c:Tint="10"', b'c:Tint="20"'))
    selected = alias if confirm_alias else photo
    assert selected.samefile(photo) and photo.stat().st_nlink == 2
    before = _state(*pair, alias, alias_sidecar)
    locked = Mock(side_effect=_forbidden)
    monkeypatch.setattr(rereader.writer, "locked", locked)

    with pytest.raises(ValueError, match="原片不可为硬链接"):
        rereader.reread(str(photo), dry_run=False, confirmed_selected_path=str(selected))

    locked.assert_not_called()
    offline.channel.assert_not_called()
    offline.process.assert_not_called()
    assert _records(rereader) == []
    assert _state(*pair, alias, alias_sidecar) == before
    assert not rereader.writer.storage(sidecar).parent.exists()


def test_busy_writer_lock_rejects_reread_before_the_holder_releases_it(
    rereader, pair, offline, monkeypatch,
):
    photo, sidecar = pair
    before = _state(*pair)
    finished = Event()
    errors = []
    snapshot = Mock(side_effect=_forbidden)
    monkeypatch.setattr(reread_module, "read_snapshot", snapshot)

    def invoke():
        try:
            rereader.reread(str(photo), dry_run=False, confirmed_selected_path=str(photo))
        except BaseException as exc:
            errors.append(exc)
        finally:
            finished.set()

    worker = Thread(target=invoke, name="offline-reread-lock-contender", daemon=True)
    try:
        with rereader.writer.locked(sidecar):
            locked = Mock(wraps=rereader.writer.locked)
            monkeypatch.setattr(rereader.writer, "locked", locked)
            worker.start()
            # Assert completion with the real lock still held, not an elapsed-time guess.
            # A regression is bounded: release the holder before joining the contender.
            rejected_while_locked = finished.wait(2)
    finally:
        if worker.ident is not None:
            worker.join(5)

    assert not worker.is_alive(), "reread contender did not terminate after lock release"
    assert rejected_while_locked, "reread queued behind the existing writer lock"
    assert len(errors) == 1 and isinstance(errors[0], BlockingIOError)
    locked.assert_called_once_with(sidecar, blocking=False)
    snapshot.assert_not_called()
    offline.channel.assert_not_called()
    offline.process.assert_not_called()
    assert _records(rereader) == []
    assert _state(*pair) == before
    assert {item.name for item in rereader.writer.storage(sidecar).iterdir()} == {"write.lock"}
    _assert_lock_released(rereader, sidecar)


@pytest.mark.parametrize("link_type", ["hardlink", "symlink"])
def test_linked_sidecars_are_rejected_before_lock_or_channel(
    rereader, pair, offline, monkeypatch, link_type,
):
    photo, sidecar = pair
    alias = sidecar.with_name("alias.xmp")
    if link_type == "hardlink":
        alias.hardlink_to(sidecar)
    else:
        sidecar.rename(alias)
        sidecar.symlink_to(alias)
    before = _state(*pair, alias)
    locked = Mock(side_effect=_forbidden)
    monkeypatch.setattr(rereader.writer, "locked", locked)
    with pytest.raises(ValueError, match="硬链接|符号链接边车"):
        rereader.reread(str(photo), dry_run=False, confirmed_selected_path=str(photo))
    locked.assert_not_called()
    offline.channel.assert_not_called()
    assert _state(*pair, alias) == before
    assert not rereader.writer.storage(sidecar).parent.exists()
    assert _records(rereader) == []


def test_backup_tree_cannot_be_used_as_an_actual_target(rereader, pair, offline):
    photo, sidecar = pair
    backup_root = photo.parent / ".PaLaNtIr-BaCkUpS"
    backup_root.mkdir()
    photo = photo.rename(backup_root / photo.name)
    sidecar = sidecar.rename(backup_root / sidecar.name)
    before = _state(photo, sidecar)
    with pytest.raises(ValueError, match="备份存储"):
        rereader.reread(str(photo), dry_run=False, confirmed_selected_path=str(photo))
    offline.channel.assert_not_called()
    assert _state(photo, sidecar) == before
    assert _records(rereader) == []
    assert not rereader.writer.storage(sidecar).parent.exists()


def test_unsafe_backup_lock_directory_blocks_dispatch(rereader, pair, offline, tmp_path):
    photo, sidecar = pair
    protected = tmp_path / "protected"
    protected.mkdir()
    rereader.writer.storage(sidecar).parent.symlink_to(protected, target_is_directory=True)
    before = _state(*pair)
    with pytest.raises(ValueError, match="备份目录"):
        rereader.reread(str(photo), dry_run=False, confirmed_selected_path=str(photo))
    offline.channel.assert_not_called()
    assert list(protected.iterdir()) == []
    assert _state(*pair) == before
    assert _records(rereader) == []


@pytest.mark.parametrize(("level", "suffix", "confirm_alias"), [
    (Level.PATCH, ".NEF", False), (Level.FULL, ".cR3", True),
])
def test_mock_actual_reuses_writer_lock_snapshot_xml_and_revision_without_edits(
    rereader, pair, offline, monkeypatch, level, suffix, confirm_alias,
):
    rereader = _make_rereader(replace(rereader.settings, level=level))
    photo, sidecar = pair
    # Quotes, shell syntax and Unicode remain path data, never channel arguments.
    photo = photo.rename(photo.with_name('写真 "quoted"; $(open Lightroom)' + suffix))
    sidecar = sidecar.rename(photo.with_suffix(".xMp"))
    selected = photo
    if confirm_alias:
        selected = photo.with_name("selected-alias.CR3")
        selected.symlink_to(photo)
    before = _state(photo, sidecar)
    original = sidecar.read_bytes()
    expected_revision = hashlib.sha256(original).hexdigest()
    calls = Mock()
    for name in ("locked", "raw_params"):
        spy = Mock(wraps=getattr(rereader.writer, name))
        monkeypatch.setattr(rereader.writer, name, spy)
        calls.attach_mock(spy, name)
    for name in ("read_snapshot", "revision"):
        spy = Mock(wraps=getattr(reread_module, name))
        monkeypatch.setattr(reread_module, name, spy)
        calls.attach_mock(spy, name)
    audit = Mock(wraps=rereader.writer.audit.append)
    monkeypatch.setattr(rereader.writer.audit, "append", audit)
    calls.attach_mock(audit, "audit")
    calls.attach_mock(offline.channel, "channel")
    for name in ("backup", "commit", "patch", "restore"):
        monkeypatch.setattr(rereader.writer, name, Mock(side_effect=_forbidden))

    def dispatch(dry_run, timeout):
        assert dry_run is False and timeout == rereader.settings.timeout_seconds
        assert [row["status"] for row in _records(rereader)] == ["prepared"]
        assert _records(rereader)[0]["sidecar_revision"] == expected_revision
        # A separate descriptor must observe the real writer's lock during dispatch.
        with (rereader.writer.storage(sidecar) / "write.lock").open("r+b") as stream:
            with pytest.raises(BlockingIOError):
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert _state(photo, sidecar) == before
        return dict(DISPATCHED)

    offline.channel.side_effect = dispatch
    token = request_id.set("offline-reread-request")
    try:
        result = rereader.reread(str(photo), dry_run=False, confirmed_selected_path=str(selected))
    finally:
        request_id.reset(token)

    assert [call[0] for call in calls.mock_calls] == [
        "locked", "read_snapshot", "raw_params", "revision", "audit", "channel", "audit",
    ]
    calls.locked.assert_called_once_with(sidecar, blocking=False)
    calls.read_snapshot.assert_called_once_with(sidecar, rereader.settings.max_xmp_bytes)
    calls.raw_params.assert_called_once_with(original, sidecar)
    calls.revision.assert_called_once_with(original)
    offline.channel.assert_called_once_with(False, rereader.settings.timeout_seconds)
    offline.process.assert_not_called()
    assert result["status"] == "dispatched" and result["dry_run"] is False
    assert result["sidecar_revision"] == expected_revision
    assert result["selection_verified"] is False and result["completed"] is False
    assert result["path"] == str(photo) and result["sidecar"]["path"] == str(sidecar)
    assert _state(photo, sidecar) == before
    assert {path.name for path in rereader.writer.storage(sidecar).iterdir()} == {"write.lock"}
    assert not list(photo.parent.rglob(".palantir-*.tmp"))
    events = _records(rereader)
    assert [row["status"] for row in events] == ["prepared", "dispatched"]
    for event in events:
        assert event["event"] == "catalog/reread" and event["action"] == "reread"
        assert event["request_id"] == "offline-reread-request" and event["level"] == level.value
        assert event["sidecar_revision"] == expected_revision
        assert event["selection_verified"] is False and event["completed"] is False
    _assert_lock_released(rereader, sidecar)


@pytest.mark.parametrize("failure_phase", ["prepared", "dispatched"])
def test_audit_failure_blocks_before_dispatch_and_reports_uncertainty_after(
    rereader, pair, offline, monkeypatch, failure_phase,
):
    photo, sidecar = pair
    before = _state(*pair)
    original_append = rereader.writer.audit.append

    def append(event):
        if event["status"] == failure_phase:
            raise OSError("injected audit failure")
        original_append(event)

    audit = Mock(side_effect=append)
    monkeypatch.setattr(rereader.writer.audit, "append", audit)
    offline.channel.side_effect = None
    offline.channel.return_value = dict(DISPATCHED)
    error_type = OSError if failure_phase == "prepared" else RuntimeError
    message = "injected audit failure" if failure_phase == "prepared" else "可能已发送.*勿盲目重试"
    with pytest.raises(error_type, match=message) as error:
        rereader.reread(str(photo), dry_run=False, confirmed_selected_path=str(photo))
    if failure_phase == "prepared":
        offline.channel.assert_not_called()
        assert _records(rereader) == []
        assert audit.call_count == 1
    else:
        offline.channel.assert_called_once_with(False, rereader.settings.timeout_seconds)
        assert isinstance(error.value.__cause__, OSError)
        assert [row["status"] for row in _records(rereader)] == ["prepared"]
        assert audit.call_count == 2
    assert _state(*pair) == before
    assert not list(rereader.writer.storage(sidecar).glob("*.bak"))
    _assert_lock_released(rereader, sidecar)


@pytest.mark.parametrize(("status", "reason"), [
    ("blocked", "not_frontmost"), ("unknown_outcome", "osascript_failed_or_timed_out"),
])
def test_actual_non_success_is_audited_and_never_retried(rereader, pair, offline, status, reason):
    photo, sidecar = pair
    before = _state(*pair)
    offline.channel.side_effect = None
    offline.channel.return_value = {"status": status, "reason": reason, "syntax_valid": True}
    with pytest.raises(RuntimeError, match=f"reread {status}: {reason}.*勿自动重试"):
        rereader.reread(str(photo), dry_run=False, confirmed_selected_path=str(photo))
    offline.channel.assert_called_once_with(False, rereader.settings.timeout_seconds)
    events = _records(rereader)
    assert [row["status"] for row in events] == ["prepared", status]
    assert events[-1]["reason"] == reason and events[-1]["completed"] is False
    assert _state(*pair) == before
    _assert_lock_released(rereader, sidecar)


def test_channel_compile_failure_records_not_dispatched(rereader, pair, offline):
    photo, sidecar = pair
    before = _state(*pair)
    failure = RuntimeError("AppleScript 编译失败；未执行宿主操作")
    offline.channel.side_effect = failure
    with pytest.raises(RuntimeError, match="编译失败；未执行宿主操作") as error:
        rereader.reread(str(photo), dry_run=False, confirmed_selected_path=str(photo))
    assert error.value is failure
    offline.channel.assert_called_once_with(False, rereader.settings.timeout_seconds)
    events = _records(rereader)
    assert [row["status"] for row in events] == ["prepared", "not_dispatched"]
    assert events[-1]["error_type"] == "RuntimeError"
    assert events[-1]["sidecar_revision"] == events[0]["sidecar_revision"]
    assert events[-1]["completed"] is False
    assert _state(*pair) == before
    _assert_lock_released(rereader, sidecar)


@pytest.fixture
def channel_runner(offline, monkeypatch):
    # Replace this module's sys reference, not pytest's process-wide platform.
    monkeypatch.setattr(reread_module, "sys", SimpleNamespace(platform="darwin"))
    # Parser tests must not depend on scheduler delays; deadline tests advance this clock.
    monkeypatch.setattr(reread_module, "monotonic", Mock(return_value=100.0))

    def invoke(stdout="", *, dry_run=True, compile_error=None, execute_error=None):
        offline.process.side_effect = [
            compile_error or subprocess.CompletedProcess(["mock-compiler"], 0, "", ""),
            execute_error or subprocess.CompletedProcess(["mock-script"], 0, stdout, ""),
        ]
        return run_channel(dry_run, 0.125)

    return invoke


@pytest.mark.parametrize("dry_run", [True, False])
def test_channel_requires_macos_without_spawning(offline, monkeypatch, dry_run):
    monkeypatch.setattr(reread_module, "sys", SimpleNamespace(platform="linux"))
    assert run_channel(dry_run, 0.125) == {
        "status": "blocked", "reason": "macos_required", "syntax_valid": False,
    }
    offline.process.assert_not_called()


@pytest.mark.parametrize("dry_run", [True, False])
def test_channel_compiles_only_fixed_source_and_passes_one_literal_mode(
    channel_runner, offline, dry_run,
):
    stdout = "ready\ttrue\ttrue\ttrue\tfalse\tPhoto > Read Metadata from File\n"
    result = channel_runner(stdout if dry_run else "dispatched\n", dry_run=dry_run)
    assert result["status"] == ("ready" if dry_run else "dispatched")
    assert offline.process.call_count == 2
    compile_call, execute_call = offline.process.call_args_list
    argv = compile_call.args[0]
    compiled = Path(argv[2])
    assert argv == ["/usr/bin/osacompile", "-o", str(compiled), "-"]
    assert compiled.name == "reread.scpt"
    assert compiled.parent.name.startswith("palantir-reread-")
    assert compile_call.kwargs == {
        "input": APPLESCRIPT, "text": True, "capture_output": True, "check": True,
        "timeout": 0.125,
    }
    assert execute_call.args == (["/usr/bin/osascript", str(compiled),
                                  "probe" if dry_run else "trigger"],)
    remaining = execute_call.kwargs["timeout"]
    assert 0 < remaining <= 0.125
    assert execute_call.kwargs == {
        "capture_output": True, "text": True, "check": True, "timeout": remaining,
    }
    assert not compiled.parent.exists()  # Temporary source artifacts are cleaned up.
    offline.channel.assert_not_called()


@pytest.mark.parametrize(("front", "enabled", "group", "modal", "ready"), [
    (True, True, True, False, True),
    (False, True, True, False, False),
    (True, False, True, False, False),
    (True, True, False, False, True),
    (True, True, True, True, False),
])
def test_probe_parses_flags_without_assuming_a_develop_group(
    channel_runner, front, enabled, group, modal, ready,
):
    path = "照片 > 修改照片设置 > 从磁盘读取设置"
    flags = [str(flag).lower() for flag in (front, enabled, group, modal)]
    output = "\t".join(["ready", *flags, path]) + "\n"
    assert channel_runner(output) == {
        "status": "ready", "syntax_valid": True, "frontmost": front,
        "menu_enabled": enabled, "develop_settings_present": group, "modal_open": modal,
        "menu_path": path, "ready_to_trigger": ready,
    }


@pytest.mark.parametrize(("reason", "dry_run"), [
    ("not_running", True), ("ambiguous_process", False),
    ("accessibility_unavailable", True), ("menu_unavailable", False),
    ("ambiguous_menu", True), ("not_frontmost", False),
    ("modal_open", False), ("menu_disabled", False), ("probe_failed", True),
])
def test_known_channel_refusals_remain_blocked(channel_runner, reason, dry_run):
    assert channel_runner(reason + "\n", dry_run=dry_run) == {
        "status": "blocked", "reason": reason, "syntax_valid": True,
    }


@pytest.mark.parametrize(("stdout", "dry_run"), [
    ("", True), ("", False), ("dispatched", True),
    ("unknown_outcome", False), ("surprise", True),
    ("dispatched\textra", False), ("dispatched\nnot_running", False),
    ("not_running\textra", True), ("not_running\textra", False),
    ("ready\ttrue\ttrue\ttrue\tfalse\tPhoto", False),
    ("ready\ttrue\ttrue\tfalse\tPhoto", True),
    ("ready\ttrue\ttrue\ttrue\tfalse\tPhoto\textra", True),
    ("ready\tTRUE\ttrue\ttrue\tfalse\tPhoto", True),
    ("ready\ttrue\t1\ttrue\tfalse\tPhoto", True),
    ("ready\ttrue\ttrue\tyes\tfalse\tPhoto", True),
    ("ready\ttrue\ttrue\ttrue\t0\tPhoto", True),
    ("ready\ttrue\ttrue\ttrue\tfalse\t", True),
])
def test_unconfirmed_or_malformed_output_never_claims_success(channel_runner, stdout, dry_run):
    assert channel_runner(stdout, dry_run=dry_run) == {
        "status": "blocked" if dry_run else "unknown_outcome",
        "reason": "unconfirmed_channel_result", "syntax_valid": True,
    }


def _process_error(kind):
    if kind == "timeout":
        # Partial stdout must not override a timeout's uncertainty.
        return subprocess.TimeoutExpired("mock-command", 0.125, output="dispatched\n")
    if kind == "exit":
        return subprocess.CalledProcessError(1, "mock-command", output="dispatched\n")
    return OSError("injected process unavailable")


@pytest.mark.parametrize("kind", ["timeout", "exit", "os-error"])
def test_compile_failure_stops_before_script_execution(channel_runner, offline, kind):
    failure = _process_error(kind)
    with pytest.raises(RuntimeError, match="编译失败；未执行宿主操作") as error:
        channel_runner(dry_run=False, compile_error=failure)
    assert error.value.__cause__ is failure
    assert offline.process.call_count == 1
    compile_call = offline.process.call_args
    assert compile_call.args[0][0] == "/usr/bin/osacompile"
    assert compile_call.kwargs["timeout"] == 0.125
    assert not Path(compile_call.args[0][2]).parent.exists()


@pytest.mark.parametrize(("kind", "dry_run"), [
    ("timeout", True), ("timeout", False), ("exit", True), ("os-error", False),
])
def test_script_failure_is_blocked_for_probe_but_unknown_for_actual(
    channel_runner, offline, kind, dry_run,
):
    assert channel_runner(dry_run=dry_run, execute_error=_process_error(kind)) == {
        "status": "blocked" if dry_run else "unknown_outcome",
        "reason": "osascript_failed_or_timed_out", "syntax_valid": True,
    }
    assert offline.process.call_count == 2  # Neither timeout nor failure causes a retry.
    compile_call, execute_call = offline.process.call_args_list
    assert execute_call.args[0][-1] == ("probe" if dry_run else "trigger")
    assert 0 < execute_call.kwargs["timeout"] <= 0.125
    assert not Path(compile_call.args[0][2]).parent.exists()


def test_channel_uses_only_the_deadline_remainder_for_script(
    channel_runner, offline, monkeypatch,
):
    clock = Mock(side_effect=[100.0, 100.03125])
    monkeypatch.setattr(reread_module, "monotonic", clock)
    assert channel_runner("dispatched", dry_run=False) == DISPATCHED
    compile_call, execute_call = offline.process.call_args_list
    assert compile_call.kwargs["timeout"] == 0.125
    assert execute_call.kwargs["timeout"] == 0.09375
    assert clock.call_count == 2


@pytest.mark.parametrize(("dry_run", "elapsed"), [(True, 0.125), (False, 0.25)],
                         ids=["probe-exact-deadline", "actual-over-deadline"])
def test_compile_exhausted_deadline_never_executes_script(
    channel_runner, offline, monkeypatch, dry_run, elapsed,
):
    monkeypatch.setattr(reread_module, "monotonic", Mock(side_effect=[100.0, 100.0 + elapsed]))
    assert channel_runner(dry_run=dry_run) == {
        "status": "blocked", "reason": "deadline_before_dispatch", "syntax_valid": True,
    }
    offline.process.assert_called_once()
    compile_call = offline.process.call_args
    assert compile_call.args[0][0] == "/usr/bin/osacompile"
    assert compile_call.kwargs["input"] == APPLESCRIPT
    assert compile_call.kwargs["timeout"] == 0.125
    assert not Path(compile_call.args[0][2]).parent.exists()


def test_actual_deadline_exhaustion_records_known_blocked_terminal(
    rereader, pair, offline, monkeypatch,
):
    photo, sidecar = pair
    before = _state(*pair)
    monkeypatch.setattr(reread_module, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(reread_module, "monotonic", Mock(
        side_effect=[100.0, 100.0 + rereader.settings.timeout_seconds],
    ))
    offline.channel.side_effect = run_channel  # Real Python channel, mocked subprocess only.
    offline.process.side_effect = None
    offline.process.return_value = subprocess.CompletedProcess(["mock-compiler"], 0, "", "")

    with pytest.raises(RuntimeError, match="reread blocked: deadline_before_dispatch"):
        rereader.reread(str(photo), dry_run=False, confirmed_selected_path=str(photo))

    offline.channel.assert_called_once_with(False, rereader.settings.timeout_seconds)
    offline.process.assert_called_once()
    assert offline.process.call_args.args[0][0] == "/usr/bin/osacompile"
    events = _records(rereader)
    assert [row["status"] for row in events] == ["prepared", "blocked"]
    assert events[-1]["reason"] == "deadline_before_dispatch"
    assert events[-1]["completed"] is False
    assert _state(*pair) == before
    _assert_lock_released(rereader, sidecar)


def test_checkpoint_ignores_only_missing_anyio_context(monkeypatch):
    check = Mock(side_effect=anyio.NoEventLoopError)
    monkeypatch.setattr(reread_module.from_thread, "check_cancelled", check)
    assert reread_module.checkpoint() is None
    unexpected = RuntimeError("injected checkpoint failure")
    check.side_effect = unexpected
    with pytest.raises(RuntimeError, match="injected checkpoint failure") as error:
        reread_module.checkpoint()
    assert error.value is unexpected
    assert check.call_count == 2


@pytest.mark.anyio
async def test_cancelled_anyio_worker_stops_after_compile_and_records_terminal(
    rereader, pair, offline, monkeypatch,
):
    photo, sidecar = pair
    before = _state(*pair)
    compile_started = anyio.Event()
    caller_finished = anyio.Event()
    release_compile = Event()
    worker_finished = Event()
    outcomes = []
    timeline = []
    monkeypatch.setattr(reread_module, "sys", SimpleNamespace(platform="darwin"))
    # Cancellation, not wall-clock budget exhaustion, must prevent this dispatch.
    monkeypatch.setattr(reread_module, "monotonic", Mock(return_value=100.0))
    offline.channel.side_effect = run_channel
    original_checkpoint = reread_module.checkpoint

    def checkpoint():
        timeline.append("checkpoint")
        original_checkpoint()

    monkeypatch.setattr(reread_module, "checkpoint", checkpoint)

    def compile_only(argv, **kwargs):
        assert argv[0] == "/usr/bin/osacompile", "cancelled worker reached script execution"
        assert kwargs["input"] == APPLESCRIPT
        assert kwargs["timeout"] == rereader.settings.timeout_seconds
        timeline.append("compile-start")
        anyio.from_thread.run_sync(compile_started.set)
        assert release_compile.wait(5), "test did not release the mock compiler"
        timeline.append("compile-return")
        return subprocess.CompletedProcess(argv, 0, "", "")

    offline.process.side_effect = compile_only

    def invoke():
        try:
            rereader.reread(str(photo), dry_run=False, confirmed_selected_path=str(photo))
        except BaseException as exc:
            outcomes.append(exc)
            timeline.append("cancelled")
            raise
        finally:
            worker_finished.set()

    async def worker(*, task_status=anyio.TASK_STATUS_IGNORED):
        try:
            with anyio.CancelScope() as scope:
                task_status.started(scope)
                await anyio.to_thread.run_sync(invoke, abandon_on_cancel=True)
        finally:
            caller_finished.set()

    with anyio.fail_after(5):
        async with anyio.create_task_group() as group:
            scope = await group.start(worker)
            try:
                await compile_started.wait()
                assert [row["status"] for row in _records(rereader)] == ["prepared"]
                scope.cancel()
                await caller_finished.wait()
                # The awaiting task is gone, but the compiler's worker remains blocked.
                assert not worker_finished.is_set()
            finally:
                release_compile.set()
                # Join even on assertion failure so monkeypatches cannot disappear early.
                with anyio.CancelScope(shield=True):
                    finished = await anyio.to_thread.run_sync(worker_finished.wait, 5)
                assert finished, "cancelled worker did not terminate after mock compile"

    assert len(outcomes) == 1 and isinstance(outcomes[0], anyio.get_cancelled_exc_class())
    assert timeline[-3:] == ["compile-return", "checkpoint", "cancelled"]
    offline.channel.assert_called_once_with(False, rereader.settings.timeout_seconds)
    offline.process.assert_called_once()
    assert not Path(offline.process.call_args.args[0][2]).parent.exists()
    events = _records(rereader)
    assert [row["status"] for row in events] == ["prepared", "not_dispatched"]
    assert events[-1]["error_type"] == type(outcomes[0]).__name__
    assert events[-1]["sidecar_revision"] == events[0]["sidecar_revision"]
    assert events[-1]["completed"] is False and events[-1]["selection_verified"] is False
    assert _state(*pair) == before
    assert {item.name for item in rereader.writer.storage(sidecar).iterdir()} == {"write.lock"}
    _assert_lock_released(rereader, sidecar)


def test_terminal_audit_failure_preserves_original_pre_dispatch_exception(
    rereader, pair, offline, monkeypatch,
):
    photo, sidecar = pair
    before = _state(*pair)
    original_append = rereader.writer.audit.append
    failure = RuntimeError("injected compile failure")
    offline.channel.side_effect = failure

    def append(event):
        if event["status"] == "not_dispatched":
            raise OSError("injected terminal audit failure")
        original_append(event)

    audit = Mock(side_effect=append)
    monkeypatch.setattr(rereader.writer.audit, "append", audit)
    with pytest.raises(RuntimeError, match="injected compile failure") as error:
        rereader.reread(str(photo), dry_run=False, confirmed_selected_path=str(photo))
    assert error.value is failure
    assert [call.args[0]["status"] for call in audit.call_args_list] == [
        "prepared", "not_dispatched",
    ]
    assert [row["status"] for row in _records(rereader)] == ["prepared"]
    offline.channel.assert_called_once_with(False, rereader.settings.timeout_seconds)
    assert _state(*pair) == before
    _assert_lock_released(rereader, sidecar)


def test_fixed_script_validates_argv_and_returns_from_probe_before_click():
    source = APPLESCRIPT
    argv_count = source.index('if (count of argv) is not 1 then error')
    argv_mode = source.index('if operation is not "probe" and operation is not "trigger"')
    lookup = source.index('tell application "System Events"')
    probe = source.index('if operation is "probe" then')
    probe_end = source.index("end if", probe)
    click = source.index("click targetItem")
    assert argv_count < argv_mode < lookup < probe < probe_end < click
    assert 'return "ready"' in source[probe:probe_end]
    assert re.findall(r"item\s+\d+\s+of\s+argv", source) == ["item 1 of argv"]
    assert len(re.findall(r"\bargv\b", source)) == 3
    for guard in (
        'if (count of lrProcesses) is 0 then return "not_running"',
        'if (count of lrProcesses) is not 1 then return "ambiguous_process"',
        'if UI elements enabled is false then return "accessibility_unavailable"',
        'if (count of foundItems) is 0 then return "menu_unavailable"',
        'if (count of foundItems) is not 1 then return "ambiguous_menu"',
        'if not isFront or not frontmost then return "not_frontmost"',
        'if modalOpen then return "modal_open"',
        'if not menuEnabled then return "menu_disabled"',
    ):
        assert source.index(guard) < click
    assert source.index("set attempted to true") < click < source.index('return "dispatched"')
    assert 'if attempted then return "unknown_outcome"' in source[click:]
    assert 'bundle identifier is "com.adobe.LightroomClassicCC7"' in source
    assert "count of sheets of w" in source and 'attribute "AXModal"' in source


def test_fixed_script_cannot_launch_activate_select_or_confirm_dialogs():
    source = APPLESCRIPT
    assert re.findall(r'tell application\s+"([^"]+)"', source) == ["System Events"]
    assert re.findall(r"^\s*click\s+(.+)$", source, flags=re.MULTILINE) == ["targetItem"]
    assert not re.search(
        r"\b(?:activate|launch|start|keystroke|select)\b|\bkey\s+code\b|"
        r"\bset\s+frontmost\b|\bto\s+(?:true|yes)\b.*\bfrontmost\b|"
        r"\bdo\s+shell\s+script\b|\brun\s+script\b|\bopen\s+(?:file|location)\b|"
        r"\b(?:click|press)\s+button\b|\bperform\s+action\b|\bconfirm\b|\bPOSIX\s+file\b",
        source, flags=re.IGNORECASE,
    )
    for name in (
        "修改照片设置", "修改照片", "Develop", "照片", "Photo", "元数据", "Metadata",
        "Develop Settings", "从磁盘读取设置", "从文件中读取元数据", "Read Metadata from File",
    ):
        assert f'"{name}"' in source
