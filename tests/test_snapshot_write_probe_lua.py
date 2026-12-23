"""Real ASGI bridge + persistent Lua executor/JSON, with only the SDK mocked.

No Lightroom, TCP listener, port 8766, image parsing or real catalog database.
The two empty files satisfy the real Python path policy, not SDK compatibility.
"""

import asyncio
import copy
import json
import shutil
import socket
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest
from test_bridge import (
    LR,
    PORT,
    audit_records,
    call,
    claim,
    envelope,
    filename,
    finish,
    poll,
    running,
)
from test_snapshot_probe import METHODS
from test_snapshot_probe import arguments as capability_arguments
from test_snapshot_write_probe import ALL, args

from palantir_mcp import bridge

REPOSITORY = Path(__file__).resolve().parents[1]
RUNNER = REPOSITORY / "tests/lua/snapshot_write_probe_integration.lua"
ACTION = "snapshot_write_probe"
pytestmark = pytest.mark.anyio


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    guards = []
    for owner, names in ((socket.socket, ("connect", "connect_ex", "bind")),
                         (socket, ("getaddrinfo",)), (bridge.uvicorn, ("run",))):
        for name in names:
            guard = Mock(side_effect=AssertionError(f"no sockets/servers allowed: {name}"))
            monkeypatch.setattr(owner, name, guard)
            guards.append(guard)
    yield
    for guard in guards:
        guard.assert_not_called()


@pytest.fixture
def catalog(tmp_path):
    path = tmp_path.resolve() / "photos/discardable.lrcat"
    path.parent.mkdir()
    path.touch()
    return str(path)


def exact(actual, expected):
    """JSON equality that cannot conflate false/0, null/{}, or []/{}."""
    assert json.dumps(actual, sort_keys=True, allow_nan=False) == json.dumps(
        expected, sort_keys=True, allow_nan=False)


class LuaWorker:
    def __init__(self, process):
        self.process = process

    async def exchange(self, command):
        async with asyncio.timeout(5):
            self.process.stdin.write(bridge.encoded(command) + b"\n")
            await self.process.stdin.drain()
            raw = await self.process.stdout.readline()
        assert raw.endswith(b"\n"), f"Lua exited without a JSON line: {raw!r}"
        return raw, bridge.decode(raw)

    async def state(self):
        _, state = await self.exchange({"command": "state"})
        return state


@asynccontextmanager
async def lua_worker(tmp_path, request, kind):
    executable = shutil.which("luajit")
    assert executable, "luajit is required; these integration cases must not silently skip"
    stderr_path = tmp_path / "snapshot-write-probe-lua.stderr"
    failed = False
    with stderr_path.open("wb") as stderr:
        process = await asyncio.create_subprocess_exec(
            executable, str(RUNNER), kind, cwd=REPOSITORY, env={"LC_ALL": "C"},
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=stderr,
            limit=bridge.MAX_BODY * 2,
        )
        try:
            yield LuaWorker(process)
        except BaseException:
            failed = True
            raise
        finally:
            # EOF exits the permanent runner. Escalate only if it does not exit;
            # reap even on assertion failure, timeout, cancellation or broken pipe.
            process.stdin.close()
            try:
                await asyncio.wait_for(process.wait(), 1)
            except TimeoutError:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), 1)
                except TimeoutError:
                    process.kill()
                    await process.wait()
            stderr.flush()
            diagnostic = stderr_path.read_text(errors="replace")
            if failed or process.returncode != 0 or diagnostic:
                request.node.add_report_section("call", "Lua stderr", diagnostic or "(empty)")
            if not failed:
                assert process.returncode == 0, diagnostic
                assert diagnostic == "", diagnostic
    if not failed:
        stderr_path.unlink()  # Keep the temporary diagnostic only on failure.


@dataclass
class Receipt:
    action: str
    arguments: dict
    job: dict
    raw: bytes
    result: dict
    public: dict


