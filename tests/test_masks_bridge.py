"""D6 bridge-only contracts: isolated ASGI, private journals and pure Lua schema.

No MCP server, Lightroom, GUI, real photo writes or external network is used.
"""

import asyncio
import copy
import inspect
import json
import shutil
import socket
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from test_bridge import (
    INSTANCE,
    LR,
    MCP,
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
from test_masks import REPOSITORY, arguments, baseline, capabilities, group, outcome
from test_workflow_bridge import commit as work_commit

from palantir_mcp import bridge, masks
from palantir_mcp.curves import CURVE_NAME, CURVE_NAMES
from palantir_mcp.params import current_params
from palantir_mcp.settings import Level

ACTIONS = ("mask_snapshot", "mask_create", "mask_update")
WRITES = ACTIONS[1:]


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("D6 bridge tests must not connect to Lightroom or external services")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)


async def observe(env, before=None):
    before = before or baseline(env)
    task, job = await claim(env, "mask_snapshot")
    result = {"ok": True, "code": "ok", "snapshot": before,
              "capabilities": capabilities(), "masks": masks.summary(before["settings"])}
    assert (await finish(env, job, result)).json() == {"ok": True}
    assert (await task).json() == result | {"path": env.path, "request_id": job["request_id"]}
    return before


async def owned(env):
    before = await observe(env)
    reply, _, _ = await work_commit(env, before)
    return await observe(env, reply["snapshot"])


async def setup_write(env, action="mask_create", rid="mask-1", **options):
    before = await owned(env) if action == "mask_update" else await observe(env)
    args = arguments(before, action, rid, **options)
    task, job = await claim(env, action, **args)
    return before, args, task, job


def failure(code="sdk_error", written=False):
    return {"ok": False, "code": code, "may_have_written": written}


def lua_summary(settings):
    script = """
        package.path = 'plugins/LRDevelopAgent.lrplugin/?.lua;' .. package.path
        local J, N = require 'Json', require 'NativeMasks'
        print(J.encode(N.summary(J.decode(io.read('*a')))))
    """
    completed = subprocess.run(
        ["/opt/homebrew/bin/luajit", "-e", script], cwd=REPOSITORY,
        input=json.dumps(settings, ensure_ascii=False, allow_nan=False), text=True,
        capture_output=True, check=True, timeout=10,
    )
    return json.loads(completed.stdout)


def component_projection_cases():
    base = group()["CorrectionMasks"][0]
    for field, values in {
        "What": ["Mask/Image", "Mask/Gradient", "界" * 42 + "ab", "x" * 129,
                 "", " ", "bad\n", None, False, []],
        "MaskID": ["界" * 85 + "x", "界" * 86, "a\\\"b", 1, {}, "bad\x85"],
        "MaskDigest": ["x" * 256, "x" * 257, False],
        "WholeImageArea": ["0,0,1,1", [0, 0, 1, 1], [0.1, -1.7976931348623157e308],
                           list(range(16)), list(range(17)), [], {}, {"private": "hidden"},
                           [False], [[1]], [None], ["1"], 1],
        "MaskActive": [True, False, 1, "true", None],
        "ErrorReason": [0, 2, -0.25, True, "0", None],
        "MaskSubType": ["subject", 0, 3.25, "界" * 42 + "ab", "x" * 129,
                        None, False, {}, []],
    }.items():
        for i, value in enumerate(values):
            yield pytest.param([base | {field: value}], id=f"{field}-{i}")
    for i, raw in enumerate([None, {}, [], {"1": base}, [False], [[]], [None],
                              [{}], [base, {"MaskID": None}], [base] * 32, [base] * 33]):
        yield pytest.param(raw, id=f"container-{i}")


@pytest.mark.parametrize("create", [False, True])
@pytest.mark.parametrize("read", [False, True])
@pytest.mark.parametrize("version", ["unknown", "1.0", "999.0"])
def test_v2_capabilities_match_real_lua_without_version_inference(create, read, version):
    script = """
        package.path = 'plugins/LRDevelopAgent.lrplugin/?.lua;' .. package.path
        local J, N = require 'Json', require 'NativeMasks'
        local input = J.decode(io.read('*a'))
        print(J.encode({capabilities=N.capabilities(input.version, input.create, input.read),
            unknown=N.capabilityBoundary()}))
    """
    completed = subprocess.run(
        ["/opt/homebrew/bin/luajit", "-e", script], cwd=REPOSITORY,
        input=json.dumps({"version": version, "create": create, "read": read}),
        text=True, capture_output=True, check=True, timeout=10,
    )
    native = json.loads(completed.stdout)
    caps = native["capabilities"]
    assert masks.validate_capabilities(caps) is caps
    assert caps["boundary_v2"] == masks.capability_boundary(create and read)
    assert native["unknown"] == masks.capability_boundary()


@pytest.mark.parametrize("raw", list(component_projection_cases()))
def test_component_projection_is_identical_in_real_lua_and_python(raw):
    settings = {masks.GROUPS: [group() | {"CorrectionMasks": raw}]}
    expected = masks.summary(settings)
    assert lua_summary(settings) == expected
    assert all(set(item) <= {"what", "mask_id", "mask_digest", "whole_image_area",
                             "active", "error_reason", "mask_subtype"}
               for item in expected[0]["components"])


def test_component_projection_privacy_missing_order_detachment_and_legacy_fields():
    original = group("z")
    original["CorrectionMasks"][0].update(MaskSubType="subject", Segmentation="SECRET" * 100000)
    original["CorrectionMasks"].append({"MaskID": "second", "MaskActive": False})
    absent = {"CorrectionSyncID": "a"}
    settings = {masks.GROUPS: [original, group("dup"), absent, group("dup")]}
    before = copy.deepcopy(settings)
    rows = masks.summary(settings)
    assert lua_summary(settings) == rows
    assert rows == [
        {"correction_id": "a", "name": "", "params": {}, "geometry_ready": False,
         "components": [], "components_status": "absent"},
        {"correction_id": "z", "name": "Existing", "params": {"LocalExposure2012": .1},
         "geometry_ready": False, "components_status": "ok", "components": [
             {"what": "Mask/Image", "mask_id": "component-z", "mask_digest": "digest-z",
              "whole_image_area": "0,0,1,1", "active": True, "error_reason": 0,
              "mask_subtype": "subject"}, {"mask_id": "second", "active": False}]},
    ]
    assert "SECRET" not in json.dumps(rows) and "UnknownMask" not in json.dumps(rows)
    rows[1]["components"][0]["mask_id"] = "detached"
    assert settings == before


@pytest.mark.parametrize("mode", ["count", "bytes", "empty"])
def test_component_projection_cumulative_budgets_are_not_per_group_only(mode):
    if mode == "count":
        groups = [{"CorrectionSyncID": f"{i:04}", "CorrectionMasks": [{}] * 32}
                  for i in range(9)]
        accepted = 8
    elif mode == "bytes":
        component = {"What": "\\" * 128, "MaskID": "界" * 85,
                     "MaskDigest": '"' * 256, "WholeImageArea": list(range(16)),
                     "MaskSubType": "x" * 128, "MaskActive": True, "ErrorReason": 2**53 - 1}
        groups = [{"CorrectionSyncID": f"{i:04}", "CorrectionMasks": [component] * 4}
                  for i in range(5)]
        cost = masks._evidence_cost(masks.summary({masks.GROUPS: groups[:1]})[0]["components"])
        accepted = 32768 // cost
        assert 0 < accepted < len(groups)
    else:
        groups = [{"CorrectionSyncID": f"{i:05}", "CorrectionMasks": []}
                  for i in range(16385)]
        accepted = 16384
    settings = {masks.GROUPS: list(reversed(groups))}
    rows = masks.summary(settings)
    assert lua_summary(settings) == rows
    assert [r["components_status"] for r in rows] == (
        ["ok"] * accepted + ["limited"] * (len(rows) - accepted))
    assert all(r["components"] == [] for r in rows[accepted:])
    projected = [r["components"] for r in rows[:accepted]]
    assert sum(masks._evidence_cost(v) for v in projected) <= 32768
    assert sum(len(bridge.encoded(v)) for v in projected) <= 32768
    assert sum(map(len, projected)) <= 256


