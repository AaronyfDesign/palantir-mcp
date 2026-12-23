"""B2 admission/durability over real ASGI; empty tmp files, never a Lightroom catalog.

Every eligible target is created by snapshot -> ordinary D3 apply -> A -> fresh
snapshot. Only SDK receipts and fault boundaries are synthetic; no seeded jobs.
The optional Lua adapter executes the real Bridge, including prepare/ACK JSONL.
"""

import asyncio
import copy
import inspect
import itertools
import json
import os
import shutil
import socket
import sqlite3
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from test_bridge import (
    INSTANCE,
    LR,
    PORT,
    Clock,
    audit_records,
    call,
    envelope,
    filename,
    finish,
    prepare,
    snapshot,
)
from test_snapshot_probe import observation as capability_result
from test_snapshot_timing_probe_contract import full_names, outcome, set_at, stopped
from test_snapshot_write_probe import outcome as b1_outcome
from test_workbench_resolve import (
    fail_edit,
    probe_body,
    probes,
    resolve_body,
    side_effect_request,
)
from test_workflow_bridge import outcome as work_outcome
from test_workflow_bridge import workflow

from palantir_mcp import bridge, snapshot_timing_bridge, workbench
from palantir_mcp import snapshot_timing_probe as timing
from palantir_mcp import snapshot_write_probe as b1
from palantir_mcp.params import current_params, profile_observations
from palantir_mcp.settings import Level, Settings

ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "tests/lua/snapshot_timing_bridge_integration.lua"
ALL = tuple(sorted(b1.METHODS))
ID_PATHS = (
    ("request_id",),
    ("apply", "request_id"),
    ("create", "request_id"),
    ("observation_request_id",),
)
pytestmark = pytest.mark.anyio


@pytest.fixture(autouse=True)
def socket_guard(monkeypatch):
    guards = []
    for owner, names in (
        (socket.socket, ("connect", "connect_ex", "bind", "listen")),
        (socket, ("getaddrinfo",)),
        (sqlite3, ("connect",)),
        (bridge.uvicorn, ("run",)),
    ):
        for name in names:
            guard = Mock(side_effect=AssertionError(f"offline test forbids {name}"))
            monkeypatch.setattr(owner, name, guard)
            guards.append(guard)
    yield
    for guard in guards:
        guard.assert_not_called()


@asynccontextmanager
async def running(
    tmp_path,
    *,
    enabled=True,
    level=Level.PATCH,
    catalog_enabled=True,
    allowed=ALL,
    suffix=".jpg",
    wait=3,
    state_dir=None,
):
    photos = tmp_path.resolve() / "photos"
    photos.mkdir(exist_ok=True)
    path, catalog = photos / ("selected" + suffix), photos / "discardable.lrcat"
    path.touch(exist_ok=True)
    catalog.touch(exist_ok=True)
    settings = Settings(
        level=level, allow_roots=(photos,), log_dir=tmp_path / "logs", bridge_port=PORT
    )
    options = {} if enabled is None else {"snapshot_timing_probe_enabled": enabled}
    app = bridge.create_app(
        settings,
        state_dir=state_dir if state_dir is not None else tmp_path / "state",
        port=PORT,
        wait_seconds=wait,
        clock=Clock(),
        snapshot_probe_catalog=str(catalog) if catalog_enabled else None,
        snapshot_write_probe_allow=allowed,
        **options,
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=f"http://127.0.0.1:{PORT}"
        ) as client:
            env = SimpleNamespace(
                app=app,
                service=app.state.bridge,
                client=client,
                path=str(path),
                catalog=str(catalog),
                settings=settings,
                instance=INSTANCE,
                tasks=[],
                worker=None,
            )
            try:
                yield env
            finally:
                for task in env.tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*env.tasks, return_exceptions=True)


def exact(actual, expected):
    assert bridge.encoded(actual) == bridge.encoded(expected)


def disk_bytes(env):
    return {
        str(path): path.read_bytes()
        for directory in (env.service.store.jobs, env.service.store.backups, env.settings.log_dir)
        for path in directory.iterdir()
        if path.is_file()
    }


async def poll(env, **kwargs):
    return await env.client.post(
        "/bridge/poll", headers=LR, json={"protocol": 1, "instance_id": env.instance, **kwargs}
    )


def enqueue(env, body):
    task = asyncio.create_task(call(env, **copy.deepcopy(body)))
    env.tasks.append(task)
    return task


async def queued(env, body):
    task = enqueue(env, body)
    for _ in range(200):
        if env.service.active == body["request_id"]:
            return task
        if task.done():
            pytest.fail(f"admission rejected: {task.result().text}")
        await asyncio.sleep(0.001)
    pytest.fail("request never entered the real ASGI queue")


async def claim(env, body):
    await poll(env)
    task = enqueue(env, body)
    for _ in range(200):
        await asyncio.sleep(0.001)
        response = await poll(env)
        assert response.status_code == 200, response.text
        if job := response.json()["job"]:
            return task, job
        if task.done():
            pytest.fail(f"request rejected before claim: {task.result().text}")
    pytest.fail("worker never received a claim")


class LuaWorker:
    def __init__(self, process, env):
        self.process, self.env = process, env
        self.calls, self.replies, self.claims = [], [], {}
        self.drop_id = None

    async def send(self, value):
        self.process.stdin.write(bridge.encoded(value) + b"\n")
        await self.process.stdin.drain()

    async def exchange(self, command):
        async with asyncio.timeout(10):
            await self.send(command)
            while True:
                raw = await self.process.stdout.readline()
                assert raw.endswith(b"\n"), f"Lua JSONL worker terminated: {raw!r}"
                message = bridge.decode(raw)
                if "http" not in message:
                    return message["state"]
                route, body = message["http"], message["body"]
                payload = bridge.decode(body.encode())
                self.env.instance = payload["instance_id"]
                self.calls.append((route, body, payload))
                response = await self.env.client.post(
                    "/bridge/" + route,
                    headers=LR | {"Content-Type": "application/json"},
                    content=body.encode(),
                )
                self.replies.append((route, response.status_code, response.json()))
                assert response.status_code == 200, (
                    f"real Lua {route} rejected: {response.text}\n{body}"
                )
                if route == "poll" and response.json()["job"]:
                    job = response.json()["job"]
                    self.claims[job["request_id"]] = job
                dropped = route == "result" and payload["request_id"] == self.drop_id
                if dropped:
                    self.drop_id = None
                await self.send(
                    {"status": response.status_code, "body": response.text, "drop": dropped}
                )

    async def run(self, body):
        task = enqueue(self.env, body)
        for _ in range(600):
            await asyncio.sleep(0.001)
            await self.exchange({"command": "step"})
            if task.done():
                public = task.result().json()
                rid = public.get("request_id")
                assert rid in self.claims, public
                return public, self.claims[rid]
        pytest.fail("real Lua/ASGI round trip exceeded the scheduler bound")


@asynccontextmanager
async def lua_worker(env, *, settings=None):
    executable = shutil.which("luajit")
    assert executable, "luajit is required; do not silently skip real wire coverage"
    process = await asyncio.create_subprocess_exec(
        executable,
        str(RUNNER),
        cwd=ROOT,
        env={"LC_ALL": "C"},
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        limit=bridge.MAX_BODY * 2,
    )
    stderr_task = asyncio.create_task(process.stderr.read())
    worker = LuaWorker(process, env)
    failed = False
    try:
        env.worker = worker
        await worker.send({"path": env.path, "catalog": env.catalog, "settings": settings or {}})
        await worker.exchange({"command": "start"})
        await worker.exchange({"command": "step"})
        yield worker
    except BaseException:
        failed = True
        raise
    finally:
        process.stdin.close()
        try:
            await asyncio.wait_for(process.wait(), 2)
        except TimeoutError:
            process.kill()
            await process.wait()
        stderr = await stderr_task
        env.worker = None
        if not failed:
            assert process.returncode == 0 and not stderr, stderr.decode(errors="replace")


async def observe(env, snap=None):
    body = {"action": "snapshot", "path": env.path}
    if env.worker:
        public, _ = await env.worker.run(body)
    else:
        task, job = await claim(env, body)
        snap = copy.deepcopy(snap or snapshot(env))
        snap.update(
            catalog_id=env.catalog,
            instance_id=env.instance,
            expected_token="token-" + job["request_id"],
        )
        assert (await finish(env, job, {"ok": True, "code": "ok", "snapshot": snap})).json() == {
            "ok": True
        }
        public = (await task).json()
    assert public["ok"] is True
    return public["snapshot"]


async def own_copy(env):
    """Real snapshot/admission/prepare/result, never a prepopulated ledger."""
    before = await observe(env)
    body = {
        "action": "apply",
        "path": env.path,
        "request_id": "own-copy",
        "expected_token": before["expected_token"],
        "params": {"Exposure2012": 1},
    }
    if env.worker:
        public, _ = await env.worker.run(body)
    else:
        task, job = await claim(env, body)
        backup = (await prepare(env, job, before)).json()["backup_path"]
        after = copy.deepcopy(before)
        after.update(
            photo_id="20",
            is_virtual_copy=True,
            copy_name="PLNT|working",
            expected_token="owned-token",
        )
        after["settings"]["Exposure2012"] = after["params"]["Exposure2012"] = 1
        receipt = {
            "ok": True,
            "code": "ok",
            "snapshot": after,
            "source": job["target"],
            "sdk_verified": True,
            "history_verified": False,
            "preview_verified": False,
            "changed": True,
            "backup_path": backup,
        }
        assert (await finish(env, job, receipt)).json() == {"ok": True}
        public = (await task).json()
    stored = env.service.store.load()["own-copy"]
    assert stored["action"] == "apply" and stored["state"] == "done"
    assert public["ok"] is public["changed"] is public["snapshot"]["is_virtual_copy"] is True
    assert stored["baseline"]["photo_id"] != public["snapshot"]["photo_id"]
    return public["snapshot"]


async def capability(env, snap, *, rid="cap", kind="function"):
    body = {
        "action": "snapshot_probe",
        "path": env.path,
        "request_id": rid,
        "target": bridge.target_of(snap),
    }
    if env.worker:
        public, job = await env.worker.run(body)
    else:
        task, job = await claim(env, body)
        assert (await finish(env, job, capability_result(job["target"], kind=kind))).json() == {
            "ok": True
        }
        public = (await task).json()
    assert public["ok"] is (kind == "function")
    assert env.service.cache is env.service.cache_request_id is None
    return job


async def ready(env):
    working = await own_copy(env)
    await capability(env, working)
    return await observe(env, working)


def request(env, before, *, rid="timing", placement="after_task_exit"):
    target = bridge.target_of(before)
    return {
        "action": timing.ACTION,
        "path": env.path,
        "request_id": rid,
        "target": target,
        "placement": placement,
        "observation_request_id": rid + "-observe",
        "apply": {
            "action": "apply",
            "path": env.path,
            "request_id": rid + "-apply",
            "expected_token": before["expected_token"],
            "params": {"Exposure2012": 2},
        },
        "create": {
            "action": "snapshot_write_probe",
            "path": env.path,
            "request_id": rid + "-create",
            "target": copy.deepcopy(target),
            "capability_request_id": "cap",
            "operation": "create",
            "name": "PLNT|probe-cap|timing",
            "call": {
                "context": "task",
                "arguments": [{"kind": "name"}, {"kind": "literal", "value": None}],
            },
            "selector": None,
            "origin_request_id": None,
        },
    }


async def prepared(env, body):
    task, job = await claim(env, body)
    parent = env.service.store.load()[job["request_id"]]
    response = await prepare(env, job, parent["baseline"])
    assert response.status_code == 200, response.text
    return task, job, env.service.store.load()[job["request_id"]]


async def complete(env, body):
    task, job, parent = await prepared(env, body)
    result = outcome(parent)
    response = await finish(env, job, result)
    assert response.status_code == 200 and response.json() == {"ok": True}, response.text
    return job, result, (await task).json()


def corrupt(env, rid, mutate):
    """Only mutate a record that the real service already admitted and persisted."""
    path = env.service.store.jobs / filename(rid)
    record = env.service.store.read(path)
    mutate(record["job"])
    record["checksum"] = bridge.digest(record["job"])
    env.service.store.atomic(path, record)


async def assert_denied_unchanged(env, body, code, *, written=False):
    before, cache = disk_bytes(env), copy.deepcopy(env.service.cache)
    response = await call(env, **body)
    assert response.status_code in {400, 403, 409}, response.text
    assert response.json() == bridge.error(code, written), response.text
    assert disk_bytes(env) == before and env.service.cache == cache
    assert env.service.active is None


