-- D6 contracts: synthetic SDK data only, no Lightroom, XMP, network or disk writes.
local root = (arg[0]:match('^(.*[/\\])') or './') .. '../../'
local nativePcall = pcall
local fixture = assert(loadfile(root .. 'tests/lua/test_bridge_commands.lua'))('fixture')
local Json = require 'Json'
local Native = require 'NativeMasks'
local clone, eq = fixture.clone, fixture.eq
local count = 0
local GROUPS = 'MaskGroupBasedCorrections'
local keys = {'LocalExposure2012', 'LocalContrast2012', 'LocalHighlights2012', 'LocalShadows2012',
    'LocalWhites2012', 'LocalBlacks2012', 'LocalClarity2012', 'LocalDehaze', 'LocalTexture',
    'LocalSaturation', 'LocalTemperature', 'LocalTint', 'LocalSharpness', 'LocalLuminanceNoise',
    'LocalMoire', 'LocalDefringe'}
-- Synthetic storage-unit targets only; not suggested UI values or host evidence.
local nativeTargets = {mask_create=0.125, mask_update=-0.0625}
local kinds = {subject={'aiSelection','subject'}, sky={'aiSelection','sky'}, background={'aiSelection','background'},
    objects={'aiSelection','objects'}, people={'aiSelection','people'}, landscape={'aiSelection','landscape'},
    radial={'radialGradient'}, linear={'gradient'}, color={'rangeMask','color'},
    luminance={'rangeMask','luminance'}, depth={'rangeMask','depth'}, brush={'brush'}}
local function group(id)
    return {CorrectionSyncID=id, CorrectionName='Existing', LocalExposure2012=.1,
        Unknown={keep={false, 'opaque'}}, CorrectionMasks={{What='Mask/Image', MaskID='component-' .. id,
            MaskDigest='digest-' .. id, WholeImageArea='0,0,1,1', MaskActive=true, ErrorReason=0,
            UnknownMask={keep='complete'}}}}
