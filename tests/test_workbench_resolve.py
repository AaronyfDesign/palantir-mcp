"""F5: synthetic SDK observations and one real Store, never a host/UI operation."""

import asyncio
import copy
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import Mock

import pytest
from test_bridge import Clock, call, claim, finish, poll, prepare, running, seed, snapshot
from test_masks import arguments as mask_arguments
from test_masks import group
from test_snapshot_write_probe import args as write_probe_args
from test_snapshot_write_probe import capability
from test_workbench import body, inspect, mutate, request, send, start
from test_workflow_bridge import commit as work_commit
from test_workflow_bridge import observe, workflow

from palantir_mcp import bridge, masks, workbench
from palantir_mcp.settings import Level


def probe_body(env, scope="master", **kwargs):
    return {"action": "workbench", "operation": "resolve_inspect", "path": env.path,
            "session_id": "s", "failed_request_id": "failed", "scope": scope, **kwargs}


def resolve_body(env, master, source, **kwargs):
    return {"action": "workbench", "operation": "resolve", "path": env.path,
            "session_id": "s", "failed_request_id": "failed", "request_id": "resolve-1",
            "master_probe_request_id": master["request_id"],
            "source_probe_request_id": source["request_id"],
            "expected_token": source["snapshot"]["expected_token"],
            "disposition": "baseline_verified", "confirmed": True,
            "confirmed_by": "Fixture human", "note": "Manually checked and restored full baseline.",
            **kwargs}


async def fail_edit(env, before=None, *, operation="edit", written=True, **kwargs):
    before = before or (await start(env))["snapshot"]
    value = body(operation, env.path, request_id="failed",
                 expected_token=before["expected_token"], **kwargs)
    task, job = await claim(env, **value)
    await prepare(env, job, before)
    result = {"ok": False, "code": "readback_mismatch", "may_have_written": written}
    if "Exposure2012" in value.get("params", {}):
        result["readback_mismatches"] = {
            "Exposure2012": {"expected": value["params"]["Exposure2012"], "actual": 0}}
    assert (await finish(env, job, result)).json() == {"ok": True}
    return before, (await task).json()


async def probe(env, before, scope="master", **kwargs):
    task, job = await claim(env, **probe_body(env, scope, **kwargs))
    assert set(job) == bridge.ENVELOPE | {"action", "path", "target"}
    fresh = copy.deepcopy(before) | {"expected_token": "probe-" + job["request_id"]}
    assert (await finish(env, job, {"ok": True, "code": "ok", "snapshot": fresh})).json() == {
        "ok": True}
    return (await task).json()


async def probes(env, before):
    master = await probe(env, snapshot(env))
    assert master["ok"], master
    source = await probe(env, before, "source", master_probe_request_id=master["request_id"])
    assert source["ok"], source
    return master, source


@pytest.mark.anyio
async def test_resolve_single_journal_original_bytes_idempotency_restart_and_ownership(tmp_path):
    async with running(tmp_path) as env:
        before, failed = await fail_edit(env)
        original = {p.name: p.read_bytes() for p in env.service.store.jobs.iterdir()}
        master, source = await probes(env, before)
        value = resolve_body(env, master, source)
        head = (await request(env, "get"))["session"]["candidates"]
        creation = copy.deepcopy(env.service.creation(before))
        count = len(env.service.jobs)
        receipt = await send(env, value)
        assert receipt["ok"], receipt
        assert len(env.service.jobs) == count + 1 and env.service.active is None
        assert env.service.cache is None and env.service.creation(before) == creation
        assert env.service.mask_owned(before)
        assert (await poll(env)).json()["job"] is False
        session = (await request(env, "get"))["session"]
        assert not session["blocked"] and session["pending"] == []
        assert session["candidates"] == head and len(session["resolutions"]) == 1
        assert (await request(env, "result", request_id="failed")) == failed
        assert (await send(env, value)) == receipt
        for key, change in (("confirmed_by", "Other human"), ("note", "different"),
                            ("expected_token", "new")):
            assert (await send(env, value | {key: change}))["code"] == "request_id_conflict"
        conflict = await send(env, value | {"request_id": "resolve-2"})
        assert conflict["code"] == "resolution_conflict"
        for name, data in original.items():
            assert (env.service.store.jobs / name).read_bytes() == data
        local = env.service.store.load()["resolve-1"]
        assert local["action"] == "work_resolve" and local["state"] == "done"
        assert local["claimed"] is False and "workflow" not in local and "intent" not in local
        assert set(p.name for p in env.service.store.root.iterdir()) == {
            "jobs", "backups", "service.lock"}
        assert (await finish(env, {**local, "protocol": 1}, {"ok": True})).status_code == 409
    async with running(tmp_path, level=Level.READ) as env:
        assert (await request(env, "result", request_id="resolve-1")) == receipt
        assert (await request(env, "result", request_id="failed")) == failed
        assert not (await request(env, "get"))["session"]["blocked"]
        assert (await send(env, value))["code"] == "level_denied"
        assert (await poll(env)).json()["job"] is False
    async with running(tmp_path) as env:
        assert (await send(env, value)) == receipt  # Before cache/TTL/worker checks.
        current = (await inspect(env, before))["snapshot"]
        assert (await request(env, "edit", request_id="after-restart",
                              expected_token=current["expected_token"]))["code"] == "ownership_lost"
        assert not env.service.mask_owned(current)


@pytest.mark.anyio
@pytest.mark.parametrize("scope", ["master", "source"])
@pytest.mark.parametrize("field", ["settings", "copy_name", "is_virtual_copy"])
async def test_full_source_master_drift_cannot_be_accepted(tmp_path, scope, field):
    async with running(tmp_path) as env:
        before, failed = await fail_edit(env)
        original = (env.service.store.jobs / bridge.filename("failed")).read_bytes()
        parent = await probe(env, snapshot(env)) if scope == "source" else None
        changed = copy.deepcopy(snapshot(env) if scope == "master" else before)
        if field == "settings":
            changed["settings"]["FullSDK"]["curves"][1] = None
        elif field == "copy_name":
            changed[field] = "renamed"
        else:
            changed[field] = not changed[field]
        kwargs = {"master_probe_request_id": parent["request_id"]} if parent else {}
        rejected = await probe(env, changed, scope, **kwargs)
        assert rejected["code"] == ("master_drift" if scope == "master" else "source_drift")
        assert "snapshot" not in rejected
        assert (await request(env, "result", request_id=rejected["request_id"]))["code"] == (
            rejected["code"])
        assert (await request(env, "get"))["session"]["blocked"]
        # Human restores the complete known baseline; no old observation is relabeled.
        master, source = await probes(env, before)
        assert (await send(env, resolve_body(env, master, source)))["ok"]
        assert (env.service.store.jobs / bridge.filename("failed")).read_bytes() == original
        assert (await request(env, "result", request_id="failed")) == failed
        assert (await request(env, "result", request_id=rejected["request_id"]))["code"] == (
            rejected["code"])


