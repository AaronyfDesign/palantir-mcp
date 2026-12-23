"""Offline timing contract: synthetic dictionaries and the existing mock-SDK Lua suite.

No bridge service, sockets, real photos/catalogs, SDK or startup permission. The
only Lua I/O is reading checked-in code and emitting JSON over subprocess pipes.
"""

import ast
import itertools
import json
import shutil
import socket
import sqlite3
import subprocess
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from palantir_mcp import bridge
from palantir_mcp import snapshot_timing_probe as timing
from palantir_mcp import snapshot_write_probe as b1
from palantir_mcp.files import FilePolicy
from palantir_mcp.params import PARAMETERS, current_params, profile_observations
from palantir_mcp.settings import Settings

ROOT = Path(__file__).resolve().parents[1]
TARGET = {"catalog_id": "/synthetic/test.lrcat", "photo_id": "20", "path": "/synthetic/photo.jpg"}
GENERATION = {"protocol": 1, "instance_id": "synthetic-instance", "server_epoch": "old-epoch"}
PREFLIGHT = ["preflight_started", "preflight_finished"]
APPLY_START = PREFLIGHT + ["apply_task_started", "setters_finished"]
APPLY_END = ["apply_returned", "apply_task_exit_observed"]
CREATE = ["create_started", "create_finished"]
OBSERVE = ["observation_task_started", "observation_returned", "observation_task_exit_observed"]


@pytest.fixture(autouse=True)
def no_external_operations(monkeypatch):
    guards = []
    for owner, names in (
        (socket.socket, ("connect", "connect_ex", "bind")),
        (socket, ("getaddrinfo",)), (sqlite3, ("connect",)),
        (bridge, ("create_app", "validate_targets")),
    ):
        for name in names:
            guard = Mock(side_effect=AssertionError(f"forbidden external operation: {name}"))
            monkeypatch.setattr(owner, name, guard)
            guards.append(guard)
    yield
    for guard in guards:
        guard.assert_not_called()


def request(placement="after_task_exit"):
    return {
        "action": timing.ACTION, "path": TARGET["path"], "request_id": "parent",
        "target": deepcopy(TARGET), "placement": placement, "observation_request_id": "observe",
        "apply": {"action": "apply", "path": TARGET["path"], "request_id": "apply-child",
                  "expected_token": "original-token", "params": {"Exposure2012": 2}},
        "create": {
            "action": "snapshot_write_probe", "path": TARGET["path"],
            "request_id": "create-child", "target": deepcopy(TARGET),
            "capability_request_id": "cap", "operation": "create", "name": "PLNT|probe-cap|timing",
            "call": {"context": "task", "arguments": [
                {"kind": "literal", "value": None}, {"kind": "literal", "value": False},
                {"kind": "literal", "value": 1.5}, {"kind": "name"},
                {"kind": "literal", "value": None}]},
            "selector": None, "origin_request_id": None,
        },
    }


def snapshot(target=None, generation=None):
    return {**deepcopy(target or TARGET), "is_virtual_copy": True, "copy_name": "PLNT|working",
            "settings": {"Exposure2012": 1, "Temperature": 5500, "Tint": 0,
                         "WhiteBalance": "As Shot", "OpaqueSDK": {"array": [], "object": {}}},
            "params": {"Exposure2012": 1, "Temp": 5500, "Tint": 0},
            "expected_token": "original-token",
            "instance_id": (generation or GENERATION)["instance_id"]}


def record(body, *, generation=None, response=None):
    return {**deepcopy(body), **(generation or GENERATION), "request": deepcopy(body),
            "fingerprint": bridge.digest(body), "state": "queued", "claimed": False,
            "response": response, "baseline": None, "changes": {}, "token_expires": None,
            "deadline": 120.0}


def parent_job(placement="after_task_exit", body=None, *, generation=None, baseline=None):
    body = request(placement) if body is None else body
    parent = record(body, generation=generation)
    child = record(body["create"], generation=generation)
    child["permit"] = {"catalog_id": body["target"]["catalog_id"],
                       "allow_roots": ["/synthetic"], "operations": ["create"]}
    parent.update(baseline=deepcopy(baseline or snapshot(body["target"], generation)),
                  token_expires=130.0, create_job=child)
    refresh_plan(parent)
    owner = owner_job(parent)
    parent["ownership"] = {"request_id": owner["request_id"], "checksum": bridge.digest(owner)}
    return parent


def refresh_request(job):
    job["request"] = deepcopy({k: job[k] for k in timing.REQUEST_FIELDS})
    job["fingerprint"] = bridge.digest(job["request"])


def refresh_plan(job):
    goals = {bridge.SDK_NAMES[k]: v for k, v in job["apply"]["params"].items()}
    before = job["baseline"]["settings"]
    changes = {k: v for k, v in goals.items() if v != before.get(k)}
    if changes.keys() & {"Temperature", "Tint"}:
        changes.setdefault("Temperature", before["Temperature"])
        changes.setdefault("Tint", before["Tint"])
        changes["WhiteBalance"] = "Custom"
    job["changes"] = changes
    refresh_request(job)


def prepared(placement="after_task_exit"):
    parent = parent_job(placement)
    parent.update(state="claimed", claimed=True, backup_path="/synthetic/backup.json",
                  timing_deadline=180.0)
    return parent


def listing(returns=(), status="returned"):
    return {"status": status, "return_count": len(returns),
            "types": [k for k, _ in returns], "values": [v for _, v in returns]}


def create_result(parent, fail=False):
    create = parent["create"]
    before = [] if create["origin_request_id"] is None else [{"name": create["name"], "id": 1}]
    probe = {k: deepcopy(create[k]) for k in b1.ECHO_FIELDS}
    probe.update(
        phase="signature", before={"settings": {"FullSDK": {}},
                                   "listing": listing((("table", before),))},
        after={"settings": {"FullSDK": []},
               "listing": listing((("table", [{"name": create["name"], "id": 1}]),))},
        invocation=listing(status="call_error") if fail else listing(
            (("nil", None), ("boolean", False), ("table", {}), ("table", []))),
        timing={"clock": "LrDate.currentTime", "call_started": 1.25,
                "call_finished": 2.0, "observation_finished": 2.0},
        content_verified=False, catalog_verified=False, task_completed_at=None,
        catalog_first_visible_at=None,
    )
    return {"ok": not fail, "code": "snapshot_write_probe_failed" if fail else "ok",
            "may_have_written": True, "write_probe": probe}


def observation_result(parent, *, member=None, kind="function", call_error=False):
    members = dict.fromkeys(bridge.PROBE_METHODS, "function")
    if member is not None:
        members[member] = kind
    status = ("not_callable" if members["getDevelopSnapshots"] != "function" else
              "call_error" if call_error else "returned")
    code = ("snapshot_probe_failed" if "lookup_error" in members.values() or call_error else
            "snapshot_api_unavailable" if kind != "function" else "ok")
    return {"ok": code == "ok", "code": code, "may_have_written": False,
            "probe": {"phase": "capability", "target": deepcopy(parent["target"]),
                      "members": members, "listing": listing(status=status),
                      "settings": {"Opaque": {"array": [], "object": {}, "nil": None}},
                      "mutation_performed": False, "content_verified": False}}


def apply_result(parent):
    snap = deepcopy(parent["baseline"])
    snap["settings"].update(parent["changes"])
    snap.update(params=current_params(snap["settings"]), expected_token="next-token")
    return {"ok": True, "code": "ok", "changed": True, "snapshot": snap,
            "source": deepcopy(parent["target"]), "sdk_verified": True,
            "history_verified": False, "preview_verified": False,
            "backup_path": parent["backup_path"]}


def events(names):
    return [{"event": name, "at": index / 4} for index, name in enumerate(names)]


def full_names(placement):
    return (APPLY_START + CREATE + APPLY_END + OBSERVE if placement == "same_task" else
            APPLY_START + APPLY_END + ["create_task_started"] + CREATE
            + ["create_task_exit_observed"] + OBSERVE)


def outcome(parent):
    return {"ok": True, "code": "ok", "may_have_written": True,
            "timing_probe": {
                "phase": "timing", "target": deepcopy(parent["target"]),
                "placement": parent["placement"], "apply_request_id": parent["apply"]["request_id"],
                "create_request_id": parent["create"]["request_id"],
                "observation_request_id": parent["observation_request_id"],
                "apply_result": apply_result(parent), "create_result": create_result(parent),
                "observation_result": observation_result(parent),
                "events": events(full_names(parent["placement"])),
                "content_verified": False, "catalog_verified": False,
            }}


def stopped(parent, names=(), *, code="snapshot_timing_probe_failed", written=False):
    result = outcome(parent)
    result.update(ok=False, code=code, may_have_written=written)
    result["timing_probe"].update(apply_result=None, create_result=None, observation_result=None,
                                  events=events(names))
    return result


def owner_job(parent):
    """An ordinary successful D3 master-to-VC creation, not a timing projection."""
    generation = {k: parent[k] for k in GENERATION}
    before = snapshot(parent["target"] | {"photo_id": "master"}, generation)
    before.update(is_virtual_copy=False, copy_name="", expected_token="owner-token")
    before["settings"]["Exposure2012"] = before["params"]["Exposure2012"] = 0
    body = {"action": "apply", "path": parent["path"], "request_id": "d3-creation",
            "expected_token": "owner-token", "params": {"Exposure2012": 1}}
    owner = record(body, generation=generation)
    owner.update(target=bridge.target_of(before), baseline=before, token_expires=110.0,
                 changes={"Exposure2012": 1}, claimed=True, state="done",
                 backup_path="/synthetic/owner-backup.json")
    after = deepcopy(before)
    after.update(parent["target"], is_virtual_copy=True, copy_name="PLNT|working",
                 expected_token="created-token")
    after["settings"]["Exposure2012"] = after["params"]["Exposure2012"] = 1
    owner["response"] = {"ok": True, "code": "ok", "changed": True, "snapshot": after,
                         "source": deepcopy(owner["target"]), "sdk_verified": True,
                         "history_verified": False, "preview_verified": False,
                         "backup_path": owner["backup_path"]}
    return owner


