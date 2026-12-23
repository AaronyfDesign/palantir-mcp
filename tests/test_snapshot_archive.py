"""Offline archive contract tests: real journal/ASGI, synthetic SDK, no Lightroom."""

import asyncio
import copy
import hashlib
import json
import stat
import threading
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_bridge import (
    INSTANCE,
    LR,
    MCP,
    audit_records,
    call,
    claim,
    finish,
    poll,
    prepare,
    running,
    seed,
)
from test_params import A_RANGES, C_RANGES, LUA_RANGES
from test_workbench import body as work_body
from test_workbench import inspect, mutate, send, start
from test_workflow_bridge import outcome

from palantir_mcp import bridge, snapshot_timing_probe, workbench
from palantir_mcp import snapshot_archive as archive
from palantir_mcp.params import MAX_PLAN_ITEMS, PARAMETERS, current_params
from palantir_mcp.settings import Level

RECORD_KEYS = {
    "session_id", "candidate_id", "version", "kind", "immutable", "operation",
    "apply_request_id", "archive_request_id", "parent_job_checksum", "target", "name",
    "summary", "recorded_at", "dispatch_state", "blockers", "catalog_write_performed",
    "content_verified", "creation_authorized", "ownership_granted",
}
FLAGS = ("catalog_write_performed", "content_verified", "creation_authorized", "ownership_granted")
# Independent scalar oracle, split into legal requests; repeat exposure to check
# exact decimal rendering in both batches without relaxing the production limit.
SCALAR_RANGES = (*LUA_RANGES, *A_RANGES, *C_RANGES)
SCALAR_BATCHES = (SCALAR_RANGES[:64], (SCALAR_RANGES[0], *SCALAR_RANGES[64:]))


def options(operation="archives", path="/photos/a.NEF", **changes):
    values = {"action": "workbench", "operation": operation, "path": path}
    if operation != "result":
        values["session_id"] = "s"
    if operation == "archives":
        values.update(limit=10, offset=0)
    else:
        values["request_id"] = "archive-1"
    if operation == "archive_plan":
        values["apply_request_id"] = "edit"
    return values | changes


def indexed(jobs):
    ledger = workbench.Ledger(copy.deepcopy(jobs))
    archive.validate_references(ledger)
    return ledger


def local_job(entry, rid="archive-1"):
    """Construct the public fixture independently of the implementation's job builder."""
    request = options("archive_plan", entry["job"]["path"], session_id=entry["session_id"],
                      apply_request_id=entry["job"]["request_id"], request_id=rid)
    record = archive.describe(entry) | {
        "archive_request_id": rid, "recorded_at": "2026-11-20T00:00:00+00:00"}
    return {"action": "work_archive_intent", "request_id": rid, "path": request["path"],
            "request": request, "fingerprint": bridge.digest(request), "state": "done",
            "claimed": False, "server_epoch": "old-offline-epoch", "instance_id": None,
            "archive_binding": {"schema_version": 1, "parent_job_checksum": bridge.digest(
                entry["job"]), "recorded_at": record["recorded_at"]},
            "response": {"ok": True, "code": "ok", "path": request["path"],
                         "request_id": rid, "archive": record}}


@pytest.fixture
async def history(tmp_path):
    async with running(tmp_path) as env:
        first = await start(env)
        await mutate(env, "edit", first["snapshot"], params={"Temp": 6000, "Exposure2012": 0.75})
        yield env, indexed(env.service.store.load())


def test_fixed_api_and_multisentinel_detection():
    assert archive.LOCAL_ACTION == "work_archive_intent"
    assert archive.ERRORS == {"archive_not_allowed", "archive_conflict"}
    for value in ({"action": archive.LOCAL_ACTION}, {"archive_binding": None},
                  {"action": "snapshot", "request": {"operation": "archive_plan"}},
                  {"action": "snapshot", "response": {"archive": None}}):
        assert archive.is_record(value)
    for value in (None, [], {}, {"action": "work_apply"}, {"response": []}, {"request": []}):
        assert archive.is_record(value) is False


@pytest.mark.parametrize("operation", ["archive_plan", "archives", "result"])
def test_options_required_exact_and_no_sdk_fields(operation):
    body = options(operation)
    assert archive.validate_options(body) is body
    for key in body.keys() - {"action"}:
        with pytest.raises(bridge.Failure):
            archive.validate_options({k: v for k, v in body.items() if k != key})
    for key in ("snapshot", "settings", "expected_token", "version", "workflow", "params",
                "candidate_id", "sdk_verified", "catalog_write_performed"):
        with pytest.raises(bridge.Failure):
            archive.validate_options(body | {key: None})
    if operation == "archive_plan":
        for key in ("name", "target", "limit", "offset"):
            with pytest.raises(bridge.Failure):
                archive.validate_options(body | {key: None})


@pytest.mark.parametrize("key", ["limit", "offset"])
@pytest.mark.parametrize("value", [True, False, None, 1.0, "1", [], {}, -1, 4097])
def test_strict_pagination(key, value):
    with pytest.raises(bridge.Failure):
        archive.validate_options(options(**{key: value}))


@pytest.mark.parametrize("filters", [
    {"name": "n"}, {"target": {}}, {"apply_request_id": "x", "name": "n"},
    {"apply_request_id": "x", "target": {}}, {"name": None, "target": {}},
    {"apply_request_id": "x", "name": "n", "target": {}},
    {"apply_request_id": None}, {"apply_request_id": "bad\n"},
    {"name": "n", "target": {"catalog_id": "c", "photo_id": "p", "path": "relative"}},
    {"name": "n", "target": {"catalog_id": "c", "photo_id": "p", "path": "/other.NEF"}},
    {"name": "n", "target": {"catalog_id": "c", "photo_id": "p", "path": "/photos/a.NEF",
                               "settings": {}}},
])
def test_invalid_filters(filters):
    with pytest.raises(bridge.Failure):
        archive.validate_options(options(**filters))


@pytest.mark.parametrize("value", [None, [], {}, {"operation": []},
                                    options(path="relative"), options(path="/bad\0"),
                                    options(session_id="UPPER"), options(action="apply"),
                                    options("archive_plan", request_id="edit")])
def test_invalid_request_shapes(value):
    with pytest.raises(bridge.Failure):
        archive.validate_options(value)


@pytest.mark.anyio
async def test_real_parent_summary_white_balance_and_detached_records(history):
    env, ledger = history
    entry = ledger.entries["edit"]
    record = archive.describe(entry)
    assert set(record) == RECORD_KEYS
    assert record["summary"] == "Exposure2012=0.75,Temp=6000,Tint=0"
    assert record["name"] == "PLNT|s|main:v000001|" + record["summary"]
    assert record["target"] == bridge.target_of(entry["snapshot"])
    assert record["parent_job_checksum"] == bridge.digest(entry["job"])
    assert record["archive_request_id"] is record["recorded_at"] is None
    assert record["blockers"] == ["blocked_on_probe"]
    assert all(record[key] is False for key in FLAGS)
    assert archive.describe(ledger.entries["start"])["summary"] == "inherit"
    record["target"]["photo_id"] = "not-the-parent"
    assert entry["snapshot"]["photo_id"] != "not-the-parent"
    assert not {"settings", "expected_token", "sdk_verified"} & record.keys()
    assert (await poll(env)).json()["job"] is False


@pytest.mark.anyio
async def test_full_history_noop_clone_inherit_sort_filter_and_pagination(history):
    env, ledger = history
    edited = ledger.entries["edit"]["snapshot"]
    sealed = await mutate(env, "version", edited)
    await mutate(env, "candidate", sealed["snapshot"], candidate_id="a", source_version=2)
    source = (await inspect(env, sealed["snapshot"], version=2))["snapshot"]
    replayed = await mutate(env, "replay", source, candidate_id="z", source_version=2)
    task, job = await claim(env, **work_body("edit", env.path, request_id="noop",
        candidate_id="z", params={"Exposure2012": 0.75},
        expected_token=replayed["snapshot"]["expected_token"]))
    noop = {"ok": True, "code": "ok", "changed": False,
            "snapshot": replayed["snapshot"] | {"expected_token": "noop-token"}}
    assert (await finish(env, job, noop)).json() == {"ok": True}
    assert (await task).json()["changed"] is False
    ledger = indexed(env.service.store.load())
    result = archive.query(ledger, options(path=env.path))
    assert result["total"] == 6
    assert [(r["candidate_id"], r["version"]) for r in result["archives"]] == [
        ("a", 0), ("main", 0), ("main", 1), ("main", 2), ("z", 0), ("z", 1)]
    assert result["archives"][-1]["blockers"] == ["blocked_on_probe", "noop_evidence_required"]
    assert result["archives"][-2]["summary"] == "inherit"
    assert result["archives"][3]["blockers"] == [
        "blocked_on_probe", "immutable_version", "protected_photo"]
    for limit, offset in ((1, 0), (2, 2), (100, 4096)):
        page = archive.query(ledger, options(path=env.path, limit=limit, offset=offset))
        assert page["archives"] == result["archives"][offset:offset + limit]
        assert page["total"] == 6
    for record in result["archives"]:
        for filters in ({"apply_request_id": record["apply_request_id"]},
                        {"name": record["name"], "target": record["target"]}):
            assert archive.query(ledger, options(path=env.path, **filters))["archives"] == [record]
    assert archive.query(ledger, options(path=env.path, apply_request_id="absent"))["total"] == 0
    response = archive.create_plan(env.service, ledger, options(
        "archive_plan", env.path, apply_request_id="noop"))
    assert response["archive"]["summary"] == "noop"
    assert response["archive"]["blockers"] == ["blocked_on_probe", "noop_evidence_required"]


@pytest.fixture
async def archive_history(history):
    env, ledger = history
    edited = ledger.entries["edit"]["snapshot"]
    await mutate(env, "version", edited, request_id="sealed-1")
    fresh = (await inspect(env, edited))["snapshot"]
    sealed = await mutate(env, "version", fresh, request_id="sealed-2")
    await mutate(env, "candidate", sealed["snapshot"], candidate_id="branch", source_version=3)
    fresh = (await inspect(env, sealed["snapshot"], version=3))["snapshot"]
    await mutate(env, "replay", fresh, candidate_id="restored", source_version=3)
    # A different session may legitimately start from an already known virtual source.
    fresh = (await inspect(env, sealed["snapshot"], version=3))["snapshot"]
    await mutate(env, "start", fresh, session_id="other", request_id="other-start")
    return env, env.service.store.load()


def reject_history_at_boundary(env, jobs, parent_id, boundary, monkeypatch):
    """Exercise C admission, off-page queries and actual rechecksummed Store reloads."""
    ledger = workbench.Ledger(jobs)  # Legacy D5 alone must keep its existing contract.
    entry = ledger.entries[parent_id]
    if boundary == "load":
        child = local_job(entry)
        assert archive.validate_job(child) is child
        for job in (*jobs.values(), child):
            env.service.store.save(job)
        with pytest.raises(OSError):
            env.service.store.load()
        return
    if boundary == "query":
        with pytest.raises(bridge.Failure):
            archive.query(ledger, options(path=env.path, session_id=entry["session_id"],
                                         apply_request_id=parent_id, offset=4096))
    else:
        admit, persist = Mock(), Mock()
        monkeypatch.setattr(env.service.store, "admit", admit)
        monkeypatch.setattr(env.service, "persist", persist)
        with pytest.raises(bridge.Failure):
            archive.create_plan(env.service, ledger, options(
                "archive_plan", env.path, session_id=entry["session_id"],
                apply_request_id=parent_id))
        admit.assert_not_called()
        persist.assert_not_called()
    assert ledger.archive_intents == {}


@pytest.mark.anyio
@pytest.mark.parametrize("boundary", ["plan", "query", "load"])
@pytest.mark.parametrize("parent_id", ["candidate", "replay", "other-start"])
@pytest.mark.parametrize("occupied_id", ["start", "sealed-1"])
async def test_history_rejects_reused_creator_target(
    archive_history, monkeypatch, boundary, parent_id, occupied_id,
):
    env, jobs = archive_history
    jobs[parent_id]["response"]["snapshot"]["photo_id"] = (
        jobs[occupied_id]["response"]["snapshot"]["photo_id"])
    # Each receipt is individually well-formed: only cross-record identity is forged.
    ledger = workbench.Ledger(jobs)
    assert archive.validate_parent(ledger.entries[parent_id])
    reject_history_at_boundary(env, jobs, parent_id, boundary, monkeypatch)