@pytest.mark.parametrize("placement", sorted(timing.PLACEMENTS))
async def test_durable_parent_real_child_prepare_and_exact_ack(tmp_path, placement):
    async with running(tmp_path) as env:
        baseline = await ready(env)
        body = request(env, baseline, placement=placement)
        task, job, parent = await prepared(env, body)
        child_id = body["create"]["request_id"]
        child = env.service.store.load()[child_id]
        exact(parent["request"], body)
        exact(child["request"], body["create"])
        assert parent["fingerprint"] == bridge.digest(body)
        assert child["fingerprint"] == bridge.digest(body["create"])
        assert parent["state"] == child["state"] == "claimed"
        assert parent["claimed"] is child["claimed"] is True
        assert parent["create_job"]["state"] == "queued"
        assert set(job) == timing.REQUEST_FIELDS | bridge.ENVELOPE
        assert job == timing.compiled_job(parent, child)
        assert child["baseline"] is child["token_expires"] is None and child["changes"] == {}
        backup = Path(parent["backup_path"])
        assert backup == env.service.store.backups / filename(body["request_id"])
        exact(json.loads(backup.read_bytes()), baseline)
        assert backup.stat().st_mode & 0o777 == 0o600
        assert not (env.service.store.backups / filename(child_id)).exists()
        assert not (env.service.store.backups / filename(body["apply"]["request_id"])).exists()
        original = disk_bytes(env)
        assert (await prepare(env, job, baseline)).json()["backup_path"] == str(backup)
        assert disk_bytes(env) == original
        for nested in (
            job["create"],
            job["apply"],
            job | {"request_id": job["observation_request_id"]},
        ):
            refused = await prepare(env, nested, baseline)
            assert refused.status_code == 409 and refused.json()["may_have_written"] is True
            assert disk_bytes(env) == original
        result = outcome(parent)
        raw = bridge.encoded(envelope(job, result=result))
        for _ in range(3):
            ack = await env.client.post(
                "/bridge/result", headers=LR | {"Content-Type": "application/json"}, content=raw
            )
            assert ack.json() == {"ok": True}, ack.text
            if _ == 0:
                committed = disk_bytes(env)
            else:
                assert disk_bytes(env) == committed
        public = (await task).json()
        exact(
            public,
            result
            | {"path": env.path, "request_id": body["request_id"], "backup_path": str(backup)},
        )
        jobs = env.service.store.load()
        exact(jobs[child_id]["response"], result["timing_probe"]["create_result"])
        assert jobs[child_id]["state"] == "done" and jobs[child_id]["claimed"] is True
        assert (
            body["apply"]["request_id"] not in jobs and body["observation_request_id"] not in jobs
        )
        assert env.service.active is env.service.cache is env.service.cache_request_id is None
        assert env.service.mask_capabilities is None
        assert (await poll(env)).json()["job"] is False
        logs = audit_records(tmp_path)
        for rid, statuses in (
            (body["request_id"], ["started", "prepared", "observed"]),
            (child_id, ["started", "observed"]),
        ):
            records = [r for r in logs if r["request_id"] == rid]
            assert [r["status"] for r in records] == statuses
        exact(logs[-1]["timing_probe"], result["timing_probe"])
        assert Path(env.path).read_bytes() == Path(env.catalog).read_bytes() == b""


@pytest.mark.parametrize("placement", sorted(timing.PLACEMENTS))
@pytest.mark.parametrize("deferred", [False, True])
async def test_real_lua_bridge_wire_placement_and_ack_loss(tmp_path, placement, deferred):
    async with running(tmp_path) as env, lua_worker(env) as worker:
        baseline = await ready(env)
        body = request(env, baseline, placement=placement)
        if deferred:
            await worker.exchange({"command": "sdk", "mode": "defer"})
        worker.drop_id = body["request_id"]
        public, job = await worker.run(body)
        assert public["code"] == ("readback_mismatch" if deferred else "ok"), public
        assert public["may_have_written"] is True
        evidence = public["timing_probe"]
        assert [event["event"] for event in evidence["events"]] == full_names(placement)
        assert evidence["content_verified"] is evidence["catalog_verified"] is False
        assert evidence["create_result"]["write_probe"]["invocation"] == {
            "status": "returned",
            "return_count": 4,
            "types": ["nil", "boolean", "table", "table"],
            "values": [None, False, {}, []],
        }
        for _ in range(30):
            sent = [
                body
                for route, body, payload in worker.calls
                if route == "result" and payload["request_id"] == job["request_id"]
            ]
            if len(sent) >= 2:
                break
            await worker.exchange({"command": "step"})
        assert len(sent) == 2 and sent[0] == sent[1]
        state = await worker.exchange({"command": "state"})
        assert state["same_task"] is (placement == "same_task")
        assert state["copies"] == state["creates"] == 1 and state["sets"] == 2
        assert state["settings"]["Exposure2012"] == 2
        assert state["source_settings"]["Exposure2012"] == 0
        expected = 1 if deferred and placement == "same_task" else 2
        assert state["entries"][0]["settings"]["Exposure2012"] == expected
        assert body["observation_request_id"] not in state["capabilities"]
        proxy = [
            p
            for route, _, p in worker.calls
            if route == "prepare" and p["request_id"] == body["request_id"]
        ]
        assert len(proxy) == 1
        exact(proxy[0]["before"], baseline)
        exact(json.loads(Path(public["backup_path"]).read_bytes()), baseline)
        stored = env.service.store.load()
        exact(stored[body["create"]["request_id"]]["response"], evidence["create_result"])
        assert (await poll(env)).json()["job"] is False


@pytest.mark.parametrize("placement", sorted(timing.PLACEMENTS))
@pytest.mark.parametrize(
    "look", [None, "Vendor Look", {"Name": "Look", "Amount": 1, "flag": False},
             {"Name": "x" * 1025}],
    ids=["null", "string", "structured", "unknown"])
async def test_real_lua_profile_projection_exact_prepare_and_raw_settings(
    tmp_path, placement, look
):
    settings = {"CameraProfile": "Vendor Profile", "Look": look, "ConvertToGrayscale": False,
                "LensProfileEnable": 1, "ProcessVersion": "15.0", "CropTop": 0.125,
                "ToneCurvePV2012": [0, 0, 255, 255]}
    async with running(tmp_path) as env, lua_worker(env, settings=settings) as worker:
        baseline = await ready(env)
        original = copy.deepcopy(baseline)
        exact(baseline["profile_observations"], profile_observations(baseline["settings"]))
        # Python's numeric projection uses floats; Lua has one number type.
        # Wire equality distinguishes bool/number without requiring 1 vs 1.0 spelling.
        assert b1.wire_equal(baseline["params"], current_params(baseline["settings"]))
        body = request(env, baseline, placement=placement)
        public, _ = await worker.run(body)
        assert public["ok"] is True, public
        evidence = public["timing_probe"]
        after = evidence["apply_result"]["snapshot"]
        expected_settings = baseline["settings"] | {"Exposure2012": 2}
        exact(after["settings"], expected_settings)
        exact(after["params"], baseline["params"] | {"Exposure2012": 2})
        assert b1.wire_equal(after["params"], current_params(expected_settings))
        exact(evidence["create_result"]["write_probe"]["before"]["settings"], expected_settings)
        exact(evidence["create_result"]["write_probe"]["after"]["settings"], expected_settings)
        exact(evidence["observation_result"]["probe"]["settings"], expected_settings)
        before = [p["before"] for route, _, p in worker.calls
                  if route == "prepare" and p["request_id"] == body["request_id"]]
        assert len(before) == 1
        exact(before[0], original)
        exact(json.loads(Path(public["backup_path"]).read_bytes()), original)
        stored = env.service.store.load()
        exact(stored[body["request_id"]]["baseline"], original)
        exact(stored[body["request_id"]]["response"], {
            "ok": public["ok"], "code": public["code"],
            "may_have_written": public["may_have_written"], "timing_probe": evidence})
        state = await worker.exchange({"command": "state"})
        exact(state["settings"], expected_settings)
        exact(state["source_settings"], baseline["settings"] | {"Exposure2012": 0})
        assert state["sets"] == 2 and state["copies"] == state["creates"] == 1
        fresh = await observe(env)
        exact(fresh, after | {"expected_token": fresh["expected_token"],
                             "profile_observations": profile_observations(expected_settings)})
        exact(baseline, original)


@pytest.mark.parametrize("projected", [False, True], ids=["legacy-p8", "observed"])
@pytest.mark.parametrize("drift", ["projection", "CameraProfile", "Look", "OpaqueSDK"])
async def test_prepare_profile_projection_never_normalizes_original_baseline(
    tmp_path, projected, drift
):
    async with running(tmp_path) as env:
        working = await ready(env)
        working["settings"].update({"CameraProfile": "Vendor Profile",
                                    "Look": {"Name": "x" * 1025}, "OpaqueSDK": {"flag": False}})
        working["params"] = current_params(working["settings"])
        if projected:
            working["profile_observations"] = profile_observations(working["settings"])
        baseline = await observe(env, working)
        original = copy.deepcopy(baseline)
        task, job = await claim(env, request(env, baseline))
        changed = copy.deepcopy(baseline)
        if drift == "projection":
            if projected:
                del changed["profile_observations"]
            else:
                changed["profile_observations"] = profile_observations(changed["settings"])
        elif drift == "CameraProfile":
            changed["settings"]["CameraProfile"] = "Other Vendor Profile"
        elif drift == "Look":
            changed["settings"]["Look"]["Name"] = "y" * 1025
            exact(profile_observations(changed["settings"]),
                  profile_observations(baseline["settings"]))
        else:
            changed["settings"]["OpaqueSDK"]["flag"] = 0
        disk = disk_bytes(env)
        refused = await prepare(env, job, changed)
        assert refused.status_code == 409
        assert refused.json() == bridge.error("stale_snapshot", True)
        assert disk_bytes(env) == disk
        accepted = await prepare(env, job, baseline)
        assert accepted.status_code == 200 and accepted.json()["ok"] is True
        exact(json.loads(Path(accepted.json()["backup_path"]).read_bytes()), original)
        parent = env.service.store.load()[job["request_id"]]
        exact(parent["baseline"], original)
        assert (await finish(env, job, outcome(parent))).json() == {"ok": True}
        assert (await task).json()["ok"] is True
        exact(baseline, original)


@pytest.mark.parametrize("placement", sorted(timing.PLACEMENTS))
async def test_known_baseline_budget_rejects_before_admission_or_sdk(
    tmp_path, monkeypatch, placement
):
    async with running(tmp_path) as env, lua_worker(env) as worker:
        working = await own_copy(env)
        await worker.exchange({"command": "sdk", "mode": "padding", "settings": 350_000})
        await capability(env, working)
        baseline = await observe(env)
        assert baseline["settings"]["Padding"] == "x" * 350_000
        assert len(bridge.encoded(baseline)) < bridge.MAX_BODY
        assert 4 * len(bridge.encoded(baseline["settings"])) > bridge.MAX_BODY
        body = request(env, baseline, placement=placement)
        frozen, jobs = disk_bytes(env), copy.deepcopy(env.service.jobs)
        cached, cache_id = copy.deepcopy(env.service.cache), env.service.cache_request_id
        state = await worker.exchange({"command": "state"})
        calls = len(worker.calls)
        admit = Mock(wraps=env.service.store.admit)
        with monkeypatch.context() as patch:
            patch.setattr(env.service.store, "admit", admit)
            response = await call(env, **body)
        admit.assert_not_called()
        assert response.status_code == 409, response.text
        assert response.json() == bridge.error("result_invalid", False)
        assert len(worker.calls) == calls
        exact(env.service.jobs, jobs)
        exact(env.service.store.load(), jobs)
        assert disk_bytes(env) == frozen
        assert env.service.cache == cached and env.service.cache_request_id == cache_id
        assert env.service.active is None and env.service.events == {}
        assert env.service.failed is False
        for path in ID_PATHS:
            rid = body
            for key in path:
                rid = rid[key]
            assert rid not in jobs and not (env.service.store.jobs / filename(rid)).exists()
        after = await worker.exchange({"command": "step"})
        exact(after, state)
        assert worker.replies[-1] == (
            "poll",
            200,
            {"protocol": 1, "server_epoch": env.service.epoch, "job": False},
        )
        assert body["request_id"] not in worker.claims
        assert disk_bytes(env) == frozen


