"""D3 contract tests: in-process HTTP only; no Lightroom, sockets or cloud."""

import asyncio
import base64
import copy
import gc
import hashlib
import inspect
import json
import os
import stat
import weakref
from contextlib import asynccontextmanager
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from time import monotonic
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

from palantir_mcp import bridge
from palantir_mcp.curves import CURVE_NAME, CURVE_NAMES
from palantir_mcp.params import current_params, profile_observations
from palantir_mcp.settings import Level, Settings

PORT = 18766
INSTANCE = "LR generation / one"
MCP = {"X-Palantir-Client": "mcp"}
LR = {"X-Palantir-Client": "lightroom"}


def filename(request_id):
    return hashlib.sha256(request_id.encode("utf-8")).hexdigest() + ".json"


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


@asynccontextmanager
async def running(tmp_path, *, level=Level.PATCH, roots=True, wait=0.15, clock=None,
                  allow_roots=None, snapshot_probe_catalog=None, snapshot_write_probe_allow=()):
    photos = tmp_path / "photos"
    photos.mkdir(exist_ok=True)
    path = photos / "selected.NEF"
    path.touch(exist_ok=True)
    settings = Settings(level=level, allow_roots=(photos,) if roots else (),
                        log_dir=tmp_path / "logs")
    if allow_roots is not None:
        settings = replace(settings, allow_roots=allow_roots)
    app = bridge.create_app(settings, state_dir=tmp_path / "state", port=PORT,
                            wait_seconds=wait, clock=clock or Clock(),
                            snapshot_probe_catalog=snapshot_probe_catalog,
                            snapshot_write_probe_allow=snapshot_write_probe_allow)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url=f"http://127.0.0.1:{PORT}") as client:
            yield SimpleNamespace(app=app, service=app.state.bridge, client=client,
                                  path=str(path), settings=settings)


async def call(env, action, **kwargs):
    return await env.client.post("/bridge/call", headers=MCP, json={"action": action, **kwargs})


async def poll(env, instance=INSTANCE, **kwargs):
    return await env.client.post("/bridge/poll", headers=LR,
                                 json={"protocol": 1, "instance_id": instance, **kwargs})


def snapshot(env, *, token="token-1", photo="master-1", virtual=False, instance=INSTANCE):
    return {"catalog_id": "catalog-1", "photo_id": photo, "path": env.path,
            "is_virtual_copy": virtual, "copy_name": "working" if virtual else "",
            "settings": {"Exposure2012": 0, "Temperature": 5500, "Tint": 0,
                         "WhiteBalance": "As Shot", "FullSDK": {"curves": [0, 1]}},
            "params": {"Exposure2012": 0, "Temp": 5500, "Tint": 0},
            "expected_token": token, "instance_id": instance}


def envelope(job, **kwargs):
    keys = ("protocol", "instance_id", "server_epoch", "request_id")
    return {key: job[key] for key in keys} | kwargs


async def claim(env, action="snapshot", **kwargs):
    await poll(env)
    args = {} if action in {"live_selection", "preset_list"} else {"path": env.path}
    task = asyncio.create_task(call(env, action, **(args | kwargs)))
    # Do not spend the job's real 0.15s queued budget on 100 blind poll/yield
    # cycles. First synchronize on durable enqueue, then poll immediately. The
    # production deadline, expiry and slow-claim transitions remain untouched.
    await wait_enqueued(env, task)
    deadline = monotonic() + 2.0
    while True:
        response = await poll(env)
        if response.json()["job"]:
            return task, response.json()["job"]
        if task.done():
            pytest.fail(f"request rejected before claim: {task.result().text}")
        if monotonic() >= deadline:
            await cancel_and_await(task)
            pytest.fail("job was not offered within 2.0s of enqueue")
        await asyncio.sleep(0)


async def wait_enqueued(env, task, *, budget=2.0):
    """Bounded wait for the dispatch request to create its durable job.

    Replaces wall-clock guesses and blind poll loops, which under CPU starvation
    can race the request before enqueue or spend its queued budget before the
    first useful poll. Yield without a timer so the dispatch task runs promptly.
    """
    deadline = monotonic() + budget
    while env.service.active is None:
        if task.done():
            pytest.fail(f"request finished before enqueue: {task.result().text}")
        if monotonic() >= deadline:
            pytest.fail(f"request not enqueued within {budget}s: {task!r}")
        await asyncio.sleep(0)
    return env.service.lookup_job(env.service.active)


async def cancel_and_await(task, *, budget=2.0):
    """Deliver task cancellation until the dispatch loop actually observes it.

    The dispatch wait loop (bridge.py) alternates between
    asyncio.wait_for(event.wait(), 0.025) and request.is_disconnected(); Starlette
    implements the latter by awaiting its receive inside a self-cancelled
    anyio.CancelScope. A cancellation delivered while the handler is suspended in
    that window merges with the scope's own pending cancellation, is attributed to
    the scope and absorbed (probe-confirmed under load: the handler then runs to
    its budget and returns the expired/unknown reply normally, so a single
    task.cancel() is a non-deterministic stimulus). Redeliver until CancelledError
    propagates; never weakens the caller's cancellation assertions.
    """
    deadline = monotonic() + budget
    while True:
        task.cancel()
        try:
            await asyncio.wait_for(asyncio.shield(task), 0.05)
        except asyncio.CancelledError:
            return
        except TimeoutError:
            if monotonic() >= deadline:
                pytest.fail(f"cancellation not observed within {budget}s: {task!r}")
        else:
            pytest.fail(f"request finished without cancellation: {task.result().text}")


async def finish(env, job, result):
    return await env.client.post("/bridge/result", headers=LR,
                                 json=envelope(job, result=result))


async def seed(env):
    task, job = await claim(env)
    before = snapshot(env)
    assert (await finish(env, job, {"ok": True, "code": "ok", "snapshot": before})).json() == {
        "ok": True}
    response = (await task).json()
    assert response["snapshot"] == before
    assert response["request_id"] == job["request_id"]
    assert response["path"] == env.path
    return before


def curve_snapshot(env, *, curve_name="Linear"):
    before = snapshot(env)
    before["settings"].update({name: [0, 0, 128, 120, 255, 255] for name in CURVE_NAMES})
    before["settings"][CURVE_NAME] = curve_name
    before["params"] = current_params(before["settings"])
    return before


async def seed_curves(env, *, curve_name="Linear"):
    before = curve_snapshot(env, curve_name=curve_name)
    task, job = await claim(env)
    ack = await finish(env, job, {"ok": True, "code": "ok", "snapshot": before})
    assert ack.json() == {"ok": True}, ack.text
    assert (await task).json()["snapshot"] == before
    return before


@asynccontextmanager
async def lua_curve_worker(env, *, settings=None, file_format="RAW"):
    """Product Lua executor + existing exported SDK mock, no LR or socket access.

    The prepare callback crosses the real ASGI backup boundary synchronously;
    neither a token nor a worker receipt is fabricated by Python.
    """
    script = r'''
        arg = {[0] = 'tests/lua/test_bridge_commands.lua'}
        local fixture = assert(loadfile(arg[0]))('fixture')
        local J = require 'Json'
        local config = J.decode(io.read('*l'))
        local w = fixture.mock(config.file_format == 'TIFF' and 'tiff' or 'raw')
        w:curveSupport()
        if config.settings then w.source.settings = config.settings end
        w.source.data.fileFormat = config.file_format
        w.source.data.path, w.sourcePath = config.path, config.path
        local executor = w:new(config.instance)
        local function emit(value) print(J.encode(value)); io.flush() end
        w.hook = function(event, job, before)
            if event == 'prepare' then
                emit({kind='prepare', before=before})
                w.ack = J.decode(io.read('*l'))
            elseif event == 'curve:after' and w.dropCurveName then
                w.target.settings.ToneCurveName2012 = nil
            end
        end
        while true do
            local line = io.read('*l')
            if not line then break end
            local job = J.decode(line)
            if job.kind == 'stop' then
                local sets = J.array()
                for _, item in ipairs(w.sets) do
                    sets[#sets+1] = {key=item.key, value=item.value,
                        operation=item.operation or 'setValue',
                        photo_id=tostring(item.photo.localIdentifier)}
                end
                emit({kind='evidence', master=w.source.settings, sets=sets, copies=w.copies,
                    photo_writes=w.photoWrites, prepares=w.prepares})
                break
            end
            if job.kind == 'ignore_curve' then
                w.ignoreCurve=job.key
                w.dropCurveName=job.drop_name
                emit({kind='configured'})
            else
                emit({kind='result', result=w:run(executor, job)})
            end
        end
    '''
    process = await asyncio.create_subprocess_exec(
        "/opt/homebrew/bin/luajit", "-e", script,
        cwd=Path(__file__).resolve().parents[1],
        env={**os.environ, "PWD": str(Path(__file__).resolve().parents[1])},
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)

    async def send(value):
        process.stdin.write(bridge.encoded(value) + b"\n")
        await process.stdin.drain()

    async def receive():
        line = await asyncio.wait_for(process.stdout.readline(), 10)
        assert line, (await process.stderr.read()).decode()
        return json.loads(line)

    async def execute(job):
        await send(job)
        reply = await receive()
        if reply["kind"] == "prepare":
            response = await prepare(env, job, reply["before"])
            assert response.status_code == 200, response.text
            await send(response.json())
            reply = await receive()
        assert reply["kind"] == "result", reply
        return reply["result"]

    await send({"path": env.path, "instance": INSTANCE, "file_format": file_format}
               | ({"settings": settings} if settings is not None else {}))
    try:
        yield SimpleNamespace(send=send, receive=receive, execute=execute)
    finally:
        if process.returncode is None:
            process.stdin.close()
            try:
                await asyncio.wait_for(process.wait(), 2)
            except TimeoutError:
                process.kill()
                await process.wait()
        assert process.returncode == 0, (await process.stderr.read()).decode()


def apply_args(env, request_id="apply-1"):
    return {"path": env.path, "request_id": request_id, "expected_token": "token-1",
            "params": {"Exposure2012": 1}}


async def prepare(env, job, before):
    return await env.client.post("/bridge/prepare", headers=LR,
                                 json=envelope(job, before=before))


def success(env, job, before, backup_path):
    after = snapshot(env, token="token-2", photo="copy-1", virtual=True)
    after["settings"]["Exposure2012"] = 1
    after["params"]["Exposure2012"] = 1
    return {"ok": True, "code": "ok", "snapshot": after, "source": job["target"],
            "sdk_verified": True, "history_verified": False, "preview_verified": False,
            "changed": True, "backup_path": backup_path}


async def terminal_apply(env, outcome):
    """Persist a real bridge job via the synthetic worker, including known-safe terminals."""
    before = await seed(env)
    if outcome == "expired":
        reply = (await call(env, "apply", **apply_args(env))).json()
    else:
        task, job = await claim(env, "apply", **apply_args(env))
        if outcome == "changed":
            backup = (await prepare(env, job, before)).json()["backup_path"]
            result = success(env, job, before, backup)
        else:
            assert outcome == "safe_failure"
            result = {"ok": False, "code": "sdk_error", "may_have_written": False}
        assert (await finish(env, job, result)).json() == {"ok": True}
        reply = (await task).json()
    stored = env.service.store.read(env.service.store.jobs / filename(reply["request_id"]))["job"]
    assert stored["state"] == ("expired" if outcome == "expired" else "done")
    if outcome == "changed":
        assert reply["ok"] and reply["changed"] is True and reply["sdk_verified"] is True
        assert Path(reply["backup_path"]).is_file()
    else:
        assert not reply["ok"] and reply["may_have_written"] is False
    return reply


def audit_records(tmp_path):
    return [json.loads(line) for path in (tmp_path / "logs").glob("*.jsonl")
            for line in path.read_text().splitlines()]


@pytest.mark.anyio
async def test_prepare_commit_idempotency_ack_loss_and_restart(tmp_path):
    async with running(tmp_path) as env:
        before = await seed(env)
        task, job = await claim(env, "apply", **apply_args(env))
        assert job["target"] == {k: before[k] for k in ("catalog_id", "photo_id", "path")}
        prepared = await prepare(env, job, before)
        assert prepared.status_code == 200
        backup = prepared.json()["backup_path"]
        assert json.loads(Path(backup).read_text()) == before
        assert stat.S_IMODE(Path(backup).stat().st_mode) == 0o600
        count = len(audit_records(tmp_path))
        assert (await prepare(env, job, before)).json() == prepared.json()
        assert len(audit_records(tmp_path)) == count
        changed_before = copy.deepcopy(before)
        changed_before["settings"]["Exposure2012"] = 2
        assert (await prepare(env, job, changed_before)).status_code == 409
        result = success(env, job, before, backup)
        assert (await finish(env, job, result)).json() == {"ok": True}
        response = (await task).json()
        count = len(audit_records(tmp_path))
        assert (await finish(env, job, result)).json() == {"ok": True}  # lost ACK
        assert len(audit_records(tmp_path)) == count
        assert (await call(env, "apply", **apply_args(env))).json() == response
        conflict = apply_args(env) | {"params": {"Exposure2012": 2}}
        assert (await call(env, "apply", **conflict)).json()["code"] == "request_id_conflict"
        different = result | {"changed": False}
        assert (await finish(env, job, different)).status_code == 409
        epoch = job["server_epoch"]
    async with running(tmp_path) as env:
        assert (await call(env, "status")).json()["server_epoch"] != epoch
        assert (await call(env, "apply", **apply_args(env))).json() == response
        assert (await call(env, "result", path=env.path, request_id="apply-1")).json() == response
        assert (await poll(env)).json()["job"] is False
        assert (await finish(env, job, result)).status_code == 409
    records = [r for r in audit_records(tmp_path) if r["request_id"] == "apply-1"]
    assert [r["status"] for r in records] == ["started", "prepared", "committed"]
    assert all(r["timestamp"] and r["path"] and r["params"]["after"] for r in records)
    assert records[1]["backup_path"] == backup
    assert records[2]["actual_target"] == {k: result["snapshot"][k]
                                           for k in ("catalog_id", "photo_id", "path",
                                                     "is_virtual_copy", "copy_name")}
    for key in ("sdk_verified", "history_verified", "preview_verified", "backup_path"):
        assert records[2][key] == result[key]
    assert Path(env.path).read_bytes() == b""


@pytest.mark.anyio
@pytest.mark.parametrize("action", sorted(bridge.APPLY_ACTIONS))
async def test_apply_claim_budget_is_durable_once_and_late_result_survives_restart(
    tmp_path, monkeypatch, action,
):
    from test_workflow_bridge import outcome, workflow

    timer = Clock()
    monkeypatch.setattr(bridge, "monotonic", timer)
    assert inspect.signature(bridge.create_app).parameters["wait_seconds"].default == 3
    assert bridge.APPLY_CLAIM_WAIT == 10
    async with running(tmp_path, wait=3) as env:
        before = await seed(env)
        args = apply_args(env)
        if action == "work_apply":
            args["workflow"] = workflow()
        original_save = env.service.store.save

        def delayed_admission(job):
            original_save(job)
            if job["state"] == "queued":
                timer.now = 102  # Claim budget starts at claim, not queue admission.

        monkeypatch.setattr(env.service.store, "save", delayed_admission)
        original_delivery = bridge.ClaimResponse.__call__

        async def check_durable(self, scope, receive, send):
            stored = env.service.store.load()[self.job["request_id"]]
            assert stored["claimed"] is True and stored["apply_deadline"] == 112
            assert stored["deadline"] == 103
            assert "apply_deadline" not in self.job and "mask_deadline" not in stored
            assert "apply_deadline" not in stored["request"]
            return await original_delivery(self, scope, receive, send)

        monkeypatch.setattr(bridge.ClaimResponse, "__call__", check_durable)
        task, job = await claim(env, action, **args)
        timer.now = 104
        assert (await poll(env, ready=False)).json()["job"] is False
        backup = (await prepare(env, job, before)).json()["backup_path"]
        assert (await prepare(env, job, before)).json()["backup_path"] == backup
        assert env.service.store.load()[job["request_id"]]["apply_deadline"] == 112
        timer.now = 111.999
        await asyncio.sleep(.06)
        assert not task.done()  # Neither the 3s queue window nor prepare truncates/renews it.
        timer.now = 112
        reply = (await asyncio.wait_for(task, 1)).json()
        assert reply["code"] == "unknown_outcome" and reply["may_have_written"] is True
        assert env.service.active == job["request_id"] and env.service.events == {}
        assert (await poll(env)).json()["job"] is False
        assert (await call(env, action, **args)).json() == reply
        result = (success(env, job, before, backup) if action == "apply"
                  else outcome(env, job, before, backup))
        assert (await finish(env, job, result)).json() == {"ok": True}
        persisted = (env.service.store.jobs / filename(job["request_id"])).read_bytes()
        public = (await call(env, "result", path=env.path, request_id=job["request_id"])).json()
        assert public["ok"] is True
        assert (await finish(env, job, result)).json() == {"ok": True}
        assert (env.service.store.jobs / filename(job["request_id"])).read_bytes() == persisted
        assert (await call(env, action, **args)).json() == public
    async with running(tmp_path) as env:
        assert (await call(env, "result", path=env.path,
                           request_id=job["request_id"])).json() == public
        assert (await call(env, action, **args)).json() == public
        assert (await poll(env)).json()["job"] is False
        assert (env.service.store.jobs / filename(job["request_id"])).read_bytes() == persisted
        assert (await finish(env, job, result)).json()["code"] == "session_mismatch"


@pytest.mark.anyio
@pytest.mark.parametrize("action", sorted(bridge.APPLY_ACTIONS))
@pytest.mark.parametrize("slow_claim", [False, True])
async def test_apply_old_queue_deadline_still_prevents_late_dispatch(
    tmp_path, monkeypatch, action, slow_claim,
):
    from test_workflow_bridge import workflow

    timer = Clock()
    monkeypatch.setattr(bridge, "monotonic", timer)
    async with running(tmp_path, wait=3) as env:
        await seed(env)
        args = apply_args(env)
        if action == "work_apply":
            args["workflow"] = workflow()
        task = asyncio.create_task(call(env, action, **args))
        async with asyncio.timeout(1):
            while env.service.active is None:
                await asyncio.sleep(.001)
        queued = env.service.store.load()[args["request_id"]]
        assert queued["deadline"] == 103 and "apply_deadline" not in queued
        if slow_claim:
            original_save = env.service.store.save

            def slow_save(job):
                original_save(job)
                if job["state"] == "claimed":
                    timer.now = 103  # fsync consumes the remaining original queue window.

            monkeypatch.setattr(env.service.store, "save", slow_save)
        else:
            timer.now = 103
        assert (await poll(env)).json()["job"] is False
        reply = (await asyncio.wait_for(task, 1)).json()
        assert reply["code"] == ("unknown_outcome" if slow_claim else "expired")
        assert reply["may_have_written"] is slow_claim
        stored = env.service.store.load()[args["request_id"]]
        assert stored["claimed"] is slow_claim
        assert ("apply_deadline" in stored) is slow_claim
        assert (await call(env, action, **args)).json() == reply
        assert (await poll(env)).json()["job"] is False


@pytest.mark.anyio
@pytest.mark.parametrize("action", sorted(bridge.APPLY_ACTIONS))
async def test_apply_claim_wait_does_not_extend_five_second_generation_lease(
    tmp_path, monkeypatch, action,
):
    from test_workflow_bridge import workflow

    timer = Clock()
    monkeypatch.setattr(bridge, "monotonic", timer)
    async with running(tmp_path, wait=3, clock=timer) as env:
        await seed(env)
        args = apply_args(env)
        if action == "work_apply":
            args["workflow"] = workflow()
        task, job = await claim(env, action, **args)
        timer.now = 105
        assert (await poll(env, instance="replacement", ready=False)).json()["code"] == (
            "session_busy")
        assert env.service.store.load()[job["request_id"]]["apply_deadline"] == 110
        timer.now = 105.001
        assert (await poll(env, instance="replacement", ready=False)).json()["job"] is False
        reply = (await asyncio.wait_for(task, 1)).json()
        assert reply["code"] == "unknown_outcome" and reply["may_have_written"] is True
        assert env.service.instance == "replacement" and env.service.active is None
        assert (await finish(env, job, bridge.error("sdk_error", True))).json()["code"] == (
            "session_mismatch")
        assert (await call(env, action, **args)).json() == reply


@pytest.mark.anyio
@pytest.mark.parametrize("action", sorted(bridge.APPLY_ACTIONS))
@pytest.mark.parametrize("done", [False, True])
async def test_legacy_apply_journal_without_deadline_remains_readable(tmp_path, action, done):
    from test_workflow_bridge import workflow

    async with running(tmp_path) as env:
        await seed(env)
        args = apply_args(env)
        if action == "work_apply":
            args["workflow"] = workflow()
        task, offered = await claim(env, action, **args)
        if done:
            assert (await finish(env, offered, bridge.error("sdk_error"))).json() == {"ok": True}
            await task
        else:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        job = copy.deepcopy(env.service.store.load()[offered["request_id"]])
        job.pop("apply_deadline")  # Model an old version-1 tombstone; never requeue it.
        env.service.store.save(job)
    async with running(tmp_path) as env:
        result = (await call(env, "result", path=env.path, request_id=offered["request_id"])).json()
        assert result["code"] == ("sdk_error" if done else "unknown_outcome")
        assert result["may_have_written"] is (not done)
        assert "apply_deadline" not in env.service.store.load()[offered["request_id"]]
        assert (await call(env, action, **args)).json() == result
        assert (await poll(env)).json()["job"] is False


@pytest.mark.anyio
@pytest.mark.parametrize("patch", [
    {"apply_deadline": None}, {"apply_deadline": True}, {"apply_deadline": "110"},
    {"apply_deadline": []}, {"apply_deadline": {}}, {"claimed": False},
    {"state": "queued"}, {"state": "expired"}, {"action": "snapshot"},
])
async def test_apply_deadline_if_present_is_strict_on_journal_load(tmp_path, patch):
    # Production-ceiling queued budget: the claim poll must reach the offer even
    # under CPU starvation (0.15s lets the job hit the slow-claim unknown path).
    async with running(tmp_path, wait=3) as env:
        await seed(env)
        task, offered = await claim(env, "apply", **apply_args(env))
        await cancel_and_await(task)
        with pytest.raises(asyncio.CancelledError):
            await task
        stored = env.service.store.load()[offered["request_id"]]
        env.service.store.save(stored | patch)
        with pytest.raises(OSError, match="invalid tombstone"):
            env.service.store.load()
    with pytest.raises(OSError, match="invalid tombstone"):
        async with running(tmp_path):
            pytest.fail("invalid apply deadline admitted on restart")


@pytest.mark.anyio
async def test_unclaimed_expiration_and_claimed_unknown_never_replayed(tmp_path):
    async with running(tmp_path, wait=0.02) as env:
        expired = (await call(env, "snapshot", path=env.path)).json()
        assert expired["code"] == "expired"
        assert expired["may_have_written"] is False
        assert expired["path"] == env.path
        assert env.service.events == {}
        assert (await poll(env)).json()["job"] is False
        task, job = await claim(env)
        assert (await task).json()["code"] == "unknown_outcome"
        assert (await poll(env)).json()["job"] is False
        assert (await call(env, "result", path=env.path, request_id=job["request_id"])).json()[
            "code"] == "unknown_outcome"
        assert (await finish(env, job, {"ok": True, "code": "ok",
                                     "snapshot": snapshot(env)})).status_code == 200
        assert (await call(env, "result", path=env.path, request_id=job["request_id"])).json()["ok"]


@pytest.mark.anyio
@pytest.mark.parametrize("claimed", [False, True])
async def test_cancel_expires_or_marks_unknown(tmp_path, claimed):
    # Production-ceiling queued budget (create_app allows <= 3s): claim must reach
    # the offer under CPU starvation; cancellation happens right after enqueue.
    async with running(tmp_path, wait=3) as env:
        if claimed:
            task, job = await claim(env)
        else:
            task = asyncio.create_task(call(env, "snapshot", path=env.path))
            job = await wait_enqueued(env, task)
        await cancel_and_await(task)
        with pytest.raises(asyncio.CancelledError):
            await task
        result = (await call(env, "result", path=env.path, request_id=job["request_id"])).json()
        assert result["code"] == ("unknown_outcome" if claimed else "expired")
        assert env.service.events == {}
        assert (await poll(env)).json()["job"] is False


@pytest.mark.anyio
async def test_restart_unfinished_tombstone_and_single_process_lock(tmp_path, monkeypatch):
    async with running(tmp_path) as env:
        await seed(env)
        # Explicit timeout-model budget; the shared fixture keeps production claim defaults.
        monkeypatch.setattr(bridge, "APPLY_CLAIM_WAIT", env.service.wait_seconds)
        task, job = await claim(env, "apply", **apply_args(env))
        with pytest.raises(OSError):
            async with running(tmp_path):
                pass
        assert (await task).json()["code"] == "unknown_outcome"
    async with running(tmp_path) as env:
        assert (await call(env, "apply", **apply_args(env))).json()["code"] == "unknown_outcome"
        assert (await poll(env)).json()["job"] is False
        assert (await prepare(env, job, snapshot(env))).status_code == 409


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["audit", "backup", "journal"])
async def test_prepare_failure_never_authorizes_write(tmp_path, monkeypatch, failure):
    async with running(tmp_path) as env:
        before = await seed(env)
        task, job = await claim(env, "apply", **apply_args(env))

        def fail(*args, **kwargs):
            raise OSError("disk unavailable")

        target = env.service.audit if failure == "audit" else env.service.store
        method = {"audit": "append", "backup": "backup", "journal": "save"}[failure]
        monkeypatch.setattr(target, method, fail)
        response = await prepare(env, job, before)
        assert response.status_code == 503
        assert response.json()["code"] == "storage_failed"
        assert (await poll(env)).status_code == 503
        assert (await task).json()["ok"] is False
        assert not any(r["status"] == "committed" for r in audit_records(tmp_path)
                       if r["request_id"] == job["request_id"])
        assert env.service.events == {}


@pytest.mark.anyio
@pytest.mark.parametrize("stage", ["enqueue", "claim", "result"])
async def test_persistence_failure_fail_closed(tmp_path, monkeypatch, stage):
    async with running(tmp_path, wait=0.04) as env:
        if stage == "result":
            task, job = await claim(env)
        elif stage == "claim":
            await poll(env)
            task = asyncio.create_task(call(env, "snapshot", path=env.path))
            await asyncio.sleep(0.005)

        def fail(*args, **kwargs):
            raise OSError("fsync failed")

        monkeypatch.setattr(env.service.store, "save", fail)
        if stage == "enqueue":
            response = await call(env, "snapshot", path=env.path)
        elif stage == "claim":
            response = await poll(env)
        else:
            response = await finish(env, job, {"ok": True, "code": "ok",
                                               "snapshot": snapshot(env)})
        assert response.status_code == 503
        assert (await poll(env)).status_code == 503
        if stage != "enqueue":
            assert (await task).json()["ok"] is False


@pytest.mark.anyio
@pytest.mark.parametrize("level,roots,code", [(Level.READ, True, "level_denied"),
                                              (Level.PATCH, False, "root_required")])
async def test_own_frozen_gate(tmp_path, level, roots, code):
    async with running(tmp_path, level=level, roots=roots) as env:
        await seed(env)
        response = await call(env, "apply", **apply_args(env))
        assert response.status_code == 403
        assert response.json()["code"] == code
        assert response.json()["may_have_written"] is False
        response = await call(env, "apply", **(apply_args(env) | {"level": "full"}))
        assert response.status_code == 400


@pytest.mark.anyio
@pytest.mark.parametrize("params", [{"Exposure2012": True}, {"Exposure2012": "1"},
                                     {"Exposure2012": 6}, {"Exposure2012": 0.001},
                                     {"Exposure2012": {"delta": 1}}, {"CropTop": 0},
                                     {"Texture": 1}, {"Temp": 1000}, {}])
async def test_absolute_parameter_whitelist(tmp_path, params):
    async with running(tmp_path) as env:
        await seed(env)
        response = await call(env, "apply", **(apply_args(env) | {"params": params}))
        assert response.status_code == 400
        assert response.json() == {"ok": False, "code": "invalid_params", "may_have_written": False}
        assert (await poll(env)).json()["job"] is False


@pytest.mark.anyio
async def test_token_path_ttl_and_session_binding(tmp_path):
    clock = Clock()
    async with running(tmp_path, clock=clock) as env:
        before = await seed(env)
        assert (await poll(env, "other instance")).status_code == 409
        assert (await call(env, "apply", **(apply_args(env) | {
            "expected_token": "forged"}))).status_code == 409
        clock.now += 31
        await poll(env)
        assert (await call(env, "apply", **apply_args(env))).json() == {
            "ok": False, "code": "stale_token", "may_have_written": False}
        before = await seed(env)
        task, job = await claim(env, "apply", **apply_args(env))
        clock.now += 6
        assert (await poll(env, "new generation")).json()["job"] is False
        assert (await task).json()["code"] == "unknown_outcome"
        assert (await prepare(env, job, before)).status_code == 409
        assert (await finish(env, job, {"ok": False, "code": "sdk_error",
                                      "may_have_written": True})).status_code == 409
        assert (await call(env, "apply", **(apply_args(env, "another")))).status_code == 409


@pytest.mark.anyio
async def test_queued_job_not_delivered_to_replacement_instance(tmp_path):
    clock = Clock()
    async with running(tmp_path, clock=clock) as env:
        await poll(env)
        task = asyncio.create_task(call(env, "snapshot", path=env.path))
        await asyncio.sleep(0.005)
        clock.now += 6
        assert (await poll(env, "replacement")).json()["job"] is False
        assert (await task).json()["code"] == "unknown_outcome"


