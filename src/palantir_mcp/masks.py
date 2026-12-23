"""NativeMasks.lua's wire contract, independent of SDK, GUI and global sliders.

Only complete Mask/Image components establish geometry. That is not a claim of
panel/coverage verification. All bridge imports are lazy to permit server reuse.
"""

import copy

from .params import finite

__all__ = ("LOCAL_PARAMS", "MASK_TYPES", "validate_spec", "validate_capabilities",
           "summary", "validate_success", "validate_error", "schema", "capability_boundary",
           "public_result")

LOCAL_PARAMS = (
    "LocalExposure2012", "LocalContrast2012", "LocalHighlights2012", "LocalShadows2012",
    "LocalWhites2012", "LocalBlacks2012", "LocalClarity2012", "LocalDehaze", "LocalTexture",
    "LocalSaturation", "LocalTemperature", "LocalTint", "LocalSharpness",
    "LocalLuminanceNoise", "LocalMoire", "LocalDefringe",
)
MASK_TYPES = ("subject", "sky", "background", "objects", "people", "landscape",
              "radial", "linear", "color", "luminance", "depth", "brush")
GROUPS = "MaskGroupBasedCorrections"
AI_TYPES = MASK_TYPES[:6]
WRITE_ACTIONS = frozenset({"mask_create", "mask_update"})
ACTIONS = WRITE_ACTIONS | {"mask_snapshot"}
# Lua's cross-action fingerprint conflict reports the previous job's write risk.
REPLAY_ERRORS = frozenset({"invalid_job", "duplicate_request"})
ERRORS = frozenset({"mask_unsupported", "mask_ambiguous", "mask_not_found",
                    "mask_geometry_pending", "mask_readback_mismatch",
                    "duplicate_request", "replay_limit"})
_ASCII_SPACE = " \t\n\v\f\r"
# Our conservative evidence/resource limits, NOT Lightroom semantic ranges.
_COMPONENT_LIMIT = 32
_COMPONENT_TOTAL = 256
_COMPONENT_BYTES = 32768
# Evidence integrity only: Lua loses integer/float lexemes when decoding doubles.
# Exclude 2**53 too: 2**53 + 1 rounds to it. Native Local params remain finite-only.
_EVIDENCE_NUMBER_MAX = 2**53 - 1
_COMPONENT_TEXT = {
    "What": ("what", 128), "MaskID": ("mask_id", 256),
    "MaskDigest": ("mask_digest", 256), "WholeImageArea": ("whole_image_area", 256),
    "MaskSubType": ("mask_subtype", 128),
}
_SUMMARY_EVIDENCE = {"components", "components_status"}


def _nonblank(value):
    # Lua %S tests bytes, not Python's broader Unicode whitespace categories.
    return isinstance(value, str) and bool(value.strip(_ASCII_SPACE))


def _text(value, limit):
    if not _nonblank(value) or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in value):
        return False
    try:
        return len(value.encode("utf-8")) <= limit
    except UnicodeError:
        return False


def validate_spec(action, params, mask) -> None:
    """Validate create/update (or mask_create/mask_update); native finite units only."""
    from .bridge import require

    action = {"create": "mask_create", "update": "mask_update"}.get(action, action) \
        if isinstance(action, str) else None
    require(action in WRITE_ACTIONS, "invalid_job")
    require(isinstance(mask, dict), "invalid_job")
    key = "type" if action == "mask_create" else "correction_id"
    require(key in mask and mask.keys() <= {key, "name"}, "invalid_job")
    require("name" not in mask or _text(mask["name"], 128), "invalid_job")
    require((isinstance(mask[key], str) and mask[key] in MASK_TYPES) if key == "type"
            else _text(mask[key], 4096), "invalid_job")
    require(isinstance(params, dict) and bool(params)
            and all(k in LOCAL_PARAMS and finite(v) for k, v in params.items()), "invalid_params")


