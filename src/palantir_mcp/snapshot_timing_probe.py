"""Pure contract for SnapshotTimingProbe.lua; no executor or capability admission.

Bridge imports stay local. A real B1 journal is retained, never projected from a
parent receipt; lifecycle transitions and synchronized persistence belong to the
bridge. Client lookups validate only evidence they actually receive.
"""

from copy import deepcopy

from . import snapshot_write_probe as b1
from .params import PARAMETERS, finite, profile_observations_valid

ACTION = "snapshot_timing_probe"
ACTIONS = frozenset({ACTION})
ERRORS = frozenset({"snapshot_timing_probe_disabled", "snapshot_timing_probe_failed",
                    "snapshot_timing_probe_scope_mismatch"})
REQUEST_FIELDS = frozenset({"action", "path", "request_id", "target", "placement", "apply",
                            "create", "observation_request_id"})
APPLY_FIELDS = frozenset({"action", "path", "request_id", "expected_token", "params"})
JOB_FIELDS = frozenset({"request", "fingerprint", "state", "claimed", "response", "baseline",
                        "changes", "token_expires", "deadline", "create_job", "ownership"})
PLACEMENTS = frozenset({"same_task", "after_task_exit"})
SCOPE_ERROR = "snapshot_timing_probe_scope_mismatch"
RESULT_FIELDS = frozenset({"ok", "code", "may_have_written"})
TIMING_FIELDS = frozenset({"phase", "target", "placement", "apply_request_id", "create_request_id",
                           "observation_request_id", "apply_result", "create_result",
                           "observation_result", "events", "content_verified", "catalog_verified"})


def _text(value, limit):
    try:
        return (b1.clean_text(value) and bool(value.strip())
                and len(value.encode("utf-8")) <= limit)
    except UnicodeError:
        return False


def _target(target, path, request_id):
    from .bridge import require, snapshot_probe_request

    snapshot_probe_request({"action": "snapshot_probe", "path": path,
                            "request_id": request_id, "target": target})
    require(_text(target["catalog_id"], 4096) and _text(target["photo_id"], 256)
            and _text(path, 4096))


def _params(params):
    from .bridge import require

    definitions = {p.name: p for p in PARAMETERS}
    require(isinstance(params, dict) and bool(params)
            and params.keys() <= definitions.keys(), "invalid_params")
    for name, value in params.items():
        definition = definitions[name]
        require(finite(value) and definition.min <= value <= definition.max, "invalid_params")
        require(definition.accepts_step(value), "invalid_params")


def _ids(parent_id, apply_id, create_id, observation_id, create=None):
    from .bridge import require

    ids = (parent_id, apply_id, create_id, observation_id)
    require(all(b1.identifier(value) for value in ids))
    require(len(set(ids)) == 4, SCOPE_ERROR, 409)
    if create is not None:
        require(not set(ids) & {create["capability_request_id"], create["origin_request_id"]},
                SCOPE_ERROR, 409)
    return set(ids)


def validate_request(body):
    """Public D3 Apply and original B1 create, without private wire fields/permits."""
    from .bridge import fields, require

    fields(body, REQUEST_FIELDS)
    b1.wire(body)
    require(body["action"] == ACTION and isinstance(body["placement"], str)
            and body["placement"] in PLACEMENTS)
    _target(body["target"], body["path"], body["request_id"])
    apply = body["apply"]
    fields(apply, APPLY_FIELDS)
    require(apply["action"] == "apply" and _text(apply["expected_token"], 1024))
    _params(apply["params"])
    create = b1.validate_request(body["create"])
    require(create["operation"] == "create")
    require(apply["path"] == body["path"] == create["path"]
            and b1.wire_equal(create["target"], body["target"]), SCOPE_ERROR, 409)
    _ids(body["request_id"], apply["request_id"], create["request_id"],
         body["observation_request_id"], create)
    return body


def _envelope(job):
    from .bridge import ENVELOPE, require, text

    require(ENVELOPE <= job.keys() and type(job["protocol"]) is int and job["protocol"] == 1
            and text(job["instance_id"], 160) and _text(job["instance_id"], 256)
            and _text(job["server_epoch"], 256)
            and b1.identifier(job["request_id"]))


