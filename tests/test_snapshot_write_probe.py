"""B1 offline contracts: ASGI/MockTransport and pure Lua JSON, no SDK or real sockets."""

import asyncio
import copy
import json
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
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
    claim,
    envelope,
    filename,
    finish,
    poll,
    prepare,
    running,
)
from test_snapshot_probe import arguments as capability_arguments
from test_snapshot_probe import observation as capability_result

from palantir_mcp import bridge
from palantir_mcp import snapshot_write_probe as probe
from palantir_mcp.settings import Level, Settings

ACTION = "snapshot_write_probe"
ALL = tuple(sorted(probe.METHODS))


@pytest.fixture
def catalog(tmp_path):
    path = tmp_path.resolve() / "photos" / "discardable.lrcat"
    path.parent.mkdir(exist_ok=True)
    path.touch()
    return str(path)


def args(env, catalog, request_id="write-1", operation="create", origin=None):
    return {**capability_arguments(env, catalog, request_id),
            "capability_request_id": "cap-1", "operation": operation,
            "name": "PLNT|probe-cap-1|experiment", "origin_request_id": origin,
            "call": {"context": "catalog_write", "arguments": [
                {"kind": "name" if operation == "create" else "snapshot"}]},
            "selector": None if operation == "create" else {
                "return_index": 1, "entry_path": [1], "name_path": ["name"], "value_path": ["id"]}}


def observation(returns=(), status="returned"):
    return {"status": status, "return_count": len(returns), "types": [k for k, _ in returns],
            "values": [v for _, v in returns]}


def outcome(job, fail=None, returns=()):
    entry = {"name": job["name"], "id": 7}
    initial = job["operation"] == "create" and job["origin_request_id"] is None
    before = observation((("table", [] if initial else [copy.deepcopy(entry)]),))
    after = observation((("table", [] if job["operation"] == "delete" else [entry]),))
    evidence = {k: copy.deepcopy(job[k]) for k in probe.ECHO_FIELDS}
    evidence.update(phase="signature", before={"settings": {"FullSDK": []}, "listing": before},
                    after={"settings": {"FullSDK": {}}, "listing": after},
                    invocation=observation(returns),
                    timing={"clock": "LrDate.currentTime", "call_started": 1.25,
                            "call_finished": 2.0, "observation_finished": 2.0},
                    content_verified=False, catalog_verified=False,
                    task_completed_at=None, catalog_first_visible_at=None)
    if fail:
        if fail == "invocation":
            evidence[fail] = observation(status="call_error")
        else:
            evidence[fail]["listing"] = observation(status="call_error")
    return {"ok": fail is None, "code": "ok" if fail is None else "snapshot_write_probe_failed",
            "may_have_written": True, "write_probe": evidence}


async def capability(env, catalog, *, kind="function"):
    task, job = await claim(env, "snapshot_probe", **capability_arguments(env, catalog, "cap-1"))
    reply = await finish(env, job, capability_result(job["target"], kind=kind))
    assert reply.json() == {"ok": True}
    await task
    return job


async def create_origin(env, catalog, fail=None):
    arguments = args(env, catalog, "origin")
    task, job = await claim(env, ACTION, **arguments)
    assert (await finish(env, job, outcome(job, fail=fail))).json() == {"ok": True}
    await task
    return job


def test_declarations_and_fixed_methods():
    assert bridge.PROBE_WRITE_ACTIONS == {ACTION}
    assert ACTION in bridge.SIDE_EFFECT_ACTIONS and ACTION in bridge.ACTIONS
    assert ACTION not in bridge.WRITE_ACTIONS | bridge.APPLY_ACTIONS | bridge.SNAPSHOT_ACTIONS
    assert bridge.WRITE_PROBE_ERRORS == probe.ERRORS <= bridge.BRIDGE_ERRORS <= bridge.KNOWN_ERRORS
    assert probe.METHODS == {"create": "createDevelopSnapshot", "rollback": "applyDevelopSnapshot",
                             "delete": "deleteDevelopSnapshot"}
    assert bridge.PROBE_ERRORS == {"snapshot_probe_disabled", "snapshot_api_unavailable",
                                    "snapshot_probe_failed"}


@pytest.mark.anyio
@pytest.mark.parametrize("enabled,allowed,level,code", [
    (False, (), Level.PATCH, "snapshot_write_probe_disabled"),
    (True, (), Level.PATCH, "snapshot_write_probe_disabled"),
    (False, ALL, Level.FULL, "snapshot_write_probe_disabled"),
    (True, ("delete",), Level.PATCH, "snapshot_write_probe_forbidden"),
    (True, ALL, Level.READ, "level_denied"),
])
async def test_startup_gates(tmp_path, catalog, enabled, allowed, level, code):
    async with running(tmp_path, snapshot_probe_catalog=catalog if enabled else None,
                       snapshot_write_probe_allow=allowed, level=level) as env:
        reply = await call(env, ACTION, **args(env, catalog))
        assert reply.json() == bridge.error(code)
        assert not env.service.jobs and not list(env.service.store.backups.iterdir())


@pytest.mark.anyio
@pytest.mark.parametrize("level", [Level.PATCH, Level.FULL])
@pytest.mark.parametrize("operation", ALL)
@pytest.mark.parametrize("context", ["task", "catalog_write"])
async def test_single_explicit_vector_durable_audit_and_no_apply(
        tmp_path, catalog, level, operation, context):
    async with running(tmp_path, level=level, snapshot_probe_catalog=catalog,
                       snapshot_write_probe_allow=ALL) as env:
        await capability(env, catalog)
        if operation != "create":
            await create_origin(env, catalog)
        arguments = args(env, catalog, operation=operation,
                         origin="origin" if operation != "create" else None)
        arguments["call"]["context"] = context
        if operation == "create":
            arguments["call"]["arguments"] += [{"kind": "literal", "value": v}
                                                for v in (None, False, True, -1, 1.5)]
        else:
            assert arguments["call"]["arguments"] == [{"kind": "snapshot"}]
        task, job = await claim(env, ACTION, **arguments)
        assert set(job) == bridge.ENVELOPE | probe.REQUEST_FIELDS | {"permit"}
        assert job["permit"] == {"catalog_id": catalog,
                                 "allow_roots": [str(Path(env.path).parent)],
                                 "operations": list(ALL)}
        stored = env.service.store.load()[job["request_id"]]
        assert stored["claimed"] and stored["permit"] == job["permit"]
        assert stored["baseline"] is stored["token_expires"] is None
        assert stored["changes"] == {} and stored["request"] == {"action": ACTION, **arguments}
        assert (await prepare(env, job, {})).json()["code"] == "not_claimed"
        assert list(env.service.store.backups.iterdir()) == []
        assert (await poll(env)).json()["job"] is False
        returns = (("nil", None), ("table", []), ("table", {}), ("boolean", False),
                   ("number", 1.5), ("string", ""), ("nil", None), ("nil", None))
        clean = outcome(job, returns=returns)
        assert (await finish(env, job, clean)).json() == {"ok": True}
        public = (await task).json()
        assert public == clean | {"path": env.path, "request_id": "write-1"}
        path = env.service.store.jobs / filename("write-1")
        original = path.read_bytes()
        assert (await finish(env, job, clean)).json() == {"ok": True}
        assert (await call(env, ACTION, **arguments)).json() == public
        assert (await call(env, "result", path=env.path, request_id="write-1")).json() == public
        assert path.read_bytes() == original
        assert env.service.cache is env.service.cache_request_id is None
        assert env.service.mask_capabilities is None
        records = [r for r in audit_records(tmp_path) if r["request_id"] == "write-1"]
        assert [r["status"] for r in records] == ["started", "observed"]
        assert records[-1]["write_probe"] == clean["write_probe"]
        assert Path(env.path).read_bytes() == Path(catalog).read_bytes() == b""
        assert not list(Path(env.path).parent.glob("*.xmp"))


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["missing", "failed", "undurable", "generation",
                                  "epoch", "target"])
async def test_actual_current_durable_capability_required(tmp_path, catalog, mode):
    async with running(tmp_path, snapshot_probe_catalog=catalog,
                       snapshot_write_probe_allow=ALL) as env:
        if mode != "missing":
            await capability(env, catalog, kind="nil" if mode == "failed" else "function")
        arguments = args(env, catalog)
        if mode == "undurable":
            # In-memory success cannot stand in for the durable A receipt.
            (env.service.store.jobs / filename("cap-1")).unlink()
        elif mode == "generation":
            env.service.clock.now += 6
            await poll(env, "another-generation")
        elif mode == "epoch":
            env.service.epoch = "new-epoch"
        elif mode == "target":
            arguments["target"]["photo_id"] = "other"
        reply = await call(env, ACTION, **arguments)
        code = probe.SCOPE_ERROR if mode == "target" else probe.GATE_ERROR
        assert reply.json() == bridge.error(code)
        assert "write-1" not in env.service.jobs


@pytest.mark.anyio
async def test_a_must_finish_before_b_admission(tmp_path, catalog):
    async with running(tmp_path, snapshot_probe_catalog=catalog,
                       snapshot_write_probe_allow=ALL) as env:
        task, job = await claim(env, "snapshot_probe",
                                **capability_arguments(env, catalog, "cap-1"))
        assert (await call(env, ACTION, **args(env, catalog))).json()["code"] == probe.GATE_ERROR
        assert (await finish(env, job, capability_result(job["target"]))).json() == {"ok": True}
        await task
        write, job = await claim(env, ACTION, **args(env, catalog))
        assert (await finish(env, job, outcome(job))).json() == {"ok": True}
        await write


