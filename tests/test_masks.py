"""Native mask contract tests; no Lightroom, GUI, network or host assumptions."""

import copy
import re
from pathlib import Path
from types import SimpleNamespace

import jsonschema
import pytest
from test_bridge import INSTANCE, snapshot

from palantir_mcp import bridge, masks

REPOSITORY = Path(__file__).resolve().parents[1]
# Synthetic storage-unit targets, not UI recommendations or real-host evidence.
NATIVE_TARGETS = {"mask_create": 0.125, "mask_update": -0.0625}


def capabilities(present=True):
    return {"lr_version": "14.3 fixture", "api_present": present, "host_verified": False,
            "types": {kind: {"status": "unprobed" if present else "unsupported",
                              "reason": "Host unverified."} for kind in masks.MASK_TYPES}}


def group(identifier="old"):
    return {"CorrectionSyncID": identifier, "CorrectionName": "Existing",
            "LocalExposure2012": .1, "Unknown": {"opaque": [False, None, {}]},
            "CorrectionMasks": [{"What": "Mask/Image", "MaskID": "component-" + identifier,
                                 "MaskDigest": "digest-" + identifier, "WholeImageArea": "0,0,1,1",
                                 "MaskActive": True, "ErrorReason": 0,
                                 "UnknownMask": {"keep": [0, 1, None]}}]}


def baseline(env=None, virtual=False):
    env = env or SimpleNamespace(path="/photos/a.nef")
    result = snapshot(env, virtual=virtual, photo="copy-1" if virtual else "master-1")
    result["settings"][masks.GROUPS] = [group()]
    result["settings"].update(Null=None, Empty=[], UUID="before", HasSettings=True)
    return result


def arguments(before, action="mask_create", rid="mask-1", params=None, spec=None):
    return {"path": before["path"], "request_id": rid, "expected_token": before["expected_token"],
            "params": {"LocalExposure2012": .25} if params is None else params,
            "mask": spec if spec is not None else ({"type": "subject", "name": "Subject"}
                     if action == "mask_create" else {"correction_id": "old", "name": "Updated"})}


def outcome(job, before, backup, *, clone=None, master=None, created_group=None):
    """Synthetic adversarial-test fixture, separate from the real Lua executor tests."""
    after = copy.deepcopy(before)
    create = job["action"] == "mask_create"
    clone = not before["is_virtual_copy"] if clone is None else clone
    if clone:
        after.update(photo_id="new-copy", is_virtual_copy=True,
                     copy_name="Palantir Work " + job["request_id"])
    after["expected_token"] = "after-" + job["request_id"]
    groups = after["settings"][masks.GROUPS]
    identifier = "new" if create else job["mask"]["correction_id"]
    if create:
        groups.append(group(identifier) if created_group is None else copy.deepcopy(created_group))
    target = next(g for g in groups if g["CorrectionSyncID"] == identifier)
    patched = copy.deepcopy(target)
    patched.update(job["params"])
    if "name" in job["mask"]:
        patched["CorrectionName"] = job["mask"]["name"]
    patch_needed = not masks._equal(target, patched)
    target.update(patched)
    targets = []
    if create:
        targets.append({"photo_id": after["photo_id"], "is_virtual_copy": True,
                        "operation": "createNewMask", "key": job["mask"]["type"]})
    if patch_needed:
        targets.append({"photo_id": after["photo_id"], "is_virtual_copy": True,
                        "operation": "applyDevelopSettings", "key": masks.GROUPS})
    master = master or (baseline(SimpleNamespace(path=before["path"]))
                        if before["is_virtual_copy"] else before)
    return {"ok": True, "code": "ok", "changed": True, "snapshot": after,
            "source": bridge.target_of(before), "sdk_verified": True,
            "history_verified": False, "preview_verified": False, "backup_path": backup,
            "mask": {"correction_id": identifier, "type": job["mask"].get("type", "existing"),
                     "creation": "verified" if create else "not_requested",
                     "adjustment": "verified", "geometry_ready": True,
                     "panel_verified": False, "coverage_verified": False},
            "evidence": {"master": bridge.target_of(master) | {
                "before": copy.deepcopy(master["settings"]),
                "after": copy.deepcopy(master["settings"])}, "write_targets": targets}}


