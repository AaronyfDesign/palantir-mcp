"""Fault/concurrency integration through real Bridge journals; no LR, sockets or GUI."""

import asyncio
import copy
from types import SimpleNamespace

import pytest
from test_bridge import INSTANCE, Clock, claim, finish, poll, prepare, running, seed
from test_workbench import body, inspect, mutate, request, send, start
from test_workflow_bridge import observe, outcome

from palantir_mcp import bridge, workbench
from palantir_mcp.settings import Level


@pytest.mark.anyio
@pytest.mark.parametrize("operation", ["start", "edit", "version", "candidate", "replay"])
@pytest.mark.parametrize("written", [False, True])
async def test_all_admitted_failures_safe_retry_or_durable_session_block(
        tmp_path, operation, written):
    async with running(tmp_path) as env:
        before = (await seed(env) if operation == "start" else
                  (await start(env, "episode"))["snapshot"])
        kwargs = {"candidate_id": "new"} if operation in {"candidate", "replay"} else {}
        value = body(operation, env.path, expected_token=before["expected_token"], **kwargs)
        task, job = await claim(env, **value)
        failure = {"ok": False, "code": "sdk_error", "may_have_written": written}
        assert (await finish(env, job, failure)).json() == {"ok": True}
        original = (await task).json()
        assert original["may_have_written"] is written
        assert (await send(env, value)) == original
        query = await request(env, "get")
        if written:
            assert query["session"]["blocked"]
        elif operation == "start":
            assert query["code"] == "not_found"
        else:
            assert not query["session"]["blocked"]
    async with running(tmp_path) as env:
        assert (await request(env, "result", request_id=operation)) == original
        assert (await send(env, value)) == original
        await observe(env, before)
        if written:
            # All writes to the session, even another candidate, are blocked.
            again = await send(env, value | {"request_id": "new-attempt"})
            assert again["code"] == "session_blocked"
            assert (await request(env, "get"))["session"]["status"] == "blocked"
            assert (await poll(env)).json()["job"] is False
        else:
            succeeded = await mutate(env, operation, before, request_id="new-attempt", **kwargs)
            expected = 1 if operation in {"edit", "version"} else 0
            assert succeeded["workbench"]["version"] == expected


@pytest.mark.anyio
@pytest.mark.parametrize("claimed", [False, True])
async def test_queued_crash_and_claimed_unknown_never_replay_across_restart(
    tmp_path, claimed, monkeypatch,
):
    async with running(tmp_path, wait=.02) as env:
        before = await seed(env)
        value = body("start", env.path)
        if claimed:
            # Explicit unanswered-claim budget, independent of normal integration timing.
            monkeypatch.setattr(bridge, "APPLY_CLAIM_WAIT", env.service.wait_seconds)
            task, job = await claim(env, **value)
            reply = (await task).json()
            assert reply["code"] == "unknown_outcome" and reply["may_have_written"]
        else:
            # Crash image of an admitted but unclaimed durable intent.
            reply = await send(env, value)
            job = env.service.jobs[reply["request_id"]]
            assert reply["code"] == "expired" and reply["may_have_written"] is False
            env.service.store.save(job | {"state": "queued", "response": None})
    async with running(tmp_path) as env:
        count = len(env.service.jobs)
        for result in (await send(env, value), await request(env, "result", request_id="start")):
            assert result["code"] == "unknown_outcome"
            assert result["may_have_written"] is True
        assert (await poll(env)).json()["job"] is False
        assert len(env.service.jobs) == count
        await observe(env, before)
        assert (await request(env, "start", request_id="another"))["code"] == "session_blocked"
        assert (await request(env, "get"))["session"]["pending"][0]["state"] == "unknown"


