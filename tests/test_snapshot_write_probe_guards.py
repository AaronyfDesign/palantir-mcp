"""B1 guard regressions: durable workbench records, ASGI and MockTransport only."""

import asyncio
import copy
from unittest.mock import Mock

import httpx
import pytest
from test_bridge import INSTANCE, PORT, call, finish, poll, running, snapshot
from test_snapshot_probe import observation as capability_result
from test_snapshot_write_probe import ALL, args, outcome
from test_workbench import mutate
from test_workbench import request as workbench_request
from test_workflow_bridge import observe

from palantir_mcp import bridge
from palantir_mcp.settings import Level, Settings

ACTION = "snapshot_write_probe"


@pytest.fixture
def catalog(tmp_path):
    path = tmp_path.resolve() / "photos" / "discardable.lrcat"
    path.parent.mkdir(exist_ok=True)
    path.touch()
    return str(path)


async def queued_call(env, action, **arguments):
    task = asyncio.create_task(call(env, action, **arguments))
    for _ in range(100):
        await asyncio.sleep(.001)
        if arguments["request_id"] in env.service.jobs:
            return task
        if task.done():
            pytest.fail(f"request rejected before enqueue: {task.result().text}")
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    pytest.fail("job was not queued")


async def capability(env, target, request_id, instance=INSTANCE):
    assert (await poll(env, instance)).json()["job"] is False
    task = await queued_call(env, "snapshot_probe", path=env.path,
                             target=target, request_id=request_id)
    job = (await poll(env, instance)).json()["job"]
    assert job["request_id"] == request_id and job["instance_id"] == instance
    assert (await finish(env, job, capability_result(target))).json() == {"ok": True}
    assert (await task).json()["ok"] is True
    stored = env.service.store.load()[request_id]
    assert stored["server_epoch"] == env.service.epoch
    assert stored["instance_id"] == env.service.instance == instance
    return job


async def sealed_version(env, catalog):
    before = snapshot(env) | {"catalog_id": catalog}
    await observe(env, before)
    archived = await mutate(env, "start", before, mode="episode")
    assert archived["workbench"]["immutable"] is True
    renamed = archived["snapshot"] | {"copy_name": "ordinary rename", "expected_token": "fresh"}
    await observe(env, renamed)
    assert not bridge.protected_name(renamed["copy_name"])
    return archived, renamed


def write_args(env, catalog, target, capability_id, request_id="write-1", operation="create"):
    return args(env, catalog, request_id, operation,
                origin=None if operation == "create" else "historical-origin") | {
        "target": target, "capability_request_id": capability_id,
        "name": f"PLNT|probe-{capability_id}|experiment"}


def journal_bytes(env):
    return {p.name: p.read_bytes() for p in env.service.store.jobs.iterdir()}


@pytest.mark.anyio
async def test_immutable_survives_rename_lr_bridge_restart_and_fresh_a_gate(tmp_path, catalog):
    archived = renamed = None
    previous_epoch = None
    for startup in range(2):
        async with running(tmp_path, snapshot_probe_catalog=catalog,
                           snapshot_write_probe_allow=ALL, wait=3) as env:
            assert env.service.epoch != previous_epoch
            previous_epoch = env.service.epoch
            if startup == 0:
                archived, renamed = await sealed_version(env, catalog)
            target = bridge.target_of(renamed)
            for generation, instance in enumerate((INSTANCE, "LR restarted")):
                env.service.clock.now += 6
                gate_id = f"cap-{startup}-{generation}"
                await capability(env, target, gate_id, instance)
                # A's fresh success is readable evidence, never permission to unseal D5.
                assert env.service.cache is None
                assert env.service.creation(target)["request_id"] == "start"
                with pytest.raises(bridge.Failure, match="immutable_version"):
                    env.service.writable(renamed)
                old = env.service.store.load()["start"]
                assert old["workflow"]["mode"] == "version"
                assert old["response"]["snapshot"] == archived["snapshot"]
                journal = journal_bytes(env)
                for operation in ALL:
                    arguments = write_args(env, catalog, target, gate_id,
                                           f"denied-{startup}-{generation}-{operation}", operation)
                    rejected = await call(env, ACTION, **arguments)
                    assert rejected.status_code == 409
                    assert rejected.json() == bridge.error("immutable_version")
                    assert arguments["request_id"] not in env.service.jobs
                    assert journal_bytes(env) == journal
                assert env.service.active is None
                assert (await poll(env, instance)).json()["job"] is False
                assert (await call(env, "status")).json()["ok"] is True
                overview = await workbench_request(env, "get")
                head = overview["session"]["candidates"]["main"]["head"]
                assert head["immutable"] is True and head["target"] == target
                assert (await call(env, "result", path=env.path, request_id="start")).json()[
                    "snapshot"] == archived["snapshot"]
                assert journal_bytes(env) == journal


@pytest.mark.anyio
async def test_claim_rechecks_immutable_without_delivering_or_rewriting_job(
        tmp_path, catalog, monkeypatch):
    async with running(tmp_path, snapshot_probe_catalog=catalog,
                       snapshot_write_probe_allow=ALL, wait=3) as env:
        _, renamed = await sealed_version(env, catalog)
        target = bridge.target_of(renamed)
        await capability(env, target, "cap-1")
        # Isolate the claim-time guard: the durable creation becomes visible only
        # after admission. No SDK data, D5 behavior or claim validation is mocked.
        with monkeypatch.context() as patch:
            patch.setattr(env.service, "creation", Mock(return_value=None))
            task = await queued_call(env, ACTION, **write_args(env, catalog, target, "cap-1"))
        try:
            stored = copy.deepcopy(env.service.store.load()["write-1"])
            assert stored["state"] == "queued" and stored["claimed"] is False
            journal = journal_bytes(env)
            with pytest.raises(bridge.Failure, match="immutable_version"):
                env.service.writable(renamed)
            for _ in range(2):
                rejected = await poll(env)
                assert rejected.status_code == 409
                assert rejected.json() == bridge.error("immutable_version")
                assert "job" not in rejected.json()
                assert env.service.jobs["write-1"] == stored
                assert env.service.store.load()["write-1"] == stored
                assert journal_bytes(env) == journal
                assert not task.done()
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        expired = env.service.store.load()["write-1"]
        assert expired["claimed"] is False and expired["response"] == bridge.error("expired")
        assert (await poll(env)).json()["job"] is False