@pytest.mark.anyio
@pytest.mark.parametrize("boundary", ["plan", "query", "load"])
@pytest.mark.parametrize("ancestor_id", ["start", "edit", "sealed-2", "replay", "other-start"])
async def test_history_rejects_unreferenced_success_evidence(
    archive_history, monkeypatch, boundary, ancestor_id,
):
    env, jobs = archive_history
    parent_before = bridge.encoded(jobs["candidate"])
    jobs[ancestor_id]["response"]["sdk_verified"] = False
    assert bridge.encoded(jobs["candidate"]) == parent_before
    reject_history_at_boundary(env, jobs, "candidate", boundary, monkeypatch)


@pytest.mark.anyio
@pytest.mark.parametrize("boundary", ["plan", "query", "load"])
@pytest.mark.parametrize("changed_id", ["edit", "sealed-1", "candidate", "replay", "other-start"])
async def test_history_rejects_unrelated_master_identity(
    archive_history, monkeypatch, boundary, changed_id,
):
    env, jobs = archive_history
    jobs[changed_id]["response"]["evidence"]["master"]["photo_id"] = "unrelated-master"
    ledger = workbench.Ledger(jobs)
    assert archive.validate_parent(ledger.entries[changed_id])
    reject_history_at_boundary(env, jobs, "candidate", boundary, monkeypatch)


@pytest.mark.anyio
async def test_history_without_archive_keeps_legacy_ledger_validation(history, monkeypatch):
    _, original = history
    jobs = copy.deepcopy(original.jobs)
    jobs["start"]["response"]["sdk_verified"] = False
    forbidden = Mock(side_effect=AssertionError("legacy D5 must not run archive validation"))
    monkeypatch.setattr(archive, "validate_parent", forbidden)
    ledger = workbench.Ledger(jobs)
    archive.validate_references(ledger)
    assert ledger.entries.keys() == {"start", "edit"}
    assert ledger.archive_intents == {}
    forbidden.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("planned", [False, True])
async def test_history_all_entries_once_on_explicit_validation(history, monkeypatch, planned):
    _, ledger = history
    if planned:
        ledger.jobs["archive-1"] = local_job(ledger.entries["edit"])
    check = Mock(wraps=archive.validate_parent)
    monkeypatch.setattr(archive, "validate_parent", check)
    archive.validate_references(ledger, require_history=True)
    assert [call.args[0]["job"]["request_id"] for call in check.call_args_list] == list(
        ledger.entries)


@pytest.mark.anyio
async def test_history_allows_foreign_virtual_source_and_noop_before_changed_edit(tmp_path):
    from test_bridge import snapshot
    from test_workflow_bridge import observe

    async with running(tmp_path) as env:
        foreign = snapshot(env) | {"photo_id": "foreign-vc", "is_virtual_copy": True,
                                   "copy_name": "User copy"}
        await observe(env, foreign)
        first = await mutate(env, "start", foreign)
        task, job = await claim(env, **work_body("edit", env.path, request_id="noop",
            params={"Exposure2012": first["snapshot"]["params"]["Exposure2012"]},
            expected_token=first["snapshot"]["expected_token"]))
        noop = {"ok": True, "code": "ok", "changed": False,
                "snapshot": first["snapshot"] | {"expected_token": "noop-token"}}
        assert (await finish(env, job, noop)).json() == {"ok": True}
        assert (await task).json()["ok"] is True
        await mutate(env, "edit", noop["snapshot"], params={"Exposure2012": 2})
        ledger = workbench.Ledger(env.service.store.load())
        assert archive.query(ledger, options(path=env.path))["total"] == 3
        planned = archive.create_plan(env.service, ledger, options("archive_plan", env.path))
        assert planned["ok"] is True
        # A cached or previously successful validation must not mask later corruption.
        ledger.jobs["archive-1"] = env.service.jobs["archive-1"]
        ledger.entries["edit"]["job"]["response"]["evidence"]["master"]["photo_id"] = "forged"
        with pytest.raises(bridge.Failure):
            archive.validate_references(ledger)
        assert ledger.archive_intents == {}


@pytest.mark.anyio
@pytest.mark.parametrize("operation", ["version", "candidate", "start"])
async def test_history_allows_clone_normalization_and_master_changes(
    archive_history, monkeypatch, operation,
):
    env, jobs = archive_history
    parent_id = {"version": "sealed-1", "candidate": "candidate", "start": "other-start"}[
        operation]
    parent = jobs[parent_id]
    parent["response"]["snapshot"]["settings"]["FullSDK"] = {
        "normalized": [None, True, 1.0], "path": "opaque/reference"}
    master = parent["response"]["evidence"]["master"]
    master["before"] = master["after"] = {"changed-between-tasks": [17, False]}
    # Historical epochs and instance IDs need not be today's, or equal across jobs.
    parent["server_epoch"] = "unrelated-historical-epoch"
    parent["instance_id"] = "historical-worker"
    for snap in (parent["baseline"], parent["response"]["snapshot"]):
        snap["instance_id"] = parent["instance_id"]
    before = bridge.encoded(jobs)
    with monkeypatch.context() as guard:
        forbidden = Mock(side_effect=AssertionError("history must be pure"))
        guard.setattr(Path, "stat", forbidden)
        guard.setattr(Path, "open", forbidden)
        guard.setattr(bridge.Bridge, "creation", forbidden)
        guard.setattr(bridge.Bridge, "writable", forbidden)
        ledger = workbench.Ledger(dict(reversed(list(jobs.items()))))
        result = archive.query(ledger, options(path=env.path, session_id=(
            "other" if operation == "start" else "s"), apply_request_id=parent_id))
        assert result["total"] == 1
    assert bridge.encoded(jobs) == before
    if operation != "version":
        planned = archive.create_plan(env.service, ledger, options(
            "archive_plan", env.path, session_id=ledger.entries[parent_id]["session_id"],
            apply_request_id=parent_id))
        assert planned["ok"] is True
        assert planned["archive"]["ownership_granted"] is False


@pytest.mark.anyio
async def test_plan_only_appends_local_job_no_live_io_or_cache_effects(history, monkeypatch):
    env, ledger = history
    service = env.service
    persisted = {p.name: p.read_bytes() for p in service.store.jobs.iterdir()}
    cache = copy.deepcopy(service.cache)
    events, observed = dict(service.events), dict(service.observed)
    cache_id, capabilities = service.cache_request_id, service.mask_capabilities
    for name in ("call", "photo", "writable", "creation", "clock"):
        monkeypatch.setattr(service, name, Mock(side_effect=AssertionError("no live access")))
    with monkeypatch.context() as guard:
        guard.setattr(Path, "stat", Mock(side_effect=AssertionError("no historical photo stat")))
        candidate = archive.query(ledger, options(path=env.path))
    assert candidate["total"] == 2
    request = options("archive_plan", env.path)
    result = archive.create_plan(service, ledger, request)
    child = service.jobs["archive-1"]
    assert archive.validate_job(child) is child
    assert child["response"] == result and child["instance_id"] is None
    assert child["claimed"] is False and child["state"] == "done"
    assert service.cache == cache and service.cache_request_id == cache_id
    assert service.events == events and service.observed == observed
    assert service.mask_capabilities is capabilities and service.active is None
    after = {p.name: p.read_bytes() for p in service.store.jobs.iterdir()}
    assert len(after) == len(persisted) + 1
    assert all(after[name] == value for name, value in persisted.items())
    fresh = indexed(service.jobs)
    assert archive.query(fresh, options(path=env.path, apply_request_id="edit"))["archives"] == [
        result["archive"]]
    assert fresh.entries["edit"]["version"] == 1
    assert fresh.archive_intents == {"edit": child}
    assert archive.validate_response(options("result", env.path), result) is result
    result["archive"]["name"] = "caller mutation"
    request["apply_request_id"] = "caller-mutation"
    assert child["response"]["archive"]["name"] != "caller mutation"
    assert child["request"]["apply_request_id"] == "edit"


@pytest.mark.anyio
@pytest.mark.parametrize("failure_point", ["admit", "persist", "record", "atomic"])
async def test_fault_injection_poison_preserves_id_and_original_parent(history, monkeypatch,
                                                                      failure_point):
    env, ledger = history
    service = env.service
    parent_bytes = {p.name: p.read_bytes() for p in service.store.jobs.iterdir()}
    cache = copy.deepcopy(service.cache)
    owner = service.store if failure_point in {"admit", "atomic"} else service
    monkeypatch.setattr(owner, failure_point, Mock(side_effect=OSError("injected")))
    with pytest.raises(OSError, match="injected"):
        archive.create_plan(service, ledger, options("archive_plan", env.path))
    assert service.failed and service.failed_context["request_id"] == "archive-1"
    assert service.failed_context["path"] == env.path
    assert service.failed_action == archive.LOCAL_ACTION
    assert service.cache == cache and service.active is None
    assert {p.name: p.read_bytes() for p in service.store.jobs.iterdir()} == parent_bytes


@pytest.mark.anyio
@pytest.mark.parametrize("case,code", [
    ("busy", "busy"), ("conflict", "archive_conflict"), ("read", "level_denied"),
    ("roots", "root_required"), ("missing", "archive_not_allowed"),
    ("blocked", "session_blocked"), ("b2", "request_id_conflict"),
])
async def test_admission_rejections_before_persistence(history, monkeypatch, case, code):
    env, ledger = history
    service, request = env.service, options("archive_plan", env.path)
    if case == "busy":
        monkeypatch.setattr(service, "active", "edit")
    elif case == "conflict":
        child = local_job(ledger.entries["edit"], "previous-child")
        ledger.jobs["previous-child"] = child
    elif case == "read":
        service.settings = replace(service.settings, level=Level.READ)
    elif case == "roots":
        service.settings = replace(service.settings, allow_roots=())
    elif case == "missing":
        request["apply_request_id"] = "absent"
    elif case == "blocked":
        ledger.sessions["s"]["blocked"].append({"request_id": "failed"})
    elif case == "b2":
        service.jobs["b2"] = {"action": snapshot_timing_probe.ACTION,
            "apply": {"request_id": "archive-1"}, "create": {"request_id": "create"},
            "observation_request_id": "observe"}
    forbidden = Mock(side_effect=AssertionError("rejected plans must not persist"))
    monkeypatch.setattr(service.store, "admit", forbidden)
    monkeypatch.setattr(service, "persist", forbidden)
    with pytest.raises(bridge.Failure, match=code):
        archive.create_plan(service, ledger, request)
    forbidden.assert_not_called()


@pytest.mark.anyio
async def test_immutable_episode_and_protected_candidates_never_planned(tmp_path):
    async with running(tmp_path) as env:
        await start(env, "episode")
        ledger = indexed(env.service.store.load())
        record = archive.describe(ledger.entries["start"])
        assert record["kind"] == "episode" and record["immutable"] is True
        with pytest.raises(bridge.Failure, match="archive_not_allowed"):
            archive.create_plan(env.service, ledger, options(
                "archive_plan", env.path, apply_request_id="start"))


