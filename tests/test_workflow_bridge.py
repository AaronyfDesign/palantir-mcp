"""D5 primitives: strict worker evidence, durable ledger, no high-level module dependency."""

import asyncio
import copy
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from test_bridge import (
    INSTANCE,
    Clock,
    audit_records,
    call,
    claim,
    finish,
    poll,
    prepare,
    running,
    seed,
    snapshot,
)

from palantir_mcp import bridge
from palantir_mcp.params import PARAMETERS, current_params
from palantir_mcp.settings import Level


def workflow(mode="work", **changes):
    return {"mode": mode, "session_id": "session-1", "candidate_id": "a", "version": 1} | changes


def args(env, before, mode="work", rid="work-1", params=None, **flow):
    return {"path": env.path, "request_id": rid, "expected_token": before["expected_token"],
            "params": {} if params is None else params, "workflow": workflow(mode, **flow)}


def outcome(env, job, before, backup, photo="copy-1", master=None):
    flow = job["workflow"]
    after = copy.deepcopy(before)
    after.update(photo_id=before["photo_id"] if flow["mode"] == "continue" else photo,
                 is_virtual_copy=True, expected_token="token-" + job["request_id"],
                 copy_name=before["copy_name"] if flow["mode"] == "continue"
                 else bridge.work_name(flow))
    changes = env.service.jobs[job["request_id"]]["changes"]
    after["settings"].update(changes)
    after["params"] = current_params(after["settings"])
    targets = [{"photo_id": after["photo_id"], "is_virtual_copy": True,
                "operation": "setValue", "key": bridge.SDK_NAMES[p.name]}
               for p in PARAMETERS if bridge.SDK_NAMES[p.name] in changes]
    if flow["mode"] == "version":
        targets.append({"photo_id": after["photo_id"], "is_virtual_copy": True,
                        "operation": "setRawMetadata", "key": "copyName"})
    master = master or (before if not before["is_virtual_copy"] else snapshot(env))
    return {"ok": True, "code": "ok", "changed": True, "snapshot": after,
            "source": job["target"], "backup_path": backup, "sdk_verified": True,
            "history_verified": False, "preview_verified": False,
            "evidence": {"master": bridge.target_of(master) | {
                "before": copy.deepcopy(master["settings"]),
                "after": copy.deepcopy(master["settings"])}, "write_targets": targets}}


async def commit(env, before, mode="work", rid="work-1", params=None, photo="copy-1", **flow):
    arguments = args(env, before, mode, rid, params, **flow)
    task, job = await claim(env, "work_apply", **arguments)
    backup = (await prepare(env, job, before)).json()["backup_path"]
    assert json.loads(Path(backup).read_text()) == before
    result = outcome(env, job, before, backup, photo)
    ack = await finish(env, job, result)
    assert ack.json() == {"ok": True}, ack.text
    return (await task).json(), job, result


async def observe(env, snap):
    task, job = await claim(env, "work_snapshot", target=bridge.target_of(snap))
    assert (await finish(env, job, {"ok": True, "code": "ok", "snapshot": snap})).json() == {
        "ok": True}
    return (await task).json()


@pytest.mark.parametrize("patch", [
    {"mode": "start"}, {"mode": []}, {"session_id": "UPPER"}, {"session_id": "中文"},
    {"session_id": ""}, {"session_id": "a" * 41}, {"candidate_id": "a|b"},
    {"candidate_id": "a\n"}, {"candidate_id": None}, {"version": True}, {"version": 1.0},
    {"version": -1}, {"version": 1000000}, {"extra": "injection"},
])
def test_workflow_schema(patch):
    with pytest.raises(bridge.Failure):
        bridge.validate_workflow(workflow() | patch)


