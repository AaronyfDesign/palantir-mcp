"""Journal-only snapshot intentions. A name is neither SDK evidence nor ownership.

All historical validation is pure: no catalog, photo stat, live generation or token
lookup. Bridge/workbench imports are lazy because both consume this contract.
"""

import copy
import hashlib
import re
from datetime import UTC, datetime
from decimal import Decimal
from functools import wraps
from pathlib import Path

from .params import PARAMETERS, finite

LOCAL_ACTION = "work_archive_intent"
ERRORS = {"archive_not_allowed", "archive_conflict"}

_METADATA = {"session_id", "candidate_id", "version", "kind", "immutable", "operation"}
_FLAGS = {"catalog_write_performed", "content_verified", "creation_authorized", "ownership_granted"}
_RECORD = _METADATA | _FLAGS | {
    "apply_request_id", "archive_request_id", "parent_job_checksum", "target", "name",
    "summary", "recorded_at", "dispatch_state", "blockers",
}
_JOB = {"action", "request_id", "path", "request", "fingerprint", "state", "claimed",
        "server_epoch", "instance_id", "archive_binding", "response"}
_BINDING = {"schema_version", "parent_job_checksum", "recorded_at"}
_COMMON = {"operation", "path"}
_REQUESTS = {
    "archive_plan": _COMMON | {"session_id", "request_id", "apply_request_id"},
    "archives": _COMMON | {"session_id", "limit", "offset"},
    "result": _COMMON | {"request_id"},
}
_FILTERS = {"apply_request_id", "name", "target"}
_NAME_LIMIT = 1023
_CHECKSUM = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)
_TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|\+00:00)\Z",
                        re.ASCII)
_NUMBER = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?\Z", re.ASCII)


def _validation(function):
    """Malformed untrusted JSON always fails in the bridge's public error domain."""
    @wraps(function)
    def checked(*args, **kwargs):
        from .bridge import Failure

        try:
            return function(*args, **kwargs)
        except (KeyError, TypeError, ValueError, AttributeError, IndexError,
                OverflowError, RecursionError):
            raise Failure("invalid_request") from None
    return checked


def _text(value, limit=4096):
    return (isinstance(value, str) and 0 < len(value) <= limit
            and all(ord(c) >= 32 and ord(c) != 127 for c in value))


def _path(value):
    from .bridge import require

    require(_text(value) and Path(value).is_absolute(), "invalid_path")


def _id(value):
    from .bridge import REQUEST_ID, require

    require(_text(value, 80) and REQUEST_ID.fullmatch(value))


def _target(value, path):
    from .bridge import fields, require

    fields(value, {"catalog_id", "photo_id", "path"})
    require(all(_text(v) for v in value.values()))
    _path(value["path"])
    require(value["path"] == path, "target_mismatch", 409)


def _time(value):
    from .bridge import require

    require(_text(value, 32) and _TIMESTAMP.fullmatch(value))
    require(datetime.fromisoformat(value).tzinfo == UTC)


def _checksum(value):
    from .bridge import require

    require(isinstance(value, str) and _CHECKSUM.fullmatch(value))


def _json(value, *, stored=False):
    from .bridge import (
        MAX_BODY,
        MAX_RECORD_BYTES,
        STORAGE_DEPTH,
        WIRE_DEPTH,
        decode,
        encoded,
        require,
    )

    depth_limit = STORAGE_DEPTH if stored else WIRE_DEPTH
    stack = [(value, 0)]
    while stack:
        item, depth = stack.pop()
        require(depth <= depth_limit)
        if isinstance(item, dict):
            require(all(isinstance(key, str) for key in item))
            stack.extend((child, depth + 1) for child in (*item.keys(), *item.values()))
        elif isinstance(item, list):
            stack.extend((child, depth + 1) for child in item)
        else:
            require(item is None or type(item) is bool or isinstance(item, str) or finite(item))
    decode(encoded(value), MAX_RECORD_BYTES if stored else MAX_BODY, depth_limit)