def _child(parent, child):
    from .bridge import ENVELOPE, digest, require

    b1.validate_job(child)
    require(child["operation"] == "create"
            and digest(child["request"]) == digest(parent["create"])
            and all(child[k] == parent[k] for k in ENVELOPE - {"request_id"})
            and b1.wire_equal(child["target"], parent["target"]), SCOPE_ERROR, 409)


def _same_child(parent, child):
    from .bridge import digest, require

    _child(parent, child)
    saved = parent["create_job"]
    require(child["fingerprint"] == saved["fingerprint"]
            and digest(child["permit"]) == digest(saved["permit"]), SCOPE_ERROR, 409)


def _snapshot(value, parent, *, require_virtual=True):
    from .bridge import (
        REVISION_KEYS,
        SNAPSHOT_KEYS,
        SNAPSHOT_OPTIONAL_KEYS,
        fields,
        require,
        snapshot_params,
        target_of,
        text,
    )

    fields(value, SNAPSHOT_KEYS, SNAPSHOT_OPTIONAL_KEYS)
    require(all(_text(value[k], limit) for k, limit in (
        ("catalog_id", 4096), ("photo_id", 256), ("path", 4096),
        ("instance_id", 256), ("expected_token", 1024))))
    require(text(value["instance_id"], 160) and type(value["is_virtual_copy"]) is bool
            and (not require_virtual or value["is_virtual_copy"] is True)
            and text(value["copy_name"], empty=True)
            and isinstance(value["settings"], dict) and isinstance(value["params"], dict)
            and all(finite(value[k]) for k in REVISION_KEYS & value.keys()))
    require(b1.wire_equal(target_of(value), parent["target"]), SCOPE_ERROR, 409)
    if "instance_id" in parent:
        require(value["instance_id"] == parent["instance_id"], SCOPE_ERROR, 409)
    # Full snapshots retain native P8 modes/curves even though this experiment's
    # write request remains scalar-only. Use the ordinary strict read projection.
    require(snapshot_params(value["params"], value["settings"]))
    require("profile_observations" not in value or profile_observations_valid(
        value["profile_observations"], value["settings"]))


def _changes(parent):
    """Check the stored plan's domain/binding, not availability or new permission."""
    from .bridge import SDK_NAMES, require

    changes = parent["changes"]
    params = parent["apply"]["params"]
    requested = {SDK_NAMES[k]: v for k, v in params.items()}
    wb = bool(params.keys() & {"Temp", "Tint"})
    require(isinstance(changes, dict)
            and changes.keys() <= requested.keys() | ({"Temperature", "Tint", "WhiteBalance"}
                                                      if wb else set()))
    for key, value in changes.items():
        expected = (requested[key] if key in requested else "Custom" if key == "WhiteBalance"
                    else parent["baseline"]["settings"].get(key))
        require(b1.wire_equal(value, expected)
                and (key == "WhiteBalance" or finite(value)))
    # Bind the admitted plan without calling validate_targets (availability and
    # live admission belong to the bridge). Do not let a truncated plan forge noop.
    baseline = parent["baseline"]["settings"]
    expected = {key: value for key, value in requested.items()
                if not b1.wire_equal(baseline.get(key), value)}
    if expected.keys() & {"Temperature", "Tint"}:
        expected.setdefault("Temperature", baseline.get("Temperature"))
        expected.setdefault("Tint", baseline.get("Tint"))
        expected["WhiteBalance"] = "Custom"
    require(b1.wire_equal(changes, expected))


def _ownership(parent):
    from .bridge import fields, require

    ownership = parent["ownership"]
    fields(ownership, {"request_id", "checksum"})
    require(b1.identifier(ownership["request_id"]))
    checksum = ownership["checksum"]
    require(isinstance(checksum, str) and len(checksum) == 64
            and all(c in "0123456789abcdef" for c in checksum))
    reserved = {parent["request_id"], parent["apply"]["request_id"], parent["create"]["request_id"],
                parent["observation_request_id"], parent["create"]["capability_request_id"],
                parent["create"]["origin_request_id"]}
    require(ownership["request_id"] not in reserved, SCOPE_ERROR, 409)