def references(parent):
    body = {"action": "snapshot_probe", "path": parent["path"], "target": parent["target"],
            "request_id": parent["create"]["capability_request_id"]}
    cap = record(body, generation={k: parent[k] for k in GENERATION})
    cap.update(state="done", claimed=True, response=observation_result(parent))
    owner = owner_job(parent)
    return {parent["request_id"]: deepcopy(parent), cap["request_id"]: cap,
            parent["create"]["request_id"]: deepcopy(parent["create_job"]),
            owner["request_id"]: owner}


def set_at(value, path, replacement):
    for part in path[:-1]:
        value = value[part]
    value[path[-1]] = replacement


def assert_invalid(fn, *args, **kwargs):
    with pytest.raises(bridge.Failure):
        fn(*args, **kwargs)


@pytest.fixture
def client(monkeypatch):
    # Real policy object; the stat/check boundary is mocked, never touch a catalog.
    value = SimpleNamespace(policy=FilePolicy(Settings(allow_roots=(Path("/synthetic"),))))
    value.path_check = Mock(side_effect=lambda policy, path, suffixes: path)
    monkeypatch.setattr(bridge, "snapshot_probe_path", value.path_check)
    return value


def public(parent, result):
    return result | {k: parent[k] for k in ("path", "request_id", "backup_path") if k in parent}


def arguments(parent, action):
    return ({k: parent[k] for k in timing.REQUEST_FIELDS - {"action"}} if action == timing.ACTION
            else {k: parent[k] for k in ("path", "request_id")})


def test_declarations_and_lazy_bridge_import():
    assert timing.ACTION == "snapshot_timing_probe"
    assert timing.ACTIONS == frozenset({timing.ACTION}) and type(timing.ACTIONS) is frozenset
    assert timing.ERRORS == frozenset("snapshot_timing_probe_" + suffix for suffix in (
        "disabled", "failed", "scope_mismatch"))
    assert timing.REQUEST_FIELDS == {"action", "path", "request_id", "target", "placement",
                                     "apply", "create", "observation_request_id"}
    tree = ast.parse(Path(timing.__file__).read_text())
    imports = [node for node in tree.body if isinstance(node, (ast.Import, ast.ImportFrom))]
    assert all("bridge" not in ast.unparse(node) for node in imports)
    assert not any(isinstance(node, ast.Call) for node in tree.body)


@pytest.mark.parametrize("placement", sorted(timing.PLACEMENTS))
def test_request_and_compiled_exact_detached_wire(placement):
    parent = parent_job(placement)
    before = deepcopy(parent)
    assert timing.validate_request(parent["request"]) is parent["request"]
    assert timing.validate_job(parent) is parent
    wire = timing.compiled_job(parent)
    assert set(wire) == timing.REQUEST_FIELDS | bridge.ENVELOPE
    assert "ownership" in timing.JOB_FIELDS and "ownership" not in wire
    assert "ownership" not in wire["apply"] and "ownership" not in wire["create"]
    assert set(wire["apply"]) == timing.APPLY_FIELDS | bridge.ENVELOPE | {"target"}
    assert set(wire["create"]) == b1.REQUEST_FIELDS | bridge.ENVELOPE | {"permit"}
    assert wire["create"] == {k: parent["create_job"][k] for k in wire["create"]}
    assert wire["apply"]["target"] == wire["target"] == wire["create"]["target"]
    observed = timing.observation_job(parent)
    assert observed == {**GENERATION, "request_id": "observe", "action": "snapshot_probe",
                        "path": TARGET["path"], "target": TARGET}
    assert parent == before
    wire["create"]["call"]["arguments"].clear()
    wire["apply"]["params"].clear()
    observed["target"]["photo_id"] = "other"
    assert parent == before


@pytest.mark.parametrize("scope,keys", [
    ([], timing.REQUEST_FIELDS), (["apply"], timing.APPLY_FIELDS), (["create"], b1.REQUEST_FIELDS)])
def test_every_request_field_required_and_no_private_fields(scope, keys):
    for key in keys:
        body = request()
        node = body
        for part in scope:
            node = node[part]
        del node[key]
        assert_invalid(timing.validate_request, body)
    for key in ("permit", "protocol", "instance_id", "server_epoch", "workflow", "hook", "extra"):
        body = request()
        node = body
        for part in scope:
            node = node[part]
        node[key] = {}
        assert_invalid(timing.validate_request, body)
    body = request()
    body["apply"]["target"] = TARGET
    assert_invalid(timing.validate_request, body)


@pytest.mark.parametrize("path,value", [
    (("action",), "apply"), (("placement",), "task"), (("placement",), []),
    (("apply", "action"), "work_apply"), (("apply", "path"), "/other.jpg"),
    (("apply", "expected_token"), " "), (("apply", "expected_token"), "x" * 1025),
    (("apply", "expected_token"), "x\n"), (("apply", "expected_token"), "\ud800"),
    (("target", "photo_id"), "x" * 257), (("target", "photo_id"), "é" * 129),
    (("target", "catalog_id"), "relative.lrcat"), (("target", "path"), "/other.jpg"),
    (("create", "operation"), "delete"), (("create", "target", "photo_id"), "other"),
    (("create", "call", "arguments"), [{"kind": "snapshot"}]),
    (("create", "call", "arguments"), [{"kind": "name"}, {"kind": "name"}]),
    (("create", "selector"), {}), (("create", "name"), "unscoped"),
])
def test_request_rejects_shape_scope_and_text(path, value):
    body = request()
    set_at(body, path, value)
    assert_invalid(timing.validate_request, body)


ID_PATHS = (("request_id",), ("apply", "request_id"), ("create", "request_id"),
            ("observation_request_id",))


@pytest.mark.parametrize("left,right", list(itertools.combinations(ID_PATHS, 2)))
def test_all_four_ids_pairwise_disjoint(left, right):
    body = request()
    set_at(body, left, "collision")
    set_at(body, right, "collision")
    assert_invalid(timing.validate_request, body)


@pytest.mark.parametrize("path", ID_PATHS)
@pytest.mark.parametrize("source", ["cap", "origin"])
def test_ids_cannot_alias_capability_or_origin(path, source):
    body = request()
    if source == "origin":
        body["create"]["origin_request_id"] = source
    set_at(body, path, source)
    assert_invalid(timing.validate_request, body)


@pytest.mark.parametrize("path", ID_PATHS)
@pytest.mark.parametrize("value", [None, True, 1, "", "a/b", "x" * 81, "é"])
def test_id_syntax(path, value):
    body = request()
    set_at(body, path, value)
    assert_invalid(timing.validate_request, body)


@pytest.mark.parametrize("definition", PARAMETERS, ids=lambda p: p.name)
def test_all_parameter_ranges_steps_and_strict_numbers(definition):
    body = request()
    for value in (definition.min, definition.max, definition.min + definition.step):
        body["apply"]["params"] = {definition.name: value}
        timing.validate_request(body)
    for value in (definition.min - definition.step, definition.max + definition.step,
                  definition.min + definition.step / 2, True, False, None, "1", float("nan"),
                  float("inf"), 10**1000, [], {}):
        body["apply"]["params"] = {definition.name: value}
        assert_invalid(timing.validate_request, body)


@pytest.mark.parametrize("params", [{}, [], None, {"Temperature": 5500}, {"Unknown": 1}])
def test_apply_params_exact_nonempty_public_d3(params):
    body = request()
    body["apply"]["params"] = params
    assert_invalid(timing.validate_request, body)


def test_b1_validation_delegation(monkeypatch):
    body = request()
    validate = Mock(wraps=b1.validate_request)
    monkeypatch.setattr(b1, "validate_request", validate)
    timing.validate_request(body)
    validate.assert_called_once_with(body["create"])
    parent = parent_job()
    validate_job = Mock(wraps=b1.validate_job)
    monkeypatch.setattr(b1, "validate_job", validate_job)
    timing.validate_job(parent)
    validate_job.assert_called_once_with(parent["create_job"])


@pytest.mark.parametrize("state", ["queued", "claimed", "unknown", "expired", "done"])
def test_historical_job_states_without_live_permission(state):
    parent = parent_job()
    parent["state"] = state
    parent["claimed"] = state in {"claimed", "unknown", "done"}
    if state in {"unknown", "expired", "done"}:
        code = {"unknown": "unknown_outcome", "expired": "expired", "done": "sdk_error"}[state]
        parent["response"] = bridge.error(code, parent["claimed"])
    assert timing.validate_job(parent) is parent


