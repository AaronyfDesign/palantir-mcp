"""D5 workbench: a projection of the D3 journal, never a second store or token issuer.

Admission up to Bridge.call's first persist is synchronous. Only successful
work_apply records create state; uncertain writes reserve the whole session.
Snapshots, including immutable archives, remain SDK observations, not SDK patches.
"""

import asyncio
import copy
from datetime import UTC, datetime
from pathlib import Path

from . import snapshot_archive
from .bridge import (
    LOCAL_ACTIONS,
    MAX_RECORD_BYTES,
    REQUEST_ID,
    REVISION_KEYS,
    SIDE_EFFECT_ACTIONS,
    SNAPSHOT_KEYS,
    SNAPSHOT_OPTIONAL_KEYS,
    STORAGE_DEPTH,
    WORKER_ERRORS,
    WORKFLOW_ID,
    Failure,
    decode,
    digest,
    encoded,
    fields,
    protected_name,
    require,
    snapshot_params,
    target_of,
    text,
)
from .curves import CURVES
from .params import PARAMETERS, current_params, finite, plan_check, profile_observations_valid

COMMON = {"operation", "path"}
SESSION = COMMON | {"session_id"}
CANDIDATE = SESSION | {"candidate_id"}
WRITE = {"request_id", "expected_token"}
FIELDS = {
    "start": SESSION | WRITE | {"mode"},
    "inspect": CANDIDATE,
    "edit": CANDIDATE | WRITE | {"params"},
    "version": CANDIDATE | WRITE,
    "candidate": CANDIDATE | WRITE | {"source_candidate_id", "source_version"},
    "replay": CANDIDATE | WRITE | {"source_candidate_id", "source_version"},
    "diff": SESSION | {"left_candidate_id", "left_version", "right_candidate_id", "right_version"},
    "result": COMMON | {"request_id"},
    "get": SESSION,
    "archives": SESSION | {"limit", "offset"},
    "archive_plan": SESSION | {"request_id", "apply_request_id"},
    "resolve_inspect": SESSION | {"failed_request_id", "scope"},
    "resolve": SESSION | WRITE | {"failed_request_id", "master_probe_request_id",
                                  "source_probe_request_id", "disposition", "confirmed",
                                  "confirmed_by", "note"},
}
OPTIONAL = {operation: ({"version"} if operation == "inspect" else set()) for operation in FIELDS}
OPTIONAL["resolve_inspect"] = {"master_probe_request_id"}
OPTIONAL["archives"] = {"apply_request_id", "name", "target"}
OPTIONAL["edit"] = {"confirmed"}
MUTATIONS = {"start", "edit", "version", "candidate", "replay"}
RESOLUTION_ACTIONS = {"resolve_inspect", "resolve"}
LOCAL_ACTION = "work_resolve"
RESOLUTION_TTL = 30
JOURNAL_READ_LIMIT = 8  # Includes the active reader; excess requests fail busy, never retry.
PROBE_KEYS = {"schema_version", "failed_job_checksum", "source_entry_request_id",
              "master_reference_request_id", "started_at"}
IDENTITY = ("catalog_id", "photo_id", "path", "is_virtual_copy", "copy_name")
# Schema validation must not depend on a selected photo. Availability remains a
# primitive check against the real cached baseline (not this synthetic range map).
PARAM_BASELINE = {p.sdk or p.name: p.min for p in PARAMETERS}


def validate_request(body):
    """Validate the complete MCP/bridge body and return it unchanged; no IO here."""
    require(isinstance(body, dict))
    operation = body.get("operation")
    require(isinstance(operation, str) and operation in FIELDS)
    fields(body, FIELDS[operation] | {"action"}, OPTIONAL[operation])
    require(body["action"] == "workbench")
    require(text(body["path"]) and "\x00" not in body["path"]
            and Path(body["path"]).is_absolute(), "invalid_path")
    for key in ("session_id", "candidate_id", "source_candidate_id",
                "left_candidate_id", "right_candidate_id"):
        if key in body:
            require(isinstance(body[key], str) and WORKFLOW_ID.fullmatch(body[key]))
    for key in ("version", "source_version", "left_version", "right_version"):
        if key in body:
            require(type(body[key]) is int and body[key] >= 0)
    for key in ("request_id", "failed_request_id", "master_probe_request_id",
                "source_probe_request_id"):
        if key in body:
            require(text(body[key], 80) and REQUEST_ID.fullmatch(body[key]))
    if operation in {"archive_plan", "archives"}:
        snapshot_archive.validate_options(body)
    if operation == "resolve_inspect":
        require(body["scope"] in ("master", "source"))
        require(("master_probe_request_id" in body) is (body["scope"] == "source"))
    if operation == "resolve":
        require(body["disposition"] == "baseline_verified" and body["confirmed"] is True)
        require(body["request_id"] != body["failed_request_id"])
        require(confirmation_text(body["confirmed_by"], 128)
                and confirmation_text(body["note"], 2000, multiline=True))
    if "expected_token" in body:
        require(text(body["expected_token"]))
    if operation == "start":
        require(isinstance(body["mode"], str) and body["mode"] in {"working", "episode"})
    if operation == "edit":
        require(isinstance(body["params"], dict) and bool(body["params"]), "invalid_params")
        if "confirmed" in body:
            require(body["confirmed"] is True and bool(body["params"].keys() & CURVES))
        try:
            checked = plan_check(body["params"])
            require(checked["ok"] and not checked["needs_batching"], "invalid_params")
        except (ValueError, TypeError):
            raise Failure("invalid_params") from None
    try:
        encoded(body)  # Also reject non-JSON strings/keys supplied directly by MCP.
    except (ValueError, TypeError, UnicodeError):
        raise Failure("invalid_request") from None
    return body