@pytest.mark.anyio
@pytest.mark.parametrize("stage", ["queued", "claimed", "unknown"])
async def test_nonterminal_never_resolves_even_with_manual_confirmation(
    tmp_path, stage, monkeypatch,
):
    async with running(tmp_path, wait=.05) as env:
        before = (await start(env))["snapshot"]
        value = body("edit", env.path, request_id="failed",
                     expected_token=before["expected_token"])
        if stage == "queued":
            task = asyncio.create_task(send(env, value))
            for _ in range(100):
                if env.service.active:
                    break
                await asyncio.sleep(.001)
        else:
            if stage == "unknown":
                # Only the timeout stage is shortened; queued/claimed keep their normal budget.
                monkeypatch.setattr(bridge, "APPLY_CLAIM_WAIT", env.service.wait_seconds)
            task, _ = await claim(env, **value)
            if stage == "unknown":
                await task
        assert env.service.jobs["failed"]["state"] == stage
        count = len(env.service.jobs)
        result = await send(env, probe_body(env))
        assert result["code"] == "resolution_not_allowed"
        fake = {"request_id": "fake", "snapshot": before}
        assert (await send(env, resolve_body(env, fake, fake)))["code"] == "resolution_not_allowed"
        assert len(env.service.jobs) == count
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.anyio
@pytest.mark.parametrize("operation,mode", [("start", "working"), ("version", "working"),
    ("edit", "episode"), ("candidate", "episode"), ("replay", "episode")])
async def test_clone_start_episode_failures_rejected(tmp_path, operation, mode):
    async with running(tmp_path) as env:
        before = await seed(env) if operation == "start" else (await start(env, mode))["snapshot"]
        kwargs = {"candidate_id": "other"} if operation in {"candidate", "replay"} else {}
        await fail_edit(env, before, operation=operation, **kwargs)
        assert (await send(env, probe_body(env)))["code"] == "resolution_not_allowed"


@pytest.mark.anyio
@pytest.mark.parametrize("delta", [-1, 29.999, 30, 31])
@pytest.mark.parametrize("point", ["source", "resolve"])
async def test_entire_window_from_master_admission_strictly_less_than_30(tmp_path, delta, point):
    clock = Clock()
    async with running(tmp_path, clock=clock) as env:
        before, _ = await fail_edit(env)
        master = await probe(env, snapshot(env))
        source = None
        if point == "resolve":
            source = await probe(env, before, "source",
                                 master_probe_request_id=master["request_id"])
        clock.now += delta
        await poll(env)
        if point == "source":
            if 0 <= delta < 30:
                source = await probe(env, before, "source",
                                     master_probe_request_id=master["request_id"])
                assert source["ok"]
                return
            result = await send(env, probe_body(env, "source",
                                                master_probe_request_id=master["request_id"]))
        else:
            result = await send(env, resolve_body(env, master, source))
        assert result["ok"] is (0 <= delta < 30), result
        if not result["ok"]:
            assert result["code"] == "stale_token"
            assert (await request(env, "get"))["session"]["blocked"]


@pytest.mark.anyio
@pytest.mark.parametrize("point", ["source", "resolve"])
async def test_replaced_cache_even_identical_snapshot_does_not_rebind_probe(tmp_path, point):
    async with running(tmp_path) as env:
        before, _ = await fail_edit(env)
        master = await probe(env, snapshot(env))
        if point == "source":
            await observe(env, master["snapshot"])
            value = probe_body(env, "source", master_probe_request_id=master["request_id"])
        else:
            source = await probe(env, before, "source",
                                 master_probe_request_id=master["request_id"])
            await observe(env, source["snapshot"])
            value = resolve_body(env, master, source)
        assert (await send(env, value))["code"] == "stale_token"


@pytest.mark.anyio
@pytest.mark.parametrize("key,value", [("confirmed", False), ("confirmed", 1),
    ("confirmed", "true"), ("confirmed_by", " "), ("confirmed_by", "a\n"),
    ("confirmed_by", "x" * 129), ("note", ""), ("note", "x\x00"), ("note", "x" * 2001),
    ("disposition", "accept_current"), ("settings", {}), ("ownership", True)])
async def test_human_confirmation_required_never_inferred(tmp_path, key, value):
    async with running(tmp_path) as env:
        before, _ = await fail_edit(env)
        master, source = await probes(env, before)
        original = resolve_body(env, master, source)
        assert (await send(env, original | {key: value}))["code"] == "invalid_request"
        for required in ("confirmed", "confirmed_by", "note"):
            missing = {k: v for k, v in original.items() if k != required}
            assert (await send(env, missing))["code"] == "invalid_request"
        assert (await request(env, "get"))["session"]["blocked"]


@pytest.mark.anyio
@pytest.mark.parametrize("operation", ["resolve_inspect", "resolve"])
@pytest.mark.parametrize("level,roots,code", [(Level.READ, True, "level_denied"),
    (Level.PATCH, False, "root_required"), (Level.FULL, False, "root_required")])
async def test_permission_gate_before_any_photo_or_store_io(tmp_path, monkeypatch, operation,
                                                          level, roots, code):
    async with running(tmp_path, level=level, roots=roots) as env:
        guard = Mock(side_effect=AssertionError("no IO before gate"))
        monkeypatch.setattr(env.service, "photo", guard)
        monkeypatch.setattr(env.service.store, "load", guard)
        fake = {"request_id": "probe", "snapshot": {"expected_token": "t"}}
        value = probe_body(env) if operation == "resolve_inspect" else resolve_body(env, fake, fake)
        assert (await send(env, value))["code"] == code
        guard.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("point", ["audit", "save", "after_save"])
async def test_persistence_faults_fail_closed_and_restart_uses_only_journal(tmp_path, monkeypatch,
                                                                         point):
    async with running(tmp_path) as env:
        before, failed = await fail_edit(env)
        master, source = await probes(env, before)
        value = resolve_body(env, master, source)
        original = (env.service.store.jobs / bridge.filename("failed")).read_bytes()
        save = env.service.store.save
        def broken(*args, **kwargs):
            if point == "after_save":
                save(*args, **kwargs)
            raise OSError("private storage failure")
        monkeypatch.setattr(env.service, "record", broken) if point == "audit" else (
            monkeypatch.setattr(env.service.store, "save", broken))
        result = await send(env, value)
        assert result["code"] == "storage_failed" and result["durable"] is False
        assert env.service.failed
        assert (env.service.store.jobs / bridge.filename("failed")).read_bytes() == original
    async with running(tmp_path) as env:
        session = (await request(env, "get"))["session"]
        assert session["blocked"] is (point != "after_save")
        assert (await request(env, "result", request_id="failed")) == failed
        if point == "after_save":
            assert (await send(env, value))["ok"]
        assert (await poll(env)).json()["job"] is False


@pytest.mark.anyio
@pytest.mark.parametrize("mutation", ["state", "claimed", "workflow", "checksum", "snapshot",
                                       "binding", "parent", "time", "confirmation"])
