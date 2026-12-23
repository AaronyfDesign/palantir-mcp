-- Opt-in compiled worker only. No SDK work at require time, no workflow/archive behavior.
local Json = require 'Json'
local B1 = require 'SnapshotWriteProbe'
local Params = require 'Params'
local M = {}
local SETTINGS_RESERVE, METADATA_RESERVE = 16 * 1024, 64 * 1024
local function object(v) return type(v) == 'table' and v ~= Json.null and not Json.isArray(v) end
local function text(v, max)
    return type(v) == 'string' and #v > 0 and #v <= max and v:find('%S') ~= nil
        and not v:find('%c') and not v:find('\194[\128-\159]')
end
local function id(v) return text(v, 80) and not v:find('[^a-zA-Z0-9_-]') end
local function safeNumber(v)
    return type(v) == 'number' and v == v and math.abs(v) <= 9007199254740991
end
local function exact(v, keys)
    if not object(v) then return false end
    for k in pairs(v) do if not keys[k] then return false end end
    for k in pairs(keys) do if v[k] == nil then return false end end
    return true
end
local function sameTarget(a, b)
    return a.catalog_id == b.catalog_id and a.photo_id == b.photo_id and a.path == b.path
end
local parentKeys = {protocol=true, instance_id=true, server_epoch=true, request_id=true,
    action=true, path=true, target=true, placement=true, apply=true, create=true, observation_request_id=true}
local applyKeys = {protocol=true, instance_id=true, server_epoch=true, request_id=true,
    action=true, path=true, target=true, expected_token=true, params=true}
function M.validateJob(job)
    if not exact(job, parentKeys) or job.action ~= 'snapshot_timing_probe' or job.protocol ~= 1
        or not text(job.instance_id, 256) or not text(job.server_epoch, 256) or not id(job.request_id)
        or not id(job.observation_request_id) or not text(job.path, 4096)
        or (job.placement ~= 'same_task' and job.placement ~= 'after_task_exit')
        or not exact(job.target, {catalog_id=true, photo_id=true, path=true})
        or not text(job.target.catalog_id, 4096) or not text(job.target.photo_id, 256)
        or job.target.path ~= job.path then return false end
    local a, b = job.apply, job.create
    if not exact(a, applyKeys) or a.action ~= 'apply' or not id(a.request_id)
        or not text(a.expected_token, 1024) or not object(a.params)
        or not exact(a.target, {catalog_id=true, photo_id=true, path=true})
        or not B1.validateJob(b) or b.operation ~= 'create' then return false end
    for key, value in pairs(a.params) do
        if not text(key, 256) or type(value) ~= 'number' or value ~= value or math.abs(value) == math.huge then
            return false
        end
    end
    for _, child in ipairs({a, b}) do
        if child.protocol ~= job.protocol or child.instance_id ~= job.instance_id
            or child.server_epoch ~= job.server_epoch or child.path ~= job.path
            or not sameTarget(child.target, job.target) then return false end
    end
    local seen = {}
    for _, rid in ipairs({job.request_id, a.request_id, b.request_id, job.observation_request_id}) do
        if seen[rid] or rid == b.capability_request_id or rid == b.origin_request_id then return false end
        seen[rid] = true
    end
    return true
end
function M.observation(job)
    return {protocol=job.protocol, instance_id=job.instance_id, server_epoch=job.server_epoch,
        request_id=job.observation_request_id, action='snapshot_probe', path=job.path, target=job.target}
end

