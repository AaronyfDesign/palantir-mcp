-- B1 signature experiments only. Pure at require time; no controller, UI or retries.
local Json = require 'Json'
local M = {}
local operations = {create='createDevelopSnapshot', rollback='applyDevelopSnapshot', delete='deleteDevelopSnapshot'}
-- A2 gate version 2: only the four documented public photo methods are
-- rechecked here. copySettingsForSnapshot/snapshotName are internal query and
-- creation parameter names, observed by A's receipt, never gated or called.
local members = {'createDevelopSnapshot', 'getDevelopSnapshots', 'applyDevelopSnapshot',
    'deleteDevelopSnapshot'}
local function object(v)
    return type(v) == 'table' and v ~= Json.null and not Json.isArray(v)
end
local function finite(v) return type(v) == 'number' and v == v and math.abs(v) < math.huge end
local function safeNumber(v) return finite(v) and math.abs(v) <= 9007199254740991 end
local function integer(v, max) return safeNumber(v) and v >= 1 and v % 1 == 0 and (not max or v <= max) end
local function text(v, max)
    return type(v) == 'string' and #v > 0 and #v <= max and v:find('%S') ~= nil
        and not v:find('%c') and not v:find('\194[\128-\159]')
end
local function id(v) return text(v, 80) and not v:find('[^a-zA-Z0-9_-]') end
local function exact(v, keys, optional)
    if not object(v) then return false end
    for k in pairs(v) do if not keys[k] then return false end end
    for k in pairs(keys) do if v[k] == nil and not (optional and optional[k]) then return false end end
    return true
end
local function array(v, max)
    if type(v) ~= 'table' or v == Json.null then return false end
    local n = 0
    for k in pairs(v) do if not integer(k, max) then return false end; n = n + 1 end
    -- Plain nonempty Lua sequences are JSON arrays, but {} is an object, not [].
    if n == 0 and not Json.isArray(v) then return false end
    for i = 1, n do if rawget(v, i) == nil then return false end end
    return n <= max
end
local jobKeys = {protocol=true, instance_id=true, server_epoch=true, action=true, path=true,
    request_id=true, target=true, capability_request_id=true, operation=true, name=true,
    call=true, selector=true, origin_request_id=true, permit=true}