@_validation
def validate_options(body):
    """Validate archive options, also accepting MCP's body without the action key."""
    from .bridge import WORKFLOW_ID, fields, require

    require(isinstance(body, dict))
    operation = body.get("operation")
    require(isinstance(operation, str) and operation in _REQUESTS)
    optional = {"action"} | (_FILTERS if operation == "archives" else set())
    fields(body, _REQUESTS[operation], optional)
    require("action" not in body or body["action"] == "workbench")
    _path(body["path"])
    if "session_id" in body:
        require(isinstance(body["session_id"], str) and WORKFLOW_ID.fullmatch(body["session_id"]))
    for key in ("request_id", "apply_request_id"):
        if key in body:
            _id(body[key])
    if operation == "archive_plan":
        require(body["request_id"] != body["apply_request_id"])
    if operation == "archives":
        require(type(body["limit"]) is int and 1 <= body["limit"] <= 100)
        require(type(body["offset"]) is int and 0 <= body["offset"] <= 4096)
        filters = _FILTERS & body.keys()
        require(filters in (set(), {"apply_request_id"}, {"name", "target"}))
        if "target" in body:
            require(_text(body["name"]))
            _target(body["target"], body["path"])
    _json(body)
    return body


def is_record(job):
    """Independent sentinels prevent an altered action from hiding a local receipt."""
    if not isinstance(job, dict):
        return False
    request, response = job.get("request"), job.get("response")
    return (job.get("action") == LOCAL_ACTION or "archive_binding" in job
            or isinstance(request, dict) and request.get("operation") == "archive_plan"
            or isinstance(response, dict) and "archive" in response)


def _number(value):
    # Decimal(str(float)) preserves the shortest exact JSON-facing decimal, not
    # a rounded slider display. Expanding the exponent is bounded for finite floats.
    number = Decimal(str(value))
    if number == 0:
        return "0"
    rendered = format(number, "f")
    return rendered.rstrip("0").rstrip(".") if "." in rendered else rendered


def _summary(entry):
    from .bridge import SDK_NAMES, require

    job = entry["job"]
    if job["response"]["changed"] is False:
        return "noop"
    parts = []
    for definition in PARAMETERS:
        key = SDK_NAMES[definition.name]
        if key in job["changes"]:
            value = entry["snapshot"]["settings"][key]
            require(finite(value) and definition.min <= value <= definition.max)
            parts.append(f"{definition.name}={_number(value)}")
    return ",".join(parts) if parts else "inherit"


def _validate_summary(summary):
    from .bridge import require

    require(_text(summary))
    if summary in {"noop", "inherit"}:
        return
    definitions = {p.name: (i, p) for i, p in enumerate(PARAMETERS)}
    previous = -1
    for part in summary.split(","):
        key, separator, value = part.partition("=")
        require(separator and key in definitions and len(value) <= 400
                and _NUMBER.fullmatch(value))
        index, definition = definitions[key]
        number = Decimal(value)
        require(index > previous and Decimal(str(definition.min)) <= number
                <= Decimal(str(definition.max)) and _number(number) == value)
        previous = index


def _name(record):
    prefix = f"PLNT|{record['session_id']}|{record['candidate_id']}:v{record['version']:06d}|"
    summary = record["summary"]
    if len(prefix) + len(summary) <= _NAME_LIMIT:
        return prefix + summary
    # Compact only the intention name; preserve the identity and exact full summary.
    return prefix + "sha256:" + hashlib.sha256(summary.encode("utf-8")).hexdigest()