async def execute_claim(env, worker, action, arguments, sdk=None):
    """Never fabricate a worker result: claim -> Lua stdin/stdout -> real ACK."""
    task, job = await claim(env, action, **arguments)
    try:
        stored = env.service.store.load()[job["request_id"]]
        assert stored["state"] == "claimed" and stored["claimed"] is True
        exact(stored["request"], {"action": action, **arguments})
        command = {"command": "job", "job": job}
        if sdk is not None:
            command["sdk"] = sdk  # Test-only SDK input, never a field in the real job.
        raw, payload = await worker.exchange(command)
        result = payload["result"]
        exact(payload, envelope(job, result=result))
        ack = await env.client.post("/bridge/result", headers=LR | {
            "Content-Type": "application/json"}, content=raw)
        assert ack.status_code == 200 and ack.json() == {"ok": True}, (
            f"Lua result rejected by real bridge: {ack.text}\n{raw.decode()}")
        public = (await task).json()
        exact(public, result | {"path": arguments["path"], "request_id": job["request_id"]})
        return Receipt(action, copy.deepcopy(arguments), job, raw, result, public)
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def capability(env, worker, catalog):
    receipt = await execute_claim(
        env, worker, "snapshot_probe", capability_arguments(env, catalog, "cap-1"))
    assert receipt.result["ok"] is True, receipt.result
    probe = receipt.result["probe"]
    assert probe["members"] == dict.fromkeys(METHODS, "function")
    assert probe["gate_version"] == 2
    assert probe["listing"] == {
        "status": "returned", "return_count": 1, "types": ["table"], "values": [[]]}
    assert probe["mutation_performed"] is probe["content_verified"] is False
    state = await worker.state()
    assert state["executed"] == 1 and state["calls"] == []
    assert state["capabilities"] == ["cap-1"] and state["origins"] == state["seen"] == []
    exact(state["target"], receipt.job["target"])
    assert state["instance_id"] == receipt.job["instance_id"]
    assert state["epoch"] == receipt.job["server_epoch"]
    exact(probe["settings"], state["initial_settings"])
    return receipt


async def client_receipt(env, receipt, monkeypatch):
    real_client = httpx.AsyncClient
    requests = []

    async def observed(request):
        assert request.url.host == "127.0.0.1" and request.url.port == PORT != 8766
        assert request.url.path == "/bridge/call"
        requests.append(json.loads(request.content))

    def asgi_client(**kwargs):
        return real_client(transport=httpx.ASGITransport(app=env.app),
                           event_hooks={"request": [observed]}, **kwargs)

    # Inject only transport, not response bytes or validation. Both client calls
    # stream responses from this same real ASGI app and durable service.
    with monkeypatch.context() as patch:
        patch.setattr(bridge.httpx, "AsyncClient", asgi_client)
        client = bridge.BridgeClient(replace(env.settings, bridge_port=PORT))
        exact(await client.call(receipt.action, **receipt.arguments), receipt.public)
        query = {"path": receipt.arguments["path"], "request_id": receipt.job["request_id"]}
        exact(await client.call("result", **query), receipt.public)
    exact(requests, [{"action": receipt.action, **receipt.arguments},
                     {"action": "result", **query}])


def disk_bytes(env):
    directories = (env.service.store.jobs, env.settings.log_dir)
    return {str(path): path.read_bytes() for directory in directories
            for path in directory.iterdir() if path.is_file()}


def stored_receipt(env, receipt):
    rid = receipt.job["request_id"]
    stored = env.service.store.load()[rid]
    exact(stored, json.loads((env.service.store.jobs / filename(rid)).read_bytes())["job"])
    exact(stored["response"], receipt.result)
    exact(stored["request"], {"action": receipt.action, **receipt.arguments})
    assert stored["fingerprint"] == bridge.digest(stored["request"])
    assert stored["state"] == "done" and stored["claimed"] is True
    assert stored["baseline"] is stored["token_expires"] is None and stored["changes"] == {}
    assert "backup_path" not in stored