@pytest.mark.parametrize("field,dest", [("ErrorReason", "error_reason"),
                                        ("MaskSubType", "mask_subtype"),
                                        ("WholeImageArea", "whole_image_area")])
@pytest.mark.parametrize("value", [0, -0.0, 0.1, -0.25, 5e-324, -5e-324,
                                   2**53 - 2, -(2**53 - 2),
                                   2**53 - 1, -(2**53 - 1),
                                   float(2**53 - 1), -float(2**53 - 1)])
def test_numeric_evidence_accepted_parity_below_budget(field, dest, value):
    projected = [value] if field == "WholeImageArea" else value
    components = [{dest: projected}]
    settings = {masks.GROUPS: [{"CorrectionSyncID": "numeric",
                               "CorrectionMasks": [{field: projected}]}]}
    before = copy.deepcopy(settings)
    assert len(bridge.encoded(components)) <= masks._evidence_cost(components) < 32768
    expected = [{"correction_id": "numeric", "name": "", "params": {},
                 "geometry_ready": False, "components_status": "ok",
                 "components": components}]
    assert masks.summary(settings) == lua_summary(settings) == expected
    assert settings == before
    assert masks._summary_matches(expected, settings)


@pytest.mark.parametrize("field,dest", [("ErrorReason", "error_reason"),
                                        ("MaskSubType", "mask_subtype"),
                                        ("WholeImageArea", "whole_image_area")])
@pytest.mark.parametrize("value", [2**53, -(2**53), 2**53 + 1, -(2**53 + 1),
                                   float(2**53), -float(2**53),
                                   1e100, -1e100, 10**300, -(10**308),
                                   1.7976931348623157e308, -1.7976931348623157e308])
def test_numeric_evidence_rejected_parity_below_budget(field, dest, value):
    projected = [value] if field == "WholeImageArea" else value
    # Two components, including a valid prefix, fit every budget before validation.
    proposed = [{"mask_id": "valid-first"}, {dest: projected}]
    settings = {masks.GROUPS: [{"CorrectionSyncID": "numeric", "CorrectionMasks": [
        {"MaskID": "valid-first"}, {field: projected}]}]}
    before = copy.deepcopy(settings)
    assert len(proposed) == 2 < 32 < 256
    assert len(bridge.encoded(proposed)) <= masks._evidence_cost(proposed) < 32768
    expected = [{"correction_id": "numeric", "name": "", "params": {},
                 "geometry_ready": False, "components_status": "invalid", "components": []}]
    assert masks.summary(settings) == lua_summary(settings) == expected
    assert settings == before
    assert masks._summary_matches(expected, settings)
    forged = [expected[0] | {"components_status": "ok", "components": proposed}]
    assert not masks._summary_matches(forged, settings)


@pytest.mark.anyio
@pytest.mark.parametrize("field,dest", [("ErrorReason", "error_reason"),
                                        ("MaskSubType", "mask_subtype"),
                                        ("WholeImageArea", "whole_image_area")])
@pytest.mark.parametrize("value,status", [(2**53 - 1, "ok"), (2**53 + 1, "invalid"),
                                          (1e100, "invalid")])
async def test_numeric_evidence_acks_parity_but_never_forged_rounded_values(
    tmp_path, field, dest, value, status,
):
    async with running(tmp_path) as env:
        before = baseline(env)
        component = {field: [value] if field == "WholeImageArea" else value}
        before["settings"][masks.GROUPS] = [{"CorrectionSyncID": "numeric",
                                             "CorrectionMasks": [component]}]
        rows = lua_summary(before["settings"])
        assert rows == masks.summary(before["settings"])
        assert rows[0]["components_status"] == status
        task, job = await claim(env, "mask_snapshot")
        result = {"ok": True, "code": "ok", "snapshot": before,
                  "capabilities": capabilities(), "masks": rows}
        if status == "invalid":
            rounded = float(value)
            proposed = [{dest: [rounded] if field == "WholeImageArea" else rounded}]
            assert masks._evidence_cost(proposed) < 32768
            bad = copy.deepcopy(result)
            bad["masks"][0].update(components_status="ok", components=proposed)
            assert (await finish(env, job, bad)).status_code == 409
            assert env.service.cache is None and env.service.active == job["request_id"]
        assert (await finish(env, job, result)).json() == {"ok": True}
        reply = (await task).json()
        assert reply["masks"] == rows and reply["snapshot"] == before
        assert env.service.active is None
        assert (await poll(env)).json()["job"] is False
    async with running(tmp_path) as env:
        assert (await call(env, "result", path=env.path,
                           request_id=job["request_id"])).json() == reply


@pytest.mark.parametrize("value", [2**53 - 1, -(2**53 - 1), 5e-324])
def test_projection_budget_still_limits_valid_numeric_arrays(value):
    raw = [{"WholeImageArea": [value] * 16}] * 32
    settings = {masks.GROUPS: [{"CorrectionSyncID": "large", "CorrectionMasks": raw}]}
    proposed = [{"whole_image_area": [value] * 16}] * 32
    assert masks._evidence_cost(proposed) > 32768
    row = masks.summary(settings)[0]
    assert row["components_status"] == "limited" and row["components"] == []
    assert lua_summary(settings) == [row]


@pytest.mark.parametrize("field", ["What", "MaskID", "MaskDigest", "WholeImageArea",
                                   "MaskSubType", "MaskActive", "ErrorReason"])
@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf"), "\ud800"])
def test_python_projection_never_copies_nonfinite_or_invalid_utf8(field, value):
    g = group()
    g["CorrectionMasks"][0][field] = value
    row = masks.summary({masks.GROUPS: [g]})[0]
    assert row["components_status"] == "invalid" and row["components"] == []


def test_invalid_or_limited_group_does_not_consume_later_projection_budget():
    large = {"WholeImageArea": [1] * 16}
    groups = [{"CorrectionSyncID": "a", "CorrectionMasks": [{"MaskID": None}]},
              {"CorrectionSyncID": "b", "CorrectionMasks": [large] * 6},
              {"CorrectionSyncID": "c", "CorrectionMasks": [large]},
              {"CorrectionSyncID": "d", "CorrectionMasks": [{"MaskID": "last"}]}]
    settings = {masks.GROUPS: list(reversed(groups))}
    rows = masks.summary(settings)
    assert lua_summary(settings) == rows
    assert [r["components_status"] for r in rows] == ["invalid", "ok", "limited", "ok"]
    assert rows[-1]["components"] == [{"mask_id": "last"}]


def test_invalid_tail_does_not_debit_any_partial_component_budget():
    groups = [{"CorrectionSyncID": "a-invalid", "CorrectionMasks":
               [{}] * 31 + [{"MaskID": None}]}]
    groups.extend({"CorrectionSyncID": f"b-{i}", "CorrectionMasks": [{}] * 32}
                  for i in range(8))
    settings = {masks.GROUPS: groups}
    rows = masks.summary(settings)
    assert lua_summary(settings) == rows
    assert rows[0]["components_status"] == "invalid" and rows[0]["components"] == []
    assert all(row["components_status"] == "ok" for row in rows[1:])
    assert sum(len(row["components"]) for row in rows) == 256