def _record(record, path):
    from .bridge import WORKFLOW_ID, fields, require

    fields(record, _RECORD)
    require(all(isinstance(record[k], str) and WORKFLOW_ID.fullmatch(record[k])
                for k in ("session_id", "candidate_id")))
    require(type(record["version"]) is int and 0 <= record["version"] <= 999999)
    require(isinstance(record["kind"], str) and record["kind"] in {"working", "episode"})
    require(type(record["immutable"]) is bool)
    operation = record["operation"]
    require(isinstance(operation, str) and operation in {"start", "edit", "version",
                                                        "candidate", "replay"})
    require(record["kind"] != "episode" or record["immutable"] is True)
    require(record["immutable"] is (record["kind"] == "episode" or operation == "version"))
    if operation in {"start", "candidate", "replay"}:
        require(record["version"] == 0)
    else:
        require(record["version"] > 0)
    require(operation != "start" or record["candidate_id"] == "main")
    require(operation != "replay" or record["kind"] == "working")
    _id(record["apply_request_id"])
    _checksum(record["parent_job_checksum"])
    _target(record["target"], path)
    _validate_summary(record["summary"])
    if operation != "edit":
        require(record["summary"] == "inherit")
    if operation == "edit" and not record["immutable"]:
        require(record["summary"] != "inherit")
    require(_text(record["name"], _NAME_LIMIT) and record["name"] == _name(record))
    require(record["dispatch_state"] == "not_dispatched")
    require(all(record[k] is False for k in _FLAGS))
    blockers = record["blockers"]
    require(isinstance(blockers, list))
    expected = ["blocked_on_probe"]
    if record["immutable"]:
        expected.append("immutable_version")
    if "protected_photo" in blockers:
        expected.append("protected_photo")
    if record["summary"] == "noop":
        require(operation == "edit" and not record["immutable"])
        expected.append("noop_evidence_required")
    require(blockers == expected)
    if record["archive_request_id"] is None:
        require(record["recorded_at"] is None)
    else:
        _id(record["archive_request_id"])
        _time(record["recorded_at"])
        require(record["archive_request_id"] != record["apply_request_id"]
                and record["kind"] == "working" and not record["immutable"]
                and "protected_photo" not in blockers)


@_validation
def validate_response(body, outcome):
    """Strict public success receipt validation; never opens a Store or reads a parent."""
    from .bridge import MAX_JOBS, fields, require
    from .workbench import same

    validate_options(body)
    operation = body["operation"]
    required = {"ok", "code", "path"}
    required |= ({"session_id", "archives", "total", "limit", "offset", "catalog_observed"}
                 if operation == "archives" else {"request_id", "archive"})
    fields(outcome, required)
    require(outcome["ok"] is True and outcome["code"] == "ok")
    require(outcome["path"] == body["path"], "target_mismatch", 409)
    if operation == "archives":
        require(outcome["session_id"] == body["session_id"])
        require(outcome["catalog_observed"] is False)
        require(type(outcome["total"]) is int and 0 <= outcome["total"] <= MAX_JOBS)
        require(type(outcome["limit"]) is int and outcome["limit"] == body["limit"]
                and type(outcome["offset"]) is int and outcome["offset"] == body["offset"])
        records = outcome["archives"]
        require(isinstance(records, list) and len(records) == min(
            body["limit"], max(0, outcome["total"] - body["offset"])))
        if _FILTERS & body.keys():
            require(outcome["total"] <= 1)
    else:
        require(outcome["request_id"] == body["request_id"])
        records = [outcome["archive"]]
    positions, parents, children, names = set(), set(), set(), set()
    previous = None
    for record in records:
        _record(record, body["path"])
        if operation != "result":
            require(record["session_id"] == body["session_id"])
        if operation != "archives":
            require(record["archive_request_id"] == body["request_id"])
        if "apply_request_id" in body:
            require(record["apply_request_id"] == body["apply_request_id"])
        if "name" in body:
            require(record["name"] == body["name"] and same(record["target"], body["target"]))
        position = (record["candidate_id"], record["version"])
        name = (record["name"], *(record["target"][k] for k in ("catalog_id", "photo_id", "path")))
        require(position not in positions and record["apply_request_id"] not in parents
                and name not in names and (previous is None or previous < position))
        positions.add(position)
        parents.add(record["apply_request_id"])
        names.add(name)
        previous = position
        child = record["archive_request_id"]
        if child is not None:
            require(child not in children)
            children.add(child)
    require(not parents & children)
    _json(outcome)
    return outcome


