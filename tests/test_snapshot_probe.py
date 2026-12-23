"""D9 capability-only Python contract. Synthetic worker data, never Lightroom/SDK."""

import asyncio
import copy
import json
import os
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest
from test_bridge import (
    PORT,
    apply_args,
    audit_records,
    call,
    claim,
    filename,
    finish,
    poll,
    prepare,
    running,
    seed,
    snapshot,
)

from palantir_mcp import bridge
from palantir_mcp.settings import Level, Settings

METHODS = ("createDevelopSnapshot", "getDevelopSnapshots", "applyDevelopSnapshot",
           "deleteDevelopSnapshot", "copySettingsForSnapshot", "snapshotName")
MEMBER_TYPES = ("nil", "boolean", "number", "string", "table", "function", "userdata",
                "thread", "lookup_error")
PRIVATE = "private SDK exception /private/catalog"


@pytest.fixture
def catalog(tmp_path):
    path = tmp_path.resolve() / "photos" / "discardable.lrcat"
    path.parent.mkdir(exist_ok=True)
    path.touch()
    return str(path)


def arguments(env, catalog, request_id="probe-1"):
    return {"path": env.path, "request_id": request_id,
            "target": {"catalog_id": catalog, "photo_id": "master-1", "path": env.path}}


def observation(target, *, member="createDevelopSnapshot", kind="function", call_error=False,
                returns=(), gate_version=None):
    members = dict.fromkeys(METHODS, "function")
    members[member] = kind
    status = ("not_callable" if members["getDevelopSnapshots"] != "function" else
              "call_error" if call_error else "returned")
    # v1 (no gate_version) freezes the legacy six-member recompute; v2 (gate_version=2)
    # gates on the four documented public methods only, per the approved A2 contract.
    gate_values = ([members[name] for name in bridge.PROBE_GATE_METHODS] if gate_version == 2
                   else list(members.values()))
    failed = "lookup_error" in gate_values or status == "call_error"
    available = all(value == "function" for value in gate_values)
    code = ("snapshot_probe_failed" if failed else
            "ok" if available else "snapshot_api_unavailable")
    returns = returns if status == "returned" else ()
    probe = {"phase": "capability", "target": copy.deepcopy(target), "members": members,
             "listing": {"status": status, "return_count": len(returns),
                         "types": [k for k, _ in returns],
                         "values": [v for _, v in returns]},
             "settings": {"Exposure2012": 0, "Temperature": 5500,
                          "FullSDK": {"curve": [0, 1], "enabled": True}},
             "mutation_performed": False, "content_verified": False}
    if gate_version is not None:
        probe["gate_version"] = gate_version
    return {"ok": code == "ok", "code": code, "may_have_written": False, "probe": probe}


def test_protocol_declarations():
    assert bridge.PROBE_METHODS == METHODS
    assert bridge.PROBE_ERRORS == {"snapshot_probe_disabled", "snapshot_api_unavailable",
                                    "snapshot_probe_failed"}
    assert bridge.PROBE_ERRORS <= bridge.BRIDGE_ERRORS <= bridge.KNOWN_ERRORS
    assert bridge.PROBE_ERRORS & bridge.WORKER_ERRORS == bridge.PROBE_ERRORS - {
        "snapshot_probe_disabled"}
    assert "snapshot_probe" in bridge.ACTIONS
    assert all("snapshot_probe" not in actions for actions in (
        bridge.WRITE_ACTIONS, bridge.SNAPSHOT_ACTIONS, bridge.SIDE_EFFECT_ACTIONS))


@pytest.mark.parametrize("code", sorted(bridge.PROBE_ERRORS))
def test_probe_errors_are_declared_and_sanitized(code):
    payload, status = bridge.failure_payload(bridge.Failure(code, 403, message=PRIVATE))
    assert payload == bridge.error(code) and status == 403
    assert bridge.bridge_exception(bridge.Failure(code)) == bridge.error(code)


@pytest.mark.anyio
async def test_disabled_has_no_job_and_does_not_invalidate_existing_cache(tmp_path, catalog):
    async with running(tmp_path) as env:
        await seed(env)
        cache = copy.deepcopy(env.service.cache)
        result = await call(env, "snapshot_probe", **arguments(env, catalog))
        assert result.status_code == 403
        assert result.json() == bridge.error("snapshot_probe_disabled")
        assert env.service.cache == cache and "probe-1" not in env.service.jobs
        assert (await poll(env)).json()["job"] is False


