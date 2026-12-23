-- Pure Lua 5.1 contract tests; no Lightroom, network, XMP or third-party source.
local root = (arg[0]:match('^(.*[/\\])') or './') .. '../../'
if root:sub(1,1) ~= '/' then root = assert(os.getenv('PWD'), 'run with an absolute test path') .. '/' .. root end
package.path = root .. 'plugins/LRDevelopAgent.lrplugin/?.lua;' .. package.path
local nativePcall, nativeOpen = pcall, io.open
local function clone(value, seen)
    local Json = require 'Json'
    if type(value) ~= 'table' or value == Json.null then return value end
    seen = seen or {}
    if seen[value] then return seen[value] end
    local out = Json.isArray(value) and Json.array() or {}; seen[value] = out
    for k, v in pairs(value) do out[k] = clone(v, seen) end
    return out
end
local function eq(a, b)
    if type(a) ~= type(b) then return false end
    if type(a) ~= 'table' then return a == b end
    for k, v in pairs(a) do if not eq(v, b[k]) then return false end end
    for k in pairs(b) do if a[k] == nil then return false end end
    return true
end

-- Requiring the module must work without import or any SDK namespaces.
local originalImport = _G.import
_G.import = nil
local Bridge = require 'BridgeCommands'
_G.import = originalImport
assert(type(Bridge.new) == 'function')
local Params = require 'Params'
local function settings()
    local out = {WhiteBalance='As Shot', ProcessVersion='15.4', Nested={masks={{amount=7}}}}
    for _, def in ipairs(Params.list) do out[def.sdk] = 0 end
    out.Temperature, out.Tint, out.Sharpness = 5500, 10, 25
    return out