@_validation
def validate_job(job):
    """Validate a complete local job without needing its D5 parent or a filesystem."""
    from .bridge import digest, fields, require

    fields(job, _JOB)
    body = validate_options(job["request"])
    require(body.get("action") == "workbench" and body["operation"] == "archive_plan"
            and job["action"] == LOCAL_ACTION and job["state"] == "done"
            and job["claimed"] is False and job["instance_id"] is None
            and job["request_id"] == body["request_id"] and job["path"] == body["path"]
            and job["fingerprint"] == digest(body) and _text(job["server_epoch"]))
    binding = job["archive_binding"]
    fields(binding, _BINDING)
    require(type(binding["schema_version"]) is int and binding["schema_version"] == 1)
    _checksum(binding["parent_job_checksum"])
    _time(binding["recorded_at"])
    validate_response(body, job["response"])
    record = job["response"]["archive"]
    require(all(record[k] == binding[k] for k in ("parent_job_checksum", "recorded_at")))
    _json({"version": 1, "job": job, "checksum": digest(job)}, stored=True)
    return job


@_validation
def validate_parent(entry):
    """Recheck persisted D5 evidence, excluding only live ownership/generation checks."""
    from . import bridge, workbench

    require, fields, same = bridge.require, bridge.fields, workbench.same
    fields(entry, _METADATA | {"snapshot", "job"})
    job = entry["job"]
    fields(job, {"action", "path", "request_id", "expected_token", "params", "workflow",
                 "protocol", "server_epoch", "instance_id", "request", "fingerprint", "state",
                 "claimed", "response", "baseline", "changes", "token_expires", "deadline",
                 "intent", "target"}, {"backup_path", "apply_deadline"})
    require(job["action"] == "work_apply" and job["state"] == "done"
            and job["claimed"] is True and type(job["protocol"]) is int and job["protocol"] == 1
            and _text(job["server_epoch"]) and _text(job["instance_id"], 160)
            and finite(job["deadline"]) and finite(job["token_expires"]))
    require("apply_deadline" not in job or finite(job["apply_deadline"]))
    _path(job["path"])
    _id(job["request_id"])
    intent = workbench.validate_request(job["intent"])
    require(intent["operation"] in workbench.MUTATIONS)
    flow = bridge.validate_workflow(job["workflow"])
    require(isinstance(entry["kind"], str) and entry["kind"] in {"working", "episode"})
    require(same({k: entry[k] for k in _METADATA}, workbench.metadata(
        workbench.entry_of(job, entry["kind"]))))
    require(flow["session_id"] == intent["session_id"]
            and flow["candidate_id"] == intent.get("candidate_id", "main")
            and job["request_id"] == intent["request_id"] and job["path"] == intent["path"]
            and same(job["params"], intent.get("params", {})))
    op = intent["operation"]
    expected_mode = ("replay" if op == "replay" else
                     "version" if entry["kind"] == "episode" or op == "version" else
                     "continue" if op == "edit" else "work")
    require(flow["mode"] == expected_mode)
    if op == "start":
        require(entry["kind"] == intent["mode"])
    if op == "replay":
        require(entry["kind"] == "working")
    require((flow["version"] == 0) is (op in {"start", "candidate", "replay"}))
    expected_request = {"action": "work_apply", **{k: job[k] for k in (
        "path", "request_id", "expected_token", "params", "workflow")}}
    require(same(job["request"], expected_request)
            and job["fingerprint"] == bridge.digest(expected_request))
    before, result = job["baseline"], job["response"]
    workbench.checked_snapshot(before, job)
    fields(result, {"ok", "code", "changed", "snapshot"}, {
        "source", "backup_path", "sdk_verified", "history_verified", "preview_verified",
        "evidence"})
    require(result["ok"] is True and result["code"] == "ok" and type(result["changed"]) is bool)
    after = result["snapshot"]
    workbench.checked_snapshot(after, job)
    require(all(finite(snap["settings"].get(bridge.SDK_NAMES[k]))
                for snap in (before, after) for k in snap["params"]))
    require(same(entry["snapshot"], after))
    _target(job["target"], job["path"])
    require(same(job["target"], bridge.target_of(before))
            and job["expected_token"] == before["expected_token"] == intent["expected_token"])
    changes = bridge.validate_targets(job["params"], before["settings"])
    require(same(job["changes"], changes))
    continuing = flow["mode"] == "continue"
    require(after["is_virtual_copy"] is True and after["catalog_id"] == before["catalog_id"])
    require((after["photo_id"] == before["photo_id"]) is continuing)
    require(after["copy_name"] == (before["copy_name"] if continuing else bridge.work_name(flow)))
    require(not continuing or before["is_virtual_copy"] is True)
    if result["changed"] is False:
        fields(result, {"ok", "code", "changed", "snapshot"})
        require(continuing and not changes and "backup_path" not in job
                and same(after, before | {"expected_token": after["expected_token"]}))
    else:
        fields(result, {"ok", "code", "changed", "snapshot", "source", "backup_path",
                        "sdk_verified", "history_verified", "preview_verified", "evidence"})
        require(result["sdk_verified"] is True and result["history_verified"] is False
                and result["preview_verified"] is False and (bool(changes) or not continuing))
        _path(result["backup_path"])
        require(result["backup_path"] == job.get("backup_path")
                and same(result["source"], job["target"]))
        goals = {bridge.SDK_NAMES[k]: v for k, v in job["params"].items()} | changes
        require(all((finite(after["settings"].get(k)) and after["settings"][k] == value)
                    if finite(value) else same(after["settings"].get(k), value)
                    for k, value in goals.items()))
        if flow["mode"] == "replay":
            require(not job["params"] and same(after["settings"], before["settings"]))
        evidence = result["evidence"]
        fields(evidence, {"master", "write_targets"})
        master = evidence["master"]
        fields(master, {"catalog_id", "photo_id", "path", "before", "after"})
        _target(bridge.target_of(master), job["path"])
        require(isinstance(master["before"], dict) and isinstance(master["after"], dict)
                and same(master["before"], master["after"])
                and master["catalog_id"] == after["catalog_id"]
                and master["photo_id"] != after["photo_id"])
        if before["is_virtual_copy"]:
            require(master["photo_id"] != before["photo_id"])
        else:
            require(same(bridge.target_of(master), bridge.target_of(before))
                    and same(master["before"], before["settings"]))
        expected_targets = [{"photo_id": after["photo_id"], "is_virtual_copy": True,
                             "operation": "setValue", "key": bridge.SDK_NAMES[p.name]}
                            for p in PARAMETERS if bridge.SDK_NAMES[p.name] in changes]
        if flow["mode"] == "version":
            expected_targets.append({"photo_id": after["photo_id"], "is_virtual_copy": True,
                                     "operation": "setRawMetadata", "key": "copyName"})
        require(same(evidence["write_targets"], expected_targets))
    # Do NOT constrain opaque SDK settings to baseline+changes: normalization is legitimate.
    _json(job, stored=True)
    return entry


