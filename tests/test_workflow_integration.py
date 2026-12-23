"""D5 real loopback -> product Lua transport/executor -> mock SDK, never Lightroom."""

import json
from collections import Counter
from dataclasses import replace
from pathlib import Path

import anyio
import pytest
from test_bridge_integration import assert_policy_evidence, assert_policy_result
from test_bridge_integration import integration as integration_fixture
from test_workflow_bridge import workflow

from palantir_mcp import bridge
from palantir_mcp.bridge import BridgeClient, target_of
from palantir_mcp.settings import Level

integration = integration_fixture


async def connected(client, runtime):
    while True:
        status = await client.call("status")
        if status.get("connected"):
            return status
        assert runtime.process.poll() is None, runtime.output()
        await anyio.sleep(.02)


@pytest.mark.integration
@pytest.mark.anyio
@pytest.mark.parametrize("integration", [("NEF", 0), ("JPG", 1)], indirect=True)
async def test_real_workflows_and_jsonl_prove_all_setters_target_only_copies(integration):
    runtime = integration
    client, path = BridgeClient(runtime.settings), str(runtime.photo)
    with anyio.fail_after(runtime.remaining()):
        await connected(client, runtime)
        initial = await client.call("snapshot", path=path)
        assert initial["ok"], initial
        master = initial["snapshot"]
        replies = []
        raw = runtime.photo.suffix == ".NEF"

        async def execute(source, mode, rid, params, candidate="a"):
            result = await client.call("work_apply", path=path, request_id=rid,
                                       expected_token=source["expected_token"], params=params,
                                       workflow=workflow(mode, candidate_id=candidate))
            assert result["ok"] and result["changed"] is True, result
            assert result["sdk_verified"] is True
            assert result["history_verified"] is result["preview_verified"] is False
            assert result["snapshot"]["settings"] == source["settings"] | params
            assert result["source"] == target_of(source)
            assert result["evidence"]["master"] == target_of(master) | {
                "before": master["settings"], "after": master["settings"]}
            assert json.loads(Path(result["backup_path"]).read_text()) == source
            replies.append(result)
            return result["snapshot"]

        work = await execute(master, "work", "start-empty", {})
        assert work["settings"] == master["settings"] and work["photo_id"] != master["photo_id"]
        continued = await execute(work, "continue", "continue", {"Exposure2012": 1})
        assert continued["photo_id"] == work["photo_id"]
        branch = await execute(continued, "work", "candidate-b", {}, "b")
        assert branch["photo_id"] != continued["photo_id"]
        if raw:
            denied = await client.call(
                "work_apply", path=path, request_id="version-b",
                expected_token=branch["expected_token"], params={"Highlights2012": -20},
                workflow=workflow("version", candidate_id="b"))
            assert_policy_result(runtime, denied, "version-b")
            assert await client.call("result", path=path, request_id="version-b") == denied
            # Separate scenario operations, not a retry/split of the refused version.
            # Inspect proves the source is unchanged and supplies a fresh token.
            inspected = await client.call("work_snapshot", path=path, target=target_of(branch))
            assert inspected["ok"], inspected
            assert inspected["snapshot"]["expected_token"] != branch["expected_token"]
            # Read-only inspection adds a bounded observation block; the historical
            # mutation receipt/backup remains unchanged. Compare every original field.
            observations = {"read_only": True, "host_verified": False,
                            "CameraProfile": {"status": "unavailable"},
                            "Look": {"status": "unavailable"}}
            assert "CameraProfile" not in branch["settings"] and "Look" not in branch["settings"]
            assert {k: v for k, v in inspected["snapshot"].items() if k != "expected_token"} == {
                k: v for k, v in branch.items() if k != "expected_token"
            } | {"profile_observations": observations}
            assert inspected["snapshot"]["profile_observations"]["read_only"] is True
            assert inspected["snapshot"]["profile_observations"]["host_verified"] is False
            updated = await execute(inspected["snapshot"], "continue", "continue-b",
                                    {"Highlights2012": -20}, "b")
            assert updated["photo_id"] == branch["photo_id"]
            version = await execute(updated, "version", "version-b-empty", {}, "b")
            assert version["photo_id"] != updated["photo_id"]
            assert await client.call("result", path=path, request_id="version-b") == denied
        else:
            version = await execute(branch, "version", "version-b", {"Highlights2012": -20}, "b")
        assert version["copy_name"] == "PLNT|session-1|b|v000001|protected"
        blocked = await client.call("apply", path=path, request_id="blocked-legacy",
                                    expected_token=version["expected_token"],
                                    params={"Exposure2012": 2})
        assert not blocked["ok"] and blocked["code"] == "immutable_version"
        replay = await execute(version, "replay", "replay-b", {}, "b")
        assert replay["settings"] == version["settings"]
        assert replay["photo_id"] != version["photo_id"]
        selected = await client.call("work_snapshot", path=path, target=target_of(version))
        assert selected["ok"] and selected["snapshot"]["photo_id"] == version["photo_id"]
        assert selected["snapshot"]["settings"] == version["settings"]
        for result in replies:
            assert await client.call("result", path=path, request_id=result["request_id"]) == result
        observed = runtime.stop()
        assert observed["master"] == observed["initial_master"]
        assert observed["copies"] == 4 and observed["prepare_acks"] == (6 if raw else 5)
        assert len(observed["sets"]) == 3
        if raw:
            assert_policy_evidence(observed, "version-b")
            assert {s["photo_id"] for s in observed["sets"]} == {
                work["photo_id"], branch["photo_id"], version["photo_id"]}
        else:
            assert {s["photo_id"] for s in observed["sets"]} == {
                work["photo_id"], version["photo_id"]}
        assert [(s["photo_id"], s["key"], s["value"]) for s in observed["sets"]] == [
            (work["photo_id"], "Exposure2012", 1),
            ((branch if raw else version)["photo_id"], "Highlights2012", -20),
            (version["photo_id"], "copyName", version["copy_name"]),
        ]
        assert all(s["photo_id"] != master["photo_id"] for s in observed["sets"])
        committed = [json.loads(line) for p in (runtime.root / "bridge-logs").glob("*.jsonl")
                     for line in p.read_text().splitlines()
                     if json.loads(line)["action"] == "work_apply"
                     and json.loads(line)["status"] == "committed"]
        assert len(committed) == (6 if raw else 5)
        assert [entry["request_id"] for entry in committed] == [r["request_id"] for r in replies]
        assert len(list((runtime.root / "state/backups").iterdir())) == len(replies)
        recorded = [target for entry in committed for target in entry["evidence"]["write_targets"]]
        actual = [{"photo_id": s["photo_id"], "is_virtual_copy": True,
                   "operation": s.get("operation", "setValue"), "key": s["key"]}
                  for s in observed["sets"]]
        assert recorded == actual  # Actual mock SDK calls vs product JSONL, not a bare assertion.
        for entry in committed:
            assert entry["actual_target"]["is_virtual_copy"] is True
            assert entry["actual_target"]["copy_name"].startswith("PLNT|")
            assert entry["evidence"]["master"]["before"] == entry["evidence"]["master"]["after"]
        # Verify actual double SDK reads precede the final naming setter.
        seal = observed["sets"][-1]
        assert seal["operation"] == "setRawMetadata" and seal["key"] == "copyName"
        patch_seq = observed["sets"][-2]["seq"]
        reads = [r for r in observed["reads"] if r["photo_id"] == version["photo_id"]
                 and patch_seq < r["seq"] < seal["seq"]]
        assert len(reads) >= 2 and all(r["settings"] == version["settings"] for r in reads)
        assert any(reads[0]["seq"] < s["seq"] < reads[1]["seq"] and s["seconds"] == .05
                   for s in observed["sleeps"])
        claims = Counter(e["response"]["job"]["request_id"] for e in runtime.http.entries
                         if e["route"] == "/bridge/poll" and e["response"].get("job"))
        assert all(claims[r["request_id"]] == 1 for r in replies)
        if runtime.http.initial_lost_acks:
            attempts = [e for e in observed["http"] if e["route"] == "result"
                        and e["request"]["request_id"] == "start-empty"]
            assert len(attempts) == 2 and attempts[0]["body"] == attempts[1]["body"]


