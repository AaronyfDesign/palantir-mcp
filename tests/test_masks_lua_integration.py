"""Real MCP -> BridgeClient/TCP -> Bridge/BridgeCommands/NativeMasks -> mock SDK.

Only the SDK and its inference/settle clock are simulated. No Lightroom/UI, AGPL
code, real images, model, XMP or host catalog operations are used. SDK setter logs
are independent of product write-intent evidence; neither proves atomic/CAS
safety, real AI coverage, Adobe SDK compatibility, history or rendered previews.
"""

import copy
import json
import time
from collections import Counter
from dataclasses import replace
from hashlib import sha256
from itertools import pairwise
from pathlib import Path

import anyio
import pytest
from mcp.shared.memory import create_connected_server_and_client_session
from test_bridge_integration import assert_snapshot, connected
from test_bridge_integration import integration as integration_fixture
from test_masks_server import public_expected

from palantir_mcp import masks
from palantir_mcp.server import create_server
from palantir_mcp.settings import Level

integration = integration_fixture
pytestmark = [pytest.mark.integration, pytest.mark.anyio]
CASES = [pytest.param((suffix, 0, "reconnect"), id=suffix.lower()) for suffix in ("NEF", "JPG")]
GROUPS = "MaskGroupBasedCorrections"
LOCAL = (
    "LocalExposure2012", "LocalContrast2012", "LocalHighlights2012", "LocalShadows2012",
    "LocalWhites2012", "LocalBlacks2012", "LocalClarity2012", "LocalDehaze", "LocalTexture",
    "LocalSaturation", "LocalTemperature", "LocalTint", "LocalSharpness",
    "LocalLuminanceNoise", "LocalMoire", "LocalDefringe",
)
TYPES = {"subject", "sky", "background", "objects", "people", "landscape", "radial",
         "linear", "brush", "color", "luminance", "depth"}


def target(snapshot):
    return {key: snapshot[key] for key in ("catalog_id", "photo_id", "path")}


def globals_only(settings):
    return {key: value for key, value in settings.items() if key != GROUPS}


def claims(runtime):
    return [entry["response"]["job"] for entry in runtime.http.entries
            if entry["route"] == "/bridge/poll" and entry["response"].get("job")]


def journal(runtime):
    return [json.loads(line) for path in sorted((runtime.root / "bridge-logs").glob("*.jsonl"))
            for line in path.read_text().splitlines()]


def durable_jobs(runtime):
    return {path.name: path.read_bytes() for path in (runtime.root / "state/jobs").iterdir()}


async def configure(runtime, session, case):
    """Use existing worker_env/start_worker seam; never patch shared Runtime/product.

    The first worker is pristine: discard only its disposable mock checkpoint so
    the new SDK scenario owns its initial settings/module, not a previous catalog.
    The real bridge listener stays alive; its injected session clock permits takeover.
    """
    old = await connected(session, runtime)
    pristine = runtime.stop()
    assert pristine["sets"] == [] and pristine["copies"] == pristine["prepare_acks"] == 0
    assert pristine["master"] == pristine["initial_master"]
    assert not claims(runtime)
    (runtime.root / "catalog-state.json").unlink()
    runtime.worker_env["PALANTIR_INTEGRATION_MASK"] = case
    runtime.start_worker()
    runtime.session_clock.advance(6)
    while True:
        status = await connected(session, runtime)
        if status["instance_id"] != old["instance_id"]:
            break
        await anyio.sleep(.02)
    assert status["server_epoch"] == old["server_epoch"]
    tools = {tool.name: tool for tool in (await session.list_tools()).tools}
    assert tools["mask"].annotations.openWorldHint is False
    assert tools["mask"].annotations.idempotentHint is True
    assert set(tools["mask"].inputSchema["properties"]["action"]["enum"]) == {
        "inspect", "create", "update", "result", "guide", "xmp",
    }


