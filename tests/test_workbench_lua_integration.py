"""MCP workbench -> real BridgeClient/TCP -> product Lua -> simulated LR SDK.

This is NOT a Lightroom/Adobe SDK or GUI test. Only disposable dummy NEF/JPG files
and the existing SDK mock are used; no Lightroom, catalog, XMP, model or GUI host
operations are allowed by the shared integration fixture. Setter evidence below
cross-checks product JSONL intent against independent actual mock SDK call logs;
it is not an atomic zero-master-write guarantee or history/preview verification.
"""

import json
from collections import Counter
from dataclasses import replace
from pathlib import Path

import anyio
import pytest
from mcp.shared.memory import create_connected_server_and_client_session
from test_bridge_integration import (
    assert_policy_evidence,
    assert_policy_result,
    assert_snapshot,
    connected,
    develop,
)
from test_bridge_integration import integration as integration_fixture

from palantir_mcp.params import profile_observations
from palantir_mcp.server import create_server
from palantir_mcp.settings import Level

integration = integration_fixture
pytestmark = [pytest.mark.integration, pytest.mark.anyio]
CASES = [pytest.param((suffix, 0), id=suffix.lower()) for suffix in ("NEF", "JPG")]
SESSION = "lua-workbench"


def target(snapshot):
    return {key: snapshot[key] for key in ("catalog_id", "photo_id", "path")}


def records(directory):
    return [json.loads(line) for path in sorted(directory.glob("*.jsonl"))
            for line in path.read_text().splitlines()]


def claims(runtime):
    return [entry["response"]["job"] for entry in runtime.http.entries
            if entry["route"] == "/bridge/poll" and entry["response"].get("job")]


