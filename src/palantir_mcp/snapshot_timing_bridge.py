"""Explicit B2 experiment coordination; ordinary Apply and B1 stay independent.

One experiment reserves its child IDs and slot before delivery. The embedded
create is a real, separately journaled B1 invocation, not a projected permission.
No recovery path replays a child or turns experiment evidence into an AI version.
"""

import asyncio
import copy
from time import monotonic

from . import snapshot_timing_probe as contract
from . import snapshot_write_probe as b1

CLAIM_WAIT = 25


def parents(jobs):
    return [job for job in jobs.values() if job["action"] == contract.ACTION]


def parent_for(jobs, request_id):
    for parent in parents(jobs):
        if request_id in {parent["apply"]["request_id"], parent["create"]["request_id"],
                          parent["observation_request_id"]}:
            return parent
    return None


def reserved(service, request_id):
    from .bridge import require

    require(parent_for(service.jobs, request_id) is None, "request_id_conflict", 409)


def policy(service, parent, *, admission=True):
    from .bridge import require

    if admission:
        require(service.snapshot_timing_probe_enabled,
                "snapshot_timing_probe_disabled", 403)
        service.gate()
        permit = service.write_probe_policy(parent["create"])
        if "create_job" in parent:
            require(b1.wire_equal(permit, parent["create_job"]["permit"]),
                    contract.SCOPE_ERROR, 409)
    service.probe_policy(parent, admission=admission)


def owned(service, baseline, durable=None):
    """Only successful ordinary D3 creations, never D5/D6 or failed-copy adoption."""
    from .bridge import digest, require, target_of

    service.writable(baseline)
    require(baseline["is_virtual_copy"] is True, contract.SCOPE_ERROR, 409)
    require(service.creation(baseline) is None, contract.SCOPE_ERROR, 409)
    matches = []
    for job in service.jobs.values():
        result = job.get("response") or {}
        if (job["action"] == "apply" and job["state"] == "done"
                and result.get("ok") is True and result.get("changed") is True
                and job["server_epoch"] == service.epoch
                and job["instance_id"] == service.instance
                and result["snapshot"]["photo_id"] != job["baseline"]["photo_id"]
                and target_of(result["snapshot"]) == target_of(baseline)):
            matches.append(job)
    require(len(matches) == 1, contract.SCOPE_ERROR, 409)
    durable = service.store.load() if durable is None else durable
    owner = matches[0]
    require(owner["request_id"] in durable
            and digest(durable[owner["request_id"]]) == digest(owner), contract.SCOPE_ERROR, 409)
    return owner


def references(service, parent):
    from .bridge import digest, require

    durable = service.store.load()
    require(parent["request_id"] in durable
            and digest(durable[parent["request_id"]]) == digest(parent),
            contract.SCOPE_ERROR, 409)
    contract.validate_references(parent, durable, service.epoch, service.instance)
    owned(service, parent["baseline"], durable)


def budget(parent, listing):
    """Forecast known repeated evidence; SDK growth is still checked on final ACK.

    This is a private size model, never returned or persisted as observed data.
    Lua repeats the check with freshly read settings/listing before any setter.
    """
    from .bridge import MAX_BODY, Failure, encoded, require

    before = parent["baseline"]
    settings = before["settings"] | parent["changes"]
    model = {"result": {"timing_probe": {
        "apply_result": {"snapshot": before | {"settings": settings}},
        "create_result": {"write_probe": {
            "before": {"settings": before["settings"], "listing": listing},
            "after": {"settings": settings, "listing": listing}}},
        "observation_result": {"probe": {"settings": settings, "listing": listing}},
        "planned_request": contract.compiled_job(parent),
    }}}
    try:
        b1.wire(model)
        slack, stack = 0, [model]
        while stack:
            item = stack.pop()
            if isinstance(item, dict):
                stack.extend(item.values())
            elif isinstance(item, list):
                stack.extend(item)
            elif type(item) in (int, float):
                slack += max(0, 24 - len(encoded(item)))
        # Four copies of possible SDK growth plus unknown metadata/return values.
        require(len(encoded(model)) + slack + 128 * 1024 <= MAX_BODY, "result_invalid", 409)
    except Failure:
        raise Failure("result_invalid", 409) from None