def _wire(value):
    """Reject, never truncate/normalize, full non-JSON, non-finite or oversized evidence."""
    from .bridge import MAX_BODY, WIRE_DEPTH, Failure, decode, encoded, require

    stack, budget = [(value, 0)], MAX_BODY
    while stack:
        item, depth = stack.pop()
        budget -= 1
        require(depth <= WIRE_DEPTH and budget >= 0, "result_invalid", 409)
        if isinstance(item, dict):
            require(all(isinstance(k, str) for k in item), "result_invalid", 409)
            stack.extend((v, depth + 1) for v in (*item.keys(), *item.values()))
        elif isinstance(item, list):
            stack.extend((v, depth + 1) for v in item)
        elif isinstance(item, str):
            budget -= len(item)
        else:
            require(item is None or type(item) is bool or finite(item), "result_invalid", 409)
    try:
        decode(encoded(value))
    except (ValueError, TypeError, RecursionError, UnicodeError):
        raise Failure("result_invalid", 409) from None


def capability_boundary(api_present=None):
    """Detached v2 information, never a write gate or version-based support claim.

    None means no validated API observation (guide, early failure, legacy write).
    False only describes the missing create/read API, not unsupported host types.
    Product omissions stay distinct from API availability and host verification.
    Keep the complete deterministic shape/text aligned with NativeMasks.lua.
    """
    def entry(state, reason):
        return {"host_verified": False, "support_state": state,
                "fallback_handoff": {"target": "lightroom_manual_refinement",
                                     "guide": "mask.guide", "auto_execute": False,
                                     "reason": reason}}

    types = {}
    for kind in MASK_TYPES:
        if api_present is False:
            types[kind] = entry("api_missing",
                "Required createNewMask/getDevelopSettings API is absent; "
                "this is not host type support evidence.")
        elif kind not in AI_TYPES:
            types[kind] = entry("not_expressed",
                "The product accepts a tool type but no geometry/range arguments; "
                "non-Mask/Image geometry is unverified.")
        else:
            types[kind] = entry("host_unverified",
                "API presence is not host verification; complete Mask/Image readback "
                "is still required." if api_present is True else
                "Host behavior is unverified; API availability has not been observed "
                "for this response.")
    return {"schema_version": 2, "host_verified": False, "types": types,
            "geometry": entry("not_expressed",
                "Geometry coordinates, strokes and shapes are not writable in the product "
                "contract; only complete Mask/Image is geometry-ready."),
            "range": entry("not_expressed",
                "Color/luminance/depth range selection arguments are not expressed "
                "by the product contract."),
            "boolean_operations": {operation: entry("not_expressed",
                "Boolean mask composition is not expressed by the product contract; "
                "refine manually in Lightroom.") for operation in ("Add", "Subtract", "Intersect")},
            "local_params": {"LocalGrain": entry("not_expressed",
                "LocalGrain is outside the 16 Local parameter allowlist; "
                "this is not a claim that Lightroom lacks it.")}}


def public_result(value):
    """Enrich an already validated MCP result, never mutate a durable worker reply.

    The boundary is generated locally, not copied from client/worker extensions.
    No API assertion is synthesized for replies without validated capabilities.
    """
    result = copy.deepcopy(value)
    capabilities = result.get("capabilities")
    if capabilities is not None:
        validate_capabilities(capabilities)
    boundary = capability_boundary(capabilities["api_present"] if capabilities else None)
    result["host_verified"] = False
    result["boundary_v2"] = boundary
    if capabilities is not None:
        capabilities["boundary_v2"] = copy.deepcopy(boundary)
    return result


def validate_capabilities(value):
    """Return the same value; API presence is never host/type support verification."""
    from .bridge import fields, require

    _wire({"capabilities": value})
    fields(value, {"lr_version", "api_present", "host_verified", "types"}, {"boundary_v2"})
    require(_nonblank(value["lr_version"]) and len(value["lr_version"].encode("utf-8")) <= 256
            and type(value["api_present"]) is bool and value["host_verified"] is False)
    fields(value["types"], set(MASK_TYPES))
    for entry in value["types"].values():
        fields(entry, {"status", "reason"})
        require(entry["status"] == ("unprobed" if value["api_present"] else "unsupported")
                and _nonblank(entry["reason"]))
    if "boundary_v2" in value:
        # Exact shape, states, reasons and literal false flags; no partial or arbitrary
        # extension, bool/number coercion, supported state or auto-execution claim.
        require(_equal(value["boundary_v2"], capability_boundary(value["api_present"])))
    return value