def contract(action="mask_create", *, before=None, created_group=None, **options):
    before = baseline(virtual=action == "mask_update") if before is None else before
    job = arguments(before, action, **options) | {
        "action": action, "instance_id": INSTANCE, "baseline": before,
        "target": bridge.target_of(before), "backup_path": "/private/before.json"}
    return job, outcome(job, before, job["backup_path"], created_group=created_group)


def native_group(identifier, requested, populated):
    result = group(identifier)
    for index, key in enumerate(masks.LOCAL_PARAMS, 1):
        result.pop(key, None)
        if key == requested:
            result[key] = .375
        elif populated:
            result[key] = index / 64
    result["LocalFuture"] = {"opaque": [False, None, []]}
    result["CorrectionMasks"].append(group(identifier + "-secondary")["CorrectionMasks"][0])
    return result


def single_key_contract(action, key, populated=True):
    before = baseline(virtual=action == "mask_update")
    seed = native_group("new" if action == "mask_create" else "target", key, populated)
    before["settings"][masks.GROUPS] = [native_group("old", key, True),
                                        native_group("other-old", key, False)]
    if action == "mask_update":
        before["settings"][masks.GROUPS].append(copy.deepcopy(seed))
    spec = {"type": "subject"} if action == "mask_create" else {"correction_id": "target"}
    job, result = contract(action, before=before, created_group=seed,
                           params={key: NATIVE_TARGETS[action]}, spec=spec)
    return job, result, seed


def test_lua_local_keys_and_types_are_exact():
    source = (REPOSITORY / "plugins/LRDevelopAgent.lrplugin/NativeMasks.lua").read_text()
    keys = re.search(r"local localKeys = \{(.*?)\n\}", source, re.S)[1]
    assert tuple(re.findall(r"'([^']+)'", keys)) == masks.LOCAL_PARAMS
    kinds = re.search(r"local types = \{(.*?)\n\}", source, re.S)[1]
    assert set(re.findall(r"(\w+)=\{", kinds)) == set(masks.MASK_TYPES)
    assert len(masks.LOCAL_PARAMS) == 16 and len(masks.MASK_TYPES) == 12
    assert isinstance(masks.LOCAL_PARAMS, tuple) and isinstance(masks.MASK_TYPES, tuple)
    lua_tests = (REPOSITORY / "tests/lua/test_native_masks.lua").read_text()
    test_keys = re.search(r"local keys = \{(.*?)\}", lua_tests, re.S)[1]
    assert tuple(re.findall(r"'([^']+)'", test_keys)) == masks.LOCAL_PARAMS
    targets = re.search(r"local nativeTargets = \{([^}]+)\}", lua_tests)[1]
    assert {action: float(value) for action, value in re.findall(
        r"(mask_create|mask_update)=(-?\d+(?:\.\d+)?)", targets)} == NATIVE_TARGETS


def test_native_local_fact_table_matches_lua_python_order_and_targets():
    lines = (REPOSITORY / "docs/native-masks.md").read_text().splitlines()

    def cells(line):
        return [cell.strip().strip("`") for cell in line.strip().strip("|").split("|")]

    header = ["SDK 原生键", "create 离线目标", "update 离线目标", "T7"]
    starts = [index for index, line in enumerate(lines) if cells(line) == header]
    assert len(starts) == 1, "doc/native-masks.md must contain the 16-row native Local fact table"
    start = starts[0]
    separator = cells(lines[start + 1])
    assert len(separator) == 4 and all(re.fullmatch(r":?-{3,}:?", cell) for cell in separator)
    rows = []
    for line in lines[start + 2:]:
        if not line.strip().startswith("|"):
            break
        rows.append(cells(line))
    assert len(rows) == len(masks.LOCAL_PARAMS) == 16
    for row, key in zip(rows, masks.LOCAL_PARAMS, strict=True):
        assert len(row) == 4 and row[0] == key, f"fact table row out of order: {row!r}"
        assert float(row[1]) == NATIVE_TARGETS["mask_create"], key
        assert float(row[2]) == NATIVE_TARGETS["mask_update"], key
        assert row[3], f"missing T7 status for {key}"


@pytest.mark.parametrize("kind", masks.MASK_TYPES)
@pytest.mark.parametrize("value", [0, -.0012345, 123456789.123, 2**53 + 1,
                                   10**300, 1e100, -1e100, -1.7976931348623157e308])