@pytest.mark.anyio
@pytest.mark.parametrize("level", list(Level))
async def test_probe_read_only_durable_once_cache_audit_and_restart(tmp_path, catalog, level):
    returns = (("nil", None), ("boolean", False), ("number", 2.5), ("string", "name"),
               ("table", {}), ("table", [{"name": "existing"}]), ("nil", None), ("nil", None))
    async with running(tmp_path, snapshot_probe_catalog=catalog, level=level) as env:
        before = await seed(env)
        args = arguments(env, catalog)
        task, job = await claim(env, "snapshot_probe", **args)
        assert set(job) == bridge.ENVELOPE | {"action", "path", "target"}
        assert job["target"] == args["target"]
        stored = env.service.store.read(env.service.store.jobs / filename("probe-1"))["job"]
        assert stored["state"] == "claimed" and stored["claimed"] is True
        assert stored["baseline"] is None and stored["token_expires"] is None
        assert env.service.cache is env.service.cache_request_id is None
        assert env.service.mask_capabilities is None
        assert (await prepare(env, job, before)).json()["code"] == "not_claimed"
        assert list(env.service.store.backups.iterdir()) == []
        assert (await poll(env)).json()["job"] is False
        reply = observation(job["target"], returns=returns)
        assert (await finish(env, job, reply)).json() == {"ok": True}
        public = (await task).json()
        assert public == reply | {"path": env.path, "request_id": "probe-1"}
        original = (env.service.store.jobs / filename("probe-1")).read_bytes()
        assert (await finish(env, job, reply)).json() == {"ok": True}
        assert (await call(env, "snapshot_probe", **args)).json() == public
        assert (env.service.store.jobs / filename("probe-1")).read_bytes() == original
        assert (await call(env, "result", path=env.path, request_id="probe-1")).json() == public
        changed = copy.deepcopy(args)
        changed["target"]["photo_id"] = "different"
        conflict = await call(env, "snapshot_probe", **changed)
        assert conflict.json()["code"] == "request_id_conflict"
        if level != Level.READ:
            assert (await call(env, "apply", **apply_args(env))).json()["code"] == "stale_token"
        records = [r for r in audit_records(tmp_path) if r["request_id"] == "probe-1"]
        assert records[0]["status"] == "started" and "code" not in records[0]
        record = records[-1]
        assert record["status"] == "observed" and record["probe"] == reply["probe"]
        assert env.service.cache is None
    # History is queryable with the opt-in disabled, but never replayed or converted to a token.
    async with running(tmp_path) as env:
        assert (await call(env, "result", path=env.path, request_id="probe-1")).json() == public
        assert (await poll(env)).json()["job"] is False
        assert env.service.cache is None
        assert (env.service.store.jobs / filename("probe-1")).read_bytes() == original


@pytest.mark.anyio
@pytest.mark.parametrize("opt_in", ["disabled", "other-catalog"])
@pytest.mark.parametrize("outcome", ["observation", "guard", "expired", "unknown"])
async def test_history_ignores_current_opt_in_without_replaying(tmp_path, catalog, opt_in, outcome):
    other = Path(catalog).with_name("other.lrcat")
    other.touch()
    current_catalog = None if opt_in == "disabled" else str(other)
    async with running(tmp_path, snapshot_probe_catalog=catalog, wait=.1) as env:
        args = arguments(env, catalog)
        if outcome == "expired":
            public = (await call(env, "snapshot_probe", **args)).json()
        else:
            task, job = await claim(env, "snapshot_probe", **args)
            if outcome != "unknown":
                clean = (observation(job["target"]) if outcome == "observation"
                         else bridge.error("protected_photo"))
                assert (await finish(env, job, clean)).json() == {"ok": True}
            public = (await task).json()
        assert public["code"] == {"observation": "ok", "guard": "protected_photo",
                                  "expired": "expired", "unknown": "unknown_outcome"}[outcome]
        path = env.service.store.jobs / filename("probe-1")
        original, logs = path.read_bytes(), audit_records(tmp_path)
        env.service.snapshot_probe_catalog = current_catalog
        assert (await call(env, "result", path=env.path, request_id="probe-1")).json() == public
        assert (await call(env, "snapshot_probe", **args)).json() == public
        assert (await poll(env)).json()["job"] is False
        assert env.service.cache is env.service.cache_request_id is None
        assert path.read_bytes() == original and audit_records(tmp_path) == logs
    async with running(tmp_path, snapshot_probe_catalog=current_catalog) as env:
        logs = audit_records(tmp_path)
        assert (await call(env, "result", path=env.path, request_id="probe-1")).json() == public
        assert (await call(env, "snapshot_probe", **args)).json() == public
        conflict = args | {"target": args["target"] | {"photo_id": "other"}}
        conflicted = await call(env, "snapshot_probe", **conflict)
        assert conflicted.json()["code"] == "request_id_conflict"
        denied = await call(env, "snapshot_probe", **arguments(env, catalog, "new-probe"))
        assert denied.json() == bridge.error("snapshot_probe_disabled" if current_catalog is None
                                              else "target_mismatch")
        assert "new-probe" not in env.service.jobs
        assert (await poll(env)).json()["job"] is False
        assert env.service.cache is env.service.cache_request_id is None
        assert path.read_bytes() == original and audit_records(tmp_path) == logs