class Workbench:
    """Public MCP requests only; never seed/replace a worker result or Bridge state."""

    def __init__(self, runtime, session, mode):
        self.runtime, self.session, self.mode = runtime, session, mode
        self.replies, self.mutations, self.kinds, self.versions = {}, [], {}, {}
        self.calls, self.denials = [], []
        self.raw_episode = runtime.photo.suffix == ".NEF" and mode == "episode"

    async def boot(self):
        await connected(self.session, self.runtime)
        tools = {tool.name: tool for tool in (await self.session.list_tools()).tools}
        # F5 recovery and C local plans extend MCP only; no new SDK worker action.
        assert set(tools["workbench"].inputSchema["properties"]["action"]["enum"]) == {
            "start", "inspect", "edit", "version", "candidate", "replay", "diff", "get", "result",
            "resolve_inspect", "resolve", "archives", "archive_plan",
        }
        assert tools["workbench"].annotations.openWorldHint is False
        first = await develop(self.session, "snapshot", path=str(self.runtime.photo))
        assert first["ok"], first
        self.master = first["snapshot"]
        assert_snapshot(self.master, self.runtime)
        return self.master

    async def call(self, action, *, code="ok", **options):
        args = {"action": action, "path": str(self.runtime.photo)}
        if action != "result":
            args["session_id"] = SESSION
        if action in {"inspect", "edit", "version", "candidate", "replay"}:
            args["candidate_id"] = "main"
        args.update(options)
        offset = len(self.runtime.http.entries)
        result = await self.session.call_tool("workbench", args)
        payload = result.structuredContent
        assert isinstance(payload, dict), result
        assert payload == json.loads(result.content[0].text), result
        assert result.isError is (code != "ok"), payload
        assert payload["ok"] is (code == "ok") and payload["code"] == code, payload
        assert payload["path"] == str(self.runtime.photo), payload
        # No ASGITransport, fake worker or primitive shortcut: each MCP call causes
        # exactly one actual TCP /bridge/call carrying the high-level intent.
        wire = [e for e in self.runtime.http.entries[offset:] if e["route"] == "/bridge/call"]
        assert len(wire) == 1, wire
        assert wire[0]["request"] == {**args, "action": "workbench", "operation": action}
        if code in {"ok", "raw_vc_controller_write_blocked"}:
            assert wire[0]["response"] == payload
            assert wire[0]["status"] == 200
        else:
            # Pre-admission bridge errors are unbound. MCP adds only the caller's
            # path/operation ID; this is not a durable historical-result lookup.
            assert wire[0]["response"] == {
                "ok": False, "code": code, "may_have_written": False}
            assert payload == wire[0]["response"] | {
                "path": args["path"], "request_id": args["request_id"]}
        self.calls.append((args, payload))
        return payload

    async def change(self, action, source, rid, **options):
        if action == "start":
            options["mode"] = self.mode
        result = await self.call(action, request_id=rid,
                                 expected_token=source["expected_token"], **options)
        cid = options.get("candidate_id", "main")
        if action in {"start", "candidate", "replay"}:
            self.kinds[cid] = "working" if action == "replay" else self.mode
        version = self.versions.get(cid, -1) + 1
        immutable = self.kinds[cid] == "episode" or action == "version"
        assert result["workbench"] == {
            "session_id": SESSION, "candidate_id": cid, "version": version,
            "kind": self.kinds[cid], "immutable": immutable, "operation": action,
        }
        self.versions[cid] = version
        after = result["snapshot"]
        assert result["changed"] is result["sdk_verified"] is True
        assert result["history_verified"] is result["preview_verified"] is False
        assert result["source"] == target(source)
        assert after["is_virtual_copy"] is True
        assert after["photo_id"] != self.master["photo_id"]
        assert (after["photo_id"] == source["photo_id"]) is (
            action == "edit" and self.kinds[cid] == "working")
        name_version = version if immutable else 0
        assert after["copy_name"] == (
            f"PLNT|{SESSION}|{cid}|v{name_version:06d}|" + ("protected" if immutable else "work"))
        assert after["expected_token"] != source["expected_token"]
        assert_snapshot(after, self.runtime, initial=False)
        expected = dict(source["settings"])
        params = options.get("params", {})
        expected.update({"Temperature" if key == "Temp" else key: value
                         for key, value in params.items()})
        if "Temp" in params or "Tint" in params:
            expected["WhiteBalance"] = "Custom"
        # Full nested settings, not merely the 13 parameter projection or a hash.
        assert after["settings"] == expected
        backup = Path(result["backup_path"])
        assert backup.parent == self.runtime.root / "state/backups"
        assert json.loads(backup.read_text()) == source
        assert backup.stat().st_mode & 0o777 == 0o600
        self.replies[rid] = result
        self.mutations.append((result, source, params))
        return result

    async def reject_edit(self, source, rid, **options):
        """Explicit policy expectation, not a fallback that splits a failed edit."""
        overview = await self.call("get")
        versions = dict(self.versions)
        reply = await self.call(
            "edit", code="raw_vc_controller_write_blocked", request_id=rid,
            expected_token=source["snapshot"]["expected_token"], **options)
        args = self.calls[-1][0]
        assert_policy_result(self.runtime, reply, rid)
        assert await self.call("result", code=reply["code"], request_id=rid) == reply
        assert await self.call(**args, code=reply["code"]) == reply
        assert await self.call("get") == overview  # No version/head/session advancement.
        assert self.versions == versions
        self.replies[rid] = reply
        self.denials.append(rid)
        return await self.inspect(source)

    async def inspect(self, expected, *, version=None):
        options = {"candidate_id": expected["workbench"]["candidate_id"]}
        if version is not None:
            options["version"] = version
        result = await self.call("inspect", **options)
        assert result["workbench"] == expected["workbench"] | {"operation": "inspect"}
        before, after = expected["snapshot"], result["snapshot"]
        # Read-only inspect adds a checked projection; historical write receipts stay intact.
        observed = {**before, "profile_observations": profile_observations(before["settings"])}
        assert {k: v for k, v in after.items() if k != "expected_token"} == {
            k: v for k, v in observed.items() if k != "expected_token"}
        assert after["expected_token"] != before["expected_token"]
        self.replies[result["request_id"]] = result
        return result

    async def query_results(self):
        count = len(self.runtime.http.app.state.bridge.jobs)
        for rid, reply in self.replies.items():
            assert await self.call("result", code=reply["code"], request_id=rid) == reply
        assert len(self.runtime.http.app.state.bridge.jobs) == count

    async def diff(self, left, right):
        return await self.call(
            "diff", left_candidate_id=left["workbench"]["candidate_id"],
            left_version=left["workbench"]["version"],
            right_candidate_id=right["workbench"]["candidate_id"],
            right_version=right["workbench"]["version"],
        )

    def assert_evidence(self):
        runtime = self.runtime
        observed = runtime.stop()
        assert observed["master"] == observed["initial_master"]
        assert observed["master"] == {k: self.master[k] for k in observed["master"]}
        assert observed["initial_copies"] == []
        assert observed["reloads"] == []  # No sidecar/menu path is involved.
        for rid in self.denials:
            assert_policy_result(runtime, self.replies[rid], rid)
            assert_policy_evidence(observed, rid)
        assert observed["prepare_acks"] == len(self.mutations)
        copies = {p["photo_id"]: p for p in observed["work_copies"]}
        latest = {r["snapshot"]["photo_id"]: r["snapshot"] for r, _, _ in self.mutations}
        assert observed["copies"] == len(copies) == len(latest)
        assert copies.keys() == latest.keys()
        for pid, snapshot in latest.items():
            assert copies[pid] == {k: snapshot[k] for k in copies[pid]}
        assert all(s["photo_id"] in copies and s["photo_id"] != self.master["photo_id"]
                   for s in observed["sets"])

        journal = records(runtime.root / "bridge-logs")
        committed = [r for r in journal if r["action"] == "work_apply"
                     and r["status"] == "committed"]
        assert [r["request_id"] for r in committed] == [
            r["request_id"] for r, _, _ in self.mutations]
        assert len(list((runtime.root / "state/backups").iterdir())) == len(self.mutations)
        counts = Counter(job["request_id"] for job in claims(runtime))
        assert all(count == 1 for count in counts.values())
        expected_all = []
        for entry, (reply, before, params) in zip(committed, self.mutations, strict=True):
            rid, after = reply["request_id"], reply["snapshot"]
            assert counts[rid] == 1
            assert [r["status"] for r in journal if r["request_id"] == rid] == [
                "started", "prepared", "committed"]
            assert entry["actual_target"] == target(after) | {
                "is_virtual_copy": True, "copy_name": after["copy_name"]}
            assert entry["evidence"] == reply["evidence"]
            assert entry["evidence"]["master"] == target(self.master) | {
                "before": self.master["settings"], "after": self.master["settings"]}
            assert entry["params"] == {"before": before["params"], "after": params}
            assert entry["backup_path"] == reply["backup_path"]

            polls = [h for h in observed["http"] if h["route"] == "poll"
                     and (json.loads(h["response"]).get("job") or {}).get("request_id") == rid]
            assert len(polls) == 1
            posted = next(h for h in observed["http"] if h["route"] == "result"
                          and h["request"]["request_id"] == rid)
            low, high = polls[0]["seq"], posted["seq"]
            job = json.loads(polls[0]["response"])["job"]
            assert job["action"] == "work_apply" and job["params"] == params
            assert job["workflow"] == entry["workflow"]
            assert "intent" not in job
            assert len([h for h in observed["http"] if h["route"] == "prepare"
                        and h["request"]["request_id"] == rid and low < h["seq"] < high
                        and h["status"] == 200]) == 1
            actual = [s for s in observed["sets"] if low < s["seq"] < high]
            expected = []
            # Independent expectations for the keys exercised here, in SDK order.
            scalar_keys = ("Exposure2012", "Contrast2012", "Highlights2012", "Shadows2012",
                           "Whites2012", "Blacks2012", "Clarity2012", "Sharpness")
            for key in scalar_keys:
                if key in params and params[key] != before["settings"][key]:
                    expected.append((key, params[key], "setValue"))
            if "Temp" in params or "Tint" in params:
                expected.extend([
                    ("Temperature", params.get("Temp", before["settings"]["Temperature"]),
                     "setValue"),
                    ("Tint", params.get("Tint", before["settings"]["Tint"]), "setValue"),
                ])
            for key in ("Vibrance", "Saturation", "Texture"):
                if key in params and params[key] != before["settings"][key]:
                    expected.append((key, params[key], "setValue"))
            if reply["workbench"]["immutable"]:
                expected.append(("copyName", after["copy_name"], "setRawMetadata"))
            assert [(s["key"], s["value"], s.get("operation", "setValue"))
                    for s in actual] == expected
            assert all(s["photo_id"] == after["photo_id"] for s in actual)
            assert entry["evidence"]["write_targets"] == [
                {"photo_id": s["photo_id"],
                 "is_virtual_copy": copies[s["photo_id"]]["is_virtual_copy"],
                 "operation": s.get("operation", "setValue"), "key": s["key"]} for s in actual]
            expected_all.extend(actual)
            # Stable reads after all setters (including sealing) still span a settle
            # yield. F1 then adds two closing reads after the master.after evidence.
            last_write = actual[-1]["seq"] if actual else low
            reads = [r for r in observed["reads"] if last_write < r["seq"] < high
                     and r["photo_id"] == after["photo_id"]]
            assert len(reads) >= 4
            assert all(r["settings"] == after["settings"]
                       and r["editCount"] == after["editCount"]
                       and r["lastEditTime"] == after["lastEditTime"] for r in reads)
            master_reads = [r for r in observed["reads"] if low < r["seq"] < high
                            and r["photo_id"] == self.master["photo_id"]]
            assert len(master_reads) >= 2
            assert all(r["settings"] == self.master["settings"] for r in master_reads)
            settled = [r for r in reads if r["seq"] < master_reads[-2]["seq"]]
            closing = [r for r in reads if master_reads[-1]["seq"] < r["seq"]]
            assert len(settled) >= 2 and len(closing) == 2
            assert reads == settled + closing
            assert any(settled[-2]["seq"] < s["seq"] < settled[-1]["seq"] and s["seconds"] == .05
                       for s in observed["sleeps"])
        # No extra setter may hide outside a mutation's claimed/result interval.
        assert observed["sets"] == expected_all

        audit = [r for r in records(runtime.root / "mcp-logs")
                 if r.get("tool") == "workbench" and r["event"] == "tools/call"]
        assert len(audit) == 2 * len(self.calls)
        for index, (args, reply) in enumerate(self.calls):
            start, end = audit[index * 2:index * 2 + 2]
            assert start["status"] == "started"
            assert end["status"] == ("ok" if reply["ok"] else "error")
            assert start["request_id"] == end["request_id"]
            assert start["arguments"]["action"] == end["arguments"]["action"] == args["action"]
            if "request_id" in args:
                assert start["arguments"]["operation_id"] == args["request_id"]
            assert "expected_token" not in start["arguments"]
        return observed


