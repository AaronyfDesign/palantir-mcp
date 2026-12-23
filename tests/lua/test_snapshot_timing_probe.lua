-- Synthetic coroutine scheduler + real Bridge/BridgeCommands/B1. No LR, disk or network SDK.
local base = arg[0]:match('^(.*[/\\])') or ''
local plugin = base .. '../../plugins/LRDevelopAgent.lrplugin/'
local fixture = assert(loadfile(base .. 'test_bridge.lua'))('fixture')
local Json = fixture.Json
local function clone(v) return Json.decode(Json.encode(v)) end
local function eq(a, b) return Json.encode(a) == Json.encode(b) end
local function pack(...) return {n=select('#', ...), ...} end
local nativePcall = pcall
local function mock()
    local w = fixture.mock()
    -- Keep the original fixture's allowlist unchanged. Load only the new pure module locally.
    local oldRequire = w.env.require
    w.env.require = function(name)
        if name == 'SnapshotTimingProbe' then
            if not w.loaded[name] then
                local chunk = assert(loadfile(plugin .. name .. '.lua')); setfenv(chunk, w.env)
                w.loaded[name] = chunk()
            end
            return w.loaded[name]
        end
        return oldRequire(name)
    end
    w:realCommands()
    local new = w.loaded.BridgeCommands.new
    w.loaded.BridgeCommands.new = function(ctx)
        w.executor = new(ctx); w.executorCount = (w.executorCount or 0) + 1
        return w.executor
    end
    w.lifecycle, w.taskNames, w.taskIdentity, w.pendingSettings = {}, {}, {}, {}
    w.creates, w.copies, w.sets, w.pathChecks = 0, 0, {}, 0
    w.cat = {}
    local function photo(id, virtual, name)
        local p = {localIdentifier=id, catalog=w.cat,
            data={path='/photos/a.jpg', isVirtualCopy=virtual, copyName=name or '', fileFormat='JPG', virtualCopies={}},
            settings={Exposure2012=0, Highlights2012=0, WhiteBalance='As Shot'}, entries=Json.array()}
        function p:getRawMetadata(k) w:boundary('raw:' .. k); return self.data[k] end
        function p:getFormattedMetadata(k) w:boundary('formatted:' .. k); return self.data[k] end
        function p:getDevelopSettings() w:boundary('settings'); return clone(self.settings) end
        for _, name in ipairs(w.loaded.BridgeCommands.snapshotProbeMethods) do
            p[name] = function() error('unexpected candidate mutation') end
        end
        for _, name in ipairs(w.loaded.BridgeCommands.snapshotProbeObservations) do
            p[name] = function() error('unexpected observed candidate call') end
        end
        function p:getDevelopSnapshots(...)
            assert(select('#', ...) == 0)
            w:boundary('listing')
            if w.listError then error('private listing error') end
            return clone(self.entries)
        end
        function p:createDevelopSnapshot(...)
            local args = pack(...)
            w.creates = w.creates + 1
            w.createArgs, w.createCo = args, coroutine.running()
            w:boundary('create')
            if w.createError then error('private create error') end
            self.entries[#self.entries + 1] = {name=args[1], id=w.creates, settings=clone(self.settings)}
            return nil, false
        end
        return p
    end
    w.source = photo('10', false)
    w.selected = w.source
    function w.cat:getPath() w:boundary('catalog'); return '/catalog/test.lrcat' end
    function w.cat:getTargetPhoto() w:boundary('primary'); return w.selected end
    function w.cat:getTargetPhotos() w:boundary('selection'); return {w.selected} end
    function w.cat:setSelectedPhotos(p) w:boundary('select'); w.selected = p end
    function w.cat:createVirtualCopies(name)
        w.copies = w.copies + 1
        local p = photo('20', true, name)
        p.data.masterPhoto, p.settings = w.source, clone(w.source.settings)
        w.source.data.virtualCopies = {p}; w.work = p
        return {p}
    end
    function w.cat:withWriteAccessDo(label, fn)
        assert(label == 'Palantir snapshot write probe')
        w:boundary('writegate'); fn()
    end
    w.sdk.LrApplication = {activeCatalog=function() return w.cat end}
    w.sdk.LrApplicationView = {getCurrentModuleName=function() return 'develop' end, switchToModule=function() end}
    w.sdk.LrFileUtils = {exists=function(path) w:boundary('exists'); if w.missingFile then return false end; return 'file' end,
        resolveAllAliases=function(path) w:boundary('resolve'); return w.alias and path .. '-alias' or path end}
    w.sdk.LrPathUtils = {standardizePath=function(path) return path end}
    w.sdk.LrTasks.execute = function(command)
        assert(command:find('/bin/test ! -L ', 1, true) == 1)
        w.pathChecks = w.pathChecks + 1; w:boundary('pathcheck')
        return w.symlink and 1 or 0
    end
    w.sdk.LrDevelopController = {
        getValue=function(k) w:boundary('getValue'); return w.selected.settings[k] end,
        setValue=function(k, value)
            w:boundary('setValue')
            w.sets[#w.sets + 1] = {key=k, value=value, co=coroutine.running()}
            w.writes = w.writes + 1
            if w.setterError then error('private setter error') end
            if w.defer then
                w.pendingSettings[coroutine.running()] = w.pendingSettings[coroutine.running()] or {}
                w.pendingSettings[coroutine.running()][k] = value
            else w.selected.settings[k] = value end
        end,
    }
    local schedule = w.sdk.LrTasks.startAsyncTaskWithoutErrorHandler
    w.sdk.LrTasks.startAsyncTaskWithoutErrorHandler = function(fn, name)
        if w.schedulePhase == name then error('private scheduling error') end
        schedule(function()
            local co = coroutine.running()
            w.taskIdentity[co] = name
            fn()
            -- SDK wrapper tail still belongs to the ORIGINAL task after callback return.
            if name:find('PalantirTiming-', 1, true) then
                w.lifecycle[#w.lifecycle + 1] = {event='callback_return', name=name, co=co}
                coroutine.yield('callback_tail')
            end
        end)
        w.taskNames[#w.tasks] = name
    end
    w.sdk.LrTasks.yield = function() coroutine.yield('supervise') end
    local withContext = w.sdk.LrFunctionContext.callWithContext
    w.sdk.LrFunctionContext.callWithContext = function(name, fn)
        local values = pack(withContext(name, fn))
        if name:find('PalantirTiming-', 1, true) then
            w.lifecycle[#w.lifecycle + 1] = {event='body_return', name=name, co=coroutine.running()}
            if w.teardownDelay then
                for _ = 1, w.teardownDelay do coroutine.yield('teardown') end
            end
            if w.teardownError == name then error('private teardown error') end
            w.lifecycle[#w.lifecycle + 1] = {event='context_clean', name=name, co=coroutine.running()}
        end
        return unpack(values, 1, values.n)
    end
    function w:driveOne(i)
        local co = self.tasks[i]
        if not co or coroutine.status(co) == 'dead' then return end
        local why = self:step(i)
        if coroutine.status(co) == 'dead' then
            -- Commit is triggered by actual coroutine death, NOT function/context return.
            local pending = self.pendingSettings[co]
            if pending then for k, value in pairs(pending) do self.work.settings[k] = value end end
            self.pendingSettings[co] = nil
            self.lifecycle[#self.lifecycle + 1] = {event='dead', name=self.taskNames[i], co=co}
        end
        return why
    end
    function w:pump(predicate, bound)
        for _ = 1, bound or 1500 do
            if predicate() then return end
            for i = 1, #self.tasks do self:driveOne(i) end
            self.time = self.time + .01
        end
        assert(predicate(), 'scheduler bound exceeded')
    end
    function w:result(id)
        for i = #self.calls, 1, -1 do
            local c = self.calls[i]
            if c.route == 'result' and c.payload.request_id == id then return c.payload.result end
        end
    end
    function w:submit(job)
        self.queued[#self.queued + 1] = job
        self:pump(function() return self:result(job.request_id) ~= nil end)
        return self:result(job.request_id)
    end
    function w:target()
        return {catalog_id='/catalog/test.lrcat', photo_id=tostring(self.selected.localIdentifier), path=self.selected.data.path}
    end
    function w:plain(id, action)
        local j = self:job(id, action)
        j.path, j.target = self.selected.data.path, self:target()
        return j
    end
    function w:setup()
        self:start(); self:pump(function() return self.instance ~= nil end)
        local s = self:submit(self:plain('initial', 'snapshot'))
        local a = self:plain('own-copy', 'apply'); a.expected_token=s.snapshot.expected_token
        assert(self:submit(a).ok)
        assert(self.copies == 1 and self.work.settings.Exposure2012 == 1)
        assert(self:submit(self:plain('cap', 'snapshot_probe')).ok)
        local baseline = self:submit(self:plain('baseline', 'snapshot')).snapshot
        self.baseline = baseline
        self.writes, self.prepares, self.sets = 0, 0, {}
    end
    function w:timingJob(placement)
        local apply = self:plain('timing-apply', 'apply')
        apply.expected_token, apply.params = self.baseline.expected_token, {Exposure2012=2}
        local create = self:plain('timing-create', 'snapshot_write_probe')
        create.capability_request_id, create.operation = 'cap', 'create'
        create.name = 'PLNT|probe-cap|timing'
        create.call = {context='task', arguments=Json.array({{kind='name'}, {kind='literal', value=Json.null}})}
        create.selector, create.origin_request_id = Json.null, Json.null
        create.permit = {catalog_id=create.target.catalog_id, allow_roots=Json.array({'/catalog', '/photos'}),
            operations=Json.array({'create'})}
        return {protocol=1, instance_id=self.instance, server_epoch=self.epoch, request_id='timing',
            action='snapshot_timing_probe', path=apply.path, target=clone(apply.target),
            placement=placement or 'after_task_exit', apply=apply, create=create, observation_request_id='timing-observe'}
    end
    return w
end
local checkResult
local count = 0
local function test(name, fn)
    local w = mock()
    local ok, err = nativePcall(fn, w)
    if not ok then error(name .. ': ' .. tostring(err), 0) end
    for _, call in ipairs(w.calls) do
        if call.route=='result' and call.payload.result.timing_probe then checkResult(call.payload.result) end
    end
    if w.bridge then w.bridge.stop() end
    count=count+1; print('PASS ' .. name)
end
-- Original worker/B1/A result domains, deliberately WITHOUT timing-only codes.
-- These assertions run on Lua's exact parent receipt, before synthetic result ACK.
-- Python's actual validate_result_origin integration is owned by the caller.
local originalErrors = {}
for code in ('sdk_error sdk_unavailable snapshot_invalid snapshot_unstable protected_photo '
    .. 'cancelled token_expired no_catalog no_selection selection_ambiguous multiple_selection '
    .. 'file_unavailable stale_snapshot invalid_job instance_mismatch target_mismatch invalid_params '
    .. 'param_unavailable backup_failed virtual_copy_failed module_not_ready readback_mismatch '
    .. 'busy invalid_context stale_token async_required result_invalid ownership_lost immutable_version master_changed'):gmatch('%S+') do
    originalErrors[code] = true
end
local b1Errors = {snapshot_api_unavailable=true, snapshot_write_probe_disabled=true,
    snapshot_write_probe_forbidden=true, snapshot_write_probe_gate_required=true,
    snapshot_write_probe_failed=true, snapshot_write_probe_scope_mismatch=true}
local function originalChildResult(r, phase)
    if r==Json.null then return end
    assert(type(r)=='table' and type(r.ok)=='boolean' and type(r.code)=='string')
    assert(type(r.may_have_written)=='boolean')
    local evidence = phase=='create' and r.write_probe or r.probe
    if phase=='observation' then assert(r.may_have_written==false) end
    if r.ok then assert(r.code=='ok' and evidence~=nil)
    elseif phase=='create' then assert(originalErrors[r.code] or b1Errors[r.code],Json.encode(r))
    else
        assert(originalErrors[r.code] or (evidence and
            (r.code=='snapshot_api_unavailable' or r.code=='snapshot_probe_failed')),Json.encode(r))
    end
    if not evidence then
        assert(eq(r,{ok=false,code=r.code,may_have_written=r.may_have_written}),Json.encode(r))
    end
end
checkResult = function(r)
    local keys={ok=true,code=true,may_have_written=true,timing_probe=true}
    for k in pairs(r) do assert(keys[k], k) end
    assert(type(r.may_have_written) == 'boolean')
    if not r.timing_probe then return end
    local e=r.timing_probe
    keys={phase=true,target=true,placement=true,apply_request_id=true,create_request_id=true,
        observation_request_id=true,apply_result=true,create_result=true,observation_result=true,
        events=true,content_verified=true,catalog_verified=true}
    for k in pairs(e) do assert(keys[k], k) end
    for k in pairs(keys) do assert(e[k] ~= nil, k) end
    assert(e.phase == 'timing' and e.content_verified == false and e.catalog_verified == false)
    originalChildResult(e.create_result,'create')
    originalChildResult(e.observation_result,'observation')
    local last=-math.huge
    for _, event in ipairs(e.events) do
        assert(eq(event,{event=event.event,at=event.at}) and event.at >= last and math.abs(event.at) <= 9007199254740991)
        last=event.at
    end
end
local function eventIndex(e, name)
    for i, v in ipairs(e.events) do if v.event == name then return i end end
end
for _, placement in ipairs({'same_task','after_task_exit'}) do
    for _, context in ipairs({'task','catalog_write'}) do
        test('true dead-only commit: ' .. placement .. '/' .. context, function(w)
            w:setup(); w.defer=true; w.teardownDelay=3
            local job=w:timingJob(placement); job.create.call.context=context
            local r=w:submit(job); checkResult(r)
            local e=r.timing_probe
            assert(not r.ok and r.code == 'readback_mismatch', Json.encode(r))
            assert(r.may_have_written and e.apply_result.code == 'readback_mismatch')
            assert(e.create_result.ok and e.observation_result.ok)
            assert(w.work.entries[1].settings.Exposure2012 == (placement == 'same_task' and 1 or 2))
            assert(w.work.settings.Exposure2012 == 2 and w.source.settings.Exposure2012 == 0)
            assert(w.writes == 1 and w.creates == 1 and w.copies == 1 and w.prepares == 1)
            assert(w.createArgs.n == 2 and w.createArgs[2] == nil)
            assert(w.createCo ~= w.tasks[1] and w.sets[1].co ~= w.tasks[1])
            assert((w.createCo == w.sets[1].co) == (placement == 'same_task'))
            assert(eventIndex(e,'setters_finished') < eventIndex(e,'apply_returned'))
            assert(eventIndex(e,'apply_returned') < eventIndex(e,'apply_task_exit_observed'))
            assert(eventIndex(e,'apply_task_exit_observed') < eventIndex(e,'observation_task_started'))
            if placement == 'same_task' then assert(eventIndex(e,'create_started') < eventIndex(e,'apply_returned'))
            else assert(eventIndex(e,'apply_task_exit_observed') < eventIndex(e,'create_task_started')) end
            assert(w.executor.snapshotCapabilities['timing-observe'] == nil, 'observation must not authorize B1')
            assert(w.executor.snapshotSeen['timing-create'].may_have_written == true)
            for _, c in ipairs(w.calls) do
                if c.route == 'prepare' and c.payload.request_id == 'timing' then
                    assert(eq(c.payload.before, w.baseline))
                end
            end
        end)
    end
end
for _, placement in ipairs({'same_task','after_task_exit'}) do
    test('normal Apply succeeds, still not a verified version: ' .. placement, function(w)
        w:setup()
        local r=w:submit(w:timingJob(placement)); checkResult(r)
        assert(r.ok and r.code == 'ok' and r.may_have_written, Json.encode(r))
        assert(r.timing_probe.apply_result.changed == true and w.creates == 1)
        assert(w.work.entries[1].settings.Exposure2012 == 2)
    end)
    test('B1 failed once retains original Apply convergence: ' .. placement, function(w)
        w:setup(); w.createError=true
        local r=w:submit(w:timingJob(placement)); checkResult(r)
        assert(not r.ok and r.code == 'snapshot_write_probe_failed' and r.may_have_written, Json.encode(r))
        assert(r.timing_probe.apply_result.ok and r.timing_probe.apply_result.changed)
        assert(r.timing_probe.create_result.write_probe.invocation.status == 'call_error')
        assert(r.timing_probe.observation_result.ok and w.creates == 1 and w.writes == 1)
    end)
end
-- Projection is additive only on readonly snapshots; prepare keeps the EXACT
-- original baseline, and Apply/B1/A retain every unrequested raw SDK setting.
local profileCases = {
    {name='absent', settings={}, observed={CameraProfile={status='unavailable'}, Look={status='unavailable'}}},
    {name='string', settings={CameraProfile='Vendor Profile', Look='Vendor Look'},
        observed={CameraProfile={status='available', value='Vendor Profile'}, Look={status='available', value='Vendor Look'}}},
    {name='structured', settings={CameraProfile='Vendor Profile', Look={Name='Vendor Look', Amount=1, flag=false}},
        observed={CameraProfile={status='available', value='Vendor Profile'},
            Look={status='available', value={Name='Vendor Look', Amount=1, flag=false}}}},
    {name='unknown', settings={CameraProfile=false, Look={Name=string.rep('x', 1025)}},
        observed={CameraProfile={status='unknown'}, Look={status='unknown'}}},
}
for _, placement in ipairs({'same_task','after_task_exit'}) do
    for _, case in ipairs(profileCases) do
        test('readonly projection preserves full baseline and unrequested fields: ' .. placement .. '/' .. case.name, function(w)
            for key, value in pairs(case.settings) do w.source.settings[key] = clone(value) end
            w.source.settings.OpaqueSDK = {flag=false, values=Json.array({1, Json.null, 'keep'}), object={}}
            w.source.settings.CropTop = 0.125
            local master = clone(w.source.settings)
            w:setup()
            local baseline = clone(w.baseline)
            local expected = clone(case.observed); expected.read_only, expected.host_verified = true, false
            assert(eq(baseline.profile_observations, expected))
            local r = w:submit(w:timingJob(placement))
            assert(r.ok, Json.encode(r))
            local prepares = 0
            for _, c in ipairs(w.calls) do
                if c.route == 'prepare' and c.payload.request_id == 'timing' then
                    prepares = prepares + 1
                    assert(eq(c.payload.before, baseline), 'prepare must retain the original full baseline')
                end
            end
            assert(prepares == 1 and eq(w.baseline, baseline))
            local after = r.timing_probe.apply_result.snapshot
            local settings = clone(baseline.settings); settings.Exposure2012 = 2
            assert(eq(after.settings, settings) and eq(w.work.settings, settings))
            assert(eq(w.source.settings, master))
            local b1 = r.timing_probe.create_result.write_probe
            assert(eq(b1.before.settings, settings) and eq(b1.after.settings, settings))
            assert(eq(r.timing_probe.observation_result.probe.settings, settings))
            local fresh = w:submit(w:plain('fresh-profile', 'snapshot')).snapshot
            local projected = clone(after)
            projected.expected_token, projected.profile_observations = fresh.expected_token, expected
            assert(eq(fresh, projected), 'readonly snapshot adds only token and profile projection')
            assert(w.writes == 1 and #w.sets == 1 and w.sets[1].key == 'Exposure2012')
        end)
    end
    for _, key in ipairs({'CameraProfile', 'Look', 'OpaqueSDK'}) do
        test('unrequested raw drift fails before prepare: ' .. placement .. '/' .. key, function(w)
            w.source.settings.CameraProfile = 'Vendor Profile'
            -- Both Look versions project to unknown; raw equality must still detect drift.
            w.source.settings.Look = {Name=string.rep('x', 1025)}
            w.source.settings.OpaqueSDK = {flag=false}
            w:setup(); local baseline = clone(w.baseline)
            if key == 'CameraProfile' then w.work.settings[key] = 'Other Vendor Profile'
            elseif key == 'Look' then w.work.settings[key].Name = string.rep('y', 1025)
            else w.work.settings[key].flag = 0 end
            local r = w:submit(w:timingJob(placement))
            assert(not r.ok and r.code == 'stale_snapshot', Json.encode(r))
            assert(not r.may_have_written and w.prepares == 0 and w.writes == 0 and w.creates == 0)
            assert(eq(w.baseline, baseline))
        end)
    end
end
for _, mode in ipairs({'stale-token','backup','setter','noop','params','out-of-range'}) do
    test('Apply stop condition ' .. mode, function(w)
        w:setup(); local job=w:timingJob()
        local expected='sdk_error'
        if mode == 'stale-token' then job.apply.expected_token='bad'; expected='stale_token'
        elseif mode == 'backup' then w.respond=function(route) if route=='prepare' then return w:reply({ok=false}) end end; expected='backup_failed'
        elseif mode == 'setter' then w.setterError=true
        elseif mode == 'noop' then job.apply.params.Exposure2012=1; expected='snapshot_timing_probe_failed'
        elseif mode == 'params' then job.apply.params={Unknown=1}; expected='invalid_params'
        else job.apply.params.Exposure2012=999; expected='invalid_params' end
        local r=w:submit(job); checkResult(r)
        assert(not r.ok and r.code == expected, Json.encode(r))
        assert(w.creates == 0 and w.copies == 1 and r.timing_probe.create_result == Json.null)
        assert(w.writes == (mode == 'setter' and 1 or 0))
    end)
end
local preflights={
    {'disabled',function(w,j) j.create.permit=nil end,'snapshot_timing_probe_disabled'},
    {'empty',function(w,j) j.create.permit.operations=Json.array() end,'snapshot_timing_probe_disabled'},
    {'forbidden',function(w,j) j.create.permit.operations={'delete'} end,'snapshot_write_probe_forbidden'},
    {'catalog',function(w,j) j.create.permit.catalog_id='/catalog/other.lrcat' end,'snapshot_write_probe_scope_mismatch'},
    {'gate',function(w) w.executor.snapshotCapabilities.cap=nil end,'snapshot_write_probe_gate_required'},
    {'gate epoch',function(w) w.executor.snapshotCapabilities.cap.epoch='old' end,'snapshot_write_probe_gate_required'},
    {'roots',function(w,j) j.create.permit.allow_roots={'/elsewhere'} end,'snapshot_write_probe_scope_mismatch'},
    {'alias',function(w) w.alias=true end,'snapshot_write_probe_scope_mismatch'},
    {'symlink',function(w) w.symlink=true end,'snapshot_write_probe_scope_mismatch'},
    {'missing file',function(w) w.missingFile=true end,'file_unavailable'},
    {'name protected',function(w,j) j.create.name=j.create.name .. 'protected' end,'protected_photo'},
    {'photo protected',function(w) w.work.data.copyName='protected' end,'protected_photo'},
    {'unowned',function(w) w.executor.ownedCopies={} end,'ownership_lost'},
    {'no D3 epoch witness',function(w) w.executor.ownedCopyEpochs={} end,'ownership_lost'},
    {'old ownership',function(w) w.executor.ownedCopyEpochs['/catalog/test.lrcat']['20']='old' end,'ownership_lost'},
    {'D5',function(w) w.executor.workCopies['/catalog/test.lrcat']={['20']={path=w.work.data.path}} end,'ownership_lost'},
    {'non VC',function(w) w.work.data.isVirtualCopy=false end,'ownership_lost'},
    {'origin absent',function(w,j) j.create.origin_request_id='absent' end,'snapshot_write_probe_scope_mismatch'},
    {'name collision',function(w,j) w.work.entries={{name=j.create.name,id=99}} end,'snapshot_write_probe_scope_mismatch'},
    {'listing failed',function(w) w.listError=true end,'snapshot_probe_failed'},
}
for _, spec in ipairs(preflights) do
    test('before parameters: ' .. spec[1],function(w)
        w:setup(); local job=w:timingJob(); spec[2](w,job)
        local r=w:submit(job); checkResult(r)
        assert(not r.ok and r.code == spec[3] and not r.may_have_written,Json.encode(r))
        assert(w.writes==0 and w.prepares==0 and w.creates==0 and w.copies==1)
        assert(w.executor.latest.token==w.baseline.expected_token, 'preflight must not consume token')
    end)
end
for _, member in ipairs({'createDevelopSnapshot','getDevelopSnapshots','applyDevelopSnapshot',
    'deleteDevelopSnapshot'}) do
    test('gate-member preflight: ' .. member,function(w)
        w:setup(); w.work[member]=false
        local r=w:submit(w:timingJob())
        assert(r.code=='snapshot_api_unavailable' and not r.may_have_written,Json.encode(r))
        assert(w.writes==0 and w.prepares==0 and w.creates==0)
    end)
end
for _, member in ipairs({'copySettingsForSnapshot','snapshotName'}) do
    for _, value in ipairs({false}) do
        test('A2 observed member preflight does not block: ' .. member .. ' ' .. type(value),function(w)
            w:setup(); w.work[member]=value
            local r=w:submit(w:timingJob())
            assert(r.ok and r.code=='ok' and r.may_have_written,Json.encode(r))
            assert(w.writes==1 and w.creates==1 and w.copies==1)
        end)
    end
    test('A2 observed member preflight does not block: ' .. member .. ' nil',function(w)
        w:setup(); w.work[member]=nil
        local r=w:submit(w:timingJob())
        assert(r.ok and r.code=='ok' and r.may_have_written,Json.encode(r))
        assert(w.writes==1 and w.creates==1 and w.copies==1)
    end)
end
for _, phase in ipairs({'apply','create','observation'}) do
    test('context teardown exception: ' .. phase,function(w)
        w:setup(); w.teardownError='PalantirTiming-' .. phase
        local r=w:submit(w:timingJob()); checkResult(r)
        assert(not r.ok and r.code=='snapshot_timing_probe_failed' and r.may_have_written,Json.encode(r))
        assert(w.creates==(phase=='apply' and 0 or 1))
        assert(not eventIndex(r.timing_probe,phase .. '_task_exit_observed'))
        assert(w.executorCount==1 and w.copies==1)
    end)
end
for _, mode in ipairs({'cancel','epoch','target'}) do
    test('after callback return before actual death: ' .. mode,function(w)
        w:setup(); w.teardownDelay=2
        local job=w:timingJob(); w.queued={job}
        w:pump(function()
            for _, v in ipairs(w.lifecycle) do
                if v.event=='callback_return' and v.name=='PalantirTiming-apply' then return true end
            end
        end)
        assert(w.creates==0)
        if mode=='cancel' then w.bridge.stop()
        elseif mode=='epoch' then w.epoch='epoch-B'; w.time=w.time+1
        else w.selected=w.source end
        if mode=='cancel' then
            w:pump(function() return coroutine.status(w.tasks[1])=='dead' end)
        elseif mode=='epoch' then
            w:pump(function() return w:has('unknown_outcome') end)
            assert(w.executorCount==1 and not w:result('timing'))
        else
            w:pump(function() return w:result('timing') ~= nil end)
            assert(w:result('timing').code=='target_mismatch',Json.encode(w:result('timing')))
        end
        assert(w.creates==0 and w.copies==1)
    end)
end
test('scope ticket cannot be forged; unrelated calls remain busy across nested B1',function(w)
    w:setup(); local job=w:timingJob('same_task')
    assert(w.executor:executeTiming(job,{},{}).code=='snapshot_timing_probe_disabled')
    assert(w.executor:execute(job).code=='snapshot_timing_probe_disabled')
    w.hook=function(name)
        if name=='create' or name=='listing' then
            assert(w.executor:execute(w:plain('unrelated','snapshot'),{}).code=='busy')
        end
    end
    local r=w:submit(job)
    assert(r.ok and w.creates==1 and not w.executor.busy)
end)
for _, change in ipairs({'identical','placement','params','create'}) do
    test('parent replay never repeats: ' .. change,function(w)
        w:setup(); local job=w:timingJob(); assert(w:submit(job).ok)
        if change=='placement' then job.placement='same_task'
        elseif change=='params' then job.apply.params.Exposure2012=3
        elseif change=='create' then job.create.name=job.create.name .. '-other' end
        local results=w.results
        w.queued={job}; w:pump(function() return w.results>results end)
        local r=w:result('timing')
        assert(r.code==(change=='identical' and 'duplicate_request' or 'invalid_job') and r.may_have_written)
        assert(w.creates==1 and w.writes==1)
    end)
end
test('ACK bytes frozen; idle heartbeat cannot claim queued work',function(w)
    w:setup(); local job=w:timingJob(); local bodies={}
    w.respond=function(route,payload,body)
        if route=='result' and payload.request_id=='timing' then
            bodies[#bodies+1]=body
            if #bodies<4 then return nil,{} end
        end
    end
    w:submit(job)
    w.work.entries[1].settings.Exposure2012=99
    w.queued={w:plain('next','snapshot')}
    w:pump(function() return #bodies==4 end)
    for _, body in ipairs(bodies) do assert(body==bodies[1]) end
    assert(not w:result('next') and w.creates==1 and w.writes==1)
end)
for _, where in ipairs({'before','after'}) do
    test('event clock rollback drops invalid evidence: ' .. where,function(w)
        w:setup(); local rollback=false
        w.hook=function(name)
            if not rollback and name==(where=='before' and 'pathcheck' or 'create') then
                rollback=true; w.time=w.time-2
            end
        end
        local r=w:submit(w:timingJob('same_task')); checkResult(r)
        assert(r.code=='result_invalid' and r.timing_probe==nil,Json.encode(r))
        assert(r.may_have_written==(where=='after'))
        assert(w.creates==(where=='after' and 1 or 0))
    end)
end
for _, key in ipairs({'protocol','instance_id','server_epoch','request_id','action','path','target',
    'placement','apply','create','observation_request_id'}) do
    test('exact parent field required: ' .. key,function(w)
        w:setup(); local j=w:timingJob(); j[key]=nil
        assert(not w.env.require('SnapshotTimingProbe').validateJob(j))
    end)
end
for _, mutate in ipairs({
    function(j) j.extra=true end,
    function(j) j.apply.params.Exposure2012='bad' end,
    function(j) j.apply.params.Exposure2012=math.huge end,
    function(j) j.apply.params.Exposure2012=0/0 end,
    function(j) j.apply.workflow={} end,
    function(j) j.apply.action='work_apply' end,
    function(j) j.apply.hook=true end,
    function(j) j.apply.target.photo_id='other' end,
    function(j) j.create.target.path='/other' end,
    function(j) j.apply.server_epoch='old' end,
    function(j) j.create.instance_id='other' end,
    function(j) j.create.operation='delete' end,
    function(j) j.request_id=j.apply.request_id end,
    function(j) j.observation_request_id=j.create.request_id end,
    function(j) j.observation_request_id=j.create.capability_request_id end,
    function(j) j.apply.request_id=j.create.capability_request_id end,
    function(j) j.create.origin_request_id=j.request_id end,
}) do
    test('reject wire mismatch ' .. tostring(count),function(w)
        w:setup(); local j=w:timingJob(); mutate(j)
        assert(not w.env.require('SnapshotTimingProbe').validateJob(j))
    end)
end
for _, phase in ipairs({'preflight','apply','create','observation'}) do
    test('scheduling failure is terminal, no restart: ' .. phase,function(w)
        w:setup(); w.schedulePhase='PalantirTiming-' .. phase
        local r=w:submit(w:timingJob()); checkResult(r)
        assert(r.code=='snapshot_timing_probe_failed' and r.may_have_written,Json.encode(r))
        assert(w.creates==(phase=='observation' and 1 or 0) and w.executorCount==1)
        assert(w.executor.busy, 'unknown scheduling outcome must retain executor exclusion')
        local n=w.polls; w.queued={w:plain('must-not-run','snapshot')}
        w:pump(function() return w.polls>=n+2 end)
        assert(not w:result('must-not-run'))
    end)
end
for _, phase in ipairs({'preflight','apply','create','observation'}) do
    test('bounded supervision never mistakes suspended teardown for exit: ' .. phase,function(w)
        w:setup(); local original=w.sdk.LrFunctionContext.callWithContext
        w.sdk.LrFunctionContext.callWithContext=function(name,fn)
            local values=pack(original(name,fn))
            if name=='PalantirTiming-' .. phase then
                w.time=w.time+61
                coroutine.yield('stuck-teardown')
                while true do coroutine.yield('stuck-teardown') end
            end
            return unpack(values,1,values.n)
        end
        local r=w:submit(w:timingJob()); checkResult(r)
        assert(not r.ok and r.may_have_written and r.code=='snapshot_timing_probe_failed',Json.encode(r))
        assert(w.creates==((phase=='create' or phase=='observation') and 1 or 0))
        assert(w.executor.busy and w.executorCount==1)
        assert(r.timing_probe==nil, 'unknown lifetime returns a frozen bare result')
    end)
end
for _, mode in ipairs({'canYield','yield','inline scheduler','double context','skip context'}) do
    test('task evidence failure: ' .. mode,function(w)
        w:setup()
        if mode=='canYield' then w.sdk.LrTasks.canYield=function() return false end
        elseif mode=='yield' then w.sdk.LrTasks.yield=nil
        elseif mode=='inline scheduler' then w.sdk.LrTasks.startAsyncTaskWithoutErrorHandler=function(fn) fn() end
        elseif mode=='skip context' then w.sdk.LrFunctionContext.callWithContext=function() end
        else
            local original=w.sdk.LrFunctionContext.callWithContext
            w.sdk.LrFunctionContext.callWithContext=function(name,fn)
                return original(name,function() fn(); fn() end)
            end
        end
        local r=w:submit(w:timingJob()); checkResult(r)
        assert(not r.ok and (r.code=='snapshot_timing_probe_scope_mismatch' or r.code=='snapshot_timing_probe_failed'),Json.encode(r))
        assert(w.writes==0 and w.creates==0 and w.prepares==0)
    end)
end
for _, placement in ipairs({'same_task','after_task_exit'}) do
    test('Apply failure has priority over B1 failure: ' .. placement,function(w)
        w:setup(); w.defer=true; w.createError=true
        local r=w:submit(w:timingJob(placement)); checkResult(r)
        assert(r.code=='readback_mismatch' and r.timing_probe.create_result.code=='snapshot_write_probe_failed')
        assert(w.creates==1 and w.writes==1)
    end)
end
test('observation failure preserves original A code after writes exit',function(w)
    w:setup()
    local original=w.sdk.LrFunctionContext.callWithContext
    w.sdk.LrFunctionContext.callWithContext=function(name,fn)
        if name=='PalantirTiming-observation' then w.listError=true end
        return original(name,fn)
    end
    local r=w:submit(w:timingJob()); checkResult(r)
    assert(r.code=='snapshot_probe_failed' and r.may_have_written and not r.ok,Json.encode(r))
    assert(r.timing_probe.apply_result.ok and r.timing_probe.create_result.ok)
    assert(eventIndex(r.timing_probe,'observation_task_exit_observed'))
end)
test('delayed cleanup heartbeats keep lease, never claim or replace currentJob',function(w)
    w:setup(); w.teardownDelay=70
    local job=w:timingJob(); local started=w.time; local readyPolls={}
    w.respond=function(route,payload)
        if route=='poll' then readyPolls[#readyPolls+1]={time=w.time,ready=payload.ready} end
    end
    local r=w:submit(job)
    assert(r.ok and w.prepares==1 and w.creates==1 and w.executorCount==1)
    local previous=started
    for i,c in ipairs(readyPolls) do
        if i>1 then assert(c.ready==false) end
        assert(c.time-previous<5, 'lease gap'); previous=c.time
    end
    assert(#readyPolls>=5)
end)
for _, stage in ipairs({'preflight','apply','create'}) do
    test('prepare only accepts exact current Apply child: ' .. stage,function(w)
        w:setup(); local job=w:timingJob('same_task'); local attempted=false
        w.hook=function(name)
            local hit=(stage=='preflight' and name=='pathcheck') or (stage=='apply' and name=='getValue')
                or (stage=='create' and name=='create')
            if hit and not attempted then
                attempted=true
                local ctx=w.executor.ctx
                assert(not w.sdk.LrTasks.pcall(ctx.prepare,job,w.baseline))
                assert(not w.sdk.LrTasks.pcall(ctx.prepare,job.create,w.baseline))
                local changed=clone(job.apply); changed.params.Exposure2012=4
                assert(not w.sdk.LrTasks.pcall(ctx.prepare,changed,w.baseline))
                if stage~='apply' then assert(not w.sdk.LrTasks.pcall(ctx.prepare,job.apply,w.baseline)) end
            end
        end
        assert(w:submit(job).ok and attempted and w.prepares==1)
    end)
end
for _, mode in ipairs({'changed entry','exact origin','untrusted name'}) do
    test('existing B1 origin is checked before Apply: ' .. mode,function(w)
        w:setup(); local job=w:timingJob()
        local origin=clone(job.create); origin.request_id='origin'
        assert(w:submit(origin).ok)
        w.baseline=w:submit(w:plain('after-origin','snapshot')).snapshot
        job.apply.expected_token=w.baseline.expected_token
        job.create.origin_request_id='origin'
        if mode=='changed entry' then w.work.entries[1].settings.Exposure2012=9
        elseif mode=='untrusted name' then job.create.name=job.create.name .. '-other' end
        local r=w:submit(job); checkResult(r)
        assert(w.creates==(mode=='exact origin' and 2 or 1))
        assert(w.writes==(mode=='exact origin' and 1 or 0))
        assert(r.ok==(mode=='exact origin'),Json.encode(r))
        if not r.ok then assert(r.code=='snapshot_write_probe_scope_mismatch' and not r.may_have_written) end
    end)
end
for _, idKey in ipairs({'apply','create','observation'}) do
    test('child IDs cannot alias previously claimed job: ' .. idKey,function(w)
        w:setup(); local job=w:timingJob()
        if idKey=='observation' then job.observation_request_id='baseline'
        else job[idKey].request_id='baseline' end
        local n=#w.tasks; local r=w:submit(job)
        assert(r.code=='snapshot_timing_probe_scope_mismatch' and not r.may_have_written)
        assert(w.writes==0 and w.creates==0 and #w.tasks==n)
    end)
end
test('observation ID cannot be reused to acquire an A capability',function(w)
    w:setup(); assert(w:submit(w:timingJob()).ok)
    local r=w:submit(w:plain('timing-observe','snapshot_probe'))
    assert(r.code=='duplicate_request' and w.executor.snapshotCapabilities['timing-observe']==nil)
end)
for _, change in ipairs({'ownership','D5','selection'}) do
    test('drift during prepare cannot auto-create or write: ' .. change,function(w)
        w:setup(); local changed=false
        w.respond=function(route)
            if route=='prepare' and not changed then
                changed=true
                if change=='ownership' then w.executor.ownedCopies={}
                elseif change=='D5' then w.executor.workCopies['/catalog/test.lrcat']={['20']={}}
                else w.selected=w.source end
            end
        end
        local r=w:submit(w:timingJob()); checkResult(r)
        assert(not r.ok and not r.may_have_written and changed,Json.encode(r))
        assert(w.writes==0 and w.creates==0 and w.copies==1)
    end)
end
test('multiple setters all finish before B1; exact last get/set adjacency retained',function(w)
    w:setup(); local job=w:timingJob('same_task'); job.apply.params.Highlights2012=20
    local events={}
    w.hook=function(name) events[#events+1]=name end
    assert(w:submit(job).ok and #w.sets==2 and w.creates==1)
    local sets=0
    for i,name in ipairs(events) do
        if name=='setValue' then assert(events[i-1]=='getValue'); sets=sets+1
        elseif name=='create' then assert(sets==2) end
    end
end)
for _, stage in ipairs({'preflight','apply','create','observation'}) do
    for _, mode in ipairs({'cancel','epoch'}) do
        test('yield boundary cancellation: ' .. stage .. '/' .. mode,function(w)
            w:setup(); local original=w.sdk.LrFunctionContext.callWithContext
            w.sdk.LrFunctionContext.callWithContext=function(name,fn)
                return original(name,function()
                    if name=='PalantirTiming-' .. stage then
                        w.paused=coroutine.running(); coroutine.yield('paused-child')
                    end
                    return fn()
                end)
            end
            w.queued={w:timingJob()}
            w:pump(function() return w.paused~=nil end)
            local writes, creates=w.writes,w.creates
            if mode=='cancel' then w.bridge.stop()
            else
                w.epoch='next'; w.time=w.time+1
                w:driveOne(1) -- heartbeat observes epoch before the paused child resumes
            end
            w:pump(function()
                if mode=='cancel' then return coroutine.status(w.tasks[1])=='dead' end
                return w:has('unknown_outcome')
            end)
            assert(w.writes==writes and w.creates==creates and w.executorCount==1)
        end)
    end
end
test('SDK pcall helper coroutines do not count as outer task exit',function(w)
    w:setup(); w.teardownDelay=4
    w.sdk.LrTasks.pcall=function(fn,...)
        w.depth=w.depth+1
        local args=pack(...)
        local co=coroutine.create(function() return fn(unpack(args,1,args.n)) end)
        local values=pack(coroutine.resume(co))
        while values[1] and coroutine.status(co)~='dead' do
            coroutine.yield(unpack(values,2,values.n))
            values=pack(coroutine.resume(co))
        end
        w.depth=w.depth-1
        return unpack(values,1,values.n)
    end
    local original=w.sdk.LrFunctionContext.callWithContext
    w.sdk.LrFunctionContext.callWithContext=function(name,fn)
        if name=='PalantirTiming-create' then
            local dead=false
            for _, v in ipairs(w.lifecycle) do
                if v.name=='PalantirTiming-apply' and v.event=='dead' then dead=true end
            end
            assert(dead,'B1 scheduled before the outer SDK callback coroutine died')
        end
        return original(name,fn)
    end
    local r=w:submit(w:timingJob()); checkResult(r)
    assert(r.ok and w.creates==1,Json.encode(r))
    local outer
    for i,name in ipairs(w.taskNames) do if name=='PalantirTiming-apply' then outer=w.tasks[i] end end
    assert(outer and w.sets[1].co~=outer, 'SDK pcall genuinely used helper coroutines')
end)
for _, mode in ipairs({'unsafe event','oversize','B1 replay limit','no gate method'}) do
    test('bounded evidence or preflight failure: ' .. mode,function(w)
        w:setup(); local job=w:timingJob('same_task')
        if mode=='unsafe event' then
            local date=w.sdk.LrDate.currentTime
            w.sdk.LrDate.currentTime=function()
                local v=date()
                if w.creates>0 then return 9007199254740992 end
                return v
            end
        elseif mode=='oversize' then
            local original=w.work.createDevelopSnapshot
            w.work.createDevelopSnapshot=function(self,...)
                original(self,...); return string.rep('x',1048577)
            end
        elseif mode=='B1 replay limit' then w.executor.snapshotSeenCount=2048
        else job.create.call.context='catalog_write'; w.cat.withWriteAccessDo=nil end
        local r=w:submit(job); checkResult(r)
        assert(not r.ok)
        if mode=='B1 replay limit' or mode=='no gate method' then
            assert(w.writes==0 and w.creates==0 and not r.may_have_written)
            assert(r.code==(mode=='B1 replay limit' and 'replay_limit' or 'sdk_unavailable'))
        else
            assert(r.code=='result_invalid' and r.may_have_written and w.creates==1,Json.encode(r))
        end
    end)
end
test('post-setter failure other than mismatch never starts after-task B1',function(w)
    w:setup(); local done=false
    w.hook=function(name)
        if name=='settings' and w.writes>0 and not done then done=true; error('private read failure') end
    end
    local r=w:submit(w:timingJob()); checkResult(r)
    assert(r.code=='sdk_error' and r.may_have_written and done)
    assert(r.timing_probe.apply_result.code=='sdk_error' and w.creates==0)
    assert(eventIndex(r.timing_probe,'setters_finished'))
end)
test('preflight identity drift is no parameters and token is not replayed',function(w)
    w:setup(); local job=w:timingJob(); local done=false
    w.hook=function(name)
        if name=='pathcheck' and not done then done=true; w.selected=w.source end
    end
    local r=w:submit(job); checkResult(r)
    assert(r.code=='target_mismatch' and not r.may_have_written and w.writes==0 and w.creates==0)
    local n=w.results; w.selected=w.work; w.hook=nil; w.queued={job}
    w:pump(function() return w.results>n end)
    assert(w:result('timing').code=='duplicate_request' and not w:result('timing').may_have_written)
end)
for _, mode in ipairs({'after enqueue throw','late queued callback'}) do
    test('unknown scheduler outcome cancels any late write: ' .. mode,function(w)
        w:setup(); local schedule=w.sdk.LrTasks.startAsyncTaskWithoutErrorHandler; local held
        w.sdk.LrTasks.startAsyncTaskWithoutErrorHandler=function(fn,name)
            if name=='PalantirTiming-apply' then
                if mode=='after enqueue throw' then schedule(fn,name); error('scheduled then failed') end
                held=fn; w.time=w.time+61; return
            end
            return schedule(fn,name)
        end
        local job=w:timingJob(); local r=w:submit(job); checkResult(r)
        assert(r.code=='snapshot_timing_probe_failed' and r.may_have_written and r.timing_probe==nil,Json.encode(r))
        if held then schedule(held,'PalantirTiming-late') end
        for _=1,5 do for i=1,#w.tasks do w:driveOne(i) end end
        assert(w.writes==0 and w.creates==0 and w.executor.busy and w.executorCount==1)
    end)
end
test('retained B1 call vector is never reconstructed or retried',function(w)
    w:setup(); local job=w:timingJob('same_task')
    job.create.call.arguments=Json.array({{kind='literal',value=Json.null},{kind='literal',value=false},
        {kind='literal',value=1.5},{kind='name'},{kind='literal',value=Json.null}})
    local actual
    w.work.createDevelopSnapshot=function(_,...) actual=pack(...); w.creates=w.creates+1; return nil,false,{},Json.array() end
    local r=w:submit(job); checkResult(r)
    assert(r.ok and w.creates==1 and actual.n==5)
    assert(actual[1]==nil and actual[2]==false and actual[3]==1.5 and actual[4]==job.create.name and actual[5]==nil)
    local b=r.timing_probe.create_result.write_probe
    assert(eq(b.call,job.create.call) and b.invocation.return_count==4)
    assert(eq(b.invocation.types,{'nil','boolean','table','table'}))
end)
for _, phase in ipairs({'preflight','apply','create','observation'}) do
    test('child context body is mandatory: ' .. phase,function(w)
        w:setup(); local context=w.sdk.LrFunctionContext.callWithContext
        w.sdk.LrFunctionContext.callWithContext=function(name,fn)
            if name=='PalantirTiming-' .. phase then return end
            return context(name,fn)
        end
        local r=w:submit(w:timingJob()); checkResult(r)
        assert(not r.ok and r.code=='snapshot_timing_probe_failed',Json.encode(r))
        assert(w.creates==(phase=='observation' and 1 or 0))
        assert(not eventIndex(r.timing_probe,phase .. '_task_exit_observed'))
    end)
end
test('new epoch after unknown scheduling drops ACK without replacing executor',function(w)
    w:setup(); w.schedulePhase='PalantirTiming-apply'
    local sent=0
    w.respond=function(route,payload)
        if route=='result' and payload.request_id=='timing' then sent=sent+1; return nil,{} end
    end
    w:submit(w:timingJob()); w.epoch='new-epoch'
    local polls=w.polls
    w:pump(function() return w.polls>=polls+2 end)
    local frozen=sent
    polls=w.polls; w:pump(function() return w.polls>=polls+4 end)
    assert(sent==frozen and w.executorCount==1 and w.creates==0)
end)
for _, placement in ipairs({'same_task','after_task_exit'}) do
    test('real D5-created owned VC never gains timing eligibility: ' .. placement,function(w)
        local oldRequire=w.env.require
        w.env.require=function(name)
            if name=='NativeMasks' then return require 'NativeMasks' end
            return oldRequire(name)
        end
        w:start(); w:pump(function() return w.instance~=nil end)
        local initial=w:submit(w:plain('initial','snapshot')).snapshot
        local a=w:plain('D5-work','work_apply')
        a.expected_token=initial.expected_token; a.params={Exposure2012=1}
        a.workflow={mode='work',session_id='test',candidate_id='a',version=1}
        local r=w:submit(a); assert(r.ok,Json.encode(r))
        assert(w.executor.ownedCopies['/catalog/test.lrcat']['20'])
        assert(not w.executor.ownedCopyEpochs['/catalog/test.lrcat'])
        assert(w:submit(w:plain('cap','snapshot_probe')).ok)
        w.baseline=w:submit(w:plain('baseline','snapshot')).snapshot
        w.writes,w.prepares=0,0
        r=w:submit(w:timingJob(placement))
        assert(r.code=='ownership_lost' and not r.may_have_written)
        assert(w.writes==0 and w.creates==0 and w.copies==1)
    end)
end
for _, loss in ipairs({'registry','catalog','photo','owned','D5'}) do
    for _, deferred in ipairs({false,true}) do
        test('after actual Apply exit, B1 ownership loss is ACKable: ' .. loss .. '/' .. tostring(deferred),function(w)
            w:setup(); w.defer=deferred
            local job=w:timingJob('after_task_exit')
            local original=w.executor.execute; local childResults={}; local calls=0
            w.executor.execute=function(self,j,...)
                local result=original(self,j,...)
                if j.request_id==job.create.request_id or j.request_id==job.observation_request_id then
                    childResults[j.request_id]=clone(result)
                end
                if j.request_id==job.create.request_id then calls=calls+1 end
                return result
            end
            local acked=false
            w.respond=function(route,payload)
                if route=='result' and payload.request_id==job.request_id then
                    checkResult(payload.result)
                    assert(eq(payload.result.timing_probe.create_result,
                        {ok=false,code='ownership_lost',may_have_written=false}))
                    acked=true -- only accept the original B1-compatible result domain
                end
            end
            w.queued={job}
            w:pump(function()
                for _, entry in ipairs(w.lifecycle) do
                    if entry.name=='PalantirTiming-apply' and entry.event=='dead' then return true end
                end
            end)
            assert(w.creates==0 and w.work.settings.Exposure2012==2)
            if loss=='registry' then w.executor.ownedCopyEpochs=nil
            elseif loss=='catalog' then w.executor.ownedCopyEpochs['/catalog/test.lrcat']=nil
            elseif loss=='photo' then w.executor.ownedCopyEpochs['/catalog/test.lrcat']['20']=nil
            elseif loss=='owned' then w.executor.ownedCopies={}
            else w.executor.workCopies['/catalog/test.lrcat']={['20']={path=w.work.data.path}} end
            w:pump(function() return acked end)
            local r=w:result(job.request_id); local e=r.timing_probe
            assert(not r.ok and r.may_have_written and r.code==(deferred and 'readback_mismatch' or 'ownership_lost'))
            assert(e.apply_result.ok==not deferred and e.observation_result.ok)
            assert(eq(e.create_result,childResults[job.create.request_id]))
            assert(eq(e.observation_result,childResults[job.observation_request_id]))
            assert(eventIndex(e,'apply_task_exit_observed')<eventIndex(e,'create_task_started'))
            assert(eventIndex(e,'create_task_exit_observed')<eventIndex(e,'observation_task_started'))
            assert(eventIndex(e,'observation_task_exit_observed'))
            assert(calls==1 and w.writes==1 and w.creates==0 and w.copies==1 and w.prepares==1)
            assert(w.executor.snapshotSeen[job.create.request_id].may_have_written==false)
            assert(not w.executor.busy and w.executorCount==1)
            assert(w:submit(w:plain('after-ack','snapshot')).ok, 'valid failure ACK releases the synthetic slot')
            local receipts=0
            for _, c in ipairs(w.calls) do
                if c.route=='result' and c.payload.request_id==job.request_id then receipts=receipts+1 end
            end
            assert(receipts==1)
        end)
    end
end
for _, placement in ipairs({'same_task','after_task_exit'}) do
    for _, phase in ipairs({'create','observation'}) do
        for _, mode in ipairs({'throw','nil','invalid-object','array'}) do
            test('nested wrapper ' .. placement .. '/' .. phase .. '/' .. mode,function(w)
                w:setup(); local job=w:timingJob(placement)
                local original=w.executor.execute; local count=0
                w.executor.execute=function(self,j,...)
                    local match=phase=='create' and j.request_id==job.create.request_id
                        or phase=='observation' and j.request_id==job.observation_request_id
                    if match then
                        count=count+1
                        if mode=='throw' then error('private executor wrapper error')
                        elseif mode=='nil' then return nil
                        elseif mode=='array' then return Json.array()
                        else return {ok=false} end
                    end
                    return original(self,j,...)
                end
                local r=w:submit(job); checkResult(r); local e=r.timing_probe
                assert(not r.ok and r.may_have_written and count==1,Json.encode(r))
                local stoppedApply=placement=='same_task' and phase=='create' and mode~='throw'
                assert(w.writes==1)
                if stoppedApply then
                    -- Missing/invalid evidence already cancels a suspended Apply;
                    -- do not relax that policy just to manufacture convergence.
                    assert(e.apply_result.code=='cancelled' and not e.apply_result.ok,Json.encode(r))
                else assert(e.apply_result.ok and e.apply_result.changed,Json.encode(r)) end
                if mode=='throw' then
                    assert(r.code=='sdk_error')
                    assert(eq(e[phase .. '_result'],{ok=false,code='sdk_error',may_have_written=phase=='create'}))
                else
                    assert(r.code==(stoppedApply and 'cancelled' or 'snapshot_timing_probe_failed')
                        and e[phase .. '_result']==Json.null,Json.encode(r))
                end
                assert(w.creates==(phase=='create' and 0 or 1) and w.copies==1)
            end)
        end
    end
end
for _, placement in ipairs({'same_task','after_task_exit'}) do
    test('B1 ownership guard after invocation preserves original result: ' .. placement,function(w)
        w:setup(); local job=w:timingJob(placement)
        local original=w.executor.execute; local b1Result
        w.executor.execute=function(self,j,...)
            local result=original(self,j,...)
            if j.request_id==job.create.request_id then b1Result=clone(result) end
            return result
        end
        w.hook=function(name) if name=='create' then w.executor.ownedCopyEpochs={} end end
        local r=w:submit(job); checkResult(r)
        assert(r.code=='ownership_lost' and r.may_have_written and w.creates==1 and w.writes==1)
        assert(eq(r.timing_probe.create_result,b1Result))
        assert(eq(b1Result,{ok=false,code='ownership_lost',may_have_written=true}))
        assert(r.timing_probe.observation_result.ok)
    end)
end
-- Generation admission must outlive the executor's epoch-local registries.
local function bridgeRun(w) return w.env.PALANTIR_BRIDGE_STATE.current end
local function fourIds(job)
    return {job.request_id,job.apply.request_id,job.create.request_id,job.observation_request_id}
end
local function reservedChildren(run, job)
    for i, id in ipairs(fourIds(job)) do
        local seen=run.seen[id]
        assert(type(seen)=='table',id)
        if i>1 then assert(seen.written==true and seen.fingerprint==nil,id) end
    end
end
for _, placement in ipairs({'same_task','after_task_exit'}) do
    test('all four generation IDs reserved before any scheduler/SDK yield: ' .. placement,function(w)
        w:setup(); local job=w:timingJob(placement); local run=bridgeRun(w)
        local before=run.seenCount; local checked=0
        local schedule=w.sdk.LrTasks.startAsyncTaskWithoutErrorHandler
        w.sdk.LrTasks.startAsyncTaskWithoutErrorHandler=function(fn,name)
            reservedChildren(run,job); assert(run.seenCount==before+4)
            checked=checked+1; return schedule(fn,name)
        end
        w.hook=function()
            if run.currentJob and run.currentJob.request_id==job.request_id then reservedChildren(run,job) end
        end
        assert(w:submit(job).ok and checked==(placement=='same_task' and 3 or 4))
        reservedChildren(run,job)
    end)
    for _, restart in ipairs({false,true}) do
        for _, child in ipairs({'apply','create','observation'}) do
            test('reserved child cannot become ordinary B1: ' .. placement .. '/' .. tostring(restart) .. '/' .. child,function(w)
                w:setup(); local job=w:timingJob(placement); assert(w:submit(job).ok)
                local run=bridgeRun(w); local before=run.seenCount
                if restart then
                    w.epoch='epoch-new-state-dir'
                    w:pump(function() return w.executorCount==2 end)
                    assert(bridgeRun(w)==run and run.seenCount==before)
                    assert(next(w.executor.timingIds)==nil and next(w.executor.snapshotSeen)==nil)
                end
                -- Valid new A gate and unoccupied name: without the bridge
                -- tombstone the fresh executor could execute this ordinary B1.
                assert(w:submit(w:plain('fresh-cap','snapshot_probe')).ok)
                local replay=clone(job.create)
                replay.server_epoch=w.epoch; replay.capability_request_id='fresh-cap'
                replay.name='PLNT|probe-fresh-cap|new-write'
                replay.request_id=child=='observation' and job.observation_request_id or job[child].request_id
                local tasks,checks=#w.tasks,w.pathChecks
                local r=w:submit(replay)
                assert(r.code=='duplicate_request' and r.may_have_written)
                assert(w.creates==1 and w.writes==1 and #w.tasks==tasks and w.pathChecks==checks)
                if restart then assert(w.executor.snapshotSeen[replay.request_id]==nil) end
                assert(run.halted); reservedChildren(run,job)
            end)
        end
    end
end
for _, action in ipairs({'apply','snapshot','snapshot_probe','snapshot_write_probe'}) do
    test('identical reserved child cannot replay as ordinary action: ' .. action,function(w)
        w:setup(); local job=w:timingJob(); assert(w:submit(job).ok)
        local replay
        if action=='snapshot_write_probe' then replay=clone(job.create)
        elseif action=='apply' then replay=clone(job.apply)
        else replay=w:plain(job.observation_request_id,action) end
        local r=w:submit(replay)
        assert(r.code=='duplicate_request')
        assert(r.may_have_written==(action=='apply' or action=='snapshot_write_probe'))
        reservedChildren(bridgeRun(w),job)
        assert(w.creates==1 and w.writes==1 and bridgeRun(w).halted)
    end)
end
for _, restart in ipairs({false,true}) do
    for _, action in ipairs({'snapshot','snapshot_probe','work_snapshot','sidecar_snapshot'}) do
        for _, child in ipairs({'apply','create','observation'}) do
            test('readonly reserved ID ACK stays readonly: ' .. tostring(restart) .. '/' .. action .. '/' .. child,function(w)
                w:setup(); local job=w:timingJob(); assert(w:submit(job).ok)
                local run=bridgeRun(w)
                if restart then
                    w.epoch='epoch-readonly'; w:pump(function() return w.executorCount==2 end)
                end
                local id=child=='observation' and job.observation_request_id or job[child].request_id
                local replay=w:plain(id,action)
                if action=='sidecar_snapshot' then replay.target=nil end
                local tasks,checks,claims=#w.tasks,w.pathChecks,#w.claims
                local bodies={}
                w.respond=function(route,payload,body)
                    if route=='result' and payload.request_id==id then
                        bodies[#bodies+1]=body
                        if #bodies<3 then return nil,{} end
                    end
                end
                assert(eq(w:submit(replay),{ok=false,code='duplicate_request',may_have_written=false}))
                w.queued={w:plain('never-claim','snapshot')}
                w:pump(function() return #bodies==3 end)
                for _,body in ipairs(bodies) do assert(body==bodies[1]) end
                assert(run.halted and run.pending==nil and #w.claims==claims+1)
                assert(#w.tasks==tasks and w.pathChecks==checks and w.creates==1 and w.writes==1)
                reservedChildren(run,job)
            end)
        end
    end
end
test('parent ID also survives a completed timing epoch change',function(w)
    w:setup(); local job=w:timingJob(); assert(w:submit(job).ok)
    local run=bridgeRun(w); w.epoch='epoch-new'
    w:pump(function() return w.executorCount==2 end)
    for _, j in ipairs({job,job.apply,job.create}) do j.server_epoch=w.epoch end
    local results=w.results; w.queued={job}; w:pump(function() return w.results>results end)
    assert(w:result(job.request_id).code=='invalid_job' and w:result(job.request_id).may_have_written)
    assert(w.creates==1 and w.writes==1 and bridgeRun(w)==run)
end)
test('even refused preflight permanently reserves children with conservative uncertainty',function(w)
    w:setup(); local job=w:timingJob(); job.create.permit=nil
    assert(w:submit(job).code=='snapshot_timing_probe_disabled')
    local run=bridgeRun(w); reservedChildren(run,job)
    assert(run.seen[job.request_id].written==false)
    w.epoch='epoch-new'; w:pump(function() return w.executorCount==2 end)
    assert(w:submit(w:plain('fresh-cap','snapshot_probe')).ok)
    local replay=clone(w:timingJob().create)
    replay.capability_request_id='fresh-cap'; replay.name='PLNT|probe-fresh-cap|new-write'
    local r=w:submit(replay)
    assert(r.code=='duplicate_request' and r.may_have_written and w.creates==0 and w.writes==0)
end)
for remaining=1,4 do
    test('atomic capacity admission with remaining=' .. remaining,function(w)
        w:setup(); local job=w:timingJob(); local run=bridgeRun(w)
        for i=run.seenCount+1,2048-remaining do run.seen['filled-' .. i]=true end
        run.seenCount=2048-remaining
        local tasks,checks,token=#w.tasks,w.pathChecks,w.executor.latest
        local bodies={}; local before=#w.claims
        w.respond=function(route,payload,body)
            if route=='result' and payload.request_id==job.request_id then
                bodies[#bodies+1]=body
                if #bodies<3 then return w:reply({error='state_unknown'},404) end
            end
        end
        local r=w:submit(job)
        if remaining<4 then
            assert(eq(r,{ok=false,code='replay_limit',may_have_written=false}))
            assert(run.halted and run.seenCount==2049-remaining)
            assert(#w.tasks==tasks and w.pathChecks==checks and w.prepares==0)
            assert(w.executor.latest==token and w.writes==0 and w.creates==0)
            for i,id in ipairs(fourIds(job)) do if i>1 then assert(run.seen[id]==nil) end end
        else
            assert(r.ok and w.writes==1 and w.creates==1 and run.seenCount==2048)
            reservedChildren(run,job)
        end
        w.queued={w:plain('cannot-claim','snapshot')}
        w:pump(function() return #bodies==3 end)
        for _,body in ipairs(bodies) do assert(body==bodies[1]) end
        local polls=w.polls; w:pump(function() return w.polls>=polls+3 end)
        assert(run.halted and run.pending==nil and #w.claims==before+1 and not w:result('cannot-claim'))
    end)
end
for _, placement in ipairs({'same_task','after_task_exit'}) do
    test('same epoch state-unknown 404 only retries frozen ACK: ' .. placement,function(w)
        w:setup(); local job=w:timingJob(placement); local bodies={}
        w.respond=function(route,payload,body)
            if route=='result' and payload.request_id==job.request_id then
                bodies[#bodies+1]=body; return w:reply({error='state_unknown'},404)
            end
        end
        assert(w:submit(job).ok)
        local run=bridgeRun(w); local claims=#w.claims; local checks=w.pathChecks; local calls=#w.calls
        w.queued={clone(job.create)}; w.work.settings.Exposure2012=99
        w:pump(function() return #bodies>=5 end)
        for _,body in ipairs(bodies) do assert(body==bodies[1]) end
        assert(run.pending.body==bodies[1] and w.executorCount==1 and #w.claims==claims)
        assert(w.pathChecks==checks and w.creates==1 and w.writes==1)
        for i=calls+1,#w.calls do
            if w.calls[i].route=='poll' then assert(not w.calls[i].payload.ready) end
        end
    end)
end

-- Inspect only the admission dummy; the execution path and h.bound are real.
local function captureBudget(w)
    local m=w.env.require('SnapshotTimingProbe'); local preflight=m.preflight
    m.preflight=function(run,parent,h)
        local bound=h.bound
        h.bound=function(value,reserve)
            local aggregate=value.request_id==parent.request_id and value.result and value.result.timing_probe
            if aggregate then
                assert(w.executor.latest and w.executor.latest.token==parent.apply.expected_token)
                assert(w.writes==0 and w.creates==0 and w.prepares==0)
                w.budgetCalls=(w.budgetCalls or 0)+1
                w.budgetValue,w.budgetReserve=clone(value),reserve
            end
            bound(value,reserve)
            if aggregate and w.budgetOnly then h.fail('result_invalid') end
        end
        return preflight(run,parent,h)
    end
end
local function budgetCost(value,reserve)
    local numeric,depth=0,0
    local function visit(v,d)
        depth=math.max(depth,d)
        if type(v)=='number' then numeric=numeric+math.max(0,24-#Json.encode(v))
        elseif type(v)=='table' and v~=Json.null then
            for k,item in pairs(v) do
                if type(k)=='string' then visit(k,d+1) end
                visit(item,d+1)
            end
        end
    end
    visit(value,0)
    return #Json.encode(value)+reserve+numeric,depth
end
local function compactEntries(w)
    local create=w.work.createDevelopSnapshot
    w.work.createDevelopSnapshot=function(self,...)
        local values=pack(create(self,...))
        self.entries[#self.entries].settings=nil -- SDK fixture with identifier/name-only listing
        return unpack(values,1,values.n)
    end
end
local function refusedBeforeWrites(w,job)
    local token=w.executor.latest; local tasks=#w.tasks
    local r=w:submit(job)
    assert(eq(r,{ok=false,code='result_invalid',may_have_written=false}),Json.encode(r))
    assert(w.writes==0 and w.creates==0 and w.prepares==0 and w.copies==1)
    assert(w.executor.latest==token and #w.tasks==tasks+1 and not w.executor.busy)
    assert(w.taskNames[#w.tasks]=='PalantirTiming-preflight')
    assert(coroutine.status(w.tasks[#w.tasks])=='dead')
end
for _, placement in ipairs({'same_task','after_task_exit'}) do
    test('350000-byte settings rejected as whole parent before token/setter/create: ' .. placement,function(w)
        w.source.settings.Padding=string.rep('x',350000); w:setup(); captureBudget(w)
        refusedBeforeWrites(w,w:timingJob(placement))
        assert(w.budgetCalls==1)
        local p=w.budgetValue.result.timing_probe
        for _,r in ipairs({p.apply_result,p.create_result,p.observation_result}) do assert(#Json.encode(r)<1024*1024) end
        assert(#Json.encode(w.budgetValue)>1024*1024)
        assert(eq(p.apply_result.snapshot.settings,p.create_result.write_probe.before.settings))
        assert(eq(p.create_result.write_probe.before,p.create_result.write_probe.after))
        assert(eq(p.observation_result.probe.settings,p.apply_result.snapshot.settings))
    end)
    test('numeric spelling expansion reserved in all four settings copies: ' .. placement,function(w)
        w.source.settings.Numbers=Json.array()
        for i=1,11000 do w.source.settings.Numbers[i]=0 end
        w:setup(); captureBudget(w); refusedBeforeWrites(w,w:timingJob(placement))
        assert(#Json.encode(w.budgetValue)+w.budgetReserve<1024*1024)
        assert(budgetCost(w.budgetValue,w.budgetReserve)>1024*1024)
    end)
    test('escaped string wire bytes rather than raw length: ' .. placement,function(w)
        w.source.settings.Padding=string.rep('\0',45000)
        w:setup(); captureBudget(w); refusedBeforeWrites(w,w:timingJob(placement))
        assert(#w.source.settings.Padding*4<1024*1024)
        assert(#Json.encode(w.budgetValue)>1024*1024)
    end)
    test('three large listing copies counted before any write: ' .. placement,function(w)
        w:setup(); w.work.entries=Json.array({{name='existing',id=1,Padding=string.rep('x',350000)}})
        captureBudget(w); refusedBeforeWrites(w,w:timingJob(placement))
        local p=w.budgetValue.result.timing_probe
        assert(eq(p.create_result.write_probe.before.listing,p.create_result.write_probe.after.listing))
        assert(eq(p.observation_result.probe.listing,p.create_result.write_probe.before.listing))
        assert(#Json.encode(p.create_result)<1024*1024 and #Json.encode(p.observation_result)<1024*1024)
        assert(#Json.encode(w.budgetValue)>1024*1024)
    end)
end
local function nested(n)
    local value='leaf'; for _=1,n do value={key=value} end; return value
end
for _, field in ipairs({'settings','listing'}) do
    for _, maxDepth in ipairs({40,41}) do
        test('whole parent ' .. field .. ' wire depth=' .. maxDepth,function(w)
            if field=='settings' then w.source.settings.Tree=nested(maxDepth-7) end
            w:setup(); compactEntries(w)
            if field=='listing' then w.work.entries=Json.array({{name='existing',Payload=nested(maxDepth-10)}}) end
            captureBudget(w)
            if maxDepth==41 then refusedBeforeWrites(w,w:timingJob())
            else assert(w:submit(w:timingJob()).ok and w.creates==1 and w.writes==1) end
            local _,depth=budgetCost(w.budgetValue,w.budgetReserve)
            assert(depth==maxDepth,tostring(depth))
        end)
    end
end
for _, delta in ipairs({0,1}) do
    test('complete aggregate ACK budget at 1MiB boundary +' .. delta,function(w)
        w.source.settings.Padding=''; w:setup(); compactEntries(w); captureBudget(w)
        w.budgetOnly=true; refusedBeforeWrites(w,w:timingJob())
        local cost=budgetCost(w.budgetValue,w.budgetReserve)
        -- The known name costs three copies (B1 + two post-create listings).
        local extra=((1024*1024-cost)%4)*3%4
        local padding=(1024*1024-cost-3*extra)/4
        assert(padding>0 and padding==math.floor(padding))
        w.work.settings.Padding=string.rep('x',padding)
        w.baseline=w:submit(w:plain('sized-baseline','snapshot')).snapshot
        local job=w:timingJob()
        job.request_id=delta==0 and 'budget' or 'budgetx'
        job.apply.request_id,job.create.request_id,job.observation_request_id='budget-apply','budget-create','budget-observe'
        job.create.name=job.create.name .. string.rep('n',extra)
        w.budgetOnly=false
        if delta==1 then refusedBeforeWrites(w,job)
        else
            local r=w:submit(job); assert(r.ok and w.writes==1 and w.creates==1,Json.encode(r))
            assert(#Json.encode(r)<1024*1024)
        end
        assert(budgetCost(w.budgetValue,w.budgetReserve)==1024*1024+delta,
            tostring(budgetCost(w.budgetValue,w.budgetReserve)))
    end)
end
test('actual planned WB keys and wider values included without changing parameter policy',function(w)
    w.source.settings.Temperature,w.source.settings.Tint,w.source.settings.WhiteBalance=5000,0,'Auto'
    w:setup(); captureBudget(w); w.budgetOnly=true
    local job=w:timingJob(); job.apply.params={Temp=50000,Tint=-150,Exposure2012=-4.99}
    refusedBeforeWrites(w,job)
    local p=w.budgetValue.result.timing_probe
    for _,settings in ipairs({p.apply_result.snapshot.settings,p.create_result.write_probe.before.settings,
        p.create_result.write_probe.after.settings,p.observation_result.probe.settings}) do
        assert(settings.Temperature==50000 and settings.Temp==nil and settings.Tint==-150)
        assert(settings.WhiteBalance=='Custom' and settings.Exposure2012==-4.99)
    end
    assert(w.budgetReserve==4*16*1024+64*1024+2*#Json.encode(job.create.name))
end)
for _, n in ipairs({0,1,8,9}) do
    test('nil/multiple SDK listing returns retain exact known budget: ' .. n,function(w)
        w:setup(); local returns={n=n}
        for i=2,n do
            if i==2 then returns[i]=false else returns[i]={known=i} end
        end
        w.work.getDevelopSnapshots=function() w:boundary('listing'); return unpack(returns,1,returns.n) end
        captureBudget(w)
        if n==9 then refusedBeforeWrites(w,w:timingJob()); assert(not w.budgetValue)
        else
            assert(w:submit(w:timingJob()).ok and w.creates==1)
            local listing=w.budgetValue.result.timing_probe.observation_result.probe.listing
            assert(listing.return_count==n and #listing.values==n)
            if n>=1 then assert(listing.types[1]=='nil' and listing.values[1]==Json.null) end
            if n>=2 then assert(listing.types[2]=='boolean' and listing.values[2]==false) end
        end
    end)
end
test('small numeric baseline admits and retains later longer SDK spellings',function(w)
    w.source.settings.Numbers=Json.array()
    for i=1,128 do w.source.settings.Numbers[i]=0 end
    w:setup(); captureBudget(w); compactEntries(w)
    local set=w.sdk.LrDevelopController.setValue
    w.sdk.LrDevelopController.setValue=function(k,v)
        set(k,v); for i=1,128 do w.work.settings.Numbers[i]=-1.2345678901234567 end
    end
    local r=w:submit(w:timingJob()); assert(r.ok and w.creates==1 and w.writes==1)
    assert(r.timing_probe.observation_result.probe.settings.Numbers[128]==-1.2345678901234567)
end)
for _, growth in ipairs({'settings','listing'}) do
    test('unpredictable post-admission SDK growth can still invalidate final ACK: ' .. growth,function(w)
        if growth=='listing' then w.source.settings.Padding=string.rep('x',180000) end
        w:setup(); captureBudget(w)
        if growth=='settings' then
            compactEntries(w)
            local set=w.sdk.LrDevelopController.setValue
            w.sdk.LrDevelopController.setValue=function(k,v)
                set(k,v); w.work.settings.Unforeseeable=string.rep('x',350000)
            end
        end
        local execute=w.executor.execute; local children={}
        w.executor.execute=function(self,job,...)
            local r=execute(self,job,...)
            if job.action~='snapshot_timing_probe' then children[#children+1]=r end
            return r
        end
        local r=w:submit(w:timingJob())
        assert(budgetCost(w.budgetValue,w.budgetReserve)<1024*1024)
        assert(eq(r,{ok=false,code='result_invalid',may_have_written=true}))
        assert(w.creates==1 and w.writes==1 and #children==3)
        for _,child in ipairs(children) do assert(child.ok and #Json.encode(child)<1024*1024) end
    end)
end
test('known long UTF-8 name and metadata retained in aggregate admission',function(w)
    w:setup(); captureBudget(w); compactEntries(w)
    local job=w:timingJob('same_task'); local prefix='PLNT|probe-cap|'
    job.create.name=prefix .. string.rep('界',4096-#prefix)
    job.create.call.arguments=Json.array({{kind='name'},{kind='literal',value=Json.null},
        {kind='literal',value=true},{kind='literal',value=false},
        {kind='literal',value=9007199254740991},{kind='literal',value=-9007199254740991},
        {kind='literal',value=0},{kind='literal',value=1}})
    w.respond=function(route)
        if route=='prepare' then return w:reply({ok=true,backup_path='/' .. string.rep('"',4095)}) end
    end
    local r=w:submit(job); assert(r.ok and w.creates==1 and w.writes==1)
    local dummy=w.budgetValue.result.timing_probe.create_result.write_probe
    assert(dummy.name==job.create.name and eq(dummy.call,job.create.call))
    assert(w.budgetReserve==4*16*1024+64*1024+2*#Json.encode(job.create.name))
    assert(#r.timing_probe.apply_result.backup_path==4096)
    assert(r.timing_probe.create_result.write_probe.name==job.create.name)
    assert(w.createArgs.n==8 and w.createArgs[2]==nil and w.createArgs[4]==false)
end)
print(string.format('SnapshotTimingProbe: %d tests passed',count))