end
-- The default is a synthetic TIFF controller-flow fixture, NOT evidence of real
-- TIFF absolute-Kelvin support. RAW/WB contracts opt into explicit RAW metadata.
local function mock(kind)
    local previousPcall, previousImport = _G.pcall, _G.import
    local rawFixture = kind == 'raw'
    local format = rawFixture and 'RAW' or 'TIFF'
    local path = rawFixture and '/photos/a.nef' or '/photos/synthetic-controller.tif'
    local w = {time=0, alive=true, imports={}, events={}, logs={}, sets={}, copies=0,
        prepares=0, sleeps=0, module='library', serial=10, sdkDepth=0}
    function w:event(name, ...)
        self.events[#self.events + 1] = name
        if self.hook then self.hook(name, ...) end
        if self.yieldEvents and self.yieldEvents[name] then
            assert(self.sdkDepth > 0, 'yield outside SDK pcall')
            coroutine.yield('sdk-yield')
        end
    end
    function w:photo(id, path, virtual, name)
        local p = {catalog=self.catalog, localIdentifier=id, data={path=path or w.sourcePath,
            isVirtualCopy=virtual or false, copyName=name or '', fileFormat=format,
            uuid='uuid-' .. tostring(id), lastEditTime=1, editCount=1, virtualCopies={}},
            settings=settings()}
        function p:getRawMetadata(key)
            w:event('raw:' .. key, self)
            if w.unsupportedRevision and (key == 'lastEditTime' or key == 'editCount') then
                error('unsupported metadata: private secret')
            end
            return self.data[key]
        end
        function p:getFormattedMetadata(key) w:event('formatted:' .. key, self); return self.data[key] end
        function p:getDevelopSettings()
            w:event('settings', self)
            return w.sharedSettings and self.settings or clone(self.settings)
        end
        function p:setRawMetadata(key, value)
            assert(w.sealing and self.data.isVirtualCopy, 'metadata writes require a virtual copy and gate')
            w.sets[#w.sets + 1] = {key=key, value=value, photo=self, operation='setRawMetadata'}
            w:event('metadata:before', self)
            if not w.ignoreName then self.data[key] = value end
            w:event('metadata:after', self)
        end
        return p
    end
    w.sourcePath = path
    w.source = w:photo(10)
    w.other = w:photo(11, rawFixture and '/photos/other.nef' or '/photos/other.tif')
    w.target, w.selected = w.source, {w.source}
    w.catalog = {path='/catalog/main.lrcat'}
    w.source.catalog, w.other.catalog = w.catalog, w.catalog
    w.active = w.catalog
    function w.catalog:getPath() w:event('catalogPath'); return self.path end
    function w.catalog:getTargetPhoto() w:event('target'); return w.target end
    function w.catalog:getTargetPhotos() w:event('targets'); return w.selected end
    function w.catalog:setSelectedPhotos(photo, extra)
        assert(type(extra) == 'table' and next(extra) == nil, 'second argument is ADDITIONAL photos')
        w:event('select:before', photo)
        if not w.filterHidesCopy or photo == w.source then w.target, w.selected = photo, {photo} end
        w:event('select:after', photo)
    end
    function w.catalog:createVirtualCopies(name)
        assert(w.sdkDepth > 0 and coroutine.running(), 'creation must run inside an async SDK pcall')
        assert(w.target and #w.selected == 1 and w.selected[1] == w.target, 'no AutoSync selection')
        assert(name:match('^Palantir ') or name:match('^PLNT|'), 'named working copy')
        assert(w.prepares > 0, 'backup must precede copy creation')
        w:event('create:before')
        w.copies = w.copies + 1; w.serial = w.serial + 1
        local src = w.target
        local p = w:photo(w.serial + 100, src.data.path, true, name)
        p.settings = clone(src.settings)
        p.data.fileFormat = src.data.fileFormat
        p.data.masterPhoto = src.data.masterPhoto or src
        p.data.masterPhoto.data.virtualCopies[#p.data.masterPhoto.data.virtualCopies + 1] = p
        w.lastCopy = p
        if w.autoSelectCopy then w.target, w.selected = p, {p} end
        w:event('create:after', p)
        if w.copyResult then return w.copyResult(p) end
        return {p}
    end
    function w.catalog:withWriteAccessDo(label, callback)
        assert(label == 'Palantir seal version', 'creation must not be wrapped in a write gate')
        w.sealing = true
        callback()
        w.sealing = false
    end
    function w.catalog:findPhotoByPath() error('must not search other photos by path') end
    function w.catalog:setViewFilter() error('must not clear library filters') end
    w.sdk = {
        LrApplication={activeCatalog=function() w:event('activeCatalog'); return w.active end},
        LrDate={currentTime=function() w:event('clock'); return w.time end},
        LrFileUtils={exists=function(path)
            w:event('exists', path)
            if w.missingFile then return nil end
            return 'file'
        end},
        LrTasks={canYield=function() return coroutine.running() ~= nil end},
        LrApplicationView={getCurrentModuleName=function() w:event('module:get'); return w.module end,
            switchToModule=function(name)
                assert(name == 'develop'); w:event('module:switch')
                if not w.stuckModule then w.module = name end
            end},
        LrDevelopController={getValue=function(key)
            assert(w.module == 'develop', 'controller requires Develop')
            assert(key ~= 'Temp', 'SDK key must be Temperature, not NTBench alias')
            w:event('get:' .. key)
            if w.nilController == key then return nil end
            local value = w.target.settings[key]
            w:event('get:return:' .. key, value)
            return value
        end,
        setValue=function(key, value)
            assert(w.module == 'develop' and #w.selected == 1)
            assert(w.alive and w.target.data.isVirtualCopy, 'never write master/cancelled')
            assert(key ~= 'Temp' and (Params.modesByName[key] and Params.validateMode(key,value)
                or not Params.modesByName[key] and type(value)=='number'))
            w.sets[#w.sets + 1] = {key=key, value=value, photo=w.target}
            w:event('set:before', key)
            if w.failSet == #w.sets then error('private credential in SDK failure') end
            if w.ignoreSet ~= key then w.target.settings[key] = value end
            if (key == 'Temperature' or key == 'Tint' or Params.relativeWbByName[key]) and not w.ignoreCustom then
                w.target.settings.WhiteBalance = 'Custom'
            end
            w.target.data.editCount = w.target.data.editCount + 1
            w.target.data.lastEditTime = w.time
            w:event('set:after', key)
        end},
    }
    function w.sdk.LrTasks.pcall(fn, ...)
        w.sdkDepth = w.sdkDepth + 1
        local result = {nativePcall(fn, ...)} -- LuaJIT allows coroutine yields through this mock.
        w.sdkDepth = w.sdkDepth - 1
        return unpack(result)
    end
    function w.sdk.LrTasks.sleep(seconds)
        assert(w.sdkDepth > 0 and coroutine.running(), 'sleep requires yield-safe SDK boundary')
        w.time, w.sleeps = w.time + seconds, w.sleeps + 1
        w:event('sleep', seconds)
        coroutine.yield('sdk-yield')
    end
    _G.import = function(name)
        w.imports[#w.imports + 1] = name
        assert(w.sdk[name], 'missing namespace: private secret')
        return w.sdk[name]
    end
    -- Catch even LuaJIT-permitted ordinary pcall use around yielding SDK work.
    _G.pcall = function(fn, ...)
        assert(fn == _G.import, 'ordinary pcall is permitted only for non-yielding SDK import')
        return nativePcall(fn, ...)
    end
    local installedPcall, installedImport = _G.pcall, _G.import
    function w:restoreGlobals()
        assert(_G.pcall == installedPcall and _G.import == installedImport,
            'mock globals must be restored in LIFO order')
        _G.pcall, _G.import = previousPcall, previousImport
    end
    function w:new(instance)
        return Bridge.new({instanceId=instance or 'instance-A', alive=function() return self.alive end,
            prepare=function(job, before)
                self.prepares = self.prepares + 1
                self.preparedJob, self.preparedBefore = clone(job), clone(before)
                self:event('prepare', job, before)
                self.sdk.LrTasks.sleep(.01)
                if self.prepareError then error('raw secret from backup transport') end
                if self.ack ~= nil then return self.ack end
                return {ok=true, backup_path='/backups/' .. job.request_id .. '.json'}
            end,
            log=function(code)
                assert(type(code) == 'string' and code:match('^[a-z_]+$'), 'only fixed safe codes in logs')
                self.logs[#self.logs + 1] = code
                if self.logError then error('logging private secret') end
            end})
    end
    function w:run(executor, job)
        local co = coroutine.create(function() return executor:execute(job) end)
        while true do
            local ok, value = coroutine.resume(co)
            assert(ok, 'execute leaked an error: ' .. tostring(value))
            if coroutine.status(co) == 'dead' then
                assert(type(value) == 'table' and type(value.ok) == 'boolean', 'result object required')
                return value
            end
            assert(value == 'sdk-yield', 'unexpected coroutine yield')
        end
    end
    function w:job(action)
        return {protocol=1, server_epoch='epoch-A', instance_id='instance-A', request_id='request-1',
            action=action or 'snapshot', path=self.source.data.path}
    end
    function w:snapshot(executor)
        local job = self:job(); job.path = (self.target or self.selected[1]).data.path
        local result = self:run(executor, job)
        assert(result.ok, result.code)
        return result.snapshot
    end
    function w:applyJob(snapshot, values)
        local job = self:job('apply')
        job.path, job.expected_token = snapshot.path, snapshot.expected_token
        job.target = {catalog_id=snapshot.catalog_id, photo_id=snapshot.photo_id, path=snapshot.path}
        job.params = values or {Exposure2012=1}
        return job
    end
    -- Test setup for the existing owned branch, never an automatic product
    -- workaround for a blocked RAW write. Ownership is earned by execute().
    function w:emptyWork()
        local before = self:snapshot(self.executor)
        local job = self:applyJob(before, {})
        job.action = 'work_apply'
        job.workflow = {mode='work', session_id='session-1', candidate_id='a', version=1}
        local copies, prepares, sets = self.copies, self.prepares, #self.sets
        local result = self:run(self.executor, job)
        assert(result.ok and result.changed and result.snapshot.is_virtual_copy, result.code)
        assert(self.copies == copies + 1 and self.prepares == prepares + 1 and #self.sets == sets)
        assert(self.target.data.fileFormat == self.source.data.fileFormat)
        return result.snapshot
    end
    function w:curveSupport()
        self.photoWrites = {}
        for _, def in ipairs(Params.curves) do self.source.settings[def.name]={0,0,255,255} end
        self.source.settings.ToneCurveName2012='Linear'
        local makePhoto = self.photo
        local function install(photo)
            function photo:applyDevelopSettings(patch)
                assert(w.curveGate and self.data.isVirtualCopy and self==w.target)
                assert(patch.ToneCurveName2012=='Custom')
                w.photoWrites[#w.photoWrites+1]=clone(patch)
                w:event('curve:before',self,patch)
                for key,value in pairs(patch) do
                    assert(key=='ToneCurveName2012' or key=='EnableToneCurve' or Params.curvesByName[key])
                    w.sets[#w.sets+1]={key=key,value=clone(value),photo=self,operation='applyDevelopSettings'}
                    if w.ignoreCurve~=key then self.settings[key]=clone(value) end
                end
                self.data.editCount=self.data.editCount+1
                self.data.lastEditTime=w.time
                w:event('curve:after',self,patch)
            end
        end
        install(self.source)
        self.photo=function(world,...) local p=makePhoto(world,...); install(p); return p end
        local gate=self.catalog.withWriteAccessDo
        function self.catalog:withWriteAccessDo(label,fn,options)
            if label~='Palantir curves' then return gate(self,label,fn,options) end
            assert(options.timeout==0 and options.asynchronous==false)
            w:event('curve:gate')
            if w.curveQueued then w.queuedCurve=fn; return 'queued' end
            w.curveGate=true; fn(); w.curveGate=false
            return 'executed'
        end
    end
    w.executor = w:new()
    return w
end
if ... == 'fixture' then return {mock=mock, clone=clone, eq=eq} end
local count = 0
local function test(name, fn, kind)
    local beforePcall, beforeImport = _G.pcall, _G.import
    local w = mock(kind)
    local ok, err = nativePcall(fn, w)
    w:restoreGlobals()
    io.open = nativeOpen
    assert(_G.pcall == beforePcall and _G.import == beforeImport, 'mock globals leaked')
    if not ok then error(name .. ': ' .. tostring(err), 0) end
    count = count + 1; print('PASS ' .. name)
end
local function testRaw(name, fn) return test(name, fn, 'raw') end
local function failed(result, code, written)
    assert(not result.ok and result.code == code, 'expected ' .. code .. ', got ' .. tostring(result.code))
    assert(result.may_have_written == (written or false), 'incorrect may_have_written')
    assert(result.error == nil and result.message == nil, 'raw errors must not escape')
end
local function untouched(w) assert(w.copies == 0 and #w.sets == 0) end

test('mock pcall guard restores nested and failing boundaries', function(w)
    local outerPcall, outerImport = _G.pcall, _G.import
    local permitted = nativePcall(function() return pcall(import, 'LrTasks') end)
    assert(permitted)
    local forbidden = nativePcall(function() pcall(function() coroutine.yield() end) end)
    assert(not forbidden)
    local nested = mock('raw')
    assert(_G.pcall ~= outerPcall and _G.import ~= outerImport)
    local ok = nativePcall(function() error('synthetic failure') end)
    nested:restoreGlobals()
    assert(not ok and _G.pcall == outerPcall and _G.import == outerImport)
    assert(w.sdkDepth == 0)
end)

test('snapshot schema, full detached SDK settings and unique instance tokens', function(w)
    local a = w:snapshot(w.executor)
    assert(a.catalog_id == w.catalog.path and a.photo_id == '10' and a.path == w.source.data.path)
    assert(a.is_virtual_copy == false and a.copy_name == '' and a.instance_id == 'instance-A')
    assert(eq(a.settings, w.source.settings) and eq(a.params, Params.current(w.source.settings)))
    assert(a.lastEditTime == 1 and a.editCount == 1 and w.sleeps == 1)
    a.settings.Nested.masks[1].amount = 999
    assert(w.source.settings.Nested.masks[1].amount == 7)
    local b = w:snapshot(w.executor)
    assert(a.expected_token ~= b.expected_token)
    local c = w:snapshot(w:new())
    assert(c.expected_token ~= b.expected_token)
    untouched(w)
end)
test('P2-1 snapshot observes profiles without widening params or writing SDK', function(w)
    w.source.settings.CameraProfile='Vendor camera'
    w.source.settings.Look={Name='Vendor look',Amount=.5,Id='id-1'}
    local snap=w:snapshot(w.executor)
    assert(eq(snap.profile_observations,Params.profileObservations(snap.settings)))
    assert(snap.params.CameraProfile=='Vendor camera' and snap.params.Look==nil)
    snap.profile_observations.Look.value.Amount=99
    assert(w.source.settings.Look.Amount==.5)
    w.source.settings.CameraProfile=nil; w.source.settings.Look=false
    snap=w:snapshot(w.executor)
    assert(snap.profile_observations.CameraProfile.status=='unavailable')
    assert(snap.profile_observations.Look.status=='unknown' and snap.profile_observations.Look.value==nil)
    untouched(w)
end)
test('nil main selection falls back only to a singleton', function(w)
    w.target = nil
    assert(w:snapshot(w.executor).photo_id == '10')
    w.selected = {w.source, w.other}
    failed(w:run(w.executor, w:job()), 'selection_ambiguous')
    w.selected = {}
    failed(w:run(w.executor, w:job()), 'no_selection')
end)
test('UUID fallback and virtual copy names are preserved', function(w)
    w.source.localIdentifier = nil
    w.source.data.isVirtualCopy, w.source.data.copyName = true, 'Existing copy'
    local s = w:snapshot(w.executor)
    assert(s.photo_id == 'uuid-10' and s.is_virtual_copy and s.copy_name == 'Existing copy')
end)
test('path never selects a different photo', function(w)
    local job = w:job(); job.path = w.other.data.path
    failed(w:run(w.executor, job), 'target_mismatch'); untouched(w)
end)
for _, drift in ipairs({'settings', 'selection', 'catalog', 'revision', 'path'}) do
    test('double snapshot rejects ' .. drift .. ' drift', function(w)
        w.sharedSettings = true
        w.hook = function(event)
            if event ~= 'sleep' then return end
            if drift == 'settings' then w.source.settings.Nested.masks[1].amount = 9
            elseif drift == 'selection' then w.target, w.selected = w.other, {w.other}
            elseif drift == 'catalog' then w.catalog.path = '/catalog/other.lrcat'
            elseif drift == 'revision' then w.source.data.editCount = 2
            else w.source.data.path = '/photos/moved.nef' end
        end
        failed(w:run(w.executor, w:job()), 'snapshot_unstable'); untouched(w)
    end)
end
test('unavailable optional revisions do not invent numbers', function(w)
    w.unsupportedRevision = true
    local s = w:snapshot(w.executor)
    assert(s.lastEditTime == nil and s.editCount == nil)
    assert(w:run(w.executor, w:applyJob(s)).ok)
end)
for _, name in ipairs({'LrApplication', 'LrTasks', 'LrDate', 'LrFileUtils'}) do
    test('missing snapshot namespace ' .. name .. ' is guarded', function(w)
        w.sdk[name] = nil
        failed(w:run(w.executor, w:job()), 'sdk_unavailable'); untouched(w)
    end)
end
for _, spec in ipairs({{'LrTasks','pcall'}, {'LrTasks','sleep'}, {'LrDate','currentTime'},
    {'LrFileUtils','exists'}, {'LrApplication','activeCatalog'}}) do
    test('missing snapshot API ' .. spec[1] .. '.' .. spec[2], function(w)
        w.sdk[spec[1]][spec[2]] = nil
        failed(w:run(w.executor, w:job()), 'sdk_unavailable')
    end)
end
test('SDK exceptions and failing log callback never leak raw errors', function(w)
    w.logError = true
    w.source.getDevelopSettings = function() error('secret password') end
    failed(w:run(w.executor, w:job()), 'sdk_error')
end)
test('execution outside an async task is refused', function(w)
    failed(w.executor:execute(w:job()), 'async_required')
end)
test('protocol and instance are validated before any modification', function(w)
    local job = w:job(); job.protocol = 2
    failed(w:run(w.executor, job), 'invalid_job')
    job = w:job(); job.instance_id = 'other'
    failed(w:run(w.executor, job), 'instance_mismatch'); untouched(w)
end)
test('latest token only, TTL and single use even on backup failure', function(w)
    local old = w:snapshot(w.executor)
    local fresh = w:snapshot(w.executor)
    failed(w:run(w.executor, w:applyJob(old)), 'stale_token')
    w.time = w.time + 30
    failed(w:run(w.executor, w:applyJob(fresh)), 'token_expired')
    fresh = w:snapshot(w.executor); w.ack = {ok=false}
    local job = w:applyJob(fresh)
    failed(w:run(w.executor, job), 'backup_failed')
    failed(w:run(w.executor, job), 'stale_token'); untouched(w)
end)
test('token is bound to epoch, executor and complete target', function(w)
    local s = w:snapshot(w.executor)
    local job = w:applyJob(s); job.server_epoch = 'epoch-B'
    failed(w:run(w.executor, job), 'stale_token')
    failed(w:run(w:new(), w:applyJob(s)), 'stale_token')
    for _, key in ipairs({'catalog_id','photo_id','path'}) do
        s = w:snapshot(w.executor); job = w:applyJob(s); job.target[key] = 'wrong'
        failed(w:run(w.executor, job), 'target_mismatch')
    end
    untouched(w)
end)
for _, drift in ipairs({'nested', 'revision', 'revision_missing'}) do
    test('baseline rejects stable ' .. drift .. ' change before prepare', function(w)
        local s = w:snapshot(w.executor)
        if drift == 'nested' then w.source.settings.Nested.masks[1].amount = 8
        elseif drift == 'revision' then w.source.data.lastEditTime = 2
        else w.source.data.editCount = nil end
        failed(w:run(w.executor, w:applyJob(s)), 'stale_snapshot')
        assert(w.prepares == 0); untouched(w)
    end)
end
test('multi-selection refuses apply without silently deselecting photos', function(w)
    w.selected = {w.source, w.other}
    local s = w:snapshot(w.executor)
    failed(w:run(w.executor, w:applyJob(s)), 'multiple_selection')
    assert(#w.selected == 2); untouched(w)
end)
for _, params in ipairs({{Unknown=1}, {Temperature=6000}, {Exposure2012='1'}, {Exposure2012=6},
    {Temp=100}, {Tint=151}, {Sharpness=-1}, {Contrast2012=.5}, {Exposure2012=0/0},
    {Exposure2012=math.huge}, {[1]=1}, {Exposure2012=1, Bad=2}}) do
    test('strict parameter group rejection ' .. tostring(count + 1), function(w)
        local s = w:snapshot(w.executor)
        failed(w:run(w.executor, w:applyJob(s, params)), 'invalid_params')
        assert(w.prepares == 0); untouched(w)
    end)
end
test('missing numeric setting is never guessed as zero', function(w)
    w.source.settings.Exposure2012 = nil
    local s = w:snapshot(w.executor)
    failed(w:run(w.executor, w:applyJob(s)), 'param_unavailable'); untouched(w)
end)
test('no-op consumes token but does not prepare, copy, switch or write', function(w)
    local s = w:snapshot(w.executor)
    local job = w:applyJob(s, {Exposure2012=0, Temp=5500})
    local r = w:run(w.executor, job)
    assert(r.ok and r.changed == false and r.snapshot.expected_token ~= s.expected_token)
    assert(w.prepares == 0 and w.module == 'library'); untouched(w)
    failed(w:run(w.executor, job), 'stale_token')
end)
for _, ack in ipairs({false, {}, {ok=true}, {ok=true,backup_path=''}, {ok=1,backup_path='/x'}}) do
    test('backup requires explicit ACK and nonempty path ' .. tostring(count + 1), function(w)
        local s = w:snapshot(w.executor); w.ack = ack
        failed(w:run(w.executor, w:applyJob(s)), 'backup_failed'); untouched(w)
    end)
end
test('prepare exception consumes token and fails closed', function(w)
    local s = w:snapshot(w.executor); w.prepareError = true
    local job = w:applyJob(s)
    failed(w:run(w.executor, job), 'backup_failed')
    failed(w:run(w.executor, job), 'stale_token'); untouched(w)
end)
test('prepare receives original token and cannot mutate private baseline or job', function(w)
    local s = w:snapshot(w.executor)
    w.hook = function(event, job, before)
        if event == 'prepare' then
            assert(before.expected_token == s.expected_token and eq(before.settings, s.settings))
            job.params.Exposure2012 = 5; before.settings.Exposure2012 = 5
        end
    end
    local r = w:run(w.executor, w:applyJob(s))
    assert(r.ok and r.snapshot.params.Exposure2012 == 1)
end)
for _, drift in ipairs({'settings', 'selection', 'catalog', 'revision'}) do
    test('post-prepare ' .. drift .. ' race refuses copy creation', function(w)
        local s = w:snapshot(w.executor)
        w.hook = function(event)
            if event ~= 'prepare' then return end
            if drift == 'settings' then w.source.settings.Nested.masks[1].amount = 88
            elseif drift == 'selection' then w.target, w.selected = w.other, {w.other}
            elseif drift == 'catalog' then w.catalog.path = '/catalog/new.lrcat'
            else w.source.data.editCount = 20 end
        end
        local r = w:run(w.executor, w:applyJob(s))
        assert(not r.ok and not r.may_have_written); untouched(w)
    end)
end
test('nested execute during prepare cannot replay the consumed token', function(w)
    local s = w:snapshot(w.executor); local job = w:applyJob(s)
    w.hook = function(event)
        if event == 'prepare' then failed(w.executor:execute(job), 'busy') end
    end
    assert(w:run(w.executor, job).ok and w.prepares == 1 and w.copies == 1)
end)
test('successful apply creates exactly one working copy and never changes master', function(w)
    local original = clone(w.source.settings)
    local s = w:snapshot(w.executor)
    local r = w:run(w.executor, w:applyJob(s))
    assert(r.ok and r.changed and r.sdk_verified and r.history_verified == false and r.preview_verified == false)
    assert(r.backup_path == '/backups/request-1.json' and r.source.photo_id == s.photo_id)
    assert(r.snapshot.is_virtual_copy and r.snapshot.copy_name == 'Palantir Work request-1')
    assert(r.snapshot.photo_id ~= s.photo_id and r.snapshot.params.Exposure2012 == 1)
    assert(eq(original, w.source.settings) and w.copies == 1 and #w.sets == 1)
    assert(w.module == 'develop' and w.preparedBefore.expected_token == s.expected_token)
    local again = w:run(w.executor, w:applyJob(r.snapshot, {Exposure2012=2}))
    assert(again.ok and w.copies == 1 and #w.sets == 2)
    local restarted = w:new(); local nextSnapshot = w:snapshot(restarted)
    local third = w:run(restarted, w:applyJob(nextSnapshot, {Exposure2012=3}))
    assert(third.ok and w.copies == 2, 'restart must not infer ownership from copy name')
end)
testRaw('all 111 configured controller keys accept absolute values on owned RAW', function(w)
    local values = {Exposure2012=1.25, Contrast2012=12, Highlights2012=-30, Shadows2012=20,
        Whites2012=5, Blacks2012=-5, Clarity2012=8, Sharpness=40, Temp=6000, Tint=20,
        Vibrance=12, Saturation=-2, Texture=10}
    for i=14,#Params.list do
        local def=Params.list[i]
        values[def.name]=def.min>1 and def.min or 1
    end
    local snapshot,r = w:emptyWork()
    for first=1,#Params.list,64 do
        local batch={}
        for i=first,math.min(first+63,#Params.list) do
            local name=Params.list[i].name; batch[name]=values[name]
        end
        r=w:run(w.executor,w:applyJob(snapshot,batch))
        assert(r.ok,r.code); snapshot=r.snapshot
    end
    assert(r.ok and #w.sets == 111 and w.copies == 1)
    for k, v in pairs(values) do assert(r.snapshot.params[k] == v) end
    local written = {}
    for _, item in ipairs(w.sets) do
        assert(not written[item.key] and item.photo == w.target)
        written[item.key] = true
    end
    for _, def in ipairs(Params.list) do assert(written[def.sdk]) end
end)
for _, name in ipairs({'保护', '锁定', '勿改', '只读', '留档', 'PROTECTED', 'Locked', 'ReadOnly', 'Do-Not-Edit'}) do
    test('protected name refuses write: ' .. name, function(w)
        w.source.data.copyName = 'archive ' .. name
        local s = w:snapshot(w.executor)
        failed(w:run(w.executor, w:applyJob(s)), 'protected_photo'); untouched(w)
    end)
end
test('protected new copy refuses controller writes', function(w)
    local s = w:snapshot(w.executor)
    w.hook = function(event, p) if event == 'create:after' then p.data.copyName = 'locked' end end
    failed(w:run(w.executor, w:applyJob(s)), 'protected_photo', true)
    assert(#w.sets == 0)
end)
for _, name in ipairs({'LrApplicationView', 'LrDevelopController'}) do
    test('missing apply namespace ' .. name .. ' never falls back to master', function(w)
        local s = w:snapshot(w.executor); w.sdk[name] = nil
        failed(w:run(w.executor, w:applyJob(s)), 'sdk_unavailable'); untouched(w)
    end)
end
for _, spec in ipairs({{'LrApplicationView','getCurrentModuleName'}, {'LrApplicationView','switchToModule'},
    {'LrDevelopController','getValue'}, {'LrDevelopController','setValue'}}) do
    test('missing apply API ' .. spec[2], function(w)
        local s = w:snapshot(w.executor); w.sdk[spec[1]][spec[2]] = nil
        failed(w:run(w.executor, w:applyJob(s)), 'sdk_unavailable'); untouched(w)
    end)
end
for _, api in ipairs({'createVirtualCopies', 'setSelectedPhotos'}) do
    test('missing catalog API ' .. api, function(w)
        local s = w:snapshot(w.executor); w.catalog[api] = nil
        failed(w:run(w.executor, w:applyJob(s)), 'sdk_unavailable'); untouched(w)
    end)
end
for _, mode in ipairs({'nil', 'empty', 'many', 'master', 'wrong_path', 'not_virtual', 'existing'}) do
    test('copy result validation: ' .. mode, function(w)
        local existing = w:photo(99, nil, true, 'existing')
        w.source.data.virtualCopies = {existing}
        local s = w:snapshot(w.executor)
        w.copyResult = function(p)
            if mode == 'nil' then return nil elseif mode == 'empty' then return {}
            elseif mode == 'many' then return {p, w.other} elseif mode == 'master' then return {w.source}
            elseif mode == 'wrong_path' then p.data.path = '/wrong.nef'
            elseif mode == 'not_virtual' then p.data.isVirtualCopy = false
            elseif mode == 'existing' then return {existing} end
            return {p}
        end
        failed(w:run(w.executor, w:applyJob(s)), 'virtual_copy_failed', true)
        assert(#w.sets == 0)
    end)
end
test('SDK may select its new copy automatically', function(w)
    w.autoSelectCopy = true
    assert(w:run(w.executor, w:applyJob(w:snapshot(w.executor))).ok)
end)
test('library filter is never cleared when copy cannot be selected', function(w)
    w.filterHidesCopy = true
    local r = w:run(w.executor, w:applyJob(w:snapshot(w.executor)))
    assert(not r.ok and r.may_have_written and #w.sets == 0)
end)
test('Develop readiness uses bounded waits, not blind controller calls', function(w)
    local s = w:snapshot(w.executor); w.stuckModule = true
    failed(w:run(w.executor, w:applyJob(s)), 'module_not_ready', true)
    assert(#w.sets == 0 and w.time < 5)
end)
test('delayed module readiness eventually succeeds', function(w)
    w.stuckModule = true
    w.hook = function(event) if event == 'sleep' and w.copies > 0 then w.module = 'develop' end end
    assert(w:run(w.executor, w:applyJob(w:snapshot(w.executor))).ok)
end)
test('nil controller current value refuses to write instead of using zero', function(w)
    w.nilController = 'Exposure2012'
    failed(w:run(w.executor, w:applyJob(w:snapshot(w.executor))), 'param_unavailable', true)
    assert(#w.sets == 0)
end)
for _, event in ipairs({'prepare', 'create:after', 'select:after', 'module:switch', 'get:Exposure2012'}) do
    test('cancellation after yielding boundary ' .. event, function(w)
        local s = w:snapshot(w.executor)
        w.hook = function(name) if name == event then w.alive = false end end
        local r = w:run(w.executor, w:applyJob(s))
        failed(r, 'cancelled', w.copies > 0); assert(#w.sets == 0)
    end)
end
for _, mode in ipairs({'selection', 'multi', 'catalog', 'module', 'cancel'}) do
    test('between setValue calls guard ' .. mode, function(w)
        local s = w:snapshot(w.executor)
        w.hook = function(event)
            if event ~= 'set:after' then return end
            if mode == 'selection' then w.target, w.selected = w.other, {w.other}
            elseif mode == 'multi' then w.selected = {w.target, w.other}
            elseif mode == 'catalog' then w.catalog.path = '/catalog/other.lrcat'
            elseif mode == 'module' then w.module = 'library'
            else w.alive = false end
        end
        local r = w:run(w.executor, w:applyJob(s, {Exposure2012=1, Contrast2012=20}))
        assert(not r.ok and r.may_have_written and #w.sets == 1)
    end)
end
test('partial SDK exception reports possible write and never retries or rolls back', function(w)
    w.failSet = 2
    local r = w:run(w.executor, w:applyJob(w:snapshot(w.executor), {Exposure2012=1, Contrast2012=20}))
    failed(r, 'sdk_error', true)
    assert(#w.sets == 2 and w.lastCopy.settings.Exposure2012 == 1 and w.source.settings.Exposure2012 == 0)
end)
test('readback mismatch returns actual numeric value without rewriting', function(w)
    w.ignoreSet = 'Exposure2012'
    local r = w:run(w.executor, w:applyJob(w:snapshot(w.executor)))
    failed(r, 'readback_mismatch', true)
    assert(r.readback_mismatches.Exposure2012.expected == 1 and r.readback_mismatches.Exposure2012.actual == 0)
    assert(#w.sets == 1)
end)
-- Model the controller and catalog as separate views: setters commit exactly
-- once, but getDevelopSettings may lag them by real-host propagation latency.
local function delayedCatalog(w, delay)
    local before, committedAt
    local function attach(photo)
        before = clone(photo.settings)
        function photo:getDevelopSettings()
            w:event('settings', self)
            if committedAt and w.time - committedAt < delay then return clone(before) end
            return clone(self.settings)
        end
    end
    if w.target.data.isVirtualCopy then attach(w.target) end
    w.hook = function(event, photo)
        if event == 'create:after' then attach(photo)
        elseif event == 'set:after' then committedAt = w.time end
    end
    return function() return committedAt end
end
for _, delay in ipairs({.1, .7, .9, 1.6, 1.75, 1.9, 2, 2.25, 3.8}) do
    testRaw('bounded owned RAW catalog convergence for all 111 keys after ' .. delay .. 's', function(w)
        w:emptyWork()
        local values = {Exposure2012=1.25, Contrast2012=12, Highlights2012=-30, Shadows2012=20,
            Whites2012=5, Blacks2012=-5, Clarity2012=8, Sharpness=40, Temp=6000, Tint=20,
            Vibrance=12, Saturation=-2, Texture=10}
        for i=14,#Params.list do
            local def=Params.list[i]
            values[def.name]=def.min>1 and def.min or 1
        end
        local snapshot = w:snapshot(w.executor)
        local job,result
        for first=1,#Params.list,64 do
            local batch={}
            for i=first,math.min(first+63,#Params.list) do
                local name=Params.list[i].name; batch[name]=values[name]
            end
            local committed=delayedCatalog(w,delay)
            job=w:applyJob(result and result.snapshot or snapshot,batch)
            result=w:run(w.executor,job)
            assert(result.ok,result.code)
            assert(w.time-committed()>=delay and w.time-committed()<4)
        end
        assert(#w.sets == 111 and w.copies == 1)
        assert(result.snapshot.settings.WhiteBalance == 'Custom')
        for key, value in pairs(values) do assert(result.snapshot.params[key] == value) end
        local written = {}
        for _, item in ipairs(w.sets) do
            assert(not written[item.key] and item.photo == w.target, 'each planned setter runs exactly once')
            written[item.key] = true
        end
        for _, def in ipairs(Params.list) do assert(written[def.sdk]) end
        assert(eq(w.source.settings, snapshot.settings))
        failed(w:run(w.executor, job), 'stale_token')
    end)
end
for _, delay in ipairs({4, 4.1, 5}) do
    testRaw('late owned RAW catalog convergence remains an honest failure after ' .. delay .. 's', function(w)
        w:emptyWork()
        local committed = delayedCatalog(w, delay)
        local job = w:applyJob(w:snapshot(w.executor))
        local result = w:run(w.executor, job)
        failed(result, 'readback_mismatch', true)
        assert(w.time - committed() <= 4.000001 and #w.sets == 1)
        assert(result.readback_mismatches.Exposure2012.actual == 0)
        assert(w.executor.latest == nil)
        failed(w:run(w.executor, job), 'stale_token')
    end)
end
test('matching read returning after deadline cannot become success', function(w)
    local late = false
    w.hook = function(event)
        if event == 'settings' and #w.sets > 0 and not late then
            late = true; w.time = w.time + 4.1
        end
    end
    failed(w:run(w.executor, w:applyJob(w:snapshot(w.executor))), 'readback_mismatch', true)
    assert(late and #w.sets == 1 and w.executor.latest == nil)
end)
test('revision propagation race converges without a second setter', function(w)
    local changed = false
    w.hook = function(event, photo)
        if event == 'settings' and #w.sets > 0 and not changed then
            changed = true; photo.data.editCount = photo.data.editCount + 1
        end
    end
    assert(w:run(w.executor, w:applyJob(w:snapshot(w.executor))).ok)
    assert(changed and #w.sets == 1)
end)
test('perpetual revision instability exhausts the read-only budget', function(w)
    local committed
    w.hook = function(event, photo)
        if event == 'set:after' then committed = w.time end
        if event == 'settings' and #w.sets > 0 then photo.data.editCount = photo.data.editCount + 1 end
    end
    failed(w:run(w.executor, w:applyJob(w:snapshot(w.executor))), 'readback_mismatch', true)
    assert(w.time - committed <= 4.000001 and #w.sets == 1)
end)
for _, mode in ipairs({'selection', 'protected', 'cancel', 'ttl', 'clock', 'unrelated'}) do
    testRaw('owned RAW catalog convergence preserves fail-closed guard: ' .. mode, function(w)
        w:emptyWork()
        local committed = delayedCatalog(w, .9)
        local prior, injected = w.hook, false
        w.hook = function(event, value)
            prior(event, value)
            if event ~= 'sleep' or not committed() or injected then return end
            injected = true
            if mode == 'selection' then w.target, w.selected = w.other, {w.other}
            elseif mode == 'protected' then w.target.data.copyName = 'protected'
            elseif mode == 'cancel' then w.alive = false
            elseif mode == 'ttl' then w.time = w.time + 31
            elseif mode == 'clock' then w.time = w.time - .1
            else w.target.settings.Nested.masks[1].amount = 99 end
        end
        local result = w:run(w.executor, w:applyJob(w:snapshot(w.executor)))
        assert(injected and not result.ok and result.may_have_written and #w.sets == 1)
        assert(w.executor.latest == nil)
        if mode == 'cancel' then assert(result.code == 'cancelled') end
        if mode == 'ttl' or mode == 'clock' then assert(result.code == 'token_expired') end
        if mode == 'unrelated' then assert(result.code == 'snapshot_unstable') end
    end)
end
test('transient unrelated drift cannot be hidden by catalog polling', function(w)
    local observations = 0
    w.hook = function(event, photo)
        if event == 'settings' and #w.sets > 0 then
            observations = observations + 1
            photo.settings.Nested.masks[1].amount = observations == 1 and 99 or 7
        end
    end
    failed(w:run(w.executor, w:applyJob(w:snapshot(w.executor))), 'snapshot_unstable', true)
    -- The first post-write 99 is the background (legacy stable SDK growth is
    -- allowed); the SECOND sample changing it to 7 must fail, never retry to 7/7.
    assert(observations == 2 and #w.sets == 1)
end)
test('frozen clock still has a finite poll limit', function(w)
    w.ignoreSet = 'Exposure2012'
    local committed, sleeps, samples = nil, 0, 0
    w.hook = function(event)
        if event == 'set:after' then committed = w.time end
        if event == 'sleep' and committed then w.time = committed; sleeps = sleeps + 1 end
        if event == 'settings' and committed then samples = samples + 1 end
    end
    failed(w:run(w.executor, w:applyJob(w:snapshot(w.executor))), 'readback_mismatch', true)
    assert(samples == 81 and sleeps == 80 and #w.sets == 1)
end)
-- F1 fault schedules use real coroutine yields through the existing SDK fixture.
local function inFrame(name)
    for level = 2, 50 do
        local info = debug.getinfo(level, 'n')
        if not info then return false end
        if info.name == name then return true end
    end
    return false
end
for _, race in ipairs({false, true}) do
    for _, drift in ipairs({'nested', 'added', 'removed', 'shape'}) do
        test('F1 first background survives revision retry and rejects ' .. drift .. '/' .. tostring(race), function(w)
            w.sharedSettings = true
            w.source.settings.Empty = {}
            local snapshot = w:snapshot(w.executor)
            local observations = 0
            w.hook = function(event, photo)
                if event ~= 'settings' or not inFrame('converged') then return end
                observations = observations + 1
                coroutine.yield('sdk-yield')
                if race then photo.data.editCount = photo.data.editCount + 1 end
                if observations == 2 then
                    if drift == 'nested' then photo.settings.Nested.masks[1].amount = 99
                    elseif drift == 'added' then photo.settings.Full = 'late SDK growth'
                    elseif drift == 'removed' then photo.settings.ProcessVersion = nil
                    else photo.settings.Empty = require('Json').array() end
                end
            end
            failed(w:run(w.executor, w:applyJob(snapshot)), 'snapshot_unstable', true)
            assert(observations == 2 and #w.sets == 1 and w.executor.latest == nil)
        end)
    end
end
test('F1 observes forbidden sample before a trailing optional revision can yield', function(w)
    local observations, trailing = 0, false
    w.hook = function(event, photo)
        if not inFrame('converged') then return end
        if event == 'settings' then
            observations = observations + 1
            if observations == 2 then photo.settings.Nested.masks[1].amount = 99 end
        elseif event == 'raw:editCount' and observations == 2 then
            trailing = true; error('optional metadata failure')
        end
    end
    failed(w:run(w.executor, w:applyJob(w:snapshot(w.executor))), 'snapshot_unstable', true)
    assert(observations == 2 and not trailing and #w.sets == 1)
end)
test('F1 first stable post-setter growth remains compatible with the legacy baseline', function(w)
    local s = w:snapshot(w.executor)
    w.hook = function(event)
        if event == 'set:after' then w.target.settings.Full = {opaque={true, 'SDK growth'}} end
    end
    local r = w:run(w.executor, w:applyJob(s))
    assert(r.ok and eq(r.snapshot.settings.Full, {opaque={true, 'SDK growth'}}))
    assert(s.settings.Full == nil and w.source.settings.Full == nil and #w.sets == 1)
end)
for _, field in ipairs({'Temp', 'Tint'}) do
    testRaw('F1 owned RAW paired WB propagates independently without extra setter: ' .. field, function(w)
        local before, committed
        w.hook = function(event, photo)
            if event == 'create:after' then
                before = clone(photo.settings)
                function photo:getDevelopSettings()
                    w:event('settings', self)
                    local out = clone(self.settings)
                    if committed then
                        local elapsed = w.time - committed
                        if elapsed < .3 then out.Temperature = before.Temperature end
                        if elapsed < .65 then out.Tint = 75 end
                        if elapsed < .9 then out.WhiteBalance = before.WhiteBalance end
                    end
                    return out
                end
            elseif event == 'set:after' then
                committed = w.time
                if photo == 'Temperature' then w.target.settings.Tint = 75 end
            end
        end
        local values = field == 'Temp' and {Temp=6500} or {Tint=20}
        local r = w:run(w.executor, w:applyJob(w:emptyWork(), values))
        assert(r.ok and #w.sets == 2 and w.time - committed >= .9 and w.time - committed < 4)
        assert(r.snapshot.settings.Temperature == (field == 'Temp' and 6500 or 5500))
        assert(r.snapshot.settings.Tint == (field == 'Tint' and 20 or 10))
        assert(r.snapshot.settings.WhiteBalance == 'Custom')
    end)
end
test('F1 post-write file deletion fails before any settings sample', function(w)
    local s = w:snapshot(w.executor)
    local checks, reads = 0, 0
    w.hook = function(event, path)
        if event == 'set:after' then w.missingFile = true end
        if #w.sets == 0 then return end
        if event == 'exists' then
            assert(path == s.path)
            checks = checks + 1
        elseif event == 'settings' then reads = reads + 1 end
    end
    local job = w:applyJob(s)
    failed(w:run(w.executor, job), 'file_unavailable', true)
    assert(checks == 1 and reads == 0 and #w.sets == 1 and w.copies == 1)
    assert(w.target.settings.Exposure2012 == 1 and w.executor.latest == nil)
    failed(w:run(w.executor, job), 'stale_token')
end)
for _, expiry in ipairs({'deadline', 'ttl'}) do
    test('F1 slow post-write exists cannot admit settings after ' .. expiry, function(w)
        local s = w:snapshot(w.executor)
        local checks, reads, injected = 0, 0, false
        w.hook = function(event, path)
            if #w.sets == 0 then return end
            if event == 'exists' then
                assert(path == s.path and not injected)
                checks, injected = checks + 1, true
                coroutine.yield('sdk-yield')
                w.time = w.time + (expiry == 'ttl' and 31 or 4.1)
                -- exists still returns 'file'; its elapsed time alone must stop sampling.
            elseif event == 'settings' then reads = reads + 1 end
        end
        local job = w:applyJob(s)
        failed(w:run(w.executor, job), expiry == 'ttl' and 'token_expired' or 'readback_mismatch', true)
        assert(injected and checks == 1 and reads == 0 and #w.sets == 1 and w.copies == 1)
        assert(w.target.settings.Exposure2012 == 1 and w.executor.latest == nil)
        failed(w:run(w.executor, job), 'stale_token')
    end)
end
testRaw('F1 checks file online once before the first delayed owned RAW post-write sample', function(w)
    w:emptyWork()
    local committed = delayedCatalog(w, .7)
    local prior, checks, reads = w.hook, 0, 0
    w.hook = function(event, value)
        prior(event, value)
        if not committed() then return end
        if event == 'exists' then
            assert(reads == 0 and value == w.target.data.path)
            checks = checks + 1
        elseif event == 'settings' then
            assert(checks == 1)
            reads = reads + 1
        end
    end
    local r = w:run(w.executor, w:applyJob(w:snapshot(w.executor)))
    assert(r.ok and checks == 1 and reads > 2 and #w.sets == 1)
end)
for _, phase in ipairs({'guard', 'revision', 'settings', 'post-guard'}) do
    for _, expiry in ipairs({'deadline', 'ttl'}) do
        test('F1 stops avoidable reads after slow ' .. phase .. '/' .. expiry, function(w)
            local s = w:snapshot(w.executor)
            local injected, reads, readsAtExpiry = false, 0, nil
            w.hook = function(event)
                if not inFrame('converged') then return end
                if event == 'settings' then reads = reads + 1 end
                local hit = phase == 'guard' and event == 'raw:isVirtualCopy' and reads == 0
                    or phase == 'revision' and event == 'raw:lastEditTime' and reads == 0
                    or phase == 'settings' and event == 'settings'
                    or phase == 'post-guard' and event == 'raw:isVirtualCopy' and reads == 1
                if hit and not injected then
                    injected, readsAtExpiry = true, reads
                    coroutine.yield('sdk-yield'); w.time = w.time + (expiry == 'ttl' and 31 or 4.1)
                end
            end
            local job = w:applyJob(s)
            failed(w:run(w.executor, job), expiry == 'ttl' and 'token_expired' or 'readback_mismatch', true)
            assert(injected and reads == readsAtExpiry and #w.sets == 1 and w.executor.latest == nil)
            failed(w:run(w.executor, job), 'stale_token')
        end)
    end
end
for _, expiry in ipairs({'deadline', 'ttl', 'rollback'}) do
    test('F1 one latest clock samples all limits: ' .. expiry, function(w)
        local s = w:snapshot(w.executor)
        local issuedAt = w.executor.latest.issuedAt
        local observations, injected = 0, false
        w.hook = function(event)
            if event == 'set:after' and expiry ~= 'deadline' then w.time = issuedAt + 29.5 end
            if event == 'settings' and inFrame('converged') then observations = observations + 1 end
            if event == 'clock' and observations == 2 and inFrame('readbackTime') and not injected then
                injected = true; coroutine.yield('sdk-yield')
                if expiry == 'ttl' then w.time = issuedAt + 30.01
                elseif expiry == 'rollback' then w.time = w.time - .1
                else w.time = w.time + 4.1 end
            end
        end
        failed(w:run(w.executor, w:applyJob(s)), expiry == 'deadline' and 'readback_mismatch' or 'token_expired', true)
        assert(injected and #w.sets == 1 and w.executor.latest == nil)
    end)
end
for _, phase in ipairs({'post-read-guard', 'post-read-clock', 'final-guard', 'issuance-clock', 'final-clock'}) do
    for _, drift in ipairs({'settings', 'revision', 'ttl', 'deadline', 'cancel'}) do
        test('F1 fixed closing witness ' .. phase .. '/' .. drift, function(w)
            local s = w:snapshot(w.executor)
            local observations, finalReads, injected = 0, 0, false
            w.hook = function(event)
                if event == 'settings' and inFrame('converged') then observations = observations + 1 end
                if event == 'settings' and inFrame('readbackFinalize') then finalReads = finalReads + 1 end
                local hit = phase == 'post-read-guard' and observations == 2 and inFrame('converged')
                        and event == 'raw:isVirtualCopy'
                    or phase == 'post-read-clock' and observations == 2 and inFrame('converged')
                        and event == 'clock' and not inFrame('readbackSample')
                    or phase == 'final-guard' and inFrame('readbackFinalize') and event == 'raw:isVirtualCopy'
                    or phase == 'issuance-clock' and inFrame('readbackFinalize') and finalReads == 1
                        and event == 'clock' and not inFrame('readbackSample') and not inFrame('guard')
                        and not inFrame('readbackRevision')
                    or phase == 'final-clock' and inFrame('readbackFinalize') and finalReads == 1
                        and event == 'clock' and inFrame('readbackRevision') and not inFrame('readbackSample')
                if not hit or injected then return end
                injected = true; coroutine.yield('sdk-yield')
                if drift == 'settings' then w.target.settings.Nested.masks[1].amount = 99
                elseif drift == 'revision' then w.target.data.editCount = w.target.data.editCount + 1
                elseif drift == 'cancel' then w.alive = false
                else w.time = w.time + (drift == 'ttl' and 31 or 4.1) end
            end
            local expected = drift == 'ttl' and 'token_expired' or drift == 'deadline' and 'readback_mismatch'
                or drift == 'cancel' and 'cancelled' or 'snapshot_unstable'
            failed(w:run(w.executor, w:applyJob(s)), expected, true)
            assert(injected and #w.sets == 1 and w.executor.latest == nil)
            assert(observations == 2 and finalReads <= 2, 'closing failure must not restart convergence')
        end)
    end
end
for _, drift in ipairs({'settings', 'ttl', 'deadline'}) do
    test('F1 captured issuance clock is checked again before final witness: ' .. drift, function(w)
        local s = w:snapshot(w.executor)
        local clock, injected = w.sdk.LrDate.currentTime, false
        w.sdk.LrDate.currentTime = function()
            local value = clock()
            if inFrame('readbackFinalize') and not inFrame('guard') and not inFrame('readbackSample')
                and not inFrame('readbackRevision') and not injected then
                injected = true; coroutine.yield('sdk-yield')
                if drift == 'settings' then w.target.settings.Exposure2012 = 2
                else w.time = w.time + (drift == 'ttl' and 31 or 4.1) end
            end
            return value
        end
        local code = drift == 'settings' and 'snapshot_unstable' or drift == 'ttl' and 'token_expired'
            or 'readback_mismatch'
        failed(w:run(w.executor, w:applyJob(s)), code, true)
        assert(injected and #w.sets == 1 and w.executor.latest == nil)
    end)
end
test('F1 final settings witness is followed by exactly one deadline clock, with conservative token time', function(w)
    local finalReads, finalAt, finalIndex, clocks = 0, nil, nil, 0
    w.hook = function(event)
        if event == 'settings' and inFrame('readbackFinalize') then
            finalReads, finalAt = finalReads + 1, w.time
            if finalReads == 2 then finalIndex = #w.events end
        elseif finalIndex then
            assert(event == 'clock' and inFrame('readbackTime') and not inFrame('issue'),
                'only the deadline/TTL clock may follow the final settings witness')
            clocks = clocks + 1
            coroutine.yield('sdk-yield'); w.time = w.time + .01
        end
    end
    local r = w:run(w.executor, w:applyJob(w:snapshot(w.executor)))
    assert(r.ok and finalReads == 2 and clocks == 1)
    assert(#w.events == finalIndex + 1 and w.events[#w.events] == 'clock')
    assert(w.executor.latest.issuedAt <= finalAt and w.executor.latest.issuedAt < w.time and #w.sets == 1)
end)
for _, phase in ipairs({'final-getter', 'final-clock'}) do
    for _, expiry in ipairs({'deadline', 'late-deadline', 'ttl', 'late-ttl', 'rollback'}) do
        test('F1 rejects matching data after slow ' .. phase .. '/' .. expiry, function(w)
            local s = w:snapshot(w.executor)
            local issuedAt = w.executor.latest.issuedAt
            local started, finalIndex, finalReads, clocks, injected = nil, nil, 0, 0, false
            local function delay()
                assert(started and not injected)
                injected = true; coroutine.yield('sdk-yield')
                if expiry == 'ttl' then w.time = issuedAt + 30
                elseif expiry == 'late-ttl' then w.time = issuedAt + 30.01
                elseif expiry == 'rollback' then w.time = w.time - .1
                else w.time = started + (expiry == 'deadline' and 4 or 4.001) end
            end
            w.hook = function(event, photo)
                if event == 'create:after' then
                    local original = photo.getDevelopSettings
                    function photo:getDevelopSettings()
                        local value = original(self)
                        if phase == 'final-getter' and inFrame('readbackFinalize')
                            and not inFrame('readbackSample') then
                            delay() -- The matching settings were captured BEFORE this yield.
                        end
                        return value
                    end
                end
                if event == 'clock' and inFrame('converged') and not started then started = w.time end
                if event == 'settings' and inFrame('readbackFinalize') then
                    finalReads = finalReads + 1
                    if finalReads == 2 then finalIndex = #w.events end
                elseif finalIndex then
                    assert(event == 'clock' and inFrame('readbackTime') and not inFrame('issue'))
                    clocks = clocks + 1
                    -- The fixture currentTime returns the latest time AFTER this yielding event.
                    if phase == 'final-clock' then delay() end
                end
            end
            local job = w:applyJob(s)
            local r = w:run(w.executor, job)
            local code = (expiry == 'ttl' or expiry == 'late-ttl' or expiry == 'rollback')
                and 'token_expired' or 'readback_mismatch'
            failed(r, code, true)
            assert(injected and finalReads == 2 and clocks == 1 and #w.events == finalIndex + 1)
            assert(#w.sets == 1 and w.copies == 1 and w.executor.latest == nil)
            assert(w.target.settings.Exposure2012 == 1 and r.snapshot == nil)
            w.hook = nil
            failed(w:run(w.executor, job), 'stale_token')
        end)
    end
end
for _, mode in ipairs({'work', 'version'}) do
    test('F1 final witness follows workflow master evidence: ' .. mode, function(w)
        local injected = false
        w.hook = function(event, photo)
            if event == 'settings' and photo == w.source and #w.sets > 0 and not injected then
                injected = true; coroutine.yield('sdk-yield')
                w.target.settings.Nested.masks[1].amount = 99
            end
        end
        local job = w:applyJob(w:snapshot(w.executor))
        job.action = 'work_apply'
        job.workflow = {mode=mode, session_id='session-1', candidate_id='a', version=1}
        failed(w:run(w.executor, job), 'snapshot_unstable', true)
        assert(injected and w.executor.latest == nil and #w.sets == (mode == 'version' and 2 or 1))
    end)
end
for _, drift in ipairs({'goal', 'revision'}) do
    test('F1 needs a fresh consecutive full pair after ' .. drift .. ' propagation', function(w)
        local observations = 0
        w.hook = function(event, photo)
            if event ~= 'settings' or not inFrame('converged') then return end
            observations = observations + 1
            if drift == 'goal' then photo.settings.Exposure2012 = observations == 1 and .5 or 1 end
            if event == 'settings' and observations == 2 and drift == 'revision' then
                photo.data.editCount = photo.data.editCount + 1
            end
        end
        local r = w:run(w.executor, w:applyJob(w:snapshot(w.executor)))
        assert(r.ok and #w.sets == 1)
        assert(observations == (drift == 'goal' and 3 or 4))
    end)
end
for _, failure in ipairs({'selection', 'module', 'immutable', 'sdk-error'}) do
    test('F1 final guard retains failure code without another poll: ' .. failure, function(w)
        local injected = false
        w.hook = function(event)
            if not inFrame('readbackFinalize') or event ~= 'raw:isVirtualCopy' or injected then return end
            injected = true; coroutine.yield('sdk-yield')
            if failure == 'selection' then w.target, w.selected = w.other, {w.other}
            elseif failure == 'module' then w.module = 'library'
            elseif failure == 'immutable' then
                w.executor.immutableCopies[w.catalog.path] = {[tostring(w.target.localIdentifier)]=w.target.data.path}
            else error('private SDK error') end
        end
        local code = failure == 'selection' and 'snapshot_unstable' or failure == 'module' and 'module_not_ready'
            or failure == 'immutable' and 'immutable_version' or 'sdk_error'
        failed(w:run(w.executor, w:applyJob(w:snapshot(w.executor))), code, true)
        assert(injected and #w.sets == 1 and w.executor.latest == nil)
    end)
end
for _, expiry in ipairs({'ttl', 'deadline', 'rollback'}) do
    test('F1 last pre-witness clock cannot admit an expired final settings getter: ' .. expiry, function(w)
        local closingRevision, injected, finalReads = false, false, 0
        w.hook = function(event)
            if not inFrame('readbackFinalize') then return end
            if event == 'settings' then finalReads = finalReads + 1 end
            if event == 'raw:editCount' and inFrame('readbackRevision') and not inFrame('readbackSample') then
                closingRevision = true
            elseif event == 'clock' and closingRevision and not injected then
                injected = true; coroutine.yield('sdk-yield')
                w.time = w.time + (expiry == 'ttl' and 31 or expiry == 'deadline' and 4.1 or -.1)
            end
        end
        failed(w:run(w.executor, w:applyJob(w:snapshot(w.executor))),
            expiry == 'deadline' and 'readback_mismatch' or 'token_expired', true)
        assert(injected and finalReads == 1 and #w.sets == 1 and w.executor.latest == nil)
    end)
end
testRaw('RAW temperature pins companion tint and verifies Custom white balance', function(w)
    local r = w:run(w.executor, w:applyJob(w:emptyWork(), {Temp=6000}))
    assert(r.ok and #w.sets == 2 and r.snapshot.params.Tint == 10)
    assert(w.sets[1].key == 'Temperature' and w.sets[2].key == 'Tint')
    assert(r.snapshot.settings.WhiteBalance == 'Custom')
end)
testRaw('RAW tint pins companion temperature', function(w)
    local r = w:run(w.executor, w:applyJob(w:emptyWork(), {Tint=15}))
    assert(r.ok and #w.sets == 2 and r.snapshot.params.Temp == 5500)
end)
testRaw('RAW readback requires Custom, not just matching WB numbers', function(w)
    local snapshot = w:emptyWork()
    w.ignoreCustom = true
    local r = w:run(w.executor, w:applyJob(snapshot, {Temp=6000}))
    failed(r, 'readback_mismatch', true)
    assert(r.readback_mismatches.WhiteBalance.actual == 'As Shot')
end)
for _, values in ipairs({{Temp=6000}, {Tint=20}}) do
    test('JPEG incremental WB cannot be interpreted as absolute ' .. tostring(count + 1), function(w)
        w.source.data.fileFormat, w.source.data.path = 'JPEG', '/photos/a.jpg'
        w.source.settings.IncrementalTemperature, w.source.settings.IncrementalTint = 0, 0
        local s = w:snapshot(w.executor)
        assert(s.params.Temp == nil and s.params.Tint == nil)
        failed(w:run(w.executor, w:applyJob(s, values)), 'param_unavailable'); untouched(w)
    end)
end
test('JPEG non-WB edits use a working copy without XMP writes', function(w)
    w.source.data.fileFormat, w.source.data.path = 'JPEG', '/photos/a.jpg'
    w.source.settings.IncrementalTemperature, w.source.settings.IncrementalTint = 0, 0
    assert(w:run(w.executor, w:applyJob(w:snapshot(w.executor))).ok)
end)
test('TTL expires while prepare yields, before any copy or write', function(w)
    local s = w:snapshot(w.executor)
    w.hook = function(event) if event == 'prepare' then w.time = w.time + 31 end end
    failed(w:run(w.executor, w:applyJob(s)), 'token_expired'); untouched(w)
end)
test('TTL cannot expire silently while switching module', function(w)
    local s = w:snapshot(w.executor)
    w.hook = function(event) if event == 'module:switch' then w.time = w.time + 31 end end
    failed(w:run(w.executor, w:applyJob(s)), 'token_expired', true)
    assert(#w.sets == 0)
end)
for _, mode in ipairs({'selection', 'multi', 'catalog', 'module'}) do
    test('late metadata getter drift before setValue: ' .. mode, function(w)
        local s = w:snapshot(w.executor)
        local armed = false
        w.hook = function(event)
            if event == 'get:Exposure2012' then armed = true end
            if not armed or event ~= 'raw:isVirtualCopy' then return end
            armed = false
            if mode == 'selection' then w.target, w.selected = w.other, {w.other}
            elseif mode == 'multi' then w.selected = {w.target, w.other}
            elseif mode == 'catalog' then w.catalog.path = '/catalog/different.lrcat'
            else w.module = 'library' end
        end
        local r = w:run(w.executor, w:applyJob(s))
        assert(not r.ok and r.may_have_written and #w.sets == 0, 'late getter race wrote a value')
    end)
end
test('changing selected set invalidates double snapshot even with same primary', function(w)
    w.hook = function(event) if event == 'sleep' then w.selected = {w.source, w.other} end end
    failed(w:run(w.executor, w:job()), 'snapshot_unstable')
end)
test('SDK creating two new copies but returning one is rejected', function(w)
    local s = w:snapshot(w.executor)
    w.hook = function(event)
        if event == 'create:after' then
            local extras = w.source.data.virtualCopies
            extras[#extras + 1] = w:photo(900, nil, true, 'unexpected extra')
        end
    end
    failed(w:run(w.executor, w:applyJob(s)), 'virtual_copy_failed', true)
    assert(#w.sets == 0)
end)
test('returned copy must exist in source virtual copy collection', function(w)
    local s = w:snapshot(w.executor)
    w.hook = function(event) if event == 'create:after' then w.source.data.virtualCopies = {} end end
    failed(w:run(w.executor, w:applyJob(s)), 'virtual_copy_failed', true)
    assert(#w.sets == 0)
end)
test('copies created during backup are not mistaken for our returned copy', function(w)
    local s = w:snapshot(w.executor)
    local foreign = w:photo(900, nil, true, 'foreign')
    w.hook = function(event)
        if event == 'prepare' then w.source.data.virtualCopies = {foreign} end
    end
    w.copyResult = function() return {foreign} end
    failed(w:run(w.executor, w:applyJob(s)), 'virtual_copy_failed', true)
    assert(#w.sets == 0)
end)
test('all planned numeric controller values are checked before the first write', function(w)
    w.nilController = 'Contrast2012'
    local r = w:run(w.executor, w:applyJob(w:snapshot(w.executor), {Exposure2012=1, Contrast2012=20}))
    failed(r, 'param_unavailable', true); assert(#w.sets == 0)
end)
test('numeric controller drift is not overwritten with a stale plan', function(w)
    local s = w:snapshot(w.executor)
    w.hook = function(event) if event == 'get:Exposure2012' then w.target.settings.Exposure2012 = .5 end end
    failed(w:run(w.executor, w:applyJob(s)), 'stale_snapshot', true)
    assert(#w.sets == 0)
end)
test('real coroutine yields in metadata and controller remain protected', function(w)
    w.yieldEvents = {settings=true, ['raw:lastEditTime']=true, ['raw:path']=true,
        ['select:after']=true, ['module:get']=true, ['get:Exposure2012']=true, ['set:after']=true}
    assert(w:run(w.executor, w:applyJob(w:snapshot(w.executor))).ok)
end)
test('unreadable revision becoming readable invalidates the baseline', function(w)
    w.unsupportedRevision = true
    local s = w:snapshot(w.executor); w.unsupportedRevision = false
    failed(w:run(w.executor, w:applyJob(s)), 'stale_snapshot'); untouched(w)
end)
test('copy creation exception is fixed-code and conservatively marked', function(w)
    local s = w:snapshot(w.executor)
    w.catalog.createVirtualCopies = function() error('raw credential') end
    failed(w:run(w.executor, w:applyJob(s)), 'sdk_error', true); assert(#w.sets == 0)
end)
test('missing source file is a read-only failure', function(w)
    w.missingFile = true
    failed(w:run(w.executor, w:job()), 'file_unavailable'); untouched(w)
end)
test('master copy name may be absent but output still has a string', function(w)
    w.source.data.copyName = nil
    assert(w:snapshot(w.executor).copy_name == '')
end)
test('unowned existing virtual copy is never edited in place', function(w)
    local existing = w:photo(99, nil, true, 'Palantir Work old-session')
    existing.data.masterPhoto = w.source
    w.source.data.virtualCopies = {existing}; w.target, w.selected = existing, {existing}
    local r = w:run(w.executor, w:applyJob(w:snapshot(w.executor)))
    assert(r.ok and w.copies == 1 and r.source.photo_id == '99' and existing.settings.Exposure2012 == 0)
end)
test('same numeric ID in another catalog cannot inherit ownership', function(w)
    local r = w:run(w.executor, w:applyJob(w:snapshot(w.executor)))
    assert(r.ok)
    w.catalog.path = '/catalog/different.lrcat'
    local s = w:snapshot(w.executor)
    assert(w:run(w.executor, w:applyJob(s, {Exposure2012=2})).ok and w.copies == 2)
end)
test('source and copy protection changes during module switching refuse writes', function(w)
    local s = w:snapshot(w.executor)
    w.hook = function(event) if event == 'module:switch' then w.source.data.copyName = 'protected' end end
    local r = w:run(w.executor, w:applyJob(s))
    assert(not r.ok and r.may_have_written and #w.sets == 0)
end)
test('readback is also a stable double snapshot, with no retry after drift', function(w)
    local s = w:snapshot(w.executor)
    w.hook = function(event)
        if event == 'sleep' and #w.sets > 0 then w.target.settings.Nested.masks[1].amount = 99 end
    end
    failed(w:run(w.executor, w:applyJob(s)), 'snapshot_unstable', true)
    assert(#w.sets == 1)
end)
test('readback checks even requested unchanged goals, preserving mismatch values', function(w)
    w.hook = function(event) if event == 'set:after' then w.target.settings.Contrast2012 = 17 end end
    local r = w:run(w.executor, w:applyJob(w:snapshot(w.executor), {Exposure2012=1, Contrast2012=0}))
    failed(r, 'readback_mismatch', true)
    assert(r.readback_mismatches.Contrast2012.expected == 0 and r.readback_mismatches.Contrast2012.actual == 17)
end)
test('snapshot output mutation cannot poison private token baseline', function(w)
    local s = w:snapshot(w.executor)
    s.settings.Nested.masks[1].amount = 88
    w.source.settings.Nested.masks[1].amount = 88
    failed(w:run(w.executor, w:applyJob(s)), 'stale_snapshot'); untouched(w)
end)
test('failed snapshot refresh invalidates previous token', function(w)
    local s = w:snapshot(w.executor)
    w.target, w.selected = nil, {}
    failed(w:run(w.executor, w:job()), 'no_selection')
    w.target, w.selected = w.source, {w.source}
    failed(w:run(w.executor, w:applyJob(s)), 'stale_token')
end)
test('nil primary singleton fallback is also safe during apply', function(w)
    local s = w:snapshot(w.executor); w.target = nil
    assert(w:run(w.executor, w:applyJob(s)).ok)
end)
test('empty params is a no-op while absent params is invalid', function(w)
    local s = w:snapshot(w.executor)
    assert(w:run(w.executor, w:applyJob(s, {})).changed == false)
    s = w:snapshot(w.executor); local job = w:applyJob(s); job.params = nil
    failed(w:run(w.executor, job), 'invalid_params'); untouched(w)
end)
test('missing prepare callback never creates or writes', function(w)
    local e = Bridge.new({instanceId='instance-A', alive=function() return true end})
    failed(w:run(e, w:applyJob(w:snapshot(e))), 'backup_failed'); untouched(w)
end)
for _, mode in ipairs({'no_selection', 'no_catalog', 'ambiguous'}) do
    test('double snapshot loss of identity maps to snapshot_unstable: ' .. mode, function(w)
        w.hook = function(event)
            if event ~= 'sleep' then return end
            if mode == 'no_catalog' then w.active = nil
            elseif mode == 'no_selection' then w.target, w.selected = nil, {}
            else w.target, w.selected = nil, {w.source, w.other} end
        end
        failed(w:run(w.executor, w:job()), 'snapshot_unstable')
    end)
end
test('nested settings drift during controller preflight is rejected', function(w)
    w.hook = function(event)
        if event == 'get:Exposure2012' then w.target.settings.Nested.masks[1].amount = 99 end
    end
    failed(w:run(w.executor, w:applyJob(w:snapshot(w.executor))), 'stale_snapshot', true)
    assert(#w.sets == 0)
end)
test('last controller read cannot overwrite an observed numeric drift', function(w)
    local reads = 0
    w.hook = function(event)
        if event == 'get:Exposure2012' then
            reads = reads + 1
            if reads == 2 then w.target.settings.Exposure2012 = .5 end
        end
    end
    failed(w:run(w.executor, w:applyJob(w:snapshot(w.executor))), 'stale_snapshot', true)
    assert(#w.sets == 0)
end)
testRaw('automatic RAW WB companion recalculation is pinned back to baseline', function(w)
    local s = w:emptyWork()
    w.hook = function(event, key)
        if event == 'set:after' and key == 'Temperature' then w.target.settings.Tint = 75 end
    end
    local r = w:run(w.executor, w:applyJob(s, {Temp=6500}))
    assert(r.ok and r.snapshot.params.Tint == 10 and #w.sets == 2 and w.copies == 1)
end)
test('clock going backwards refuses token rather than extending TTL', function(w)
    local s = w:snapshot(w.executor); w.time = -100
    failed(w:run(w.executor, w:applyJob(s)), 'token_expired'); untouched(w)
end)
test('no-op still requires an unexpired token after its double snapshot', function(w)
    local s = w:snapshot(w.executor)
    w.hook = function(event) if event == 'sleep' then w.time = w.time + 31 end end
    failed(w:run(w.executor, w:applyJob(s, {})), 'token_expired'); untouched(w)
end)
for _, api in ipairs({'getTargetPhoto', 'getTargetPhotos', 'getPath'}) do
    test('missing required catalog read API ' .. api, function(w)
        w.catalog[api] = nil
        failed(w:run(w.executor, w:job()), 'sdk_unavailable'); untouched(w)
    end)
end
for _, api in ipairs({'getDevelopSettings', 'getRawMetadata'}) do
    test('missing required photo read API ' .. api, function(w)
        w.source[api] = nil
        failed(w:run(w.executor, w:job()), 'sdk_unavailable'); untouched(w)
    end)
end
test('missing async capability check is guarded', function(w)
    w.sdk.LrTasks.canYield = nil
    failed(w:run(w.executor, w:job()), 'sdk_unavailable'); untouched(w)
end)
test('sparse fallback list is not a singleton', function(w)
    w.target, w.selected = nil, {[2]=w.source}
    failed(w:run(w.executor, w:job()), 'selection_ambiguous'); untouched(w)
end)
test('readback reports missing and nonnumeric actual values without coercion', function(w)
    w.hook = function(event) if event == 'set:after' then w.target.settings.Exposure2012 = 'not numeric' end end
    local r = w:run(w.executor, w:applyJob(w:snapshot(w.executor)))
    failed(r, 'readback_mismatch', true)
    assert(r.readback_mismatches.Exposure2012.actual == 'not numeric')
end)
testRaw('unchanged non-Kelvin or missing WB companion is never guessed', function(w)
    w.source.settings.Tint = nil
    local s = w:snapshot(w.executor)
    failed(w:run(w.executor, w:applyJob(s, {Temp=6000})), 'param_unavailable'); untouched(w)
end)
test('P1 review: owned copy edit during guard AFTER the final compared getValue is not overwritten', function(w)
    local first = w:run(w.executor, w:applyJob(w:snapshot(w.executor)))
    assert(first.ok and w.target.settings.Exposure2012 == 1)
    local owned, reads, injected = w.target, 0, false
    local previousWrites, previousCopies = #w.sets, w.copies
    local job = w:applyJob(first.snapshot, {Exposure2012=2})
    w.hook = function(event, value)
        if event == 'get:return:Exposure2012' then
            reads = reads + 1
            if reads == 2 then assert(value == 1) end
        elseif event == 'raw:isVirtualCopy' and reads == 2 and not injected then
            -- The old implementation yielded here AFTER comparing 1, then wrote 2 over .5.
            assert(#w.sets == previousWrites and w.target == owned)
            coroutine.yield('sdk-yield')
            owned.settings.Exposure2012 = .5
            owned.data.editCount = owned.data.editCount + 1
            injected = true
        end
    end
    local r = w:run(w.executor, job)
    assert(injected, 'review schedule must really execute, not pass vacuously')
    failed(r, 'stale_snapshot', false)
    assert(#w.sets == previousWrites and w.copies == previousCopies)
    assert(owned.settings.Exposure2012 == .5 and w.source.settings.Exposure2012 == 0)
    failed(w:run(w.executor, job), 'stale_token')
end)
for _, eventName in ipairs({'clock', 'formatted:copyName', 'raw:path', 'raw:isVirtualCopy',
    'activeCatalog', 'catalogPath', 'module:get', 'target', 'targets'}) do
    test('final slow guard drift is re-read before writing: ' .. eventName, function(w)
        local first = w:run(w.executor, w:applyJob(w:snapshot(w.executor)))
        assert(first.ok)
        local owned, reads, injected = w.target, 0, false
        local previousWrites = #w.sets
        w.hook = function(event)
            if event == 'get:return:Exposure2012' then reads = reads + 1 end
            if reads == 2 and event == eventName and not injected then
                coroutine.yield('sdk-yield')
                owned.settings.Exposure2012 = .5
                owned.data.editCount = owned.data.editCount + 1
                injected = true
            end
        end
        failed(w:run(w.executor, w:applyJob(first.snapshot, {Exposure2012=2})), 'stale_snapshot', false)
        assert(injected and #w.sets == previousWrites and owned.settings.Exposure2012 == .5)
    end)
end
test('final compared value to setValue has no metadata, selection or module SDK calls', function(w)
    local first = w:run(w.executor, w:applyJob(w:snapshot(w.executor)))
    assert(first.ok)
    w.events = {}
    assert(w:run(w.executor, w:applyJob(first.snapshot, {Exposure2012=2})).ok)
    local lastRead, lastSelection
    for i, event in ipairs(w.events) do
        if event == 'get:return:Exposure2012' then lastRead = i end
        if event == 'targets' then lastSelection = i end
        if event == 'set:before' then
            assert(lastRead and lastSelection and lastSelection < lastRead)
            assert(lastRead == i - 1, 'SDK work reopened the final read/write window')
        end
    end
    assert(w.target.settings.Exposure2012 == 2)
end)
for _, mode in ipairs({'primary', 'multi', 'catalog', 'module', 'cancel'}) do
    test('final guard preserves selection and cancellation safety: ' .. mode, function(w)
        local first = w:run(w.executor, w:applyJob(w:snapshot(w.executor)))
        assert(first.ok)
        local reads, injected, previousWrites = 0, false, #w.sets
        w.hook = function(event)
            if event == 'get:return:Exposure2012' then reads = reads + 1 end
            if reads ~= 2 or event ~= 'raw:isVirtualCopy' or injected then return end
            coroutine.yield('sdk-yield'); injected = true
            if mode == 'primary' then w.target, w.selected = w.other, {w.other}
            elseif mode == 'multi' then w.selected = {w.target, w.other}
            elseif mode == 'catalog' then w.catalog.path = '/catalog/elsewhere.lrcat'
            elseif mode == 'module' then w.module = 'library'
            else w.alive = false end
        end
        local r = w:run(w.executor, w:applyJob(first.snapshot, {Exposure2012=2}))
        assert(injected and not r.ok and not r.may_have_written and #w.sets == previousWrites)
    end)
end
testRaw('review fix preserves Exposure2012/Highlights2012 and Temperature keys on owned RAW', function(w)
    local r = w:run(w.executor, w:applyJob(w:emptyWork(),
        {Exposure2012=1, Highlights2012=-20, Temp=6000}))
    assert(r.ok)
    local keys = {}
    for _, item in ipairs(w.sets) do keys[item.key] = true end
    assert(keys.Exposure2012 and keys.Highlights2012 and keys.Temperature and keys.Tint)
    assert(not keys.Exposure and not keys.Highlights and not keys.Temp)
end)
for _, mode in ipairs({'drift', 'missing', 'cancel'}) do
    test('last controller sample refuses ' .. mode .. ' without an owned-copy write', function(w)
        local first = w:run(w.executor, w:applyJob(w:snapshot(w.executor)))
        assert(first.ok)
        local reads, previousWrites = 0, #w.sets
        w.hook = function(event)
            if event ~= 'get:Exposure2012' then return end
            reads = reads + 1
            if reads ~= 3 then return end
            if mode == 'drift' then w.target.settings.Exposure2012 = .5
            elseif mode == 'missing' then w.nilController = 'Exposure2012'
            else w.alive = false end
        end
        local code = mode == 'drift' and 'stale_snapshot' or mode == 'missing' and 'param_unavailable' or 'cancelled'
        failed(w:run(w.executor, w:applyJob(first.snapshot, {Exposure2012=2})), code, false)
        assert(reads == 3 and #w.sets == previousWrites)
    end)
end
test('P1 guard race on a later field preserves the already-written partial result', function(w)
    local first = w:run(w.executor, w:applyJob(w:snapshot(w.executor)))
    assert(first.ok)
    local reads, injected, previousWrites = 0, false, #w.sets
    w.hook = function(event)
        if event == 'get:return:Highlights2012' then reads = reads + 1 end
        if event == 'raw:isVirtualCopy' and reads == 2 and not injected then
            coroutine.yield('sdk-yield')
            w.target.settings.Highlights2012 = -5
            w.target.data.editCount = w.target.data.editCount + 1
            injected = true
        end
    end
    failed(w:run(w.executor, w:applyJob(first.snapshot, {Exposure2012=2, Highlights2012=-20})), 'stale_snapshot', true)
    assert(injected and #w.sets == previousWrites + 1)
    assert(w.target.settings.Exposure2012 == 2 and w.target.settings.Highlights2012 == -5)
end)
testRaw('RAW WB companion pinning does not excuse changes during the final guard', function(w)
    local snapshot = w:emptyWork()
    local reads, injected, previousWrites = 0, false, #w.sets
    w.hook = function(event)
        if event == 'get:return:Tint' then reads = reads + 1 end
        if event == 'raw:isVirtualCopy' and reads == 2 and not injected then
            coroutine.yield('sdk-yield')
            w.target.settings.Tint = 25
            w.target.data.editCount = w.target.data.editCount + 1
            injected = true
        end
    end
    failed(w:run(w.executor, w:applyJob(snapshot, {Temp=6000})), 'stale_snapshot', true)
    assert(injected and #w.sets == previousWrites + 1)
    assert(w.target.settings.Temperature == 6000 and w.target.settings.Tint == 25)
end)
local function selectMany(w, n)
    w.selected = {w.source}
    for i = 2, n do w.selected[i] = w:photo(1000 + i, '/photos/selected-' .. i .. '.CR3') end
end
local function sidecar(w, job) return w:run(w.executor, job or w:job('sidecar_snapshot')) end
local function readonly(w)
    untouched(w)
    assert(w.prepares == 0 and w.module == 'library')
    for _, event in ipairs(w.events) do
        assert(not event:match('^select:') and not event:match('^module:') and not event:match('^create:'))
    end
end
for _, name in ipairs({'保护', '锁定', '勿改', '只读', '留档', 'PROTECTED', 'Locked', 'ReadOnly', 'Do-Not-Edit'}) do
    for _, position in ipairs({1, 5}) do
        testRaw('D4 protected original refuses observation: ' .. name .. ' at ' .. position, function(w)
            selectMany(w, 5)
            w.selected[position].data.copyName = 'archive ' .. name .. ' original'
            local result = sidecar(w)
            failed(result, 'protected_photo')
            assert(result.photos == nil and w.sleeps == 0)
            assert(w.executor.latest == nil and w.executor.counter == 0)
            readonly(w)
        end)
    end
end
for _, eventName in ipairs({'settings', 'raw:metadataStatus', 'sleep'}) do
    for _, protected in ipairs({false, true}) do
        testRaw('D4 original rename across reads: ' .. eventName .. ' protected=' .. tostring(protected), function(w)
            selectMany(w, 5)
            local renamed, injected = w.selected[5], false
            w.hook = function(event, photo)
                if event == eventName and (event == 'sleep' or photo == renamed) and not injected then
                    coroutine.yield('sdk-yield')
                    renamed.data.copyName = protected and 'archive ReadOnly original' or 'renamed original'
                    injected = true
                end
            end
            local result = sidecar(w)
            failed(result, protected and 'protected_photo' or 'snapshot_unstable')
            assert(injected and result.photos == nil)
            assert(w.sleeps == (eventName == 'sleep' and 1 or 0))
            assert(w.executor.latest == nil and w.executor.counter == 0)
            readonly(w)
        end)
    end
end
for _, n in ipairs({1, 5, 100}) do
    testRaw('D4 exact selection and detached full settings: ' .. n, function(w)
        selectMany(w, n)
        w.sharedSettings = true
        local reads = {}
        w.hook = function(event, photo)
            if event == 'settings' then reads[photo] = (reads[photo] or 0) + 1 end
        end
        local job = w:job('sidecar_snapshot'); job.path = w.selected[n].data.path
        local result = sidecar(w, job)
        assert(result.ok, result.code)
        assert(#result.photos == n and result.primary_photo_id == '10')
        assert(result.instance_id == 'instance-A' and result.may_have_written == false)
        assert(result.snapshot == nil and w.executor.latest == nil and w.executor.counter == 0)
        assert(w.sleeps == 1 and w.time == .05)
        for i, p in ipairs(result.photos) do
            assert(reads[w.selected[i]] == 2 and p.photo_id == tostring(w.selected[i].localIdentifier))
            assert(p.catalog_id == w.catalog.path and not p.is_virtual_copy and p.metadata_status == 'unknown')
            assert(eq(p.settings, w.selected[i].settings))
            p.settings.Nested.masks[1].amount = 88
            assert(w.selected[i].settings.Nested.masks[1].amount == 7)
        end
        readonly(w)
    end)
end
for _, mode in ipairs({'selection', 'primary', 'catalog', 'catalog-object', 'settings', 'path',
    'id', 'no-selection', 'no-catalog', 'foreign-photo', 'virtual'}) do
    testRaw('D4 full selection drift: ' .. mode, function(w)
        selectMany(w, 5); w.sharedSettings = true
        w.hook = function(event)
            if event ~= 'sleep' then return end
            if mode == 'selection' then w.selected[5] = w.other
            elseif mode == 'primary' then w.target = w.selected[5]
            elseif mode == 'catalog' then w.catalog.path = '/other.lrcat'
            elseif mode == 'catalog-object' then w.active = clone(w.catalog)
            elseif mode == 'settings' then w.selected[5].settings.Nested.masks[1].amount = 9
            elseif mode == 'path' then w.selected[5].data.path = '/photos/moved.nef'
            elseif mode == 'id' then w.selected[5].localIdentifier = 9999
            elseif mode == 'no-selection' then w.target, w.selected = nil, {}
            elseif mode == 'no-catalog' then w.active = nil
            elseif mode == 'foreign-photo' then w.selected[5].catalog = {}
            else w.selected[5].data.isVirtualCopy = true end
        end
        local result = sidecar(w)
        assert(not result.ok and not result.may_have_written)
        assert(result.code == 'snapshot_unstable' or result.code == 'snapshot_invalid', result.code)
        readonly(w)
    end)
end
for _, eventName in ipairs({'settings', 'raw:path', 'raw:metadataStatus', 'raw:isVirtualCopy'}) do
    testRaw('D4 selection drift inside late getter: ' .. eventName, function(w)
        selectMany(w, 5)
        local injected = false
        w.hook = function(event, photo)
            if event == eventName and photo == w.selected[5] and not injected then
                injected = true; w.selected[2] = w.other; coroutine.yield('sdk-yield')
            end
        end
        failed(sidecar(w), 'snapshot_unstable'); assert(injected); readonly(w)
    end)
end
for _, mode in ipairs({'empty', 'over', 'sparse', 'duplicate', 'no-primary', 'unselected-primary',
    'virtual', 'jpeg', 'dng', 'format', 'foreign-catalog', 'duplicate-path'}) do
    testRaw('D4 rejects invalid selection: ' .. mode, function(w)
        selectMany(w, 5)
        if mode == 'empty' then w.target, w.selected = nil, {}
        elseif mode == 'over' then selectMany(w, 101)
        elseif mode == 'sparse' then w.selected[2] = nil
        elseif mode == 'duplicate' then w.selected[5] = w.selected[2]
        elseif mode == 'no-primary' then w.target = nil
        elseif mode == 'unselected-primary' then w.target = w.other
        elseif mode == 'virtual' then w.selected[5].data.isVirtualCopy = true
        elseif mode == 'jpeg' then w.selected[5].data.path = '/photos/a.jpg'
        elseif mode == 'dng' then w.selected[5].data.path = '/photos/a.dng'
        elseif mode == 'format' then w.selected[5].data.fileFormat = 'JPEG'
        elseif mode == 'foreign-catalog' then w.selected[5].catalog = {}
        else w.selected[5].data.path = w.source.data.path end
        local result = sidecar(w)
        assert(not result.ok and not result.may_have_written, mode); readonly(w)
    end)
end
testRaw('D4 nonselected request path never finds or selects a photo', function(w)
    selectMany(w, 5)
    local job = w:job('sidecar_snapshot'); job.path = w.other.data.path
    failed(sidecar(w, job), 'target_mismatch'); readonly(w)
end)
for _, spec in ipairs({{'nil', nil, 'unknown'}, {'throw', nil, 'unknown'}, {'empty', '', 'unknown'},
    {'boolean', true, 'unknown'}, {'number', 1, 'unknown'}, {'object', {}, 'unknown'},
    {'unverified', 'future SDK value', 'future SDK value'}, {'spaces', '  ', '  '},
    {'80', string.rep('x', 80), string.rep('x', 80)}, {'81', string.rep('x', 81), 'unknown'},
    {'unicode80', string.rep('中', 80), string.rep('中', 80)},
    {'unicode81', string.rep('中', 81), 'unknown'}, {'invalid-utf8', string.char(255), 'unknown'}}) do
    testRaw('D4 metadata status is opaque: ' .. spec[1], function(w)
        w.source.data.metadataStatus = spec[2]
        w.yieldEvents = {['raw:metadataStatus']=true}
        if spec[1] == 'throw' then
            w.hook = function(event) if event == 'raw:metadataStatus' then error('private error') end end
        end
        local result = sidecar(w); assert(result.ok, result.code)
        assert(result.photos[1].metadata_status == spec[3]); readonly(w)
    end)
end
for _, mode in ipairs({'nan', 'infinity', 'function', 'cycle', 'sparse', 'mixed', 'depth'}) do
    testRaw('D4 settings rejects non-JSON instead of truncating: ' .. mode, function(w)
        local s = w.source.settings
        if mode == 'nan' then s.Bad = 0/0
        elseif mode == 'infinity' then s.Bad = math.huge
        elseif mode == 'function' then s.Bad = function() end
        elseif mode == 'cycle' then s.Bad = s
        elseif mode == 'sparse' then s.Bad = {[2]=1}
        elseif mode == 'mixed' then s.Bad = {[1]=1, key=2}
        else for _ = 1, 40 do s.Bad = {}; s = s.Bad end end
        failed(sidecar(w), 'snapshot_invalid'); readonly(w)
    end)
end
testRaw('D4 reordered selection is the same set and preserves original output order', function(w)
    selectMany(w, 5)
    w.hook = function(event)
        if event == 'sleep' then w.selected[2], w.selected[5] = w.selected[5], w.selected[2] end
    end
    local result = sidecar(w); assert(result.ok, result.code)
    assert(result.photos[2].photo_id == '1002' and result.photos[5].photo_id == '1005'); readonly(w)
end)
testRaw('D4 cancellation during optional status read is not swallowed', function(w)
    w.hook = function(event) if event == 'raw:metadataStatus' then w.alive = false end end
    failed(sidecar(w), 'cancelled'); readonly(w)
end)
testRaw('D4 success and failure preserve the original snapshot token', function(w)
    local before = w:snapshot(w.executor)
    local latest, counter = w.executor.latest, w.executor.counter
    assert(sidecar(w).ok)
    w.source.data.isVirtualCopy = true
    failed(sidecar(w), 'snapshot_invalid')
    w.source.data.isVirtualCopy = false
    assert(w.executor.latest == latest and w.executor.counter == counter)
    assert(w:run(w.executor, w:applyJob(before, {Exposure2012=0})).ok)
end)
for _, key in ipairs({'params', 'target', 'expected_token', 'directory', 'output_path', 'extra'}) do
    testRaw('D4 job rejects extra input key: ' .. key, function(w)
        local job = w:job('sidecar_snapshot'); job[key] = {}
        failed(sidecar(w, job), 'invalid_job'); readonly(w)
    end)
end
for _, mode in ipairs({'revision', 'copy-name', 'empty-container'}) do
    testRaw('D4 double snapshot compares weak revision and exact JSON shape: ' .. mode, function(w)
        selectMany(w, 5); w.sharedSettings = true -- Preserve JSON tags in the SDK fixture.
        w.selected[5].settings.Empty = {}
        w.hook = function(event)
            if event ~= 'sleep' then return end
            if mode == 'revision' then w.selected[5].data.editCount = 2
            elseif mode == 'copy-name' then w.selected[5].data.copyName = 'changed'
            else w.selected[5].settings.Empty = require('Json').array() end
        end
        failed(sidecar(w), 'snapshot_unstable'); readonly(w)
    end)
end
testRaw('D4 full JSON null and empty array are preserved', function(w)
    w.sharedSettings = true
    w.source.settings.Null, w.source.settings.Array = require('Json').null, require('Json').array()
    local result = sidecar(w); assert(result.ok, result.code)
    assert(result.photos[1].settings.Null == require('Json').null)
    assert(require('Json').isArray(result.photos[1].settings.Array)); readonly(w)
end)
local function probeJob(w)
    local job = w:job('snapshot_probe')
    job.target = {catalog_id=w.catalog.path, photo_id=tostring(w.source.localIdentifier), path=job.path}
    return job
end
local function probeMembers(w)
    for _, name in ipairs(Bridge.snapshotProbeMethods) do
        w.source[name] = function() error('mutator or undocumented member must never be called') end
    end
    for _, name in ipairs(Bridge.snapshotProbeObservations) do
        w.source[name] = function() error('observed non-method must never be called') end
    end
    function w.source:getDevelopSnapshots(...)
        assert(select('#', ...) == 0)
        w:event('snapshots:get')
        w.snapshotCalls = (w.snapshotCalls or 0) + 1
        return {{snapshotID='42', name='manual', id_global='uuid-42'}}
    end
end
local function probeReadonly(w, result)
    untouched(w)
    assert(w.prepares == 0 and w.module == 'library')
    assert(w.executor.latest == nil and w.executor.counter == 0)
    assert(result.may_have_written == false)
    if result.probe then
        assert(result.probe.mutation_performed == false and result.probe.content_verified == false)
    end
end
test('D9 capability observation calls only zero-argument getter and never verifies content', function(w)
    probeMembers(w)
    local job = probeJob(w)
    local result = w:run(w.executor, job)
    assert(result.ok and result.code == 'ok' and result.probe.phase == 'capability')
    assert(eq(result.probe.target, job.target) and eq(result.probe.settings, w.source.settings))
    for _, name in ipairs(Bridge.snapshotProbeMethods) do assert(result.probe.members[name] == 'function') end
    for _, name in ipairs(Bridge.snapshotProbeObservations) do assert(result.probe.members[name] == 'function') end
    assert(result.probe.gate_version == 2)
    assert(result.probe.listing.return_count == 1 and result.probe.listing.types[1] == 'table')
    assert(result.probe.listing.values[1][1].name == 'manual' and w.snapshotCalls == 1)
    result.probe.settings.Nested.masks[1].amount = 99
    assert(w.source.settings.Nested.masks[1].amount == 7)
    probeReadonly(w, result)
end)
for _, name in ipairs(Bridge.snapshotProbeMethods) do
    test('D9 missing candidate member is evidence, not a guessed signature: ' .. name, function(w)
        probeMembers(w); w.source[name] = nil
        local result = w:run(w.executor, probeJob(w))
        failed(result, 'snapshot_api_unavailable')
        assert(result.probe.members[name] == 'nil')
        assert(result.probe.listing.status == (name == 'getDevelopSnapshots' and 'not_callable' or 'returned'))
        assert((w.snapshotCalls or 0) == (name == 'getDevelopSnapshots' and 0 or 1))
        probeReadonly(w, result)
    end)
end
for _, value in ipairs({false, 7, 'parameter-name', {}}) do
    test('D9 A2 observed non-method member type never fails the probe: ' .. type(value), function(w)
        probeMembers(w); w.source.snapshotName = value
        local result = w:run(w.executor, probeJob(w))
        assert(result.ok and result.code == 'ok', result.code)
        assert(result.probe.members.snapshotName == type(value))
        assert(result.probe.listing.status == 'returned' and w.snapshotCalls == 1)
        probeReadonly(w, result)
    end)
end
test('D9 A2 observed member lookup error is recorded evidence, not a failure', function(w)
    probeMembers(w); w.source.snapshotName = nil
    setmetatable(w.source, {__index=function(_, name)
        if name == 'snapshotName' then error('SECRET SDK internals') end
    end})
    local result = w:run(w.executor, probeJob(w))
    assert(result.ok and result.code == 'ok', result.code)
    assert(result.probe.members.snapshotName == 'lookup_error' and w.snapshotCalls == 1)
    assert(not require('Json').encode(result):find('SECRET', 1, true)); probeReadonly(w, result)
end)
test('D9 A2 gate member lookup error still fails with the fixed code', function(w)
    probeMembers(w); w.source.createDevelopSnapshot = nil
    setmetatable(w.source, {__index=function(_, name)
        if name == 'createDevelopSnapshot' then error('SECRET SDK internals') end
    end})
    local result = w:run(w.executor, probeJob(w))
    failed(result, 'snapshot_probe_failed')
    assert(result.probe.members.createDevelopSnapshot == 'lookup_error' and w.snapshotCalls == 1)
    assert(not require('Json').encode(result):find('SECRET', 1, true)); probeReadonly(w, result)
end)
test('D9 getter exception has no fabricated returns or exposed exception and is not retried', function(w)
    probeMembers(w)
    w.source.getDevelopSnapshots = function()
        w.snapshotCalls = (w.snapshotCalls or 0) + 1; error('SECRET SDK path')
    end
    local result = w:run(w.executor, probeJob(w))
    failed(result, 'snapshot_probe_failed')
    assert(result.probe.listing.status == 'call_error' and result.probe.listing.return_count == 0)
    assert(#result.probe.listing.values == 0 and w.snapshotCalls == 1)
    assert(not require('Json').encode(result):find('SECRET', 1, true)); probeReadonly(w, result)
end)
test('D9 nil false and trailing nil return values remain distinct', function(w)
    probeMembers(w)
    w.source.getDevelopSnapshots = function() return nil, false, 1, '', {}, nil end
    local result = w:run(w.executor, probeJob(w))
    local listing = result.probe.listing
    assert(result.ok and listing.return_count == 6)
    assert(eq(listing.types, {'nil', 'boolean', 'number', 'string', 'table', 'nil'}))
    assert(listing.values[1] == require('Json').null and listing.values[2] == false)
    assert(listing.values[6] == require('Json').null); probeReadonly(w, result)
end)
test('D9 zero returns are not an empty table or explicit nil', function(w)
    probeMembers(w); w.source.getDevelopSnapshots = function() end
    local result = w:run(w.executor, probeJob(w))
    assert(result.ok and result.probe.listing.return_count == 0)
    assert(require('Json').isArray(result.probe.listing.values)); probeReadonly(w, result)
end)
for _, key in ipairs({'catalog_id', 'photo_id', 'path'}) do
    test('D9 precise target drift rejects before getter: ' .. key, function(w)
        probeMembers(w); local job = probeJob(w); job.target[key] = 'other'
        local result = w:run(w.executor, job)
        failed(result, 'target_mismatch'); assert(w.snapshotCalls == nil); probeReadonly(w, result)
    end)
end
for _, key in ipairs({'params', 'expected_token', 'workflow', 'mask', 'extra'}) do
    test('D9 capability command rejects mutation fields: ' .. key, function(w)
        probeMembers(w); local job = probeJob(w); job[key] = {}
        local result = w:run(w.executor, job)
        failed(result, 'invalid_job'); assert(w.snapshotCalls == nil); probeReadonly(w, result)
    end)
end
test('D9 primary user catalog is refused even in direct Lua execution', function(w)
    probeMembers(w); w.catalog.path = '/tmp/test/Pictures/Lightroom/Lightroom Catalog.lrcat'
    local result = w:run(w.executor, probeJob(w)); failed(result, 'invalid_job')
    assert(w.snapshotCalls == nil); probeReadonly(w, result)
end)
for _, mode in ipairs({'cancel', 'selection', 'catalog', 'multi'}) do
    test('D9 getter yielding cannot hide context changes: ' .. mode, function(w)
        probeMembers(w); w.yieldEvents = {['snapshots:get']=true}
        w.hook = function(event)
            if event ~= 'snapshots:get' then return end
            if mode == 'cancel' then w.alive = false
            elseif mode == 'catalog' then w.catalog.path = '/catalog/other.lrcat'
            elseif mode == 'multi' then w.selected = {w.source, w.other}
            else w.target, w.selected = w.other, {w.other} end
        end
        local result = w:run(w.executor, probeJob(w))
        failed(result, mode == 'cancel' and 'cancelled' or mode == 'multi' and 'multiple_selection' or 'target_mismatch')
        probeReadonly(w, result)
    end)
end
test('D9 fresh capability observation consumes old Apply token without issuing one', function(w)
    probeMembers(w); local old = w:snapshot(w.executor)
    local counter = w.executor.counter
    assert(w:run(w.executor, probeJob(w)).ok and w.executor.latest == nil)
    assert(w.executor.counter == counter)
    failed(w:run(w.executor, w:applyJob(old)), 'stale_token'); untouched(w)
end)
for _, mode in ipairs({'too-many', 'handle', 'oversize'}) do
    test('D9 unsupported results fail closed without truncation: ' .. mode, function(w)
        probeMembers(w)
        w.source.getDevelopSnapshots = function()
            if mode == 'too-many' then return 1,2,3,4,5,6,7,8,9 end
            if mode == 'handle' then return function() end end
            return string.rep('x', 1024 * 1024)
        end
        local result = w:run(w.executor, probeJob(w)); failed(result, 'result_invalid')
        assert(result.probe == nil); probeReadonly(w, result)
    end)
end
test('D9 getter member lookup is performed once and never repeated after its guard', function(w)
    probeMembers(w)
    local getter, lookups = w.source.getDevelopSnapshots, 0
    w.source.getDevelopSnapshots = nil
    setmetatable(w.source, {__index=function(_, name)
        if name == 'getDevelopSnapshots' then
            lookups = lookups + 1
            if lookups > 1 then w.alive = false end
            return getter
        end
    end})
    local result = w:run(w.executor, probeJob(w))
    assert(result.ok and lookups == 1 and w.snapshotCalls == 1); probeReadonly(w, result)
end)
test('D9 return tables detach before any following yielding identity guard', function(w)
    probeMembers(w)
    local shared, returned = {{name='original', snapshotID='42'}}, false
    w.source.getDevelopSnapshots = function() returned = true; return shared end
    w.hook = function(event)
        if returned and event == 'activeCatalog' then shared[1].name = 'mutated later' end
    end
    local result = w:run(w.executor, probeJob(w))
    assert(result.ok and shared[1].name == 'mutated later')
    assert(result.probe.listing.values[1][1].name == 'original'); probeReadonly(w, result)
end)
for _, field in ipairs({'listing', 'settings'}) do
    test('D9 opaque proxy is rejected instead of erasing its metatable: ' .. field, function(w)
        probeMembers(w)
        local proxy = setmetatable({}, {__index={hidden='not JSON'}})
        if field == 'listing' then w.source.getDevelopSnapshots = function() return proxy end
        else w.source.getDevelopSettings = function() return proxy end end
        local result = w:run(w.executor, probeJob(w)); failed(result, 'result_invalid')
        assert(result.probe == nil); probeReadonly(w, result)
    end)
end
-- Controller-copy policy is evaluated before preflight, including workflow clones.
local function policyJob(w, snapshot, mode, values)
    local job = w:applyJob(snapshot, values or {Exposure2012=1})
    if mode ~= 'apply' then
        job.action = 'work_apply'
        job.workflow = {mode=mode, session_id='session-1', candidate_id='a', version=1}
    end
    return job
end
local function policyRejected(w, job, code)
    local counter = w.executor.counter
    local r = w:run(w.executor, job)
    failed(r, code)
    untouched(w)
    assert(w.prepares == 0 and w.module == 'library' and w.executor.latest == nil)
    assert(w.executor.counter == counter and r.snapshot == nil and r.evidence == nil)
    for _, event in ipairs(w.events) do
        assert(not event:match('^select:') and not event:match('^create:')
            and not event:match('^set:') and not event:match('^metadata:') and event ~= 'module:switch')
    end
    for _, name in ipairs(w.imports) do
        assert(name ~= 'LrDevelopController' and name ~= 'LrApplicationView', 'policy must precede preflight')
    end
    if code == 'cancelled' then w.alive = true end
    failed(w:run(w.executor, job), 'stale_token')
end
for _, mode in ipairs({'apply', 'work', 'version'}) do
    for _, spec in ipairs({{'RAW', '.tif'}, {'DNG', '.jpg'}, {'TIFF', '.NeF'},
        {'JPEG', '.CR3'}, {'PNG', '.DnG'}, {'', '.nef'}, {false, '.cr3'}}) do
        test('RAW policy format/extension cannot disguise source: ' .. mode .. '/' .. tostring(spec[1]) .. spec[2], function(w)
            w.source.data.fileFormat, w.source.data.path = spec[1], '/photos/disguised' .. spec[2]
            local s = w:snapshot(w.executor)
            w.sdk.LrDevelopController, w.catalog.createVirtualCopies = nil, nil
            policyRejected(w, policyJob(w, s, mode), 'raw_vc_controller_write_blocked')
        end)
    end
    for _, spec in ipairs({{'missing'}, {'empty', ''}, {'boolean', false}, {'number', 7},
        {'table', {}}, {'future', 'FUTURE'}, {'lowercase', 'raw'}}) do
        test('unknown format fails closed before preflight: ' .. mode .. '/' .. spec[1], function(w)
            w.source.data.fileFormat = spec[2]
            local s = w:snapshot(w.executor)
            policyRejected(w, policyJob(w, s, mode), 'snapshot_invalid')
        end)
    end
    testRaw('format SDK exception keeps sdk_error: ' .. mode, function(w)
        local s = w:snapshot(w.executor)
        local reads = 0
        w.hook = function(event)
            if event == 'raw:fileFormat' then
                reads = reads + 1; coroutine.yield('sdk-yield'); error('private format SDK failure')
            end
        end
        policyRejected(w, policyJob(w, s, mode), 'sdk_error')
        assert(reads == 1)
    end)
    for _, kind in ipairs({'raw', 'rgb'}) do
        for _, drift in ipairs({'selection', 'multi', 'catalog', 'path', 'rename', 'protected', 'ttl', 'cancel'}) do
            test('format read rechecks guard and TTL: ' .. mode .. '/' .. kind .. '/' .. drift, function(w)
                if kind == 'raw' then w.source.data.fileFormat, w.source.data.path = 'RAW', '/photos/a.nef' end
                local s = w:snapshot(w.executor)
                local issuedAt, reads = w.executor.latest.issuedAt, 0
                local original = w.source.getRawMetadata
                function w.source:getRawMetadata(key)
                    local value = original(self, key)
                    if key == 'fileFormat' then
                        reads = reads + 1; coroutine.yield('sdk-yield')
                        if drift == 'selection' then w.target, w.selected = w.other, {w.other}
                        elseif drift == 'multi' then w.selected = {w.source, w.other}
                        elseif drift == 'catalog' then w.catalog.path = '/catalog/other.lrcat'
                        elseif drift == 'path' then self.data.path = '/photos/moved.tif'
                        elseif drift == 'rename' then self.data.copyName = 'ordinary rename'
                        elseif drift == 'protected' then self.data.copyName = 'ReadOnly'
                        elseif drift == 'ttl' then w.time = issuedAt + 30
                        else w.alive = false end
                    end
                    return value -- Metadata captured before the yield is not sufficient.
                end
                local code = drift == 'ttl' and 'token_expired' or drift == 'cancel' and 'cancelled'
                    or drift == 'multi' and 'multiple_selection' or 'target_mismatch'
                local j = policyJob(w, s, mode)
                policyRejected(w, j, code)
                assert(reads == 1)
            end)
        end
    end
end
for _, format in ipairs({'JPG', 'JPEG', 'TIFF', 'PSD', 'PNG', 'HEIC', 'AVIF'}) do
    test('explicit supported RGB metadata preserves synthetic controller flow: ' .. format, function(w)
        w.source.data.fileFormat = format
        w.source.data.path = '/photos/synthetic.' .. format:lower()
        local r = w:run(w.executor, w:applyJob(w:snapshot(w.executor)))
        assert(r.ok and #w.sets == 1 and w.copies == 1 and w.target.data.fileFormat == format, r.code)
    end)
end
for _, name in ipairs({'保护', '锁定', '勿改', '只读', '留档', 'PROTECTED', 'Locked', 'ReadOnly', 'Do-Not-Edit'}) do
    testRaw('RAW protected source refuses apply before policy/prepare: ' .. name, function(w)
        w.source.data.copyName = 'archive ' .. name
        policyRejected(w, w:applyJob(w:snapshot(w.executor)), 'protected_photo')
    end)
end
for _, mode in ipairs({'apply', 'work', 'version', 'replay'}) do
    for _, patch in ipairs({'empty', 'same-value'}) do
        -- replay with nonempty params is invalid schema, covered by test_workflow.
        if mode ~= 'replay' or patch == 'empty' then
            testRaw('no controller writes require no format probe: ' .. mode .. '/' .. patch, function(w)
                local s = w:snapshot(w.executor)
                w.hook = function(event) assert(event ~= 'raw:fileFormat', 'empty writes must not probe format') end
                local j = policyJob(w, s, mode, patch == 'empty' and {} or {Exposure2012=0, Temp=5500, Tint=10})
                local r = w:run(w.executor, j)
                assert(r.ok, r.code)
                assert(w.copies == (mode == 'apply' and 0 or 1))
                assert(w.prepares == (mode == 'apply' and 0 or 1))
                assert(#w.sets == (mode == 'version' and 1 or 0))
                failed(w:run(w.executor, j), 'stale_token')
            end)
        end
    end
end
-- Independent controller/catalog model: automatic host tracking ends two seconds
-- after the single setter while the SAME executor coroutine remains alive.
-- No tracking configuration, tracking start/stop or undocumented SDK calls exist.
local function automaticTracking(w)
    local photo = w.target
    local state = {controller=clone(photo.settings), before=clone(photo.settings), samples=0, waits=0}
    w.sdk.LrDevelopController = setmetatable({
        getValue=function(key)
            assert(w.target == photo and w.module == 'develop')
            w:event('get:' .. key)
            local value = state.controller[key]
            w:event('get:return:' .. key, value)
            return value
        end,
        setValue=function(key, value)
            assert(not state.started, 'setter must not retry to force catalog convergence')
            assert(w.alive and w.target == photo and photo.data.isVirtualCopy and w.sdkDepth > 0)
            state.thread, state.started = coroutine.running(), w.time
            assert(state.thread and coroutine.status(state.thread) == 'running')
            w.sets[#w.sets+1] = {key=key, value=value, photo=photo}
            w:event('set:before', key)
            state.controller[key] = value
            assert(photo.settings[key] ~= value, 'controller must be independent of catalog')
            w:event('set:after', key)
        end,
    }, {__index=function(_, key) error('unavailable SDK tracking member: ' .. key) end})
    w.hook = function(event)
        if not state.started then return end
        assert(w.alive and coroutine.running() == state.thread and coroutine.status(state.thread) == 'running')
        if event == 'sleep' and not state.committed then
            state.waits = state.waits + 1
            if w.time - state.started >= 2 then
                state.committed = w.time
                photo.settings = clone(state.controller)
                photo.data.editCount = photo.data.editCount + 1
                photo.data.lastEditTime = w.time
            end
        elseif event == 'settings' and not state.committed then
            state.samples = state.samples + 1
            assert(eq(photo.settings, state.before))
        end
    end
    return state
end
for _, mode in ipairs({'apply', 'continue'}) do
    testRaw('automatic 2s tracking preserves live owned RAW executor and one setter: ' .. mode, function(w)
        local s = w:emptyWork()
        local state = automaticTracking(w)
        local j = policyJob(w, s, mode)
        local r = w:run(w.executor, j)
        assert(r.ok and r.sdk_verified and r.snapshot.photo_id == s.photo_id, r.code)
        assert(state.committed and state.committed - state.started >= 2 and w.time - state.started < 4)
        assert(state.samples >= 39 and state.waits >= 40 and coroutine.status(state.thread) == 'dead')
        assert(#w.sets == 1 and w.copies == 1 and r.snapshot.params.Exposure2012 == 1)
        assert(w.source.settings.Exposure2012 == 0 and state.controller.Exposure2012 == 1)
        failed(w:run(w.executor, j), 'stale_token')
    end)
    testRaw('automatic 2s tracking cannot extend near-30s RAW token TTL: ' .. mode, function(w)
        local s = w:emptyWork()
        local issuedAt = w.executor.latest.issuedAt
        w.time = issuedAt + 28
        local state = automaticTracking(w)
        local j = policyJob(w, s, mode)
        local r = w:run(w.executor, j)
        failed(r, 'token_expired', true)
        assert(state.started and not state.committed and w.time - state.started < 2)
        assert(w.time >= issuedAt + 30 and w.time < issuedAt + 30.051)
        assert(#w.sets == 1 and w.copies == 1 and w.executor.latest == nil)
        assert(coroutine.status(state.thread) == 'dead' and w.target.settings.Exposure2012 == 0)
        failed(w:run(w.executor, j), 'stale_token')
    end)
end
for _, delay in ipairs({2, 2.25, 3.8}) do
    testRaw('non-goal drift after ' .. delay .. 's cannot be hidden by extended RAW readback budget', function(w)
        local s = w:emptyWork()
        local committed = delayedCatalog(w, 3.9)
        local prior, injected = w.hook, false
        w.hook = function(event, photo)
            prior(event, photo)
            if event == 'sleep' and committed() and w.time - committed() >= delay and not injected then
                injected = true
                -- Publish unrelated drift in the catalog view while the goal is still pending.
                local getSettings = w.target.getDevelopSettings
                function w.target:getDevelopSettings()
                    local value = getSettings(self)
                    value.Nested.masks[1].amount = 99
                    return value
                end
            end
        end
        local j = w:applyJob(s)
        failed(w:run(w.executor, j), 'snapshot_unstable', true)
        assert(injected and w.time - committed() >= delay and w.time - committed() < delay + .051)
        assert(#w.sets == 1 and w.copies == 1 and w.executor.latest == nil)
        failed(w:run(w.executor, j), 'stale_token')
    end)
end
for _, drift in ipairs({'settings', 'selection', 'module', 'protected', 'ttl', 'cancel'}) do
    testRaw('final guard remains mandatory after automatic 2s RAW tracking: ' .. drift, function(w)
        local s = w:emptyWork()
        local issuedAt = w.executor.latest.issuedAt
        local state = automaticTracking(w)
        local prior, injected = w.hook, false
        w.hook = function(event, value)
            prior(event, value)
            if not injected and inFrame('readbackFinalize') and event == 'raw:isVirtualCopy' then
                assert(state.committed and w.time - state.started >= 2)
                injected = true; coroutine.yield('sdk-yield')
                if drift == 'settings' then w.target.settings.Nested.masks[1].amount = 99
                elseif drift == 'selection' then w.target, w.selected = w.other, {w.other}
                elseif drift == 'module' then w.module = 'library'
                elseif drift == 'protected' then w.target.data.copyName = 'ReadOnly'
                elseif drift == 'ttl' then w.time = issuedAt + 30
                else w.alive = false end
            end
        end
        local j = w:applyJob(s)
        local code = drift == 'ttl' and 'token_expired' or drift == 'cancel' and 'cancelled'
            or drift == 'module' and 'module_not_ready' or 'snapshot_unstable'
        failed(w:run(w.executor, j), code, true)
        assert(injected and #w.sets == 1 and w.copies == 1 and w.executor.latest == nil)
        assert(coroutine.status(state.thread) == 'dead')
        w.alive, w.hook = true, nil
        failed(w:run(w.executor, j), 'stale_token')
    end)
end
-- D30: reuse the WIP's deterministic retarget-window model, not a claim about
-- SDK internals. The ordinary flow has three post-select SETTLE yields; lag=4
-- drops both controller writes, lag=1 accepts them. Equal clone/master values
-- cannot identify the controller target. SDK automatic tracking is NOT a
-- readiness contract. This synthetic TIFF fixture is not real RAW/JPG evidence.
-- The first scenario flips ONLY for the scoped photo-addressed candidate; the
-- default-route loss remains covered. Host persistence is still unverified.
-- Original receipt: accept-20261115/evidence/call_develop_022930.json.
local function retargetWindow(w, lag)
    -- The controller's implicit target starts on the source photo and follows
    -- the selection only after `lag` sleeps measured from the cross-photo
    -- switch; a setter addressed at the outgoing photo inside that window is
    -- discarded in this model. T4 target loss motivates it; this is not proof
    -- of the SDK's internals or an exhaustive audit of every catalog photo.
    w.controllerTarget = w.source
    local origSleep = w.sdk.LrTasks.sleep
    w.sdk.LrTasks.sleep = function(seconds)
        origSleep(seconds)
        if w.controllerLag then
            w.controllerLag = w.controllerLag - 1
            if w.controllerLag <= 0 then w.controllerTarget, w.controllerLag = w.target, nil end
        end
    end
    local prior = w.hook
    w.hook = function(event, photo)
        if event == 'select:after' and (type(photo) == 'table' or type(photo) == 'userdata')
            and photo ~= w.controllerTarget then
            w.controllerLag = lag
        end
        if prior then return prior(event, photo) end
    end
    w.sdk.LrDevelopController = {
        getValue=function(key)
            assert(w.module == 'develop', 'controller requires Develop')
            w:event('get:' .. key)
            if w.nilController == key then return nil end
            local value = w.controllerTarget.settings[key]
            w:event('get:return:' .. key, value)
            return value
        end,
        setValue=function(key, value)
            assert(w.module == 'develop' and #w.selected == 1 and w.alive)
            assert(type(value) == 'number' and key ~= 'Temp')
            local dropped = w.controllerTarget ~= w.target
            w.sets[#w.sets + 1] = {key=key, value=value, photo=w.controllerTarget, dropped=dropped}
            w:event('set:before', key)
            if not dropped then
                w.controllerTarget.settings[key] = value
                if (key == 'Temperature' or key == 'Tint') and not w.ignoreCustom then
                    w.controllerTarget.settings.WhiteBalance = 'Custom'
                end
                w.controllerTarget.data.editCount = w.controllerTarget.data.editCount + 1
                w.controllerTarget.data.lastEditTime = w.time
            end
            w:event('set:after', key)
        end,
    }
end
local function d30Baseline(w)
    -- Every RAW source used by the D30 mechanism model starts from the documented
    -- historical baseline (5450/16, editCount 0), including the §4.3 second photo.
    for _, photo in ipairs({w.source, w.other}) do
        photo.settings.Temperature, photo.settings.Tint = 5450, 16
        photo.data.editCount, photo.data.lastEditTime = 0, 0
    end
    local prior = w.hook
    w.hook = function(event, photo)
        if event == 'create:after' then photo.data.editCount, photo.data.lastEditTime = 0, 0 end
        if prior then prior(event, photo) end
    end
end
local function wbPhotoProbe(w, target, request)
    target = target or w.source
    local preparesBefore = w.prepares
    w.photoWrites, w.gates = w.photoWrites or {}, w.gates or 0
    local function attach(photo)
        function photo:applyDevelopSettings(patch, ...)
            assert(select('#', ...) == 0, 'do not guess plugin/history/auto parameters')
            assert(w.photoGate and self == w.lastCopy and self.data.isVirtualCopy
                and w.prepares == preparesBefore + 1)
            assert(eq(patch, {Temperature=patch.Temperature, Tint=patch.Tint, WhiteBalance='Custom'}))
            assert(type(patch.Temperature) == 'number' and type(patch.Tint) == 'number')
            assert(#w.sets == 0, 'no controller fallback')
            w.photoWrites[#w.photoWrites + 1] = {photo=self, patch=clone(patch)}
            w:event('photo:write', self)
            if w.photoThrow then error('private photo SDK failure') end
            w.pendingPhotoPatch = {photo=self, patch=clone(patch)} -- invisible until commit
        end
    end
    -- Both RAW sources carry the photo-addressed setter; the executor's frozen
    -- scope alone decides which one may be written.
    attach(w.source); attach(w.other)
    local prior = w.hook
    w.hook = function(event, photo)
        if prior then prior(event, photo) end
        if event == 'create:after' then attach(photo) end
    end
    function w.catalog:withWriteAccessDo(label, callback, options)
        assert(label == 'Palantir D30 WB probe')
        assert(eq(options, {timeout=0, asynchronous=false}), 'no waiting or async queue')
        w.gates = w.gates + 1
        w:event('photo:gate', w.lastCopy)
        if w.gateStatus then w.lateCallback = callback; return w.gateStatus end
        w.photoGate = true
        callback()
        if w.repeatCallback then callback() end
        w.photoGate = false
        local pending = w.pendingPhotoPatch
        assert(pending, 'the callback must invoke exactly one patch')
        assert(pending.photo.settings.Temperature == 5450, 'readback cannot rely on in-gate visibility')
        if not w.dropPhoto then
            for key, value in pairs(pending.patch) do
                if w.dropPhotoKey ~= key then pending.photo.settings[key] = value end
            end
            pending.photo.data.editCount = pending.photo.data.editCount + 1
            pending.photo.data.lastEditTime = w.time
        end
        w:event('photo:committed', pending.photo)
        return 'executed'
    end
    local ctx = w.executor.ctx
    ctx.observe = w.probeObserver
    w.probeScope = {catalog_id=w.catalog.path, photo_id=tostring(target.localIdentifier),
        path=target.data.path, request_id=request or 'request-1'}
    w.executor = Bridge.newWbProbe(ctx, w.probeScope)
end
local function wbResult(w, params)
    local job = w:applyJob(w:snapshot(w.executor), params or {Temp=6000, Tint=20})
    if w.probeScope then job.request_id = w.probeScope.request_id end
    return w:run(w.executor, job)
end
local function masterUnchanged(w)
    assert(w.source.settings.Temperature == 5450 and w.source.settings.Tint == 16
        and w.source.settings.WhiteBalance == 'As Shot' and w.source.data.editCount == 0)
    assert(w.source.settings.Nested.masks[1].amount == 7)
end
test('D30 candidate: fresh-VC re-target window no longer swallows the photo-addressed pair', function(w)
    d30Baseline(w); retargetWindow(w, 4); wbPhotoProbe(w)
    local r = wbResult(w)
    assert(r.ok and r.sdk_verified and not r.history_verified and not r.preview_verified, r.code)
    assert(r.snapshot.settings.Temperature == 6000 and r.snapshot.settings.Tint == 20
        and r.snapshot.settings.WhiteBalance == 'Custom' and r.snapshot.editCount == 1)
    assert(#w.sets == 0 and #w.photoWrites == 1 and w.gates == 1)
    assert(w.photoWrites[1].photo == w.lastCopy and eq(r.evidence.master.before, r.evidence.master.after))
    assert(#r.evidence.write_targets == 3)
    for _, target in ipairs(r.evidence.write_targets) do
        assert(target.photo_id == r.snapshot.photo_id and target.is_virtual_copy
            and target.operation == 'applyDevelopSettings')
    end
    masterUnchanged(w)
end)
test('D30: identical default flow persists the WB pair once the re-target completes first', function(w)
    d30Baseline(w); retargetWindow(w, 1)
    local r = wbResult(w)
    assert(r.ok and #w.sets == 2 and not w.sets[1].dropped and not w.sets[2].dropped)
    assert(r.snapshot.settings.Temperature == 6000 and r.snapshot.settings.Tint == 20
        and r.snapshot.settings.WhiteBalance == 'Custom')
    masterUnchanged(w)
end)
test('D30 default route: lost pair stays honest readback_mismatch with no master pollution', function(w)
    d30Baseline(w); retargetWindow(w, 4)
    local r = wbResult(w)
    failed(r, 'readback_mismatch', true)
    assert(eq(r.readback_mismatches, {Temperature={expected=6000, actual=5450},
        Tint={expected=20, actual=16}, WhiteBalance={expected='Custom', actual='As Shot'}}))
    assert(w.lastCopy.settings.Temperature == 5450 and w.lastCopy.settings.Tint == 16
        and w.lastCopy.settings.WhiteBalance == 'As Shot' and w.lastCopy.data.editCount == 0)
    assert(#w.sets == 2 and w.sets[1].dropped and w.sets[2].dropped)
    masterUnchanged(w)
end)
for _, dropped in ipairs({'all', 'Temperature', 'Tint', 'WhiteBalance'}) do
    testRaw('D30 candidate lost field remains an exact mismatch: ' .. dropped, function(w)
        d30Baseline(w); retargetWindow(w, 4); wbPhotoProbe(w)
        w.dropPhoto, w.dropPhotoKey = dropped == 'all', dropped
        local r = wbResult(w)
        failed(r, 'readback_mismatch', true)
        local expected = {Temperature={expected=6000, actual=5450}, Tint={expected=20, actual=16},
            WhiteBalance={expected='Custom', actual='As Shot'}}
        if dropped ~= 'all' then expected = {[dropped]=expected[dropped]} end
        assert(eq(r.readback_mismatches, expected))
        assert(#w.photoWrites == 1 and #w.sets == 0 and w.gates == 1)
        if dropped == 'all' then assert(w.lastCopy.data.editCount == 0) end
        masterUnchanged(w)
    end)
end
for _, values in ipairs({{Temp=6000}, {Tint=20}, {Temp=6000, Tint=20}}) do
    testRaw('D30 explicit RAW photo route pins both WB components ' .. tostring(count), function(w)
        d30Baseline(w); retargetWindow(w, 1000); wbPhotoProbe(w)
        w.sdk.LrDevelopController = nil -- no dependency, no implicit-target reads/setters
        local r = wbResult(w, values)
        assert(r.ok and r.snapshot.settings.Temperature == (values.Temp or 5450)
            and r.snapshot.settings.Tint == (values.Tint or 16) and r.snapshot.settings.WhiteBalance == 'Custom', r.code)
        assert(#w.photoWrites == 1 and #w.sets == 0 and w.controllerTarget == w.source)
        masterUnchanged(w)
    end)
end
for _, status in ipairs({'aborted', 'queued', 'executed'}) do
    test('D30 unexecuted gate cannot succeed or write later: ' .. status, function(w)
        d30Baseline(w); wbPhotoProbe(w); w.gateStatus = status
        failed(wbResult(w), 'sdk_error', true) -- the new VC already exists
        assert(#w.photoWrites == 0 and #w.sets == 0 and w.gates == 1)
        w.lateCallback(); assert(#w.photoWrites == 0, 'late queued callback must be inert')
        masterUnchanged(w)
    end)
end
for _, mode in ipairs({'throw', 'repeat'}) do
    test('D30 photo/gate error never retries or falls back: ' .. mode, function(w)
        d30Baseline(w); wbPhotoProbe(w)
        w.photoThrow, w.repeatCallback = mode == 'throw', mode == 'repeat'
        failed(wbResult(w), 'sdk_error', true)
        assert(#w.photoWrites == 1 and #w.sets == 0 and w.gates == 1)
        masterUnchanged(w)
    end)
end
for _, drift in ipairs({'selection', 'catalog', 'protected', 'settings', 'ttl', 'cancel'}) do
    test('D30 gate rechecks pre-write safety: ' .. drift, function(w)
        d30Baseline(w); wbPhotoProbe(w)
        local prior = w.hook
        w.hook = function(event, photo)
            if event == 'photo:gate' then
                if drift == 'selection' then w.target, w.selected = w.other, {w.other}
                elseif drift == 'catalog' then w.catalog.path = '/other.lrcat'
                elseif drift == 'protected' then photo.data.copyName = 'protected'
                elseif drift == 'settings' then photo.settings.Tint = 19
                elseif drift == 'ttl' then w.time = 40
                else w.alive = false end
            end
            return prior(event, photo)
        end
        local r = wbResult(w)
        local code = drift == 'ttl' and 'token_expired' or drift == 'cancel' and 'cancelled'
            or drift == 'settings' and 'stale_snapshot' or 'target_mismatch'
        failed(r, code, true)
        assert(#w.photoWrites == 0 and #w.sets == 0)
        masterUnchanged(w)
    end)
end
for _, drift in ipairs({'master-settings', 'master-revision', 'background', 'cancel'}) do
    test('D30 post-commit drift is never a success: ' .. drift, function(w)
        d30Baseline(w); wbPhotoProbe(w)
        local prior, samples = w.hook, 0
        w.hook = function(event, photo)
            if event == 'photo:committed' then
                if drift == 'master-settings' then w.source.settings.Tint = 77
                elseif drift == 'master-revision' then w.source.data.editCount = 9
                elseif drift == 'cancel' then w.alive = false end
            elseif drift == 'background' and event == 'settings' and #w.photoWrites > 0 and photo == w.lastCopy then
                samples = samples + 1
                if samples == 2 then photo.settings.Nested.masks[1].amount = 8 end
            end
            return prior(event, photo)
        end
        failed(wbResult(w), drift == 'cancel' and 'cancelled'
            or drift == 'background' and 'snapshot_unstable' or 'master_changed', true)
        assert(#w.photoWrites == 1 and #w.sets == 0)
    end)
end
for _, field in ipairs({'catalog_id', 'photo_id', 'path', 'request_id'}) do
    test('D30 exact probe scope cannot be changed by request: ' .. field, function(w)
        d30Baseline(w); wbPhotoProbe(w)
        local s = w:snapshot(w.executor)
        local j = w:applyJob(s, {Temp=6000, Tint=20})
        if field == 'request_id' then j.request_id = 'other' else j.target[field] = 'other' end
        failed(w:run(w.executor, j), 'target_mismatch')
        assert(w.prepares == 0 and #w.photoWrites == 0); untouched(w)
    end)
end
test('D30 probe snapshot refuses a different photo with the same path', function(w)
    d30Baseline(w); wbPhotoProbe(w)
    w.other.data.path = w.source.data.path
    w.target, w.selected = w.other, {w.other}
    failed(w:run(w.executor, w:job()), 'target_mismatch'); untouched(w)
end)
test('D30 scope is detached and only one attempted apply is allowed', function(w)
    d30Baseline(w); wbPhotoProbe(w)
    w.probeScope.photo_id = 'forged-after-construction'
    local j = w:applyJob(w:snapshot(w.executor), {Temp=6000, Tint=20})
    assert(w:run(w.executor, j).ok)
    failed(w:run(w.executor, j), 'duplicate_request', true)
    failed(w:run(w.executor, w:job()), 'duplicate_request', true)
    assert(#w.photoWrites == 1 and w.prepares == 1)
end)
for _, params in ipairs({{Exposure2012=1}, {Temp=6000, Exposure2012=1}}) do
    test('D30 probe cannot broaden beyond WB-only', function(w)
        d30Baseline(w); wbPhotoProbe(w)
        failed(w:run(w.executor, w:applyJob(w:snapshot(w.executor), params)), 'invalid_params')
        assert(w.prepares == 0); untouched(w)
    end)
end
test('D30 photo API unavailable is not a controller fallback', function(w)
    d30Baseline(w); wbPhotoProbe(w); w.source.applyDevelopSettings = nil
    failed(wbResult(w), 'sdk_unavailable')
    assert(#w.photoWrites == 0 and w.prepares == 0); untouched(w)
end)
test('D30 probe backup failure consumes attempt without a write', function(w)
    d30Baseline(w); wbPhotoProbe(w); w.ack = {ok=false}
    local j = w:applyJob(w:snapshot(w.executor), {Temp=6000, Tint=20})
    failed(w:run(w.executor, j), 'backup_failed')
    failed(w:run(w.executor, j), 'duplicate_request')
    assert(#w.photoWrites == 0); untouched(w)
end)
test('D30 no-op has no write transaction or clone', function(w)
    d30Baseline(w); wbPhotoProbe(w)
    local r = wbResult(w, {Temp=5450, Tint=16})
    assert(r.ok and not r.changed and w.gates == 0 and w.prepares == 0)
    assert(#w.photoWrites == 0); untouched(w)
end)
for _, drift in ipairs({'ttl', 'protected', 'selection'}) do
    test('D30 final full reader yield rechecks authorization: ' .. drift, function(w)
        d30Baseline(w); wbPhotoProbe(w)
        local prior, changed = w.hook, false
        w.hook = function(event, photo)
            if event == 'settings' and w.photoGate and not changed then
                changed = true
                if drift == 'ttl' then w.time = 40
                elseif drift == 'protected' then photo.data.copyName = 'protected'
                else w.target, w.selected = w.other, {w.other} end
                coroutine.yield('sdk-yield')
            end
            return prior(event, photo)
        end
        failed(wbResult(w), drift == 'ttl' and 'token_expired' or 'target_mismatch', true)
        assert(changed and #w.photoWrites == 0 and #w.sets == 0)
    end)
end
test('D30 before-select observer cannot hide a user selection change', function(w)
    d30Baseline(w)
    w.probeObserver = function(stage)
        if stage == 'before_select' then
            w.target, w.selected = w.other, {w.other}
            coroutine.yield('sdk-yield')
        end
    end
    wbPhotoProbe(w)
    failed(wbResult(w), 'target_mismatch', true)
    assert(w.target == w.other and #w.photoWrites == 0)
end)
test('D30 wrong master association is rejected before photo write', function(w)
    d30Baseline(w); wbPhotoProbe(w)
    local prior = w.hook
    w.hook = function(event, photo)
        prior(event, photo)
        if event == 'create:after' then
            w.other.data.path = w.source.data.path
            photo.data.masterPhoto = w.other
        end
    end
    failed(wbResult(w), 'target_mismatch', true)
    assert(#w.photoWrites == 0)
end)
test('D30 started but suspended queued callback cannot write after failure', function(w)
    d30Baseline(w); wbPhotoProbe(w)
    local prior, paused = w.hook, false
    w.hook = function(event, photo)
        prior(event, photo)
        if w.photoGate and event == 'settings' and not paused then
            paused = true; coroutine.yield('paused-callback')
        end
    end
    function w.catalog:withWriteAccessDo(_, callback)
        w.photoGate = true
        w.callbackThread = coroutine.create(callback)
        local ok, marker = coroutine.resume(w.callbackThread)
        assert(ok and marker == 'paused-callback')
        return 'queued'
    end
    failed(wbResult(w), 'sdk_error', true)
    w.sdkDepth = w.sdkDepth + 1
    local ok, err = coroutine.resume(w.callbackThread)
    w.sdkDepth = w.sdkDepth - 1
    assert(ok, tostring(err))
    assert(coroutine.status(w.callbackThread) == 'dead' and #w.photoWrites == 0)
end)
test('D30 observer records raw return arity and false/nil without inferring success', function(w)
    d30Baseline(w)
    local invocation
    w.probeObserver = function(stage, _, _, value)
        if stage == 'after_photo_write' then invocation = clone(value) end
    end
    wbPhotoProbe(w)
    local prior = w.hook
    w.hook = function(event, photo)
        prior(event, photo)
        if event == 'create:after' then
            local setter = photo.applyDevelopSettings
            function photo:applyDevelopSettings(patch) setter(self, patch); return nil, false, 'sdk-return' end
        end
    end
    local r = wbResult(w)
    assert(r.ok and invocation.return_count == 3 and invocation.returned)
    assert(invocation.types[1] == 'nil' and invocation.types[2] == 'boolean')
    assert(invocation.values[1] == require('Json').null and invocation.values[2] == false
        and invocation.values[3] == 'sdk-return' and invocation.transaction_status == 'executed')
end)
local HostProbe = dofile(root .. 'tests/lua/d30_wb_host_probe.lua')
for _, mode in ipairs({'success', 'lost', 'observe', 'throw', 'aborted', 'capture-error'}) do
    testRaw('D30 host collector offline contract: ' .. mode, function(w)
        d30Baseline(w); wbPhotoProbe(w)
        local path = (os.getenv('TMPDIR') or (root .. 'tests')) .. '/.d30-offline-' .. mode .. '.jsonl'
        assert(not io.open(path, 'r'), 'test temporary path already exists')
        local originalExists = w.sdk.LrFileUtils.exists
        w.sdk.LrFileUtils.exists = function(p)
            if p ~= path then return originalExists(p) end
            local file = io.open(path, 'r')
            if file then file:close(); return 'file' end
        end
        local function records()
            local file = assert(io.open(path, 'r'))
            local out = {}
            for line in file:lines() do out[#out + 1] = require('Json').decode(line) end
            file:close(); return out
        end
        w.prepares = 1 -- fixture requires an ACK; check actual file BEFORE creation below
        local prior = w.hook
        w.hook = function(event, photo)
            if event == 'create:before' then
                local found = false
                for _, row in ipairs(records()) do if row.stage == 'backup' then found = true end end
                assert(found, 'backup must be closed on disk before creating any VC')
            end
            prior(event, photo)
            if mode == 'capture-error' and event == 'settings' and #w.photoWrites > 0 and not w.photoGate then
                error('raw collector failure')
            end
        end
        w.dropPhoto = mode == 'lost'
        w.photoThrow = mode == 'throw'
        if mode == 'aborted' then w.gateStatus = 'aborted' end
        local config = {authorized=true, disposable=true, catalog_id=w.catalog.path,
            photo_id=tostring(w.source.localIdentifier), path=w.source.data.path,
            request_id='request-1', evidence_path=path, params={Temp=6000, Tint=20}}
        local ok, err = nativePcall(function()
            local runner = {execute=function()
                if mode == 'observe' then return {ok=true, observation=HostProbe.observe(config)} end
                return HostProbe.run(config)
            end}
            local r = w:run(runner, {})
            if mode == 'lost' then failed(r, 'readback_mismatch', true)
            elseif mode == 'success' then assert(r.ok)
            elseif mode == 'observe' then assert(r.observation.mutation_performed == false)
            else failed(r, 'sdk_error', true) end
            local stages = {}
            for _, row in ipairs(records()) do stages[row.stage] = row.value end
            if mode ~= 'observe' then
                assert(stages.backup.before.settings.Temperature == 5450)
                assert(eq(stages.apply_result, r))
                assert(stages['before_select:sdk:1'].working.is_virtual_copy)
                if mode == 'throw' then
                    local call = stages['photo_write_failed:selection'].invocation
                    assert(call.attempted and not call.returned and call.error_type == 'string'
                        and call.error:find('private photo SDK failure', 1, true))
                elseif mode == 'aborted' then
                    local call = stages['after_photo_write:selection'].invocation
                    assert(not call.attempted and call.transaction_status == 'aborted')
                elseif mode == 'capture-error' then
                    assert(stages.collector_error.capture_stage == 'after_photo_write'
                        and stages.collector_error.error:find('raw collector failure', 1, true))
                else
                    assert(stages['after_photo_write:selection'].invocation.return_count == 0)
                    assert(stages['after_photo_write:controller:Temperature'].returned == true)
                end
                assert(stages['after_select:controller:Temperature'].returned == false
                    and stages['after_select:selection'].module == 'library')
                assert(stages['task_returning'].host_verified == false)
                assert(#w.photoWrites == (mode == 'aborted' and 0 or 1) and #w.sets == 0)
            else assert(stages['followup:sdk:2'] and #w.photoWrites == 0) end
        end)
        os.remove(path)
        assert(ok, tostring(err))
    end)
end
test('D30 host collector rejects absent authorization before SDK access', function(w)
    local imports = #w.imports
    local ok = nativePcall(HostProbe.run, {})
    assert(not ok and #w.imports == imports); untouched(w)
end)
-- D30 §4.3 row 2: A completes, THEN B starts in the SAME synthetic world.
-- Reuse the existing mechanism model; no claim about real RAW cache/persistence.
local function completedRawA(w)
    d30Baseline(w)
    w.sdk.LrDevelopController = nil
    local masters = {clone(w.source.settings), clone(w.other.settings)}
    wbPhotoProbe(w, w.source, 'raw-A')
    local executor, scope = w.executor, clone(w.probeScope)
    local result = wbResult(w)
    assert(result.ok and result.snapshot.path == w.source.data.path, result.code)
    local copy = w.lastCopy
    assert(copy.data.masterPhoto == w.source and copy.settings.Temperature == 6000
        and copy.settings.Tint == 20 and copy.settings.WhiteBalance == 'Custom')
    assert(#w.photoWrites == 1 and w.gates == 1 and w.prepares == 1)
    local before = clone(copy.settings)
    w.target, w.selected = w.other, {w.other}
    return {copy=copy, before=before, masters=masters, executor=executor, scope=scope, result=result}
end
local function sequenceUnpolluted(w, a)
    assert(eq(a.copy.settings, a.before) and a.copy.data.editCount == 1)
    assert(a.copy.data.masterPhoto == w.source)
    for i, master in ipairs({w.source, w.other}) do
        assert(eq(master.settings, a.masters[i]) and master.data.editCount == 0
            and master.data.lastEditTime == 0)
    end
    assert(#w.sets == 0)
end
testRaw('D30 §4.3 A then B has independent scopes requests copies and clean prior evidence', function(w)
    local a = completedRawA(w)
    wbPhotoProbe(w, w.other, 'raw-B')
    local r = wbResult(w)
    assert(r.ok and r.snapshot.photo_id == tostring(w.lastCopy.localIdentifier)
        and r.snapshot.path == w.other.data.path and w.lastCopy ~= a.copy, r.code)
    assert(r.snapshot.settings.Temperature == 6000 and r.snapshot.settings.Tint == 20
        and r.snapshot.settings.WhiteBalance == 'Custom' and w.lastCopy.data.editCount == 1)
    assert(w.probeScope.request_id ~= a.scope.request_id and w.probeScope.path ~= a.scope.path
        and w.probeScope.photo_id ~= a.scope.photo_id and w.executor ~= a.executor)
    assert(w.photoWrites[1].photo == a.copy and w.photoWrites[2].photo == w.lastCopy)
    assert(w.lastCopy.data.masterPhoto == w.other and w.copies == 2
        and #w.photoWrites == 2 and w.gates == 2 and w.prepares == 2)
    assert(eq(a.result.evidence.master.before, a.result.evidence.master.after))
    assert(eq(r.evidence.master.before, r.evidence.master.after))
    sequenceUnpolluted(w, a)
end)
testRaw('D30 §4.3 completed A scope cannot be borrowed after switching to B', function(w)
    local a = completedRawA(w)
    local job = w:job(); job.path = a.scope.path; job.request_id = 'raw-B'
    -- Keep the job path legal for A; the actual selection is B.
    -- The completed executor is already consumed. Use a new observer pinned to
    -- the old A scope so this assertion reaches identity validation, not replay refusal.
    local staleScopeObserver = Bridge.newWbProbe(a.executor.ctx, a.scope)
    failed(w:run(staleScopeObserver, job), 'target_mismatch')
    assert(#w.photoWrites == 1 and w.copies == 1 and w.prepares == 1)
    sequenceUnpolluted(w, a)
end)
testRaw('D30 §4.3 B foreign master after completed A cannot pollute A or either master', function(w)
    local a = completedRawA(w)
    wbPhotoProbe(w, w.other, 'raw-B')
    local prior = w.hook
    w.hook = function(event, photo)
        prior(event, photo)
        if event == 'create:after' then photo.data.masterPhoto = w.source end
    end
    failed(wbResult(w), 'target_mismatch', true)
    assert(#w.photoWrites == 1 and w.gates == 1 and w.copies == 2)
    sequenceUnpolluted(w, a)
end)
testRaw('D30 §4.3 B failure and same-request replay preserve completed A', function(w)
    local a = completedRawA(w)
    wbPhotoProbe(w, w.other, 'raw-B')
    w.dropPhoto = true
    local j = w:applyJob(w:snapshot(w.executor), {Temp=6000, Tint=20}); j.request_id = 'raw-B'
    failed(w:run(w.executor, j), 'readback_mismatch', true)
    failed(w:run(w.executor, j), 'duplicate_request', true)
    assert(#w.photoWrites == 2 and w.gates == 2 and w.copies == 2 and w.prepares == 2)
    assert(w.lastCopy.settings.Temperature == 5450 and w.lastCopy.data.editCount == 0)
    sequenceUnpolluted(w, a)
end)
for _,value in ipairs({0.0000001,0.9999999,1.0000001,1.9999999}) do
    test('Style rejects near-integer target before any write: '..tostring(value), function(w)
        local before=clone(w.source.settings)
        local job=w:applyJob(w:snapshot(w.executor),{PostCropVignetteStyle=value,Exposure2012=1})
        failed(w:run(w.executor,job),'invalid_params')
        assert(w.prepares==0 and w.module=='library' and eq(w.source.settings,before)); untouched(w)
    end)
end
test('Style accepts each exact integer from zero through two', function(w)
    for _,value in ipairs({0,1,2}) do
        w.source.settings.PostCropVignetteStyle=value==0 and 1 or 0
        w.target,w.selected=w.source,{w.source}
        local writes=#w.sets
        local result=w:run(w.executor,w:applyJob(w:snapshot(w.executor),{PostCropVignetteStyle=value}))
        assert(result.ok and result.snapshot.params.PostCropVignetteStyle==value)
        assert(#w.sets==writes+1 and w.sets[#w.sets].key=='PostCropVignetteStyle' and w.sets[#w.sets].value==value)
    end
end)
test('non-Style parameters retain step tolerance without rounding writes or readback', function(w)
    local values={}
    for _,def in ipairs(Params.list) do
        if def.name~='PostCropVignetteStyle' then values[def.name]=def.min+def.step+def.step*0.0000001 end
    end
    local snapshot,result=w:snapshot(w.executor)
    for first=1,#Params.list,64 do
        local batch={}
        for i=first,math.min(first+63,#Params.list) do
            local name=Params.list[i].name; batch[name]=values[name]
        end
        result=w:run(w.executor,w:applyJob(snapshot,batch))
        assert(result.ok,result.code); snapshot=result.snapshot
    end
    assert(result.ok and #w.sets==#Params.list-1 and result.snapshot.params.PostCropVignetteStyle==0)
    for name,value in pairs(values) do assert(result.snapshot.params[name]==value,name) end
    for _,entry in ipairs(w.sets) do
        local name=entry.key=='Temperature' and 'Temp' or entry.key
        assert(entry.value==values[name],name)
    end
end)

-- A-batch extends the existing route only. These mocks prove the strict Lua
-- contract, not host support for any particular controller key.
for i=14,#Params.list do
    local def=Params.list[i]
    local target=def.min>1 and def.min or 1
    testRaw('A owned RAW sparse controller write and exact preservation: '..def.name, function(w)
        local s=w:emptyWork(); local before=clone(w.target.settings); local master=clone(w.source.settings)
        local result=w:run(w.executor,w:applyJob(s,{[def.name]=target}))
        assert(result.ok and result.sdk_verified and not result.history_verified and not result.preview_verified)
        assert(#w.sets==1 and w.sets[1].key==def.name and w.sets[1].value==target and w.sets[1].photo==w.target)
        before[def.name]=target
        assert(eq(result.snapshot.settings,before) and eq(w.target.settings,before) and eq(w.source.settings,master))
        assert(result.snapshot.params[def.name]==target and s.settings[def.name]==0 and w.copies==1)
    end)
    testRaw('A scalar preserves D31 historical curve projection and raw values: '..def.name,function(w)
        local legacy={ToneCurvePV2012={0,0,100,180,200,90,255,255},
            ToneCurvePV2012Red={1,2,255,254},ToneCurvePV2012Green={-1,256},ToneCurvePV2012Blue={}}
        for point=0,64 do
            legacy.ToneCurvePV2012Blue[2*point+1]=point
            legacy.ToneCurvePV2012Blue[2*point+2]=point
        end
        for name,value in pairs(legacy) do w.source.settings[name]=clone(value) end
        w.source.settings.ToneCurveName2012='Legacy'
        local master=clone(w.source.settings); local s=w:emptyWork()
        for name,value in pairs(legacy) do
            assert(eq(s.params[name],value) and eq(s.settings[name],value))
            assert(s.params[name]~=s.settings[name] and not Params.validateCurve(s.params[name]))
        end
        local result=w:run(w.executor,w:applyJob(s,{[def.name]=target}))
        assert(result.ok and result.sdk_verified and #w.sets==1,result.code)
        assert(w.sets[1].key==def.name and w.sets[1].photo==w.target)
        local expected=clone(s.settings); expected[def.name]=target
        assert(eq(result.snapshot.settings,expected) and eq(w.source.settings,master))
        for name,value in pairs(legacy) do assert(eq(result.snapshot.params[name],value)) end
        assert(result.snapshot.params[def.name]==target and result.snapshot.settings.ToneCurveName2012=='Legacy')
    end)
    testRaw('A new RAW controller policy is not bypassed: '..def.name, function(w)
        local s=w:snapshot(w.executor)
        failed(w:run(w.executor,w:applyJob(s,{[def.name]=target})),'raw_vc_controller_write_blocked')
        assert(w.prepares==0); untouched(w)
    end)
    test('A invalid bounds, steps and types reject before any write: '..def.name, function(w)
        local offStep=def.step==1 and .5 or def.step/2
        for _,value in ipairs({def.min-1,def.max+1,offStep,'1',false,{},require('Json').null,0/0,math.huge,-math.huge}) do
            local s=w:snapshot(w.executor)
            failed(w:run(w.executor,w:applyJob(s,{[def.name]=value})),'invalid_params')
        end
        assert(w.prepares==0); untouched(w)
    end)
    test('A missing SDK value stays absent and cannot be requested: '..def.name, function(w)
        w.source.settings[def.name]=nil
        local s=w:snapshot(w.executor)
        assert(s.params[def.name]==nil and s.settings[def.name]==nil)
        failed(w:run(w.executor,w:applyJob(s,{[def.name]=target})),'param_unavailable')
        assert(w.prepares==0); untouched(w)
        local result=w:run(w.executor,w:applyJob(w:snapshot(w.executor),{Exposure2012=1}))
        assert(result.ok and result.snapshot.settings[def.name]==nil and result.snapshot.params[def.name]==nil)
        assert(#w.sets==1 and w.sets[1].key=='Exposure2012' and w.source.settings[def.name]==nil)
    end)
    test('A unchanged scalar is a no-op without controller probes: '..def.name, function(w)
        w.nilController=def.name
        w.source.settings[def.name]=target
        local result=w:run(w.executor,w:applyJob(w:snapshot(w.executor),{[def.name]=target}))
        assert(result.ok and not result.changed and result.snapshot.params[def.name]==target)
        assert(w.prepares==0 and w.module=='library'); untouched(w)
    end)
    for _,mode in ipairs({'nil','throws'}) do
        test('A unsupported controller fails honestly before first setter '..mode..': '..def.name, function(w)
            local s=w:snapshot(w.executor)
            if mode=='nil' then w.nilController=def.name else
                w.hook=function(event) if event=='get:'..def.name then error('private unsupported controller') end end
            end
            failed(w:run(w.executor,w:applyJob(s,{Exposure2012=1,[def.name]=target})),
                mode=='nil' and 'param_unavailable' or 'sdk_error',true)
            assert(#w.sets==0 and w.source.settings[def.name]==0 and w.target.settings[def.name]==0)
        end)
    end
    test('A controller setter exception is not retried or replaced: '..def.name, function(w)
        w.failSet=1
        failed(w:run(w.executor,w:applyJob(w:snapshot(w.executor),{[def.name]=target})),'sdk_error',true)
        assert(#w.sets==1 and w.sets[1].key==def.name and w.source.settings[def.name]==0)
    end)
    for _,mode in ipairs({'ignored','near','missing','string','false'}) do
        test('A strict converged mismatch '..mode..': '..def.name, function(w)
            local actual=({ignored=0,near=target+0.0000001,string='1',['false']=false})[mode]
            w.ignoreSet=def.name
            w.hook=function(event) if event=='set:after' then w.target.settings[def.name]=actual end end
            local job=w:applyJob(w:snapshot(w.executor),{[def.name]=target})
            local result=w:run(w.executor,job)
            failed(result,'readback_mismatch',true)
            assert(eq(result.readback_mismatches,{[def.name]={expected=target,actual=actual}}))
            assert(result.snapshot==nil and #w.sets==1 and w.source.settings[def.name]==0)
            failed(w:run(w.executor,job),'stale_token')
            assert(#w.sets==1,'failed readback must never replay setters')
        end)
    end
    test('A requested unchanged goal still requires exact readback: '..def.name, function(w)
        local unchanged=def.min>0 and def.min or 0
        w.source.settings[def.name]=unchanged
        w.hook=function(event) if event=='set:after' then w.target.settings[def.name]=unchanged+1 end end
        local result=w:run(w.executor,w:applyJob(w:snapshot(w.executor),{Exposure2012=1,[def.name]=unchanged}))
        failed(result,'readback_mismatch',true)
        assert(eq(result.readback_mismatches,{[def.name]={expected=unchanged,actual=unchanged+1}}))
        assert(#w.sets==1 and w.sets[1].key=='Exposure2012')
    end)
    for _,mode in ipairs({'changed','removed','added'}) do
        test('A unrequested background drift during convergence '..mode..': '..def.name, function(w)
            if mode=='added' then w.source.settings[def.name]=nil end
            local samples=0
            w.hook=function(event)
                if event=='settings' and inFrame('converged') then
                    samples=samples+1
                    if samples==2 then
                        if mode=='removed' then w.target.settings[def.name]=nil else w.target.settings[def.name]=1 end
                    end
                end
            end
            failed(w:run(w.executor,w:applyJob(w:snapshot(w.executor),{Exposure2012=1})),'snapshot_unstable',true)
            assert(samples==2 and #w.sets==1 and w.sets[1].key=='Exposure2012')
        end)
    end
    for _,phase in ipairs({1,2}) do
        for _,requested in ipairs({false,true}) do
            test('A final witness rejects scalar drift '..phase..'/'..tostring(requested)..': '..def.name, function(w)
                local samples=0
                w.hook=function(event)
                    if event=='settings' and inFrame('readbackFinalize') then
                        samples=samples+1
                        if samples==phase then w.target.settings[def.name]=requested and target+0.0000001 or nil end
                    end
                end
                local values=requested and {[def.name]=target} or {Exposure2012=1}
                local result=w:run(w.executor,w:applyJob(w:snapshot(w.executor),values))
                failed(result,'snapshot_unstable',true)
                assert(samples==phase and result.snapshot==nil and #w.sets==1 and w.source.settings[def.name]==0)
            end)
        end
    end
end
for _,def in ipairs(Params.curves) do
    test('B detached curve snapshot and independent photo setter: '..def.name,function(w)
        w:curveSupport(); w.sharedSettings=true
        local s=w:snapshot(w.executor); local target={0,0,100,90,255,255}
        assert(Params.curveEqual(s.params[def.name],s.settings[def.name]))
        local r=w:run(w.executor,w:applyJob(s,{[def.name]=target}))
        assert(r.ok and r.changed and r.sdk_verified and #w.photoWrites==1 and #w.sets==2,r.code)
        assert(Params.curveEqual(r.snapshot.settings[def.name],target) and r.snapshot.settings.ToneCurveName2012=='Custom')
        local expected=clone(s.settings); expected[def.name]=target; expected.ToneCurveName2012='Custom'
        assert(eq(expected,r.snapshot.settings) and eq(s.settings,w.source.settings))
        assert(eq(w.photoWrites[1],{[def.name]=target,ToneCurveName2012='Custom'}))
        local writes=#w.sets
        r=w:run(w.executor,w:applyJob(r.snapshot,{[def.name]=target}))
        assert(r.ok and not r.changed and #w.sets==writes)
    end)
    for index,historical in ipairs({{0,0,100,180,200,90,255,255},{1,0,255,254},{-1,256}}) do
        test('D31 valid target replaces only requested historical curve: '..def.name..'/'..index,function(w)
            w:curveSupport()
            w.source.settings[def.name]=clone(historical)
            local other=def.name=='ToneCurvePV2012Blue' and 'ToneCurvePV2012Green' or 'ToneCurvePV2012Blue'
            w.source.settings[other]={-1,256}
            w.source.settings.ToneCurveName2012='Legacy'
            local s=w:snapshot(w.executor)
            local master=clone(w.source.settings)
            assert(eq(s.params[def.name],historical) and eq(s.settings[def.name],historical))
            assert(Params.validateSdkCurve(s.params[def.name]) and not Params.validateCurve(s.params[def.name]))
            assert(w.prepares==0 and #w.photoWrites==0); untouched(w)
            local target={0,0,255,255}
            local r=w:run(w.executor,w:applyJob(s,{[def.name]=target}))
            assert(r.ok and r.changed and r.sdk_verified and w.prepares==1 and w.copies==1,r.code)
            assert(w.target~=w.source and #w.photoWrites==1 and #w.sets==2)
            assert(eq(w.photoWrites[1],{[def.name]=target,ToneCurveName2012='Custom'}))
            local expected=clone(master); expected[def.name]=target; expected.ToneCurveName2012='Custom'
            assert(eq(r.snapshot.settings,expected) and eq(w.target.settings,expected))
            assert(eq(r.snapshot.params,Params.current(expected)))
            assert(eq(w.source.settings,master) and eq(s.settings,master) and eq(s.params[def.name],historical))
        end)
    end
    for _,delta in ipairs({0.0000005,0.000001,0.000002}) do
        test('D31 SDK boundary rounding keeps convergence and no-replay '..def.name..'/'..delta,function(w)
            w:curveSupport()
            local target={0,0,0.0000005,0,100,0,255,255}
            local observed={-delta,delta,0,0,100,-delta,255+delta,255-delta}
            w.hook=function(event,photo)
                if event=='curve:after' then photo.settings[def.name]=clone(observed) end
            end
            local job=w:applyJob(w:snapshot(w.executor),{[def.name]=target})
            local r=w:run(w.executor,job)
            assert(#w.photoWrites==1 and eq(w.photoWrites[1][def.name],target))
            local writes,prepares,copies=#w.sets,w.prepares,w.copies
            if delta<=0.000001 then
                assert(r.ok and r.sdk_verified and eq(r.snapshot.params[def.name],observed),r.code)
                assert(Params.validateSdkCurve(r.snapshot.params[def.name]) and not Params.validateCurve(r.snapshot.params[def.name]))
                local noop=w:run(w.executor,w:applyJob(r.snapshot,{[def.name]=target}))
                assert(noop.ok and not noop.changed and eq(noop.snapshot.settings,r.snapshot.settings),noop.code)
                assert(eq(noop.snapshot.params[def.name],observed))
            else
                failed(r,'readback_mismatch',true)
                failed(w:run(w.executor,job),'stale_token')
            end
            assert(#w.photoWrites==1 and #w.sets==writes and w.prepares==prepares and w.copies==copies)
        end)
    end
    test('B same curve with non-Custom name still writes: '..def.name,function(w)
        w:curveSupport()
        local r=w:run(w.executor,w:applyJob(w:snapshot(w.executor),{[def.name]={0,0,255,255}}))
        assert(r.ok and r.changed and #w.photoWrites==1 and r.snapshot.settings.ToneCurveName2012=='Custom',r.code)
    end)
    test('Curve write enables disabled EnableToneCurve panel and passes plain Lua array: '..def.name,function(w)
        w:curveSupport()
        w.source.settings.EnableToneCurve=false
        local s=w:snapshot(w.executor); local master=clone(w.source.settings)
        local target={0,2,64,58,128,134,192,200,255,253}
        local sawPlain=false
        w.hook=function(event,_,patch)
            if event=='curve:after' then
                assert(getmetatable(patch[def.name])==nil,'SDK curve patch must be plain Lua array')
                sawPlain=true
            end
        end
        local r=w:run(w.executor,w:applyJob(s,{[def.name]=target}))
        assert(sawPlain and r.ok and r.changed and r.sdk_verified and #w.photoWrites==1,r.code)
        assert(eq(w.photoWrites[1],{[def.name]=target,ToneCurveName2012='Custom',EnableToneCurve=true}))
        local expected=clone(master); expected[def.name]=target; expected.ToneCurveName2012='Custom'; expected.EnableToneCurve=true
        assert(eq(r.snapshot.settings,expected) and eq(w.source.settings,master))
        local noop=w:run(w.executor,w:applyJob(r.snapshot,{[def.name]=target}))
        assert(noop.ok and not noop.changed and #w.photoWrites==1)
    end)
    test('Same Custom curve with EnableToneCurve=false still enables panel: '..def.name,function(w)
        w:curveSupport()
        local target={0,30,54,62,176,164,255,224}
        w.source.settings[def.name]=clone(target)
        w.source.settings.ToneCurveName2012='Custom'
        w.source.settings.EnableToneCurve=false
        local s=w:snapshot(w.executor)
        local r=w:run(w.executor,w:applyJob(s,{[def.name]=target}))
        assert(r.ok and r.changed and r.sdk_verified and #w.photoWrites==1,r.code)
        assert(r.snapshot.settings.EnableToneCurve==true and eq(w.photoWrites[1],{[def.name]=target,ToneCurveName2012='Custom',EnableToneCurve=true}))
    end)
    test('Readback detects ignored EnableToneCurve and consumes token: '..def.name,function(w)
        w:curveSupport()
        w.source.settings.EnableToneCurve=false
        w.ignoreCurve='EnableToneCurve'
        local j=w:applyJob(w:snapshot(w.executor),{[def.name]={0,0,100,90,255,255}})
        local r=w:run(w.executor,j)
        failed(r,'readback_mismatch',true)
        assert(eq(r.readback_mismatches.EnableToneCurve,{expected=true,actual=false}) and #w.photoWrites==1)
        failed(w:run(w.executor,j),'stale_token')
    end)
    test('Scalar-only edit leaves EnableToneCurve=false untouched: '..def.name,function(w)
        w:curveSupport()
        w.source.settings.EnableToneCurve=false
        local r=w:run(w.executor,w:applyJob(w:snapshot(w.executor),{Exposure2012=0.5}))
        assert(r.ok and r.changed and #w.photoWrites==0 and r.snapshot.settings.EnableToneCurve==false,r.code)
    end)
    for _,missing in ipairs({def.name,'ToneCurveName2012'}) do
        test('B readback detects missing curve/name, consumes token: '..def.name..'/'..missing,function(w)
            w:curveSupport(); w.ignoreCurve=missing
            local j=w:applyJob(w:snapshot(w.executor),{[def.name]={0,0,100,90,255,255}})
            local r=w:run(w.executor,j)
            failed(r,'readback_mismatch',true)
            assert(r.readback_mismatches[missing] and #w.photoWrites==1 and w.executor.latest==nil)
            failed(w:run(w.executor,j),'stale_token')
            assert(#w.photoWrites==1)
        end)
    end
    for index,target in ipairs({{0,1,255,255},{0,0,255,254},{0,24,128,100,255,230},
        {0,24,128,140,255,255},{0,0,128,100,255,230}}) do
        test('P0-2 SDK free endpoint exact writes and unrequested preservation '..def.name..'/'..index,function(w)
            w:curveSupport()
            local s=w:snapshot(w.executor); local master=clone(w.source.settings)
            local r=w:run(w.executor,w:applyJob(s,{[def.name]=target}))
            assert(r.ok and r.changed and r.sdk_verified and #w.photoWrites==1,r.code)
            assert(eq(w.photoWrites[1],{[def.name]=target,ToneCurveName2012='Custom'}))
            local expected=clone(master); expected[def.name]=target; expected.ToneCurveName2012='Custom'
            assert(eq(r.snapshot.settings,expected) and eq(w.source.settings,master))
            assert(eq(s.settings,master) and w.prepares==1)
        end)
    end
    for _,coordinate in ipairs({2,6}) do
        for _,delta in ipairs({0.0000005,0.000002}) do
            test('P0-2 free Y SDK readback tolerance never replays '..def.name..'/'..coordinate..'/'..delta,function(w)
                w:curveSupport()
                local target={0,24,128,140,255,230}
                local observed=clone(target); observed[coordinate]=observed[coordinate]+delta
                w.hook=function(event,photo)
                    if event=='curve:after' then photo.settings[def.name]=clone(observed) end
                end
                local job=w:applyJob(w:snapshot(w.executor),{[def.name]=target})
                local r=w:run(w.executor,job)
                assert(#w.photoWrites==1 and eq(w.photoWrites[1][def.name],target))
                if delta<0.000001 then
                    assert(r.ok and r.sdk_verified and eq(r.snapshot.settings[def.name],observed),r.code)
                else
                    failed(r,'readback_mismatch',true)
                    assert(eq(r.readback_mismatches[def.name],{expected=target,actual=observed}))
                    failed(w:run(w.executor,job),'stale_token')
                    assert(#w.photoWrites==1)
                end
            end)
        end
    end
    test('B malformed curve or model-controlled name rejects before backup: '..def.name,function(w)
        w:curveSupport()
        for _,v in ipairs({{},{{0,0},{255,255}},{0,0,255},false,'curve',
            {0,0,0,1,255,255},{0,0,100,90,255,255,extra=1},{1,1,255,255}}) do
            local j=w:applyJob(w:snapshot(w.executor),{[def.name]=v})
            failed(w:run(w.executor,j),'invalid_params')
        end
        failed(w:run(w.executor,w:applyJob(w:snapshot(w.executor),{ToneCurveName2012='Custom'})),'invalid_params')
        w.source.settings[def.name]=nil
        failed(w:run(w.executor,w:applyJob(w:snapshot(w.executor),{[def.name]={0,0,255,255}})),'param_unavailable')
        assert(w.prepares==0 and #w.photoWrites==0 and w.copies==0)
    end)
end
for _,mode in ipairs({'unrequested','unrequested-curve','added-channel','final','final-near',
    'throw','cancel','argument-mutation','near','nested'}) do
    test('B guards full background/final witness and never replays: '..mode,function(w)
        w:curveSupport(); w.source.settings.ToneCurvePV2012Green=nil
        local s=w:snapshot(w.executor)
        local reads=0
        w.hook=function(event,photo,patch)
            if event=='curve:after' then
                if mode=='unrequested' then photo.settings.Nested.masks[1].amount=9
                elseif mode=='unrequested-curve' then photo.settings.ToneCurvePV2012Red[2]=0.0000005
                elseif mode=='added-channel' then photo.settings.ToneCurvePV2012Green={0,0,255,255}
                elseif mode=='throw' then error('unknown setter outcome')
                elseif mode=='cancel' then w.alive=false
                elseif mode=='argument-mutation' then patch.ToneCurvePV2012[4]=85; photo.settings.ToneCurvePV2012[4]=85
                elseif mode=='near' then photo.settings.ToneCurvePV2012[4]=90.00001
                elseif mode=='nested' then photo.settings.ToneCurvePV2012={{0,0},{255,255}} end
            elseif event=='settings' and photo==w.target and #w.photoWrites>0 then
                reads=reads+1
                if mode=='final' and reads==4 then photo.settings.ToneCurvePV2012[4]=89
                elseif mode=='final-near' and reads==4 then photo.settings.ToneCurvePV2012[4]=90.0000005 end
            end
        end
        local j=w:applyJob(s,{ToneCurvePV2012={0,0,100,90,255,255}})
        local r=w:run(w.executor,j)
        local code=({unrequested='snapshot_unstable',['unrequested-curve']='snapshot_unstable',
            ['added-channel']='snapshot_unstable',final='snapshot_unstable',['final-near']='snapshot_unstable',
            throw='sdk_error',cancel='cancelled'})[mode] or 'readback_mismatch'
        failed(r,code,true); assert(#w.photoWrites==1 and w.executor.latest==nil)
        w.alive,w.hook=true,nil
        failed(w:run(w.executor,j),'stale_token'); assert(#w.photoWrites==1)
    end)
end
test('B delayed curve convergence with tolerance keeps one setter and final witness',function(w)
    w:curveSupport(); w.ignoreCurve='ToneCurvePV2012'
    local reads=0
    w.hook=function(event,photo)
        if event=='settings' and photo==w.target and #w.photoWrites>0 then
            reads=reads+1
            if reads==3 then photo.settings.ToneCurvePV2012={0,0,100,90.0000005,255,255} end
        end
    end
    local r=w:run(w.executor,w:applyJob(w:snapshot(w.executor),{ToneCurvePV2012={0,0,100,90,255,255}}))
    assert(r.ok and reads>=6 and #w.photoWrites==1,r.code)
end)
test('B queued curve callback is closed without an unknown-result replay',function(w)
    w:curveSupport(); w:emptyWork(); w.curveQueued=true
    local j=w:applyJob(w:snapshot(w.executor),{ToneCurvePV2012={0,0,100,90,255,255}})
    failed(w:run(w.executor,j),'sdk_error')
    assert(w.queuedCurve and #w.photoWrites==0)
    w.queuedCurve(); assert(#w.photoWrites==0)
    failed(w:run(w.executor,j),'stale_token')
end)
for _,withComposite in ipairs({false,true}) do
    test('P0-2 SDK RGB subtractive mix preserves composite and scalars '..tostring(withComposite),function(w)
        w:curveSupport()
        local targets={ToneCurvePV2012Red={0,0,128,100,255,230},
            ToneCurvePV2012Green={0,0,128,110,255,235},ToneCurvePV2012Blue={0,0,128,115,255,240}}
        if withComposite then targets.ToneCurvePV2012={0,24,128,140,255,255} end
        local s=w:snapshot(w.executor); local master=clone(w.source.settings)
        local r=w:run(w.executor,w:applyJob(s,targets))
        assert(r.ok and r.changed and r.sdk_verified and #w.photoWrites==1,r.code)
        local patch=clone(targets); patch.ToneCurveName2012='Custom'
        assert(eq(w.photoWrites[1],patch))
        local expected=clone(master); for key,value in pairs(patch) do expected[key]=value end
        assert(eq(r.snapshot.settings,expected) and eq(w.source.settings,master) and eq(s.settings,master))
        local noop=w:run(w.executor,w:applyJob(r.snapshot,targets))
        assert(noop.ok and not noop.changed and #w.photoWrites==1,noop.code)
    end)
end
testRaw('B owned RAW four-channel write leaves master and missing fields unchanged',function(w)
    w:curveSupport()
    local s=w:emptyWork(); local params={}
    for i,def in ipairs(Params.curves) do params[def.name]={0,0,100,80+i,255,255} end
    params.Exposure2012=1
    local r=w:run(w.executor,w:applyJob(s,params))
    assert(r.ok and r.changed and #w.photoWrites==1 and #w.sets==6,r.code)
    assert(r.snapshot.photo_id==s.photo_id and eq(w.source.settings,s.settings))
    for _,def in ipairs(Params.curves) do assert(Params.curveEqual(r.snapshot.params[def.name],params[def.name])) end
end)
-- P7b: all export files/directories/handles are in-memory SDK doubles.
local Json = require 'Json'
local function liveJob(w)
    local job = w:job('live_selection'); job.path = nil; return job
end
local function live(w) return w:run(w.executor, liveJob(w)) end
local function previewJpeg(width, height)
    return string.char(255,216,255,192,0,11,8,math.floor(height/256),height%256,
        math.floor(width/256),width%256,1,1,17,0,255,217)
end
local function previewSdk(w)
    w.disk, w.dirs, w.deleted, w.created = {}, {['/tmp']=true}, {}, {}
    w.exports, w.renders, w.reads, w.opens, w.closes, w.openHandles = 0, 0, 0, 0, 0, 0
    w.candidates, w.uuidCalls = {}, 0
    w.sdk.LrUUID = {generateUUID=function()
        w.uuidCalls = w.uuidCalls + 1
        w:event('uuid')
        return string.format('12345678-1234-4321-8123-%012x', w.uuidCalls)
    end}
    w.sdk.LrPathUtils = {
        getStandardFilePath=function(key) assert(key == 'temp'); w:event('temp'); return w.tempRoot or '/tmp' end,
        child=function(parent, leaf)
            w:event('child')
            local path = w.childPath or (parent .. '/' .. leaf)
            w.candidates[#w.candidates+1] = path
            if w.collisionAll or (w.collision and #w.candidates == 1) then w.dirs[path] = true end
            return path
        end,
        parent=function(path) w:event('parent'); return path:match('^(.*)/[^/]+$') end,
    }
    w.sdk.LrFileUtils = {
        exists=function(path)
            w:event('exists', path)
            if path == w.sourcePath then return not w.missingFile and 'file' or nil end
            return w.dirs[path] and 'directory' or (w.disk[path] and 'file' or nil)
        end,
        createAllDirectories=function(path)
            assert(not w.dirs[path] and not w.disk[path], 'never claim an existing directory')
            assert(path:match('^/tmp/palantir%-preview%-'))
            w.created[#w.created+1] = path
            w.dirs[path] = not w.createMissing or nil
            w:event('mkdir', path)
            return true
        end,
        delete=function(path)
            assert(path == w.created[#w.created], 'only delete an owned temp directory')
            w.deleted[#w.deleted+1] = path
            w:event('delete', path)
            if w.deleteFail then return false end
            w.dirs[path] = nil
            for file in pairs(w.disk) do if file:sub(1,#path+1) == path .. '/' then w.disk[file] = nil end end
            return true
        end,
    }
    w.sdk.LrExportSession = function(args)
        w.exports = w.exports + 1
        w.exportArgs = args
        assert(#args.photosToExport == 1 and args.photosToExport[1] == (w.target or w.selected[1]))
        local directory = args.exportSettings.export_destinationPathPrefix
        local path = directory .. '/preview.jpg'
        w:event('factory', args)
        return {
            doExportOnCurrentTask=function()
                w.renders = w.renders + 1
                w.disk[path] = w.previewBytes or previewJpeg(256,128)
                w:event('export', path)
            end,
            renditions=function(_, options)
                assert(options.stopOnError == true)
                w:event('renditions')
                local n = 0
                return function()
                    n = n + 1; w:event('iterator', n)
                    if n > (w.renditionCount or 1) then return end
                    return n, {waitForRender=function()
                        w:event('render', path)
                        if w.renderFail then return false, 'private render error' end
                        if w.renderMissing then w.disk[path] = nil end
                        return true, w.renderPath or path
                    end}
                end
            end,
        }
    end
    io.open = function(path, mode)
        assert(mode == 'rb' and path == w.created[#w.created] .. '/preview.jpg', 'never read source/outside path')
        w.opens = w.opens + 1
        if w.openFail then return nil end
        w.openHandles = w.openHandles + 1
        w:event('open', path)
        return {
            read=function(_, size)
                assert(size == 512*1024+1, 'read must be bounded to limit + one sentinel byte')
                w.reads = w.reads + 1; w:event('read', size)
                if w.readNil then return nil end
                return w.disk[path]:sub(1, size)
            end,
            close=function()
                w.closes = w.closes + 1; w:event('close')
                if w.closeFail then return nil end
                w.openHandles = w.openHandles - 1
                return true
            end,
        }
    end
end
local function preview(w, edge)
    local job = w:job('export_preview'); job.max_edge = edge
    return w:run(w.executor, job)
end
local function cleaned(w)
    assert(w.openHandles == 0)
    for _, path in ipairs(w.created) do assert(not w.dirs[path]) end
    for _, path in ipairs(w.deleted) do assert(not w.dirs[path]) end
    assert(next(w.disk) == nil)
    readonly(w)
end

test('P7b live no-primary never treats filmstrip as selection', function(w)
    w.target = nil
    w.catalog.getTargetPhotos = function() error('filmstrip must not be read') end
    w.sdk.LrDate, w.sdk.LrFileUtils = nil, nil
    local result = live(w); assert(result.ok, result.code)
    assert(eq(result.selection, {catalog_id=w.catalog.path, instance_id='instance-A', has_primary=false,
        primary=Json.null, selection_count=0, truncated=false, selected_photos=Json.array(),
        active_sources=Json.array(), read_only=true}))
    local decoded = Json.decode(Json.encode(result))
    assert(decoded.selection.primary == Json.null and Json.isArray(decoded.selection.selected_photos)
        and Json.isArray(decoded.selection.active_sources) and not result.may_have_written)
    assert(w.executor.latest == nil and w.executor.counter == 0); readonly(w)
end)
for _, n in ipairs({1, 5, 100, 101, 10001}) do
    test('P7b live capped metadata and bounded selection count: ' .. n, function(w)
        selectMany(w, math.min(n, 101))
        for i = 102, n do w.selected[i] = w.other end
        if n > 100 then w.target = w.selected[101] end
        w.target.data.isVirtualCopy, w.target.data.copyName = true, 'Protected read only VC'
        local reads = 0
        w.hook = function(event) if event == 'raw:fileFormat' then reads = reads + 1 end end
        local result = live(w); assert(result.ok, result.code)
        local s = result.selection
        assert(s.has_primary and s.read_only and s.primary.is_virtual_copy and s.primary.copy_name == 'Protected read only VC')
        assert(s.selection_count == math.min(n,10000) and s.truncated == (n > 100))
        assert(Json.isArray(s.selected_photos) and #s.selected_photos == math.min(n,100))
        assert(reads == 1 + math.min(n,100) and s.primary.is_primary == nil)
        for _, p in ipairs(s.selected_photos) do
            assert(p.is_primary == (p.photo_id == s.primary.photo_id) and p.file_format == 'TIFF')
            assert(p.catalog == nil and p.photo == nil and p.settings == nil)
        end
        readonly(w)
    end)
end
for _, spec in ipairs({{'missing', nil}, {'empty', ''}, {'spaces','  '}, {'long',string.rep('x',81)},
    {'control','RAW\n'}, {'c1','RAW\194\128'}, {'utf8',string.char(255)}, {'object',{}}, {'boolean',false},
    {'throw','throw'}, {'valid','future-format'}}) do
    test('P7b live file format safe bounded fallback: ' .. spec[1], function(w)
        w.source.data.fileFormat = spec[2]
        if spec[1] == 'throw' then w.hook = function(e) if e == 'raw:fileFormat' then error('private') end end end
        local r = live(w); assert(r.ok, r.code)
        local expected = spec[1] == 'valid' and 'future-format' or 'unknown'
        assert(r.selection.primary.file_format == expected and r.selection.selected_photos[1].file_format == expected)
        readonly(w)
    end)
end
for _, mode in ipairs({'missing','throw','bad-list','bad-entry','cap','unsafe'}) do
    test('P7b active sources are bounded and isolated: ' .. mode, function(w)
        local source = {type=function() return 'LrFolder' end, getName=function() return 'Photos' end,
            getPath=function() return '/photos' end}
        local sources = {source}
        if mode == 'bad-entry' then
            sources = {setmetatable({}, {__index=function() error('private') end}), source,
                {type=function() error('private') end}, source, false}
        elseif mode == 'cap' then
            sources = {}; for i=1,20 do sources[i]=source end
            sources[21] = setmetatable({}, {__index=function() error('must not inspect item 21') end})
        elseif mode == 'unsafe' then
            source.type=function() return string.rep('x',81) end
            source.getName=function() return '\194\128' end
            source.getPath=function() return '/photos/../private' end
        end
        if mode ~= 'missing' then
            w.catalog.getActiveSources = function()
                if mode == 'throw' then error('private') end
                if mode == 'bad-list' then return false end
                return sources
            end
        end
        local r = live(w); assert(r.ok, r.code)
        local items = r.selection.active_sources
        assert(Json.isArray(items))
        if mode == 'missing' or mode == 'throw' or mode == 'bad-list' then assert(#items == 0)
        elseif mode == 'unsafe' then assert(eq(items[1], {kind='unknown',name='unknown',path=Json.null}))
        else
            assert(#items == (mode == 'cap' and 20 or 2))
            assert(eq(items[1], {kind='LrFolder',name='Photos',path='/photos'}))
        end
        readonly(w)
    end)
end
for _, mode in ipairs({'no-catalog','bad-primary','bad-list','sparse','mixed','duplicate','not-selected',
    'foreign','path','copy-name','bad-id','getter-error','primary-drift'}) do
    test('P7b live selection anomalies fail closed: ' .. mode, function(w)
        local code = 'selection_ambiguous'
        if mode == 'no-catalog' then w.active=nil; code='no_catalog'
        elseif mode == 'bad-primary' then w.target=false
        elseif mode == 'bad-list' then w.selected=false
        elseif mode == 'sparse' then w.selected={[1]=w.source,[3]=w.other}
        elseif mode == 'mixed' then w.selected.extra=w.other
        elseif mode == 'duplicate' then w.selected[2]=w.source
        elseif mode == 'not-selected' then w.selected={w.other}
        elseif mode == 'foreign' then w.source.catalog={}; code='snapshot_invalid'
        elseif mode == 'path' then w.source.data.path='relative.jpg'; code='snapshot_invalid'
        elseif mode == 'copy-name' then w.source.data.copyName='bad\n'; code='snapshot_invalid'
        elseif mode == 'bad-id' then w.source.localIdentifier={}; code='snapshot_invalid'
        elseif mode == 'getter-error' then w.catalog.getTargetPhoto=function() error('private') end; code='sdk_error'
        else
            local reads=0
            w.hook=function(event)
                if event=='formatted:copyName' then reads=reads+1; if reads==2 then w.source.data.copyName='changed' end end
            end
            code='snapshot_unstable'
        end
        local r=live(w); failed(r,code); assert(r.selection==nil); readonly(w)
    end)
end
for _, event in ipairs({'raw:fileFormat','sources','source-name'}) do
    test('P7b optional live reads do not swallow cancellation: ' .. event, function(w)
        w.catalog.getActiveSources=function()
            w:event('sources'); return {{getName=function() w:event('source-name'); return 'name' end}}
        end
        w.yieldEvents = {[event]=true}
        w.hook=function(e) if e==event then w.alive=false end end
        failed(live(w),'cancelled'); readonly(w)
    end)
end
for _, action in ipairs({'live_selection','export_preview'}) do
    for _, key in ipairs({'extra','params','target','expected_token','workflow','mask','directory','output_path',
        'capability_request_id','operation','name','call','selector','origin_request_id','permit'}) do
        test('P7b executor strict keys: ' .. action .. ' ' .. key, function(w)
            local j=action=='live_selection' and liveJob(w) or w:job(action); j[key]=Json.null
            failed(w:run(w.executor,j),'invalid_job'); assert(#w.events==0); readonly(w)
        end)
    end
    for _, key in ipairs({'protocol','instance_id','server_epoch','request_id','action'}) do
        test('P7b executor requires field: ' .. action .. ' ' .. key, function(w)
            local j=action=='live_selection' and liveJob(w) or w:job(action); j[key]=nil
            failed(w:run(w.executor,j),'invalid_job'); assert(#w.events==0)
        end)
    end
    test('P7b read-only IDs preserve uncertainty only for writers: ' .. action, function(w)
        local j=action=='live_selection' and liveJob(w) or w:job(action)
        w.executor.timingIds[j.request_id]=true
        failed(w:run(w.executor,j),'duplicate_request')
        w.executor.timingIds[j.request_id]=nil
        w.executor.snapshotSeen[j.request_id]={fingerprint='old-writer',may_have_written=true}
        failed(w:run(w.executor,j),'invalid_job'); readonly(w)
    end)
end
for _, key in ipairs({'path','max_edge'}) do
    test('P7b live rejects forbidden ' .. key, function(w)
        local j=liveJob(w); j[key]=key=='path' and w.sourcePath or 1024
        failed(w:run(w.executor,j),'invalid_job'); readonly(w)
    end)
end
for _, value in ipairs({255,1281,1024.5,0/0,math.huge,-math.huge,'1024',true,false,{},Json.null}) do
    test('P7b preview rejects invalid edge: ' .. tostring(value), function(w)
        failed(preview(w,value),'invalid_job'); assert(#w.events==0); readonly(w)
    end)
end
for _, edge in ipairs({0,256,1024,1280}) do
    test('P7b preview successful bounded JPEG with exact export settings: ' .. edge, function(w)
        w.source.data.isVirtualCopy,w.source.data.copyName=true,'protected VC'
        local before=w:snapshot(w.executor)
        local latest,counter=w.executor.latest,w.executor.counter
        previewSdk(w)
        local actual=edge==0 and 1024 or edge
        w.previewBytes=previewJpeg(actual,128)
        local r=preview(w,edge~=0 and edge or nil); assert(r.ok,r.code)
        assert(eq(r.preview,{catalog_id=w.catalog.path,photo_id='10',path=w.sourcePath,is_virtual_copy=true,
            copy_name='protected VC',mime_type='image/jpeg',width=actual,height=128,size_bytes=#w.previewBytes,
            max_edge=actual,base64=require('Base64').encode(w.previewBytes),
            rendered_by='lightroom_export_session',xmp_applied=true,rendered_by_lr=true,
            color_space='sRGB',snapshot_token='preview:12345678-1234-4321-8123-000000000001'}))
        assert(r.may_have_written==false and r.code=='ok')
        assert(w.executor.latest==latest and w.executor.counter==counter and latest.token==before.expected_token)
        local s=w.exportArgs.exportSettings
        for _, prefix in ipairs({'export_','LR_export_'}) do
            assert(s[prefix..'destinationType']=='specificFolder' and s[prefix..'destinationPathPrefix']==w.created[1]
                and s[prefix..'destinationPathSuffix']=='' and s[prefix..'useSubfolder']==false)
        end
        assert(s.LR_format=='JPEG' and s.LR_export_colorSpace=='sRGB' and s.LR_export_quality==.8
            and s.LR_jpeg_useLimitSize==false and s.LR_size_doConstrain==true and s.LR_size_resizeType=='longEdge'
            and s.LR_size_maxWidth==actual and s.LR_size_maxHeight==actual and s.LR_size_units=='pixels'
            and s.LR_size_doNotEnlarge==true and s.LR_outputSharpeningOn==false
            and s.LR_minimizeEmbeddedMetadata==true and s.LR_removeLocationMetadata==true
            and s.LR_watermarking_enabled==false and s.LR_reimportExportedPhoto==false)
        assert(w.exports==1 and w.renders==1 and w.opens==1 and w.reads==1 and w.closes==1); cleaned(w)
    end)
end
for _, mode in ipairs({'no-catalog','empty','multiple','mismatch','missing','ambiguous','nil-primary'}) do
    test('P7b preview existing singleton and file preflight: ' .. mode, function(w)
        previewSdk(w)
        local code='no_selection'
        if mode=='no-catalog' then w.active=nil; code='no_catalog'
        elseif mode=='empty' then w.target,w.selected=nil,{}
        elseif mode=='multiple' then w.selected={w.source,w.other}; code='multiple_selection'
        elseif mode=='mismatch' then w.target,w.selected=w.other,{w.other}; code='target_mismatch'
        elseif mode=='missing' then w.missingFile=true; code='file_unavailable'
        elseif mode=='ambiguous' then w.selected={w.other}; code='selection_ambiguous'
        else w.target=nil end
        failed(preview(w),code); assert(#w.created==0 and w.exports==0); readonly(w)
    end)
end
for _, spec in ipairs({{'renderFail','export_failed'}, {'renderMissing','export_failed'},
    {'openFail','export_failed'}, {'readNil','export_failed'}, {'createMissing','export_failed'},
    {'deleteFail','export_cleanup_failed'}, {'closeFail','export_cleanup_failed'}}) do
    test('P7b preview failure and resource cleanup: ' .. spec[1], function(w)
        local before=w:snapshot(w.executor); local latest,counter=w.executor.latest,w.executor.counter
        previewSdk(w); w[spec[1]]=true
        local r=preview(w); failed(r,spec[2])
        assert(r.preview==nil and #w.deleted==(spec[1]=='createMissing' and 0 or 1))
        assert(w.executor.latest==latest and w.executor.counter==counter)
        if spec[1]~='deleteFail' and spec[1]~='closeFail' then cleaned(w) end
        w[spec[1]]=nil
        assert(w:run(w.executor,w:applyJob(before,{})).ok)
    end)
end
for _, countValue in ipairs({0,2}) do
    test('P7b preview requires exactly one rendition: ' .. countValue, function(w)
        previewSdk(w); w.renditionCount=countValue
        failed(preview(w),'export_failed'); assert(w.reads==(countValue==0 and 0 or 1)); cleaned(w)
    end)
end
for _, path in ipairs({'/photos/synthetic-controller.tif','/outside/preview.jpg','/tmp/preview.jpg',
    '/tmp/../photos/preview.jpg','relative.jpg'}) do
    test('P7b preview rejects outside/source rendition before reading: ' .. path, function(w)
        previewSdk(w); w.renderPath=path
        failed(preview(w),'export_failed'); assert(w.opens==0); cleaned(w)
    end)
end
for _, mode in ipairs({'traversal','same-source','nested'}) do
    test('P7b preview rejects non-child rendition: ' .. mode, function(w)
        previewSdk(w)
        w.hook=function(event,path)
            if event=='export' then
                w.renderPath=w.created[1] .. (mode=='traversal' and '/..' or '/child') .. '/preview.jpg'
                if mode=='same-source' then w.source.data.path=path; w.renderPath=path end
            end
        end
        failed(preview(w),mode=='same-source' and 'snapshot_unstable' or 'export_failed'); cleaned(w)
    end)
end
for _, spec in ipairs({{'not-jpeg','bad'}, {'empty',''}, {'wide',previewJpeg(1025,128)},
    {'tall',previewJpeg(128,1025)}, {'zero',previewJpeg(0,128)}, {'truncated','\255\216\255\192'}}) do
    test('P7b preview validates JPEG dimensions: ' .. spec[1], function(w)
        previewSdk(w); w.previewBytes=spec[2]
        failed(preview(w),'export_failed'); cleaned(w)
    end)
end
for _, size in ipairs({512*1024,512*1024+1}) do
    test('P7b preview bounded read at byte limit: ' .. size, function(w)
        previewSdk(w); local header=previewJpeg(256,128)
        w.previewBytes=header..string.rep('x',size-#header)
        local r=preview(w)
        if size==512*1024 then
            assert(r.ok and r.preview.size_bytes==size and #r.preview.base64==4*math.ceil(size/3),r.code)
            assert(#Json.encode(r)<1024*1024)
        else failed(r,'export_too_large'); assert(r.preview==nil) end
        assert(w.reads==1 and w.closes==1); cleaned(w)
    end)
end
for _, mode in ipairs({'collision','all-collisions','bad-root','bad-child'}) do
    test('P7b preview temp directory ownership: ' .. mode, function(w)
        previewSdk(w)
        if mode=='collision' then w.collision=true
        elseif mode=='all-collisions' then w.collisionAll=true
        elseif mode=='bad-root' then w.tempRoot='../photos'
        else w.childPath='/photos/existing' end
        local r=preview(w)
        if mode=='collision' then
            assert(r.ok and #w.candidates==2 and w.dirs[w.candidates[1]],r.code)
            assert(w.deleted[1]==w.candidates[2]); cleaned(w)
        else
            failed(r,'export_failed'); assert(#w.created==0 and #w.deleted==0 and w.exports==0)
            if mode=='all-collisions' then assert(#w.candidates==100) end
        end
    end)
end
for _, event in ipairs({'mkdir','factory','export','renditions','iterator','render','read','close','delete'}) do
    test('P7b export SDK exceptions clean without leaking error text: ' .. event, function(w)
        previewSdk(w)
        w.hook=function(e) if e==event then error('private SDK details') end end
        local r=preview(w)
        failed(r,(event=='close' or event=='delete') and 'export_cleanup_failed' or 'export_failed')
        assert(r.preview==nil and #w.deleted==1)
        if event~='close' and event~='delete' then cleaned(w) end
    end)
end
for _, event in ipairs({'temp','child','mkdir','factory','export','renditions','iterator','render','open','read','close','delete'}) do
    test('P7b preview cancellation finally at ' .. event, function(w)
        previewSdk(w); w.yieldEvents={[event]=true}
        w.hook=function(e) if e==event then w.alive=false end end
        failed(preview(w),'cancelled'); cleaned(w)
    end)
end
for _, mode in ipairs({'cancel','render','oversize','close','exists'}) do
    test('P7b cleanup failure overrides result/error/cancellation: ' .. mode, function(w)
        previewSdk(w); w.deleteFail=true
        if mode=='cancel' then w.hook=function(e) if e=='export' then w.alive=false end end
        elseif mode=='render' then w.renderFail=true
        elseif mode=='oversize' then w.previewBytes=string.rep('x',512*1024+1)
        elseif mode=='close' then w.closeFail=true
        else w.hook=function(e) if e=='exists' and #w.deleted>0 then error('cannot confirm deletion') end end end
        local r=preview(w); failed(r,'export_cleanup_failed'); assert(r.preview==nil and #w.deleted==1)
        if w.opens>0 then assert(w.closes==1) end
    end)
end
for _, event in ipairs({'formatted:copyName','mkdir','factory','export','render','read','delete'}) do
    for _, mode in ipairs({'selection','catalog','path','copy-name','virtual','multi','empty'}) do
        test('P7b preview identity/selection drift: ' .. event .. ' ' .. mode, function(w)
            previewSdk(w); local changed=false
            w.hook=function(e)
                if e~=event or changed then return end
                changed=true
                if mode=='selection' then w.target,w.selected=w.other,{w.other}
                elseif mode=='catalog' then w.active=clone(w.catalog)
                elseif mode=='path' then w.source.data.path='/photos/moved.tif'
                elseif mode=='copy-name' then w.source.data.copyName='changed'
                elseif mode=='virtual' then w.source.data.isVirtualCopy=true
                elseif mode=='multi' then w.selected={w.source,w.other}
                else w.target,w.selected=nil,{} end
            end
            local r=preview(w)
            -- The first identity getter defines the baseline; a name/VC change
            -- before it returns is already part of that initial observation.
            if event=='formatted:copyName' and (mode=='path' or mode=='copy-name' or mode=='virtual') then
                if mode=='path' then failed(r,'target_mismatch') else assert(r.ok,r.code) end
            else failed(r,'snapshot_unstable') end
            assert(changed); cleaned(w)
        end)
    end
end
test('P7b live success/failure preserves the token and its original TTL', function(w)
    local before=w:snapshot(w.executor); local latest,counter=w.executor.latest,w.executor.counter
    assert(live(w).ok)
    w.target,w.selected=nil,{w.source,w.other}; assert(live(w).ok)
    w.active=nil; failed(live(w),'no_catalog')
    w.active,w.target,w.selected=w.catalog,w.source,{w.source}
    assert(w.executor.latest==latest and w.executor.counter==counter)
    w.time=latest.issuedAt+30
    failed(w:run(w.executor,w:applyJob(before,{})),'token_expired'); readonly(w)
end)
test('P7b preview never refreshes token TTL and final envelope failure preserves token', function(w)
    local before=w:snapshot(w.executor); local latest,counter=w.executor.latest,w.executor.counter
    previewSdk(w); w.source.data.copyName=string.rep('x',1024*1024)
    failed(preview(w),'result_invalid'); cleaned(w)
    assert(w.executor.latest==latest and w.executor.counter==counter)
    w.source.data.copyName=''; w.time=latest.issuedAt+30
    assert(preview(w).ok)
    assert(w.executor.latest==latest and w.executor.counter==counter)
    failed(w:run(w.executor,w:applyJob(before,{})),'token_expired')
end)
for _, mode in ipairs({'cancel','cleanup','oversize','drift','invalid-job'}) do
    test('P7b preview preserves exact baseline on every failure domain: '..mode,function(w)
        local before=w:snapshot(w.executor); local latest,counter=w.executor.latest,w.executor.counter
        local saved=clone(latest)
        previewSdk(w)
        if mode=='cancel' then w.hook=function(e) if e=='read' then w.alive=false end end
        elseif mode=='cleanup' then w.deleteFail=true
        elseif mode=='oversize' then w.previewBytes=string.rep('x',512*1024+1)
        elseif mode=='drift' then w.hook=function(e) if e=='export' then w.target,w.selected=w.other,{w.other} end end end
        local job=w:job('export_preview'); if mode=='invalid-job' then job.target={} end
        local r=w:run(w.executor,job)
        failed(r,({cancel='cancelled',cleanup='export_cleanup_failed',oversize='export_too_large',
            drift='snapshot_unstable',['invalid-job']='invalid_job'})[mode])
        assert(w.executor.latest==latest and w.executor.counter==counter and eq(latest,saved))
        w.alive,w.hook,w.target,w.selected=true,nil,w.source,{w.source}
        assert(w:run(w.executor,w:applyJob(before,{})).ok)
    end)
end
for _, mode in ipairs({'true-but-present','throw-after-delete','false-but-absent'}) do
    test('P7b cleanup confirms absence independently of delete return: '..mode,function(w)
        previewSdk(w)
        local remove=w.sdk.LrFileUtils.delete
        w.sdk.LrFileUtils.delete=function(path)
            if mode=='true-but-present' then w.deleted[#w.deleted+1]=path; return true end
            remove(path)
            if mode=='throw-after-delete' then error('private failure after delete') end
            return false
        end
        local r=preview(w)
        if mode=='false-but-absent' then assert(r.ok,r.code); cleaned(w)
        else failed(r,'export_cleanup_failed'); assert(r.preview==nil and #w.deleted==1) end
    end)
end
for _, name in ipairs({'LrPathUtils','LrExportSession','LrUUID'}) do
    test('P7b preview missing namespace before resource ownership: '..name,function(w)
        previewSdk(w); w.sdk[name]=nil
        failed(preview(w),'sdk_unavailable'); assert(#w.created==0 and #w.deleted==0)
    end)
end
test('P7b callable export factory with hidden metatable',function(w)
    previewSdk(w)
    local factory=w.sdk.LrExportSession
    w.sdk.LrExportSession=setmetatable({}, {__metatable=false,__call=function(_,args) return factory(args) end})
    assert(preview(w).ok); cleaned(w)
end)
test('P7b live result budget failure does not clear baseline',function(w)
    local before=w:snapshot(w.executor); local latest,counter=w.executor.latest,w.executor.counter
    selectMany(w,100)
    for _,photo in ipairs(w.selected) do
        photo.data.path='/'..string.rep('"',4095); photo.data.copyName=string.rep('"',4096)
    end
    failed(live(w),'result_invalid')
    assert(w.executor.latest==latest and w.executor.counter==counter and latest.token==before.expected_token)
    readonly(w)
end)
-- P0-1: no thumbnail substitution, Apply-token effects, or stale develop receipts.
test('P0-1 preview provenance uses final export and an independent observation token',function(w)
    local before=w:snapshot(w.executor)
    local latest,counter,saved=w.executor.latest,w.executor.counter,clone(w.executor.latest)
    previewSdk(w)
    w.source.requestJpegThumbnail=function() error('P7b direct export must not wait for cached thumbnail') end
    local a,b=preview(w),preview(w)
    assert(a.ok and b.ok and a.preview.rendered_by_lr==true and a.preview.color_space=='sRGB')
    assert(a.preview.snapshot_token~=b.preview.snapshot_token)
    assert(a.preview.snapshot_token~=before.expected_token and b.preview.snapshot_token~=before.expected_token)
    assert(w.executor.latest==latest and w.executor.counter==counter and eq(latest,saved))
    assert(w.exports==2 and w.renders==2 and w.sleeps==1); cleaned(w)
    local job=w:applyJob(before,{})
    job.expected_token=a.preview.snapshot_token
    failed(w:run(w.executor,job),'stale_token')
    assert(w.executor.latest==latest and eq(latest,saved))
    assert(w:run(w.executor,w:applyJob(before,{})).ok)
end)
for _,event in ipairs({'mkdir','factory','export','render','read','close','delete'}) do
    for _,mode in ipairs({'scalar','nested','added','removed','lastEditTime','editCount','missing-file'}) do
        test('P0-1 preview complete develop drift fails closed: '..event..' '..mode,function(w)
            local before=w:snapshot(w.executor)
            local latest,counter,saved=w.executor.latest,w.executor.counter,clone(w.executor.latest)
            previewSdk(w); w.sharedSettings=true; w.yieldEvents={[event]=true}
            local changed=false
            w.hook=function(e)
                if e~=event or changed then return end; changed=true
                if mode=='scalar' then w.source.settings.Exposure2012=1
                elseif mode=='nested' then w.source.settings.Nested.masks[1].amount=99
                elseif mode=='added' then w.source.settings.FutureField={1,2,3}
                elseif mode=='removed' then w.source.settings.WhiteBalance=nil
                elseif mode=='missing-file' then w.missingFile=true
                else w.source.data[mode]=w.source.data[mode]+1 end
            end
            local r=preview(w)
            failed(r,mode=='missing-file' and 'file_unavailable' or 'snapshot_unstable')
            assert(changed and r.preview==nil and w.executor.latest==latest and w.executor.counter==counter)
            assert(eq(latest,saved) and latest.token==before.expected_token); cleaned(w)
        end)
    end
end
for _,event in ipairs({'settings','raw:lastEditTime','raw:editCount'}) do
    for _,stage in ipairs({'before','after','cleanup'}) do
        for _,mode in ipairs({'throw','cancel'}) do
            test('P0-1 develop witness failure: '..event..' '..stage..' '..mode,function(w)
                local before=w:snapshot(w.executor)
                local latest,counter,saved=w.executor.latest,w.executor.counter,clone(w.executor.latest)
                previewSdk(w); w.yieldEvents={[event]=true}
                local hit=false
                w.hook=function(e)
                    local ready=stage=='before' or (stage=='after' and w.renders>0)
                        or (stage=='cleanup' and #w.deleted>0)
                    if e==event and ready then
                        hit=true
                        if mode=='throw' then error('private SDK witness error') else w.alive=false end
                    end
                end
                local r=preview(w)
                failed(r,mode=='cancel' and 'cancelled' or stage=='cleanup' and 'sdk_error' or 'export_failed')
                assert(hit and r.preview==nil and w.executor.latest==latest and w.executor.counter==counter)
                assert(eq(latest,saved) and latest.token==before.expected_token); cleaned(w)
            end)
        end
    end
end
for _,mode in ipairs({'array','null','boolean','cycle','deep','invalid-number','revision','revision-drift'}) do
    test('P0-1 malformed develop witness never exports: '..mode,function(w)
        previewSdk(w)
        local invalid={}
        if mode=='array' then invalid=Json.array()
        elseif mode=='null' then invalid=Json.null
        elseif mode=='boolean' then invalid=false
        elseif mode=='cycle' then invalid.self=invalid
        elseif mode=='deep' then local at=invalid; for _=1,40 do at.next={}; at=at.next end
        elseif mode=='invalid-number' then invalid.value=0/0
        elseif mode=='revision' then w.source.data.editCount='1' end
        w.source.getDevelopSettings=function()
            if mode=='revision-drift' then w.source.data.editCount=w.source.data.editCount+1 end
            return invalid
        end
        local r=preview(w)
        failed(r,mode=='revision-drift' and 'snapshot_unstable'
            or mode=='invalid-number' and 'export_failed' or 'snapshot_invalid')
        assert(r.preview==nil and w.exports==0 and #w.created==0); cleaned(w)
    end)
end
test('P0-1 absent revision fields still compare full settings',function(w)
    previewSdk(w); w.source.data.lastEditTime,w.source.data.editCount=nil,nil
    assert(preview(w).ok); cleaned(w)
    w.hook=function(e) if e=='export' then w.source.settings.Nested.masks[1].amount=88 end end
    local r=preview(w); failed(r,'snapshot_unstable'); assert(r.preview==nil); cleaned(w)
end)
test('P0-1 cleanup failure outranks develop drift',function(w)
    previewSdk(w); w.deleteFail=true
    w.hook=function(e) if e=='export' then w.source.settings.Exposure2012=2 end end
    local r=preview(w); failed(r,'export_cleanup_failed')
    assert(r.preview==nil and #w.deleted==1); readonly(w)
end)
-- Independent-review regressions: private directory ownership and live selection races.
for _, mode in ipairs({'missing-method','throw','nil','malformed','cancel'}) do
    test('P7b review UUID fails closed before claiming paths: '..mode,function(w)
        previewSdk(w)
        if mode=='missing-method' then w.sdk.LrUUID.generateUUID=nil
        else w.sdk.LrUUID.generateUUID=function()
            if mode=='throw' then error('private UUID failure') end
            if mode=='nil' then return nil end
            if mode=='malformed' then return '../not-a-uuid' end
            w.alive=false; coroutine.yield('sdk-yield')
            return '12345678-1234-4321-8123-123456789abc'
        end end
        failed(preview(w),mode=='missing-method' and 'sdk_unavailable' or mode=='cancel' and 'cancelled' or 'export_failed')
        assert(#w.candidates==0 and #w.created==0 and #w.deleted==0); readonly(w)
    end)
end
test('P7b review fresh UUID isolates module reloads with identical clocks and sequences',function(w)
    previewSdk(w)
    w.sdk.LrFileUtils.delete=function(path)
        local owned=false
        for _,created in ipairs(w.created) do if path==created then owned=true end end
        assert(owned and w.dirs[path]); w.deleted[#w.deleted+1]=path
        w.dirs[path]=nil
        for file in pairs(w.disk) do if file:sub(1,#path+1)==path..'/' then w.disk[file]=nil end end
        return true
    end
    local factory=assert(loadfile(root..'plugins/LRDevelopAgent.lrplugin/BridgeCommands.lua'))
    local one,two=factory(),factory() -- Two independent module-local counters start at zero.
    local first=one.new({instanceId='instance-A',alive=function() return true end})
    local second=two.new({instanceId='instance-A',alive=function() return true end})
    local firstPath,secondPath
    w.hook=function(event)
        if event~='export' or firstPath then return end
        firstPath=w.created[1]
        assert(w.dirs[firstPath])
        coroutine.yield('sdk-yield') -- Keep the first export alive while the second runs.
    end
    local task=coroutine.create(function() return first:execute(w:job('export_preview')) end)
    local ok,yielded=coroutine.resume(task); assert(ok and yielded=='sdk-yield' and firstPath)
    local r=w:run(second,w:job('export_preview')); assert(r.ok,r.code)
    secondPath=w.created[2]
    assert(firstPath~=secondPath and firstPath:match('%-1$') and secondPath:match('%-1$'))
    assert(firstPath:find('12345678-1234-4321-8123-000000000001',1,true))
    assert(secondPath:find('12345678-1234-4321-8123-000000000002',1,true))
    assert(w.dirs[firstPath] and not w.dirs[secondPath] and w.deleted[1]==secondPath)
    -- Cancel the suspended first run before it opens a handle; only its own path
    -- may be removed, even though another independent module completed meanwhile.
    first.ctx.alive=function() return false end
    local resumed,result=coroutine.resume(task)
    assert(resumed and coroutine.status(task)=='dead'); failed(result,'cancelled')
    assert(w.deleted[2]==firstPath and w.uuidCalls==2); cleaned(w)
end)
for _, mode in ipairs({'directory','file'}) do
    test('P7b review final absence check never reuses a competing '..mode,function(w)
        previewSdk(w)
        local exists=w.sdk.LrFileUtils.exists
        local checks,foreign={},nil
        w.sdk.LrFileUtils.exists=function(path)
            checks[path]=(checks[path] or 0)+1
            if path==w.candidates[1] and checks[path]==1 then
                -- The advisory check captured absence, then a competing owner
                -- appeared before the final adjacent check/create block.
                foreign=path
                if mode=='directory' then w.dirs[path]=true else w.disk[path]='foreign' end
                coroutine.yield('sdk-yield')
                return nil
            end
            return exists(path)
        end
        local create=w.sdk.LrFileUtils.createAllDirectories
        w.sdk.LrFileUtils.createAllDirectories=function(path)
            assert(path~=foreign and w.events[#w.events]=='exists', 'no yield-capable call between final check/create')
            return create(path)
        end
        local r=preview(w); assert(r.ok,r.code)
        assert(#w.candidates==2 and #w.created==1 and w.created[1]==w.candidates[2])
        assert(#w.deleted==1 and w.deleted[1]~=foreign and w.uuidCalls==2)
        assert(mode=='directory' and w.dirs[foreign] or w.disk[foreign]=='foreign')
        readonly(w)
    end)
end
for _, mode in ipairs({'false-absent','nil-absent','throw-absent','false-partial','throw-partial',
    'cancel-partial','unconfirmed','file-after-create'}) do
    test('P7b review failed create cleans only confirmed private directory: '..mode,function(w)
        previewSdk(w)
        local candidate,checks
        local exists=w.sdk.LrFileUtils.exists
        w.sdk.LrFileUtils.createAllDirectories=function(path)
            candidate=path; w.created[#w.created+1]=path
            if mode:find('partial',1,true) or mode=='unconfirmed' then w.dirs[path]=true end
            if mode=='file-after-create' then w.disk[path]='unowned-type' end
            if mode=='cancel-partial' then w.alive=false; coroutine.yield('sdk-yield') end
            if mode:find('throw',1,true) then error('private create failure') end
            if mode=='nil-absent' then return nil end
            return false
        end
        w.sdk.LrFileUtils.exists=function(path)
            if path==candidate then
                checks=(checks or 0)+1
                if mode=='unconfirmed' then error('cannot confirm directory ownership') end
            end
            return exists(path)
        end
        local r=preview(w)
        local uncertain=mode=='unconfirmed' or mode=='file-after-create'
        failed(r,uncertain and 'export_cleanup_failed' or mode=='cancel-partial' and 'cancelled' or 'export_failed')
        assert(r.preview==nil and w.exports==0 and checks==((mode:find('partial',1,true) and 2) or 1))
        if mode:find('partial',1,true) then assert(#w.deleted==1 and w.deleted[1]==candidate); cleaned(w)
        else assert(#w.deleted==0) end
        if mode=='unconfirmed' then assert(w.dirs[candidate]) end
        if mode=='file-after-create' then assert(w.disk[candidate]=='unowned-type') end
    end)
end
for _, event in ipairs({'targets','targets-after-return','second-targets'}) do
    for _, mode in ipairs({'nil-filmstrip','new-primary','catalog-object','catalog-id','primary-id'}) do
        test('P7b review refuses selection drift before metadata: '..event..' '..mode,function(w)
            local before=w:snapshot(w.executor); local latest,counter=w.executor.latest,w.executor.counter
            w.events={}
            local reads,changed,metadata=0,false,0
            local function drift()
                changed=true
                if mode=='nil-filmstrip' then w.target=nil; selectMany(w,101)
                elseif mode=='new-primary' then w.target=w.other; w.selected={w.other}
                elseif mode=='catalog-object' then w.active=clone(w.catalog)
                elseif mode=='catalog-id' then w.catalog.path='/catalog/changed.lrcat'
                else w.source.localIdentifier=99 end
                coroutine.yield('sdk-yield')
            end
            w.catalog.getTargetPhotos=function()
                reads=reads+1
                if event=='targets' and reads==1 or event=='second-targets' and reads==2 then drift() end
                local captured=w.selected
                if event=='targets-after-return' and reads==1 then drift() end
                return captured
            end
            w.hook=function(e)
                if e:match('^raw:') or e:match('^formatted:') then metadata=metadata+1 end
            end
            local r=live(w); failed(r,'snapshot_unstable')
            assert(changed and metadata==0 and r.selection==nil)
            assert(w.executor.latest==latest and w.executor.counter==counter and latest.token==before.expected_token)
            readonly(w)
        end)
    end
end
for _, mode in ipairs({'list','count','shared-list','primary-handle'}) do
    test('P7b review bounded handle/count recheck precedes metadata: '..mode,function(w)
        selectMany(w,3)
        local reads,metadata=0,0
        w.catalog.getTargetPhotos=function()
            reads=reads+1
            if reads==2 then
                if mode=='count' then w.selected[4]=w.other
                elseif mode=='list' then w.selected={w.source,w.other,w.selected[3]}
                elseif mode=='shared-list' then w.selected[2]=w.other
                else w.target=clone(w.source); w.target.catalog=w.catalog; w.selected[1]=w.target end
                coroutine.yield('sdk-yield')
            end
            return w.selected
        end
        w.hook=function(e) if e:match('^raw:') or e:match('^formatted:') then metadata=metadata+1 end end
        failed(live(w),'snapshot_unstable'); assert(reads==2 and metadata==0); readonly(w)
    end)
end
for _, event in ipairs({'sources','source-name','source-throws'}) do
    for _, mode in ipairs({'nil-filmstrip','primary','catalog','catalog-id','handles','count','id','empty','nil-to-primary'}) do
        test('P7b review source getter selection drift: '..event..' '..mode,function(w)
            local before=w:snapshot(w.executor); local latest,counter=w.executor.latest,w.executor.counter
            selectMany(w,3)
            if mode=='nil-to-primary' then w.target=nil end
            local changed,metadataAfter=false,0
            local function drift()
                changed=true
                if mode=='nil-filmstrip' then w.target=nil; selectMany(w,101)
                elseif mode=='primary' then w.target=w.other
                elseif mode=='catalog' then w.active=clone(w.catalog)
                elseif mode=='catalog-id' then w.catalog.path='/catalog/changed.lrcat'
                elseif mode=='handles' then w.selected[2]=w.other
                elseif mode=='count' then w.selected[4]=w.other
                elseif mode=='id' then w.selected[2].localIdentifier=999
                elseif mode=='empty' then w.target,w.selected=nil,{}
                else w.target=w.source end
                coroutine.yield('sdk-yield')
            end
            w.catalog.getActiveSources=function()
                if event=='sources' or event=='source-throws' then drift() end
                if event=='source-throws' then error('optional source failure after drift') end
                return {{getName=function()
                    if event=='source-name' then drift() end
                    return 'Folder'
                end}}
            end
            w.hook=function(e)
                if changed and (e:match('^raw:') or e:match('^formatted:')) then metadataAfter=metadataAfter+1 end
            end
            local r=live(w); failed(r,'snapshot_unstable')
            assert(changed and r.selection==nil and metadataAfter==0)
            assert(w.executor.latest==latest and w.executor.counter==counter and latest.token==before.expected_token)
            readonly(w)
        end)
    end
end
test('P7b review stable nil primary never enumerates filmstrip during final guards',function(w)
    w.target=nil
    w.catalog.getTargetPhotos=function() error('must not enumerate filmstrip') end
    w.catalog.getActiveSources=function() coroutine.yield('sdk-yield'); return {} end
    local r=live(w); assert(r.ok and r.selection.primary==Json.null and r.selection.selection_count==0,r.code)
    readonly(w)
end)
test('P7b review unconfirmed directory ownership outranks concurrent cancellation',function(w)
    previewSdk(w)
    local exists=w.sdk.LrFileUtils.exists
    local candidate
    w.sdk.LrFileUtils.createAllDirectories=function(path)
        candidate=path; w.dirs[path]=true; w.alive=false
        error('partial create failed after cancellation')
    end
    w.sdk.LrFileUtils.exists=function(path)
        if path==candidate then error('ownership confirmation failed') end
        return exists(path)
    end
    local r=preview(w); failed(r,'export_cleanup_failed')
    assert(candidate and w.dirs[candidate] and #w.deleted==0 and r.preview==nil)
    readonly(w)
end)
for _, mode in ipairs({'nil-filmstrip','catalog','list','id'}) do
    test('P7b review final selection witness can itself yield without leaking filmstrip: '..mode,function(w)
        local sourcesRead=false
        w.catalog.getActiveSources=function() sourcesRead=true; return {} end
        w.catalog.getTargetPhotos=function()
            if sourcesRead then
                if mode=='nil-filmstrip' then w.target=nil; selectMany(w,101)
                elseif mode=='catalog' then w.active=clone(w.catalog)
                elseif mode=='list' then w.selected={w.source,w.other}
                else w.source.localIdentifier=99 end
                coroutine.yield('sdk-yield')
            end
            return w.selected
        end
        local after=0
        w.hook=function(e) if sourcesRead and (e:match('^raw:') or e:match('^formatted:')) then after=after+1 end end
        local r=live(w); failed(r,'snapshot_unstable'); assert(sourcesRead and after==0 and r.selection==nil)
        readonly(w)
    end)
end
test('P7b preview nil primary plus one filmstrip photo never exports or consumes token',function(w)
    w.target=nil
    -- Legacy snapshot still accepts its singleton fallback; preview must not.
    local before=w:snapshot(w.executor)
    assert(before.photo_id=='10' and w.target==nil)
    local latest,counter=w.executor.latest,w.executor.counter
    local baseline=clone(latest)
    previewSdk(w)
    local metadata,filmstrip=0,0
    w.catalog.getTargetPhotos=function() filmstrip=filmstrip+1; return {w.source} end
    w.hook=function(event)
        if event:match('^raw:') or event:match('^formatted:') then metadata=metadata+1 end
    end
    local r=preview(w); failed(r,'no_selection')
    assert(r.preview==nil and filmstrip==0 and metadata==0 and w.exports==0 and w.renders==0)
    assert(#w.created==0 and #w.deleted==0 and w.opens==0)
    assert(w.executor.latest==latest and w.executor.counter==counter and eq(latest,baseline))
    readonly(w)
    w.hook=nil; w.target=w.source
    assert(w:run(w.executor,w:applyJob(before,{})).ok, 'original token remains usable')
end)
for _, event in ipairs({'targets','formatted:copyName','mkdir','factory','export','render','read','close','delete'}) do
    test('P7b preview primary loss retains singleton filmstrip but fails drift: '..event,function(w)
        local before=w:snapshot(w.executor)
        local latest,counter=w.executor.latest,w.executor.counter
        local baseline=clone(latest)
        previewSdk(w); w.events={}
        local changed=false
        w.hook=function(actual)
            if actual==event and not changed then
                changed=true; w.target=nil
                assert(#w.selected==1 and w.selected[1]==w.source)
                coroutine.yield('sdk-yield')
            end
        end
        local r=preview(w); failed(r,'snapshot_unstable')
        assert(changed and r.preview==nil)
        if event=='targets' or event=='formatted:copyName' or event=='mkdir' or event=='factory' then
            assert(w.renders==0, 'lost primary must not start an export')
        else assert(w.renders==1) end
        if event=='targets' then
            for _,actual in ipairs(w.events) do
                assert(not actual:match('^raw:') and not actual:match('^formatted:'), 'filmstrip metadata must not be read')
            end
        end
        assert(w.executor.latest==latest and w.executor.counter==counter and eq(latest,baseline))
        cleaned(w)
        w.hook=nil; w.target=w.source
        assert(w:run(w.executor,w:applyJob(before,{})).ok)
    end)
end
for _, tagged in ipairs({false,true}) do
    test('P7b live primary with stable empty selection returns explicit array: '..tostring(tagged),function(w)
        local before=w:snapshot(w.executor)
        local latest,counter=w.executor.latest,w.executor.counter
        local baseline=clone(latest)
        w.selected=tagged and Json.array() or {}
        w.yieldEvents={targets=true}
        local r=live(w); assert(r.ok and r.code=='ok' and r.may_have_written==false,r.code)
        local expected={catalog_id=w.catalog.path,instance_id='instance-A',has_primary=true,
            primary={photo_id='10',path=w.sourcePath,file_format='TIFF',is_virtual_copy=false,copy_name=''},
            selection_count=0,truncated=false,selected_photos=Json.array(),active_sources=Json.array(),read_only=true}
        assert(eq(r.selection,expected) and Json.isArray(r.selection.selected_photos))
        local wire=Json.decode(Json.encode(r)).selection
        assert(wire.has_primary and wire.primary.photo_id=='10' and wire.primary.is_primary==nil)
        assert(Json.isArray(wire.selected_photos) and next(wire.selected_photos)==nil
            and wire.selection_count==0 and wire.truncated==false)
        assert(w.executor.latest==latest and w.executor.counter==counter and eq(latest,baseline))
        readonly(w)
        w.selected={w.source}; w.yieldEvents=nil
        assert(w:run(w.executor,w:applyJob(before,{})).ok)
    end)
end
for _, mode in ipairs({'nil','null','false','number','string'}) do
    test('P7b live non-list is not normalized to empty selection: '..mode,function(w)
        w.catalog.getTargetPhotos=function()
            if mode=='nil' then return nil end
            return ({null=Json.null,['false']=false,number=0,string=''})[mode]
        end
        local r=live(w); failed(r,'selection_ambiguous'); assert(r.selection==nil); readonly(w)
    end)
end
for _, stage in ipairs({'before-metadata','sources'}) do
    for _, startsEmpty in ipairs({false,true}) do
        test('P7b live empty selection still detects count drift: '..stage..' '..tostring(startsEmpty),function(w)
            local before=w:snapshot(w.executor)
            local latest,counter=w.executor.latest,w.executor.counter
            local baseline=clone(latest)
            w.selected=startsEmpty and {} or {w.source}
            local reads,changed=0,false
            local function change()
                w.selected=startsEmpty and {w.source} or {}
                changed=true; coroutine.yield('sdk-yield')
            end
            w.catalog.getTargetPhotos=function()
                reads=reads+1
                if stage=='before-metadata' and reads==2 then change() end
                return w.selected
            end
            w.catalog.getActiveSources=function()
                if stage=='sources' then change() end
                return {}
            end
            local r=live(w); failed(r,'snapshot_unstable')
            assert(changed and r.selection==nil and w.target==w.source)
            assert(w.executor.latest==latest and w.executor.counter==counter and eq(latest,baseline))
            readonly(w)
            w.catalog.getTargetPhotos=function() return {w.source} end
            assert(w:run(w.executor,w:applyJob(before,{})).ok)
        end)
    end
end
test('P7b preview primary with empty selection remains rejected',function(w)
    local before=w:snapshot(w.executor)
    local latest,counter=w.executor.latest,w.executor.counter
    previewSdk(w); w.selected={}
    local r=preview(w); failed(r,'multiple_selection')
    assert(r.preview==nil and w.exports==0 and #w.created==0)
    assert(w.executor.latest==latest and w.executor.counter==counter and latest.token==before.expected_token)
    readonly(w)
end)
local function p8Relative(w)
    w.source.settings.Temperature,w.source.settings.Tint=nil,nil
    w.source.settings.IncrementalTemperature,w.source.settings.IncrementalTint=0,-.25
end
local p8Modes={{'ConvertToGrayscale',true,false},{'ConvertToGrayscale',false,true},
    {'LensProfileEnable',0,1},{'AutoLateralCA',1,0},{'CameraProfile','Adobe Color','A&B <C> "D" \'E\''}}
for _,spec in ipairs(p8Modes) do
    local name,old,target=unpack(spec)
    for _,action in ipairs({'apply','work_apply'}) do
        test('P8 strict mode through '..action..': '..name..'/'..tostring(target),function(w)
            w.source.settings[name]=old
            local before=w:snapshot(w.executor)
            local job=w:applyJob(before,{[name]=target})
            if action=='work_apply' then
                job.action=action; job.workflow={mode='work',session_id='p8',candidate_id='a',version=1}
            end
            local result=w:run(w.executor,job)
            assert(result.ok and result.changed and result.sdk_verified,result.code)
            assert(result.snapshot.params[name]==target and type(result.snapshot.params[name])==type(target))
            assert(#w.sets==1 and w.sets[1].key==name and w.sets[1].value==target and w.source.settings[name]==old)
            if action=='work_apply' then assert(#result.evidence.write_targets==1) end
            local noop=w:run(w.executor,w:applyJob(result.snapshot,{[name]=target}))
            assert(noop.ok and not noop.changed and #w.sets==1 and w.prepares==1)
        end)
    end
    test('P8 mode unavailable without a legal current value: '..name,function(w)
        for _,bad in ipairs({{},Json.null}) do
            w.source.settings[name]=bad
            failed(w:run(w.executor,w:applyJob(w:snapshot(w.executor),{[name]=target})),'param_unavailable')
        end
        w.source.settings[name]=nil
        failed(w:run(w.executor,w:applyJob(w:snapshot(w.executor),{[name]=target})),'param_unavailable')
        assert(w.prepares==0 and w.module=='library'); untouched(w)
    end)
    local badValues={old,{},Json.null,type(target)=='string' and 1 or tostring(target),0.0000001,0.9999999}
    if type(target)~='boolean' then badValues[#badValues+1]=true; badValues[#badValues+1]=false end
    for _,bad in ipairs(badValues) do
        test('P8 mode readback rejects wrong type/value: '..name..'/'..tostring(bad),function(w)
            w.source.settings[name]=old
            w.hook=function(event,key) if event=='set:after' and key==name then w.target.settings[name]=bad end end
            local result=w:run(w.executor,w:applyJob(w:snapshot(w.executor),{[name]=target}))
            failed(result,'readback_mismatch',true)
            assert(#w.sets==1 and w.executor.latest==nil and result.readback_mismatches[name])
        end)
    end
    test('P8 controller wrong mode type is blocked before first setter: '..name,function(w)
        w.source.settings[name]=old
        local get=w.sdk.LrDevelopController.getValue
        w.sdk.LrDevelopController.getValue=function(key)
            if key==name then return {} end
            return get(key)
        end
        failed(w:run(w.executor,w:applyJob(w:snapshot(w.executor),{[name]=target})),'param_unavailable',true)
        assert(#w.sets==0 and w.source.settings[name]==old)
    end)
end
for _,name in ipairs({'IncrementalTemperature','IncrementalTint'}) do
    test('P8 relative WB companion, Custom, master preservation and no-op: '..name,function(w)
        p8Relative(w)
        local before=clone(w.source.settings)
        local result=w:run(w.executor,w:applyJob(w:snapshot(w.executor),{[name]=20}))
        assert(result.ok and result.changed and #w.sets==2,result.code)
        local other=name=='IncrementalTemperature' and 'IncrementalTint' or 'IncrementalTemperature'
        assert(result.snapshot.settings[name]==20 and result.snapshot.settings[other]==before[other])
        assert(result.snapshot.settings.WhiteBalance=='Custom' and result.snapshot.params.Temp==nil)
        assert(eq(w.source.settings,before) and w.sets[1].key=='IncrementalTemperature' and w.sets[2].key=='IncrementalTint')
        local noop=w:run(w.executor,w:applyJob(result.snapshot,{[name]=20}))
        assert(noop.ok and not noop.changed and #w.sets==2 and w.prepares==1)
    end)
    for _,bad in ipairs({'20',true,{},Json.null,21}) do
        test('P8 relative SDK mismatch remains a single attempt: '..name..'/'..tostring(bad),function(w)
            p8Relative(w)
            w.hook=function(event,key)
                if event=='set:after' and key=='IncrementalTint' then w.target.settings[name]=bad end
            end
            local result=w:run(w.executor,w:applyJob(w:snapshot(w.executor),{[name]=20}))
            failed(result,'readback_mismatch',true)
            assert(#w.sets==2 and w.executor.latest==nil and result.readback_mismatches[name])
        end)
    end
    for _,delta in ipairs({.0000005,.000002}) do
        test('P8 relative readback 1e-6 tolerance: '..name..'/'..delta,function(w)
            p8Relative(w)
            w.hook=function(event,key)
                if event=='set:after' and key=='IncrementalTint' then w.target.settings[name]=20+delta end
            end
            local result=w:run(w.executor,w:applyJob(w:snapshot(w.executor),{[name]=20}))
            if delta<.000001 then
                assert(result.ok and result.snapshot.params[name]==20+delta,result.code)
            else failed(result,'readback_mismatch',true) end
            assert(#w.sets==2)
        end)
    end
end
test('P8 relative unchanged family never changes As Shot',function(w)
    p8Relative(w); w.source.settings.IncrementalTint=0
    local result=w:run(w.executor,w:applyJob(w:snapshot(w.executor),{IncrementalTemperature=0,IncrementalTint=0}))
    assert(result.ok and not result.changed and result.snapshot.settings.WhiteBalance=='As Shot')
    untouched(w); assert(w.prepares==0)
end)
test('P8 relative companion recalculation is pinned back to its observed value',function(w)
    p8Relative(w)
    w.hook=function(event,key)
        if event=='set:after' and key=='IncrementalTemperature' then w.target.settings.IncrementalTint=50 end
    end
    local result=w:run(w.executor,w:applyJob(w:snapshot(w.executor),{IncrementalTemperature=20}))
    assert(result.ok and #w.sets==2 and result.snapshot.settings.IncrementalTint==-.25,result.code)
end)
test('P8 relative Custom must be confirmed by catalog readback',function(w)
    p8Relative(w); w.ignoreCustom=true
    local result=w:run(w.executor,w:applyJob(w:snapshot(w.executor),{IncrementalTemperature=20}))
    failed(result,'readback_mismatch',true)
    assert(result.readback_mismatches.WhiteBalance and #w.sets==2)
end)
for _,action in ipairs({'apply','work_apply'}) do
    test('P8 all typed invalid targets rejected before prepare: '..action,function(w)
        local bad={ConvertToGrayscale={0,1,'True','False','true'},LensProfileEnable={false,true,-1,2,.5,'1'},
            AutoLateralCA={false,true,-1,2,1.0000001,'0'},CameraProfile={false,true,0,'',' leading','trailing ',string.rep('x',201)},
            IncrementalTemperature={false,true,'1',-101,101,.5,1.0000001},IncrementalTint={false,true,'1',-101,101,.5}}
        for n=0,31 do bad.CameraProfile[#bad.CameraProfile+1]='a'..string.char(n)..'b' end
        bad.CameraProfile[#bad.CameraProfile+1]='a'..string.char(127)..'b'
        for name,values in pairs(bad) do
            for _,v in ipairs({{},Json.null,0/0,math.huge,-math.huge}) do values[#values+1]=v end
            for _,v in ipairs(values) do
                local job=w:applyJob(w:snapshot(w.executor),{[name]=v})
                if action=='work_apply' then
                    job.action=action; job.workflow={mode='work',session_id='p8',candidate_id='a',version=1}
                end
                failed(w:run(w.executor,job),'invalid_params')
            end
        end
        untouched(w); assert(w.prepares==0 and w.module=='library')
    end)
    test('P8 mixed WB invalidates the whole worker job: '..action,function(w)
        for _,a in ipairs({'Temp','Tint','Temperature'}) do
            for _,r in ipairs({'IncrementalTemperature','IncrementalTint'}) do
                local job=w:applyJob(w:snapshot(w.executor),{[a]=0,[r]=0,Exposure2012=1})
                if action=='work_apply' then
                    job.action=action; job.workflow={mode='work',session_id='p8',candidate_id='a',version=1}
                end
                failed(w:run(w.executor,job),'invalid_params')
            end
        end
        untouched(w); assert(w.prepares==0)
    end)
    test('P8 worker shared 64-entry budget across all types: '..action,function(w)
        p8Relative(w); w:curveSupport()
        local values={IncrementalTemperature=1,IncrementalTint=1,ToneCurvePV2012={0,0,100,90,255,255}}
        for _,spec in ipairs(p8Modes) do w.source.settings[spec[1]]=spec[2]; values[spec[1]]=spec[3] end
        local n=7
        for _,def in ipairs(Params.list) do
            if n<64 and def.name~='Temp' and def.name~='Tint' then
                values[def.name]=def.max; n=n+1
                -- Count no-ops too, while staying below the independent 1 MiB
                -- worst-case workflow receipt budget for actual write targets.
                w.source.settings[def.sdk]=def.max
            end
        end
        local function job()
            local j=w:applyJob(w:snapshot(w.executor),clone(values))
            if action=='work_apply' then
                j.action=action; j.workflow={mode='work',session_id='p8',candidate_id='a',version=1}
            end
            return j
        end
        local overflow=job(); overflow.params.GrainAmount=1
        failed(w:run(w.executor,overflow),'invalid_params'); untouched(w); assert(w.prepares==0)
        local result=w:run(w.executor,job())
        assert(result.ok and result.changed,result.code)
        for name,value in pairs(values) do assert(Params.valueEqual(name,result.snapshot.params[name],value),name) end
    end)
end
for _,format in ipairs({'RAW','DNG'}) do
    for _,spec in ipairs({{'ConvertToGrayscale',false,true},{'LensProfileEnable',0,1},
        {'AutoLateralCA',0,1},{'CameraProfile','Adobe Color','Adobe Neutral'},{'IncrementalTemperature',0,1}}) do
        testRaw('P8 new '..format..' copy writes remain blocked: '..spec[1],function(w)
            w.source.data.fileFormat=format
            if spec[1]=='IncrementalTemperature' then p8Relative(w) end
            w.source.settings[spec[1]]=spec[2]
            failed(w:run(w.executor,w:applyJob(w:snapshot(w.executor),{[spec[1]]=spec[3]})),
                'raw_vc_controller_write_blocked')
            untouched(w); assert(w.prepares==0 and w.module=='library')
        end)
    end
end
test('P8 incomplete, wrongly typed and mixed current WB families cannot be written',function(w)
    for _,relative in ipairs({'IncrementalTemperature','IncrementalTint'}) do
        for _,bad in ipairs({'missing',false,'0',101,-101}) do
            p8Relative(w)
            w.source.settings[relative]=bad=='missing' and nil or bad
            if bad=='missing' then w.source.settings[relative]=nil end
            failed(w:run(w.executor,w:applyJob(w:snapshot(w.executor),{IncrementalTemperature=20})),'param_unavailable')
        end
        for _,absolute in ipairs({'Temperature','Tint'}) do
            p8Relative(w); w.source.settings[absolute]=false
            failed(w:run(w.executor,w:applyJob(w:snapshot(w.executor),{[relative]=20})),'param_unavailable')
        end
    end
    untouched(w); assert(w.prepares==0)
end)
test('P8 200-character Unicode profile survives worker snapshot and readback',function(w)
    w.source.settings.CameraProfile='old'
    local value=string.rep('色',200)
    local result=w:run(w.executor,w:applyJob(w:snapshot(w.executor),{CameraProfile=value}))
    assert(result.ok and result.snapshot.params.CameraProfile==value and #w.sets==1,result.code)
end)
test('P8 ConvertToGrayscale allows async companion mixer key swaps to settle, still rejects unrelated drift',function(w)
    w.source.settings.ConvertToGrayscale=false
    w.source.settings.Saturation=0
    w.source.settings.HueAdjustmentRed=0
    w.source.settings.GrayMixerRed=nil
    local readsAfterSet=0
    w.hook=function(name,photo)
        if name=='settings' and #w.sets>0 and photo==w.target then
            readsAfterSet=readsAfterSet+1
            if readsAfterSet==2 then
                -- Simulate LR 16.0.1 async swap of grayscale/color mixer keys after poll 1
                photo.settings.GrayMixerRed=0
                photo.settings.HueAdjustmentRed=nil
                photo.settings.Saturation=nil
            end
        end
    end
    local result=w:run(w.executor,w:applyJob(w:snapshot(w.executor),{ConvertToGrayscale=true}))
    assert(result.ok and result.snapshot.params.ConvertToGrayscale==true,result.code)
    assert(result.snapshot.settings.GrayMixerRed==0 and result.snapshot.settings.HueAdjustmentRed==nil)
end)
test('P8 ConvertToGrayscale still fails closed on unrelated background drift',function(w)
    w.source.settings.ConvertToGrayscale=false
    w.source.settings.Clarity2012=0
    local readsAfterSet=0
    w.hook=function(name,photo)
        if name=='settings' and #w.sets>0 and photo==w.target then
            readsAfterSet=readsAfterSet+1
            if readsAfterSet==2 then
                photo.settings.Clarity2012=25
            end
        end
    end
    failed(w:run(w.executor,w:applyJob(w:snapshot(w.executor),{ConvertToGrayscale=true})),'snapshot_unstable',true)
end)
print(string.format('BridgeCommands: %d tests passed', count))