@pytest.mark.parametrize("integration", [("NEF", 0)], indirect=True)
@pytest.mark.parametrize("params", [
    {"Temp": 6000},
    {"Tint": 15},
    {"Exposure2012": .75, "Contrast2012": 11, "Highlights2012": -20, "Shadows2012": 21,
     "Whites2012": 12, "Blacks2012": -13, "Clarity2012": 14, "Sharpness": 40,
     "Temp": 6000, "Tint": 15, "Vibrance": 16, "Saturation": -17, "Texture": 18},
], ids=["temp-pins-tint", "tint-pins-temperature", "all-13-parameters"])
async def test_owned_nef_all_parameters_and_white_balance_full_witnesses(integration, params):
    runtime = integration
    with anyio.fail_after(runtime.remaining()):
        async with create_connected_server_and_client_session(runtime.mcp) as session:
            work = Workbench(runtime, session, "working")
            master = await work.boot()
            first = await work.change("start", master, "empty-start")
            assert first["evidence"]["write_targets"] == []
            edited = await work.change("edit", first["snapshot"], "owned-edit", params=params)
            assert edited["snapshot"]["photo_id"] == first["snapshot"]["photo_id"]
            assert edited["snapshot"]["settings"]["WhiteBalance"] == "Custom"
            assert edited["snapshot"]["settings"]["Temperature"] == params.get("Temp", 5500)
            assert edited["snapshot"]["settings"]["Tint"] == params.get("Tint", 10)
            await work.query_results()
        observed = work.assert_evidence()
        assert observed["format"] == "NEF"
        assert observed["copies"] == 1 and observed["prepare_acks"] == 2
        assert len(observed["sets"]) == (13 if len(params) == 13 else 2)
        assert edited["snapshot"]["editCount"] == master["editCount"] + len(observed["sets"])


