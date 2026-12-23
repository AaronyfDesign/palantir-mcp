"""B1 signature-experiment contract, not an SDK signature or D5 ownership model.

No SDK calls, method inference, retries, Apply integration or XMP writes live here.
Bridge imports are lazy, as in masks.py, so there is one canonical Failure class.
"""

from pathlib import Path

from .params import finite

ACTIONS = frozenset({"snapshot_write_probe"})
ERRORS = frozenset({"snapshot_write_probe_disabled", "snapshot_write_probe_forbidden",
                    "snapshot_write_probe_gate_required", "snapshot_write_probe_failed",
                    "snapshot_write_probe_scope_mismatch"})
METHODS = {"create": "createDevelopSnapshot", "rollback": "applyDevelopSnapshot",
           "delete": "deleteDevelopSnapshot"}
REQUEST_FIELDS = frozenset({"action", "path", "request_id", "target", "capability_request_id",
                            "operation", "name", "call", "selector", "origin_request_id"})
ECHO_FIELDS = REQUEST_FIELDS - {"action", "path", "request_id"}
SCOPE_ERROR = "snapshot_write_probe_scope_mismatch"
GATE_ERROR = "snapshot_write_probe_gate_required"
MAX_SAFE_INTEGER = 9007199254740991


def capability_diagnostic(result):
    """Classify a complete A receipt without authorizing or registering anything.

    Require ok/code/may_have_written/probe and its source request_id; path is the
    only optional field and, when supplied by public result, must match target.path.
    A bare SDK table or a receipt without request provenance is not accepted. This
    checks the existing A wire contract, not authenticity or durable provenance.

    Public reference (SDK documentation mirror, not a version-matched host test):
    https://mingchuno.github.io/lightroom-classic-sdk/modules/LrPhoto.html
    Only createDevelopSnapshot/getDevelopSnapshots/applyDevelopSnapshot/
    deleteDevelopSnapshot are public photo methods. Prior static Lightroom 15.4.1
    (build 202606201310-b9f148a4) findings in the application bundle's
    LibraryToolkit.agtoolkit/Contents/Resources/LrPhoto.lua: 0x65F4 and instructions
    0x64A2/0x64C6 use copySettingsForSnapshot as an internal query name; 0x5814
    and instruction 0x56EA use snapshotName as a creation parameter key. Offsets
    are zero-based file offsets, not runtime addresses. Neither is documented as
    a method of the returned snapshot records. These static findings do not verify
    a callable host signature or content; this function performs no new host test.

    v1 receipts (no probe.gate_version) keep the frozen legacy six-member
    validation and ok semantics, including unusual getter returns allowed by A.
    v2 receipts (probe.gate_version == 2, approved by the 2026-11-22 versioned
    review) gate only on the four documented public methods; the two non-method
    names stay pure type observations that never fail the probe. No file reads,
    SDK calls, IO, capability registry updates or permission renewal occur;
    write_authorized is always False.
    """
    from .bridge import (
        Failure,
        fields,
        probe_wire,
        require,
        snapshot_probe_request,
        snapshot_probe_result,
    )

    try:
        fields(result, {"ok", "code", "may_have_written", "probe", "request_id"}, {"path"})
        probe_wire(result)
        probe = result["probe"]
        require(isinstance(probe, dict))
        target = probe.get("target")
        fields(target, {"catalog_id", "photo_id", "path"})
        request = {"action": "snapshot_probe", "request_id": result["request_id"],
                   "path": result.get("path", target["path"]), "target": target}
        snapshot_probe_request(request)
        snapshot_probe_result(request, {key: result[key] for key in (
            "ok", "code", "may_have_written", "probe")})
    except (UnicodeError, ValueError, TypeError, RecursionError):
        raise Failure("invalid_request") from None

    members = probe["members"]
    gate_version = probe.get("gate_version")
    public_present = all(members[name] == "function" for name in (
        "createDevelopSnapshot", "getDevelopSnapshots", "applyDevelopSnapshot",
        "deleteDevelopSnapshot"))
    if result["code"] == "snapshot_probe_failed":
        classification = "observation_failed"
    elif not public_present:
        classification = "public_methods_missing"
    elif gate_version == 2:
        classification = "capability_passed"
    elif result["ok"]:
        classification = "legacy_capability_passed"
    else:
        classification = "legacy_gate_requires_non_methods"
    return {"source_request_id": result["request_id"],
            "gate_version": gate_version,
            "public_photo_methods_present": public_present,
            "legacy_capability_passed": result["ok"],
            "non_method_observations": {name: members[name] for name in (
                "copySettingsForSnapshot", "snapshotName")},
            "signature_verified": False, "content_verified": False,
            "write_authorized": False, "classification": classification}