async def mask(session, runtime, action, *, code="ok", **options):
    args = {"action": action, "path": str(runtime.photo), **options}
    offset = len(runtime.http.entries)
    result = await session.call_tool("mask", args)
    payload = result.structuredContent
    assert isinstance(payload, dict), result
    assert payload == json.loads(result.content[0].text)
    if result.isError is not (code != "ok"):
        observed = runtime.stop()
        pytest.fail(json.dumps({"result": payload, "sdk_sets": observed["sets"],
                                "inference": observed["mask"]["events"]}, ensure_ascii=False))
    assert payload["ok"] is (code == "ok") and payload["code"] == code, payload
    assert payload["path"] == args["path"]
    if "request_id" in args:
        assert payload["request_id"] == args["request_id"]
    expected = {k: v for k, v in args.items()
                if k not in {"action", "mask_type", "correction_id", "name"}}
    expected["action"] = {"inspect": "mask_snapshot", "create": "mask_create",
                          "update": "mask_update", "result": "result"}[action]
    if action in {"create", "update"}:
        expected["mask"] = ({"type": args["mask_type"]} if action == "create"
                            else {"correction_id": args["correction_id"]})
        if "name" in args:
            expected["mask"]["name"] = args["name"]
    wire = [e for e in runtime.http.entries[offset:] if e["route"] == "/bridge/call"]
    assert len(wire) == 1, wire  # One public call, no implicit retry/primitive shortcut.
    assert wire[0]["request"] == expected
    assert wire[0]["status"] == 200 and public_expected(wire[0]["response"]) == payload
    return payload


def capabilities(reply, api=True):
    value = reply["capabilities"]
    assert value["lr_version"] == "15.0 integration mock"
    assert value["host_verified"] is False and value["api_present"] is api
    assert set(value["types"]) == TYPES
    assert all(v["status"] == ("unprobed" if api else "unsupported") and v["reason"]
               for v in value["types"].values())


def initial_snapshot(reply, runtime):
    capabilities(reply)
    before = reply["snapshot"]
    assert_snapshot(before, runtime)
    assert before["settings"]["Null"] is None and before["settings"]["Empty"] == []
    assert reply["masks"] == [{"correction_id": "existing-1", "name": "Existing mask",
                               "geometry_ready": True, "params": {"LocalExposure2012": .1},
                               "components_status": "ok", "components": [{
                                   "what": "Mask/Image", "mask_id": "component-existing-1",
                                   "mask_digest": "digest-existing-1",
                                   "whole_image_area": [0, 0, 1, 1], "active": True,
                                   "error_reason": 0}]}]
    assert reply["masks"] == masks.summary(before["settings"])
    return before


def assert_safe(runtime, *, creates, attaches, prepares, copies):
    observed = runtime.stop()
    assert observed["mask"]["creates"] == creates
    assert observed["mask"]["attaches"] == attaches
    assert observed["mask"]["pending"] is False
    assert observed["mask"]["virtual_settle_time"] is True
    assert observed["copies"] == copies and observed["prepare_acks"] == prepares
    assert observed["module"] == "develop" and observed["initial_copies"] == []
    assert observed["master"] == observed["initial_master"]
    assert observed["reloads"] == []
    assert len(observed["sets"]) == creates + attaches
    copies_by_id = {p["photo_id"]: p for p in observed["work_copies"]}
    for entry in observed["sets"]:
        assert entry["photo_id"] != observed["master"]["photo_id"]
        assert copies_by_id[entry["photo_id"]]["is_virtual_copy"] is True
        assert entry["is_virtual_copy"] is True
        assert entry["operation"] in {"createNewMask", "applyDevelopSettings"}
        if entry["operation"] == "applyDevelopSettings":
            assert entry["key"] == GROUPS
            gates = [g for g in observed["mask"]["gates"]
                     if g["seq"] < entry["seq"] < g["exit_seq"]]
            assert len(gates) == 1 and gates[0]["ok"] is True
            assert gates[0]["photo_id"] == entry["photo_id"]
    for p in observed["work_copies"]:
        assert globals_only(p["settings"]) == globals_only(observed["master"]["settings"])
        assert p["settings"][GROUPS][0] == observed["master"]["settings"][GROUPS][0]
    assert all(count == 1 for count in Counter(j["request_id"] for j in claims(runtime)).values())
    assert len(list((runtime.root / "state/backups").iterdir())) == prepares
    return observed