@pytest.mark.parametrize("integration", CASES, indirect=True)
async def test_archive_plan_from_product_lua_history_never_reaches_worker(integration):
    runtime = integration
    with anyio.fail_after(runtime.remaining()):
        async with create_connected_server_and_client_session(runtime.mcp) as session:
            work = Workbench(runtime, session, "working")
            first = await work.change("start", await work.boot(), "start")
            params = {"Exposure2012": .75}
            if runtime.photo.suffix == ".NEF":
                params["Temp"] = 6000
            edited = await work.change("edit", first["snapshot"], "edited", params=params)
            before = {p.name: p.read_bytes() for p in (runtime.root / "state/jobs").iterdir()}
            claimed = len(claims(runtime))
            candidate = await work.call("archives", limit=10, offset=0, apply_request_id="edited")
            assert candidate["catalog_observed"] is False and candidate["total"] == 1
            record = candidate["archives"][0]
            assert record["target"] == target(edited["snapshot"])
            assert record["archive_request_id"] is record["recorded_at"] is None
            planned = await work.call("archive_plan", request_id="archive-local",
                                      apply_request_id="edited")
            archive = planned["archive"]
            assert archive["archive_request_id"] == "archive-local"
            assert archive["dispatch_state"] == "not_dispatched"
            assert archive["blockers"] == ["blocked_on_probe"]
            assert all(archive[k] is False for k in ("catalog_write_performed", "content_verified",
                                                    "creation_authorized", "ownership_granted"))
            inherited = record.keys() - {"archive_request_id", "recorded_at"}
            assert {k: archive[k] for k in inherited} == {k: record[k] for k in inherited}
            assert await work.call("archive_plan", request_id="archive-local",
                                   apply_request_id="edited") == planned
            assert await work.call("result", request_id="archive-local") == planned
            await work.query_results()
            assert len(claims(runtime)) == claimed
            after = {p.name: p.read_bytes() for p in (runtime.root / "state/jobs").iterdir()}
            assert len(after) == len(before) + 1
            assert all(after[name] == data for name, data in before.items())
            local = [row for row in records(runtime.root / "bridge-logs")
                     if row["request_id"] == "archive-local"]
            assert len(local) == 1 and local[0]["status"] == "archive_prepared"
            assert local[0]["archive"] == archive
        runtime.stop()
        readonly = create_server(replace(runtime.settings, level=Level.READ,
                                         log_dir=runtime.root / "mcp-logs"))
        async with create_connected_server_and_client_session(readonly) as session:
            work.session = session
            queried = await work.call("archives", limit=1, offset=0,
                                      name=archive["name"], target=archive["target"])
            assert queried["archives"] == [archive] and queried["total"] == 1
            assert queried["catalog_observed"] is False
            assert await work.call("result", request_id="archive-local") == planned
        assert len(claims(runtime)) == claimed
        assert {p.name: p.read_bytes() for p in (runtime.root / "state/jobs").iterdir()} == after
        observed = work.assert_evidence()
        assert observed["copies"] == 1 and observed["prepare_acks"] == 2
        assert len(observed["sets"]) == (3 if runtime.photo.suffix == ".NEF" else 1)


