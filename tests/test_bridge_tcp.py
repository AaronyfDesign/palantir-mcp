"""F2: real `python -m` bridge + TCP + official MCP session, no Lightroom or Lua.

Worker observations use existing synthetic fixtures. All state is admitted through
HTTP, never by injecting Failure, replacing HTTP responses, or editing a journal.
Only the newly started bridge process and its random loopback port are permitted.
"""

import asyncio
import copy
import json
import os
import signal
import socket
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from mcp.shared.memory import create_connected_server_and_client_session
from test_bridge import (
    LR,
    MCP,
    apply_args,
    call,
    filename,
    finish,
    poll,
    prepare,
    snapshot,
    success,
)
from test_bridge_server import photos as photos
from test_masks_server import capabilities, public_expected
from test_workbench import body
from test_workflow_bridge import outcome

from palantir_mcp import bridge, masks
from palantir_mcp import server as server_module
from palantir_mcp.settings import Level

PROJECT = Path(__file__).resolve().parents[1]
PRIVATE = "private-sdk-exception /private/catalog/internal.NEF"


@pytest.fixture
async def tcp_bridge(tmp_path, photos, settings, monkeypatch, request):
    root = tmp_path.resolve()
    home = root / "home"
    home.mkdir()
    # Reserve a random port during setup; never connect to the installed plugin's port.
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    assert port != 8766
    command = [sys.executable, "-m", "palantir_mcp.bridge", "--port", str(port),
               "--level", "patch", "--allow-root", str(photos.root),
               "--state-dir", str(root / "state"), "--log-dir", str(root / "bridge-logs")]
    probe_catalog = None
    if getattr(request, "param", False):
        probe_catalog = photos.root / "discardable.lrcat"
        probe_catalog.touch()
        command += ["--snapshot-probe-catalog", str(probe_catalog)]
    expected_files = {p.name: p.read_bytes() for p in photos.root.iterdir()}
    guards = []
    for owner, names in (
        (server_module.Catalog, ("scan", "photo")),
        (server_module.LightroomRereader, ("reread",)),
        (server_module.ExifTool, ("_run",)),
        (server_module.XmpWriter, ("patch", "restore", "backup", "commit")),
        (server_module, ("read_xmp", "thumbnail", "develop_params")),
        (os, ("system",)),
    ):
        for name in names:
            guard = Mock(side_effect=AssertionError("forbidden host operation: " + name))
            monkeypatch.setattr(owner, name, guard)
            guards.append(guard)
    for name in tuple(os.environ):
        if name.startswith(("PALANTIR_", "OPENAI_", "ANTHROPIC_")) or "proxy" in name.lower():
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TMPDIR", str(root))
    # Inherit runner controls only after removing host/provider/proxy configuration.
    # Never reuse an inherited PYTHONPATH or the venv's editable main-repo install.
    child_env = {**os.environ, "PATH": "/usr/bin:/bin", "HOME": str(home),
                 "TMPDIR": str(root), "PYTHONDONTWRITEBYTECODE": "1",
                 "PYTHONPATH": str(PROJECT / "src"),
                 "PYTHONUNBUFFERED": "1"}
    real_connect, real_connect_ex = socket.socket.connect, socket.socket.connect_ex
    real_resolve, real_popen = socket.getaddrinfo, subprocess.Popen

    def address_check(address):
        assert address[:2] == ("127.0.0.1", port), f"non-fixture connection: {address!r}"

    def connect(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            address_check(address)
        return real_connect(sock, address)

    def connect_ex(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            address_check(address)
        return real_connect_ex(sock, address)

    def resolve(host, service, *args, **kwargs):
        address_check((host, service))
        return real_resolve(host, service, *args, **kwargs)

    def popen(args, *positional, **kwargs):
        assert args == command and not kwargs.get("shell")
        assert kwargs["env"] == child_env and kwargs["start_new_session"]
        assert child_env["PYTHONDONTWRITEBYTECODE"] == "1"
        assert child_env["PYTHONPATH"] == str(PROJECT / "src")
        assert Path(bridge.__file__).resolve() == PROJECT / "src/palantir_mcp/bridge.py"
        assert Path(server_module.__file__).resolve() == PROJECT / "src/palantir_mcp/server.py"
        return real_popen(args, *positional, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(subprocess, "Popen", popen)
    configured = replace(settings, level=Level.PATCH, allow_roots=(photos.root,),
                         bridge_port=port, log_dir=root / "mcp-logs",
                         exiftool="forbidden-host-exiftool")
    output = root / "bridge-process.log"
    with output.open("wb") as log:
        process = subprocess.Popen(command, cwd=PROJECT, env=child_env, start_new_session=True,
                                   stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
    env = SimpleNamespace(path=str(photos.photo), root=root, settings=configured, process=process,
                          probe_catalog=str(probe_catalog) if probe_catalog else None)
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False,
                                     follow_redirects=False, timeout=8) as client:
            env.client = client
            async with asyncio.timeout(8):
                while True:
                    assert process.poll() is None, output.read_text()
                    try:
                        status = await call(env, "status")
                    except httpx.TransportError:
                        await asyncio.sleep(.02)
                        continue
                    assert status.status_code == 200 and status.json()["protocol"] == 1
                    break
            env.mcp = server_module.create_server(configured)
            async with asyncio.timeout(25):
                yield env
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGTERM)
        try:
            await asyncio.to_thread(process.wait, timeout=3)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            await asyncio.to_thread(process.wait, timeout=2)
        assert process.poll() is not None
        assert {p.name: p.read_bytes() for p in photos.root.iterdir()} == expected_files
        assert "Traceback" not in output.read_text()
        assert PRIVATE not in output.read_text()
        for guard in guards:
            guard.assert_not_called()


def tool_args(value):
    return {"action": value["operation"], **{k: v for k, v in value.items()
                                            if k not in {"action", "operation"}}}


def assert_http(response, status, code, *, written=None):
    assert response.status_code == status, response.text
    assert response.headers["content-type"].startswith("application/json")
    assert response.headers["cache-control"] == "no-store"
    payload = response.json()
    assert payload["ok"] is False and payload["code"] == code
    assert type(payload["may_have_written"]) is bool
    if written is not None:
        assert payload["may_have_written"] is written
    assert PRIVATE not in response.text and "Traceback" not in response.text
    return payload


def assert_mcp(result, code, *, written=None):
    assert result.isError and result.structuredContent["code"] == code, result
    assert result.structuredContent == json.loads(result.content[0].text)
    if written is not None:
        assert result.structuredContent["may_have_written"] is written
    assert PRIVATE not in result.model_dump_json()
    return result.structuredContent


async def worker_request(env, awaitable, before, *, failed=False, malformed_mask=False,
                         worker_error=None, rejected_results=(), delay=0):
    """Drive an actual queued job, including prepare/ACK, over the allowed TCP port."""
    assert (await poll(env)).status_code == 200
    task = asyncio.create_task(awaitable)
    try:
        async with asyncio.timeout(6):
            while True:
                offered = await poll(env)
                assert offered.status_code == 200, offered.text
                job = offered.json()["job"]
                if job:
                    break
                assert not task.done(), task.result()
                await asyncio.sleep(.005)
            if worker_error is not None:
                if (job["action"] == "work_apply"
                        and worker_error["code"] != "raw_vc_controller_write_blocked"):
                    assert (await prepare(env, job, before)).status_code == 200
                reply = copy.deepcopy(worker_error)
            elif failed:
                reply = {"ok": False, "code": "sdk_error", "may_have_written": True}
            elif job["action"] == "apply":
                backup = (await prepare(env, job, before)).json()["backup_path"]
                reply = success(env, job, before, backup)
            elif job["action"] == "work_apply":
                backup = (await prepare(env, job, before)).json()["backup_path"]
                # Read only: reuse the existing worker fixture's checked changes, not a fake job.
                journal = env.root / "state/jobs" / filename(job["request_id"])
                record = json.loads(journal.read_text())
                assert record["checksum"] == bridge.digest(record["job"])
                observed = SimpleNamespace(path=env.path, service=SimpleNamespace(
                    jobs={job["request_id"]: record["job"]}))
                reply = outcome(observed, job, before, backup, photo="copy-" + job["request_id"])
            else:
                reply = {"ok": True, "code": "ok", "snapshot": before}
                if job["action"] == "mask_snapshot":
                    reply.update(capabilities=capabilities(),
                                 masks=masks.summary(before["settings"]))
            if malformed_mask:
                # The mask validator itself raises Failure, not a mocked HTTP response.
                invalid = copy.deepcopy(reply)
                invalid["capabilities"]["host_verified"] = PRIVATE
                assert_http(await finish(env, job, invalid), 400, "invalid_request", written=False)
            if rejected_results:
                journal = env.root / "state/jobs" / filename(job["request_id"])
                original = journal.read_bytes()
                for invalid in rejected_results:
                    assert_http(await finish(env, job, invalid), 400, "invalid_request")
                    assert journal.read_bytes() == original
                    assert (await poll(env)).json()["job"] is False  # Never dispatch twice.
            if delay:
                journal = env.root / "state/jobs" / filename(job["request_id"])
                stored = json.loads(journal.read_text())["job"]
                assert stored["apply_deadline"] > stored["deadline"]
                assert "apply_deadline" not in job
                started = monotonic()
                await asyncio.sleep(delay)
                assert monotonic() - started > 3
                assert not task.done(), "claimed mutation ended at the old queue deadline"
                assert json.loads(journal.read_text())["job"]["apply_deadline"] == (
                    stored["apply_deadline"])
            ack = await finish(env, job, reply)
            assert ack.status_code == 200 and ack.json() == {"ok": True}, ack.text
            return await task
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def start_session(env, mode="working"):
    before = snapshot(env)
    seeded = await worker_request(env, call(env, "snapshot", path=env.path), before)
    assert seeded.status_code == 200 and seeded.json()["ok"]
    started = await worker_request(env, call(env, **body("start", env.path, mode=mode)), before)
    assert started.status_code == 200 and started.json()["ok"], started.text
    return started.json()["snapshot"]


@pytest.mark.anyio
@pytest.mark.parametrize("mode,drift_code", [
    ("working", "source_drift"), ("episode", "version_drift"),
])
async def test_real_module_workbench_failures_http_and_mcp(tcp_bridge, mode, drift_code):
    env = tcp_bridge
    before = await start_session(env, mode)
    async with create_connected_server_and_client_session(env.mcp) as session:
        for operation in ("inspect", "diff"):
            missing = body(operation, env.path, **({"version": 999} if operation == "inspect"
                                                  else {"left_version": 999}))
            assert_http(await call(env, **missing), 404, "version_not_found", written=False)
            assert_mcp(await session.call_tool("workbench", tool_args(missing)),
                       "version_not_found")
        drifted = copy.deepcopy(before)
        drifted["settings"]["FullSDK"]["private"] = PRIVATE
        inspect = body("inspect", env.path)
        raw = await worker_request(env, call(env, **inspect), drifted)
        receipt = assert_http(raw, 409, drift_code, written=False)
        queried = body("result", env.path, request_id=receipt["request_id"])
        assert_http(await call(env, **queried), 409, drift_code, written=True)
        assert_mcp(await session.call_tool("workbench", tool_args(queried)),
                   drift_code, written=True)
        result = await worker_request(env, session.call_tool("workbench", tool_args(inspect)),
                                      drifted)
        assert_mcp(result, drift_code, written=False)
        # Natural admission-time drift also stays a business failure, not a 500/transport error.
        edit = body("edit", env.path, expected_token=drifted["expected_token"])
        assert_http(await call(env, **edit), 409, drift_code, written=False)
        assert_mcp(await session.call_tool("workbench", tool_args(edit)), drift_code, written=False)
        assert (await poll(env)).json()["job"] is False


@pytest.mark.anyio
async def test_real_module_session_blocked_and_storage_failure(tcp_bridge):
    env = tcp_bridge
    before = await start_session(env)
    edited = await worker_request(env, call(env, **body("edit", env.path,
                                  expected_token=before["expected_token"])), before, failed=True)
    assert edited.json()["code"] == "sdk_error"
    blocked = body("edit", env.path, request_id="next-edit",
                   expected_token=before["expected_token"])
    async with create_connected_server_and_client_session(env.mcp) as session:
        assert_http(await call(env, **blocked), 409, "session_blocked", written=False)
        assert_mcp(await session.call_tool("workbench", tool_args(blocked)),
                   "session_blocked", written=False)
        overview = await session.call_tool("workbench", tool_args(body("get", env.path)))
        assert overview.structuredContent["session"]["blocked"] is True
        assert (await poll(env)).json()["job"] is False
        # A foreign entry is a natural storage guard failure; no journal is rewritten or removed.
        foreign = env.root / "state/jobs" / "unexpected-directory"
        foreign.mkdir()
        try:
            query = body("get", env.path)
            assert_http(await call(env, **query), 503, "storage_failed", written=True)
            assert_mcp(await session.call_tool("workbench", tool_args(query)),
                       "storage_failed", written=True)
        finally:
            foreign.rmdir()


@pytest.mark.anyio
async def test_real_module_mask_validator_and_owned_budget_failures(tcp_bridge):
    env = tcp_bridge
    before = await start_session(env)  # Durable owned virtual copy, no real SDK involved.
    before["settings"][masks.GROUPS] = [{"CorrectionSyncID": "pending-correction",
                                        "CorrectionName": "pending", "CorrectionMasks": []}]
    inspected = await worker_request(env, call(env, "mask_snapshot", path=env.path), before,
                                     malformed_mask=True)
    assert inspected.status_code == 200 and inspected.json()["ok"]
    async with create_connected_server_and_client_session(env.mcp) as session:
        for correction, code in (("missing", "mask_not_found"),
                                 ("pending-correction", "mask_geometry_pending")):
            args = {"path": env.path, "request_id": "update-" + correction,
                    "expected_token": before["expected_token"],
                    "params": {"LocalExposure2012": .25}}
            assert_http(await call(env, "mask_update", **args,
                                   mask={"correction_id": correction}), 409, code, written=False)
            assert_mcp(await session.call_tool("mask", {"action": "update", **args,
                                                        "correction_id": correction}),
                       code, written=False)
        # Duplicate correction IDs produce a Failure inside masks._index, not bridge.require.
        before["settings"][masks.GROUPS] *= 2
        refreshed = await worker_request(env, call(env, "mask_snapshot", path=env.path), before)
        assert refreshed.status_code == 200 and refreshed.json()["ok"]
        ambiguous = {"path": env.path, "request_id": "ambiguous-create",
                     "expected_token": before["expected_token"],
                     "params": {"LocalExposure2012": .25}}
        assert_http(await call(env, "mask_create", **ambiguous, mask={"type": "subject"}),
                    409, "mask_ambiguous", written=False)
        assert_mcp(await session.call_tool("mask", {"action": "create", **ambiguous,
                                                    "mask_type": "subject"}),
                   "mask_ambiguous", written=False)
        invalid = {"path": env.path, "request_id": "invalid-mask", "expected_token": "token",
                   "params": {"LocalExposure2012": .25}, "mask": {"type": PRIVATE}}
        assert_http(await call(env, "mask_create", **invalid), 400, "invalid_job", written=False)
        assert (await poll(env)).json()["job"] is False


@pytest.mark.anyio
async def test_real_module_all_routes_require_correct_client_header(tcp_bridge):
    env = tcp_bridge
    for route, correct in (("call", MCP), ("poll", LR), ("prepare", LR), ("result", LR)):
        body_value = {"action": "status"} if route == "call" else {}
        for headers in ({}, LR if correct == MCP else MCP):
            denied = await env.client.post("/bridge/" + route, headers=headers, json=body_value)
            assert_http(denied, 403, "forbidden")
        if route != "call":
            assert_http(await env.client.post("/bridge/" + route, headers=correct, json={}),
                        400, "invalid_request")
    epoch = (await poll(env)).json()["server_epoch"]
    missing = {"protocol": 1, "instance_id": "LR generation / one", "server_epoch": epoch,
               "request_id": "missing"}
    for route, payload in (("prepare", {"before": snapshot(env)}), ("result", {"result": {}})):
        assert_http(await env.client.post("/bridge/" + route, headers=LR,
                                         json=missing | payload),
                    409, "session_mismatch", written=True)
    assert_http(await poll(env, instance="competing-worker"), 409, "session_busy", written=False)


@pytest.mark.anyio
async def test_f5_real_tcp_manual_resolution_keeps_failure_and_never_dispatches(tcp_bridge):
    env = tcp_bridge
    before = await start_session(env)
    failed = await worker_request(env, call(env, **body(
        "edit", env.path, request_id="failed", expected_token=before["expected_token"])),
        before, failed=True)
    original = (env.root / "state/jobs" / filename("failed")).read_bytes()
    probe = {"action": "workbench", "operation": "resolve_inspect", "path": env.path,
             "session_id": "s", "failed_request_id": "failed", "scope": "master"}
    async with create_connected_server_and_client_session(env.mcp) as session:
        master = await worker_request(env, session.call_tool("workbench", tool_args(probe)),
                                      snapshot(env, token="master-probe-token"))
        assert not master.isError, master
        master = master.structuredContent
        source_request = probe | {"scope": "source",
                                  "master_probe_request_id": master["request_id"]}
        drifted = copy.deepcopy(before)
        drifted["settings"]["FullSDK"]["curves"] = [0, 2]
        rejected = await worker_request(env, session.call_tool("workbench", tool_args(
            source_request)), drifted | {"expected_token": "drifted"})
        assert_mcp(rejected, "source_drift")
        master = await worker_request(env, session.call_tool("workbench", tool_args(probe)),
                                      snapshot(env, token="fresh-master"))
        assert not master.isError
        master = master.structuredContent
        source_request["master_probe_request_id"] = master["request_id"]
        source = await worker_request(env, session.call_tool("workbench", tool_args(
            source_request)), before | {"expected_token": "fresh-source"})
        assert not source.isError, source
        source = source.structuredContent
        resolve = {"action": "resolve", "path": env.path, "session_id": "s",
                   "request_id": "resolve-1", "failed_request_id": "failed",
                   "master_probe_request_id": master["request_id"],
                   "source_probe_request_id": source["request_id"],
                   "expected_token": "fresh-source", "disposition": "baseline_verified",
                   "confirmed": True, "confirmed_by": "Fixture human",
                   "note": "Manually checked and restored full source and master baselines."}
        before_jobs = {p.name for p in (env.root / "state/jobs").iterdir()}
        result = await session.call_tool("workbench", resolve)
        assert not result.isError, result
        assert result.structuredContent["resolution"]["ownership_granted"] is False
        assert (await poll(env)).json()["job"] is False
        assert {p.name for p in (env.root / "state/jobs").iterdir()} - before_jobs == {
            filename("resolve-1")}
        repeated = await session.call_tool("workbench", resolve)
        assert repeated.structuredContent == result.structuredContent
        query = {"action": "result", "path": env.path, "request_id": "failed"}
        old = await session.call_tool("workbench", query)
        assert old.isError and old.structuredContent == failed.json()
        assert (env.root / "state/jobs" / filename("failed")).read_bytes() == original
        get = await session.call_tool("workbench", {"action": "get", "path": env.path,
                                                    "session_id": "s"})
        assert not get.isError and not get.structuredContent["session"]["blocked"]
        assert get.structuredContent["session"]["candidates"]["main"]["head"]["version"] == 0
        assert_mcp(await session.call_tool("workbench", resolve | {"note": "changed"}),
                   "request_id_conflict")


def assert_private_diagnostic_absent(env):
    for directory in (env.root / "state", env.root / "bridge-logs", env.settings.log_dir):
        for path in directory.rglob("*"):
            if path.is_file():
                assert PRIVATE.encode() not in path.read_bytes(), path


@pytest.mark.anyio
@pytest.mark.parametrize("code", ["sdk_error", "readback_mismatch", "cancelled", "protected_photo"])
async def test_f2_real_tcp_diagnostic_contract_http_mcp_and_audit(tcp_bridge, code):
    env = tcp_bridge
    before = await start_session(env)
    args = body("edit", env.path, request_id="diagnostic-edit",
                expected_token=before["expected_token"])
    clean = bridge.error(code, code not in {"cancelled", "protected_photo"})
    if code == "readback_mismatch":
        clean["readback_mismatches"] = {"Exposure2012": {"expected": 1, "actual": "not numeric"}}
    bad = [bridge.error("sdk_error", True, readback_mismatches={"sdk_exception": PRIVATE}),
           bridge.error("readback_mismatch", True, readback_mismatches={
               "Exposure2012": {"expected": 1, "actual": {"sdk_exception": PRIVATE}}}),
           bridge.error("readback_mismatch", True, readback_mismatches={
               "Exposure2012": {"expected": 2, "actual": 0}})]
    async with create_connected_server_and_client_session(env.mcp) as session:
        result = await worker_request(env, session.call_tool("workbench", tool_args(args)), before,
                                      worker_error=clean, rejected_results=bad)
        public = assert_mcp(result, code, written=clean["may_have_written"])
        assert {k: public[k] for k in clean} == clean
        query = body("result", env.path, request_id="diagnostic-edit")
        raw = await call(env, **query)
        assert_http(raw, 200, code, written=clean["may_have_written"])
        assert raw.json() == public
        assert_mcp(await session.call_tool("workbench", tool_args(query)), code,
                   written=clean["may_have_written"])
        assert (await poll(env)).json()["job"] is False
    records = [json.loads(line) for path in (env.root / "bridge-logs").glob("*.jsonl")
               for line in path.read_text().splitlines()]
    record = next(r for r in reversed(records) if r.get("request_id") == "diagnostic-edit")
    assert record["code"] == code
    assert record.get("readback_mismatches") == clean.get("readback_mismatches")
    if code == "readback_mismatch":
        assert public["readback_mismatches"]["Exposure2012"]["actual"] == "not numeric"
    assert_private_diagnostic_absent(env)


@pytest.mark.anyio
async def test_f2_real_tcp_f5_probe_and_mask_cannot_carry_apply_diagnostics(tcp_bridge):
    env = tcp_bridge
    before = await start_session(env)
    await worker_request(env, call(env, **body("edit", env.path, request_id="failed",
                         expected_token=before["expected_token"])), before, failed=True)
    original = (env.root / "state/jobs" / filename("failed")).read_bytes()
    probe = {"action": "workbench", "operation": "resolve_inspect", "path": env.path,
             "session_id": "s", "failed_request_id": "failed", "scope": "master"}
    async with create_connected_server_and_client_session(env.mcp) as session:
        for tool, args, code in (
            ("workbench", tool_args(probe), "sdk_error"),
            ("mask", {"action": "inspect", "path": env.path}, "mask_readback_mismatch"),
        ):
            clean = bridge.error(code, False)
            rejected = [clean | {"readback_mismatches": {"sdk_exception": PRIVATE}},
                        bridge.error("readback_mismatch", False, readback_mismatches={
                            "Exposure2012": {"expected": 1, "actual": "not numeric"}})]
            result = await worker_request(env, session.call_tool(tool, args), snapshot(env),
                                          worker_error=clean, rejected_results=rejected)
            public = assert_mcp(result, code, written=False)
            query = {"action": "result", "path": env.path, "request_id": public["request_id"]}
            raw = await call(env, **query)
            assert_http(raw, 200, code, written=False)
            expected = public_expected(raw.json()) if tool == "mask" else raw.json()
            assert expected == public
            assert_mcp(await session.call_tool(tool, query), code, written=False)
        assert (env.root / "state/jobs" / filename("failed")).read_bytes() == original
        get = await session.call_tool("workbench", tool_args(body("get", env.path)))
        assert not get.isError and get.structuredContent["session"]["blocked"] is True
        assert (await poll(env)).json()["job"] is False
    assert_private_diagnostic_absent(env)


@pytest.mark.anyio
async def test_f2_real_tcp_snapshot_probe_disabled_and_old_failure_query(tcp_bridge):
    env = tcp_bridge
    args = {"path": env.path, "request_id": "disabled-probe",
            "target": {"catalog_id": str(Path(env.path).with_suffix(".lrcat")),
                       "photo_id": "master-1", "path": env.path}}
    assert_http(await call(env, "snapshot_probe", **args), 403, "snapshot_probe_disabled",
                written=False)
    # A naturally disabled admission is not a made-up durable worker receipt.
    client = bridge.BridgeClient(env.settings)
    assert await client.call("snapshot_probe", **args) == bridge.error("snapshot_probe_disabled")
    assert not (env.root / "state/jobs" / filename("disabled-probe")).exists()
    # Preserve a real old failed job through BridgeClient -> the unchanged MCP develop.result.
    clean = bridge.error("protected_photo")
    failed = await worker_request(env, call(env, "snapshot", path=env.path), snapshot(env),
                                  worker_error=clean)
    query = {"path": env.path, "request_id": failed.json()["request_id"]}
    assert await client.call("result", **query) == failed.json()
    async with create_connected_server_and_client_session(env.mcp) as session:
        result = await session.call_tool("develop", {"action": "result", **query})
        assert assert_mcp(result, "protected_photo", written=False) == failed.json()
        # The probe is bridge-only, not a new MCP action or tool.
        listing = await session.list_tools()
        for tool in listing.tools:
            assert "snapshot_probe" not in json.dumps(tool.inputSchema)
    assert (await poll(env)).json()["job"] is False


@pytest.mark.anyio
@pytest.mark.parametrize("tcp_bridge", [True], indirect=True)
@pytest.mark.parametrize("code", sorted(bridge.PROBE_ERRORS - {"snapshot_probe_disabled"}))
async def test_f2_real_tcp_snapshot_probe_observation_old_failure_code(tcp_bridge, code):
    from test_snapshot_probe import invalid_results, observation

    env = tcp_bridge
    args = {"path": env.path, "request_id": "probe-1",
            "target": {"catalog_id": env.probe_catalog, "photo_id": "master-1", "path": env.path}}
    clean = observation(args["target"], kind=("nil" if code == "snapshot_api_unavailable"
                                             else "lookup_error"))
    assert clean["code"] == code
    client = bridge.BridgeClient(env.settings)
    result = await worker_request(env, client.call("snapshot_probe", **args), snapshot(env),
                                  worker_error=clean, rejected_results=(
                                      invalid_results(args["target"])[-1],
                                      clean | {"sdk_exception": PRIVATE}))
    assert result == clean | {"path": env.path, "request_id": "probe-1"}
    query = {"path": env.path, "request_id": "probe-1"}
    original = (env.root / "state/jobs" / filename("probe-1")).read_bytes()
    assert await client.call("result", **query) == result
    async with create_connected_server_and_client_session(env.mcp) as session:
        returned = await session.call_tool("develop", {"action": "result", **query})
        assert assert_mcp(returned, code, written=False) == {
            k: v for k, v in result.items() if k != "probe"}
        assert "probe" not in returned.structuredContent
    assert (env.root / "state/jobs" / filename("probe-1")).read_bytes() == original
    assert (await poll(env)).json()["job"] is False
    records = [json.loads(line) for path in (env.root / "bridge-logs").glob("*.jsonl")
               for line in path.read_text().splitlines()]
    record = next(r for r in reversed(records) if r.get("request_id") == "probe-1")
    assert record["status"] == "observed" and record["probe"] == clean["probe"]
    assert_private_diagnostic_absent(env)


@pytest.mark.anyio
@pytest.mark.parametrize("tool", ["develop", "workbench"])
async def test_real_tcp_mutation_succeeds_after_three_seconds_without_early_unknown(
    tcp_bridge, tool,
):
    env = tcp_bridge
    before = (await start_session(env) if tool == "workbench" else snapshot(env))
    if tool == "develop":
        seeded = await worker_request(env, call(env, "snapshot", path=env.path), before)
        assert seeded.json()["ok"]
    args = (tool_args(body("edit", env.path, request_id="slow-edit",
                           expected_token=before["expected_token"])) if tool == "workbench"
            else {"action": "apply", **apply_args(env, "slow-apply")})
    async with create_connected_server_and_client_session(env.mcp) as session:
        result = await worker_request(env, session.call_tool(tool, args), before, delay=3.2)
        assert not result.isError, result
        public = result.structuredContent
        assert public["ok"] and public["changed"] and public["sdk_verified"]
        journal = env.root / "state/jobs" / filename(args["request_id"])
        persisted = journal.read_bytes()
        stored = json.loads(persisted)["job"]
        assert stored["state"] == "done" and stored["claimed"] is True
        assert stored["response"]["snapshot"] == public["snapshot"]
        assert (await finish(env, stored, stored["response"])).json() == {"ok": True}
        query = {"action": "result", "path": env.path, "request_id": args["request_id"]}
        assert (await session.call_tool(tool, query)).structuredContent == public
        assert (await session.call_tool(tool, args)).structuredContent == public
        assert journal.read_bytes() == persisted
        assert (await poll(env)).json()["job"] is False


@pytest.mark.anyio
@pytest.mark.parametrize("tool", ["develop", "workbench"])
async def test_real_tcp_raw_vc_refusal_preserves_mcp_failure_and_zero_write(tcp_bridge, tool):
    env = tcp_bridge
    before = (await start_session(env, mode="episode") if tool == "workbench" else snapshot(env))
    if tool == "develop":
        seeded = await worker_request(env, call(env, "snapshot", path=env.path), before)
        assert seeded.json()["ok"]
    args = (tool_args(body("edit", env.path, request_id="refused-edit",
                           expected_token=before["expected_token"])) if tool == "workbench"
            else {"action": "apply", **apply_args(env, "refused-apply")})
    code = "raw_vc_controller_write_blocked"
    clean = bridge.error(code)
    async with create_connected_server_and_client_session(env.mcp) as session:
        result = await worker_request(
            env, session.call_tool(tool, args), before,
            worker_error=clean, rejected_results=(bridge.error(code, True),))
        public = assert_mcp(result, code, written=False)
        assert public == clean | {"path": env.path, "request_id": args["request_id"]}
        journal = env.root / "state/jobs" / filename(args["request_id"])
        persisted = journal.read_bytes()
        stored = json.loads(persisted)["job"]
        assert stored["state"] == "done" and stored["response"] == clean
        assert "backup_path" not in stored
        assert not (env.root / "state/backups" / filename(args["request_id"])).exists()
        assert (await finish(env, stored, clean)).json() == {"ok": True}
        query = {"action": "result", "path": env.path, "request_id": args["request_id"]}
        assert assert_http(await call(env, **query), 200, code, written=False) == public
        assert assert_mcp(await session.call_tool(tool, query), code, written=False) == public
        assert assert_mcp(await session.call_tool(tool, args), code, written=False) == public
        assert journal.read_bytes() == persisted
        assert (await poll(env)).json()["job"] is False


@pytest.mark.anyio
async def test_real_stopped_bridge_is_transport_unavailable(tcp_bridge):
    env = tcp_bridge
    env.process.terminate()
    await asyncio.to_thread(env.process.wait, timeout=3)
    async with create_connected_server_and_client_session(env.mcp) as session:
        for tool, args in (("workbench", tool_args(body("get", env.path))),
                           ("mask", {"action": "inspect", "path": env.path}),
                           ("develop", {"action": "status"})):
            assert_mcp(await session.call_tool(tool, args), "bridge_unavailable")