def assert_trace(runtime, observed, reply, action, before=None, operations=(), attempts=1):
    rid = reply["request_id"]
    jobs = [j for j in claims(runtime) if j["request_id"] == rid]
    assert len(jobs) == 1 and jobs[0]["action"] == action
    polls = [h for h in observed["http"] if h["route"] == "poll"
             and (json.loads(h["response"]).get("job") or {}).get("request_id") == rid]
    assert len(polls) == 1 and json.loads(polls[0]["response"])["job"] == jobs[0]
    posts = [h for h in observed["http"] if h["route"] == "result"
             and h["request"]["request_id"] == rid]
    assert len(posts) == attempts
    assert len({p["body"] for p in posts}) == 1 and posts[-1]["status"] == 200
    assert public_expected(posts[0]["request"]["result"] | {
        "path": str(runtime.photo), "request_id": rid,
    }) == reply  # Only static MCP boundary enrichment; evidence remains real Lua JSON.
    durable = runtime.http.app.state.bridge.jobs[rid]
    assert durable["state"] == "done" and durable["response"] == posts[0]["request"]["result"]
    low, high = polls[0]["seq"], posts[0]["seq"]
    actual = [s for s in observed["sets"] if low < s["seq"] < high]
    assert [(s["operation"], s["key"]) for s in actual] == list(operations)
    rows = [row for row in journal(runtime) if row["request_id"] == rid]
    final = "committed" if reply["ok"] and action != "mask_snapshot" else (
        "observed" if reply["ok"] else "unknown" if reply["may_have_written"] else "failed")
    assert [r["status"] for r in rows] == ["started", *(["prepared"] if before else []), final]
    if before:
        prepared = [h for h in observed["http"] if h["route"] == "prepare"
                    and h["request"]["request_id"] == rid]
        assert len(prepared) == 1 and prepared[0]["status"] == 200
        assert low < prepared[0]["seq"] < (actual[0]["seq"] if actual else high)
        assert prepared[0]["request"]["before"] == before
        backup = Path(reply["backup_path"])
        name = sha256(rid.encode()).hexdigest() + ".json"
        assert backup == runtime.root / "state/backups" / name
        assert json.loads(backup.read_text()) == before
        assert backup.stat().st_mode & 0o777 == 0o600
        assert rows[-1]["backup_path"] == str(backup)
    else:
        assert not any(h["route"] == "prepare" and h["request"]["request_id"] == rid
                       for h in observed["http"])
    if reply["ok"] and action != "mask_snapshot":
        after = reply["snapshot"]
        assert reply["source"] == target(before)
        assert reply["changed"] is reply["sdk_verified"] is True
        assert reply["history_verified"] is reply["preview_verified"] is False
        assert reply["mask"]["panel_verified"] is reply["mask"]["coverage_verified"] is False
        assert reply["mask"]["adjustment"] == "verified" and reply["mask"]["geometry_ready"] is True
        assert after["expected_token"] != before["expected_token"]
        assert globals_only(after["settings"]) == globals_only(before["settings"])
        assert after["settings"][GROUPS][0] == before["settings"][GROUPS][0]
        assert len(after["settings"][GROUPS]) == 2
        expected_targets = [{k: s[k] for k in ("photo_id", "is_virtual_copy", "operation", "key")}
                            for s in actual]
        assert reply["evidence"]["write_targets"] == expected_targets
        assert all(s["photo_id"] == after["photo_id"] for s in actual)
        assert rows[-1]["actual_target"] == target(after) | {
            "is_virtual_copy": True, "copy_name": after["copy_name"]}
        assert rows[-1]["evidence"] == reply["evidence"]
        master = observed["master"]
        assert reply["evidence"]["master"] == {
            "catalog_id": before["catalog_id"], "photo_id": master["photo_id"],
            "path": master["path"],
            "before": master["settings"], "after": master["settings"],
        }
        # At least two actual post-write target getters agree across a settle yield;
        # finalization deliberately adds more reads after the consecutive pair.
        last_write = actual[-1]["seq"] if actual else low
        reads = [r for r in observed["reads"] if last_write < r["seq"] < high
                 and r["photo_id"] == after["photo_id"]]
        matching = [r for r in reads if r["settings"] == after["settings"]
                    and r["editCount"] == after["editCount"]
                    and r["lastEditTime"] == after["lastEditTime"]]
        assert len(matching) >= 2
        assert any(a["seq"] < s["seq"] < b["seq"] and s["seconds"] == .05
                   for a, b in pairwise(matching) for s in observed["sleeps"])
    return actual, posts