@pytest.mark.anyio
@pytest.mark.parametrize("case", [
    "action", "claimed", "protocol-bool", "fingerprint", "request-param", "intent-param",
    "workflow", "baseline-target", "token", "changes", "source", "backup", "changed-bool",
    "sdk-bool", "history-bool", "preview-bool", "master-after", "master-type", "master-photo",
    "master-catalog", "write-order", "write-photo", "write-bool", "write-extra", "write-missing",
    "goal-bool", "params-readback", "clone-id", "copy-name", "settings-tuple", "settings-key",
])
async def test_parent_revalidation_rejects_tampering_even_rechecksummed(history, case):
    _, ledger = history
    entry = copy.deepcopy(ledger.entries["edit"])
    job, snap = entry["job"], entry["snapshot"]
    response = job["response"]
    evidence = response["evidence"]
    if case == "action":
        job["action"] = "apply"
    elif case == "claimed":
        job["claimed"] = 1
    elif case == "protocol-bool":
        job["protocol"] = True
    elif case == "fingerprint":
        job["fingerprint"] = "a" * 64
    elif case == "request-param":
        job["request"]["params"] = {"Exposure2012": 2}
        job["fingerprint"] = bridge.digest(job["request"])
    elif case == "intent-param":
        job["intent"]["params"] = {"Exposure2012": 2}
    elif case == "workflow":
        job["workflow"]["version"] = True
    elif case == "baseline-target":
        job["baseline"]["photo_id"] = "other"
    elif case == "token":
        job["expected_token"] = "other"
    elif case == "changes":
        job["changes"]["Exposure2012"] = 2
    elif case == "source":
        response["source"]["photo_id"] = "other"
    elif case == "backup":
        response["backup_path"] = "/another/backup.json"
    elif case == "changed-bool":
        response["changed"] = 1
    elif case == "sdk-bool":
        response["sdk_verified"] = 1
    elif case == "history-bool":
        response["history_verified"] = 0
    elif case == "preview-bool":
        response["preview_verified"] = 0
    elif case == "master-after":
        evidence["master"]["after"]["Exposure2012"] = 2
    elif case == "master-type":
        evidence["master"]["after"]["Exposure2012"] = 0.0
    elif case == "master-photo":
        evidence["master"]["photo_id"] = snap["photo_id"]
    elif case == "master-catalog":
        evidence["master"]["catalog_id"] = "another"
    elif case == "write-order":
        evidence["write_targets"].reverse()
    elif case == "write-photo":
        evidence["write_targets"][0]["photo_id"] = "other"
    elif case == "write-bool":
        evidence["write_targets"][0]["is_virtual_copy"] = 1
    elif case == "write-extra":
        evidence["write_targets"][0]["value"] = 0.75
    elif case == "write-missing":
        evidence["write_targets"].pop()
    elif case == "goal-bool":
        snap["settings"]["Exposure2012"] = True
        snap["params"] = current_params(snap["settings"])
    elif case == "params-readback":
        snap["params"]["Exposure2012"] = 2
    elif case == "clone-id":
        snap["photo_id"] = "new-copy"
    elif case == "copy-name":
        snap["copy_name"] = "forged"
    elif case == "settings-tuple":
        snap["settings"]["FullSDK"] = (1, 2)
    elif case == "settings-key":
        snap["settings"]["FullSDK"] = {1: "not-json-key"}
    with pytest.raises(bridge.Failure):
        archive.validate_parent(entry)


@pytest.mark.anyio
async def test_opaque_settings_normalization_is_not_restricted_to_patch(history):
    env, ledger = history
    before = ledger.entries["edit"]["snapshot"]

    def normalize(reply):
        reply["snapshot"]["settings"]["FullSDK"] = {
            "path": "relative/model/ref", "photo_id": "opaque-mask", "layers": [None, True, 1.0]}

    await mutate(env, "edit", before, request_id="opaque", params={"Exposure2012": 1},
                 patch=normalize)
    ledger = indexed(env.service.store.load())
    assert archive.describe(ledger.entries["opaque"])["summary"] == "Exposure2012=1"
    # Token-independent history is valid in an unrelated generation.
    ledger.entries["opaque"]["job"]["server_epoch"] = "historical-epoch"
    assert archive.validate_parent(ledger.entries["opaque"])


@pytest.mark.anyio
async def test_validate_before_filter_never_hides_invalid_parent(history):
    env, ledger = history
    ledger.entries["edit"]["job"]["response"]["sdk_verified"] = False
    with pytest.raises(bridge.Failure):
        archive.query(ledger, options(path=env.path, apply_request_id="start"))
    with pytest.raises(bridge.Failure):
        archive.query(ledger, options(path=env.path, offset=4096))


@pytest.mark.anyio
async def test_concurrent_plans_remain_idempotent_with_one_append(history):
    env, _ = history
    value = options("archive_plan", env.path)
    revision = env.service.journal_revision
    first, duplicate, conflict = await asyncio.gather(
        send(env, value), send(env, value), send(env, value | {"request_id": "other-plan"}))
    assert first["ok"] and first == duplicate
    assert conflict["code"] == "archive_conflict"
    assert env.service.journal_revision == revision + 1
    assert "other-plan" not in env.service.jobs


@pytest.mark.anyio
@pytest.mark.parametrize("write", [False, True])
async def test_cancelled_corrupt_read_still_checks_revision(history, monkeypatch, write):
    env, _ = history
    service = env.service
    value = options(path=env.path)
    async with blocked_validation(env, monkeypatch, value, invalid=True) as blocked:
        blocked.task.cancel()
        await asyncio.gather(blocked.task, return_exceptions=True)
        if write:
            service.persist(service.jobs["edit"])
    assert service.failed is not write
    assert service.journal_read_task is None


@pytest.mark.anyio
async def test_revision_advances_only_after_save_success(history, monkeypatch):
    env, _ = history
    service = env.service
    revision = service.journal_revision
    save = service.store.save

    def failed_save(job, **kwargs):
        save(job, **kwargs)
        assert service.journal_revision == revision
        raise OSError("failed after replace")

    monkeypatch.setattr(service.store, "save", failed_save)
    with pytest.raises(OSError, match="after replace"):
        service.persist(service.jobs["edit"])
    assert service.failed and service.journal_revision == revision


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["no-parent", "checksum", "derived", "duplicate", "schema",
                                  "action", "binding-time", "child-id", "instance", "extra"])
async def test_child_binding_and_reference_revalidation(history, case):
    _, ledger = history
    child = local_job(ledger.entries["edit"])
    ledger.jobs[child["request_id"]] = child
    if case == "no-parent":
        del ledger.entries["edit"]
    elif case == "checksum":
        ledger.entries["edit"]["job"]["server_epoch"] = "tampered-epoch"
    elif case == "derived":
        record = child["response"]["archive"]
        record.update(summary="Exposure2012=1", name="PLNT|s|main:v000001|Exposure2012=1")
    elif case == "duplicate":
        ledger.jobs["second"] = local_job(ledger.entries["edit"], "second")
    elif case == "schema":
        child["archive_binding"]["schema_version"] = True
    elif case == "action":
        child["action"] = "snapshot"
    elif case == "binding-time":
        child["archive_binding"]["recorded_at"] = "2026-11-21T00:00:00+00:00"
    elif case == "child-id":
        child["response"]["archive"]["archive_request_id"] = "other-child"
    elif case == "instance":
        child["instance_id"] = "live-worker"
    elif case == "extra":
        child["protocol"] = 1
    with pytest.raises(bridge.Failure):
        archive.validate_references(ledger)
    assert ledger.archive_intents == {}


@pytest.mark.anyio
@pytest.mark.parametrize("key", sorted(RECORD_KEYS))
async def test_public_record_missing_fields_and_wrong_types(history, key):
    env, ledger = history
    child = local_job(ledger.entries["edit"])
    for value in (None, True, 1, [], {}):
        result = copy.deepcopy(child["response"])
        result["archive"][key] = 1.0 if key == "version" and type(value) is int else value
        with pytest.raises(bridge.Failure):
            archive.validate_response(options("result", env.path), result)
    result = copy.deepcopy(child["response"])
    del result["archive"][key]
    with pytest.raises(bridge.Failure):
        archive.validate_response(options("result", env.path), result)


@pytest.mark.anyio
@pytest.mark.parametrize("summary", ["Exposure2012=+1", "Exposure2012=1.0", "Exposure2012=-0",
    "Exposure2012=6", "Exposure2012=nan", "Exposure2012=1e0", "Exposure2012=1,Exposure2012=2",
    "Tint=1,Temp=5000", "Temperature=5000", "Exposure2012=1;Tint=2", "private-token"])
async def test_summary_canonical_numeric_order_and_bounds(history, summary):
    env, ledger = history
    child = local_job(ledger.entries["edit"])
    child["response"]["archive"].update(summary=summary, name="PLNT|s|main:v000001|" + summary)
    with pytest.raises(bridge.Failure):
        archive.validate_response(options("result", env.path), child["response"])


@pytest.mark.anyio
async def test_public_validator_pure_filters_paging_duplicates_and_budget(history, monkeypatch):
    env, ledger = history
    body = options(path=env.path)
    good = archive.query(ledger, body)
    with monkeypatch.context() as guard:
        guard.setattr(bridge.Store, "load", Mock(side_effect=AssertionError("no parent IO")))
        guard.setattr(Path, "stat", Mock(side_effect=AssertionError("no photo IO")))
        assert archive.validate_response(body, good) is good
    for key, value in (("total", True), ("total", 0), ("total", 3), ("limit", 1),
                       ("offset", 1), ("catalog_observed", 0), ("settings", {})):
        with pytest.raises(bridge.Failure):
            archive.validate_response(body, good | {key: value})
    for records in (list(reversed(good["archives"])), [good["archives"][0]] * 2):
        with pytest.raises(bridge.Failure):
            archive.validate_response(body, good | {"archives": records})
    record = good["archives"][1]
    single = good | {"archives": [record], "total": 1}
    for filters in ({"apply_request_id": "other"},
                    {"name": record["name"], "target": record["target"] | {"photo_id": "other"}}):
        with pytest.raises(bridge.Failure):
            archive.validate_response(body | filters, single)
    with monkeypatch.context() as guard:
        guard.setattr(bridge, "MAX_BODY", len(bridge.encoded(good)) - 1)
        with pytest.raises(bridge.Failure):
            archive.validate_response(body, good)


def test_scalar_batches_cover_all_111_with_unchanged_limit():
    assert MAX_PLAN_ITEMS == bridge.MAX_PLAN_ITEMS == 64
    assert len(SCALAR_RANGES) == len({row[0] for row in SCALAR_RANGES}) == 111
    assert [len(batch) for batch in SCALAR_BATCHES] == [64, 48]
    assert {row[0] for batch in SCALAR_BATCHES for row in batch} == {
        row[0] for row in SCALAR_RANGES}


@pytest.mark.anyio
@pytest.mark.parametrize("count", [65, 111])
async def test_over_64_scalar_request_rejected_without_dispatch(history, count):
    env, ledger = history
    before = copy.deepcopy(ledger.entries["edit"]["snapshot"])
    settings = {("Temperature" if name == "Temp" else name): low
                for name, low, _, _ in SCALAR_RANGES}
    params = {name: high for name, _, high, _ in SCALAR_RANGES[:count]}
    assert len(params) == count > MAX_PLAN_ITEMS == 64
    original = copy.deepcopy((params, settings))
    with pytest.raises(ValueError, match="at most 64 items"):
        bridge.prepared_fields(params, settings)
    value = work_body("edit", env.path, request_id="oversized",
                      expected_token=before["expected_token"], params=params)
    with pytest.raises(bridge.Failure, match="^invalid_params$"):
        workbench.validate_request(value)
    jobs = copy.deepcopy(env.service.jobs)
    files = {p.name: p.read_bytes() for p in env.service.store.jobs.iterdir()}
    assert (await send(env, value))["code"] == "invalid_params"
    assert env.service.jobs == jobs and env.service.active is None
    assert (await poll(env)).json()["job"] is False
    assert {p.name: p.read_bytes() for p in env.service.store.jobs.iterdir()} == files
    assert (params, settings) == original