@pytest.mark.anyio
async def test_result_and_prepare_identity_schema_and_master_rejected(tmp_path):
    async with running(tmp_path) as env:
        before = await seed(env)
        task, job = await claim(env, "apply", **apply_args(env))
        bad = before | {"photo_id": "forged"}
        assert (await prepare(env, job, bad)).status_code == 409
        for field, value in [("expected_token", "forged"), ("instance_id", "forged")]:
            assert (await prepare(env, job, before | {field: value})).status_code == 409
        provisional = success(env, job, before, "/not/a/backup")
        assert (await finish(env, job, provisional)).status_code == 409
        backup = (await prepare(env, job, before)).json()["backup_path"]
        result = success(env, job, before, backup)
        for change in [{"sdk_verified": False}, {"history_verified": True},
                       {"source": job["target"] | {"photo_id": "forged"}},
                       {"snapshot": before}, {"backup_path": "/forged"}, {"extra": True}]:
            assert (await finish(env, job, result | change)).status_code in {400, 409}
        error = {"ok": False, "code": "readback_mismatch", "may_have_written": True,
                 "readback_mismatches": {"Exposure2012": {"expected": 1, "actual": 0}}}
        assert (await finish(env, job, error)).status_code == 200
        assert (await task).json()["may_have_written"] is True


@pytest.mark.anyio
async def test_snapshot_result_path_and_policy_rechecked(tmp_path):
    async with running(tmp_path) as env:
        task, job = await claim(env)
        other = Path(env.path).with_name("other.NEF")
        other.touch()
        bad = snapshot(env) | {"path": str(other)}
        response = await finish(env, job, {"ok": True, "code": "ok", "snapshot": bad})
        assert response.status_code == 409
        Path(env.path).unlink()
        assert (await finish(env, job, {"ok": True, "code": "ok",
                                      "snapshot": snapshot(env)})).status_code in {400, 409}
        assert (await task).json()["code"] == "unknown_outcome"


@pytest.mark.anyio
@pytest.mark.parametrize("suffix", ["NEF", "CR3", "JPG", "JPEG", "DNG", "TIF", "TIFF"])
async def test_photo_extensions(tmp_path, suffix):
    async with running(tmp_path, wait=0.001) as env:
        path = Path(env.path).with_suffix("." + suffix)
        path.touch()
        assert (await call(env, "snapshot", path=str(path))).json()["code"] == "expired"


@pytest.mark.anyio
async def test_path_rejections(tmp_path):
    async with running(tmp_path) as env:
        outside = tmp_path / "outside.NEF"
        outside.touch()
        link = Path(env.path).with_name("link.NEF")
        link.symlink_to(env.path)
        hard = Path(env.path).with_name("hard.NEF")
        os.link(env.path, hard)
        for path in ["relative.NEF", "~/selected.NEF", str(outside), str(link), str(hard),
                     str(Path(env.path).parent), env.path + ".xmp"]:
            assert (await call(env, "snapshot", path=path)).status_code == 400


@pytest.mark.anyio
@pytest.mark.parametrize("body", [{"action": "status", "params": {}},
                                  {"action": "result"}, {"action": "snapshot"},
                                  {"action": "snapshot", "path": "/a.NEF", "request_id": "x"},
                                  {"action": "apply", "path": "/a.NEF"},
                                  {"action": "select"}, {"action": "status", "target": {}},
                                  {"action": "apply", "path": "/a.NEF", "request_id": "../bad",
                                   "expected_token": "t", "params": {"Exposure2012": 1}}])
async def test_strict_call_schema(tmp_path, body):
    async with running(tmp_path) as env:
        response = await env.client.post("/bridge/call", headers=MCP, json=body)
        assert response.status_code == 400
        assert response.json()["may_have_written"] is (body["action"] == "result")
        assert response.headers["cache-control"] == "no-store"


@pytest.mark.anyio
@pytest.mark.parametrize("headers", [{"Host": "localhost:18766"}, {"Host": "127.0.0.1:8766"},
                                     {"Origin": "null"}, {"Sec-Fetch-Site": "same-origin"},
                                     {"X-Palantir-Client": "lightroom"},
                                     {"Content-Encoding": "identity"},
                                     {"Content-Encoding": "gzip"}])
async def test_http_boundary(tmp_path, headers):
    async with running(tmp_path) as env:
        response = await env.client.post("/bridge/call", headers=MCP | headers,
                                         json={"action": "status"})
        assert response.status_code in {403, 415}
        assert response.headers["cache-control"] == "no-store"
        assert "access-control-allow-origin" not in response.headers


@pytest.mark.anyio
@pytest.mark.parametrize("raw", ['{"action":"status","action":"status"}',
                                 '{"action":"status","x":{"a":1,"a":2}}',
                                 '{"action":"status","x":NaN}',
                                 '{"action":"status","x":1e999}', '[]', 'null',
                                 '{"action":"status","x":"\\ud800"}',
                                 '[' * 100 + '0' + ']' * 100])
async def test_bounded_finite_duplicate_free_json(tmp_path, raw):
    async with running(tmp_path) as env:
        response = await env.client.post("/bridge/call", headers=MCP | {
            "Content-Type": "application/json"}, content=raw)
        assert response.status_code == 400


@pytest.mark.anyio
async def test_http_query_remote_peer_duplicate_headers_size_and_methods(tmp_path):
    async with running(tmp_path) as env:
        assert (await env.client.post("/bridge/call?x=1", headers=MCP,
                                      json={"action": "status"})).status_code == 403
        headers = [("host", f"127.0.0.1:{PORT}"), ("host", f"127.0.0.1:{PORT}"),
                   ("x-palantir-client", "mcp")]
        assert (await env.client.post("/bridge/call", headers=headers,
                                      json={"action": "status"})).status_code == 403
        response = await env.client.post("/bridge/call", headers=MCP | {
            "Content-Type": "application/json"}, content=b" " * (1024 * 1024 + 1))
        assert response.status_code == 413
        for method in ["GET", "OPTIONS"]:
            response = await env.client.request(method, "/bridge/call", headers=MCP)
            assert response.status_code == 405
            assert response.headers["cache-control"] == "no-store"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(
                app=env.app, client=("192.0.2.5", 1234)),
                base_url=f"http://127.0.0.1:{PORT}") as client:
            assert (await client.post("/bridge/call", headers=MCP,
                                      json={"action": "status"})).status_code == 403


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["symlink", "hardlink", "corrupt", "permissions"])
async def test_state_files_fail_closed_on_restart(tmp_path, kind):
    async with running(tmp_path, wait=0.001) as env:
        await call(env, "snapshot", path=env.path)
    path = next((tmp_path / "state" / "jobs").glob("*.json"))
    if kind == "symlink":
        source = tmp_path / "foreign.json"
        path.rename(source)
        path.symlink_to(source)
    elif kind == "hardlink":
        os.link(path, tmp_path / "alias.json")
    elif kind == "corrupt":
        path.write_text('{"incomplete":')
    else:
        path.chmod(0o644)
    with pytest.raises(OSError):
        async with running(tmp_path):
            pass


@pytest.mark.anyio
async def test_bridge_client_is_fixed_loopback_no_proxy_no_retry(monkeypatch):
    requests = []
    options = []
    original = httpx.AsyncClient

    async def respond(request):
        requests.append(request)
        assert request.headers["x-palantir-client"] == "mcp"
        assert request.extensions["timeout"]["read"] == 15
        return httpx.Response(200, json={"ok": True, "code": "ok"})

    def factory(**kwargs):
        options.append(kwargs)
        return original(**kwargs, transport=httpx.MockTransport(respond))

    monkeypatch.setattr(bridge.httpx, "AsyncClient", factory)
    client = bridge.BridgeClient(SimpleNamespace(bridge_port=PORT))
    assert (await client.call("status"))["ok"]
    assert str(requests[0].url) == f"http://127.0.0.1:{PORT}/bridge/call"
    assert options[0]["trust_env"] is False
    assert bridge.BridgeClient(SimpleNamespace()).port == 8766

    async def timeout(request):
        requests.append(request)
        raise httpx.ReadTimeout("lost response")

    monkeypatch.setattr(bridge.httpx, "AsyncClient", lambda **kwargs: original(
        **kwargs, transport=httpx.MockTransport(timeout)))
    result = await client.call("apply", request_id="safe-id")
    assert result["code"] == "bridge_timeout"
    assert result["may_have_written"] is True
    assert len(requests) == 2


@pytest.fixture
async def client_action_context(tmp_path, action, operation):
    if action in bridge.TIMING_ACTIONS:
        # Import lazily: B2's real ASGI helpers reuse this module's worker fixtures.
        from test_snapshot_timing_bridge import ready
        from test_snapshot_timing_bridge import request as timing_request
        from test_snapshot_timing_bridge import running as timing_running

        async with timing_running(tmp_path) as env:
            body = timing_request(env, await ready(env))
            yield env.settings, {k: v for k, v in body.items() if k != "action"}
    else:
        args = {"path": "/fixture.nef"} if action == "export_preview" else {}
        yield SimpleNamespace(bridge_port=PORT), args | (
            {"operation": operation} if operation else {})


@pytest.mark.anyio
@pytest.mark.parametrize("action,operation,read", [
    (action, None, 45 if action in bridge.masks.ACTIONS | bridge.TIMING_ACTIONS | {
        "export_preview", "export_image", "sync_settings"} else
     20 if action in bridge.APPLY_ACTIONS | bridge.LR_OPS_TOKEN_ACTIONS else 15)
    for action in sorted(bridge.ACTIONS | {"status", "result"})
] + [("workbench", op, 20 if op in {"start", "edit", "version", "candidate", "replay"} else 15)
     for op in ("start", "edit", "version", "candidate", "replay", "inspect", "get", "diff",
                "result", "resolve", "resolve_inspect")])
async def test_client_read_timeout_routes_without_extending_other_timeouts(
    monkeypatch, action, operation, read, client_action_context,
):
    settings, args = client_action_context
    original = httpx.AsyncClient
    requests = []

    def respond(request):
        requests.append(request)
        assert bridge.decode(request.content) == {"action": action, **args}
        other = (45 if action in bridge.masks.ACTIONS | bridge.TIMING_ACTIONS | {
            "export_preview", "export_image", "sync_settings"} else 15)
        assert request.extensions["timeout"] == {
            "connect": other, "read": read, "write": other, "pool": other}
        return httpx.Response(200, json=bridge.error("sdk_error"))

    monkeypatch.setattr(bridge.httpx, "AsyncClient", lambda **kwargs: original(
        **kwargs, transport=httpx.MockTransport(respond)))
    assert (await bridge.BridgeClient(settings).call(action, **args))["code"] == "sdk_error"
    assert len(requests) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("action", sorted(bridge.APPLY_ACTIONS))
async def test_raw_vc_preflight_refusal_is_zero_write_ackable_and_durable(tmp_path, action):
    from test_workflow_bridge import workflow

    clean = bridge.error("raw_vc_controller_write_blocked")
    async with running(tmp_path) as env:
        await seed(env)
        args = apply_args(env)
        if action == "work_apply":
            args["workflow"] = workflow()
        task, job = await claim(env, action, **args)
        path = env.service.store.jobs / filename(job["request_id"])
        original = path.read_bytes()
        for patch in ({"may_have_written": True}, {"may_have_written": 0},
                      {"may_have_written": None}, {"ok": True}, {"changed": True},
                      {"snapshot": snapshot(env)}, {"evidence": {}}, {"backup_path": "bogus"},
                      {"readback_mismatches": {"Exposure2012": {"expected": 1, "actual": 0}}}):
            ack = await finish(env, job, clean | patch)
            assert ack.status_code == 400 and ack.json()["code"] == "invalid_request"
            assert path.read_bytes() == original
        assert (await finish(env, job, clean)).json() == {"ok": True}
        public = (await task).json()
        assert public == clean | {"path": env.path, "request_id": job["request_id"]}
        original = path.read_bytes()
        assert (await finish(env, job, clean)).json() == {"ok": True}
        assert (await call(env, action, **args)).json() == public
        assert (await call(env, "result", path=env.path,
                           request_id=job["request_id"])).json() == public
        assert not list(env.service.store.backups.iterdir())
        assert env.service.active is None and env.service.cache is None
        assert [r["status"] for r in audit_records(tmp_path)
                if r["request_id"] == job["request_id"]] == ["started", "failed"]
        assert path.read_bytes() == original
    async with running(tmp_path) as env:
        assert (await call(env, action, **args)).json() == public
        assert (await call(env, "result", path=env.path,
                           request_id=job["request_id"])).json() == public
        assert (await poll(env)).json()["job"] is False
        assert path.read_bytes() == original


@pytest.mark.anyio
@pytest.mark.parametrize("action", sorted(bridge.ACTIONS - bridge.APPLY_ACTIONS))
async def test_raw_vc_refusal_cannot_be_used_by_other_worker_actions(tmp_path, action):
    from test_masks_bridge import setup_write
    from test_snapshot_timing_bridge import ready
    from test_snapshot_timing_bridge import request as timing_request
    from test_snapshot_timing_bridge import running as timing_running
    from test_snapshot_write_probe import args as write_probe_args
    from test_snapshot_write_probe import capability

    catalog = tmp_path.resolve() / "photos" / "discardable.lrcat"
    catalog.parent.mkdir(exist_ok=True)
    catalog.touch()
    allow = ("create",) if action == "snapshot_write_probe" else ()
    context = (timing_running(tmp_path) if action in bridge.TIMING_ACTIONS else
               running(tmp_path, snapshot_probe_catalog=str(catalog),
                       snapshot_write_probe_allow=allow))
    async with context as env:
        if action in bridge.TIMING_ACTIONS:
            task, job = await claim(env, **timing_request(env, await ready(env)))
        elif action in bridge.masks.WRITE_ACTIONS:
            _, _, task, job = await setup_write(env, action)
        elif action == "snapshot_write_probe":
            await capability(env, str(catalog))
            task, job = await claim(env, action, **write_probe_args(env, str(catalog)))
        elif action in bridge.LR_OPS_ACTIONS:
            from test_workbench_resolve import _sample_lr_ops

            args = {}
            if action in bridge.LR_OPS_WRITE_ACTIONS:
                args["request_id"] = f"lrops-{action}"
            if action in bridge.LR_OPS_TOKEN_ACTIONS:
                before = await seed(env)
                args["expected_token"] = before["expected_token"]
            ops = _sample_lr_ops(action, env.path)
            if ops:
                args["ops"] = ops
            task, job = await claim(env, action, **args)
        else:
            args = {}
            if action in {"work_snapshot", "snapshot_probe"}:
                args["target"] = bridge.target_of(snapshot(env))
            if action == "snapshot_probe":
                args["request_id"] = "probe-1"
                args["target"]["catalog_id"] = str(catalog)
            task, job = await claim(env, action, **args)
        path = env.service.store.jobs / filename(job["request_id"])
        if action in bridge.LIVE_READ_ACTIONS:
            assert not path.exists()
            refused = bridge.error("raw_vc_controller_write_blocked")
            rejected = await finish(env, job, refused)
            assert rejected.status_code == 400
            assert rejected.json() == bridge.error("bridge_protocol_error")
            assert (await finish(env, job, bridge.error("sdk_error"))).json() == {"ok": True}
            assert (await task).json()["code"] == "sdk_error"
            # Even a checksum-valid injected read tombstone is not a durable receipt.
            stored = env.service.ephemeral_jobs[job["request_id"]] | {"response": refused}
            env.service.store.atomic(path, {"version": 1, "job": stored,
                                            "checksum": bridge.digest(stored)})
            with pytest.raises(OSError, match="invalid tombstone"):
                env.service.store.load()
            return
        original = path.read_bytes()
        refused = bridge.error("raw_vc_controller_write_blocked")
        ack = await finish(env, job, refused)
        assert ack.status_code == 400 and ack.json()["code"] == "invalid_request"
        assert path.read_bytes() == original
        assert (await finish(env, job, bridge.error("sdk_error"))).json() == {"ok": True}
        assert (await task).json()["code"] == "sdk_error"
        # A checksum-valid foreign refusal must also fail restart validation.
        stored = env.service.store.load()[job["request_id"]]
        env.service.store.save(stored | {"response": refused})
        with pytest.raises(OSError, match="invalid tombstone"):
            env.service.store.load()
    with pytest.raises(OSError, match="invalid tombstone"):
        async with running(tmp_path):
            pytest.fail("foreign apply refusal admitted")


@pytest.mark.anyio
@pytest.mark.parametrize("action,operation,allowed", [
    (action, None, action in bridge.APPLY_ACTIONS or action == "result")
    for action in sorted(bridge.ACTIONS | {"status", "result"})
] + [("workbench", op, op in {"start", "edit", "version", "candidate", "replay", "result"})
     for op in ("start", "edit", "version", "candidate", "replay", "inspect", "get", "diff",
                "result", "resolve", "resolve_inspect")])
@pytest.mark.parametrize("written", [False, True])
async def test_client_apply_refusal_action_and_written_contract(
    monkeypatch, action, operation, allowed, written, client_action_context,
):
    settings, args = client_action_context
    original = httpx.AsyncClient
    clean = bridge.error("raw_vc_controller_write_blocked", written)
    requests = []
    payload = clean

    def respond(request):
        requests.append(request)
        assert bridge.decode(request.content) == {"action": action, **args}
        return httpx.Response(200, json=payload)

    monkeypatch.setattr(bridge.httpx, "AsyncClient", lambda **kwargs: original(
        **kwargs, transport=httpx.MockTransport(respond)))
    client = bridge.BridgeClient(settings)
    result = await client.call(action, **args)
    assert len(requests) == 1
    if allowed and not written:
        assert result == clean
    else:
        assert result["code"] == ("bridge_protocol_error" if action in bridge.LIVE_READ_ACTIONS
                                  else "bridge_invalid_response")
    if action in bridge.TIMING_ACTIONS:
        # A valid B2 request accepts a normal failure; only the bare Apply refusal is invalid.
        payload = bridge.error("sdk_error")
        assert await client.call(action, **args) == payload
        assert len(requests) == 2


@pytest.mark.anyio
async def test_sdk_revision_fields_and_noop_without_prepare(tmp_path):
    async with running(tmp_path) as env:
        task, job = await claim(env)
        before = snapshot(env) | {"lastEditTime": 1234.5, "editCount": 7}
        assert (await finish(env, job, {"ok": True, "code": "ok",
                                      "snapshot": before})).status_code == 200
        await task
        args = apply_args(env) | {"params": {"Exposure2012": 0}}
        task, job = await claim(env, "apply", **args)
        after = before | {"expected_token": "new-noop-token"}
        result = {"ok": True, "code": "ok", "changed": False, "snapshot": after}
        assert (await finish(env, job, result)).status_code == 200
        assert (await task).json()["changed"] is False
        assert not list((tmp_path / "state" / "backups").glob("*.json"))
        assert not any(r["status"] == "prepared" for r in audit_records(tmp_path))
        records = [r for r in audit_records(tmp_path) if r["request_id"] == job["request_id"]]
        assert [r["status"] for r in records] == ["started", "noop"]
        assert env.service.events == {}


@pytest.mark.anyio
async def test_fake_noop_cannot_hide_changed_parameters(tmp_path, monkeypatch):
    async with running(tmp_path) as env:
        before = await seed(env)
        # The rejected result must still time out to unknown, not wait ten real seconds.
        monkeypatch.setattr(bridge, "APPLY_CLAIM_WAIT", env.service.wait_seconds)
        task, job = await claim(env, "apply", **apply_args(env))
        result = {"ok": True, "code": "ok", "changed": False, "snapshot": before}
        assert (await finish(env, job, result)).status_code == 409
        assert (await task).json()["code"] == "unknown_outcome"


@pytest.mark.anyio
async def test_claim_response_disconnect_is_unknown_immediately(tmp_path, monkeypatch):
    async with running(tmp_path) as env:
        await poll(env)
        task = asyncio.create_task(call(env, "snapshot", path=env.path))
        await asyncio.sleep(0.005)

        async def disconnected(self, scope, receive, send):
            raise OSError("client disconnected during response")

        with monkeypatch.context() as patch:
            patch.setattr(bridge.JSONResponse, "__call__", disconnected)
            with pytest.raises(OSError):
                await poll(env)
        assert (await task).json()["code"] == "unknown_outcome"
        assert (await poll(env)).json()["job"] is False


@pytest.mark.anyio
async def test_pending_apply_is_uncertain_and_late_prepare_still_bound(tmp_path, monkeypatch):
    async with running(tmp_path, wait=0.02) as env:
        before = await seed(env)
        # Short test clock budget; retain the real unknown -> late prepare/result path.
        monkeypatch.setattr(bridge, "APPLY_CLAIM_WAIT", env.service.wait_seconds)
        task, job = await claim(env, "apply", **apply_args(env))
        pending = (await call(env, "result", path=env.path, request_id=job["request_id"])).json()
        assert pending["may_have_written"] is True
        assert (await task).json()["code"] == "unknown_outcome"
        assert env.service.events == {}
        response = await prepare(env, job, before)
        assert response.status_code == 200
        result = success(env, job, before, response.json()["backup_path"])
        assert (await finish(env, job, result)).status_code == 200


@pytest.mark.anyio
async def test_claim_is_on_disk_before_delivery(tmp_path, monkeypatch):
    async with running(tmp_path) as env:
        original = bridge.ClaimResponse.__call__

        async def inspect(self, scope, receive, send):
            path = env.service.store.jobs / filename(self.job["request_id"])
            persisted = env.service.store.read(path)["job"]
            assert persisted["state"] == "claimed" and persisted["claimed"]
            return await original(self, scope, receive, send)

        monkeypatch.setattr(bridge.ClaimResponse, "__call__", inspect)
        task, job = await claim(env)
        await finish(env, job, {"ok": True, "code": "ok", "snapshot": snapshot(env)})
        assert (await task).json()["ok"]


@pytest.mark.anyio
@pytest.mark.parametrize("target", ["state", "state/jobs", "state/backups", "logs"])
async def test_private_directory_symlinks_rejected(tmp_path, target):
    destination = tmp_path / "destination"
    destination.mkdir(mode=0o700)
    path = tmp_path / target
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.symlink_to(destination, target_is_directory=True)
    with pytest.raises(OSError):
        async with running(tmp_path):
            pass


@pytest.mark.anyio
async def test_full_level_white_balance_mapping_and_all_goals_readback(tmp_path):
    async with running(tmp_path, level=Level.FULL) as env:
        before = await seed(env)
        args = apply_args(env) | {"params": {"Exposure2012": 0, "Temp": 6000}}
        task, job = await claim(env, "apply", **args)
        backup = (await prepare(env, job, before)).json()["backup_path"]
        result = success(env, job, before, backup)
        after = result["snapshot"]
        after["settings"].update(Temperature=6000, WhiteBalance="Custom")
        after["params"]["Temp"] = 6000
        # Even an explicitly unchanged goal must agree with the SDK readback.
        assert (await finish(env, job, result)).status_code == 409
        after["settings"]["Exposure2012"] = after["params"]["Exposure2012"] = 0
        assert (await finish(env, job, result)).status_code == 200
        assert (await task).json()["ok"]


@pytest.mark.anyio
async def test_actual_fsync_failure_poison_service_and_never_replays(tmp_path, monkeypatch):
    async with running(tmp_path) as env:
        before = await seed(env)
        task, job = await claim(env, "apply", **apply_args(env))

        def broken(fd):
            raise OSError("device failure")

        with monkeypatch.context() as patch:
            patch.setattr(bridge.os, "fsync", broken)
            assert (await prepare(env, job, before)).status_code == 503
            failure = (await task).json()
            assert failure["may_have_written"] is True
            assert failure["request_id"] == job["request_id"]
    async with running(tmp_path) as env:
        assert (await call(env, "apply", **apply_args(env))).json()["code"] == "unknown_outcome"
        assert (await poll(env)).json()["job"] is False


@pytest.mark.anyio
async def test_stream_limit_without_content_length_and_no_redirect(tmp_path):
    async with running(tmp_path) as env:
        async def chunks():
            yield b" " * (1024 * 1024)
            yield b" "

        response = await env.client.post("/bridge/call", headers=MCP | {
            "Content-Type": "application/json"}, content=chunks())
        assert response.status_code == 413
        response = await env.client.post("/bridge/call/", headers=MCP, json={"action": "status"})
        assert response.status_code == 404
        assert response.headers["cache-control"] == "no-store"


@pytest.mark.anyio
@pytest.mark.parametrize("state", ["queued", "claimed"])
async def test_restart_recovers_crash_states_without_requeue(tmp_path, state):
    async with running(tmp_path, wait=0.001) as env:
        result = (await call(env, "snapshot", path=env.path)).json()
        rid = result["request_id"]
        # Emulate the last durable journal at a process crash, not a clean shutdown.
        job = env.service.jobs[rid] | {"state": state, "claimed": state == "claimed",
                                      "response": None}
        env.service.store.save(job)
    async with running(tmp_path) as env:
        result = (await call(env, "result", path=env.path, request_id=rid)).json()
        assert result["code"] == "unknown_outcome"
        assert (await poll(env)).json()["job"] is False


@pytest.mark.anyio
async def test_lua_transport_result_invalid_is_a_fixed_accepted_error(tmp_path):
    async with running(tmp_path) as env:
        task, job = await claim(env)
        result = {"ok": False, "code": "result_invalid", "may_have_written": False}
        assert (await finish(env, job, result | {"code": "arbitrary message"})).status_code == 400
        assert (await finish(env, job, result)).json() == {"ok": True}
        assert (await task).json()["code"] == "result_invalid"


@pytest.mark.anyio
async def test_result_requires_bound_allowed_photo_path(tmp_path):
    async with running(tmp_path, wait=0.01) as env:
        result = (await call(env, "snapshot", path=env.path)).json()
        query = {"action": "result", "request_id": result["request_id"]}
        assert (await env.client.post("/bridge/call", headers=MCP, json=query)).status_code == 400
        other = Path(env.path).with_name("other.NEF")
        other.touch()
        response = await env.client.post("/bridge/call", headers=MCP,
                                         json=query | {"path": str(other)})
        assert response.status_code == 409
        assert response.json()["code"] == "target_mismatch"
        assert "snapshot" not in response.json() and "backup_path" not in response.json()
        assert (await call(env, "result", path=env.path,
                           request_id=result["request_id"])).json() == result
        Path(env.path).unlink()
        assert (await call(env, "result", path=env.path,
                           request_id=result["request_id"])).json()["code"] == "invalid_path"


@pytest.mark.anyio
@pytest.mark.parametrize("outcome", ["changed", "safe_failure", "expired"])
async def test_unbound_result_rejections_do_not_describe_the_persisted_job(tmp_path, outcome):
    async with running(tmp_path) as env:
        reply = await terminal_apply(env, outcome)
        query = {"path": env.path, "request_id": reply["request_id"]}
        assert (await call(env, "result", **query)).json() == reply
        record_path = env.service.store.jobs / filename(reply["request_id"])
        record = record_path.read_bytes()
        count = len(audit_records(tmp_path))
        other = Path(env.path).with_name("other.NEF")
        other.touch()
        outside = tmp_path / "outside.NEF"
        outside.touch()
        rejections = [
            ({**query, "path": str(other)}, 409, "target_mismatch"),
            ({**query, "path": str(outside)}, 400, "invalid_path"),
            ({**query, "path": env.path + ".missing.NEF"}, 400, "invalid_path"),
            ({**query, "path": "relative.NEF"}, 400, "invalid_path"),
            ({**query, "request_id": "not-a-job"}, 404, "not_found"),
            ({**query, "request_id": "../bad"}, 400, "invalid_request"),
            ({**query, "request_id": None}, 400, "invalid_request"),
            ({**query, "protocol": 2}, 400, "invalid_request"),
            ({"request_id": query["request_id"]}, 400, "invalid_request"),
            ({"path": env.path}, 400, "invalid_request"),
        ]
        for args, status, code in rejections:
            response = await call(env, "result", **args)
            assert response.status_code == status
            assert response.json() == {"ok": False, "code": code, "may_have_written": True}
        # The same ID still returns its actual persisted outcome, including known false.
        assert (await call(env, "result", **query)).json() == reply
        Path(env.path).unlink()
        missing = await call(env, "result", **query)
        assert missing.json() == {"ok": False, "code": "invalid_path", "may_have_written": True}
        assert record_path.read_bytes() == record
        assert len(audit_records(tmp_path)) == count
        assert (await poll(env)).json()["job"] is False
    async with running(tmp_path) as env:
        # Restart reloads the durable job and restores the synthetic photo, not a replay.
        assert (await call(env, "result", **query)).json() == reply
        assert (await poll(env)).json()["job"] is False


@pytest.mark.anyio
@pytest.mark.parametrize("case,status,code", [
    ("origin", 403, "forbidden"), ("host", 403, "forbidden"),
    ("client", 403, "forbidden"), ("query", 403, "forbidden"),
    ("content-type", 415, "invalid_request"), ("encoding", 415, "invalid_request"),
    ("duplicate-key", 400, "invalid_request"), ("truncated", 400, "invalid_request"),
    ("oversize", 413, "payload_too_large"), ("route", 404, "not_found"),
    ("method", 405, "method_not_allowed"),
])
async def test_result_http_rejections_cannot_prove_no_historical_write(
    tmp_path, case, status, code,
):
    async with running(tmp_path) as env:
        route, method = "/bridge/call", "POST"
        headers = {**MCP, "Content-Type": "application/json"}
        raw = bridge.encoded({"action": "result", "path": env.path, "request_id": "old-job"})
        if case in {"origin", "host", "client", "content-type", "encoding"}:
            key, value = {"origin": ("Origin", "null"), "host": ("Host", "localhost:18766"),
                          "client": ("X-Palantir-Client", "lightroom"),
                          "content-type": ("Content-Type", "text/plain"),
                          "encoding": ("Content-Encoding", "gzip")}[case]
            headers[key] = value
        elif case == "duplicate-key":
            raw = b'{"action":"result","request_id":"one","request_id":"two"}'
        elif case == "truncated":
            raw = b'{"action":"result","path":'
        elif case == "oversize":
            raw += b" " * bridge.MAX_BODY
        elif case == "query":
            route += "?x=1"
        elif case == "route":
            route += "/"
        else:
            method = "GET"
        response = await env.client.request(method, route, headers=headers, content=raw)
        assert response.status_code == status
        assert response.json() == {"ok": False, "code": code, "may_have_written": True}
        assert response.headers["cache-control"] == "no-store"
        assert env.service.jobs == {}