def _sequence(value):
    # An empty unmarked SDK Lua table serializes as {}, but is still a sequence.
    return isinstance(value, list) or type(value) is dict and not value


def _index(settings, strict=False):
    from .bridge import require

    groups = settings.get(GROUPS, [])
    if not _sequence(groups):
        require(not strict, "mask_ambiguous", 409)
        return {}, []
    found, duplicates = {}, set()
    for i, group in enumerate(groups):
        identifier = group.get("CorrectionSyncID") if isinstance(group, dict) else None
        if _nonblank(identifier):
            if identifier in found:
                duplicates.add(identifier)
            found[identifier] = i
        else:
            require(not strict, "mask_ambiguous", 409)
    require(not strict or not duplicates, "mask_ambiguous", 409)
    return {k: v for k, v in found.items() if k not in duplicates}, groups


def _nonempty(value):
    return _nonblank(value) or isinstance(value, (dict, list)) and bool(value)


def _geometry(group):
    components = group.get("CorrectionMasks")
    return (isinstance(components, list) and bool(components)
            and all(isinstance(mask, dict) and mask.get("What") == "Mask/Image"
                    and _nonblank(mask.get("MaskID")) and _nonblank(mask.get("MaskDigest"))
                    and _nonempty(mask.get("WholeImageArea"))
                    and mask.get("MaskActive") is not False
                    and ("ErrorReason" not in mask
                         or finite(mask["ErrorReason"]) and mask["ErrorReason"] == 0)
                    for mask in components))


def _evidence_number(value):
    """Shared conservative double wire domain, not an SDK field or write range."""
    return finite(value) and abs(value) <= _EVIDENCE_NUMBER_MAX


def _evidence_cost(value):
    """Shared upper bound for compact UTF-8 JSON; reserve 312 bytes per number.

    Only called on the bounded projection, never on private SDK metadata.
    Text has no controls; twice its UTF-8 length covers quotes/backslash escaping.
    Retain the existing 312-byte reservation even after narrowing the numeric domain.
    """
    if isinstance(value, str):
        return 2 + 2 * len(value.encode("utf-8"))
    if type(value) is bool:
        return 5
    if finite(value):
        return 312
    if isinstance(value, list):
        return 2 + sum(1 + _evidence_cost(v) for v in value)
    return 2 + sum(2 + _evidence_cost(k) + _evidence_cost(v) for k, v in value.items())


def _components(group, budget):
    """All-or-nothing per correction; absence is not an invented active/ready value."""
    if "CorrectionMasks" not in group:
        return [], "absent"
    raw = group["CorrectionMasks"]
    if not _sequence(raw):
        return [], "invalid"
    if len(raw) > _COMPONENT_LIMIT or len(raw) > budget[0]:
        return [], "limited"
    result = []
    for component in raw:
        if not isinstance(component, dict) or not all(isinstance(k, str) for k in component):
            return [], "invalid"
        item = {}
        for source, (dest, limit) in _COMPONENT_TEXT.items():
            if source not in component:
                continue
            value = component[source]
            if source == "WholeImageArea" and isinstance(value, list):
                if not 1 <= len(value) <= 16 or not all(_evidence_number(v) for v in value):
                    return [], "invalid"
                item[dest] = value.copy()
            elif source == "MaskSubType" and _evidence_number(value):
                item[dest] = value
            elif _text(value, limit):
                item[dest] = value
            else:
                return [], "invalid"
        if "MaskActive" in component:
            if type(component["MaskActive"]) is not bool:
                return [], "invalid"
            item["active"] = component["MaskActive"]
        if "ErrorReason" in component:
            if not _evidence_number(component["ErrorReason"]):
                return [], "invalid"
            item["error_reason"] = component["ErrorReason"]
        result.append(item)
    cost = _evidence_cost(result)
    if cost > budget[1]:
        return [], "limited"
    budget[0] -= len(result)
    budget[1] -= cost
    return result, "ok"