@pytest.mark.anyio
@pytest.mark.parametrize("batch", SCALAR_BATCHES, ids=["first-64", "remaining-47-and-exposure"])
async def test_exact_numbers_all_parameters_and_long_identity(history, batch):
    _, ledger = history
    assert len(batch) <= MAX_PLAN_ITEMS == 64
    for value in (-5, -0.0, 0.01, 0.30000000000000004, 5):
        entry = copy.deepcopy(ledger.entries["edit"])
        job = entry["job"]
        before, after = job["baseline"], entry["snapshot"]
        before["settings"] = {("Temperature" if name == "Temp" else name): low
                              for name, low, _, _ in SCALAR_RANGES}
        before["params"] = current_params(before["settings"])
        # A full matching Temp/Tint baseline is required even for an exposure edit.
        before["settings"]["Exposure2012"] = 2
        before["params"] = current_params(before["settings"])
        params = {name: high for name, _, high, _ in reversed(batch)} | {"Exposure2012": value}
        job["params"] = copy.deepcopy(params)
        job["intent"]["params"] = copy.deepcopy(params)
        job["changes"] = bridge.validate_targets(params, before["settings"])
        after["settings"] = before["settings"] | job["changes"]
        after["params"] = current_params(after["settings"])
        for subject in (entry, job["intent"], job["workflow"]):
            subject.update(session_id="s" * 40, candidate_id="c" * 40)
        entry["version"] = job["workflow"]["version"] = 999999
        job["request"]["params"] = copy.deepcopy(params)
        job["request"]["workflow"] = copy.deepcopy(job["workflow"])
        job["fingerprint"] = bridge.digest(job["request"])
        job["response"]["evidence"]["write_targets"] = [
            {"photo_id": after["photo_id"], "is_virtual_copy": True,
             "operation": "setValue", "key": bridge.SDK_NAMES[p.name]}
            for p in PARAMETERS if bridge.SDK_NAMES[p.name] in job["changes"]]
        original = copy.deepcopy(entry)
        record = archive.describe(entry)
        number = "0" if value == 0 else str(value)
        expected_summary = ",".join(
            name + "=" + (number if name == "Exposure2012"
                          else str(high).removesuffix(".0")) for name, _, high, _ in batch)
        assert record["summary"] == expected_summary
        assert record["summary"].startswith("Exposure2012=" + number + ",")
        assert [part.split("=")[0] for part in record["summary"].split(",")] == [
            row[0] for row in batch]
        assert record["name"].startswith("PLNT|" + "s" * 40 + "|" + "c" * 40 + ":v999999|")
        assert "WhiteBalance" not in record["summary"]
        assert len(record["name"]) < 1024
        prefix = "PLNT|" + "s" * 40 + "|" + "c" * 40 + ":v999999|"
        expected_name = (prefix + expected_summary if len(prefix + expected_summary) < 1024
                         else prefix + "sha256:" + hashlib.sha256(
                             expected_summary.encode("utf-8")).hexdigest())
        assert record["name"] == expected_name
        assert archive.describe(entry) == record
        child = local_job(entry)
        assert archive.validate_job(child) is child
        assert archive.describe(entry, child) == child["response"]["archive"]
        assert entry == original


@pytest.mark.anyio
@pytest.mark.parametrize("raw_length", [1022, 1023, 1024, 1025])
@pytest.mark.parametrize("long_identity", [False, True])
async def test_name_compaction_boundary_preserves_summary(history, raw_length, long_identity):
    env, ledger = history
    response = local_job(ledger.entries["edit"])["response"]
    record = response["archive"]
    if long_identity:
        record.update(session_id="s" * 40, candidate_id="c" * 40, version=999999)
    prefix = f"PLNT|{record['session_id']}|{record['candidate_id']}:v{record['version']:06d}|"
    # Canonical in-range decimals keep each value below the 400-character limit.
    stem = ",".join(p.name + "=0." + "0" * 299 + "1" for p in PARAMETERS[:2])
    stem += f",{PARAMETERS[2].name}=0."
    summary = stem + "0" * (raw_length - len(prefix) - len(stem) - 1) + "1"
    assert len(prefix + summary) == raw_length
    record["summary"] = summary
    original = copy.deepcopy(record)
    name = archive._name(record)
    assert record == original
    expected = (prefix + summary if raw_length < 1024 else
                prefix + "sha256:" + hashlib.sha256(summary.encode("utf-8")).hexdigest())
    assert name == expected
    assert len(name) < 1024
    record["name"] = name
    assert archive.validate_response(options("result", env.path), response) is response
    assert record["summary"] == summary


@pytest.mark.anyio
async def test_long_summary_tail_changes_full_hash(history):
    env, ledger = history
    response = local_job(ledger.entries["edit"])["response"]
    record = response["archive"]
    batch = SCALAR_BATCHES[0]
    first = ",".join(f"{name}={str(high).removesuffix('.0')}" for name, _, high, _ in batch)
    second = first.rpartition("=")[0] + "=" + str(batch[-1][1]).removesuffix(".0")
    assert first != second and first[:1024] == second[:1024]
    names = []
    for summary in (first, second):
        record["summary"] = summary
        record["name"] = archive._name(record)
        assert record["name"] == "PLNT|s|main:v000001|sha256:" + hashlib.sha256(
            summary.encode("utf-8")).hexdigest()
        assert len(record["name"]) < 1024
        assert archive.validate_response(options("result", env.path), response) is response
        names.append(record["name"])
    assert names[0] != names[1]


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["wrong-hash", "partial-summary-hash", "summary-tail",
                                 "identity", "raw-name", "truncated-name", "truncated-hash"])
async def test_forged_long_names_are_rejected(history, case):
    env, ledger = history
    child = local_job(ledger.entries["edit"])
    record = child["response"]["archive"]
    batch = SCALAR_BATCHES[0]
    summary = ",".join(f"{name}={str(high).removesuffix('.0')}" for name, _, high, _ in batch)
    prefix = "PLNT|s|main:v000001|"
    assert len(prefix + summary) >= 1024
    record.update(summary=summary, name=prefix + "sha256:" + hashlib.sha256(
        summary.encode("utf-8")).hexdigest())
    assert archive.validate_job(child) is child
    if case in {"wrong-hash", "partial-summary-hash"}:
        hashed = summary + "x" if case == "wrong-hash" else summary[:1024]
        record["name"] = prefix + "sha256:" + hashlib.sha256(hashed.encode("utf-8")).hexdigest()
    elif case == "summary-tail":
        record["summary"] = (summary.rpartition("=")[0] + "="
                             + str(batch[-1][1]).removesuffix(".0"))
    elif case == "identity":
        record["name"] = record["name"].replace("PLNT|s|", "PLNT|other|")
    elif case == "raw-name":
        record["name"] = prefix + summary
    elif case == "truncated-name":
        record["name"] = (prefix + summary)[:1023]
    else:
        record["name"] = record["name"][:-1]
    with pytest.raises(bridge.Failure, match="invalid_request"):
        archive.validate_response(options("result", env.path), child["response"])
    with pytest.raises(bridge.Failure, match="invalid_request"):
        archive.validate_job(child)


@pytest.mark.anyio
@pytest.mark.parametrize(("parent_id", "expected_name"), [
    ("start", "PLNT|s|main:v000000|inherit"),
    ("edit", "PLNT|s|main:v000001|Exposure2012=0.75,Temp=6000,Tint=0"),
])
async def test_historical_short_names_roundtrip_without_hash(history, parent_id, expected_name):
    env, ledger = history
    child = local_job(ledger.entries[parent_id])
    assert child["response"]["archive"]["name"] == expected_name
    env.service.store.save(child)
    loaded = env.service.store.load()[child["request_id"]]
    assert loaded == child
    assert archive.describe(ledger.entries[parent_id], loaded) == child["response"]["archive"]
    record = loaded["response"]["archive"]
    record["name"] = expected_name.rpartition("|")[0] + "|sha256:" + hashlib.sha256(
        record["summary"].encode("utf-8")).hexdigest()
    with pytest.raises(bridge.Failure, match="invalid_request"):
        archive.validate_job(loaded)


@pytest.mark.anyio
async def test_noop_entire_snapshot_and_replay_entire_settings_are_checked(history):
    env, ledger = history
    before = ledger.entries["edit"]["snapshot"]
    task, job = await claim(env, **work_body("edit", env.path, request_id="noop",
        params={"Exposure2012": 0.75}, expected_token=before["expected_token"]))
    noop = {"ok": True, "code": "ok", "changed": False,
            "snapshot": before | {"expected_token": "noop-token"}}
    assert (await finish(env, job, noop)).json() == {"ok": True}
    await task
    noop_entry = indexed(env.service.store.load()).entries["noop"]
    assert archive.describe(noop_entry)["summary"] == "noop"
    for change in ("opaque", "revision", "source", "backup"):
        entry = copy.deepcopy(noop_entry)
        if change == "opaque":
            entry["snapshot"]["settings"]["FullSDK"]["curves"] = [0, 1.0]
        elif change == "revision":
            entry["snapshot"]["editCount"] = 2
        elif change == "source":
            entry["job"]["response"]["source"] = bridge.target_of(before)
        else:
            entry["job"]["backup_path"] = "/fake/backup.json"
        with pytest.raises(bridge.Failure):
            archive.validate_parent(entry)
    sealed = await mutate(env, "version", noop["snapshot"])
    await mutate(env, "replay", sealed["snapshot"], candidate_id="restored", source_version=3)
    entry = indexed(env.service.store.load()).entries["replay"]
    assert archive.describe(entry)["summary"] == "inherit"
    entry["snapshot"]["settings"]["FullSDK"]["curves"] = [0, 1.0]
    with pytest.raises(bridge.Failure):
        archive.validate_parent(entry)


@pytest.mark.anyio
async def test_pure_journal_roundtrip_plan_after_workerless_restart(tmp_path, monkeypatch):
    async with running(tmp_path) as env:
        first = await start(env)
        await mutate(env, "edit", first["snapshot"])
        path = env.path
        before = {p.name: p.read_bytes() for p in env.service.store.jobs.iterdir()}
    async with running(tmp_path) as env:
        service = env.service
        assert service.instance is service.cache is service.active is None
        monkeypatch.setattr(service, "photo", Mock(side_effect=AssertionError("no photo IO")))
        ledger = indexed(service.store.load())
        result = archive.create_plan(service, ledger, options("archive_plan", path))
        child = service.jobs["archive-1"]
        record = service.store.read(service.store.jobs / bridge.filename("archive-1"))
        assert record == {"version": 1, "checksum": bridge.digest(child), "job": child}
        # Validate the actual Store reload as well as a detached JSON roundtrip.
        durable = service.store.load()
        assert durable == json.loads(bridge.encoded(service.jobs))
        fresh = indexed(durable)
        assert archive.query(fresh, options(path=path, apply_request_id="edit"))["archives"] == [
            result["archive"]]
        assert all((service.store.jobs / name).read_bytes() == value
                   for name, value in before.items())
        assert service.instance is service.cache is service.active is None


@pytest.mark.anyio
async def test_protected_mutable_history_visible_but_plan_denied(history):
    env, ledger = history
    entry = ledger.entries["edit"]
    entry["snapshot"]["copy_name"] = entry["job"]["baseline"]["copy_name"] = "protected copy"
    candidate = archive.describe(entry)
    assert candidate["blockers"] == ["blocked_on_probe", "protected_photo"]
    assert archive.query(ledger, options(path=env.path, apply_request_id="edit"))["archives"] == [
        candidate]
    with pytest.raises(bridge.Failure, match="archive_not_allowed"):
        archive.create_plan(env.service, ledger, options("archive_plan", env.path))


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["missing-parent-job", "checksum-rebound-invalid-parent",
                                  "name-target-collision", "duplicate-position-offpage"])
async def test_cross_record_forgery_and_offpage_collisions(history, case):
    env, ledger = history
    child = local_job(ledger.entries["edit"])
    ledger.jobs[child["request_id"]] = child
    if case == "missing-parent-job":
        del ledger.jobs["edit"]
    elif case == "checksum-rebound-invalid-parent":
        ledger.entries["edit"]["job"]["response"]["sdk_verified"] = False
        checksum = bridge.digest(ledger.entries["edit"]["job"])
        child["archive_binding"]["parent_job_checksum"] = checksum
        child["response"]["archive"]["parent_job_checksum"] = checksum
    else:
        duplicate = copy.deepcopy(ledger.entries["edit"])
        job = duplicate["job"]
        for body in (job, job["request"], job["intent"]):
            body["request_id"] = "second-parent"
        job["fingerprint"] = bridge.digest(job["request"])
        ledger.entries["second-parent"] = duplicate
        ledger.jobs["second-parent"] = job
        if case == "name-target-collision":
            ledger.jobs["second-child"] = local_job(duplicate, "second-child")
    with pytest.raises(bridge.Failure):
        archive.query(ledger, options(path=env.path, apply_request_id="start", offset=4096))


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["utc", "name", "version", "request", "operation", "extra-sdk",
                                  "blocker-order", "blocker-duplicate", "authorized", "error",
                                  "target-key", "same-parent-child"])