@pytest.mark.parametrize("integration", [("NEF", 0)], indirect=True)
async def test_raw_episode_same_value_clone_remains_legal_after_policy_rejection(integration):
    runtime = integration
    with anyio.fail_after(runtime.remaining()):
        async with create_connected_server_and_client_session(runtime.mcp) as session:
            work = Workbench(runtime, session, "episode")
            first = await work.change("start", await work.boot(), "empty-start")
            selected = await work.reject_edit(first, "blocked-edit", params={"Exposure2012": 1})
            same = await work.change("edit", selected["snapshot"], "same-value-clone",
                                     params={"Exposure2012": 0})
            assert same["snapshot"]["settings"] == first["snapshot"]["settings"]
            assert same["workbench"]["version"] == 1
            await work.query_results()
        observed = work.assert_evidence()
        assert observed["copies"] == observed["prepare_acks"] == 2
        assert [s["key"] for s in observed["sets"]] == ["copyName", "copyName"]


@pytest.mark.parametrize("integration", CASES, indirect=True)
@pytest.mark.parametrize("mode", ["working", "episode"])
async def test_mcp_lua_multiround_versions_full_readback_and_results(integration, mode):
    runtime = integration
    with anyio.fail_after(runtime.remaining()):
        async with create_connected_server_and_client_session(runtime.mcp) as session:
            work = Workbench(runtime, session, mode)
            master = await work.boot()
            first = await work.change("start", master, "start")
            params = {"Exposure2012": .75}
            if runtime.photo.suffix == ".NEF":
                params["Temp"] = 6000
            if work.raw_episode:
                edited = await work.reject_edit(first, "edit-1", params=params)
                edited2 = await work.reject_edit(
                    edited, "edit-2", params={"Exposure2012": 1.25, "Highlights2012": -20})
            else:
                edited = await work.change("edit", first["snapshot"], "edit-1", params=params)
                edited2 = await work.change("edit", edited["snapshot"], "edit-2",
                                            params={"Exposure2012": 1.25, "Highlights2012": -20})
            ids = [r["snapshot"]["photo_id"] for r in (first, edited, edited2)]
            assert len(set(ids)) == (1 if mode == "working" or work.raw_episode else 3)
            assert [r["workbench"]["version"] for r in (first, edited, edited2)] == (
                [0, 0, 0] if work.raw_episode else [0, 1, 2])
            archive = await work.change("version", edited2["snapshot"], "version")
            await work.inspect(archive, version=1 if work.raw_episode else 3)
            head = await work.inspect(edited2 if mode == "working" else archive)
            assert head["snapshot"]["photo_id"] == (edited2 if mode == "working" else archive)[
                "snapshot"]["photo_id"]
            count = len(claims(runtime))
            overview = await work.call("get")
            candidate = overview["session"]["candidates"]["main"]
            assert overview["session"]["source"] == target(master)
            assert overview["session"]["status"] == "ready" and not overview["session"]["blocked"]
            assert candidate["head"]["version"] == (
                2 if mode == "working" else 1 if work.raw_episode else 3)
            assert [v["version"] for v in candidate["versions"]] == (
                [3] if mode == "working" else [0, 1] if work.raw_episode else [0, 1, 2, 3])
            assert (await work.diff(archive, archive))["differences"] == []
            await work.query_results()
            assert len(claims(runtime)) == count
        work.assert_evidence()