@pytest.mark.anyio
@pytest.mark.parametrize("opt_in", ["disabled", "other-catalog"])
@pytest.mark.parametrize("late", [False, True])
async def test_claimed_probe_ack_ignores_current_opt_in(tmp_path, catalog, opt_in, late):
    other = Path(catalog).with_name("other.lrcat")
    other.touch()
    async with running(tmp_path, snapshot_probe_catalog=catalog, wait=.1) as env:
        task, job = await claim(env, "snapshot_probe", **arguments(env, catalog))
        if late:
            assert (await task).json() == bridge.error("unknown_outcome", path=env.path,
                                                      request_id="probe-1")
        env.service.snapshot_probe_catalog = None if opt_in == "disabled" else str(other)
        clean = observation(job["target"])
        assert (await finish(env, job, clean)).json() == {"ok": True}
        expected = clean | {"path": env.path, "request_id": "probe-1"}
        if not late:
            assert (await task).json() == expected
        path = env.service.store.jobs / filename("probe-1")
        original, logs = path.read_bytes(), audit_records(tmp_path)
        assert (await finish(env, job, clean)).json() == {"ok": True}
        assert (await call(env, "result", path=env.path, request_id="probe-1")).json() == expected
        assert (await poll(env)).json()["job"] is False
        assert env.service.cache is env.service.cache_request_id is None
        assert path.read_bytes() == original and audit_records(tmp_path) == logs


@pytest.mark.anyio
@pytest.mark.parametrize("member", METHODS)
@pytest.mark.parametrize("kind", MEMBER_TYPES)
async def test_each_real_member_type_observation(tmp_path, catalog, member, kind):
    async with running(tmp_path, snapshot_probe_catalog=catalog) as env:
        task, job = await claim(env, "snapshot_probe", **arguments(env, catalog))
        reply = observation(job["target"], member=member, kind=kind)
        assert (await finish(env, job, reply)).json() == {"ok": True}
        public = (await task).json()
        assert public["probe"] == reply["probe"] and public["code"] == reply["code"]
        assert audit_records(tmp_path)[-1]["status"] == "observed"
        assert env.service.cache is None


@pytest.mark.anyio
@pytest.mark.parametrize("member", ("copySettingsForSnapshot", "snapshotName"))
@pytest.mark.parametrize("kind", ("nil", "boolean", "number", "string", "table",
                                   "userdata", "thread", "lookup_error", "function"))
async def test_a2_observed_member_type_never_fails_the_probe(tmp_path, catalog, member, kind):
    async with running(tmp_path, snapshot_probe_catalog=catalog) as env:
        task, job = await claim(env, "snapshot_probe", **arguments(env, catalog))
        reply = observation(job["target"], member=member, kind=kind, gate_version=2)
        assert reply["code"] == "ok" and reply["ok"] is True
        assert (await finish(env, job, reply)).json() == {"ok": True}
        public = (await task).json()
        assert public["code"] == "ok" and public["probe"] == reply["probe"]
        assert public["probe"]["members"][member] == kind


@pytest.mark.anyio
@pytest.mark.parametrize("member", bridge.PROBE_GATE_METHODS)
@pytest.mark.parametrize("kind", ("nil", "boolean", "table"))
async def test_a2_gate_member_nonfunction_is_still_unavailable(tmp_path, catalog, member, kind):
    async with running(tmp_path, snapshot_probe_catalog=catalog) as env:
        task, job = await claim(env, "snapshot_probe", **arguments(env, catalog))
        reply = observation(job["target"], member=member, kind=kind, gate_version=2)
        assert reply["code"] == "snapshot_api_unavailable" and reply["ok"] is False
        assert (await finish(env, job, reply)).json() == {"ok": True}
        public = (await task).json()
        assert public["code"] == "snapshot_api_unavailable"
        assert public["probe"]["members"][member] == kind


@pytest.mark.anyio
async def test_a2_gate_member_lookup_error_still_fails_the_probe(tmp_path, catalog):
    async with running(tmp_path, snapshot_probe_catalog=catalog) as env:
        task, job = await claim(env, "snapshot_probe", **arguments(env, catalog))
        gate = observation(job["target"], member="deleteDevelopSnapshot", kind="lookup_error",
                           gate_version=2)
        assert gate["code"] == "snapshot_probe_failed"
        assert (await finish(env, job, gate)).json() == {"ok": True}
        public = (await task).json()
        assert public["code"] == "snapshot_probe_failed"
        assert public["probe"]["members"]["deleteDevelopSnapshot"] == "lookup_error"
        assert public["probe"]["gate_version"] == 2


@pytest.mark.anyio
async def test_a2_observed_member_lookup_error_does_not_fail_the_probe(tmp_path, catalog):
    async with running(tmp_path, snapshot_probe_catalog=catalog) as env:
        task, job = await claim(env, "snapshot_probe", **arguments(env, catalog))
        observed = observation(job["target"], member="snapshotName", kind="lookup_error",
                              gate_version=2)
        assert observed["code"] == "ok" and observed["ok"] is True
        assert (await finish(env, job, observed)).json() == {"ok": True}
        assert (await task).json()["code"] == "ok"