def test_independent_native_units_have_no_invented_range_or_step(kind, value):
    assert masks.validate_spec("create", dict.fromkeys(masks.LOCAL_PARAMS, value),
                               {"type": kind, "name": "主" * 42 + "ab"}) is None


@pytest.mark.parametrize("params", [{}, [], None, {"Exposure2012": 1}, {"LocalUnknown": 1},
    {"LocalExposure2012": True}, {"LocalExposure2012": "1"}, {"LocalExposure2012": None},
    {"LocalExposure2012": float("nan")}, {"LocalTexture": float("inf")},
    {"LocalTexture": 10 ** 400}, {"LocalExposure2012": .1, "Temp": 1}])
def test_invalid_params_reject_whole_patch(params):
    with pytest.raises(bridge.Failure, match="invalid_params"):
        masks.validate_spec("mask_create", params, {"type": "subject"})


@pytest.mark.parametrize("key", masks.LOCAL_PARAMS)
@pytest.mark.parametrize("action", ["mask_create", "mask_update"])
@pytest.mark.parametrize("value", [
    pytest.param(True, id="true"), pytest.param(False, id="false"),
    pytest.param("0.125", id="string"), pytest.param(None, id="null"),
    pytest.param({}, id="object"), pytest.param([], id="array"),
    pytest.param(float("nan"), id="nan"), pytest.param(float("inf"), id="positive-infinity"),
    pytest.param(float("-inf"), id="negative-infinity"), pytest.param(10 ** 400, id="overflow"),
])
def test_single_local_rejects_nonnumeric_or_nonfinite_input(key, action, value):
    params = {key: value}
    spec = {"type": "subject"} if action == "mask_create" else {"correction_id": "old"}
    with pytest.raises(bridge.Failure, match="invalid_params"):
        masks.validate_spec(action, params, spec)
    assert tuple(params) == (key,) and params[key] is value


@pytest.mark.parametrize("name", ["", " ", "\t", "x\n", "x\x00", "x\x7f", "x\x85",
                                  "主" * 43, "a" * 129, "\ud800", None, 1, {}])
def test_names_are_bounded_utf8_no_control_or_coercion(name):
    for action, spec in [("create", {"type": "sky"}), ("update", {"correction_id": "id"})]:
        with pytest.raises(bridge.Failure, match="invalid_job"):
            masks.validate_spec(action, {"LocalExposure2012": 0}, spec | {"name": name})


@pytest.mark.parametrize("action,spec", [("create", {}), ("create", {"type": []}),
    ("create", {"type": "bogus"}), ("create", {"type": "sky", "geometry": {}}),
    ("update", {"correction_id": "a" * 4097}), ("update", {"correction_id": "\n"}),
    ("update", {"correction_id": "id", "type": "sky"}), ("update", []), ([], {})])
def test_spec_keys_and_action_strict(action, spec):
    with pytest.raises(bridge.Failure):
        masks.validate_spec(action, {"LocalTexture": 0}, spec)


@pytest.mark.parametrize("present", [False, True])
def test_capabilities_never_promote_api_presence(present):
    value = capabilities(present)
    assert masks.validate_capabilities(value) is value
    for bad in [value | {"host_verified": True}, value | {"api_present": 1},
                value | {"types": {}}, value | {"lr_version": "界" * 86},
                value | {"extra": 1}]:
        with pytest.raises(bridge.Failure):
            masks.validate_capabilities(bad)
    for change in [{"status": "supported"}, {"status": "unsupported" if present else "unprobed"},
                   {"reason": ""}, {"geometry_ready": True}]:
        bad = copy.deepcopy(value)
        bad["types"]["subject"].update(change)
        with pytest.raises(bridge.Failure):
            masks.validate_capabilities(bad)


BOUNDARY_ENTRIES = (
    *(f"types.{kind}" for kind in masks.MASK_TYPES), "geometry", "range",
    *(f"boolean_operations.{op}" for op in ("Add", "Subtract", "Intersect")),
    "local_params.LocalGrain",
)