@pytest.mark.parametrize("integration", CASES, indirect=True)
@pytest.mark.parametrize("mode", ["working", "episode"])
async def test_mcp_lua_candidates_are_independent_sdk_copies(integration, mode):
    runtime = integration
    with anyio.fail_after(runtime.remaining()):
        async with create_connected_server_and_client_session(runtime.mcp) as session:
            work = Workbench(runtime, session, mode)
            first = await work.change("start", await work.boot(), "start")
            if work.raw_episode:
                edited = await work.reject_edit(first, "main-edit", params={"Exposure2012": .5})
            else:
                edited = await work.change("edit", first["snapshot"], "main-edit",
                                           params={"Exposure2012": .5})
            source = await work.change("version", edited["snapshot"], "main-version")
            source_version = 1 if work.raw_episode else 2
            a = await work.change("candidate", source["snapshot"], "candidate-a",
                                 candidate_id="a", source_candidate_id="main",
                                 source_version=source_version)
            if work.raw_episode:
                a_edit = await work.reject_edit(a, "a-edit", candidate_id="a",
                                                params={"Exposure2012": 1.5})
            else:
                a_edit = await work.change("edit", a["snapshot"], "a-edit", candidate_id="a",
                                           params={"Exposure2012": 1.5})
            # inspect must select the immutable source, not the current candidate.
            selected = await work.inspect(source, version=source_version)
            b = await work.change("candidate", selected["snapshot"], "candidate-b",
                                 candidate_id="b", source_candidate_id="main",
                                 source_version=source_version)
            assert b["snapshot"]["settings"] == source["snapshot"]["settings"]
            if work.raw_episode:
                b_edit = await work.reject_edit(b, "b-edit", candidate_id="b",
                                                params={"Highlights2012": -30})
            else:
                b_edit = await work.change("edit", b["snapshot"], "b-edit", candidate_id="b",
                                           params={"Highlights2012": -30})
            await work.inspect(a_edit)
            await work.inspect(source, version=source_version)
            await work.inspect(edited if mode == "working" else source)
            assert len({r["snapshot"]["photo_id"] for r in (source, a_edit, b_edit)}) == 3
            assert a_edit["snapshot"]["settings"]["Highlights2012"] == 0
            assert b_edit["snapshot"]["settings"]["Exposure2012"] == (0 if work.raw_episode else .5)
            overview = await work.call("get")
            assert set(overview["session"]["candidates"]) == {"main", "a", "b"}
            for cid, reply in (("a", a_edit), ("b", b_edit)):
                assert overview["session"]["candidates"][cid]["head"]["target"] == target(
                    reply["snapshot"])
            await work.query_results()
        observed = work.assert_evidence()
        assert observed["copies"] == (4 if mode == "working" or work.raw_episode else 7)


