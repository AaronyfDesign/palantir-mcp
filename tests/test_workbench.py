"""Workbench schema, projection and real durable Bridge with an in-process mock SDK."""

import copy
import json
from pathlib import Path

import pytest
from test_bridge import claim, finish, lua_curve_worker, poll, prepare, running, seed, seed_curves
from test_workflow_bridge import commit as primitive_commit
from test_workflow_bridge import observe, outcome

from palantir_mcp import bridge, workbench
from palantir_mcp.curves import CURVE_NAME, CURVE_NAMES
from palantir_mcp.params import PARAMETERS
from palantir_mcp.settings import Level


def body(operation, path="/photos/a.NEF", **kwargs):
    values = {"operation": operation, "path": path, "session_id": "s", "candidate_id": "main",
              "mode": "working", "request_id": operation, "expected_token": "token-1",
              "apply_request_id": "parent-apply", "limit": 10, "offset": 0,
              "params": {"Exposure2012": 1}, "source_candidate_id": "main", "source_version": 0,
              "left_candidate_id": "main", "left_version": 0,
              "right_candidate_id": "main", "right_version": 0,
              "failed_request_id": "failed", "scope": "master",
              "master_probe_request_id": "master-probe", "source_probe_request_id": "source-probe",
              "disposition": "baseline_verified", "confirmed": True,
              "confirmed_by": "Fixture human", "note": "Manually verified full baselines."}
    return {"action": "workbench", **{k: values[k] for k in workbench.FIELDS[operation]}, **kwargs}


async def send(env, value):
    return (await env.client.post("/bridge/call", headers={"X-Palantir-Client": "mcp"},
                                  json=value)).json()


async def request(env, operation, **kwargs):
    return await send(env, body(operation, env.path, **kwargs))


async def mutate(env, operation, before, *, patch=None, **kwargs):
    value = body(operation, env.path, expected_token=before["expected_token"], **kwargs)
    task, job = await claim(env, **value)
    stored = env.service.store.load()[job["request_id"]]
    assert stored["intent"] == value
    assert "intent" not in job
    backup = (await prepare(env, job, before)).json()["backup_path"]
    assert json.loads(Path(backup).read_text()) == before
    result = outcome(env, job, before, backup, photo="copy-" + job["request_id"])
    if patch:
        patch(result)
    ack = await finish(env, job, result)
    assert ack.json() == {"ok": True}, ack.text
    response = (await task).json()
    assert response["ok"], response
    assert {k: response[k] for k in result} == result
    assert "workbench" not in env.service.store.load()[job["request_id"]]["response"]
    return response


async def start(env, mode="working"):
    return await mutate(env, "start", await seed(env), mode=mode)


async def inspect(env, snap, **kwargs):
    value = body("inspect", env.path, **kwargs)
    task, job = await claim(env, **value)
    assert job["target"] == bridge.target_of(snap)
    stored = env.service.store.load()[job["request_id"]]
    assert stored["intent"] == value
    assert isinstance(stored["inspection_entry_id"], str)
    assert "inspection_entry_id" not in job
    assert "inspection_entry_id" not in stored["request"]
    fresh = snap | {"expected_token": "inspect-" + job["request_id"]}
    assert (await finish(env, job, {"ok": True, "code": "ok", "snapshot": fresh})).json() == {
        "ok": True}
    return (await task).json()


@pytest.mark.parametrize("operation", workbench.FIELDS)
def test_exact_schema_public_contract(operation):
    value = body(operation)
    assert "action" not in workbench.FIELDS[operation]
    assert {"operation", "path"} <= workbench.FIELDS[operation]
    assert workbench.validate_request(value) is value
    for key in value:
        with pytest.raises(bridge.Failure):
            workbench.validate_request({k: v for k, v in value.items() if k != key})
    for key in {"bogus", "target", "workflow", "settings", "params", "version", "mode",
                "inspection_entry_id"} - (
            workbench.FIELDS[operation] | workbench.OPTIONAL[operation]):
        with pytest.raises(bridge.Failure):
            workbench.validate_request(value | {key: {}})


@pytest.mark.parametrize("value", [None, [], "start", {}, {"operation": []},
                                  body("start", action="apply"), body("start", mode=[]),
                                  body("start", mode="version")])
def test_invalid_envelopes(value):
    with pytest.raises(bridge.Failure):
        workbench.validate_request(value)