def _derived(entry, archive_job=None):
    from .bridge import digest, protected_name, target_of

    summary = _summary(entry)
    blockers = ["blocked_on_probe"]
    if entry["immutable"]:
        blockers.append("immutable_version")
    if protected_name(entry["snapshot"]["copy_name"]):
        blockers.append("protected_photo")
    if summary == "noop":
        blockers.append("noop_evidence_required")
    record = {k: entry[k] for k in _METADATA} | {
        "apply_request_id": entry["job"]["request_id"],
        "archive_request_id": archive_job["request_id"] if archive_job else None,
        "parent_job_checksum": digest(entry["job"]), "target": target_of(entry["snapshot"]),
        "summary": summary,
        "recorded_at": archive_job["archive_binding"]["recorded_at"] if archive_job else None,
        "dispatch_state": "not_dispatched", "blockers": blockers,
        **dict.fromkeys(_FLAGS, False),
    }
    record["name"] = _name(record)
    _record(record, entry["job"]["path"])
    return record


@_validation
def describe(entry, archive_job=None):
    """Derive a candidate or prove a persisted plan's exact relationship to its parent."""
    from .bridge import require
    from .workbench import same

    validate_parent(entry)
    record = _derived(entry, archive_job)
    if archive_job is not None:
        validate_job(archive_job)
        require(same(archive_job["response"]["archive"], record))
    return record