async def dispatch(service, body, request):
    from .bridge import MAX_JOBS, Failure, digest, require, target_of, validate_targets

    contract.validate_request(body)
    policy(service, body)
    rid = body["request_id"]
    reserved(service, rid)
    if rid in service.jobs:
        prior = service.jobs[rid]
        require(prior["fingerprint"] == digest(body), "request_id_conflict", 409)
        service.healthy(prior)
        return service.reply(prior)
    service.healthy(body)
    require(service.active is None, "busy", 409)
    ids = {rid, body["apply"]["request_id"], body["create"]["request_id"],
           body["observation_request_id"]}
    for child_id in ids:
        reserved(service, child_id)
        require(child_id not in service.jobs, "request_id_conflict", 409)
    require(service.cache is not None, "stale_token", 409)
    baseline, expires = service.cache
    require(service.clock() < expires and service.clock() - service.seen <= 5
            and baseline["instance_id"] == service.instance
            and body["apply"]["expected_token"] == baseline["expected_token"],
            "stale_token", 409)
    require(target_of(baseline) == body["target"], contract.SCOPE_ERROR, 409)
    owner = owned(service, baseline)
    try:
        changes = validate_targets(body["apply"]["params"], baseline["settings"])
    except ValueError:
        raise Failure("invalid_params") from None
    require(bool(changes), contract.SCOPE_ERROR, 409)
    service.write_probe_references(body["create"])
    deadline = monotonic() + service.wait_seconds
    common = {"protocol": 1, "server_epoch": service.epoch, "instance_id": service.instance,
              "state": "queued", "claimed": False, "response": None, "deadline": deadline}
    create = copy.deepcopy(body["create"])
    child = {**create, **common, "request": create, "fingerprint": digest(create),
             "baseline": None, "changes": {}, "token_expires": None,
             "permit": service.write_probe_policy(create)}
    parent = {**copy.deepcopy(body), **common, "request": copy.deepcopy(body),
              "fingerprint": digest(body), "baseline": copy.deepcopy(baseline),
              "changes": changes, "token_expires": expires, "create_job": copy.deepcopy(child),
              "ownership": {"request_id": owner["request_id"], "checksum": digest(owner)}}
    contract.validate_job(parent)
    contract.compiled_job(parent)  # Bound the combined envelope before any reservation.
    capability = service.store.load()[child["capability_request_id"]]
    budget(parent, capability["response"]["probe"]["listing"])
    require(len(service.jobs) + 2 <= MAX_JOBS, "queue_capacity", 409)
    try:
        service.store.admit()
        # Parent first: an interrupted group admission is invalid on load, never
        # an apparently independent queued B1 write. No await before both fsyncs.
        service.persist(parent, "started")
        service.store.admit()
        service.persist(child, "started")
    except Failure:
        if rid in service.jobs:
            service.poison(parent)
            raise service.storage_failure(parent) from None
        raise
    except OSError:
        service.poison(parent)
        raise
    service.active = rid
    service.cache = service.cache_request_id = service.mask_capabilities = None
    event = service.events[rid] = asyncio.Event()
    try:
        while not event.is_set():
            current = service.jobs[rid]
            remaining = current.get("timing_deadline", deadline) - monotonic()
            if remaining <= 0 or await request.is_disconnected():
                break
            try:
                await asyncio.wait_for(event.wait(), min(remaining, .025))
            except TimeoutError:
                pass
    finally:
        try:
            current = service.jobs[rid]
            if not service.failed and current["state"] in {"queued", "claimed"}:
                transition(service, current, "unknown" if current["claimed"] else "expired")
        finally:
            service.events.pop(rid, None)
    return service.reply(service.jobs[rid])


def transition(service, parent, state):
    from .bridge import error

    if parent["state"] in {"done", "expired", state}:
        return parent
    child = service.jobs[parent["create"]["request_id"]]
    if state == "unknown" and not parent["claimed"]:
        if child["claimed"]:
            # Partial durable claim: conservatively reserve the parent too.
            parent = {**parent, "claimed": True}
        else:
            state = "expired"  # Neither reservation was deliverable; never requeue.
    # Update child first. A claimed child remains uncertain even if the SDK has
    # not started yet; absence of an ACK is never proof it was not invoked.
    if child["state"] not in {"done", "expired", state}:
        service.persist({**child, "state": state, "response": error(
            "expired" if state == "expired" else "unknown_outcome", child["claimed"])}, state)
    parent = {**parent, "state": state, "response": error(
        "expired" if state == "expired" else "unknown_outcome", parent["claimed"])}
    service.persist(parent, state)
    if event := service.events.get(parent["request_id"]):
        event.set()
    if state == "expired":
        service.active = None
    return parent