def confirmation_text(value, limit, *, multiline=False):
    return (text(value, limit) and bool(value.strip())
            and all(ord(c) >= 32 and ord(c) != 127 or multiline and c in "\n\r\t"
                    for c in value))


def same(left, right):
    """Full, type-sensitive JSON comparison, not a settings hash or replay proof."""
    return encoded(left) == encoded(right)


def matches(snapshot, reference):
    return (all(same(snapshot[k], reference[k]) for k in IDENTITY)
            and same(snapshot["settings"], reference["settings"]))


def drift(snapshot, entry):
    require(matches(snapshot, entry["snapshot"]),
            "version_drift" if entry["immutable"] else "source_drift", 409)


def successful(job):
    return job["state"] == "done" and (job.get("response") or {}).get("ok") is True


def blocking(job):
    response = job.get("response") or {}
    return (job["state"] in {"queued", "claimed", "unknown"}
            or not successful(job) and response.get("may_have_written") is not False)


def entry_of(job, kind):
    flow = job["workflow"]
    return {"session_id": flow["session_id"], "candidate_id": flow["candidate_id"],
            "version": flow["version"], "kind": kind, "immutable": flow["mode"] == "version",
            "operation": job["intent"]["operation"], "snapshot": job["response"]["snapshot"],
            "job": job}


def metadata(entry):
    return {k: entry[k] for k in ("session_id", "candidate_id", "version", "kind",
                                  "immutable", "operation")}


def public_entry(entry):
    return metadata(entry) | {"target": target_of(entry["snapshot"]),
                              "request_id": entry["job"]["request_id"]}


class Ledger:
    """Ephemeral index rebuilt from checked durable records, independent of file order."""

    def __init__(self, jobs, *, require_archive_history=False):
        self.jobs = jobs
        self.sessions = {}
        self.entries = {}
        self.resolutions = {}
        intents = [job for job in jobs.values() if job.get("intent") is not None
                   and job["intent"].get("operation") != "resolve_inspect"]
        for job in intents:
            body = validate_request(job["intent"])
            op = body["operation"]
            require(job["path"] == body["path"] and
                    job["action"] == ("work_apply" if op in MUTATIONS else "work_snapshot"))
            require(op in MUTATIONS | {"inspect"})
            if op in MUTATIONS:
                require(job["request_id"] == body["request_id"])
                flow = job["workflow"]
                require(flow["session_id"] == body["session_id"]
                        and flow["candidate_id"] == body.get("candidate_id", "main")
                        and same(job["params"], body.get("params", {})))
            session = self.sessions.setdefault(body["session_id"], {
                "start": None, "candidates": {}, "blocked": [], "records": [], "resolutions": []})
            session["records"].append(job)
            if op in MUTATIONS and blocking(job):
                session["blocked"].append(job)
            if op == "start" and successful(job):
                require(session["start"] is None)
                session["start"] = job
        for session in self.sessions.values():
            start = session["start"]
            accepted = [j for j in session["records"] if j["action"] == "work_apply"
                        and successful(j)]
            require(not accepted or start is not None)
            if not start:
                continue
            mode = start["intent"]["mode"]
            grouped = {}
            for job in accepted:
                require(job["path"] == start["path"])
                snap = job["response"]["snapshot"]
                require(snap["catalog_id"] == start["baseline"]["catalog_id"]
                        and snap["path"] == start["path"] and snap["is_virtual_copy"] is True)
                grouped.setdefault(job["workflow"]["candidate_id"], []).append(job)
            for cid, records in grouped.items():
                records.sort(key=lambda j: j["workflow"]["version"])
                initial = records[0]
                require(initial["workflow"]["version"] == 0
                        and initial["intent"]["operation"] in {"start", "candidate", "replay"})
                kind = "working" if initial["intent"]["operation"] == "replay" else mode
                candidate = {"kind": kind, "head": None, "versions": {}, "history": []}
                session["candidates"][cid] = candidate
                for index, job in enumerate(records):
                    op = job["intent"]["operation"]
                    require(index == 0 or op in {"edit", "version"})
                    # Safe failures create no version. Successful noops do count.
                    require(job["workflow"]["version"] == index)
                    expected_mode = ("replay" if op == "replay" else
                                     "version" if kind == "episode" or op == "version" else
                                     "continue" if op == "edit" else "work")
                    require(job["workflow"]["mode"] == expected_mode)
                    entry = entry_of(job, kind)
                    if index:
                        require(matches(job["baseline"], candidate["head"]["snapshot"]))
                    self.entries[job["request_id"]] = entry
                    candidate["history"].append(entry)
                    if entry["immutable"]:
                        candidate["versions"][entry["version"]] = entry
                    if op != "version" or kind == "episode":
                        candidate["head"] = entry
            # Validate ancestry after indexing all candidates; filesystem enumeration
            # order and candidate names have no authority.
            for candidate in session["candidates"].values():
                initial = candidate["history"][0]
                job, body = initial["job"], initial["job"]["intent"]
                if body["operation"] in {"candidate", "replay"}:
                    source = self.select(session, body["source_candidate_id"],
                                         body["source_version"])
                    require(matches(job["baseline"], source["snapshot"]))
                    if body["operation"] == "replay":
                        require(same(initial["snapshot"]["settings"],
                                     source["snapshot"]["settings"]))

        # Local receipts are never successful work_apply entries or ownership records.
        # Validate every probe/receipt, independent of enumeration order, before unblocking.
        for job in jobs.values():
            if ("resolve_probe" in job
                    or (job.get("intent") or {}).get("operation") == "resolve_inspect"):
                validate_probe(self, job)
            if job["action"] == LOCAL_ACTION:
                validate_resolution(self, job)
                failed_id = job["request"]["failed_request_id"]
                require(failed_id not in self.resolutions)
                self.resolutions[failed_id] = job
        for failed_id, receipt in self.resolutions.items():
            session = self.session(receipt["request"])
            session["blocked"] = [j for j in session["blocked"] if j["request_id"] != failed_id]
            session["resolutions"].append(receipt)
        snapshot_archive.validate_references(self, require_history=require_archive_history)

    def session(self, body, *, created=True):
        session = self.sessions.get(body["session_id"])
        require(session is not None and (not created or session["start"] is not None),
                "not_found", 404)
        require(all(j["path"] == body["path"] for j in session["records"]),
                "target_mismatch", 409)
        return session

    @staticmethod
    def select(session, candidate_id, version=None):
        candidate = session["candidates"].get(candidate_id)
        require(candidate is not None, "not_found", 404)
        if version is None:
            return candidate["head"]
        entry = candidate["versions"].get(version)
        require(entry is not None, "version_not_found", 404)
        return entry