@pytest.mark.anyio
async def test_safe_expiration_does_not_lock_session_or_consume_version(tmp_path):
    async with running(tmp_path, wait=.02) as env:
        first = await start(env, "episode")
        token = first["snapshot"]["expected_token"]
        reply = await request(env, "edit", expected_token=token)
        assert reply["code"] == "expired" and reply["may_have_written"] is False
        assert not (await request(env, "get"))["session"]["blocked"]
        assert (await request(env, "edit", expected_token=token)) == reply
        await observe(env, first["snapshot"])
        edited = await mutate(env, "edit", first["snapshot"], request_id="retry")
        assert edited["workbench"]["version"] == 1
    async with running(tmp_path) as env:
        assert (await request(env, "result", request_id="edit")) == reply
        assert not (await request(env, "get"))["session"]["blocked"]


@pytest.mark.anyio
@pytest.mark.parametrize("stage", ["queued", "claimed"])
async def test_pending_idempotency_and_competing_creations_use_active_first(tmp_path, stage):
    async with running(tmp_path, wait=1) as env:
        before = await seed(env)
        value = body("start", env.path)
        if stage == "claimed":
            task, job = await claim(env, **value)
        else:
            task = asyncio.create_task(send(env, value))
            for _ in range(100):
                if env.service.active:
                    break
                await asyncio.sleep(.001)
            job = env.service.jobs[env.service.active]
        cached = await send(env, value)
        assert cached["code"] == "pending"
        assert cached["may_have_written"] is (stage == "claimed")
        assert (await send(env, value | {"mode": "episode"}))["code"] == "request_id_conflict"
        results = await asyncio.gather(
            send(env, value | {"request_id": "same-session"}),
            send(env, value | {"session_id": "s2", "request_id": "other-session"}),
        )
        assert all(r["code"] == "busy" for r in results)
        pending = (await request(env, "get"))["session"]
        assert pending["blocked"] and pending["status"] == "pending"
        assert pending["candidates"] == {}
        if stage == "queued":
            job = (await poll(env)).json()["job"]
        backup = (await prepare(env, job, before)).json()["backup_path"]
        assert (await finish(env, job, outcome(env, job, before, backup))).json() == {"ok": True}
        await task
        assert (await send(env, value | {"request_id": "same-session"}))["code"] == "session_exists"
        assert len([j for j in env.service.jobs.values() if j.get("intent")]) == 1