async def test_public_receipt_contradictions(history, case):
    env, ledger = history
    response = local_job(ledger.entries["edit"])["response"]
    record = response["archive"]
    if case == "utc":
        record["recorded_at"] = "2026-11-20T08:00:00+08:00"
    elif case == "name":
        record["name"] = "PLNT|s|other:v000001|" + record["summary"]
    elif case == "version":
        record["version"] = 1000000
    elif case == "request":
        response["request_id"] = "other"
    elif case == "operation":
        record["operation"] = "snapshot"
    elif case == "extra-sdk":
        record["snapshot_id"] = "fake"
    elif case == "blocker-order":
        record["blockers"] = ["noop_evidence_required", "blocked_on_probe"]
    elif case == "blocker-duplicate":
        record["blockers"] *= 2
    elif case == "authorized":
        record["creation_authorized"] = True
    elif case == "error":
        response["ok"] = False
    elif case == "target-key":
        record["target"]["settings"] = {}
    else:
        record["apply_request_id"] = record["archive_request_id"]
    with pytest.raises(bridge.Failure):
        archive.validate_response(options("result", env.path), response)


@pytest.mark.anyio
async def test_existing_server_c_fixtures_match_public_contract(history):
    from types import SimpleNamespace

    from test_workbench_server import archive_record

    env, _ = history
    photos = SimpleNamespace(photo=Path(env.path))
    for planned in (False, True):
        record = archive_record(photos, planned=planned)
        result = {"ok": True, "code": "ok", "path": env.path, "session_id": "s",
                  "archives": [record], "total": 1, "limit": 10, "offset": 0,
                  "catalog_observed": False}
        assert archive.validate_response(options(path=env.path), result) is result
        if planned:
            response = {"ok": True, "code": "ok", "path": env.path,
                        "request_id": "operation-1", "archive": record}
            for operation in ("archive_plan", "result"):
                args = options(operation, env.path, request_id="operation-1")
                if operation == "archive_plan":
                    args["apply_request_id"] = "parent-apply"
                assert archive.validate_response(args, response) is response
        else:
            for case in ("immutable", "protected", "noop"):
                candidate = copy.deepcopy(record)
                if case == "immutable":
                    candidate.update(immutable=True, kind="episode")
                    candidate["blockers"].append("immutable_version")
                elif case == "protected":
                    candidate["blockers"].append("protected_photo")
                else:
                    candidate.update(summary="noop", name="PLNT|s|main:v000001|noop")
                    candidate["blockers"].append("noop_evidence_required")
                archive.validate_response(options(path=env.path),
                                          result | {"archives": [candidate]})


@pytest.mark.anyio
async def test_integrated_restart_idempotency_low_level_result(tmp_path):
    async with running(tmp_path, wait=3) as env:
        service = env.service
        first = await start(env)
        await mutate(env, "edit", first["snapshot"])
        parents = {p.name: p.read_bytes() for p in service.store.jobs.iterdir()}
        backups = {p.name: p.read_bytes() for p in service.store.backups.iterdir()}
        overview = await send(env, work_body("get", env.path))
        assert overview["ok"] is True
        cache, events, observed = service.cache, service.events, service.observed
        cache_value, event_values = copy.deepcopy(cache), dict(events)
        observed_values = copy.deepcopy(observed)
        cache_id, capabilities = service.cache_request_id, service.mask_capabilities
        epoch = service.epoch
        audit_before = audit_records(tmp_path)
        request = options("archive_plan", env.path)
        admission = await call(env, **request)
        assert admission.status_code == 200
        planned = admission.json()
        assert planned["ok"] is True and set(planned) == {
            "ok", "code", "path", "request_id", "archive"}
        record = planned["archive"]
        assert record["dispatch_state"] == "not_dispatched"
        assert all(record[key] is False for key in FLAGS)
        assert record["archive_request_id"] == "archive-1"
        child = service.store.load()["archive-1"]
        assert child["claimed"] is False and child["state"] == "done"
        assert child["instance_id"] is None and child["response"] == planned
        assert service.cache is cache and service.cache == cache_value
        assert service.cache_request_id == cache_id and service.mask_capabilities is capabilities
        assert service.events is events and service.events == event_values
        assert service.observed is observed and service.observed == observed_values
        assert service.active is None
        assert await send(env, work_body("get", env.path)) == overview
        assert service.store.load()["edit"]["workflow"]["version"] == 1
        assert all((service.store.jobs / name).read_bytes() == data
                   for name, data in parents.items())
        assert {p.name: p.read_bytes() for p in service.store.backups.iterdir()} == backups
        persisted = {p.name: p.read_bytes() for p in service.store.jobs.iterdir()}
        assert persisted.keys() - parents.keys() == {bridge.filename("archive-1")}
        rows = audit_records(tmp_path)
        assert rows[:len(audit_before)] == audit_before
        assert len(rows) == len(audit_before) + 1
        assert rows[-1]["status"] == "archive_prepared"
        assert rows[-1]["action"] == archive.LOCAL_ACTION and rows[-1]["archive"] == record
        assert cache_value[0]["expected_token"] not in json.dumps(rows[-1])
        for _ in range(2):
            assert await send(env, request) == planned
            assert await send(env, options("result", env.path)) == planned
            low = await call(env, "result", path=env.path, request_id="archive-1")
            assert low.status_code == 200 and low.json() == planned
        assert audit_records(tmp_path) == rows
        assert service.cache is cache and service.events == event_values
        for ready in (False, True, True):
            assert (await poll(env, ready=ready)).json() == {
                "protocol": 1, "server_epoch": epoch, "job": False}
        assert {p.name: p.read_bytes() for p in service.store.jobs.iterdir()} == persisted
    async with running(tmp_path, level=Level.READ, roots=False, wait=3) as env:
        service = env.service
        assert service.epoch != epoch
        assert service.cache is service.instance is service.active is None
        assert service.events == {} and service.observed == {}
        assert (await call(env, "result", path=env.path, request_id="archive-1")).json() == planned
        assert await send(env, options("result", env.path)) == planned
        assert await send(env, work_body("get", env.path)) == overview
        assert service.cache is None and service.instance is None
        for ready in (False, True, True):
            assert (await poll(env, ready=ready)).json()["job"] is False
        assert service.cache is service.active is None and service.events == {}
        assert service.store.load()["archive-1"] == child
        assert {p.name: p.read_bytes() for p in service.store.jobs.iterdir()} == persisted
        assert {p.name: p.read_bytes() for p in service.store.backups.iterdir()} == backups
        assert audit_records(tmp_path) == rows


@pytest.mark.anyio
@pytest.mark.parametrize("case,code", [
    ("same-id-parent", "request_id_conflict"),
    ("same-id-session", "request_id_conflict"),
    ("same-id-path", "request_id_conflict"),
    ("duplicate-parent", "archive_conflict"),
])
async def test_integrated_plan_conflicts_preserve_original_receipt(history, case, code):
    env, _ = history
    request = options("archive_plan", env.path)
    planned = await send(env, request)
    assert planned["ok"] is True
    altered = copy.deepcopy(request)
    if case == "same-id-parent":
        altered["apply_request_id"] = "start"
    elif case == "same-id-session":
        altered["session_id"] = "other"
    elif case == "same-id-path":
        other = Path(env.path).with_name("other.NEF")
        other.touch()
        altered["path"] = str(other)
    else:
        altered["request_id"] = "second-child"
    persisted = {p.name: p.read_bytes() for p in env.service.store.jobs.iterdir()}
    rows = audit_records(Path(env.path).parent.parent)
    rejected = await call(env, **altered)
    assert rejected.status_code == 409
    assert rejected.json() == {"ok": False, "code": code, "may_have_written": False}
    assert await send(env, request) == planned
    assert await send(env, options("result", env.path)) == planned
    assert "second-child" not in env.service.store.load()
    assert audit_records(Path(env.path).parent.parent) == rows
    assert {p.name: p.read_bytes() for p in env.service.store.jobs.iterdir()} == persisted
    assert (await poll(env)).json()["job"] is False


@pytest.mark.anyio
@pytest.mark.parametrize("case,code,status", [
    ("snapshot", "archive_not_allowed", 409),
    ("inspection", "archive_not_allowed", 409),
    ("failed-apply", "archive_not_allowed", 409),
    ("archive-child", "archive_not_allowed", 409),
    ("missing", "archive_not_allowed", 409),
    ("cross-session-parent", "archive_not_allowed", 409),
    ("cross-session-request", "archive_not_allowed", 409),
    ("missing-session", "not_found", 404),
    ("wrong-path", "target_mismatch", 409),
])
async def test_integrated_same_path_wrong_parent_and_session(tmp_path, case, code, status):
    async with running(tmp_path, wait=3) as env:
        first = await start(env)
        edited = await mutate(env, "edit", first["snapshot"])
        request = options("archive_plan", env.path)
        if case == "snapshot":
            request["apply_request_id"] = next(
                rid for rid, job in env.service.jobs.items() if job["action"] == "snapshot")
        elif case == "inspection":
            observed = await inspect(env, edited["snapshot"])
            request["apply_request_id"] = observed["request_id"]
        elif case == "failed-apply":
            task, job = await claim(env, **work_body("edit", env.path, request_id="failed",
                params={"Exposure2012": 2}, expected_token=edited["snapshot"]["expected_token"]))
            assert (await finish(env, job, {
                "ok": False, "code": "sdk_error", "may_have_written": False})).json() == {
                    "ok": True}
            assert (await task).json()["ok"] is False
            request["apply_request_id"] = "failed"
        elif case == "archive-child":
            assert (await send(env, request))["ok"] is True
            request.update(request_id="second-child", apply_request_id="archive-1")
        elif case == "missing":
            request["apply_request_id"] = "absent"
        elif case.startswith("cross-session"):
            master = await seed(env)
            await mutate(env, "start", master, session_id="other", request_id="other-start")
            if case == "cross-session-parent":
                request["apply_request_id"] = "other-start"
            else:
                request["session_id"] = "other"
        elif case == "missing-session":
            request["session_id"] = "absent"
        elif case == "wrong-path":
            other = Path(env.path).with_name("other.NEF")
            other.touch()
            request["path"] = str(other)
        service = env.service
        persisted = {p.name: p.read_bytes() for p in service.store.jobs.iterdir()}
        cached = copy.deepcopy(service.cache)
        events = dict(service.events)
        rows = audit_records(tmp_path)
        rejected = await call(env, **request)
        assert rejected.status_code == status
        assert rejected.json() == {"ok": False, "code": code, "may_have_written": False}
        assert service.cache == cached and service.events == events and service.active is None
        assert {p.name: p.read_bytes() for p in service.store.jobs.iterdir()} == persisted
        assert audit_records(tmp_path) == rows
        assert (await poll(env)).json()["job"] is False