def summary(settings) -> list:
    """Detached ID-sorted observation, legacy fields plus bounded component evidence.

    Private fields are never copied into components. Projection status is not a
    geometry/write gate; full settings retain the original D6 validation/budget.
    """
    if not isinstance(settings, dict):
        return []
    found, groups = _index(settings)
    budget, rows = [_COMPONENT_TOTAL, _COMPONENT_BYTES], []
    for identifier in sorted(found):
        group = groups[found[identifier]]
        components, status = _components(group, budget)
        rows.append({"correction_id": identifier,
                     "name": group.get("CorrectionName")
                     if isinstance(group.get("CorrectionName"), str) else "",
                     "geometry_ready": bool(_geometry(group)),
                     "params": {key: copy.deepcopy(group[key])
                                for key in LOCAL_PARAMS if key in group},
                     "components": components, "components_status": status})
    return rows


def _summary_matches(actual, settings):
    expected = summary(settings)
    if _equal(actual, expected):
        return True
    # Old durable replies/plugin summaries remain readable. Never accept a mixed,
    # partial or forged extension: a legacy reply has neither new field in ANY row.
    if not isinstance(actual, list) or any(not isinstance(row, dict)
            or _SUMMARY_EVIDENCE & row.keys() for row in actual):
        return False
    return _equal(actual, [{k: v for k, v in row.items() if k not in _SUMMARY_EVIDENCE}
                           for row in expected])