def invalid_requests(valid):
    for key in valid:
        yield {k: v for k, v in valid.items() if k != key}
    for key in ("permit", "params", "expected_token", "method", "workflow", "code"):
        yield valid | {key: {}}
    for name in ("user", "PLNT|probe-cap-1|", "PLNT|probe-cap-1| ", "PLNT|probe-other|x",
                 "PLNT|probe-cap-1|protected", "PLNT|probe-cap-1|锁定", "PLNT|probe-cap-1|x\n",
                 "PLNT|probe-cap-1|x\x85", "x" * 4097, None, True):
        yield valid | {"name": name}
    for key, values in {
        "request_id": ["bad/id", "x" * 81, True],
        "capability_request_id": ["bad/id", None, valid["request_id"]],
        "operation": ["apply", "createDevelopSnapshot", None, []],
        "origin_request_id": [True, [], "bad/id", valid["request_id"]],
        "selector": [{}, [], False],
    }.items():
        for value in values:
            yield valid | {key: value}
    for vector in ([], [{"kind": "name"}] * 2, [{"kind": "snapshot"}],
                   [{"kind": "name", "value": "x"}], [{"kind": "code"}],
                   [{"kind": "name"}] + [{"kind": "literal", "value": None}] * 8):
        yield valid | {"call": {"context": "task", "arguments": vector}}
    for value in ("arbitrary string", {}, [], float("inf"), float("nan")):
        yield valid | {"call": {"context": "task", "arguments": [
            {"kind": "name"}, {"kind": "literal", "value": value}]}}
    for value in (None, [], {}, {"context": "global", "arguments": [{"kind": "name"}]},
                  valid["call"] | {"method": "deleteDevelopSnapshot"}):
        yield valid | {"call": value}


@pytest.mark.anyio
async def test_exact_request_validation_and_wire_name_bound(tmp_path, catalog):
    async with running(tmp_path) as env:
        valid = {"action": ACTION, **args(env, catalog)}
        for invalid in invalid_requests(valid):
            with pytest.raises(bridge.Failure):
                probe.validate_request(invalid)
        prefix = "PLNT|probe-cap-1|"
        probe.validate_request(valid | {"name": prefix + "字" * (4096 - len(prefix))})
        assert not env.service.jobs


@pytest.mark.anyio
async def test_selector_strict_types_paths_and_current_name(tmp_path, catalog):
    async with running(tmp_path) as env:
        valid = {"action": ACTION, **args(env, catalog, operation="delete", origin="origin")}
        selector = valid["selector"]
        for value in (0, -1, True, 1.0, "1", None, 9):
            with pytest.raises(bridge.Failure):
                probe.validate_request(valid | {"selector": selector | {"return_index": value}})
        for key in ("entry_path", "name_path", "value_path"):
            for value in (None, {}, [True], [0], [-1], [1.0], [None], ["a"] * 17,
                          ["\x00"], [float("inf")]):
                with pytest.raises(bridge.Failure):
                    probe.validate_request(valid | {"selector": selector | {key: value}})
            if key == "entry_path":
                probe.validate_request(valid | {"selector": selector | {key: []}})
                probe.validate_request(valid | {"selector": selector | {key: ["", 1] * 8}})
            else:
                for value in ([], [""], ["a", "b"], [1], [1, "name"]):
                    with pytest.raises(bridge.Failure, match=probe.SCOPE_ERROR):
                        probe.validate_request(valid | {"selector": selector | {key: value}})
        clean = outcome(valid)
        probe.validate_result(valid, clean)
        for altered in ("user snapshot", valid["name"] + "-other"):
            invalid = copy.deepcopy(clean)
            invalid["write_probe"]["before"]["listing"]["values"][0][0]["name"] = altered
            with pytest.raises(bridge.Failure, match=probe.SCOPE_ERROR):
                probe.validate_result(valid, invalid)
        for key in ("entry_path", "name_path", "value_path"):
            wrong = copy.deepcopy(valid)
            wrong["selector"][key] = ["missing"]
            with pytest.raises(bridge.Failure, match=probe.SCOPE_ERROR):
                probe.validate_result(wrong, outcome(wrong))


@pytest.mark.anyio
@pytest.mark.parametrize("operation", ALL)
@pytest.mark.parametrize("mode", ["absent", "missing", "name", "target", "capability",
                                  "failed", "after-failed"])
async def test_origin_binding_not_prefix_ownership(tmp_path, catalog, operation, mode):
    async with running(tmp_path, snapshot_probe_catalog=catalog,
                       snapshot_write_probe_allow=ALL) as env:
        await capability(env, catalog)
        failure = {"failed": "invocation", "after-failed": "after"}.get(mode)
        await create_origin(env, catalog, fail=failure)
        arguments = args(env, catalog, operation=operation, origin="origin")
        if mode == "absent":
            arguments["origin_request_id"] = None
            if operation == "create":
                return  # Optional only for create.
        elif mode == "missing":
            arguments["origin_request_id"] = "not-a-record"
        elif mode == "name":
            arguments["name"] += "-same-prefix-but-different-name"
        elif mode == "target":
            arguments["target"]["photo_id"] = "different"
        elif mode == "capability":
            task, cap = await claim(env, "snapshot_probe",
                                    **capability_arguments(env, catalog, "cap-2"))
            await finish(env, cap, capability_result(cap["target"]))
            await task
            arguments.update(capability_request_id="cap-2", name="PLNT|probe-cap-2|experiment")
        reply = await call(env, ACTION, **arguments)
        assert reply.json()["code"] == probe.SCOPE_ERROR
        assert "write-1" not in env.service.jobs


@pytest.mark.anyio
async def test_create_can_explicitly_repeat_same_experiment_with_origin(tmp_path, catalog):
    async with running(tmp_path, snapshot_probe_catalog=catalog,
                       snapshot_write_probe_allow=ALL) as env:
        await capability(env, catalog)
        await create_origin(env, catalog)
        task, job = await claim(env, ACTION, **args(env, catalog, origin="origin"))
        await finish(env, job, outcome(job))
        assert (await task).json()["ok"] is True


def malformed_results(job):
    clean = outcome(job)
    for key in clean:
        yield {k: v for k, v in clean.items() if k != key}
    for key in ("changed", "sdk_verified", "snapshot", "backup_path", "error"):
        yield clean | {key: "not allowed"}
    yield clean | {"may_have_written": False}
    yield clean | {"ok": 1}
    yield clean | {"code": "snapshot_write_probe_failed"}
    evidence = clean["write_probe"]
    for key in evidence:
        yield clean | {"write_probe": {k: v for k, v in evidence.items() if k != key}}
    for key, value in {"content_verified": True, "catalog_verified": True,
                       "task_completed_at": 2, "catalog_first_visible_at": 2, "phase": "content",
                       "name": job["name"] + "x", "origin_request_id": "fake",
                       "capability_request_id": "other", "operation": "delete",
                       "call": {"context": "task", "arguments": []},
                       "target": job["target"] | {"photo_id": "other"}}.items():
        yield clean | {"write_probe": evidence | {key: value}}
    for key, value in {"clock": "monotonic", "call_started": 3, "call_finished": 0,
                       "observation_finished": 1, "call_started_bool": True}.items():
        if key == "call_started_bool":
            key = "call_started"
        yield clean | {"write_probe": evidence | {"timing": evidence["timing"] | {key: value}}}
    for observation_value in (
        {"status": "not_callable", "return_count": 0, "types": [], "values": []},
        observation((("nil", False),)), observation((("boolean", 0),)),
        observation((("number", True),)), observation((("table", None),)),
        observation((("function", "handle"),)), observation((("string", {}),)),
        observation((("nil", None),)) | {"return_count": True},
        observation((("nil", None),)) | {"return_count": 0},
        observation((("nil", None),)) | {"status": "call_error"},
        observation((("nil", None),) * 9), observation() | {"error": "private exception"},
    ):
        yield clean | {"write_probe": evidence | {"invocation": observation_value}}
    yield bridge.error("private_exception")
    yield bridge.error("snapshot_api_unavailable", True)
    yield bridge.error("raw_vc_controller_write_blocked")


@pytest.mark.anyio
async def test_strict_result_ack_projection_and_client(tmp_path, catalog, monkeypatch):
    async with running(tmp_path, snapshot_probe_catalog=catalog,
                       snapshot_write_probe_allow=ALL, wait=3) as env:
        await capability(env, catalog)
        arguments = args(env, catalog)
        task, job = await claim(env, ACTION, **arguments)
        path = env.service.store.jobs / filename("write-1")
        original, records = path.read_bytes(), audit_records(tmp_path)
        for invalid in malformed_results(job):
            rejected = await finish(env, job, invalid)
            assert rejected.status_code in {400, 409}, rejected.text
            assert rejected.json()["may_have_written"] is True
            assert path.read_bytes() == original and audit_records(tmp_path) == records
            assert bridge.public_job_result(job, invalid) == bridge.error("result_invalid", True)
        clean = outcome(job)
        assert (await finish(env, job, clean)).json() == {"ok": True}
        payload = (await task).json()
        real = httpx.AsyncClient
        current = payload
        monkeypatch.setattr(bridge.httpx, "AsyncClient", lambda **kw: real(
            transport=httpx.MockTransport(lambda req: httpx.Response(200, json=current))))
        client = bridge.BridgeClient(env.settings)
        assert await client.call(ACTION, **arguments) == payload
        assert await client.call("result", path=env.path, request_id="write-1") == payload
        for invalid in malformed_results(job):
            current = invalid | {"path": env.path, "request_id": "write-1"}
            returned = await client.call(ACTION, **arguments)
            assert returned == bridge.error("bridge_invalid_response", True, request_id="write-1")
            if "write_probe" in invalid:
                looked_up = await client.call("result", path=env.path, request_id="write-1")
                # A lookup has only ID/path; the durable bridge, not the client, binds these.
                unbound = {"name": job["name"] + "x",
                           "target": job["target"] | {"photo_id": "other"}}
                alternate = any(invalid == clean | {"write_probe": clean["write_probe"] | {k: v}}
                                for k, v in unbound.items())
                assert looked_up == (current if alternate else bridge.error(
                    "bridge_invalid_response", True, request_id="write-1"))