end
local function mock()
    local w = fixture.mock('raw') -- D6 retains its original RAW scope; no controller-copy gate.
    w.module, w.maskCreates, w.attaches, w.readbacks = 'develop', 0, 0, 0
    w.source.settings[GROUPS] = {group('old')}
    w.source.settings.Null, w.source.settings.Empty = Json.null, Json.array()
    local photo = w.photo
    local function attach(p)
        function p:applyDevelopSettings(settings)
            assert(w.sdkDepth > 0 and coroutine.running())
            assert(w.maskGate and w.prepares > 0 and self.data.isVirtualCopy and self ~= w.source)
            assert(next(settings) == GROUPS and next(settings, GROUPS) == nil, 'only group patch allowed')
            w.attaches = w.attaches + 1
            w:event('attach:before', self, settings)
            self.settings[GROUPS] = clone(settings[GROUPS])
            self.data.editCount = self.data.editCount + 1
            self.data.lastEditTime = w.time
            w:event('attach:after', self)
        end
    end
    attach(w.source)
    function w:photo(...)
        local p = photo(self, ...); attach(p); return p
    end
    local gate = w.catalog.withWriteAccessDo
    function w.catalog:withWriteAccessDo(label, callback)
        if label ~= 'Palantir native mask adjustment' then return gate(self, label, callback) end
        assert(w.sdkDepth > 0 and w.prepares > 0)
        w:event('gate:before')
        w.maskGate = true
        if not w.skipCallback then callback() end
        if w.repeatCallback then callback() end
        w.maskGate = false
        w:event('gate:after')
    end
    w.sdk.LrApplication.versionString = function() w:event('version'); return '14.3 fixture' end
    w.sdk.LrDevelopController.createNewMask = function(...)
        assert(select('#', ...) == 2, 'exactly two arguments, no geometry')
        local kind, subtype = ...
        assert(w.sdkDepth > 0 and coroutine.running() and w.module == 'develop' and not w.maskGate)
        assert(w.prepares > 0 and w.target.data.isVirtualCopy and w.target ~= w.source)
        w.maskCreates = w.maskCreates + 1
        w.createAt, w.createKind, w.createSubtype = w.time, kind, subtype
        w:event('mask:before')
        if w.createImpl then return w.createImpl(kind, subtype) end
        local groups = w.target.settings[GROUPS]
        groups[#groups + 1] = group('new-' .. w.maskCreates)
        w:event('mask:after')
        return nil -- Documented API makes no return-value promise.
    end
    function w:maskSnapshot()
        local r = self:run(self.executor, self:job('mask_snapshot'))
        assert(r.ok, r.code); return r
    end
    function w:maskJob(snapshot, action, mask, params)
        local job = self:job(action or 'mask_create')
        self.requestSerial = (self.requestSerial or 0) + 1
        job.request_id = 'mask-' .. self.requestSerial
        job.expected_token = snapshot.expected_token
        job.mask = mask or {type='subject'}
        job.params = params or {LocalExposure2012=.25}
        return job
    end
    function w:create(mask, params)
        local job = self:maskJob(self:maskSnapshot().snapshot, 'mask_create', mask, params)
        return self:run(self.executor, job), job
    end
    function w:owned()
        return self:emptyWork() -- Earn ownership without a blocked first RAW controller write.
    end
    return w
end
local function test(name, fn)
    local w = mock()
    local ok, err = nativePcall(fn, w)
    _G.pcall = nativePcall
    if not ok then error(name .. ': ' .. tostring(err), 0) end
    count = count + 1; print('PASS ' .. name)
end
local function failed(r, code, written)
    assert(r.ok == false and r.code == code, 'expected ' .. code .. ', got ' .. tostring(r.code))
    assert(r.may_have_written == (written or false), 'incorrect write uncertainty')
    assert(not r.message and not r.error, 'no SDK text on wire')
end
local function untouched(w)
    assert(w.copies == 0 and w.maskCreates == 0 and w.attaches == 0 and #w.sets == 0)
end
local function success(w, r, creation)
    assert(r.ok and r.changed and r.code == 'ok', r.code)
    assert(r.sdk_verified == true and r.history_verified == false and r.preview_verified == false)
    assert(r.snapshot.is_virtual_copy and r.snapshot.photo_id ~= '10' and r.snapshot.expected_token)
    assert(r.mask.creation == (creation or 'verified') and r.mask.adjustment == 'verified')
    assert(r.mask.geometry_ready and r.mask.panel_verified == false and r.mask.coverage_verified == false)
    assert(r.evidence.master.photo_id == '10' and r.evidence.master.catalog_id == w.catalog.path)
    assert(eq(r.evidence.master.before, r.evidence.master.after))
    assert(eq(r.evidence.master.after, w.source.settings))
    for _, target in ipairs(r.evidence.write_targets) do
        assert(target.photo_id == r.snapshot.photo_id and target.is_virtual_copy == true)
        assert(target.operation == 'createNewMask' or target.operation == 'applyDevelopSettings')
    end
end

test('require and summary are SDK-free and detached; unique IDs only', function(w)
    local imports = #w.imports
    local s = clone(w.source.settings)
    s[GROUPS][#s[GROUPS] + 1] = group('dup'); s[GROUPS][#s[GROUPS] + 1] = group('dup')
    s[GROUPS][#s[GROUPS] + 1] = {CorrectionName='no ID'}
    s[GROUPS][1].CorrectionName = nil
    s[GROUPS][1].LocalBogus, s[GROUPS][1].LocalTexture = 9, .02
    local rows = Native.summary(s)
    assert(#rows == 1 and rows[1].correction_id == 'old' and rows[1].name == '')
    assert(rows[1].geometry_ready and rows[1].params.LocalTexture == .02 and not rows[1].params.LocalBogus)
    assert(rows[1].params.LocalExposure2012 == .1 and #w.imports == imports)
    rows[1].params.LocalExposure2012 = 7; assert(s[GROUPS][1].LocalExposure2012 == .1)
    assert(Json.encode(Native.summary({})) == '[]')
end)
for _, mode in ipairs({'empty', 'sparse', 'what', 'id', 'digest', 'area', 'inactive', 'error', 'false-error', 'mixed'}) do
    test('geometry is fail-closed: ' .. mode, function(w)
        local g = group('x'); local m = g.CorrectionMasks[1]
        if mode == 'empty' then g.CorrectionMasks = {}
        elseif mode == 'sparse' then g.CorrectionMasks = {[2]=m}
        elseif mode == 'what' then m.What='Mask/RadialGradient'
        elseif mode == 'id' then m.MaskID=''
        elseif mode == 'digest' then m.MaskDigest=nil
        elseif mode == 'area' then m.WholeImageArea={}
        elseif mode == 'inactive' then m.MaskActive=false
        elseif mode == 'error' then m.ErrorReason=1
        elseif mode == 'false-error' then m.ErrorReason=false
        else g.CorrectionMasks[2]={What='Mask/Gradient'} end
        assert(not Native.summary({[GROUPS]={g}})[1].geometry_ready)
    end)
end
test('snapshot uses D3 shape without selecting, switching, preparing or writing', function(w)
    w.module, w.target = 'library', nil
    local r = w:maskSnapshot()
    assert(r.snapshot.photo_id == '10' and eq(r.snapshot.settings, w.source.settings))
    assert(r.capabilities.lr_version == '14.3 fixture' and r.capabilities.api_present)
    assert(r.capabilities.host_verified == false and #r.masks == 1)
    for kind in pairs(kinds) do
        assert(r.capabilities.types[kind].status == 'unprobed' and #r.capabilities.types[kind].reason > 0)
    end
    assert(r.capabilities.types.radial.reason:find('unverified'))
    assert(w.prepares == 0 and w.module == 'library'); untouched(w)
    for _, event in ipairs(w.events) do assert(not event:match('^select:') and event ~= 'module:switch') end
end)
test('v2 boundaries distinguish API absence, host uncertainty and product omissions', function(w)
    for _, present in ipairs({false, true}) do
        local caps = Native.capabilities('999.0', present, true)
        local boundary, n = caps.boundary_v2, 0
        assert(boundary.schema_version == 2 and boundary.host_verified == false)
        local function check(entry, state)
            assert(entry.host_verified == false and entry.support_state == state)
            local handoff = entry.fallback_handoff
            assert(handoff.target == 'lightroom_manual_refinement' and handoff.guide == 'mask.guide')
            assert(handoff.auto_execute == false and #handoff.reason > 0)
        end
        for kind, spec in pairs(kinds) do
            n = n + 1
            check(boundary.types[kind], not present and 'api_missing' or
                spec[1] == 'aiSelection' and 'host_unverified' or 'not_expressed')
        end
        assert(n == 12 and #keys == 16 and #Native.summary({}) == 0)
        check(boundary.geometry, 'not_expressed'); check(boundary.range, 'not_expressed')
        for _, op in ipairs({'Add', 'Subtract', 'Intersect'}) do
            check(boundary.boolean_operations[op], 'not_expressed')
        end
        check(boundary.local_params.LocalGrain, 'not_expressed')
        assert(not Native.validateParams({LocalGrain=.1}))
        for _, field in ipairs({'geometry', 'range', 'Add', 'Subtract', 'Intersect', 'boundary_v2'}) do
            local job = w:maskJob({expected_token='opaque'})
            job.mask[field] = boundary
            assert(not Native.validateJob(job))
        end
        boundary.types.subject.host_verified = true
        assert(Native.capabilities('1.0', present, true).boundary_v2.types.subject.host_verified == false)
    end
    assert(Native.capabilityBoundary().types.subject.support_state == 'host_unverified')
    untouched(w)
end)
test('unknown LR version never guesses host support', function(w)
    w.sdk.LrApplication.versionString = nil
    local r = w:maskSnapshot()
    assert(r.capabilities.lr_version == 'unknown' and not r.capabilities.host_verified)
end)
for _, missing in ipairs({'controller', 'create', 'read'}) do
    test('missing native capability: ' .. missing, function(w)
        if missing == 'controller' then w.sdk.LrDevelopController = nil
        elseif missing == 'create' then w.sdk.LrDevelopController.createNewMask = nil
        else w.source.getDevelopSettings = nil end
        local r = w:run(w.executor, w:job('mask_snapshot'))
        if missing == 'controller' then
            failed(r, 'sdk_error'); assert(r.capabilities == nil); untouched(w); return
        end
        if missing == 'read' then failed(r, 'mask_unsupported') else assert(r.ok, r.code) end
        assert(r.capabilities.api_present == false and not r.capabilities.host_verified)
        for kind in pairs(kinds) do assert(r.capabilities.types[kind].status == 'unsupported') end
        untouched(w)
    end)
end
for _, event in ipairs({'version', 'settings'}) do
    test('capability exception is not unsupported: ' .. event, function(w)
        w.hook = function(e) if e == event then error('private SDK message') end end
        failed(w:run(w.executor, w:job('mask_snapshot')), 'sdk_error'); untouched(w)
    end)
end
for kind, expected in pairs(kinds) do
    test('documented create mapping and no invented geometry: ' .. kind, function(w)
        local r = w:create({type=kind})
        assert(w.createKind == expected[1] and w.createSubtype == expected[2] and w.maskCreates == 1)
        if expected[1] == 'aiSelection' then
            success(w, r); assert(w.attaches == 1 and #r.evidence.write_targets == 2)
            assert(r.mask.type == kind and r.mask.correction_id == 'new-1')
            assert(r.snapshot.settings[GROUPS][2].LocalExposure2012 == .25)
        else
            failed(r, 'mask_geometry_pending', true)
            assert(r.mask.creation == 'requested' and not r.mask.geometry_ready and w.attaches == 0)
            assert(w.time - w.createAt >= 15 and w.time - w.createAt < 15.2)
        end
    end)
end
local function nativeGroup(id, requested, populated)
    local g = group(id)
    for i, key in ipairs(keys) do
        g[key] = nil
        if key == requested then g[key] = .375
        elseif populated then g[key] = i / 64 end
    end
    g.LocalFuture = {opaque={false, Json.null, Json.array()}}
    g.CorrectionMasks[2] = group(id .. '-secondary').CorrectionMasks[1]
    return g
end
local function singleKeyJob(w, action, key, populated)
    local seed = nativeGroup('target', key, populated)
    w.source.settings[GROUPS] = {nativeGroup('old', key, true), nativeGroup('other-old', key, false)}
    if action == 'mask_update' then
        table.insert(w.source.settings[GROUPS], clone(seed))
        w:owned()
    else
        w.createImpl = function() table.insert(w.target.settings[GROUPS], clone(seed)) end
    end
    local before = w:maskSnapshot().snapshot
    local spec = action == 'mask_create' and {type='subject'} or {correction_id='target'}
    return w:maskJob(before, action, spec, {[key]=nativeTargets[action]}), before, seed
end
for _, key in ipairs(keys) do
    for _, action in ipairs({'mask_create', 'mask_update'}) do
        for _, populated in ipairs({false, true}) do
            test('single Local native units preserve full state: ' .. key .. ' / ' .. action
                .. ' / populated=' .. tostring(populated), function(w)
                local job, before, seed = singleKeyJob(w, action, key, populated)
                local master, originalJob = clone(w.source.settings), clone(job)
                local expected = clone(before.settings)
                if action == 'mask_create' then table.insert(expected[GROUPS], clone(seed)) end
                expected[GROUPS][3][key] = nativeTargets[action]
                local r = w:run(w.executor, job)
                success(w, r, action == 'mask_create' and 'verified' or 'not_requested')
                assert(eq(job, originalJob) and next(job.params) == key and next(job.params, key) == nil)
                assert(type(r.snapshot.settings[GROUPS][3][key]) == 'number')
                assert(r.snapshot.settings[GROUPS][3][key] == nativeTargets[action], 'native value was scaled or added')
                for _, other in ipairs(keys) do
                    if other ~= key then
                        assert(eq(r.snapshot.settings[GROUPS][3][other], seed[other]), 'unrequested ' .. other)
                        assert((r.snapshot.settings[GROUPS][3][other] ~= nil) == populated, 'missing key invented')
                    end
                end
                assert(eq(r.snapshot.settings, expected) and eq(w.target.settings, expected))
                assert(eq(r.snapshot.params, before.params) and eq(w.source.settings, master))
                assert(r.mask.correction_id == 'target' and w.copies == 1 and #w.sets == 0)
                assert(w.maskCreates == (action == 'mask_create' and 1 or 0) and w.attaches == 1)
                assert(#r.evidence.write_targets == (action == 'mask_create' and 2 or 1))
                if action == 'mask_update' then assert(r.snapshot.photo_id == before.photo_id) end
                local reread = w:maskSnapshot().snapshot
                assert(eq(reread.settings, expected) and eq(reread.params, before.params))
                assert(eq(w.source.settings, master) and w.attaches == 1 and #w.sets == 0)
            end)
        end
    end
end
for i, key in ipairs(keys) do
    -- Rotate the unrequested key so every Local key is also a drift victim.
    local other = keys[i % #keys + 1]
    for _, action in ipairs({'mask_create', 'mask_update'}) do
        for _, timing in ipairs({'first-read', 'second-read'}) do
            for _, mode in ipairs({'clamp', 'unrequested-value', 'unrequested-added', 'unrequested-removed'}) do
                test('single Local readback rejects ' .. key .. ' / ' .. action .. ' / ' .. timing
                    .. ' / ' .. mode, function(w)
                    local job = singleKeyJob(w, action, key, mode ~= 'unrequested-added')
                    local master, injected, reads = clone(w.source.settings), false, 0
                    w.hook = function(event, photo)
                        if event == 'settings' and photo == w.target and w.attaches > 0 then reads = reads + 1 end
                        local boundary = timing == 'first-read' and 'attach:after' or 'sleep'
                        if event ~= boundary or w.attaches == 0 or injected then return end
                        -- Master evidence sleeps too; wait until the first target read really happened.
                        if timing == 'second-read' and reads == 0 then return end
                        assert(reads == (timing == 'first-read' and 0 or 1))
                        injected = true
                        local target = w.target.settings[GROUPS][3]
                        if mode == 'clamp' then target[key] = nativeTargets[action] / 2
                        elseif mode == 'unrequested-value' then target[other] = target[other] + .0000005
                        elseif mode == 'unrequested-added' then assert(target[other] == nil); target[other] = 0
                        else assert(target[other] ~= nil); target[other] = nil end
                    end
                    local r = w:run(w.executor, job)
                    failed(r, 'mask_readback_mismatch', true)
                    assert(injected and r.mask.phase == 'readback' and r.mask.adjustment == 'requested')
                    assert(reads == (timing == 'first-read' and 1 or 2), 'wrong target readback boundary')
                    assert(r.mask.creation == (action == 'mask_create' and 'verified' or 'not_requested'))
                    assert(w.attaches == 1 and w.maskCreates == (action == 'mask_create' and 1 or 0))
                    assert(w.copies == 1 and #w.sets == 0 and w.executor.latest == nil)
                    assert(eq(w.source.settings, master))
                end)
            end
        end
    end
end
test('all sixteen native values accept finite storage units without ranges or conversion', function(w)
    local params = {}
    for i, key in ipairs(keys) do params[key] = i % 2 == 0 and -1e100 or .123456789 end
    local r = w:create({type='subject', name='人物主体'}, params)
    success(w, r)
    for key, value in pairs(params) do assert(r.snapshot.settings[GROUPS][2][key] == value) end
    assert(r.snapshot.settings[GROUPS][2].CorrectionName == '人物主体')
    assert(eq(r.snapshot.settings[GROUPS][1], w.source.settings[GROUPS][1]))
    assert(r.snapshot.settings.Null == Json.null and Json.isArray(r.snapshot.settings.Empty))
end)
for _, params in ipairs({{}, Json.array(), Json.null, {LocalExposure2012=true}, {LocalExposure2012='1'},
    {LocalExposure2012=0/0}, {LocalExposure2012=math.huge}, {LocalExposure2012=-math.huge},
    {Exposure2012=1}, {LocalExposure=1}, {LocalVibrance=1}, {LocalBogus=1}, {LocalExposure2012=1, extra=0}}) do
    test('executor rejects invalid Local group ' .. tostring(count + 1), function(w)
        local snapshot = w:maskSnapshot().snapshot
        local j = w:maskJob(snapshot, nil, nil, params)
        failed(w:run(w.executor, j), 'invalid_params'); untouched(w)
        assert(w.executor.latest == nil and w.prepares == 0)
    end)
end
local invalidLocalValues = {
    {name='true', value=true}, {name='false', value=false}, {name='string', value='0.125'},
    {name='null', value=Json.null}, {name='object', value={}}, {name='array', value=Json.array()},
    {name='nan', value=0/0}, {name='positive-infinity', value=math.huge},
    {name='negative-infinity', value=-math.huge},
}
for _, key in ipairs(keys) do
    for _, action in ipairs({'mask_create', 'mask_update'}) do
        for _, invalid in ipairs(invalidLocalValues) do
            test('single Local rejects nonnumeric or nonfinite input: ' .. key .. ' / ' .. action
                .. ' / ' .. invalid.name, function(w)
                local job = singleKeyJob(w, action, key, true)
                job.params = {[key]=invalid.value}
                local copies, prepares = w.copies, w.prepares
                local master, target = clone(w.source.settings), clone(w.target.settings)
                assert(not Native.validateParams(job.params))
                local valid, code = Native.validateJob(job)
                assert(not valid and code == 'invalid_params')
                failed(w:run(w.executor, job), 'invalid_params')
                assert(w.copies == copies and w.prepares == prepares)
                assert(w.maskCreates == 0 and w.attaches == 0 and #w.sets == 0)
                assert(eq(w.source.settings, master) and eq(w.target.settings, target))
                assert(w.executor.latest == nil)
            end)
        end
    end
end
for _, name in ipairs({'', ' ', 'a\n', 'a\0', 'a\127', 'a\194\128', string.rep('x',129), string.rep('中',43), true}) do
    test('invalid mask name ' .. tostring(count + 1), function(w)
        local j = w:maskJob(w:maskSnapshot().snapshot, nil, {type='subject',name=name})
        failed(w:run(w.executor,j), 'invalid_job'); untouched(w)
    end)
end
test('optional names and 128-byte boundary are supported', function(w)
    local r = w:create({type='subject',name=string.rep('x',128)})
    success(w,r); assert(#r.snapshot.settings[GROUPS][2].CorrectionName == 128)
end)
for _, extra in ipairs({'target', 'workflow', 'geometry', 'output_path', 'directory'}) do
    test('mask worker contract forbids extra field ' .. extra, function(w)
        local j = w:maskJob(w:maskSnapshot().snapshot); j[extra] = {}
        failed(w:run(w.executor,j), 'invalid_job'); untouched(w)
    end)
end
for _, bad in ipairs({{type='aiSelection'}, {type='gradient'}, {type='subject',geometry={}},
    {type='subject',correction_id='old'}, {type=true}, {}}) do
    test('mask create exact schema ' .. tostring(count + 1), function(w)
        failed(w:run(w.executor,w:maskJob(w:maskSnapshot().snapshot,nil,bad)), 'invalid_job'); untouched(w)
    end)
end
test('AI nil return with delayed group and delayed geometry succeeds once', function(w)
    w.createImpl = function() return nil end
    local stages = 0
    w.hook = function(event)
        if event == 'sleep' and w.maskCreates > 0 then
            stages = stages + 1
            if stages == 2 then
                local g = group('delayed'); g.CorrectionMasks[1].MaskDigest = nil
                table.insert(w.target.settings[GROUPS],g)
            elseif stages == 4 then w.target.settings[GROUPS][2].CorrectionMasks[1].MaskDigest='complete' end
        end
    end
    local r = w:create(); success(w,r)
    assert(r.mask.correction_id == 'delayed' and w.maskCreates == 1 and w.attaches == 1 and stages >= 4)
end)
for _, mode in ipairs({'nil-return', 'returned-id', 'no-components', 'incomplete'}) do
    test('request or undocumented return is never successful geometry: ' .. mode, function(w)
        w.createImpl = function()
            if mode == 'no-components' or mode == 'incomplete' then
                local g=group('new')
                if mode == 'no-components' then g.CorrectionMasks={} else g.CorrectionMasks[1].MaskDigest='' end
                table.insert(w.target.settings[GROUPS],g)
            end
            if mode == 'returned-id' then return 'fake-return-ID' end
        end
        local r = w:create(); failed(r, 'mask_geometry_pending',true)
        assert(w.maskCreates == 1 and w.attaches == 0 and w.time < 16)
        assert(r.mask.phase == 'create_requested' and r.mask.adjustment == 'not_requested')
        assert(r.capabilities.types.subject.status == 'unprobed')
    end)
end
for _, mode in ipairs({'two-new', 'duplicate-new', 'duplicate-old', 'missing-id'}) do
    test('ambiguous groups never attach: ' .. mode, function(w)
        w.createImpl = function()
            local groups=w.target.settings[GROUPS]
            groups[#groups+1]=group('new')
            if mode == 'two-new' then groups[#groups+1]=group('second')
            elseif mode == 'duplicate-new' then groups[#groups+1]=group('new')
            elseif mode == 'duplicate-old' then groups[#groups+1]=group('old')
            else groups[#groups+1]={CorrectionMasks={}} end
        end
        failed(w:create(), 'mask_ambiguous', true); assert(w.maskCreates == 1 and w.attaches == 0)
    end)
end
test('pre-existing duplicate IDs fail before prepare', function(w)
    table.insert(w.source.settings[GROUPS], group('old'))
    failed(w:create(), 'mask_ambiguous'); assert(w.prepares == 0); untouched(w)
end)
test('create reuses D3-owned copy and update keeps correction identity', function(w)
    local s = w:owned(); local copies=w.copies
    local r=w:run(w.executor,w:maskJob(s)); success(w,r)
    assert(r.snapshot.photo_id == s.photo_id and w.copies == copies)
    local id=r.mask.correction_id
    local j=w:maskJob(r.snapshot,'mask_update',{correction_id=id,name='Renamed'},{LocalTexture=-.125})
    r=w:run(w.executor,j); success(w,r,'not_requested')
    assert(r.mask.type == 'existing' and r.mask.correction_id == id and w.copies == copies and w.maskCreates == 1)
    assert(#r.evidence.write_targets == 1 and r.snapshot.settings[GROUPS][2].CorrectionName == 'Renamed')
end)
test('same-value update still prepares and double-reads without a setter', function(w)
    local s=w:owned(); local prepares=w.prepares
    local j=w:maskJob(s,'mask_update',{correction_id='old'},{LocalExposure2012=.1})
    local reads=0
    w.hook=function(event,p) if event == 'settings' and p == w.target and w.prepares > prepares then reads=reads+1 end end
    local r=w:run(w.executor,j); success(w,r,'not_requested')
    assert(w.prepares == prepares+1 and w.attaches == 0 and w.maskCreates == 0 and #r.evidence.write_targets == 0)
    assert(reads >= 2 and r.changed == true)
end)
for _, mode in ipairs({'master', 'foreign-copy', 'restart'}) do
    test('update refuses unowned identity: ' .. mode, function(w)
        local s
        if mode == 'master' then s=w:maskSnapshot().snapshot
        else
            s=w:owned()
            if mode == 'restart' then w.executor=w:new() else w.executor.ownedCopies={} end
            s=w:maskSnapshot().snapshot
        end
        local copies,prepares=w.copies,w.prepares
        failed(w:run(w.executor,w:maskJob(s,'mask_update',{correction_id='old'})), 'ownership_lost')
        assert(w.copies == copies and w.prepares == prepares and w.attaches == 0)
    end)
end
for _, mode in ipairs({'missing', 'geometry'}) do
    test('update target must exist with verified geometry: ' .. mode, function(w)
        local s=w:owned()
        if mode == 'geometry' then w.target.settings[GROUPS][1].CorrectionMasks={}; s=w:maskSnapshot().snapshot end
        local j=w:maskJob(s,'mask_update',{correction_id=mode == 'missing' and 'absent' or 'old'})
        failed(w:run(w.executor,j),mode == 'missing' and 'mask_not_found' or 'mask_geometry_pending')
        assert(w.attaches == 0)
    end)
end
for _, mode in ipairs({'protected', 'immutable'}) do
    for _, action in ipairs({'mask_create','mask_update'}) do
        test('protection and immutable registry block ' .. action .. ': ' .. mode, function(w)
            local s=w:owned()
            if mode == 'protected' then w.target.data.copyName='archive ReadOnly'
            else w.executor.immutableCopies[w.catalog.path]={[s.photo_id]=s.path} end
            s=w:maskSnapshot().snapshot
            local m=action == 'mask_create' and {type='subject'} or {correction_id='old'}
            failed(w:run(w.executor,w:maskJob(s,action,m)),mode == 'protected' and 'protected_photo' or 'immutable_version')
            assert(w.maskCreates == 0 and w.attaches == 0 and w.copies == 1)
        end)
    end
end
test('protected source is not cloned by mask_create', function(w)
    w.source.data.copyName='保护 master'
    failed(w:create(),'protected_photo'); untouched(w)
end)
test('missing create API refuses write before backup or copy', function(w)
    w.sdk.LrDevelopController.createNewMask=nil
    failed(w:create(),'mask_unsupported'); untouched(w); assert(w.prepares == 0)
end)
test('missing attachment API refuses create before any mutation', function(w)
    w.source.applyDevelopSettings=nil
    failed(w:create(),'mask_unsupported'); untouched(w)
end)
test('update does not require create API or global getValue/setValue', function(w)
    local s=w:owned()
    w.sdk.LrDevelopController={}
    success(w,w:run(w.executor,w:maskJob(s,'mask_update',{correction_id='old'})),'not_requested')
end)
test('no automatic module switch on native write', function(w)
    w.module='library'
    failed(w:create(),'module_not_ready'); untouched(w); assert(w.prepares == 0)
    for _, event in ipairs(w.events) do assert(event ~= 'module:switch') end
end)
test('selection fallback allowed for create but multi-selection refused', function(w)
    local s=w:maskSnapshot().snapshot; w.target=nil
    local r=w:run(w.executor,w:maskJob(s)); success(w,r)
    local copies=w.copies
    w.selected={w.target,w.other}
    s=w:maskSnapshot().snapshot
    failed(w:run(w.executor,w:maskJob(s)), 'multiple_selection')
    assert(w.copies == copies and w.maskCreates == 1)
end)
for _, mode in ipairs({'settings','revision','path','identity'}) do
    test('complete prestate rejects stale ' .. mode, function(w)
        local s=w:maskSnapshot().snapshot
        if mode == 'settings' then w.source.settings[GROUPS][1].Unknown.keep[2]='changed'
        elseif mode == 'revision' then w.source.data.editCount=2
        elseif mode == 'path' then w.source.data.path='/photos/moved.nef'
        else w.source.data.copyName='renamed' end
        local r=w:run(w.executor,w:maskJob(s))
        assert(not r.ok and not r.may_have_written and w.prepares == 0); untouched(w)
    end)
end
for _, mode in ipairs({'no-ack','throw','expiry','cancel','drift'}) do
    test('prepare must finish before all native side effects: ' .. mode, function(w)
        local s=w:maskSnapshot().snapshot
        if mode == 'no-ack' then w.ack={ok=false} end
        if mode == 'throw' then w.prepareError=true end
        w.hook=function(event)
            if event ~= 'prepare' then return end
            if mode == 'expiry' then w.time=w.time+31
            elseif mode == 'cancel' then w.alive=false
            elseif mode == 'drift' then w.source.settings[GROUPS][1].LocalExposure2012=9 end
        end
        local r=w:run(w.executor,w:maskJob(s))
        assert(not r.ok and not r.may_have_written); untouched(w)
    end)
end
for _, mode in ipairs({'clamp','geometry','other-group','top-level','unknown-field','name','late-second-read'}) do
    test('readback detects ' .. mode .. ' without rollback/retry', function(w)
        local changed=false
        w.hook=function(event,p)
            if event ~= 'attach:after' and not (event == 'sleep' and w.attaches > 0 and mode == 'late-second-read') then return end
            if mode == 'late-second-read' and event ~= 'sleep' then return end
            if changed then return end
            changed=true; local gs=w.target.settings[GROUPS]
            if mode == 'clamp' then gs[2].LocalExposure2012=.2
            elseif mode == 'geometry' then gs[2].CorrectionMasks[1].MaskDigest='changed'
            elseif mode == 'other-group' then gs[1].LocalExposure2012=9
            elseif mode == 'top-level' or mode == 'late-second-read' then w.target.settings.Nested.masks[1].amount=99
            elseif mode == 'unknown-field' then gs[2].Unknown.keep[2]='changed'
            else gs[2].CorrectionName='wrong' end
        end
        local r=w:create({type='subject',name='Requested'})
        failed(r,'mask_readback_mismatch',true)
        assert(changed and w.maskCreates == 1 and w.attaches == 1 and r.mask.phase == 'readback')
        assert(r.mask.creation == 'verified' and r.mask.adjustment == 'requested')
        assert(w.source.settings[GROUPS][1].LocalExposure2012 == .1)
    end)
end
for _, value in ipairs({.2500005, .250002, '0.25', false}) do
    test('numeric tolerance only: ' .. tostring(value), function(w)
        w.hook=function(event)
            if event == 'attach:after' then w.target.settings[GROUPS][2].LocalExposure2012=value end
        end
        local r=w:create()
        if value == .2500005 then success(w,r) else failed(r,'mask_readback_mismatch',true) end
    end)
end
test('only HasSettings and UUID are ignored for LR bookkeeping', function(w)
    w.hook=function(event,p)
        if event == 'settings' and w.attaches > 0 and p == w.target then
            p.settings.HasSettings=true; p.settings.UUID=tostring(w.time)
        end
    end
    success(w,(w:create()))
end)
for _, mode in ipairs({'geometry','other-group','top-level'}) do
    test('pre-attachment callback re-reads and detects drift: ' .. mode, function(w)
        w.hook=function(event)
            if event ~= 'gate:before' then return end
            if mode == 'geometry' then w.target.settings[GROUPS][2].CorrectionMasks[1].MaskDigest='drift'
            elseif mode == 'other-group' then w.target.settings[GROUPS][1].Unknown.keep[2]='drift'
            else w.target.settings.Exposure2012=9 end
        end
        failed(w:create(),'mask_readback_mismatch',true); assert(w.attaches == 0)
    end)
end
for _, mode in ipairs({'old-group','top-level'}) do
    test('create must preserve pre-existing state: ' .. mode, function(w)
        w.hook=function(event)
            if event ~= 'mask:after' then return end
            if mode == 'old-group' then w.target.settings[GROUPS][1].Unknown.keep[2]='changed'
            else w.target.settings.Exposure2012=9 end
        end
        failed(w:create(),'mask_readback_mismatch',true); assert(w.attaches == 0)
    end)
end
test('master evidence detects external changes and never rewrites master', function(w)
    w.hook=function(event) if event == 'attach:after' then w.source.settings.Exposure2012=8 end end
    local r=w:create(); failed(r,'master_changed',true)
    assert(w.source.settings.Exposure2012 == 8 and w.maskCreates == 1 and w.attaches == 1)
end)
for _, event in ipairs({'mask:before','mask:after','gate:before','attach:before','attach:after','gate:after'}) do
    test('exception across native yielding boundary: ' .. event, function(w)
        w.yieldEvents={[event]=true}
        w.hook=function(e) if e == event then coroutine.yield('sdk-yield'); error('private credential') end end
        local r,j=w:create(); failed(r,'sdk_error',true)
        local creates,attaches=w.maskCreates,w.attaches
        w.hook=nil
        failed(w:run(w.executor,j),'duplicate_request',true)
        assert(w.maskCreates == creates and w.attaches == attaches and not Json.encode(r):find('credential'))
    end)
end
for _, boundary in ipairs({'mask:after','poll-sleep','gate:before','callback-get','attach:after','gate:after'}) do
    for _, mode in ipairs({'cancel','selection','module','rename','ownership','ttl'}) do
        test('yield guard ' .. boundary .. ': ' .. mode, function(w)
            local injected,reads=false,0
            if boundary == 'poll-sleep' then w.createImpl=function() end end
            w.hook=function(event,p)
                if w.maskGate and event == 'settings' then reads=reads+1 end
                local hit=event == boundary or (boundary == 'poll-sleep' and event == 'sleep' and w.maskCreates > 0)
                    or (boundary == 'callback-get' and event == 'settings' and reads == 2)
                if not hit or injected then return end
                injected=true; coroutine.yield('sdk-yield')
                if mode == 'cancel' then w.alive=false
                elseif mode == 'selection' then w.target,w.selected=w.other,{w.other}
                elseif mode == 'module' then w.module='library'
                elseif mode == 'rename' then w.target.data.copyName='ReadOnly archive'
                elseif mode == 'ownership' then w.executor.ownedCopies={}
                else w.time=w.time+31 end
            end
            local r=w:create()
            assert(injected and not r.ok and r.may_have_written, r.code)
            assert(r.code ~= 'mask_unsupported')
            assert(w.attaches == ((boundary == 'attach:after' or boundary == 'gate:after') and 1 or 0))
        end)
    end
end
for _, mode in ipairs({'repeat','skip'}) do
    test('SDK callback ' .. mode .. ' cannot duplicate attachment', function(w)
        w.repeatCallback=mode == 'repeat'; w.skipCallback=mode == 'skip'
        failed(w:create(),mode == 'repeat' and 'mask_ambiguous' or 'sdk_error',true)
        assert(w.attaches == (mode == 'repeat' and 1 or 0) and w.maskCreates == 1)
    end)
end
test('real SDK yields on reads, creation, gate and attachment stay in LrTasks.pcall', function(w)
    w.yieldEvents={settings=true,['raw:path']=true,['raw:lastEditTime']=true,
        ['module:get']=true,['mask:after']=true,['gate:before']=true,['attach:after']=true}
    success(w,(w:create())); assert(w.sdkDepth == 0)
end)
for _, mode in ipairs({'elapsed','clock-stalled','ttl'}) do
    test('bounded AI polling: ' .. mode, function(w)
        w.createImpl=function() end
        local polls=0
        w.hook=function(event)
            if event == 'sleep' and w.maskCreates > 0 then
                polls=polls+1
                if mode == 'clock-stalled' then w.time=w.createAt
                elseif mode == 'ttl' then w.time=w.time+31 end
            end
        end
        failed(w:create(),mode == 'ttl' and 'token_expired' or 'mask_geometry_pending',true)
        assert(polls <= 300 and w.maskCreates == 1 and w.attaches == 0)
    end)
end
test('geometry that arrives after slow SDK read exceeded 15s is not accepted', function(w)
    local injected=false
    w.hook=function(event,p)
        if event == 'settings' and w.maskCreates > 0 and not injected then
            injected=true; w.time=w.time+16
        end
    end
    failed(w:create(),'mask_geometry_pending',true); assert(injected and w.attaches == 0)
end)
for _, action in ipairs({'mask_create','mask_update'}) do
    test('same request never repeats either phase; changed params conflict: ' .. action, function(w)
        local s=w:owned()
        local m=action == 'mask_create' and {type='subject'} or {correction_id='old'}
        local j=w:maskJob(s,action,m)
        local r=w:run(w.executor,j); success(w,r,action == 'mask_update' and 'not_requested' or 'verified')
        local prepares,creates,attaches=w.prepares,w.maskCreates,w.attaches
        failed(w:run(w.executor,j),'duplicate_request',true)
        local changed=clone(j); changed.params.LocalExposure2012=.5
        failed(w:run(w.executor,changed),'invalid_job',true)
        assert(w.prepares == prepares and w.maskCreates == creates and w.attaches == attaches)
    end)
end
test('failed prepare consumes ID and token; refreshing token cannot replay same ID', function(w)
    local s=w:maskSnapshot().snapshot; local j=w:maskJob(s)
    w.ack={ok=false}; failed(w:run(w.executor,j),'backup_failed')
    failed(w:run(w.executor,j),'duplicate_request')
    w.ack=nil; local s2=w:maskSnapshot().snapshot
    j.expected_token=s2.expected_token
    failed(w:run(w.executor,j),'invalid_job'); assert(w.prepares == 1); untouched(w)
end)
test('same-value duplicate cannot reprepare; nested execute remains busy', function(w)
    local s=w:owned(); local j=w:maskJob(s,'mask_update',{correction_id='old'},{LocalExposure2012=.1})
    w.hook=function(event) if event == 'prepare' then failed(w.executor:execute(j),'busy') end end
    success(w,w:run(w.executor,j),'not_requested')
    failed(w:run(w.executor,j),'duplicate_request'); assert(w.prepares == 2 and w.attaches == 0)
end)
test('mask seen limit fails closed without changing legacy snapshot behavior', function(w)
    local s=w:maskSnapshot().snapshot
    w.executor.maskSeenCount=2048
    failed(w:run(w.executor,w:maskJob(s)),'replay_limit'); untouched(w)
    assert(w:run(w.executor,w:job()).ok)
end)
local function full(depth)
    local v='leaf'; for _=1,depth do v={Full=v} end; return v
end
for _, mode in ipairs({'full400k','escaped','depth','master-only'}) do
    test('full D5 envelope is budgeted before prepare: ' .. mode, function(w)
        if mode == 'full400k' then w.source.settings.Full=string.rep('x',400000)
        elseif mode == 'escaped' then w.source.settings.Full=string.rep('\0',70000)
        elseif mode == 'depth' then w.source.settings.Full=full(36)
        else w:owned(); w.source.settings.Full=string.rep('x',600000) end
        local prepares,copies=w.prepares,w.copies
        failed(w:create(),'result_invalid')
        assert(w.prepares == prepares and w.copies == copies and w.maskCreates == 0 and w.attaches == 0)
    end)
end
for _, phase in ipairs({'mask:after','attach:after'}) do
    test('SDK oversize at ' .. phase .. ' returns small ackable error', function(w)
        w.hook=function(event)
            if event == phase then w.target.settings[GROUPS][2].CorrectionMasks[1].Huge=string.rep('x',1100000) end
        end
        local r=w:create(); failed(r,'result_invalid',true)
        assert(#Json.encode(r) < 8192 and r.snapshot == nil and w.executor.latest == nil)
        assert(w.maskCreates == 1 and w.attaches == (phase == 'attach:after' and 1 or 0))
    end)
end
test('wire-depth boundary still preserves complete settings and master evidence', function(w)
    w.source.settings.Full=full(35)
    success(w,(w:create()))
end)

-- A separate isolated polling environment loads the REAL bridge and executor.
-- Existing test_bridge.lua is deliberately untouched; no runtime mock patches leak.
local function polling(w)
    local env=setmetatable({}, {__index=_G}); env._G=env
    env.pcall=function(fn, ...)
        assert(fn == env.import, 'plain pcall is reserved for non-yielding namespace imports')
        return nativePcall(fn, ...)
    end
    env._PLUGIN={path='/fixture-only'}
    local logs={}
    env.io={open=function()
        assert(w.sdkDepth > 0, 'logging must be inside LrTasks.pcall when SDK is available')
        return {write=function(_,line) logs[#logs+1]=line end,close=function() end}
    end}
    env.require=require
    env.import=_G.import
    local chunk=assert(loadfile(root .. 'plugins/LRDevelopAgent.lrplugin/Bridge.lua')); setfenv(chunk,env)
    local bridge=chunk()
    local tasks,queued,results,bodies={}, {}, {}, {}
    w.pollReady, w.pollJobs = {}, {}
    w.pollEpoch = 'poll-epoch'
    w.pollQueued,w.pollResults,w.pollBodies,w.pollLogs=queued,results,bodies,logs
    local polls,prepares,posts=0,0,0
    local attempts={}
    w.sdk.LrTasks.startAsyncTaskWithoutErrorHandler=function(fn) tasks[#tasks+1]=coroutine.create(fn) end
    w.sdk.LrFunctionContext={callWithContext=function(_,fn) fn({}) end}
    w.sdk.LrPrefs={prefsForPlugin=function() return {} end}
    w.sdk.LrHttp={post=function(url,body)
        assert(w.sdkDepth > 0 and coroutine.running())
        local payload=Json.decode(body)
        local route=url:match('/bridge/(%a+)$')
        if route == 'poll' then
            polls=polls+1
            w.pollReady[#w.pollReady+1] = payload.ready
            local job=payload.ready and table.remove(queued,1) or false
            if type(job) == 'function' then job=job() end
            if job then
                job.instance_id=payload.instance_id; job.server_epoch=w.pollEpoch
                w.pollJobs[job.request_id]=clone(job)
            end
            return Json.encode({protocol=1,server_epoch=w.pollEpoch,job=job or false}),{status=200}
        elseif route == 'prepare' then
            prepares=prepares+1; w.prepares=w.prepares+1
            w.preparedBefore=payload.before
            return Json.encode({ok=true,backup_path='/fixture-backup/before.json'}),{status=200}
        end
        assert(route == 'result'); posts=posts+1; bodies[#bodies+1]=body
        if not results[payload.request_id] then
            results[payload.request_id]=payload.result; results[#results+1]=payload.result
        end
        attempts[payload.request_id]=(attempts[payload.request_id] or 0)+1
        if w.rejectResults and w.rejectResults > 0 then
            w.rejectResults=w.rejectResults-1; return nil,{}
        end
        if (w.loseAcks and posts <= w.loseAcks)
            or (w.loseWriteAcks and payload.request_id ~= 'snapshot' and attempts[payload.request_id] <= 2) then return nil,{} end
        return Json.encode({ok=true}),{status=200}
    end}
    function w:pollStart() assert(bridge.start()) end
    function w:pollSteps(n)
        for _=1,n do
            local co=tasks[#tasks]; assert(co and coroutine.status(co) ~= 'dead','poll loop died')
            local ok,err=coroutine.resume(co); assert(ok,tostring(err))
        end
    end
    function w:pollStop()
        bridge.stop()
        local ok,err=coroutine.resume(tasks[#tasks]); assert(ok,tostring(err))
        assert(coroutine.status(tasks[#tasks]) == 'dead')
        return polls,prepares,posts
    end
    function w:pollWrite(action,mask,params,id)
        local s=results.snapshot.snapshot
        local j=self:maskJob(s,action,mask,params)
        j.request_id=id or 'native-write'
        return j
    end
    queued[#queued+1]=function() local j=w:job('mask_snapshot'); j.request_id='snapshot'; return j end
end
for _, action in ipairs({'mask_create','mask_update'}) do
    test('real polling accepts ' .. action .. ' and retries only result bytes', function(w)
        polling(w); w.loseAcks=2
        w.pollQueued[#w.pollQueued+1]=function() return w:pollWrite('mask_create',{type='subject'},nil,'create') end
        if action == 'mask_update' then
            w.pollQueued[#w.pollQueued+1]=function()
                local r=w.pollResults.create
                local j=w:maskJob(r.snapshot,'mask_update',{correction_id=r.mask.correction_id},{LocalTexture=.2})
                j.request_id='update'; return j
            end
        end
        w:pollStart(); w:pollSteps(120)
        assert(w.pollResults.create.ok,w.pollResults.create.code)
        if action == 'mask_update' then assert(w.pollResults.update.ok,w.pollResults.update.code) end
        assert(w.pollBodies[1] == w.pollBodies[2] and w.pollBodies[2] == w.pollBodies[3])
        local creates,attaches=w.maskCreates,w.attaches
        w.pollQueued[#w.pollQueued+1]=function() return w:pollWrite('mask_create',{type='sky'},nil,'create') end
        w:pollSteps(20)
        assert(w.maskCreates == creates and w.attaches == attaches)
        assert(table.concat(w.pollLogs):find('invalid_job',1,true))
        local conflict=Json.decode(w.pollBodies[#w.pollBodies]).result
        failed(conflict,'invalid_job',true)
        assert(w.pollReady[#w.pollReady] == false)
        local _,prepares=w:pollStop(); assert(prepares == (action == 'mask_create' and 1 or 2))
    end)
end
for _, key in ipairs(keys) do
    for _, action in ipairs({'mask_create', 'mask_update'}) do
        test('polling Local whitelist accepts ' .. key .. ' / ' .. action, function(w)
            local master = clone(w.source.settings)
            polling(w)
            w.pollQueued[#w.pollQueued+1] = function()
                return w:pollWrite('mask_create', {type='subject'}, {[key]=nativeTargets.mask_create}, 'create')
            end
            if action == 'mask_update' then
                w.pollQueued[#w.pollQueued+1] = function()
                    local created = w.pollResults.create
                    assert(created.ok, created.code)
                    local job = w:maskJob(created.snapshot, 'mask_update',
                        {correction_id=created.mask.correction_id}, {[key]=nativeTargets.mask_update})
                    job.request_id = 'update'; return job
                end
            end
            w:pollStart(); w:pollSteps(120); w:pollStop()
            local created = w.pollResults.create
            success(w, created)
            assert(created.snapshot.settings[GROUPS][2][key] == nativeTargets.mask_create)
            local r = action == 'mask_create' and created or w.pollResults.update
            success(w, r, action == 'mask_create' and 'verified' or 'not_requested')
            local expected = clone(master)
            expected[GROUPS][2] = group('new-1')
            expected[GROUPS][2][key] = nativeTargets[action]
            assert(eq(r.snapshot.settings, expected) and eq(w.lastCopy.settings, expected))
            assert(eq(w.source.settings, master) and eq(r.snapshot.params, w.pollResults.snapshot.snapshot.params))
            assert(r.snapshot.photo_id == created.snapshot.photo_id and r.mask.correction_id == created.mask.correction_id)
            assert(w.maskCreates == 1 and w.copies == 1 and #w.sets == 0)
            assert(w.attaches == (action == 'mask_create' and 1 or 2))
        end)
    end
end
for kind,expected in pairs(kinds) do
    test('polling type whitelist accepts ' .. kind, function(w)
        polling(w)
        w.pollQueued[#w.pollQueued+1]=function() return w:pollWrite('mask_create',{type=kind}) end
        w:pollStart(); w:pollSteps(380); w:pollStop()
        local r=w.pollResults['native-write']; assert(r)
        if expected[1] == 'aiSelection' then assert(r.ok,r.code)
        else failed(r,'mask_geometry_pending',true) end
        assert(w.maskCreates == 1)
    end)
end
local badPolls={
    function(j) j.params={} end,
    function(j) j.params={LocalExposure2012=true} end,
    function(j) j.params={LocalExposure2012='1'} end,
    function(j) j.params={LocalExposure2012=Json.null} end,
    function(j) j.params={Exposure2012=1} end,
    function(j) j.params={LocalExposure=1} end,
    function(j) j.params={LocalBogus=1} end,
    function(j) j.params=Json.array() end,
    function(j) j.params=nil end,
    function(j) j.mask.type='aiSelection' end,
    function(j) j.mask.type='unknown' end,
    function(j) j.mask.geometry={x=.5} end,
    function(j) j.mask.name='' end,
    function(j) j.mask.name='a\n' end,
    function(j) j.mask.name=string.rep('中',43) end,
    function(j) j.target={photo_id='10'} end,
    function(j) j.workflow={} end,
    function(j) j.expected_token=nil end,
    function(j) j.action='mask_update'; j.mask={type='subject'} end,
    function(j) j.action='mask_update'; j.mask={correction_id='old',type='subject'} end,
    function(j) j.action='mask_snapshot' end,
}
for i,mutate in ipairs(badPolls) do
    test('polling rejects malformed mask job ' .. i, function(w)
        polling(w)
        w.pollQueued[#w.pollQueued+1]=function()
            local j=w:pollWrite('mask_create',{type='subject'}); mutate(j); return j
        end
        w:pollStart(); w:pollSteps(12); w:pollStop()
        assert(#w.pollResults == 1 and w.prepares == 0 and w.maskCreates == 0 and w.attaches == 0)
        assert(table.concat(w.pollLogs):find('transport_failed',1,true))
    end)
end
for _, code in ipairs({'mask_unsupported','mask_geometry_pending','mask_ambiguous','mask_not_found','mask_readback_mismatch'}) do
    test('polling preserves new error code ' .. code, function(w)
        polling(w)
        w.pollQueued[#w.pollQueued+1]=function()
            local j=w:pollWrite('mask_create',{type='subject'})
            if code == 'mask_unsupported' then w.sdk.LrDevelopController.createNewMask=nil
            elseif code == 'mask_geometry_pending' then w.createImpl=function() end
            elseif code == 'mask_ambiguous' then
                w.createImpl=function() table.insert(w.target.settings[GROUPS],group('x')); table.insert(w.target.settings[GROUPS],group('y')) end
            elseif code == 'mask_readback_mismatch' then
                w.hook=function(event) if event == 'attach:after' then w.target.settings[GROUPS][2].LocalExposure2012=0 end end
            else
                -- Acquire real owned copy first, then update a missing identity.
                j.request_id='create-first'
                w.pollQueued[#w.pollQueued+1]=function()
                    local r=w.pollResults['create-first']
                    local nextJob=w:maskJob(r.snapshot,'mask_update',{correction_id='missing'})
                    nextJob.request_id='native-write'; return nextJob
                end
            end
            return j
        end
        w:pollStart(); w:pollSteps(380); w:pollStop()
        assert(w.pollResults['native-write'].code == code)
        assert(table.concat(w.pollLogs):find(' '..code..'\n',1,true))
    end)
end
test('namespace returning nil explicitly reports absent API rather than guessing from version', function(w)
    local original=import
    _G.import=function(name) if name == 'LrDevelopController' then return nil end; return original(name) end
    local r=w:maskSnapshot()
    assert(r.capabilities.api_present == false and r.capabilities.types.subject.status == 'unsupported')
end)
for _, mode in ipairs({'settings','module'}) do
    test('last callback guard cannot silently overwrite a yielded change: ' .. mode, function(w)
        local reads,injected=0,false
        w.hook=function(event)
            if event == 'settings' and w.maskGate then reads=reads+1 end
            if w.maskGate and reads == 2 and event == 'raw:isVirtualCopy' and not injected then
                coroutine.yield('sdk-yield'); injected=true
                if mode == 'settings' then w.target.settings[GROUPS][1].Unknown.keep[2]='foreign edit'
                else w.module='library' end
            end
        end
        local r=w:create()
        assert(injected and not r.ok and w.attaches == 0 and r.may_have_written)
    end)
end
test('callback ignores only legitimate LR bookkeeping changes', function(w)
    w.hook=function(event)
        if event == 'gate:before' then w.target.settings.HasSettings=true; w.target.settings.UUID='new UUID' end
    end
    success(w,(w:create()))
end)
test('update uses existing groups without inventing missing Local values', function(w)
    local s=w:owned()
    local r=w:run(w.executor,w:maskJob(s,'mask_update',{correction_id='old'},{LocalTexture=.125}))
    success(w,r,'not_requested')
    local params=Native.summary(r.snapshot.settings)[1].params
    assert(params.LocalTexture == .125 and params.LocalExposure2012 == .1 and params.LocalDehaze == nil)
end)
test('empty group collection can receive one verified AI mask', function(w)
    w.source.settings[GROUPS]=nil
    w.createImpl=function() w.target.settings[GROUPS]={group('first')} end
    local r=w:create(); success(w,r)
    assert(r.mask.correction_id == 'first' and #r.snapshot.settings[GROUPS] == 1)
end)
for _, action in ipairs({'mask_create','mask_update'}) do
    test('write-result ACK loss cannot repeat create or attach: ' .. action, function(w)
        polling(w); w.loseWriteAcks=true
        w.pollQueued[#w.pollQueued+1]=function() return w:pollWrite('mask_create',{type='subject'},nil,'create') end
        if action == 'mask_update' then
            w.pollQueued[#w.pollQueued+1]=function()
                local r=w.pollResults.create
                local j=w:maskJob(r.snapshot,'mask_update',{correction_id=r.mask.correction_id},{LocalTexture=.25})
                j.request_id='update'; return j
            end
        end
        w:pollStart(); w:pollSteps(120); w:pollStop()
        local bodies,attempts={},{}
        for _,body in ipairs(w.pollBodies) do
            local id=Json.decode(body).request_id
            if bodies[id] then assert(bodies[id] == body) end
            bodies[id]=body; attempts[id]=(attempts[id] or 0)+1
        end
        assert(w.maskCreates == 1 and w.attaches == (action == 'mask_create' and 1 or 2))
        assert(attempts.create == 3 and (action ~= 'mask_update' or attempts.update == 3))
    end)
end
test('final target double read follows master evidence and detects edits during it', function(w)
    local injected=false
    w.hook=function(event,p)
        if event == 'settings' and p == w.source and w.attaches > 0 and not injected then
            injected=true; w.target.settings[GROUPS][2].LocalExposure2012=.75
        end
    end
    failed(w:create(),'mask_readback_mismatch',true); assert(injected and w.attaches == 1)
end)
test('a D5 owned work copy is reusable without recreating identity', function(w)
    local s=w:snapshot(w.executor)
    local j=w:applyJob(s,{}); j.action='work_apply'
    j.workflow={mode='work',session_id='session',candidate_id='candidate',version=1}
    local first=w:run(w.executor,j); assert(first.ok,first.code)
    local r=w:run(w.executor,w:maskJob(first.snapshot))
    success(w,r); assert(w.copies == 1 and r.snapshot.photo_id == first.snapshot.photo_id)
end)
for _, extra in ipairs({'params','mask','target','expected_token','workflow'}) do
    test('executor readonly snapshot is path-only: ' .. extra, function(w)
        local j=w:job('mask_snapshot'); j[extra]={}
        failed(w:run(w.executor,j),'invalid_job'); untouched(w)
    end)
end
test('snapshot refresh invalidates old token and request path never switches photos', function(w)
    local s=w:maskSnapshot().snapshot
    local j=w:job('mask_snapshot'); j.path=w.other.data.path
    failed(w:run(w.executor,j),'target_mismatch')
    failed(w:run(w.executor,w:maskJob(s)),'stale_token'); untouched(w)
end)
-- Review counterexamples target named frames rather than guessing global getter
-- counts (unrelated preflight/master reads must not make a test pass vacuously).
local function frame(name)
    for level=2,40 do
        local info=debug.getinfo(level,'n')
        if not info then return end
        if info.name == name then return level end
    end
end
for _, mode in ipairs({'master','readonly','ttl','module','cancel'}) do
    test('review R1 final precreate getter yield blocks ' .. mode, function(w)
        local before=w:owned()
        local original=w.target.getDevelopSettings
        local reads,injected=0,false
        w.target.getDevelopSettings=function(p)
            local value=original(p)
            if frame('apply') and w.maskCreates == 0 then
                reads=reads+1
                if reads == 2 then
                    injected=true; coroutine.yield('sdk-yield')
                    if mode == 'master' then w.target,w.selected=w.source,{w.source}
                    elseif mode == 'readonly' then p.data.copyName='ReadOnly'
                    elseif mode == 'ttl' then w.time=w.time+31
                    elseif mode == 'module' then w.module='library'
                    else w.alive=false end
                end
            end
            return value
        end
        local r=w:run(w.executor,w:maskJob(before))
        assert(injected and not r.ok and w.maskCreates == 0 and w.attaches == 0,r.code)
        assert(not r.may_have_written and #w.sets == 0 and w.source.settings[GROUPS][1].LocalExposure2012 == .1)
    end)
end
for _, mode in ipairs({'readonly','ttl','master','module','cancel'}) do
    test('review R1 final attachment getter yield blocks ' .. mode, function(w)
        local before=w:owned()
        local original=w.target.getDevelopSettings
        local reads,injected=0,false
        w.target.getDevelopSettings=function(p)
            local value=original(p)
            if w.maskGate then
                reads=reads+1
                if reads == 3 then
                    injected=true; coroutine.yield('sdk-yield')
                    if mode == 'readonly' then p.data.copyName='ReadOnly'
                    elseif mode == 'ttl' then w.time=w.time+31
                    elseif mode == 'master' then w.target,w.selected=w.source,{w.source}
                    elseif mode == 'module' then w.module='library'
                    else w.alive=false end
                end
            end
            return value
        end
        local j=w:maskJob(before,'mask_update',{correction_id='old'})
        local r=w:run(w.executor,j)
        assert(injected and not r.ok and not r.may_have_written and w.attaches == 0,r.code)
        assert(w.source.settings[GROUPS][1].LocalExposure2012 == .1)
    end)
end
for _, stage in ipairs({'post-read-guard','finalize-first-guard','finalize-closing-guard','issuance-clock'}) do
    for _, mode in ipairs({'settings','revision'}) do
        test('review R2 stale evidence at ' .. stage .. ' / ' .. mode, function(w)
            local injected,reads=false,0
            local originalClock=w.sdk.LrDate.currentTime
            w.sdk.LrDate.currentTime=function()
                local value=originalClock()
                if stage == 'issuance-clock' and w.attaches > 0 and frame('maskFinalize') and not frame('maskGuard') and not injected then
                    injected=true; coroutine.yield('sdk-yield')
                    if mode == 'settings' then w.target.settings[GROUPS][2].LocalTexture=.875
                    else w.target.data.editCount=w.target.data.editCount+1 end
                end
                return value
            end
            w.hook=function(event,p)
                if event == 'settings' and w.attaches > 0 and p == w.target then reads=reads+1 end
                if injected or event ~= 'raw:isVirtualCopy' or w.attaches == 0 or p ~= w.target then return end
                local finalize=frame('maskFinalize')
                local hit=(stage == 'post-read-guard' and reads == 2 and not finalize)
                    or (stage == 'finalize-first-guard' and finalize and reads == 2)
                    or (stage == 'finalize-closing-guard' and finalize and reads == 3)
                if not hit then return end
                injected=true; coroutine.yield('sdk-yield')
                if mode == 'settings' then p.settings[GROUPS][2].LocalTexture=.875
                else p.data.editCount=p.data.editCount+1 end
            end
            local r=w:create()
            assert(injected and not r.ok and r.may_have_written and w.executor.latest == nil,r.code)
            assert(r.code == 'snapshot_unstable' or r.code == 'mask_readback_mismatch',r.code)
        end)
    end
end
for _, mode in ipairs({'settings','revision','ttl','cancel'}) do
    test('review R2 issuance clock yields ' .. mode .. ' before closing samples', function(w)
        local original=w.sdk.LrDate.currentTime
        local injected=false
        w.sdk.LrDate.currentTime=function()
            local result=original()
            if frame('maskFinalize') and w.attaches > 0 and not frame('maskGuard') and not injected then
                injected=true; coroutine.yield('sdk-yield')
                if mode == 'settings' then w.target.settings[GROUPS][2].LocalExposure2012=.75
                elseif mode == 'revision' then w.target.data.editCount=w.target.data.editCount+1
                elseif mode == 'ttl' then w.time=w.time+31
                else w.alive=false end
            end
            return result -- Deliberately stale clock value; later guard must refresh it.
        end
        local r=w:create()
        assert(injected and not r.ok and w.executor.latest == nil and w.attaches == 1,r.code)
    end)
end
test('review R2 finalization has an explicit final SDK read and no yielding issue tail', function(w)
    local saw=false
    local original=w.sdk.LrDate.currentTime
    local finalClock=false
    w.sdk.LrDate.currentTime=function()
        if frame('maskFinalize') and not frame('maskGuard') and w.attaches > 0 then finalClock=true end
        return original()
    end
    w.hook=function(event,p)
        if frame('maskFinalize') and finalClock and event == 'settings' and p == w.target then saw=true end
    end
    local r=w:create(); success(w,r)
    assert(saw and w.events[#w.events] == 'settings','SDK activity followed the final settings witness')
end)
for _, mode in ipairs({'settings','revision'}) do
    test('review R2 readonly snapshot closes token issuance too: ' .. mode, function(w)
        local injected=false
        w.hook=function(event,p)
            if frame('maskFinalize') and event == 'raw:isVirtualCopy' and not injected then
                injected=true; coroutine.yield('sdk-yield')
                if mode == 'settings' then p.settings[GROUPS][1].LocalExposure2012=.9
                else p.data.editCount=p.data.editCount+1 end
            end
        end
        local r=w:run(w.executor,w:job('mask_snapshot'))
        failed(r,'snapshot_unstable'); assert(injected and w.executor.latest == nil)
    end)
end
for _, updates in ipairs({1,3}) do
    test('review R3 inference revision races retry only bounded sampling: ' .. updates, function(w)
        local changed=0
        w.hook=function(event,p)
            if event == 'settings' and frame('maskPollSample') and changed < updates then
                changed=changed+1; coroutine.yield('sdk-yield')
                p.data.editCount=p.data.editCount+1
                p.settings[GROUPS][2].CorrectionMasks[1].MaskDigest='inference-'..changed
            end
        end
        local r=w:create(); success(w,r)
        assert(changed == updates and w.maskCreates == 1 and w.attaches == 1 and w.time < 15)
    end)
end
for _, drift in ipairs({'old-group','global','selection','cancel','sdk-error','ambiguous'}) do
    test('review R3 revision race must not hide ' .. drift, function(w)
        local injected=false
        w.hook=function(event,p)
            if event ~= 'settings' or not frame('maskPollSample') or injected then return end
            injected=true; coroutine.yield('sdk-yield'); p.data.editCount=p.data.editCount+1
            if drift == 'old-group' then p.settings[GROUPS][1].LocalExposure2012=5
            elseif drift == 'global' then p.settings.Exposure2012=5
            elseif drift == 'selection' then w.target,w.selected=w.source,{w.source}
            elseif drift == 'cancel' then w.alive=false
            elseif drift == 'sdk-error' then error('private SDK exception')
            else table.insert(p.settings[GROUPS],group('unexpected')) end
        end
        local r=w:create()
        assert(injected and not r.ok and r.code ~= 'mask_geometry_pending' and w.attaches == 0,r.code)
    end)
end
test('review R3 revision-only inference activity times out without recreating', function(w)
    w.hook=function(event,p)
        if event == 'settings' and frame('maskPollSample') then p.data.editCount=p.data.editCount+1 end
    end
    failed(w:create(),'mask_geometry_pending',true)
    assert(w.maskCreates == 1 and w.attaches == 0 and w.time < 16)
end)
for _, delay in ipairs({16,31}) do
    test('review R4 precreate reads use token TTL, not creation budget: ' .. delay, function(w)
        local before=w:owned()
        local original=w.target.getDevelopSettings
        local reads,injected=0,false
        w.target.getDevelopSettings=function(p)
            local value=original(p)
            if frame('apply') and w.maskCreates == 0 then
                reads=reads+1
                if reads == 2 then injected=true; coroutine.yield('sdk-yield'); w.time=w.time+delay end
            end
            return value
        end
        local r=w:run(w.executor,w:maskJob(before))
        assert(injected)
        if delay == 16 then success(w,r); assert(w.createAt >= 16)
        else failed(r,'token_expired'); assert(w.maskCreates == 0 and w.attaches == 0) end
    end)
end
for _, phase in ipairs({'polling','gate-wait','final-attachment-guard'}) do
    test('review R4 a guard yielding 16s cannot reuse a stale age: ' .. phase, function(w)
        local injected,reads=false,0
        w.hook=function(event,p)
            if event == 'settings' and w.maskGate then reads=reads+1 end
            if injected or w.maskCreates == 0 then return end
            local hit=(phase == 'polling' and event == 'raw:isVirtualCopy' and not w.maskGate)
                or (phase == 'gate-wait' and event == 'gate:before')
                or (phase == 'final-attachment-guard' and event == 'raw:isVirtualCopy' and w.maskGate and reads == 3)
            if hit then injected=true; coroutine.yield('sdk-yield'); w.time=w.time+16 end
        end
        failed(w:create(),'mask_geometry_pending',true)
        assert(injected and w.attaches == 0 and w.maskCreates == 1)
    end)
end
for _, duplicate in ipairs({'identical','params','cross-action','epoch'}) do
    test('review R5 claimed mask duplicate terminates slot and halts without replay: ' .. duplicate, function(w)
        polling(w)
        w.pollQueued[#w.pollQueued+1]=function() return w:pollWrite('mask_create',{type='subject'},nil,'create') end
        w:pollStart(); w:pollSteps(90)
        assert(w.pollResults.create.ok)
        local original=clone(w.pollJobs.create)
        local originalBody=w.pollBodies[#w.pollBodies]
        if duplicate == 'params' then original.params.LocalTexture=.9
        elseif duplicate == 'cross-action' then original.action='mask_snapshot'; original.params=nil; original.mask=nil; original.expected_token=nil
        elseif duplicate == 'epoch' then w.pollEpoch='epoch-changed' end
        w.pollQueued[#w.pollQueued+1]=original
        w.pollQueued[#w.pollQueued+1]=function() return w:pollWrite('mask_create',{type='sky'},nil,'must-not-run') end
        local prepares,creates,attaches=w.prepares,w.maskCreates,w.attaches
        w:pollSteps(20)
        local r=Json.decode(w.pollBodies[#w.pollBodies]).result
        if duplicate == 'identical' then
            assert(r.ok and w.pollBodies[#w.pollBodies] == originalBody)
        else failed(r,'invalid_job',true) end
        assert(w.prepares == prepares and w.maskCreates == creates and w.attaches == attaches)
        assert(w.pollReady[#w.pollReady] == false and #w.pollQueued == 1)
        w:pollStop()
    end)
end
for _, cached in ipairs({false,true}) do
    test('review R5 duplicate response lost ACK retries exact bytes: cache=' .. tostring(cached), function(w)
        polling(w)
        w.pollQueued[#w.pollQueued+1]=function() return w:pollWrite('mask_create',{type='subject'},nil,'create') end
        w:pollStart(); w:pollSteps(90)
        local duplicate=clone(w.pollJobs.create)
        if not cached then duplicate.params.LocalTexture=.9 end
        local previous=#w.pollBodies
        w.rejectResults=2; w.pollQueued[#w.pollQueued+1]=duplicate
        w:pollSteps(30)
        assert(#w.pollBodies == previous+3)
        assert(w.pollBodies[previous+1] == w.pollBodies[previous+2] and w.pollBodies[previous+2] == w.pollBodies[previous+3])
        assert(w.maskCreates == 1 and w.attaches == 1 and w.prepares == 1)
        assert(w.pollReady[#w.pollReady] == false)
        w:pollStop()
    end)
end
test('review R5 evicted latest-result cache still returns terminal duplicate without SDK replay', function(w)
    polling(w)
    w.pollQueued[#w.pollQueued+1]=function() return w:pollWrite('mask_create',{type='subject'},nil,'create') end
    w:pollStart(); w:pollSteps(90)
    local duplicate=clone(w.pollJobs.create)
    w.pollQueued[#w.pollQueued+1]=function()
        local j=w:job('mask_snapshot'); j.request_id='later-snapshot'; return j
    end
    w:pollSteps(30)
    w.pollQueued[#w.pollQueued+1]=duplicate
    w:pollSteps(20)
    failed(Json.decode(w.pollBodies[#w.pollBodies]).result,'duplicate_request',true)
    assert(w.maskCreates == 1 and w.attaches == 1 and w.pollReady[#w.pollReady] == false)
    w:pollStop()
end)
test('review R5 executor mask-only dedupe does not claim cross-action idempotency', function(w)
    local first,j=w:create(); success(w,first)
    local legacy=w:applyJob(first.snapshot,{Exposure2012=1})
    legacy.request_id=j.request_id -- D3 historically permits this; server owns unified IDs.
    local r=w:run(w.executor,legacy)
    assert(r.ok and r.snapshot.params.Exposure2012 == 1)
    assert(w.maskCreates == 1 and w.attaches == 1)
end)
test('review R3 forbidden global edit is validated even when trailing revision throws', function(w)
    local changed=false
    w.hook=function(event,p)
        if not frame('maskPollSample') then return end
        if event == 'settings' and not changed then
            changed=true; p.settings.Exposure2012=8; p.data.editCount=p.data.editCount+1
        elseif changed and event == 'raw:editCount' then error('optional revision error') end
    end
    failed(w:create(),'mask_readback_mismatch',true); assert(changed and w.attaches == 0)
end)
test('C projection is detached, ordered and whitelisted without copying private bytes', function(w)
    local g = group('old')
    g.CorrectionMasks[1].WholeImageArea = {0, .25, 1, 1}
    g.CorrectionMasks[1].MaskSubType = 2
    g.CorrectionMasks[1].Segmentation = string.rep('PRIVATE', 100000)
    g.CorrectionMasks[2] = {MaskID='second', MaskActive=false}
    local settings = {[GROUPS]={g}}
    local before = clone(settings)
    local row = Native.summary(settings)[1]
    assert(row.components_status == 'ok' and #row.components == 2)
    assert(eq(row.components[1], {what='Mask/Image', mask_id='component-old', mask_digest='digest-old',
        whole_image_area={0, .25, 1, 1}, mask_subtype=2, active=true, error_reason=0}))
    assert(eq(row.components[2], {mask_id='second', active=false}))
    assert(not Json.encode(row):find('PRIVATE') and not Json.encode(row):find('UnknownMask'))
    row.components[1].whole_image_area[2] = 9
    assert(eq(settings, before))
end)
for _, field in ipairs({'What','MaskID','MaskDigest','WholeImageArea','MaskSubType','MaskActive','ErrorReason'}) do
    for _, value in ipairs({Json.null, 0/0, math.huge, -math.huge, {}, '\255', 'bad\n'}) do
        test('C invalid component field rejects entire projection ' .. field .. ':' .. tostring(count + 1), function(w)
            local g = group('old'); g.CorrectionMasks[2] = clone(g.CorrectionMasks[1])
            g.CorrectionMasks[2][field] = value
            local row = Native.summary({[GROUPS]={g}})[1]
            assert(row.components_status == 'invalid' and #row.components == 0)
            assert(row.params.LocalExposure2012 == .1 and row.correction_id == 'old')
        end)
    end
end
local numericEvidenceCases = {
    {status='ok', tokens={'0', '-0.0', '0.1', '-0.25', '5e-324', '-5e-324',
        '9007199254740990', '-9007199254740990', '9007199254740991', '-9007199254740991',
        '9007199254740991.0', '-9007199254740991.0'}},
    {status='invalid', tokens={'9007199254740992', '-9007199254740992',
        '9007199254740993', '-9007199254740993', '9007199254740992.0', '-9007199254740992.0',
        '1e100', '-1e100', '1e300', '-1e308', '1.7976931348623157e308', '-1.7976931348623157e308'}},
}
for _, spec in ipairs({{'ErrorReason', 'error_reason'}, {'MaskSubType', 'mask_subtype'},
        {'WholeImageArea', 'whole_image_area'}}) do
    for _, case in ipairs(numericEvidenceCases) do
        for _, token in ipairs(case.tokens) do
            test('C numeric evidence below budget ' .. spec[1] .. ':' .. token, function(w)
                -- Parse the original token, including integers already rounded by Lua.
                local number = Json.decode(token)
                local value = spec[1] == 'WholeImageArea' and Json.array({number}) or number
                local settings = {[GROUPS]={{CorrectionSyncID='numeric',
                    CorrectionMasks={{MaskID='valid-first'}, {[spec[1]]=value}}}}}
                local before = clone(settings)
                local proposed = Json.array({{mask_id='valid-first'}, {[spec[2]]=value}})
                -- Two tiny components with one number fit count and 32768 cost budgets.
                assert(#Json.encode(proposed) < 1024)
                local row = Native.summary(settings)[1]
                assert(row.components_status == case.status)
                assert(eq(row.components, case.status == 'ok' and proposed or Json.array()))
                assert(eq(settings, before) and row.geometry_ready == false)
                -- Evidence restrictions must not change any native Local parameter domain.
                local params = {}; for _, key in ipairs(keys) do params[key] = number end
                assert(Native.validateParams(params))
            end)
        end
    end
end

test('C projection distinguishes missing, empty, malformed and resource-limited components', function(w)
    local g = group('old')
    g.CorrectionMasks = nil
    assert(Native.summary({[GROUPS]={g}})[1].components_status == 'absent')
    g.CorrectionMasks = {}
    assert(Native.summary({[GROUPS]={g}})[1].components_status == 'ok')
    g.CorrectionMasks = {[2]={MaskID='sparse'}}
    assert(Native.summary({[GROUPS]={g}})[1].components_status == 'invalid')
    g.CorrectionMasks = {{1}}
    assert(Native.summary({[GROUPS]={g}})[1].components_status == 'invalid')
    g.CorrectionMasks = {}
    for i=1,32 do g.CorrectionMasks[i]={} end
    assert(#Native.summary({[GROUPS]={g}})[1].components == 32)
    g.CorrectionMasks[33] = {}
    local row = Native.summary({[GROUPS]={g}})[1]
    assert(row.components_status == 'limited' and #row.components == 0)
end)
print(string.format('NativeMasks: %d tests passed',count))