async def test_corrupt_resolution_evidence_rejected_by_store_and_restart(tmp_path, mutation):
    # This tests durable evidence validation, not sub-second disk/worker latency.
    # Keep the production queue budget while constructing the prerequisite jobs.
    async with running(tmp_path, wait=3) as env:
        before, _ = await fail_edit(env)
        master, source = await probes(env, before)
        assert (await send(env, resolve_body(env, master, source)))["ok"]
        jobs = env.service.store.load()
        local = copy.deepcopy(jobs["resolve-1"])
        if mutation in {"state", "claimed", "workflow"}:
            local[mutation] = {"state": "queued", "claimed": True, "workflow": {}}[mutation]
        elif mutation == "checksum":
            local["resolution"]["failed_job_checksum"] = "bad"
        elif mutation == "binding":
            local["resolution"]["source_entry_request_id"] = "missing"
        elif mutation == "time":
            local["resolution"]["checked_at"] += 30
        elif mutation == "confirmation":
            local["request"]["confirmed"] = False
            local["fingerprint"] = bridge.digest(local["request"])
        else:
            changed = copy.deepcopy(jobs[source["request_id"]])
            if mutation == "snapshot":
                changed["response"]["snapshot"]["settings"]["FullSDK"] = {"forged": True}
            else:
                changed["intent"]["master_probe_request_id"] = source["request_id"]
            env.service.store.save(changed)
        env.service.store.save(local)
        with pytest.raises(OSError):
            env.service.store.load()
        result = await request(env, "get")
        assert result["code"] == "storage_failed" and env.service.failed
    with pytest.raises(OSError):
        async with running(tmp_path):
            pytest.fail("corrupt local action must not reach restart transitions")


@pytest.mark.anyio
async def test_multiple_resolutions_keep_historical_revision_binding_and_noop_history(tmp_path):
    async with running(tmp_path) as env:
        before, old_failure = await fail_edit(env)
        master, source = await probes(env, before)
        first = resolve_body(env, master, source)
        first_receipt = await send(env, first)
        assert first_receipt["ok"]
        fresh = (await inspect(env, before))["snapshot"]
        edited = await mutate(env, "edit", fresh, request_id="edit-1")
        archived = await mutate(env, "version", edited["snapshot"], request_id="archive")
        assert archived["workbench"]["version"] == 2
        fresh = (await inspect(env, edited["snapshot"]))["snapshot"]
        task, job = await claim(env, **body("edit", env.path, request_id="failed-2",
            expected_token=fresh["expected_token"], params={"Exposure2012": 2}))
        assert (await finish(env, job, {"ok": False, "code": "sdk_error",
                                       "may_have_written": True})).json() == {"ok": True}
        failure2 = (await task).json()
        master = await probe(env, snapshot(env), failed_request_id="failed-2")
        source = await probe(env, fresh, "source", failed_request_id="failed-2",
                             master_probe_request_id=master["request_id"])
        second = resolve_body(env, master, source, request_id="resolve-2",
                              failed_request_id="failed-2")
        second_receipt = await send(env, second)
        assert second_receipt["ok"], second_receipt
        assert second_receipt["resolution"]["source_entry_request_id"] == "edit-1"
        assert (await request(env, "result", request_id="failed")) == old_failure
        # Same in-memory epoch still owns the work copy. Explicit fresh inspect is mandatory.
        assert (await request(env, "edit", request_id="new",
                              expected_token=source["snapshot"]["expected_token"]))[
                                  "code"] == "stale_token"
        fresh = (await inspect(env, fresh))["snapshot"]
        edited_again = await mutate(env, "edit", fresh, request_id="edit-3",
                                    params={"Exposure2012": 2})
        assert edited_again["workbench"]["version"] == 3
    async with running(tmp_path) as env:
        assert (await send(env, first)) == first_receipt
        assert (await send(env, second)) == second_receipt
        assert (await request(env, "result", request_id="failed-2")) == failure2
        session = (await request(env, "get"))["session"]
        assert not session["blocked"] and len(session["resolutions"]) == 2
        assert session["candidates"]["main"]["head"]["version"] == 3


@pytest.mark.anyio
@pytest.mark.parametrize("point", ["admit", "audit", "file_fsync"])
async def test_slow_io_cannot_commit_after_full_window(tmp_path, monkeypatch, point):
    clock = Clock()
    async with running(tmp_path, clock=clock) as env:
        before, _ = await fail_edit(env)
        master, source = await probes(env, before)
        value = resolve_body(env, master, source)
        if point == "file_fsync":
            real = bridge.os.fsync
            def delayed(fd):
                real(fd)
                clock.now = 130
            monkeypatch.setattr(bridge.os, "fsync", delayed)
        else:
            owner = env.service.store if point == "admit" else env.service
            name = "admit" if point == "admit" else "record"
            real = getattr(owner, name)
            def delayed(*args, **kwargs):
                result = real(*args, **kwargs)
                clock.now = 130
                return result
            monkeypatch.setattr(owner, name, delayed)
        denied = await send(env, value)
        assert denied["code"] == "stale_token", denied
        assert "resolve-1" not in env.service.jobs
        assert not (env.service.store.jobs / bridge.filename("resolve-1")).exists()
        assert not list(env.service.store.jobs.glob(".tmp-*"))
        assert (await request(env, "get"))["session"]["blocked"]


@pytest.mark.anyio
@pytest.mark.parametrize("scope", ["master", "source"])
async def test_probe_admission_time_not_completion_time_controls_window(tmp_path, scope):
    clock = Clock()
    async with running(tmp_path, clock=clock) as env:
        before, _ = await fail_edit(env)
        if scope == "master":
            value, actual = probe_body(env), snapshot(env)
        else:
            master = await probe(env, snapshot(env))
            value = probe_body(env, "source", master_probe_request_id=master["request_id"])
            actual = before
        task, job = await claim(env, **value)
        clock.now += 30
        actual = actual | {"expected_token": "late"}
        assert (await finish(env, job, {"ok": True, "code": "ok", "snapshot": actual})).json() == {
            "ok": True}
        observed = (await task).json()
        assert observed["ok"]  # Historical observation, not a freshness promise.
        if scope == "master":
            denied = await send(env, probe_body(env, "source",
                master_probe_request_id=observed["request_id"]))
        else:
            denied = await send(env, resolve_body(env, master, observed))
        assert denied["code"] == "stale_token"
        assert (await request(env, "get"))["session"]["blocked"]


@pytest.mark.anyio
async def test_stale_probe_epoch_does_not_resolve_but_fresh_probes_do_not_grant_ownership(tmp_path):
    async with running(tmp_path) as env:
        before, _ = await fail_edit(env)
        master, source = await probes(env, before)
        value = resolve_body(env, master, source)
    async with running(tmp_path) as env:
        await poll(env)
        assert (await send(env, value))["code"] == "stale_token"
        master, source = await probes(env, before)
        assert (await send(env, resolve_body(env, master, source)))["ok"]
        assert not env.service.mask_owned(before)
        fresh = (await inspect(env, before))["snapshot"]
        assert (await request(env, "edit", request_id="after",
                              expected_token=fresh["expected_token"]))["code"] == "ownership_lost"


@pytest.mark.anyio
async def test_mixed_probe_pairs_unknown_family_and_global_busy_rejected(tmp_path):
    async with running(tmp_path, wait=.05) as env:
        before, _ = await fail_edit(env)
        master1, source1 = await probes(env, before)
        master2, source2 = await probes(env, before)
        mixed = resolve_body(env, master1, source2)
        assert (await send(env, mixed))["code"] == "resolution_evidence_invalid"
        old = resolve_body(env, master1, source1)
        assert (await send(env, old))["code"] == "stale_token"
        # A low-level same-family job is outside session projection, yet blocks resolution.
        task, job = await claim(env, "work_snapshot", target=bridge.target_of(before))
        assert (await send(env, probe_body(env)))["code"] == "busy"
        await task
        assert env.service.jobs[job["request_id"]]["state"] == "unknown"
        env.service.clock.now += 6
        await poll(env, instance="other-generation")
        assert env.service.active is None
        assert (await send(env, probe_body(env)))["code"] == "session_blocked"