def safe_number(value):
    # Lua's double wire cannot reversibly carry larger integral values. This also
    # covers integral floats, which may be encoded as JSON integers on the return.
    return finite(value) and abs(value) <= MAX_SAFE_INTEGER


def _nodes(value, *, exclude=None):
    """Visit JSON keys/values, never array indices; optionally skip one object subtree.

    Exclusion is by identity, not structural equality. Callers must first establish
    that the selected object is unique, so duplicates cannot disappear from a scan.
    """
    stack = [value]
    while stack:
        item = stack.pop()
        if exclude is not None and item is exclude:
            continue
        yield item
        if isinstance(item, dict):
            stack.extend((*item.keys(), *item.values()))
        elif isinstance(item, list):
            stack.extend(item)


def _wire_equal(left, right):
    if finite(left) and finite(right):
        return left == right
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(_wire_equal(left[k], right[k]) for k in left)
    if isinstance(left, list):
        return len(left) == len(right) and all(
            _wire_equal(a, b) for a, b in zip(left, right, strict=True))
    return left == right


def wire_equal(left, right):
    """Bounded recursive JSON equality: 1 == 1.0, but false != 0 and [] != {}.

    Invalid/non-reversible wire values raise Failure; valid unequal values return
    False. Request fingerprints deliberately continue using the original JSON.
    """
    wire(left)
    wire(right)
    return _wire_equal(left, right)


def _contains(value, needle, *, exclude=None):
    return any(_wire_equal(item, needle) for item in _nodes(value, exclude=exclude))


def wire(value):
    from .bridge import Failure, probe_wire, require

    try:
        probe_wire(value)  # Keep A unchanged; B additionally bounds reversible numbers.
        require(all(safe_number(item) for item in _nodes(value) if finite(item)))
    except (UnicodeError, ValueError, TypeError, RecursionError):
        raise Failure("invalid_request") from None


def identifier(value):
    from .bridge import REQUEST_ID, text

    return text(value, 80) and REQUEST_ID.fullmatch(value) is not None


def clean_text(value, *, empty=False):
    from .bridge import text

    return text(value, empty=empty) and not any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in value)


def absolute(value):
    return (clean_text(value) and Path(value).is_absolute() and str(Path(value)) == value
            and ".." not in Path(value).parts)


def validate_request(body):
    from .bridge import fields, protected_name, require, snapshot_probe_request

    fields(body, REQUEST_FIELDS)
    wire(body)
    require(body["action"] == "snapshot_write_probe")
    # Reuse A's exact target/absolute wire path contract without changing A.
    snapshot_probe_request({k: ("snapshot_probe" if k == "action" else body[k])
                            for k in ("action", "path", "request_id", "target")})
    require(identifier(body["capability_request_id"]))
    require(body["capability_request_id"] != body["request_id"], GATE_ERROR, 409)
    operation = body["operation"]
    require(isinstance(operation, str) and operation in METHODS)
    prefix = "PLNT|probe-" + body["capability_request_id"] + "|"
    name = body["name"]
    # 4096 is a wire bound, NOT an assertion about an SDK name length limit.
    require(clean_text(name) and name.startswith(prefix) and bool(name[len(prefix):].strip()),
            SCOPE_ERROR, 409)
    require(not protected_name(name), "snapshot_write_probe_forbidden", 403)
    origin = body["origin_request_id"]
    require(origin is None or identifier(origin))
    require(origin != body["request_id"] and (operation == "create" or origin is not None),
            SCOPE_ERROR, 409)
    call = body["call"]
    fields(call, {"context", "arguments"})
    require(isinstance(call["context"], str) and call["context"] in {"catalog_write", "task"})
    arguments = call["arguments"]
    require(isinstance(arguments, list) and 0 <= len(arguments) <= 8)
    kinds = []
    for argument in arguments:
        fields(argument, {"kind"}, {"value"})
        kind = argument["kind"]
        require(isinstance(kind, str) and kind in {"name", "snapshot", "literal"})
        fields(argument, {"kind", "value"} if kind == "literal" else {"kind"})
        if kind == "literal":
            require(argument["value"] is None or type(argument["value"]) is bool
                    or safe_number(argument["value"]))
        kinds.append(kind)
    selector = body["selector"]
    if operation == "create":
        require(kinds.count("name") == 1 and "snapshot" not in kinds)
        require(selector is None)
    else:
        # Safety adapter only: unknown destructive signatures must not consume an
        # extra literal as a different snapshot ID. Complex signatures await evidence.
        require(kinds == ["snapshot"], SCOPE_ERROR, 409)
        validate_selector(selector)
    return body