-- B1's path/provenance helpers are local, not exported. Keep these read-only
-- checks aligned with B1; the actual create ALWAYS reruns B1.execute unchanged.
local function canonical(path)
    if not text(path, 4096) or path:sub(1, 1) ~= '/' or path:find('\\', 1, true)
        or path:find('//', 1, true) or (#path > 1 and path:sub(-1) == '/') then return false end
    for part in path:gmatch('[^/]+') do if part == '.' or part == '..' then return false end end
    return true
end
local function forbidden(path) return (path:lower() .. '/'):find('/pictures/lightroom/', 1, true) ~= nil end
local function covered(path, roots)
    for _, root in ipairs(roots) do
        if root == '/' or path == root or path:sub(1, #root + 1) == root .. '/' then return true end
    end
    return false
end
local function contains(value, needle)
    if value == needle then return true end
    if type(value) == 'table' and value ~= Json.null then
        for k, v in pairs(value) do
            if (not Json.isArray(value) and k == needle) or contains(v, needle) then return true end
        end
    end
    return false
end
local function namedEntry(listing, name)
    local found, count, occurrences = nil, 0, 0
    local function scan(value)
        if type(value) ~= 'table' or value == Json.null then return end
        if object(value) then
            for _, item in pairs(value) do
                if item == name then found, count = value, count + 1; break end
            end
        end
        for _, item in pairs(value) do scan(item) end
    end
    if listing.status ~= 'returned' then return nil end
    scan(listing.values)
    if count ~= 1 then return nil end
    local function names(value)
        if value == name then occurrences = occurrences + 1 end
        if type(value) == 'table' and value ~= Json.null then
            for key, item in pairs(value) do names(key); names(item) end
        end
    end
    names(found)
    return occurrences == 1 and found or nil
end
-- Size the ENTIRE prospective parent ACK at its real wire depth, not separately
-- encodable children. This is a conservative admission budget, not SDK evidence.
local function aggregateBudget(parent, capability, ref, h)
    local job = parent.create
    local settings = Json.decode(Json.encode(capability.probe.settings))
    local function larger(key, value)
        -- Same-task can retain an old value; after-task can contain the planned
        -- absolute value. Budget the larger spelling without truncating either.
        local old = settings[key]
        if old == nil or #Json.encode(value) > #Json.encode(old) then settings[key] = value end
    end
    local wb = false
    for name, value in pairs(parent.apply.params) do
        local def = Params.byName[name]
        if def then
            larger(def.sdk, value)
            wb = wb or name == 'Temp' or name == 'Tint'
        end
        -- Unknown parameters still go through Apply's original validation and
        -- token consumption; this helper does not invent another parameter policy.
    end
    if wb then larger('WhiteBalance', 'Custom') end
    local params = {}
    for _, def in ipairs(Params.list) do params[def.name] = -9007199254740991 end
    local listing = capability.probe.listing
    local sample = {settings=settings, listing=listing}
    local invocation = {status='returned', return_count=8, types=Json.array(), values=Json.array()}
    for i = 1, 8 do invocation.types[i], invocation.values[i] = 'boolean', Json.null end
    local events = Json.array()
    for i = 1, 16 do events[i] = {event='observation_task_exit_observed', at=-9007199254740991} end
    local snapshot = {catalog_id=parent.target.catalog_id, photo_id=parent.target.photo_id,
        path=parent.path, is_virtual_copy=true, copy_name=ref.copy_name, settings=settings,
        params=params, instance_id=parent.instance_id, expected_token=parent.apply.expected_token,
        lastEditTime=-9007199254740991, editCount=-9007199254740991}
    local result = {ok=true, code='ok', may_have_written=true, timing_probe={
        phase='timing', target=parent.target, placement=parent.placement,
        apply_request_id=parent.apply.request_id, create_request_id=job.request_id,
        observation_request_id=parent.observation_request_id, events=events,
        content_verified=false, catalog_verified=false,
        apply_result={ok=true, code='ok', changed=true, snapshot=snapshot,
            source=parent.target, sdk_verified=true, history_verified=false, preview_verified=false, backup_path=''},
        create_result={ok=true, code='ok', may_have_written=true, write_probe={
            phase='signature', target=job.target, capability_request_id=job.capability_request_id,
            operation=job.operation, name=job.name, call=job.call, selector=job.selector,
            origin_request_id=job.origin_request_id, before=sample, after=sample, invocation=invocation,
            timing={clock='LrDate.currentTime', call_started=-9007199254740991,
                call_finished=-9007199254740991, observation_finished=-9007199254740991},
            content_verified=false, catalog_verified=false, task_completed_at=Json.null,
            catalog_first_visible_at=Json.null}},
        observation_result={ok=true, code='ok', may_have_written=false, probe={
            phase='capability', target=parent.target, members=capability.probe.members,
            listing=listing, settings=settings, mutation_performed=false, content_verified=false}},
    }}
    -- Aliased tables above are serialized/visited independently in every location:
    -- 4 settings copies and 3 full listings. Numeric slack in h.bound accounts for
    -- short numbers expanding to 24-byte JSON spellings in each copy. Unknown SDK
    -- additions get 16 KiB/copy; 64 KiB covers future backup/token/diagnostics and
    -- invocation metadata. Allow the known new name in both post-create listings
    -- without guessing an SDK entry schema. Larger/unpredictable SDK growth can
    -- STILL fail the final bound; no truncation, retries or guarantee is implied.
    h.bound(h.envelope(parent, result), 4 * SETTINGS_RESERVE + METADATA_RESERVE + 2 * #Json.encode(job.name))
end
function M.preflight(run, parent, h)
    local job, fail, owner = parent.create, h.fail, run.owner
    if owner.snapshotSeenCount >= 2048 then fail('replay_limit') end
    local permit = job.permit
    if not permit or #permit.operations == 0 then fail('snapshot_timing_probe_disabled') end
    local allowed = false
    for _, op in ipairs(permit.operations) do if op == 'create' then allowed = true end end
    if not allowed then fail('snapshot_write_probe_forbidden') end
    if permit.catalog_id ~= job.target.catalog_id then fail('snapshot_write_probe_scope_mismatch') end
    local cap = owner.snapshotCapabilities[job.capability_request_id]
    if owner.snapshotEpoch ~= job.server_epoch or not cap or cap.epoch ~= job.server_epoch
        or not sameTarget(cap.target, job.target) then fail('snapshot_write_probe_gate_required') end
    local function provenance()
        if job.origin_request_id ~= Json.null then
            local origin = owner.snapshotOrigins[job.origin_request_id]
            if not origin or not origin.entry or origin.epoch ~= job.server_epoch or origin.name ~= job.name
                or origin.capability_request_id ~= job.capability_request_id
                or not sameTarget(origin.target, job.target) then fail('snapshot_write_probe_scope_mismatch') end
            return origin
        end
    end
    provenance()
    h.protect({copy_name=job.name})
    local ref = run:selection(true)
    h.validateTarget(job, ref)
    run:timingOwned(ref)
    local paths = run:sdk('LrPathUtils')
    local standardize, resolve = h.method(paths, 'standardizePath'), h.method(run.files, 'resolveAllAliases')
    local exists, execute = h.method(run.files, 'exists'), h.method(run.tasks, 'execute')
    local function pathGuard()
        local catalog, photo = job.target.catalog_id, job.target.path
        if not canonical(catalog) or not canonical(photo) or forbidden(catalog) or forbidden(photo)
            or not catalog:match('%.lrcat$') or photo:lower():find('%.lrcat') then
            fail('snapshot_write_probe_scope_mismatch')
        end
        for _, root in ipairs(permit.allow_roots) do
            if not canonical(root) or forbidden(root) then fail('snapshot_write_probe_scope_mismatch') end
        end
        if not covered(catalog, permit.allow_roots) or not covered(photo, permit.allow_roots) then
            fail('snapshot_write_probe_scope_mismatch')
        end
        local checks, seen = {}, {}
        local function check(path)
            if run:call(standardize, path) ~= path or run:call(resolve, path) ~= path then
                fail('snapshot_write_probe_scope_mismatch')
            end
            local current = ''
            for part in path:gmatch('[^/]+') do
                current = current .. '/' .. part
                if not seen[current] then
                    seen[current] = true
                    checks[#checks + 1] = '/bin/test ! -L ' .. "'" .. current:gsub("'", "'\\''") .. "'"
                end
            end
        end
        for _, root in ipairs(permit.allow_roots) do check(root) end
        for _, path in ipairs({catalog, photo}) do
            if run:call(exists, path) ~= 'file' then fail('file_unavailable') end
            check(path)
        end
        if #checks == 0 or run:call(execute, table.concat(checks, ' && ')) ~= 0 then
            fail('snapshot_write_probe_scope_mismatch')
        end
    end
    local function guard()
        run:guard(ref, true, nil, true)
        pathGuard()
        run:guard(ref, true, nil, true)
        run:timingOwned(ref)
        provenance()
    end
    guard()
    -- Original A reads the six candidates, settings and listing; private read-only
    -- mode neither consumes the Apply token nor registers a new capability.
    local a = run:snapshotProbe(M.observation(parent), true)
    a = B1.detach(run, a, h)
    if not a.ok then fail(a.code) end
    h.method(ref.photo, 'getDevelopSettings')
    if job.call.context == 'catalog_write' then h.method(ref.catalog, 'withWriteAccessDo') end
    guard()
    local listing, origin = a.probe.listing, provenance()
    if listing.status ~= 'returned' then fail('snapshot_write_probe_failed') end
    if not origin then
        if contains(listing.values, job.name) then fail('snapshot_write_probe_scope_mismatch') end
    else
        local named = namedEntry(listing, job.name)
        if not named or not h.equal(named, origin.entry) then fail('snapshot_write_probe_scope_mismatch') end
    end
    aggregateBudget(parent, a, ref, h) -- before Apply consumes its original token
    return {ok=true, code='ok', may_have_written=false}
end

local function failure(code, written) return {ok=false, code=code, may_have_written=written == true} end
-- api is a private closure capability supplied only by BridgeCommands. host is
-- the existing long-lived bridge task, NOT an extra supervisor task or executor.
function M.execute(job, api, host)
    local tasks, context, date = host.tasks, host.context, host.date
    local evidence = {phase='timing', target=job.target, placement=job.placement,
        apply_request_id=job.apply.request_id, create_request_id=job.create.request_id,
        observation_request_id=job.observation_request_id, apply_result=Json.null,
        create_result=Json.null, observation_result=Json.null, events=Json.array(),
        content_verified=false, catalog_verified=false}
    local fault, written, afterSetters, stranded = nil, false, false, false
    local function alive() return not fault and host.alive() == true end
    local function event(name)
        if fault then return false end
        local ok, at = tasks.pcall(date.currentTime)
        local events = evidence.events
        if not ok or not safeNumber(at) or #events >= 16 or (#events > 0 and at < events[#events].at) then
            fault = 'result_invalid'; return false
        end
        events[#events + 1] = {event=name, at=at}
        return true
    end
    local function child(phase, hook)
        local value, parentFault = api.run(phase, hook)
        if parentFault then fault = parentFault; return Json.null end
        if not object(value) or type(value.ok) ~= 'boolean' or type(value.code) ~= 'string' then
            written, fault = true, 'snapshot_timing_probe_failed'
            -- An invalid/missing child response is not an original B1/A receipt.
            -- Keep the slot null and carry the coordinator failure on the parent.
            return Json.null
        end
        written = written or value.may_have_written == true or (phase == 'apply' and value.changed == true)
        return value
    end
    local function create()
        if not alive() or not event('create_started') or not alive() then return end
        evidence.create_result = child('create')
        event('create_finished')
    end
    local function setters()
        afterSetters, written = true, true
        if event('setters_finished') and job.placement == 'same_task' then create() end
    end
    local supervisor = host.supervisor or coroutine.running()
    local function task(phase, fn)
        if not alive() then fault = fault or 'cancelled'; return false end
        local record = {}
        local clockOK, start = tasks.pcall(date.currentTime)
        if not clockOK or not safeNumber(start) then fault = 'result_invalid'; return false end
        if not alive() then fault = fault or 'cancelled'; return false end
        local last = start
        local scheduled = tasks.pcall(function()
            local schedulingCoroutine = coroutine.running()
            tasks.startAsyncTaskWithoutErrorHandler(function()
                -- Capture OUTSIDE SDK pcall/context: these may run in their own
                -- helper coroutines. Function return is NOT task-exit evidence.
                if record.co then record.scope = true; api.cancel(); return end
                record.co = coroutine.running()
                if not record.co or record.co == supervisor or record.co == schedulingCoroutine then
                    record.scope = true; api.cancel(); return
                end
                local ok = tasks.pcall(function()
                    context.callWithContext('PalantirTiming-' .. phase, function()
                        if record.entered then record.scope = true; api.cancel(); return end
                        record.entered = true
                        if not alive() then return end
                        if phase ~= 'preflight' and not event(phase .. '_task_started') then return end
                        if alive() then fn() end
                    end)
                end)
                record.clean = ok and record.entered == true -- after context body AND teardown return
            end, 'PalantirTiming-' .. phase)
        end)
        if not scheduled then
            stranded, written, fault = true, true, 'snapshot_timing_probe_failed'
            return false
        end
        for _ = 1, 4096 do
            if record.scope then
                fault, stranded, written = 'snapshot_timing_probe_scope_mismatch', true, true
                return false
            end
            if record.co and coroutine.status(record.co) == 'dead' then
                if not record.clean then fault = fault or 'snapshot_timing_probe_failed'; return false end
                if not host.alive() then fault = fault or 'cancelled'; return false end
                return phase == 'preflight' or event(phase .. '_task_exit_observed')
            end
            local ok, now = tasks.pcall(date.currentTime)
            if not ok or not safeNumber(now) or (last and now < last) then fault = fault or 'result_invalid' end
            if ok and safeNumber(now) then start, last = start or now, now end
            if not host.alive() then fault = fault or 'cancelled' end
            if fault then api.cancel() end -- queued/running child cannot start another write
            if start and last and last - start >= 60 then break end
            local beat = tasks.pcall(host.heartbeat)
            if not beat then fault = fault or 'snapshot_timing_probe_failed'; api.cancel() end
            -- Yield is ONLY a bounded supervision wait, never proof of completion.
            tasks.yield()
        end
        stranded, written, fault = true, true, fault or 'snapshot_timing_probe_failed'
        return false
    end
    local ok = tasks.pcall(function()
        if not supervisor or type(tasks.canYield) ~= 'function' or tasks.canYield() ~= true
            or type(tasks.yield) ~= 'function' or type(tasks.startAsyncTaskWithoutErrorHandler) ~= 'function'
            or type(context.callWithContext) ~= 'function' then
            fault = 'snapshot_timing_probe_scope_mismatch'; return
        end
        local preflight
        if not task('preflight', function()
            if not event('preflight_started') then return end
            preflight = child('preflight')
            event('preflight_finished')
        end) then return end
        if fault then return end
        if not preflight or not preflight.ok then fault = preflight and preflight.code or 'snapshot_timing_probe_failed'; return end
        if not task('apply', function()
            evidence.apply_result = child('apply', setters)
            event('apply_returned')
        end) then return end
        local a = evidence.apply_result
        if job.placement == 'after_task_exit' and alive()
            and ((a.ok and a.changed == true) or (afterSetters and a.code == 'readback_mismatch')) then
            if not task('create', create) then return end
        end
        if alive() then
            task('observation', function()
                evidence.observation_result = child('observation')
                event('observation_returned')
            end)
        end
    end)
    if not ok then fault, written, stranded = 'snapshot_timing_probe_failed', true, true end
    api.finish(stranded)
    if stranded then host.halt() end
    if fault == 'result_invalid' or stranded then return failure(fault, written) end
    local a, b, o = evidence.apply_result, evidence.create_result, evidence.observation_result
    local success = not fault and a ~= Json.null and a.ok and a.changed == true
        and b ~= Json.null and b.ok and o ~= Json.null and o.ok
    local code = a ~= Json.null and not a.ok and a.code
        or b ~= Json.null and not b.ok and b.code
        or o ~= Json.null and not o.ok and o.code
        or fault or (success and 'ok' or 'snapshot_timing_probe_failed')
    return {ok=success == true, code=code, may_have_written=written, timing_probe=evidence}
end
return M