@pytest.mark.parametrize("placement", sorted(timing.PLACEMENTS))
@pytest.mark.parametrize("padding", [4096, 220_000], ids=["small", "bounded-nontrivial"])
async def test_known_baseline_budget_allows_bounded_whole_ack(tmp_path, placement, padding):
    async with running(tmp_path) as env:
        working = await own_copy(env)
        await capability(env, working)
        working["settings"]["Padding"] = "x" * padding
        baseline = await observe(env, working)
        body = request(env, baseline, placement=placement)
        task, job, parent = await prepared(env, body)
        exact(parent["baseline"], baseline)
        receipt = outcome(parent)
        evidence = receipt["timing_probe"]
        settings = evidence["apply_result"]["snapshot"]["settings"]
        # Full SDK settings occur FOUR times, not just in the Apply snapshot.
        for observation in (
            evidence["create_result"]["write_probe"]["before"],
            evidence["create_result"]["write_probe"]["after"],
            evidence["observation_result"]["probe"],
        ):
            observation["settings"] = copy.deepcopy(settings)
        raw = bridge.encoded(envelope(job, result=receipt))
        assert raw.count(b"x" * padding) == 4
        assert len(raw) + 64 * 1024 < bridge.MAX_BODY
        ack = await env.client.post(
            "/bridge/result", headers=LR | {"Content-Type": "application/json"}, content=raw
        )
        assert ack.status_code == 200 and ack.json() == {"ok": True}, ack.text
        public = (await task).json()
        assert public["ok"] is public["may_have_written"] is True
        exact(public["timing_probe"], evidence)
        stored = env.service.store.load()
        assert stored[body["request_id"]]["state"] == "done"
        assert stored[body["create"]["request_id"]]["state"] == "done"
        exact(stored[body["create"]["request_id"]]["response"], evidence["create_result"])
        exact(json.loads(Path(public["backup_path"]).read_bytes()), baseline)
        assert env.service.active is None and env.service.failed is False


@pytest.mark.parametrize("placement", sorted(timing.PLACEMENTS))
@pytest.mark.parametrize(
    "settings_size,listing_size",
    [(350_000, 0), (0, 350_000), (150_000, 150_000)],
    ids=["four-settings", "three-listings", "combined"],
)
async def test_real_lua_known_whole_ack_budget_refuses_before_writes(
    tmp_path, placement, settings_size, listing_size
):
    async with running(tmp_path) as env, lua_worker(env) as worker:
        baseline = await ready(env)
        body = request(env, baseline, placement=placement)
        # This SDK observation is new to Python but ALREADY KNOWN to Lua preflight.
        # No post-write/unknown-growth failure may stand in for the write-free refusal.
        command = {"command": "sdk", "mode": "padding"}
        if settings_size:
            command["settings"] = settings_size
        if listing_size:
            command["listing"] = listing_size
        before = await worker.exchange(command)
        assert 4 * settings_size + 3 * listing_size > bridge.MAX_BODY
        assert len(bridge.encoded(before["settings"])) < bridge.MAX_BODY
        assert len(bridge.encoded(before["entries"])) < bridge.MAX_BODY
        start = len(worker.calls)
        public, job = await worker.run(body)
        assert public == bridge.error("result_invalid", False) | {
            "path": env.path,
            "request_id": body["request_id"],
        }
        after = await worker.exchange({"command": "state"})
        for key in ("copies", "sets", "creates", "deletes", "rollbacks", "settings", "entries"):
            exact(after[key], before[key])
        assert after["copies"] == after["sets"] == 1 and after["creates"] == 0
        assert after["reads"] > before["reads"]
        assert after["origins"] == []
        assert after["capabilities"] == before["capabilities"] == ["cap"]
        assert not any(route == "prepare" for route, _, _ in worker.calls[start:])
        assert all(item["name"] == "PalantirTiming-preflight" for item in after["lifecycle"])
        results = [p for route, _, p in worker.calls[start:] if route == "result"]
        assert results == [envelope(job, result=bridge.error("result_invalid", False))]
        stored = env.service.store.load()
        parent, child = stored[body["request_id"]], stored[body["create"]["request_id"]]
        assert parent["state"] == child["state"] == "done"
        assert "backup_path" not in parent
        assert parent["response"] == bridge.error("result_invalid", False)
        assert child["response"] == bridge.error("cancelled", False)
        for rid in (body["request_id"], body["create"]["request_id"]):
            assert not (env.service.store.backups / filename(rid)).exists()
        assert env.service.active is None and env.service.failed is False
        frozen = disk_bytes(env)
        await worker.exchange({"command": "step"})
        assert disk_bytes(env) == frozen


@pytest.mark.parametrize("placement", sorted(timing.PLACEMENTS))
@pytest.mark.parametrize(
    "settings_size,listing_size",
    [(4096, 4096), (0, 300_000)],
    ids=["small", "bounded-listing"],
)
async def test_real_lua_known_whole_ack_budget_allows_bounded_evidence(
    tmp_path, placement, settings_size, listing_size
):
    async with running(tmp_path) as env, lua_worker(env) as worker:
        working = await own_copy(env)
        before = await worker.exchange(
            {
                "command": "sdk",
                "mode": "padding",
                "settings": settings_size,
                "listing": listing_size,
            }
        )
        await capability(env, working)
        baseline = await observe(env)
        body = request(env, baseline, placement=placement)
        public, job = await worker.run(body)
        assert public["ok"] is public["may_have_written"] is True, public
        assert public["code"] == "ok"
        evidence = public["timing_probe"]
        assert [e["event"] for e in evidence["events"]] == full_names(placement)
        for observed in (
            evidence["apply_result"]["snapshot"],
            evidence["create_result"]["write_probe"]["before"],
            evidence["create_result"]["write_probe"]["after"],
            evidence["observation_result"]["probe"],
        ):
            assert observed["settings"]["Padding"] == "x" * settings_size
        for observed in (
            evidence["create_result"]["write_probe"]["before"],
            evidence["create_result"]["write_probe"]["after"],
            evidence["observation_result"]["probe"],
        ):
            assert observed["listing"]["values"][0][0] == before["entries"][0]
        raw = [
            wire
            for route, wire, payload in worker.calls
            if route == "result" and payload["request_id"] == job["request_id"]
        ]
        assert len(raw) == 1 and len(raw[0].encode()) + 64 * 1024 < bridge.MAX_BODY
        stored = env.service.store.load()
        exact(stored[body["create"]["request_id"]]["response"], evidence["create_result"])
        assert stored[body["request_id"]]["state"] == "done"
        assert stored[body["create"]["request_id"]]["state"] == "done"
        after = await worker.exchange({"command": "state"})
        assert after["sets"] == 2 and after["copies"] == after["creates"] == 1
        assert env.service.active is None and env.service.failed is False


# Only these public actions accept a caller-provided ID; the Lua-only matrix
# also covers strict readonly snapshot/work_snapshot/sidecar_snapshot jobs.
@pytest.mark.parametrize("action", ["apply", "snapshot_probe"])
@pytest.mark.parametrize("id_path", ID_PATHS, ids=["parent", "apply", "create", "observation"])
async def test_real_lua_generation_reserves_four_ids_across_new_state_epoch(
    tmp_path, id_path, action,
):
    async with running(tmp_path) as env, lua_worker(env) as worker:
        body = request(env, await ready(env))
        unreserved = await worker.exchange({"command": "state"})
        public, _ = await worker.run(body)
        assert public["ok"] is True
        before = await worker.exchange({"command": "state"})
        assert before["seen_count"] == unreserved["seen_count"] + 4
        old_disk = disk_bytes(env)
        rid = body
        for key in id_path:
            rid = rid[key]
        async with running(tmp_path, state_dir=tmp_path / "new-state") as restarted:
            assert restarted.path == env.path and restarted.catalog == env.catalog
            assert restarted.service.epoch != env.service.epoch
            assert restarted.service.store.load() == {}
            worker.env = restarted
            try:
                # No Bridge.start/reload: the same plugin generation sees a fresh server.
                epoch_state = await worker.exchange({"command": "step"})
                assert epoch_state["epoch"] == restarted.service.epoch
                assert epoch_state["generation"] == before["generation"]
                assert epoch_state["seen_count"] == before["seen_count"]
                assert epoch_state["instance_id"] == before["instance_id"]
                assert epoch_state["executors"] == before["executors"] + 1
                assert epoch_state["capabilities"] == epoch_state["origins"] == []
                fresh, _ = await worker.run({"action": "snapshot", "path": restarted.path})
                assert fresh["ok"] is True
                target = fresh["snapshot"]
                assert target["photo_id"] == body["target"]["photo_id"]
                before_replay = await worker.exchange({"command": "state"})
                start = len(worker.calls)
                replay_body = {"action": action, "path": restarted.path, "request_id": rid}
                if action == "apply":
                    replay_body.update(expected_token=target["expected_token"],
                                       params={"Exposure2012": 3})
                else:
                    replay_body["target"] = bridge.target_of(target)
                worker.drop_id = rid
                replay, claim_job = await worker.run(replay_body)
                assert claim_job["server_epoch"] == restarted.service.epoch
                assert claim_job["instance_id"] == before["instance_id"]
                assert replay == bridge.error(
                    "invalid_job" if id_path == ("request_id",) else "duplicate_request",
                    action == "apply",
                ) | {"path": restarted.path, "request_id": rid}
                after = await worker.exchange({"command": "state"})
                exact(after, before_replay)  # The replay may not even read SDK settings.
                assert not any(route == "prepare" for route, _, _ in worker.calls[start:])
                stored = restarted.service.store.load()
                assert set(stored) == {fresh["request_id"], rid}
                assert stored[rid]["state"] == "done" and stored[rid]["action"] == action
                assert restarted.service.cache is None and restarted.service.active is None
                for _ in range(30):
                    await worker.exchange({"command": "step"})
                    receipts = [wire for route, wire, payload in worker.calls[start:]
                                if route == "result" and payload["request_id"] == rid]
                    if len(receipts) >= 2:
                        break
                assert len(receipts) == 2 and receipts[0] == receipts[1]
                exact(await worker.exchange({"command": "state"}), before_replay)
                frozen = disk_bytes(restarted)
                start = len(worker.calls)
                await worker.exchange({"command": "step"})
                heartbeats = [p for route, _, p in worker.calls[start:] if route == "poll"]
                assert heartbeats and all(p["ready"] is False for p in heartbeats)
                assert disk_bytes(restarted) == frozen
                # Original parent/child records are unchanged in the OLD store.
                assert all(
                    Path(path).read_bytes() == value
                    for path, value in old_disk.items()
                    if str(env.service.store.jobs) in path or str(env.service.store.backups) in path
                )
            finally:
                worker.env = env


async def test_optin_default_and_cli_pass_through_without_server(tmp_path, monkeypatch):
    assert (
        inspect.signature(bridge.create_app).parameters["snapshot_timing_probe_enabled"].default
        is False
    )
    async with running(tmp_path, enabled=None) as env:
        baseline = await ready(env)
        assert env.service.snapshot_timing_probe_enabled is False
        await assert_denied_unchanged(env, request(env, baseline), "snapshot_timing_probe_disabled")
        settings = env.settings
        catalog = env.catalog
    for value in (None, 0, 1, "true", [], {}):
        with pytest.raises(ValueError, match="snapshot timing probe flag"):
            bridge.create_app(settings, snapshot_timing_probe_enabled=value)
    seen = []
    with monkeypatch.context() as patch:
        patch.setattr(bridge.uvicorn, "run", lambda app, **kwargs: seen.append((app, kwargs)))
        for enabled in (False, True):
            args = [
                "--level",
                "patch",
                "--allow-root",
                str(Path(catalog).parent),
                "--snapshot-probe-catalog",
                catalog,
                "--snapshot-write-probe-allow",
                "create",
                "--state-dir",
                str(tmp_path / "cli-state"),
                "--log-dir",
                str(tmp_path / "cli-logs"),
                "--port",
                str(PORT),
            ]
            bridge.main(args + (["--snapshot-timing-probe"] if enabled else []))
            app, options = seen[-1]
            assert options["host"] == "127.0.0.1" and options["proxy_headers"] is False
            async with app.router.lifespan_context(app):
                assert app.state.bridge.snapshot_timing_probe_enabled is enabled
    assert len(seen) == 2