def path_alias(path, kind):
    photo = Path(path)
    if kind == "dot":
        return f"{photo.parent}/./{photo.name}"
    if kind == "dotdot":
        directory = photo.parent / "subdirectory"
        directory.mkdir()
        return f"{directory}/../{photo.name}"
    if kind == "repeated_separator":
        return f"{photo.parent}//{photo.name}"
    assert kind == "directory_symlink"
    alias = photo.parent / "alias"
    alias.symlink_to(photo.parent, target_is_directory=True)
    return str(alias / photo.name)


async def assert_unknown_blocks_resolution(env, failed, unknown, original, *,
                                          code="session_blocked", readable_unknown=True):
    active = env.service.active
    assert (active is None) is (code != "busy")
    assert env.service.jobs[unknown["request_id"]]["state"] == "unknown"
    assert (await poll(env)).json()["job"] is False
    count, cached = len(env.service.jobs), env.service.cache
    fake = {"request_id": "unused-probe", "snapshot": {"expected_token": "unused-token"}}
    # All admission paths must reject before evidence/cache/epoch checks, not merely
    # fail later for these deliberately unusable probe IDs.
    values = [probe_body(env), probe_body(env, "source", master_probe_request_id="unused-probe"),
              resolve_body(env, fake, fake)]
    for value in values:
        denied = await call(env, **value)
        assert denied.status_code == 409 and denied.json()["code"] == code, (
            value, denied.json())
    session = (await request(env, "get"))["session"]
    assert session["blocked"] and not session["resolutions"]
    assert (await request(env, "result", request_id="failed")) == failed
    if readable_unknown:
        assert (await call(env, "result", path=unknown["path"],
                           request_id=unknown["request_id"])).json() == unknown
    assert len(env.service.jobs) == count and env.service.cache is cached
    assert not env.service.failed and env.service.active == active
    assert (await poll(env)).json()["job"] is False
    for name, data in original.items():
        assert (env.service.store.jobs / name).read_bytes() == data


@pytest.mark.anyio
@pytest.mark.parametrize("alias_kind", ["dot", "dotdot", "repeated_separator", "directory_symlink"])
@pytest.mark.parametrize("target", ["master", "source", "sibling"])
async def test_low_level_alias_unknown_survives_restart_blocks_resolution(tmp_path, alias_kind,
                                                                        target):
    async with running(tmp_path, wait=.05) as env:
        before, failed = await fail_edit(env)
        alias = path_alias(env.path, alias_kind)
        reference = snapshot(env) if target == "master" else before
        reference = bridge.target_of(reference) | {"path": alias}
        if target == "sibling":
            reference["photo_id"] = "untracked-virtual-copy"
        # Real low-level ASGI admission/claim, no workbench intent or worker result.
        task, job = await claim(env, "work_snapshot", path=alias, target=reference)
        unknown = (await task).json()
        assert unknown["code"] == "unknown_outcome"
        stored = env.service.store.load()[job["request_id"]]
        assert stored["state"] == "unknown" and stored["claimed"] is True
        assert stored["path"] == stored["request"]["path"] == stored["target"]["path"] == alias
        assert "intent" not in stored and env.service.active == job["request_id"]
        original = {p.name: p.read_bytes() for p in env.service.store.jobs.iterdir()}
    async with running(tmp_path) as env:
        await assert_unknown_blocks_resolution(env, failed, unknown, original)
        # Global blocking does not relax raw-path result/token binding.
        mismatch = await call(env, "result", path=env.path, request_id=unknown["request_id"])
        assert mismatch.json()["code"] == "target_mismatch"
        assert not env.service.mask_owned(before)


@asynccontextmanager
async def side_effect_running(tmp_path, action, **kwargs):
    if action in bridge.TIMING_ACTIONS:
        from test_snapshot_timing_bridge import running as timing_running

        async with timing_running(tmp_path, **kwargs) as env:
            env.path = path_alias(env.path, "dot")
            yield env
        return
    options = {}
    if action == "snapshot_write_probe":
        catalog = tmp_path.resolve() / "photos" / "discardable.lrcat"
        catalog.parent.mkdir(exist_ok=True)
        catalog.touch(exist_ok=True)
        options = {"snapshot_probe_catalog": str(catalog),
                   "snapshot_write_probe_allow": ("create",)}
    async with running(tmp_path, **options, **kwargs) as env:
        if action == "snapshot_write_probe":
            # A/B require canonical wire paths. Put F5 on the alias instead so the
            # real B job still exercises global blocking across path spellings.
            env.path = path_alias(env.path, "dot")
        yield env


def _sample_lr_ops(action: str, photo_path: str) -> dict:
    parent = str(Path(photo_path).resolve().parent)
    resolved = str(Path(photo_path).resolve())
    samples = {
        "preset_list": {},
        "vc_list": {},
        "auto_tone": {},
        "reset_develop": {},
        "crop_apply": {"reset": True},
        "profile_apply": {"CameraProfile": "Adobe Color"},
        "preset_apply": {"name": "Portra 400"},
        "metadata_set": {"rating": 3},
        "export_image": {"output_dir": parent, "filename_stem": "out_01", "format": "JPEG"},
        "mask_edit": {"correction_id": "corr-1", "active": True},
        "mask_delete": {"correction_id": "corr-1"},
        "mask_geom_create": {
            "mask_type": "linear_gradient",
            "geometry": {"ZeroX": 0.5, "ZeroY": 0.0, "FullX": 0.5, "FullY": 0.5},
            "params": {"LocalExposure2012": 0.25},
        },
        "wb_preset": {"WhiteBalance": "Daylight"},
        "rotate_flip": {"op": "rotate_right"},
        "upright_apply": {"PerspectiveUpright": 1},
        "panel_toggle": {"EnableToneCurve": True},
        "hdr_apply": {"HDREditMode": 1},
        "vc_rename": {"copy_name": "Palantir Ops r1"},
        "sync_settings": {"target_paths": [resolved], "modules": ["basic"]},
    }
    return samples[action]