async def durable_once(env, worker, receipt, monkeypatch, audit_status="observed"):
    stored_receipt(env, receipt)
    before, state = disk_bytes(env), await worker.state()
    for _ in range(2):
        assert (await finish(env, receipt.job, receipt.result)).json() == {"ok": True}
    # Also replay the identical original Lua bytes, not a synthesized outcome.
    ack = await env.client.post("/bridge/result", headers=LR | {
        "Content-Type": "application/json"}, content=receipt.raw)
    assert ack.json() == {"ok": True}
    exact((await call(env, receipt.action, **receipt.arguments)).json(), receipt.public)
    exact((await call(env, "result", path=receipt.arguments["path"],
                      request_id=receipt.job["request_id"])).json(), receipt.public)
    await client_receipt(env, receipt, monkeypatch)
    assert (await poll(env)).json()["job"] is False
    assert disk_bytes(env) == before  # Neither journal nor audit is written twice.
    exact(await worker.state(), state)  # No extra executor or SDK call.
    assert env.service.active is None
    assert env.service.cache is env.service.cache_request_id is None
    assert env.service.mask_capabilities is None
    assert list(env.service.store.backups.iterdir()) == []
    records = [row for row in audit_records(env.settings.log_dir.parent)
               if row["request_id"] == receipt.job["request_id"]]
    assert [row["status"] for row in records] == ["started", audit_status]
    evidence = "probe" if receipt.action == "snapshot_probe" else "write_probe"
    if evidence in receipt.result:
        exact(records[-1][evidence], receipt.result[evidence])


async def restarted(tmp_path, catalog, worker, receipts, monkeypatch):
    state = await worker.state()
    async with running(tmp_path, snapshot_probe_catalog=catalog,
                       snapshot_write_probe_allow=ALL, wait=3) as env:
        assert env.service.epoch != receipts[0].job["server_epoch"]
        original = disk_bytes(env)
        for receipt in receipts:
            stored_receipt(env, receipt)
            exact((await call(env, "result", path=receipt.arguments["path"],
                              request_id=receipt.job["request_id"])).json(), receipt.public)
            await client_receipt(env, receipt, monkeypatch)
            rejected = await finish(env, receipt.job, receipt.result)
            assert rejected.status_code == 409 and rejected.json()["code"] == "session_mismatch"
        assert (await poll(env)).json()["job"] is False
        assert disk_bytes(env) == original
        exact(await worker.state(), state)


def untouched(env, catalog, state):
    assert state["prepares"] == state["copies"] == state["sets"] == 0
    assert state["module"] == "library" and state["latest_is_nil"] is True
    exact(state["settings"], state["initial_settings"])
    forbidden = {"prepare", "create:before", "select:before", "module:switch", "set:before"}
    assert not forbidden.intersection(state["events"])
    assert Path(env.path).read_bytes() == Path(catalog).read_bytes() == b""
    assert not list(Path(env.path).parent.glob("*.xmp"))
    assert not list(Path(catalog).parent.glob("*.sqlite"))
    assert list(env.service.store.backups.iterdir()) == []


def photo_kind(env, kind):
    if kind == "tiff":
        path = Path(env.path).with_suffix(".tif")
        path.touch()
        env.path = str(path)