@pytest.mark.parametrize("path,value", [
    (("protocol",), True), (("protocol",), 2), (("instance_id",), None),
    (("server_epoch",), ""), (("deadline",), True), (("deadline",), float("nan")),
    (("token_expires",), None), (("token_expires",), True), (("claimed",), 0),
    (("state",), "invented"), (("response",), {}), (("fingerprint",), "forged"),
    (("request", "placement"), "same_task"), (("changes",), {}),
    (("changes",), {"Exposure2012": False}), (("changes",), {"Other": 2}),
    (("baseline", "photo_id"), "other"), (("baseline", "is_virtual_copy"), False),
    (("baseline", "expected_token"), "different"), (("baseline", "params"), {}),
    (("create_job",), {}), (("create_job", "instance_id"), "other"),
    (("create_job", "fingerprint"), "fake"), (("create_job", "permit", "operations"), []),
    (("create_job", "permit", "catalog_id"), "/other.lrcat"),
    (("create_job", "permit", "allow_roots"), ["/elsewhere"]),
    (("create_job", "response"), {"ok": True}),
])
def test_job_rejects_corrupt_records(path, value):
    parent = parent_job()
    set_at(parent, path, value)
    assert_invalid(timing.validate_job, parent)


def test_exact_job_fields_and_optional_deadlines():
    for key in timing.REQUEST_FIELDS | bridge.ENVELOPE | timing.JOB_FIELDS:
        parent = parent_job()
        del parent[key]
        assert_invalid(timing.validate_job, parent)
    for key in ("permit", "workflow", "apply_deadline", "extra"):
        parent = parent_job()
        parent[key] = {}
        assert_invalid(timing.validate_job, parent)
    parent = prepared()
    timing.validate_job(parent)
    for value in (False, None, float("inf")):
        assert_invalid(timing.validate_job, parent | {"timing_deadline": value})
    assert_invalid(timing.validate_job, parent_job() | {"backup_path": "/backup.json"})
    assert_invalid(timing.validate_job, parent_job() | {"timing_deadline": 1})


def test_complete_b1_record_and_override_not_projection():
    parent = parent_job()
    child = deepcopy(parent["create_job"])
    child.update(state="done", claimed=True, response=create_result(parent))
    wire = timing.compiled_job(parent, child)
    assert wire == timing.compiled_job(parent)
    assert parent["create_job"]["state"] == "queued"
    assert_invalid(timing.compiled_job, parent, wire["create"])
    child["permit"]["operations"] = ["create", "delete"]
    assert_invalid(timing.compiled_job, parent, child)


def test_references_keep_real_child_and_historical_a(monkeypatch):
    parent = parent_job()
    jobs = references(parent)
    before = deepcopy(jobs)
    validator = Mock(wraps=b1.validate_references)
    monkeypatch.setattr(b1, "validate_references", validator)
    assert timing.validate_references(parent, jobs, "old-epoch", "synthetic-instance") is parent
    validator.assert_called_once_with(jobs["create-child"], jobs, "old-epoch", "synthetic-instance")
    assert jobs == before
    assert_invalid(timing.validate_references, parent, jobs, "live-epoch", "synthetic-instance")
    assert_invalid(timing.validate_references, parent, jobs, "old-epoch", "new-instance")


@pytest.mark.parametrize("change", ["missing-child", "missing-cap", "cap-failed", "cap-shape",
                                     "child-wire", "permit", "child-request", "child-epoch",
                                     "parent-id", "apply-id", "obs-id", "other-reservation"])
def test_references_reject_missing_forged_and_conflicting_records(change):
    parent = parent_job()
    jobs = references(parent)
    if change == "missing-child":
        del jobs["create-child"]
    elif change == "missing-cap":
        del jobs["cap"]
    elif change == "cap-failed":
        jobs["cap"]["response"] = bridge.error("sdk_error")
    elif change == "cap-shape":
        jobs["cap"]["response"] = None
    elif change == "child-wire":
        jobs["create-child"] = timing.compiled_job(parent)["create"]
    elif change == "permit":
        jobs["create-child"]["permit"]["operations"] = ["create", "delete"]
    elif change == "child-request":
        child = jobs["create-child"]
        child["name"] += "-different"
        child["request"]["name"] = child["name"]
        child["fingerprint"] = bridge.digest(child["request"])
    elif change == "child-epoch":
        jobs["create-child"]["server_epoch"] = "different"
    elif change == "parent-id":
        jobs["parent"] = jobs["cap"] | {"request_id": "parent"}
    elif change in {"apply-id", "obs-id"}:
        key = "apply-child" if change == "apply-id" else "observe"
        jobs[key] = jobs["cap"] | {"request_id": key}
    else:
        other = parent_job()
        other["request_id"] = "other-parent"
        other["create"]["request_id"] = "other-create"
        other["create_job"]["request_id"] = "other-create"
        other["create_job"]["request"]["request_id"] = "other-create"
        other["create_job"]["fingerprint"] = bridge.digest(other["create_job"]["request"])
        refresh_request(other)
        jobs["other-parent"] = other
    assert_invalid(timing.validate_references, parent, jobs, "old-epoch", "synthetic-instance")


def test_actual_b1_tombstone_must_match_returned_child_result():
    parent = prepared()
    parent.update(state="done", response=outcome(parent))
    jobs = references(parent)
    assert_invalid(timing.validate_references, parent, jobs, "old-epoch", "synthetic-instance")
    child = jobs["create-child"]
    child.update(state="done", claimed=True,
                 response=deepcopy(parent["response"]["timing_probe"]["create_result"]))
    timing.validate_references(parent, jobs, "old-epoch", "synthetic-instance")
    child["response"]["write_probe"]["after"]["settings"]["Other"] = True
    assert_invalid(timing.validate_references, parent, jobs, "old-epoch", "synthetic-instance")


def test_real_b1_origin_chain_not_timing_parent_projection():
    parent = parent_job()
    parent["create"]["origin_request_id"] = "origin"
    parent["create_job"]["origin_request_id"] = "origin"
    parent["create_job"]["request"] = deepcopy(parent["create"])
    parent["create_job"]["fingerprint"] = bridge.digest(parent["create"])
    refresh_request(parent)
    jobs = references(parent)
    origin_parent = parent_job()
    origin_parent["create"]["request_id"] = "origin"
    origin = record(origin_parent["create"])
    origin["permit"] = deepcopy(parent["create_job"]["permit"])
    origin.update(state="done", claimed=True, response=create_result(origin_parent))
    jobs["origin"] = origin
    timing.validate_references(parent, jobs, "old-epoch", "synthetic-instance")
    jobs["origin"] = parent | {"request_id": "origin"}
    assert_invalid(timing.validate_references, parent, jobs, "old-epoch", "synthetic-instance")


@pytest.mark.parametrize("placement", sorted(timing.PLACEMENTS))
def test_full_success_preserves_opaque_and_original_nested_shapes(placement):
    parent = prepared(placement)
    result = outcome(parent)
    before = deepcopy(result)
    assert timing.validate_result(parent, result) is result
    assert result == before
    assert "may_have_written" not in result["timing_probe"]["apply_result"]
    parent.update(state="done", response=result)
    timing.validate_job(parent)


@pytest.mark.parametrize("placement", sorted(timing.PLACEMENTS))
@pytest.mark.parametrize("projected", [False, True], ids=["legacy-p8", "observed"])
def test_full_native_snapshot_projection_keeps_p8_modes_curves_and_raw_settings(
    placement, projected
):
    baseline = snapshot()
    baseline["settings"].update({
        "CameraProfile": "Vendor Profile",
        "Look": {"Name": "Vendor Look", "Amount": 1, "flag": False},
        "ConvertToGrayscale": False, "LensProfileEnable": 1, "ProcessVersion": "15.0",
        "ToneCurvePV2012": [0, 0, 255, 255], "CropTop": 0.125,
    })
    baseline["params"] = current_params(baseline["settings"])
    if projected:
        baseline["profile_observations"] = profile_observations(baseline["settings"])
    original = deepcopy(baseline)
    parent = parent_job(placement, baseline=baseline)
    timing.validate_job(parent)
    parent.update(state="claimed", claimed=True, backup_path="/synthetic/backup.json",
                  timing_deadline=180.0)
    result = outcome(parent)
    timing.validate_result(parent, result)
    after = result["timing_probe"]["apply_result"]["snapshot"]
    assert b1.wire_equal(after, baseline | {
        "settings": baseline["settings"] | {"Exposure2012": 2},
        "params": baseline["params"] | {"Exposure2012": 2}, "expected_token": "next-token"})
    assert b1.wire_equal(baseline, original) and b1.wire_equal(parent["baseline"], original)
    assert "Look" not in after["params"]
    # Read compatibility must not expand the timing probe's scalar-only writes.
    for name in ("CameraProfile", "Look", "ConvertToGrayscale", "ToneCurvePV2012"):
        body = request(placement)
        body["apply"]["params"] = {name: deepcopy(baseline["settings"][name])}
        assert_invalid(timing.validate_request, body)
    for name, value in (("CameraProfile", False), ("ConvertToGrayscale", 0),
                        ("LensProfileEnable", True), ("ToneCurvePV2012", [False, 0, 255, 255])):
        forged = deepcopy(parent)
        forged["baseline"]["params"][name] = value
        assert_invalid(timing.validate_job, forged)


@pytest.mark.parametrize("location", ["baseline", "result"])
@pytest.mark.parametrize(
    "mutation", ["bool-number", "flag-number", "invented", "readonly", "extra"]
)
def test_profile_projection_must_match_full_raw_settings(location, mutation):
    baseline = snapshot()
    baseline["settings"]["Look"] = {"Name": "Vendor Look", "Amount": 1, "flag": False}
    baseline["profile_observations"] = profile_observations(baseline["settings"])
    parent = parent_job(baseline=baseline)
    parent.update(state="claimed", claimed=True, backup_path="/synthetic/backup.json")
    result = outcome(parent)
    target = (parent["baseline"] if location == "baseline"
              else result["timing_probe"]["apply_result"]["snapshot"])
    observed = target["profile_observations"]
    if mutation == "bool-number":
        observed["Look"]["value"]["Amount"] = True
    elif mutation == "flag-number":
        observed["Look"]["value"]["flag"] = 0
    elif mutation == "invented":
        observed["CameraProfile"] = {"status": "available", "value": "Invented Profile"}
    elif mutation == "readonly":
        observed["read_only"] = 1
    else:
        observed["extra"] = False
    if location == "baseline":
        assert_invalid(timing.validate_job, parent)
    else:
        assert_invalid(timing.validate_result, parent, result)