@pytest.mark.parametrize("integration", CASES, indirect=True)
@pytest.mark.parametrize("mode", ["working", "episode"])
async def test_mcp_lua_immutable_source_replay_nested_full_and_readonly_queries(integration, mode):
    runtime = integration
    with anyio.fail_after(runtime.remaining()):
        async with create_connected_server_and_client_session(runtime.mcp) as session:
            work = Workbench(runtime, session, mode)
            first = await work.change("start", await work.boot(), "start")
            source = await work.change("version", first["snapshot"], "source-version")
            source_read = await work.inspect(source, version=1)
            count = len(claims(runtime))
            if mode == "working":
                rejected = await work.call(
                    "edit", code="immutable_version", request_id="immutable-edit",
                    expected_token=source_read["snapshot"]["expected_token"],
                    params={"Exposure2012": 1},
                )
                assert rejected["may_have_written"] is False
                assert len(claims(runtime)) == count
            # JPG clone-on-edit remains covered; RAW refuses new-VC controller
            # writes while preserving the immutable source and its full settings.
            if mode == "episode":
                if work.raw_episode:
                    await work.reject_edit(source_read, "episode-edit", params={"Exposure2012": 1})
                else:
                    await work.change("edit", source_read["snapshot"], "episode-edit",
                                      params={"Exposure2012": 1})
                source_read = await work.inspect(source, version=1)
            replayed = await work.change(
                "replay", source_read["snapshot"], "replay", candidate_id="recovered",
                source_candidate_id="main", source_version=1,
            )
            assert replayed["workbench"]["kind"] == "working"
            assert replayed["snapshot"]["settings"] == source["snapshot"]["settings"]
            assert replayed["evidence"]["write_targets"] == []
            replay_edit = await work.change("edit", replayed["snapshot"], "replay-edit-1",
                                            candidate_id="recovered", params={"Exposure2012": 2})
            replay_edit2 = await work.change("edit", replay_edit["snapshot"], "replay-edit-2",
                                             candidate_id="recovered", params={"Exposure2012": 2.5})
            assert replay_edit2["snapshot"]["photo_id"] == replayed["snapshot"]["photo_id"]
            archive = await work.change("version", replay_edit2["snapshot"], "replay-version",
                                        candidate_id="recovered")
            await work.inspect(source, version=1)
            overview = await work.call("get")
            difference = await work.diff(source, archive)
            assert difference["differences"] == [{
                "path": "/Exposure2012", "left_exists": True, "right_exists": True,
                "left": 0, "right": 2.5,
            }]
            await work.query_results()
        observed = runtime.stop()
        # The sealed source's only setter was its original sealing operation;
        # subsequent replay/edits/inspections must never write it again.
        source_sets = [s for s in observed["sets"]
                       if s["photo_id"] == source["snapshot"]["photo_id"]]
        assert len(source_sets) == 1 and source_sets[0]["operation"] == "setRawMetadata"
        assert source_sets[0]["value"] == source["snapshot"]["copy_name"]
        durable = {p.name: p.read_bytes() for p in (runtime.root / "state/jobs").iterdir()}
        count = len(claims(runtime))
        readonly = create_server(replace(runtime.settings, level=Level.READ,
                                         log_dir=runtime.root / "mcp-logs"))
        # Recreate the MCP server and disconnect Lua. Reads still use the actual
        # TCP bridge and durable journal, with no SDK cache synthesized in Python.
        async with create_connected_server_and_client_session(readonly) as session:
            work.session = session
            tools = {t.name: t for t in (await session.list_tools()).tools}
            assert tools["workbench"].inputSchema["properties"]["action"]["enum"] == [
                "get", "diff", "result", "archives"]
            assert await work.call("get") == overview
            assert await work.diff(source, archive) == difference
            await work.query_results()
        assert len(claims(runtime)) == count
        assert {p.name: p.read_bytes() for p in (runtime.root / "state/jobs").iterdir()} == durable
        work.assert_evidence()