@pytest.mark.integration
@pytest.mark.anyio
@pytest.mark.parametrize("integration", [("NEF", 0, "reconnect")], indirect=True)
async def test_real_restart_continuation_fails_closed_then_replay_clones(integration):
    runtime = integration
    client, path = BridgeClient(runtime.settings), str(runtime.photo)
    with anyio.fail_after(runtime.remaining()):
        first = await connected(client, runtime)
        snapshot = (await client.call("snapshot", path=path))["snapshot"]
        started = await client.call("work_apply", path=path, request_id="work-start",
                                    expected_token=snapshot["expected_token"], params={},
                                    workflow=workflow())
        assert started["ok"], started
        previous = runtime.restart_worker()
        runtime.session_clock.advance(6)
        while (status := await client.call("status"))["instance_id"] == first["instance_id"]:
            assert runtime.process.poll() is None, runtime.output()
            await anyio.sleep(.02)
        assert status["connected"]
        fresh = await client.call("work_snapshot", path=path, target=target_of(started["snapshot"]))
        assert fresh["ok"], fresh
        denied = await client.call("work_apply", path=path, request_id="continue-lost",
                                   expected_token=fresh["snapshot"]["expected_token"],
                                   params={"Exposure2012": 1}, workflow=workflow("continue"))
        assert denied["code"] == "ownership_lost" and not denied["may_have_written"]
        replay = await client.call("work_apply", path=path, request_id="replay-new",
                                   expected_token=fresh["snapshot"]["expected_token"], params={},
                                   workflow=workflow("replay"))
        assert replay["ok"] and replay["snapshot"]["photo_id"] != started["snapshot"]["photo_id"]
        evidence = runtime.stop()
        assert evidence["sets"] == previous["sets"] == []
        assert evidence["copies"] == previous["copies"] == 1
        assert evidence["master"] == previous["master"]


