-- D5 executor contracts, reusing the D3/D4 yield-safe SDK fixture; no Lightroom.
local root = (arg[0]:match('^(.*[/\\])') or './') .. '../../'
local nativePcall = pcall
local fixture = assert(loadfile(root .. 'tests/lua/test_bridge_commands.lua'))('fixture')
local Json = require 'Json'
local count = 0
local function test(name, fn, kind)
    local w = fixture.mock(kind)
    local ok, err = nativePcall(fn, w)
    _G.pcall = nativePcall
    assert(ok, name .. ': ' .. tostring(err))
    count = count + 1; print('PASS ' .. name)
end
local function testRaw(name, fn) return test(name, fn, 'raw') end
local function flow(mode, candidate, version)
    return {mode=mode or 'work', session_id='session-1', candidate_id=candidate or 'a', version=version or 1}
end
local function job(w, snapshot, workflow, params)
    local j = w:applyJob(snapshot, params or {})
    j.action, j.workflow = 'work_apply', workflow or flow()
    return j
end
local function apply(w, snapshot, workflow, params, executor)
    return w:run(executor or w.executor, job(w, snapshot, workflow, params))
end
local function failed(r, code, written)
    assert(r.ok == false and r.code == code, 'expected ' .. code .. ', got ' .. tostring(r.code))
    assert(r.may_have_written == (written or false), 'wrong uncertainty')