def checked_snapshot(value, job):
    """Pure journal validation; never stat a historical photo during startup."""
    fields(value, SNAPSHOT_KEYS, SNAPSHOT_OPTIONAL_KEYS)
    require(all(text(value[k]) and "\x00" not in value[k]
                for k in ("catalog_id", "photo_id", "path", "expected_token", "instance_id")))
    require(type(value["is_virtual_copy"]) is bool and text(value["copy_name"], empty=True)
            and "\x00" not in value["copy_name"] and text(value["instance_id"], 160))
    require(value["path"] == job["path"] and value["instance_id"] == job["instance_id"])
    require(snapshot_params(value["params"], value["settings"])
            and same({k: v for k, v in value["params"].items() if k not in CURVES},
                     {k: v for k, v in current_params(value["settings"]).items()
                      if k not in CURVES})
            and all(finite(value[k]) for k in REVISION_KEYS & value.keys()))
    require("profile_observations" not in value or profile_observations_valid(
        value["profile_observations"], value["settings"]))
    decode(encoded(value), MAX_RECORD_BYTES, STORAGE_DEPTH)


def failure_context(ledger, body):
    """Derive historical ancestry by revision, never by a coincidentally equal snapshot."""
    failed = ledger.jobs.get(body["failed_request_id"])
    require(failed is not None, "not_found", 404)
    require(failed["path"] == body["path"], "target_mismatch", 409)
    intent = failed.get("intent") or {}
    require(failed["action"] == "work_apply" and intent.get("operation") == "edit"
            and intent.get("session_id") == body["session_id"]
            and failed["workflow"]["mode"] == "continue"
            and failed["state"] == "done" and failed["claimed"] is True,
            "resolution_not_allowed", 409)
    result = failed["response"]
    require(isinstance(result, dict) and result.get("ok") is False
            and result.get("may_have_written") is True, "resolution_not_allowed", 409)
    fields(result, {"ok", "code", "may_have_written"}, {"readback_mismatches"})
    require(result["ok"] is False and result["may_have_written"] is True
            and result["code"] in WORKER_ERRORS, "resolution_not_allowed", 409)
    require("readback_mismatches" not in result or isinstance(result["readback_mismatches"], dict))
    checked_snapshot(failed["baseline"], failed)
    require(same(failed["target"], target_of(failed["baseline"]))
            and failed["expected_token"] == failed["baseline"]["expected_token"]
            == intent["expected_token"]
            and same(failed["request"], {"action": "work_apply", "path": body["path"],
                "request_id": body["failed_request_id"], "expected_token": intent["expected_token"],
                "params": intent["params"], "workflow": failed["workflow"]}
                | ({"confirmed": intent["confirmed"]} if "confirmed" in intent else {})))
    session = ledger.session(body)
    candidate = session["candidates"].get(intent["candidate_id"])
    require(candidate is not None and candidate["kind"] == "working",
            "resolution_not_allowed", 409)
    revision = failed["workflow"]["version"]
    earlier = [e for e in candidate["history"] if e["version"] < revision]
    require(earlier and earlier[-1]["version"] == revision - 1,
            "resolution_not_allowed", 409)
    mutable = [e for e in earlier if not e["immutable"]]
    require(bool(mutable), "resolution_not_allowed", 409)
    source = mutable[-1]
    checked_snapshot(source["snapshot"], source["job"])
    require(matches(failed["baseline"], source["snapshot"]), "source_drift", 409)
    master = session["start"]
    require(master["baseline"]["is_virtual_copy"] is False,
            "resolution_not_allowed", 409)
    checked_snapshot(master["baseline"], master)
    evidence = master["response"].get("evidence", {}).get("master")
    require(isinstance(evidence, dict) and evidence.keys() == {
        "catalog_id", "photo_id", "path", "before", "after"}, "resolution_not_allowed", 409)
    require(same(target_of(evidence), target_of(master["baseline"]))
            and same(evidence["before"], master["baseline"]["settings"])
            and same(evidence["after"], evidence["before"]), "resolution_not_allowed", 409)
    creation = candidate["history"][0]["job"]
    checked_snapshot(creation["response"]["snapshot"], creation)
    creation_master = creation["response"].get("evidence", {}).get("master")
    require(isinstance(creation_master, dict)
            and creation_master.keys() == {"catalog_id", "photo_id", "path", "before", "after"}
            and same(creation_master["before"], creation_master["after"])
            and creation["response"].get("changed") is True
            and same(target_of(creation_master), target_of(evidence))
            and source["snapshot"]["is_virtual_copy"] is True
            and source["snapshot"]["photo_id"] != evidence["photo_id"],
            "resolution_not_allowed", 409)
    return failed, source, master


def probe_binding(failed, source, master, started_at):
    return {"schema_version": 1, "failed_job_checksum": digest(failed),
            "source_entry_request_id": source["job"]["request_id"],
            "master_reference_request_id": master["request_id"], "started_at": started_at}