def assert_inference(observed, created):
    events = observed["mask"]["events"]
    assert [e["stage"] for e in events] == [1, 2, 3]
    create, attach = observed["sets"][:2]
    assert create["operation"] == "createNewMask" and create["argument_count"] == 2
    assert create["kind"] == "aiSelection" and create["subtype"] == "subject"
    assert create["seq"] < events[0]["seq"] < events[-1]["seq"] < attach["seq"]
    assert .29 <= events[-1]["time"] - create["time"] < .5
    assert all(e["photo_id"] == created["snapshot"]["photo_id"] for e in events)
    assert [e["editCount"] for e in events] == [8, 9, 10]
    assert all(a["lastEditTime"] < b["lastEditTime"] for a, b in pairwise(events))
    assert "MaskDigest" not in events[0]["settings"][GROUPS][-1]["CorrectionMasks"][0]
    component = events[-1]["settings"][GROUPS][-1]["CorrectionMasks"][0]
    assert component["MaskDigest"] == "inference-complete"
    # Prove a revision changed *inside* a yielding getter, not only between polls.
    races = []
    for pause in observed["mask"]["yields"]:
        read = next(r for r in observed["reads"] if r["seq"] > pause["seq"]
                    and r["photo_id"] == pause["photo_id"])
        if read["editCount"] != pause["editCount"]:
            revisions = [r for r in observed["mask"]["revisions"]
                         if r["photo_id"] == pause["photo_id"] and r["key"] == "editCount"]
            before = [r for r in revisions if r["seq"] < pause["seq"]][-1]
            after = next(r for r in revisions if r["seq"] > read["seq"])
            assert before["value"] < after["value"]
            races.append(pause)
    assert races, "AI revision activity must exercise transient sampling, not instant geometry"