@pytest.mark.parametrize("key", ["session_id", "candidate_id", "source_candidate_id",
                                 "left_candidate_id", "right_candidate_id"])
@pytest.mark.parametrize("value", [True, 1, None, [], "", "a" * 41, "UPPER", "中文", "a\n", "a|b",
                                   "*", "../a"])
def test_names(key, value):
    operation = ("diff" if key.startswith(("left", "right")) else
                 "candidate" if key.startswith("source") else "edit")
    with pytest.raises(bridge.Failure):
        workbench.validate_request(body(operation, **{key: value}))


@pytest.mark.parametrize("operation,key", [("inspect", "version"), ("candidate", "source_version"),
                                           ("diff", "left_version"), ("diff", "right_version")])
@pytest.mark.parametrize("value", [True, False, -1, 1.0, "0", None, [], {}])
def test_version_is_nonnegative_integer_not_bool(operation, key, value):
    with pytest.raises(bridge.Failure):
        workbench.validate_request(body(operation, **{key: value}))


@pytest.mark.parametrize("patch", [{}, [], None, {"Exposure2012": True}, {"Exposure2012": "1"},
                                   {"Exposure2012": float("nan")}, {"Exposure2012": float("inf")},
                                   {"Exposure2012": 10 ** 400}, {"Exposure2012": 1.001},
                                   {"Exposure2012": 6}, {"Texture": -101}, {"Texture": 0.5},
                                   {"Temp": 1999}, {"Temperature": 5500}, {"Crop": 1},
                                   {"Exposure2012": 1, "bad": 0}])
def test_parameter_rejection(patch):
    with pytest.raises(bridge.Failure, match="invalid_params"):
        workbench.validate_request(body("edit", params=patch))


@pytest.mark.parametrize("definition", PARAMETERS, ids=lambda p: p.name)
def test_all_scalar_parameter_bounds_and_steps(definition):
    for value in (definition.min, definition.max, definition.min + definition.step):
        assert workbench.validate_request(body("edit", params={definition.name: value}))
    for value in (definition.min - definition.step, definition.max + definition.step,
                  definition.min + definition.step / 2):
        with pytest.raises(bridge.Failure, match="invalid_params"):
            workbench.validate_request(body("edit", params={definition.name: value}))


@pytest.mark.parametrize("path", ["relative.NEF", "", None, [], "/a\x00.NEF"])
def test_path_schema(path):
    with pytest.raises(bridge.Failure, match="invalid_path"):
        workbench.validate_request(body("get", path))


@pytest.mark.parametrize("key,value", [("request_id", "a\n"), ("request_id", "a" * 81),
                                      ("request_id", None), ("expected_token", ""),
                                      ("expected_token", []), ("expected_token", "x" * 4097)])
def test_request_token_schema(key, value):
    with pytest.raises(bridge.Failure):
        workbench.validate_request(body("start", **{key: value}))


def test_json_pointer_diff_preserves_missing_null_arrays_nested_and_types():
    left = {"a/b~": {"missing": None, "arr": [None, {"x": True}, 3]}, "empty": {}, "type": 1}
    right = {"a/b~": {"added": None, "arr": [None, {"x": 1}]}, "empty": [], "type": True}
    result = workbench.diff_settings(left, right)
    assert result == [
        {"path": "/a~1b~0/added", "left_exists": False, "right_exists": True, "right": None},
        {"path": "/a~1b~0/arr/1/x", "left_exists": True, "right_exists": True,
         "left": True, "right": 1},
        {"path": "/a~1b~0/arr/2", "left_exists": True, "right_exists": False, "left": 3},
        {"path": "/a~1b~0/missing", "left_exists": True, "right_exists": False, "left": None},
        {"path": "/empty", "left_exists": True, "right_exists": True, "left": {}, "right": []},
        {"path": "/type", "left_exists": True, "right_exists": True, "left": 1, "right": True},
    ]
    assert workbench.diff_settings(left, copy.deepcopy(left)) == []
    assert workbench.diff_settings({}, {"": 1})[0]["path"] == "/"
    assert workbench.diff_settings([], [None])[0]["right"] is None