async def side_effect_request(env, action, path):
    """Build an authorized primitive through HTTP observations/creation, not cache injection."""
    local = copy.copy(env)
    local.path = path
    if action in bridge.TIMING_ACTIONS:
        from test_snapshot_timing_bridge import ready
        from test_snapshot_timing_bridge import request as timing_request

        local.path = str(Path(path).resolve(strict=True))
        assert local.path != env.path and Path(local.path).samefile(env.path)
        return timing_request(local, await ready(local), rid="outside-job")
    if action == "snapshot_write_probe":
        local.path = str(Path(path).resolve(strict=True))
        assert local.path != env.path and Path(local.path).samefile(env.path)
        catalog = env.service.snapshot_probe_catalog
        cap = await capability(local, catalog)
        stored = env.service.store.load()[cap["request_id"]]
        assert stored["state"] == "done" and stored["claimed"] and stored["response"]["ok"]
        value = {"action": action, **write_probe_args(local, catalog, "outside-job")}
        assert stored["target"] == value["target"]
        assert stored["server_epoch"] == env.service.epoch
        assert stored["instance_id"] == env.service.instance
        return value
    before = snapshot(local)
    if action in masks.WRITE_ACTIONS:
        before["settings"][masks.GROUPS] = [group()]
    if action == "work_snapshot":
        return {"action": action, "path": path, "target": bridge.target_of(before)}
    await observe(local, before)
    if action in bridge.LR_OPS_ACTIONS:
        value = {"action": action, "path": path, "request_id": "outside-job"}
        if action in bridge.LR_OPS_TOKEN_ACTIONS:
            value["expected_token"] = before["expected_token"]
        ops = _sample_lr_ops(action, path)
        if ops:
            value["ops"] = ops
        return value
    if action == "mask_update":
        created, _, _ = await work_commit(local, before, rid="outside-copy")
        before = created["snapshot"]
        assert env.service.mask_owned(before)
    if action in masks.WRITE_ACTIONS:
        return {"action": action, **mask_arguments(before, action, rid="outside-job")}
    value = {"action": action, "path": path, "request_id": "outside-job",
             "expected_token": before["expected_token"], "params": {"Exposure2012": 1}}
    if action == "work_apply":
        value["workflow"] = workflow()
    return value


@pytest.mark.anyio
@pytest.mark.parametrize("action", sorted(bridge.SIDE_EFFECT_ACTIONS))
async def test_all_side_effect_actions_alias_unknown_and_pending_global_guard(tmp_path,
                                                                           monkeypatch, action):
    monkeypatch.setattr(bridge, "MASK_CLAIM_WAIT", .05)
    async with side_effect_running(
        tmp_path, action, wait=3 if action in bridge.TIMING_ACTIONS else .05,
    ) as env:
        _, failed = await fail_edit(env)
        value = await side_effect_request(env, action, path_alias(env.path, "dot"))
        if action in bridge.APPLY_ACTIONS:
            # Match this unknown-model fixture's existing short D6/queue budget.
            monkeypatch.setattr(bridge, "APPLY_CLAIM_WAIT", env.service.wait_seconds)
        elif action in bridge.TIMING_ACTIONS:
            # Shorten only the unanswered B2 claim, after the real D3/A/snapshot setup.
            monkeypatch.setattr(bridge.snapshot_timing_bridge, "CLAIM_WAIT", .05)
        task, job = await claim(env, **value)
        unknown = (await task).json()
        assert unknown["code"] == "unknown_outcome"
        stored = env.service.store.load()[job["request_id"]]
        assert stored["state"] == "unknown" and "intent" not in stored
        if action == "snapshot_write_probe":
            assert stored["claimed"] is True and stored["request"] == value
            assert stored["permit"] == job["permit"] == {
                "catalog_id": env.service.snapshot_probe_catalog,
                "allow_roots": [str(root) for root in env.settings.allow_roots],
                "operations": ["create"]}
        elif action in bridge.TIMING_ACTIONS:
            assert stored["claimed"] is True and stored["request"] == value
            child = env.service.store.load()[value["create"]["request_id"]]
            assert child["state"] == "unknown" and child["claimed"] is True
            assert child["request"] == value["create"]
        # Isolate admission for every pending state without the active-slot guard.
        # Real mask/B restart retains its active slot and must still return busy below.
        ledger = workbench.load(env.service)
        idle = copy.copy(env.service)
        idle.active = None
        idle.photo = Mock(side_effect=AssertionError("no historical path lookups"))
        for state in ("queued", "claimed", "unknown"):
            pending = copy.deepcopy(stored) | {"state": state}
            ledger.jobs[job["request_id"]] = pending
            with pytest.raises(bridge.Failure, match="^session_blocked$") as denied:
                workbench.resolution_admission(idle, ledger, probe_body(env))
            assert denied.value.status == 409
            assert pending == stored | {"state": state}
        idle.photo.assert_not_called()
        original = {p.name: p.read_bytes() for p in env.service.store.jobs.iterdir()}
    async with side_effect_running(tmp_path, action) as env:
        code = ("busy" if action in (masks.WRITE_ACTIONS | bridge.PROBE_WRITE_ACTIONS
                                    | bridge.TIMING_ACTIONS) else "session_blocked")
        await assert_unknown_blocks_resolution(env, failed, unknown, original, code=code)


@pytest.mark.anyio
@pytest.mark.parametrize("action", sorted(bridge.SIDE_EFFECT_ACTIONS))
@pytest.mark.parametrize("state", ["done", "expired"])
async def test_terminal_low_level_actions_do_not_block_resolution(tmp_path, action, state):
    async with side_effect_running(
        tmp_path, action, wait=3 if action in bridge.TIMING_ACTIONS else .05,
    ) as env:
        before, _ = await fail_edit(env)
        value = await side_effect_request(env, action, path_alias(env.path, "dot"))
        if state == "expired":
            terminal = (await call(env, **value)).json()
            assert terminal["code"] == "expired"
        else:
            task, job = await claim(env, **value)
            result = {"ok": False, "code": "sdk_error", "may_have_written": False}
            assert (await finish(env, job, result)).json() == {"ok": True}
            terminal = (await task).json()
        assert env.service.store.load()[terminal["request_id"]]["state"] == state
        if action in bridge.TIMING_ACTIONS:
            assert env.service.store.load()[value["create"]["request_id"]]["state"] == state
    async with side_effect_running(tmp_path, action) as env:
        master, source = await probes(env, before)
        assert (await send(env, resolve_body(env, master, source)))["ok"]
        assert (await call(env, "result", path=terminal["path"],
                           request_id=terminal["request_id"])).json() == terminal
        assert not (await request(env, "get"))["session"]["blocked"]