@pytest.mark.parametrize("integration", CASES, indirect=True)
async def test_create_update_replay_and_same_value_keep_native_state(integration):
    runtime = integration
    with anyio.fail_after(runtime.remaining()):
        async with create_connected_server_and_client_session(runtime.mcp) as session:
            await configure(runtime, session, "delayed")
            inspected = await mask(session, runtime, "inspect")
            before = initial_snapshot(inspected, runtime)
            params = {key: (i - 8) * .0125 for i, key in enumerate(LOCAL)}
            params["LocalExposure2012"] = .375
            create_args = {"request_id": "create", "expected_token": before["expected_token"],
                           "mask_type": "subject", "name": "人物主体", "params": params}
            created = await mask(session, runtime, "create", **create_args)
            after = created["snapshot"]
            assert after["photo_id"] != before["photo_id"] and after["is_virtual_copy"] is True
            assert after["copy_name"] == "Palantir Work create"
            assert_snapshot(after, runtime, initial=False)
            assert after["editCount"] == 11 and after["lastEditTime"] > before["lastEditTime"]
            assert created["mask"]["creation"] == "verified"
            group = after["settings"][GROUPS][-1]
            assert group["CorrectionSyncID"] == created["mask"]["correction_id"] == "inference-1"
            assert group["CorrectionName"] == "人物主体"
            assert {key: group[key] for key in LOCAL} == params  # Native units, no UI scaling.
            assert group["Unknown"] == before["settings"][GROUPS][0]["Unknown"]
            update_args = {"request_id": "update", "expected_token": after["expected_token"],
                           "correction_id": created["mask"]["correction_id"], "name": "主体细节",
                           "params": {"LocalTexture": .125, "LocalExposure2012": .625}}
            updated = await mask(session, runtime, "update", **update_args)
            expected = copy.deepcopy(after["settings"])
            expected[GROUPS][-1].update(update_args["params"], CorrectionName="主体细节")
            assert updated["snapshot"]["settings"] == expected
            assert updated["snapshot"]["photo_id"] == after["photo_id"]
            assert updated["snapshot"]["editCount"] == after["editCount"] + 1
            assert updated["mask"]["creation"] == "not_requested"
            assert updated["mask"]["correction_id"] == created["mask"]["correction_id"]
            noop_args = update_args | {"request_id": "same-value",
                                      "expected_token": updated["snapshot"]["expected_token"]}
            noop = await mask(session, runtime, "update", **noop_args)
            assert noop["snapshot"]["settings"] == expected
            assert noop["evidence"]["write_targets"] == []
            assert noop["snapshot"]["editCount"] == updated["snapshot"]["editCount"]
            # Real Lua summary after Local create/update, not a fabricated projection.
            observed_summary = await mask(session, runtime, "inspect")
            assert observed_summary["masks"] == masks.summary(expected)
            row = next(row for row in observed_summary["masks"]
                       if row["correction_id"] == created["mask"]["correction_id"])
            assert row["components_status"] == "ok"
            assert row["components"][0]["mask_digest"] == "inference-complete"
            assert "UnknownMask" not in json.dumps(row)
            replies = [inspected, created, updated, noop, observed_summary]
            disk = durable_jobs(runtime)
            for action, args, reply in (
                ("create", create_args, created), ("update", update_args, updated),
                ("update", noop_args, noop),
            ):
                assert await mask(session, runtime, action, **args) == reply
                fetched = await mask(session, runtime, "result", request_id=reply["request_id"])
                assert fetched == reply
            assert durable_jobs(runtime) == disk
        observed = assert_safe(runtime, creates=1, attaches=2, prepares=3, copies=1)
        assert observed["current"]["settings"] == expected
        assert len(observed["mask"]["gates"]) == 3
        assert_inference(observed, created)
        assert_trace(runtime, observed, inspected, "mask_snapshot")
        assert_trace(runtime, observed, created, "mask_create", before,
                     (("createNewMask", "subject"), ("applyDevelopSettings", GROUPS)))
        assert_trace(runtime, observed, updated, "mask_update", after,
                     (("applyDevelopSettings", GROUPS),))
        assert_trace(runtime, observed, noop, "mask_update", updated["snapshot"])
        assert_trace(runtime, observed, observed_summary, "mask_snapshot")
        assert len(claims(runtime)) == 5
        # A fresh READ-level MCP instance retrieves durable results over real TCP
        # after Lua has stopped, without synthesizing new jobs or SDK reads.
        readonly = create_server(replace(runtime.settings, level=Level.READ,
                                         log_dir=runtime.root / "readonly-mcp-logs"))
        async with create_connected_server_and_client_session(readonly) as session:
            for reply in replies:
                fetched = await mask(session, runtime, "result", request_id=reply["request_id"])
                assert fetched == reply
        assert durable_jobs(runtime) == disk and len(claims(runtime)) == 5


@pytest.mark.parametrize("integration", CASES, indirect=True)
@pytest.mark.parametrize("case", ["missing-create", "missing-attach", "missing-read"])
async def test_missing_sdk_reports_unsupported_without_any_mutation(integration, case):
    runtime = integration
    with anyio.fail_after(runtime.remaining()):
        async with create_connected_server_and_client_session(runtime.mcp) as session:
            await configure(runtime, session, case)
            inspected = await mask(session, runtime, "inspect",
                                   code="mask_unsupported" if case == "missing-read" else "ok")
            capabilities(inspected, api=case == "missing-attach")
            if case == "missing-read":
                rejected = inspected
            else:
                args = {"request_id": "unsupported",
                        "expected_token": inspected["snapshot"]["expected_token"],
                        "mask_type": "subject", "params": {"LocalExposure2012": .25}}
                rejected = await mask(session, runtime, "create", code="mask_unsupported", **args)
                repeated = await mask(session, runtime, "create", code="mask_unsupported", **args)
                assert repeated == rejected
                assert rejected["mask"]["phase"] == "preflight"
                assert rejected["mask"]["creation"] == "not_requested"
                assert rejected["mask"]["adjustment"] == "not_requested"
            assert rejected["may_have_written"] is False
            assert "backup_path" not in rejected and "snapshot" not in rejected
            assert await mask(session, runtime, "result", code="mask_unsupported",
                              request_id=rejected["request_id"]) == rejected
        observed = assert_safe(runtime, creates=0, attaches=0, prepares=0, copies=0)
        assert observed["selections"] == 0 and observed["mask"]["gates"] == []
        assert observed["mask"]["events"] == [] and observed["mask"]["yields"] == []
        assert_trace(runtime, observed, inspected, "mask_snapshot")
        if rejected is not inspected:
            assert_trace(runtime, observed, rejected, "mask_create")