@pytest.mark.parametrize("api", [None, False, True])
def test_boundary_distinguishes_api_observation_product_omissions_and_host_evidence(api):
    value = masks.capability_boundary(api)
    assert value["schema_version"] == 2 and value["host_verified"] is False
    assert len(value["types"]) == 12 and set(value["types"]) == set(masks.MASK_TYPES)
    assert len(masks.LOCAL_PARAMS) == 16 and "LocalGrain" not in masks.LOCAL_PARAMS
    assert set(value["boolean_operations"]) == {"Add", "Subtract", "Intersect"}
    assert set(value["local_params"]) == {"LocalGrain"}
    for path in BOUNDARY_ENTRIES:
        entry = value
        for key in path.split("."):
            entry = entry[key]
        assert entry["host_verified"] is False
        expected = "not_expressed"
        if path.startswith("types."):
            expected = ("api_missing" if api is False else "host_unverified"
                        if path.split(".")[1] in masks.AI_TYPES else "not_expressed")
        assert entry["support_state"] == expected
        handoff = entry["fallback_handoff"]
        assert set(handoff) == {"target", "guide", "auto_execute", "reason"}
        assert handoff["target"] == "lightroom_manual_refinement"
        assert handoff["guide"] == "mask.guide" and handoff["auto_execute"] is False
        assert isinstance(handoff["reason"], str) and handoff["reason"]
    value["types"]["subject"]["host_verified"] = True
    assert masks.capability_boundary(api)["types"]["subject"]["host_verified"] is False


@pytest.mark.parametrize("api", [False, True])
@pytest.mark.parametrize("path", BOUNDARY_ENTRIES)
@pytest.mark.parametrize("change", [
    {"host_verified": True}, {"host_verified": 0}, {"host_verified": "false"},
    {"support_state": "supported"}, {"support_state": "unsupported"},
    {"support_state": "verified"}, {"write_authorized": True},
    {"fallback_handoff": {"auto_execute": False}},
])
def test_v2_entries_reject_promotions_coercion_extra_or_partial_fields(api, path, change):
    value = capabilities(api) | {"boundary_v2": masks.capability_boundary(api)}
    entry = value["boundary_v2"]
    for key in path.split("."):
        entry = entry[key]
    entry.update(change)
    with pytest.raises(bridge.Failure):
        masks.validate_capabilities(value)


@pytest.mark.parametrize("path", BOUNDARY_ENTRIES)
@pytest.mark.parametrize("field,value", [
    ("auto_execute", True), ("auto_execute", 0), ("auto_execute", "false"),
    ("target", "gui_automation"), ("guide", "mask.create"), ("reason", "supported"),
    ("client_extension", True),
])
def test_v2_handoff_is_closed_and_never_auto_executes(path, field, value):
    caps = capabilities() | {"boundary_v2": masks.capability_boundary(True)}
    entry = caps["boundary_v2"]
    for key in path.split("."):
        entry = entry[key]
    entry["fallback_handoff"][field] = value
    with pytest.raises(bridge.Failure):
        masks.validate_capabilities(caps)


@pytest.mark.parametrize("change", [
    {"schema_version": True}, {"schema_version": 1}, {"schema_version": "2"},
    {"host_verified": 0}, {"host_verified": True}, {"types": {}},
    {"local_params": {}}, {"boolean_operations": []}, {"write_authorized": False},
    {"geometry": None},
])
def test_v2_complete_exact_shape_required(change):
    caps = capabilities() | {"boundary_v2": masks.capability_boundary(True) | change}
    with pytest.raises(bridge.Failure):
        masks.validate_capabilities(caps)


@pytest.mark.parametrize("api", [False, True])
@pytest.mark.parametrize("v2", [False, True])
def test_legacy_and_v2_capabilities_enrich_without_mutating_journal(api, v2):
    caps = capabilities(api)
    if v2:
        caps["boundary_v2"] = masks.capability_boundary(api)
    original = copy.deepcopy(caps)
    assert masks.validate_capabilities(caps) is caps
    result = masks.public_result({"ok": False, "capabilities": caps})
    assert result["host_verified"] is False
    assert result["boundary_v2"] == result["capabilities"]["boundary_v2"]
    assert caps == original
    result["boundary_v2"]["types"].clear()
    assert caps == original and len(result["capabilities"]["boundary_v2"]["types"]) == 12
    bad = caps | {"boundary_v2": masks.capability_boundary(not api)}
    with pytest.raises(bridge.Failure):
        masks.validate_capabilities(bad)