@pytest.mark.anyio
async def test_unmarked_sdk_component_array_yields_ackable_invalid_projection(tmp_path):
    script = """
        package.path = 'plugins/LRDevelopAgent.lrplugin/?.lua;' .. package.path
        local J, N = require 'Json', require 'NativeMasks'
        local settings = {MaskGroupBasedCorrections={{CorrectionSyncID='old',
            CorrectionMasks={{1}}}}}
        print(J.encode({settings=settings, masks=N.summary(settings)}))
    """
    native = json.loads(subprocess.run(
        ["/opt/homebrew/bin/luajit", "-e", script], cwd=REPOSITORY, text=True,
        capture_output=True, check=True, timeout=10,
    ).stdout)
    assert native["masks"] == masks.summary(native["settings"])
    assert native["masks"][0]["components_status"] == "invalid"
    async with running(tmp_path) as env:
        before = baseline(env)
        before["settings"][masks.GROUPS] = native["settings"][masks.GROUPS]
        task, job = await claim(env, "mask_snapshot")
        result = {"ok": True, "code": "ok", "snapshot": before,
                  "capabilities": capabilities(), "masks": native["masks"]}
        assert (await finish(env, job, result)).json() == {"ok": True}
        assert (await task).json()["masks"] == native["masks"]
        assert env.service.active is None
        assert (await poll(env)).json()["job"] is False


@pytest.mark.anyio
@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("v2", [False, True])
async def test_summary_extensions_ack_query_restart_and_legacy_compatibility(tmp_path, legacy, v2):
    async with running(tmp_path) as env:
        before = baseline(env)
        before["settings"][masks.GROUPS][0]["CorrectionMasks"][0]["MaskSubType"] = "subject"
        task, job = await claim(env, "mask_snapshot")
        rows = lua_summary(before["settings"])
        if legacy:
            rows = [{k: v for k, v in row.items() if not k.startswith("components")}
                    for row in rows]
        result = {"ok": True, "code": "ok", "snapshot": before,
                  "capabilities": capabilities(), "masks": rows}
        if v2:
            result["capabilities"]["boundary_v2"] = masks.capability_boundary(True)
        assert (await finish(env, job, result)).json() == {"ok": True}
        reply = (await task).json()
        assert reply["capabilities"] == result["capabilities"]
        assert ("boundary_v2" in reply["capabilities"]) is v2
        assert reply["masks"] == rows
        assert (await finish(env, job, result)).json() == {"ok": True}
    async with running(tmp_path) as env:
        assert (await call(env, "result", path=env.path,
                           request_id=job["request_id"])).json() == reply


@pytest.mark.anyio
@pytest.mark.parametrize("worker_error", [False, True])
@pytest.mark.parametrize("case", ["host", "supported", "extra", "handoff", "partial"])
async def test_v2_forgery_rejected_before_ack_cache_and_journal(tmp_path, worker_error, case):
    async with running(tmp_path) as env:
        before = baseline(env)
        task, job = await claim(env, "mask_snapshot")
        caps = capabilities() | {"boundary_v2": masks.capability_boundary(True)}
        result = (failure() if worker_error else {
            "ok": True, "code": "ok", "snapshot": before,
            "masks": masks.summary(before["settings"]),
        }) | {"capabilities": caps}
        bad = copy.deepcopy(result)
        boundary = bad["capabilities"]["boundary_v2"]
        if case == "host":
            boundary["host_verified"] = True
        elif case == "supported":
            boundary["types"]["sky"]["support_state"] = "supported"
        elif case == "extra":
            boundary["range"]["write_authorized"] = True
        elif case == "handoff":
            boundary["boolean_operations"]["Add"]["fallback_handoff"]["auto_execute"] = 0
        else:
            del boundary["local_params"]
        rejected = await finish(env, job, bad)
        assert rejected.status_code == 400 and rejected.json()["code"] == "invalid_request"
        assert env.service.cache is None and env.service.mask_capabilities is None
        assert env.service.jobs[job["request_id"]]["response"] is None
        assert (await finish(env, job, result)).json() == {"ok": True}
        reply = (await task).json()
    async with running(tmp_path) as env:
        assert (await call(env, "result", path=env.path,
                           request_id=job["request_id"])).json() == reply


@pytest.mark.anyio
@pytest.mark.parametrize("tamper", ["field", "extra", "status", "missing", "mixed", "number"])
async def test_forged_component_evidence_never_acks_or_changes_cache(tmp_path, tamper):
    async with running(tmp_path) as env:
        before = baseline(env)
        before["settings"][masks.GROUPS].append(group("second"))
        task, job = await claim(env, "mask_snapshot")
        result = {"ok": True, "code": "ok", "snapshot": before,
                  "capabilities": capabilities(), "masks": masks.summary(before["settings"])}
        bad = copy.deepcopy(result)
        row = bad["masks"][0]
        if tamper == "field":
            row["components"][0]["mask_id"] = "forged"
        elif tamper == "extra":
            row["components"][0]["Segmentation"] = "PRIVATE"
        elif tamper == "status":
            row["components_status"] = "limited"
        elif tamper == "missing":
            del row["components_status"]
        elif tamper == "mixed":
            del row["components_status"], row["components"]
        else:
            row["components"][0]["active"] = 1
        assert (await finish(env, job, bad)).status_code == 409
        assert env.service.cache is None and env.service.active == job["request_id"]
        assert (await finish(env, job, result)).json() == {"ok": True}
        assert (await task).json()["masks"] == result["masks"]


@pytest.mark.anyio
@pytest.mark.parametrize("action", ACTIONS)
@pytest.mark.parametrize("code", ["invalid_job", "duplicate_request"])
@pytest.mark.parametrize("written", [False, True])
async def test_lua_fingerprint_failure_is_ackable_and_idempotent(tmp_path, action, code, written):
    async with running(tmp_path) as env:
        if action == "mask_snapshot":
            task, job = await claim(env, action)
        else:
            _, _, task, job = await setup_write(env, action)
        result = failure(code, written)
        try:
            ack = await finish(env, job, result)
            assert ack.json() == {"ok": True}, ack.text
            reply = (await task).json()
            assert reply == result | {"path": env.path, "request_id": job["request_id"]}
            count = len(audit_records(tmp_path))
            assert (await finish(env, job, result)).json() == {"ok": True}
            assert len(audit_records(tmp_path)) == count
            assert (await finish(env, job, failure(code, not written))).status_code == 409
            assert env.service.active is None
            assert (await poll(env, ready=False)).json()["job"] is False
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    async with running(tmp_path) as env:
        assert (await call(env, "result", path=env.path,
                           request_id=job["request_id"])).json() == reply
        assert (await poll(env)).json()["job"] is False


@pytest.mark.anyio
@pytest.mark.parametrize("action,virtual", [("mask_update", False), ("mask_update", True),
                                           ("mask_create", True)])
async def test_mask_writes_require_owned_virtual_copy_not_a_convincing_name(
    tmp_path, action, virtual,
):
    async with running(tmp_path) as env:
        before = baseline(env, virtual=virtual)
        before["copy_name"] = "Palantir Work forged"
        await observe(env, before)
        cached = env.service.cache
        response = await call(env, action, **arguments(before, action))
        assert response.json() == failure("ownership_lost")
        assert env.service.cache is cached and env.service.active is None
        assert (await poll(env)).json()["job"] is False