@pytest.mark.parametrize("integration", CASES, indirect=True)
@pytest.mark.parametrize("case", ["geometry-pending", "readback-clamp"])
async def test_geometry_pending_and_readback_clamp_are_durable_failures(integration, case):
    runtime = integration
    code = "mask_geometry_pending" if case == "geometry-pending" else "mask_readback_mismatch"
    with anyio.fail_after(runtime.remaining()):
        async with create_connected_server_and_client_session(runtime.mcp) as session:
            await configure(runtime, session, case)
            inspected = await mask(session, runtime, "inspect")
            before = initial_snapshot(inspected, runtime)
            args = {"request_id": "failed-create", "expected_token": before["expected_token"],
                    "mask_type": "subject",
                    "params": {"LocalExposure2012": .375}}
            started = time.monotonic()
            rejected = await mask(session, runtime, "create", code=code, **args)
            elapsed = time.monotonic() - started
            assert rejected["may_have_written"] is True
            assert "snapshot" not in rejected and "sdk_verified" not in rejected
            capabilities(rejected)
            disk = durable_jobs(runtime)
            assert await mask(session, runtime, "create", code=code, **args) == rejected
            assert await mask(session, runtime, "result", code=code,
                              request_id=rejected["request_id"]) == rejected
            assert durable_jobs(runtime) == disk
        attach_count = 0 if case == "geometry-pending" else 1
        observed = assert_safe(runtime, creates=1, attaches=attach_count, prepares=1, copies=1)
        operations = [("createNewMask", args["mask_type"])]
        if attach_count:
            operations.append(("applyDevelopSettings", GROUPS))
        actual, posts = assert_trace(runtime, observed, rejected, "mask_create", before, operations)
        assert len(claims(runtime)) == 2
        assert rejected["mask"]["panel_verified"] is rejected["mask"]["coverage_verified"] is False
        if case == "geometry-pending":
            assert elapsed < 5, "15s geometry budget must use fixture time, not a real slow test"
            # Epoch-sized doubles accumulate a few microseconds over 300 * .05;
            # also assert the actual bounded sleeps instead of rounding the clock.
            assert posts[0]["time"] - actual[0]["time"] == pytest.approx(15, abs=1e-4)
            sleeps = [s for s in observed["sleeps"]
                      if actual[0]["seq"] < s["seq"] < posts[0]["seq"]]
            assert len(sleeps) == 300 and all(s["seconds"] == .05 for s in sleeps)
            assert actual[0]["kind"] == "aiSelection" and actual[0]["subtype"] == "subject"
            assert actual[0]["argument_count"] == 2
            assert observed["current"]["settings"] == before["settings"]
            assert observed["mask"]["events"] == [] and observed["mask"]["gates"] == []
            assert rejected["mask"]["creation"] == "requested"
            assert rejected["mask"]["adjustment"] == "not_requested"
            assert rejected["mask"]["geometry_ready"] is False
        else:
            assert actual[1]["value"][-1]["LocalExposure2012"] == .375
            assert actual[1]["applied"][-1]["LocalExposure2012"] == .2
            assert observed["current"]["settings"][GROUPS][-1]["LocalExposure2012"] == .2
            assert rejected["mask"]["phase"] == "readback"
            assert rejected["mask"]["creation"] == "verified"
            assert rejected["mask"]["adjustment"] == "requested"
            assert rejected["mask"]["geometry_ready"] is True