def validate_permit(permit, request):
    """Historical policy shape only: loading a receipt must never renew permission."""
    from .bridge import fields, require

    fields(permit, {"catalog_id", "allow_roots", "operations"})
    require(permit["catalog_id"] == request["target"]["catalog_id"], SCOPE_ERROR, 409)
    roots, operations = permit["allow_roots"], permit["operations"]
    require(isinstance(roots, list) and bool(roots) and all(absolute(root) for root in roots))
    require(len(set(roots)) == len(roots))
    require(isinstance(operations, list) and bool(operations)
            and all(isinstance(op, str) and op in METHODS for op in operations))
    require(operations == sorted(set(operations)) and request["operation"] in operations)
    for path in (request["target"]["catalog_id"], request["path"]):
        require(any(Path(path).is_relative_to(root) for root in roots), SCOPE_ERROR, 409)
    wire(permit)
    return permit


def observation(value):
    """A's strict Lua return encoding, except B1 has no not_callable observation."""
    from .bridge import fields, require

    fields(value, {"status", "return_count", "types", "values"})
    require(isinstance(value["status"], str) and value["status"] in {"returned", "call_error"})
    count = value["return_count"]
    require(type(count) is int and 0 <= count <= 8
            and isinstance(value["types"], list) and isinstance(value["values"], list)
            and len(value["types"]) == len(value["values"]) == count)
    if value["status"] == "call_error":
        require(count == 0)
    for kind, item in zip(value["types"], value["values"], strict=True):
        require(isinstance(kind, str) and (
            kind == "nil" and item is None
            or kind == "boolean" and type(item) is bool
            or kind == "number" and finite(item)
            or kind == "string" and isinstance(item, str)
            or kind == "table" and isinstance(item, (dict, list))))
    wire(value)


def validate_selector(selector):
    """Narrow safety adapter, NOT a statement about the real SDK's snapshot shape."""
    from .bridge import Failure, fields, require

    try:
        fields(selector, {"return_index", "entry_path", "name_path", "value_path"})
        require(type(selector["return_index"]) is int and 1 <= selector["return_index"] <= 8)
        path = selector["entry_path"]
        require(isinstance(path, list) and len(path) <= 16)
        require(all(clean_text(part, empty=True) if isinstance(part, str) else
                    type(part) is int and safe_number(part) and part > 0 for part in path))
        for key in ("name_path", "value_path"):
            path = selector[key]
            require(isinstance(path, list) and len(path) == 1 and clean_text(path[0]))
        require(selector["name_path"] != selector["value_path"])
        wire(selector)
    except Failure:
        raise Failure(SCOPE_ERROR, 409) from None


def _named_entry(listing, name):
    """Exactly one object with a direct name field across all getter returns.

    Count keys and nested values too within that object: a duplicated name must
    not be used to borrow a different entry's identity. Do not guess an ID key.
    """
    from .bridge import require

    observation(listing)
    require(listing["status"] == "returned", SCOPE_ERROR, 409)
    matches = [item for item in _nodes(listing["values"]) if isinstance(item, dict)
               and any(_wire_equal(value, name) for value in item.values())]
    require(len(matches) == 1, SCOPE_ERROR, 409)
    entry = matches[0]
    require(sum(_wire_equal(item, name) for item in _nodes(entry)) == 1, SCOPE_ERROR, 409)
    return entry