@pytest.mark.anyio
@pytest.mark.parametrize("action", sorted(bridge.ACTIONS - bridge.SIDE_EFFECT_ACTIONS))
async def test_readonly_unknown_does_not_block_resolution(tmp_path, monkeypatch, action):
    catalog = None
    if action == "snapshot_probe":
        catalog = tmp_path.resolve() / "photos" / "discardable.lrcat"
        catalog.parent.mkdir()
        catalog.touch()
    # Real fsync is part of this fixture. Use the production queue budget so a
    # slow claim cannot expire the prerequisite failed edit before worker delivery.
    # The intentionally unanswered readonly job must still become unknown below.
    assert {"live_selection", "export_preview"} <= bridge.ACTIONS - bridge.SIDE_EFFECT_ACTIONS
    ephemeral = action in {"live_selection", "export_preview"}
    async with running(tmp_path, wait=3, snapshot_probe_catalog=catalog) as env:
        before, failed = await fail_edit(env)
        args = {"path": path_alias(env.path, "dot")}
        if action in {"live_selection", "preset_list"}:
            args = {}  # Public live-selection/preset-list requests have no path or caller ID.
        elif action == "export_preview":
            args = {"path": env.path}  # Export requires the canonical allow-root path.
            monkeypatch.setattr(bridge, "PREVIEW_CLAIM_WAIT", .05)
        elif action == "snapshot_probe":
            args = {"path": env.path, "request_id": "capability-probe", "target": {
                "catalog_id": str(catalog), "photo_id": "master-1", "path": env.path}}
        original = {p.name: p.read_bytes() for p in env.service.store.jobs.iterdir()}
        task, job = await claim(env, action, **args)
        unknown = (await task).json()
        assert unknown["code"] == "unknown_outcome"
        rid = job["request_id"]
        if ephemeral:
            assert unknown["may_have_written"] is False
            wire_keys = bridge.ENVELOPE | {"action"}
            if action == "export_preview":
                wire_keys |= {"path", "max_edge"}
                assert job["path"] == env.path and job["max_edge"] == 1024
            else:
                assert "path" not in job and "path" not in unknown
            assert set(job) == wire_keys
            transient = env.service.ephemeral_jobs[rid]
            assert transient["state"] == "unknown" and transient["claimed"] is True
            assert rid not in env.service.jobs and rid not in env.service.store.load()
            assert {p.name: p.read_bytes() for p in env.service.store.jobs.iterdir()} == original
        else:
            assert env.service.store.load()[rid]["state"] == "unknown"
    async with running(tmp_path) as env:
        if ephemeral:
            assert rid not in env.service.jobs and rid not in env.service.ephemeral_jobs
            assert rid not in env.service.store.load()
        else:
            assert env.service.jobs[rid]["state"] == "unknown"
        master, source = await probes(env, before)
        assert (await send(env, resolve_body(env, master, source)))["ok"]
        assert (await request(env, "result", request_id="failed")) == failed
        assert not (await request(env, "get"))["session"]["blocked"]
        for name, data in original.items():
            assert (env.service.store.jobs / name).read_bytes() == data


@pytest.mark.anyio
@pytest.mark.parametrize("target", ["master", "source", "archive", "candidate"])
async def test_catalog_photo_identity_blocks_even_when_file_path_differs(tmp_path, target):
    async with running(tmp_path, wait=.05) as env:
        before = (await start(env))["snapshot"]
        archive = (await mutate(env, "version", before, request_id="archive"))["snapshot"]
        candidate = (await mutate(env, "candidate", archive, candidate_id="other",
                                  source_version=1))["snapshot"]
        before = (await inspect(env, before))["snapshot"]
        _, failed = await fail_edit(env, before)
        reference = {"master": snapshot(env), "source": before,
                     "archive": archive, "candidate": candidate}[target]
        other = Path(env.path).with_name("relocated.NEF")
        other.touch()
        task, _ = await claim(env, "work_snapshot", path=str(other),
                              target=bridge.target_of(reference) | {"path": str(other)})
        unknown = (await task).json()
        assert unknown["code"] == "unknown_outcome"
        original = {p.name: p.read_bytes() for p in env.service.store.jobs.iterdir()}
    async with running(tmp_path) as env:
        await assert_unknown_blocks_resolution(env, failed, unknown, original)


@pytest.mark.anyio
@pytest.mark.parametrize("other_catalog", [False, True])
async def test_distinct_file_and_catalog_photo_identity_still_blocks_resolution(tmp_path,
                                                                              other_catalog):
    async with running(tmp_path, wait=.05) as env:
        before, failed = await fail_edit(env)
        other = Path(env.path).with_name("unrelated.NEF")
        other.touch()
        target = bridge.target_of(before) | {"path": str(other)}
        target["catalog_id" if other_catalog else "photo_id"] = "other"
        task, _ = await claim(env, "work_snapshot", path=str(other), target=target)
        unknown = (await task).json()
        assert unknown["code"] == "unknown_outcome"
        original = {p.name: p.read_bytes() for p in env.service.store.jobs.iterdir()}
    async with running(tmp_path) as env:
        await assert_unknown_blocks_resolution(env, failed, unknown, original)
        assert not env.service.mask_owned(before)
        for name, data in original.items():
            assert (env.service.store.jobs / name).read_bytes() == data


@pytest.mark.anyio
async def test_mutable_directory_alias_unknown_still_blocks_resolution(tmp_path):
    async with running(tmp_path, wait=.05) as env:
        before, failed = await fail_edit(env)
        alias = path_alias(env.path, "directory_symlink")
        target = bridge.target_of(before) | {"path": alias, "photo_id": "untracked-sibling-vc"}
        assert Path(alias).samefile(env.path)
        ledger = workbench.load(env.service)
        assert target["photo_id"] != snapshot(env)["photo_id"]
        assert all(target["photo_id"] != entry["snapshot"]["photo_id"]
                   for candidate in ledger.sessions["s"]["candidates"].values()
                   for entry in candidate["history"])
        # Real ASGI admission/claim of a sibling outside the session; no result ACK.
        task, job = await claim(env, "work_snapshot", path=alias, target=target)
        unknown = (await task).json()
        assert unknown["code"] == "unknown_outcome"
        stored = env.service.store.load()[job["request_id"]]
        assert stored["state"] == "unknown" and stored["claimed"] is True
        assert "intent" not in stored
        assert stored["path"] == stored["request"]["path"] == stored["target"]["path"] == alias
        original = {p.name: p.read_bytes() for p in env.service.store.jobs.iterdir()}
        # Before restart, retarget the directory symlink to a different real file
        # with the same name, still inside allow-root and accepted by Bridge.photo.
        destination = Path(env.path).parent / "other-photos"
        destination.mkdir()
        replacement = destination / Path(env.path).name
        replacement.touch()
        alias_dir = Path(alias).parent
        alias_dir.unlink()
        alias_dir.symlink_to(destination, target_is_directory=True)
        assert Path(alias).resolve(strict=True) == replacement.resolve(strict=True)
        assert not Path(alias).samefile(env.path)
        assert env.service.photo(alias) == alias
    async with running(tmp_path) as env:
        assert env.service.photo(alias) == alias
        assert not Path(alias).samefile(env.path)
        await assert_unknown_blocks_resolution(env, failed, unknown, original)
        assert not env.service.mask_owned(before)
        assert env.service.creation(target) is None
        mismatch = await call(env, "result", path=env.path, request_id=unknown["request_id"])
        assert mismatch.json()["code"] == "target_mismatch"


@pytest.mark.anyio
@pytest.mark.parametrize("alias_kind", ["dot", "directory_symlink"])
async def test_shared_file_blocks_even_across_catalogs(tmp_path, alias_kind):
    async with running(tmp_path, wait=.05) as env:
        before, failed = await fail_edit(env)
        alias = path_alias(env.path, alias_kind)
        target = bridge.target_of(before) | {"path": alias, "catalog_id": "other-catalog"}
        task, _ = await claim(env, "work_snapshot", path=alias, target=target)
        unknown = (await task).json()
        original = {p.name: p.read_bytes() for p in env.service.store.jobs.iterdir()}
    async with running(tmp_path) as env:
        await assert_unknown_blocks_resolution(env, failed, unknown, original)


@pytest.mark.anyio
@pytest.mark.parametrize("fault", ["missing", "symlink_loop", "outside_root", "not_a_file",
                                    "permission", "resolve_error"])