@pytest.mark.parametrize("integration", CASES, indirect=True)
async def test_clamped_creation_fresh_inspect_rejects_new_sky_before_claim(integration):
    runtime = integration
    service = runtime.http.app.state.bridge
    with anyio.fail_after(runtime.remaining()):
        async with create_connected_server_and_client_session(runtime.mcp) as session:
            await configure(runtime, session, "readback-clamp")
            inspected = await mask(session, runtime, "inspect")
            before = initial_snapshot(inspected, runtime)
            failed = await mask(
                session, runtime, "create", code="mask_readback_mismatch",
                request_id="clamped-subject", expected_token=before["expected_token"],
                mask_type="subject", params={"LocalExposure2012": .375},
            )
            assert failed["may_have_written"] is True and "snapshot" not in failed
            assert failed["mask"]["phase"] == "readback"
            assert failed["mask"]["creation"] == "verified"
            assert failed["mask"]["adjustment"] == "requested"
            failure_job = copy.deepcopy(service.jobs[failed["request_id"]])
            failure_disk = durable_jobs(runtime)
            failure_rows = [r for r in journal(runtime)
                            if r["request_id"] == failed["request_id"]]
            backup = Path(failed["backup_path"])
            backup_bytes = backup.read_bytes()
            assert json.loads(backup_bytes) == before
            # Query the failed operation, never replay it or change its request body.
            fetched = await mask(session, runtime, "result", code="mask_readback_mismatch",
                                 request_id=failed["request_id"])
            assert fetched == failed and service.active is None

            fresh = await mask(session, runtime, "inspect")
            snapshot = fresh["snapshot"]
            capabilities(fresh)
            assert snapshot["photo_id"] == "work-1" and snapshot["is_virtual_copy"] is True
            assert snapshot["copy_name"] == "Palantir Work clamped-subject"
            assert snapshot["expected_token"] != before["expected_token"]
            assert snapshot["editCount"] == before["editCount"] + 4
            assert globals_only(snapshot["settings"]) == globals_only(before["settings"])
            groups = snapshot["settings"][GROUPS]
            assert len(groups) == 2 and groups[0] == before["settings"][GROUPS][0]
            assert groups[-1]["CorrectionSyncID"] == failed["mask"]["correction_id"]
            assert groups[-1]["LocalExposure2012"] == .2  # The failed write really remains.
            assert any(row["correction_id"] == groups[-1]["CorrectionSyncID"]
                       and row["geometry_ready"] is True
                       and row["params"]["LocalExposure2012"] == .2 for row in fresh["masks"])
            # A legal observation/token must not fabricate a successful creation ledger.
            assert service.creation(snapshot) is None and service.mask_owned(snapshot) is False
            claimed_before = copy.deepcopy(claims(runtime))
            disk_before = durable_jobs(runtime)
            assert service.active is None

            new_args = {"action": "create", "path": str(runtime.photo),
                        "request_id": "new-sky-after-clamp",
                        "expected_token": snapshot["expected_token"], "mask_type": "sky",
                        "params": {"LocalExposure2012": .2}}
            assert new_args["request_id"] != failed["request_id"]
            offset = len(runtime.http.entries)
            result = await session.call_tool("mask", new_args)
            denied = result.structuredContent
            assert result.isError is True and denied == json.loads(result.content[0].text)
            expected_error = {"ok": False, "code": "ownership_lost", "may_have_written": False}
            assert denied == public_expected(expected_error | {
                "path": new_args["path"], "request_id": new_args["request_id"],
            })
            # Unlike worker errors (HTTP 200), this is an unbound preclaim HTTP 409.
            wire = [e for e in runtime.http.entries[offset:] if e["route"] == "/bridge/call"]
            assert len(wire) == 1 and wire[0]["status"] == 409
            assert wire[0]["response"] == expected_error
            assert wire[0]["request"] == {
                "action": "mask_create", "path": new_args["path"],
                "request_id": new_args["request_id"], "expected_token": snapshot["expected_token"],
                "mask": {"type": "sky"}, "params": {"LocalExposure2012": .2},
            }
            assert claims(runtime) == claimed_before and durable_jobs(runtime) == disk_before
            assert new_args["request_id"] not in service.jobs and service.active is None
            assert not any(r["request_id"] == new_args["request_id"] for r in journal(runtime))

            # Exercise a subsequent real Lua job, not merely an in-memory active flag:
            # the original bug stranded result/409 retries and made this slot busy.
            following = await mask(session, runtime, "inspect")
            assert following["snapshot"] == snapshot | {
                "expected_token": following["snapshot"]["expected_token"],
            }
            assert following["snapshot"]["expected_token"] != snapshot["expected_token"]
            assert following["masks"] == fresh["masks"] and service.active is None
            fetched = await mask(session, runtime, "result", code="mask_readback_mismatch",
                                 request_id=failed["request_id"])
            assert fetched == failed
            assert service.jobs[failed["request_id"]] == failure_job
            final_disk = durable_jobs(runtime)
            assert all(final_disk[name] == data for name, data in failure_disk.items())
            assert backup.read_bytes() == backup_bytes
            assert [r for r in journal(runtime)
                    if r["request_id"] == failed["request_id"]] == failure_rows
            create_calls = [e["request"] for e in runtime.http.entries
                            if e["route"] == "/bridge/call"
                            and e["request"]["action"] == "mask_create"]
            assert [body["request_id"] for body in create_calls] == [
                failed["request_id"], new_args["request_id"],
            ]  # Exactly two distinct intentions; no implicit replay of the failure.

        observed = assert_safe(runtime, creates=1, attaches=1, prepares=1, copies=1)
        actual, _ = assert_trace(
            runtime, observed, failed, "mask_create", before,
            (("createNewMask", "subject"), ("applyDevelopSettings", GROUPS)),
        )
        assert actual[1]["value"][-1]["LocalExposure2012"] == .375
        assert actual[1]["applied"][-1]["LocalExposure2012"] == .2
        assert observed["current"]["photo_id"] == "work-1"
        assert observed["current"]["settings"] == snapshot["settings"]
        for reply in (inspected, fresh, following):
            assert_trace(runtime, observed, reply, "mask_snapshot")
        assert Counter(j["action"] for j in claims(runtime)) == {
            "mask_snapshot": 3, "mask_create": 1,
        }
        assert not any(h["request"].get("request_id") == new_args["request_id"]
                       for h in observed["http"])
        assert all(h["status"] == 200 for h in observed["http"] if h["route"] == "result")
        assert service.active is None