@pytest.mark.anyio
async def test_candidate_race_and_post_commit_pre_return_race(tmp_path, monkeypatch):
    async with running(tmp_path, wait=1) as env:
        first = await start(env, "episode")
        value = body("candidate", env.path, candidate_id="new",
                     expected_token=first["snapshot"]["expected_token"])
        primitive = env.service.call
        committed, release = asyncio.Event(), asyncio.Event()

        async def delayed(value, req, *, intent=None, inspection_entry_id=None):
            reply = await primitive(value, req, intent=intent,
                                    inspection_entry_id=inspection_entry_id)
            if intent and intent["operation"] == "candidate":
                committed.set()
                await release.wait()
            return reply

        monkeypatch.setattr(env.service, "call", delayed)
        task, job = await claim(env, **value)
        assert (await send(env, value | {"request_id": "race"}))["code"] == "busy"
        assert (await send(env, value | {"request_id": "race2", "candidate_id": "other"}))[
            "code"] == "busy"
        backup = (await prepare(env, job, first["snapshot"])).json()["backup_path"]
        assert (await finish(env, job, outcome(env, job, first["snapshot"], backup))).json() == {
            "ok": True}
        await committed.wait()
        # Original high-level response is still awaiting, but durable creation already exists.
        assert (await send(env, value | {"request_id": "race"}))["code"] == "candidate_exists"
        recovered = await request(env, "result", request_id="candidate")
        assert recovered["workbench"]["candidate_id"] == "new"
        release.set()
        assert (await task).json() == recovered


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["working", "episode"])
@pytest.mark.parametrize("same_settings", [False, True])
async def test_inspect_await_rechecks_fresh_ledger_after_concurrent_write(
        tmp_path, monkeypatch, mode, same_settings):
    async with running(tmp_path, wait=1) as env:
        first = await start(env, mode)
        primitive = env.service.call
        snap_done, release = asyncio.Event(), asyncio.Event()

        async def delayed(value, req, *, intent=None, inspection_entry_id=None):
            result = await primitive(value, req, intent=intent,
                                     inspection_entry_id=inspection_entry_id)
            if value["action"] == "work_snapshot" and intent:
                snap_done.set()
                await release.wait()
            return result

        monkeypatch.setattr(env.service, "call", delayed)
        task, job = await claim(env, **body("inspect", env.path))
        snap = first["snapshot"] | {"expected_token": "inspect-fresh"}
        assert (await finish(env, job, {"ok": True, "code": "ok", "snapshot": snap})).json() == {
            "ok": True}
        await snap_done.wait()
        if same_settings and mode == "working":
            edit_task, edit_job = await claim(env, **body(
                "edit", env.path, params={"Exposure2012": 0},
                expected_token=snap["expected_token"]))
            noop = {"ok": True, "code": "ok", "changed": False,
                    "snapshot": snap | {"expected_token": "noop-after-inspect"}}
            assert (await finish(env, edit_job, noop)).json() == {"ok": True}
            edited = (await edit_task).json()
        else:
            edited = await mutate(env, "edit", snap,
                                  params={"Exposure2012": 0 if same_settings else 1})
        release.set()
        error = (await task).json()
        assert error["code"] == ("version_drift" if mode == "episode" else "source_drift")
        assert error["path"] == env.path
        assert isinstance(error["request_id"], str)
        # Query using only the public error's generated ID/path, not the worker fixture.
        # The durable observation is projected against its admission entry, not the new head.
        result = await send(env, body("result", error["path"], request_id=error["request_id"]))
        assert result["workbench"]["version"] == 0
        assert (result["snapshot"]["settings"] == edited["snapshot"]["settings"]) is same_settings
        record_path = env.service.store.jobs / bridge.filename(error["request_id"])
        original_record = record_path.read_bytes()
    async with running(tmp_path, level=Level.READ) as env:
        # Lookup is still read-level; its stable admission binding survives restart.
        assert (await send(env, body("result", error["path"],
                                     request_id=error["request_id"]))) == result
        assert record_path.read_bytes() == original_record


@pytest.mark.anyio
@pytest.mark.parametrize("operation", workbench.MUTATIONS | {"inspect"})
@pytest.mark.parametrize("level,roots,code", [(Level.READ, True, "level_denied"),
                                             (Level.READ, False, "level_denied"),
                                             (Level.PATCH, False, "root_required"),
                                             (Level.FULL, False, "root_required")])
async def test_all_write_gates_before_dispatch(tmp_path, operation, level, roots, code):
    async with running(tmp_path, level=level, roots=roots) as env:
        assert (await request(env, operation))["code"] == code
        assert not env.service.jobs


@pytest.mark.anyio
async def test_read_gates_roots_path_binding_and_offline_no_sdk(tmp_path):
    async with running(tmp_path) as env:
        first = await start(env, "episode")
    async with running(tmp_path, level=Level.READ, roots=False) as env:
        assert (await request(env, "result", request_id="start"))["ok"]
        assert (await request(env, "get"))["ok"]
        assert (await request(env, "diff"))["differences"] == []
        assert (await request(env, "inspect", version=0))["code"] == "level_denied"
    async with running(tmp_path, roots=False) as env:
        assert (await request(env, "inspect", version=0))["code"] == "root_required"
    async with running(tmp_path) as env:
        assert (await inspect(env, first["snapshot"], version=0))["ok"]
    outside = tmp_path / "outside.NEF"
    outside.touch()
    other = tmp_path / "photos/other.NEF"
    other.touch()
    async with running(tmp_path) as env:
        for operation in ("get", "inspect", "diff", "result"):
            kwargs = {"request_id": "start"} if operation == "result" else {}
            count = len(env.service.jobs)
            for path, code in ((str(outside), "invalid_path"), (str(other), "target_mismatch")):
                response = await send(env, body(operation, path, **kwargs))
                assert response["code"] == code
                assert "snapshot" not in response and "backup_path" not in response
                if operation == "result":
                    assert response["may_have_written"] is True
            assert len(env.service.jobs) == count
        # Reconfiguration to a different root must not disclose historical targets/settings.
    async with running(tmp_path, allow_roots=(tmp_path / "elsewhere",)) as env:
        for operation in ("get", "diff", "result", "inspect"):
            reply = await send(env, body(operation, env.path, **(
                {"request_id": "start"} if operation == "result" else {})))
            assert reply["code"] == "invalid_path"
            assert env.path not in str(reply)