def validate_probe(ledger, job):
    body = validate_request(job["intent"])
    require(body["operation"] == "resolve_inspect" and job["action"] == "work_snapshot")
    fields(job, {"action", "path", "target", "protocol", "server_epoch", "request_id",
                 "instance_id", "request", "fingerprint", "state", "claimed", "response",
                 "baseline", "changes", "token_expires", "deadline", "intent", "resolve_probe"})
    require(text(job["request_id"], 80) and REQUEST_ID.fullmatch(job["request_id"])
            and job["fingerprint"] == digest(job["request"])
            and job["state"] in {"queued", "claimed", "unknown", "expired", "done"}
            and type(job["claimed"]) is bool)
    require(job["protocol"] == 1 and type(job["protocol"]) is int
            and text(job["server_epoch"]) and text(job["instance_id"], 160)
            and job["path"] == body["path"] and job["token_expires"] is None
            and job["changes"] == {} and finite(job["deadline"]))
    failed, source, master = failure_context(ledger, body)
    binding = job["resolve_probe"]
    fields(binding, PROBE_KEYS, {"completed_at"} if job["state"] == "done" else set())
    require(type(binding["schema_version"]) is int and binding["schema_version"] == 1
            and finite(binding["started_at"]))
    require(same({k: binding[k] for k in PROBE_KEYS},
                 probe_binding(failed, source, master, binding["started_at"])))
    reference = master["baseline"] if body["scope"] == "master" else failed["baseline"]
    expected = {"action": "work_snapshot", "path": body["path"], "target": target_of(reference)}
    require(same(job["request"], expected) and same(job["target"], expected["target"]))
    if body["scope"] == "source":
        parent = ledger.jobs.get(body["master_probe_request_id"])
        require(parent is not None and parent["request_id"] != job["request_id"])
        # No recursive ancestry: a source can only name a terminal master probe.
        require((parent.get("intent") or {}).get("scope") == "master")
        checked_probe(ledger, parent, body, "master")
        require(parent["server_epoch"] == job["server_epoch"]
                and parent["instance_id"] == job["instance_id"]
                and parent["resolve_probe"]["completed_at"] <= binding["started_at"]
                < parent["resolve_probe"]["started_at"] + RESOLUTION_TTL)
    if job["state"] in {"queued", "claimed"}:
        require(job["response"] is None and job["baseline"] is None
                and job["claimed"] is (job["state"] == "claimed"))
    elif job["state"] in {"unknown", "expired"}:
        require(job["baseline"] is None and same(job["response"], {
            "ok": False, "code": "expired" if job["state"] == "expired" else "unknown_outcome",
            "may_have_written": False}))
        require(job["state"] != "expired" or job["claimed"] is False)
    if job["state"] == "done":
        require(job["claimed"] is True and finite(binding.get("completed_at"))
                and binding["completed_at"] >= binding["started_at"])
        result = job["response"]
        if result["ok"] is True:
            fields(result, {"ok", "code", "snapshot"})
            require(result["code"] == "ok")
            checked_snapshot(result["snapshot"], job)
            require(same(target_of(result["snapshot"]), job["target"])
                    and same(job["baseline"], result["snapshot"]))
        else:
            fields(result, {"ok", "code", "may_have_written"}, {"readback_mismatches"})
            require(result["ok"] is False and result["may_have_written"] is False
                    and result["code"] in WORKER_ERRORS and job["baseline"] is None
                    and ("readback_mismatches" not in result
                         or isinstance(result["readback_mismatches"], dict)))
    return failed, source, master


def checked_probe(ledger, job, body, scope):
    require(job is not None, "resolution_evidence_invalid", 409)
    intent = job.get("intent") or {}
    require(all(intent.get(k) == body[k] for k in ("session_id", "path", "failed_request_id"))
            and intent.get("scope") == scope and successful(job),
            "resolution_evidence_invalid", 409)
    failed, _, master = validate_probe(ledger, job)
    reference = master["baseline"] if scope == "master" else failed["baseline"]
    require(matches(job["response"]["snapshot"], reference),
            "master_drift" if scope == "master" else "source_drift", 409)
    return job


def public_probe(job):
    body, binding = job["intent"], job["resolve_probe"]
    result = {k: body[k] for k in ("session_id", "failed_request_id", "scope")} | {
        k: binding[k] for k in ("source_entry_request_id", "master_reference_request_id")}
    if body["scope"] == "source":
        result["master_probe_request_id"] = body["master_probe_request_id"]
    return result


def resolution_receipt(job, failed):
    body, proof = job["request"], job["resolution"]
    return {"ok": True, "code": "ok", "path": body["path"], "request_id": body["request_id"],
            "resolution": {k: body[k] for k in ("session_id", "failed_request_id",
                "master_probe_request_id", "source_probe_request_id", "disposition",
                "confirmed_by", "note")} | {
                k: proof[k] for k in ("source_entry_request_id", "master_reference_request_id",
                                     "resolved_at")} | {
                "candidate_id": failed["workflow"]["candidate_id"],
                "original_code": failed["response"]["code"], "original_may_have_written": True,
                "catalog_write_performed": False, "ownership_granted": False}}


def resolution_index(job):
    return {"request_id": job["request_id"], **{k: job["response"]["resolution"][k] for k in (
        "failed_request_id", "candidate_id", "confirmed_by", "resolved_at")}}


def validate_local_job(job):
    if snapshot_archive.is_record(job):
        return snapshot_archive.validate_job(job)
    fields(job, {"action", "request_id", "path", "request", "fingerprint", "state", "claimed",
                 "server_epoch", "instance_id", "resolution", "response"})
    body = validate_request(job["request"])
    require(body["operation"] == "resolve" and job["action"] == LOCAL_ACTION
            and job["state"] == "done" and job["claimed"] is False
            and job["request_id"] == body["request_id"] and job["path"] == body["path"]
            and job["fingerprint"] == digest(body)
            and text(job["server_epoch"]) and text(job["instance_id"], 160))
    proof = job["resolution"]
    fields(proof, {"schema_version", "failed_job_checksum", "source_entry_request_id",
                   "master_reference_request_id", "source_probe_checksum", "master_probe_checksum",
                   "checked_at", "resolved_at"})
    require(type(proof["schema_version"]) is int and proof["schema_version"] == 1
            and finite(proof["checked_at"]) and text(proof["resolved_at"]))
    require(datetime.fromisoformat(proof["resolved_at"]).tzinfo == UTC)