@pytest.mark.parametrize("integration", CASES, indirect=True)
@pytest.mark.parametrize("mode", ["working", "episode"])
async def test_mcp_lua_lost_edit_ack_same_id_never_reexecutes(integration, mode):
    runtime = integration
    with anyio.fail_after(runtime.remaining()):
        async with create_connected_server_and_client_session(runtime.mcp) as session:
            work = Workbench(runtime, session, mode)
            first = await work.change("start", await work.boot(), "start")
            edit_options = {}
            if work.raw_episode:
                selected = await work.reject_edit(first, "blocked-edit", params={"Exposure2012": 1})
                # A separately requested empty replay establishes a working branch;
                # this is not an automatic retry/split of the rejected episode edit.
                first = await work.change(
                    "replay", selected["snapshot"], "ack-replay", candidate_id="recovered",
                    source_candidate_id="main", source_version=0)
                edit_options["candidate_id"] = "recovered"
            # Arm the existing HTTP observer only after start, so the suppressed
            # committed ACK belongs to a real parameter setter, not an empty clone.
            runtime.http.lost_acks = runtime.http.initial_lost_acks = 2
            edited = await work.change("edit", first["snapshot"], "lost-edit",
                                       params={"Exposure2012": 1}, **edit_options)
            original_args = work.calls[-1][0]
            assert await work.call("result", request_id="lost-edit") == edited
            assert await work.call(**original_args) == edited
            # A subsequent real job must survive the worker's pending-result phase.
            following = await work.inspect(edited)
            while not runtime.http.ack_recovered.is_set():
                assert runtime.process.poll() is None, runtime.output()
                await anyio.sleep(.02)
            assert await work.call(**original_args) == edited
            await work.query_results()
        observed = work.assert_evidence()
        assert runtime.http.dropped_id == "lost-edit"
        attempts = [h for h in observed["http"] if h["route"] == "result"
                    and h["request"]["request_id"] == "lost-edit"]
        assert [h["status"] for h in attempts] == [503, 503, 200]
        assert len({h["body"] for h in attempts}) == 1
        assert sum(s["key"] == "Exposure2012" for s in observed["sets"]) == 1
        assert observed["copies"] == (1 if mode == "working" else 2)
        heartbeat = [e for e in runtime.http.entries if e["route"] == "/bridge/poll"
                     and e["request"].get("ready") is False]
        assert heartbeat
        assert all(e["status"] == 200 and e["response"]["job"] is False for e in heartbeat)
        assert any(e["queued_before_poll"] == following["request_id"] for e in heartbeat)