@pytest.mark.parametrize("member", bridge.PROBE_METHODS)
@pytest.mark.parametrize("kind", sorted(bridge.PROBE_MEMBER_TYPES))
def test_observation_all_six_members_keep_a_failure_contract(member, kind):
    parent = prepared()
    result = outcome(parent)
    observed = observation_result(parent, member=member, kind=kind)
    result["timing_probe"]["observation_result"] = observed
    result.update(ok=observed["ok"], code=observed["code"])
    timing.validate_result(parent, result)


@pytest.mark.parametrize("placement", sorted(timing.PLACEMENTS))
@pytest.mark.parametrize("phase", ["apply", "create", "observation"])
def test_failure_priority_and_original_codes(placement, phase):
    parent = prepared(placement)
    result = outcome(parent)
    probe = result["timing_probe"]
    if phase == "apply":
        probe["apply_result"] = bridge.error("readback_mismatch", True, readback_mismatches={
            "Exposure2012": {"expected": 2, "actual": 1}})
    if phase in {"apply", "create"}:
        probe["create_result"] = create_result(parent, fail=True)
    probe["observation_result"] = observation_result(parent, call_error=True)
    result.update(ok=False, code={
        "apply": "readback_mismatch", "create": "snapshot_write_probe_failed",
        "observation": "snapshot_probe_failed"}[phase])
    timing.validate_result(parent, result)
    assert_invalid(timing.validate_result, parent, result | {"code": "sdk_error"})


@pytest.mark.parametrize("placement,stage", [
    (placement, stage) for placement in sorted(timing.PLACEMENTS)
    for stage in ("apply", "create", "observation")
    if placement != "same_task" or stage != "create"])
def test_teardown_failure_retains_success_children_without_claiming_exit(placement, stage):
    parent = prepared(placement)
    result = outcome(parent)
    names = full_names(placement)
    cut = names.index(stage + "_task_exit_observed")
    result.update(ok=False, code="snapshot_timing_probe_failed")
    probe = result["timing_probe"]
    probe["events"] = events(names[:cut])
    if stage == "apply" and placement == "after_task_exit":
        probe["create_result"] = None
    if stage != "observation":
        probe["observation_result"] = None
    timing.validate_result(parent, result)
    assert_invalid(timing.validate_result, parent, result | {"ok": True, "code": "ok"})


@pytest.mark.parametrize("placement", sorted(timing.PLACEMENTS))
def test_every_legal_prefix_and_null_children(placement):
    parent = prepared(placement)
    names = full_names(placement)
    for end in range(len(names)):
        prefix = names[:end]
        result = stopped(parent, prefix, written="setters_finished" in prefix)
        probe = result["timing_probe"]
        if "apply_returned" in prefix:
            probe["apply_result"] = apply_result(parent)
        if "create_finished" in prefix:
            probe["create_result"] = create_result(parent)
        if "observation_returned" in prefix:
            probe["observation_result"] = observation_result(parent)
        timing.validate_result(parent, result)
        assert_invalid(timing.validate_result, parent, result | {"ok": True, "code": "ok"})


@pytest.mark.parametrize("placement", sorted(timing.PLACEMENTS))
def test_null_started_unfinished_create_cannot_be_success(placement):
    parent = prepared(placement)
    result = outcome(parent)
    probe = result["timing_probe"]
    probe["create_result"] = None
    probe["events"] = [e for e in probe["events"] if e["event"] != "create_finished"]
    result.update(ok=False, code="snapshot_timing_probe_failed")
    timing.validate_result(parent, result)
    assert_invalid(timing.validate_result, parent, result | {"ok": True, "code": "ok"})


@pytest.mark.parametrize("code", ["sdk_error", "stale_token", "backup_failed", "invalid_params",
                                  "raw_vc_controller_write_blocked"])
@pytest.mark.parametrize("setters", [False, True])
def test_apply_failure_skips_after_create_and_keeps_observation(code, setters):
    parent = prepared()
    result = stopped(parent, PREFLIGHT + ["apply_task_started"]
                     + (["setters_finished"] if setters else []) + APPLY_END + OBSERVE,
                     code=code, written=setters)
    result["timing_probe"].update(apply_result=bridge.error(code, setters),
                                  observation_result=observation_result(parent))
    if setters and code == "raw_vc_controller_write_blocked":
        assert_invalid(timing.validate_result, parent, result)
        return
    timing.validate_result(parent, result)
    result["timing_probe"]["events"] = events(full_names("after_task_exit"))
    result["timing_probe"]["create_result"] = create_result(parent)
    result["may_have_written"] = True
    assert_invalid(timing.validate_result, parent, result)


@pytest.mark.parametrize("placement", sorted(timing.PLACEMENTS))
def test_original_d3_noop_is_evidence_not_timing_success(placement):
    parent = prepared(placement)
    parent["apply"]["params"] = {"Exposure2012": 1}
    refresh_plan(parent)
    result = stopped(parent, PREFLIGHT + ["apply_task_started"] + APPLY_END + OBSERVE)
    result["timing_probe"].update(
        apply_result={"ok": True, "code": "ok", "changed": False,
                      "snapshot": parent["baseline"] | {"expected_token": "new"}},
        observation_result=observation_result(parent))
    timing.validate_result(parent, result)
    assert_invalid(timing.validate_result, parent, result | {"ok": True, "code": "ok"})


@pytest.mark.parametrize("placement", sorted(timing.PLACEMENTS))
def test_event_deletion_permutation_duplicates_and_illegal_names(placement):
    parent = prepared(placement)
    for index in range(len(full_names(placement))):
        result = outcome(parent)
        del result["timing_probe"]["events"][index]
        assert_invalid(timing.validate_result, parent, result)
    for index in range(len(full_names(placement)) - 1):
        names = full_names(placement)
        names[index], names[index + 1] = names[index + 1], names[index]
        result = outcome(parent)
        result["timing_probe"]["events"] = events(names)
        assert_invalid(timing.validate_result, parent, result)
    for name in ("preflight_started", "create_task_started", "setters_finished", "sleep", "yield"):
        result = outcome(parent)
        result["timing_probe"]["events"].append({"event": name, "at": 100})
        assert_invalid(timing.validate_result, parent, result)


@pytest.mark.parametrize("value", [None, True, False, "1", float("nan"), float("inf"),
                                   9007199254740992, -9007199254740992])
def test_event_safe_numbers_and_monotonicity(value):
    parent = prepared()
    result = outcome(parent)
    result["timing_probe"]["events"][0]["at"] = value
    assert_invalid(timing.validate_result, parent, result)


def test_events_exact_members_array_budget_equal_timestamps():
    parent = prepared()
    result = outcome(parent)
    for event in result["timing_probe"]["events"]:
        event["at"] = -9007199254740991
    timing.validate_result(parent, result)
    result["timing_probe"]["events"][0]["extra"] = False
    assert_invalid(timing.validate_result, parent, result)
    for value in ({}, None, events(["preflight_started"] * 17)):
        result = outcome(parent)
        result["timing_probe"]["events"] = value
        assert_invalid(timing.validate_result, parent, result)
    result = outcome(parent)
    result["timing_probe"]["events"][1]["at"] = -1
    assert_invalid(timing.validate_result, parent, result)


def test_result_and_echo_exact_fields():
    parent = prepared()
    for key in timing.RESULT_FIELDS:
        result = outcome(parent)
        del result[key]
        assert_invalid(timing.validate_result, parent, result)
    for key in timing.TIMING_FIELDS:
        result = outcome(parent)
        del result["timing_probe"][key]
        assert_invalid(timing.validate_result, parent, result)
    for path in [(), ("timing_probe",)]:
        result = outcome(parent)
        set_at(result, (*path, "extra"), True)
        assert_invalid(timing.validate_result, parent, result)


@pytest.mark.parametrize("path,value", [
    (("ok",), 1), (("code",), "untrusted_sdk_message"), (("may_have_written",), 1),
    (("may_have_written",), False), (("timing_probe", "content_verified"), True),
    (("timing_probe", "catalog_verified"), 0), (("timing_probe", "phase"), "signature"),
    (("timing_probe", "target", "photo_id"), "other"),
    (("timing_probe", "placement"), "same_task"),
    (("timing_probe", "apply_request_id"), "other"),
    (("timing_probe", "create_request_id"), "cap"),
    (("timing_probe", "observation_request_id"), "apply-child"),
    (("timing_probe", "apply_result", "changed"), 1),
    (("timing_probe", "apply_result", "sdk_verified"), 1),
    (("timing_probe", "apply_result", "history_verified"), True),
    (("timing_probe", "apply_result", "preview_verified"), 0),
    (("timing_probe", "apply_result", "source", "photo_id"), "master"),
    (("timing_probe", "apply_result", "snapshot", "photo_id"), "new-copy"),
    (("timing_probe", "apply_result", "snapshot", "copy_name"), "different"),
    (("timing_probe", "apply_result", "snapshot", "is_virtual_copy"), 1),
    (("timing_probe", "apply_result", "snapshot", "instance_id"), "foreign"),
    (("timing_probe", "apply_result", "snapshot", "params", "Exposure2012"), True),
    (("timing_probe", "apply_result", "snapshot", "settings", "Exposure2012"), 1),
    (("timing_probe", "apply_result", "backup_path"), "/other.json"),
    (("timing_probe", "apply_result", "may_have_written"), True),
    (("timing_probe", "apply_result", "evidence"), {}),
    (("timing_probe", "create_result", "may_have_written"), 1),
    (("timing_probe", "create_result", "write_probe", "call", "arguments", 1, "value"), 0),
    (("timing_probe", "create_result", "write_probe", "task_completed_at"), 1),
    (("timing_probe", "observation_result", "may_have_written"), True),
    (("timing_probe", "observation_result", "probe", "content_verified"), True),
])
def test_results_strict_shapes_flags_identities_and_readbacks(path, value):
    parent = prepared()
    result = outcome(parent)
    set_at(result, path, value)
    assert_invalid(timing.validate_result, parent, result)