def validate_resolution(ledger, job):
    validate_local_job(job)
    body, proof = job["request"], job["resolution"]
    failed, source, master = failure_context(ledger, body)
    require(proof["failed_job_checksum"] == digest(failed)
            and proof["source_entry_request_id"] == source["job"]["request_id"]
            and proof["master_reference_request_id"] == master["request_id"])
    require(len({body["request_id"], body["failed_request_id"], body["master_probe_request_id"],
                 body["source_probe_request_id"]}) == 4)
    probes = {}
    for scope in ("master", "source"):
        probe = checked_probe(ledger, ledger.jobs.get(body[f"{scope}_probe_request_id"]),
                              body, scope)
        require(proof[f"{scope}_probe_checksum"] == digest(probe)
                and probe["server_epoch"] == job["server_epoch"]
                and probe["instance_id"] == job["instance_id"]
                and probe["resolve_probe"]["completed_at"] <= proof["checked_at"]
                and 0 <= proof["checked_at"] - probe["resolve_probe"]["started_at"]
                < RESOLUTION_TTL)
        probes[scope] = probe
    require(probes["source"]["intent"]["master_probe_request_id"] == probes["master"]["request_id"]
            and body["expected_token"] == probes["source"]["response"]["snapshot"]["expected_token"]
            and same(job["response"], resolution_receipt(job, failed)))


def live_probe(service, ledger, body, scope):
    probe = checked_probe(ledger, ledger.jobs.get(body[f"{scope}_probe_request_id"]), body, scope)
    now = service.clock()
    require(probe["server_epoch"] == service.epoch and probe["instance_id"] == service.instance
            and 0 <= now - probe["resolve_probe"]["started_at"] < RESOLUTION_TTL
            and 0 <= now - service.seen <= 5, "stale_token", 409)
    return probe


def cached_probe(service, probe, token=None):
    require(service.cache is not None, "stale_token", 409)
    snapshot, expires = service.cache
    require(service.cache_request_id == probe["request_id"]
            and service.clock() < expires and same(snapshot, probe["response"]["snapshot"])
            and (token is None or snapshot["expected_token"] == token), "stale_token", 409)


def resolution_admission(service, ledger, body):
    failed, source, master = failure_context(ledger, body)
    require(body["failed_request_id"] not in ledger.resolutions, "resolution_conflict", 409)
    session = ledger.session(body)
    require([j["request_id"] for j in session["blocked"]] == [failed["request_id"]],
            "session_blocked", 409)
    require(session["candidates"][source["candidate_id"]]["head"]["job"]["request_id"]
            == source["job"]["request_id"]
            and max(e["version"] for e in session["candidates"][source["candidate_id"]]["history"])
            + 1 == failed["workflow"]["version"], "resolution_not_allowed", 409)
    require(service.active is None, "busy", 409)
    from . import snapshot_timing_probe
    require(not any(j["action"] in snapshot_timing_probe.ACTIONS
                    and snapshot_timing_probe.lifecycle_unfinished(j.get("response") or {})
                    for j in ledger.jobs.values()), "session_blocked", 409)
    # Block bridge-wide: neither current file identity nor restart/new executor
    # proves a historical side effect stopped or was unrelated (aliases can change).
    require(not any(j["action"] in SIDE_EFFECT_ACTIONS
                    and j["state"] in {"queued", "claimed", "unknown"}
                    for j in ledger.jobs.values()), "session_blocked", 409)
    require(service.instance is not None and 0 <= service.clock() - service.seen <= 5,
            "stale_token", 409)
    return failed, source, master


async def resolve_dispatch(service, ledger, body, request):
    failed, source, master = resolution_admission(service, ledger, body)
    if body["operation"] == "resolve_inspect":
        if body["scope"] == "source":
            parent = live_probe(service, ledger, body, "master")
            cached_probe(service, parent)
        reference = master["baseline"] if body["scope"] == "master" else failed["baseline"]
        primitive = {"action": "work_snapshot", "path": body["path"],
                     "target": target_of(reference)}
        binding = probe_binding(failed, source, master, service.clock())
        reply = await service.call(primitive, request, intent=body, resolve_probe=binding)
        fresh = load(service)
        job = fresh.jobs[reply["request_id"]]
        return project(service, fresh, job)
    master_probe = live_probe(service, ledger, body, "master")
    source_probe = live_probe(service, ledger, body, "source")
    require(source_probe["intent"]["master_probe_request_id"] == master_probe["request_id"],
            "resolution_evidence_invalid", 409)
    cached_probe(service, source_probe, body["expected_token"])
    from .snapshot_timing_bridge import reserved
    reserved(service, body["request_id"])
    job = {"action": LOCAL_ACTION, "request_id": body["request_id"], "path": body["path"],
           "request": body, "fingerprint": digest(body), "state": "done", "claimed": False,
           "server_epoch": service.epoch, "instance_id": service.instance,
           "resolution": {"schema_version": 1, "failed_job_checksum": digest(failed),
               "source_entry_request_id": source["job"]["request_id"],
               "master_reference_request_id": master["request_id"],
               "source_probe_checksum": digest(source_probe),
               "master_probe_checksum": digest(master_probe), "checked_at": service.clock(),
               "resolved_at": datetime.now(UTC).isoformat()}}
    job["response"] = resolution_receipt(job, failed)
    validate_resolution(ledger, job)
    # Snapshots are already complete in the referenced same-journal probes. No second store
    # or redundant full settings copies. Check the entire record before consuming the cache.
    decode(encoded({"version": 1, "job": job, "checksum": digest(job)}),
           MAX_RECORD_BYTES, STORAGE_DEPTH)
    try:
        service.store.admit()
    except OSError:
        service.poison(job)
        raise
    service.cache = None  # Bridge-only invalidation, not a claim about Lua token consumption.
    try:
        service.record(job, "resolve_prepared")
        # Audit/admission IO may have exhausted the window. Recheck immediately before save.
        for scope in ("master", "source"):
            live_probe(service, ledger, body, scope)
        job["resolution"]["checked_at"] = service.clock()
        validate_resolution(ledger, job)

        def before_replace():
            # A single final clock sample covers BOTH probes after all validation and IO.
            now = service.clock()
            require(all(p["resolve_probe"]["completed_at"] <= now
                        and 0 <= now - p["resolve_probe"]["started_at"] < RESOLUTION_TTL
                        for p in (master_probe, source_probe))
                    and 0 <= now - service.seen <= 5, "stale_token", 409)

        service.persist(job, before_replace=before_replace)
    except OSError:
        service.poison(job)
        raise
    return copy.deepcopy(job["response"])