def _ownership_record(parent, jobs, epoch, instance):
    """The pinned ordinary D3 creation, never a name/ID search or receipt projection."""
    from .bridge import ENVELOPE, SDK_NAMES, Failure, digest, fields, require, target_of

    proof = parent["ownership"]
    owner = jobs.get(proof["request_id"])
    require(isinstance(owner, dict), SCOPE_ERROR, 409)
    try:
        require(digest(owner) == proof["checksum"], SCOPE_ERROR, 409)
    except (UnicodeError, ValueError, TypeError, RecursionError):
        raise Failure(SCOPE_ERROR, 409) from None
    required = APPLY_FIELDS | ENVELOPE | {
        "request", "fingerprint", "target", "state", "claimed", "response", "baseline",
        "changes", "token_expires", "deadline", "backup_path"}
    require(required <= owner.keys()
            and not {"workflow", "mask", "evidence"} & owner.keys(), SCOPE_ERROR, 409)
    _envelope(owner)
    require(owner["request_id"] == proof["request_id"] and owner["action"] == "apply"
            and owner["state"] == "done" and owner["claimed"] is True
            and owner["server_epoch"] == epoch and owner["instance_id"] == instance,
            SCOPE_ERROR, 409)
    body = owner["request"]
    fields(body, APPLY_FIELDS)
    b1.wire(body)
    require(body["action"] == "apply" and _text(body["expected_token"], 1024)
            and owner["fingerprint"] == digest(body)
            and all(digest(owner[k]) == digest(v) for k, v in body.items()), SCOPE_ERROR, 409)
    _params(body["params"])
    _target(owner["target"], owner["path"], owner["request_id"])
    _snapshot(owner["baseline"], owner, require_virtual=False)
    b1.wire(owner["baseline"])
    require(owner["baseline"]["expected_token"] == body["expected_token"]
            and finite(owner["deadline"]) and finite(owner["token_expires"]), SCOPE_ERROR, 409)
    _changes({"apply": body, "changes": owner["changes"], "baseline": owner["baseline"]})
    result = owner["response"]
    fields(result, {"ok", "code", "changed", "snapshot", "source", "sdk_verified",
                    "history_verified", "preview_verified", "backup_path"})
    b1.wire({**{k: owner[k] for k in ENVELOPE}, "result": result})
    require(result["ok"] is True and result["code"] == "ok" and result["changed"] is True
            and result["sdk_verified"] is True and result["history_verified"] is False
            and result["preview_verified"] is False and bool(owner["changes"])
            and b1.absolute(owner["backup_path"])
            and result["backup_path"] == owner["backup_path"], SCOPE_ERROR, 409)
    snap = result["snapshot"]
    _snapshot(snap, parent)
    require(b1.wire_equal(result["source"], target_of(owner["baseline"]))
            and snap["photo_id"] != owner["baseline"]["photo_id"]
            and snap["catalog_id"] == owner["target"]["catalog_id"]
            and snap["path"] == owner["path"], SCOPE_ERROR, 409)
    goals = {SDK_NAMES[k]: v for k, v in body["params"].items()} | owner["changes"]
    require(all(k in snap["settings"] and b1.wire_equal(snap["settings"][k], v)
                for k, v in goals.items()), SCOPE_ERROR, 409)


def validate_job(parent):
    """Historical shape/identity only; no clock, policy admission, I/O or replay."""
    from .bridge import ENVELOPE, digest, error, fields, require

    fields(parent, REQUEST_FIELDS | ENVELOPE | JOB_FIELDS, {"backup_path", "timing_deadline"})
    validate_request(parent["request"])
    b1.wire({k: parent[k] for k in REQUEST_FIELDS | ENVELOPE})
    require(all(digest(parent[k]) == digest(v) for k, v in parent["request"].items())
            and parent["fingerprint"] == digest(parent["request"]))
    _envelope(parent)
    require(finite(parent["deadline"]) and finite(parent["token_expires"])
            and type(parent["claimed"]) is bool and isinstance(parent["state"], str)
            and parent["state"] in {"queued", "claimed", "unknown", "expired", "done"})
    _snapshot(parent["baseline"], parent)
    b1.wire(parent["baseline"])
    require(parent["baseline"]["expected_token"] == parent["apply"]["expected_token"])
    _changes(parent)
    _child(parent, parent["create_job"])
    _ownership(parent)
    if "backup_path" in parent:
        require(b1.absolute(parent["backup_path"]) and parent["claimed"] is True)
    if "timing_deadline" in parent:
        require(finite(parent["timing_deadline"]) and parent["claimed"] is True
                and parent["state"] in {"claimed", "unknown", "done"})
    if parent["state"] == "done":
        require(parent["claimed"] is True)
        validate_result(parent, parent["response"])
    elif parent["state"] in {"unknown", "expired"}:
        code = "unknown_outcome" if parent["state"] == "unknown" else "expired"
        require(b1.wire_equal(parent["response"], error(code, parent["claimed"]))
                and parent["claimed"] is (parent["state"] == "unknown"))
        validate_result(parent, parent["response"], errors={code})
    else:
        require(parent["response"] is None
                and parent["claimed"] is (parent["state"] == "claimed"))
    return parent