@pytest.mark.anyio
async def test_working_head_versions_noop_two_candidates_and_offline_get(tmp_path):
    async with running(tmp_path) as env:
        first = await start(env)
        assert first["workbench"] == {"session_id": "s", "candidate_id": "main", "version": 0,
                                       "kind": "working", "immutable": False, "operation": "start"}
        edited = await mutate(env, "edit", first["snapshot"], params={"Temp": 6000})
        assert edited["snapshot"]["photo_id"] == first["snapshot"]["photo_id"]
        assert edited["workbench"]["version"] == 1
        archived = await mutate(env, "version", edited["snapshot"])
        assert archived["workbench"]["version"] == 2 and archived["workbench"]["immutable"]
        overview = await request(env, "get")
        assert overview["session"]["candidates"]["main"]["head"]["version"] == 1
        assert [e["version"] for e in overview["session"]["candidates"]["main"]["versions"]] == [2]
        fork = await mutate(env, "candidate", archived["snapshot"],
                            candidate_id="b", source_version=2)
        fork_edit = await mutate(env, "edit", fork["snapshot"],
                                 candidate_id="b", request_id="b-edit",
                                 params={"Exposure2012": 2})
        observed = await inspect(env, edited["snapshot"])
        assert observed["workbench"]["version"] == 1
        assert observed["workbench"]["operation"] == "inspect"
        next_edit = await mutate(env, "edit", observed["snapshot"], request_id="edit-3",
                                 params={"Exposure2012": 1})
        assert next_edit["workbench"]["version"] == 3
        task, job = await claim(env, **body("edit", env.path, request_id="noop",
                                          expected_token=next_edit["snapshot"]["expected_token"]))
        noop = {"ok": True, "code": "ok", "changed": False,
                "snapshot": next_edit["snapshot"] | {"expected_token": "noop"}}
        assert (await finish(env, job, noop)).json() == {"ok": True}
        assert (await task).json()["workbench"]["version"] == 4
        overview = await request(env, "get")
        assert overview["session"]["candidates"]["b"]["head"]["target"] == bridge.target_of(
            fork_edit["snapshot"])
        assert "settings" not in json.dumps(overview) and "token" not in json.dumps(overview)
        assert env.service.store.load()["start"]["baseline"]["settings"]["FullSDK"] == {
            "curves": [0, 1]}
        env.service.cache = None
        env.service.instance = None
        count = len(env.service.jobs)
        assert (await request(env, "get")) == overview
        assert len(env.service.jobs) == count


@pytest.mark.anyio
async def test_episode_archives_old_replay_nested_diff_and_candidate_kind(tmp_path):
    async with running(tmp_path) as env:
        before = await seed(env)
        before["settings"]["FullSDK"] = {"a/b~": [None, {"bool": True}], "gone": None}
        await observe(env, before)
        first = await mutate(env, "start", before, mode="episode")
        def sdk_normalization(result):
            result["snapshot"]["settings"]["FullSDK"] = {"a/b~": [None, {"bool": False}, []]}
        edited = await mutate(env, "edit", first["snapshot"], patch=sdk_normalization)
        version = await mutate(env, "version", edited["snapshot"])
        assert [r["workbench"]["version"] for r in (first, edited, version)] == [0, 1, 2]
        assert len({r["snapshot"]["photo_id"] for r in (first, edited, version)}) == 3
        old = await inspect(env, first["snapshot"], version=0)
        replayed = await mutate(env, "replay", old["snapshot"], candidate_id="recovered")
        assert replayed["workbench"]["kind"] == "working"
        assert replayed["workbench"]["immutable"] is False
        assert replayed["snapshot"]["settings"] == first["snapshot"]["settings"]
        assert env.service.jobs["replay"]["params"] == {}
        edited_replay = await mutate(env, "edit", replayed["snapshot"], candidate_id="recovered",
                                     request_id="edit-replay")
        assert edited_replay["snapshot"]["photo_id"] == replayed["snapshot"]["photo_id"]
        old = await inspect(env, first["snapshot"], version=0)
        candidate = await mutate(env, "candidate", old["snapshot"], candidate_id="branch")
        assert candidate["workbench"]["kind"] == "episode"
        assert candidate["workbench"]["immutable"]
        env.service.cache = None
        count = len(env.service.jobs)
        result = await request(env, "diff", right_version=1)
        differences = {d["path"]: d for d in result["differences"]}
        assert set(differences) == {"/Exposure2012", "/FullSDK/a~1b~0/1/bool",
                                    "/FullSDK/a~1b~0/2", "/FullSDK/gone"}
        assert differences["/FullSDK/gone"]["left"] is None
        assert differences["/FullSDK/gone"]["right_exists"] is False
        assert len(env.service.jobs) == count
        assert (await request(env, "diff", right_candidate_id="branch"))["differences"] == []
        assert (await request(env, "diff", right_candidate_id="recovered"))["code"] == (
            "version_not_found")


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["working", "episode"])
async def test_idempotency_durable_restart_projection_no_rewrite(tmp_path, mode):
    async with running(tmp_path) as env:
        first = await start(env, mode)
        original = body("start", env.path, mode=mode)
        assert (await send(env, original)) == first
        conflict = original | {"mode": "episode" if mode == "working" else "working"}
        assert (await send(env, conflict))["code"] == "request_id_conflict"
        saved = {p.name: p.read_bytes() for p in env.service.store.jobs.iterdir()}
    async with running(tmp_path, level=Level.READ) as env:
        assert (await request(env, "result", request_id="start")) == first
        assert (await send(env, original))["code"] == "level_denied"
        assert (await request(env, "get"))["session"]["candidates"]["main"]["head"]["version"] == 0
        assert (await request(env, "inspect"))["code"] == "level_denied"
        for name, contents in saved.items():
            assert (env.service.store.jobs / name).read_bytes() == contents
    async with running(tmp_path) as env:
        assert (await send(env, original)) == first
        assert (await request(env, "result", request_id="start")) == first
        assert (await poll(env)).json()["job"] is False
        if mode == "working":
            current = (await inspect(env, first["snapshot"]))["snapshot"]
            assert (await request(env, "edit", expected_token=current["expected_token"]))[
                "code"] == "ownership_lost"