@pytest.mark.anyio
@pytest.mark.parametrize("value", [1, 3, True, "2", 2.0, [], {}])
async def test_a2_invalid_gate_versions_are_rejected_before_persist(tmp_path, catalog, value):
    async with running(tmp_path, snapshot_probe_catalog=catalog) as env:
        task, job = await claim(env, "snapshot_probe", **arguments(env, catalog))
        reply = observation(job["target"], gate_version=2)
        reply["probe"]["gate_version"] = value
        rejected = await finish(env, job, reply)
        assert rejected.status_code == 400
        clean = observation(job["target"], gate_version=2)
        assert (await finish(env, job, clean)).json() == {"ok": True}
        assert (await task).json()["probe"] == clean["probe"]


@pytest.mark.anyio
@pytest.mark.parametrize("code", sorted(bridge.WORKER_ERRORS - bridge.PROBE_ERRORS))
async def test_existing_guard_errors_need_no_probe(tmp_path, catalog, code):
    async with running(tmp_path, snapshot_probe_catalog=catalog) as env:
        task, job = await claim(env, "snapshot_probe", **arguments(env, catalog))
        reply = bridge.error(code)
        if code in bridge.APPLY_PREFLIGHT_ERRORS:
            original = (env.service.store.jobs / filename("probe-1")).read_bytes()
            rejected = await finish(env, job, reply)
            assert rejected.status_code == 400 and rejected.json()["code"] == "invalid_request"
            assert (env.service.store.jobs / filename("probe-1")).read_bytes() == original
            reply = bridge.error("sdk_error")  # A valid D9 guard can still finish this job.
        assert (await finish(env, job, reply)).json() == {"ok": True}
        assert (await task).json() == reply | {"path": env.path, "request_id": "probe-1"}
        assert env.service.cache is None


@pytest.mark.anyio
async def test_getter_call_failure_takes_precedence_and_drops_sdk_exception(tmp_path, catalog):
    async with running(tmp_path, snapshot_probe_catalog=catalog) as env:
        task, job = await claim(env, "snapshot_probe", **arguments(env, catalog))
        reply = observation(job["target"], kind="nil", call_error=True)
        assert reply["code"] == "snapshot_probe_failed"
        invalid = copy.deepcopy(reply)
        invalid["probe"]["listing"]["error"] = PRIVATE
        assert (await finish(env, job, invalid)).status_code == 400
        assert (await finish(env, job, reply)).json() == {"ok": True}
        assert (await task).json()["code"] == "snapshot_probe_failed"
        assert PRIVATE not in json.dumps(audit_records(tmp_path))


@pytest.mark.anyio
async def test_request_exact_schema(tmp_path, catalog):
    async with running(tmp_path, snapshot_probe_catalog=catalog) as env:
        valid = {"action": "snapshot_probe", **arguments(env, catalog)}
        malformed = [{k: v for k, v in valid.items() if k != missing} for missing in valid]
        for key in ("params", "expected_token", "workflow", "name", "phase"):
            malformed.append(valid | {key: "unexpected"})
        for key in valid["target"]:
            malformed.append(valid | {"target": {k: v for k, v in valid["target"].items()
                                                   if k != key}})
            for value in (None, 1, True, [], "", " ", "bad\nidentity"):
                malformed.append(valid | {"target": valid["target"] | {key: value}})
        malformed += [valid | {"target": valid["target"] | {"extra": "x"}},
                      valid | {"request_id": "bad/id"}, valid | {"request_id": "x" * 81}]
        for body in malformed:
            response = await env.client.post("/bridge/call", headers={"X-Palantir-Client": "mcp"},
                                             json=body)
            assert response.status_code in {400, 409}, response.text
        other = valid | {"target": valid["target"] | {"catalog_id": catalog + "other"}}
        assert (await call(env, **other)).json()["code"] == "target_mismatch"
        assert env.service.jobs == {}


@pytest.mark.parametrize("case", ["roots", "outside", "relative", "dot", "symlink", "parent-link",
                                  "hardlink", "directory", "missing", "suffix", "protected"])
def test_opt_in_catalog_policy(tmp_path, catalog, monkeypatch, case):
    roots, value = (Path(catalog).parent,), catalog
    if case == "roots":
        roots = ()
    elif case == "outside":
        roots = (tmp_path / "other",)
    elif case == "relative":
        value = "discardable.lrcat"
    elif case == "dot":
        value = str(Path(catalog).parent) + "/./discardable.lrcat"
    elif case == "symlink":
        link = Path(catalog).with_name("link.lrcat")
        link.symlink_to(catalog)
        value = str(link)
    elif case == "parent-link":
        link = tmp_path / "alias"
        link.symlink_to(Path(catalog).parent, target_is_directory=True)
        value = str(link / Path(catalog).name)
    elif case == "hardlink":
        os.link(catalog, Path(catalog).with_name("hard.lrcat"))
    elif case == "directory":
        value = str(Path(catalog).parent)
    elif case == "missing":
        value = catalog + ".missing.lrcat"
    elif case == "suffix":
        value = str(Path(catalog).with_suffix(".txt"))
        Path(value).touch()
    elif case == "protected":
        monkeypatch.setenv("HOME", str(tmp_path))
        path = tmp_path / "Pictures" / "Lightroom" / "catalog.lrcat"
        path.parent.mkdir(parents=True)
        path.touch()
        roots, value = (tmp_path,), str(path.resolve())
    with pytest.raises(ValueError, match="snapshot probe catalog"):
        bridge.create_app(Settings(allow_roots=roots), snapshot_probe_catalog=value)