def compiled_job(parent, create_job=None):
    """Detach the exact Lua wire, retaining the original B1 claim adapter unchanged."""
    from .bridge import ENVELOPE

    validate_job(parent)
    child = parent["create_job"] if create_job is None else create_job
    _same_child(parent, child)
    job = {k: parent[k] for k in REQUEST_FIELDS | ENVELOPE}
    job["apply"] = {**parent["apply"], **{k: parent[k] for k in ENVELOPE - {"request_id"}},
                    "target": parent["target"]}
    job["create"] = {k: child[k] for k in b1.REQUEST_FIELDS | ENVELOPE | {"permit"}}
    b1.wire(job)
    return deepcopy(job)


def observation_job(parent):
    """SDK-only original A wire. This is not a Python capability receipt."""
    from .bridge import ENVELOPE

    validate_job(parent)
    job = {k: parent[k] for k in ENVELOPE | {"path", "target"}}
    job.update(action="snapshot_probe", request_id=parent["observation_request_id"])
    b1.wire(job)
    return deepcopy(job)


def validate_references(parent, jobs, epoch, instance):
    """Bind the pinned D3 creation, actual B1 tombstone and historical A/origin evidence."""
    from .bridge import ENVELOPE, digest, require, snapshot_probe_job

    validate_job(parent)
    require(isinstance(jobs, dict) and parent["server_epoch"] == epoch
            and parent["instance_id"] == instance, SCOPE_ERROR, 409)
    _ownership_record(parent, jobs, epoch, instance)
    child_id = parent["create"]["request_id"]
    child = jobs.get(child_id)
    require(isinstance(child, dict), SCOPE_ERROR, 409)
    _same_child(parent, child)
    capability = jobs.get(child["capability_request_id"])
    require(isinstance(capability, dict)
            and capability.get("request_id") == child["capability_request_id"], b1.GATE_ERROR, 409)
    snapshot_probe_job(capability)
    b1.validate_references(child, jobs, epoch, instance)
    ids = _ids(parent["request_id"], parent["apply"]["request_id"], child_id,
               parent["observation_request_id"], parent["create"])
    for key, other in jobs.items():
        require(isinstance(other, dict) and other.get("request_id") == key, SCOPE_ERROR, 409)
        if key == parent["request_id"]:
            require(other.get("fingerprint") == parent["fingerprint"]
                    and digest(other.get("request")) == digest(parent["request"])
                    and all(other.get(k) == parent[k] for k in ENVELOPE)
                    and b1.wire_equal(other.get("ownership"), parent["ownership"]),
                    SCOPE_ERROR, 409)
            validate_job(other)
            _same_child(parent, other["create_job"])
        elif key != child_id:
            require(key not in ids, SCOPE_ERROR, 409)
            if other.get("action") == ACTION:
                validate_job(other)
                reserved = {other["apply"]["request_id"], other["create"]["request_id"],
                            other["observation_request_id"]}
                require(not (ids | {parent["ownership"]["request_id"]}) & reserved,
                        SCOPE_ERROR, 409)
    evidence = (parent["response"] or {}).get("timing_probe", {})
    if evidence.get("create_result") is not None:
        require(child["state"] == "done" and child["claimed"] is True
                and b1.wire_equal(child["response"], evidence["create_result"]), SCOPE_ERROR, 409)
    return parent