@pytest.mark.anyio
async def test_integrated_busy_real_sdk_job_is_not_displaced_by_archive(tmp_path):
    async with running(tmp_path, wait=3) as env:
        first = await start(env)
        edited = await mutate(env, "edit", first["snapshot"])
        task, sdk_job = await claim(env, **work_body("inspect", env.path))
        try:
            service = env.service
            active, events = service.active, dict(service.events)
            event_states = {rid: event.is_set() for rid, event in events.items()}
            cache = service.cache
            assert active == sdk_job["request_id"] and not any(event_states.values())
            persisted = {p.name: p.read_bytes() for p in service.store.jobs.iterdir()}
            response = await call(env, **options("archive_plan", env.path))
            assert response.status_code == 409
            assert response.json() == {"ok": False, "code": "busy", "may_have_written": False}
            assert service.active == active and service.cache is cache
            assert service.events == events
            assert {rid: event.is_set() for rid, event in events.items()} == event_states
            assert {p.name: p.read_bytes() for p in service.store.jobs.iterdir()} == persisted
            assert (await poll(env)).json()["job"] is False  # Existing claim is not redelivered.
            fresh = edited["snapshot"] | {"expected_token": "after-busy-inspection"}
            assert (await finish(env, sdk_job, {
                "ok": True, "code": "ok", "snapshot": fresh})).json() == {"ok": True}
            assert (await task).json()["ok"] is True
            cache = service.cache
            assert (await send(env, options("archive_plan", env.path)))["ok"] is True
            assert service.cache is cache and service.active is None and service.events == {}
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.anyio
async def test_integrated_worker_cannot_poll_claim_prepare_or_ack_local_archive(history):
    env, ledger = history
    service = env.service
    planned = await send(env, options("archive_plan", env.path))
    assert planned["ok"] is True
    child = service.store.load()["archive-1"]
    assert archive.LOCAL_ACTION not in bridge.ACTIONS | bridge.SIDE_EFFECT_ACTIONS
    persisted = {p.name: p.read_bytes() for p in service.store.jobs.iterdir()}
    backups = {p.name: p.read_bytes() for p in service.store.backups.iterdir()}
    cache, events = service.cache, dict(service.events)
    envelope = {"protocol": 1, "instance_id": INSTANCE, "server_epoch": service.epoch,
                "request_id": "archive-1"}
    # poll is the only real worker claim mechanism; it never offers the local receipt.
    for ready in (False, True, True):
        result = await poll(env, ready=ready)
        assert result.status_code == 200 and result.json()["job"] is False
    selected = await poll(env, action=archive.LOCAL_ACTION, request_id="archive-1")
    assert selected.status_code == 400 and selected.json()["code"] == "invalid_request"
    unsupported = await env.client.post("/bridge/claim", headers=LR, json=envelope)
    assert unsupported.status_code == 404 and unsupported.json()["code"] == "not_found"
    # A caller cannot bypass workbench admission by directly submitting the local action.
    direct = await call(env, archive.LOCAL_ACTION, path=env.path, request_id="direct-local")
    assert direct.status_code == 400 and direct.json()["code"] == "invalid_request"
    worker_call = await env.client.post("/bridge/call", headers=LR, json={
        "action": archive.LOCAL_ACTION, "path": env.path, "request_id": "direct-local"})
    assert worker_call.status_code == 403 and worker_call.json()["code"] == "forbidden"
    before = ledger.entries["edit"]["snapshot"]
    prepared = await prepare(env, envelope, before)
    assert prepared.status_code == 409 and prepared.json()["code"] == "session_mismatch"
    for payload in (planned, {"ok": True, "code": "ok", "snapshot": before, "changed": False},
                    {"ok": False, "code": "sdk_error", "may_have_written": True}):
        ack = await finish(env, envelope, payload)
        assert ack.status_code == 409 and ack.json()["code"] == "session_mismatch"
    assert service.store.load()["archive-1"] == child
    assert service.jobs["archive-1"]["claimed"] is False
    assert service.jobs["archive-1"]["instance_id"] is None
    assert await send(env, options("result", env.path)) == planned
    assert service.cache is cache and service.events == events and service.active is None
    assert {p.name: p.read_bytes() for p in service.store.jobs.iterdir()} == persisted
    assert {p.name: p.read_bytes() for p in service.store.backups.iterdir()} == backups


@pytest.mark.anyio
@pytest.mark.parametrize("case", [
    "parent-missing", "parent-checksum", "parent-settings", "parent-master-value",
    "parent-master-type", "child-schema", "child-schema-bool", "child-claimed", "child-queued",
    "disguised-all", "disguised-binding", "disguised-request", "disguised-response",
])
async def test_integrated_store_rejects_rechecksummed_forgery_on_restart(tmp_path, case):
    async with running(tmp_path, wait=3) as env:
        first = await start(env)
        await mutate(env, "edit", first["snapshot"])
        planned = await send(env, options("archive_plan", env.path))
        assert planned["ok"] is True
        service, store = env.service, env.service.store
        original = store.load()
        parent, child = copy.deepcopy(original["edit"]), copy.deepcopy(original["archive-1"])
        changed = []
        if case == "parent-missing":
            (store.jobs / bridge.filename("edit")).unlink()
            bridge.sync_directory(store.jobs)
        elif case.startswith("parent-"):
            if case == "parent-checksum":
                parent["server_epoch"] = "altered-parent-epoch"
            elif case == "parent-settings":
                snap = parent["response"]["snapshot"]
                snap["settings"]["Exposure2012"] = 2  # Contradicts the persisted controller goal.
                snap["params"] = current_params(snap["settings"])
            elif case == "parent-master-value":
                parent["response"]["evidence"]["master"]["after"]["Exposure2012"] = True
            else:
                parent["response"]["evidence"]["master"]["after"]["Exposure2012"] = 0.0
            if case != "parent-checksum":
                # Rebind the child too: rejection must come from evidence validation,
                # not simply from noticing a stale parent checksum.
                checksum = bridge.digest(parent)
                child["archive_binding"]["parent_job_checksum"] = checksum
                child["response"]["archive"]["parent_job_checksum"] = checksum
                assert archive.validate_job(child) is child
                changed.append(child)
            changed.append(parent)
        elif case.startswith("child-"):
            if case in {"child-schema", "child-schema-bool"}:
                child["archive_binding"]["schema_version"] = 2 if case == "child-schema" else True
            elif case == "child-claimed":
                child["claimed"] = True
            else:
                child["state"] = "queued"
            changed.append(child)
        else:
            child["action"] = "snapshot"
            if case in {"disguised-request", "disguised-response"}:
                del child["archive_binding"]
            if case in {"disguised-binding", "disguised-response"}:
                child["request"] = {"action": "snapshot", "path": env.path}
                child["fingerprint"] = bridge.digest(child["request"])
            if case in {"disguised-binding", "disguised-request"}:
                child["response"] = {"ok": True, "code": "ok",
                                     "snapshot": copy.deepcopy(parent["response"]["snapshot"])}
            sentinels = {"binding": "archive_binding" in child,
                         "request": child["request"].get("operation") == "archive_plan",
                         "response": "archive" in child["response"]}
            assert archive.is_record(child) is True
            assert {key for key, value in sentinels.items() if value} == (
                {"binding", "request", "response"} if case == "disguised-all"
                else {case.removeprefix("disguised-")})
            changed.append(child)
        for job in changed:
            store.save(job)  # The real Store writes a valid outer checksum and fsyncs.
            raw = store.read(store.jobs / bridge.filename(job["request_id"]))
            assert raw == {"version": 1, "job": job, "checksum": bridge.digest(job)}
        damaged = {p.name: p.read_bytes() for p in store.jobs.iterdir()}
        with pytest.raises(OSError):
            store.load()
        # Low-level result must reload the journal, not return the stale in-memory success.
        low = await call(env, "result", path=env.path, request_id="archive-1")
        assert low.status_code == 503
        assert low.json() == {"ok": False, "code": "storage_failed",
                              "may_have_written": True, "durable": False}
        for body in (options("result", env.path), options(path=env.path),
                     options("archive_plan", env.path)):
            rejected = await call(env, **body)
            assert rejected.status_code == 503
            assert rejected.json() == low.json()
        assert service.failed is True
        assert service.jobs == original  # Never adopt corrupt disk data into the cache.
        assert {p.name: p.read_bytes() for p in store.jobs.iterdir()} == damaged
    with pytest.raises(OSError):
        async with running(tmp_path, wait=3):
            pytest.fail("tampered journal was admitted")
    assert {p.name: p.read_bytes() for p in (tmp_path / "state" / "jobs").iterdir()} == damaged


@pytest.mark.anyio
@pytest.mark.parametrize("point", [
    "admit", "audit", "audit_fsync", "audit_dir_fsync", "save",
    "job_file_fsync", "job_dir_fsync", "after_save",
])
async def test_integrated_storage_failures_never_rebuild_or_dispatch(tmp_path, monkeypatch, point):
    async with running(tmp_path, wait=3) as env:
        first = await start(env)
        await mutate(env, "edit", first["snapshot"])
        service, store = env.service, env.service.store
        request = options("archive_plan", env.path)
        original = store.load()
        parent_bytes = {p.name: p.read_bytes() for p in store.jobs.iterdir()}
        backup_bytes = {p.name: p.read_bytes() for p in store.backups.iterdir()}
        overview = await send(env, work_body("get", env.path))
        cache, cache_value = service.cache, copy.deepcopy(service.cache)
        cached_id = service.cache_request_id
        audit_before = audit_records(tmp_path)
        real_admit, real_record, real_append = store.admit, service.record, service.audit.append
        real_save, real_fsync = store.save, bridge.os.fsync
        directories = {}
        for name, directory in (("audit_dir_fsync", service.audit.directory),
                                ("job_dir_fsync", store.jobs)):
            info = directory.stat()
            directories[name] = (info.st_dev, info.st_ino)
        trace, injected, attempted = [], [], []
        phase = None

        def fail_here():
            injected.append(point)
            raise OSError("injected archive persistence failure")

        def admit():
            trace.append("admit")
            real_admit()
            if point == "admit":
                fail_here()

        def append(row):
            trace.append("append")
            assert row["action"] == archive.LOCAL_ACTION and row["status"] == "archive_prepared"
            if point == "audit":
                fail_here()
            return real_append(row)

        def record(job, status):
            nonlocal phase
            trace.append("record")
            assert job["request_id"] == "archive-1" and status == "archive_prepared"
            phase = "audit"
            try:
                return real_record(job, status)
            finally:
                phase = None

        def save(job, **kwargs):
            nonlocal phase
            trace.append("save")
            attempted.append(copy.deepcopy(job))
            assert job["action"] == archive.LOCAL_ACTION and job["request_id"] == "archive-1"
            if point == "save":
                fail_here()
            phase = "save"
            try:
                result = real_save(job, **kwargs)
                if point == "after_save":
                    fail_here()
                return result
            finally:
                phase = None

        def fsync(fd):
            info = bridge.os.fstat(fd)
            hit = (point == "audit_fsync" and phase == "audit" and stat.S_ISREG(info.st_mode)
                   or point == "job_file_fsync" and phase == "save"
                   and stat.S_ISREG(info.st_mode)
                   or point in directories and stat.S_ISDIR(info.st_mode)
                   and (info.st_dev, info.st_ino) == directories[point])
            real_fsync(fd)  # Exercise real writes/fsync up to the selected failure boundary.
            if hit:
                trace.append(point)
                fail_here()

        with monkeypatch.context() as fault:
            fault.setattr(store, "admit", admit)
            fault.setattr(service, "record", record)
            fault.setattr(service.audit, "append", append)
            fault.setattr(store, "save", save)
            fault.setattr(bridge.os, "fsync", fsync)
            response = await env.client.post("/bridge/call", headers=MCP, json=request)
        assert injected == [point], trace
        assert response.status_code == 503
        assert response.json() == {"ok": False, "code": "storage_failed",
                                   "may_have_written": True, "durable": False}
        assert service.failed is True
        assert service.failed_action == archive.LOCAL_ACTION
        assert service.failed_context == {"request_id": "archive-1", "path": env.path}
        assert service.jobs == original and "archive-1" not in service.jobs
        assert service.cache is cache and service.cache == cache_value
        assert service.cache_request_id == cached_id
        assert service.active is None and service.events == {} and service.observed == {}
        disk = store.load()
        landed = point in {"job_dir_fsync", "after_save"}
        assert ("archive-1" in disk) is landed
        assert disk.keys() == original.keys() | ({"archive-1"} if landed else set())
        if landed:
            assert len(attempted) == 1 and disk["archive-1"] == attempted[0]
        saved = disk.get("archive-1")
        persisted = {p.name: p.read_bytes() for p in store.jobs.iterdir()}
        assert all(persisted[name] == data for name, data in parent_bytes.items())
        assert not any(name.startswith(".tmp-") for name in persisted)
        assert {p.name: p.read_bytes() for p in store.backups.iterdir()} == backup_bytes
        rows = audit_records(tmp_path)
        count = 0 if point in {"admit", "audit"} else 1
        assert rows[:len(audit_before)] == audit_before and len(rows) == len(audit_before) + count
        if count:
            assert rows[-1]["status"] == "archive_prepared"
            assert rows[-1]["archive"]["archive_request_id"] == "archive-1"
        # Restore actual IO before retrying. Poison, not the injected exception, must
        # prevent both the original ID and a replacement ID from appending a new plan.
        for body in (request, request | {"request_id": "replacement"},
                     options("result", env.path), options(path=env.path)):
            rejected = await call(env, **body)
            assert rejected.status_code == 503 and rejected.json() == response.json()
        low = await call(env, "result", path=env.path, request_id="archive-1")
        assert low.status_code == 503
        assert low.json() == response.json() | {"request_id": "archive-1", "path": env.path}
        assert service.failed_context == {"request_id": "archive-1", "path": env.path}
        worker = await poll(env)
        assert worker.status_code == 503 and worker.json()["code"] == "storage_failed"
        assert "job" not in worker.json()
        assert store.load() == disk and service.jobs == original
        assert {p.name: p.read_bytes() for p in store.jobs.iterdir()} == persisted
        assert audit_records(tmp_path) == rows

    # Recovery uses only the durable journal. Audit-only intentions are not jobs,
    # and a receipt which survived replace is returned verbatim, never re-enqueued.
    async with running(tmp_path, wait=3) as env:
        service = env.service
        assert service.cache is service.instance is service.active is None
        assert service.events == {} and service.failed is False
        assert service.store.load() == disk
        assert await send(env, work_body("get", env.path)) == overview
        records = await send(env, options(path=env.path, apply_request_id="edit"))
        assert records["ok"] is True and records["total"] == 1
        if landed:
            assert records["archives"] == [saved["response"]["archive"]]
            assert await send(env, request) == saved["response"]
        else:
            assert records["archives"][0]["archive_request_id"] is None
            assert records["archives"][0]["recorded_at"] is None
        for body in (options("result", env.path),
                     {"action": "result", "path": env.path, "request_id": "archive-1"}):
            result = await call(env, **body)
            if landed:
                assert result.status_code == 200 and result.json() == saved["response"]
            else:
                assert result.status_code == 404
                assert result.json() == {"ok": False, "code": "not_found", "may_have_written": True}
        for _ in range(2):
            assert (await poll(env)).json()["job"] is False
        assert service.active is service.cache is None and service.events == {}
        assert service.store.load() == disk
        assert {p.name: p.read_bytes() for p in service.store.jobs.iterdir()} == persisted
        assert {p.name: p.read_bytes() for p in service.store.backups.iterdir()} == backup_bytes
        assert audit_records(tmp_path) == rows