@pytest.mark.parametrize("kind", ["raw", "tiff"], ids=["RAW", "TIFF"])
@pytest.mark.parametrize("context", ["task", "catalog_write"])
@pytest.mark.parametrize("operation", ["create", "rollback", "delete"])
async def test_real_lua_single_snapshot_vector_survives_ack_client_and_restart(
        tmp_path, catalog, request, monkeypatch, kind, context, operation):
    async with lua_worker(tmp_path, request, kind) as worker:
        async with running(tmp_path, snapshot_probe_catalog=catalog,
                           snapshot_write_probe_allow=ALL, wait=3) as env:
            photo_kind(env, kind)
            receipts = [await capability(env, worker, catalog)]
            executor = (await worker.state())["executor_sequence"]
            await durable_once(env, worker, receipts[0], monkeypatch)
            if operation != "create":
                origin_args = args(env, catalog, "origin")
                origin_args["call"]["context"] = context
                origin = await execute_claim(env, worker, ACTION, origin_args)
                assert origin.result["ok"] is True, origin.result
                receipts.append(origin)
                await durable_once(env, worker, origin, monkeypatch)
            arguments = args(env, catalog, operation=operation,
                             origin="origin" if operation != "create" else None)
            arguments["call"]["context"] = context
            receipt = await execute_claim(env, worker, ACTION, arguments)
            receipts.append(receipt)
            result = receipt.result
            assert result["ok"] is True and result["may_have_written"] is True, result
            evidence = result["write_probe"]
            assert evidence["content_verified"] is evidence["catalog_verified"] is False
            assert evidence["task_completed_at"] is evidence["catalog_first_visible_at"] is None
            assert evidence["invocation"] == {
                "status": "returned", "return_count": 1, "types": ["nil"], "values": [None]}
            exact(evidence["call"], arguments["call"])
            state = await worker.state()
            assert state["executor_sequence"] == executor and state["executed"] == len(receipts)
            assert state["file_format"] == ("RAW" if kind == "raw" else "TIFF")
            expected_ops = ["create"] + ([operation] if operation != "create" else [])
            assert [item["operation"] for item in state["calls"]] == expected_ops
            assert state["calls"][-1] == {
                "operation": operation, "argument_count": 1,
                "types": ["string" if operation == "create" else "number"],
                "values": [arguments["name"] if operation == "create" else 7]}
            assert state["gates"] == (len(expected_ops) if context == "catalog_write" else 0)
            assert state["path_checks"] and state["capabilities"] == ["cap-1"]
            assert state["seen"] == sorted(item.job["request_id"] for item in receipts[1:])
            if operation == "create":
                assert state["origins"] == ["write-1"]
                assert evidence["before"]["listing"]["values"] == [[]]
            else:
                assert state["origins"] == ["origin"]
                assert arguments["call"]["arguments"] == [{"kind": "snapshot"}]
                exact(evidence["before"], receipts[1].result["write_probe"]["after"])
            assert len(state["entries"]) == (0 if operation == "delete" else 1)
            exact(evidence["after"]["listing"]["values"], [state["entries"]])
            await durable_once(env, worker, receipt, monkeypatch)
            untouched(env, catalog, state)
        await restarted(tmp_path, catalog, worker, receipts, monkeypatch)


@pytest.mark.parametrize("context", ["task", "catalog_write"])
@pytest.mark.parametrize("returns,types,values", [
    ("none", [], []),
    ("nil", ["nil"], [None]),
    ("false", ["boolean"], [False]),
    ("empty-array", ["table"], [[]]),
    ("empty-object", ["table"], [{}]),
    ("many", ["nil", "boolean", "table", "table", "number", "string", "nil", "nil"],
     [None, False, {}, [], 1, "x", None, None]),
    ("throw", [], []),
])
async def test_real_lua_literals_multireturns_and_no_effect_origin(
        tmp_path, catalog, request, monkeypatch, context, returns, types, values):
    async with lua_worker(tmp_path, request, "raw") as worker:
        async with running(tmp_path, snapshot_probe_catalog=catalog,
                           snapshot_write_probe_allow=ALL, wait=3) as env:
            cap = await capability(env, worker, catalog)
            arguments = args(env, catalog)
            arguments["call"] = {"context": context, "arguments": [
                {"kind": "literal", "value": None}, {"kind": "literal", "value": False},
                {"kind": "literal", "value": 1.0}, {"kind": "name"},
                {"kind": "literal", "value": None}]}
            receipt = await execute_claim(env, worker, ACTION, arguments, {"returns": returns})
            result = receipt.result
            assert result["ok"] is (returns != "throw"), result
            assert result["code"] == ("snapshot_write_probe_failed" if returns == "throw" else "ok")
            assert result["may_have_written"] is True
            evidence = result["write_probe"]
            exact(evidence["invocation"], {
                "status": "call_error" if returns == "throw" else "returned",
                "return_count": len(types), "types": types, "values": values})
            # The genuine %.17g Lua codec spells Python's literal 1.0 as 1.
            assert type(receipt.job["call"]["arguments"][2]["value"]) is float
            assert type(evidence["call"]["arguments"][2]["value"]) is int
            assert evidence["call"]["arguments"][2]["value"] == 1
            stored = env.service.store.load()["write-1"]
            assert type(stored["request"]["call"]["arguments"][2]["value"]) is float
            assert stored["fingerprint"] == bridge.digest({"action": ACTION, **arguments})
            state = await worker.state()
            exact(state["calls"], [{"operation": "create", "argument_count": 5,
                                   "types": ["nil", "boolean", "number", "string", "nil"],
                                   "values": [None, False, 1, arguments["name"], None]}])
            assert state["origins"] == state["entries"] == []
            assert state["gates"] == int(context == "catalog_write")
            exact(evidence["before"], evidence["after"])
            assert b"private SDK" not in receipt.raw
            await durable_once(env, worker, receipt, monkeypatch)
            # A returned SDK call (even nil/false) is not proof of a new snapshot.
            for operation in ("rollback", "delete"):
                rejected = await call(env, ACTION, **args(
                    env, catalog, "unsafe-" + operation, operation, "write-1"))
                assert rejected.json() == bridge.error("snapshot_write_probe_scope_mismatch")
            assert set(env.service.jobs) == {"cap-1", "write-1"}
            exact(await worker.state(), state)
            untouched(env, catalog, state)
        await restarted(tmp_path, catalog, worker, [cap, receipt], monkeypatch)