def _apply_result(parent, result, errors, *, full):
    from .bridge import SDK_NAMES, apply_preflight_result, fields, readback_diagnostics, require

    require(isinstance(result, dict) and type(result.get("ok")) is bool)
    if not result["ok"]:
        fields(result, RESULT_FIELDS, {"readback_mismatches"})
        require(isinstance(result["code"], str) and result["code"] in errors
                and type(result["may_have_written"]) is bool)
        apply_preflight_result("apply", result)
        if "readback_mismatches" in result:
            if full:
                require("changes" in parent and isinstance(parent["changes"], dict))
            params = parent["apply"]["params"] if "apply" in parent else None
            goals = ({SDK_NAMES[k]: v for k, v in params.items()} | parent["changes"]
                     if full else None)
            readback_diagnostics(result, goals=goals, params=params)
        return
    require(result.get("code") == "ok" and type(result.get("changed")) is bool)
    if result["changed"] is False:
        # Original D3 noop remains legal evidence, but can never succeed as timing.
        fields(result, {"ok", "code", "changed", "snapshot"})
    else:
        fields(result, {"ok", "code", "changed", "snapshot", "source", "sdk_verified",
                        "history_verified", "preview_verified", "backup_path"})
        require(result["sdk_verified"] is True and result["history_verified"] is False
                and result["preview_verified"] is False and b1.absolute(result["backup_path"])
                and b1.wire_equal(result["source"], parent["target"]))
        if full or "backup_path" in parent:
            require(result["backup_path"] == parent.get("backup_path"), SCOPE_ERROR, 409)
    snap = result["snapshot"]
    _snapshot(snap, parent)
    if "apply" in parent:
        require(all(k in snap["params"] and b1.wire_equal(snap["params"][k], value)
                    for k, value in parent["apply"]["params"].items()))
    if full:
        require({"baseline", "changes"} <= parent.keys())
        _snapshot(parent["baseline"], parent)
        _changes(parent)
        require(snap["copy_name"] == parent["baseline"]["copy_name"], SCOPE_ERROR, 409)
        if result["changed"]:
            require(bool(parent["changes"]))
            goals = {SDK_NAMES[k]: v for k, v in parent["apply"]["params"].items()}
            goals |= parent["changes"]
            require(all(k in snap["settings"] and b1.wire_equal(snap["settings"][k], value)
                        for k, value in goals.items()))
        else:
            require(not parent["changes"] and b1.wire_equal(
                snap, parent["baseline"] | {"expected_token": snap["expected_token"]}))


def _events(probe):
    """Finite path grammar, not a sorted-event/subsequence heuristic."""
    from .bridge import fields, require

    events = probe["events"]
    require(isinstance(events, list) and len(events) <= 16)
    after = probe["placement"] == "after_task_exit"
    edges = {
        None: {"preflight_started"},
        "preflight_started": {"preflight_finished"},
        "preflight_finished": {"apply_task_started"},
        "apply_task_started": {"setters_finished", "apply_returned"},
        "setters_finished": {"apply_returned"} | (set() if after else {"create_started"}),
        "apply_returned": {"apply_task_exit_observed"},
        "apply_task_exit_observed": {"observation_task_started"}
        | ({"create_task_started"} if after else set()),
        "create_task_started": {"create_started", "create_task_exit_observed"},
        "create_started": {"create_finished", "create_task_exit_observed" if after
                           else "apply_returned"},
        "create_finished": {"create_task_exit_observed" if after else "apply_returned"},
        "create_task_exit_observed": {"observation_task_started"},
        "observation_task_started": {"observation_returned"},
        "observation_returned": {"observation_task_exit_observed"},
        "observation_task_exit_observed": set(),
    }
    names, last, previous = set(), None, None
    for item in events:
        fields(item, {"event", "at"})
        name, at = item["event"], item["at"]
        require(isinstance(name, str) and name in edges[previous] and name not in names
                and b1.safe_number(at) and (last is None or at >= last))
        names.add(name)
        previous, last = name, at
    a, c, o = (probe[k + "_result"] for k in ("apply", "create", "observation"))
    for value, start, finish in (
        (a, "apply_task_started", "apply_returned"),
        (c, "create_started", "create_finished"),
        (o, "observation_task_started", "observation_returned"),
    ):
        require(value is None or start in names)
        require(finish not in names or value is not None)
        # A malformed child can set fault before its finishing event is recorded.
        # Its result is still retained. Such a prefix can never prove outer success.
    if "setters_finished" in names and a is not None:
        require(a.get("changed") is True or a.get("may_have_written") is True)
    if a is not None and a["ok"] and a["changed"]:
        require("setters_finished" in names)
    # A result assigned before a failing return event is retained, but the
    # resulting fault stops event recording. It cannot precede a later phase.
    for value, finish, stopped_at in (
        (a, "apply_returned", {"apply_task_started", "setters_finished",
                               "create_started", "create_finished"}),
        (c, "create_finished", {"create_started"}),
        (o, "observation_returned", {"observation_task_started"}),
    ):
        if value is not None and finish not in names:
            require(previous in stopped_at)
    if after and "create_task_started" in names:
        require(a is not None and "setters_finished" in names
                and (a["ok"] and a["changed"] is True
                     or not a["ok"] and a["code"] == "readback_mismatch"))
    complete = {"preflight_started", "preflight_finished", "apply_task_started", "setters_finished",
                "create_started", "create_finished", "apply_returned", "apply_task_exit_observed",
                "observation_task_started", "observation_returned",
                "observation_task_exit_observed"}
    if after:
        complete |= {"create_task_started", "create_task_exit_observed"}
    return names, names == complete


