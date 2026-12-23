"""Real MCP -> BridgeClient -> TCP bridge -> Lua worker, with an in-memory LR SDK.

Only temporary dummy photos are used. This proves SDK-shaped state transitions,
not Adobe SDK compatibility, history entries, rendered previews, or GUI behavior.
"""

import json
import os
import shutil
import signal
import socket
import subprocess
import threading
import time
from collections import Counter
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from unittest.mock import Mock

import anyio
import httpx
import pytest
import uvicorn
from mcp import ClientSession
from mcp.shared.memory import create_connected_server_and_client_session
from starlette.responses import JSONResponse

from palantir_mcp import bridge as bridge_module
from palantir_mcp import server as server_module
from palantir_mcp.settings import Level, Settings

REPOSITORY = Path(__file__).resolve().parents[1]
LUA_FIXTURE = REPOSITORY / "tests/lua/bridge_integration.lua"
DUMMY = b"not an image: bridge integration fixture only\n"
TIMEOUT = 20


class SessionClock:
    """Explicit virtual service session/token clock; HTTP deadlines stay real.

    Used only by the reconnect case to test 0/5/6-second session ages without
    sleeping out the lease. Lua runs its normal coroutine/curl/sleep driver.
    """

    def __init__(self):
        self.value = 1000.0
        self.lock = threading.Lock()

    def __call__(self):
        with self.lock:
            return self.value

    def advance(self, seconds):
        assert seconds >= 0
        with self.lock:
            self.value += seconds


class ObservedHTTP:
    """Observe real ASGI traffic; optionally suppress committed apply ACKs.

    The endpoint, durable writes, request bytes and eventual retry ACK are real.
    A 503 substitutes only for an already-successful ACK, never for a job/result.
    Two lost ACKs exercise heartbeat-only polling during the worker's backoff.
    """

    def __init__(self, app, lost_acks):
        self.app = app
        self.lost_acks = self.initial_lost_acks = lost_acks
        self.entries = []
        self.dropped_id = None
        self.ack_recovered = threading.Event()
        self.hold_suppressed_acks = False

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        request_body = bytearray()
        messages = []
        queued_before_poll = None
        poll_clock = None

        async def incoming():
            nonlocal queued_before_poll, poll_clock
            message = await receive()
            if message["type"] == "http.request":
                request_body.extend(message.get("body", b""))
                if scope["path"] == "/bridge/poll" and not message.get("more_body", False):
                    service = self.app.state.bridge
                    poll_clock = service.clock()
                    job = service.jobs.get(service.active)
                    if job and job["state"] == "queued":
                        queued_before_poll = job["request_id"]
            return message

        async def outgoing(message):
            messages.append(message)

        await self.app(scope, incoming, outgoing)
        body = json.loads(request_body)
        response = json.loads(b"".join(m.get("body", b"") for m in messages))
        status = next(m["status"] for m in messages if m["type"] == "http.response.start")
        entry = {"route": scope["path"], "request": body, "response": response,
                 "status": status, "delivered_status": status,
                 "queued_before_poll": queued_before_poll, "poll_clock": poll_clock}
        self.entries.append(entry)
        apply_ack = (scope["path"] == "/bridge/result" and status == 200
                     and response == {"ok": True} and body["result"].get("changed") is True)
        if apply_ack and self.lost_acks:
            self.lost_acks -= 1
            self.dropped_id = body["request_id"]
            entry["delivered_status"] = 503
            if self.hold_suppressed_acks:
                await self.hold_until_following_queued()
            return await JSONResponse(
                {"error": "fixture suppressed the committed ACK"}, status_code=503,
            )(scope, receive, send)
        for message in messages:
            await send(message)
        if apply_ack and body["request_id"] == self.dropped_id:
            self.ack_recovered.set()

    async def hold_until_following_queued(self):
        """Deterministic ordering for the heartbeat observation assertion.

        The independent Lua subprocess starts its backoff retries and ready=false
        heartbeats the moment a fake 503 is delivered, while the test's following
        request may still be waiting for admission over starved event loops. If
        the whole backoff window passes before that admission, every heartbeat
        misses the queued job. Holding each fake 503 (the worker blocks inside
        its POST) until the following snapshot is durably queued makes the
        heartbeat in that same tick observe it, instead of racing the
        subprocess. Every suppressed attempt is held, so the tolerance spans the
        whole backoff chain, while attempts stay exactly lost_acks + 1 because
        each is the same already-counted attempt, only delivered later. The
        per-request cap keeps every response inside the fixture's 2s curl limit
        even when delivery itself is slowed by load.
        """
        service = self.app.state.bridge
        for _ in range(300):  # ~1.5s cap per request, inside the 2s curl limit.
            # The following develop(snapshot) request is admitted as a queued
            # "snapshot" job; while held it is the only possible admission.
            job = service.jobs.get(service.active) if service.active else None
            if job and job["state"] == "queued" and job["action"] == "snapshot":
                return
            await anyio.sleep(.005)


class Runtime:
    def __init__(self, root, photo, settings, http, server, deadline):
        self.root, self.photo, self.settings = root, photo, settings
        self.http, self.uvicorn = http, server
        self.deadline = deadline
        self.process = None
        self.workers = []
        self.evidence = None
        self.timed_out = threading.Event()

    def kill_worker(self, sig):
        for process in self.workers:
            try:
                os.killpg(process.pid, sig)  # Includes any active curl/sleep child.
            except ProcessLookupError:
                pass

    def start_worker(self):
        assert self.process is None or self.process.poll() is not None, "worker already running"
        assert not self.timed_out.is_set(), "cannot restart after test deadline"
        (self.root / "stop").unlink(missing_ok=True)
        (self.root / "evidence.json").unlink(missing_ok=True)
        self.evidence = None
        with (self.root / "lua/output.log").open("ab") as output:
            self.process = subprocess.Popen(
                self.worker_command, cwd=REPOSITORY, env=self.worker_env, start_new_session=True,
                stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
            )
            self.workers.append(self.process)

    def restart_worker(self):
        previous = self.stop()
        saved = json.loads((self.root / "catalog-state.json").read_text())
        assert saved["master"] == previous["master"]
        assert saved["work_copies"] == previous["work_copies"]
        assert saved["current_id"] == previous["current"]["photo_id"]
        self.start_worker()  # The same real service/socket stays alive; only Lua restarts.
        return previous

    def expire(self):
        self.timed_out.set()
        self.uvicorn.should_exit = self.uvicorn.force_exit = True
        self.kill_worker(signal.SIGKILL)

    def remaining(self):
        return max(.01, self.deadline - time.monotonic() - 3)  # Reserve cleanup time.

    def output(self):
        return (self.root / "lua/output.log").read_text(errors="replace")

    def stop(self):
        if self.evidence is not None:
            return self.evidence
        (self.root / "stop").touch()  # Termination only: never a product data channel.
        # Under heavy CPU load one driver iteration can span a full curl
        # connect/timeout cycle plus a backoff sleep before the standalone
        # subprocess observes the stop marker. Stay patient within the watchdog
        # deadline instead of racing that iteration; the escalation order and the
        # clean-exit requirement below are unchanged.
        patience = min(6, max(2, self.deadline - time.monotonic() - 2))
        try:
            self.process.wait(timeout=patience)
        except subprocess.TimeoutExpired:
            self.kill_worker(signal.SIGTERM)
            try:
                self.process.wait(timeout=.5)
            except subprocess.TimeoutExpired:
                self.kill_worker(signal.SIGKILL)
                self.process.wait(timeout=.5)
        assert self.process.returncode == 0, self.output()
        evidence = self.root / "evidence.json"
        assert evidence.is_file(), self.output()
        self.evidence = json.loads(evidence.read_text())
        assert self.evidence["stopped"] and self.evidence["task_dead"], self.evidence
        assert self.evidence["failure"] is False, self.evidence
        assert self.evidence["violations"] == [], self.evidence
        assert not list((self.root / "lua").glob("http-*"))
        return self.evidence