async def test_unresolvable_historical_alias_fails_closed_without_rewriting(tmp_path, monkeypatch,
                                                                        fault):
    async with running(tmp_path, wait=.05) as env:
        before, failed = await fail_edit(env)
        alias = path_alias(env.path, "directory_symlink")
        target = bridge.target_of(before) | {"path": alias, "photo_id": "untracked-copy"}
        task, _ = await claim(env, "work_snapshot", path=alias, target=target)
        unknown = (await task).json()
        assert unknown["code"] == "unknown_outcome"
        original = {p.name: p.read_bytes() for p in env.service.store.jobs.iterdir()}
    alias_dir = Path(alias).parent
    if fault in {"permission", "resolve_error"}:
        real_resolve = Path.resolve
        def unavailable(path, *args, **kwargs):
            if path == Path(alias):
                raise (PermissionError("private file failure") if fault == "permission"
                       else RuntimeError("private resolution failure"))
            return real_resolve(path, *args, **kwargs)
        monkeypatch.setattr(Path, "resolve", unavailable)
    else:
        alias_dir.unlink()
        if fault == "symlink_loop":
            alias_dir.symlink_to(alias_dir, target_is_directory=True)
        elif fault in {"outside_root", "not_a_file"}:
            destination = tmp_path / "outside" if fault == "outside_root" else alias_dir
            destination.mkdir()
            replacement = destination / Path(alias).name
            if fault == "outside_root":
                replacement.touch()
                alias_dir.symlink_to(destination, target_is_directory=True)
            else:
                replacement.mkdir()
    # Journal reconstruction itself stays pure: inaccessible historical photos are
    # not a storage failure. Only new resolution admission must fail closed.
    async with running(tmp_path) as env:
        await assert_unknown_blocks_resolution(env, failed, unknown, original,
                                               readable_unknown=False)


@pytest.mark.anyio
@pytest.mark.parametrize("point", ["source", "resolve"])
async def test_alias_unknown_between_probes_rechecked_before_evidence(tmp_path, point):
    async with running(tmp_path, wait=.05) as env:
        before, failed = await fail_edit(env)
        master = await probe(env, snapshot(env))
        if point == "source":
            value = probe_body(env, "source", master_probe_request_id=master["request_id"])
        else:
            source = await probe(env, before, "source",
                                 master_probe_request_id=master["request_id"])
            value = resolve_body(env, master, source)
        alias = path_alias(env.path, "dot")
        task, _ = await claim(env, "work_snapshot", path=alias,
                              target=bridge.target_of(before) | {"path": alias})
        unknown = (await task).json()
        original = {p.name: p.read_bytes() for p in env.service.store.jobs.iterdir()}
    async with running(tmp_path) as env:
        await poll(env)
        assert (await send(env, value))["code"] == "session_blocked"
        await assert_unknown_blocks_resolution(env, failed, unknown, original)


@pytest.mark.anyio
@pytest.mark.parametrize("mutation", ["missing_target", "missing_photo", "invalid_catalog",
                                      "target_path", "request_path", "binding_identity"])
@pytest.mark.parametrize("action", sorted(bridge.SIDE_EFFECT_ACTIONS))
async def test_global_guard_does_not_depend_on_unknown_job_identity(tmp_path, action, mutation):
    async with running(tmp_path) as env:
        before, _ = await fail_edit(env)
        other = Path(env.path).with_name("unrelated.NEF")
        other.touch()
        target = {"catalog_id": "catalog-1", "photo_id": "unrelated", "path": str(other)}
        job = {"action": action, "state": "unknown", "path": str(other),
               "target": target, "request": {"path": str(other), "target": copy.deepcopy(target)},
               "baseline": copy.deepcopy(target)}
        ledger = workbench.load(env.service)
        ledger.jobs["outside-job"] = job
        with pytest.raises(bridge.Failure, match="^session_blocked$"):
            workbench.resolution_admission(env.service, ledger, probe_body(env))
        if mutation == "missing_target":
            del job["target"]
        elif mutation == "missing_photo":
            del job["target"]["photo_id"]
        elif mutation == "invalid_catalog":
            job["target"]["catalog_id"] = None
        elif mutation == "target_path":
            job["target"]["path"] = env.path
        elif mutation == "request_path":
            job["request"]["path"] = env.path
        elif action == "work_snapshot":
            job["request"]["target"]["photo_id"] = before["photo_id"]
        else:
            job["baseline"]["photo_id"] = before["photo_id"]
        original = copy.deepcopy(job)
        with pytest.raises(bridge.Failure, match="^session_blocked$") as denied:
            workbench.resolution_admission(env.service, ledger, probe_body(env))
        assert denied.value.status == 409
        assert job == original


@pytest.mark.anyio
async def test_case_alias_matches_file_identity_when_resolved_spellings_differ(tmp_path):
    async with running(tmp_path, wait=.05) as env:
        before, failed = await fail_edit(env)
        alias = str(Path(env.path).with_name(Path(env.path).name.upper()))
        if not Path(alias).exists() or not Path(alias).samefile(env.path):
            pytest.skip("requires a case-insensitive filesystem")
        assert Path(alias).resolve(strict=True) != Path(env.path).resolve(strict=True)
        task, _ = await claim(env, "work_snapshot", path=alias,
            target=bridge.target_of(before) | {"path": alias, "photo_id": "untracked-copy"})
        unknown = (await task).json()
        original = {p.name: p.read_bytes() for p in env.service.store.jobs.iterdir()}
    async with running(tmp_path) as env:
        await assert_unknown_blocks_resolution(env, failed, unknown, original)


@pytest.mark.anyio
@pytest.mark.parametrize("point", ["source", "resolve"])
async def test_alias_unknown_after_executor_takeover_keeps_family_block(tmp_path, point):
    # This tests alias blocking after takeover, not 50ms disk/scheduling latency.
    # Use the production queue budget for setup AND the intentionally unanswered
    # work_snapshot below; it must still become unknown, never a fake success.
    async with running(tmp_path, wait=3) as env:
        before, failed = await fail_edit(env)
        master, source = await probes(env, before)
        value = (probe_body(env, "source", master_probe_request_id=master["request_id"])
                 if point == "source" else resolve_body(env, master, source))
        alias = path_alias(env.path, "dot")
        task, _ = await claim(env, "work_snapshot", path=alias,
                              target=bridge.target_of(before) | {"path": alias})
        unknown = (await task).json()
        original = {p.name: p.read_bytes() for p in env.service.store.jobs.iterdir()}
        env.service.clock.now += 6
        assert (await poll(env, instance="replacement-generation")).json()["job"] is False
        assert env.service.active is None
        assert (await send(env, value))["code"] == "session_blocked"
        env.service.clock.now += 6  # The shared assertion polls the original synthetic executor.
        await assert_unknown_blocks_resolution(env, failed, unknown, original)