@pytest.mark.anyio
@pytest.mark.parametrize("action", WRITES)
async def test_error_update_id_is_bound_to_requested_correction(tmp_path, action):
    async with running(tmp_path) as env:
        _, _, task, job = await setup_write(env, action)
        result = failure("mask_readback_mismatch", True) | {
            "mask": {"phase": "readback", "type": job["mask"].get("type", "existing"),
                     "creation": "verified" if action == "mask_create" else "not_requested",
                     "adjustment": "requested", "geometry_ready": True,
                     "panel_verified": False, "coverage_verified": False,
                     "correction_id": "different"}}
        try:
            ack = await finish(env, job, result)
            if action == "mask_update":
                assert ack.status_code == 409
                result["mask"]["correction_id"] = job["mask"]["correction_id"]
                assert (await finish(env, job, result)).json() == {"ok": True}
            else:
                assert ack.json() == {"ok": True}
            assert (await task).json()["mask"] == result["mask"]
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.anyio
@pytest.mark.parametrize("action", ACTIONS)
async def test_exact_native_lua_job_schema_and_snapshot_observations(tmp_path, action):
    lua = shutil.which("luajit")
    assert lua, "Pure NativeMasks contract needs luajit, never Lightroom"
    async with running(tmp_path) as env:
        if action == "mask_snapshot":
            before = baseline(env)
            task, job = await claim(env, action)
        else:
            before, _, task, job = await setup_write(env, action)
        try:
            expected = bridge.ENVELOPE | {"action", "path"}
            if action in WRITES:
                expected |= {"expected_token", "params", "mask"}
            assert set(job) == expected
            script = """
                package.path = 'plugins/LRDevelopAgent.lrplugin/?.lua;' .. package.path
                local J, N = require 'Json', require 'NativeMasks'
                local input = J.decode(io.read('*a'))
                local ok, code = N.validateJob(input.job)
                local extra = input.job; extra.target = {}
                local rejectsExtra = not N.validateJob(extra)
                print(J.encode({ok=ok, code=code, rejects_extra=rejectsExtra,
                    capabilities=N.capabilities('14.3 fixture', true, true),
                    masks=N.summary(input.settings)}))
            """
            completed = subprocess.run(
                [lua, "-e", script], cwd=REPOSITORY, input=json.dumps({
                    "job": job, "settings": before["settings"]}),
                text=True, capture_output=True, timeout=10, check=True,
            )
            native = json.loads(completed.stdout)
            assert native["ok"] is True and native["rejects_extra"] is True
            if action == "mask_snapshot":
                result = {"ok": True, "code": "ok", "snapshot": before,
                          "capabilities": native["capabilities"], "masks": native["masks"]}
            else:
                backup = (await prepare(env, job, before)).json()["backup_path"]
                result = outcome(job, before, backup)
            assert (await finish(env, job, result)).json() == {"ok": True}
            assert (await task).json()["snapshot"] == result["snapshot"]
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.anyio
@pytest.mark.parametrize("action", WRITES)
async def test_backup_ack_success_ack_loss_and_restart_are_durable(tmp_path, action):
    async with running(tmp_path) as env:
        before, args, task, job = await setup_write(env, action)
        assert (await finish(env, job, outcome(job, before, "/not-prepared"))).status_code == 409
        ack = await prepare(env, job, before)
        assert ack.status_code == 200 and set(ack.json()) == {"ok", "backup_path"}
        backup = Path(ack.json()["backup_path"])
        assert json.loads(backup.read_text()) == before
        assert stat.S_IMODE(backup.stat().st_mode) == 0o600
        count = len(audit_records(tmp_path))
        assert (await prepare(env, job, before)).json() == ack.json()
        assert len(audit_records(tmp_path)) == count
        changed = copy.deepcopy(before)
        changed["settings"]["FullSDK"]["curves"].append(5)
        assert (await prepare(env, job, changed)).json()["code"] == "stale_snapshot"
        result = outcome(job, before, str(backup))
        assert (await finish(env, job, result)).json() == {"ok": True}
        reply = (await task).json()
        count = len(audit_records(tmp_path))
        record = (env.service.store.jobs / filename(job["request_id"])).read_bytes()
        assert (await finish(env, job, result)).json() == {"ok": True}
        assert (await call(env, action, **args)).json() == reply
        assert len(audit_records(tmp_path)) == count
        assert (env.service.store.jobs / filename(job["request_id"])).read_bytes() == record
        assert (await finish(env, job, result | {"changed": False})).status_code == 409
        assert (await poll(env)).json()["job"] is False
        assert env.service.events == {} and Path(env.path).read_bytes() == b""
    async with running(tmp_path) as env:
        assert (await call(env, action, **args)).json() == reply
        assert (await call(env, "result", path=env.path,
                           request_id=job["request_id"])).json() == reply
        assert (await finish(env, job, result)).status_code == 409
        assert (await poll(env)).json()["job"] is False
    rows = [r for r in audit_records(tmp_path) if r["request_id"] == job["request_id"]]
    assert [r["status"] for r in rows] == ["started", "prepared", "committed"]
    assert rows[-1]["mask"] == result["mask"] and rows[-1]["evidence"] == result["evidence"]
    assert rows[0]["capabilities"] == capabilities()


async def wait_active(env):
    for _ in range(100):
        if env.service.active:
            return env.service.jobs[env.service.active]
        await asyncio.sleep(.001)
    pytest.fail("No queued bridge job")


@pytest.mark.anyio
@pytest.mark.parametrize("action", ACTIONS)
async def test_three_second_claim_only_wait_and_25_seconds_after_mask_claim(
    tmp_path, monkeypatch, action,
):
    timer = Clock()
    monkeypatch.setattr(bridge, "monotonic", timer)
    assert inspect.signature(bridge.create_app).parameters["wait_seconds"].default == 3
    assert bridge.MASK_CLAIM_WAIT == 25
    async with running(tmp_path, wait=3) as env:
        if action == "mask_snapshot":
            task, job = await claim(env, action)
        else:
            _, _, task, job = await setup_write(env, action)
        persisted = env.service.store.read(env.service.store.jobs / filename(job["request_id"]))[
            "job"]
        assert persisted["claimed"] is True and persisted["deadline"] == 103
        if action in WRITES:
            assert persisted["mask_deadline"] == 125
            timer.now = 124.999
            await asyncio.sleep(.06)
            assert not task.done()  # The original 3s deadline no longer ends this HTTP call.
            timer.now = 125
        else:
            assert "mask_deadline" not in persisted
            timer.now = 103
        response = (await asyncio.wait_for(task, 1)).json()
        assert response["code"] == "unknown_outcome"
        assert response["may_have_written"] is (action in WRITES)
        assert env.service.events == {}
        assert (await poll(env)).json()["job"] is False


@pytest.mark.anyio
@pytest.mark.parametrize("ready", [False, True])
async def test_unclaimed_mask_expires_at_three_seconds_without_extension(tmp_path, monkeypatch,
                                                                       ready):
    timer = Clock()
    monkeypatch.setattr(bridge, "monotonic", timer)
    async with running(tmp_path, wait=3) as env:
        before = await observe(env)
        args = arguments(before)
        task = asyncio.create_task(call(env, "mask_create", **args))
        job = await wait_active(env)
        assert job["deadline"] == 103 and "mask_deadline" not in job
        timer.now = 103
        assert (await poll(env, ready=ready)).json()["job"] is False
        reply = (await asyncio.wait_for(task, 1)).json()
        assert reply["code"] == "expired" and reply["may_have_written"] is False
        assert (await call(env, "mask_create", **args)).json() == reply
        assert env.service.active is None