@pytest.mark.parametrize("action", ["create", "update"])
@pytest.mark.parametrize("extra", ["geometry", "range", "Add", "Subtract", "Intersect",
                                    "boundary_v2", "capabilities", "host_verified"])
def test_boundary_does_not_grant_structured_write_permission(action, extra):
    spec = {"type": "subject"} if action == "create" else {"correction_id": "old"}
    with pytest.raises(bridge.Failure, match="invalid_job"):
        masks.validate_spec(action, {"LocalTexture": .1}, spec | {extra: True})
    with pytest.raises(bridge.Failure, match="invalid_params"):
        masks.validate_spec(action, {"LocalGrain": .1}, spec)


def test_summary_omits_duplicate_ids_but_preserves_raw_local_values():
    settings = {masks.GROUPS: [group("z"), group("a"), group("dup"), group("dup"), {}]}
    settings[masks.GROUPS][1]["LocalTexture"] = {"raw": [None, False]}
    rows = masks.summary(settings)
    assert [r["correction_id"] for r in rows] == ["a", "z"]
    assert rows[0]["params"]["LocalTexture"] == {"raw": [None, False]}
    rows[0]["params"]["LocalTexture"]["raw"].append("detached")
    assert settings[masks.GROUPS][1]["LocalTexture"] == {"raw": [None, False]}
    for bad in [None, [], {}, {masks.GROUPS: {}}, {masks.GROUPS: {"1": group()}}]:
        assert masks.summary(bad) == []


@pytest.mark.parametrize("change", [{"What": "Mask/Gradient"}, {"MaskID": ""},
    {"MaskDigest": " "}, {"WholeImageArea": {}}, {"WholeImageArea": []},
    {"MaskActive": False}, {"ErrorReason": False}, {"ErrorReason": None}, {"ErrorReason": 1}])
def test_raw_geometry_not_assertion_or_return_id(change):
    g = group()
    g["CorrectionMasks"][0].update(change)
    assert masks.summary({masks.GROUPS: [g]})[0]["geometry_ready"] is False


@pytest.mark.parametrize("key", masks.LOCAL_PARAMS)
@pytest.mark.parametrize("action", ["mask_create", "mask_update"])
@pytest.mark.parametrize("populated", [False, True], ids=["missing-locals", "existing-locals"])
def test_single_local_native_create_update_readback_preserves_full_state(key, action, populated):
    job, result, seed = single_key_contract(action, key, populated)
    original_job, original_result = copy.deepcopy(job), copy.deepcopy(result)
    assert masks.validate_spec(action, job["params"], job["mask"]) is None
    assert masks.validate_success(job, result) is None
    assert bridge.encoded(job) == bridge.encoded(original_job)
    assert bridge.encoded(result) == bridge.encoded(original_result)
    assert job["params"] == {key: NATIVE_TARGETS[action]}
    before, after = job["baseline"], result["snapshot"]
    target = after["settings"][masks.GROUPS][-1]
    assert type(target[key]) is float and target[key] == NATIVE_TARGETS[action]
    for other in masks.LOCAL_PARAMS:
        if other != key:
            assert (other in target) is populated
            if populated:
                assert target[other] == seed[other]
    expected = copy.deepcopy(before["settings"])
    if action == "mask_create":
        expected[masks.GROUPS].append(copy.deepcopy(seed))
    expected[masks.GROUPS][-1][key] = NATIVE_TARGETS[action]
    assert bridge.encoded(after["settings"]) == bridge.encoded(expected)
    assert after["params"] == before["params"]
    assert result["mask"]["correction_id"] == seed["CorrectionSyncID"]
    assert result["mask"]["creation"] == (
        "verified" if action == "mask_create" else "not_requested")
    assert (after["photo_id"] == before["photo_id"]) is (action == "mask_update")
    master = result["evidence"]["master"]
    assert bridge.encoded(master["before"]) == bridge.encoded(master["after"])
    assert master["photo_id"] != after["photo_id"]
    if action == "mask_create":
        assert bridge.encoded(master["before"]) == bridge.encoded(before["settings"])
    writes = result["evidence"]["write_targets"]
    assert [(write["operation"], write["key"]) for write in writes] == (
        ([("createNewMask", "subject")] if action == "mask_create" else [])
        + [("applyDevelopSettings", masks.GROUPS)])
    assert all(write["photo_id"] == after["photo_id"] and write["is_virtual_copy"] is True
               for write in writes)