def _read_journal(store, job_ids, archive_body=None):
    """Pure read/projection: the worker receives no Bridge or live mutable job objects."""
    try:
        ledger = store.load(with_ledger=True, require_archive_history=archive_body is not None)
        require(ledger.jobs.keys() == job_ids)
    except (OSError, Failure, KeyError, TypeError, ValueError, AttributeError,
            IndexError, RecursionError):
        raise OSError("invalid workbench journal") from None
    # These private projections immediately follow the one complete validation above.
    # No reusable validation flag/cache is attached to the Ledger or supplied by callers.
    projection = None
    if archive_body is not None:
        if archive_body["operation"] == "archives":
            projection = snapshot_archive._query(ledger, archive_body)
        elif archive_body["request_id"] not in ledger.jobs:
            try:
                projection = snapshot_archive._plan_candidate(ledger, archive_body)
            except Failure as exc:
                projection = exc  # Main-loop gate/active checks retain their error precedence.
    return ledger, projection


def load(service):
    require(not service.closing, "busy", 409)
    service.healthy()
    try:
        return _read_journal(service.store, frozenset(service.jobs))[0]
    except OSError:
        service.failed = True
        raise Failure("storage_failed", 503, written=True, durable=False) from None


async def load_async(service, archive_body=None):
    """Bound readers and serialize their initial snapshots, preserving local idempotency."""
    require(not service.closing, "busy", 409)
    service.healthy()
    require(service.journal_read_waiters < JOURNAL_READ_LIMIT, "busy", 409)
    service.journal_read_waiters += 1
    try:
        async with service.journal_read_lock:
            return await _load_async(service, archive_body)
    finally:
        service.journal_read_waiters -= 1


async def _read_outcome(store, job_ids, archive_body):
    # A detached cancelled caller still needs its exception handled, not logged by
    # asyncio.shield as an unhandled background task failure (Python 3.14+).
    try:
        return await asyncio.to_thread(_read_journal, store, job_ids, archive_body), None
    except Exception as exc:
        return None, exc


async def _load_async(service, archive_body):
    """One bounded read, never a retry; accept only a stable successful journal revision.

    Cancellation does not release the slot while its thread is still reading. Only IDs
    are copied on the event loop, not hundreds of MiB of opaque SDK settings.
    """
    require(not service.closing, "busy", 409)  # Recheck after acquiring the read lock.
    service.healthy()
    require(service.journal_read_task is None or service.journal_read_task.done(), "busy", 409)
    revision = service.journal_revision
    task = asyncio.create_task(_read_outcome(
        service.store, frozenset(service.jobs), archive_body))
    service.journal_read_task = task

    def finished(completed):
        if service.journal_read_task is completed:
            service.journal_read_task = None
        if not completed.cancelled():
            failure = completed.result()[1]
            # Cancellation cannot hide a stable corrupt read. This callback, like all
            # Bridge state writes, runs on the event loop after synchronous persists.
            if isinstance(failure, OSError) and service.journal_revision == revision:
                service.failed = True

    task.add_done_callback(finished)
    result, failure = await asyncio.shield(task)
    # A synchronous persist/SDK completion can run while the thread enumerates files.
    # Check BEFORE interpreting a read failure: mixed generations are busy, not poison.
    require(not service.closing, "busy", 409)
    service.healthy()
    require(service.journal_revision == revision, "busy", 409)
    if isinstance(failure, OSError):
        service.failed = True
        raise Failure("storage_failed", 503, written=True, durable=False) from None
    if failure is not None:
        raise failure
    return result


def bound_cache(service, body):
    require(service.cache is not None, "stale_token", 409)
    baseline, _ = service.cache
    require(baseline["expected_token"] == body["expected_token"]
            and baseline["path"] == body["path"], "stale_token", 409)
    # TTL, worker generation and availability are deliberately left to the primitive.
    return baseline


def assert_unblocked(session):
    require(not session["blocked"], "session_blocked", 409)