@pytest.mark.parametrize("mode", ["work", "continue", "version", "replay"])
def test_workflow_schema_accepts_and_returns_original(mode):
    value = workflow(mode, version=999999, session_id="a" * 40, candidate_id="0_-a")
    assert bridge.validate_workflow(value) is value
    for key in value:
        with pytest.raises(bridge.Failure):
            bridge.validate_workflow({k: v for k, v in value.items() if k != key})


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["work", "version", "replay"])
async def test_clone_empty_patch_protocol_audit_ack_and_restart(tmp_path, mode):
    async with running(tmp_path) as env:
        before = await seed(env)
        before["settings"]["FullSDK"].update(null=None, array=[], booleans=[True, False])
        await observe(env, before)
        reply, job, result = await commit(env, before, mode)
        assert reply["changed"] is True and reply["snapshot"]["photo_id"] != before["photo_id"]
        assert reply["snapshot"]["settings"] == before["settings"]
        assert reply["snapshot"]["copy_name"] == bridge.work_name(workflow(mode))
        assert set(job) == bridge.ENVELOPE | {
            "action", "path", "expected_token", "params", "target", "workflow"}
        assert set(result) == {"ok", "code", "changed", "snapshot", "source", "backup_path",
                               "sdk_verified", "history_verified", "preview_verified", "evidence"}
        count = len(audit_records(tmp_path))
        assert (await finish(env, job, result)).json() == {"ok": True}
        assert len(audit_records(tmp_path)) == count
        assert (await call(env, "work_apply", **args(env, before, mode))).json() == reply
        records = [r for r in audit_records(tmp_path) if r["request_id"] == job["request_id"]]
        assert [r["status"] for r in records] == ["started", "prepared", "committed"]
        assert all(r["workflow"] == workflow(mode) for r in records)
        assert records[-1]["evidence"] == reply["evidence"]
        assert records[-1]["actual_target"] == bridge.target_of(reply["snapshot"]) | {
            "is_virtual_copy": True, "copy_name": reply["snapshot"]["copy_name"]}
    async with running(tmp_path) as env:
        assert (await call(env, "result", path=env.path, request_id="work-1")).json() == reply
        assert (await poll(env)).json()["job"] is False
        assert (await call(env, "work_apply", **args(env, before, mode))).json() == reply


@pytest.mark.anyio
async def test_continue_identity_candidate_and_noop(tmp_path):
    async with running(tmp_path) as env:
        before = await seed(env)
        first, _, _ = await commit(env, before)
        source = first["snapshot"]
        for change in ({"candidate_id": "b"}, {"session_id": "other"}):
            reply = await call(env, "work_apply", **args(
                env, source, "continue", "bad", {"Exposure2012": 1}, **change))
            assert reply.json()["code"] == "ownership_lost"
        reply, _, _ = await commit(env, source, "continue", "continue-1", {"Temp": 6000})
        assert reply["snapshot"]["photo_id"] == source["photo_id"]
        assert [t["key"] for t in reply["evidence"]["write_targets"]] == ["Temperature", "Tint"]
        source = reply["snapshot"]
        task, job = await claim(env, "work_apply", **args(
            env, source, "continue", "noop", {"Temp": 6000}))
        result = {"ok": True, "code": "ok", "changed": False,
                  "snapshot": source | {"expected_token": "noop-token"}}
        assert (await finish(env, job, result)).json() == {"ok": True}
        assert (await task).json()["changed"] is False
        assert "backup_path" not in env.service.jobs["noop"]


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["work", "version"])
async def test_restart_and_rename_do_not_regrant_ownership(tmp_path, mode):
    async with running(tmp_path) as env:
        reply, _, _ = await commit(env, await seed(env), mode)
    async with running(tmp_path) as env:
        renamed = reply["snapshot"] | {"copy_name": "ordinary rename", "expected_token": "fresh"}
        await observe(env, renamed)
        denied = (await call(env, "work_apply", **args(
            env, renamed, "continue", "after-restart", {"Exposure2012": 1}))).json()
        assert denied["code"] == ("immutable_version" if mode == "version" else "ownership_lost")
        assert denied["may_have_written"] is False
        if mode == "version":
            denied = (await call(env, "apply", path=env.path, request_id="legacy",
                                 expected_token="fresh", params={"Exposure2012": 1})).json()
            assert denied["code"] == "immutable_version"