@pytest.mark.anyio
async def test_alias_observation_never_rebinds_canonical_token_or_session(tmp_path):
    async with running(tmp_path) as env:
        before, _ = await fail_edit(env)
        master, source = await probes(env, before)
        alias = path_alias(env.path, "dot")
        count = len(env.service.jobs)
        assert (await send(env, resolve_body(env, master, source, path=alias)))["code"] == (
            "target_mismatch")
        assert len(env.service.jobs) == count
        task, job = await claim(env, "work_snapshot", path=alias,
                              target=bridge.target_of(before) | {"path": alias})
        observed = source["snapshot"] | {"path": alias, "expected_token": "alias-token"}
        ack = await finish(env, job, {"ok": True, "code": "ok", "snapshot": observed})
        assert ack.json() == {"ok": True}
        assert (await task).json()["ok"]
        assert (await send(env, resolve_body(env, master, source,
                                          expected_token="alias-token")))["code"] == "stale_token"
        # Strict raw-path token binding is unchanged; only a new bound probe pair recovers.
        master, source = await probes(env, before)
        assert (await send(env, resolve_body(env, master, source)))["ok"]


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["safe", "success", "foreign_source", "primitive", "capacity"])
async def test_unsupported_cases_and_capacity_do_not_create_receipts(tmp_path, monkeypatch, case):
    async with running(tmp_path) as env:
        if case == "foreign_source":
            before = await seed(env)
            before.update(is_virtual_copy=True, photo_id="foreign", copy_name="foreign")
            await observe(env, before)
            before = (await mutate(env, "start", before))["snapshot"]
            await fail_edit(env, before)
        elif case == "success":
            before = (await start(env))["snapshot"]
            await mutate(env, "edit", before, request_id="failed")
        elif case == "primitive":
            before = (await start(env))["snapshot"]
            task, job = await claim(env, "apply", request_id="failed",
                expected_token=before["expected_token"], params={"Exposure2012": 1})
            await finish(env, job, {"ok": False, "code": "sdk_error", "may_have_written": True})
            await task
        else:
            before, _ = await fail_edit(env, written=case != "safe")
        if case == "capacity":
            master, source = await probes(env, before)
            monkeypatch.setattr(bridge, "MAX_JOBS", len(env.service.jobs))
            denied = await send(env, resolve_body(env, master, source))
            assert denied["code"] == "queue_capacity"
        else:
            assert (await send(env, probe_body(env)))["code"] == "resolution_not_allowed"
        assert not any(j["action"] == "work_resolve" for j in env.service.jobs.values())


@pytest.mark.anyio
async def test_duplicate_concurrent_resolve_only_one_local_commit(tmp_path):
    async with running(tmp_path) as env:
        before, _ = await fail_edit(env)
        master, source = await probes(env, before)
        value = resolve_body(env, master, source)
        results = await asyncio.gather(send(env, value), send(env, value),
                                     send(env, value | {"request_id": "resolve-other"}))
        assert results[0]["ok"] and results[0] == results[1]
        assert results[2]["code"] == "resolution_conflict"
        assert sum(j["action"] == "work_resolve" for j in env.service.jobs.values()) == 1
        assert (await poll(env)).json()["job"] is False


@pytest.mark.anyio
async def test_low_level_result_cannot_bypass_probe_drift_or_local_evidence_validation(tmp_path):
    async with running(tmp_path) as env:
        before, _ = await fail_edit(env)
        changed = snapshot(env)
        changed["settings"]["FullSDK"] = {"different": None}
        rejected = await probe(env, changed)
        queried = await call(env, "result", path=env.path, request_id=rejected["request_id"])
        assert queried.json()["code"] == "master_drift"
        master, source = await probes(env, before)
        assert (await send(env, resolve_body(env, master, source)))["ok"]
        job = env.service.store.load()["resolve-1"]
        job["resolution"]["failed_job_checksum"] = "changed"
        env.service.store.save(job)
        queried = await call(env, "result", path=env.path, request_id="resolve-1")
        assert queried.json()["code"] == "storage_failed"


@pytest.mark.anyio
@pytest.mark.parametrize("state", ["expired", "unknown", "failure"])
async def test_probe_non_success_survives_restart_without_any_worker_or_unlock(tmp_path, state):
    async with running(tmp_path, wait=.03) as env:
        before, failed = await fail_edit(env)
        if state == "expired":
            result = await send(env, probe_body(env))
        else:
            task, job = await claim(env, **probe_body(env))
            if state == "failure":
                ack = await finish(env, job, {"ok": False, "code": "snapshot_unstable",
                                              "may_have_written": False})
                assert ack.json() == {"ok": True}
            result = (await task).json()
        assert not result["ok"]
        assert env.service.store.load()[result["request_id"]]["state"] == (
            "done" if state == "failure" else state)
        original = (env.service.store.jobs / bridge.filename("failed")).read_bytes()
    async with running(tmp_path) as env:
        assert (await poll(env)).json()["job"] is False
        assert env.service.active is None and not env.service.mask_owned(before)
        assert (await request(env, "get"))["session"]["blocked"]
        assert (await request(env, "result", request_id="failed")) == failed
        assert (env.service.store.jobs / bridge.filename("failed")).read_bytes() == original
        denied = await send(env, probe_body(env, "source",
                                            master_probe_request_id=result["request_id"]))
        assert denied["code"] in {"resolution_evidence_invalid", "session_blocked"}


@pytest.mark.anyio
@pytest.mark.parametrize("field,value", [("photo_id", "other"), ("catalog_id", "other"),
    ("path", "/not-the-authorized-photo.NEF")])
async def test_probe_worker_wrong_identity_never_persists_success(tmp_path, field, value):
    async with running(tmp_path) as env:
        await fail_edit(env)
        task, job = await claim(env, **probe_body(env))
        before = snapshot(env)
        wrong = before | {field: value}
        rejected = await finish(env, job, {"ok": True, "code": "ok", "snapshot": wrong})
        assert rejected.status_code == 409
        assert env.service.jobs[job["request_id"]]["response"] is None
        await finish(env, job, {"ok": False, "code": "target_mismatch", "may_have_written": False})
        assert not (await task).json()["ok"]


@pytest.mark.anyio
async def test_reconstruction_rejects_altered_original_with_recomputed_checksum(tmp_path):
    async with running(tmp_path) as env:
        before, _ = await fail_edit(env)
        master, source = await probes(env, before)
        assert (await send(env, resolve_body(env, master, source)))["ok"]
        failed = copy.deepcopy(env.service.jobs["failed"])
        failed["response"]["code"] = "sdk_error"
        env.service.store.save(failed)
        with pytest.raises(OSError):
            env.service.store.load()
        assert (await request(env, "get"))["code"] == "storage_failed"


@pytest.mark.anyio
async def test_confirmation_audit_is_not_a_second_store_and_contains_no_probe_token(tmp_path):
    from test_bridge import audit_records

    async with running(tmp_path) as env:
        before, _ = await fail_edit(env)
        master, source = await probes(env, before)
        value = resolve_body(env, master, source)
        count = len(audit_records(tmp_path))
        assert (await send(env, value))["ok"]
        records = audit_records(tmp_path)[count:]
        assert len(records) == 1 and records[0]["status"] == "resolve_prepared"
        assert records[0]["resolution"]["confirmed_by"] == value["confirmed_by"]
        assert records[0]["resolution"]["note"] == value["note"]
        data = bridge.encoded(records)
        assert source["snapshot"]["expected_token"].encode() not in data
        assert b'"settings"' not in data and b'"expected_token"' not in data
        assert (await send(env, value))["ok"]
        assert len(audit_records(tmp_path)) == count + 1