async def configure_workflow_fixture(runtime, case):
    """Restart ONLY the mock catalog/SDK with a boundary case; product HTTP is real."""
    client = BridgeClient(runtime.settings)
    old = await connected(client, runtime)
    runtime.stop()
    runtime.worker_env["PALANTIR_INTEGRATION_WORKFLOW"] = case
    runtime.worker_env["PALANTIR_INTEGRATION_WORKFLOW_REQUEST_ID"] = "wire-boundary"
    runtime.start_worker()
    runtime.session_clock.advance(6)
    while True:
        status = await connected(client, runtime)
        if status["instance_id"] != old["instance_id"]:
            return client
        await anyio.sleep(.02)


@pytest.mark.integration
@pytest.mark.anyio
@pytest.mark.parametrize("integration", [("NEF", 0, "reconnect")], indirect=True)
@pytest.mark.parametrize("case", ["400k", "depth36", "master-bytes", "master-depth"])
@pytest.mark.parametrize("mode", ["work", "version", "replay"])
async def test_complete_envelope_rejects_before_any_selection_clone_or_setter(
        integration, case, mode):
    runtime = integration
    with anyio.fail_after(runtime.remaining()):
        client = await configure_workflow_fixture(runtime, case)
        path = str(runtime.photo)
        initial = await client.call("snapshot", path=path)
        assert initial["ok"], initial
        source = initial["snapshot"]
        # Confirm the legal source really traversed Lua -> POST decoder -> journal.
        wire = next(e for e in runtime.http.entries if e["route"] == "/bridge/result"
                    and e["request"]["request_id"] == initial["request_id"])
        assert wire["status"] == 200
        assert bridge.decode(bridge.encoded(wire["request"])) == wire["request"]
        if case == "400k":
            assert len(source["settings"]["Full"]) == 400000
        elif case.startswith("master-"):
            assert source["is_virtual_copy"] and "Full" not in source["settings"]
        result = await client.call("work_apply", path=path, request_id="budget-reject",
                                   expected_token=source["expected_token"], params={},
                                   workflow=workflow(mode))
        assert result["code"] == "result_invalid" and result["may_have_written"] is False, result
        claims = [e["response"]["job"] for e in runtime.http.entries
                  if e["route"] == "/bridge/poll" and e["response"].get("job")
                  and e["response"]["job"]["request_id"] == "budget-reject"]
        assert len(claims) == (1 if case.startswith("master-") else 0)
        if claims:
            ack = next(e for e in runtime.http.entries if e["route"] == "/bridge/result"
                       and e["request"]["request_id"] == "budget-reject")
            assert ack["status"] == 200 and ack["response"] == {"ok": True}
        evidence = runtime.stop()
        assert evidence["copies"] == evidence["prepare_acks"] == evidence["selections"] == 0
        assert evidence["sets"] == [] and evidence["module"] == "library"
        assert evidence["master"] == evidence["initial_master"]
        assert evidence["current"] == evidence["initial_current"]
        assert not list((runtime.root / "state/backups").iterdir())