@pytest.mark.anyio
@pytest.mark.parametrize("name", bridge.PROTECTED_NAMES)
async def test_python_protection_is_independent_of_worker(tmp_path, name):
    async with running(tmp_path) as env:
        reply, _, _ = await commit(env, await seed(env))
        snap = reply["snapshot"] | {"copy_name": "prefix" + name.upper() + "suffix"}
        await observe(env, snap)
        assert bridge.protected_name(snap["copy_name"])
        for action in ("apply", "work_apply"):
            arguments = args(env, snap, "continue", "protected", {"Exposure2012": 1})
            if action == "apply":
                arguments.pop("workflow")
            assert (await call(env, action, **arguments)).json()["code"] == "protected_photo"
        assert (await poll(env)).json()["job"] is False
        # Protected is readable as a clone source; only the returned clone is writable.
        clone, _, _ = await commit(env, snap, "replay", "clone", photo="copy-2")
        assert clone["snapshot"]["photo_id"] != snap["photo_id"]


@pytest.mark.anyio
@pytest.mark.parametrize("case", [
    "no-evidence", "master-write", "master-bool", "master-id", "master-path", "master-catalog",
    "master-changed", "master-before", "master-extra", "targets-object", "missing-write",
    "extra-write", "operation", "key", "extra-target", "name", "same-id", "virtual",
    "missing-backup", "false-noop",
])
async def test_evidence_and_result_reject_forgery(tmp_path, case):
    async with running(tmp_path) as env:
        before = await seed(env)
        task, job = await claim(env, "work_apply", **args(env, before, params={"Exposure2012": 1}))
        backup = (await prepare(env, job, before)).json()["backup_path"]
        good = outcome(env, job, before, backup)
        bad = copy.deepcopy(good)
        master, targets = bad["evidence"]["master"], bad["evidence"]["write_targets"]
        if case == "no-evidence":
            del bad["evidence"]
        elif case == "master-write":
            targets[0]["photo_id"] = before["photo_id"]
        elif case == "master-bool":
            targets[0]["is_virtual_copy"] = 1
        elif case in {"master-id", "master-path", "master-catalog"}:
            master[{"master-id": "photo_id", "master-path": "path",
                    "master-catalog": "catalog_id"}[case]] = "forged"
        elif case == "master-changed":
            master["after"]["FullSDK"] = {"different": True}
        elif case == "master-before":
            master["before"] = master["after"] = {"Exposure2012": 0}
        elif case == "master-extra":
            master["extra"] = True
        elif case == "targets-object":
            bad["evidence"]["write_targets"] = {}
        elif case == "missing-write":
            targets.clear()
        elif case == "extra-write":
            targets.append(targets[0])
        elif case in {"operation", "key"}:
            targets[0][case] = "forged"
        elif case == "extra-target":
            targets[0]["extra"] = True
        elif case == "name":
            bad["snapshot"]["copy_name"] = "wrong"
        elif case == "same-id":
            bad["snapshot"]["photo_id"] = before["photo_id"]
        elif case == "virtual":
            bad["snapshot"]["is_virtual_copy"] = False
        elif case == "missing-backup":
            bad["backup_path"] = "/forged"
        else:
            bad = {"ok": True, "code": "ok", "changed": False, "snapshot": before}
        assert (await finish(env, job, bad)).status_code in {400, 409}
        assert (await finish(env, job, good)).json() == {"ok": True}
        assert (await task).json()["ok"]