end
local function success(w, result, start)
    assert(result.ok and result.changed == true, result.code)
    assert(result.sdk_verified and not result.preview_verified and not result.history_verified)
    local e = result.evidence
    assert(e.master.photo_id == '10' and e.master.catalog_id == w.catalog.path)
    assert(e.master.path == w.source.data.path and Json.encode(e.master.before) == Json.encode(e.master.after))
    assert(Json.encode(e.master.after) == Json.encode(w.source.settings))
    assert(#e.write_targets == #w.sets - (start or 0))
    for i, t in ipairs(e.write_targets) do
        local actual = w.sets[i + (start or 0)]
        assert(t.photo_id == tostring(actual.photo.localIdentifier) and t.photo_id == result.snapshot.photo_id)
        assert(t.is_virtual_copy and actual.photo ~= w.source)
        assert(t.key == actual.key and t.operation == (actual.operation or 'setValue'))
    end
end
local function selectJob(w, id)
    local j = w:job('work_snapshot')
    j.target = {catalog_id=w.catalog.path, photo_id=tostring(id), path=j.path}
    return j
end
for _, mode in ipairs({'work', 'version', 'replay'}) do
    test(mode .. ' empty patch always clones, complete settings and evidence', function(w)
        w.source.settings.Empty = Json.array()
        w.source.settings.Null = Json.null
        w.sharedSettings = true
        local s = w:snapshot(w.executor)
        local r = apply(w, s, flow(mode))
        success(w, r)
        assert(w.copies == 1 and w.prepares == 1 and r.snapshot.photo_id ~= s.photo_id)
        assert(Json.encode(r.snapshot.settings) == Json.encode(s.settings))
        assert(r.snapshot.copy_name == 'PLNT|session-1|a|v000001|' .. (mode == 'version' and 'protected' or 'work'))
        assert(#w.sets == (mode == 'version' and 1 or 0))
        failed(apply(w, s, flow(mode)), 'stale_token')
    end)
end
test('continue edits same ID and same-value continue is a standard noop', function(w)
    local r = apply(w, w:snapshot(w.executor))
    success(w, r)
    local first = r.snapshot.photo_id
    r = apply(w, r.snapshot, flow('continue'), {Exposure2012=1})
    success(w, r)
    assert(r.snapshot.photo_id == first and w.copies == 1)
    local prepares = w.prepares
    r = apply(w, r.snapshot, flow('continue'), {Exposure2012=1})
    assert(r.ok and r.changed == false and r.evidence == nil and w.prepares == prepares)
    assert(r.snapshot.photo_id == first and #w.sets == 1)
end)
test('work always creates, candidates do not share write ownership', function(w)
    local a = apply(w, w:snapshot(w.executor), flow('work', 'a'), {Exposure2012=1})
    local aPhoto = w.target
    local b = apply(w, a.snapshot, flow('work', 'b'), {Exposure2012=2})
    success(w, b, 1)
    assert(w.copies == 2 and b.snapshot.photo_id ~= a.snapshot.photo_id and aPhoto.settings.Exposure2012 == 1)
    failed(apply(w, b.snapshot, flow('continue', 'a'), {Exposure2012=3}), 'ownership_lost')
    assert(#w.sets == 2)
end)
test('restart cannot infer continue ownership from deterministic name', function(w)
    local r = apply(w, w:snapshot(w.executor))
    assert(r.ok)
    local e = w:new()
    failed(apply(w, w:snapshot(e), flow('continue'), {Exposure2012=1}, e), 'ownership_lost')
    assert(w.copies == 1 and #w.sets == 0)
end)
test('a D3 owned copy is not a workflow-owned copy', function(w)
    local r = w:run(w.executor, w:applyJob(w:snapshot(w.executor)))
    assert(r.ok)
    failed(apply(w, r.snapshot, flow('continue'), {Exposure2012=2}), 'ownership_lost')
end)
test('sealing is last setter after patch double read, registry survives ordinary rename', function(w)
    local r = apply(w, w:snapshot(w.executor), flow('version', 'a', 42), {Exposure2012=1, Temp=6000})
    success(w, r)
    assert(#w.sets == 4 and w.sets[4].operation == 'setRawMetadata')
    assert(r.snapshot.copy_name == 'PLNT|session-1|a|v000042|protected')
    local sealed = w.target
    for _, action in ipairs({'apply', 'work_apply'}) do
        for _, name in ipairs({'PLNT|session-1|a|v000042|protected', 'ordinary renamed copy'}) do
            sealed.data.copyName = name
            local s = w:snapshot(w.executor)
            local j = action == 'apply' and w:applyJob(s) or job(w, s, flow('continue'), {Exposure2012=2})
            failed(w:run(w.executor, j), 'immutable_version')
        end
    end
    assert(w.copies == 1 and #w.sets == 4)
end)
for _, mode in ipairs({'work', 'version', 'replay'}) do
    test('protected source may be cloned by ' .. mode .. ' without any source setter', function(w)
        local v = apply(w, w:snapshot(w.executor), flow('version'), {Exposure2012=1})
        local source, start = w.target, #w.sets
        source.settings.Nested.masks[1].amount = 93
        source.settings.Unknown = {localAdjustments={{mask={0, false, 'full replay'}}}}
        local s = w:snapshot(w.executor)
        local params = mode == 'replay' and {} or {Highlights2012=-20}
        local r = apply(w, s, flow(mode, 'b'), params)
        success(w, r, start)
        assert(source.settings.Highlights2012 == 0 and r.snapshot.photo_id ~= v.snapshot.photo_id)
        assert(Json.encode(r.snapshot.settings.Unknown) == Json.encode(s.settings.Unknown))
        if mode == 'replay' then assert(Json.encode(r.snapshot.settings) == Json.encode(s.settings)) end
        for i = start + 1, #w.sets do assert(w.sets[i].photo ~= source) end
    end)
end
for _, name in ipairs({'保护', '锁定', '勿改', '只读', '留档', 'PrOtEcTeD', 'LOCKED', 'ReadOnly', 'Do-Not-Edit'}) do
    test('Lua independently rejects substring protection ' .. name, function(w)
        local r = apply(w, w:snapshot(w.executor))
        w.target.data.copyName = 'prefix-' .. name .. '-suffix'
        local s = w:snapshot(w.executor)
        failed(apply(w, s, flow('continue'), {Exposure2012=1}), 'protected_photo')
        s = w:snapshot(w.executor)
        failed(w:run(w.executor, w:applyJob(s)), 'protected_photo')
        assert(#w.sets == 0 and r.ok)
    end)
end
test('rename after token issuance invalidates full baseline', function(w)
    local r = apply(w, w:snapshot(w.executor))
    w.target.data.copyName = 'ordinary rename'
    failed(apply(w, r.snapshot, flow('continue'), {Exposure2012=1}), 'stale_snapshot')
    assert(#w.sets == 0)
end)
test('family exact lookup singleton fallback and protected-readable snapshot', function(w)
    local v = apply(w, w:snapshot(w.executor), flow('version'))
    assert(v.ok)
    w.target, w.selected = nil, {w.source}
    local r = w:run(w.executor, selectJob(w, v.snapshot.photo_id))
    assert(r.ok and r.snapshot.copy_name:find('protected') and r.snapshot.photo_id == v.snapshot.photo_id)
    assert(r.changed == nil and r.evidence == nil)
    r = w:run(w.executor, selectJob(w, '10'))
    assert(r.ok and r.snapshot.photo_id == '10' and not r.snapshot.is_virtual_copy)
end)
for _, mode in ipairs({'missing-id', 'catalog', 'path', 'multi', 'nil-multi', 'duplicate', 'foreign-master'}) do
    test('family lookup rejects ' .. mode, function(w)
        local r = apply(w, w:snapshot(w.executor))
        assert(r.ok)
        local j = selectJob(w, r.snapshot.photo_id)
        if mode == 'missing-id' then j.target.photo_id = '99999'
        elseif mode == 'catalog' then j.target.catalog_id = '/other.lrcat'
        elseif mode == 'path' then j.path = '/photos/other.nef'; j.target.path = j.path
        elseif mode == 'multi' then w.selected = {w.source, w.target}
        elseif mode == 'nil-multi' then w.selected = {w.source, w.target}; w.target = nil
        elseif mode == 'duplicate' then table.insert(w.source.data.virtualCopies, w.target)
        else w.target.data.masterPhoto = w.other end
        r = w:run(w.executor, j)
        assert(not r.ok and not r.may_have_written)
        assert(#w.sets == 0 and w.copies == 1)
    end)
end
for _, patch in ipairs({{version=true}, {version=-1}, {version=1000000}, {version=1.5}, {mode='unknown'},
    {session_id='A'}, {session_id='中文'}, {session_id=''}, {session_id=string.rep('a', 41)},
    {candidate_id='a|b'}, {extra=1}, {candidate_id='a\n'}}) do
    test('workflow exact schema rejection ' .. tostring(count + 1), function(w)
        local f = flow(); for k, v in pairs(patch) do f[k] = v end
        failed(apply(w, w:snapshot(w.executor), f), 'invalid_job')
        assert(w.prepares == 0 and w.copies == 0)
    end)
end
test('replay rejects params and continue rejects empty params', function(w)
    failed(apply(w, w:snapshot(w.executor), flow('replay'), {Exposure2012=1}), 'invalid_params')
    failed(apply(w, w:snapshot(w.executor), flow('continue')), 'invalid_params')
end)
for _, mode in ipairs({'work', 'version', 'replay'}) do
    test(mode .. ' requires backup ACK even without parameter changes', function(w)
        w.ack = {ok=false}
        failed(apply(w, w:snapshot(w.executor), flow(mode)), 'backup_failed')
        assert(w.copies == 0 and #w.sets == 0)
    end)
end
test('full replay mismatch during clone is not silently truncated', function(w)
    local s = w:snapshot(w.executor)
    w.hook = function(event, p) if event == 'create:after' then p.settings.Nested = {} end end
    failed(apply(w, s, flow('replay')), 'stale_snapshot', true)
    assert(#w.sets == 0)
end)
for _, mode in ipairs({'throw', 'ignored', 'cancel'}) do
    test('sealing ' .. mode .. ' fails closed, with no registry bypass after rename', function(w)
        local s = w:snapshot(w.executor)
        if mode == 'ignored' then w.ignoreName = true end
        w.hook = function(event)
            if event == 'metadata:after' then
                if mode == 'throw' then error('private SDK error')
                elseif mode == 'cancel' then w.alive = false end
            end
        end
        local r = apply(w, s, flow('version'), {Exposure2012=1})
        assert(not r.ok and r.may_have_written)
        w.hook, w.alive = nil, true
        w.target.data.copyName = 'renamed after failed seal'
        failed(w:run(w.executor, w:applyJob(w:snapshot(w.executor))), 'immutable_version')
        assert(#w.sets == 2)
    end)
end
test('master change is detected rather than reported as preserved', function(w)
    local s = w:snapshot(w.executor)
    w.hook = function(event) if event == 'set:after' then w.source.settings.Nested.masks[1].amount = 99 end end
    failed(apply(w, s, flow(), {Exposure2012=1}), 'master_changed', true)
end)
test('version sealing follows two real settings reads of the patched copy', function(w)
    local reads, patched, sealed = 0, false, false
    w.hook = function(event, photo)
        if event == 'set:after' then patched = true; reads = 0 end
        if event == 'settings' and patched and photo == w.target then reads = reads + 1 end
        if event == 'metadata:before' then
            assert(reads >= 2 and w.target.settings.Exposure2012 == 1)
            sealed = true
        end
        if event == 'set:before' then assert(not sealed, 'no parameters after seal') end
    end
    local r = apply(w, w:snapshot(w.executor), flow('version'), {Exposure2012=1})
    success(w, r)
    assert(sealed)
end)
for _, mode in ipairs({'nil-selection', 'sparse-selection', 'missing-master', 'different-catalog', 'foreign-copy'}) do
    test('family fails closed for ' .. mode, function(w)
        local r = apply(w, w:snapshot(w.executor))
        local j = selectJob(w, r.snapshot.photo_id)
        if mode == 'nil-selection' then w.target, w.selected = nil, {}
        elseif mode == 'sparse-selection' then w.target, w.selected = nil, {[2]=w.target}
        elseif mode == 'missing-master' then w.target.data.masterPhoto = nil
        elseif mode == 'foreign-copy' then w.target.catalog = {}
        else w.catalog.path = '/different.lrcat' end
        r = w:run(w.executor, j)
        assert(not r.ok and not r.may_have_written and #w.sets == 0)
    end)
end
for _, eventName in ipairs({'prepare', 'create:after', 'module:switch', 'get:Exposure2012'}) do
    test('D5 cancellation at yielding boundary ' .. eventName, function(w)
        local s = w:snapshot(w.executor)
        w.hook = function(event) if event == eventName then w.alive = false end end
        failed(apply(w, s, flow(), {Exposure2012=1}), 'cancelled', w.copies > 0)
        assert(#w.sets == 0)
    end)
end
test('D5 expires while backup yields and never creates a copy', function(w)
    local s = w:snapshot(w.executor)
    w.hook = function(event) if event == 'prepare' then w.time = w.time + 31 end end
    failed(apply(w, s), 'token_expired')
    assert(w.copies == 0)
end)
test('D5 keeps final D3 optimistic comparison directly adjacent to setter', function(w)
    local r = apply(w, w:snapshot(w.executor))
    w.events = {}
    r = apply(w, r.snapshot, flow('continue'), {Exposure2012=1})
    success(w, r)
    local lastRead
    for i, event in ipairs(w.events) do
        if event == 'get:return:Exposure2012' then lastRead = i end
        if event == 'set:before' then assert(lastRead == i - 1) end
    end
end)
for _, mode in ipairs({'work', 'version', 'replay'}) do
    for _, field in ipairs({'session_id', 'candidate_id'}) do
        for _, name in ipairs({'unlocked', 'protected', 'readonly', 'do-not-edit'}) do
            test(mode .. ' rejects generated protected name ' .. field .. '=' .. name, function(w)
                local s, f = w:snapshot(w.executor), flow(mode)
                f[field] = name
                failed(apply(w, s, f), 'protected_photo')
                assert(w.prepares == 0 and w.copies == 0 and #w.sets == 0)
                assert(w.executor.latest.token == s.expected_token)
                for _, event in ipairs(w.events) do assert(event ~= 'select:before') end
            end)
        end
    end
end
local function full(depth)
    local value = 'leaf'
    for _ = 1, depth do value = {Full=value} end
    return value
end
for _, mode in ipairs({'work', 'version', 'replay'}) do
    for _, case in ipairs({'400k', 'depth36', 'escaped', 'master-only'}) do
        test(mode .. ' preflights full final envelope before ALL side effects: ' .. case, function(w)
            if case == '400k' then w.source.settings.Full = string.rep('x', 400000)
            elseif case == 'escaped' then w.source.settings.Full = string.rep('\0', 70000)
            elseif case == 'master-only' then
                local p = w:photo(123, w.source.data.path, true, 'ordinary')
                p.data.masterPhoto = w.source
                w.source.data.virtualCopies, w.target, w.selected = {p}, p, {p}
                w.source.settings.Full = string.rep('x', 600000)
            else w.source.settings.Full = full(36) end
            local s = w:snapshot(w.executor)
            assert(#Json.encode({result={snapshot=s}}) < 1024 * 1024)
            failed(apply(w, s, flow(mode)), 'result_invalid')
            assert(w.copies == 0 and #w.sets == 0 and w.prepares == 0 and w.module == 'library')
            for _, event in ipairs(w.events) do assert(event ~= 'select:before') end
        end)
    end
end
test('full master evidence at wire depth 40 remains valid without truncation', function(w)
    w.source.settings.Full = full(35)
    local r = apply(w, w:snapshot(w.executor))
    success(w, r)
    assert(Json.encode(r.evidence.master.before.Full) == Json.encode(full(35)))
end)
test('continue budgets actual master before module/setters but true noop needs no evidence', function(w)
    local started = apply(w, w:snapshot(w.executor))
    assert(started.ok)
    w.source.settings.Full = string.rep('x', 600000)
    w.events = {}
    local prepares = w.prepares
    failed(apply(w, started.snapshot, flow('continue'), {Exposure2012=1}), 'result_invalid')
    assert(w.prepares == prepares and w.copies == 1 and #w.sets == 0)
    for _, event in ipairs(w.events) do assert(event ~= 'select:before' and event ~= 'module:switch') end
    local r = apply(w, w:snapshot(w.executor), flow('continue'), {Exposure2012=0})
    assert(r.ok and r.changed == false and r.evidence == nil)
end)
for _, case in ipairs({'bounded', 'oversize', 'depth', 'metadata'}) do
    test('final SDK growth ' .. case .. ' succeeds or safely fails without an issued token', function(w)
        local s = w:snapshot(w.executor)
        w.hook = function(event)
            if event == 'set:after' then
                if case == 'depth' then w.target.settings.Full = full(37)
                elseif case == 'metadata' then
                    w.target.data.lastEditTime, w.target.data.editCount = 1e200, 1e200
                else w.target.settings.Full = string.rep('x', case == 'bounded' and 8192 or 1100000) end
            end
        end
        local r = apply(w, s, flow(), {Exposure2012=1})
        assert(w.copies == 1 and #w.sets == 1)
        if case == 'bounded' or case == 'metadata' then success(w, r)
        else
            failed(r, 'result_invalid', true)
            assert(w.executor.latest == nil and r.snapshot == nil and r.evidence == nil)
        end
    end)
end
-- RAW ownership is established only through the public empty-patch workflow.
-- This is test setup for an existing branch, not automatic request splitting.
local function rawSource(w, kind)
    if kind == 'owned' then return w:emptyWork() end
    if kind == 'unowned' then
        local p = w:photo(123, w.source.data.path, true, 'PLNT|session-1|a|v000001|work')
        p.data.masterPhoto, p.data.fileFormat = w.source, w.source.data.fileFormat
        w.source.data.virtualCopies, w.target, w.selected = {p}, p, {p}
    end
    return w:snapshot(w.executor)
end
local function policyJob(w, snapshot, mode, params)
    if mode == 'apply' then return w:applyJob(snapshot, params) end
    return job(w, snapshot, flow(mode), params)
end
local function checkpoint(w)
    return {prepares=w.prepares, copies=w.copies, sets=#w.sets, events=#w.events, module=w.module}
end
local function rejectedWithoutEffects(w, j, code, before)
    failed(w:run(w.executor, j), code)
    assert(w.prepares == before.prepares and w.copies == before.copies and #w.sets == before.sets)
    assert(w.module == before.module and w.executor.latest == nil)
    for i=before.events+1,#w.events do
        local event = w.events[i]
        assert(not event:match('^select:') and not event:match('^create:')
            and not event:match('^set:') and not event:match('^metadata:') and event ~= 'module:switch')
    end
    failed(w:run(w.executor, j), 'stale_token')
end
for _, format in ipairs({'RAW', 'DNG'}) do
    for _, source in ipairs({'master', 'unowned', 'owned'}) do
        for _, mode in ipairs({'apply', 'work', 'version', 'continue'}) do
            for _, patch in ipairs({'exposure', 'WB', 'same-value'}) do
                testRaw('controller policy ' .. format .. '/' .. source .. '/' .. mode .. '/' .. patch, function(w)
                    w.source.data.fileFormat = format
                    w.source.data.path = format == 'DNG' and '/photos/a.dng' or '/photos/a.nef'
                    local s = rawSource(w, source)
                    assert(w.target.data.fileFormat == format and s.path == w.source.data.path)
                    local params = patch == 'WB' and {Temp=6000, Tint=10, Exposure2012=0}
                        or patch == 'exposure' and {Exposure2012=1} or {Exposure2012=0, Temp=5500, Tint=10}
                    local j = policyJob(w, s, mode, params)
                    local before = checkpoint(w)
                    if mode == 'continue' and source ~= 'owned' then
                        rejectedWithoutEffects(w, j, 'ownership_lost', before)
                    elseif patch ~= 'same-value' and (source ~= 'owned' or mode == 'work' or mode == 'version') then
                        rejectedWithoutEffects(w, j, 'raw_vc_controller_write_blocked', before)
                    else
                        local r = w:run(w.executor, j)
                        assert(r.ok, r.code)
                        if mode == 'work' or mode == 'version' then
                            assert(r.changed and w.copies == before.copies + 1 and w.prepares == before.prepares + 1)
                            assert(r.snapshot.photo_id ~= s.photo_id and fixture.eq(r.snapshot.settings, s.settings))
                            assert(#w.sets == before.sets + (mode == 'version' and 1 or 0))
                            if mode == 'version' then assert(w.sets[#w.sets].operation == 'setRawMetadata') end
                        elseif patch == 'same-value' then
                            assert(not r.changed and r.snapshot.photo_id == s.photo_id)
                            assert(w.copies == before.copies and w.prepares == before.prepares and #w.sets == before.sets)
                            for i=before.events+1,#w.events do
                                assert(not w.events[i]:match('^select:') and w.events[i] ~= 'module:switch')
                            end
                        else
                            assert(r.changed and r.snapshot.photo_id == s.photo_id and w.copies == before.copies)
                            assert(w.prepares == before.prepares + 1 and #w.sets == before.sets + (patch == 'WB' and 2 or 1))
                            assert(w.source.settings.Exposure2012 == 0 and w.source.settings.Temperature == 5500)
                            assert(r.snapshot.params.Exposure2012 == (patch == 'exposure' and 1 or 0))
                            if patch == 'WB' then
                                assert(r.snapshot.params.Temp == 6000 and r.snapshot.params.Tint == 10)
                                assert(r.snapshot.settings.WhiteBalance == 'Custom')
                            end
                        end
                        failed(w:run(w.executor, j), 'stale_token')
                    end
                end)
            end
        end
    end
end
for _, mode in ipairs({'work', 'version', 'replay'}) do
    for _, source in ipairs({'master', 'unowned', 'owned'}) do
        testRaw('empty RAW clone remains available: ' .. source .. '/' .. mode, function(w)
            local s = rawSource(w, source)
            local before = checkpoint(w)
            local j = job(w, s, flow(mode), {})
            local r = w:run(w.executor, j)
            success(w, r, before.sets)
            assert(w.copies == before.copies + 1 and w.prepares == before.prepares + 1)
            assert(fixture.eq(s.settings, r.snapshot.settings) and r.snapshot.photo_id ~= s.photo_id)
            assert(#w.sets == before.sets + (mode == 'version' and 1 or 0))
            failed(w:run(w.executor, j), 'stale_token')
        end)
    end
end
for _, mode in ipairs({'apply', 'continue'}) do
    for _, readiness in ipairs({'nil-controller', 'stale-controller', 'module'}) do
        testRaw('owned RAW is not a readiness guarantee: ' .. mode .. '/' .. readiness, function(w)
            local s = w:emptyWork()
            local before = checkpoint(w)
            if readiness == 'nil-controller' then w.nilController = 'Exposure2012'
            elseif readiness == 'stale-controller' then
                w.sdk.LrDevelopController.getValue = function() return .5 end
            else w.module, w.stuckModule = 'library', true end
            local j = policyJob(w, s, mode, {Exposure2012=1})
            failed(w:run(w.executor, j), readiness == 'nil-controller' and 'param_unavailable'
                or readiness == 'stale-controller' and 'stale_snapshot' or 'module_not_ready')
            assert(w.copies == before.copies and #w.sets == before.sets and w.prepares == before.prepares + 1)
            assert(w.executor.latest == nil)
            failed(w:run(w.executor, j), 'stale_token')
        end)
    end
end
for _, source in ipairs({'renamed', 'sealed', 'restarted'}) do
    for _, mode in ipairs({'apply', 'continue', 'work', 'version'}) do
        testRaw('RAW ownership/protection cannot bypass clone policy: ' .. source .. '/' .. mode, function(w)
            local first = apply(w, w:snapshot(w.executor), flow(source == 'sealed' and 'version' or 'work'))
            assert(first.ok, first.code)
            if source == 'renamed' then w.target.data.copyName = 'archive ReadOnly'
            elseif source == 'sealed' then w.target.data.copyName = 'ordinary renamed version'
            else w.executor = w:new() end
            local s = w:snapshot(w.executor)
            local j = policyJob(w, s, mode, {Exposure2012=1})
            local code = 'raw_vc_controller_write_blocked'
            if mode == 'apply' or mode == 'continue' then
                code = source == 'renamed' and 'protected_photo' or source == 'sealed' and 'immutable_version'
                    or mode == 'continue' and 'ownership_lost' or code
            end
            rejectedWithoutEffects(w, j, code, checkpoint(w))
        end)
    end
end
for _,mode in ipairs({'work','version','continue'}) do
    test('B curve workflow evidence and immutable master: '..mode,function(w)
        w:curveSupport()
        local s=w:snapshot(w.executor)
        if mode=='continue' then s=apply(w,s,flow()).snapshot end
        local targets={ToneCurvePV2012Red={0,0,100,90,255,255}}
        local r=apply(w,s,flow(mode),targets)
        success(w,r)
        assert(#w.photoWrites==1 and r.snapshot.settings.ToneCurveName2012=='Custom')
        assert(r.snapshot.settings.ToneCurvePV2012Red[4]==90 and w.source.settings.ToneCurvePV2012Red[3]==255)
        assert(#r.evidence.write_targets==(mode=='version' and 3 or 2))
        if mode=='version' then assert(w.sets[#w.sets].operation=='setRawMetadata') end
        local readonly={}; for k,v in pairs(s.settings) do readonly[k]=v end
        readonly.ToneCurvePV2012Red,readonly.ToneCurveName2012=targets.ToneCurvePV2012Red,'Custom'
        assert(fixture.eq(readonly,r.snapshot.settings))
    end)
end
test('optional short Palantir copy_name works across work and continue and rejects unsafe names', function(w)
    local f = flow('work')
    f.copy_name = 'Palantir 1211-2330'
    local r = apply(w, w:snapshot(w.executor), f, {})
    assert(r.ok and r.snapshot.copy_name == 'Palantir 1211-2330')
    local c = apply(w, r.snapshot, flow('continue'), {Exposure2012=0.5})
    assert(c.ok and c.snapshot.copy_name == 'Palantir 1211-2330')
    for _, bad in ipairs({'Final Cut', 'Palantir ', 'Palantir protected', 'Palantir a|b'}) do
        local bf = flow('work')
        bf.copy_name = bad
        local res = apply(w, w:snapshot(w.executor), bf, {})
        assert(not res.ok and (res.code == 'invalid_job' or res.code == 'protected_photo'))
    end
end)
print(string.format('Workflow: %d tests passed', count))