@pytest.mark.anyio
@pytest.mark.parametrize("fail", [None, "before", "after", "invocation"])
async def test_observation_only_success_and_failures(tmp_path, catalog, fail):
    async with running(tmp_path, snapshot_probe_catalog=catalog,
                       snapshot_write_probe_allow=ALL) as env:
        await capability(env, catalog)
        task, job = await claim(env, ACTION, **args(env, catalog))
        clean = outcome(job, fail=fail)
        assert (await finish(env, job, clean)).json() == {"ok": True}
        public = (await task).json()
        assert public["ok"] is (fail is None) and public["may_have_written"] is True
        assert public["write_probe"]["invocation"]["return_count"] == 0
        assert env.service.store.load()["write-1"]["response"] == clean


@pytest.mark.anyio
@pytest.mark.parametrize("value", [float("nan"), float("inf"), (1, 2), {1: "key"},
                                   object(), "\ud800"])
async def test_non_json_never_coerced(tmp_path, catalog, value):
    async with running(tmp_path) as env:
        job = {"action": ACTION, **args(env, catalog)}
        result = outcome(job)
        result["write_probe"]["before"]["settings"]["invalid"] = value
        with pytest.raises(bridge.Failure):
            probe.validate_result(job, result)
        assert bridge.public_job_result(job, result) == bridge.error("result_invalid", True)


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["size", "depth", "cycle"])
async def test_evidence_never_truncated(tmp_path, catalog, mode):
    async with running(tmp_path) as env:
        job = {"action": ACTION, **args(env, catalog)}
        result = outcome(job)
        settings = result["write_probe"]["before"]["settings"]
        if mode == "size":
            settings["huge"] = "x" * bridge.MAX_BODY
        elif mode == "cycle":
            settings["self"] = settings
        else:
            for _ in range(bridge.WIRE_DEPTH):
                settings["deep"] = {}
                settings = settings["deep"]
        with pytest.raises(bridge.Failure):
            probe.validate_result(job, result)


@pytest.mark.anyio
@pytest.mark.parametrize("code", sorted((bridge.WORKER_ERRORS | probe.ERRORS)
                                       - bridge.APPLY_PREFLIGHT_ERRORS
                                       - (bridge.PROBE_ERRORS - {"snapshot_api_unavailable"})))
async def test_bare_fixed_error_preserved_through_ack_and_client(
        tmp_path, catalog, code, monkeypatch):
    async with running(tmp_path, snapshot_probe_catalog=catalog,
                       snapshot_write_probe_allow=ALL) as env:
        await capability(env, catalog)
        task, job = await claim(env, ACTION, **args(env, catalog))
        clean = bridge.error(code, code != "snapshot_api_unavailable")
        assert (await finish(env, job, clean)).json() == {"ok": True}
        payload = (await task).json()
        assert {k: payload[k] for k in clean} == clean
        assert env.service.store.load()["write-1"]["response"] == clean
        real = httpx.AsyncClient
        monkeypatch.setattr(bridge.httpx, "AsyncClient", lambda **kw: real(
            transport=httpx.MockTransport(lambda req: httpx.Response(200, json=payload))))
        assert await bridge.BridgeClient(env.settings).call(ACTION, **args(env, catalog)) == payload


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["roots", "outside", "symlink", "parent-link", "hardlink",
                                  "directory", "missing", "suffix", "protected", "catalog"])
async def test_path_guard_reused_at_admission(tmp_path, catalog, monkeypatch, mode):
    async with running(tmp_path, snapshot_probe_catalog=catalog,
                       snapshot_write_probe_allow=ALL) as env:
        arguments = args(env, catalog)
        path = Path(env.path)
        code = "invalid_path"
        if mode == "roots":
            settings = replace(env.settings, allow_roots=())
            env.service.settings = env.service.policy.settings = settings
            code = "root_required"
        elif mode == "outside":
            path = tmp_path / "outside.NEF"
            path.touch()
        elif mode == "symlink":
            path = path.with_name("link.NEF")
            path.symlink_to(env.path)
        elif mode == "parent-link":
            link = tmp_path / "link"
            link.symlink_to(path.parent)
            path = link / path.name
        elif mode == "hardlink":
            path.with_name("second.NEF").hardlink_to(path)
        elif mode == "directory":
            path.unlink()
            path.mkdir()
        elif mode == "missing":
            path.unlink()
        elif mode == "suffix":
            path = path.with_suffix(".xmp")
            path.touch()
        elif mode == "protected":
            protected = tmp_path / "Pictures" / "Lightroom"
            protected.mkdir(parents=True)
            path = protected / path.name
            path.touch()
            settings = replace(env.settings, allow_roots=(tmp_path,))
            env.service.settings = env.service.policy.settings = settings
            monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
            code = "forbidden"
        elif mode == "catalog":
            arguments["target"]["catalog_id"] += "-other"
            code = probe.SCOPE_ERROR
        arguments["path"] = arguments["target"]["path"] = str(path)
        assert (await call(env, ACTION, **arguments)).json() == bridge.error(code)
        assert not env.service.jobs


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["permit", "roots", "level", "operation", "catalog", "capability"])
async def test_claim_rechecks_policy_and_durable_references_without_rewriting_intent(
        tmp_path, catalog, mode):
    async with running(tmp_path, snapshot_probe_catalog=catalog,
                       snapshot_write_probe_allow=ALL, wait=.2) as env:
        await capability(env, catalog)
        task = asyncio.create_task(call(env, ACTION, **args(env, catalog)))
        for _ in range(100):
            await asyncio.sleep(.001)
            if "write-1" in env.service.jobs:
                break
        original = copy.deepcopy(env.service.jobs["write-1"])
        if mode == "permit":
            env.service.jobs["write-1"]["permit"]["operations"] = ["create"]
        elif mode in {"roots", "level"}:
            settings = replace(env.settings, **({"allow_roots": (tmp_path,)} if mode == "roots"
                                                else {"level": Level.READ}))
            env.service.settings = env.service.policy.settings = settings
        elif mode == "operation":
            env.service.snapshot_write_probe_allow = ("delete",)
        elif mode == "catalog":
            env.service.snapshot_probe_catalog = None
        else:
            (env.service.store.jobs / filename("cap-1")).unlink()
        refused = await poll(env)
        assert refused.status_code in {400, 403, 409, 503}
        stored = env.service.store.read(env.service.store.jobs / filename("write-1"))["job"]
        assert stored == original and not stored["claimed"]
        assert env.service.jobs["write-1"]["request"] == original["request"]
        reply = (await task).json()
        assert reply["code"] == "expired" and reply["may_have_written"] is False


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["name", "context", "literal", "target"])
async def test_idempotency_conflicts_never_replay(tmp_path, catalog, mode):
    async with running(tmp_path, snapshot_probe_catalog=catalog,
                       snapshot_write_probe_allow=ALL) as env:
        await capability(env, catalog)
        arguments = args(env, catalog)
        task, job = await claim(env, ACTION, **arguments)
        await finish(env, job, outcome(job))
        public = (await task).json()
        altered = copy.deepcopy(arguments)
        if mode == "name":
            altered["name"] += "-different"
        elif mode == "context":
            altered["call"]["context"] = "task"
        elif mode == "literal":
            altered["call"]["arguments"].append({"kind": "literal", "value": False})
        else:
            altered["target"]["photo_id"] += "-different"
        reply = (await call(env, ACTION, **altered)).json()
        assert reply == bridge.error("request_id_conflict", True)
        assert (await call(env, ACTION, **arguments)).json() == public
        assert (await poll(env)).json()["job"] is False


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["disabled", "operation", "level", "catalog"])
async def test_history_readable_but_repeat_call_still_gated(tmp_path, catalog, mode):
    async with running(tmp_path, snapshot_probe_catalog=catalog,
                       snapshot_write_probe_allow=ALL) as env:
        await capability(env, catalog)
        arguments = args(env, catalog)
        task, job = await claim(env, ACTION, **arguments)
        await finish(env, job, outcome(job))
        public = (await task).json()
    other = Path(catalog).with_name("other.lrcat")
    other.touch()
    current_catalog = str(other) if mode == "catalog" else catalog
    async with running(tmp_path, snapshot_probe_catalog=current_catalog,
                       snapshot_write_probe_allow=() if mode == "disabled" else
                       ("delete",) if mode == "operation" else ALL,
                       level=Level.READ if mode == "level" else Level.PATCH) as env:
        assert (await call(env, "result", path=env.path, request_id="write-1")).json() == public
        rejected = (await call(env, ACTION, **arguments)).json()
        code = {"disabled": "snapshot_write_probe_disabled",
                "operation": "snapshot_write_probe_forbidden",
                "level": "level_denied", "catalog": probe.SCOPE_ERROR}[mode]
        assert rejected == bridge.error(code, True)
        assert (await poll(env)).json()["job"] is False
        assert (await finish(env, job, outcome(job))).json()["code"] == "session_mismatch"


@pytest.mark.anyio
async def test_restart_cannot_reuse_old_capability_for_new_work(tmp_path, catalog):
    async with running(tmp_path, snapshot_probe_catalog=catalog,
                       snapshot_write_probe_allow=ALL) as env:
        await capability(env, catalog)
    async with running(tmp_path, snapshot_probe_catalog=catalog,
                       snapshot_write_probe_allow=ALL) as env:
        await poll(env)
        rejected = await call(env, ACTION, **args(env, catalog))
        assert rejected.json() == bridge.error(probe.GATE_ERROR)
        assert "write-1" not in env.service.jobs