def wire_depth(value):
    """Independent root=0 depth, including object keys and scalar leaves."""
    if isinstance(value, dict):
        return max((1 + max(wire_depth(k), wire_depth(v)) for k, v in value.items()), default=0)
    if isinstance(value, list):
        return max((1 + wire_depth(item) for item in value), default=0)
    return 0


@pytest.mark.integration
@pytest.mark.anyio
@pytest.mark.parametrize("integration", [("NEF", 0, "reconnect"), ("JPG", 0, "reconnect")],
                         indirect=True, ids=["raw-owned-continue", "jpeg-clone-write"])
@pytest.mark.parametrize("case", ["depth35", "grow-bounded", "grow-bytes", "grow-depth",
                                  "grow-master", "transport-depth", "transport-bytes"])
async def test_final_wire_boundary_and_sdk_growth_are_ackable_without_retry_loop(integration, case):
    runtime = integration
    with anyio.fail_after(runtime.remaining()):
        client = await configure_workflow_fixture(runtime, case)
        path = str(runtime.photo)
        initial = await client.call("snapshot", path=path)
        assert initial["ok"], initial
        master = source = initial["snapshot"]
        raw = runtime.photo.suffix == ".NEF"
        if raw:
            setup = await client.call("work_apply", path=path, request_id="wire-setup",
                                      expected_token=master["expected_token"], params={},
                                      workflow=workflow())
            assert setup["ok"] and setup["changed"] is setup["sdk_verified"] is True, setup
            assert setup["history_verified"] is setup["preview_verified"] is False
            assert setup["snapshot"]["settings"] == master["settings"]
            assert setup["snapshot"]["photo_id"] != master["photo_id"]
            assert setup["evidence"] == {"master": target_of(master) | {
                "before": master["settings"], "after": master["settings"]}, "write_targets": []}
            assert json.loads(Path(setup["backup_path"]).read_text()) == master
            assert await client.call("result", path=path, request_id="wire-setup") == setup
            source = setup["snapshot"]
        result = await client.call("work_apply", path=path, request_id="wire-boundary",
                                   expected_token=source["expected_token"],
                                   params={"Exposure2012": 1},
                                   workflow=workflow("continue" if raw else "work"))
        if case in {"depth35", "grow-bounded"}:
            assert result["ok"] and result["changed"], result
            if case == "depth35":
                assert result["evidence"]["master"]["after"] == source["settings"]
            else:
                assert len(result["snapshot"]["settings"]["Full"]) == 8192
        else:
            assert not result["ok"] and result["may_have_written"] is True, result
            expected = "master_changed" if case == "grow-master" else "result_invalid"
            assert result["code"] == expected
            assert "snapshot" not in result and "evidence" not in result
        assert await client.call("result", path=path, request_id="wire-boundary") == result
        # A genuinely claimed subsequent job proves pending was ACKed/released;
        # too-large source snapshots themselves safely downgrade in the transport.
        following = await client.call("snapshot", path=path)
        assert following["code"] == (
            "result_invalid" if case in {"grow-bytes", "grow-depth"} else "ok"), following
        assert await client.call("result", path=path,
                                 request_id=following["request_id"]) == following
        assert (await client.call("status"))["busy"] is False
        evidence = runtime.stop()
        attempts = [e for e in evidence["http"] if e["route"] == "result"
                    and e["request"]["request_id"] == "wire-boundary"]
        assert len(attempts) == 1 and attempts[0]["status"] == 200
        assert json.loads(attempts[0]["response"]) == {"ok": True}
        envelope = bridge.decode(attempts[0]["body"].encode())
        assert envelope["result"]["ok"] == result["ok"]
        if result["ok"]:
            assert envelope["result"] == {k: v for k, v in result.items()
                                         if k not in {"path", "request_id"}}
        else:
            assert envelope["result"] == {
                "ok": False, "code": expected, "may_have_written": True}
            # The bridge binds its durable backup to the minimal Lua error;
            # transport must not be expected to invent this server-owned field.
            assert result == envelope["result"] | {
                "path": path, "request_id": "wire-boundary",
                "backup_path": runtime.http.app.state.bridge.jobs["wire-boundary"]["backup_path"]}
        assert len(attempts[0]["body"].encode()) <= bridge.MAX_BODY
        assert wire_depth(envelope) <= bridge.WIRE_DEPTH
        if case == "depth35":
            assert wire_depth(envelope) == bridge.WIRE_DEPTH  # Exact legal wire boundary.
        if raw:
            assert evidence["copies"] == len(evidence["sets"]) == 1
            assert evidence["prepare_acks"] == 2
        else:
            assert evidence["copies"] == evidence["prepare_acks"] == len(evidence["sets"]) == 1
        assert evidence["format"] == ("NEF" if raw else "JPG")
        if case != "grow-master":
            assert evidence["master"] == evidence["initial_master"]
        else:
            assert evidence["master"] == evidence["initial_master"] | {
                "settings": master["settings"] | {"Full": "x" * 1100000}}
        expected_settings = source["settings"] | {"Exposure2012": 1}
        if case in {"grow-bounded", "grow-bytes"}:
            expected_settings["Full"] = "x" * (8192 if case == "grow-bounded" else 1100000)
        elif case == "grow-depth":
            nested = "leaf"
            for _ in range(37):
                nested = {"Full": nested}
            expected_settings["Full"] = nested
        assert evidence["current"]["settings"] == expected_settings
        assert evidence["current"]["editCount"] == source["editCount"] + 1
        setter = evidence["sets"][0]
        assert (setter["key"], setter["value"], setter["photo_id"]) == (
            "Exposure2012", 1, evidence["current"]["photo_id"])
        assert setter["photo_id"] != master["photo_id"]
        assert (setter["photo_id"] == source["photo_id"]) is raw
        jobs = [e["response"]["job"] for e in runtime.http.entries
                if e["route"] == "/bridge/poll" and e["response"].get("job")]
        expected_ids = [initial["request_id"], *(["wire-setup"] if raw else []),
                        "wire-boundary", following["request_id"]]
        assert [j["request_id"] for j in jobs] == expected_ids
        polls = [h for h in evidence["http"] if h["route"] == "poll"
                 and (json.loads(h["response"]).get("job") or {}).get("request_id")
                 == "wire-boundary"]
        assert len(polls) == 1
        low, high = polls[0]["seq"], attempts[0]["seq"]
        assert low < setter["seq"] < high
        for field, count in (("copy_events", 0 if raw else 1),
                             ("selection_events", 0 if raw else 2),
                             ("module_events", 0 if raw else 1)):
            assert len([e for e in evidence[field] if low < e["seq"] < high]) == count
        prepares = [h for h in evidence["http"] if h["route"] == "prepare"]
        assert [h["request"]["request_id"] for h in prepares] == (
            ["wire-setup", "wire-boundary"] if raw else ["wire-boundary"])
        assert all(h["status"] == 200 and json.loads(h["response"])["ok"] for h in prepares)
        assert len(list((runtime.root / "state/backups").iterdir())) == len(prepares)
        prepared = runtime.http.app.state.bridge.jobs["wire-boundary"]
        assert json.loads(Path(prepared["backup_path"]).read_text()) == source
        post_reads = [r for r in evidence["reads"] if setter["seq"] < r["seq"] < high
                      and r["photo_id"] == setter["photo_id"]]
        assert len(post_reads) >= 2
        assert all(r["settings"] == expected_settings for r in post_reads)
        following_posts = [h for h in evidence["http"] if h["route"] == "result"
                           and h["request"]["request_id"] == following["request_id"]]
        assert len(following_posts) == 1 and following_posts[0]["status"] == 200
        assert high < following_posts[0]["seq"]
        following_envelope = bridge.decode(following_posts[0]["body"].encode())
        assert following_envelope["result"]["code"] == following["code"]
        injected = evidence["workflow"]["events"]
        assert evidence["workflow"]["target_request_id"] == "wire-boundary"
        assert len(injected) == (0 if case == "depth35" else 1)
        for event in injected:
            assert event["request_id"] == "wire-boundary" and event["case"] == case
            assert setter["seq"] < event["seq"] < high
            assert event["phase"] == ("transport" if case.startswith("transport-") else "setter")
            if event["phase"] == "transport":
                assert event["sdk_verified"] is True and event["changed"] is True
                assert post_reads[-1]["seq"] < event["seq"]
        if raw:
            setup_posts = [h for h in evidence["http"] if h["route"] == "result"
                           and h["request"]["request_id"] == "wire-setup"]
            assert len(setup_posts) == 1 and setup_posts[0]["status"] == 200
            assert setup_posts[0]["seq"] < low
            assert not any(s["seq"] < low for s in evidence["sets"])
        if result["ok"]:
            assert result["sdk_verified"] is True
            assert result["history_verified"] is result["preview_verified"] is False
            assert result["snapshot"]["settings"] == expected_settings
            assert result["evidence"]["master"] == target_of(master) | {
                "before": master["settings"], "after": master["settings"]}
        logs = (runtime.root / "bridge-logs").glob("*.jsonl")
        statuses = [json.loads(line)["status"] for p in logs
                    for line in p.read_text().splitlines()
                    if json.loads(line)["request_id"] == "wire-boundary"]
        assert statuses == ["started", "prepared", "committed" if result["ok"] else "unknown"]