def plan(service, ledger, body):
    op = body["operation"]
    session = ledger.sessions.get(body["session_id"])
    if session:
        ledger.session(body, created=False)
        assert_unblocked(session)
    if op == "start":
        require(session is None or session["start"] is None, "session_exists", 409)
        baseline = bound_cache(service, body)
        # Ownership comes only from durable creations, including low-level D5 jobs.
        for job in ledger.jobs.values():
            if (job["action"] == "work_apply" and successful(job)
                    and job["workflow"]["session_id"] == body["session_id"]
                    and target_of(job["response"]["snapshot"]) == target_of(baseline)):
                raise Failure("source_same_session", 409)
        cid, version = "main", 0
        mode = "work" if body["mode"] == "working" else "version"
    else:
        session = ledger.session(body)
        cid = body["candidate_id"]
        if op in {"candidate", "replay"}:
            require(cid not in session["candidates"], "candidate_exists", 409)
            source = ledger.select(session, body["source_candidate_id"], body["source_version"])
            mode = ("replay" if op == "replay" else
                    "work" if session["start"]["intent"]["mode"] == "working" else "version")
            version = 0
        else:
            source = ledger.select(session, cid)
            candidate = session["candidates"][cid]
            version = max(e["version"] for e in candidate["history"]) + 1
            require(version <= 999999, "version_limit", 409)
            mode = "version" if op == "version" or candidate["kind"] == "episode" else "continue"
        baseline = bound_cache(service, body)
        if mode == "continue":
            # Preserve Python protection errors ahead of generic drift, without
            # treating a name as ownership. The primitive still checks generation.
            for job in ledger.jobs.values():
                if (job["action"] == "work_apply" and successful(job)
                        and job["workflow"]["mode"] == "version"
                        and target_of(job["response"]["snapshot"]) == target_of(baseline)):
                    raise Failure("immutable_version", 409)
            require(not protected_name(baseline["copy_name"]), "protected_photo", 409)
        drift(baseline, source)
    return {"action": "work_apply", "path": body["path"], "request_id": body["request_id"],
            "expected_token": body["expected_token"],
            "params": copy.deepcopy(body.get("params", {})),
            "workflow": {"mode": mode, "session_id": body["session_id"],
                         "candidate_id": cid, "version": version}} | (
                             {"confirmed": body["confirmed"]} if "confirmed" in body else {})


def diff_settings(left, right, pointer=""):
    """JSON pointers with explicit presence bits: missing is different from null."""
    if same(left, right):
        return []
    if isinstance(left, dict) and isinstance(right, dict):
        items = sorted(left.keys() | right.keys())
    elif isinstance(left, list) and isinstance(right, list):
        items = range(max(len(left), len(right)))
    else:
        return [{"path": pointer, "left_exists": True, "right_exists": True,
                 "left": copy.deepcopy(left), "right": copy.deepcopy(right)}]
    result = []
    for key in items:
        path = pointer + "/" + str(key).replace("~", "~0").replace("/", "~1")
        has_left = key in left if isinstance(left, dict) else key < len(left)
        has_right = key in right if isinstance(right, dict) else key < len(right)
        if has_left and has_right:
            result.extend(diff_settings(left[key], right[key], path))
        else:
            item = {"path": path, "left_exists": has_left, "right_exists": has_right}
            if has_left:
                item["left"] = copy.deepcopy(left[key])
            if has_right:
                item["right"] = copy.deepcopy(right[key])
            result.append(item)
    return result


def describe(session, body):
    blocked = sorted(session["blocked"], key=lambda j: j["request_id"])
    pending = [{"request_id": j["request_id"], "operation": j["intent"]["operation"],
                "state": j["state"], "code": (j.get("response") or {}).get("code", "pending"),
                "may_have_written": j["state"] == "unknown" or j["claimed"]
                or (j.get("response") or {}).get("may_have_written", False)} for j in blocked]
    start = session["start"]
    return {"session_id": body["session_id"], "mode": start["intent"]["mode"] if start else None,
            "source": target_of(start["baseline"]) if start else None,
            "blocked": bool(blocked), "pending": pending,
            "resolutions": [resolution_index(j) for j in sorted(
                session["resolutions"], key=lambda j: j["request_id"])],
            "status": "pending" if any(j["state"] in {"queued", "claimed"} for j in blocked)
            else "blocked" if blocked else "ready" if start else "not_started",
            "candidates": {cid: {"kind": c["kind"], "head": public_entry(c["head"]),
                                  "versions": [public_entry(e) for e in c["versions"].values()]}
                           for cid, c in sorted(session["candidates"].items())}}


def inspection_entry(ledger, job):
    """Resolve only the receipt bound at admission, never infer provenance from settings."""
    body = job["intent"]
    ledger.session(body)
    entry_id = job.get("inspection_entry_id")
    # Legacy inspections have no reliable admission revision. Do not guess a head
    # from settings, timestamps or the current head, and do not rewrite the journal.
    require(entry_id is not None, "inspection_unbound", 409)
    require(text(entry_id, 80) and REQUEST_ID.fullmatch(entry_id),
            "inspection_binding_invalid", 409)
    entry = ledger.entries.get(entry_id)
    require(entry is not None and entry["session_id"] == body["session_id"]
            and entry["candidate_id"] == body["candidate_id"]
            and entry["job"]["path"] == job["path"]
            and target_of(entry["snapshot"]) == job["target"],
            "inspection_binding_invalid", 409)
    if "version" in body:
        require(entry["immutable"] and entry["version"] == body["version"],
                "inspection_binding_invalid", 409)
    else:
        require(entry["operation"] != "version" or entry["kind"] == "episode",
                "inspection_binding_invalid", 409)
    return entry


def project(service, ledger, job):
    reply = service.reply(job)
    if job["action"] in LOCAL_ACTIONS:
        return reply
    if (job.get("intent") or {}).get("operation") == "resolve_inspect":
        if reply.get("ok") is True:
            failed, _, master = failure_context(ledger, job["intent"])
            is_master = job["intent"]["scope"] == "master"
            reference = master["baseline"] if is_master else failed["baseline"]
            if not matches(reply["snapshot"], reference):
                raise Failure("master_drift" if is_master else "source_drift", 409,
                              path=job["path"], request_id=job["request_id"])
            reply = copy.deepcopy(reply) | {"resolve_probe": public_probe(job)}
        return reply
    if job["action"] == "work_apply" and job["state"] == "unknown":
        reply = reply | {"may_have_written": True}
    if reply.get("ok") is True:
        if job["action"] == "work_snapshot":
            try:
                entry = inspection_entry(ledger, job)
                drift(job["response"]["snapshot"], entry)
            except Failure as exc:
                raise Failure(exc.code, exc.status, path=job["path"],
                              request_id=job["request_id"]) from None
        else:
            entry = ledger.entries[job["request_id"]]
        reply = copy.deepcopy(reply)
        reply["workbench"] = metadata(entry) | {"operation": job["intent"]["operation"]}
    return reply