@pytest.mark.anyio
@pytest.mark.parametrize("late", [False, True])
async def test_unknown_slot_no_takeover_late_ack_and_restart(tmp_path, catalog, late):
    async with running(tmp_path, snapshot_probe_catalog=catalog,
                       snapshot_write_probe_allow=ALL, wait=.06) as env:
        await capability(env, catalog)
        arguments = args(env, catalog)
        task, job = await claim(env, ACTION, **arguments)
        unknown = (await task).json()
        assert unknown == bridge.error("unknown_outcome", True, path=env.path, request_id="write-1")
        assert env.service.active == "write-1"
        assert (await call(env, ACTION, **arguments)).json() == unknown
        assert (await poll(env)).json()["job"] is False
        env.service.clock.now += 6
        assert (await poll(env, "new-generation")).json()["code"] == "session_busy"
        assert (await call(env, ACTION, **args(env, catalog, "new"))).json()["code"] == "busy"
        if late:
            env.service.snapshot_write_probe_allow = ()
            env.service.snapshot_probe_catalog = None
            assert (await finish(env, job, outcome(job))).json() == {"ok": True}
            assert env.service.active is None
    async with running(tmp_path, snapshot_probe_catalog=catalog,
                       snapshot_write_probe_allow=ALL) as env:
        assert (await poll(env)).json()["job"] is False
        rejected = await finish(env, job, outcome(job))
        assert rejected.json() == bridge.error("session_mismatch", True)
        if not late:
            assert env.service.active == "write-1" and env.service.instance == INSTANCE
            env.service.clock.now += 6
            assert (await poll(env, "new-generation")).json()["code"] == "session_busy"
            public = await call(env, "result", path=env.path, request_id="write-1")
            assert public.json() == unknown
        else:
            assert (await call(env, "result", path=env.path, request_id="write-1")).json()["ok"]


@pytest.mark.anyio
@pytest.mark.parametrize("phase", ["queued", "claimed"])
async def test_crash_left_job_becomes_unknown_never_requeued(tmp_path, catalog, phase):
    async with running(tmp_path, snapshot_probe_catalog=catalog,
                       snapshot_write_probe_allow=ALL) as env:
        await capability(env, catalog)
        task, job = await claim(env, ACTION, **args(env, catalog))
        await finish(env, job, outcome(job))
        await task
        persisted = copy.deepcopy(env.service.jobs["write-1"])
        persisted.update(state=phase, claimed=phase == "claimed", response=None)
        env.service.store.save(persisted)  # Simulate only durable crash state, no worker.
    async with running(tmp_path) as env:
        result = (await call(env, "result", path=env.path, request_id="write-1")).json()
        assert result == bridge.error("unknown_outcome", phase == "claimed",
                                      path=env.path, request_id="write-1")
        assert (await poll(env)).json()["job"] is False
        assert env.service.active == ("write-1" if phase == "claimed" else None)


@pytest.mark.anyio
async def test_expired_unclaimed_is_unwritten_and_survives_restart(tmp_path, catalog):
    async with running(tmp_path, snapshot_probe_catalog=catalog,
                       snapshot_write_probe_allow=ALL, wait=.04) as env:
        await capability(env, catalog)
        public = (await call(env, ACTION, **args(env, catalog))).json()
        assert public == bridge.error("expired", path=env.path, request_id="write-1")
    async with running(tmp_path) as env:
        assert (await call(env, "result", path=env.path, request_id="write-1")).json() == public
        assert (await poll(env)).json()["job"] is False


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["delivery", "slow-fsync", "cancel"])
async def test_all_claim_delivery_failures_are_unknown(tmp_path, catalog, monkeypatch, mode):
    timer = Clock()
    monkeypatch.setattr(bridge, "monotonic", timer)
    async with running(tmp_path, snapshot_probe_catalog=catalog,
                       snapshot_write_probe_allow=ALL) as env:
        await capability(env, catalog)
        task, job = await claim(env, ACTION, **args(env, catalog))
        if mode == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        elif mode == "delivery":
            async def fail_send(message):
                raise OSError("simulated delivery failure")
            reply = bridge.ClaimResponse({"job": job}, env.service)
            with pytest.raises(OSError):
                await reply({"type": "http"}, None, fail_send)
            await task
        else:
            # Undo only the synthetic claim to exercise delayed durable delivery.
            pending = copy.deepcopy(env.service.jobs["write-1"])
            pending.update(state="queued", claimed=False)
            env.service.persist(pending)
            original = env.service.store.save

            def delayed(value):
                original(value)
                if value["state"] == "claimed":
                    timer.now += 5
            monkeypatch.setattr(env.service.store, "save", delayed)
            assert (await poll(env)).json()["job"] is False
            await task
        stored = env.service.store.load()["write-1"]
        assert stored["state"] == "unknown" and stored["response"]["may_have_written"] is True
        assert env.service.active == "write-1"
        assert (await poll(env)).json()["job"] is False
        assert (await finish(env, job, outcome(job))).json() == {"ok": True}


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["save", "audit"])
async def test_storage_failed_retains_only_valid_observed_result(
        tmp_path, catalog, monkeypatch, mode):
    async with running(tmp_path, snapshot_probe_catalog=catalog,
                       snapshot_write_probe_allow=ALL) as env:
        await capability(env, catalog)
        arguments = args(env, catalog)
        task, job = await claim(env, ACTION, **arguments)
        clean = outcome(job)
        failing = Mock(side_effect=OSError("private exception must not leak"))
        monkeypatch.setattr(env.service.store if mode == "save" else env.service.audit,
                            "save" if mode == "save" else "append", failing)
        rejected = (await finish(env, job, clean)).json()
        assert rejected["code"] == "storage_failed" and rejected["may_have_written"] is True
        assert rejected["durable"] is False and rejected["observed_result"] == clean
        public = (await task).json()
        assert public == rejected
        assert "private exception" not in json.dumps(public)
        real = httpx.AsyncClient
        monkeypatch.setattr(bridge.httpx, "AsyncClient", lambda **kw: real(
            transport=httpx.MockTransport(lambda req: httpx.Response(503, json=public))))
        client = bridge.BridgeClient(env.settings)
        assert await client.call(ACTION, **arguments) == public
        assert await client.call("result", path=env.path, request_id="write-1") == public
        public["observed_result"]["write_probe"]["catalog_verified"] = True
        assert (await client.call(ACTION, **arguments))["code"] == "bridge_invalid_response"
        assert (await client.call("result", path=env.path, request_id="write-1"))[
            "code"] == "bridge_invalid_response"
        env.service.observed["write-1"] = public["observed_result"]
        projected = env.service.storage_failure(env.service.jobs["write-1"])
        assert projected.details["observed_result"] == bridge.error("result_invalid", True)


@pytest.mark.anyio
@pytest.mark.parametrize("exception,code", [(httpx.ReadTimeout("mock"), "bridge_timeout"),
                                           (httpx.ConnectError("mock"), "bridge_unavailable"),
                                           (RuntimeError("mock"), "bridge_internal_error")])
async def test_client_failures_are_uncertain_no_retry(
        tmp_path, catalog, monkeypatch, exception, code):
    calls = []
    real = httpx.AsyncClient

    def fail(request):
        calls.append(request)
        raise exception

    monkeypatch.setattr(bridge.httpx, "AsyncClient", lambda **kw: real(
        transport=httpx.MockTransport(fail)))
    client = bridge.BridgeClient(Settings(bridge_port=PORT))
    reply = await client.call(ACTION, path=str(Path(catalog).with_suffix(".NEF")),
                              request_id="write-1")
    assert reply == bridge.error(code, True, request_id="write-1") and len(calls) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["request", "target", "action", "both-actions", "field",
                                  "permit-missing",
                                  "permit-op", "permit-root", "permit-catalog", "result", "claimed",
                                  "baseline", "token", "protocol", "version", "epoch", "instance",
                                  "origin", "cycle", "capability-missing", "capability-not-ok"])
async def test_checksummed_tampered_journals_and_references_rejected(tmp_path, catalog, mode):
    async with running(tmp_path, snapshot_probe_catalog=catalog,
                       snapshot_write_probe_allow=ALL) as env:
        await capability(env, catalog)
        await create_origin(env, catalog)
        task, job = await claim(env, ACTION, **args(env, catalog, origin="origin"))
        await finish(env, job, outcome(job))
        await task
        path = env.service.store.jobs / filename("write-1")
        record = env.service.store.read(path)
        saved = record["job"]
        if mode == "request":
            saved["request"]["name"] += "different"
        elif mode == "target":
            saved["target"]["photo_id"] = "other"
        elif mode in {"action", "both-actions"}:
            saved["action"] = "snapshot"
            if mode == "both-actions":
                saved["request"]["action"] = "snapshot"
        elif mode == "field":
            saved["method"] = "deleteDevelopSnapshot"
        elif mode == "permit-missing":
            saved.pop("permit")
        elif mode == "permit-op":
            saved["permit"]["operations"] = ["delete"]
        elif mode == "permit-root":
            saved["permit"]["allow_roots"] = ["relative"]
        elif mode == "permit-catalog":
            saved["permit"]["catalog_id"] += "other"
        elif mode == "result":
            saved["response"]["write_probe"]["content_verified"] = True
        elif mode == "claimed":
            saved["claimed"] = False
        elif mode == "baseline":
            saved["baseline"] = {}
        elif mode == "token":
            saved["token_expires"] = 12
        elif mode == "protocol":
            saved["protocol"] = True
        elif mode == "version":
            record["version"] = True
        elif mode == "epoch":
            saved["server_epoch"] = "old"
        elif mode == "instance":
            saved["instance_id"] = "other"
        elif mode in {"origin", "cycle"}:
            for part in (saved, saved["request"], saved["response"]["write_probe"]):
                part["origin_request_id"] = "nonexistent" if mode == "origin" else "write-1"
        elif mode == "capability-missing":
            (env.service.store.jobs / filename("cap-1")).unlink()
        else:
            cap = copy.deepcopy(env.service.jobs["cap-1"])
            cap["response"] = capability_result(cap["target"], kind="nil")
            env.service.store.save(cap)
        saved["fingerprint"] = bridge.digest(saved["request"])
        record["checksum"] = bridge.digest(saved)
        env.service.store.atomic(path, record)
        with pytest.raises(OSError):
            env.service.store.load()
    with pytest.raises(OSError):
        async with running(tmp_path):
            pytest.fail("tampered write probe journal accepted")