@asynccontextmanager
async def blocked_validation(env, monkeypatch, value, *, invalid=False):
    """Hold a real parent validator off-loop; deadlines only guard test deadlocks."""
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    main_thread = threading.get_ident()
    validate = archive.validate_parent

    def blocked(entry):
        if not entered.is_set():
            assert threading.get_ident() != main_thread, "history validation ran on event loop"
            entered.set()
            try:
                assert release.wait(5), "test did not release the validator"
                if invalid:
                    entry["job"]["response"]["sdk_verified"] = False
                return validate(entry)
            finally:
                finished.set()
        return validate(entry)

    with monkeypatch.context() as patch:
        patch.setattr(archive, "validate_parent", blocked)
        task = asyncio.create_task(call(env, **value))
        try:
            assert await asyncio.to_thread(entered.wait, 5), "validator never started"
            assert not task.done()
            yield SimpleNamespace(task=task, release=release, finished=finished)
        finally:
            release.set()
            await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 5)
            if env.service.journal_read_task is not None:
                await asyncio.wait_for(asyncio.shield(asyncio.gather(
                    env.service.journal_read_task, return_exceptions=True)), 5)


@pytest.mark.anyio
@pytest.mark.parametrize("operation", ["archives", "archive_plan", "result", "low-result"])
async def test_async_archive_validation_keeps_poll_heartbeat_live(history, monkeypatch, operation):
    env, _ = history
    assert (await send(env, options("archive_plan", env.path)))["ok"]
    service = env.service
    value = (options("archive_plan", env.path, apply_request_id="start", request_id="new-plan")
             if operation == "archive_plan" else options(operation, env.path))
    if operation == "archives":
        value.update(offset=4096)
    if operation == "low-result":
        value = {"action": "result", "path": env.path, "request_id": "archive-1"}
    revision, cache = service.journal_revision, service.cache
    events, observed = dict(service.events), dict(service.observed)
    main_thread = threading.get_ident()
    persist = service.persist

    def main_only(*args, **kwargs):
        assert threading.get_ident() == main_thread
        return persist(*args, **kwargs)

    monkeypatch.setattr(service, "persist", main_only)
    async with blocked_validation(env, monkeypatch, value) as blocked:
        for _ in range(3):
            service.clock.now += 1
            heartbeat = await asyncio.wait_for(poll(env, ready=False), 5)
            assert heartbeat.status_code == 200 and heartbeat.json()["job"] is False
            assert service.seen == service.clock.now
            assert not blocked.task.done()
        assert service.journal_revision == revision and service.cache is cache
        blocked.release.set()
        response = await blocked.task
    assert response.status_code == 200, response.text
    assert service.journal_revision == revision + (operation == "archive_plan")
    assert service.cache is cache and service.events == events and service.observed == observed
    assert service.active is None and not service.failed


@pytest.mark.anyio
@pytest.mark.parametrize("invalid", [False, True])
@pytest.mark.parametrize("operation", ["archives", "archive_plan", "low-result"])
async def test_revision_change_discards_read_even_when_sdk_finishes(
    history, monkeypatch, invalid, operation,
):
    env, ledger = history
    service = env.service
    assert (await send(env, options("archive_plan", env.path)))["ok"]
    sdk_task, sdk_job = await claim(env)  # Synthetic low-level observation, no actual SDK.
    value = options(operation, env.path)
    if operation == "archive_plan":
        value.update(request_id="new-plan", apply_request_id="start")
    elif operation == "low-result":
        value = {"action": "result", "path": env.path, "request_id": "archive-1"}
    revision = service.journal_revision
    async with blocked_validation(env, monkeypatch, value, invalid=invalid) as blocked:
        observed = ledger.entries["edit"]["snapshot"] | {"expected_token": "after-read-started"}
        assert (await finish(env, sdk_job, {"ok": True, "code": "ok",
                                           "snapshot": observed})).json() == {"ok": True}
        assert (await sdk_task).json()["ok"]
        assert service.journal_revision == revision + 1
        blocked.release.set()
        response = await blocked.task
    assert response.status_code == 409 and response.json()["code"] == "busy"
    assert not service.failed and service.active is None and service.events == {}
    assert service.cache[0] == observed and "new-plan" not in service.jobs
    assert service.store.load()[sdk_job["request_id"]]["state"] == "done"