def test_white_balance_supporting_goals_and_lua_numeric_equivalence():
    parent = prepared()
    parent["apply"]["params"] = {"Temp": 6000}
    refresh_plan(parent)
    result = outcome(parent)
    timing.validate_result(parent, result)
    result["timing_probe"]["apply_result"]["snapshot"]["settings"]["Tint"] = 1
    result["timing_probe"]["apply_result"]["snapshot"]["params"]["Tint"] = 1
    assert_invalid(timing.validate_result, parent, result)
    parent = prepared()
    parent["create"]["call"]["arguments"][2]["value"] = 1.0
    parent["create_job"]["request"]["call"]["arguments"][2]["value"] = 1.0
    parent["create_job"]["call"]["arguments"][2]["value"] = 1.0
    parent["create_job"]["fingerprint"] = bridge.digest(parent["create_job"]["request"])
    refresh_request(parent)
    result = outcome(parent)
    result["timing_probe"]["create_result"]["write_probe"]["call"]["arguments"][2]["value"] = 1
    timing.validate_result(parent, result)


@pytest.mark.parametrize("actual", [None, False, "not numeric", 1])
def test_readback_diagnostics_preserve_code_and_scalar_actual(actual):
    parent = prepared()
    result = outcome(parent)
    result.update(ok=False, code="readback_mismatch")
    result["timing_probe"]["apply_result"] = bridge.error(
        "readback_mismatch", True, readback_mismatches={"Exposure2012": {"expected": 2,
                                                                        "actual": actual}})
    original = deepcopy(result)
    timing.validate_result(parent, result)
    assert result == original
    result["timing_probe"]["apply_result"]["readback_mismatches"]["Exposure2012"]["expected"] = 3
    assert_invalid(timing.validate_result, parent, result)


def test_bare_faults_uncertainty_and_raw_apply_only():
    parent = prepared()
    for code in timing.ERRORS | {"result_invalid", "cancelled", "sdk_error", "replay_limit"}:
        for written in (False, True):
            timing.validate_result(parent, bridge.error(code, written))
    timing.validate_result(parent, bridge.error("unknown_outcome", True),
                           errors={"unknown_outcome"})
    assert_invalid(timing.validate_result, parent, bridge.error("unknown_outcome"),
                   errors={"unknown_outcome"})
    for phase in (None, "create", "observation"):
        result = bridge.error("raw_vc_controller_write_blocked")
        if phase:
            result = outcome(parent)
            result.update(ok=False, code="raw_vc_controller_write_blocked")
            result["timing_probe"][phase + "_result"] = bridge.error(result["code"])
        assert_invalid(timing.validate_result, parent, result)


@pytest.mark.parametrize("placement", sorted(timing.PLACEMENTS))
def test_write_evidence_cannot_be_downgraded_or_coerced(placement):
    parent = prepared(placement)
    result = stopped(parent, APPLY_START, written=True)
    timing.validate_result(parent, result)
    for value in (False, 0, 1, None, "true"):
        assert_invalid(timing.validate_result, parent, result | {"may_have_written": value})
    result = stopped(parent, PREFLIGHT, written=True)
    # Conservative unknown is retained even when the event prefix proves no setter.
    assert timing.validate_result(parent, result)["may_have_written"] is True


@pytest.mark.parametrize("mode", ["aggregate-bytes", "aggregate-depth", "unsafe-number", "cycle",
                                  "surrogate", "non-string-key", "non-json"])
def test_full_wire_budget_rejects_without_truncation(mode):
    parent = prepared()
    result = outcome(parent)
    apply_settings = result["timing_probe"]["apply_result"]["snapshot"]["settings"]
    if mode == "aggregate-bytes":
        apply_settings["large"] = "x" * 530000
        result["timing_probe"]["observation_result"]["probe"]["settings"]["large"] = "y" * 530000
        b1.wire(result["timing_probe"]["apply_result"])
        b1.wire(result["timing_probe"]["observation_result"])
    elif mode == "aggregate-depth":
        value = None
        for _ in range(bridge.WIRE_DEPTH - 4):
            value = {"next": value}
        apply_settings["deep"] = value
        b1.wire(result["timing_probe"]["apply_result"])
    elif mode == "unsafe-number":
        apply_settings["opaque"] = 9007199254740992
    elif mode == "cycle":
        apply_settings["cycle"] = result
    elif mode == "surrogate":
        apply_settings["opaque"] = "\ud800"
    elif mode == "non-string-key":
        apply_settings[1] = "one"
    else:
        apply_settings["opaque"] = object()
    assert_invalid(timing.validate_result, parent, result)
    assert "settings" in result["timing_probe"]["apply_result"]["snapshot"]


@pytest.mark.parametrize("action", [timing.ACTION, "result"])
def test_client_structural_validation_and_filepolicy(client, action):
    parent = prepared()
    payload = public(parent, outcome(parent))
    original = deepcopy(payload)
    assert timing.client_response(client, action, arguments(parent, action), payload) is payload
    assert payload == original and "request" not in payload
    calls = client.path_check.call_args_list
    assert calls[-2].args == (client.policy, TARGET["catalog_id"], {".lrcat"})
    assert calls[-1].args == (client.policy, TARGET["path"], bridge.PHOTO_TYPES)
    client.path_check.side_effect = bridge.Failure("forbidden")
    assert_invalid(timing.client_response, client, action, arguments(parent, action), payload)


def test_client_lookup_never_guesses_missing_params_baseline_or_copy_name(client):
    parent = prepared()
    payload = public(parent, outcome(parent))
    snap = payload["timing_probe"]["apply_result"]["snapshot"]
    snap["settings"]["Exposure2012"] = snap["params"]["Exposure2012"] = 3
    snap["copy_name"] = "another observed name"
    timing.client_response(client, "result", arguments(parent, "result"), payload)
    assert_invalid(timing.client_response, client, timing.ACTION, arguments(parent, timing.ACTION),
                   payload)
    assert_invalid(timing.validate_result, parent, {k: payload[k] for k in
                   timing.RESULT_FIELDS | {"timing_probe"}})


@pytest.mark.parametrize("action", [timing.ACTION, "result"])
def test_recursive_storage_failures_keep_observed_uncertainty(client, action):
    parent = prepared()
    observed = outcome(parent)
    failure = bridge.error("storage_failed", True, durable=False, observed_result=observed)
    failure = public(parent, bridge.error("storage_failed", True, durable=False,
                                          observed_result=failure))
    original = deepcopy(failure)
    timing.client_response(client, action, arguments(parent, action), failure)
    assert failure == original and failure["may_have_written"] is True
    assert_invalid(timing.client_response, client, action, arguments(parent, action),
                   failure | {"may_have_written": False})
    observed["timing_probe"]["target"]["photo_id"] = "other"
    assert_invalid(timing.client_response, client, action, arguments(parent, action), failure)


@pytest.mark.parametrize("action", [timing.ACTION, "result"])
def test_client_raw_failure_with_timing_evidence_is_not_generic_apply_preflight(client, action):
    parent = prepared()
    result = stopped(parent, PREFLIGHT + ["apply_task_started"] + APPLY_END + OBSERVE,
                     code="raw_vc_controller_write_blocked")
    result["timing_probe"].update(apply_result=bridge.error(result["code"]),
                                  observation_result=observation_result(parent))
    timing.client_response(client, action, arguments(parent, action), public(parent, result))
    failure = public(parent, bridge.error("storage_failed", True, durable=False,
                                          observed_result=result))
    timing.client_response(client, action, arguments(parent, action), failure)


@pytest.mark.parametrize("change", ["request", "parent-id", "missing-context", "extra",
                                     "bad-durable", "borrowed-backup", "echo-target", "events"])
def test_client_rejects_forged_structural_evidence(client, change):
    parent = prepared()
    payload = public(parent, outcome(parent))
    if change == "request":
        payload["request"] = parent["request"]
    elif change == "parent-id":
        payload["request_id"] = "other"
    elif change == "missing-context":
        del payload["request_id"]
    elif change == "extra":
        payload["extra"] = True
    elif change == "bad-durable":
        payload["durable"] = False
    elif change == "borrowed-backup":
        payload["backup_path"] = "/other.json"
    elif change == "echo-target":
        payload["timing_probe"]["create_result"]["write_probe"]["target"]["photo_id"] = "other"
    else:
        del payload["timing_probe"]["events"][0]
    assert_invalid(timing.client_response, client, "result", arguments(parent, "result"), payload)


def test_lookup_unknown_has_no_fabricated_evidence_or_permission(client):
    parent = parent_job()
    payload = public(parent, bridge.error("unknown_outcome", True))
    assert timing.client_response(client, "result", arguments(parent, "result"), payload) is payload
    client.path_check.assert_not_called()
    assert_invalid(timing.client_response, client, "result", arguments(parent, "result"),
                   payload | {"may_have_written": False})