@pytest.mark.anyio
@pytest.mark.parametrize("action", WRITES)
@pytest.mark.parametrize("prepared", [False, True])
async def test_long_ai_without_heartbeat_never_allows_new_instance_to_take_claim(
    tmp_path, action, prepared,
):
    clock = Clock()
    async with running(tmp_path, clock=clock) as env:
        before, args, task, job = await setup_write(env, action)
        if prepared:
            assert (await prepare(env, job, before)).json()["ok"]
        clock.now += 1000  # Both heartbeat lease and optimistic token are long expired.
        for ready in (False, True):
            response = await poll(env, "replacement", ready=ready)
            assert response.status_code == 409 and response.json()["code"] == "session_busy"
        assert env.service.instance == INSTANCE and env.service.active == job["request_id"]
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert (await call(env, action, **args)).json()["code"] == "unknown_outcome"
        assert (await poll(env, "replacement")).json()["code"] == "session_busy"
        assert (await poll(env)).json()["job"] is False
        assert (await prepare(env, job, before)).json()["code"] == "stale_token"
        result = failure("token_expired", True)
        assert (await finish(env, job, result)).json() == {"ok": True}
        assert env.service.active is None  # Only a bound terminal worker result releases it.
        clock.now += 6
        assert (await poll(env, "replacement")).json()["job"] is False


@pytest.mark.anyio
@pytest.mark.parametrize("stage", ["queued", "claimed", "prepared", "unknown"])
async def test_restart_unknown_has_no_replay_or_old_epoch_authorization(tmp_path, stage):
    async with running(tmp_path) as env:
        before = await observe(env)
        args = arguments(before)
        if stage == "queued":
            task = asyncio.create_task(call(env, "mask_create", **args))
            job = await wait_active(env)
        else:
            task, job = await claim(env, "mask_create", **args)
        if stage == "prepared":
            assert (await prepare(env, job, before)).json()["ok"]
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        stored = env.service.jobs[job["request_id"]]
        crashed = stored | {"state": "unknown" if stage == "unknown" else
                            "queued" if stage == "queued" else "claimed",
                            "response": stored["response"] if stage == "unknown" else None}
    # Simulate the last durable record at a crash, independent of clean lifespan teardown.
    store = bridge.Store(tmp_path / "state")
    try:
        store.save(crashed)
    finally:
        store.close()
    async with running(tmp_path) as env:
        reply = (await call(env, "mask_create", **args)).json()
        assert reply["code"] == "unknown_outcome"
        assert reply["may_have_written"] is (stage != "queued")
        assert (await poll(env)).json()["job"] is False
        assert (await prepare(env, job, before)).status_code == 409
        assert (await finish(env, job, failure("cancelled", True))).status_code == 409
        if stage != "queued":
            env.service.clock.now += 1000
            assert (await poll(env, "replacement")).json()["code"] == "session_busy"
            assert (await call(env, "mask_snapshot", path=env.path)).json()["code"] == "busy"
        if stage == "prepared":
            assert reply["backup_path"] == crashed["backup_path"]


@pytest.mark.anyio
@pytest.mark.parametrize("disconnect", ["request", "claim-response", "cancel"])
async def test_disconnect_after_claim_remains_unknown_and_late_result_never_reexecutes(
    tmp_path, monkeypatch, disconnect,
):
    async with running(tmp_path) as env:
        before = await observe(env)
        args = arguments(before)
        if disconnect == "claim-response":
            task = asyncio.create_task(call(env, "mask_create", **args))
            job = await wait_active(env)

            async def lost(*args):
                raise OSError("claim delivery lost")

            with monkeypatch.context() as patch:
                patch.setattr(bridge.JSONResponse, "__call__", lost)
                with pytest.raises(OSError, match="claim delivery lost"):
                    await poll(env)
            job = env.service.jobs[job["request_id"]]
        else:
            task, job = await claim(env, "mask_create", **args)
            if disconnect == "cancel":
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                async def disconnected(self):
                    return True
                monkeypatch.setattr(bridge.Request, "is_disconnected", disconnected)
        if disconnect != "cancel":
            assert (await asyncio.wait_for(task, 1)).json()["code"] == "unknown_outcome"
        unknown = (await call(env, "mask_create", **args)).json()
        assert unknown["code"] == "unknown_outcome" and unknown["may_have_written"] is True
        assert (await poll(env)).json()["job"] is False
        backup = (await prepare(env, job, before)).json()["backup_path"]
        result = outcome(job, before, backup)
        assert (await finish(env, job, result)).json() == {"ok": True}
        assert (await finish(env, job, result)).json() == {"ok": True}
        assert (await call(env, "mask_create", **args)).json()["snapshot"] == result["snapshot"]
        assert env.service.events == {}


@pytest.mark.anyio
@pytest.mark.parametrize("action", WRITES)
@pytest.mark.parametrize("change,code", [
    ({"params": {}}, "invalid_params"), ({"params": []}, "invalid_params"),
    ({"params": {"LocalTexture": True}}, "invalid_params"),
    ({"params": {"LocalTexture": "0.2"}}, "invalid_params"),
    ({"params": {"LocalTexture": .2, "Exposure2012": 1}}, "invalid_params"),
    ({"expected_token": " "}, "invalid_job"), ({"expected_token": "t\n"}, "invalid_job"),
    ({"expected_token": "界" * 342}, "invalid_job"),
    ({"expected_token": "forged"}, "stale_token"),
    ({"mask": {"type": "sky", "geometry": {}}}, "invalid_job"),
    ({"mask": {"type": "sky", "correction_id": "old"}}, "invalid_job"),
    ({"target": {}}, "invalid_request"), ({"level": "full"}, "invalid_request"),
])
async def test_invalid_input_never_consumes_token_or_dispatches(tmp_path, action, change, code):
    async with running(tmp_path) as env:
        before = await owned(env) if action == "mask_update" else await observe(env)
        cached, count = env.service.cache, len(env.service.jobs)
        reply = (await call(env, action, **(arguments(before, action) | change))).json()
        assert reply == failure(code)
        assert env.service.cache is cached and len(env.service.jobs) == count
        assert env.service.active is None and (await poll(env)).json()["job"] is False


@pytest.mark.anyio
@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity", "1e999", "true", "null"])
async def test_http_nonfinite_local_numbers_are_not_normalized(tmp_path, value):
    async with running(tmp_path) as env:
        before = await observe(env)
        raw = bridge.encoded({"action": "mask_create", **arguments(before)})
        raw = raw.replace(b'"LocalExposure2012":0.25', b'"LocalExposure2012":' + value.encode())
        response = await env.client.post("/bridge/call", headers=MCP | {
            "Content-Type": "application/json"}, content=raw)
        assert response.status_code == 400 and env.service.active is None
        assert env.service.cache[0] == before


@pytest.mark.anyio
@pytest.mark.parametrize("action", ACTIONS)
@pytest.mark.parametrize("key", ["target", "workflow", "backup_path", "capabilities"])
async def test_call_schema_never_forwards_internal_or_extra_fields(tmp_path, action, key):
    async with running(tmp_path) as env:
        args = {"path": env.path} if action == "mask_snapshot" else arguments(baseline(env), action)
        assert (await call(env, action, **(args | {key: {}}))).status_code == 400
        assert not env.service.jobs