def lifecycle_unfinished(result):
    """Keep exclusion until task exits are observed, independently of write flags.

    This does not validate/alter a receipt or authorize release of other blockers.
    Call after result validation; {} means no receipt yet. Malformed lifecycle
    evidence and bare uncertain failures conservatively retain the slot.
    """
    if not isinstance(result, dict):
        return True
    if not result:
        return False
    if "timing_probe" not in result:
        return result.get("may_have_written") is not False
    probe = result["timing_probe"]
    if not isinstance(probe, dict) or not isinstance(probe.get("events"), list):
        return True
    events = probe["events"]
    if len(events) > 16:
        return True
    pending, seen, last = set(), set(), None
    for item in events:
        if not isinstance(item, dict) or item.keys() != {"event", "at"}:
            return True
        name, at = item["event"], item["at"]
        if (not isinstance(name, str) or name in seen or not b1.safe_number(at)
                or last is not None and at < last):
            return True
        seen.add(name)
        last = at
        if name == "preflight_started":
            pending.add("preflight_finished")
        elif name.endswith("_task_started"):
            pending.add(name.removesuffix("_task_started") + "_task_exit_observed")
        elif name == "preflight_finished" or name.endswith("_task_exit_observed"):
            if name not in pending:
                return True
            pending.remove(name)
    return bool(pending) or (not events and result.get("may_have_written") is not False)


def _validate_result(parent, result, errors, *, full):
    from .bridge import (
        APPLY_PREFLIGHT_ERRORS,
        CLIENT_ERRORS,
        ENVELOPE,
        WORKER_ERRORS,
        fields,
        require,
        snapshot_probe_result,
    )

    # Bound the WHOLE ACK, not each nested result separately. Nothing is clipped.
    b1.wire({**{k: parent[k] for k in ENVELOPE if k in parent}, "result": result})
    fields(result, RESULT_FIELDS, {"timing_probe"})
    require(type(result["ok"]) is bool and isinstance(result["code"], str)
            and type(result["may_have_written"]) is bool)
    if not result["ok"]:
        require(result["code"] in errors)
    if result["code"] in CLIENT_ERRORS | {"storage_failed", "unknown_outcome"}:
        require(result["may_have_written"] is True)
    if result["code"] == "expired":
        require(result["may_have_written"] is False)
    if "timing_probe" not in result:
        require(result["ok"] is False and result["code"] not in APPLY_PREFLIGHT_ERRORS)
        return result
    probe = result["timing_probe"]
    fields(probe, TIMING_FIELDS)
    require(probe["phase"] == "timing" and isinstance(probe["placement"], str)
            and probe["placement"] in PLACEMENTS and probe["content_verified"] is False
            and probe["catalog_verified"] is False)
    _target(probe["target"], parent["path"], parent["request_id"])
    if "target" in parent:
        require(b1.wire_equal(probe["target"], parent["target"]), SCOPE_ERROR, 409)
    if "apply" in parent:
        require(probe["placement"] == parent["placement"]
                and probe["apply_request_id"] == parent["apply"]["request_id"]
                and probe["create_request_id"] == parent["create"]["request_id"]
                and probe["observation_request_id"] == parent["observation_request_id"],
                SCOPE_ERROR, 409)
    context = {**parent, "target": probe["target"]}
    a, c, o = (probe[k + "_result"] for k in ("apply", "create", "observation"))
    if a is not None:
        _apply_result(context, a, (WORKER_ERRORS | ERRORS) & errors, full=full)
    create = parent.get("create")
    if c is not None:
        if create is None and isinstance(c, dict) and "write_probe" in c:
            echo = c["write_probe"]
            require(isinstance(echo, dict) and b1.ECHO_FIELDS <= echo.keys())
            create = {**{k: echo[k] for k in b1.ECHO_FIELDS}, "action": "snapshot_write_probe",
                      "path": parent["path"], "request_id": probe["create_request_id"]}
            b1.validate_request(create)
            require(create["operation"] == "create"
                    and b1.wire_equal(create["target"], probe["target"]), SCOPE_ERROR, 409)
        # Parent/client errors must never widen the original B1 worker contract.
        b1_errors = (WORKER_ERRORS | b1.ERRORS) - APPLY_PREFLIGHT_ERRORS
        b1.validate_result(create or {}, c, errors=b1_errors & errors)
    if o is not None:
        snapshot_probe_result(context, o, errors=(WORKER_ERRORS | ERRORS) & errors)
    _ids(parent["request_id"], probe["apply_request_id"], probe["create_request_id"],
         probe["observation_request_id"], create)
    names, complete = _events(probe)
    written = "setters_finished" in names or any(
        value is not None and (value.get("may_have_written") is True
                               or value.get("changed") is True) for value in (a, c, o))
    require(not written or result["may_have_written"] is True)
    success = (complete and all(value is not None and value["ok"] for value in (a, c, o))
               and a["changed"] is True)
    require(result["ok"] is bool(success))
    failure = next((value["code"] for value in (a, c, o)
                    if value is not None and value["ok"] is False), None)
    if failure is not None:
        require(result["code"] == failure)
    elif success:
        require(result["code"] == "ok")
    else:
        require(result["code"] not in APPLY_PREFLIGHT_ERRORS)
    return result