@pytest.mark.integration
@pytest.mark.anyio
@pytest.mark.parametrize("integration", [("NEF", 0)], indirect=True)
async def test_real_low_level_selection_gate_and_name_preflight_never_reach_sdk(integration):
    runtime = integration
    client, path = BridgeClient(runtime.settings), str(runtime.photo)
    with anyio.fail_after(runtime.remaining()):
        await connected(client, runtime)
        source = (await client.call("snapshot", path=path))["snapshot"]
        service = runtime.http.app.state.bridge
        original = service.settings
        for level, roots, code in ((Level.READ, original.allow_roots, "level_denied"),
                                   (Level.PATCH, (), "root_required"),
                                   (Level.FULL, (), "root_required")):
            service.settings = replace(original, level=level, allow_roots=roots)
            denied = await client.call("work_snapshot", path=path, target=target_of(source))
            assert denied == {"ok": False, "code": code, "may_have_written": False}
        service.settings = original
        for mode in ("work", "version", "replay"):
            for key in ("session_id", "candidate_id"):
                for name in ("unlocked", "protected", "readonly", "do-not-edit"):
                    denied = await client.call("work_apply", path=path, request_id="name-denied",
                                               expected_token=source["expected_token"], params={},
                                               workflow=workflow(mode, **{key: name}))
                    assert denied == {"ok": False, "code": "protected_photo",
                                      "may_have_written": False}
        evidence = runtime.stop()
        assert evidence["copies"] == evidence["prepare_acks"] == evidence["selections"] == 0
        assert evidence["sets"] == [] and evidence["module"] == "library"
        assert len(service.jobs) == 1  # Only the original observation was dispatched.