def _validate_history(ledger):
    """Check Ledger's successful entries; temporary identity indexes confer no ownership."""
    from .bridge import require, target_of
    from .workbench import same

    def identity(snapshot):
        # A catalog photo ID cannot be recreated under a different path or copy name.
        return snapshot["catalog_id"], snapshot["photo_id"]

    creators, masters = {}, set()
    for key, entry in ledger.entries.items():
        validate_parent(entry)
        job = entry["job"]
        require(key == job["request_id"] and same(ledger.jobs.get(key), job))
        if job["workflow"]["mode"] != "continue":
            target = identity(entry["snapshot"])
            require(target not in creators)
            creators[target] = entry
        if job["response"]["changed"]:
            masters.add(identity(job["response"]["evidence"]["master"]))
    require(not creators.keys() & masters)

    # Ledger already checked revision order, mutable heads and immutable fork sources.
    # Bind their identities without reconstructing history or comparing SDK settings
    # across tasks: master edits and opaque clone normalization can be legitimate.
    for entry in ledger.entries.values():
        job = entry["job"]
        before, result = job["baseline"], job["response"]
        if not before["is_virtual_copy"]:
            continue
        creator = creators.get(identity(before))
        if creator is None:
            # A session may start from a foreign VC with no creation in this Ledger.
            require(entry["operation"] == "start")
            continue
        require(same(target_of(before), target_of(creator["snapshot"])))
        if job["workflow"]["mode"] == "continue":
            require(not creator["immutable"] and creator["session_id"] == entry["session_id"]
                    and creator["candidate_id"] == entry["candidate_id"]
                    and creator["version"] < entry["version"])
        if result["changed"]:
            require(same(target_of(result["evidence"]["master"]),
                         target_of(creator["job"]["response"]["evidence"]["master"])))


@_validation
def validate_references(ledger, *, require_history=False):
    """Validate all success history when C is used, then rebuild archive references.

    Ledger's default hook is a no-op for legacy journals without archive sentinels.
    Explicit plan/query callers must pass require_history=True even before the first
    plan. No validated-state cache survives this call; mutated entries are rechecked.
    """
    from .bridge import require
    from .workbench import same

    ledger.archive_intents = {}
    archives = [(key, job) for key, job in ledger.jobs.items() if is_record(job)]
    if not archives and not require_history:
        return
    _validate_history(ledger)
    index, names = {}, set()
    for key, job in archives:
        validate_job(job)
        require(key == job["request_id"])
        parent_id = job["request"]["apply_request_id"]
        entry = ledger.entries.get(parent_id)
        require(entry is not None and parent_id not in index)
        require(entry["job"] is not job and entry["job"]["request_id"] == parent_id
                and same(ledger.jobs.get(parent_id), entry["job"]))
        # Every parent was checked once above; only derive and compare the binding here.
        record = _derived(entry, job)
        require(same(job["response"]["archive"], record))
        target = record["target"]
        name = (record["name"], target["catalog_id"], target["photo_id"], target["path"])
        require(name not in names)
        names.add(name)
        index[parent_id] = job
    ledger.archive_intents = index


@_validation
def query(ledger, body):
    """All successful D5 history, validated before filtering, sorting and pagination."""
    from .bridge import require

    validate_options(body)
    require(body["operation"] == "archives")
    ledger.session(body)
    validate_references(ledger, require_history=True)
    return _query(ledger, body)