@pytest.mark.anyio
@pytest.mark.parametrize("point", ["admit", "prepare", "result", "load"])
async def test_storage_faults_fail_closed_and_never_accept_observed_results(tmp_path, monkeypatch,
                                                                         point):
    async with running(tmp_path, wait=.05) as env:
        before = await seed(env)
        value = body("start", env.path)

        def broken(*args, **kwargs):
            raise OSError("injected durable IO failure")

        if point == "load":
            monkeypatch.setattr(env.service.store, "load", broken)
            reply = await send(env, value)
        elif point == "admit":
            monkeypatch.setattr(env.service.store, "save", broken)
            reply = await send(env, value)
        else:
            task, job = await claim(env, **value)
            if point == "prepare":
                monkeypatch.setattr(env.service.store, "backup", broken)
                assert (await prepare(env, job, before)).status_code == 503
            else:
                backup = (await prepare(env, job, before)).json()["backup_path"]
                monkeypatch.setattr(env.service.store, "save", broken)
                response = await finish(env, job, outcome(env, job, before, backup))
                assert response.status_code == 503
            reply = (await task).json()
        assert reply["code"] == "storage_failed" and reply["may_have_written"]
        assert "workbench" not in reply and "observed_result" not in reply
        assert env.service.failed
        for operation in ("start", "get", "result"):
            result = await send(env, body(operation, env.path, **(
                {"request_id": "start"} if operation == "result" else {})))
            assert result["code"] == "storage_failed"
            assert "snapshot" not in result


@pytest.mark.anyio
async def test_corrupt_journal_ignored_memory_and_inspect_uses_disk(tmp_path, monkeypatch):
    async with running(tmp_path) as env:
        first = await start(env, "episode")
        # Memory alone cannot invent a new head or recover a bad durable record.
        env.service.jobs["start"]["response"] = copy.deepcopy(env.service.jobs["start"]["response"])
        env.service.jobs["start"]["response"]["snapshot"]["settings"]["FullSDK"] = {"fake": True}
        assert (await inspect(env, first["snapshot"], version=0))["ok"]
        path = env.service.store.jobs / bridge.filename("start")
        record = env.service.store.read(path)
        record["job"]["intent"]["mode"] = "working"
        env.service.store.atomic(path, record)  # checksum deliberately unchanged
        assert (await request(env, "get"))["code"] == "storage_failed"
        assert (await request(env, "edit"))["code"] == "storage_failed"