@pytest.mark.parametrize("key", masks.LOCAL_PARAMS)
@pytest.mark.parametrize("action", ["mask_create", "mask_update"])
def test_single_local_readback_rejects_clamp_without_normalizing(key, action):
    job, result, _ = single_key_contract(action, key)
    result["snapshot"]["settings"][masks.GROUPS][-1][key] = NATIVE_TARGETS[action] / 2
    original = copy.deepcopy(result)
    with pytest.raises(bridge.Failure, match="mask_readback_mismatch"):
        masks.validate_success(job, result)
    assert bridge.encoded(result) == bridge.encoded(original)


@pytest.mark.parametrize("key", masks.LOCAL_PARAMS)
@pytest.mark.parametrize("action", ["mask_create", "mask_update"])
@pytest.mark.parametrize("case", ["value", "missing-added", "existing-removed", "old-group",
                                  "unknown", "geometry", "global", "master"])
def test_single_local_readback_rejects_unrequested_state_drift(key, action, case):
    job, result, _ = single_key_contract(action, key, populated=case != "missing-added")
    assert masks.validate_success(job, result) is None
    settings = result["snapshot"]["settings"]
    # Create has no pre-attachment witness for the new group on the Python wire.
    # Its old groups are independently checkable here; Lua tests the new group too.
    victim = settings[masks.GROUPS][0 if action == "mask_create" else -1]
    other = masks.LOCAL_PARAMS[(masks.LOCAL_PARAMS.index(key) + 1) % len(masks.LOCAL_PARAMS)]
    if case == "value":
        # Even less than the requested-key tolerance is forbidden on untouched keys.
        victim[other] += .0000005
    elif case == "missing-added":
        if action == "mask_create":
            victim = settings[masks.GROUPS][1]
        assert other not in victim
        victim[other] = 0
    elif case == "existing-removed":
        del victim[other]
    elif case == "old-group":
        settings[masks.GROUPS][1][key] += .125
    elif case == "unknown":
        victim["LocalFuture"]["opaque"].append("drift")
    elif case == "geometry":
        victim["CorrectionMasks"][1]["MaskDigest"] = "still-valid-but-different"
    elif case == "global":
        settings["Exposure2012"] = result["snapshot"]["params"]["Exposure2012"] = .25
    else:
        result["evidence"]["master"]["after"]["Exposure2012"] = .25
    original = copy.deepcopy(result)
    code = "invalid_result" if case == "master" else "mask_readback_mismatch"
    with pytest.raises(bridge.Failure, match=code):
        masks.validate_success(job, result)
    assert bridge.encoded(result) == bridge.encoded(original)


@pytest.mark.parametrize("action", ["mask_create", "mask_update"])
def test_complete_success_tolerance_bookkeeping_and_unchanged_values(action):
    job, result = contract(action)
    assert masks.validate_success(job, result) is None
    target = result["snapshot"]["settings"][masks.GROUPS][-1 if action == "mask_create" else 0]
    target["LocalExposure2012"] += .0000005
    result["snapshot"]["settings"].update(UUID="after", HasSettings=False)
    assert masks.validate_success(job, result) is None
    job, result = contract(action, params={"LocalExposure2012": .1},
                           spec={"type": "sky"} if action == "mask_create"
                           else {"correction_id": "old"})
    assert len(result["evidence"]["write_targets"]) == (1 if action == "mask_create" else 0)
    assert masks.validate_success(job, result) is None


@pytest.mark.parametrize("action", ["mask_create", "mask_update"])
@pytest.mark.parametrize("case", ["top", "unknown", "geometry", "duplicate", "missing",
    "extra-group", "params", "name", "master-before", "master-after", "master-uuid",
    "write-master", "write-global", "write-extra", "source", "copy-name", "copy-id",
    "not-virtual", "backup", "sdk", "history", "preview", "mask-assertion", "mask-extra",
    "extra", "nan", "depth", "bytes", "bool-number"])