def validate_result(parent, result, errors=None):
    """Full ACK validation against the durable parent, returning unchanged evidence."""
    from .bridge import WORKER_ERRORS, require

    allowed = WORKER_ERRORS | b1.ERRORS | ERRORS if errors is None else frozenset(errors)

    require(isinstance(parent, dict) and REQUEST_FIELDS <= parent.keys())
    validate_request({k: parent[k] for k in REQUEST_FIELDS})
    return _validate_result(parent, result, allowed, full=True)


def client_response(client, action, arguments, payload):
    """B1-style public response; lookup checks never fabricate a missing request/baseline."""
    from .bridge import KNOWN_ERRORS, PHOTO_TYPES, fields, require, snapshot_probe_path

    require(action in {ACTION, "result"})
    b1.wire(payload)
    context = {"path", "request_id", "backup_path"}
    fields(payload, RESULT_FIELDS, context | {"timing_probe", "durable", "observed_result"})
    require(isinstance(arguments, dict))
    for key in {"path", "request_id"} & payload.keys():
        require(payload[key] == arguments.get(key), SCOPE_ERROR, 409)
        require(b1.identifier(payload[key]) if key == "request_id" else b1.absolute(payload[key]))
    if "backup_path" in payload:
        require(b1.absolute(payload["backup_path"]))
    parent = {k: payload[k] for k in context if k in payload}
    if action == ACTION:
        request = validate_request({"action": action, **arguments})
        parent.update(request)
    if "timing_probe" in payload:
        require({"path", "request_id"} <= payload.keys())
    result = {k: v for k, v in payload.items() if k not in context | {"durable", "observed_result"}}
    _validate_result(parent, result, KNOWN_ERRORS | ERRORS | b1.ERRORS, full=False)
    target = parent.get("target", payload.get("timing_probe", {}).get("target"))
    if target is not None:
        snapshot_probe_path(client.policy, target["catalog_id"], {".lrcat"})
        snapshot_probe_path(client.policy, target["path"], PHOTO_TYPES)
    if "durable" in payload or "observed_result" in payload:
        require(payload["ok"] is False and payload["code"] == "storage_failed"
                and payload.get("durable") is False and payload["may_have_written"] is True)
    if "observed_result" in payload:
        require({"path", "request_id"} <= payload.keys())
        observed = payload["observed_result"]
        fields(observed, RESULT_FIELDS, {"timing_probe", "durable", "observed_result"})
        client_response(client, action, arguments, observed | {
            k: payload[k] for k in context if k in payload})
    return payload