@pytest.mark.anyio
async def test_cli_is_repeatable_default_disabled_and_never_starts_server(
        tmp_path, catalog, monkeypatch):
    started = []
    monkeypatch.setattr(bridge.uvicorn, "run", lambda app, **kw: started.append(app))
    common = ["--snapshot-probe-catalog", catalog, "--allow-root", str(Path(catalog).parent),
              "--level", "patch", "--state-dir", str(tmp_path / "state"),
              "--log-dir", str(tmp_path / "logs"), "--port", str(PORT)]
    for operations in ([], ["create", "rollback", "delete", "create"]):
        options = [item for op in operations for item in ("--snapshot-write-probe-allow", op)]
        bridge.main(common + options)
        async with started[-1].router.lifespan_context(started[-1]):
            service = started[-1].state.bridge
            assert service.snapshot_write_probe_allow == tuple(sorted(set(operations)))
            assert service.snapshot_probe_catalog == catalog
    with pytest.raises(SystemExit):
        bridge.main(common + ["--snapshot-write-probe-allow", "apply"])
    assert len(started) == 2


# P1 derivation tests intentionally use only synthetic durable records and pure
# contracts. The real worker and bridge ACK hook are integrated by the main agent.
def synthetic_request(operation="create", request_id="write-1", origin=None):
    target = {"catalog_id": "/tmp/probe/catalog.lrcat", "photo_id": "master",
              "path": "/tmp/probe/photo.NEF"}
    return {"action": ACTION, "path": target["path"], "target": target,
            "request_id": request_id, "capability_request_id": "cap-1",
            "operation": operation, "name": "PLNT|probe-cap-1|experiment",
            "origin_request_id": origin,
            "call": {"context": "catalog_write", "arguments": [
                {"kind": "name" if operation == "create" else "snapshot"}]},
            "selector": None if operation == "create" else {
                "return_index": 1, "entry_path": [1], "name_path": ["name"], "value_path": ["id"]}}


def synthetic_job(request, response=None):
    return {**copy.deepcopy(request), "request": copy.deepcopy(request),
            "fingerprint": bridge.digest(request), "protocol": 1,
            "server_epoch": "epoch", "instance_id": INSTANCE, "state": "done",
            "claimed": True, "response": response if response is not None else outcome(request),
            "baseline": None, "changes": {}, "token_expires": None, "deadline": 100,
            "permit": {"catalog_id": request["target"]["catalog_id"],
                       "allow_roots": ["/tmp/probe"], "operations": list(ALL)}}


def synthetic_jobs():
    request = synthetic_request(request_id="origin")
    cap_request = {k: request[k] for k in ("path", "target")}
    cap_request.update(action="snapshot_probe", request_id="cap-1")
    cap = synthetic_job(cap_request, capability_result(cap_request["target"]))
    cap.pop("permit")
    return {"cap-1": cap, "origin": synthetic_job(request)}


def set_listing(result, phase, *returns):
    result["write_probe"][phase]["listing"] = observation(returns)


def test_selector_cannot_borrow_name_from_sibling_to_select_user_id():
    request = synthetic_request("delete", origin="origin")
    selector = {"return_index": 1, "entry_path": [], "name_path": [1, "name"],
                "value_path": [2, "id"]}
    listing = observation((("table", [{"name": request["name"], "id": 7},
                                      {"name": "user snapshot", "id": "user-id"}]),))
    with pytest.raises(bridge.Failure, match=probe.SCOPE_ERROR):
        probe.validate_request(request | {"selector": selector})
    with pytest.raises(bridge.Failure, match=probe.SCOPE_ERROR):
        probe.selected_value(listing, selector, request["name"])
    # Even direct keys are unsafe when entry_path selects an array or the user's object.
    for entry_path in ([], [2]):
        with pytest.raises(bridge.Failure, match=probe.SCOPE_ERROR):
            probe.selected_value(listing, request["selector"] | {"entry_path": entry_path},
                                 request["name"])
    with pytest.raises(bridge.Failure, match=probe.SCOPE_ERROR):
        selector = request["selector"] | {"value_path": ["name"]}
        probe.validate_request(request | {"selector": selector})


@pytest.mark.parametrize("value", [None, False, True, [], {}, {"id": 7}, "", "\n", "same-name"])
@pytest.mark.parametrize("operation", ["delete", "rollback"])
def test_selected_identity_must_be_distinct_direct_safe_scalar(value, operation):
    request = synthetic_request(operation, origin="origin")
    result = outcome(request)
    if value == "same-name":
        value = request["name"]
    entry = {"name": request["name"], "id": value}
    set_listing(result, "before", ("table", [entry]))
    with pytest.raises(bridge.Failure, match=probe.SCOPE_ERROR):
        probe.validate_result(request, result)


@pytest.mark.parametrize("value", ["snapshot-7", 0, 0.0, 1.5, -7, probe.MAX_SAFE_INTEGER])
def test_explicit_nonstandard_keys_object_return_and_safe_scalar_allowed(value):
    request = synthetic_request("rollback", origin="origin")
    request["selector"] = {"return_index": 2, "entry_path": [], "name_path": ["label"],
                           "value_path": ["opaque"]}
    result = outcome(request)
    listing = observation((("nil", None), ("table", {"label": request["name"], "opaque": value})))
    result["write_probe"]["before"]["listing"] = listing
    probe.validate_result(request, result)
    selected = probe.selected_value(listing, request["selector"], request["name"])
    assert probe.wire_equal(selected, value)


@pytest.mark.parametrize("returns", [(), (("boolean", False),), (("nil", None),),
                                     (("boolean", True),)])
@pytest.mark.parametrize("effect", [False, True])
def test_origin_authority_comes_only_from_independent_getter_change(returns, effect):
    jobs = synthetic_jobs()
    origin = jobs["origin"]
    origin["response"] = outcome(origin, returns=returns)
    if not effect:
        set_listing(origin["response"], "after", ("table", []))
    probe.validate_job(origin)  # A valid observation receipt may be wholly effect-free.
    request = synthetic_request("delete", origin="origin")
    if effect:
        probe.validate_references(request, jobs, "epoch", INSTANCE)
        result = outcome(request)
        assert probe.validate_result_origin(request, result, jobs) is result
    else:
        with pytest.raises(bridge.Failure, match=probe.SCOPE_ERROR):
            probe.validate_references(request, jobs, "epoch", INSTANCE)
        with pytest.raises(bridge.Failure, match=probe.SCOPE_ERROR):
            probe.validate_result_origin(request, outcome(request), jobs)


@pytest.mark.parametrize("mode", ["before-error", "after-error", "invocation-error", "unknown",
                                  "claimed", "bare-error", "missing-after", "duplicate-objects",
                                  "duplicate-returns", "duplicate-fields", "nested-duplicate",
                                  "duplicate-key", "array-name-only"])
def test_origin_failed_unknown_ambiguous_or_unsupported_after_cannot_authorize(mode):
    jobs = synthetic_jobs()
    origin = jobs["origin"]
    name = origin["name"]
    entry = {"name": name, "id": 7}
    if mode.endswith("-error") and mode != "bare-error":
        origin["response"] = outcome(origin, fail=mode.removesuffix("-error"))
    elif mode in {"unknown", "claimed"}:
        origin.update(state=mode, response=bridge.error("unknown_outcome", True)
                      if mode == "unknown" else None)
    elif mode == "bare-error":
        origin["response"] = bridge.error("sdk_error", True)
    else:
        returns = {
            "missing-after": (("table", []),),
            "duplicate-objects": (("table", [entry, copy.deepcopy(entry)]),),
            "duplicate-returns": (("table", entry), ("table", copy.deepcopy(entry))),
            "duplicate-fields": (("table", [entry | {"alias": name}]),),
            "nested-duplicate": (("table", [entry | {"extra": [name]}]),),
            "duplicate-key": (("table", [entry | {name: "data"}]),),
            "array-name-only": (("table", [name, 7]),),
        }[mode]
        set_listing(origin["response"], "after", *returns)
    request = synthetic_request("delete", origin="origin")
    for check in (lambda: probe.validate_references(request, jobs, "epoch", INSTANCE),
                  lambda: probe.validate_result_origin(request, outcome(request), jobs)):
        with pytest.raises(bridge.Failure, match=probe.SCOPE_ERROR):
            check()


@pytest.mark.parametrize("where", ["key", "value", "deep-key", "deep-value", "other-return"])
def test_initial_create_cannot_claim_preexisting_name_in_any_getter_key_or_value(where):
    request = synthetic_request()
    name = request["name"]
    result = outcome(request)
    values = {"key": {name: 7}, "value": {"alias": name},
              "deep-key": {"outer": [{name: None}]}, "deep-value": {"outer": [[name]]}}
    if where == "other-return":
        set_listing(result, "before", ("table", []), ("string", name))
    else:
        set_listing(result, "before", ("table", values[where]))
    for check in (lambda: probe.validate_result(request, result),
                  lambda: probe.validate_result_origin(request, result, {})):
        with pytest.raises(bridge.Failure, match=probe.SCOPE_ERROR):
            check()


@pytest.mark.parametrize("shape", ["nested-map", "multiple-returns"])
def test_origin_searches_all_returned_trees_without_guessing_id_key(shape):
    jobs = synthetic_jobs()
    origin = jobs["origin"]
    entry = {"title": origin["name"], "handle": "new-handle", "metadata": {"empty": []}}
    request = synthetic_request("delete", origin="origin")
    selector = request["selector"]
    selector.update(name_path=["title"], value_path=["handle"])
    if shape == "nested-map":
        listing = observation((("table", {"wrapper": {"entry": entry}}),))
        selector["entry_path"] = ["wrapper", "entry"]
    else:
        listing = observation((("boolean", False), ("nil", None), ("table", entry)))
        selector.update(return_index=3, entry_path=[])
    origin["response"]["write_probe"]["after"]["listing"] = listing
    probe.validate_references(request, jobs, "epoch", INSTANCE)
    result = outcome(request)
    result["write_probe"]["before"]["listing"] = copy.deepcopy(listing)
    probe.validate_result_origin(request, result, jobs)