@pytest.mark.parametrize(
    "mode,code",
    [
        ("disabled", "snapshot_timing_probe_disabled"),
        ("read", "level_denied"),
        ("no-roots", "root_required"),
        ("no-catalog", "snapshot_write_probe_disabled"),
        ("no-operations", "snapshot_write_probe_disabled"),
        ("delete-only", "snapshot_write_probe_forbidden"),
        ("different-catalog", b1.SCOPE_ERROR),
        ("outside-root", "invalid_path"),
    ],
)
@pytest.mark.parametrize("stage", ["admission", "claim", "prepare"])
async def test_every_permission_rechecked_before_writes(tmp_path, mode, code, stage):
    async with running(tmp_path) as env:
        baseline = await ready(env)
        body = request(env, baseline)
        if stage == "claim":
            await queued(env, body)
        elif stage == "prepare":
            _, job = await claim(env, body)
        service = env.service
        if mode == "disabled":
            service.snapshot_timing_probe_enabled = False
        elif mode == "read":
            service.settings = replace(service.settings, level=Level.READ)
        elif mode == "no-roots":
            service.settings = replace(service.settings, allow_roots=())
        elif mode == "no-catalog":
            service.snapshot_probe_catalog = None
        elif mode == "no-operations":
            service.snapshot_write_probe_allow = ()
        elif mode == "delete-only":
            service.snapshot_write_probe_allow = ("delete",)
        elif mode == "different-catalog":
            other = Path(env.catalog).with_name("other.lrcat")
            other.touch()
            service.snapshot_probe_catalog = str(other)
        else:
            outside = Path(env.path).parent / "outside"
            outside.mkdir()
            service.policy.settings = replace(service.settings, allow_roots=(outside,))
        before = disk_bytes(env)
        response = (
            await call(env, **body)
            if stage == "admission"
            else await poll(env)
            if stage == "claim"
            else await prepare(env, job, baseline)
        )
        assert response.status_code in {400, 403, 409}, response.text
        assert response.json() == bridge.error(code, stage == "prepare")
        assert disk_bytes(env) == before
        if stage == "admission":
            assert body["request_id"] not in service.jobs
        elif stage == "claim":
            assert service.jobs[body["request_id"]]["claimed"] is False


@pytest.mark.parametrize("level", [Level.PATCH, Level.FULL])
async def test_patch_and_full_can_explicitly_admit(tmp_path, level):
    async with running(tmp_path, level=level) as env:
        _, _, public = await complete(env, request(env, await ready(env)))
        assert public["ok"] is True


@pytest.mark.parametrize("resource", ["catalog", "photo"])
@pytest.mark.parametrize("mode", ["symlink", "hardlink", "missing", "home-link"])
@pytest.mark.parametrize("stage", ["admission", "claim", "prepare", "result", "history"])
async def test_path_guards_rechecked_with_only_synthetic_files(
    tmp_path, monkeypatch, resource, mode, stage
):
    async with running(tmp_path) as env:
        baseline = await ready(env)
        body = request(env, baseline)
        if stage == "claim":
            await queued(env, body)
        elif stage == "prepare":
            _, job = await claim(env, body)
        elif stage == "result":
            _, job, parent = await prepared(env, body)
        elif stage == "history":
            await complete(env, body)
        path = Path(env.catalog if resource == "catalog" else env.path)
        if mode == "symlink":
            original = path.with_name("actual" + path.suffix)
            path.rename(original)
            path.symlink_to(original)
        elif mode == "hardlink":
            os.link(path, path.with_name("linked" + path.suffix))
        elif mode == "missing":
            path.unlink()
        else:
            monkeypatch.setenv("HOME", str(tmp_path / "home"))
            protected = Path.home() / "Pictures" / "Lightroom"
            protected.parent.mkdir(parents=True)
            protected.symlink_to(path.parent, target_is_directory=True)
        before = disk_bytes(env)
        if stage == "admission":
            response = await call(env, **body)
        elif stage == "claim":
            response = await poll(env)
        elif stage == "prepare":
            response = await prepare(env, job, baseline)
        elif stage == "result":
            response = await finish(env, job, outcome(parent))
        else:
            response = await call(env, "result", path=env.path, request_id=body["request_id"])
        assert response.status_code in {400, 403}, response.text
        assert response.json()["code"] == ("forbidden" if mode == "home-link" else "invalid_path")
        assert response.json()["may_have_written"] is (stage in {"prepare", "result", "history"})
        assert disk_bytes(env) == before


@pytest.mark.parametrize(
    "mode", ["missing", "failed", "undurable", "epoch", "instance", "target", "id"]
)
async def test_capability_must_be_current_durable_and_exact(tmp_path, mode):
    async with running(tmp_path) as env:
        working = await own_copy(env)
        if mode != "missing":
            await capability(env, working, kind="nil" if mode == "failed" else "function")
        baseline = await observe(env, working)
        body = request(env, baseline)
        if mode == "undurable":
            (env.service.store.jobs / filename("cap")).unlink()
        elif mode in {"epoch", "instance"}:
            key = "server_epoch" if mode == "epoch" else "instance_id"
            corrupt(env, "cap", lambda job: job.update({key: "old-generation"}))
        elif mode == "target":

            def wrong_target(job):
                job["target"]["photo_id"] = job["request"]["target"]["photo_id"] = "other"
                job["response"]["probe"]["target"]["photo_id"] = "other"
                job["fingerprint"] = bridge.digest(job["request"])

            corrupt(env, "cap", wrong_target)
        elif mode == "id":
            body["create"].update(capability_request_id="other-cap", name="PLNT|probe-other-cap|x")
        await assert_denied_unchanged(
            env, body, b1.SCOPE_ERROR if mode == "target" else b1.GATE_ERROR
        )


@pytest.mark.parametrize(
    "mode",
    [
        "unowned",
        "master",
        "D5",
        "D5-version",
        "protected",
        "raw-fresh",
        "raw-unowned",
        "old-ownership",
        "failed-copy",
    ],
)
async def test_no_name_or_fresh_token_can_forge_ordinary_d3_ownership(tmp_path, mode):
    async with running(tmp_path, suffix=".NEF" if mode.startswith("raw") else ".jpg") as env:
        working = await own_copy(env)
        if mode in {"D5", "D5-version"}:
            master = await observe(env, snapshot(env))
            body = {
                "action": "work_apply",
                "path": env.path,
                "request_id": "D5-copy",
                "expected_token": master["expected_token"],
                "params": {"Exposure2012": 1},
                "workflow": workflow("version" if mode == "D5-version" else "work"),
            }
            task, job = await claim(env, body)
            backup = (await prepare(env, job, master)).json()["backup_path"]
            result = work_outcome(env, job, master, backup, photo="D5-copy")
            assert (await finish(env, job, result)).json() == {"ok": True}
            working = (await task).json()["snapshot"]
        elif mode in {"unowned", "raw-unowned", "failed-copy"}:
            working = copy.deepcopy(working) | {"photo_id": "not-owned"}
            if mode == "failed-copy":
                master = await observe(env, snapshot(env))
                task, job = await claim(
                    env,
                    {
                        "action": "apply",
                        "path": env.path,
                        "request_id": "failed-creation",
                        "expected_token": master["expected_token"],
                        "params": {"Exposure2012": 1},
                    },
                )
                assert (await finish(env, job, bridge.error("sdk_error", True))).json() == {
                    "ok": True
                }
                await task
        elif mode in {"master", "raw-fresh"}:
            working = snapshot(env) | {"catalog_id": env.catalog}
        elif mode == "protected":
            working = working | {"copy_name": "protected"}
        elif mode == "old-ownership":
            env.service.clock.now += 6
            env.instance = "new-worker"
            await poll(env)
            working = working | {"instance_id": env.instance}
        await capability(env, working)
        baseline = await observe(env, working)
        code = (
            "protected_photo"
            if mode == "protected"
            else "immutable_version"
            if mode == "D5-version"
            else timing.SCOPE_ERROR
        )
        await assert_denied_unchanged(env, request(env, baseline), code)


async def test_a_consumes_old_token_and_noop_has_no_two_record_admission(tmp_path):
    async with running(tmp_path) as env:
        old = await own_copy(env)
        await capability(env, old)
        await assert_denied_unchanged(env, request(env, old), "stale_token")
        fresh = await observe(env, old)
        body = request(env, fresh)
        body["apply"]["params"] = {"Exposure2012": 1}
        await assert_denied_unchanged(env, body, timing.SCOPE_ERROR)
        body["apply"]["params"] = {}
        await assert_denied_unchanged(env, body, "invalid_params")
        assert fresh["expected_token"] != old["expected_token"]
        _, _, public = await complete(env, request(env, fresh))
        assert public["ok"] is True


@pytest.mark.parametrize("left,right", list(itertools.combinations(ID_PATHS, 2)))
async def test_four_ids_pairwise_distinct_at_admission(tmp_path, left, right):
    async with running(tmp_path) as env:
        body = request(env, await ready(env))
        set_at(body, left, "collision")
        set_at(body, right, "collision")
        await assert_denied_unchanged(env, body, timing.SCOPE_ERROR)


@pytest.mark.parametrize("id_path", ID_PATHS)
@pytest.mark.parametrize("existing", ["cap", "own-copy"])
async def test_no_four_ids_can_borrow_existing_receipts(tmp_path, id_path, existing):
    async with running(tmp_path) as env:
        body = request(env, await ready(env))
        set_at(body, id_path, existing)
        code = (
            b1.GATE_ERROR
            if existing == "cap" and id_path == ("create", "request_id")
            else timing.SCOPE_ERROR
            if existing == "cap"
            else "request_id_conflict"
        )
        await assert_denied_unchanged(env, body, code, written=id_path == ("request_id",))


@pytest.mark.parametrize("id_path", ID_PATHS)
@pytest.mark.parametrize("state", ["queued", "claimed", "done", "unknown"])
async def test_all_reserved_ids_block_ordinary_requests(tmp_path, id_path, state, monkeypatch):
    # Only the unknown case needs the fast claim timeout; for queued/claimed the
    # short wall clock would let the pending task expire mid-assertion under load.
    if state == "unknown":
        monkeypatch.setattr(snapshot_timing_bridge, "CLAIM_WAIT", 0.04)
    async with running(tmp_path) as env:
        before = await ready(env)
        body = request(env, before)
        if state == "queued":
            await queued(env, body)
        elif state == "done":
            await complete(env, body)
        else:
            task, _ = await claim(env, body)
            if state == "unknown":
                assert (await task).json()["code"] == "unknown_outcome"
        rid = body
        for key in id_path:
            rid = rid[key]
        original = disk_bytes(env)
        requests = [
            body["apply"] | {"request_id": rid},
            body["create"] | {"request_id": rid},
            {
                "action": "snapshot_probe",
                "path": env.path,
                "request_id": rid,
                "target": body["target"],
            },
        ]
        for ordinary in requests:
            reply = await call(env, **ordinary)
            assert reply.status_code == 409 and reply.json()["code"] == "request_id_conflict"
            assert disk_bytes(env) == original
        assert not (await poll(env, ready=False)).json()["job"]


@pytest.mark.parametrize("placement", sorted(timing.PLACEMENTS))
async def test_real_lua_child_is_normal_b1_origin_for_rollback_then_delete(tmp_path, placement):
    async with running(tmp_path) as env, lua_worker(env) as worker:
        before = await ready(env)
        body = request(env, before, placement=placement)
        public, _ = await worker.run(body)
        assert public["ok"] is True
        creation = copy.deepcopy(env.service.store.load()[body["create"]["request_id"]])
        for operation in ("rollback", "delete"):
            follow = copy.deepcopy(body["create"])
            follow.update(
                request_id="normal-" + operation,
                operation=operation,
                origin_request_id=body["create"]["request_id"],
                call={"context": "catalog_write", "arguments": [{"kind": "snapshot"}]},
                selector={
                    "return_index": 1,
                    "entry_path": [1],
                    "name_path": ["name"],
                    "value_path": ["id"],
                },
            )
            bad = follow | {
                "request_id": "parent-as-origin",
                "origin_request_id": body["request_id"],
            }
            await assert_denied_unchanged(env, bad, b1.SCOPE_ERROR)
            receipt, _ = await worker.run(follow)
            assert receipt["ok"] is True and receipt["write_probe"]["operation"] == operation
            exact(env.service.store.load()[creation["request_id"]], creation)
        state = await worker.exchange({"command": "state"})
        assert state["creates"] == state["copies"] == state["rollbacks"] == state["deletes"] == 1
        assert state["entries"] == []


@pytest.mark.parametrize("stage", ["admission", "claim", "prepare"])
async def test_token_ttl_is_rechecked_without_extending_it(tmp_path, stage):
    async with running(tmp_path) as env:
        baseline = await ready(env)
        body = request(env, baseline)
        if stage == "claim":
            await queued(env, body)
        elif stage == "prepare":
            _, job = await claim(env, body)
        env.service.clock.now += 31
        await poll(env, ready=False)
        original = disk_bytes(env)
        response = (
            await call(env, **body)
            if stage == "admission"
            else await poll(env)
            if stage == "claim"
            else await prepare(env, job, baseline)
        )
        assert response.status_code == 409 and response.json()["code"] == "stale_token"
        assert disk_bytes(env) == original