# Execute the production module with explicit synthetic phase responses. The
# coroutine scheduler models task death separately from function/context return.
LUA_DRIVER = r"""
package.path = 'plugins/LRDevelopAgent.lrplugin/?.lua;' .. package.path
local Json = require 'Json'
local Timing = require 'SnapshotTimingProbe'
local input = Json.decode(io.read('*a'))
assert(Timing.validateJob(input.job))
local queue, tick, cancelled, halted = {}, 0, false, false
local tasks = {pcall=pcall, canYield=function() return true end}
local mode = input.mode
function tasks.startAsyncTaskWithoutErrorHandler(fn, name)
    if mode == 'schedule' then error('synthetic scheduler failure') end
    queue[#queue+1] = coroutine.create(function() fn(); coroutine.yield() end)
end
function tasks.yield()
    for _, co in ipairs(queue) do
        if coroutine.status(co) ~= 'dead' then assert(coroutine.resume(co)) end
    end
    tick = tick + 0.25
    coroutine.yield()
end
local context = {}
function context.callWithContext(name, fn)
    fn()
    if (mode == 'apply' or mode == 'create' or mode == 'observation')
        and name == 'PalantirTiming-' .. mode then error('synthetic teardown failure') end
    coroutine.yield()
end
local date = {currentTime=function() return tick end}
local api = {}
function api.run(phase, hook)
    if phase == 'preflight' then
        if mode == 'preflight' then
            return {ok=false, code='snapshot_api_unavailable', may_have_written=false}
        end
        return {ok=true, code='ok', may_have_written=false}
    end
    if phase == 'apply' and mode ~= 'noop' and mode ~= 'raw' then hook() end
    if mode == 'clock' and phase == 'create' then tick = -100 end
    return input.responses[phase]
end
function api.cancel() cancelled = true end
function api.finish() end
local host = {tasks=tasks, context=context, date=date, alive=function() return not cancelled end,
              heartbeat=function() end, halt=function() halted=true end}
local result
local supervisor = coroutine.create(function() result = Timing.execute(input.job, api, host) end)
for _=1,256 do
    assert(coroutine.resume(supervisor))
    if coroutine.status(supervisor) == 'dead' then break end
end
assert(result)
io.write(Json.encode({result=result, observation=Timing.observation(input.job), halted=halted}))
"""


@pytest.mark.parametrize("placement", sorted(timing.PLACEMENTS))
@pytest.mark.parametrize("mode", ["success", "readback", "create-failed", "observe-failed", "noop",
                                  "raw", "preflight", "apply", "create", "observation",
                                  "schedule", "clock"])
def test_actual_lua_wire_and_timing_results_with_synthetic_phases(placement, mode, client):
    executable = shutil.which("luajit")
    assert executable, "luajit is required for the offline cross-language contract"
    parent = prepared(placement)
    if mode == "noop":
        parent["apply"]["params"] = {"Exposure2012": 1}
        refresh_plan(parent)
    responses = {"apply": apply_result(parent), "create": create_result(parent),
                 "observation": observation_result(parent)}
    if mode == "readback":
        responses["apply"] = bridge.error("readback_mismatch", True, readback_mismatches={
            "Exposure2012": {"expected": 2, "actual": 1}})
    elif mode == "create-failed":
        responses["create"] = create_result(parent, fail=True)
    elif mode == "observe-failed":
        responses["observation"] = observation_result(parent, call_error=True)
    elif mode == "raw":
        responses["apply"] = bridge.error("raw_vc_controller_write_blocked")
    elif mode == "noop":
        responses["apply"] = {"ok": True, "code": "ok", "changed": False,
                              "snapshot": parent["baseline"] | {"expected_token": "next"}}
    completed = subprocess.run(
        [executable, "-e", LUA_DRIVER], cwd=ROOT,
        input=bridge.encoded({"job": timing.compiled_job(parent), "responses": responses,
                              "mode": mode}), capture_output=True, timeout=10, check=True)
    payload = json.loads(completed.stdout)
    result = payload["result"]
    assert completed.stderr == b""
    assert payload["observation"] == timing.observation_job(parent)
    expected = {
        "success": "ok", "readback": "readback_mismatch",
        "create-failed": "snapshot_write_probe_failed", "observe-failed": "snapshot_probe_failed",
        "noop": "snapshot_timing_probe_failed", "raw": "raw_vc_controller_write_blocked",
        "preflight": "snapshot_api_unavailable", "apply": "snapshot_timing_probe_failed",
        "create": "ok" if placement == "same_task" else "snapshot_timing_probe_failed",
        "observation": "snapshot_timing_probe_failed", "schedule": "snapshot_timing_probe_failed",
        "clock": "result_invalid",
    }
    assert result["code"] == expected[mode], result
    timing.validate_result(parent, result)
    for action in (timing.ACTION, "result"):
        timing.client_response(client, action, arguments(parent, action), public(parent, result))
    if mode == "success":
        assert [e["event"] for e in result["timing_probe"]["events"]] == full_names(placement)
    if mode in {"schedule", "clock"}:
        assert "timing_probe" not in result
    unfinished = mode in {"apply", "observation", "schedule", "clock"} or (
        mode == "create" and placement == "after_task_exit")
    assert timing.lifecycle_unfinished(result) is unfinished


def test_existing_real_bridge_commands_lua_suite_offline():
    # All SDK/files/http functions in this existing fixture are in-memory mocks.
    executable = shutil.which("luajit")
    assert executable, "luajit is required for the offline mock-SDK regression"
    completed = subprocess.run(
        [executable, "tests/lua/test_snapshot_timing_probe.lua"], cwd=ROOT,
        capture_output=True, text=True, timeout=30, check=True)
    assert completed.stderr == ""
    assert "SnapshotTimingProbe:" in completed.stdout and "tests passed" in completed.stdout


@pytest.mark.parametrize("phase", ["apply", "create", "observation"])
@pytest.mark.parametrize("value", [False, 1, [], {}, {"ok": True}])
def test_malformed_nested_results_raise_canonical_failure(phase, value):
    parent = prepared()
    result = outcome(parent)
    result["timing_probe"][phase + "_result"] = value
    assert_invalid(timing.validate_result, parent, result)


@pytest.mark.parametrize("change", ["settings", "timing", "listing", "invocation", "target"])
def test_b1_nested_exact_shape_reused(change):
    parent = prepared()
    result = outcome(parent)
    probe = result["timing_probe"]["create_result"]["write_probe"]
    if change == "settings":
        probe["before"]["settings"] = []
    elif change == "timing":
        probe["timing"]["call_finished"] = 0
    elif change == "listing":
        probe["after"]["listing"]["return_count"] = True
    elif change == "invocation":
        probe["invocation"]["types"][0] = "boolean"
    else:
        probe["target"]["extra"] = False
    assert_invalid(timing.validate_result, parent, result)


def test_instance_character_and_lua_byte_limits_align():
    parent = parent_job()
    for value, valid in (("é" * 100, True), ("x" * 161, False), ("é" * 129, False)):
        parent["instance_id"] = parent["baseline"]["instance_id"] = value
        parent["create_job"]["instance_id"] = value
        if valid:
            timing.validate_job(parent)
            timing.compiled_job(parent)
        else:
            assert_invalid(timing.validate_job, parent)


def test_missing_finishing_events_cannot_precede_later_result_events():
    parent = prepared()
    for phase in ("apply", "create", "observation"):
        result = outcome(parent)
        result.update(ok=False, code="snapshot_timing_probe_failed")
        finish = phase + ("_finished" if phase == "create" else "_returned")
        result["timing_probe"]["events"] = [
            event for event in result["timing_probe"]["events"] if event["event"] != finish]
        assert_invalid(timing.validate_result, parent, result)


def test_result_without_finish_can_only_remain_a_fault_prefix():
    parent = prepared()
    result = stopped(parent, APPLY_START, written=True)
    result["timing_probe"]["apply_result"] = bridge.error("snapshot_timing_probe_failed", True)
    timing.validate_result(parent, result)
    parent = prepared("same_task")
    result = stopped(parent, APPLY_START + ["create_started"], written=True)
    result["code"] = "sdk_error"
    result["timing_probe"]["create_result"] = bridge.error("sdk_error", True)
    timing.validate_result(parent, result)
    assert timing.lifecycle_unfinished(result) is True


@pytest.mark.parametrize("action", [timing.ACTION, "result"])
def test_client_deep_storage_observation_rejected_not_dropped(client, action):
    parent = prepared()
    result = outcome(parent)
    for _ in range(bridge.WIRE_DEPTH):
        result = bridge.error("storage_failed", True, durable=False, observed_result=result)
    assert_invalid(timing.client_response, client, action, arguments(parent, action),
                   public(parent, result))


def test_client_bare_create_failure_does_not_invent_request_fields(client):
    parent = prepared()
    result = outcome(parent)
    result.update(ok=False, code="snapshot_write_probe_gate_required")
    result["timing_probe"]["create_result"] = bridge.error("snapshot_write_probe_gate_required")
    timing.client_response(client, "result", arguments(parent, "result"), public(parent, result))
    assert "request" not in result and result["may_have_written"] is True


@pytest.mark.parametrize("proof", [None, [], {}, {"request_id": "d3-creation"},
                                  {"checksum": "a" * 64},
                                  {"request_id": "d3-creation", "checksum": "a" * 64, "extra": 1}])
def test_ownership_exact_required_object(proof):
    parent = parent_job()
    parent["ownership"] = proof
    assert_invalid(timing.validate_job, parent)