@pytest.mark.parametrize("where", ["key", "value", "deep", "other-return", "number-float"])
@pytest.mark.parametrize("operation", ["delete", "rollback"])
def test_transplanted_user_identity_from_root_before_is_rejected(where, operation):
    jobs = synthetic_jobs()
    root = jobs["origin"]
    value = 7 if where == "number-float" else "user-id"
    root["response"]["write_probe"]["after"]["listing"]["values"][0][0]["id"] = value
    before = {
        "key": (("table", {value: "not the probe"}),),
        "value": (("table", [{"id": value, "name": "user snapshot"}]),),
        "deep": (("table", {"one": [{"two": [value]}]}),),
        "other-return": (("table", []), ("string", value)),
        "number-float": (("table", [{"id": 7.0, "name": "user snapshot"}]),),
    }[where]
    set_listing(root["response"], "before", *before)
    request = synthetic_request(operation, origin="origin")
    result = outcome(request)
    result["write_probe"]["before"]["listing"]["values"][0][0]["id"] = value
    with pytest.raises(bridge.Failure, match=probe.SCOPE_ERROR):
        probe.validate_references(request, jobs, "epoch", INSTANCE)
    with pytest.raises(bridge.Failure, match=probe.SCOPE_ERROR):
        probe.validate_result_origin(request, result, jobs)


@pytest.mark.parametrize("boolean,number", [(False, 0), (True, 1)])
def test_root_before_identity_scan_never_conflates_boolean_and_number(boolean, number):
    jobs = synthetic_jobs()
    root = jobs["origin"]
    set_listing(root["response"], "before", ("boolean", boolean))
    root["response"]["write_probe"]["after"]["listing"]["values"][0][0]["id"] = number
    request = synthetic_request("delete", origin="origin")
    probe.validate_references(request, jobs, "epoch", INSTANCE)
    result = outcome(request)
    result["write_probe"]["before"]["listing"]["values"][0][0]["id"] = float(number)
    probe.validate_result_origin(request, result, jobs)


@pytest.mark.parametrize("operation", ALL)
@pytest.mark.parametrize("change", ["id", "extra", "removed", "nested", "bool-number",
                                    "array-object", "before-error"])
def test_actual_before_must_equal_entire_origin_after_not_just_name(operation, change):
    jobs = synthetic_jobs()
    origin_entry = jobs["origin"]["response"]["write_probe"]["after"]["listing"]["values"][0][0]
    origin_entry.update(extra="preserve", nested={"flag": False, "empty": []})
    request = synthetic_request(operation, origin="origin")
    result = outcome(request)
    entry = copy.deepcopy(origin_entry)
    if change == "id":
        entry["id"] = "user-id"
    elif change == "extra":
        entry["other"] = 1
    elif change == "removed":
        entry.pop("extra")
    elif change == "nested":
        entry["nested"]["flag"] = True
    elif change == "bool-number":
        entry["nested"]["flag"] = 0
    elif change == "array-object":
        entry["nested"]["empty"] = {}
    set_listing(result, "before", ("table", [entry]))
    if change == "before-error":
        result = outcome(request, fail="before")
    # A structurally valid receipt is not yet origin-bound; the pure hook must refuse it.
    probe.validate_result(request, result)
    with pytest.raises(bridge.Failure, match=probe.SCOPE_ERROR):
        probe.validate_result_origin(request, result, jobs)


def add_overwrite(jobs, request_id, parent, entry):
    request = synthetic_request(request_id=request_id, origin=parent)
    result = outcome(request)
    previous = jobs[parent]["response"]["write_probe"]["after"]["listing"]
    result["write_probe"]["before"]["listing"] = copy.deepcopy(previous)
    set_listing(result, "after", ("table", [entry]))
    jobs[request_id] = synthetic_job(request, result)
    return jobs[request_id]


def test_same_name_overwrite_chain_derives_latest_object_and_root_id_exclusions():
    jobs = synthetic_jobs()
    name = jobs["origin"]["name"]
    set_listing(jobs["origin"]["response"], "before", ("table", [{"name": "user", "id": 99}]))
    add_overwrite(jobs, "overwrite-1", "origin", {"name": name, "id": 8, "data": []})
    second = add_overwrite(jobs, "overwrite-2", "overwrite-1", {"name": name, "id": 9, "data": {}})
    probe.validate_references(second, jobs, "epoch", INSTANCE)
    probe.validate_result_origin(second, second["response"], jobs)
    request = synthetic_request("delete", origin="overwrite-2")
    probe.validate_references(request, jobs, "epoch", INSTANCE)
    result = outcome(request)
    result["write_probe"]["before"]["listing"] = copy.deepcopy(
        second["response"]["write_probe"]["after"]["listing"])
    unchanged_jobs, unchanged_result = copy.deepcopy(jobs), copy.deepcopy(result)
    assert probe.validate_result_origin(request, result, jobs) is result
    assert jobs == unchanged_jobs and result == unchanged_result
    second["response"]["write_probe"]["after"]["listing"]["values"][0][0]["id"] = 99
    with pytest.raises(bridge.Failure, match=probe.SCOPE_ERROR):
        probe.validate_references(request, jobs, "epoch", INSTANCE)


@pytest.mark.parametrize("mode", ["drift", "no-after-effect", "cycle", "depth", "old-generation"])
def test_origin_chain_is_finite_acyclic_and_fully_derived(mode, monkeypatch):
    jobs = synthetic_jobs()
    second = add_overwrite(jobs, "overwrite", "origin", {"name": jobs["origin"]["name"], "id": 8})
    request = synthetic_request("delete", origin="overwrite")
    if mode == "drift":
        second["response"]["write_probe"]["before"]["listing"]["values"][0][0]["id"] = 77
    elif mode == "no-after-effect":
        set_listing(second["response"], "after", ("table", []))
    elif mode == "old-generation":
        jobs["origin"]["instance_id"] = "previous-generation"
    elif mode == "depth":
        monkeypatch.setattr(bridge, "MAX_JOBS", 1)
    else:
        root = jobs["origin"]
        for part in (root, root["request"], root["response"]["write_probe"]):
            part["origin_request_id"] = "overwrite"
        root["fingerprint"] = bridge.digest(root["request"])
        set_listing(root["response"], "before", ("table", [{"name": root["name"], "id": 8}]))
    with pytest.raises(bridge.Failure, match=probe.SCOPE_ERROR):
        probe.validate_references(request, jobs, "epoch", INSTANCE)


@pytest.mark.parametrize("selector_change", [{"entry_path": [2]}, {"return_index": 2},
                                             {"name_path": ["alias"]}, {"value_path": ["missing"]}])
def test_request_selector_is_checked_against_origin_after_before_claim(selector_change):
    jobs = synthetic_jobs()
    request = synthetic_request("delete", origin="origin")
    request["selector"].update(selector_change)
    probe.validate_request(request)
    with pytest.raises(bridge.Failure, match=probe.SCOPE_ERROR):
        probe.validate_references(request, jobs, "epoch", INSTANCE)


@pytest.mark.parametrize("left,right,equal", [
    (1, 1.0, True), (0, 0.0, True), (0, -0.0, True), (False, 0, False), (True, 1.0, False),
    ([], {}, False), (None, [], False), ("1", 1, False), ([1], [1.0], True),
    ({"a": [1, {"x": 0.0}]}, {"a": [1.0, {"x": 0}]}, True),
    ({"a": [False]}, {"a": [0]}, False), ({"a": []}, {"a": {}}, False),
    ({"a": 1}, {"b": 1}, False), ([1], [1, 2], False),
])
def test_wire_equal_preserves_json_shape_but_not_numeric_spelling(left, right, equal):
    assert probe.wire_equal(left, right) is equal
    assert probe.wire_equal(right, left) is equal


@pytest.mark.parametrize("number", [2**53, -(2**53), 2**53 + 1, -(2**53 + 1),
                                    float(2**53), 1e100])
def test_unsafe_numbers_rejected_in_literals_paths_and_all_result_trees(number):
    request = synthetic_request()
    request["call"]["arguments"].append({"kind": "literal", "value": number})
    with pytest.raises(bridge.Failure):
        probe.validate_request(request)
    request = synthetic_request("delete", origin="origin")
    request["selector"]["entry_path"] = [number]
    with pytest.raises(bridge.Failure):
        probe.validate_request(request)
    request = synthetic_request()
    for phase in ("before", "after"):
        result = outcome(request)
        result["write_probe"][phase]["settings"]["unsafe"] = {"nested": [number]}
        with pytest.raises(bridge.Failure):
            probe.validate_result(request, result)
    for check in (lambda: probe.wire({"unsafe": number}),
                  lambda: probe.wire_equal(number, number)):
        with pytest.raises(bridge.Failure):
            check()


@pytest.mark.parametrize("value", [probe.MAX_SAFE_INTEGER, -probe.MAX_SAFE_INTEGER, 0.0, 1.0, 1.5])
def test_safe_numeric_boundary_literal_and_result(value):
    request = synthetic_request()
    request["call"]["arguments"].append({"kind": "literal", "value": value})
    probe.validate_request(request)
    probe.validate_result(request, outcome(request, returns=(("number", value),)))