@_validation
def _query(ledger, body):
    """Project immediately after complete reference validation in the same read scope."""
    from .bridge import require
    from .workbench import same

    ledger.session(body)
    records = []
    for parent_id, entry in ledger.entries.items():
        if entry["session_id"] == body["session_id"]:
            records.append(_derived(entry, ledger.archive_intents.get(parent_id)))
    for record in records:
        _target(record["target"], body["path"])
    records.sort(key=lambda r: (r["candidate_id"], r["version"]))
    require(len({(r["candidate_id"], r["version"]) for r in records}) == len(records)
            and len({r["apply_request_id"] for r in records}) == len(records)
            and len({(r["name"], *(r["target"][k] for k in ("catalog_id", "photo_id", "path")))
                     for r in records}) == len(records))
    if "apply_request_id" in body:
        records = [r for r in records if r["apply_request_id"] == body["apply_request_id"]]
    if "name" in body:
        records = [r for r in records if r["name"] == body["name"]
                   and same(r["target"], body["target"])]
    offset, limit = body["offset"], body["limit"]
    response = {"ok": True, "code": "ok", "path": body["path"], "session_id": body["session_id"],
                "archives": records[offset:offset + limit], "total": len(records),
                "limit": limit, "offset": offset, "catalog_observed": False}
    validate_response(body, response)
    return response


@_validation
def create_plan(service, ledger, body):
    """Append one terminal, unclaimed local intention; never dispatch or consume a token."""
    from .bridge import require
    from .workbench import assert_unblocked

    validate_options(body)
    require(body.get("action") == "workbench" and body["operation"] == "archive_plan")
    service.gate()
    service.healthy()
    require(service.active is None, "busy", 409)
    session = ledger.session(body)
    assert_unblocked(session)
    validate_references(ledger, require_history=True)
    return _persist_plan(service, ledger, body, _plan_candidate(ledger, body))


@_validation
def _plan_candidate(ledger, body):
    """Pure projection within the validated read scope, not an admission or a cache."""
    from .bridge import MAX_JOBS, require
    from .workbench import assert_unblocked

    assert_unblocked(ledger.session(body))
    parent_id = body["apply_request_id"]
    entry = ledger.entries.get(parent_id)
    require(entry is not None, "archive_not_allowed", 409)
    require(entry["session_id"] == body["session_id"] and entry["job"]["path"] == body["path"],
            "archive_not_allowed", 409)
    candidate = _derived(entry)
    require(entry["kind"] == "working" and not entry["immutable"]
            and "protected_photo" not in candidate["blockers"], "archive_not_allowed", 409)
    require(parent_id not in ledger.archive_intents, "archive_conflict", 409)
    require(body["request_id"] not in ledger.jobs, "request_id_conflict", 409)
    require(len(ledger.jobs) < MAX_JOBS, "queue_capacity", 409)
    for previous in ledger.archive_intents.values():
        record = previous["response"]["archive"]
        require(record["name"] != candidate["name"] or record["target"] != candidate["target"],
                "archive_conflict", 409)
    return candidate


@_validation
def _persist_plan(service, ledger, body, candidate):
    """Main-loop-only admission after the read scope's revision check, with no await."""
    from .bridge import Failure, digest, require
    from .snapshot_timing_bridge import reserved
    from .workbench import assert_unblocked

    service.gate()
    service.healthy()
    require(service.active is None, "busy", 409)
    if isinstance(candidate, Failure):
        raise candidate
    assert_unblocked(ledger.session(body))
    reserved(service, body["request_id"])
    require(body["request_id"] not in service.jobs, "request_id_conflict", 409)
    body = copy.deepcopy(body)
    job = {"action": LOCAL_ACTION, "request_id": body["request_id"], "path": body["path"],
           "request": body, "fingerprint": digest(body), "state": "done", "claimed": False,
           "server_epoch": service.epoch, "instance_id": None,
           "archive_binding": {"schema_version": 1,
                               "parent_job_checksum": candidate["parent_job_checksum"],
                               "recorded_at": datetime.now(UTC).isoformat()}}
    record = copy.deepcopy(candidate) | {"archive_request_id": body["request_id"],
                                        "recorded_at": job["archive_binding"]["recorded_at"]}
    job["response"] = {"ok": True, "code": "ok", "path": body["path"],
                       "request_id": body["request_id"], "archive": record}
    validate_job(job)
    try:
        service.store.admit()
        service.persist(job, "archive_prepared")
    except OSError:
        service.poison(job)
        raise
    return copy.deepcopy(job["response"])