@pytest.mark.anyio
@pytest.mark.parametrize("mode,expected", [("working", "source_drift"),
                                          ("episode", "version_drift")])
@pytest.mark.parametrize("field", ["settings", "copy_name", "is_virtual_copy"])
async def test_inspect_and_mutation_fail_closed_on_drift(tmp_path, mode, expected, field):
    async with running(tmp_path) as env:
        first = await start(env, mode)
        changed = copy.deepcopy(first["snapshot"])
        if field == "settings":
            changed["settings"]["FullSDK"]["curves"][1] = None
        else:
            changed[field] = "renamed" if field == "copy_name" else False
        checked = await inspect(env, changed)
        assert checked["code"] == expected
        token = env.service.cache[0]["expected_token"]
        count = len(env.service.jobs)
        assert (await request(env, "edit", expected_token=token))["code"] == expected
        assert len(env.service.jobs) == count
        assert checked["path"] == env.path
        query = await request(env, "result", request_id=checked["request_id"])
        assert query["ok"] is False


@pytest.mark.anyio
@pytest.mark.parametrize("name", bridge.PROTECTED_NAMES)
async def test_python_protection_precedes_source_drift_and_no_sdk_dispatch(tmp_path, name):
    async with running(tmp_path) as env:
        first = await start(env)
        changed = copy.deepcopy(first["snapshot"])
        changed["copy_name"] = "prefix-" + name.upper()
        changed["settings"]["FullSDK"] = {"changed": True}
        await observe(env, changed)
        count = len(env.service.jobs)
        assert (await request(env, "edit", expected_token=changed["expected_token"]))[
            "code"] == "protected_photo"
        assert len(env.service.jobs) == count


@pytest.mark.anyio
async def test_immutable_precedes_wrong_candidate_and_tokens_bind_identity(tmp_path):
    async with running(tmp_path) as env:
        first = await start(env)
        sealed = await mutate(env, "version", first["snapshot"])
        assert (await request(env, "edit", expected_token=sealed["snapshot"]["expected_token"]))[
            "code"] == "immutable_version"
        assert (await request(env, "version", request_id="v2", expected_token="wrong"))[
            "code"] == "stale_token"
        await observe(env, first["snapshot"] | {"catalog_id": "other-catalog"})
        assert (await request(env, "version", request_id="v2",
                              expected_token=first["snapshot"]["expected_token"]))[
            "code"] == "source_drift"