def test_full_result_rejects_tampering(action, case):
    job, result = contract(action)
    settings = result["snapshot"]["settings"]
    target = settings[masks.GROUPS][-1 if action == "mask_create" else 0]
    master = result["evidence"]["master"]
    writes = result["evidence"]["write_targets"]
    if case == "top":
        settings["FullSDK"]["curves"].append(2)
    elif case == "unknown":
        settings[masks.GROUPS][0]["Unknown"]["opaque"].append(3)
    elif case == "geometry":
        target["CorrectionMasks"][0]["MaskDigest"] = ""
    elif case == "duplicate":
        settings[masks.GROUPS].append(copy.deepcopy(target))
    elif case == "missing":
        settings[masks.GROUPS].pop(0)
    elif case == "extra-group":
        settings[masks.GROUPS].append(group("injected"))
    elif case == "params":
        target["LocalExposure2012"] += .00001
    elif case == "name":
        target["CorrectionName"] = "forged"
    elif case == "master-before":
        master["before"] = master["after"] = {}
    elif case in {"master-after", "master-uuid"}:
        master["after"]["UUID" if case == "master-uuid" else "FullSDK"] = "changed"
    elif case == "write-master":
        writes[-1]["photo_id"] = master["photo_id"]
    elif case == "write-global":
        writes[-1]["operation"] = "setValue"
    elif case == "write-extra":
        writes.append(copy.deepcopy(writes[-1]))
    elif case == "source":
        result["source"]["photo_id"] = "wrong"
    elif case == "copy-name":
        result["snapshot"]["copy_name"] = "wrong"
    elif case == "copy-id":
        result["snapshot"]["photo_id"] = "master-1"
    elif case == "not-virtual":
        result["snapshot"]["is_virtual_copy"] = 1
    elif case == "backup":
        result["backup_path"] = "/forged"
    elif case in {"sdk", "history", "preview"}:
        result[case + "_verified"] = case != "sdk"
    elif case == "mask-assertion":
        result["mask"]["coverage_verified"] = True
    elif case == "mask-extra":
        result["mask"]["phase"] = "readback"
    elif case == "extra":
        result["capabilities"] = capabilities()
    elif case == "nan":
        target["Unknown"]["nan"] = float("nan")
    elif case == "depth":
        for _ in range(41):
            target = target.setdefault("deep", {})
    elif case == "bytes":
        target["huge"] = "x" * bridge.MAX_BODY
    else:
        settings["FullSDK"]["curves"][0] = False
    if case == "master-before" and action == "mask_update":
        # A virtual source cannot establish its master's full BEFORE state itself.
        masks.validate_success(job, result)
    else:
        with pytest.raises(bridge.Failure):
            masks.validate_success(job, result)


@pytest.mark.parametrize("key", ["MaskID", "MaskDigest", "WholeImageArea", "UnknownMask"])
def test_update_cannot_rewrite_even_valid_geometry(key):
    job, result = contract("mask_update")
    result["snapshot"]["settings"][masks.GROUPS][0]["CorrectionMasks"][0][key] = "different"
    with pytest.raises(bridge.Failure, match="mask_readback_mismatch"):
        masks.validate_success(job, result)


@pytest.mark.parametrize("code", sorted(masks.ERRORS))
def test_new_worker_errors_and_phase_preserved(code):
    result = {"ok": False, "code": code, "may_have_written": True,
              "backup_path": "/backup/full.json", "capabilities": capabilities(),
              "mask": {"phase": "create_requested", "type": "subject", "creation": "requested",
                       "adjustment": "not_requested", "geometry_ready": False,
                       "panel_verified": False, "coverage_verified": False}}
    original = copy.deepcopy(result)
    assert masks.validate_error(result) is None and result == original
    for bad in [result | {"may_have_written": False}, result | {"code": "raw SDK error"},
                result | {"snapshot": {}}, result | {"may_have_written": 1}]:
        with pytest.raises(bridge.Failure):
            masks.validate_error(bad)


def test_schema_is_mcp_action_based_not_worker_or_invented_geometry():
    schema = masks.schema(("inspect", "create", "update", "result"))
    jsonschema.Draft202012Validator.check_schema(schema)
    before = baseline()
    jsonschema.validate({"action": "create", **arguments(before)}, schema)
    jsonschema.validate({"action": "inspect", "path": before["path"]}, schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"action": "create", "path": before["path"]}, schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"action": "update", **arguments(before)}, schema)
    for definition in schema["properties"]["params"]["properties"].values():
        assert definition == {"type": "number"}