@pytest.mark.anyio
@pytest.mark.parametrize("restriction", ["read", "no_roots", "other_root", "missing_photo"])
async def test_duplicate_apply_obeys_current_startup_gate(tmp_path, restriction):
    async with running(tmp_path) as env:
        await seed(env)
        task, job = await claim(env, "apply", **apply_args(env))
        result = {"ok": False, "code": "sdk_error", "may_have_written": False}
        await finish(env, job, result)
        await task
    other_root = tmp_path / "different"
    other_root.mkdir()
    options = {"read": {"level": Level.READ}, "no_roots": {"roots": False},
               "other_root": {"allow_roots": (other_root,)}, "missing_photo": {}}[restriction]
    async with running(tmp_path, **options) as env:
        if restriction == "missing_photo":
            Path(env.path).unlink()
        denied = await call(env, "apply", **apply_args(env))
        expected = {"read": "level_denied", "no_roots": "root_required"}.get(
            restriction, "invalid_path")
        assert denied.json()["code"] == expected
        assert "snapshot" not in denied.json()
        query = await call(env, "result", path=env.path, request_id=job["request_id"])
        if restriction in {"other_root", "missing_photo"}:
            assert query.json()["code"] == "invalid_path"
            assert query.json()["may_have_written"] is True
        else:  # Query remains read-only; it does not need write permission.
            assert query.json()["code"] == "sdk_error"
            assert query.json()["may_have_written"] is False


@pytest.mark.anyio
async def test_not_ready_heartbeat_resolves_lost_ack_without_claiming_next_job(tmp_path):
    clock = Clock()
    async with running(tmp_path, clock=clock, wait=0.5) as env:
        first, job = await claim(env)
        result = {"ok": True, "code": "ok", "snapshot": snapshot(env)}
        assert (await finish(env, job, result)).json() == {"ok": True}
        await first  # Server committed but Lua has not received the ACK.
        next_call = asyncio.create_task(call(env, "snapshot", path=env.path))
        await asyncio.sleep(0.005)
        queued_id = env.service.active
        for _ in range(2):
            clock.now += 4
            heartbeat = await poll(env, ready=False)
            assert heartbeat.json() == {"protocol": 1, "server_epoch": env.service.epoch,
                                        "job": False}
            assert env.service.jobs[queued_id]["state"] == "queued"
            assert not env.service.jobs[queued_id]["claimed"]
            assert (await poll(env, "other", ready=False)).status_code == 409
        assert (await finish(env, job, result)).json() == {"ok": True}  # ACK retry
        second = (await poll(env, ready=True)).json()["job"]
        assert second["request_id"] == queued_id
        assert (await finish(env, second, result)).json() == {"ok": True}
        assert (await next_call).json()["ok"]
        assert env.service.events == {}


@pytest.mark.anyio
@pytest.mark.parametrize("ready", [None, 0, 1, "false", [], {}])
async def test_poll_ready_requires_boolean(tmp_path, ready):
    async with running(tmp_path) as env:
        assert (await poll(env, ready=ready)).status_code == 400
        assert env.service.instance is None


@pytest.mark.anyio
async def test_not_ready_session_takeover_and_queue_timeout(tmp_path):
    clock = Clock()
    async with running(tmp_path, clock=clock, wait=0.04) as env:
        await poll(env, ready=False)
        task = asyncio.create_task(call(env, "snapshot", path=env.path))
        await asyncio.sleep(0.005)
        clock.now += 6
        assert (await poll(env, "replacement", ready=False)).json()["job"] is False
        assert (await task).json()["code"] == "unknown_outcome"
        task = asyncio.create_task(call(env, "snapshot", path=env.path))
        await asyncio.sleep(0.005)
        assert (await poll(env, "replacement", ready=False)).json()["job"] is False
        assert (await task).json()["code"] == "expired"
        assert (await poll(env, "replacement")).json()["job"] is False


@pytest.mark.anyio
@pytest.mark.parametrize("written", [False, True])
async def test_error_and_unknown_keep_backup_and_audit_correctly(tmp_path, written, monkeypatch):
    async with running(tmp_path, wait=0.025) as env:
        before = await seed(env)
        # Model timeout with the original fixture budget, before the late failure ACK.
        monkeypatch.setattr(bridge, "APPLY_CLAIM_WAIT", env.service.wait_seconds)
        task, job = await claim(env, "apply", **apply_args(env))
        backup = (await prepare(env, job, before)).json()["backup_path"]
        unknown = (await task).json()
        assert unknown["code"] == "unknown_outcome"
        assert unknown["backup_path"] == backup and unknown["path"] == env.path
        assert env.service.events == {}
        result = {"ok": False, "code": "sdk_error", "may_have_written": written}
        assert (await finish(env, job, result)).json() == {"ok": True}
        response = (await call(env, "result", path=env.path,
                               request_id=job["request_id"])).json()
        assert response == result | {"path": env.path, "backup_path": backup,
                                     "request_id": job["request_id"]}
        assert env.service.jobs[job["request_id"]]["response"] == result  # Worker unchanged.
        records = [r for r in audit_records(tmp_path) if r["request_id"] == job["request_id"]]
        assert records[-1]["status"] == ("unknown" if written else "failed")
        assert records[-1]["backup_path"] == backup
    async with running(tmp_path) as env:
        assert (await call(env, "result", path=env.path,
                           request_id=job["request_id"])).json() == response


@pytest.mark.anyio
async def test_shutdown_does_not_change_done_job_even_if_active_reference_is_stale(tmp_path):
    async with running(tmp_path) as env:
        task, job = await claim(env)
        await finish(env, job, {"ok": True, "code": "ok", "snapshot": snapshot(env)})
        result = (await task).json()
        env.service.active = job["request_id"]
    async with running(tmp_path) as env:
        assert (await call(env, "result", path=env.path,
                           request_id=job["request_id"])).json() == result


@pytest.mark.anyio
@pytest.mark.parametrize("route", ["call", "poll", "prepare", "result"])
@pytest.mark.parametrize("kind", ["known", "unknown-code", "unknown-snake-code", "runtime",
                                 "invalid-status", "serialization", "internal-code"])
async def test_http_failure_boundary_is_fixed_and_private(
    tmp_path, monkeypatch, caplog, route, kind,
):
    secret = "private-sdk-exception /private/catalog.NEF"
    exc = (RuntimeError(secret) if kind == "runtime" else
           bridge.Failure({"known": "source_drift", "unknown-code": secret,
                           "unknown-snake-code": "private_sdk_exception",
                           "invalid-status": "source_drift", "serialization": "source_drift",
                           "internal-code": "bridge_internal_error"}[kind], 409,
                          message=secret, sdk_exception=secret))
    if kind == "invalid-status":
        exc.status = secret
    elif kind == "serialization":
        exc.details["backup_path"] = object()

    def reject(*args, **kwargs):
        raise exc

    async def reject_call(*args, **kwargs):
        reject()

    async with running(tmp_path) as env:
        monkeypatch.setattr(env.service, route, reject_call if route == "call" else reject)
        response = await env.client.post("/bridge/" + route,
                                         headers=MCP if route == "call" else LR, json={})
        known = kind == "known"
        assert response.status_code == (409 if known else 500)
        assert response.json() == {
            "ok": False, "code": "source_drift" if known else "bridge_internal_error",
            "may_have_written": not known or route in {"prepare", "result"},
        }
        assert response.headers["cache-control"] == "no-store"
        assert secret not in response.text and secret not in caplog.text
        assert "private_sdk_exception" not in response.text


@pytest.mark.anyio
@pytest.mark.parametrize("route", ["call", "poll", "prepare", "result"])
async def test_http_failure_boundary_propagates_cancellation(tmp_path, monkeypatch, route):
    def cancel(*args, **kwargs):
        raise asyncio.CancelledError()

    async def cancel_call(*args, **kwargs):
        cancel()

    async with running(tmp_path) as env:
        monkeypatch.setattr(env.service, route, cancel_call if route == "call" else cancel)
        with pytest.raises(asyncio.CancelledError):
            await env.client.post("/bridge/" + route, headers=MCP if route == "call" else LR,
                                  json={})


@pytest.mark.anyio
@pytest.mark.parametrize("action", [[], {}, 1, None])
async def test_invalid_action_cannot_crash_failure_serialization(tmp_path, action):
    async with running(tmp_path) as env:
        response = await call(env, action)
        assert response.status_code == 400
        assert response.json()["code"] == "invalid_request"


@pytest.mark.anyio
@pytest.mark.parametrize("case,expected", [
    ("connect", "bridge_unavailable"), ("read", "bridge_unavailable"),
    ("timeout", "bridge_timeout"), ("runtime", "bridge_internal_error"),
    ("os", "bridge_internal_error"), ("non-json", "bridge_invalid_response"),
    ("unknown-code", "bridge_invalid_response"), ("known", "source_drift"),
    ("internal", "bridge_internal_error"), ("cancel", None),
])
async def test_client_failure_classification_and_no_exception_leak(monkeypatch, case, expected):
    secret = "private-sdk-exception /private/catalog.NEF"
    requests = []

    def respond(request):
        requests.append(request)
        exc = {"connect": httpx.ConnectError, "read": httpx.ReadError,
               "timeout": httpx.ReadTimeout, "runtime": RuntimeError, "os": OSError,
               "cancel": asyncio.CancelledError}.get(case)
        if exc:
            raise exc(secret)
        if case == "non-json":
            return httpx.Response(500, text=secret)
        code = {"known": "source_drift", "unknown-code": "private_sdk_exception",
                "internal": "bridge_internal_error"}[case]
        return httpx.Response(409 if case == "known" else 500,
                              json=bridge.error(code, written=False))

    original = httpx.AsyncClient
    monkeypatch.setattr(bridge.httpx, "AsyncClient", lambda **kwargs: original(
        **kwargs, transport=httpx.MockTransport(respond)))
    client = bridge.BridgeClient(SimpleNamespace())
    if case == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await client.call("workbench", operation="get", path="/photo.NEF", session_id="s")
    else:
        result = await client.call("workbench", operation="get", path="/photo.NEF", session_id="s")
        assert result == bridge.error(expected, written=case != "known")
        assert secret not in json.dumps(result)
        assert "private_sdk_exception" not in json.dumps(result)
    assert len(requests) == 1


class ResponseStream(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks, self.read_count, self.closed = chunks, 0, False

    async def __aiter__(self):
        for chunk in self.chunks:
            self.read_count += 1
            yield chunk

    async def aclose(self):
        self.closed = True


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["limit", "over", "redirect", "encoding"])
async def test_client_streams_bounded_response_and_never_follows_redirect(monkeypatch, case):
    cap = 4 * 1024 * 1024
    valid = b'{"ok":true,"code":"ok"}'
    stream = ResponseStream([valid + b" " * (cap - len(valid))])
    headers, status = {}, 200
    if case == "over":
        stream = ResponseStream([b" " * (cap // 2), b" " * (cap // 2), b" ", b"unread"])
    elif case == "redirect":
        headers, status = {"Location": "http://external.invalid/"}, 307
    elif case == "encoding":
        headers = {"Content-Encoding": "gzip"}
    requests = []

    async def serve(request):
        requests.append(request)
        return httpx.Response(status, headers=headers, stream=stream)

    original = httpx.AsyncClient
    monkeypatch.setattr(bridge.httpx, "AsyncClient", lambda **kwargs: original(
        **kwargs, transport=httpx.MockTransport(serve)))
    result = await bridge.BridgeClient(SimpleNamespace()).call("apply", request_id="id")
    assert result["ok"] is (case == "limit")
    if case != "limit":
        assert result["code"] == "bridge_invalid_response" and result["may_have_written"]
    if case == "over":
        assert stream.read_count == 3  # Stop on overflow, not after downloading the rest.
    elif case in {"redirect", "encoding"}:
        assert stream.read_count == 0
    assert stream.closed and len(requests) == 1


@pytest.mark.anyio
async def test_atomic_size_limit_preserves_existing_journal_and_restart(tmp_path):
    async with running(tmp_path, wait=0.01) as env:
        response = (await call(env, "snapshot", path=env.path)).json()
        job = env.service.jobs[response["request_id"]]
        path = env.service.store.jobs / filename(job["request_id"])
        original = path.read_bytes()
        with pytest.raises(OSError, match="journal_too_large"):
            env.service.store.save(job | {"padding": "x" * (4 * 1024 * 1024)})
        assert path.read_bytes() == original
        assert not list(env.service.store.jobs.glob(".tmp-*"))
        exact = {"padding": "x" * (4 * 1024 * 1024 - len(bridge.encoded({"padding": ""})))}
        backup = env.service.store.backups / filename("size-limit")
        env.service.store.atomic(backup, exact)
        assert env.service.store.read(backup) == exact
    async with running(tmp_path) as env:
        assert (await call(env, "result", path=env.path,
                           request_id=job["request_id"])).json() == response


@pytest.mark.anyio
async def test_timeout_journal_failure_keeps_job_context_and_cleans_event(tmp_path, monkeypatch):
    async with running(tmp_path, wait=0.04) as env:
        before = await seed(env)
        # Only this timeout fault uses a short claim budget; persistence still runs normally.
        monkeypatch.setattr(bridge, "APPLY_CLAIM_WAIT", env.service.wait_seconds)
        task, job = await claim(env, "apply", **apply_args(env))
        backup = (await prepare(env, job, before)).json()["backup_path"]

        def failed(job):
            raise OSError("disk failure during timeout")

        monkeypatch.setattr(env.service.store, "save", failed)
        response = await task
        assert response.status_code == 503
        assert response.json() == {"ok": False, "code": "storage_failed", "may_have_written": True,
                                   "request_id": job["request_id"], "path": env.path,
                                   "backup_path": backup, "durable": False}
        assert env.service.events == {}


@pytest.mark.anyio
async def test_oversized_admitted_job_fails_closed_without_corrupting_journal(
    tmp_path, monkeypatch,
):
    async with running(tmp_path) as env:
        before = await seed(env)
        task, job = await claim(env, "apply", **apply_args(env))
        save = env.service.store.save
        journal = env.service.store.jobs / filename(job["request_id"])
        original = journal.read_bytes()

        def oversized(record):
            save(record | {"padding": "x" * (4 * 1024 * 1024)})

        monkeypatch.setattr(env.service.store, "save", oversized)
        response = await prepare(env, job, before)
        assert response.status_code == 503 and response.json()["code"] == "storage_failed"
        assert journal.read_bytes() == original
        assert (await task).json()["code"] == "storage_failed"
        assert (await poll(env, ready=False)).status_code == 503
        assert env.service.events == {}
    async with running(tmp_path) as env:
        assert (await call(env, "result", path=env.path,
                           request_id=job["request_id"])).json()["code"] == "unknown_outcome"


@pytest.mark.anyio
async def test_case_sensitive_ids_have_distinct_lowercase_disk_names(tmp_path):
    replies, backups = {}, []
    async with running(tmp_path) as env:
        for rid in ("Request_A", "request_a"):
            before = await seed(env)
            task, job = await claim(env, "apply", **apply_args(env, rid))
            backup = (await prepare(env, job, before)).json()["backup_path"]
            backups.append(backup)
            assert Path(backup).name == filename(rid)
            result = success(env, job, before, backup)
            assert (await finish(env, job, result)).json() == {"ok": True}
            replies[rid] = (await task).json()
            assert (env.service.store.jobs / filename(rid)).is_file()
        assert backups[0].casefold() != backups[1].casefold()
    async with running(tmp_path) as env:
        for rid, reply in replies.items():
            assert (await call(env, "result", path=env.path, request_id=rid)).json() == reply
            assert (await call(env, "apply", **apply_args(env, rid))).json() == reply


@pytest.mark.anyio
@pytest.mark.parametrize("renamed", ["legacy.json", filename("wrong-id")])
async def test_wrong_or_legacy_disk_name_fails_closed(tmp_path, renamed):
    async with running(tmp_path, wait=0.001) as env:
        reply = (await call(env, "snapshot", path=env.path)).json()
    path = tmp_path / "state" / "jobs" / filename(reply["request_id"])
    path.rename(path.with_name(renamed))
    with pytest.raises(OSError):
        async with running(tmp_path):
            pass


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["save", "audit"])
@pytest.mark.parametrize("outcome", ["changed", "noop", "error"])
async def test_observed_result_is_readable_but_never_durable_or_acked(
    tmp_path, monkeypatch, failure, outcome,
):
    async with running(tmp_path) as env:
        before = await seed(env)
        stable = next(iter(env.service.jobs.values()))
        stable_reply = env.service.reply(stable)
        args = apply_args(env)
        if outcome == "noop":
            args["params"] = {"Exposure2012": 0}
        task, job = await claim(env, "apply", **args)
        backup = None
        if outcome != "noop":
            backup = (await prepare(env, job, before)).json()["backup_path"]
        result = success(env, job, before, backup)
        if outcome == "noop":
            result = {"ok": True, "code": "ok", "changed": False,
                      "snapshot": before | {"expected_token": "noop-token"}}
        elif outcome == "error":
            result = {"ok": False, "code": "sdk_error", "may_have_written": False}

        def broken(*args, **kwargs):
            raise OSError("private failure text must not escape")

        target, method = ((env.service.store, "save") if failure == "save"
                          else (env.service.audit, "append"))
        monkeypatch.setattr(target, method, broken)
        ack = await finish(env, job, result)
        assert ack.status_code == 503
        failed = ack.json()
        assert failed["code"] == "storage_failed" and failed["ok"] is False
        assert failed["observed_result"] == result and failed["durable"] is False
        assert failed["may_have_written"] is True and failed["path"] == env.path
        if backup:
            assert failed["backup_path"] == backup
        assert env.service.observed[job["request_id"]] == result
        assert (await task).json() == failed
        status = (await call(env, "status")).json()
        assert status["ok"] and status["storage_healthy"] is False
        assert "observed_result" not in status and "path" not in status
        assert (await call(env, "result", path=env.path,
                           request_id=stable["request_id"])).json() == stable_reply
        query = await call(env, "result", path=env.path, request_id=job["request_id"])
        assert query.status_code == 503 and query.json() == failed
        assert (await poll(env, ready=False)).status_code == 503
        assert (await finish(env, job, result)).status_code == 503
        assert (await prepare(env, job, before)).status_code == 503
        assert (await call(env, "apply", **args)).status_code == 503
        assert (await call(env, "snapshot", path=env.path)).status_code == 503
        assert env.service.events == {}
        other = Path(env.path).with_name("other.NEF")
        other.touch()
        denied = await call(env, "result", path=str(other), request_id=job["request_id"])
        assert denied.status_code == 409 and "observed_result" not in denied.json()
        outside = tmp_path / "outside.NEF"
        outside.touch()
        assert (await call(env, "result", path=str(outside),
                           request_id=job["request_id"])).status_code == 400
        assert (await env.client.post("/bridge/call", headers=MCP | {"Origin": "null"},
                                      json={"action": "status"})).status_code == 403
        assert (await env.client.post("/bridge/call", headers=MCP, json={
            "action": "result", "request_id": job["request_id"]})).status_code == 400
    async with running(tmp_path) as env:
        result = (await call(env, "result", path=env.path, request_id=job["request_id"])).json()
        assert result["code"] == "unknown_outcome" and "observed_result" not in result
        assert (await poll(env)).json()["job"] is False
        assert env.service.observed == {}


@pytest.mark.anyio
async def test_enqueue_storage_failure_has_context_and_status_remains_readable(
    tmp_path, monkeypatch,
):
    async with running(tmp_path) as env:
        def broken(*args):
            raise OSError("write failed")

        monkeypatch.setattr(env.service.store, "save", broken)
        response = await call(env, "snapshot", path=env.path)
        assert response.status_code == 503
        assert response.json()["path"] == env.path and response.json()["request_id"]
        assert response.json()["durable"] is False
        assert (await call(env, "status")).json()["storage_healthy"] is False


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["status", "snapshot", "sidecar_snapshot", "apply", "result"])
@pytest.mark.parametrize("failure", [httpx.ReadTimeout, httpx.ConnectError])
async def test_client_transport_failure_never_proves_result_was_unwritten(
    monkeypatch, action, failure,
):
    async def broken(request):
        raise failure("failed")

    original = httpx.AsyncClient
    monkeypatch.setattr(bridge.httpx, "AsyncClient", lambda **kwargs: original(
        **kwargs, transport=httpx.MockTransport(broken)))
    reply = await bridge.BridgeClient(SimpleNamespace()).call(action, request_id="id")
    assert reply["may_have_written"] is (action in {"apply", "result"})


def nested(depth):
    value = 0
    for _ in range(depth):
        value = [value]
    return value


@pytest.mark.anyio
async def test_request_depth_boundary_survives_journal_wrapper_and_restart(tmp_path):
    async with running(tmp_path) as env:
        task, job = await claim(env)
        before = snapshot(env)
        before["settings"]["DeepSDK"] = nested(36)  # Leaf is at HTTP envelope depth 40.
        result = {"ok": True, "code": "ok", "snapshot": before}
        payload = bridge.encoded(envelope(job, result=result))
        assert bridge.decode(payload) == envelope(job, result=result)
        assert (await finish(env, job, result)).status_code == 200
        reply = (await task).json()
    async with running(tmp_path) as env:
        assert (await call(env, "result", path=env.path,
                           request_id=job["request_id"])).json() == reply
        value = {"value": nested(63)}  # Stored root depth 0, deepest leaf depth 64.
        path = env.service.store.backups / filename("depth")
        env.service.store.atomic(path, value)
        assert env.service.store.read(path) == value
        previous = path.read_bytes()
        with pytest.raises(OSError, match="invalid_journal"):
            env.service.store.atomic(path, {"value": nested(64)})
        assert path.read_bytes() == previous
        with pytest.raises(ValueError):
            bridge.decode(bridge.encoded({"value": nested(40)}))


@pytest.mark.anyio
async def test_job_capacity_does_not_delete_tombstones_or_block_reads(tmp_path, monkeypatch):
    monkeypatch.setattr(bridge, "MAX_JOBS", 2)
    async with running(tmp_path, wait=0.001) as env:
        replies = [(await call(env, "snapshot", path=env.path)).json() for _ in range(2)]
        before = len(audit_records(tmp_path))
        full = await call(env, "snapshot", path=env.path)
        assert full.status_code == 409 and full.json()["code"] == "queue_capacity"
        assert len(env.service.jobs) == 2 and len(audit_records(tmp_path)) == before
        assert (await call(env, "status")).json()["storage_healthy"] is True
        for reply in replies:
            assert (await call(env, "result", path=env.path,
                               request_id=reply["request_id"])).json() == reply
    async with running(tmp_path, wait=0.001) as env:
        assert (await call(env, "snapshot", path=env.path)).json()["code"] == "queue_capacity"
    monkeypatch.setattr(bridge, "MAX_JOBS", 1)
    with pytest.raises(OSError, match="storage_capacity"):
        async with running(tmp_path):
            pass


@pytest.mark.anyio
async def test_storage_quota_reserves_worst_case_before_enqueue(tmp_path, monkeypatch):
    async with running(tmp_path, wait=0.1) as env:
        before = await seed(env)
        used = sum(p.stat().st_size for directory in (env.service.store.jobs,
                   env.service.store.backups) for p in directory.iterdir())
        reserve = 2 * bridge.MAX_RECORD_BYTES + bridge.MAX_BODY
        assert reserve == bridge.JOB_RESERVE_BYTES
        monkeypatch.setattr(bridge, "MAX_STORAGE_BYTES", used + reserve - 1)
        count = len(env.service.jobs)
        assert (await call(env, "apply", **apply_args(env))).json() == {
            "ok": False, "code": "queue_capacity", "may_have_written": False}
        assert len(env.service.jobs) == count and env.service.cache is not None
        monkeypatch.setattr(bridge, "MAX_STORAGE_BYTES", used + reserve)
        task, job = await claim(env, "apply", **apply_args(env))
        backup = (await prepare(env, job, before)).json()["backup_path"]
        assert (await finish(env, job, success(env, job, before, backup))).status_code == 200
        assert (await task).json()["ok"]
        total = sum(p.stat().st_size for directory in (env.service.store.jobs,
                    env.service.store.backups) for p in directory.iterdir())
        monkeypatch.setattr(bridge, "MAX_STORAGE_BYTES", total - 1)
    with pytest.raises(OSError, match="storage_capacity"):
        async with running(tmp_path):
            pass


@pytest.mark.anyio
@pytest.mark.parametrize("directory", ["jobs", "backups"])
@pytest.mark.parametrize("limit", ["count", "bytes", "temporary"])
async def test_startup_checks_resource_limits_before_loading_records(
    tmp_path, monkeypatch, directory, limit,
):
    store = bridge.Store(tmp_path / "state")
    target = getattr(store, directory)
    try:
        for index in range(2):
            name = filename(str(index))
            if limit == "temporary":
                name = ".tmp-" + str(index) * 32
            path = target / name
            path.write_bytes(b"not a record")
            path.chmod(0o600)
    finally:
        store.close()
    if limit == "count":
        monkeypatch.setattr(bridge, "MAX_JOBS", 1)
    elif limit == "bytes":
        monkeypatch.setattr(bridge, "MAX_STORAGE_BYTES", 10)

    def forbidden(*args):
        pytest.fail("resource checks must run before loading JSON")

    monkeypatch.setattr(bridge.Store, "read", forbidden)
    with pytest.raises(OSError, match="storage_capacity"):
        async with running(tmp_path):
            pass


@pytest.mark.anyio
async def test_runtime_accounting_includes_backups_and_crash_temporary_files(tmp_path, monkeypatch):
    async with running(tmp_path, wait=0.001) as env:
        reply = (await call(env, "snapshot", path=env.path)).json()
        store = env.service.store
        backup = store.backups / filename("leftover-backup")
        store.atomic(backup, {"saved": True})
        temporary = store.jobs / (".tmp-" + "a" * 32)
        temporary.write_bytes(b"incomplete")
        temporary.chmod(0o600)
        count, total = store.usage()
        assert count == 1
        assert total == sum(p.stat().st_size for directory in (store.jobs, store.backups)
                            for p in directory.iterdir())
        monkeypatch.setattr(bridge, "MAX_STORAGE_BYTES", total + bridge.JOB_RESERVE_BYTES - 1)
        assert (await call(env, "snapshot", path=env.path)).json()["code"] == "queue_capacity"
        assert (await call(env, "result", path=env.path,
                           request_id=reply["request_id"])).json() == reply
        assert temporary.exists() and backup.exists()  # No automatic pruning.


@pytest.mark.anyio
async def test_noop_and_error_audit_preserve_actual_fields(tmp_path):
    async with running(tmp_path) as env:
        before = await seed(env)
        args = apply_args(env, "noop") | {"params": {"Exposure2012": 0}}
        task, job = await claim(env, "apply", **args)
        noop = {"ok": True, "code": "ok", "changed": False, "snapshot": before}
        await finish(env, job, noop)
        await task
        record = audit_records(tmp_path)[-1]
        assert record["status"] == "noop" and record["changed"] is False
        assert record["actual_target"] == job["target"] | {
            "is_virtual_copy": before["is_virtual_copy"], "copy_name": before["copy_name"]}
        assert record["code"] == "ok"
        task, job = await claim(env, "apply", **apply_args(env, "failed"))
        result = {"ok": False, "code": "readback_mismatch", "may_have_written": False,
                  "readback_mismatches": {"Exposure2012": {"expected": 1, "actual": 0}}}
        await finish(env, job, result)
        await task
        record = audit_records(tmp_path)[-1]
        assert record["status"] == "failed" and record["may_have_written"] is False
        assert record["code"] == "readback_mismatch"
        assert record["readback_mismatches"] == result["readback_mismatches"]


@pytest.mark.anyio
async def test_f2_diagnostic_ack_rejects_exception_bags_before_storage(tmp_path):
    secret = "private-sdk-exception /private/catalog/internal.NEF"
    pair = {"expected": 1, "actual": "not numeric"}
    async with running(tmp_path) as env:
        before = await seed(env)
        task, job = await claim(env, "apply", **apply_args(env))
        await prepare(env, job, before)
        stored = env.service.store.jobs / filename(job["request_id"])
        original = stored.read_bytes()
        records = audit_records(tmp_path)
        valid = bridge.error("readback_mismatch", True,
                             readback_mismatches={"Exposure2012": pair})
        bad_diagnostics = [
            {}, [], {"sdk_exception": secret}, {"MaskPayload": pair}, {"Temp": pair},
            {"Tint": {"expected": 0, "actual": secret}},  # Legal SDK key, not this job's goal.
            {"Exposure2012": {"expected": 2, "actual": 0}},  # In domain, but not requested.
            {"Exposure2012": {"expected": True, "actual": 0}},
            {"Exposure2012": {"expected": secret, "actual": 0}},
            {"Exposure2012": {"expected": {"sdk_exception": secret}, "actual": 0}},
            {"Exposure2012": {"expected": 1, "actual": {"sdk_exception": secret}}},
            {"Exposure2012": {"expected": 1, "actual": [secret]}},
            {"Exposure2012": pair | {"sdk_exception": secret}},
            {"Exposure2012": {"actual": secret}},
            {"WhiteBalance": {"expected": "Custom", "actual": "As Shot"}},
        ]
        invalid = [valid | {"readback_mismatches": d} for d in bad_diagnostics]
        invalid += [valid | {"code": code} for code in (
            "sdk_error", "cancelled", "protected_photo", "mask_readback_mismatch")]
        for result in invalid:
            rejected = await finish(env, job, result)
            assert rejected.status_code == 400 and rejected.json()["code"] == "invalid_request"
            assert secret not in rejected.text
            assert stored.read_bytes() == original and audit_records(tmp_path) == records
            assert job["request_id"] not in env.service.observed
        assert (await finish(env, job, valid)).json() == {"ok": True}
        reply = (await task).json()
        assert reply["code"] == "readback_mismatch" and reply["readback_mismatches"] == (
            valid["readback_mismatches"])
        assert reply["readback_mismatches"]["Exposure2012"]["actual"] == "not numeric"
        assert audit_records(tmp_path)[-1]["readback_mismatches"] == valid["readback_mismatches"]


@pytest.mark.anyio
async def test_f2_diagnostic_ack_preserves_all_goals_wb_and_missing_actual(tmp_path):
    async with running(tmp_path, level=Level.FULL) as env:
        before = snapshot(env)
        before["params"] = {
            p.name: (p.min if p.min > 0 else 0) for p in bridge.PARAMETERS
        } | {"Temp": 5500, "Tint": 2.5}
        before["settings"].update({bridge.SDK_NAMES[k]: v for k, v in before["params"].items()})
        params = before["params"] | {"Temp": 6000, "Exposure2012": 1}
        params.pop("Tint")  # Its fractional supporting goal is copied honestly from the SDK.
        batches = [dict(list(params.items())[:64]), dict(list(params.items())[64:])]
        assert [len(batch) for batch in batches] == [64, 46]
        observed = {}
        for index, batch in enumerate(batches):
            # A failed write does not mint a token; observe again before the next batch.
            before["expected_token"] = f"diagnostic-token-{index}"
            task, job = await claim(env)
            assert (await finish(env, job, {
                "ok": True, "code": "ok", "snapshot": before})).json() == {"ok": True}
            assert (await task).json()["snapshot"] == before
            task, job = await claim(env, "apply", **(apply_args(env, f"diagnostic-{index}") | {
                "params": batch, "expected_token": before["expected_token"]}))
            await prepare(env, job, before)
            stored = env.service.jobs[job["request_id"]]
            goals = {bridge.SDK_NAMES[k]: v for k, v in batch.items()} | stored["changes"]
            diagnostics = {k: {"expected": v, "actual": "not numeric"} for k, v in goals.items()}
            if index == 0:
                assert diagnostics["Tint"]["expected"] == 2.5
                diagnostics["WhiteBalance"]["actual"] = "As Shot"
                diagnostics["Sharpness"].pop("actual")  # Lua nil is absent, not a made-up 0.
                diagnostics["Texture"]["actual"] = None
                diagnostics["Vibrance"]["actual"] = False
            result = bridge.error("readback_mismatch", True, readback_mismatches=diagnostics)
            assert (await finish(env, job, result)).json() == {"ok": True}
            assert (await task).json()["readback_mismatches"] == diagnostics
            assert audit_records(tmp_path)[-1]["readback_mismatches"] == diagnostics
            observed.update(diagnostics)
        assert set(observed) == {bridge.SDK_NAMES[p.name] for p in bridge.PARAMETERS} | {
            "WhiteBalance"}


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["snapshot", "mask_snapshot", "work_snapshot"])
async def test_f2_readonly_ack_rejects_apply_diagnostics_keeps_business_codes(tmp_path, action):
    async with running(tmp_path) as env:
        args = {"target": bridge.target_of(snapshot(env))} if action == "work_snapshot" else {}
        task, job = await claim(env, action, **args)
        result = bridge.error("readback_mismatch", False, readback_mismatches={
            "Exposure2012": {"expected": 1, "actual": 0}})
        rejected = await finish(env, job, result)
        assert rejected.status_code == 400 and rejected.json()["code"] == "invalid_request"
        clean = bridge.error("protected_photo", False)
        assert (await finish(env, job, clean)).json() == {"ok": True}
        reply = (await task).json()
        assert reply["code"] == "protected_photo" and reply["may_have_written"] is False
        assert "readback_mismatches" not in reply