@pytest.mark.parametrize(
    "field", ["catalog_id", "photo_id", "path", "expected_token", "copy_name", "settings"]
)
async def test_parent_prepare_rejects_baseline_drift_before_backup(tmp_path, field):
    async with running(tmp_path) as env:
        baseline = await ready(env)
        task, job = await claim(env, request(env, baseline))
        changed = copy.deepcopy(baseline)
        changed[field] = {"Exposure2012": 3} if field == "settings" else "drifted"
        original = disk_bytes(env)
        response = await prepare(env, job, changed)
        assert response.json() == bridge.error("stale_snapshot", True)
        assert disk_bytes(env) == original
        assert (await prepare(env, job, baseline)).json()["ok"] is True
        parent = env.service.store.load()[job["request_id"]]
        assert (await finish(env, job, outcome(parent))).json() == {"ok": True}
        assert (await task).json()["ok"] is True


RESULT_MUTATIONS = [
    (("ok",), 1),
    (("may_have_written",), False),
    (("may_have_written",), 1),
    (("code",), "private SDK exception"),
    (("timing_probe", "content_verified"), True),
    (("timing_probe", "catalog_verified"), True),
    (("timing_probe", "placement"), "same_task"),
    (("timing_probe", "apply_request_id"), "other"),
    (("timing_probe", "create_request_id"), "other"),
    (("timing_probe", "observation_request_id"), "other"),
    (("timing_probe", "target", "photo_id"), "master"),
    (("timing_probe", "target", "path"), "/not-a-tmp-file.jpg"),
    (("timing_probe", "apply_result", "snapshot", "photo_id"), "new-copy"),
    (("timing_probe", "apply_result", "snapshot", "copy_name"), "other"),
    (("timing_probe", "apply_result", "snapshot", "instance_id"), "old-worker"),
    (("timing_probe", "apply_result", "snapshot", "params", "Exposure2012"), False),
    (("timing_probe", "apply_result", "snapshot", "settings", "Exposure2012"), 1),
    (("timing_probe", "apply_result", "source", "photo_id"), "master"),
    (("timing_probe", "apply_result", "backup_path"), "/not-our-backup.json"),
    (("timing_probe", "apply_result", "history_verified"), True),
    (("timing_probe", "apply_result", "preview_verified"), True),
    (("timing_probe", "apply_result", "sdk_verified"), 1),
    (("timing_probe", "create_result", "write_probe", "target", "photo_id"), "master"),
    (("timing_probe", "create_result", "write_probe", "call", "arguments", 1, "value"), False),
    (("timing_probe", "create_result", "write_probe", "task_completed_at"), 1),
    (("timing_probe", "create_result", "write_probe", "catalog_verified"), True),
    (("timing_probe", "observation_result", "may_have_written"), True),
    (("timing_probe", "observation_result", "probe", "mutation_performed"), True),
    (("timing_probe", "events", 0, "at"), True),
    (("timing_probe", "events", 1, "event"), "apply_returned"),
    (("timing_probe", "events"), []),
    (("timing_probe", "apply_result"), []),
    (("timing_probe", "create_result"), False),
    (("timing_probe", "observation_result"), {}),
]


@pytest.mark.parametrize("path,value", RESULT_MUTATIONS)
async def test_invalid_result_never_touches_parent_child_backup_or_audit(tmp_path, path, value):
    async with running(tmp_path) as env:
        body = request(env, await ready(env))
        task, job, parent = await prepared(env, body)
        clean = outcome(parent)
        invalid = copy.deepcopy(clean)
        set_at(invalid, path, value)
        original, jobs = disk_bytes(env), copy.deepcopy(env.service.jobs)
        response = await finish(env, job, invalid)
        assert response.status_code in {400, 409}, response.text
        assert response.json()["may_have_written"] is True
        assert disk_bytes(env) == original and env.service.jobs == jobs
        assert env.service.observed == {} and env.service.failed is False
        assert (await finish(env, job, clean)).json() == {"ok": True}
        assert (await task).json()["ok"] is True


async def test_independent_child_ack_cannot_finish_or_skip_parent(tmp_path):
    async with running(tmp_path) as env:
        body = request(env, await ready(env))
        task, job, parent = await prepared(env, body)
        clean = outcome(parent)
        original = disk_bytes(env)
        for child, response in (
            (job["create"], clean["timing_probe"]["create_result"]),
            (job["apply"], clean["timing_probe"]["apply_result"]),
            (
                job | {"request_id": job["observation_request_id"]},
                clean["timing_probe"]["observation_result"],
            ),
        ):
            denied = await finish(env, child, response)
            assert denied.status_code == 409 and denied.json()["may_have_written"] is True
            assert disk_bytes(env) == original and env.service.active == job["request_id"]
        assert (await finish(env, job, clean)).json() == {"ok": True}
        await task
        original = disk_bytes(env)
        denied = await finish(env, job["create"], clean["timing_probe"]["create_result"])
        assert denied.json() == bridge.error("not_claimed", True)
        assert disk_bytes(env) == original
        changed = copy.deepcopy(clean)
        changed["timing_probe"]["observation_result"]["probe"]["settings"]["Opaque"] = 7
        denied = await finish(env, job, changed)
        assert denied.json() == bridge.error("result_conflict", True)
        assert disk_bytes(env) == original
        conflict = copy.deepcopy(body)
        conflict["apply"]["params"]["Exposure2012"] = 3
        denied = await call(env, **conflict)
        assert denied.json() == bridge.error("request_id_conflict", True)
        assert disk_bytes(env) == original


@pytest.mark.parametrize(
    "field,value",
    [
        ("protocol", True),
        ("server_epoch", "old"),
        ("instance_id", "foreign"),
        ("request_id", "absent"),
    ],
)
async def test_result_envelope_drift_is_uncertain_and_side_effect_free(tmp_path, field, value):
    async with running(tmp_path) as env:
        task, job, parent = await prepared(env, request(env, await ready(env)))
        original = disk_bytes(env)
        denied = await finish(env, job | {field: value}, outcome(parent))
        assert denied.status_code in {400, 409} and denied.json()["may_have_written"] is True
        assert disk_bytes(env) == original
        assert (await finish(env, job, outcome(parent))).json() == {"ok": True}
        await task


@pytest.mark.parametrize("member", bridge.PROBE_GATE_METHODS)
async def test_real_lua_nonfunction_preflight_keeps_original_code(tmp_path, member):
    async with running(tmp_path) as env, lua_worker(env) as worker:
        baseline = await ready(env)
        await worker.exchange({"command": "sdk", "mode": "nonfunction", "member": member})
        before = await worker.exchange({"command": "state"})
        public, job = await worker.run(request(env, baseline))
        assert public["code"] == "snapshot_api_unavailable" and public["ok"] is False
        assert public["may_have_written"] is False
        after = await worker.exchange({"command": "state"})
        assert after["sets"] == before["sets"] and after["creates"] == before["creates"] == 0
        assert "backup_path" not in env.service.jobs[job["request_id"]]
        child = env.service.store.load()[job["create"]["request_id"]]
        assert child["state"] == "done" and child["response"] == bridge.error("cancelled")
        assert env.service.active is None


@pytest.mark.parametrize("member", ("copySettingsForSnapshot", "snapshotName"))
async def test_real_lua_observed_member_nonfunction_preflight_does_not_block(
        tmp_path, member):
    async with running(tmp_path) as env, lua_worker(env) as worker:
        baseline = await ready(env)
        await worker.exchange({"command": "sdk", "mode": "nonfunction", "member": member})
        public, job = await worker.run(request(env, baseline))
        # A2: the two non-method names are pure observations; the preflight A probe
        # records their type without failing, and the timing experiment proceeds.
        assert public["code"] == "ok" and public["may_have_written"] is True, public
        probe = public["timing_probe"]["observation_result"]["probe"]
        assert probe["gate_version"] == 2 and probe["members"][member] == "boolean"
        state = await worker.exchange({"command": "state"})
        assert state["copies"] == state["creates"] == 1


@pytest.mark.parametrize("placement", sorted(timing.PLACEMENTS))
@pytest.mark.parametrize(
    "mode,code",
    [
        ("setter", "sdk_error"),
        ("create", "snapshot_write_probe_failed"),
        ("observe", "snapshot_probe_failed"),
    ],
)
async def test_real_lua_phase_failures_keep_original_codes_and_flags(
    tmp_path, placement, mode, code
):
    async with running(tmp_path) as env, lua_worker(env) as worker:
        body = request(env, await ready(env), placement=placement)
        await worker.exchange({"command": "sdk", "mode": mode})
        public, job = await worker.run(body)
        assert public["ok"] is False and public["code"] == code
        assert public["may_have_written"] is True
        evidence = public["timing_probe"]
        phase = {"setter": "apply", "create": "create", "observe": "observation"}[mode]
        assert evidence[phase + "_result"]["code"] == code
        assert evidence["catalog_verified"] is evidence["content_verified"] is False
        assert "synthetic private" not in json.dumps(public)
        stored = env.service.store.load()
        exact(
            stored[job["request_id"]]["response"],
            {k: public[k] for k in timing.RESULT_FIELDS | {"timing_probe"}},
        )
        child = stored[job["create"]["request_id"]]
        assert child["state"] == "done"
        assert env.service.cache is env.service.active is None


@pytest.mark.parametrize(
    "code,written,child_state",
    [
        ("snapshot_timing_probe_failed", False, "done"),
        ("snapshot_timing_probe_failed", True, "unknown"),
        ("result_invalid", True, "unknown"),
        ("cancelled", False, "done"),
    ],
)
async def test_bare_failure_flags_preserve_child_uncertainty(tmp_path, code, written, child_state):
    async with running(tmp_path) as env:
        body = request(env, await ready(env))
        task, job = await claim(env, body)
        clean = bridge.error(code, written)
        assert (await finish(env, job, clean)).json() == {"ok": True}
        exact((await task).json(), clean | {"path": env.path, "request_id": job["request_id"]})
        child = env.service.store.load()[job["create"]["request_id"]]
        assert child["state"] == child_state
        assert child["response"]["may_have_written"] is written
        assert env.service.active == (job["request_id"] if written else None)
        if written:
            assert (await call(env, "snapshot", path=env.path)).json()["code"] == "busy"
            env.service.clock.now += 6
            assert (await poll(env, instance_id="replacement")).json()["code"] == "session_busy"
    async with running(tmp_path, enabled=False) as env:
        assert env.service.active == (job["request_id"] if written else None)
        assert (await poll(env)).json()["job"] is False


@pytest.mark.parametrize("late", [False, True])
async def test_unknown_restart_global_block_and_late_ack(tmp_path, monkeypatch, late):
    monkeypatch.setattr(snapshot_timing_bridge, "CLAIM_WAIT", 0.03)
    async with running(tmp_path) as env:
        body = request(env, await ready(env))
        task, job, parent = await prepared(env, body)
        unknown = (await task).json()
        assert unknown == bridge.error(
            "unknown_outcome",
            True,
            path=env.path,
            request_id=job["request_id"],
            backup_path=parent["backup_path"],
        )
        assert env.service.active == job["request_id"]
        for rid in (job["request_id"], job["create"]["request_id"]):
            assert env.service.store.load()[rid]["state"] == "unknown"
        other = Path(env.path).with_name("other.jpg")
        other.touch()
        assert (await call(env, "snapshot", path=str(other))).json()["code"] == "busy"
        assert (await poll(env)).json()["job"] is False
        env.service.clock.now += 6
        assert (await poll(env, instance_id="replacement")).json()["code"] == "session_busy"
        if late:
            env.service.snapshot_timing_probe_enabled = False
            env.service.snapshot_write_probe_allow = ()
            env.service.snapshot_probe_catalog = None
            assert (await finish(env, job, outcome(parent))).json() == {"ok": True}
            assert env.service.active is None
        public = (await call(env, "result", path=env.path, request_id=job["request_id"])).json()
    async with running(tmp_path, enabled=False) as env:
        assert env.service.epoch != job["server_epoch"]
        assert (
            await call(env, "result", path=env.path, request_id=job["request_id"])
        ).json() == public
        assert (await poll(env)).json()["job"] is False
        assert (await finish(env, job, outcome(parent))).json() == bridge.error(
            "session_mismatch", True
        )
        if not late:
            assert env.service.active == job["request_id"]
            assert (await call(env, "snapshot", path=env.path)).json()["code"] == "busy"
            assert (await poll(env, instance_id="replacement")).json()["code"] == "session_busy"


@pytest.mark.parametrize("claimed", [False, True])
async def test_disconnect_cancels_group_without_replaying(tmp_path, claimed):
    async with running(tmp_path) as env:
        body = request(env, await ready(env))
        task = (await claim(env, body))[0] if claimed else await queued(env, body)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        state = "unknown" if claimed else "expired"
        records = env.service.store.load()
        for rid in (body["request_id"], body["create"]["request_id"]):
            assert records[rid]["state"] == state and records[rid]["claimed"] is claimed
        assert env.service.active == (body["request_id"] if claimed else None)
        assert env.service.events == {}
        assert (await poll(env)).json()["job"] is False