@pytest.mark.anyio
async def test_timeout_takeover_late_success_and_session_isolation(tmp_path, monkeypatch):
    clock = Clock()
    async with running(tmp_path, wait=.02, clock=clock) as env:
        before = await seed(env)
        # Both unanswered mutations must reach unknown before late ACK/takeover checks.
        monkeypatch.setattr(bridge, "APPLY_CLAIM_WAIT", env.service.wait_seconds)
        task, job = await claim(env, **body("start", env.path))
        backup = (await prepare(env, job, before)).json()["backup_path"]
        assert (await task).json()["code"] == "unknown_outcome"
        # Late durable result resolves unknown without the high level retrying the write.
        result = outcome(env, job, before, backup)
        assert (await finish(env, job, result)).json() == {"ok": True}
        assert (await request(env, "result", request_id="start"))["workbench"]["version"] == 0
        assert not (await request(env, "get"))["session"]["blocked"]
        task, job = await claim(env, **body("edit", env.path,
                                          expected_token=result["snapshot"]["expected_token"]))
        assert (await task).json()["may_have_written"]
        clock.now += 6
        assert (await poll(env, INSTANCE + "-new")).json()["job"] is False
        clock.now += 6  # Let the standard mock worker reconnect as a fresh generation.
        await seed(env)
        assert (await request(env, "version", request_id="blocked"))["code"] == "session_blocked"
        other = await mutate(env, "start", env.service.cache[0],
                             session_id="other", request_id="s2")
        assert other["ok"]


@pytest.mark.anyio
async def test_expiry_only_primitive_checks_after_high_level_binding(tmp_path):
    clock = Clock()
    async with running(tmp_path, clock=clock) as env:
        first = await start(env)
        current = first["snapshot"]
        env.service.cache = (current, clock() - 1)
        assert (await request(env, "edit", expected_token=current["expected_token"]))[
            "code"] == "stale_token"
        changed = copy.deepcopy(current)
        changed["settings"]["FullSDK"] = {"drift": True}
        env.service.cache = (changed, clock() - 1)
        assert (await request(env, "edit", expected_token=current["expected_token"]))[
            "code"] == "source_drift"
        assert "edit" not in env.service.jobs


@pytest.mark.anyio
async def test_original_body_copied_before_await_and_cancel_unknown(tmp_path):
    async with running(tmp_path, wait=1) as env:
        await seed(env)
        value = body("start", env.path)
        req = SimpleNamespace(is_disconnected=lambda: asyncio.sleep(0, result=False))
        task = asyncio.create_task(workbench.dispatch(env.service, value, req))
        for _ in range(100):
            job = (await poll(env)).json()["job"]
            if job:
                break
            await asyncio.sleep(.001)
        assert job
        value["mode"] = "episode"
        assert env.service.store.load()["start"]["intent"]["mode"] == "working"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        reply = await request(env, "result", request_id="start")
        assert reply["code"] == "unknown_outcome" and reply["may_have_written"]
        assert env.service.store.load()["start"]["intent"]["mode"] == "working"


@pytest.mark.anyio
async def test_missing_durable_job_poison_prevents_reusing_session(tmp_path):
    async with running(tmp_path) as env:
        await start(env)
        (env.service.store.jobs / bridge.filename("start")).unlink()
        assert (await request(env, "start", request_id="reuse"))["code"] == "storage_failed"
        assert env.service.failed


@pytest.mark.anyio
async def test_restart_inspect_result_after_multiple_noops_has_stable_version(tmp_path):
    async with running(tmp_path) as env:
        current = (await start(env))["snapshot"]
        observed_heads = [await inspect(env, current)]
        current = observed_heads[0]["snapshot"]
        for index in (1, 2):
            task, job = await claim(env, **body("edit", env.path, request_id=f"noop-{index}",
                                              params={"Exposure2012": 0},
                                              expected_token=current["expected_token"]))
            current = current | {"expected_token": f"noop-token-{index}"}
            assert (await finish(env, job, {"ok": True, "code": "ok", "changed": False,
                                           "snapshot": current})).json() == {"ok": True}
            assert (await task).json()["workbench"]["version"] == index
            observed_heads.append(await inspect(env, current))
            current = observed_heads[-1]["snapshot"]
            for version, observed_head in enumerate(observed_heads):
                assert (await request(env, "result", request_id=observed_head["request_id"]))[
                    "workbench"]["version"] == version
    async with running(tmp_path) as env:
        for version, observed_head in enumerate(observed_heads):
            queried = await request(env, "result", request_id=observed_head["request_id"])
            assert queried == observed_head
            assert observed_head["workbench"]["version"] == version
        observed = await inspect(env, current)
        assert observed["workbench"]["version"] == 2
        assert (await request(env, "result", request_id=observed["request_id"])) == observed
        stored = env.service.store.load()[observed["request_id"]]
        assert stored["inspection_entry_id"] == "noop-2"
    async with running(tmp_path) as env:
        assert (await request(env, "result", request_id=observed["request_id"])) == observed