@pytest.mark.anyio
async def test_f2_legacy_diagnostics_redacted_without_changing_original_receipt(tmp_path):
    secret = "private-sdk-exception /private/catalog/internal.NEF"
    async with running(tmp_path) as env:
        await seed(env)
        task, job = await claim(env, "apply", **apply_args(env))
        clean = bridge.error("sdk_error", True)
        await finish(env, job, clean)
        await task
        legacy = copy.deepcopy(env.service.jobs[job["request_id"]])
        legacy["response"]["readback_mismatches"] = {"sdk_exception": secret}
        original = copy.deepcopy(legacy)
        # Direct projection of an old receipt, not admission of a new malformed ACK.
        assert env.service.reply(legacy)["code"] == "sdk_error"
        assert secret not in json.dumps(env.service.reply(legacy))
        env.service.record(legacy, "unknown")
        assert secret not in json.dumps(audit_records(tmp_path))
        env.service.observed[job["request_id"]] = legacy["response"]
        failure = env.service.storage_failure(legacy)
        assert failure.details["observed_result"] == clean
        assert legacy == original


@pytest.mark.anyio
async def test_repeated_unknown_transition_does_not_grow_audit_log(tmp_path):
    async with running(tmp_path, wait=0.01) as env:
        task, job = await claim(env)
        await task
        count = len(audit_records(tmp_path))
        for _ in range(3):
            env.service.transition(env.service.jobs[job["request_id"]], "unknown")
        assert len(audit_records(tmp_path)) == count
    async with running(tmp_path):
        assert len(audit_records(tmp_path)) == count


@pytest.mark.anyio
async def test_orphan_backup_count_is_reserved_before_enqueue(tmp_path, monkeypatch):
    monkeypatch.setattr(bridge, "MAX_JOBS", 2)
    async with running(tmp_path) as env:
        for rid in ("orphan-one", "orphan-two"):
            env.service.store.atomic(env.service.store.backups / filename(rid), {})
        response = await call(env, "snapshot", path=env.path)
        assert response.json()["code"] == "queue_capacity"
        assert env.service.jobs == {} and env.service.events == {}
        assert (await call(env, "status")).json()["storage_healthy"] is True


def test_cli_passes_frozen_gate_and_never_enables_proxy_headers(tmp_path, monkeypatch):
    seen = {}

    def run(app, **kwargs):
        seen.update(kwargs)
        seen["app"] = app

    monkeypatch.setattr(bridge.uvicorn, "run", run)
    bridge.main(["--level", "patch", "--allow-root", str(tmp_path),
                 "--state-dir", str(tmp_path / "state"), "--log-dir", str(tmp_path / "log"),
                 "--port", str(PORT)])
    assert seen["host"] == "127.0.0.1"
    assert seen["port"] == PORT
    assert seen["proxy_headers"] is False
    assert not (tmp_path / "state").exists()  # lifespan, not import, owns storage


def sidecar_result(env, count=5):
    photos = []
    for index in range(count):
        path = Path(env.path) if index == 0 else Path(env.path).with_name(f"selected-{index}.CR3")
        path.touch(exist_ok=True)
        photos.append({"catalog_id": "catalog-1", "photo_id": f"master-{index}", "path": str(path),
                       "is_virtual_copy": False, "settings": snapshot(env)["settings"],
                       "metadata_status": "unknown" if index == 0 else "unverified SDK string"})
    return {"ok": True, "code": "ok", "may_have_written": False, "photos": photos,
            "primary_photo_id": "master-0", "instance_id": INSTANCE}


@pytest.mark.anyio
@pytest.mark.parametrize("count", [1, 5, 100])
@pytest.mark.parametrize("roots", [True, False])
async def test_sidecar_read_policy_full_selection_schema_and_durable_query(tmp_path, count, roots):
    async with running(tmp_path, level=Level.READ, roots=roots, wait=1) as env:
        result = sidecar_result(env, count)
        requested = result["photos"][-1]["path"]  # Need not be the primary photo.
        task, job = await claim(env, "sidecar_snapshot", path=requested)
        assert set(job) == bridge.ENVELOPE | {"action", "path"}
        assert (await prepare(env, job, snapshot(env))).status_code == 409
        assert (await finish(env, job, result)).json() == {"ok": True}
        reply = (await task).json()
        assert reply == result | {"path": requested, "request_id": job["request_id"]}
        assert (await finish(env, job, result)).json() == {"ok": True}  # Lost ACK.
        assert env.service.cache is None
        assert not list(env.service.store.backups.iterdir())
        assert all(p.read_bytes() == b"" for p in Path(env.path).parent.iterdir())
        assert [r["status"] for r in audit_records(tmp_path)] == ["started", "observed"]
    async with running(tmp_path, level=Level.READ, roots=roots) as env:
        assert (await call(env, "result", path=requested,
                           request_id=job["request_id"])).json() == reply
        assert (await poll(env)).json()["job"] is False


@pytest.mark.anyio
@pytest.mark.parametrize("key", ["params", "expected_token", "target", "request_id", "directory",
                                 "output_path", "backup_path", "level"])
async def test_sidecar_input_rejects_extra_keys(tmp_path, key):
    async with running(tmp_path) as env:
        response = await call(env, "sidecar_snapshot", **{"path": env.path, key: "extra"})
        assert response.status_code == 400 and not response.json()["may_have_written"]
        assert not env.service.jobs


@pytest.mark.anyio
@pytest.mark.parametrize("suffix", ["JPG", "JPEG", "DNG", "TIF", "TIFF", "XMP"])
async def test_sidecar_raw_only_at_enqueue(tmp_path, suffix):
    async with running(tmp_path) as env:
        path = Path(env.path).with_suffix("." + suffix)
        path.touch()
        response = await call(env, "sidecar_snapshot", path=str(path))
        assert response.json() == {"ok": False, "code": "invalid_path", "may_have_written": False}
        assert not env.service.jobs


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["empty", "over", "not-list", "duplicate-id", "duplicate-path",
    "alias-path", "catalog", "instance", "primary", "request-path", "virtual", "bool-int",
    "settings-list", "status-null", "status-empty", "status-long", "status-object",
    "missing-photo-key", "extra-photo-key", "extra-result-key", "snapshot", "token", "written"])
async def test_sidecar_worker_result_rejects_injection_and_incomplete_selection(tmp_path, case):
    async with running(tmp_path) as env:
        good = sidecar_result(env)
        bad = copy.deepcopy(good)
        p = bad["photos"][-1]
        if case == "empty":
            bad["photos"] = []
        elif case == "over":
            bad["photos"] *= 21
        elif case == "not-list":
            bad["photos"] = {"1": p}
        elif case == "duplicate-id":
            p["photo_id"] = bad["photos"][0]["photo_id"]
        elif case == "duplicate-path":
            p["path"] = env.path
        elif case == "alias-path":
            p["path"] = str(Path(env.path).parent) + "/./" + Path(env.path).name
        elif case == "catalog":
            p["catalog_id"] = "other-catalog"
        elif case == "instance":
            bad["instance_id"] = "other-instance"
        elif case == "primary":
            bad["primary_photo_id"] = "not-selected"
        elif case == "request-path":
            bad["photos"].pop(0)
            bad["primary_photo_id"] = p["photo_id"]
        elif case in {"virtual", "bool-int"}:
            p["is_virtual_copy"] = True if case == "virtual" else 0
        elif case == "settings-list":
            p["settings"] = []
        elif case.startswith("status-"):
            p["metadata_status"] = {"status-null": None, "status-empty": "",
                                     "status-long": "x" * 81, "status-object": {}}[case]
        elif case == "missing-photo-key":
            del p["settings"]
        elif case == "extra-photo-key":
            p["injection"] = {"path": "/elsewhere"}
        elif case == "written":
            bad["may_have_written"] = True
        else:
            bad[{"extra-result-key": "extra", "snapshot": "snapshot", "token": "expected_token"}[
                case]] = "injected"
        task, job = await claim(env, "sidecar_snapshot")
        assert (await finish(env, job, bad)).status_code in {400, 409}
        assert env.service.jobs[job["request_id"]]["state"] == "claimed"
        assert (await finish(env, job, good)).json() == {"ok": True}
        assert (await task).json()["photos"] == good["photos"]


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["outside", "symlink", "parent-symlink", "hardlink",
                                  "missing", "jpeg"])
async def test_sidecar_every_photo_path_checked_on_result_and_query(tmp_path, kind):
    async with running(tmp_path) as env:
        result = sidecar_result(env)
        task, job = await claim(env, "sidecar_snapshot")
        assert (await finish(env, job, result)).json() == {"ok": True}
        await task
        last = Path(result["photos"][-1]["path"])
        last.unlink()
        if kind == "outside":
            other = tmp_path / "outside.CR3"
            other.touch()
            result["photos"][-1]["path"] = str(other)
        elif kind == "symlink":
            last.symlink_to(env.path)
        elif kind == "parent-symlink":
            directory = last.parent / "link-dir"
            directory.symlink_to(last.parent, target_is_directory=True)
            last.touch()
            result["photos"][-1]["path"] = str(directory / last.name)
        elif kind == "hardlink":
            os.link(env.path, last)
        elif kind == "jpeg":
            last = last.with_suffix(".jpg")
            last.touch()
            result["photos"][-1]["path"] = str(last)
        # A persisted response is checked again, not blindly returned after path changes.
        if kind in {"symlink", "hardlink", "missing"}:
            reply = await call(env, "result", path=env.path, request_id=job["request_id"])
            assert reply.status_code == 400 and "photos" not in reply.json()
        # Use another request path for hardlinks: even an unrequested selected file is checked.
        requested = result["photos"][1]["path"]
        second, next_job = await claim(env, "sidecar_snapshot", path=requested)
        assert (await finish(env, next_job, result)).json()["code"] == "invalid_path"
        assert (await second).json()["code"] == "unknown_outcome"


@pytest.mark.anyio
async def test_sidecar_never_refreshes_or_consumes_legacy_token(tmp_path):
    async with running(tmp_path) as env:
        before = await seed(env)
        cached = env.service.cache
        task, job = await claim(env, "sidecar_snapshot")
        assert env.service.cache is cached
        assert (await finish(env, job, sidecar_result(env))).json() == {"ok": True}
        assert (await task).json()["ok"] and env.service.cache is cached
        task, job = await claim(env, "sidecar_snapshot")
        assert (await finish(env, job, {"ok": False, "code": "snapshot_invalid",
                                      "may_have_written": False})).json() == {"ok": True}
        await task
        assert env.service.cache is cached
        task, job = await claim(env, "apply", **(apply_args(env) | {"params": {"Exposure2012": 0}}))
        result = {"ok": True, "code": "ok", "changed": False, "snapshot": before}
        assert (await finish(env, job, result)).json() == {"ok": True}
        assert (await task).json()["changed"] is False


@pytest.mark.anyio
async def test_sidecar_fields_not_allowed_for_old_snapshot_or_apply(tmp_path):
    async with running(tmp_path) as env:
        for action in ("snapshot", "apply"):
            kwargs = {} if action == "snapshot" else apply_args(env)
            if action == "apply":
                await seed(env)
            task, job = await claim(env, action, **kwargs)
            assert (await finish(env, job, sidecar_result(env))).status_code == 400
            assert (await finish(env, job, {"ok": False, "code": "sdk_error",
                                          "may_have_written": False})).json() == {"ok": True}
            assert not (await task).json()["ok"]


@pytest.mark.anyio
async def test_sidecar_unknown_expired_takeover_restart_no_replay(tmp_path):
    clock = Clock()
    async with running(tmp_path, wait=.02, clock=clock) as env:
        expired = (await call(env, "sidecar_snapshot", path=env.path)).json()
        assert expired["code"] == "expired" and not expired["may_have_written"]
        task, job = await claim(env, "sidecar_snapshot")
        unknown = (await task).json()
        assert unknown["code"] == "unknown_outcome" and not unknown["may_have_written"]
        assert env.service.active == job["request_id"]
        assert (await poll(env)).json()["job"] is False
        clock.now += 6
        assert (await poll(env, "new-instance")).json()["job"] is False
        assert (await finish(env, job, sidecar_result(env))).status_code == 409
    async with running(tmp_path) as env:
        assert (await call(env, "result", path=env.path,
                           request_id=job["request_id"])).json() == unknown
        assert (await poll(env)).json()["job"] is False


@pytest.mark.anyio
@pytest.mark.parametrize("stage", ["enqueue", "claim", "result", "timeout"])
async def test_sidecar_storage_failure_is_never_a_possible_sdk_write(tmp_path, monkeypatch, stage):
    async with running(tmp_path, wait=.04) as env:
        if stage in {"result", "timeout"}:
            task, job = await claim(env, "sidecar_snapshot")
        elif stage == "claim":
            await poll(env)
            task = asyncio.create_task(call(env, "sidecar_snapshot", path=env.path))
            await asyncio.sleep(.005)

        def broken(*args):
            raise OSError("disk failure")

        monkeypatch.setattr(env.service.store, "save", broken)
        if stage == "enqueue":
            response = await call(env, "sidecar_snapshot", path=env.path)
        elif stage == "claim":
            response = await poll(env)
        elif stage == "result":
            response = await finish(env, job, sidecar_result(env))
        else:
            response = await task
        assert response.status_code == 503 and response.json()["may_have_written"] is False
        if stage != "enqueue":
            assert (await task).json()["may_have_written"] is False
        assert not list(env.service.store.backups.iterdir())


@pytest.mark.anyio
@pytest.mark.parametrize("bad", ["nan", "infinity", "deep", "duplicate", "huge"])
async def test_sidecar_http_settings_must_be_complete_bounded_finite_json(tmp_path, bad):
    async with running(tmp_path, wait=.5) as env:
        result = sidecar_result(env)
        task, job = await claim(env, "sidecar_snapshot")
        raw = bridge.encoded(envelope(job, result=result))
        if bad in {"nan", "infinity"}:
            raw = raw.replace(b'"Exposure2012":0', b'"Exposure2012":' + (
                b'NaN' if bad == "nan" else b'1e999'))
        elif bad == "deep":
            result["photos"][-1]["settings"]["nested"] = nested(40)
            raw = bridge.encoded(envelope(job, result=result))
        elif bad == "duplicate":
            raw = raw.replace(b'"Exposure2012":0', b'"Exposure2012":0,"Exposure2012":1')
        else:
            result["photos"][-1]["settings"]["huge"] = "x" * bridge.MAX_BODY
            raw = bridge.encoded(envelope(job, result=result))
        rejected = await env.client.post("/bridge/result", headers=LR | {
            "Content-Type": "application/json"}, content=raw)
        assert rejected.status_code in {400, 413}
        safe = {"ok": False, "code": "result_invalid", "may_have_written": False}
        assert (await finish(env, job, safe)).json() == {"ok": True}
        assert not (await task).json()["may_have_written"]


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["valid", "extra", "missing", "path", "primary", "instance",
                                 "virtual", "written", "status", "settings", "observed-invalid"])
async def test_sidecar_client_validates_final_response(tmp_path, monkeypatch, case):
    async with running(tmp_path) as env:
        payload = sidecar_result(env) | {"path": env.path, "request_id": "request-1"}
        if case == "extra":
            payload["injected"] = True
        elif case == "missing":
            del payload["photos"][1]["settings"]
        elif case == "path":
            payload["path"] = "/other.nef"
        elif case == "primary":
            payload["primary_photo_id"] = "not-selected"
        elif case == "instance":
            payload["instance_id"] = None
        elif case == "virtual":
            payload["photos"][1]["is_virtual_copy"] = True
        elif case == "written":
            payload["may_have_written"] = True
        elif case == "status":
            payload["photos"][1]["metadata_status"] = "x" * 81
        elif case == "settings":
            payload["photos"][1]["settings"] = []
        elif case == "observed-invalid":
            payload = {"ok": False, "code": "storage_failed", "may_have_written": False,
                       "observed_result": []}
        original = httpx.AsyncClient
        monkeypatch.setattr(bridge.httpx, "AsyncClient", lambda **kwargs: original(
            **kwargs, transport=httpx.MockTransport(lambda req: httpx.Response(200, json=payload))))
        response = await bridge.BridgeClient(env.settings).call("sidecar_snapshot", path=env.path)
        assert response["may_have_written"] is False
        assert response["ok"] is (case == "valid")
        if case == "valid":
            assert response == payload
        else:
            assert response["code"] == "bridge_invalid_response"


@pytest.mark.anyio
@pytest.mark.parametrize("outcome", ["ok", "error"])
async def test_sidecar_observed_storage_failure_query_is_readonly_and_rechecks_paths(
    tmp_path, monkeypatch, outcome,
):
    async with running(tmp_path) as env:
        result = sidecar_result(env)
        if outcome == "error":
            result = {"ok": False, "code": "snapshot_invalid", "may_have_written": False}
        task, job = await claim(env, "sidecar_snapshot")

        def broken(*args):
            raise OSError("disk failure")

        monkeypatch.setattr(env.service.store, "save", broken)
        ack = await finish(env, job, result)
        assert ack.status_code == 503
        failed = ack.json()
        assert failed["observed_result"] == result and failed["durable"] is False
        assert failed["may_have_written"] is False
        assert (await task).json() == failed
        assert (await call(env, "result", path=env.path,
                           request_id=job["request_id"])).json() == failed
        original = httpx.AsyncClient
        monkeypatch.setattr(bridge.httpx, "AsyncClient", lambda **kwargs: original(
            **kwargs, transport=httpx.MockTransport(lambda req: httpx.Response(503, json=failed))))
        client = bridge.BridgeClient(env.settings)
        assert await client.call("sidecar_snapshot", path=env.path) == failed
        if outcome == "ok":
            Path(result["photos"][-1]["path"]).unlink()
            query = (await call(env, "result", path=env.path,
                                request_id=job["request_id"])).json()
            assert "observed_result" not in query and query["may_have_written"] is False


@pytest.mark.anyio
async def test_sidecar_late_result_releases_unknown_without_dispatching_twice(tmp_path):
    async with running(tmp_path, wait=.02) as env:
        task, job = await claim(env, "sidecar_snapshot")
        pending = (await call(env, "result", path=env.path,
                              request_id=job["request_id"])).json()
        assert pending["code"] == "pending" and pending["may_have_written"] is False
        assert (await task).json()["code"] == "unknown_outcome"
        assert (await poll(env)).json()["job"] is False
        assert (await finish(env, job, sidecar_result(env))).json() == {"ok": True}
        reply = (await call(env, "result", path=env.path, request_id=job["request_id"])).json()
        assert reply["ok"] and reply["may_have_written"] is False
        assert env.service.active is None and env.service.cache is None


@pytest.mark.anyio
@pytest.mark.parametrize("state", ["queued", "claimed"])
async def test_sidecar_crash_tombstone_never_requeued(tmp_path, state):
    async with running(tmp_path, wait=.001) as env:
        reply = (await call(env, "sidecar_snapshot", path=env.path)).json()
        job = env.service.jobs[reply["request_id"]]
        env.service.store.save(job | {"state": state, "claimed": state == "claimed",
                                      "response": None})
    async with running(tmp_path) as env:
        reply = (await call(env, "result", path=env.path, request_id=job["request_id"])).json()
        assert reply["code"] == "unknown_outcome" and reply["may_have_written"] is False
        assert (await poll(env)).json()["job"] is False


@pytest.mark.anyio
async def test_sidecar_path_is_rechecked_before_claim(tmp_path):
    async with running(tmp_path, wait=.04) as env:
        await poll(env)
        task = asyncio.create_task(call(env, "sidecar_snapshot", path=env.path))
        await asyncio.sleep(.005)
        path = Path(env.path)
        path.unlink()
        path.symlink_to(path.with_name("missing.CR3"))
        assert (await poll(env)).json()["code"] == "invalid_path"
        reply = (await task).json()
        assert reply["code"] == "expired" and reply["may_have_written"] is False
        assert not env.service.jobs[reply["request_id"]]["claimed"]


@pytest.mark.parametrize("name", CURVE_NAMES)
@pytest.mark.parametrize("points", [[0, 0, 255, 255], [128, 300, -1, -10], [42, 43]])
def test_curve_snapshot_read_types_do_not_impose_write_policy(name, points):
    settings = {name: points, "Exposure2012": 0}
    assert bridge.snapshot_params(current_params(settings), settings)
    from palantir_mcp.workbench import checked_snapshot
    value = snapshot(SimpleNamespace(path="/fixture.nef"))
    value.update(settings=settings, params=current_params(settings))
    checked_snapshot(value, {"path": value["path"], "instance_id": INSTANCE})


def test_workbench_snapshot_keeps_scalar_json_identity_with_decoded_curves():
    from palantir_mcp.workbench import checked_snapshot

    before = curve_snapshot(SimpleNamespace(path="/fixture.nef"))
    job = {"path": before["path"], "instance_id": INSTANCE}
    # Shared curve decoding returns floats even when the SDK used integer points.
    checked_snapshot(before, job)
    before["params"]["Exposure2012"] = 0.0
    assert bridge.snapshot_params(before["params"], before["settings"])
    with pytest.raises(bridge.Failure):
        checked_snapshot(before, job)  # Retain the workbench's scalar JSON identity check.


@pytest.mark.parametrize("patch", [
    {"ToneCurvePV2012": [False, 0, 255, 255]}, {"ToneCurvePV2012": [[0, 0], [255, 255]]},
    {"ToneCurvePV2012": "0,0,255,255"}, {"ToneCurvePV2012": []},
    {"ToneCurvePV2012": [0, 0, 255]}, {"ToneCurvePV2012": [0, float("nan")]},
    {"Bogus": [0, 0, 255, 255]}, {"Exposure2012": False},
    {"ToneCurveName2012": "Custom"}, {"Temperature": 5500},
])
def test_snapshot_projection_never_accepts_unknown_or_scalar_coercions(patch):
    settings = {"Exposure2012": 0, "ToneCurvePV2012": [0, 0, 255, 255]}
    params = current_params(settings) | patch
    assert not bridge.snapshot_params(params, settings)
    assert not bridge.snapshot_params(params, settings | patch)


@pytest.mark.anyio
@pytest.mark.parametrize("curve_name", ["Linear", "Custom"])
@pytest.mark.parametrize("name", CURVE_NAMES)
@pytest.mark.parametrize("points", [[0, 24, 64, 80, 255, 255], [0, 0, 128, 100, 255, 230]])
async def test_curve_changes_need_explicit_confirmation_without_consuming_cache(
    tmp_path, curve_name, name, points,
):
    async with running(tmp_path) as env:
        await seed_curves(env, curve_name=curve_name)
        params = {name: points}
        args = apply_args(env, "confirmed-curve") | {"params": params}
        cached, count = env.service.cache, len(env.service.jobs)
        denied = await call(env, "apply", **args)
        assert denied.json() == bridge.error("confirmation_required")
        assert env.service.cache is cached and len(env.service.jobs) == count
        for value in (False, 1, "true", None):
            assert (await call(env, "apply", **args, confirmed=value)).status_code == 400
        assert (await poll(env)).json()["job"] is False
        task, job = await claim(env, "apply", **args, confirmed=True)
        assert "confirmed" not in job  # Strict Lua schema unchanged.
        assert env.service.jobs[job["request_id"]]["request"]["confirmed"] is True
        assert (await finish(env, job, bridge.error("cancelled"))).json() == {"ok": True}
        await task


@pytest.mark.anyio
async def test_same_curve_custom_noop_vs_name_change_confirmation(tmp_path):
    async with running(tmp_path) as env:
        before = await seed_curves(env)
        args = apply_args(env) | {"params": {
            "ToneCurvePV2012": before["params"]["ToneCurvePV2012"]}}
        assert (await call(env, "apply", **args)).json()["code"] == "confirmation_required"
        before = await seed_curves(env, curve_name="Custom")
        task, job = await claim(env, "apply", **args)
        assert env.service.jobs[job["request_id"]]["changes"] == {}
        result = {"ok": True, "code": "ok", "changed": False,
                  "snapshot": before | {"expected_token": "noop-curve"}}
        assert (await finish(env, job, result)).json() == {"ok": True}
        assert (await task).json()["changed"] is False
        assert list(env.service.store.backups.iterdir()) == []


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["curve", "same-name", "mixed", "channels", "scalar",
                                 "lift-black", "compress-white", "rgb-subtractive", "free-four",
                                 "mismatch", "custom-lost", "custom-missing"])
@pytest.mark.parametrize("action", ["apply", "work_apply"])
async def test_product_lua_curve_snapshot_apply_receipt_and_no_reexecution(tmp_path, case, action):
    async with running(tmp_path, wait=2) as env, lua_curve_worker(env) as worker:
        task, job = await claim(env)
        initial = await worker.execute(job)
        assert initial["ok"], initial
        before = initial["snapshot"]
        assert set(CURVE_NAMES) <= before["params"].keys()
        assert (await finish(env, job, initial)).json() == {"ok": True}
        assert (await task).json()["snapshot"] == before
        # Explicit empty work copy creation earns RAW ownership; never a fallback.
        workflow = {"mode": "work", "session_id": "curves", "candidate_id": "a", "version": 0}
        task, job = await claim(env, "work_apply", request_id="start-curve", params={},
                                expected_token=before["expected_token"], workflow=workflow)
        started = await worker.execute(job)
        assert started["ok"], started
        assert (await finish(env, job, started)).json() == {"ok": True}
        await task
        source = started["snapshot"]
        params = {"ToneCurvePV2012": [0, 0, 128, 140, 255, 255]}
        if case == "same-name":
            params = {"ToneCurvePV2012": [0, 0, 255, 255]}
        elif case == "mixed":
            params.update(Dehaze=12, ColorGradeGlobalHue=30, PostCropVignetteAmount=-10)
        elif case == "channels":
            params = {name: [0, 0, 128, 140, 255, 255] for name in CURVE_NAMES}
        elif case == "scalar":
            params = {"Dehaze": 12, "PostCropVignetteStyle": 2}
        elif case == "lift-black":
            params = {"ToneCurvePV2012": [0, 24, 128, 140, 255, 255]}
        elif case == "compress-white":
            params = {"ToneCurvePV2012": [0, 0, 128, 100, 255, 230]}
        elif case in {"rgb-subtractive", "free-four"}:
            params = {"ToneCurvePV2012Red": [0, 0, 128, 100, 255, 230],
                      "ToneCurvePV2012Green": [0, 0, 128, 110, 255, 235],
                      "ToneCurvePV2012Blue": [0, 0, 128, 115, 255, 240]}
            if case == "free-four":
                params["ToneCurvePV2012"] = [0, 24, 128, 140, 255, 255]
        elif case in {"mismatch", "custom-lost", "custom-missing"}:
            await worker.send({"kind": "ignore_curve", "key": (
                "ToneCurvePV2012" if case == "mismatch" else CURVE_NAME),
                "drop_name": case == "custom-missing"})
            assert (await worker.receive())["kind"] == "configured"
        args = {"path": env.path, "request_id": "lua-curve", "params": params,
                "expected_token": source["expected_token"]}
        if action == "work_apply":
            args["workflow"] = workflow | {"mode": "continue", "version": 1}
        if case != "scalar":
            args["confirmed"] = True
        task, job = await claim(env, action, **args)
        assert "confirmed" not in job
        result = await worker.execute(job)
        failed = case in {"mismatch", "custom-lost", "custom-missing"}
        assert result["ok"] is (not failed), result
        ack = await finish(env, job, result)
        assert ack.json() == {"ok": True}, ack.text
        reply = (await task).json()
        if failed:
            expected = ({"ToneCurvePV2012": {"expected": params["ToneCurvePV2012"],
                                            "actual": [0, 0, 255, 255]}}
                        if case == "mismatch" else {CURVE_NAME: {"expected": "Custom"} | (
                            {"actual": "Linear"} if case == "custom-lost" else {})})
            assert reply["code"] == "readback_mismatch"
            assert reply["readback_mismatches"] == expected
            assert reply["may_have_written"] is True
            assert "snapshot" not in reply and "sdk_verified" not in reply
            assert audit_records(tmp_path)[-1]["readback_mismatches"] == expected
        else:
            after = reply["snapshot"]
            assert after["settings"] == source["settings"] | params | (
                {CURVE_NAME: "Custom"} if case != "scalar" else {})
            assert after["params"] == current_params(after["settings"])
            if action == "work_apply":
                assert result["evidence"]["master"]["before"] == before["settings"]
        assert json.loads(Path(reply["backup_path"]).read_text()) == source
        original = (env.service.store.jobs / filename(args["request_id"])).read_bytes()
        assert (await call(env, action, **args)).json() == reply
        assert (await call(env, "result", path=env.path,
                           request_id=args["request_id"])).json() == reply
        assert (await finish(env, job, result)).json() == {"ok": True}
        assert (await poll(env)).json()["job"] is False
        assert (env.service.store.jobs / filename(args["request_id"])).read_bytes() == original
        await worker.send({"kind": "stop"})
        evidence = await worker.receive()
        assert evidence["master"] == before["settings"]
        assert evidence["copies"] == 1 and evidence["prepares"] == 2
        assert len(evidence["photo_writes"]) == (0 if case == "scalar" else 1)
        if case != "scalar":
            assert evidence["photo_writes"][0] == {
                k: v for k, v in params.items() if k in CURVE_NAMES} | {CURVE_NAME: "Custom"}
    async with running(tmp_path) as env:
        assert (await call(env, "result", path=env.path, request_id="lua-curve")).json() == reply
        assert (await call(env, action, **args)).json() == reply
        assert (await poll(env)).json()["job"] is False
        assert (env.service.store.jobs / filename("lua-curve")).read_bytes() == original