@pytest.fixture
def integration(request, tmp_path, monkeypatch):
    """Own the listener, Uvicorn thread, process group and all disposable files."""
    suffix, lost_acks = request.param[:2]
    mode = request.param[2] if len(request.param) > 2 else None
    snapshot_probe_case = request.param[3] if mode == "snapshot_probe" else None
    sidecar_case = request.param[3] if mode == "sidecar" else None
    readback_delay = request.param[3] if mode == "readback_delay" else None
    session_clock = SessionClock() if request.param[2:] == ("reconnect",) else time.monotonic
    lua, curl = shutil.which("luajit"), shutil.which("curl")
    assert lua and curl, "Required integration dependencies: luajit and curl"
    root = tmp_path.resolve() / "bridge integration's runtime"
    root.mkdir(mode=0o700)
    for directory in ("photos", "lua", "home"):
        (root / directory).mkdir(mode=0o700)
    photo = root / "photos" / ("dummy photo." + suffix)
    photo.write_bytes(DUMMY)
    catalog = root / "dummy.lrcat" if snapshot_probe_case else None
    if catalog is not None:
        catalog.touch(mode=0o600)  # Empty disposable file; never a real Lightroom catalog.
    if sidecar_case:
        for index in range(2, 6):
            (photo.parent / f"selected-{index}.CR3").write_bytes(DUMMY)
        if sidecar_case == "outside":
            (root / "outside.CR3").write_bytes(DUMMY)
    expected_files = {p.name: p.read_bytes() for p in photo.parent.iterdir()}
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(128)
    port = listener.getsockname()[1]
    assert port != 8766

    # Deny accidental host work, image parsing, provider calls and proxy routing.
    monkeypatch.setenv("HOME", str(root / "home"))
    monkeypatch.setenv("TMPDIR", str(root))
    for name in tuple(os.environ):
        if name.startswith(("PALANTIR_", "OPENAI_", "ANTHROPIC_")) or "proxy" in name.lower():
            monkeypatch.delenv(name, raising=False)
    guards = []
    for owner, names in (
        (server_module, ("thumbnail", "read_xmp", "develop_params")),
        (server_module.Catalog, ("scan", "photo")),
        (server_module.LightroomRereader, ("reread",)),
        (server_module.ExifTool, ("_run",)),
        (server_module.XmpWriter, ("diff", "patch", "restore", "backup", "commit")),
        (os, ("system",)),
    ):
        for name in names:
            guard = Mock(side_effect=AssertionError(f"forbidden host operation: {name}"))
            monkeypatch.setattr(owner, name, guard)
            guards.append(guard)

    def check_address(address):
        assert address[:2] == ("127.0.0.1", port), f"non-fixture connection: {address!r}"

    real_connect, real_connect_ex = socket.socket.connect, socket.socket.connect_ex
    real_resolve, real_popen = socket.getaddrinfo, subprocess.Popen

    def connect(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            check_address(address)
        return real_connect(sock, address)

    def connect_ex(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            check_address(address)
        return real_connect_ex(sock, address)

    def resolve(host, service, *args, **kwargs):
        check_address((host, service))
        return real_resolve(host, service, *args, **kwargs)

    def popen(args, *positional, **kwargs):
        assert args == [lua, str(LUA_FIXTURE)] and not kwargs.get("shell")
        assert kwargs["cwd"] == REPOSITORY and kwargs["start_new_session"]
        assert kwargs["env"] == child_env
        return real_popen(args, *positional, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(subprocess, "Popen", popen)
    allow_roots = (photo.parent, catalog) if catalog is not None else (photo.parent,)
    settings = Settings(level=Level.READ if sidecar_case or snapshot_probe_case else Level.PATCH,
                        bridge_port=port, allow_roots=allow_roots,
                        log_dir=root / "bridge-logs",
                        exiftool="forbidden-host-exiftool")
    app = bridge_module.create_app(
        settings, state_dir=root / "state", port=port, clock=session_clock,
        snapshot_probe_catalog=catalog,
    )
    observed = ObservedHTTP(app, lost_acks)
    uv_server = uvicorn.Server(uvicorn.Config(
        observed, host="127.0.0.1", port=port, loop="asyncio", http="h11", ws="none",
        lifespan="on", log_config=None, log_level="warning", access_log=False,
        proxy_headers=False, timeout_graceful_shutdown=1,
    ))
    runtime = Runtime(root, photo, settings, observed, uv_server, time.monotonic() + TIMEOUT)
    runtime.session_clock = session_clock
    thread_errors = []

    def run():
        try:
            uv_server.run(sockets=[listener])
        except BaseException as exc:
            thread_errors.append(exc)

    thread = threading.Thread(target=run, name="bridge-integration-uvicorn", daemon=True)
    watchdog = threading.Timer(TIMEOUT, runtime.expire)
    watchdog.daemon = True
    child_env = {
        "PATH": "/usr/bin:/bin", "HOME": str(root / "home"), "TMPDIR": str(root), "LC_ALL": "C",
        "NO_PROXY": "*", "no_proxy": "*", "PALANTIR_INTEGRATION_ROOT": str(root),
        "PALANTIR_INTEGRATION_PHOTO": str(photo), "PALANTIR_INTEGRATION_PORT": str(port),
        "PALANTIR_INTEGRATION_CURL": curl,
    }
    if sidecar_case:
        child_env["PALANTIR_INTEGRATION_SIDECAR"] = sidecar_case
    if snapshot_probe_case:
        child_env["PALANTIR_INTEGRATION_SNAPSHOT_PROBE"] = snapshot_probe_case
    if readback_delay is not None:
        child_env["PALANTIR_INTEGRATION_READBACK_DELAY"] = str(readback_delay)
    runtime.worker_command, runtime.worker_env = [lua, str(LUA_FIXTURE)], child_env
    thread.start()
    watchdog.start()
    try:
        started_by = time.monotonic() + 4
        while not uv_server.started and thread.is_alive() and time.monotonic() < started_by:
            time.sleep(.01)
        assert uv_server.started and not thread_errors, thread_errors
        runtime.start_worker()
        runtime.mcp = server_module.create_server(replace(settings, log_dir=root / "mcp-logs"))
        yield runtime
    finally:
        try:
            if runtime.process is not None and runtime.process.poll() is None:
                runtime.stop()
        finally:
            runtime.kill_worker(signal.SIGKILL)
            for process in runtime.workers:
                process.wait(timeout=1)
            uv_server.should_exit = True
            thread.join(timeout=2)
            if thread.is_alive():
                uv_server.force_exit = True
                thread.join(timeout=1)
            listener.close()
            watchdog.cancel()
            watchdog.join(timeout=1)
            try:
                assert not thread.is_alive(), "Uvicorn thread leaked"
                assert not thread_errors, thread_errors
                assert not runtime.timed_out.is_set(), "integration exceeded 20 seconds"
                files = {p.name: p.read_bytes() for p in photo.parent.iterdir()}
                assert files == expected_files
                if catalog is not None:
                    assert catalog.read_bytes() == b""
                for guard in guards:
                    guard.assert_not_called()
            finally:
                shutil.rmtree(root)


async def develop(session, action, **kwargs):
    result = await session.call_tool("develop", {"action": action, **kwargs})
    payload = result.structuredContent
    assert payload == json.loads(result.content[0].text), result
    assert result.isError is (payload.get("ok") is not True), result
    return payload


async def connected(session, runtime, instance_id=None):
    assert isinstance(session, ClientSession)
    tools = {tool.name: tool for tool in (await session.list_tools()).tools}
    assert "develop" in tools and tools["develop"].annotations.openWorldHint is False
    while True:
        assert runtime.process.poll() is None, runtime.output()
        status = await develop(session, "status")
        assert status["ok"], status
        if status["connected"] and (instance_id is None or status["instance_id"] == instance_id):
            return status
        await anyio.sleep(.02)


def assert_snapshot(snapshot, runtime, initial=True):
    assert snapshot["path"] == str(runtime.photo)
    assert snapshot["catalog_id"] == str(runtime.root / "dummy.lrcat")
    assert snapshot["expected_token"] and snapshot["instance_id"]
    assert snapshot["settings"]["Nested"] == {
        "masks": [{"amount": 7, "enabled": True, "points": [0, .5, 1]}], "label": "fixture only",
    }
    assert snapshot["settings"]["ToneCurvePV2012"] == [[0, 0], [128, 120], [255, 255]]
    assert snapshot["settings"]["ProcessVersion"] == "15.4"
    if initial:
        assert snapshot["photo_id"] == "master-1" and snapshot["is_virtual_copy"] is False
        assert snapshot["copy_name"] == ""
        assert snapshot["lastEditTime"] == 1700000000 and snapshot["editCount"] == 7
    if runtime.photo.suffix.upper() in {".NEF", ".CR3", ".DNG"}:
        assert set(snapshot["params"]) == {
            "Exposure2012", "Contrast2012", "Highlights2012", "Shadows2012", "Whites2012",
            "Blacks2012", "Clarity2012", "Sharpness", "Temp", "Tint", "Vibrance",
            "Saturation", "Texture",
        }
        if initial:
            assert snapshot["params"]["Temp"] == snapshot["settings"]["Temperature"] == 5500
            assert snapshot["params"]["Tint"] == snapshot["settings"]["Tint"] == 10
    else:
        assert "Temp" not in snapshot["params"] and "Tint" not in snapshot["params"]
        assert snapshot["settings"]["IncrementalTemperature"] == 12
        assert snapshot["settings"]["IncrementalTint"] == -4


async def start_owned_workbench(session, runtime, before, rid):
    """Explicit empty-patch public start; never manufacture executor ownership."""
    result = await session.call_tool("workbench", {
        "action": "start", "path": str(runtime.photo), "session_id": rid,
        "request_id": rid, "expected_token": before["expected_token"], "mode": "working",
    })
    reply = result.structuredContent
    assert reply == json.loads(result.content[0].text)
    assert result.isError is False and reply["ok"] is True, reply
    assert reply["changed"] is reply["sdk_verified"] is True
    assert reply["history_verified"] is reply["preview_verified"] is False
    assert reply["snapshot"]["settings"] == before["settings"]
    assert reply["snapshot"]["photo_id"] != before["photo_id"]
    assert reply["snapshot"]["is_virtual_copy"] is True
    assert reply["evidence"]["write_targets"] == []
    assert reply["workbench"] == {
        "session_id": rid, "candidate_id": "main", "version": 0,
        "kind": "working", "immutable": False, "operation": "start",
    }
    assert json.loads(Path(reply["backup_path"]).read_text()) == before
    job = runtime.http.app.state.bridge.jobs[rid]
    assert job["action"] == "work_apply" and job["params"] == {}
    return reply


def assert_policy_result(runtime, outcome, operation):
    """A real claimed Lua failure, durably bound to the original request ID."""
    assert outcome == {
        "ok": False, "code": "raw_vc_controller_write_blocked", "may_have_written": False,
        "path": str(runtime.photo), "request_id": operation,
    }
    service = runtime.http.app.state.bridge
    job = service.jobs[operation]
    assert job["claimed"] is True and job["state"] == "done"
    assert job["response"] | {"path": str(runtime.photo), "request_id": operation} == outcome
    name = sha256(operation.encode("utf-8")).hexdigest() + ".json"
    assert json.loads((service.store.jobs / name).read_text())["job"] == job
    assert not (service.store.backups / name).exists()
    assert "backup_path" not in job
    claimed = [e["response"]["job"] for e in runtime.http.entries
               if e["route"] == "/bridge/poll" and e["response"].get("job")
               and e["response"]["job"]["request_id"] == operation]
    assert len(claimed) == 1 and claimed[0]["params"] == job["params"]
    assert not any(e["route"] == "/bridge/prepare"
                   and e["request"]["request_id"] == operation for e in runtime.http.entries)


def assert_policy_evidence(evidence, operation):
    polls = [h for h in evidence["http"] if h["route"] == "poll"
             and (json.loads(h["response"]).get("job") or {}).get("request_id") == operation]
    posts = [h for h in evidence["http"] if h["route"] == "result"
             and h["request"]["request_id"] == operation]
    assert len(polls) == len(posts) == 1
    low, high = polls[0]["seq"], posts[0]["seq"]
    assert posts[0]["request"]["result"] == {
        "ok": False, "code": "raw_vc_controller_write_blocked", "may_have_written": False}
    assert posts[0]["status"] == 200
    assert not any(h["route"] == "prepare" and low < h["seq"] < high for h in evidence["http"])
    for field in ("sets", "selection_events", "copy_events", "module_events"):
        assert not any(low < event["seq"] < high for event in evidence[field]), field


def assert_execution(runtime, before, applied, expected_sets, *, setup=None):
    evidence = runtime.stop()
    assert applied["ok"] and applied["changed"], applied
    assert applied["sdk_verified"] is True, applied
    assert applied["history_verified"] is applied["preview_verified"] is False
    after = applied["snapshot"]
    assert_snapshot(after, runtime, initial=False)
    assert evidence["master"] == evidence["initial_master"]
    initial = setup[0] if setup else before
    assert evidence["initial_current"] == {k: initial[k] for k in evidence["initial_current"]}
    assert evidence["copies"] == 1 and evidence["prepare_acks"] == (2 if setup else 1)
    assert evidence["work_copies"] == [*evidence["initial_copies"], evidence["current"]]
    assert after["is_virtual_copy"] is True
    if setup:
        started = setup[1]
        assert before == started["snapshot"]
        assert after["photo_id"] == before["photo_id"] != initial["photo_id"]
        assert after["copy_name"] == before["copy_name"]
        assert started["evidence"]["write_targets"] == []
        assert json.loads(Path(started["backup_path"]).read_text()) == initial
    else:
        assert after["photo_id"] != before["photo_id"]
        assert after["copy_name"] == "Palantir Work " + applied["request_id"]
    assert evidence["current"] == {k: after[k] for k in evidence["current"]}
    assert evidence["current"]["settings"] != evidence["master"]["settings"]
    assert applied["source"] == {k: before[k] for k in ("catalog_id", "photo_id", "path")}
    assert [(s["key"], s["value"]) for s in evidence["sets"]] == expected_sets
    assert all(s["photo_id"] == after["photo_id"] for s in evidence["sets"])
    assert after["editCount"] == before["editCount"] + len(expected_sets)
    assert after["lastEditTime"] > before["lastEditTime"]
    expected_settings = {**before["settings"], **dict(expected_sets)}
    if "Temperature" in dict(expected_sets):
        expected_settings["WhiteBalance"] = "Custom"
    assert after["settings"] == expected_settings
    backup = Path(applied["backup_path"])
    # The product currently names its helper filename(), not storage_name().
    # Independently assert the specified UTF-8 SHA-256 storage contract.
    name = sha256(applied["request_id"].encode("utf-8")).hexdigest() + ".json"
    assert backup == runtime.root / "state/backups" / name
    assert json.loads(backup.read_text()) == before
    assert backup.stat().st_mode & 0o777 == 0o600

    # Prove the settled pair plus the fixed final witness, all actual SDK reads
    # before result POST. The extra witnesses must not replace the settled pair.
    apply_post = next(h for h in evidence["http"] if h["route"] == "result"
                      and h["request"]["request_id"] == applied["request_id"])
    last_set = evidence["sets"][-1]["seq"]
    reads = [r for r in evidence["reads"] if last_set < r["seq"] < apply_post["seq"]
             and r["photo_id"] == after["photo_id"]]
    delay = runtime.worker_env.get("PALANTIR_INTEGRATION_READBACK_DELAY")
    if delay is None:
        assert len(reads) == 4, reads  # Two settled reads + two finalization witnesses.
    else:
        stale_count = round(float(delay) / .05)
        assert len(reads) == stale_count + 4, reads
        assert all(r["settings"] == before["settings"] and r["editCount"] == before["editCount"]
                   and r["lastEditTime"] == before["lastEditTime"] for r in reads[:stale_count])
        reads = reads[stale_count:]
    assert all(r["settings"] == after["settings"] and r["editCount"] == after["editCount"]
               and r["lastEditTime"] == after["lastEditTime"] for r in reads)
    assert any(reads[0]["seq"] < s["seq"] < reads[1]["seq"] and s["seconds"] == .05
               for s in evidence["sleeps"])
    claims = [e["response"]["job"]["request_id"] for e in runtime.http.entries
              if e["route"] == "/bridge/poll" and e["status"] == 200 and e["response"]["job"]]
    assert Counter(claims)[applied["request_id"]] == 1
    return evidence


def assert_unwritten_rejection(runtime, outcome, operation):
    wire = next(e for e in runtime.http.entries if e["route"] == "/bridge/call"
                and e["request"].get("request_id") == operation)
    assert wire["status"] in (400, 409), wire
    assert wire["response"]["code"] == outcome["code"]
    assert wire["response"]["may_have_written"] is False, wire
    assert outcome["may_have_written"] is False, {"bridge": wire["response"], "mcp": outcome}


@pytest.mark.integration
@pytest.mark.anyio
@pytest.mark.parametrize(
    "integration", [(suffix, 0) for suffix in ("NEF", "JPG", "CR3", "DNG", "nef", "cr3", "dng")],
    indirect=True, ids=["raw", "jpeg", "cr3", "dng", "lower-nef", "lower-cr3", "lower-dng"],
)
async def test_real_lua_snapshot_apply_result(integration):
    runtime = integration
    path, operation = str(runtime.photo), "integration-apply"
    raw = runtime.photo.suffix.upper() != ".JPG"
    denials = []
    with anyio.fail_after(runtime.remaining()):
        async with create_connected_server_and_client_session(runtime.mcp) as session:
            await connected(session, runtime)
            snapshot = await develop(session, "snapshot", path=path)
            assert snapshot["ok"], snapshot
            before = snapshot["snapshot"]
            assert_snapshot(before, runtime)
            params = {"Exposure2012": .75, "Highlights2012": -20}
            expected_sets = [("Exposure2012", .75), ("Highlights2012", -20)]
            if raw:
                params["Temp"] = 6000
                expected_sets += [("Temperature", 6000), ("Tint", 10)]
            else:
                for key, value in (("Temp", 6000), ("Tint", 15)):
                    denied = await develop(
                        session, "apply", path=path, request_id="denied-" + key,
                        expected_token=before["expected_token"], params={key: value},
                    )
                    assert denied["ok"] is False and denied["code"] == "invalid_params", denied
                    denials.append((denied, "denied-" + key))
            applied = await develop(session, "apply", path=path, request_id=operation,
                                    expected_token=before["expected_token"], params=params)
            if raw:
                assert_policy_result(runtime, applied, operation)
            else:
                assert applied["ok"], applied
            fetched = await develop(session, "result", path=path, request_id=operation)
            # Same operation must return its durable outcome, not re-run the Lua executor.
            repeated = await develop(session, "apply", path=path, request_id=operation,
                                     expected_token=before["expected_token"], params=params)
        if raw:
            evidence = runtime.stop()
            assert_policy_result(runtime, applied, operation)
            assert_policy_evidence(evidence, operation)
            assert evidence["prepare_acks"] == evidence["copies"] == evidence["selections"] == 0
            assert evidence["sets"] == evidence["work_copies"] == []
            assert evidence["master"] == evidence["initial_master"] == evidence["current"]
            assert evidence["selection"] == evidence["initial_selection"]
            assert evidence["module"] == "library"
            assert list((runtime.root / "state/backups").iterdir()) == []
        else:
            evidence = assert_execution(runtime, before, applied, expected_sets)
        assert repeated == applied
        assert not any(h["request"].get("request_id", "").startswith("denied-")
                       for h in evidence["http"])
        # Keep the new path-bound protocol strict: no legacy query fallback or xfail.
        assert fetched["ok"] is (not raw), fetched
        assert fetched == applied
        assert applied["path"] == path
        calls = [e["request"] for e in runtime.http.entries if e["route"] == "/bridge/call"]
        assert {"action": "result", "path": path, "request_id": operation} in calls
        # Exercise bridge validation directly too, not just the MCP input schema.
        async with httpx.AsyncClient(trust_env=False, timeout=2) as client:
            unbound = await client.post(f"http://127.0.0.1:{runtime.settings.bridge_port}/bridge/call",
                                       headers={"X-Palantir-Client": "mcp"},
                                       json={"action": "result", "request_id": operation})
        assert unbound.status_code == 400 and unbound.json()["code"] == "invalid_request"
        # Retain strict preflight-error semantics, but collect actual apply evidence first.
        for denied, rid in denials:
            assert_unwritten_rejection(runtime, denied, rid)


@pytest.mark.integration
@pytest.mark.anyio
@pytest.mark.parametrize("integration", [
    (suffix, 0, "readback_delay", delay)
    for suffix in ("NEF", "JPG") for delay in (1.9, 2.2, 4.2)
], indirect=True, ids=[f"{suffix}-{delay}s" for suffix in ("nef", "jpg")
                       for delay in (1.9, 2.2, 4.2)])
async def test_real_lua_delayed_readback_keeps_one_setter_and_four_second_deadline(integration):
    runtime = integration
    delay = float(runtime.worker_env["PALANTIR_INTEGRATION_READBACK_DELAY"])
    path, rid = str(runtime.photo), "delayed-apply"
    with anyio.fail_after(runtime.remaining()):
        async with create_connected_server_and_client_session(runtime.mcp) as session:
            await connected(session, runtime)
            initial = await develop(session, "snapshot", path=path)
            assert initial["ok"], initial
            before, setup = initial["snapshot"], None
            if runtime.photo.suffix == ".NEF":
                started = await start_owned_workbench(session, runtime, before, "delayed-start")
                setup, before = (before, started), started["snapshot"]
            args = {"path": path, "request_id": rid, "expected_token": before["expected_token"],
                    "params": {"Exposure2012": 1}}
            reply = await develop(session, "apply", **args)
            assert await develop(session, "result", path=path, request_id=rid) == reply
            assert await develop(session, "apply", **args) == reply
        if delay < 4:
            observed = assert_execution(runtime, before, reply, [("Exposure2012", 1)], setup=setup)
        else:
            assert reply["ok"] is False and reply["code"] == "readback_mismatch", reply
            assert reply["may_have_written"] is True
            assert "snapshot" not in reply and "sdk_verified" not in reply
            assert reply["readback_mismatches"] == {"Exposure2012": {"expected": 1, "actual": 0}}
            observed = runtime.stop()
            assert observed["copies"] == 1 and observed["prepare_acks"] == (2 if setup else 1)
        assert observed["master"] == observed["initial_master"]
        assert observed["readback"]["delay"] == delay
        assert observed["readback"]["virtual_settle_time"] is True
        assert len(observed["sets"]) == 1
        setter = observed["sets"][0]
        assert (setter["key"], setter["value"]) == ("Exposure2012", 1)
        assert setter["photo_id"] != "master-1"
        post = next(h for h in observed["http"] if h["route"] == "result"
                    and h["request"]["request_id"] == rid)
        reads = [r for r in observed["reads"] if setter["seq"] < r["seq"] < post["seq"]
                 and r["photo_id"] == setter["photo_id"]]
        elapsed = post["time"] - setter["time"]
        if delay < 4:
            assert elapsed == pytest.approx(delay + .05, abs=.001)
            assert elapsed < 4 and (elapsed <= 2) is (delay == 1.9)
            assert len(observed["readback"]["events"]) == 1
            propagated = observed["readback"]["events"][0]
            assert propagated["time"] - setter["time"] == pytest.approx(delay, abs=.001)
            assert setter["seq"] < propagated["seq"] < reads[-4]["seq"] < post["seq"]
        else:
            assert elapsed == pytest.approx(4, abs=.001)
            assert len(reads) == 81
            assert all(r["settings"] == before["settings"] for r in reads)
            assert not any(e["seq"] < post["seq"] for e in observed["readback"]["events"])
        assert sum(e["route"] == "/bridge/poll" and bool(e["response"].get("job"))
                   and e["response"]["job"]["request_id"] == rid
                   for e in runtime.http.entries) == 1


@pytest.mark.integration
@pytest.mark.anyio
@pytest.mark.parametrize("integration", [("NEF", 0)], indirect=True)
@pytest.mark.parametrize("mode", ["work", "version", "replay"])
async def test_real_lua_raw_clone_policy_even_when_source_is_owned(integration, mode):
    runtime = integration
    path = str(runtime.photo)
    client = bridge_module.BridgeClient(runtime.settings)
    with anyio.fail_after(runtime.remaining()):
        async with create_connected_server_and_client_session(runtime.mcp) as session:
            await connected(session, runtime)
            initial = await develop(session, "snapshot", path=path)
            assert initial["ok"], initial
            started = await start_owned_workbench(session, runtime, initial["snapshot"], "owned")
            args = {"path": path, "request_id": "blocked-clone",
                    "expected_token": started["snapshot"]["expected_token"],
                    "params": {"Exposure2012": 1},
                    "workflow": {"mode": mode, "session_id": "clone", "candidate_id": "main",
                                 "version": 0}}
            blocked = await client.call("work_apply", **args)
            if mode == "replay":
                # The existing protocol forbids replay patches even before Lua.
                # Do not bypass/loosen that rule merely to reach controllerCopyPolicy.
                assert blocked == {"ok": False, "code": "invalid_params", "may_have_written": False}
                assert "blocked-clone" not in runtime.http.app.state.bridge.jobs
            else:
                assert_policy_result(runtime, blocked, "blocked-clone")
                assert await client.call("result", path=path, request_id="blocked-clone") == blocked
            assert await client.call("work_apply", **args) == blocked
        observed = runtime.stop()
        if mode == "replay":
            assert not any(h["route"] in {"prepare", "result"}
                           and h["request"].get("request_id") == "blocked-clone"
                           for h in observed["http"])
        else:
            assert_policy_evidence(observed, "blocked-clone")
        claimed_ids = [e["response"]["job"]["request_id"] for e in runtime.http.entries
                       if e["route"] == "/bridge/poll" and e["response"].get("job")]
        assert claimed_ids == [initial["request_id"], "owned"] + (
            [] if mode == "replay" else ["blocked-clone"])
        assert observed["copies"] == observed["prepare_acks"] == 1
        assert observed["sets"] == []
        assert observed["current"] == {k: started["snapshot"][k] for k in observed["current"]}
        assert observed["master"] == observed["initial_master"]
        assert len(observed["work_copies"]) == 1


@pytest.mark.integration
@pytest.mark.anyio
@pytest.mark.parametrize(
    "integration", [("NEF", 0, "snapshot_probe", "available"),
                    ("NEF", 0, "snapshot_probe", "missing-two"),
                    ("NEF", 0, "snapshot_probe", "missing-gate")],
    indirect=True, ids=["six-callable-members", "missing-two-observed-members-pass-a2",
                        "missing-gate-member-fails"],
)
async def test_real_lua_snapshot_probe_readonly_durable_once(integration):
    runtime = integration
    case = runtime.worker_env["PALANTIR_INTEGRATION_SNAPSHOT_PROBE"]
    catalog = runtime.root / "dummy.lrcat"
    path, operation = str(runtime.photo), "integration-snapshot-probe"
    target = {"catalog_id": str(catalog), "photo_id": "master-1", "path": path}
    arguments = {"path": path, "request_id": operation, "target": target}
    request = {"action": "snapshot_probe", **arguments}
    query = {"action": "result", "path": path, "request_id": operation}
    members = dict.fromkeys(("createDevelopSnapshot", "getDevelopSnapshots", "applyDevelopSnapshot",
                            "deleteDevelopSnapshot", "copySettingsForSnapshot", "snapshotName"),
                           "function")
    if case == "missing-two":
        members.update(copySettingsForSnapshot="nil", snapshotName="nil")
    elif case == "missing-gate":
        members["createDevelopSnapshot"] = "nil"
    service = runtime.http.app.state.bridge
    assert runtime.settings.level == Level.READ
    assert runtime.settings.allow_roots == (runtime.photo.parent, catalog)
    assert catalog.is_absolute() and catalog.read_bytes() == b""
    assert service.snapshot_probe_catalog == str(catalog)
    client = bridge_module.BridgeClient(runtime.settings)
    with anyio.fail_after(runtime.remaining()):
        while not (status := await client.call("status"))["connected"]:
            assert runtime.process.poll() is None, runtime.output()
            await anyio.sleep(.02)
        reply = await client.call("snapshot_probe", **arguments)
        # A2 (gate_version=2): the two non-method names are pure observations, so a
        # realistic host with them nil still passes; a missing gate member fails.
        assert reply["ok"] is (case != "missing-gate"), reply
        assert reply["code"] == (
            "ok" if case != "missing-gate" else "snapshot_api_unavailable"), reply
        assert set(reply) == {"ok", "code", "may_have_written", "probe", "path", "request_id"}
        assert reply["may_have_written"] is False
        assert reply["path"] == path and reply["request_id"] == operation

        journal = service.store.jobs / (sha256(operation.encode("utf-8")).hexdigest() + ".json")
        original = journal.read_bytes()
        audit_files = {p: p.read_bytes() for p in runtime.settings.log_dir.glob("audit-*.jsonl")}
        assert audit_files
        assert await client.call(**query) == reply
        assert await client.call("snapshot_probe", **arguments) == reply
        evidence = runtime.stop()  # Same worker stays alive through the query and duplicate ID.
        assert journal.read_bytes() == original
        assert {p: p.read_bytes()
                for p in runtime.settings.log_dir.glob("audit-*.jsonl")} == audit_files
        stored = json.loads(original)["job"]
        assert stored == service.jobs[operation]
        assert stored["state"] == "done" and stored["claimed"] is True
        assert stored["request"] == request and stored["target"] == target
        assert stored["response"] | {"path": path, "request_id": operation} == reply
        assert stored["baseline"] is stored["token_expires"] is None
        assert stored["changes"] == {} and "expected_token" not in stored
        assert "backup_path" not in stored
        assert service.cache is service.cache_request_id is service.mask_capabilities is None
        assert service.active is None and set(service.jobs) == {operation}
        assert list(service.store.jobs.iterdir()) == [journal]
        assert list(service.store.backups.iterdir()) == []

        # Six observed names are capability evidence only, never verified snapshot
        # contents. One plain Lua {} must stay one return value [{}], not [], [[]], or [null].
        probe = reply["probe"]
        assert probe == {"phase": "capability", "gate_version": 2, "target": target,
                         "members": members,
                         "listing": {"status": "returned", "return_count": 1,
                                     "types": ["table"], "values": [{}]},
                         "settings": evidence["initial_master"]["settings"],
                         "mutation_performed": False, "content_verified": False}
        assert probe["mutation_performed"] is probe["content_verified"] is False
        audit = [json.loads(line) for p in sorted(audit_files)
                 for line in audit_files[p].splitlines()]
        assert [row["status"] for row in audit] == ["started", "observed"]
        assert all(row["event"] == "bridge" and row["action"] == "snapshot_probe"
                   and row["request_id"] == operation and row["path"] == path
                   and row["server_epoch"] == status["server_epoch"] for row in audit)
        assert audit[-1]["probe"] == probe and audit[-1]["code"] == reply["code"]
        assert audit[-1]["may_have_written"] is False
        assert all("expected_token" not in row and "backup_path" not in row for row in audit)

        assert evidence["snapshot_probe"]["case"] == case
        getter_calls = evidence["snapshot_probe"]["calls"]
        assert len(getter_calls) == 1
        getter = getter_calls[0]
        assert getter == {"seq": getter["seq"], "name": "getDevelopSnapshots",
                          "photo_id": "master-1", "argument_count": 0}
        assert evidence["sets"] == []
        assert evidence["copies"] == evidence["selections"] == evidence["prepare_acks"] == 0
        assert evidence["work_copies"] == [] and evidence["module"] == "library"
        assert evidence["master"] == evidence["initial_master"] == evidence["current"]
        assert evidence["selection"] == evidence["initial_selection"]
        assert not any(h["route"] == "prepare" for h in evidence["http"])
        assert len(evidence["reads"]) == 1
        settings_read = evidence["reads"][0]
        assert settings_read["photo_id"] == "master-1"
        assert settings_read["settings"] == probe["settings"]

        calls = [e for e in runtime.http.entries if e["route"] == "/bridge/call"
                 and e["request"]["action"] != "status"]
        assert [e["request"] for e in calls] == [request, query, request]
        assert all(e["status"] == 200 and e["response"] == reply for e in calls)
        envelope = {"protocol": 1, "instance_id": status["instance_id"],
                    "server_epoch": status["server_epoch"], "request_id": operation}
        claims = [e["response"]["job"] for e in runtime.http.entries
                  if e["route"] == "/bridge/poll" and e["response"].get("job")]
        assert claims == [{**envelope, **request}]
        posts = [h for h in evidence["http"] if h["route"] == "result"]
        assert len(posts) == 1
        assert posts[0]["request"] == {**envelope, "result": stored["response"]}
        assert posts[0]["status"] == 200 and json.loads(posts[0]["response"]) == {"ok": True}
        assert getter["seq"] < settings_read["seq"] < posts[0]["seq"]


@pytest.mark.integration
@pytest.mark.anyio
@pytest.mark.parametrize(
    "integration", [("NEF", 1), ("NEF", 2)], indirect=True,
    ids=["lost-single-ack", "lost-ack-backoff"],
)
async def test_lost_ack_retries_result_not_sets_and_heartbeat_does_not_claim(integration):
    runtime = integration
    path, operation = str(runtime.photo), "lost-ack-apply"
    with anyio.fail_after(runtime.remaining()):
        async with create_connected_server_and_client_session(runtime.mcp) as session:
            await connected(session, runtime)
            first = await develop(session, "snapshot", path=path)
            assert first["ok"], first
            before = first["snapshot"]
            runtime.http.lost_acks = 0  # Setup ACK is not the ACK under test.
            started = await start_owned_workbench(session, runtime, before, "lost-ack-start")
            setup, before = (before, started), started["snapshot"]
            runtime.http.lost_acks = runtime.http.initial_lost_acks
            # Hold each fake 503 until `following` is durably queued, so the
            # worker's ready=false heartbeat deterministically observes it.
            runtime.http.hold_suppressed_acks = True
            applied = await develop(
                session, "apply", path=path, request_id=operation,
                expected_token=before["expected_token"], params={"Exposure2012": 1},
            )
            assert applied["ok"], applied
            # Submit while the worker still owes its ACK retry. It must heartbeat,
            # not claim and lose this second job while the previous result is pending.
            following = await develop(session, "snapshot", path=path)
            fetched = await develop(session, "result", path=path, request_id=operation)
            while not runtime.http.ack_recovered.is_set():
                assert runtime.process.poll() is None, runtime.output()
                await anyio.sleep(.02)
        evidence = assert_execution(runtime, before, applied, [("Exposure2012", 1)], setup=setup)
        attempts = [h for h in evidence["http"] if h["route"] == "result"
                    and h["request"]["request_id"] == operation]
        lost_acks = runtime.http.initial_lost_acks
        assert len(attempts) == lost_acks + 1 and len({h["body"] for h in attempts}) == 1
        assert [h["status"] for h in attempts] == [503] * lost_acks + [200]
        heartbeats = [e for e in runtime.http.entries if e["route"] == "/bridge/poll"
                      and e["request"].get("ready") is False]
        if lost_acks > 1:
            assert heartbeats, "Lua must advertise ready=false while its result ACK is pending"
            assert any(e["queued_before_poll"] == following["request_id"] for e in heartbeats)
        assert all(e["status"] == 200 and e["response"]["job"] is False for e in heartbeats)
        assert following["ok"], following
        assert following["snapshot"]["settings"] == applied["snapshot"]["settings"]
        assert following["snapshot"]["photo_id"] == applied["snapshot"]["photo_id"]
        assert following["snapshot"]["expected_token"] != applied["snapshot"]["expected_token"]
        assert fetched == applied and fetched["path"] == path


@pytest.mark.integration
@pytest.mark.anyio
@pytest.mark.parametrize(
    "integration", [("NEF", 0, "reconnect"), ("JPG", 0, "reconnect")], indirect=True,
    ids=["raw-worker-reconnect", "jpeg-worker-reconnect"],
)
async def test_worker_restart_preserves_catalog_and_requires_expired_session(integration):
    runtime = integration
    path = str(runtime.photo)
    # Case-distinct IDs also exercise the case-insensitive-volume filename fix.
    operation, next_operation = "Reconnect-Apply", "reconnect-apply"
    clock = runtime.session_clock
    assert isinstance(clock, SessionClock)
    with anyio.fail_after(runtime.remaining()):
        async with create_connected_server_and_client_session(runtime.mcp) as session:
            original_status = await connected(session, runtime)
            first = await develop(session, "snapshot", path=path)
            assert first["ok"], first
            before = first["snapshot"]
            assert_snapshot(before, runtime)
            setup = None
            if runtime.photo.suffix == ".NEF":
                started = await start_owned_workbench(session, runtime, before, "reconnect-start")
                setup, before = (before, started), started["snapshot"]
            arguments = {"path": path, "request_id": operation,
                         "expected_token": before["expected_token"], "params": {"Exposure2012": .5}}
            applied = await develop(session, "apply", **arguments)
            assert applied["ok"], applied
            # Latest token from apply's response, not its already-consumed input token.
            old_token = applied["snapshot"]["expected_token"]
            previous = assert_execution(runtime, before, applied, [("Exposure2012", .5)],
                                        setup=setup)
            assert previous["restored"] is False
            start = len(runtime.http.entries)
            assert runtime.restart_worker() == previous
            assert len(runtime.workers) == 2 and runtime.workers[0].returncode == 0
            assert runtime.workers[0].pid != runtime.workers[1].pid

            async def next_generation_poll():
                while True:
                    assert runtime.process.poll() is None, runtime.output()
                    for entry in runtime.http.entries[start:]:
                        if (entry["route"] == "/bridge/poll" and entry["poll_clock"] == clock()
                                and entry["request"]["instance_id"] != before["instance_id"]):
                            return entry
                    await anyio.sleep(.02)

            # These are actual HTTP polls from the new Lua process, not handcrafted calls.
            # Freeze/advance only the service's injected clock; lease rejection at exactly
            # five seconds is intentional: the implementation requires age > 5.
            for advance in (0, 5):
                clock.advance(advance)
                rejected_poll = await next_generation_poll()
                assert rejected_poll["status"] == 409, rejected_poll
                assert rejected_poll["response"]["code"] == "session_busy", rejected_poll
                still_old = await develop(session, "status")
                assert still_old["connected"] is True
                assert still_old["instance_id"] == before["instance_id"]
                assert still_old["server_epoch"] == original_status["server_epoch"]
            new_instance = rejected_poll["request"]["instance_id"]
            assert new_instance != before["instance_id"]
            clock.advance(1)  # Six virtual session seconds, not six seconds of wall-clock sleep.
            accepted_poll = await next_generation_poll()
            assert accepted_poll["status"] == 200 and accepted_poll["response"]["job"] is False
            assert accepted_poll["request"]["instance_id"] == new_instance
            new_status = await connected(session, runtime, instance_id=new_instance)
            assert new_status["server_epoch"] == original_status["server_epoch"]

            # A finished request is still queryable/idempotent across worker generations.
            assert await develop(session, "result", path=path, request_id=operation) == applied
            assert await develop(session, "apply", **arguments) == applied
            # Reject the previous generation's still-unexpired latest token BEFORE
            # issuing a new snapshot, so token replacement cannot hide a takeover bug.
            before_refresh_denied = await develop(
                session, "apply", path=path, request_id="reconnect-old-generation",
                expected_token=old_token, params={"Exposure2012": 1},
            )
            assert before_refresh_denied["ok"] is False
            assert before_refresh_denied["code"] == "stale_token", before_refresh_denied
            refreshed = await develop(session, "snapshot", path=path)
            assert refreshed["ok"], refreshed
            new_before = refreshed["snapshot"]
            assert new_before["instance_id"] == new_instance
            assert new_before["expected_token"] != old_token
            assert_snapshot(new_before, runtime, initial=False)
            assert {k: new_before[k] for k in previous["current"]} == previous["current"]
            denied = await develop(
                session, "apply", path=path, request_id="reconnect-stale-token",
                expected_token=old_token, params={"Exposure2012": 1},
            )
            assert denied["ok"] is False and denied["code"] == "stale_token", denied
            next_setup = None
            if setup:
                # Catalog data survives; executor ownership does not. A persisted
                # PLNT name must not make this generation's RAW write safe.
                blocked_args = {"path": path, "request_id": "reconnect-unowned",
                                "expected_token": new_before["expected_token"],
                                "params": {"Exposure2012": 1}}
                blocked = await develop(session, "apply", **blocked_args)
                assert_policy_result(runtime, blocked, "reconnect-unowned")
                assert await develop(session, "apply", **blocked_args) == blocked
                assert await develop(session, "result", path=path,
                                     request_id="reconnect-unowned") == blocked
                fresh = await develop(session, "snapshot", path=path)
                assert fresh["ok"], fresh
                started = await start_owned_workbench(
                    session, runtime, fresh["snapshot"], "reconnect-start-next")
                next_setup, new_before = (fresh["snapshot"], started), started["snapshot"]
            changed = await develop(
                session, "apply", path=path, request_id=next_operation,
                expected_token=new_before["expected_token"], params={"Exposure2012": 1},
            )
            assert changed["ok"], changed
            assert await develop(session, "result", path=path, request_id=next_operation) == changed
            assert await develop(session, "result", path=path, request_id=operation) == applied
        evidence = assert_execution(runtime, new_before, changed, [("Exposure2012", 1)],
                                    setup=next_setup)
        if setup:
            assert_policy_evidence(evidence, "reconnect-unowned")
        assert evidence["restored"] is True
        assert evidence["initial_master"] == evidence["master"] == previous["master"]
        assert evidence["initial_current"] == previous["current"]
        assert evidence["initial_copies"] == previous["work_copies"]
        assert evidence["work_copies"] == [*previous["work_copies"], evidence["current"]]
        assert changed["snapshot"]["photo_id"] != applied["snapshot"]["photo_id"]
        assert evidence["copies"] + previous["copies"] == 2
        assert len(evidence["sets"]) + len(previous["sets"]) == 2
        extra = ({"reconnect-unowned", fresh["request_id"], "reconnect-start-next"}
                 if setup else set())
        assert {h["request"]["request_id"] for h in evidence["http"] if h["route"] == "result"} == {
            refreshed["request_id"], next_operation,
        } | extra
        claims = Counter(e["response"]["job"]["request_id"] for e in runtime.http.entries
                         if e["route"] == "/bridge/poll" and e["status"] == 200
                         and e["response"]["job"])
        expected_claims = {first["request_id"], operation, refreshed["request_id"], next_operation}
        if setup:
            expected_claims |= extra | {"reconnect-start"}
        assert claims == Counter(dict.fromkeys(expected_claims, 1))
        assert applied["backup_path"] != changed["backup_path"]
        backup_ids = {operation, next_operation}
        if setup:
            backup_ids |= {"reconnect-start", "reconnect-start-next"}
        assert {p.name for p in (runtime.root / "state/backups").iterdir()} == {
            sha256(rid.encode("utf-8")).hexdigest() + ".json" for rid in backup_ids
        }
        assert json.loads(Path(applied["backup_path"]).read_text()) == before
        assert json.loads(Path(changed["backup_path"]).read_text()) == new_before
        # A validator regression must still fail this case, without masking reconnect evidence.
        assert_unwritten_rejection(runtime, before_refresh_denied, "reconnect-old-generation")
        assert_unwritten_rejection(runtime, denied, "reconnect-stale-token")


@pytest.mark.integration
@pytest.mark.anyio
@pytest.mark.parametrize("integration", [
    ("NEF", 0, "sidecar", "five"), ("CR3", 0, "sidecar", "nil"),
    ("NEF", 0, "sidecar", "throw"), ("NEF", 0, "sidecar", "selection"),
    ("NEF", 0, "sidecar", "catalog"), ("NEF", 0, "sidecar", "settings"),
    ("NEF", 0, "sidecar", "virtual"), ("NEF", 0, "sidecar", "format"),
    ("NEF", 0, "sidecar", "outside"),
], indirect=True)
async def test_real_lua_sidecar_snapshot_independent_readonly_client(integration):
    runtime = integration
    case = runtime.worker_env["PALANTIR_INTEGRATION_SIDECAR"]
    client = bridge_module.BridgeClient(runtime.settings)
    with anyio.fail_after(runtime.remaining()):
        while not (status := await client.call("status"))["connected"]:
            assert runtime.process.poll() is None, runtime.output()
            await anyio.sleep(.02)
        requested = str(runtime.photo.parent / "selected-2.CR3")
        reply = await client.call("sidecar_snapshot", path=requested)
        assert reply["may_have_written"] is False, reply
        assert reply["path"] == requested
        assert await client.call("result", path=requested, request_id=reply["request_id"]) == reply
        service = runtime.http.app.state.bridge
        assert service.cache is None
        assert not list(service.store.backups.iterdir())
        if case in {"five", "nil", "throw"}:
            assert reply["ok"], reply
            assert set(reply) == bridge_module.SIDECAR_KEYS | {"path", "request_id"}
            assert reply["primary_photo_id"] == "master-1"
            assert reply["instance_id"] == status["instance_id"]
            assert len(reply["photos"]) == 5
        else:
            assert reply["code"] == {
                "selection": "snapshot_unstable", "catalog": "snapshot_unstable",
                "settings": "snapshot_unstable", "virtual": "snapshot_invalid",
                "format": "snapshot_invalid", "outside": "unknown_outcome",
            }[case], reply
            assert "photos" not in reply
        evidence = runtime.stop()
        assert evidence["sets"] == [] and evidence["copies"] == evidence["prepare_acks"] == 0
        assert evidence["module"] == "library" and evidence["master"] == evidence["initial_master"]
        assert not any(h["route"] == "prepare" for h in evidence["http"])
        claims = [e["response"]["job"] for e in runtime.http.entries
                  if e["route"] == "/bridge/poll" and e["response"].get("job")]
        assert len(claims) == 1 and claims[0]["action"] == "sidecar_snapshot"
        if reply["ok"]:
            assert evidence["selection"] == evidence["initial_selection"]
            for index, photo in enumerate(reply["photos"], 1):
                assert set(photo) == bridge_module.SIDECAR_PHOTO_KEYS
                assert photo["photo_id"] == f"master-{index}"
                assert photo["catalog_id"] == str(runtime.root / "dummy.lrcat")
                assert photo["settings"] == evidence["selection"][index - 1]["settings"]
                assert photo["metadata_status"] == (
                    "unknown" if case in {"nil", "throw"} or index == 1
                    else "opaque fixture status")
                reads = [r for r in evidence["reads"] if r["photo_id"] == photo["photo_id"]]
                assert len(reads) == 2 and all(r["settings"] == photo["settings"] for r in reads)
                assert any(reads[0]["seq"] < s["seq"] < reads[1]["seq"] and s["seconds"] == .05
                           for s in evidence["sleeps"])
        if case == "outside":
            assert any(e["route"] == "/bridge/result"
                       and e["response"].get("code") == "invalid_path"
                       for e in runtime.http.entries)