@pytest.mark.anyio
@pytest.mark.parametrize("previous", ["mask_create", "mask_update", "apply", "work_apply"])
@pytest.mark.parametrize("current", ["mask_create", "mask_update", "apply", "work_apply"])
async def test_request_id_fingerprint_conflicts_across_actions_and_specs(
    tmp_path, previous, current,
):
    async with running(tmp_path) as env:
        before = await owned(env)
        rid = "shared-id"

        def args(action):
            result = arguments(before, action, rid)
            if action not in WRITES:
                result.pop("mask")
                result["params"] = {"Exposure2012": 1}
                if action == "work_apply":
                    result["workflow"] = {"mode": "continue", "session_id": "session-1",
                                          "candidate_id": "a", "version": 1}
            return result

        task, job = await claim(env, previous, **args(previous))
        assert (await finish(env, job, failure())).json() == {"ok": True}
        reply = (await task).json()
        original = (env.service.store.jobs / filename(rid)).read_bytes()
        conflicting = args(current)
        if current == previous:
            key = "LocalExposure2012" if current in WRITES else "Exposure2012"
            conflicting["params"] = {key: 2}
        response = await call(env, current, **conflicting)
        assert response.status_code == 409 and response.json()["code"] == "request_id_conflict"
        assert (await call(env, previous, **args(previous))).json() == reply
        assert (env.service.store.jobs / filename(rid)).read_bytes() == original
        assert (await poll(env)).json()["job"] is False


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["expired-token", "path", "generation", "missing-backup"])
async def test_token_and_prepare_bindings_fail_closed(tmp_path, case):
    async with running(tmp_path) as env:
        before = await observe(env)
        if case in {"expired-token", "path", "generation"}:
            args = arguments(before)
            if case == "expired-token":
                env.service.clock.now += 30
                await poll(env)
            elif case == "path":
                other = Path(env.path).with_name("other.NEF")
                other.touch()
                args["path"] = str(other)
            else:
                env.service.clock.now += 6
                await poll(env, "replacement")
            assert (await call(env, "mask_create", **args)).json()["code"] == "stale_token"
            assert env.service.active is None
        else:
            task, job = await claim(env, "mask_create", **arguments(before))
            backup = (await prepare(env, job, before)).json()["backup_path"]
            Path(backup).unlink()
            rejected = await prepare(env, job, before)
            assert rejected.status_code == 503 and rejected.json()["code"] == "storage_failed"
            assert (await task).json()["may_have_written"] is True


@pytest.mark.anyio
@pytest.mark.parametrize("action", WRITES)
@pytest.mark.parametrize("level,roots,code", [(Level.READ, True, "level_denied"),
                                            (Level.PATCH, False, "root_required")])
async def test_frozen_write_permissions_precede_even_cached_mask_results(
    tmp_path, action, level, roots, code,
):
    async with running(tmp_path) as env:
        _, args, task, job = await setup_write(env, action)
        assert (await finish(env, job, failure())).json() == {"ok": True}
        reply = (await task).json()
    async with running(tmp_path, level=level, roots=roots) as env:
        assert (await call(env, action, **args)).json()["code"] == code
        assert (await call(env, "result", path=env.path,
                           request_id=job["request_id"])).json() == reply
        await observe(env)  # Mask inspection remains read-only without write authorization.
        assert (await poll(env)).json()["job"] is False


@pytest.mark.anyio
@pytest.mark.parametrize("action", WRITES)
@pytest.mark.parametrize("mode", ["work", "version"])
async def test_d5_ledger_survives_rename_restart_but_ownership_does_not(tmp_path, action, mode):
    async with running(tmp_path) as env:
        before = await observe(env)
        reply, _, _ = await work_commit(env, before, mode)
    async with running(tmp_path) as env:
        renamed = reply["snapshot"] | {"copy_name": "ordinary rename", "expected_token": "fresh"}
        await observe(env, renamed)
        response = await call(env, action, **arguments(renamed, action))
        if mode == "version":
            assert response.json() == failure("immutable_version")
        else:  # Python cannot force Lua to clone an unproven virtual source.
            assert response.json() == failure("ownership_lost")
        assert (await poll(env)).json()["job"] is False


@pytest.mark.anyio
@pytest.mark.parametrize("action", WRITES)
@pytest.mark.parametrize("name", ["PROTECTED", "锁定", "只读", "do-not-edit"])
async def test_protected_copy_does_not_reach_worker(tmp_path, action, name):
    async with running(tmp_path) as env:
        before = await owned(env)
        before["copy_name"] = "prefix " + name
        await observe(env, before)
        assert (await call(env, action, **arguments(before, action))).json() == failure(
            "protected_photo")
        assert (await poll(env)).json()["job"] is False


@pytest.mark.anyio
@pytest.mark.parametrize("origin,action", [
    ("apply", "mask_update"), ("work_apply", "mask_update"), ("mask_create", "mask_update"),
    ("apply", "mask_create"), ("work_apply", "mask_create"),
])
async def test_owned_copy_sources_support_masks_without_mutating_global_settings(
    tmp_path, origin, action,
):
    async with running(tmp_path) as env:
        before = await observe(env)
        if origin == "work_apply":
            reply, _, _ = await work_commit(env, before)
        else:
            args = arguments(before)
            if origin == "apply":
                args.pop("mask")
                args["params"] = {"Exposure2012": 1}
            task, job = await claim(env, origin, **args)
            backup = (await prepare(env, job, before)).json()["backup_path"]
            if origin == "mask_create":
                result = outcome(job, before, backup)
            else:
                after = copy.deepcopy(before)
                after.update(photo_id="d3-copy", is_virtual_copy=True, copy_name="D3 work",
                             expected_token="d3-token")
                after["settings"]["Exposure2012"] = after["params"]["Exposure2012"] = 1
                result = {"ok": True, "code": "ok", "snapshot": after, "changed": True,
                          "source": bridge.target_of(before), "backup_path": backup,
                          "sdk_verified": True, "history_verified": False,
                          "preview_verified": False}
            assert (await finish(env, job, result)).json() == {"ok": True}
            reply = (await task).json()
        source = await observe(env, reply["snapshot"])
        assert env.service.mask_owned(source) is True
        args = arguments(source, action, "mask-after-creation")
        task, job = await claim(env, action, **args)
        backup = (await prepare(env, job, source)).json()["backup_path"]
        result = outcome(job, source, backup, master=before)
        assert (await finish(env, job, result)).json() == {"ok": True}
        actual = (await task).json()["snapshot"]
        assert actual["photo_id"] == source["photo_id"] and actual["params"] == source["params"]
        assert masks._top(actual["settings"]) == masks._top(source["settings"])
        assert (await finish(env, job, result)).json() == {"ok": True}
        assert env.service.active is None and env.service.events == {}