@pytest.mark.parametrize("phase", ["admission", "claim", "result"])
@pytest.mark.parametrize("position", [1, 2])
@pytest.mark.parametrize("after_save", [False, True])
async def test_partial_two_record_persistence_fails_closed(
    tmp_path, monkeypatch, phase, position, after_save
):
    async with running(tmp_path) as env:
        body = request(env, await ready(env))
        task = None
        if phase == "claim":
            task = await queued(env, body)
        elif phase == "result":
            task, job, parent = await prepared(env, body)
        original_save = env.service.store.save
        count = 0

        def interrupted(record, **kwargs):
            nonlocal count
            count += 1
            if count == position and not after_save:
                raise OSError("synthetic interrupted pair")
            original_save(record, **kwargs)
            if count == position:
                raise OSError("synthetic interrupted pair after fsync")

        with monkeypatch.context() as patch:
            patch.setattr(env.service.store, "save", interrupted)
            response = (
                await call(env, **body)
                if phase == "admission"
                else await poll(env)
                if phase == "claim"
                else await finish(env, job, outcome(parent))
            )
            assert response.status_code == 503 and response.json()["code"] == "storage_failed"
            assert response.json()["may_have_written"] is True
            assert response.json()["durable"] is False
            assert env.service.failed is True and count == position
            if task:
                returned = await asyncio.wait_for(task, 1)
                assert returned.json()["code"] == "storage_failed", returned.text
            frozen = disk_bytes(env)
            assert (await poll(env)).status_code == 503
            assert (await call(env, "snapshot", path=env.path)).json()["code"] == "storage_failed"
            assert disk_bytes(env) == frozen
        persisted = {
            path.name: env.service.store.read(path)["job"]
            for path in env.service.store.jobs.iterdir()
        }
        has_parent = filename(body["request_id"]) in persisted
        has_child = filename(body["create"]["request_id"]) in persisted
        assert not has_child or has_parent
    # Missing child is an invalid group, never a standalone B1 permission. All
    # other interrupted writes must either refuse startup or retain exclusion.
    if has_parent and not has_child:
        with pytest.raises(OSError, match="invalid"):
            async with running(tmp_path):
                pytest.fail("orphan timing parent accepted")
    else:
        async with running(tmp_path) as env:
            assert (await poll(env)).json()["job"] is False
            # Successful startup may not manufacture a journal it cannot read.
            loaded = env.service.store.load()
            pending = [
                loaded[rid]
                for rid in (body["request_id"], body["create"]["request_id"])
                if rid in loaded
                and loaded[rid]["claimed"]
                and loaded[rid]["state"] not in {"done", "expired"}
            ]
            if pending:
                assert env.service.active is not None
                assert (await call(env, "snapshot", path=env.path)).json()["code"] == "busy"
                assert (await poll(env, instance_id="replacement")).json()["code"] == "session_busy"


@pytest.mark.parametrize("stage", ["backup", "audit-child", "audit-parent"])
async def test_backup_or_result_audit_failure_never_acks_success(tmp_path, monkeypatch, stage):
    async with running(tmp_path) as env:
        body = request(env, await ready(env))
        task, job = await claim(env, body)
        if stage != "backup":
            assert (
                await prepare(env, job, env.service.jobs[job["request_id"]]["baseline"])
            ).json()["ok"]
        parent = env.service.store.load()[job["request_id"]]
        original = env.service.audit.append

        def fail_audit(record):
            rid = body["create"]["request_id"] if stage == "audit-child" else body["request_id"]
            if record["request_id"] == rid:
                raise OSError("synthetic audit failure")
            original(record)

        with monkeypatch.context() as patch:
            if stage == "backup":
                patch.setattr(env.service.store, "backup", Mock(side_effect=OSError("synthetic")))
                response = await prepare(env, job, parent["baseline"])
            else:
                patch.setattr(env.service.audit, "append", fail_audit)
                response = await finish(env, job, outcome(parent))
            assert response.status_code == 503 and response.json()["durable"] is False
            assert response.json()["may_have_written"] is True
            assert env.service.failed is True
            assert (await task).json()["code"] == "storage_failed"
            assert (await poll(env)).status_code == 503


@pytest.mark.parametrize("mode", ["disabled", "read", "no-create", "other-catalog"])
async def test_history_never_reauthorizes_or_refreshes_tokens(tmp_path, mode):
    async with running(tmp_path) as env:
        body = request(env, await ready(env))
        job, result, public = await complete(env, body)
        child_id = body["create"]["request_id"]
        child_public = (await call(env, "result", path=env.path, request_id=child_id)).json()
        prior = disk_bytes(env)
    async with running(
        tmp_path,
        enabled=mode != "disabled",
        level=Level.READ if mode == "read" else Level.PATCH,
        allowed=("delete",) if mode == "no-create" else ALL,
    ) as env:
        if mode == "other-catalog":
            other = Path(env.catalog).with_name("other.lrcat")
            other.touch()
            env.service.snapshot_probe_catalog = str(other)
        assert (
            await call(env, "result", path=env.path, request_id=job["request_id"])
        ).json() == public
        assert (
            await call(env, "result", path=env.path, request_id=child_id)
        ).json() == child_public
        assert (
            env.service.cache
            is env.service.cache_request_id
            is env.service.mask_capabilities
            is None
        )
        assert (await poll(env)).json()["job"] is False
        denied = await call(env, **body)
        code = {
            "disabled": "snapshot_timing_probe_disabled",
            "read": "level_denied",
            "no-create": "snapshot_write_probe_forbidden",
            "other-catalog": b1.SCOPE_ERROR,
        }[mode]
        assert denied.json() == bridge.error(code, True)
        assert (await finish(env, job, result)).json() == bridge.error("session_mismatch", True)
        assert disk_bytes(env) == prior


async def test_restart_current_d3_still_cannot_borrow_historical_a_or_observation(tmp_path):
    async with running(tmp_path) as env:
        body = request(env, await ready(env))
        _, _, public = await complete(env, body)
    async with running(tmp_path) as env:
        # A new real D3 admission in the current generation, not old ownership.
        initial = await observe(env)
        task, job = await claim(
            env,
            {
                "action": "apply",
                "path": env.path,
                "request_id": "new-ownership",
                "expected_token": initial["expected_token"],
                "params": {"Exposure2012": 1},
            },
        )
        backup = (await prepare(env, job, initial)).json()["backup_path"]
        after = copy.deepcopy(initial)
        after.update(
            photo_id="20",
            copy_name="PLNT|working",
            is_virtual_copy=True,
            expected_token="current-owned",
        )
        after["settings"]["Exposure2012"] = after["params"]["Exposure2012"] = 1
        sdk = {
            "ok": True,
            "code": "ok",
            "changed": True,
            "snapshot": after,
            "source": job["target"],
            "sdk_verified": True,
            "history_verified": False,
            "preview_verified": False,
            "backup_path": backup,
        }
        assert (await finish(env, job, sdk)).json() == {"ok": True}
        await task
        fresh = await observe(env, after)
        assert (await call(env, "result", path=env.path, request_id="timing")).json() == public
        await assert_denied_unchanged(env, request(env, fresh, rid="new-timing"), b1.GATE_ERROR)
        observation = request(env, fresh, rid="observation-cannot-authorize")
        observation["create"].update(
            capability_request_id=body["observation_request_id"], name="PLNT|probe-timing-observe|x"
        )
        await assert_denied_unchanged(env, observation, b1.GATE_ERROR)


@pytest.mark.parametrize(
    "mode",
    [
        "parent-request",
        "parent-baseline",
        "changes",
        "child-wire",
        "child-permit",
        "child-response",
        "missing-child",
        "missing-cap",
        "cap-failed",
        "parent-action",
        "both-actions",
        "child-id",
    ],
)
async def test_generated_journal_corruption_fails_closed_on_restart(tmp_path, mode):
    async with running(tmp_path) as env:
        body = request(env, await ready(env))
        await complete(env, body)
        if mode in {"missing-child", "missing-cap"}:
            rid = body["create"]["request_id"] if mode == "missing-child" else "cap"
            (env.service.store.jobs / filename(rid)).unlink()
        else:
            rid = (
                body["create"]["request_id"]
                if mode.startswith("child")
                else "cap"
                if mode == "cap-failed"
                else body["request_id"]
            )

            def tamper(record):
                if mode == "parent-request":
                    record["request"]["placement"] = "same_task"
                    record["fingerprint"] = bridge.digest(record["request"])
                elif mode == "parent-baseline":
                    record["baseline"]["photo_id"] = "another"
                elif mode == "changes":
                    record["changes"] = {}
                elif mode == "child-wire":
                    record["name"] += "-drift"
                    record["request"]["name"] = record["name"]
                    record["fingerprint"] = bridge.digest(record["request"])
                elif mode == "child-permit":
                    record["permit"]["operations"] = ["create"]
                elif mode == "child-response":
                    record["response"]["write_probe"]["after"]["settings"]["opaque"] = 9
                elif mode == "cap-failed":
                    record["response"] = bridge.error("sdk_error")
                elif mode == "parent-action":
                    record["action"] = "apply"
                elif mode == "both-actions":
                    record["action"] = record["request"]["action"] = "apply"
                    record["fingerprint"] = bridge.digest(record["request"])
                elif mode == "child-id":
                    record["request_id"] = "foreign"

            corrupt(env, rid, tamper)
    with pytest.raises(OSError, match="invalid"):
        async with running(tmp_path):
            pytest.fail("corrupt B2 group was loaded")


@pytest.mark.parametrize("reference", ["parent", "child", "capability"])
@pytest.mark.parametrize("stage", ["claim", "prepare", "result"])
async def test_durable_references_rechecked_at_each_boundary(tmp_path, reference, stage):
    async with running(tmp_path) as env:
        body = request(env, await ready(env))
        if stage == "claim":
            await queued(env, body)
        elif stage == "prepare":
            _, job = await claim(env, body)
        else:
            _, job, parent = await prepared(env, body)
        rid = {
            "parent": body["request_id"],
            "child": body["create"]["request_id"],
            "capability": "cap",
        }[reference]
        (env.service.store.jobs / filename(rid)).unlink()
        original = disk_bytes(env)
        if stage == "claim":
            response = await poll(env)
        elif stage == "prepare":
            response = await prepare(env, job, env.service.jobs[body["request_id"]]["baseline"])
        else:
            response = await finish(env, job, outcome(parent))
        assert response.status_code in {409, 503}, response.text
        assert disk_bytes(env) == original
        assert env.service.jobs[body["request_id"]]["state"] == (
            "queued" if stage == "claim" else "claimed"
        )


async def test_b1_origin_actual_before_is_checked_before_any_parent_audit(tmp_path):
    async with running(tmp_path) as env:
        baseline = await ready(env)
        body = request(env, baseline)
        origin_body = body["create"] | {"request_id": "origin"}
        task, origin = await claim(env, origin_body)
        original_result = b1_outcome(origin)
        assert (await finish(env, origin, original_result)).json() == {"ok": True}
        await task
        fresh = await observe(env, baseline)
        body = request(env, fresh)
        body["create"]["origin_request_id"] = "origin"
        task, job, parent = await prepared(env, body)
        clean = outcome(parent)
        # Bind to the independent getter tree from the real B1 origin, not name-only.
        clean["timing_probe"]["create_result"]["write_probe"]["before"]["listing"] = copy.deepcopy(
            original_result["write_probe"]["after"]["listing"]
        )
        invalid = copy.deepcopy(clean)
        invalid["timing_probe"]["create_result"]["write_probe"]["before"]["listing"]["values"][0][
            0
        ]["id"] = 999
        before = disk_bytes(env)
        rejected = await finish(env, job, invalid)
        assert rejected.json() == bridge.error(b1.SCOPE_ERROR, True)
        assert disk_bytes(env) == before
        assert (await finish(env, job, clean)).json() == {"ok": True}
        assert (await task).json()["ok"] is True