@pytest.mark.anyio
async def test_replay_requires_full_nested_equality_and_version_requires_seal_evidence(tmp_path):
    async with running(tmp_path) as env:
        for mode in ("version", "replay"):
            before = await seed(env)
            task, job = await claim(env, "work_apply", **args(env, before, mode, mode))
            backup = (await prepare(env, job, before)).json()["backup_path"]
            good = outcome(env, job, before, backup, photo=mode)
            bad = copy.deepcopy(good)
            if mode == "replay":
                bad["snapshot"]["settings"]["FullSDK"]["curves"][1] = 0
            else:
                bad["evidence"]["write_targets"].clear()
            assert (await finish(env, job, bad)).status_code == 409
            assert (await finish(env, job, good)).json() == {"ok": True}
            await task


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["work_apply", "work_snapshot"])
@pytest.mark.parametrize("claimed", [False, True])
async def test_unknown_expiration_restart_and_readonly_semantics(
    tmp_path, action, claimed, monkeypatch,
):
    async with running(tmp_path, wait=.02) as env:
        before = await seed(env)
        arguments = args(env, before) if action == "work_apply" else {
            "path": env.path, "target": bridge.target_of(before)}
        if claimed:
            if action == "work_apply":
                # Short timeout-model budget; readonly/queued and successful paths are untouched.
                monkeypatch.setattr(bridge, "APPLY_CLAIM_WAIT", env.service.wait_seconds)
            task, job = await claim(env, action, **arguments)
            reply = (await task).json()
            assert reply["code"] == "unknown_outcome"
            assert reply["may_have_written"] is (action == "work_apply")
        else:
            reply = (await call(env, action, **arguments)).json()
            job = env.service.jobs[reply["request_id"]]
            assert reply["code"] == "expired" and not reply["may_have_written"]
            # Simulate a crash with queued journal; uncertain work_apply is conservative.
            env.service.store.save(job | {"state": "queued", "response": None})
        assert (await poll(env)).json()["job"] is False
    async with running(tmp_path) as env:
        reply = (await call(env, "result", path=env.path, request_id=job["request_id"])).json()
        assert reply["code"] == "unknown_outcome"
        assert reply["may_have_written"] is (action == "work_apply")
        assert (await poll(env)).json()["job"] is False


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["work_apply", "work_snapshot"])
async def test_storage_failure_readonly_vs_possible_write(tmp_path, monkeypatch, action):
    async with running(tmp_path) as env:
        before = await seed(env)
        arguments = args(env, before) if action == "work_apply" else {
            "path": env.path, "target": bridge.target_of(before)}
        task, job = await claim(env, action, **arguments)

        def broken(*args):
            raise OSError("fsync failed")

        monkeypatch.setattr(bridge.os, "fsync", broken)
        if action == "work_apply":
            response = await prepare(env, job, before)
        else:
            response = await finish(env, job, {"ok": True, "code": "ok", "snapshot": before})
        assert response.status_code == 503
        assert response.json()["may_have_written"] is (action == "work_apply")
        assert (await task).json()["may_have_written"] is (action == "work_apply")


@pytest.mark.anyio
async def test_work_snapshot_target_schema_and_worker_identity(tmp_path):
    async with running(tmp_path) as env:
        before = snapshot(env)
        for target in (None, {}, [], bridge.target_of(before) | {"extra": 1},
                       bridge.target_of(before) | {"path": "/other.nef"}):
            denied = (await call(env, "work_snapshot", path=env.path, target=target)).json()
            assert denied["ok"] is False and denied["may_have_written"] is False
        task, job = await claim(env, "work_snapshot", target=bridge.target_of(before))
        assert (await prepare(env, job, before)).status_code == 409
        for snap in (before | {"photo_id": "other"}, before | {"catalog_id": "other"}):
            response = await finish(env, job, {"ok": True, "code": "ok", "snapshot": snap})
            assert response.status_code == 409
        assert (await finish(env, job, {"ok": False, "code": "sdk_error",
                                      "may_have_written": True})).status_code == 400
        assert (await finish(env, job, {"ok": True, "code": "ok", "snapshot": before})).json() == {
            "ok": True}
        assert (await task).json()["snapshot"] == before