@pytest.mark.anyio
async def test_fresh_inspect_after_failed_creation_cannot_admit_new_mask_on_leftover_copy(
    tmp_path, monkeypatch,
):
    async with running(tmp_path) as env:
        before, original, task, job = await setup_write(
            env, rid="failed-create", params={"LocalExposure2012": .375})
        backup = (await prepare(env, job, before)).json()["backup_path"]
        attempted = outcome(job, before, backup)
        leftover = attempted["snapshot"]
        leftover.update(photo_id="work-1", expected_token="fresh-inspect-after-failure")
        leftover["settings"][masks.GROUPS][-1]["LocalExposure2012"] = .2
        # Lua remembered the created work copy before its attachment readback failed;
        # the Python durable error has no successful creation snapshot proving that ownership.
        result = failure("mask_readback_mismatch", True) | {
            "backup_path": backup, "capabilities": capabilities(),
            "mask": attempted["mask"] | {"phase": "readback", "adjustment": "requested"}}
        assert (await finish(env, job, result)).json() == {"ok": True}
        failed_reply = (await task).json()
        assert failed_reply["may_have_written"] is True and "snapshot" not in failed_reply
        assert env.service.active is None
        await observe(env, leftover)
        assert env.service.mask_owned(leftover) is False
        cached = env.service.cache
        jobs = copy.deepcopy(env.service.jobs)
        disk = {p: p.read_bytes() for directory in (env.service.store.jobs,
                env.service.store.backups) for p in directory.iterdir()}
        rows = audit_records(tmp_path)
        fresh = arguments(leftover, rid="new-sky", params={"LocalExposure2012": .2},
                          spec={"type": "sky"})
        assert fresh["request_id"] != original["request_id"]  # New intent, not replay.
        with monkeypatch.context() as patch:
            def forbidden(*args, **kwargs):
                pytest.fail("Unproven virtual mask_create must fail before job/backup admission")

            patch.setattr(env.service.store, "admit", forbidden)
            patch.setattr(env.service, "prepare", forbidden)
            rejected = await call(env, "mask_create", **fresh)
        assert rejected.status_code == 409 and rejected.json() == failure("ownership_lost")
        assert env.service.cache is cached and env.service.jobs == jobs
        assert all(path.read_bytes() == content for path, content in disk.items())
        assert audit_records(tmp_path) == rows
        assert env.service.active is None and env.service.events == {}
        assert (await poll(env)).json()["job"] is False
        assert (await call(env, "status")).json()["busy"] is False
        assert (await call(env, "mask_create", **original)).json() == failed_reply
        assert (await call(env, "result", path=env.path,
                           request_id=job["request_id"])).json() == failed_reply
        assert Path(env.path).read_bytes() == b""

        # A user explicitly selects the master and inspects it; no automatic retry/selection.
        await observe(env, before | {"expected_token": "fresh-master"})
        task, master_job = await claim(env, "mask_create", **arguments(
            before | {"expected_token": "fresh-master"}, rid="new-master-sky",
            params={"LocalExposure2012": .2}, spec={"type": "sky"}))
        master_before = env.service.jobs[master_job["request_id"]]["baseline"]
        backup = (await prepare(env, master_job, master_before)).json()["backup_path"]
        created = outcome(master_job, master_before, backup)
        assert (await finish(env, master_job, created)).json() == {"ok": True}
        assert (await task).json()["snapshot"] == created["snapshot"]
        assert env.service.active is None


@pytest.mark.anyio
@pytest.mark.parametrize("action", WRITES)
@pytest.mark.parametrize("case", ["geometry", "local", "unknown", "null", "empty", "global",
                                  "bool", "other-group", "master", "setter", "summary"])
async def test_worker_success_requires_actual_geometry_local_and_complete_preservation(
    tmp_path, action, case,
):
    async with running(tmp_path) as env:
        before, _, task, job = await setup_write(env, action)
        backup = (await prepare(env, job, before)).json()["backup_path"]
        result = outcome(job, before, backup)
        bad = copy.deepcopy(result)
        settings = bad["snapshot"]["settings"]
        target = settings[masks.GROUPS][-1 if action == "mask_create" else 0]
        if case == "geometry":
            target["CorrectionMasks"][0]["MaskDigest"] = ""
        elif case == "local":
            target["LocalExposure2012"] = 5
        elif case == "unknown":
            settings[masks.GROUPS][0]["Unknown"]["opaque"].append("drift")
        elif case == "null":
            del settings["Null"]
        elif case == "empty":
            settings["Empty"] = {}
        elif case == "global":
            settings["Exposure2012"] = bad["snapshot"]["params"]["Exposure2012"] = 2
        elif case == "bool":
            settings["FullSDK"]["curves"][0] = False
        elif case == "other-group":
            settings[masks.GROUPS].append(group("extra"))
        elif case == "master":
            bad["evidence"]["master"]["after"]["Exposure2012"] = 2
        elif case == "setter":
            bad["evidence"]["write_targets"][-1]["key"] = "Exposure2012"
        else:
            bad["mask"]["coverage_verified"] = True
        ack = await finish(env, job, bad)
        assert ack.status_code in {400, 409} and ack.json()["may_have_written"] is True
        assert env.service.jobs[job["request_id"]]["state"] == "claimed"
        assert (await finish(env, job, result)).json() == {"ok": True}
        assert (await task).json()["snapshot"] == result["snapshot"]


@pytest.mark.anyio
@pytest.mark.parametrize("action", WRITES)
@pytest.mark.parametrize("phase", ["preflight", "geometry_ready",
                                   "adjustment_requested", "readback"])
async def test_failure_phase_capabilities_backup_and_write_risk_survive_ack_query_restart(
    tmp_path, action, phase,
):
    from test_masks import error_stage

    async with running(tmp_path) as env:
        before, _, task, job = await setup_write(env, action)
        written = action == "mask_create" or phase in {"adjustment_requested", "readback"}
        result = error_stage(phase, job["mask"].get("type", "existing"), written)
        result["capabilities"] = capabilities()
        if phase != "preflight":
            result["backup_path"] = (await prepare(env, job, before)).json()["backup_path"]
        assert (await finish(env, job, result)).json() == {"ok": True}
        reply = (await task).json()
        assert reply == result | {"path": env.path, "request_id": job["request_id"]}
        assert env.service.jobs[job["request_id"]]["response"] == result
        last = audit_records(tmp_path)[-1]
        assert last["status"] == ("unknown" if written else "failed")
        assert last["mask"] == result["mask"] and last["capabilities"] == result["capabilities"]
    async with running(tmp_path) as env:
        assert (await call(env, "result", path=env.path,
                           request_id=job["request_id"])).json() == reply
        assert (await poll(env)).json()["job"] is False


@pytest.mark.anyio
@pytest.mark.parametrize("stage", ["backup", "audit", "journal"])
async def test_prepare_storage_failure_never_acks_or_replays(tmp_path, monkeypatch, stage):
    async with running(tmp_path) as env:
        before, args, task, job = await setup_write(env)

        def broken(*args):
            raise OSError("private storage failure")

        target = env.service.audit if stage == "audit" else env.service.store
        monkeypatch.setattr(target, {"backup": "backup", "audit": "append", "journal": "save"}[
            stage], broken)
        response = await prepare(env, job, before)
        assert response.status_code == 503 and response.json()["ok"] is False
        assert (await task).json()["may_have_written"] is True
        assert (await poll(env)).status_code == 503
        assert env.service.events == {}
    async with running(tmp_path) as env:
        assert (await call(env, "mask_create", **args)).json()["code"] == "unknown_outcome"
        assert (await poll(env)).json()["job"] is False


@pytest.mark.anyio
@pytest.mark.parametrize("action", ACTIONS)
@pytest.mark.parametrize("stage", ["audit", "journal"])
async def test_observed_result_storage_failure_is_not_ack_but_keeps_evidence(
    tmp_path, monkeypatch, action, stage,
):
    async with running(tmp_path) as env:
        if action == "mask_snapshot":
            task, job = await claim(env, action)
            # Historical cross-action write risk must not be erased by readonly classification.
            result = failure("invalid_job", True)
        else:
            before, _, task, job = await setup_write(env, action)
            backup = (await prepare(env, job, before)).json()["backup_path"]
            result = outcome(job, before, backup)

        def broken(*args):
            raise OSError("private storage failure")

        target, method = ((env.service.audit, "append") if stage == "audit"
                          else (env.service.store, "save"))
        monkeypatch.setattr(target, method, broken)
        ack = await finish(env, job, result)
        assert ack.status_code == 503
        observed = ack.json()
        assert observed["durable"] is False and observed["observed_result"] == result
        assert observed["may_have_written"] is True
        assert (await task).json() == observed
        assert (await finish(env, job, result)).status_code == 503
        assert (await call(env, "result", path=env.path,
                           request_id=job["request_id"])).json() == observed
    async with running(tmp_path) as env:
        reply = (await call(env, "result", path=env.path, request_id=job["request_id"])).json()
        assert reply["code"] == "unknown_outcome" and "observed_result" not in reply
        assert (await poll(env)).json()["job"] is False