@asynccontextmanager
async def bridge_client(env, monkeypatch, *, rewrite=None):
    """Use the actual client/ASGI service; optional corruption only on HTTP egress."""
    actual_client = httpx.AsyncClient
    requests = []

    async def observed(req):
        assert req.url.host == "127.0.0.1" and req.url.port == PORT
        requests.append(bridge.decode(req.content))

    async def app(scope, receive, send):
        async def forward(message):
            if rewrite is not None and message["type"] == "http.response.start":
                message = message | {
                    "headers": [
                        (k, v) for k, v in message["headers"] if k.lower() != b"content-length"
                    ]
                }
            if rewrite is not None and message["type"] == "http.response.body" and message["body"]:
                assert not message.get("more_body", False)
                value = bridge.decode(message["body"])
                rewrite(value)
                message = message | {"body": bridge.encoded(value)}
            await send(message)

        await env.app(scope, receive, forward)

    def connected(**kwargs):
        assert kwargs["trust_env"] is kwargs["follow_redirects"] is False
        return actual_client(
            transport=httpx.ASGITransport(app=app), event_hooks={"request": [observed]}, **kwargs
        )

    with monkeypatch.context() as patch:
        patch.setattr(bridge.httpx, "AsyncClient", connected)
        yield bridge.BridgeClient(env.settings), requests


@pytest.mark.parametrize("placement", sorted(timing.PLACEMENTS))
async def test_bridgeclient_initial_call_and_history_real_asgi(tmp_path, monkeypatch, placement):
    async with running(tmp_path) as env:
        body = request(env, await ready(env), placement=placement)
        async with bridge_client(env, monkeypatch) as (client, requests):
            task = asyncio.create_task(client.call(**body))
            env.tasks.append(task)
            for _ in range(200):
                await asyncio.sleep(0.001)
                job = (await poll(env)).json()["job"]
                if job:
                    break
            assert job, "BridgeClient request was never admitted"
            parent = env.service.store.load()[job["request_id"]]
            assert (await prepare(env, job, parent["baseline"])).json()["ok"]
            parent = env.service.store.load()[job["request_id"]]
            sdk = outcome(parent)
            assert (await finish(env, job, sdk)).json() == {"ok": True}
            public = await task
            assert public["ok"] is True and public["timing_probe"] == sdk["timing_probe"]
            before = disk_bytes(env)
            assert await client.call(**body) == public
            assert (
                await client.call("result", path=env.path, request_id=body["request_id"]) == public
            )
            assert disk_bytes(env) == before and len(requests) == 3
            assert requests[0] == requests[1] == body
            assert env.service.cache is None


@pytest.mark.parametrize("action", [timing.ACTION, "result"])
@pytest.mark.parametrize("tamper", ["flags", "ids", "events", "target", "backup", "shape"])
async def test_bridgeclient_rejects_corrupted_real_asgi_response_without_retry(
    tmp_path, monkeypatch, action, tamper
):
    async with running(tmp_path) as env:
        body = request(env, await ready(env))
        await complete(env, body)
        before = disk_bytes(env)

        def corrupt_response(value):
            evidence = value["timing_probe"]
            if tamper == "flags":
                evidence["content_verified"] = True
            elif tamper == "ids":
                evidence["observation_request_id"] = evidence["apply_request_id"]
            elif tamper == "events":
                evidence["events"].pop(0)
            elif tamper == "target":
                evidence["create_result"]["write_probe"]["target"]["photo_id"] = "other"
            elif tamper == "backup":
                value["backup_path"] = str(Path(value["backup_path"]).with_name("other.json"))
            else:
                evidence["apply_result"] = []

        async with bridge_client(env, monkeypatch, rewrite=corrupt_response) as (client, requests):
            arguments = (
                {k: v for k, v in body.items() if k != "action"}
                if action == timing.ACTION
                else {"path": env.path, "request_id": body["request_id"]}
            )
            denied = await client.call(action, **arguments)
            assert denied == bridge.error(
                "bridge_invalid_response", True, request_id=body["request_id"]
            )
            assert len(requests) == 1 and disk_bytes(env) == before


