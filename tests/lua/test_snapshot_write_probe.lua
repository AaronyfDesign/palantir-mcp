-- D9 B1: synthetic SDK only; neither Lightroom nor a live bridge is used.
local base = (arg[0]:match('^(.*[/\\])') or '')
package.path = base .. '../../plugins/LRDevelopAgent.lrplugin/?.lua;' .. package.path
local fixture = assert(loadfile(base .. 'test_bridge_commands.lua'))('fixture')
local Json, Commands = require 'Json', require 'BridgeCommands'
local nativePcall = pcall
local clone, eq = fixture.clone, fixture.eq
local function pack(...) return {n=select('#', ...), ...} end
local function mock(kind)
    local w = fixture.mock(kind)
    w.entries, w.calls, w.gates, w.pathChecks = Json.array(), {}, 0, {}
    w.sdk.LrPathUtils = {standardizePath=function(path)
        w:event('standardize', path)
        return w.alias == path and path .. '-resolved' or path
    end}
    w.sdk.LrFileUtils.resolveAllAliases = function(path)
        w:event('aliases', path)
        return w.alias == path and path .. '-resolved' or path
    end
    w.sdk.LrTasks.execute = function(command)
        local prefix = '/bin/test ! -L ' .. "'"
        assert(command:sub(1, #prefix) == prefix, command)
        w.pathChecks[#w.pathChecks + 1] = command
        w:event('pathcheck', command)
        return w.symlink and 1 or 0
    end
    function w.catalog:withWriteAccessDo(label, callback)
        assert(label == 'Palantir snapshot write probe')
        w.gates = w.gates + 1
        w:event('gate:before')
        if w.gateError then error('private SDK gate failure') end
        if not w.skipGate then callback() end
        if w.doubleGate then callback() end
        w:event('gate:after')
    end
    for _, name in ipairs(Commands.snapshotProbeMethods) do
        w.source[name] = function() error('unneeded candidate must never be called') end
    end
    for _, name in ipairs(Commands.snapshotProbeObservations) do
        w.source[name] = function() error('observed non-method must never be called') end
    end
    function w.source:getDevelopSnapshots(...)
        assert(select('#', ...) == 0)
        w:event('snapshots:get')
        if w.listError then error('private SDK listing failure') end
        if w.listReturns then return w.listReturns() end
        return clone(w.entries)
    end
    local function mutate(operation, ...)
        local args = pack(...)
        w.calls[#w.calls + 1] = {operation=operation, args=args}
        w:event('mutation', operation)
        if w.mutate then return w.mutate(operation, args) end
        if operation == 'create' then
            w.entries = Json.array({{name=args[1], id=7, settings=clone(w.source.settings)}})
        elseif operation == 'delete' then
            assert(args[1] == 7)
            w.entries = Json.array()
        else assert(args[1] == 7) end
        return nil
    end
    function w.source:createDevelopSnapshot(...) return mutate('create', ...) end
    function w.source:applyDevelopSnapshot(...) return mutate('rollback', ...) end
    function w.source:deleteDevelopSnapshot(...) return mutate('delete', ...) end
    function w:capability()
        local job = self:job('snapshot_probe')
        job.request_id = 'cap-1'
        job.target = {catalog_id=self.catalog.path, photo_id=tostring(self.source.localIdentifier), path=job.path}
        local result = self:run(self.executor, job)
        assert(result.ok, result.code)
        return job
    end
    function w:writeJob(operation, rid, origin)
        operation = operation or 'create'
        local job = self:job('snapshot_write_probe')
        job.request_id = rid or 'write-1'
        job.target = {catalog_id=self.catalog.path, photo_id=tostring(self.source.localIdentifier), path=job.path}
        job.capability_request_id, job.operation = 'cap-1', operation
        job.name = 'PLNT|probe-cap-1|experiment'
        job.origin_request_id = origin or Json.null
        job.selector = operation == 'create' and Json.null or {
            return_index=1, entry_path=Json.array({1}), name_path=Json.array({'name'}), value_path=Json.array({'id'})}
        job.call = {context='catalog_write', arguments=Json.array({{kind=operation == 'create' and 'name' or 'snapshot'}})}
        job.permit = {catalog_id=self.catalog.path, allow_roots=Json.array({'/catalog', '/photos'}),
            operations=Json.array({'create', 'delete', 'rollback'})}
        return job
    end
    function w:create()
        local job = self:writeJob('create', 'origin')
        local result = self:run(self.executor, job)
        assert(result.ok and self.executor.snapshotOrigins.origin, result.code)
        return result, job
    end
    return w
end
if ... == 'fixture' then return {mock=mock, clone=clone, eq=eq} end
local count = 0
local function test(name, fn, kind)
    local w = mock(kind)
    local ok, err = nativePcall(fn, w)
    _G.pcall = nativePcall
    if not ok then error(name .. ': ' .. tostring(err), 0) end
    count = count + 1
    print('PASS ' .. name)
end
local function failed(w, job, code, written)
    local result = w:run(w.executor, job)
    assert(result.ok == false and result.code == code, Json.encode(result))
    assert(result.may_have_written == (written == true), Json.encode(result))
    assert(result.error == nil and result.message == nil)
    return result
end
for _, kind in ipairs({'raw', 'tiff'}) do
    for _, context in ipairs({'task', 'catalog_write'}) do
        for _, operation in ipairs({'create', 'rollback', 'delete'}) do
            test(kind .. ' ' .. context .. ' ' .. operation .. ' is one pinned call, not Apply', function(w)
                w:capability()
                if operation ~= 'create' then w:create() end
                local job = w:writeJob(operation, 'write-1', operation ~= 'create' and 'origin' or nil)
                job.call.context = context
                local n = #w.calls
                local result = w:run(w.executor, job)
                assert(result.ok, Json.encode(result))
                assert(#w.calls == n + 1 and w.calls[#w.calls].operation == operation)
                assert(result.may_have_written and result.write_probe.content_verified == false)
                assert(result.write_probe.catalog_verified == false)
                assert(result.write_probe.task_completed_at == Json.null)
                assert(result.write_probe.catalog_first_visible_at == Json.null)
                assert(w.prepares == 0 and w.copies == 0 and #w.sets == 0 and w.module == 'library')
                assert(w.executor.latest == nil and #w.pathChecks > 0)
            end, kind)
        end
    end
end
for _, context in ipairs({'task', 'catalog_write'}) do
    for _, operation in ipairs({'create', 'rollback', 'delete'}) do
        test('full profile/Look evidence remains raw: ' .. context .. '/' .. operation, function(w)
            w.source.settings.CameraProfile = 'Vendor Profile'
            w.source.settings.Look = {Name='Vendor Look', Amount=1, flag=false, extra=Json.array({Json.null, 0})}
            w.source.settings.OpaqueSDK = {flag=false, amount=0}
            local settings = clone(w.source.settings)
            w:capability()
            if operation ~= 'create' then w:create() end
            local job = w:writeJob(operation, 'profile-write', operation ~= 'create' and 'origin' or nil)
            job.call.context = context
            local result = w:run(w.executor, job)
            assert(result.ok, Json.encode(result))
            local evidence = result.write_probe
            assert(eq(evidence.before.settings, settings) and eq(evidence.after.settings, settings))
            assert(eq(evidence.before, {settings=settings, listing=evidence.before.listing}))
            assert(eq(evidence.after, {settings=settings, listing=evidence.after.listing}))
            assert(eq(w.source.settings, settings))
            assert(w.prepares == 0 and w.copies == 0 and #w.sets == 0 and w.executor.latest == nil)
        end)
    end
end
for _, context in ipairs({'task', 'catalog_write'}) do
    for _, returns in ipairs({'none', 'nil', 'false', 'empty-array', 'empty-object', 'many', 'throw'}) do
        test(context .. ' preserves ' .. returns .. ' without signature fallback', function(w)
            w:capability()
            w.mutate = function(_, args)
                assert(args.n == 5 and args[1] == nil and args[2] == false and args[3] == 1.0)
                assert(args[4] == 'PLNT|probe-cap-1|experiment' and args[5] == nil)
                if returns == 'none' then return
                elseif returns == 'nil' then return nil
                elseif returns == 'false' then return false
                elseif returns == 'empty-array' then return Json.array()
                elseif returns == 'empty-object' then return {}
                elseif returns == 'many' then return nil, false, {}, Json.array(), 1.5, 'x', nil, nil
                else error('private raw exception') end
            end
            local job = w:writeJob()
            job.call.context = context
            job.call.arguments = Json.array({{kind='literal', value=Json.null}, {kind='literal', value=false},
                {kind='literal', value=1.0}, {kind='name'}, {kind='literal', value=Json.null}})
            local result = w:run(w.executor, job)
            assert(result.ok == (returns ~= 'throw'), Json.encode(result))
            local invocation = result.write_probe.invocation
            if returns == 'none' or returns == 'throw' then assert(invocation.return_count == 0)
            elseif returns == 'many' then
                assert(invocation.return_count == 8 and invocation.types[7] == 'nil' and invocation.values[8] == Json.null)
            else assert(invocation.return_count == 1) end
            assert(#w.calls == 1 and not w.executor.snapshotOrigins[job.request_id])
            assert(not Json.encode(result):find('private', 1, true))
        end)
    end
end
for _, op in ipairs({'create', 'rollback', 'delete'}) do
    for _, mode in ipairs({'missing', 'empty', 'wrong'}) do
        test(op .. ' permit ' .. mode .. ' is zero mutation', function(w)
            w:capability()
            local job = w:writeJob(op, 'write-1', op ~= 'create' and 'origin' or nil)
            if mode == 'missing' then job.permit = nil
            elseif mode == 'empty' then job.permit.operations = Json.array()
            else job.permit.operations = Json.array({op == 'create' and 'delete' or 'create'}) end
            failed(w, job, mode == 'wrong' and 'snapshot_write_probe_forbidden' or 'snapshot_write_probe_disabled')
            assert(#w.calls == 0)
        end)
    end
end
for _, mode in ipairs({'missing', 'epoch', 'target', 'failed-again'}) do
    test('A gate ' .. mode, function(w)
        if mode ~= 'missing' then w:capability() end
        local job = w:writeJob()
        if mode == 'epoch' then job.server_epoch = 'next-epoch'
        elseif mode == 'target' then job.target.photo_id = 'other'
        elseif mode == 'failed-again' then
            w.source.createDevelopSnapshot = nil
            local a = w:job('snapshot_probe'); a.request_id = 'cap-1'; a.target = clone(job.target)
            assert(not w:run(w.executor, a).ok)
        end
        failed(w, job, 'snapshot_write_probe_gate_required')
        assert(#w.calls == 0)
    end)
end
for _, member in ipairs(Commands.snapshotProbeMethods) do
    for _, value in ipairs({false, 'not-callable', {}}) do
        test('changed candidate ' .. member .. ' ' .. type(value), function(w)
            w:capability(); w.source[member] = value
            failed(w, w:writeJob(), 'snapshot_api_unavailable')
            assert(#w.calls == 0)
        end)
    end
end
for _, member in ipairs(Commands.snapshotProbeObservations) do
    test('A2 observed non-method ' .. member .. ' nil never blocks the write probe', function(w)
        w:capability(); w.source[member] = nil
        local result = w:run(w.executor, w:writeJob())
        assert(result.ok, Json.encode(result))
        assert(#w.calls == 1 and result.write_probe.capability_request_id == 'cap-1')
    end)
    for _, value in ipairs({false, 'not-callable', {}}) do
        test('A2 observed non-method ' .. member .. ' ' .. type(value) .. ' never blocks the write probe', function(w)
            w:capability(); w.source[member] = value
            local result = w:run(w.executor, w:writeJob())
            assert(result.ok, Json.encode(result))
            assert(#w.calls == 1 and result.write_probe.capability_request_id == 'cap-1')
        end)
    end
end
for _, mode in ipairs({'alias', 'symlink', 'missing-file', 'root', 'catalog', 'home', 'photo-home'}) do
    test('path guard ' .. mode, function(w)
        w:capability()
        local job = w:writeJob()
        local code = 'snapshot_write_probe_scope_mismatch'
        if mode == 'alias' then w.alias = job.path
        elseif mode == 'symlink' then w.symlink = true
        elseif mode == 'missing-file' then w.missingFile = true; code = 'file_unavailable'
        elseif mode == 'root' then job.permit.allow_roots = Json.array({'/photos-other'})
        elseif mode == 'catalog' then job.permit.catalog_id = '/catalog/other.lrcat'
        elseif mode == 'home' then
            job.target.catalog_id = '/tmp/u/Pictures/Lightroom/test.lrcat'
            w.catalog.path, job.permit.catalog_id = job.target.catalog_id, job.target.catalog_id
            w.executor.snapshotCapabilities['cap-1'].target.catalog_id = job.target.catalog_id
        else
            job.path = '/tmp/u/Pictures/Lightroom/test.nef'; job.target.path = job.path
            w.source.data.path = job.path; w.executor.snapshotCapabilities['cap-1'].target.path = job.path
        end
        failed(w, job, code); assert(#w.calls == 0)
    end)
end
for _, word in ipairs({'保护', '锁定', '勿改', '只读', '留档', 'protected', 'locked', 'readonly', 'do-not-edit'}) do
    test('protected probe name ' .. word, function(w)
        w:capability(); local job = w:writeJob(); job.name = job.name .. word
        failed(w, job, 'protected_photo'); assert(#w.calls == 0)
    end)
end
for _, mode in ipairs({'absent', 'no-effect', 'after-error', 'changed-id', 'changed-content', 'duplicate-name', 'cross-entry', 'user-id'}) do
    for _, op in ipairs({'rollback', 'delete'}) do
        test(op .. ' rejects unsafe origin ' .. mode, function(w)
            w:capability()
            if mode == 'user-id' then w.entries = Json.array({{name='manual', id=7}}) end
            if mode == 'no-effect' then w.mutate = function() return false end end
            if mode == 'after-error' then w.hook = function(event) if event == 'mutation' then w.listError = true end end end
            if mode ~= 'absent' then
                local result = w:run(w.executor, w:writeJob('create', 'origin'))
                if mode == 'after-error' then assert(not result.ok) else assert(result.ok, result.code) end
            end
            w.listError, w.hook, w.mutate = false, nil, nil
            if mode == 'changed-id' then w.entries[1].id = 8
            elseif mode == 'changed-content' then w.entries[1].extra = true
            elseif mode == 'duplicate-name' then w.entries[2] = clone(w.entries[1]) end
            local job = w:writeJob(op, 'write-1', 'origin')
            if mode == 'cross-entry' then
                job.selector.entry_path = Json.array()
                job.selector.name_path = Json.array({1, 'name'})
                job.selector.value_path = Json.array({2, 'id'})
            end
            local n = #w.calls
            failed(w, job, mode == 'cross-entry' and 'invalid_job' or 'snapshot_write_probe_scope_mismatch')
            assert(#w.calls == n)
        end)
    end
end
for _, mode in ipairs({'same', 'different', 'malformed'}) do
    test('request replay ' .. mode, function(w)
        w:capability(); local _, job = w:create()
        if mode == 'different' then job.name = job.name .. 'other'
        elseif mode == 'malformed' then job.call = nil end
        failed(w, job, mode == 'same' and 'duplicate_request' or 'invalid_job', true)
        assert(#w.calls == 1)
    end)
end
for _, mode in ipairs({'oversize', 'opaque', 'too-many', 'unsafe-number'}) do
    test('unrepresentable return ' .. mode .. ' is honestly uncertain', function(w)
        w:capability()
        w.mutate = function()
            if mode == 'oversize' then return string.rep('x', 1024 * 1024)
            elseif mode == 'opaque' then return setmetatable({}, {})
            elseif mode == 'too-many' then return 1,2,3,4,5,6,7,8,9
            else return 9007199254740992 end
        end
        failed(w, w:writeJob(), 'result_invalid', true); assert(#w.calls == 1)
    end)
end
for _, mode in ipairs({'gate', 'skip', 'double', 'listing', 'selection', 'cancel'}) do
    test('failure ' .. mode .. ' never retries', function(w)
        w:capability()
        local code, written = 'snapshot_write_probe_failed', false
        if mode == 'gate' then w.gateError = true; code = 'sdk_error'
        elseif mode == 'skip' then w.skipGate = true
        elseif mode == 'double' then w.doubleGate = true; written = true
        elseif mode == 'listing' then w.listError = true
        elseif mode == 'selection' then
            w.hook = function(event) if event == 'gate:before' then w.target, w.selected = w.other, {w.other} end end
            code = 'target_mismatch'
        else
            w.hook = function(event) if event == 'gate:before' then w.alive = false end end
            code = 'cancelled'
        end
        failed(w, w:writeJob(), code, written)
        assert(#w.calls == (mode == 'double' and 1 or 0))
    end)
end
test('same-name create requires a prior exact entry, not the prefix', function(w)
    w:capability(); w:create()
    failed(w, w:writeJob('create', 'no-origin'), 'snapshot_write_probe_scope_mismatch')
    local result = w:run(w.executor, w:writeJob('create', 'overwrite', 'origin'))
    assert(result.ok and #w.calls == 2 and w.executor.snapshotOrigins.overwrite)
end)
test('quoted path cannot inject a shell command', function(w)
    w.source.data.path = "/photos/a'$(touch should-not-exist).nef"
    w:capability()
    local result = w:run(w.executor, w:writeJob())
    assert(result.ok, result.code)
    assert(w.pathChecks[1]:find("'\\''", 1, true))
end)
-- P1: destructive probes accept exactly one scoped snapshot argument.
for _, op in ipairs({'rollback', 'delete'}) do
    for _, side in ipairs({'before', 'after'}) do
        for _, literal in ipairs({{label='null', value=Json.null}, {label='false', value=false},
            {label='true', value=true}, {label='number', value=99}}) do
            test(op .. ' rejects ' .. literal.label .. ' literal ' .. side .. ' snapshot', function(w)
                w:capability(); w:create()
                local job = w:writeJob(op, 'write-1', 'origin')
                table.insert(job.call.arguments, side == 'before' and 1 or 2,
                    {kind='literal', value=literal.value})
                local n, gates, events, entries = #w.calls, w.gates, #w.events, clone(w.entries)
                failed(w, job, 'invalid_job')
                assert(#w.calls == n and w.gates == gates and #w.events == events)
                assert(eq(w.entries, entries))
            end)
        end
    end
end
for _, op in ipairs({'rollback', 'delete'}) do
    for _, mode in ipairs({'same-return', 'cross-return', 'cross-return-key'}) do
        test(op .. ' rejects origin revision colliding with later user ' .. mode, function(w)
            w:capability()
            -- Object keys are strings; the key-only case must not also match a value.
            local revision = mode == 'cross-return-key' and '99' or 99
            w.mutate = function(operation, args)
                assert(operation == 'create' and args.n == 1)
                w.entries = Json.array({{name=args[1], id=7, revision=revision}})
            end
            w:create()
            local origin = clone(w.executor.snapshotOrigins.origin)
            local users = mode == 'cross-return-key' and {['99']={name='manual'}}
                or Json.array({{name='manual', id=99}})
            if mode == 'same-return' then
                w.entries[2] = users[1]
            else
                w.listReturns = function() return clone(w.entries), clone(users) end
            end
            assert(eq(w.entries[1], origin.entry) and origin.entry.revision == revision)
            local job = w:writeJob(op, 'write-1', 'origin')
            job.selector.value_path = Json.array({'revision'})
            local n, gates, entries, userBefore = #w.calls, w.gates, clone(w.entries), clone(users)
            failed(w, job, 'snapshot_write_probe_scope_mismatch')
            assert(#w.calls == n and w.gates == gates)
            assert(eq(w.entries, entries) and eq(users, userBefore))
            assert(eq(w.executor.snapshotOrigins.origin, origin))
        end)
    end
end
for _, op in ipairs({'rollback', 'delete'}) do
    test(op .. ' permits id 1 from an empty array, not array-index data', function(w)
        w:capability()
        w.mutate = function(operation, args)
            assert(args.n == 1)
            if operation == 'create' then
                w.entries = Json.array({{name=args[1], id=1}})
            else
                assert(operation == op and args[1] == 1)
                if operation == 'delete' then w.entries = Json.array() end
            end
        end
        w:create()
        local initial = w.executor.snapshotOrigins.origin.root_before
        assert(initial.return_count == 1 and Json.isArray(initial.values))
        assert(Json.isArray(initial.values[1]) and #initial.values[1] == 0)
        local n = #w.calls
        local result = w:run(w.executor, w:writeJob(op, 'write-1', 'origin'))
        assert(result.ok and result.may_have_written, Json.encode(result))
        assert(#w.calls == n + 1 and w.calls[#w.calls].operation == op)
        assert(w.calls[#w.calls].args.n == 1 and w.calls[#w.calls].args[1] == 1)
        assert(#w.entries == (op == 'delete' and 0 or 1))
    end)
end
for _, op in ipairs({'rollback', 'delete'}) do
    for _, mode in ipairs({'nested-name', 'nested-value', 'overlap', 'scalar-name', 'scalar-value'}) do
        test(op .. ' rejects selector ' .. mode, function(w)
            w:capability(); w:create()
            local job = w:writeJob(op, 'write-1', 'origin')
            if mode == 'nested-name' then job.selector.name_path = Json.array({'nested', 'name'})
            elseif mode == 'nested-value' then job.selector.value_path = Json.array({'nested', 'id'})
            elseif mode == 'overlap' then job.selector.value_path = clone(job.selector.name_path)
            elseif mode == 'scalar-name' then job.selector.name_path = 'name'
            else job.selector.value_path = 'id' end
            local n, gates, events, entries = #w.calls, w.gates, #w.events, clone(w.entries)
            failed(w, job, 'invalid_job')
            assert(#w.calls == n and w.gates == gates and #w.events == events)
            assert(eq(w.entries, entries))
        end)
    end
    for _, candidate in ipairs({{label='null', value=Json.null}, {label='false', value=false},
        {label='true', value=true}, {label='object', value={id=99}},
        {label='array', value=Json.array({99})}, {label='empty-string', value=''},
        {label='whitespace', value=' '}, {label='missing'}}) do
        test(op .. ' rejects non-identifier ' .. candidate.label, function(w)
            w:capability()
            w.mutate = function(operation, args)
                assert(operation == 'create' and args.n == 1)
                w.entries = Json.array({{name=args[1], id=7, candidate=clone(candidate.value)}})
            end
            w:create()
            local job = w:writeJob(op, 'write-1', 'origin')
            job.selector.value_path = Json.array({'candidate'})
            local n, gates, entries = #w.calls, w.gates, clone(w.entries)
            failed(w, job, 'snapshot_write_probe_scope_mismatch')
            assert(#w.calls == n and w.gates == gates and eq(w.entries, entries))
        end)
    end
end
for _, op in ipairs({'create', 'rollback', 'delete'}) do
    test(op .. ' rejects listing drift while the write gate is yielded', function(w)
        w:capability()
        if op ~= 'create' then w:create() end
        local user = {name='manual', id=99, metadata={revision=1}}
        w.entries[#w.entries + 1] = user
        local listings = 0
        -- Return shared tables to ensure the pre-gate observation really detaches.
        w.listReturns = function() listings = listings + 1; return w.entries end
        w.yieldEvents = {['gate:before']=true}
        local job = w:writeJob(op, 'write-1', op ~= 'create' and 'origin' or nil)
        local n, gates, origins = #w.calls, w.gates, clone(w.executor.snapshotOrigins)
        local co = coroutine.create(function() return w.executor:execute(job) end)
        local ok, value = coroutine.resume(co)
        assert(ok and value == 'sdk-yield' and coroutine.status(co) == 'suspended', tostring(value))
        assert(w.events[#w.events] == 'gate:before' and listings == 1)
        assert(w.gates == gates + 1 and #w.calls == n)
        -- The owned entry and its identifier stay valid; only unrelated user data changes.
        user.metadata.revision = 2
        local entries = clone(w.entries)
        ok, value = coroutine.resume(co)
        assert(ok and coroutine.status(co) == 'dead', tostring(value))
        assert(value.ok == false and value.code == 'snapshot_write_probe_scope_mismatch', Json.encode(value))
        assert(value.may_have_written == false and value.error == nil and value.message == nil)
        assert(listings == 2 and w.gates == gates + 1 and #w.calls == n)
        assert(eq(w.entries, entries) and eq(w.executor.snapshotOrigins, origins))
    end)
end
test('before evidence deeply detaches shared settings and listing from later mutations', function(w)
    w:capability()
    w.sharedSettings = true
    w.entries = Json.array({{name='manual', id=99, metadata={steps=Json.array({{amount=7}})}}})
    w.listReturns = function() return w.entries end
    local settingsBefore, entriesBefore = clone(w.source.settings), clone(w.entries)
    w.mutate = function(operation, args)
        assert(operation == 'create' and args.n == 1)
        w.source.settings.Nested.masks[1].amount = 8
        w.entries[1].metadata.steps[1].amount = 8
        w.entries[2] = {name=args[1], id=7, settings=clone(w.source.settings)}
    end
    local result = w:create()
    local evidence, origin = result.write_probe, w.executor.snapshotOrigins.origin
    assert(evidence.before.listing.return_count == 1 and evidence.before.listing.types[1] == 'table')
    assert(eq(evidence.before.settings, settingsBefore) and eq(evidence.before.listing.values[1], entriesBefore))
    assert(Json.isArray(evidence.before.listing.values[1]))
    assert(Json.isArray(evidence.before.listing.values[1][1].metadata.steps))
    assert(eq(evidence.after.settings, w.source.settings) and eq(evidence.after.listing.values[1], w.entries))
    assert(evidence.after.settings.Nested.masks[1].amount == 8)
    assert(evidence.after.listing.values[1][1].metadata.steps[1].amount == 8)
    assert(eq(origin.root_before, evidence.before.listing))
    local after, savedOrigin = clone(evidence.after), clone(origin)
    -- The result and provenance must stay frozen even after execute() has returned.
    w.source.settings.Nested.masks[1].amount = 9
    w.entries[1].metadata.steps[1].amount = 9
    w.entries[2].settings.Nested.masks[1].amount = 9
    assert(eq(evidence.before.settings, settingsBefore) and eq(evidence.before.listing.values[1], entriesBefore))
    assert(eq(evidence.after, after) and eq(origin, savedOrigin))
    assert(#w.calls == 1 and w.calls[1].operation == 'create')
end)
for _, timing in ipairs({{label='call_finished before call_started', finished=90},
    {label='observation_finished before call_finished', finished=120}}) do
    test('clock regression ' .. timing.label .. ' is invalid after one write, without origin', function(w)
        w:capability()
        -- The fixture's LrDate.currentTime returns w.time; keep all samples finite.
        -- Start at 100, finish at 90/120, observe at 110 to isolate each inequality.
        w.time = 100
        w.hook = function(event)
            if event == 'mutation' then w.time = timing.finished
            elseif event == 'snapshots:get' and #w.calls == 1 then w.time = 110 end
        end
        local job = w:writeJob('create', 'origin')
        failed(w, job, 'result_invalid', true)
        assert(#w.calls == 1 and w.calls[1].operation == 'create' and w.gates == 1)
        assert(w.calls[1].args.n == 1 and w.calls[1].args[1] == job.name)
        assert(w.time == 110 and #w.entries == 1 and w.entries[1].name == job.name)
        assert(w.executor.snapshotOrigins[job.request_id] == nil)
        assert(next(w.executor.snapshotOrigins) == nil)
    end)
end
print(string.format('SnapshotWriteProbe: %d tests passed', count))