@pytest.mark.anyio
@pytest.mark.parametrize("action", ACTIONS)
@pytest.mark.parametrize("mode", ["ok", "timeout", "disconnect", "redirect"])
async def test_client_45_second_timeout_fixed_loopback_no_proxy_retry_or_fallback(
    tmp_path, monkeypatch, action, mode,
):
    from test_masks import contract

    photo = tmp_path / "photo.NEF"
    photo.touch()
    job, result = contract("mask_update" if action == "mask_update" else "mask_create")
    result["snapshot"]["path"] = job["path"] = str(photo)
    result["source"]["path"] = result["evidence"]["master"]["path"] = str(photo)
    if action == "mask_snapshot":
        result = {"ok": True, "code": "ok", "snapshot": result["snapshot"],
                  "capabilities": capabilities(), "masks": masks.summary(
                      result["snapshot"]["settings"])}
    payload = result | {"path": str(photo), "request_id": job["request_id"]}
    requests = []

    async def respond(request):
        requests.append(request)
        assert str(request.url) == f"http://127.0.0.1:{PORT}/bridge/call"
        assert set(request.extensions["timeout"].values()) == {45}
        assert request.headers["X-Palantir-Client"] == "mcp"
        assert json.loads(request.content)["action"] == action
        if mode == "timeout":
            raise httpx.ReadTimeout("lost response")
        if mode == "disconnect":
            raise httpx.ConnectError("connection gone")
        if mode == "redirect":
            return httpx.Response(307, headers={"Location": "https://example.invalid"})
        return httpx.Response(200, json=payload)

    original = httpx.AsyncClient

    def factory(**kwargs):
        assert kwargs["trust_env"] is False and kwargs["follow_redirects"] is False
        return original(**kwargs, transport=httpx.MockTransport(respond))

    monkeypatch.setattr(bridge.httpx, "AsyncClient", factory)
    args = {"path": str(photo)} if action == "mask_snapshot" else {
        key: job[key] for key in ("path", "request_id", "mask", "params", "expected_token")}
    reply = await bridge.BridgeClient(SimpleNamespace(bridge_port=PORT)).call(action, **args)
    assert len(requests) == 1
    if mode == "ok":
        assert reply == payload
    else:
        assert reply["code"] == {"timeout": "bridge_timeout", "disconnect": "bridge_unavailable",
                                 "redirect": "bridge_invalid_response"}[mode]
        assert reply["may_have_written"] is (action in WRITES)


@pytest.mark.anyio
@pytest.mark.parametrize("code", ["invalid_job", "duplicate_request", "sdk_error"])
async def test_client_snapshot_only_replay_errors_may_report_historical_writes(monkeypatch, code):
    payload = failure(code, True) | {"path": "/photo.NEF", "request_id": "snapshot-id"}
    original = httpx.AsyncClient
    monkeypatch.setattr(bridge.httpx, "AsyncClient", lambda **kwargs: original(
        **kwargs, transport=httpx.MockTransport(lambda req: httpx.Response(200, json=payload))))
    reply = await bridge.BridgeClient(SimpleNamespace()).call("mask_snapshot", path="/photo.NEF")
    if code in masks.REPLAY_ERRORS:
        assert reply == payload
    else:
        assert reply["code"] == "bridge_invalid_response" and reply["may_have_written"] is False


@pytest.mark.anyio
async def test_claim_fsync_finishes_after_claim_window_is_never_delivered(tmp_path, monkeypatch):
    timer = Clock()
    monkeypatch.setattr(bridge, "monotonic", timer)
    async with running(tmp_path, wait=3) as env:
        before = await observe(env)
        task = asyncio.create_task(call(env, "mask_create", **arguments(before)))
        job = await wait_active(env)
        save = env.service.store.save

        def slow(record):
            save(record)
            if record["state"] == "claimed":
                timer.now = 103

        monkeypatch.setattr(env.service.store, "save", slow)
        assert (await poll(env)).json()["job"] is False
        assert (await task).json()["code"] == "unknown_outcome"
        assert env.service.jobs[job["request_id"]]["claimed"] is True
        assert (await poll(env)).json()["job"] is False


@pytest.mark.anyio
@pytest.mark.parametrize("raw_value", ["NaN", "1e999", "null"])
async def test_bad_wire_readback_is_rejected_then_small_failure_is_acked(tmp_path, raw_value):
    async with running(tmp_path) as env:
        before, _, task, job = await setup_write(env)
        backup = (await prepare(env, job, before)).json()["backup_path"]
        result = outcome(job, before, backup)
        raw = bridge.encoded(envelope(job, result=result))
        raw = raw.replace(b'"LocalExposure2012":0.25',
                          b'"LocalExposure2012":' + raw_value.encode())
        ack = await env.client.post("/bridge/result", headers=LR | {
            "Content-Type": "application/json"}, content=raw)
        assert ack.status_code in {400, 409} and ack.json()["may_have_written"] is True
        assert (await finish(env, job, failure("result_invalid", True))).json() == {"ok": True}
        assert (await task).json()["may_have_written"] is True


@pytest.mark.anyio
@pytest.mark.parametrize("action", WRITES)
async def test_native_mask_local_scalar_with_global_curves_preserved_and_restart(tmp_path, action):
    async with running(tmp_path) as env:
        before = baseline(env)
        before["settings"].update({name: [0, 0, 128, 120, 255, 255] for name in CURVE_NAMES})
        before["settings"].update(ToneCurveName2012="Linear", Dehaze=12,
                                  PostCropVignetteStyle=2, ColorGradeMidtoneHue=80)
        before["params"] = current_params(before["settings"])
        master = copy.deepcopy(before)
        await observe(env, before)
        if action == "mask_update":
            reply, _, _ = await work_commit(env, before)
            before = await observe(env, reply["snapshot"])
        args = arguments(before, action, params={"LocalExposure2012": .25, "LocalDehaze": 10})
        task, job = await claim(env, action, **args)
        backup = (await prepare(env, job, before)).json()["backup_path"]
        result = outcome(job, before, backup, master=master)
        for key, value in (("ToneCurvePV2012", [0, 0, 255, 255]),
                           (CURVE_NAME, "Custom"), ("Dehaze", 13), ("Unknown", [0, 0])):
            bad = copy.deepcopy(result)
            bad["snapshot"]["settings"][key] = value
            bad["snapshot"]["params"] = current_params(bad["snapshot"]["settings"])
            rejected = await finish(env, job, bad)
            assert rejected.json()["code"] == "mask_readback_mismatch", rejected.text
        assert (await finish(env, job, result)).json() == {"ok": True}
        reply = (await task).json()
        assert reply["snapshot"]["params"] == before["params"]
        bridge.BridgeClient(env.settings).mask_response(action, args, reply)
        assert json.loads(Path(backup).read_text()) == before
        assert (await call(env, action, **args)).json() == reply
    async with running(tmp_path) as env:
        assert (await call(env, "result", path=env.path, request_id="mask-1")).json() == reply
        assert (await poll(env)).json()["job"] is False


@pytest.mark.parametrize("value", [False, None, [], [False, 0, 255, 255],
                                    [[0, 0], [255, 255]], [0, 0, 255],
                                    [0, float("inf")], "0,0,255,255"])
def test_mask_curve_projection_rejects_malformed_sdk_or_params(value):
    before = baseline()
    before["settings"]["ToneCurvePV2012"] = [0, 0, 255, 255]
    before["params"] = current_params(before["settings"])
    job = {"path": before["path"], "instance_id": before["instance_id"]}
    for section in ("params", "settings"):
        bad = copy.deepcopy(before)
        bad[section]["ToneCurvePV2012"] = value
        with pytest.raises(bridge.Failure, match="snapshot_invalid"):
            masks._snapshot(bad, job)