@pytest.mark.parametrize("failure,code,written,calls,gates,audit_status", [
    ("gate", "sdk_error", False, 0, 1, "failed"),
    ("skip", "snapshot_write_probe_failed", False, 0, 1, "failed"),
    ("double", "snapshot_write_probe_failed", True, 1, 1, "unknown"),
    ("listing", "snapshot_write_probe_failed", False, 0, 0, "failed"),
    ("after", "snapshot_write_probe_failed", True, 1, 1, "observed"),
    ("selection", "target_mismatch", False, 0, 1, "failed"),
    ("cancel", "cancelled", False, 0, 1, "failed"),
])
async def test_real_lua_sdk_failures_are_durable_without_retry(
        tmp_path, catalog, request, monkeypatch, failure, code, written,
        calls, gates, audit_status):
    async with lua_worker(tmp_path, request, "raw") as worker:
        async with running(tmp_path, snapshot_probe_catalog=catalog,
                           snapshot_write_probe_allow=ALL, wait=3) as env:
            cap = await capability(env, worker, catalog)
            receipt = await execute_claim(env, worker, ACTION, args(env, catalog),
                                          {"failure": failure})
            result = receipt.result
            assert result["ok"] is False and result["code"] == code, result
            assert result["may_have_written"] is written
            assert b"private SDK" not in receipt.raw
            if failure == "after":
                assert result["write_probe"]["after"]["listing"] == {
                    "status": "call_error", "return_count": 0, "types": [], "values": []}
            else:
                exact(result, {"ok": False, "code": code, "may_have_written": written})
            state = await worker.state()
            assert len(state["calls"]) == calls and state["gates"] == gates
            assert state["origins"] == [] and state["seen"] == ["write-1"]
            await durable_once(env, worker, receipt, monkeypatch, audit_status)
            untouched(env, catalog, state)
        await restarted(tmp_path, catalog, worker, [cap, receipt], monkeypatch)


@pytest.mark.parametrize("context", ["task", "catalog_write"])
@pytest.mark.parametrize("member", bridge.PROBE_GATE_METHODS)
async def test_real_lua_gate_member_disappears_after_a_without_mutation(
        tmp_path, catalog, request, monkeypatch, context, member):
    async with lua_worker(tmp_path, request, "raw") as worker:
        async with running(tmp_path, snapshot_probe_catalog=catalog,
                           snapshot_write_probe_allow=ALL, wait=3) as env:
            cap = await capability(env, worker, catalog)
            arguments = args(env, catalog)
            arguments["call"]["context"] = context
            receipt = await execute_claim(env, worker, ACTION, arguments, {"unavailable": member})
            exact(receipt.result, {"ok": False, "code": "snapshot_api_unavailable",
                                   "may_have_written": False})
            state = await worker.state()
            assert state["calls"] == state["entries"] == state["origins"] == []
            assert state["gates"] == 0 and state["capabilities"] == ["cap-1"]
            await durable_once(env, worker, receipt, monkeypatch, "failed")
            untouched(env, catalog, state)
        await restarted(tmp_path, catalog, worker, [cap, receipt], monkeypatch)