@pytest.mark.anyio
@pytest.mark.parametrize("stage", ["admission", "poll"])
@pytest.mark.parametrize("change", ["roots", "catalog-link", "catalog-hardlink", "photo-link",
                                    "photo-hardlink", "binding", "disabled", "protected-photo"])
async def test_policy_rechecked_before_claim(tmp_path, catalog, monkeypatch, stage, change):
    async with running(tmp_path, snapshot_probe_catalog=catalog, wait=1) as env:
        args = arguments(env, catalog)
        await poll(env)
        task = None
        if stage == "poll":
            task = asyncio.create_task(call(env, "snapshot_probe", **args))
            for _ in range(100):
                if env.service.active:
                    break
                await asyncio.sleep(.001)
            assert env.service.active == "probe-1"
        if change == "roots":
            env.service.policy.settings = replace(env.settings, allow_roots=(tmp_path / "outside",))
        elif change in {"catalog-link", "photo-link"}:
            path = Path(catalog if change == "catalog-link" else env.path)
            real = path.with_name("real" + path.suffix)
            path.rename(real)
            path.symlink_to(real)
        elif change in {"catalog-hardlink", "photo-hardlink"}:
            path = Path(catalog if change == "catalog-hardlink" else env.path)
            os.link(path, path.with_name("other" + path.suffix))
        elif change == "binding":
            env.service.snapshot_probe_catalog = catalog + ".other"
        elif change == "disabled":
            env.service.snapshot_probe_catalog = None
        elif change == "protected-photo":
            monkeypatch.setenv("HOME", str(tmp_path / "home"))
            protected = Path.home() / "Pictures" / "Lightroom"
            protected.mkdir(parents=True)
            # Only temporary files: map the forbidden home location to the fixture photo root.
            protected.rmdir()
            protected.symlink_to(Path(env.path).parent, target_is_directory=True)
        response = await poll(env) if task else await call(env, "snapshot_probe", **args)
        assert response.status_code in {400, 403, 409}, response.text
        assert response.json()["may_have_written"] is False
        if task:
            assert env.service.jobs["probe-1"]["claimed"] is False
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        else:
            assert env.service.jobs == {}


@pytest.mark.anyio
@pytest.mark.parametrize("resource", ["catalog", "photo"])
@pytest.mark.parametrize("change", ["roots", "missing", "symlink", "hardlink", "protected"])
async def test_history_still_enforces_path_policy(tmp_path, catalog, monkeypatch, resource, change):
    async with running(tmp_path, snapshot_probe_catalog=catalog) as env:
        args = arguments(env, catalog)
        task, job = await claim(env, "snapshot_probe", **args)
        assert (await finish(env, job, observation(job["target"]))).json() == {"ok": True}
        await task
        path = env.service.store.jobs / filename("probe-1")
        original, logs = path.read_bytes(), audit_records(tmp_path)
        env.service.snapshot_probe_catalog = None
        target = Path(catalog if resource == "catalog" else env.path)
        if change == "roots":
            allowed = target.with_name("other-root")
            allowed.mkdir()
            env.service.policy.settings = replace(env.settings, allow_roots=(allowed,))
        elif change == "missing":
            target.unlink()
        elif change == "symlink":
            real = target.with_name("real" + target.suffix)
            target.rename(real)
            target.symlink_to(real)
        elif change == "hardlink":
            os.link(target, target.with_name("other" + target.suffix))
        else:
            monkeypatch.setenv("HOME", str(tmp_path / "home"))
            protected = Path.home() / "Pictures" / "Lightroom"
            protected.parent.mkdir(parents=True)
            protected.symlink_to(target.parent, target_is_directory=True)
        for response in (await call(env, "result", path=env.path, request_id="probe-1"),
                         await call(env, "snapshot_probe", **args)):
            assert response.status_code in {400, 403}, response.text
            assert response.json()["code"] in {"invalid_path", "forbidden"}
            assert "probe" not in response.json() and "observed_result" not in response.json()
        assert env.service.cache is env.service.cache_request_id is None
        assert path.read_bytes() == original and audit_records(tmp_path) == logs