@pytest.mark.anyio
async def test_curve_readback_rejects_mismatch_unknown_mutations_and_scalar_reordering(tmp_path):
    from test_workflow_bridge import outcome

    async with running(tmp_path, wait=2) as env:
        before = await seed_curves(env)
        params = {"ToneCurvePV2012": [0, 0, 128, 140, 255, 255], "Exposure2012": 1, "Tint": 3}
        workflow = {"mode": "version", "session_id": "s", "candidate_id": "a", "version": 0}
        task, job = await claim(env, "work_apply", request_id="strict-curve", params=params,
                                expected_token=before["expected_token"], workflow=workflow,
                                confirmed=True)
        backup = (await prepare(env, job, before)).json()["backup_path"]
        valid = outcome(env, job, before, backup)
        curve_targets = [{"photo_id": valid["snapshot"]["photo_id"], "is_virtual_copy": True,
                          "operation": "applyDevelopSettings", "key": k}
                         for k in (CURVE_NAME, "ToneCurvePV2012")]
        valid["evidence"]["write_targets"][:0] = curve_targets
        original = env.service.store.jobs / filename(job["request_id"])
        stored = original.read_bytes()
        invalid = []
        for key, value in (("ToneCurvePV2012", [0, 0, 128, 141, 255, 255]),
                           ("ToneCurvePV2012", [0, 0, 255, 255]),
                           (CURVE_NAME, "Linear"), (CURVE_NAME, None),
                           ("Exposure2012", 1.0000001),
                           ("ToneCurvePV2012Red", [0, 0, 255, 255]), ("Unknown", 1)):
            bad = copy.deepcopy(valid)
            bad["snapshot"]["settings"][key] = value
            bad["snapshot"]["params"] = current_params(bad["snapshot"]["settings"])
            invalid.append(bad)
        missing_name = copy.deepcopy(valid)
        del missing_name["snapshot"]["settings"][CURVE_NAME]
        invalid.append(missing_name)
        for case in ("duplicate", "unknown", "scalar-api", "curve-api", "order", "extra"):
            bad = copy.deepcopy(valid)
            targets = bad["evidence"]["write_targets"]
            if case == "duplicate":
                targets[0] = targets[1]
            elif case == "unknown":
                targets[0]["key"] = "Unknown"
            elif case == "scalar-api":
                targets[2]["operation"] = "applyDevelopSettings"
            elif case == "curve-api":
                targets[1]["operation"] = "setValue"
            elif case == "order":
                targets[2], targets[3] = targets[3], targets[2]
            else:
                targets[0]["value"] = "not-in-protocol"
            invalid.append(bad)
        for bad in invalid:
            response = await finish(env, job, bad)
            assert response.status_code in (400, 409), response.text
            assert original.read_bytes() == stored
        # Shared curve tolerance is used; scalar comparison remains exact.
        valid["snapshot"]["settings"]["ToneCurvePV2012"][3] += 0.0000005
        valid["snapshot"]["params"] = current_params(valid["snapshot"]["settings"])
        assert (await finish(env, job, valid)).json() == {"ok": True}
        assert (await task).json()["ok"]


@pytest.mark.parametrize("actual", [
    [0, 0, 255, 254], [-5, 500, -2, -20], None, False, "unreadable"])
def test_curve_diagnostics_read_values_and_exact_goal_binding(actual):
    points = [0, 0, 128, 140, 255, 255]
    diagnostics = {"ToneCurvePV2012": {"expected": points, "actual": actual},
                   CURVE_NAME: {"expected": "Custom", "actual": "Linear"}}
    result = bridge.error("readback_mismatch", True, readback_mismatches=diagnostics)
    assert bridge.readback_diagnostics(result, params={"ToneCurvePV2012": points}) == diagnostics
    assert bridge.readback_diagnostics(result, goals={"ToneCurvePV2012": points,
                                                       CURVE_NAME: "Custom"}) == diagnostics
    for params in ({"Exposure2012": 1}, {"ToneCurvePV2012": [0, 0, 255, 255]}, {"Unknown": 1}):
        with pytest.raises(bridge.Failure):
            bridge.readback_diagnostics(result, params=params)


@pytest.mark.parametrize("name", CURVE_NAMES)
@pytest.mark.parametrize("points", [[0, 0, 255, 254], [0, 24, 128, 100, 255, 230]])
def test_free_y_readback_diagnostics_keep_exact_target_binding(name, points):
    diagnostics = {name: {"expected": points, "actual": [0, 0, 255, 255]}}
    result = bridge.error("readback_mismatch", True, readback_mismatches=diagnostics)
    assert bridge.readback_diagnostics(result, params={name: points}) == diagnostics


@pytest.mark.parametrize("key,pair", [
    ("Unknown", {"expected": [0, 0, 255, 255]}),
    (CURVE_NAME, {"expected": "Linear"}),
    ("EnableToneCurve", {"expected": False}),
    ("ToneCurvePV2012", {"expected": [0, 0, 255, 255], "extra": True}),
    *[("ToneCurvePV2012", {"expected": [0, 0, 255, 255], "actual": value})
      for value in ([], [0], [False, 0], [0, float("inf")], [[0, 0]], {"secret": "no"})],
    *[("ToneCurvePV2012", {"expected": value})
      for value in ([0, 0, 254, 254], [0, 0, 0, 1, 255, 255], [True, 0, 255, 255])],
    ("Exposure2012", {"expected": 1, "actual": [0, 0, 255, 255]}),
])
def test_curve_diagnostics_do_not_open_arbitrary_json(key, pair):
    with pytest.raises(bridge.Failure):
        bridge.readback_diagnostics(bridge.error(
            "readback_mismatch", True, readback_mismatches={key: pair}))


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["apply", "work_apply"])
@pytest.mark.parametrize(
    "case", ["new-curve", "same-custom-disabled", "ignored-enable", "scalar-only"]
)
async def test_lua_worker_enables_disabled_tone_curve_panel_end_to_end(tmp_path, action, case):
    from palantir_mcp.curves import CURVE_ENABLE

    initial_curve = [0, 30, 54, 62, 176, 164, 255, 224]
    target_curve = [0, 2, 64, 58, 128, 134, 192, 200, 255, 253]
    settings = {
        "Exposure2012": 0,
        "Dehaze": 0,
        "ProcessVersion": "15.4",
        "WhiteBalance": "As Shot",
        "Temperature": 5500,
        "Tint": 0,
        "ToneCurveName2012": "Custom" if case == "same-custom-disabled" else "Linear",
        CURVE_ENABLE: False,
        **{name: list(initial_curve) for name in CURVE_NAMES},
    }
    async with running(tmp_path, wait=2) as env, lua_curve_worker(env, settings=settings) as worker:
        task, job = await claim(env)
        initial = await worker.execute(job)
        assert initial["ok"], initial
        assert (await finish(env, job, initial)).json() == {"ok": True}
        before = (await task).json()["snapshot"]
        assert before["settings"][CURVE_ENABLE] is False
        workflow = {"mode": "work", "session_id": "curves", "candidate_id": "a", "version": 0}
        task, job = await claim(env, "work_apply", request_id="start-enable", params={},
                                expected_token=before["expected_token"], workflow=workflow)
        started = await worker.execute(job)
        assert started["ok"], started
        assert (await finish(env, job, started)).json() == {"ok": True}
        source = (await task).json()["snapshot"]
        if case == "ignored-enable":
            await worker.send({"kind": "ignore_curve", "key": CURVE_ENABLE})
            assert (await worker.receive()) == {"kind": "configured"}
        curve_target = initial_curve if case == "same-custom-disabled" else target_curve
        params = ({"Exposure2012": 0.5} if case == "scalar-only"
                  else {"ToneCurvePV2012": curve_target})
        args = {"request_id": f"enable-curve-{action}-{case}", "path": env.path,
                "expected_token": source["expected_token"], "params": params}
        if case != "scalar-only":
            args["confirmed"] = True
        if action == "work_apply":
            args["workflow"] = workflow | {"mode": "continue", "version": 1}
        task, job = await claim(env, action, **args)
        result = await worker.execute(job)
        assert (await finish(env, job, result)).json() == {"ok": True}
        reply = (await task).json()
        if case == "ignored-enable":
            assert reply["ok"] is False and reply["code"] == "readback_mismatch"
            assert reply["readback_mismatches"] == {
                CURVE_ENABLE: {"expected": True, "actual": False}
            }
        elif case == "scalar-only":
            assert reply["ok"] is True and reply["changed"] is True
            assert reply["snapshot"]["settings"][CURVE_ENABLE] is False
        else:
            assert reply["ok"] is True and reply["changed"] is True
            assert reply["sdk_verified"] is True
            assert reply["snapshot"]["settings"][CURVE_ENABLE] is True
            assert reply["snapshot"]["settings"][CURVE_NAME] == "Custom"
            assert reply["snapshot"]["settings"]["ToneCurvePV2012"] == params["ToneCurvePV2012"]
        await worker.send({"kind": "stop"})
        evidence = await worker.receive()
        if case == "scalar-only":
            assert len(evidence["photo_writes"]) == 0
        else:
            assert evidence["photo_writes"] == [{
                "ToneCurvePV2012": params["ToneCurvePV2012"],
                CURVE_NAME: "Custom",
                CURVE_ENABLE: True,
            }]


@pytest.mark.parametrize("definition", bridge.PARAMETERS, ids=lambda p: p.name)
def test_curve_snapshots_keep_all_111_scalar_types_strict(definition):
    from palantir_mcp import masks, workbench

    assert len(bridge.PARAMETERS) == 111
    assert len(bridge.SDK_NAMES) == 121
    before = curve_snapshot(SimpleNamespace(path="/fixture.nef"))
    sdk_name = definition.sdk or definition.name
    before["settings"][sdk_name] = definition.min
    before["params"] = current_params(before["settings"])
    job = {"path": before["path"], "instance_id": INSTANCE}
    assert definition.name in before["params"]
    assert bridge.snapshot_params(before["params"], before["settings"])
    masks._snapshot(before, job)
    workbench.checked_snapshot(before, job)
    for section, key in (("params", definition.name), ("settings", sdk_name)):
        for value in (True, str(definition.min), [0, 0, 255, 255]):
            bad = copy.deepcopy(before)
            bad[section][key] = value
            assert not bridge.snapshot_params(bad["params"], bad["settings"])
            with pytest.raises(bridge.Failure):
                masks._snapshot(bad, job)
            with pytest.raises(bridge.Failure):
                workbench.checked_snapshot(bad, job)


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["snapshot", "work_snapshot", "mask_snapshot"])
@pytest.mark.parametrize("points", [[0, 0, 255, 255], [128, 300, -1, -10], [42, 43]])
async def test_all_snapshot_routes_preserve_readable_curves_without_write_policy(
    tmp_path, action, points,
):
    from test_masks import capabilities

    async with running(tmp_path) as env:
        before = curve_snapshot(env)
        before["settings"].update({name: points for name in CURVE_NAMES})
        before["params"] = current_params(before["settings"])
        options = {"target": bridge.target_of(before)} if action == "work_snapshot" else {}
        task, job = await claim(env, action, **options)
        result = {"ok": True, "code": "ok", "snapshot": before}
        if action == "mask_snapshot":
            result.update(capabilities=capabilities(), masks=[])
        for name in CURVE_NAMES:
            bad = copy.deepcopy(result)
            del bad["snapshot"]["params"][name]
            assert (await finish(env, job, bad)).json()["code"] == "snapshot_invalid"
        assert (await finish(env, job, result)).json() == {"ok": True}
        reply = (await task).json()
        assert reply["snapshot"] == before
    async with running(tmp_path) as env:
        assert (await call(env, "result", path=env.path,
                           request_id=job["request_id"])).json() == reply
        assert (await poll(env)).json()["job"] is False


@pytest.mark.anyio
@pytest.mark.parametrize("action,operation", [
    ("apply", None), ("work_apply", None), ("workbench", "edit"),
    ("result", None), ("workbench", "result"),
])
@pytest.mark.parametrize("observed", [False, True], ids=["durable", "observed-only"])
async def test_client_curve_diagnostics_bind_requests_without_retry(
    monkeypatch, action, operation, observed,
):
    points = [0, 0, 128, 140, 255, 255]
    diagnostics = {"ToneCurvePV2012": {"expected": points, "actual": [0, 0, 255, 255]},
                   CURVE_NAME: {"expected": "Custom"}}
    failure = bridge.error("readback_mismatch", True, readback_mismatches=diagnostics)
    payload = (bridge.error("storage_failed", True, durable=False, observed_result=failure)
               if observed else failure)
    payload = payload | {"path": "/fixture.nef", "request_id": "curve-diagnostic"}
    requests = []
    original = httpx.AsyncClient

    async def respond(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json=payload)

    monkeypatch.setattr(bridge.httpx, "AsyncClient", lambda **kwargs: original(
        **kwargs, transport=httpx.MockTransport(respond)))
    client = bridge.BridgeClient(SimpleNamespace(bridge_port=PORT))
    args = {"path": "/fixture.nef", "request_id": "curve-diagnostic"}
    if operation:
        args["operation"] = operation
    lookup = action == "result" or operation == "result"
    if not lookup:
        args.update(params={"ToneCurvePV2012": points}, confirmed=True)
    assert await client.call(action, **args) == payload
    assert requests == [{"action": action, **args}]
    if not lookup:
        rejected = await client.call(action, **(args | {"params": {"Exposure2012": 1}}))
        assert rejected == bridge.error("bridge_invalid_response", True,
                                        request_id="curve-diagnostic")
        assert len(requests) == 2


@pytest.mark.anyio
async def test_curve_unknown_claim_restart_never_replays(tmp_path, monkeypatch):
    async with running(tmp_path) as env:
        before = await seed_curves(env)
        args = apply_args(env, "unknown-curve") | {
            "params": {"ToneCurvePV2012": [0, 0, 255, 255]}, "confirmed": True}
        monkeypatch.setattr(bridge, "APPLY_CLAIM_WAIT", .05)
        task, job = await claim(env, "apply", **args)
        await prepare(env, job, before)
        reply = (await task).json()
        assert reply["code"] == "unknown_outcome" and reply["may_have_written"] is True
        assert (await call(env, "apply", **args)).json() == reply
        assert (await poll(env)).json()["job"] is False
    async with running(tmp_path) as env:
        assert (await call(env, "apply", **args)).json() == reply
        assert (await call(env, "result", path=env.path,
                           request_id="unknown-curve")).json() == reply
        assert (await poll(env)).json()["job"] is False


def live_selection(env):
    photo = {"photo_id": "master-1", "path": env.path, "file_format": "RAW",
             "is_virtual_copy": False, "copy_name": None}
    return {"catalog_id": "catalog-1", "instance_id": INSTANCE, "has_primary": True,
            "primary": photo, "selection_count": 1, "truncated": False,
            "selected_photos": [photo | {"is_primary": True}],
            "active_sources": [{"name": "All Photos", "kind": "catalog", "path": None}],
            "read_only": True}


def export_preview(env, *, max_edge=1024, size=(32, 24), image_format="JPEG"):
    stream = BytesIO()
    Image.new("RGB", size, (20, 40, 60)).save(stream, format=image_format)
    raw = stream.getvalue()
    return {"catalog_id": "catalog-1", "photo_id": "master-1", "path": env.path,
            "is_virtual_copy": False, "copy_name": None, "mime_type": "image/jpeg",
            "width": size[0], "height": size[1], "size_bytes": len(raw), "max_edge": max_edge,
            "base64": base64.b64encode(raw).decode("ascii"),
            "rendered_by": "lightroom_export_session", "xmp_applied": True}


PREVIEW_PROVENANCE = {
    "rendered_by_lr": True, "color_space": "sRGB",
    "snapshot_token": "preview:12345678-1234-4321-8123-000000000001",
}


@pytest.mark.parametrize("extended", [False, True], ids=["legacy-p7b", "p0-1"])
def test_p0_1_preview_additive_provenance_preserves_legacy(extended):
    env = SimpleNamespace(path="/fixture.nef")
    value = export_preview(env)
    if extended:
        value.update(PREVIEW_PROVENANCE)
    before = copy.deepcopy(value)
    assert bridge.validate_preview(value, path=env.path, max_edge=1024) is value
    assert value == before  # Never synthesize provenance or an Apply token.
    assert ("snapshot_token" in value) is extended


PREVIEW_PROVENANCE_FORGERIES = [
    ("rendered_by_lr", False), ("rendered_by_lr", 1), ("rendered_by_lr", "true"),
    ("rendered_by_lr", None), ("color_space", "AdobeRGB"), ("color_space", "srgb"),
    ("color_space", None), ("color_space", ["sRGB"]),
    ("snapshot_token", None), ("snapshot_token", True), ("snapshot_token", {}),
    ("snapshot_token", ""), ("snapshot_token", "token-1"),
    ("snapshot_token", "preview:bad"),
    ("snapshot_token", PREVIEW_PROVENANCE["snapshot_token"] + "\n"),
    ("snapshot_token", "x" * 4097),
]


@pytest.mark.parametrize("field,value", PREVIEW_PROVENANCE_FORGERIES)
def test_p0_1_preview_provenance_strict_types_and_observation_namespace(field, value):
    env = SimpleNamespace(path="/fixture.nef")
    payload = export_preview(env) | PREVIEW_PROVENANCE | {field: value}
    with pytest.raises(bridge.BridgeError, match="bridge_protocol_error"):
        bridge.validate_preview(payload, path=env.path, max_edge=1024)


@pytest.mark.parametrize("present", [
    {"rendered_by_lr"}, {"color_space"}, {"snapshot_token"},
    {"rendered_by_lr", "color_space"}, {"rendered_by_lr", "snapshot_token"},
    {"color_space", "snapshot_token"},
])
def test_p0_1_preview_rejects_partial_provenance_bundle(present):
    env = SimpleNamespace(path="/fixture.nef")
    value = export_preview(env) | {k: PREVIEW_PROVENANCE[k] for k in present}
    with pytest.raises(bridge.BridgeError, match="bridge_protocol_error"):
        bridge.validate_preview(value, path=env.path, max_edge=1024)


def live_result(env, action, *, max_edge=1024):
    key, value = (("selection", live_selection(env)) if action == "live_selection"
                  else ("preview", export_preview(env, max_edge=max_edge)))
    return {"ok": True, "code": "ok", "may_have_written": False, key: value}


@pytest.mark.parametrize("action", sorted(bridge.LIVE_READ_ACTIONS))
def test_p7b_actions_are_never_writes_or_side_effects(action):
    assert action in bridge.ACTIONS
    assert action not in bridge.WRITE_ACTIONS | bridge.SIDE_EFFECT_ACTIONS | bridge.APPLY_ACTIONS
    assert action not in bridge.SNAPSHOT_ACTIONS
    errors = {"export_failed", "export_too_large", "export_cleanup_failed"}
    assert errors <= bridge.WORKER_ERRORS and errors <= bridge.BRIDGE_ERRORS
    assert "bridge_protocol_error" in bridge.BRIDGE_ERRORS


@pytest.mark.anyio
@pytest.mark.parametrize("action,level,roots", [
    (action, level, roots) for action in sorted(bridge.LIVE_READ_ACTIONS)
    for level, roots in ((Level.READ, False), (Level.READ, True), (Level.PATCH, True))
    if action == "live_selection" or roots
])
async def test_p7b_exact_jobs_read_permission_cache_and_ephemeral_results(
    tmp_path, action, level, roots,
):
    async with running(tmp_path, level=level, roots=roots, wait=1) as env:
        before = await seed(env)
        cached, provenance = env.service.cache, env.service.cache_request_id
        capabilities = env.service.mask_capabilities = {"sentinel": "unchanged"}
        revision = env.service.journal_revision
        files = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
        task, job = await claim(env, action)
        expected = bridge.ENVELOPE | {"action"}
        if action == "export_preview":
            expected |= {"path", "max_edge"}
            assert job["path"] == env.path and job["max_edge"] == 1024
        assert job.keys() == expected
        assert env.service.cache is cached and env.service.cache_request_id == provenance
        assert env.service.mask_capabilities is capabilities
        assert (await prepare(env, job, before)).json() == bridge.error("not_claimed")
        result = live_result(env, action)
        assert (await finish(env, job, result)).json() == {"ok": True}
        reply = (await task).json()
        context = {"request_id": job["request_id"]}
        if action == "export_preview":
            context["path"] = env.path
            assert (await call(env, "result", **context)).json() == result | context
        assert reply == result | context
        assert (await finish(env, job, result)).json() == {"ok": True}  # Lost ACK.
        assert env.service.reply(env.service.lookup_job(job["request_id"])) == reply
        assert (await poll(env)).json()["job"] is False
        assert env.service.cache is cached and env.service.cache_request_id == provenance
        assert env.service.mask_capabilities is capabilities
        assert env.service.journal_revision == revision
        env.service.store.save(env.service.ephemeral_jobs[job["request_id"]])
        assert job["request_id"] not in env.service.jobs  # No pollution of the durable ledger.
        assert job["request_id"] not in env.service.store.load()
        assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == files
        assert not any(b'"base64"' in data for data in files.values())
        if level == Level.PATCH:
            args = apply_args(env) | {"params": {"Exposure2012": 0}}
            apply_task, apply_job = await claim(env, "apply", **args)
            noop = {"ok": True, "code": "ok", "changed": False, "snapshot": before}
            assert (await finish(env, apply_job, noop)).json() == {"ok": True}
            assert (await apply_task).json()["changed"] is False
    async with running(tmp_path, level=level, roots=roots) as env:
        assert job["request_id"] not in env.service.jobs
        assert (await poll(env)).json()["job"] is False


@pytest.mark.anyio
@pytest.mark.parametrize("action,field", [
    (action, field) for action in sorted(bridge.LIVE_READ_ACTIONS)
    for field in ("path", "max_edge", "request_id", "expected_token", "target", "params",
                  "confirmed", "workflow", "permit", "changes", "instance_id", "server_epoch",
                  "protocol", "deadline", "preview_deadline", "baseline", "selection",
                  "preview", "extra")
    if action != "export_preview" or field not in {"path", "max_edge"}
])
async def test_p7b_request_exact_public_fields(tmp_path, action, field):
    async with running(tmp_path, level=Level.READ) as env:
        args = {"path": env.path} if action == "export_preview" else {}
        response = await call(env, action, **(args | {field: "injected"}))
        assert response.status_code == 400
        assert response.json() == bridge.error("invalid_request")
        assert env.service.jobs == {} and env.service.active is None


@pytest.mark.anyio
@pytest.mark.parametrize("max_edge", [True, False, 255, 1281, -1, 1024.0, "1024", None, [], {}])
async def test_p7b_export_max_edge_must_be_bounded_integer(tmp_path, max_edge):
    async with running(tmp_path, level=Level.READ) as env:
        response = await call(env, "export_preview", path=env.path, max_edge=max_edge)
        assert response.json() == bridge.error("invalid_request")
        assert not env.service.jobs


@pytest.mark.anyio
@pytest.mark.parametrize("max_edge", [256, 1024, 1280])
async def test_p7b_export_max_edge_bound_to_job_and_real_jpeg(tmp_path, max_edge):
    async with running(tmp_path, level=Level.READ) as env:
        task, job = await claim(env, "export_preview", max_edge=max_edge)
        assert job["max_edge"] == max_edge
        value = export_preview(env, max_edge=max_edge, size=(max_edge, 1))
        result = {"ok": True, "code": "ok", "may_have_written": False, "preview": value}
        assert (await finish(env, job, result)).json() == {"ok": True}
        assert (await task).json()["preview"] == value


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["missing", "relative", "null", "control", "traversal", "outside",
                                 "symlink", "hardlink", "directory", "suffix"])
async def test_p7b_export_preserves_path_policy(tmp_path, case):
    async with running(tmp_path, level=Level.READ) as env:
        path = env.path
        if case == "missing":
            path += ".missing"
        elif case == "relative":
            path = "selected.NEF"
        elif case == "null":
            path = None
        elif case == "control":
            path += "\x00"
        elif case == "traversal":
            path = str(Path(path).parent / ".." / "photos" / "selected.NEF")
        elif case == "outside":
            other = tmp_path / "outside.NEF"
            other.touch()
            path = str(other)
        elif case in {"symlink", "hardlink"}:
            other = Path(path).with_name("alias.NEF")
            if case == "symlink":
                other.symlink_to(path)
            else:
                other.hardlink_to(path)
            path = str(other)
        elif case == "directory":
            path = str(Path(path).parent)
        elif case == "suffix":
            other = Path(path).with_suffix(".txt")
            other.touch()
            path = str(other)
        response = await call(env, "export_preview", path=path)
        assert response.json() == bridge.error("invalid_path")
        assert env.service.jobs == {}


@pytest.mark.parametrize("count", [0, 1, 100, 101, 2**31 - 1])
@pytest.mark.parametrize("copy_name", [None, "", "副本 1"])
def test_p7b_selection_valid_bounds_and_nullable_copy_name(count, copy_name):
    value = live_selection(SimpleNamespace(path="/fixture.nef"))
    value["primary"]["copy_name"] = copy_name
    value.update(selection_count=count, truncated=count > 100, has_primary=count > 0)
    value["selected_photos"] = [value["primary"] | {"photo_id": str(i), "is_primary": i == 0}
                                for i in range(min(count, 100))]
    value["primary"] = (value["primary"] | {"photo_id": "0"}) if count else None
    value["active_sources"] = [
        {"name": None, "kind": None, "path": None},
        {"name": "Folder", "kind": "folder", "path": "/photos"},
    ] * 10
    assert bridge.validate_selection(value) is value
    if count > 100:
        value["primary"]["photo_id"] = "omitted-by-cap"
        value["selected_photos"][0]["is_primary"] = False
        assert bridge.validate_selection(value) is value


@pytest.mark.parametrize("has_primary", [False, True])
def test_p7b_selection_empty_array_preserves_independent_primary(has_primary):
    value = live_selection(SimpleNamespace(path="/fixture.nef"))
    value.update(has_primary=has_primary, selection_count=0, selected_photos=[], truncated=False)
    if not has_primary:
        value["primary"] = None
    before = copy.deepcopy(value)
    assert bridge.validate_selection(value) is value
    assert value == before  # Never synthesize a selected entry from the retained primary.


@pytest.mark.parametrize("case", [
    "object", "null", "nonzero-count", "truncated", "nil-primary-flag", "invalid-primary",
    "primary-not-selected", "nil-primary-with-selection",
])
def test_p7b_selection_empty_array_exception_keeps_strict_invariants(case):
    value = live_selection(SimpleNamespace(path="/fixture.nef"))
    value.update(selection_count=0, selected_photos=[], truncated=False)
    if case in {"object", "null"}:
        value["selected_photos"] = {} if case == "object" else None
    elif case == "nonzero-count":
        value["selection_count"] = 1
    elif case == "truncated":
        value["truncated"] = True
    elif case == "nil-primary-flag":
        value["primary"] = None  # has_primary=True still requires a valid primary object.
    elif case == "invalid-primary":
        del value["primary"]["photo_id"]
    else:
        value.update(selection_count=1, selected_photos=[value["primary"] | {
            "photo_id": "other", "is_primary": False}])
        if case == "nil-primary-with-selection":
            value.update(has_primary=False, primary=None)
    with pytest.raises(bridge.BridgeError, match="bridge_protocol_error"):
        bridge.validate_selection(value)