@pytest.mark.anyio
async def test_candidate_source_must_be_immutable_and_not_mutable_head(tmp_path):
    async with running(tmp_path) as env:
        first = await start(env)
        for operation in ("candidate", "replay"):
            result = await request(env, operation, candidate_id="b",
                                   expected_token=first["snapshot"]["expected_token"])
            assert result["code"] == "version_not_found"
        archived = await mutate(env, "version", first["snapshot"])
        await observe(env, first["snapshot"])
        for operation in ("candidate", "replay"):
            result = await request(env, operation, candidate_id="b", source_version=1,
                                   expected_token=first["snapshot"]["expected_token"])
            assert result["code"] == "version_drift"
        await observe(env, archived["snapshot"])
        fork = await mutate(env, "candidate", archived["snapshot"],
                            candidate_id="b", source_version=1)
        assert (await request(env, "candidate", candidate_id="b", source_version=1,
                              request_id="duplicate",
                              expected_token=fork["snapshot"]["expected_token"]))[
            "code"] == "candidate_exists"
        assert (await request(env, "inspect", version=0))["code"] == "version_not_found"
        assert (await request(env, "inspect", version=1000000))["code"] == "version_not_found"


@pytest.mark.anyio
@pytest.mark.parametrize("worker_code", ["target_mismatch", "no_selection", "no_catalog",
                                          "file_unavailable", "selection_ambiguous"])
async def test_inspect_missing_target_or_wrong_family_is_not_recreated(tmp_path, worker_code):
    async with running(tmp_path) as env:
        first = await start(env, "episode")
        task, job = await claim(env, **body("inspect", env.path, version=0))
        assert job["target"] == bridge.target_of(first["snapshot"])
        assert (await finish(env, job, {"ok": False, "code": worker_code,
                                       "may_have_written": False})).json() == {"ok": True}
        assert (await task).json()["code"] == worker_code
        assert (await request(env, "replay", candidate_id="b"))["code"] == "stale_token"
        assert (await poll(env)).json()["job"] is False


@pytest.mark.anyio
async def test_legacy_d3_change_detected_without_mutating_head(tmp_path):
    from test_bridge import apply_args, success
    async with running(tmp_path) as env:
        first = await start(env)
        before = first["snapshot"]
        args = apply_args(env, "legacy") | {"expected_token": before["expected_token"]}
        task, job = await claim(env, "apply", **args)
        backup = (await prepare(env, job, before)).json()["backup_path"]
        result = success(env, job, before, backup)
        result["snapshot"]["photo_id"] = before["photo_id"]
        result["snapshot"]["copy_name"] = before["copy_name"]
        assert (await finish(env, job, result)).json() == {"ok": True}
        assert (await task).json()["ok"]
        assert (await request(env, "edit", expected_token="token-2"))["code"] == "source_drift"
        assert (await inspect(env, result["snapshot"]))["code"] == "source_drift"
        assert (await request(env, "get"))["session"]["candidates"]["main"]["head"]["version"] == 0


@pytest.mark.anyio
async def test_names_do_not_grant_ownership_or_create_sessions(tmp_path):
    async with running(tmp_path) as env:
        before = await seed(env)
        before.update(photo_id="foreign-copy", is_virtual_copy=True,
                      copy_name="PLNT|s|main|v000000|work")
        await observe(env, before)
        assert (await request(env, "get"))["code"] == "not_found"
        assert (await request(env, "edit"))["code"] == "not_found"
        first = await mutate(env, "start", before)
        assert first["ok"]  # Name alone is not evidence this source belongs to s.
        assert (await request(env, "start", request_id="again"))["code"] == "session_exists"
        second = await mutate(env, "start", first["snapshot"],
                              session_id="another", request_id="s2")
        assert second["snapshot"]["settings"] == before["settings"]
    (tmp_path / "direct").mkdir()
    async with running(tmp_path / "direct") as env:
        first, _, _ = await primitive_commit(env, await seed(env), session_id="s")
        assert (await request(env, "start", expected_token=first["snapshot"]["expected_token"]))[
            "code"] == "source_same_session"


@pytest.mark.anyio
async def test_result_rejects_primitive_only_id_and_mutation_conflicts(tmp_path):
    async with running(tmp_path) as env:
        await seed(env)
        rid = next(iter(env.service.jobs))
        assert (await request(env, "result", request_id=rid))["code"] == "not_found"
        assert (await request(env, "result", request_id=rid))["may_have_written"] is True
        assert (await request(env, "start", request_id=rid))["code"] == "request_id_conflict"
        assert (await request(env, "result", request_id="absent"))["may_have_written"] is True