@pytest.mark.parametrize("context", ["task", "catalog_write"])
@pytest.mark.parametrize("member", ("copySettingsForSnapshot", "snapshotName"))
async def test_real_lua_observed_member_disappears_after_a_and_write_proceeds(
        tmp_path, catalog, request, monkeypatch, context, member):
    async with lua_worker(tmp_path, request, "raw") as worker:
        async with running(tmp_path, snapshot_probe_catalog=catalog,
                           snapshot_write_probe_allow=ALL, wait=3) as env:
            cap = await capability(env, worker, catalog)
            arguments = args(env, catalog)
            arguments["call"]["context"] = context
            # A2: the two non-method names are pure observations; A's receipt already
            # carries them, and B1's runtime recheck gates on the public methods only.
            receipt = await execute_claim(env, worker, ACTION, arguments, {"unavailable": member})
            assert receipt.result["ok"] is True, receipt.result
            state = await worker.state()
            assert len(state["calls"]) == 1 and state["capabilities"] == ["cap-1"]
            await durable_once(env, worker, receipt, monkeypatch)
            untouched(env, catalog, await worker.state())
        await restarted(tmp_path, catalog, worker, [cap, receipt], monkeypatch)


async def test_real_lua_replayed_job_cannot_replace_original_ack_or_write_twice(
        tmp_path, catalog, request, monkeypatch):
    async with lua_worker(tmp_path, request, "raw") as worker:
        async with running(tmp_path, snapshot_probe_catalog=catalog,
                           snapshot_write_probe_allow=ALL, wait=3) as env:
            cap = await capability(env, worker, catalog)
            receipt = await execute_claim(env, worker, ACTION, args(env, catalog))
            assert receipt.result["ok"] is True
            state, original = await worker.state(), disk_bytes(env)
            raw, replay = await worker.exchange({"command": "job", "job": receipt.job})
            exact(replay["result"], {"ok": False, "code": "duplicate_request",
                                     "may_have_written": True})
            exact(await worker.state(), state | {"executed": state["executed"] + 1})
            conflict = await env.client.post("/bridge/result", headers=LR | {
                "Content-Type": "application/json"}, content=raw)
            assert conflict.status_code == 409 and conflict.json()["code"] == "result_conflict"
            assert disk_bytes(env) == original
            await durable_once(env, worker, receipt, monkeypatch)
            untouched(env, catalog, await worker.state())
        await restarted(tmp_path, catalog, worker, [cap, receipt], monkeypatch)


async def test_real_lua_a_result_must_be_acked_before_b_is_admitted(
        tmp_path, catalog, request, monkeypatch):
    async with lua_worker(tmp_path, request, "raw") as worker:
        async with running(tmp_path, snapshot_probe_catalog=catalog,
                           snapshot_write_probe_allow=ALL, wait=3) as env:
            cap_args = capability_arguments(env, catalog, "cap-1")
            task, job = await claim(env, "snapshot_probe", **cap_args)
            try:
                raw, reply = await worker.exchange({"command": "job", "job": job})
                assert reply["result"]["ok"] is True
                assert (await worker.state())["capabilities"] == ["cap-1"]
                original = disk_bytes(env)
                denied = await call(env, ACTION, **args(env, catalog))
                assert denied.json() == bridge.error("snapshot_write_probe_gate_required")
                assert "write-1" not in env.service.jobs and disk_bytes(env) == original
                assert (await finish(env, job, reply["result"])).json() == {"ok": True}
                public = (await task).json()
                exact(public, reply["result"] | {"path": env.path, "request_id": "cap-1"})
                cap = Receipt("snapshot_probe", cap_args, job, raw, reply["result"], public)
            finally:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            receipt = await execute_claim(env, worker, ACTION, args(env, catalog))
            assert receipt.result["ok"] is True, receipt.result
            assert len((await worker.state())["calls"]) == 1
            await durable_once(env, worker, receipt, monkeypatch)
            untouched(env, catalog, await worker.state())
        await restarted(tmp_path, catalog, worker, [cap, receipt], monkeypatch)