@pytest.mark.anyio
@pytest.mark.parametrize("has_primary", [False, True])
async def test_p7b_empty_selection_bridge_client_roundtrip(tmp_path, monkeypatch, has_primary):
    async with running(tmp_path, level=Level.READ, roots=False, wait=1) as env:
        original = httpx.AsyncClient
        monkeypatch.setattr(bridge.httpx, "AsyncClient", lambda **kwargs: original(
            **kwargs, transport=httpx.ASGITransport(app=env.app)))
        await poll(env)
        task = asyncio.create_task(bridge.BridgeClient(
            SimpleNamespace(bridge_port=PORT)).call("live_selection"))
        queued = await wait_enqueued(env, task)
        job = (await poll(env)).json()["job"]
        assert job["request_id"] == queued["request_id"]
        result = live_result(env, "live_selection")
        selection = result["selection"]
        selection.update(has_primary=has_primary, selection_count=0, selected_photos=[],
                         truncated=False)
        if not has_primary:
            selection["primary"] = None
        assert (await finish(env, job, result)).json() == {"ok": True}
        reply = await task
        assert reply == result | {"request_id": job["request_id"]}
        assert reply["selection"]["selected_photos"] == []
        assert reply["may_have_written"] is False
        assert (await finish(env, job, result)).json() == {"ok": True}
        assert env.service.jobs == {} and env.service.store.load() == {}
        assert env.service.cache is None and env.service.cache_request_id is None


SELECTION_FORGERIES = [
    (("extra",), True), (("catalog_id",), ""), (("catalog_id",), "a\x00b"),
    (("instance_id",), "x" * 161), (("instance_id",), "\ud800"),
    (("has_primary",), 1), (("has_primary",), False), (("primary",), None),
    (("selection_count",), True), (("selection_count",), -1), (("selection_count",), 2),
    (("selection_count",), 2**31), (("truncated",), 0), (("truncated",), True),
    (("read_only",), 1), (("read_only",), False), (("selected_photos",), {}),
    (("active_sources",), {}), (("primary", "photo_id"), "other"),
    (("primary", "path"), "/different.nef"), (("primary", "is_primary"), True),
    (("selected_photos", 0, "is_primary"), False), (("selected_photos", 0, "is_primary"), 1),
    (("selected_photos", 0, "is_virtual_copy"), 0),
    (("selected_photos", 0, "copy_name"), False), (("selected_photos", 0, "file_format"), ""),
    (("selected_photos", 0, "file_format"), "x" * 81),
    (("selected_photos", 0, "path"), "relative.nef"),
    (("selected_photos", 0, "path"), "/root/../file.nef"),
    (("selected_photos", 0, "copy_name"), "bad\nname"),
    (("active_sources", 0, "name"), "\x7f"), (("active_sources", 0, "kind"), False),
    (("active_sources", 0, "path"), False), (("active_sources", 0, "path"), "relative"),
    (("active_sources", 0, "extra"), True),
]


def forged(value, keys, replacement):
    value = copy.deepcopy(value)
    parent = value
    for key in keys[:-1]:
        parent = parent[key]
    parent[keys[-1]] = replacement
    return value


@pytest.mark.parametrize("keys,replacement", SELECTION_FORGERIES)
def test_p7b_selection_rejects_structural_and_string_forgery(keys, replacement):
    value = forged(live_selection(SimpleNamespace(path="/fixture.nef")), keys, replacement)
    with pytest.raises(bridge.BridgeError) as caught:
        bridge.validate_selection(value)
    assert caught.value.code == "bridge_protocol_error"


@pytest.mark.parametrize("case", ["missing", "photos-over-limit", "sources-over-limit", "duplicate",
                                 "no-primary-count", "no-primary-list", "no-primary-object"])
def test_p7b_selection_rejects_incomplete_or_inconsistent_lists(case):
    value = live_selection(SimpleNamespace(path="/fixture.nef"))
    if case == "missing":
        del value["primary"]["copy_name"]
    elif case == "photos-over-limit":
        value.update(selection_count=101, truncated=True)
        value["selected_photos"] *= 101
    elif case == "sources-over-limit":
        value["active_sources"] *= 21
    elif case == "duplicate":
        value["selected_photos"] *= 2
        value["selection_count"] = 2
    else:
        value.update(has_primary=False, primary=None, selection_count=0, selected_photos=[])
        if case == "no-primary-count":
            value["selection_count"] = 1
        elif case == "no-primary-list":
            value["selected_photos"] = [live_selection(SimpleNamespace(path="/f.nef"))["primary"]]
        else:
            value["primary"] = live_selection(SimpleNamespace(path="/f.nef"))["primary"]
    with pytest.raises(bridge.BridgeError, match="bridge_protocol_error"):
        bridge.validate_selection(value)


PREVIEW_FORGERIES = [
    (("extra",), True), (("catalog_id",), None), (("photo_id",), " "),
    (("path",), "/wrong.nef"), (("is_virtual_copy",), 1), (("copy_name",), 0),
    (("copy_name",), "bad\x85name"), (("copy_name",), "x" * 4097),
    (("mime_type",), "image/png"), (("rendered_by",), "embedded_preview"),
    (("xmp_applied",), 1), (("xmp_applied",), False), (("max_edge",), True),
    (("max_edge",), 1024.0), (("max_edge",), 256), (("width",), 0), (("height",), True),
    (("height",), 1025), (("width",), 33), (("size_bytes",), True), (("size_bytes",), 0),
    (("size_bytes",), 512 * 1024 + 1), (("size_bytes",), 12),
    (("base64",), None), (("base64",), ""), (("base64",), "not base64!"),
    (("base64",), "非ASCII"), (("base64",), "a" * (700 * 1024)),
]


@pytest.mark.parametrize("extended", [False, True], ids=["legacy-p7b", "p0-1"])
@pytest.mark.parametrize("keys,replacement", PREVIEW_FORGERIES)
def test_p7b_preview_rejects_metadata_or_base64_forgery(keys, replacement, extended):
    env = SimpleNamespace(path="/fixture.nef")
    payload = export_preview(env) | (PREVIEW_PROVENANCE if extended else {})
    value = forged(payload, keys, replacement)
    with pytest.raises(bridge.BridgeError, match="bridge_protocol_error"):
        bridge.validate_preview(value, path=env.path, max_edge=1024)


@pytest.mark.parametrize("extended", [False, True], ids=["legacy-p7b", "p0-1"])
@pytest.mark.parametrize("case", [
    "png", "prefixed-png", "header-only", "truncated", "dimensions", "oversize-decoded",
    "oversize-header", "whitespace", "bad-padding",
])
def test_p7b_preview_validates_real_jpeg_dimensions_bytes_and_corruption(case, extended):
    env = SimpleNamespace(path="/fixture.nef")
    value = export_preview(env) | (PREVIEW_PROVENANCE if extended else {})
    raw = base64.b64decode(value["base64"])
    if case in {"png", "prefixed-png"}:
        raw = base64.b64decode(export_preview(env, image_format="PNG")["base64"])
        if case == "prefixed-png":
            raw = b"\xff\xd8\xff" + raw
    elif case == "header-only":
        raw = b"\xff\xd8\xff"
    elif case == "truncated":
        raw = raw[:-12]  # Header parses; load() must still reject the truncated entropy stream.
        with Image.open(BytesIO(raw)) as image:
            assert image.format == "JPEG" and image.size == (32, 24)
            image.verify()
    elif case == "dimensions":
        raw = base64.b64decode(export_preview(env, size=(33, 24))["base64"])
    elif case == "oversize-header":
        raw = base64.b64decode(export_preview(env, size=(1281, 1))["base64"])
    elif case == "oversize-decoded":
        raw += b"\x00" * (bridge.MAX_PREVIEW_BYTES + 1 - len(raw))
    value.update(base64=base64.b64encode(raw).decode("ascii"), size_bytes=len(raw))
    if case == "oversize-decoded":
        value["size_bytes"] = bridge.MAX_PREVIEW_BYTES  # Encoded length is still within the cap.
    elif case == "whitespace":
        value["base64"] += "\n"
    elif case == "bad-padding":
        value["base64"] = value["base64"].rstrip("=") + "==="
    with pytest.raises(bridge.BridgeError, match="bridge_protocol_error"):
        bridge.validate_preview(value, path=env.path, max_edge=1024)


@pytest.mark.parametrize("value", [None, [], "", 1, True])
def test_p7b_public_validators_always_raise_bridge_error(value):
    with pytest.raises(bridge.BridgeError, match="bridge_protocol_error"):
        bridge.validate_selection(value)
    with pytest.raises(bridge.BridgeError, match="bridge_protocol_error"):
        bridge.validate_preview(value, path="/fixture.nef", max_edge=1024)


@pytest.mark.parametrize("size", [(1, 1), (1024, 1)])
def test_p7b_preview_accepts_exact_byte_and_dimension_bounds(size):
    env = SimpleNamespace(path="/fixture.nef")
    value = export_preview(env, size=size)
    raw = base64.b64decode(value["base64"])
    # Legal trailing bytes do not change the decoded JPEG; exercise the inclusive byte cap.
    raw += b"\x00" * (bridge.MAX_PREVIEW_BYTES - len(raw))
    value.update(base64=base64.b64encode(raw).decode("ascii"), size_bytes=len(raw))
    assert bridge.validate_preview(value, path=env.path, max_edge=1024) is value


@pytest.mark.anyio
@pytest.mark.parametrize("extended", [False, True], ids=["legacy-p7b", "p0-1"])
async def test_p0_1_bridge_client_preview_roundtrip_is_ephemeral_and_token_neutral(
    tmp_path, monkeypatch, extended,
):
    async with running(tmp_path, wait=1) as env:
        before = await seed(env)
        cached, provenance = env.service.cache, env.service.cache_request_id
        saved, revision = copy.deepcopy(cached), env.service.journal_revision
        files = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
        task, job = await claim(env, "export_preview")
        result = live_result(env, "export_preview")
        if extended:
            result["preview"].update(PREVIEW_PROVENANCE)
        assert (await finish(env, job, result)).json() == {"ok": True}
        reply = (await task).json()
        assert reply["preview"] == result["preview"]
        assert ("snapshot_token" in reply["preview"]) is extended
        lookup = await call(env, "result", path=env.path, request_id=job["request_id"])
        assert lookup.json() == reply
        original = httpx.AsyncClient
        requests = []

        def respond(request):
            requests.append(json.loads(request.content))
            return httpx.Response(200, json=reply)

        monkeypatch.setattr(bridge.httpx, "AsyncClient", lambda **kwargs: original(
            **kwargs, transport=httpx.MockTransport(respond)))
        client = bridge.BridgeClient(env.settings)
        assert await client.call("export_preview", path=env.path) == reply
        assert requests == [{"action": "export_preview", "path": env.path}]
        assert env.service.cache is cached and cached == saved
        assert env.service.cache_request_id == provenance
        assert env.service.journal_revision == revision
        assert cached[0]["expected_token"] == before["expected_token"]
        assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == files


@pytest.mark.anyio
@pytest.mark.parametrize("field,value", PREVIEW_PROVENANCE_FORGERIES)
async def test_p0_1_bridge_and_client_fail_closed_on_invalid_provenance(
    tmp_path, monkeypatch, field, value,
):
    async with running(tmp_path, wait=1) as env:
        await seed(env)
        cached, saved = env.service.cache, copy.deepcopy(env.service.cache)
        task, job = await claim(env, "export_preview")
        good = live_result(env, "export_preview")
        good["preview"].update(PREVIEW_PROVENANCE)
        bad = copy.deepcopy(good)
        bad["preview"][field] = value
        rejected = await finish(env, job, bad)
        assert rejected.status_code == 400
        assert rejected.json() == bridge.error("bridge_protocol_error")
        assert env.service.ephemeral_jobs[job["request_id"]]["state"] == "claimed"
        original = httpx.AsyncClient
        payload = bad | {"path": env.path, "request_id": job["request_id"]}
        monkeypatch.setattr(bridge.httpx, "AsyncClient", lambda **kwargs: original(
            **kwargs, transport=httpx.MockTransport(lambda req: httpx.Response(200, json=payload))))
        assert await bridge.BridgeClient(env.settings).call("export_preview", path=env.path) == (
            bridge.error("bridge_protocol_error"))
        assert env.service.cache is cached and cached == saved
        assert (await finish(env, job, good)).json() == {"ok": True}
        assert (await task).json()["preview"] == good["preview"]


@pytest.mark.anyio
@pytest.mark.parametrize("action", sorted(bridge.LIVE_READ_ACTIONS))
@pytest.mark.parametrize("case", [
    "written", "numeric-written", "missing-written", "extra", "missing", "forged-inner",
    "wrong-instance", "apply-refusal", "wrong-code", "error-with-payload", "error-written",
    "error-numeric-written",
])
async def test_p7b_bridge_rejects_forged_receipts_without_consuming_job(tmp_path, action, case):
    async with running(tmp_path, wait=1) as env:
        await seed(env)
        cached = env.service.cache
        task, job = await claim(env, action)
        good = live_result(env, action)
        bad = copy.deepcopy(good)
        key = "selection" if action == "live_selection" else "preview"
        if case == "written":
            bad["may_have_written"] = True
        elif case == "numeric-written":
            bad["may_have_written"] = 0
        elif case == "missing-written":
            del bad["may_have_written"]
        elif case == "extra":
            bad["snapshot"] = snapshot(env)
        elif case == "missing":
            del bad[key]
        elif case == "forged-inner":
            bad[key]["extra"] = "not-public"
        elif case == "wrong-instance":
            if action == "live_selection":
                bad[key]["instance_id"] = "wrong-instance"
            else:
                bad[key]["path"] += ".different"
        elif case == "apply-refusal":
            bad = bridge.error("raw_vc_controller_write_blocked")
        elif case == "wrong-code":
            bad["code"] = "sdk_error"
        elif case == "error-with-payload":
            bad.update(ok=False, code="export_failed")
        else:
            bad = bridge.error("export_failed", True if case == "error-written" else 0)
        rejected = await finish(env, job, bad)
        assert rejected.status_code == 400
        assert rejected.json() == bridge.error("bridge_protocol_error")
        assert env.service.ephemeral_jobs[job["request_id"]]["state"] == "claimed"
        assert env.service.cache is cached
        assert (await finish(env, job, good)).json() == {"ok": True}
        assert (await task).json()[key] == good[key]
        assert env.service.cache is cached


@pytest.mark.anyio
@pytest.mark.parametrize("action", sorted(bridge.LIVE_READ_ACTIONS))
@pytest.mark.parametrize("code", ["export_failed", "export_too_large", "export_cleanup_failed",
                                 "no_selection", "no_catalog"])
async def test_p7b_worker_errors_are_readonly_and_preserve_cache(tmp_path, action, code):
    async with running(tmp_path) as env:
        await seed(env)
        cached, rid = env.service.cache, env.service.cache_request_id
        task, job = await claim(env, action)
        result = bridge.error(code)
        assert (await finish(env, job, result)).json() == {"ok": True}
        reply = (await task).json()
        assert reply["code"] == code and reply["may_have_written"] is False
        assert env.service.cache is cached and env.service.cache_request_id == rid
        assert job["request_id"] not in env.service.store.load()


@pytest.mark.anyio
async def test_p7b_export_claim_wait_does_not_extend_lease_or_renew_on_poll(tmp_path, monkeypatch):
    timer = Clock()
    monkeypatch.setattr(bridge, "monotonic", timer)
    async with running(tmp_path, wait=3, clock=timer) as env:
        task, job = await claim(env, "export_preview")
        internal = env.service.ephemeral_jobs[job["request_id"]]
        assert internal["deadline"] == 103 and internal["preview_deadline"] == 140
        timer.now = 104
        assert (await poll(env, ready=False)).json()["job"] is False
        await asyncio.sleep(.04)
        assert not task.done()
        assert env.service.ephemeral_jobs[job["request_id"]]["preview_deadline"] == 140
        timer.now = 140
        reply = (await asyncio.wait_for(task, 1)).json()
        assert reply["code"] == "unknown_outcome" and reply["may_have_written"] is False
        assert (await poll(env)).json()["job"] is False
        assert (await finish(env, job, live_result(env, "export_preview"))).json() == {"ok": True}
        assert env.service.reply(env.service.lookup_job(job["request_id"]))["preview"]["base64"]
        assert env.service.active is None


@pytest.mark.anyio
@pytest.mark.parametrize("action", sorted(bridge.LIVE_READ_ACTIONS))
async def test_p7b_expired_unknown_and_restart_never_replay(tmp_path, monkeypatch, action):
    monkeypatch.setattr(bridge, "PREVIEW_CLAIM_WAIT", .03)
    async with running(tmp_path, wait=.03) as env:
        await seed(env)
        cached = env.service.cache
        args = {"path": env.path} if action == "export_preview" else {}
        expired = (await call(env, action, **args)).json()
        assert expired["code"] == "expired" and expired["may_have_written"] is False
        task, job = await claim(env, action)
        unknown = (await task).json()
        assert unknown["code"] == "unknown_outcome" and unknown["may_have_written"] is False
        assert env.service.cache is cached
        assert (await poll(env)).json()["job"] is False
    async with running(tmp_path) as env:
        assert job["request_id"] not in env.service.jobs
        assert expired["request_id"] not in env.service.jobs
        assert (await poll(env)).json()["job"] is False
        assert (await finish(env, job, live_result(env, action))).status_code == 409


@pytest.mark.anyio
@pytest.mark.parametrize("action", sorted(bridge.LIVE_READ_ACTIONS))
@pytest.mark.parametrize("case", [
    "valid", "extra", "inner", "context", "written", "numeric-written", "missing-written",
    "error", "error-written", "internal", "internal-written", "http", "observed",
    "observed-invalid",
])
async def test_p7b_client_validates_success_errors_context_and_observed(
    tmp_path, monkeypatch, action, case,
):
    env = SimpleNamespace(path=str(tmp_path / "fixture.nef"))
    args = {"path": env.path} if action == "export_preview" else {}
    context = {"request_id": "read-1", **args}
    payload = live_result(env, action) | context
    key = "selection" if action == "live_selection" else "preview"
    valid = case in {"valid", "error", "internal", "observed"}
    if case == "extra":
        payload["settings"] = {}
    elif case == "inner":
        payload[key]["extra"] = True
    elif case == "context":
        payload["path"] = "/other.nef"
    elif case in {"written", "numeric-written"}:
        payload["may_have_written"] = True if case == "written" else 0
    elif case == "missing-written":
        del payload["may_have_written"]
    elif case in {"error", "error-written", "internal", "internal-written"}:
        payload = bridge.error("bridge_internal_error" if case.startswith("internal")
                               else "export_failed", case.endswith("written"))
    elif case in {"observed", "observed-invalid"}:
        observed = live_result(env, action)
        if case == "observed-invalid":
            observed["may_have_written"] = True
        payload = bridge.error("storage_failed", durable=False, observed_result=observed) | context
    requests = []
    original = httpx.AsyncClient

    def respond(request):
        requests.append(request)
        assert request.extensions["timeout"]["read"] == (45 if action == "export_preview" else 15)
        return httpx.Response(503 if case == "http" else 200, json=payload)

    monkeypatch.setattr(bridge.httpx, "AsyncClient", lambda **kwargs: original(
        **kwargs, transport=httpx.MockTransport(respond)))
    reply = await bridge.BridgeClient(SimpleNamespace(bridge_port=PORT)).call(action, **args)
    assert reply["may_have_written"] is False
    assert reply == (payload if valid else bridge.error("bridge_protocol_error"))
    assert len(requests) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("action", sorted(bridge.LIVE_READ_ACTIONS))
@pytest.mark.parametrize("exc,code", [(httpx.ReadTimeout, "bridge_timeout"),
                                    (httpx.ConnectError, "bridge_unavailable"),
                                    (RuntimeError, "bridge_internal_error")])
async def test_p7b_client_transport_and_internal_failures_are_never_writes(
    monkeypatch, action, exc, code,
):
    original = httpx.AsyncClient
    requests = []

    def respond(request):
        requests.append(request)
        raise exc("sensitive exception not public")

    monkeypatch.setattr(bridge.httpx, "AsyncClient", lambda **kwargs: original(
        **kwargs, transport=httpx.MockTransport(respond)))
    args = {"path": "/fixture.nef"} if action == "export_preview" else {}
    reply = await bridge.BridgeClient(SimpleNamespace()).call(action, **args)
    assert reply == bridge.error(code) and len(requests) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("action,args", [
    ("live_selection", {"path": "/fixture.nef"}),
    ("live_selection", {"request_id": "caller-id"}),
    ("export_preview", {"path": "/fixture.nef", "max_edge": True}),
    ("export_preview", {"path": "/fixture.nef", "target": {}}), ("export_preview", {}),
])
async def test_p7b_client_rejects_invalid_arguments_before_transport(monkeypatch, action, args):
    def forbidden(**kwargs):
        pytest.fail("invalid request reached transport")

    monkeypatch.setattr(bridge.httpx, "AsyncClient", forbidden)
    assert await bridge.BridgeClient(SimpleNamespace()).call(action, **args) == bridge.error(
        "invalid_request")


@pytest.mark.anyio
@pytest.mark.parametrize("action", sorted(bridge.LIVE_READ_ACTIONS))
@pytest.mark.parametrize("exc,code", [(RuntimeError, "bridge_internal_error"),
                                    (OSError, "storage_failed")])
async def test_p7b_bridge_internal_errors_still_prove_readonly(
    tmp_path, monkeypatch, action, exc, code,
):
    async with running(tmp_path) as env:
        def broken(*args, **kwargs):
            raise exc("private failure")

        monkeypatch.setattr(env.service, "persist", broken)
        args = {"path": env.path} if action == "export_preview" else {}
        response = (await call(env, action, **args)).json()
        assert response["code"] == code and response["may_have_written"] is False
        assert "private failure" not in json.dumps(response)


@pytest.mark.parametrize("section,key", [
    (section, key)
    for section, keys in (("selection", bridge.SELECTION_KEYS),
                          ("primary", bridge.SELECTION_PHOTO_KEYS),
                          ("selected", bridge.SELECTION_PHOTO_KEYS | {"is_primary"}),
                          ("source", {"name", "kind", "path"}),
                          ("preview", bridge.PREVIEW_KEYS))
    for key in sorted(keys)
])
def test_p7b_every_schema_field_is_required_even_when_nullable(section, key):
    env = SimpleNamespace(path="/fixture.nef")
    if section == "preview":
        value = export_preview(env)
        del value[key]
        with pytest.raises(bridge.BridgeError, match="bridge_protocol_error"):
            bridge.validate_preview(value, path=env.path, max_edge=1024)
    else:
        value = live_selection(env)
        target = {"selection": value, "primary": value["primary"],
                  "selected": value["selected_photos"][0], "source": value["active_sources"][0]}
        del target[section][key]
        with pytest.raises(bridge.BridgeError, match="bridge_protocol_error"):
            bridge.validate_selection(value)


@pytest.mark.anyio
@pytest.mark.parametrize("case", [
    "truncated", "bytes", "dimensions", "max_edge", "base64", "format",
])
async def test_p7b_bridge_and_client_both_validate_actual_preview(tmp_path, monkeypatch, case):
    async with running(tmp_path, wait=1) as env:
        task, job = await claim(env, "export_preview")
        result = live_result(env, "export_preview")
        value = result["preview"]
        if case == "truncated":
            raw = base64.b64decode(value["base64"])[:-12]
            value.update(base64=base64.b64encode(raw).decode("ascii"), size_bytes=len(raw))
        elif case == "bytes":
            value["size_bytes"] += 1
        elif case == "dimensions":
            value["width"] += 1
        elif case == "max_edge":
            value["max_edge"] = 256
        elif case == "base64":
            value["base64"] += "\n"
        else:
            result["preview"] = export_preview(env, image_format="PNG")
        rejected = await finish(env, job, result)
        assert rejected.status_code == 400
        assert rejected.json() == bridge.error("bridge_protocol_error")
        payload = result | {"path": env.path, "request_id": job["request_id"]}
        original = httpx.AsyncClient
        monkeypatch.setattr(bridge.httpx, "AsyncClient", lambda **kwargs: original(
            **kwargs, transport=httpx.MockTransport(lambda req: httpx.Response(200, json=payload))))
        client = bridge.BridgeClient(env.settings)
        assert await client.call("export_preview", path=env.path) == bridge.error(
            "bridge_protocol_error")
        assert (await finish(env, job, live_result(env, "export_preview"))).json() == {"ok": True}
        assert (await task).json()["ok"] is True


@pytest.mark.anyio
@pytest.mark.parametrize("action", sorted(bridge.LIVE_READ_ACTIONS))
@pytest.mark.parametrize("success", [True, False])
async def test_p7b_client_to_bridge_roundtrip_keeps_complete_result(
    tmp_path, monkeypatch, action, success,
):
    async with running(tmp_path, level=Level.READ, roots=action == "export_preview", wait=1) as env:
        original = httpx.AsyncClient
        monkeypatch.setattr(bridge.httpx, "AsyncClient", lambda **kwargs: original(
            **kwargs, transport=httpx.ASGITransport(app=env.app)))
        args = {"path": env.path} if action == "export_preview" else {}
        await poll(env)
        task = asyncio.create_task(bridge.BridgeClient(
            SimpleNamespace(bridge_port=PORT)).call(action, **args))
        queued = await wait_enqueued(env, task)
        job = (await poll(env)).json()["job"]
        assert job["request_id"] == queued["request_id"]
        result = live_result(env, action) if success else bridge.error("export_cleanup_failed")
        assert (await finish(env, job, result)).json() == {"ok": True}
        assert await task == result | {"request_id": job["request_id"], **args}
        assert env.service.store.load() == {}
        assert env.service.cache is None and env.service.cache_request_id is None


@pytest.mark.anyio
async def test_p7b_export_rechecks_path_before_claim_and_receipt(tmp_path):
    async with running(tmp_path, wait=1) as env:
        await poll(env)
        task = asyncio.create_task(call(env, "export_preview", path=env.path))
        await wait_enqueued(env, task)
        Path(env.path).unlink()
        assert (await poll(env)).json() == bridge.error("invalid_path")
        Path(env.path).touch()
        job = (await poll(env)).json()["job"]
        result = live_result(env, "export_preview")
        Path(env.path).unlink()
        assert (await finish(env, job, result)).json() == bridge.error("invalid_path")
        assert (await finish(env, job, bridge.error("file_unavailable"))).json() == {"ok": True}
        assert (await task).json()["may_have_written"] is False


@pytest.mark.anyio
@pytest.mark.parametrize("action", sorted(bridge.LIVE_READ_ACTIONS))
@pytest.mark.parametrize("outcome", ["success", "failure", "expired", "unknown"])
async def test_p7b_ephemeral_never_pollutes_workbench_journal(
    tmp_path, monkeypatch, action, outcome,
):
    from test_workbench import request as work_request
    from test_workbench import start

    from palantir_mcp import workbench

    monkeypatch.setattr(bridge, "PREVIEW_CLAIM_WAIT", .03)
    async with running(tmp_path, wait=.03) as env:
        await start(env)
        durable = copy.deepcopy(env.service.jobs)
        identities = {rid: id(job) for rid, job in env.service.jobs.items()}
        files = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
        revision = env.service.journal_revision
        cached = env.service.cache

        async def check_journal():
            assert workbench.load(env.service).jobs == durable
            ledger, projection = await workbench.load_async(env.service)
            assert ledger.jobs == durable and projection is None
            assert env.service.jobs == durable
            assert {rid: id(job) for rid, job in env.service.jobs.items()} == identities
            assert env.service.journal_revision == revision and not env.service.failed
            assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == files
            assert (await work_request(env, "get"))["ok"] is True

        args = {"path": env.path} if action == "export_preview" else {}
        if outcome == "expired":
            reply = (await call(env, action, **args)).json()
            assert reply["code"] == "expired"
        else:
            task, job = await claim(env, action)
            await check_journal()  # Even a currently active read must not poison load_async().
            if outcome == "unknown":
                assert (await task).json()["code"] == "unknown_outcome"
            else:
                result = live_result(env, action) if outcome == "success" else bridge.error(
                    "export_failed")
                assert (await finish(env, job, result)).json() == {"ok": True}
                assert (await task).json()["ok"] is (outcome == "success")
        await check_journal()
        assert env.service.cache is cached
        assert env.service.ephemeral_jobs and not env.service.observed
        assert not (env.service.ephemeral_jobs.keys() & env.service.jobs.keys())


@pytest.mark.anyio
@pytest.mark.parametrize("action", sorted(bridge.LIVE_READ_ACTIONS))
async def test_p7b_ephemeral_capacity_independent_of_durable_jobs(tmp_path, monkeypatch, action):
    async with running(tmp_path, wait=1) as env:
        before = await seed(env)
        durable = copy.deepcopy(env.service.jobs)
        original_admit = env.service.store.admit

        def no_disk_admission():
            pytest.fail("read-only job used durable capacity/admission")

        monkeypatch.setattr(env.service.store, "admit", no_disk_admission)
        monkeypatch.setattr(bridge, "MAX_JOBS", len(durable))
        assert bridge.MAX_EPHEMERAL_JOBS == 32 and bridge.EPHEMERAL_TTL == 60
        for _ in range(bridge.MAX_EPHEMERAL_JOBS + 2):
            task, job = await claim(env, action)
            assert (await finish(env, job, live_result(env, action))).json() == {"ok": True}
            assert (await task).json()["ok"] is True
            assert len(env.service.ephemeral_jobs) <= bridge.MAX_EPHEMERAL_JOBS
        assert env.service.jobs == durable
        assert env.service.cache[0] == before
        monkeypatch.setattr(env.service.store, "admit", original_admit)
        monkeypatch.setattr(bridge, "MAX_JOBS", len(durable) + 1)
        task, job = await claim(env, "apply", **(apply_args(env) | {"params": {"Exposure2012": 0}}))
        assert (await finish(env, job, {"ok": True, "code": "ok", "changed": False,
                                      "snapshot": before})).json() == {"ok": True}
        assert (await task).json()["changed"] is False
        assert len(env.service.jobs) == len(durable) + 1