def _selected_entry(listing, selector, name):
    from .bridge import require

    validate_selector(selector)
    expected = _named_entry(listing, name)
    require(selector["return_index"] <= listing["return_count"], SCOPE_ERROR, 409)
    entry = listing["values"][selector["return_index"] - 1]
    for part in selector["entry_path"]:
        if type(part) is int:
            require(isinstance(entry, list) and part <= len(entry), SCOPE_ERROR, 409)
            entry = entry[part - 1]
        else:
            require(isinstance(entry, dict) and part in entry, SCOPE_ERROR, 409)
            entry = entry[part]
    require(isinstance(entry, dict) and wire_equal(entry, expected), SCOPE_ERROR, 409)
    name_key, value_key = selector["name_path"][0], selector["value_path"][0]
    require(name_key in entry and _wire_equal(entry[name_key], name) and value_key in entry,
            SCOPE_ERROR, 409)
    value = entry[value_key]
    require((clean_text(value) or safe_number(value)) and not _wire_equal(value, name),
            SCOPE_ERROR, 409)
    # A direct scalar (e.g. revision) may also identify a user's newly added entry.
    # Scan every current getter return, excluding only this unique object's subtree.
    require(not _contains(listing["values"], value, exclude=entry), SCOPE_ERROR, 409)
    return entry, value


def selected_value(listing, selector, name):
    """Read an explicit direct scalar ID from one object; reject unsupported shapes."""
    return _selected_entry(listing, selector, name)[1]


def validate_result(job, result, *, errors=None):
    from .bridge import (
        APPLY_PREFLIGHT_ERRORS,
        CLIENT_ERRORS,
        ENVELOPE,
        PROBE_ERRORS,
        WORKER_ERRORS,
        fields,
        require,
    )

    wire({**{k: job[k] for k in ENVELOPE if k in job}, "result": result})
    if errors is None:
        errors = WORKER_ERRORS | ERRORS
    fields(result, {"ok", "code", "may_have_written"}, {"write_probe"})
    require(type(result["ok"]) is bool and isinstance(result["code"], str)
            and type(result["may_have_written"]) is bool)
    if "write_probe" not in result:
        require(result["ok"] is False and result["code"] in errors - APPLY_PREFLIGHT_ERRORS
                - (PROBE_ERRORS - {"snapshot_api_unavailable"}))
        if result["code"] in {"snapshot_api_unavailable", "expired"}:
            require(result["may_have_written"] is False)
        if result["code"] in CLIENT_ERRORS | {"storage_failed"}:
            require(result["may_have_written"] is True)
    else:
        probe = result["write_probe"]
        fields(probe, ECHO_FIELDS | {"phase", "before", "after", "invocation", "timing",
                                    "content_verified", "catalog_verified", "task_completed_at",
                                    "catalog_first_visible_at"})
        validate_request({k: job[k] for k in REQUEST_FIELDS})
        # Lua numeric round trips may spell 1.0 as 1; booleans remain a different type.
        require(all(wire_equal(probe[k], job[k]) for k in ECHO_FIELDS), SCOPE_ERROR, 409)
        require(probe["phase"] == "signature" and result["may_have_written"] is True
                and probe["content_verified"] is False and probe["catalog_verified"] is False
                and probe["task_completed_at"] is None
                and probe["catalog_first_visible_at"] is None)
        for key in ("before", "after"):
            fields(probe[key], {"settings", "listing"})
            require(isinstance(probe[key]["settings"], dict))
            observation(probe[key]["listing"])
        observation(probe["invocation"])
        observations = [probe["invocation"], probe["before"]["listing"], probe["after"]["listing"]]
        succeeded = all(item["status"] == "returned" for item in observations)
        require(result["ok"] is succeeded and result["code"] == (
            "ok" if succeeded else "snapshot_write_probe_failed"))
        before = probe["before"]["listing"]
        if before["status"] == "returned":
            if job["operation"] != "create":
                selected_value(before, job["selector"], job["name"])
            elif job["origin_request_id"] is None:
                require(not _contains(before["values"], job["name"]), SCOPE_ERROR, 409)
            else:
                _named_entry(before, job["name"])
        timing = probe["timing"]
        fields(timing, {"clock", "call_started", "call_finished", "observation_finished"})
        require(timing["clock"] == "LrDate.currentTime"
                and all(finite(timing[k]) for k in timing if k != "clock")
                and timing["call_started"] <= timing["call_finished"]
                <= timing["observation_finished"])
    return result