@pytest.mark.anyio
@pytest.mark.parametrize("operation", ["candidate", "replay"])
async def test_archive_drift_blocks_cloning_in_python(tmp_path, operation):
    async with running(tmp_path) as env:
        first = await start(env, "episode")
        changed = copy.deepcopy(first["snapshot"])
        changed["settings"]["FullSDK"] = {"masks": [{"enabled": True, "points": [None, 0]}]}
        await observe(env, changed)
        count = len(env.service.jobs)
        denied = await request(env, operation, candidate_id="new",
                               expected_token=changed["expected_token"])
        assert denied["code"] == "version_drift"
        assert len(env.service.jobs) == count
        assert (await request(env, "diff"))["differences"] == []


@pytest.mark.anyio
async def test_wrong_candidate_token_cannot_pollute_other_head(tmp_path):
    async with running(tmp_path) as env:
        first = await start(env)
        archive = await mutate(env, "version", first["snapshot"])
        fork = await mutate(env, "candidate", archive["snapshot"],
                            candidate_id="b", source_version=1)
        count = len(env.service.jobs)
        assert (await request(env, "edit", expected_token=fork["snapshot"]["expected_token"]))[
            "code"] == "source_drift"
        assert len(env.service.jobs) == count
        overview = await request(env, "get")
        assert overview["session"]["candidates"]["main"]["head"]["version"] == 0
        assert overview["session"]["candidates"]["b"]["head"]["version"] == 0


@pytest.mark.anyio
async def test_complex_graph_restarts_without_cache_and_result_keeps_original_projection(tmp_path):
    async with running(tmp_path) as env:
        initial = await start(env, "episode")
        edited = await mutate(env, "edit", initial["snapshot"])
        sealed = await mutate(env, "version", edited["snapshot"])
        fork = await mutate(env, "candidate", sealed["snapshot"],
                            source_version=2, candidate_id="fork")
        replay = await mutate(env, "replay", fork["snapshot"], source_candidate_id="fork",
                              candidate_id="recovery")
        changed = await mutate(env, "edit", replay["snapshot"], request_id="recovery-edit",
                               candidate_id="recovery", params={"Exposure2012": 2})
        recovered_archive = await mutate(env, "version", changed["snapshot"],
                                         candidate_id="recovery", request_id="recovery-seal")
        head_read = await inspect(env, changed["snapshot"], candidate_id="recovery")
        overview = await request(env, "get")
        stored = env.service.store.load()
        replies = {r["request_id"]: r for r in (initial, edited, sealed, fork, replay,
                                               changed, recovered_archive, head_read)}
    async with running(tmp_path) as env:
        assert env.service.cache is None
        assert (await request(env, "get")) == overview
        for rid, response in replies.items():
            assert (await request(env, "result", request_id=rid)) == response
            if stored[rid]["action"] == "work_apply":
                assert (await send(env, stored[rid]["intent"])) == response
        observed = await inspect(env, initial["snapshot"], version=0)
        new = await mutate(env, "replay", observed["snapshot"],
                           candidate_id="old-version", request_id="old-replay")
        assert new["snapshot"]["settings"] == initial["snapshot"]["settings"]
        assert (await request(env, "get"))["session"]["candidates"]["main"]["head"]["version"] == 2


@pytest.mark.anyio
async def test_replay_full_sdk_readback_rejection_cannot_enter_ledger(tmp_path):
    async with running(tmp_path) as env:
        first = await start(env, "episode")
        task, job = await claim(env, **body("replay", env.path, candidate_id="b",
                                          expected_token=first["snapshot"]["expected_token"]))
        backup = (await prepare(env, job, first["snapshot"])).json()["backup_path"]
        good = outcome(env, job, first["snapshot"], backup, photo="replayed")
        bad = copy.deepcopy(good)
        bad["snapshot"]["settings"]["FullSDK"]["curves"][1] = None
        assert (await finish(env, job, bad)).json()["code"] == "readback_mismatch"
        assert "b" not in (await request(env, "get"))["session"]["candidates"]
        assert (await finish(env, job, good)).json() == {"ok": True}
        assert (await task).json()["workbench"]["kind"] == "working"