@pytest.mark.anyio
@pytest.mark.parametrize("action", sorted(bridge.LIVE_READ_ACTIONS))
async def test_p7b_ephemeral_ttl_duplicate_ack_never_renews_and_unknown_is_pinned(tmp_path, action):
    timer = Clock()
    async with running(tmp_path, clock=timer, wait=1) as env:
        task, job = await claim(env, action)
        result = live_result(env, action)
        assert (await finish(env, job, result)).json() == {"ok": True}
        await task
        internal = env.service.lookup_job(job["request_id"])
        expires = internal["ephemeral_expires"]
        assert expires == 160
        timer.now = 159.999
        assert (await finish(env, job, result)).json() == {"ok": True}
        assert internal["ephemeral_expires"] == expires
        timer.now = 160
        assert env.service.lookup_job(job["request_id"]) is None
        assert not env.service.ephemeral_jobs
        assert (await finish(env, job, result)).json()["code"] == "session_mismatch"
        assert not env.service.failed and not env.service.observed
        task, job = await claim(env, action)
        env.service.transition(env.service.lookup_job(job["request_id"]), "unknown")
        assert (await task).json()["code"] == "unknown_outcome"
        timer.now += bridge.EPHEMERAL_TTL + 1
        env.service.tick_ephemeral()
        assert env.service.lookup_job(job["request_id"])["state"] == "unknown"
        assert (await poll(env)).json()["job"] is False  # Active uncertain read never redispatched.
        assert (await finish(env, job, live_result(env, action))).json() == {"ok": True}
        assert env.service.active is None
        timer.now += bridge.EPHEMERAL_TTL
        env.service.tick_ephemeral()
        assert env.service.ephemeral_jobs == {}


class RetainedPreview(dict):
    """A weakref-able result container to prove no hidden service reference retains base64."""


@pytest.mark.anyio
@pytest.mark.parametrize("eviction", ["capacity", "ttl", "timer", "close"])
async def test_p7b_ephemeral_reclaims_full_base64_and_hidden_references(
    tmp_path, monkeypatch, eviction,
):
    timer = Clock()
    if eviction == "timer":
        monkeypatch.setattr(bridge, "EPHEMERAL_TTL", .03)
    async with running(tmp_path, clock=monotonic if eviction == "timer" else timer) as env:
        task, job = await claim(env, "export_preview")
        result = live_result(env, "export_preview")
        raw = base64.b64decode(result["preview"]["base64"])
        raw += b"\x00" * (bridge.MAX_PREVIEW_BYTES - len(raw))
        result["preview"].update(base64=base64.b64encode(raw).decode("ascii"), size_bytes=len(raw))
        assert env.service.result(envelope(job, result=result)) == {"ok": True}
        assert (await task).json()["preview"]["base64"] == result["preview"]["base64"]
        # Tag the already-validated cached response; never relax exact wire dict types.
        tracked = RetainedPreview(result)
        env.service.ephemeral_jobs[job["request_id"]]["response"] = tracked
        retained = weakref.ref(tracked)
        del tracked, result, task, raw
        gc.collect()
        assert retained() is not None
        assert env.service.jobs == {} and env.service.observed == {} and env.service.events == {}
        if eviction == "capacity":
            for _ in range(bridge.MAX_EPHEMERAL_JOBS):
                task, newer = await claim(env, "export_preview")
                assert (await finish(env, newer, live_result(env, "export_preview"))).json() == {
                    "ok": True}
                assert (await task).json()["ok"] is True
                assert len(env.service.ephemeral_jobs) <= bridge.MAX_EPHEMERAL_JOBS
            assert job["request_id"] not in env.service.ephemeral_jobs
            total = sum(len(j["response"]["preview"]["base64"])
                        for j in env.service.ephemeral_jobs.values())
            assert total <= bridge.MAX_EPHEMERAL_JOBS * 4 * ((bridge.MAX_PREVIEW_BYTES + 2) // 3)
        elif eviction == "ttl":
            timer.now += bridge.EPHEMERAL_TTL
            env.service.tick_ephemeral()
        elif eviction == "timer":
            # No new request or tick: the timer itself must release an idle receipt.
            deadline = monotonic() + 1
            while job["request_id"] in env.service.ephemeral_jobs and monotonic() < deadline:
                await asyncio.sleep(.01)
            assert job["request_id"] not in env.service.ephemeral_jobs
        if eviction != "close":
            gc.collect()
            assert retained() is None
    gc.collect()
    assert retained() is None and env.service.ephemeral_jobs == {}
    assert env.service._ephemeral_timer is None


@pytest.mark.anyio
@pytest.mark.parametrize("action", sorted(bridge.LIVE_READ_ACTIONS))
async def test_p7b_ephemeral_waiter_pin_prevents_eviction_and_lost_ack(
    tmp_path, monkeypatch, action,
):
    timer = Clock()
    monkeypatch.setattr(bridge, "MAX_EPHEMERAL_JOBS", 1)
    async with running(tmp_path, clock=timer, wait=1) as env:
        await poll(env)
        entered, release = asyncio.Event(), asyncio.Event()

        async def blocked_disconnect():
            entered.set()
            await release.wait()
            return False

        args = {"path": env.path} if action == "export_preview" else {}
        task = asyncio.create_task(env.service.call(
            {"action": action, **args}, SimpleNamespace(is_disconnected=blocked_disconnect)))
        await asyncio.wait_for(entered.wait(), 1)
        job = (await poll(env)).json()["job"]
        result = live_result(env, action)
        assert env.service.result(envelope(job, result=result)) == {"ok": True}
        assert not task.done()
        timer.now += bridge.EPHEMERAL_TTL + 1
        env.service.tick_ephemeral()
        assert job["request_id"] in env.service.ephemeral_jobs  # Completed but not delivered.
        assert env.service.result(envelope(job, result=result)) == {"ok": True}
        refused = (await call(env, action, **args)).json()
        assert refused == bridge.error("queue_capacity")
        assert len(env.service.ephemeral_jobs) == 1 and not env.service.failed
        release.set()
        reply = await asyncio.wait_for(task, 1)
        assert reply == result | {"request_id": job["request_id"], **args}
        assert not env.service.ephemeral_jobs and not env.service.events
        task, job = await claim(env, action)
        assert (await finish(env, job, live_result(env, action))).json() == {"ok": True}
        assert (await task).json()["ok"] is True


@pytest.mark.anyio
@pytest.mark.parametrize("action", sorted(bridge.LIVE_READ_ACTIONS))
@pytest.mark.parametrize("phase", ["queued", "claimed"])
async def test_p7b_ephemeral_cancel_takeover_and_close_release_cleanly(tmp_path, action, phase):
    from palantir_mcp import workbench

    timer = Clock()
    async with running(tmp_path, clock=timer, wait=1) as env:
        if phase == "claimed":
            task, job = await claim(env, action)
        else:
            args = {"path": env.path} if action == "export_preview" else {}
            task = asyncio.create_task(call(env, action, **args))
            job = await wait_enqueued(env, task)
        await cancel_and_await(task)
        expected = "unknown" if phase == "claimed" else "expired"
        assert env.service.lookup_job(job["request_id"])["state"] == expected
        assert workbench.load(env.service).jobs == {} and not env.service.failed
        timer.now += bridge.EPHEMERAL_TTL + 1
        assert (await poll(env, "replacement-generation", ready=False)).json()["job"] is False
        assert env.service.active is None and env.service.ephemeral_jobs == {}
    assert env.service._ephemeral_timer is None


@pytest.mark.anyio
@pytest.mark.parametrize("level", list(Level))
async def test_p7b_export_requires_explicit_root_without_write_gate(tmp_path, monkeypatch, level):
    async with running(tmp_path, level=level, roots=False) as env:
        def no_io(*args, **kwargs):
            pytest.fail("rootless export reached filesystem/write gate")

        with monkeypatch.context() as patch:
            patch.setattr(env.service, "gate", no_io)
            patch.setattr(env.service, "photo", no_io)
            patch.setattr(bridge.os, "open", no_io)
            patch.setattr(bridge.os, "stat", no_io)
            response = await call(env, "export_preview", path=env.path)
        assert response.status_code == 403 and response.json() == bridge.error("root_required")
        assert env.service.jobs == {} and env.service.ephemeral_jobs == {}
        task, job = await claim(env, "live_selection")
        assert (await finish(env, job, live_result(env, "live_selection"))).json() == {"ok": True}
        assert (await task).json()["ok"] is True  # No new root restriction on selection.


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["outside", "prefix-sibling", "traversal"])
async def test_p7b_export_lexical_rejection_precedes_all_filesystem_access(
    tmp_path, monkeypatch, case,
):
    async with running(tmp_path, level=Level.READ) as env:
        path = {"outside": str(tmp_path / "elsewhere.nef"),
                "prefix-sibling": str(tmp_path / "photos-other" / "a.nef"),
                "traversal": str(Path(env.path).parent / ".." / "elsewhere.nef")}[case]

        def no_io(*args, **kwargs):
            pytest.fail("lexically forbidden export reached filesystem")

        with monkeypatch.context() as patch:
            patch.setattr(bridge.os, "open", no_io)
            patch.setattr(bridge.os, "stat", no_io)
            patch.setattr(Path, "resolve", no_io)
            with pytest.raises(bridge.Failure, match="invalid_path"):
                env.service.export_photo(path)
        assert not env.service.failed


@pytest.mark.anyio
@pytest.mark.parametrize("location", ["ancestor", "root", "intermediate", "leaf"])
async def test_p7b_export_no_follow_walk_never_stats_symlink_target(
    tmp_path, monkeypatch, location,
):
    root = tmp_path / "scope" / "root"
    root.mkdir(parents=True)
    nested = root / "nested"
    nested.mkdir()
    path = nested / "a.NEF"
    path.touch()
    async with running(tmp_path, level=Level.READ, allow_roots=(root,)) as env:
        # Replace only after startup normalization, including ancestors of the allow-root.
        link = {"ancestor": root.parent, "root": root,
                "intermediate": nested, "leaf": path}[location]
        moved = tmp_path / "moved-target"
        link.rename(moved)
        link.symlink_to(moved)
        original_open, original_stat = bridge.os.open, bridge.os.stat
        opened, stated = [], []

        def checked_open(name, flags, *args, **kwargs):
            opened.append(os.fspath(name))
            assert flags & os.O_NOFOLLOW and flags & os.O_DIRECTORY
            if len(opened) > 1:
                assert kwargs.get("dir_fd") is not None and "/" not in os.fspath(name)
            return original_open(name, flags, *args, **kwargs)

        def checked_stat(name, *args, **kwargs):
            stated.append(os.fspath(name))
            assert location == "leaf", "a parent symlink must fail before any leaf stat"
            assert kwargs.get("dir_fd") is not None and kwargs.get("follow_symlinks") is False
            return original_stat(name, *args, **kwargs)

        def no_resolve(*args, **kwargs):
            pytest.fail("export followed path via resolve")

        with monkeypatch.context() as patch:
            patch.setattr(bridge.os, "open", checked_open)
            patch.setattr(bridge.os, "stat", checked_stat)
            patch.setattr(Path, "resolve", no_resolve)
            with pytest.raises(bridge.Failure, match="invalid_path"):
                env.service.export_photo(str(path))
        assert stated == ([path.name] if location == "leaf" else [])
        assert opened[-1] == (nested.name if location == "leaf" else link.name)
        assert not env.service.ephemeral_jobs and not env.service.failed
        link.unlink()
        moved.rename(link)


@pytest.mark.anyio
@pytest.mark.parametrize("phase", ["claim", "result", "query"])
async def test_p7b_export_rechecks_intermediate_symlink_on_every_boundary(tmp_path, phase):
    async with running(tmp_path, level=Level.READ, wait=1) as env:
        root = Path(env.path).parent
        nested = root / "nested"
        nested.mkdir()
        original = Path(env.path)
        path = nested / original.name
        original.rename(path)
        env.path = str(path)
        if phase == "claim":
            await poll(env)
            task = asyncio.create_task(call(env, "export_preview", path=env.path))
            internal = await wait_enqueued(env, task)
        else:
            task, job = await claim(env, "export_preview")
            internal = env.service.lookup_job(job["request_id"])
            if phase == "query":
                assert (await finish(env, job, live_result(env, "export_preview"))).json() == {
                    "ok": True}
                assert (await task).json()["ok"] is True
        moved = root / "renamed"
        nested.rename(moved)
        nested.symlink_to(moved)
        if phase == "claim":
            response = await poll(env)
        elif phase == "result":
            response = await finish(env, job, live_result(env, "export_preview"))
        else:
            response = await call(env, "result", path=env.path, request_id=job["request_id"])
        assert response.json()["code"] == "invalid_path"
        assert not env.service.failed and env.service.jobs == {}
        nested.unlink()
        moved.rename(nested)
        if phase == "claim":
            job = (await poll(env)).json()["job"]
            assert job["request_id"] == internal["request_id"]
        if phase != "query":
            assert (await finish(env, job, live_result(env, "export_preview"))).json() == {
                "ok": True}
            assert (await task).json()["ok"] is True


@pytest.mark.anyio
@pytest.mark.parametrize("action", sorted(bridge.LIVE_READ_ACTIONS))
async def test_p7b_ephemeral_active_close_preserves_waiter_without_reinsertion(tmp_path, action):
    entered, release = asyncio.Event(), asyncio.Event()

    async def paused_disconnect():
        entered.set()
        await release.wait()
        return False

    async with running(tmp_path, wait=1) as env:
        await poll(env)
        args = {"path": env.path} if action == "export_preview" else {}
        task = asyncio.create_task(env.service.call(
            {"action": action, **args}, SimpleNamespace(is_disconnected=paused_disconnect)))
        await asyncio.wait_for(entered.wait(), 1)
        job = (await poll(env)).json()["job"]
        assert env.service.lookup_job(job["request_id"])["state"] == "claimed"
    assert env.service.active is None and env.service.ephemeral_jobs == {}
    release.set()
    reply = await asyncio.wait_for(task, 1)
    assert reply == bridge.error("unknown_outcome", request_id=job["request_id"], **args)
    assert env.service.jobs == {} and env.service.ephemeral_jobs == {}
    assert env.service.events == {} and env.service._ephemeral_timer is None


@pytest.mark.anyio
@pytest.mark.parametrize("action", sorted(bridge.LIVE_READ_ACTIONS))
async def test_p7b_ephemeral_claim_delivery_disconnect_uses_controlled_lookup(
    tmp_path, monkeypatch, action,
):
    async with running(tmp_path, wait=1) as env:
        await poll(env)
        args = {"path": env.path} if action == "export_preview" else {}
        task = asyncio.create_task(call(env, action, **args))
        queued = await wait_enqueued(env, task)

        async def disconnected(self, scope, receive, send):
            raise OSError("read claim delivery disconnected")

        with monkeypatch.context() as patch:
            patch.setattr(bridge.JSONResponse, "__call__", disconnected)
            with pytest.raises(OSError):
                await poll(env)
        internal = env.service.lookup_job(queued["request_id"])
        assert internal["state"] == "unknown" and internal["claimed"] is True
        assert (await task).json()["code"] == "unknown_outcome"
        assert (await poll(env)).json()["job"] is False
        assert env.service.jobs == {} and not env.service.failed
        assert (await finish(env, internal, live_result(env, action))).json() == {"ok": True}
        assert env.service.active is None


@pytest.mark.anyio
@pytest.mark.parametrize("action", sorted(bridge.LIVE_READ_ACTIONS))
async def test_p7b_ephemeral_ids_cannot_be_reused_for_durable_jobs(tmp_path, action):
    from test_workbench import body as work_body

    async with running(tmp_path, wait=1) as env:
        await seed(env)
        durable = copy.deepcopy(env.service.jobs)
        task, job = await claim(env, action)
        assert (await finish(env, job, live_result(env, action))).json() == {"ok": True}
        await task
        cached = env.service.cache
        for request in ({"action": "apply", **apply_args(env, job["request_id"])},
                        work_body("start", env.path, request_id=job["request_id"])):
            response = await env.client.post("/bridge/call", headers=MCP, json=request)
            assert response.status_code == 409
            assert response.json()["code"] == "request_id_conflict"
        assert env.service.jobs == durable and env.service.cache is cached
        assert job["request_id"] in env.service.ephemeral_jobs
        assert env.service.active is None and not env.service.failed


@pytest.mark.anyio
@pytest.mark.parametrize("action", sorted(bridge.LIVE_READ_ACTIONS))
async def test_p7b_ephemeral_overlap_does_not_invalidate_inflight_journal_read(
    tmp_path, monkeypatch, action,
):
    from palantir_mcp import workbench

    async with running(tmp_path, wait=1) as env:
        await seed(env)
        expected = copy.deepcopy(env.service.jobs)
        entered, release = asyncio.Event(), asyncio.Event()
        original = workbench._read_outcome

        async def paused(store, ids, archive_body):
            entered.set()
            await release.wait()
            return await original(store, ids, archive_body)

        monkeypatch.setattr(workbench, "_read_outcome", paused)
        read = asyncio.create_task(workbench.load_async(env.service))
        await asyncio.wait_for(entered.wait(), 1)
        try:
            task, job = await claim(env, action)
            assert (await finish(env, job, live_result(env, action))).json() == {"ok": True}
            assert (await task).json()["ok"] is True
        finally:
            release.set()
        ledger, projection = await asyncio.wait_for(read, 1)
        assert ledger.jobs == expected and projection is None
        assert env.service.jobs == expected and not env.service.failed


@pytest.mark.anyio
async def test_p7b_export_path_walk_closes_every_descriptor_on_failure(tmp_path, monkeypatch):
    async with running(tmp_path, level=Level.READ) as env:
        original_open, original_close = bridge.os.open, bridge.os.close
        outstanding = set()

        def tracked_open(*args, **kwargs):
            fd = original_open(*args, **kwargs)
            outstanding.add(fd)
            return fd

        def tracked_close(fd):
            outstanding.remove(fd)
            return original_close(fd)

        def failed_stat(*args, **kwargs):
            raise OSError("leaf was removed")

        with monkeypatch.context() as patch:
            patch.setattr(bridge.os, "open", tracked_open)
            patch.setattr(bridge.os, "close", tracked_close)
            patch.setattr(bridge.os, "stat", failed_stat)
            with pytest.raises(bridge.Failure, match="invalid_path"):
                env.service.export_photo(env.path)
        assert outstanding == set()


P8_MODES = {"ConvertToGrayscale": False, "LensProfileEnable": 0,
            "AutoLateralCA": 1, "CameraProfile": "Adobe Color"}
P8_TARGETS = {"IncrementalTemperature": 20, "IncrementalTint": -10,
              "ConvertToGrayscale": True, "LensProfileEnable": 1,
              "AutoLateralCA": 0, "CameraProfile": '相机 A&B <C> "D"'}
P8_BAD_TARGETS = [
    *[(name, value) for name in bridge.RELATIVE_WB_NAMES
      for value in (True, False, 1.0, 0.5, "1", None, [], {}, -101, 101,
                    float("inf"), float("nan"), 10**400)],
    *[("ConvertToGrayscale", value) for value in (0, 1, 0.0, "True", "false", None, [])],
    *[(name, value) for name in ("LensProfileEnable", "AutoLateralCA")
      for value in (True, False, 1.0, 0.0, "0", "1", -1, 2, None, [])],
    *[("CameraProfile", value) for value in (True, 1, None, [], {}, "", "x" * 201,
                                          " x", "x ", "\u00a0x", "x\u3000", "x\n", "a\tb",
                                          "a\x00b", "a\x1fb", "a\x7fb")],
]


def p8_snapshot(env, *, relative=True):
    before = curve_snapshot(env, curve_name="Custom")
    before["settings"].update(P8_MODES)
    if relative:
        before["settings"].pop("Temperature")
        before["settings"].pop("Tint")
        before["settings"].update(IncrementalTemperature=0, IncrementalTint=-0.25)
    before["params"] = current_params(before["settings"])
    return before


@pytest.mark.anyio
@pytest.mark.parametrize("legacy", [False, True])
async def test_p21_bridge_profile_observation_receipt_restart_is_readonly(tmp_path, legacy):
    async with running(tmp_path) as env:
        before = p8_snapshot(env)
        before["settings"]["Look"] = {"Name": "Vendor Look", "Amount": 1, "Id": "vendor"}
        if not legacy:
            before["profile_observations"] = profile_observations(before["settings"])
        task, job = await claim(env)
        receipt_id = job["request_id"]
        valid = {"ok": True, "code": "ok", "snapshot": before}
        if not legacy:
            bad = copy.deepcopy(valid)
            bad["snapshot"]["profile_observations"]["Look"]["value"]["Amount"] = True
            assert (await finish(env, job, bad)).json()["code"] == "snapshot_invalid"
            bad = copy.deepcopy(valid)
            bad["snapshot"]["profile_observations"]["write_allowed"] = True
            assert (await finish(env, job, bad)).json()["code"] == "snapshot_invalid"
        assert (await finish(env, job, valid)).json() == {"ok": True}
        reply = (await task).json()
        assert reply["snapshot"] == before and "Look" not in before["params"]
        stored = (env.service.store.jobs / filename(receipt_id)).read_bytes()
    async with running(tmp_path) as env:
        assert (await call(env, "result", path=env.path, request_id=receipt_id)).json() == reply
        assert (env.service.store.jobs / filename(receipt_id)).read_bytes() == stored
        assert (await poll(env)).json()["job"] is False


async def seed_p8(env, before=None):
    before = before if before is not None else p8_snapshot(env)
    task, job = await claim(env)
    ack = await finish(env, job, {"ok": True, "code": "ok", "snapshot": before})
    assert ack.json() == {"ok": True}, ack.text
    assert (await task).json()["snapshot"] == before
    return before


def p8_success(job, before, backup, changes):
    after = copy.deepcopy(before)
    after.update(photo_id="p8-copy", is_virtual_copy=True, expected_token="p8-after")
    after["settings"].update(changes)
    after["params"] = current_params(after["settings"])
    return {"ok": True, "code": "ok", "changed": True, "snapshot": after,
            "source": job["target"], "backup_path": backup, "sdk_verified": True,
            "history_verified": False, "preview_verified": False}


@pytest.mark.parametrize("name,value", P8_BAD_TARGETS)
def test_p8_prepared_fields_rejects_bad_types_without_coercion(name, value):
    before = p8_snapshot(SimpleNamespace(path="/fixture.jpg"))
    original = copy.deepcopy(before)
    with pytest.raises(ValueError):
        bridge.prepared_fields({"Exposure2012": 1, name: value}, before["settings"])
    assert before == original


@pytest.mark.parametrize("name", bridge.RELATIVE_WB_NAMES)
@pytest.mark.parametrize("target", [-100, 0, 100])
def test_p8_prepared_fields_relative_pins_fractional_companion(name, target):
    before = p8_snapshot(SimpleNamespace(path="/fixture.jpg"))
    raw = before["settings"]
    raw[name] = 0.5
    other = next(key for key in bridge.RELATIVE_WB_NAMES if key != name)
    raw[other] = -0.25
    assert bridge.prepared_fields({name: target}, raw) == {
        name: target, other: -0.25, "WhiteBalance": "Custom"}
    assert bridge.SDK_NAMES[name] == name


@pytest.mark.parametrize("name", bridge.RELATIVE_WB_NAMES)
@pytest.mark.parametrize("delta,changed", [(0, False), (0.0000005, False), (0.000002, True)])
def test_p8_prepared_fields_relative_sdk_noop_tolerance(name, delta, changed):
    raw = p8_snapshot(SimpleNamespace(path="/fixture.jpg"))["settings"]
    raw[name] = 10 + delta
    fields = bridge.prepared_fields({name: 10, "CameraProfile": "Adobe Neutral"}, raw)
    assert fields["CameraProfile"] == "Adobe Neutral"
    assert ("WhiteBalance" in fields) is changed
    assert (name in fields) is changed
    assert raw["WhiteBalance"] == "As Shot"


@pytest.mark.parametrize("name", bridge.RELATIVE_WB_NAMES)
@pytest.mark.parametrize("bad", [None, True, "0", float("nan"), -101, 101])
def test_p8_relative_pair_must_be_finite_and_readable(name, bad):
    raw = p8_snapshot(SimpleNamespace(path="/fixture.jpg"))["settings"]
    raw[name] = bad
    if type(bad) is str:
        # XMP projection can decode lexemes; the SDK snapshot boundary must not.
        assert not bridge.snapshot_params(current_params(raw), raw)
    else:
        assert not set(bridge.RELATIVE_WB_NAMES) & current_params(raw).keys()
    with pytest.raises(ValueError):
        bridge.prepared_fields({"IncrementalTemperature": 20}, raw)
    raw.pop(name)
    assert not set(bridge.RELATIVE_WB_NAMES) & current_params(raw).keys()


@pytest.mark.parametrize("absolute", ["Temp", "Tint"])
@pytest.mark.parametrize("relative", bridge.RELATIVE_WB_NAMES)
def test_p8_mixed_wb_plan_and_snapshot_fail_closed_even_for_noops(absolute, relative):
    before = p8_snapshot(SimpleNamespace(path="/fixture.jpg"))
    raw = before["settings"]
    with pytest.raises(ValueError):
        bridge.prepared_fields({absolute: 5500 if absolute == "Temp" else 0, relative: 0}, raw)
    raw.update(Temperature=5500, Tint=0)
    projected = current_params(raw)
    assert not {"Temp", "Tint", *bridge.RELATIVE_WB_NAMES} & projected.keys()
    assert bridge.snapshot_params(projected, raw)
    for target in ({absolute: 5500 if absolute == "Temp" else 0}, {relative: 0}):
        with pytest.raises(ValueError):
            bridge.prepared_fields(target, raw)
    for key in ("Temperature", "Tint"):
        only_invalid_absolute = {k: v for k, v in before["settings"].items()
                                 if k not in {"Temperature", "Tint"}}
        only_invalid_absolute[key] = None
        assert not set(bridge.RELATIVE_WB_NAMES) & current_params(only_invalid_absolute).keys()


@pytest.mark.parametrize("name,value", list(P8_TARGETS.items()))
def test_p8_snapshot_projection_preserves_native_types_and_requires_all_readable_items(name, value):
    before = p8_snapshot(SimpleNamespace(path="/fixture.jpg"))
    before["settings"][name] = value
    before["params"] = current_params(before["settings"])
    assert bridge.snapshot_params(before["params"], before["settings"])
    assert type(before["params"][name]) is type(value)
    assert not bridge.snapshot_params({k: v for k, v in before["params"].items() if k != name},
                                      before["settings"])
    for bad in (str(value), not bool(value), float(value) if type(value) is int else 1):
        if type(bad) is type(value) and bad == value:
            continue
        corrupt = copy.deepcopy(before)
        corrupt["params"][name] = bad
        numeric_equivalent = name in bridge.RELATIVE_WB_NAMES and type(bad) is float
        assert bridge.snapshot_params(corrupt["params"], corrupt["settings"]) is numeric_equivalent
        corrupt["settings"][name] = bad
        assert bridge.snapshot_params(corrupt["params"], corrupt["settings"]) is (
            bridge.current_value_valid(name, bad))


@pytest.mark.parametrize("name", list(P8_MODES))
def test_p8_sdk_mode_comparison_is_strict_type_and_value(name):
    expected = P8_TARGETS[name]
    assert bridge.sdk_value_equal(name, expected, expected)
    for bad in (None, [], {}, str(expected), 1, 1.0, True, False, "0", "1", "True"):
        if type(bad) is type(expected) and bad == expected:
            continue
        assert not bridge.sdk_value_equal(name, expected, bad)


@pytest.mark.parametrize("name", bridge.RELATIVE_WB_NAMES)
def test_p8_relative_readback_accepts_only_finite_numbers_within_tolerance(name):
    assert bridge.sdk_value_equal(name, 20, 20.0)
    assert bridge.sdk_value_equal(name, 20, 20.0000005)
    for bad in (20.000002, "20", True, False, None, [], {}, float("inf"), float("nan")):
        assert not bridge.sdk_value_equal(name, 20, bad)


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["apply", "work_apply"])
async def test_p8_full_plan_prepare_evidence_readback_and_durable_replay(tmp_path, action):
    params = P8_TARGETS | {"Exposure2012": 1, "ToneCurvePV2012": [0, 0, 128, 140, 255, 255]}
    changes = params | {"WhiteBalance": "Custom", CURVE_NAME: "Custom"}
    async with running(tmp_path, wait=2) as env:
        before = await seed_p8(env)
        args = apply_args(env, "p8-all") | {"params": params, "confirmed": True}
        if action == "work_apply":
            args["workflow"] = {"mode": "version", "session_id": "p8",
                                "candidate_id": "a", "version": 1}
        task, job = await claim(env, action, **args)
        assert job["params"] == params and "confirmed" not in job
        assert env.service.jobs[job["request_id"]]["changes"] == changes
        backup = (await prepare(env, job, before)).json()["backup_path"]
        assert json.loads(Path(backup).read_text()) == before
        result = p8_success(job, before, backup, changes)
        if action == "work_apply":
            after = result["snapshot"]
            after["copy_name"] = bridge.work_name(args["workflow"])
            expected_targets = [("applyDevelopSettings", CURVE_NAME),
                                ("applyDevelopSettings", "ToneCurvePV2012"),
                                ("setValue", "Exposure2012"),
                                *[("setValue", key) for key in P8_TARGETS],
                                ("setRawMetadata", "copyName")]
            result["evidence"] = {"master": bridge.target_of(before) | {
                "before": before["settings"], "after": before["settings"]},
                "write_targets": [{"photo_id": after["photo_id"], "is_virtual_copy": True,
                                   "operation": operation, "key": key}
                                  for operation, key in expected_targets]}
            for case in ("missing", "duplicate", "order", "api"):
                bad = copy.deepcopy(result)
                targets = bad["evidence"]["write_targets"]
                if case == "missing":
                    targets.pop(3)
                elif case == "duplicate":
                    targets[4] = targets[3]
                elif case == "order":
                    targets[3], targets[4] = targets[4], targets[3]
                else:
                    targets[3]["operation"] = "applyDevelopSettings"
                assert (await finish(env, job, bad)).json()["code"] == "invalid_result"
        assert (await finish(env, job, result)).json() == {"ok": True}
        reply = (await task).json()
        assert reply["changed"] is True and reply["sdk_verified"] is True
        assert reply["snapshot"]["params"] == current_params(before["settings"] | changes)
        record = audit_records(tmp_path)[-1]
        assert record["params"]["after"] == params
        assert type(record["params"]["after"]["ConvertToGrayscale"]) is bool
        stored = (env.service.store.jobs / filename("p8-all")).read_bytes()
        assert (await call(env, action, **args)).json() == reply
        assert (await finish(env, job, result)).json() == {"ok": True}
        assert (await poll(env)).json()["job"] is False
    async with running(tmp_path) as env:
        assert (await call(env, "result", path=env.path, request_id="p8-all")).json() == reply
        assert (env.service.store.jobs / filename("p8-all")).read_bytes() == stored
        assert (await poll(env)).json()["job"] is False