@pytest.mark.anyio
async def test_intent_is_durable_not_in_worker_envelope_and_lazy_dispatch(tmp_path, monkeypatch):
    async with running(tmp_path) as env:
        before = await seed(env)
        body = {"action": "work_apply"} | args(env, before)
        intent = {"action": "workbench", "operation": "start", "nested": {"a": [1, 2]}}
        request = SimpleNamespace(is_disconnected=lambda: asyncio.sleep(0, result=False))
        task = asyncio.create_task(env.service.call(body, request, intent=intent))
        await asyncio.sleep(.001)
        job = (await poll(env)).json()["job"]
        assert job and "intent" not in job
        stored = env.service.store.read(env.service.store.jobs / bridge.filename(job["request_id"]))
        assert stored["job"]["intent"] == intent
        assert stored["checksum"] == bridge.digest(stored["job"])
        intent["nested"]["a"].append(3)
        assert env.service.jobs[job["request_id"]]["intent"] != intent
        with pytest.raises(bridge.Failure, match="request_id_conflict"):
            await env.service.call(body, request, intent=intent)
        assert (await finish(env, job, {"ok": False, "code": "ownership_lost",
                                      "may_have_written": False})).json() == {"ok": True}
        assert (await task)["code"] == "ownership_lost"
        seen = []

        async def dispatch(service, body, request):
            seen.append((service, body, request))
            return {"ok": True, "code": "delegated"}

        monkeypatch.setitem(sys.modules, "palantir_mcp.workbench",
                            SimpleNamespace(dispatch=dispatch))
        assert await env.service.call(intent, request) == {"ok": True, "code": "delegated"}
        assert seen == [(env.service, intent, request)]


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["work_apply", "work_snapshot"])
@pytest.mark.parametrize("failure", [httpx.ReadTimeout, httpx.ConnectError])
async def test_client_unknown_action_classification(monkeypatch, action, failure):
    async def broken(request):
        raise failure("transport unavailable")

    original = httpx.AsyncClient
    monkeypatch.setattr(bridge.httpx, "AsyncClient", lambda **kwargs: original(
        **kwargs, transport=httpx.MockTransport(broken)))
    reply = await bridge.BridgeClient(SimpleNamespace()).call(action, request_id="id")
    assert reply["may_have_written"] is (action == "work_apply")


@pytest.mark.anyio
@pytest.mark.parametrize("mode,params", [("continue", {}), ("replay", {"Exposure2012": 0}),
                                       ("work", []), ("version", {"Exposure2012": True})])
async def test_mode_specific_params_reject_before_dispatch(tmp_path, mode, params):
    async with running(tmp_path) as env:
        before = await seed(env)
        denied = await call(env, "work_apply", **args(env, before, mode, params=params))
        assert denied.json()["code"] == "invalid_params"
        assert (await poll(env)).json()["job"] is False


@pytest.mark.anyio
@pytest.mark.parametrize("level,roots,code", [(Level.READ, True, "level_denied"),
                                             (Level.PATCH, False, "root_required"),
                                             (Level.FULL, False, "root_required")])
@pytest.mark.parametrize("action", ["work_apply", "work_snapshot"])
async def test_side_effects_require_authorization(tmp_path, level, roots, code, action):
    async with running(tmp_path, level=level, roots=roots) as env:
        before = await seed(env)
        arguments = args(env, before) if action == "work_apply" else {
            "path": env.path, "target": bridge.target_of(before)}
        denied = await call(env, action, **arguments)
        assert denied.status_code == 403
        assert denied.json() == {"ok": False, "code": code, "may_have_written": False}
        assert (await poll(env)).json()["job"] is False
        assert not list(env.service.store.backups.iterdir())