@pytest.mark.anyio
async def test_failed_inspection_record_does_not_turn_into_current_head_success(tmp_path):
    async with running(tmp_path) as env:
        first = await start(env)
        changed = copy.deepcopy(first["snapshot"])
        changed["settings"]["FullSDK"]["curves"] = [0, 2]
        bad = await inspect(env, changed)
        assert bad["code"] == "source_drift"
        result = await request(env, "result", request_id=bad["request_id"])
        assert result["code"] == "source_drift" and result["may_have_written"] is True
        assert "snapshot" not in result


@pytest.mark.anyio
async def test_unknown_result_query_remains_conservative_even_for_inspect(tmp_path):
    async with running(tmp_path, wait=.02) as env:
        await start(env, "episode")
        task, _ = await claim(env, **body("inspect", env.path, version=0))
        error = (await task).json()
        assert error["code"] == "unknown_outcome" and error["path"] == env.path
        lookup = body("result", error["path"], request_id=error["request_id"])
        result = await send(env, lookup)
        assert result["code"] == "unknown_outcome" and result["may_have_written"] is True
        assert env.service.store.load()[error["request_id"]]["inspection_entry_id"] == "start"
    async with running(tmp_path) as env:
        result = await send(env, lookup)
        assert result["code"] == "unknown_outcome" and result["may_have_written"] is True
        assert env.service.store.load()[error["request_id"]]["inspection_entry_id"] == "start"
        assert (await poll(env)).json()["job"] is False


@pytest.mark.anyio
@pytest.mark.parametrize("level,roots,code", [(Level.READ, True, "level_denied"),
                                             (Level.READ, False, "level_denied"),
                                             (Level.PATCH, False, "root_required"),
                                             (Level.FULL, False, "root_required")])
async def test_inspect_gate_runs_before_photo_or_ledger(tmp_path, monkeypatch, level, roots, code):
    async with running(tmp_path, level=level, roots=roots) as env:
        def unexpected(*args, **kwargs):
            pytest.fail("inspect must gate before touching photo policy or ledger")
        monkeypatch.setattr(env.service, "photo", unexpected)
        monkeypatch.setattr(env.service.store, "load", unexpected)
        result = await request(env, "inspect")
        assert result["code"] == code and result["may_have_written"] is False
        assert not env.service.jobs and env.service.active is None


@pytest.mark.anyio
@pytest.mark.parametrize("level", [Level.PATCH, Level.FULL])
async def test_inspect_allowed_with_write_level_and_root(tmp_path, level):
    async with running(tmp_path, level=level) as env:
        first = await start(env)
        result = await inspect(env, first["snapshot"])
        assert result["ok"]
        assert result["workbench"]["version"] == 0