def _equal(a, b):
    # Lua distinguishes booleans from numbers but does not distinguish 1 and 1.0.
    if finite(a) and finite(b):
        return a == b
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_equal(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(_equal(x, y) for x, y in zip(a, b, strict=True))
    return a == b


def _top(settings):
    return {k: v for k, v in settings.items() if k not in {GROUPS, "HasSettings", "UUID"}}


def _snapshot(value, job):
    from .bridge import (
        REVISION_KEYS,
        SNAPSHOT_KEYS,
        SNAPSHOT_OPTIONAL_KEYS,
        fields,
        require,
        snapshot_params,
        text,
    )
    from .params import profile_observations_valid

    fields(value, SNAPSHOT_KEYS, SNAPSHOT_OPTIONAL_KEYS)
    require(all(text(value[k]) for k in ("catalog_id", "photo_id", "expected_token"))
            and text(value["instance_id"], 160) and text(value["path"])
            and type(value["is_virtual_copy"]) is bool and text(value["copy_name"], empty=True)
            and isinstance(value["settings"], dict) and isinstance(value["params"], dict)
            and all(finite(value[k]) for k in REVISION_KEYS & value.keys()), "invalid_result", 409)
    require(value["path"] == job["path"] and value["instance_id"] == job["instance_id"],
            "target_mismatch", 409)
    require(snapshot_params(value["params"], value["settings"]), "snapshot_invalid", 409)
    require("profile_observations" not in value or profile_observations_valid(
        value["profile_observations"], value["settings"]), "snapshot_invalid", 409)


def validate_success(job, result) -> None:
    """Validate exact Lua success plus independent full SDK/geometry/evidence readback.

    job is the bound durable bridge job (action/path/instance_id; writes additionally
    need baseline, target, params, mask and prepared backup_path). No SDK call occurs.
    """
    from .bridge import fields, protected_name, require, target_of, text

    _wire({"result": result})
    action = job["action"]
    require(action in ACTIONS, "invalid_job")
    keys = {"ok", "code", "snapshot"}
    keys |= {"capabilities", "masks"} if action == "mask_snapshot" else {
        "changed", "source", "sdk_verified", "history_verified", "preview_verified",
        "backup_path", "evidence", "mask"}
    fields(result, keys)
    require(result["ok"] is True and result["code"] == "ok", "invalid_result", 409)
    snap = result["snapshot"]
    _snapshot(snap, job)
    if action == "mask_snapshot":
        validate_capabilities(result["capabilities"])
        require(_summary_matches(result["masks"], snap["settings"]), "snapshot_invalid", 409)
        return
    before, spec, params = job["baseline"], job["mask"], job["params"]
    _wire({"baseline": before})
    _snapshot(before, job)
    validate_spec(action, params, spec)
    require(result["changed"] is True and result["sdk_verified"] is True
            and result["history_verified"] is False and result["preview_verified"] is False
            and text(result["backup_path"]) and result["backup_path"] == job.get("backup_path")
            and result["source"] == job["target"] == target_of(before)
            and snap["is_virtual_copy"] is True and snap["catalog_id"] == before["catalog_id"]
            and not protected_name(snap["copy_name"]), "invalid_result", 409)
    same = snap["photo_id"] == before["photo_id"]
    if action == "mask_update":
        require(before["is_virtual_copy"] and same, "invalid_result", 409)
    require(not same or before["is_virtual_copy"], "invalid_result", 409)
    require(snap["copy_name"] == (before["copy_name"] if same
                                  else "Palantir Work " + job["request_id"]), "invalid_result", 409)
    mask = result["mask"]
    fields(mask, {"correction_id", "type", "creation", "adjustment", "geometry_ready",
                  "panel_verified", "coverage_verified"})
    create = action == "mask_create"
    require(_text(mask["correction_id"], 4096)
            and mask["type"] == (spec["type"] if create else "existing")
            and (not create or spec["type"] in AI_TYPES)
            and mask["creation"] == ("verified" if create else "not_requested")
            and mask["adjustment"] == "verified" and mask["geometry_ready"] is True
            and mask["panel_verified"] is False and mask["coverage_verified"] is False,
            "invalid_result", 409)
    old_ids, old_groups = _index(before["settings"], True)
    ids, groups = _index(snap["settings"], True)
    identifier = mask["correction_id"]
    require(identifier in ids and _geometry(groups[ids[identifier]]), "mask_geometry_pending", 409)
    require(_equal(_top(before["settings"]), _top(snap["settings"])), "mask_readback_mismatch", 409)
    actual = groups[ids[identifier]]
    require(all(finite(actual.get(k)) and abs(actual[k] - v) <= 1e-6 for k, v in params.items())
            and ("name" not in spec or actual.get("CorrectionName") == spec["name"]),
            "mask_readback_mismatch", 409)
    patch_needed = None
    if create:
        require(identifier not in old_ids and ids.keys() == old_ids.keys() | {identifier},
                "mask_ambiguous", 409)
        require(all(_equal(old_groups[i], groups[ids[k]]) for k, i in old_ids.items()),
                "mask_readback_mismatch", 409)
    else:
        require(identifier == spec["correction_id"] and identifier in old_ids,
                "mask_not_found", 409)
        require(_geometry(old_groups[old_ids[identifier]]), "mask_geometry_pending", 409)
        require(ids == old_ids, "mask_readback_mismatch", 409)
        expected = copy.deepcopy(old_groups)
        expected[old_ids[identifier]].update(params)
        if "name" in spec:
            expected[old_ids[identifier]]["CorrectionName"] = spec["name"]
        patch_needed = not _equal(expected, old_groups)
        detached = copy.deepcopy(groups)
        for key in params:
            detached[ids[identifier]][key] = params[key]  # Only numeric SDK tolerance is allowed.
        require(_equal(expected, detached), "mask_readback_mismatch", 409)
    evidence = result["evidence"]
    fields(evidence, {"master", "write_targets"})
    master = evidence["master"]
    fields(master, {"catalog_id", "photo_id", "path", "before", "after"})
    require(all(text(master[k]) for k in ("catalog_id", "photo_id", "path"))
            and isinstance(master["before"], dict) and isinstance(master["after"], dict)
            and _equal(master["before"], master["after"])
            and master["photo_id"] != snap["photo_id"]
            and master["catalog_id"] == snap["catalog_id"] and master["path"] == snap["path"],
            "invalid_result", 409)
    if before["is_virtual_copy"]:
        require(master["photo_id"] != before["photo_id"], "invalid_result", 409)
    else:
        require(target_of(master) == target_of(before)
                and _equal(master["before"], before["settings"]), "invalid_result", 409)
    targets = evidence["write_targets"]
    require(isinstance(targets, list), "invalid_result", 409)
    actual_targets = []
    for target in targets:
        fields(target, {"photo_id", "is_virtual_copy", "operation", "key"})
        require(target["photo_id"] == snap["photo_id"] and target["is_virtual_copy"] is True,
                "invalid_result", 409)
        actual_targets.append((target["operation"], target["key"]))
    creation = [("createNewMask", spec["type"])] if create else []
    adjustment = [("applyDevelopSettings", GROUPS)]
    allowed = [creation, creation + adjustment] if create else [adjustment if patch_needed else []]
    require(actual_targets in allowed, "invalid_result", 409)


def validate_error(result) -> None:
    """Validate an unmodified worker failure, including optional truthful phase evidence."""
    from .bridge import WORKER_ERRORS, fields, require, text

    _wire({"result": result})
    fields(result, {"ok", "code", "may_have_written"},
           {"readback_mismatches", "mask", "capabilities", "backup_path"})
    require(result["ok"] is False and isinstance(result["code"], str)
            and result["code"] in WORKER_ERRORS | ERRORS
            and type(result["may_have_written"]) is bool)
    require("readback_mismatches" not in result or isinstance(result["readback_mismatches"], dict))
    require("backup_path" not in result or text(result["backup_path"]))
    if "capabilities" in result:
        validate_capabilities(result["capabilities"])
    if "mask" not in result:
        return  # Early validation/transport failures legitimately have no stage.
    mask = result["mask"]
    fields(mask, {"phase", "type", "creation", "adjustment", "geometry_ready",
                  "panel_verified", "coverage_verified"}, {"correction_id"})
    require(mask["phase"] in ("preflight", "create_requested", "geometry_ready",
                              "adjustment_requested", "readback")
            and mask["type"] in (*MASK_TYPES, "existing")
            and mask["creation"] in ("not_requested", "requested", "verified")
            and mask["adjustment"] in ("not_requested", "requested", "verified")
            and type(mask["geometry_ready"]) is bool and mask["panel_verified"] is False
            and mask["coverage_verified"] is False
            and ("correction_id" not in mask or _text(mask["correction_id"], 4096)))
    existing = mask["type"] == "existing"
    require(not existing or mask["creation"] == "not_requested")
    phase = mask["phase"]
    if phase == "preflight":
        require(mask["creation"] == mask["adjustment"] == "not_requested"
                and mask["geometry_ready"] is False
                and (existing or "correction_id" not in mask))
    elif phase == "create_requested":
        # Creation may verify just before a later index/geometry check fails.
        require(not existing and mask["creation"] in ("requested", "verified")
                and mask["adjustment"] == "not_requested" and mask["geometry_ready"] is False)
    else:
        require(mask["geometry_ready"] is True and "correction_id" in mask
                and (existing or mask["creation"] == "verified"))
        if phase != "readback":
            require(mask["adjustment"] == ("not_requested" if phase == "geometry_ready"
                                            else "requested"))
    require(mask["creation"] == "not_requested" and mask["adjustment"] != "requested"
            or result["may_have_written"] is True)


def schema(actions):
    """MCP input JSON schema; caller owns guide/XMP extensions and runtime validation."""
    name = {"type": "string", "minLength": 1, "maxLength": 128,
            "pattern": r"^[^\x00-\x1f\x7f-\x9f]+$",
            "description": "1..128 UTF-8 bytes, nonblank, no control characters"}
    return {"type": "object", "additionalProperties": False, "required": ["action", "path"],
            "properties": {
                "action": {"type": "string", "enum": list(actions)},
                "path": {"type": "string", "minLength": 1, "maxLength": 4096},
                "request_id": {"type": "string", "pattern": r"^[a-zA-Z0-9_-]{1,80}$"},
                "expected_token": {"type": "string", "minLength": 1, "maxLength": 1024},
                "params": {"type": "object", "additionalProperties": False, "minProperties": 1,
                           "properties": {k: {"type": "number"} for k in LOCAL_PARAMS}},
                "mask": {"oneOf": [
                    {"type": "object", "additionalProperties": False, "required": ["type"],
                     "properties": {"type": {"type": "string", "enum": list(MASK_TYPES)},
                                    "name": name}},
                    {"type": "object", "additionalProperties": False,
                     "required": ["correction_id"], "properties": {
                         "correction_id": {"type": "string", "minLength": 1, "maxLength": 4096},
                         "name": name}}]}},
            "allOf": [
                {"if": {"properties": {"action": {"enum": ["create", "update"]}}},
                 "then": {"required": ["request_id", "expected_token", "params", "mask"]}},
                {"if": {"properties": {"action": {"const": "result"}}},
                 "then": {"required": ["request_id"]}},
                *[{"if": {"properties": {"action": {"const": action}}},
                   "then": {"properties": {"mask": {"required": [key]}}}}
                  for action, key in (("create", "type"), ("update", "correction_id"))]]}