@pytest.mark.anyio
@pytest.mark.parametrize("code", ["ownership_lost", "immutable_version", "master_changed"])
async def test_new_worker_errors_are_exact_ackable_results(tmp_path, code):
    async with running(tmp_path) as env:
        task, job = await claim(env, "work_apply", **args(env, await seed(env)))
        result = {"ok": False, "code": code, "may_have_written": code == "master_changed"}
        assert (await finish(env, job, result)).json() == {"ok": True}
        assert (await finish(env, job, result)).json() == {"ok": True}
        assert (await task).json()["code"] == code


@pytest.mark.anyio
async def test_noop_clone_cannot_report_source_as_new_target(tmp_path):
    async with running(tmp_path) as env:
        before = await seed(env)
        task, job = await claim(env, "work_apply", **args(env, before))
        result = {"ok": True, "code": "ok", "changed": False, "snapshot": before}
        assert (await finish(env, job, result)).json()["code"] == "false_noop"
        backup = (await prepare(env, job, before)).json()["backup_path"]
        assert (await finish(env, job, outcome(env, job, before, backup))).json() == {"ok": True}
        assert (await task).json()["changed"] is True


@pytest.mark.anyio
async def test_store_load_validates_workflow_and_checksums_intent(tmp_path):
    async with running(tmp_path) as env:
        reply, job, _ = await commit(env, await seed(env))
        original = env.service.jobs[job["request_id"]]
        env.service.store.save(original | {"workflow": workflow(version=True)})
    with pytest.raises(OSError, match="invalid tombstone"):
        async with running(tmp_path):
            pass
    store = bridge.Store(tmp_path / "state")
    try:
        store.save(original | {"intent": {"operation": "start"}})
        path = store.jobs / bridge.filename(reply["request_id"])
        record = store.read(path)
        record["job"]["intent"]["operation"] = "replay"
        store.atomic(path, record)
        with pytest.raises(OSError, match="invalid tombstone"):
            store.load()
    finally:
        store.close()


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["work", "version", "replay"])
@pytest.mark.parametrize("field", ["session_id", "candidate_id"])
@pytest.mark.parametrize("name", ["unlocked", "x-protected-y", "readonly", "do-not-edit"])
async def test_generated_work_name_rejected_before_journal_or_token_consumption(
        tmp_path, mode, field, name):
    async with running(tmp_path) as env:
        before = await seed(env)
        jobs = set(env.service.jobs)
        denied = await call(env, "work_apply", **args(env, before, mode, **{field: name}))
        assert denied.json() == {"ok": False, "code": "protected_photo", "may_have_written": False}
        assert env.service.cache[0] == before and set(env.service.jobs) == jobs
        assert (await poll(env)).json()["job"] is False
        assert not list(env.service.store.backups.iterdir())


@pytest.mark.anyio
async def test_new_name_check_preserves_old_durable_unknown_outcome(tmp_path, monkeypatch):
    async with running(tmp_path) as env:
        before = await seed(env)
        arguments = args(env, before, session_id="unlocked")
        with monkeypatch.context() as old:
            old.setattr(bridge, "protected_name", lambda name: False)
            task, job = await claim(env, "work_apply", **arguments)
        # Simulate the old clone-then-protect failure: replaying this same ID must
        # return its actual uncertainty, not a newly manufactured unwritten denial.
        result = {"ok": False, "code": "protected_photo", "may_have_written": True}
        assert (await finish(env, job, result)).json() == {"ok": True}
        reply = (await task).json()
        assert (await call(env, "work_apply", **arguments)).json() == reply
        assert reply["may_have_written"] is True
        assert (await poll(env)).json()["job"] is False