@pytest.mark.anyio
async def test_restore_old_working_settings_after_restart_never_relabels_inspect(tmp_path):
    async with running(tmp_path) as env:
        original = await start(env)
        edited = await mutate(env, "edit", original["snapshot"], params={"Exposure2012": 1})
        assert original["snapshot"]["settings"]["Exposure2012"] == 0
        assert edited["snapshot"]["settings"]["Exposure2012"] == 1
        assert original["snapshot"]["photo_id"] == edited["snapshot"]["photo_id"]
    async with running(tmp_path) as env:
        # The user restored SDK settings to v0 outside Palantir. The ledger still
        # owns head v1, even though that same mutable photo once legitimately held v0.
        error = await inspect(env, original["snapshot"])
        assert error["code"] == "source_drift" and error["path"] == env.path
        lookup = body("result", error["path"], request_id=error["request_id"])
        result = await send(env, lookup)
        assert result["code"] == "source_drift" and not result["ok"]
        assert "snapshot" not in result and "workbench" not in result
        ledger_head = (await request(env, "get"))["session"]["candidates"]["main"]["head"]
        assert ledger_head["version"] == 1 and ledger_head["request_id"] == edited["request_id"]
        record_path = env.service.store.jobs / bridge.filename(error["request_id"])
        stored = env.service.store.read(record_path)["job"]
        assert stored["inspection_entry_id"] == edited["request_id"]
        assert stored["intent"] == body("inspect", env.path)
        original_record = record_path.read_bytes()
        # Even subsequent valid inspections cannot silently repair the old observation.
        correct = await inspect(env, edited["snapshot"])
        assert correct["workbench"]["version"] == 1
        assert (await send(env, lookup)) == result
    async with running(tmp_path, level=Level.READ) as env:
        assert (await send(env, lookup)) == result
        assert record_path.read_bytes() == original_record
        assert (await request(env, "get"))["session"]["candidates"]["main"]["head"]["version"] == 1


@pytest.mark.anyio
@pytest.mark.parametrize("explicit", [False, True])
async def test_legacy_unbound_inspect_does_not_guess_or_rewrite(tmp_path, explicit):
    async with running(tmp_path) as env:
        first = await start(env, "episode" if explicit else "working")
        observed = await inspect(env, first["snapshot"], **({"version": 0} if explicit else {}))
        stored = env.service.store.load()[observed["request_id"]]
        del stored["inspection_entry_id"]  # Pre-binding journal, otherwise valid and checksummed.
        env.service.store.save(stored)
        record_path = env.service.store.jobs / bridge.filename(observed["request_id"])
        original_record = record_path.read_bytes()
        result = await request(env, "result", request_id=observed["request_id"])
        assert result["code"] == "inspection_unbound"
        assert result["path"] == env.path and result["request_id"] == observed["request_id"]
        assert "snapshot" not in result
        assert (await request(env, "get"))["session"]["blocked"] is False
        assert record_path.read_bytes() == original_record
    async with running(tmp_path, level=Level.READ) as env:
        assert (await request(env, "result", request_id=observed["request_id"])) == result
        assert record_path.read_bytes() == original_record


@pytest.mark.anyio
@pytest.mark.parametrize("binding", [True, [], {}, "missing", "bad\n", "candidate"])
async def test_invalid_inspection_binding_fails_closed_without_sdk(tmp_path, binding):
    async with running(tmp_path) as env:
        first = await start(env, "episode")
        await mutate(env, "candidate", first["snapshot"], candidate_id="other")
        observed = await inspect(env, first["snapshot"], version=0)
        stored = env.service.store.load()[observed["request_id"]]
        env.service.store.save(stored | {"inspection_entry_id": binding})
        count = len(env.service.jobs)
        result = await request(env, "result", request_id=observed["request_id"])
        assert result["code"] == "inspection_binding_invalid"
        assert result["path"] == env.path and result["request_id"] == observed["request_id"]
        assert "snapshot" not in result and "workbench" not in result
        assert len(env.service.jobs) == count


@pytest.mark.anyio
async def test_inspection_binding_is_covered_by_journal_checksum(tmp_path):
    async with running(tmp_path) as env:
        first = await start(env)
        observed = await inspect(env, first["snapshot"])
        path = env.service.store.jobs / bridge.filename(observed["request_id"])
        record = env.service.store.read(path)
        record["job"]["inspection_entry_id"] = "forged"
        env.service.store.atomic(path, record)  # Deliberately do not update the checksum.
        result = await request(env, "result", request_id=observed["request_id"])
        assert result["code"] == "storage_failed" and result["may_have_written"] is True
        assert env.service.failed