function M.validateJob(job)
    if not exact(job, jobKeys, {permit=true}) or job.action ~= 'snapshot_write_probe' or job.protocol ~= 1
        or not text(job.instance_id, 256) or not text(job.server_epoch, 256)
        or not text(job.path, 4096) or not id(job.request_id) or not id(job.capability_request_id)
        or (job.origin_request_id ~= Json.null and not id(job.origin_request_id))
        or type(job.operation) ~= 'string' or not operations[job.operation] then return false end
    if not exact(job.target, {catalog_id=true, photo_id=true, path=true})
        or not text(job.target.catalog_id, 4096) or not text(job.target.photo_id, 256)
        or not text(job.target.path, 4096) or job.path ~= job.target.path then return false end
    -- 4096 Unicode characters is a wire bound, NOT an SDK name length claim.
    if type(job.name) ~= 'string' or not text(job.name, 4 * 4096) then return false end
    local _, chars = job.name:gsub('[^\128-\191]', '')
    local prefix = 'PLNT|probe-' .. job.capability_request_id .. '|'
    if chars > 4096 or job.name:sub(1, #prefix) ~= prefix
        or not job.name:sub(#prefix + 1):find('%S') then return false end
    if job.request_id == job.capability_request_id or job.request_id == job.origin_request_id then return false end
    if not exact(job.call, {context=true, arguments=true})
        or (job.call.context ~= 'catalog_write' and job.call.context ~= 'task')
        or not array(job.call.arguments, 8) then return false end
    local names, snapshots = 0, 0
    for _, arg in ipairs(job.call.arguments) do
        if not object(arg) then return false end
        if arg.kind == 'literal' then
            if not exact(arg, {kind=true, value=true}) or (arg.value ~= Json.null
                and type(arg.value) ~= 'boolean' and not safeNumber(arg.value)) then return false end
        elseif arg.kind == 'name' or arg.kind == 'snapshot' then
            if not exact(arg, {kind=true}) then return false end
            names = names + (arg.kind == 'name' and 1 or 0)
            snapshots = snapshots + (arg.kind == 'snapshot' and 1 or 0)
        else return false end
    end
    if job.operation == 'create' then
        if names ~= 1 or snapshots ~= 0 or job.selector ~= Json.null then return false end
    else
        if names ~= 0 or snapshots ~= 1 or #job.call.arguments ~= 1 or not exact(job.selector,
            {return_index=true, entry_path=true, name_path=true, value_path=true})
            or not integer(job.selector.return_index, 8) then return false end
        if not array(job.selector.entry_path, 16) then return false end
        for _, part in ipairs(job.selector.entry_path) do
            if type(part) == 'string' then
                if #part > 4096 or part:find('%c') or part:find('\194[\128-\159]') then return false end
            elseif not integer(part) then return false end
        end
        for _, key in ipairs({'name_path', 'value_path'}) do
            local path = job.selector[key]
            if not array(path, 1) or #path ~= 1 or not text(path[1], 4096) then return false end
        end
        if job.selector.name_path[1] == job.selector.value_path[1] then return false end
    end
    if job.permit ~= nil then
        local p = job.permit
        if not exact(p, {catalog_id=true, allow_roots=true, operations=true})
            or not text(p.catalog_id, 4096) or not array(p.allow_roots, 2048)
            or not array(p.operations, 3) then return false end
        local seen = {}
        for _, op in ipairs(p.operations) do
            if type(op) ~= 'string' or not operations[op] or seen[op] then return false end
            seen[op] = true
        end
        for _, root in ipairs(p.allow_roots) do if not text(root, 4096) then return false end end
    end
    return true
end
local function pack(...) return {n=select('#', ...), ...} end
local function sameTarget(a, b)
    return a.catalog_id == b.catalog_id and a.photo_id == b.photo_id and a.path == b.path
end
local function walk(value, path, fail)
    for _, key in ipairs(path) do
        if type(value) ~= 'table' or value == Json.null
            or (type(key) == 'number' and not Json.isArray(value))
            or (type(key) == 'string' and not object(value)) then fail('snapshot_write_probe_scope_mismatch') end
        value = rawget(value, key)
        if value == nil then fail('snapshot_write_probe_scope_mismatch') end
    end
    return value
end
local function contains(value, needle, excluded)
    if excluded and value == excluded then return false end
    if value == needle then return true end
    if type(value) == 'table' and value ~= Json.null then
        for k, v in pairs(value) do
            if (not Json.isArray(value) and k == needle) or contains(v, needle, excluded) then return true end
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
local function safeNumbers(value, fail)
    if type(value) == 'number' and not safeNumber(value) then fail('result_invalid') end
    if type(value) == 'table' and value ~= Json.null then
        for key, item in pairs(value) do safeNumbers(key, fail); safeNumbers(item, fail) end
    end
end
-- Helpers supplied by the executor use its tagged errors and shared wire budget.
function M.detach(run, value, h)
    local ok, detached = run.tasks.pcall(function()
        h.bound({value=value})
        safeNumbers(value, h.fail)
        return Json.decode(Json.encode(value))
    end)
    if not ok then h.fail('result_invalid') end
    return detached
end
local function observation(run, fn, args, h)
    -- Pack inside the protected closure: SDK pcall implementations need not retain
    -- trailing nil returns themselves. Detach before ANY subsequent SDK/yield.
    local ok, values = run.tasks.pcall(function() return pack(fn(unpack(args, 1, args.n))) end)
    local out = {status=ok and 'returned' or 'call_error', return_count=0,
        types=Json.array(), values=Json.array()}
    if ok then
        if values.n > 8 then h.fail('result_invalid') end
        out.return_count = values.n
        for i = 1, values.n do
            local kind = type(values[i])
            out.types[i] = kind
            out.values[i] = kind == 'nil' and Json.null or M.detach(run, values[i], h)
        end
    end
    run:alive()
    return out, ok and values or nil
end
local function canonical(path)
    if not text(path, 4096) or path:sub(1, 1) ~= '/' or path:find('\\', 1, true)
        or path:find('//', 1, true) or (#path > 1 and path:sub(-1) == '/') then return false end
    for part in path:gmatch('[^/]+') do if part == '.' or part == '..' then return false end end
    return true
end
local function forbidden(path)
    return (path:lower() .. '/'):find('/pictures/lightroom/', 1, true) ~= nil
end
local function covered(path, roots)
    for _, root in ipairs(roots) do
        if root == '/' or path == root or path:sub(1, #root + 1) == root .. '/' then return true end
    end
    return false
end
function M.execute(run, job, h)
    local fail, owner = h.fail, run.owner
    local permit = job.permit
    if not permit or #permit.operations == 0 then fail('snapshot_write_probe_disabled') end
    local allowed = false
    for _, op in ipairs(permit.operations) do if op == job.operation then allowed = true end end
    if not allowed then fail('snapshot_write_probe_forbidden') end
    if permit.catalog_id ~= job.target.catalog_id then fail('snapshot_write_probe_scope_mismatch') end
    local cap = owner.snapshotCapabilities[job.capability_request_id]
    if not cap or cap.epoch ~= job.server_epoch or not sameTarget(cap.target, job.target) then
        fail('snapshot_write_probe_gate_required')
    end
    local function provenance()
        if job.origin_request_id == Json.null then
            if job.operation ~= 'create' then fail('snapshot_write_probe_scope_mismatch') end
        else
            local origin = owner.snapshotOrigins[job.origin_request_id]
            if not origin or not origin.entry or origin.epoch ~= job.server_epoch or origin.name ~= job.name
                or origin.capability_request_id ~= job.capability_request_id
                or not sameTarget(origin.target, job.target) then fail('snapshot_write_probe_scope_mismatch') end
        end
    end
    provenance()
    h.protect({copy_name=job.name})
    local ref = run:selection(true)
    h.validateTarget(job, ref)
    run:writable(ref)
    local paths = run:sdk('LrPathUtils')
    local standardize = h.method(paths, 'standardizePath')
    local resolve = h.method(run.files, 'resolveAllAliases')
    local exists = h.method(run.files, 'exists')
    local execute = h.method(run.tasks, 'execute')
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
            -- SDK aliases are not a POSIX symlink guarantee. Use the system's
            -- read-only test on every component, with literal shell quoting.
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
        run:alive()
        run:guard(ref, true, nil, true)
        pathGuard()
        run:guard(ref, true, nil, true)
        -- Identity and filesystem checks are optimistic observations, not CAS.
        -- The call always uses the pinned photo receiver, never active selection.
        run:alive()
        provenance()
    end
    local function capabilities()
        local found = {}
        for _, member in ipairs(members) do
            local ok, fn = run.tasks.pcall(function() return ref.photo[member] end)
            run:alive()
            if not ok or type(fn) ~= 'function' then fail('snapshot_api_unavailable') end
            found[member] = fn
        end
        guard() -- A member's __index may itself yield. Never call it unchecked.
        return found
    end
    guard()
    local functions = capabilities()
    local settingsGetter = h.method(ref.photo, 'getDevelopSettings')
    local writeGate
    if job.call.context == 'catalog_write' then writeGate = h.method(ref.catalog, 'withWriteAccessDo') end
    guard()
    local function settings()
        local ok, value = run.tasks.pcall(function() return settingsGetter(ref.photo) end)
        if not ok then run:alive(); fail('snapshot_write_probe_failed') end
        value = M.detach(run, value, h)
        if not object(value) then fail('result_invalid') end
        run:alive()
        return value
    end
    local function sample(getter)
        local s = settings()
        guard()
        local listing, raw = observation(run, getter, pack(ref.photo), h)
        guard()
        return {settings=s, listing=listing}, raw
    end
    local before = sample(functions.getDevelopSnapshots)
    if before.listing.status ~= 'returned' then fail('snapshot_write_probe_failed') end
    local origin = owner.snapshotOrigins[job.origin_request_id]
    local function selectSnapshot(listing)
        if job.operation == 'create' and job.origin_request_id == Json.null then
            if contains(listing.values, job.name) then fail('snapshot_write_probe_scope_mismatch') end
            return nil
        end
        local named = namedEntry(listing, job.name)
        if not named or not origin or not h.equal(named, origin.entry) then
            fail('snapshot_write_probe_scope_mismatch')
        end
        if job.operation == 'create' then return nil end
        local selector = job.selector
        if selector.return_index > listing.return_count then fail('snapshot_write_probe_scope_mismatch') end
        local entry = walk(listing.values[selector.return_index], selector.entry_path, fail)
        if not object(entry) or not h.equal(entry, named)
            or entry[selector.name_path[1]] ~= job.name then fail('snapshot_write_probe_scope_mismatch') end
        local value = entry[selector.value_path[1]]
        if not (text(value, 4096) or safeNumber(value)) or value == job.name
            or contains(origin.root_before.values, value)
            or contains(listing.values, value, entry) then fail('snapshot_write_probe_scope_mismatch') end
        -- Only a detached, direct scalar identifier is passed. No arbitrary table
        -- or cross-entry path can smuggle a user's snapshot into this call.
        return value
    end
    selectSnapshot(before.listing)
    local evidence = {phase='signature', target=job.target, capability_request_id=job.capability_request_id,
        operation=job.operation, name=job.name, call=job.call, selector=job.selector,
        origin_request_id=job.origin_request_id, before=before, after=before,
        invocation={status='returned', return_count=0, types=Json.array(), values=Json.array()},
        timing={clock='LrDate.currentTime', call_started=0, call_finished=0, observation_finished=0},
        content_verified=false, catalog_verified=false, task_completed_at=Json.null, catalog_first_visible_at=Json.null}
    local result = {ok=true, code='ok', may_have_written=true, write_probe=evidence}
    h.bound(h.envelope(job, result)) -- Full before duplicated; no truncation or speculative SDK ceiling.
    local entered, completed = false, false
    local function invoke()
        if entered then fail('snapshot_write_probe_failed') end
        entered = true
        guard()
        functions = capabilities()
        -- Re-read inside the chosen call context. A changed listing is not the
        -- original before evidence and must not silently broaden authorization.
        local listing = observation(run, functions.getDevelopSnapshots, pack(ref.photo), h)
        if listing.status ~= 'returned' then fail('snapshot_write_probe_failed') end
        if not h.equal(listing, before.listing) then fail('snapshot_write_probe_scope_mismatch') end
        local fn = functions[operations[job.operation]]
        guard()
        local snapshot = selectSnapshot(listing)
        local started = run:now() -- LrDate sample immediately before this one invocation.
        local args = {n=#job.call.arguments + 1, [1]=ref.photo}
        for i, arg in ipairs(job.call.arguments) do
            local value
            if arg.kind == 'name' then value = job.name
            elseif arg.kind == 'snapshot' then value = snapshot
            else value = arg.value end
            if value ~= Json.null then args[i + 1] = value end
        end
        evidence.timing.call_started = started
        run.mayHaveWritten = true
        run.snapshotSeenEntry.may_have_written = true -- Synchronous replay state before the mutator.
        if run.ctx.snapshotWriteStarted then run.ctx.snapshotWriteStarted() end -- non-yielding bridge state only
        evidence.invocation = observation(run, fn, args, h)
        evidence.timing.call_finished = run:now()
        guard()
        evidence.after = sample(functions.getDevelopSnapshots)
        evidence.timing.observation_finished = run:now()
        guard()
        completed = true
    end
    if writeGate then
        -- Exactly one gate attempt. Task-context errors never fall back here.
        run:call(writeGate, ref.catalog, 'Palantir snapshot write probe', invoke)
    else invoke() end
    if not completed then fail('snapshot_write_probe_failed') end
    local timing = evidence.timing
    if not (safeNumber(timing.call_started) and safeNumber(timing.call_finished)
        and safeNumber(timing.observation_finished) and timing.call_started <= timing.call_finished
        and timing.call_finished <= timing.observation_finished) then
        -- Wall-clock adjustments cannot become fabricated ordered evidence or an
        -- un-ACKable result. Keep the write flag, drop evidence, never retry.
        fail('result_invalid')
    end
    result.ok = evidence.invocation.status == 'returned' and evidence.before.listing.status == 'returned'
        and evidence.after.listing.status == 'returned'
    result.code = result.ok and 'ok' or 'snapshot_write_probe_failed'
    h.bound(h.envelope(job, result))
    if result.ok and job.operation == 'create' then
        local entry = namedEntry(evidence.after.listing, job.name)
        if entry then
            owner.snapshotOrigins[job.request_id] = {epoch=job.server_epoch,
                target=M.detach(run, job.target, h), name=job.name,
                capability_request_id=job.capability_request_id, entry=M.detach(run, entry, h),
                root_before=M.detach(run, origin and origin.root_before or before.listing, h)}
        end
    end
    return result
end
return M