@pytest.mark.anyio
async def test_inspect_wrong_catalog_is_rejected_by_target_binding(tmp_path):
    async with running(tmp_path) as env:
        first = await start(env, "episode")
        task, job = await claim(env, **body("inspect", env.path, version=0))
        wrong = first["snapshot"] | {"catalog_id": "another"}
        assert (await finish(env, job, {"ok": True, "code": "ok", "snapshot": wrong})).json()[
            "code"] == "target_mismatch"
        assert (await finish(env, job, {"ok": False, "code": "target_mismatch",
                                       "may_have_written": False})).json() == {"ok": True}
        assert (await task).json()["may_have_written"] is False


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["workbench", "work_snapshot"])
async def test_inspection_entry_id_cannot_be_supplied_over_http(tmp_path, action):
    async with running(tmp_path) as env:
        first = await start(env)
        value = (body("inspect", env.path) if action == "workbench" else
                 {"action": action, "path": env.path,
                  "target": bridge.target_of(first["snapshot"])})
        count = len(env.service.jobs)
        denied = await send(env, value | {"inspection_entry_id": "start"})
        assert denied["code"] == "invalid_request"
        assert len(env.service.jobs) == count


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["working", "episode"])
async def test_inspection_admission_binding_is_durable_before_worker_result(tmp_path, mode):
    async with running(tmp_path) as env:
        first = await start(env, mode)
        edited = await mutate(env, "edit", first["snapshot"])
        cases = [(body("inspect", env.path), edited)]
        if mode == "episode":
            cases.append((body("inspect", env.path, version=0), first))
        else:
            archived = await mutate(env, "version", edited["snapshot"])
            # Working archives do not replace the live head.
            cases.append((body("inspect", env.path, version=2), archived))
        for value, entry in cases:
            task, job = await claim(env, **value)
            record = env.service.store.read(
                env.service.store.jobs / bridge.filename(job["request_id"]))
            stored = record["job"]
            assert stored["state"] == "claimed" and stored["response"] is None
            assert stored["inspection_entry_id"] == entry["request_id"]
            assert stored["intent"] == value
            assert record["checksum"] == bridge.digest(stored)
            assert "inspection_entry_id" not in job
            assert "inspection_entry_id" not in stored["request"]
            fresh = entry["snapshot"] | {"expected_token": job["request_id"]}
            response = await finish(env, job, {"ok": True, "code": "ok", "snapshot": fresh})
            assert response.json() == {"ok": True}
            result = (await task).json()
            assert result["workbench"]["version"] == entry["workbench"]["version"]
            assert "inspection_entry_id" not in result


@pytest.mark.parametrize("name", CURVE_NAMES)
@pytest.mark.parametrize("points", [[0, 0, 255, 254], [0, 24, 128, 150, 255, 230]])
def test_curve_edit_schema_retains_scalar_step_and_strict_confirmation(name, points):
    independent = body("edit", params={name: points}, confirmed=True)
    assert workbench.validate_request(independent) is independent
    params = independent["params"] | {"Dehaze": 10}
    assert workbench.validate_request(body("edit", params=params, confirmed=True))
    assert workbench.validate_request(body("edit", params=params))  # Baseline decides change/noop.
    for patch in ({"confirmed": False}, {"confirmed": 1}, {"confirm": True},
                  {"params": params | {"Dehaze": .5}},
                  {"params": params | {CURVE_NAME: "Custom"}}):
        with pytest.raises(bridge.Failure):
            workbench.validate_request(body("edit", params=params) | patch)


@pytest.mark.parametrize("name", CURVE_NAMES)
@pytest.mark.parametrize("points", [
    [], [0, 0], [0, 0, 255], [[0, 0], [255, 255]], [False, 0, 255, 255],
    [0, 0, 255, float("inf")], [0, 0, 255, float("nan")], [0, 0, 254, 254],
    [0, 0, 0, 1, 255, 255], [0, 0, 64, 120, 128, 100, 255, 255],
    [0, 0, 256, 200, 255, 255], [0, 0, 128, -1, 255, 255],
    [n for i in range(65) for n in (i * 255 / 64, i * 255 / 64)],
    "0, 0, 255, 255", {"points": [0, 0, 255, 255]},
])
def test_curve_edit_schema_rejects_entire_invalid_patch(name, points):
    for params in ({name: points}, {name: points, "Exposure2012": 1}):
        with pytest.raises(bridge.Failure, match="invalid_params"):
            workbench.validate_request(body("edit", params=params, confirmed=True))