async def _dispatch(service, body, request):
    validate_request(body)
    body = copy.deepcopy(body)  # A direct caller must not change an awaiting request's identity.
    operation = body["operation"]
    if operation in MUTATIONS | {"inspect", "archive_plan"} | RESOLUTION_ACTIONS:
        # Inspect changes the actual SDK selection: patch/full + root, before photo IO.
        # Even idempotent write requests remain write-authorized.
        service.gate()
    service.photo(body["path"])
    ledger, archive_projection = await load_async(
        service, body if operation in {"archives", "archive_plan"} else None)
    # Everything from here through admission remains synchronous. In particular live
    # cache/TTL and BOTH resolution scopes are checked after, never before, this await.
    if operation in MUTATIONS | {"inspect", "archive_plan"} | RESOLUTION_ACTIONS:
        service.gate()
    service.photo(body["path"])
    if (operation == "result"
            or operation in MUTATIONS | {"resolve", "archive_plan"}
            and body["request_id"] in ledger.jobs):
        job = ledger.jobs.get(body["request_id"])
        if operation == "result":
            require(job is not None and (job.get("intent") is not None
                                         or job["action"] in LOCAL_ACTIONS), "not_found", 404)
            require(job["path"] == body["path"], "target_mismatch", 409)
        else:
            require(same(job["request"] if job["action"] in LOCAL_ACTIONS else job.get("intent"),
                         body), "request_id_conflict", 409)
        reply = project(service, ledger, job)
        if operation == "result" and reply.get("code") == "unknown_outcome":
            reply = reply | {"may_have_written": True}
        return reply
    if operation == "archives":
        return archive_projection
    if operation == "archive_plan":
        return snapshot_archive._persist_plan(service, ledger, body, archive_projection)
    if operation in RESOLUTION_ACTIONS:
        return await resolve_dispatch(service, ledger, body, request)
    if operation in MUTATIONS:
        # Do this BEFORE deriving versions or reading the cache consumed by an
        # active primitive. There is no await until Bridge.call has persisted.
        require(service.active is None, "busy", 409)
        primitive = plan(service, ledger, body)
        await service.call(primitive, request, intent=body)
        fresh = load(service)
        job = fresh.jobs.get(body["request_id"])
        require(job is not None, "storage_failed", 503)
        # The primitive's outcome is authoritative only once it is in the journal.
        return project(service, fresh, job)
    session = ledger.session(body, created=operation != "get")
    if operation == "get":
        require(session["start"] is not None or session["blocked"], "not_found", 404)
        return {"ok": True, "code": "ok", "path": body["path"], "session": describe(session, body)}
    if operation == "diff":
        left = ledger.select(session, body["left_candidate_id"], body["left_version"])
        right = ledger.select(session, body["right_candidate_id"], body["right_version"])
        return {"ok": True, "code": "ok", "path": body["path"], "session_id": body["session_id"],
                "left": public_entry(left), "right": public_entry(right),
                "differences": diff_settings(left["snapshot"]["settings"],
                                             right["snapshot"]["settings"])}
    entry = ledger.select(session, body["candidate_id"], body.get("version"))
    primitive = {"action": "work_snapshot", "path": body["path"],
                 "target": target_of(entry["snapshot"])}
    reply = await service.call(primitive, request, intent=body,
                               inspection_entry_id=entry["job"]["request_id"])
    fresh = load(service)
    job = fresh.jobs.get(reply["request_id"])
    require(job is not None, "storage_failed", 503)
    # A concurrent write may have completed while the snapshot awaited its ACK.
    current = fresh.select(fresh.session(body), body["candidate_id"], body.get("version"))
    if successful(job) and current["job"]["request_id"] != entry["job"]["request_id"]:
        raise Failure("version_drift" if entry["immutable"] else "source_drift", 409,
                      path=job["path"], request_id=job["request_id"])
    return project(service, fresh, job)


async def dispatch(service, body, request):
    """Bridge entry point; result lookup failures must never assert an old write was safe."""
    operation = body.get("operation") if isinstance(body, dict) else None
    request_id = body.get("request_id") if isinstance(body, dict) else None
    try:
        return await _dispatch(service, body, request)
    except Failure as exc:
        if exc.code == "storage_failed":
            raise Failure("storage_failed", 503, written=True, durable=False) from None
        if operation == "result":
            raise Failure(exc.code, exc.status, **(exc.details | {"written": True})) from None
        if (exc.code == "busy" and isinstance(operation, str) and operation in MUTATIONS
                and isinstance(request_id, str)):
            prior = service.jobs.get(request_id)
            if (prior is not None and prior["action"] in SIDE_EFFECT_ACTIONS
                    and (prior["claimed"] or prior["state"] == "unknown"
                         or (prior.get("response") or {}).get("may_have_written") is True)):
                # An async rejection admitted nothing but cannot negate an earlier write.
                # Inspect the current journal: the old SDK ACK may have committed meanwhile.
                raise Failure(exc.code, exc.status, **(exc.details | {"written": True})) from None
        raise
    except OSError:
        # Bridge poisons itself on failed persistence. Do not disclose another
        # active job's paths or an undurable observed SDK result through this layer.
        raise Failure("storage_failed", 503, written=True, durable=False) from None