@pytest.mark.anyio
async def test_read_failure_during_successful_persist_is_busy_not_poison(history, monkeypatch):
    env, _ = history
    service = env.service
    value = options("archive_plan", env.path)
    revision = service.journal_revision
    async with blocked_validation(env, monkeypatch, value, invalid=True) as blocked:
        save = service.store.save

        def overlapping_save(*args, **kwargs):
            blocked.release.set()
            assert blocked.finished.wait(5)
            # The read failed while persist still owns the loop, before revision advances.
            assert service.journal_revision == revision and not service.failed
            return save(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(service.store, "save", overlapping_save)
            service.persist(service.jobs["edit"])
        response = await blocked.task
    assert response.status_code == 409 and response.json()["code"] == "busy"
    assert service.journal_revision == revision + 1 and not service.failed
    assert "archive-1" not in service.jobs


@pytest.mark.anyio
@pytest.mark.parametrize("planned", [False, True])
async def test_async_offpage_bad_ancestor_poison_without_journal_write(
    history, monkeypatch, planned,
):
    env, _ = history
    service = env.service
    if planned:
        assert (await send(env, options("archive_plan", env.path)))["ok"]
    damaged = copy.deepcopy(service.jobs["start"])
    damaged["response"]["sdk_verified"] = False
    service.store.save(damaged)  # Outer checksum valid, unrelated to the requested edit page.
    revision, original = service.journal_revision, copy.deepcopy(service.jobs)
    async with blocked_validation(env, monkeypatch, options(
        path=env.path, apply_request_id="edit", offset=4096)) as blocked:
        assert (await poll(env, ready=False)).status_code == 200
        blocked.release.set()
        response = await blocked.task
    assert response.status_code == 503 and response.json()["code"] == "storage_failed"
    assert service.failed and service.journal_revision == revision and service.jobs == original


@pytest.mark.anyio
async def test_cancelled_reader_keeps_single_thread_slot_and_bounded_waiters(history, monkeypatch):
    env, _ = history
    service = env.service
    async with blocked_validation(env, monkeypatch, options(path=env.path)) as blocked:
        waiters = [asyncio.create_task(call(env, **options(path=env.path)))
                   for _ in range(workbench.JOURNAL_READ_LIMIT - 1)]
        try:
            async def all_waiting():
                while service.journal_read_waiters != workbench.JOURNAL_READ_LIMIT:
                    await asyncio.sleep(0)
            await asyncio.wait_for(all_waiting(), 5)
            full = await call(env, **options(path=env.path))
            assert full.status_code == 409 and full.json()["code"] == "busy"
            for waiter in waiters:
                waiter.cancel()
            await asyncio.gather(*waiters, return_exceptions=True)
            blocked.task.cancel()
            await asyncio.gather(blocked.task, return_exceptions=True)
            assert service.journal_read_waiters == 0
            assert service.journal_read_task is not None and not service.journal_read_task.done()
            still_busy = await call(env, **options(path=env.path))
            assert still_busy.status_code == 409 and still_busy.json()["code"] == "busy"
            assert (await poll(env, ready=False)).status_code == 200
        finally:
            for waiter in waiters:
                waiter.cancel()
            await asyncio.gather(*waiters, return_exceptions=True)
    assert (await send(env, options(path=env.path)))["ok"]
    assert service.journal_read_waiters == 0 and service.journal_read_task is None


@pytest.mark.anyio
@pytest.mark.parametrize("operation", ["edit", "resolve", "resolve-source"])
async def test_live_ttl_is_checked_after_thread_validation(history, monkeypatch, operation):
    from test_workbench_resolve import fail_edit, probe_body, probes, resolve_body

    env, ledger = history
    service = env.service
    # Admit the local plan before the failed edit blocks further planning.
    assert (await send(env, options("archive_plan", env.path)))["ok"]
    if operation == "edit":
        value = work_body("edit", env.path, request_id="expired-edit",
                          expected_token=ledger.entries["edit"]["snapshot"]["expected_token"])
    else:
        before, _ = await fail_edit(env, ledger.entries["edit"]["snapshot"])
        master, source = await probes(env, before)
        value = (resolve_body(env, master, source) if operation == "resolve"
                 else probe_body(env, "source", master_probe_request_id=master["request_id"]))
    revision, cache, original = service.journal_revision, service.cache, dict(service.jobs)
    forbidden = Mock(side_effect=AssertionError("expired operation must never admit"))
    async with blocked_validation(env, monkeypatch, value) as blocked:
        service.clock.now += 31
        assert (await poll(env, ready=False)).status_code == 200  # Fresh worker, expired proof.
        monkeypatch.setattr(service.store, "admit", forbidden)
        blocked.release.set()
        response = await blocked.task
    assert response.status_code == 409 and response.json()["code"] == "stale_token"
    forbidden.assert_not_called()
    assert service.journal_revision == revision and service.jobs == original
    assert service.cache is cache and service.active is None and not service.failed


@pytest.mark.anyio
async def test_single_ledger_single_history_pass_and_opaque_synthetic_pressure(
    history, monkeypatch,
):
    env, original = history
    service = env.service
    template = original.jobs["start"]
    # 24 independent legal sessions, each with opaque nested JSON; no clock-performance oracle.
    count = 24
    for index in range(1, count):
        job = copy.deepcopy(template)
        rid, sid = f"synthetic-{index}", f"s{index}"
        job["request_id"] = rid
        for subject in (job["workflow"], job["intent"], job["request"]["workflow"]):
            subject["session_id"] = sid
        job["intent"]["request_id"] = job["request"]["request_id"] = rid
        job["fingerprint"] = bridge.digest(job["request"])
        job["backup_path"] = job["response"]["backup_path"] = str(
            service.store.backups / bridge.filename(rid))
        snap = job["response"]["snapshot"]
        snap.update(photo_id=rid, copy_name=bridge.work_name(job["workflow"]))
        snap["settings"]["FullSDK"] = {"opaque": [index, True, None, {"text": "x" * 20000}]}
        service.persist(job)
    assert (await send(env, options("archive_plan", env.path)))["ok"]
    assert service.store.usage()[1] < bridge.MAX_STORAGE_BYTES
    expected = count + 1  # original start and edit, plus the extra starts
    validate = archive.validate_parent
    construct, read = workbench.Ledger.__init__, service.store.load
    main_thread = threading.get_ident()
    calls, builds, reads = [], [], []

    def checked(entry):
        assert threading.get_ident() != main_thread
        calls.append(entry["job"]["request_id"])
        return validate(entry)

    def constructed(*args, **kwargs):
        builds.append(1)
        return construct(*args, **kwargs)

    def loaded(*args, **kwargs):
        reads.append(1)
        return read(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(archive, "validate_parent", checked)
        patch.setattr(workbench.Ledger, "__init__", constructed)
        patch.setattr(service.store, "load", loaded)
        for value in (options(path=env.path, offset=4096), options(
                "archive_plan", env.path, request_id="second-plan", apply_request_id="start")):
            calls.clear()
            builds.clear()
            reads.clear()
            result = await send(env, value)
            assert result["ok"], result
            assert len(calls) == len(set(calls)) == expected
            assert len(builds) == len(reads) == 1
    # Public synchronous APIs still revalidate on EVERY call; there is no trusted flag.
    ledger = service.store.load(with_ledger=True)
    with monkeypatch.context() as patch:
        checked_sync = Mock(wraps=validate)
        patch.setattr(archive, "validate_parent", checked_sync)
        archive.query(ledger, options(path=env.path, offset=4096))
        assert checked_sync.call_count == expected
        ledger.entries["synthetic-1"]["job"]["response"]["sdk_verified"] = False
        with pytest.raises(bridge.Failure):
            archive.query(ledger, options(path=env.path, offset=4096))


def lock_attempts(monkeypatch, service, count):
    """Signal real lock admission attempts, without timing sleeps or fabricated capacity."""
    acquired = service.journal_read_lock.acquire
    reached = asyncio.Event()
    attempts = 0

    async def acquire():
        nonlocal attempts
        attempts += 1
        if attempts == count:
            reached.set()
        return await acquired()

    monkeypatch.setattr(service.journal_read_lock, "acquire", acquire)
    return reached


@asynccontextmanager
async def claimed_mutation(env, operation):
    before = env.service.jobs["edit"]["response"]["snapshot"]
    value = work_body(operation, env.path, request_id="pending-write",
                      expected_token=before["expected_token"],
                      session_id="other" if operation == "start" else "s")
    task, job = await claim(env, **value)
    try:
        backup = (await prepare(env, job, before)).json()["backup_path"]
        yield value, task, job, outcome(env, job, before, backup, photo="other-copy")
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.anyio
@pytest.mark.parametrize("operation", ["start", "edit"])
@pytest.mark.parametrize("same_id", [False, True])
async def test_mutation_read_busy_preserves_history_after_ack(
    history, monkeypatch, operation, same_id,
):
    env, _ = history
    service = env.service
    assert (await send(env, options("archive_plan", env.path)))["ok"]
    async with claimed_mutation(env, operation) as (value, task, job, result):
        submitted = value if same_id else value | {"request_id": "genuinely-new"}
        revision = service.journal_revision
        async with blocked_validation(env, monkeypatch, submitted) as blocked:
            assert (await finish(env, job, result)).json() == {"ok": True}
            assert (await task).json()["ok"]
            assert service.journal_revision == revision + 1
            blocked.release.set()
            rejected = await blocked.task
        assert rejected.status_code == 409
        assert rejected.json() == {"ok": False, "code": "busy", "may_have_written": same_id}
        assert service.jobs[value["request_id"]]["response"] == result
        assert "genuinely-new" not in service.jobs and not service.failed
        assert service.active is None and not service.events


@pytest.mark.anyio
@pytest.mark.parametrize("operation", ["start", "edit"])
@pytest.mark.parametrize("boundary", ["capacity", "cancelled-slot"])
async def test_mutation_read_busy_preserves_history_at_reader_limits(
    history, monkeypatch, operation, boundary,
):
    env, _ = history
    service = env.service
    async with claimed_mutation(env, operation) as (value, _, _, _):
        async with blocked_validation(env, monkeypatch, options(path=env.path)) as blocked:
            waiters = []
            try:
                if boundary == "capacity":
                    waiting = lock_attempts(monkeypatch, service, workbench.JOURNAL_READ_LIMIT - 1)
                    waiters = [asyncio.create_task(workbench.load_async(service))
                               for _ in range(workbench.JOURNAL_READ_LIMIT - 1)]
                    await asyncio.wait_for(waiting.wait(), 5)
                    assert service.journal_read_waiters == workbench.JOURNAL_READ_LIMIT
                else:
                    blocked.task.cancel()
                    await asyncio.gather(blocked.task, return_exceptions=True)
                    assert not service.journal_read_task.done()
                    assert service.journal_read_waiters == 0
                revision = service.journal_revision
                for request_id, written in ((value["request_id"], True), ("genuinely-new", False)):
                    rejected = await call(env, **(value | {"request_id": request_id}))
                    assert rejected.status_code == 409
                    assert rejected.json() == {"ok": False, "code": "busy",
                                               "may_have_written": written}
                assert service.journal_revision == revision and not service.failed
                assert service.active == value["request_id"]
                assert not service.events[value["request_id"]].is_set()
                assert "genuinely-new" not in service.jobs
            finally:
                for waiter in waiters:
                    waiter.cancel()
                await asyncio.gather(*waiters, return_exceptions=True)


@pytest.mark.anyio
@pytest.mark.parametrize("cancel_reader", [False, True])
@pytest.mark.parametrize("cancellations", [0, 2])
@pytest.mark.parametrize("operation", ["archives", "archive_plan"])
async def test_shutdown_drains_reader_before_unlock_even_when_cancelled(
    tmp_path, monkeypatch, cancel_reader, cancellations, operation,
):
    ready = asyncio.get_running_loop().create_future()
    stop = asyncio.Event()

    async def lifespan_owner():
        async with running(tmp_path, wait=3) as env:
            first = await start(env)
            await mutate(env, "edit", first["snapshot"])
            ready.set_result(env)
            await stop.wait()

    owner = asyncio.create_task(lifespan_owner())
    waiters = []
    try:
        env = await asyncio.wait_for(asyncio.shield(ready), 5)
        service, closed = env.service, threading.Event()
        read_finished, draining = threading.Event(), asyncio.Event()
        store = service.store
        real_load, real_check, real_close = store.load, store.check, store.close
        real_drain, real_shield = service._drain_journal_reads, asyncio.shield
        shield_waits = asyncio.Queue()
        loads = []
        cache, cache_value = service.cache, copy.deepcopy(service.cache)
        cache_id, revision = service.cache_request_id, service.journal_revision
        job_ids = set(service.jobs)
        parent_bytes = {p.name: p.read_bytes() for p in store.jobs.iterdir()}
        audit_before = audit_records(tmp_path)
        save_calls, record_calls = Mock(wraps=store.save), Mock(wraps=service.record)

        def checked():
            assert not closed.is_set(), "Store accessed after close"
            real_check()

        def loaded(*args, **kwargs):
            checked()
            loads.append(1)
            result = real_load(*args, **kwargs)
            checked()  # Exercise the actual service.lock FD after the blocked validator.
            read_finished.set()
            return result

        def close():
            try:
                assert read_finished.is_set(), "Store closed while validator still running"
                assert service.journal_read_task is None
                assert service.journal_read_waiters == 0
                assert not service.journal_read_lock.locked()
            finally:
                real_close()
                closed.set()

        async def drain():
            draining.set()
            return await real_drain()

        def shield(awaitable):
            future = real_shield(awaitable)
            if asyncio.current_task() is owner:
                shield_waits.put_nowait(future)
            return future

        monkeypatch.setattr(store, "load", loaded)
        monkeypatch.setattr(store, "check", checked)
        monkeypatch.setattr(store, "close", close)
        monkeypatch.setattr(service, "_drain_journal_reads", drain)
        monkeypatch.setattr(asyncio, "shield", shield)
        monkeypatch.setattr(store, "save", save_calls)
        monkeypatch.setattr(service, "record", record_calls)
        async with blocked_validation(env, monkeypatch, options(operation, env.path)) as blocked:
            if cancel_reader:
                blocked.task.cancel()
                await asyncio.gather(blocked.task, return_exceptions=True)
                assert not service.journal_read_task.done()
            else:
                queued = lock_attempts(monkeypatch, service, 2)
                waiters = [asyncio.create_task(workbench.load_async(service)) for _ in range(2)]
                await asyncio.wait_for(queued.wait(), 5)
                assert service.journal_read_waiters == 3
            stop.set()
            await asyncio.wait_for(draining.wait(), 5)
            await asyncio.wait_for(shield_waits.get(), 5)
            assert service.closing
            for _ in range(cancellations):
                owner.cancel()
                # Observing the next real shield proves cancellation was caught, with
                # no wall-clock delay and no synthetic replacement of the drain.
                await asyncio.wait_for(shield_waits.get(), 5)
                assert not owner.done() and not closed.is_set()
            for _ in range(2):
                with pytest.raises(bridge.Failure, match="busy"):
                    await workbench.load_async(service)
            with pytest.raises(bridge.Failure, match="busy"):
                workbench.load(service)
            assert loads == [1] and not read_finished.is_set() and not closed.is_set()
            # A second FD, not a second Store: prove the OS advisory lock is still owned.
            fd = bridge.os.open(store.root / "service.lock", bridge.os.O_RDWR)
            try:
                with pytest.raises(BlockingIOError):
                    bridge.flock(fd, bridge.LOCK_EX | bridge.LOCK_NB)
                blocked.release.set()
                result = await asyncio.wait_for(asyncio.gather(owner, return_exceptions=True), 5)
                if cancellations:
                    assert isinstance(result[0], asyncio.CancelledError) and owner.cancelled()
                else:
                    assert result == [None]
                bridge.flock(fd, bridge.LOCK_EX | bridge.LOCK_NB)
            finally:
                bridge.os.close(fd)
            if not cancel_reader:
                rejected = await blocked.task
                assert rejected.status_code == 409 and rejected.json()["code"] == "busy"
                assert rejected.json()["may_have_written"] is False
            else:
                assert blocked.task.cancelled()
        replies = await asyncio.gather(*waiters, return_exceptions=True)
        assert all(isinstance(exc, bridge.Failure) and exc.code == "busy" for exc in replies)
        assert closed.is_set() and read_finished.is_set() and loads == [1]
        assert not service.failed and service.journal_read_task is None
        assert service.journal_read_waiters == 0 and not service.journal_read_lock.locked()
        with pytest.raises(bridge.Failure, match="busy"):
            await workbench.load_async(service)
        assert loads == [1]
        # The public archive_plan must never cross admission after closing, even
        # when its pure candidate projection finishes successfully in the reader.
        save_calls.assert_not_called()
        record_calls.assert_not_called()  # In particular, no archive_prepared audit.
        assert "archive-1" not in service.jobs and set(service.jobs) == job_ids
        assert service.journal_revision == revision
        assert service.cache is cache and service.cache == cache_value
        assert service.cache_request_id == cache_id
        assert {p.name: p.read_bytes() for p in store.jobs.iterdir()} == parent_bytes
        assert audit_records(tmp_path) == audit_before
    finally:
        stop.set()
        for waiter in waiters:
            waiter.cancel()
        await asyncio.wait_for(asyncio.gather(owner, *waiters, return_exceptions=True), 5)