@pytest.mark.anyio
@pytest.mark.parametrize("terminal", ["expired", "unknown", "late-result", "generation"])
async def test_timeout_restart_generation_and_late_ack_never_requeue(tmp_path, catalog, terminal):
    async with running(tmp_path, snapshot_probe_catalog=catalog, wait=.03) as env:
        args = arguments(env, catalog)
        if terminal == "expired":
            public = (await call(env, "snapshot_probe", **args)).json()
        else:
            task, job = await claim(env, "snapshot_probe", **args)
            public = (await task).json()
            if terminal == "late-result":
                reply = observation(job["target"])
                assert (await finish(env, job, reply)).json() == {"ok": True}
                public = (await call(env, "result", path=env.path, request_id="probe-1")).json()
            elif terminal == "generation":
                env.service.clock.now += 6
                assert (await poll(env, instance="new-generation")).json()["job"] is False
                assert (await finish(env, job, observation(job["target"]))).status_code == 409
        assert public["may_have_written"] is False
        assert public["code"] == {"expired": "expired", "late-result": "ok"}.get(
            terminal, "unknown_outcome")
        offered = await poll(env, instance="new-generation" if terminal == "generation"
                             else job["instance_id"] if terminal != "expired" else "first")
        assert offered.json()["job"] is False
    async with running(tmp_path, snapshot_probe_catalog=catalog) as env:
        assert (await call(env, "result", path=env.path, request_id="probe-1")).json() == public
        assert (await call(env, "snapshot_probe", **arguments(env, catalog))).json() == public
        assert (await poll(env)).json()["job"] is False
        assert env.service.cache is None


def invalid_results(target):
    valid = observation(target)
    bad = []
    sections = ((), ("probe",), ("probe", "target"), ("probe", "members"), ("probe", "listing"))
    for section in sections:
        node = valid
        for key in section:
            node = node[key]
        for field in (*node, "extra"):
            item = copy.deepcopy(valid)
            dest = item
            for key in section:
                dest = dest[key]
            if field == "extra":
                dest[field] = PRIVATE
            else:
                del dest[field]
            bad.append(item)
    for key, value in (("ok", 1), ("code", "snapshot_probe_failed"), ("may_have_written", True),
                       ("may_have_written", 0), ("probe", []), ("snapshot", {}),
                       ("expected_token", "token"), ("readback_mismatches", {})):
        bad.append(valid | {key: value})
    for key, value in (("phase", "mutation"), ("mutation_performed", 0), ("content_verified", True),
                       ("content_verified", 0), ("settings", []), ("members", []),
                       ("listing", []), ("target", {})):
        bad.append(valid | {"probe": valid["probe"] | {key: value}})
    for key in target:
        bad.append(valid | {"probe": valid["probe"] | {"target": target | {key: "other"}}})
    for value in ("callable", PRIVATE, None, True, {}, []):
        bad.append(valid | {"probe": valid["probe"] | {
            "members": valid["probe"]["members"] | {METHODS[0]: value}}})
    listing = valid["probe"]["listing"]
    for key, value in (("status", "ok"), ("status", "not_callable"), ("return_count", -1),
                       ("return_count", 9), ("return_count", False), ("return_count", 0.0),
                       ("types", {}), ("values", {}), ("values", [None])):
        bad.append(valid | {"probe": valid["probe"] | {"listing": listing | {key: value}}})
    for kind, value in (("nil", False), ("boolean", 1), ("number", True), ("string", 1),
                        ("table", "{}"), ("function", "fn"), ("userdata", {}), ([], None)):
        bad.append(observation(target, returns=((kind, value),)))
    for status in ("not_callable", "call_error"):
        value = observation(target, member="getDevelopSnapshots",
                            kind="nil" if status == "not_callable" else "function",
                            call_error=status == "call_error")
        value["probe"]["listing"].update(return_count=1, types=["nil"], values=[None])
        bad.append(value)
    for code in bridge.PROBE_ERRORS:
        bad.append(bridge.error(code))
    return bad


@pytest.mark.anyio
async def test_strict_results_fail_before_persist_or_audit(tmp_path, catalog):
    async with running(tmp_path, snapshot_probe_catalog=catalog, wait=3) as env:
        task, job = await claim(env, "snapshot_probe", **arguments(env, catalog))
        path = env.service.store.jobs / filename("probe-1")
        original, logs = path.read_bytes(), audit_records(tmp_path)
        for invalid in invalid_results(job["target"]):
            response = await finish(env, job, invalid)
            assert response.status_code in {400, 409}, response.text
            assert path.read_bytes() == original and audit_records(tmp_path) == logs
        assert (await finish(env, job, observation(job["target"]))).json() == {"ok": True}
        assert (await task).json()["ok"]
        assert PRIVATE not in json.dumps(audit_records(tmp_path))


@pytest.mark.parametrize("value", [float("nan"), float("inf"), (1, 2), {1: "nonstring"}, object()])
def test_only_real_json_settings_and_values(value):
    job = {"target": {"catalog_id": "/tmp/discardable.lrcat", "photo_id": "1",
                      "path": "/tmp/p.NEF"}}
    result = observation(job["target"])
    result["probe"]["settings"]["FullSDK"] = value
    with pytest.raises(bridge.Failure):
        bridge.snapshot_probe_result(job, result)


