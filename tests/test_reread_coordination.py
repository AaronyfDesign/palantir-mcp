"""Real filesystem/flock/process coordination, with every host command forbidden."""

import fcntl
import multiprocessing
import os
import stat
import subprocess
from contextlib import contextmanager
from contextvars import Context, copy_context
from dataclasses import replace
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import Mock

import anyio
import pytest
from test_xmp import FOOTER, HEADER

from palantir_mcp import reread, sidecar_sync
from palantir_mcp.audit import AuditLog
from palantir_mcp.settings import Level
from palantir_mcp.writes import XmpWriter, revision

READY = "ready\ttrue\ttrue\ttrue\tfalse\tMetadata > Read Metadata from File"


def forbidden(*args, **kwargs):
    raise AssertionError("coordination tests must never execute a host command")


def guard_host(monkeypatch):
    for name in ("run", "Popen", "call", "check_call", "check_output"):
        monkeypatch.setattr(subprocess, name, forbidden)
    for name in ("system", "posix_spawn", "posix_spawnp"):
        monkeypatch.setattr(os, name, forbidden)
    monkeypatch.setattr(sidecar_sync, "BridgeClient", forbidden)
    monkeypatch.setattr(sidecar_sync, "ExifTool", forbidden)
    monkeypatch.setattr(reread, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(sidecar_sync, "sys", SimpleNamespace(platform="darwin"))


def completed(argv, **kwargs):
    output = READY if argv[-1] == "probe" else "dispatched"
    return subprocess.CompletedProcess(argv, 0, output, "")


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    guard_host(monkeypatch)
    root = tmp_path.resolve() / "system-tmp"
    root.mkdir(mode=0o700)
    monkeypatch.setattr(reread, "_LOCK_ROOT", root)
    directory = root / f"palantir-reread-{os.getuid()}"
    process = Mock(side_effect=forbidden)
    monkeypatch.setattr(subprocess, "run", process)
    yield SimpleNamespace(root=root, directory=directory, file=directory / "menu.lock",
                          process=process)
    assert not reread._LIVE_LEASES, "lease descriptor leaked"
    assert reread._OWNER.get() is None and reread._WORKER.get() is None
    assert not sidecar_sync._SERIAL.locked()


def peer_main(connection, root, settings):
    # Spawn imports a fresh interpreter: no inherited registry, Python locks or fds.
    with pytest.MonkeyPatch.context() as monkeypatch:
        guard_host(monkeypatch)
        monkeypatch.setattr(reread, "_LOCK_ROOT", root)
        process = Mock(side_effect=completed)
        monkeypatch.setattr(subprocess, "run", process)
        try:
            while True:
                command = connection.recv()
                if command == "stop":
                    return
                process.reset_mock()
                if command == "hold":
                    with reread.reread_lease():
                        connection.send("held")
                        assert connection.recv() == "release"
                    connection.send("released")
                elif command == "lease":
                    try:
                        with reread.reread_lease():
                            result = "acquired"
                    except reread.RereadCoordinationError as exc:
                        result = str(exc)
                    connection.send(result)
                elif command == "channel":
                    result = reread.run_channel(False, 1)
                    connection.send((result, process.call_count))
                elif command == "d4":
                    writer = SimpleNamespace(audit=SimpleNamespace(append=lambda event: None))
                    sync = sidecar_sync.SidecarSynchronizer(settings, writer)
                    sync.targets = forbidden  # A busy sync must not inspect the other target.
                    result = anyio.run(sync.sync, [{"path": "/different-selection.xmp"}])
                    connection.send((result, process.call_count, sidecar_sync._SERIAL.locked()))
                else:
                    raise AssertionError(command)
        finally:
            connection.close()


@contextmanager
def peer(root, settings):
    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe()
    process = context.Process(target=peer_main, args=(child, root, settings))
    process.start()
    child.close()

    def ask(command):
        parent.send(command)
        assert parent.poll(10), "peer blocked instead of refusing a busy lease"
        return parent.recv()

    try:
        yield ask
    finally:
        if process.is_alive():
            parent.send("stop")
        process.join(10)
        if process.is_alive():
            process.terminate()
            process.join(5)
        parent.close()
        assert process.exitcode == 0


def test_fixed_private_directory_and_persistent_noninheritable_inode(offline, monkeypatch):
    for variable in ("HOME", "TMPDIR", "XDG_RUNTIME_DIR", "PALANTIR_LOG_DIR"):
        monkeypatch.setenv(variable, "/must-not-control-menu-lock")
    with reread.reread_lease() as lease:
        assert stat.S_IMODE(offline.directory.stat().st_mode) == 0o700
        assert stat.S_IMODE(offline.file.stat().st_mode) == 0o600
        assert offline.file.stat().st_nlink == 1
        assert not os.get_inheritable(lease.fd)
        assert not os.get_inheritable(lease.directory)
        assert not os.get_inheritable(lease.root)
        inode = offline.file.stat().st_ino
    with reread.reread_lease():
        assert offline.file.stat().st_ino == inode
    assert offline.file.exists(), "unlock must not unlink and split the shared lock inode"
    offline.process.assert_not_called()


@pytest.mark.parametrize("case", [
    "root-link", "root-writable", "directory-link", "directory-mode", "file-link",
    "file-hardlink", "file-mode", "file-directory", "fifo", "directory-owner", "file-owner",
])
def test_unsafe_paths_fail_closed_without_chmod_or_host_calls(offline, monkeypatch, case):
    victim = offline.root.parent / "victim"
    victim.write_text("do not touch")
    before = victim.stat()
    if case == "root-link":
        alias = offline.root.parent / "root-alias"
        alias.symlink_to(offline.root, target_is_directory=True)
        monkeypatch.setattr(reread, "_LOCK_ROOT", alias)
    elif case == "root-writable":
        offline.root.chmod(0o777)
    elif case == "directory-link":
        target = offline.root.parent / "other-directory"
        target.mkdir(mode=0o700)
        offline.directory.symlink_to(target, target_is_directory=True)
    else:
        offline.directory.mkdir(mode=0o700)
        if case == "directory-mode":
            offline.directory.chmod(0o755)
        elif case == "file-link":
            offline.file.symlink_to(victim)
        elif case == "file-hardlink":
            offline.file.hardlink_to(victim)
        elif case == "file-directory":
            offline.file.mkdir(mode=0o700)
        elif case == "fifo":
            os.mkfifo(offline.file, 0o600)
        else:
            offline.file.touch(mode=0o600)
            if case == "file-mode":
                offline.file.chmod(0o640)
            elif case.endswith("owner"):
                target = offline.directory if case == "directory-owner" else offline.file
                inode = target.stat().st_ino
                original = os.fstat

                def fstat(fd):
                    info = original(fd)
                    if info.st_ino == inode:
                        fields = list(info)
                        fields[4] = os.getuid() + 1
                        return os.stat_result(fields)
                    return info

                monkeypatch.setattr(os, "fstat", fstat)
    result = reread.run_channel(False, 1)
    assert result == {"status": "blocked", "reason": "unsafe_reread_lock",
                      "syntax_valid": False}
    offline.process.assert_not_called()
    assert victim.read_text() == "do not touch"
    assert victim.stat().st_mode == before.st_mode
    assert victim.stat().st_mtime_ns == before.st_mtime_ns
    if case in {"root-writable", "directory-link", "directory-mode", "directory-owner"}:
        assert not offline.file.exists() or case == "directory-owner"


@pytest.mark.parametrize("target", ["file", "directory"])
def test_replacement_racing_flock_is_rejected(offline, monkeypatch, target):
    original = fcntl.flock
    replaced = False

    def swap(fd, operation):
        nonlocal replaced
        original(fd, operation)
        if not replaced:
            replaced = True
            if target == "file":
                offline.file.rename(offline.directory / "old.lock")
                offline.file.touch(mode=0o600)
            else:
                offline.directory.rename(offline.root / "old-directory")
                offline.directory.mkdir(mode=0o700)
                offline.file.touch(mode=0o600)

    monkeypatch.setattr(fcntl, "flock", swap)
    assert reread.run_channel(False, 1)["reason"] == "unsafe_reread_lock"
    assert replaced
    offline.process.assert_not_called()


@pytest.mark.parametrize("target", ["file", "directory", "hardlink", "mode"])
def test_revalidate_lease_after_compile_before_trigger(offline, target):
    def compile_only(argv, **kwargs):
        assert argv[0] == "/usr/bin/osacompile"
        if target == "file":
            offline.file.rename(offline.directory / "old.lock")
            offline.file.touch(mode=0o600)
        elif target == "directory":
            offline.directory.rename(offline.root / "old-directory")
            offline.directory.mkdir(mode=0o700)
            offline.file.touch(mode=0o600)
        elif target == "hardlink":
            (offline.directory / "alias").hardlink_to(offline.file)
        else:
            offline.file.chmod(0o644)
        return completed(argv)

    offline.process.side_effect = compile_only
    assert reread.run_channel(False, 1) == {
        "status": "blocked", "reason": "unsafe_reread_lock", "syntax_valid": True,
    }
    assert offline.process.call_count == 1


@pytest.mark.parametrize("dry_run", [True, False])
def test_real_peer_lock_blocks_channel_before_compile_and_releases(offline, settings, dry_run):
    offline.process.side_effect = completed
    with peer(offline.root, settings) as ask:
        assert ask("hold") == "held"
        result = reread.run_channel(dry_run, 1)
        offline.process.assert_not_called()
        assert result == {"status": "blocked", "reason": "reread_busy", "syntax_valid": False}
        assert ask("release") == "released"
        assert reread.run_channel(dry_run, 1)["status"] == ("ready" if dry_run else "dispatched")
        assert ask("lease") == "acquired"


@pytest.mark.parametrize("dry_run", [True, False])
def test_channel_holds_real_process_lock_during_compile_and_script(offline, settings, dry_run):
    with peer(offline.root, settings) as ask:
        def command(argv, **kwargs):
            assert ask("lease") == "reread_busy"
            other, calls = ask("channel")
            assert other["reason"] == "reread_busy" and calls == 0
            return completed(argv)

        offline.process.side_effect = command
        assert reread.run_channel(dry_run, 1)["status"] == ("ready" if dry_run else "dispatched")
        assert offline.process.call_count == 2
        assert ask("lease") == "acquired"


@pytest.mark.parametrize("copied", [False, True])
def test_same_process_other_thread_cannot_borrow_owner(offline, copied):
    results = []
    with reread.reread_lease():
        context = copy_context() if copied else Context()
        worker = Thread(target=lambda: results.append(context.run(reread.run_channel, False, 1)))
        worker.start()
        worker.join(5)
        assert not worker.is_alive()
        assert results[0]["reason"] == ("invalid_reread_lease" if copied else "reread_busy")
    offline.process.assert_not_called()


@pytest.mark.anyio
async def test_only_explicit_owner_delegation_can_reenter_through_to_thread(offline):
    offline.process.side_effect = completed
    with reread.reread_lease():
        assert reread.run_channel(True, 1)["status"] == "ready"
        assert (await anyio.to_thread.run_sync(reread.run_channel, False, 1))[
            "reason"] == "invalid_reread_lease"
        run = reread.reread_worker(lambda: reread.run_channel(False, 1))
        assert (await anyio.to_thread.run_sync(run))["status"] == "dispatched"
        with pytest.raises(reread.RereadCoordinationError, match="invalid_reread_lease"):
            await anyio.to_thread.run_sync(run)  # Delegations are single-use.
        copied = []

        async def unrelated():
            copied.append(reread.run_channel(False, 1))
            with pytest.raises(reread.RereadCoordinationError, match="invalid_reread_lease"):
                reread.reread_worker(lambda: None)

        async with anyio.create_task_group() as group:
            group.start_soon(unrelated)
        assert copied[0]["reason"] == "invalid_reread_lease"
    assert offline.process.call_count == 4


def test_copied_stale_or_forged_owner_cannot_reacquire_or_dispatch(offline):
    with reread.reread_lease():
        stale = copy_context()
        run = reread.reread_worker(lambda: reread.run_channel(False, 1))
    assert stale.run(reread.run_channel, False, 1)["reason"] == "invalid_reread_lease"
    with pytest.raises(reread.RereadCoordinationError, match="invalid_reread_lease"):
        stale.run(run)
    token = reread._OWNER.set(object())
    try:
        assert reread.run_channel(False, 1)["reason"] == "invalid_reread_lease"
    finally:
        reread._OWNER.reset(token)
    offline.process.assert_not_called()


def test_context_cannot_be_borrowed_across_pid_identity(offline, monkeypatch):
    with reread.reread_lease():
        pid = os.getpid()
        with monkeypatch.context() as patch:
            patch.setattr(os, "getpid", lambda: pid + 1)
            assert reread.run_channel(False, 1)["reason"] == "invalid_reread_lease"
    offline.process.assert_not_called()


def test_recursive_channel_is_not_a_blanket_reentrancy_escape(offline):
    nested = []

    def command(argv, **kwargs):
        nested.append(reread.run_channel(False, 1))
        return completed(argv)

    offline.process.side_effect = command
    with reread.reread_lease():
        assert reread.run_channel(False, 1)["status"] == "dispatched"
    assert len(nested) == 2
    assert all(result["reason"] == "reread_busy" for result in nested)


@pytest.mark.parametrize("failure", [RuntimeError("failure"), KeyboardInterrupt()])
def test_exception_releases_lease_without_unlinking(offline, failure):
    offline.process.side_effect = failure
    with pytest.raises(type(failure)):
        reread.run_channel(False, 1)
    with reread.reread_lease():
        pass
    assert offline.file.exists()


@pytest.mark.anyio
async def test_overlapping_authorized_workers_cannot_both_dispatch(offline):
    entered, release = Event(), Event()
    outputs = []

    def command(argv, **kwargs):
        if argv[0] == "/usr/bin/osacompile":
            entered.set()
            assert release.wait(5)
        return completed(argv)

    offline.process.side_effect = command
    with reread.reread_lease():
        one = reread.reread_worker(lambda: reread.run_channel(False, 1))
        two = reread.reread_worker(lambda: reread.run_channel(False, 1))

        async def first():
            outputs.append(await anyio.to_thread.run_sync(one))

        async with anyio.create_task_group() as group:
            group.start_soon(first)
            try:
                assert await anyio.to_thread.run_sync(entered.wait, 5)
                assert (await anyio.to_thread.run_sync(two))["reason"] == "reread_busy"
            finally:
                release.set()
    assert outputs[0]["status"] == "dispatched"
    assert offline.process.call_count == 2


@pytest.mark.anyio
async def test_owner_exit_does_not_unlock_an_abandoned_active_worker(offline):
    entered, release, finished = Event(), Event(), Event()
    results = []
    caller_gone = anyio.Event()

    def compile_only(argv, **kwargs):
        assert argv[0] == "/usr/bin/osacompile", "expired owner allowed trigger"
        entered.set()
        assert release.wait(5)
        return completed(argv)

    offline.process.side_effect = compile_only

    def invoke():
        try:
            results.append(reread.run_channel(False, 1))
        finally:
            finished.set()

    async def worker(run, *, task_status=anyio.TASK_STATUS_IGNORED):
        try:
            with anyio.CancelScope() as scope:
                task_status.started(scope)
                await anyio.to_thread.run_sync(run, abandon_on_cancel=True)
        finally:
            caller_gone.set()

    async with anyio.create_task_group() as group:
        try:
            with reread.reread_lease():
                run = reread.reread_worker(invoke)
                scope = await group.start(worker, run)
                assert await anyio.to_thread.run_sync(entered.wait, 5)
                scope.cancel()
                await caller_gone.wait()
            assert not finished.is_set()
            assert reread.run_channel(False, 1)["reason"] == "reread_busy"
        finally:
            release.set()
            with anyio.CancelScope(shield=True):
                assert await anyio.to_thread.run_sync(finished.wait, 5)
    with reread.reread_lease():
        pass
    assert results == []  # Cancellation checkpoint raises before trigger.
    assert offline.process.call_count == 1


@pytest.mark.anyio
async def test_live_lease_rejects_a_stale_worker_permit_on_the_same_pool_thread(offline):
    copies, results = [], []
    limiter = anyio.CapacityLimiter(1)
    with reread.reread_lease():
        def remember():
            copies.append(copy_context())

        await anyio.to_thread.run_sync(reread.reread_worker(remember), limiter=limiter)
        await anyio.to_thread.run_sync(
            lambda: results.append(copies[0].run(reread.run_channel, False, 1)), limiter=limiter,
        )
        assert results[0]["reason"] == "invalid_reread_lease"
    offline.process.assert_not_called()


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("expired", [False, True])
def test_absolute_deadline_limits_compile_and_never_dispatches_late(
    offline, monkeypatch, dry_run, expired,
):
    now = [100.0]
    monkeypatch.setattr(reread, "monotonic", lambda: now[0])

    def compile_only(argv, **kwargs):
        assert argv[0] == "/usr/bin/osacompile"
        assert kwargs["timeout"] == 0.25
        now[0] = 100.25
        return completed(argv)

    offline.process.side_effect = compile_only
    result = reread.run_channel(dry_run, 10, deadline=100 if expired else 100.25)
    assert result == {"status": "blocked", "reason": "deadline_before_dispatch",
                      "syntax_valid": not expired}
    assert offline.process.call_count == (0 if expired else 1)


def test_absolute_deadline_never_extends_relative_budget(offline, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(reread, "monotonic", lambda: now[0])

    def command(argv, **kwargs):
        if argv[0] == "/usr/bin/osacompile":
            assert kwargs["timeout"] == 0.5
            now[0] += 0.125
        else:
            assert kwargs["timeout"] == 0.375
        return completed(argv)

    offline.process.side_effect = command
    assert reread.run_channel(False, 0.5, deadline=200)["status"] == "dispatched"


@pytest.fixture
def sync_case(settings, offline, monkeypatch):
    root = offline.root.parent / "photos"
    root.mkdir()
    config = replace(settings, level=Level.FULL, allow_roots=(root,), reread_delay=0,
                     reread_poll=0.1)
    photo = root / "selection-a.NEF"
    photo.write_bytes(b"offline original")
    xmp = photo.with_suffix(".xmp")
    xmp.write_text(HEADER + '<rdf:Description c:Exposure2012="1"/>' + FOOTER)
    writer = XmpWriter(config, AuditLog(config.log_dir))
    sync = sidecar_sync.SidecarSynchronizer(config, writer)
    case = SimpleNamespace(sync=sync, photo=photo, xmp=xmp, dispatched=False, stages=[],
                           check=lambda stage: None)

    def snapshot():
        return {
            "ok": True, "code": "ok", "may_have_written": False,
            "instance_id": "offline-plugin", "primary_photo_id": "p1",
            "photos": [{"path": str(photo), "catalog_id": "c1", "photo_id": "p1",
                        "is_virtual_copy": False, "metadata_status": "opaque",
                        "settings": {"Exposure2012": 1}}],
        }

    async def observe(action, **kwargs):
        case.check("readback" if case.dispatched else "observation")
        return snapshot()

    def develop(path):
        case.check("exif")
        return {"Exposure2012": 1}

    original_targets = sync.targets

    def targets(writes):
        case.check("targets")
        return original_targets(writes)

    def command(argv, **kwargs):
        case.check("compile" if argv[0] == "/usr/bin/osacompile" else argv[-1])
        if argv[0] == "/usr/bin/osascript" and argv[-1] == "trigger":
            assert not case.dispatched
            case.dispatched = True
        return completed(argv)

    monkeypatch.setattr(sync, "targets", targets)
    monkeypatch.setattr(sidecar_sync, "BridgeClient", lambda config: SimpleNamespace(call=observe))
    monkeypatch.setattr(sidecar_sync, "ExifTool", lambda *args: SimpleNamespace(develop=develop))
    offline.process.side_effect = command
    case.writes = [{"path": str(xmp), "photo_path": str(photo), "after_revision": revision(
        xmp.read_bytes())}]
    return case


@pytest.mark.anyio
async def test_d4_entire_sync_excludes_m3_and_other_d4_processes(sync_case, offline):
    case = sync_case
    with peer(offline.root, case.sync.settings) as ask:
        def check(stage):
            assert sidecar_sync._SERIAL.locked()
            assert ask("lease") == "reread_busy"
            channel, calls = ask("channel")
            assert channel["reason"] == "reread_busy" and calls == 0
            sync, calls, locked = ask("d4")
            assert sync["reason"] == "sync_busy" and calls == 0 and not locked
            case.stages.append(stage)

        case.check = check
        result = await case.sync.sync(case.writes)
        assert result["status"] == "parameters_verified", result
        assert result["dispatched"] and case.dispatched
        assert {"targets", "exif", "observation", "compile", "probe", "trigger", "readback"} <= set(
            case.stages)
        assert case.stages.count("trigger") == 1
        assert ask("lease") == "acquired"
        result, calls = ask("channel")
        assert result["status"] == "dispatched" and calls == 2


@pytest.mark.anyio
async def test_d4_rejects_real_peer_before_target_checks_and_releases_serial(sync_case, offline):
    with peer(offline.root, sync_case.sync.settings) as ask:
        assert ask("hold") == "held"
        sync_case.check = forbidden
        result = await sync_case.sync.sync(sync_case.writes)
        assert result["reason"] == "sync_busy"
        assert not sidecar_sync._SERIAL.locked()
        offline.process.assert_not_called()
        assert ask("release") == "released"


@pytest.mark.anyio
async def test_d4_worker_passes_absolute_deadline_and_enforces_postcompile_cutoff(
    sync_case, offline, monkeypatch,
):
    now = [100.0]
    monkeypatch.setattr(sidecar_sync, "monotonic", lambda: now[0])
    monkeypatch.setattr(reread, "monotonic", lambda: now[0])
    original_channel = reread.run_channel
    deadlines = []

    def channel(probe, timeout, *, deadline=None):
        deadlines.append(deadline)
        assert deadline == 160.0
        if not probe:
            now[0] = 159.875  # Budget shrank after the worker's relative timeout was computed.
        return original_channel(probe, timeout, deadline=deadline)

    def command(argv, **kwargs):
        if argv[0] == "/usr/bin/osascript":
            assert argv[-1] == "probe", "trigger occurred after the absolute deadline"
        elif deadlines and len(deadlines) == 2:
            assert kwargs["timeout"] == 0.125
            now[0] = 160.0
        return completed(argv)

    monkeypatch.setattr(reread, "run_channel", channel)
    offline.process.side_effect = command
    result = await sync_case.sync.sync(sync_case.writes, started=100.0)
    assert not result["dispatched"]
    # The channel's known blocked outcome survives the outer deadline boundary.
    assert result["reason"] == "deadline_before_dispatch"
    assert result["dispatch_outcome"] == "blocked"
    assert deadlines == [160.0, 160.0]
    assert offline.process.call_count == 3


@pytest.mark.anyio
async def test_serialized_d4_request_still_rejects_a_different_selection(sync_case, offline):
    first = await sync_case.sync.sync(sync_case.writes)
    assert first["status"] == "parameters_verified"
    second = sync_case.photo.with_name("selection-b.NEF")
    second.write_bytes(b"different offline original")
    sidecar = second.with_suffix(".xmp")
    sidecar.write_bytes(sync_case.xmp.read_bytes())
    offline.process.reset_mock()
    result = await sync_case.sync.sync([{
        "path": str(sidecar), "photo_path": str(second),
        "after_revision": revision(sidecar.read_bytes()),
    }])
    assert result["status"] == "manual_sync_required" and not result["dispatched"]
    offline.process.assert_not_called()


@pytest.mark.anyio
async def test_d4_cancellation_releases_whole_sync_lease(sync_case, offline):
    def check(stage):
        if stage == "observation":
            raise anyio.get_cancelled_exc_class()()

    sync_case.check = check
    with pytest.raises(anyio.get_cancelled_exc_class()):
        await sync_case.sync.sync(sync_case.writes)
    assert not sidecar_sync._SERIAL.locked()
    with reread.reread_lease():
        pass
    offline.process.assert_not_called()