@pytest.mark.parametrize("at_child", [False, True])
async def test_storage_failed_keeps_parent_observed_result_for_real_client(
    tmp_path, monkeypatch, at_child
):
    async with running(tmp_path) as env:
        body = request(env, await ready(env))
        task, job, parent = await prepared(env, body)
        clean = outcome(parent)
        original = env.service.store.save
        broken_id = body["create"]["request_id"] if at_child else body["request_id"]

        def fail_save(record, **kwargs):
            if record["request_id"] == broken_id:
                raise OSError("synthetic storage failure")
            original(record, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(env.service.store, "save", fail_save)
            reply = await finish(env, job, clean)
            assert reply.status_code == 503
            public = (await task).json()
            assert public["code"] == "storage_failed" and public["durable"] is False
            assert public["may_have_written"] is True
            # The fully validated parent evidence must not disappear merely because
            # the first of the two durable result writes failed.
            assert public.get("observed_result") == clean
            async with bridge_client(env, monkeypatch) as (client, requests):
                assert (
                    await client.call("result", path=env.path, request_id=body["request_id"])
                    == public
                )
                assert len(requests) == 1


@pytest.mark.parametrize("action", sorted(bridge.SIDE_EFFECT_ACTIONS))
@pytest.mark.parametrize("state", ["queued", "claimed", "unknown"])
async def test_f5_enumerates_every_side_effect_including_timing_without_skips(
    tmp_path, monkeypatch, action, state
):
    assert timing.ACTION in bridge.SIDE_EFFECT_ACTIONS
    # Shorten the claim waits only when the background request is *meant* to hit
    # its claim deadline and resolve as unknown_outcome before `frozen` sampling.
    # With state queued/claimed the previous unconditional 30 ms walls let the
    # still-running background task expire during the real ASGI probe round trip
    # under load, advancing the durable job/audit state after `disk_bytes(env)`
    # was sampled. Production-sized budgets keep those tasks pending throughout.
    if state == "unknown":
        monkeypatch.setattr(snapshot_timing_bridge, "CLAIM_WAIT", 0.03)
        monkeypatch.setattr(bridge, "MASK_CLAIM_WAIT", 0.03)
        monkeypatch.setattr(bridge, "APPLY_CLAIM_WAIT", 0.1)
        wait = 2.0  # Generous admission window; the patched claim wait bounds the run.
    else:
        wait = 3.0  # create_app's ceiling; the queued deadline must outlive all assertions.
    async with running(tmp_path, wait=wait) as env:
        # Existing F5 flow creates its own failed tracked edit through real ASGI.
        # The low-level action uses another spelling, never a fabricated ledger.
        f5 = copy.copy(env)
        f5.path = str(Path(env.path).parent) + "/./" + Path(env.path).name
        await fail_edit(f5)
        if action == timing.ACTION:
            value = request(env, await ready(env))
        else:
            value = await side_effect_request(f5, action, env.path)
        if state == "queued":
            task = enqueue(env, value)
            for _ in range(200):
                if env.service.active:
                    break
                if task.done():
                    pytest.fail(f"F5 primitive rejected: {task.result().text}")
                await asyncio.sleep(0.001)
        else:
            task, _ = await claim(env, value)
            if state == "unknown":
                assert (await task).json()["code"] == "unknown_outcome"
        rid = env.service.active
        assert rid is not None
        ledger = workbench.load(env.service)
        assert ledger.jobs[rid]["state"] == state
        frozen = disk_bytes(env)
        response = await call(env, **probe_body(f5))
        assert response.json()["code"] == "busy"
        # Isolate F5's global enumeration from the already-tested active-slot gate.
        # The ledger itself is the actual durable state, not seeded/mutated records.
        idle = copy.copy(env.service)
        idle.active = None
        idle.photo = Mock(side_effect=AssertionError("historical path access is forbidden"))
        with pytest.raises(bridge.Failure, match="^session_blocked$"):
            workbench.resolution_admission(idle, ledger, probe_body(f5))
        idle.photo.assert_not_called()
        assert disk_bytes(env) == frozen


@pytest.mark.parametrize("state", ["done", "expired"])
async def test_f5_terminal_timing_does_not_block_new_resolution_inspection(tmp_path, state):
    async with running(tmp_path, wait=0.1) as env:
        f5 = copy.copy(env)
        f5.path = str(Path(env.path).parent) + "/./" + Path(env.path).name
        await fail_edit(f5)
        body = request(env, await ready(env))
        if state == "done":
            await complete(env, body)
        else:
            public = (await call(env, **body)).json()
            assert public["code"] == "expired" and public["may_have_written"] is False
        ledger = workbench.load(env.service)
        assert ledger.jobs[body["request_id"]]["state"] == state
        assert ledger.jobs[body["create"]["request_id"]]["state"] == state
        assert env.service.active is None
        frozen = {
            rid: copy.deepcopy(ledger.jobs[rid])
            for rid in (body["request_id"], body["create"]["request_id"])
        }
        task, job = await claim(env, probe_body(f5))
        assert job["action"] == "work_snapshot" and "intent" not in job
        observed = snapshot(f5, token="resolution-token")
        assert (
            await finish(env, job, {"ok": True, "code": "ok", "snapshot": observed})
        ).json() == {"ok": True}
        assert (await task).json()["ok"] is True
        for rid, previous in frozen.items():
            exact(env.service.store.load()[rid], previous)


@pytest.mark.parametrize("written", [False, True])
async def test_raw_apply_refusal_is_nested_only_and_cannot_hide_writes(tmp_path, written):
    async with running(tmp_path, suffix=".NEF") as env:
        body = request(env, await ready(env))
        task, job = await claim(env, body)
        parent = env.service.store.load()[body["request_id"]]
        original = disk_bytes(env)
        refused = bridge.error("raw_vc_controller_write_blocked", written)
        response = await finish(env, job, refused)
        assert response.status_code == 400 and response.json()["may_have_written"] is True
        assert disk_bytes(env) == original
        nested = outcome(
            parent | {"backup_path": str(env.service.store.backups / filename("timing"))}
        )
        nested.update(ok=False, code="raw_vc_controller_write_blocked", may_have_written=written)
        evidence = nested["timing_probe"]
        evidence.update(apply_result=refused, create_result=None)
        names = [
            "preflight_started",
            "preflight_finished",
            "apply_task_started",
            "apply_returned",
            "apply_task_exit_observed",
            "observation_task_started",
            "observation_returned",
            "observation_task_exit_observed",
        ]
        evidence["events"] = [{"event": name, "at": index} for index, name in enumerate(names)]
        response = await finish(env, job, nested)
        if written:
            assert response.status_code == 400
            assert disk_bytes(env) == original
            nested["may_have_written"] = False
            evidence["apply_result"]["may_have_written"] = False
            assert (await finish(env, job, nested)).json() == {"ok": True}
        else:
            assert response.json() == {"ok": True}
        public = (await task).json()
        assert public["code"] == "raw_vc_controller_write_blocked"
        assert public["may_have_written"] is False
        assert "backup_path" not in public and env.service.active is None
        assert env.service.store.load()[body["create"]["request_id"]]["response"] == bridge.error(
            "cancelled"
        )


async def test_both_claims_are_fsynced_before_wire_delivery_and_disconnect_is_unknown(
    tmp_path, monkeypatch
):
    async with running(tmp_path) as env:
        body = request(env, await ready(env))
        task = await queued(env, body)
        original = bridge.ClaimResponse.__call__
        inspected = []

        async def disconnect(self, scope, receive, send):
            stored = self.service.store.load()
            for rid in (body["request_id"], body["create"]["request_id"]):
                assert stored[rid]["state"] == "claimed" and stored[rid]["claimed"] is True
            inspected.append(copy.deepcopy(self.job))

            async def disconnected_send(message):
                raise ConnectionError("synthetic ASGI consumer disconnected")

            return await original(self, scope, receive, disconnected_send)

        monkeypatch.setattr(bridge.ClaimResponse, "__call__", disconnect)
        with pytest.raises(ConnectionError, match="synthetic ASGI"):
            await poll(env)
        assert len(inspected) == 1
        assert (await task).json()["code"] == "unknown_outcome"
        for rid in (body["request_id"], body["create"]["request_id"]):
            assert env.service.store.load()[rid]["state"] == "unknown"
        assert env.service.active == body["request_id"]


@pytest.mark.parametrize("action", [[], {}])
async def test_malformed_action_is_400_not_internal_error_after_timing_integration(
    tmp_path, action
):
    async with running(tmp_path) as env:
        await ready(env)
        before = disk_bytes(env)
        response = await call(env, action)
        assert response.status_code == 400 and response.json()["code"] == "invalid_request"
        assert disk_bytes(env) == before


async def test_second_admit_failure_after_parent_fsync_poisoned_before_further_calls(
    tmp_path, monkeypatch
):
    async with running(tmp_path) as env:
        body = request(env, await ready(env))
        original = {str(path): path.read_bytes() for path in env.service.store.jobs.iterdir()}
        admit = env.service.store.admit
        calls = 0

        def second_capacity_failure(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                path = env.service.store.jobs / filename(body["request_id"])
                parent = env.service.store.read(path)["job"]
                exact(parent, env.service.jobs[body["request_id"]])
                assert parent["state"] == "queued" and parent["claimed"] is False
                child_path = env.service.store.jobs / filename(body["create"]["request_id"])
                assert not child_path.exists()
                raise bridge.Failure("queue_capacity", 409)
            return admit(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(env.service.store, "admit", second_capacity_failure)
            response = await call(env, **body)
        assert calls == 2
        # Once the parent is durable, this is NOT a harmless capacity refusal.
        assert response.status_code == 503, response.text
        assert response.json()["code"] == "storage_failed"
        assert response.json()["durable"] is False
        assert env.service.failed is True
        assert env.service.events == {}
        frozen = disk_bytes(env)
        assert all(frozen[path] == contents for path, contents in original.items())
        for response in (await poll(env), await call(env, "snapshot", path=env.path)):
            assert response.status_code == 503
            assert response.json()["code"] == "storage_failed"
        assert disk_bytes(env) == frozen
        assert (await call(env, "status")).json()["storage_healthy"] is False
    with pytest.raises(OSError, match="invalid"):
        async with running(tmp_path):
            pytest.fail("a partially admitted B2 group must never become replayable")


@pytest.mark.parametrize("state", ["done", "expired"])
@pytest.mark.parametrize("id_path", ID_PATHS, ids=["parent", "apply", "create", "observation"])
async def test_f5_local_resolve_cannot_reuse_any_of_four_timing_ids(tmp_path, state, id_path):
    async with running(tmp_path) as env:
        f5 = copy.copy(env)
        f5.path = str(Path(env.path).parent) + "/./" + Path(env.path).name
        before, _ = await fail_edit(f5)
        body = request(env, await ready(env))
        if state == "done":
            await complete(env, body)
        else:
            task = await queued(env, body)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert env.service.active is None
        assert env.service.store.load()[body["request_id"]]["state"] == state
        master, source = await probes(f5, before)
        value = resolve_body(f5, master, source)
        reserved_id = body
        for key in id_path:
            reserved_id = reserved_id[key]
        frozen = disk_bytes(env)
        cached = copy.deepcopy(env.service.cache)
        jobs = copy.deepcopy(env.service.jobs)
        response = await call(env, **(value | {"request_id": reserved_id}))
        assert response.status_code == 409, response.text
        assert response.json()["code"] == "request_id_conflict"
        assert disk_bytes(env) == frozen and env.service.cache == cached
        exact(env.service.jobs, jobs)
        assert env.service.active is None and env.service.failed is False
        # The evidence is genuinely eligible: only the conflicting ID was rejected.
        resolved = await call(env, **value)
        assert resolved.status_code == 200 and resolved.json()["ok"] is True, resolved.text
        stored = env.service.store.load()
        assert stored[value["request_id"]]["action"] == "work_resolve"
        for rid in (body["request_id"], body["create"]["request_id"]):
            exact(stored[rid], jobs[rid])
    async with running(tmp_path, enabled=False) as env:
        assert env.service.store.load()[value["request_id"]]["action"] == "work_resolve"
        assert env.service.active is None
        assert (await poll(env)).json()["job"] is False


@pytest.mark.parametrize("placement", sorted(timing.PLACEMENTS))
@pytest.mark.parametrize(
    "code",
    [
        "ownership_lost",
        "target_mismatch",
        "snapshot_api_unavailable",
        b1.SCOPE_ERROR,
        "snapshot_write_probe_failed",
    ],
)
async def test_create_original_failure_code_is_b1_compatible_and_ack_is_idempotent(
    tmp_path, placement, code
):
    async with running(tmp_path) as env:
        body = request(env, await ready(env), placement=placement)
        task, job, parent = await prepared(env, body)
        receipt = outcome(parent)
        receipt.update(ok=False, code=code)
        if code == "snapshot_write_probe_failed":
            child_result = receipt["timing_probe"]["create_result"]
            child_result.update(ok=False, code=code)
            child_result["write_probe"]["invocation"] = {
                "status": "call_error",
                "return_count": 0,
                "types": [],
                "values": [],
            }
        else:
            # timingOwned now reports the original B1-compatible ownership_lost,
            # not a B2-only scope code that must not widen standalone B1 authority.
            child_result = bridge.error(code)
            receipt["timing_probe"]["create_result"] = child_result
        child = env.service.store.load()[body["create"]["request_id"]]
        b1.validate_result(child, child_result)
        timing.validate_result(parent, receipt)
        ack = await finish(env, job, receipt)
        assert ack.status_code == 200 and ack.json() == {"ok": True}, ack.text
        public = (await task).json()
        assert public["ok"] is False and public["code"] == code
        assert public["may_have_written"] is True  # Apply wrote even if create did not.
        exact(public["timing_probe"], receipt["timing_probe"])
        stored = env.service.store.load()
        exact(stored[body["request_id"]]["response"], receipt)
        exact(stored[child["request_id"]]["response"], child_result)
        assert stored[child["request_id"]]["state"] == "done"
        assert env.service.active is None and env.service.cache is None
        frozen = disk_bytes(env)
        assert (await finish(env, job, receipt)).json() == {"ok": True}
        exact(
            (await call(env, "result", path=env.path, request_id=body["request_id"])).json(), public
        )
        assert disk_bytes(env) == frozen
    async with running(tmp_path, enabled=False) as env:
        exact(
            (await call(env, "result", path=env.path, request_id=body["request_id"])).json(), public
        )
        exact(env.service.store.load()[child["request_id"]]["response"], child_result)
        assert env.service.active is None and (await poll(env)).json()["job"] is False


@pytest.mark.parametrize(
    "placement,last_event,written",
    [
        (placement, event, True)
        for placement in sorted(timing.PLACEMENTS)
        for event in ("apply_task_started", "setters_finished", "apply_returned")
    ]
    + [("same_task", "create_finished", True)]
    + [(placement, "apply_task_started", False) for placement in sorted(timing.PLACEMENTS)],
)
@pytest.mark.parametrize("state", ["claimed", "unknown"])
async def test_incomplete_apply_failure_prefix_acks_evidence_but_keeps_global_slot(
    tmp_path, placement, state, last_event, written
):
    async with running(tmp_path) as env:
        body = request(env, await ready(env), placement=placement)
        task, job, parent = await prepared(env, body)
        if state == "unknown":
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            parent = env.service.store.load()[body["request_id"]]
        assert env.service.jobs[body["request_id"]]["state"] == state
        names = ["preflight_started", "preflight_finished", "apply_task_started"]
        if last_event != "apply_task_started":
            names.append("setters_finished")
        if last_event == "apply_returned":
            names.append("apply_returned")
        elif last_event == "create_finished":
            names.extend(["create_started", "create_finished"])
        receipt = stopped(parent, names, written=written)
        if last_event == "apply_returned":
            receipt["code"] = "sdk_error"
            receipt["timing_probe"]["apply_result"] = bridge.error("sdk_error", True)
        elif last_event == "create_finished":
            # A finished B1 child is still not proof that its enclosing Apply task exited.
            receipt["timing_probe"]["create_result"] = outcome(parent)["timing_probe"][
                "create_result"
            ]
        timing.validate_result(parent, receipt)
        ack = await finish(env, job, receipt)
        assert ack.status_code == 200 and ack.json() == {"ok": True}, ack.text
        # Missing exit proof does not invalidate the evidence, nor prove the task stopped.
        stored = env.service.store.load()
        exact(stored[body["request_id"]]["response"], receipt)
        assert env.service.active is not None, "ACK without Apply exit released global exclusion"
        blocker = env.service.active
        assert env.service.cache is None
        frozen = disk_bytes(env)
        assert (await finish(env, job, receipt)).json() == {"ok": True}
        assert env.service.active == blocker and disk_bytes(env) == frozen
        assert (await poll(env)).json()["job"] is False
        other = Path(env.path).with_name("unrelated.jpg")
        other.touch()
        assert (await call(env, "snapshot", path=str(other))).json()["code"] == "busy"
        # Re-submission must return retained evidence, never launch another Apply/create.
        replay = await asyncio.wait_for(call(env, **body), 1)
        assert replay.json()["ok"] is False
        exact(replay.json()["timing_probe"], receipt["timing_probe"])
        assert env.service.active == blocker and disk_bytes(env) == frozen
        env.service.clock.now += 6
        assert (await poll(env, instance_id="replacement")).json()["code"] == "session_busy"
        assert env.service.active == blocker
    async with running(tmp_path, enabled=False) as env:
        assert env.service.active is not None, "restart lost the unfinished Apply blocker"
        exact(env.service.store.load()[body["request_id"]]["response"], receipt)
        frozen = disk_bytes(env)
        assert (await poll(env)).json()["job"] is False
        assert (await call(env, "snapshot", path=env.path)).json()["code"] == "busy"
        assert (await poll(env, instance_id="replacement")).json()["code"] == "session_busy"
        assert disk_bytes(env) == frozen


async def test_bridgeclient_timing_read_timeout_exceeds_server_claim_wait(tmp_path, monkeypatch):
    async with running(tmp_path) as env:
        body = request(env, await ready(env))
        budgets = []
        handle = httpx.ASGITransport.handle_async_request

        async def capture_timeout(transport, req):
            if bridge.decode(req.content).get("action") == timing.ACTION:
                budgets.append(copy.deepcopy(req.extensions["timeout"]))
            return await handle(transport, req)

        monkeypatch.setattr(httpx.ASGITransport, "handle_async_request", capture_timeout)
        async with bridge_client(env, monkeypatch) as (client, requests):
            task = asyncio.create_task(client.call(**body))
            env.tasks.append(task)
            job = None
            for _ in range(200):
                await asyncio.sleep(0.001)
                job = (await poll(env)).json()["job"]
                if job:
                    break
            assert job, "initial BridgeClient timing request was not admitted"
            parent = env.service.store.load()[body["request_id"]]
            assert (await prepare(env, job, parent["baseline"])).json()["ok"]
            parent = env.service.store.load()[body["request_id"]]
            assert (await finish(env, job, outcome(parent))).json() == {"ok": True}
            assert (await task)["ok"] is True
            assert requests == [body] and len(budgets) == 1
            # ASGITransport does not enforce timeouts. Inspect the real HTTPX request
            # extension rather than sleeping or claiming that a fast reply tests its budget.
            read = budgets[0]["read"]
            assert isinstance(read, (int, float)) and read > snapshot_timing_bridge.CLAIM_WAIT, (
                f"client read={read} must exceed server CLAIM_WAIT="
                f"{snapshot_timing_bridge.CLAIM_WAIT}"
            )


@pytest.mark.parametrize("stage", ["claim", "prepare"])
@pytest.mark.parametrize(
    "mode",
    [
        "missing-durable",
        "failed-durable",
        "foreign-durable",
        "drift-durable",
        "missing-memory",
        "drift-memory",
    ],
)
async def test_references_require_durable_d3_ownership_matching_memory(tmp_path, stage, mode):
    async with running(tmp_path) as env:
        body = request(env, await ready(env))
        if stage == "claim":
            await queued(env, body)
        else:
            _, job = await claim(env, body)
        parent = copy.deepcopy(env.service.jobs[body["request_id"]])
        snapshot_timing_bridge.references(env.service, parent)
        owner = env.service.jobs["own-copy"]
        exact(env.service.store.load()["own-copy"], owner)
        assert owner["action"] == "apply" and owner["response"]["ok"] is True
        if mode == "missing-durable":
            (env.service.store.jobs / filename("own-copy")).unlink()
        elif mode == "missing-memory":
            del env.service.jobs["own-copy"]
        elif mode == "drift-memory":
            owner["response"]["snapshot"]["expected_token"] += "-memory-drift"
        else:

            def tamper(record):
                if mode == "failed-durable":
                    record["response"] = bridge.error("sdk_error", True)
                elif mode == "foreign-durable":
                    record["response"]["snapshot"]["photo_id"] = "another-copy"
                else:
                    # Both versions still claim the same D3 target. Comparing only
                    # owner ID / target / success would miss this checksum-valid drift.
                    record["response"]["snapshot"]["expected_token"] += "-durable-drift"

            corrupt(env, "own-copy", tamper)
        frozen = disk_bytes(env)
        jobs = copy.deepcopy(env.service.jobs)
        response = (
            await poll(env) if stage == "claim" else await prepare(env, job, parent["baseline"])
        )
        assert response.status_code in {409, 503}, response.text
        assert response.json()["ok"] is False
        assert response.json()["code"] in {timing.SCOPE_ERROR, "storage_failed"}
        assert disk_bytes(env) == frozen
        exact(env.service.jobs, jobs)
        assert env.service.active == body["request_id"]
        assert "backup_path" not in env.service.jobs[body["request_id"]]