def test_wire_depth_size_and_cyclic_objects():
    job = {"target": {"catalog_id": "/tmp/discardable.lrcat", "photo_id": "1",
                      "path": "/tmp/p.NEF"}}
    for mode in ("size", "depth", "cycle"):
        result = observation(job["target"])
        settings = result["probe"]["settings"]
        if mode == "size":
            settings["large"] = "x" * bridge.MAX_BODY
        elif mode == "cycle":
            settings["self"] = settings
        else:
            node = settings
            for _ in range(bridge.WIRE_DEPTH):
                node["deep"] = {}
                node = node["deep"]
        with pytest.raises(bridge.Failure):
            bridge.snapshot_probe_result(job, result)


@pytest.mark.anyio
@pytest.mark.parametrize("tamper", ["request", "target", "response", "field", "baseline", "token",
                                    "unclaimed", "response-state", "protocol", "version",
                                    "action", "relative-catalog"])
async def test_store_load_revalidates_probe_jobs_and_responses(tmp_path, catalog, tamper):
    async with running(tmp_path, snapshot_probe_catalog=catalog) as env:
        task, job = await claim(env, "snapshot_probe", **arguments(env, catalog))
        assert (await finish(env, job, observation(job["target"]))).json() == {"ok": True}
        await task
        path = env.service.store.jobs / filename("probe-1")
        record = env.service.store.read(path)
        stored = record["job"]
        if tamper == "request":
            stored["request"]["target"]["photo_id"] = "other"
        elif tamper == "target":
            stored["target"]["photo_id"] = "other"
        elif tamper == "response":
            stored["response"]["probe"]["content_verified"] = True
        elif tamper == "field":
            stored["expected_token"] = "forbidden"
        elif tamper == "baseline":
            stored["baseline"] = snapshot(env)
        elif tamper == "token":
            stored["token_expires"] = 99
        elif tamper == "unclaimed":
            stored["claimed"] = False
        elif tamper == "response-state":
            stored["state"] = "queued"
        elif tamper == "protocol":
            stored["protocol"] = True
        elif tamper == "action":
            stored["action"] = "snapshot"
        elif tamper == "relative-catalog":
            stored["request"]["target"]["catalog_id"] = "relative.lrcat"
            stored["target"]["catalog_id"] = "relative.lrcat"
            stored["response"]["probe"]["target"]["catalog_id"] = "relative.lrcat"
        else:
            record["version"] = True
        stored["fingerprint"] = bridge.digest(stored["request"])
        record["checksum"] = bridge.digest(stored)
        env.service.store.atomic(path, record)
    with pytest.raises(OSError, match="invalid tombstone"):
        async with running(tmp_path):
            pytest.fail("invalid probe journal admitted")


@pytest.mark.anyio
async def test_public_projection_and_client_validate_independently(tmp_path, catalog, monkeypatch):
    async with running(tmp_path, snapshot_probe_catalog=catalog) as env:
        args = arguments(env, catalog)
        job = {"action": "snapshot_probe", "target": args["target"]}
        clean = observation(args["target"])
        client = bridge.BridgeClient(env.settings)
        payload = clean | {"path": env.path, "request_id": "probe-1"}
        real_client = httpx.AsyncClient
        current = payload
        monkeypatch.setattr(bridge.httpx, "AsyncClient", lambda **kwargs: real_client(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json=current))))
        assert await client.call("snapshot_probe", **args) == payload
        assert await client.call("result", path=env.path, request_id="probe-1") == payload
        for invalid in invalid_results(args["target"]):
            assert bridge.public_job_result(job, invalid) == bridge.error("result_invalid")
            current = invalid | {"path": env.path, "request_id": "probe-1"}
            # Bare preflight errors are valid client responses; only worker ACK needs evidence.
            if "probe" not in invalid and invalid.get("code") == "snapshot_probe_disabled":
                continue
            result = await client.call("snapshot_probe", **args)
            assert result["code"] == "bridge_invalid_response", result
        current = payload | {"probe": clean["probe"] | {"content_verified": True}}
        assert (await client.call("result", path=env.path, request_id="probe-1"))[
            "code"] == "bridge_invalid_response"