@pytest.mark.parametrize("definition", PARAMETERS, ids=lambda p: p.name)
def test_curve_edit_does_not_relax_any_scalar_type_or_step(definition):
    for value in (True, str(definition.min), [0, 0, 255, 255],
                  definition.max + definition.step, definition.min + definition.step / 2):
        with pytest.raises(bridge.Failure, match="invalid_params"):
            workbench.validate_request(body("edit", confirmed=True, params={
                "ToneCurvePV2012": [0, 0, 255, 255], definition.name: value}))


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["working", "episode"])
async def test_scalar_edits_with_curve_snapshots_keep_workbench_history_and_restart(tmp_path, mode):
    async with running(tmp_path, wait=2) as env:
        before = await seed_curves(env)
        before["settings"].update(Dehaze=0, PostCropVignetteStyle=0)
        before["params"].update(Dehaze=0, PostCropVignetteStyle=0)
        await observe(env, before)
        first = await mutate(env, "start", before, mode=mode)
        edited = await mutate(env, "edit", first["snapshot"],
                              params={"Dehaze": 12, "PostCropVignetteStyle": 2})
        assert {k: edited["snapshot"]["params"][k] for k in CURVE_NAMES} == {
            k: before["params"][k] for k in CURVE_NAMES}
        assert edited["snapshot"]["settings"][CURVE_NAME] == "Linear"
        assert [t["operation"] for t in edited["evidence"]["write_targets"]] == (
            ["setValue", "setValue"] + (["setRawMetadata"] if mode == "episode" else []))
        for job in env.service.jobs.values():
            if job.get("baseline"):
                workbench.checked_snapshot(job["baseline"], job)
        overview = await request(env, "get")
    async with running(tmp_path) as env:
        assert await request(env, "get") == overview
        assert await request(env, "result", request_id="edit") == edited
        assert (await poll(env)).json()["job"] is False


@pytest.mark.anyio
@pytest.mark.parametrize("mixed", [False, True], ids=["independent-curve", "curve-and-scalar"])
async def test_product_lua_workbench_curve_confirmation_projection_and_restart(tmp_path, mixed):
    async with running(tmp_path, wait=2) as env, lua_curve_worker(env) as worker:
        task, job = await claim(env)
        initial = await worker.execute(job)
        assert (await finish(env, job, initial)).json() == {"ok": True}
        await task
        first_body = body("start", env.path, expected_token=initial["snapshot"]["expected_token"])
        task, job = await claim(env, **first_body)
        created = await worker.execute(job)
        assert (await finish(env, job, created)).json() == {"ok": True}
        started = (await task).json()
        params = {"ToneCurvePV2012Red": [0, 0, 128, 150, 255, 255]}
        if mixed:
            params["Dehaze"] = 12
        args = body("edit", env.path, expected_token=started["snapshot"]["expected_token"],
                    params=params)
        cached, count = env.service.cache, len(env.service.jobs)
        assert (await send(env, args))["code"] == "confirmation_required"
        assert env.service.cache is cached and len(env.service.jobs) == count
        args["confirmed"] = True
        task, job = await claim(env, **args)
        assert "confirmed" not in job
        stored = env.service.jobs["edit"]
        assert stored["intent"]["confirmed"] is stored["request"]["confirmed"] is True
        result = await worker.execute(job)
        assert result["ok"], result
        assert (await finish(env, job, result)).json() == {"ok": True}
        edited = (await task).json()
        assert edited["workbench"]["version"] == 1
        assert edited["snapshot"]["params"]["ToneCurvePV2012Red"] == (
            args["params"]["ToneCurvePV2012Red"])
        assert await send(env, args) == edited
        assert await request(env, "result", request_id="edit") == edited
        ledger = workbench.load(env.service)
        workbench.checked_snapshot(ledger.entries["edit"]["snapshot"], ledger.jobs["edit"])
        await worker.send({"kind": "stop"})
        evidence = await worker.receive()
        assert len(evidence["photo_writes"]) == 1
        assert evidence["master"] == initial["snapshot"]["settings"]
    async with running(tmp_path) as env:
        assert await request(env, "result", request_id="edit") == edited
        assert await send(env, args) == edited
        assert (await poll(env)).json()["job"] is False