def validate_job(job):
    from .bridge import ENVELOPE, digest, error, fields, require, text

    fields(job, REQUEST_FIELDS | ENVELOPE | {"permit", "request", "fingerprint", "state",
                                           "claimed", "response", "baseline", "changes",
                                           "token_expires", "deadline"})
    wire({k: job[k] for k in REQUEST_FIELDS | ENVELOPE | {"permit"}})
    validate_request(job["request"])
    require(all(digest(job[k]) == digest(v) for k, v in job["request"].items()))
    require(job["fingerprint"] == digest(job["request"]))
    require(type(job["protocol"]) is int and job["protocol"] == 1
            and text(job["server_epoch"]) and text(job["instance_id"], 160)
            and finite(job["deadline"]) and type(job["claimed"]) is bool)
    require(job["baseline"] is None and job["changes"] == {} and job["token_expires"] is None)
    require(isinstance(job["state"], str)
            and job["state"] in {"queued", "claimed", "unknown", "expired", "done"})
    validate_permit(job["permit"], job["request"])
    if job["state"] == "done":
        require(job["claimed"] is True)
        validate_result(job, job["response"])
    elif job["state"] in {"unknown", "expired"}:
        code = "unknown_outcome" if job["state"] == "unknown" else "expired"
        require(job["response"] == error(code, job["claimed"]))
        require(job["state"] != "expired" or job["claimed"] is False)
        validate_result(job, job["response"], errors={code})
    else:
        require(job["response"] is None and job["claimed"] is (job["state"] == "claimed"))


def validate_references(job, jobs, epoch, instance):
    """Require actual durable A evidence, not a caller-asserted capability flag.

    On load, epoch/instance are the record's historical generation; on admission and
    claim they are the live executor. History can be read, but cannot authorize anew.
    """
    from .bridge import digest, require, snapshot_probe_job

    capability = jobs.get(job["capability_request_id"])
    require(capability is not None and capability["action"] == "snapshot_probe"
            and capability["state"] == "done" and capability["response"].get("ok") is True,
            GATE_ERROR, 409)
    snapshot_probe_job(capability)
    require(capability["fingerprint"] == digest(capability["request"]), GATE_ERROR, 409)
    require(capability["server_epoch"] == epoch and capability["instance_id"] == instance,
            GATE_ERROR, 409)
    require(capability["target"] == job["target"], SCOPE_ERROR, 409)
    if job["origin_request_id"] is not None:
        origin, entry, root_before = _origin_evidence(job, jobs, epoch=epoch, instance=instance)
        if job["operation"] != "create":
            selected, value = _selected_entry(
                origin["response"]["write_probe"]["after"]["listing"], job["selector"], job["name"])
            require(wire_equal(selected, entry) and not _contains(root_before["values"], value),
                    SCOPE_ERROR, 409)
        if job.get("state") == "done" and "write_probe" in (job.get("response") or {}):
            _check_result_origin(job, job["response"], entry, root_before)