@pytest.mark.anyio
@pytest.mark.parametrize("code", sorted(bridge.PROBE_ERRORS))
@pytest.mark.parametrize("written", [False, True])
@pytest.mark.parametrize("storage_failed", [False, True])
@pytest.mark.parametrize("backup", [False, True])
async def test_result_does_not_infer_probe_from_business_error_code(
        tmp_path, code, written, storage_failed, backup, monkeypatch):
    client = bridge.BridgeClient(Settings())
    args = {"path": str(tmp_path / "old.NEF"), "request_id": "old-business-failure"}
    clean = bridge.error(code, written)
    payload = clean | args
    if storage_failed:
        payload = bridge.error("storage_failed", written, **args, durable=False,
                               observed_result=clean)
    if backup:
        payload["backup_path"] = str(tmp_path / "backup.json")
    real_client = httpx.AsyncClient
    monkeypatch.setattr(bridge.httpx, "AsyncClient", lambda **kwargs: real_client(
        transport=httpx.MockTransport(lambda request: httpx.Response(
            503 if storage_failed else 200, json=payload))))
    assert await client.call("result", **args) == payload


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["snapshot", "apply"])
@pytest.mark.parametrize("code", sorted(bridge.PROBE_ERRORS & bridge.WORKER_ERRORS))
async def test_nonprobe_failure_survives_store_restart_and_client_result(
        tmp_path, action, code, monkeypatch):
    async with running(tmp_path) as env:
        if action == "apply":
            before = await seed(env)
            args = apply_args(env)
        else:
            args = {"path": env.path}
        task, job = await claim(env, action, **args)
        if action == "apply":
            assert (await prepare(env, job, before)).status_code == 200
        clean = bridge.error(code, action == "apply")
        assert (await finish(env, job, clean)).json() == {"ok": True}
        public = (await task).json()
        assert {k: public[k] for k in clean} == clean and "probe" not in public
        path = env.service.store.jobs / filename(job["request_id"])
        original = path.read_bytes()
    async with running(tmp_path) as env:
        query = {"path": env.path, "request_id": job["request_id"]}
        assert (await call(env, "result", **query)).json() == public
        client = bridge.BridgeClient(replace(env.settings, bridge_port=PORT))
        real_client = httpx.AsyncClient
        monkeypatch.setattr(bridge.httpx, "AsyncClient", lambda **kwargs: real_client(
            transport=httpx.ASGITransport(app=env.app)))
        assert await client.call("result", **query) == public
        assert path.read_bytes() == original
        assert (await poll(env)).json()["job"] is False
        assert env.service.cache is None


@pytest.mark.anyio
@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("tamper", [None, "flag", "target", "shape"])
async def test_result_validates_actual_probe_evidence_even_with_old_code(
        tmp_path, catalog, monkeypatch, nested, tamper):
    async with running(tmp_path) as env:
        args = {"path": env.path, "request_id": "probe-1"}
        clean = observation(arguments(env, catalog)["target"])
        if tamper == "flag":
            clean["probe"]["content_verified"] = True
        elif tamper == "target":
            clean["probe"]["target"]["path"] += ".other"
        elif tamper == "shape":
            clean["probe"] = None
        if tamper:
            clean.update(ok=False, code="protected_photo")
        payload = (bridge.error("storage_failed", durable=False, observed_result=clean)
                   if nested else clean) | args
        real_client = httpx.AsyncClient
        monkeypatch.setattr(bridge.httpx, "AsyncClient", lambda **kwargs: real_client(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload))))
        result = await bridge.BridgeClient(env.settings).call("result", **args)
        assert result == (bridge.error("bridge_invalid_response", True, request_id="probe-1")
                          if tamper else payload)


@pytest.mark.anyio
async def test_cli_passes_catalog_keyword(tmp_path, catalog, monkeypatch):
    seen = []
    monkeypatch.setattr(bridge.uvicorn, "run", lambda app, **kwargs: seen.append((app, kwargs)))
    bridge.main(["--snapshot-probe-catalog", catalog, "--allow-root", str(Path(catalog).parent),
                 "--state-dir", str(tmp_path / "state"), "--log-dir", str(tmp_path / "logs"),
                 "--port", str(PORT)])
    app, options = seen[0]
    assert options["host"] == "127.0.0.1" and options["proxy_headers"] is False
    assert not (tmp_path / "state").exists()
    async with app.router.lifespan_context(app):
        assert app.state.bridge.snapshot_probe_catalog == catalog


@pytest.mark.anyio
@pytest.mark.parametrize("opt_in", ["same-catalog", "disabled", "other-catalog"])
async def test_storage_failure_retains_only_valid_observation(
        tmp_path, catalog, monkeypatch, opt_in):
    async with running(tmp_path, snapshot_probe_catalog=catalog) as env:
        task, job = await claim(env, "snapshot_probe", **arguments(env, catalog))
        clean = observation(job["target"])

        def fail_save(*args, **kwargs):
            if opt_in == "disabled":
                env.service.snapshot_probe_catalog = None
            elif opt_in == "other-catalog":
                other = Path(catalog).with_name("other.lrcat")
                other.touch()
                env.service.snapshot_probe_catalog = str(other)
            raise OSError(PRIVATE)

        save = Mock(side_effect=fail_save)
        monkeypatch.setattr(env.service.store, "save", save)
        failed = (await finish(env, job, clean)).json()
        assert failed["code"] == "storage_failed" and failed["may_have_written"] is False
        assert failed["observed_result"] == clean and failed["durable"] is False
        returned = (await task).json()
        assert returned["code"] == "storage_failed" and returned["may_have_written"] is False
        assert returned["observed_result"] == clean
        assert (await call(env, "result", path=env.path, request_id="probe-1")).json() == returned
        assert env.service.cache is None
        assert PRIVATE not in json.dumps(returned)