@pytest.mark.parametrize("value", [None, True, 1, "", "a/b", "x" * 81, "é",
                                   "parent", "apply-child", "create-child", "observe", "cap"])
def test_ownership_identifier_cannot_borrow_experiment_or_capability(value):
    parent = parent_job()
    parent["ownership"]["request_id"] = value
    assert_invalid(timing.validate_job, parent)


def test_ownership_identifier_cannot_borrow_b1_origin():
    parent = parent_job()
    parent["create"]["origin_request_id"] = parent["ownership"]["request_id"]
    child = parent["create_job"]
    child["origin_request_id"] = parent["ownership"]["request_id"]
    child["request"] = deepcopy(parent["create"])
    child["fingerprint"] = bridge.digest(child["request"])
    refresh_request(parent)
    assert_invalid(timing.validate_job, parent)


@pytest.mark.parametrize("checksum", [None, True, 1, [], {}, "", "a" * 63, "a" * 65,
                                      "g" * 64, "A" * 64, "a" * 63 + "\n", "é" * 64])
def test_ownership_checksum_is_canonical_sha256_hex(checksum):
    parent = parent_job()
    parent["ownership"]["checksum"] = checksum
    assert_invalid(timing.validate_job, parent)


def test_ownership_is_journal_only_not_public_request_or_wire():
    parent = parent_job()
    assert_invalid(timing.validate_request, parent["request"] | {"ownership": parent["ownership"]})
    assert "ownership" not in timing.compiled_job(parent)
    assert "ownership" not in timing.observation_job(parent)


@pytest.mark.parametrize("mutation", ["deleted", "wrong-checksum", "request-checksum", "changed",
                                      "moved-id", "receipt-only", "renamed-owner"])
def test_ownership_full_immutable_record_never_inferred(mutation):
    parent = parent_job()
    jobs = references(parent)
    rid = parent["ownership"]["request_id"]
    owner = jobs[rid]
    if mutation == "deleted":
        del jobs[rid]
    elif mutation == "wrong-checksum":
        parent["ownership"]["checksum"] = "0" * 64
    elif mutation == "request-checksum":
        parent["ownership"]["checksum"] = bridge.digest(owner["request"])
    elif mutation == "changed":
        owner["response"]["snapshot"]["settings"]["opaque"] = {"new": True}
    elif mutation == "moved-id":
        jobs["different-id"] = jobs.pop(rid)
    elif mutation == "receipt-only":
        jobs[rid] = owner["response"]
    else:
        owner = jobs.pop(rid)
        owner["request_id"] = owner["request"]["request_id"] = "other-owner"
        owner["fingerprint"] = bridge.digest(owner["request"])
        jobs["other-owner"] = owner
    jobs["parent"] = deepcopy(parent)
    timing.validate_job(parent)  # Shape alone does not authorize a referenced record.
    assert_invalid(timing.validate_references, parent, jobs, "old-epoch", "synthetic-instance")


@pytest.mark.parametrize("path,value", [
    (("action",), "work_apply"), (("action",), "mask_create"),
    (("action",), "mask_update"), (("action",), timing.ACTION),
    (("state",), "claimed"), (("claimed",), False), (("claimed",), 1),
    (("instance_id",), "old-instance"), (("server_epoch",), "other-epoch"),
    (("request_id",), "other"), (("protocol",), True),
    (("request", "action"), "work_apply"), (("request", "workflow"), {}),
    (("request", "mask"), {}), (("fingerprint",), "forged"),
    (("workflow",), {}), (("mask",), {}), (("evidence",), {}),
    (("baseline",), None), (("baseline", "photo_id"), "different-source"),
    (("baseline", "expected_token"), "other-token"), (("changes",), {}),
    (("response",), None), (("response", "ok"), False), (("response", "ok"), 1),
    (("response", "changed"), False), (("response", "changed"), 1),
    (("response", "source", "photo_id"), "different-source"),
    (("response", "source", "extra"), True), (("response", "snapshot", "photo_id"), "master"),
    (("response", "snapshot", "catalog_id"), "/synthetic/other.lrcat"),
    (("response", "snapshot", "path"), "/synthetic/other.jpg"),
    (("response", "snapshot", "is_virtual_copy"), False),
    (("response", "snapshot", "is_virtual_copy"), 1),
    (("response", "snapshot", "instance_id"), "other-instance"),
    (("response", "snapshot", "params", "Exposure2012"), 0),
    (("response", "sdk_verified"), False), (("response", "history_verified"), True),
    (("response", "preview_verified"), True), (("response", "backup_path"), "/other.json"),
    (("response", "evidence"), {}), (("response", "mask"), {}),
])
def test_pinned_owner_still_requires_successful_plain_d3_creation(path, value):
    parent = parent_job()
    jobs = references(parent)
    owner = jobs[parent["ownership"]["request_id"]]
    set_at(owner, path, value)
    # Re-pin the changed bytes: checksum consistency alone must never confer ownership.
    parent["ownership"]["checksum"] = bridge.digest(owner)
    jobs["parent"] = deepcopy(parent)
    assert_invalid(timing.validate_references, parent, jobs, "old-epoch", "synthetic-instance")


def test_owner_continuation_is_not_creation_even_with_consistent_source():
    parent = parent_job()
    jobs = references(parent)
    owner = jobs[parent["ownership"]["request_id"]]
    owner["baseline"]["photo_id"] = parent["target"]["photo_id"]
    owner["baseline"]["is_virtual_copy"] = True
    owner["target"] = bridge.target_of(owner["baseline"])
    owner["response"]["source"] = deepcopy(owner["target"])
    parent["ownership"]["checksum"] = bridge.digest(owner)
    jobs["parent"] = deepcopy(parent)
    assert_invalid(timing.validate_references, parent, jobs, "old-epoch", "synthetic-instance")


def test_parent_ownership_binding_must_equal_durable_parent():
    parent = parent_job()
    jobs = references(parent)
    other = deepcopy(jobs["d3-creation"])
    other["request_id"] = other["request"]["request_id"] = "different-creation"
    other["fingerprint"] = bridge.digest(other["request"])
    jobs[other["request_id"]] = other
    jobs["parent"]["ownership"] = {"request_id": other["request_id"],
                                    "checksum": bridge.digest(other)}
    assert_invalid(timing.validate_references, parent, jobs, "old-epoch", "synthetic-instance")


@pytest.mark.parametrize("state", ["queued", "claimed", "done", "unknown", "expired"])
def test_ownership_is_fail_closed_for_every_historical_state(state):
    parent = parent_job()
    parent.update(state=state, claimed=state in {"claimed", "done", "unknown"})
    if state == "done":
        parent["response"] = bridge.error("sdk_error")
    elif state in {"unknown", "expired"}:
        parent["response"] = bridge.error("unknown_outcome" if state == "unknown" else "expired",
                                          parent["claimed"])
    jobs = references(parent)
    before = deepcopy((parent, jobs))
    timing.validate_references(parent, jobs, "old-epoch", "synthetic-instance")
    assert (parent, jobs) == before
    del jobs["d3-creation"]
    assert_invalid(timing.validate_references, parent, jobs, "old-epoch", "synthetic-instance")


def test_ownership_pins_creation_identity_not_current_settings_or_token():
    parent = parent_job()
    # Several later edits/snapshots can change the baseline while ownership remains historical.
    parent["baseline"]["settings"]["Exposure2012"] = 3
    parent["baseline"]["params"]["Exposure2012"] = 3
    parent["baseline"]["expected_token"] = parent["apply"]["expected_token"] = "later-token"
    refresh_plan(parent)
    timing.validate_references(parent, references(parent), "old-epoch", "synthetic-instance")


def test_unknown_parent_is_always_claimed_and_written_true():
    parent = parent_job()
    parent.update(state="unknown", response=bridge.error("unknown_outcome"))
    assert_invalid(timing.validate_job, parent)
    parent["response"] = bridge.error("unknown_outcome", True)
    assert_invalid(timing.validate_job, parent)
    parent["claimed"] = True
    timing.validate_job(parent)
    parent["response"] = bridge.error("unknown_outcome")
    assert_invalid(timing.validate_job, parent)
    parent.update(state="expired", claimed=False, response=bridge.error("expired"))
    timing.validate_job(parent)


@pytest.mark.parametrize("placement,end", [
    (placement, end) for placement in sorted(timing.PLACEMENTS)
    for end in range(len(full_names(placement)) + 1)])
def test_lifecycle_every_legal_event_prefix_keeps_receipt(placement, end):
    parent = prepared(placement)
    names = full_names(placement)
    prefix = names[:end]
    if end == len(names):
        result = outcome(parent)
    else:
        result = stopped(parent, prefix, written="setters_finished" in prefix)
        probe = result["timing_probe"]
        if "apply_returned" in prefix:
            probe["apply_result"] = apply_result(parent)
        if "create_finished" in prefix:
            probe["create_result"] = create_result(parent)
        if "observation_returned" in prefix:
            probe["observation_result"] = observation_result(parent)
    timing.validate_result(parent, result)
    expected = (prefix == ["preflight_started"] or any(
        phase + "_task_started" in prefix and phase + "_task_exit_observed" not in prefix
        for phase in ("apply", "create", "observation")))
    before = deepcopy(result)
    assert timing.lifecycle_unfinished(result) is expected
    assert result == before
    # Persisting a legal prefix as done must not erase its unfinished lifecycle.
    parent.update(state="done", response=result)
    timing.validate_job(parent)
    assert timing.lifecycle_unfinished(parent["response"]) is expected