def full_settings(depth):
    value = "leaf"
    for _ in range(depth):
        value = {"Full": value}
    return value


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["work", "version", "replay"])
@pytest.mark.parametrize("case", ["400k", "depth36", "escaped"])
async def test_legal_snapshot_rejected_by_final_envelope_forecast(tmp_path, mode, case):
    async with running(tmp_path, wait=1) as env:
        before = snapshot(env)
        before["settings"]["Full"] = ("x" * 400000 if case == "400k" else
                                      "\x00" * 70000 if case == "escaped" else
                                      full_settings(36))
        # Ordinary snapshot is genuinely accepted by HTTP decode and durable store.
        task, job = await claim(env)
        assert (await finish(env, job, {"ok": True, "code": "ok", "snapshot": before})).json() == {
            "ok": True}
        assert (await task).json()["snapshot"] == before
        denied = await call(env, "work_apply", **args(env, before, mode))
        assert denied.json() == {"ok": False, "code": "result_invalid", "may_have_written": False}
        assert (await poll(env)).json()["job"] is False
        assert env.service.cache[0] == before
        assert not list(env.service.store.backups.iterdir())


@pytest.mark.anyio
async def test_full_master_depth40_and_byte_reserve_boundary(tmp_path):
    async with running(tmp_path, wait=1) as env:
        before = await seed(env)
        before["settings"]["Full"] = full_settings(35)  # master.before at depth 4 + 36
        await observe(env, before)
        reply, _, _ = await commit(env, before)
        assert reply["evidence"]["master"]["before"] == before["settings"]
        probe = snapshot(env)
        probe["settings"]["Full"] = ""
        f = workflow("version")
        def fits(size):
            probe["settings"]["Full"] = "x" * size
            try:
                bridge.work_budget(probe, f, {}, probe["settings"])
                return True
            except bridge.Failure as exc:
                assert exc.code == "result_invalid"
                return False
        low, high = 0, bridge.MAX_BODY
        while low + 1 < high:
            middle = (low + high) // 2
            if fits(middle):
                low = middle
            else:
                high = middle
        assert fits(low) and not fits(low + 1)
        probe["settings"]["Full"] = "x" * low
        projected = bridge.work_envelope(probe, f, {}, probe["settings"])
        assert len(bridge.encoded(projected)) + 3 * bridge.WORK_SETTINGS_RESERVE <= bridge.MAX_BODY
        # Real maximal escaped metadata and optional revisions were included, not
        # short dummy IDs: the forecast dominates a valid final worker response.
        assert len(bridge.encoded(projected["result"]["snapshot"]["photo_id"])) == 6 * 4096 + 2
        assert {"lastEditTime", "editCount"} <= projected["result"]["snapshot"].keys()


@pytest.mark.anyio
@pytest.mark.parametrize("level", [Level.PATCH, Level.FULL])
async def test_work_snapshot_authorized_is_not_a_write_or_prepare_action(tmp_path, level):
    async with running(tmp_path, level=level) as env:
        before = snapshot(env)
        assert "work_snapshot" in bridge.SIDE_EFFECT_ACTIONS
        assert "work_snapshot" not in bridge.WRITE_ACTIONS
        task, job = await claim(env, "work_snapshot", target=bridge.target_of(before))
        assert (await prepare(env, job, before)).json()["code"] == "not_claimed"
        assert (await finish(env, job, {"ok": True, "code": "ok", "snapshot": before})).json() == {
            "ok": True}
        assert (await task).json()["snapshot"] == before
        assert not list(env.service.store.backups.iterdir())


@pytest.mark.anyio
async def test_token_drift_prepare_ttl_and_takeover(tmp_path):
    clock = Clock()
    async with running(tmp_path, clock=clock) as env:
        before = await seed(env)
        task, job = await claim(env, "work_apply", **args(env, before))
        changed = await prepare(env, job, before | {"copy_name": "renamed"})
        assert changed.json()["code"] == "stale_snapshot"
        clock.now += 31
        assert (await prepare(env, job, before)).json()["code"] == "stale_token"
        clock.now += 6
        assert (await poll(env, INSTANCE + "-new")).json()["job"] is False
        assert (await task).json()["may_have_written"] is True
        assert (await prepare(env, job, before)).json()["code"] == "session_mismatch"