@pytest.mark.anyio
@pytest.mark.parametrize("original,echo", [(1.0, 1), (0.0, 0), (1, 1.0), (0, 0.0)])
async def test_float_integer_echo_accepted_but_original_request_fingerprint_unchanged(
        tmp_path, catalog, monkeypatch, original, echo):
    async with running(tmp_path, snapshot_probe_catalog=catalog,
                       snapshot_write_probe_allow=ALL) as env:
        await capability(env, catalog)
        arguments = args(env, catalog)
        arguments["call"]["arguments"].append({"kind": "literal", "value": original})
        task, job = await claim(env, ACTION, **arguments)
        result = outcome(job)
        result["write_probe"]["call"]["arguments"][-1]["value"] = echo
        assert (await finish(env, job, result)).json() == {"ok": True}
        public = (await task).json()
        assert public["ok"] is True
        assert env.service.store.load()["write-1"]["fingerprint"] == bridge.digest(
            {"action": ACTION, **arguments})
        conflict = copy.deepcopy(arguments)
        conflict["call"]["arguments"][-1]["value"] = echo
        assert (await call(env, ACTION, **conflict)).json()["code"] == "request_id_conflict"
        real = httpx.AsyncClient
        monkeypatch.setattr(bridge.httpx, "AsyncClient", lambda **kw: real(
            transport=httpx.MockTransport(lambda req: httpx.Response(200, json=public))))
        assert await bridge.BridgeClient(env.settings).call(ACTION, **arguments) == public
        invalid = copy.deepcopy(result)
        invalid["write_probe"]["call"]["arguments"][-1]["value"] = bool(echo)
        with pytest.raises(bridge.Failure, match=probe.SCOPE_ERROR):
            probe.validate_result(job, invalid)


def test_done_reference_validation_rejects_actual_before_drift_on_reload():
    jobs = synthetic_jobs()
    request = synthetic_request("rollback", origin="origin")
    result = outcome(request)
    result["write_probe"]["before"]["listing"]["values"][0][0]["id"] = 88
    done = synthetic_job(request, result)
    probe.validate_job(done)  # Needs cross-record comparison, not merely exact schema.
    with pytest.raises(bridge.Failure, match=probe.SCOPE_ERROR):
        probe.validate_references(done, jobs, "epoch", INSTANCE)


@pytest.mark.parametrize("operation", ["rollback", "delete"])
@pytest.mark.parametrize("position", [0, 1])
@pytest.mark.parametrize("value", [99, 99.0, None, False, True])
def test_destructive_call_rejects_every_extra_literal(operation, position, value):
    request = synthetic_request(operation, origin="origin")
    request["call"]["arguments"].insert(position, {"kind": "literal", "value": value})
    with pytest.raises(bridge.Failure, match=probe.SCOPE_ERROR):
        probe.validate_request(request)
    with pytest.raises(bridge.Failure, match=probe.SCOPE_ERROR):
        probe.validate_job(synthetic_job(request))
    with pytest.raises(bridge.Failure, match=probe.SCOPE_ERROR):
        probe.validate_result(request, outcome(request))
    # The same explicit literal remains supported for create, not silently dropped.
    request.update(operation="create", selector=None)
    request["call"]["arguments"][1 - position] = {"kind": "name"}
    probe.validate_request(request)


@pytest.mark.parametrize("where", ["sibling", "nested-value", "other-return", "object-key",
                                   "ancestor-key", "duplicate-object", "same-object"])
def test_selected_scalar_must_be_absent_outside_unique_object_subtree(where):
    request = synthetic_request("delete", origin="origin")
    candidate = "user-id" if where in {"object-key", "ancestor-key"} else 99
    entry = {"name": request["name"], "id": 7, "revision": candidate,
             "nested": {"repeat": [candidate]}}
    selector = request["selector"] | {"value_path": ["revision"]}
    returns = (("table", [entry]),)
    if where == "sibling":
        returns = (("table", [entry, {"name": "user", "id": 99.0}]),)
    elif where == "nested-value":
        returns = (("table", [entry, {"other": {"deep": [99]}}]),)
    elif where == "other-return":
        returns += (("number", 99.0),)
    elif where == "object-key":
        returns += (("table", {candidate: "user data"}),)
    elif where == "ancestor-key":
        returns = (("table", {candidate: entry}),)
        selector["entry_path"] = [candidate]
    else:
        returns += (("table", entry if where == "same-object" else copy.deepcopy(entry)),)
    with pytest.raises(bridge.Failure, match=probe.SCOPE_ERROR):
        probe.selected_value(observation(returns), selector, request["name"])


@pytest.mark.parametrize("candidate,other", [(1, True), (0, False), ("99", 99)])
def test_selected_subtree_is_excluded_without_conflating_external_scalar_types(candidate, other):
    request = synthetic_request("rollback", origin="origin")
    entry = {"name": request["name"], "id": candidate,
             "nested": {"copies": [candidate, {"more": candidate}]}}
    listing = observation((("table", [entry, {"other": [other]}]),))
    assert probe.wire_equal(probe.selected_value(listing, request["selector"], request["name"]),
                            candidate)


@pytest.mark.anyio
@pytest.mark.parametrize("operation", ["rollback", "delete"])
@pytest.mark.parametrize("phase", ["origin-after", "actual-before"])
async def test_revision_user_id_collision_denied_at_admission_and_ack(
        tmp_path, catalog, operation, phase):
    async with running(tmp_path, snapshot_probe_catalog=catalog,
                       snapshot_write_probe_allow=ALL, wait=3) as env:
        await capability(env, catalog)
        origin_task, origin = await claim(env, ACTION, **args(env, catalog, "origin"))
        entry = {"name": origin["name"], "id": 7, "revision": 99}
        user = {"name": "new user snapshot", "id": 99}
        origin_result = outcome(origin)
        set_listing(origin_result, "after", ("table", [entry] + (
            [user] if phase == "origin-after" else [])))
        assert (await finish(env, origin, origin_result)).json() == {"ok": True}
        await origin_task
        arguments = args(env, catalog, operation=operation, origin="origin")
        arguments["selector"]["value_path"] = ["revision"]
        if phase == "actual-before":
            task, job = await claim(env, ACTION, **arguments)
        journal = {p.name: p.read_bytes() for p in env.service.store.jobs.iterdir()}
        audit = {p.name: p.read_bytes() for p in (tmp_path / "logs").iterdir()}
        if phase == "origin-after":
            refused = await call(env, ACTION, **arguments)
            assert refused.json() == bridge.error(probe.SCOPE_ERROR)
            assert "write-1" not in env.service.jobs
        else:
            invalid = outcome(job)
            set_listing(invalid, "before", ("table", [entry]), ("table", [user]))
            refused = await finish(env, job, invalid)
            assert refused.json() == bridge.error(probe.SCOPE_ERROR, True)
            assert env.service.jobs["write-1"]["state"] == "claimed"
            assert env.service.active == "write-1" and not task.done()
        assert refused.status_code == 409
        assert {p.name: p.read_bytes() for p in env.service.store.jobs.iterdir()} == journal
        assert {p.name: p.read_bytes() for p in (tmp_path / "logs").iterdir()} == audit
        if phase == "actual-before":
            assert (await finish(env, job, bridge.error(probe.SCOPE_ERROR))).json() == {"ok": True}
            assert (await task).json()["code"] == probe.SCOPE_ERROR


@pytest.mark.anyio
@pytest.mark.parametrize("operation", ["rollback", "delete"])
async def test_numeric_id_one_is_data_not_any_array_index(tmp_path, catalog, operation):
    async with running(tmp_path, snapshot_probe_catalog=catalog,
                       snapshot_write_probe_allow=ALL, wait=3) as env:
        await capability(env, catalog)
        origin_task, origin = await claim(env, ACTION, **args(env, catalog, "origin"))
        entry = {"name": origin["name"], "id": 1, "nested": {"same": [1]}}
        user = {"name": "user", "id": 99, "flags": [True, False]}
        origin_result = outcome(origin)
        # Both the root before and current listing have array indices of 1,
        # but neither has the NUMBER 1 outside the selected object's subtree.
        set_listing(origin_result, "before", ("table", [user]))
        set_listing(origin_result, "after", ("table", [entry, user]))
        assert (await finish(env, origin, origin_result)).json() == {"ok": True}
        await origin_task
        task, job = await claim(env, ACTION,
                                **args(env, catalog, operation=operation, origin="origin"))
        assert job["call"]["arguments"] == [{"kind": "snapshot"}]
        result = outcome(job)
        set_listing(result, "before", ("table", [entry, user]))
        set_listing(result, "after", ("table", [user] if operation == "delete" else [entry, user]))
        raw, _ = lua_json_roundtrip(envelope(job, result=result))
        ack = await env.client.post("/bridge/result", headers=LR | {
            "Content-Type": "application/json"}, content=raw)
        assert ack.json() == {"ok": True}
        assert (await task).json()["ok"] is True
        assert env.service.store.load()["write-1"]["response"] == result


def test_bare_failure_does_not_claim_origin_effect_and_is_preserved_by_hook():
    request = synthetic_request("delete", origin="not-a-record")
    result = bridge.error("snapshot_write_probe_scope_mismatch")
    assert probe.validate_result_origin(request, result, {}) is result


@pytest.mark.anyio
@pytest.mark.parametrize("operation", ALL)
@pytest.mark.parametrize("state", ["claimed", "unknown"])
@pytest.mark.parametrize("drift", ["id", "root-id", "nested", "bool-number", "array-object",
                                   "stale-origin"])