@pytest.mark.parametrize("phase", ["apply", "create", "observation"])
@pytest.mark.parametrize("written", [False, True])
def test_lifecycle_each_missing_exit_blocks_even_false_write_flag(phase, written):
    parent = prepared()
    result = outcome(parent)
    result.update(ok=False, code="snapshot_timing_probe_failed", may_have_written=written)
    result["timing_probe"]["events"] = [e for e in result["timing_probe"]["events"]
                                         if e["event"] != phase + "_task_exit_observed"]
    # Lifecycle checks cannot release a slot even for invalid evidence that claims no write.
    assert timing.lifecycle_unfinished(result) is True
    if written and phase == "observation":
        timing.validate_result(parent, result)  # The last missing exit is a legal failure prefix.
    else:
        assert_invalid(timing.validate_result, parent, result)


@pytest.mark.parametrize("written", [False, True])
@pytest.mark.parametrize("last", ["apply_task_started", "setters_finished", "create_started",
                                  "create_finished", "apply_returned"])
def test_same_task_create_completion_never_proves_apply_exit(written, last):
    parent = prepared("same_task")
    names = full_names("same_task")
    result = stopped(parent, names[:names.index(last) + 1], written=written)
    probe = result["timing_probe"]
    if last in {"create_finished", "apply_returned"}:
        probe["create_result"] = create_result(parent)
    if last == "apply_returned":
        probe["apply_result"] = bridge.error("sdk_error", True)
        result["code"] = "sdk_error"
    assert timing.lifecycle_unfinished(result) is True
    if written or last == "apply_task_started":
        timing.validate_result(parent, result)
    else:
        assert_invalid(timing.validate_result, parent, result)


@pytest.mark.parametrize("prefix", [
    ["preflight_started"], PREFLIGHT + ["apply_task_started"],
    PREFLIGHT + ["apply_task_started"] + APPLY_END + ["observation_task_started"],
    PREFLIGHT + ["apply_task_started"] + APPLY_END + OBSERVE[:2],
])
def test_readonly_unfinished_prefixes_still_block(prefix):
    parent = prepared()
    result = stopped(parent, prefix)
    if "apply_returned" in prefix:
        result["code"] = "stale_token"
        result["timing_probe"]["apply_result"] = bridge.error("stale_token")
    if "observation_returned" in prefix:
        result["timing_probe"]["observation_result"] = observation_result(parent)
    timing.validate_result(parent, result)
    assert result["may_have_written"] is False
    assert timing.lifecycle_unfinished(result) is True


@pytest.mark.parametrize("placement", sorted(timing.PLACEMENTS))
@pytest.mark.parametrize("phase", ["apply", "create", "observation"])
def test_all_task_exits_allow_completed_failure_lifecycle(placement, phase):
    parent = prepared(placement)
    result = outcome(parent)
    if phase == "apply":
        result["timing_probe"]["apply_result"] = bridge.error("readback_mismatch", True)
        code = "readback_mismatch"
    elif phase == "create":
        result["timing_probe"]["create_result"] = create_result(parent, fail=True)
        code = "snapshot_write_probe_failed"
    else:
        result["timing_probe"]["observation_result"] = observation_result(parent, call_error=True)
        code = "snapshot_probe_failed"
    result.update(ok=False, code=code)
    timing.validate_result(parent, result)
    assert timing.lifecycle_unfinished(result) is False


@pytest.mark.parametrize("written", [False, True])
def test_completed_apply_failure_skipping_create_has_finished_lifecycle(written):
    parent = prepared()
    result = stopped(parent, PREFLIGHT + ["apply_task_started"] + APPLY_END + OBSERVE,
                     code="sdk_error", written=written)
    result["timing_probe"].update(apply_result=bridge.error("sdk_error", written),
                                  observation_result=observation_result(parent))
    timing.validate_result(parent, result)
    assert timing.lifecycle_unfinished(result) is False


@pytest.mark.parametrize("code", sorted(timing.ERRORS | {"sdk_error", "result_invalid",
                                                       "unknown_outcome", "bridge_timeout"}))
@pytest.mark.parametrize("written", [False, True])
def test_bare_uncertain_failures_block_without_invented_exit(code, written):
    result = bridge.error(code, written)
    original = deepcopy(result)
    assert timing.lifecycle_unfinished(result) is written
    assert result == original


def test_empty_and_preflight_completed_lifecycle_boundaries():
    assert timing.lifecycle_unfinished({}) is False  # No receipt, not proof of a task start.
    parent = prepared()
    for written in (False, True):
        result = stopped(parent, written=written)
        timing.validate_result(parent, result)
        assert timing.lifecycle_unfinished(result) is written
        result = stopped(parent, PREFLIGHT, code="snapshot_api_unavailable", written=written)
        timing.validate_result(parent, result)
        assert timing.lifecycle_unfinished(result) is False


@pytest.mark.parametrize("result", [
    None, False, [], {"ok": False}, {"ok": False, "may_have_written": 0},
    {"timing_probe": None}, {"timing_probe": {}}, {"timing_probe": {"events": {}}},
    {"timing_probe": {"events": [None]}},
    {"timing_probe": {"events": [{"event": [], "at": 1}]}},
    {"timing_probe": {"events": [{"event": "apply_task_started", "at": False}]}},
    {"timing_probe": {"events": events(["apply_task_exit_observed", "apply_task_started"])}},
    {"timing_probe": {"events": events(["apply_task_started"] * 17)}},
])
def test_malformed_lifecycle_evidence_never_releases_exclusion(result):
    assert timing.lifecycle_unfinished(result) is True


@pytest.mark.parametrize("placement", sorted(timing.PLACEMENTS))
@pytest.mark.parametrize("code", sorted(
    (bridge.WORKER_ERRORS | b1.ERRORS) - bridge.APPLY_PREFLIGHT_ERRORS
    - (bridge.PROBE_ERRORS - {"snapshot_api_unavailable"})))
def test_create_all_original_b1_worker_errors_stay_legal(placement, code, client):
    parent = prepared(placement)
    result = outcome(parent)
    result.update(ok=False, code=code)
    child = bridge.error(code)
    result["timing_probe"]["create_result"] = child
    before = deepcopy(result)
    assert b1.validate_result(parent["create"], child) is child
    assert timing.validate_result(parent, result) is result
    for action in (timing.ACTION, "result"):
        timing.client_response(client, action, arguments(parent, action), public(parent, result))
    assert timing.lifecycle_unfinished(result) is False
    assert result == before


@pytest.mark.parametrize("code", sorted(
    (bridge.KNOWN_ERRORS | timing.ERRORS) - (bridge.WORKER_ERRORS | b1.ERRORS)
    | bridge.APPLY_PREFLIGHT_ERRORS | (bridge.PROBE_ERRORS - {"snapshot_api_unavailable"})))
@pytest.mark.parametrize("placement", sorted(timing.PLACEMENTS))
def test_create_rejects_parent_client_and_non_b1_codes_even_with_override(
        code, placement, client):
    parent = prepared(placement)
    result = outcome(parent)
    result.update(ok=False, code=code)
    result["timing_probe"]["create_result"] = bridge.error(code, True)
    assert_invalid(b1.validate_result, parent["create"], result["timing_probe"]["create_result"])
    assert_invalid(timing.validate_result, parent, result)
    assert_invalid(timing.validate_result, parent, result,
                   errors=bridge.KNOWN_ERRORS | b1.ERRORS | timing.ERRORS)
    for action in (timing.ACTION, "result"):
        assert_invalid(timing.client_response, client, action, arguments(parent, action),
                       public(parent, result))
        wrapped = bridge.error("storage_failed", True, durable=False, observed_result=result)
        assert_invalid(timing.client_response, client, action, arguments(parent, action),
                       public(parent, wrapped))


@pytest.mark.parametrize("placement", sorted(timing.PLACEMENTS))
@pytest.mark.parametrize("code", sorted(timing.ERRORS))
def test_timing_only_create_error_is_rejected_even_in_legal_fault_prefix(placement, code):
    parent = prepared(placement)
    names = full_names(placement)
    result = stopped(parent, names[:names.index("create_started") + 1], code=code, written=True)
    if placement == "after_task_exit":
        result["timing_probe"]["apply_result"] = apply_result(parent)
    result["timing_probe"]["create_result"] = bridge.error(code, True)
    assert_invalid(timing.validate_result, parent, result)
    # Original B1 errors retain that very same incomplete event evidence.
    for original in ("ownership_lost", "sdk_error"):
        result["code"] = original
        result["timing_probe"]["create_result"] = bridge.error(original, True)
        timing.validate_result(parent, result)
        assert timing.lifecycle_unfinished(result) is True


def test_outer_errors_override_may_only_restrict_nested_b1_errors():
    parent = prepared()
    result = outcome(parent)
    result.update(ok=False, code="ownership_lost")
    result["timing_probe"]["create_result"] = bridge.error("ownership_lost")
    timing.validate_result(parent, result, errors={"ownership_lost"})
    assert_invalid(timing.validate_result, parent, result, errors={"sdk_error"})


def test_noop_plan_cannot_be_forged_by_removing_changes():
    parent = prepared()
    parent["changes"] = {}
    assert_invalid(timing.validate_job, parent)
    result = stopped(parent, PREFLIGHT + ["apply_task_started"] + APPLY_END + OBSERVE)
    result["timing_probe"].update(
        apply_result={"ok": True, "code": "ok", "changed": False,
                      "snapshot": parent["baseline"] | {"expected_token": "new"}},
        observation_result=observation_result(parent))
    assert_invalid(timing.validate_result, parent, result)