def _origin_evidence(job, jobs, *, epoch=None, instance=None):
    """Derive the last complete object and first before getter via a bounded chain.

    Returned false/nil/no-values are not effect evidence, nor do they disprove an
    effect. Only independent successful before/after getters establish this adapter's
    narrow authority. Every referenced record must be a successful create receipt.
    """
    from .bridge import MAX_JOBS, require

    seen, chain = {job["request_id"]}, []
    origin_id = job["origin_request_id"]
    epoch = job.get("server_epoch", epoch) if epoch is None else epoch
    instance = job.get("instance_id", instance) if instance is None else instance
    while origin_id is not None:
        require(origin_id not in seen and len(chain) < MAX_JOBS, SCOPE_ERROR, 409)
        seen.add(origin_id)
        origin = jobs.get(origin_id)
        require(isinstance(origin, dict) and origin.get("request_id") == origin_id
                and origin.get("action") == "snapshot_write_probe"
                and origin.get("operation") == "create" and origin.get("state") == "done",
                SCOPE_ERROR, 409)
        validate_job(origin)
        if not chain:
            epoch = origin["server_epoch"] if epoch is None else epoch
            instance = origin["instance_id"] if instance is None else instance
        require(all(wire_equal(origin[k], job[k])
                    for k in ("target", "capability_request_id", "name"))
                and origin["server_epoch"] == epoch and origin["instance_id"] == instance
                and origin["response"]["ok"] is True
                and "write_probe" in origin["response"], SCOPE_ERROR, 409)
        evidence = origin["response"]["write_probe"]
        require(evidence["before"]["listing"]["status"] == "returned"
                and evidence["after"]["listing"]["status"] == "returned", SCOPE_ERROR, 409)
        after = _named_entry(evidence["after"]["listing"], job["name"])
        chain.append((origin, after))
        origin_id = origin["origin_request_id"]
    require(bool(chain), SCOPE_ERROR, 409)
    root_before = chain[-1][0]["response"]["write_probe"]["before"]["listing"]
    require(not _contains(root_before["values"], job["name"]), SCOPE_ERROR, 409)
    previous = chain[-1][1]
    for origin, after in reversed(chain[:-1]):
        before = _named_entry(origin["response"]["write_probe"]["before"]["listing"], job["name"])
        require(wire_equal(before, previous), SCOPE_ERROR, 409)
        previous = after
    return chain[0][0], chain[0][1], root_before


def _check_result_origin(job, result, expected_entry, root_before):
    from .bridge import require

    before = result["write_probe"]["before"]["listing"]
    if job["operation"] == "create":
        entry = _named_entry(before, job["name"])
    else:
        entry, value = _selected_entry(before, job["selector"], job["name"])
        require(not _contains(root_before["values"], value), SCOPE_ERROR, 409)
    require(wire_equal(entry, expected_entry), SCOPE_ERROR, 409)


def validate_result_origin(job, result, jobs):
    """Pure ACK hook: validate result, then bind actual before to durable origin.

    Call before accepting/auditing/persisting the ACK, with the bound job and durable
    jobs mapping. Returns the unchanged result; raises Failure on invalid schema or
    snapshot_write_probe_scope_mismatch on unsupported/unsafe derivation. It never
    grants startup permission and never mutates records. Bare failures carry no
    selected-entry claim. Initial create evidence may not contain its name in before.
    """
    validate_result(job, result)
    if "write_probe" in result and job["origin_request_id"] is not None:
        _, entry, root_before = _origin_evidence(job, jobs)
        _check_result_origin(job, result, entry, root_before)
    return result


def client_response(client, action, arguments, payload):
    """Independent client validation, including evidence nested in storage failures."""
    from .bridge import KNOWN_ERRORS, PHOTO_TYPES, fields, require, snapshot_probe_path

    context = {"path", "request_id"}
    fields(payload, {"ok", "code", "may_have_written"},
           context | {"write_probe", "durable", "observed_result"})
    for key in context & payload.keys():
        require(payload[key] == arguments.get(key), SCOPE_ERROR, 409)
    require(type(payload["may_have_written"]) is bool)
    if "durable" in payload:
        require(payload["code"] == "storage_failed" and payload["durable"] is False
                and payload["may_have_written"] is True)
    if "write_probe" in payload or payload["ok"]:
        require(context <= payload.keys() and isinstance(payload.get("write_probe"), dict))
        body = ({"action": action, **arguments} if action == "snapshot_write_probe" else
                {"action": "snapshot_write_probe", **{k: payload[k] for k in context},
                 **{k: payload["write_probe"].get(k) for k in ECHO_FIELDS}})
        validate_request(body)
        snapshot_probe_path(client.policy, body["target"]["catalog_id"], {".lrcat"})
        snapshot_probe_path(client.policy, body["path"], PHOTO_TYPES)
    else:
        body = {}
    validate_result(body, {k: v for k, v in payload.items()
                          if k not in context | {"durable", "observed_result"}},
                    errors=KNOWN_ERRORS)
    if "observed_result" in payload:
        require(payload["code"] == "storage_failed" and payload.get("durable") is False
                and payload["may_have_written"] is True and context <= payload.keys())
        fields(payload["observed_result"], {"ok", "code", "may_have_written"}, {"write_probe"})
        client_response(client, action, arguments, payload["observed_result"] | {
            k: payload[k] for k in context})