@pytest.mark.parametrize("integration", CASES, indirect=True)
async def test_lost_result_ack_never_recreates_or_reattaches(integration):
    runtime = integration
    with anyio.fail_after(runtime.remaining()):
        async with create_connected_server_and_client_session(runtime.mcp) as session:
            await configure(runtime, session, "delayed")
            inspected = await mask(session, runtime, "inspect")
            before = initial_snapshot(inspected, runtime)
            runtime.http.lost_acks = runtime.http.initial_lost_acks = 2
            args = {"request_id": "lost-mask-ack", "expected_token": before["expected_token"],
                    "mask_type": "subject", "params": {"LocalExposure2012": .375}}
            created = await mask(session, runtime, "create", **args)
            assert await mask(session, runtime, "create", **args) == created
            following = await mask(session, runtime, "inspect")
            while not runtime.http.ack_recovered.is_set():
                assert runtime.process.poll() is None, runtime.output()
                await anyio.sleep(.02)
            fetched = await mask(session, runtime, "result", request_id=created["request_id"])
            assert fetched == created
            assert following["snapshot"]["settings"] == created["snapshot"]["settings"]
        observed = assert_safe(runtime, creates=1, attaches=1, prepares=1, copies=1)
        assert_inference(observed, created)
        _, posts = assert_trace(runtime, observed, created, "mask_create", before,
                                (("createNewMask", "subject"), ("applyDevelopSettings", GROUPS)),
                                attempts=3)
        assert [p["status"] for p in posts] == [503, 503, 200]
        assert len(claims(runtime)) == 3
        heartbeats = [e for e in runtime.http.entries if e["route"] == "/bridge/poll"
                      and e["request"].get("ready") is False]
        assert heartbeats and all(e["response"]["job"] is False for e in heartbeats)
        assert any(e["queued_before_poll"] == following["request_id"] for e in heartbeats)