def claim(service, parent):
    from .bridge import require

    policy(service, parent)
    references(service, parent)
    require(service.clock() < parent["token_expires"], "stale_token", 409)
    child = service.jobs[parent["create"]["request_id"]]
    require(child["state"] == "queued" and child["claimed"] is False,
            contract.SCOPE_ERROR, 409)
    child = {**child, "state": "claimed", "claimed": True}
    parent = {**parent, "state": "claimed", "claimed": True,
              "timing_deadline": monotonic() + CLAIM_WAIT}
    # Both reservations become durable before the compiled work can be delivered.
    service.persist(child)
    service.persist(parent)
    if monotonic() >= parent["deadline"]:
        transition(service, parent, "unknown")
        return False
    return contract.compiled_job(parent, child)


def prepare(service, parent, before):
    from .bridge import digest, require

    require(service.active == parent["request_id"]
            and parent["state"] in {"claimed", "unknown"}, "not_claimed", 409)
    policy(service, parent)
    references(service, parent)
    require(service.clock() < parent["token_expires"], "stale_token", 409)
    require(digest(before) == digest(parent["baseline"]), "stale_snapshot", 409)
    service.snapshot(before, parent)
    owned(service, before)
    try:
        path = service.store.backup(parent, before)
        if "backup_path" not in parent:
            service.persist({**parent, "backup_path": path}, "prepared")
    except OSError:
        service.poison(parent)
        raise
    return {"ok": True, "backup_path": path}


def result(service, parent, outcome):
    from .bridge import digest, error, require

    policy(service, parent, admission=False)
    contract.validate_job(parent)
    contract.validate_result(parent, outcome)
    durable = service.store.load()
    require(parent["request_id"] in durable
            and digest(durable[parent["request_id"]]) == digest(parent), contract.SCOPE_ERROR, 409)
    contract.validate_references(parent, durable, service.epoch, service.instance)
    child = durable[parent["create"]["request_id"]]
    nested = outcome.get("timing_probe") or {}
    create_result = nested.get("create_result")
    if create_result is not None:
        b1.validate_result_origin(child, create_result, durable)
    if parent["state"] == "done":
        require(digest(parent["response"]) == digest(outcome), "result_conflict", 409)
        return {"ok": True}
    require(service.active == parent["request_id"]
            and parent["state"] in {"claimed", "unknown"}, "not_claimed", 409)
    if create_result is not None and child["state"] == "done":
        require(b1.wire_equal(child["response"], create_result), "result_conflict", 409)
    # Freeze the whole validated observation before the first disk write. A child
    # fsync failure must not discard the only received Apply/task evidence.
    service.observed[parent["request_id"]] = copy.deepcopy(outcome)
    if create_result is not None:
        if child["state"] == "done":
            require(b1.wire_equal(child["response"], create_result), "result_conflict", 409)
        else:
            service.observed[child["request_id"]] = copy.deepcopy(create_result)
            service.persist({**child, "state": "done", "response": create_result}, "observed")
            service.observed.pop(child["request_id"])
    else:
        names = {event["event"] for event in nested.get("events", [])}
        known_not_called = outcome["may_have_written"] is False or (
            bool(nested) and "create_started" not in names)
        if child["state"] not in {"done", "expired"}:
            service.persist({**child, "state": "done" if known_not_called else "unknown",
                             "response": error("cancelled" if known_not_called
                                               else "unknown_outcome", not known_not_called)},
                            "failed" if known_not_called else "unknown")
    service.persist({**parent, "state": "done", "response": outcome}, "observed")
    service.observed.pop(parent["request_id"])
    child = service.jobs[child["request_id"]]
    service.active = (parent["request_id"] if contract.lifecycle_unfinished(outcome) else
                      child["request_id"] if child["state"] == "unknown" else None)
    service.cache = service.cache_request_id = service.mask_capabilities = None
    if event := service.events.get(parent["request_id"]):
        event.set()
    return {"ok": True}