def error_stage(phase="preflight", kind="subject", written=False):
    ready = phase in {"geometry_ready", "adjustment_requested", "readback"}
    mask = {"phase": phase, "type": kind, "creation": "not_requested" if kind == "existing"
            or phase == "preflight" else "verified" if ready else "requested",
            "adjustment": "requested" if phase in {"adjustment_requested", "readback"}
            else "not_requested", "geometry_ready": ready,
            "panel_verified": False, "coverage_verified": False}
    if ready:
        mask["correction_id"] = "old"
    return {"ok": False, "code": "sdk_error", "may_have_written": written, "mask": mask}


@pytest.mark.parametrize("phase,kind", [
    (phase, kind) for phase in ("preflight", "create_requested", "geometry_ready",
                               "adjustment_requested", "readback")
    for kind in ("subject", "existing") if (phase, kind) != ("create_requested", "existing")
])
def test_failure_stages_match_native_transitions_without_inventing_writes(phase, kind):
    written = phase != "preflight" and (kind != "existing" or phase in {
        "adjustment_requested", "readback"})
    result = error_stage(phase, kind, written)
    masks.validate_error(result)
    if phase == "preflight" and kind == "existing":
        # Native update sets the ID before a final geometry/index check may fail.
        result["mask"]["correction_id"] = "old"
        masks.validate_error(result)
    if phase == "create_requested":
        result["mask"].update(creation="verified", correction_id="old")
        masks.validate_error(result)
    if phase in {"preflight", "geometry_ready"}:
        # A prior virtual-copy creation may have written before a mask setter.
        masks.validate_error(result | {"may_have_written": True})
    if phase == "readback" and kind == "existing":
        for adjustment in ("not_requested", "verified"):
            result["mask"]["adjustment"] = adjustment
            masks.validate_error(result | {"may_have_written": False})


@pytest.mark.parametrize("change", [
    {"creation": "verified"}, {"adjustment": "requested"}, {"adjustment": "verified"},
    {"geometry_ready": True}, {"correction_id": "fake"}, {"phase": "readback"},
    {"phase": "geometry_ready"}, {"phase": "adjustment_requested"},
])
def test_failure_preflight_cannot_claim_later_evidence(change):
    result = error_stage(written=True)
    result["mask"].update(change)
    with pytest.raises(bridge.Failure):
        masks.validate_error(result)


@pytest.mark.parametrize("change", [
    {"creation": "not_requested"}, {"adjustment": "verified"},
    {"geometry_ready": True}, {"type": "existing"},
])
def test_failure_creation_stage_cannot_forge_completion(change):
    result = error_stage("create_requested", written=True)
    result["mask"].update(change)
    with pytest.raises(bridge.Failure):
        masks.validate_error(result)


@pytest.mark.parametrize("action", ["mask_create", "mask_update"])
@pytest.mark.parametrize("case", ["other-local", "null-missing", "empty-type", "geometry-component",
                                  "bool-number", "other-group", "global-param"])
def test_complete_untouched_sdk_settings_cannot_drift(action, case):
    job, result = contract(action)
    before = job["baseline"]["settings"]
    actual = result["snapshot"]["settings"]
    if case == "other-local":
        actual[masks.GROUPS][0]["LocalTexture"] = .02
    elif case == "null-missing":
        del actual["Null"]
    elif case == "empty-type":
        actual["Empty"] = {}
    elif case == "geometry-component":
        actual[masks.GROUPS][0]["CorrectionMasks"].append(group("extra")["CorrectionMasks"][0])
    elif case == "bool-number":
        actual[masks.GROUPS][0]["Unknown"]["opaque"][0] = 0
    elif case == "other-group":
        before[masks.GROUPS].append(group("other"))
        actual[masks.GROUPS].append(group("other"))
        actual[masks.GROUPS][-1]["LocalExposure2012"] = 9
    else:
        actual["Exposure2012"] = result["snapshot"]["params"]["Exposure2012"] = 1
    with pytest.raises(bridge.Failure, match="mask_readback_mismatch"):
        masks.validate_success(job, result)