@pytest.mark.anyio
@pytest.mark.parametrize("name", list(P8_TARGETS))
async def test_p8_apply_readback_rejects_missing_wrong_or_coerced_values_before_ack(tmp_path, name):
    async with running(tmp_path, wait=2) as env:
        before = await seed_p8(env)
        params = {name: P8_TARGETS[name]}
        changes = dict(params)
        if name in bridge.RELATIVE_WB_NAMES:
            other = next(key for key in bridge.RELATIVE_WB_NAMES if key != name)
            changes.update({other: before["params"][other], "WhiteBalance": "Custom"})
        task, job = await claim(env, "apply", **(apply_args(env) | {"params": params}))
        assert env.service.jobs[job["request_id"]]["changes"] == changes
        backup = (await prepare(env, job, before)).json()["backup_path"]
        result = p8_success(job, before, backup, changes)
        stored = (env.service.store.jobs / filename(job["request_id"])).read_bytes()
        for bad_value in (None, True, False, "1", "True", 1.0, before["params"][name]):
            if type(bad_value) is type(params[name]) and bad_value == params[name]:
                continue
            bad = copy.deepcopy(result)
            bad["snapshot"]["settings"][name] = bad_value
            bad["snapshot"]["params"] = current_params(bad["snapshot"]["settings"])
            ack = await finish(env, job, bad)
            assert ack.status_code in (400, 409), ack.text
            assert (env.service.store.jobs / filename(job["request_id"])).read_bytes() == stored
        missing = copy.deepcopy(result)
        missing["snapshot"]["settings"].pop(name)
        missing["snapshot"]["params"] = current_params(missing["snapshot"]["settings"])
        assert (await finish(env, job, missing)).status_code == 409
        if name in bridge.RELATIVE_WB_NAMES:
            for field, value in ((other, 42), ("WhiteBalance", "As Shot"),
                                 (name, params[name] + 2e-6)):
                bad = copy.deepcopy(result)
                bad["snapshot"]["settings"][field] = value
                bad["snapshot"]["params"] = current_params(bad["snapshot"]["settings"])
                assert (await finish(env, job, bad)).json()["code"] == "readback_mismatch"
            result["snapshot"]["settings"][name] += 0.0000005
            result["snapshot"]["params"] = current_params(result["snapshot"]["settings"])
        assert (await finish(env, job, result)).json() == {"ok": True}
        assert (await task).json()["changed"] is True


@pytest.mark.anyio
@pytest.mark.parametrize("delta", [0, 0.0000005])
async def test_p8_noop_keeps_as_shot_without_prepare_or_backup(tmp_path, delta):
    async with running(tmp_path) as env:
        before = p8_snapshot(env)
        before["settings"].update(IncrementalTemperature=10 + delta, IncrementalTint=0)
        before["params"] = current_params(before["settings"])
        await seed_p8(env, before)
        params = P8_MODES | {"IncrementalTemperature": 10, "IncrementalTint": 0}
        task, job = await claim(env, "apply", **(apply_args(env) | {"params": params}))
        assert env.service.jobs[job["request_id"]]["changes"] == {}
        result = {"ok": True, "code": "ok", "changed": False,
                  "snapshot": before | {"expected_token": "p8-noop"}}
        assert (await finish(env, job, result)).json() == {"ok": True}
        assert (await task).json()["changed"] is False
        assert list(env.service.store.backups.iterdir()) == []
        assert audit_records(tmp_path)[-1]["status"] == "noop"
        assert before["settings"]["WhiteBalance"] == "As Shot"


@pytest.mark.anyio
async def test_p8_invalid_plans_do_not_consume_token_or_create_jobs(tmp_path):
    async with running(tmp_path) as env:
        await seed_p8(env)
        cached, count = env.service.cache, len(env.service.jobs)
        bad_plans = [{name: value} for name, value in P8_BAD_TARGETS
                     if not (type(value) in (int, float) and not bridge.finite(value))]
        bad_plans += [{"Temp": 5500, "IncrementalTemperature": 0},
                      {"Tint": 0, "IncrementalTint": 0}, {"WhiteBalance": "Custom"}]
        for params in bad_plans:
            response = await call(env, "apply", **(apply_args(env) | {"params": params}))
            assert response.json() == bridge.error("invalid_params"), response.text
            assert env.service.cache is cached and len(env.service.jobs) == count
        assert (await poll(env)).json()["job"] is False
        assert list(env.service.store.backups.iterdir()) == []


@pytest.mark.parametrize("name,value", list(P8_TARGETS.items()))
def test_p8_diagnostics_expected_types_and_exact_request_binding(name, value):
    diagnostics = {name: {"expected": value, "actual": "unreadable"}}
    result = bridge.error("readback_mismatch", True, readback_mismatches=diagnostics)
    assert bridge.readback_diagnostics(result, params={name: value}) == diagnostics
    assert bridge.readback_diagnostics(result, goals={name: value}) == diagnostics
    if type(value) in (int, bool):
        forged = copy.deepcopy(result)
        forged["readback_mismatches"][name]["expected"] = float(value)
        with pytest.raises(bridge.Failure):
            bridge.readback_diagnostics(forged, params={name: value})
    for bad in ({"unknown": 1}, {"Exposure2012": 1}, {name: P8_MODES.get(name, 0)}):
        with pytest.raises(bridge.Failure):
            bridge.readback_diagnostics(result, params=bad)


@pytest.mark.anyio
async def test_p8_diagnostics_fractional_wb_companion_ack_and_cross_family_rejection(tmp_path):
    async with running(tmp_path, wait=2) as env:
        before = await seed_p8(env)
        params = {"IncrementalTemperature": 20}
        task, job = await claim(env, "apply", **(apply_args(env) | {"params": params}))
        await prepare(env, job, before)
        diagnostics = {"IncrementalTemperature": {"expected": 20, "actual": "20"},
                       "IncrementalTint": {"expected": -0.25, "actual": False},
                       "WhiteBalance": {"expected": "Custom", "actual": "As Shot"}}
        result = bridge.error("readback_mismatch", True, readback_mismatches=diagnostics)
        assert bridge.readback_diagnostics(result, params=params) == diagnostics
        for key, value in (("Temperature", 5500), ("Tint", 0), ("CameraProfile", "Adobe Color")):
            bad = bridge.error("readback_mismatch", True,
                               readback_mismatches={key: {"expected": value}})
            with pytest.raises(bridge.Failure):
                bridge.readback_diagnostics(bad, params=params)
            assert (await finish(env, job, bad)).status_code == 400
        assert (await finish(env, job, result)).json() == {"ok": True}
        reply = (await task).json()
        assert reply["may_have_written"] is True and reply["readback_mismatches"] == diagnostics
        assert audit_records(tmp_path)[-1]["readback_mismatches"] == diagnostics


def test_p8_budget_covers_new_params_and_controller_evidence_without_d4_expansion():
    from palantir_mcp.sidecar_sync import SyncFailure, reload_scope

    before = p8_snapshot(SimpleNamespace(path="/fixture.jpg"))
    workflow = {"mode": "version", "session_id": "p8", "candidate_id": "a", "version": 1}
    changes = P8_TARGETS | {"WhiteBalance": "Custom"}
    envelope = bridge.work_envelope(before, workflow, changes, before["settings"])
    snap = envelope["result"]["snapshot"]
    assert set(P8_TARGETS) <= snap["params"].keys()
    assert {k: snap["params"][k] for k in P8_MODES} == {k: P8_TARGETS[k] for k in P8_MODES}
    assert [item["key"] for item in envelope["result"]["evidence"]["write_targets"]] == [
        *P8_TARGETS, "copyName"]
    for key in P8_MODES:
        value = P8_TARGETS[key]
        # Valid XMP lexemes and strictly typed SDK values still cannot authorize D4.
        with pytest.raises(SyncFailure, match="unverifiable_reload_scope"):
            reload_scope({key: str(value)}, {"descriptions": []}, {key: value}, {})


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["apply", "work_apply"])
@pytest.mark.parametrize("noop", [False, True])
async def test_p8_product_lua_six_types_prepare_ack_and_master_preservation(tmp_path, action, noop):
    async with running(tmp_path, wait=2) as env:
        initial = p8_snapshot(env)["settings"]
        # The real Lua comparator treats this fractional SDK baseline as a no-op.
        if noop:
            initial.update(P8_TARGETS, IncrementalTemperature=20.0000005)
        async with lua_curve_worker(env, settings=initial) as worker:
            task, job = await claim(env)
            snap_result = await worker.execute(job)
            assert (await finish(env, job, snap_result)).json() == {"ok": True}
            before = (await task).json()["snapshot"]
            assert set(P8_TARGETS) <= before["params"].keys()
            workflow = {"mode": "work", "session_id": "p8", "candidate_id": "a", "version": 0}
            # RAW controller safety stays intact: explicitly create/own a work copy first.
            task, job = await claim(env, "work_apply", request_id="p8-owned", params={},
                                    expected_token=before["expected_token"], workflow=workflow)
            started = await worker.execute(job)
            assert started["ok"], started
            assert (await finish(env, job, started)).json() == {"ok": True}
            source = (await task).json()["snapshot"]
            args = {"request_id": "p8-lua", "expected_token": source["expected_token"],
                    "params": P8_TARGETS}
            if action == "work_apply":
                args["workflow"] = workflow | {"mode": "continue", "version": 1}
            task, job = await claim(env, action, **args)
            result = await worker.execute(job)
            assert result["ok"] and result["changed"] is (not noop), result
            ack = await finish(env, job, result)
            assert ack.json() == {"ok": True}, ack.text
            reply = (await task).json()
            assert reply["snapshot"]["params"] == current_params(reply["snapshot"]["settings"])
            assert reply["snapshot"]["settings"]["WhiteBalance"] == (
                "As Shot" if noop else "Custom")
            if not noop:
                assert json.loads(Path(reply["backup_path"]).read_text()) == source
                for name, value in P8_TARGETS.items():
                    assert type(reply["snapshot"]["params"][name]) is type(value)
            else:
                assert "backup_path" not in reply
            assert (await call(env, action, path=env.path, **args)).json() == reply
            assert (await poll(env)).json()["job"] is False
            await worker.send({"kind": "stop"})
            evidence = await worker.receive()
            assert evidence["master"] == before["settings"]
            assert evidence["copies"] == 1 and evidence["prepares"] == (1 if noop else 2)
            assert [item["key"] for item in evidence["sets"]] == ([] if noop else list(P8_TARGETS))
            assert len(evidence["photo_writes"]) == 0


@pytest.mark.anyio
@pytest.mark.parametrize("file_format", ["RAW", "DNG"])
@pytest.mark.parametrize("name,value", list(P8_TARGETS.items()))
async def test_p8_new_raw_dng_copy_safety_gate_still_refuses_before_prepare(
    tmp_path, file_format, name, value,
):
    async with running(tmp_path, wait=2) as env:
        if file_format == "DNG":
            path = Path(env.path).with_suffix(".dng")
            path.touch()
            env.path = str(path)
        initial = p8_snapshot(env)["settings"]
        async with lua_curve_worker(env, settings=initial, file_format=file_format) as worker:
            task, job = await claim(env)
            snap = await worker.execute(job)
            assert (await finish(env, job, snap)).json() == {"ok": True}
            before = (await task).json()["snapshot"]
            task, job = await claim(env, "apply", request_id="p8-raw-blocked",
                                    expected_token=before["expected_token"], params={name: value})
            result = await worker.execute(job)
            assert result == bridge.error("raw_vc_controller_write_blocked")
            assert (await finish(env, job, result)).json() == {"ok": True}
            reply = (await task).json()
            assert reply["may_have_written"] is False and "backup_path" not in reply
            assert list(env.service.store.backups.iterdir()) == []
            await worker.send({"kind": "stop"})
            evidence = await worker.receive()
            assert evidence["copies"] == evidence["prepares"] == 0
            assert evidence["sets"] == [] and len(evidence["photo_writes"]) == 0
            assert evidence["master"] == initial


def p8_budget_plan(env, size, *, mixed, noop):
    before = p8_snapshot(env, relative=mixed)
    raw = before["settings"]
    params = (P8_TARGETS | {name: [0, 0, 128, 140, 255, 255] for name in CURVE_NAMES}
              if mixed else {})
    for definition in bridge.PARAMETERS:
        if len(params) < size and (not mixed or definition.name not in {"Temp", "Tint"}):
            params[definition.name] = definition.max
            raw[definition.sdk or definition.name] = definition.min
    if noop:
        raw.update({bridge.SDK_NAMES[name]: value for name, value in params.items()})
    before["params"] = current_params(raw)
    assert len(params) == size
    return before, params


@pytest.mark.parametrize("size", [64, 65])
@pytest.mark.parametrize("mixed", [False, True], ids=["scalars", "p8-all-curves"])
@pytest.mark.parametrize("noop", [False, True], ids=["changed", "noop"])
def test_p8_prepared_fields_item_limit_counts_requests_not_changes(size, mixed, noop):
    from palantir_mcp.params import plan_check

    before, params = p8_budget_plan(SimpleNamespace(path="/fixture.tif"), size,
                                    mixed=mixed, noop=noop)
    raw = before["settings"]
    original = copy.deepcopy((params, raw))
    for baseline in (None, raw):
        checked = plan_check(params, baseline)
        assert checked["ok"] and checked["read_only"] and not checked["writes_performed"]
        assert checked["max_plan_items"] == 64 and checked["needs_batching"] is (size == 65)
        assert checked["batches"] == (
            [list(params)[:64]] + ([list(params)[64:]] if size == 65 else []))
    if size == 65:
        with pytest.raises(ValueError, match="64"):
            bridge.prepared_fields(params, raw)
    else:
        expected = {} if noop else (
            {bridge.SDK_NAMES[name]: value for name, value in params.items()}
            | {"WhiteBalance": "Custom"} | ({CURVE_NAME: "Custom"} if mixed else {}))
        assert bridge.prepared_fields(params, raw) == expected
        # Supporting fields can exceed 64; the limit applies to requested parameters only.
        assert len(expected) == (0 if noop else 65 + int(mixed))
    assert (params, raw) == original


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["apply", "work_apply"])
@pytest.mark.parametrize("size", [64, 65])
@pytest.mark.parametrize("mixed", [False, True], ids=["scalars", "p8-all-curves"])
@pytest.mark.parametrize("noop", [False, True], ids=["changed", "noop"])
async def test_p8_direct_bridge_item_limit_before_persist_or_cache(
    tmp_path, monkeypatch, action, size, mixed, noop,
):
    from unittest.mock import Mock

    async with running(tmp_path, wait=2) as env:
        path = Path(env.path).with_suffix(".tif")
        path.touch()
        env.path = str(path)
        before, params = p8_budget_plan(env, size, mixed=mixed, noop=noop)
        # Isolate item count from the independent conservative result-envelope byte budget.
        # These filler no-ops still count; scalar, WB, mode and curve edits remain real writes.
        for name, value in params.items():
            if name not in {"Exposure2012", "Temp", "Tint", *P8_TARGETS, *CURVE_NAMES}:
                before["settings"][bridge.SDK_NAMES[name]] = value
        before["params"] = current_params(before["settings"])
        async with lua_curve_worker(env, settings=before["settings"], file_format="TIFF") as worker:
            task, job = await claim(env)
            snap = await worker.execute(job)
            assert (await finish(env, job, snap)).json() == {"ok": True}
            before = (await task).json()["snapshot"]
            args = {"path": env.path, "request_id": "p8-budget", "params": params,
                    "expected_token": before["expected_token"]}
            if mixed:
                args["confirmed"] = True
            if action == "work_apply":
                args["workflow"] = {"mode": "work", "session_id": "p8",
                                    "candidate_id": "a", "version": 0}
            if size == 65:
                cached, provenance = env.service.cache, env.service.cache_request_id
                jobs, events = copy.deepcopy(env.service.jobs), dict(env.service.events)
                files = {path: path.read_bytes() for directory in (
                    env.service.store.jobs, env.service.store.backups)
                    for path in directory.iterdir()}
                audit = audit_records(tmp_path)
                admit = Mock(wraps=env.service.store.admit)
                persist = Mock(wraps=env.service.persist)
                with monkeypatch.context() as patch:
                    patch.setattr(env.service.store, "admit", admit)
                    patch.setattr(env.service, "persist", persist)
                    response = await call(env, action, **args)
                assert response.status_code == 400
                assert response.json() == bridge.error("invalid_params"), response.text
                admit.assert_not_called()
                persist.assert_not_called()
                assert env.service.cache is cached and env.service.cache_request_id == provenance
                assert env.service.jobs == jobs and env.service.events == events
                assert env.service.active is None and env.service.lookup_job("p8-budget") is None
                assert (await poll(env)).json()["job"] is False
                missing = await call(env, "result", path=env.path, request_id="p8-budget")
                assert missing.status_code == 404
                # Unbound historical lookups conservatively retain their existing error contract.
                assert missing.json() == bridge.error("not_found", written=True)
                assert {path: path.read_bytes() for directory in (
                    env.service.store.jobs, env.service.store.backups)
                    for path in directory.iterdir()} == files
                assert audit_records(tmp_path) == audit
                # The same token AND request ID remain usable, without taking another snapshot.
                params = dict(list(params.items())[:64])
                args["params"] = params
            task, job = await claim(env, action, **args)
            assert job["params"] == params and len(job["params"]) == 64
            assert env.service.cache is None
            expected = {} if noop else (
                {bridge.SDK_NAMES[name]: value for name, value in params.items()
                 if value != before["params"][name]}
                | {"WhiteBalance": "Custom"} | ({CURVE_NAME: "Custom"} if mixed else {}))
            assert env.service.jobs[job["request_id"]]["changes"] == expected
            result = await worker.execute(job)
            changed = not noop or action == "work_apply"
            assert result["ok"] and result["changed"] is changed, result
            assert all(result["snapshot"]["params"][name] == value
                       for name, value in params.items())
            assert (await finish(env, job, result)).json() == {"ok": True}
            reply = (await task).json()
            assert reply["ok"] and reply["changed"] is changed
            await worker.send({"kind": "stop"})
            evidence = await worker.receive()
            assert evidence["prepares"] == evidence["copies"] == int(changed)
            assert len(evidence["sets"]) == (0 if noop else len(expected) - 1)
            assert len(evidence["photo_writes"]) == int(mixed and not noop)
            assert evidence["master"] == before["settings"]


async def p8_workbench_execute(env, worker, request):
    """Use the public workbench envelope and real dispatcher, never a primitive shortcut."""
    task, job = await claim(env, **request)
    stored = env.service.jobs[job["request_id"]]
    assert stored["intent"] == request and job["action"] == "work_apply"
    assert "intent" not in job and "confirmed" not in job
    result = await worker.execute(job)
    ack = await finish(env, job, result)
    assert ack.json() == {"ok": True}, ack.text
    reply = (await task).json()
    assert reply["ok"], reply
    return reply


async def p8_workbench_start(env, worker):
    from test_workbench import body

    task, job = await claim(env)
    observed = await worker.execute(job)
    assert (await finish(env, job, observed)).json() == {"ok": True}
    before = (await task).json()["snapshot"]
    started = await p8_workbench_execute(env, worker, body(
        "start", env.path, expected_token=before["expected_token"]))
    assert started["workbench"]["operation"] == "start"
    assert env.service.jobs["start"]["params"] == {}  # Only edit requires a nonempty patch.
    return before, started["snapshot"]


@pytest.mark.parametrize("params", [
    {}, None, [], *[{name: value} for name, value in P8_BAD_TARGETS],
    {"WhiteBalance": "Custom"}, {CURVE_NAME: "Custom"}, {"unknown": 1},
])
def test_p8_workbench_edit_static_precheck_rejects_entire_invalid_plan(params):
    from test_workbench import body

    from palantir_mcp import workbench

    with pytest.raises(bridge.Failure, match="invalid_params"):
        workbench.validate_request(body("edit", params=params))


@pytest.mark.parametrize("params", [
    *[{name: value} for name, value in P8_TARGETS.items()],
    dict(P8_TARGETS), {"Temp": 6000}, {"Tint": 20},
])
def test_p8_workbench_edit_static_precheck_has_no_synthetic_baseline(params, monkeypatch):
    from test_workbench import body

    from palantir_mcp import workbench
    from palantir_mcp.params import plan_check

    original = copy.deepcopy(params)
    calls = []

    def checked(targets, *args, **kwargs):
        calls.append(targets)
        assert args == () and kwargs == {}  # Do not invent current values or mix WB families.
        return plan_check(targets)

    monkeypatch.setattr(workbench, "plan_check", checked)
    request = body("edit", params=params)
    assert workbench.validate_request(request) is request
    assert calls == [params] and params == original


@pytest.mark.anyio
@pytest.mark.parametrize("name", [*P8_TARGETS, "all-with-curve"])
async def test_p8_workbench_edit_typed_lua_roundtrip_and_noop(tmp_path, name):
    from test_workbench import body, request, send

    async with running(tmp_path, wait=2) as env:
        raw = p8_snapshot(env)["settings"]
        async with lua_curve_worker(env, settings=raw) as worker:
            master, before = await p8_workbench_start(env, worker)
            params = {name: P8_TARGETS[name]} if name in P8_TARGETS else P8_TARGETS | {
                "ToneCurvePV2012": [0, 0, 128, 140, 255, 255]}
            args = body("edit", env.path, expected_token=before["expected_token"], params=params)
            if name == "all-with-curve":
                cached, count = env.service.cache, len(env.service.jobs)
                denied = await send(env, args)
                assert denied["code"] == "confirmation_required"
                assert env.service.cache is cached and len(env.service.jobs) == count
                assert (await poll(env)).json()["job"] is False
                args["confirmed"] = True
            edited = await p8_workbench_execute(env, worker, args)
            assert edited["changed"] is True and edited["sdk_verified"] is True
            assert edited["workbench"] == {"session_id": "s", "candidate_id": "main",
                                            "version": 1, "kind": "working", "immutable": False,
                                            "operation": "edit"}
            assert edited["snapshot"]["photo_id"] == before["photo_id"]
            for key, target in params.items():
                actual = edited["snapshot"]["params"][key]
                assert actual == target and type(actual) is type(target)
            if set(params) & set(bridge.RELATIVE_WB_NAMES):
                assert edited["snapshot"]["settings"]["WhiteBalance"] == "Custom"
                for key in set(bridge.RELATIVE_WB_NAMES) - params.keys():
                    assert edited["snapshot"]["settings"][key] == before["settings"][key]
            assert json.loads(Path(edited["backup_path"]).read_text()) == before
            assert await send(env, args) == edited
            assert await request(env, "result", request_id="edit") == edited
            noop_args = args | {"request_id": "typed-noop",
                                "expected_token": edited["snapshot"]["expected_token"]}
            noop = await p8_workbench_execute(env, worker, noop_args)
            assert noop["changed"] is False and "backup_path" not in noop
            assert noop["workbench"]["version"] == 2
            assert len(list(env.service.store.backups.iterdir())) == 2  # start + edit only
            await worker.send({"kind": "stop"})
            evidence = await worker.receive()
            assert evidence["master"] == master["settings"]
            assert evidence["copies"] == 1 and evidence["prepares"] == 2
            assert len(evidence["photo_writes"]) == int(name == "all-with-curve")
    async with running(tmp_path) as env:
        assert await request(env, "result", request_id="edit") == edited
        assert await send(env, args) == edited
        assert (await poll(env)).json()["job"] is False


@pytest.mark.anyio
async def test_p8_workbench_edit_mixed_wb_rejected_before_dispatch_without_consuming_token(
    tmp_path,
):
    from test_workbench import body, send

    async with running(tmp_path, wait=2) as env:
        async with lua_curve_worker(env, settings=p8_snapshot(env)["settings"]) as worker:
            master, before = await p8_workbench_start(env, worker)
            cached = env.service.cache
            stored = bridge.encoded(env.service.store.load())
            for absolute in ("Temp", "Tint"):
                for relative in bridge.RELATIVE_WB_NAMES:
                    params = {absolute: 5500 if absolute == "Temp" else 0, relative: 0}
                    reply = await send(env, body("edit", env.path, params=params,
                                                expected_token=before["expected_token"]))
                    assert reply["code"] == "invalid_params" and reply["may_have_written"] is False
                    assert env.service.cache is cached
                    assert bridge.encoded(env.service.store.load()) == stored
                    assert (await poll(env)).json()["job"] is False
            await worker.send({"kind": "stop"})
            evidence = await worker.receive()
            assert evidence["master"] == master["settings"]
            assert evidence["prepares"] == evidence["copies"] == 1  # The explicit empty start only.
            assert evidence["sets"] == [] and len(evidence["photo_writes"]) == 0


@pytest.mark.anyio
@pytest.mark.parametrize("size", [64, 65])
async def test_p8_workbench_edit_enforces_single_batch_not_readonly_batch_advice(tmp_path, size):
    from test_workbench import body, send

    from palantir_mcp.params import plan_check

    async with running(tmp_path, wait=2) as env:
        raw = p8_snapshot(env)["settings"]
        params = P8_TARGETS | {"ToneCurvePV2012": [0, 0, 128, 140, 255, 255]}
        for definition in bridge.PARAMETERS:
            if len(params) < size and definition.name not in {"Temp", "Tint"}:
                params[definition.name] = definition.max
                raw[definition.sdk or definition.name] = definition.max
        assert len(params) == size
        checked = plan_check(params)
        assert checked["ok"] and checked["read_only"] and not checked["writes_performed"]
        assert checked["max_plan_items"] == 64 and checked["needs_batching"] is (size == 65)
        assert [len(batch) for batch in checked["batches"]] == ([64, 1] if size == 65 else [64])
        async with lua_curve_worker(env, settings=raw) as worker:
            master, before = await p8_workbench_start(env, worker)
            args = body("edit", env.path, params=params, confirmed=True,
                        expected_token=before["expected_token"])
            if size == 64:
                edited = await p8_workbench_execute(env, worker, args)
                assert edited["changed"] is True and edited["workbench"]["version"] == 1
                assert all(edited["snapshot"]["params"][key] == value
                           for key, value in params.items())
            else:
                cached, count = env.service.cache, len(env.service.jobs)
                reply = await send(env, args)
                assert reply["code"] == "invalid_params" and reply["may_have_written"] is False
                assert env.service.cache is cached and len(env.service.jobs) == count
                assert "edit" not in env.service.jobs
                assert (await poll(env)).json()["job"] is False
            await worker.send({"kind": "stop"})
            evidence = await worker.receive()
            assert evidence["master"] == master["settings"]
            assert evidence["copies"] == 1 and evidence["prepares"] == (2 if size == 64 else 1)
            assert [item["key"] for item in evidence["sets"]
                    if item["operation"] == "setValue"] == (list(P8_TARGETS) if size == 64 else [])
            assert {item["key"] for item in evidence["sets"]
                    if item["operation"] == "applyDevelopSettings"} == (
                        {CURVE_NAME, "ToneCurvePV2012"} if size == 64 else set())
            assert len(evidence["sets"]) == (8 if size == 64 else 0)
            assert len(evidence["photo_writes"]) == int(size == 64)


@pytest.mark.anyio
@pytest.mark.parametrize("name", list(P8_TARGETS))
@pytest.mark.parametrize("case", ["missing", "unreadable", "mixed-wb"])
async def test_p8_workbench_edit_real_baseline_availability_still_fails_closed(
    tmp_path, name, case,
):
    from test_workbench import body, send

    from palantir_mcp import workbench

    async with running(tmp_path, wait=2) as env:
        raw = p8_snapshot(env)["settings"]
        if case == "missing":
            raw.pop(name)
        elif case == "unreadable":
            raw[name] = None  # JSON null is not a readable SDK value; no defaults are supplied.
        else:
            raw.update(Temperature=5500, Tint=0)
        # With mixed WB only WB becomes unavailable; exercise its rejected target
        # alongside every mode to prove the whole patch is rejected, never a subset.
        params = {name: P8_TARGETS[name]}
        if case == "mixed-wb":
            params["IncrementalTemperature"] = 20
        async with lua_curve_worker(env, settings=raw) as worker:
            master, before = await p8_workbench_start(env, worker)
            if case != "mixed-wb":
                assert name not in before["params"]
            else:
                assert not {"Temp", "Tint", *bridge.RELATIVE_WB_NAMES} & before["params"].keys()
            args = body("edit", env.path, params=params, expected_token=before["expected_token"])
            assert workbench.validate_request(args) is args  # Static validity is not permission.
            cached, count = env.service.cache, len(env.service.jobs)
            reply = await send(env, args)
            assert reply["code"] == "invalid_params" and reply["may_have_written"] is False
            assert env.service.cache is cached and len(env.service.jobs) == count
            assert (await poll(env)).json()["job"] is False
            assert len(list(env.service.store.backups.iterdir())) == 1
            await worker.send({"kind": "stop"})
            evidence = await worker.receive()
            assert evidence["master"] == master["settings"]
            assert evidence["prepares"] == evidence["copies"] == 1
            assert evidence["sets"] == [] and len(evidence["photo_writes"]) == 0


@pytest.mark.anyio
async def test_p8_workbench_edit_missing_cached_baseline_is_not_replaced_by_static_values(tmp_path):
    from test_workbench import body, send

    async with running(tmp_path, wait=2) as env:
        async with lua_curve_worker(env, settings=p8_snapshot(env)["settings"]) as worker:
            master, before = await p8_workbench_start(env, worker)
            env.service.cache = None
            count = len(env.service.jobs)
            reply = await send(env, body("edit", env.path, params=P8_TARGETS,
                                        expected_token=before["expected_token"]))
            assert reply["code"] == "stale_token" and reply["may_have_written"] is False
            assert env.service.cache is None and len(env.service.jobs) == count
            assert (await poll(env)).json()["job"] is False
            await worker.send({"kind": "stop"})
            evidence = await worker.receive()
            assert evidence["master"] == master["settings"]
            assert evidence["prepares"] == evidence["copies"] == 1 and evidence["sets"] == []