@pytest.mark.anyio
async def test_immutable_history_readable_but_never_authorizes_new_write(
        tmp_path, catalog, monkeypatch):
    async with running(tmp_path, snapshot_probe_catalog=catalog,
                       snapshot_write_probe_allow=ALL, wait=3) as env:
        _, renamed = await sealed_version(env, catalog)
        target = bridge.target_of(renamed)
        await capability(env, target, "cap-1")
        arguments = write_args(env, catalog, target, "cap-1")
        # Seed a receipt from the pre-guard bridge; the real immutable ledger stays intact.
        with monkeypatch.context() as patch:
            patch.setattr(env.service, "creation", Mock(return_value=None))
            task = await queued_call(env, ACTION, **arguments)
            job = (await poll(env)).json()["job"]
            assert (await finish(env, job, outcome(job))).json() == {"ok": True}
            public = (await task).json()
        journal = journal_bytes(env)
        assert (await call(env, "result", path=env.path, request_id="write-1")).json() == public
        assert (await call(env, ACTION, **arguments)).json() == bridge.error(
            "immutable_version", True)
        assert journal_bytes(env) == journal
        await capability(env, target, "cap-2")
        journal = journal_bytes(env)
        new_args = write_args(env, catalog, target, "cap-2", "new-write")
        assert (await call(env, ACTION, **new_args)).json() == bridge.error("immutable_version")
        assert "new-write" not in env.service.jobs and journal_bytes(env) == journal
        assert (await poll(env)).json()["job"] is False
    async with running(tmp_path, level=Level.READ) as env:
        journal = journal_bytes(env)
        assert (await call(env, "result", path=env.path, request_id="write-1")).json() == public
        assert (await call(env, "status")).json()["ok"] is True
        overview = await workbench_request(env, "get")
        assert overview["session"]["candidates"]["main"]["head"]["immutable"] is True
        assert (await call(env, ACTION, **arguments)).json() == bridge.error(
            "snapshot_write_probe_disabled", True)
        assert (await poll(env)).json()["job"] is False
        assert env.service.cache is None and journal_bytes(env) == journal


def mock_client(monkeypatch, payload, status=200):
    real = httpx.AsyncClient
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(status, json=payload)

    monkeypatch.setattr(bridge.httpx, "AsyncClient", lambda **kwargs: real(
        **kwargs, transport=httpx.MockTransport(respond)))
    return bridge.BridgeClient(Settings(bridge_port=PORT)), requests


@pytest.mark.anyio
@pytest.mark.parametrize("status", [200, 409])
@pytest.mark.parametrize("code", ["sdk_error", "snapshot_api_unavailable", "expired",
                                 "unknown_outcome", "snapshot_write_probe_failed",
                                 "storage_failed"])
@pytest.mark.parametrize("flag", [{}, {"may_have_written": None}, {"may_have_written": 0},
                                 {"may_have_written": 1}, {"may_have_written": "false"},
                                 {"may_have_written": []}, {"may_have_written": {}}])
async def test_result_bare_failure_requires_strict_written_bool(monkeypatch, status, code, flag):
    payload = {"ok": False, "code": code, **flag}
    assert "write_probe" not in payload
    client, requests = mock_client(monkeypatch, payload, status)
    result = await client.call("result", path="/photo.NEF", request_id="write-1")
    assert result == bridge.error("bridge_invalid_response", True, request_id="write-1")
    assert len(requests) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("payload", [
    bridge.error("sdk_error"), bridge.error("sdk_error", True),
    bridge.error("snapshot_probe_failed"), bridge.error("snapshot_api_unavailable", True),
    bridge.error("raw_vc_controller_write_blocked"), bridge.error("expired"),
    bridge.error("unknown_outcome"), bridge.error("unknown_outcome", True),
    bridge.error("storage_failed", durable=False),
    bridge.error("readback_mismatch", True, readback_mismatches={"Exposure2012": {"expected": 1}}),
])
async def test_result_bare_legacy_errors_do_not_infer_b_action(monkeypatch, payload):
    # Shared codes alone must not impose B's special restrictions on D3/D4/A receipts.
    payload = payload | {"path": "/photo.NEF", "request_id": "legacy"}
    client, requests = mock_client(monkeypatch, payload)
    assert await client.call("result", path="/photo.NEF", request_id="legacy") == payload
    assert len(requests) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("payload", [
    bridge.error("unknown_private_code"), {"ok": False, "code": "ok", "may_have_written": False},
    {"ok": 0, "code": "sdk_error", "may_have_written": False},
    {"ok": False, "code": None, "may_have_written": False},
])
async def test_invalid_result_envelope_is_conservatively_written(monkeypatch, payload):
    client, requests = mock_client(monkeypatch, payload)
    result = await client.call("result", path="/photo.NEF", request_id="unknown")
    assert result == bridge.error("bridge_invalid_response", True, request_id="unknown")
    assert len(requests) == 1