async def test_ack_origin_drift_is_rejected_without_journal_or_audit_changes(
        tmp_path, catalog, operation, state, drift):
    async with running(tmp_path, snapshot_probe_catalog=catalog,
                       snapshot_write_probe_allow=ALL, wait=3) as env:
        await capability(env, catalog)
        root_task, root = await claim(env, ACTION, **args(env, catalog, "origin"))
        user_entry = {"name": "existing user snapshot", "id": 99}
        root_entry = {"name": root["name"], "id": 7,
                      "metadata": {"flag": False, "empty": [], "revision": 1}}
        root_result = outcome(root)
        set_listing(root_result, "before", ("table", [user_entry]))
        set_listing(root_result, "after", ("table", [root_entry, user_entry]))
        assert (await finish(env, root, root_result)).json() == {"ok": True}
        assert (await root_task).json()["ok"] is True

        # Establish a real durable overwrite chain. Comparing only with the root
        # or merely checking its name would accept the stale-origin counterexample.
        overwrite_task, overwrite = await claim(
            env, ACTION, **args(env, catalog, "overwrite", origin="origin"))
        latest_entry = copy.deepcopy(root_entry)
        latest_entry["id"] = 8
        latest_entry["metadata"]["revision"] = 2
        overwrite_result = outcome(overwrite)
        overwrite_result["write_probe"]["before"]["listing"] = copy.deepcopy(
            root_result["write_probe"]["after"]["listing"])
        set_listing(overwrite_result, "after", ("table", [latest_entry, user_entry]))
        assert (await finish(env, overwrite, overwrite_result)).json() == {"ok": True}
        assert (await overwrite_task).json()["ok"] is True

        task, job = await claim(env, ACTION, **args(
            env, catalog, operation=operation, origin="overwrite"))
        clean = outcome(job)
        clean["write_probe"]["before"]["listing"] = copy.deepcopy(
            overwrite_result["write_probe"]["after"]["listing"])
        after_entries = ([user_entry] if operation == "delete" else
                         [latest_entry | {"id": 9} if operation == "create" else latest_entry,
                          user_entry])
        set_listing(clean, "after", ("table", copy.deepcopy(after_entries)))
        invalid = copy.deepcopy(clean)
        entry = invalid["write_probe"]["before"]["listing"]["values"][0][0]
        if drift == "id":
            entry["id"] = 88
        elif drift == "root-id":
            entry["id"] = user_entry["id"]
        elif drift == "nested":
            entry["metadata"]["revision"] = 3
        elif drift == "bool-number":
            entry["metadata"]["flag"] = 0
        elif drift == "array-object":
            entry["metadata"]["empty"] = {}
        else:
            invalid["write_probe"]["before"]["listing"]["values"][0][0] = copy.deepcopy(root_entry)
        # Root-ID drift now also collides with the current user's entry. Other
        # cases still require the cross-origin hook; no guards are patched out.
        if drift == "root-id" and operation != "create":
            with pytest.raises(bridge.Failure, match=probe.SCOPE_ERROR):
                probe.validate_result(job, invalid)
        else:
            probe.validate_result(job, invalid)
        if state == "unknown":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert env.service.jobs["write-1"]["state"] == state

        def journal_bytes():
            return {path.name: path.read_bytes() for path in env.service.store.jobs.iterdir()}

        def audit_bytes():
            return {path.name: path.read_bytes() for path in (tmp_path / "logs").iterdir()}

        journal, audit = journal_bytes(), audit_bytes()
        jobs, observed = copy.deepcopy(env.service.jobs), copy.deepcopy(env.service.observed)
        # An invalid ACK can itself be retried; neither attempt may become evidence.
        for _ in range(2):
            rejected = await finish(env, job, invalid)
            assert rejected.status_code == 409
            assert rejected.json() == bridge.error(probe.SCOPE_ERROR, True)
            assert journal_bytes() == journal and audit_bytes() == audit
            assert env.service.jobs == jobs and env.service.observed == observed
            assert env.service.store.load() == jobs
            assert env.service.active == "write-1" and not env.service.failed
            assert env.service.cache is None
            if state == "claimed":
                assert not task.done() and not env.service.events["write-1"].is_set()
        assert (await poll(env)).json()["job"] is False
        assert (await finish(env, job, clean)).json() == {"ok": True}
        public = clean | {"path": env.path, "request_id": "write-1"}
        if state == "claimed":
            assert (await task).json() == public
        assert (await call(env, "result", path=env.path, request_id="write-1")).json() == public
        assert env.service.store.load()["write-1"]["response"] == clean
        records = [r for r in audit_records(tmp_path) if r["request_id"] == "write-1"]
        assert [r["status"] for r in records] == (
            ["started", "unknown", "observed"] if state == "unknown" else ["started", "observed"])
        assert records[-1]["write_probe"] == clean["write_probe"]
        assert env.service.active is None
        assert Path(env.path).read_bytes() == Path(catalog).read_bytes() == b""


def lua_json_roundtrip(payload):
    """Run only the checked-in dependency-free codec, with no Lua startup hooks.

    stdin/stdout are the entire data channel: no SDK modules, bridge listener,
    generated Lua files, plugin initialization or network libraries are involved.
    """
    executable = shutil.which("luajit")
    assert executable is not None, "luajit is required for the pure JSON round-trip test"
    plugin = Path(__file__).resolve().parents[1] / "plugins/LRDevelopAgent.lrplugin"
    program = """
assert(import == nil and _PLUGIN == nil, 'SDK must not be present')
local Json = dofile('Json.lua')
local value = Json.decode(io.read('*a'))
local encoded = Json.encode(value)
assert(Json.encode(Json.decode(encoded)) == encoded, 'JSON round trip must be stable')
io.write(encoded)
"""
    completed = subprocess.run(
        [executable, "-e", program], cwd=plugin, env={"LC_ALL": "C"},
        input=bridge.encoded(payload), capture_output=True, timeout=10, check=False)
    assert completed.returncode == 0, completed.stderr.decode("utf-8", errors="replace")
    assert completed.stderr == b""
    decoded = bridge.decode(completed.stdout)
    assert probe.wire_equal(payload, decoded)
    return completed.stdout, decoded


@pytest.mark.anyio
@pytest.mark.parametrize("number", [1.0, 0.0])
@pytest.mark.parametrize("experiment", ["initial-create", "overwrite", "delete", "rollback"])
async def test_real_lua_json_float_roundtrip_through_ack_and_durable_origin(
        tmp_path, catalog, number, experiment):
    async with running(tmp_path, snapshot_probe_catalog=catalog,
                       snapshot_write_probe_allow=ALL, wait=3) as env:
        await capability(env, catalog)
        operation = "create" if experiment in {"initial-create", "overwrite"} else experiment
        origin = None if experiment == "initial-create" else "origin"
        entry = {"name": "PLNT|probe-cap-1|experiment", "id": number,
                 "metadata": {"numbers": [1.0, 0.0], "false": False, "nil": None,
                              "array": [], "object": {}}}
        if origin is not None:
            origin_task, origin_job = await claim(env, ACTION, **args(env, catalog, origin))
            origin_result = outcome(origin_job)
            set_listing(origin_result, "after", ("table", [entry]))
            assert (await finish(env, origin_job, origin_result)).json() == {"ok": True}
            assert (await origin_task).json()["ok"] is True
        arguments = args(env, catalog, operation=operation, origin=origin)
        if operation == "create":
            arguments["call"]["arguments"].extend({"kind": "literal", "value": value}
                                                  for value in (number, None, False, True))
        task, job = await claim(env, ACTION, **arguments)
        # First pass is the offered job. The original Python/durable literal is
        # a float, while the genuine Lua %.17g codec emits the integral spelling.
        _, lua_job = lua_json_roundtrip(job)
        if operation == "create":
            assert type(job["call"]["arguments"][1]["value"]) is float
            assert type(lua_job["call"]["arguments"][1]["value"]) is int
            assert lua_job["call"]["arguments"][1]["value"] == int(number)
        else:
            assert lua_job["call"]["arguments"] == [{"kind": "snapshot"}]
        result = outcome(lua_job, returns=(("number", number), ("nil", None),
                                          ("boolean", False), ("table", []), ("table", {})))
        if origin is not None:
            set_listing(result, "before", ("table", [copy.deepcopy(entry)]))
        set_listing(result, "after", ("table", [] if operation == "delete" else [entry]))
        wire, decoded = lua_json_roundtrip(envelope(lua_job, result=result))
        lua_result = decoded["result"]
        returned = lua_result["write_probe"]["invocation"]
        assert returned["types"] == ["number", "nil", "boolean", "table", "table"]
        assert type(returned["values"][0]) is int and returned["values"][0] == int(number)
        assert returned["values"][1] is None and returned["values"][2] is False
        assert type(returned["values"][3]) is list and returned["values"][3] == []
        assert type(returned["values"][4]) is dict and returned["values"][4] == {}
        if origin is not None:
            actual = lua_result["write_probe"]["before"]["listing"]["values"][0][0]
            assert type(actual["id"]) is int
            assert actual["metadata"]["numbers"] == [1, 0]
            assert all(type(value) is int for value in actual["metadata"]["numbers"])
            assert actual["metadata"]["false"] is False and actual["metadata"]["nil"] is None
            assert actual["metadata"]["array"] == [] and actual["metadata"]["object"] == {}
        # Send the exact Lua-encoded bytes rather than re-encoding them with httpx.
        ack = await env.client.post("/bridge/result", headers=LR | {
            "Content-Type": "application/json"}, content=wire)
        assert ack.status_code == 200 and ack.json() == {"ok": True}
        public = (await task).json()
        assert public == lua_result | {"path": env.path, "request_id": "write-1"}
        stored = env.service.store.load()["write-1"]
        assert stored["response"] == lua_result and stored["state"] == "done"
        assert stored["fingerprint"] == bridge.digest({"action": ACTION, **arguments})
        if operation == "create":
            assert type(stored["request"]["call"]["arguments"][1]["value"]) is float
            conflict = copy.deepcopy(arguments)
            conflict["call"]["arguments"][1]["value"] = int(number)
            conflicted = await call(env, ACTION, **conflict)
            assert conflicted.json() == bridge.error("request_id_conflict", True)
        else:
            assert stored["request"]["call"]["arguments"] == [{"kind": "snapshot"}]
        journal = (env.service.store.jobs / filename("write-1")).read_bytes()
        records = audit_records(tmp_path)
        assert (await finish(env, lua_job, lua_result)).json() == {"ok": True}
        assert (env.service.store.jobs / filename("write-1")).read_bytes() == journal
        assert audit_records(tmp_path) == records
        assert (await call(env, "result", path=env.path, request_id="write-1")).json() == public
        assert (await poll(env)).json()["job"] is False
        assert Path(env.path).read_bytes() == Path(catalog).read_bytes() == b""
